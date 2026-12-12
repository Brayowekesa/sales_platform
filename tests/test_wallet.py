"""Wallet: customers keep money with the shop and spend it only when they choose to.

Covers staff top-ups (M-Pesa code once only, limit), paying from the wallet at checkout (in full or
in part), cancelling and reopening, pay-backs and corrections, returns and Pamoja deal savings into
the wallet, sales numbers, and that wallet history is kept."""
import json

import pytest
from werkzeug.security import generate_password_hash

from shop import wallet
from shop.db import direct_connection


@pytest.fixture(autouse=True)
def private_folder(app, tmp_path):
    folder = tmp_path / 'proofs'
    folder.mkdir()
    app.config['PROOF_FOLDER'] = str(folder)


def jane_id(db):
    return db().execute("SELECT id FROM users WHERE username='jane'").fetchone()[0]


def balance(db, user='jane'):
    return float(db().execute('SELECT COALESCE(SUM(w.amount), 0) FROM wallet_entries w JOIN users u ON u.id = w.user_id '
                              'WHERE u.username = ?', (user,)).fetchone()[0])


def top_up(admin, uid, amount, ref, follow=True):
    return admin.post(f'/admin/wallets/{uid}', data={'action': 'topup', 'amount': str(amount), 'reference': ref},
                      follow_redirects=follow)


def order(client, checkout_details, product=1, qty=1, use_wallet=True, payment='Cash on Delivery', **extra):
    client.post(f'/cart/add/{product}', data={'quantity': qty})
    data = {**checkout_details, **extra}
    if payment:
        data['payment_method'] = payment
    if use_wallet:
        data['use_wallet'] = '1'
    return client.post('/checkout', data=data, follow_redirects=True)


def last_order(db):
    return db().execute('SELECT id, total_amount, wallet_used, payment_method, status FROM orders ORDER BY id DESC').fetchone()


def test_staff_top_up_rules_and_customer_page(app, login, db):
    admin, uid = login('admin', 'adminpass'), jane_id(db)
    r = top_up(admin, uid, 3000, ' slk4h7x2pq ')
    assert b'wallet now has KSh 3,000.00' in r.data and balance(db) == 3000
    # the same M-Pesa payment can't be added twice (not even to someone else)
    r = top_up(admin, 1, 3000, 'SLK4H7X2PQ')
    assert b'already been added to a wallet' in r.data and balance(db, 'admin') == 0
    # a code is needed, and the amount must be positive
    assert b'Enter the M-Pesa code' in top_up(admin, uid, 100, '').data
    assert b'above 0' in top_up(admin, uid, -5, 'SLK4H7X2PR').data
    # the limit (Shop settings) holds
    c = db(); c.execute("INSERT INTO settings (key, value) VALUES ('wallet_max_balance', '5000')"); c.commit()
    assert b'over the limit of KSh 5,000' in top_up(admin, uid, 2500, 'SLK4H7X2PS').data
    assert balance(db) == 3000
    c.execute("UPDATE settings SET value = '0' WHERE key = 'wallet_max_balance'"); c.commit()
    assert b'switched off' in top_up(admin, uid, 10, 'SLK4H7X2PT').data
    # who recorded it is kept
    staff, kind, ref = db().execute('SELECT staff_id, kind, reference FROM wallet_entries').fetchone()
    assert (staff, kind, ref) == (1, 'topup', 'SLK4H7X2PQ')

    jane = login('jane', 'janepass')
    page = jane.get('/account/wallet').data.decode()
    assert 'KSh 3,000' in page and 'Top-up, M-Pesa SLK4H7X2PQ' in page and 'paused' in page
    assert 'My wallet' in jane.get('/').data.decode()
    # admin pages
    assert 'jane' in admin.get('/admin/wallets').data.decode()
    assert 'KSh 3,000' in admin.get(f'/admin/wallets/{uid}').data.decode()
    assert 'jane' in admin.get('/admin/wallets?q=JANE').data.decode()           # search finds any customer
    assert jane.get('/admin/wallets', follow_redirects=True).request.path != '/admin/wallets'


def test_money_stays_in_the_wallet_until_ticked(app, login, db, checkout_details):
    top_up(login('admin', 'adminpass'), jane_id(db), 2000, 'QWE123RTY0')
    jane = login('jane', 'janepass')
    jane.post('/cart/add/1', data={'quantity': 1})
    page = jane.get('/checkout').data.decode()
    assert 'Pay from my wallet' in page and 'KSh 2,000 in your wallet' in page
    assert 'checked' not in page.split('id="use_wallet"')[1].split('>')[0]          # not ticked unless they choose
    order(jane, checkout_details, qty=0, use_wallet=False)
    oid, total, used, method, status = last_order(db)
    assert used == 0 and total == 4999 and method == 'Cash on Delivery' and balance(db) == 2000


def test_wallet_pays_part_then_cash_for_the_rest(app, login, db, checkout_details):
    top_up(login('admin', 'adminpass'), jane_id(db), 2000, 'QWE123RTY1')
    jane = login('jane', 'janepass')
    order(jane, checkout_details)
    oid, total, used, method, status = last_order(db)
    assert (total, used, method, status) == (2999, 2000, 'Cash on Delivery', 'Processing')
    assert balance(db) == 0
    page = jane.get(f'/orders/{oid}').data.decode()
    assert 'Paid from wallet' in page and 'Still to pay' in page and 'KSh 2,999' in page
    hist = db().execute("SELECT amount, kind, order_id FROM wallet_entries WHERE kind = 'used'").fetchone()
    assert hist == (-2000, 'used', oid)


def test_wallet_pays_everything_and_cancel_gives_it_back(app, login, db, checkout_details):
    admin = login('admin', 'adminpass')
    top_up(admin, jane_id(db), 10000, 'QWE123RTY2')
    jane = login('jane', 'janepass')
    # no payment method needed when the wallet covers it all (delivery included)
    r = order(jane, checkout_details, payment=None)
    oid, total, used, method, status = last_order(db)
    assert (total, used, method, status) == (0, 4999, 'Wallet', 'Paid'), r.data.decode()[:500]
    assert balance(db) == 10000 - 4999
    assert 'Paid from your wallet' in jane.get(f'/orders/{oid}').data.decode()
    assert b'Receipt' in jane.get(f'/orders/{oid}/receipt').data

    # a wallet-paid order can still be cancelled by the customer: the money goes straight back
    r = jane.post(f'/orders/{oid}/cancel', data={'reason': 'changed_mind'}, follow_redirects=True)
    assert b'KSh 4,999 is back in your wallet' in r.data
    assert last_order(db)[4] == 'Cancelled' and balance(db) == 10000
    stock = db().execute('SELECT stock FROM products WHERE id = 1').fetchone()[0]
    assert stock == 12

    # staff reopen it: the wallet pays again
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Processing'})
    assert last_order(db)[4] == 'Processing' and balance(db) == 10000 - 4999
    # cancel again, spend the money elsewhere, then reopening is refused (the money is gone)
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Cancelled'})
    assert balance(db) == 10000
    admin.post(f'/admin/wallets/{jane_id(db)}', data={'action': 'payback', 'amount': '9000', 'reference': 'PAYBACK001'})
    r = admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Processing'}, follow_redirects=True)
    assert b"can&#39;t be reopened" in r.data
    assert last_order(db)[4] == 'Cancelled' and balance(db) == 1000


def test_failed_mpesa_payment_returns_wallet_part(app, login, db, checkout_details, monkeypatch):
    import shop.views.orders as orders_view
    monkeypatch.setattr(orders_view, 'lipa_na_mpesa_stk_push',
                        lambda amount, phone, oid: {'ResponseCode': '0', 'CheckoutRequestID': f'ws_{oid}', 'amount': amount})
    top_up(login('admin', 'adminpass'), jane_id(db), 1000, 'QWE123RTY3')
    jane = login('jane', 'janepass')
    order(jane, checkout_details, payment='Lipa na M-Pesa')
    oid, total, used, method, status = last_order(db)
    assert (total, used, status) == (3999, 1000, 'Pending Payment') and balance(db) == 0
    from shop.payments import mpesa_callback_signature
    with app.app_context():
        sig = mpesa_callback_signature(str(oid))
    body = {'Body': {'stkCallback': {'ResultCode': 1032, 'ResultDesc': 'Request cancelled by user', 'CheckoutRequestID': f'ws_{oid}'}}}
    app.test_client().post(f'/mpesa_callback?order_id={oid}&sig={sig}', json=body)
    assert last_order(db)[4] == 'Payment Failed' and balance(db) == 1000


def test_pay_back_and_corrections(app, login, db):
    admin, uid = login('admin', 'adminpass'), jane_id(db)
    top_up(admin, uid, 1500, 'QWE123RTY4')
    r = admin.post(f'/admin/wallets/{uid}', data={'action': 'payback', 'amount': '2000', 'reference': 'RET0000001'}, follow_redirects=True)
    assert b'only has KSh 1,500.00' in r.data and balance(db) == 1500
    admin.post(f'/admin/wallets/{uid}', data={'action': 'payback', 'amount': '500', 'reference': 'RET0000001'})
    assert balance(db) == 1000
    r = admin.post(f'/admin/wallets/{uid}', data={'action': 'fix', 'amount': '-50'}, follow_redirects=True)
    assert b'Write what the correction is for' in r.data
    r = admin.post(f'/admin/wallets/{uid}', data={'action': 'fix', 'amount': '-5000', 'note': 'x'}, follow_redirects=True)
    assert b'at most that can be taken off' in r.data
    admin.post(f'/admin/wallets/{uid}', data={'action': 'fix', 'amount': '-50', 'note': 'Top-up typed 50 too high'})
    assert balance(db) == 950
    page = login('jane', 'janepass').get('/account/wallet').data.decode()
    assert 'Top-up typed 50 too high' in page and 'Sent back to you, M-Pesa RET0000001' in page
    logged = db().execute("SELECT COUNT(*) FROM activity_logs WHERE action LIKE 'Admin wallet%'").fetchone()[0]
    assert logged == 3


def test_spending_more_than_the_balance_is_refused(app, db):
    with app.app_context():
        c = direct_connection(app.config['DATABASE_URL'], app.config['DATABASE_PATH'])
        uid = jane_id(db)
        wallet.top_up(c, uid, 300, 'QWE123RTY5', staff_id=1)
        with pytest.raises(wallet.WalletError):
            wallet.spend(c, uid, None, 301)
        wallet.spend(c, uid, None, 300)
        assert wallet.balance(c, uid) == 0
        c.rollback()
        c.close()


def test_return_refund_into_the_wallet(app, login, db, checkout_details):
    from conftest import fake_png
    admin = login('admin', 'adminpass')
    top_up(admin, jane_id(db), 10000, 'QWE123RTY6')
    jane = login('jane', 'janepass')
    order(jane, checkout_details, payment=None)            # paid fully from the wallet
    oid = last_order(db)[0]
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped'})
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Delivered', 'override_reason': 'test'})
    item = db().execute('SELECT id FROM order_items WHERE order_id = ?', (oid,)).fetchone()[0]
    jane.post(f'/orders/{oid}/return', data={f'qty_{item}': '1', 'reason': 'faulty', 'wants': 'refund', 'details': 'Broken',
                                            'photos': [(fake_png(), 'p.png')]}, content_type='multipart/form-data')
    rid = db().execute('SELECT id FROM return_requests').fetchone()[0]
    admin.post(f'/admin/returns/{rid}', data={'status': 'approved'})
    # the order total paid was all wallet money, so the refund limit counts it
    admin.post(f'/admin/returns/{rid}', data={'status': 'refunded', 'refund_amount': '4999', 'refund_to': 'wallet'})
    status, amount, ref = db().execute('SELECT status, refund_amount, refund_ref FROM return_requests').fetchone()
    assert (status, amount, ref) == ('refunded', 4999, 'WALLET')
    assert balance(db) == 10000
    assert 'into your wallet' in jane.get(f'/orders/{oid}').data.decode()


def test_deal_saving_on_a_wallet_paid_order_goes_back_to_the_wallet(app, login, db):
    c = db()
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (5, 'Kettle deal', ?, 2, '2099-01-01 00:00:00')",
              (json.dumps([[1, 2000], [2, 1800]]),))
    c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES('amos','amos@example.com',?,1)", (generate_password_hash('pass1234'),))
    c.commit()
    deal = c.execute('SELECT MAX(id) FROM group_deals').fetchone()[0]
    pickup = str(c.execute("SELECT id FROM delivery_zones WHERE kind='pickup'").fetchone()[0])
    admin = login('admin', 'adminpass')
    top_up(admin, jane_id(db), 5000, 'QWE123RTY7')
    jane = login('jane', 'janepass')
    jane.post(f'/deals/{deal}/join', data={'quantity': 1})
    jane.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': pickup, 'use_wallet': '1'})
    oid, total, used, method, status = last_order(db)
    assert (total, used, method) == (0, 2000, 'Wallet') and balance(db) == 3000
    top_up(admin, db().execute("SELECT id FROM users WHERE username='amos'").fetchone()[0], 5000, 'QWE123RTY8')
    amos = login('amos', 'pass1234')
    amos.post(f'/deals/{deal}/join', data={'quantity': 1})
    amos.post('/checkout', data={'contact_name': 'Amos', 'contact_phone': '0722345678', 'delivery_zone': pickup, 'use_wallet': '1'})
    admin.post(f'/admin/deals/{deal}/end')
    oid2, total, used, method, status = db().execute('SELECT id, total_amount, wallet_used, payment_method, status FROM orders WHERE id = ?',
                                                     (oid,)).fetchone()
    assert (total, used) == (0, 1800) and balance(db) == 3200
    assert 'KSh 200 is back in your wallet' in jane.get(f'/orders/{oid}').data.decode()


def test_wallet_sales_count_and_history_is_kept(app, login, db, checkout_details):
    admin = login('admin', 'adminpass')
    top_up(admin, jane_id(db), 10000, 'QWE123RTY8')
    order(login('jane', 'janepass'), checkout_details, payment=None)
    page = admin.get('/admin/dashboard').data.decode()
    assert 'KSh 4,999' in page                                   # today's sales include the wallet-paid order
    # a customer with wallet history (and no orders) can't be deleted
    c = db()
    c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES('kim','kim@example.com','x',1)"); c.commit()
    kim = c.execute("SELECT id FROM users WHERE username='kim'").fetchone()[0]
    top_up(admin, kim, 100, 'QWE123RTY9')
    r = admin.post(f'/admin/members/delete/{kim}', follow_redirects=True)
    assert b'wallet history' in r.data
    assert db().execute('SELECT COUNT(*) FROM users WHERE id = ?', (kim,)).fetchone()[0] == 1
