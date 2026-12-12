"""Outgoing email, SMS and WhatsApp messages, saved before they are sent.

A message is written to the `outbox` table first, then sent straight away in the background. If that
send fails (or the worker restarts before it happens), the jobs runner (`flask --app app run-jobs`)
tries again after 1, 5 and 30 minutes. Only one sender can claim a message, so nothing goes out twice.
"""
import threading
from datetime import datetime, timedelta, timezone

from flask import current_app, has_request_context
from flask_mail import Message

from shop.db import get_db_connection

CHANNELS = ('email', 'sms', 'whatsapp')
BACKOFF_MINUTES = (1, 5, 30)               # wait before the 2nd, 3rd and 4th try
MAX_ATTEMPTS = len(BACKOFF_MINUTES) + 1
STUCK_MINUTES = 10                         # a claimed message not finished by then is tried again
KEEP_SENT_DAYS = 30


def _utc(minutes=0):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime('%Y-%m-%d %H:%M:%S')


def queue(channel, recipient, body, subject=None, html=None, send_now=True):
    """Save a message to send. Returns its id (None if there is no one to send it to)."""
    if channel not in CHANNELS:
        raise ValueError(f'Unknown channel {channel!r}')
    if not recipient or not body:
        return None
    with get_db_connection() as conn:
        message_id = conn.execute('INSERT INTO outbox (channel, recipient, subject, body, html) VALUES (?, ?, ?, ?, ?)',
                                  (channel, recipient, subject, body, html)).lastrowid
        conn.commit()
    if send_now:
        send_soon([message_id])
    return message_id


def send_soon(ids):
    """Send these messages now: in the background during a page request, otherwise (jobs, command line, tests) right here."""
    ids = [i for i in ids if i]
    if not ids:
        return
    app = current_app._get_current_object()
    if app.config.get('TESTING') or not has_request_context():
        send_ids(ids)
        return

    def run():
        with app.app_context():
            send_ids(ids)
    threading.Thread(target=run, daemon=True).start()


def _claim(conn, message_id):
    return conn.execute('''UPDATE outbox SET status = 'sending', attempts = attempts + 1, claimed_at = CURRENT_TIMESTAMP
                           WHERE id = ? AND status = 'pending' AND (send_after IS NULL OR send_after <= ?)''',
                        (message_id, _utc())).rowcount == 1


def _deliver(row):
    """Send one message. Returns None when it went out, otherwise the reason it didn't."""
    from shop import notifications, alerts
    from shop.extensions import mail
    if row['channel'] == 'email':
        if not notifications.mail_configured():
            return 'email is not set up'
        mail.send(Message(row['subject'] or current_app.config.get('SITE_NAME', ''), recipients=[row['recipient']],
                          body=row['body'], html=row['html'], sender=current_app.config['MAIL_DEFAULT_SENDER']))
        return None
    if row['channel'] == 'sms':
        return None if notifications.send_sms(row['recipient'], row['body']) else 'SMS was not accepted'
    return None if alerts.send_whatsapp(row['recipient'], row['body']) else 'WhatsApp message was not accepted'


def send_ids(ids):
    """Try to send these messages once each. Returns how many went out."""
    sent = 0
    for message_id in ids:
        with get_db_connection() as conn:
            if not _claim(conn, message_id):
                continue                          # someone else has it, it's done, or it isn't due yet
            conn.commit()
            row = conn.execute('SELECT * FROM outbox WHERE id = ?', (message_id,)).fetchone()
        try:
            problem = _deliver(row)
        except Exception as e:                   # a mail server error etc.: try again later
            problem = str(e)[:300] or e.__class__.__name__
        with get_db_connection() as conn:
            if problem is None:
                conn.execute("UPDATE outbox SET status = 'sent', sent_at = CURRENT_TIMESTAMP, last_error = NULL WHERE id = ?",
                             (message_id,))
                sent += 1
            elif row['attempts'] >= MAX_ATTEMPTS:
                conn.execute("UPDATE outbox SET status = 'failed', last_error = ? WHERE id = ?", (problem, message_id))
                current_app.logger.error(f"Giving up on {row['channel']} message {message_id}: {problem}")
            else:
                conn.execute("UPDATE outbox SET status = 'pending', last_error = ?, send_after = ? WHERE id = ?",
                             (problem, _utc(BACKOFF_MINUTES[row['attempts'] - 1]), message_id))
                current_app.logger.warning(f"{row['channel']} message {message_id} not sent (try {row['attempts']}): {problem}")
            conn.commit()
    return sent


def drain(limit=100):
    """Jobs runner: put stuck messages back, send what is due, and forget old sent messages."""
    with get_db_connection() as conn:
        conn.execute("UPDATE outbox SET status = 'pending' WHERE status = 'sending' AND claimed_at < ?", (_utc(-STUCK_MINUTES),))
        conn.execute("DELETE FROM outbox WHERE status = 'sent' AND sent_at < ?", (_utc(-KEEP_SENT_DAYS * 24 * 60),))
        ids = [r['id'] for r in conn.execute('''SELECT id FROM outbox WHERE status = 'pending' AND (send_after IS NULL OR send_after <= ?)
                                                ORDER BY id LIMIT ?''', (_utc(), limit)).fetchall()]
        conn.commit()
    return send_ids(ids)


def counts(conn):
    return {r['status']: r['n'] for r in conn.execute('SELECT status, COUNT(*) AS n FROM outbox GROUP BY status').fetchall()}
