"""Returns requests: instead of sorting returns out by phone.

1. On a delivered order (within the return window, default 7 days from delivery) the customer taps
   "Return an item", picks the items, a reason, refund or replacement, and adds photos.
2. Staff approve it (with pickup / drop-off details) or reject it (with the reason).
3. When the item is back, staff mark it received (and can put it back in stock),
   then refunded (amount + M-Pesa code) or replaced.

The customer gets an email (and SMS, if set up) at every step and can follow it on the order page.
"""
from datetime import datetime, timedelta, timezone

from flask import current_app, render_template

from shop.helpers import SITE_NAME, get_shop_settings, public_url

REASONS = [   # code, what the customer sees, photo required
    ('faulty', "It's faulty or doesn't work", True),
    ('damaged', 'It arrived damaged', True),
    ('wrong_item', 'I got the wrong item', True),
    ('not_as_described', "It's not as shown or described", True),
    ('wrong_size', "Wrong size or it doesn't fit", False),
    ('changed_mind', 'I changed my mind', False),
]
REASON_LABELS = {code: label for code, label, _ in REASONS}
PHOTO_NEEDED = {code for code, _, needed in REASONS if needed}
DETAILS_NEEDED = {'faulty', 'not_as_described', 'wrong_item'}       # staff can't decide without a few words
WANTS = {'refund': 'Refund', 'replace': 'Replacement / exchange'}
MAX_PHOTOS = 4

STATUS = {   # status: (label, badge class, what the customer is told)
    'requested': ('Waiting for us', 'is-wait', 'We have your return request and will reply within 1 working day.'),
    'approved': ('Approved', 'is-work', 'Your return is approved. Please send the item back as described below.'),
    'rejected': ('Not accepted', 'is-stop', "We can't accept this return. The reason is below."),
    'received': ('Item received', 'is-move', "We've received the item and are checking it."),
    'refunded': ('Refunded', 'is-done', "Your refund has been sent."),
    'replaced': ('Replaced', 'is-done', "Your replacement is on its way."),
}
OPEN = ('requested', 'approved', 'received')
NEXT = {   # what staff can do from each status
    'requested': ('approved', 'rejected'),
    'approved': ('received', 'refunded', 'replaced', 'rejected'),
    'received': ('refunded', 'replaced'),
}


def return_days(settings=None):
    try:
        return max(0, int((settings or get_shop_settings()).get('returns_days') or 7))
    except (TypeError, ValueError):
        return 7


def _parse(ts):
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    try:
        return datetime.strptime(str(ts)[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def delivered_at(conn, order_id):
    row = conn.execute("SELECT MAX(created_at) FROM order_status_history WHERE order_id = ? AND status = 'Delivered'",
                       (order_id,)).fetchone()
    return _parse(row[0]) if row and row[0] else None


def returnable_items(conn, order_id):
    """The order's items with how many can still be returned (not already in a request that wasn't rejected)."""
    rows = conn.execute('''SELECT oi.id, oi.quantity, oi.price, oi.variant_label, p.name, p.image,
                                  COALESCE((SELECT SUM(ri.quantity) FROM return_items ri
                                            JOIN return_requests r ON r.id = ri.return_id
                                            WHERE ri.order_item_id = oi.id AND r.status != 'rejected'), 0) AS returned
                           FROM order_items oi JOIN products p ON p.id = oi.product_id
                           WHERE oi.order_id = ? ORDER BY oi.id''', (order_id,)).fetchall()
    return [{**dict(r), 'left': max(0, r['quantity'] - r['returned'])} for r in rows]


def can_request(conn, order, now=None):
    """(True, deadline) or (False, why not / None when it's simply not delivered yet)."""
    if order['status'] != 'Delivered':
        return False, None
    if conn.execute(f"SELECT 1 FROM return_requests WHERE order_id = ? AND status IN ({', '.join('?' for _ in OPEN)})",
                    (order['id'], *OPEN)).fetchone():
        return False, 'You already have a return in progress for this order.'
    got = delivered_at(conn, order['id'])
    deadline = (got or datetime.now(timezone.utc)) + timedelta(days=return_days())
    if (now or datetime.now(timezone.utc)) > deadline:
        return False, f'The {return_days()}-day return window for this order has ended. Contact us if something is wrong.'
    if not any(i['left'] for i in returnable_items(conn, order['id'])):
        return False, 'Everything in this order has already been returned.'
    return True, deadline


def requests_for_order(conn, order_id):
    out = []
    for r in conn.execute('SELECT * FROM return_requests WHERE order_id = ? ORDER BY id DESC', (order_id,)).fetchall():
        out.append(full(conn, r['id']))
    return out


def full(conn, return_id):
    r = conn.execute('''SELECT r.*, o.ref AS order_ref, o.contact_name, o.contact_phone, o.total_amount + COALESCE(o.wallet_used, 0) AS order_total, o.payment_method,
                               u.username, u.email, COALESCE(u.is_guest, 0) AS is_guest
                        FROM return_requests r JOIN orders o ON o.id = r.order_id JOIN users u ON u.id = r.user_id
                        WHERE r.id = ?''', (return_id,)).fetchone()
    if not r:
        return None
    items = conn.execute('''SELECT ri.quantity, oi.id AS order_item_id, oi.price, oi.variant_label, oi.product_id, oi.variant_id,
                                   p.name, p.image
                            FROM return_items ri JOIN order_items oi ON oi.id = ri.order_item_id
                            JOIN products p ON p.id = oi.product_id WHERE ri.return_id = ? ORDER BY ri.id''', (return_id,)).fetchall()
    d = dict(r)
    d['items'] = [dict(i) for i in items]
    d['value'] = sum(i['price'] * i['quantity'] for i in items)
    d['refund_cap'] = refund_cap(conn, d)
    d['photos'] = [p['id'] for p in conn.execute('SELECT id FROM return_photos WHERE return_id = ? ORDER BY id', (return_id,)).fetchall()]
    d['events'] = conn.execute('SELECT status, note, created_at FROM return_events WHERE return_id = ? ORDER BY id',
                               (return_id,)).fetchall()
    d['reason_label'] = REASON_LABELS.get(d['reason'], d['reason'])
    d['wants_label'] = WANTS.get(d['wants'], d['wants'])
    d['label'], d['badge'], d['message'] = STATUS.get(d['status'], (d['status'], 'is-none', ''))
    d['next'] = NEXT.get(d['status'], ())
    d['order_no'] = d.get('order_ref') or f"#{d['order_id']}"      # how the customer knows the order (ESA-7KQ4M2)
    return d


def refund_cap(conn, r):
    """Most this return may refund: the items in it (plus delivery when the whole order comes back),
    and never more than the customer paid minus what was already refunded on the order."""
    order = conn.execute('''SELECT delivery_fee, total_amount, wallet_used, amount_paid, refunded_amount FROM orders WHERE id = ?''',
                         (r['order_id'],)).fetchone()
    cap = float(r['value'] or 0)
    if not any(i['left'] for i in returnable_items(conn, r['order_id'])):
        cap += float(order['delivery_fee'] or 0)       # everything is coming back: delivery too
    paid = float(order['total_amount'] or 0) + float(order['wallet_used'] or 0)
    others = conn.execute('''SELECT COALESCE(SUM(refund_amount), 0) FROM return_requests
                             WHERE order_id = ? AND status = 'refunded' AND id != ?''', (r['order_id'], r['id'])).fetchone()[0]
    # Money that came in above the order total (a Pamoja deal that ended cheaper after payment, or an M-Pesa
    # overpayment) is refunded on the order without being part of the total, so sending it back doesn't use
    # up what the items can refund; only refunds beyond it (e.g. the whole order refunded) do.
    above_total = max(0.0, float(order['amount_paid'] or 0) - float(order['total_amount'] or 0))
    refunded_of_total = max(0.0, float(order['refunded_amount'] or 0) - above_total)
    left_to_refund = paid - float(others or 0) - refunded_of_total
    return round(max(0, min(cap, left_to_refund)), 2)


def add_event(conn, return_id, status, note=None):
    conn.execute('INSERT INTO return_events (return_id, status, note) VALUES (?, ?, ?)', (return_id, status, note))


def create(conn, order, user_id, picked, reason, wants, details):
    """picked: {order_item_id: quantity}. Returns the new request's id."""
    cur = conn.execute('INSERT INTO return_requests (order_id, user_id, reason, wants, details) VALUES (?, ?, ?, ?, ?)',
                       (order['id'], user_id, reason, wants, details or None))
    rid = cur.lastrowid
    conn.executemany('INSERT INTO return_items (return_id, order_item_id, quantity) VALUES (?, ?, ?)',
                     [(rid, item_id, qty) for item_id, qty in picked.items()])
    add_event(conn, rid, 'requested', REASON_LABELS.get(reason))
    return rid


WALLET_REF = 'WALLET'      # refund_ref of a refund put into the customer's wallet instead of sent by M-Pesa


def change_status(conn, return_id, new, note=None, refund_amount=None, refund_ref=None, restock=False, to_wallet=False):
    """Staff move a return on. Returns an error message, or None when done.
    to_wallet: the refund goes into the customer's wallet (right away) instead of to their M-Pesa."""
    from shop.order_money import GUEST_NO_WALLET
    from shop.wallet import REFERENCE_RE, clean_reference
    r = full(conn, return_id)
    if not r:
        return 'Return not found.'
    if new not in r['next']:
        return f"A return that is '{r['label']}' can't be marked '{STATUS[new][0]}'."
    if new == 'rejected' and not note:
        return 'Write the reason, so the customer knows why.'
    fields, values = ['status = ?', 'updated_at = CURRENT_TIMESTAMP'], [new]
    if note is not None:
        fields.append('staff_note = ?'); values.append(note)
    if new == 'refunded':
        if refund_amount is None or refund_amount <= 0:
            return 'Enter the amount refunded.'
        if refund_amount > r['refund_cap'] + 0.001:
            return (f"This return can refund at most KSh {r['refund_cap']:,.0f}: the items in it"
                    f"{' and delivery' if r['refund_cap'] > r['value'] else ''}, less what was already refunded on this order.")
        if to_wallet:
            if r['is_guest']:
                return GUEST_NO_WALLET
            refund_ref = WALLET_REF
        else:
            refund_ref = clean_reference(refund_ref)
            if not REFERENCE_RE.match(refund_ref) or refund_ref == WALLET_REF:
                return 'Enter the M-Pesa code of the money you sent back (or CASH-... for cash).'
        fields += ['refund_amount = ?', 'refund_ref = ?']; values += [refund_amount, refund_ref or None]
    # only one update wins if two staff press at once
    cur = conn.execute(f"UPDATE return_requests SET {', '.join(fields)} WHERE id = ? AND status = ?",
                       (*values, return_id, r['status']))
    if cur.rowcount == 0:
        return 'Someone else just updated this return. Please check it again.'
    if restock and new == 'received' and not r['restocked']:
        from shop.variants import put_back_stock
        for i in r['items']:
            put_back_stock(conn, i['product_id'], i['variant_id'], i['quantity'])
        conn.execute('UPDATE return_requests SET restocked = 1 WHERE id = ?', (return_id,))
    if new == 'refunded' and to_wallet:
        from shop import wallet
        wallet.refund_return(conn, r['user_id'], r['order_id'], return_id, refund_amount)
    event_note = note
    if new == 'refunded':
        where = ' (into your wallet)' if to_wallet else (f' (M-Pesa {refund_ref})' if refund_ref else '')
        event_note = f"KSh {refund_amount:,.0f}" + where + (f' - {note}' if note else '')
    add_event(conn, return_id, new, event_note)
    return None


def counts(conn):
    return {r['status']: r['n'] for r in conn.execute('SELECT status, COUNT(*) AS n FROM return_requests GROUP BY status').fetchall()}


# ---------------------------------------------------------------- telling the customer
def notify_customer(return_id):
    """Email (and SMS, if set up) the customer about their return. Never raises."""
    from flask_mail import Message
    from shop.db import get_db_connection
    from shop.extensions import mail
    from shop.notifications import mail_configured, send_sms
    try:
        with get_db_connection() as conn:
            r = full(conn, return_id)
        if not r:
            return
        headline = f"Return for order {r['order_no']}: {r['label'].lower()}"
        order_url = public_url('orders.order_details', order_id=r['order_id']) + '#returns'
        if r['status'] == 'refunded' and r.get('refund_amount'):
            # say how much and where, as the order page does
            where = (' into your wallet - use it at checkout' if r.get('refund_ref') == 'WALLET'
                     else (f" (M-Pesa {r['refund_ref']})" if r.get('refund_ref') else ''))
            r['message'] = f"We have refunded KSh {r['refund_amount']:,.0f}{where}."
        ctx = dict(r=r, headline=headline, order_url=order_url, shop=get_shop_settings())
        if mail_configured() and r.get('email'):
            mail.send(Message(f'{headline} - {SITE_NAME}', recipients=[r['email']],
                              body=render_template('emails/return_update.txt', **ctx),
                              html=render_template('emails/return_update.html', **ctx),
                              sender=current_app.config['MAIL_DEFAULT_SENDER']))
        sms = f"{SITE_NAME}: {headline}. {r['message']}"
        if r['staff_note'] and r['status'] in ('approved', 'rejected'):
            sms += f" {r['staff_note']}"
        send_sms(r['contact_phone'], sms + f' {order_url}')
    except Exception as e:
        current_app.logger.error(f'Return notification #{return_id} failed: {e}', exc_info=True)
