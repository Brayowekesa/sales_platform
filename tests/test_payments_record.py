"""Every M-Pesa result is recorded, whatever the order's state (critique C2, S3)."""
import pytest

import shop.views.orders as ov
from shop.payments import mpesa_callback_signature


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


@pytest.fixture
def mpesa(monkeypatch):
    sent = []

    def fake_push(amount, phone, oid):
        sent.append(oid)
        return {'ResponseCode': '0', 'CheckoutRequestID': f'ws_CO_{oid}_{len(sent)}'}
    monkeypatch.setattr(ov, 'lipa_na_mpesa_stk_push', fake_push)
    return sent


def place(login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
                                 'shipping_address': 'Moi Ave', 'payment_method': 'Lipa na M-Pesa'})
    oid, cr, total = db().execute('SELECT id, transaction_id, total_amount FROM orders ORDER BY id DESC').fetchone()
    return oid, cr, total


def callback(app, oid, cr, code=0, amount=None, receipt='SLK4H7X2PQ'):
    with app.app_context():
        sig = mpesa_callback_signature(str(oid))
    items = [{'Name': 'Amount', 'Value': amount}, {'Name': 'MpesaReceiptNumber', 'Value': receipt}] if code == 0 else []
    body = {'Body': {'stkCallback': {'ResultCode': code, 'CheckoutRequestID': cr, 'ResultDesc': 'The service request is processed successfully.' if code == 0 else 'Request cancelled by user',
                                     'CallbackMetadata': {'Item': items}}}}
    return app.test_client().post(f'/mpesa_callback?order_id={oid}&sig={sig}', json=body)


def payments(db, oid):
    return db().execute('SELECT status, mpesa_receipt, amount_requested, amount_paid, phone_hash FROM payments WHERE order_id=? ORDER BY id',
                        (oid,)).fetchall()


def test_prompt_and_payment_are_recorded(app, login, db, mpesa):
    oid, cr, total = place(login, db)
    [(status, receipt, asked, paid, phone)] = payments(db, oid)
    assert (status, receipt, asked, paid) == ('requested', None, total, None)
    assert phone and '0712' not in phone and '712345678' not in phone          # only a keyed hash
    callback(app, oid, cr, amount=total)
    assert payments(db, oid)[0][:4] == ('paid', 'SLK4H7X2PQ', total, total)
    assert db().execute('SELECT status, payment_status FROM orders WHERE id=?', (oid,)).fetchone() == ('Paid', 'paid')


def test_safaricom_retry_is_recorded_once(app, login, db, mpesa):
    oid, cr, total = place(login, db)
    callback(app, oid, cr, amount=total)
    callback(app, oid, cr, amount=total)
    assert len(payments(db, oid)) == 1
    assert db().execute("SELECT COUNT(*) FROM order_status_history WHERE order_id=? AND status='Paid'", (oid,)).fetchone()[0] == 1


def test_same_receipt_on_another_prompt_is_ignored(app, login, db, mpesa):
    oid1, cr1, total = place(login, db)
    callback(app, oid1, cr1, amount=total)
    oid2, cr2, _ = place(login, db)
    callback(app, oid2, cr2, amount=total)                                 # replayed receipt
    assert payments(db, oid2)[0][0] == 'duplicate'
    assert db().execute('SELECT status, payment_status FROM orders WHERE id=?', (oid2,)).fetchone() == ('Pending Payment', 'unpaid')


def test_late_payment_on_a_cancelled_order_is_recorded_and_flagged(app, login, db, mpesa, monkeypatch):
    alerts = []
    monkeypatch.setattr(ov.alerts, 'payment_problem', lambda oid, what: alerts.append((oid, what)))
    oid, cr, total = place(login, db)
    login('jane', 'janepass').post(f'/orders/{oid}/cancel', data={'reason': 'changed_mind'})
    assert db().execute('SELECT status FROM orders WHERE id=?', (oid,)).fetchone()[0] == 'Cancelled'
    callback(app, oid, cr, amount=total)
    assert payments(db, oid)[0][:2] == ('late', 'SLK4H7X2PQ')
    assert db().execute('SELECT status, payment_status, amount_paid, refund_due FROM orders WHERE id=?', (oid,)).fetchone() \
        == ('Cancelled', 'refund_due', total, total)
    assert alerts and alerts[0][0] == oid and 'refund is owed' in alerts[0][1]
    assert b'after the order was cancelled' in login('jane', 'janepass').get(f'/orders/{oid}').data
    # staff send it back and record it
    login('admin', 'adminpass').post(f'/admin/orders/{oid}/refund', data={'amount': total, 'method': 'mpesa', 'reference': 'RFD0001'})
    assert db().execute('SELECT payment_status, refund_due FROM orders WHERE id=?', (oid,)).fetchone() == ('refunded', 0)


def test_late_payment_after_a_failure_lets_staff_reopen_as_paid(app, login, db, mpesa):
    oid, cr, total = place(login, db)
    callback(app, oid, cr, code=1032)
    assert db().execute('SELECT status FROM orders WHERE id=?', (oid,)).fetchone()[0] == 'Payment Failed'
    callback(app, oid, cr, amount=total, receipt='LATE000001')    # money arrives anyway (e.g. found by asking Safaricom)
    assert db().execute('SELECT payment_status, refund_due FROM orders WHERE id=?', (oid,)).fetchone() == ('refund_due', total)
    login('admin', 'adminpass').post(f'/admin/orders/update_status/{oid}', data={'status': 'Paid'})
    assert db().execute('SELECT status, payment_status, refund_due FROM orders WHERE id=?', (oid,)).fetchone() == ('Paid', 'paid', 0)


def test_failed_result_after_payment_changes_nothing(app, login, db, mpesa):
    oid, cr, total = place(login, db)
    callback(app, oid, cr, amount=total)
    callback(app, oid, cr, code=1032)
    assert payments(db, oid)[0][0] == 'paid'
    assert db().execute('SELECT status FROM orders WHERE id=?', (oid,)).fetchone()[0] == 'Paid'


def test_unknown_prompt_is_refused(app, login, db, mpesa):
    oid, cr, total = place(login, db)
    assert callback(app, oid, 'ws_CO_not_ours', amount=total).status_code == 404
    assert payments(db, oid)[0][0] == 'requested'


def test_overpayment_is_owed_back(app, login, db, mpesa):
    oid, cr, total = place(login, db)
    callback(app, oid, cr, amount=total + 200)
    assert db().execute('SELECT status, payment_status, refund_due FROM orders WHERE id=?', (oid,)).fetchone() == ('Paid', 'refund_due', 200)
    login('admin', 'adminpass').post(f'/admin/orders/{oid}/refund', data={'amount': 200, 'method': 'wallet'})
    assert db().execute('SELECT status, payment_status, refund_due FROM orders WHERE id=?', (oid,)).fetchone() == ('Paid', 'paid', 0)


def test_payments_page_and_csv(app, login, db, mpesa):
    oid, cr, total = place(login, db)
    callback(app, oid, cr, amount=total)
    oid2, cr2, _ = place(login, db)
    callback(app, oid2, cr2, code=1032)
    admin = login('admin', 'adminpass')
    page = admin.get('/admin/payments').data.decode()
    assert 'SLK4H7X2PQ' in page and f'#{oid2}' in page and 'Request cancelled by user' in page
    only_paid = admin.get('/admin/payments?status=paid').data.decode()
    assert f'#{oid}' in only_paid and f'#{oid2}<' not in only_paid
    assert 'SLK4H7X2PQ' in admin.get('/admin/payments?q=slk4h7x2pq').data.decode()
    csv = admin.get('/admin/payments.csv?status=paid').data.decode('utf-8-sig')
    assert csv.splitlines()[0].startswith('Date,Order,Customer,Status,M-Pesa receipt')
    assert len(csv.splitlines()) == 2 and 'SLK4H7X2PQ' in csv
    assert 'SLK4H7X2PQ' in admin.get(f'/admin/orders/{oid}').data.decode()
    assert login('jane', 'janepass').get('/admin/payments').status_code == 302


def test_payment_problem_alert_is_sent(app, login, db, mpesa):
    from shop import alerts
    c = db(); c.execute("INSERT INTO settings (key, value) VALUES ('alert_email', 'owner@example.com')"); c.commit()
    from shop.extensions import mail
    oid, cr, total = place(login, db)
    with mail.record_messages() as outbox:
        with app.test_request_context():
            alerts.payment_problem(oid, 'paid less than the order total')
    assert any(f'order #{oid}' in m.subject for m in outbox)
