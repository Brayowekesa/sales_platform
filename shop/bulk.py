"""Bulk tools: import products from Excel/CSV, and export orders and products to Excel/CSV.

Import is two steps. `read_upload` turns the file into plain rows (checked by content, size-limited);
those rows are kept server-side under a random token (`save_preview`), never in the browser.
`plan_import` checks every row against the shop as it is now and says what would happen; the same
function runs again when the admin confirms, and `run_import` applies that plan in ONE transaction
(the caller commits), so a database error saves nothing.

Prices go through shop.pricing.apply_price_change (price history, verified "was" prices) and
sizes/colours through shop.variants.sync_product_stock (products.stock = total of active variants).

Exports neutralise spreadsheet formulas: text starting with = + - @ tab or CR gets a leading
apostrophe in CSV, and is written as a text cell (quote-prefixed, never a formula) in Excel.
"""
import csv
import io
import json
import math
import os
import re
import secrets
import time
import zipfile
from datetime import date, datetime

from flask import current_app
from werkzeug.utils import secure_filename

from shop import categories as shop_categories
from shop.helpers import PRODUCT_CATEGORY_CHOICES
from shop.pricing import apply_price_change
from shop.variants import MAX_OPTION_LENGTH, MAX_STOCK, MAX_VARIANTS, sync_product_stock, variant_label

MAX_UPLOAD_BYTES = 2 * 1024 * 1024        # 2 MB is many thousands of rows
MAX_ROWS = 2000
MAX_EXPORT_ROWS = 20000
MAX_UNZIPPED_BYTES = 40 * 1024 * 1024     # an .xlsx that unpacks to more than this is not a product list
PREVIEW_MAX_AGE = 60 * 60                 # a preview can be confirmed for an hour
MAX_PRICE = 10_000_000
MAX_NAME = 100                            # same limits as the product form
MAX_DESCRIPTION = 1000
DEFAULT_IMAGE = 'uploads/default.jpg'
DEFAULT_CATEGORY = 'Uncategorized'
PHOTO_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.gif', '.webp')

COLUMNS = ['name', 'category', 'price', 'original_price', 'stock', 'description', 'size', 'colour', 'sku', 'image_url']
ALIASES = {'color': 'colour', 'was_price': 'original_price', 'was': 'original_price', 'original': 'original_price',
           'image': 'image_url', 'photo': 'image_url', 'picture': 'image_url', 'qty': 'stock', 'quantity': 'stock',
           'in_stock': 'stock', 'product': 'name', 'product_name': 'name', 'price_ksh': 'price'}
FORMULA_START = ('=', '+', '-', '@', '\t', '\r')

TEMPLATE_EXAMPLES = [
    ['EXAMPLE - Ramtons Electric Kettle 1.7L', 'Home & Kitchen', 2499, 2999, 10,
     '1.7 litre stainless steel kettle with auto switch-off.', '', '', '', ''],
    ['EXAMPLE - Cotton T-Shirt', 'Fashion & Wear', 899, '', 5, 'Soft 100% cotton crew-neck tee.', 'M', 'Black', 'TS-M-BLK', ''],
    ['EXAMPLE - Cotton T-Shirt', 'Fashion & Wear', 899, '', 3, '', 'L', 'Black', 'TS-L-BLK', ''],
]
TEMPLATE_NOTES = [
    'How to fill in this sheet',
    '',
    'One row per product. A product with sizes or colours has one row per size/colour, all with the same name and category.',
    'Delete the three EXAMPLE rows before you upload (rows whose name starts with EXAMPLE are not imported).',
    '',
    'name - required. Up to 100 characters.',
    'category - e.g. Electronics, Home & Kitchen, Fashion & Wear. A new category is allowed (the preview points it out).',
    'price - required for new products, in KSh. 1499, 1,499 and KSh 1,499 all work.',
    'original_price - optional "was" price, higher than the price. It is only shown to customers once the shop really '
    'sold at that price for 14 days (honest prices).',
    'stock - whole number, 0 or more. Left empty on an existing product = keep its stock.',
    'description - optional. Left empty on an existing product = keep its description.',
    'size, colour - optional. Every row of one product needs a size (or none of them), and the same for colour. '
    'All sizes/colours of a product sell at one price.',
    'sku - optional code for a size/colour (e.g. TS-M-BLK). An existing SKU updates that size/colour.',
    'image_url - optional: a web link to the picture (https://..., e.g. "Copy image address" on a picture; Google Drive '
    'and Dropbox share links work if the file is shared with anyone who has the link), or the name of a photo already '
    'in the shop, e.g. uploads/kettle.jpg. JPG, PNG, WebP or GIF, up to 8 MB.',
    '',
    'Existing products are matched by SKU (sizes/colours), otherwise by exact name + category. Everything else is added as new.',
    'Nothing changes until you check the preview and press Import.',
    'Save as Excel Workbook (.xlsx) or CSV (UTF-8). Up to 2 MB and 2,000 rows per file.',
]


class ImportFileError(ValueError):
    """The upload can't be read as a product list. The message is safe to show staff."""


# ---------------------------------------------------------------- reading the upload
def read_upload(file_storage):
    """Read an uploaded .xlsx/.csv. Returns [{'line': n, 'cells': {column: value}}, ...]; raises ImportFileError."""
    filename = (file_storage.filename or '').strip().lower()
    data = file_storage.stream.read(MAX_UPLOAD_BYTES + 1)
    if not data:
        raise ImportFileError('The file is empty.')
    if len(data) > MAX_UPLOAD_BYTES:
        raise ImportFileError(f'The file is too big. Keep it under {MAX_UPLOAD_BYTES // (1024 * 1024)} MB '
                              f'(up to {MAX_ROWS:,} rows) - split it into smaller files.')
    ext = filename.rsplit('.', 1)[-1] if '.' in filename else ''
    if ext == 'xls' or data.startswith(b'\xd0\xcf\x11\xe0'):
        raise ImportFileError('This is an old Excel file (.xls) or a password-protected one. In Excel choose '
                              'File > Save As > "Excel Workbook (.xlsx)" (without a password) and upload that.')
    if ext == 'xlsx':
        table = _read_xlsx(data)
    elif ext == 'csv':
        table = _read_csv(data)
    else:
        raise ImportFileError('Upload an Excel file (.xlsx) or a CSV file (.csv).')
    return _rows_from_table(table)


def _read_xlsx(data):
    not_excel = 'This is not a real Excel (.xlsx) file. Open it in Excel and save it again as "Excel Workbook (.xlsx)".'
    if not data.startswith(b'PK\x03\x04'):
        raise ImportFileError(not_excel)
    try:
        infos = zipfile.ZipFile(io.BytesIO(data)).infolist()
    except (zipfile.BadZipFile, ValueError):
        raise ImportFileError(not_excel)
    names = {i.filename for i in infos}
    if '[Content_Types].xml' not in names or 'xl/workbook.xml' not in names:
        raise ImportFileError(not_excel)
    if len(infos) > 500 or sum(i.file_size for i in infos) > MAX_UNZIPPED_BYTES:
        raise ImportFileError('This Excel file is too big inside. Copy just the product rows into the template and upload that.')
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:   # noqa: BLE001 - openpyxl raises many kinds of error for a broken file
        raise ImportFileError(not_excel)
    try:
        ws = wb['Products'] if 'Products' in wb.sheetnames else wb.worksheets[0]
        table = []
        for values in ws.iter_rows(values_only=True):
            table.append(list(values[:40]))
            if len(table) > MAX_ROWS + 200 and sum(1 for r in table if _has_value(r)) > MAX_ROWS + 1:
                break
        return table
    except ImportFileError:
        raise
    except Exception:   # noqa: BLE001 - same: any read error means a broken file
        raise ImportFileError(not_excel)
    finally:
        wb.close()


def _read_csv(data):
    if data.startswith(b'PK') or b'\x00' in data[:8192]:
        raise ImportFileError('This is not a CSV text file. Save it from Excel as "CSV UTF-8 (Comma delimited)", or upload the .xlsx.')
    for encoding in ('utf-8-sig', 'cp1252'):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ImportFileError('The CSV file could not be read. Save it from Excel as "CSV UTF-8 (Comma delimited)".')
    first = next((line for line in text.splitlines() if line.strip()), '')
    delimiter = max((',', ';', '\t'), key=first.count)
    try:
        return [row[:40] for row in csv.reader(io.StringIO(text, newline=''), delimiter=delimiter)]
    except csv.Error:
        raise ImportFileError('The CSV file is damaged (a quote is not closed?). Open it in Excel, save it again and upload.')


def _has_value(row):
    return any(v is not None and str(v).strip() != '' for v in row)


def _header_key(value):
    key = re.sub(r'[^a-z0-9]+', '_', str(value or '').strip().lower()).strip('_')
    key = re.sub(r'_(optional|ksh|kes)$', '', key)
    return ALIASES.get(key, key)


def _cell(value):
    """A spreadsheet value as JSON-safe data: numbers stay numbers, everything else becomes trimmed text."""
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'yes' if value else ''
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return ''
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    text = str(value).replace('\r\n', '\n').replace('\r', '\n').strip()
    # our own CSV exports put an apostrophe before text that looks like a formula; take it off again
    if len(text) > 1 and text[0] == "'" and text[1] in '=+-@':
        text = text[1:]
    return text


def _rows_from_table(table):
    header_at = next((i for i, row in enumerate(table) if _has_value(row)), None)
    if header_at is None:
        raise ImportFileError('The file has no rows.')
    header = [_header_key(v) for v in table[header_at]]
    if 'name' not in header:
        raise ImportFileError('The first row must be the column names: ' + ', '.join(COLUMNS) +
                              '. Download the template to see how.')
    positions = {}
    for i, key in enumerate(header):
        if key in COLUMNS and key not in positions:
            positions[key] = i
    rows = []
    for offset, raw in enumerate(table[header_at + 1:], start=header_at + 2):
        if not _has_value(raw):
            continue
        rows.append({'line': offset, 'cells': {col: _cell(raw[i]) if i < len(raw) else '' for col, i in positions.items()}})
        if len(rows) > MAX_ROWS:
            raise ImportFileError(f'The file has more than {MAX_ROWS:,} rows. Split it into smaller files.')
    if not rows:
        raise ImportFileError('The file has the column names but no product rows.')
    return {'columns': sorted(positions, key=COLUMNS.index), 'rows': rows}


# ---------------------------------------------------------------- previews kept on the server
TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{20,64}$')


def _preview_dir():
    folder = current_app.config.get('BULK_IMPORT_DIR') or os.path.join(current_app.instance_path, 'bulk_imports')
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return folder


def _clean_old_previews(folder):
    cutoff = time.time() - PREVIEW_MAX_AGE
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def save_preview(user_id, filename, parsed):
    folder = _preview_dir()
    _clean_old_previews(folder)
    token = secrets.token_urlsafe(24)
    with open(os.path.join(folder, f'{token}.json'), 'w', encoding='utf-8') as f:
        json.dump({'user_id': user_id, 'filename': (filename or '')[:120], 'created': time.time(), **parsed}, f)
    return token


def load_preview(token, user_id, claim=False):
    """The stored upload for this token and admin, or None (unknown, expired or someone else's).
    With claim=True it is also removed, so the same preview can't be imported twice."""
    if not token or not TOKEN_RE.match(token):
        return None
    folder = _preview_dir()
    path = os.path.join(folder, f'{token}.json')
    if claim:
        claimed = os.path.join(folder, f'{token}.{secrets.token_hex(4)}.claimed')
        try:
            os.replace(path, claimed)        # atomic: a double click only gets it once
        except OSError:
            return None
        path = claimed
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    finally:
        if claim:
            try:
                os.remove(path)
            except OSError:
                pass
    if data.get('user_id') != user_id or time.time() - data.get('created', 0) > PREVIEW_MAX_AGE:
        return None
    return data


def discard_preview(token):
    if token and TOKEN_RE.match(token):
        try:
            os.remove(os.path.join(_preview_dir(), f'{token}.json'))
        except OSError:
            pass


# ---------------------------------------------------------------- checking rows
def _text(value, one_line=True):
    text = '' if value is None else (str(int(value)) if isinstance(value, float) and value.is_integer() else str(value))
    return ' '.join(text.split()) if one_line else text.strip()


def _number(value):
    """1499, '1,499', 'KSh 1,499', '1,499/-' -> 1499.0; '' -> None; raises ValueError."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
    else:
        text = _text(value).lower().replace(',', '').replace(' ', '')
        text = re.sub(r'^(ksh\.?|kes|sh\.?)', '', text)
        text = re.sub(r'(/-|/=|ksh|kes)$', '', text)
        if not text:
            return None
        number = float(text)
    if not math.isfinite(number):
        raise ValueError
    return number


def _money(number):
    return f'KSh {number:,.0f}' if float(number).is_integer() else f'KSh {number:,.2f}'


def _photo(raw, upload_folder):
    """(path, note): an image_url cell -> 'uploads/<file>' if that photo is already in static/uploads."""
    value = _text(raw).replace('\\', '/')
    if not value:
        return None, None
    shown = value if len(value) <= 60 else value[:57] + '...'
    from shop.photo_links import is_link
    if is_link(value):
        # downloaded when Import is pressed (shop/photo_links.py); the preview only says so
        return None, f'Photo from the link {shown} is downloaded when you press Import.'
    path = value
    for prefix in ('/static/', 'static/', '/'):
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    if path.startswith('uploads/'):
        path = path[len('uploads/'):]
    if '/' in path or ':' in path or path != secure_filename(path) or not path.lower().endswith(PHOTO_EXTENSIONS):
        return None, f'Photo "{shown}" ignored: give the name of a photo already in the shop (e.g. uploads/kettle.jpg).'
    if not os.path.isfile(os.path.join(upload_folder, path)):
        return None, f'Photo "{shown}" not found in the shop\'s uploads - ignored.'
    return f'uploads/{path}', None


def _check_row(row, categories, upload_folder):
    """Check one row on its own. Returns a dict with the cleaned values, errors and notes."""
    cells = row['cells']
    r = {'line': row['line'], 'errors': [], 'notes': [], 'action': None}
    r['name'] = _text(cells.get('name'))
    if not r['name']:
        r['errors'].append('Name is missing.')
    elif len(r['name']) > MAX_NAME:
        r['errors'].append(f'Name is too long ({len(r["name"])} characters, {MAX_NAME} at most).')
    elif r['name'].upper().startswith('EXAMPLE'):
        r['errors'].append('Example row from the template - delete it, or give the product its real name.')

    category = _text(cells.get('category'))
    if not category:
        r['category'] = DEFAULT_CATEGORY
        r['notes'].append(f'No category: saved as "{DEFAULT_CATEGORY}".')
    elif len(category) > 60:
        r['category'] = category
        r['errors'].append('Category is too long (60 characters at most).')
    else:
        r['category'] = categories.get(category.lower(), category)
        if category.lower() not in categories:
            r['notes'].append(f'New category "{category}" - check the spelling.')

    for field, label in (('price', 'Price'), ('original_price', 'Was price'), ('stock', 'Stock')):
        raw = cells.get(field, '')
        try:
            r[field] = _number(raw)
        except ValueError:
            r[field] = None
            r['errors'].append(f'{label} "{_text(raw)[:30]}" is not a number.')
            continue
        if r[field] is None:
            continue
        if field == 'stock':
            if float(r[field]).is_integer():
                r[field] = int(r[field])
            if not float(r[field]).is_integer():
                r['errors'].append('Stock must be a whole number.')
            elif r[field] < 0:
                r['errors'].append('Stock cannot be negative.')
            elif r[field] > MAX_STOCK:
                r['errors'].append('Stock is too high.')
            else:
                r[field] = int(r[field])
        elif r[field] <= 0 and field == 'price':
            r['errors'].append('Price must be more than 0.')
        elif r[field] < 0:
            r['errors'].append('Was price cannot be negative.')
        elif r[field] > MAX_PRICE:
            r['errors'].append(f'{label} is too high.')
        else:
            r[field] = round(r[field], 2)
    if r['original_price'] is not None and r['price'] is not None and r['original_price'] <= r['price'] \
            and not any(e.startswith('Was price') for e in r['errors']):
        r['notes'].append('Was price ignored: it must be higher than the price.')
        r['original_price'] = None
    r['has_original_column'] = 'original_price' in cells

    r['description'] = _text(cells.get('description'), one_line=False)
    if len(r['description']) > MAX_DESCRIPTION:
        r['errors'].append(f'Description is too long ({len(r["description"])} characters, {MAX_DESCRIPTION} at most).')
    for field, label in (('size', 'Size'), ('colour', 'Colour'), ('sku', 'SKU')):
        value = _text(cells.get(field))
        if len(value) > MAX_OPTION_LENGTH:
            r['errors'].append(f'{label} is too long ({MAX_OPTION_LENGTH} characters at most).')
        r[field] = value or None
    r['image'], note = _photo(cells.get('image_url'), upload_folder)
    if note:
        r['notes'].append(note)
    r['label'] = variant_label(r['size'], r['colour'])
    return r


def _known_categories(conn):
    names = [c[0] for c in PRODUCT_CATEGORY_CHOICES] + [DEFAULT_CATEGORY] + shop_categories.names(conn)
    out = {}
    for n in names:
        out.setdefault(n.lower(), n)
    return out


def plan_import(conn, parsed):
    """Work out what importing these rows would do, against the shop as it is now. Changes nothing.

    Returns {'rows': [...], 'groups': [...], 'counts': {...}}. Each row has an action:
    'new' (new product), 'update', 'add_variant' (new size/colour on an existing product),
    'same' (no change), or 'error' (skipped, with the reasons).
    """
    upload_folder = current_app.config['UPLOAD_FOLDER']
    categories = _known_categories(conn)
    rows = [_check_row(row, categories, upload_folder) for row in parsed['rows']]

    # SKUs used twice in the file
    sku_lines = {}
    for r in rows:
        if r['sku'] and (r['size'] or r['colour']):
            first = sku_lines.setdefault(r['sku'].lower(), r['line'])
            if first != r['line']:
                r['errors'].append(f'SKU {r["sku"]} is also on row {first}.')

    # Rows with the same name + category are one product
    groups = {}
    for r in rows:
        if r['name']:
            groups.setdefault((r['name'].lower(), r['category'].lower()), []).append(r)

    db_skus = {}
    for v in conn.execute("""SELECT v.id, v.product_id, v.size, v.colour, v.sku, v.stock, p.name, p.category
                             FROM product_variants v JOIN products p ON p.id = v.product_id
                             WHERE v.is_active = 1 AND v.sku IS NOT NULL AND v.sku != ''""").fetchall():
        db_skus.setdefault(v['sku'].strip().lower(), []).append(dict(v))

    plans = []
    for (key_name, key_category), members in groups.items():
        plan = _plan_group(conn, members, db_skus)
        if plan:
            plans.append(plan)

    # One bad row stops its whole product (a product never gets half of its sizes)
    for plan in plans:
        bad = [m for m in plan['rows'] if m['errors']]
        if bad:
            for m in plan['rows']:
                if not m['errors']:
                    m['errors'].append(f'Skipped because row {bad[0]["line"]} of this product has a problem.')
            plan['skip'] = True
    for r in rows:
        if r['errors']:
            r['action'] = 'error'
    counts = {'new': sum(1 for p in plans if not p.get('skip') and p['product_id'] is None),
              'update': sum(1 for p in plans if not p.get('skip') and p['product_id'] and p['changed']),
              'same': sum(1 for r in rows if r['action'] == 'same'),
              'error': sum(1 for r in rows if r['action'] == 'error'),
              'rows': len(rows)}
    counts['ready_rows'] = sum(1 for r in rows if r['action'] in ('new', 'update', 'add_variant'))
    return {'rows': rows, 'groups': [p for p in plans if not p.get('skip') and (p['product_id'] is None or p['changed'])],
            'counts': counts, 'columns': parsed.get('columns', [])}


def _plan_group(conn, members, db_skus):
    first = members[0]
    name, category = first['name'], first['category']
    is_variant = any(m['size'] or m['colour'] for m in members)
    plan = {'rows': members, 'name': name, 'category': category, 'product_id': None, 'changed': False, 'variants': []}

    if is_variant:
        for m in members:
            if not (m['size'] or m['colour']):
                m['errors'].append(f'Give this row a size or colour: other rows for "{name}" have them.')
        sized = [m for m in members if m['size'] or m['colour']]
        if 0 < sum(1 for m in sized if m['size']) < len(sized):
            for m in sized:
                if not m['size']:
                    m['errors'].append(f'Give this row a size: other rows for "{name}" have one (or remove all sizes).')
        if 0 < sum(1 for m in sized if m['colour']) < len(sized):
            for m in sized:
                if not m['colour']:
                    m['errors'].append(f'Give this row a colour: other rows for "{name}" have one (or remove all colours).')
        seen = {}
        for m in sized:
            first_line = seen.setdefault(m['label'].lower(), m['line'])
            if first_line != m['line']:
                m['errors'].append(f'Duplicate: {m["label"]} is also on row {first_line}.')
        if len(sized) > MAX_VARIANTS:
            first['errors'].append(f'Too many sizes/colours for one product ({MAX_VARIANTS} at most).')
        for field, label in (('price', 'price'), ('original_price', 'was price')):
            values = [m for m in members if m[field] is not None]
            for m in values[1:]:
                if abs(m[field] - values[0][field]) > 0.005:
                    m['errors'].append(f'All sizes/colours of "{name}" sell at one {label}: row {values[0]["line"]} says '
                                       f'{_money(values[0][field])}, this row says {_money(m[field])}.')
    else:
        for m in members[1:]:
            m['errors'].append(f'Duplicate of row {first["line"]} (same name and category).')
        if first['sku']:
            first['notes'].append('SKU ignored: SKUs are for sizes/colours.')

    # Product-level values: the first row that gives one
    def pick(field):
        return next((m[field] for m in members if m[field] not in (None, '')), None)
    plan['price'] = pick('price')
    plan['original_price'] = pick('original_price')
    plan['has_original_column'] = first['has_original_column']
    plan['description'] = pick('description')
    plan['image'] = pick('image')
    plan['stock'] = first['stock'] if not is_variant else None

    # Which product is it? SKU first, then exact name + category
    matched_ids = set()
    for m in members:
        if m['sku'] and (m['size'] or m['colour']):
            hits = db_skus.get(m['sku'].lower(), [])
            if len(hits) > 1:
                m['errors'].append(f'SKU {m["sku"]} is used by more than one size/colour in the shop - fix it on the product page first.')
            elif hits:
                m['sku_match'] = hits[0]
                matched_ids.add(hits[0]['product_id'])
    if len(matched_ids) > 1:
        for m in members:
            if m.get('sku_match'):
                m['errors'].append(f'These SKUs belong to different products in the shop ("{m["sku_match"]["name"]}" and others).')
        return plan
    product = None
    if matched_ids:
        product = conn.execute('SELECT * FROM products WHERE id = ?', (matched_ids.pop(),)).fetchone()
        product = dict(product) if product else None
        if product and (product['name'].strip().lower() != name.lower() or (product['category'] or '').lower() != category.lower()):
            first['notes'].append(f'Matched by SKU to "{product["name"]}" ({product["category"]}) - its name and category stay as they are.')
    else:
        found = [dict(p) for p in conn.execute(
            'SELECT * FROM products WHERE lower(trim(name)) = ? AND lower(trim(category)) = ?',
            (name.lower(), category.lower())).fetchall()]
        if len(found) > 1:
            first['errors'].append(f'The shop has {len(found)} products called "{name}" in {category}. '
                                   'Rename one of them on its product page first.')
            return plan
        product = found[0] if found else None

    if product is None:
        if plan['price'] is None and not any(e.startswith('Price') for m in members for e in m['errors']):
            first['errors'].append('Price is missing (needed for a new product).')
        for m in members:
            m['action'] = 'new'
        plan['variants'] = [{'id': None, 'size': m['size'], 'colour': m['colour'], 'sku': m['sku'], 'stock': m['stock'] or 0}
                            for m in members if m['size'] or m['colour']]
        if plan['stock'] is None:
            plan['stock'] = 0
        return plan

    # An existing product: what changes?
    plan['product_id'] = product['id']
    if product['status'] != 'active':
        first['notes'].append(f'This product is {"a draft" if product["status"] == "draft" else "archived"}: customers '
                              "won't see it until you put it on sale on its product page.")
    existing = [dict(v) for v in conn.execute('SELECT * FROM product_variants WHERE product_id = ? AND is_active = 1 ORDER BY sort_order, id',
                                              (product['id'],)).fetchall()]
    price = plan['price'] if plan['price'] is not None else float(product['price'])
    if plan['original_price'] is not None and plan['original_price'] <= price:
        first['notes'].append('Was price ignored: it must be higher than the price.')
        plan['original_price'] = None
    if not plan['has_original_column']:
        plan['original_price'] = product['original_price']           # column not in the file: keep it
    product_changes = (
        (plan['price'] is not None and abs(float(product['price']) - plan['price']) > 0.005)
        or (product['original_price'] or None) != (plan['original_price'] or None)
        or (plan['description'] and plan['description'] != (product['description'] or ''))
        or (plan['image'] and plan['image'] != product['image']))
    if not is_variant:
        if existing and plan['stock'] is not None:
            first['notes'].append('This product has sizes/colours in the shop: stock is set per size/colour, so this stock is ignored.')
            plan['stock'] = None
        stock_change = plan['stock'] is not None and plan['stock'] != product['stock']
        plan['changed'] = bool(product_changes or stock_change)
        first['action'] = 'update' if plan['changed'] else 'same'
        return plan

    if not existing:
        first['notes'].append('Adds sizes/colours: the product\'s stock becomes their total.')
    by_id = {v['id']: v for v in existing}
    by_label = {variant_label(v['size'], v['colour']).lower(): v for v in existing}
    final = {v['id']: variant_label(v['size'], v['colour']).lower() for v in existing}
    any_variant_change = False
    for m in members:
        if not (m['size'] or m['colour']):
            continue
        match = None
        if m.get('sku_match') and m['sku_match']['product_id'] == product['id']:
            match = by_id.get(m['sku_match']['id'])
        if match is None:
            match = by_label.get(m['label'].lower())
        if match is not None and any(v['match'] == match['id'] for v in plan['variants']):
            m['errors'].append(f'Clash: this row and another row both change {variant_label(match["size"], match["colour"])}.')
            continue
        if match is None:
            plan['variants'].append({'id': None, 'match': None, 'size': m['size'], 'colour': m['colour'], 'sku': m['sku'],
                                     'stock': m['stock'] or 0})
            m['action'] = 'add_variant'
            any_variant_change = True
            final[f'new-{m["line"]}'] = m['label'].lower()
            continue
        final[match['id']] = m['label'].lower()
        changed = (variant_label(match['size'], match['colour']) != m['label']
                   or (m['sku'] and m['sku'] != (match['sku'] or ''))
                   or (m['stock'] is not None and m['stock'] != match['stock']))
        plan['variants'].append({'id': match['id'], 'match': match['id'], 'size': m['size'], 'colour': m['colour'],
                                 'sku': m['sku'], 'stock': m['stock']})
        m['action'] = 'update' if (changed or product_changes) else 'same'
        any_variant_change = any_variant_change or changed
    labels = list(final.values())
    for m in members:
        if (m['size'] or m['colour']) and labels.count(m['label'].lower()) > 1 and not m['errors']:
            m['errors'].append(f'Clash: {m["label"]} already exists on this product in the shop (with another SKU).')
    # Sizes/colours in the shop that are not in the file stay; they must still fit (all with a size, or none)
    kept = [v for v in existing if not any(p.get('match') == v['id'] for p in plan['variants'])]
    if kept:
        if bool(kept[0]['size']) != bool(first['size']) or bool(kept[0]['colour']) != bool(first['colour']):
            first['errors'].append(f'"{product["name"]}" already has '
                                   f'{"sizes" if kept[0]["size"] else "no sizes"} and {"colours" if kept[0]["colour"] else "no colours"} '
                                   'in the shop - give the rows the same kind of options.')
    plan['changed'] = bool(product_changes or any_variant_change)
    if product_changes:
        for m in members:
            if m['action'] == 'same':
                m['action'] = 'update'
    return plan


def run_import(conn, plan):
    """Apply a plan from plan_import inside the caller's transaction. Returns (created, updated, alerts)."""
    created = updated = 0
    alerts = []
    for g in plan['groups']:
        if g['product_id'] is None:
            shop_categories.ensure(conn, g['category'])     # a new category from the sheet joins Admin > Categories
            cur = conn.execute('''INSERT INTO products (name, price, original_price, description, category, stock, image, added_at)
                                  VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)''',
                               (g['name'], g['price'], g['original_price'], g['description'] or '', g['category'],
                                g['stock'] or 0, g['image'] or DEFAULT_IMAGE))
            pid = cur.lastrowid
            stock = g['stock'] or 0
            for position, v in enumerate(g['variants']):
                conn.execute('''INSERT INTO product_variants (product_id, size, colour, sku, stock, sort_order)
                                VALUES (?, ?, ?, ?, ?, ?)''', (pid, v['size'], v['colour'], v['sku'], v['stock'], position))
            if g['variants']:
                stock = sync_product_stock(conn, pid)
            # a brand-new "was" price has no history, so the hook leaves it unverified (not shown to customers)
            apply_price_change(conn, pid, None, g['price'], g['original_price'], stock)
            created += 1
            continue
        pid = g['product_id']
        old = dict(conn.execute('SELECT * FROM products WHERE id = ?', (pid,)).fetchone())
        price = g['price'] if g['price'] is not None else float(old['price'])
        original = g['original_price'] if g['original_price'] and g['original_price'] > price else None
        stock = g['stock'] if g['stock'] is not None else old['stock']
        conn.execute('UPDATE products SET price = ?, original_price = ?, description = ?, image = ?, stock = ? WHERE id = ?',
                     (price, original, g['description'] or old['description'], g['image'] or old['image'], stock, pid))
        next_position = conn.execute('SELECT COALESCE(MAX(sort_order), -1) + 1 FROM product_variants WHERE product_id = ?',
                                     (pid,)).fetchone()[0]
        for v in g['variants']:
            if v['id']:
                conn.execute('''UPDATE product_variants SET size = ?, colour = ?, sku = COALESCE(?, sku),
                                stock = COALESCE(?, stock), is_active = 1 WHERE id = ? AND product_id = ?''',
                             (v['size'], v['colour'], v['sku'], v['stock'], v['id'], pid))
            else:
                conn.execute('''INSERT INTO product_variants (product_id, size, colour, sku, stock, sort_order)
                                VALUES (?, ?, ?, ?, ?, ?)''', (pid, v['size'], v['colour'], v['sku'], v['stock'], next_position))
                next_position += 1
        total = sync_product_stock(conn, pid)
        if total is not None:
            stock = total
        found = apply_price_change(conn, pid, old, price, original, stock)
        if found:
            alerts.append((pid, found))
        updated += 1
    return created, updated, alerts


# ---------------------------------------------------------------- writing spreadsheets
def csv_safe(value):
    """Text for a CSV cell that Excel won't run as a formula."""
    if value is None:
        return ''
    if isinstance(value, str) and value.startswith(FORMULA_START):
        return "'" + value
    return value


_ILLEGAL_XML = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def xlsx_bytes(sheets):
    """sheets: [{'title', 'header', 'rows', 'widths' (optional), 'formats' {column index: number format}}] -> .xlsx bytes.
    Text is always written as text (formula-looking text gets Excel's quote prefix), never as a formula."""
    import openpyxl
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = openpyxl.Workbook(write_only=True)
    bold, fill = Font(bold=True, color='FFFFFF'), PatternFill('solid', fgColor='16325C')
    for sheet in sheets:
        ws = wb.create_sheet(sheet['title'][:31])
        for i, width in enumerate(sheet.get('widths') or [], start=1):
            ws.column_dimensions[get_column_letter(i)].width = width
        formats = sheet.get('formats') or {}
        if sheet.get('header'):
            ws.freeze_panes = 'A2'
            head = []
            for title in sheet['header']:
                c = WriteOnlyCell(ws, value=title)
                c.font, c.fill = bold, fill
                head.append(c)
            ws.append(head)
        wrap = Alignment(wrap_text=True, vertical='top') if sheet.get('wrap') else None
        for row in sheet['rows']:
            out = []
            for i, value in enumerate(row):
                c = WriteOnlyCell(ws)
                if isinstance(value, str):
                    value = _ILLEGAL_XML.sub('', value)
                    c.value = value
                    c.data_type = 's'                   # never a formula, whatever it starts with
                    if value.startswith(FORMULA_START):
                        c.quotePrefix = True
                elif isinstance(value, bool):
                    c.value = 'Yes' if value else 'No'
                else:
                    c.value = value
                    if i in formats and value is not None:
                        c.number_format = formats[i]
                if wrap is not None:
                    c.alignment = wrap
                out.append(c)
            ws.append(out)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def csv_bytes(header, rows):
    """UTF-8 with a BOM, so Excel shows KSh, accents and emoji right."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator='\r\n')
    if header:
        w.writerow(header)
    for row in rows:
        w.writerow([csv_safe(v.strftime('%Y-%m-%d %H:%M') if isinstance(v, datetime) else v) for v in row])
    return ('﻿' + buf.getvalue()).encode('utf-8')


def template_sheets():
    return [{'title': 'Products', 'header': COLUMNS, 'rows': TEMPLATE_EXAMPLES,
             'widths': [38, 20, 10, 14, 8, 44, 8, 10, 12, 26], 'formats': {2: '#,##0.##', 3: '#,##0.##'}},
            {'title': 'Instructions', 'header': None, 'rows': [[line] for line in TEMPLATE_NOTES], 'widths': [120]}]


# ---------------------------------------------------------------- exports
ORDER_EXPORT_HEADER = ['Order', 'Date (Nairobi)', 'Status', 'Customer', 'Phone', 'Delivery area', 'Address',
                       'Payment', 'Product', 'Size / colour', 'SKU', 'Qty', 'Unit price', 'Line total', 'Order total',
                       'Delivery fee', 'Gift', 'Recipient', 'Recipient phone', 'Promo code', 'Discount', 'Credit used',
                       'Paid from wallet']
ORDER_EXPORT_WIDTHS = [8, 17, 14, 22, 15, 20, 30, 16, 34, 14, 12, 6, 11, 11, 12, 11, 6, 20, 15, 12, 10, 10, 12]
ORDER_MONEY_COLUMNS = (12, 13, 14, 15, 20, 21, 22)


def order_export_rows(conn, where_sql, params, limit=MAX_EXPORT_ROWS):
    """One row per order item for the filtered orders, newest first. Returns (rows, truncated)."""
    from shop.helpers import to_local
    found = conn.execute(f'''
        SELECT o.id, o.order_date, o.status, o.contact_name, o.contact_phone, o.delivery_zone, o.delivery_method,
               o.shipping_address, o.payment_method, o.total_amount, o.delivery_fee, o.is_gift, o.sender_name,
               o.sender_phone, o.promo_code, o.discount, o.credit_used, o.wallet_used, u.username, oi.quantity, oi.price, oi.variant_label, v.sku, p.name AS product_name
        FROM orders o JOIN users u ON o.user_id = u.id
        LEFT JOIN order_items oi ON oi.order_id = o.id
        LEFT JOIN products p ON p.id = oi.product_id
        LEFT JOIN product_variants v ON v.id = oi.variant_id
        {where_sql}
        ORDER BY o.order_date DESC, o.id DESC, oi.id
        LIMIT ?''', (*params, limit + 1)).fetchall()
    rows = []
    for r in found[:limit]:
        local = to_local(r['order_date'])
        gift = bool(r['is_gift'])
        qty = r['quantity'] or 0
        unit = float(r['price']) if r['price'] is not None else None
        rows.append([
            r['id'], local.replace(tzinfo=None) if local else None, r['status'] or '',
            (r['sender_name'] if gift else r['contact_name']) or r['username'] or '',
            (r['sender_phone'] if gift else r['contact_phone']) or '',
            r['delivery_zone'] or '',
            'Pickup' if r['delivery_method'] == 'pickup' else (r['shipping_address'] or ''),
            'M-Pesa' if r['payment_method'] == 'Lipa na M-Pesa' else (r['payment_method'] or ''),
            r['product_name'] or '', r['variant_label'] or '', r['sku'] or '',
            qty if r['product_name'] else None, unit, round(unit * qty, 2) if unit is not None else None,
            float(r['total_amount'] or 0) + float(r['wallet_used'] or 0), float(r['delivery_fee'] or 0),
            'Yes' if gift else 'No', (r['contact_name'] or '') if gift else '', (r['contact_phone'] or '') if gift else '',
            r['promo_code'] or '', float(r['discount'] or 0), float(r['credit_used'] or 0),
            float(r['wallet_used'] or 0)])
    return rows, len(found) > limit


PRODUCT_EXPORT_HEADER = COLUMNS + ['product_id']


def product_export_rows(conn, limit=MAX_EXPORT_ROWS):
    """One row per size/colour (or per product without them), in the import template's columns."""
    products = conn.execute('SELECT id, name, category, price, original_price, stock, description, image FROM products '
                            'ORDER BY category, name, id').fetchall()
    variants = {}
    for v in conn.execute('SELECT product_id, size, colour, sku, stock FROM product_variants WHERE is_active = 1 '
                          'ORDER BY product_id, sort_order, id').fetchall():
        variants.setdefault(v['product_id'], []).append(v)
    rows = []
    for p in products:
        image = p['image'] if p['image'] and p['image'] != DEFAULT_IMAGE else ''
        base = [p['name'], p['category'] or '', float(p['price']), float(p['original_price']) if p['original_price'] else None]
        for i, v in enumerate(variants.get(p['id']) or [None]):
            if v is None:
                rows.append(base + [p['stock'] or 0, p['description'] or '', '', '', '', image, p['id']])
            else:
                rows.append(base + [v['stock'] or 0, (p['description'] or '') if i == 0 else '', v['size'] or '', v['colour'] or '',
                                    v['sku'] or '', image if i == 0 else '', p['id']])
        if len(rows) >= limit:
            return rows[:limit], True
    return rows, False
