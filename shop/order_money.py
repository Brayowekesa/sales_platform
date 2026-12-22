"""Whether the shop has an order's money, and what it owes back (orders.payment_status).

- amount_paid: money that came in by M-Pesa or cash for this order (wallet money is in wallet_used).
- refund_due: money staff still have to send back; cleared by record_refund() with a reference.
"""
from shop import statuses as S
from shop.payments import CheckoutError
from shop.wallet import REFERENCE_RE, clean_reference, money, typed_money


class RefundError(Exception):
    """A refund problem with a message that is safe to show staff."""


GUEST_NO_WALLET = 'This customer ordered without an account, so they have no wallet. Send the money by M-Pesa.'
REFUND_METHODS = {'mpesa': 'M-Pesa', 'cash': 'cash', 'wallet': 'wallet'}


def _order(conn, order_id):
    return conn.execute('''SELECT id, user_id, status, payment_method, total_amount, wallet_used, payment_status,
                                  amount_paid, refund_due, refunded_amount FROM orders WHERE id = ?''', (order_id,)).fetchone()


def to_collect(order):
    """What the rider or the shop counter still has to take for this order. Goes by whether the money came in, not by the
    payment method: a cash order can be paid early, and an M-Pesa order can go out before it is paid."""
    if (order['payment_status'] or S.UNPAID) != S.UNPAID:
        return 0
    return max(money((order['total_amount'] or 0) - (order['amount_paid'] or 0)), 0)


def mark_paid(conn, order_id, amount=None):
    """The money for an unpaid order came in (M-Pesa confirmed, wallet, or cash at the door).
    `amount` defaults to the order's total. Does nothing if the order is already marked paid."""
    if amount is None:
        conn.execute(f"""UPDATE orders SET payment_status = '{S.PAY_PAID}', amount_paid = total_amount, paid_at = CURRENT_TIMESTAMP
                         WHERE id = ? AND COALESCE(payment_status, '{S.UNPAID}') = '{S.UNPAID}'""", (order_id,))
    else:
        conn.execute(f"""UPDATE orders SET payment_status = '{S.PAY_PAID}', amount_paid = ?, paid_at = CURRENT_TIMESTAMP
                         WHERE id = ? AND COALESCE(payment_status, '{S.UNPAID}') = '{S.UNPAID}'""", (money(amount), order_id))


def on_released(conn, order_id):
    """The order was cancelled (its stock and wallet money already went back): money that came in by
    M-Pesa or cash is now owed back to the customer."""
    # The deal saving no longer applies on its own: the whole payment is owed back now
    conn.execute('UPDATE orders SET deal_refund_due = 0 WHERE id = ? AND deal_refund_due > 0', (order_id,))
    o = _order(conn, order_id)
    if not o or o['payment_status'] == S.PAY_REFUNDED:
        return
    owed = money((o['amount_paid'] or 0) - (o['refunded_amount'] or 0))
    if owed > 0:
        conn.execute('UPDATE orders SET payment_status = ?, refund_due = ? WHERE id = ?',
                     (S.PARTLY_REFUNDED if (o['refunded_amount'] or 0) > 0 else S.REFUND_DUE, owed, order_id))
    elif o['payment_status'] == S.PAY_PAID:       # paid only from the wallet: that money is already back
        conn.execute(f"UPDATE orders SET payment_status = '{S.PAY_REFUNDED}', refund_due = 0 WHERE id = ?", (order_id,))


def on_reserved(conn, order_id):
    """A cancelled order is reopened. If no refund was sent yet the order is simply paid again;
    once money went back the order can't be reopened (the customer should order again)."""
    o = _order(conn, order_id)
    if not o:
        return
    if (o['refunded_amount'] or 0) > 0 and (o['amount_paid'] or 0) > 0:
        raise CheckoutError(f"KSh {o['refunded_amount']:,.0f} of this order's payment was already refunded, "
                            f"so it can't be reopened. Ask the customer to order again.")
    if o['payment_status'] in (S.REFUND_DUE, S.PAY_REFUNDED):
        conn.execute(f"UPDATE orders SET payment_status = '{S.PAY_PAID}', refund_due = 0 WHERE id = ?", (order_id,))


def on_refunded(conn, order_id):
    """A delivered order is refunded as a whole: everything the customer paid (M-Pesa, cash and wallet),
    less what returns already refunded, is owed back."""
    o = _order(conn, order_id)
    if not o or o['payment_status'] not in (S.PAY_PAID, S.PARTLY_REFUNDED):
        return
    returned = conn.execute("""SELECT COALESCE(SUM(refund_amount), 0) FROM return_requests
                               WHERE order_id = ? AND status = 'refunded'""", (order_id,)).fetchone()[0]
    owed = money((o['amount_paid'] or 0) + (o['wallet_used'] or 0) - (o['refunded_amount'] or 0) - (returned or 0))
    if owed > 0:
        conn.execute(f"UPDATE orders SET payment_status = '{S.REFUND_DUE}', refund_due = ? WHERE id = ?", (owed, order_id))
    else:
        conn.execute(f"UPDATE orders SET payment_status = '{S.PAY_REFUNDED}', refund_due = 0 WHERE id = ?", (order_id,))


def record_refund(conn, order_id, amount, method, reference, staff_id, seen_due=None):
    """Staff sent (part of) the refund due. Returns what is still due."""
    from shop import wallet
    from shop.payments import record_order_status
    o = _order(conn, order_id)
    if not o:
        raise RefundError('Order not found.')
    due = money(o['refund_due'])
    if o['payment_status'] not in (S.REFUND_DUE, S.PARTLY_REFUNDED) or due <= 0:
        raise RefundError('No refund is due on this order.')
    try:
        changed = seen_due not in (None, '') and abs(typed_money(seen_due) - due) > 0.004
    except ValueError:
        changed = False
    if changed:                      # a double press, or a second member of staff
        raise RefundError(f'A refund was just recorded on this order: KSh {due:,.0f} is still due. Check it before you send more.')
    try:
        amount = typed_money(amount)
    except ValueError:
        raise RefundError('Enter the amount in shillings.')
    if amount <= 0:
        raise RefundError('Enter an amount above 0.')
    if amount > due + 0.001:
        raise RefundError(f'Only KSh {due:,.0f} is due on this order.')
    if method not in REFUND_METHODS:
        raise RefundError('Choose how the money was sent back.')
    reference = clean_reference(reference)
    if method == 'wallet':
        if conn.execute('SELECT is_guest FROM users WHERE id = ?', (o['user_id'],)).fetchone()[0]:
            raise RefundError(GUEST_NO_WALLET)
        reference = None
        wallet._add(conn, o['user_id'], amount, 'refund', f'Refund for order #{order_id}', order_id=order_id, staff_id=staff_id)
    elif not REFERENCE_RE.match(reference):
        raise RefundError('Enter the M-Pesa code of the money you sent back (or CASH-... for cash).')
    elif conn.execute('SELECT 1 FROM refunds WHERE order_id = ? AND reference = ?', (order_id, reference)).fetchone():
        raise RefundError(f'{reference} is already recorded as a refund on this order.')
    left = money(due - amount)
    closed = o['status'] in (S.CANCELLED, S.PAYMENT_FAILED, S.REFUNDED)
    # An open order that was paid twice keeps its first payment: once the extra is back it is simply paid
    final = S.PARTLY_REFUNDED if left > 0 else (S.PAY_REFUNDED if closed else S.PAY_PAID)
    # Only one refund wins if two staff press at the same moment (refund_due must still be what we read)
    cur = conn.execute('''UPDATE orders SET refund_due = ?, refunded_amount = COALESCE(refunded_amount, 0) + ?,
                                 payment_status = ?, refund_reference = TRIM(COALESCE(refund_reference, '') || ' ' || ?)
                          WHERE id = ? AND refund_due = ?''',
                       (left, amount, final,
                        reference or 'WALLET', order_id, o['refund_due']))
    if cur.rowcount == 0:
        raise RefundError('This refund was just changed by someone else - check the order and try again.')
    # A Pamoja saving shown to the customer as "we'll send it back" shrinks with what was sent
    conn.execute('UPDATE orders SET deal_refund_due = CASE WHEN deal_refund_due > ? THEN ? ELSE deal_refund_due END WHERE id = ?',
                 (left, left, order_id))
    conn.execute('INSERT INTO refunds (order_id, amount, method, reference, staff_id) VALUES (?, ?, ?, ?, ?)',
                 (order_id, amount, method, reference, staff_id))
    where = 'to your wallet' if method == 'wallet' else f'by {REFUND_METHODS[method]}' + (f' ({reference})' if reference else '')
    record_order_status(conn, order_id, 'Refund sent', f'KSh {amount:,.0f} sent back {where}')
    return left
