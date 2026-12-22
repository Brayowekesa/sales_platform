"""What happens to a service booking: booking, confirming and assigning, moving, cancelling, the
technician's steps, repair quotes, finishing with the customer's PIN, and the staff actions.

Each function changes the database inside the caller's transaction and returns what to tell people;
the caller commits first and then calls the matching *_messages function, so no message goes out for a
change that didn't happen.
"""
import re
import secrets
from datetime import timedelta

from shop import booking_payments as BP, services as SV
from shop.services import BookingError, add_event, when_label


def _set(conn, booking_id, **cols):
    keys = ', '.join(f'{k} = ?' for k in cols)
    conn.execute(f'UPDATE service_bookings SET {keys} WHERE id = ?', (*cols.values(), booking_id))


def _move_status(conn, b, new, allowed, **cols):
    """Change status only if it's still one of `allowed` (two taps or two staff at once: one wins)."""
    keys = ''.join(f', {k} = ?' for k in cols)
    cur = conn.execute(f"UPDATE service_bookings SET status = ?{keys} WHERE id = ? AND status IN ({','.join('?' * len(allowed))})",
                       (new, *cols.values(), b['id'], *allowed))
    if cur.rowcount == 0:
        raise BookingError('This booking was just changed. Please reload the page.')


# ---------------------------------------------------------------- booking
def create(conn, service, d, r=None):
    """Save a new booking from checked form values `d`. Returns its id.
    d['pay']: deposit (M-Pesa), all (M-Pesa, full price), wallet, none (pay after), staff, or order (bought and
    paid with a delivered order: shop/order_services.py)."""
    r = r or SV.rules()
    SV.lock_slot(conn, service['id'], d['day'], d['slot'])
    SV.check_slot(conn, service, d['day'], d['slot'], r)
    pay = d['pay']
    total = None
    if service['kind'] == SV.FIXED:
        total = SV.money(d['option_price'] + d['addon_price'] + d['travel_fee'])
    upfront = 0.0
    if pay in ('deposit', 'wallet'):
        upfront = SV.upfront_for(service, r)
        if total is not None:
            upfront = min(upfront, total)
    elif pay == 'all':
        upfront = total if total is not None else SV.upfront_for(service, r)
    # Nothing paid now: a repair's call-out fee is still due at the visit (it covers the check if the quote is declined)
    due = SV.money(service['upfront']) if service['kind'] == SV.REPAIR and pay in ('none', 'staff') else upfront
    held = pay in ('deposit', 'all') and upfront > 0
    hold_until = SV.utc_text(SV.now_local() + timedelta(minutes=r['hold_minutes'])) if held else None
    method = {'deposit': 'mpesa', 'all': 'mpesa', 'wallet': 'wallet', 'none': 'none', 'staff': 'staff', 'order': 'order'}[pay]
    if not upfront and method in ('mpesa', 'wallet'):
        method = 'none'
    booking_id = conn.execute('''INSERT INTO service_bookings (user_id, service_id, order_id, option_label, option_price, addon_label,
            addon_price, travel_fee, item, problem, customer_note, contact_name, contact_phone, zone_id, zone_name, address, landmark,
            lat, lng, day, slot, status, hold_until, upfront_due, pay_all, upfront_method, checkout_token)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                              (d['user_id'], service['id'], d.get('order_id'), d.get('option_label'), d['option_price'],
                               d.get('addon_label'), d['addon_price'], d['travel_fee'], d.get('item'), d.get('problem'),
                               d.get('customer_note'), d['contact_name'], d['contact_phone'], d['zone_id'], d['zone_name'],
                               d.get('address'), d.get('landmark'), d.get('lat'), d.get('lng'), d['day'], d['slot'],
                               SV.HELD if held else SV.REQUESTED, hold_until, due, 1 if pay == 'all' else 0, method,
                               d.get('token'))).lastrowid
    who = d.get('booked_by') or 'customer'
    add_event(conn, booking_id, 'booked', {'staff': 'Booked by phone with the shop', 'order': 'Bought with the order; booked after delivery'}
              .get(pay, 'Booked online'), who=who)
    if pay == 'order' and total:            # the order's payment covered it (never counted again as service income)
        conn.execute('UPDATE service_bookings SET amount_paid = ? WHERE id = ?', (total, booking_id))
    b = SV.load(conn, booking_id)
    if pay == 'wallet' and upfront:
        BP.pay_from_wallet(conn, b, upfront)
        add_event(conn, booking_id, 'paid', f"{SV.upfront_word(b).capitalize()} KSh {upfront:,.0f} paid from the shop wallet")
    SV.refresh_payment(conn, booking_id)
    return booking_id


def order_booked_messages(b):
    SV.tell_customer(b, f"Your order is delivered. Installation {b['no']} ({b['service_name']}) is booked for {when_label(b, False)}. "
                        f"We'll confirm your technician. Change the day for free here: {SV.customer_url(b['id'])}",
                     subject=f"Installation {b['no']} booked")
    SV.tell_staff(b, 'Installation booked from a delivered order')


def booked_messages(b):
    pay = ''
    if b['upfront_method'] == 'none':
        pay = " We'll call you to confirm before the day. Pay after the job."
    SV.tell_customer(b, f"We have your booking {b['no']}: {b['service_name']}, {when_label(b, False)}. "
                        f"We'll confirm and assign a technician soon.{pay} Your booking: {SV.customer_url(b['id'])}",
                     subject=f"Booking {b['no']} received")
    SV.tell_staff(b, 'New service booking')


# ---------------------------------------------------------------- confirm and assign
def assign(conn, b, technician_id, staff_name):
    """Confirm a new request with a technician, or change the technician (a new job link; the old one stops).
    Returns the previous technician's phone (to tell them), or None."""
    if b['status'] in SV.CLOSED or b['status'] == SV.HELD:
        raise BookingError("This booking can't be assigned now.")
    tech = conn.execute('SELECT * FROM technicians WHERE id = ? AND is_active = 1', (technician_id,)).fetchone()
    if not tech:
        raise BookingError('Pick a technician.')
    old_phone = b['technician_phone'] if b['technician_id'] and b['technician_id'] != tech['id'] else None
    cols = {'technician_id': tech['id'], 'link_version': (b['link_version'] or 0) + 1, 'job_pin': b['job_pin'] or SV.new_pin(),
            'staff_call': None}
    if b['status'] == SV.REQUESTED:
        _move_status(conn, b, SV.CONFIRMED, (SV.REQUESTED,), confirmed_at=SV.utc_text(SV.now_local()), **cols)
        add_event(conn, b['id'], 'confirmed', f"Confirmed with {tech['name']}", who=staff_name)
    else:
        _set(conn, b['id'], **cols)
        add_event(conn, b['id'], 'assigned', f"Technician changed to {tech['name']}, with a new job link", who=staff_name)
    return old_phone


def assign_messages(b, old_phone, first_time):
    if first_time:
        SV.tell_customer(b, f"Booking {b['no']} is confirmed: {b['technician_name'].split()[0]} comes {when_label(b, False)} "
                            f"and calls before coming. Your job PIN is on your booking page: {SV.customer_url(b['id'])}")
    SV.tell_technician(b, f"Job {b['no']}: {b['service_name']}, {when_label(b, False)}, {b['zone_name'] or ''}. "
                          f"Open the job: {SV.job_url(b)}")
    if old_phone:
        from shop import outbox
        from shop.helpers import SITE_NAME
        from shop.notifications import sms_enabled
        if sms_enabled():
            outbox.queue('sms', old_phone, f'{SITE_NAME}: job {b["no"]} has moved to another technician. Your link no longer works.')


# ---------------------------------------------------------------- move and cancel
def move(conn, b, day, slot, who, staff=False, r=None):
    """Move to another day and time window. Customers: free until the cut-off, then once more (the deposit
    or call-out is then kept). A part's return visit is booked with this too. Returns a note for the customer."""
    r = r or SV.rules()
    movable = (SV.REQUESTED, SV.CONFIRMED, SV.RETURN_VISIT) if not staff else (SV.REQUESTED, SV.CONFIRMED, SV.ON_WAY, SV.RETURN_VISIT, SV.ARRIVED)
    if b['status'] not in movable:
        raise BookingError("This booking can't be moved now. Call or WhatsApp the shop.")
    free = staff or SV.change_is_free(b, r) or b['status'] == SV.RETURN_VISIT
    if not free and b['moves']:
        raise BookingError("You've already moved this booking once after the free time. Call or WhatsApp the shop.")
    if (day, slot) == (b['day'], b['slot']) and b['status'] != SV.RETURN_VISIT:
        raise BookingError('That is the time you already have.')
    SV.lock_slot(conn, b['service_id'], day, slot)
    service = SV.get_service(conn, b['service_id'], active_only=False)
    SV.check_slot(conn, service, day, slot, r, exclude_id=b['id'])
    cols = {'day': day, 'slot': slot, 'staff_call': None}
    if not free:
        cols['moves'] = (b['moves'] or 0) + 1
    if b['status'] == SV.RETURN_VISIT:
        _move_status(conn, b, SV.CONFIRMED, (SV.RETURN_VISIT,), return_visit=1, **cols)
        add_event(conn, b['id'], 'return_booked', f"Return visit booked for {SV.day_label(day)}, {SV.slot_label(slot, False)}", who=who)
        return 'return'
    if b['status'] in (SV.ON_WAY, SV.ARRIVED):       # they come again: On my way and Arrived start over
        cols['status'] = SV.CONFIRMED
    _set(conn, b['id'], **cols)
    note = f"Moved from {when_label(b, False)} to {SV.day_label(day)}, {SV.slot_label(slot, False)}"
    if not free:
        note += f". After the free time, so the {SV.upfront_word(b)} is kept"
    add_event(conn, b['id'], 'moved', note, who=who)
    return 'free' if free else 'kept'


def moved_messages(b, kind):
    if kind == 'return':
        SV.tell_customer(b, f"Return visit for {b['no']} booked: {when_label(b, False)}. {SV.customer_url(b['id'])}")
        SV.tell_staff(b, 'Return visit booked')
    else:
        SV.tell_customer(b, f"Booking {b['no']} moved to {when_label(b, False)}. {SV.customer_url(b['id'])}")
    if b['technician_id']:
        SV.tell_technician(b, f"Job {b['no']} is now {when_label(b, False)}. {SV.job_url(b)}")


def refund_is_free(b, r=None):
    """Cancelled now, does the money go back? Only before the cut-off, and not after a late move."""
    return SV.change_is_free(b, r) and not b['moves']


def cancel(conn, b, who, reason, refund=None, staff_id=None, staff=False, r=None):
    """Cancel. Money paid comes back (wallet, or owed to a guest) when `refund` (default: the free rule).
    Returns (how, amount): how is 'wallet', 'owed' or None."""
    allowed = (SV.HELD, SV.REQUESTED, SV.CONFIRMED) if not staff else tuple(s for s in SV.OPEN)
    if b['status'] not in allowed:
        raise BookingError("This booking can't be cancelled here now. Call or WhatsApp the shop.")
    if refund is None:
        refund = refund_is_free(b, r)
    _move_status(conn, b, SV.CANCELLED, allowed, cancel_reason=(reason or '')[:200] or None, hold_until=None)
    net = SV.money((b['amount_paid'] or 0) - (b['refunded_amount'] or 0) - (b['refund_due'] or 0))
    how, amount = (None, 0)
    if refund and net > 0:
        how, amount = BP.refund(conn, b, net, staff_id=staff_id)
    note = 'Cancelled' + (f': {reason}' if reason else '')
    if how == 'wallet':
        note += f'. KSh {amount:,.0f} back in the shop wallet'
    elif how == 'owed':
        note += f'. KSh {amount:,.0f} to be sent back by M-Pesa'
    elif net > 0:
        note += f'. The {SV.upfront_word(b)} of KSh {net:,.0f} is kept'
    add_event(conn, b['id'], 'cancelled', note, who=who)
    SV.refresh_payment(conn, b['id'])
    return how, amount


def cancelled_messages(b, how, amount, by_customer=True, rebook=False):
    money_note = {'wallet': f' KSh {amount:,.0f} is back in your shop wallet.',
                  'owed': f" We'll send KSh {amount:,.0f} back to your M-Pesa."}.get(how, '')
    if rebook:      # the shop's fault (technician can't come): say sorry and offer a new time
        from flask import url_for
        link = url_for('services.book', slug=b['service_slug'], _external=True)
        SV.tell_customer(b, f"Sorry, we have to cancel booking {b['no']} ({b['service_name']}, {when_label(b, False)}).{money_note} "
                            f"Pick a new time: {link}")
    else:
        SV.tell_customer(b, f"Booking {b['no']} ({b['service_name']}, {when_label(b, False)}) is cancelled.{money_note}")
    if b['technician_id']:
        SV.tell_technician(b, f"Job {b['no']} on {when_label(b, False)} is cancelled.")
    if by_customer:
        SV.tell_staff(b, 'Customer cancelled a booking')


# ---------------------------------------------------------------- technician steps
def on_my_way(conn, b, who):
    _move_status(conn, b, SV.ON_WAY, (SV.CONFIRMED,), staff_call=None)
    add_event(conn, b['id'], 'on_way', f"{who} on the way", who=who)


def on_way_messages(b):
    SV.tell_customer(b, f"{b['technician_name'].split()[0]} is on the way for booking {b['no']}. Call {b['technician_phone']}. "
                        f"Your job PIN is {b['job_pin']}: give it only when the work is done.")


def arrived(conn, b, who):
    _move_status(conn, b, SV.ARRIVED, (SV.CONFIRMED, SV.ON_WAY), staff_call=None)
    add_event(conn, b['id'], 'arrived', f"{who} arrived", who=who)


def arrived_messages(b):
    SV.tell_customer(b, f"{b['technician_name'].split()[0]} has arrived for booking {b['no']}.")


# The technician can't do the job at this visit. key: (what they pick, what the customer is told)
TROUBLE = {
    'no_answer': ("Nobody answers, or nobody is home", "we came for your booking but could not reach you. We'll call to plan another time."),
    'later': ('They want another day', "you asked for another day. We'll call to agree on it."),
    'address': ("I can't find the place", "we could not find your place. We'll call for directions."),
    'missing': ("I need a part or tool I don't have", "the job needs something we don't have with us. We'll call to plan the next visit."),
    'cant': ("I can't come, or can't do this job", "there is a change with your booking. We'll call you."),
}
NO_PIN = 'No PIN'          # staff_call: the customer has no PIN (otherwise it holds the trouble reported)


def report_trouble(conn, b, key, who):
    """Staff are asked to call the customer; the job stays as it is, so the technician can still go on.
    Returns False when the shop already knows (tapped twice)."""
    if key not in TROUBLE:
        raise BookingError('Choose what happened.')
    if b['status'] not in (SV.CONFIRMED, SV.ON_WAY, SV.ARRIVED):
        raise BookingError('This job is not open right now. Call the shop.')
    label = TROUBLE[key][0]
    if b['staff_call'] == label:
        return False
    _set(conn, b['id'], staff_call=label)
    add_event(conn, b['id'], 'trouble', f'Could not do the job: {label}', who=who, staff_only=True)
    return True


def trouble_note(b):
    """What the customer's booking page says while staff still have to call them, or None."""
    told = dict(TROUBLE.values()).get(b['staff_call'])
    return told[0].upper() + told[1:] if told and b['status'] not in SV.CLOSED else None


def trouble_messages(b, key):
    label, told = TROUBLE[key]
    SV.tell_customer(b, f"Booking {b['no']}: {told}")
    SV.tell_staff(b, f'{b["technician_name"]} could not do a job ("{label}"). Call the customer')


def trouble_sorted(conn, b, staff_name):
    if not b['staff_call']:
        raise BookingError('There is nothing waiting here.')
    _set(conn, b['id'], staff_call=None)
    add_event(conn, b['id'], 'note', f"Sorted: {b['staff_call']}", who=staff_name, staff_only=True)


# ---------------------------------------------------------------- repair quotes
AMOUNT_RE = re.compile(r'(?:ksh|kes)?\.?\s*(\d[\d,\s]*(?:\.\d{1,2})?)\s*(?:/[-=]?)?', re.ASCII)
MAX_LINE = 10_000_000


def line_amount(text):
    """'1500', '1,500', 'KSh 1,500/-' -> 1500.0; empty -> 0. Anything else is a mistake to fix, not a zero."""
    text = str(text if text is not None else '').strip()
    if not text:
        return 0.0
    m = AMOUNT_RE.fullmatch(text.lower())
    value = SV.money(re.sub(r'[,\s]', '', m.group(1))) if m else None
    if value is None or value > MAX_LINE:
        raise BookingError(f'"{text[:20]}" is not an amount. Write it like 1500.')
    return value


def clean_lines(lines):
    """[(label, kind, amount)] as typed -> checked lines. A line that is half filled in is pointed out."""
    out = []
    for label, kind, amount in lines:
        label, kind, amount = label.strip()[:80], kind if kind in ('labour', 'part') else 'labour', line_amount(amount)
        if amount <= 0:
            if label and label != 'Labour':              # "Labour" is filled in for them and may stay empty
                raise BookingError(f'Write the amount for "{label}".')
            continue
        out.append((label or ('Part' if kind == 'part' else 'Labour'), kind, amount))
    return out


def save_quote(conn, b, lines, found, where, warranty_work, warranty_part, who, r=None, declined=False):
    """The technician's quote. Lines: [(label, kind, amount)]. Returns the quote status:
    'check' when it's over the shop's limit (the shop checks it first), else 'draft'. A quote the shop already
    let through isn't checked again unless it went up. declined: the customer said no, so there is nothing to
    check, and a quote isn't needed (e.g. it can't be repaired)."""
    r = r or SV.rules()
    if b['kind'] != SV.REPAIR or b['status'] != SV.ARRIVED or b['quote_status'] in ('accepted', 'declined'):
        raise BookingError('A quote can only be written for a repair, after arriving.')
    clean = clean_lines(lines)
    if not clean and declined:
        _set(conn, b['id'], quote_status='draft', quote_found=(found or '').strip()[:300] or None)
        return 'draft'
    if not clean:
        raise BookingError('Add at least one line with an amount.')
    if where not in SV.QUOTE_WHERE:
        raise BookingError('Say where you will fix it.')
    total = SV.money(sum(a for _, _, a in clean))
    conn.execute('DELETE FROM booking_quote_lines WHERE booking_id = ?', (b['id'],))
    for i, (lbl, kind, amount) in enumerate(clean):
        conn.execute('INSERT INTO booking_quote_lines (booking_id, label, kind, amount, sort_order) VALUES (?, ?, ?, ?, ?)',
                     (b['id'], lbl, kind, amount, i))
    approved = b['quote_status'] == 'sent' and total <= SV.money(b['quote_total'])
    status = 'check' if r['quote_limit'] and total > r['quote_limit'] and not approved and not declined else 'draft'
    _set(conn, b['id'], quote_status=status, quote_found=(found or '').strip()[:300] or None, quote_where=where,
         quote_warranty_work=(warranty_work or '').strip()[:30] or None, quote_warranty_part=(warranty_part or '').strip()[:30] or None,
         quote_total=total)
    if status == 'check':
        add_event(conn, b['id'], 'quote', f'Quote of KSh {total:,.0f} written by {who}: over the limit, the shop checks it first',
                  who=who, staff_only=True)
    return status


def send_quote(conn, b, who):
    if b['quote_status'] not in ('draft', 'check', 'sent'):
        raise BookingError('There is no quote to send.')
    _set(conn, b['id'], quote_status='sent', quote_sent_at=SV.utc_text(SV.now_local()))
    add_event(conn, b['id'], 'quote', f"Quote of KSh {SV.money(b['quote_total']):,.0f} sent to the customer", who=who)


def quote_messages(b):
    due = SV.money((b['quote_total'] or 0) + (b['travel_fee'] or 0) - (b['amount_paid'] or 0))
    paid = 'call-out already paid, ' if (b['amount_paid'] or 0) > 0 else ''
    SV.tell_customer(b, f"Your repair quote for {b['no']}: KSh {SV.money(b['quote_total']):,.0f} ({paid}"
                        f"KSh {max(0, due):,.0f} to pay after the repair). Accept or decline: {SV.customer_url(b['id'])}")


def accept_quote(conn, b, who, via):
    """The customer said yes (on their phone, in person, or by phone to the shop)."""
    if b['quote_status'] not in ('sent', 'draft') or b['status'] != SV.ARRIVED:
        raise BookingError('This quote is not waiting for an answer.')
    where = b['quote_where'] or 'here'
    new = {'here': SV.ARRIVED, 'part': SV.PART_ORDERED, 'workshop': SV.WORKSHOP}[where]
    extra = {'workshop_step': 'collected'} if where == 'workshop' else {}
    _move_status(conn, b, new, (SV.ARRIVED,), quote_status='accepted', **extra)
    add_event(conn, b['id'], 'quote_accepted', f'Quote accepted {via}', who=who)
    if where == 'part':
        add_event(conn, b['id'], 'part_ordered', 'Part to be ordered', who=who)
    if where == 'workshop':
        add_event(conn, b['id'], 'workshop_collected', 'Taken to our workshop', who=who)
    SV.refresh_payment(conn, b['id'])


def accepted_messages(b, via):
    if via != 'on your phone':
        SV.tell_customer(b, f"You accepted the repair quote for {b['no']}: KSh {SV.money(b['quote_total']):,.0f}. "
                            f"Kept here for your records: {SV.customer_url(b['id'])}")
    if b['technician_id']:
        SV.tell_technician(b, f"Job {b['no']}: the customer accepted the quote. {SV.job_url(b)}")


def decline_quote(conn, b, who, via):
    if b['quote_status'] not in ('sent', 'draft', 'check') or b['status'] != SV.ARRIVED:
        raise BookingError('This quote is not waiting for an answer.')
    _move_status(conn, b, SV.DECLINED, (SV.ARRIVED,), quote_status='declined', done_at=SV.utc_text(SV.now_local()))
    add_event(conn, b['id'], 'quote_declined', f'Quote declined {via}. The call-out fee covers the check', who=who)
    SV.refresh_payment(conn, b['id'])


def declined_messages(b):
    left = SV.balance(b)
    fee = f'the call-out fee of KSh {left:,.0f} is for the check' if left > 0 else 'the call-out fee covers the check'
    SV.tell_customer(b, f"Quote for {b['no']} declined. The item is left as it was and {fee}.")
    if b['technician_id']:
        SV.tell_technician(b, f"Job {b['no']}: the customer declined the quote. Leave the item as it was."
                               + (f' Collect the call-out fee: KSh {left:,.0f}.' if left > 0 else ''))


# ---------------------------------------------------------------- finishing
def can_finish(b):
    if b['status'] != SV.ARRIVED:
        return False
    return b['kind'] == SV.FIXED or b['quote_status'] == 'accepted'


def finish_with_pin(conn, b, pin, pay_method, who):
    """The technician enters the customer's PIN. Returns (ok, message)."""
    from shop.security import log_activity
    if not can_finish(b):
        return False, ('Write the quote and get the customer\'s answer first.' if b['kind'] == SV.REPAIR else
                       'Tap "I\'ve arrived" first.')
    if conn.execute('UPDATE service_bookings SET pin_attempts = pin_attempts + 1 WHERE id = ? AND pin_attempts < ?',
                    (b['id'], SV.PIN_LIFETIME_ATTEMPTS)).rowcount == 0:
        return False, 'This PIN is locked after too many wrong tries. Ask the shop to confirm by phone.'
    conn.commit()
    if not secrets.compare_digest((pin or '').strip().encode(), (b['job_pin'] or 'x').encode()):
        log_activity('Wrong job PIN', details=f"Booking {b['no']}, by {who}")
        return False, "That PIN is not right. Ask the customer to look at their booking page."
    _finish(conn, b, pay_method, who, with_pin=True)
    return True, 'Job done, confirmed with the customer\'s PIN. Thank you!'


def _finish(conn, b, pay_method, who, with_pin, note=None):
    allowed = (SV.ARRIVED, SV.WORKSHOP, SV.CONFIRMED, SV.ON_WAY)
    _move_status(conn, b, SV.DONE, allowed, done_at=SV.utc_text(SV.now_local()), done_with_pin=1 if with_pin else 0,
                 staff_call=None, pin_attempts=0)
    left = SV.balance(b)
    if pay_method == 'cash' and left > 0:
        _set(conn, b['id'], cash_to_confirm=left)
        note = (note + '. ' if note else '') + f'KSh {left:,.0f} cash taken by the technician, to confirm'
    add_event(conn, b['id'], 'done', ("Done, confirmed with the customer's PIN" if with_pin else 'Done, confirmed by the shop')
              + (f'. {note}' if note else ''), who=who)
    SV.refresh_payment(conn, b['id'])


def took_cash(conn, b, who):
    """Cash the technician got after the job was closed (the customer had chosen M-Pesa, or declined the quote)."""
    left = SV.balance(b)
    if b['status'] not in (SV.DONE, SV.DECLINED) or left <= 0 or b['cash_to_confirm']:
        raise BookingError('There is no money to collect on this job.')
    if conn.execute('UPDATE service_bookings SET cash_to_confirm = ? WHERE id = ? AND COALESCE(cash_to_confirm, 0) = 0',
                    (left, b['id'])).rowcount == 0:
        raise BookingError('This booking was just changed. Please reload the page.')
    add_event(conn, b['id'], 'cash', f'KSh {left:,.0f} cash taken by the technician, to confirm', who=who)


def staff_finish(conn, b, staff_name, reason):
    if b['status'] not in (SV.ARRIVED, SV.WORKSHOP, SV.CONFIRMED, SV.ON_WAY):
        raise BookingError("This booking can't be marked done now.")
    if b['kind'] == SV.REPAIR and b['quote_status'] != 'accepted':
        raise BookingError('A repair needs an accepted quote before it is done.')
    if not (reason or '').strip():
        raise BookingError('Write how you confirmed it (e.g. "Called Grace, TV is up").')
    _finish(conn, b, None, staff_name, with_pin=False, note=reason.strip()[:200])


def done_messages(b, r=None):
    r = r or SV.rules()
    left = SV.balance(b)
    guarantee = f" {r['guarantee_days']}-day guarantee on the work." if r['guarantee_days'] else ''
    SV.tell_customer(b, f"Job {b['no']} done, thank you!{guarantee}" + (f" Left to pay: KSh {left:,.0f}." if left > 0 else '')
                        + f" Rate the job or report a problem: {SV.customer_url(b['id'])}")


# ---------------------------------------------------------------- staff money and repair steps
def record_cash(conn, b, amount, staff_name):
    amount = SV.money(amount)
    if amount <= 0:
        raise BookingError('Enter the amount received.')
    if (b['cash_to_confirm'] or 0) > 0:             # or the same money would be counted twice
        raise BookingError('The technician already has cash for this job. Use "Confirm cash received" first.')
    conn.execute('UPDATE service_bookings SET amount_paid = amount_paid + ? WHERE id = ?', (amount, b['id']))
    BP.record(conn, b['id'], 'cash', amount)
    add_event(conn, b['id'], 'paid', f'KSh {amount:,.0f} cash received', who=staff_name)
    SV.refresh_payment(conn, b['id'])


def confirm_cash(conn, b, staff_name, amount=None):
    """The technician handed the cash in: all of it, or `amount` of it (the rest stays with them)."""
    held = SV.money(b['cash_to_confirm'])
    amount = held if amount is None else min(SV.money(amount), held)
    if amount <= 0:
        raise BookingError('There is no cash waiting to be confirmed.')
    if conn.execute('UPDATE service_bookings SET amount_paid = amount_paid + ?, cash_to_confirm = ? WHERE id = ? AND cash_to_confirm = ?',
                    (amount, SV.money(held - amount), b['id'], b['cash_to_confirm'])).rowcount == 0:
        raise BookingError('This booking was just changed. Please reload the page.')
    BP.record(conn, b['id'], 'cash', amount)
    add_event(conn, b['id'], 'paid', f'KSh {amount:,.0f} cash checked in', who=staff_name)
    SV.refresh_payment(conn, b['id'])


def order_part(conn, b, expected, staff_name):
    d = SV.parse_day(expected)
    if not d:
        raise BookingError('Enter the date the part is expected.')
    if b['status'] == SV.ARRIVED and b['quote_status'] == 'accepted':
        _move_status(conn, b, SV.PART_ORDERED, (SV.ARRIVED,), quote_where='part', part_expected=d.isoformat())
    elif b['status'] == SV.PART_ORDERED:
        _set(conn, b['id'], part_expected=d.isoformat())
    else:
        raise BookingError('Order a part once the quote is accepted.')
    add_event(conn, b['id'], 'part_ordered', f'Part ordered, expected {SV.day_label(d)}', who=staff_name)


def part_arrived(conn, b, staff_name):
    _move_status(conn, b, SV.RETURN_VISIT, (SV.PART_ORDERED,))
    add_event(conn, b['id'], 'part_arrived', 'Part arrived', who=staff_name)


def part_messages(b):
    SV.tell_customer(b, f"The part for {b['no']} has arrived. Pick a day for the return visit (no extra call-out fee): "
                        f"{SV.customer_url(b['id'])}")


def to_workshop(conn, b, staff_name):
    if not (b['status'] == SV.ARRIVED and b['quote_status'] == 'accepted'):
        raise BookingError('Take it to the workshop once the quote is accepted.')
    _move_status(conn, b, SV.WORKSHOP, (SV.ARRIVED,), quote_where='workshop', workshop_step='collected')
    add_event(conn, b['id'], 'workshop_collected', 'Collected for our workshop', who=staff_name)


def workshop_next(conn, b, staff_name):
    keys = [k for k, _ in SV.WORKSHOP_STEPS]
    if b['status'] != SV.WORKSHOP or (b['workshop_step'] or 'collected') == keys[-1]:
        raise BookingError('Nothing to move on here.')
    step = keys[keys.index(b['workshop_step'] or 'collected') + 1]
    _set(conn, b['id'], workshop_step=step)
    add_event(conn, b['id'], 'workshop_' + step, dict(SV.WORKSHOP_STEPS)[step], who=staff_name)
    return step


def note(conn, b, text, staff_name):
    if not (text or '').strip():
        raise BookingError('Write the note first.')
    add_event(conn, b['id'], 'note', text.strip()[:500], who=staff_name, staff_only=True)


def ask_shop_to_call(conn, b, who):
    if not can_finish(b):
        raise BookingError('Finish the job steps first.')
    _set(conn, b['id'], staff_call=NO_PIN)
    add_event(conn, b['id'], 'no_pin', f'{who} asked the shop to confirm by phone (customer has no PIN)', who=who, staff_only=True)


# ---------------------------------------------------------------- after the job: rating and guarantee
def rate(conn, b, stars, note):
    try:
        stars = int(stars)
    except (TypeError, ValueError):
        stars = 0
    if b['status'] != SV.DONE:
        raise BookingError('You can rate the job once it is done.')
    if b['rating']:
        raise BookingError('Thanks, you already rated this job.')
    if not 1 <= stars <= 5:
        raise BookingError('Pick 1 to 5 stars.')
    note = (note or '').strip()[:300] or None
    conn.execute('UPDATE service_bookings SET rating = ?, rating_note = ?, rated_at = CURRENT_TIMESTAMP WHERE id = ? AND rating IS NULL',
                 (stars, note, b['id']))
    add_event(conn, b['id'], 'rated', f"Rated {stars} of 5" + (f': "{note}"' if note else ''), who='customer')


def report_problem(conn, b, what, r=None):
    """Within the guarantee: the customer says what's wrong. Staff then book a free revisit or close it."""
    what = (what or '').strip()[:500]
    if not SV.can_report_problem(b, r):
        if b['status'] == SV.DONE and b.get('problem_status') not in ('open', 'revisit'):
            raise BookingError('The guarantee on this job has ended. Ask us on WhatsApp and we will see what we can do.')
        raise BookingError('We already have your report and will call you.')
    if len(what) < 5:
        raise BookingError("Tell us what's wrong.")
    conn.execute("UPDATE service_bookings SET problem_status = 'open', problem_note = ?, problem_at = CURRENT_TIMESTAMP WHERE id = ?",
                 (what, b['id']))
    add_event(conn, b['id'], 'problem', f'Problem reported: {what}', who='customer')


def problem_messages(b):
    SV.tell_customer(b, f"We got your report on {b['no']}. We'll call you to book a free visit.")
    SV.tell_staff(b, 'Problem reported under the guarantee')


def book_revisit(conn, b, day, slot, staff_name, r=None):
    """A free visit for a reported problem: a new booking (no charge) pointing back at the job. Returns its id."""
    if b.get('problem_status') != 'open':
        raise BookingError('There is no open problem on this booking.')
    service = SV.get_service(conn, b['service_id'], active_only=False)
    d = {'user_id': b['user_id'], 'order_id': b['order_id'], 'option_label': b['option_label'], 'option_price': 0,
         'addon_label': None, 'addon_price': 0, 'travel_fee': 0, 'item': b['item'], 'problem': b['problem_note'],
         'customer_note': f"Guarantee revisit for {b['no']}", 'contact_name': b['contact_name'], 'contact_phone': b['contact_phone'],
         'zone_id': b['zone_id'], 'zone_name': b['zone_name'], 'address': b['address'], 'landmark': b['landmark'],
         'lat': b['lat'], 'lng': b['lng'], 'day': day, 'slot': slot, 'pay': 'staff', 'booked_by': staff_name}
    new_id = create(conn, service, d, r)
    if service['kind'] == SV.REPAIR:       # covered: no call-out and no quote
        conn.execute("UPDATE service_bookings SET quote_status = 'accepted', quote_total = 0, upfront_due = 0 WHERE id = ?", (new_id,))
    conn.execute('UPDATE service_bookings SET revisit_of = ? WHERE id = ?', (b['id'], new_id))
    conn.execute("UPDATE service_bookings SET problem_status = 'revisit' WHERE id = ?", (b['id'],))
    add_event(conn, b['id'], 'revisit', f"Free revisit booked: {SV.booking_no(new_id)}, {SV.day_label(day)}", who=staff_name)
    add_event(conn, new_id, 'revisit', f"Free revisit under the guarantee for {b['no']}", who=staff_name)
    SV.refresh_payment(conn, new_id)
    return new_id


def close_problem(conn, b, note, staff_name):
    if b.get('problem_status') != 'open':
        raise BookingError('There is no open problem on this booking.')
    note = (note or '').strip()[:200] or 'Sorted without a visit'
    conn.execute("UPDATE service_bookings SET problem_status = 'closed' WHERE id = ?", (b['id'],))
    add_event(conn, b['id'], 'problem_closed', f'Problem closed: {note}', who=staff_name)
