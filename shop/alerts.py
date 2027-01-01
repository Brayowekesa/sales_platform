"""Order alerts for the shop owner, so a new order is seen straight away.

Where they go (any that are set up):
- SMS to up to 3 staff phones (Africa's Talking: the same account as customer SMS);
- WhatsApp to the same phones (WhatsApp Business Cloud API, see docs/OPERATIONS.md);
- an email to the alert address;
- a sound, a badge and a browser notification on any open admin page (always on, free).

What triggers them (owner picks in Shop settings): a new order, an M-Pesa payment, a customer
cancelling, and a product selling out. Quiet hours hold back SMS/WhatsApp at night; email and the
admin page still get them.
"""
import os
import re
from datetime import datetime, timezone

import requests
from flask import current_app
from flask_mail import Message

from shop.db import get_db_connection
from shop.extensions import mail
from shop.helpers import SHOP_TZ, SITE_NAME, get_shop_settings, public_url

EVENTS = [   # key, label in settings
    ('new_order', 'A new order is placed'),
    ('paid', 'An M-Pesa payment comes in'),
    ('cancelled', 'A customer cancels an order'),
    ('sold_out', 'A product sells out'),
    ('return', 'A customer asks to return an item'),
]
EVENT_KEYS = [k for k, _ in EVENTS]
MAX_PHONES = 3
QUIET_RE = re.compile(r'^\s*(\d{1,2})\s*-\s*(\d{1,2})\s*$')
# orders staff still need to act on: the admin badge counts these
TO_HANDLE = ('Processing', 'Paid')


# ---------------------------------------------------------------- settings
def phones(settings):
    """The staff alert phones, as +254... numbers."""
    from shop.notifications import to_international
    out = []
    for p in re.split(r'[,;/\n]+', settings.get('alert_phones') or ''):
        n = to_international(p)
        if n and n not in out:
            out.append(n)
    return out[:MAX_PHONES]


def valid_phone(text):
    from shop.notifications import to_international
    return bool(re.match(r'^\+\d{10,15}$', to_international(text))) and len(re.sub(r'\D', '', text)) >= 9


def events_on(settings):
    value = (settings.get('alert_events') or '').strip()
    if value == 'none':
        return set()
    return set(value.split(',')) & set(EVENT_KEYS) if value else set(EVENT_KEYS)


def parse_quiet(text):
    """'22-7' -> (22, 7); None if empty or not valid."""
    m = QUIET_RE.match(text or '')
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    return (a, b) if a <= 23 and b <= 23 and a != b else None


def is_quiet(settings, now=None):
    span = parse_quiet(settings.get('alert_quiet'))
    if not span:
        return False
    hour = (now or datetime.now(timezone.utc)).astimezone(SHOP_TZ).hour
    start, end = span
    return start <= hour < end if start < end else (hour >= start or hour < end)


def whatsapp_enabled():
    return bool(os.environ.get('WHATSAPP_TOKEN') and os.environ.get('WHATSAPP_PHONE_ID'))


def channels(settings=None):
    """What is set up, for the settings page."""
    from shop.notifications import mail_configured, sms_enabled
    settings = settings or get_shop_settings()
    has_phones = bool(phones(settings))
    return {'sms': sms_enabled() and has_phones, 'whatsapp': whatsapp_enabled() and has_phones,
            'email': mail_configured() and bool(settings.get('alert_email')),
            'sms_ready': sms_enabled(), 'whatsapp_ready': whatsapp_enabled(), 'email_ready': mail_configured()}


# ---------------------------------------------------------------- sending
def send_whatsapp(phone, text):
    """WhatsApp Business Cloud API. Messages to staff use an approved template with one {{1}} text
    (WhatsApp only lets businesses start a chat with a template). Template name: WHATSAPP_TEMPLATE."""
    if not whatsapp_enabled() or not phone:
        return False
    text = re.sub(r'\s+', ' ', text).strip()[:1000]       # template values can't hold new lines
    body = {
        'messaging_product': 'whatsapp', 'to': re.sub(r'\D', '', phone), 'type': 'template',
        'template': {'name': os.environ.get('WHATSAPP_TEMPLATE', 'order_alert'),
                     'language': {'code': os.environ.get('WHATSAPP_TEMPLATE_LANG', 'en')},
                     'components': [{'type': 'body', 'parameters': [{'type': 'text', 'text': text}]}]},
    }
    try:
        r = requests.post(f"https://graph.facebook.com/v21.0/{os.environ['WHATSAPP_PHONE_ID']}/messages", json=body,
                          timeout=10, headers={'Authorization': f"Bearer {os.environ['WHATSAPP_TOKEN']}"})
        r.raise_for_status()
        return True
    except Exception as e:
        current_app.logger.exception(f'WhatsApp alert to {phone} failed: {e}')
        return False


def deliver(subject, text, settings=None, force=False, wait=False):
    """Send one alert on every channel that is set up. Returns {channel: number sent (or queued)}.
    Goes through the outbox (sent in the background, retried on failure). force=True sends now and ignores
    quiet hours (test button); wait=True sends now (command-line tools, which exit straight after)."""
    from shop.notifications import mail_configured, send_sms
    settings = settings or get_shop_settings()
    to_phones = [] if (is_quiet(settings) and not force) else phones(settings)
    email = settings.get('alert_email')
    app = current_app._get_current_object()
    result = {'sms': 0, 'whatsapp': 0, 'email': 0}

    def run():
        with app.app_context():
            for p in to_phones:
                result['sms'] += bool(send_sms(p, text))
                result['whatsapp'] += bool(send_whatsapp(p, text))
            if email and mail_configured():
                try:
                    mail.send(Message(subject, recipients=[email], body=text,
                                      sender=current_app.config['MAIL_DEFAULT_SENDER']))
                    result['email'] = 1
                except Exception as e:
                    current_app.logger.exception(f'Alert email failed: {e}')

    if force or wait:
        run()                                   # test button / command line: send now and report what went out
        return result
    # Saved first, then sent (and retried if a send fails): see shop/outbox.py
    from shop import outbox
    from shop.notifications import sms_enabled
    ids = []
    for p in to_phones:
        if sms_enabled():
            ids.append(outbox.queue('sms', p, text, send_now=False)); result['sms'] += 1
        if whatsapp_enabled():
            ids.append(outbox.queue('whatsapp', p, text, send_now=False)); result['whatsapp'] += 1
    if email and mail_configured():
        ids.append(outbox.queue('email', email, text, subject=subject, send_now=False)); result['email'] = 1
    outbox.send_soon(ids)
    return result


# ---------------------------------------------------------------- order events
def _money(x):
    return f'KSh {x or 0:,.0f}'


def _sold_out(conn, order_id):
    """Products (or sizes/colours) in this order that have none left now."""
    rows = conn.execute('''SELECT p.name, oi.variant_label, p.stock AS p_stock, v.stock AS v_stock
                           FROM order_items oi JOIN products p ON p.id = oi.product_id
                           LEFT JOIN product_variants v ON v.id = oi.variant_id
                           WHERE oi.order_id = ? ORDER BY oi.id''', (order_id,)).fetchall()
    out = []
    for r in rows:
        left = r['v_stock'] if r['variant_label'] and r['v_stock'] is not None else r['p_stock']
        if left is not None and left <= 0:
            what = f"{r['name']} ({r['variant_label']})" if r['variant_label'] else r['name']
            if what not in out:
                out.append(what)
    return out


def order_text(conn, order, headline):
    items = conn.execute('''SELECT oi.quantity, oi.variant_label, p.name FROM order_items oi
                            JOIN products p ON p.id = oi.product_id WHERE oi.order_id = ? ORDER BY oi.id''', (order['id'],)).fetchall()
    what = ', '.join(f"{i['name']}{' (' + i['variant_label'] + ')' if i['variant_label'] else ''} x{i['quantity']}"
                     for i in items[:3]) + (f' +{len(items) - 3} more' if len(items) > 3 else '')
    where = 'pickup' if order['delivery_method'] == 'pickup' else (order['delivery_zone'] or 'delivery')
    who = ' '.join(filter(None, [order['contact_name'], order['contact_phone']]))
    wallet = float(dict(order).get('wallet_used') or 0)
    if wallet and not order['total_amount']:
        money = f"{_money(wallet)} paid from wallet"           # not "KSh 0 (Wallet)"
    elif wallet:
        money = f"{_money(order['total_amount'])} ({order['payment_method']}) + {_money(wallet)} from wallet"
    else:
        money = f"{_money(order['total_amount'])} ({order['payment_method']})"
    return (f"{SITE_NAME}: {headline} #{order['id']}, {money}. "
            f"{who}, {where}. {what}. ")


def order_event(order_id, event):
    """Called after an order is placed / paid / cancelled. Never raises."""
    link_to_return = None
    try:
        settings = get_shop_settings()
        wanted = events_on(settings)
        if not wanted or not (phones(settings) or settings.get('alert_email')):
            return None
        with get_db_connection() as conn:
            order = conn.execute('SELECT * FROM orders WHERE id = ?', (order_id,)).fetchone()
            if not order or (event == 'new_order' and order['status'] == 'Pending Payment'):
                return None                     # M-Pesa orders alert when the money arrives
            sold_out = _sold_out(conn, order_id) if event in ('new_order', 'paid') and 'sold_out' in wanted else []
            headline = {'new_order': 'New order', 'paid': 'M-Pesa paid for order',
                        'cancelled': 'Customer cancelled order', 'return': 'Return requested for order'}[event]
            text = order_text(conn, order, headline) if event in wanted else ''
            if text and event == 'return':
                from shop.returns import REASON_LABELS, WANTS
                r = conn.execute('SELECT id, reason, wants FROM return_requests WHERE order_id = ? ORDER BY id DESC',
                                 (order_id,)).fetchone()
                if r:
                    text += f"Reason: {REASON_LABELS.get(r['reason'], r['reason'])}. Wants: {WANTS.get(r['wants'], '').lower()}. "
                    link_to_return = public_url('admin.admin_return', return_id=r['id'])
        link = public_url('admin.admin_order_details', order_id=order_id)
        if link_to_return:
            link = link_to_return
        if text:
            if sold_out:
                text += f"Now sold out: {', '.join(sold_out)}. "
            return deliver(f'{headline} #{order_id} - {SITE_NAME}', text + link, settings)
        if sold_out:
            return deliver(f'Sold out: {sold_out[0]} - {SITE_NAME}',
                           f"{SITE_NAME}: now sold out: {', '.join(sold_out)} (order #{order_id}). Restock: "
                           + public_url('admin.admin_products'), settings)
    except Exception as e:
        current_app.logger.exception(f'Order alert for #{order_id} failed: {e}')
    return None


def payment_problem(order_id, what):
    """Money that needs a person: an underpayment, or a payment after the order was closed.
    Sent whatever the alert choices are (only quiet hours hold back the SMS). Never raises."""
    return _needs_a_person(order_id, 'Payment needs checking', what)


def delivery_problem(order_id, what):
    """The rider could not hand over a parcel. Sent whatever the alert choices are: a rider is waiting. Never raises."""
    return _needs_a_person(order_id, 'Not delivered', f'the rider could not deliver ("{what}"). Call the customer')


def _needs_a_person(order_id, subject, what):
    try:
        settings = get_shop_settings()
        if not (phones(settings) or settings.get('alert_email')):
            return None
        link = public_url('admin.admin_order_details', order_id=order_id)
        return deliver(f'{subject}: order #{order_id} - {SITE_NAME}',
                       f'{SITE_NAME}: order #{order_id}: {what}. Check it: {link}', settings)
    except Exception as e:
        current_app.logger.exception(f'Alert "{subject}" for #{order_id} failed: {e}')
    return None


# ---------------------------------------------------------------- the admin page chime
def admin_summary(conn):
    """For the admin pages' sound/badge: orders still to handle, and the newest of them."""
    marks = ', '.join('?' for _ in TO_HANDLE)
    row = conn.execute(f'SELECT COUNT(*) AS n, MAX(id) AS last FROM orders WHERE status IN ({marks})', TO_HANDLE).fetchone()
    newest = None
    if row['last']:
        o = conn.execute('SELECT id, total_amount + COALESCE(wallet_used, 0) AS total_amount, contact_name FROM orders WHERE id = ?', (row['last'],)).fetchone()
        newest = {'id': o['id'], 'text': f"#{o['id']} · {_money(o['total_amount'])} · {o['contact_name'] or ''}".strip(' ·')}
    new_returns = conn.execute("SELECT COUNT(*) FROM return_requests WHERE status = 'requested'").fetchone()[0] or 0
    return {'to_handle': row['n'] or 0, 'last': row['last'] or 0, 'newest': newest, 'returns': new_returns}
