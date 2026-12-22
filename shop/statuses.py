"""Order statuses (where the parcel is) and payment statuses (whether money came in), in one place.

An order has two separate questions:
- `orders.status`: what is happening to the order (Pending Payment, Processing, Shipped, Delivered, Cancelled...).
- `orders.payment_status`: whether the shop has the customer's money (unpaid, paid, refund_due, refunded...).

Staff can only move an order along ORDER_NEXT, so a delivered order can't go back to "Pending" and a
cancelled order can't become "Paid" by mistake.
"""

# --- order status (orders.status) ---
PENDING = 'Pending'                    # only for a moment, while checkout saves the order
PENDING_PAYMENT = 'Pending Payment'    # M-Pesa prompt sent, waiting for the customer
PROCESSING = 'Processing'              # confirmed: being packed (cash on delivery, or reopened)
PAID = 'Paid'                          # confirmed and paid online (M-Pesa or wallet): being packed
SHIPPED = 'Shipped'                    # with the rider / ready for pickup
DELIVERED = 'Delivered'
CANCELLED = 'Cancelled'
REFUNDED = 'Refunded'                  # delivered, then the whole order was refunded
PAYMENT_FAILED = 'Payment Failed'

# A step in the order's timeline only (the order stays Shipped): the rider could not hand over the parcel
DELIVERY_ATTEMPTED = 'Delivery attempted'

ALL = (PENDING, PENDING_PAYMENT, PROCESSING, PAID, SHIPPED, DELIVERED, CANCELLED, REFUNDED, PAYMENT_FAILED)

# Where staff may move an order from each status
ORDER_NEXT = {
    PENDING: (PENDING_PAYMENT, PROCESSING, PAID, CANCELLED, PAYMENT_FAILED),
    PENDING_PAYMENT: (PAID, PROCESSING, CANCELLED, PAYMENT_FAILED),
    PAYMENT_FAILED: (PROCESSING, PAID, CANCELLED),     # switched to cash on delivery, or money confirmed by hand
    PROCESSING: (SHIPPED, PAID, CANCELLED),            # the first one is preselected for staff
    PAID: (SHIPPED, CANCELLED),
    SHIPPED: (DELIVERED, PROCESSING),                  # back to Processing: the delivery didn't happen
    DELIVERED: (REFUNDED,),
    CANCELLED: (PROCESSING,),                          # reopened (stock and wallet money are taken again)
    REFUNDED: (),
}

STOCK_RELEASED = (CANCELLED, PAYMENT_FAILED)          # the items are back on sale
ACTIVE = (PENDING, PENDING_PAYMENT, PROCESSING, PAID, SHIPPED)


def main_step(status, pickup=False, has_pin=False):
    """The usual next status for an order and the words for its big button on the admin order page,
    or None when there is no everyday next step (waiting for payment, a PIN to type, a final status).
    Every other allowed change stays under "Other changes"."""
    if status in (PROCESSING, PAID):
        return (SHIPPED, 'Ready for pickup' if pickup else 'Send with rider',
                'The customer is told it is ready to collect.' if pickup else 'The customer is told it is on the way.')
    if status == SHIPPED and not has_pin:
        return (DELIVERED, 'Collected' if pickup else 'Mark delivered', 'The customer gets a thank-you message.')
    return None


def allowed_next(status):
    return ORDER_NEXT.get(status, ())


def can_move(old, new):
    return new in allowed_next(old)


# --- payment status (orders.payment_status) ---
UNPAID = 'unpaid'
PAY_PAID = 'paid'
REFUND_DUE = 'refund_due'              # money came in, the order was cancelled/refunded, staff still have to send it back
PARTLY_REFUNDED = 'partly_refunded'
PAY_REFUNDED = 'refunded'

PAYMENT_LABELS = {
    UNPAID: 'Not paid',
    PAY_PAID: 'Paid',
    REFUND_DUE: 'Refund due',
    PARTLY_REFUNDED: 'Partly refunded',
    PAY_REFUNDED: 'Refunded',
}
