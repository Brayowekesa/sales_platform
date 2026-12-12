"""Caching, a quieter activity log, exact money on PostgreSQL and the store credit lock (critique M1-M4)."""
import pytest

from shop import jobs, referrals
from shop.db import get_db_connection


def set_setting(db, key, value):
    c = db()
    c.execute('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value',
              (key, value))
    c.commit()


# ------------------------------------------------------------------ M1: short caches
def test_settings_are_cached_briefly_and_refreshed_when_staff_save(app, db, login):
    app.config['SHOP_CACHE_SECONDS'] = 60
    set_setting(db, 'phone', '0711 000 001')
    shopper = app.test_client()
    assert '0711 000 001' in shopper.get('/contact').get_data(as_text=True)
    set_setting(db, 'phone', '0722 000 002')                     # changed behind the app's back
    assert '0711 000 001' in shopper.get('/contact').get_data(as_text=True)
    admin = login('admin', 'adminpass')
    admin.post('/admin/products/categories', data={'action': 'add', 'name': 'Toys'})   # any staff save clears it
    assert '0722 000 002' in shopper.get('/contact').get_data(as_text=True)


def test_one_request_reads_settings_once(app, db, monkeypatch):
    import shop.helpers as h
    calls = []
    real = h._load_settings
    monkeypatch.setattr(h, '_load_settings', lambda: calls.append(1) or real())
    app.test_client().get('/product/1')                          # the page asks for settings several times
    assert len(calls) == 1


# ------------------------------------------------------------------ M2: activity log
def test_shopper_noise_stays_out_of_the_activity_log(app, db, login):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.post('/wishlist/add/5')
    jane.get('/search?query=kettle')
    actions = {r[0] for r in db().execute('SELECT action FROM activity_logs').fetchall()}
    assert not actions & {'Added to cart', 'Added to wishlist', 'Search performed'}
    assert 'Logged in' in actions                                 # account security events are kept


def test_old_customer_entries_are_deleted_staff_entries_kept(app, db):
    c = db()
    c.execute("INSERT INTO activity_logs (action, timestamp) VALUES ('Logged in', '2020-01-01 00:00:00')")
    c.execute("INSERT INTO activity_logs (action, timestamp) VALUES ('Admin edited product', '2020-01-01 00:00:00')")
    c.execute("INSERT INTO activity_logs (action) VALUES ('Logged in')")
    c.commit()
    with app.app_context():
        assert jobs.delete_old_logs() == 1
    assert sorted(r[0] for r in db().execute('SELECT action FROM activity_logs').fetchall()) == \
        ['Admin edited product', 'Logged in']


# ------------------------------------------------------------------ M3: exact money
def test_money_columns_are_exact_on_postgres(app, db):
    c = db()
    if c.dialect != 'postgres':
        pytest.skip('PostgreSQL only (SQLite is for local development)')
    kinds = dict(c.execute("SELECT table_name || '.' || column_name, data_type FROM information_schema.columns "
                           "WHERE table_schema = 'public' AND table_name IN ('orders', 'wallet_entries', 'products')"
                           ).fetchall())
    assert kinds['orders.total_amount'] == kinds['wallet_entries.amount'] == kinds['products.price'] == 'numeric'
    assert kinds['orders.delivery_lat'] == 'double precision'      # map pins aren't money
    c.execute("INSERT INTO credits (user_id, amount, kind) VALUES (2, 0.1, 'welcome'), (2, 0.2, 'welcome')")
    c.commit()
    total = c.execute('SELECT SUM(amount) FROM credits WHERE user_id = 2').fetchone()[0]
    assert total == 0.3 and isinstance(total, float)                # not 0.30000000000000004


# ------------------------------------------------------------------ M4: store credit lock
def test_credit_cannot_be_spent_twice(app, db):
    c = db()
    c.execute("INSERT INTO credits (user_id, amount, kind) VALUES (2, 100, 'welcome')")
    c.commit()
    with app.app_context(), get_db_connection() as conn:
        referrals.spend(conn, 2, None, 80)
        with pytest.raises(referrals.CreditError):
            referrals.spend(conn, 2, None, 80)                     # the second tab's checkout
        assert referrals.balance(conn, 2) == 20
