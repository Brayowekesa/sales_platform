"""Saved delivery addresses at /account/addresses: list, add, edit, delete and pick the default.
(Adds its pages to the account blueprint; checkout uses the same addresses in shop/views/orders.py.)"""
from flask import abort, flash, redirect, render_template, url_for
from flask_login import current_user, login_required

from shop import addresses
from shop.db import get_db_connection
from shop.forms import AddressForm
from shop.i18n import t
from shop.security import log_activity
from shop.views.account import bp


def _zone_choices(form):
    with get_db_connection() as conn:
        zones = conn.execute("SELECT id, name FROM delivery_zones WHERE kind = 'delivery' AND is_active = 1 "
                             'ORDER BY sort_order, id').fetchall()
    form.delivery_zone.choices = [('', t('Choose a delivery area'))] + [(str(z['id']), z['name']) for z in zones]


def _values(form):
    lat, lng = addresses.parse_location(form.location.data)
    return {'label': form.label.data, 'contact_name': form.contact_name.data, 'contact_phone': form.contact_phone.data,
            'delivery_zone_id': form.delivery_zone.data, 'address': form.address.data, 'landmark': form.landmark.data,
            'lat': lat, 'lng': lng, 'is_gift': form.is_gift.data}


@bp.route('/account/addresses', endpoint='addresses')
@login_required
def addresses_page():
    with get_db_connection() as conn:
        saved = addresses.list_for(conn, current_user.id)
    return render_template('account/addresses.html', saved=saved, max_addresses=addresses.MAX_PER_USER,
                           title='Saved addresses')


@bp.route('/account/addresses/new', methods=['GET', 'POST'])
@login_required
def address_new():
    form = AddressForm()
    _zone_choices(form)
    with get_db_connection() as conn:
        full = addresses.count(conn, current_user.id) >= addresses.MAX_PER_USER
    if full:
        flash(t('You can save up to {n} addresses. Delete one you no longer use first.', n=addresses.MAX_PER_USER), 'warning')
        return redirect(url_for('account.addresses'))
    if form.validate_on_submit():
        try:
            with get_db_connection() as conn:
                addresses.save(conn, current_user.id, _values(form), replace_same_label=False)
        except addresses.AddressError as e:
            flash(str(e), 'danger')
        else:
            log_activity('Saved address added', user_id=current_user.id)
            flash(t('Address {label} saved.', label=addresses.clean_label(form.label.data)), 'success')
            return redirect(url_for('account.addresses'))
    return render_template('account/address_form.html', form=form, address=None, title='Add an address')


@bp.route('/account/addresses/<int:address_id>/edit', methods=['GET', 'POST'])
@login_required
def address_edit(address_id):
    with get_db_connection() as conn:
        address = addresses.get(conn, current_user.id, address_id)
    if not address:
        abort(404)
    form = AddressForm(data={'label': address['label'], 'contact_name': address['contact_name'],
                             'contact_phone': address['contact_phone'], 'delivery_zone': str(address['delivery_zone_id'] or ''),
                             'address': address['address'], 'landmark': address['landmark'], 'is_gift': bool(address['is_gift']),
                             'location': f"{address['lat']:.6f},{address['lng']:.6f}" if address['lat'] is not None and address['lng'] is not None else ''})
    _zone_choices(form)
    if form.validate_on_submit():
        try:
            with get_db_connection() as conn:
                addresses.save(conn, current_user.id, _values(form), address_id=address_id)
        except addresses.AddressError as e:
            flash(str(e), 'danger')
        else:
            log_activity('Saved address changed', user_id=current_user.id, details=f'Address ID: {address_id}')
            flash('Address updated.', 'success')
            return redirect(url_for('account.addresses'))
    return render_template('account/address_form.html', form=form, address=address, title='Edit address')


@bp.route('/account/addresses/<int:address_id>/delete', methods=['POST'])
@login_required
def address_delete(address_id):
    with get_db_connection() as conn:
        done = addresses.delete(conn, current_user.id, address_id)
    if not done:
        abort(404)
    log_activity('Saved address deleted', user_id=current_user.id, details=f'Address ID: {address_id}')
    flash('Address deleted.', 'success')
    return redirect(url_for('account.addresses'))


@bp.route('/account/addresses/<int:address_id>/default', methods=['POST'])
@login_required
def address_default(address_id):
    with get_db_connection() as conn:
        done = addresses.set_default(conn, current_user.id, address_id)
    if not done:
        abort(404)
    flash('Checkout will pick this address first.', 'success')
    return redirect(url_for('account.addresses'))
