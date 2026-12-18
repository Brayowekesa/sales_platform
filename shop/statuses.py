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

ALL = (PENDING, PENDING_PAYMENT, PROCESSING, PAID, SHIPPED, DELIVERED, CANCELLED, REFUNDED, PAYMENT_FAILED)

# Where staff may move an order from each status
ORDER_NEXT = {
    PENDING: (PENDING_PAYMENT, PROCESSING, PAID, CANCELLED, PAYMENT_FAILED),
    PENDING_PAYMENT: (PAID, PROCESSING, CANCELLED, PAYMENT_FAILED),
    PAYMENT_FAILED: (PROCESSING, PAID, CANCELLED),     # switched to cash on delivery, or money confirmed by hand
    PROCESSING: (PAID, SHIPPED, CANCELLED),
    PAID: (SHIPPED, CANCELLED),
    SHIPPED: (DELIVERED, PROCESSING),                  # back to Processing: the delivery didn't happen
    DELIVERED: (REFUNDED,),
    CANCELLED: (PROCESSING,),                          # reopened (stock and wallet money are taken again)
    REFUNDED: (),
}

STOCK_RELEASED = (CANCELLED, PAYMENT_FAILED)          # the items are back on sale
ACTIVE = (PENDING, PENDING_PAYMENT, PROCESSING, PAID, SHIPPED)
# The customer can answer the packing photos ("Looks right" / "Something's wrong") until the parcel arrives:
# staff sometimes add photos after marking it Shipped, and a problem is still worth hearing before delivery.
PROOF_ANSWERABLE = ACTIVE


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
