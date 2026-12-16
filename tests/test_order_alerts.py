"""Order alerts for staff: SMS/WhatsApp/email on new orders, payments, cancellations and sell-outs;
settings, quiet hours, the test button, and the admin pages' new-order badge."""
from datetime import datetime, timezone

import pytest

from shop import alerts
from shop.db import get_db_connection
from shop.extensions import mail
from shop.payments import mpesa_callback_signature


@pytest.fixture
def texts(monkeypatch):
    """Capture SMS instead of sending them (as if Africa's Talking were set up)."""
    sent = []
    monkeypatch.setenv('AT_USERNAME', 'sandbox')
    monkeypatch.setenv('AT_API_KEY', 'test')
    monkeypatch.setattr('shop.notifications.send_sms', lambda phone, text: sent.append((phone, text)) or True)
    return sent


def staff(sent):
    return [(p, t) for p, t in sent if p in ('+254711000001', '+254722000002')]


def set_settings(db, **values):
    c = db()
    for k, v in values.items():
        c.execute('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value', (k, v))
    c.commit()


def order_cash(login, checkout_details, product=1, qty=1):
    jane = login('jane', 'janepass')
    jane.post(f'/cart/add/{product}', data={'quantity': qty})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    return jane


def test_new_order_texts_every_staff_phone_with_the_details(app, login, db, texts, checkout_details):
    set_settings(db, alert_phones='0711 000 001, +254722000002')
    order_cash(login, checkout_details, product=1, qty=2)
    oid = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    got = staff(texts)
    assert [p for p, _ in got] == ['+254711000001', '+254722000002']
    text = got[0][1]
    assert f'New order #{oid}' in text and 'KSh 9,998' in text and 'Cash on Delivery' in text
    assert 'Test Buyer 0712345678' in text and 'Wireless Headphones x2' in text
    assert f'/admin/orders/{oid}' in text


def test_last_item_sold_is_mentioned(app, login, db, texts, checkout_details):
    set_settings(db, alert_phones='0711000001')
    c = db(); c.execute('UPDATE products SET stock = 1 WHERE id = 1'); c.commit()
    order_cash(login, checkout_details, product=1)
    assert 'Now sold out: Wireless Headphones' in staff(texts)[0][1]


def test_mpesa_orders_alert_when_paid_not_when_placed(app, db, texts):
    set_settings(db, alert_phones='0711000001')
    c = db()
    c.execute("INSERT INTO orders(user_id,total_amount,status,payment_method,transaction_id,contact_name) "
              "VALUES(2,500,'Pending Payment','Lipa na M-Pesa','ws_CO_1','Amina')")
    oid = c.execute('SELECT max(id) FROM orders').fetchone()[0]
    c.execute('INSERT INTO order_items(order_id,product_id,quantity,price) VALUES(?,5,2,250)', (oid,)); c.commit()
    with app.test_request_context():
        assert alerts.order_event(oid, 'new_order') is None
        sig = mpesa_callback_signature(str(oid))
    assert staff(texts) == []
    body = {'Body': {'stkCallback': {'ResultCode': 0, 'CheckoutRequestID': 'ws_CO_1', 'ResultDesc': 'ok',
                                     'CallbackMetadata': {'Item': [{'Name': 'Amount', 'Value': 500},
                                                                   {'Name': 'MpesaReceiptNumber', 'Value': 'R1'}]}}}}
    app.test_client().post(f'/mpesa_callback?order_id={oid}&sig={sig}', json=body)
    assert f'M-Pesa paid for order #{oid}' in staff(texts)[0][1]


def test_customer_cancel_alerts_and_events_can_be_switched_off(app, login, db, texts, checkout_details):
    set_settings(db, alert_phones='0711000001', alert_events='cancelled')
    jane = order_cash(login, checkout_details)
    assert staff(texts) == []                                    # new orders switched off
    oid = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    jane.post(f'/orders/{oid}/cancel', data={'reason': 'changed_mind'})
    assert f'Customer cancelled order #{oid}' in staff(texts)[0][1]
    set_settings(db, alert_events='none')
    order_cash(login, checkout_details)
    assert len(staff(texts)) == 1


def test_alert_email_and_quiet_hours(app, login, db, texts, checkout_details, monkeypatch):
    set_settings(db, alert_phones='0711000001', alert_email='owner@example.com', alert_quiet='0-0')
    monkeypatch.setattr(alerts, 'is_quiet', lambda settings, now=None: True)
    with mail.record_messages() as outbox:
        order_cash(login, checkout_details)
    assert staff(texts) == []                                    # night: no SMS
    mine = [m for m in outbox if m.recipients == ['owner@example.com']]
    assert len(mine) == 1 and mine[0].subject.startswith('New order #')


def test_quiet_hours_rules():
    assert alerts.parse_quiet('22-7') == (22, 7) and alerts.parse_quiet('7-7') is None and alerts.parse_quiet('25-3') is None
    at = lambda h: datetime(2026, 12, 8, h - 3 if h >= 3 else h + 21, 0, tzinfo=timezone.utc)   # Nairobi = UTC+3
    s = {'alert_quiet': '22-7'}
    assert alerts.is_quiet(s, at(23)) and alerts.is_quiet(s, at(2)) and not alerts.is_quiet(s, at(7)) and not alerts.is_quiet(s, at(14))
    assert not alerts.is_quiet({}, at(23))


def test_whatsapp_uses_an_approved_template(app, db, monkeypatch):
    monkeypatch.setenv('WHATSAPP_TOKEN', 'tok')
    monkeypatch.setenv('WHATSAPP_PHONE_ID', '555')
    calls = []

    class Ok:
        def raise_for_status(self):
            pass
    monkeypatch.setattr(alerts.requests, 'post', lambda url, json, timeout, headers: calls.append((url, json, headers)) or Ok())
    with app.app_context():
        assert alerts.send_whatsapp('+254711000001', 'New order\n#5   KSh 900')
    url, body, headers = calls[0]
    assert url.endswith('/555/messages') and headers['Authorization'] == 'Bearer tok' and body['to'] == '254711000001'
    assert body['template']['name'] == 'order_alert'
    assert body['template']['components'][0]['parameters'][0]['text'] == 'New order #5 KSh 900'


def test_settings_validation_and_test_button(app, login, db, texts):
    admin = login('admin', 'adminpass')
    r = admin.post('/admin/settings', data={'alert_phones': '0711000001, 12', 'alert_quiet': 'nights'}, follow_redirects=True)
    assert b'Staff phones: enter up to 3' in r.data and b'Quiet hours: write two hours' in r.data
    r = admin.post('/admin/settings', data={'alert_phones': '0711000001,0722000002', 'alert_event': ['new_order', 'paid'],
                                            'alert_quiet': '22-7'}, follow_redirects=True)
    assert b'Shop settings saved' in r.data
    saved = dict(db().execute("SELECT key, value FROM settings WHERE key LIKE 'alert%'").fetchall())
    assert saved['alert_phones'] == '0711000001, 0722000002' and saved['alert_events'] == 'new_order,paid'
    page = admin.get('/admin/settings').data.decode()
    assert 'Order alerts to your phone' in page and 'SMS on' in page and 'id="alert-paid" name="alert_event" value="paid" checked' in page
    assert 'id="alert-cancelled" name="alert_event" value="cancelled" >' in page
    r = admin.post('/admin/settings/test-alert', follow_redirects=True)
    assert b'Test alert sent: 2 SMS' in r.data and len(staff(texts)) == 2      # quiet hours don't block the test


def test_admin_badge_summary(app, login, db, checkout_details):
    admin = login('admin', 'adminpass')
    assert admin.get('/admin/alerts/summary').get_json()['to_handle'] == 0
    assert 'id="orderSound"' in admin.get('/admin/orders').data.decode()
    order_cash(login, checkout_details)
    data = login('admin', 'adminpass').get('/admin/alerts/summary').get_json()
    oid = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    assert data['to_handle'] == 1 and data['last'] == oid and data['newest']['text'].startswith(f'#{oid} · KSh')
    assert login('jane', 'janepass').get('/admin/alerts/summary').status_code == 302


def test_wallet_order_alert_shows_the_amount_not_zero(app, db):
    c = db()
    uid = c.execute("SELECT id FROM users WHERE username = 'jane'").fetchone()[0]
    oid = c.execute("""INSERT INTO orders (user_id, subtotal, delivery_fee, total_amount, wallet_used, status, payment_method,
                       contact_name, contact_phone, delivery_method, delivery_zone)
                       VALUES (?, 1500, 150, 0, 1650, 'Paid', 'Wallet', 'Jane', '0712345678', 'delivery', 'Nairobi CBD')""",
                    (uid,)).lastrowid
    c.commit()
    with app.app_context(), get_db_connection() as conn:
        order = conn.execute('SELECT * FROM orders WHERE id = ?', (oid,)).fetchone()
        text = alerts.order_text(conn, order, 'New order')
        assert 'KSh 1,650 paid from wallet' in text and 'KSh 0' not in text
        conn.execute('UPDATE orders SET total_amount = 1000, wallet_used = 650, payment_method = ? WHERE id = ?', ('Cash on Delivery', oid))
        order = conn.execute('SELECT * FROM orders WHERE id = ?', (oid,)).fetchone()
        assert 'KSh 1,000 (Cash on Delivery) + KSh 650 from wallet' in alerts.order_text(conn, order, 'New order')


def test_customer_order_text_names_the_order_once(app, login, db, texts, checkout_details):
    order_cash(login, checkout_details)
    ref = db().execute('SELECT ref FROM orders ORDER BY id DESC LIMIT 1').fetchone()[0]
    received = [t for p, t in texts if 'received' in t and p not in ('+254711000001', '+254722000002')][0]
    assert f'Order {ref} received.' in received and received.count(ref) == 1
