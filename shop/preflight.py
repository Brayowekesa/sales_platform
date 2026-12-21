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


def _check(level, title, fix='', dev='', link=None):
    """title and fix in plain words for the shop's staff. dev: the technical part for the developer
    (server settings, commands); when it is set, the page says "Your developer fixes this".
    link: (label, admin endpoint) when staff can fix it themselves on that page."""
    return {'level': level, 'title': title, 'fix': fix, 'dev': dev, 'link': link}


def run_checks():
    c = current_app.config
    out = []

    # --- secrets and HTTPS
    key = c.get('SECRET_KEY') or ''
    if len(key) < 32 or key.lower() in PLACEHOLDER_SECRETS or 'not-for-production' in key:
        out.append(_check('fail', "The shop's login security key is missing or weak",
                          'Without a strong key, someone could fake a staff login.',
                          'FLASK_SECRET_KEY is missing, short or a sample value. Set a long random value in .env: '
                          'python3 -c "import secrets; print(secrets.token_hex(32))". Set it once and never change it.'))
    else:
        out.append(_check('ok', "The shop's login security key is strong"))
    if c.get('DEBUG'):
        out.append(_check('fail', 'Debug mode is on', 'Visitors would see program code when something breaks.',
                          'Set FLASK_DEBUG=0.'))
    else:
        out.append(_check('ok', 'Debug mode is off'))
    if not c.get('SESSION_COOKIE_SECURE'):
        out.append(_check('fail', 'Logins can travel without a secure (HTTPS) connection',
                          'Someone on the same Wi-Fi could take over a login.', 'Set SESSION_COOKIE_SECURE=1 (Docker sets it).'))
    else:
        out.append(_check('ok', 'Login cookies only travel over HTTPS'))
    url = (c.get('PUBLIC_URL') or '').rstrip('/')
    if not url.startswith('https://') or 'example' in url or 'localhost' in url or '127.0.0.1' in url:
        out.append(_check('fail', "Links in emails, SMS and receipts don't point to your web address",
                          'Customers would get links that don\'t open your shop.',
                          'PUBLIC_URL is not your https:// address. Docker sets it from DOMAIN in .env.'))
    else:
        out.append(_check('ok', f'Links in messages point to {url}'))

    # --- database
    if not c.get('DATABASE_URL'):
        out.append(_check('warn', 'The shop runs on its small test database',
                          'Fine for testing. For real customers it should use the full database.',
                          'Using the SQLite file, not PostgreSQL; the Docker setup uses PostgreSQL. See docs/OPERATIONS.md section 5 to move.'))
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
        out.append(_check('fail', 'There is no admin account', '', 'Run: flask --app app create-admin'))
    weak = [a['username'] for a in admins
            if a['password_hash'] and any(check_password_hash(a['password_hash'], p) for p in WEAK_PASSWORDS + (a['username'],))]
    if weak:
        out.append(_check('fail', 'Admin with an easy-to-guess password: ' + ', '.join(weak),
                          'Set a new password of at least 12 characters: "Forgot password?" on the login page, or Members > Reset password.',
                          link=('Open Members', 'admin.admin_members')))
    elif admins:
        out.append(_check('ok', 'No admin uses a common password'))
    no_2fa = [a['username'] for a in admins if not a['totp_enabled']]
    if not c.get('REQUIRE_ADMIN_2FA'):
        out.append(_check('fail', 'Admins are not required to use two-step login',
                          'A stolen password alone would open the admin pages.', 'Set REQUIRE_ADMIN_2FA=1 (Docker sets it).'))
    elif no_2fa:
        out.append(_check('warn', 'Admins who still have to set up two-step login: ' + ', '.join(no_2fa),
                          'They will be asked at their next login. Save the recovery codes somewhere safe.'))
    else:
        out.append(_check('ok', 'Every admin uses two-step login'))

    # --- messages to customers
    from shop.notifications import mail_configured, sms_enabled
    if not mail_configured():
        out.append(_check('fail', "The shop can't send email yet",
                          'New customers must confirm their email, and receipts and password resets go by email.',
                          'Email is not set up: set MAIL_USERNAME, MAIL_APP_PASSWORD and MAIL_DEFAULT_SENDER.'))
    else:
        out.append(_check('ok', f"Email sends from {c.get('MAIL_DEFAULT_SENDER')}"))
    import os
    if os.environ.get('AT_USERNAME', '').lower() == 'sandbox':
        out.append(_check('fail', "Texts (SMS) go to Africa's Talking test system",
                          'Real customers will not get texts.',
                          "AT_USERNAME is 'sandbox'. Use your live AT_USERNAME and AT_API_KEY."))
    elif not sms_enabled():
        out.append(_check('warn', 'Texts (SMS) are not set up',
                          'Optional: for order texts and delivery PINs. Invite credit also needs it: invited friends '
                          'confirm their phone number by SMS code.',
                          "Africa's Talking: set AT_USERNAME and AT_API_KEY."))
    else:
        out.append(_check('ok', 'SMS is set up'))

    # --- payments
    from shop.payments import mpesa_enabled
    mpesa_env = str(c.get('MPESA_ENV') or 'sandbox').strip().lower()
    if mpesa_env not in ('sandbox', 'production'):
        out.append(_check('fail', 'An M-Pesa server setting has a typo', 'M-Pesa payments may go to the wrong place.',
                          f'MPESA_ENV is "{mpesa_env}". Set MPESA_ENV=sandbox (testing) or MPESA_ENV=production (real money).'))
    elif mpesa_enabled():
        if mpesa_env != 'production' or str(c.get('MPESA_BUSINESS_SHORT_CODE')) == '174379':
            out.append(_check('fail', 'M-Pesa is on in TEST mode',
                              'Customers would "pay" but no money arrives.',
                              'MPESA_ENV=sandbox or the test shortcode 174379. When Safaricom approves your paybill/till and '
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
            out.append(_check('fail', "M-Pesa payments wouldn't reach this shop",
                              'Customers would pay, but their orders would stay "waiting for payment".',
                              f"MPESA_CALLBACK_URL is not this shop's payment address. Set MPESA_CALLBACK_URL={url}/mpesa_callback, "
                              'then restart (docker compose up -d).'))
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
                          'Customers need a way to reach you before paying.', link=('Open Shop settings', 'admin.admin_settings')))
    else:
        out.append(_check('ok', 'Shop contact details are filled in'))
    out.append(_alerts_check(shop))
    if not zones:
        out.append(_check('fail', 'No delivery areas switched on', 'Customers could not choose how to get their order.',
                          link=('Open Delivery', 'admin.admin_delivery')))
    else:
        out.append(_check('ok', f'{zones} delivery option(s) on'))
    if not products:
        out.append(_check('fail', 'No products yet', 'Add a product, or import them from Excel.',
                          link=('Open Products', 'admin.admin_products')))
    elif no_photo:
        out.append(_check('warn', f'{no_photo} product(s) without a photo', 'Products with photos sell much better.',
                          link=('Open Products', 'admin.admin_products')))
    else:
        out.append(_check('ok', f'{products} product(s), all with photos'))

    # --- safety net
    from shop.backups import status as backup_status
    b = backup_status()
    level = {'ok': 'ok', 'warn': 'warn', 'bad': 'fail', 'none': 'fail'}[b['level']]
    out.append(_check(level, 'Backups: ' + b['plain'], '', '' if level == 'ok' else b['text'] + ' See docs/OPERATIONS.md section 4.'))
    if not c.get('SENTRY_DSN'):
        out.append(_check('warn', 'Errors are not reported to your developer automatically', 'Optional.',
                          'No SENTRY_DSN: a free sentry.io account, or check `docker compose logs web` often.'))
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
                      'Add staff phones or an email under Order alerts.', link=('Open Shop settings', 'admin.admin_settings'))
    why = []
    if has_phones:
        why.append("staff phones are saved, but SMS and WhatsApp aren't connected, so the phones get nothing")
    if has_email:
        why.append("the alert email is saved, but the shop can't send email yet")
    return _check('warn', 'Order alerts are set up but none can be sent yet',
                  _sentence('; '.join(why)) + '.' + ('' if has_email else ' You can also add an alert email in Shop settings once email works.'),
                  "Connect SMS (Africa's Talking: AT_USERNAME, AT_API_KEY), WhatsApp or the shop email on the server.")


def _sentence(text):
    return text[:1].upper() + text[1:]
