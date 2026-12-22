"""Abandoned cart reminders: "You left the Bluetooth speaker in your cart".

A logged-in customer whose cart has sat untouched for a few hours (Admin > Shop settings,
default 6) gets ONE email (and SMS, if SMS is set up) listing what's still in stock, with a link
straight back to the cart. Rules that keep it from being annoying:
- at most one reminder per customer per week, and none for carts older than a week;
- staff accounts and customers who tapped "stop reminders" are skipped;
- nothing is sent if everything in the cart has sold out;
- nothing is sent at night (before 8:00 or after 20:00 shop time);
- the promo code is only mentioned to customers who can really use it.

Sending runs from `flask --app app send-cart-reminders` (cron, every 30 minutes) and, so it
still works without cron, at most every 15 minutes in the background when someone browses the shop.
When a reminded customer orders within 7 days, the reminder is marked as having brought an order.
"""
import threading
from datetime import datetime, timedelta, timezone

from flask import current_app, has_request_context, render_template
from itsdangerous import BadSignature, URLSafeSerializer

from shop.db import get_db_connection
from shop.helpers import SHOP_TZ, get_shop_settings, money_filter, product_img, public_url

DEFAULT_HOURS = 6
REMIND_AGAIN_DAYS = 7          # at most one reminder per customer in this many days
FORGET_CART_DAYS = 7           # carts untouched for longer than this are left alone
COUNTS_AS_RECOVERED_DAYS = 7   # an order this soon after a reminder counts as "came back"
RUN_EVERY_MINUTES = 15         # background run while people browse
MAX_PER_RUN = 200
DAYTIME = (8, 20)              # shop time: from 8:00 until 20:00


def _utc(delta):
    return (datetime.now(timezone.utc) - delta).strftime('%Y-%m-%d %H:%M:%S')


def reminder_hours(settings=None):
    """Hours to wait before reminding (0 = reminders off)."""
    value = (settings or get_shop_settings()).get('cart_reminder_hours', str(DEFAULT_HOURS))
    try:
        return max(0, min(int(value), 168))
    except (TypeError, ValueError):
        return DEFAULT_HOURS


def is_daytime():
    return DAYTIME[0] <= datetime.now(SHOP_TZ).hour < DAYTIME[1]


def _serializer():
    return URLSafeSerializer(current_app.config['SECRET_KEY'], salt='cart-reminders-off')


def stop_token(user_id):
    return _serializer().dumps(int(user_id))


def user_from_stop_token(token):
    try:
        return int(_serializer().loads(token))
    except (BadSignature, TypeError, ValueError):
        return None


def due_customers(conn, hours):
    """Customers whose cart has sat untouched for `hours` hours, who haven't been reminded this week."""
    rows = conn.execute('''
        SELECT c.user_id, MAX(c.added_at) AS last_touch
        FROM carts c JOIN users u ON u.id = c.user_id
        WHERE COALESCE(u.is_admin, 0) = 0 AND COALESCE(u.reminders_off, 0) = 0
          AND NOT EXISTS (SELECT 1 FROM cart_reminders r WHERE r.user_id = c.user_id AND r.sent_at > ?)
        GROUP BY c.user_id
        HAVING MAX(c.added_at) <= ? AND MAX(c.added_at) > ?
        ORDER BY MAX(c.added_at)
        LIMIT ?''', (_utc(timedelta(days=REMIND_AGAIN_DAYS)), _utc(timedelta(hours=hours)),
                     _utc(timedelta(days=FORGET_CART_DAYS)), MAX_PER_RUN)).fetchall()
    return [r['user_id'] for r in rows]


def _promo_line(conn, code, user_id, lines):
    """'Use code KARIBU10 for 10% off.' if this customer can use the code in Shop settings on this cart, else ''."""
    from shop import promos
    promo = promos.find(conn, code) if code else None
    if not promo or promos.status(promo)[0] != 'Active':
        return '', None
    try:
        promos.check(conn, code, user_id, sum(i['price'] * i['quantity'] for i in lines if not i['deal']))
    except promos.PromoError:
        return '', None                          # e.g. first orders only, or their cart is below the minimum
    return f"Use code {promo['code']} for {promos.describe(promo).lower() if promo['kind'] == 'free_delivery' else promos.describe(promo)}.", promo['code']


def send_cart_reminders():
    """Send every reminder that is due. Returns how many customers were reminded."""
    if not has_request_context():
        # from cron or a background thread: links need a site address to be built from
        base = current_app.config.get('PUBLIC_URL') or 'http://localhost'
        with current_app.test_request_context('/', base_url=base):
            return _send_due()
    return _send_due()


def _send_due():
    from shop.notifications import mail_configured, sms_enabled
    from shop.views.cart import cart_lines
    settings = get_shop_settings()
    hours = reminder_hours(settings)
    can_email, can_sms = mail_configured(), sms_enabled()
    if not hours or not (can_email or can_sms) or not is_daytime():
        return 0
    site = current_app.config['SITE_NAME']
    jobs = []
    with get_db_connection() as conn:
        wanted_code = (settings.get('cart_reminder_code') or '').strip().upper()
        for user_id in due_customers(conn, hours):
            user = conn.execute('SELECT id, username, email, phone, confirmed FROM users WHERE id = ?', (user_id,)).fetchone()
            lines = [i for i in cart_lines(conn, user_id) if not i['problem'] and i['stock'] > 0]
            email = user['email'] if (can_email and user['confirmed'] and user['email']) else None
            phone = user['phone'] if can_sms else None
            if not lines or not (email or phone):
                continue
            promo_text, promo_code = _promo_line(conn, wanted_code, user_id, lines)
            # record first (in the same step as the check), so two runs can't both send it
            claimed = conn.execute('''INSERT INTO cart_reminders (user_id, channels, items, cart_value)
                                      SELECT ?, ?, ?, ? WHERE NOT EXISTS
                                        (SELECT 1 FROM cart_reminders WHERE user_id = ? AND sent_at > ?)''',
                                   (user_id, ','.join(c for c, on in (('email', email), ('sms', phone)) if on),
                                    sum(i['quantity'] for i in lines), sum(i['price'] * i['quantity'] for i in lines),
                                    user_id, _utc(timedelta(days=REMIND_AGAIN_DAYS)))).rowcount
            if not claimed:
                continue
            conn.commit()
            first = lines[0]['name']
            more = len(lines) - 1
            what = first + (f' and {more} more item{"s" if more > 1 else ""}' if more else '')
            cart_url, stop_url = public_url('cart.view_cart'), public_url('cart.reminders_off', token=stop_token(user_id))
            html = text = None
            if email:
                items = [{'name': i['name'], 'variant_label': i['variant_label'], 'quantity': i['quantity'],
                          'price': i['price'], 'image': public_url('static', filename=product_img(i['image'], 'thumb'))} for i in lines[:4]]
                ctx = dict(name=user['username'], items=items, more=max(0, len(lines) - 4), what=what, cart_url=cart_url,
                           stop_url=stop_url, promo_text=promo_text, promo_code=promo_code,
                           total=sum(i['price'] * i['quantity'] for i in lines), shop=settings)
                html = render_template('emails/cart_reminder.html', **ctx)
                text = render_template('emails/cart_reminder.txt', **ctx)
            sms = (f"{site}: You left {what} in your cart. Complete your order: {cart_url}"
                   + (f" {promo_text}" if promo_text else '') + f" Stop reminders: {stop_url}")
            jobs.append((email, phone, f'You left {what} in your cart', html, text, sms))
    app = current_app._get_current_object()
    from shop import outbox                      # saved first, then sent and retried (shop/outbox.py)
    ids = []
    for email, phone, subject, html, text, sms in jobs:
        if email:
            ids.append(outbox.queue('email', email, text, subject=f'{subject} - {site}', html=html, send_now=False))
        if phone:
            ids.append(outbox.queue('sms', phone, sms, send_now=False))
    outbox.send_soon(ids)
    if jobs:
        app.logger.info(f'Cart reminders sent: {len(jobs)}')
    return len(jobs)


def maybe_send_in_background():
    """Called from busy pages: runs the reminders at most every RUN_EVERY_MINUTES, without slowing the page."""
    from shop.security import rate_limited, record_rate_event
    from shop.jobs import web_runs_jobs
    if not web_runs_jobs():
        return                                  # the jobs runner sends them
    try:
        if rate_limited('cart_reminder_run', 'all', 1, RUN_EVERY_MINUTES):
            return
        record_rate_event('cart_reminder_run', 'all')
    except Exception as e:                      # never break the page
        current_app.logger.exception(f'Cart reminder check failed: {e}')
        return
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            try:
                send_cart_reminders()
            except Exception as e:
                app.logger.error(f'Cart reminders failed: {e}', exc_info=True)
    if app.config.get('TESTING'):
        return                                  # tests call send_cart_reminders() directly
    threading.Thread(target=run, daemon=True).start()


def mark_recovered(conn, user_id, order_id):
    """The customer ordered: credit their latest reminder from the last week (for the stats)."""
    conn.execute('''UPDATE cart_reminders SET order_id = ?
                    WHERE id = (SELECT MAX(id) FROM cart_reminders WHERE user_id = ? AND order_id IS NULL AND sent_at > ?)''',
                 (order_id, user_id, _utc(timedelta(days=COUNTS_AS_RECOVERED_DAYS))))


def stats(conn, days=30):
    """For Shop settings: reminders sent, customers who came back, and what they spent."""
    since = _utc(timedelta(days=days))
    sent = conn.execute('SELECT COUNT(*) FROM cart_reminders WHERE sent_at > ?', (since,)).fetchone()[0]
    back = conn.execute('''SELECT COUNT(*) AS n, COALESCE(SUM(o.total_amount), 0) AS total FROM cart_reminders r
                           JOIN orders o ON o.id = r.order_id
                           WHERE r.sent_at > ? AND o.status NOT IN ('Cancelled', 'Payment Failed', 'Refunded')''',
                        (since,)).fetchone()
    return {'days': days, 'sent': sent, 'orders': back['n'], 'sales': back['total'], 'sales_text': money_filter(back['total'])}
