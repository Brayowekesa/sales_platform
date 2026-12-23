"""Cart and wishlist."""
from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from shop import addresses, guest_cart, guest_orders, order_services
from shop.db import IntegrityError, get_db_connection
from shop.deals import apply_deal_prices
from shop.forms import UpdateCartForm
from shop.recommend import also_like, recently_viewed
from shop.security import log_activity, same_site_referrer
from shop.variants import resolve_choice, variant_label
from shop.helpers import active_delivery_zones, delivery_fee_line, free_delivery_hint


bp = Blueprint('cart', __name__)
UNDO_KEY = 'cart_undo'          # the item just removed, shown once with an Undo button


LINE_SQL = '''p.id, p.id AS product_id, p.name, p.price, p.image, p.stock AS product_stock,
               COALESCE(p.has_variants, 0) AS has_variants,
               p.original_price, p.was_price_verified, p.discount_started_at,
               v.size, v.colour, v.stock AS variant_stock, v.is_active AS variant_active, p.status AS product_status'''


def _guest_rows(conn):
    """The visitor's session cart as rows shaped like the account cart's (line ids: guest_cart.line_id)."""
    rows = []
    for it in guest_cart.items():
        row = conn.execute(f'''SELECT {LINE_SQL} FROM products p
                                LEFT JOIN product_variants v ON v.id = ? AND v.product_id = p.id
                                WHERE p.id = ?''', (it['v'], it['p'])).fetchone()
        if row:
            rows.append(dict(row, line_id=guest_cart.line_id(it['p'], it['v']), quantity=it['q'], deal_id=None, variant_id=it['v']))
    return rows


def current_user_id():
    """The logged-in customer's id, or None for a visitor (whose cart is in the session)."""
    return current_user.id if current_user.is_authenticated else None


def cart_lines(conn, user_id):
    """The customer's cart: one line per product and size/colour, with deal prices applied.
    user_id None: the visitor's guest cart (shop/guest_cart.py).

    Each line has 'stock' (of that size/colour if it has one) and 'problem':
    None, 'choose' (the product now comes in sizes/colours - pick one), 'gone' (that size/colour was removed)
    or 'unavailable' (the product itself is no longer sold).
    'limit' is the most this customer can have of it (stock, and the per-person limit of a Pamoja deal).
    """
    if user_id is None:
        rows = _guest_rows(conn)
    else:
        rows = conn.execute(f'''
        SELECT c.id AS line_id, c.quantity, c.deal_id, c.variant_id, {LINE_SQL}
        FROM carts c
        JOIN products p ON c.product_id = p.id
        LEFT JOIN product_variants v ON v.id = c.variant_id AND v.product_id = c.product_id
        WHERE c.user_id = ?
        ORDER BY c.id
    ''', (user_id,)).fetchall()
    items = apply_deal_prices(conn, rows, user_id)
    for item in items:
        item['variant_label'] = variant_label(item['size'], item['colour']) or None
        item['problem'] = None
        if item['product_status'] != 'active':
            item['problem'], item['stock'] = 'unavailable', 0
        elif item['variant_id']:
            if not item['variant_active'] or item['variant_stock'] is None:
                item['problem'], item['stock'] = 'gone', 0
            else:
                item['stock'] = item['variant_stock']
        elif item['has_variants']:
            item['problem'], item['stock'] = 'choose', 0
        else:
            item['stock'] = item['product_stock']
        item['limit'] = min(item['stock'], item['deal']['max_per_buyer']) if item['deal'] else item['stock']
        if user_id is None:
            item['limit'] = min(item['limit'], guest_cart.MAX_QTY)
    return items


def _name(item):
    return f"{item['name']} ({item['variant_label']})" if item['variant_label'] else item['name']


def _refuse(message, status=400, product_id=None):
    """An add-to-cart problem: JSON for the page's script, a message and the product page without it."""
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': False, 'message': message}), status
    flash(message, 'warning')
    return redirect(url_for('store.product_details', product_id=product_id) if product_id else url_for('store.index'))


def _usual_zone(zones):
    """The area checkout will start with: the one of their default saved address, else of their last order."""
    if not current_user.is_authenticated:
        last = guest_orders.last_area(zones)
    else:
        with get_db_connection() as conn:
            row = conn.execute('SELECT delivery_zone_id FROM saved_addresses WHERE user_id = ? AND is_default = 1',
                               (current_user.id,)).fetchone()
            if row:
                return row[0] or None
            last = addresses.last_area(conn, current_user.id, zones)
    return last['id'] if last else None


@bp.route('/cart')
def view_cart():
    with get_db_connection() as conn:
        cart_items = cart_lines(conn, current_user_id())
        in_cart = {i['product_id'] for i in cart_items}
        suggestions = [p for p in also_like(conn, sorted(in_cart), limit=10) if p['id'] not in in_cart][:8] if cart_items \
            else recently_viewed(conn)
        service_offers = order_services.cart_offers(conn, cart_items)
        # Money in the account that checkout will offer: invite credit (used unless unticked) and the wallet
        wallet_balance = credit_left = 0
        if cart_items and current_user.is_authenticated:
            from shop import referrals, wallet
            wallet_balance, credit_left = wallet.balance(conn, current_user.id), referrals.balance(conn, current_user.id)

    # Sold out or no longer sold: shown in the cart, but not part of the totals
    buyable = [item for item in cart_items if item['stock'] > 0]
    total_price = sum(item['price'] * item['quantity'] for item in buyable)
    # Savings shown in the cart: only checked discounts (same honest-price rule as the product page)
    from shop.pricing import honest_discount
    savings = 0
    for item in cart_items:
        item['was_price'] = None
        if item['stock'] <= 0:
            continue
        if not item.get('deal') and honest_discount(item):
            item['was_price'] = item['original_price']
            savings += (float(item['original_price']) - float(item['price'])) * item['quantity']
        elif item.get('deal') and item.get('normal_price') and float(item['normal_price']) > float(item['price']):
            item['was_price'] = item['normal_price']
            savings += (float(item['normal_price']) - float(item['price'])) * item['quantity']
    item_count = sum(item['quantity'] for item in cart_items)
    # Only what can still be bought counts: sold-out lines get no delivery fee, credit or wallet note
    credit_off = 0
    if credit_left and buyable:
        from shop.referrals import credit_for_checkout
        credit_off = credit_for_checkout(credit_left, total_price, total_price)[0]
    zones = active_delivery_zones() if buyable else []
    usual = _usual_zone(zones) if zones else None
    delivery_hint = free_delivery_hint(zones, total_price, usual) if buyable else None
    delivery_line = delivery_fee_line(zones, total_price, usual) if buyable else None
    delivery_free = delivery_line and not delivery_line['fee'] and (delivery_line['exact'] or delivery_line.get('pickup_only'))
    can_buy = {item['product_id'] for item in buyable}
    service_offers = {pid: offer for pid, offer in service_offers.items() if pid in can_buy}
    return render_template('cart.html', cart_items=cart_items, total_price=total_price, savings=savings, item_count=item_count,
                           delivery_hint=delivery_hint, delivery_line=delivery_line, total_label='Total' if delivery_free or not buyable else 'Total before delivery',
                           credit_off=credit_off,
                           wallet_balance=wallet_balance if buyable else 0,
                           buy_count=sum(item['quantity'] for item in buyable), undo=session.pop(UNDO_KEY, None),
                           has_problem=any(i['quantity'] > i['limit'] for i in cart_items), title='Your Cart',
                           suggestions=suggestions, guest=not current_user.is_authenticated,
                           service_offers=service_offers, services_total=sum(o['price'] for o in service_offers.values() if o['chosen']))


def _remember_service(conn, product_id, product_name):
    """"Mount it for me" ticked (or unticked) under Add to cart."""
    if not request.form.get('service_offered'):
        return
    offer = order_services.offer_for(conn, product_name)
    wanted = request.form.get('add_service')
    order_services.set_choice(product_id, offer['service']['id'] if offer and wanted == str(offer['service']['id']) else None)


@bp.route('/cart/service/<int:product_id>', methods=['POST'])
def toggle_service(product_id):
    """The cart's "Mount it for me" tick box."""
    with get_db_connection() as conn:
        product = conn.execute('SELECT name FROM products WHERE id = ?', (product_id,)).fetchone()
        offer = order_services.offer_for(conn, product['name']) if product else None
    if not offer:
        abort(404)
    order_services.set_choice(product_id, offer['service']['id'] if request.form.get('add') == '1' else None)
    return redirect(url_for('orders.checkout') if request.args.get('back') == 'checkout' else url_for('cart.view_cart'))


@bp.route('/cart/add/<int:product_id>', methods=['POST'])
def add_to_cart(product_id):
    try:
        quantity = int(request.form.get('quantity', 1))
    except (TypeError, ValueError):
        return _refuse('Quantity must be a valid number.', product_id=product_id)

    if quantity <= 0:
        return _refuse('Quantity must be positive.', product_id=product_id)

    try:
        with get_db_connection() as conn:
            product = conn.execute("SELECT id, name, stock, status FROM products WHERE id = ?", (product_id,)).fetchone()
            if not product:
                return _refuse('Product not found.', 404)
            if product['status'] != 'active':
                return _refuse('Sorry, this product is no longer sold.', product_id=product_id)

            # Sizes/colours: the customer must pick one, and it must be this product's, on sale and in stock
            variant, problem = resolve_choice(conn, product_id, request.form)
            if problem:
                return _refuse(problem, product_id=product_id)
            variant_id = variant['id'] if variant else None
            stock = variant['stock'] if variant else product['stock']
            name = f"{product['name']} ({variant['label']})" if variant else product['name']

            if current_user.is_authenticated:
                current_in_cart = conn.execute(
                    'SELECT quantity FROM carts WHERE user_id = ? AND product_id = ? AND COALESCE(variant_id, 0) = ?',
                    (current_user.id, product_id, variant_id or 0)
                ).fetchone()
                current_in_cart_quantity = current_in_cart['quantity'] if current_in_cart else 0
            else:
                current_in_cart_quantity = guest_cart.quantity_of(product_id, variant_id)
            remaining_stock = max(0, stock - current_in_cart_quantity)

            if stock <= 0:
                return _refuse('This product is currently out of stock.', product_id=product_id)
            if quantity > remaining_stock:
                if not current_in_cart_quantity:
                    return _refuse(f"Only {stock} left in stock for {name}.", product_id=product_id)
                if not remaining_stock:
                    return _refuse(f"The last {name if stock == 1 else f'{stock} of {name}'} {'is' if stock == 1 else 'are'} already in your cart.",
                                   product_id=product_id)
                return _refuse(f"You have {current_in_cart_quantity} of {name} in your cart, and we only have {remaining_stock} more.",
                               product_id=product_id)

            if not current_user.is_authenticated and current_in_cart_quantity + quantity > guest_cart.MAX_QTY:
                return _refuse(f'You can put at most {guest_cart.MAX_QTY} of one item in your cart. For more, please contact us.',
                               product_id=product_id)

            _remember_service(conn, product_id, product['name'])
            if not current_user.is_authenticated:
                # Visitor: the cart lives in their session until they log in or sign up
                if not guest_cart.add(product_id, variant_id, quantity, stock):
                    return _refuse(f'Your cart is full ({guest_cart.MAX_LINES} items). Check out or remove something first.',
                                   product_id=product_id)
                message = f"{variant['label']} added to cart!" if variant else 'Item added to cart!'
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return jsonify({'success': True, 'message': message, 'count': guest_cart.count()})
                flash(message, 'success')
                return redirect(same_site_referrer() or url_for('store.index'))

            # One cart line per product and size/colour (unique index on user, product, variant)
            conn.execute('''
                INSERT INTO carts (user_id, product_id, variant_id, quantity)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (user_id, product_id, COALESCE(variant_id, 0))
                DO UPDATE SET quantity = CASE
                    WHEN carts.quantity + excluded.quantity > ? THEN ?
                    ELSE carts.quantity + excluded.quantity END
            ''', (current_user.id, product_id, variant_id, quantity, stock, stock))
            conn.commit()

            new_count_result = conn.execute(
                'SELECT SUM(quantity) as total FROM carts WHERE user_id = ?', (current_user.id,)
            ).fetchone()
            new_count = new_count_result['total'] if new_count_result and new_count_result['total'] else 0

        if request.form.get('from_wishlist'):
            # "Move to cart" on the wishlist page: the item leaves the wishlist
            with get_db_connection() as conn:
                conn.execute('DELETE FROM wishlists WHERE user_id = ? AND product_id = ?', (current_user.id, product_id))
                conn.commit()
        log_activity("Added to cart", user_id=current_user.id,
                     details=f"Product ID: {product_id}, Quantity: {quantity}" + (f", Variant: {variant['label']}" if variant else ''))
        message = f"{variant['label']} added to cart!" if variant else 'Item added to cart!'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': True, 'message': message, 'count': new_count})
        flash(message, 'success')
        return redirect(same_site_referrer() or url_for('store.index'))

    except IntegrityError:
        return _refuse('Sorry, that item could not be added. Please try again.', product_id=product_id)
    except Exception as e:
        log_activity("Add to cart failed", user_id=current_user_id(), details=f"Product ID: {product_id}, Error: {str(e)}")
        current_app.logger.exception(f"Error adding to cart: {e}")
        return _refuse('Sorry, something went wrong. Please try again.', 500, product_id)


def _set_line(conn, line_id, quantity):
    """Save a cart line's quantity (0 removes it), for a customer or a visitor."""
    if not current_user.is_authenticated:
        guest_cart.set_quantity(line_id, quantity)
    elif quantity > 0:
        conn.execute('UPDATE carts SET quantity = ? WHERE id = ? AND user_id = ?', (quantity, line_id, current_user.id))
    else:
        conn.execute('DELETE FROM carts WHERE id = ? AND user_id = ?', (line_id, current_user.id))


@bp.route('/cart/fix', methods=['POST'])
def fix_cart():
    """One tap when some items sold out: take those out and lower the others to what there is."""
    removed, lowered = [], []
    with get_db_connection() as conn:
        for line in cart_lines(conn, current_user_id()):
            if line['limit'] <= 0:
                removed.append(_name(line))
                _set_line(conn, line['line_id'], 0)
            elif line['quantity'] > line['limit']:
                lowered.append(f"{_name(line)} to {line['limit']}")
                _set_line(conn, line['line_id'], line['limit'])
    if removed:
        flash('Removed: ' + ', '.join(removed) + '.', 'info')
    if lowered:
        flash('Lowered: ' + ', '.join(lowered) + '.', 'info')
    return redirect(url_for('cart.view_cart'))


@bp.route('/cart/line/<int:line_id>/remove', methods=['POST'])
def remove_from_cart(line_id):
    try:
        with get_db_connection() as conn:
            line = next((i for i in cart_lines(conn, current_user_id()) if i['line_id'] == line_id), None)
            _set_line(conn, line_id, 0)
        if line and line['stock'] > 0 and not line['deal']:
            session[UNDO_KEY] = {'name': _name(line), 'product_id': line['product_id'], 'variant_id': line['variant_id'],
                                 'quantity': min(line['quantity'], line['limit'])}
        elif line:
            flash(f'{_name(line)} removed from your cart.', 'success')
        if not current_user.is_authenticated:
            return redirect(url_for('cart.view_cart'))
        log_activity("Removed from cart", user_id=current_user.id, details=f"Cart line: {line_id}")
    except Exception as e:
        current_app.logger.exception('Request failed')
        flash('Sorry, that item could not be removed. Please try again.', 'danger')
        log_activity("Remove from cart failed", user_id=current_user_id(), details=f"Cart line: {line_id}, Error: {str(e)}")
    return redirect(url_for('cart.view_cart'))


@bp.route('/cart/line/<int:line_id>/update', methods=['POST'])
def update_cart_item(line_id):
    form = UpdateCartForm() # Use this for CSRF protection if nothing else
    if form.validate_on_submit(): # Basic validation, or just check CSRF if only CSRF is needed
        try:
            new_quantity = int(request.form.get('quantity')) # Get quantity from the specific form for this item
            if new_quantity <= 0:
                # If quantity is 0 or less, remove the item
                return remove_from_cart(line_id)

            with get_db_connection() as conn:
                line = next((i for i in cart_lines(conn, current_user_id()) if i['line_id'] == line_id), None)
                if not line:
                    flash('That item is no longer in your cart.', 'info')
                    return redirect(url_for('cart.view_cart'))
                if line['problem'] == 'unavailable':
                    flash(f"{line['name']} is no longer sold. Please remove it.", 'warning')
                    return redirect(url_for('cart.view_cart'))
                if line['problem']:
                    flash(f"{line['name']}: please choose a size/colour that is on sale. Cart not updated.", 'warning')
                    return redirect(url_for('cart.view_cart'))
                if line['stock'] <= 0:
                    flash(f"{_name(line)} is sold out right now. Please remove it.", 'warning')
                    return redirect(url_for('cart.view_cart'))
                _set_line(conn, line_id, min(new_quantity, line['limit']))
            if new_quantity <= line['limit']:
                flash('Cart updated.', 'success')
            elif line['limit'] == line['stock']:
                flash(f"We only have {line['stock']} of {_name(line)}, so your cart has {line['stock']}.", 'warning')
            else:
                flash(f"You can have at most {line['limit']} of {_name(line)}, so your cart has {line['limit']}.", 'warning')
        except ValueError:
            flash('Invalid quantity.', 'danger')
        except Exception as e:
            current_app.logger.exception('Request failed')
            flash('Sorry, your cart could not be updated. Please try again.', 'danger')
            log_activity("Cart update failed", user_id=current_user_id(), details=f"Cart line: {line_id}, Error: {str(e)}")
    else:
        flash('Invalid form submission for cart update.', 'danger')
    return redirect(url_for('cart.view_cart'))


@bp.route('/cart/empty', methods=['POST'])
def empty_cart():
    if not current_user.is_authenticated:
        guest_cart.clear()
        flash('Cart emptied successfully.', 'success')
        return redirect(url_for('cart.view_cart'))
    try:
        with get_db_connection() as conn:
            conn.execute('DELETE FROM carts WHERE user_id = ?', (current_user.id,))
            conn.commit()
        flash('Cart emptied successfully.', 'success')
        log_activity("Cart emptied", user_id=current_user.id)
    except Exception as e:
        current_app.logger.exception('Request failed')
        flash('Sorry, your cart could not be emptied. Please try again.', 'danger')
        log_activity("Cart empty failed", user_id=current_user.id, details=str(e))
    return redirect(url_for('cart.view_cart'))


@bp.route('/cart/count', methods=['GET']) # Primarily for AJAX
def cart_count_api():
    if not current_user.is_authenticated:
        return jsonify({'count': guest_cart.count()})
    with get_db_connection() as conn:
        result = conn.execute('SELECT SUM(quantity) as total FROM carts WHERE user_id = ?', (current_user.id,)).fetchone()
    count = result['total'] if result and result['total'] else 0
    return jsonify({'count': count})


@bp.route('/cart/reminders/off/<token>', methods=['GET', 'POST'])
def reminders_off(token):
    """'Stop cart reminders' link from the email/SMS. Works without logging in (the link is signed).
    GET only shows the button, so email link scanners can't switch reminders off by themselves."""
    from shop.reminders import user_from_stop_token
    user_id = user_from_stop_token(token)
    if not user_id:
        abort(404)
    turn_on = bool(request.form.get('on'))
    with get_db_connection() as conn:
        if request.method == 'POST':
            conn.execute('UPDATE users SET reminders_off = ? WHERE id = ?', (0 if turn_on else 1, user_id))
        row = conn.execute('SELECT reminders_off FROM users WHERE id = ?', (user_id,)).fetchone()
    if not row:
        abort(404)
    if request.method == 'POST':
        log_activity('Cart reminders ' + ('on' if turn_on else 'off'), user_id=user_id)
        flash('Cart reminders are back on.' if not row['reminders_off'] else "Done - we won't send cart reminders any more.", 'success')
    return render_template('reminders_off.html', off=bool(row['reminders_off']), title='Cart reminders')


@bp.route('/wishlist')
@login_required
def view_wishlist():
    with get_db_connection() as conn:
        wishlist_items = conn.execute('''
            SELECT p.id, p.name, p.price, p.original_price, p.category, p.image, p.stock, p.has_variants, p.status
            FROM wishlists w
            JOIN products p ON w.product_id = p.id
            WHERE w.user_id = ?
        ''', (current_user.id,)).fetchall()
    return render_template('wishlist.html', wishlist_items=wishlist_items, title='Your Wishlist')


@bp.route('/wishlist/add/<int:product_id>', methods=['POST'])
@login_required
def add_to_wishlist(product_id):
    try:
        with get_db_connection() as conn:
            # Check if product exists
            product = conn.execute("SELECT id FROM products WHERE id = ? AND status = 'active'", (product_id,)).fetchone()
            if not product:
                flash('Product not found.', 'danger')
                return redirect(same_site_referrer() or url_for('store.index'))

            conn.execute('INSERT INTO wishlists (user_id, product_id) VALUES (?, ?)', (current_user.id, product_id))
            conn.commit()
        flash('Item added to wishlist!', 'success')
        log_activity("Added to wishlist", user_id=current_user.id, details=f"Product ID: {product_id}")
    except IntegrityError:
        flash('Item is already in your wishlist.', 'info')
    except Exception as e:
        current_app.logger.exception('Request failed')
        flash('Sorry, that item could not be added to your wishlist.', 'danger')
        log_activity("Add to wishlist failed", user_id=current_user.id, details=f"Product ID: {product_id}, Error: {str(e)}")
    return redirect(same_site_referrer() or url_for('cart.view_wishlist'))


@bp.route('/wishlist/remove/<int:product_id>', methods=['POST'])
@login_required
def remove_from_wishlist(product_id):
    try:
        with get_db_connection() as conn:
            conn.execute('DELETE FROM wishlists WHERE user_id = ? AND product_id = ?', (current_user.id, product_id))
            conn.commit()
        flash('Item removed from wishlist.', 'success')
        log_activity("Removed from wishlist", user_id=current_user.id, details=f"Product ID: {product_id}")
    except Exception as e:
        current_app.logger.exception('Request failed')
        flash('Sorry, that item could not be removed from your wishlist.', 'danger')
        log_activity("Remove from wishlist failed", user_id=current_user.id, details=f"Product ID: {product_id}, Error: {str(e)}")
    return redirect(same_site_referrer() or url_for('cart.view_wishlist'))
