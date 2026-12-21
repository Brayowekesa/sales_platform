"""Admin > M-Pesa test: settings check, a KSh 1 test prompt with Safaricom's answers, and the test callback."""
import pytest

import shop.mpesa_test as mt


class Resp:
    def __init__(self, status, data):
        self.status_code, self._data = status, data
        self.text = str(data)

    def json(self):
        return self._data


@pytest.fixture
def owner(login):
    return login('admin', 'adminpass')


@pytest.fixture
def daraja(monkeypatch):
    """Fake Safaricom: set answers['token'] / answers['push'] to Resp objects; sent payloads go in answers['sent']."""
    answers = {'token': Resp(200, {'access_token': 'tok', 'expires_in': '3599'}),
               'push': Resp(200, {'ResponseCode': '0', 'CustomerMessage': 'Success. Request accepted for processing'}),
               'sent': []}
    monkeypatch.setattr(mt.requests, 'get', lambda *a, **k: answers['token'])

    def post(url, json=None, **k):
        answers['sent'].append(json)
        return answers['push']
    monkeypatch.setattr(mt.requests, 'post', post)
    return answers


def test_page_is_owner_only_and_lists_settings(owner, app, login, db):
    page = owner.get('/admin/mpesa-test').data.decode()
    assert 'Send KSh 1 test' in page and 'Mode: sandbox' in page and 'MPESA_CONSUMER_KEY is filled in' in page
    assert 'test-secret' not in page and 'test-passkey' not in page              # secrets never shown
    from werkzeug.security import generate_password_hash
    c = db()
    c.execute("INSERT INTO users (username, email, password_hash, is_admin, confirmed, role) VALUES ('mary', 'm@example.com', ?, 1, 1, 'manager')",
              (generate_password_hash('marypass'),))
    c.commit()
    assert login('mary', 'marypass').get('/admin/mpesa-test').status_code in (302, 403)


def test_till_number_in_sandbox_and_local_callback_are_flagged(owner, app):
    app.config.update(MPESA_TILL_NUMBER='123456', MPESA_CALLBACK_URL='http://192.168.0.5:5000/mpesa_callback')
    page = owner.get('/admin/mpesa-test').data.decode()
    assert 'MPESA_TILL_NUMBER is set (123456) in sandbox mode' in page
    assert 'not a public https:// link' in page


def test_successful_test_prompt(owner, daraja):
    page = owner.post('/admin/mpesa-test', data={'phone': '0712 345-678'}).data.decode()
    assert 'Safaricom accepted them' in page and 'Request accepted for processing' in page
    sent = daraja['sent'][0]
    assert sent['PhoneNumber'] == sent['PartyA'] == '254712345678' and sent['Amount'] == 1
    assert sent['TransactionType'] == 'CustomerPayBillOnline' and sent['PartyB'] == '174379'
    assert '?test=1&sig=' in sent['CallBackURL']


def test_safaricom_errors_come_with_a_fix(owner, daraja):
    daraja['push'] = Resp(400, {'errorCode': '400.002.02', 'errorMessage': 'Bad Request - Invalid CallBackURL'})
    page = owner.post('/admin/mpesa-test', data={'phone': '0712345678'}).data.decode()
    assert 'Invalid CallBackURL' in page and 'must be a public https://' in page
    daraja['token'] = Resp(400, {'errorCode': '400.008.01', 'errorMessage': 'Invalid Authentication passed'})
    page = owner.post('/admin/mpesa-test', data={'phone': '0712345678'}).data.decode()
    assert 'Safaricom refused the key/secret' in page
    page = owner.post('/admin/mpesa-test', data={'phone': '12345'}).data.decode()
    assert 'Use a Safaricom number' in page


def test_test_callback_is_recorded_and_needs_its_secret(app, owner, db):
    c = app.test_client()
    body = {'Body': {'stkCallback': {'ResultCode': 1032, 'ResultDesc': 'Request cancelled by user', 'CheckoutRequestID': 'x'}}}
    assert c.post('/mpesa_callback?test=1&sig=wrong', json=body).status_code == 403
    with app.test_request_context():
        sig = mt.callback_signature()
    assert c.post(f'/mpesa_callback?test=1&sig={sig}', json=body).status_code == 200
    assert 'ResultCode 1032: Request cancelled by user' in owner.get('/admin/mpesa-test').data.decode()
    assert db().execute("SELECT COUNT(*) FROM orders WHERE status = 'Paid'").fetchone()[0] == 0


def test_tests_are_rate_limited(owner, daraja):
    for _ in range(mt_limit()):
        owner.post('/admin/mpesa-test', data={'phone': '0712345678'})
    r = owner.post('/admin/mpesa-test', data={'phone': '0712345678'}, follow_redirects=True)
    assert 'Too many tests' in r.data.decode()
    assert len(daraja['sent']) == mt_limit()


def mt_limit():
    from shop.admin.mpesa import TESTS_PER_10_MIN
    return TESTS_PER_10_MIN
