"""Admin dashboard, reports and activity log."""
import re
from datetime import datetime, time, timedelta, timezone
from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from markupsafe import Markup, escape
from shop import categories as shop_categories, revenue, roles, security
from shop.db import DatabaseError, get_db_connection
from shop.deals import utc_now_str
from shop.helpers import SHOP_TZ
from shop.security import admin_required
from shop.delivery import failed_deliveries
from shop.variants import variant_label

from shop.admin import bp

# Orders that are not "placed" (see shop/revenue.py): the same rule everywhere
NOT_A_SALE = revenue.NOT_PLACED


def today_start_utc(now=None):
    """Midnight today in the shop's time zone, as a UTC 'YYYY-MM-DD HH:MM:SS' string (how order times are stored)."""
    local_now = (now or datetime.now(timezone.utc)).astimezone(SHOP_TZ)
    midnight = datetime.combine(local_now.date(), time.min, tzinfo=SHOP_TZ)
    return midnight.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def local_day_start_utc(day):
    """Midnight at the start of a calendar day in the shop's time zone, as a UTC timestamp string."""
    midnight = datetime.combine(day, time.min, tzinfo=SHOP_TZ)
    return midnight.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def report_range(default_days=30):
    """(start_date, end_date) from ?start_date=&end_date= (YYYY-MM-DD, shop time zone), defaulting to the last 30 days."""
    today = datetime.now(timezone.utc).astimezone(SHOP_TZ).date()
    default = (today - timedelta(days=default_days - 1), today)
    try:
        start = datetime.strptime(request.args.get('start_date') or default[0].isoformat(), '%Y-%m-%d').date()
        end = datetime.strptime(request.args.get('end_date') or default[1].isoformat(), '%Y-%m-%d').date()
    except ValueError:
        flash("Those dates weren't valid, so the last 30 days are shown.", "warning")
        return default
    if end < start:
        flash("The end date was before the start date, so the last 30 days are shown.", "warning")
        return default
    if (end - start).days > 366:
        start = end - timedelta(days=366)
    return start, end


def not_a_sale_sql(column='status'):
    """SQL condition (and its values) for orders that count as placed (shop/revenue.py)."""
    return f"{column} NOT IN ({','.join('?' * len(NOT_A_SALE))})", list(NOT_A_SALE)


# Routine events that drown out what the owner needs to see on the dashboard
ACTIVITY_NOISE = security.ACTIVITY_NOISE


def refunds_between(conn, start_utc, end_utc=None):
    """Refunds paid back on returns between two UTC moments, by the day the refund was recorded.

    A refund comes off sales on the day the money went back (like a till). Orders whose whole status is
    'Refunded' (or cancelled/failed) are already left out of sales, so their returns aren't counted twice."""
    cond, vals = not_a_sale_sql('o.status')
    sql = f"""SELECT r.id, r.updated_at, r.refund_amount FROM return_requests r JOIN orders o ON o.id = r.order_id
              WHERE r.status = 'refunded' AND r.updated_at >= ? {'AND r.updated_at < ?' if end_utc else ''} AND {cond}"""
    return conn.execute(sql, (start_utc, *([end_utc] if end_utc else []), *vals)).fetchall()


@bp.route('/')
@login_required
@admin_required
def admin_home():
    """/admin, the address staff type: their own start page (the dashboard, or Orders for packers)."""
    return redirect(url_for(roles.home(current_user)))


# Banners customers can see now (the same rule as the home page); takes the time twice
BANNER_SHOWING = 'is_active = 1 AND (starts_at IS NULL OR starts_at <= ?) AND (ends_at IS NULL OR ends_at > ?)'


@bp.route('/dashboard')
@login_required
@admin_required
def admin_dashboard():
    with get_db_connection() as conn:
        # Money in over the last 30 days: delivered orders (cash collected) and M-Pesa payments that came through
        # (money paid from a wallet counts on the order, not at top-up: a top-up is the customer's money held, not a sale)
        since_30 = local_day_start_utc(datetime.now(timezone.utc).astimezone(SHOP_TZ).date() - timedelta(days=29))
        total_sales = revenue.money_received(conn, since_30)          # "Money received (30 days)"

        # Total Users
        total_users_data = conn.execute('SELECT COUNT(id) FROM users WHERE COALESCE(is_guest, 0) = 0').fetchone()   # accounts, not guest checkouts
        total_users = total_users_data[0] if total_users_data else 0

        # Total Products
        total_products_data = conn.execute("SELECT COUNT(id) FROM products WHERE status = 'active'").fetchone()
        total_products = total_products_data[0] if total_products_data else 0

        # Pending Orders Count (includes 'Pending', 'Pending Payment', 'Processing')
        pending_orders_data = conn.execute(
            "SELECT COUNT(id) FROM orders WHERE status IN ('Pending', 'Pending Payment', 'Processing')"
        ).fetchone()
        pending_orders_count = pending_orders_data[0] if pending_orders_data else 0
        
        # Individual counts for the alert buttons
        pending_count_data = conn.execute("SELECT COUNT(id) FROM orders WHERE status='Pending'").fetchone()
        pending_count = pending_count_data[0] if pending_count_data else 0
        
        pending_payment_count_data = conn.execute("SELECT COUNT(id) FROM orders WHERE status='Pending Payment'").fetchone()
        pending_payment_count = pending_payment_count_data[0] if pending_payment_count_data else 0
        
        processing_count_data = conn.execute("SELECT COUNT(id) FROM orders WHERE status='Processing'").fetchone()
        processing_count = processing_count_data[0] if processing_count_data else 0
        ready_to_pack_count = conn.execute("SELECT COUNT(id) FROM orders WHERE status IN ('Processing', 'Paid')").fetchone()[0] or 0

        # Today (shop time zone) at a glance. Order times are stored in UTC, so compare against
        # the UTC moment of local midnight - a plain text timestamp works on SQLite and PostgreSQL.
        # Sales count every order that is still going ahead: cash on delivery orders are never
        # marked 'Paid', so only cancelled / failed / refunded orders are left out.
        since = today_start_utc()
        today_orders, today_placed_value = revenue.orders_placed(conn, since)
        today_sales = revenue.money_received(conn, since)
        out_of_stock_count = conn.execute("SELECT COUNT(id) FROM products WHERE stock <= 0 AND status = 'active'").fetchone()[0] or 0
        from shop import services as SV
        jobs = SV.jobs_today(conn)
        if jobs is not None:
            jobs['money'] = revenue.service_received(conn, since)
        not_delivered = failed_deliveries(conn)


        # Recent Orders (Last 5)
        recent_orders_raw = conn.execute('''
            SELECT o.id, u.username, o.total_amount + COALESCE(o.wallet_used, 0) AS total_amount, o.order_date, o.status
            FROM orders o JOIN users u ON o.user_id = u.id
            ORDER BY o.order_date DESC LIMIT 5
        ''').fetchall()
        processed_recent_orders = []
        for row in recent_orders_raw:
            order_dict = dict(row)
            if order_dict.get('order_date') and isinstance(order_dict['order_date'], str):
                try:
                    order_dict['order_date'] = datetime.strptime(order_dict['order_date'], '%Y-%m-%d %H:%M:%S')
                    # Create a pre-formatted string version for easier use in template if needed
                    order_dict['order_date_formatted'] = order_dict['order_date'].strftime('%b %d, %Y %H:%M')
                except ValueError:
                    current_app.logger.warning(f"Dashboard: Could not parse order_date {order_dict['order_date']}")
                    order_dict['order_date_formatted'] = order_dict['order_date'] # Fallback
            else: # If already a datetime object or None
                if order_dict.get('order_date'):
                    try:
                        order_dict['order_date_formatted'] = order_dict['order_date'].strftime('%b %d, %Y %H:%M')
                    except AttributeError: # Not a datetime object
                         order_dict['order_date_formatted'] = str(order_dict.get('order_date', 'N/A'))
                else:
                    order_dict['order_date_formatted'] = 'N/A'

            processed_recent_orders.append(order_dict)

        # Top Selling Products
        top_products = conn.execute(f'''
            SELECT p.name, SUM(oi.quantity) as total_sold
            FROM order_items oi JOIN products p ON oi.product_id = p.id
            JOIN orders o ON oi.order_id = o.id WHERE o.status NOT IN ({','.join('?' * len(NOT_A_SALE))})
            GROUP BY p.id, p.name ORDER BY total_sold DESC LIMIT 5
        ''', NOT_A_SALE).fetchall()

        # Promotions Overview (only banners customers can see now: not ended, not still to start)
        now = utc_now_str()
        active_promos_data = conn.execute(f'SELECT COUNT(id) FROM promotions WHERE {BANNER_SHOWING}', (now, now)).fetchone()
        active_promos_count = active_promos_data[0] if active_promos_data else 0
        total_promos_data = conn.execute('SELECT COUNT(id) FROM promotions').fetchone()
        total_promos_count = total_promos_data[0] if total_promos_data else 0

        # Active Promotions List for Dashboard
        dashboard_active_promotions_raw = conn.execute(f'''
            SELECT id, title, image_path, target_url, original_price, promo_price, discount_text, display_order 
            FROM promotions WHERE {BANNER_SHOWING}
            ORDER BY display_order ASC, created_at DESC LIMIT 3
        ''', (now, now)).fetchall()
        dashboard_active_promotions = [dict(row) for row in dashboard_active_promotions_raw]

        # Low Stock Alerts
        low_stock_threshold = current_app.config.get('LOW_STOCK_THRESHOLD', 5)
        low_stock_products_count_data = conn.execute(
            "SELECT COUNT(id) FROM products WHERE stock > 0 AND stock <= ? AND status = 'active'", (low_stock_threshold,)
        ).fetchone()
        low_stock_products_count = low_stock_products_count_data[0] if low_stock_products_count_data else 0
        
        low_stock_products_list = conn.execute(
           "SELECT id, name, stock FROM products WHERE stock > 0 AND stock <= ? AND status = 'active' ORDER BY stock ASC LIMIT 3",
           (low_stock_threshold,)
        ).fetchall()

               # ...existing code...
        recent_activities_raw = conn.execute(f'''
            SELECT al.id, al.action, al.details, al.timestamp, u.username 
            FROM activity_logs al
            LEFT JOIN users u ON al.user_id = u.id
            WHERE al.action NOT IN ({','.join('?' * len(ACTIVITY_NOISE))})
            ORDER BY al.timestamp DESC, al.id DESC LIMIT 6
        ''', ACTIVITY_NOISE).fetchall()
        # ...existing code...
        processed_recent_activities = []
        for activity_row in recent_activities_raw:
            activity_dict = dict(activity_row)
            if activity_dict.get('timestamp') and isinstance(activity_dict['timestamp'], str):
                try:
                    activity_dict['timestamp'] = datetime.strptime(activity_dict['timestamp'], '%Y-%m-%d %H:%M:%S')
                    # Create a pre-formatted string version
                    activity_dict['timestamp_formatted'] = activity_dict['timestamp'].strftime('%b %d, %H:%M')
                except ValueError:
                    current_app.logger.warning(f"Dashboard: Could not parse activity timestamp {activity_dict['timestamp']}")
                    activity_dict['timestamp_formatted'] = activity_dict['timestamp'] # Fallback
            else: # If already a datetime object or None
                if activity_dict.get('timestamp'):
                    try:
                        activity_dict['timestamp_formatted'] = activity_dict['timestamp'].strftime('%b %d, %H:%M')
                    except AttributeError:
                        activity_dict['timestamp_formatted'] = str(activity_dict.get('timestamp', 'N/A'))
                else:
                    activity_dict['timestamp_formatted'] = 'N/A'
            processed_recent_activities.append(activity_dict)
        # --- END NEW ---

    # Setup checklist: what customers can't see yet
    from shop.helpers import get_shop_settings
    shop = get_shop_settings()
    setup_missing = [label for key, label in (('phone', 'phone number'), ('whatsapp', 'WhatsApp number'),
                                              ('email', 'support email'), ('address', 'shop address'))
                     if not shop.get(key)]
    from shop.backups import status as backup_status
    return render_template(
        'admin/dashboard.html',
        setup_missing=setup_missing,
        backup=backup_status(), not_delivered=not_delivered,
        is_owner=roles.role_of(current_user) == roles.OWNER,
        title='Admin Dashboard',
        total_sales=total_sales,
        total_users=total_users,
        total_products=total_products,
        pending_orders_count=pending_orders_count,
        # Pass individual counts for alert buttons
        pending_count=pending_count,
        pending_payment_count=pending_payment_count,
        processing_count=processing_count,
        ready_to_pack_count=ready_to_pack_count,
        recent_orders=processed_recent_orders,
        top_products=top_products,
        active_promos_count=active_promos_count,
        total_promos_count=total_promos_count,
        dashboard_active_promotions=dashboard_active_promotions,
        low_stock_products_count=low_stock_products_count,
        low_stock_products_list=low_stock_products_list,
        low_stock_threshold=low_stock_threshold,
        processed_recent_activities=processed_recent_activities,
        today_orders=today_orders,
        today_sales=today_sales, today_placed_value=today_placed_value,
        out_of_stock_count=out_of_stock_count,
        jobs=jobs,
    )


# Activity log filters: action names containing any of these words
ACTIVITY_KINDS = {
    'orders': ('Order', 'order', 'Checkout', 'Delivered', 'PIN', 'proof', 'M-Pesa', 'Gift'),
    'admin': ('Admin', 'Product', 'Promotion', 'Member', 'Delivery option', 'deal', 'Deal', 'settings', 'Settings'),
    'logins': ('login', 'Login', 'logged', 'Logged', 'password', 'Password', 'two-step', 'Two-step', 'Registration', 'verified'),
}
PRODUCT_ID_RE = re.compile(r'Product ID: (\d+)')
PERSON_ID_RE = re.compile(r'\b(?:Customer|User) ID: (\d+)')
ORDER_IDS_RE = re.compile(r'\bOrder IDs?: (\d+(?:, \d+)*)')
DECIMAL_RE = re.compile(r'(?<![\d.])(\d+)\.(\d+)(?![\d.])')


def _tidy_number(match):
    """6697.0 -> 6,697 and 1249.5 -> 1,249.50, as the rest of the admin shows money."""
    value = float(match.group(0))
    return f'{value:,.0f}' if value.is_integer() else f'{value:,.2f}'


def tidy_log_details(details, usernames):
    """An activity log line as staff should read it: names instead of "Customer ID: 2",
    "Order #12" linked to the order, and whole shillings instead of 6697.0."""
    if not details:
        return '-'
    text = DECIMAL_RE.sub(_tidy_number, details)
    text = PERSON_ID_RE.sub(lambda m: usernames.get(int(m.group(1)), m.group(0)), text)
    out, last = [], 0
    for m in ORDER_IDS_RE.finditer(text):
        out.append(escape(text[last:m.start()]))
        links = [Markup('<a href="{}">#{}</a>').format(url_for('admin.admin_order_details', order_id=int(n)), n)
                 for n in m.group(1).split(', ')]
        out.append(Markup('Order{} ').format('s' if len(links) > 1 else '') + Markup(', ').join(links))
        last = m.end()
    out.append(escape(text[last:]))
    return Markup('').join(out)


@bp.route('/activity_logs')
@login_required
@admin_required
def admin_activity_logs():
    page = max(1, min(request.args.get('page', 1, type=int), 10000))   # a huge or negative page can't break the query
    per_page = 25  # Logs can be numerous

    with get_db_connection() as conn:
        kind = request.args.get('kind', '')
        where, params = '', []
        if kind in ACTIVITY_KINDS:
            where = ' WHERE (' + ' OR '.join('al.action LIKE ?' for _ in ACTIVITY_KINDS[kind]) + ')'
            params = [f'%{w}%' for w in ACTIVITY_KINDS[kind]]
        else:
            kind = ''
        total_logs_data = conn.execute(f'SELECT COUNT(al.id) FROM activity_logs al{where}', params).fetchone()
        total_logs_count = total_logs_data[0] if total_logs_data else 0

        offset = (page - 1) * per_page
        raw_logs = conn.execute(f'''
            SELECT al.id, u.username, al.action, al.details, al.timestamp
            FROM activity_logs al
            LEFT JOIN users u ON al.user_id = u.id{where}
            ORDER BY al.timestamp DESC, al.id DESC
            LIMIT ? OFFSET ?
        ''', (*params, per_page, offset)).fetchall()

        logs = []
        for row in raw_logs:
            log_dict = dict(row) # Convert the row to a mutable dictionary
            if log_dict.get('timestamp') and isinstance(log_dict['timestamp'], str):
                try:
                    # Attempt to parse the datetime string. Adjust format if necessary.
                    # Common SQLite DATETIME format is '%Y-%m-%d %H:%M:%S'
                    log_dict['timestamp'] = datetime.strptime(log_dict['timestamp'], '%Y-%m-%d %H:%M:%S')
                except ValueError:
                    current_app.logger.warning(f"Could not parse timestamp string: {log_dict['timestamp']} for log ID: {log_dict['id']}")
                    # log_dict['timestamp'] = None # Or keep as string
            logs.append(log_dict)

        total_pages = (total_logs_count + per_page - 1) // per_page if total_logs_count > 0 else 0
        pagination_query_params = {'kind': kind} if kind else {}
        # Show product names instead of bare "Product ID: 5"
        ids = {int(m) for log in logs for m in PRODUCT_ID_RE.findall(log.get('details') or '')}
        names = {}
        if ids:
            names = {r['id']: r['name'] for r in conn.execute(
                f"SELECT id, name FROM products WHERE id IN ({','.join('?' * len(ids))})", list(ids)).fetchall()}
        # ...and usernames instead of "Customer ID: 2"
        people = {int(m) for log in logs for m in PERSON_ID_RE.findall(log.get('details') or '')}
        usernames = {}
        if people:
            usernames = {r['id']: r['username'] for r in conn.execute(
                f"SELECT id, username FROM users WHERE id IN ({','.join('?' * len(people))})", list(people)).fetchall()}
        for log in logs:
            log['product_names'] = [names[int(m)] for m in PRODUCT_ID_RE.findall(log.get('details') or '') if int(m) in names]
            log['details_html'] = tidy_log_details(log.get('details'), usernames)

    return render_template(
        'admin/activity_logs.html',
        logs=logs, # Pass the processed list
        kinds=ACTIVITY_KINDS, kind=kind, total_count=total_logs_count,
        title='Activity log',
        current_page=page,
        total_pages=total_pages,
        endpoint='admin.admin_activity_logs',
        query_params=pagination_query_params
    )


@bp.route('/reports/sales-over-time', methods=['GET'])
@login_required
@admin_required
def report_sales_over_time():
    """Day by day (Nairobi days): orders placed (by the day they were placed) and money received
    (by the day it came in, minus refunds by the day they were sent). Both defined in shop/revenue.py."""
    from shop.helpers import to_local
    start_date, end_date = report_range()
    start, end = local_day_start_utc(start_date), local_day_start_utc(end_date + timedelta(days=1))
    placed_by_day, received_by_day, services_by_day = {}, {}, {}
    total_refunds, jobs_done = 0, 0
    try:
        with get_db_connection() as conn:
            cond, vals = revenue.placed_sql()
            rows = conn.execute(f"""SELECT o.order_date, o.total_amount + COALESCE(o.wallet_used, 0) AS value FROM orders o
                                    WHERE {cond} AND o.order_date >= ? AND o.order_date < ?""", (*vals, start, end)).fetchall()
            moves = revenue.received_rows(conn, start, end)
            service_moves = revenue.service_received_rows(conn, start, end)
            jobs_done = conn.execute("SELECT COUNT(*) FROM service_bookings WHERE status = 'done' AND done_at >= ? AND done_at < ?",
                                     (start, end)).fetchone()[0] or 0
        for row in rows:
            local = to_local(row['order_date'])
            if local:
                day = placed_by_day.setdefault(local.date(), [0, 0])
                day[0] += float(row['value'] or 0)
                day[1] += 1
        for when, amount in moves:
            local = to_local(when)
            if local:
                received_by_day[local.date()] = received_by_day.get(local.date(), 0) + amount
                if amount < 0:
                    total_refunds -= amount
        for when, amount in service_moves:
            local = to_local(when)
            if local:
                services_by_day[local.date()] = services_by_day.get(local.date(), 0) + amount
    except DatabaseError as e:
        current_app.logger.error(f"Database error fetching sales report: {e}")
        flash("Error fetching sales report data.", "danger")
    labels, placed_points, received_points, service_points = [], [], [], []
    day = start_date
    while day <= end_date:
        labels.append(day.strftime('%d %b'))
        placed_points.append(round(placed_by_day.get(day, (0, 0))[0], 2))
        received_points.append(round(received_by_day.get(day, 0), 2))
        service_points.append(round(services_by_day.get(day, 0), 2))
        day += timedelta(days=1)
    total_placed = sum(placed_points)
    total_orders = sum(v[1] for v in placed_by_day.values())
    return render_template(
        'admin/report_sales_over_time.html',
        title='Sales over time',
        labels=labels, data_points=placed_points, received_points=received_points, service_points=service_points,
        total_services=round(sum(service_points), 2), jobs_done=jobs_done, show_services=bool(services_by_day or jobs_done),
        start_date=start_date.isoformat(),
        end_date=end_date.isoformat(),
        days=(end_date - start_date).days + 1,
        quick_starts={n: (end_date - timedelta(days=n - 1)).isoformat() for n in (7, 30, 90)},
        period_label=f"{start_date:%d %b %Y} – {end_date:%d %b %Y}",
        total_sales_period=total_placed,
        total_received=round(sum(received_points), 2),
        total_orders_period=total_orders,
        average_order_value=round(total_placed / total_orders) if total_orders else 0,  # whole shillings
        total_refunds=total_refunds,
    )


@bp.route('/reports/visitors', methods=['GET'])
@login_required
@admin_required
def report_visitors():
    """Visits, where people come from, what they look at and how many order (see shop/analytics.py)."""
    from shop.analytics import visitor_report
    start_date, end_date = report_range()
    with get_db_connection() as conn:
        report = visitor_report(conn, start_date, end_date)
    return render_template('admin/report_visitors.html', title='Visitors', r=report,
                           start_date=start_date.isoformat(), end_date=end_date.isoformat(),
                           days=(end_date - start_date).days + 1,
                           quick_starts={n: (end_date - timedelta(days=n - 1)).isoformat() for n in (7, 30, 90)},
                           period_label=f"{start_date:%d %b %Y} – {end_date:%d %b %Y}")


@bp.route('/reports/sales-by-product', methods=['GET'])
@login_required
@admin_required
def report_sales_by_product():
    start_date, end_date = report_range()
    start_date_str, end_date_str = start_date.isoformat(), end_date.isoformat()
    sort_by = request.args.get('sort_by', 'revenue')  # 'revenue' or 'quantity'
    category_filter = request.args.get('category', 'All')

    products_sales_data = []
    categories = ['All']  # For category filter dropdown
    variant_sales = {}
    returned = {}

    try:
        with get_db_connection() as conn:
            # Fetch categories for filter dropdown
            categories.extend(shop_categories.names(conn))

            base_query = """
                SELECT 
                    p.id as product_id,
                    p.name as product_name,
                    p.category as product_category,
                    SUM(oi.quantity) AS total_quantity_sold,
                    SUM(oi.price * oi.quantity) AS total_revenue_generated,
                    AVG(oi.price) AS average_selling_price 
                FROM order_items oi
                JOIN products p ON oi.product_id = p.id
                JOIN orders o ON oi.order_id = o.id
            """
            # Counted like "Sales today": every order except cancelled, failed and refunded ones
            cond, vals = not_a_sale_sql('o.status')
            conditions = [cond, "o.order_date >= ?", "o.order_date < ?"]
            params = [*vals, local_day_start_utc(start_date), local_day_start_utc(end_date + timedelta(days=1))]

            if category_filter != 'All':
                conditions.append("p.category = ?")
                params.append(category_filter)
            
            if conditions:
                base_query += " WHERE " + " AND ".join(conditions)
            
            base_query += " GROUP BY p.id, p.name, p.category"

            if sort_by == 'quantity':
                base_query += " ORDER BY total_quantity_sold DESC"
            else:  # Default sort by revenue
                base_query += " ORDER BY total_revenue_generated DESC"
            
            base_query += " LIMIT 100;"  # Limit results for performance

            products_sales_data = conn.execute(base_query, tuple(params)).fetchall()
            # Sizes/colours sold, for products that have them ("M × 4 · L × 2")
            for row in conn.execute(f"""SELECT oi.product_id, oi.variant_label, SUM(oi.quantity) AS qty
                                        FROM order_items oi JOIN products p ON oi.product_id = p.id
                                        JOIN orders o ON oi.order_id = o.id
                                        WHERE oi.variant_label IS NOT NULL AND {' AND '.join(conditions)}
                                        GROUP BY oi.product_id, oi.variant_label ORDER BY qty DESC""", tuple(params)).fetchall():
                variant_sales.setdefault(row['product_id'], []).append(f"{row['variant_label']} × {row['qty']}")
            # items refunded on returns in this period come off their product's numbers
            rcond, rvals = not_a_sale_sql('o.status')
            for row in conn.execute(f'''SELECT oi.product_id, SUM(ri.quantity) AS qty, SUM(ri.quantity * oi.price) AS value
                                        FROM return_items ri JOIN return_requests r ON r.id = ri.return_id
                                        JOIN order_items oi ON oi.id = ri.order_item_id JOIN orders o ON o.id = r.order_id
                                        WHERE r.status = 'refunded' AND r.updated_at >= ? AND r.updated_at < ? AND {rcond}
                                        GROUP BY oi.product_id''',
                                    (local_day_start_utc(start_date), local_day_start_utc(end_date + timedelta(days=1)), *rvals)).fetchall():
                returned[row['product_id']] = (row['qty'] or 0, float(row['value'] or 0))
            adjusted = []
            for row in products_sales_data:
                d = dict(row)
                qty, value = returned.get(d['product_id'], (0, 0))
                d['returned_qty'] = qty
                d['total_quantity_sold'] = max(0, (d['total_quantity_sold'] or 0) - qty)
                d['total_revenue_generated'] = max(0, float(d['total_revenue_generated'] or 0) - value)
                adjusted.append(d)
            key = 'total_quantity_sold' if sort_by == 'quantity' else 'total_revenue_generated'
            products_sales_data = sorted(adjusted, key=lambda d: -d[key])

    except DatabaseError as e:
        current_app.logger.error(f"Database error fetching sales by product report: {e}")
        flash("Error fetching sales by product report data.", "danger")
    except Exception as e_gen:
        current_app.logger.error(f"Unexpected error: {e_gen}", exc_info=True)
        flash("An unexpected error occurred.", "danger")

    return render_template(
        'admin/report_sales_by_product.html',
        title='Sales by product',
        sales_data=products_sales_data,
        variant_sales=variant_sales,
        returned=returned,
        start_date=start_date_str,
        end_date=end_date_str,
        period_label=f"{start_date:%d %b %Y} – {end_date:%d %b %Y}",
        sort_by=sort_by,
        categories=categories,
        current_category=category_filter
    )


@bp.route('/reports/low-stock', methods=['GET'])
@login_required
@admin_required
def report_low_stock():
    threshold_str = request.args.get('threshold', str(current_app.config.get('LOW_STOCK_THRESHOLD', 5)))
    try:
        threshold = int(threshold_str)
        if threshold < 0: threshold = 5 # Default if invalid
    except ValueError:
        threshold = current_app.config.get('LOW_STOCK_THRESHOLD', 5)
        flash("Invalid threshold value. Using default.", "warning")
    
    low_stock_products = []
    try:
        with get_db_connection() as conn:
            # Products without sizes/colours: their own stock. With sizes/colours: each size/colour on its
            # own (a T-shirt can have 40 left in total but none in M), including ones that just sold out.
            query = """
                SELECT id, name, category, stock, price, NULL AS size, NULL AS colour
                FROM products
                WHERE stock > 0 AND stock <= ? AND COALESCE(has_variants, 0) = 0 AND status = 'active'
                UNION ALL
                SELECT p.id, p.name, p.category, v.stock, p.price, v.size, v.colour
                FROM product_variants v JOIN products p ON p.id = v.product_id
                WHERE v.is_active = 1 AND v.stock <= ? AND p.status = 'active'
                ORDER BY 4 ASC, 2 ASC
            """
            low_stock_products = [dict(r, variant_label=variant_label(r['size'], r['colour']))
                                  for r in conn.execute(query, (threshold, threshold)).fetchall()]
    except DatabaseError as e:
        current_app.logger.error(f"Database error fetching low stock report: {e}")
        flash("Error fetching low stock report data.", "danger")
    except Exception as e_gen:
        current_app.logger.error(f"Unexpected error: {e_gen}", exc_info=True)
        flash("An unexpected error occurred.", "danger")

    return render_template(
        'admin/report_low_stock.html',
        title='Low stock',
        products=low_stock_products,
        threshold=threshold
    )
