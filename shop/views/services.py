"""Services for customers (the services page, booking, paying the deposit, the booking page, moving or
cancelling, repair quotes) and the technician's job link (no account needed). See shop/services.py."""
import re
from datetime import timedelta
from functools import wraps

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from flask_login import current_user

from shop import addresses, booking_actions as A, booking_payments as BP, guest_orders, services as SV
from shop.db import IntegrityError, get_db_connection
from shop.delivery import classify_proof_upload, proof_file_path, save_proof_file
from shop.forms import KENYAN_PHONE_RE
from shop.helpers import SITE_NAME
from shop.notifications import sms_enabled, to_international
from shop.payments import mpesa_enabled
from shop.security import client_ip, log_activity, rate_limited, record_rate_event
from shop.services import BookingError
from shop.views import team as team_page
from shop.wallet import WalletError

bp = Blueprint('services', __name__)

GUEST_BOOKINGS_PER_NETWORK_PER_10_MIN = 30     # like guest checkout: phones on one mobile network can share an address
BOOKINGS_PER_PHONE_PER_DAY = 3          # open guest bookings per phone number (like guest checkout)
PIN_FAILS_PER_15_MIN = 5
CANCEL_REASONS = {'not_needed': "I don't need it any more", 'time': "The time doesn't work", 'price': 'Price', 'other': 'Something else'}


def _no_store(response):
    response = current_app.make_response(response)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex'
    return response


def is_staff():
    return bool(getattr(current_user, 'is_admin', False))


# ---------------------------------------------------------------- services page
@bp.route('/services')
def services_page():
    with get_db_connection() as conn:
        items = SV.list_services(conn)
        zones = SV.service_zones(conn)
    for s in items:
        s['options_list'] = SV.service_options(s)
        s['from_price'] = SV.from_price(s)
    groups = [(SV.KIND_LABELS[k], [s for s in items if s['kind'] == k]) for k in (SV.FIXED, SV.REPAIR)]
    return render_template('services/index.html', groups=[g_ for g_ in groups if g_[1]], mpesa_on=mpesa_enabled(),
                           areas=SV.covered_names(zones), title='Services')


# ---------------------------------------------------------------- booking form
def _prefill_from_order(conn, order_id, service):
    """Item and address from the customer's own delivered order ("Get it installed", "Request a repair")."""
    if not current_user.is_authenticated:
        return {}
    o = conn.execute("SELECT * FROM orders WHERE id = ? AND user_id = ? AND status = 'Delivered'",
                     (order_id, current_user.id)).fetchone()
    if not o:
        return {}
    items = conn.execute('''SELECT p.name FROM order_items oi JOIN products p ON p.id = oi.product_id
                            WHERE oi.order_id = ? ORDER BY oi.id''', (order_id,)).fetchall()
    item = next((i['name'] for i in items if SV.matches_product(service, i['name'])), items[0]['name'] if items else '')
    pre = {'order_id': o['id'], 'item': item, 'contact_name': o['contact_name'], 'contact_phone': o['contact_phone'],
           'address': o['shipping_address'] if o['delivery_method'] != 'pickup' else '', 'landmark': o['delivery_landmark'] or '',
           'location': f"{o['delivery_lat']},{o['delivery_lng']}" if o['delivery_lat'] is not None else ''}
    zone = conn.execute("SELECT id FROM delivery_zones WHERE name = ? AND kind = 'delivery'", (o['delivery_zone'],)).fetchone()
    if zone:
        pre['zone_id'] = zone['id']
    pre['option'] = SV.guess_option(service, item)
    pre['order_ref'] = o['ref'] or f"#{o['id']}"
    return pre


def _read_form(conn, service, zones, guest, r):
    """Checked booking values from the form, or raise BookingError with what to fix."""
    f = request.form
    d = {'option_label': None, 'option_price': 0.0, 'addon_label': None, 'addon_price': 0.0}
    if service['kind'] == SV.FIXED:
        opts = SV.service_options(service)
        if opts:
            pick = next((o for o in opts if o['label'] == f.get('option')), None)
            if not pick:
                raise BookingError('Pick a size.')
            d['option_label'], d['option_price'] = pick['label'], pick['price']
        else:
            d['option_price'] = SV.money(service['price'])
        addon = SV.addon_product(conn, service)
        if addon and f.get('addon') == '1':
            d['addon_label'], d['addon_price'] = addon['name'], SV.money(addon['price'])
    else:
        d['item'] = (f.get('item') or '').strip()[:120]
        d['problem'] = (f.get('problem') or '').strip()[:500]
        if not d['item'] or not d['problem']:
            raise BookingError('Say what needs fixing and what is wrong with it.')
    d['customer_note'] = (f.get('note') or '').strip()[:300] or None
    d['contact_name'] = ' '.join((f.get('contact_name') or '').split())[:80]
    d['contact_phone'] = re.sub(r'[\s-]', '', f.get('contact_phone') or '')
    if len(d['contact_name']) < 2:
        raise BookingError('Enter your name.')
    if not re.match(KENYAN_PHONE_RE, d['contact_phone']):
        raise BookingError('Enter a phone number like 0712 345 678. The technician calls this number.')
    zone = next((z for z in zones if str(z['id']) == f.get('zone')), None)
    if not zone:
        raise BookingError('Pick your area.')
    if not zone['services_cover']:
        raise BookingError(f"We don't cover {zone['name']} yet. Ask on WhatsApp and we'll see what we can do.")
    d['zone_id'], d['zone_name'], d['travel_fee'] = zone['id'], zone['name'], SV.money(zone['travel_fee'])
    d['address'] = (f.get('address') or '').strip()[:300]
    d['landmark'] = (f.get('landmark') or '').strip()[:200] or None
    if not d['address']:
        raise BookingError('Enter the address (estate, road, building).')
    d['lat'], d['lng'] = addresses.parse_location(f.get('location'))
    d['day'], d['slot'] = (f.get('day') or '')[:10], (f.get('slot') or '')[:5]
    pay = f.get('pay') or 'deposit'
    if not mpesa_enabled():
        pay = 'none'
    elif not SV.upfront_for(service, r):
        pay = 'all' if pay == 'all' and service['kind'] == SV.FIXED else 'none'     # nothing due now unless they want to pay it all
    elif pay not in ('deposit', 'all', 'wallet'):
        pay = 'deposit'
    if pay == 'all' and service['kind'] == SV.REPAIR:
        pay = 'deposit'
    if pay == 'wallet' and guest:
        pay = 'deposit'
    d['pay'] = pay
    d['mpesa_phone'] = re.sub(r'[\s-]', '', f.get('mpesa_phone') or '') or d['contact_phone']
    if pay in ('deposit', 'all') and not re.match(KENYAN_PHONE_RE, d['mpesa_phone']):
        raise BookingError('Enter the M-Pesa number for the prompt, like 0712 345 678.')
    try:
        d['order_id'] = int(f.get('order_id') or 0) or None
    except ValueError:
        d['order_id'] = None
    return d


@bp.route('/services/<slug>/book', methods=['GET', 'POST'])
def book(slug):
    guest = not current_user.is_authenticated
    r = SV.rules()
    with get_db_connection() as conn:
        service = SV.get_service(conn, slug)
        if not service:
            abort(404)
        zones = SV.service_zones(conn)
        addon = SV.addon_product(conn, service)
        saved = addresses.list_for(conn, current_user.id) if not guest else []
        saved = [a for a in saved if not a.get('is_gift')]
        wallet_balance = BP.wallet_available(conn, current_user.id) if not guest else 0
        pre = {}
        if request.args.get('order', '').isdigit():
            pre = _prefill_from_order(conn, int(request.args['order']), service)
    if request.method == 'POST':
        token = request.form.get('token') or ''
        try:
            if guest:
                phone = re.sub(r'[\s-]', '', request.form.get('contact_phone') or '')
                if rate_limited('service_booking', phone or 'none', 5, 10):
                    raise BookingError('Several bookings were tried with this number in the last few minutes. Please wait a little.')
                if rate_limited('guest_booking_ip', client_ip(), GUEST_BOOKINGS_PER_NETWORK_PER_10_MIN, 10):
                    raise BookingError('Many bookings came from your network in the last few minutes. Please wait a little, or call us.')
                record_rate_event('guest_booking_ip', client_ip())
            with get_db_connection() as conn:
                d = _read_form(conn, service, zones, guest, r)
                if guest:
                    since = SV.utc_text(SV.now_local() - timedelta(days=1))
                    forms = guest_orders.phone_forms(d['contact_phone'])
                    open_n = conn.execute(f'''SELECT COUNT(*) FROM service_bookings b JOIN users u ON u.id = b.user_id
                                              WHERE u.is_guest = 1 AND b.created_at > ? AND b.status NOT IN ('cancelled', 'expired')
                                              AND b.contact_phone IN ({','.join('?' * len(forms))})''', (since, *forms)).fetchone()[0]
                    if open_n >= BOOKINGS_PER_PHONE_PER_DAY:
                        raise BookingError('This number already has several bookings today. Call or WhatsApp us to book more.')
                    record_rate_event('service_booking', d['contact_phone'])
                    d['user_id'] = guest_orders.create_guest(conn, d['contact_phone'])
                else:
                    d['user_id'] = current_user.id
                    if d['order_id'] and not conn.execute('SELECT 1 FROM orders WHERE id = ? AND user_id = ?',
                                                          (d['order_id'], current_user.id)).fetchone():
                        d['order_id'] = None
                if d.get('order_id') and guest:
                    d['order_id'] = None
                d['token'] = token or None
                booking_id = A.create(conn, service, d, r)
                _save_photos(conn, booking_id, 'customer', request.files.getlist('photos'))
                conn.commit()
        except BookingError as e:
            flash(str(e), 'danger')
            return _no_store(_book_page(service, zones, addon, saved, wallet_balance, r, pre, request.form)), 400
        except WalletError as e:
            flash(str(e), 'danger')
            return _no_store(_book_page(service, zones, addon, saved, wallet_balance, r, pre, request.form)), 400
        except IntegrityError:          # the same booking page sent twice
            with get_db_connection() as conn:
                row = conn.execute('SELECT id FROM service_bookings WHERE checkout_token = ?', (token,)).fetchone()
            if not row:
                raise
            SV.remember(row['id'])
            return redirect(url_for('services.booking_page', booking_id=row['id']))
        session.pop('booking_token', None)
        SV.remember(booking_id)
        if guest:
            guest_orders.remember_contact(d['contact_name'], d['contact_phone'])
        log_activity('Service booked', user_id=d['user_id'], details=f"{SV.booking_no(booking_id)} {service['name']}")
        with get_db_connection() as conn:
            b = SV.load(conn, booking_id)
        if b['status'] == SV.HELD:
            ok, reason = BP.start_prompt(booking_id, d['mpesa_phone'], 'upfront')
            if not ok:
                flash(f'M-Pesa could not start the payment: {reason}', 'danger')
            return redirect(url_for('services.pay_page', booking_id=booking_id, failed=None if ok else 1))
        A.booked_messages(b)
        return redirect(url_for('services.booking_page', booking_id=booking_id, new=1))
    return _no_store(_book_page(service, zones, addon, saved, wallet_balance, r, pre, None))


def _book_page(service, zones, addon, saved, wallet_balance, r, pre, form):
    guest = not current_user.is_authenticated
    with get_db_connection() as conn:
        avail = SV.availability(conn, service, r)
    if 'booking_token' not in session:
        import secrets
        session['booking_token'] = secrets.token_urlsafe(18)
    values = dict(pre)
    if guest and not form:
        name, phone = guest_orders.saved_contact()
        values.setdefault('contact_name', name or '')
        values.setdefault('contact_phone', phone or '')
    if form:
        values.update({k: form.get(k) for k in form.keys()})
        values['zone_id'] = int(form.get('zone')) if (form.get('zone') or '').isdigit() else None
    elif not guest and saved and 'address' not in values:
        a = saved[0]
        values.update({'contact_name': a['contact_name'], 'contact_phone': a['contact_phone'], 'zone_id': a['delivery_zone_id'],
                       'address': a['address'], 'landmark': a['landmark'] or '',
                       'location': f"{a['lat']},{a['lng']}" if a['lat'] is not None else '', 'saved_id': a['id']})
    elif not guest and 'contact_phone' not in values:
        values['contact_phone'] = getattr(current_user, 'phone', '') or ''
    free = SV.first_free_days(avail, 4)
    day = values.get('day') if values.get('day') in avail and not avail[values['day']]['full'] else (free[0] if free else None)
    chips = list(free)
    if day and day not in chips:
        chips = (chips[:3] + [day])
    opts = SV.service_options(service)
    option = values.get('option') if any(o['label'] == values.get('option') for o in opts) else (
        opts[1]['label'] if len(opts) > 2 else (opts[0]['label'] if opts else None))
    return render_template('services/book.html', service=service, options=opts, option=option, addon=addon, zones=zones,
                           covered=SV.covered_names(zones), saved=saved, guest=guest, wallet_balance=wallet_balance,
                           mpesa_on=mpesa_enabled(), rules=r, avail=avail, chips=chips, day=day,
                           months=SV.calendar_months(avail), closed_text=SV.closed_text(r), values=values,
                           first_day=SV.day_label(SV.first_day(r)), token=session['booking_token'],
                           upfront=SV.upfront_for(service, r), title=f"Book {service['name']}")


def _save_photos(conn, booking_id, who, files):
    have = conn.execute('SELECT COUNT(*) FROM booking_photos WHERE booking_id = ? AND who = ?', (booking_id, who)).fetchone()[0]
    saved = 0
    for f in files or []:
        if not f or not f.filename or have + saved >= SV.MAX_PHOTOS:
            continue
        if classify_proof_upload(f) != 'photo':
            continue
        conn.execute('INSERT INTO booking_photos (booking_id, who, path) VALUES (?, ?, ?)', (booking_id, who, save_proof_file(f)))
        saved += 1
    return saved


# ---------------------------------------------------------------- the customer's booking
def own_booking(view):
    """The booking's customer (logged in, or this browser booked/opened it), or staff."""
    @wraps(view)
    def wrapped(booking_id, *args, **kwargs):
        with get_db_connection() as conn:
            b = SV.load(conn, booking_id)
        if not b:
            abort(404)
        mine = (current_user.is_authenticated and b['user_id'] == current_user.id) or booking_id in SV.session_ids()
        if not mine and not is_staff():
            if not current_user.is_authenticated:
                return current_app.login_manager.unauthorized()
            abort(404)
        g.booking = b
        return view(booking_id, *args, **kwargs)
    return wrapped


@bp.route('/b/<token>')
def booking_link(token):
    """The booking link from the SMS: works on any phone, for guests too."""
    booking_id = SV.booking_from_customer_token(token)
    if not booking_id:
        flash('That booking link has expired. Log in, or ask us on WhatsApp.', 'warning')
        return redirect(url_for('services.services_page'))
    SV.remember(booking_id)
    return redirect(url_for('services.booking_page', booking_id=booking_id))


@bp.route('/bookings')
def my_bookings():
    ids = SV.session_ids()
    if not current_user.is_authenticated and not ids:
        return current_app.login_manager.unauthorized()
    with get_db_connection() as conn:
        where, args = [], []
        if current_user.is_authenticated:
            where.append('b.user_id = ?')
            args.append(current_user.id)
        if ids:
            where.append(f"b.id IN ({','.join('?' * len(ids))})")
            args.extend(ids)
        rows = conn.execute(SV.BOOKING_SELECT + f" WHERE ({' OR '.join(where)}) AND b.status != 'expired' ORDER BY b.day DESC, b.id DESC LIMIT 50",
                            args).fetchall()
    items = []
    for r in rows:
        b = dict(r)
        b['no'] = SV.booking_no(b)
        b['headline'] = SV.customer_status(b)
        b['when'] = SV.when_label(b)
        items.append(b)
    return _no_store(render_template('services/my_bookings.html', bookings=items, title='My bookings'))


@bp.route('/bookings/<int:booking_id>')
@own_booking
def booking_page(booking_id):
    r = SV.rules()
    with get_db_connection() as conn:
        b = g.booking
        evs = SV.events(conn, booking_id)
        lines = SV.quote_lines(conn, booking_id) if b['quote_status'] in ('sent', 'accepted', 'declined') else []
        avail = SV.availability(conn, SV.get_service(conn, b['service_id'], active_only=False), r, exclude_id=b['id']) \
            if b['status'] == SV.RETURN_VISIT else None
        order = conn.execute('SELECT id, ref FROM orders WHERE id = ?', (b['order_id'],)).fetchone() if b['order_id'] else None
    if b['status'] == SV.HELD:
        return redirect(url_for('services.pay_page', booking_id=booking_id))
    return _no_store(render_template(
        'services/booking.html', b=b, steps=SV.customer_steps(b, evs), lines=lines, total=SV.total_price(b), left=SV.balance(b),
        free_until=SV.free_change_label(b, r), free=SV.change_is_free(b, r), new=request.args.get('new') == '1',
        headline=SV.customer_status(b), when=SV.when_label(b), avail=avail,
        chips=SV.first_free_days(avail, 4) if avail else [], months=SV.calendar_months(avail) if avail else [],
        trouble=A.trouble_note(b), order=order, rules=r, can_change=b['status'] in (SV.REQUESTED, SV.CONFIRMED), title=f"Booking {b['no']}",
        guarantee_until=SV.guarantee_until(b, r), can_report=SV.can_report_problem(b, r)))


@bp.route('/bookings/<int:booking_id>/rate', methods=['POST'])
@own_booking
def rate(booking_id):
    try:
        with get_db_connection() as conn:
            A.rate(conn, SV.load(conn, booking_id), request.form.get('stars'), request.form.get('note'))
            conn.commit()
    except BookingError as e:
        flash(str(e), 'warning')
    else:
        flash('Thank you for rating the job.', 'success')
    return redirect(url_for('services.booking_page', booking_id=booking_id))


@bp.route('/bookings/<int:booking_id>/problem', methods=['POST'])
@own_booking
def report_problem(booking_id):
    """Report a problem under the guarantee: what's wrong and up to 4 photos. Staff book a free revisit."""
    try:
        with get_db_connection() as conn:
            b = SV.load(conn, booking_id)
            A.report_problem(conn, b, request.form.get('what'))
            _save_photos(conn, booking_id, 'problem', request.files.getlist('photos'))
            conn.commit()
            b = SV.load(conn, booking_id)
    except BookingError as e:
        flash(str(e), 'warning')
    else:
        A.problem_messages(b)
        flash("Thanks, we got it. We'll call you to book a free visit.", 'success')
    return redirect(url_for('services.booking_page', booking_id=booking_id))


@bp.route('/bookings/<int:booking_id>/pay', methods=['GET', 'POST'])
@own_booking
def pay_page(booking_id):
    """Waiting for the deposit / call-out prompt; or it failed: try again, another number, or the wallet."""
    b = g.booking
    back = redirect(url_for('services.pay_page', booking_id=booking_id))
    if b['status'] != SV.HELD:
        return redirect(url_for('services.booking_page', booking_id=booking_id))
    with get_db_connection() as conn:
        wallet_balance = BP.wallet_available(conn, b['user_id']) if not b['is_guest'] else 0
        last = conn.execute('''SELECT status FROM booking_payments WHERE booking_id = ? AND checkout_request_id IS NOT NULL
                                ORDER BY id DESC LIMIT 1''', (booking_id,)).fetchone()
        since = BP.seconds_since_last_prompt(conn, booking_id)
    amount = SV.upfront_left(b)
    if request.method == 'POST':
        if request.form.get('how') == 'wallet':
            try:
                with get_db_connection() as conn:
                    b = SV.load(conn, booking_id)
                    BP.pay_from_wallet(conn, b, amount)
                    A._move_status(conn, b, SV.REQUESTED, (SV.HELD,), hold_until=None, upfront_method='wallet')
                    SV.add_event(conn, booking_id, 'paid', f"{SV.upfront_word(b).capitalize()} KSh {amount:,.0f} paid from the shop wallet")
                    SV.refresh_payment(conn, booking_id)
                    conn.commit()
                    b = SV.load(conn, booking_id)
            except (WalletError, BookingError) as e:
                flash(str(e), 'danger')
                return back
            A.booked_messages(b)
            return redirect(url_for('services.booking_page', booking_id=booking_id, new=1))
        phone = re.sub(r'[\s-]', '', request.form.get('phone') or '')
        if not re.match(KENYAN_PHONE_RE, phone):
            flash('Enter a Safaricom number like 0712345678.', 'danger')
            return back
        if since is not None and since < BP.RESEND_AFTER_SECONDS and (last and last['status'] == BP.REQUESTED):
            flash('A prompt was just sent. Check your phone, or wait a moment to send another.', 'info')
            return back
        if rate_limited('stk_push', to_international(phone), 5, 10):
            flash('Several M-Pesa prompts were sent to that number in the last few minutes. Please wait a little.', 'warning')
            return back
        record_rate_event('stk_push', to_international(phone))
        ok, reason = BP.start_prompt(booking_id, phone, 'upfront')
        if ok:
            flash('Prompt sent. Check your phone and enter your M-Pesa PIN.', 'success')
        else:
            flash(f'M-Pesa could not start the payment: {reason}', 'danger')
        return redirect(url_for('services.pay_page', booking_id=booking_id, failed=None if ok else 1))
    failed = request.args.get('failed') == '1' or (last is not None and last['status'] in (BP.FAILED, BP.CANCELLED))
    hold_left = _seconds_left(b['hold_until'])
    return _no_store(render_template('services/pay.html', b=b, amount=amount, failed=failed, hold_left=hold_left,
                                     wallet_balance=wallet_balance, phone=b['contact_phone'], when=SV.when_label(b),
                                     title='Pay the deposit' if b['kind'] == SV.FIXED else 'Pay the call-out fee'))


def _seconds_left(utc_text):
    from datetime import datetime, timezone
    if not utc_text:
        return 0
    t = utc_text if not isinstance(utc_text, str) else datetime.strptime(utc_text[:19], '%Y-%m-%d %H:%M:%S')
    return max(0, int((t.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds()))


@bp.route('/bookings/<int:booking_id>/pay-status')
@own_booking
def pay_status(booking_id):
    with get_db_connection() as conn:
        b = SV.load(conn, booking_id)
        last = conn.execute('''SELECT status FROM booking_payments WHERE booking_id = ? AND checkout_request_id IS NOT NULL
                                ORDER BY id DESC LIMIT 1''', (booking_id,)).fetchone()
    resp = jsonify({'status': b['status'], 'held': b['status'] == SV.HELD, 'failed': bool(last and last['status'] in (BP.FAILED, BP.CANCELLED)),
                    'hold_left': _seconds_left(b['hold_until'])})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@bp.route('/bookings/<int:booking_id>/change', methods=['GET', 'POST'])
@own_booking
def change(booking_id):
    """Move or cancel. Free before the cut-off the evening before (money back to the wallet); later, one
    more move is allowed and the deposit or call-out is kept. Also where a part's return visit is booked."""
    b = g.booking
    r = SV.rules()
    if request.method == 'POST':
        action = request.form.get('action')
        try:
            with get_db_connection() as conn:
                b = SV.load(conn, booking_id)
                if action == 'move':
                    kind = A.move(conn, b, (request.form.get('day') or '')[:10], (request.form.get('slot') or '')[:5], 'customer', r=r)
                elif action == 'cancel':
                    reason = CANCEL_REASONS.get(request.form.get('reason'), '')
                    how, amount = A.cancel(conn, b, 'customer', reason, r=r)
                else:
                    abort(400)
                conn.commit()
                b = SV.load(conn, booking_id)
        except BookingError as e:
            flash(str(e), 'danger')
            return redirect(url_for('services.change', booking_id=booking_id))
        if action == 'move':
            A.moved_messages(b, kind)
            flash('Return visit booked.' if kind == 'return' else f"Moved to {SV.when_label(b)}." +
                  ('' if kind != 'kept' else f" It was after the free time, so the {SV.upfront_word(b)} is kept."), 'success')
        else:
            A.cancelled_messages(b, how, amount)
            flash('Your booking is cancelled.' + {'wallet': f' KSh {amount:,.0f} is back in your shop wallet.',
                                                 'owed': f" We'll send KSh {amount:,.0f} back to your M-Pesa."}.get(how, ''), 'success')
        log_activity(f'Customer {"moved" if action == "move" else "cancelled"} a booking', details=b['no'])
        return redirect(url_for('services.booking_page', booking_id=booking_id))
    if b['status'] not in (SV.REQUESTED, SV.CONFIRMED, SV.RETURN_VISIT):
        flash("This booking can't be changed here now. Call or WhatsApp us.", 'info')
        return redirect(url_for('services.booking_page', booking_id=booking_id))
    with get_db_connection() as conn:
        avail = SV.availability(conn, SV.get_service(conn, b['service_id'], active_only=False), r, exclude_id=b['id'])
    free = SV.change_is_free(b, r)
    net = SV.money((b['amount_paid'] or 0) - (b['refunded_amount'] or 0) - (b['refund_due'] or 0))
    return _no_store(render_template('services/change.html', b=b, rules=r, avail=avail, chips=SV.first_free_days(avail, 3),
                                     months=SV.calendar_months(avail), free=free, free_until=SV.free_change_label(b, r),
                                     refund_ok=A.refund_is_free(b, r), net=net, reasons=CANCEL_REASONS, when=SV.when_label(b),
                                     closed_text=SV.closed_text(r), title='Move or cancel'))


@bp.route('/bookings/<int:booking_id>/quote', methods=['POST'])
@own_booking
def answer_quote(booking_id):
    answer = request.form.get('answer')
    try:
        with get_db_connection() as conn:
            b = SV.load(conn, booking_id)
            if b['quote_status'] != 'sent':
                raise BookingError('This quote is not waiting for your answer.')
            if answer == 'accept':
                A.accept_quote(conn, b, 'customer', 'on your phone')
            elif answer == 'decline':
                A.decline_quote(conn, b, 'customer', 'on your phone')
            else:
                abort(400)
            conn.commit()
            b = SV.load(conn, booking_id)
    except BookingError as e:
        flash(str(e), 'danger')
        return redirect(url_for('services.booking_page', booking_id=booking_id))
    if answer == 'accept':
        A.accepted_messages(b, 'on your phone')
        flash('Thank you. The repair goes ahead.', 'success')
    else:
        A.declined_messages(b)
        flash('Quote declined. The item is left as it was.', 'info')
    return redirect(url_for('services.booking_page', booking_id=booking_id))


@bp.route('/bookings/<int:booking_id>/calendar.ics')
@own_booking
def calendar_file(booking_id):
    from datetime import datetime, timezone
    b = g.booking
    d = SV.parse_day(b['day'])
    a, z = SV.slot_hours(b['slot'])
    start = datetime(d.year, d.month, d.day, a, tzinfo=SV.SHOP_TZ).astimezone(timezone.utc)
    end = datetime(d.year, d.month, d.day, z, tzinfo=SV.SHOP_TZ).astimezone(timezone.utc)
    fmt = '%Y%m%dT%H%M%SZ'
    from shop.helpers import SITE_NAME
    body = '\r\n'.join(['BEGIN:VCALENDAR', 'VERSION:2.0', f'PRODID:-//{SITE_NAME}//Services//EN', 'BEGIN:VEVENT',
                        f"UID:booking-{b['id']}@{request.host}", f'DTSTAMP:{datetime.now(timezone.utc).strftime(fmt)}',
                        f'DTSTART:{start.strftime(fmt)}', f'DTEND:{end.strftime(fmt)}',
                        f"SUMMARY:{b['service_name']} ({b['no']})", f"LOCATION:{(b['address'] or '').replace(',', ' ')}",
                        f"DESCRIPTION:The technician calls before coming. {SV.customer_url(b['id'])}", 'END:VEVENT', 'END:VCALENDAR', ''])
    resp = current_app.response_class(body, mimetype='text/calendar')
    resp.headers['Content-Disposition'] = f"attachment; filename=booking-{b['no']}.ics"
    return resp


def _photo_response(booking_id, photo_id):
    with get_db_connection() as conn:
        row = conn.execute('SELECT path FROM booking_photos WHERE id = ? AND booking_id = ?', (photo_id, booking_id)).fetchone()
    path = proof_file_path(row['path']) if row else None
    if not path:
        abort(404)
    resp = send_file(path, max_age=0)
    resp.headers['Cache-Control'] = 'private, no-store'
    return resp


@bp.route('/bookings/<int:booking_id>/photo/<int:photo_id>')
@own_booking
def booking_photo(booking_id, photo_id):
    return _photo_response(booking_id, photo_id)


# ---------------------------------------------------------------- technician's job link
TROUBLE_PER_DAY = 6
ALREADY = {('on_way', SV.ON_WAY), ('on_way', SV.ARRIVED), ('arrived', SV.ARRIVED), ('finish', SV.DONE)}


def _please_call():
    """No alert phone or email is set, so staff only see it when they open the admin pages."""
    return '' if SV.staff_reachable() else ' Please also call or WhatsApp the shop now, so they see it.'


def _technician_prompt(b):
    """The M-Pesa prompt for what's left, to the customer's number or another one they pay from."""
    phone = re.sub(r'[\s-]', '', request.form.get('phone') or b['contact_phone'] or '')
    if not re.match(KENYAN_PHONE_RE, phone):
        raise BookingError('Enter a Safaricom number like 0712345678.')
    with get_db_connection() as conn:
        since = BP.seconds_since_last_prompt(conn, b['id'])
    if since is not None and since < BP.RESEND_AFTER_SECONDS:
        raise BookingError('A prompt was just sent. Give the customer a moment to answer it.')
    number = to_international(phone)
    if rate_limited('stk_push', number, 5, 10):
        raise BookingError('Several prompts were sent to that number in the last few minutes. Please wait a little.')
    record_rate_event('stk_push', number)
    amount = SV.balance(b)
    ok, reason = BP.start_prompt(b['id'], phone, 'balance')
    if not ok:
        raise BookingError(f'M-Pesa could not start the payment: {reason}')
    return f'M-Pesa prompt for KSh {amount:,.0f} sent to {phone}.'


def _technician_hello(b):
    """The WhatsApp message the technician sends the customer, filled in for the step they are at."""
    first = (b['contact_name'] or '').split(' ')[0]
    now = {SV.CONFIRMED: f"I'm coming for your booking {b['no']} ({b['service_name']}), {SV.when_label(b, False)}. Is that still fine?",
           SV.ON_WAY: f"I'm on my way for your booking {b['no']} ({b['service_name']})."}.get(b['status'], f"This is about your booking {b['no']} ({b['service_name']}).")
    return f"Hi {first}, I'm {(b['technician_name'] or '').split(' ')[0]} from {SITE_NAME}. {now}"


@bp.route('/job/<token>', methods=['GET', 'POST'])
def job_page(token):
    with get_db_connection() as conn:
        b = SV.booking_from_job_token(conn, token)
    if not b:
        return _no_store(render_template('services/job.html', expired=True, title='Job link expired')), 410
    who = b['technician_name']
    result = None
    if request.method == 'POST':
        action = request.form.get('action')
        try:
            msg = None
            pin = re.sub(r'[^0-9]', '', ''.join(request.form.getlist('pin')))
            if action == 'finish' and b['status'] != SV.DONE and len(pin) != 4:
                raise BookingError('Enter the 4 numbers of the PIN.')          # a slip of the finger is not a wrong guess
            if action == 'trouble' and rate_limited('job_trouble', f"booking:{b['id']}", TROUBLE_PER_DAY, 24 * 60):
                raise BookingError('The shop has your messages. Please call them.')
            if action == 'finish' and rate_limited('job_pin_fail', f"booking:{b['id']}", PIN_FAILS_PER_15_MIN, 15):
                raise BookingError('Too many wrong PINs. Wait 15 minutes, or ask the shop to confirm by phone.')
            with get_db_connection() as conn:
                b = SV.load(conn, b['id'])
                if (action, b['status']) in ALREADY:                             # a second tap, or the page reloaded
                    action = None
                elif action == 'on_way':
                    A.on_my_way(conn, b, who)
                elif action == 'arrived':
                    A.arrived(conn, b, who)
                elif action == 'no_pin':
                    if b['staff_call'] != A.NO_PIN:
                        A.ask_shop_to_call(conn, b, who)
                    else:
                        action = None
                    msg = "The shop will call the customer to confirm. You can leave once they've confirmed." + _please_call()
                elif action == 'finish':
                    pay = request.form.get('paid_by')
                    if A.can_finish(b) and SV.balance(b) > 0 and pay not in ('cash', 'mpesa', 'later'):
                        raise BookingError('Say if the customer paid you cash, or has not paid yet.')
                    saved = _save_photos(conn, b['id'], 'technician', request.files.getlist('photos'))
                    ok, text = A.finish_with_pin(conn, b, pin, pay, who)
                    if not ok:
                        conn.commit()
                        record_rate_event('job_pin_fail', f"booking:{b['id']}")
                        raise BookingError(text + (' Your photos are saved.' if saved else ''))
                    msg = text
                elif action == 'trouble':
                    trouble = request.form.get('reason')
                    if not A.report_trouble(conn, b, trouble, who):
                        action = None
                    msg = 'The shop will call the customer.' + _please_call() + ' You can still go on with the job if things change.'
                elif action == 'cash':
                    A.took_cash(conn, b, who)
                    msg = 'Saved. Hand the cash in to the shop.'
                elif action == 'prompt':
                    pass
                else:
                    abort(400)
                conn.commit()
                b = SV.load(conn, b['id'])
            if action == 'on_way':
                A.on_way_messages(b)
            elif action == 'arrived':
                A.arrived_messages(b)
            elif action == 'no_pin':
                SV.tell_staff(b, 'Technician asks you to confirm a job by phone (no PIN)')
            elif action == 'finish':
                A.done_messages(b)
            elif action == 'trouble':
                record_rate_event('job_trouble', f"booking:{b['id']}")
                A.trouble_messages(b, trouble)
            elif action == 'prompt':
                msg = _technician_prompt(b)
            if action:
                log_activity(f'Technician job step: {action}', details=f"{b['no']} by {who}")
            result = (True, msg) if msg else None
        except BookingError as e:
            result = (False, str(e))
            with get_db_connection() as conn:
                b = SV.load(conn, b['id'])
    with get_db_connection() as conn:
        evs = SV.events(conn, b['id'])
        pics = SV.photos(conn, b['id'])
        last = conn.execute('''SELECT status FROM booking_payments WHERE booking_id = ? AND checkout_request_id IS NOT NULL AND purpose = 'balance'
                               ORDER BY id DESC LIMIT 1''', (b['id'],)).fetchone()
    step = {e['kind']: e for e in evs}
    return _no_store(render_template('services/job.html', b=b, token=token, result=result, step=step, photos=pics, reasons=A.TROUBLE, no_pin=A.NO_PIN,
                                     prompt=last['status'] if last else None, sms_on=sms_enabled(), is_today=b['day'] == SV.today().isoformat(),
                                     hello=_technician_hello(b), my_photos=sum(1 for p in pics if p['who'] == 'technician'),
                                     left=SV.balance(b), can_finish=A.can_finish(b), mpesa_on=mpesa_enabled(),
                                     when=SV.when_label(b), wa=SV.whatsapp_number(b['contact_phone']), back=team_page.back_link(),
                                     title=f"Job {b['no']}"))


def lines_typed(f):
    return list(zip(f.getlist('line_label'), f.getlist('line_kind'), f.getlist('line_amount')))[:12]


@bp.route('/job/<token>/quote', methods=['GET', 'POST'])
def job_quote(token):
    with get_db_connection() as conn:
        b = SV.booking_from_job_token(conn, token)
    if not b:
        return _no_store(render_template('services/job.html', expired=True, title='Job link expired')), 410
    if b['kind'] != SV.REPAIR or b['status'] != SV.ARRIVED or b['quote_status'] in ('accepted', 'declined'):
        return redirect(url_for('services.job_page', token=token))
    who = b['technician_name']
    error = None
    if request.method == 'POST':
        f = request.form
        lines = lines_typed(f)
        answer = f.get('answer')
        try:
            with get_db_connection() as conn:
                b = SV.load(conn, b['id'])
                status = A.save_quote(conn, b, lines, f.get('found'), f.get('where'), f.get('warranty_work'), f.get('warranty_part'), who,
                                      declined=answer == 'declined')
                b = SV.load(conn, b['id'])
                if status == 'check':
                    answer = 'check'
                elif answer == 'send':
                    A.send_quote(conn, b, who)
                elif answer == 'accepted':
                    A.accept_quote(conn, b, who, 'in person')
                elif answer == 'declined':
                    A.decline_quote(conn, b, who, 'in person')
                conn.commit()
                b = SV.load(conn, b['id'])
        except BookingError as e:
            error = str(e)
        else:
            if answer == 'check':
                SV.tell_staff(b, 'A repair quote is over the limit: check it')
                flash('The quote is over the shop limit, so the shop checks it before it goes to the customer.' + _please_call(), 'info')
            elif answer == 'send':
                A.quote_messages(b)
                flash("Quote sent to the customer's phone." if sms_enabled() else
                      'The quote is on the customer\'s booking page. Ask them to open it, or take their answer in person.', 'success')
            elif answer == 'accepted':
                A.accepted_messages(b, 'in person')
                flash('Accepted. Go ahead with the repair.' if b['quote_where'] == 'here' else 'Accepted. The shop takes it from here.', 'success')
            elif answer == 'declined':
                A.declined_messages(b)
                left = SV.balance(b)
                flash('Declined. Leave the item as it was.' + (f' Collect the call-out fee: KSh {left:,.0f}.' if left > 0 else ''), 'info')
            log_activity('Technician wrote a quote', details=f"{b['no']} by {who}, {answer}")
            return redirect(url_for('services.job_page', token=token))
    with get_db_connection() as conn:
        lines = SV.quote_lines(conn, b['id'])
    if error:            # show what they typed again, not what was saved before
        lines = [{'label': label, 'kind': kind, 'amount': amount} for label, kind, amount in lines_typed(request.form)]
    return _no_store(render_template('services/job_quote.html', b=b, token=token, lines=lines, error=error, rules=SV.rules(), sms_on=sms_enabled(),
                                     form=request.form if request.method == 'POST' else None, title=f"Quote for {b['no']}"))


@bp.route('/job/<token>/photo/<int:photo_id>')
def job_photo(token, photo_id):
    with get_db_connection() as conn:
        b = SV.booking_from_job_token(conn, token)
    if not b:
        abort(404)
    return _photo_response(b['id'], photo_id)
