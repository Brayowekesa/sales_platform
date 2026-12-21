"""Products can be drafts or archived, and categories have their own table (critique H5)."""
from shop import categories
from shop.db import get_db_connection
from tests.conftest import connect


def status_of(db, pid):
    return db().execute('SELECT status FROM products WHERE id = ?', (pid,)).fetchone()[0]


def set_status(db, pid, status):
    c = db()
    c.execute('UPDATE products SET status = ? WHERE id = ?', (status, pid))
    c.commit()


def test_migration_adds_status_categories_and_drops_unused_sale_columns(app, db):
    c = db()
    assert {r[0] for r in c.execute('SELECT DISTINCT status FROM products').fetchall()} == {'active'}
    names = [r[0] for r in c.execute('SELECT name FROM categories ORDER BY sort_order').fetchall()]
    assert names[:3] == ['Electronics', 'Home & Kitchen', 'Fashion & Wear']
    assert c.execute("SELECT slug FROM categories WHERE name = 'Home & Kitchen'").fetchone()[0] == 'home-kitchen'
    if c.dialect == 'sqlite':
        columns = [r[1] for r in c.execute('PRAGMA table_info(products)').fetchall()]
    else:
        columns = [r[0] for r in c.execute("SELECT column_name FROM information_schema.columns "
                                           "WHERE table_name = 'products'").fetchall()]
    assert 'status' in columns
    assert not {'sale_start_date', 'sale_end_date', 'is_on_sale'} & set(columns)


def test_draft_is_hidden_from_customers_but_staff_can_preview(app, db, login):
    set_status(db, 1, 'draft')
    shopper = app.test_client()
    assert 'Wireless Headphones' not in shopper.get('/').get_data(as_text=True)
    assert 'Wireless Headphones' not in shopper.get('/search?query=headphones').get_data(as_text=True)
    assert '/product/1<' not in shopper.get('/sitemap.xml').get_data(as_text=True)
    assert shopper.get('/product/1').status_code == 404                  # the "page not found" page
    page = login('admin', 'adminpass').get('/product/1')
    assert page.status_code == 200 and 'Draft: only staff can see this page' in page.get_data(as_text=True)
    assert 'noindex' in page.headers.get('X-Robots-Tag', '')


def test_archived_product_page_opens_but_cannot_be_bought(app, db, login):
    set_status(db, 3, 'archived')
    html = app.test_client().get('/product/3').get_data(as_text=True)
    assert 'No longer sold' in html and 'id="add-to-cart-form"' not in html
    jane = login('jane', 'janepass')
    resp = jane.post('/cart/add/3', data={'quantity': 1}, headers={'X-Requested-With': 'XMLHttpRequest'})
    assert resp.status_code == 400 and 'no longer sold' in resp.get_json()['message']
    assert db().execute('SELECT COUNT(*) FROM carts').fetchone()[0] == 0
    jane.post('/wishlist/add/3')
    assert db().execute('SELECT COUNT(*) FROM wishlists').fetchone()[0] == 0


def test_cart_item_archived_later_blocks_checkout(app, db, login, checkout_details):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    set_status(db, 3, 'archived')
    assert 'no longer sold' in jane.get('/cart').get_data(as_text=True)
    resp = jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    assert resp.status_code == 302 and resp.headers['Location'].endswith('/cart')
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0


def test_delete_archives_a_product_that_is_in_past_orders(app, db, login, checkout_details):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    admin = login('admin', 'adminpass')
    admin.post('/admin/products/delete/3')
    assert status_of(db, 3) == 'archived'                                 # kept for the order, gone from the shop
    admin.post('/admin/products/delete/5')                                # never ordered: really deleted
    assert db().execute('SELECT COUNT(*) FROM products WHERE id = 5').fetchone()[0] == 0
    listing = admin.get('/admin/products?q=Cotton').get_data(as_text=True)
    assert 'Cotton T-Shirt' not in listing                                # archived ones are hidden by default
    assert 'Cotton T-Shirt' in admin.get('/admin/products?q=Cotton&status=archived').get_data(as_text=True)
    admin.post('/admin/products/3/status', data={'status': 'active'})
    assert status_of(db, 3) == 'active'


def test_product_form_saves_status_and_new_categories_join_the_list(app, db, login):
    admin = login('admin', 'adminpass')
    admin.post('/admin/products/add', data={'name': 'Desk Lamp', 'price': '1500', 'category': 'Office & School',
                                            'stock': '5', 'status': 'draft', 'description': ''})
    assert db().execute("SELECT status FROM products WHERE name = 'Desk Lamp'").fetchone()[0] == 'draft'
    with app.app_context(), get_db_connection() as conn:
        categories.ensure(conn, 'Garden')
        assert 'Garden' in categories.names(conn)


def test_shop_menu_follows_the_owners_order_and_hides_hidden_ones(app, db, login):
    c = db()
    c.execute("UPDATE categories SET sort_order = 1 WHERE name = 'Office & School'")
    c.execute("UPDATE categories SET is_active = 0 WHERE name = 'Electronics'")
    c.commit()
    with app.app_context(), get_db_connection() as conn:
        menu = categories.menu(conn)
    assert menu[0] == 'Office & School' and 'Electronics' not in menu
    assert 'Books' not in menu                    # added straight in the database: not in the list yet
    admin = login('admin', 'adminpass')
    assert 'Books' in admin.get('/admin/products/categories').get_data(as_text=True)   # the page adopts it
    with app.app_context(), get_db_connection() as conn:
        assert 'Books' in categories.menu(conn, limit=100)


def test_renaming_a_category_moves_its_products_and_delete_needs_it_empty(app, db, login):
    admin = login('admin', 'adminpass')
    cid = db().execute("SELECT id FROM categories WHERE name = 'Home & Kitchen'").fetchone()[0]
    admin.post('/admin/products/categories', data={'action': 'save', 'id': cid, 'name': 'Home', 'sort_order': '5',
                                                   'is_active': '1'})
    c = connect(app)
    assert c.execute("SELECT COUNT(*) FROM products WHERE category = 'Home'").fetchone()[0] == 2
    assert c.execute('SELECT slug FROM categories WHERE id = ?', (cid,)).fetchone()[0] == 'home'
    admin.post('/admin/products/categories', data={'action': 'delete', 'id': cid})
    assert c.execute('SELECT COUNT(*) FROM categories WHERE id = ?', (cid,)).fetchone()[0] == 1   # still used
    admin.post('/admin/products/categories', data={'action': 'add', 'name': 'Toys'})
    toys = c.execute("SELECT id FROM categories WHERE name = 'Toys'").fetchone()[0]
    admin.post('/admin/products/categories', data={'action': 'delete', 'id': toys})
    assert c.execute("SELECT COUNT(*) FROM categories WHERE name = 'Toys'").fetchone()[0] == 0
    c.close()


def test_deals_and_suggestions_skip_products_that_are_not_on_sale(app, db):
    c = db()
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) "
              "VALUES (5, 'Kettle deal', '[[1, 2000], [3, 1800]]', 2, '2099-01-01 00:00:00')")
    c.commit()
    deal = c.execute('SELECT id FROM group_deals').fetchone()
    assert 'Kettle deal' in app.test_client().get('/deals').get_data(as_text=True)
    set_status(db, 5, 'archived')
    shopper = app.test_client()
    assert 'Kettle deal' not in shopper.get('/deals').get_data(as_text=True)
    assert shopper.get(f'/deals/{deal[0]}').status_code == 404
    with app.test_request_context():
        from flask import session
        from shop.recommend import recently_viewed
        session['rv'] = [5, 6]
        with get_db_connection() as conn:
            assert [p['id'] for p in recently_viewed(conn)] == [6]
