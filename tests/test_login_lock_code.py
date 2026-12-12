"""S6: a stranger can't lock a customer out, and a locked customer can get in with an emailed code."""
import re
from shop.extensions import mail


def _client(app, ip):
    c = app.test_client()
    c.environ_base['REMOTE_ADDR'] = ip
    return c


def _fail(client, who, times):
    for _ in range(times):
        client.post('/login', data={'login_identifier': who, 'password': 'wrong'})


def _code_from(outbox):
    return re.search(r'\b(\d{6})\b', outbox[-1].body).group(1)


def test_wrong_passwords_from_another_network_do_not_lock_the_customer(app):
    _fail(_client(app, '10.0.0.9'), 'jane', 5)
    assert b'Too many failed' in _client(app, '10.0.0.9').post('/login', data={'login_identifier': 'jane', 'password': 'janepass'}).data
    assert _client(app, '10.0.0.1').post('/login', data={'login_identifier': 'jane', 'password': 'janepass'}).status_code == 302


def test_guessing_from_many_networks_still_locks_the_account(app):
    for n in range(10):
        _fail(_client(app, f'10.1.0.{n}'), 'jane', 5)
    r = _client(app, '10.2.0.1').post('/login', data={'login_identifier': 'jane', 'password': 'janepass'})
    assert b'Too many failed' in r.data and b'Email me a sign-in code' in r.data


def test_locked_customer_logs_in_with_emailed_code(app):
    home = _client(app, '10.0.0.5')
    _fail(home, 'jane', 5)
    with mail.record_messages() as outbox:
        r = home.post('/login/email', data={'login_identifier': 'jane'})
    assert r.status_code == 302 and len(outbox) == 1 and [a.lower() for a in outbox[0].recipients] == ['jane@example.com']
    code = _code_from(outbox)
    assert code not in str(home.get_cookie(app.config['SESSION_COOKIE_NAME']).value)      # only a keyed hash is in the cookie
    r = home.post('/login/email/code', data={'code': code})
    assert r.status_code == 302
    assert home.get('/wishlist').status_code == 200                # logged in
    # and the lock from this network is lifted
    home.post('/logout')
    assert home.post('/login', data={'login_identifier': 'jane', 'password': 'janepass'}).status_code == 302


def test_code_works_once_and_wrong_codes_are_limited(app):
    c = _client(app, '10.0.0.6')
    with mail.record_messages() as outbox:
        c.post('/login/email', data={'login_identifier': 'jane@example.com'})
    code = _code_from(outbox)
    saved = c.get_cookie(app.config['SESSION_COOKIE_NAME']).value
    assert c.post('/login/email/code', data={'code': code}).status_code == 302
    c.post('/logout')
    replay = _client(app, '10.0.0.6')
    replay.set_cookie(app.config['SESSION_COOKIE_NAME'], saved)
    replay.post('/login/email/code', data={'code': code})
    assert replay.get('/wishlist').status_code == 302               # used code: not logged in

    other = _client(app, '10.0.0.7')
    with mail.record_messages():
        other.post('/login/email', data={'login_identifier': 'jane'})
    for _ in range(4):        # the replayed code above already counted as one wrong try
        r = other.post('/login/email/code', data={'code': '000000'})
    assert b'not right' in r.data
    r = other.post('/login/email/code', data={'code': '000000'}, follow_redirects=True)
    assert b'Too many wrong codes' in r.data


def test_unknown_account_gets_the_same_answer_and_no_email(app):
    c = _client(app, '10.0.0.8')
    with mail.record_messages() as outbox:
        r = c.post('/login/email', data={'login_identifier': 'nobody'}, follow_redirects=True)
    assert len(outbox) == 0 and b'If that account exists' in r.data
    assert c.post('/login/email/code', data={'code': '123456'}).status_code == 200


def test_emailed_code_still_needs_the_authenticator(app, db):
    c = db(); c.execute("UPDATE users SET totp_enabled=1, totp_secret='JBSWY3DPEHPK3PXP', recovery_codes='[]' WHERE username='jane'"); c.commit()
    cl = _client(app, '10.0.0.10')
    with mail.record_messages() as outbox:
        cl.post('/login/email', data={'login_identifier': 'jane'})
    r = cl.post('/login/email/code', data={'code': _code_from(outbox)})
    assert r.status_code == 302 and '/login/code' in r.headers['Location']
    assert cl.get('/wishlist').status_code == 302
