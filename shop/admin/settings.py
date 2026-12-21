"""Admin: shop settings and delivery options."""
import re
from flask import flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from shop.db import get_db_connection
from shop.forms import DeliveryZoneForm, ShopSettingsForm
from shop.helpers import SHOP_SETTING_DEFAULTS, SHOP_SETTING_FIELDS, SITE_NAME, get_shop_settings
from shop import alerts, referrals, reminders, wallet
from shop.notifications import mail_configured, sms_enabled
from shop.payments import mpesa_enabled
from shop.security import admin_required, log_activity

from shop.admin import bp


def _phone_ok(text):
    """A number customers can really call: only digits, spaces, dashes, dots, brackets and a leading +, 9 to 15 digits."""
    return bool(re.fullmatch(r'\+?[\d\s().-]+', text)) and 9 <= len(re.sub(r'\D', '', text)) <= 15


@bp.route('/settings', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_settings():
    form = ShopSettingsForm()
    if form.validate_on_submit():
        errors = []
        cleaned = {}
        for key, label, _ in SHOP_SETTING_FIELDS:
            value = (request.form.get(key) or '').strip()[:300]
            if key in ('map_url', 'facebook', 'instagram', 'tiktok') and value and not re.match(r'^https://', value):
                errors.append(f'{label} must start with https://')
            if key in ('phone', 'whatsapp') and value and not _phone_ok(value):
                errors.append(f'{label}: enter a full phone number, e.g. 0712 345 678.')
            if key == 'returns_days' and value and not value.isdigit():
                errors.append('Return window must be a number of days.')
            if key == 'email' and value and not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', value):
                errors.append('Enter a valid email address.')
            if key == 'cart_reminder_hours' and value and not (value.isdigit() and int(value) <= 168):
                errors.append('Remind after: enter a number of hours from 0 to 168 (0 = off).')
            if key in ('referral_reward', 'referral_min_order') and value and not (value.isdigit() and int(value) <= 100000):
                errors.append(f'{label}: enter a whole number of shillings.')
            if key == 'wallet_max_balance' and value and not (value.isdigit() and int(value) <= 1000000):
                errors.append(f'{label}: enter a whole number of shillings, up to 1,000,000.')
            if key == 'cart_reminder_code' and value:
                value = value.upper()
                with get_db_connection() as conn:
                    if not conn.execute('SELECT 1 FROM promo_codes WHERE code = ?', (value,)).fetchone():
                        errors.append(f'There is no promo code {value}. Create it in Promo codes first, or leave the box empty.')
            if key == 'alert_phones' and value:
                numbers = [n.strip() for n in re.split(r'[,;/\n]+', value) if n.strip()]
                if len(numbers) > alerts.MAX_PHONES or not all(alerts.valid_phone(n) for n in numbers):
                    errors.append(f'Staff phones: enter up to {alerts.MAX_PHONES} phone numbers separated by commas, e.g. 0712 345 678.')
                value = ', '.join(numbers)
            if key == 'alert_email' and value and not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', value):
                errors.append('Email for order alerts: enter a valid email address.')
            if key == 'alert_events':
                picked = [k for k in alerts.EVENT_KEYS if k in request.form.getlist('alert_event')]
                value = ','.join(picked) or 'none'
            if key == 'alert_quiet' and value and not alerts.parse_quiet(value):
                errors.append('Quiet hours: write two hours from 0 to 23, e.g. 22-7 (10pm to 7am), or leave it empty.')
            cleaned[key] = value
        if errors:
            for e in errors:
                flash(e, 'danger')
        else:
            with get_db_connection() as conn:
                conn.executemany('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value',
                                 list(cleaned.items()))
                conn.commit()
            log_activity("Admin updated shop settings", user_id=current_user.id)
            flash('Shop settings saved.', 'success')
            return redirect(url_for('admin.admin_settings'))
    with get_db_connection() as conn:
        saved = {r['key']: r['value'] for r in conn.execute('SELECT key, value FROM settings')}
        reminder_stats = reminders.stats(conn)
        invite_stats = referrals.shop_stats(conn)
        wallet_totals = wallet.shop_totals(conn)
    return render_template('admin/settings.html', form=form, fields=SHOP_SETTING_FIELDS, saved=saved,
                           defaults=SHOP_SETTING_DEFAULTS, mpesa_on=mpesa_enabled(), title='Shop settings',
                           reminder_stats=reminder_stats, can_remind=mail_configured() or sms_enabled(), invite_stats=invite_stats, wallet_totals=wallet_totals,
                           alert_events=alerts.EVENTS, alerts_on=alerts.events_on(saved), alert_channels=alerts.channels())


@bp.route('/settings/test-alert', methods=['POST'])
@login_required
@admin_required
def admin_test_alert():
    settings = get_shop_settings()
    sent = alerts.deliver(f'Test alert - {SITE_NAME}', f'{SITE_NAME}: this is a test order alert. '
                          f'If you got it, new orders will reach you here too.', settings, force=True)
    done = [f"{n} {name}" for name, n in (('SMS', sent['sms']), ('WhatsApp', sent['whatsapp']), ('email', sent['email'])) if n]
    log_activity('Admin sent a test order alert', user_id=current_user.id, details=', '.join(done) or 'nothing sent')
    if done:
        flash(f"Test alert sent: {', '.join(done)}. Check your phone/inbox.", 'success')
    else:
        flash('Nothing was sent: add a staff phone or alert email below and save, and make sure SMS, WhatsApp or email '
              'is set up on the server. The sound on admin pages works without any of these.', 'warning')
    return redirect(url_for('admin.admin_settings') + '#order-alerts')


@bp.route('/alerts/summary')
@login_required
@admin_required
def admin_alerts_summary():
    """Polled by admin pages every 30 seconds: plays a sound and shows a badge for new orders."""
    with get_db_connection() as conn:
        data = alerts.admin_summary(conn)
    data['orders_url'] = url_for('admin.admin_orders')
    resp = jsonify(data)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def _zone_ok(form, zone_id=0):
    """An empty fee must not quietly mean free delivery, and two options with one name confuse customers."""
    ok = True
    if form.kind.data == 'delivery' and form.fee.data is None:
        form.fee.errors = [*form.fee.errors, 'Enter the delivery fee (0 if delivery here is free).']
        ok = False
    with get_db_connection() as conn:
        if conn.execute('SELECT 1 FROM delivery_zones WHERE lower(name) = lower(?) AND id != ?',
                        (form.name.data.strip(), zone_id)).fetchone():
            form.name.errors = [*form.name.errors, 'You already have an option with this name. Edit that one instead.']
            ok = False
    return ok


def _zone_values(form):
    return (form.name.data.strip(), form.kind.data, form.fee.data or 0, form.free_over.data or None,
            (form.eta.data or '').strip() or None, (form.details.data or '').strip() or None,
            form.sort_order.data or 0, 1 if form.is_active.data else 0)


@bp.route('/delivery', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_delivery():
    form = DeliveryZoneForm()
    if form.validate_on_submit() and _zone_ok(form):
        with get_db_connection() as conn:
            conn.execute('INSERT INTO delivery_zones (name, kind, fee, free_over, eta, details, sort_order, is_active, services_cover) '
                         'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)', _zone_values(form))
            has_services = conn.execute('SELECT 1 FROM services WHERE is_active = 1 LIMIT 1').fetchone()
            conn.commit()
        log_activity("Admin added delivery option", user_id=current_user.id, details=form.name.data)
        flash('Delivery option added.', 'success')
        if has_services and form.kind.data == 'delivery':     # goods can go by courier; a technician has to travel there
            flash('Technicians do not go there yet. To take service bookings in this area, tick it in Services, Areas covered.', 'info')
        return redirect(url_for('admin.admin_delivery'))
    with get_db_connection() as conn:
        zones = conn.execute('SELECT * FROM delivery_zones ORDER BY sort_order, id').fetchall()
    return render_template('admin/delivery.html', zones=zones, form=form, editing=None, title='Delivery & Pickup')


@bp.route('/delivery/<int:zone_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_edit_delivery(zone_id):
    with get_db_connection() as conn:
        zone = conn.execute('SELECT * FROM delivery_zones WHERE id = ?', (zone_id,)).fetchone()
    if not zone:
        flash('Delivery option not found.', 'danger')
        return redirect(url_for('admin.admin_delivery'))
    form = DeliveryZoneForm(data={**dict(zone), 'is_active': bool(zone['is_active'])}) if request.method == 'GET' else DeliveryZoneForm()
    if form.validate_on_submit() and _zone_ok(form, zone_id):
        with get_db_connection() as conn:
            conn.execute('UPDATE delivery_zones SET name=?, kind=?, fee=?, free_over=?, eta=?, details=?, sort_order=?, is_active=? WHERE id=?',
                         _zone_values(form) + (zone_id,))
            conn.commit()
        log_activity("Admin edited delivery option", user_id=current_user.id, details=f"ID {zone_id}: {form.name.data}")
        flash('Delivery option saved.', 'success')
        return redirect(url_for('admin.admin_delivery'))
    with get_db_connection() as conn:
        zones = conn.execute('SELECT * FROM delivery_zones ORDER BY sort_order, id').fetchall()
    return render_template('admin/delivery.html', zones=zones, form=form, editing=zone, title='Delivery & Pickup')


@bp.route('/delivery/<int:zone_id>/delete', methods=['POST'])
@login_required
@admin_required
def admin_delete_delivery(zone_id):
    with get_db_connection() as conn:
        conn.execute('DELETE FROM delivery_zones WHERE id = ?', (zone_id,))
        conn.commit()
    log_activity("Admin deleted delivery option", user_id=current_user.id, details=f"ID {zone_id}")
    flash('Delivery option deleted. Past orders keep their delivery details.', 'success')
    return redirect(url_for('admin.admin_delivery'))
