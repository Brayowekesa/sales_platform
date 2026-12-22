"""Customer side of returns: ask to return items from a delivered order (added to orders.bp)."""
from flask import abort, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from shop import alerts, returns
from shop.db import get_db_connection
from shop.delivery import classify_proof_upload, proof_file_path, save_proof_file
from shop.security import log_activity
from shop.views.orders import bp


def _own_order(conn, order_id):
    return conn.execute('SELECT * FROM orders WHERE id = ? AND user_id = ?', (order_id, current_user.id)).fetchone()


@bp.route('/orders/<int:order_id>/return', methods=['GET', 'POST'])
@login_required
def request_return(order_id):
    with get_db_connection() as conn:
        order = _own_order(conn, order_id)
        if not order:
            abort(404)
        ok, why = returns.can_request(conn, order)
        if not ok:
            flash(why or 'You can ask for a return once your order has been delivered.', 'warning')
            return redirect(url_for('orders.order_details', order_id=order_id))
        items = returns.returnable_items(conn, order_id)
    deadline = why
    errors, form = [], request.form
    if request.method == 'POST':
        picked = {}
        for i in items:
            try:
                qty = int(form.get(f'qty_{i["id"]}') or 0)
            except ValueError:
                qty = 0
            if qty > 0:
                picked[i['id']] = min(qty, i['left'])
        reason = form.get('reason', '')
        wants = form.get('wants', '')
        details = (form.get('details') or '').strip()[:1000]
        photos = [f for f in request.files.getlist('photos') if f and f.filename]
        if not picked:
            errors.append('Choose at least one item to return.')
        if reason not in returns.REASON_LABELS:
            errors.append('Choose a reason.')
        if wants not in returns.WANTS:
            errors.append('Choose a refund or a replacement.')
        if len(photos) > returns.MAX_PHOTOS:
            errors.append(f'Add up to {returns.MAX_PHOTOS} photos.')
        bad = [f.filename for f in photos if classify_proof_upload(f) != 'photo']
        if bad:
            errors.append(f"These aren't photos we can open: {', '.join(bad)}. Use JPG or PNG.")
        if reason in returns.PHOTO_NEEDED and not photos:
            errors.append('Add at least one photo that shows the problem, so we can sort it out quickly.')
        if reason in returns.DETAILS_NEEDED and len(details) < 5:
            errors.append('Tell us briefly what is wrong.')
        if not errors:
            names = [save_proof_file(f) for f in photos]     # private folder, GPS/camera data removed
            with get_db_connection() as conn:                             # one transaction, committed at the end
                order = _own_order(conn, order_id)
                ok, why = returns.can_request(conn, order)                # checked again: no double requests
                if ok:
                    rid = returns.create(conn, order, current_user.id, picked, reason, wants, details)
                    conn.executemany('INSERT INTO return_photos (return_id, path) VALUES (?, ?)', [(rid, n) for n in names])
            if not ok:
                flash(why or 'This order can no longer be returned.', 'warning')
                return redirect(url_for('orders.order_details', order_id=order_id))
            log_activity('Customer asked for a return', user_id=current_user.id,
                         details=f'Order ID: {order_id}, return #{rid}, reason: {reason}')
            returns.notify_customer(rid)
            alerts.order_event(order_id, 'return')
            flash("Thanks - we've got your return request and will reply within 1 working day.", 'success')
            return redirect(url_for('orders.order_details', order_id=order_id) + '#returns')
    return render_template('return_request.html', order=order, items=items, errors=errors, form=form,
                           reasons=returns.REASONS, wants=returns.WANTS, details_needed=returns.DETAILS_NEEDED, deadline=deadline,
                           max_photos=returns.MAX_PHOTOS, title=f'Return items from order #{order_id}')


@bp.route('/returns/<int:return_id>/photo/<int:photo_id>')
@login_required
def return_photo(return_id, photo_id):
    """Return photos are private: only the customer who sent them and staff can see them."""
    with get_db_connection() as conn:
        row = conn.execute('''SELECT p.path, r.user_id FROM return_photos p JOIN return_requests r ON r.id = p.return_id
                              WHERE p.id = ? AND p.return_id = ?''', (photo_id, return_id)).fetchone()
    if not row or (row['user_id'] != current_user.id and not current_user.is_admin):
        abort(404)
    path = proof_file_path(row['path'])
    if not path:
        abort(404)
    response = send_file(path, conditional=True, max_age=0)
    response.headers['Cache-Control'] = 'private, no-store'
    return response
