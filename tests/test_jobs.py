"""Background jobs runner, message outbox and M-Pesa follow-up (critique H2, C2, S2)."""
import json

import pytest

import shop.views.orders as ov
from shop import jobs, outbox, payments
from shop.extensions import mail
from shop.payments import mpesa_callback_signature
from conftest import PG_URL


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


def age(db, table, minutes, where='1=1'):
    """Make rows look older (database times are UTC text on SQLite, timestamps on PostgreSQL)."""
    from shop.security import utc_minutes_ago
    c = db()
    c.execute(f'UPDATE {table} SET created_at = ? WHERE {where}', (utc_minutes_ago(minutes),))
    c.commit()


# ------------------------------------------------------------------ outbox
def test_message_is_saved_then_sent(app, db):
    with app.app_context(), mail.record_messages() as sent:
        mid = outbox.queue('email', 'jane@example.com', 'Hello', subject='Hi')
    assert len(sent) == 1 and sent[0].subject == 'Hi'
    assert db().execute('SELECT status, attempts FROM outbox WHERE id=?', (mid,)).fetchone() == ('sent', 1)


def test_failed_send_is_retried_with_backoff_then_given_up(app, db, monkeypatch):
    tries = []

    def broken(*a, **k):
        tries.append(1)
        raise ConnectionError('mail server down')
    monkeypatch.setattr(mail, 'send', broken)
    with app.app_context():
        mid = outbox.queue('email', 'jane@example.com', 'Hello', subject='Hi')
        row = lambda: db().execute('SELECT status, attempts, last_error, send_after FROM outbox WHERE id=?', (mid,)).fetchone()
        assert row()[:3] == ('pending', 1, 'mail server down') and row()[3]
        assert outbox.drain() == 0 and len(tries) == 1               # not due yet (1 minute)
        for attempt in (2, 3, 4):
            c = db(); c.execute('UPDATE outbox SET send_after = NULL WHERE id=?', (mid,)); c.commit()
            outbox.drain()
            assert row()[1] == attempt
        assert row()[0] == 'failed' and len(tries) == 4
        c = db(); c.execute('UPDATE outbox SET send_after = NULL WHERE id=?', (mid,)); c.commit()
        outbox.drain()
        assert len(tries) == 4                                          # given up


def test_a_message_is_sent_once_and_stuck_ones_come_back(app, db):
    with app.app_context():
        mid = outbox.queue('email', 'jane@example.com', 'Hello', subject='Hi', send_now=False)
        c = db(); c.execute("UPDATE outbox SET status='sending', claimed_at='2000-01-01 00:00:00' WHERE id=?", (mid,)); c.commit()
        with mail.record_messages() as sent:
            assert outbox.send_ids([mid]) == 0                           # someone else has it
            outbox.drain()                                               # ...for too long: back in the queue, sent
            outbox.send_ids([mid])
        assert len(sent) == 1
    assert db().execute('SELECT status FROM outbox WHERE id=?', (mid,)).fetchone()[0] == 'sent'


def test_order_email_survives_a_mail_server_hiccup(login, db, app, monkeypatch, checkout_details):
    real_send, calls = mail.send, []

    def flaky(msg):
        calls.append(msg.subject)
        if len(calls) == 1:
            raise ConnectionError('timeout')
        return real_send(msg)
    monkeypatch.setattr(mail, 'send', flaky)
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    assert db().execute("SELECT status FROM outbox WHERE channel='email'").fetchone()[0] == 'pending'
    c = db(); c.execute('UPDATE outbox SET send_after = NULL'); c.commit()
    with app.app_context(), mail.record_messages() as sent:
        assert outbox.drain() == 1
    assert 'received' in sent[0].subject


# ------------------------------------------------------------------ M-Pesa follow-up
@pytest.fixture
def pending(login, db, monkeypatch):
    monkeypatch.setattr(ov, 'lipa_na_mpesa_stk_push', lambda amount, phone, oid: {'ResponseCode': '0', 'CheckoutRequestID': f'ws_CO_{oid}'})
    jane = login('jane', 'janepass')
    jane.post('/cart/add/5', data={'quantity': 1})
    jane.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
                                 'shipping_address': 'Moi Ave', 'payment_method': 'Lipa na M-Pesa'})
    oid, total = db().execute('SELECT id, total_amount FROM orders').fetchone()
    return oid, total


def stock(db):
    return db().execute('SELECT stock FROM products WHERE id=5').fetchone()[0]


def order_row(db, oid):
    return db().execute('SELECT status, payment_status FROM orders WHERE id=?', (oid,)).fetchone()


def test_fresh_prompts_are_left_alone(app, db, pending, monkeypatch):
    asked = []
    monkeypatch.setattr(payments, 'lipa_na_mpesa_query', lambda cr: asked.append(cr))
    with app.app_context():
        assert jobs.follow_up_payments() == {'settled': 0, 'expired': 0}
    assert asked == []


def test_query_settles_a_paid_prompt(app, db, pending, monkeypatch):
    oid, total = pending
    age(db, 'payments', 3)
    monkeypatch.setattr(payments, 'lipa_na_mpesa_query', lambda cr: {'result_code': 0, 'result_desc': 'processed successfully'})
    with app.app_context():
        assert jobs.follow_up_payments()['settled'] == 1
    assert order_row(db, oid) == ('Paid', 'paid')
    assert db().execute('SELECT status, amount_paid FROM payments WHERE order_id=?', (oid,)).fetchone() == ('paid', total)
    # the callback arrives after all: no change, but its receipt is filled in
    with app.app_context():
        sig = mpesa_callback_signature(str(oid))
    app.test_client().post(f'/mpesa_callback?order_id={oid}&sig={sig}', json={'Body': {'stkCallback': {
        'ResultCode': 0, 'CheckoutRequestID': f'ws_CO_{oid}', 'ResultDesc': 'ok', 'CallbackMetadata': {
            'Item': [{'Name': 'Amount', 'Value': total}, {'Name': 'MpesaReceiptNumber', 'Value': 'SLKLATE001'}]}}}})
    assert db().execute('SELECT status, mpesa_receipt FROM payments WHERE order_id=?', (oid,)).fetchone() == ('paid', 'SLKLATE001')
    assert db().execute("SELECT COUNT(*) FROM order_status_history WHERE order_id=? AND status='Paid'", (oid,)).fetchone()[0] == 1


def test_query_settles_a_cancelled_prompt(app, db, pending, monkeypatch):
    oid, _ = pending
    before = stock(db)
    age(db, 'payments', 3)
    monkeypatch.setattr(payments, 'lipa_na_mpesa_query', lambda cr: {'result_code': 1032, 'result_desc': 'Request cancelled by user'})
    with app.app_context():
        jobs.follow_up_payments()
    assert order_row(db, oid)[0] == 'Payment Failed' and stock(db) == before + 1


def test_still_waiting_is_asked_again_later_then_given_up(app, db, pending, monkeypatch):
    oid, total = pending
    before = stock(db)
    asked = []
    monkeypatch.setattr(payments, 'lipa_na_mpesa_query', lambda cr: asked.append(cr) or None)   # "being processed"
    age(db, 'payments', 5)
    with app.app_context():
        jobs.follow_up_payments()
        jobs.follow_up_payments()                                    # asked a moment ago: not again yet
    assert len(asked) == 1 and order_row(db, oid)[0] == 'Pending Payment'
    age(db, 'payments', 31)
    c = db(); c.execute('UPDATE payments SET checked_at = NULL'); c.commit()
    with app.app_context():
        assert jobs.follow_up_payments()['expired'] == 1
    assert order_row(db, oid)[0] == 'Payment Failed' and stock(db) == before + 1
    assert db().execute('SELECT status FROM payments WHERE order_id=?', (oid,)).fetchone()[0] == 'cancelled'
    # money turns up after all: recorded as late, refund owed
    with app.app_context():
        sig = mpesa_callback_signature(str(oid))
    app.test_client().post(f'/mpesa_callback?order_id={oid}&sig={sig}', json={'Body': {'stkCallback': {
        'ResultCode': 0, 'CheckoutRequestID': f'ws_CO_{oid}', 'ResultDesc': 'ok', 'CallbackMetadata': {
            'Item': [{'Name': 'Amount', 'Value': total}, {'Name': 'MpesaReceiptNumber', 'Value': 'SLKLATE002'}]}}}})
    assert order_row(db, oid) == ('Payment Failed', 'refund_due')


def test_query_handles_safaricom_answers(app, monkeypatch):
    class R:
        def __init__(self, data): self._d, self.content = data, b'x'
        def json(self): return self._d
        def raise_for_status(self): pass
    monkeypatch.setattr(payments.requests, 'get', lambda *a, **k: R({'access_token': 't'}))
    with app.app_context():
        monkeypatch.setattr(payments.requests, 'post', lambda *a, **k: R({'ResultCode': '1032', 'ResultDesc': 'cancelled'}))
        assert payments.lipa_na_mpesa_query('ws_1') == {'result_code': 1032, 'result_desc': 'cancelled'}
        monkeypatch.setattr(payments.requests, 'post', lambda *a, **k: R({'errorCode': '500.001.1001', 'errorMessage': 'processing'}))
        assert payments.lipa_na_mpesa_query('ws_1') is None


# ------------------------------------------------------------------ runner
def test_run_once_does_every_job_and_one_failure_doesnt_stop_the_rest(app, monkeypatch):
    def boom():
        raise RuntimeError('deals broke')
    monkeypatch.setattr('shop.deals.close_due_deals', boom)
    with app.app_context():
        results = jobs.run_once()
    assert results['deals_closed'] == 'error'
    assert set(results) == {'deals_closed', 'payments', 'booking_payments', 'installations_booked', 'cart_reminders', 'messages_sent', 'old_logs_deleted'}


def test_cli_run_jobs_once(app):
    result = app.test_cli_runner().invoke(args=['run-jobs', '--once'])
    assert result.exit_code == 0 and 'Jobs:' in result.output


def test_pages_leave_deals_to_the_jobs_runner_when_told(app, login, db):
    c = db()
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (5, 'Old deal', ?, 2, '2000-01-01 00:00:00')",
              (json.dumps([[1, 2000]]),))
    c.commit()
    app.config['RUN_JOBS_IN_WEB'] = False
    app.test_client().get('/deals')
    assert db().execute("SELECT status FROM group_deals").fetchone()[0] == 'active'
    app.config['RUN_JOBS_IN_WEB'] = True
    app.test_client().get('/deals')
    assert db().execute("SELECT status FROM group_deals").fetchone()[0] != 'active'


@pytest.mark.skipif(not PG_URL, reason='PostgreSQL only')
def test_only_one_runner_holds_the_lock(app):
    from shop.db import direct_connection
    a, b = direct_connection(PG_URL), direct_connection(PG_URL)
    try:
        assert jobs.take_lock(a) is True
        assert jobs.take_lock(b) is False
    finally:
        a.close(); b.close()
