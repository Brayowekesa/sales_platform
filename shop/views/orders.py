"""Checkout, M-Pesa callback and the customer's orders."""
from shop.delivery import FAIL_REASONS, order_from_rider_token, proof_file_path, report_failed_delivery
import ipaddress
import hmac
import re
import secrets
from functools import wraps
from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from flask_login import current_user, login_required
from shop import addresses, alerts, guest_cart, guest_orders, referrals, returns
from shop.jobs import close_deals_from_web
from shop.categories import ACTIVE
from shop.db import IntegrityError, get_db_connection
from shop.extensions import csrf
from shop.forms import CheckoutForm
from shop.helpers import active_delivery_zones, localtime_filter, order_no, public_url
from shop.deals import deal_info
from shop.views import team as team_page
from shop.views.cart import cart_lines
from shop.gifts import GIFT_ORDERS_PER_DAY, gift_message_problem, order_from_gift_token, recipient_sms
from shop.notifications import notify_order_event, send_sms, sms_enabled, to_international
from shop import checkout as checkout_service, order_services, payment_records, promos, services as SV, statuses as S, team, wallet
from shop.checkout import AlreadyOrdered
from shop.order_money import to_collect
from shop.payments import WALLET_PAYMENT, CheckoutError, mpesa_enabled, payment_methods, confirm_delivery_with_pin, lipa_na_mpesa_stk_push, mpesa_callback_signature, order_progress, record_order_status, release_order_stock
from shop.security import client_ip, log_activity, rate_limited, record_rate_event, utc_minutes_ago


bp = Blueprint('orders', __name__)

# Placing orders: at most this many tries per customer, and M-Pesa prompts per phone, in 10 minutes
CHECKOUT_TRIES_PER_10_MIN = 5
STK_PROMPTS_PER_PHONE_PER_10_MIN = 5
# Guests: tries are counted per phone number (above), and per network with a looser limit, because many
# phones on one mobile network can share an address
GUEST_TRIES_PER_NETWORK_PER_10_MIN = 30
GUEST_RETURN_NOTE = 'To return an item from this order, contact us and mention the order number - or create an account to ask from here.'


def is_guest_visitor():
    return not current_user.is_authenticated


def own_order_required(view):
    """The order's own customer only: a logged-in customer sees their own orders; a visitor sees the guest
    orders this browser placed or opened with its tracking link (shop/guest_orders.py). Sets g.order_owner."""
    @wraps(view)
    def wrapped(order_id, *args, **kwargs):
        with get_db_connection() as conn:
            owner = None
            if current_user.is_authenticated and conn.execute(
                    'SELECT 1 FROM orders WHERE id = ? AND user_id = ?', (order_id, current_user.id)).fetchone():
                owner = current_user.id
            if owner is None:
                owner = guest_orders.owner_if_viewable(conn, order_id)
        if owner is None:
            if not current_user.is_authenticated:
                return current_app.login_manager.unauthorized()
            owner = current_user.id          # not theirs: the view answers "not found" as before
        g.order_owner = owner
        return view(order_id, *args, **kwargs)
    return wrapped


def is_staff():
    return bool(getattr(current_user, 'is_admin', False))


def checkout_token():
    """One token per checkout page; the order is saved with it, so a second tap finds the first order."""
    if not session.get('checkout_token'):
        session['checkout_token'] = secrets.token_urlsafe(24)
    return session['checkout_token']


def order_for_token(conn, user_id, token):
    """The order already made from this checkout page. user_id None: a guest's (the token is a secret
    kept in that visitor's session, so it alone identifies their order)."""
    if not token:
        return None
    if user_id is None:
        row = conn.execute('''SELECT o.id FROM orders o JOIN users u ON u.id = o.user_id
                              WHERE o.checkout_token = ? AND u.is_guest = 1''', (token,)).fetchone()
    else:
        row = conn.execute('SELECT id FROM orders WHERE checkout_token = ? AND user_id = ?', (token, user_id)).fetchone()
    return row['id'] if row else None


def already_placed(order_id):
    if is_guest_visitor():
        guest_orders.remember(order_id)
    flash('Your order was already placed - here it is.', 'info')
    return redirect(url_for('orders.order_details', order_id=order_id))


@bp.route('/checkout', methods=['GET', 'POST'])
def checkout():
    """Checkout for customers with an account and, with just a name and phone, for guests."""
    guest = is_guest_visitor()
    viewer_id = None if guest else current_user.id
    form = CheckoutForm()
    posted_token = (request.form.get('checkout_token') or '')[:64] if request.method == 'POST' else ''
    with get_db_connection() as conn:
        earlier = order_for_token(conn, viewer_id, posted_token)
        cart_items_raw = cart_lines(conn, viewer_id)
        service_all = order_services.lines_for_cart(conn, cart_items_raw)
        if guest:
            last_name, saved_phone = guest_orders.saved_contact()      # from a guest order in this browser
            saved_addresses = []
        else:
            saved_phone = conn.execute('SELECT phone FROM users WHERE id = ?', (current_user.id,)).fetchone()['phone']
            # The name they used last time (a real name, not the username); gift orders hold the recipient's name instead
            last_order = conn.execute('''SELECT contact_name, sender_name, is_gift FROM orders WHERE user_id = ?
                                         ORDER BY order_date DESC, id DESC LIMIT 1''', (current_user.id,)).fetchone()
            saved_addresses = addresses.list_for(conn, current_user.id)
            last_name = (last_order['sender_name'] if last_order['is_gift'] else last_order['contact_name']) if last_order else None

    if earlier:      # a second tap (or a refresh) of a checkout page whose order is already made
        return already_placed(earlier)
    if not cart_items_raw:
        just_placed = session.pop('just_placed', None)
        with get_db_connection() as conn:       # the Back button after ordering: their order, not "your cart is empty"
            mine = just_placed and (viewer_id is None and guest_orders.owner_if_viewable(conn, just_placed) or conn.execute(
                'SELECT 1 FROM orders WHERE id = ? AND user_id = ? AND order_date > ?', (just_placed, viewer_id, utc_minutes_ago(30))).fetchone())
        if mine:
            return already_placed(just_placed)
        flash('Your cart is empty. Add some products before checking out!', 'warning')
        return redirect(url_for('store.index'))

    # Validate stock for all cart items before proceeding
    for item in cart_items_raw:
        if item['problem'] == 'choose':
            flash(f"{item['name']} now comes in different sizes/colours - please remove it from your cart and choose one.", 'warning')
            return redirect(url_for('cart.view_cart'))
        if item['problem'] == 'unavailable':
            flash(f"{item['name']} is no longer sold. Please remove it from your cart.", 'warning')
            return redirect(url_for('cart.view_cart'))
        if item['problem'] == 'gone':
            flash(f"{item['name']} ({item['variant_label']}) is no longer available. Please remove it from your cart.", 'warning')
            return redirect(url_for('cart.view_cart'))
        if item['quantity'] > item['stock']:
            what = f"{item['name']} ({item['variant_label']})" if item['variant_label'] else item['name']
            flash(f"{what} just sold out. Remove it from your cart to order the rest." if item['stock'] <= 0 else
                  f"Only {item['stock']} of {what} left. Please lower the quantity in your cart.", 'danger')
            return redirect(url_for('cart.view_cart'))

    zones = active_delivery_zones()
    zones_by_id = {str(z['id']): z for z in zones}

    # Saved addresses (Home, Office, Mum's place): the page fills the fields when one is picked; here we
    # only accept the customer's own, and fill anything left empty (e.g. no JavaScript)
    picked = None
    picked_id = (request.form.get('saved_address_id') or '').strip() if request.method == 'POST' else ''
    bad_pick = False
    if picked_id:
        picked = next((a for a in saved_addresses if str(a['id']) == picked_id), None)
        bad_pick = picked is None
    elif request.method == 'GET' and saved_addresses and saved_addresses[0]['is_default']:
        picked = saved_addresses[0]
    if picked:
        if request.method == 'GET':
            form.is_gift.data = bool(picked['is_gift'])
        has_pin = picked['lat'] is not None and picked['lng'] is not None
        fill = [('shipping_address', picked['address']), ('landmark', picked['landmark']),
                ('location', f"{picked['lat']:.6f},{picked['lng']:.6f}" if has_pin else None),
                ('recipient_name' if form.is_gift.data else 'contact_name', picked['contact_name']),
                ('recipient_phone' if form.is_gift.data else 'contact_phone', picked['contact_phone'])]
        if str(picked['delivery_zone_id']) in zones_by_id:
            fill.append(('delivery_zone', str(picked['delivery_zone_id'])))
        for name, value in fill:
            if value and not (form[name].data or '').strip():
                form[name].data = value
    # No saved address filled in: start with the area of their last order (the page says so, and they can change it)
    last_area = None
    if request.method == 'GET' and not picked:
        with get_db_connection() as conn:
            last_area = guest_orders.last_area(zones) if guest else addresses.last_area(conn, viewer_id, zones)
        form.delivery_zone.data = str(last_area['id']) if last_area else form.delivery_zone.data
    chosen_address_id = str(picked['id']) if picked else ''
    selected_zone = zones_by_id.get(form.delivery_zone.data or '')
    service_lines, service_travel, service_note = order_services.priced(service_all, selected_zone)

    # Promo code: typed at checkout, or saved from a shared link (/promo/KARIBU10)
    if request.method == 'POST' and request.form.get('remove_promo'):
        form.promo_code.data = ''
        session.pop('promo_code', None)
    elif request.method == 'GET' and session.get('promo_code'):
        form.promo_code.data = session['promo_code']
    code = promos.normalise(form.promo_code.data)
    if code:
        form.promo_code.data = code
    # Prices: store credit is used unless they untick it; the wallet only when they tick it
    # (a guest has no credit or wallet; their promo code is counted by the phone number they typed)
    q = checkout_service.quote(viewer_id, cart_items_raw, selected_zone, code,
                               use_credit=request.method == 'GET' or bool(request.form.get('use_credit')),
                               use_wallet=request.method == 'POST' and bool(request.form.get('use_wallet')),
                               guest_phone=(form.contact_phone.data or None) if guest and request.method == 'POST' else None,
                               services=service_lines, service_travel=service_travel)
    if code and q.promo:
        session['promo_code'] = code
    elif code:
        session.pop('promo_code', None)
    subtotal, delivery_fee, total_amount = q.subtotal, q.delivery_fee, q.total
    promo, promo_error, discount, wallet_used, paid_by_wallet = q.promo, q.promo_error, q.discount, q.wallet_used, q.paid_by_wallet
    if paid_by_wallet:
        form.payment_method.data = WALLET_PAYMENT          # nothing left to pay, so no payment choice is needed

    if request.method == 'GET':
        # Pre-fill from the customer's account and last order
        form.contact_name.data = form.contact_name.data or last_name or (None if guest else current_user.username)
        form.contact_phone.data = form.contact_phone.data or saved_phone

    phone_gift = 0
    if not guest:
        with get_db_connection() as conn:
            phone_gift = referrals.invite_amount() if referrals.waiting_for_phone(conn, current_user.id) else 0
    has_deal = any(i['deal'] for i in cart_items_raw)      # Pamoja deals are paid upfront (M-Pesa or wallet)

    def show_form():
        return render_template('checkout.html', form=form, phone_gift=phone_gift, has_deal=has_deal, cart_items=cart_items_raw, subtotal=subtotal,
                               delivery_fee=delivery_fee, total_amount=total_amount, zones=zones,
                               selected_zone=selected_zone, last_area=last_area, mpesa_on=mpesa_enabled(), title='Checkout',
                               promo=promo, promo_text=promos.describe(promo) if promo else None, promo_error=promo_error,
                               items_off=q.items_off, free_delivery=q.free_delivery, discount=discount,
                               credit_available=q.credit_available, credit_possible=q.credit_possible, credit_note=q.credit_note,
                               use_credit=q.use_credit, credit_used=q.credit_used,
                               wallet_available=q.wallet_available, wallet_possible=q.wallet_possible, use_wallet=q.use_wallet,
                               wallet_used=wallet_used, paid_by_wallet=paid_by_wallet, still_to_pay=q.still_to_pay,
                               saved_addresses=saved_addresses, chosen_address_id=chosen_address_id,
                               label_suggestions=addresses.LABEL_SUGGESTIONS, gift_label_suggestions=addresses.GIFT_LABEL_SUGGESTIONS,
                               can_save_more=len(saved_addresses) < addresses.MAX_PER_USER,
                               checkout_token=checkout_token(), guest=guest, sms_on=sms_enabled(),
                               service_all=service_all, service_lines=service_lines, service_fee=q.service_fee,
                               services_sum=sum(s['price'] for s in service_all), service_note=service_note)

    if request.method == 'POST' and (request.form.get('apply_promo') or request.form.get('remove_promo')):
        # "Apply" / "Remove" only recalculates the page; nothing is ordered yet
        if promo:
            flash(f"Code {promo['code']} applied: {promos.describe(promo)}.", 'success')
        return show_form()

    if request.method == 'POST':
        # Fields that are hidden for their choices can't hold the order up (e.g. half a number typed before
        # "Send to someone else" was unticked): there would be nothing on the page to correct
        unused = ([] if form.is_gift.data else ['recipient_name', 'recipient_phone', 'gift_message']) \
            + ([] if form.payment_method.data == checkout_service.MPESA else ['phone_number']) \
            + (['shipping_address', 'landmark', 'location'] if selected_zone and selected_zone['kind'] == 'pickup' else [])
        for name in unused:
            form[name].data, form[name].raw_data = '', []
    # Everything that is missing is pointed out at once, not one thing per try
    valid = form.validate_on_submit()
    # A deal while M-Pesa is off: there is no payment to choose on the page, so say how the wallet pays instead
    wallet_only = has_deal and not paid_by_wallet and not mpesa_enabled()
    wallet_help = checkout_service.deal_wallet_help(q.wallet_available, wallet.money(total_amount + wallet_used)) if wallet_only else None
    if wallet_only and form.payment_method.errors:
        form.payment_method.errors = [wallet_help]
    if request.method == 'POST' and not bad_pick and add_delivery_errors(form, selected_zone):
        return show_form()
    if valid:
        dropped_code = None
        if promo_error:
            if request.form.get('promo_shown') == code:
                # The page they pressed showed this code's discount in the total, so the total has gone up:
                # show the new total first. The box is emptied, so pressing Place order again goes ahead.
                form.promo_code.data = ''
                session.pop('promo_code', None)
                form.promo_code.errors.append(f'{promo_error} The total is now without code {code}. '
                                              'Press Place order to go ahead.')
                return show_form()
            # A code typed but not applied: the total they saw never had its discount, so a code that
            # doesn't apply doesn't stop the order. It goes through at that total, and we say so.
            dropped_code = code
        seen = seen_total(request.form.get('seen_total'))
        if seen is not None and wallet.money(total_amount - seen) >= 1:
            # A price or delivery fee went up while the page was open, or credit was used elsewhere: they agree first
            flash(f'The total is now KSh {total_amount:,.0f}. It was KSh {seen:,.0f} when you opened this page. '
                  'Nothing is ordered yet: press Place order to go ahead.', 'warning')
            return show_form()
        if bad_pick:
            flash('That saved address is not on your account. Please choose one of yours or enter the address.', 'danger')
            return show_form()
        payment_method = WALLET_PAYMENT if paid_by_wallet else form.payment_method.data
        if not paid_by_wallet and total_amount <= 0 and not has_deal:
            # A code (and credit) covered everything, e.g. KSh 1,000 off a KSh 650 item at a pickup point:
            # there is nothing to pay, so no M-Pesa prompt (Safaricom refuses KSh 0 and the order would fail)
            payment_method = checkout_service.COD
        shipping_address = (form.shipping_address.data or '').strip()
        if wallet_only:
            form.payment_method.errors = [wallet_help]
            return show_form()
        if not paid_by_wallet and payment_method not in payment_methods():
            flash('Please choose Cash on Delivery or Lipa na M-Pesa.' if mpesa_enabled()
                  else 'Please choose Cash on Delivery - online M-Pesa payment is not available yet.', 'danger')
            return show_form()
        if has_deal and not paid_by_wallet and payment_method != checkout_service.MPESA:
            flash(checkout_service.DEAL_PAY_UPFRONT, 'warning')
            return show_form()
        is_pickup = selected_zone['kind'] == 'pickup'
        landmark = (form.landmark.data or '').strip() or None
        lat = lng = None
        if form.location.data and not is_pickup:
            try:
                lat, lng = (float(v) for v in form.location.data.split(','))
                if not (-90 <= lat <= 90 and -180 <= lng <= 180):
                    lat = lng = None
            except ValueError:
                lat = lng = None
        if is_pickup:
            landmark = None
            shipping_address = f"Pickup: {selected_zone['name']}"
        contact_phone = form.contact_phone.data
        per_deal = {}
        for item in cart_items_raw:   # sizes of one deal product count together towards the limit
            if item['deal']:
                per_deal[item['deal_id']] = per_deal.get(item['deal_id'], 0) + item['quantity']
        for item in cart_items_raw:
            if item['deal'] and per_deal[item['deal_id']] > item['deal']['left_for_me']:
                had = item['deal']['max_per_buyer'] - item['deal']['left_for_me']
                flash(f"The Pamoja deal for {item['name']} allows {item['deal']['max_per_buyer']} per person"
                      + (f' and you have already ordered {had}' if had else '')
                      + (' - please lower the quantity in your cart.' if item['deal']['left_for_me'] else ' - please remove it from your cart.'), 'warning')
                return redirect(url_for('cart.view_cart'))
        # Tuma kwa Mama: the recipient becomes the order's contact (rider calls them, they get the PIN)
        is_gift = bool(form.is_gift.data)
        receiver_name, receiver_phone = form.contact_name.data.strip(), contact_phone
        sender_name = sender_phone = gift_message = None
        if is_gift:
            receiver_name = (form.recipient_name.data or '').strip()
            receiver_phone = form.recipient_phone.data or ''
            sender_name, sender_phone = form.contact_name.data.strip(), contact_phone
            gift_message = (form.gift_message.data or '').strip() or None
            problem = gift_message_problem(gift_message)
            if problem:
                form.gift_message.errors.append(problem)
                return show_form()
            with get_db_connection() as conn:
                if guest:       # a guest's gift orders are counted by the sender's phone number
                    recent = guest_orders.gift_orders_today(conn, contact_phone, utc_minutes_ago(24 * 60))
                else:
                    recent = conn.execute('SELECT COUNT(*) FROM orders WHERE user_id = ? AND is_gift = 1 AND order_date > ?',
                                          (current_user.id, utc_minutes_ago(24 * 60))).fetchone()[0]
            if recent >= GIFT_ORDERS_PER_DAY:
                flash(f"You can send up to {GIFT_ORDERS_PER_DAY} gift orders a day. Please try again tomorrow, or contact us.", 'warning')
                return show_form()
        mpesa_phone = None
        if payment_method == 'Lipa na M-Pesa':
            mpesa_phone = form.phone_number.data or contact_phone
            if not re.match(r'^(?:\+?254|0)[17]\d{8}$', mpesa_phone or ''):
                flash('Enter the M-Pesa number to send the payment prompt to.', 'danger')
                return show_form()
        # Limit tries: stops scripted orders tying up stock and M-Pesa prompts flooding someone's phone
        tries_key = f'guest:{to_international(contact_phone)}' if guest else str(current_user.id)
        if rate_limited('checkout', tries_key, CHECKOUT_TRIES_PER_10_MIN, 10) or (
                guest and rate_limited('guest_checkout_ip', client_ip(), GUEST_TRIES_PER_NETWORK_PER_10_MIN, 10)):
            flash('You have tried to place several orders in a few minutes. Please wait a little and try again'
                  + ('.' if guest else ', or check My Orders - your order may already be there.'), 'warning')
            return show_form()
        if guest:
            with get_db_connection() as conn:
                open_today = guest_orders.open_guest_orders_today(conn, contact_phone, utc_minutes_ago(24 * 60))
            if open_today >= guest_orders.GUEST_ORDERS_PER_PHONE_PER_DAY:
                flash(f'This phone number already has {open_today} orders today without an account. To order more, '
                      'please create an account or contact us.', 'warning')
                return show_form()
        if mpesa_phone and rate_limited('stk_push', to_international(mpesa_phone), STK_PROMPTS_PER_PHONE_PER_10_MIN, 10):
            flash('Several M-Pesa prompts were sent to that number in the last few minutes. Please wait a little, '
                  'or choose Cash on Delivery.', 'warning')
            return show_form()
        record_rate_event('checkout', tries_key)
        if guest:
            record_rate_event('guest_checkout_ip', client_ip())
        if mpesa_phone:
            record_rate_event('stk_push', to_international(mpesa_phone))
        token = posted_token or None
        details = {'shipping_address': shipping_address, 'receiver_name': receiver_name, 'receiver_phone': receiver_phone,
                   'is_pickup': is_pickup, 'zone_name': selected_zone['name'], 'landmark': landmark, 'lat': lat, 'lng': lng,
                   'is_gift': is_gift, 'sender_name': sender_name, 'sender_phone': sender_phone, 'gift_message': gift_message,
                   'contact_phone': contact_phone}
        conn = get_db_connection()
        saved = False
        try:
            with conn:      # one transaction: commits if the order is saved, rolls back on any problem
                # a guest's order gets its own guest customer row, made in the same transaction
                owner_id = guest_orders.create_guest(conn, contact_phone) if guest else current_user.id
                order_id = checkout_service.place_order(conn, owner_id, q, details, payment_method, token, guest=guest)

            saved = True
            session.pop('promo_code', None)
            session['just_placed'] = order_id
            session.pop('checkout_token', None)       # the next checkout gets a fresh one
            order_services.clear()
            if guest:
                guest_cart.clear()
                guest_orders.remember(order_id)
                guest_orders.remember_contact(form.contact_name.data.strip(), contact_phone, None if is_gift else selected_zone['id'])
            if dropped_code:
                flash(f'Your order is placed without code {dropped_code}. {promo_error}', 'warning')
            saved_as, save_problem = (None, None) if guest else remember_address(form, picked, is_pickup, {
                'contact_name': receiver_name, 'contact_phone': receiver_phone, 'delivery_zone_id': selected_zone['id'],
                'address': shipping_address, 'landmark': landmark, 'lat': lat, 'lng': lng, 'is_gift': is_gift})
            if saved_as:
                flash(f'Address saved as {saved_as} for your next order.', 'success')
            elif save_problem:
                flash(f'Your order is placed, but the address was not saved: {save_problem}', 'warning')
            log_activity("Order placed" + (" (guest checkout)" if guest else ""), user_id=owner_id,
                         details=f"Order ID: {order_id}, Total: {total_amount}, Payment: {payment_method}"
                         + (f", Code: {promo['code']} (-{discount})" if promo else '')
                         + (f", Wallet: {wallet_used}" if wallet_used else ''))
            if payment_method == 'Lipa na M-Pesa':
                # The prompt is sent after the order is saved, so no database locks are held while M-Pesa answers
                ok, reason = checkout_service.start_mpesa(order_id, mpesa_phone, lipa_na_mpesa_stk_push)
                if not ok:
                    flash(f"M-Pesa could not start the payment: {reason} Your order is saved - try again below, "
                          f"or switch to cash on delivery.", 'danger')
                    log_activity("M-Pesa prompt failed", user_id=owner_id, details=f"Order ID: {order_id}, {reason}")
                    return redirect(url_for('orders.order_details', order_id=order_id))
            notify_order_event(order_id, 'placed')
            alerts.order_event(order_id, 'new_order')
            return redirect(url_for('orders.order_details', order_id=order_id, placed=1))

        except AlreadyOrdered:
            return already_placed_by_other_tap(token)
        except IntegrityError:
            # Same token as an order made a moment ago by another tap: show that order instead of an error
            with get_db_connection() as c2:
                earlier = order_for_token(c2, viewer_id, token)
            if earlier:
                return already_placed(earlier)
            current_app.logger.error('Checkout failed on a database constraint', exc_info=True)
            flash('Sorry, something went wrong while placing your order. Please try again.', 'danger')
            return show_form()
        except CheckoutError as ce: # Problem the customer can fix (stock, credit or wallet changed, code used up)
            flash(str(ce), 'danger')
            log_activity("Order placement failed", user_id=viewer_id, details=str(ce))
            return show_form()
        except Exception as e:
            # conn.rollback() is handled by 'with conn:'
            current_app.logger.exception(f"Checkout failed: {e}")
            if saved:       # only something after it went wrong (an address, a message): never ask them to order again
                flash('Your order is placed.' + (' If no M-Pesa prompt comes, you can send it again below.'
                                                 if payment_method == checkout_service.MPESA else ''), 'success')
                return redirect(url_for('orders.order_details', order_id=order_id))
            flash('Sorry, something went wrong while placing your order. Please try again.', 'danger')
            log_activity("Order placement failed", user_id=viewer_id, details=str(e))
            return show_form()
        finally:
            conn.close() # Close connection explicitly if not using global app context connection management

    # GET request or form validation failed
    return show_form()


def add_delivery_errors(form, zone):
    """What the form's own checks can't know: the address (not for pickup) and the person a gift goes to.
    Adds the errors to the fields; True when there are any."""
    before = sum(len(f.errors) for f in form)
    if not zone and not form.delivery_zone.errors:
        form.delivery_zone.errors.append('Please choose a delivery area or pickup point.')
    if zone and zone['kind'] != 'pickup' and len((form.shipping_address.data or '').strip()) < 5 and not form.shipping_address.errors:
        form.shipping_address.errors.append('Please enter your delivery address (street, building, town).')
    if form.is_gift.data:
        phone = form.recipient_phone.data or ''
        if not (form.recipient_name.data or '').strip():
            form.recipient_name.errors.append("Please enter the name of the person you're sending to.")
        if form.recipient_phone.errors:
            pass
        elif not phone:
            form.recipient_phone.errors.append('We need their phone number to deliver and send them updates.')
        elif to_international(phone) == to_international(form.contact_phone.data or ''):
            form.recipient_phone.errors.append("That's your own number - enter the recipient's phone.")
    return sum(len(f.errors) for f in form) > before


def seen_total(text):
    """The total the page showed when they pressed Place order, or None (no JavaScript, or not a number)."""
    return float(text) if re.fullmatch(r'\d{1,9}(\.\d{1,4})?', text or '') else None


def already_placed_by_other_tap(token):
    with get_db_connection() as conn:
        earlier = order_for_token(conn, None if is_guest_visitor() else current_user.id, token)
    if earlier:
        return already_placed(earlier)
    flash('Your order was already placed - you can find it in My Orders.', 'info')
    return redirect(url_for('orders.order_history'))


def remember_address(form, picked, is_pickup, details):
    """After an order is placed: note that a saved address was used, and save the new one if asked.
    Returns (the label it was saved as, a problem to show); never fails the order."""
    if is_pickup or not (picked or form.save_address.data):
        return None, None
    label = (form.save_label.data or '').strip() or (details['contact_name'] if details['is_gift'] else 'Home')
    saved_as = problem = None
    try:
        with get_db_connection() as conn:
            if picked:
                addresses.mark_used(conn, current_user.id, picked['id'])
            if form.save_address.data:
                try:
                    address_id = addresses.save(conn, current_user.id, {**details, 'label': label})
                    addresses.mark_used(conn, current_user.id, address_id)
                    saved_as = addresses.get(conn, current_user.id, address_id)['label']
                except addresses.AddressError as e:
                    problem = str(e)
    except Exception as e:
        current_app.logger.exception(f'Saving the delivery address failed: {e}')
        problem = 'please try again from your account page.'
    return saved_as, problem


@bp.route('/promo/<code>')
def promo_link(code):
    """Shareable link (Instagram, WhatsApp): remembers the code and applies it at checkout."""
    code = promos.normalise(code)
    with get_db_connection() as conn:
        promo = promos.find(conn, code)
    if promo and promos.status(promo)[0] in ('Active', 'Scheduled'):
        session['promo_code'] = promo['code']
        starts = localtime_filter(promo['starts_at']) if promos.status(promo)[0] == 'Scheduled' else None
        rules = [text for on, text in ((promo['first_order_only'], 'for your first order'),
                                       (promo['min_order'], f"when you spend KSh {promo['min_order'] or 0:,.0f} or more")) if on]
        flash(f"Code {promo['code']} saved: {promos.describe(promo)}{', ' if rules else ''}{' and '.join(rules)}. "
              + (f'It works from {starts}.' if starts else "It's added at checkout."), 'success')
    else:
        flash("That promo code isn't available any more.", 'warning')
    return redirect(url_for('store.index'))


def after_payment_result(order_id, user_id, outcome, receipt, amount, desc):
    """Messages once an M-Pesa result is saved (callback, or asking Safaricom)."""
    if outcome == 'paid':
        notify_order_event(order_id, 'status')
        alerts.order_event(order_id, 'paid')
        log_activity("M-Pesa payment successful", user_id=user_id, details=f"Order ID: {order_id}, Receipt: {receipt}, Amount: {amount}")
    elif outcome == 'failed':
        notify_order_event(order_id, 'status')
        log_activity("M-Pesa payment failed/cancelled", user_id=user_id, details=f"Order ID: {order_id}, Reason: {desc}")
    elif outcome in ('mismatch', 'late'):
        what = ('paid less than the order total' if outcome == 'mismatch'
                else 'paid after the order stopped waiting - a refund is owed')
        alerts.payment_problem(order_id, f'M-Pesa {receipt or ""} KSh {float(amount or 0):,.0f} {what}')
        log_activity(f"M-Pesa payment {outcome}", user_id=user_id, details=f"Order ID: {order_id}, Receipt: {receipt}, Amount: {amount}")


@bp.route('/mpesa_callback', methods=['POST'])
@csrf.exempt # M-Pesa callbacks won't have CSRF token
def mpesa_callback():
    # This is where Safaricom will send the STK Push result
    callback_data = request.get_json(silent=True) or {}
    order_id_ref = request.args.get('order_id', '') # Get order_id from query param we set in CallBackURL

    # Optional: only Safaricom's servers may call this (MPESA_CALLBACK_ALLOWED_IPS)
    allowed = current_app.config.get('MPESA_CALLBACK_ALLOWED_IPS')
    if allowed:
        try:
            ip = ipaddress.ip_address(client_ip())
            ok = any(ip in ipaddress.ip_network(net, strict=False) for net in allowed)
        except ValueError:
            ok = False
        if not ok:
            current_app.logger.warning(f'M-Pesa callback rejected: {client_ip()} is not an allowed IP')
            log_activity('M-Pesa callback rejected (IP not allowed)', details=f'IP: {client_ip()}')
            return jsonify({'ResultCode': 1, 'ResultDesc': 'Rejected'}), 403

    # Admin > M-Pesa test prompt: only noted, never touches an order (shop/mpesa_test.py)
    if request.args.get('test'):
        from shop.mpesa_test import callback_signature
        if not hmac.compare_digest(request.args.get('sig', ''), callback_signature()):
            return jsonify({'ResultCode': 1, 'ResultDesc': 'Rejected'}), 403
        cb = ((callback_data or {}).get('Body') or {}).get('stkCallback') or {}
        log_activity('M-Pesa test callback', details=f"ResultCode {cb.get('ResultCode')}: {str(cb.get('ResultDesc') or '')[:150]}")
        return jsonify({'ResultCode': 0, 'ResultDesc': 'Accepted'})

    # A service booking's prompt (deposit, call-out fee or what's left after the job): its own record
    if request.args.get('booking_id'):
        from shop.booking_payments import handle_callback
        return handle_callback(request.args.get('booking_id', ''))

    # Reject anything that doesn't carry the secret token we gave Safaricom for this order
    if not hmac.compare_digest(request.args.get('sig', ''), mpesa_callback_signature(order_id_ref)):
        current_app.logger.warning(f"M-Pesa callback rejected: bad signature for order {order_id_ref!r} from {request.remote_addr}")
        log_activity("M-Pesa callback rejected (bad signature)", details=f"Order ref: {order_id_ref}")
        return jsonify({"ResultCode": 1, "ResultDesc": "Rejected"}), 403

    _cb = ((callback_data or {}).get('Body') or {}).get('stkCallback') or {}
    current_app.logger.info(f"M-Pesa callback for order {order_id_ref}: ResultCode {_cb.get('ResultCode')}")   # no phone numbers in logs

    try:
        cb = callback_data['Body']['stkCallback']
        result_code = int(cb['ResultCode'])
        checkout_request_id = cb['CheckoutRequestID']
        meta = {i.get('Name'): i.get('Value') for i in (cb.get('CallbackMetadata') or {}).get('Item', [])}
        receipt = meta.get('MpesaReceiptNumber')
        try:
            order_id = int(order_id_ref)
        except ValueError:
            order_id = 0
        with get_db_connection() as conn:
            outcome = payment_records.settle(conn, order_id, checkout_request_id, result_code, cb.get('ResultDesc'),
                                             meta.get('Amount'), receipt)
            if outcome == 'unknown':
                current_app.logger.error(f"M-Pesa callback: no prompt {checkout_request_id} for order {order_id_ref}")
                return jsonify({"ResultCode": 1, "ResultDesc": "Order not found"}), 404
            conn.commit()
            user_id = conn.execute('SELECT user_id FROM orders WHERE id = ?', (order_id,)).fetchone()['user_id']
        after_payment_result(order_id, user_id, outcome, receipt, meta.get('Amount'), cb.get('ResultDesc'))

        # Acknowledge receipt to M-Pesa
        return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"}), 200

    except Exception as e:
        current_app.logger.exception(f"M-Pesa callback error for order {order_id_ref}: {e}")
        log_activity("M-Pesa callback processing error", details=str(e))
        # Acknowledge receipt even on error to prevent M-Pesa retries if it's a processing fault on our side
        return jsonify({"ResultCode": 1, "ResultDesc": "Internal Server Error"}), 200 # Or 500 but M-Pesa might prefer 200


ORDERS_PER_PAGE = 20


@bp.route('/orders')
@login_required
def order_history():
    page = max(1, min(request.args.get('page', 1, type=int), 10000))
    with get_db_connection() as conn:
        total = conn.execute('SELECT COUNT(*) FROM orders WHERE user_id = ?', (current_user.id,)).fetchone()[0] or 0
        orders_raw = conn.execute('''
            SELECT id, ref, order_date, total_amount, wallet_used, status, payment_method, delivery_method, is_gift, contact_name
            FROM orders
            WHERE user_id = ?
            ORDER BY order_date DESC, id DESC
            LIMIT ? OFFSET ?
        ''', (current_user.id, ORDERS_PER_PAGE, (page - 1) * ORDERS_PER_PAGE)).fetchall()
        # What was ordered: the first item of each order (with a photo) and how many more
        items = {}
        if orders_raw:
            ids = [r['id'] for r in orders_raw]
            for it in conn.execute(f'''SELECT oi.order_id, oi.quantity, oi.variant_label, p.name, p.image FROM order_items oi
                                       JOIN products p ON p.id = oi.product_id
                                       WHERE oi.order_id IN ({','.join('?' * len(ids))}) ORDER BY oi.id''', ids).fetchall():
                items.setdefault(it['order_id'], []).append(dict(it))

    # Convert to list of dicts and format date
    orders = []
    for row in orders_raw:
        order = dict(row)
        order['order_date_formatted'] = localtime_filter(order.get('order_date')) or 'N/A'
        order['items'] = items.get(order['id'], [])
        orders.append(order)

    return render_template('order_history.html', orders=orders, title='Your Orders', current_page=page,
                           total_pages=(total + ORDERS_PER_PAGE - 1) // ORDERS_PER_PAGE, query_params={})


@bp.route('/orders/<int:order_id>') # This is order_details for the user
@own_order_required
def order_details(order_id):
    close_deals_from_web()
    with get_db_connection() as conn:
        # Ensure user can only see their own order
        order = conn.execute('''
            SELECT o.*, u.username, COALESCE(u.is_guest, 0) AS is_guest
            FROM orders o JOIN users u ON o.user_id = u.id
            WHERE o.id = ? AND o.user_id = ?
        ''', (order_id, g.order_owner)).fetchone()

        if not order:
            flash('Order not found or you do not have permission to view it.', 'danger')
            return redirect(url_for('orders.order_history'))

        order_items = conn.execute('''
            SELECT oi.quantity, oi.price, oi.variant_label, p.name, p.image, p.id as product_id
            FROM order_items oi
            JOIN products p ON oi.product_id = p.id
            WHERE oi.order_id = ?
            ORDER BY oi.id
        ''', (order_id,)).fetchall()
        history = conn.execute(
            'SELECT status, note, created_at FROM order_status_history WHERE order_id = ? ORDER BY created_at, id',
            (order_id,)).fetchall()
        proofs = conn.execute('SELECT id, kind FROM order_proofs WHERE order_id = ? ORDER BY id', (order_id,)).fetchall()
        deal_rows = conn.execute('''SELECT DISTINCT d.* FROM order_items oi JOIN group_deals d ON d.id = oi.deal_id
                                    WHERE oi.order_id = ? AND d.status = 'active' ORDER BY d.id''', (order_id,)).fetchall()
        open_deal = deal_info(conn, deal_rows[0], g.order_owner) if deal_rows else None
        return_requests = returns.requests_for_order(conn, order_id)
        return_ok, return_why = returns.can_request(conn, order)
        deal_order = checkout_service.has_deal_items(conn, order_id)
        guest = bool(order['is_guest'])
        bought_services = order_services.for_order(conn, order_id)
        for s in bought_services:
            s['booking'] = SV.load(conn, s['booking_id']) if s['booking_id'] else None
            s['state'] = (SV.customer_status(s['booking']) + (f", {SV.when_label(s['booking'])}" if s['booking']['status'] in SV.OPEN else '')) \
                if s['booking'] else None
        service_links = {}
        if order['status'] == 'Delivered' and not guest:
            from shop import services as services_catalogue
            offered = services_catalogue.list_services(conn)
            for item in order_items:
                links = []
                for kind, label in (('fixed', 'Get it installed'), ('repair', 'Request a repair')):
                    match = next((s for s in offered if s['kind'] == kind and services_catalogue.matches_product(s, item['name'])), None)
                    if match:
                        links.append((label, url_for('services.book', slug=match['slug'], order=order_id)))
                if any(s['product_id'] == item['product_id'] for s in bought_services):
                    links = [link for link in links if link[0] != 'Get it installed']      # already bought with the order
                if links:
                    service_links[item['product_id']] = links
        if guest:       # returns are asked for from an account; a guest contacts the shop
            return_ok, return_why = False, (GUEST_RETURN_NOTE if order['status'] == 'Delivered' else None)

    order_dict = dict(order)
    gift_link = None
    if order_dict.get('is_gift'):
        from shop.gifts import gift_token
        gift_link = public_url('orders.gift_tracking', token=gift_token(order_id))
    order_dict['order_date_formatted'] = localtime_filter(order_dict.get('order_date')) or 'N/A'
    return render_template('order_details_user.html', order=order_dict, order_items=order_items,
                           history=history, proofs=proofs, just_placed=request.args.get('placed') == '1',
                           gift_link=gift_link, sms_on=sms_enabled(), open_deal=open_deal,
                           progress=order_progress(order_dict), can_cancel=order_dict['status'] in CANCELLABLE or (order_dict['status'] == 'Paid' and order_dict.get('payment_method') == WALLET_PAYMENT),
                           pay_again=checkout_service.can_pay_again(order_dict) and mpesa_enabled(),
                           pay_on_delivery=checkout_service.can_pay_again(order_dict), deal_order=deal_order,
                           resend_in=resend_wait_seconds(order_id), mpesa_phone=order_dict.get('contact_phone'),
                           cancel_reasons=CANCEL_REASONS, return_requests=return_requests, return_ok=return_ok,
                           return_why=return_why, guest=guest, service_links=service_links, bought_services=bought_services,
                           track_link=guest_orders.tracking_url(order_id) if guest else None,
                           title=f"Order #{order_id}")


# --- Packing proof (customer side) and the rider's delivery page ---
@bp.route('/orders/<int:order_id>/proof/<int:proof_id>')
@own_order_required
def proof_file(order_id, proof_id):
    """Packing-proof photos/videos are private: only the order's customer and admins can see them."""
    with get_db_connection() as conn:
        row = conn.execute('''SELECT p.path, o.user_id FROM order_proofs p JOIN orders o ON o.id = p.order_id
                              WHERE p.id = ? AND p.order_id = ?''', (proof_id, order_id)).fetchone()
    if not row or (row["user_id"] != g.order_owner and not is_staff()):
        abort(404)
    path = proof_file_path(row['path'])
    if not path:
        abort(404)
    response = send_file(path, conditional=True, max_age=0)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@bp.route('/orders/<int:order_id>/proof-response', methods=['POST'])
@own_order_required
def proof_response(order_id):
    answer = request.form.get('answer')
    note = (request.form.get('note') or '').strip()[:300]
    if answer not in ('ok', 'problem') or (answer == 'problem' and not note):
        flash("Please tell us what's wrong so we can fix it before sending.", 'warning')
        return redirect(url_for('orders.order_details', order_id=order_id))
    with get_db_connection() as conn:
        order = conn.execute('SELECT id, status FROM orders WHERE id = ? AND user_id = ?', (order_id, g.order_owner)).fetchone()
        if not order:
            abort(404)
        has_proof = conn.execute('SELECT 1 FROM order_proofs WHERE order_id = ?', (order_id,)).fetchone()
        if not has_proof or order['status'] not in ('Pending', 'Pending Payment', 'Processing', 'Paid'):
            flash('This order is past the checking step - contact us if something is wrong.', 'info')
            return redirect(url_for('orders.order_details', order_id=order_id))
        conn.execute('UPDATE orders SET proof_response = ?, proof_response_note = ?, proof_response_at = CURRENT_TIMESTAMP WHERE id = ?',
                     (answer, note or None, order_id))
        record_order_status(conn, order_id, 'Customer checked the item',
                            'Looks right' if answer == 'ok' else f'Reported a problem: {note}')
    log_activity('Customer answered packing proof', user_id=g.order_owner, details=f'Order ID: {order_id}, answer: {answer}')
    if answer == 'ok':
        flash("Thanks for checking! We'll send it out.", 'success')
    else:
        flash("Thanks for telling us - we'll contact you before sending anything.", 'info')
    return redirect(url_for('orders.order_details', order_id=order_id))


@bp.route('/orders/<int:order_id>/gift-resend', methods=['POST'])
@own_order_required
def gift_resend(order_id):
    """Buyer re-sends the latest SMS to the person they're sending to (e.g. they lost the PIN)."""
    with get_db_connection() as conn:
        order = conn.execute('SELECT * FROM orders WHERE id = ? AND user_id = ? AND is_gift = 1', (order_id, g.order_owner)).fetchone()
    if not order:
        abort(404)
    text = recipient_sms(dict(order), 'resend')
    if not text:
        flash('There is nothing to send right now - we text them automatically at each step.', 'info')
    elif not sms_enabled():
        flash("Text messages aren't switched on for this shop yet - use the WhatsApp button to send them the tracking link.", 'warning')
    elif rate_limited('gift_resend', str(order_id), 3, 60):
        flash("We've already re-sent it a few times - please try again in an hour.", 'warning')
    else:
        record_rate_event('gift_resend', str(order_id))
        send_sms(order['contact_phone'], text)
        log_activity('Gift SMS re-sent', user_id=g.order_owner, details=f'Order ID: {order_id}')
        flash(f"Sent again to {order['contact_name']}.", 'success')
    return redirect(url_for('orders.order_details', order_id=order_id))


# --- Guest orders: tracking link, "Find my order", and keeping the order in an account ---
@bp.route('/track/<token>')
def guest_track(token):
    """The link texted to a guest (and shown on their order page): opens the order on any phone."""
    order_id = guest_orders.order_from_tracking_token(token)
    if not order_id:
        flash('That tracking link has expired. Enter your order number and phone number to find it.', 'warning')
        return redirect(url_for('orders.find_order'))
    with get_db_connection() as conn:
        exists = conn.execute('SELECT 1 FROM orders WHERE id = ?', (order_id,)).fetchone()
        still_guest = exists and guest_orders.is_guest_order(conn, order_id)
    if not exists:
        abort(404)
    if not still_guest:              # it was moved into an account: it's under My Orders there
        flash('This order is now in an account. Log in to see it.', 'info')
        return redirect(url_for('auth.login', next=url_for('orders.order_details', order_id=order_id)))
    guest_orders.remember(order_id)
    response = redirect(url_for('orders.order_details', order_id=order_id))
    response.headers['X-Robots-Tag'] = 'noindex'
    return response


@bp.route('/track', methods=['GET', 'POST'])
def find_order():
    """Find a guest order with its number (ESA-7KQ4M2) and the phone number used for it."""
    ref = (request.form.get('ref') or '').strip()[:20]
    phone = re.sub(r'\s+', '', request.form.get('phone') or '')[:20]
    if request.method == 'POST':
        if rate_limited('guest_find', client_ip(), guest_orders.FIND_TRIES_PER_HOUR, 60):
            flash('Too many tries from your network. Please wait an hour, or contact us with your order number.', 'warning')
            return render_template('track_order.html', ref=ref, phone=phone, title='Find my order'), 429
        record_rate_event('guest_find', client_ip())
        with get_db_connection() as conn:
            order_id = guest_orders.find(conn, ref, phone)
        if order_id:
            guest_orders.remember(order_id)
            return redirect(url_for('orders.order_details', order_id=order_id))
        flash("We couldn't find an order with that number and phone number. Check both, or contact us. "
              "Orders made with an account are under My Orders once you log in.", 'danger')
    response = current_app.make_response(render_template('track_order.html', ref=ref, phone=phone, title='Find my order'))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/orders/<int:order_id>/keep', methods=['POST'])
@own_order_required
def keep_in_account(order_id):
    """'Create an account' / 'Log in' on a guest order: the guest orders of this browser join the account
    the person signs up for or logs in to next (see models._bring_guest_orders)."""
    with get_db_connection() as conn:
        if not guest_orders.is_guest_order(conn, order_id):
            return redirect(url_for('orders.order_details', order_id=order_id))
    ids = guest_orders.session_order_ids()
    back = url_for('orders.order_details', order_id=order_id)
    if current_user.is_authenticated:          # already logged in: move them now
        with get_db_connection() as conn:
            moved = guest_orders.claim(conn, current_user.id, ids)
        guest_orders.forget(ids)
        if moved:
            flash('Your order is now in your account, under My Orders.', 'success')
        return redirect(back)
    guest_orders.mark_for_claim(ids)
    if request.form.get('to') == 'login':
        return redirect(url_for('auth.login', next=back))
    return redirect(url_for('auth.register', next=back))


@bp.route('/gift/<token>')
def gift_tracking(token):
    """Tracking page for the person receiving a gift (no account, no prices)."""
    order_id = order_from_gift_token(token)
    if not order_id:
        return render_template('gift_tracking.html', expired=True, title='Link expired'), 410
    with get_db_connection() as conn:
        order = conn.execute('''SELECT id, status, contact_name, sender_name, gift_message, delivery_method, delivery_zone,
                                       payment_method, total_amount, payment_status, amount_paid, is_gift, order_date
                                FROM orders WHERE id = ? AND is_gift = 1''', (order_id,)).fetchone()
        if not order:
            abort(404)
        items = conn.execute('''SELECT oi.quantity, oi.variant_label, p.name, p.image FROM order_items oi JOIN products p ON p.id = oi.product_id
                                WHERE oi.order_id = ? ORDER BY oi.id''', (order_id,)).fetchall()
    order = dict(order)
    response = current_app.make_response(render_template('gift_tracking.html', order=order, items=items, collect=to_collect(order), sms_on=sms_enabled(),
                                                         progress=order_progress(order), title='Your parcel'))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex'
    return response


# --- Paying again after a failed or unanswered M-Pesa prompt (same prices, code, credit and wallet) ---
RESEND_AFTER_SECONDS = checkout_service.RESEND_AFTER_SECONDS
JUST_SENT = 'A prompt was just sent - check your phone, or wait a minute to send another.'


def resend_wait_seconds(order_id):
    """Seconds until another prompt may be sent for this order (0 = now)."""
    from datetime import datetime, timezone
    with get_db_connection() as conn:
        last = conn.execute('SELECT prompt_sent_at FROM orders WHERE id = ?', (order_id,)).fetchone()[0]
    if not last:
        return 0
    if isinstance(last, str):
        last = datetime.strptime(last[:19], '%Y-%m-%d %H:%M:%S')
    age = (datetime.now(timezone.utc).replace(tzinfo=None) - last.replace(tzinfo=None)).total_seconds()
    return max(0, int(RESEND_AFTER_SECONDS - age))


def _own_order(conn, order_id):
    order = conn.execute('SELECT * FROM orders WHERE id = ? AND user_id = ?', (order_id, g.order_owner)).fetchone()
    if not order:
        abort(404)
    return order


@bp.route('/orders/<int:order_id>/pay-again', methods=['POST'])
@own_order_required
def pay_again(order_id):
    """Send a new M-Pesa prompt for the same order: after a failed payment, or when the first prompt got lost."""
    back = redirect(url_for('orders.order_details', order_id=order_id))
    phone = re.sub(r'\s+', '', request.form.get('phone_number') or '')
    with get_db_connection() as conn:
        order = _own_order(conn, order_id)
    if not checkout_service.can_pay_again(order) or not mpesa_enabled():
        flash('This order can no longer be paid by M-Pesa from here. Please order again or contact us.', 'warning')
        return back
    if not re.match(r'^(?:\+?254|0)[17]\d{8}$', phone):
        flash('Enter a Safaricom number like 0712345678 to send the payment prompt to.', 'danger')
        return back
    if rate_limited('stk_push', to_international(phone), STK_PROMPTS_PER_PHONE_PER_10_MIN, 10):
        flash('Several M-Pesa prompts were sent to that number in the last few minutes. Please wait a little.', 'warning')
        return back
    try:
        with get_db_connection() as conn:
            # Claimed first, in the same transaction: of two quick taps only one goes on to send a prompt
            if not checkout_service.claim_prompt(conn, order_id):
                flash(JUST_SENT, 'info')
                return back
            checkout_service.reopen_for_payment(conn, order_id, checkout_service.MPESA)
            conn.commit()
    except CheckoutError as e:
        flash(str(e), 'warning')
        return back
    record_rate_event('stk_push', to_international(phone))
    ok, reason = checkout_service.start_mpesa(order_id, phone, lipa_na_mpesa_stk_push)
    log_activity('M-Pesa prompt sent again' if ok else 'M-Pesa prompt failed', user_id=g.order_owner,
                 details=f'Order ID: {order_id}' + ('' if ok else f', {reason}'))
    if ok:
        flash('Payment prompt sent - check your phone and enter your M-Pesa PIN.', 'success')
    else:
        flash(f'M-Pesa could not start the payment: {reason}', 'danger')
    return back


@bp.route('/orders/<int:order_id>/pay-on-delivery', methods=['POST'])
@own_order_required
def pay_on_delivery(order_id):
    """Switch a failed (or still unpaid) M-Pesa order to cash on delivery."""
    back = redirect(url_for('orders.order_details', order_id=order_id))
    with get_db_connection() as conn:
        order = _own_order(conn, order_id)
        if not checkout_service.can_pay_again(order):
            flash('This order can no longer be changed from here. Please contact us.', 'warning')
            return back
        if checkout_service.has_deal_items(conn, order_id):
            flash(checkout_service.DEAL_PAY_UPFRONT, 'warning')
            return back
        try:
            checkout_service.reopen_for_payment(conn, order_id, checkout_service.COD)
            conn.commit()
        except CheckoutError as e:
            flash(str(e), 'warning')
            return back
    log_activity('Switched to cash on delivery', user_id=g.order_owner, details=f'Order ID: {order_id}')
    notify_order_event(order_id, 'status')
    alerts.order_event(order_id, 'new_order')
    flash("Done - you'll pay when your order arrives.", 'success')
    return back


@bp.route('/orders/<int:order_id>/payment-status')
@own_order_required
def payment_status(order_id):
    """Small answer for the waiting page, so it doesn't reload the whole page."""
    with get_db_connection() as conn:
        order = _own_order(conn, order_id)
    return jsonify({'status': order['status'], 'payment_status': order['payment_status'],
                    'waiting': order['status'] == 'Pending Payment', 'resend_in': resend_wait_seconds(order_id)})


# --- Customer self-service: cancel before it ships, and buy again ---
CANCELLABLE = ('Pending', 'Pending Payment', 'Processing')     # not Paid (needs a refund) and not on its way
CANCEL_REASONS = {
    'changed_mind': 'Changed my mind',
    'wrong_item': 'Ordered the wrong item or size',
    'too_slow': 'Delivery takes too long',
    'cheaper': 'Found it cheaper elsewhere',
    'other': 'Other reason',
}


@bp.route('/orders/<int:order_id>/cancel', methods=['POST'])
@own_order_required
def cancel_order(order_id):
    """The customer cancels their own order while it hasn't been sent (stock goes back on sale)."""
    reason_key = request.form.get('reason') if request.form.get('reason') in CANCEL_REASONS else 'other'
    note = (request.form.get('note') or '').strip()[:200]
    reason = CANCEL_REASONS[reason_key] + (f': {note}' if note else '')
    with get_db_connection() as conn:
        before = conn.execute('SELECT status FROM orders WHERE id = ? AND user_id = ?', (order_id, g.order_owner)).fetchone()
        # only if it's still theirs and still cancellable - in one step, so a double tap or a staff
        # "Shipped" at the same moment can't both win
        # (an order paid fully from the wallet can be cancelled too: the money simply goes back into the wallet)
        cur = conn.execute(f"UPDATE orders SET status = 'Cancelled' WHERE id = ? AND user_id = ? "
                           f"AND (status IN ({','.join('?' * len(CANCELLABLE))}) OR (status = 'Paid' AND payment_method = ?))",
                           (order_id, g.order_owner, *CANCELLABLE, WALLET_PAYMENT))
        if cur.rowcount == 0:
            exists = conn.execute('SELECT status FROM orders WHERE id = ? AND user_id = ?', (order_id, g.order_owner)).fetchone()
            if not exists:
                abort(404)
            flash("This order can't be cancelled here any more - it's on its way or already paid. "
                  "Please contact us and we'll sort it out.", 'warning')
            return redirect(url_for('orders.order_details', order_id=order_id))
        release_order_stock(conn, order_id)
        back = conn.execute('SELECT wallet_used FROM orders WHERE id = ?', (order_id,)).fetchone()['wallet_used'] or 0
        record_order_status(conn, order_id, 'Cancelled', f'Cancelled by the customer - {reason}'
                            + (f'. KSh {back:,.0f} is back in your wallet' if back else ''))
        conn.commit()
    log_activity('Customer cancelled order', user_id=g.order_owner, details=f'Order ID: {order_id}, reason: {reason}')
    notify_order_event(order_id, 'status')
    alerts.order_event(order_id, 'cancelled')
    flash('Your order has been cancelled. Nothing more to pay.'
          + (' If an M-Pesa prompt is still on your phone, ignore it.' if before['status'] == 'Pending Payment' else '')
          + (f' KSh {back:,.0f} is back in your wallet.' if back else ''), 'success')
    return redirect(url_for('orders.order_details', order_id=order_id))


@bp.route('/orders/<int:order_id>/buy-again', methods=['POST'])
@login_required
def buy_again(order_id):
    """Put the items of an earlier order back in the cart (today's prices; sold-out items skipped)."""
    added, skipped, in_cart = 0, [], []
    with get_db_connection() as conn:
        if not conn.execute('SELECT 1 FROM orders WHERE id = ? AND user_id = ?', (order_id, current_user.id)).fetchone():
            abort(404)
        items = conn.execute('''SELECT oi.product_id, oi.variant_id, oi.variant_label, oi.quantity, p.name, p.stock, p.status,
                                       COALESCE(p.has_variants, 0) AS has_variants,
                                       v.stock AS variant_stock, v.is_active AS variant_active
                                FROM order_items oi JOIN products p ON p.id = oi.product_id
                                LEFT JOIN product_variants v ON v.id = oi.variant_id
                                WHERE oi.order_id = ? ORDER BY oi.id''', (order_id,)).fetchall()
        for it in items:
            label = f"{it['name']} ({it['variant_label']})" if it['variant_label'] else it['name']
            if it['status'] != ACTIVE:                                  # taken out of the shop
                stock = 0
            elif it['variant_id']:
                stock = it['variant_stock'] if it['variant_active'] else 0
            elif it['has_variants']:
                skipped.append(f"{it['name']} (choose a size)")        # bought before it had sizes
                continue
            else:
                stock = it['stock']
            if not stock or stock <= 0:
                skipped.append(label)
                continue
            have = conn.execute('SELECT quantity FROM carts WHERE user_id = ? AND product_id = ? AND COALESCE(variant_id, 0) = ?',
                                (current_user.id, it['product_id'], it['variant_id'] or 0)).fetchone()
            want = min(it['quantity'], max(0, stock - (have['quantity'] if have else 0)))
            if want <= 0:
                in_cart.append(label)
                continue                                                 # already in the cart up to the stock left
            conn.execute('''INSERT INTO carts (user_id, product_id, variant_id, quantity) VALUES (?, ?, ?, ?)
                            ON CONFLICT (user_id, product_id, COALESCE(variant_id, 0))
                            DO UPDATE SET quantity = carts.quantity + excluded.quantity''',
                         (current_user.id, it['product_id'], it['variant_id'], want))
            added += want
        conn.commit()
    if added:
        flash(f"Added {added} item{'s' if added != 1 else ''} to your cart at today's prices."
              + (f" All we have of {', '.join(in_cart)} is already in your cart." if in_cart else '')
              + (f" Not available now: {', '.join(skipped)}." if skipped else ''), 'success')
    elif in_cart:
        flash(f"All we have of {', '.join(in_cart)} is already in your cart."
              + (f" Not available now: {', '.join(skipped)}." if skipped else ''), 'info')
    else:
        flash('Sorry, none of these items are available right now.' + (f" ({', '.join(skipped)})" if skipped else ''), 'warning')
    return redirect(url_for('cart.view_cart'))


@bp.route('/deliver/<token>', methods=['GET', 'POST'])
def rider_delivery(token):
    """Page for the rider (no account needed): shows where to deliver and takes the customer's PIN."""
    order_id = order_from_rider_token(token)
    if not order_id:
        return render_template('rider.html', expired=True, title='Delivery link expired'), 410
    result = report = None
    if request.method == 'POST' and 'reason' in request.form:
        report = report_failed_delivery(order_id, request.form['reason'])
    elif request.method == 'POST':
        paid_by = request.form.get('paid_by') if request.form.get('paid_by') in (team.CASH, team.SHOP) else None
        with get_db_connection() as conn:
            o = conn.execute('SELECT rider_id, status, payment_status, total_amount, amount_paid FROM orders WHERE id = ?', (order_id,)).fetchone()
        if o['rider_id'] and o['status'] == S.SHIPPED and to_collect(o) > 0 and not paid_by:
            result = (False, 'Say how the customer paid you, then enter the PIN.')
        else:
            result = confirm_delivery_with_pin(order_id, request.form.get('pin'), 'rider', paid_by=paid_by)
    with get_db_connection() as conn:
        order = conn.execute('''SELECT id, ref, status, contact_name, contact_phone, delivery_method, delivery_zone, shipping_address,
                                       delivery_landmark, delivery_lat, delivery_lng, is_gift, sender_name,
                                       payment_method, total_amount, payment_status, amount_paid, rider_id, rider_cash
                                FROM orders WHERE id = ?''', (order_id,)).fetchone()
        items = conn.execute('''SELECT oi.quantity, oi.variant_label, p.name FROM order_items oi JOIN products p ON p.id = oi.product_id
                                WHERE oi.order_id = ? ORDER BY oi.id''', (order_id,)).fetchall()
    if not order:
        abort(404)
    response = current_app.make_response(render_template('rider.html', order=dict(order), items=items, result=result, report=report,
                                                         collect=to_collect(order), reasons=FAIL_REASONS,
                                                         till=current_app.config.get('MPESA_TILL_NUMBER') or '',
                                                         back=team_page.back_link(), token=token, title=f'Deliver order {order_no(dict(order))}'))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex'
    return response
