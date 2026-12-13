"""Promo codes: percent / amount / free delivery, the rules, uses, and where the discount shows."""
from datetime import datetime, timedelta, timezone

from werkzeug.security import generate_password_hash


def zone(db, name='Nairobi CBD'):
    return str(db().execute('SELECT id, fee FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


def fee(db, name='Nairobi CBD'):
    return db().execute('SELECT fee FROM delivery_zones WHERE name=?', (name,)).fetchone()[0]


def add_code(admin, **kw):
    data = {'code': 'karibu10', 'kind': 'percent', 'value': '10', 'per_customer': '1', 'is_active': 'y'}
    data.update(kw)
    return admin.post('/admin/promo-codes', data=data, follow_redirects=True)


def order_data(db, code=None, **extra):
    d = {'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone(db),
         'shipping_address': 'Moi Avenue, Nairobi', 'payment_method': 'Cash on Delivery'}
    if code:
        d['promo_code'] = code
    d.update(extra)
    return d


def last_order(db):
    return db().execute('SELECT id, subtotal, delivery_fee, discount, total_amount, promo_code FROM orders ORDER BY id DESC').fetchone()


def uses(db, code='KARIBU10'):
    return db().execute('SELECT uses FROM promo_codes WHERE code=?', (code,)).fetchone()[0]


def new_customer(db, name='bob'):
    c = db()
    c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES(?,?,?,1)",
              (name, f'{name}@example.com', generate_password_hash('secretpass1')))
    c.commit()
    return name, 'secretpass1'


def test_admin_creates_code_and_customer_saves_10_percent(login, db):
    admin = login('admin', 'adminpass')
    r = add_code(admin, note='Instagram December')
    assert b'Code KARIBU10 added' in r.data                      # typed in small letters, saved in capitals
    page = admin.get('/admin/promo-codes').data.decode()
    assert 'KARIBU10' in page and '10% off' in page and 'Active' in page and '/promo/KARIBU10' in page

    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 2})              # 2 x 899 = 1,798
    r = jane.post('/checkout', data=order_data(db, 'karibu10', apply_promo='1'), follow_redirects=True)
    html = r.data.decode()
    assert 'Code KARIBU10 applied' in html and 'KSh 179' in html
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0   # "Apply" doesn't order

    jane.post('/checkout', data=order_data(db, 'KARIBU10'))
    oid, subtotal, delivery, discount, total, code = last_order(db)
    assert (subtotal, discount, code) == (1798, 179, 'KARIBU10')          # 10% rounded down to whole shillings
    assert total == subtotal + delivery - 179
    assert uses(db) == 1
    page = jane.get(f'/orders/{oid}').data.decode()
    assert 'Promo code KARIBU10' in page and '- KSh 179' in page
    assert 'Promo code KARIBU10' in jane.get(f'/orders/{oid}/receipt').data.decode()
    assert '- KSh 179' in admin.get(f'/admin/orders/{oid}').data.decode()


def test_once_per_customer_and_cancel_gives_the_use_back(login, db):
    add_code(login('admin', 'adminpass'), max_uses='5')
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.post('/checkout', data=order_data(db, 'KARIBU10'))
    oid = last_order(db)[0]
    jane.post('/cart/add/3', data={'quantity': 1})
    r = jane.post('/checkout', data=order_data(db, 'KARIBU10', apply_promo='1'))
    assert b"already used that code" in r.data and last_order(db)[0] == oid   # refused, nothing ordered
    jane.post(f'/orders/{oid}/cancel', data={'reason': 'changed_mind'})
    assert uses(db) == 0
    jane.post('/checkout', data=order_data(db, 'KARIBU10'))                    # can use it again now
    assert last_order(db)[0] != oid and last_order(db)[5] == 'KARIBU10' and uses(db) == 1


def test_fixed_amount_min_spend_and_used_up(login, db):
    add_code(login('admin', 'adminpass'), code='SAVE300', kind='amount', value='300', min_order='2000', max_uses='1')
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})                              # KSh 899: below the minimum
    r = jane.post('/checkout', data=order_data(db, 'SAVE300', apply_promo='1'))
    assert b'Spend KSh 2,000 or more' in r.data
    jane.post('/cart/add/3', data={'quantity': 2})                              # now 2,697
    jane.post('/checkout', data=order_data(db, 'SAVE300'))
    assert last_order(db)[3] == 300 and uses(db, 'SAVE300') == 1
    bob = login(*new_customer(db))
    bob.post('/cart/add/5', data={'quantity': 1})
    r = bob.post('/checkout', data=order_data(db, 'SAVE300', apply_promo='1'))
    assert b'fully used up' in r.data


def test_free_delivery_first_order_only_and_wrong_codes(login, db):
    admin = login('admin', 'adminpass')
    add_code(admin, code='FREESHIP', kind='free_delivery', value='', first_order_only='y')
    yesterday = (datetime.now(timezone(timedelta(hours=3))) - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M')
    add_code(admin, code='OLDCODE', ends_at=yesterday)
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    assert b'valid. Please check the spelling' in jane.post('/checkout', data=order_data(db, 'NOPE', apply_promo='1')).data
    assert b'has expired' in jane.post('/checkout', data=order_data(db, 'oldcode', apply_promo='1')).data
    jane.post('/checkout', data=order_data(db, 'FREESHIP'))
    _, subtotal, delivery, discount, total, _ = last_order(db)
    assert delivery == fee(db) and discount == delivery and total == subtotal
    jane.post('/cart/add/3', data={'quantity': 1})
    r = jane.post('/checkout', data=order_data(db, 'FREESHIP', apply_promo='1'))
    assert b'first orders only' in r.data and b'placeholder="Your code"' in r.data
    # a typed code that doesn't apply doesn't stop the order: the total shown never had its discount,
    # so the order goes through at that total and the customer is told why the code wasn't used
    r = jane.post('/checkout', data=order_data(db, 'NOPE'), follow_redirects=True)
    assert b'Your order is placed without code NOPE. That code isn&#39;t valid' in r.data
    _, subtotal, delivery, discount, total, code = last_order(db)
    assert code is None and discount == 0 and total == subtotal + delivery


def test_shared_link_saves_the_code_for_checkout(login, db):
    add_code(login('admin', 'adminpass'))
    jane = login('jane', 'janepass')
    r = jane.get('/promo/karibu10', follow_redirects=True)
    assert b'Code KARIBU10 saved' in r.data
    jane.post('/cart/add/3', data={'quantity': 1})
    page = jane.get('/checkout').data.decode()
    assert 'KARIBU10' in page and 'Remove' in page and '- KSh 89' in page
    jane.post('/checkout', data=order_data(db, remove_promo='1'))
    assert 'Have a promo code?' in jane.get('/checkout').data.decode()      # removed, and forgotten
    assert b'available any more' in jane.get('/promo/whatever', follow_redirects=True).data


def test_switched_off_code_and_admin_edit(login, db):
    admin = login('admin', 'adminpass')
    add_code(admin)
    cid = db().execute("SELECT id FROM promo_codes WHERE code='KARIBU10'").fetchone()[0]
    admin.post(f'/admin/promo-codes/{cid}/toggle')
    assert 'Off' in admin.get('/admin/promo-codes').data.decode()
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    assert b'valid. Please check the spelling' in jane.post('/checkout', data=order_data(db, 'KARIBU10', apply_promo='1')).data
    r = admin.post(f'/admin/promo-codes/{cid}/edit', data={'code': 'KARIBU15', 'kind': 'percent', 'value': '15',
                                                        'per_customer': '1', 'is_active': 'y'}, follow_redirects=True)
    assert b'Code KARIBU15 saved' in r.data
    assert b'Enter a percent between 1 and 90' in add_code(admin, code='TOOBIG', value='95').data
    assert b'already exists' in add_code(admin, code='KARIBU15').data


def test_customers_cannot_open_the_admin_page(login):
    jane = login('jane', 'janepass')
    assert jane.get('/admin/promo-codes').status_code == 302
    assert jane.post('/admin/promo-codes', data={'code': 'HACK', 'kind': 'percent', 'value': '90'}).status_code == 302
