"""Go-live check (shop/preflight.py): Admin > Launch check and `flask preflight`."""
import pytest
from werkzeug.security import generate_password_hash

from shop import backups
from shop.preflight import run_checks, summary


def by_title(checks, words):
    """Checks whose title or developer details contain the words (server setting names are in the details)."""
    return [c for c in checks if words in c['title'] + ' ' + c['dev']]


def set_settings(db, **values):
    c = db()
    for k, v in values.items():
        c.execute('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value', (k, v))
    c.commit()


@pytest.fixture
def live_ready(app, db, monkeypatch):
    """Everything a real launch needs."""
    app.config.update(SECRET_KEY='9f' * 32, SESSION_COOKIE_SECURE=True, PUBLIC_URL='https://esa-shop.co.ke',
                      REQUIRE_ADMIN_2FA=True,
                      SENTRY_DSN='https://k@sentry.example/1', MPESA_ENABLED=False)
    monkeypatch.setenv('AT_USERNAME', 'esashop')
    monkeypatch.setenv('AT_API_KEY', 'live-key')
    c = db()
    c.execute("UPDATE users SET password_hash = ?, totp_enabled = 1 WHERE username = 'admin'",
              (generate_password_hash('a-long-unusual-passphrase-42'),))
    c.execute("UPDATE products SET image = 'p.jpg'")
    c.commit()
    set_settings(db, phone='0712345678', whatsapp='0712345678', email='help@esa-shop.co.ke', address='Moi Ave, Nairobi',
                 alert_phones='0711000001')
    with app.app_context():
        backups.record(True, 'done', offsite=True)
    return app


def test_fresh_install_is_not_ready(app):
    with app.app_context():
        checks = run_checks()
    fails, _ = summary(checks)
    assert fails
    titles = ' | '.join(c['title'] + ' ' + c['dev'] for c in checks if c['level'] == 'fail')
    assert 'FLASK_SECRET_KEY' in titles and 'HTTPS' in titles and 'PUBLIC_URL' in titles
    assert 'easy-to-guess password: admin' in titles                  # the test admin uses "adminpass"
    assert 'two-step login' in titles and 'contact details' in titles and 'Backups' in titles
    assert 'M-Pesa is on in TEST mode' in titles     # tests use the 174379 sandbox till


def test_ready_shop_has_nothing_to_fix(live_ready):
    with live_ready.app_context():
        checks = run_checks()
    assert [c['title'] for c in checks if c['level'] == 'fail'] == []
    assert by_title(checks, 'Every admin uses two-step login')[0]['level'] == 'ok'
    assert by_title(checks, 'M-Pesa online payment is off')[0]['level'] == 'warn'   # fine until the till is ready


def test_catches_sandbox_sms_and_missing_photos(live_ready, db, monkeypatch):
    monkeypatch.setenv('AT_USERNAME', 'sandbox')
    c = db(); c.execute("UPDATE products SET image = NULL WHERE id = 1"); c.commit()
    with live_ready.app_context():
        checks = run_checks()
    assert by_title(checks, "Africa's Talking test system")[0]['level'] == 'fail'
    assert by_title(checks, 'without a photo')[0]['level'] == 'warn'


def test_admin_who_has_not_set_up_two_step_login_is_named(live_ready, db):
    c = db(); c.execute("UPDATE users SET totp_enabled = 0 WHERE username = 'admin'"); c.commit()
    with live_ready.app_context():
        warn = by_title(run_checks(), 'still have to set up two-step login')
    assert warn and 'admin' in warn[0]['title']


def test_launch_check_page_for_admins_only(app, login):
    page = login('admin', 'adminpass').get('/admin/launch-check')
    assert page.status_code == 200
    html = page.data.decode()
    assert 'Launch check' in html and 'to fix before going live' in html and 'FLASK_SECRET_KEY' in html
    assert login('jane', 'janepass').get('/admin/launch-check').status_code == 302
    assert app.test_client().get('/admin/launch-check').status_code == 302


def test_cli_exit_code(app, live_ready, monkeypatch):
    r = app.test_cli_runner().invoke(args=['preflight'])
    assert r.exit_code == 0, r.output
    assert '0 to fix' in r.output
    monkeypatch.setenv('FLASK_DEBUG', '1')          # the flask command takes debug mode from here
    r = app.test_cli_runner().invoke(args=['preflight'])
    assert r.exit_code == 1 and 'Debug mode is on' in r.output


def test_mpesa_live_settings(live_ready):
    live_ready.config.update(MPESA_ENABLED=True, MPESA_ENV='production', MPESA_BUSINESS_SHORT_CODE='600123')
    with live_ready.app_context():
        assert by_title(run_checks(), 'M-Pesa online payment is on (live)')[0]['level'] == 'ok'
        live_ready.config['MPESA_ENV'] = 'sandbox'
        assert by_title(run_checks(), 'TEST mode')[0]['level'] == 'fail'
        live_ready.config['MPESA_ENV'] = 'prod'
        assert by_title(run_checks(), 'MPESA_ENV is "prod"')[0]['level'] == 'fail'


def test_mpesa_callback_must_point_at_this_shop(live_ready):
    live_ready.config.update(MPESA_ENABLED=True, MPESA_ENV='production', MPESA_BUSINESS_SHORT_CODE='600123')
    with live_ready.app_context():
        live_ready.config['MPESA_CALLBACK_URL'] = 'https://esa-shop.co.ke/mpesa_callback'
        assert not by_title(run_checks(), 'MPESA_CALLBACK_URL')
        for wrong in ('https://abc123.ngrok-free.app/mpesa_callback', 'https://esa-shop.co.ke/callback'):
            live_ready.config['MPESA_CALLBACK_URL'] = wrong
            assert by_title(run_checks(), 'MPESA_CALLBACK_URL')[0]['level'] == 'fail'
