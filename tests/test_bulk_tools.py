"""Bulk product upload (Excel/CSV, preview then import) and Excel/CSV downloads of orders and stock."""
import csv
import io
import re
import zipfile
from datetime import datetime, timedelta, timezone

import openpyxl
import pytest

import shop.bulk as bulk

KETTLE = 5          # "Electric Kettle", Home & Kitchen, KSh 2199, 8 in stock (seed data)
SHIRT = 3           # "Cotton T-Shirt", Fashion & Wear, KSh 899
HEADER = ['name', 'category', 'price', 'original_price', 'stock', 'description', 'size', 'colour', 'sku', 'image_url']


@pytest.fixture(autouse=True)
def preview_dir(app, tmp_path):
    app.config['BULK_IMPORT_DIR'] = str(tmp_path / 'bulk_imports')


@pytest.fixture
def admin(login):
    return login('admin', 'adminpass')


def csv_file(rows, header=HEADER, encoding='utf-8-sig'):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return io.BytesIO(buf.getvalue().encode(encoding))


def xlsx_file(rows, header=HEADER, sheet='Products'):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(header)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def upload(client, data, filename='products.csv'):
    return client.post('/admin/products/import', data={'file': (data, filename)}, content_type='multipart/form-data',
                       follow_redirects=True)


def token_of(page):
    m = re.search(r'name="token" value="([^"]+)"', page)
    return m.group(1) if m else None


def confirm(client, page):
    return client.post('/admin/products/import/confirm', data={'token': token_of(page), 'action': 'import'},
                       follow_redirects=True)


def row_block(page, line):
    """The preview table row for a spreadsheet row number (first table that lists it)."""
    m = re.search(r'data-label="Row">%d</td>(.*?)</tr>' % line, page, re.S)
    assert m, f'row {line} not in the preview'
    return m.group(1)


def count(db, sql, params=()):
    return db().execute(sql, params).fetchone()[0]


MIXED = [
    ['Jiko Smart Cooker', 'Home & Kitchen', '4,500', '', '7', 'Energy-saving charcoal jiko', '', '', '', ''],   # 2 dup (row 8)
    ['Electric Kettle', 'Home & Kitchen', 'KSh 1,999', '', '20', '', '', '', '', ''],                           # 3 update
    ['', 'Electronics', '100', '', '1', '', '', '', '', ''],                                                     # 4 no name
    ['Solar Lamp', 'Electronics', 'abc', '', '1', '', '', '', '', ''],                                           # 5 bad price
    ['Torch', 'Electronics', '300', '', '-2', '', '', '', '', ''],                                               # 6 negative stock
    ['Kikoy Wrap', 'Beachwear', '1200', '', '4', 'Cotton kikoy', '', '', '', ''],                                # 7 new, unknown category
    ['Jiko Smart Cooker', 'Home & Kitchen', '4,500', '', '7', '', '', '', '', ''],                               # 8 duplicate of 2
    ['Smartphone X2', 'Electronics', '24999', '', '3', '', '', '', '', ''],                                      # 9 no change
]


# ---------------------------------------------------------------- template
def test_template_downloads_in_both_formats(admin):
    r = admin.get('/admin/products/import/template.xlsx')
    assert r.status_code == 200
    assert r.headers['Content-Disposition'] == 'attachment; filename="products-template.xlsx"'
    assert r.headers['Cache-Control'] == 'no-store'
    wb = openpyxl.load_workbook(io.BytesIO(r.data))
    assert wb.sheetnames == ['Products', 'Instructions']
    rows = list(wb['Products'].iter_rows(values_only=True))
    assert list(rows[0]) == HEADER and len(rows) == 4
    assert rows[2][6:9] == ('M', 'Black', 'TS-M-BLK')
    assert any('honest' in (c.value or '') for c in wb['Instructions']['A'])

    r = admin.get('/admin/products/import/template.csv')
    assert r.status_code == 200 and r.mimetype == 'text/csv'
    assert 'products-template.csv' in r.headers['Content-Disposition'] and r.headers['Cache-Control'] == 'no-store'
    text = r.data.decode('utf-8-sig')
    lines = list(csv.reader(io.StringIO(text)))
    assert lines[0] == HEADER and len(lines) == 4


def test_template_example_rows_are_not_imported(admin, db):
    template = admin.get('/admin/products/import/template.xlsx').data
    page = upload(admin, io.BytesIO(template), 'products-template.xlsx').data.decode()
    assert 'Example row from the template' in page and 'There is nothing to import' in page


# ---------------------------------------------------------------- preview
def test_csv_preview_shows_new_update_and_error_rows_and_changes_nothing(admin, db):
    before = count(db, 'SELECT COUNT(*) FROM products')
    page = upload(admin, csv_file(MIXED)).data.decode()
    assert 'Check the import' in page and 'Nothing has changed yet' in page
    assert 'Skipped because row 8 of this product has a problem' in row_block(page, 2)   # a duplicate stops both
    assert 'Update' in row_block(page, 3)
    assert 'Name is missing' in row_block(page, 4)
    assert 'Price &#34;abc&#34; is not a number' in row_block(page, 5) or 'Price "abc" is not a number' in row_block(page, 5)
    assert 'Stock cannot be negative' in row_block(page, 6)
    assert 'New product' in row_block(page, 7) and 'New category' in row_block(page, 7)
    assert 'Duplicate of row 2' in row_block(page, 8)
    assert 'No change' in row_block(page, 9)
    assert 'Import 2 products' in page        # Kikoy (new) + Kettle (update)
    # nothing saved by the preview
    assert count(db, 'SELECT COUNT(*) FROM products') == before
    assert count(db, 'SELECT price FROM products WHERE id = ?', (KETTLE,)) == 2199


def test_xlsx_preview_reads_numbers_and_the_products_sheet(admin, db):
    rows = [['Maasai Shuka', 'Fashion & Wear', 1500, 1800, 12, 'Red tartan shuka', None, None, None, None],
            ['Electric Kettle', 'Home & Kitchen', 2199.0, None, 8.0, None, None, None, None, None],
            ['Bad Stock', 'Electronics', 100, None, 2.5, None, None, None, None, None]]
    page = upload(admin, xlsx_file(rows), 'stock.xlsx').data.decode()
    assert 'New product' in row_block(page, 2)
    assert 'No change' in row_block(page, 3)
    assert 'Stock must be a whole number' in row_block(page, 4)


def test_csv_in_windows_encoding_and_semicolons_is_read(admin):
    data = 'name;category;price;stock\nCaf\xe9 Mug;Home & Kitchen;350;4\n'.encode('cp1252')
    page = upload(admin, io.BytesIO(data)).data.decode()
    assert 'Café Mug' in page and 'New product' in row_block(page, 2)


# ---------------------------------------------------------------- import
def test_confirm_imports_and_logs(admin, db):
    page = upload(admin, csv_file(MIXED)).data.decode()
    done = confirm(admin, page).data.decode()
    assert 'Import finished' in done and '1 created, 1 updated, 5 skipped' in done
    kikoy = db().execute("SELECT price, stock, description, category, image FROM products WHERE name = 'Kikoy Wrap'").fetchall()
    assert kikoy == [(1200, 4, 'Cotton kikoy', 'Beachwear', 'uploads/default.jpg')]
    assert count(db, "SELECT COUNT(*) FROM products WHERE name = 'Jiko Smart Cooker'") == 0
    assert db().execute('SELECT price, stock FROM products WHERE id = ?', (KETTLE,)).fetchone() == (1999, 20)
    assert count(db, "SELECT COUNT(*) FROM products WHERE name IN ('Torch', 'Solar Lamp')") == 0
    log = db().execute("SELECT details FROM activity_logs WHERE action = 'Admin bulk import'").fetchone()[0]
    assert '1 created, 1 updated' in log
    # the preview can't be imported a second time
    again = confirm(admin, page).data.decode()
    assert 'expired or was already imported' in again
    assert count(db, "SELECT COUNT(*) FROM products WHERE name = 'Kikoy Wrap'") == 1


def test_price_update_goes_through_the_honest_price_history(admin, db):
    c = db()
    old = (datetime.now(timezone.utc) - timedelta(days=30)).strftime('%Y-%m-%d %H:%M:%S')
    c.execute('UPDATE price_history SET changed_at = ? WHERE product_id = ?', (old, KETTLE))
    c.commit()
    rows = [['Electric Kettle', 'Home & Kitchen', '1899', '2199', '', '', '', '', '', ''],
            ['Brand New Blender', 'Home & Kitchen', '2500', '3500', '5', '', '', '', '', '']]
    confirm(admin, upload(admin, csv_file(rows)).data.decode())
    hist = db().execute('SELECT price, original_price FROM price_history WHERE product_id = ? ORDER BY id', (KETTLE,)).fetchall()
    assert hist[-1] == (1899, 2199) and len(hist) == 2
    # the kettle really sold at 2199 for 30 days: its "was" price is verified and shows
    assert db().execute('SELECT original_price, was_price_verified, stock FROM products WHERE id = ?', (KETTLE,)).fetchone() == (2199, 1, 8)
    # a brand-new product's "was" price has no history: saved but not shown
    new = db().execute("SELECT id, original_price, was_price_verified FROM products WHERE name = 'Brand New Blender'").fetchone()
    assert new[1:] == (3500, 0)
    assert count(db, 'SELECT COUNT(*) FROM price_history WHERE product_id = ?', (new[0],)) == 1
    page = upload(admin, csv_file([])).data.decode()     # (no rows) - just make sure the app still answers
    assert 'no product rows' in page


def test_rows_with_same_name_and_category_become_sizes_and_colours(admin, db):
    rows = [['Polo Shirt', 'Fashion & Wear', '1200', '', '4', 'Pique polo', 'M', 'Navy', 'PO-M-NV', ''],
            ['Polo Shirt', 'Fashion & Wear', '1200', '', '6', '', 'L', 'Navy', 'PO-L-NV', ''],
            ['polo shirt', 'fashion & wear', '', '', '0', '', 'XL', 'Navy', '', '']]
    page = upload(admin, csv_file(rows)).data.decode()
    assert page.count('New product') >= 3 and 'Import 1 product' in page
    confirm(admin, page)
    pid, stock, has = db().execute("SELECT id, stock, has_variants FROM products WHERE name = 'Polo Shirt'").fetchone()
    assert (stock, has) == (10, 1)
    assert db().execute('SELECT size, colour, sku, stock FROM product_variants WHERE product_id = ? ORDER BY sort_order',
                        (pid,)).fetchall() == [('M', 'Navy', 'PO-M-NV', 4), ('L', 'Navy', 'PO-L-NV', 6), ('XL', 'Navy', None, 0)]

    # Stock-take: update by SKU (even with a typo in the name), add a size; products.stock stays the total
    rows = [['Polo Shirt (navy)', 'Fashion & Wear', '1200', '', '9', '', 'M', 'Navy', 'PO-M-NV', ''],
            ['Polo Shirt (navy)', 'Fashion & Wear', '1200', '', '2', '', 'S', 'Navy', 'PO-S-NV', '']]
    page = upload(admin, csv_file(rows)).data.decode()
    assert 'Matched by SKU to &#34;Polo Shirt&#34;' in page or 'Matched by SKU to "Polo Shirt"' in page
    assert 'Update' in row_block(page, 2) and 'New size/colour' in row_block(page, 3)
    confirm(admin, page)
    assert db().execute('SELECT stock FROM products WHERE id = ?', (pid,)).fetchone()[0] == 9 + 6 + 0 + 2
    assert count(db, "SELECT COUNT(*) FROM products WHERE name LIKE 'Polo Shirt%'") == 1


def test_variant_clashes_are_errors(admin, db):
    rows = [['Kitenge Dress', 'Fashion & Wear', '2500', '', '3', '', 'M', 'Red', 'KD-1', ''],
            ['Kitenge Dress', 'Fashion & Wear', '2500', '', '3', '', 'M', 'Red', 'KD-2', ''],     # same size/colour
            ['Kitenge Dress', 'Fashion & Wear', '2700', '', '3', '', 'L', 'Red', 'KD-3', ''],     # different price
            ['Kitenge Dress', 'Fashion & Wear', '2500', '', '3', '', '', '', '', ''],             # no size/colour
            ['Ankara Bag', 'Fashion & Wear', '900', '', '3', '', 'One size', 'Blue', 'KD-1', '']]  # SKU used twice
    page = upload(admin, csv_file(rows)).data.decode()
    assert 'Duplicate: M · Red is also on row 2' in page
    assert 'sell at one price' in row_block(page, 4)
    assert 'Give this row a size or colour' in row_block(page, 5)
    assert 'SKU KD-1 is also on row 2' in row_block(page, 6)
    assert 'There is nothing to import' in page


def test_import_is_one_transaction(admin, db, monkeypatch):
    real = bulk.apply_price_change
    calls = []

    def broken(conn, product_id, *args):
        calls.append(product_id)
        if len(calls) == 3:
            conn.execute('INSERT INTO no_such_table (x) VALUES (1)')      # a real database error on the last product
        return real(conn, product_id, *args)
    monkeypatch.setattr(bulk, 'apply_price_change', broken)
    before = db().execute('SELECT COUNT(*), SUM(stock) FROM products').fetchone()
    history = count(db, 'SELECT COUNT(*) FROM price_history')
    rows = [['Electric Kettle', 'Home & Kitchen', '1500', '', '99', '', '', '', '', ''],
            ['Tea Flask', 'Home & Kitchen', '800', '', '5', '', '', '', '', ''],
            ['Cooking Pot', 'Home & Kitchen', '1100', '', '5', '', '', '', '', '']]
    done = confirm(admin, upload(admin, csv_file(rows)).data.decode()).data.decode()
    assert len(calls) == 3 and 'nothing was saved' in done
    assert db().execute('SELECT COUNT(*), SUM(stock) FROM products').fetchone() == before
    assert db().execute('SELECT price, stock FROM products WHERE id = ?', (KETTLE,)).fetchone() == (2199, 8)
    assert count(db, 'SELECT COUNT(*) FROM price_history') == history
    assert count(db, "SELECT COUNT(*) FROM activity_logs WHERE action = 'Admin bulk import failed'") == 1


def test_image_url_must_be_an_existing_upload(admin, db, app):
    import os
    name = 'bulk_test_photo.jpg'
    path = os.path.join(app.config['UPLOAD_FOLDER'], name)
    with open(path, 'wb') as f:
        f.write(b'\xff\xd8\xff fake')
    try:
        rows = [['Photo One', 'Electronics', '100', '', '1', '', '', '', '', f'uploads/{name}'],
                ['Photo Two', 'Electronics', '100', '', '1', '', '', '', '', '../../shop/config.py'],
                ['Photo Three', 'Electronics', '100', '', '1', '', '', '', '', 'https://evil.example/x.jpg']]
        page = upload(admin, csv_file(rows)).data.decode()
        assert 'ignored' in row_block(page, 3) and 'ignored' in row_block(page, 4)
        confirm(admin, page)
        assert count(db, "SELECT image FROM products WHERE name = 'Photo One'") == f'uploads/{name}'
        assert count(db, "SELECT image FROM products WHERE name = 'Photo Two'") == 'uploads/default.jpg'
    finally:
        os.remove(path)


# ---------------------------------------------------------------- bad files and access
@pytest.mark.parametrize('data,filename,message', [
    (b'x' * (bulk.MAX_UPLOAD_BYTES + 1), 'big.csv', 'too big'),
    (b'\x89PNG\r\n\x1a\n' + b'\x00' * 100, 'photo.xlsx', 'not a real Excel'),
    (b'PK\x03\x04garbage', 'broken.xlsx', 'not a real Excel'),
    (b'MZ\x90\x00\x03\x00\x00\x00', 'tool.csv', 'not a CSV text file'),
    (b'name,price\nA,1\n', 'products.exe', 'Upload an Excel file'),
    (b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1' + b'\x00' * 50, 'old.xls', 'old Excel file'),
    (b'', 'empty.csv', 'empty'),
    (b'price,stock\n1,2\n', 'noname.csv', 'column names'),
])
def test_bad_files_are_rejected(admin, data, filename, message):
    page = upload(admin, io.BytesIO(data), filename).data.decode()
    assert message in page and 'Upload your file' in page


def test_zip_that_is_not_a_workbook_and_too_many_rows_are_rejected(admin):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('hello.txt', 'hi')
    page = upload(admin, io.BytesIO(buf.getvalue()), 'fake.xlsx').data.decode()
    assert 'not a real Excel' in page
    rows = [[f'Item {i}', 'Electronics', '10', '', '1', '', '', '', '', ''] for i in range(bulk.MAX_ROWS + 1)]
    page = upload(admin, csv_file(rows)).data.decode()
    assert 'more than 2,000 rows' in page


def test_non_admins_are_refused(login, app, db):
    jane = login('jane', 'janepass')
    guest = app.test_client()
    for client in (jane, guest):
        for url in ('/admin/products/import', '/admin/products/import/template.xlsx', '/admin/products/export.xlsx',
                    '/admin/orders/export.xlsx', '/admin/orders/export.csv'):
            r = client.get(url)
            assert r.status_code == 302 and 'attachment' not in r.headers.get('Content-Disposition', '')
        r = client.post('/admin/products/import', data={'file': (csv_file(MIXED), 'p.csv')}, content_type='multipart/form-data')
        assert r.status_code == 302
        r = client.post('/admin/products/import/confirm', data={'token': 'x' * 32, 'action': 'import'})
        assert r.status_code == 302
    assert count(db, "SELECT COUNT(*) FROM products WHERE name = 'Jiko Smart Cooker'") == 0


def test_preview_belongs_to_the_admin_who_uploaded_it(admin, app, db, login):
    from werkzeug.security import generate_password_hash
    c = db()
    c.execute("INSERT INTO users(username,email,password_hash,is_admin,confirmed) VALUES('boss','boss@example.com',?,1,1)",
              (generate_password_hash('bosspass1'),))
    c.commit()
    page = upload(admin, csv_file(MIXED)).data.decode()
    other = login('boss', 'bosspass1')
    r = other.post('/admin/products/import/confirm', data={'token': token_of(page), 'action': 'import'}, follow_redirects=True)
    assert 'expired or was already imported' in r.data.decode()
    r = admin.post('/admin/products/import/confirm', data={'token': '../../secret_key', 'action': 'import'}, follow_redirects=True)
    assert 'expired' in r.data.decode()
    assert count(db, "SELECT COUNT(*) FROM products WHERE name = 'Jiko Smart Cooker'") == 0


def test_csrf_is_required(app, login):
    app.config['WTF_CSRF_ENABLED'] = True
    admin = login('admin', 'adminpass')        # (login itself has no token: create the session first)
    r = admin.post('/admin/products/import', data={'file': (csv_file(MIXED), 'p.csv')}, content_type='multipart/form-data')
    assert r.status_code in (302, 400)
    assert b'Check the import' not in r.data


# ---------------------------------------------------------------- exports
@pytest.fixture
def orders(db):
    """Three orders: a Processing gift with a T-shirt size, a Delivered one, and a Processing one with a formula name."""
    c = db()
    jane = c.execute("SELECT id FROM users WHERE username = 'jane'").fetchone()[0]
    c.execute("INSERT INTO product_variants (product_id, size, colour, sku, stock) VALUES (?, 'M', 'Black', 'TS-M-BK', 5)", (SHIRT,))
    vid = c.execute('SELECT id FROM product_variants WHERE sku = ?', ('TS-M-BK',)).fetchone()[0]
    made = []
    for when, status, name, phone, gift, sender in [
            ('2026-12-05 21:30:00', 'Processing', 'Mama Wanjiku', '0722000111', 1, 'Jane W'),
            ('2026-12-04 08:00:00', 'Delivered', 'Peter Otieno', '0733000222', 0, None),
            ('2026-12-03 10:00:00', 'Processing', '=HYPERLINK("http://evil.example","Click")', '+254700000333', 0, None)]:
        c.execute('''INSERT INTO orders (user_id, order_date, subtotal, delivery_fee, total_amount, status, payment_method,
                     shipping_address, contact_name, contact_phone, delivery_method, delivery_zone, is_gift, sender_name, sender_phone)
                     VALUES (?, ?, 1798, 150, 1948, ?, 'Cash on Delivery', 'Moi Avenue, Nairobi', ?, ?, 'delivery', 'Nairobi CBD', ?, ?, ?)''',
                  (jane, when, status, name, phone, gift, sender, '0712345678' if gift else None))
        oid = c.execute('SELECT MAX(id) FROM orders').fetchone()[0]
        made.append(oid)
        c.execute('INSERT INTO order_items (order_id, product_id, quantity, price, variant_id, variant_label) VALUES (?, ?, 2, 899, ?, ?)',
                  (oid, SHIRT, vid, 'M · Black'))
        c.execute('INSERT INTO order_items (order_id, product_id, quantity, price) VALUES (?, ?, 1, 2199)', (oid, KETTLE))
    c.commit()
    return made


def test_order_export_has_the_filtered_orders_one_row_per_item(admin, orders):
    r = admin.get('/admin/orders/export.xlsx?status=Processing')
    assert r.status_code == 200
    assert r.headers['Content-Disposition'].startswith('attachment; filename="orders-') and r.headers['Cache-Control'] == 'no-store'
    assert re.search(r'orders-\d{4}-\d{2}-\d{2}\.xlsx', r.headers['Content-Disposition'])
    ws = openpyxl.load_workbook(io.BytesIO(r.data))['Orders']
    rows = list(ws.iter_rows(values_only=True))
    assert list(rows[0]) == bulk.ORDER_EXPORT_HEADER
    body = [dict(zip(rows[0], row)) for row in rows[1:]]
    assert {b['Order'] for b in body} == {orders[0], orders[2]} and len(body) == 4
    gift = [b for b in body if b['Order'] == orders[0]]
    assert gift[0]['Date (Nairobi)'] == datetime(2026, 12, 6, 0, 30)          # 21:30 UTC = 00:30 next day in Nairobi
    assert gift[0]['Product'] == 'Cotton T-Shirt' and gift[0]['Size / colour'] == 'M · Black' and gift[0]['SKU'] == 'TS-M-BK'
    assert (gift[0]['Qty'], gift[0]['Unit price'], gift[0]['Line total']) == (2, 899, 1798)
    assert (gift[0]['Order total'], gift[0]['Delivery fee'], gift[0]['Gift']) == (1948, 150, 'Yes')
    assert (gift[0]['Customer'], gift[0]['Phone'], gift[0]['Recipient']) == ('Jane W', '0712345678', 'Mama Wanjiku')
    assert gift[1]['Product'] == 'Electric Kettle' and gift[1]['Size / colour'] is None

    # search filter, CSV
    r = admin.get('/admin/orders/export.csv?q=Peter')
    assert r.status_code == 200 and r.mimetype == 'text/csv' and 'attachment' in r.headers['Content-Disposition']
    lines = list(csv.reader(io.StringIO(r.data.decode('utf-8-sig'))))
    assert lines[0] == bulk.ORDER_EXPORT_HEADER and len(lines) == 3
    assert {line[0] for line in lines[1:]} == {str(orders[1])} and lines[1][3] == 'Peter Otieno'


def test_exports_neutralise_formulas(admin, orders, db):
    r = admin.get('/admin/orders/export.csv?status=Processing')
    lines = list(csv.reader(io.StringIO(r.data.decode('utf-8-sig'))))
    evil = [line for line in lines if line[0] == str(orders[2])][0]
    assert evil[3] == '\'=HYPERLINK("http://evil.example","Click")' and evil[4] == "'+254700000333"

    r = admin.get('/admin/orders/export.xlsx?status=Processing')
    wb = openpyxl.load_workbook(io.BytesIO(r.data))
    cells = [row for row in wb['Orders'].iter_rows() if row[0].value == orders[2]][0]
    assert cells[3].value == '=HYPERLINK("http://evil.example","Click")'
    assert cells[3].data_type == 's' and cells[3].quotePrefix          # text, not a formula
    raw = zipfile.ZipFile(io.BytesIO(r.data)).read('xl/worksheets/sheet1.xml').decode()
    assert '<f>' not in raw

    for formula in ('=1+2', '+SUM(A1)', '-2+3', '@cmd', '\tx', '\rx'):
        assert bulk.csv_safe(formula) == "'" + formula
    assert bulk.csv_safe('Mama Wanjiku') == 'Mama Wanjiku' and bulk.csv_safe(-5) == -5


def test_product_export_is_a_stock_sheet_that_imports_back_unchanged(admin, db):
    c = db()
    for i, (size, stock) in enumerate([('M', 3), ('L', 4)]):
        c.execute("INSERT INTO product_variants (product_id, size, colour, sku, stock, sort_order) VALUES (?, ?, 'White', ?, ?, ?)",
                  (SHIRT, size, f'TS-{size}', stock, i))
    c.execute('UPDATE products SET stock = 7, has_variants = 1 WHERE id = ?', (SHIRT,))
    c.execute("UPDATE products SET name = '=cmd|evil' WHERE id = 7")
    c.commit()
    r = admin.get('/admin/products/export.xlsx')
    assert r.status_code == 200 and re.search(r'products-stock-\d{4}-\d{2}-\d{2}\.xlsx', r.headers['Content-Disposition'])
    assert r.headers['Cache-Control'] == 'no-store'
    wb = openpyxl.load_workbook(io.BytesIO(r.data))
    rows = list(wb['Products'].iter_rows(values_only=True))
    assert list(rows[0]) == HEADER + ['product_id']
    shirts = [row for row in rows[1:] if row[10] == SHIRT]
    assert [(s[6], s[7], s[8], s[4]) for s in shirts] == [('M', 'White', 'TS-M', 3), ('L', 'White', 'TS-L', 4)]
    assert len(rows) - 1 == count(db, 'SELECT COUNT(*) FROM products') + 1     # the shirt has two rows
    evil = [row for row in wb['Products'].iter_rows() if row[10].value == 7][0][0]
    assert evil.data_type == 's' and evil.quotePrefix

    # Re-import the sheet as it is: every row is "no change"
    page = upload(admin, io.BytesIO(r.data), 'products-stock.xlsx').data.decode()
    assert 'There is nothing to import' in page and 'The shop already matches this file' in page
    assert 'Rows with problems (' not in page

    # Change one size's stock in the sheet: only that is updated, product total follows
    ws = wb['Products']
    for row in ws.iter_rows(min_row=2):
        if row[8].value == 'TS-L':
            row[4].value = 10
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    page = upload(admin, buf, 'products-stock.xlsx').data.decode()
    assert 'Import 1 product' in page
    confirm(admin, page)
    assert db().execute('SELECT stock FROM products WHERE id = ?', (SHIRT,)).fetchone()[0] == 13
