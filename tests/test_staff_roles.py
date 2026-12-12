"""Staff roles: owner, manager, packer (critique H7)."""
from werkzeug.security import generate_password_hash

from shop import roles


def add_staff(db, username, role):
    c = db()
    c.execute("INSERT INTO users(username,email,password_hash,is_admin,role,confirmed) VALUES(?,?,?,1,?,1)",
              (username, f'{username}@example.com', generate_password_hash('staffpass1'), role))
    c.commit()


def place_cod_order(login, checkout_details, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    return db().execute('SELECT MAX(id) FROM orders').fetchone()[0]


def test_existing_admins_keep_full_access(app, db, login):
    # the seeded admin has no role (added straight in the database): still the owner
    assert db().execute('SELECT role FROM users WHERE id = 1').fetchone()[0] is None
    assert login('admin', 'adminpass').get('/admin/settings').status_code == 200

    class Legacy:                    # a staff account with no role yet is treated as owner
        is_authenticated, is_admin, role = True, 1, None
    assert roles.role_of(Legacy()) == roles.OWNER


def test_packer_sees_orders_and_packing_only(app, db, login, checkout_details):
    add_staff(db, 'pete', 'packer')
    oid = place_cod_order(login, checkout_details, db)
    pete = login('pete', 'staffpass1')
    assert pete.get('/admin/orders').status_code == 200
    page = pete.get(f'/admin/orders/{oid}').get_data(as_text=True)
    assert 'Packer' in page and 'Wallets' not in page and 'Shop settings' not in page
    for path in ('/admin/dashboard', '/admin/settings', '/admin/wallets', '/admin/members', '/admin/products',
                 '/admin/payments', '/admin/activity_logs'):
        resp = pete.get(path)
        assert resp.status_code == 302 and resp.headers['Location'].endswith('/admin/orders'), path
    assert pete.get(f'/admin/orders/{oid}/packing-slip').status_code == 200


def test_packer_can_only_ship_a_confirmed_order(app, db, login, checkout_details):
    add_staff(db, 'pete', 'packer')
    oid = place_cod_order(login, checkout_details, db)                     # COD: Processing
    pete = login('pete', 'staffpass1')
    pete.post(f'/admin/orders/update_status/{oid}', data={'status': 'Cancelled'})
    assert db().execute('SELECT status FROM orders WHERE id = ?', (oid,)).fetchone()[0] == 'Processing'
    pete.post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped'})
    assert db().execute('SELECT status FROM orders WHERE id = ?', (oid,)).fetchone()[0] == 'Shipped'
    pete.post(f'/admin/orders/update_status/{oid}', data={'status': 'Delivered', 'override_reason': 'x'})
    assert db().execute('SELECT status FROM orders WHERE id = ?', (oid,)).fetchone()[0] == 'Shipped'


def test_manager_runs_the_shop_but_cannot_move_money(app, db, login, checkout_details):
    add_staff(db, 'mary', 'manager')
    oid = place_cod_order(login, checkout_details, db)
    mary = login('mary', 'staffpass1')
    for path in ('/admin/dashboard', '/admin/products', '/admin/products/categories', '/admin/promo-codes',
                 '/admin/deals', '/admin/returns', '/admin/reports/sales-over-time'):
        assert mary.get(path).status_code == 200, path
    for path in ('/admin/settings', '/admin/wallets', '/admin/members', '/admin/payments', '/admin/delivery'):
        assert mary.get(path).status_code == 302, path
    for status in ('Shipped', 'Delivered'):
        mary.post(f'/admin/orders/update_status/{oid}', data={'status': status, 'override_reason': 'cash taken'})
    mary.post(f'/admin/orders/update_status/{oid}', data={'status': 'Refunded'})
    assert db().execute('SELECT status FROM orders WHERE id = ?', (oid,)).fetchone()[0] == 'Delivered'
    # refunds are the owner's
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Refunded'})
    assert 'Record refund' not in mary.get(f'/admin/orders/{oid}').get_data(as_text=True)
    mary.post(f'/admin/orders/{oid}/refund', data={'amount': '100', 'method': 'cash', 'reference': 'CASH-1'})
    assert db().execute('SELECT COALESCE(refunded_amount, 0) FROM orders WHERE id = ?', (oid,)).fetchone()[0] == 0
    assert 'Record refund' in admin.get(f'/admin/orders/{oid}').get_data(as_text=True)


def test_owner_sets_roles_but_the_shop_keeps_an_owner(app, db, login):
    add_staff(db, 'mary', 'manager')
    mary_id = db().execute("SELECT id FROM users WHERE username = 'mary'").fetchone()[0]
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/members/edit/{mary_id}', data={'username': 'mary', 'email': 'mary@example.com', 'password': '',
                                                       'confirm_password': '', 'role': 'packer', 'confirmed': 'y'})
    assert db().execute('SELECT is_admin, role FROM users WHERE id = ?', (mary_id,)).fetchone() == (1, 'packer')
    admin.post(f'/admin/members/edit/{mary_id}', data={'username': 'mary', 'email': 'mary@example.com', 'password': '',
                                                       'confirm_password': '', 'role': '', 'confirmed': 'y'})
    assert db().execute('SELECT is_admin, role FROM users WHERE id = ?', (mary_id,)).fetchone() == (0, None)
    # another owner can change the first owner's role while one owner remains
    add_staff(db, 'olga', 'owner')
    login('olga', 'staffpass1').post('/admin/members/edit/1', data={
        'username': 'admin', 'email': 'admin@example.com', 'password': '', 'confirm_password': '', 'role': 'manager',
        'confirmed': 'y'})
    assert db().execute('SELECT role FROM users WHERE id = 1').fetchone()[0] == 'manager'


def test_last_owner_cannot_be_demoted(app, db, login):
    add_staff(db, 'olga', 'owner')
    olga = login('olga', 'staffpass1')
    c = db()
    c.execute("UPDATE users SET role = 'manager' WHERE id = 1")
    c.commit()
    # olga is the only owner and can't demote herself
    olga_id = c.execute("SELECT id FROM users WHERE username = 'olga'").fetchone()[0]
    resp = olga.post(f'/admin/members/edit/{olga_id}', data={'username': 'olga', 'email': 'olga@example.com', 'password': '',
                                                             'confirm_password': '', 'role': 'manager', 'confirmed': 'y'},
                     follow_redirects=True)
    assert db().execute('SELECT role FROM users WHERE id = ?', (olga_id,)).fetchone()[0] == 'owner'
    assert b'remove your own admin rights' in resp.data


def test_new_admin_pages_are_owner_only_by_default():
    class Manager:
        is_authenticated, is_admin, role = True, 1, 'manager'
    assert not roles.can(Manager(), 'admin.some_new_page')
    assert roles.can(Manager(), 'admin.admin_products')


def test_every_page_in_the_role_lists_exists(app):
    endpoints = {rule.endpoint for rule in app.url_map.iter_rules()}
    assert not (roles.MANAGER_PAGES - endpoints)
