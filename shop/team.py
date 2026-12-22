"""The people who work outside the shop - riders and technicians - and the shop's cash they are holding.

Neither has a login. Each person has one private page (/my-jobs/...) with all their open jobs and the cash to hand in;
every job on it opens the delivery page or job page they already know.

Where the cash comes from
- a rider: orders.rider_cash, set when an order with a rider is delivered and there was money to take. If the rider says the
  customer paid the shop directly, the owner sees that as a claim to check (rider_paid_by = 'shop')
- a technician: service_bookings.cash_to_confirm, set when they say the customer paid them cash
Staff record what is handed in (hand_in). It is taken off the oldest jobs first, so a part payment works too, and every
hand-in or correction is kept in cash_handins.
"""
from itsdangerous import BadSignature, SignatureExpired

from shop import statuses as S
from shop.extensions import token_serializer
from shop.helpers import public_url
from shop.wallet import money, typed_money

RIDER, TECHNICIAN = 'rider', 'technician'
KINDS = {RIDER: 'Rider', TECHNICIAN: 'Technician'}
TABLES = {RIDER: 'riders', TECHNICIAN: 'technicians'}
LINK_DAYS = 90                # the "My jobs" link; staff can make a new one at any time
DONE_DAYS = 7                 # finished jobs shown on the page
# How a customer paid at the door: to the rider, or straight to the shop (then checked by the owner)
CASH, SHOP, CHECKED = 'cash', 'shop', 'checked'


class TeamError(Exception):
    """A problem with a message that is safe to show staff."""


# ---------------------------------------------------------------- people
def person(conn, kind, person_id):
    if kind not in TABLES:
        return None
    row = conn.execute(f'SELECT id, name, phone, is_active, link_version FROM {TABLES[kind]} WHERE id = ?', (person_id,)).fetchone()
    return dict(row, kind=kind) if row else None


def riders(conn, active_only=True):
    return [dict(r) for r in conn.execute('SELECT id, name, phone, is_active FROM riders' + (' WHERE is_active = 1' if active_only else '')
                                          + ' ORDER BY is_active DESC, name, id').fetchall()]


def everyone(conn):
    """Riders and technicians with their open jobs and the cash they hold: those holding cash first."""
    from shop import services as SV
    marks = ','.join('?' * len(SV.VISIT))
    rows = [dict(r, kind=RIDER) for r in conn.execute('''
        SELECT r.id, r.name, r.phone, r.is_active, COALESCE(SUM(CASE WHEN o.status = ? THEN 1 ELSE 0 END), 0) AS jobs,
               COALESCE(SUM(o.rider_cash), 0) AS cash
        FROM riders r LEFT JOIN orders o ON o.rider_id = r.id
        GROUP BY r.id, r.name, r.phone, r.is_active''', (S.SHIPPED,)).fetchall()]
    rows += [dict(r, kind=TECHNICIAN) for r in conn.execute(f'''
        SELECT t.id, t.name, t.phone, t.is_active, COALESCE(SUM(CASE WHEN b.status IN ({marks}) THEN 1 ELSE 0 END), 0) AS jobs,
               COALESCE(SUM(b.cash_to_confirm), 0) AS cash
        FROM technicians t LEFT JOIN service_bookings b ON b.technician_id = t.id
        GROUP BY t.id, t.name, t.phone, t.is_active''', SV.VISIT).fetchall()]
    for r in rows:
        r['cash'], r['jobs'], r['label'] = money(r['cash']), int(r['jobs']), KINDS[r['kind']]
    return sorted(rows, key=lambda r: (not r['is_active'] and not r['cash'], -r['cash'], r['name'].lower()))


def save_rider(conn, rider_id, name, phone, active=True):
    """Add a rider (rider_id None) or change one."""
    import re
    from shop.forms import KENYAN_PHONE_RE
    name = ' '.join((name or '').split())[:60]
    phone = re.sub(r'[\s-]', '', phone or '')
    if len(name) < 2 or not re.match(KENYAN_PHONE_RE, phone):
        raise TeamError("Enter the rider's name and a phone number like 0712 345 678.")
    same = next((r for r in riders(conn, active_only=False) if r['id'] != rider_id and r['phone'][-9:] == phone[-9:]), None)
    if same:
        raise TeamError(f"{same['name']} already has that phone number. Edit {same['name']} instead of adding them again.")
    if rider_id is None:
        conn.execute('INSERT INTO riders (name, phone) VALUES (?, ?)', (name, phone))
        return name
    if not active:
        out = conn.execute('SELECT COUNT(*) FROM orders WHERE rider_id = ? AND status = ?', (rider_id, S.SHIPPED)).fetchone()[0]
        if out:
            raise TeamError(f"{name} still has {out} parcel{'s' if out != 1 else ''} to deliver. Give {'them' if out != 1 else 'it'} to another rider first.")
    if conn.execute('UPDATE riders SET name = ?, phone = ?, is_active = ? WHERE id = ?', (name, phone, 1 if active else 0, rider_id)).rowcount == 0:
        raise TeamError('Rider not found.')
    return name


# ---------------------------------------------------------------- the private "My jobs" link
def link_token(p):
    return token_serializer().dumps({'k': p['kind'], 'i': p['id'], 'v': p['link_version'] or 0}, salt='my-jobs-link')


def link_url(p):
    return public_url('team.my_jobs', token=link_token(p))


def person_from_token(conn, token):
    """The person a link belongs to, or None if it is wrong, old, replaced, or they no longer work with the shop."""
    try:
        data = token_serializer().loads(token, salt='my-jobs-link', max_age=LINK_DAYS * 86400)
        kind, person_id, version = str(data['k']), int(data['i']), int(data['v'])
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        return None
    p = person(conn, kind, person_id)
    return p if p and p['is_active'] and (p['link_version'] or 0) == version else None


def new_link(conn, kind, person_id):
    """A lost phone, or a link sent to the wrong person: the old link stops at once."""
    conn.execute(f'UPDATE {TABLES[kind]} SET link_version = COALESCE(link_version, 0) + 1 WHERE id = ?', (person_id,))


# ---------------------------------------------------------------- giving an order to a rider
def assign_rider(conn, order_id, rider_id):
    """Give an order to a rider (None: nobody). Returns (changed, the rider before as {'name', 'phone'} or None)."""
    order = conn.execute('''SELECT o.status, o.delivery_method, o.rider_id, r.name, r.phone FROM orders o
                            LEFT JOIN riders r ON r.id = o.rider_id WHERE o.id = ?''', (order_id,)).fetchone()
    if not order or order['delivery_method'] == 'pickup' or order['status'] != S.SHIPPED:
        raise TeamError('Only an order that is out for delivery can be given to a rider.')
    if rider_id and not conn.execute('SELECT 1 FROM riders WHERE id = ? AND is_active = 1', (rider_id,)).fetchone():
        raise TeamError('Pick a rider from the list.')
    if (order['rider_id'] or None) == (rider_id or None):
        return False, None
    # Only while it is still out: a delivery at this very moment keeps its rider, and the cash with them
    if conn.execute('UPDATE orders SET rider_id = ? WHERE id = ? AND status = ?', (rider_id or None, order_id, S.SHIPPED)).rowcount == 0:
        raise TeamError('This order was just changed. Please check it again.')
    return True, ({'name': order['name'], 'phone': order['phone']} if order['rider_id'] else None)


def tell_riders(order_id, before=None):
    """SMS to the rider who got the order, and to the one it was taken from. A message problem never stops the order."""
    from flask import current_app
    from shop import outbox
    from shop.db import get_db_connection
    from shop.delivery import rider_token
    from shop.helpers import SITE_NAME, order_no
    from shop.notifications import sms_enabled
    from shop.order_money import to_collect
    if not sms_enabled():
        return
    try:
        with get_db_connection() as conn:
            o = conn.execute('''SELECT o.id, o.ref, o.delivery_zone, o.total_amount, o.amount_paid, o.payment_status, r.phone FROM orders o
                                LEFT JOIN riders r ON r.id = o.rider_id WHERE o.id = ?''', (order_id,)).fetchone()
        no, due = order_no(dict(o)), to_collect(o)
        ids = []
        if o['phone']:
            ids.append(outbox.queue('sms', o['phone'], f"{SITE_NAME}: delivery {no}, {o['delivery_zone'] or ''}. "
                                    + (f'Collect KSh {due:,.0f}. ' if due else 'Already paid. ')
                                    + public_url('orders.rider_delivery', token=rider_token(order_id)), send_now=False))
        if before and before['phone']:
            ids.append(outbox.queue('sms', before['phone'], f'{SITE_NAME}: delivery {no} has moved to another rider. Your link no longer works.',
                                    send_now=False))
        outbox.send_soon(ids)
    except Exception as e:
        current_app.logger.exception(f'Could not message the rider of order {order_id}: {e}')


def on_delivered(conn, order_id):
    """The parcel was handed over. Called just before the order is marked paid: money still to collect is now in the rider's
    hands, unless they said it was paid straight to the shop (orders.rider_paid_by)."""
    from shop.order_money import to_collect
    o = conn.execute('''SELECT rider_id, rider_paid_by, delivery_method, total_amount, amount_paid, payment_status
                        FROM orders WHERE id = ?''', (order_id,)).fetchone()
    if not o or not o['rider_id'] or o['delivery_method'] == 'pickup':
        return
    due = to_collect(o)
    if due > 0:
        paid_by = SHOP if o['rider_paid_by'] == SHOP else CASH
        conn.execute('UPDATE orders SET rider_collect = ?, rider_cash = ?, rider_paid_by = ? WHERE id = ?',
                     (due, due if paid_by == CASH else 0, paid_by, order_id))


def claims(conn, rider_id):
    """Orders the rider says were paid straight to the shop, and the owner has not checked yet."""
    from shop.helpers import order_no
    rows = conn.execute('''SELECT id, ref, contact_name, rider_collect AS amount, paid_at AS at FROM orders
                           WHERE rider_id = ? AND rider_paid_by = ? AND rider_collect > 0 ORDER BY paid_at, id''', (rider_id, SHOP)).fetchall()
    return [{'id': r['id'], 'no': order_no(dict(r)), 'name': r['contact_name'], 'amount': money(r['amount']), 'at': r['at']} for r in rows]


def answer_claim(conn, rider_id, order_id, arrived):
    """The owner looked: the money arrived, or it didn't and is counted as cash with the rider. Returns the amount."""
    row = conn.execute('SELECT rider_collect FROM orders WHERE id = ? AND rider_id = ?', (order_id, rider_id)).fetchone()
    if not row or conn.execute('UPDATE orders SET rider_paid_by = ?, rider_cash = ? WHERE id = ? AND rider_id = ? AND rider_paid_by = ?',
                               (CHECKED if arrived else CASH, 0 if arrived else row['rider_collect'], order_id, rider_id, SHOP)).rowcount == 0:
        raise TeamError('That order was already checked.')
    return money(row['rider_collect'])


# ---------------------------------------------------------------- cash they hold
def cash_lines(conn, kind, person_id):
    """The jobs whose cash they still hold, oldest first: [{'id', 'no', 'name', 'amount', 'at'}]."""
    if kind == RIDER:
        from shop.helpers import order_no
        rows = conn.execute('''SELECT id, ref, contact_name, rider_cash AS amount, paid_at AS at FROM orders
                               WHERE rider_id = ? AND rider_cash > 0 ORDER BY paid_at, id''', (person_id,)).fetchall()
        return [{'id': r['id'], 'no': order_no(dict(r)), 'name': r['contact_name'], 'amount': money(r['amount']), 'at': r['at']} for r in rows]
    from shop.services import booking_no
    rows = conn.execute('''SELECT id, contact_name, cash_to_confirm AS amount, done_at AS at FROM service_bookings
                           WHERE technician_id = ? AND cash_to_confirm > 0 ORDER BY done_at, id''', (person_id,)).fetchall()
    return [{'id': r['id'], 'no': booking_no(dict(r)), 'name': r['contact_name'], 'amount': money(r['amount']), 'at': r['at']} for r in rows]


def _lock(conn, kind, person_id):
    """Hold the person's row until the end, so two staff can't take the same cash off twice."""
    conn.execute(f'UPDATE {TABLES[kind]} SET id = id WHERE id = ?', (person_id,))


def _take_off(conn, kind, line, amount, staff_name):
    if kind == RIDER:
        conn.execute('UPDATE orders SET rider_cash = ? WHERE id = ?', (money(line['amount'] - amount), line['id']))
        return
    from shop import booking_actions, services as SV
    booking_actions.confirm_cash(conn, SV.load(conn, line['id']), staff_name, amount=amount)


def record(conn, kind, person_id, what, amount, note, staff_id, left):
    conn.execute(f'''INSERT INTO cash_handins ({kind}_id, kind, amount, left_after, note, staff_id) VALUES (?, ?, ?, ?, ?, ?)''',
                 (person_id, what, money(amount), money(left), note, staff_id))


def hand_in(conn, kind, person_id, amount, staff_id, staff_name, seen=None, note=None):
    """Staff counted the cash. Returns (amount, what they still hold)."""
    _lock(conn, kind, person_id)
    lines = cash_lines(conn, kind, person_id)
    held = money(sum(x['amount'] for x in lines))
    try:
        amount = typed_money(amount)
    except ValueError:
        raise TeamError('Enter the amount in shillings.')
    try:
        changed = seen not in (None, '') and abs(typed_money(seen) - held) > 0.004
    except ValueError:
        changed = False
    if changed:                    # a double press, another member of staff, or a delivery a moment ago
        raise TeamError(f'The cash changed since you opened this page: it is KSh {held:,.0f} now. Check it and try again.')
    if amount <= 0:
        raise TeamError('Enter an amount above 0.')
    if amount > held + 0.004:
        raise TeamError(f'They only have KSh {held:,.0f} to hand in.' if held else 'They have no cash to hand in.')
    rest = amount
    for line in lines:
        part = money(min(rest, line['amount']))
        if part <= 0:
            break
        _take_off(conn, kind, line, part, staff_name)
        rest = money(rest - part)
    left = money(held - amount)
    record(conn, kind, person_id, 'handin', amount, (note or '').strip()[:200] or None, staff_id, left)
    return amount, left


def not_with_them(conn, kind, person_id, job_id, reason, staff_id, staff_name, seen=None):
    """The owner corrects a job counted as cash by mistake (e.g. it was paid to the shop's M-Pesa). A rider's order stays paid;
    a technician's job goes back to "not paid yet". Returns the amount taken off."""
    reason = (reason or '').strip()[:160]
    if not reason:
        raise TeamError('Write why they do not have this money (e.g. "Paid to the shop by M-Pesa SLK4H7X2PQ").')
    _lock(conn, kind, person_id)
    lines = cash_lines(conn, kind, person_id)
    line = next((x for x in lines if x['id'] == job_id), None)
    if not line or (seen not in (None, '') and str(seen) != str(line['amount'])):
        raise TeamError('That cash was just changed. Please check the list again.')
    if kind == RIDER:
        conn.execute('UPDATE orders SET rider_cash = 0, rider_paid_by = ? WHERE id = ?', (CHECKED, job_id))
    else:
        from shop.services import add_event, refresh_payment
        # The booking page can confirm the same cash without this lock: only one of the two wins
        if conn.execute('UPDATE service_bookings SET cash_to_confirm = 0 WHERE id = ? AND cash_to_confirm > 0', (job_id,)).rowcount == 0:
            raise TeamError('That cash was just changed. Please check the list again.')
        refresh_payment(conn, job_id)
        add_event(conn, job_id, 'cash', f"KSh {line['amount']:,.0f} is not with the technician: {reason}", who=staff_name, staff_only=True)
    record(conn, kind, person_id, 'correction', line['amount'], f"{line['no']}: {reason}", staff_id,
           sum(x['amount'] for x in lines) - line['amount'])
    return line['amount']


def handins(conn, kind, person_id, limit=30):
    return [dict(r) for r in conn.execute(f'''SELECT h.kind, h.amount, h.left_after, h.note, h.created_at, u.username AS staff
                                              FROM cash_handins h LEFT JOIN users u ON u.id = h.staff_id
                                              WHERE h.{kind}_id = ? ORDER BY h.id DESC LIMIT ?''', (person_id, limit)).fetchall()]


# ---------------------------------------------------------------- jobs
def open_jobs(conn, kind, person_id):
    """What they still have to do. The caller adds the links (they read the database themselves)."""
    if kind == RIDER:
        from shop.delivery import failed_deliveries
        from shop.helpers import order_no
        from shop.order_money import to_collect
        tried = {r['id'] for r in failed_deliveries(conn)}
        rows = conn.execute('''SELECT id, ref, contact_name, delivery_zone, delivery_landmark, is_gift, total_amount, amount_paid, payment_status
                               FROM orders WHERE rider_id = ? AND status = ? ORDER BY id''', (person_id, S.SHIPPED)).fetchall()
        return [{'id': r['id'], 'no': order_no(dict(r)), 'title': r['contact_name'], 'where': r['delivery_zone'], 'collect': to_collect(r),
                 'note': 'Not delivered yet: the shop is calling them' if r['id'] in tried else None} for r in rows]
    from shop import services as SV
    marks = ','.join('?' * len(SV.VISIT))
    rows = [dict(r) for r in conn.execute(SV.BOOKING_SELECT + f''' WHERE b.technician_id = ? AND (b.status IN ({marks})
                OR (b.status IN (?, ?) AND b.cash_to_confirm = 0 AND b.payment_status IN ('unpaid', 'upfront_paid'))) ORDER BY b.day, b.slot, b.id''',
                                          (person_id, *SV.VISIT, SV.DONE, SV.DECLINED)).fetchall()]
    today, out = SV.today().isoformat(), []
    for b in rows:
        closed, left = b['status'] in (SV.DONE, SV.DECLINED), SV.balance(b)
        if closed and left <= 0:
            continue
        out.append({'id': b['id'], 'no': SV.booking_no(b), 'title': b['service_name'], 'where': b['zone_name'], 'collect': left, 'booking': b,
                    'after_quote': b['kind'] == SV.REPAIR and not closed and b['quote_status'] != 'accepted',
                    'when': SV.when_label(b, False), 'today': b['day'] == today,
                    'note': 'Finished, but not paid yet' if closed else 'This day has passed' if b['day'] < today else None})
    return out


def done_jobs(conn, kind, person_id):
    """Finished in the last DONE_DAYS days, newest first: [{'id', 'no', 'title', 'where', 'at'}]."""
    from shop.security import utc_minutes_ago
    since = utc_minutes_ago(DONE_DAYS * 24 * 60)
    if kind == RIDER:
        from shop.helpers import order_no
        rows = conn.execute('''SELECT o.id, o.ref, o.contact_name, o.delivery_zone, MAX(h.created_at) AS at FROM orders o
                               JOIN order_status_history h ON h.order_id = o.id AND h.status = ?
                               WHERE o.rider_id = ? AND o.status IN (?, ?) AND h.created_at >= ?
                               GROUP BY o.id, o.ref, o.contact_name, o.delivery_zone ORDER BY at DESC, o.id DESC''',
                            (S.DELIVERED, person_id, S.DELIVERED, S.REFUNDED, since)).fetchall()
        return [{'id': r['id'], 'no': order_no(dict(r)), 'title': r['contact_name'], 'where': r['delivery_zone'], 'at': r['at']} for r in rows]
    from shop import services as SV
    rows = conn.execute(SV.BOOKING_SELECT + ' WHERE b.technician_id = ? AND b.status = ? AND b.done_at >= ? ORDER BY b.done_at DESC, b.id DESC',
                        (person_id, SV.DONE, since)).fetchall()
    return [{'id': r['id'], 'no': SV.booking_no(dict(r)), 'title': r['service_name'], 'where': r['zone_name'], 'at': r['done_at']} for r in rows]
