"""Checkout in three steps, kept apart from the page that shows it:

1. quote()       what the order costs: items, delivery, promo code, store credit, wallet, what is left to pay.
                 Pure arithmetic over values read once; the checkout page and its tests use it.
2. place_order() saves the order in one database transaction (stock, promo use, credit and wallet taken)
                 and empties the cart. No outside calls happen while the transaction is open.
3. start_mpesa() after the commit: sends the M-Pesa prompt. If Safaricom refuses or can't be reached,
                 the order becomes Payment Failed and its stock goes back; the customer can pay again
                 from the order page (pay_again) or switch to cash on delivery.
"""
import math
from dataclasses import dataclass, field

from shop import payment_records, promos, referrals, statuses as S, wallet
from shop.db import get_db_connection
from shop.helpers import delivery_fee_for
from shop.order_money import mark_paid
from shop.db import _new_order_ref
from shop.payments import (WALLET_PAYMENT, CheckoutError, lipa_na_mpesa_stk_push, record_order_status,
                           release_order_stock, reserve_order_stock)
from shop.variants import take_stock

MPESA = 'Lipa na M-Pesa'
COD = 'Cash on Delivery'
DEAL_PAY_UPFRONT = ('Pamoja deals are paid upfront, so the price can drop for everyone who is in. '
                    'Please choose Lipa na M-Pesa or pay from your wallet.')


def deal_wallet_help(has, cost):
    """A deal in the cart while online M-Pesa is off: only the wallet can pay. Say exactly what this customer has to do."""
    if has >= cost:
        return 'Pamoja deals are paid from your wallet for now. Tick "Pay from my wallet" and press Place order again.'
    return (f'Pamoja deals are paid from your wallet for now. Your wallet has KSh {has:,.0f} and this order costs KSh {cost:,.0f}: '
            f'add KSh {math.ceil(cost - has):,} to your wallet first, or remove the deal item from your cart.')


PAY_AGAIN_HOURS = 24          # a failed M-Pesa order can be paid again (same prices and code) for this long
RESEND_AFTER_SECONDS = 60     # at most one M-Pesa prompt per order in this time (unless the last one failed)


class AlreadyOrdered(Exception):
    """The cart was emptied by an order placed a moment ago (another tap or tab)."""


@dataclass
class Quote:
    lines: list
    subtotal: float = 0
    delivery_fee: float = 0
    promo: dict = None
    promo_error: str = None
    items_off: float = 0
    free_delivery: bool = False
    discount: float = 0
    credit_available: float = 0
    credit_possible: float = 0
    credit_note: str = None
    use_credit: bool = False
    credit_used: float = 0
    still_to_pay: float = 0
    wallet_available: float = 0
    wallet_possible: float = 0
    use_wallet: bool = False
    wallet_used: float = 0
    service_fee: float = 0            # installation bought with the order (shop/order_services.py), travel included
    services: list = field(default_factory=list)
    service_travel: float = 0
    total: float = 0
    paid_by_wallet: bool = False
    messages: list = field(default_factory=list)


def quote(user_id, lines, zone, promo_code=None, use_credit=True, use_wallet=False, guest_phone=None,
          services=None, service_travel=0):
    """Price the cart. Order of money off: promo code (items or delivery), then store credit, then the wallet.
    user_id None: a guest (no credit or wallet; promo codes counted by guest_phone).
    services: installation lines bought with the order; codes and credit don't apply to them, the wallet can."""
    q = Quote(lines=lines)
    q.services, q.service_travel = list(services or []), wallet.money(service_travel if services else 0)
    q.service_fee = wallet.money(sum(s['price'] for s in q.services) + q.service_travel)
    q.subtotal = sum(i['price'] * i['quantity'] for i in lines)
    promo_subtotal = sum(i['price'] * i['quantity'] for i in lines if not i['deal'])
    with get_db_connection() as conn:
        if promo_code:
            try:
                q.promo = promos.check(conn, promo_code, user_id, promo_subtotal, any(i['deal'] for i in lines),
                                       guest_phone=guest_phone)
            except promos.PromoError as e:
                q.promo_error = str(e)
        if user_id is not None:
            q.credit_available = referrals.balance(conn, user_id)
            q.wallet_available = wallet.balance(conn, user_id)
    q.items_off = promos.items_discount(q.promo, promo_subtotal)
    # Free delivery counts what the items cost after the promo code's discount (credit and the wallet
    # are ways of paying, so they don't change it).
    q.delivery_fee = delivery_fee_for(zone, q.subtotal - q.items_off)
    q.free_delivery = bool(q.promo and q.promo['kind'] == 'free_delivery')
    q.discount = q.items_off + (q.delivery_fee if q.free_delivery else 0)
    q.credit_possible, q.credit_note = referrals.credit_for_checkout(q.credit_available, q.subtotal - q.items_off, q.subtotal)
    q.use_credit = bool(use_credit)
    q.credit_used = q.credit_possible if q.use_credit else 0
    q.still_to_pay = q.subtotal + q.delivery_fee - q.discount - q.credit_used + q.service_fee
    q.wallet_possible = wallet.for_checkout(q.wallet_available, q.still_to_pay)
    q.use_wallet = bool(use_wallet) and q.wallet_possible > 0
    q.wallet_used = q.wallet_possible if q.use_wallet else 0
    q.total = wallet.money(q.still_to_pay - q.wallet_used)
    q.paid_by_wallet = q.use_wallet and q.total <= 0
    if q.paid_by_wallet:
        q.total = 0
    return q


def place_order(conn, user_id, q, d, payment_method, token=None, guest=False):
    """Save the order (inside the caller's transaction). `d` holds the delivery details.
    M-Pesa orders are saved as Pending Payment; call start_mpesa() after the commit.
    guest=True: user_id is a guest-checkout row made in this transaction; the cart lives in the
    visitor's session (the caller empties it after the commit) and a repeat tap is caught by the
    checkout token (unique per order)."""
    from shop.reminders import mark_recovered
    from shop.views.cart import cart_lines
    # The cart is read again inside the order's transaction: if another tap already ordered it, it's empty
    if not guest and not cart_lines(conn, user_id):
        raise AlreadyOrdered()
    if guest and (q.credit_used or q.wallet_used):            # a guest has neither; never take someone else's
        raise CheckoutError('Please reload the checkout page and try again.')
    promo = q.promo
    # The unique checkout token turns a second tap of the same page into an IntegrityError here
    order_id = conn.execute('''
        INSERT INTO orders (user_id, subtotal, delivery_fee, total_amount, payment_method, shipping_address, status,
                            contact_name, contact_phone, delivery_method, delivery_zone, delivery_landmark, delivery_lat, delivery_lng,
                            is_gift, sender_name, sender_phone, gift_message, promo_code_id, promo_code, discount, credit_used, wallet_used,
                            checkout_token, service_fee)
        VALUES (?, ?, ?, ?, ?, ?, 'Pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (user_id, q.subtotal, q.delivery_fee, q.total, payment_method, d['shipping_address'],
          d['receiver_name'], d['receiver_phone'], 'pickup' if d['is_pickup'] else 'delivery', d['zone_name'],
          d['landmark'], d['lat'], d['lng'], 1 if d['is_gift'] else 0, d['sender_name'], d['sender_phone'], d['gift_message'],
          promo['id'] if promo else None, promo['code'] if promo else None, q.discount, q.credit_used, q.wallet_used,
          token, q.service_fee)).lastrowid
    conn.execute('UPDATE orders SET ref = ? WHERE id = ?', (_new_order_ref(conn), order_id))   # what customers see
    if payment_method == MPESA:          # start_mpesa() sends the first prompt right after the commit
        conn.execute('UPDATE orders SET prompt_sent_at = CURRENT_TIMESTAMP WHERE id = ?', (order_id,))
    if q.credit_used:
        try:
            referrals.spend(conn, user_id, order_id, q.credit_used)   # locks, then checks the balance
        except referrals.CreditError as ce:                        # spent in another tab meanwhile
            raise CheckoutError(str(ce))
    if q.wallet_used:
        try:
            wallet.spend(conn, user_id, order_id, q.wallet_used)
        except wallet.WalletError as we:                         # spent in another tab meanwhile
            raise CheckoutError(str(we))
    if promo and not promos.take_use(conn, promo['id']):
        raise CheckoutError(f"Sorry, code {promo['code']} was just used up. Remove it to order without it.")

    if q.services:
        from shop import order_services
        order_services.save(conn, order_id, q.services, q.service_travel)
    for item in q.lines:
        conn.execute('''INSERT INTO order_items (order_id, product_id, quantity, price, deal_id, variant_id, variant_label)
                        VALUES (?, ?, ?, ?, ?, ?, ?)''',
                     (order_id, item['product_id'], item['quantity'], item['price'], item['deal_id'],
                      item['variant_id'], item['variant_label']))
        if item['deal']:
            record_order_status(conn, order_id, 'Joined Pamoja deal',
                                f"{item['name']}: you pay the lowest price reached when the deal ends - never more than "
                                f"KSh {item['price']:,.0f} each. We send your order after the deal ends.")
        # Take stock in one step, only if enough is still left (two shoppers can't both buy the last item)
        if not take_stock(conn, item['product_id'], item['variant_id'], item['quantity']):
            what = f"{item['name']} ({item['variant_label']})" if item['variant_label'] else item['name']
            raise CheckoutError(f"Sorry, {what} just sold out or has fewer items left. Please update your cart.")

    if payment_method == MPESA:
        conn.execute('UPDATE orders SET status = ? WHERE id = ?', (S.PENDING_PAYMENT, order_id))
    elif payment_method == WALLET_PAYMENT:
        conn.execute('UPDATE orders SET status = ? WHERE id = ?', (S.PAID, order_id))
        mark_paid(conn, order_id)
        record_order_status(conn, order_id, S.PAID, f'Paid from your wallet (KSh {q.wallet_used:,.0f})')
    else:
        conn.execute('UPDATE orders SET status = ? WHERE id = ?', (S.PROCESSING, order_id))
        record_order_status(conn, order_id, S.PROCESSING, f'Order received - {pay_when(conn, order_id)}')

    conn.execute('UPDATE users SET phone = ? WHERE id = ?', (d['contact_phone'], user_id))
    if not guest:
        conn.execute('DELETE FROM carts WHERE user_id = ?', (user_id,))
        mark_recovered(conn, user_id, order_id)                  # came back after a cart reminder?
    return order_id


def start_mpesa(order_id, phone, push=lipa_na_mpesa_stk_push):
    """Send the M-Pesa prompt for a Pending Payment order (no database transaction is open meanwhile).
    Returns (True, None) when the prompt was sent, else (False, reason) and the order is Payment Failed."""
    with get_db_connection() as conn:
        amount = conn.execute('SELECT total_amount FROM orders WHERE id = ?', (order_id,)).fetchone()['total_amount']
    response = push(amount, phone, order_id)
    with get_db_connection() as conn:
        if response.get('ResponseCode') == '0':
            checkout_request_id = response.get('CheckoutRequestID')
            conn.execute('UPDATE orders SET transaction_id = ? WHERE id = ?', (checkout_request_id, order_id))
            payment_records.record_request(conn, order_id, checkout_request_id, phone, amount)
            record_order_status(conn, order_id, S.PENDING_PAYMENT, 'M-Pesa payment prompt sent to your phone')
            conn.commit()
            return True, None
        reason = response.get('ResponseDescription') or 'M-Pesa payment initiation failed.'
        conn.execute('UPDATE orders SET prompt_sent_at = NULL WHERE id = ?', (order_id,))   # no prompt went out
        if conn.execute('UPDATE orders SET status = ? WHERE id = ? AND status = ?',
                        (S.PAYMENT_FAILED, order_id, S.PENDING_PAYMENT)).rowcount:
            release_order_stock(conn, order_id)
            record_order_status(conn, order_id, S.PAYMENT_FAILED, f'M-Pesa could not start the payment: {reason}')
        conn.commit()
        return False, reason


def has_deal_items(conn, order_id):
    return bool(conn.execute('SELECT 1 FROM order_items WHERE order_id = ? AND deal_id IS NOT NULL', (order_id,)).fetchone())


def pay_when(conn, order_id):
    pickup = conn.execute('SELECT delivery_method FROM orders WHERE id = ?', (order_id,)).fetchone()['delivery_method'] == 'pickup'
    return 'pay when you collect it' if pickup else 'pay when it arrives'


def can_pay_again(order):
    """A failed or waiting M-Pesa order, less than PAY_AGAIN_HOURS old."""
    from shop.security import utc_minutes_ago
    if order['status'] not in (S.PAYMENT_FAILED, S.PENDING_PAYMENT) or order['payment_method'] != MPESA:
        return False
    return str(order['order_date'])[:19] > utc_minutes_ago(PAY_AGAIN_HOURS * 60)


def claim_prompt(conn, order_id):
    """Note that a new M-Pesa prompt is about to go out. Returns False when one went out in the last
    RESEND_AFTER_SECONDS and the order is still waiting for it (after a failed payment, paying again is never held up).
    It is one UPDATE, so of two taps that arrive together only one gets True: the other waits for the first one's
    transaction (row lock on PostgreSQL, write lock on SQLite), then finds the order waiting with a fresh time.
    Run it first in the caller's transaction, before reopen_for_payment, and send the prompt only after the commit."""
    from shop.security import utc_minutes_ago
    return conn.execute('''UPDATE orders SET prompt_sent_at = CURRENT_TIMESTAMP
                           WHERE id = ? AND (status = ? OR prompt_sent_at IS NULL OR prompt_sent_at < ?)''',
                        (order_id, S.PAYMENT_FAILED, utc_minutes_ago(RESEND_AFTER_SECONDS / 60))).rowcount == 1


def reopen_for_payment(conn, order_id, payment_method):
    """Payment Failed -> waiting again (M-Pesa) or Processing (cash on delivery), with the same prices,
    promo code, credit and wallet money. Raises CheckoutError if the stock or the wallet money is gone."""
    order = conn.execute('SELECT status FROM orders WHERE id = ?', (order_id,)).fetchone()
    new = S.PENDING_PAYMENT if payment_method == MPESA else S.PROCESSING
    if order['status'] == S.PAYMENT_FAILED:
        if conn.execute('UPDATE orders SET status = ?, payment_method = ? WHERE id = ? AND status = ?',
                        (new, payment_method, order_id, S.PAYMENT_FAILED)).rowcount == 0:
            raise CheckoutError('This order was just changed - please reload the page.')
        reserve_order_stock(conn, order_id)        # items, promo use, credit and wallet are taken again
    elif order['status'] == S.PENDING_PAYMENT:
        conn.execute('UPDATE orders SET status = ?, payment_method = ? WHERE id = ?', (new, payment_method, order_id))
    else:
        raise CheckoutError('This order is no longer waiting for payment.')
    if payment_method == COD:
        record_order_status(conn, order_id, S.PROCESSING, f'Switched to cash - {pay_when(conn, order_id)}')
