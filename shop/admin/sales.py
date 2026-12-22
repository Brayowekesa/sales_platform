"""Admin: orders."""
from shop.delivery import rider_token, MAX_PROOF_FILES, MAX_VIDEO_MB, classify_proof_upload, delete_proof_file, new_delivery_pin, save_proof_file
from shop.payments import confirm_delivery_with_pin
from datetime import datetime
from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from shop.deals import open_deal_ids_for_order
from shop.helpers import public_url
from shop.jobs import close_deals_from_web
from shop.db import DatabaseError, get_db_connection
from shop.notifications import notify_order_event, sms_enabled
from shop.payments import CheckoutError, STOCK_RELEASED_STATUSES, record_order_status, release_order_stock, reserve_order_stock
from shop.security import admin_required, log_activity
from shop.services import whatsapp_number
from shop import order_money, payment_records, roles, statuses as S, team

from shop.admin import bp


def order_list_filters(args):
    """The orders list's filters (status tab and search box) as SQL, shared with the Excel/CSV download.

    Returns (where_sql, params, query_params, search) for a query on `orders o JOIN users u`.
    """
    conditions, params, query_params = [], [], {}
    status_filter = args.get('status')
    if status_filter == 'Refund due':       # money to send back (cancelled or refunded after payment)
        conditions.append("o.payment_status IN ('refund_due', 'partly_refunded') AND o.refund_due > 0")
        query_params['status'] = status_filter
    elif status_filter and status_filter != 'All':
        conditions.append('o.status = ?')
        params.append(status_filter)
        query_params['status'] = status_filter   # for pagination and download links
    # Search by order number, customer, receiver name or phone
    search = (args.get('q') or '').strip()[:60]
    if search:
        like = f'%{search.lstrip("#")}%'
        cond = '(lower(u.username) LIKE lower(?) OR lower(o.contact_name) LIKE lower(?) OR o.contact_phone LIKE ?'
        params.extend([like, like, like])
        if search.lstrip('#').isdigit():
            cond += ' OR o.id = ?'
            params.append(int(search.lstrip('#')))
        conditions.append(cond + ')')
        query_params['q'] = search
    return (' WHERE ' + ' AND '.join(conditions)) if conditions else '', params, query_params, search


def items_summary(rows, show=2):
    """"2 x Kettle, T-shirt (M) +1 more" for the orders list; '' for an order with no items."""
    parts = [(f"{r['quantity']} x " if r['quantity'] > 1 else '') + r['name'] + (f" ({r['variant_label']})" if r['variant_label'] else '')
             for r in rows[:show]]
    more = len(rows) - show
    return ', '.join(parts) + (f' +{more} more' if more > 0 else '')


@bp.route('/orders')
@login_required
@admin_required
def admin_orders():
    close_deals_from_web()
    page = max(1, min(request.args.get('page', 1, type=int), 10000))   # a huge or negative page can't break the query
    per_page = 15 # Number of orders per page
    status_filter = request.args.get('status', None)


    # Initialize lists and counts
    status_counts = {}
    search = ''
    orders = []
    total_orders_count = 0
    all_count = 0
    total_pages = 0
    distinct_statuses = ['All'] # Default with 'All'
    pagination_query_params = {}

    try:
        with get_db_connection() as conn:
            # Base SQL queries
            base_count_sql = 'SELECT COUNT(o.id) FROM orders o JOIN users u ON o.user_id = u.id'
            base_select_sql = '''SELECT o.id, u.username, o.order_date, o.total_amount, COALESCE(o.wallet_used, 0) AS wallet_used,
                                        o.status, o.payment_method,
                                        o.contact_name, o.contact_phone, o.delivery_method, o.delivery_zone, o.is_gift
                                 FROM orders o JOIN users u ON o.user_id = u.id'''

            where_clause_str, sql_filter_params, pagination_query_params, search = order_list_filters(request.args)

            # Construct final SQL queries
            final_count_sql = base_count_sql + where_clause_str
            final_select_sql = base_select_sql + where_clause_str + ' ORDER BY o.order_date DESC LIMIT ? OFFSET ?'


            # Execute count query
            total_orders_data = conn.execute(final_count_sql, tuple(sql_filter_params)).fetchone()
            total_orders_count = total_orders_data[0] if total_orders_data and total_orders_data[0] is not None else 0
            

            # Calculate offset for pagination
            offset = (page - 1) * per_page
            
            # Parameters for the main select query (filter params + pagination params)
            select_query_full_params = tuple(sql_filter_params + [per_page, offset])

            # Execute select query for orders
            raw_orders = conn.execute(final_select_sql, select_query_full_params).fetchall()

            for row in raw_orders:
                order_dict = dict(row)
                if order_dict.get('order_date') and isinstance(order_dict['order_date'], str):
                    try:
                        order_dict['order_date'] = datetime.strptime(order_dict['order_date'], '%Y-%m-%d %H:%M:%S')
                    except ValueError:
                        current_app.logger.warning(f"Could not read order_date {order_dict['order_date']!r} of order {order_dict['id']}")
                orders.append(order_dict)
            # What was bought, so staff can pack from the list ("2 x Kettle, T-shirt (M) +1 more")
            if orders:
                ids = [o['id'] for o in orders]
                lines = {}
                for r in conn.execute(f'''SELECT oi.order_id, oi.quantity, oi.variant_label, p.name FROM order_items oi
                                          JOIN products p ON p.id = oi.product_id
                                          WHERE oi.order_id IN ({','.join('?' * len(ids))}) ORDER BY oi.order_id, oi.id''',
                                      ids).fetchall():
                    lines.setdefault(r['order_id'], []).append(r)
                for o in orders:
                    o['items_summary'] = items_summary(lines.get(o['id'], []))

            total_pages = (total_orders_count + per_page - 1) // per_page if total_orders_count > 0 else 0
            
            # Get distinct statuses for the filter dropdown
            distinct_statuses_rows = conn.execute('SELECT DISTINCT status FROM orders WHERE status IS NOT NULL ORDER BY status').fetchall()
            distinct_statuses.extend([row['status'] for row in distinct_statuses_rows])
            # Counts for the status tabs ("what do I pack today")
            status_counts = {r['status']: r['n'] for r in conn.execute(
                'SELECT status, COUNT(id) AS n FROM orders WHERE status IS NOT NULL GROUP BY status').fetchall()}
            all_count = sum(status_counts.values())      # before "Refund due", which is not a status of its own
            status_counts['Refund due'] = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE payment_status IN ('refund_due', 'partly_refunded') AND refund_due > 0").fetchone()[0]

    except DatabaseError as e:
        current_app.logger.exception(f"Database error in admin_orders: {e}")
        flash("A database error occurred while retrieving orders.", "danger")
        # Fallback to empty lists so template doesn't break
        orders = []
        total_orders_count = 0
        total_pages = 0
        # distinct_statuses will have 'All'
    except Exception as e: # Catch any other unexpected errors
        current_app.logger.exception(f"An unexpected error occurred in admin_orders: {e}")
        flash("An unexpected error occurred. Please try again.", "danger")
        orders = []
        total_orders_count = 0
        total_pages = 0


    return render_template(
        'admin/orders.html',
        orders=orders,
        title='Orders',
        status_counts=status_counts,
        all_count=all_count,
        total_count=total_orders_count,
        q=search,
        current_page=page,
        total_pages=total_pages,
        endpoint='admin.admin_orders',
        query_params=pagination_query_params, # Used to build pagination links correctly with filters
        distinct_statuses=list(dict.fromkeys(distinct_statuses)), # Ensure 'All' is first and statuses are unique
        current_status_filter=status_filter if status_filter else 'All'
    )


@bp.route('/orders/<int:order_id>')
@login_required
@admin_required
def admin_order_details(order_id):
    close_deals_from_web()
    with get_db_connection() as conn:
        raw_order = conn.execute('''
            SELECT o.*, u.username, u.email, COALESCE(u.is_guest, 0) AS is_guest
            FROM orders o JOIN users u ON o.user_id = u.id
            WHERE o.id = ?
        ''', (order_id,)).fetchone()

        if not raw_order:
            flash('Order not found.', 'danger')
            return redirect(url_for('admin.admin_orders'))

        order = dict(raw_order) # Convert the row to a mutable dictionary
        if order.get('order_date') and isinstance(order['order_date'], str):
            try:
                # Attempt to parse the datetime string. Adjust format if necessary.
                # Common SQLite DATETIME format is '%Y-%m-%d %H:%M:%S'
                order['order_date'] = datetime.strptime(order['order_date'], '%Y-%m-%d %H:%M:%S')
            except ValueError:
                current_app.logger.warning(f"Could not parse order_date string: {order['order_date']} for order ID: {order['id']}")
                # Optionally, set to None so the template logic `if order.order_date` still works
                # order['order_date'] = None # Or keep as string

        history = conn.execute(
            'SELECT status, note, created_at FROM order_status_history WHERE order_id = ? ORDER BY created_at, id',
            (order_id,)).fetchall()
        proofs = conn.execute('SELECT id, kind, created_at FROM order_proofs WHERE order_id = ? ORDER BY id', (order_id,)).fetchall()
        payments = payment_records.for_order(conn, order_id)
        deals_open = open_deal_ids_for_order(conn, order_id)
        order_items = conn.execute('''
            SELECT oi.quantity, oi.price, oi.variant_label, v.sku, p.name, p.image, p.id as product_id
            FROM order_items oi
            JOIN products p ON oi.product_id = p.id
            LEFT JOIN product_variants v ON v.id = oi.variant_id
            WHERE oi.order_id = ?
            ORDER BY oi.id
        ''', (order_id,)).fetchall()
        from shop import order_services
        bought_services = order_services.for_order(conn, order_id)
        riders = team.riders(conn)
        rider = team.person(conn, team.RIDER, order['rider_id']) if order['rider_id'] else None

    rider_link = public_url('orders.rider_delivery', token=rider_token(order_id)) \
        if order.get('status') == 'Shipped' and order.get('delivery_method') != 'pickup' else None
    next_statuses = [st for st in S.allowed_next(order.get('status')) if roles.can_move_order(current_user, order.get('status'), st)]
    # One big button for the everyday next step; the rarer changes (cancel, refund...) fold under "Other changes"
    main_step = S.main_step(order.get('status'), order.get('delivery_method') == 'pickup', bool(order.get('delivery_pin')))
    if main_step and main_step[0] not in next_statuses:
        main_step = None
    return render_template('admin/order_details.html', order=order, order_items=order_items, history=history,
                           main_step=main_step, other_statuses=[st for st in next_statuses if not main_step or st != main_step[0]],
                           bought_services=bought_services, riders=riders, rider=rider,
                           rider_wa=whatsapp_number(rider['phone']) if rider else '', to_collect=order_money.to_collect(order),
                           open_deal=deals_open[0] if deals_open else None,
                           proofs=proofs, rider_link=rider_link, max_proof_files=MAX_PROOF_FILES,
                           sms_enabled=sms_enabled(), next_statuses=next_statuses,
                           can_refund=roles.can_refund(current_user),
                           status_is_final=not S.allowed_next(order.get('status')),
                           payment_label=S.PAYMENT_LABELS.get(order.get('payment_status') or S.UNPAID, order.get('payment_status')),
                           refund_methods={k: v for k, v in order_money.REFUND_METHODS.items() if k != 'wallet' or not order['is_guest']}, payments=payments,
                           payment_labels=payment_records.LABELS, title=f'Order #{order_id}')


def _say_who_has_the_cash(order_id):
    """Staff closed a delivery themselves: tell them the money is now counted as cash with the rider."""
    with get_db_connection() as conn:
        row = conn.execute('SELECT o.rider_cash, r.name FROM orders o JOIN riders r ON r.id = o.rider_id WHERE o.id = ? AND o.rider_cash > 0',
                           (order_id,)).fetchone()
    if row:
        flash(f"KSh {row['rider_cash']:,.0f} is now counted as cash with {row['name']}. If it is already in the shop, record it in Riders and cash.", 'info')


@bp.route('/orders/update_status/<int:order_id>', methods=['POST'])
@login_required
@admin_required
def admin_update_order_status(order_id):
    new_status = request.form.get('status')
    if new_status not in S.ALL:
        flash('Invalid order status selected.', 'danger')
        return redirect(url_for('admin.admin_order_details', order_id=order_id))
    try:
        with get_db_connection() as conn:
            order = conn.execute("SELECT status FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not order:
                flash('Order not found.', 'danger')
                return redirect(url_for('admin.admin_orders'))
            old_status = order['status']
            if new_status != old_status and not roles.can_move_order(current_user, old_status, new_status):
                flash(f"Your staff role can't move an order from {old_status} to {new_status}. "
                      'Ask a manager or the owner.', 'warning')
                return redirect(url_for('admin.admin_order_details', order_id=order_id))
            if new_status != old_status and not S.can_move(old_status, new_status):
                allowed = ', '.join(S.allowed_next(old_status)) or 'nothing (this is a final status)'
                flash(f'An order that is {old_status} can only move to: {allowed}.', 'warning')
                return redirect(url_for('admin.admin_order_details', order_id=order_id))
            pin_row = conn.execute('SELECT delivery_pin, delivered_with_pin FROM orders WHERE id = ?', (order_id,)).fetchone()
            override_reason = (request.form.get('override_reason') or '').strip()[:200]
            if new_status in ('Shipped', 'Delivered') and open_deal_ids_for_order(conn, order_id):
                flash("This order is in a Pamoja deal that hasn't ended yet - the final price isn't known. "
                      "End the deal (Admin > Pamoja deals) or wait for it to finish, then send it.", 'warning')
                return redirect(url_for('admin.admin_order_details', order_id=order_id))
            if new_status == 'Delivered' and old_status != 'Delivered' and pin_row['delivery_pin'] and not override_reason:
                flash("Enter the customer's delivery PIN below, or give a reason for marking it delivered without the PIN.", 'warning')
                return redirect(url_for('admin.admin_order_details', order_id=order_id))
            # Change the status only if nobody else changed it meanwhile (double-click, two staff tabs)
            if conn.execute('UPDATE orders SET status = ? WHERE id = ? AND status = ?', (new_status, order_id, old_status)).rowcount == 0:
                flash('This order was just changed by someone else - check it and try again.', 'warning')
                return redirect(url_for('admin.admin_order_details', order_id=order_id))
            if new_status in STOCK_RELEASED_STATUSES:
                release_order_stock(conn, order_id)   # cancelled: items go back on sale (only once); paid money becomes refund due
            elif new_status == S.REFUNDED:
                order_money.on_refunded(conn, order_id)   # what the customer paid is owed back
            else:
                reserve_order_stock(conn, order_id)   # active again: take the items out of stock (only if they were put back)
            if new_status == S.PAID and old_status != S.PAID:
                order_money.mark_paid(conn, order_id)   # staff confirmed the money came in
            if new_status == 'Shipped' and old_status != 'Shipped':
                # Customer gets a PIN to give the rider (or show at pickup) only once they have the parcel.
                # A new PIN also makes older rider links stop working.
                conn.execute('''UPDATE orders SET delivery_pin = ?, delivered_with_pin = 0, pin_attempts = 0,
                                                 rider_id = NULL, rider_paid_by = NULL WHERE id = ?''',
                             (new_delivery_pin(), order_id))
                rider_id = request.form.get('rider_id', type=int)
                if rider_id:
                    team.assign_rider(conn, order_id, rider_id)
            if new_status != old_status:
                note = (request.form.get('note') or '').strip()[:200] or None
                if new_status == 'Delivered' and override_reason:
                    note = 'Marked delivered by our staff'            # the reason stays staff-only
                    conn.execute('UPDATE orders SET delivery_override_reason = ? WHERE id = ?',
                                 (f'{current_user.username}: {override_reason}', order_id))
                record_order_status(conn, order_id, new_status, note)
            conn.commit()
        flash(f'Order #{order_id} status updated to {new_status}.', 'success')
        if new_status != old_status:
            notify_order_event(order_id, 'status')
            if new_status == S.SHIPPED:
                team.tell_riders(order_id)
            elif new_status == S.DELIVERED:
                _say_who_has_the_cash(order_id)
        log_activity("Admin updated order status", user_id=current_user.id, details=f"Order ID: {order_id}, New Status: {new_status}")
    except (CheckoutError, team.TeamError) as ce:
        flash(str(ce), 'warning')
    except Exception as e:
        current_app.logger.error(f"Error updating order status for {order_id}: {e}", exc_info=True)
        flash('Sorry, the status could not be updated. Please try again.', 'danger')
        log_activity("Admin update order status failed", user_id=current_user.id, details=f"Order ID: {order_id}, Error: {str(e)}")
    return redirect(url_for('admin.admin_order_details', order_id=order_id))


@bp.route('/orders/<int:order_id>/refund', methods=['POST'])
@login_required
@admin_required
def admin_record_refund(order_id):
    """Staff sent money back for a cancelled or refunded order: record the amount and the M-Pesa code."""
    if not roles.can_refund(current_user):
        flash('Only the shop owner can record refunds.', 'warning')
        return redirect(url_for('admin.admin_order_details', order_id=order_id))
    try:
        with get_db_connection() as conn:
            left = order_money.record_refund(conn, order_id, request.form.get('amount'), request.form.get('method'),
                                             request.form.get('reference'), current_user.id, seen_due=request.form.get('seen_due'))
            conn.commit()
    except order_money.RefundError as e:
        flash(str(e), 'warning')
        return redirect(url_for('admin.admin_order_details', order_id=order_id))
    log_activity('Admin recorded order refund', user_id=current_user.id,
                 details=f"Order ID: {order_id}, Amount: {request.form.get('amount')}, Method: {request.form.get('method')}")
    notify_order_event(order_id, 'refund')
    flash('Refund recorded.' + (f' KSh {left:,.0f} is still due.' if left > 0 else ''), 'success')
    return redirect(url_for('admin.admin_order_details', order_id=order_id))


# --- Packing proof and delivery confirmation ---
@bp.route('/orders/<int:order_id>/proof', methods=['POST'])
@login_required
@admin_required
def admin_upload_proof(order_id):
    files = [f for f in request.files.getlist('proof') if f and f.filename]
    with get_db_connection() as conn:
        if not conn.execute('SELECT 1 FROM orders WHERE id = ?', (order_id,)).fetchone():
            flash('Order not found.', 'danger')
            return redirect(url_for('admin.admin_orders'))
        existing = conn.execute('SELECT COUNT(*) FROM order_proofs WHERE order_id = ?', (order_id,)).fetchone()[0]
    saved, skipped = 0, []
    for f in files:
        if existing + saved >= MAX_PROOF_FILES:
            skipped.append(f'{f.filename} (limit of {MAX_PROOF_FILES} files)')
            continue
        kind = classify_proof_upload(f)
        if not kind:
            skipped.append(f'{f.filename} (not a photo or video)')
            continue
        f.stream.seek(0, 2); size = f.stream.tell(); f.stream.seek(0)
        if kind == 'video' and size > MAX_VIDEO_MB * 1024 * 1024:
            skipped.append(f'{f.filename} (videos up to {MAX_VIDEO_MB} MB)')
            continue
        name = save_proof_file(f)
        with get_db_connection() as conn:
            conn.execute('INSERT INTO order_proofs (order_id, kind, path, uploaded_by) VALUES (?, ?, ?, ?)',
                         (order_id, kind, name, current_user.id))
        saved += 1
    for s in skipped:
        flash(f'Not added: {s}', 'warning')
    if saved:
        with get_db_connection() as conn:
            # a new proof asks the customer again
            conn.execute('UPDATE orders SET proof_response = NULL, proof_response_note = NULL, proof_response_at = NULL WHERE id = ?', (order_id,))
            record_order_status(conn, order_id, 'Packing proof added', f'{saved} file(s) for you to check')
        log_activity('Admin added packing proof', user_id=current_user.id, details=f'Order ID: {order_id}, files: {saved}')
        notify_order_event(order_id, 'proof')
        flash(f'{saved} file(s) added. The customer has been asked to check them.', 'success')
    elif not skipped:
        flash('Choose at least one photo or video.', 'warning')
    return redirect(url_for('admin.admin_order_details', order_id=order_id))


@bp.route('/orders/<int:order_id>/proof/<int:proof_id>/delete', methods=['POST'])
@login_required
@admin_required
def admin_delete_proof(order_id, proof_id):
    with get_db_connection() as conn:
        row = conn.execute('SELECT path FROM order_proofs WHERE id = ? AND order_id = ?', (proof_id, order_id)).fetchone()
        if row:
            conn.execute('DELETE FROM order_proofs WHERE id = ?', (proof_id,))
    if row:
        delete_proof_file(row['path'])
        log_activity('Admin deleted packing proof', user_id=current_user.id, details=f'Order ID: {order_id}')
        flash('File removed.', 'success')
    return redirect(url_for('admin.admin_order_details', order_id=order_id))


@bp.route('/orders/<int:order_id>/confirm-delivery', methods=['POST'])
@login_required
@admin_required
def admin_confirm_delivery(order_id):
    """Staff enter the PIN the customer shows at pickup (or tells them on the phone)."""
    ok, message = confirm_delivery_with_pin(order_id, request.form.get('pin'), f'staff ({current_user.username})')
    flash(message, 'success' if ok else 'danger')
    if ok:
        _say_who_has_the_cash(order_id)
    return redirect(url_for('admin.admin_order_details', order_id=order_id))
