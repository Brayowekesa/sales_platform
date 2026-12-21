"""Admin > M-Pesa test (owner only): settings check + a KSh 1 test prompt with Safaricom's exact answers."""
from flask import flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required

from shop import mpesa_test
from shop.admin import bp
from shop.db import get_db_connection
from shop.security import admin_required, log_activity, rate_limited, record_rate_event

TESTS_PER_10_MIN = 5


@bp.route('/mpesa-test', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_mpesa_test():
    steps = None
    if request.method == 'POST':
        key = f'user:{current_user.id}'
        if rate_limited('mpesa_test', key, TESTS_PER_10_MIN, 10):
            flash('Too many tests. Wait 10 minutes and try again.', 'warning')
            return redirect(url_for('admin.admin_mpesa_test'))
        record_rate_event('mpesa_test', key)
        phone = (request.form.get('phone') or '').strip()
        session['mpesa_test_phone'] = phone
        steps = mpesa_test.run(phone)
        log_activity('M-Pesa test prompt', user_id=current_user.id,
                     details='; '.join(f'{s[1]}: {s[0]}' for s in steps))
    with get_db_connection() as conn:
        last = conn.execute("SELECT details, timestamp FROM activity_logs WHERE action = 'M-Pesa test callback' "
                            'ORDER BY id DESC LIMIT 1').fetchone()
    return render_template('admin/mpesa_test.html', title='M-Pesa test', settings=mpesa_test.settings_report(),
                           steps=steps, last_callback=last, phone=session.get('mpesa_test_phone', ''))
