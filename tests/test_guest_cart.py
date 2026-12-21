"""Visitors can fill a cart before logging in; it joins their account cart when they do (critique H3).
Checking out without an account is in test_guest_checkout.py."""
import re

from shop import guest_cart

AJAX = {'X-Requested-With': 'XMLHttpRequest'}


def account_cart(db, username='jane'):
    return db().execute('''SELECT c.product_id, c.quantity FROM carts c JOIN users u ON u.id = c.user_id
                           WHERE u.username = ? ORDER BY c.product_id''', (username,)).fetchall()


def test_visitor_adds_changes_and_removes_items(app):
    g = app.test_client()
    assert g.post('/cart/add/3', data={'quantity': 2}, headers=AJAX).get_json()['count'] == 2
    g.post('/cart/add/5', data={'quantity': 1}, headers=AJAX)
    assert g.get('/cart/count').get_json() == {'count': 3}
    page = g.get('/cart').get_data(as_text=True)
    assert 'Cotton T-Shirt' in page and 'Electric Kettle' in page and 'Your cart comes with you' in page
    shirt = guest_cart.line_id(3, None)
    g.post(f'/cart/line/{shirt}/update', data={'quantity': 4})
    assert g.get('/cart/count').get_json() == {'count': 5}
    g.post(f'/cart/line/{shirt}/remove')
    g.post(f'/cart/line/{shirt}/remove')                                       # a second tap takes nothing else out
    assert g.get('/cart/count').get_json() == {'count': 1}
    g.post('/cart/empty')
    assert g.get('/cart/count').get_json() == {'count': 0}


def test_visitor_cart_respects_stock(app):
    g = app.test_client()
    r = g.post('/cart/add/2', data={'quantity': 5}, headers=AJAX)                # only 3 Smartphones
    assert r.status_code == 400 and 'Only 3 left' in r.get_json()['message']
    g.post('/cart/add/2', data={'quantity': 3}, headers=AJAX)
    assert g.post('/cart/add/2', data={'quantity': 1}, headers=AJAX).status_code == 400
    assert g.post('/cart/add/4', data={'quantity': 1}, headers=AJAX).status_code == 400   # sold out


def test_cart_joins_the_account_on_login_and_checkout_continues(app, db, login, checkout_details):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})                              # already in her account cart
    g = app.test_client()
    g.post('/cart/add/3', data={'quantity': 2}, headers=AJAX)
    g.post('/cart/add/5', data={'quantity': 1}, headers=AJAX)
    r = g.get('/checkout')                       # guests may check out; the page offers to log in instead
    assert r.status_code == 200 and "checking out as a guest" in r.get_data(as_text=True)
    assert re.search(r'href="/login\?next=(/|%2F)checkout"', r.get_data(as_text=True))
    r = g.post('/login?next=/checkout', data={'login_identifier': 'jane', 'password': 'janepass'})
    assert r.headers['Location'].endswith('/checkout')
    assert account_cart(db) == [(3, 3), (5, 1)]
    with g.session_transaction() as s:
        assert guest_cart.KEY not in s
    g.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 1


def test_sign_up_from_checkout_logs_in_after_the_code_and_keeps_the_cart(app, db, monkeypatch):
    sent = {}
    monkeypatch.setattr('shop.views.auth.send_verification_email', lambda email, code: sent.update(code=code) or True)
    g = app.test_client()
    g.post('/cart/add/5', data={'quantity': 2}, headers=AJAX)
    login_page = g.get('/login?next=/checkout').get_data(as_text=True)
    assert re.search(r'href="/register\?next=(/|%2F)checkout"', login_page)
    g.get('/register?next=/checkout')
    g.post('/register', data={'username': 'amina', 'email': 'amina@example.com', 'password': 'Amina-pass-1',
                              'confirm_password': 'Amina-pass-1'})
    assert 'code' in sent, 'verification code was not sent'
    r = g.post('/verify_email', data={'email': 'amina@example.com', 'verification_code': sent['code']})
    assert r.status_code == 302 and r.headers['Location'].endswith('/checkout')
    assert account_cart(db, 'amina') == [(5, 2)]
    assert g.get('/checkout').status_code == 200


def test_code_typed_in_another_browser_does_not_log_that_browser_in(app, db, monkeypatch):
    sent = {}
    monkeypatch.setattr('shop.views.auth.send_verification_email', lambda email, code: sent.update(code=code) or True)
    app.test_client().post('/register', data={'username': 'amina', 'email': 'amina@example.com',
                                              'password': 'Amina-pass-1', 'confirm_password': 'Amina-pass-1'})
    other = app.test_client()
    r = other.post('/verify_email', data={'email': 'amina@example.com', 'verification_code': sent['code']})
    assert r.headers['Location'].endswith('/login')
    assert other.get('/wishlist').status_code == 302


def test_guest_cart_ignores_tampered_or_vanished_items(app, db, login):
    g = app.test_client()
    with g.session_transaction() as s:
        s[guest_cart.KEY] = [{'p': 'x', 'q': 1}, {'p': 3, 'q': -2}, {'p': 999, 'q': 1}, {'p': 5, 'q': 1}]
    assert g.get('/cart/count').get_json() == {'count': 2}            # 999 counts until the cart page checks it
    page = g.get('/cart').get_data(as_text=True)
    assert 'Electric Kettle' in page
    g.post('/login', data={'login_identifier': 'jane', 'password': 'janepass'})
    assert account_cart(db) == [(5, 1)]                                 # the missing product is dropped
