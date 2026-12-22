"""Command-line tasks:

    flask --app app init-db                       create/upgrade the database
    flask --app app create-admin                  add an admin account
    flask --app app copy-to-postgres sales.db     move an existing SQLite shop into PostgreSQL (DATABASE_URL)
    flask --app app reset-2fa USERNAME            turn off two-step login for someone who lost their phone
    flask --app app close-deals                   end Pamoja deals whose time is up (run every few minutes from cron)
    flask --app app send-cart-reminders           remind customers about items left in their cart (run every 30 minutes)
    flask --app app run-jobs                      background work every minute: deals, M-Pesa follow-up, reminders, messages
"""
import os
import re

import click
from flask import current_app
from flask.cli import with_appcontext
from werkzeug.security import generate_password_hash

from shop.db import IntegrityError, direct_connection, get_db_connection, init_db, schema_version
from shop.security import log_activity


@click.command('init-db')
@with_appcontext
def init_db_command():
    """Create the tables, or upgrade an existing database to the latest version."""
    init_db()
    with get_db_connection() as conn:
        click.echo(f'Database ready ({conn.dialect}, schema version {schema_version(conn)}).')


@click.command('create-admin')
@with_appcontext
def create_admin_command():
    """Create an admin account (the password is not shown while you type)."""
    username = click.prompt('Admin username').strip()
    if not re.match(r'^[A-Za-z0-9._-]{4,25}$', username):
        raise click.ClickException('Username: 4-25 letters, numbers, dots, dashes or underscores.')
    email = click.prompt('Admin email').strip().lower()
    password = click.prompt('Admin password', hide_input=True, confirmation_prompt=True)
    if len(password) < 8:
        raise click.ClickException('Use a password of at least 8 characters.')
    try:
        with get_db_connection() as conn:
            conn.execute('INSERT INTO users (username, email, password_hash, is_admin, role, confirmed, created_at) '
                         "VALUES (?, ?, ?, 1, 'owner', 1, CURRENT_TIMESTAMP)", (username, email, generate_password_hash(password)))
    except IntegrityError:
        raise click.ClickException(f"An account with username '{username}' or email '{email}' already exists.")
    log_activity('Admin user created via CLI', details=f'Username: {username}')
    click.echo(f"Admin user '{username}' created.")


@click.command('reset-2fa')
@click.argument('username')
@with_appcontext
def reset_2fa_command(username):
    """Turn off two-step login for USERNAME (e.g. an admin who lost their phone)."""
    with get_db_connection() as conn:
        cur = conn.execute('UPDATE users SET totp_secret = NULL, totp_enabled = 0, recovery_codes = NULL, totp_last_step = NULL, '
                           'session_version = COALESCE(session_version, 0) + 1 WHERE username = ?', (username,))
    if not cur.rowcount:
        raise click.ClickException(f"No user called '{username}'.")
    log_activity('Two-step login reset via CLI', details=f'Username: {username}')
    click.echo(f"Two-step login turned off for '{username}'. They should turn it on again after logging in.")


@click.command('close-deals')
@with_appcontext
def close_deals_command():
    """End Pamoja deals whose time is up and give every buyer the final price."""
    from shop.deals import close_due_deals
    click.echo(f'Closed {close_due_deals()} deal(s).')


@click.command('send-cart-reminders')
@with_appcontext
def send_cart_reminders_command():
    """Email/SMS customers who left items in their cart (once each, see Admin > Shop settings)."""
    from shop.reminders import send_cart_reminders
    click.echo(f'Sent {send_cart_reminders()} cart reminder(s).')


@click.command('backup-report')
@click.argument('result', type=click.Choice(['ok', 'fail']))
@click.argument('message', default='')
@click.option('--offsite', is_flag=True, help='The backup was also copied off the server.')
@with_appcontext
def backup_report_command(result, message, offsite):
    """Record how a backup went (used by deploy/backup.sh). A failure is sent to staff."""
    from shop.backups import record
    record(result == 'ok', message, offsite)
    click.echo(f'Backup result recorded: {result}.')


@click.command('send-alert')
@click.argument('subject')
@click.argument('text')
@with_appcontext
def send_alert_command(subject, text):
    """Send a message to staff on the order-alert channels (used by deploy/watchdog.sh)."""
    from shop.alerts import deliver
    sent = deliver(subject, text, wait=True)
    click.echo('Sent: ' + ', '.join(f'{k} {v}' for k, v in sent.items()))
    if not any(sent.values()):
        raise click.ClickException('Nothing was sent: set alert phones or an alert email in Admin > Shop settings.')


@click.command('preflight')
@with_appcontext
def preflight_command():
    """Go-live check: is the shop set up safely for real customers? Exit code 1 if anything must be fixed."""
    from shop.preflight import run_checks, summary
    checks = run_checks()
    marks = {'ok': click.style('  OK  ', fg='green'), 'warn': click.style(' WARN ', fg='yellow'),
             'fail': click.style(' FIX  ', fg='red', bold=True)}
    for x in checks:
        click.echo(f"{marks[x['level']]} {x['title']}")
        if x['level'] != 'ok':
            for line in (x['fix'], x.get('dev')):
                if line:
                    click.echo(f"       -> {line}")
    fails, warns = summary(checks)
    click.echo(f'\n{fails} to fix, {warns} warning(s).')
    if fails:
        raise SystemExit(1)


# Parents before children, so foreign keys are satisfied while copying
# (order_items and carts point at group_deals through deal_id and at product_variants through
# variant_id, so deals and variants come first)
COPY_ORDER = ['users', 'products', 'product_variants', 'price_history', 'group_deals', 'promotions', 'delivery_zones', 'promo_codes', 'settings',
              'riders', 'orders', 'credits', 'order_items', 'order_status_history', 'order_proofs', 'reviews', 'wishlists', 'carts', 'cart_reminders',
              'product_images', 'activity_logs', 'page_views', 'return_requests', 'return_items', 'return_photos', 'return_events',
              'saved_addresses', 'wallet_entries']


@click.command('copy-to-postgres')
@click.argument('sqlite_file', type=click.Path(exists=True, dir_okay=False))
@with_appcontext
def copy_to_postgres_command(sqlite_file):
    """Copy all shop data from a SQLite file into the PostgreSQL database in DATABASE_URL.

    The PostgreSQL database must be new (no customers or orders yet).
    """
    url = current_app.config.get('DATABASE_URL', '')
    if not url.startswith(('postgres://', 'postgresql://')):
        raise click.ClickException('Set DATABASE_URL to your PostgreSQL database first.')
    init_db()                                            # target gets the latest schema
    src = direct_connection(database_path=os.path.abspath(sqlite_file))
    dst = direct_connection(url)
    try:
        # bring an old SQLite file up to date first, so the columns match
        from shop.db import _upgrade_old_sqlite
        _upgrade_old_sqlite(src); src.commit()

        if dst.execute('SELECT COUNT(*) FROM users').fetchone()[0] or dst.execute('SELECT COUNT(*) FROM orders').fetchone()[0]:
            raise click.ClickException('The PostgreSQL database already has users or orders - refusing to overwrite it.')
        src_tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        # Keep the default delivery options unless the old shop has its own
        for table in ('delivery_zones', 'settings'):
            if table in src_tables and src.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]:
                dst.execute(f'DELETE FROM {table}')
            else:
                src_tables.discard(table)
        for table in COPY_ORDER:
            if table not in src_tables:
                continue
            dst_cols = [r[0] for r in dst.execute(
                'SELECT column_name FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position', (table,)).fetchall()]
            src_cols = [r[1] for r in src.execute(f'PRAGMA table_info({table})').fetchall()]
            cols = [c for c in src_cols if c in dst_cols]
            rows = [tuple(r[c] for c in cols) for r in src.execute(f'SELECT {", ".join(cols)} FROM {table}').fetchall()]
            if rows:
                placeholders = ', '.join('?' for _ in cols)
                cur = dst.raw.cursor()
                cur.executemany(f'INSERT INTO {table} ({", ".join(cols)}) VALUES ({placeholders})'.replace('?', '%s'), rows)
            if 'id' in cols:   # continue numbering after the copied ids
                dst.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false)")
            click.echo(f'  {table}: {len(rows)} rows')
        # Price history is copied above (so verified "was" prices stay verified); products that
        # have none (an older SQLite file) start their history today (honest-price rule)
        dst.execute('''INSERT INTO price_history (product_id, price, original_price)
                       SELECT id, price, original_price FROM products p
                       WHERE NOT EXISTS (SELECT 1 FROM price_history h WHERE h.product_id = p.id)''')
        dst.commit()
        click.echo('Done. Now copy the files too: static/uploads (product and promotion photos) and '
                   'private_uploads (packing-proof photos/videos, or your PROOF_FOLDER) to the new server.')
    except Exception:
        dst.rollback()
        raise
    finally:
        src.close()
        dst.close()


@click.command('run-jobs')
@click.option('--once', is_flag=True, help='Run every job once and exit (e.g. from cron).')
@click.option('--every', default=60, show_default=True, help='Seconds between passes.')
@with_appcontext
def run_jobs_command(once, every):
    """Background work: close due deals, follow up M-Pesa prompts, send cart reminders and saved messages."""
    import time
    from shop import jobs
    lock_conn = direct_connection(current_app.config.get('DATABASE_URL') or '', current_app.config.get('DATABASE_PATH'))
    try:
        while not jobs.take_lock(lock_conn):      # another runner is working (e.g. during a deploy): wait for it
            if once:
                click.echo('Another jobs runner is working; nothing to do.')
                return
            time.sleep(every)
        click.echo('Jobs runner started.' if not once else 'Running jobs once.')
        while True:
            results = jobs.run_once()
            if once or any(v not in (0, None, {'settled': 0, 'expired': 0}) for v in results.values()):
                click.echo(f'Jobs: {results}')
            if once:
                return
            time.sleep(every)
    finally:
        lock_conn.close()
