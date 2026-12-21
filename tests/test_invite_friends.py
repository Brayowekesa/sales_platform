"""Invite a friend: invite link, welcome credit, inviter's reward on delivery, spending and refunds."""
from werkzeug.security import generate_password_hash


def jane_code(login, db):
    jane = login('jane', 'janepass')
    page = jane.get('/account/invite').data.decode()
    code = db().execute("SELECT ref_code FROM users WHERE username='jane'").fetchone()[0]
    assert code and len(code) == 6 and f'/r/{code}' in page and 'Give KSh 200, get KSh 200' in page
    return jane, code


def sign_up_with(app, db, code, name='amina', phone=None, confirm='0722000111'):
    guest = app.test_client()
    r = guest.get(f'/r/{code.lower()}', follow_redirects=True)
    assert b'Your friend invited you' in r.data
    guest.post('/register', data={'username': name, 'email': f'{name}@example.com', 'password': 'Secretpass1!',
                                  'confirm_password': 'Secretpass1!'})
    c = db()
    c.execute('UPDATE users SET confirmed = 1, phone = ? WHERE username = ?', (phone, name))
    c.commit()
    if confirm:
        confirm_phone(app, name, confirm)
    return c.execute('SELECT id, referred_by FROM users WHERE username = ?', (name,)).fetchone()


def confirm_phone(app, name, number, password='Secretpass1!'):
    """Log in and confirm a phone number with the SMS code (SMS is off in tests: the code is kept for us)."""
    client = app.test_client()
    client.post('/login', data={'login_identifier': name, 'password': password})
    client.post('/account/phone', data={'step': 'send', 'p-phone': number})
    r = client.post('/account/phone', data={'step': 'confirm', 'c-code': app.extensions['last_phone_code']},
                    follow_redirects=True)
    return r.data.decode()


def credit(db, user):
    return db().execute('SELECT COALESCE(SUM(c.amount),0) FROM credits c JOIN users u ON u.id=c.user_id WHERE u.username=?',
                        (user,)).fetchone()[0]


def checkout(client, db, product=1, qty=1, **extra):
    client.post(f'/cart/add/{product}', data={'quantity': qty})
    pickup = db().execute("SELECT id FROM delivery_zones WHERE kind='pickup'").fetchone()[0]
    data = {'contact_name': 'Amina', 'contact_phone': '0722000111', 'delivery_zone': str(pickup), 'payment_method': 'Cash on Delivery'}
    data.update(extra)
    return client.post('/checkout', data=data, follow_redirects=True)


def last_order(db):
    return db().execute('SELECT id, subtotal, total_amount, credit_used FROM orders ORDER BY id DESC').fetchone()


def deliver(login, oid):
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped'})
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Delivered', 'override_reason': 'test'})


def test_friend_gets_welcome_credit_and_spends_it(app, login, db):
    jane, code = jane_code(login, db)
    jane_id = db().execute("SELECT id FROM users WHERE username='jane'").fetchone()[0]
    amina_id, referred_by = sign_up_with(app, db, code)
    assert referred_by == jane_id and credit(db, 'amina') == 200
    amina = login('amina', 'Secretpass1!')
    page = checkout(amina, db, product=1, apply_promo='1').data.decode()        # recalculates only
    assert 'Use KSh 200 of my credit' in page
    checkout(amina, db, product=1, qty=0, use_credit='1')                         # place it (cart already has it)
    oid, subtotal, total, used = last_order(db)
    assert used == 200 and total == subtotal - 200 and credit(db, 'amina') == 0
    assert '- KSh 200' in amina.get(f'/orders/{oid}').data.decode()


def test_inviter_rewarded_only_when_the_first_order_is_delivered(app, login, db):
    _, code = jane_code(login, db)
    sign_up_with(app, db, code)
    amina = login('amina', 'Secretpass1!')
    checkout(amina, db, product=1, use_credit='1')
    oid = last_order(db)[0]
    assert credit(db, 'jane') == 0                    # ordered, but not delivered yet
    deliver(login, oid)
    assert credit(db, 'jane') == 200
    checkout(amina, db, product=5)
    deliver(login, last_order(db)[0])
    assert credit(db, 'jane') == 200                  # once per friend
    page = login('jane', 'janepass').get('/account/invite').data.decode()
    assert 'amina joined with your invite' in page and '+ KSh 200' in page


def test_no_reward_when_the_order_goes_to_the_inviters_own_phone(app, login, db):
    c = db(); c.execute("UPDATE users SET phone='0711222333' WHERE username='jane'"); c.commit()
    _, code = jane_code(login, db)
    sign_up_with(app, db, code)
    amina = login('amina', 'Secretpass1!')
    checkout(amina, db, product=1, contact_phone='+254711222333')
    deliver(login, last_order(db)[0])
    assert credit(db, 'jane') == 0


def test_credit_rules_minimum_half_cap_untick_and_refund_on_cancel(app, login, db):
    _, code = jane_code(login, db)
    sign_up_with(app, db, code)
    amina = login('amina', 'Secretpass1!')
    page = checkout(amina, db, product=7, apply_promo='1').data.decode()          # KSh 650: below the KSh 1,000 minimum
    assert 'Credit can be used on orders of KSh 1,000 or more' in page
    c = db(); c.execute('DELETE FROM carts'); c.execute("UPDATE products SET price = 300 WHERE id = 7"); c.commit()
    c.execute("UPDATE settings SET value='0' WHERE key='referral_min_order'"); c.commit()
    login('admin', 'adminpass').post('/admin/settings', data={'referral_reward': '200', 'referral_min_order': '0'})
    checkout(amina, db, product=7, use_credit='1')                                # KSh 300 of items: half = 150
    oid, _, _, used = last_order(db)
    assert used == 150 and credit(db, 'amina') == 50
    checkout(amina, db, product=7)                                                # ticked off: no credit used
    assert last_order(db)[3] == 0
    amina.post(f'/orders/{oid}/cancel', data={'reason': 'changed_mind'})
    assert credit(db, 'amina') == 200                                             # given back


def test_invites_switched_off_and_existing_customers(app, login, db):
    _, code = jane_code(login, db)
    login('admin', 'adminpass').post('/admin/settings', data={'referral_reward': '0'})
    r = app.test_client().get(f'/r/{code}', follow_redirects=True)
    assert b'Invites are paused right now' in r.data
    assert b'Invite links are for new customers' in login('jane', 'janepass').get(f'/r/{code}', follow_redirects=True).data
    assert b'not valid any more' in app.test_client().get('/r/NOSUCH', follow_redirects=True).data


def test_admin_sees_invite_stats(app, login, db):
    _, code = jane_code(login, db)
    sign_up_with(app, db, code)
    page = login('admin', 'adminpass').get('/admin/settings').data.decode()
    assert '1 joined' in page and 'KSh 200 given' in page


def test_signup_without_invite_gets_nothing(app, db):
    c = db()
    c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES('bob','bob@example.com',?,1)",
              (generate_password_hash('x'),)); c.commit()
    assert credit(db, 'bob') == 0


def test_welcome_credit_waits_for_a_confirmed_phone(app, login, db):
    _, code = jane_code(login, db)
    sign_up_with(app, db, code, confirm=None)
    assert credit(db, 'amina') == 0
    amina = login('amina', 'Secretpass1!')
    assert 'Confirm your phone number' in checkout(amina, db, product=1, apply_promo='1').data.decode()
    page = confirm_phone(app, 'amina', '0722 000 111')
    assert 'KSh 200 welcome credit is now in your account' in page and credit(db, 'amina') == 200
    assert db().execute("SELECT phone_verified FROM users WHERE username='amina'").fetchone()[0] == '+254722000111'
    confirm_phone(app, 'amina', '0722000111')                     # again: no second gift
    assert credit(db, 'amina') == 200


def test_one_account_per_phone_number(app, login, db):
    _, code = jane_code(login, db)
    sign_up_with(app, db, code, name='amina', confirm='0722000111')
    sign_up_with(app, db, code, name='amina2', confirm=None)
    client = app.test_client()
    client.post('/login', data={'login_identifier': 'amina2', 'password': 'Secretpass1!'})
    r = client.post('/account/phone', data={'step': 'send', 'p-phone': '+254722000111'}, follow_redirects=True)
    assert b'already confirmed on another account' in r.data and credit(db, 'amina2') == 0


def test_no_welcome_credit_on_the_inviters_own_number(app, login, db):
    _, code = jane_code(login, db)
    confirm_phone(app, 'jane', '0711222333', password='janepass')
    c = db(); c.execute("UPDATE users SET phone_verified = NULL WHERE username = 'jane'"); c.execute("UPDATE users SET phone = '0711222333' WHERE username = 'jane'"); c.commit()
    sign_up_with(app, db, code, confirm='0711222333')
    assert credit(db, 'amina') == 0


def test_no_inviter_reward_without_the_friends_confirmed_phone(app, login, db):
    _, code = jane_code(login, db)
    sign_up_with(app, db, code, confirm=None)
    amina = login('amina', 'Secretpass1!')
    checkout(amina, db, product=1)
    deliver(login, last_order(db)[0])
    assert credit(db, 'jane') == 0


def test_wrong_phone_codes_are_limited(app, login, db):
    client = login('jane', 'janepass')
    client.post('/account/phone', data={'step': 'send', 'p-phone': '0711000999'})
    for _ in range(5):
        r = client.post('/account/phone', data={'step': 'confirm', 'c-code': '000000'}, follow_redirects=True)
    assert b'not right' in r.data
    r = client.post('/account/phone', data={'step': 'confirm', 'c-code': app.extensions['last_phone_code']}, follow_redirects=True)
    assert b'Too many wrong codes' in r.data
    assert db().execute("SELECT phone_verified FROM users WHERE username='jane'").fetchone()[0] is None
