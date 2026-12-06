"""The customer's printable receipt (/orders/<id>/receipt), on the orders blueprint."""
from urllib.parse import urlparse

from flask import abort, current_app, render_template
from flask_login import current_user, login_required

from shop.db import get_db_connection
from shop.helpers import public_url
from shop.receipts import load_print_order, receipt_title
from shop.views.orders import bp


@bp.route('/orders/<int:order_id>/receipt')
@login_required
def receipt(order_id):
    """A one-page receipt to print or save as PDF. Only the customer who ordered (or staff) can open it."""
    with get_db_connection() as conn:
        order = load_print_order(conn, order_id, user_id=None if current_user.is_admin else current_user.id)
    if not order:
        abort(404)
    website = urlparse(public_url('store.index')).netloc
    response = current_app.make_response(render_template(
        'print/receipt.html', order=order, doc_title=receipt_title(order), website=website,
        as_staff=current_user.is_admin and order['user_id'] != current_user.id,
        title=f"{receipt_title(order).split(' - ')[0]} #{order_id}"))
    response.headers['Cache-Control'] = 'private, no-store'
    return response
