"""Customer accounts as people really use them: phone keyboards that add capitals and spaces, a mistyped
sign-up email, changing the password, and clear amounts on orders partly paid from the wallet."""
import pytest

from shop.extensions import mail

NEW = {'password': 'brandnew123', 'confirm_password': 'brandnew123'}


def sign_up(client, username='wanjiku', email='wanjiku@gmial.com', password='firstpass1'):
    return client.post('/register', data={'username': username, 'email': email, 'password': password,
                                          'confirm_password': password}, follow_redirects=True)


def user(db, username):
    return db().execute('SELECT id, email, confirmed, verification_code FROM users WHERE username = ?', (username,)).fetchone()


def is_logged_in(client):
    return client.get('/account/security').status_code == 200


@pytest.mark.parametrize('typed', ['jane', 'Jane', 'JANE ', ' jane@example.com ', 'Jane@Example.com'])
def test_login_ignores_capitals_and_stray_spaces(app, typed):
    client = app.test_client()
    client.post('/login', data={'login_identifier': typed, 'password': 'janepass'})
    assert is_logged_in(client)


def test_old_accounts_that_differ_only_in_capitals_need_the_exact_name(app, db):
    from werkzeug.security import generate_password_hash
    c = db()
    c.execute("INSERT INTO users (username, email, password_hash, confirmed) VALUES ('JANE', 'other@example.com', ?, 1)",
              (generate_password_hash('otherpass'),))
    c.commit()
    for typed, password, ok in (('jane', 'janepass', True), ('JANE', 'otherpass', True), ('Jane', 'janepass', False)):
        client = app.test_client()
        client.post('/login', data={'login_identifier': typed, 'password': password})
        assert is_logged_in(client) is ok


def test_reset_and_emailed_code_accept_the_same_typing(app):
    with mail.record_messages() as outbox:
        page = app.test_client().post('/reset_password', data={'email': 'jane@example.com '}, follow_redirects=True).data
        assert b'reset link has been sent' in page
        app.test_client().post('/login/email', data={'login_identifier': 'Jane '})
    assert [m.recipients for m in outbox] == [['Jane@Example.com']] * 2


def test_a_mistyped_sign_up_email_can_be_corrected(app, db):
    client = app.test_client()
    assert b'Typed the wrong email?' in sign_up(client).data
    first = user(db, 'wanjiku')
    form = client.get('/register?fix=1').data.decode()
    assert 'value="wanjiku"' in form and 'value="wanjiku@gmial.com"' in form
    with mail.record_messages() as outbox:
        sign_up(client, email='wanjiku@gmail.com', password='secondpass1')
    assert outbox[0].recipients == ['wanjiku@gmail.com']
    now = user(db, 'wanjiku')
    assert now[0] == first[0] and now[1] == 'wanjiku@gmail.com'           # the same account, not a second one
    client.post('/verify_email', data={'email': 'wanjiku@gmail.com', 'verification_code': f' {now[3][:3]} {now[3][3:]}'})
    assert is_logged_in(client)
    other = app.test_client()
    other.post('/login', data={'login_identifier': 'wanjiku', 'password': 'secondpass1'})
    assert is_logged_in(other)


def test_only_the_same_browser_can_correct_a_sign_up_and_only_before_verifying(app, db):
    client, stranger = app.test_client(), app.test_client()
    sign_up(client)
    assert b'already taken' in sign_up(stranger, email='thief@example.com').data
    assert 'value="wanjiku"' not in stranger.get('/register?fix=1').data.decode()
    assert user(db, 'wanjiku')[1] == 'wanjiku@gmial.com'
    # somebody else signing up on the same phone gets an account of their own
    sign_up(client, username='otieno', email='otieno@example.com')
    assert user(db, 'wanjiku')[1] == 'wanjiku@gmial.com' and user(db, 'otieno')
    # another customer's email is never taken over
    sign_up(client, username='otieno', email='jane@example.com')
    assert user(db, 'otieno')[1] == 'otieno@example.com' and user(db, 'jane')[1] == 'Jane@Example.com'
    c = db(); c.execute("UPDATE users SET confirmed = 1 WHERE username = 'otieno'"); c.commit()
    assert b'already taken' in sign_up(client, username='otieno', email='new@example.com').data
    assert user(db, 'otieno')[1] == 'otieno@example.com'


def test_change_password_while_logged_in(app, login):
    phone, laptop = login('jane', 'janepass'), login('jane', 'janepass')
    wrong = phone.post('/account/password', data={'current_password': 'nope', **NEW}).data
    assert b'not your current password' in wrong
    different = phone.post('/account/password', data={'current_password': 'janepass', 'password': 'brandnew123', 'confirm_password': 'other1234'}).data
    assert b'two passwords are different' in different
    assert b'Your password is changed' in phone.post('/account/password', data={'current_password': 'janepass', **NEW}, follow_redirects=True).data
    assert is_logged_in(phone) and not is_logged_in(laptop)
    for password, ok in (('janepass', False), ('brandnew123', True)):
        client = app.test_client()
        client.post('/login', data={'login_identifier': 'jane', 'password': password})
        assert is_logged_in(client) is ok


def test_change_password_needs_login_and_stops_guessing(app, login):
    assert '/login' in app.test_client().post('/account/password', data={'current_password': 'x', **NEW}).headers['Location']
    jane = login('jane', 'janepass')
    for _ in range(5):
        jane.post('/account/password', data={'current_password': 'guess', **NEW})
    blocked = jane.post('/account/password', data={'current_password': 'janepass', **NEW}, follow_redirects=True).data
    assert b'Too many wrong passwords' in blocked


def test_reset_link_works_while_logged_in(app, login, db):
    jane = login('jane', 'janepass')
    assert 'value="Jane@Example.com"' in jane.get('/reset_password').data.decode()
    with mail.record_messages() as outbox:
        jane.post('/reset_password', data={'email': 'jane@example.com'})
    path = '/reset_password/' + outbox[0].body.split('/reset_password/')[1].split()[0]
    assert b'Set a new password' in jane.get(path).data
    assert b'has been updated' in jane.post(path, data=NEW, follow_redirects=True).data
    assert not is_logged_in(jane)


def part_wallet_order(db, status, paid):
    c = db()
    uid = c.execute("SELECT id FROM users WHERE username = 'jane'").fetchone()[0]
    c.execute("""INSERT INTO orders (user_id, subtotal, delivery_fee, total_amount, wallet_used, status, payment_method, payment_status,
                 contact_name, contact_phone) VALUES (?, 4999, 0, 3999, 1000, ?, 'Cash on Delivery', ?, 'Jane', '0712345678')""", (uid, status, paid))
    c.commit()
    return c.execute('SELECT MAX(id) FROM orders').fetchone()[0]


def test_part_wallet_order_shows_the_full_value_and_what_is_left(app, login, db):
    jane = login('jane', 'janepass')
    oid = part_wallet_order(db, 'Processing', 'unpaid')
    page = jane.get(f'/orders/{oid}').data.decode()
    assert 'KSh 4,999' in page and 'Still to pay' in page and 'Not paid yet' in page
    listed = jane.get('/orders').data.decode()
    assert 'KSh 4,999' in listed and 'KSh 1,000 from wallet' in listed and 'KSh 3,999' not in listed


def test_delivered_and_paid_part_wallet_order_asks_for_nothing(app, login, db):
    jane = login('jane', 'janepass')
    oid = part_wallet_order(db, 'Delivered', 'paid')
    for url in (f'/orders/{oid}', f'/orders/{oid}/receipt'):
        page = jane.get(url).data.decode()
        assert 'Still to pay' not in page and 'Paid (Cash on Delivery)' in page and 'KSh 4,999' in page, url


def test_invites_are_paused_while_no_text_messages_can_be_sent(app, login, monkeypatch):
    jane = login('jane', 'janepass')
    link = '/r/' + jane.get('/account/invite').data.decode().split('/r/')[1].split('"')[0]
    assert 'Get credit' in jane.get('/').data.decode()
    from shop import phone_check
    monkeypatch.setattr(phone_check, 'available', lambda: False)
    page = jane.get('/account/invite').data.decode()
    assert 'Invites are paused' in page and '/r/' not in page and 'How it works' not in page
    assert 'Get credit' not in jane.get('/').data.decode()
    friend = app.test_client().get(link, follow_redirects=True).data.decode()
    assert 'Invites are paused right now' in friend and 'off your first order' not in friend


def test_wallet_page_never_says_send_money_without_a_number(app, login):
    jane = login('jane', 'janepass')
    app.config['MPESA_TILL_NUMBER'] = ''
    page = jane.get('/account/wallet').data.decode()
    assert 'Ask us which M-Pesa number' in page and 'Send the money to our M-Pesa' not in page
    app.config['MPESA_TILL_NUMBER'] = '555123'
    page = jane.get('/account/wallet').data.decode()
    assert '555123' in page and 'Ask us which' not in page


def test_two_step_setup_key_is_shown_in_even_groups(app, login):
    import re
    page = login('jane', 'janepass').get('/account/two-step/setup').data.decode()
    groups = re.findall(r'class="key-group">([^<]*)<', page)
    assert len(groups) == 8 and all(re.fullmatch('[A-Z2-7]{4}', g) for g in groups)
