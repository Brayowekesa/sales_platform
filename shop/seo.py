"""Getting found on Google and nice link previews on WhatsApp/Facebook.

- canonical_url(): the one address Google should use for the current page (no tracking/sort noise)
- robots_directive(): 'noindex' for private pages (cart, checkout, account, orders, admin...), also sent
  as an X-Robots-Tag header
- og_image_url(): absolute link to a 1200x630 JPEG of a product photo for link previews
- product_jsonld() / breadcrumb_jsonld() / shop_jsonld() / deal_jsonld(): structured data (schema.org)
  that templates print with |tojson inside <script type="application/ld+json">
- /sitemap.xml: every page Google should know about
"""
import re
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from flask import Blueprint, current_app, request

from shop.db import DatabaseError, get_db_connection
from shop.helpers import get_shop_settings, public_url

bp = Blueprint('seo', __name__)

# Private or utility pages: never shown in search results
NOINDEX_BLUEPRINTS = {'admin', 'cart', 'orders', 'account', 'auth'}
NOINDEX_ENDPOINTS = {'pages.offline', 'pages.data_saver', 'deals.join_deal', 'store.add_review'}
# Search results: not indexed, but Google may follow the product links on them
NOINDEX_FOLLOW_ENDPOINTS = {'store.search'}

OG_WIDTH, OG_HEIGHT = 1200, 630     # 'og' size in shop/images.py and static/images/og-default.png
DEFAULT_OG_IMAGE = 'images/og-default.png'
LOGO = 'images/icon-512.png'
INFO_PAGES = ['pages.page_delivery', 'pages.page_returns', 'pages.page_honest_prices',
              'pages.page_contact', 'pages.page_privacy', 'pages.page_terms']


def robots_directive():
    """'noindex, nofollow' (or 'noindex, follow') for pages that must not appear on Google, else None."""
    endpoint = request.endpoint or ''
    if endpoint in NOINDEX_FOLLOW_ENDPOINTS:
        return 'noindex, follow'
    if endpoint.split('.')[0] in NOINDEX_BLUEPRINTS or endpoint in NOINDEX_ENDPOINTS:
        return 'noindex, nofollow'
    return None


def add_robots_header(response):
    """after_request: X-Robots-Tag on private pages (also covers JSON, files and redirects)."""
    directive = robots_directive()
    if directive:
        response.headers.setdefault('X-Robots-Tag', directive)
    return response


def canonical_url():
    """Full, clean address of this page: path only, except ?category= and ?page= on the shop grid.

    Sort order, tracking (?utm_..., ?fbclid, ?source=app) and other query noise are dropped, so Google
    sees one page instead of many copies.
    """
    endpoint = request.endpoint
    if not endpoint or request.url_rule is None or endpoint == 'static':
        return None
    values = dict(request.view_args or {})
    if endpoint == 'store.index':
        category = (request.args.get('category') or '').strip()
        if category and category != 'All':
            values['category'] = category
        page = request.args.get('page', type=int)
        if page and page > 1:
            values['page'] = page
    try:
        return public_url(endpoint, **values)
    except Exception:          # endpoint needs values we don't have: no canonical rather than an error
        return None


def absolute_static(filename):
    return public_url('static', filename=filename)


def og_image_url(path=None):
    """Absolute link for og:image: a 1200x630 JPEG copy of `path`, or the shop's default picture."""
    from shop.images import sized_url
    return (path and sized_url(path, 'og', absolute=True)) or absolute_static(DEFAULT_OG_IMAGE)


def _photo_urls(paths, limit=3):
    from shop.images import sized_url
    urls = []
    for p in paths or []:
        url = p and sized_url(p, 'large', absolute=True)
        if url and url not in urls:
            urls.append(url)
        if len(urls) >= limit:
            break
    return urls or [absolute_static(DEFAULT_OG_IMAGE)]


def _plain(text, limit=1000):
    """Text without HTML tags and extra spaces, cut at `limit` characters."""
    text = re.sub(r'<[^>]*>', ' ', str(text or ''))
    text = re.sub(r'\s+', ' ', text).strip()
    return text if len(text) <= limit else text[:limit - 1].rsplit(' ', 1)[0] + '…'


def _as_datetime(value):
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.split('.')[0].replace('Z', ''))
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _date(value):
    value = _as_datetime(value)
    return value.strftime('%Y-%m-%d') if value else None


def _price(value):
    v = float(value or 0)
    return f'{v:.2f}'


def currency_code():
    return current_app.config.get('CURRENCY_CODE') or 'KES'


def _shop_ref():
    return {'@type': 'Organization', 'name': current_app.config['SITE_NAME'], 'url': public_url('store.index')}


def product_jsonld(product, photos=None, reviews=None):
    """schema.org Product with its offer (price, stock) and star rating, for Google's rich results."""
    from shop.pricing import honest_discount
    url = public_url('store.product_details', product_id=product['id'])
    in_stock = (product.get('stock') or 0) > 0
    offer = {
        '@type': 'Offer',
        'url': url,
        'price': _price(product.get('price')),
        'priceCurrency': currency_code(),
        'availability': 'https://schema.org/InStock' if in_stock else 'https://schema.org/OutOfStock',
        'itemCondition': 'https://schema.org/NewCondition',
        'seller': _shop_ref(),
    }
    # only when the shop has set a sale end date and the (verified) discount is still shown
    sale_end = _as_datetime(product.get('sale_end_date'))
    if sale_end and sale_end > datetime.now(timezone.utc) and honest_discount(product):
        offer['priceValidUntil'] = sale_end.strftime('%Y-%m-%d')
    data = {
        '@context': 'https://schema.org',
        '@type': 'Product',
        'name': product.get('name'),
        'url': url,
        'image': _photo_urls(photos or [product.get('image')]),
        'description': _plain(product.get('description') or product.get('name')),
        'sku': str(product.get('sku') or product['id']),
        'brand': {'@type': 'Brand', 'name': current_app.config['SITE_NAME']},
        'offers': offer,
    }
    if product.get('category'):
        data['category'] = product['category']
    ratings = [int(r['rating']) for r in (reviews or []) if r.get('rating')]
    if ratings:
        data['aggregateRating'] = {
            '@type': 'AggregateRating',
            'ratingValue': round(sum(ratings) / len(ratings), 1),
            'reviewCount': len(ratings),
            'bestRating': 5, 'worstRating': 1,
        }
    return data


def breadcrumb_jsonld(items):
    """BreadcrumbList from [(name, absolute url), ...]."""
    return {
        '@context': 'https://schema.org',
        '@type': 'BreadcrumbList',
        'itemListElement': [{'@type': 'ListItem', 'position': i, 'name': name, 'item': url}
                            for i, (name, url) in enumerate(items, start=1)],
    }


def product_breadcrumb(product):
    items = [('Home', public_url('store.index'))]
    if product.get('category'):
        items.append((product['category'], public_url('store.index', category=product['category'])))
    items.append((product.get('name'), public_url('store.product_details', product_id=product['id'])))
    return breadcrumb_jsonld(items)


def deal_jsonld(deal):
    """Product with the Pamoja deal's current price, valid until the deal ends (open deals only)."""
    url = public_url('deals.deal_page', deal_id=deal['id'])
    return {
        '@context': 'https://schema.org',
        '@type': 'Product',
        'name': deal.get('product_name'),
        'url': url,
        'image': _photo_urls([deal.get('product_image')]),
        'description': _plain(deal.get('product_description') or deal.get('product_name')),
        'sku': str(deal.get('product_id')),
        'brand': {'@type': 'Brand', 'name': current_app.config['SITE_NAME']},
        'offers': {
            '@type': 'Offer',
            'url': url,
            'price': _price(deal.get('current_price')),
            'priceCurrency': currency_code(),
            'availability': 'https://schema.org/InStock' if (deal.get('stock') or 0) > 0 else 'https://schema.org/OutOfStock',
            'itemCondition': 'https://schema.org/NewCondition',
            'priceValidUntil': _date(deal.get('ends_at')),
            'seller': _shop_ref(),
        },
    }


def shop_jsonld(shop=None):
    """The shop itself (home page): a Store (local business) when an address is set, else an OnlineStore."""
    shop = shop or get_shop_settings()
    home = public_url('store.index')
    data = {
        '@context': 'https://schema.org',
        '@type': 'Store' if shop.get('address') else 'OnlineStore',
        '@id': home + '#shop',
        'name': current_app.config['SITE_NAME'],
        'url': home,
        'logo': absolute_static(LOGO),
        'image': absolute_static(DEFAULT_OG_IMAGE),
        'description': shop.get('tagline'),
        'currenciesAccepted': currency_code(),
        'paymentAccepted': 'M-Pesa, Cash',
    }
    if shop.get('phone'):
        data['telephone'] = shop['phone']
    if shop.get('email'):
        data['email'] = shop['email']
    if shop.get('address'):
        data['address'] = {'@type': 'PostalAddress', 'streetAddress': shop['address'], 'addressCountry': 'KE'}
        if shop.get('map_url', '').startswith('https://'):
            data['hasMap'] = shop['map_url']
    social = [shop.get(k) for k in ('facebook', 'instagram', 'tiktok')]
    social = [u for u in social if u and re.match(r'^https?://', u)]
    if shop.get('whatsapp_link'):
        social.append(shop['whatsapp_link'])
    if social:
        data['sameAs'] = social
    if shop.get('phone'):
        data['contactPoint'] = {'@type': 'ContactPoint', 'telephone': shop['phone'], 'contactType': 'customer service',
                                'areaServed': 'KE', 'availableLanguage': ['English', 'Swahili']}
    return data


# ---------------------------------------------------------------- sitemap

@bp.route('/sitemap.xml')
def sitemap():
    from shop.deals import open_deals
    urls = [(public_url('store.index'), None, 'daily', '1.0')]
    try:
        with get_db_connection() as conn:
            categories = [r['category'] for r in conn.execute(
                "SELECT DISTINCT category FROM products WHERE category IS NOT NULL AND category != '' ORDER BY category")]
            for c in categories:
                urls.append((public_url('store.index', category=c), None, 'daily', '0.8'))
            products = conn.execute('''
                SELECT p.id, p.added_at, (SELECT MAX(h.changed_at) FROM price_history h WHERE h.product_id = p.id) AS changed_at
                FROM products p ORDER BY p.id''').fetchall()
            for p in products:
                dates = [d for d in (_as_datetime(p['added_at']), _as_datetime(p['changed_at'])) if d]
                lastmod = max(dates).strftime('%Y-%m-%d') if dates else None
                urls.append((public_url('store.product_details', product_id=p['id']), lastmod, 'weekly', '0.7'))
            deals = open_deals(conn)
            if deals:
                urls.append((public_url('deals.deal_list'), None, 'daily', '0.6'))
            for d in deals:
                urls.append((public_url('deals.deal_page', deal_id=d['id']), _date(d['created_at']), 'daily', '0.6'))
    except DatabaseError as e:
        current_app.logger.error(f'Could not build the sitemap: {e}')
    for endpoint in INFO_PAGES:
        urls.append((public_url(endpoint), None, 'monthly', '0.3'))

    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, lastmod, changefreq, priority in urls:
        lines.append('  <url><loc>' + escape(loc) + '</loc>'
                     + (f'<lastmod>{lastmod}</lastmod>' if lastmod else '')
                     + f'<changefreq>{changefreq}</changefreq><priority>{priority}</priority></url>')
    lines.append('</urlset>')
    response = current_app.response_class('\n'.join(lines) + '\n', mimetype='application/xml')
    response.cache_control.public = True
    response.cache_control.max_age = 3600
    return response
