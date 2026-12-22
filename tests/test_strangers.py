"""Every address in the shop, tried by a stranger with someone else's order, booking, return, photo and address numbers.

The list comes from the app itself, so a page added later is tried too. A stranger must never see Jane's details or
change anything of hers; staff who aren't the owner must not open a page their role doesn't have."""
import re

import pytest
from werkzeug.security import generate_password_hash

from shop import roles

SECRETS = ('Jane Secret', '0799111222', 'Hidden Estate', '7391', 'SLKSECRET1', 'secret-note')
# Tables a stranger's own visit may write to (logs, limits, their own cart and account); all others must stay the same
OWN = {'activity_logs', 'rate_limit_events', 'outbox', 'carts', 'wishlists', 'page_views', 'visitor_days', 'recently_viewed', 'sessions'}


@pytest.fixture
def jane_things(app, db, tmp_path):
    """One of everything that belongs to Jane; returns the number to try for each kind of address part."""
    folder = tmp_path / 'proofs'
    folder.mkdir()
    app.config['PROOF_FOLDER'] = str(folder)
    for name in ('proof.jpg', 'return.jpg', 'booking.jpg'):
        (folder / name).write_bytes(b'secret-note photo')
    c = db()
    c.execute("INSERT INTO users (username, email, password_hash, confirmed) VALUES ('mallory', 'mallory@example.com', ?, 1)",
              (generate_password_hash('pass1234'),))
    c.execute('''INSERT INTO orders (id, user_id, total_amount, status, payment_method, contact_name, contact_phone, shipping_address,
                                     delivery_pin, delivery_method, delivery_landmark, is_gift, sender_name, sender_phone, ref)
                 VALUES (70, 2, 899, 'Delivered', 'Cash on Delivery', 'Jane Secret', '0799111222', 'Hidden Estate', '7391', 'delivery',
                         'secret-note', 1, 'Jane Secret', '0799111222', 'ESA-SECRET')''')
    c.execute("INSERT INTO order_items (id, order_id, product_id, quantity, price) VALUES (71, 70, 3, 1, 899)")
    c.execute("INSERT INTO order_status_history (order_id, status, note) VALUES (70, 'Delivered', 'secret-note')")
    c.execute("INSERT INTO order_proofs (id, order_id, kind, path) VALUES (72, 70, 'photo', 'proof.jpg')")
    c.execute("INSERT INTO payments (order_id, status, mpesa_receipt, amount_paid) VALUES (70, 'paid', 'SLKSECRET1', 899)")
    c.execute("INSERT INTO return_requests (id, order_id, user_id, reason, details) VALUES (73, 70, 2, 'faulty', 'secret-note')")
    c.execute("INSERT INTO return_photos (id, return_id, path) VALUES (74, 73, 'return.jpg')")
    c.execute('''INSERT INTO saved_addresses (id, user_id, label, contact_name, contact_phone, address, landmark)
                 VALUES (75, 2, 'Home', 'Jane Secret', '0799111222', 'Hidden Estate', 'secret-note')''')
    sid = c.execute('SELECT MIN(id) FROM services').fetchone()[0]
    c.execute('''INSERT INTO service_bookings (id, user_id, service_id, contact_name, contact_phone, address, problem, day, slot, status, job_pin,
                                               quote_status, quote_total, quote_found)
                 VALUES (76, 2, ?, 'Jane Secret', '0799111222', 'Hidden Estate', 'secret-note', '2099-01-05', '12-16', 'confirmed', '7391',
                         'sent', 3000, 'secret-note')''', (sid,))
    c.execute("INSERT INTO booking_photos (id, booking_id, who, path) VALUES (77, 76, 'customer', 'booking.jpg')")
    c.execute("INSERT INTO carts (id, user_id, product_id, quantity) VALUES (78, 2, 3, 2)")
    c.execute("INSERT INTO wallet_entries (user_id, amount, kind, reference, note) VALUES (2, 500, 'topup', 'SLKSECRET1', 'secret-note')")
    c.commit()
    return {'order_id': 70, 'proof_id': 72, 'return_id': 73, 'photo_id': None, 'address_id': 75, 'booking_id': 76, 'line_id': 78,
            'product_id': 3, 'user_id': 2}


def addresses(app, numbers, admin):
    """(endpoint, method, address) for every page that takes a number, and every admin page."""
    for rule in app.url_map.iter_rules():
        if rule.endpoint == 'static' or (rule.endpoint.startswith('admin.') != admin):
            continue
        if not admin and not rule.arguments & set(numbers):
            continue
        photo = {'services.booking_photo': 77, 'store.return_photo': 74, 'returns.return_photo': 74}.get(rule.endpoint, 74)
        path = re.sub(r'<(?:\w+:)?(\w+)>', lambda m: str(photo if m[1] == 'photo_id' else numbers.get(m[1]) or 1), rule.rule)
        for method in sorted(rule.methods - {'HEAD', 'OPTIONS'}):
            yield rule.endpoint, method, path


def everything(db, skip=()):
    """All rows of all tables that hold Jane's (or the shop's) data."""
    c = db()
    if c.dialect == 'sqlite':
        names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
    else:
        names = [r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()]
    rows = {n: sorted(map(repr, c.execute(f'SELECT * FROM {n}').fetchall())) for n in names if n not in OWN and not n.startswith('sqlite')}
    rows['jane_cart'] = c.execute('SELECT * FROM carts WHERE user_id = 2').fetchall()
    c.close()
    return rows


FORM = {'action': 'cancel', 'answer': 'accept', 'status': 'Cancelled', 'reason': 'changed_mind', 'rating': '5', 'quantity': '1', 'name': 'x',
        'comment': 'x', 'response': 'problem', 'note': 'x', 'phone': '0712345678', 'how': 'wallet', 'wants': 'refund', 'qty_71': '1',
        'label': 'Home', 'contact_name': 'M', 'contact_phone': '0712345678', 'address': 'Mine', 'delivery_zone': '1', 'day': '2099-01-06',
        'slot': '12-16', 'role': 'owner', 'password': 'pass12345', 'amount': '1', 'reference': 'SLK0000001', 'method': 'cash'}


@pytest.mark.parametrize('who', ['nobody', 'mallory'])
def test_a_stranger_sees_and_changes_nothing_of_someone_else(app, db, login, jane_things, who):
    client = login('mallory', 'pass1234') if who == 'mallory' else app.test_client()
    before, tried = everything(db), 0
    for admin in (False, True):
        for endpoint, method, path in addresses(app, jane_things, admin):
            if endpoint in ('store.product_details',):
                continue
            r = client.open(path, method=method, data=FORM if method == 'POST' else None, follow_redirects=False)
            body = r.get_data(as_text=True)
            assert not [s for s in SECRETS if s in body], f'{who} {method} {path} shows Jane\'s details'
            assert r.status_code < 500, f'{who} {method} {path} crashed'
            if admin:
                assert r.status_code in (302, 401, 403, 404), f'{who} opened {method} {path}'
            tried += 1
    assert tried > 120
    after = everything(db)
    assert {t for t in before if before[t] != after[t]} == set()


@pytest.mark.parametrize('role', ['manager', 'packer'])
def test_staff_only_open_the_pages_of_their_role(app, db, login, jane_things, role):
    c = db()
    c.execute("INSERT INTO users (username, email, password_hash, confirmed, is_admin, role) VALUES ('worker', 'w@example.com', ?, 1, 1, ?)",
              (generate_password_hash('pass1234'), role))
    c.commit()
    allowed = roles.MANAGER_PAGES if role == 'manager' else roles.PACKER_PAGES
    client, before = login('worker', 'pass1234'), everything(db)
    for endpoint, method, path in addresses(app, jane_things, True):
        if endpoint in allowed:
            continue
        r = client.open(path, method=method, data=FORM if method == 'POST' else None)
        assert r.status_code in (302, 403), f'{role} opened {method} {path}'
        assert not [s for s in SECRETS if s in r.get_data(as_text=True)], f'{role} sees details on {method} {path}'
    after = everything(db)
    assert {t for t in before if before[t] != after[t]} == set()


def test_jane_herself_sees_her_things(app, db, login, jane_things):
    """The check above really looks at the right pages: the owner of the details does see them."""
    jane = login('jane', 'janepass')
    for path in ('/orders/70', '/orders/70/receipt', '/bookings/76', '/account/addresses/75/edit', '/account/wallet',
                 '/orders/70/proof/72', '/returns/73/photo/74', '/bookings/76/photo/77'):
        page = jane.get(path)
        assert page.status_code == 200 and [s for s in SECRETS if s in page.get_data(as_text=True)], path


def test_every_form_needs_its_token(app, db, login, jane_things):
    """Another website can't make Jane's browser press our buttons: every POST without the form's token is refused."""
    jane, admin = login('jane', 'janepass'), login('admin', 'adminpass')
    app.config['WTF_CSRF_ENABLED'] = True
    before = everything(db)
    for client, for_admin in ((jane, False), (admin, True)):
        for rule in app.url_map.iter_rules():
            if 'POST' not in rule.methods or rule.endpoint.startswith('admin.') != for_admin or rule.endpoint == 'orders.mpesa_callback':
                continue
            path = re.sub(r'<(?:\w+:)?(\w+)>', lambda m: str(jane_things.get(m[1]) or 1), rule.rule)
            r = client.post(path, data=FORM)
            assert r.status_code in (302, 400, 404), f'{path} answered {r.status_code} without a token'
    after = everything(db)
    assert {t for t in before if before[t] != after[t]} == set()


BAD = '<img src=x onerror=alert(1)>'


def test_typed_text_never_becomes_page_code(app, db, login, jane_things):
    """A name, address, note or review with HTML in it is shown as text on every page, to customers and to staff."""
    c = db()
    c.execute('''UPDATE orders SET contact_name = ?, shipping_address = ?, delivery_landmark = ?, sender_name = ?, gift_message = ?,
                                   delivery_zone = ?, refund_reference = ?''', (BAD,) * 7)
    c.execute('UPDATE order_status_history SET note = ?', (BAD,))
    c.execute('UPDATE return_requests SET details = ?, staff_note = ?', (BAD, BAD))
    c.execute('UPDATE saved_addresses SET contact_name = ?, address = ?, landmark = ?', (BAD,) * 3)
    c.execute('UPDATE service_bookings SET contact_name = ?, address = ?, problem = ?, landmark = ?, customer_note = ?, quote_found = ?', (BAD,) * 6)
    c.execute('UPDATE wallet_entries SET note = ?, reference = ?', (BAD, BAD))
    c.execute('UPDATE users SET username = ?, phone = ? WHERE id = 2', (BAD, BAD))
    c.execute('UPDATE products SET name = ?, description = ?, category = ?', (BAD,) * 3)
    c.execute('INSERT INTO reviews (product_id, user_id, rating, comment) VALUES (3, 2, 5, ?)', (BAD,))
    c.execute('INSERT INTO activity_logs (user_id, action, details) VALUES (2, ?, ?)', (BAD, BAD))
    c.commit()
    shown = 0
    for client, admin in ((login('admin', 'adminpass'), True), (login('Jane@Example.com', 'janepass'), False)):
        paths = {path for _, method, path in addresses(app, jane_things, admin) if method == 'GET'}
        paths |= set() if admin else {'/', '/cart', '/wishlist', '/orders', '/checkout', '/account/wallet', '/account/addresses', '/account/invite',
                                      '/bookings', '/search?q=' + BAD, '/track', '/login?next=' + BAD}
        for path in sorted(paths):
            r = client.get(path)
            if 'html' in r.content_type:
                page = r.get_data(as_text=True)
                assert '<img src=x' not in page, f'{path} runs what a customer typed'
                shown += '&lt;img src=x' in page
    assert shown > 25


def test_logging_out_on_a_shared_phone_leaves_nothing_behind(app, db, login, jane_things, checkout_details):
    c = db()
    c.execute("UPDATE service_bookings SET user_id = 1")                              # a booking opened by its link, not Jane's own
    c.commit()
    with app.app_context():
        from shop import services
        link = '/b/' + services.customer_token(76)
    phone = app.test_client()
    phone.post('/login', data={'login_identifier': 'jane', 'password': 'janepass', 'remember': 'y'})
    phone.get(link)
    assert phone.get('/bookings/76').status_code == 200
    phone.get('/product/5')
    assert b'You have been logged out' in phone.post('/logout', follow_redirects=True).data
    assert phone.get('/orders').status_code == 302                                    # the "remember me" cookie is gone too
    assert phone.get('/bookings/76').status_code in (302, 404)
    phone.post('/login', data={'login_identifier': 'mallory', 'password': 'pass1234'})
    assert phone.get('/bookings/76').status_code in (302, 403, 404)


def test_guest_pages_are_not_kept_by_the_browser(app, checkout_details):
    guest = app.test_client()
    guest.post('/cart/add/5', data={'quantity': 1})
    r = guest.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    assert guest.get(r.headers['Location']).headers['Cache-Control'] == 'no-store'
    assert 'no-store' in guest.get('/track').headers['Cache-Control']


def test_code_texts_to_one_number_are_limited(app, db, login):
    c = db()
    for n in range(3):
        c.execute('INSERT INTO users (username, email, password_hash, confirmed) VALUES (?, ?, ?, 1)',
                  (f'bot{n}', f'bot{n}@example.com', generate_password_hash('pass1234')))
    c.commit()
    for n in range(3):
        bot = login(f'bot{n}', 'pass1234')
        for _ in range(3):
            page = bot.post('/account/phone', data={'step': 'send', 'p-phone': '0799000111'}, follow_redirects=True).data
    assert b'several codes to that number' in page
    assert db().execute("SELECT COUNT(*) FROM rate_limit_events WHERE kind = 'phone_code_number'").fetchone()[0] == 6
