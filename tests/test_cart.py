"""The cart page: changes, things that sold out meanwhile, undo. Visitors' carts: test_guest_cart.py."""
import html
import re

import pytest

from shop import guest_cart

AJAX = {'X-Requested-With': 'XMLHttpRequest'}
PHONE, SHIRT, KETTLE = 2, 3, 5            # 3 phones in stock


def change(db, sql, *values):
    c = db()
    c.execute(sql, values)
    c.commit()


def text(response):
    return html.unescape(re.sub(r'\s+', ' ', response.data.decode()))


@pytest.fixture(params=['visitor', 'customer'])
def shopper(request, app, login):
    """The same cart rules for a visitor and for a customer with an account."""
    return app.test_client() if request.param == 'visitor' else login('jane', 'janepass')


def line_of(page, name):
    """The cart line id of a product, from its Remove form."""
    item = next(li for li in page.split('<li class="cart-item">')[1:] if name in li)
    return re.search(r'/cart/line/(\d+)/remove', item).group(1)


def add(client, product_id, quantity=1):
    return client.post(f'/cart/add/{product_id}', data={'quantity': quantity}, headers=AJAX)


def count(client):
    return client.get('/cart/count').get_json()['count']


def test_asking_for_too_many_gives_what_there_is(shopper):
    add(shopper, PHONE)
    line = line_of(text(shopper.get('/cart')), 'Smartphone')
    page = text(shopper.post(f'/cart/line/{line}/update', data={'quantity': 9}, follow_redirects=True))
    assert 'We only have 3 of Smartphone' in page and count(shopper) == 3


def test_messages_when_it_is_already_in_the_cart(shopper):
    add(shopper, PHONE, 2)
    assert 'You have 2 of Smartphone' in add(shopper, PHONE, 2).get_json()['message']
    add(shopper, PHONE)
    message = add(shopper, PHONE).get_json()['message']
    assert 'The last 3 of Smartphone' in message and 'already in your cart' in message and 'Only 0' not in message


def test_without_javascript_a_problem_is_a_page_not_code(shopper):
    r = shopper.post(f'/cart/add/{PHONE}', data={'quantity': 50})
    assert r.status_code == 302 and r.headers['Location'].endswith(f'/product/{PHONE}')
    assert 'Only 3 left in stock' in text(shopper.get(r.headers['Location']))


def test_sold_out_items_are_marked_left_out_of_the_total_and_fixed_in_one_tap(shopper, db):
    add(shopper, PHONE, 3)
    add(shopper, SHIRT, 2)
    add(shopper, KETTLE, 3)
    change(db, 'UPDATE products SET stock = 0 WHERE id = ?', PHONE)
    change(db, 'UPDATE products SET stock = 1 WHERE id = ?', KETTLE)
    price = db().execute('SELECT price FROM products WHERE id = ?', (SHIRT,)).fetchone()[0]
    kettle = db().execute('SELECT price FROM products WHERE id = ?', (KETTLE,)).fetchone()[0]
    page = text(shopper.get('/cart'))
    assert 'Sold out right now' in page and 'Only 0 left' not in page and 'Not counted' in page
    assert 'Only 1 left. Please lower the quantity' in page
    assert f'KSh {price * 2 + kettle * 3:,.0f}</dd>' in page and 'Subtotal (5 items)' in page
    assert 'Fix my cart' in page and 'href="/checkout"' not in page

    page = text(shopper.post('/cart/fix', follow_redirects=True))
    assert 'Removed: Smartphone' in page and 'Lowered: Electric Kettle' in page
    assert count(shopper) == 3 and 'Fix my cart' not in page and 'href="/checkout"' in page


def test_removed_item_can_be_put_back_once(shopper):
    add(shopper, SHIRT, 2)
    line = line_of(text(shopper.get('/cart')), 'Cotton T-Shirt')
    page = text(shopper.post(f'/cart/line/{line}/remove', follow_redirects=True))
    assert 'Cotton T-Shirt removed.' in page and 'Undo' in page and 'Your cart is empty' in page
    assert 'Undo' not in text(shopper.get('/cart'))
    form = page.split('class="cart-undo"')[1].split('</form>')[0]
    shopper.post(f'/cart/add/{SHIRT}', data=dict(re.findall(r'name="(quantity|variant_id)" value="(\d+)"', form)))
    assert count(shopper) == 2


def test_login_does_not_put_more_in_the_cart_than_there_is(app, login, db):
    add(login('jane', 'janepass'), PHONE, 2)
    g = app.test_client()
    add(g, PHONE, 3)
    g.post('/login', data={'login_identifier': 'jane', 'password': 'janepass'})
    assert db().execute('SELECT quantity FROM carts').fetchall() == [(3,)]


def test_visitor_limit_of_one_item_is_said(app, db):
    change(db, 'UPDATE products SET stock = 500 WHERE id = ?', SHIRT)
    g = app.test_client()
    r = add(g, SHIRT, guest_cart.MAX_QTY + 1)
    assert r.status_code == 400 and 'at most 99' in r.get_json()['message'] and count(g) == 0
