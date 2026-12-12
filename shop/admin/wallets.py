"""Admin: customers' wallets - find a customer, add a top-up they paid, pay money back, see the history."""
from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop import wallet
from shop.db import get_db_connection
from shop.security import admin_required, log_activity

from shop.admin import bp


@bp.route('/wallets')
@login_required
@admin_required
def admin_wallets():
    q = (request.args.get('q') or '').strip()[:60]
    with get_db_connection() as conn:
        found = []
        if q:
            like = f'%{q.lower()}%'
            digits = ''.join(ch for ch in q if ch.isdigit())
            found = conn.execute('''SELECT id, username, email, phone FROM users
                                    WHERE LOWER(username) LIKE ? OR LOWER(email) LIKE ? OR (? != '' AND phone LIKE ?)
                                    ORDER BY username LIMIT 20''', (like, like, digits, f'%{digits[-9:]}%')).fetchall()
            found = [dict(r, balance=wallet.balance(conn, r['id'])) for r in found]
        holders = conn.execute('''SELECT u.id, u.username, u.phone, SUM(w.amount) AS balance, MAX(w.created_at) AS last_at
                                  FROM wallet_entries w JOIN users u ON u.id = w.user_id
                                  GROUP BY u.id, u.username, u.phone HAVING SUM(w.amount) > 0
                                  ORDER BY SUM(w.amount) DESC LIMIT 200''').fetchall()
        totals = wallet.shop_totals(conn)
    return render_template('admin/wallets.html', q=q, found=found, holders=holders, totals=totals,
                           on=wallet.enabled(), title='Wallets')


@bp.route('/wallets/<int:user_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_wallet(user_id):
    with get_db_connection() as conn:
        member = conn.execute('SELECT id, username, email, phone FROM users WHERE id = ?', (user_id,)).fetchone()
    if not member:
        flash('Customer not found.', 'danger')
        return redirect(url_for('admin.admin_wallets'))
    if request.method == 'POST':
        action = request.form.get('action')
        note = (request.form.get('note') or '').strip()[:300] or None
        try:
            with get_db_connection() as conn:
                if action == 'topup':
                    amount = wallet.top_up(conn, user_id, request.form.get('amount'), request.form.get('reference'),
                                           current_user.id, note)
                    done = f"Added KSh {amount:,.0f} to {member['username']}'s wallet."
                elif action == 'payout':
                    amount = wallet.pay_back(conn, user_id, request.form.get('amount'), request.form.get('reference'),
                                             current_user.id, note)
                    done = f"Recorded KSh {amount:,.0f} paid back to {member['username']}."
                else:
                    raise wallet.WalletError('Choose what to do.')
        except wallet.WalletError as e:
            flash(str(e), 'danger')
        else:
            log_activity(f'Admin wallet {action}', user_id=current_user.id,
                         details=f"Customer {user_id}, KSh {amount:,.2f}, ref {request.form.get('reference') or '-'}")
            flash(done, 'success')
        return redirect(url_for('admin.admin_wallet', user_id=user_id))
    with get_db_connection() as conn:
        bal = wallet.balance(conn, user_id)
        entries = wallet.history(conn, user_id, limit=200)
        staff = {r['id']: r['username'] for r in conn.execute(
            'SELECT id, username FROM users WHERE id IN (SELECT DISTINCT staff_id FROM wallet_entries WHERE user_id = ?)',
            (user_id,)).fetchall()}
    return render_template('admin/wallet_detail.html', member=member, balance=bal, entries=entries, staff=staff,
                           limit=wallet.max_balance(), title=f"Wallet: {member['username']}")
