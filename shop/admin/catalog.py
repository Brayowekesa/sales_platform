"""Admin: products (with photos) and promotions."""
from shop.pricing import apply_price_change, send_wishlist_alerts
import os
import uuid
from datetime import datetime
from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from werkzeug.utils import secure_filename
from shop import categories as shop_categories
from shop.categories import ACTIVE, PRODUCT_STATUS_LABELS, PRODUCT_STATUSES
from shop.db import DatabaseError, IntegrityError, get_db_connection
from shop.forms import ProductForm, PromotionForm
from shop.helpers import (MAX_PRODUCT_PHOTOS, SHOP_TZ, _delete_upload, max_upload_mb, product_category_choices, product_photos,
                          save_product_photos, to_local, valid_photo_upload)
from shop.security import admin_required, is_safe_next_url, log_activity
from shop.images import save_clean_image
from shop.variants import load_variants, parse_admin_form, save_admin_variants, summaries

from shop.admin import bp
from shop.admin.promos import _dates_ok, _local_to_utc, _utc_to_input


@bp.route('/products')
@login_required
@admin_required
def admin_products():
    page = max(1, min(request.args.get('page', 1, type=int), 10000))   # a huge or negative page can't break the query
    per_page = 10  # Number of products per admin page

    # Search the whole catalogue (not just the page on screen) and filter by category / stock
    q = (request.args.get('q') or '').strip()[:100]
    category = request.args.get('category') or ''
    stock_filter = request.args.get('stock') or ''
    status = request.args.get('status') or ''
    if status not in PRODUCT_STATUSES + ('all',):
        status = ''
    conditions, params = [], []
    if status in PRODUCT_STATUSES:
        conditions.append('status = ?')
        params.append(status)
    elif status != 'all':
        conditions.append("status != 'archived'")     # archived products only show when asked for
    if q:
        conditions.append('lower(name) LIKE lower(?)')
        params.append(f'%{q}%')
    if category:
        conditions.append('category = ?')
        params.append(category)
    if stock_filter == 'low':
        conditions.append('stock > 0 AND stock <= ?')
        params.append(current_app.config.get('LOW_STOCK_THRESHOLD', 5))
    elif stock_filter == 'out':
        conditions.append('stock <= 0')
    where = (' WHERE ' + ' AND '.join(conditions)) if conditions else ''

    with get_db_connection() as conn:
        total_products_data = conn.execute(f'SELECT COUNT(id) FROM products{where}', params).fetchone()
        total_products_count = total_products_data[0] if total_products_data else 0
        categories = shop_categories.names(conn)
        archived_count = conn.execute("SELECT COUNT(*) FROM products WHERE status = 'archived'").fetchone()[0]

        offset = (page - 1) * per_page
        raw_products = conn.execute(
            f'SELECT id, name, category, price, original_price, stock, added_at, image, status FROM products{where} ORDER BY added_at DESC, id DESC LIMIT ? OFFSET ?',
            (*params, per_page, offset)
        ).fetchall()

        products = []
        for row in raw_products:
            product_dict = dict(row) # Convert the row to a mutable dictionary
            if product_dict.get('added_at') and isinstance(product_dict['added_at'], str):
                try:
                    # Attempt to parse the datetime string. Adjust format if necessary.
                    # Common SQLite DATETIME format is '%Y-%m-%d %H:%M:%S'
                    # If it includes milliseconds: '%Y-%m-%d %H:%M:%S.%f'
                    product_dict['added_at'] = datetime.strptime(product_dict['added_at'], '%Y-%m-%d %H:%M:%S')
                except ValueError:
                    # Handle cases where parsing might fail, e.g., log it or keep as string
                    current_app.logger.warning(f"Could not parse added_at string: {product_dict['added_at']} for product ID: {product_dict['id']}")
                    # Optionally, set to None or keep as string, so template logic `if product.added_at` still works
                    # product_dict['added_at'] = None # Or keep as string and handle in template
            products.append(product_dict)
        variant_info = summaries(conn, [p['id'] for p in products])
        ids = [p['id'] for p in products]
        in_orders = {r[0] for r in conn.execute(
            f"SELECT DISTINCT product_id FROM order_items WHERE product_id IN ({', '.join('?' * len(ids))})", ids
        ).fetchall()} if ids else set()

        total_pages = (total_products_count + per_page - 1) // per_page if total_products_count > 0 else 0
        pagination_query_params = {k: v for k, v in (('q', q), ('category', category), ('stock', stock_filter),
                                                     ('status', status)) if v}

    return render_template(
        'admin/products.html',
        products=products, # Pass the processed list
        variant_info=variant_info,
        title='Products',
        q=q, category=category, stock_filter=stock_filter, categories=categories,
        status=status, status_labels=PRODUCT_STATUS_LABELS, archived_count=archived_count, in_orders=in_orders,
        total_count=total_products_count,
        low_stock_threshold=current_app.config.get('LOW_STOCK_THRESHOLD', 5),
        current_page=page,
        total_pages=total_pages,
        endpoint='admin.admin_products',
        query_params=pagination_query_params
    )


@bp.route('/products/add', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_add_product():
    form = ProductForm()
    # nothing picked at first, so a product can't land in the first category by accident
    form.category.choices = [('', 'Choose a category')] + product_category_choices()
    variant_rows, removed_variants, variant_errors = parse_admin_form(request.form) if request.method == 'POST' else ([], set(), [])
    for problem in variant_errors:
        flash(problem, 'danger')
    if form.validate_on_submit() and not variant_errors:
        try:
            name = form.name.data
            current_price_val = form.price.data # Already a float due to FloatField
            original_price_val = form.original_price.data if form.original_price.data is not None else None
            description = form.description.data
            category = form.category.data
            stock_val = form.stock.data # Already an int due to IntegerField
            status = form.status.data
            
            image_filename = None # To store the filename for the database
            default_image_path_segment = 'uploads/default.jpg'

            if form.image.data:
                image_file = form.image.data
                if image_file.filename == '': # No file selected
                    image_filename = default_image_path_segment
                elif valid_photo_upload(image_file):
                    filename = f"{uuid.uuid4().hex[:8]}_{secure_filename(image_file.filename)}"
                    try:
                        save_clean_image(image_file, os.path.join(current_app.config['UPLOAD_FOLDER'], filename))
                        image_filename = f"uploads/{filename}"
                    except ValueError:
                        flash('That photo could not be read. Using the default image.', 'warning')
                        image_filename = default_image_path_segment
                else: # File selected, but not allowed type
                    flash('Invalid image file type. Using default image if none previously set.', 'warning')
                    image_filename = default_image_path_segment # Fallback or keep existing if editing
            else: # No new image file provided
                 image_filename = default_image_path_segment


            # Logic for original_price: only set if it's greater than current_price
            db_original_price = None
            if original_price_val is not None:
                if original_price_val > current_price_val:
                    db_original_price = original_price_val
                elif original_price_val == current_price_val: # If same, no effective discount
                     db_original_price = None
                else: # original_price cannot be less than current_price if it's a "was" price
                    flash('Original price cannot be less than the current (sale) price. Original price not saved.', 'warning')
            
            with get_db_connection() as conn:
                shop_categories.ensure(conn, category)
                cur = conn.execute('''
                    INSERT INTO products (name, price, original_price, description, category, stock, image, status, added_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ''', (name, current_price_val, db_original_price, description, category, stock_val, image_filename, status))
                new_product_id = cur.lastrowid
                if variant_rows:   # sizes/colours: the product's stock is their total
                    stock_val = save_admin_variants(conn, new_product_id, variant_rows, set())
                apply_price_change(conn, new_product_id, None, current_price_val, db_original_price, stock_val)
                conn.commit()
            save_product_photos(new_product_id)
            flash('Product added successfully!', 'success')
            log_activity("Admin added product", user_id=current_user.id, details=f"Product Name: {name}")
            if variant_rows and not stock_val:
                # sizes typed without stock per size (the quick add makes them with 0): don't leave the
                # product looking "sold out" without saying why - open it to fill in each size's stock
                flash('The sizes/colours were added with 0 in stock, so customers can\'t buy this yet. '
                      'Enter how many you have of each below.', 'warning')
                return redirect(url_for('admin.admin_edit_product', product_id=new_product_id) + '#variants')
            return redirect(url_for('admin.admin_products'))
        except ValueError:
            current_app.logger.exception("Bad product data")
            flash('Some of the product details are not in the right format. Please check them and try again.', 'danger')
        except Exception as e:
            current_app.logger.exception(f"Error adding product: {e}")
            flash('Could not add product. Please try again; the details are in the server log.', 'danger')
            log_activity("Admin add product failed", user_id=current_user.id, details=str(e))
            
    return render_template('admin/add_edit_product.html', form=form, title='Add Product', action='Add',
                           variant_rows=variant_rows,
                           photos=[], max_photos=MAX_PRODUCT_PHOTOS, max_upload_mb=max_upload_mb())


def _list_to_go_back_to():
    """Where Save and Cancel lead: the page of the product list (or low stock report) the staff came from,
    with its search and filters, so restocking ten products doesn't start again from page 1 each time."""
    back = request.args.get('back') or ''
    lists = (url_for('admin.admin_products'), url_for('admin.report_low_stock'))
    return back if back.split('?')[0] in lists and is_safe_next_url(back) else lists[0]


@bp.route('/products/edit/<int:product_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_edit_product(product_id):
    product = None
    with get_db_connection() as conn: # Fetch product for GET and for current image path
        product_data_raw = conn.execute('SELECT * FROM products WHERE id = ?', (product_id,)).fetchone()
        if product_data_raw:
            product = dict(product_data_raw) # Convert to dict for easier manipulation

    if not product:
        flash('Product not found.', 'danger')
        return redirect(url_for('admin.admin_products'))

    back = _list_to_go_back_to()
    form = ProductForm() # Create empty form first
    form.category.choices = product_category_choices(product.get('category'))
    variant_rows, removed_variants, variant_errors = parse_admin_form(request.form) if request.method == 'POST' else (None, set(), [])
    for problem in variant_errors:
        flash(problem, 'danger')

    if form.validate_on_submit() and not variant_errors: # POST request
        try:
            name = form.name.data
            current_price_val = form.price.data
            original_price_val = form.original_price.data if form.original_price.data is not None else None
            description = form.description.data
            category = form.category.data
            stock_val = form.stock.data
            status = form.status.data

            image_filename = product['image'] # Keep old image by default

            if form.image.data and form.image.data.filename: # Check if a new file was actually uploaded
                image_file = form.image.data
                if valid_photo_upload(image_file):
                    # Optional: Delete old image file if it's not default.jpg and different
                    if product['image'] and product['image'] != 'uploads/default.jpg':
                        old_image_path = os.path.join(current_app.config['UPLOAD_FOLDER'], os.path.basename(product['image']))
                        if os.path.exists(old_image_path):
                            try:
                                os.remove(old_image_path)
                            except OSError as ose:
                                current_app.logger.error(f"Error deleting old image {old_image_path}: {ose}")
                    
                    filename = f"{uuid.uuid4().hex[:8]}_{secure_filename(image_file.filename)}"
                    try:
                        save_clean_image(image_file, os.path.join(current_app.config['UPLOAD_FOLDER'], filename))
                        image_filename = f"uploads/{filename}"
                    except ValueError:
                        flash('That photo could not be read. Current image retained.', 'warning')
                else:
                    flash('Invalid new image file type. Current image retained.', 'warning')
            
            db_original_price = None
            if original_price_val is not None:
                if original_price_val > current_price_val:
                    db_original_price = original_price_val
                elif original_price_val == current_price_val:
                     db_original_price = None
                else:
                    flash('Original price cannot be less than the current (sale) price. Original price not saved as entered.', 'warning')
                    # Keep existing db_original_price if the new one is invalid, or set to None
                    db_original_price = product.get('original_price') # Revert to product's current original_price or None

            # Stock changes by the difference from what the form showed, so items sold while the form was
            # open aren't put back on sale (same as sizes/colours below)
            try:
                stock_was = int(request.form['stock_was'])
            except (KeyError, TypeError, ValueError):
                stock_was = None
            with get_db_connection() as conn:
                shop_categories.ensure(conn, category)
                if stock_was is None:
                    stock_sql, stock_args = '?', (stock_val,)
                else:
                    delta = (stock_val or 0) - stock_was
                    stock_sql, stock_args = 'CASE WHEN stock + ? < 0 THEN 0 ELSE stock + ? END', (delta, delta)
                conn.execute(f'''
                    UPDATE products SET name = ?, price = ?, original_price = ?, description = ?,
                    category = ?, stock = {stock_sql}, image = ?, status = ? WHERE id = ?
                ''', (name, current_price_val, db_original_price, description, category, *stock_args, image_filename,
                      status, product_id))
                stock_val = conn.execute('SELECT stock FROM products WHERE id = ?', (product_id,)).fetchone()[0]
                # Sizes/colours: saved with the product; when there are any, stock is their total
                variant_total = save_admin_variants(conn, product_id, variant_rows, removed_variants)
                if variant_total is not None:
                    stock_val = variant_total
                alerts = apply_price_change(conn, product_id, product, current_price_val, db_original_price, stock_val)
                conn.commit()
            save_product_photos(product_id)
            if status == ACTIVE:      # no "back in stock" or price-drop emails for hidden products
                send_wishlist_alerts(product_id, alerts)
            flash('Product updated successfully!', 'success')
            if variant_total == 0 and status == ACTIVE:
                flash('Every size/colour has 0 in stock, so customers can\'t buy this product. '
                      'Enter how many you have of each under Sizes & colours.', 'warning')
            log_activity("Admin edited product", user_id=current_user.id, details=f"Product ID: {product_id}")
            return redirect(back)
        except ValueError:
            current_app.logger.exception("Bad product data")
            flash('Some of the product details are not in the right format. Please check them and try again.', 'danger')
        except Exception as e:
            current_app.logger.exception(f"Error updating product {product_id}: {e}")
            flash('Could not update product. Please try again; the details are in the server log.', 'danger')
            log_activity("Admin edit product failed", user_id=current_user.id, details=f"Product ID: {product_id}, Error: {str(e)}")
    
    elif request.method == 'GET': # Populate form for GET request
        form.name.data = product['name']
        form.price.data = product['price']
        form.original_price.data = product['original_price']
        form.description.data = product['description']
        form.category.data = product['category']
        form.stock.data = product['stock']
        form.status.data = product.get('status') or ACTIVE
        # form.image.data is not set for FileField on GET

    with get_db_connection() as conn:
        photos = product_photos(conn, product_id, product.get('image'))
        if variant_rows is None:   # opening the form (a failed save shows what was typed instead)
            variant_rows = [dict(v, stock_was=v['stock']) for v in load_variants(conn, product_id)]
    from shop.pricing import VERIFY_DAYS, check_was_price, honest_discount
    discount_status = None
    if product.get('original_price') and product['original_price'] > product['price']:
        with get_db_connection() as conn:
            _, days = check_was_price(conn, product_id, product['original_price'])
        discount_status = {'shown': bool(honest_discount(product)), 'verified': bool(product.get('was_price_verified')),
                           'days': round(days, 1), 'need': VERIFY_DAYS}
    # the stock the form was opened with (kept from the first opening when a save is shown again)
    stock_was = request.form.get('stock_was') if request.method == 'POST' else product.get('stock')
    return render_template('admin/add_edit_product.html', form=form, title='Edit Product', product=product, action='Edit', back=back,
                           stock_was=stock_was,
                           discount_status=discount_status, variant_rows=variant_rows, removed_variants=removed_variants,
                           photos=photos, max_photos=MAX_PRODUCT_PHOTOS, max_upload_mb=max_upload_mb())


@bp.route('/products/delete/<int:product_id>', methods=['POST'])
@login_required
@admin_required
def admin_delete_product(product_id):
    # Ensure CSRF token is validated (Flask-WTF handles this if the form is submitted via a POST request)
    # This route is called from a form with a CSRF token in the template.
    try:
        with get_db_connection() as conn:
            # Past orders reference this product, so it can't be removed (check before touching the image file)
            in_orders = conn.execute("SELECT 1 FROM order_items WHERE product_id = ? LIMIT 1", (product_id,)).fetchone()
            if in_orders:
                # Past orders need it, so it's archived instead: gone from the shop, history kept
                conn.execute("UPDATE products SET status = 'archived' WHERE id = ?", (product_id,))
                flash('This product is in past orders, so it was archived instead of deleted: customers no longer see it, '
                      'and you can restore it from the Archived list.', 'info')
                log_activity("Admin archived product", user_id=current_user.id, details=f"Product ID: {product_id}")
                return redirect(url_for('admin.admin_products'))
            product_data = conn.execute("SELECT image FROM products WHERE id = ?", (product_id,)).fetchone()
            for extra in conn.execute('SELECT path FROM product_images WHERE product_id = ?', (product_id,)).fetchall():
                _delete_upload(extra['path'])
            if product_data:
                # Delete associated image file if not default
                if product_data['image'] and product_data['image'] != 'uploads/default.jpg':
                    image_filename = product_data['image'].split('/')[-1] # Get filename part
                    image_file_path = os.path.join(current_app.config['UPLOAD_FOLDER'], image_filename)
                    if os.path.exists(image_file_path):
                        try:
                            os.remove(image_file_path)
                        except OSError as e:
                            current_app.logger.exception(f"Error deleting image file {image_file_path}: {e}")
                            flash('Could not delete image file. Please try again; the details are in the server log.', 'warning')
            
            # The 'ON DELETE CASCADE' or 'ON DELETE SET NULL' in your DB schema 
            # should handle carts, reviews, wishlists. Order_items might be set to SET NULL.
            conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
            conn.commit()
        flash('Product deleted successfully.', 'success')
        log_activity("Admin deleted product", user_id=current_user.id, details=f"Product ID: {product_id}")
    except IntegrityError as e: 
        current_app.logger.exception(f"Integrity error deleting product {product_id}: {e}")
        flash('Could not delete product. It might be referenced in existing orders that prevent deletion. Please try again; the details are in the server log.', 'danger')
    except Exception as e:
        current_app.logger.exception(f"Error deleting product {product_id}: {e}")
        flash('Could not delete product. Please try again; the details are in the server log.', 'danger')
        log_activity("Admin delete product failed", user_id=current_user.id, details=f"Product ID: {product_id}, Error: {str(e)}")
    return redirect(url_for('admin.admin_products'))


@bp.route('/products/<int:product_id>/status', methods=['POST'])
@login_required
@admin_required
def admin_product_status(product_id):
    """Quick buttons on the product list: archive (stop selling), restore, or put a draft on sale."""
    status = request.form.get('status')
    if status not in PRODUCT_STATUSES:
        flash('Choose a status.', 'warning')
        return redirect(url_for('admin.admin_products'))
    with get_db_connection() as conn:
        row = conn.execute('SELECT name, status FROM products WHERE id = ?', (product_id,)).fetchone()
        if not row:
            flash('Product not found.', 'danger')
            return redirect(url_for('admin.admin_products'))
        conn.execute('UPDATE products SET status = ? WHERE id = ?', (status, product_id))
    log_activity('Admin changed product status', user_id=current_user.id,
                 details=f'Product ID: {product_id}, {row["status"]} -> {status}')
    flash(f'"{row["name"]}" is now {PRODUCT_STATUS_LABELS[status].lower()}.', 'success')
    return redirect(request.form.get('back') if (request.form.get('back') or '').startswith('/admin/')
                    else url_for('admin.admin_products'))


def banner_state(promo):
    """(label, badge) of a home page banner: switched on is not enough, it can have ended or not started yet."""
    now = datetime.now(SHOP_TZ)
    starts, ends = to_local(promo['starts_at']), to_local(promo['ends_at'])
    if not promo['is_active']:
        return 'Hidden', 'is-none'
    if ends and ends <= now:
        return f'Ended {ends:%d %b}', 'is-none'
    if starts and starts > now:
        return f'Starts {starts:%d %b, %H:%M}', 'is-wait'
    return 'On home page', 'is-done'


@bp.route('/promotions')
@login_required
@admin_required
def admin_promotions():
    with get_db_connection() as conn:
        promotions_data = conn.execute('SELECT * FROM promotions ORDER BY display_order ASC, created_at DESC').fetchall()
    
    promotions_list = []
    for row in promotions_data:
        promo_dict = dict(row)
        if promo_dict.get('created_at') and isinstance(promo_dict['created_at'], str):
            try:
                promo_dict['created_at'] = datetime.strptime(promo_dict['created_at'], '%Y-%m-%d %H:%M:%S')
            except ValueError:
                current_app.logger.warning(f"Could not parse created_at for promotion ID: {promo_dict['id']}")
        promo_dict['shown'], promo_dict['shown_css'] = banner_state(promo_dict)
        promotions_list.append(promo_dict)

    return render_template('admin/promotions_list.html', promotions=promotions_list, title="Manage Promotions")



def promotion_link_choices():
    """What a home-page banner can link to, for the picker on the promotion form:
    [(group label, [(url, label), ...]), ...]. The link box below it stays for anything else."""
    from shop.deals import open_deals
    from shop.helpers import money_filter
    with get_db_connection() as conn:
        products = conn.execute("SELECT id, name, price, stock FROM products WHERE status = 'active' "
                                'ORDER BY lower(name)').fetchall()
        categories = shop_categories.menu(conn, limit=1000)
        open_now = [dict(d) for d in open_deals(conn)]
    groups = [('Pages', [(url_for('store.index'), 'Home page: all products'), (url_for('deals.deal_list'), 'All Pamoja deals')])]
    if categories:
        groups.append(('Categories', [(url_for('store.index', category=c), c) for c in categories]))
    deals = [(url_for('deals.deal_page', deal_id=d['id']), d['title'] or d['product_name']) for d in open_now]
    if deals:
        groups.append(('Pamoja deals (open now)', deals))
    if products:
        groups.append(('Products', [(url_for('store.product_details', product_id=p['id']),
                                     f"{p['name']} · {money_filter(p['price'])}" + ('' if (p['stock'] or 0) > 0 else ' · sold out'))
                                    for p in products]))
    return groups

@bp.route('/promotions/add', methods=['GET', 'POST'])
@login_required
@admin_required # Assuming you have this decorator
def admin_add_promotion():
    form = PromotionForm()

    ready = form.validate_on_submit() and _dates_ok(form, new=True)
    if ready and form.image.data and form.image.data.filename and not valid_photo_upload(form.image.data):
        # don't put an empty banner on the home page because the file wasn't really a photo
        form.image.errors = [*form.image.errors, 'That file is not a PNG, JPG, GIF or WebP photo. Choose another one.']
        ready = False
    if ready:
        image_filename_for_db = None
        if form.image.data and form.image.data.filename:
            image_file = form.image.data
            if valid_photo_upload(image_file): # Make sure allowed_file is defined
                filename = f"{uuid.uuid4().hex[:8]}_{secure_filename(image_file.filename)}"
                # Ensure PROMOTIONS_UPLOAD_FOLDER is defined in current_app.config
                promotions_folder = current_app.config.get('PROMOTIONS_UPLOAD_FOLDER', os.path.join(current_app.static_folder, 'uploads', 'promotions'))
                os.makedirs(promotions_folder, exist_ok=True) # Ensure folder exists
                save_path = os.path.join(promotions_folder, filename)
                try:
                    save_clean_image(image_file, save_path)
                    image_filename_for_db = f"uploads/promotions/{filename}" # Path relative to static/
                except Exception as e_save:
                    flash('Could not save promotion image. Please try again; the details are in the server log.', 'danger')
                    current_app.logger.exception(f"Error saving promotion image: {e_save}")
            else:
                flash('Invalid image file type for promotion. Image not saved.', 'warning')
        
        # Prepare data for database
        promo_data_to_save = {
            "title": form.title.data, "image_path": image_filename_for_db, 
            "target_url": form.target_url.data, "alt_text": form.alt_text.data,
            "original_price": form.original_price.data, "promo_price": form.promo_price.data,
            "discount_text": form.discount_text.data,
            "is_active": 1 if form.is_active.data else 0,
            "display_order": form.display_order.data if form.display_order.data is not None else 0
        }

        try:
            with get_db_connection() as conn:
                conn.execute('''
                    INSERT INTO promotions (title, image_path, target_url, alt_text, 
                                            original_price, promo_price, discount_text, 
                                            is_active, display_order, starts_at, ends_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ''', tuple(promo_data_to_save[k] for k in ('title', 'image_path', 'target_url', 'alt_text', 'original_price',
                                                          'promo_price', 'discount_text', 'is_active', 'display_order'))
                     + (_local_to_utc(form.starts_at.data), _local_to_utc(form.ends_at.data)))
                conn.commit()
            flash('Promotion added successfully!', 'success')
            # log_activity("Admin added promotion", user_id=current_user.id, details=f"Title: {form.title.data}")
            return redirect(url_for('admin.admin_promotions'))
        except DatabaseError as e_sql:
            current_app.logger.exception(f"Database error adding promotion: {e_sql}")
            flash('Could not save to the database. Please try again; the details are in the server log.', 'danger')
        except Exception as e_generic:
            current_app.logger.exception(f"Unexpected error adding promotion: {e_generic}")
            flash('Something went wrong. Please try again; the details are in the server log.', 'danger')

    return render_template('admin/add_edit_promotion.html', link_choices=promotion_link_choices(), form=form, title='Add Promotion', action='Add', promotion=None,
                           max_upload_mb=max_upload_mb())


@bp.route('/promotions/edit/<int:promo_id>', methods=['GET', 'POST'])
@login_required
@admin_required # Assuming you have this decorator
def admin_edit_promotion(promo_id):
    promotion_data_dict = None
    with get_db_connection() as conn:
        promotion_data_raw = conn.execute('SELECT * FROM promotions WHERE id = ?', (promo_id,)).fetchone()
        if promotion_data_raw:
            promotion_data_dict = dict(promotion_data_raw)

    if not promotion_data_dict:
        flash('Promotion not found.', 'danger')
        return redirect(url_for('admin.admin_promotions'))

    form = PromotionForm() # Create empty form first


    if form.validate_on_submit() and _dates_ok(form): # POST request
        new_image_filename_for_db = promotion_data_dict['image_path'] # Keep old image by default

        if form.image.data and form.image.data.filename: 
            image_file = form.image.data
            if valid_photo_upload(image_file):
                if promotion_data_dict['image_path']: # If there was an old image
                    # Define BASE_DIR or get from current_app.config
                    base_dir = os.path.dirname(current_app.static_folder) 
                    old_image_full_path = os.path.join(base_dir, 'static', promotion_data_dict['image_path'])
                    if os.path.exists(old_image_full_path) and "default" not in promotion_data_dict['image_path'].lower() : # Don't delete default
                        try:
                            os.remove(old_image_full_path)
                        except OSError as e_remove:
                            current_app.logger.exception(f"Error deleting old promotion image {old_image_full_path}: {e_remove}")
                
                filename = f"{uuid.uuid4().hex[:8]}_{secure_filename(image_file.filename)}"
                promotions_folder = current_app.config.get('PROMOTIONS_UPLOAD_FOLDER', os.path.join(current_app.static_folder, 'uploads', 'promotions'))
                os.makedirs(promotions_folder, exist_ok=True)
                save_path = os.path.join(promotions_folder, filename)
                try:
                    save_clean_image(image_file, save_path)
                    new_image_filename_for_db = f"uploads/promotions/{filename}"
                except Exception as e_save:
                    flash('Could not save new promotion image. Please try again; the details are in the server log.', 'danger')
                    current_app.logger.exception(f"Error saving new promotion image: {e_save}")
            else:
                flash('Invalid new image file type. Current image retained.', 'warning')
        
        # Prepare data for database update
        promo_data_to_update = {
            "title": form.title.data, "image_path": new_image_filename_for_db,
            "target_url": form.target_url.data, "alt_text": form.alt_text.data,
            "original_price": form.original_price.data, "promo_price": form.promo_price.data,
            "discount_text": form.discount_text.data,
            "is_active": 1 if form.is_active.data else 0,
            "display_order": form.display_order.data if form.display_order.data is not None else 0,
            "promo_id": promo_id
        }

        try:
            with get_db_connection() as conn:
                conn.execute('''
                    UPDATE promotions SET title=?, image_path=?, target_url=?, alt_text=?, original_price=?,
                                          promo_price=?, discount_text=?, is_active=?, display_order=?,
                                          starts_at=?, ends_at=?
                    WHERE id=?
                ''', tuple(promo_data_to_update[k] for k in ('title', 'image_path', 'target_url', 'alt_text', 'original_price',
                                                            'promo_price', 'discount_text', 'is_active', 'display_order'))
                     + (_local_to_utc(form.starts_at.data), _local_to_utc(form.ends_at.data), promo_id))
                conn.commit()
            flash('Promotion updated successfully!', 'success')
            # log_activity("Admin edited promotion", user_id=current_user.id, details=f"Promotion ID: {promo_id}")
            return redirect(url_for('admin.admin_promotions'))
        except DatabaseError as e_sql:
            current_app.logger.exception(f"Database error updating promotion {promo_id}: {e_sql}")
            flash('Could not save to the database. Please try again; the details are in the server log.', 'danger')
        except Exception as e_generic:
            current_app.logger.exception(f"Unexpected error updating promotion {promo_id}: {e_generic}")
            flash('Something went wrong. Please try again; the details are in the server log.', 'danger')
            
    elif request.method == 'GET': # Populate form for GET request
        form.title.data = promotion_data_dict['title']
        form.target_url.data = promotion_data_dict['target_url']
        form.alt_text.data = promotion_data_dict['alt_text']
        form.original_price.data = promotion_data_dict.get('original_price') # Use .get() for safety
        form.promo_price.data = promotion_data_dict.get('promo_price')
        form.discount_text.data = promotion_data_dict.get('discount_text')
        form.is_active.data = bool(promotion_data_dict['is_active'])
        form.display_order.data = promotion_data_dict['display_order']
        form.starts_at.data = _utc_to_input(promotion_data_dict.get('starts_at'))
        form.ends_at.data = _utc_to_input(promotion_data_dict.get('ends_at'))
        return render_template(
            'admin/add_edit_promotion.html', link_choices=promotion_link_choices(),
            form=form,
            title='Edit Promotion',
            action='Edit',
            promotion=promotion_data_dict,  # Pass promotion_data_dict for displaying current image
            max_upload_mb=max_upload_mb()
        )

    # POST that failed validation (or failed to save): show the form again with its errors
    return render_template(
        'admin/add_edit_promotion.html', link_choices=promotion_link_choices(),
        form=form,
        title='Edit Promotion',
        action='Edit',
        promotion=promotion_data_dict,
        max_upload_mb=max_upload_mb()
    )


@bp.route('/promotions/delete/<int:promo_id>', methods=['POST'])
@login_required
@admin_required
def admin_delete_promotion(promo_id):
    try:
        with get_db_connection() as conn:
            promotion_data = conn.execute("SELECT image_path FROM promotions WHERE id = ?", (promo_id,)).fetchone()
            if promotion_data and promotion_data['image_path']:
                image_file_path = os.path.join(current_app.static_folder, promotion_data['image_path'])
                if os.path.exists(image_file_path):
                    try:
                        os.remove(image_file_path)
                    except OSError as e:
                        current_app.logger.exception(f"Error deleting promotion image file {image_file_path}: {e}")
                        flash('Could not delete image file. Please try again; the details are in the server log.', 'warning')
            
            conn.execute("DELETE FROM promotions WHERE id = ?", (promo_id,))
            conn.commit()
        flash('Promotion deleted successfully.', 'success')
        log_activity("Admin deleted promotion", user_id=current_user.id, details=f"Promotion ID: {promo_id}")
    except Exception as e:
        current_app.logger.exception(f"Error deleting promotion {promo_id}: {e}")
        flash('Could not delete promotion. Please try again; the details are in the server log.', 'danger')
    return redirect(url_for('admin.admin_promotions'))
