"""Quick fixes from the December design review: honest banner prices, promo codes that don't block an order,
free-delivery note, checkout totals, wallet-paid orders, /admin, packing tools, Launch check alerts,
buttons and titles, the product Save bar and tidy numbers."""
from werkzeug.security import generate_password_hash

from shop.preflight import run_checks


def zone(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


def set_settings(db, **values):
    c = db()
    for k, v in values.items():
        c.execute('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value', (k, v))
    c.commit()


def place_order(login, db, checkout_details, product=3):
    jane = login('jane', 'janepass')
    jane.post(f'/cart/add/{product}', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    return db().execute('SELECT MAX(id) FROM orders').fetchone()[0]


# ---------------------------------------------------------------- shop side
def test_banner_shows_the_products_real_price_not_a_typed_one(app, db):
    c = db()
    c.execute("INSERT INTO promotions (title, target_url, promo_price, display_order, is_active) "
              "VALUES ('Headphones week', '/product/1', 1000, 0, 1)")
    c.execute("INSERT INTO promotions (title, target_url, promo_price, display_order, is_active) "
              "VALUES ('Kitchen sale', '/category/Home%20%26%20Kitchen', 500, 1, 1)")
    c.commit()
    page = app.test_client().get('/').get_data(as_text=True)
    assert 'Headphones week' in page and 'Kitchen sale' in page
    assert 'KSh 4,999' in page                                  # the product's own price
    assert 'KSh 1,000' not in page and 'KSh 500' not in page   # prices typed on the banner are never shown
    c.execute("UPDATE products SET status = 'draft' WHERE id = 1")
    c.commit()
    page = app.test_client().get('/').get_data(as_text=True)
    assert 'Headphones week' in page and 'banner-price' not in page.split('Headphones week')[1].split('</a>')[0]


def test_promotion_form_has_no_banner_price_box(login):
    page = login('admin', 'adminpass').get('/admin/promotions/add').get_data(as_text=True)
    assert 'name="promo_price"' not in page and "shows that product's price automatically" in page


def test_phone_home_page_has_a_search_box(app):
    page = app.test_client().get('/').get_data(as_text=True)
    assert 'class="home-search' in page and 'name="query"' in page


def test_code_that_stops_working_after_it_was_applied_shows_the_new_total_first(login, db):
    admin = login('admin', 'adminpass')
    admin.post('/admin/promo-codes', data={'code': 'SAVE100', 'kind': 'amount', 'value': '100', 'per_customer': '1',
                                           'is_active': 'y'})
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    base = {'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone(db, 'Nairobi CBD'),
            'shipping_address': 'Moi Avenue, Nairobi', 'payment_method': 'Cash on Delivery'}
    page = jane.post('/checkout', data={**base, 'promo_code': 'SAVE100', 'apply_promo': '1'}).get_data(as_text=True)
    assert 'name="promo_shown" value="SAVE100"' in page
    c = db()
    c.execute("UPDATE promo_codes SET is_active = 0 WHERE code = 'SAVE100'")
    c.commit()
    page = jane.post('/checkout', data={**base, 'promo_code': 'SAVE100', 'promo_shown': 'SAVE100'}).get_data(as_text=True)
    assert 'The total is now without code SAVE100. Press Place order to go ahead.' in page
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0          # nothing ordered at a higher total
    r = jane.post('/checkout', data={**base, 'promo_code': ''})
    assert r.status_code == 302
    assert db().execute('SELECT total_amount, discount FROM orders').fetchone() == (899 + 150, 0)


def test_cart_says_how_much_more_for_free_delivery(login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})                                # 899, the cheapest offer starts at 3,000
    page = jane.get('/cart').get_data(as_text=True)
    assert 'id="free-delivery-note"' in page and 'KSh 2,101' in page and 'more for free delivery' in page
    jane.post('/cart/add/1', data={'quantity': 1})                                # now 5,898
    page = jane.get('/cart').get_data(as_text=True)
    assert 'more for free delivery' not in page and 'your items come to over' in page


def test_checkout_shows_the_totals_without_opening_the_items(login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    page = jane.get('/checkout').get_data(as_text=True)
    totals = page.index('class="summary-totals')
    assert page.rindex('</details>', 0, totals) > page.rindex('<details', 0, totals)   # the fold closes before the totals
    assert 'placeholder="Your code"' in page and 'KARIBU10' not in page
    assert 'more</small>' in page or ': add KSh' in page                         # delivery options say what's left


def test_my_orders_says_paid_by_wallet(app, login, db, checkout_details):
    admin = login('admin', 'adminpass')
    uid = db().execute("SELECT id FROM users WHERE username='jane'").fetchone()[0]
    admin.post(f'/admin/wallets/{uid}', data={'action': 'topup', 'amount': '2000', 'reference': 'QWE123'})
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'use_wallet': '1'})
    total, wallet_used = db().execute('SELECT total_amount, wallet_used FROM orders').fetchone()
    assert total == 0 and wallet_used == 899
    page = jane.get('/orders').get_data(as_text=True)
    assert 'Paid by wallet' in page and 'KSh 899' in page


# ---------------------------------------------------------------- admin side
def test_admin_address_opens_the_right_home_page(app, login, db):
    r = login('admin', 'adminpass').get('/admin')
    assert r.status_code in (301, 302, 308)
    r = login('admin', 'adminpass').get('/admin/')
    assert r.status_code == 302 and r.headers['Location'].endswith('/admin/dashboard')
    c = db()
    c.execute("INSERT INTO users(username,email,password_hash,is_admin,role,confirmed) VALUES('pack','pack@example.com',?,1,'packer',1)",
              (generate_password_hash('staffpass1'),))
    c.commit()
    r = login('pack', 'staffpass1').get('/admin/')
    assert r.status_code == 302 and '/admin/orders' in r.headers['Location']
    r = app.test_client().get('/admin/')
    assert r.status_code == 302 and '/login' in r.headers['Location']
    r = login('jane', 'janepass').get('/admin/')
    assert r.status_code == 302 and '/admin/dashboard' not in r.headers['Location']


def test_cancelled_order_hides_packing_tools_and_asks_before_cancelling(login, db, checkout_details):
    oid = place_order(login, db, checkout_details)
    admin = login('admin', 'adminpass')
    page = admin.get(f'/admin/orders/{oid}').get_data(as_text=True)
    assert 'packing-slip' in page and 'id="status-form"' in page and 'confirm(' in page
    assert 'order-first order-lg-last order-actions' in page          # on a phone the action cards come first
    c = db()
    c.execute("UPDATE orders SET status = 'Cancelled' WHERE id = ?", (oid,))
    c.commit()
    page = admin.get(f'/admin/orders/{oid}').get_data(as_text=True)
    assert f'/admin/orders/{oid}/packing-slip' not in page and 'Upload &amp; ask' not in page
    slip = admin.get(f'/admin/orders/{oid}/packing-slip').get_data(as_text=True)
    assert "don't pack or send this order" in slip


def test_order_with_no_items_gets_a_red_warning(login, db, checkout_details):
    oid = place_order(login, db, checkout_details)
    c = db()
    c.execute('DELETE FROM order_items WHERE order_id = ?', (oid,))
    c.commit()
    admin = login('admin', 'adminpass')
    assert 'This order has no items' in admin.get(f'/admin/orders/{oid}').get_data(as_text=True)
    assert 'NO ITEMS on this order' in admin.get(f'/admin/orders/{oid}/packing-slip').get_data(as_text=True)


def _alert_line(app):
    with app.app_context():
        checks = run_checks()
    return [c for c in checks if 'alert' in c['title'].lower()][0]


def test_launch_check_is_green_only_when_an_alert_can_be_sent(app, db, monkeypatch):
    monkeypatch.delenv('AT_USERNAME', raising=False)
    monkeypatch.delenv('AT_API_KEY', raising=False)
    monkeypatch.delenv('WHATSAPP_TOKEN', raising=False)
    line = _alert_line(app)
    assert line['level'] == 'warn' and line['title'] == 'Nobody gets new-order and problem alerts'
    set_settings(db, alert_phones='0711000001')
    line = _alert_line(app)
    assert line['level'] == 'warn' and line['title'] == 'Order alerts are set up but none can be sent yet'
    assert "SMS and WhatsApp aren't connected" in line['fix']
    set_settings(db, alert_email='owner@example.com')                 # the test app can send email
    line = _alert_line(app)
    assert line['level'] == 'ok' and line['title'] == 'Staff get order and problem alerts by email'
    monkeypatch.setenv('AT_USERNAME', 'esashop')
    monkeypatch.setenv('AT_API_KEY', 'live-key')
    assert _alert_line(app)['title'] == 'Staff get order and problem alerts by SMS and email'


def test_add_buttons_are_orange_and_titles_match(login):
    admin = login('admin', 'adminpass')
    for url, label in (('/admin/members', 'Add member'), ('/admin/promo-codes', 'New code'), ('/admin/delivery', 'Add an option')):
        page = admin.get(url).get_data(as_text=True)
        assert 'btn btn-cart"><i' in page.split(label)[0][-200:], url
    page = admin.get('/admin/promotions').get_data(as_text=True)
    assert 'page-title-text">Promotions<' in page and 'Manage Promotions' not in page
    page = admin.get('/admin/delivery').get_data(as_text=True)
    assert 'page-title-text">Delivery & pickup<' in page


def test_product_form_has_a_save_bar(login, db):
    admin = login('admin', 'adminpass')
    page = admin.get('/admin/products/edit/1').get_data(as_text=True)
    bar = page.split('product-save-bar')[1]
    assert 'Save changes' in bar.split('</div>')[0] and 'btn-primary' in bar.split('</div>')[0]
    page = admin.get('/admin/products/add').get_data(as_text=True)
    assert 'btn-cart' in page.split('product-save-bar')[1].split('</div>')[0]


def test_numbers_and_records_read_like_people_wrote_them(login, db, checkout_details):
    admin = login('admin', 'adminpass')
    admin.post('/admin/promo-codes', data={'code': 'BIG', 'kind': 'percent', 'value': '10', 'max_discount': '500',
                                           'min_order': '5000', 'per_customer': '1', 'is_active': 'y'})
    code_id = db().execute("SELECT id FROM promo_codes WHERE code='BIG'").fetchone()[0]
    page = admin.get(f'/admin/promo-codes/{code_id}/edit').get_data(as_text=True)
    assert 'value="500"' in page and 'value="5000"' in page and '500.0' not in page

    oid = place_order(login, db, checkout_details)
    page = admin.get('/admin/activity_logs').get_data(as_text=True)
    assert f'href="/admin/orders/{oid}">#{oid}</a>' in page
    assert 'Order ID:' not in page and '.0,' not in page and '.0<' not in page

    page = admin.get('/admin/reports/sales-by-product?start_date=2026-11-14&end_date=2026-11-20').get_data(as_text=True)
    assert '14 Nov 2026' in page

    page = admin.get('/admin/products').get_data(as_text=True)
    assert 'data-confirm="Delete Notebook A5 #12? This cannot be undone."' in page
