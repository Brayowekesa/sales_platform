"""Wallet: the customer's own money, kept by the shop until they spend it.

Money comes in when:
- staff record a top-up (the customer sent M-Pesa to the till, or paid cash at the shop) - with the
  M-Pesa code, so one payment can't be added twice;
- an order paid from the wallet is cancelled, or its M-Pesa payment fails (the wallet part comes back);
- a Pamoja deal ends cheaper on an order paid from the wallet (the difference comes back);
- staff refund a return to the wallet instead of M-Pesa.

Money goes out when it's spent at checkout (any amount, up to the whole order) or when staff
pay it back to the customer (they asked for their money). Wallet money never expires.

This is different from invite credit (shop/referrals.py): credit is a gift with rules, wallet money
belongs to the customer and can always be paid back.

Every move is a row in `wallet_entries` (+ in, - out), so the balance is their sum and there's a
full history for the customer and staff.
"""
import re

from shop.helpers import get_shop_settings

PAYMENT_METHOD = 'Wallet'                  # orders paid in full from the wallet
DEFAULT_MAX_BALANCE = 50000
REF_RE = re.compile(r'^[A-Z0-9-]{6,30}$')

KINDS = {
    'topup': 'Top-up',
    'used': 'Paid for an order',
    'refund': 'Order cancelled - money returned',
    'deal': 'Pamoja deal ended cheaper',
    'return': 'Return refunded',
    'payout': 'Paid back to you',
    'fix': 'Correction',
}


class WalletError(Exception):
    """A wallet problem with a message that is safe to show."""


def max_balance(settings=None):
    """Most a wallet may hold after a top-up. 0 turns top-ups (and the wallet page link) off."""
    settings = settings or get_shop_settings()
    try:
        return max(0, int(float(settings.get('wallet_max_balance') or DEFAULT_MAX_BALANCE)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_BALANCE


def enabled(settings=None):
    return max_balance(settings) > 0


def balance(conn, user_id):
    row = conn.execute('SELECT COALESCE(SUM(amount), 0) FROM wallet_entries WHERE user_id = ?', (user_id,)).fetchone()
    return round(float(row[0] or 0), 2)


def history(conn, user_id, limit=50):
    rows = conn.execute('''SELECT id, amount, kind, order_id, reference, staff_id, note, created_at FROM wallet_entries
                           WHERE user_id = ? ORDER BY id DESC LIMIT ?''', (user_id, limit)).fetchall()
    return [dict(r, label=KINDS.get(r['kind'], r['kind'])) for r in rows]


def has_history(conn, user_id):
    return conn.execute('SELECT 1 FROM wallet_entries WHERE user_id = ? LIMIT 1', (user_id,)).fetchone() is not None


def _add(conn, user_id, amount, kind, order_id=None, reference=None, staff_id=None, note=None):
    conn.execute('''INSERT INTO wallet_entries (user_id, amount, kind, order_id, reference, staff_id, note)
                    VALUES (?, ?, ?, ?, ?, ?, ?)''', (user_id, round(amount, 2), kind, order_id, reference, staff_id, note))


def clean_amount(value):
    try:
        amount = round(float(str(value).replace(',', '').strip()), 2)
    except (TypeError, ValueError):
        raise WalletError('Enter the amount in shillings.')
    if amount <= 0:
        raise WalletError('The amount must be more than 0.')
    return amount


def clean_ref(value, required=True):
    ref = re.sub(r'\s+', '', (value or '')).upper()
    if not ref:
        if required:
            raise WalletError('Enter the M-Pesa code from the payment message (or CASH for cash at the shop).')
        return None
    if ref == 'CASH':
        return ref
    if not REF_RE.match(ref):
        raise WalletError('That M-Pesa code looks wrong: it is 10 letters and numbers, e.g. SLK4H7X2PQ.')
    return ref


# ---------------------------------------------------------------- staff
def top_up(conn, user_id, amount, reference, staff_id, note=None, settings=None):
    """Staff add money the customer paid. Raises WalletError."""
    amount = clean_amount(amount)
    reference = clean_ref(reference)
    limit = max_balance(settings)
    if not limit:
        raise WalletError('The wallet is turned off (Shop settings > Wallet limit is 0).')
    if balance(conn, user_id) + amount > limit:
        raise WalletError(f'A wallet can hold up to KSh {limit:,.0f}. This top-up would go over it.')
    if reference != 'CASH':
        used = conn.execute("SELECT user_id FROM wallet_entries WHERE kind = 'topup' AND reference = ?", (reference,)).fetchone()
        if used:
            raise WalletError(f'M-Pesa code {reference} has already been added to a wallet.')
    else:
        reference = None                       # cash: no code (the unique check is for M-Pesa codes)
    _add(conn, user_id, amount, 'topup', reference=reference, staff_id=staff_id,
         note=note or ('Paid by M-Pesa' if reference else 'Paid in cash at the shop'))
    return amount


def pay_back(conn, user_id, amount, reference, staff_id, note=None):
    """Staff sent wallet money back to the customer (M-Pesa or cash). Raises WalletError."""
    amount = clean_amount(amount)
    reference = clean_ref(reference, required=False)
    if amount > balance(conn, user_id):
        raise WalletError(f'The wallet only has KSh {balance(conn, user_id):,.0f}.')
    _add(conn, user_id, -amount, 'payout', reference=None if reference == 'CASH' else reference, staff_id=staff_id,
         note=note or ('Sent to your M-Pesa' if reference and reference != 'CASH' else 'Paid to you in cash'))
    return amount


# ---------------------------------------------------------------- checkout and orders
def for_checkout(available, still_to_pay):
    """How much of the wallet pays for this order: all of what's left to pay, or the whole balance."""
    if available <= 0 or still_to_pay <= 0:
        return 0
    return round(min(available, still_to_pay), 2)


def spend(conn, user_id, order_id, amount):
    """Take wallet money for a new order. Raises WalletError if the balance changed meanwhile."""
    if amount <= 0:
        return
    if balance(conn, user_id) < amount:
        raise WalletError('Your wallet balance just changed - please check your total and try again.')
    _add(conn, user_id, -amount, 'used', order_id=order_id, note=f'Order #{order_id}')


def give_back(conn, order_id):
    """Order cancelled / payment failed: the wallet money it used comes back (called once, with the stock)."""
    row = conn.execute('SELECT user_id, wallet_used FROM orders WHERE id = ?', (order_id,)).fetchone()
    if row and (row['wallet_used'] or 0) > 0:
        _add(conn, row['user_id'], row['wallet_used'], 'refund', order_id=order_id,
             note=f'Order #{order_id} was cancelled')


def take_again(conn, order_id):
    """A cancelled order is reopened by staff: take its wallet money again (if it's still there)."""
    row = conn.execute('SELECT user_id, wallet_used FROM orders WHERE id = ?', (order_id,)).fetchone()
    if row and (row['wallet_used'] or 0) > 0:
        if balance(conn, row['user_id']) < row['wallet_used']:
            from shop.payments import CheckoutError
            raise CheckoutError(f"The customer's wallet no longer has KSh {row['wallet_used']:,.0f} to pay for this order.")
        _add(conn, row['user_id'], -row['wallet_used'], 'used', order_id=order_id, note=f'Order #{order_id} reopened')


def deal_saving(conn, order_id, saving):
    """A Pamoja deal ended cheaper. Lower what's still to pay; whatever was already paid from the wallet
    beyond the new total goes back to the wallet. Returns the amount returned to the wallet."""
    row = conn.execute('SELECT user_id, total_amount, wallet_used FROM orders WHERE id = ?', (order_id,)).fetchone()
    due = float(row['total_amount'] or 0)
    back = round(max(0.0, saving - due), 2) if (row['wallet_used'] or 0) > 0 else 0
    back = min(back, float(row['wallet_used'] or 0))
    conn.execute('UPDATE orders SET total_amount = ? WHERE id = ?', (max(0.0, due - saving), order_id))
    if back > 0:
        conn.execute('UPDATE orders SET wallet_used = wallet_used - ? WHERE id = ?', (back, order_id))
        _add(conn, row['user_id'], back, 'deal', order_id=order_id, note=f'Order #{order_id}: Pamoja deal ended cheaper')
    return back


def refund_return(conn, user_id, order_id, amount, staff_id, return_id):
    _add(conn, user_id, amount, 'return', order_id=order_id, staff_id=staff_id, note=f'Return #{return_id} for order #{order_id}')


# ---------------------------------------------------------------- shop totals
def shop_totals(conn):
    """For staff: money customers have in their wallets (the shop owes it to them)."""
    held = conn.execute('SELECT COALESCE(SUM(amount), 0) FROM wallet_entries').fetchone()[0]
    people = conn.execute('''SELECT COUNT(*) FROM (SELECT user_id FROM wallet_entries GROUP BY user_id
                             HAVING SUM(amount) > 0) w''').fetchone()[0]
    topped = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM wallet_entries WHERE kind = 'topup'").fetchone()[0]
    return {'held': round(float(held or 0), 2), 'people': people, 'topped_up': round(float(topped or 0), 2)}
