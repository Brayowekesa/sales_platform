"""Wallet: the customer's own money, kept by the shop until they choose to spend it.

1 coin = KSh 1. Money comes in when:
- the customer sends money to the shop's M-Pesa and staff record it with the M-Pesa code ('topup'),
  (automatic M-Pesa top-ups come once the till is live),
- a cancelled or failed order gives back what it took from the wallet ('refund'),
- staff refund a return into the wallet instead of M-Pesa ('return'),
- a Pamoja deal ends cheaper than an order that was already paid from the wallet ('deal').

Money goes out when the customer ticks "Pay from my wallet" at checkout ('used'), or asks for it
back and staff send it to their M-Pesa ('payout'). Staff can correct mistakes with a note ('fix').

Rules kept on purpose (customer money, not shop credit):
- it never expires, and the customer can always ask for the unspent money back,
- there is a top-up limit (Shop settings > Wallet), so the shop doesn't hold large sums,
- every move is a row in `wallet_entries` (+ in, - out); the balance is their sum, nothing is ever edited.
"""
import math
import re

from shop.helpers import get_shop_settings

KIND_LABELS = {
    'topup': 'Top-up', 'used': 'Paid for an order', 'refund': 'Order cancelled', 'return': 'Return refund',
    'deal': 'Pamoja deal saving', 'payout': 'Paid back to you', 'fix': 'Correction',
    'service': 'Paid for a service', 'service_refund': 'Booking cancelled',
}
DEFAULT_MAX_BALANCE = 50000
REFERENCE_RE = re.compile(r'^[A-Z0-9][A-Z0-9-]{3,29}$')   # M-Pesa codes are 10 letters/digits; CASH-0412 etc. also fine


class WalletError(Exception):
    """A wallet problem with a message that is safe to show (customer or staff)."""


def money(amount):
    return round(float(amount or 0), 2)


def typed_money(value):
    """An amount typed in a form. ValueError if it isn't a real number ('nan' and 'inf' are floats too, and pass
    every "is it too much?" check)."""
    try:
        amount = money(value)
    except TypeError:
        raise ValueError('not a number')
    if not math.isfinite(amount):
        raise ValueError('not a number')
    return amount


def max_balance(settings=None):
    """Most a customer's wallet may hold after a top-up. 0 turns top-ups off (spending still works)."""
    try:
        return max(0, float((settings or get_shop_settings()).get('wallet_max_balance') or DEFAULT_MAX_BALANCE))
    except (TypeError, ValueError):
        return DEFAULT_MAX_BALANCE


def balance(conn, user_id):
    return money(conn.execute('SELECT COALESCE(SUM(amount), 0) FROM wallet_entries WHERE user_id = ?',
                              (user_id,)).fetchone()[0])


def _lock(conn, user_id):
    """Hold the customer's row until the transaction ends, so two payments at once can't both spend
    the same shillings (a row lock on PostgreSQL, the write lock on SQLite)."""
    conn.execute('UPDATE users SET id = id WHERE id = ?', (user_id,))


def _add(conn, user_id, amount, kind, note, order_id=None, reference=None, staff_id=None):
    conn.execute('''INSERT INTO wallet_entries (user_id, amount, kind, order_id, reference, staff_id, note)
                    VALUES (?, ?, ?, ?, ?, ?, ?)''', (user_id, money(amount), kind, order_id, reference, staff_id, note))


def clean_reference(reference):
    return re.sub(r'\s+', '', (reference or '')).upper()[:30]


def _by(reference):
    return reference if reference.startswith('CASH') else f'M-Pesa {reference}'


def _positive(amount):
    try:
        amount = typed_money(amount)
    except ValueError:
        raise WalletError('Enter the amount in shillings.')
    if amount <= 0:
        raise WalletError('Enter an amount above 0.')
    return amount


def _same_page(seen, now):
    """`seen` is the balance the form was opened with: a double press, or a second member of staff, must not move
    the money twice."""
    try:
        old = seen not in (None, '') and abs(typed_money(seen) - now) > 0.004
    except ValueError:
        old = False
    if old:
        raise WalletError(f'This wallet changed since you opened the page: it has KSh {now:,.2f} now. '
                          'Check the history below before you do it again.')


def _already_paid_for(conn, reference):
    """What an M-Pesa code was already counted for (an order or a booking), or None."""
    row = conn.execute('SELECT order_id FROM payments WHERE mpesa_receipt = ?', (reference,)).fetchone()
    if row:
        return f"order #{row['order_id']}"
    row = conn.execute('SELECT booking_id FROM booking_payments WHERE mpesa_receipt = ?', (reference,)).fetchone()
    return f"service booking #{row['booking_id']}" if row else None


# ---------------------------------------------------------------- staff
def top_up(conn, user_id, amount, reference, staff_id, note=None, settings=None):
    """Staff record money the customer sent to the shop. Returns the new balance."""
    amount = _positive(amount)
    reference = clean_reference(reference)
    if not REFERENCE_RE.match(reference):
        raise WalletError('Enter the M-Pesa code from the payment message (e.g. SLK4H7X2PQ), or CASH-... for cash.')
    _lock(conn, user_id)
    if conn.execute("SELECT 1 FROM wallet_entries WHERE kind = 'topup' AND reference = ?", (reference,)).fetchone():
        raise WalletError(f'{reference} has already been added to a wallet. Each payment can only be added once.')
    paid_for = _already_paid_for(conn, reference)
    if paid_for:
        raise WalletError(f'{reference} already paid for {paid_for}, so it can\'t be added to a wallet too.')
    limit = max_balance(settings)
    if not limit:
        raise WalletError('Wallet top-ups are switched off in Shop settings.')
    now = balance(conn, user_id)
    if now + amount > limit:
        raise WalletError(f'This would take the wallet to KSh {now + amount:,.0f}, over the limit of KSh {limit:,.0f}. '
                          f'Send the extra back, or raise the limit in Shop settings.')
    _add(conn, user_id, amount, 'topup', note or f'Top-up, {_by(reference)}', reference=reference, staff_id=staff_id)
    return now + amount


def pay_back(conn, user_id, amount, reference, staff_id, note=None, seen=None):
    """The customer asked for their money back and staff sent it (M-Pesa code or CASH-...)."""
    amount = _positive(amount)
    reference = clean_reference(reference)
    if not REFERENCE_RE.match(reference):
        raise WalletError('Enter the M-Pesa code of the money you sent back (or CASH-... for cash).')
    _lock(conn, user_id)
    now = balance(conn, user_id)
    _same_page(seen, now)
    if conn.execute("SELECT 1 FROM wallet_entries WHERE kind = 'payout' AND user_id = ? AND reference = ?",
                    (user_id, reference)).fetchone():
        raise WalletError(f'{reference} is already recorded as money sent back to this customer.')
    if amount > now:
        raise WalletError(f'The wallet only has KSh {now:,.2f}.')
    _add(conn, user_id, -amount, 'payout', note or f'Sent back to you, {_by(reference)}', reference=reference, staff_id=staff_id)
    return now - amount


def correct(conn, user_id, amount, staff_id, note, seen=None):
    """Fix a mistake (+ or -). Needs a note; can't take the wallet below 0."""
    try:
        amount = typed_money(amount)
    except ValueError:
        raise WalletError('Enter the amount in shillings (use - to take money off).')
    if not amount:
        raise WalletError('Enter an amount other than 0.')
    if not (note or '').strip():
        raise WalletError('Write what the correction is for - the customer sees it in their history.')
    _lock(conn, user_id)
    now = balance(conn, user_id)
    _same_page(seen, now)
    if now + amount < 0:
        raise WalletError(f'The wallet only has KSh {now:,.2f}, so at most that can be taken off.')
    _add(conn, user_id, amount, 'fix', note.strip()[:200], staff_id=staff_id)
    return now + amount


# ---------------------------------------------------------------- checkout and orders
def for_checkout(available, still_to_pay):
    """How much the wallet can pay of what's left of the order (it can pay all of it, delivery included)."""
    return money(max(0, min(available, still_to_pay)))


def spend(conn, user_id, order_id, amount):
    if amount <= 0:
        return
    _lock(conn, user_id)
    if balance(conn, user_id) + 0.001 < amount:
        raise WalletError('Your wallet balance just changed - please check your total and try again.')
    _add(conn, user_id, -amount, 'used', f'Paid for order #{order_id}', order_id=order_id)


def give_back(conn, order_id):
    """Order cancelled / payment failed: the wallet money it took comes back (called once, with the stock)."""
    row = conn.execute('SELECT user_id, wallet_used FROM orders WHERE id = ?', (order_id,)).fetchone()
    if row and (row['wallet_used'] or 0) > 0:
        _add(conn, row['user_id'], row['wallet_used'], 'refund', f'Order #{order_id} was cancelled - money back in your wallet',
             order_id=order_id)
        return money(row['wallet_used'])
    return 0


def take_again(conn, order_id):
    """Staff reopen a cancelled order: take its wallet money again (if the customer still has it)."""
    row = conn.execute('SELECT user_id, wallet_used FROM orders WHERE id = ?', (order_id,)).fetchone()
    if row and (row['wallet_used'] or 0) > 0:
        try:
            spend(conn, row['user_id'], order_id, money(row['wallet_used']))
        except WalletError:
            from shop.payments import CheckoutError
            raise CheckoutError(f"The customer's wallet no longer has the KSh {row['wallet_used']:,.0f} this order used, "
                                f"so it can't be reopened. Ask them to order again.")


def refund_return(conn, user_id, order_id, return_id, amount):
    _add(conn, user_id, _positive(amount), 'return', f'Refund for return #{return_id} (order #{order_id})', order_id=order_id)


def deal_saving(conn, user_id, order_id, amount):
    if amount > 0:
        _add(conn, user_id, amount, 'deal', f'Pamoja deal ended cheaper - difference from order #{order_id}', order_id=order_id)


# ---------------------------------------------------------------- pages
def history(conn, user_id, limit=50):
    """Newest first, each move with the balance it left ('after'), so anyone can follow the sum."""
    rows = conn.execute('''SELECT w.id, w.amount, w.kind, w.order_id, w.reference, w.note, w.created_at, s.username AS staff
                           FROM wallet_entries w LEFT JOIN users s ON s.id = w.staff_id
                           WHERE w.user_id = ? ORDER BY w.id DESC LIMIT ?''', (user_id, limit)).fetchall()
    after, out = balance(conn, user_id), []
    for r in rows:
        out.append(dict(r, label=KIND_LABELS.get(r['kind'], r['kind']), after=after))
        after = money(after - r['amount'])
    return out


def tell_customer(user_id, action, amount, new_balance, reference=None, note=None):
    """Email and SMS about money staff put in, sent back or corrected. Call it once the change is saved."""
    from shop import outbox
    from shop.db import get_db_connection
    from shop.helpers import SITE_NAME, public_url
    from shop.notifications import mail_configured, sms_enabled
    with get_db_connection() as conn:
        person = conn.execute('SELECT username, email, phone FROM users WHERE id = ?', (user_id,)).fetchone()
    amount = typed_money(amount)
    code = f' ({clean_reference(reference)})' if reference else ''

    def ksh(x):
        return f'KSh {x:,.2f}'.removesuffix('.00')
    headline, what = {
        'topup': ('Money added to your wallet', f'We added {ksh(amount)} to your wallet{code}.'),
        'payback': ('Money sent back from your wallet', f'We sent {ksh(amount)} from your wallet back to you{code}.'),
        'fix': ('Your wallet was corrected', f"We {'added' if amount > 0 else 'took'} {ksh(abs(amount))} "
                                             f"{'to' if amount > 0 else 'from'} your wallet: {(note or '').strip().rstrip('.')}."),
    }[action]
    message, url = f'{what} It now has {ksh(new_balance)}.', public_url('account.wallet_page')
    ids = []
    if mail_configured():
        ids.append(outbox.queue('email', person['email'], f"Hi {person['username']},\n\n{message}\n\nSee your wallet: {url}\n\n"
                                'If something is not right, please contact us.', subject=f'{headline} - {SITE_NAME}', send_now=False))
    if sms_enabled():
        ids.append(outbox.queue('sms', person['phone'], f'{SITE_NAME}: {message} {url}', send_now=False))
    outbox.send_soon(ids)


def holders(conn, search='', limit=100):
    """For the admin Wallets page: customers with wallet history, biggest balance first; with a search,
    any matching customer (so staff can add a first top-up)."""
    sql = '''SELECT u.id, u.username, u.email, u.phone, COALESCE(SUM(w.amount), 0) AS balance, MAX(w.created_at) AS last_move
             FROM users u {} JOIN wallet_entries w ON w.user_id = u.id'''.format('LEFT' if search else '')
    args = []
    if search:
        # guest-checkout rows have no login, so they can't hold a wallet
        sql += ' WHERE COALESCE(u.is_guest, 0) = 0 AND (LOWER(u.username) LIKE ? OR LOWER(u.email) LIKE ? OR u.phone LIKE ?)'
        like = f'%{search.lower()}%'
        args = [like, like, f'%{search}%']
    sql += ' GROUP BY u.id, u.username, u.email, u.phone ORDER BY balance DESC, u.username LIMIT ?'
    return conn.execute(sql, (*args, limit)).fetchall()


def shop_totals(conn):
    """What the shop is holding for customers, and money in/out so far."""
    row = conn.execute('''SELECT COALESCE(SUM(amount), 0) AS held,
                                 COALESCE(SUM(CASE WHEN kind = 'topup' THEN amount ELSE 0 END), 0) AS topped_up,
                                 COALESCE(SUM(CASE WHEN kind = 'payout' THEN -amount ELSE 0 END), 0) AS paid_back,
                                 COUNT(DISTINCT user_id) AS customers
                          FROM wallet_entries''').fetchone()
    return {k: (money(row[k]) if k != 'customers' else row[k]) for k in ('held', 'topped_up', 'paid_back', 'customers')}
