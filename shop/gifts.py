"""Tuma kwa Mama: orders sent to someone else (family, friends).

For a gift order the order's contact_name/contact_phone are the RECIPIENT (the rider calls them and
they get the delivery PIN); sender_name/sender_phone are the buyer. The recipient gets SMS updates
without prices (except the amount to pay, for cash on delivery) and a tracking link that needs no account.
"""
import re

from itsdangerous import BadSignature, SignatureExpired

from shop.extensions import token_serializer
from shop.helpers import SITE_NAME, public_url

GIFT_LINK_DAYS = 60
GIFT_MESSAGE_MAX = 160
GIFT_ORDERS_PER_DAY = 3          # per customer: stops the shop's SMS being used to spam strangers

# Links and phone numbers are not allowed in gift messages (they go out in our SMS, under our name)
_LINK_OR_NUMBER = re.compile(r'(https?:|www\.|\w\.\w{2,}/|\b[\w-]+\.(com|co|ke|net|org|io|ly|me|info|biz|xyz|link|app)\b|\d[\d\s().-]{5,}\d)', re.I)


def gift_message_problem(message):
    """Why a gift message isn't allowed, or None if it's fine."""
    if message and _LINK_OR_NUMBER.search(message):
        return 'Please keep the message to words only - no links or phone numbers.'
    return None


def gift_token(order_id):
    return token_serializer().dumps({'o': order_id}, salt='gift-track')


def order_from_gift_token(token):
    try:
        data = token_serializer().loads(token, salt='gift-track', max_age=GIFT_LINK_DAYS * 86400)
        return int(data['o'])
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        return None


def first_name(name):
    """First name, letters only (it goes into an SMS to someone else)."""
    for word in (name or '').split():
        if re.fullmatch(r"[A-Za-z\u00C0-\u024F'-]{1,20}", word):
            return word
    return 'Someone'


def _ksh(amount):
    amount = float(amount or 0)
    return f"KSh {amount:,.0f}" if amount == int(amount) else f"KSh {amount:,.2f}"


def recipient_sms(order, event):
    """SMS for the gift's recipient, or None if they don't need one for this event.

    `order` is a dict of the orders row. `event` is 'placed', 'status' or 'resend'.
    """
    if not order.get('is_gift'):
        return None
    status = order.get('status')
    sender = first_name(order.get('sender_name'))
    pickup = order.get('delivery_method') == 'pickup'
    pin = order.get('delivery_pin')
    oid = order['id']

    if status == 'Shipped' and pin and event in ('status', 'resend'):
        if pickup:
            return (f"{SITE_NAME}: Your parcel from {sender} is ready to collect at {order.get('delivery_zone')}. "
                    f"Show pickup code {pin} at the counter. (Order #{oid})")
        return (f"{SITE_NAME}: Your parcel from {sender} is on the way. Give the rider PIN {pin} only after "
                f"you have the parcel. (Order #{oid})")
    if status == 'Delivered' and event == 'status':
        return f"{SITE_NAME}: Your parcel from {sender} has been {'collected' if pickup else 'delivered'}. Enjoy!"
    if status in ('Cancelled', 'Payment Failed') and event == 'status' and order.get('gift_notified_at'):
        return f"{SITE_NAME}: Sorry, the parcel {sender} sent you (order #{oid}) was cancelled. {sender} has been told."
    # "a parcel is coming": once the order is confirmed (cash on delivery, or M-Pesa paid)
    if status in ('Processing', 'Paid') and (event == 'resend' or not order.get('gift_notified_at')):
        text = f"{SITE_NAME}: {sender} has sent you a parcel! (Order #{oid})"
        if order.get('gift_message'):
            text += f' "{order["gift_message"]}"'
        text += (f" Collect it at {order.get('delivery_zone')} - we'll SMS you a code when it's ready."
                 if pickup else " We'll call you to deliver it.")
        if order.get('payment_method') == 'Cash on Delivery' and (order.get('payment_status') or 'unpaid') == 'unpaid':
            text += f" Please have {_ksh(order.get('total_amount'))} ready to pay {'at pickup' if pickup else 'on delivery'}."
        text += f" Track: {public_url('orders.gift_tracking', token=gift_token(oid))}"
        return text
    return None
