"""Go-live check: is this shop set up safely for real customers?

`flask --app app preflight` on the server, and Admin > Launch check. Each check gives
('ok' | 'warn' | 'fail', title, what to do). 'fail' means: don't open to customers yet.
"""
from flask import current_app
from werkzeug.security import check_password_hash

from shop.db import get_db_connection

# Passwords people actually use for a first admin; a live admin must not have one of these
WEAK_PASSWORDS = ('admin', 'adminpass', 'admin123', 'password', 'password1', 'pass1234', '12345678', '123456',
                  'qwerty', 'changeme', 'letmein', 'esashop', 'shop1234', 'kenya254')
PLACEHOLDER_SECRETS = ('dev', 'secret', 'changeme', 'change-me', 'your_secret_key', 'shotkey')


def _check(level, title, fix=''):
    return {'level': level, 'title': title, 'fix': fix}


def run_checks():
    c = current_app.config
    out = []

    # --- secrets and HTTPS
    key = c.get('SECRET_KEY') or ''
    if len(key) < 32 or key.lower() in PLACEHOLDER_SECRETS or 'not-for-production' in key:
        out.append(_check('fail', 'FLASK_SECRET_KEY is missing, short or a sample value',
                          'Set a long random value in .env: python3 -c "import secrets; print(secrets.token_hex(32))". '
                          'Set it once and never change it.'))
    else:
        out.append(_check('ok', 'Secret key is long and random-looking'))
    if c.get('DEBUG'):
        out.append(_check('fail', 'Debug mode is on', 'Set FLASK_DEBUG=0. Debug mode shows code to visitors when something breaks.'))
    else:
        out.append(_check('ok', 'Debug mode is off'))
    if not c.get('SESSION_COOKIE_SECURE'):
        out.append(_check('fail', 'Login cookies can be sent without HTTPS', 'Set SESSION_COOKIE_SECURE=1 (Docker sets it).'))
    else:
        out.append(_check('ok', 'Login cookies only travel over HTTPS'))
    url = (c.get('PUBLIC_URL') or '').rstrip('/')
    if not url.startswith('https://') or 'example' in url or 'localhost' in url or '127.0.0.1' in url:
        out.append(_check('fail', 'PUBLIC_URL is not your https:// address',
                          'Docker sets it from DOMAIN in .env; links in emails, SMS and receipts use it.'))
    else:
        out.append(_check('ok', f'Links in messages point to {url}'))

    # --- database
    if not c.get('DATABASE_URL'):
        out.append(_check('warn', 'Using the SQLite file, not PostgreSQL',
                          'Fine for testing; the Docker setup uses PostgreSQL. See docs/OPERATIONS.md section 5 to move.'))
    else:
        out.append(_check('ok', 'Database is PostgreSQL'))

    # --- admins
    with get_db_connection() as conn:
        admins = [dict(r) for r in conn.execute(
            'SELECT username, password_hash, totp_enabled FROM users WHERE is_admin = 1').fetchall()]
        products = conn.execute('SELECT COUNT(*) FROM products').fetchone()[0]
        no_photo = conn.execute("SELECT COUNT(*) FROM products WHERE image IS NULL OR image = ''").fetchone()[0]
        zones = conn.execute('SELECT COUNT(*) FROM delivery_zones WHERE is_active = 1').fetchone()[0]
    if not admins:
        out.append(_check('fail', 'There is no admin account', 'Run: flask --app app create-admin'))
    weak = [a['username'] for a in admins
            if a['password_hash'] and any(check_password_hash(a['password_hash'], p) for p in WEAK_PASSWORDS + (a['username'],))]
    if weak:
        out.append(_check('fail', 'Admin with an easy-to-guess password: ' + ', '.join(weak),
                          'Set a new password of at least 12 characters: "Forgot password?" on the login page, or Admin > Members > Reset password.'))
    elif admins:
        out.append(_check('ok', 'No admin uses a common password'))
    no_2fa = [a['username'] for a in admins if not a['totp_enabled']]
    if not c.get('REQUIRE_ADMIN_2FA'):
        out.append(_check('fail', 'Admins are not required to use two-step login', 'Set REQUIRE_ADMIN_2FA=1 (Docker sets it).'))
    elif no_2fa:
        out.append(_check('warn', 'Admins who still have to set up two-step login: ' + ', '.join(no_2fa),
                          'They will be asked at their next login. Save the recovery codes somewhere safe.'))
    else:
        out.append(_check('ok', 'Every admin uses two-step login'))

    # --- messages to customers
    from shop.notifications import mail_configured, sms_enabled
    if not mail_configured():
        out.append(_check('fail', 'Email is not set up',
                          'Set MAIL_USERNAME, MAIL_APP_PASSWORD and MAIL_DEFAULT_SENDER. New customers must confirm '
                          'their email, and receipts and password resets go by email.'))
    else:
        out.append(_check('ok', f"Email sends from {c.get('MAIL_DEFAULT_SENDER')}"))
    import os
    if os.environ.get('AT_USERNAME', '').lower() == 'sandbox':
        out.append(_check('fail', "SMS uses Africa's Talking test system (sandbox)",
                          'Real customers will not get texts. Use your live AT_USERNAME and AT_API_KEY.'))
    elif not sms_enabled():
        out.append(_check('warn', 'SMS is not set up', "Optional: Africa's Talking (AT_USERNAME, AT_API_KEY) for order texts and delivery PINs. "
                          "Invite credit also needs it: invited friends confirm their phone number by SMS code."))
    else:
        out.append(_check('ok', 'SMS is set up'))

    # --- payments
    from shop.payments import mpesa_enabled
    mpesa_env = str(c.get('MPESA_ENV') or 'sandbox').strip().lower()
    if mpesa_env not in ('sandbox', 'production'):
        out.append(_check('fail', f'MPESA_ENV is "{mpesa_env}"', "Set MPESA_ENV=sandbox (testing) or MPESA_ENV=production (real money)."))
    elif mpesa_enabled():
        if mpesa_env != 'production' or str(c.get('MPESA_BUSINESS_SHORT_CODE')) == '174379':
            out.append(_check('fail', 'M-Pesa is on in TEST mode (MPESA_ENV=sandbox or the test shortcode 174379)',
                              'Customers would "pay" but no money arrives. When Safaricom approves your paybill/till and '
                              'Daraja Go Live: MPESA_ENV=production with your live keys, shortcode and passkey. '
                              'Until then set MPESA_ENABLED=0.'))
        else:
            out.append(_check('ok', 'M-Pesa online payment is on (live)'))
        # Safaricom reports payments to MPESA_CALLBACK_URL: on another address (a test tunnel, an old domain)
        # customers pay but their orders stay "waiting for payment"
        from urllib.parse import urlsplit
        callback = urlsplit((c.get('MPESA_CALLBACK_URL') or '').strip())
        if url.startswith('https://') and (callback.netloc.lower() != urlsplit(url).netloc.lower()
                                           or callback.path.rstrip('/') != '/mpesa_callback'):
            out.append(_check('fail', 'MPESA_CALLBACK_URL is not this shop\'s payment address',
                              f'Set MPESA_CALLBACK_URL={url}/mpesa_callback, then restart (docker compose up -d).'))
    else:
        out.append(_check('warn', 'M-Pesa online payment is off',
                          'Customers can only pay on delivery or pickup. Fine until your till is ready.'))

    # --- the shop itself
    from shop.helpers import get_shop_settings
    shop = get_shop_settings()
    missing = [label for key, label in (('phone', 'phone number'), ('whatsapp', 'WhatsApp'), ('email', 'support email'),
                                         ('address', 'shop address')) if not shop.get(key)]
    if missing:
        out.append(_check('fail', 'Shop contact details missing: ' + ', '.join(missing),
                          'Admin > Shop settings. Customers need a way to reach you before paying.'))
    else:
        out.append(_check('ok', 'Shop contact details are filled in'))
    out.append(_alerts_check(shop))
    if not zones:
        out.append(_check('fail', 'No delivery areas switched on', 'Admin > Delivery.'))
    else:
        out.append(_check('ok', f'{zones} delivery option(s) on'))
    if not products:
        out.append(_check('fail', 'No products yet', 'Admin > Products > Add product, or import from Excel.'))
    elif no_photo:
        out.append(_check('warn', f'{no_photo} product(s) without a photo', 'Products with photos sell much better.'))
    else:
        out.append(_check('ok', f'{products} product(s), all with photos'))

    # --- safety net
    from shop.backups import status as backup_status
    b = backup_status()
    level = {'ok': 'ok', 'warn': 'warn', 'bad': 'fail', 'none': 'fail'}[b['level']]
    out.append(_check(level, 'Backups: ' + b['text'], '' if level == 'ok' else 'docs/OPERATIONS.md section 4.'))
    if not c.get('SENTRY_DSN'):
        out.append(_check('warn', 'No error reports (SENTRY_DSN)', 'Optional: free sentry.io account, or check `docker compose logs web` often.'))
    else:
        out.append(_check('ok', 'Error reports go to Sentry'))
    return out


def summary(checks):
    fails = sum(1 for x in checks if x['level'] == 'fail')
    warns = sum(1 for x in checks if x['level'] == 'warn')
    return fails, warns


def _alerts_check(shop):
    """Green only when an alert can really reach someone: a saved phone needs SMS or WhatsApp to be
    connected on the server, and a saved email needs the shop's email sending to work."""
    from shop import alerts
    ch = alerts.channels(shop)
    working = [label for key, label in (('sms', 'SMS'), ('whatsapp', 'WhatsApp'), ('email', 'email')) if ch[key]]
    if working:
        return _check('ok', 'Staff get order and problem alerts by ' + ' and '.join(working))
    has_phones, has_email = bool(alerts.phones(shop)), bool(shop.get('alert_email'))
    if not (has_phones or has_email):
        return _check('warn', 'Nobody gets new-order and problem alerts',
                      'Admin > Shop settings > Order alerts: add staff phones or an email.')
    why = []
    if has_phones:
        why.append("staff phones are saved, but SMS and WhatsApp aren't connected, so the phones get nothing")
    if has_email:
        why.append("the alert email is saved, but the shop can't send email yet")
    return _check('warn', 'Order alerts are set up but none can be sent yet',
                  _sentence('; '.join(why)) + '. Your developer connects SMS (Africa\'s Talking), WhatsApp '
                  'or the shop email on the server' + ('' if has_email else '; or add an alert email in Shop settings once email works') + '.')


def _sentence(text):
    return text[:1].upper() + text[1:]
