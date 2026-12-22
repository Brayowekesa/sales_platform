"""Backup and server-health status, reported by deploy/backup.sh and deploy/watchdog.sh.

The scripts run on the server (outside the shop) and tell the shop how it went with
`flask --app app backup-report ok|fail "message" [--offsite]` and `flask --app app send-alert`.
The result is kept in the settings table (keys starting with backup_) and shown on the admin
dashboard; a failed backup is also sent to staff on the order-alert channels (SMS/WhatsApp/email).
"""
from datetime import datetime, timedelta, timezone

from shop.db import get_db_connection

STALE_AFTER = timedelta(hours=36)     # nightly backups: one missed night is fine, two is a problem
KEYS = ('backup_last_run', 'backup_last_ok', 'backup_last_status', 'backup_last_message', 'backup_offsite')


def _now():
    return datetime.now(timezone.utc)


def _save(conn, values):
    conn.executemany('INSERT INTO settings (key, value) VALUES (?, ?) '
                     'ON CONFLICT(key) DO UPDATE SET value = excluded.value', list(values.items()))


def record(ok, message='', offsite=False, now=None):
    """Store the result of one backup run; alert staff if it failed."""
    now = (now or _now()).strftime('%Y-%m-%d %H:%M:%S')
    values = {'backup_last_run': now, 'backup_last_status': 'ok' if ok else 'fail',
              'backup_last_message': (message or '')[:500]}
    if ok:
        values.update(backup_last_ok=now, backup_offsite='1' if offsite else '0')
    with get_db_connection() as conn:
        _save(conn, values)
    if not ok:
        from shop.alerts import deliver
        from shop.helpers import SITE_NAME
        deliver(f'{SITE_NAME}: backup FAILED',
                f'{SITE_NAME}: last night\'s backup failed. {message}'.strip()
                + ' Check backups/backup.log on the server.', wait=True)


def _parse(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def status(now=None):
    """What the dashboard shows: {'level': ok|warn|bad|none, 'text': for the developer (server paths, docs),
    'plain': the same in a few plain words for the owner, 'last_ok': datetime|None}."""
    now = now or _now()
    with get_db_connection() as conn:
        rows = conn.execute('SELECT key, value FROM settings WHERE key IN (?, ?, ?, ?, ?)', KEYS).fetchall()
    s = {r['key']: r['value'] for r in rows}
    last_ok, last_run = _parse(s.get('backup_last_ok')), _parse(s.get('backup_last_run'))
    if not last_run:
        return {'level': 'none', 'last_ok': None, 'plain': 'no backup has reported in yet',
                'text': 'No backup has reported in yet. Set up the nightly backup (docs/OPERATIONS.md, section 4).'}
    if s.get('backup_last_status') == 'fail':
        return {'level': 'bad', 'last_ok': last_ok, 'plain': 'the last backup failed',
                'text': (s.get('backup_last_message') or 'The last backup failed.')
                        + ' Details are in backups/backup.log on the server.'}
    if not last_ok or now - last_ok > STALE_AFTER:
        return {'level': 'bad', 'last_ok': last_ok, 'plain': 'no good backup for more than 36 hours',
                'text': 'No successful backup for more than 36 hours. Check the nightly backup on the server.'}
    if s.get('backup_offsite') != '1':
        return {'level': 'warn', 'last_ok': last_ok, 'plain': 'only kept on the server, with no copy elsewhere',
                'text': 'Backups are only kept on this server. If the server is lost, so are they: '
                        'set up the off-server copy (docs/OPERATIONS.md, section 4).'}
    return {'level': 'ok', 'last_ok': last_ok, 'plain': 'backed up and copied off the server',
            'text': 'Backed up and copied off the server.'}
