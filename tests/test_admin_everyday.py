"""Everyday admin work, found by using every admin page as the owner: what opens, what is refused, what is shown."""
from datetime import datetime, timedelta, timezone
import io
from urllib.parse import quote

import pytest

NAIROBI = timezone(timedelta(hours=3))


def local(**ago_or_ahead):
    return (datetime.now(NAIROBI) + timedelta(**ago_or_ahead)).strftime('%Y-%m-%dT%H:%M')


@pytest.fixture
def admin(login):
    return login('admin', 'adminpass')


def one(db, sql, *args):
    return db().execute(sql, args).fetchone()


# ---------------------------------------------------------------- members
def test_edit_member_opens_with_their_details(admin):
    page = admin.get('/admin/members/edit/2').data.decode()
    assert 'value="jane"' in page and 'value="Jane@Example.com"' in page


@pytest.mark.parametrize('name, email, field', [('JANE', 'new@example.com', 'username'), ('peter', 'jane@example.com', 'email')])
def test_same_name_or_email_in_other_capitals_is_refused(admin, db, name, email, field):
    data = {'username': name, 'email': email, 'password': 'Longpass123', 'confirm_password': 'Longpass123'}
    page = admin.post('/admin/members/add', data=data, follow_redirects=True).data.decode()
    assert f'Another account already uses this {field}.' in page
    assert one(db, 'SELECT COUNT(*) FROM users')[0] == 2
    # the same rule when editing someone else, but keeping your own name is fine
    assert f'already uses this {field}' in admin.post('/admin/members/edit/1', data={
        'username': 'jane' if field == 'username' else 'admin', 'role': 'owner', 'confirmed': 'y',
        'email': 'JANE@example.com' if field == 'email' else 'admin@example.com'}).data.decode()
    admin.post('/admin/members/edit/2', data={'username': 'jane', 'email': 'jane@example.com', 'confirmed': 'y'})
    assert one(db, 'SELECT email FROM users WHERE id = 2')[0] == 'jane@example.com'


def test_members_can_be_searched(admin):
    page = admin.get('/admin/members?q=JAN').data.decode()
    assert 'Edit jane' in page and 'Edit admin' not in page
    page = admin.get('/admin/members?show=staff').data.decode()
    assert 'Edit admin' in page and 'Edit jane' not in page


# ---------------------------------------------------------------- promo codes and banners
def test_a_code_that_already_ended_is_not_added(admin, db):
    data = {'code': 'LATE', 'kind': 'percent', 'value': '10', 'per_customer': '1', 'is_active': 'y'}
    assert 'already passed' in admin.post('/admin/promo-codes', data={**data, 'ends_at': local(days=-1)}).data.decode()
    assert one(db, 'SELECT COUNT(*) FROM promo_codes')[0] == 0
    admin.post('/admin/promo-codes', data={**data, 'ends_at': local(days=1)})
    assert one(db, 'SELECT COUNT(*) FROM promo_codes')[0] == 1


def test_banner_list_says_what_customers_really_see(admin, db):
    c = db()
    c.execute('DELETE FROM promotions')
    for title, starts, ends in (('Now', None, None), ('Over', None, '2026-01-01 00:00:00'), ('Later', '2099-01-01 00:00:00', None)):
        c.execute('INSERT INTO promotions (title, is_active, display_order, starts_at, ends_at) VALUES (?, 1, 0, ?, ?)', (title, starts, ends))
    c.commit()
    page = admin.get('/admin/promotions').data.decode()
    assert page.count('On home page') == 1 and 'Ended 01 Jan' in page and 'Starts 01 Jan' in page
    assert '1 active' in admin.get('/admin/dashboard').data.decode()
    assert 'Shop now' not in admin.get('/').data.decode()          # a banner without a link has nothing to shop


def test_a_file_that_is_not_a_photo_does_not_make_an_empty_banner(admin, db):
    before = one(db, 'SELECT COUNT(*) FROM promotions')[0]
    r = admin.post('/admin/promotions/add', data={'title': 'Xmas', 'is_active': 'y', 'image': (io.BytesIO(b'hello'), 'x.jpg')},
                   content_type='multipart/form-data')
    assert 'Choose another one' in r.data.decode() and one(db, 'SELECT COUNT(*) FROM promotions')[0] == before


# ---------------------------------------------------------------- products
def test_new_product_needs_a_category(admin, db):
    assert 'Choose a category' in admin.get('/admin/products/add').data.decode()
    before = one(db, 'SELECT COUNT(*) FROM products')[0]
    data = {'name': 'Mop', 'price': '500', 'stock': '3', 'status': 'active', 'category': ''}
    admin.post('/admin/products/add', data=data)
    assert one(db, 'SELECT COUNT(*) FROM products')[0] == before
    admin.post('/admin/products/add', data={**data, 'category': 'Electronics'})
    assert one(db, 'SELECT COUNT(*) FROM products')[0] == before + 1


@pytest.mark.parametrize('back, goes_to', [('/admin/products?page=2&stock=low', '/admin/products?page=2&stock=low'),
                                           ('/admin/reports/low-stock?threshold=9', '/admin/reports/low-stock?threshold=9'),
                                           ('https://evil.example/admin/products', '/admin/products'),
                                           ('//evil.example', '/admin/products'), ('/logout', '/admin/products')])
def test_saving_a_product_goes_back_to_the_same_list(admin, back, goes_to):
    r = admin.post('/admin/products/edit/1?back=' + quote(back, safe=''),
                   data={'name': 'Headphones', 'price': '4999', 'stock': '5', 'status': 'active', 'category': 'Electronics'})
    assert r.status_code == 302 and r.headers['Location'] == goes_to


# ---------------------------------------------------------------- orders paid from the wallet
def test_wallet_orders_show_what_they_are_worth(admin, db):
    c = db()
    c.execute("INSERT INTO orders (user_id, subtotal, delivery_fee, total_amount, wallet_used, status, payment_method, payment_status, refund_due)"
              " VALUES (2, 7000, 0, 0, 7000, 'Processing', 'Wallet', 'refund_due', 100)")
    c.commit()
    page = admin.get('/admin/orders').data.decode()
    assert 'KSh 7,000' in page and 'all from wallet' in page
    assert 'All <span class="count">1</span>' in page               # "Refund due" doesn't count the order twice
    assert 'KSh 7,000' in admin.get('/admin/dashboard').data.decode()
    head, row = admin.get('/admin/orders/export.csv').data.decode('utf-8-sig').splitlines()[:2]
    cells = dict(zip(head.split(','), row.split(',')))
    assert cells['Order total'] == '7000.0' and cells['Paid from wallet'] == '7000.0'


# ---------------------------------------------------------------- delivery, settings, technicians
def test_an_empty_delivery_fee_is_not_free_delivery(admin, db):
    data = {'name': 'Mombasa', 'kind': 'delivery', 'is_active': 'y'}
    assert 'Enter the delivery fee' in admin.post('/admin/delivery', data=data).data.decode()
    assert not one(db, "SELECT 1 FROM delivery_zones WHERE name = 'Mombasa'")
    admin.post('/admin/delivery', data={**data, 'fee': '0'})
    fee, covered = one(db, "SELECT fee, services_cover FROM delivery_zones WHERE name = 'Mombasa'")
    assert fee == 0 and covered == 0                                  # technicians only go there once ticked
    assert 'already have an option' in admin.post('/admin/delivery', data={**data, 'name': 'mombasa', 'fee': '500'}).data.decode()
    zone, = one(db, "SELECT id FROM delivery_zones WHERE name = 'Mombasa'")
    admin.post(f'/admin/delivery/{zone}/edit', data={**data, 'fee': '650'})      # its own name is fine
    assert one(db, "SELECT fee FROM delivery_zones WHERE name = 'Mombasa'")[0] == 650


@pytest.mark.parametrize('number, ok', [('12345', False), ('call me', False), ('0712 345 678', True), ('+254 (0)20 123-4567', True)])
def test_shop_phone_numbers_must_be_real(admin, db, number, ok):
    page = admin.post('/admin/settings', data={'phone': number, 'whatsapp': number}, follow_redirects=True).data.decode()
    assert ('Shop settings saved' in page) == ok and ('enter a full phone number' in page) != ok
    assert bool(one(db, "SELECT 1 FROM settings WHERE key = 'whatsapp' AND value = ?", number)) == ok


def test_the_same_technician_is_not_added_twice(admin, db):
    admin.post('/admin/technicians', data={'name': 'Brian', 'phone': '0712000111'})
    page = admin.post('/admin/technicians', data={'name': 'Brian O', 'phone': '+254 712 000 111'}, follow_redirects=True).data.decode()
    assert 'Brian already has that phone number' in page and one(db, 'SELECT COUNT(*) FROM technicians')[0] == 1
