"""Confirming a customer's phone number with a 6-digit SMS code.

Invite credit is only given to accounts with a confirmed number, and a number can be confirmed on
one account only, so one person can't collect invite credit again and again with new email
addresses. Only a keyed hash of the code goes into the (readable) session cookie."""
import hashlib
import hmac
import secrets
import time

from flask import current_app, session

from shop.notifications import send_sms, sms_enabled, to_international
from shop.security import clear_rate_events, rate_limited, record_rate_event

SESSION_KEY = 'phone_check'
CODE_SECONDS = 10 * 60
MAX_WRONG = 5                 # wrong codes per account per 15 minutes
MAX_TEXTS_PER_NUMBER = 6      # code texts to one number per day, from any account (nobody can fill a stranger's phone)
MAX_TEXTS_PER_DAY = 4         # code texts per account per day


class PhoneCheckError(Exception):
    """A problem with a message that is safe to show the customer."""


def available():
    """Codes go out by SMS; without SMS set up a number can't be confirmed (except while testing locally)."""
    return sms_enabled() or current_app.debug or current_app.testing


def verified_phone(conn, user_id):
    row = conn.execute('SELECT phone_verified FROM users WHERE id = ?', (user_id,)).fetchone()
    return row['phone_verified'] if row else None


def _mac(user_id, phone, code, expires):
    key = current_app.config['SECRET_KEY'].encode()
    return hmac.new(key, f'phone:{user_id}:{phone}:{code}:{expires}'.encode(), hashlib.sha256).hexdigest()


def send_code(conn, user_id, phone):
    """Text a code to `phone` (already checked to be a Kenyan mobile number)."""
    number = to_international(phone)
    taken = conn.execute('SELECT 1 FROM users WHERE phone_verified = ? AND id <> ?', (number, user_id)).fetchone()
    if taken:
        raise PhoneCheckError('That number is already confirmed on another account.')
    if rate_limited('phone_code_sms', str(user_id), MAX_TEXTS_PER_DAY, 24 * 60):
        raise PhoneCheckError('We have sent several codes today. Please try again tomorrow.')
    if rate_limited('phone_code_number', number, MAX_TEXTS_PER_NUMBER, 24 * 60):
        raise PhoneCheckError('We have sent several codes to that number today. Please try again tomorrow.')
    record_rate_event('phone_code_sms', str(user_id))
    record_rate_event('phone_code_number', number)
    code = f'{secrets.randbelow(1_000_000):06d}'
    expires = int(time.time()) + CODE_SECONDS
    session[SESSION_KEY] = {'uid': user_id, 'phone': number, 'exp': expires, 'mac': _mac(user_id, number, code, expires)}
    sent = send_sms(number, f'Your {current_app.config.get("SITE_NAME", "shop")} code is {code}. It works for 10 minutes.')
    if not sent and (current_app.debug or current_app.testing):
        current_app.logger.warning(f'DEBUG MODE: phone code for {number} is {code}')
        if current_app.testing:
            current_app.extensions['last_phone_code'] = code      # read by tests
    elif not sent:
        session.pop(SESSION_KEY, None)
        raise PhoneCheckError("We couldn't send the text just now. Please try again in a few minutes.")
    return number


def pending(user_id):
    p = session.get(SESSION_KEY)
    if not p or p.get('uid') != user_id or time.time() > p['exp']:
        return None
    return p


def confirm(conn, user_id, code):
    """Check the code; on success the number is saved as confirmed. Returns the number."""
    p = pending(user_id)
    if not p:
        raise PhoneCheckError('That code has expired. Please ask for a new one.')
    key = f'user:{user_id}'
    if rate_limited('phone_code_fail', key, MAX_WRONG, 15):
        session.pop(SESSION_KEY, None)
        raise PhoneCheckError('Too many wrong codes. Please wait 15 minutes and ask for a new one.')
    if not hmac.compare_digest(p['mac'], _mac(user_id, p['phone'], (code or '').strip(), p['exp'])):
        record_rate_event('phone_code_fail', key)
        raise PhoneCheckError('That code is not right. Check the text and try again.')
    if conn.execute('SELECT 1 FROM users WHERE phone_verified = ? AND id <> ?', (p['phone'], user_id)).fetchone():
        raise PhoneCheckError('That number is already confirmed on another account.')
    clear_rate_events('phone_code_fail', key)       # own connection: before this one starts writing
    conn.execute('UPDATE users SET phone_verified = ?, phone_verified_at = CURRENT_TIMESTAMP, phone = COALESCE(phone, ?) WHERE id = ?',
                 (p['phone'], '0' + p['phone'][4:], user_id))
    session.pop(SESSION_KEY, None)
    return p['phone']
