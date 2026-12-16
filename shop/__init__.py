"""ESA E-Shop - a Flask online shop.

create_app() builds the application; app.py at the project root calls it, so
`flask --app app run` keeps working.
"""
import logging
import os
import secrets
from importlib import import_module

from dotenv import load_dotenv

load_dotenv()  # read .env before the settings below are loaded

from flask import Flask  # noqa: E402

from shop.config import BASE_DIR, Config  # noqa: E402


def _local_secret_key(app):
    """For your own computer only (production refuses to start without FLASK_SECRET_KEY):
    make a random key once and keep it in instance/secret_key, so restarting the shop doesn't
    log everyone out or break forms that were already open."""
    path = os.path.join(app.instance_path, 'secret_key')
    try:
        with open(path) as f:
            key = f.read().strip()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    try:
        os.makedirs(app.instance_path, exist_ok=True)
        with open(path, 'w') as f:
            f.write(key)
        os.chmod(path, 0o600)
        logging.getLogger(__name__).warning(f"Note: FLASK_SECRET_KEY is not set - using a local key saved in {path}. Set FLASK_SECRET_KEY on the live server.")
    except OSError:
        logging.getLogger(__name__).warning("FLASK_SECRET_KEY is not set - using a temporary random key (sessions reset on restart).")
    return key


def create_app(overrides=None):
    app = Flask(__name__,
                template_folder=os.path.join(BASE_DIR, 'templates'),
                static_folder=os.path.join(BASE_DIR, 'static'))
    app.config.from_object(Config)
    if overrides:
        app.config.update(overrides)

    if not app.config.get('SECRET_KEY') and app.config.get('SESSION_COOKIE_SECURE') and not app.testing:
        # Running for real (HTTPS) without a fixed key: logins, payment callbacks and rider/gift links
        # would break between server workers and restarts. Refuse to start instead.
        raise RuntimeError('FLASK_SECRET_KEY must be set in production (see docs/OPERATIONS.md).')
    if not app.config.get('SECRET_KEY'):
        app.config['SECRET_KEY'] = _local_secret_key(app)

    if app.config.get('SENTRY_DSN') and not app.testing:
        try:
            import sentry_sdk
            from sentry_sdk.integrations.flask import FlaskIntegration
            sentry_sdk.init(dsn=app.config['SENTRY_DSN'], integrations=[FlaskIntegration()],
                            send_default_pii=False, traces_sample_rate=0.0)
        except ImportError:
            app.logger.warning('SENTRY_DSN is set but sentry-sdk is not installed.')

    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    os.makedirs(app.config['PROMOTIONS_UPLOAD_FOLDER'], exist_ok=True)
    os.makedirs(app.config['PROOF_FOLDER'], exist_ok=True)

    # --- extensions ---
    from shop.extensions import csrf, login_manager, mail
    csrf.init_app(app)
    mail.init_app(app)
    login_manager.init_app(app)
    # Importing these registers the user loader and the "please log in" handler with Flask-Login
    from shop.models import load_user_from_session as load_user
    from shop.security import handle_needs_login
    assert load_user and handle_needs_login

    # --- templates: globals, filters, shared values, security headers ---
    from shop.helpers import localtime_filter, money_filter, order_no, product_img, product_srcset, safe_link_filter, utility_processor
    from shop.security import set_security_headers
    from shop.pricing import honest_discount
    app.jinja_env.globals.update(SITE_NAME=app.config['SITE_NAME'], honest_discount=honest_discount,
                                 CURRENCY_SYMBOL=app.config['CURRENCY_SYMBOL'],
                                 product_img=product_img, product_srcset=product_srcset, order_no=order_no)
    app.jinja_env.filters.update(money=money_filter, localtime=localtime_filter, safe_link=safe_link_filter)
    app.context_processor(utility_processor)
    app.after_request(set_security_headers)
    from shop import speed
    speed.init_app(app)             # compressed CSS/JS, long caching of static files
    # search engines and link previews (canonical links, noindex on private pages, structured data)
    from shop import seo
    app.jinja_env.globals.update(canonical_url=seo.canonical_url, robots_directive=seo.robots_directive,
                                 og_image_url=seo.og_image_url, product_jsonld=seo.product_jsonld,
                                 product_breadcrumb=seo.product_breadcrumb, deal_jsonld=seo.deal_jsonld,
                                 shop_jsonld=seo.shop_jsonld, CURRENCY_CODE=app.config['CURRENCY_CODE'])
    app.after_request(seo.add_robots_header)
    # staff roles: menus show only the pages this staff member can open
    from flask_login import current_user
    from shop import roles
    app.jinja_env.globals.update(staff_can=lambda endpoint: roles.can(current_user, endpoint),
                                 staff_home=lambda: roles.home(current_user),
                                 staff_role=lambda: roles.LABELS.get(roles.role_of(current_user)))
    from shop import analytics
    analytics.init_app(app)         # visitor numbers (anonymous, no cookies)

    # --- pages ---
    from shop.admin import bp as admin_bp
    from shop.views import account, auth, cart, deals, orders, pages, services, store
    import_module('shop.views.receipts')     # adds the printable receipt (/orders/<id>/receipt) to orders.bp
    import_module('shop.views.returns')      # adds returns requests (/orders/<id>/return) to orders.bp
    import_module('shop.views.addresses')    # adds saved addresses (/account/addresses) to account.bp
    for bp in (store.bp, cart.bp, orders.bp, auth.bp, account.bp, pages.bp, deals.bp, services.bp):
        app.register_blueprint(bp)
    app.register_blueprint(admin_bp, url_prefix='/admin')
    app.register_blueprint(seo.bp)

    # --- command line: flask --app app init-db / create-admin / copy-to-postgres ---
    from shop.cli import preflight_command, backup_report_command, send_alert_command, close_deals_command, copy_to_postgres_command, create_admin_command, init_db_command, reset_2fa_command, run_jobs_command, send_cart_reminders_command
    app.cli.add_command(close_deals_command)
    app.cli.add_command(run_jobs_command)
    app.cli.add_command(backup_report_command)
    app.cli.add_command(preflight_command)
    app.cli.add_command(send_alert_command)
    app.cli.add_command(send_cart_reminders_command)
    app.cli.add_command(reset_2fa_command)
    app.cli.add_command(init_db_command)
    app.cli.add_command(create_admin_command)
    app.cli.add_command(copy_to_postgres_command)

    # --- behind a reverse proxy (Caddy/nginx): trust its X-Forwarded-* headers ---
    if app.config['TRUSTED_PROXY_COUNT']:
        from werkzeug.middleware.proxy_fix import ProxyFix
        n = app.config['TRUSTED_PROXY_COUNT']
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=n, x_proto=n)   # not the Host header: links use PUBLIC_URL

    # --- make sure the database tables exist ---
    if app.config['AUTO_MIGRATE']:
        from shop.db import init_db
        with app.app_context():
            init_db()

    return app
