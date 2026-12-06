"""Printable receipts (customer) and packing slips (staff)."""
import re

import pytest
from werkzeug.security import generate_password_hash

SHIRT = 3          # "Cotton T-Shirt" in the seed data (KSh 899)
NOVEL = 7          # "Novel: The River" (KSh 650)


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


@pytest.fixture
def shirt(db):
    """T-shirt sizes/colours with SKUs; an extra customer 'amos'."""
    c = db()
    for i, (size, colour) in enumerate([('M', 'Black'), ('L', 'White')]):
        c.execute('INSERT INTO product_variants (product_id, size, colour, sku, stock, sort_order) VALUES (?, ?, ?, ?, ?, ?)',
                  (SHIRT, size, colour, f'TS-{size}-{colour[:2].upper()}', 10, i))
    c.execute('UPDATE products SET stock = 20, has_variants = 1 WHERE id = ?', (SHIRT,))
    c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES('amos','amos@example.com',?,1)",
              (generate_password_hash('pass1234'),))
    c.commit()
    rows = c.execute('SELECT size, id FROM product_variants WHERE product_id = ?', (SHIRT,)).fetchall()
    return {size: vid for size, vid in rows}


def place_order(client, db, shirt, payment='Cash on Delivery', gift=False, **extra):
    client.post(f'/cart/add/{SHIRT}', data={'quantity': 2, 'variant_id': shirt['M']})
    client.post(f'/cart/add/{NOVEL}', data={'quantity': 1})
    data = {'contact_name': 'Jane Wambui', 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
            'shipping_address': 'Moi Avenue, Bazaar Plaza 3rd floor', 'landmark': 'Opposite the bank',
            'payment_method': payment, **extra}
    if gift:
        data.update(is_gift='y', recipient_name='Mama Wanjiku', recipient_phone='0722000111',
                    gift_message='Happy birthday Mum!')
    r = client.post('/checkout', data=data)
    assert r.status_code == 302, r.data[:500]
    return db().execute('SELECT MAX(id) FROM orders').fetchone()[0]


def set_status(db, order_id, status, pin=None):
    c = db()
    c.execute('UPDATE orders SET status = ? WHERE id = ?', (status, order_id))
    if pin:
        c.execute('UPDATE orders SET delivery_pin = ? WHERE id = ?', (pin, order_id))
    c.commit()


def text(response):
    return response.get_data(as_text=True)


# ---------------------------------------------------------------- customer receipt
def test_receipt_shows_items_sizes_and_totals(login, db, shirt):
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt)
    page = text(jane.get(f'/orders/{oid}/receipt'))
    assert 'Cotton T-Shirt' in page and 'M · Black' in page and 'Novel: The River' in page
    assert 'KSh 1,798' in page                     # 2 x 899 line total
    assert 'KSh 899' in page and 'KSh 650' in page
    assert 'KSh 2,448' in page                     # subtotal
    assert 'KSh 150' in page                       # Nairobi CBD delivery
    assert 'KSh 2,598' in page                     # total
    assert f'#{oid}' in page and 'Jane Wambui' in page and '0712345678' in page
    assert 'Moi Avenue' in page and 'Opposite the bank' in page and 'Nairobi CBD' in page
    assert 'Cash on Delivery' in page and 'window.print()' in page
    assert 'Thank you' in page and 'within 7 days' in page
    # not paid yet: an order summary, not a receipt
    assert 'Order summary' in page and 'not yet paid' in page and '<h1>Receipt' not in page
    # standalone print page: no shop navbar, footer or WhatsApp button
    assert 'wa-float' not in page and 'shop-nav' not in page
    # the customer's order page links to it
    assert f'/orders/{oid}/receipt' in text(jane.get(f'/orders/{oid}'))


def test_receipt_title_once_paid_or_delivered(login, db, shirt):
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt)
    for status in ('Paid', 'Delivered'):
        set_status(db, oid, status)
        page = text(jane.get(f'/orders/{oid}/receipt'))
        assert '<h1>Receipt' in page and 'not yet paid' not in page and 'Total paid' in page
    set_status(db, oid, 'Cancelled')
    assert 'Order summary' in text(jane.get(f'/orders/{oid}/receipt'))


def test_mpesa_order_paid_then_shipped_is_still_a_receipt(login, db, shirt):
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt)
    c = db()
    c.execute("UPDATE orders SET payment_method = 'Lipa na M-Pesa', status = 'Shipped' WHERE id = ?", (oid,))
    c.execute("INSERT INTO order_status_history (order_id, status, note) VALUES (?, 'Paid', 'M-Pesa receipt QK12ABC34')", (oid,))
    c.commit()
    page = text(jane.get(f'/orders/{oid}/receipt'))
    assert '<h1>Receipt' in page and 'QK12ABC34' in page


def test_receipt_settings_and_shop_contact(login, db, shirt):
    c = db()
    c.executemany('INSERT INTO settings (key, value) VALUES (?, ?)',
                  [('phone', '0700 111 222'), ('email', 'help@esa.example'), ('address', 'Tom Mboya St, Nairobi'),
                   ('returns_days', '14')])
    c.commit()
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt)
    page = text(jane.get(f'/orders/{oid}/receipt'))
    assert '0700 111 222' in page and 'help@esa.example' in page and 'Tom Mboya St' in page and 'within 14 days' in page


def test_receipt_access(app, login, db, shirt):
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt)
    amos = login('amos', 'pass1234')
    assert amos.get(f'/orders/{oid}/receipt').status_code == 404              # someone else's order
    assert jane.get('/orders/99999/receipt').status_code == 404
    guest = app.test_client().get(f'/orders/{oid}/receipt')
    assert guest.status_code == 302 and '/login' in guest.headers['Location']
    r = login('admin', 'adminpass').get(f'/orders/{oid}/receipt')            # staff may open it
    assert r.status_code == 200 and 'Jane Wambui' in text(r)
    assert 'no-store' in r.headers['Cache-Control']


def test_gift_receipt_for_the_buyer_names_both_people(login, db, shirt):
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt, gift=True)
    page = text(jane.get(f'/orders/{oid}/receipt'))
    assert 'Ordered by' in page and 'Jane Wambui' in page and 'Mama Wanjiku' in page
    assert 'KSh 2,598' in page                   # the buyer sees the prices on their own receipt


# ---------------------------------------------------------------- packing slips
def test_packing_slip_is_admin_only(app, login, db, shirt):
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt)
    for url in (f'/admin/orders/{oid}/packing-slip', f'/admin/orders/packing-slips?ids={oid}', '/admin/orders/packing-slips'):
        r = jane.get(url)
        assert r.status_code == 302 and 'Jane Wambui' not in text(r)
        g = app.test_client().get(url)
        assert g.status_code == 302 and '/login' in g.headers['Location']


def test_cod_packing_slip_shows_amount_to_collect_and_sku(login, db, shirt):
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt)
    set_status(db, oid, 'Shipped', pin='7391')
    admin = login('admin', 'adminpass')
    page = text(admin.get(f'/admin/orders/{oid}/packing-slip'))
    assert f'#{oid}' in page and 'Jane Wambui' in page and '0712345678' in page
    assert 'Moi Avenue' in page and 'Opposite the bank' in page and 'Nairobi CBD' in page
    assert '2 ×' in page and 'Cotton T-Shirt' in page and 'M · Black' in page and 'SKU TS-M-BL' in page
    assert '&#9744;' in page or '☐' in page
    assert 'Collect KSh 2,598' in page and 'from the receiver' not in page
    assert 'KSh 899' not in page and 'KSh 650' not in page           # no item prices on a slip
    assert 'Delivery PIN required' in page and '7391' not in page       # never the PIN itself


def test_paid_slip_collects_nothing(login, db, shirt):
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt)
    c = db(); c.execute("UPDATE orders SET payment_method = 'Lipa na M-Pesa', status = 'Paid' WHERE id = ?", (oid,)); c.commit()
    page = text(login('admin', 'adminpass').get(f'/admin/orders/{oid}/packing-slip'))
    assert 'Paid - collect nothing' in page and 'Collect KSh' not in page


def test_gift_packing_slip_has_no_prices_but_has_the_message(login, db, shirt):
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt, gift=True)
    set_status(db, oid, 'Shipped', pin='5824')
    page = text(login('admin', 'adminpass').get(f'/admin/orders/{oid}/packing-slip'))
    assert 'Mama Wanjiku' in page and '0722000111' in page and 'Happy birthday Mum!' in page
    assert 'Gift from Jane Wambui' in page and 'No prices' in page
    assert 'M · Black' in page
    # cash on delivery: only the amount the receiver pays (already told to them), nothing else
    assert 'Collect KSh 2,598 from the receiver' in page
    assert re.findall(r'KSh [\d,]+', page) == ['KSh 2,598']
    assert '5824' not in page


def test_gift_mpesa_slip_shows_no_money_at_all(login, db, shirt):
    jane = login('jane', 'janepass')
    oid = place_order(jane, db, shirt, gift=True)
    c = db(); c.execute("UPDATE orders SET payment_method = 'Lipa na M-Pesa', status = 'Paid' WHERE id = ?", (oid,)); c.commit()
    page = text(login('admin', 'adminpass').get(f'/admin/orders/{oid}/packing-slip'))
    assert 'KSh' not in page and 'Happy birthday Mum!' in page


def test_batch_packing_slips(login, db, shirt):
    jane = login('jane', 'janepass')
    first = place_order(jane, db, shirt)
    second = place_order(jane, db, shirt, gift=True)
    third = place_order(jane, db, shirt)
    set_status(db, first, 'Processing')
    set_status(db, second, 'Paid')
    set_status(db, third, 'Delivered')                  # already done: not in "ready to pack"
    admin = login('admin', 'adminpass')

    page = text(admin.get('/admin/orders/packing-slips'))
    assert page.count('class="doc slip') == 2
    assert f'Packing slip for order {first}"' in page and f'Packing slip for order {second}"' in page
    assert f'Packing slip for order {third}"' not in page
    assert 'Happy birthday Mum!' in page

    chosen = text(admin.get(f'/admin/orders/packing-slips?ids={third},{first},abc,{third},99999'))
    assert chosen.count('class="doc slip') == 2           # duplicates, junk and unknown ids skipped
    assert chosen.index(f'order {third}"') < chosen.index(f'order {first}"')

    # the dashboard offers the batch, the order page links to the slip and the receipt
    assert 'Print packing slips (2)' in text(admin.get('/admin/dashboard'))
    details = text(admin.get(f'/admin/orders/{first}'))
    assert f'/admin/orders/{first}/packing-slip' in details and f'/orders/{first}/receipt' in details


def test_empty_batch(login):
    page = text(login('admin', 'adminpass').get('/admin/orders/packing-slips'))
    assert 'Nothing to pack' in page


def test_print_css_has_page_breaks_and_hides_toolbar(app):
    css = app.test_client().get('/static/css/print.css').get_data(as_text=True)
    assert 'break-after:page' in css and '.print-toolbar{display:none!important}' in css
