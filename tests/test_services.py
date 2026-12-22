"""Services: booking TV mounting and repairs, the deposit by M-Pesa or wallet, the technician's job link with
the PIN, repair quotes, moving and cancelling with the free-before-6-pm rule, and the admin pages."""
import json
import re
from datetime import datetime, timedelta

import pytest

from shop import booking_payments as BP, services as SV
from shop.db import get_db_connection
from shop.extensions import mail
from tests.conftest import fake_png


@pytest.fixture
def shop(app, db):
    """The starter services switched on with prices, two areas covered, a technician, a bracket add-on.
    Fixed-price jobs take their deposit here (the shop's default is to pay after the job; see test_fixed_jobs_pay_after)."""
    c = db()
    c.execute("INSERT INTO settings (key, value) VALUES ('svc_fixed_upfront', 'deposit')")
    opts = json.dumps([{'label': 'Up to 43"', 'price': 2000}, {'label': '50" to 65"', 'price': 3000}, {'label': '75" and up', 'price': 4500}])
    c.execute("UPDATE services SET is_active = 1, upfront = 500, options = ?, price = 2000, addon_product_id = 3 WHERE slug = 'tv-wall-mounting'", (opts,))
    c.execute("UPDATE services SET is_active = 1, upfront = 500, price = 1500 WHERE slug = 'tv-setup'")
    c.execute("UPDATE services SET is_active = 1, upfront = 800 WHERE slug IN ('tv-repair', 'appliance-repair')")
    c.execute("UPDATE delivery_zones SET services_cover = 0 WHERE name = 'Greater Nairobi'")
    c.execute("UPDATE delivery_zones SET travel_fee = 200 WHERE name = 'Nairobi suburbs'")
    ids = {r[1]: r[0] for r in c.execute('SELECT id, slug FROM services').fetchall()}
    c.execute("INSERT INTO technicians (name, phone, service_ids) VALUES ('Brian Otieno', '0733000205', ?)",
              (','.join(str(i) for i in ids.values()),))
    c.execute("INSERT INTO technicians (name, phone, service_ids) VALUES ('Joseph Kamau', '0722000410', ?)",
              (','.join(str(i) for i in ids.values()),))
    c.commit()
    zones = {r[1]: r[0] for r in c.execute("SELECT id, name FROM delivery_zones").fetchall()}
    return {'services': ids, 'zones': zones}


@pytest.fixture
def stk(monkeypatch):
    sent = []

    def push(amount, phone, order_id, booking_id=None):
        sent.append((amount, phone, booking_id))
        return {'ResponseCode': '0', 'CheckoutRequestID': f'ws_B_{booking_id}_{len(sent)}'}
    monkeypatch.setattr(BP, 'lipa_na_mpesa_stk_push', push)
    return sent


def free_day(app, slug='tv-wall-mounting', skip=0):
    with app.app_context(), get_db_connection() as conn:
        avail = SV.availability(conn, SV.get_service(conn, slug))
    return SV.first_free_days(avail, 10)[skip]


def form(shop, app, **over):
    d = {'option': '50" to 65"', 'addon': '0', 'contact_name': 'Grace Wanjiru', 'contact_phone': '0712345678',
         'zone': str(shop['zones']['Nairobi suburbs']), 'address': 'Kahawa West, Kamiti Road', 'landmark': 'Green gate',
         'day': free_day(app), 'slot': '12-16', 'pay': 'deposit', 'mpesa_phone': '0712345678'}
    d.update(over)
    return d


def callback(client, booking_id, checkout_id, code=0, amount=500, receipt='SLK4H7X2PQ'):
    from shop.payments import booking_callback_signature
    with client.application.app_context():
        sig = booking_callback_signature(booking_id)
    body = {'Body': {'stkCallback': {'ResultCode': code, 'CheckoutRequestID': checkout_id, 'ResultDesc': 'ok',
                                     'CallbackMetadata': {'Item': [{'Name': 'Amount', 'Value': amount},
                                                                   {'Name': 'MpesaReceiptNumber', 'Value': receipt}]}}}}
    return client.post(f'/mpesa_callback?booking_id={booking_id}&sig={sig}', json=body)


def booking(db, booking_id):
    cur = db().execute('SELECT * FROM service_bookings WHERE id = ?', (booking_id,))
    row = cur.fetchone()
    return dict(zip([d[0] for d in cur._cursor.description], row))


def last_booking(db):
    return db().execute('SELECT MAX(id) FROM service_bookings').fetchone()[0]


# ------------------------------------------------------------------ catalogue and pages
def test_starter_services_are_hidden_until_priced(app, client=None):
    c = app.test_client()
    page = c.get('/services').data
    assert b'coming soon' in page
    assert c.get('/services/tv-wall-mounting/book').status_code == 404


def test_services_page_and_booking_form(app, shop):
    c = app.test_client()
    page = c.get('/services').data.decode()
    assert 'TV wall mounting' in page and 'From <strong>KSh 2,000' in page and 'Quote after check' in page
    assert 'Call-out <strong>KSh 800' in page and 'Small deposit, the rest after the job' in page
    form_page = c.get('/services/tv-wall-mounting/book').data.decode()
    assert 'Booking as a guest' in form_page and 'Pay KSh 500 deposit and book' in form_page
    assert 'Greater Nairobi (not covered yet)' in form_page and 'Cotton T-Shirt' in form_page     # the add-on product
    assert 'Pick a date' in form_page and 'Sundays closed' in form_page


# ------------------------------------------------------------------ booking and paying the deposit
def test_guest_books_pays_deposit_by_mpesa(app, db, shop, stk):
    c = app.test_client()
    r = c.post('/services/tv-wall-mounting/book', data=form(shop, app))
    b_id = last_booking(db)
    assert r.status_code == 302 and f'/bookings/{b_id}/pay' in r.location
    b = booking(db, b_id)
    assert b['status'] == 'held' and b['upfront_due'] == 500 and b['option_price'] == 3000 and b['travel_fee'] == 200
    assert stk == [(500, '0712345678', b_id)]
    assert b'Check your phone' in c.get(f'/bookings/{b_id}/pay').data
    assert c.get(f'/bookings/{b_id}/pay-status').json['held'] is True
    assert app.test_client().get(f'/bookings/{b_id}').status_code == 302          # another browser: not theirs

    assert callback(c, b_id, f'ws_B_{b_id}_1').status_code == 200
    b = booking(db, b_id)
    assert b['status'] == 'requested' and b['amount_paid'] == 500 and b['payment_status'] == 'upfront_paid'
    page = c.get(f'/bookings/{b_id}?new=1').data.decode()
    assert "You're booked" in page and 'Deposit KSh 500 paid' in page and 'KSh 2,700' in page      # 3000 + 200 - 500
    assert callback(c, b_id, f'ws_B_{b_id}_1').status_code == 200                  # Safaricom sends it again
    assert booking(db, b_id)['amount_paid'] == 500


def test_callback_needs_the_signature(app, db, shop, stk):
    c = app.test_client()
    c.post('/services/tv-wall-mounting/book', data=form(shop, app))
    b_id = last_booking(db)
    r = c.post(f'/mpesa_callback?booking_id={b_id}&sig=forged', json={'Body': {'stkCallback': {'ResultCode': 0}}})
    assert r.status_code == 403 and booking(db, b_id)['status'] == 'held'


def test_failed_prompt_shows_try_again_and_wallet(app, db, shop, stk, login):
    c = db()
    c.execute("INSERT INTO wallet_entries (user_id, amount, kind, note) VALUES (2, 650, 'topup', 'x')")
    c.commit()
    jane = login('jane', 'janepass')
    jane.post('/services/tv-wall-mounting/book', data=form(shop, app))
    b_id = last_booking(db)
    callback(jane, b_id, f'ws_B_{b_id}_1', code=1032)
    page = jane.get(f'/bookings/{b_id}/pay').data.decode()
    assert "didn't go through" in page and 'Use my shop wallet (KSh 650)' in page
    jane.post(f'/bookings/{b_id}/pay', data={'how': 'wallet'})
    b = booking(db, b_id)
    assert b['status'] == 'requested' and b['wallet_used'] == 500 and b['upfront_method'] == 'wallet'
    assert db().execute('SELECT SUM(amount) FROM wallet_entries WHERE user_id = 2').fetchone()[0] == 150


def test_wallet_pays_the_deposit_straight_away(app, db, shop, stk, login):
    c = db()
    c.execute("INSERT INTO wallet_entries (user_id, amount, kind, note) VALUES (2, 1000, 'topup', 'x')")
    c.commit()
    jane = login('jane', 'janepass')
    assert b'Use my shop wallet' in jane.get('/services/tv-wall-mounting/book').data
    r = jane.post('/services/tv-wall-mounting/book', data=form(shop, app, pay='wallet'))
    b_id = last_booking(db)
    assert 'new=1' in r.location and not stk
    assert booking(db, b_id)['status'] == 'requested' and booking(db, b_id)['amount_paid'] == 500


def test_mpesa_off_no_deposit_and_the_shop_confirms(app, db, shop, stk):
    app.config['MPESA_ENABLED'] = False
    c = app.test_client()
    page = c.get('/services/tv-wall-mounting/book').data.decode()
    assert 'Pay after the job' in page and 'Waiting for the shop to confirm' in page and 'Pay KSh' not in page
    r = c.post('/services/tv-wall-mounting/book', data=form(shop, app, pay='deposit'))
    b = booking(db, last_booking(db))
    assert 'new=1' in r.location and not stk
    assert b['status'] == 'requested' and b['upfront_due'] == 0 and b['upfront_method'] == 'none'
    assert 'Waiting for the shop to confirm' in c.get(f"/bookings/{b['id']}").data.decode()


def test_area_not_covered_and_closed_days_and_full_slots(app, db, shop, stk):
    c = app.test_client()
    r = c.post('/services/tv-wall-mounting/book', data=form(shop, app, zone=str(shop['zones']['Greater Nairobi'])))
    assert r.status_code == 400 and b"don&#39;t cover Greater Nairobi" in r.data
    sunday = SV.today() + timedelta(days=(6 - SV.today().weekday()) or 7)
    r = c.post('/services/tv-wall-mounting/book', data=form(shop, app, day=sunday.isoformat()))
    assert r.status_code == 400 and b'closed' in r.data
    r = c.post('/services/tv-wall-mounting/book', data=form(shop, app, day=SV.today().isoformat()))
    assert r.status_code == 400 and b'You can book from' in r.data
    # one job per slot: the second booking for the same time is refused
    d = db()
    d.execute("UPDATE services SET jobs_per_slot = 1 WHERE slug = 'tv-wall-mounting'")
    d.commit()
    day = free_day(app)
    assert app.test_client().post('/services/tv-wall-mounting/book', data=form(shop, app, day=day, contact_phone='0711111111')).status_code == 302
    r = app.test_client().post('/services/tv-wall-mounting/book', data=form(shop, app, day=day, contact_phone='0722222222'))
    assert r.status_code == 400 and b'was just taken' in r.data


def test_double_tap_makes_one_booking(app, db, shop, stk):
    c = app.test_client()
    data = form(shop, app, token='same-page-token')
    c.post('/services/tv-wall-mounting/book', data=data)
    r = c.post('/services/tv-wall-mounting/book', data=data)
    assert r.status_code == 302 and db().execute('SELECT COUNT(*) FROM service_bookings').fetchone()[0] == 1


def test_unpaid_held_slot_expires(app, db, shop, stk):
    c = app.test_client()
    c.post('/services/tv-wall-mounting/book', data=form(shop, app))
    b_id = last_booking(db)
    d = db()
    d.execute("UPDATE service_bookings SET hold_until = '2000-01-01 00:00:00' WHERE id = ?", (b_id,))
    d.execute("UPDATE booking_payments SET created_at = '2000-01-01 00:00:00'")
    d.commit()
    with app.app_context():
        assert BP.expire_holds() == 1
    assert booking(db, b_id)['status'] == 'expired'
    # money that arrives afterwards is owed back
    callback(c, b_id, f'ws_B_{b_id}_1')
    b = booking(db, b_id)
    assert b['refund_due'] == 500 and b['payment_status'] == 'refund_due'


# ------------------------------------------------------------------ the shop confirms, the technician finishes
def _requested(app, db, shop, stk, client=None, **over):
    c = client or app.test_client()
    c.post('/services/tv-wall-mounting/book', data=form(shop, app, **over))
    b_id = last_booking(db)
    callback(c, b_id, f'ws_B_{b_id}_1')
    return c, b_id


def _job_path(admin, b_id):
    page = admin.get(f'/admin/bookings/{b_id}').data.decode()
    return re.search(r'id="job-link" value="([^"]+)"', page).group(1).replace('http://localhost', '')


def test_assign_job_link_pin_and_cash(app, db, shop, stk, login):
    customer, b_id = _requested(app, db, shop, stk)
    admin = login('admin', 'adminpass')
    assert b'Confirm and assign' in admin.get('/admin/bookings').data
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '1'})
    b = booking(db, b_id)
    assert b['status'] == 'confirmed' and re.fullmatch(r'\d{4}', b['job_pin'])
    assert b['job_pin'].encode() in customer.get(f'/bookings/{b_id}').data

    path = _job_path(admin, b_id)
    tech = app.test_client()
    page = tech.get(path).data.decode()
    assert 'Grace Wanjiru' in page and 'Collect after the job' in page and 'KSh 2,700' in page and 'On my way' in page
    tech.post(path, data={'action': 'on_way'})
    tech.post(path, data={'action': 'arrived'})
    assert booking(db, b_id)['status'] == 'arrived'
    wrong = '0000' if b['job_pin'] != '0000' else '1111'
    assert b'PIN is not right' in tech.post(path, data={'action': 'finish', 'pin': wrong, 'paid_by': 'cash'}).data
    assert b'Job done' in tech.post(path, data={'action': 'finish', 'pin': b['job_pin'], 'paid_by': 'cash'}).data
    b = booking(db, b_id)
    assert b['status'] == 'done' and b['done_with_pin'] == 1 and b['cash_to_confirm'] == 2700
    assert b'Confirm cash' in admin.get('/admin/bookings').data
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'confirm_cash'})
    b = booking(db, b_id)
    assert b['amount_paid'] == 3200 and b['cash_to_confirm'] == 0 and b['payment_status'] == 'paid'


def test_new_technician_retires_the_old_link(app, db, shop, stk, login):
    _, b_id = _requested(app, db, shop, stk)
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '1'})
    old = _job_path(admin, b_id)
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '2'})
    assert app.test_client().get(old).status_code == 410
    new = _job_path(admin, b_id)
    assert new != old and b'Joseph Kamau' not in app.test_client().get(new).data
    assert app.test_client().get(new).status_code == 200


def test_no_pin_staff_confirm_by_phone(app, db, shop, stk, login):
    _, b_id = _requested(app, db, shop, stk)
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '1'})
    path = _job_path(admin, b_id)
    tech = app.test_client()
    tech.post(path, data={'action': 'arrived'})
    tech.post(path, data={'action': 'no_pin'})
    assert b'Call to confirm done' in admin.get('/admin/bookings').data
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'finish_phone', 'reason': 'Called Grace, TV is up'})
    b = booking(db, b_id)
    assert b['status'] == 'done' and b['done_with_pin'] == 0 and b['staff_call'] is None


# ------------------------------------------------------------------ repairs
def test_repair_quote_accept_and_decline(app, db, shop, stk, login):
    c = app.test_client()
    data = form(shop, app, item='Samsung 55" TV', problem='No picture, sound works', option='', day=free_day(app, 'tv-repair'))
    c.post('/services/tv-repair/book', data=data)
    b_id = last_booking(db)
    assert stk[-1][0] == 800
    callback(c, b_id, f'ws_B_{b_id}_1', amount=800)
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '2'})
    path = _job_path(admin, b_id)
    tech = app.test_client()
    tech.post(path, data={'action': 'arrived'})
    assert b'Write the quote' in tech.get(path).data
    assert b'Mark job done' not in tech.get(path).data                    # no finishing a repair before the quote
    tech.post(path + '/quote', data={'found': 'Failed backlight strip', 'line_label': ['Labour', 'Backlight strip'],
                                     'line_kind': ['labour', 'part'], 'line_amount': ['1500', '2300'], 'where': 'here',
                                     'warranty_work': '30 days', 'warranty_part': '3 months', 'answer': 'send'})
    b = booking(db, b_id)
    assert b['quote_status'] == 'sent' and b['quote_total'] == 3800
    page = c.get(f'/bookings/{b_id}').data.decode()
    assert 'Your repair quote' in page and 'Backlight strip' in page and 'KSh 3,200' in page    # 3800 + 200 travel - 800
    c.post(f'/bookings/{b_id}/quote', data={'answer': 'accept'})
    b = booking(db, b_id)
    assert b['quote_status'] == 'accepted' and b['status'] == 'arrived'
    r = tech.post(path, data={'action': 'finish', 'pin': b['job_pin'], 'paid_by': 'mpesa'})
    assert b'Job done' in r.data and booking(db, b_id)['status'] == 'done'
    assert SV.balance({**booking(db, b_id), 'kind': 'repair'}) == 3200

    # a second repair, declined in person: the call-out pays for the check
    c.post('/services/tv-repair/book', data=dict(data, slot='8-12', contact_phone='0711000111'))
    b2 = last_booking(db)
    callback(c, b2, f'ws_B_{b2}_{len(stk)}', amount=800, receipt='RCPT2')
    admin.post(f'/admin/bookings/{b2}/action', data={'action': 'assign', 'technician_id': '2'})
    path2 = _job_path(admin, b2)
    tech.post(path2, data={'action': 'arrived'})
    tech.post(path2 + '/quote', data={'line_label': ['Labour'], 'line_kind': ['labour'], 'line_amount': ['900'], 'where': 'here', 'answer': 'declined'})
    b = booking(db, b2)
    assert b['status'] == 'declined' and b['payment_status'] == 'paid'


def test_big_quote_waits_for_the_shop(app, db, shop, stk, login):
    c = app.test_client()
    c.post('/services/tv-repair/book', data=form(shop, app, item='LG TV', problem='Dead', option='', day=free_day(app, 'tv-repair')))
    b_id = last_booking(db)
    callback(c, b_id, f'ws_B_{b_id}_1', amount=800)
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '2'})
    path = _job_path(admin, b_id)
    tech = app.test_client()
    tech.post(path, data={'action': 'arrived'})
    tech.post(path + '/quote', data={'line_label': ['New panel'], 'line_kind': ['part'], 'line_amount': ['45000'], 'where': 'part', 'answer': 'send'})
    assert booking(db, b_id)['quote_status'] == 'check'
    assert b'Check the quote' in admin.get('/admin/bookings').data
    assert b'Your repair quote' not in c.get(f'/bookings/{b_id}').data
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'approve_quote'})
    assert booking(db, b_id)['quote_status'] == 'sent'
    # accepted with a part to order: part ordered -> arrived -> the customer books the return visit
    c.post(f'/bookings/{b_id}/quote', data={'answer': 'accept'})
    assert booking(db, b_id)['status'] == 'part_ordered'
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'order_part', 'expected': (SV.today() + timedelta(days=3)).isoformat()})
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'part_arrived'})
    assert booking(db, b_id)['status'] == 'return_visit'
    assert b'Book return visit' in admin.get('/admin/bookings').data
    assert b'Pick a day for the return visit' in c.get(f'/bookings/{b_id}').data
    day = free_day(app, 'tv-repair', skip=1)
    c.post(f'/bookings/{b_id}/change', data={'action': 'move', 'day': day, 'slot': '8-12'})
    b = booking(db, b_id)
    assert b['status'] == 'confirmed' and b['return_visit'] == 1 and b['day'] == day
    tech.post(path, data={'action': 'arrived'})
    assert b'Mark job done' in tech.get(path).data


# ------------------------------------------------------------------ moving and cancelling
def _at(monkeypatch, local):
    monkeypatch.setattr(SV, 'now_local', lambda: local.replace(tzinfo=SV.SHOP_TZ))


def test_cancel_before_6pm_refunds_to_wallet(app, db, shop, stk, login, monkeypatch):
    jane = login('jane', 'janepass')
    _, b_id = _requested(app, db, shop, stk, client=jane, day=free_day(app, skip=2))   # far enough to beat the cutoff at any hour
    page = jane.get(f'/bookings/{b_id}/change').data.decode()
    assert 'moving and cancelling are free' in page and 'Cancel and refund to wallet' in page
    jane.post(f'/bookings/{b_id}/change', data={'action': 'cancel', 'reason': 'time'})
    b = booking(db, b_id)
    assert b['status'] == 'cancelled' and b['refunded_amount'] == 500 and b['payment_status'] == 'refunded'
    assert db().execute("SELECT amount FROM wallet_entries WHERE user_id = 2 AND kind = 'service_refund'").fetchone()[0] == 500


def test_after_6pm_move_once_and_deposit_kept(app, db, shop, stk, login, monkeypatch):
    jane = login('jane', 'janepass')
    _, b_id = _requested(app, db, shop, stk, client=jane)
    day = SV.parse_day(booking(db, b_id)['day'])
    _at(monkeypatch, datetime.combine(day - timedelta(days=1), datetime.min.time()).replace(hour=19))
    page = jane.get(f'/bookings/{b_id}/change').data.decode()
    assert 'You can still move once' in page and 'Kept by the shop' in page
    new_day = free_day(app, skip=3)
    jane.post(f'/bookings/{b_id}/change', data={'action': 'move', 'day': new_day, 'slot': '8-12'})
    b = booking(db, b_id)
    assert b['day'] == new_day and b['moves'] == 1
    r = jane.post(f'/bookings/{b_id}/change', data={'action': 'move', 'day': free_day(app, skip=4), 'slot': '8-12'}, follow_redirects=True)
    assert b'already moved this booking once' in r.data
    jane.post(f'/bookings/{b_id}/change', data={'action': 'cancel'})
    b = booking(db, b_id)
    assert b['status'] == 'cancelled' and b['refunded_amount'] == 0 and b['refund_due'] == 0     # the deposit is kept


def test_guest_cancel_is_owed_by_mpesa_and_only_the_owner_records_it(app, db, shop, stk, login):
    c, b_id = _requested(app, db, shop, stk, day=free_day(app, skip=2))
    c.post(f'/bookings/{b_id}/change', data={'action': 'cancel'})
    b = booking(db, b_id)
    assert b['refund_due'] == 500 and b['payment_status'] == 'refund_due'
    d = db()
    d.execute("INSERT INTO users (username, email, password_hash, is_admin, confirmed, role) SELECT 'wanjiru', 'w@x.com', password_hash, 1, 1, 'manager' FROM users WHERE username = 'admin'")
    d.commit()
    manager = login('wanjiru', 'adminpass')
    assert b'Send refund' in manager.get('/admin/bookings').data
    manager.post(f'/admin/bookings/{b_id}/action', data={'action': 'mpesa_refund', 'amount': '500', 'reference': 'SLR1234567'})
    assert booking(db, b_id)['refund_due'] == 500
    owner = login('admin', 'adminpass')
    owner.post(f'/admin/bookings/{b_id}/action', data={'action': 'mpesa_refund', 'amount': '500', 'reference': 'SLR1234567'})
    b = booking(db, b_id)
    assert b['refund_due'] == 0 and b['refunded_amount'] == 500 and b['payment_status'] == 'refunded'


# ------------------------------------------------------------------ admin pages and roles
def test_admin_pages_render_and_roles(app, db, shop, stk, login):
    _requested(app, db, shop, stk)
    admin = login('admin', 'adminpass')
    for path in ('/admin/bookings', '/admin/bookings?tab=all', '/admin/bookings?tab=today', '/admin/services', '/admin/services/1',
                 '/admin/services/new', '/admin/technicians', '/admin/technicians?edit=1', '/admin/bookings/new',
                 f'/admin/bookings/{last_booking(db)}'):
        r = admin.get(path)
        assert r.status_code == 200, path
    side = admin.get('/admin/bookings').data.decode()
    assert 'nav-group-label' in side and 'Technicians' in side and re.search(r'Bookings</span><span class="nav-badge"[^>]*>1<', side)

    d = db()
    d.execute("INSERT INTO users (username, email, password_hash, is_admin, confirmed, role) SELECT 'pat', 'p@x.com', password_hash, 1, 1, 'packer' FROM users WHERE username = 'admin'")
    d.execute("INSERT INTO users (username, email, password_hash, is_admin, confirmed, role) SELECT 'mo', 'm@x.com', password_hash, 1, 1, 'manager' FROM users WHERE username = 'admin'")
    d.commit()
    packer = login('pat', 'adminpass')
    assert packer.get('/admin/bookings').status_code == 302 and b'Bookings' not in packer.get('/admin/orders').data
    manager = login('mo', 'adminpass')
    assert manager.get('/admin/bookings').status_code == 200
    assert manager.get('/admin/services').status_code == 200 and manager.get('/admin/technicians').status_code == 302


def test_admin_edits_prices_rules_and_areas(app, db, shop, login):
    admin = login('admin', 'adminpass')
    admin.post('/admin/services/1', data={'name': 'TV wall mounting', 'kind': 'fixed', 'option_label': ['Small', 'Big', '', ''],
                                          'option_price': ['2500', '3500', '', ''], 'upfront': '700', 'duration_hours': '1.5',
                                          'jobs_per_slot': '4', 'is_active': '1', 'match_words': 'TV'})
    s = db().execute("SELECT options, upfront, price, duration_minutes FROM services WHERE id = 1").fetchone()
    assert json.loads(s[0]) == [{'label': 'Small', 'price': 2500.0}, {'label': 'Big', 'price': 3500.0}] and s[1:] == (700, 2500, 90)
    admin.post('/admin/services', data={'what': 'rules', 'svc_slots': '9-13, 14-18', 'svc_ahead_days': '14', 'svc_earliest_days': '1',
                                        'svc_cutoff_hour': '17', 'svc_hold_minutes': '10', 'svc_quote_limit': '0', 'svc_guarantee_days': '30',
                                        'svc_closed_dates': '2026-12-25'})
    with app.test_request_context():
        r = SV.rules()
    assert r['slots'] == ['9-13', '14-18'] and r['closed_weekdays'] == set() and r['cutoff_hour'] == 17
    zone = shop['zones']['Greater Nairobi']
    admin.post('/admin/services', data={'what': 'areas', f'cover_{zone}': '1', f'travel_{zone}': '350'})
    assert db().execute('SELECT services_cover, travel_fee FROM delivery_zones WHERE id = ?', (zone,)).fetchone() == (1, 350)
    admin.post('/admin/technicians', data={'name': 'Kelvin M', 'phone': '0700000918', 'service_ids': ['1']})
    assert db().execute("SELECT service_ids FROM technicians WHERE name = 'Kelvin M'").fetchone()[0] == '1'


def test_staff_adds_a_phone_booking(app, db, shop, login):
    admin = login('admin', 'adminpass')
    r = admin.post('/admin/bookings/new', data={'service_id': '2', 'contact_name': 'Peter Odhiambo', 'contact_phone': '0711222333',
                                                'zone': str(shop['zones']['Nairobi CBD']), 'address': 'Moi Ave', 'day': free_day(app),
                                                'slot': '8-12'})
    b = booking(db, last_booking(db))
    assert r.status_code == 302 and b['status'] == 'requested' and b['upfront_method'] == 'staff' and b['option_price'] == 1500


def test_delivered_order_offers_install_and_repair(app, db, shop, login, checkout_details):
    c = db()
    c.execute("UPDATE products SET name = 'Vitron 55\" Smart TV' WHERE id = 1")
    c.commit()
    jane = login('jane', 'janepass')
    jane.post('/cart/add/1', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    order_id = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    c.execute("UPDATE orders SET status = 'Delivered' WHERE id = ?", (order_id,))
    c.commit()
    page = jane.get(f'/orders/{order_id}').data.decode()
    assert 'Get it installed' in page and 'Request a repair' in page
    link = re.search(r'href="(/services/tv-wall-mounting/book\?order=\d+)"', page).group(1)
    form_page = jane.get(link).data.decode()
    assert 'Vitron 55' in form_page and re.search(r'value="50&#34; to 65&#34;" data-price="3000(\.0)?" checked', form_page)


def test_migrations_merged_out_of_order_still_run(app, db):
    """34 (PR #59) merged after 35 is applied: init_db runs the missing one instead of skipping it."""
    from shop import db as shop_db
    ran = []
    c = db()
    c.execute('DELETE FROM schema_version WHERE version = 33')
    c.commit()
    with app.app_context():
        original = dict((n, f) for n, _, f in shop_db.MIGRATIONS)
        shop_db.MIGRATIONS[:] = [(n, d, (lambda conn, n=n: ran.append(n)) if n == 33 else f) for n, d, f in shop_db.MIGRATIONS]
        try:
            shop_db.init_db()
        finally:
            shop_db.MIGRATIONS[:] = [(n, d, original[n]) for n, d, _ in shop_db.MIGRATIONS]
    assert ran == [33]


def test_slot_labels():
    assert SV.slot_label('8-12') == 'Morning, 8 am to 12'
    assert SV.slot_label('12-16') == 'Afternoon, 12 to 4 pm'
    assert SV.slot_label('16-19') == 'Evening, 4 to 7 pm'
    assert SV.booking_id_from_no('S-1051') == 51


def test_messages_go_out(app, db, shop, stk, login):
    """Account customers get emails (SMS too when it's set up) at booking, confirming and finishing."""
    jane = login('jane', 'janepass')
    with mail.record_messages() as outbox:
        _requested(app, db, shop, stk, client=jane)
    assert any('Booking S-' in m.subject for m in outbox)


# ------------------------------------------------------------------ the default: fixed jobs pay after the job
def _pay_after(db):
    c = db()
    c.execute("UPDATE settings SET value = 'none' WHERE key = 'svc_fixed_upfront'")
    c.commit()


def test_fixed_jobs_pay_after_by_default(app, db, shop, stk):
    _pay_after(db)
    c = app.test_client()
    page = c.get('/services/tv-wall-mounting/book').data.decode()
    assert 'Pay after the job' in page and 'Pay it all now with M-Pesa' in page and 'Deposit now' not in page
    r = c.post('/services/tv-wall-mounting/book', data=form(shop, app, pay='deposit'))     # an old form still books with nothing due
    b = booking(db, last_booking(db))
    assert 'new=1' in r.location and not stk
    assert b['status'] == 'requested' and b['upfront_due'] == 0 and b['upfront_method'] == 'none'


def test_fixed_jobs_can_still_pay_it_all_now(app, db, shop, stk):
    _pay_after(db)
    c = app.test_client()
    c.post('/services/tv-wall-mounting/book', data=form(shop, app, pay='all'))
    b = booking(db, last_booking(db))
    assert b['status'] == 'held' and b['pay_all'] == 1 and stk[-1][0] == 3200        # 3,000 + 200 travel


def test_repairs_keep_the_call_out_when_fixed_jobs_pay_after(app, db, shop, stk):
    _pay_after(db)
    c = app.test_client()
    c.post('/services/tv-repair/book', data=form(shop, app, item='Samsung TV', problem='No picture', option='',
                                                 day=free_day(app, 'tv-repair')))
    assert stk[-1][0] == 800 and booking(db, last_booking(db))['status'] == 'held'


def test_owner_switches_the_deposit_rule(app, db, shop, login):
    _pay_after(db)
    admin = login('admin', 'adminpass')
    data = {'what': 'rules', 'svc_slots': '8-12, 12-16, 16-19', 'svc_ahead_days': '14', 'svc_earliest_days': '1',
            'svc_cutoff_hour': '18', 'svc_hold_minutes': '10', 'svc_quote_limit': '20000', 'svc_guarantee_days': '30',
            'svc_fixed_upfront': 'deposit'}
    admin.post('/admin/services', data=data)
    assert SV.rules(dict(db().execute("SELECT key, value FROM settings WHERE key LIKE 'svc_%'").fetchall()))['fixed_deposit']


def test_managers_edit_services_but_not_technicians_and_packers_see_neither(app, db, shop, login):
    from werkzeug.security import generate_password_hash
    c = db()
    for name, role in (('mary', 'manager'), ('pete', 'packer')):
        c.execute("INSERT INTO users (username, email, password_hash, is_admin, confirmed, role) VALUES (?, ?, ?, 1, 1, ?)",
                  (name, f'{name}@example.com', generate_password_hash(name + 'pass'), role))
    c.commit()
    mary, pete = login('mary', 'marypass'), login('pete', 'petepass')
    for path in ('/admin/services', '/admin/services/1', '/admin/bookings'):
        assert mary.get(path).status_code == 200
        assert pete.get(path).status_code in (302, 403)
    assert mary.get('/admin/technicians').status_code in (302, 403)


def test_home_page_leaves_services_to_products_and_orders(app, db):
    """Services are offered with the goods they belong to (product page, order page), not on the home page."""
    c = db()
    c.execute("UPDATE services SET is_active = 1, price = 1500 WHERE slug = 'tv-setup'")
    c.commit()
    page = app.test_client().get('/').data.decode()
    assert 'Installs and repairs' not in page and 'TV setup' not in page


def test_fixed_service_without_a_price_is_never_offered(app, db, login):
    """Showing with no price would let customers book the job for KSh 0."""
    c = db()
    c.execute("UPDATE services SET is_active = 1, price = 0, options = NULL WHERE slug = 'tv-setup'")
    c.commit()
    shopper, admin = app.test_client(), login('admin', 'adminpass')
    assert 'TV setup and tuning' not in shopper.get('/services').data.decode()
    assert shopper.get('/services/tv-setup/book').status_code == 404
    page = admin.get('/admin/services').data.decode()
    assert 'Set a price' in page and 'see it until it has a price' in page
    sid = c.execute("SELECT id FROM services WHERE slug = 'tv-setup'").fetchone()[0]

    def active():
        return db().execute('SELECT is_active FROM services WHERE id = ?', (sid,)).fetchone()[0]

    def toggle():
        return admin.post('/admin/services', data={'what': 'toggle', 'service_id': sid}, follow_redirects=True).data.decode()
    toggle()
    assert active() == 0                                    # hiding always works
    assert 'Set a price for' in toggle() and active() == 0  # showing needs a price
    form = {'name': 'TV setup and tuning', 'kind': 'fixed', 'price': '0', 'is_active': '1'}
    assert 'Set a price before' in admin.post(f'/admin/services/{sid}', data=form, follow_redirects=True).data.decode()
    assert active() == 0
    admin.post(f'/admin/services/{sid}', data={**form, 'price': '1500'})
    assert active() == 1 and 'TV setup and tuning' in shopper.get('/services').data.decode()


def test_shop_cancels_gives_everything_back_and_a_rebook_link(app, db, shop, stk, login, monkeypatch):
    jane = login('jane', 'janepass')
    _, b_id = _requested(app, db, shop, stk, client=jane)
    day = SV.parse_day(booking(db, b_id)['day'])
    _at(monkeypatch, datetime.combine(day - timedelta(days=1), datetime.min.time()).replace(hour=20))   # after the free time
    admin = login('admin', 'adminpass')
    with mail.record_messages() as outbox:
        admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'cancel', 'by': 'shop', 'reason': 'Technician sick'})
    b = booking(db, b_id)
    assert b['status'] == 'cancelled' and b['refunded_amount'] == 500
    assert any('Pick a new time' in m.body and '/services/tv-wall-mounting/book' in m.body for m in outbox)


def test_staff_cancel_for_the_customer_follows_the_rule(app, db, shop, stk, login, monkeypatch):
    jane = login('jane', 'janepass')
    _, b_id = _requested(app, db, shop, stk, client=jane)
    day = SV.parse_day(booking(db, b_id)['day'])
    _at(monkeypatch, datetime.combine(day - timedelta(days=1), datetime.min.time()).replace(hour=20))
    login('admin', 'adminpass').post(f'/admin/bookings/{b_id}/action', data={'action': 'cancel', 'by': 'customer'})
    assert booking(db, b_id)['refunded_amount'] == 0


def test_dashboard_jobs_today_and_service_income_in_the_report(app, db, shop, stk, login, monkeypatch):
    admin = login('admin', 'adminpass')
    assert 'Jobs today' in admin.get('/admin/dashboard').data.decode()
    jane = login('jane', 'janepass')
    _, b_id = _requested(app, db, shop, stk, client=jane, day=free_day(app, skip=2))       # KSh 500 deposit by M-Pesa
    jane.post(f'/bookings/{b_id}/change', data={'action': 'cancel'})                      # back to the wallet: -500
    c = app.test_client()                                                                   # a guest's 500 stays
    c.post('/services/tv-wall-mounting/book', data=form(shop, app, contact_phone='0722111222', mpesa_phone='0722111222'))
    b2 = last_booking(db)
    callback(c, b2, f'ws_B_{b2}_2', receipt='SLK9ZZ1ABC')
    page = admin.get('/admin/reports/sales-over-time').data.decode()
    assert 'Services money received' in page and 'KSh 500' in page
    from shop import revenue
    with app.app_context(), get_db_connection() as conn:
        rows = revenue.service_received_rows(conn, '2000-01-01 00:00:00')
    assert sorted(a for _, a in rows) == [-500, 500, 500]


def test_no_jobs_card_when_services_are_not_used(app, login):
    assert 'Jobs today' not in login('admin', 'adminpass').get('/admin/dashboard').data.decode()


# ------------------------------------------------------------------ "Mount it for me" with an order
def _tv(db, price=None):
    c = db()
    c.execute("UPDATE products SET name = 'Vitron 55\" Smart TV' WHERE id = 1")
    c.execute("UPDATE services SET match_words = 'TV' WHERE slug = 'tv-wall-mounting'")
    c.commit()


def _delivery_details(shop):
    return {'contact_name': 'Grace Wanjiru', 'contact_phone': '0712345678', 'delivery_zone': str(shop['zones']['Nairobi suburbs']),
            'shipping_address': 'Kahawa West, Kamiti Road', 'landmark': 'Green gate'}


def test_product_page_offers_mount_it_for_me(app, db, shop):
    _tv(db)
    page = app.test_client().get('/product/1').data.decode()
    assert 'Mount it for me, +KSh 3,000' in page and 'name="add_service"' in page
    assert 'Mount it for me' not in app.test_client().get('/product/3').data.decode()        # a T-shirt


def test_mount_it_for_me_is_paid_with_the_order_and_booked_after_delivery(app, db, shop, login):
    from shop import order_services
    _tv(db)
    jane = login('jane', 'janepass')
    jane.post('/cart/add/1', data={'quantity': 1, 'service_offered': '1', 'add_service': '1'})
    cart = jane.get('/cart').data.decode()
    assert 'TV wall mounting (50&#34; to 65&#34;)' in cart and 'Installation' in cart
    page = jane.get('/checkout').data.decode()
    assert 'TV wall mounting' in page and 'data-services="3000' in page
    jane.post('/checkout', data={**_delivery_details(shop), 'payment_method': 'Cash on Delivery'})
    order = db().execute('SELECT id, subtotal, delivery_fee, service_fee, total_amount FROM orders ORDER BY id DESC LIMIT 1').fetchone()
    oid, subtotal, delivery, service_fee, total = order
    assert service_fee == 3200 and total == subtotal + delivery + 3200                       # 3,000 + 200 travel to the suburbs
    assert db().execute('SELECT price, travel_fee, booking_id FROM order_services WHERE order_id = ?', (oid,)).fetchone() == (3000, 200, None)
    assert 'We book it when your order arrives' in jane.get(f'/orders/{oid}').data.decode()
    with app.app_context():
        assert order_services.book_delivered() == 0                                          # not delivered yet
    c = db()
    c.execute("UPDATE orders SET status = 'Delivered' WHERE id = ?", (oid,))
    c.commit()
    with app.app_context():
        assert order_services.book_delivered() == 1
        assert order_services.book_delivered() == 0                                          # only once
    b_id = db().execute('SELECT booking_id FROM order_services WHERE order_id = ?', (oid,)).fetchone()[0]
    b = booking(db, b_id)
    assert b['status'] == 'requested' and b['order_id'] == oid and b['upfront_method'] == 'order'
    assert b['amount_paid'] == 3200 and b['payment_status'] == 'paid' and b['day'] > SV.today().isoformat()
    assert 'See or change the booking' in jane.get(f'/orders/{oid}').data.decode()
    admin = login('admin', 'adminpass')
    assert 'Paid with the order' in admin.get('/admin/bookings?tab=all').data.decode()
    assert f'Booking S-{1000 + b_id}' in admin.get(f'/admin/orders/{oid}').data.decode()


def test_pickup_or_uncovered_area_leaves_installation_out(app, db, shop, login, checkout_details):
    _tv(db)
    jane = login('jane', 'janepass')
    jane.post('/cart/add/1', data={'quantity': 1, 'service_offered': '1', 'add_service': '1'})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})          # pickup
    order = db().execute('SELECT id, service_fee FROM orders ORDER BY id DESC LIMIT 1').fetchone()
    assert order[1] == 0 and not db().execute('SELECT 1 FROM order_services WHERE order_id = ?', (order[0],)).fetchone()


def test_unticking_or_removing_drops_the_service(app, db, shop, login):
    _tv(db)
    jane = login('jane', 'janepass')
    jane.post('/cart/add/1', data={'quantity': 1, 'service_offered': '1', 'add_service': '1'})
    jane.post('/cart/service/1', data={'add': '0'})
    assert 'Mount it for me? +KSh 3,000' in jane.get('/cart').data.decode()
    jane.post('/cart/service/1', data={'add': '1'})
    jane.post('/cart/add/1', data={'quantity': 1, 'service_offered': '1'})                  # added again, box unticked
    assert 'Mount it for me? +KSh 3,000' in jane.get('/cart').data.decode()


def test_guest_can_buy_installation_too(app, db, shop):
    _tv(db)
    c = app.test_client()
    c.post('/cart/add/1', data={'quantity': 1, 'service_offered': '1', 'add_service': '1'})
    c.post('/checkout', data={**_delivery_details(shop), 'contact_phone': '0722333444', 'payment_method': 'Cash on Delivery'})
    assert db().execute('SELECT service_fee FROM orders ORDER BY id DESC LIMIT 1').fetchone()[0] == 3200


# ------------------------------------------------------------------ after the job: ratings and the guarantee
def _done_job(app, db, shop, stk, login, client=None):
    customer, b_id = _requested(app, db, shop, stk, client=client)
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '1'})
    path = _job_path(admin, b_id)
    tech = app.test_client()
    tech.post(path, data={'action': 'arrived'})
    tech.post(path, data={'action': 'finish', 'pin': booking(db, b_id)['job_pin'], 'paid_by': 'cash'})
    assert booking(db, b_id)['status'] == 'done'
    return customer, admin, b_id


def test_customer_rates_the_job_once_and_staff_see_it_per_technician(app, db, shop, stk, login):
    customer, admin, b_id = _done_job(app, db, shop, stk, login)
    assert 'How did Brian do?' in customer.get(f'/bookings/{b_id}').data.decode()
    customer.post(f'/bookings/{b_id}/rate', data={'stars': '4', 'note': 'Neat work'})
    customer.post(f'/bookings/{b_id}/rate', data={'stars': '1'})                              # only once
    b = booking(db, b_id)
    assert b['rating'] == 4 and b['rating_note'] == 'Neat work'
    assert 'Thanks for rating the job' in customer.get(f'/bookings/{b_id}').data.decode()
    assert '★ 4.0' in admin.get('/admin/technicians').data.decode()
    assert '★★★★☆' in admin.get(f'/admin/bookings/{b_id}').data.decode()


def test_problem_under_the_guarantee_gets_a_free_revisit(app, db, shop, stk, login):
    customer, admin, b_id = _done_job(app, db, shop, stk, login)
    page = customer.get(f'/bookings/{b_id}').data.decode()
    assert 'Report a problem' in page and 'guarantee until' in page
    customer.post(f'/bookings/{b_id}/problem', data={'what': 'The TV is tilting forward', 'photos': (fake_png(), 'p.png')},
                  content_type='multipart/form-data')
    b = booking(db, b_id)
    assert b['problem_status'] == 'open' and b['problem_note'] == 'The TV is tilting forward'
    assert db().execute("SELECT COUNT(*) FROM booking_photos WHERE booking_id = ? AND who = 'problem'", (b_id,)).fetchone()[0] == 1
    assert b'Problem reported' in admin.get('/admin/bookings').data                          # under Needs you
    assert 'Problem reported.' in customer.get(f'/bookings/{b_id}').data.decode()
    day = free_day(app, skip=1)
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'revisit', 'day': day, 'slot': '8-12'})
    new_id = last_booking(db)
    new = booking(db, new_id)
    with app.app_context():
        assert SV.total_price(SV.load_by_id(new_id)) == 0
    assert new['revisit_of'] == b_id and new['status'] == 'requested'
    assert booking(db, b_id)['problem_status'] == 'revisit'
    assert 'Problem reported' not in admin.get('/admin/bookings').data.decode()


def test_problem_closed_without_a_visit_and_guarantee_ends(app, db, shop, stk, login, monkeypatch):
    customer, admin, b_id = _done_job(app, db, shop, stk, login)
    customer.post(f'/bookings/{b_id}/problem', data={'what': 'Remote not pairing'})
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'close_problem', 'note': 'Explained on the phone'})
    assert booking(db, b_id)['problem_status'] == 'closed'
    _at(monkeypatch, SV.now_local() + timedelta(days=31))                                      # 30-day guarantee, in shop time
    assert 'Report a problem' not in customer.get(f'/bookings/{b_id}').data.decode()
    customer.post(f'/bookings/{b_id}/problem', data={'what': 'Still not pairing'})
    assert booking(db, b_id)['problem_status'] == 'closed'


def test_done_sms_asks_for_a_rating(app, db, shop, stk, login):
    jane = login('jane', 'janepass')
    with mail.record_messages() as outbox:
        _done_job(app, db, shop, stk, login, client=jane)
    assert any('Rate the job or report a problem' in m.body for m in outbox)
