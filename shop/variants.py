"""Sizes and colours ("variants").

A product can have up to two options, Size and Colour. Each combination ("M · Black") is a row in
product_variants with its own stock. All variants sell at the product's price (v1), so the honest-price
history stays about one price.

When a product has active variants, products.stock is the total of their stock (kept in step here, in
one place) so listings, "sold out", low-stock badges, back-in-stock alerts and the dashboard keep working.
Variants removed by staff that appear in past orders are kept with is_active = 0, so old orders still
read right (order_items also keeps a text copy, variant_label).
"""
MAX_OPTION_LENGTH = 30
MAX_VARIANTS = 100
MAX_STOCK = 1_000_000


def variant_label(size, colour):
    """'M · Black', 'M', 'Black' or '' ."""
    return ' · '.join(v for v in ((size or '').strip(), (colour or '').strip()) if v)


def _clean(value):
    value = ' '.join((value or '').split())
    return value[:MAX_OPTION_LENGTH] or None


def load_variants(conn, product_id, active_only=True):
    sql = 'SELECT * FROM product_variants WHERE product_id = ?'
    if active_only:
        sql += ' AND is_active = 1'
    rows = [dict(r) for r in conn.execute(sql + ' ORDER BY sort_order, id', (product_id,)).fetchall()]
    for r in rows:
        r['label'] = variant_label(r['size'], r['colour'])
    return rows


def options_of(variants):
    """The sizes and colours on offer, in the order staff entered them."""
    sizes, colours = [], []
    for v in variants:
        if v['size'] and v['size'] not in sizes:
            sizes.append(v['size'])
        if v['colour'] and v['colour'] not in colours:
            colours.append(v['colour'])
    return {'sizes': sizes, 'colours': colours}


def choose_prompt(options):
    """'Please choose a size' / '... a colour' / '... a size and colour'."""
    parts = [name for name, values in (('size', options['sizes']), ('colour', options['colours'])) if values]
    return 'Please choose a ' + (' and '.join(parts) or 'size') + '.'


def has_variants(conn, product_id):
    return conn.execute('SELECT 1 FROM product_variants WHERE product_id = ? AND is_active = 1 LIMIT 1',
                        (product_id,)).fetchone() is not None


def sync_product_stock(conn, product_id):
    """Keep products.stock = total of the active variants (and the has_variants flag) in step.
    Returns the product's new stock if it has variants, else None (its own stock is untouched)."""
    row = conn.execute('SELECT COUNT(*), COALESCE(SUM(stock), 0) FROM product_variants WHERE product_id = ? AND is_active = 1',
                       (product_id,)).fetchone()
    count, total = row[0] or 0, int(row[1] or 0)
    if count:
        conn.execute('UPDATE products SET stock = ?, has_variants = 1 WHERE id = ?', (total, product_id))
        return total
    conn.execute('UPDATE products SET has_variants = 0 WHERE id = ?', (product_id,))
    return None


def resolve_choice(conn, product_id, form):
    """The variant a customer picked on a form (variant_id, or size + colour). Returns (variant, error).

    variant is None for products without sizes/colours. error is a message safe to show the customer.
    """
    variants = load_variants(conn, product_id)
    if not variants:
        return None, None
    raw_id = (form.get('variant_id') or '').strip()
    chosen = None
    if raw_id:
        try:
            chosen = next((v for v in variants if v['id'] == int(raw_id)), None)
        except ValueError:
            chosen = None
        if chosen is None:
            return None, 'That size/colour is no longer available. Please choose again.'
    else:
        size, colour = _clean(form.get('size')), _clean(form.get('colour'))
        opts = options_of(variants)
        if (opts['sizes'] and not size) or (opts['colours'] and not colour):
            return None, choose_prompt(opts)
        chosen = next((v for v in variants if (v['size'] or None) == (size if opts['sizes'] else None)
                       and (v['colour'] or None) == (colour if opts['colours'] else None)), None)
        if chosen is None:
            return None, 'That combination is not available. Please choose again.'
    if chosen['stock'] <= 0:
        return None, f"Sorry, {chosen['label']} is sold out. Please choose another."
    return chosen, None


# ---------------------------------------------------------------- stock in and out
def stock_of(conn, product_id, variant_id):
    """How many are left of a product, or of one of its sizes/colours."""
    row = conn.execute('SELECT stock FROM product_variants WHERE id = ? AND product_id = ?', (variant_id, product_id)).fetchone() \
        if variant_id else conn.execute('SELECT stock FROM products WHERE id = ?', (product_id,)).fetchone()
    return (row[0] or 0) if row else 0


def take_stock(conn, product_id, variant_id, quantity):
    """Take items out of stock in one step, only if enough is left. Returns False if not."""
    if variant_id:
        cur = conn.execute('''UPDATE product_variants SET stock = stock - ?
                              WHERE id = ? AND product_id = ? AND is_active = 1 AND stock >= ?''',
                           (quantity, variant_id, product_id, quantity))
        if cur.rowcount == 0:
            return False
        conn.execute('UPDATE products SET stock = CASE WHEN stock >= ? THEN stock - ? ELSE 0 END WHERE id = ?',
                     (quantity, quantity, product_id))
        return True
    if conn.execute('SELECT COALESCE(has_variants, 0) FROM products WHERE id = ?', (product_id,)).fetchone()[0]:
        # an order from before this product had sizes: we can't know which size to take
        return True
    return conn.execute('UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?',
                        (quantity, product_id, quantity)).rowcount == 1


def put_back_stock(conn, product_id, variant_id, quantity):
    """Return items to stock (order cancelled / payment failed)."""
    if variant_id:
        conn.execute('UPDATE product_variants SET stock = stock + ? WHERE id = ?', (quantity, variant_id))
        # the product total only counts sizes/colours still on sale
        conn.execute('''UPDATE products SET stock = stock + ? WHERE id = ?
                        AND EXISTS (SELECT 1 FROM product_variants WHERE id = ? AND is_active = 1)''',
                     (quantity, product_id, variant_id))
        return
    conn.execute('UPDATE products SET stock = stock + ? WHERE id = ? AND COALESCE(has_variants, 0) = 0',
                 (quantity, product_id))


# ---------------------------------------------------------------- admin form
def parse_admin_form(form):
    """Read the "Sizes & colours" section of the product form.

    Returns (rows, removed_ids, errors). rows are dicts: id (None for new), size, colour, sku, stock,
    stock_was (the stock shown when the form was opened, so sales in the meantime aren't overwritten).
    """
    errors, rows = [], []
    ids, sizes, colours = form.getlist('v_id'), form.getlist('v_size'), form.getlist('v_colour')
    skus, stocks, stocks_was = form.getlist('v_sku'), form.getlist('v_stock'), form.getlist('v_stock_was')
    removed = set()
    for raw in form.getlist('v_remove'):
        if raw.isdigit():
            removed.add(int(raw))
    n = max(len(ids), len(sizes), len(colours), len(skus), len(stocks))

    def at(seq, i):
        return seq[i] if i < len(seq) else ''
    for i in range(n):
        vid = at(ids, i).strip()
        vid = int(vid) if vid.isdigit() else None
        if vid in removed:
            continue
        size, colour, sku = _clean(at(sizes, i)), _clean(at(colours, i)), _clean(at(skus, i))
        raw_stock = at(stocks, i).strip()
        if vid is None and not (size or colour or sku or raw_stock):
            continue                                   # an empty new row
        if not (size or colour):
            errors.append(f'Row {i + 1}: enter a size or a colour (or tick Remove).')
            continue
        try:
            stock = int(raw_stock or 0)
            if stock < 0 or stock > MAX_STOCK:
                raise ValueError
        except ValueError:
            errors.append(f'{variant_label(size, colour)}: stock must be a whole number, 0 or more.')
            continue
        try:
            stock_was = int(at(stocks_was, i))
        except ValueError:
            stock_was = None
        rows.append({'id': vid, 'size': size, 'colour': colour, 'sku': sku, 'stock': stock, 'stock_was': stock_was})

    # Quick add: every combination of the sizes and colours typed in (stock 0, staff fill it in)
    q_sizes = [s for s in (_clean(x) for x in (form.get('quick_sizes') or '').split(',')) if s]
    q_colours = [c for c in (_clean(x) for x in (form.get('quick_colours') or '').split(',')) if c]
    have = {(variant_label(r['size'], r['colour'])).lower() for r in rows}
    for size in (q_sizes or [None]):
        for colour in (q_colours or [None]):
            if not (size or colour):
                continue
            key = variant_label(size, colour).lower()
            if key not in have:
                have.add(key)
                rows.append({'id': None, 'size': size, 'colour': colour, 'sku': None, 'stock': 0, 'stock_was': None})

    seen = set()
    for r in rows:
        key = variant_label(r['size'], r['colour']).lower()
        if key in seen:
            errors.append(f'{variant_label(r["size"], r["colour"])} is listed twice.')
        seen.add(key)
    if rows:
        with_size = sum(1 for r in rows if r['size'])
        with_colour = sum(1 for r in rows if r['colour'])
        if 0 < with_size < len(rows):
            errors.append('Give every row a size (or none of them), so customers can choose clearly.')
        if 0 < with_colour < len(rows):
            errors.append('Give every row a colour (or none of them), so customers can choose clearly.')
    if len(rows) > MAX_VARIANTS:
        errors.append(f'Use at most {MAX_VARIANTS} size/colour combinations.')
    return rows, removed, list(dict.fromkeys(errors))


def save_admin_variants(conn, product_id, rows, removed_ids):
    """Save parsed rows for a product. Returns the product's stock if it has variants, else None."""
    own = {r['id']: dict(r) for r in conn.execute('SELECT id, is_active FROM product_variants WHERE product_id = ?',
                                                   (product_id,)).fetchall()}
    for vid in removed_ids:
        if vid not in own:
            continue                                   # not this product's: ignore
        conn.execute('DELETE FROM carts WHERE variant_id = ?', (vid,))
        if conn.execute('SELECT 1 FROM order_items WHERE variant_id = ? LIMIT 1', (vid,)).fetchone():
            # in past orders: keep the row (hidden from the shop) so those orders still read right
            conn.execute('UPDATE product_variants SET is_active = 0, stock = 0 WHERE id = ?', (vid,))
        else:
            conn.execute('DELETE FROM product_variants WHERE id = ?', (vid,))
    for position, r in enumerate(rows):
        if r['id'] is not None and r['id'] in own:
            if r['stock_was'] is not None:
                # change by the difference, so items sold while the form was open aren't counted twice
                delta = r['stock'] - r['stock_was']
                conn.execute('''UPDATE product_variants SET size = ?, colour = ?, sku = ?, sort_order = ?, is_active = 1,
                                stock = CASE WHEN stock + ? < 0 THEN 0 ELSE stock + ? END WHERE id = ?''',
                             (r['size'], r['colour'], r['sku'], position, delta, delta, r['id']))
            else:
                conn.execute('''UPDATE product_variants SET size = ?, colour = ?, sku = ?, sort_order = ?, is_active = 1,
                                stock = ? WHERE id = ?''', (r['size'], r['colour'], r['sku'], position, r['stock'], r['id']))
        else:
            conn.execute('''INSERT INTO product_variants (product_id, size, colour, sku, stock, sort_order)
                            VALUES (?, ?, ?, ?, ?, ?)''', (product_id, r['size'], r['colour'], r['sku'], r['stock'], position))
    return sync_product_stock(conn, product_id)


def summaries(conn, product_ids):
    """{product_id: '4 sizes · 2 colours'} for the admin product list."""
    if not product_ids:
        return {}
    marks = ','.join('?' for _ in product_ids)
    out = {}
    for r in conn.execute(f'''SELECT product_id, COUNT(DISTINCT size) AS sizes, COUNT(DISTINCT colour) AS colours,
                                     SUM(CASE WHEN stock <= 0 THEN 1 ELSE 0 END) AS sold_out
                              FROM product_variants WHERE is_active = 1 AND product_id IN ({marks})
                              GROUP BY product_id''', list(product_ids)).fetchall():
        parts = []
        if r['sizes']:
            parts.append(f"{r['sizes']} size{'' if r['sizes'] == 1 else 's'}")
        if r['colours']:
            parts.append(f"{r['colours']} colour{'' if r['colours'] == 1 else 's'}")
        out[r['product_id']] = {'text': ' · '.join(parts), 'sold_out': r['sold_out'] or 0}
    return out
