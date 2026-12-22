"""The technician's side of a service job: the job link on a phone, reporting that a job can't be done, quotes typed
the way people type, the PIN, and money that was or wasn't collected."""
import re

import pytest

from shop import booking_actions as A, services as SV
from shop.db import get_db_connection
from tests import test_services as TS
from tests.conftest import fake_png
from tests.test_services import _job_path, booking, callback, form, free_day, last_booking

shop, stk = TS.shop, TS.stk          # the same fixtures


@pytest.fixture
def job(app, db, shop, login):
    """job(slug, paid): a booking with a technician. Returns (admin, technician, customer, booking id, job path)."""
    admin = login('admin', 'adminpass')

    def make(slug='tv-wall-mounting', pay='none', **over):
        customer = app.test_client()
        data = form(shop, app, day=free_day(app, slug), pay=pay, **over)
        if slug == 'tv-repair':
            data.update(item='Samsung 55" TV', problem='No picture', option='')
        customer.post(f'/services/{slug}/book', data=data)
        b_id = last_booking(db)
        c = db()
        if pay == 'none':                    # booked while M-Pesa is off
            c.execute("UPDATE service_bookings SET status = 'requested', hold_until = NULL, upfront_method = 'none', upfront_due = ? WHERE id = ?",
                      (800 if slug == 'tv-repair' else 0, b_id))
            c.execute('DELETE FROM booking_payments')
            c.commit()
        else:
            callback(customer, b_id, f'ws_B_{b_id}_1', amount=800 if slug == 'tv-repair' else 500)
        admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'assign', 'technician_id': '1'})
        return admin, app.test_client(), customer, b_id, _job_path(admin, b_id)
    return make


def quote(tech, path, answer='send', labels=('Labour',), kinds=('labour',), amounts=('1500',), **over):
    data = {'found': 'Bad strip', 'line_label': list(labels), 'line_kind': list(kinds), 'line_amount': list(amounts), 'where': 'here',
            'warranty_work': '60 days', 'warranty_part': '6 months', 'answer': answer}
    data.update(over)
    return tech.post(path + '/quote', data=data)


# ------------------------------------------------------------------ can't do the job
def test_technician_reports_a_problem(app, db, job, stk):
    admin, tech, customer, b_id, path = job()
    page = tech.get(path).data.decode()
    assert "Can't do this job?" in page and 'Nobody answers' in page
    tech.post(path, data={'action': 'on_way'})
    r = tech.post(path, data={'action': 'trouble', 'reason': 'no_answer'}).data.decode()
    assert 'The shop will call the customer.' in r and 'Please also call or WhatsApp the shop now' in r    # no alert phone is set
    b = booking(db, b_id)
    assert b['status'] == 'on_way' and b['staff_call'] == 'Nobody answers, or nobody is home'
    assert 'Call the customer' in admin.get('/admin/bookings').data.decode()
    assert 'The technician could not do the job' in admin.get(f'/admin/bookings/{b_id}').data.decode()
    assert 'could not reach you' in customer.get(f'/bookings/{b_id}').data.decode()
    # tapped twice: told once
    tech.post(path, data={'action': 'trouble', 'reason': 'no_answer'})
    assert db().execute("SELECT COUNT(*) FROM booking_events WHERE booking_id = ? AND kind = 'trouble'", (b_id,)).fetchone()[0] == 1
    # staff move it: they come again, from the first step
    day = free_day(app, skip=2)
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'move', 'day': day, 'slot': '8-12'})
    b = booking(db, b_id)
    assert b['status'] == 'confirmed' and b['staff_call'] is None and b['day'] == day
    assert 'could not reach you' not in customer.get(f'/bookings/{b_id}').data.decode()
    with app.app_context(), get_db_connection() as conn:
        steps = SV.customer_steps(SV.load(conn, b_id), SV.events(conn, b_id))
    assert next(s for s in steps if s['label'] == 'Technician on the way')['state'] != 'done'


def test_the_job_goes_on_after_a_report(db, job, stk):
    admin, tech, _, b_id, path = job()
    tech.post(path, data={'action': 'trouble', 'reason': 'address'})
    tech.post(path, data={'action': 'arrived'})
    assert booking(db, b_id)['staff_call'] is None
    tech.post(path, data={'action': 'trouble', 'reason': 'missing'})
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'trouble_sorted'})
    b = booking(db, b_id)
    assert b['staff_call'] is None and b['status'] == 'arrived'
    assert b'Choose what happened' in tech.post(path, data={'action': 'trouble', 'reason': 'nonsense'}).data


def test_arrived_visit_can_be_moved_by_staff(app, db, job, stk):
    admin, tech, _, b_id, path = job()
    tech.post(path, data={'action': 'arrived'})
    tech.post(path, data={'action': 'trouble', 'reason': 'later'})
    assert 'Move to another time' in admin.get(f'/admin/bookings/{b_id}').data.decode()
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'move', 'day': free_day(app, skip=2), 'slot': '8-12'})
    assert booking(db, b_id)['status'] == 'confirmed'


# ------------------------------------------------------------------ taps, days, links
def test_tapping_twice_is_fine(db, job, stk):
    _, tech, _, b_id, path = job()
    for action in ('on_way', 'on_way', 'arrived', 'arrived', 'on_way'):
        assert b'just changed' not in tech.post(path, data={'action': action}).data
    assert booking(db, b_id)['status'] == 'arrived'
    kinds = [r[0] for r in db().execute('SELECT kind FROM booking_events WHERE booking_id = ?', (b_id,)).fetchall()]
    assert kinds.count('on_way') == 1 and kinds.count('arrived') == 1


def test_early_job_is_pointed_out(db, job, stk):
    _, tech, _, b_id, path = job()
    assert b'This job is for' in tech.get(path).data
    c = db()
    c.execute('UPDATE service_bookings SET day = ? WHERE id = ?', (SV.today().isoformat(), b_id))
    c.commit()
    assert b'This job is for' not in tech.get(path).data


def test_page_never_promises_an_sms_that_is_not_set_up(db, job, stk):
    admin, tech, customer, b_id, path = job()
    assert 'texts the customer' not in tech.get(path).data.decode()
    assert 'by SMS' not in customer.get(f'/bookings/{b_id}').data.decode()
    assert "SMS isn't set up: send Brian the link on WhatsApp" in admin.get(f'/admin/bookings/{b_id}').data.decode()
    pin = booking(db, b_id)['job_pin']
    assert pin not in tech.get(path).data.decode()                     # the PIN is only for the customer


def test_dead_link_offers_the_shop(app, db):
    c = db()
    c.execute("INSERT INTO settings (key, value) VALUES ('phone', '0712 345 678')")
    c.commit()
    r = app.test_client().get('/job/nonsense')
    assert r.status_code == 410 and b'Call the shop' in r.data


# ------------------------------------------------------------------ the PIN and photos
def test_short_pin_is_not_a_wrong_guess(db, job, stk):
    _, tech, _, b_id, path = job()
    tech.post(path, data={'action': 'arrived'})
    for pin in ('', '12', 'é1ë2'):
        assert b'4 numbers' in tech.post(path, data={'action': 'finish', 'pin': pin, 'paid_by': 'cash'}).data
    b = booking(db, b_id)
    assert (b['pin_attempts'] or 0) == 0 and b['status'] == 'arrived'
    pin = b['job_pin']
    assert b'Job done' in tech.post(path, data={'action': 'finish', 'pin': f'{pin[:2]} {pin[2:]}', 'paid_by': 'cash'}).data


def test_photos_survive_a_wrong_pin(db, job, stk):
    _, tech, _, b_id, path = job()
    tech.post(path, data={'action': 'arrived'})
    pin = booking(db, b_id)['job_pin']
    wrong = '0000' if pin != '0000' else '1111'
    r = tech.post(path, data={'action': 'finish', 'pin': wrong, 'paid_by': 'cash', 'photos': (fake_png(), 'tv.png')},
                  content_type='multipart/form-data')
    assert b'photos are saved' in r.data and b'1 already saved' in r.data
    tech.post(path, data={'action': 'finish', 'pin': pin, 'paid_by': 'cash'})
    assert db().execute("SELECT COUNT(*) FROM booking_photos WHERE booking_id = ? AND who = 'technician'", (b_id,)).fetchone()[0] == 1


# ------------------------------------------------------------------ money
def test_not_paid_yet_is_never_recorded_as_cash(db, job, stk):
    admin, tech, _, b_id, path = job()
    tech.post(path, data={'action': 'arrived'})
    pin = booking(db, b_id)['job_pin']
    assert b'has not paid yet' in tech.post(path, data={'action': 'finish', 'pin': pin}).data      # they have to say
    assert booking(db, b_id)['status'] == 'arrived'
    page = tech.post(path, data={'action': 'finish', 'pin': pin, 'paid_by': 'later'}).data.decode()
    b = booking(db, b_id)
    assert b['status'] == 'done' and not b['cash_to_confirm'] and 'Not paid yet' in page
    assert 'Collect the money' in admin.get('/admin/bookings').data.decode()
    # the customer pays cash at the door after all: once
    tech.post(path, data={'action': 'cash'})
    left = booking(db, b_id)['cash_to_confirm']
    assert left > 0
    assert b'no money to collect' in tech.post(path, data={'action': 'cash'}).data
    # staff can't count the same cash twice
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'record_cash', 'amount': str(left)})
    assert booking(db, b_id)['amount_paid'] == 0
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'confirm_cash'})
    b = booking(db, b_id)
    assert b['amount_paid'] == left and b['payment_status'] == 'paid'
    assert 'Collect the money' not in admin.get('/admin/bookings').data.decode()


def test_prompt_to_another_number(db, job, stk):
    _, tech, _, b_id, path = job()
    tech.post(path, data={'action': 'arrived'})
    assert b'Safaricom number' in tech.post(path, data={'action': 'prompt', 'phone': '12'}).data
    before = len(stk)
    assert b'0722111222' in tech.post(path, data={'action': 'prompt', 'phone': '0722 111 222'}).data
    assert len(stk) == before + 1 and stk[-1][1] == '0722111222'
    r = tech.post(path, data={'action': 'prompt', 'phone': '0722111222'}).data
    assert b'just sent' in r and len(stk) == before + 1                 # a second tap doesn't bother them again
    assert b'Waiting for the customer' in r


def test_declined_quote_collects_an_unpaid_call_out(db, job, stk):
    admin, tech, _, b_id, path = job('tv-repair')
    tech.post(path, data={'action': 'arrived'})
    # it can't be repaired: no lines are needed to say no
    quote(tech, path, 'declined', labels=['Labour'], amounts=[''])
    b = booking(db, b_id)
    assert b['status'] == 'declined' and b['payment_status'] == 'unpaid'
    page = tech.get(path).data.decode()
    assert 'Collect the call-out fee' in page and 'KSh 800' in page
    assert 'Collect the money' in admin.get('/admin/bookings').data.decode()
    tech.post(path, data={'action': 'cash'})
    assert booking(db, b_id)['cash_to_confirm'] == 800


def test_phone_booking_for_a_repair_keeps_the_call_out(app, db, shop):
    base = {'option_price': 0, 'addon_price': 0, 'travel_fee': 0, 'user_id': None, 'contact_name': 'Grace', 'contact_phone': '0712345678',
            'zone_id': shop['zones']['Nairobi suburbs'], 'zone_name': 'Nairobi suburbs', 'slot': '12-16', 'pay': 'staff'}
    user = db().execute("SELECT id FROM users WHERE username = 'jane'").fetchone()[0]
    with app.app_context(), get_db_connection() as conn:
        for slug, due in (('tv-repair', 800), ('tv-wall-mounting', 0)):
            service = SV.get_service(conn, slug)
            b = SV.load(conn, A.create(conn, service, dict(base, user_id=user, day=free_day(app, slug))))
            assert b['upfront_due'] == due and b['status'] == 'requested'


# ------------------------------------------------------------------ quotes
@pytest.mark.parametrize('text,value', [('1500', 1500), ('1,500', 1500), ('KSh 1,500/-', 1500), ('1 500.50', 1500.5), ('', 0), (None, 0)])
def test_amounts_as_people_write_them(text, value):
    assert A.line_amount(text) == value


@pytest.mark.parametrize('text', ['abc', '15oo', '-200', 'nan', '1e9', '999999999999', '²'])
def test_amounts_that_are_mistakes(text):
    with pytest.raises(SV.BookingError):
        A.line_amount(text)


def test_quote_mistake_keeps_what_was_typed(db, job, stk):
    _, tech, _, b_id, path = job('tv-repair', pay='deposit')
    tech.post(path, data={'action': 'arrived'})
    r = quote(tech, path, labels=['Labour', 'Backlight strip'], kinds=['labour', 'part'], amounts=['1,500', 'two k'], where='workshop')
    page = r.data.decode()
    assert r.status_code == 200 and 'is not an amount' in page
    assert 'Backlight strip' in page and '1,500' in page and 'two k' in page and 'Bad strip' in page
    assert re.search(r'value="workshop" checked', page) and '<option selected>60 days' in page
    assert not booking(db, b_id)['quote_status']
    assert 'Write the amount for' in quote(tech, path, labels=['Panel'], amounts=['']).data.decode()
    quote(tech, path, amounts=['1,500'])
    assert booking(db, b_id)['quote_total'] == 1500


def test_big_quote_the_shop_approved_is_not_checked_again(db, job, stk):
    admin, tech, _, b_id, path = job('tv-repair', pay='deposit')
    tech.post(path, data={'action': 'arrived'})
    quote(tech, path, amounts=['45000'])
    assert booking(db, b_id)['quote_status'] == 'check'
    quote(tech, path, 'accepted', amounts=['45000'])                    # not before the shop has looked
    assert booking(db, b_id)['quote_status'] == 'check'
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'approve_quote'})
    quote(tech, path, 'accepted', amounts=['46000'])                    # higher than what the shop let through
    assert booking(db, b_id)['quote_status'] == 'check'
    admin.post(f'/admin/bookings/{b_id}/action', data={'action': 'approve_quote'})
    quote(tech, path, 'accepted', amounts=['46000'])
    assert booking(db, b_id)['quote_status'] == 'accepted'

