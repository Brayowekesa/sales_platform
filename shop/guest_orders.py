"""Guest checkout: a visitor orders with a name and phone number, no account needed.

How a guest order is stored
    Each guest order gets its own customer row in `users`, marked is_guest = 1: a name like
    "Guest K7QM4X9P", an address at guest.invalid (a domain that never receives mail) and a password
    that can never match. So the order, its payment, M-Pesa, cancelling, the receipt and every staff page
    work exactly as for an account's order. A guest row can never be logged in to (models.py refuses it)
    and is left out of the staff member list and the customer count.

Who can open a guest order
    - the browser that placed it (its id is kept in the signed session cookie),
    - anyone who opens its tracking link (/track/<token>: texted to the buyer and shown on the order page),
    - anyone who types the order reference together with the buyer's phone number at /track.

Making an account afterwards
    The order page offers "Create an account" and "Log in". Those buttons mark the guest orders of this
    browser; once the person signs up or logs in, the marked orders move into their account (claim()).
    A plain login, without pressing the button, moves nothing, so a shared phone or a cyber cafe
    computer can't hand someone else's order to the next person who logs in there.

Limits (so fake cash-on-delivery orders can't tie up stock)
    GUEST_ORDERS_PER_PHONE_PER_DAY open guest orders per phone number in 24 hours, and the usual
    checkout tries per 10 minutes, counted per network for guests. Promo codes count per phone number
    for guests (first-order-only codes and "once per customer").
"""
import re
import secrets

from flask import session
from itsdangerous import BadSignature, SignatureExpired

from shop.extensions import token_serializer

SESSION_KEY = 'guest_orders'        # ids of the guest orders this browser may open
CLAIM_KEY = 'guest_claim'           # ids to move into the account at the next sign-up or login
CONTACT_KEY = 'guest_contact'       # name, phone and area from the last guest order, to fill the next checkout
MAX_IN_SESSION = 20
TRACK_LINK_DAYS = 120               # the tracking link works this long after the order
GUEST_ORDERS_PER_PHONE_PER_DAY = 3
FIND_TRIES_PER_HOUR = 10            # "Find my order" lookups per network
NOT_COUNTED = ('Cancelled', 'Payment Failed')
GUEST_EMAIL_DOMAIN = 'guest.invalid'


# --- The guest's own browser ---
def session_order_ids():
    out = []
    for v in session.get(SESSION_KEY) or []:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
    return out[-MAX_IN_SESSION:]


def remember(order_id):
    """This browser may open the order from now on."""
    ids = [i for i in session_order_ids() if i != order_id] + [int(order_id)]
    session[SESSION_KEY] = ids[-MAX_IN_SESSION:]
    session.modified = True


def forget(order_ids):
    keep = [i for i in session_order_ids() if i not in set(order_ids)]
    if keep:
        session[SESSION_KEY] = keep
    else:
        session.pop(SESSION_KEY, None)
    session.modified = True


def remember_contact(name, phone, zone_id=None):
    """zone_id: where the order goes, or None for a gift (it goes to someone else, so the area known before stays)."""
    phone, before = (phone or '')[:20], session.get(CONTACT_KEY) or {}
    if not zone_id and before.get('phone') == phone:         # another person on a shared phone starts without an area
        zone_id = before.get('zone')
    session[CONTACT_KEY] = {'name': (name or '')[:80], 'phone': phone, 'zone': zone_id}


def last_area(zones):
    """The delivery area or pickup point (one of `zones`) of this browser's last guest order, or None."""
    zone_id = (session.get(CONTACT_KEY) or {}).get('zone')
    return next((z for z in zones if z['id'] == zone_id), None)


def saved_contact():
    c = session.get(CONTACT_KEY) or {}
    return (c.get('name') or None), (c.get('phone') or None)


# --- Guest customer rows ---
def create_guest(conn, phone):
    """A customer row for one guest order (inside the order's transaction). Returns its id."""
    while True:
        tag = ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(8))
        username = f'Guest {tag}'        # has a space, so no one can sign up with this name
        if not conn.execute('SELECT 1 FROM users WHERE username = ?', (username,)).fetchone():
            break
    email = f'guest-{secrets.token_hex(8)}@{GUEST_EMAIL_DOMAIN}'
    # '!' is not a password hash, so check_password_hash() always says no
    return conn.execute('''INSERT INTO users (username, email, password_hash, is_admin, confirmed, phone, is_guest)
                           VALUES (?, ?, '!', 0, 0, ?, 1)''', (username, email, phone)).lastrowid


def is_guest_order(conn, order_id):
    return conn.execute('''SELECT 1 FROM orders o JOIN users u ON u.id = o.user_id
                           WHERE o.id = ? AND u.is_guest = 1''', (order_id,)).fetchone() is not None


def owner_if_viewable(conn, order_id):
    """The guest customer id of an order this browser may open, else None."""
    if order_id not in session_order_ids():
        return None
    row = conn.execute('''SELECT o.user_id FROM orders o JOIN users u ON u.id = o.user_id
                          WHERE o.id = ? AND u.is_guest = 1''', (order_id,)).fetchone()
    return row['user_id'] if row else None


# --- Tracking link ---
def tracking_token(order_id):
    return token_serializer().dumps({'o': int(order_id)}, salt='guest-track')


def order_from_tracking_token(token):
    try:
        data = token_serializer().loads(token, salt='guest-track', max_age=TRACK_LINK_DAYS * 86400)
        return int(data['o'])
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        return None


def tracking_url(order_id):
    from shop.helpers import public_url
    return public_url('orders.guest_track', token=tracking_token(order_id))


# --- Phone numbers ---
def phone_forms(phone):
    """The ways one Kenyan number can be stored: 0712345678, +254712345678, 254712345678."""
    digits = re.sub(r'\D', '', phone or '')
    if digits.startswith('0'):
        digits = '254' + digits[1:]
    if not digits:
        return []
    return ['0' + digits[3:] if digits.startswith('254') else digits, '+' + digits, digits]


def _buyer_phone_sql(forms):
    """Orders whose buyer used this number (the contact on a normal order, the sender on a gift)."""
    marks = ','.join('?' * len(forms))
    return (f'((COALESCE(o.is_gift, 0) = 0 AND o.contact_phone IN ({marks})) OR '
            f'(o.is_gift = 1 AND o.sender_phone IN ({marks})))'), [*forms, *forms]


def open_guest_orders_today(conn, phone, since):
    forms = phone_forms(phone)
    if not forms:
        return 0
    where, params = _buyer_phone_sql(forms)
    marks = ','.join('?' * len(NOT_COUNTED))
    return conn.execute(f'''SELECT COUNT(*) FROM orders o JOIN users u ON u.id = o.user_id
                            WHERE u.is_guest = 1 AND {where} AND o.order_date > ? AND o.status NOT IN ({marks})''',
                        (*params, since, *NOT_COUNTED)).fetchone()[0]


def gift_orders_today(conn, phone, since):
    """Gift orders sent from this number (any customer) - the guest version of the per-account gift limit."""
    forms = phone_forms(phone)
    if not forms:
        return 0
    marks = ','.join('?' * len(forms))
    return conn.execute(f'SELECT COUNT(*) FROM orders WHERE is_gift = 1 AND sender_phone IN ({marks}) AND order_date > ?',
                        (*forms, since)).fetchone()[0]


def has_ordered_before(conn, phone, not_counted):
    """Any earlier order (guest or account) by this number - for first-order-only promo codes."""
    forms = phone_forms(phone)
    if not forms:
        return False
    where, params = _buyer_phone_sql(forms)
    marks = ','.join('?' * len(not_counted))
    return conn.execute(f'SELECT 1 FROM orders o WHERE {where} AND o.status NOT IN ({marks}) LIMIT 1',
                        (*params, *not_counted)).fetchone() is not None


def promo_uses(conn, promo_id, phone, not_counted):
    forms = phone_forms(phone)
    if not forms:
        return 0
    where, params = _buyer_phone_sql(forms)
    marks = ','.join('?' * len(not_counted))
    return conn.execute(f'SELECT COUNT(*) FROM orders o WHERE o.promo_code_id = ? AND {where} AND o.status NOT IN ({marks})',
                        (promo_id, *params, *not_counted)).fetchone()[0]


def find(conn, ref, phone):
    """A guest order with this reference whose buyer or receiver has this number, else None."""
    ref = re.sub(r'[^A-Z0-9-]', '', (ref or '').upper())
    if ref and not ref.startswith('ESA-'):
        ref = 'ESA-' + ref
    forms = phone_forms(phone)
    if not ref or not forms:
        return None
    marks = ','.join('?' * len(forms))
    row = conn.execute(f'''SELECT o.id FROM orders o JOIN users u ON u.id = o.user_id
                           WHERE o.ref = ? AND u.is_guest = 1
                             AND (o.contact_phone IN ({marks}) OR o.sender_phone IN ({marks}))''',
                       (ref, *forms, *forms)).fetchone()
    return row['id'] if row else None


# --- Moving guest orders into an account ---
def mark_for_claim(order_ids):
    session[CLAIM_KEY] = [int(i) for i in order_ids][-MAX_IN_SESSION:]


def claim(conn, user_id, order_ids):
    """Move these guest orders (and only guest ones) into the account. Returns how many moved."""
    ids = [int(i) for i in order_ids]
    if not ids:
        return 0
    marks = ','.join('?' * len(ids))
    return conn.execute(f'''UPDATE orders SET user_id = ?
                            WHERE id IN ({marks}) AND user_id IN (SELECT id FROM users WHERE is_guest = 1)''',
                        (user_id, *ids)).rowcount
