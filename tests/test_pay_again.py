"""Checkout service, M-Pesa prompt after the order is saved, and paying again after a failure (critique H6, C4, S4)."""
import pytest

import shop.views.orders as ov
from shop import checkout
from shop.payments import mpesa_callback_signature
from shop.security import utc_minutes_ago


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


@pytest.fixture
def prompts(monkeypatch):
    """Fake Safaricom: answers from `prompts.answers` (default: prompt sent)."""
    class P(list):
        answers = []
    sent = P()

    def push(amount, phone, oid):
        sent.append((amount, phone, oid))
        if sent.answers:
            return sent.answers.pop(0)
        return {'ResponseCode': '0', 'CheckoutRequestID': f'ws_CO_{oid}_{len(sent)}'}
    monkeypatch.setattr(ov, 'lipa_na_mpesa_stk_push', push)
    return sent


def order_with_code(login, db, admin_wallet=0):
    c = db()
    c.execute("INSERT INTO promo_codes (code, kind, value) VALUES ('KARIBU10', 'percent', 10)")
    c.commit()
    if admin_wallet:
        login('admin', 'adminpass').post('/admin/wallets/2', data={'action': 'topup', 'amount': str(admin_wallet), 'reference': 'TOPUP0001'})
    jane = login('jane', 'janepass')
    jane.post('/cart/add/5', data={'quantity': 1})                       # kettle 2,199
    data = {'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
            'shipping_address': 'Moi Ave', 'payment_method': 'Lipa na M-Pesa', 'promo_code': 'KARIBU10'}
    if admin_wallet:
        data['use_wallet'] = '1'
    jane.post('/checkout', data=data)
    return jane, db().execute('SELECT id FROM orders').fetchone()[0]


def age_prompts(db):
    """Make every prompt two minutes old, so a new one may be sent."""
    c = db()
    c.execute('UPDATE payments SET created_at = ?', (utc_minutes_ago(2),))
    c.execute('UPDATE orders SET prompt_sent_at = ?', (utc_minutes_ago(2),))
    c.commit()


def row(db, oid):
    return db().execute('SELECT status, payment_method, total_amount, discount, wallet_used FROM orders WHERE id=?', (oid,)).fetchone()


def stock(db):
    return db().execute('SELECT stock FROM products WHERE id=5').fetchone()[0]


def fail(app, db, oid):
    cr = db().execute('SELECT transaction_id FROM orders WHERE id=?', (oid,)).fetchone()[0]
    with app.app_context():
        sig = mpesa_callback_signature(str(oid))
    app.test_client().post(f'/mpesa_callback?order_id={oid}&sig={sig}', json={'Body': {'stkCallback': {
        'ResultCode': 1032, 'CheckoutRequestID': cr, 'ResultDesc': 'Request cancelled by user'}}})


def test_quote_applies_code_then_credit_then_wallet(app, db, login):
    c = db()
    c.execute("INSERT INTO promo_codes (code, kind, value) VALUES ('OFF200', 'amount', 200)")
    c.commit()
    login('admin', 'adminpass').post('/admin/wallets/2', data={'action': 'topup', 'amount': '1000', 'reference': 'TOPUP0002'})
    lines = [{'price': 2199, 'quantity': 1, 'deal': None}]
    with app.test_request_context():
        zone = {'kind': 'delivery', 'fee': 150, 'free_over': 3000, 'id': 1, 'name': 'X'}
        q = checkout.quote(2, lines, zone, 'OFF200', use_credit=True, use_wallet=True)
        assert (q.subtotal, q.delivery_fee, q.items_off, q.credit_used) == (2199, 150, 200, 0)
        assert q.still_to_pay == 2199 + 150 - 200 and q.wallet_used == 1000
        assert q.total == round(q.subtotal + q.delivery_fee - q.discount - q.credit_used - q.wallet_used, 2)
        q2 = checkout.quote(2, lines, zone, 'NOPE')
        assert q2.promo is None and q2.promo_error and q2.wallet_used == 0


def test_prompt_is_sent_after_the_order_is_saved(login, db, prompts, monkeypatch):
    seen = []
    real_start = checkout.start_mpesa

    def spy(order_id, phone, push):
        seen.append(row(db, order_id)[0])                                # saved and committed before Safaricom is called
        return real_start(order_id, phone, push)
    monkeypatch.setattr(checkout, 'start_mpesa', spy)
    order_with_code(login, db)
    assert seen == ['Pending Payment'] and len(prompts) == 1
    assert db().execute("SELECT status FROM payments").fetchone()[0] == 'requested'


def test_pay_again_after_a_failed_payment_keeps_prices_code_and_wallet(app, login, db, prompts):
    jane, oid = order_with_code(login, db, admin_wallet=500)
    before = row(db, oid)
    s0 = stock(db)
    fail(app, db, oid)
    assert row(db, oid)[0] == 'Payment Failed' and stock(db) == s0 + 1
    assert db().execute('SELECT uses FROM promo_codes').fetchone()[0] == 0
    page = jane.get(f'/orders/{oid}').data.decode()
    assert 'Pay again with M-Pesa' in page and 'code KARIBU10' in page
    r = jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0722111222'}, follow_redirects=True)
    assert b'Payment prompt sent' in r.data
    assert row(db, oid) == ('Pending Payment',) + before[1:]             # same total, discount and wallet money
    assert stock(db) == s0 and db().execute('SELECT uses FROM promo_codes').fetchone()[0] == 1
    assert prompts[-1][:2] == (before[2], '0722111222')
    assert db().execute('SELECT COUNT(*) FROM payments WHERE order_id=?', (oid,)).fetchone()[0] == 2


def test_pay_again_refused_when_stock_ran_out(app, login, db, prompts):
    jane, oid = order_with_code(login, db)
    fail(app, db, oid)
    c = db(); c.execute('UPDATE products SET stock = 0 WHERE id = 5'); c.commit()
    r = jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'}, follow_redirects=True)
    assert b'Not enough stock' in r.data and row(db, oid)[0] == 'Payment Failed' and len(prompts) == 1


def test_pay_again_is_only_for_the_owner_and_recent_orders(app, login, db, prompts):
    jane, oid = order_with_code(login, db)
    fail(app, db, oid)
    assert login('admin', 'adminpass').post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'}).status_code == 404
    c = db(); c.execute('UPDATE orders SET order_date = ? WHERE id = ?', (utc_minutes_ago(25 * 60), oid)); c.commit()
    r = jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'}, follow_redirects=True)
    assert b'can no longer be paid' in r.data and len(prompts) == 1


def test_switch_to_cash_on_delivery(app, login, db, prompts):
    jane, oid = order_with_code(login, db)
    fail(app, db, oid)
    r = jane.post(f'/orders/{oid}/pay-on-delivery', follow_redirects=True)
    assert b'pay when your order arrives' in r.data
    assert row(db, oid)[:2] == ('Processing', 'Cash on Delivery')
    assert jane.post(f'/orders/{oid}/pay-on-delivery', follow_redirects=True).data.count(b'can no longer be changed') == 1


def test_failed_prompt_start_and_resend_wait(app, login, db, prompts):
    prompts.answers.append({'ResponseCode': '1', 'ResponseDescription': 'Unable to lock subscriber.'})
    jane, oid = order_with_code(login, db)
    assert row(db, oid)[0] == 'Payment Failed'
    jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'})
    assert row(db, oid)[0] == 'Pending Payment'
    r = jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'}, follow_redirects=True)
    assert b'A prompt was just sent' in r.data and len(prompts) == 2
    age_prompts(db)
    jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'})
    assert len(prompts) == 3


def test_an_older_prompt_can_still_pay_but_only_the_latest_can_fail_the_order(app, login, db, prompts):
    jane, oid = order_with_code(login, db)
    first = db().execute('SELECT transaction_id, total_amount FROM orders WHERE id=?', (oid,)).fetchone()
    age_prompts(db)
    jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'})       # a second prompt
    with app.app_context():
        sig = mpesa_callback_signature(str(oid))
    cl = app.test_client()
    cl.post(f'/mpesa_callback?order_id={oid}&sig={sig}', json={'Body': {'stkCallback': {
        'ResultCode': 1037, 'CheckoutRequestID': first[0], 'ResultDesc': 'Timed out'}}})
    assert row(db, oid)[0] == 'Pending Payment'                       # the old prompt timing out doesn't fail it
    cl.post(f'/mpesa_callback?order_id={oid}&sig={sig}', json={'Body': {'stkCallback': {
        'ResultCode': 0, 'CheckoutRequestID': first[0], 'ResultDesc': 'ok', 'CallbackMetadata': {
            'Item': [{'Name': 'Amount', 'Value': first[1]}, {'Name': 'MpesaReceiptNumber', 'Value': 'OLDPROMPT1'}]}}}})
    assert row(db, oid)[0] == 'Paid'                                  # money from an older prompt still pays the order


def test_waiting_page_asks_for_status_without_reloading(login, db, prompts):
    jane, oid = order_with_code(login, db)
    page = jane.get(f'/orders/{oid}').data.decode()
    assert f'/orders/{oid}/payment-status' in page and 'w=' not in page
    data = jane.get(f'/orders/{oid}/payment-status').get_json()
    assert data['waiting'] is True and data['status'] == 'Pending Payment' and 0 < data['resend_in'] <= 60
    assert login('admin', 'adminpass').get(f'/orders/{oid}/payment-status').status_code == 404


def second_tap_during_the_first(monkeypatch, client, oid):
    """Fake Safaricom that is slow: while it answers the first "Pay again", the same customer taps it again.
    Returns a list that ends up holding the response to that second tap."""
    answer = ov.lipa_na_mpesa_stk_push
    second = []

    def slow_push(amount, phone, order_id):
        if not second:
            second.append(None)
            second[0] = client.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'}, follow_redirects=True)
        return answer(amount, phone, order_id)
    monkeypatch.setattr(ov, 'lipa_na_mpesa_stk_push', slow_push)
    return second


def test_two_quick_taps_on_pay_again_send_one_prompt(login, db, prompts, monkeypatch):
    jane, oid = order_with_code(login, db)
    age_prompts(db)                                                   # the first prompt timed out on the phone
    second = second_tap_during_the_first(monkeypatch, login('jane', 'janepass'), oid)
    r = jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'}, follow_redirects=True)
    assert b'Payment prompt sent' in r.data
    assert b'A prompt was just sent' in second[0].data
    assert len(prompts) == 2                                          # the checkout prompt and one "Pay again"
    assert db().execute('SELECT COUNT(*) FROM payments WHERE order_id=?', (oid,)).fetchone()[0] == 2


def test_two_quick_taps_after_a_failed_payment_send_one_prompt_and_take_stock_once(app, login, db, prompts, monkeypatch):
    jane, oid = order_with_code(login, db)
    s0 = stock(db)
    fail(app, db, oid)                                                # cancelled on the phone a moment ago
    second = second_tap_during_the_first(monkeypatch, login('jane', 'janepass'), oid)
    r = jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'}, follow_redirects=True)
    assert b'Payment prompt sent' in r.data and b'A prompt was just sent' in second[0].data
    assert len(prompts) == 2 and row(db, oid)[0] == 'Pending Payment' and stock(db) == s0


def test_pay_again_right_after_safaricom_refused_the_prompt(login, db, prompts):
    jane, oid = order_with_code(login, db)
    age_prompts(db)
    prompts.answers.append({'ResponseCode': '1', 'ResponseDescription': 'Unable to lock subscriber.'})
    r = jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'}, follow_redirects=True)
    assert b'could not start the payment' in r.data and row(db, oid)[0] == 'Payment Failed'
    r = jane.post(f'/orders/{oid}/pay-again', data={'phone_number': '0712345678'}, follow_redirects=True)
    assert b'Payment prompt sent' in r.data and len(prompts) == 3     # no minute's wait after a refused prompt


def test_code_that_covers_everything_sends_no_mpesa_prompt(login, db, prompts, checkout_details):
    """KSh 1,000 off a KSh 650 book at a pickup point: nothing to pay, so no KSh 0 prompt (Safaricom refuses it)."""
    c = db(); c.execute("INSERT INTO promo_codes (code, kind, value) VALUES ('GIFT1000', 'amount', 1000)"); c.commit()
    jane = login('jane', 'janepass')
    jane.post('/cart/add/7', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Lipa na M-Pesa', 'promo_code': 'GIFT1000'})
    assert prompts == []
    assert db().execute('SELECT total_amount, status, payment_method FROM orders').fetchone() == (0, 'Processing', 'Cash on Delivery')
