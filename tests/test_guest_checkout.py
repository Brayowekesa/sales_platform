"""Guest checkout: order with a name and phone number, no account (design review, top problem).

See shop/guest_orders.py for how guest orders are stored and who can open them.
"""
import re

import pytest

from shop import guest_orders

AJAX = {'X-Requested-With': 'XMLHttpRequest'}
COD = 'Cash on Delivery'


def guest_with_cart(app, product_id=5, quantity=1):
    g = app.test_client()
    g.post(f'/cart/add/{product_id}', data={'quantity': quantity}, headers=AJAX)
    return g


def place(g, details, **extra):
    """Place a guest order; returns the response of the checkout POST."""
    return g.post('/checkout', data={**details, 'payment_method': COD, **extra})


def order_id_from(response):
    m = re.search(r'/orders/(\d+)', response.headers.get('Location', ''))
    assert m, f'expected a redirect to the order page, got {response.status_code} {response.headers.get("Location")}'
    return int(m.group(1))


def test_guest_orders_with_name_and_phone(app, db, checkout_details):
    g = guest_with_cart(app, 5, 2)
    page = g.get('/checkout')
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert "checking out as a guest" in text
    assert 'id="save-address-box"' not in text and 'id="use_wallet"' not in text     # account-only parts are hidden
    before = db().execute('SELECT stock FROM products WHERE id = 5').fetchone()[0]
    r = place(g, checkout_details)
    order_id = order_id_from(r)
    assert 'placed=1' in r.headers['Location']
    row = db().execute('''SELECT o.status, o.contact_name, o.contact_phone, o.payment_method, o.total_amount, u.is_guest,
                                 u.username, u.password_hash
                          FROM orders o JOIN users u ON u.id = o.user_id WHERE o.id = ?''', (order_id,)).fetchone()
    assert row[:4] == ('Processing', 'Test Buyer', '0712345678', COD)
    assert row[5] == 1 and row[6].startswith('Guest ') and row[7] == '!'
    assert db().execute('SELECT stock FROM products WHERE id = 5').fetchone()[0] == before - 2
    assert g.get('/cart/count').get_json() == {'count': 0}                      # the session cart is emptied
    page = g.get(f'/orders/{order_id}?placed=1').get_data(as_text=True)
    assert 'Thank you, your order is placed!' in page and 'id="guest-box"' in page
    assert '/track/' in page and 'Create an account' in page
    assert 'Buy again' not in page and 'All orders' not in page


def test_someone_else_cannot_open_a_guest_order(app, db, login, checkout_details):
    g = guest_with_cart(app)
    order_id = order_id_from(place(g, checkout_details))
    stranger = app.test_client()
    r = stranger.get(f'/orders/{order_id}')
    assert r.status_code == 302 and '/login' in r.headers['Location']
    assert stranger.get(f'/orders/{order_id}/payment-status').status_code == 302
    assert stranger.post(f'/orders/{order_id}/cancel').status_code == 302
    assert stranger.get(f'/orders/{order_id}/receipt').status_code == 302
    jane = login('jane', 'janepass')                         # an account isn't enough either
    assert jane.get(f'/orders/{order_id}').status_code == 302
    assert db().execute('SELECT status FROM orders WHERE id = ?', (order_id,)).fetchone()[0] == 'Processing'


def test_tracking_link_opens_the_order_on_another_phone(app, db, checkout_details):
    g = guest_with_cart(app)
    order_id = order_id_from(place(g, checkout_details))
    with app.test_request_context():
        token = guest_orders.tracking_token(order_id)
    other = app.test_client()
    r = other.get(f'/track/{token}')
    assert r.status_code == 302 and r.headers['Location'].endswith(f'/orders/{order_id}')
    assert other.get(f'/orders/{order_id}').status_code == 200
    assert other.get(f'/orders/{order_id}/receipt').status_code == 200
    bad = app.test_client().get('/track/not-a-real-token')
    assert bad.status_code == 302 and bad.headers['Location'].endswith('/track')


def test_find_my_order_with_number_and_phone(app, db, checkout_details):
    g = guest_with_cart(app)
    order_id = order_id_from(place(g, checkout_details))
    ref = db().execute('SELECT ref FROM orders WHERE id = ?', (order_id,)).fetchone()[0]
    other = app.test_client()
    assert other.get('/track').status_code == 200
    r = other.post('/track', data={'ref': ref.lower(), 'phone': '+254 712 345 678'})     # any way of writing them
    assert r.status_code == 302 and r.headers['Location'].endswith(f'/orders/{order_id}')
    wrong = app.test_client()
    r = wrong.post('/track', data={'ref': ref, 'phone': '0799999999'})
    assert r.status_code == 200 and 'find an order with that number' in r.get_data(as_text=True)
    assert wrong.get(f'/orders/{order_id}').status_code == 302


def test_find_my_order_is_rate_limited(app):
    c = app.test_client()
    for _ in range(guest_orders.FIND_TRIES_PER_HOUR):
        c.post('/track', data={'ref': 'ESA-AAAAAA', 'phone': '0712345678'})
    assert c.post('/track', data={'ref': 'ESA-AAAAAA', 'phone': '0712345678'}).status_code == 429


def test_find_my_order_does_not_open_account_orders(app, db, login, checkout_details):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/5', data={'quantity': 1})
    order_id = order_id_from(jane.post('/checkout', data={**checkout_details, 'payment_method': COD}))
    ref = db().execute('SELECT ref FROM orders WHERE id = ?', (order_id,)).fetchone()[0]
    r = app.test_client().post('/track', data={'ref': ref, 'phone': checkout_details['contact_phone']})
    assert r.status_code == 200 and 'find an order with that number' in r.get_data(as_text=True)


def test_guest_rows_can_never_log_in(app, db, checkout_details):
    g = guest_with_cart(app)
    order_id = order_id_from(place(g, checkout_details))
    username, email = db().execute('''SELECT u.username, u.email FROM users u JOIN orders o ON o.user_id = u.id
                                       WHERE o.id = ?''', (order_id,)).fetchone()
    assert email.endswith('@guest.invalid')
    for ident in (username, email):
        c = app.test_client()
        c.post('/login', data={'login_identifier': ident, 'password': '!'})
        assert c.get('/orders').status_code == 302               # still logged out
    from shop.models import load_user_from_session
    guest_id = db().execute('SELECT user_id FROM orders WHERE id = ?', (order_id,)).fetchone()[0]
    with app.app_context():
        assert load_user_from_session(f'{guest_id}.0') is None


def test_guest_cancels_and_stock_comes_back(app, db, checkout_details):
    g = guest_with_cart(app, 5, 1)
    before = db().execute('SELECT stock FROM products WHERE id = 5').fetchone()[0]
    order_id = order_id_from(place(g, checkout_details))
    r = g.post(f'/orders/{order_id}/cancel', data={'reason': 'changed_mind'})
    assert r.status_code == 302
    assert db().execute('SELECT status FROM orders WHERE id = ?', (order_id,)).fetchone()[0] == 'Cancelled'
    assert db().execute('SELECT stock FROM products WHERE id = 5').fetchone()[0] == before


def test_guest_pays_by_mpesa(app, db, checkout_details, monkeypatch):
    import shop.views.orders as ov
    calls = []
    monkeypatch.setattr(ov, 'lipa_na_mpesa_stk_push',
                        lambda amount, phone, order_id: calls.append((amount, phone)) or
                        {'ResponseCode': '0', 'CheckoutRequestID': 'ws_CO_guest_1'})
    g = guest_with_cart(app, 3, 1)
    r = g.post('/checkout', data={**checkout_details, 'payment_method': 'Lipa na M-Pesa', 'phone_number': '0712345678'})
    order_id = order_id_from(r)
    assert calls == [(899, '0712345678')]
    assert db().execute('SELECT status FROM orders WHERE id = ?', (order_id,)).fetchone()[0] == 'Pending Payment'
    assert g.get(f'/orders/{order_id}/payment-status').get_json()['waiting'] is True


def test_double_tap_makes_one_guest_order(app, db, checkout_details):
    g = guest_with_cart(app)
    g.get('/checkout')
    with g.session_transaction() as s:
        token = s['checkout_token']
    first = order_id_from(place(g, checkout_details, checkout_token=token))
    again = app.test_client()                     # the second tap's cookie still had the cart and the token
    with again.session_transaction() as s:
        s['checkout_token'] = token
    again.post('/cart/add/5', data={'quantity': 1}, headers=AJAX)
    r = place(again, checkout_details, checkout_token=token)
    assert order_id_from(r) == first
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 1
    assert db().execute('SELECT COUNT(*) FROM users WHERE is_guest = 1').fetchone()[0] == 1
    assert again.get(f'/orders/{first}').status_code == 200


def test_open_guest_orders_per_phone_are_limited(app, db, checkout_details):
    limit = guest_orders.GUEST_ORDERS_PER_PHONE_PER_DAY
    placed = []
    for _ in range(limit):
        g = guest_with_cart(app)
        placed.append((g, order_id_from(place(g, checkout_details))))
    r = place(guest_with_cart(app), {**checkout_details, 'contact_phone': '+254712345678'})   # same number, other form
    assert r.status_code == 200 and 'orders today without an account' in r.get_data(as_text=True)
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == limit
    order_id_from(place(guest_with_cart(app), {**checkout_details, 'contact_phone': '0722000111'}))   # another number
    g, first = placed[0]
    g.post(f'/orders/{first}/cancel', data={'reason': 'other'})                  # a cancelled order no longer counts
    order_id_from(place(guest_with_cart(app), checkout_details))


def test_promo_code_counts_per_phone_for_guests(app, db, checkout_details):
    c = db()
    c.execute("INSERT INTO promo_codes (code, kind, value, first_order_only) VALUES ('KARIBU', 'amount', 100, 1)")
    c.commit()
    g = guest_with_cart(app, 5, 1)
    first = order_id_from(place(g, checkout_details, promo_code='KARIBU'))
    assert db().execute('SELECT promo_code, discount FROM orders WHERE id = ?', (first,)).fetchone() == ('KARIBU', 100)
    second = guest_with_cart(app, 5, 1)
    r = place(second, checkout_details, promo_code='KARIBU')             # same phone, new browser: no second discount
    order_id = order_id_from(r)
    assert db().execute('SELECT promo_code, discount FROM orders WHERE id = ?', (order_id,)).fetchone() == (None, 0)
    flashes = second.get(f'/orders/{order_id}').get_data(as_text=True)
    assert 'placed without code KARIBU' in flashes and 'ordered before' in flashes


def test_guest_order_texts_the_tracking_link_and_sends_no_email(app, db, checkout_details, monkeypatch):
    monkeypatch.setenv('AT_USERNAME', 'sandbox')
    monkeypatch.setenv('AT_API_KEY', 'test')
    from shop import outbox
    monkeypatch.setattr(outbox, 'send_soon', lambda ids: None)
    order_id_from(place(guest_with_cart(app), checkout_details))
    rows = db().execute('SELECT channel, recipient, body FROM outbox').fetchall()
    assert [r[0] for r in rows] == ['sms']
    assert rows[0][1] == '0712345678' and '/track/' in rows[0][2]


@pytest.mark.parametrize('how', ['login', 'register'])
def test_guest_keeps_the_order_in_an_account(app, db, checkout_details, monkeypatch, how):
    sent = {}
    monkeypatch.setattr('shop.views.auth.send_verification_email', lambda email, code: sent.update(code=code) or True)
    g = guest_with_cart(app)
    order_id = order_id_from(place(g, checkout_details))
    r = g.post(f'/orders/{order_id}/keep', data={'to': how})
    assert r.status_code == 302 and f'/{how}?next=' in r.headers['Location']
    if how == 'login':
        g.post(r.headers['Location'], data={'login_identifier': 'jane', 'password': 'janepass'})
        owner = 'jane'
    else:
        g.get(r.headers['Location'])
        g.post('/register', data={'username': 'amina', 'email': 'amina@example.com', 'password': 'Amina-pass-1',
                                  'confirm_password': 'Amina-pass-1'})
        r = g.post('/verify_email', data={'email': 'amina@example.com', 'verification_code': sent['code']})
        assert r.headers['Location'].endswith(f'/orders/{order_id}')
        owner = 'amina'
    assert db().execute('''SELECT u.username FROM orders o JOIN users u ON u.id = o.user_id WHERE o.id = ?''',
                        (order_id,)).fetchone()[0] == owner
    page = g.get(f'/orders/{order_id}').get_data(as_text=True)
    assert 'id="guest-box"' not in page and 'Buy again' in page
    assert f'/orders/{order_id}' in g.get('/orders').get_data(as_text=True)


def test_plain_login_does_not_take_guest_orders(app, db, checkout_details):
    """A shared phone: logging in without pressing "keep" leaves the earlier guest order alone."""
    g = guest_with_cart(app)
    order_id = order_id_from(place(g, checkout_details))
    g.post('/login', data={'login_identifier': 'jane', 'password': 'janepass'})
    assert db().execute('SELECT u.is_guest FROM orders o JOIN users u ON u.id = o.user_id WHERE o.id = ?',
                        (order_id,)).fetchone()[0] == 1


def test_staff_see_guest_orders_but_not_guest_members(app, db, login, checkout_details):
    order_id = order_id_from(place(guest_with_cart(app), checkout_details))
    admin = login('admin', 'adminpass')
    members = admin.get('/admin/members').get_data(as_text=True)
    assert 'Guest ' not in members and 'guest.invalid' not in members
    page = admin.get(f'/admin/orders/{order_id}').get_data(as_text=True)
    assert 'Guest checkout' in page and 'guest.invalid' not in page


def test_checkout_mistakes_are_listed_at_the_top(app, checkout_details):
    """The page reloads at the top: without this, a phone shows nothing wrong and the order seems to be ignored."""
    g = guest_with_cart(app)
    assert 'id="checkout-errors"' not in g.get('/checkout').get_data(as_text=True)
    page = place(g, {**checkout_details, 'contact_phone': '12345', 'contact_name': ''}).get_data(as_text=True)
    assert "Your order isn't placed yet. Please fix these 2:" in page
    assert page.index('id="checkout-errors"') < page.index('Order summary')
    for field in ('contact_phone', 'contact_name'):
        assert f'href="#err-{field}"' in page and f'id="err-{field}"' in page


def test_staff_page_for_a_cash_guest_order(app, login, checkout_details):
    order_id = order_id_from(place(guest_with_cart(app), checkout_details))
    page = login('admin', 'adminpass').get(f'/admin/orders/{order_id}').get_data(as_text=True)
    assert 'Guest order: no email or SMS goes out' in page and 'notified by email' not in page
    # Shipped is the big button and "Paid" is never preselected: one careless click marked a cash order as paid
    assert 'name="status" value="Shipped"' in page.split('id="main-step-form"')[1].split('</form>')[0]
    choices = page.split('id="status-form"')[1].split('</form>')[0]
    assert choices.index('<option value="">Choose a status') < choices.index('<option value="Paid"')
