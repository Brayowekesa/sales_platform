"""Admin: printable packing slips (one order, or a batch of orders ready to pack)."""
from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop.admin import bp
from shop.db import get_db_connection
from shop.deals import open_deal_ids_for_order
from shop.receipts import MAX_SLIPS_PER_BATCH, READY_TO_PACK, load_print_order, parse_ids
from shop.security import admin_required, log_activity


def _slips(conn, order_ids):
    orders = []
    for oid in order_ids:
        order = load_print_order(conn, oid)
        if order:
            order['deal_open'] = bool(open_deal_ids_for_order(conn, oid))
            orders.append(order)
    return orders


def _render(orders, title, back_url):
    response = render_template('print/packing_slips.html', orders=orders, title=title, back_url=back_url)
    return response, 200, {'Cache-Control': 'private, no-store'}


@bp.route('/orders/<int:order_id>/packing-slip')
@login_required
@admin_required
def admin_packing_slip(order_id):
    with get_db_connection() as conn:
        orders = _slips(conn, [order_id])
    if not orders:
        flash('Order not found.', 'danger')
        return redirect(url_for('admin.admin_orders'))
    log_activity('Printed packing slip', user_id=current_user.id, details=f'Order ID: {order_id}')
    return _render(orders, f'Packing slip #{order_id}', url_for('admin.admin_order_details', order_id=order_id))


@bp.route('/orders/packing-slips')
@login_required
@admin_required
def admin_packing_slips():
    """?ids=1,2,3 for chosen orders; without ids, every order waiting to be packed (Processing or Paid), oldest first."""
    ids = parse_ids(request.args.get('ids'))
    with get_db_connection() as conn:
        if not ids:
            marks = ','.join('?' * len(READY_TO_PACK))
            ids = [r[0] for r in conn.execute(
                f'SELECT id FROM orders WHERE status IN ({marks}) ORDER BY order_date, id LIMIT ?',
                (*READY_TO_PACK, MAX_SLIPS_PER_BATCH)).fetchall()]
        orders = _slips(conn, ids)
    if orders:
        log_activity('Printed packing slips', user_id=current_user.id,
                     details='Order IDs: ' + ', '.join(str(o['id']) for o in orders))
    return _render(orders, f'Packing slips ({len(orders)})', url_for('admin.admin_dashboard'))
