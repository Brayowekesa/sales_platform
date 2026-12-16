"""Printable documents: the customer's receipt and the packing slips staff stick on parcels.

Both are plain pages built for paper (A4/A5) and for "Save as PDF" on a phone. The data for
them is loaded here so the customer page and the admin pages read an order the same way.
"""
import re

from shop.helpers import localtime_filter

# Orders in these statuses are ready to be packed (the "Print packing slips" batch)
READY_TO_PACK = ('Processing', 'Paid')
MAX_SLIPS_PER_BATCH = 100

NOT_PAID_STATUSES = ('Cancelled', 'Payment Failed', 'Refunded')


def load_print_order(conn, order_id, user_id=None):
    """The order (dict) with its items and status history, or None.

    With `user_id` only that customer's order is returned (a customer opening a receipt)."""
    sql = '''SELECT o.*, u.username, u.email FROM orders o JOIN users u ON u.id = o.user_id WHERE o.id = ?'''
    params = [order_id]
    if user_id is not None:
        sql += ' AND o.user_id = ?'
        params.append(user_id)
    row = conn.execute(sql, params).fetchone()
    if not row:
        return None
    order = dict(row)
    order['items'] = [dict(r) for r in conn.execute('''
        SELECT oi.quantity, oi.price, oi.variant_label, v.sku, p.name, p.id AS product_id
        FROM order_items oi
        JOIN products p ON p.id = oi.product_id
        LEFT JOIN product_variants v ON v.id = oi.variant_id
        WHERE oi.order_id = ?
        ORDER BY oi.id''', (order_id,)).fetchall()]
    order['history'] = [dict(r) for r in conn.execute(
        'SELECT status, note, created_at FROM order_status_history WHERE order_id = ? ORDER BY created_at, id',
        (order_id,)).fetchall()]
    order['date_local'] = localtime_filter(order.get('order_date'))
    order['item_count'] = sum(i['quantity'] for i in order['items'])
    order['is_paid'] = order_is_paid(order)
    order['mpesa_receipt'] = mpesa_receipt_number(order)
    from shop.order_services import for_order as services_for_order
    order['services'] = services_for_order(conn, order_id)
    if order.get('subtotal') is None:      # very old orders: no separate subtotal saved
        order['subtotal'] = sum(i['price'] * i['quantity'] for i in order['items'])
    return order


def order_is_paid(order):
    """Has the customer paid? Delivered (cash collected) or Paid (M-Pesa came through) - and an
    M-Pesa order that was paid and has since moved on to Shipped still counts."""
    status = order.get('status')
    if status in ('Paid', 'Delivered'):
        return True
    if status in NOT_PAID_STATUSES:
        return False
    return any(h['status'] == 'Paid' for h in order.get('history', []))


def mpesa_receipt_number(order):
    """The M-Pesa confirmation code saved in the order history when the payment came through."""
    for h in order.get('history', []):
        if h['status'] == 'Paid' and h.get('note'):
            m = re.search(r'M-Pesa receipt\s+(\S+)', h['note'])
            if m:
                return m.group(1)
    return None


def receipt_title(order):
    """'Receipt' only once the money is in; otherwise it's an order summary."""
    if order['is_paid']:
        return 'Receipt'
    if order.get('status') == 'Refunded':
        return 'Order summary - refunded'
    if order.get('status') == 'Cancelled':
        return 'Order summary - cancelled'
    return 'Order summary - not yet paid'


def parse_ids(text):
    """'1,2, 3' -> [1, 2, 3] (unique, in order, at most MAX_SLIPS_PER_BATCH); junk is ignored."""
    ids = []
    for part in re.split(r'[\s,]+', text or ''):
        if part.lstrip('#').isdigit():
            n = int(part.lstrip('#'))
            if 0 < n < 2**31 and n not in ids:
                ids.append(n)
    return ids[:MAX_SLIPS_PER_BATCH]
