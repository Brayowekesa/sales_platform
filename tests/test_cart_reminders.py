"""Abandoned cart reminders: who gets one, when, what it says, stopping them, and counting comebacks."""
from datetime import datetime, timedelta, timezone

import pytest

from shop import reminders
from shop.extensions import mail
from shop.reminders import send_cart_reminders, stop_token


@pytest.fixture(autouse=True)
def daytime(monkeypatch):
    """Reminders only go out by day; the tests can run at any hour."""
    monkeypatch.setattr(reminders, 'is_daytime', lambda: True)


def hours_ago(h):
    return (datetime.now(timezone.utc) - timedelta(hours=h)).strftime('%Y-%m-%d %H:%M:%S')


def age_cart(db, hours, user='jane'):
    c = db()
    c.execute('UPDATE carts SET added_at = ? WHERE user_id = (SELECT id FROM users WHERE username = ?)', (hours_ago(hours), user))
    c.commit()


def run(app):
    with app.app_context(), mail.record_messages() as outbox:
        n = send_cart_reminders()
    return n, outbox


def jane_id(db):
    return db().execute("SELECT id FROM users WHERE username='jane'").fetchone()[0]


def test_reminder_after_the_wait_once_a_week(app, login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 2})
    jane.post('/cart/add/1', data={'quantity': 1})
    assert run(app)[0] == 0                          # just added: too soon
    age_cart(db, 7)
    n, outbox = run(app)
    assert n == 1 and len(outbox) == 1
    msg = outbox[0]
    assert msg.recipients == ['Jane@Example.com']
    assert 'You left Cotton T-Shirt and 1 more item in your cart' in msg.subject
    assert 'Wireless Headphones' in msg.html and '/cart' in msg.html and '/cart/reminders/off/' in msg.html
    assert run(app)[0] == 0                          # not again this week
    row = db().execute('SELECT channels, items, cart_value FROM cart_reminders').fetchone()
    assert row == ('email', 3, 2 * 899 + 4999)


def test_no_reminder_for_old_carts_sold_out_items_staff_or_wait_zero(app, login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    age_cart(db, 24 * 8)                             # left more than a week ago
    assert run(app)[0] == 0
    age_cart(db, 7)
    c = db(); c.execute('UPDATE products SET stock = 0 WHERE id = 3'); c.commit()
    assert run(app)[0] == 0                          # everything sold out: nothing to remind about
    c.execute('UPDATE products SET stock = 10 WHERE id = 3'); c.commit()
    admin = login('admin', 'adminpass')
    admin.post('/cart/add/3', data={'quantity': 1})
    age_cart(db, 7, 'admin')
    admin.post('/admin/settings', data={'cart_reminder_hours': '0'})
    assert run(app)[0] == 0                          # reminders switched off
    admin.post('/admin/settings', data={'cart_reminder_hours': '6'})
    n, outbox = run(app)
    assert n == 1 and outbox[0].recipients == ['Jane@Example.com']   # the admin's own cart is never reminded


def test_promo_code_in_the_reminder(app, login, db):
    admin = login('admin', 'adminpass')
    r = admin.post('/admin/settings', data={'cart_reminder_code': 'nope'}, follow_redirects=True)
    assert b'There is no promo code NOPE' in r.data
    admin.post('/admin/promo-codes', data={'code': 'COMEBACK', 'kind': 'amount', 'value': '200', 'per_customer': '1', 'is_active': 'y'})
    admin.post('/admin/settings', data={'cart_reminder_code': 'comeback'})
    jane = login('jane', 'janepass')
    jane.post('/cart/add/5', data={'quantity': 1})
    age_cart(db, 10)
    _, outbox = run(app)
    assert 'Use code COMEBACK for KSh 200 off.' in outbox[0].html and 'COMEBACK' in outbox[0].body


def test_stop_link_works_without_login_and_needs_a_button(app, login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    age_cart(db, 7)
    with app.test_request_context():
        token = stop_token(jane_id(db))
    guest = app.test_client()
    assert b'Stop cart reminders?' in guest.get(f'/cart/reminders/off/{token}').data
    assert db().execute("SELECT reminders_off FROM users WHERE username='jane'").fetchone()[0] == 0   # a GET changes nothing
    r = guest.post(f'/cart/reminders/off/{token}', follow_redirects=True)
    assert b'Cart reminders are off' in r.data
    assert run(app)[0] == 0
    assert guest.get('/cart/reminders/off/forged-token').status_code == 404
    guest.post(f'/cart/reminders/off/{token}', data={'on': '1'})
    assert run(app)[0] == 1


def test_coming_back_and_ordering_is_counted(app, login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    age_cart(db, 7)
    run(app)
    pickup = db().execute("SELECT id FROM delivery_zones WHERE kind='pickup'").fetchone()[0]
    jane.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': str(pickup),
                                 'payment_method': 'Cash on Delivery'})
    oid = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    assert db().execute('SELECT order_id FROM cart_reminders').fetchone()[0] == oid
    page = login('admin', 'adminpass').get('/admin/settings').data.decode()
    assert '1 sent' in page and '1 came back and ordered' in page and 'KSh 899' in page


def test_cli_command(app, login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    age_cart(db, 7)
    with mail.record_messages() as outbox:
        result = app.test_cli_runner().invoke(args=['send-cart-reminders'])
    assert 'Sent 1 cart reminder(s).' in result.output and len(outbox) == 1
    assert 'http://localhost/cart' in outbox[0].body
