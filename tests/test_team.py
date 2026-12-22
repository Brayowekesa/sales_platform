"""Riders and technicians: the private "My jobs" page, giving orders to a rider, and the shop's cash they are holding."""
import html
import re

import pytest
from werkzeug.security import generate_password_hash

from shop import revenue, team
from shop.db import get_db_connection
from tests import test_services as TS
from tests.test_rider import change, one
from tests.test_services import _job_path, _requested, booking

shop, stk = TS.shop, TS.stk          # the same fixtures


def text(response):
    return html.unescape(re.sub(r'\s+', ' ', response.data.decode()))


@pytest.fixture
def admin(login):
    return login('admin', 'adminpass')


@pytest.fixture
def riders(admin, db):
    """John (1) and Peter (2)."""
    admin.post('/admin/team/riders', data={'name': 'John Mwangi', 'phone': '0712 000 111'})
    admin.post('/admin/team/riders', data={'name': 'Peter Ouma', 'phone': '0712000222'})
    assert one(db, 'SELECT COUNT(*) FROM riders')[0] == 2


@pytest.fixture
def new_order(login, db, checkout_details, admin):
    def make(rider_id='', **over):
        jane = login('jane', 'janepass')
        jane.post('/cart/add/3', data={'quantity': 1})
        zone = one(db, "SELECT id FROM delivery_zones WHERE name='Nairobi CBD'")[0]
        jane.post('/checkout', data={**checkout_details, 'delivery_zone': str(zone), 'shipping_address': 'Moi Ave\nShop 4',
                                     'payment_method': 'Cash on Delivery', **over})
        oid = one(db, 'SELECT MAX(id) FROM orders')[0]
        change(db, "UPDATE orders SET order_date = '2026-01-01 08:00:00' WHERE id = ?", oid)      # not a double press of the next one
        admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped', 'rider_id': rider_id})
        assert one(db, 'SELECT status FROM orders WHERE id=?', oid)[0] == 'Shipped'
        return oid
    return make


def rider_path(app, oid):
    from shop.delivery import rider_token
    with app.test_request_context():
        return f'/deliver/{rider_token(oid)}'


def my_path(app, kind='rider', person_id=1):
    with app.test_request_context(), get_db_connection() as conn:
        return '/my-jobs/' + team.link_token(team.person(conn, kind, person_id))


def deliver(app, db, oid, **data):
    pin = one(db, 'SELECT delivery_pin FROM orders WHERE id=?', oid)[0]
    return app.test_client().post(rider_path(app, oid), data={'pin': pin, **data})


def money_of(db, oid):
    return tuple(one(db, 'SELECT rider_cash, rider_paid_by, payment_status FROM orders WHERE id=?', oid))


def held(app, kind='rider', person_id=1):
    with app.app_context(), get_db_connection() as conn:
        return sum(x['amount'] for x in team.cash_lines(conn, kind, person_id))


def test_a_rider_sees_their_jobs_and_the_cash_to_hand_in(app, db, admin, riders, new_order):
    a, other = new_order('1'), new_order('2')
    total = one(db, 'SELECT total_amount FROM orders WHERE id=?', a)[0]
    phone = app.test_client()
    r = phone.get(my_path(app))
    page = text(r)
    assert r.status_code == 200 and r.headers['Cache-Control'] == 'no-store' and r.headers['X-Robots-Tag'] == 'noindex'
    assert 'John Mwangi' in page and 'To do (1)' in page and f'KSh {total:,.0f}' in page and 'up to date' in page
    link = re.search(r'href="(/deliver/[^"]+)" class="my-job"', r.data.decode()).group(1)
    assert 'All my jobs' in text(phone.get(link)) and 'All my jobs' not in text(app.test_client().get(link))

    asks = text(phone.post(link, data={'pin': one(db, 'SELECT delivery_pin FROM orders WHERE id=?', a)[0]}))
    assert 'Say how the customer paid you' in asks and one(db, 'SELECT status FROM orders WHERE id=?', a)[0] == 'Shipped'
    assert 'to hand in to the shop' in text(deliver(app, db, a, paid_by='cash'))
    assert money_of(db, a) == (total, 'cash', 'paid')
    page = text(phone.get(my_path(app)))
    assert 'To do (0)' in page and 'Take it to the shop' in page and 'Where it came from (1)' in page and 'Done in the last 7 days (1)' in page
    assert held(app) == total and held(app, person_id=2) == 0
    assert one(db, 'SELECT status FROM orders WHERE id=?', other)[0] == 'Shipped'


def test_cash_is_handed_in_once_in_parts_and_money_is_not_counted_twice(app, db, admin, riders, new_order):
    a, b = new_order('1'), new_order('1')
    for oid in (a, b):
        deliver(app, db, oid, paid_by='cash')
    total = one(db, 'SELECT total_amount FROM orders WHERE id=?', a)[0]
    with app.app_context(), get_db_connection() as conn:
        before = revenue.money_received(conn, '2000-01-01 00:00:00', '2100-01-01 00:00:00')
    assert f'KSh {2 * total:,.0f}' in text(admin.get('/admin/team/rider/1'))

    send = {'amount': str(total + 100), 'seen': str(2 * total)}
    page = text(admin.post('/admin/team/rider/1/cash', data=send, follow_redirects=True))
    assert 'is still with them' in page and held(app) == total - 100
    assert (money_of(db, a)[0], money_of(db, b)[0]) == (0, total - 100)                       # the oldest first
    page = text(admin.post('/admin/team/rider/1/cash', data=send, follow_redirects=True))      # pressed twice
    assert 'The cash changed since you opened this page' in page and held(app) == total - 100
    for bad in ('0', '-5', 'nan', 'inf', 'abc', '', str(total)):
        admin.post('/admin/team/rider/1/cash', data={'amount': bad, 'seen': str(total - 100)})
    assert held(app) == total - 100 and one(db, 'SELECT COUNT(*) FROM cash_handins')[0] == 1
    admin.post('/admin/team/rider/1/cash', data={'amount': str(total - 100), 'seen': str(total - 100)})
    assert held(app) == 0
    assert [tuple(r) for r in db().execute('SELECT amount, left_after FROM cash_handins ORDER BY id').fetchall()] == [(total + 100, total - 100), (total - 100, 0)]
    with app.app_context(), get_db_connection() as conn:
        assert revenue.money_received(conn, '2000-01-01 00:00:00', '2100-01-01 00:00:00') == before


def test_paid_straight_to_the_shop_is_checked_by_the_owner(app, db, admin, riders, new_order):
    a, b = new_order('1'), new_order('1')
    total = one(db, 'SELECT total_amount FROM orders WHERE id=?', a)[0]
    for oid in (a, b):
        deliver(app, db, oid, paid_by='shop')
    assert money_of(db, a) == (0, 'shop', 'paid') and held(app) == 0
    assert 'paid straight to the shop?' in text(admin.get('/admin/team/rider/1'))
    assert 'They say the customer paid the shop directly' in text(admin.get(f'/admin/orders/{a}'))
    admin.post('/admin/team/rider/1/fix', data={'job_id': a, 'answer': 'arrived'})
    admin.post('/admin/team/rider/1/fix', data={'job_id': b, 'answer': 'cash'})
    admin.post('/admin/team/rider/1/fix', data={'job_id': a, 'answer': 'cash'})                # already answered
    assert money_of(db, a) == (0, 'checked', 'paid') and money_of(db, b) == (total, 'cash', 'paid') and held(app) == total
    # and the other way: counted as cash by mistake
    admin.post('/admin/team/rider/1/fix', data={'job_id': b, 'seen': str(total), 'reason': ''})
    assert held(app) == total
    admin.post('/admin/team/rider/1/fix', data={'job_id': b, 'seen': str(total), 'reason': 'Paid by M-Pesa'})
    assert held(app) == 0 and money_of(db, b) == (0, 'checked', 'paid')
    assert one(db, 'SELECT kind, amount, left_after FROM cash_handins')[:] == ('correction', total, 0)


def test_an_order_paid_before_leaves_no_cash_and_no_question(app, db, admin, riders, new_order):
    a = new_order('1')
    change(db, "UPDATE orders SET payment_status='paid', amount_paid=total_amount WHERE id=?", a)
    assert 'How did they pay' not in text(app.test_client().get(rider_path(app, a)))
    deliver(app, db, a)
    assert money_of(db, a) == (0, None, 'paid') and one(db, 'SELECT status FROM orders WHERE id=?', a)[0] == 'Delivered'


def test_shops_without_a_rider_list_work_as_before(app, db, admin, new_order):
    a = new_order()
    assert 'name="rider_id"' not in admin.get(f'/admin/orders/{a}').data.decode()
    assert 'How did they pay' not in text(app.test_client().get(rider_path(app, a)))
    deliver(app, db, a)
    assert money_of(db, a) == (0, None, 'paid')


def test_another_rider_stops_the_first_ones_link(app, db, admin, riders, new_order):
    a = new_order('1')
    first = rider_path(app, a)
    admin.post(f'/admin/orders/{a}/rider', data={'rider_id': '2'})
    assert app.test_client().get(first).status_code == 410 and app.test_client().get(rider_path(app, a)).status_code == 200
    assert 'To do (0)' in text(app.test_client().get(my_path(app))) and 'To do (1)' in text(app.test_client().get(my_path(app, person_id=2)))
    admin.post(f'/admin/orders/{a}/rider', data={'rider_id': '99'})
    assert one(db, 'SELECT rider_id FROM orders WHERE id=?', a)[0] == 2
    # back to the shop and out again without a rider: nobody keeps it
    admin.post(f'/admin/orders/update_status/{a}', data={'status': 'Processing'})
    admin.post(f'/admin/orders/update_status/{a}', data={'status': 'Shipped'})
    assert one(db, 'SELECT rider_id FROM orders WHERE id=?', a)[0] is None
    deliver(app, db, a)
    admin.post(f'/admin/orders/{a}/rider', data={'rider_id': '1'})                              # too late: delivered
    assert one(db, 'SELECT rider_id FROM orders WHERE id=?', a)[0] is None


def test_staff_who_close_the_delivery_are_told_who_has_the_cash(app, db, admin, riders, new_order):
    a, b = new_order('1'), new_order('1')
    pin = one(db, 'SELECT delivery_pin FROM orders WHERE id=?', a)[0]
    assert 'counted as cash with John Mwangi' in text(admin.post(f'/admin/orders/{a}/confirm-delivery', data={'pin': pin}, follow_redirects=True))
    page = text(admin.post(f'/admin/orders/update_status/{b}', data={'status': 'Delivered', 'override_reason': 'Phone off'}, follow_redirects=True))
    assert 'counted as cash with John Mwangi' in page and 'cash is still with them' in page
    assert held(app) == 2 * one(db, 'SELECT total_amount FROM orders WHERE id=?', a)[0]


def test_links_stop_when_replaced_or_when_the_person_leaves(app, db, admin, riders, new_order):
    old = my_path(app)
    admin.post('/admin/team/rider/1/new-link')
    assert app.test_client().get(old).status_code == 410 and app.test_client().get(my_path(app)).status_code == 200
    a = new_order('1')
    leave = {'name': 'John Mwangi', 'phone': '0712000111', 'is_active': '0'}
    page = text(admin.post('/admin/team/riders/1', data=leave, follow_redirects=True))
    assert 'still has 1 parcel to deliver' in page and one(db, 'SELECT is_active FROM riders WHERE id=1')[0] == 1
    deliver(app, db, a, paid_by='cash')
    admin.post('/admin/team/riders/1', data=leave)
    assert app.test_client().get(my_path(app)).status_code == 410
    page = text(admin.get('/admin/team'))
    assert 'John Mwangi' in page and 'with 1 person' in page                                    # still owes the cash
    for wrong in ('abc', my_path(app, person_id=2).split('/')[-1][:-2]):
        assert app.test_client().get(f'/my-jobs/{wrong}').status_code == 410
    from shop.delivery import rider_token
    with app.test_request_context():
        assert app.test_client().get(f'/my-jobs/{rider_token(a)}').status_code == 410          # a delivery link is not a jobs link


def test_riders_need_a_name_and_their_own_phone(app, db, admin, riders):
    for name, phone in (('', '0712000333'), ('Sam', '12345'), ('Sam', '+254712000111')):
        admin.post('/admin/team/riders', data={'name': name, 'phone': phone})
    assert one(db, 'SELECT COUNT(*) FROM riders')[0] == 2
    assert admin.get('/admin/team/rider/99').status_code == 404 and admin.get('/admin/team/cook/1').status_code == 404


def test_a_technicians_page_and_cash(app, db, shop, stk, admin):
    _, b_id = _requested(app, db, shop, stk)
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '1'})
    phone, mine = app.test_client(), my_path(app, 'technician')
    page = phone.get(mine).data.decode()
    assert 'Brian Otieno' in page and 'To do (1)' in page and 'KSh 2,700' in page
    path = re.search(r'href="(/job/[^"]+)" class="my-job"', page).group(1)
    assert path.startswith('/job/') and 'All my jobs' in text(phone.get(path)) and _job_path(admin, b_id)
    for data in ({'action': 'on_way'}, {'action': 'arrived'}, {'action': 'finish', 'pin': booking(db, b_id)['job_pin'], 'paid_by': 'cash'}):
        phone.post(path, data=data)
    assert held(app, 'technician') == 2700 and 'KSh 2,700' in text(phone.get(mine))

    admin.post('/admin/team/technician/1/cash', data={'amount': '2000', 'seen': '2700'})
    b = booking(db, b_id)
    assert (b['cash_to_confirm'], b['amount_paid'], b['payment_status']) == (700, 2500, 'upfront_paid')
    assert 'To do (0)' in text(phone.get(mine))
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'confirm_cash'})               # the rest, on the booking itself
    b = booking(db, b_id)
    assert (b['cash_to_confirm'], b['amount_paid'], b['payment_status']) == (0, 3200, 'paid')
    assert [tuple(r) for r in db().execute('SELECT technician_id, amount, left_after FROM cash_handins ORDER BY id').fetchall()] == [(1, 2000, 700), (1, 700, 0)]


def test_a_technicians_cash_taken_off_makes_the_job_unpaid_again(app, db, shop, stk, admin):
    _, b_id = _requested(app, db, shop, stk)
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '1'})
    change(db, "UPDATE service_bookings SET status='done', cash_to_confirm=2700, done_at=CURRENT_TIMESTAMP WHERE id=?", b_id)
    admin.post('/admin/team/technician/1/fix', data={'job_id': b_id, 'seen': '2700.0', 'reason': 'He typed it by mistake'})
    b = booking(db, b_id)
    assert (b['cash_to_confirm'], b['amount_paid']) == (0, 500) and held(app, 'technician') == 0
    page = text(app.test_client().get(my_path(app, 'technician')))
    assert 'To do (1)' in page and 'Finished, but not paid yet' in page


def test_managers_take_in_cash_but_only_the_owner_corrects_it(app, db, login, admin, riders, new_order):
    a = new_order('1')
    deliver(app, db, a, paid_by='cash')
    total = held(app)
    c = db()
    for name, role in (('mary', 'manager'), ('pack', 'packer')):
        c.execute("INSERT INTO users (username, email, password_hash, confirmed, is_admin, role) VALUES (?, ?, ?, 1, 1, ?)",
                  (name, f'{name}@example.com', generate_password_hash('pass1234'), role))
    c.commit()
    mary, pack = login('mary', 'pass1234'), login('pack', 'pass1234')
    page = mary.get('/admin/team/rider/1').data.decode()
    assert 'Cash received' in page and 'Not with them?' not in page and '/my-jobs/' not in page
    assert 'Add a rider' not in mary.get('/admin/team').data.decode()
    mary.post('/admin/team/rider/1/fix', data={'job_id': a, 'reason': 'x'})
    mary.post('/admin/team/riders', data={'name': 'New One', 'phone': '0712000444'})
    pack.post('/admin/team/rider/1/cash', data={'amount': str(total), 'seen': str(total)})
    assert held(app) == total and one(db, 'SELECT COUNT(*) FROM riders')[0] == 2
    assert pack.get('/admin/team').status_code in (302, 403)
    mary.post('/admin/team/rider/1/cash', data={'amount': str(total), 'seen': str(total)})
    assert held(app) == 0


def test_the_rider_gets_an_sms_once(app, db, admin, riders, new_order, monkeypatch):
    sent = []
    monkeypatch.setattr('shop.notifications.sms_enabled', lambda: True)
    monkeypatch.setattr('shop.outbox.queue', lambda kind, to, body, **k: sent.append((kind, to, body)) or None)
    monkeypatch.setattr('shop.outbox.send_soon', lambda ids: None)
    a = new_order('1')
    mine = [m for m in sent if m[1] == '0712000111']
    assert len(mine) == 1 and '/deliver/' in mine[0][2] and 'Collect KSh' in mine[0][2]
    sent.clear()
    admin.post(f'/admin/orders/{a}/rider', data={'rider_id': '1'})                         # no change, no SMS
    assert sent == []
    admin.post(f'/admin/orders/{a}/rider', data={'rider_id': '2'})
    assert [m[1] for m in sent] == ['0712000222', '0712000111'] and 'moved to another rider' in sent[1][2]


def test_a_repair_without_a_quote_does_not_say_nothing_to_collect(app, db, shop, stk, admin):
    _, b_id = _requested(app, db, shop, stk)
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '1'})
    change(db, "UPDATE service_bookings SET service_id=(SELECT MIN(id) FROM services WHERE kind='repair') WHERE id=?", b_id)
    page = text(app.test_client().get(my_path(app, 'technician')))
    assert 'Price after the quote' in re.sub('<br>', ' ', page) and 'Nothing to collect' not in page
