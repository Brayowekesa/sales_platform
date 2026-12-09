"""Backups and server checks: the status the scripts report to the shop, the dashboard banner,
staff alerts on failure, and deploy/backup.sh + deploy/watchdog.sh run against stand-in tools."""
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from shop import backups

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def texts(monkeypatch):
    sent = []
    monkeypatch.setenv('AT_USERNAME', 'sandbox')
    monkeypatch.setenv('AT_API_KEY', 'test')
    monkeypatch.setattr('shop.notifications.send_sms', lambda phone, text: sent.append((phone, text)) or True)
    return sent


def set_settings(db, **values):
    c = db()
    for k, v in values.items():
        c.execute('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value', (k, v))
    c.commit()


# ------------------------------------------------------------------ status in the shop

def test_status_levels(app):
    with app.app_context():
        assert backups.status(NOW)['level'] == 'none'
        backups.record(True, 'done', offsite=True, now=NOW - timedelta(hours=8))
        assert backups.status(NOW)['level'] == 'ok'
        backups.record(True, 'done', offsite=False, now=NOW - timedelta(hours=8))
        s = backups.status(NOW)
        assert s['level'] == 'warn' and 'only kept on this server' in s['text']
        assert backups.status(NOW + timedelta(hours=40))['level'] == 'bad'           # 48 h old
        backups.record(False, 'Backup failed while saving the database.', now=NOW)
        s = backups.status(NOW)
        assert s['level'] == 'bad' and 'saving the database' in s['text']
        assert s['last_ok'] == NOW - timedelta(hours=8)                              # last good one kept


def test_failed_backup_texts_staff(app, db, texts):
    set_settings(db, alert_phones='0711000001')
    with app.app_context():
        backups.record(False, 'Backup failed while copying the backup off the server.')
    assert texts and texts[0][0] == '+254711000001'
    assert 'backup FAILED' not in texts[0][1] and 'backup failed' in texts[0][1]
    assert 'copying the backup off the server' in texts[0][1]


def test_good_backup_sends_nothing(app, db, texts):
    set_settings(db, alert_phones='0711000001')
    with app.app_context():
        backups.record(True, 'ok', offsite=True)
    assert texts == []


def test_commands(app, db, texts):
    set_settings(db, alert_phones='0711000001')
    runner = app.test_cli_runner()
    r = runner.invoke(args=['backup-report', 'ok', 'Backup done.', '--offsite'])
    assert r.exit_code == 0, r.output
    rows = dict(db().execute("SELECT key, value FROM settings WHERE key LIKE 'backup_%'").fetchall())
    assert rows['backup_last_status'] == 'ok' and rows['backup_offsite'] == '1'
    r = runner.invoke(args=['send-alert', 'Shop problem', 'web is not running'])
    assert r.exit_code == 0, r.output
    assert texts[-1] == ('+254711000001', 'web is not running')


def test_send_alert_fails_loudly_when_no_one_is_set_up(app):
    r = app.test_cli_runner().invoke(args=['send-alert', 'Shop problem', 'x'])
    assert r.exit_code != 0 and 'Nothing was sent' in r.output


def test_dashboard_banner(app, login, db):
    admin = login('admin', 'adminpass')
    page = admin.get('/admin/dashboard').data.decode()
    assert 'No backup has reported in yet' in page
    with app.app_context():
        backups.record(False, 'Backup failed while saving the photos.')
    page = admin.get('/admin/dashboard').data.decode()
    assert 'Backup problem' in page and 'saving the photos' in page
    with app.app_context():
        backups.record(True, 'done', offsite=True)
    page = admin.get('/admin/dashboard').data.decode()
    assert 'Backup problem' not in page and 'copied off the server' in page


# ------------------------------------------------------------------ the server scripts

FAKE_COMPOSE = r'''#!/bin/sh
echo "$*" >> "$LOG_DIR/compose.log"
case "$*" in
  *pg_dump*) [ -n "${FAIL_DUMP:-}" ] && exit 1; printf 'PGDMP fake dump' ;;
  *"pg_restore --list"*) cat > /dev/null ;;
  *"tar czf"*) printf 'photos' | gzip ;;
  *backup-report*) echo "$*" >> "$LOG_DIR/reports.log" ;;
  *send-alert*) echo "$*" >> "$LOG_DIR/alerts.log" ;;
  "ps "*) echo "${PS_STATE:-running healthy}" ;;
esac
'''
FAKE_AGE = '#!/bin/sh\n# age -r KEY -o OUT IN\ncp "$5" "$4"\n'
FAKE_RCLONE = '#!/bin/sh\necho "rclone $*" >> "$LOG_DIR/rclone.log"\n'
FAKE_CURL = '#!/bin/sh\necho "curl $*" >> "$LOG_DIR/curl.log"\n[ -z "${CURL_FAIL:-}" ]\n'


@pytest.fixture
def server(tmp_path):
    """A copy of the deploy scripts in an empty project folder, with stand-in docker/age/rclone/curl."""
    if not shutil.which('sh') or not shutil.which('gzip'):
        pytest.skip('needs a POSIX shell')
    (tmp_path / 'deploy').mkdir()
    for name in ('backup.sh', 'watchdog.sh'):
        shutil.copy(ROOT / 'deploy' / name, tmp_path / 'deploy' / name)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name, body in (('compose', FAKE_COMPOSE), ('age', FAKE_AGE), ('rclone', FAKE_RCLONE), ('curl', FAKE_CURL)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    logs = tmp_path / 'logs'
    logs.mkdir()

    def run(script, env_file='', **env):
        (tmp_path / '.env').write_text(env_file)
        full = {'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'COMPOSE': str(bin_dir / 'compose'),
                'LOG_DIR': str(logs), 'HOME': str(tmp_path), **env}
        return subprocess.run(['sh', f'deploy/{script}'], cwd=tmp_path, env=full, capture_output=True, text=True)

    def log(name):
        f = logs / f'{name}.log'
        return f.read_text() if f.exists() else ''

    run.log, run.dir = log, tmp_path
    return run


def test_backup_kept_locally_without_offsite_settings(server):
    r = server('backup.sh')
    assert r.returncode == 0, r.stderr
    files = sorted(p.name for p in (server.dir / 'backups').iterdir())
    assert any(f.startswith('db_') and f.endswith('.dump') for f in files)
    assert any(f.startswith('uploads_') and f.endswith('.tar.gz') for f in files)
    assert 'NOT copied off this server' in r.stdout
    assert 'backup-report ok' in server.log('reports') and '--offsite' not in server.log('reports')
    assert server.log('rclone') == ''
    assert oct((server.dir / 'backups').stat().st_mode)[-3:] == '700'


def test_backup_encrypted_and_copied_off_server(server):
    r = server('backup.sh', 'BACKUP_AGE_RECIPIENT=age1testkey\nBACKUP_RCLONE_REMOTE="b2:shop-backups"\n'
                            'BACKUP_PING_URL=https://hc-ping.com/abc\n')
    assert r.returncode == 0, r.stdout + r.stderr
    names = [p.name for p in (server.dir / 'backups').iterdir()]
    assert sum(n.endswith('.age') for n in names) == 2
    rc = server.log('rclone')
    assert 'rclone copy backups/ b2:shop-backups' in rc and "--include *.age" in rc
    assert 'rclone check' in rc and 'rclone delete b2:shop-backups' in rc and '--min-age 60d' in rc
    assert '--offsite' in server.log('reports')
    assert 'https://hc-ping.com/abc' in server.log('curl') and '/fail' not in server.log('curl')


def test_backup_failure_is_reported(server):
    r = server('backup.sh', 'BACKUP_PING_URL=https://hc-ping.com/abc\n', FAIL_DUMP='1')
    assert r.returncode != 0
    assert 'BACKUP FAILED while saving the database' in r.stdout
    assert 'backup-report fail' in server.log('reports')
    assert 'https://hc-ping.com/abc/fail' in server.log('curl')
    assert not list((server.dir / 'backups').glob('*.partial'))


def test_backup_refuses_half_set_up_offsite(server):
    r = server('backup.sh', 'BACKUP_RCLONE_REMOTE=b2:x\n')
    assert r.returncode != 0 and 'BACKUP_AGE_RECIPIENT' in r.stdout
    assert 'backup-report fail' in server.log('reports')


def test_watchdog_alerts_once_then_all_clear(server):
    env = 'DOMAIN=shop.example\nWATCHDOG_PING_URL=https://hc-ping.com/w\n'
    (server.dir / 'backups').mkdir()
    (server.dir / 'backups' / 'db_today.dump').write_text('x')
    r = server('watchdog.sh', env, PS_STATE='running unhealthy')
    assert r.returncode == 0
    alerts = server.log('alerts')
    assert alerts.count('send-alert') == 1 and 'is unhealthy' in alerts
    assert 'https://hc-ping.com/w/fail' in server.log('curl')
    server('watchdog.sh', env, PS_STATE='running unhealthy')                  # same problem: no repeat
    assert server.log('alerts').count('send-alert') == 1
    server('watchdog.sh', env)                                                # fixed
    assert server.log('alerts').count('send-alert') == 2 and 'working again' in server.log('alerts')
    server('watchdog.sh', env)                                                # still fine: quiet
    assert server.log('alerts').count('send-alert') == 2


def test_watchdog_notices_shop_down_and_missing_backup(server):
    r = server('watchdog.sh', 'DOMAIN=shop.example\n', CURL_FAIL='1')
    assert r.returncode == 0
    alerts = server.log('alerts')
    assert 'does not answer at https://shop.example' in alerts and 'no backup in the last 36 hours' in alerts
