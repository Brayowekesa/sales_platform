"""Returns requests: who can ask and when, what's required, private photos, the staff steps,
stock, the customer's updates, and the staff alert."""
import io
from datetime import datetime, timedelta, timezone

import pytest

from conftest import fake_png
from shop.extensions import mail


@pytest.fixture(autouse=True)
def private_folder(app, tmp_path):
    folder = tmp_path / 'proofs'
    folder.mkdir()
    app.config['PROOF_FOLDER'] = str(folder)


def delivered_order(login, db, checkout_details, product=1, qty=2):
    jane = login('jane', 'janepass')
    jane.post(f'/cart/add/{product}', data={'quantity': qty})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    oid = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped'})
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Delivered', 'override_reason': 'test'})
    return login('jane', 'janepass'), oid


def item_id(db, oid):
    return db().execute('SELECT id FROM order_items WHERE order_id = ?', (oid,)).fetchone()[0]


def ask(client, db, oid, qty=1, reason='faulty', wants='refund', details='Left side has no sound', photos=1):
    data = {f'qty_{item_id(db, oid)}': str(qty), 'reason': reason, 'wants': wants, 'details': details,
            'photos': [(fake_png(), f'p{i}.png') for i in range(photos)]}
    return client.post(f'/orders/{oid}/return', data=data, content_type='multipart/form-data', follow_redirects=True)


def stock(db, product=1):
    return db().execute('SELECT stock FROM products WHERE id = ?', (product,)).fetchone()[0]


def test_return_only_after_delivery_and_within_the_window(app, login, db, checkout_details):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/1', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    oid = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    assert 'Return an item' not in jane.get(f'/orders/{oid}').data.decode()
    assert b'once your order has been delivered' in jane.get(f'/orders/{oid}/return', follow_redirects=True).data

    jane, oid = delivered_order(login, db, checkout_details)
    page = jane.get(f'/orders/{oid}').data.decode()
    assert 'Return an item' in page and 'You can ask to return items until' in page
    old = (datetime.now(timezone.utc) - timedelta(days=8)).strftime('%Y-%m-%d %H:%M:%S')
    c = db(); c.execute("UPDATE order_status_history SET created_at = ? WHERE order_id = ? AND status = 'Delivered'", (old, oid)); c.commit()
    assert 'The 7-day return window for this order has ended' in jane.get(f'/orders/{oid}').data.decode()
    assert login('admin', 'adminpass').post('/admin/settings', data={'returns_days': '14'}).status_code == 302
    assert 'Return an item' in login('jane', 'janepass').get(f'/orders/{oid}').data.decode()


def test_someone_elses_order_is_not_found(app, login, db, checkout_details):
    _, oid = delivered_order(login, db, checkout_details)
    c = db()
    c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES('bob','bob@example.com','x',1)"); c.commit()
    from werkzeug.security import generate_password_hash
    c.execute('UPDATE users SET password_hash = ? WHERE username = ?', (generate_password_hash('bobpass'), 'bob')); c.commit()
    assert login('bob', 'bobpass').get(f'/orders/{oid}/return').status_code == 404


def test_what_a_request_needs(app, login, db, checkout_details):
    jane, oid = delivered_order(login, db, checkout_details)
    r = ask(jane, db, oid, qty=0).data.decode()
    assert 'Choose at least one item to return.' in r
    r = ask(jane, db, oid, photos=0).data.decode()
    assert 'Add at least one photo' in r
    r = jane.post(f'/orders/{oid}/return', data={f'qty_{item_id(db, oid)}': '1', 'reason': 'damaged', 'wants': 'refund',
                                                 'photos': [(io.BytesIO(b'not a picture'), 'x.png')]},
                  content_type='multipart/form-data', follow_redirects=True).data.decode()
    assert 'photos we can open: x.png' in r
    assert db().execute('SELECT COUNT(*) FROM return_requests').fetchone()[0] == 0
    r = ask(jane, db, oid, reason='changed_mind', details='', photos=0).data.decode()     # no photo needed
    assert 'got your return request' in r


def test_full_return_refund_with_stock_photos_and_messages(app, login, db, checkout_details, monkeypatch):
    texts = []
    monkeypatch.setenv('AT_USERNAME', 'sandbox'); monkeypatch.setenv('AT_API_KEY', 'x')
    monkeypatch.setattr('shop.notifications.send_sms', lambda phone, text: texts.append((phone, text)) or True)
    c = db(); c.execute("INSERT INTO settings (key, value) VALUES ('alert_phones', '0711000001')"); c.commit()
    jane, oid = delivered_order(login, db, checkout_details, qty=2)
    before = stock(db)
    with mail.record_messages() as outbox:
        r = ask(jane, db, oid, qty=1, photos=2)
    assert b'got your return request' in r.data
    rid, status, reason = db().execute('SELECT id, status, reason FROM return_requests').fetchone()
    assert status == 'requested' and reason == 'faulty'
    assert any('Return for order' in m.subject and 'waiting for us' in m.subject for m in outbox)
    staff = [t for p, t in texts if p == '+254711000001' and 'Return requested' in t]
    assert f'Return requested for order #{oid}' in staff[0] and "Reason: It's faulty" in staff[0] and f'/admin/returns/{rid}' in staff[0]

    # second request while one is open: not allowed
    assert b'already have a return in progress' in jane.get(f'/orders/{oid}/return', follow_redirects=True).data

    # photos are private
    pid = db().execute('SELECT id FROM return_photos WHERE return_id = ?', (rid,)).fetchone()[0]
    assert jane.get(f'/returns/{rid}/photo/{pid}').status_code == 200
    assert app.test_client().get(f'/returns/{rid}/photo/{pid}').status_code == 302

    admin = login('admin', 'adminpass')
    page = admin.get(f'/admin/returns/{rid}').data.decode()
    assert 'Left side has no sound' in page and 'Wireless Headphones' in page and f'/returns/{rid}/photo/{pid}' in page
    assert f'#{rid}' in admin.get('/admin/returns').data.decode()
    assert admin.get('/admin/alerts/summary').get_json()['returns'] == 1

    # can't refund an item still with the customer before approving? (allowed after approval) - wrong order first:
    r = admin.post(f'/admin/returns/{rid}', data={'status': 'received'}, follow_redirects=True)
    assert b"can&#39;t be marked" in r.data
    with mail.record_messages() as outbox:
        admin.post(f'/admin/returns/{rid}', data={'status': 'approved', 'note': 'Rider picks it up Friday.'})
    assert 'Rider picks it up Friday.' in outbox[0].body
    assert 'Rider picks it up Friday.' in jane.get(f'/orders/{oid}').data.decode()
    admin.post(f'/admin/returns/{rid}', data={'status': 'received', 'restock': '1'})
    assert stock(db) == before + 1
    r = admin.post(f'/admin/returns/{rid}', data={'status': 'refunded', 'refund_amount': '999999'}, follow_redirects=True)
    assert b"can refund at most KSh" in r.data
    admin.post(f'/admin/returns/{rid}', data={'status': 'refunded', 'refund_amount': '4999', 'refund_ref': 'slk4h7x2pq'})
    row = db().execute('SELECT status, refund_amount, refund_ref, restocked FROM return_requests').fetchone()
    assert row == ('refunded', 4999, 'SLK4H7X2PQ', 1)
    page = jane.get(f'/orders/{oid}').data.decode()
    assert 'Your refund has been sent.' in page and 'SLK4H7X2PQ' in page
    # the customer's text names the order as they know it, and says how much came back and how
    ref = db().execute('SELECT ref FROM orders WHERE id = ?', (oid,)).fetchone()[0]
    refunded = [t for p, t in texts if p != '+254711000001' and 'refunded' in t][-1]
    assert f'Return for order {ref}: refunded' in refunded and 'KSh 4,999 (M-Pesa SLK4H7X2PQ)' in refunded
    # the second headphone can still be returned
    assert 'Return an item' in page
    events = [e[0] for e in db().execute('SELECT status FROM return_events WHERE return_id = ? ORDER BY id', (rid,)).fetchall()]
    assert events == ['requested', 'approved', 'received', 'refunded']


def test_reject_needs_a_reason_and_frees_the_items(app, login, db, checkout_details):
    jane, oid = delivered_order(login, db, checkout_details, qty=1)
    ask(jane, db, oid)
    rid = db().execute('SELECT id FROM return_requests').fetchone()[0]
    admin = login('admin', 'adminpass')
    assert b'Write the reason' in admin.post(f'/admin/returns/{rid}', data={'status': 'rejected'}, follow_redirects=True).data
    admin.post(f'/admin/returns/{rid}', data={'status': 'rejected', 'note': 'The photos show it was dropped in water.'})
    page = login('jane', 'janepass').get(f'/orders/{oid}').data.decode()
    assert 'Not accepted' in page and 'dropped in water' in page and 'Return an item' in page
    assert login('jane', 'janepass').get('/admin/returns').status_code == 302          # customers can't see the admin list


def test_replacement_without_restock(app, login, db, checkout_details):
    jane, oid = delivered_order(login, db, checkout_details, qty=1)
    ask(jane, db, oid, reason='wrong_size', wants='replace', photos=0, details='')
    rid = db().execute('SELECT id FROM return_requests').fetchone()[0]
    before = stock(db)
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/returns/{rid}', data={'status': 'approved', 'note': 'Bring it to the shop.'})
    admin.post(f'/admin/returns/{rid}', data={'status': 'received'})               # restock box left unticked
    admin.post(f'/admin/returns/{rid}', data={'status': 'replaced', 'note': 'Size M delivered tomorrow.'})
    assert stock(db) == before
    assert db().execute('SELECT status FROM return_requests').fetchone()[0] == 'replaced'
    assert 'Your replacement is on its way.' in login('jane', 'janepass').get(f'/orders/{oid}').data.decode()


def test_form_says_when_words_are_needed(login, db, checkout_details):
    """The form asked for "optional" details and then refused the request without them."""
    from shop import returns
    jane, oid = delivered_order(login, db, checkout_details)
    page = jane.get(f'/orders/{oid}/return').data.decode()
    for code, _, _ in returns.REASONS:
        tag = page[page.index(f'id="reason-{code}"'):].split('>')[0]
        assert ('data-details="1"' in tag) == (code in returns.DETAILS_NEEDED)
