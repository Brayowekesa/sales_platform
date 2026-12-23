"""Checkout and the cart start with the delivery area of the customer's last order."""
import re

import pytest

COD = 'Cash on Delivery'
NOTE = 'id="last-area"'


@pytest.fixture
def area(db):
    """area('Nairobi CBD') -> its id as text."""
    return lambda name: str(db().execute('SELECT id FROM delivery_zones WHERE name = ?', (name,)).fetchone()[0])


@pytest.fixture(params=['account', 'guest'])
def buyer(request, app, login):
    return login('jane', 'janepass') if request.param == 'account' else app.test_client()


def order(client, zone, phone='0712345678', **extra):
    client.post('/cart/add/3', data={'quantity': 1})
    r = client.post('/checkout', data={'contact_name': 'Jane Buyer', 'contact_phone': phone, 'delivery_zone': zone,
                                       'shipping_address': 'Plot 77 Testing Lane', 'payment_method': COD, **extra})
    assert r.status_code == 302, re.findall(r'invalid-feedback d-block.*?</div>', r.get_data(as_text=True), re.S)


def start(client):
    """(area chosen on a fresh checkout page or None, the page)."""
    client.post('/cart/add/3', data={'quantity': 1})
    html = client.get('/checkout').get_data(as_text=True)
    chosen = [t for t in re.findall(r'<input type="radio" id="zone-\d+".*?>', html, re.S) if 'checked' in t]
    return (re.search(r'value="(\d+)"', chosen[0]).group(1) if chosen else None), html


def test_first_order_starts_empty_and_the_next_one_with_the_area(buyer, db, area):
    zone, html = start(buyer)
    assert zone is None and NOTE not in html and 'Choose below' in html
    order(buyer, area('Nairobi CBD'))
    zone, html = start(buyer)
    assert zone == area('Nairobi CBD') and NOTE in html and 'Same as your last order' in html
    assert 'Plot 77' not in html                                           # only the area: the address is typed or a saved one
    fee = db().execute("SELECT fee FROM delivery_zones WHERE name = 'Nairobi CBD'").fetchone()[0]
    assert re.search(r'id="summary-delivery">KSh ' + f'{fee:,.0f}<', html)       # the total already has the fee
    cart = ' '.join(buyer.get('/cart').get_data(as_text=True).split())
    assert f'KSh {fee:,.0f} to Nairobi CBD' in cart and cart.count('Total before delivery') == 2     # summary and phone bar


def test_the_cart_total_is_final_when_delivery_is_free(buyer, db, area):
    order(buyer, area('Nairobi CBD'))
    c = db()
    c.execute("UPDATE delivery_zones SET free_over = 100 WHERE name = 'Nairobi CBD'")
    c.commit()
    buyer.post('/cart/add/3', data={'quantity': 1})
    cart = buyer.get('/cart').get_data(as_text=True)
    assert 'Free in Nairobi CBD' in cart and 'Total before delivery' not in cart


def test_the_newest_order_counts_and_pickup_is_remembered(buyer, db, area):
    pickup = str(db().execute("SELECT id FROM delivery_zones WHERE kind = 'pickup'").fetchone()[0])
    order(buyer, area('Nairobi CBD'))
    order(buyer, pickup)
    assert start(buyer)[0] == pickup


def test_a_gift_does_not_change_it(buyer, db, area):
    other = db().execute("SELECT name FROM delivery_zones WHERE kind = 'delivery' AND name <> 'Nairobi CBD' ORDER BY id").fetchone()[0]
    gift = {'is_gift': 'y', 'recipient_name': 'Mama Jane', 'recipient_phone': '0722000111'}
    order(buyer, area(other), **gift)
    assert start(buyer)[0] is None
    order(buyer, area('Nairobi CBD'))
    order(buyer, area(other), **gift)
    assert start(buyer)[0] == area('Nairobi CBD')


@pytest.mark.parametrize('change', ["is_active = 0", "name = 'Town centre', is_active = 0"])
def test_an_area_no_longer_offered_is_asked_for_again(buyer, db, area, change):
    order(buyer, area('Nairobi CBD'))
    c = db()
    c.execute(f"UPDATE delivery_zones SET {change} WHERE name = 'Nairobi CBD'")
    c.commit()
    zone, html = start(buyer)
    assert zone is None and NOTE not in html


def test_what_they_choose_is_never_replaced(buyer, db, area):
    order(buyer, area('Nairobi CBD'))
    start(buyer)
    r = buyer.post('/checkout', data={'contact_name': 'Jane Buyer', 'contact_phone': '0712345678', 'delivery_zone': '',
                                      'shipping_address': 'Moi Avenue', 'payment_method': COD}).get_data(as_text=True)
    assert 'Please choose delivery or pickup.' in r and db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 1


def test_a_default_saved_address_comes_first(login, db, area):
    c = login('jane', 'janepass')
    order(c, area('Nairobi CBD'), save_address='y', save_label='Home')
    d = db()
    d.execute('UPDATE saved_addresses SET is_default = 1')
    d.commit()
    pickup = str(db().execute("SELECT id FROM delivery_zones WHERE kind = 'pickup'").fetchone()[0])
    order(c, pickup)
    zone, html = start(c)
    assert zone == area('Nairobi CBD') and NOTE not in html and 'Plot 77' in html


def test_customers_never_see_each_others_area(app, login, area):
    order(login('jane', 'janepass'), area('Nairobi CBD'))
    assert start(app.test_client())[0] is None
    assert start(login('admin', 'adminpass'))[0] is None


def test_another_person_on_a_shared_phone_starts_without_an_area(app):
    from shop import guest_orders
    with app.test_request_context():
        guest_orders.remember_contact('Jane', '0712345678', 2)
        guest_orders.remember_contact('Jane', '0712345678')                # a gift or a technician booking
        assert guest_orders.last_area([{'id': 2}]) == {'id': 2}
        guest_orders.remember_contact('Otieno', '0722000111')
        assert guest_orders.last_area([{'id': 2}]) is None
