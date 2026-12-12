"""The payments record: one row per M-Pesa prompt, and what Safaricom said about it.

Every result is written down, whatever state the order is in, so money and orders can't quietly drift apart:
- paid       the order was waiting and the full amount came in
- mismatch   less than the order total came in: staff are alerted, the order waits for them
- late       money came in for an order that was no longer waiting (cancelled, failed, or already paid):
             it is recorded as a refund owed and staff are alerted
- failed     the customer cancelled, the PIN was wrong, or the prompt timed out
- cancelled  a prompt that was never answered before the order was closed (older orders)
- duplicate  a receipt that was already recorded on another prompt (ignored)
"""
import hashlib
import hmac

from flask import current_app

from shop import statuses as S
from shop.wallet import money

REQUESTED, PAID, FAILED, MISMATCH, LATE, CANCELLED, DUPLICATE = (
    'requested', 'paid', 'failed', 'mismatch', 'late', 'cancelled', 'duplicate')
ALL = (REQUESTED, PAID, FAILED, MISMATCH, LATE, CANCELLED, DUPLICATE)
LABELS = {REQUESTED: 'Waiting', PAID: 'Paid', FAILED: 'Failed', MISMATCH: 'Wrong amount', LATE: 'Late (refund owed)',
          CANCELLED: 'Not answered', DUPLICATE: 'Duplicate'}
MONEY_IN = (PAID, MISMATCH, LATE)          # these rows carry a receipt: money reached the shop


def phone_hash(phone):
    from shop.notifications import to_international
    number = to_international(phone or '') or ''
    return hmac.new(current_app.config['SECRET_KEY'].encode(), f'phone:{number}'.encode(), hashlib.sha256).hexdigest()[:32]


def record_request(conn, order_id, checkout_request_id, phone, amount):
    conn.execute('''INSERT INTO payments (order_id, method, checkout_request_id, phone_hash, amount_requested, status)
                    VALUES (?, 'mpesa', ?, ?, ?, ?)''', (order_id, checkout_request_id, phone_hash(phone), money(amount), REQUESTED))


def _update(conn, payment_id, status, result_code, result_desc, amount_paid=None, receipt=None):
    conn.execute('''UPDATE payments SET status = ?, result_code = ?, result_desc = ?, amount_paid = ?, mpesa_receipt = ?,
                           updated_at = CURRENT_TIMESTAMP WHERE id = ?''',
                 (status, result_code, (result_desc or '')[:200] or None, amount_paid, receipt, payment_id))


def settle(conn, order_id, checkout_request_id, result_code, result_desc, amount=None, receipt=None):
    """Apply one M-Pesa result (from the callback, or from asking Safaricom). Returns an outcome:
    'paid', 'failed', 'mismatch', 'late', 'repeat' (already handled), 'ignored' or 'unknown'.
    The caller commits, then sends the messages for the outcome."""
    from shop.order_money import mark_paid
    from shop.payments import record_order_status, release_order_stock
    order = conn.execute('SELECT * FROM orders WHERE id = ?', (order_id,)).fetchone()
    if not order:
        return 'unknown'
    pay = conn.execute('SELECT * FROM payments WHERE checkout_request_id = ?', (checkout_request_id,)).fetchone()
    if not pay and order['transaction_id'] == checkout_request_id:          # prompt sent before the payments record existed
        record_request(conn, order_id, checkout_request_id, None, order['total_amount'])
        pay = conn.execute('SELECT * FROM payments WHERE checkout_request_id = ?', (checkout_request_id,)).fetchone()
    if not pay or pay['order_id'] != order['id']:
        return 'unknown'
    # A failure only counts for the latest prompt (the customer may have asked for a new one);
    # money from any prompt of a waiting order pays it
    latest = order['status'] == S.PENDING_PAYMENT and order['transaction_id'] == checkout_request_id
    waiting = order['status'] == S.PENDING_PAYMENT

    if result_code != 0:
        if pay['status'] != REQUESTED:
            return 'repeat'                       # Safaricom sends results again; the first one counts
        _update(conn, pay['id'], FAILED, result_code, result_desc)
        if not latest:
            return 'ignored'                      # an older prompt, or the order already moved on
        if conn.execute('UPDATE orders SET status = ? WHERE id = ? AND status = ?',
                        (S.PAYMENT_FAILED, order_id, S.PENDING_PAYMENT)).rowcount == 0:
            return 'ignored'
        release_order_stock(conn, order_id)       # the items go back on sale
        record_order_status(conn, order_id, S.PAYMENT_FAILED, result_desc or 'M-Pesa payment failed')
        return 'failed'

    # Money came in
    if pay['status'] in MONEY_IN:
        receipt = (receipt or '').strip().upper()[:30] or None
        if receipt and not pay['mpesa_receipt']:  # settled by asking Safaricom (no receipt): the callback brings it
            conn.execute('UPDATE payments SET mpesa_receipt = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?', (receipt, pay['id']))
        return 'repeat'
    amount = money(amount)
    receipt = (receipt or '').strip().upper()[:30] or None
    if receipt and conn.execute('SELECT 1 FROM payments WHERE mpesa_receipt = ?', (receipt,)).fetchone():
        _update(conn, pay['id'], DUPLICATE, result_code, f'Receipt {receipt} is already recorded', amount)
        return 'repeat'
    if waiting and amount + 0.5 >= round(order['total_amount'] or 0):
        if conn.execute('UPDATE orders SET status = ? WHERE id = ? AND status = ?',
                        (S.PAID, order_id, S.PENDING_PAYMENT)).rowcount:
            _update(conn, pay['id'], PAID, result_code, result_desc, amount, receipt)
            mark_paid(conn, order_id, amount)
            if amount > (order['total_amount'] or 0) + 0.5:   # paid more than asked (e.g. the price fell meanwhile)
                extra = money(amount - order['total_amount'])
                conn.execute(f"UPDATE orders SET refund_due = COALESCE(refund_due, 0) + ?, payment_status = '{S.REFUND_DUE}' WHERE id = ?",
                             (extra, order_id))
            record_order_status(conn, order_id, S.PAID, f'M-Pesa receipt {receipt}' if receipt else 'Paid by M-Pesa')
            return 'paid'
        order = conn.execute('SELECT * FROM orders WHERE id = ?', (order_id,)).fetchone()   # changed meanwhile: late
    if waiting and order['status'] == S.PENDING_PAYMENT:
        # Less than the order total: keep the money on the order and let staff sort it out
        _update(conn, pay['id'], MISMATCH, result_code, result_desc, amount, receipt)
        conn.execute('UPDATE orders SET amount_paid = COALESCE(amount_paid, 0) + ?, paid_at = COALESCE(paid_at, CURRENT_TIMESTAMP) WHERE id = ?',
                     (amount, order_id))
        record_order_status(conn, order_id, 'Payment received',
                            f"KSh {amount:,.0f} received by M-Pesa ({receipt or 'no receipt'}), less than the order total. "
                            f"Our team will contact you.")
        return 'mismatch'
    # The order wasn't waiting for this money: record it as owed back
    _update(conn, pay['id'], LATE, result_code, result_desc, amount, receipt)
    conn.execute(f'''UPDATE orders SET amount_paid = COALESCE(amount_paid, 0) + ?, refund_due = COALESCE(refund_due, 0) + ?,
                            payment_status = '{S.REFUND_DUE}', paid_at = COALESCE(paid_at, CURRENT_TIMESTAMP) WHERE id = ?''',
                 (amount, amount, order_id))
    record_order_status(conn, order_id, 'Payment received',
                        f"KSh {amount:,.0f} received by M-Pesa ({receipt or 'no receipt'}) after the order was "
                        f"{order['status'].lower()}. We'll send it back to you.")
    return 'late'


def for_order(conn, order_id):
    return conn.execute('SELECT * FROM payments WHERE order_id = ? ORDER BY id', (order_id,)).fetchall()
