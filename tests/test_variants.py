"""Sizes and colours (product variants): admin, product page, cart, checkout, stock, order pages, deals, migration."""
import json

import pytest
from werkzeug.security import generate_password_hash

from conftest import PG_URL
from shop.delivery import rider_token
from shop.extensions import mail
from shop.gifts import gift_token

SHIRT = 3          # "Cotton T-Shirt" in the seed data (40 in stock, KSh 899)
XHR = {'X-Requested-With': 'XMLHttpRequest'}


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


def edit_product(admin, pid=SHIRT, rows=(), quick_sizes='', quick_colours='', remove=(), stock=40):
    """Save the admin product form with a "Sizes & colours" section.
    rows: (id or '', size, colour, sku, stock, stock_was or '')"""
    data = {'name': 'Cotton T-Shirt', 'price': '899', 'original_price': '', 'category': 'Fashion & Wear',
            'stock': str(stock), 'description': 'Soft tee', 'quick_sizes': quick_sizes, 'quick_colours': quick_colours,
            'v_id': [str(r[0]) for r in rows], 'v_size': [r[1] for r in rows], 'v_colour': [r[2] for r in rows],
            'v_sku': [r[3] for r in rows], 'v_stock': [str(r[4]) for r in rows], 'v_stock_was': [str(r[5]) for r in rows],
            'v_remove': [str(v) for v in remove]}
    return admin.post(f'/admin/products/edit/{pid}', data=data, content_type='multipart/form-data', follow_redirects=True)


def variant_id(db, size, colour, pid=SHIRT):
    return db().execute('SELECT id FROM product_variants WHERE product_id = ? AND size = ? AND colour = ?',
                        (pid, size, colour)).fetchone()[0]


def stock_of(db, vid):
    return db().execute('SELECT stock FROM product_variants WHERE id = ?', (vid,)).fetchone()[0]


def product_stock(db, pid=SHIRT):
    return db().execute('SELECT stock FROM products WHERE id = ?', (pid,)).fetchone()[0]


@pytest.fixture
def shirt(db):
    """T-shirt in M/L × Black/White: M·Black 1, M·White 3, L·Black 5, L·White 0 (total 9)."""
    c = db()
    for i, (size, colour, stock) in enumerate([('M', 'Black', 1), ('M', 'White', 3), ('L', 'Black', 5), ('L', 'White', 0)]):
        c.execute('INSERT INTO product_variants (product_id, size, colour, sku, stock, sort_order) VALUES (?, ?, ?, ?, ?, ?)',
                  (SHIRT, size, colour, f'TS-{size}-{colour[:2].upper()}', stock, i))
    c.execute('UPDATE products SET stock = 9, has_variants = 1 WHERE id = ?', (SHIRT,))
    c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES('amos','amos@example.com',?,1)",
              (generate_password_hash('pass1234'),))
    c.commit()
    return {k: variant_id(db, *k.split('-')) for k in ('M-Black', 'M-White', 'L-Black', 'L-White')}


def checkout(client, db, payment='Cash on Delivery', **extra):
    return client.post('/checkout', data={'contact_name': 'Jane W', 'contact_phone': '0712345678',
                                          'delivery_zone': zone_id(db, 'Nairobi CBD'), 'shipping_address': 'Moi Ave',
                                          'payment_method': payment, **extra})


# ---------------------------------------------------------------- admin
def test_admin_quick_add_creates_every_combination_and_stock_is_the_total(login, db):
    admin = login('admin', 'adminpass')
    page = edit_product(admin, quick_sizes='S, M, L, XL', quick_colours='Black, White').data
    assert b'Product updated successfully' in page
    rows = db().execute('SELECT size, colour, stock FROM product_variants WHERE product_id = ? ORDER BY sort_order',
                        (SHIRT,)).fetchall()
    assert len(rows) == 8 and rows[0] == ('S', 'Black', 0) and rows[-1] == ('XL', 'White', 0)
    assert b'0 in stock, so customers can&#39;t buy this product' in page      # not silently "sold out"
    assert db().execute('SELECT stock, has_variants FROM products WHERE id = ?', (SHIRT,)).fetchone() == (0, 1)

    form = admin.get(f'/admin/products/edit/{SHIRT}').data.decode()
    assert 'Sizes &amp; colours' in form and 'All sizes and colours sell at the product' in form
    assert 'value="XL"' in form and 'readonly' in form          # stock is the total, not typed in
    # Fill in the stock of two of them: the product's stock becomes the total
    rows = [(vid, s, c, '', 0, 0) for vid, s, c in
            db().execute('SELECT id, size, colour FROM product_variants WHERE product_id = ? ORDER BY sort_order', (SHIRT,)).fetchall()]
    rows[2] = (rows[2][0], 'M', 'Black', 'TS-M-BK', 4, 0)
    rows[3] = (rows[3][0], 'M', 'White', '', 6, 0)
    edit_product(admin, rows=rows)
    assert product_stock(db) == 10
    assert db().execute("SELECT sku FROM product_variants WHERE size='M' AND colour='Black'").fetchone()[0] == 'TS-M-BK'

    listing = admin.get('/admin/products?q=Cotton').data.decode()
    assert '4 sizes · 2 colours' in listing and '6 sold out' in listing


def test_admin_stock_edit_keeps_sales_made_while_the_form_was_open(login, db, shirt):
    admin = login('admin', 'adminpass')
    rows = [(shirt['M-Black'], 'M', 'Black', '', 1, 1), (shirt['M-White'], 'M', 'White', '', 10, 3),
            (shirt['L-Black'], 'L', 'Black', '', 5, 5), (shirt['L-White'], 'L', 'White', '', 0, 0)]
    c = db(); c.execute('UPDATE product_variants SET stock = 2 WHERE id = ?', (shirt['M-White'],)); c.commit()   # 1 sold meanwhile
    edit_product(admin, rows=rows)                       # staff added 7 (3 -> 10 on their screen)
    assert stock_of(db, shirt['M-White']) == 9 and product_stock(db) == 15


def test_admin_rejects_duplicates_and_mixed_rows_without_saving(login, db, shirt):
    admin = login('admin', 'adminpass')
    page = edit_product(admin, rows=[('', 'M', 'Black', '', 2, ''), ('', 'm', 'black', '', 1, '')]).data.decode()
    assert 'listed twice' in page
    page = edit_product(admin, rows=[('', 'S', 'Red', '', 2, ''), ('', '', 'Blue', '', 1, '')]).data.decode()
    assert 'Give every row a size' in page
    page = edit_product(admin, rows=[('', 'S', 'Red', '', -2, '')]).data.decode()
    assert 'stock must be a whole number' in page
    assert db().execute('SELECT COUNT(*) FROM product_variants WHERE product_id = ?', (SHIRT,)).fetchone()[0] == 4


def test_removing_a_variant_keeps_past_orders_readable(login, db, shirt):
    jane = login('jane', 'janepass')
    jane.post(f'/cart/add/{SHIRT}', data={'quantity': 1, 'variant_id': shirt['M-Black']})
    checkout(jane, db)
    order = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    admin = login('admin', 'adminpass')
    rows = [(shirt['M-White'], 'M', 'White', '', 3, 3), (shirt['L-Black'], 'L', 'Black', '', 5, 5)]
    edit_product(admin, rows=rows, remove=[shirt['M-Black'], shirt['L-White']])
    # M·Black is in an order: kept but hidden; L·White never sold: deleted
    assert db().execute('SELECT is_active FROM product_variants WHERE id = ?', (shirt['M-Black'],)).fetchone()[0] == 0
    assert db().execute('SELECT COUNT(*) FROM product_variants WHERE id = ?', (shirt['L-White'],)).fetchone()[0] == 0
    assert product_stock(db) == 8
    assert 'M · Black' in jane.get(f'/orders/{order}').data.decode()
    assert 'M · Black' in admin.get(f'/admin/orders/{order}').data.decode()
    assert 'M · Black' not in jane.get(f'/product/{SHIRT}').data.decode()
    # the removed size can't be bought, even by sending its id
    r = jane.post(f'/cart/add/{SHIRT}', data={'quantity': 1, 'variant_id': shirt['M-Black']}, headers=XHR)
    assert r.status_code == 400 and 'no longer available' in r.get_json()['message']


# ---------------------------------------------------------------- product page and cart
def test_product_page_shows_chips_and_requires_a_choice(login, db, shirt):
    jane = login('jane', 'janepass')
    page = jane.get(f'/product/{SHIRT}').data.decode()
    assert 'class="variant-picker"' in page and 'name="size"' in page and 'name="colour"' in page
    assert 'js/variants.js' in page and 'Choose size &amp; colour' in page          # phone buy bar
    data = json.loads(page.split("data-variants='")[1].split("'")[0])
    assert {(v['label'], v['stock']) for v in data} >= {('M · Black', 1), ('L · White', 0)}

    r = jane.post(f'/cart/add/{SHIRT}', data={'quantity': 1}, headers=XHR)
    assert r.status_code == 400 and r.get_json()['message'] == 'Please choose a size and colour.'
    r = jane.post(f'/cart/add/{SHIRT}', data={'quantity': 1})                        # without JavaScript
    assert r.status_code == 302 and r.headers['Location'].endswith(f'/product/{SHIRT}')
    assert db().execute('SELECT COUNT(*) FROM carts').fetchone()[0] == 0
    # sold out, another product's variant, nonsense
    assert 'sold out' in jane.post(f'/cart/add/{SHIRT}', data={'variant_id': shirt['L-White']}, headers=XHR).get_json()['message']
    c = db(); c.execute("INSERT INTO product_variants (product_id, size, stock) VALUES (4, '42', 3)"); c.commit()
    other = db().execute('SELECT id FROM product_variants WHERE product_id = 4').fetchone()[0]
    assert jane.post(f'/cart/add/{SHIRT}', data={'variant_id': other}, headers=XHR).status_code == 400
    assert jane.post(f'/cart/add/{SHIRT}', data={'variant_id': 'x'}, headers=XHR).status_code == 400
    # more than that size has left
    r = jane.post(f'/cart/add/{SHIRT}', data={'quantity': 2, 'variant_id': shirt['M-Black']}, headers=XHR)
    assert r.status_code == 400 and 'Only 1 left' in r.get_json()['message'] and 'M · Black' in r.get_json()['message']
    # size + colour without the script works too
    r = jane.post(f'/cart/add/{SHIRT}', data={'quantity': 1, 'size': 'L', 'colour': 'Black'}, headers=XHR)
    assert r.get_json()['success'] and 'L · Black' in r.get_json()['message']
    # wishlist stays product-level
    jane.post(f'/wishlist/add/{SHIRT}')
    assert db().execute('SELECT COUNT(*) FROM wishlists WHERE product_id = ?', (SHIRT,)).fetchone()[0] == 1


def test_each_size_is_its_own_cart_line(login, db, shirt):
    jane = login('jane', 'janepass')
    jane.post(f'/cart/add/{SHIRT}', data={'quantity': 1, 'variant_id': shirt['M-White']})
    jane.post(f'/cart/add/{SHIRT}', data={'quantity': 2, 'variant_id': shirt['L-Black']})
    jane.post(f'/cart/add/{SHIRT}', data={'quantity': 1, 'variant_id': shirt['M-White']})
    lines = db().execute('SELECT id, variant_id, quantity FROM carts ORDER BY id').fetchall()
    assert [(v, q) for _, v, q in lines] == [(shirt['M-White'], 2), (shirt['L-Black'], 2)]
    page = jane.get('/cart').data.decode()
    assert 'M · White' in page and 'L · Black' in page and page.count('class="cart-item"') == 2
    # update and remove work on one line, not the whole product
    m_line, l_line = lines[0][0], lines[1][0]
    jane.post(f'/cart/line/{m_line}/update', data={'quantity': 5})                     # only 3 of M·White
    assert db().execute('SELECT quantity FROM carts WHERE id = ?', (m_line,)).fetchone()[0] == 3
    jane.post(f'/cart/line/{m_line}/update', data={'quantity': 1})
    jane.post(f'/cart/line/{m_line}/update', data={'quantity': 3})
    assert db().execute('SELECT quantity FROM carts WHERE id = ?', (m_line,)).fetchone()[0] == 3
    jane.post(f'/cart/line/{l_line}/remove')
    assert db().execute('SELECT COUNT(*) FROM carts').fetchone()[0] == 1
    # someone else's cart line can't be touched
    amos = login('amos', 'pass1234')
    amos.post(f'/cart/line/{m_line}/remove')
    assert db().execute('SELECT COUNT(*) FROM carts').fetchone()[0] == 1


# ---------------------------------------------------------------- checkout and stock
def test_checkout_takes_stock_from_the_chosen_size_and_shows_it_everywhere(app, login, db, shirt):
    jane = login('jane', 'janepass')
    jane.post(f'/cart/add/{SHIRT}', data={'quantity': 2, 'variant_id': shirt['M-White']})
    jane.post(f'/cart/add/{SHIRT}', data={'quantity': 1, 'variant_id': shirt['L-Black']})
    assert 'M · White' in jane.get('/checkout').data.decode()
    with mail.record_messages() as outbox:
        r = checkout(jane, db, is_gift='y', recipient_name='Mama Wanjiru', recipient_phone='0722000111')
    assert r.status_code == 302
    order = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    assert stock_of(db, shirt['M-White']) == 1 and stock_of(db, shirt['L-Black']) == 4 and product_stock(db) == 6
    items = db().execute('SELECT variant_id, variant_label, quantity FROM order_items WHERE order_id = ? ORDER BY id', (order,)).fetchall()
    assert items == [(shirt['M-White'], 'M · White', 2), (shirt['L-Black'], 'L · Black', 1)]
    assert 'M · White' in outbox[0].body and 'L · Black' in outbox[0].html

    assert 'M · White' in jane.get(f'/orders/{order}?placed=1').data.decode()
    assert 'M · White' in jane.get('/orders').data.decode()
    admin = login('admin', 'adminpass')
    admin_page = admin.get(f'/admin/orders/{order}').data.decode()
    assert 'class="pack-variant"' in admin_page and 'L · Black' in admin_page and 'TS-L-BL' in admin_page
    assert 'Check the size/colour as you pack' in admin_page
    admin.post(f'/admin/orders/update_status/{order}', data={'status': 'Shipped'})     # the rider sees items once it's out
    with app.test_request_context():
        rider, gift = f'/deliver/{rider_token(order)}', f'/gift/{gift_token(order)}'
    assert '(M · White)' in app.test_client().get(rider).data.decode()
    assert 'L · Black' in app.test_client().get(gift).data.decode()


def test_the_last_item_of_a_size_cannot_be_sold_twice(login, db, shirt):
    jane, amos = login('jane', 'janepass'), login('amos', 'pass1234')
    for client in (jane, amos):
        client.post(f'/cart/add/{SHIRT}', data={'quantity': 1, 'variant_id': shirt['M-Black']})   # only 1 left
    assert checkout(jane, db).status_code == 302
    r = checkout(amos, db, )
    assert r.status_code == 302 and r.headers['Location'].endswith('/cart')                   # stock checked first
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 1
    assert stock_of(db, shirt['M-Black']) == 0 and product_stock(db) == 8
    # even if the cart check is passed (two at once), the stock update itself refuses
    from shop.db import get_db_connection
    from shop.variants import take_stock
    with login('admin', 'adminpass').application.app_context():
        with get_db_connection() as conn:
            assert take_stock(conn, SHIRT, shirt['M-Black'], 1) is False
    assert stock_of(db, shirt['M-Black']) == 0


def test_cancel_puts_stock_back_to_the_size_once_and_reopen_takes_it_again(login, db, shirt):
    jane = login('jane', 'janepass')
    jane.post(f'/cart/add/{SHIRT}', data={'quantity': 2, 'variant_id': shirt['L-Black']})
    checkout(jane, db)
    order = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    assert stock_of(db, shirt['L-Black']) == 3 and product_stock(db) == 7
    admin = login('admin', 'adminpass')
    for _ in range(2):                                     # double-click: counted once
        admin.post(f'/admin/orders/update_status/{order}', data={'status': 'Cancelled'})
    assert stock_of(db, shirt['L-Black']) == 5 and product_stock(db) == 9
    assert stock_of(db, shirt['M-White']) == 3             # other sizes untouched
    admin.post(f'/admin/orders/update_status/{order}', data={'status': 'Processing'})
    assert stock_of(db, shirt['L-Black']) == 3 and product_stock(db) == 7
    # reopening when that size has run out is refused
    admin.post(f'/admin/orders/update_status/{order}', data={'status': 'Cancelled'})
    c = db(); c.execute('UPDATE product_variants SET stock = 1 WHERE id = ?', (shirt['L-Black'],)); c.execute('UPDATE products SET stock = 5 WHERE id = ?', (SHIRT,)); c.commit()
    page = admin.post(f'/admin/orders/update_status/{order}', data={'status': 'Processing'}, follow_redirects=True).data.decode()
    assert 'Not enough stock of Cotton T-Shirt (L · Black)' in page
    assert db().execute('SELECT status FROM orders WHERE id = ?', (order,)).fetchone()[0] == 'Cancelled'
    assert stock_of(db, shirt['L-Black']) == 1


def test_low_stock_report_lists_each_size(login, db, shirt):
    page = login('admin', 'adminpass').get('/admin/reports/low-stock').data.decode()
    assert 'M · Black' in page and 'L · White' in page and 'Sold out' in page
    assert 'Cotton T-Shirt' in page


# ---------------------------------------------------------------- deals
@pytest.fixture
def shirt_deal(db, shirt):
    c = db()
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (?, 'Tee deal', ?, 2, '2099-01-01 00:00:00')",
              (SHIRT, json.dumps([[1, 850], [3, 700]])))
    c.commit()
    return c.execute('SELECT MAX(id) FROM group_deals').fetchone()[0]


def test_deal_asks_for_the_size_before_joining(login, db, shirt, shirt_deal, monkeypatch):
    import shop.views.orders as orders_view
    monkeypatch.setattr(orders_view, 'lipa_na_mpesa_stk_push', lambda amount, phone, oid: {'ResponseCode': '0', 'CheckoutRequestID': f'ws_{oid}'})
    jane = login('jane', 'janepass')
    page = jane.get(f'/deals/{shirt_deal}').data.decode()
    assert 'class="variant-picker"' in page and 'name="size"' in page
    r = jane.post(f'/deals/{shirt_deal}/join', data={'quantity': 1}, follow_redirects=True)
    assert 'Please choose a size and colour.' in r.data.decode()
    assert db().execute('SELECT COUNT(*) FROM carts').fetchone()[0] == 0
    jane.post(f'/deals/{shirt_deal}/join', data={'quantity': 1, 'variant_id': shirt['M-White']})
    jane.post(f'/deals/{shirt_deal}/join', data={'quantity': 2, 'variant_id': shirt['L-Black']})     # max 2 per person in total
    lines = db().execute('SELECT variant_id, quantity, deal_id FROM carts ORDER BY id').fetchall()
    assert lines == [(shirt['M-White'], 1, shirt_deal), (shirt['L-Black'], 1, shirt_deal)]
    r = jane.post(f'/deals/{shirt_deal}/join', data={'quantity': 1, 'variant_id': shirt['M-Black']}, follow_redirects=True)
    assert 'allows 2 per person' in r.data.decode()
    assert checkout(jane, db, payment='Lipa na M-Pesa').status_code == 302      # deals are paid upfront
    items = db().execute('SELECT variant_label, price, deal_id FROM order_items ORDER BY id').fetchall()
    assert [(i[0], float(i[1]), i[2]) for i in items] == [('M · White', 850.0, shirt_deal), ('L · Black', 850.0, shirt_deal)]
    assert stock_of(db, shirt['M-White']) == 2 and stock_of(db, shirt['L-Black']) == 4


def test_deal_limit_counts_every_size_at_checkout(login, db, shirt, shirt_deal):
    jane = login('jane', 'janepass')
    c = db()
    c.execute('INSERT INTO carts (user_id, product_id, variant_id, quantity, deal_id) VALUES (2, ?, ?, 2, ?)', (SHIRT, shirt['M-White'], shirt_deal))
    c.execute('INSERT INTO carts (user_id, product_id, variant_id, quantity, deal_id) VALUES (2, ?, ?, 1, ?)', (SHIRT, shirt['L-Black'], shirt_deal))
    c.commit()
    r = checkout(jane, db, payment='Lipa na M-Pesa')
    assert r.headers['Location'].endswith('/cart') and db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0


# ---------------------------------------------------------------- products without sizes, old carts
def test_products_without_variants_work_as_before(login, db, shirt):
    jane = login('jane', 'janepass')
    page = jane.get('/product/5').data.decode()
    assert 'variant-picker' not in page and 'js/variants.js' not in page
    r = jane.post('/cart/add/5', data={'quantity': 2}, headers=XHR)
    assert r.get_json() == {'success': True, 'message': 'Item added to cart!', 'count': 2}
    jane.post('/cart/add/5', data={'quantity': 1})
    assert db().execute('SELECT variant_id, quantity FROM carts').fetchall() == [(None, 3)]   # still one line
    checkout(jane, db)
    assert product_stock(db, 5) == 5
    assert db().execute('SELECT variant_id, variant_label FROM order_items').fetchone() == (None, None)
    home = jane.get('/?category=Fashion %26 Wear').data.decode()
    assert 'Choose options' in home                         # the T-shirt card sends you to pick a size


def test_cart_line_for_a_product_that_got_sizes_later_must_be_rechosen(login, db):
    jane = login('jane', 'janepass')
    jane.post(f'/cart/add/{SHIRT}', data={'quantity': 1})
    c = db()
    c.execute("INSERT INTO product_variants (product_id, size, stock) VALUES (?, 'M', 5)", (SHIRT,))
    c.execute('UPDATE products SET stock = 5, has_variants = 1 WHERE id = ?', (SHIRT,))
    c.commit()
    assert 'now comes in different sizes' in jane.get('/cart').data.decode()
    r = checkout(jane, db, payment='Lipa na M-Pesa')
    assert r.headers['Location'].endswith('/cart') and db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0


def test_migration_keeps_existing_cart_rows(tmp_path, monkeypatch):
    """A shop on schema 11 (carts unique per user+product) upgrades: rows survive, lines become per size."""
    import shop.db as shop_db
    from shop import create_app
    from shop.db import direct_connection
    config = {'TESTING': True, 'SECRET_KEY': 'x', 'DATABASE_PATH': str(tmp_path / 'm.db'), 'DATABASE_URL': PG_URL}
    if PG_URL:
        c = direct_connection(PG_URL); c.execute('DROP SCHEMA public CASCADE'); c.execute('CREATE SCHEMA public'); c.commit(); c.close()
    full = list(shop_db.MIGRATIONS)
    monkeypatch.setattr(shop_db, 'MIGRATIONS', [m for m in full if m[0] <= 11])
    create_app(config)
    c = direct_connection(PG_URL, config['DATABASE_PATH'])
    c.execute("INSERT INTO users (id, username, email, password_hash) VALUES (7, 'wanjiku', 'w@example.com', 'x')")
    c.execute("INSERT INTO products (id, name, price, stock) VALUES (1, 'Tee', 900, 10), (2, 'Mug', 300, 4)")
    c.execute("INSERT INTO carts (user_id, product_id, quantity, deal_id) VALUES (7, 1, 2, NULL), (7, 2, 1, 5)")
    c.commit(); c.close()

    monkeypatch.setattr(shop_db, 'MIGRATIONS', full)
    create_app(config)
    c = direct_connection(PG_URL, config['DATABASE_PATH'])
    try:
        assert c.execute('SELECT MAX(version) FROM schema_version').fetchone()[0] == full[-1][0]
        rows = c.execute('SELECT user_id, product_id, quantity, deal_id, variant_id FROM carts ORDER BY id').fetchall()
        assert [tuple(r[i] for i in range(5)) for r in rows] == [(7, 1, 2, None, None), (7, 2, 1, 5, None)]
        vid = c.execute("INSERT INTO product_variants (product_id, size, stock) VALUES (1, 'M', 3)").lastrowid
        c.execute('INSERT INTO carts (user_id, product_id, quantity, variant_id) VALUES (7, 1, 1, ?)', (vid,))   # same product, a size
        c.commit()
        with pytest.raises(shop_db.IntegrityError):                   # but still one "no size" line per product
            c.execute('INSERT INTO carts (user_id, product_id, quantity) VALUES (7, 1, 1)')
        c.rollback()
        new_id = c.execute('INSERT INTO carts (user_id, product_id, quantity) VALUES (7, 2, 1) ON CONFLICT (user_id, product_id, COALESCE(variant_id, 0)) DO UPDATE SET quantity = carts.quantity + 1').lastrowid
        c.commit()
        assert c.execute('SELECT quantity FROM carts WHERE product_id = 2').fetchone()[0] == 2 and new_id
    finally:
        c.close()


@pytest.mark.skipif(not PG_URL, reason='needs TEST_DATABASE_URL (PostgreSQL)')
def test_copy_to_postgres_copies_sizes_and_colours(tmp_path):
    from shop import create_app
    from shop.cli import copy_to_postgres_command
    from shop.db import direct_connection
    src_path = str(tmp_path / 'shop.db')
    create_app({'TESTING': True, 'SECRET_KEY': 'x', 'DATABASE_PATH': src_path, 'DATABASE_URL': ''})
    s = direct_connection(database_path=src_path)
    s.execute("INSERT INTO users (id, username, email, password_hash) VALUES (1, 'jane', 'jane@example.com', 'x')")
    s.execute("INSERT INTO products (id, name, price, stock, has_variants) VALUES (1, 'Tee', 900, 3, 1)")
    s.execute("INSERT INTO product_variants (id, product_id, size, colour, sku, stock) VALUES (4, 1, 'M', 'Black', 'TS-M', 3)")
    s.execute("INSERT INTO orders (id, user_id, total_amount, status) VALUES (1, 1, 900, 'Processing')")
    s.execute("INSERT INTO order_items (order_id, product_id, quantity, price, variant_id, variant_label) VALUES (1, 1, 1, 900, 4, 'M · Black')")
    s.execute("INSERT INTO carts (user_id, product_id, quantity, variant_id) VALUES (1, 1, 2, 4)")
    s.commit(); s.close()
    c = direct_connection(PG_URL); c.execute('DROP SCHEMA public CASCADE'); c.execute('CREATE SCHEMA public'); c.commit(); c.close()
    pg_app = create_app({'TESTING': True, 'SECRET_KEY': 'x', 'DATABASE_URL': PG_URL, 'DATABASE_PATH': str(tmp_path / 'unused.db')})
    result = pg_app.test_cli_runner().invoke(copy_to_postgres_command, [src_path])
    assert result.exit_code == 0, result.output
    assert 'product_variants: 1 rows' in result.output
    d = direct_connection(PG_URL)
    try:
        row = d.execute('SELECT id, size, colour, sku, stock FROM product_variants').fetchone()
        assert tuple(row[i] for i in range(5)) == (4, 'M', 'Black', 'TS-M', 3)
        row = d.execute('SELECT variant_id, variant_label FROM order_items').fetchone()
        assert (row[0], row[1]) == (4, 'M · Black')
        assert d.execute('SELECT variant_id FROM carts').fetchone()[0] == 4
        assert d.execute('SELECT has_variants FROM products').fetchone()[0] == 1
        assert d.execute("INSERT INTO product_variants (product_id, size) VALUES (1, 'L')").lastrowid == 5   # numbering continues
        d.rollback()
    finally:
        d.close()


def test_new_product_with_sizes_but_no_stock_per_size_opens_for_stock(login, db):
    """Typing sizes on a new product (and a stock number) makes the sizes with 0 each: say so and open it."""
    admin = login('admin', 'adminpass')
    r = admin.post('/admin/products/add', data={'name': 'Safari Sneakers', 'price': '3200', 'original_price': '',
                                                'category': 'Fashion & Wear', 'stock': '10', 'description': 'Comfy',
                                                'quick_sizes': '40, 41, 42', 'status': 'active'},
                   content_type='multipart/form-data')
    pid = db().execute("SELECT id FROM products WHERE name = 'Safari Sneakers'").fetchone()[0]
    assert r.status_code == 302 and r.headers['Location'].endswith(f'/admin/products/edit/{pid}#variants')
    page = admin.get(r.headers['Location']).data.decode()
    assert 'added with 0 in stock' in page
