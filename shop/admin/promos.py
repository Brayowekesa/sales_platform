"""Admin: promo codes (create, edit, switch off) and how much each one has been used."""
from datetime import datetime, timezone

from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop import promos
from shop.db import IntegrityError, get_db_connection
from shop.deals import NOT_COUNTED, utc_now_str
from shop.forms import PromoCodeForm
from shop.helpers import SHOP_TZ, public_url, to_local
from shop.security import admin_required, log_activity

from shop.admin import bp


def _local_to_utc(value):
    """'2026-12-24T23:59' typed in Nairobi time -> UTC text for the database (None if empty/invalid)."""
    if not value:
        return None
    try:
        local = datetime.strptime(value, '%Y-%m-%dT%H:%M').replace(tzinfo=SHOP_TZ)
    except ValueError:
        return None
    return local.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _utc_to_input(value):
    local = to_local(value)
    return local.strftime('%Y-%m-%dT%H:%M') if local else ''


def _values(form):
    kind = form.kind.data
    return (form.code.data, kind, 0 if kind == 'free_delivery' else form.value.data,
            form.max_discount.data if kind == 'percent' else None,
            form.min_order.data or None, form.max_uses.data or None, form.per_customer.data or 1,
            1 if form.first_order_only.data else 0, _local_to_utc(form.starts_at.data), _local_to_utc(form.ends_at.data),
            1 if form.is_active.data else 0, (form.note.data or '').strip() or None)


def _whole(number):
    """500.0 -> 500, so the edit form shows the amount as it was typed (12.5 stays 12.5)."""
    if isinstance(number, float) and number.is_integer():
        return int(number)
    return number


def _dates_ok(form, new=False):
    ok = True
    for field in (form.starts_at, form.ends_at):
        if field.data and not _local_to_utc(field.data):
            field.errors.append('Pick a date and time.')
            ok = False
    if ok and form.starts_at.data and form.ends_at.data and form.ends_at.data <= form.starts_at.data:
        form.ends_at.errors.append('The end must be after the start.')
        ok = False
    if ok and new and form.ends_at.data and _local_to_utc(form.ends_at.data) <= utc_now_str():
        form.ends_at.errors.append('That time has already passed. Pick a later one.')
        ok = False
    return ok


def _codes_with_stats(conn):
    marks = ', '.join('?' for _ in NOT_COUNTED)
    rows = conn.execute(f'''SELECT pc.*, COALESCE(SUM(o.discount), 0) AS given, 
                                   COALESCE(SUM(o.total_amount + COALESCE(o.wallet_used, 0)), 0) AS sales
                            FROM promo_codes pc
                            LEFT JOIN orders o ON o.promo_code_id = pc.id AND o.status NOT IN ({marks})
                            GROUP BY pc.id ORDER BY pc.is_active DESC, pc.created_at DESC, pc.id DESC''', NOT_COUNTED).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d['label'], d['css'] = promos.status(r)
        d['describe'] = promos.describe(r)
        d['link'] = public_url('orders.promo_link', code=r['code'])
        out.append(d)
    return out


def _page(form, editing=None):
    with get_db_connection() as conn:
        codes = _codes_with_stats(conn)
    return render_template('admin/promo_codes.html', form=form, codes=codes, editing=editing, title='Promo codes')


@bp.route('/promo-codes', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_promo_codes():
    form = PromoCodeForm()
    if form.validate_on_submit() and _dates_ok(form, new=True):
        try:
            with get_db_connection() as conn:
                conn.execute('''INSERT INTO promo_codes (code, kind, value, max_discount, min_order, max_uses, per_customer,
                                    first_order_only, starts_at, ends_at, is_active, note)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''', _values(form))
        except IntegrityError:
            form.code.errors.append('That code already exists. Choose another, or edit the existing one.')
            return _page(form)
        log_activity('Admin added promo code', user_id=current_user.id, details=form.code.data)
        flash(f'Code {form.code.data} added. Share it, or share its link.', 'success')
        return redirect(url_for('admin.admin_promo_codes'))
    return _page(form)


@bp.route('/promo-codes/<int:code_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_edit_promo_code(code_id):
    with get_db_connection() as conn:
        promo = conn.execute('SELECT * FROM promo_codes WHERE id = ?', (code_id,)).fetchone()
    if not promo:
        flash('Promo code not found.', 'danger')
        return redirect(url_for('admin.admin_promo_codes'))
    if request.method == 'GET':
        data = {**dict(promo), 'is_active': bool(promo['is_active']), 'first_order_only': bool(promo['first_order_only']),
                'starts_at': _utc_to_input(promo['starts_at']), 'ends_at': _utc_to_input(promo['ends_at'])}
        for key in ('value', 'max_discount', 'min_order'):
            data[key] = _whole(data[key])
        form = PromoCodeForm(data=data)
    else:
        form = PromoCodeForm()
    if form.validate_on_submit() and _dates_ok(form):
        try:
            with get_db_connection() as conn:
                conn.execute('''UPDATE promo_codes SET code=?, kind=?, value=?, max_discount=?, min_order=?, max_uses=?,
                                    per_customer=?, first_order_only=?, starts_at=?, ends_at=?, is_active=?, note=?
                                WHERE id=?''', _values(form) + (code_id,))
        except IntegrityError:
            form.code.errors.append('Another code already uses that name.')
            return _page(form, promo)
        log_activity('Admin edited promo code', user_id=current_user.id, details=f'ID {code_id}: {form.code.data}')
        flash(f'Code {form.code.data} saved. Orders already placed keep their discount.', 'success')
        return redirect(url_for('admin.admin_promo_codes'))
    return _page(form, promo)


@bp.route('/promo-codes/<int:code_id>/toggle', methods=['POST'])
@login_required
@admin_required
def admin_toggle_promo_code(code_id):
    with get_db_connection() as conn:
        promo = conn.execute('SELECT code, is_active FROM promo_codes WHERE id = ?', (code_id,)).fetchone()
        if promo:
            conn.execute('UPDATE promo_codes SET is_active = ? WHERE id = ?', (0 if promo['is_active'] else 1, code_id))
    if promo:
        now_on = not promo['is_active']
        log_activity('Admin switched promo code ' + ('on' if now_on else 'off'), user_id=current_user.id, details=promo['code'])
        flash(f"Code {promo['code']} switched {'on' if now_on else 'off'}.", 'success')
    return redirect(url_for('admin.admin_promo_codes'))
