"""A double tap on "Place order" makes one order (critique C3), and placing orders is rate limited (S1)."""
import re

import shop.views.orders as orders_view
from shop.db import IntegrityError


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


def page_token(client):
    return re.search(rb'name="checkout_token" value="([^"]+)"', client.get('/checkout').data).group(1).decode()


def details(db, **extra):
    return {'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
            'shipping_address': 'Moi Ave', 'payment_method': 'Cash on Delivery', **extra}


def test_second_post_of_the_same_page_shows_the_first_order(login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 2})
    token = page_token(jane)
    first = jane.post('/checkout', data=details(db, checkout_token=token))
    oid = db().execute('SELECT id FROM orders').fetchone()[0]
    assert first.headers['Location'].endswith(f'/orders/{oid}?placed=1')
    jane.post('/cart/add/3', data={'quantity': 1})         # even with a new cart, a replay of the old page is not a new order
    again = jane.post('/checkout', data=details(db, checkout_token=token))
    assert again.headers['Location'].endswith(f'/orders/{oid}')
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 1
    assert db().execute("SELECT stock FROM products WHERE name='Cotton T-Shirt'").fetchone()[0] == 38
    assert b'already placed' in jane.get(again.headers['Location']).data
    assert page_token(jane) != token                       # the next checkout gets a new token


def test_two_taps_racing_make_one_order(login, db, monkeypatch):
    """The second tap read the cart before the first one saved: the unique token stops it at the insert."""
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    token = page_token(jane)
    jane.post('/checkout', data=details(db, checkout_token=token))
    jane.post('/cart/add/5', data={'quantity': 1})
    real, calls = orders_view.order_for_token, []

    def misses_first_time(conn, uid, t):                   # the early check ran before the first order was saved
        calls.append(t)
        return None if len(calls) == 1 else real(conn, uid, t)
    monkeypatch.setattr(orders_view, 'order_for_token', misses_first_time)
    r = jane.post('/checkout', data=details(db, checkout_token=token))
    first = db().execute('SELECT id FROM orders').fetchone()[0]
    assert r.headers['Location'].endswith(f'/orders/{first}')
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 1
    assert db().execute("SELECT stock FROM products WHERE name='Electric Kettle'").fetchone()[0] == 8   # rolled back


def test_cart_emptied_by_another_tab_is_not_ordered_twice(login, db, monkeypatch):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.post('/checkout', data=details(db))               # no token (an old page): placed normally
    jane.post('/cart/add/3', data={'quantity': 1})
    real, calls = orders_view.cart_lines, []

    def emptied_meanwhile(conn, uid):
        calls.append(1)
        if len(calls) == 2:                                # the read inside the order's transaction
            conn.execute('DELETE FROM carts WHERE user_id = ?', (uid,))
        return real(conn, uid)
    monkeypatch.setattr(orders_view, 'cart_lines', emptied_meanwhile)
    r = jane.post('/checkout', data=details(db))
    assert r.headers['Location'].endswith('/orders')
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 1


def test_checkout_tries_are_limited(login, db, monkeypatch):
    monkeypatch.setattr(orders_view, 'CHECKOUT_TRIES_PER_10_MIN', 2)
    jane = login('jane', 'janepass')
    for _ in range(2):
        jane.post('/cart/add/3', data={'quantity': 1})
        jane.post('/checkout', data=details(db))
    jane.post('/cart/add/3', data={'quantity': 1})
    r = jane.post('/checkout', data=details(db))
    assert b'several orders in a few minutes' in r.data
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 2


def test_mpesa_prompts_per_phone_are_limited(login, db, monkeypatch):
    monkeypatch.setattr(orders_view, 'STK_PROMPTS_PER_PHONE_PER_10_MIN', 1)
    sent = []
    monkeypatch.setattr(orders_view, 'lipa_na_mpesa_stk_push',
                        lambda amount, phone, oid: sent.append(phone) or {'ResponseCode': '0', 'CheckoutRequestID': f'ws_{oid}'})
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.post('/checkout', data=details(db, payment_method='Lipa na M-Pesa', phone_number='0711000111'))
    jane.post('/cart/add/3', data={'quantity': 1})
    r = jane.post('/checkout', data=details(db, payment_method='Lipa na M-Pesa', phone_number='+254711000111'))
    assert b'Several M-Pesa prompts' in r.data and len(sent) == 1
    # Cash on Delivery is still possible
    jane.post('/checkout', data=details(db))
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 2


def test_place_order_buttons_are_marked_for_locking(login):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    assert jane.get('/checkout').data.count(b'js-place-order') == 2


def test_token_is_unique_in_the_database(db):
    c = db()
    c.execute("INSERT INTO orders (user_id, total_amount, checkout_token) VALUES (2, 1, 'abc')")
    try:
        c.execute("INSERT INTO orders (user_id, total_amount, checkout_token) VALUES (2, 1, 'abc')")
        raise AssertionError('duplicate token was accepted')
    except IntegrityError:
        c.rollback()
