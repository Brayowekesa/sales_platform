"""Admin: riders and technicians - who has which jobs, the cash they hold, and recording what they hand in. See shop/team.py."""
from urllib.parse import quote

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop import services as SV, team
from shop.admin import bp
from shop.db import get_db_connection
from shop.helpers import SITE_NAME
from shop.security import admin_required, log_activity


def _person(conn, kind, person_id):
    return team.person(conn, kind, person_id) or abort(404)


def _back(kind, person_id):
    return redirect(url_for('admin.admin_team_person', kind=kind, person_id=person_id))


@bp.route('/team')
@login_required
@admin_required
def admin_team():
    with get_db_connection() as conn:
        people = team.everyone(conn)
    editing = next((p for p in people if p['kind'] == team.RIDER and p['id'] == request.args.get('edit', type=int)), None)
    return render_template('admin/team.html', people=people, editing=editing, mask=SV.mask_phone,
                           held=sum(p['cash'] for p in people), holders=sum(1 for p in people if p['cash']), title='Riders and cash')


@bp.route('/team/riders', methods=['POST'])
@bp.route('/team/riders/<int:rider_id>', methods=['POST'])
@login_required
@admin_required
def admin_save_rider(rider_id=None):
    try:
        with get_db_connection() as conn:
            name = team.save_rider(conn, rider_id, request.form.get('name'), request.form.get('phone'), request.form.get('is_active', '1') == '1')
    except team.TeamError as e:
        flash(str(e), 'danger')
        return redirect(url_for('admin.admin_team', edit=rider_id, _anchor='add'))
    log_activity('Admin saved a rider', user_id=current_user.id, details=name)
    flash(f'{name} saved.', 'success')
    return redirect(url_for('admin.admin_team'))


@bp.route('/team/<kind>/<int:person_id>')
@login_required
@admin_required
def admin_team_person(kind, person_id):
    with get_db_connection() as conn:
        p = _person(conn, kind, person_id)
        cash = team.cash_lines(conn, kind, person_id)
        jobs = team.open_jobs(conn, kind, person_id)
        done = team.done_jobs(conn, kind, person_id)
        handins = team.handins(conn, kind, person_id)
        claims = team.claims(conn, person_id) if kind == team.RIDER else []
    link = team.link_url(p) if p['is_active'] else None
    text = f"Hi {p['name'].split()[0]}, this is your private page for {SITE_NAME}: your jobs and the cash to hand in. Keep it to yourself. {link}"
    return render_template('admin/team_person.html', p=p, label=team.KINDS[kind], cash=cash, held=team.money(sum(x['amount'] for x in cash)),
                           jobs=jobs, done=done, handins=handins, claims=claims, link=link, link_days=team.LINK_DAYS, done_days=team.DONE_DAYS,
                           wa=f"https://wa.me/{SV.whatsapp_number(p['phone'])}?text={quote(text)}", title=p['name'])


@bp.route('/team/<kind>/<int:person_id>/cash', methods=['POST'])
@login_required
@admin_required
def admin_team_cash(kind, person_id):
    """Cash handed in: all of it, or a part."""
    try:
        with get_db_connection() as conn:
            p = _person(conn, kind, person_id)
            amount, left = team.hand_in(conn, kind, person_id, request.form.get('amount'), current_user.id, current_user.username,
                                        seen=request.form.get('seen'), note=request.form.get('note'))
    except (team.TeamError, SV.BookingError) as e:
        flash(str(e), 'danger')
        return _back(kind, person_id)
    log_activity('Admin took in cash', user_id=current_user.id, details=f"{p['name']} ({kind}), KSh {amount:,.2f}, left KSh {left:,.2f}")
    flash(f"KSh {amount:,.0f} received from {p['name']}. " + (f'KSh {left:,.0f} is still with them.' if left else 'Nothing left to hand in.'), 'success')
    return _back(kind, person_id)


@bp.route('/team/<kind>/<int:person_id>/fix', methods=['POST'])
@login_required
@admin_required
def admin_team_fix(kind, person_id):
    """Owner only: cash counted against them by mistake, or an order they say was paid straight to the shop."""
    job_id, seen, answer = request.form.get('job_id', type=int), request.form.get('seen'), request.form.get('answer')
    try:
        with get_db_connection() as conn:
            p = _person(conn, kind, person_id)
            if answer in ('arrived', 'cash'):
                amount = team.answer_claim(conn, person_id if kind == team.RIDER else None, job_id, answer == 'arrived')
            else:
                amount = team.not_with_them(conn, kind, person_id, job_id, request.form.get('reason'), current_user.id,
                                            current_user.username, seen=seen)
    except team.TeamError as e:
        flash(str(e), 'danger')
        return _back(kind, person_id)
    log_activity('Admin corrected cash with staff', user_id=current_user.id, details=f"{p['name']} ({kind}), job {job_id}, KSh {amount:,.2f}, {answer or 'not with them'}")
    if answer in ('arrived', 'cash'):
        flash('Checked: the shop has this money.' if answer == 'arrived' else f"KSh {amount:,.0f} is now counted as cash with {p['name']}.", 'success')
        return _back(kind, person_id)
    flash(f"KSh {amount:,.0f} taken off {p['name']}'s cash."
          + (' The job is back to "not paid yet".' if kind == team.TECHNICIAN else ' The order stays paid.'), 'success')
    return _back(kind, person_id)


@bp.route('/team/<kind>/<int:person_id>/new-link', methods=['POST'])
@login_required
@admin_required
def admin_team_link(kind, person_id):
    with get_db_connection() as conn:
        p = _person(conn, kind, person_id)
        team.new_link(conn, kind, person_id)
    log_activity('Admin made a new My jobs link', user_id=current_user.id, details=f"{p['name']} ({kind})")
    flash(f"New link made. The old one no longer works: send {p['name']} the new one.", 'success')
    return _back(kind, person_id)


@bp.route('/orders/<int:order_id>/rider', methods=['POST'])
@login_required
@admin_required
def admin_order_rider(order_id):
    """Give an order that is out for delivery to a rider, or to another one."""
    try:
        with get_db_connection() as conn:
            rider_id = request.form.get('rider_id', type=int)
            changed, before = team.assign_rider(conn, order_id, rider_id)
    except team.TeamError as e:
        flash(str(e), 'warning')
        return redirect(url_for('admin.admin_order_details', order_id=order_id))
    if changed:
        team.tell_riders(order_id, before)
        log_activity('Admin changed the rider', user_id=current_user.id, details=f'Order ID: {order_id}, rider ID: {rider_id}')
        flash('Rider saved. A link you sent before no longer works.' if rider_id else 'No rider on this order now. Their link no longer works.', 'success')
    return redirect(url_for('admin.admin_order_details', order_id=order_id, _anchor='delivery'))
