"""Services: TV mounting, setup and repairs, booked for a day and time window and done at the customer's
home by a technician.

Two kinds of service
- fixed: the price is known up front (by TV size, plus an optional bracket from the shop). A small
  deposit holds the slot; it counts toward the total and the rest is paid after the job.
- repair: a call-out fee up front, then the technician checks the item and writes a quote. The call-out
  counts toward the repair. If the customer declines, the call-out pays for the check.

Payment rule
- With online M-Pesa on (payments.mpesa_enabled()), the deposit or call-out is paid by M-Pesa (or from
  the shop wallet) when booking. The slot is held for HOLD minutes while the prompt is answered.
- With M-Pesa off, nothing is paid up front: the booking waits for the shop to call and confirm, and the
  customer pays the technician (cash, or M-Pesa to the shop) after the job.
- Free to move or cancel until the cut-off hour (6 pm) the evening before. Cancelled in time: the money
  paid goes back to the shop wallet (a guest has no wallet: staff send it back by M-Pesa). Later, or
  once the technician is on the way: one more move is allowed, and the deposit or call-out is kept.

A booking's life (service_bookings.status)
    held -> requested -> confirmed -> on_way -> arrived -> done
    repairs, after arrived: quote written (quote_status check -> sent) -> accepted / declined;
    accepted with a part to order: part_ordered -> return_visit (pick a day) -> confirmed again;
    accepted for the workshop: workshop (collected, repairing, ready) -> done.
    cancelled and expired (the deposit prompt was never paid) end it.

Technicians have no login: each assignment makes a job link (like the rider link) that stops working
when the job moves to someone else. The job ends with the customer's 4-digit PIN, or staff confirm by phone.
"""
import json
import re
import secrets
from datetime import date, datetime, timedelta, timezone

from flask import current_app, session
from itsdangerous import BadSignature, SignatureExpired

from shop.extensions import token_serializer
from shop.helpers import SHOP_TZ, get_shop_settings, public_url

# ---------------------------------------------------------------- statuses
HELD, REQUESTED, CONFIRMED, ON_WAY, ARRIVED = 'held', 'requested', 'confirmed', 'on_way', 'arrived'
PART_ORDERED, RETURN_VISIT, WORKSHOP = 'part_ordered', 'return_visit', 'workshop'
DONE, DECLINED, CANCELLED, EXPIRED = 'done', 'declined', 'cancelled', 'expired'

OPEN = (HELD, REQUESTED, CONFIRMED, ON_WAY, ARRIVED, PART_ORDERED, RETURN_VISIT, WORKSHOP)
CLOSED = (DONE, DECLINED, CANCELLED, EXPIRED)
VISIT = (REQUESTED, CONFIRMED, ON_WAY, ARRIVED)          # a technician visit on `day` (counts toward the slot)

FIXED, REPAIR = 'fixed', 'repair'
KIND_LABELS = {FIXED: 'Install and set up', REPAIR: 'Repairs'}

STATUS_LABELS = {
    HELD: 'Waiting for payment', REQUESTED: 'Waiting for the shop to confirm', CONFIRMED: 'Confirmed',
    ON_WAY: 'Technician on the way', ARRIVED: 'Technician at your home', PART_ORDERED: 'Part ordered',
    RETURN_VISIT: 'Part arrived', WORKSHOP: 'At our workshop', DONE: 'Done', DECLINED: 'Quote declined',
    CANCELLED: 'Cancelled', EXPIRED: 'Not paid in time',
}
WORKSHOP_STEPS = [('collected', 'Collected'), ('repairing', 'Being repaired'), ('ready', 'Ready')]
QUOTE_WHERE = {'here': 'Here, today', 'part': 'Need a part', 'workshop': 'Workshop'}

# payment_status
UNPAID, UPFRONT_PAID, PAID, REFUND_DUE, REFUNDED = 'unpaid', 'upfront_paid', 'paid', 'refund_due', 'refunded'

PIN_LIFETIME_ATTEMPTS = 10
JOB_LINK_DAYS = 60
CUSTOMER_LINK_DAYS = 180
MAX_PHOTOS = 4
SESSION_KEY = 'service_bookings'          # bookings this browser may open (guests)

# Booking rules, kept in the settings table (Admin > Services > Booking rules)
RULE_DEFAULTS = {
    'svc_slots': '8-12, 12-16, 16-19',     # time windows (hours, 24 h clock)
    'svc_ahead_days': '14',                # book up to 2 weeks ahead
    'svc_fixed_upfront': 'none',           # fixed-price jobs: 'none' = pay after the job, 'deposit' = the service's deposit
    'svc_earliest_days': '1',              # from tomorrow
    'svc_cutoff_hour': '18',               # free move/cancel until 6 pm the day before
    'svc_closed_weekdays': '6',            # Monday 0 ... Sunday 6
    'svc_closed_dates': '',                # 2026-12-25, 2026-12-26
    'svc_hold_minutes': '10',              # slot held while the M-Pesa prompt is answered
    'svc_quote_limit': '20000',            # quotes above this are checked by the shop first (0 = never)
    'svc_guarantee_days': '30',
}
WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']


class BookingError(Exception):
    """A booking problem with a message that is safe to show (customer, technician or staff)."""


def money(x):
    return round(float(x or 0), 2)


def jobs_today(conn):
    """For the dashboard: None when services aren't in use, else today's visits, done, and what needs staff."""
    if not conn.execute('SELECT 1 FROM services WHERE is_active = 1 UNION SELECT 1 FROM service_bookings').fetchone():
        return None
    day = today().isoformat()
    marks = ','.join('?' * len(VISIT))
    visits = conn.execute(f'SELECT COUNT(*) FROM service_bookings WHERE day = ? AND status IN ({marks})', (day, *VISIT)).fetchone()[0]
    done = conn.execute("SELECT COUNT(*) FROM service_bookings WHERE day = ? AND status = 'done'", (day,)).fetchone()[0]
    return {'visits': visits or 0, 'done': done or 0, 'needs': needs_you_count(conn)}


def booking_no(booking):
    """How everyone sees a booking: S-1051."""
    booking_id = booking['id'] if hasattr(booking, 'keys') or isinstance(booking, dict) else booking
    return f'S-{1000 + int(booking_id)}'


def booking_id_from_no(text):
    m = re.fullmatch(r'\s*[sS]-?(\d+)\s*', text or '')
    return int(m.group(1)) - 1000 if m and int(m.group(1)) > 1000 else None


# ---------------------------------------------------------------- time
def now_local():
    return datetime.now(timezone.utc).astimezone(SHOP_TZ)


def today():
    return now_local().date()


def utc_text(dt):
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def parse_day(text):
    try:
        return date.fromisoformat(str(text)[:10])
    except (TypeError, ValueError):
        return None


def day_label(day, long=False):
    """Thu 17 Dec (or Today, Tue 15 Dec)."""
    d = parse_day(day) if not isinstance(day, date) else day
    if not d:
        return ''
    text = f"{WEEKDAYS[d.weekday()]} {d.day} {d.strftime('%b')}"
    if long:
        if d == today():
            return f'Today, {text}'
        if d == today() + timedelta(days=1):
            return f'Tomorrow, {text}'
    return text


def _hour(h):
    if h == 12:
        return '12'
    if h == 0 or h == 24:
        return 'midnight'
    return f'{h} am' if h < 12 else f'{h - 12} pm'


def slot_hours(key):
    m = re.fullmatch(r'(\d{1,2})-(\d{1,2})', key or '')
    return (int(m.group(1)), int(m.group(2))) if m else None


def slot_label(key, with_name=True):
    """'12-16' -> 'Afternoon, 12 to 4 pm'."""
    hours = slot_hours(key)
    if not hours:
        return key or ''
    a, b = hours
    if b <= 12:
        times = f'{a} am to {_hour(b)}'           # 8 am to 12
    elif a < 12:
        times = f'{a} am to {b - 12} pm'
    elif a == 12:
        times = f'12 to {b - 12} pm'              # 12 to 4 pm
    else:
        times = f'{a - 12} to {b - 12} pm'        # 4 to 7 pm
    name = 'Morning' if a < 12 else ('Afternoon' if a < 16 else 'Evening')
    return f'{name}, {times}' if with_name else times


def slot_name(key):
    hours = slot_hours(key)
    if not hours:
        return key or ''
    return 'Morning' if hours[0] < 12 else ('Afternoon' if hours[0] < 16 else 'Evening')


def when_label(b, long=True):
    """Thu 17 Dec, 12 to 4 pm."""
    return f"{day_label(b['day'], long)}, {slot_label(b['slot'], with_name=False)}"


# ---------------------------------------------------------------- booking rules
def _int(value, default, lo=0, hi=10**9):
    try:
        return max(lo, min(hi, int(str(value).strip())))
    except (TypeError, ValueError):
        return default


def parse_slots(text):
    """'8-12, 12-16, 16-19' -> ['8-12', '12-16', '16-19'] (or None if it doesn't read)."""
    out = []
    for part in re.split(r'[,;\s]+', text or ''):
        if not part:
            continue
        m = re.fullmatch(r'(\d{1,2})(?::00)?-(\d{1,2})(?::00)?', part)
        if not m or not (0 <= int(m.group(1)) < int(m.group(2)) <= 23):
            return None
        out.append(f'{int(m.group(1))}-{int(m.group(2))}')
    return out or None


def parse_dates(text):
    out = []
    for part in re.split(r'[,;\s]+', text or ''):
        if part:
            d = parse_day(part)
            if not d:
                return None
            out.append(d)
    return out


def rules(settings=None):
    s = {**RULE_DEFAULTS, **{k: v for k, v in (settings or get_shop_settings()).items() if k in RULE_DEFAULTS and v not in (None, '')}}
    weekdays = {int(x) for x in re.findall(r'\d', s['svc_closed_weekdays']) if int(x) < 7}
    return {
        'slots': parse_slots(s['svc_slots']) or parse_slots(RULE_DEFAULTS['svc_slots']),
        'ahead_days': _int(s['svc_ahead_days'], 14, 1, 120),
        'fixed_deposit': s['svc_fixed_upfront'] == 'deposit',
        'earliest_days': _int(s['svc_earliest_days'], 1, 0, 14),
        'cutoff_hour': _int(s['svc_cutoff_hour'], 18, 0, 23),
        'cutoff_label': _hour(_int(s['svc_cutoff_hour'], 18, 0, 23)),
        'closed_weekdays': weekdays,
        'closed_dates': set(parse_dates(s['svc_closed_dates']) or []),
        'hold_minutes': _int(s['svc_hold_minutes'], 10, 2, 60),
        'quote_limit': _int(s['svc_quote_limit'], 20000, 0),
        'guarantee_days': _int(s['svc_guarantee_days'], 30, 0, 365),
        'raw': s,
    }


def closed_text(r):
    parts = []
    if r['closed_weekdays']:
        parts.append(', '.join(['Mondays', 'Tuesdays', 'Wednesdays', 'Thursdays', 'Fridays', 'Saturdays', 'Sundays'][w]
                               for w in sorted(r['closed_weekdays'])) + ' closed')
    upcoming = sorted(d for d in r['closed_dates'] if d >= today())
    if upcoming:
        parts.append(', '.join(day_label(d) for d in upcoming[:4]) + ' closed')
    return ' · '.join(parts)


def is_closed(d, r):
    return d.weekday() in r['closed_weekdays'] or d in r['closed_dates']


def first_day(r):
    return today() + timedelta(days=r['earliest_days'])


def last_day(r):
    return today() + timedelta(days=r['ahead_days'])


def free_change_until(b, r=None):
    """Local time until which moving or cancelling is free: the cut-off hour on the day before."""
    r = r or rules()
    d = parse_day(b['day'])
    return datetime.combine(d - timedelta(days=1), datetime.min.time()).replace(hour=r['cutoff_hour'], tzinfo=SHOP_TZ)


def free_change_label(b, r=None):
    """6 pm Wed 16 Dec."""
    r = r or rules()
    until = free_change_until(b, r)
    return f"{_hour(until.hour)} {day_label(until.date())}"


def change_is_free(b, r=None):
    """Free to move or cancel: before the cut-off, and never again once a late move has used up the free time."""
    return (b['status'] in (HELD, REQUESTED, CONFIRMED, RETURN_VISIT) and not b['moves']
            and now_local() < free_change_until(b, r))


# ---------------------------------------------------------------- catalogue
def service_options(service):
    """Size options [{'label', 'price'}] for a fixed-price service (empty for one price)."""
    try:
        opts = json.loads(service['options'] or '[]')
    except (TypeError, ValueError):
        return []
    return [{'label': str(o.get('label', ''))[:40], 'price': money(o.get('price'))} for o in opts if o.get('label')]


def from_price(service):
    opts = service_options(service)
    return min(o['price'] for o in opts) if opts else money(service['price'])


def needs_price(service):
    """A fixed-price service with no price yet. Customers never see it: they could book the job for KSh 0."""
    return service['kind'] == FIXED and from_price(service) <= 0


def list_services(conn, active_only=True):
    sql = 'SELECT * FROM services' + (' WHERE is_active = 1' if active_only else '') + ' ORDER BY sort_order, id'
    items = [dict(r) for r in conn.execute(sql).fetchall()]
    return [s for s in items if not needs_price(s)] if active_only else items


def get_service(conn, slug_or_id, active_only=True):
    col = 'id' if isinstance(slug_or_id, int) else 'slug'
    row = conn.execute(f'SELECT * FROM services WHERE {col} = ?' + (' AND is_active = 1' if active_only else ''),
                       (slug_or_id,)).fetchone()
    if not row or (active_only and needs_price(row)):
        return None
    return dict(row)


def addon_product(conn, service):
    """The add-on product (a wall bracket) if it's on sale and in stock."""
    if not service.get('addon_product_id'):
        return None
    row = conn.execute("SELECT id, name, price, stock FROM products WHERE id = ? AND COALESCE(status, 'active') = 'active'",
                       (service['addon_product_id'],)).fetchone()
    return dict(row) if row and (row['stock'] or 0) > 0 else None


def service_zones(conn):
    """Delivery areas (not pickup points), with whether technicians go there and the travel fee."""
    return [dict(r) for r in conn.execute("""SELECT id, name, details, fee, travel_fee, services_cover, is_active FROM delivery_zones
                                             WHERE kind = 'delivery' AND is_active = 1 ORDER BY sort_order, id""").fetchall()]


def covered_names(zones):
    return [z['name'] for z in zones if z['services_cover']]


def matches_product(service, product_name):
    words = [w.strip().lower() for w in (service.get('match_words') or '').split(',') if w.strip()]
    name = f' {(product_name or "").lower()} '
    return any(re.search(r'(?<![a-z])' + re.escape(w) + r'(?![a-z])', name) for w in words)


def guess_option(service, product_name):
    """Pick the TV size option from a product name like 'Vitron 55" Smart TV'."""
    m = re.search(r'(\d{2,3})\s*(?:"|”|inch|in\b|-inch)', product_name or '', re.I)
    if not m:
        return None
    size = int(m.group(1))
    for o in service_options(service):
        nums = [int(n) for n in re.findall(r'\d{2,3}', o['label'])]
        low = o['label'].lower()
        if len(nums) >= 2 and nums[0] <= size <= nums[1]:
            return o['label']
        if len(nums) == 1 and (('up to' in low and size <= nums[0]) or ('up to' not in low and ('up' in low or '+' in low or 'over' in low) and size >= nums[0])):
            return o['label']
    return None


# ---------------------------------------------------------------- availability
def _hold_cutoff():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def taken(conn, service_id, first, last, exclude_id=None):
    """{(day, slot): bookings} counting toward each slot (held slots only until their hold ends)."""
    rows = conn.execute(f'''SELECT day, slot, COUNT(*) AS n FROM service_bookings
                            WHERE service_id = ? AND day >= ? AND day <= ? AND id != ?
                              AND (status IN ({','.join('?' * len(VISIT))}) OR (status = ? AND hold_until > ?))
                            GROUP BY day, slot''',
                        (service_id, first.isoformat(), last.isoformat(), exclude_id or 0, *VISIT, HELD, _hold_cutoff())).fetchall()
    return {(r['day'], r['slot']): r['n'] for r in rows}


def availability(conn, service, r=None, exclude_id=None):
    """Every day from the earliest booking day to the last: {'YYYY-MM-DD': {'closed', 'label', 'slots': [...]}}."""
    r = r or rules()
    first, last = first_day(r), last_day(r)
    used = taken(conn, service['id'], first, last, exclude_id)
    cap = max(1, int(service.get('jobs_per_slot') or 1))
    out = {}
    d = first
    while d <= last:
        key = d.isoformat()
        closed = is_closed(d, r)
        slots = [{'key': s, 'label': slot_label(s), 'left': 0 if closed else max(0, cap - used.get((key, s), 0))} for s in r['slots']]
        out[key] = {'closed': closed, 'label': day_label(d), 'weekday': WEEKDAYS[d.weekday()], 'day': d.day,
                    'full': closed or not any(s['left'] for s in slots), 'slots': slots}
        d += timedelta(days=1)
    return out


def first_free_days(avail, n=4):
    return [k for k, v in avail.items() if not v['full']][:n]


def calendar_months(avail):
    """Month grids for the date picker: [{'title': 'December 2026', 'weeks': [[cell|None x7], ...]}]."""
    if not avail:
        return []
    days = sorted(avail)
    first, last = parse_day(days[0]), parse_day(days[-1])
    months, cur = [], first.replace(day=1)
    while cur <= last:
        nxt = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
        cells = [None] * cur.weekday()
        d = cur
        while d < nxt:
            key = d.isoformat()
            info = avail.get(key)
            cells.append({'key': key, 'day': d.day, 'state': 'off' if not info else ('full' if info['full'] else 'free'),
                          'label': day_label(d)})
            d += timedelta(days=1)
        while len(cells) % 7:
            cells.append(None)
        months.append({'title': cur.strftime('%B %Y'), 'weeks': [cells[i:i + 7] for i in range(0, len(cells), 7)]})
        cur = nxt
    return months


def lock_slot(conn, service_id, day, slot):
    """Only one booking at a time takes the last place in a slot (PostgreSQL: a lock for this slot until
    the transaction ends; SQLite: the insert that follows holds the database's write lock)."""
    if conn.dialect == 'postgres':
        conn.execute('SELECT pg_advisory_xact_lock(?, ?)', (7262035, hash((service_id, day, slot)) & 0x7FFFFFFF))


def check_slot(conn, service, day, slot, r=None, exclude_id=None):
    """Raises BookingError unless the slot can be booked."""
    r = r or rules()
    d = parse_day(day)
    if not d or slot not in r['slots']:
        raise BookingError('Pick a day and a time.')
    if d < first_day(r) or d > last_day(r):
        raise BookingError(f"You can book from {day_label(first_day(r))} up to {day_label(last_day(r))}. For sooner, ask on WhatsApp.")
    if is_closed(d, r):
        raise BookingError(f"We're closed on {day_label(d)}. Pick another day.")
    used = taken(conn, service['id'], d, d, exclude_id).get((d.isoformat(), slot), 0)
    if used >= max(1, int(service.get('jobs_per_slot') or 1)):
        raise BookingError(f"{day_label(d)}, {slot_label(slot, False)} was just taken. Pick another time.")


# ---------------------------------------------------------------- money
def total_price(b):
    """What the whole job costs, or None while a repair has no accepted quote."""
    if b['kind'] == FIXED:
        return money((b['option_price'] or 0) + (b['addon_price'] or 0) + (b['travel_fee'] or 0))
    if b['quote_status'] == 'accepted':
        return money((b['quote_total'] or 0) + (b['travel_fee'] or 0))
    if b['status'] == DECLINED:
        return money(b['upfront_due'])          # the call-out paid for the check
    return None


def balance(b):
    """Still to pay (after the job). Repairs before a quote: 0."""
    total = total_price(b)
    if total is None:
        return 0.0
    return money(max(0, total - (b['amount_paid'] or 0)))


def upfront_for(service, r=None):
    """What a new booking asks for up front: a repair's call-out fee; for fixed-price jobs the deposit only
    when the shop's rule says so (by default nothing, the customer pays after the job)."""
    r = r or rules()
    if service['kind'] == REPAIR or r['fixed_deposit']:
        return money(service['upfront'])
    return 0.0


def upfront_left(b):
    return money(max(0, (b['upfront_due'] or 0) - (b['amount_paid'] or 0)))


def refresh_payment(conn, booking_id):
    b = load(conn, booking_id)
    total = total_price(b)
    paid = money(b['amount_paid'])
    if b['refund_due'] and b['refund_due'] > 0:
        status = REFUND_DUE
    elif b['refunded_amount'] and paid - (b['refunded_amount'] or 0) <= 0.5:
        status = REFUNDED
    elif total is not None and paid + 0.5 >= total and (total > 0 or paid > 0):
        status = PAID
    elif paid > 0:
        status = UPFRONT_PAID
    else:
        status = UNPAID
    conn.execute('UPDATE service_bookings SET payment_status = ? WHERE id = ?', (status, booking_id))
    return status


def payment_label(b):
    """For staff: Deposit paid, Call-out paid, Paid, Paid with order, Refund due..."""
    if b['payment_status'] == REFUND_DUE:
        return f"Refund due {money(b['refund_due']):,.0f}"
    if b['payment_status'] == REFUNDED:
        return 'Refunded'
    if b['payment_status'] == PAID:
        return 'Paid with the order' if b['upfront_method'] == 'order' else 'Paid'
    if b['payment_status'] == UPFRONT_PAID:
        return 'Call-out paid' if b['kind'] == REPAIR else 'Deposit paid'
    if b['upfront_method'] == 'none':
        return 'Pay after the job'
    return 'Not paid'


def upfront_word(b_or_service):
    return 'call-out fee' if b_or_service['kind'] == REPAIR else 'deposit'


# ---------------------------------------------------------------- reading bookings
BOOKING_SELECT = '''SELECT b.*, s.name AS service_name, s.kind, s.slug AS service_slug, s.duration_minutes,
                           t.name AS technician_name, t.phone AS technician_phone,
                           u.email, u.username, COALESCE(u.is_guest, 0) AS is_guest
                    FROM service_bookings b JOIN services s ON s.id = b.service_id
                    JOIN users u ON u.id = b.user_id
                    LEFT JOIN technicians t ON t.id = b.technician_id'''


def load_by_id(booking_id):
    from shop.db import get_db_connection
    with get_db_connection() as conn:
        return load(conn, booking_id)


def load(conn, booking_id):
    row = conn.execute(BOOKING_SELECT + ' WHERE b.id = ?', (booking_id,)).fetchone()
    if not row:
        return None
    b = dict(row)
    b['no'] = booking_no(b)
    return b


def events(conn, booking_id, staff=False):
    sql = 'SELECT * FROM booking_events WHERE booking_id = ?' + ('' if staff else ' AND staff_only = 0') + ' ORDER BY id'
    return [dict(r) for r in conn.execute(sql, (booking_id,)).fetchall()]


def quote_lines(conn, booking_id):
    return [dict(r) for r in conn.execute('SELECT * FROM booking_quote_lines WHERE booking_id = ? ORDER BY sort_order, id',
                                          (booking_id,)).fetchall()]


def photos(conn, booking_id):
    return [dict(r) for r in conn.execute('SELECT id, who FROM booking_photos WHERE booking_id = ? ORDER BY id', (booking_id,)).fetchall()]


def add_event(conn, booking_id, kind, note=None, who=None, staff_only=False):
    conn.execute('INSERT INTO booking_events (booking_id, kind, note, who, staff_only) VALUES (?, ?, ?, ?, ?)',
                 (booking_id, kind, (note or '')[:500] or None, (who or '')[:80] or None, 1 if staff_only else 0))


def customer_status(b):
    """The headline the customer sees."""
    if b['status'] == ARRIVED and b['kind'] == REPAIR:
        if b['quote_status'] == 'sent':
            return 'Quote ready'
        if b['quote_status'] == 'check':
            return 'Quote being checked'
        if b['quote_status'] == 'accepted':
            return 'Being repaired'
    if b['status'] == REQUESTED and b['upfront_method'] != 'none' and b['amount_paid']:
        return 'Booked, the shop will confirm'
    if b['status'] == CONFIRMED and b['return_visit']:
        return 'Return visit booked'
    if b['status'] == WORKSHOP:
        step = dict(WORKSHOP_STEPS).get(b['workshop_step'] or 'collected')
        return f'At our workshop: {step.lower()}'
    return STATUS_LABELS.get(b['status'], b['status'])


def staff_status(b):
    if b['status'] == ARRIVED and b['kind'] == REPAIR:
        return {'sent': 'Quote sent, waiting for customer', 'check': 'Quote over the limit: check it',
                'accepted': 'Quote accepted, repairing', 'draft': 'Technician writing the quote'}.get(b['quote_status'] or '', 'Technician arrived')
    if b['status'] == REQUESTED:
        return 'New request: confirm and assign'
    if b['status'] == ON_WAY:
        return 'Technician on the way'
    if b['status'] == ARRIVED:
        return 'Technician arrived'
    return customer_status(b)


def guarantee_until(b, r=None):
    """The last Nairobi day a problem can be reported for a done job, or None (not done / no guarantee)."""
    r = r or rules()
    done = to_local_date(b.get('done_at')) if b.get('status') == DONE else None
    return done + timedelta(days=r['guarantee_days']) if done and r['guarantee_days'] else None


def can_report_problem(b, r=None):
    until = guarantee_until(b, r)
    return bool(until and today() <= until and b.get('problem_status') not in ('open', 'revisit'))


def to_local_date(value):
    from shop.helpers import to_local
    local = to_local(value)
    return local.date() if local else None


def next_step(b):
    """The staff "Next step" for a booking, or None when it's on track (not waiting on staff)."""
    if b.get('problem_status') == 'open':
        return 'Problem reported'
    if b['status'] == REQUESTED:
        return 'Confirm and assign'
    if b.get('staff_call') and b['status'] not in CLOSED:
        return 'Call to confirm done' if b['staff_call'] == 'No PIN' else 'Call the customer'
    if b['quote_status'] == 'check' and b['status'] == ARRIVED:
        return 'Check the quote'
    if b['status'] == RETURN_VISIT:
        return 'Book return visit'
    if (b['cash_to_confirm'] or 0) > 0:
        return 'Confirm cash'
    if b['status'] in (DONE, DECLINED) and balance(b) > 0:
        return 'Collect the money'
    if b['status'] == PART_ORDERED and b['part_expected'] and b['part_expected'] <= today().isoformat():
        return 'Part arrived?'
    if b['status'] in (DONE, DECLINED, CANCELLED) and (b['refund_due'] or 0) > 0:
        return 'Send refund'
    if b['status'] == WORKSHOP and b['workshop_step'] == 'ready':
        return 'Return the item'
    return None


def customer_steps(b, evs):
    """The progress list on the customer's booking page: [{'label', 'note', 'state': done|current|todo}]."""
    by_kind = {}
    for e in evs:
        if e['kind'] == 'moved' and not b['quote_status']:       # another visit: they come again
            by_kind.pop('on_way', None)
            by_kind.pop('arrived', None)
        by_kind.setdefault(e['kind'], e)

    def when(kind):
        e = by_kind.get(kind)
        return localtime(e['created_at']) if e else None

    steps = [('Booked', when('booked'))]
    paid_ev = by_kind.get('paid')
    if paid_ev:
        steps[0] = ('Booked', f"{paid_ev['note'] or 'Paid'} · {localtime(paid_ev['created_at'])}")
    confirmed = by_kind.get('confirmed')
    steps.append(('Confirmed', (f"{b['technician_name'] or 'Technician'} assigned · {localtime(confirmed['created_at'])}") if confirmed
                  else 'Usually within 2 working hours'))
    if b['kind'] == REPAIR:
        steps.append(('Arrived and checked', when('arrived')))
        quote_note = {'sent': 'Waiting for you', 'check': 'The shop is checking it', 'accepted': when('quote_accepted'),
                      'declined': 'Declined'}.get(b['quote_status'] or '')
        steps.append(('Quote', quote_note))
        if b['quote_where'] == 'part' or b['status'] in (PART_ORDERED, RETURN_VISIT) or b['return_visit']:
            steps.append(('Part ordered', f"Expected {day_label(b['part_expected'])}" if b['part_expected'] else when('part_ordered')))
            steps.append(('Part arrived', when('part_arrived')))
            steps.append(('Return visit', when_label(b) if b['return_visit'] else 'Waiting for you to pick a day'))
        if b['quote_where'] == 'workshop' or b['status'] == WORKSHOP:
            for key, label in WORKSHOP_STEPS:
                steps.append((label, when('workshop_' + key)))
        steps.append(('Repaired and paid', when('done')))
    else:
        steps.append(('Technician on the way', when('on_way')))
        steps.append(('Job done', when('done')))
    # How far along: the first step without a note of its own is "current"
    out, current_found = [], False
    done_count = len(steps) if b['status'] == DONE else None
    for i, (label, note) in enumerate(steps):
        if done_count is not None:
            state = 'done'
        elif b['status'] in (CANCELLED, EXPIRED, DECLINED):
            state = 'done' if note and i < 2 else 'todo'
        else:
            has = bool(note) and not (isinstance(note, str) and note.startswith(('Waiting', 'Usually', 'The shop is')))
            if has and not current_found:
                state = 'done'
            elif not current_found:
                state, current_found = 'current', True
            else:
                state = 'todo'
        out.append({'label': label, 'note': note, 'state': state})
    return out


def localtime(value):
    from shop.helpers import to_local
    local = to_local(value)
    if not local:
        return ''
    d = local.date()
    t = local.strftime('%I:%M %p').lstrip('0').lower()
    if d == today():
        return f'Today, {t}'
    return f'{day_label(d)}, {t}'


# ---------------------------------------------------------------- access: customer and technician links
def customer_token(booking_id):
    return token_serializer().dumps({'b': int(booking_id)}, salt='booking-link')


def booking_from_customer_token(token):
    try:
        return int(token_serializer().loads(token, salt='booking-link', max_age=CUSTOMER_LINK_DAYS * 86400)['b'])
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        return None


def with_links(job):
    """Run a background job so its messages can build links (cron has no request; see shop/reminders.py)."""
    from functools import wraps
    from flask import has_request_context

    @wraps(job)
    def run(*args, **kwargs):
        if has_request_context():
            return job(*args, **kwargs)
        with current_app.test_request_context('/', base_url=current_app.config.get('PUBLIC_URL') or 'http://localhost'):
            return job(*args, **kwargs)
    return run


def customer_url(booking_id):
    return public_url('services.booking_link', token=customer_token(booking_id))


def remember(booking_id):
    ids = [i for i in session_ids() if i != booking_id] + [int(booking_id)]
    session[SESSION_KEY] = ids[-20:]
    session.modified = True


def session_ids():
    out = []
    for v in session.get(SESSION_KEY) or []:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            pass
    return out


def job_token(b):
    return token_serializer().dumps({'b': b['id'], 't': b['technician_id'], 'v': b['link_version']}, salt='job-link')


def job_url(b):
    return public_url('services.job_page', token=job_token(b))


def booking_from_job_token(conn, token):
    """The booking for a technician's link, or None if the link is invalid, too old, or the job moved on."""
    try:
        data = token_serializer().loads(token, salt='job-link', max_age=JOB_LINK_DAYS * 86400)
        booking_id, tech, version = int(data['b']), int(data['t']), int(data['v'])
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        return None
    b = load(conn, booking_id)
    if not b or b['technician_id'] != tech or b['link_version'] != version:
        return None
    return b


def new_pin():
    return f'{secrets.randbelow(10000):04d}'


# ---------------------------------------------------------------- technicians
def technicians(conn, active_only=False):
    sql = 'SELECT * FROM technicians' + (' WHERE is_active = 1' if active_only else '') + ' ORDER BY is_active DESC, name'
    out = []
    for r in conn.execute(sql).fetchall():
        t = dict(r)
        t['service_list'] = [int(x) for x in (t['service_ids'] or '').split(',') if x.strip().isdigit()]
        t['zone_list'] = [int(x) for x in (t['zone_ids'] or '').split(',') if x.strip().isdigit()]
        t['off_today'] = t['off_day'] == today().isoformat()
        out.append(t)
    return out


def suits(tech, b):
    """Can this technician do this job (service and area)?"""
    return (b['service_id'] in tech['service_list']) and (not tech['zone_list'] or b['zone_id'] in tech['zone_list'])


# ---------------------------------------------------------------- messages
def _sms(phone, text):
    from shop import outbox
    from shop.notifications import sms_enabled
    if sms_enabled() and phone:
        return outbox.queue('sms', phone, text[:459], send_now=False)
    return None


def tell_customer(b, text, subject=None):
    """SMS (and email for account holders) to the customer, through the outbox."""
    from shop import outbox
    from shop.helpers import SITE_NAME
    from shop.notifications import mail_configured
    try:
        ids = [_sms(b['contact_phone'], f'{SITE_NAME}: {text}')]
        if mail_configured() and b.get('email') and not b.get('is_guest'):
            ids.append(outbox.queue('email', b['email'], f"{text}\n\nYour booking: {customer_url(b['id'])}",
                                    subject=subject or f"Booking {booking_no(b)} - {SITE_NAME}", send_now=False))
        outbox.send_soon(ids)
    except Exception as e:      # a message problem never stops the booking itself
        current_app.logger.exception(f"Could not message the customer of booking {b['id']}: {e}")


def tell_technician(b, text):
    from shop import outbox
    from shop.helpers import SITE_NAME
    try:
        if b.get('technician_phone'):
            outbox.send_soon([_sms(b['technician_phone'], f'{SITE_NAME}: {text}')])
    except Exception as e:
        current_app.logger.exception(f"Could not message the technician of booking {b['id']}: {e}")


def staff_reachable():
    """Is there an alert phone or email, so staff see a message without opening the admin pages?"""
    from shop import alerts
    from shop.helpers import get_shop_settings
    on = alerts.channels(get_shop_settings())
    return bool(on['sms'] or on['whatsapp'] or on['email'])


def tell_staff(b, headline):
    from shop import alerts
    from shop.helpers import SITE_NAME
    try:
        alerts.deliver(f"{headline} - {booking_no(b)}",
                       f"{SITE_NAME}: {headline}. {booking_no(b)} {b['service_name']}, {b['contact_name']}, "
                       f"{b.get('zone_name') or ''}, {when_label(b, False)}.")
    except Exception as e:
        current_app.logger.exception(f"Could not alert staff about booking {b['id']}: {e}")


def whatsapp_number(phone):
    digits = re.sub(r'\D', '', phone or '')
    return '254' + digits[1:] if digits.startswith('0') else digits


def mask_phone(phone):
    digits = re.sub(r'\D', '', phone or '')
    if digits.startswith('254'):
        digits = '0' + digits[3:]
    return f'{digits[:4]} *** {digits[-3:]}' if len(digits) >= 8 else phone


def short_name(name):
    """Grace Wanjiru -> Grace W."""
    parts = (name or '').split()
    return f'{parts[0]} {parts[-1][0]}.' if len(parts) > 1 else (name or '')


# ---------------------------------------------------------------- admin badge
def needs_you_count(conn):
    rows = conn.execute(f'''SELECT b.*, s.kind FROM service_bookings b JOIN services s ON s.id = b.service_id
                            WHERE b.status IN ({','.join('?' * len(OPEN))}) OR b.cash_to_confirm > 0 OR b.refund_due > 0
                               OR b.problem_status = 'open'
                               OR (b.status IN ('done', 'declined') AND b.payment_status IN ('unpaid', 'upfront_paid'))''',
                        OPEN).fetchall()
    return sum(1 for r in rows if next_step(dict(r)))


def technician_ratings(conn):
    """{technician_id: (average stars, how many ratings)}."""
    rows = conn.execute('SELECT technician_id, AVG(rating), COUNT(*) FROM service_bookings '
                        'WHERE rating IS NOT NULL AND technician_id IS NOT NULL GROUP BY technician_id').fetchall()
    return {r[0]: (round(float(r[1]), 1), r[2]) for r in rows}
