"""Admin > Launch check: the go-live checklist (shop/preflight.py) as a page."""
from flask import render_template
from flask_login import login_required

from shop.admin import bp
from shop.preflight import run_checks, summary
from shop.security import admin_required


@bp.route('/launch-check')
@login_required
@admin_required
def admin_launch_check():
    checks = run_checks()
    fails, warns = summary(checks)
    order = {'fail': 0, 'warn': 1, 'ok': 2}
    return render_template('admin/launch_check.html', title='Launch check',
                           checks=sorted(checks, key=lambda x: order[x['level']]), fails=fails, warns=warns)
