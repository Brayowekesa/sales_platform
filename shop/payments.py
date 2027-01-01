"""Orders and payments: M-Pesa, stock, order status."""
import secrets
import base64
import hashlib
import hmac
import re
from datetime import datetime
import requests
from flask import current_app
from shop import statuses as S
from shop.db import DatabaseError, get_db_connection


ALLOWED_PAYMENT_METHODS = ('Cash on Delivery', 'Lipa na M-Pesa')
WALLET_PAYMENT = 'Wallet'          # set by checkout when the wallet pays the whole order (never chosen directly)

# Placeholder values from config.py / .env.example - not a real Daraja setup
_MPESA_PLACEHOLDERS = ('', 'your_consumer_key', 'your_consumer_secret', 'your_mpesa_passkey')


def mpesa_enabled():
    """True when online M-Pesa (STK push) is set up: all Daraja details filled in and a real callback URL.
    Until then checkout offers Cash on Delivery / pickup only (customers can still pay the rider by M-Pesa)."""
    c = current_app.config
    if not c.get('MPESA_ENABLED', True):
        return False
    values = [c.get('MPESA_CONSUMER_KEY'), c.get('MPESA_CONSUMER_SECRET'), c.get('MPESA_PASSKEY'), c.get('MPESA_BUSINESS_SHORT_CODE')]
    if any((v or '').strip() in _MPESA_PLACEHOLDERS for v in values):
        return False
    callback = (c.get('MPESA_CALLBACK_URL') or '').strip()
    return callback.startswith('https://') and 'yourdomain.com' not in callback


def payment_methods():
    """Payment methods customers can choose right now."""
    return ALLOWED_PAYMENT_METHODS if mpesa_enabled() else ('Cash on Delivery',)


STOCK_RELEASED_STATUSES = S.STOCK_RELEASED


class CheckoutError(Exception):
    """A checkout problem with a message that is safe to show the customer."""


def mpesa_callback_signature(order_id):
    """Secret per-order token added to the M-Pesa callback URL, so only Safaricom (who received
    the URL from us) can report a payment for this order."""
    return hmac.new(current_app.config['SECRET_KEY'].encode(), f"mpesa-callback:{order_id}".encode(), hashlib.sha256).hexdigest()


ORDER_STEPS_DELIVERY = ['Order placed', 'Confirmed', 'On the way', 'Delivered']


ORDER_STEPS_PICKUP = ['Order placed', 'Confirmed', 'Ready for pickup', 'Collected']


STATUS_STEP = {S.PENDING: 0, S.PENDING_PAYMENT: 0, S.PROCESSING: 1, S.PAID: 1, S.SHIPPED: 2, S.DELIVERED: 3}


def order_progress(order):
    """Steps for the order tracker, and how far along the order is (None if cancelled/failed)."""
    steps = ORDER_STEPS_PICKUP if order.get('delivery_method') == 'pickup' else ORDER_STEPS_DELIVERY
    return {'steps': steps, 'current': STATUS_STEP.get(order.get('status'))}


def record_order_status(conn, order_id, status, note=None):
    """Add a step to the order's timeline (shown on the customer's order page)."""
    conn.execute('INSERT INTO order_status_history (order_id, status, note) VALUES (?, ?, ?)', (order_id, status, note))
    if status == S.DELIVERED:
        from shop.order_money import mark_paid
        from shop.team import on_delivered
        on_delivered(conn, order_id)              # money taken at the door is with the rider until they hand it in
        mark_paid(conn, order_id)                 # cash on delivery: the money came in at the door
        from shop.referrals import reward_on_delivery
        reward_on_delivery(conn, order_id)        # an invited friend's first order: the inviter earns their credit


def release_order_stock(conn, order_id):
    """Put an order's items back into stock (order cancelled or payment failed).

    Safe to call twice (double-click, M-Pesa retry): the stock_released flag makes only the first call count.
    """
    if conn.execute('UPDATE orders SET stock_released = 1 WHERE id = ? AND COALESCE(stock_released, 0) = 0', (order_id,)).rowcount == 0:
        return
    from shop.variants import put_back_stock
    for item in conn.execute('SELECT product_id, variant_id, quantity FROM order_items WHERE order_id = ?', (order_id,)).fetchall():
        put_back_stock(conn, item['product_id'], item['variant_id'], item['quantity'])   # back to the right size/colour
    from shop.promos import give_back_use
    from shop.referrals import give_back
    give_back_use(conn, order_id)                 # a promo code use comes back too
    give_back(conn, order_id)                     # and any store credit it used
    from shop import wallet
    wallet.give_back(conn, order_id)              # and the customer's wallet money
    from shop.order_money import on_released
    on_released(conn, order_id)                   # M-Pesa/cash already received is now owed back (refund due)


def reserve_order_stock(conn, order_id):
    """Take an order's items out of stock again (e.g. a cancelled order is reopened).
    Raises CheckoutError if there isn't enough stock left."""
    if conn.execute('UPDATE orders SET stock_released = 0 WHERE id = ? AND stock_released = 1', (order_id,)).rowcount == 0:
        return                                    # stock is already taken for this order
    from shop.order_money import on_reserved
    on_reserved(conn, order_id)                   # refuses if the payment was already refunded
    from shop.promos import retake_use
    from shop.referrals import take_again
    retake_use(conn, order_id)
    take_again(conn, order_id)
    from shop import wallet
    wallet.take_again(conn, order_id)             # raises CheckoutError if the wallet no longer has it
    from shop.variants import take_stock
    items = conn.execute('''SELECT oi.product_id, oi.variant_id, oi.variant_label, oi.quantity, p.name FROM order_items oi
                            JOIN products p ON p.id = oi.product_id
                            WHERE oi.order_id = ? ORDER BY oi.id''', (order_id,)).fetchall()
    for item in items:
        if not take_stock(conn, item['product_id'], item['variant_id'], item['quantity']):
            what = f"{item['name']} ({item['variant_label']})" if item['variant_label'] else item['name']
            raise CheckoutError(f"Not enough stock of {what} to reopen this order.")


MPESA_BASE_URLS = {
    'sandbox': 'https://sandbox.safaricom.co.ke',     # Safaricom's test system: no real money
    'production': 'https://api.safaricom.co.ke',      # live: needs Daraja "Go Live" credentials
}


def mpesa_base_url():
    """Daraja address for MPESA_ENV. An unknown value is an error, so a typo never silently means 'test mode'."""
    env = current_app.config.get('MPESA_ENV', 'sandbox')
    if env not in MPESA_BASE_URLS:
        raise ValueError(f"MPESA_ENV must be 'sandbox' or 'production', not {env!r}")
    return MPESA_BASE_URLS[env]


def _account_reference(order_id):
    """The order's customer reference (ESA-7KQ4M2) for the M-Pesa prompt; ORDER-<id> for older orders."""
    try:
        with get_db_connection() as conn:
            row = conn.execute('SELECT ref FROM orders WHERE id = ?', (order_id,)).fetchone()
        return (row and row['ref']) or f'ORDER-{order_id}'
    except DatabaseError:
        return f'ORDER-{order_id}'


def booking_callback_signature(booking_id):
    """Like mpesa_callback_signature, for a service booking's prompt (shop/booking_payments.py)."""
    return hmac.new(current_app.config['SECRET_KEY'].encode(), f"mpesa-callback:booking:{booking_id}".encode(), hashlib.sha256).hexdigest()


def lipa_na_mpesa_stk_push(amount, phone_number, order_id_ref, booking_id=None):
    """Initiates an STK Push request to M-Pesa. With booking_id the prompt is for a service booking
    (deposit, call-out fee or what's left after the job): the callback and the reference name the booking."""
    try:
        amount = int(round(amount)) # M-Pesa requires an integer amount
        phone_number = str(phone_number)
        if phone_number.startswith('0'):
            phone_number = '254' + phone_number[1:]
        elif phone_number.startswith('+'):
            phone_number = phone_number[1:]

        if booking_id:
            from shop.services import booking_no
            account_ref = booking_no(booking_id)
            callback = current_app.config['MPESA_CALLBACK_URL'] + f"?booking_id={booking_id}&sig={booking_callback_signature(booking_id)}"
        else:
            account_ref = _account_reference(order_id_ref)
            callback = current_app.config['MPESA_CALLBACK_URL'] + f"?order_id={order_id_ref}&sig={mpesa_callback_signature(order_id_ref)}"   # order id + secret token

        # 1. Get Access Token
        base_url = mpesa_base_url()
        auth_url = f'{base_url}/oauth/v1/generate?grant_type=client_credentials'
        auth_response = requests.get(auth_url, auth=(current_app.config['MPESA_CONSUMER_KEY'], current_app.config['MPESA_CONSUMER_SECRET']), timeout=(5, 20))
        auth_response.raise_for_status() # Raise HTTPError for bad responses (4XX or 5XX)
        access_token = auth_response.json()['access_token']

        # 2. Prepare STK Push Request
        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        password_string = current_app.config['MPESA_BUSINESS_SHORT_CODE'] + current_app.config['MPESA_PASSKEY'] + timestamp
        password = base64.b64encode(password_string.encode()).decode()

        stk_push_url = f'{base_url}/mpesa/stkpush/v1/processrequest'
        headers = {'Authorization': f'Bearer {access_token}'}
        # Paybill: money goes to the shortcode itself. Till (Buy Goods): BusinessShortCode is the store
        # number (it signs the request with the passkey) and the money goes to the till number.
        till = current_app.config.get('MPESA_TILL_NUMBER')
        payload = {
            "BusinessShortCode": current_app.config['MPESA_BUSINESS_SHORT_CODE'],
            "Password": password,
            "Timestamp": timestamp,
            "TransactionType": "CustomerBuyGoodsOnline" if till else "CustomerPayBillOnline",
            "Amount": amount,
            "PartyA": phone_number, # Customer's phone number
            "PartyB": till or current_app.config['MPESA_BUSINESS_SHORT_CODE'], # who receives the money
            "PhoneNumber": phone_number, # Customer's phone number again
            "CallBackURL": callback,
            "AccountReference": account_ref,      # what the customer sees on the M-Pesa prompt and message
            "TransactionDesc": f"Payment for {'booking' if booking_id else 'order'} {account_ref}"
        }

        response = requests.post(stk_push_url, json=payload, headers=headers, timeout=(5, 20))
        response.raise_for_status()
        # (No log_activity here: checkout calls this while its database transaction is open)
        current_app.logger.info(f"M-Pesa STK Push initiated for {account_ref}: ResponseCode {response.json().get('ResponseCode')}")
        return response.json() # Contains CheckoutRequestID, ResponseCode, etc.

    except requests.exceptions.RequestException as e:
        current_app.logger.error(f"M-Pesa RequestException: {e} - Response: {e.response.text if e.response is not None else 'No response'}")  # a 4xx Response is falsy, so test for None
        return {"ResponseCode": "1", "ResponseDescription": "M-Pesa is not reachable right now. Please try again or choose Cash on Delivery."}
    except Exception as e:
        current_app.logger.exception(f"M-Pesa general error: {e}")
        return {"ResponseCode": "1", "ResponseDescription": "M-Pesa is not reachable right now. Please try again or choose Cash on Delivery."}


PIN_MAX_ATTEMPTS = 5          # per order, per 15 minutes
def _mpesa_token_and_password():
    base_url = mpesa_base_url()
    auth = requests.get(f'{base_url}/oauth/v1/generate?grant_type=client_credentials',
                        auth=(current_app.config['MPESA_CONSUMER_KEY'], current_app.config['MPESA_CONSUMER_SECRET']), timeout=(5, 20))
    auth.raise_for_status()
    timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
    password = base64.b64encode((current_app.config['MPESA_BUSINESS_SHORT_CODE'] + current_app.config['MPESA_PASSKEY']
                                 + timestamp).encode()).decode()
    return base_url, auth.json()['access_token'], password, timestamp


def lipa_na_mpesa_query(checkout_request_id):
    """Ask Safaricom what happened to a prompt (STK Push Query), for when the callback never came.
    Returns {'result_code': int, 'result_desc': str}, or None while the customer hasn't answered yet
    or Safaricom can't be reached (ask again later)."""
    try:
        base_url, token, password, timestamp = _mpesa_token_and_password()
        r = requests.post(f'{base_url}/mpesa/stkpushquery/v1/query', headers={'Authorization': f'Bearer {token}'}, timeout=(5, 20),
                          json={'BusinessShortCode': current_app.config['MPESA_BUSINESS_SHORT_CODE'], 'Password': password,
                                'Timestamp': timestamp, 'CheckoutRequestID': checkout_request_id})
        data = r.json() if r.content else {}
    except Exception as e:
        current_app.logger.exception(f'M-Pesa query for {checkout_request_id} failed: {e}')
        return None
    if 'ResultCode' not in data:          # e.g. errorCode 500.001.1001 "The transaction is being processed"
        return None
    try:
        return {'result_code': int(data['ResultCode']), 'result_desc': data.get('ResultDesc') or ''}
    except (TypeError, ValueError):
        return None


PIN_LIFETIME_ATTEMPTS = 10    # per PIN; after that the PIN is locked and staff must confirm with a reason


def confirm_delivery_with_pin(order_id, pin, who, paid_by=None):
    """Mark an order Delivered if `pin` is its delivery PIN. Returns (ok, message).
    `paid_by`: what the rider says about money they had to collect ('cash', or 'shop' for paid straight to the shop)."""
    from shop.db import get_db_connection
    from shop.notifications import notify_order_event
    from shop.security import log_activity, rate_limited, record_rate_event
    key = f'order:{order_id}'
    if rate_limited('pin_fail', key, PIN_MAX_ATTEMPTS, 15):
        return False, 'Too many wrong PINs. Wait 15 minutes, or call the customer.'
    pin = re.sub(r'[^0-9]', '', pin or '')
    if len(pin) != 4:
        return False, 'Enter the 4 numbers of the PIN.'          # a slip of the finger is not a wrong guess
    with get_db_connection() as conn:
        order = conn.execute('SELECT status, delivery_pin FROM orders WHERE id = ?', (order_id,)).fetchone()
        if not order:
            return False, 'Order not found.'
        if order['status'] == 'Delivered':
            return True, 'This order is already marked delivered.'
        if order['status'] != 'Shipped' or not order['delivery_pin']:
            return False, 'This order is not out for delivery yet.'
        # Count the try first, in one step, so many requests at once can't get extra guesses
        if conn.execute('UPDATE orders SET pin_attempts = COALESCE(pin_attempts, 0) + 1 WHERE id = ? AND COALESCE(pin_attempts, 0) < ?',
                        (order_id, PIN_LIFETIME_ATTEMPTS)).rowcount == 0:
            return False, 'This PIN is locked after too many wrong tries. Call the shop - staff will confirm the delivery.'
        conn.commit()
        if not secrets.compare_digest(pin, order['delivery_pin']):
            record_rate_event('pin_fail', key)
            log_activity('Wrong delivery PIN', details=f'Order ID: {order_id}, by {who}')
            return False, "That PIN is not right. Ask the customer to check our message or their order page."
        # Only one confirmation wins, even if two people press at the same moment
        cur = conn.execute("UPDATE orders SET status = 'Delivered', delivered_with_pin = 1, rider_paid_by = ? WHERE id = ? AND status = 'Shipped'",
                           (paid_by, order_id))
        if cur.rowcount == 0:
            return True, 'This order is already marked delivered.'
        record_order_status(conn, order_id, 'Delivered',
                            "Confirmed with the customer's PIN" + (' by the rider' if who == 'rider' else ' by our staff'))
        conn.execute('UPDATE orders SET pin_attempts = 0 WHERE id = ?', (order_id,))
    log_activity('Delivery confirmed with PIN', details=f'Order ID: {order_id}, by {who}')
    notify_order_event(order_id, 'status')
    return True, 'Delivered - confirmed with the customer\'s PIN. Thank you!'
