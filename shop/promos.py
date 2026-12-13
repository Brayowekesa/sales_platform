"""Promo codes: KARIBU10 for 10% off a first order, FREESHIP for free delivery, and so on.

Rules (all checked again when the order is placed, never trusted from the page):
- the code must be switched on, started, not expired and not used up;
- `per_customer` limits how often one customer can use it, `first_order_only` limits it to new customers;
- `min_order` is checked against the items the code applies to.

Pamoja deal items already have their own group price, so codes don't take money off them
(they still count towards free delivery, because delivery is for the whole order).

`uses` counts the orders using a code right now. It goes up in the same database step that
places the order (so two shoppers can't both take the last use) and goes back down when the
order is cancelled or its payment fails (`give_back_use`).
"""
import math
import re
from datetime import datetime, timezone

from shop.deals import NOT_COUNTED, utc_now_str
from shop.helpers import money_filter

KINDS = [('percent', 'Percent off'), ('amount', 'Amount off (KSh)'), ('free_delivery', 'Free delivery')]
CODE_RE = re.compile(r'^[A-Z0-9][A-Z0-9_-]{2,29}$')


class PromoError(ValueError):
    """A message the customer can act on ("That code has expired")."""


def normalise(code):
    return re.sub(r'\s+', '', code or '').upper()[:30]


def _ts(value):
    if value is None:
        return None
    return value if isinstance(value, str) else value.strftime('%Y-%m-%d %H:%M:%S')


def describe(promo):
    """Short customer wording: '10% off', 'KSh 200 off', 'Free delivery'."""
    if promo['kind'] == 'percent':
        text = f"{promo['value']:g}% off"
        if promo['max_discount']:
            text += f" (up to {money_filter(promo['max_discount'])})"
        return text
    if promo['kind'] == 'amount':
        return f"{money_filter(promo['value'])} off"
    return 'Free delivery'


def find(conn, code):
    code = normalise(code)
    return conn.execute('SELECT * FROM promo_codes WHERE code = ?', (code,)).fetchone() if code else None


def customer_uses(conn, promo_id, user_id):
    marks = ', '.join('?' for _ in NOT_COUNTED)
    return conn.execute(f'SELECT COUNT(*) FROM orders WHERE promo_code_id = ? AND user_id = ? AND status NOT IN ({marks})',
                        (promo_id, user_id, *NOT_COUNTED)).fetchone()[0]


def has_ordered_before(conn, user_id):
    marks = ', '.join('?' for _ in NOT_COUNTED)
    return conn.execute(f'SELECT 1 FROM orders WHERE user_id = ? AND status NOT IN ({marks}) LIMIT 1',
                        (user_id, *NOT_COUNTED)).fetchone() is not None


def check(conn, code, user_id, eligible_subtotal, has_deal_items=False, guest_phone=None):
    """The promo row if this customer can use the code on this cart, else PromoError.
    Guests (user_id None) are counted by their phone number once they have typed one (guest_phone)."""
    promo = find(conn, code)
    if not promo or not promo['is_active']:
        raise PromoError("That code isn't valid. Please check the spelling.")
    now = utc_now_str()
    if promo['starts_at'] and _ts(promo['starts_at']) > now:
        raise PromoError("That code isn't active yet.")
    if promo['ends_at'] and _ts(promo['ends_at']) <= now:
        raise PromoError('That code has expired.')
    if promo['max_uses'] is not None and promo['uses'] >= promo['max_uses']:
        raise PromoError('That code has been fully used up.')
    if user_id is None:
        from shop import guest_orders
        ordered_before = guest_orders.has_ordered_before(conn, guest_phone, NOT_COUNTED)
        uses = guest_orders.promo_uses(conn, promo['id'], guest_phone, NOT_COUNTED)
    else:
        ordered_before, uses = has_ordered_before(conn, user_id), customer_uses(conn, promo['id'], user_id)
    if promo['first_order_only'] and ordered_before:
        raise PromoError('That code is for first orders only.' + (' This phone number has ordered before.' if user_id is None else ''))
    if uses >= max(1, promo['per_customer'] or 1):
        raise PromoError("You've already used that code." if user_id else 'That code was already used with this phone number.')
    if promo['kind'] != 'free_delivery' and eligible_subtotal <= 0:
        raise PromoError("Codes don't apply to Pamoja deal items - they already have the group price.")
    if promo['min_order'] and eligible_subtotal < promo['min_order']:
        extra = ' (Pamoja deal items not counted)' if has_deal_items and promo['kind'] != 'free_delivery' else ''
        raise PromoError(f"Spend {money_filter(promo['min_order'])} or more to use that code{extra}.")
    return promo


def items_discount(promo, eligible_subtotal):
    """Money off the items (whole shillings, never more than the items cost). Free delivery is separate."""
    if not promo or eligible_subtotal <= 0:
        return 0
    if promo['kind'] == 'percent':
        off = math.floor(eligible_subtotal * float(promo['value']) / 100)
        if promo['max_discount']:
            off = min(off, float(promo['max_discount']))
    elif promo['kind'] == 'amount':
        off = float(promo['value'])
    else:
        return 0
    return max(0, min(off, math.floor(eligible_subtotal)))


def take_use(conn, promo_id):
    """Count one use for a new order. False if the last use was just taken by someone else."""
    return conn.execute('''UPDATE promo_codes SET uses = uses + 1
                           WHERE id = ? AND (max_uses IS NULL OR uses < max_uses)''', (promo_id,)).rowcount == 1


def give_back_use(conn, order_id):
    """The order was cancelled or its payment failed: the code can be used again."""
    row = conn.execute('SELECT promo_code_id FROM orders WHERE id = ?', (order_id,)).fetchone()
    if row and row['promo_code_id']:
        conn.execute('UPDATE promo_codes SET uses = uses - 1 WHERE id = ? AND uses > 0', (row['promo_code_id'],))


def retake_use(conn, order_id):
    """A cancelled order is reopened by staff: count its use again (staff may go over the limit)."""
    row = conn.execute('SELECT promo_code_id FROM orders WHERE id = ?', (order_id,)).fetchone()
    if row and row['promo_code_id']:
        conn.execute('UPDATE promo_codes SET uses = uses + 1 WHERE id = ?', (row['promo_code_id'],))


def status(promo):
    """Admin label: ('Active'|'Scheduled'|'Expired'|'Used up'|'Off', css class)."""
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    if not promo['is_active']:
        return 'Off', 'is-none'
    if promo['ends_at'] and _ts(promo['ends_at']) <= now:
        return 'Expired', 'is-none'
    if promo['max_uses'] is not None and promo['uses'] >= promo['max_uses']:
        return 'Used up', 'is-none'
    if promo['starts_at'] and _ts(promo['starts_at']) > now:
        return 'Scheduled', 'is-wait'
    return 'Active', 'is-done'
