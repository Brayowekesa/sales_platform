"""Admin: service bookings (list, detail and actions, adding a phone booking), the services catalogue with
prices and booking rules, and technicians. See shop/services.py for how bookings work."""
import json
import re
from datetime import timedelta

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop import booking_actions as A, booking_payments as BP, roles, services as SV, team
from shop.admin import bp
from shop.db import DatabaseError, IntegrityError, get_db_connection
from shop.forms import KENYAN_PHONE_RE
from shop.notifications import sms_enabled
from shop.payments import mpesa_enabled
from shop.security import admin_required, log_activity
from shop.services import BookingError

TABS = [('needs', 'Needs you'), ('today', 'Today'), ('upcoming', 'Upcoming'), ('done', 'Done'), ('all', 'All')]

SEND_LINK = " SMS isn't set up, so send the technician the job link with the WhatsApp button."


def _staff_name():
    role = roles.LABELS.get(roles.role_of(current_user), 'staff').lower()
    return f'{current_user.username} ({role})'


@bp.context_processor
def services_badge():
    """The Bookings count in the sidebar: bookings waiting on staff."""
    def bookings_needs_you():
        try:
            with get_db_connection() as conn:
                return SV.needs_you_count(conn)
        except DatabaseError:
            return 0
    return {'bookings_needs_you': bookings_needs_you}


def _row(b):
    b = dict(b)
    b['no'] = SV.booking_no(b)
    b['next'] = SV.next_step(b)
    b['state'] = SV.staff_status(b)
    b['money'] = SV.payment_label(b)
    b['left'] = SV.balance(b)
    b['who'] = SV.short_name(b['contact_name'])
    if b['status'] in (SV.PART_ORDERED, SV.RETURN_VISIT, SV.WORKSHOP):
        b['when_main'] = {'part_ordered': 'Part ordered', 'return_visit': 'Return visit', 'workshop': 'At the workshop'}[b['status']]
        b['when_sub'] = ('Not booked yet' if b['status'] == SV.RETURN_VISIT else
                         (f"Expected {SV.day_label(b['part_expected'])}" if b['part_expected'] else ''))
    else:
        b['when_main'] = SV.day_label(b['day'], long=True).split(',')[0] if SV.parse_day(b['day']) == SV.today() else SV.day_label(b['day'])
        b['when_sub'] = SV.slot_name(b['slot'])
    sub = []
    if b['order_id']:
        sub.append(f"With order #{b['order_id']}")
    if b['item']:
        sub.append(b['item'])
    if b['option_label']:
        sub.append(b['option_label'])
    if b['status'] == SV.RETURN_VISIT:
        sub.append('part arrived')
    b['sub'] = ' · '.join(sub[:2])
    return b


@bp.route('/bookings')
@login_required
@admin_required
def admin_bookings():
    tab = request.args.get('tab') if request.args.get('tab') in dict(TABS) else 'needs'
    tech = request.args.get('tech', type=int)
    today = SV.today().isoformat()
    with get_db_connection() as conn:
        rows = [_row(r) for r in conn.execute(SV.BOOKING_SELECT + " WHERE b.status != 'expired' ORDER BY b.day, b.slot, b.id").fetchall()]
        techs = SV.technicians(conn)
    visits = [b for b in rows if b['status'] in SV.VISIT]
    stats = {
        'requests': sum(1 for b in rows if b['status'] == SV.REQUESTED),
        'quotes': sum(1 for b in rows if b['status'] == SV.ARRIVED and b['quote_status'] == 'sent'),
        'today': sum(1 for b in visits if b['day'] == today),
        'cash': sum(b['left'] for b in visits if b['day'] == today) + sum(b['cash_to_confirm'] or 0 for b in rows),
    }
    lists = {
        'needs': [b for b in rows if b['next']],
        'today': [b for b in visits if b['day'] == today],
        'upcoming': [b for b in rows if b['status'] in (SV.REQUESTED, SV.CONFIRMED) and b['day'] > today],
        'done': sorted([b for b in rows if b['status'] in SV.CLOSED], key=lambda b: b['id'], reverse=True)[:200],
        'all': sorted(rows, key=lambda b: b['id'], reverse=True)[:300],
    }
    shown = lists[tab]
    if tech:
        shown = [b for b in shown if b['technician_id'] == tech]
    counts = {k: len(v) for k, v in lists.items()}
    return render_template('admin/services/bookings.html', bookings=shown, tab=tab, tabs=TABS, counts=counts, stats=stats,
                           techs=techs, tech=tech, today_label=f"{SV.today():%A} {SV.today().day} {SV.today():%B}", title='Bookings')


@bp.route('/bookings/<int:booking_id>')
@login_required
@admin_required
def admin_booking(booking_id):
    r = SV.rules()
    with get_db_connection() as conn:
        b = SV.load(conn, booking_id)
        if not b:
            abort(404)
        evs = SV.events(conn, booking_id, staff=True)
        lines = SV.quote_lines(conn, booking_id)
        pics = SV.photos(conn, booking_id)
        techs = SV.technicians(conn, active_only=True)
        service = SV.get_service(conn, b['service_id'], active_only=False)
        avail = SV.availability(conn, service, r, exclude_id=b['id'])
        order = conn.execute('SELECT id, ref, order_date FROM orders WHERE id = ?', (b['order_id'],)).fetchone() if b['order_id'] else None
        has_account = not b['is_guest']
        day_jobs = {r_['technician_id']: r_['n'] for r_ in conn.execute(
            f"""SELECT technician_id, COUNT(*) AS n FROM service_bookings WHERE day = ? AND technician_id IS NOT NULL
                AND status IN ({','.join('?' * len(SV.VISIT))}) GROUP BY technician_id""", (b['day'], *SV.VISIT)).fetchall()}
    for t in techs:
        t['fits'] = SV.suits(t, b)
        t['jobs_that_day'] = day_jobs.get(t['id'], 0)
    techs.sort(key=lambda t: (not t['fits'], t['off_day'] == b['day'], t['jobs_that_day'], t['name']))
    job_link = SV.job_url(b) if b['technician_id'] else None
    with get_db_connection() as conn:
        revisit = conn.execute('SELECT id FROM service_bookings WHERE revisit_of = ? ORDER BY id DESC LIMIT 1', (b['id'],)).fetchone()
        revisit_of = b['revisit_of']
    from urllib.parse import quote
    tech_wa = (f"https://wa.me/{SV.whatsapp_number(b['technician_phone'])}?text=" +
               quote(f"Job {b['no']}: {b['service_name']}, {SV.when_label(b, False)}. {job_link}")) if job_link else None
    return render_template('admin/services/booking_detail.html', b=b, events=evs, lines=lines, photos=pics, techs=techs,
                           avail=avail, order=order, has_account=has_account, rules=r, when=SV.when_label(b),
                           status_label=SV.staff_status(b), next_step=SV.next_step(b), total=SV.total_price(b), left=SV.balance(b),
                           refund_free=A.refund_is_free(b, r), can_refund=roles.can_refund(current_user), job_link=job_link,
                           tech_wa=tech_wa, trouble=b['staff_call'] if A.trouble_note(b) else None, sms_on=sms_enabled(), mpesa_on=mpesa_enabled(), money_label=SV.payment_label(b),
                           wa=SV.whatsapp_number(b['contact_phone']), can_finish=A.can_finish(b), today=SV.today().isoformat(),
                           day_text=SV.day_label(b['day'], long=True), slot_text=SV.slot_label(b['slot']),
                           revisit=revisit, revisit_of=revisit_of, guarantee_until=SV.guarantee_until(b, r),
                           slot_choices=[(s, SV.slot_label(s)) for s in r['slots']],
                           title=f"{b['no']} · {b['service_name']}")


@bp.route('/bookings/<int:booking_id>/action', methods=['POST'])
@login_required
@admin_required
def admin_booking_action(booking_id):
    action = request.form.get('action', '')
    back = redirect(url_for('admin.admin_booking', booking_id=booking_id))
    staff = _staff_name()
    after = None
    try:
        with get_db_connection() as conn:
            b = SV.load(conn, booking_id)
            if not b:
                abort(404)
            first_time = b['status'] == SV.REQUESTED
            if action == 'assign':
                old_phone = A.assign(conn, b, request.form.get('technician_id', type=int), staff)
                after = lambda nb: A.assign_messages(nb, old_phone, first_time)        # noqa: E731
                done = ('Confirmed and the job link sent.' if first_time else 'Technician changed. The old job link no longer works.') if sms_enabled() else \
                       (('Confirmed.' if first_time else 'Technician changed. The old job link no longer works.') + SEND_LINK)
            elif action == 'resend_link':
                if not b['technician_id']:
                    raise BookingError('Assign a technician first.')
                after = lambda nb: SV.tell_technician(nb, f"Job {nb['no']}: {nb['service_name']}, {SV.when_label(nb, False)}. {SV.job_url(nb)}")  # noqa: E731
                done = 'Job link sent again.' if sms_enabled() else SEND_LINK.strip()
            elif action == 'move':
                kind = A.move(conn, b, (request.form.get('day') or '')[:10], (request.form.get('slot') or '')[:5], staff, staff=True)
                after = lambda nb: A.moved_messages(nb, kind)                          # noqa: E731
                done = 'Moved. The customer and technician get an SMS.' if sms_enabled() else 'Moved. SMS is not set up: tell the customer and the technician.'
            elif action == 'record_cash':
                A.record_cash(conn, b, request.form.get('amount', type=float), staff)
                done = 'Cash recorded.'
            elif action == 'confirm_cash':
                A.confirm_cash(conn, b, staff)
                if b['technician_id']:           # kept with their other hand-ins (Riders and cash)
                    team.record(conn, team.TECHNICIAN, b['technician_id'], 'handin', b['cash_to_confirm'], b['no'], current_user.id,
                                sum(x['amount'] for x in team.cash_lines(conn, team.TECHNICIAN, b['technician_id'])))
                done = 'Cash checked in.'
            elif action == 'prompt':
                after = 'prompt'
                done = None
            elif action == 'approve_quote':
                A.send_quote(conn, b, staff)
                after = A.quote_messages
                done = 'Quote sent to the customer.'
            elif action == 'accept_phone':
                A.accept_quote(conn, b, staff, 'by phone')
                after = lambda nb: A.accepted_messages(nb, 'by phone')                 # noqa: E731
                done = 'Quote marked accepted.'
            elif action == 'decline_quote':
                A.decline_quote(conn, b, staff, 'by phone')
                after = A.declined_messages
                done = 'Quote marked declined.'
            elif action == 'order_part':
                A.order_part(conn, b, request.form.get('expected'), staff)
                done = 'Part ordered.'
            elif action == 'part_arrived':
                A.part_arrived(conn, b, staff)
                after = A.part_messages
                done = 'Part arrived. The customer is asked to pick a day for the return visit.'
            elif action == 'to_workshop':
                A.to_workshop(conn, b, staff)
                done = 'Marked as taken to the workshop.'
            elif action == 'workshop_next':
                step = A.workshop_next(conn, b, staff)
                if step == 'ready':
                    after = lambda nb: SV.tell_customer(nb, f"Your {nb['item'] or 'item'} ({nb['no']}) is repaired and ready. We'll call to arrange the return.")  # noqa: E731
                done = 'Workshop step updated.'
            elif action == 'finish_phone':
                A.staff_finish(conn, b, staff, request.form.get('reason'))
                after = A.done_messages
                done = 'Marked done.'
            elif action == 'cancel':
                by_shop = request.form.get('by') == 'shop'          # the shop can't come: everything back and a link to rebook
                refund = by_shop or request.form.get('refund') == '1'
                how, amount = A.cancel(conn, b, staff, (request.form.get('reason') or '').strip()[:200] or
                                       ('Cancelled by the shop' if by_shop else 'Cancelled for the customer'),
                                       refund=refund, staff_id=current_user.id, staff=True)
                after = lambda nb: A.cancelled_messages(nb, how, amount, by_customer=False, rebook=by_shop)   # noqa: E731
                done = 'Booking cancelled.' + {'wallet': f' KSh {amount:,.0f} put back in the wallet.',
                                               'owed': f' KSh {amount:,.0f} to send back by M-Pesa.'}.get(how, '')
            elif action == 'mpesa_refund':
                if not roles.can_refund(current_user):
                    raise BookingError('Only the owner can record money sent back by M-Pesa.')
                BP.record_mpesa_refund(conn, b, request.form.get('amount'), request.form.get('reference'), staff)
                done = 'Refund recorded.'
            elif action == 'note':
                A.note(conn, b, request.form.get('note'), staff)
                done = 'Note added.'
            elif action == 'revisit':
                new_id = A.book_revisit(conn, b, (request.form.get('day') or '')[:10], (request.form.get('slot') or '')[:5], staff)
                back = redirect(url_for('admin.admin_booking', booking_id=new_id))
                after = lambda nb: SV.tell_customer(nb, f"Free visit for {nb['no']} booked: {SV.when_label(SV.load_by_id(new_id), False)}. "  # noqa: E731
                                                        f"We'll confirm your technician. {SV.customer_url(new_id)}")
                done = 'Free revisit booked. Confirm and assign it like any booking.'
            elif action == 'trouble_sorted':
                A.trouble_sorted(conn, b, staff)
                done = 'Marked as sorted.'
            elif action == 'close_problem':
                A.close_problem(conn, b, request.form.get('note'), staff)
                done = 'Problem closed.'
            else:
                abort(400)
            conn.commit()
            b = SV.load(conn, booking_id)
    except BookingError as e:
        flash(str(e), 'danger')
        return back
    if after == 'prompt':
        ok, reason = BP.start_prompt(booking_id, b['contact_phone'], 'upfront' if b['status'] == SV.HELD else 'balance')
        flash(f"M-Pesa prompt sent to {b['contact_phone']}." if ok else f'M-Pesa could not start the payment: {reason}',
              'success' if ok else 'danger')
    elif after:
        after(b)
    if done:
        flash(done, 'success')
    log_activity(f'Admin booking action: {action}', user_id=current_user.id, details=b['no'])
    return back


@bp.route('/bookings/new', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_add_booking():
    """A booking taken on the phone: no deposit, the customer pays after the job."""
    r = SV.rules()
    with get_db_connection() as conn:
        services = SV.list_services(conn, active_only=False)
        zones = SV.service_zones(conn)
    f = request.form
    if request.method == 'POST':
        try:
            with get_db_connection() as conn:
                service = SV.get_service(conn, f.get('service_id', type=int), active_only=False)
                if not service:
                    raise BookingError('Pick a service.')
                opts = SV.service_options(service)
                pick = next((o for o in opts if o['label'] == f.get('option')), None)
                if service['kind'] == SV.FIXED and opts and not pick:
                    raise BookingError(f"Pick a size for {service['name']}.")
                zone = next((z for z in zones if str(z['id']) == f.get('zone')), None)
                phone = re.sub(r'[\s-]', '', f.get('contact_phone') or '')
                if not zone:
                    raise BookingError('Pick the area.')
                if not re.match(KENYAN_PHONE_RE, phone) or len((f.get('contact_name') or '').strip()) < 2:
                    raise BookingError("Enter the customer's name and a phone number like 0712 345 678.")
                if not (f.get('address') or '').strip():
                    raise BookingError('Enter the address.')
                user = conn.execute('SELECT id FROM users WHERE phone = ? AND COALESCE(is_guest, 0) = 0 AND is_admin = 0 ORDER BY id LIMIT 1',
                                    (phone,)).fetchone()
                from shop import guest_orders
                d = {'user_id': user['id'] if user else guest_orders.create_guest(conn, phone),
                     'option_label': pick['label'] if pick else None,
                     'option_price': pick['price'] if pick else SV.money(service['price']) if service['kind'] == SV.FIXED else 0.0,
                     'addon_label': None, 'addon_price': 0.0, 'travel_fee': SV.money(zone['travel_fee']),
                     'item': (f.get('item') or '').strip()[:120] or None, 'problem': (f.get('problem') or '').strip()[:500] or None,
                     'customer_note': (f.get('note') or '').strip()[:300] or None,
                     'contact_name': ' '.join(f.get('contact_name').split())[:80], 'contact_phone': phone,
                     'zone_id': zone['id'], 'zone_name': zone['name'], 'address': f.get('address').strip()[:300],
                     'landmark': (f.get('landmark') or '').strip()[:200] or None, 'day': (f.get('day') or '')[:10],
                     'slot': (f.get('slot') or '')[:5], 'pay': 'staff', 'booked_by': _staff_name()}
                if service['kind'] == SV.REPAIR and not (d['item'] and d['problem']):
                    raise BookingError('For a repair, say what the item is and what is wrong.')
                booking_id = A.create(conn, service, d, r)
                conn.commit()
                b = SV.load(conn, booking_id)
        except (BookingError, IntegrityError) as e:
            flash(str(e) if isinstance(e, BookingError) else 'Could not save the booking. Try again.', 'danger')
        else:
            SV.tell_customer(b, f"We have your booking {b['no']}: {b['service_name']}, {SV.when_label(b, False)}. "
                                f"Pay after the job. {SV.customer_url(b['id'])}")
            log_activity('Admin added a booking', user_id=current_user.id, details=b['no'])
            flash(f"Booking {b['no']} added. Now confirm it and assign a technician.", 'success')
            return redirect(url_for('admin.admin_booking', booking_id=booking_id))
    days = []
    d = SV.first_day(r) - timedelta(days=r['earliest_days'])        # staff may book for today too
    while d <= SV.last_day(r):
        if not SV.is_closed(d, r):
            days.append((d.isoformat(), SV.day_label(d, long=True)))
        d += timedelta(days=1)
    for s in services:
        s['options_list'] = SV.service_options(s)
    return render_template('admin/services/add_booking.html', services=services, zones=zones, days=days, rules=r,
                           slots=[(s, SV.slot_label(s)) for s in r['slots']], form=f, title='Add a booking')


# ---------------------------------------------------------------- services, prices and rules
def _money_field(text):
    text = re.sub(r'[,\s]|KSh', '', text or '', flags=re.I)
    if not text:
        return 0.0
    if not re.fullmatch(r'\d+(\.\d{1,2})?', text):
        raise BookingError('Prices are whole shillings, e.g. 2500.')
    return float(text)


@bp.route('/services', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_services():
    if request.method == 'POST':
        what = request.form.get('what')
        try:
            with get_db_connection() as conn:
                if what == 'rules':
                    _save_rules(conn, request.form)
                    done = 'Booking rules saved.'
                elif what == 'areas':
                    for z in SV.service_zones(conn):
                        cover = 1 if request.form.get(f'cover_{z["id"]}') == '1' else 0
                        fee = _money_field(request.form.get(f'travel_{z["id"]}'))
                        conn.execute('UPDATE delivery_zones SET services_cover = ?, travel_fee = ? WHERE id = ?', (cover, fee, z['id']))
                    done = 'Areas saved.'
                elif what == 'toggle':
                    service = SV.get_service(conn, request.form.get('service_id', type=int) or 0, active_only=False)
                    if not service:
                        abort(404)
                    if not service['is_active'] and SV.needs_price(service):
                        raise BookingError(f"Set a price for {service['name']} first, then show it on the site.")
                    conn.execute('UPDATE services SET is_active = 1 - is_active WHERE id = ?', (service['id'],))
                    done = 'Saved.'
                else:
                    abort(400)
                conn.commit()
        except BookingError as e:
            flash(str(e), 'danger')
        else:
            log_activity(f'Admin saved services ({what})', user_id=current_user.id)
            flash(done, 'success')
        return redirect(url_for('admin.admin_services') + ('#rules' if what == 'rules' else ('#areas' if what == 'areas' else '')))
    r = SV.rules()
    with get_db_connection() as conn:
        items = SV.list_services(conn, active_only=False)
        zones = SV.service_zones(conn)
        for s in items:
            s['options_list'] = SV.service_options(s)
            s['from_price'] = SV.from_price(s)
            s['addon'] = conn.execute('SELECT name, price FROM products WHERE id = ?', (s['addon_product_id'],)).fetchone() if s['addon_product_id'] else None
    return render_template('admin/services/services.html', services=items, zones=zones, rules=r, raw=r['raw'],
                           mpesa_on=mpesa_enabled(), slots_text=', '.join(r['slots']), title='Services')


def _save_rules(conn, f):
    values = {}
    slots = SV.parse_slots(f.get('svc_slots'))
    if not slots:
        raise BookingError('Time slots: write hours like 8-12, 12-16, 16-19.')
    values['svc_slots'] = ', '.join(slots)
    for key, label, lo, hi in (('svc_ahead_days', 'Book ahead', 1, 120), ('svc_earliest_days', 'Earliest booking', 0, 14),
                               ('svc_cutoff_hour', 'Free move/cancel until', 0, 23), ('svc_hold_minutes', 'Slot held for', 2, 60),
                               ('svc_quote_limit', 'Quote limit', 0, 10_000_000), ('svc_guarantee_days', 'Guarantee', 0, 365)):
        v = (f.get(key) or '').strip()
        if not v.isdigit() or not lo <= int(v) <= hi:
            raise BookingError(f'{label}: enter a whole number from {lo} to {hi}.')
        values[key] = v
    values['svc_fixed_upfront'] = 'deposit' if f.get('svc_fixed_upfront') == 'deposit' else 'none'
    values['svc_closed_weekdays'] = ','.join(sorted(w for w in f.getlist('svc_closed_weekdays') if w in '0123456')) or 'none'
    dates = SV.parse_dates(f.get('svc_closed_dates'))
    if dates is None:
        raise BookingError('Closed dates: write them as 2026-12-25, 2026-12-26.')
    values['svc_closed_dates'] = ', '.join(d.isoformat() for d in sorted(set(dates)))
    conn.executemany('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value',
                     list(values.items()))


def _slugify(conn, name, service_id=None):
    base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or 'service'
    slug, n = base, 2
    while conn.execute('SELECT 1 FROM services WHERE slug = ? AND id != ?', (slug, service_id or 0)).fetchone():
        slug, n = f'{base}-{n}', n + 1
    return slug


@bp.route('/services/new', methods=['GET', 'POST'], endpoint='admin_new_service')
@bp.route('/services/<int:service_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_edit_service(service_id=None):
    with get_db_connection() as conn:
        service = SV.get_service(conn, service_id, active_only=False) if service_id else None
        if service_id and not service:
            abort(404)
        products = conn.execute("SELECT id, name, price FROM products WHERE COALESCE(status, 'active') = 'active' ORDER BY name LIMIT 1000").fetchall()
    f = request.form
    if request.method == 'POST':
        try:
            name = ' '.join((f.get('name') or '').split())[:80]
            if len(name) < 3:
                raise BookingError('Give the service a name.')
            kind = f.get('kind') if f.get('kind') in (SV.FIXED, SV.REPAIR) else SV.FIXED
            options = []
            for label, price in zip(f.getlist('option_label'), f.getlist('option_price')):
                label = label.strip()[:40]
                if label:
                    options.append({'label': label, 'price': _money_field(price)})
            price = _money_field(f.get('price'))
            if kind == SV.FIXED and options:
                price = min(o['price'] for o in options)
            if kind == SV.FIXED and price <= 0 and f.get('is_active') == '1':
                raise BookingError('Set a price before showing this service on the site (every size needs one).')
            upfront = _money_field(f.get('upfront'))
            hours = f.get('duration_hours', type=float) or 1
            per_slot = f.get('jobs_per_slot', type=int) or 1
            addon = f.get('addon_product_id', type=int) or None
            values = (name, kind, (f.get('description') or '').strip()[:300] or None, price,
                      json.dumps(options) if kind == SV.FIXED and options else None, upfront, addon if kind == SV.FIXED else None,
                      (f.get('match_words') or '').strip()[:200] or None, max(15, min(600, int(hours * 60))), max(1, min(50, per_slot)),
                      1 if f.get('is_active') == '1' else 0, f.get('sort_order', type=int) or 0)
            with get_db_connection() as conn:
                if service:
                    conn.execute('''UPDATE services SET name=?, kind=?, description=?, price=?, options=?, upfront=?, addon_product_id=?,
                                    match_words=?, duration_minutes=?, jobs_per_slot=?, is_active=?, sort_order=?, slug=? WHERE id=?''',
                                 values + (_slugify(conn, name, service['id']) if name != service['name'] else service['slug'], service['id']))
                else:
                    conn.execute('''INSERT INTO services (name, kind, description, price, options, upfront, addon_product_id, match_words,
                                    duration_minutes, jobs_per_slot, is_active, sort_order, slug) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                                 values + (_slugify(conn, name),))
                conn.commit()
        except BookingError as e:
            flash(str(e), 'danger')
        else:
            log_activity('Admin saved a service', user_id=current_user.id, details=name)
            flash(f'{name} saved.' + ('' if values[10] else ' It is hidden from the shop until you tick "Show on the site".'), 'success')
            return redirect(url_for('admin.admin_services'))
    options = SV.service_options(service) if service else []
    while len(options) < 4:
        options.append({'label': '', 'price': ''})
    return render_template('admin/services/edit_service.html', service=service, options=options, products=products,
                           mpesa_on=mpesa_enabled(), rules=SV.rules(), title=f"Edit: {service['name']}" if service else 'Add a service')


# ---------------------------------------------------------------- technicians
@bp.route('/technicians', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_technicians():
    if request.method == 'POST':
        return _save_technician(None)
    day = SV.parse_day(request.args.get('day')) or SV.today()
    with get_db_connection() as conn:
        techs = SV.technicians(conn)
        services = SV.list_services(conn, active_only=False)
        zones = SV.service_zones(conn)
        week_end = (SV.today() + timedelta(days=6)).isoformat()
        counts = conn.execute(f'''SELECT technician_id, day, COUNT(*) AS n, SUM(return_visit) AS returns FROM service_bookings
                                  WHERE technician_id IS NOT NULL AND day >= ? AND day <= ? AND status IN ({','.join('?' * len(SV.OPEN + (SV.DONE,)))})
                                  GROUP BY technician_id, day''', (SV.today().isoformat(), week_end, *SV.OPEN, SV.DONE)).fetchall()
        pick = request.args.get('tech', type=int) or (techs[0]['id'] if techs else None)
        assign = SV.load(conn, request.args.get('assign', type=int)) if request.args.get('assign', type=int) else None
        if assign:
            day = SV.parse_day(assign['day'])
        jobs = [dict(r) for r in conn.execute(SV.BOOKING_SELECT + f''' WHERE b.technician_id = ? AND b.day = ?
                                             AND b.status IN ({','.join('?' * len(SV.VISIT + (SV.DONE,)))}) ORDER BY b.slot''',
                                             (pick or 0, day.isoformat(), *SV.VISIT, SV.DONE)).fetchall()]
    names = {s['id']: s['name'] for s in services}
    zone_names = {z['id']: z['name'] for z in zones}
    today = SV.today().isoformat()
    with get_db_connection() as conn:
        ratings = SV.technician_ratings(conn)
    for t in techs:
        t['rating'] = ratings.get(t['id'])
        t['can_do'] = ', '.join(names[i] for i in t['service_list'] if i in names) or 'Nothing yet'
        t['areas'] = ', '.join(zone_names[i] for i in t['zone_list'] if i in zone_names) or 'All areas'
        t['today_n'] = sum(r['n'] for r in counts if r['technician_id'] == t['id'] and r['day'] == today)
        t['week_n'] = sum(r['n'] for r in counts if r['technician_id'] == t['id'])
        t['week_returns'] = sum(r['returns'] or 0 for r in counts if r['technician_id'] == t['id'])
    r = SV.rules()
    day_view = [{'slot': s, 'label': SV.slot_label(s, False), 'jobs': [dict(j, no=SV.booking_no(j)) for j in jobs if j['slot'] == s]} for s in r['slots']]
    editing = None
    if request.args.get('edit', type=int):
        editing = next((t for t in techs if t['id'] == request.args.get('edit', type=int)), None)
    return render_template('admin/services/technicians.html', techs=techs, services=services, zones=zones, pick=pick, day=day,
                           day_label=SV.day_label(day), day_view=day_view, assign=dict(assign, no=SV.booking_no(assign)) if assign else None,
                           editing=editing, mask=SV.mask_phone, title='Technicians')


@bp.route('/technicians/<int:technician_id>', methods=['POST'])
@login_required
@admin_required
def admin_edit_technician(technician_id):
    return _save_technician(technician_id)


def _save_technician(technician_id):
    f = request.form
    name = ' '.join((f.get('name') or '').split())[:60]
    phone = re.sub(r'[\s-]', '', f.get('phone') or '')
    if f.get('what') == 'off_today':
        with get_db_connection() as conn:
            row = conn.execute('SELECT off_day FROM technicians WHERE id = ?', (technician_id,)).fetchone()
            if not row:
                abort(404)
            today = SV.today().isoformat()
            conn.execute('UPDATE technicians SET off_day = ? WHERE id = ?', (None if row['off_day'] == today else today, technician_id))
            conn.commit()
        flash('Saved.', 'success')
        return redirect(url_for('admin.admin_technicians'))
    if len(name) < 2 or not re.match(KENYAN_PHONE_RE, phone):
        flash('Enter the name and a phone number like 0712 345 678 (the job links go there by SMS).', 'danger')
        return redirect(url_for('admin.admin_technicians', edit=technician_id) if technician_id else url_for('admin.admin_technicians'))
    services = ','.join(str(int(x)) for x in f.getlist('service_ids') if x.isdigit())
    zones = ','.join(str(int(x)) for x in f.getlist('zone_ids') if x.isdigit())
    active = 1 if f.get('is_active', '1') == '1' else 0
    with get_db_connection() as conn:
        same = next((t for t in conn.execute('SELECT id, name, phone FROM technicians').fetchall()
                     if t['id'] != technician_id and (t['phone'] or '')[-9:] == phone[-9:]), None)
        if same:
            flash(f"{same['name']} already has that phone number. Edit {same['name']} instead of adding them again.", 'danger')
            return redirect(url_for('admin.admin_technicians', edit=technician_id or same['id']))
        if technician_id:
            conn.execute('UPDATE technicians SET name=?, phone=?, service_ids=?, zone_ids=?, is_active=? WHERE id=?',
                         (name, phone, services, zones, active, technician_id))
        else:
            conn.execute('INSERT INTO technicians (name, phone, service_ids, zone_ids, is_active) VALUES (?, ?, ?, ?, ?)',
                         (name, phone, services, zones, active))
        conn.commit()
    log_activity('Admin saved a technician', user_id=current_user.id, details=name)
    flash(f'{name} saved.', 'success')
    return redirect(url_for('admin.admin_technicians'))

