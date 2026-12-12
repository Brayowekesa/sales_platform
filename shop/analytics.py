"""Visitor numbers, kept on our own server: no Google Analytics, no cookies, no cookie banner.

Each page a shopper opens is one row in `page_views`. Who they are is never stored: the
"visitor" column is a hash of (today's random salt + IP address + browser), and the salt is
replaced every day and the old one thrown away, so the same person gets a new ID each day and
the IDs can't be turned back into IP addresses. That gives "visits" (unique visitors per day),
which is what a small shop needs.

Not counted: bots and link previews (WhatsApp, Facebook...), staff accounts, admin pages, files,
anything that isn't a normal page, and browsers that send "do not track" (DNT / Sec-GPC).
"""
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from flask import current_app, request
from flask_login import current_user

from shop.db import get_db_connection
from shop.helpers import SHOP_TZ

KEEP_DAYS = 400
BOT_RE = re.compile(r'bot|crawl|spider|slurp|preview|facebookexternalhit|whatsapp|telegram|headless|lighthouse|'
                    r'curl|wget|python|httpx|okhttp|java/|monitor|uptime|pingdom|scan', re.I)
PHONE_RE = re.compile(r'mobi|android|iphone|ipod|kaios|opera mini', re.I)
KINDS = {
    'store.index': 'home', 'store.product_details': 'product', 'store.search': 'search',
    'cart.view_cart': 'cart', 'orders.checkout': 'checkout', 'deals.deal_list': 'deals', 'deals.deal_page': 'deals',
}
SOURCES = [   # (text in the referrer host or utm_source, name shown to staff)
    ('instagram', 'Instagram'), ('facebook', 'Facebook'), ('fb.', 'Facebook'), ('tiktok', 'TikTok'),
    ('whatsapp', 'WhatsApp'), ('wa.me', 'WhatsApp'), ('google', 'Google'), ('bing', 'Bing'),
    ('youtube', 'YouTube'), ('t.co', 'X (Twitter)'), ('twitter', 'X (Twitter)'), ('x.com', 'X (Twitter)'),
    ('telegram', 'Telegram'), ('jiji', 'Jiji'), ('linkedin', 'LinkedIn'),
]


def local_today():
    return datetime.now(timezone.utc).astimezone(SHOP_TZ).date()


def _salt(conn, day):
    """Today's random salt (shared by all workers through the settings table); yesterday's is deleted."""
    cache = current_app.extensions.setdefault('visit_salt', {})   # per app (= per database)
    if day in cache:
        return cache[day]
    row = conn.execute("SELECT value FROM settings WHERE key = 'visit_salt'").fetchone()
    if row and row['value'] and row['value'].startswith(day + ':'):
        salt = row['value'].split(':', 1)[1]
    else:
        salt = secrets.token_hex(16)
        conn.execute("INSERT INTO settings (key, value) VALUES ('visit_salt', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (f'{day}:{salt}',))
        cutoff = (local_today() - timedelta(days=KEEP_DAYS)).isoformat()
        conn.execute('DELETE FROM page_views WHERE day < ?', (cutoff,))     # once a day: drop very old rows
    cache.clear()
    cache[day] = salt
    return salt


def source_of(req):
    """'Instagram', 'Google'... from ?utm_source= or another site's link; None for our own pages / unknown."""
    utm = (req.args.get('utm_source') or '').strip().lower()[:40]
    host = ''
    if not utm:
        ref = req.referrer or ''
        host = (urlparse(ref).hostname or '').lower()
        if not host or host == (req.host or '').split(':')[0].lower():
            return None
    text = utm or host
    for needle, name in SOURCES:
        if needle in text:
            return name
    if utm:
        return re.sub(r'[^a-z0-9 ._-]', '', utm)[:30].title() or None
    return host[4:] if host.startswith('www.') else host[:60]


def should_count(response):
    if request.method != 'GET' or response.status_code != 200 or response.mimetype != 'text/html':
        return False
    if not request.endpoint or request.endpoint.startswith(('admin.', 'static')) or request.path.startswith('/admin'):
        return False
    if request.headers.get('DNT') == '1' or request.headers.get('Sec-GPC') == '1':
        return False
    if request.headers.get('Purpose') == 'prefetch' or request.headers.get('Sec-Purpose', '').startswith('prefetch'):
        return False
    ua = request.headers.get('User-Agent', '')
    if not ua or BOT_RE.search(ua):
        return False
    if getattr(current_user, 'is_authenticated', False) and getattr(current_user, 'is_admin', False):
        return False
    return True


def record_page_view(response):
    """after_request hook. Never breaks or slows the page noticeably (one small insert)."""
    try:
        if not current_app.config.get('VISITOR_STATS', True) or not should_count(response):
            return response
        kind = KINDS.get(request.endpoint, 'page')
        if kind == 'home' and request.args.get('category', 'All') != 'All':
            kind = 'category'
        product_id = (request.view_args or {}).get('product_id') if kind == 'product' else None
        ua = request.headers.get('User-Agent', '')
        from shop.security import client_ip
        day = local_today().isoformat()
        with get_db_connection() as conn:
            visitor = hashlib.sha256(f'{_salt(conn, day)}|{client_ip()}|{ua}'.encode()).hexdigest()[:20]
            conn.execute('INSERT INTO page_views (day, visitor, kind, product_id, source, device) VALUES (?, ?, ?, ?, ?, ?)',
                         (day, visitor, kind, product_id, source_of(request), 'phone' if PHONE_RE.search(ua) else 'computer'))
    except Exception as e:
        current_app.logger.exception(f'Could not record page view: {e}')
    return response


def init_app(app):
    app.after_request(record_page_view)


# ---------------------------------------------------------------- the report
def visitor_report(conn, start, end):
    """Everything the Visitors page shows, for Nairobi days start..end (dates)."""
    a, b = start.isoformat(), end.isoformat()
    visit = "day || '|' || visitor"                                   # one visit = one visitor on one day

    def visits(where='', params=()):
        return conn.execute(f'SELECT COUNT(DISTINCT {visit}) FROM page_views WHERE day >= ? AND day <= ? {where}',
                            (a, b, *params)).fetchone()[0] or 0

    total_visits = visits()
    page_views = conn.execute('SELECT COUNT(*) FROM page_views WHERE day >= ? AND day <= ?', (a, b)).fetchone()[0] or 0
    per_day = {r['day']: (r['visits'], r['views']) for r in conn.execute(
        f'SELECT day, COUNT(DISTINCT {visit}) AS visits, COUNT(*) AS views FROM page_views '
        'WHERE day >= ? AND day <= ? GROUP BY day', (a, b)).fetchall()}
    days, d = [], start
    while d <= end:
        v = per_day.get(d.isoformat(), (0, 0))
        days.append({'label': d.strftime('%d %b'), 'visits': v[0], 'views': v[1]})
        d += timedelta(days=1)

    # orders placed in the same Nairobi days (not cancelled / failed / refunded)
    from shop.admin.dashboard import local_day_start_utc, not_a_sale_sql
    cond, vals = not_a_sale_sql('o.status')
    t0, t1 = local_day_start_utc(start), local_day_start_utc(end + timedelta(days=1))
    orders = conn.execute(f'SELECT COUNT(*) FROM orders o WHERE o.order_date >= ? AND o.order_date < ? AND {cond}',
                          (t0, t1, *vals)).fetchone()[0] or 0

    funnel = [
        ('Visited the shop', total_visits),
        ('Looked at a product', visits("AND kind = 'product'")),
        ('Opened their cart', visits("AND kind = 'cart'")),
        ('Started checkout', visits("AND kind = 'checkout'")),
        ('Placed an order', orders),
    ]
    top = conn.execute('''SELECT pv.product_id, p.name, COUNT(*) AS views, COUNT(DISTINCT pv.day || '|' || pv.visitor) AS visitors
                           FROM page_views pv JOIN products p ON p.id = pv.product_id
                           WHERE pv.day >= ? AND pv.day <= ? AND pv.kind = 'product'
                           GROUP BY pv.product_id, p.name ORDER BY visitors DESC, views DESC LIMIT 15''', (a, b)).fetchall()
    sold = {}
    if top:
        marks = ', '.join('?' for _ in top)
        sold = {r['product_id']: (r['orders'], r['units']) for r in conn.execute(
            f'''SELECT oi.product_id, COUNT(DISTINCT oi.order_id) AS orders, SUM(oi.quantity) AS units
                FROM order_items oi JOIN orders o ON o.id = oi.order_id
                WHERE o.order_date >= ? AND o.order_date < ? AND {cond} AND oi.product_id IN ({marks})
                GROUP BY oi.product_id''', (t0, t1, *vals, *[r['product_id'] for r in top])).fetchall()}
    products = []
    for r in top:
        o, units = sold.get(r['product_id'], (0, 0))
        products.append({'id': r['product_id'], 'name': r['name'], 'views': r['views'], 'visitors': r['visitors'],
                         'orders': o, 'units': units or 0,
                         'rate': round(100 * o / r['visitors'], 1) if r['visitors'] else 0})

    with_source = visits('AND source IS NOT NULL')
    sources = [{'name': r['source'], 'visits': r['n']} for r in conn.execute(
        f'''SELECT source, COUNT(DISTINCT {visit}) AS n FROM page_views WHERE day >= ? AND day <= ? AND source IS NOT NULL
            GROUP BY source ORDER BY n DESC LIMIT 10''', (a, b)).fetchall()]
    direct = max(0, total_visits - with_source)
    if direct:
        sources.append({'name': 'Direct or chat links', 'visits': direct})
    sources.sort(key=lambda s: -s['visits'])
    devices = {r['device']: r['n'] for r in conn.execute(
        f'SELECT device, COUNT(DISTINCT {visit}) AS n FROM page_views WHERE day >= ? AND day <= ? GROUP BY device',
        (a, b)).fetchall()}
    from shop.search import top_misses
    return {
        'search_misses': top_misses(conn, a, b),
        'visits': total_visits, 'page_views': page_views, 'orders': orders,
        'conversion': round(100 * orders / total_visits, 1) if total_visits else 0,
        'pages_per_visit': round(page_views / total_visits, 1) if total_visits else 0,
        'days': days, 'funnel': funnel, 'products': products, 'sources': sources,
        'phone_share': round(100 * devices.get('phone', 0) / max(1, sum(devices.values()))),
        'devices': devices,
    }
