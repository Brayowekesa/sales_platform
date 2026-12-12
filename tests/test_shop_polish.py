"""Search, scheduled banners, shop filters, order history pages and order references (critique M5, L2-L4)."""
import re

import pytest

from shop.search import top_misses


def names_in(html):
    return re.findall(r'class="cell-title"[^>]*>([^<]+)<|product-card-title[^>]*>\s*<a[^>]*>([^<]+)<', html)


# ------------------------------------------------------------------ M5: search
def test_search_shows_items_on_sale_in_stock_first(app, db):
    c = db()
    c.execute("INSERT INTO products(name,description,category,stock,price) VALUES('Running Socks','Socks for running.','Fashion & Wear',5,300)")
    c.execute("UPDATE products SET status = 'archived' WHERE name = 'Cotton T-Shirt'")
    c.commit()
    html = app.test_client().get('/search?query=running').get_data(as_text=True)
    assert html.index('Running Socks') < html.index('Running Shoes')   # sold-out shoes come after
    assert 'Cotton T-Shirt' not in app.test_client().get('/search?query=cotton').get_data(as_text=True)


def test_search_that_finds_nothing_is_counted_for_the_owner(app, db, login):
    shopper = app.test_client()
    for _ in range(2):
        shopper.get('/search?query=Solar+Lamp')
    shopper.get('/search?query=kettle')                                  # found: not counted
    with app.app_context():
        from shop.db import get_db_connection
        with get_db_connection() as conn:
            assert top_misses(conn, '2000-01-01', '2999-12-31') == [{'term': 'solar lamp', 'searches': 2}]
    page = login('admin', 'adminpass').get('/admin/reports/visitors').get_data(as_text=True)
    assert 'Searches that found nothing' in page and 'solar lamp' in page


def test_search_finds_near_spellings_on_postgres(app, db):
    c = db()
    if c.dialect != 'postgres' or not c.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'").fetchone():
        pytest.skip('needs PostgreSQL with pg_trgm')
    html = app.test_client().get('/search?query=headphnes').get_data(as_text=True)
    assert 'Wireless Headphones' in html
    html = app.test_client().get('/search?query=bluetooth').get_data(as_text=True)   # a word in the description
    assert 'Wireless Headphones' in html


def test_search_text_is_not_sql(app):
    for q in ("%", "_", "it's", "\\"):
        assert app.test_client().get('/search', query_string={'query': q}).status_code == 200


# ------------------------------------------------------------------ L2: scheduled banners
def test_banners_show_only_inside_their_dates(app, db):
    c = db()
    for title, starts, ends in (('Now banner', None, None), ('Future banner', '2999-01-01 00:00:00', None),
                                ('Past banner', None, '2000-01-01 00:00:00')):
        c.execute('INSERT INTO promotions (title, is_active, starts_at, ends_at) VALUES (?, 1, ?, ?)', (title, starts, ends))
    c.commit()
    html = app.test_client().get('/').get_data(as_text=True)
    assert 'Now banner' in html and 'Future banner' not in html and 'Past banner' not in html


def test_banner_form_saves_the_schedule_in_utc(app, db, login):
    admin = login('admin', 'adminpass')
    admin.post('/admin/promotions/add', data={'title': 'Black Friday', 'is_active': 'y', 'display_order': '0',
                                              'starts_at': '2099-11-27T00:00', 'ends_at': '2099-11-28T00:00'})
    row = db().execute("SELECT starts_at, ends_at FROM promotions WHERE title = 'Black Friday'").fetchone()
    assert str(row[0]).startswith('2099-11-26 21:00') and str(row[1]).startswith('2099-11-27 21:00')   # Nairobi is UTC+3
    resp = admin.post('/admin/promotions/add', data={'title': 'Backwards', 'is_active': 'y', 'display_order': '0',
                                                     'starts_at': '2099-11-28T00:00', 'ends_at': '2099-11-27T00:00'})
    assert b'The end must be after the start' in resp.data


# ------------------------------------------------------------------ L3: shop grid and order history
def test_shop_grid_hides_sold_out_by_default_and_filters_by_price(app):
    shopper = app.test_client()
    assert 'Running Shoes' not in shopper.get('/?category=Fashion+%26+Wear').get_data(as_text=True)
    assert 'Running Shoes' in shopper.get('/?category=Fashion+%26+Wear&stock=all').get_data(as_text=True)
    html = shopper.get('/?min_price=2000&max_price=5000').get_data(as_text=True)
    grid = html[html.index('id="all-products"'):]
    assert 'Wireless Headphones' in grid and 'Electric Kettle' in grid
    assert 'Smartphone X2' not in grid and 'Cotton T-Shirt' not in grid


def test_order_history_has_pages_of_20(app, db, login):
    c = db()
    for i in range(25):
        c.execute("INSERT INTO orders (user_id, total_amount, status, ref) VALUES (2, ?, 'Delivered', ?)", (100 + i, f'ESA-T{i:05d}'))
    c.commit()
    jane = login('jane', 'janepass')
    first = jane.get('/orders').get_data(as_text=True)
    second = jane.get('/orders?page=2').get_data(as_text=True)
    assert first.count('class="order-row"') == 20 and second.count('class="order-row"') == 5
    assert 'ESA-T00024' in first and 'ESA-T00000' in second


# ------------------------------------------------------------------ L4: order references
def test_orders_get_a_reference_customers_see_and_mpesa_shows(app, db, login, checkout_details, monkeypatch):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    oid, ref = db().execute('SELECT id, ref FROM orders').fetchone()
    assert re.fullmatch(r'ESA-[A-HJ-NP-Z2-9]{6}', ref)
    page = jane.get(f'/orders/{oid}').get_data(as_text=True)
    assert f'Order {ref}' in page
    import shop.payments as payments

    class Fake:
        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self.data
    sent = {}
    monkeypatch.setattr(payments.requests, 'get', lambda url, **kw: Fake({'access_token': 't'}))
    monkeypatch.setattr(payments.requests, 'post', lambda url, json, **kw: sent.update(json) or Fake({'ResponseCode': '0'}))
    with app.app_context():
        payments.lipa_na_mpesa_stk_push(100, '0712345678', oid)
    assert sent['AccountReference'] == ref
