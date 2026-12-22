"""Shop front: home page, product pages, reviews, search."""
import re
from shop.recommend import also_like, recent_ids, recently_viewed, remember_view
from shop.reminders import maybe_send_in_background
from shop.deals import deal_info, open_deal_for_product, open_deals, utc_now_str
from shop.pricing import price_chart
from datetime import datetime
from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from shop import order_services, search as product_search
from shop.analytics import local_today
from shop.categories import ACTIVE, DRAFT, ON_SALE, menu
from shop.db import DatabaseError, IntegrityError, get_db_connection
from shop.forms import ReviewForm
from shop.helpers import active_delivery_zones, product_photos
from shop.security import log_activity
from shop.variants import load_variants, options_of


bp = Blueprint('store', __name__)

# Sort options for the product grid (fixed SQL, chosen by key - never from user text)
SORT_ORDERS = {
    'newest': 'added_at DESC, id DESC',
    'price_low': 'price ASC, id DESC',
    'price_high': 'price DESC, id DESC',
}
SEARCH_PER_PAGE = 20      # full rows on phones (2), tablets (4) and computers (5)
SUGGESTIONS = 6             # products shown under the search box while typing



_BANNER_TARGET = re.compile(r'^/(product|deals)/(\d+)(?:[/?#].*)?$')


def add_product_photos_to_banners(conn, promotions):
    """A banner without its own picture that links to a product or a Pamoja deal shows that product's photo.
    Honest prices: a banner shows a price only when it links to one product, and then it is always that
    product's price today (a typed banner price could drift from what the cart charges)."""
    for promo in promotions:
        promo['banner_price'] = None
        m = _BANNER_TARGET.match(promo.get('target_url') or '')
        if not m:
            continue
        kind, ref = m.group(1), int(m.group(2))
        if kind == 'product':
            row = conn.execute('SELECT image, price, status FROM products WHERE id = ?', (ref,)).fetchone()
            if row and row['status'] == 'active':
                promo['banner_price'] = row['price']
        else:
            row = conn.execute('SELECT p.image FROM group_deals d JOIN products p ON p.id = d.product_id WHERE d.id = ?',
                               (ref,)).fetchone()
        if row and row['image'] and not promo.get('image_path'):
            promo['product_image'] = row['image']


@bp.route('/')  # public: visitors can browse without an account # Keep this if you want the homepage to require login
def index():
    maybe_send_in_background()          # cart reminders, at most every 15 minutes (cron also runs them)
    category_filter = request.args.get('category', 'All')
    sort = request.args.get('sort', 'newest')
    if sort not in SORT_ORDERS:
        sort = 'newest'
    page = max(1, min(request.args.get('page', 1, type=int), 10000))   # a huge or negative page can't break the query
    per_page = 12  # fills 2-, 3- and 4-column grids evenly
    include_sold_out = request.args.get('stock') == 'all'           # default: in-stock items only
    min_price = request.args.get('min_price', type=float)
    max_price = request.args.get('max_price', type=float)
    min_price = min_price if min_price and min_price > 0 else None
    max_price = max_price if max_price and max_price > 0 else None

    # Initialize lists
    active_promotions = []
    products = []
    featured_products = [] # Initialize featured_products list
    total_products = 0

    try:
        with get_db_connection() as conn:
            # Fetch active promotions
            active_promotions_raw = conn.execute(
                '''SELECT * FROM promotions WHERE is_active = 1
                   AND (starts_at IS NULL OR starts_at <= ?) AND (ends_at IS NULL OR ends_at > ?)
                   ORDER BY display_order ASC, id DESC''', (utc_now_str(), utc_now_str())   # scheduled banners
            ).fetchall()
            for promo_row in active_promotions_raw:
                active_promotions.append(dict(promo_row))
            add_product_photos_to_banners(conn, active_promotions)

            # --- Product Fetching Logic (Main paginated list) ---
            # (Your original product fetching logic for the main grid)
            base_products_query_select = 'SELECT *' # Explicitly select columns
            base_products_query_from = 'FROM products'
            base_count_query = 'SELECT COUNT(id) FROM products'
            
            filter_conditions = [ON_SALE]     # drafts and archived products aren't in the shop
            query_values = []

            if category_filter != 'All':
                filter_conditions.append('category = ?')
                query_values.append(category_filter)
            if not include_sold_out:
                filter_conditions.append('stock > 0')
            if min_price is not None:
                filter_conditions.append('price >= ?')
                query_values.append(min_price)
            if max_price is not None:
                filter_conditions.append('price <= ?')
                query_values.append(max_price)
            
            # search_term = request.args.get('q')
            # if search_term:
            #     filter_conditions.append('(name LIKE ? OR description LIKE ?)')
            #     query_values.extend([f'%{search_term}%', f'%{search_term}%'])

            where_clause = ''
            if filter_conditions:
                where_clause = ' WHERE ' + ' AND '.join(filter_conditions)
            
            final_base_count_query = base_count_query + where_clause
            total_products_result = conn.execute(final_base_count_query, tuple(query_values)).fetchone()
            total_products = total_products_result[0] if total_products_result and total_products_result[0] is not None else 0

            offset = (page - 1) * per_page
            products_sql = f'{base_products_query_select} {base_products_query_from}{where_clause} ORDER BY {SORT_ORDERS[sort]} LIMIT ? OFFSET ?'
            raw_products = conn.execute(products_sql, tuple(query_values + [per_page, offset])).fetchall()
            
            for prod_row in raw_products:
                prod_dict = dict(prod_row)
                if prod_dict.get('added_at') and isinstance(prod_dict['added_at'], str):
                    try:
                        prod_dict['added_at'] = datetime.strptime(prod_dict['added_at'], '%Y-%m-%d %H:%M:%S')
                    except ValueError:
                        current_app.logger.warning(f"Could not read added_at {prod_dict['added_at']!r} of product {prod_dict['id']}")
                products.append(prod_dict)
            # --- End Main Product Fetching Logic ---

            # --- NEW: Fetch products for the "Featured/Horizontal Scroll" section ---
            # Example: Fetch first 8 most recent products.
            # Customize this query (e.g., WHERE is_featured = 1) as needed.
            featured_products_raw = conn.execute(
                '''SELECT * FROM products
                   WHERE stock > 0 AND status = 'active'
                   ORDER BY (was_price_verified = 1 AND original_price IS NOT NULL AND original_price > price) DESC, added_at DESC
                   LIMIT 8'''  # deals first, then newest in-stock items
            ).fetchall()
            
            for prod_row_featured in featured_products_raw:
                prod_dict_featured = dict(prod_row_featured)
                # Date parsing for 'added_at' if you display it in the card for these featured products
                if prod_dict_featured.get('added_at') and isinstance(prod_dict_featured['added_at'], str):
                    try:
                        prod_dict_featured['added_at'] = datetime.strptime(prod_dict_featured['added_at'], '%Y-%m-%d %H:%M:%S')
                    except ValueError:
                        current_app.logger.warning(f"Could not read added_at of product {prod_dict_featured['id']}")
                featured_products.append(prod_dict_featured)
            # --- END NEW ---

            # Categories for sidebar (using categories_for_navbar from context_processor is often sufficient)
            # No need to redefine if your context_processor handles 'categories_for_navbar'

    except DatabaseError as e: # Catch potential database errors
        current_app.logger.exception(f"Database error on the home page: {e}")
        # Initialize to empty lists if DB error occurs, so template doesn't break
        active_promotions = []
        products = []
        featured_products = []
        total_products = 0
        # flash("Could not retrieve data. Please try again later.", "danger") # Inform user

    total_pages = (total_products + per_page - 1) // per_page if total_products > 0 else 0
    
    pagination_query_params = {}
    if category_filter != 'All':
        pagination_query_params['category'] = category_filter
    if sort != 'newest':
        pagination_query_params['sort'] = sort
    if include_sold_out:
        pagination_query_params['stock'] = 'all'
    for key, value in (('min_price', min_price), ('max_price', max_price)):
        if value is not None:
            pagination_query_params[key] = f'{value:g}'
    # if search_term: 
    #     pagination_query_params['q'] = search_term

    home_deals = []
    if category_filter == 'All':
        with get_db_connection() as conn:
            for row in open_deals(conn, limit=3):
                info = deal_info(conn, row)
                info.update(product_name=row['product_name'], product_image=row['product_image'])
                home_deals.append(info)
    recent = []
    if category_filter == 'All' and page == 1 and recent_ids():
        with get_db_connection() as conn:
            recent = recently_viewed(conn)
    return render_template(
        'index.html',
        home_deals=home_deals,
        recently_viewed=recent,
        products=products,                      # Main paginated product list
        featured_products=featured_products,    # NEW: For the horizontal scroll section
        # categories=page_categories,           # Only if you fetch page_categories specifically here
        current_category=category_filter,
        current_sort=sort,
        include_sold_out=include_sold_out, min_price=min_price, max_price=max_price,
        per_page=per_page,
        current_page=page,
        total_pages=total_pages,
        total_products=total_products,
        title='Home' if category_filter == 'All' else category_filter,
        endpoint='store.index',                       # For pagination
        query_params=pagination_query_params,   # For pagination
        promotions=active_promotions            # For the carousel
    )


@bp.route('/product/<int:product_id>')
def product_details(product_id):
    review_form = ReviewForm()
    product_data_for_template = None # Initialize
    processed_reviews = []       # Initialize

    try:
        with get_db_connection() as conn:
            product_raw = conn.execute('SELECT * FROM products WHERE id = ?', (product_id,)).fetchone()
            staff = current_user.is_authenticated and current_user.is_admin
            if not product_raw or (product_raw['status'] == DRAFT and not staff):
                abort(404)            # the proper "page not found" page, not the home page with a red bar
            if product_raw['status'] != ACTIVE:
                g.noindex = True          # archived or a draft preview: keep it off Google
            
            # Process product data (e.g., if it also has dates that need parsing for this page)
            product_data_for_template = dict(product_raw) # Convert to dict
            # Example: If product also had an 'added_at' to display and parse:
            # if product_data_for_template.get('added_at') and isinstance(product_data_for_template['added_at'], str):
            #     try:
            #         product_data_for_template['added_at'] = datetime.strptime(product_data_for_template['added_at'], '%Y-%m-%d %H:%M:%S')
            #     except ValueError:
            #         current_app.logger.warning(f"Could not parse added_at for product {product_id} in product_details")


            can_review = current_user.is_authenticated and bool(received_product(conn, current_user.id, product_id))
            reviews_raw = conn.execute('''
                SELECT r.rating, r.comment, r.created_at, u.username,
                       EXISTS (SELECT 1 FROM order_items oi JOIN orders o ON o.id = oi.order_id
                               WHERE o.user_id = r.user_id AND oi.product_id = r.product_id AND o.status = 'Delivered') AS verified
                FROM reviews r
                JOIN users u ON r.user_id = u.id
                WHERE r.product_id = ?
                ORDER BY r.created_at DESC
            ''', (product_id,)).fetchall()

            for review_row in reviews_raw:
                review_dict = dict(review_row) # Convert the row to a mutable dictionary
                if review_dict.get('created_at') and isinstance(review_dict['created_at'], str):
                    try:
                        # Attempt to parse the datetime string. Adjust format if necessary.
                        # Common SQLite DATETIME format is '%Y-%m-%d %H:%M:%S'
                        review_dict['created_at'] = datetime.strptime(review_dict['created_at'], '%Y-%m-%d %H:%M:%S')
                    except ValueError:
                        current_app.logger.warning(f"Could not read created_at {review_dict['created_at']!r} of a review")
                        # review_dict['created_at'] = None # Or keep as string and let template handle N/A
                processed_reviews.append(review_dict)
            
    except DatabaseError as e:
        flash("A database error occurred while fetching product details.", "danger")
        current_app.logger.exception(f"Database error on product page {product_id}: {e}")
        return redirect(url_for('store.index')) # Or an error page

    if not product_data_for_template: # Should have been caught by 'if not product_raw' but as a safeguard
        flash('Product data could not be loaded.', 'danger')
        return redirect(url_for('store.index'))

    with get_db_connection() as conn:
        photos = product_photos(conn, product_id, product_data_for_template.get('image')) or [None]
        chart = price_chart(conn, product_id)
        deal_row = open_deal_for_product(conn, product_id)
        deal = deal_info(conn, deal_row, current_user.id if current_user.is_authenticated else None) if deal_row else None
        variants = load_variants(conn, product_id)
        also = also_like(conn, [product_id])
        recent = recently_viewed(conn, exclude={product_id})
        service_offer = order_services.offer_for(conn, product_data_for_template['name']) if not deal else None
    remember_view(product_id)
    ratings = [r['rating'] for r in processed_reviews if r.get('rating')]
    my_review = None
    if current_user.is_authenticated:
        my_review = next((r for r in processed_reviews if r['username'] == current_user.username), None)
        if my_review and not review_form.comment.data:
            review_form.comment.data = my_review.get('comment')
    return render_template(
        'product_details.html',
        deal=deal,
        variants=variants,
        options=options_of(variants),
        delivery_hint=delivery_hint(),
        rating_avg=round(sum(ratings) / len(ratings), 1) if ratings else None,
        my_review=my_review,
        can_review=can_review,
        photos=photos,
        chart=chart,
        also_like=also,
        recently_viewed=recent,
        product=product_data_for_template,  # Pass the (potentially processed) product dict
        reviews=processed_reviews,          # Pass the list of processed review dicts
        review_form=review_form,
        service_offer=service_offer, service_chosen=service_offer and order_services.chosen().get(str(product_id)) == service_offer['service']['id'],
        title=product_data_for_template['name']
    )


def delivery_hint():
    """Cheapest delivery option and whether pickup exists, for the reassurance lines next to "Add to cart"."""
    try:
        zones = active_delivery_zones()
    except DatabaseError:
        return None
    deliveries = [z for z in zones if z['kind'] != 'pickup']
    cheapest = min(deliveries, key=lambda z: float(z['fee'] or 0)) if deliveries else None
    return {'cheapest': cheapest, 'pickup': any(z['kind'] == 'pickup' for z in zones)} if zones else None


def received_product(conn, user_id, product_id):
    """True if this customer has a delivered order containing the product."""
    return conn.execute('''SELECT 1 FROM order_items oi JOIN orders o ON o.id = oi.order_id
                           WHERE o.user_id = ? AND oi.product_id = ? AND o.status = 'Delivered' LIMIT 1''',
                        (user_id, product_id)).fetchone() is not None


@bp.route('/product/<int:product_id>/review', methods=['POST'])
@login_required
def add_review(product_id):
    form = ReviewForm()
    if form.validate_on_submit(): # Using WTForms for validation
        rating = form.rating.data # Expecting 1-5, will need to validate this
        comment = form.comment.data
        try:
            # Validate rating (e.g., if it's from a select field, it might already be somewhat validated)
            rating_int = int(rating)
            if not (1 <= rating_int <= 5):
                flash('Rating must be between 1 and 5.', 'danger')
                return redirect(url_for('store.product_details', product_id=product_id))

            with get_db_connection() as conn:
                # Only customers who received the product can review it (no fake reviews)
                if not received_product(conn, current_user.id, product_id):
                    flash('Only customers who bought and received this product can review it.', 'warning')
                    return redirect(url_for('store.product_details', product_id=product_id))

                conn.execute('''
                    INSERT INTO reviews (user_id, product_id, rating, comment)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id, product_id) DO UPDATE SET
                    rating=excluded.rating, comment=excluded.comment, created_at=CURRENT_TIMESTAMP
                ''', (current_user.id, product_id, rating_int, comment))
                conn.commit()
            flash('Review submitted successfully!', 'success')
            log_activity("Review added", user_id=current_user.id, details=f"Product ID: {product_id}, Rating: {rating_int}")
        except ValueError:
            flash('Invalid rating value.', 'danger')
        except IntegrityError: # Should be handled by ON CONFLICT now
            flash('You have already reviewed this product. Your review has been updated.', 'info')
        except Exception as e:
            current_app.logger.exception('Request failed')
            flash('Sorry, your review could not be saved. Please try again.', 'danger')
            log_activity("Review submission failed", user_id=current_user.id, details=f"Product ID: {product_id}, Error: {str(e)}")
    else:
        # Collect form errors if any and flash them
        for field, errors in form.errors.items():
            for error in errors:
                flash(f"Error in {getattr(form, field).label.text}: {error}", 'danger')
    return redirect(url_for('store.product_details', product_id=product_id))


def typed_query():
    """The search words: one line, no control characters (PostgreSQL refuses a NUL byte), not endless."""
    return ' '.join(re.sub(r'[\x00-\x1f\x7f]', ' ', request.args.get('query', '')).split())[:100]


@bp.route('/search')  # public: visitors can browse without an account
def search():
    query = typed_query()
    if not query:
        # No search term yet (e.g. the search icon on phones): show the search box and categories
        return render_template('search_results.html', query='', results=[], title='Search', total_results=0)

    page = max(1, min(request.args.get('page', 1, type=int), 10000))   # a huge or negative page can't break the query
    sort = request.args.get('sort') if request.args.get('sort') in product_search.SORTS else 'best'
    with get_db_connection() as conn:
        found = product_search.find(conn, query, SEARCH_PER_PAGE, page, sort)
        if page == 1 and sort == 'best' and (found.partial or not found.total):
            product_search.record_miss(conn, query, local_today().isoformat())    # owner sees it under Reports > Visitors
        services = matching_services(conn, query) if found.partial or not found.total else []
    log_activity("Search performed", user_id=current_user.id if current_user.is_authenticated else None, details=f"Query: {query}")
    return render_template(
        'search_results.html',
        query=query,
        results=found.rows,
        corrected=found.corrected,
        partial=found.partial,
        services=services,
        current_page=found.page,
        current_sort=sort,
        total_pages=(found.total + SEARCH_PER_PAGE - 1) // SEARCH_PER_PAGE,
        total_results=found.total,
        title=f'Search for "{query}"',
        endpoint='store.search',
        query_params={'query': query, **({'sort': sort} if sort != 'best' else {})},
        wishlist_ids=wishlist_ids_for_user(),
    )


@bp.route('/search/suggest')
def search_suggest():
    """While someone types (static/js/search.js): the first products, categories and services for these letters.
    Half-typed words are not logged and not counted as searches or page views."""
    query = typed_query()
    found, names, services = product_search.Found(), [], []
    if len(query) >= 2:
        with get_db_connection() as conn:
            found = product_search.suggest(conn, query, SUGGESTIONS)
            names = product_search.matching_categories(menu(conn, limit=100), query)[:2]
            services = matching_services(conn, query) if found.partial or not found.total else []
    if found.partial and (names or services):
        found = product_search.Found()          # "tv repair": the service is the answer, not every TV
    html = render_template('includes/_search_suggestions.html', query=query, found=found, categories=names, services=services)
    response = jsonify(html=html, count=len(found.rows) + len(names) + len(services))
    response.headers['Cache-Control'] = 'private, max-age=60'
    return response


def matching_services(conn, query):
    """Someone searching "tv repair" wants a technician, not a product: the services with that word in their name."""
    from shop import services
    wanted = {w for w in product_search.words_of(query) if len(w) > 3}
    return [s for s in services.list_services(conn) if wanted & set(product_search.words_of(s['name']))][:3] if wanted else []


def wishlist_ids_for_user():
    """Products in the logged-in customer's wishlist (filled hearts on product cards)."""
    if not current_user.is_authenticated:
        return set()
    with get_db_connection() as conn:
        return {r['product_id'] for r in conn.execute('SELECT product_id FROM wishlists WHERE user_id = ?', (current_user.id,)).fetchall()}
