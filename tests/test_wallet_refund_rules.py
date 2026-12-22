"""Every shilling adds up: no code counted twice, no money moved twice, and the customer is told."""
from shop.extensions import mail
from tests import test_deal_and_return_money as T

private_folder = T.private_folder


def top_up(admin, amount='1000', ref='SLK0000001', action='topup', **more):
    return admin.post('/admin/wallets/2', data={'action': action, 'amount': amount, 'reference': ref, **more},
                      follow_redirects=True).get_data(as_text=True)


def in_wallet(db):
    return db().execute('SELECT COALESCE(SUM(amount), 0) FROM wallet_entries').fetchone()[0]


def test_a_code_that_paid_for_an_order_cannot_top_up_a_wallet(login, db):
    c = db()
    c.execute("INSERT INTO orders (id, user_id, total_amount, status) VALUES (40, 2, 1000, 'Paid')")
    c.execute("INSERT INTO payments (order_id, status, mpesa_receipt, amount_paid) VALUES (40, 'paid', 'SLK0000001', 1000)")
    c.commit()
    assert 'SLK0000001 already paid for order #40' in top_up(login('admin', 'adminpass')).replace('&#39;', "'") and in_wallet(db) == 0


def test_amounts_that_are_not_numbers_are_refused(login, db):
    admin = login('admin', 'adminpass')
    for bad in ('nan', 'inf', '-inf', '', 'abc', '1e999'):
        for action in ('topup', 'payback', 'fix'):
            assert 'Enter a' in top_up(admin, bad, action=action, note='test').replace('Enter the amount', 'Enter a')
    assert db().execute('SELECT COUNT(*) FROM wallet_entries').fetchone()[0] == 0


def test_pressing_twice_moves_the_money_once(login, db):
    admin = login('admin', 'adminpass')
    top_up(admin)
    assert 'already recorded' in top_up(admin, '200', 'SLK0000002', 'payback') + top_up(admin, '200', 'SLK0000002', 'payback')
    assert in_wallet(db) == 800
    for _ in range(2):
        page = top_up(admin, '50', action='fix', note='Counted wrong', seen_balance='800.0')
    assert 'This wallet changed since you opened the page' in page and in_wallet(db) == 850


def test_customer_is_told_and_sees_the_balance_after_each_move(login, db):
    admin = login('admin', 'adminpass')
    with mail.record_messages() as sent:
        top_up(admin, '1000')
        top_up(admin, '250.50', 'SLK0000002', 'payback')
        top_up(admin, '-49.50', action='fix', note='Typed too much')
    assert [m.recipients for m in sent] == [['Jane@Example.com']] * 3
    assert 'We added KSh 1,000 to your wallet (SLK0000001). It now has KSh 1,000.' in sent[0].body
    assert 'It now has KSh 749.50.' in sent[1].body and 'took KSh 49.50 from your wallet: Typed too much.' in sent[2].body
    page = ' '.join(login('jane', 'janepass').get('/account/wallet').get_data(as_text=True).split())
    assert [page.count(f'left: KSh {x}') for x in ('700', '749.50', '1,000')] == [1, 1, 1]


def cancelled_paid(db, user_id, due=1000.5):
    c = db()
    c.execute('''INSERT INTO orders (id, user_id, total_amount, status, payment_status, amount_paid, refund_due)
                 VALUES (50, ?, ?, 'Cancelled', 'refund_due', ?, ?)''', (user_id, due, due, due))
    c.commit()


def refund(admin, **data):
    return admin.post('/admin/orders/50/refund', data=data, follow_redirects=True).get_data(as_text=True)


def test_order_refund_is_recorded_once_and_to_the_last_cent(login, db):
    admin = login('admin', 'adminpass')
    cancelled_paid(db, 2)
    assert 'value="1000.50"' in admin.get('/admin/orders/50').get_data(as_text=True)
    assert 'Enter the amount' in refund(admin, amount='nan', method='wallet')
    for _ in range(2):
        page = refund(admin, amount='400', method='wallet', seen_due='1000.5')
    assert 'A refund was just recorded' in page and in_wallet(db) == 400
    refund(admin, amount='100', method='mpesa', reference='SLK0000009')
    assert 'already recorded as a refund' in refund(admin, amount='100', method='mpesa', reference='slk 0000009')
    refund(admin, amount='500.50', method='cash', reference='CASH-0001')
    assert db().execute('SELECT refund_due, refunded_amount, payment_status FROM orders WHERE id = 50').fetchone() == (0, 1000.5, 'refunded')


def test_guest_money_never_goes_into_a_wallet_they_cannot_open(login, db):
    c = db()
    c.execute("INSERT INTO users (username, email, password_hash, is_guest) VALUES ('guest-1', 'g@example.com', 'x', 1)")
    guest = c.execute('SELECT MAX(id) FROM users').fetchone()[0]
    c.commit()
    cancelled_paid(db, guest)
    admin = login('admin', 'adminpass')
    assert '<option value="wallet">' not in admin.get('/admin/orders/50').get_data(as_text=True)
    assert 'they have no wallet' in refund(admin, amount='100', method='wallet') and in_wallet(db) == 0


def test_a_return_refund_needs_a_code_and_a_real_amount(login, db, checkout_details):
    jane, admin, oid = T.delivered(login, db, checkout_details)
    rid = T.return_items(jane, db, oid, {3: 1})
    T.move(admin, rid, 'approved'); T.move(admin, rid, 'received')
    assert b'Enter the M-Pesa code' in T.move(admin, rid, 'refunded', refund_amount='100').data
    assert b'Enter the amount refunded' in T.move(admin, rid, 'refunded', refund_amount='nan', refund_ref='SLK0000001').data
    c = db(); c.execute('UPDATE users SET is_guest = 1 WHERE id = (SELECT user_id FROM return_requests)'); c.commit()
    assert b'they have no wallet' in T.move(admin, rid, 'refunded', refund_amount='100', refund_to='wallet').data
    assert db().execute('SELECT status FROM return_requests').fetchone()[0] == 'received' and in_wallet(db) == 0
