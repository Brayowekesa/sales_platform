"""Background work, run by `flask --app app run-jobs` (the `jobs` service in docker-compose.yml).

Every minute: end Pamoja deals whose time is up, follow up M-Pesa prompts that got no answer (orders and
service bookings, whose unpaid held slots are let go), book the installations of delivered orders,
send cart reminders, and send (or retry) saved messages. Page views no longer do this work when
RUN_JOBS_IN_WEB is off (it is on by default, for shops that haven't started the jobs runner yet).
"""
from flask import current_app

from shop.db import get_db_connection
from shop.security import utc_minutes_ago

ASK_AFTER_MINUTES = 2          # ask Safaricom about a prompt with no callback after this long
ASK_EVERY_MINUTES = 2          # and again at most this often
GIVE_UP_AFTER_MINUTES = 30     # then the payment is treated as failed and the stock goes back on sale
LOCK_KEY = 4210412             # PostgreSQL advisory lock: only one jobs runner works at a time


def web_runs_jobs():
    return bool(current_app.config.get('RUN_JOBS_IN_WEB', True))


def close_deals_from_web():
    """Called by pages that show deals: closes due deals only while the jobs runner isn't in use."""
    if web_runs_jobs():
        from shop.deals import close_due_deals
        close_due_deals()


def follow_up_payments(limit=50):
    """Prompts that got no callback: ask Safaricom; after GIVE_UP_AFTER_MINUTES, close them.
    Returns {'settled': n, 'expired': n}."""
    from shop import payment_records as P
    from shop import statuses as S
    from shop.payments import lipa_na_mpesa_query, mpesa_enabled, record_order_status, release_order_stock
    from shop.views.orders import after_payment_result
    done = {'settled': 0, 'expired': 0}
    with get_db_connection() as conn:
        rows = conn.execute('''SELECT p.id, p.order_id, p.checkout_request_id, p.amount_requested, p.created_at, o.user_id
                               FROM payments p JOIN orders o ON o.id = p.order_id
                               WHERE p.status = 'requested' AND p.created_at < ? AND (p.checked_at IS NULL OR p.checked_at < ?)
                               ORDER BY p.id LIMIT ?''',
                            (utc_minutes_ago(ASK_AFTER_MINUTES), utc_minutes_ago(ASK_EVERY_MINUTES), limit)).fetchall()
    for r in rows:
        answer = lipa_na_mpesa_query(r['checkout_request_id']) if mpesa_enabled() else None
        with get_db_connection() as conn:
            conn.execute('UPDATE payments SET checked_at = CURRENT_TIMESTAMP WHERE id = ?', (r['id'],))
            outcome = None
            if answer is not None:
                outcome = P.settle(conn, r['order_id'], r['checkout_request_id'], answer['result_code'], answer['result_desc'],
                                   r['amount_requested'] if answer['result_code'] == 0 else None)
            elif str(r['created_at'])[:19] < utc_minutes_ago(GIVE_UP_AFTER_MINUTES):
                # Still no answer: close the prompt. If money arrives after all, it is recorded as late (refund owed).
                conn.execute("UPDATE payments SET status = ?, result_desc = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'requested'",
                             (P.CANCELLED, 'No answer from M-Pesa', r['id']))
                if conn.execute('UPDATE orders SET status = ? WHERE id = ? AND status = ? AND transaction_id = ?',
                                (S.PAYMENT_FAILED, r['order_id'], S.PENDING_PAYMENT, r['checkout_request_id'])).rowcount:
                    release_order_stock(conn, r['order_id'])
                    record_order_status(conn, r['order_id'], S.PAYMENT_FAILED, 'No M-Pesa payment was received in time')
                    outcome = 'failed'
                done['expired'] += 1
            conn.commit()
        if outcome in ('paid', 'failed', 'mismatch', 'late'):
            if answer is not None:
                done['settled'] += 1
            after_payment_result(r['order_id'], r['user_id'], outcome, None, r['amount_requested'],
                                 answer['result_desc'] if answer else 'No M-Pesa payment was received in time')
    return done


def run_once():
    """One pass over every job. A failing job is logged and doesn't stop the others."""
    from shop import outbox
    from shop.deals import close_due_deals
    from shop.reminders import send_cart_reminders
    from shop.booking_payments import follow_up as follow_up_booking_payments
    from shop.order_services import book_delivered
    jobs = [('deals_closed', close_due_deals), ('payments', follow_up_payments), ('booking_payments', follow_up_booking_payments),
            ('installations_booked', book_delivered),
            ('cart_reminders', send_cart_reminders), ('messages_sent', outbox.drain),
            ('old_logs_deleted', delete_old_logs)]
    results = {}
    for name, job in jobs:
        try:
            results[name] = job()
        except Exception as e:
            current_app.logger.error(f'Job {name} failed: {e}', exc_info=True)
            results[name] = 'error'
    return results


def delete_old_logs():
    """Customer activity entries older than LOG_KEEP_DAYS go; staff entries ("Admin ...") are kept."""
    from shop.security import LOG_KEEP_DAYS
    with get_db_connection() as conn:
        return conn.execute("DELETE FROM activity_logs WHERE timestamp < ? AND action NOT LIKE 'Admin %'",
                            (utc_minutes_ago(LOG_KEEP_DAYS * 24 * 60),)).rowcount


def take_lock(conn):
    """True if this process may run the jobs (always on SQLite, which serves one server only)."""
    if conn.dialect != 'postgres':
        return True
    return bool(conn.execute('SELECT pg_try_advisory_lock(?) AS ok', (LOCK_KEY,)).fetchone()['ok'])
