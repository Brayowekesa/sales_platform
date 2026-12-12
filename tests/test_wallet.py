"""Wallet: customers' own money kept by the shop - staff top-ups, paying at checkout, refunds, pay-backs."""
import json

from werkzeug.security import generate_password_hash

from shop import wallet


def uid(db, name):
    return db().execute('SELECT id FROM users WHERE username = ?', (name,)).fetchone()[0]


def bal(db, name='jane'):
    return db().execute('SELECT COALESCE(SUM(amount), 0) FROM wallet_entries WHERE user_id = ?', (uid(db, name),)).fetchone()[0]


def top_up(admin, db, amount, ref, name='jane', **extra):
    return admin.post(f'/admin/wallets/{uid(db, name)}', data={'action': 'topup', 'amount': amount, 'reference': ref, **extra},
                      follow_redirects=True).data.decode()


def checkout(client, db, product=1, qty=1, **extra):
    if qty:
        client.post(f'/cart/add/{product}', data={'quantity': qty})
    pickup = db().execute("SELECT id FROM delivery_zones WHERE kind='pickup'").fetchone()[0]
    data = {'contact_name': 'Jane', 'contact_phone': '0722000111', 'delivery_zone': str(pickup)}
    data.update(extra)
    return client.post('/checkout', data=data, follow_redirects=True).data.decode()


def last_order(db):
    return db().execute('SELECT id, payment_method, status, total_amount, wallet_used FROM orders ORDER BY id DESC').fetchone()


def test_staff_top_up_rules_and_customer_page(app, login, db):
    admin = login('admin', 'adminpass')
    assert 'Added KSh 3,000' in top_up(admin, db, '3000', 'slk4h7x2pq')
    assert 'already been added' in top_up(admin, db, '500', 'SLK4H7X2PQ')               # one M-Pesa payment, once
    assert 'looks wrong' in top_up(admin, db, '500', 'abc')
    assert 'more than 0' in top_up(admin, db, '-5', 'SLK4H7X2PR')
    assert 'Added KSh 200' in top_up(admin, db, '200', 'cash')
    assert 'up to KSh 50,000' in top_up(admin, db, '47000', 'SLK4H7X2PS')                # over the limit
    assert bal(db) == 3200
    refs = [r[0] for r in db().execute("SELECT reference FROM wallet_entries WHERE kind='topup' ORDER BY id").fetchall()]
    assert refs == ['SLK4H7X2PQ', None]
    assert db().execute("SELECT COUNT(*) FROM activity_logs WHERE action = 'Admin wallet topup'").fetchone()[0] == 2

    jane = login('jane', 'janepass')
    page = jane.get('/account/wallet').data.decode()
    assert 'KSh 3,200' in page and 'SLK4H7X2PQ' in page and 'Want your money back?' in page
    assert jane.get(f'/admin/wallets/{uid(db, "jane")}').status_code == 302               # customers can't open staff pages
    jane.post(f'/admin/wallets/{uid(db, "jane")}', data={'action': 'topup', 'amount': '9000', 'reference': 'SLK4H7X2PZ'})
    assert bal(db) == 3200

    lists = admin.get('/admin/wallets?q=jane').data.decode()
    assert 'Open wallet' in lists and 'KSh 3,200' in lists
    assert 'by admin' in admin.get(f'/admin/wallets/{uid(db, "jane")}').data.decode()


def test_wallet_pays_the_whole_order_and_comes_back_on_cancel(app, login, db):
    top_up(login('admin', 'adminpass'), db, '6000', 'SLK4H7X2PQ')
    jane = login('jane', 'janepass')
    page = checkout(jane, db, apply_promo='1', use_wallet='1')                              # only recalculates
    assert 'Pay from my wallet' in page and 'id="wallet-paid">' in page and 'id="payment-choice" hidden' in page
    checkout(jane, db, qty=0, use_wallet='1')                                               # no payment method needed
    oid, method, status, total, used = last_order(db)
    assert (method, status, total, used) == ('Wallet', 'Processing', 0, 4999) and bal(db) == 1001
    assert 'Paid from wallet' in jane.get(f'/orders/{oid}').data.decode()
    receipt = jane.get(f'/orders/{oid}/receipt').data.decode()
    assert 'not yet paid' not in receipt and 'Total paid' in receipt and 'of which from wallet' in receipt
    r = jane.post(f'/orders/{oid}/cancel', data={'reason': 'changed_mind'}, follow_redirects=True).data.decode()
    assert 'KSh 4,999 is back in your wallet' in r and bal(db) == 6000
    jane.post(f'/orders/{oid}/cancel', data={'reason': 'changed_mind'})                     # a second tap gives nothing more
    assert bal(db) == 6000
    admin = login('admin', 'adminpass')                                                     # staff reopen it: paid again
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Processing'})
    assert last_order(db)[2] == 'Processing' and bal(db) == 1001


def test_wallet_pays_part_then_cash_on_delivery_and_can_be_unticked(app, login, db):
    top_up(login('admin', 'adminpass'), db, '1000', 'SLK4H7X2PQ')
    jane = login('jane', 'janepass')
    checkout(jane, db, use_wallet='1', payment_method='Cash on Delivery')
    oid, method, _, total, used = last_order(db)
    assert (method, total, used) == ('Cash on Delivery', 3999, 1000) and bal(db) == 0
    assert 'KSh 1,000 already paid from your wallet' in jane.get(f'/orders/{oid}').data.decode()
    top_up(login('admin', 'adminpass'), db, '500', 'SLK4H7X2PR')
    checkout(jane, db, payment_method='Cash on Delivery')                                   # unticked
    assert last_order(db)[3:] == (4999, 0) and bal(db) == 500


def test_wallet_payment_method_cannot_be_faked(app, login, db):
    top_up(login('admin', 'adminpass'), db, '100', 'SLK4H7X2PQ')
    jane = login('jane', 'janepass')
    before = db().execute('SELECT COUNT(*) FROM orders').fetchone()[0]
    checkout(jane, db, use_wallet='1', payment_method='Wallet')                             # 100 doesn't cover 4,999
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == before and bal(db) == 100


def test_spend_refuses_when_the_balance_changed(app, db):
    with app.app_context():
        conn = db()
        conn.execute("INSERT INTO wallet_entries (user_id, amount, kind) VALUES (?, 50, 'topup')", (uid(db, 'jane'),))
        try:
            wallet.spend(conn, uid(db, 'jane'), 1, 80)
            assert False, 'should refuse'
        except wallet.WalletError as e:
            assert 'just changed' in str(e)
        assert wallet.for_checkout(50, 80) == 50 and wallet.for_checkout(500, 80) == 80 and wallet.for_checkout(0, 80) == 0


def test_pay_back_and_member_with_history_cannot_be_deleted(app, login, db):
    c = db()
    c.execute("INSERT INTO users (username, email, password_hash, confirmed) VALUES ('amos', 'amos@example.com', ?, 1)",
              (generate_password_hash('pass1234'),))
    c.commit()
    admin = login('admin', 'adminpass')
    top_up(admin, db, '700', 'SLK4H7X2PQ', name='amos')
    page = admin.post(f'/admin/wallets/{uid(db, "amos")}', data={'action': 'payout', 'amount': '900'}, follow_redirects=True).data.decode()
    assert 'only has KSh 700' in page
    admin.post(f'/admin/wallets/{uid(db, "amos")}', data={'action': 'payout', 'amount': '700', 'reference': 'SLK9Q2W3E4'})
    assert bal(db, 'amos') == 0
    assert db().execute("SELECT amount, reference FROM wallet_entries WHERE kind='payout'").fetchone() == (-700, 'SLK9Q2W3E4')
    r = admin.post(f'/admin/members/delete/{uid(db, "amos")}', follow_redirects=True).data.decode()
    assert 'wallet history' in r and db().execute("SELECT 1 FROM users WHERE username='amos'").fetchone()


def test_wallet_settings_limit_and_off(app, login, db):
    admin = login('admin', 'adminpass')
    assert b'whole number of shillings' in admin.post('/admin/settings', data={'wallet_max_balance': 'lots'}, follow_redirects=True).data
    admin.post('/admin/settings', data={'wallet_max_balance': '1000'})
    assert 'up to KSh 1,000' in top_up(admin, db, '1500', 'SLK4H7X2PQ')
    admin.post('/admin/settings', data={'wallet_max_balance': '0'})
    assert 'turned off' in top_up(admin, db, '100', 'SLK4H7X2PQ')
    settings = admin.get('/admin/settings').data.decode()
    assert 'id="wallet"' in settings


def test_deal_ending_cheaper_returns_wallet_money(app, login, db):
    c = db()
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (5, 'Kettle deal', ?, 2, '2099-01-01 00:00:00')",
              (json.dumps([[1, 2000], [2, 1800], [3, 1600]]),))
    for name in ('amos', 'beth', 'carol'):
        c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES(?,?,?,1)", (name, f'{name}@example.com', generate_password_hash('pass1234')))
    c.commit()
    deal = c.execute('SELECT MAX(id) FROM group_deals').fetchone()[0]
    admin = login('admin', 'adminpass')
    top_up(admin, db, '5000', 'SLK4H7X2PQ', name='amos')
    top_up(admin, db, '1000', 'SLK4H7X2PR', name='beth')
    for name, qty in (('amos', 1), ('beth', 2), ('carol', 1)):
        client = login(name, 'pass1234')
        client.post(f'/deals/{deal}/join', data={'quantity': qty})
        checkout(client, db, qty=0, use_wallet='1', payment_method='Cash on Delivery')
    amos_order = db().execute("SELECT o.id, o.total_amount, o.wallet_used, o.payment_method FROM orders o JOIN users u ON u.id = o.user_id WHERE u.username = 'amos'").fetchone()
    assert amos_order[1:] == (0, 2000, 'Wallet')                                           # pickup: no delivery fee
    admin.post(f'/admin/deals/{deal}/end')                                                  # 3 buyers: 1,600 each
    rows = db().execute('''SELECT u.username, o.total_amount, o.wallet_used FROM orders o JOIN users u ON u.id = o.user_id
                           ORDER BY o.id''').fetchall()
    # amos paid 2,000 from the wallet: 400 back; beth paid 1,000 of 4,000: she just pays 400 less on delivery
    assert rows == [('amos', 0, 1600), ('beth', 2200, 1000), ('carol', 1600, 0)]
    assert bal(db, 'amos') == 3400 and bal(db, 'beth') == 0
    assert b'KSh 400 went back to your wallet' in login('amos', 'pass1234').get(f'/orders/{amos_order[0]}').data


def test_return_refunded_to_the_wallet(app, login, db, checkout_details):
    from tests.conftest import fake_png
    jane = login('jane', 'janepass')
    jane.post('/cart/add/1', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    oid = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped'})
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Delivered', 'override_reason': 'test'})
    item = db().execute('SELECT id FROM order_items WHERE order_id = ?', (oid,)).fetchone()[0]
    jane.post(f'/orders/{oid}/return', data={f'qty_{item}': '1', 'reason': 'faulty', 'wants': 'refund', 'details': 'No sound',
                                             'photos': [(fake_png(), 'p.png')]}, content_type='multipart/form-data')
    rid = db().execute('SELECT id FROM return_requests').fetchone()[0]
    admin.post(f'/admin/returns/{rid}', data={'status': 'approved'})
    admin.post(f'/admin/returns/{rid}', data={'status': 'refunded', 'refund_amount': '4999', 'to_wallet': '1'})
    assert db().execute('SELECT status, refund_ref FROM return_requests').fetchone() == ('refunded', 'WALLET')
    assert bal(db) == 4999
    assert 'to your wallet' in jane.get(f'/orders/{oid}').data.decode()
    assert 'Return refunded' in jane.get('/account/wallet').data.decode()
