"""The rider's page: what to collect, the PIN, and telling the shop when a parcel can't be delivered."""
import html
import re

import pytest

from shop.delivery import MAX_FAIL_REPORTS_PER_DAY, rider_token
from shop.extensions import mail


@pytest.fixture
def order(login, db, checkout_details):
    """A cash order placed by jane and sent out by the shop; returns its id."""
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    zone = db().execute("SELECT id FROM delivery_zones WHERE name='Nairobi CBD'").fetchone()[0]
    jane.post('/checkout', data={**checkout_details, 'delivery_zone': str(zone), 'shipping_address': 'Moi Ave\nShop 4', 'payment_method': 'Cash on Delivery'})
    oid = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    login('admin', 'adminpass').post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped'})
    return oid


@pytest.fixture
def path(app, order):
    with app.test_request_context():
        return f'/deliver/{rider_token(order)}'


def one(db, sql, *values):
    return db().execute(sql, values).fetchone()


def change(db, sql, *values):
    c = db()
    c.execute(sql, values)
    c.commit()


def text(response):
    return html.unescape(re.sub(r'\s+', ' ', response.data.decode()))


def test_what_to_collect_goes_by_the_money_not_the_payment_method(app, db, order, path):
    rider = app.test_client()
    total = f"KSh {one(db, 'SELECT total_amount FROM orders WHERE id=?', order)[0]:,.0f}"
    page = text(rider.get(path))
    assert 'Collect from the customer' in page and total in page and 'Already paid' not in page

    change(db, "UPDATE orders SET payment_method='M-Pesa' WHERE id=?", order)               # sent out before it was paid
    page = text(rider.get(path))
    assert 'Collect from the customer' in page and total in page and 'Already paid' not in page

    change(db, "UPDATE orders SET payment_method='Cash on Delivery', payment_status='paid', amount_paid=total_amount WHERE id=?", order)
    page = text(rider.get(path))
    assert 'Already paid' in page and "Don't collect any money" in page and 'Collect from' not in page


def test_till_number_is_shown_only_when_there_is_one(app, path):
    rider = app.test_client()
    app.config['MPESA_TILL_NUMBER'] = ''
    assert 'Buy Goods' not in text(rider.get(path))
    app.config['MPESA_TILL_NUMBER'] = '5551234'
    try:
        assert 'Buy Goods, till <strong>5551234' in text(rider.get(path))
    finally:
        app.config['MPESA_TILL_NUMBER'] = ''


def test_page_has_the_reference_an_address_search_and_the_shop(app, db, order, path):
    change(db, "UPDATE settings SET value='0700111222' WHERE key='phone'")
    if not one(db, "SELECT 1 FROM settings WHERE key='phone'"):
        change(db, "INSERT INTO settings (key, value) VALUES ('phone', '0700111222')")
    ref = one(db, 'SELECT ref FROM orders WHERE id=?', order)[0]
    page = text(app.test_client().get(path))
    assert ref and f'<h1>{ref}</h1>' in page
    assert 'Find it on Google Maps' in page and 'query=Moi%20Ave%20Shop%204%20Nairobi%20CBD' in page
    assert 'Call the shop' in page
    change(db, 'UPDATE orders SET delivery_lat=-1.28, delivery_lng=36.82 WHERE id=?', order)
    assert 'query=-1.28,36.82' in text(app.test_client().get(path))
    assert 'Call the shop' in text(app.test_client().get('/deliver/not-a-real-token'))


@pytest.mark.parametrize('typed', ['', '12', '12345', 'é123', '١٢٣٤', 'abcd'])
def test_a_slip_is_not_a_wrong_guess(app, db, order, path, typed):
    r = app.test_client().post(path, data={'pin': typed})
    assert r.status_code == 200 and 'Enter the 4 numbers' in text(r)
    assert not one(db, 'SELECT pin_attempts FROM orders WHERE id=?', order)[0]


def test_pin_with_a_space_works(app, db, order, path):
    pin = one(db, 'SELECT delivery_pin FROM orders WHERE id=?', order)[0]
    app.test_client().post(path, data={'pin': f'{pin[:2]} {pin[2:]}'})
    assert one(db, 'SELECT status, payment_status FROM orders WHERE id=?', order) == ('Delivered', 'paid')


def test_rider_reports_a_failed_delivery(app, db, login, order, path):
    change(db, "INSERT INTO settings (key, value) VALUES ('alert_email', 'owner@shop.test')")
    change(db, "INSERT INTO settings (key, value) VALUES ('alert_events', 'none')")          # this alert is always sent
    rider = app.test_client()
    with mail.record_messages() as outbox:
        page = text(rider.post(path, data={'reason': 'no_answer'}))
        assert 'the shop has been told' in page and 'name="pin"' in page                      # they can still deliver
        assert 'already saved for the shop' in text(rider.post(path, data={'reason': 'no_answer'}))   # tapped twice
    assert len(outbox) == 1 and 'Not delivered' in outbox[0].subject and 'Nobody answers the phone' in outbox[0].body
    rows = db().execute("SELECT note FROM order_status_history WHERE order_id=? AND status='Delivery attempted'", (order,)).fetchall()
    assert len(rows) == 1
    assert one(db, 'SELECT status FROM orders WHERE id=?', order)[0] == 'Shipped'

    assert 'could not reach anyone by phone' in text(login('jane', 'janepass').get(f'/orders/{order}'))
    admin = login('admin', 'adminpass')
    assert 'The rider could not deliver' in text(admin.get(f'/admin/orders/{order}'))
    assert 'the rider could not deliver. Call the customer' in text(admin.get('/admin/dashboard'))

    rider.post(path, data={'pin': one(db, 'SELECT delivery_pin FROM orders WHERE id=?', order)[0]})
    assert one(db, 'SELECT status FROM orders WHERE id=?', order)[0] == 'Delivered'
    assert 'the rider could not deliver' not in text(admin.get('/admin/dashboard'))


def test_rider_is_asked_to_call_when_no_alert_can_go_out(app, order, path):
    page = text(app.test_client().post(path, data={'reason': 'address'}))
    assert 'Please also call or WhatsApp them' in page and 'has been told' not in page


def test_reports_are_limited_and_checked(app, db, order, path):
    from shop.security import record_rate_event
    rider = app.test_client()
    assert 'Choose what happened' in text(rider.post(path, data={'reason': 'made-up'}))
    with app.test_request_context():
        for _ in range(MAX_FAIL_REPORTS_PER_DAY):
            record_rate_event('delivery_fail', f'order:{order}')
    assert 'already saved for the shop' in text(rider.post(path, data={'reason': 'refused'}))
    change(db, "UPDATE orders SET status='Processing' WHERE id=?", order)
    with app.test_request_context():
        from shop.delivery import report_failed_delivery
        change(db, 'DELETE FROM rate_limit_events')
        assert report_failed_delivery(order, 'refused')[0] is False
    assert one(db, "SELECT COUNT(*) FROM order_status_history WHERE status='Delivery attempted'")[0] == 0


def test_gift_sender_is_asked_to_pass_the_pin_on_without_sms(login, db, checkout_details):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    zone = one(db, "SELECT id FROM delivery_zones WHERE name='Nairobi CBD'")[0]
    jane.post('/checkout', data={**checkout_details, 'delivery_zone': str(zone), 'shipping_address': 'Kakamega', 'payment_method': 'Cash on Delivery',
                                 'is_gift': 'y', 'recipient_name': 'Mama Wanjiku', 'recipient_phone': '0722000111'})
    oid = one(db, 'SELECT MAX(id) FROM orders')[0]
    with mail.record_messages() as outbox:
        login('admin', 'adminpass').post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped'})
    pin = one(db, 'SELECT delivery_pin FROM orders WHERE id=?', oid)[0]
    body = next(m.body for m in outbox if 'Mama' in m.body)
    assert f'PIN is {pin}' in body and 'Please send it to Mama' in body and 'by SMS' not in body
    page = text(jane.get(f'/orders/{oid}'))
    assert 'Please send this PIN to' in page and "We've texted" not in page and 'wa.me/254722000111' in page


def test_odd_letters_in_other_codes_do_not_crash(app, db):
    import pyotp
    from shop.views.account import matching_step
    assert matching_step(pyotp.random_base32(), 'é12345') is None
    change(db, "UPDATE users SET confirmed=0, verification_code='123456', verification_code_expires='2099-01-01 00:00:00' WHERE username='jane'")
    r = app.test_client().post('/verify_email?email=jane@example.com', data={'email': 'jane@example.com', 'verification_code': 'é12345'})
    assert r.status_code < 500
