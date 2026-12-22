"""Admin: returns requests - approve or reject, mark received (back in stock), refunded or replaced."""
from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop import returns, roles, wallet
from shop.db import get_db_connection
from shop.security import admin_required, log_activity

from shop.admin import bp

TABS = [('open', 'To handle'), ('requested', 'New'), ('approved', 'Approved'), ('received', 'Received'),
        ('done', 'Finished'), ('rejected', 'Not accepted'), ('all', 'All')]
TAB_STATUSES = {'open': returns.OPEN, 'done': ('refunded', 'replaced')}


@bp.route('/returns')
@login_required
@admin_required
def admin_returns():
    tab = request.args.get('status', 'open')
    if tab not in dict(TABS):
        tab = 'open'
    statuses = TAB_STATUSES.get(tab, () if tab == 'all' else (tab,))
    where = f"WHERE r.status IN ({', '.join('?' for _ in statuses)})" if statuses else ''
    with get_db_connection() as conn:
        rows = conn.execute(f'''SELECT r.id FROM return_requests r {where}
                                ORDER BY CASE WHEN r.status = 'requested' THEN 0 ELSE 1 END, r.id DESC LIMIT 200''',
                            statuses).fetchall()
        items = [returns.full(conn, r['id']) for r in rows]
        counts = returns.counts(conn)
    tab_counts = {key: sum(counts.get(s, 0) for s in TAB_STATUSES.get(key, () if key == 'all' else (key,)))
                  for key, _ in TABS}
    tab_counts['all'] = sum(counts.values())
    return render_template('admin/returns.html', returns=items, tabs=TABS, tab=tab, tab_counts=tab_counts, title='Returns')


@bp.route('/returns/<int:return_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_return(return_id):
    if request.method == 'POST':
        new = request.form.get('status', '')
        note = (request.form.get('note') or '').strip()[:1000] or None
        amount, ref = None, (request.form.get('refund_ref') or '').strip().upper()[:30] or None
        if new == 'refunded':
            try:
                amount = wallet.typed_money(request.form.get('refund_amount'))
            except ValueError:
                amount = None
        if new not in returns.STATUS:
            error = 'Choose what to do.'
        elif new == 'refunded' and not roles.can_refund(current_user):
            error = 'Only the shop owner can record refunds.'
        else:
            with get_db_connection() as conn:
                error = returns.change_status(conn, return_id, new, note=note, refund_amount=amount, refund_ref=ref,
                                              restock=request.form.get('restock') == '1',
                                              to_wallet=request.form.get('refund_to') == 'wallet')
                if error:
                    conn.rollback()
        if error:
            flash(error, 'danger')
        else:
            log_activity(f'Admin marked return {new}', user_id=current_user.id,
                         details=f'Return #{return_id}' + (f', KSh {amount:,.0f}' if amount else ''))
            returns.notify_customer(return_id)
            flash(f"Return #{return_id}: {returns.STATUS[new][0].lower()}. The customer has been told.", 'success')
        return redirect(url_for('admin.admin_return', return_id=return_id))
    with get_db_connection() as conn:
        r = returns.full(conn, return_id)
        others = conn.execute('SELECT id, status FROM return_requests WHERE user_id = ? AND id != ? ORDER BY id DESC LIMIT 10',
                              (r['user_id'], return_id)).fetchall() if r else []
    if not r:
        flash('Return not found.', 'danger')
        return redirect(url_for('admin.admin_returns'))
    return render_template('admin/return_detail.html', r=r, statuses=returns.STATUS, others=others,
                           photo_needed=returns.PHOTO_NEEDED, title=f'Return #{return_id}')
