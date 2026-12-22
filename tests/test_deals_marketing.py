"""Deals, codes, reminders and alerts say what is really true for this customer."""
from datetime import datetime

from shop import reminders
from shop.extensions import mail
from tests import test_cart_reminders as R
from tests import test_deals as D
from tests import test_import_photo_links as L

deal, fake_mpesa, daytime, preview_dir = D.deal, D.fake_mpesa, R.daytime, L.preview_dir


def test_the_per_person_limit_counts_earlier_orders(app, login, db, deal):
    amos = login('amos', 'pass1234')
    D.join_and_order(amos, db, deal, qty=1, app=app)                                    # the deal allows 2 each
    r = amos.post(f'/deals/{deal}/join', data={'quantity': 2}, follow_redirects=True).data
    assert b"You can have 1 more in this deal" in r
    c = db(); c.execute('UPDATE carts SET quantity = 2'); c.commit()
    r = amos.post('/checkout', data={'contact_name': 'Amos', 'contact_phone': '0712345678', 'delivery_zone': D.zone_id(db, 'Nairobi CBD'),
                                     'shipping_address': 'Moi Ave', 'payment_method': 'Lipa na M-Pesa'}, follow_redirects=True).data
    assert b'you have already ordered 1' in r and db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 1
    c = db(); c.execute('UPDATE carts SET quantity = 1'); c.commit()
    D.join_and_order(amos, db, deal, qty=1, app=app)
    assert db().execute('SELECT SUM(quantity) FROM order_items').fetchone()[0] == 2
    assert b'with the most one person can order' in amos.get(f'/deals/{deal}').data
    assert b'already ordered them' in amos.post(f'/deals/{deal}/join', data={'quantity': 1}, follow_redirects=True).data


def test_a_deal_never_costs_more_than_the_normal_price(login, db, deal):
    c = db(); c.execute('UPDATE products SET price = 1700 WHERE id = 5'); c.commit()   # the deal starts at 2,000
    amos = login('amos', 'pass1234')
    page = amos.get(f'/deals/{deal}').get_data(as_text=True)
    assert 'KSh 2,000' not in page and 'never pay more than KSh 1,700' in page and 'to unlock KSh 1,600' in page
    D.join_and_order(amos, db, deal)
    assert db().execute('SELECT price FROM order_items').fetchone()[0] == 1700


def test_extending_a_deal_tells_the_people_who_wait(app, login, db, deal):
    amos = login('amos', 'pass1234')
    D.join_and_order(amos, db, deal, app=app)
    with mail.record_messages() as sent:
        login('admin', 'adminpass').post(f'/admin/deals/{deal}/extend', data={'ends_at': '2099-02-01T18:00'})
    told = [m for m in sent if m.recipients == ['amos@example.com']]
    assert len(told) == 1 and 'was extended' in told[0].subject and '01 Feb 2099' in told[0].body


def test_reminder_only_offers_a_code_the_customer_can_use(app, login, db):
    c = db()
    c.execute("INSERT INTO promo_codes (code, kind, value, first_order_only) VALUES ('KARIBU10', 'percent', 10, 1)")
    c.execute("INSERT INTO orders (user_id, total_amount, status) VALUES (2, 100, 'Delivered')")
    c.commit()
    login('admin', 'adminpass').post('/admin/settings', data={'cart_reminder_code': 'KARIBU10'})
    login('jane', 'janepass').post('/cart/add/5', data={'quantity': 1})
    R.age_cart(db, 10)
    n, sent = R.run(app)
    assert n == 1 and 'KARIBU10' not in sent[0].html + sent[0].body


def test_no_reminders_at_night(app, login, db, monkeypatch):
    monkeypatch.undo()                                                                 # the real is_daytime again

    class Clock(datetime):
        hour_now = 2

        @classmethod
        def now(cls, tz=None):
            real = datetime.now(tz)
            return real.replace(hour=cls.hour_now) if tz is reminders.SHOP_TZ else real
    monkeypatch.setattr(reminders, 'datetime', Clock)
    login('jane', 'janepass').post('/cart/add/5', data={'quantity': 1})
    R.age_cart(db, 10)
    assert R.run(app)[0] == 0
    Clock.hour_now = 9
    assert R.run(app)[0] == 1                                                          # it goes out in the morning


def test_no_price_alert_for_something_that_cannot_be_bought(login, db):
    jane, admin = login('jane', 'janepass'), login('admin', 'adminpass')
    jane.post('/wishlist/add/4')                                                       # running shoes: sold out
    jane.post('/wishlist/add/5')
    c = db(); c.execute("UPDATE products SET status = 'archived' WHERE id = 5"); c.commit()
    form = {'name': 'Running Shoes', 'category': 'Fashion & Wear', 'description': 'x', 'status': 'active', 'price': '2000', 'stock': '0'}
    with mail.record_messages() as sent:
        admin.post('/admin/products/edit/4', data=form)
        from tests.test_bulk_tools import confirm, csv_file, upload
        confirm(admin, upload(admin, csv_file([['Electric Kettle', 'Home & Kitchen', '1500', '', '9', '', '', '', '', '']])).data.decode())
    assert float(db().execute('SELECT price FROM products WHERE id = 5').fetchone()[0]) == 1500
    assert not [m for m in sent if 'Jane@Example.com' in m.recipients]
    with mail.record_messages() as sent:
        admin.post('/admin/products/edit/4', data={**form, 'stock': '3'})
    assert 'Back in stock' in sent[0].subject


def test_a_code_that_starts_later_says_so(login, db, app):
    c = db()
    c.execute("INSERT INTO promo_codes (code, kind, value, starts_at) VALUES ('XMAS', 'percent', 10, '2099-12-01 05:00:00')")
    c.commit()
    page = app.test_client().get('/promo/XMAS', follow_redirects=True).get_data(as_text=True)
    assert 'It works from 01 Dec 2099' in page and 'added at checkout' not in page


def test_a_code_link_says_the_rules(db, app):
    c = db()
    c.execute("INSERT INTO promo_codes (code, kind, value, first_order_only, min_order) VALUES ('KARIBU10', 'percent', 10, 1, 1500)")
    c.commit()
    page = app.test_client().get('/promo/KARIBU10', follow_redirects=True).get_data(as_text=True)
    assert '10% off, for your first order and when you spend KSh 1,500 or more.' in page
