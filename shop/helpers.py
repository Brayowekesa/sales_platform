"""Shared helpers: money and dates, product photos, shop settings, delivery options, template values."""
import os
import re
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import current_app, flash, request, url_for
from flask_login import current_user
from werkzeug.utils import secure_filename
from shop.config import Config
from shop.db import DatabaseError, get_db_connection
from shop.security import is_real_image
from shop.images import save_clean_image


SITE_NAME = Config.SITE_NAME
CURRENCY_SYMBOL = Config.CURRENCY_SYMBOL

PLACEHOLDER_IMAGE = 'images/placeholder.svg'


def product_img(path, size=None):
    """URL for a product/promo image. With `size` ('thumb', 'card', 'large', 'promo') a smaller WebP copy is
    used (even smaller in data-saver mode). Falls back to a placeholder when the file is missing."""
    if size:
        from shop.images import sized_url
        url = sized_url(path, size)
        if url:
            return url
    if path and os.path.isfile(os.path.join(current_app.static_folder, path)):
        return url_for('static', filename=path)
    return url_for('static', filename=PLACEHOLDER_IMAGE)


def product_srcset(path, size):
    """srcset for <img>: product_srcset(product.image, 'card') -> 'url 320w, url 480w' (or '' to leave it out)."""
    from shop.images import sized_srcset
    return sized_srcset(path, size)


SAFE_LINK_RE = re.compile(r'^(/(?!/)[^\s]*|https?://[^\s]+)$', re.I)


def safe_link_filter(url):
    """Only allow links to this site ('/...') or http(s) addresses; anything else (e.g. javascript:) becomes '#'."""
    url = (url or '').strip()
    return url if SAFE_LINK_RE.match(url) else '#'


SHOP_TZ = ZoneInfo(Config.SHOP_TIMEZONE)


def public_url(endpoint, **values):
    """Full link for emails/SMS/WhatsApp: uses PUBLIC_URL when set, never the request's Host header."""
    base = current_app.config.get('PUBLIC_URL')
    if base:
        return base.rstrip('/') + url_for(endpoint, **values)
    return url_for(endpoint, _external=True, **values)


def to_local(value):
    """Database times are UTC; show them in the shop's time zone (Nairobi by default)."""
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.strptime(value.split('.')[0], '%Y-%m-%d %H:%M:%S')
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(SHOP_TZ)


def localtime_filter(value, fmt='%d %b %Y, %H:%M'):
    local = to_local(value)
    return local.strftime(fmt) if local else (value or '')


def money_filter(value):
    """Format a number as currency, e.g. KSh 8,999 or KSh 1,249.50"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return f"{CURRENCY_SYMBOL} 0"
    return f"{CURRENCY_SYMBOL} {v:,.0f}" if v == int(v) else f"{CURRENCY_SYMBOL} {v:,.2f}"


PRODUCT_CATEGORY_CHOICES = [
    ('Electronics', 'Electronics'),
    ('Home & Kitchen', 'Home & Kitchen'),
    ('Fashion & Wear', 'Fashion & Wear'),
    ('Beauty & Personal Care', 'Beauty & Personal Care'),
    ('Health & Wellness', 'Health & Wellness'),
    ('Sports & Outdoors', 'Sports & Outdoors'),
    ('Office & School', 'Office & School'),
]


def product_category_choices(extra=None):
    """The shop's categories (Admin > Categories, in menu order), plus the product's own if it isn't one,
    so editing an older product never silently switches it to the first option."""
    from shop import categories
    names = []
    try:
        with get_db_connection() as conn:
            names = categories.names(conn)
    except DatabaseError as e:
        current_app.logger.error(f"Could not load product categories: {e}")
    if not names:
        names = [c[0] for c in PRODUCT_CATEGORY_CHOICES]
    if extra and extra not in names:
        names.append(extra)
    return [(n, n) for n in names]


def utility_processor():
    """Values every page uses. One database connection for the customer's cart count and wishlist; the
    category menu and shop settings come from short caches (shop_cache below)."""
    from shop import categories, guest_cart
    cart_item_count = 0
    wishlist_ids = set()
    logged_in = getattr(current_user, 'is_authenticated', False)
    if logged_in:
        try:
            with get_db_connection() as conn:
                cart_item_count = conn.execute('SELECT COALESCE(SUM(quantity), 0) FROM carts WHERE user_id = ?',
                                               (current_user.id,)).fetchone()[0] or 0
                # Products already in the wishlist (so cards can show a filled heart)
                wishlist_ids = {r['product_id'] for r in conn.execute(
                    'SELECT product_id FROM wishlists WHERE user_id = ?', (current_user.id,)).fetchall()}
        except DatabaseError as e:
            current_app.logger.error(f"Error fetching cart count and wishlist: {e}")
    else:
        cart_item_count = guest_cart.count()      # visitor: the cart is in their session

    # Categories for navbar: the owner's order (Admin > Categories), only ones with something on sale
    try:
        nav_categories = shop_cache('menu', lambda: _load_menu(categories)) or [c[0] for c in PRODUCT_CATEGORY_CHOICES]
    except DatabaseError as e:
        current_app.logger.error(f"Error fetching categories for navbar: {e}")
        nav_categories = [c[0] for c in PRODUCT_CATEGORY_CHOICES]

    from shop.images import data_saver_on
    return dict(
        data_saver=data_saver_on(),
        SHOP=get_shop_settings(),
        wishlist_ids=wishlist_ids,
        cart_item_count=cart_item_count,
        current_year=datetime.utcnow().year, # <<< THIS PROVIDES current_year
        SCRIPT_START_YEAR=2023, # Or your desired start year for copyright range
        categories_for_navbar=nav_categories
    )


MAX_PRODUCT_PHOTOS = 8


DEFAULT_PRODUCT_IMAGE = 'uploads/default.jpg'


def product_photos(conn, product_id, main_image):
    """All photos of a product: the main one first, then the extra ones."""
    photos = [main_image] if main_image and main_image != DEFAULT_PRODUCT_IMAGE else []
    photos += [r['path'] for r in conn.execute('SELECT path FROM product_images WHERE product_id = ? ORDER BY sort_order, id', (product_id,))]
    return photos


def _delete_upload(path):
    """Delete a photo nothing uses any more. Call it after the commit: a photo another product (an import
    can give the same one to several), or a home page banner, still shows is kept."""
    if path and path != DEFAULT_PRODUCT_IMAGE and path.startswith('uploads/'):
        with get_db_connection() as conn:
            if conn.execute('''SELECT 1 FROM products WHERE image = ? UNION SELECT 1 FROM product_images WHERE path = ?
                               UNION SELECT 1 FROM promotions WHERE image_path = ?''', (path, path, path)).fetchone():
                return
        full = os.path.join(current_app.static_folder, path)
        if os.path.isfile(full):
            try:
                os.remove(full)
            except OSError as e:
                current_app.logger.error(f"Could not delete {full}: {e}")


def valid_photo_upload(file_storage):
    """A real PNG, JPG, GIF or WebP photo (checked by its content, not just the name)."""
    from shop.delivery import is_real_webp
    name = file_storage.filename or ''
    ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
    allowed = current_app.config.get('PHOTO_EXTENSIONS', {'png', 'jpg', 'jpeg', 'gif', 'webp'})
    return ext in allowed and (is_real_image(file_storage) or (ext == 'webp' and is_real_webp(file_storage)))


def max_upload_mb():
    """The upload limit per form (MAX_CONTENT_LENGTH) in whole MB, for help texts and the 413 page."""
    return int((current_app.config.get('MAX_CONTENT_LENGTH') or 0) // (1024 * 1024))


def save_product_photos(product_id):
    """Apply the photo section of the product form: remove ticked photos, add uploads, pick the main photo."""
    with get_db_connection() as conn:
        row = conn.execute('SELECT image FROM products WHERE id = ?', (product_id,)).fetchone()
        if not row:
            return
        photos = product_photos(conn, product_id, row['image'])
        # 1. remove (only photos that belong to this product)
        removed = []
        for path in request.form.getlist('remove_photo'):
            if path in photos:
                photos.remove(path)
                removed.append(path)
        # 2. add new uploads
        skipped = 0
        for f in request.files.getlist('photos'):
            if not f or not f.filename:
                continue
            if len(photos) >= MAX_PRODUCT_PHOTOS:
                skipped += 1
                continue
            if not valid_photo_upload(f):
                flash(f'"{f.filename}" is not a PNG, JPG, GIF or WebP image and was skipped.', 'warning')
                continue
            filename = f"{uuid.uuid4().hex[:8]}_{secure_filename(f.filename)}"
            try:
                save_clean_image(f, os.path.join(current_app.config['UPLOAD_FOLDER'], filename))
            except ValueError:
                flash(f'"{f.filename}" could not be read as a photo and was skipped.', 'warning')
                continue
            photos.append(f"uploads/{filename}")
        if skipped:
            flash(f'Only {MAX_PRODUCT_PHOTOS} photos per product - {skipped} photo(s) were not added.', 'warning')
        # 3. main photo
        wanted = request.form.get('main_photo')
        if wanted in photos:
            photos.remove(wanted)
            photos.insert(0, wanted)
        main = photos[0] if photos else DEFAULT_PRODUCT_IMAGE
        conn.execute('UPDATE products SET image = ? WHERE id = ?', (main, product_id))
        conn.execute('DELETE FROM product_images WHERE product_id = ?', (product_id,))
        conn.executemany('INSERT INTO product_images (product_id, path, sort_order) VALUES (?, ?, ?)',
                         [(product_id, p, i) for i, p in enumerate(photos[1:])])
        conn.commit()
    for path in removed:
        _delete_upload(path)


def photos_lost_note():
    """The form is shown again with a mistake to fix: a browser can't keep the chosen photos, so say so."""
    if any(f and f.filename for f in request.files.values()):
        flash('Fix the fields marked below, then choose the photos again: the browser does not keep them.', 'warning')


SHOP_SETTING_FIELDS = [
    # key, label, help text
    ('tagline', 'Short description', 'One line about the shop, shown in the footer and link previews.'),
    ('phone', 'Phone number', 'Shown in the footer and on the Contact page, e.g. 0712 345 678.'),
    ('whatsapp', 'WhatsApp number', 'For the WhatsApp button, e.g. 0712 345 678 (leave empty to hide it).'),
    ('email', 'Email address', 'Customer support email.'),
    ('address', 'Shop address', 'Street, building and town.'),
    ('hours', 'Opening hours', 'e.g. Mon-Sat 8am-7pm.'),
    ('map_url', 'Google Maps link', 'Paste the "Share" link of your shop on Google Maps (optional).'),
    ('facebook', 'Facebook page link', 'Optional.'),
    ('instagram', 'Instagram link', 'Optional.'),
    ('tiktok', 'TikTok link', 'Optional.'),
    ('returns_days', 'Return window (days)', 'How many days customers have to return an item. Default 7.'),
    ('cart_reminder_hours', 'Remind after (hours)', 'Customers who leave items in their cart get one email/SMS after this many hours (at most one a week). 0 turns reminders off. Default 6.'),
    ('referral_reward', 'Invite reward (KSh)', 'A friend who joins with an invite link gets this much credit, and so does the person who invited them once the friend\'s first order is delivered. 0 turns invites off. Default 200.'),
    ('referral_min_order', 'Minimum order to use credit (KSh)', 'Credit can be used on orders whose items add up to at least this. Default 1000.'),
    ('wallet_max_balance', 'Most a wallet can hold (KSh)', 'Top-ups that would take a customer\'s wallet above this are refused. 0 stops new top-ups (customers can still spend or get back what they have). Default 50000.'),
    ('cart_reminder_code', 'Promo code in the reminder', 'Optional, e.g. KARIBU10 - mentioned in the reminder to win them back. Only shown while the code is active.'),
    ('alert_phones', 'Staff phones for order alerts', 'Up to 3 numbers, separated by commas, e.g. 0712 345 678, 0733 000 111. They get an SMS (and WhatsApp, if set up) for each alert.'),
    ('alert_email', 'Email for order alerts', 'Optional. Gets every alert by email too.'),
    ('alert_events', 'Send an alert when', ''),
    ('alert_quiet', 'Quiet hours (no SMS / WhatsApp)', 'Optional, e.g. 22-7 for 10pm to 7am. Alerts still show on admin pages and by email.'),
]


SHOP_SETTING_DEFAULTS = {
    'tagline': 'Quality electronics, fashion and home essentials, delivered across Kenya.',
    'returns_days': '7',
    'cart_reminder_hours': '6',
    'referral_reward': '200',
    'referral_min_order': '1000',
    'wallet_max_balance': '50000',
}


def shop_cache(name, load):
    """A value that rarely changes (shop settings, the category menu): read once per request, and shared
    for SHOP_CACHE_SECONDS (default 60, 0 in tests) by the requests of this server process.
    forget_cached() clears it when staff save a change; other server processes catch up within that time."""
    from flask import g, has_request_context
    import time
    per_request = g.setdefault('_shop_cache', {}) if has_request_context() else {}
    if name in per_request:
        return per_request[name]
    seconds = current_app.config.get('SHOP_CACHE_SECONDS', 0 if current_app.testing else 60)
    shared = current_app.extensions.setdefault('shop_cache', {})
    hit = shared.get(name)
    if seconds and hit and time.monotonic() - hit[0] < seconds:
        value = hit[1]
    else:
        value = load()
        shared[name] = (time.monotonic(), value)
    per_request[name] = value
    return value


def forget_cached(*names):
    """Staff changed settings/categories/products: the next read loads fresh values."""
    from flask import g, has_request_context
    shared = current_app.extensions.setdefault('shop_cache', {})
    per_request = g.get('_shop_cache', {}) if has_request_context() else {}
    for name in names or list(shared) + list(per_request):
        shared.pop(name, None)
        per_request.pop(name, None)


def _load_menu(categories):
    with get_db_connection() as conn:
        return categories.menu(conn)


def _load_settings():
    values = dict(SHOP_SETTING_DEFAULTS)
    try:
        with get_db_connection() as conn:
            for row in conn.execute('SELECT key, value FROM settings'):
                if row['value'] not in (None, ''):
                    values[row['key']] = row['value']
    except DatabaseError as e:
        current_app.logger.error(f"Could not load shop settings: {e}")
    wa = re.sub(r'\D', '', values.get('whatsapp', ''))
    if wa.startswith('0'):
        wa = '254' + wa[1:]
    values['whatsapp_link'] = f'https://wa.me/{wa}' if wa else ''
    return values


def order_no(order):
    """How customers see an order: its reference (ESA-7KQ4M2), or #id for orders made before references."""
    ref = order.get('ref') if hasattr(order, 'get') else None
    return ref or f"#{order['id']}"


def get_shop_settings():
    return dict(shop_cache('settings', _load_settings))     # a copy: callers may change it


def active_delivery_zones():
    with get_db_connection() as conn:
        return [dict(r) for r in conn.execute(
            'SELECT * FROM delivery_zones WHERE is_active = 1 ORDER BY sort_order, id').fetchall()]


def delivery_fee_for(zone, subtotal):
    """Fee for a delivery option, honouring its free-delivery threshold.
    `subtotal` is what the items cost after promo-code discounts."""
    if not zone:
        return 0
    if zone.get('free_over') and subtotal >= zone['free_over']:
        return 0
    return float(zone.get('fee') or 0)


def _names(names):
    return names[0] if len(names) == 1 else ', '.join(names[:-1]) + ' and ' + names[-1]


def delivery_fee_line(zones, items_total, zone_id=None):
    """The cart's "Delivery" line, so it says the same as the product page and checkout:
    {'fee': shillings, 'where': area name or None, 'exact': True when it is the customer's usual area,
     'pickup': True when free pickup exists}, or None with no delivery options at all.
    Without a usual area it gives the cheapest delivery fee ("From KSh 150")."""
    deliveries = [z for z in zones if z.get('kind') == 'delivery']
    pickup = any(z.get('kind') == 'pickup' for z in zones)
    mine = [z for z in deliveries if zone_id is not None and z['id'] == zone_id]
    if mine:
        return {'fee': delivery_fee_for(mine[0], items_total), 'where': mine[0]['name'], 'exact': True, 'pickup': pickup}
    if not deliveries:
        return {'fee': 0, 'where': None, 'exact': False, 'pickup': True, 'pickup_only': True} if pickup else None
    fees = [delivery_fee_for(z, items_total) for z in deliveries]
    return {'fee': min(fees), 'where': None, 'exact': False, 'pickup': pickup}


def free_delivery_hint(zones, items_total, zone_id=None):
    """What the cart says about free delivery, or None when no delivery area has a free-delivery amount.
    {'left': shillings still to add (0 = already free), 'over': the amount, 'where': area names}.
    With the customer's usual area (zone_id) it speaks about that area only; otherwise about the
    area(s) with the lowest amount. `items_total` is what the items cost (before any promo code)."""
    offers = [z for z in zones if z.get('kind') == 'delivery' and z.get('free_over')]
    if zone_id is not None:
        mine = [z for z in offers if z['id'] == zone_id]
        if mine:
            offers = mine
        elif any(z['id'] == zone_id for z in zones):
            return None                                 # their area has no free-delivery offer
    if not offers:
        return None
    over = min(float(z['free_over']) for z in offers)
    where = [z['name'] for z in offers if float(z['free_over']) == over]
    return {'left': max(0.0, over - float(items_total or 0)), 'over': over, 'where': _names(where)}
