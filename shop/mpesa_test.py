"""Admin > M-Pesa test: check the Daraja settings and send a KSh 1 prompt to the owner's own phone,
showing Safaricom's exact answer at each step (token, prompt, callback), so "no prompt came" has a reason.

The test prompt's callback carries ?test=1 and its own secret, so it never touches an order.
"""
import base64
import hashlib
import hmac
import re
from datetime import datetime

import requests
from flask import current_app

from shop import payments

# Safaricom's error codes and messages -> what to do about it
_HINTS = [
    (r'Invalid CallBackURL', 'Safaricom refused the callback address. It must be a public https:// link to your shop '
                             '(e.g. https://yourshop.co.ke/mpesa_callback), not localhost or a 192.168.x.x address.'),
    (r'Invalid Access Token|404\.001\.03', 'The access token was refused. Check MPESA_ENV matches the keys: sandbox keys only '
                                           'work with MPESA_ENV=sandbox, live keys only with production.'),
    (r'Wrong credentials|500\.001\.1001|Merchant does not exist', 'The short code and passkey don\'t belong together. In the '
     'sandbox use short code 174379 with the sandbox passkey from the Daraja simulator, and leave MPESA_TILL_NUMBER empty.'),
    (r'Invalid PhoneNumber|PartyA', 'Safaricom didn\'t accept the phone number. Use a Safaricom line like 07XXXXXXXX.'),
    (r'Invalid PartyB|Invalid BusinessShortCode|Invalid Shortcode', 'The short code or till number is wrong for this account. '
     'In the sandbox leave MPESA_TILL_NUMBER empty (174379 is a paybill).'),
    (r'Invalid Amount', 'The amount was refused.'),
    (r'SpikeArrest|rate', 'Too many requests to Safaricom just now. Wait a minute and try again.'),
]


def _hint(text):
    for pattern, hint in _HINTS:
        if re.search(pattern, text or '', re.I):
            return hint
    return ''


def callback_signature():
    return hmac.new(current_app.config['SECRET_KEY'].encode(), b'mpesa-callback:test', hashlib.sha256).hexdigest()


def settings_report():
    """[(level, title, detail)] for each M-Pesa setting. level: ok / warn / fail. Never shows secret values."""
    c = current_app.config
    out = []
    env = c.get('MPESA_ENV', 'sandbox')
    if env in payments.MPESA_BASE_URLS:
        out.append(('ok', f'Mode: {env}', 'Test system - no real money moves.' if env == 'sandbox' else 'Live - real money.'))
    else:
        out.append(('fail', f'MPESA_ENV is {env!r}', "Set it to sandbox or production."))
    for key in ('MPESA_CONSUMER_KEY', 'MPESA_CONSUMER_SECRET', 'MPESA_PASSKEY'):
        filled = (c.get(key) or '').strip() not in payments._MPESA_PLACEHOLDERS
        out.append(('ok' if filled else 'fail', f'{key} is {"filled in" if filled else "missing"}',
                    '' if filled else 'Copy it from your app on developer.safaricom.co.ke into .env.'))
    short = (c.get('MPESA_BUSINESS_SHORT_CODE') or '').strip()
    till = (c.get('MPESA_TILL_NUMBER') or '').strip()
    out.append(('ok' if short else 'fail', f'Short code: {short or "missing"}', ''))
    if env == 'sandbox' and till:
        out.append(('fail', f'MPESA_TILL_NUMBER is set ({till}) in sandbox mode',
                    'The sandbox short code 174379 is a paybill, so a till number makes Safaricom refuse the prompt. '
                    'Leave MPESA_TILL_NUMBER empty until your real till and live keys are in.'))
    elif till:
        out.append(('ok', f'Till (Buy Goods): {till}', 'The short code above must be the store (head office) number.'))
    callback = (c.get('MPESA_CALLBACK_URL') or '').strip()
    if not callback.startswith('https://') or 'yourdomain.com' in callback:
        out.append(('fail', 'Callback address is not a public https:// link',
                    'Safaricom refuses the prompt without one. Put the shop online (or use a tunnel such as ngrok or '
                    'Cloudflare Tunnel) and set MPESA_CALLBACK_URL=https://<your address>/mpesa_callback.'))
    elif re.search(r'//(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)', callback):
        out.append(('fail', 'Callback address is a local address', 'Safaricom can\'t reach your PC; it must be public.'))
    else:
        out.append(('ok', f'Callback: {callback}', ''))
    if not c.get('MPESA_ENABLED', True):
        out.append(('warn', 'MPESA_ENABLED=0', 'Customers won\'t see M-Pesa at checkout even when the test works.'))
    return out


def _safaricom_error(resp):
    try:
        data = resp.json()
    except ValueError:
        return f'HTTP {resp.status_code}: {resp.text[:200]}'
    code = data.get('errorCode') or data.get('ResponseCode') or resp.status_code
    msg = data.get('errorMessage') or data.get('ResponseDescription') or data.get('error_description') or resp.text[:200]
    return f'{code}: {msg}'


def run(phone):
    """Send a KSh 1 test prompt. Returns [(level, step, detail, hint)]."""
    c = current_app.config
    steps = []
    phone = re.sub(r'[\s-]', '', phone or '')
    if phone.startswith('+'):
        phone = phone[1:]
    if phone.startswith('0'):
        phone = '254' + phone[1:]
    if not re.fullmatch(r'254[17]\d{8}', phone):
        return [('fail', 'Phone number', 'Use a Safaricom number like 07XXXXXXXX.', '')]
    try:
        base = payments.mpesa_base_url()
    except ValueError as e:
        return [('fail', 'Mode', str(e), '')]

    # 1. access token (checks the consumer key + secret)
    try:
        r = requests.get(f'{base}/oauth/v1/generate?grant_type=client_credentials',
                         auth=(c['MPESA_CONSUMER_KEY'], c['MPESA_CONSUMER_SECRET']), timeout=(5, 20))
    except requests.RequestException as e:
        return [('fail', '1. Connect to Safaricom', f'Could not reach {base}: {type(e).__name__}',
                 'Check the computer\'s internet connection.')]
    if r.status_code != 200 or 'access_token' not in (r.text or ''):
        return [('fail', '1. Consumer key and secret', _safaricom_error(r),
                 'Safaricom refused the key/secret. Copy them again from your app on developer.safaricom.co.ke '
                 '(no spaces), and check MPESA_ENV matches them (sandbox or production).')]
    token = r.json()['access_token']
    steps.append(('ok', '1. Consumer key and secret', 'Safaricom accepted them.', ''))

    # 2. the prompt itself (checks short code, passkey, till, callback, phone)
    timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
    short = c['MPESA_BUSINESS_SHORT_CODE']
    till = c.get('MPESA_TILL_NUMBER')
    payload = {
        'BusinessShortCode': short,
        'Password': base64.b64encode((short + c['MPESA_PASSKEY'] + timestamp).encode()).decode(),
        'Timestamp': timestamp,
        'TransactionType': 'CustomerBuyGoodsOnline' if till else 'CustomerPayBillOnline',
        'Amount': 1,
        'PartyA': phone, 'PartyB': till or short, 'PhoneNumber': phone,
        'CallBackURL': c['MPESA_CALLBACK_URL'] + f'?test=1&sig={callback_signature()}',
        'AccountReference': 'TEST', 'TransactionDesc': 'Shop M-Pesa test',
    }
    try:
        r = requests.post(f'{base}/mpesa/stkpush/v1/processrequest', json=payload,
                          headers={'Authorization': f'Bearer {token}'}, timeout=(5, 20))
    except requests.RequestException as e:
        return steps + [('fail', '2. Send the prompt', f'No answer from Safaricom: {type(e).__name__}', 'Try again in a minute.')]
    data = {}
    try:
        data = r.json()
    except ValueError:
        pass
    if r.status_code == 200 and str(data.get('ResponseCode')) == '0':
        steps.append(('ok', '2. Send the prompt', f'Safaricom accepted it: "{data.get("CustomerMessage") or "Success"}".',
                      'The prompt should reach the phone within about 30 seconds. In the sandbox it sometimes never '
                      'arrives even when accepted - that is Safaricom\'s test system, not your shop.'))
        steps.append(('warn', '3. Safaricom reports back (callback)', 'Waiting - refresh this page after answering the prompt.', ''))
    else:
        err = _safaricom_error(r)
        steps.append(('fail', '2. Send the prompt', err, _hint(err)))
    return steps
