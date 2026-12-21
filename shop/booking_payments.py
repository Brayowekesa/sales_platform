"""Money for service bookings: M-Pesa prompts (deposit or call-out fee, and what's left after the job),
the shop wallet, cash the technician took, and refunds.

Prompts use the shop's own M-Pesa setup (shop/payments.py) with a callback that names the booking; each
prompt and its result is a row in `booking_payments`, kept like the orders' payments record:
- paid       money came in for a booking that was waiting for it
- late       money came in after the booking was cancelled or expired: it is owed back (refund_due)
- failed     the customer cancelled the prompt, the PIN was wrong, or it timed out
- cancelled  no answer in time
- duplicate  a receipt already recorded on another prompt
Money that moves without a prompt is a row too (no checkout_request_id), so service income can be counted
from this table alone: purpose 'cash' or 'wallet' with status paid, and purpose 'refund' with status refunded
(to the wallet or sent back by M-Pesa).
"""
import hmac

from flask import current_app, jsonify, request

from shop import payments, services as SV
from shop.db import get_db_connection
from shop.payment_records import phone_hash
from shop.security import log_activity, utc_minutes_ago
from shop.wallet import WalletError, _add as wallet_add, _lock as wallet_lock, balance as wallet_balance

lipa_na_mpesa_stk_push = payments.lipa_na_mpesa_stk_push      # replaced in tests
REQUESTED, PAID, FAILED, LATE, CANCELLED, DUPLICATE = 'requested', 'paid', 'failed', 'late', 'cancelled', 'duplicate'
REFUNDED = 'refunded'
MONEY_IN = (PAID, LATE)
ASK_AFTER_MINUTES = 2
ASK_EVERY_MINUTES = 2
GIVE_UP_AFTER_MINUTES = 30
RESEND_AFTER_SECONDS = 45


def money(x):
    return round(float(x or 0), 2)


def record(conn, booking_id, purpose, amount, status=PAID, note=None):
    """A money movement that isn't an M-Pesa prompt: cash, wallet, or a refund."""
    conn.execute('''INSERT INTO booking_payments (booking_id, purpose, amount_requested, amount_paid, status, result_desc)
                    VALUES (?, ?, ?, ?, ?, ?)''', (booking_id, purpose, money(amount), money(amount), status, note))


# ---------------------------------------------------------------- M-Pesa prompts
def amount_for(b, purpose):
    return SV.upfront_left(b) if purpose == 'upfront' else SV.balance(b)


def seconds_since_last_prompt(conn, booking_id):
    from datetime import datetime, timezone
    last = conn.execute('''SELECT MAX(created_at) FROM booking_payments
                           WHERE booking_id = ? AND checkout_request_id IS NOT NULL''', (booking_id,)).fetchone()[0]
    if not last:
        return None
    if isinstance(last, str):
        last = datetime.strptime(last[:19], '%Y-%m-%d %H:%M:%S')
    return (datetime.now(timezone.utc).replace(tzinfo=None) - last.replace(tzinfo=None)).total_seconds()


def start_prompt(booking_id, phone, purpose):
    """Send an M-Pesa prompt for the deposit/call-out ('upfront') or what's left ('balance').
    No database transaction is open while Safaricom answers. Returns (True, None) or (False, reason)."""
    if not payments.mpesa_enabled():
        return False, 'Online M-Pesa is switched off for the shop.'
    with get_db_connection() as conn:
        b = SV.load(conn, booking_id)
    amount = amount_for(b, purpose) if b else 0
    if amount <= 0:
        return False, 'There is nothing to pay on this booking right now.'
    response = lipa_na_mpesa_stk_push(amount, phone, None, booking_id=booking_id)
    if response.get('ResponseCode') != '0':
        return False, response.get('ResponseDescription') or 'M-Pesa could not start the payment.'
    checkout_request_id = response.get('CheckoutRequestID')
    with get_db_connection() as conn:
        conn.execute('''INSERT INTO booking_payments (booking_id, purpose, checkout_request_id, phone_hash, amount_requested, status)
                        VALUES (?, ?, ?, ?, ?, ?)''', (booking_id, purpose, checkout_request_id, phone_hash(phone), amount, REQUESTED))
        conn.execute('UPDATE service_bookings SET transaction_id = ? WHERE id = ?', (checkout_request_id, booking_id))
        SV.add_event(conn, booking_id, 'prompt', f'M-Pesa prompt for KSh {amount:,.0f} sent to {SV.mask_phone(phone)}', staff_only=True)
    return True, None


def _update(conn, pay_id, status, code, desc, amount=None, receipt=None):
    conn.execute('''UPDATE booking_payments SET status = ?, result_code = ?, result_desc = ?, amount_paid = ?, mpesa_receipt = ?,
                    updated_at = CURRENT_TIMESTAMP WHERE id = ?''', (status, code, (desc or '')[:200] or None, amount, receipt, pay_id))


def settle(conn, booking_id, checkout_request_id, result_code, result_desc, amount=None, receipt=None):
    """Apply one M-Pesa result. Returns 'paid', 'booked' (the deposit/call-out turned a held slot into a
    booking), 'failed', 'late', 'repeat', 'ignored' or 'unknown'. The caller commits, then calls after_result()."""
    pay = conn.execute('SELECT * FROM booking_payments WHERE checkout_request_id = ?', (checkout_request_id,)).fetchone()
    b = SV.load(conn, booking_id)
    if not pay or not b or pay['booking_id'] != booking_id:
        return 'unknown'
    if result_code != 0:
        if pay['status'] != REQUESTED:
            return 'repeat'
        _update(conn, pay['id'], FAILED, result_code, result_desc)
        return 'failed' if b['transaction_id'] == checkout_request_id else 'ignored'
    receipt = (receipt or '').strip().upper()[:30] or None
    if pay['status'] in MONEY_IN:
        if receipt and not pay['mpesa_receipt']:
            conn.execute('UPDATE booking_payments SET mpesa_receipt = ? WHERE id = ?', (receipt, pay['id']))
        return 'repeat'
    if receipt and (conn.execute('SELECT 1 FROM booking_payments WHERE mpesa_receipt = ?', (receipt,)).fetchone()
                    or conn.execute('SELECT 1 FROM payments WHERE mpesa_receipt = ?', (receipt,)).fetchone()):
        _update(conn, pay['id'], DUPLICATE, result_code, f'Receipt {receipt} is already recorded', money(amount))
        return 'repeat'
    amount = money(amount if amount is not None else pay['amount_requested'])
    conn.execute('UPDATE service_bookings SET amount_paid = amount_paid + ? WHERE id = ?', (amount, booking_id))
    if b['status'] in (SV.CANCELLED, SV.EXPIRED):
        _update(conn, pay['id'], LATE, result_code, result_desc, amount, receipt)
        conn.execute('UPDATE service_bookings SET refund_due = refund_due + ? WHERE id = ?', (amount, booking_id))
        SV.add_event(conn, booking_id, 'paid', f"KSh {amount:,.0f} received by M-Pesa ({receipt or 'no receipt'}) after the booking "
                                               f"was {SV.STATUS_LABELS[b['status']].lower()}. We'll send it back to you.")
        SV.refresh_payment(conn, booking_id)
        return 'late'
    _update(conn, pay['id'], PAID, result_code, result_desc, amount, receipt)
    word = SV.upfront_word(b).capitalize() if pay['purpose'] == 'upfront' else 'Payment'
    if pay['purpose'] == 'upfront' and b['pay_all']:
        word = 'Full price'
    SV.add_event(conn, booking_id, 'paid', f"{word} KSh {amount:,.0f} paid by M-Pesa" + (f' ({receipt})' if receipt else ''))
    outcome = 'paid'
    if b['status'] == SV.HELD and conn.execute('UPDATE service_bookings SET status = ?, hold_until = NULL WHERE id = ? AND status = ?',
                                               (SV.REQUESTED, booking_id, SV.HELD)).rowcount:
        outcome = 'booked'
    SV.refresh_payment(conn, booking_id)
    return outcome


def after_result(booking_id, outcome):
    """Messages once a result is saved."""
    with get_db_connection() as conn:
        b = SV.load(conn, booking_id)
    if outcome == 'booked':
        from shop.booking_actions import booked_messages
        booked_messages(b)
    elif outcome == 'paid':
        SV.tell_customer(b, f"Payment received for booking {b['no']}, thank you. Left to pay: KSh {SV.balance(b):,.0f}.")
    elif outcome == 'late':
        SV.tell_staff(b, 'M-Pesa money came in for a cancelled booking (refund owed)')


def handle_callback(booking_ref):
    """The M-Pesa callback for a booking's prompt (orders.mpesa_callback passes it here)."""
    if not hmac.compare_digest(request.args.get('sig', ''), payments.booking_callback_signature(booking_ref)):
        current_app.logger.warning(f'M-Pesa booking callback rejected: bad signature for {booking_ref!r}')
        log_activity('M-Pesa callback rejected (bad signature)', details=f'Booking ref: {booking_ref}')
        return jsonify({'ResultCode': 1, 'ResultDesc': 'Rejected'}), 403
    try:
        cb = (request.get_json(silent=True) or {})['Body']['stkCallback']
        result_code = int(cb['ResultCode'])
        meta = {i.get('Name'): i.get('Value') for i in (cb.get('CallbackMetadata') or {}).get('Item', [])}
        booking_id = int(booking_ref)
        with get_db_connection() as conn:
            outcome = settle(conn, booking_id, cb['CheckoutRequestID'], result_code, cb.get('ResultDesc'),
                             meta.get('Amount'), meta.get('MpesaReceiptNumber'))
            if outcome == 'unknown':
                return jsonify({'ResultCode': 1, 'ResultDesc': 'Booking not found'}), 404
        after_result(booking_id, outcome)
        log_activity(f'M-Pesa booking payment {outcome}', details=f'Booking {SV.booking_no(booking_id)}, receipt {meta.get("MpesaReceiptNumber")}')
        return jsonify({'ResultCode': 0, 'ResultDesc': 'Accepted'}), 200
    except Exception as e:
        current_app.logger.exception(f'M-Pesa booking callback error for {booking_ref}: {e}')
        return jsonify({'ResultCode': 1, 'ResultDesc': 'Internal Server Error'}), 200


@SV.with_links
def follow_up(limit=50):
    """Background job: ask Safaricom about unanswered prompts; close them after GIVE_UP_AFTER_MINUTES;
    held slots whose time ran out (and have no fresh prompt) become expired."""
    done = {'settled': 0, 'expired': 0}
    with get_db_connection() as conn:
        rows = conn.execute('''SELECT * FROM booking_payments WHERE status = ? AND created_at < ?
                               AND (checked_at IS NULL OR checked_at < ?) ORDER BY id LIMIT ?''',
                            (REQUESTED, utc_minutes_ago(ASK_AFTER_MINUTES), utc_minutes_ago(ASK_EVERY_MINUTES), limit)).fetchall()
    for r in rows:
        answer = payments.lipa_na_mpesa_query(r['checkout_request_id']) if payments.mpesa_enabled() else None
        outcome = None
        with get_db_connection() as conn:
            conn.execute('UPDATE booking_payments SET checked_at = CURRENT_TIMESTAMP WHERE id = ?', (r['id'],))
            if answer is not None:
                outcome = settle(conn, r['booking_id'], r['checkout_request_id'], answer['result_code'], answer['result_desc'],
                                 r['amount_requested'] if answer['result_code'] == 0 else None)
                done['settled'] += 1
            elif str(r['created_at'])[:19] < utc_minutes_ago(GIVE_UP_AFTER_MINUTES):
                conn.execute("UPDATE booking_payments SET status = ?, result_desc = 'No answer from M-Pesa' WHERE id = ? AND status = ?",
                             (CANCELLED, r['id'], REQUESTED))
        if outcome in ('paid', 'booked', 'late'):
            after_result(r['booking_id'], outcome)
    done['expired'] = expire_holds()
    return done


def expire_holds():
    """Held slots past their time, with no prompt still waiting from the last 2 minutes, are let go."""
    n = 0
    with get_db_connection() as conn:
        rows = conn.execute('''SELECT id FROM service_bookings b WHERE status = ? AND hold_until < ?
                               AND NOT EXISTS (SELECT 1 FROM booking_payments p WHERE p.booking_id = b.id AND p.status = ?
                                               AND p.created_at > ?)''',
                            (SV.HELD, utc_minutes_ago(0), REQUESTED, utc_minutes_ago(ASK_AFTER_MINUTES))).fetchall()
        for r in rows:
            if conn.execute('UPDATE service_bookings SET status = ? WHERE id = ? AND status = ?', (SV.EXPIRED, r['id'], SV.HELD)).rowcount:
                SV.add_event(conn, r['id'], 'expired', 'The deposit was not paid in time, so the slot was let go.')
                n += 1
    return n


# ---------------------------------------------------------------- wallet
def wallet_available(conn, user_id):
    return wallet_balance(conn, user_id)


def pay_from_wallet(conn, b, amount, note=None):
    """Take `amount` from the customer's wallet for this booking (inside the caller's transaction)."""
    amount = money(amount)
    if amount <= 0:
        return 0
    if b.get('is_guest'):
        raise WalletError('Guests have no wallet.')
    wallet_lock(conn, b['user_id'])
    if wallet_balance(conn, b['user_id']) + 0.001 < amount:
        raise WalletError('Your wallet balance just changed. Please check it and try again.')
    wallet_add(conn, b['user_id'], -amount, 'service', note or f"{b['service_name']}, booking {SV.booking_no(b)}")
    conn.execute('UPDATE service_bookings SET amount_paid = amount_paid + ?, wallet_used = wallet_used + ? WHERE id = ?',
                 (amount, amount, b['id']))
    record(conn, b['id'], 'wallet', amount)
    return amount


def refund(conn, b, amount, staff_id=None, why='cancelled'):
    """Money back for a cancelled booking: into the wallet for an account, owed back by M-Pesa for a guest.
    Returns ('wallet' | 'owed', amount)."""
    amount = money(amount)
    if amount <= 0:
        return None, 0
    if b.get('is_guest'):
        conn.execute('UPDATE service_bookings SET refund_due = refund_due + ? WHERE id = ?', (amount, b['id']))
        return 'owed', amount
    wallet_add(conn, b['user_id'], amount, 'service_refund', f"Booking {SV.booking_no(b)} {why}: money back in your wallet",
               staff_id=staff_id)
    conn.execute('UPDATE service_bookings SET refunded_amount = refunded_amount + ? WHERE id = ?', (amount, b['id']))
    record(conn, b['id'], 'refund', amount, REFUNDED, 'Back to the shop wallet')
    return 'wallet', amount


def record_mpesa_refund(conn, b, amount, reference, staff_name):
    """The owner sent money owed on a booking back by M-Pesa (a guest's cancelled deposit, or a late payment)."""
    from shop.wallet import REFERENCE_RE, clean_reference, typed_money
    try:
        amount = typed_money(amount)
    except ValueError:
        amount = 0
    if amount <= 0 or amount > money(b['refund_due']) + 0.01:
        raise SV.BookingError(f"Enter an amount up to the KSh {money(b['refund_due']):,.0f} owed.")
    reference = clean_reference(reference)
    if not REFERENCE_RE.match(reference):
        raise SV.BookingError('Enter the M-Pesa code of the money you sent back.')
    if conn.execute('SELECT 1 FROM booking_payments WHERE booking_id = ? AND result_desc = ?',
                    (b['id'], f'Sent back by M-Pesa ({reference})')).fetchone():
        raise SV.BookingError(f'{reference} is already recorded as a refund on this booking.')
    conn.execute('UPDATE service_bookings SET refund_due = ?, refunded_amount = refunded_amount + ? WHERE id = ?',
                 (money(b['refund_due'] - amount), amount, b['id']))
    record(conn, b['id'], 'refund', amount, REFUNDED, f'Sent back by M-Pesa ({reference})')
    SV.add_event(conn, b['id'], 'refund', f'KSh {amount:,.0f} sent back by M-Pesa ({reference})', who=staff_name)
    SV.refresh_payment(conn, b['id'])
