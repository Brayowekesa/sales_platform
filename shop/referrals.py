"""Invite a friend: every customer has a personal link (/r/K7QM4X).

- The friend opens the link, creates an account, and gets a welcome credit (default KSh 200).
- The person who invited them gets the same credit once the friend's FIRST order is delivered
  (so fake sign-ups earn nothing), at most once per friend, and not when the friend's order
  goes to the inviter's own phone number.
- Credit is spent at checkout, on orders whose items add up to at least the minimum
  (default KSh 1,000), covering up to half of the items' cost per order. A cancelled order gives
  its credit back.

All credit moves are rows in `credits` (+ added, - spent), so the balance is their sum and
there's a full history for the customer and staff.
"""
import math
import secrets

from shop.helpers import get_shop_settings

CODE_LETTERS = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'   # no 0/O or 1/I mix-ups when read out loud
MAX_SHARE_OF_ITEMS = 0.5                            # credit pays up to half of the items per order


def _number(settings, key, default):
    try:
        return max(0, float(settings.get(key) or default))
    except (TypeError, ValueError):
        return default


def reward_amount(settings=None):
    return _number(settings or get_shop_settings(), 'referral_reward', 200)


def invite_amount(settings=None):
    """What an invite gives right now. 0 (invites paused) while no text messages can be sent: the friend
    must confirm a phone number by SMS, so a promise of credit could not be kept."""
    from shop import phone_check
    return reward_amount(settings) if phone_check.available() else 0


def min_order(settings=None):
    return _number(settings or get_shop_settings(), 'referral_min_order', 1000)


def ref_code_for(conn, user_id):
    """The customer's invite code, made the first time it's needed."""
    row = conn.execute('SELECT ref_code FROM users WHERE id = ?', (user_id,)).fetchone()
    if row and row['ref_code']:
        return row['ref_code']
    for _ in range(10):
        code = ''.join(secrets.choice(CODE_LETTERS) for _ in range(6))
        if not conn.execute('SELECT 1 FROM users WHERE ref_code = ?', (code,)).fetchone():
            conn.execute('UPDATE users SET ref_code = ? WHERE id = ? AND ref_code IS NULL', (code, user_id))
            conn.commit()
            return conn.execute('SELECT ref_code FROM users WHERE id = ?', (user_id,)).fetchone()['ref_code']
    raise RuntimeError('Could not make an invite code')


def inviter_for_code(conn, code):
    code = (code or '').strip().upper()[:12]
    return conn.execute('SELECT id, username FROM users WHERE ref_code = ?', (code,)).fetchone() if code else None


def balance(conn, user_id):
    return float(conn.execute('SELECT COALESCE(SUM(amount), 0) FROM credits WHERE user_id = ?', (user_id,)).fetchone()[0] or 0)


def welcome_new_customer(conn, new_user_id, inviter_id, settings=None):
    """Called when an account is created from an invite link. The welcome credit itself comes
    once the new customer confirms their phone number (give_welcome_credit)."""
    conn.execute('UPDATE users SET referred_by = ? WHERE id = ?', (inviter_id, new_user_id))


def waiting_for_phone(conn, user_id):
    """An invited customer who hasn't confirmed a phone number yet: their welcome credit is waiting."""
    row = conn.execute('SELECT referred_by, phone_verified FROM users WHERE id = ?', (user_id,)).fetchone()
    if not row or not row['referred_by'] or row['phone_verified'] or not invite_amount():
        return False
    return not conn.execute("SELECT 1 FROM credits WHERE user_id = ? AND kind = 'welcome'", (user_id,)).fetchone()


def give_welcome_credit(conn, user_id, settings=None):
    """The invited customer confirmed their phone number: give the welcome credit (once).
    Not when it's the inviter's own number. Returns the amount given."""
    row = conn.execute('SELECT referred_by, phone_verified FROM users WHERE id = ?', (user_id,)).fetchone()
    amount = reward_amount(settings)
    if not row or not row['referred_by'] or not row['phone_verified'] or not amount:
        return 0
    if conn.execute("SELECT 1 FROM credits WHERE user_id = ? AND kind = 'welcome'", (user_id,)).fetchone():
        return 0
    inviter = conn.execute('SELECT phone, phone_verified FROM users WHERE id = ?', (row['referred_by'],)).fetchone()
    from shop.notifications import to_international
    if inviter and row['phone_verified'] in {inviter['phone_verified'], to_international(inviter['phone'])}:
        return 0
    conn.execute("INSERT INTO credits (user_id, amount, kind, friend_id, note) VALUES (?, ?, 'welcome', ?, ?)",
                 (user_id, amount, row['referred_by'], 'Welcome gift from your friend\'s invite'))
    return amount


def credit_for_checkout(available, items_after_discount, items_subtotal, settings=None):
    """(credit to use, reason it can't be used or None)."""
    if available <= 0:
        return 0, None
    need = min_order(settings)
    if items_subtotal < need:
        return 0, f'Credit can be used on orders of KSh {need:,.0f} or more.'
    return max(0, min(available, math.floor(items_after_discount * MAX_SHARE_OF_ITEMS))), None


class CreditError(Exception):
    """Not enough store credit left (spent in another tab meanwhile)."""


def spend(conn, user_id, order_id, amount):
    """Use store credit on an order. Holds the customer's row first (like the wallet), so two checkouts at
    once can't both spend the same credit; raises CreditError if the balance is no longer enough."""
    if amount > 0:
        conn.execute('UPDATE users SET id = id WHERE id = ?', (user_id,))   # same row lock as wallet._lock
        if balance(conn, user_id) + 0.005 < amount:
            raise CreditError('Your credit balance just changed - please check your total and try again.')
        conn.execute("INSERT INTO credits (user_id, amount, kind, order_id, note) VALUES (?, ?, 'used', ?, ?)",
                     (user_id, -amount, order_id, f'Used on order #{order_id}'))


def give_back(conn, order_id):
    """Order cancelled / payment failed: the credit it used comes back (called once, with the stock)."""
    row = conn.execute('SELECT user_id, credit_used FROM orders WHERE id = ?', (order_id,)).fetchone()
    if row and (row['credit_used'] or 0) > 0:
        conn.execute("INSERT INTO credits (user_id, amount, kind, order_id, note) VALUES (?, ?, 'refund', ?, ?)",
                     (row['user_id'], row['credit_used'], order_id, f'Order #{order_id} was cancelled - credit returned'))


def take_again(conn, order_id):
    """A cancelled order is reopened by staff: spend its credit again."""
    row = conn.execute('SELECT user_id, credit_used FROM orders WHERE id = ?', (order_id,)).fetchone()
    if row and (row['credit_used'] or 0) > 0:
        try:
            spend(conn, row['user_id'], order_id, row['credit_used'])
        except CreditError:
            from shop.payments import CheckoutError
            raise CheckoutError(f"The customer no longer has the KSh {row['credit_used']:,.0f} of credit this order used, "
                                "so it can't be reopened. Ask them to order again.")


def reward_on_delivery(conn, order_id):
    """An order was delivered: if it's an invited friend's first one, the inviter earns their reward."""
    order = conn.execute('''SELECT o.user_id, o.subtotal, o.contact_phone, o.sender_phone, u.referred_by, u.phone_verified
                            FROM orders o JOIN users u ON u.id = o.user_id WHERE o.id = ?''', (order_id,)).fetchone()
    if not order or not order['referred_by'] or not order['phone_verified']:
        return None                                   # no reward until the friend confirmed a phone number
    if conn.execute("SELECT 1 FROM credits WHERE kind = 'referral' AND friend_id = ?", (order['user_id'],)).fetchone():
        return None                                   # already rewarded for this friend
    settings = get_shop_settings()
    amount = reward_amount(settings)
    inviter = conn.execute('SELECT id, phone, phone_verified FROM users WHERE id = ?', (order['referred_by'],)).fetchone()
    if not amount or not inviter or (order['subtotal'] or 0) < min_order(settings):
        return None
    from shop.notifications import to_international
    phones = {to_international(order['contact_phone']), to_international(order['sender_phone'])} - {''}
    phones.add(order['phone_verified'])
    if inviter['phone_verified'] in phones or (inviter['phone'] and to_international(inviter['phone']) in phones):
        return None                                   # the "friend" is the inviter's own phone
    friend = conn.execute('SELECT username FROM users WHERE id = ?', (order['user_id'],)).fetchone()
    conn.execute("INSERT INTO credits (user_id, amount, kind, order_id, friend_id, note) VALUES (?, ?, 'referral', ?, ?, ?)",
                 (inviter['id'], amount, order_id, order['user_id'], f"{friend['username']} joined with your invite and got their first order"))
    return inviter['id']


def invite_summary(conn, user_id):
    """For the customer's Invite friends page."""
    joined = conn.execute('SELECT COUNT(*) FROM users WHERE referred_by = ?', (user_id,)).fetchone()[0]
    rewarded = conn.execute("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM credits WHERE user_id = ? AND kind = 'referral'",
                            (user_id,)).fetchone()
    history = conn.execute('SELECT amount, kind, note, created_at FROM credits WHERE user_id = ? ORDER BY id DESC LIMIT 20',
                           (user_id,)).fetchall()
    return {'joined': joined, 'ordered': rewarded[0], 'earned': float(rewarded[1] or 0), 'history': history,
            'balance': balance(conn, user_id)}


def shop_stats(conn):
    """For Shop settings."""
    joined = conn.execute('SELECT COUNT(*) FROM users WHERE referred_by IS NOT NULL').fetchone()[0]
    rewarded = conn.execute("SELECT COUNT(*) FROM credits WHERE kind = 'referral'").fetchone()[0]
    given = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM credits WHERE kind IN ('welcome', 'referral')").fetchone()[0]
    used = -float(conn.execute("SELECT COALESCE(SUM(amount), 0) FROM credits WHERE kind IN ('used', 'refund')").fetchone()[0] or 0)
    return {'joined': joined, 'rewarded': rewarded, 'given': float(given or 0), 'used': used}
