"""Admin: customer wallets - see balances, record top-ups (M-Pesa code), pay money back, correct mistakes."""
from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop import wallet
from shop.db import get_db_connection
from shop.security import admin_required, log_activity

from shop.admin import bp

ACTIONS = {'topup': 'Top-up recorded', 'payback': 'Pay-back recorded', 'fix': 'Correction saved'}


@bp.route('/wallets')
@login_required
@admin_required
def admin_wallets():
    search = (request.args.get('q') or '').strip()[:60]
    with get_db_connection() as conn:
        people = wallet.holders(conn, search)
        totals = wallet.shop_totals(conn)
    return render_template('admin/wallets.html', people=people, totals=totals, search=search,
                           limit=wallet.max_balance(), title='Wallets')


@bp.route('/wallets/<int:user_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_wallet(user_id):
    with get_db_connection() as conn:
        customer = conn.execute('SELECT id, username, email, phone FROM users WHERE id = ? AND COALESCE(is_guest, 0) = 0',
                                (user_id,)).fetchone()
    if not customer:
        flash('Customer not found.', 'danger')
        return redirect(url_for('admin.admin_wallets'))
    if request.method == 'POST':
        action = request.form.get('action')
        amount = request.form.get('amount')
        reference = request.form.get('reference')
        note = (request.form.get('note') or '').strip()[:200] or None
        error = None
        if action not in ACTIONS:
            error = 'Choose what to do.'
        else:
            try:
                with get_db_connection() as conn:
                    if action == 'topup':
                        new_balance = wallet.top_up(conn, user_id, amount, reference, current_user.id, note)
                    elif action == 'payback':
                        new_balance = wallet.pay_back(conn, user_id, amount, reference, current_user.id, note,
                                                      seen=request.form.get('seen_balance'))
                    else:
                        new_balance = wallet.correct(conn, user_id, amount, current_user.id, note,
                                                     seen=request.form.get('seen_balance'))
            except wallet.WalletError as e:
                error = str(e)
        if error:
            flash(error, 'danger')
        else:
            log_activity(f'Admin wallet {action}', user_id=current_user.id,
                         details=f"Customer ID: {user_id}, KSh {amount}" + (f", ref {wallet.clean_reference(reference)}" if reference else '')
                         + f", new balance KSh {new_balance:,.2f}")
            wallet.tell_customer(user_id, action, amount, new_balance, reference if action != 'fix' else None, note)
            flash(f"{ACTIONS[action]}. {customer['username']}'s wallet now has KSh {new_balance:,.2f}.", 'success')
        return redirect(url_for('admin.admin_wallet', user_id=user_id))
    with get_db_connection() as conn:
        balance = wallet.balance(conn, user_id)
        history = wallet.history(conn, user_id, limit=100)
    return render_template('admin/wallet_detail.html', customer=customer, balance=balance, history=history,
                           limit=wallet.max_balance(), title=f"Wallet - {customer['username']}")
