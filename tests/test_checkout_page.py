"""The checkout page as people meet it: changed prices, half-filled hidden fields, a sold out item, and problems after the
order is already saved."""
import pytest

import shop.views.orders as orders_view

COD = 'Cash on Delivery'


def orders(db):
    return db().execute('SELECT COUNT(*) FROM orders').fetchone()[0]


@pytest.fixture
def jane(login):
    c = login('jane', 'janepass')
    c.post('/cart/add/3', data={'quantity': 1})                  # 899
    return c


@pytest.fixture
def delivery(db, checkout_details):
    zone = db().execute("SELECT id FROM delivery_zones WHERE name = 'Nairobi CBD'").fetchone()[0]
    return {**checkout_details, 'delivery_zone': str(zone), 'shipping_address': 'Moi Ave, Bihi Towers'}


def test_a_total_that_went_up_is_shown_before_ordering(jane, db, delivery):
    fee = db().execute('SELECT fee FROM delivery_zones WHERE id = ?', (delivery['delivery_zone'],)).fetchone()[0]
    seen = 899 + fee
    c = db()
    c.execute('UPDATE products SET price = 1099 WHERE id = 3')
    c.commit()
    r = jane.post('/checkout', data={**delivery, 'payment_method': COD, 'seen_total': str(seen)}).get_data(as_text=True)
    assert f'The total is now KSh {seen + 200:,.0f}' in r and orders(db) == 0
    assert delivery['shipping_address'] in r                     # nothing to type again
    r = jane.post('/checkout', data={**delivery, 'payment_method': COD, 'seen_total': str(seen + 200)})
    assert r.status_code == 302 and orders(db) == 1


@pytest.mark.parametrize('seen', ['', 'abc', '99999', 'nan', '-1'])
def test_a_lower_or_unknown_total_goes_ahead(jane, db, checkout_details, seen):
    jane.post('/checkout', data={**checkout_details, 'payment_method': COD, 'seen_total': seen})
    assert orders(db) == 1


def test_hidden_fields_do_not_hold_the_order_up(jane, db, checkout_details):
    r = jane.post('/checkout', data={**checkout_details, 'payment_method': COD, 'phone_number': '07', 'recipient_phone': '07',
                                     'recipient_name': 'Ma'})
    assert r.status_code == 302
    assert db().execute('SELECT is_gift, contact_name FROM orders').fetchone()[0] == 0


def test_pickup_ignores_a_long_address(jane, db, checkout_details):
    pickup = db().execute("SELECT id FROM delivery_zones WHERE kind = 'pickup'").fetchone()[0]
    r = jane.post('/checkout', data={**checkout_details, 'delivery_zone': str(pickup), 'shipping_address': 'x' * 400, 'payment_method': COD})
    assert r.status_code == 302


def test_sold_out_says_so(jane, db):
    c = db()
    c.execute('UPDATE products SET stock = 0 WHERE id = 3')
    c.commit()
    page = jane.get('/checkout', follow_redirects=True).get_data(as_text=True)
    assert 'just sold out. Remove it from your cart' in page


def test_a_problem_after_saving_never_says_try_again(jane, db, checkout_details, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError('mail server fell over')
    monkeypatch.setattr(orders_view, 'notify_order_event', broken)
    r = jane.post('/checkout', data={**checkout_details, 'payment_method': COD}, follow_redirects=True).get_data(as_text=True)
    assert orders(db) == 1
    assert 'Your order is placed' in r and 'something went wrong' not in r


def test_enter_presses_place_order_first(jane, db):
    page = jane.get('/checkout').get_data(as_text=True)
    form = page[page.index('id="checkout-form"'):]
    first = form[form.index('<button type="submit"'):][:120]
    assert 'Place order' in first and 'name=' not in first


def test_everything_missing_is_pointed_out_at_once(jane, db, delivery):
    r = jane.post('/checkout', data={**delivery, 'contact_name': '', 'shipping_address': '', 'is_gift': 'y', 'payment_method': COD}).get_data(as_text=True)
    for text in ('name of the person receiving the order', 'enter your delivery address', 'the person you&#39;re sending to', 'We need their phone number'):
        assert text in r, text
    assert orders(db) == 0


def test_back_after_ordering_shows_the_order(app, jane, db, checkout_details):
    guest = app.test_client()
    guest.post('/cart/add/3', data={'quantity': 1})
    for c in (jane, guest):
        c.post('/checkout', data={**checkout_details, 'payment_method': COD})
        order_id = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
        assert c.get('/checkout').headers['Location'].endswith(f'/orders/{order_id}')
        assert not c.get('/checkout').headers['Location'].endswith(f'/orders/{order_id}')       # once: then the cart is just empty
