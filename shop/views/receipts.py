"""The customer's printable receipt (/orders/<id>/receipt), on the orders blueprint."""
from urllib.parse import urlparse

from flask import abort, current_app, g, render_template

from shop.db import get_db_connection
from shop.helpers import public_url
from shop.receipts import load_print_order, receipt_title
from shop.views.orders import bp, is_staff, own_order_required


@bp.route('/orders/<int:order_id>/receipt')
@own_order_required
def receipt(order_id):
    """A one-page receipt to print or save as PDF. Only the customer who ordered (or staff) can open it.
    A guest opens their own from the browser that placed it (or its tracking link)."""
    staff = is_staff()
    with get_db_connection() as conn:
        order = load_print_order(conn, order_id, user_id=None if staff else g.order_owner)
    if not order:
        abort(404)
    website = urlparse(public_url('store.index')).netloc
    response = current_app.make_response(render_template(
        'print/receipt.html', order=order, doc_title=receipt_title(order), website=website,
        as_staff=staff and order['user_id'] != g.order_owner,
        title=f"{receipt_title(order).split(' - ')[0]} #{order_id}"))
    response.headers['Cache-Control'] = 'private, no-store'
    return response
