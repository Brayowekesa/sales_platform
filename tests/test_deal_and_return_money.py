"""Pamoja deals count only paid buyers and owe back only money received (critique C5, S5);
return refunds are capped at the items returned (H1)."""
import json

import pytest
from werkzeug.security import generate_password_hash

import shop.views.orders as orders_view
from conftest import fake_png
from shop.payments import mpesa_callback_signature


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


@pytest.fixture
def deal(db, monkeypatch):
    """Kettle deal: 1 buyer 2,000, 2 buyers 1,800."""
    monkeypatch.setattr(orders_view, 'lipa_na_mpesa_stk_push', lambda amount, phone, oid: {'ResponseCode': '0', 'CheckoutRequestID': f'ws_{oid}'})
    c = db()
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (5, 'Kettle deal', ?, 2, '2099-01-01 00:00:00')",
              (json.dumps([[1, 2000], [2, 1800]]),))
    for name in ('amos', 'beth'):
        c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES(?,?,?,1)", (name, f'{name}@example.com', generate_password_hash('pass1234')))
    c.commit()
    return c.execute('SELECT MAX(id) FROM group_deals').fetchone()[0]


def join(login, db, deal_id, who, payment):
    client = login(who, 'pass1234')
    client.post(f'/deals/{deal_id}/join', data={'quantity': 1})
    client.post('/checkout', data={'contact_name': who, 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
                                   'shipping_address': 'Moi Ave', 'payment_method': payment})
    return client, db().execute('SELECT MAX(id) FROM orders').fetchone()[0]


def paid_join(app, login, db, deal_id, who):
    """Join, check out with M-Pesa and pay (deals are paid upfront)."""
    client, oid = join(login, db, deal_id, who, 'Lipa na M-Pesa')
    pay(app, db, oid)
    return client, oid


def pay(app, db, oid, amount=None):
    cr, total = db().execute('SELECT transaction_id, total_amount FROM orders WHERE id=?', (oid,)).fetchone()
    with app.app_context():
        sig = mpesa_callback_signature(str(oid))
    app.test_client().post(f'/mpesa_callback?order_id={oid}&sig={sig}', json={'Body': {'stkCallback': {
        'ResultCode': 0, 'CheckoutRequestID': cr, 'ResultDesc': 'ok', 'CallbackMetadata': {
            'Item': [{'Name': 'Amount', 'Value': amount or total}, {'Name': 'MpesaReceiptNumber', 'Value': f'RCPT{oid:06d}'}]}}}})


def money(db, oid):
    return db().execute('SELECT total_amount, payment_status, refund_due, COALESCE(deal_refund_due, 0) FROM orders WHERE id=?', (oid,)).fetchone()


def test_unpaid_mpesa_orders_dont_lower_the_price(app, login, db, deal):
    paid_join(app, login, db, deal, 'amos')
    join(login, db, deal, 'beth', 'Lipa na M-Pesa')                    # prompt sent, never paid
    login('admin', 'adminpass').post(f'/admin/deals/{deal}/end')
    assert db().execute('SELECT final_price, final_buyers FROM group_deals').fetchone() == (2000, 1)


def test_paid_mpesa_buyer_counts_and_is_owed_the_saving(app, login, db, deal):
    _, amos = join(login, db, deal, 'amos', 'Lipa na M-Pesa')
    pay(app, db, amos)
    paid_join(app, login, db, deal, 'beth')
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/deals/{deal}/end')
    assert db().execute('SELECT final_buyers FROM group_deals').fetchone()[0] == 2
    total, status, due, deal_due = money(db, amos)
    assert (status, due, deal_due) == ('refund_due', 200, 200)
    assert 'Refund due' in admin.get(f'/admin/orders/{amos}').data.decode()
    admin.post(f'/admin/orders/{amos}/refund', data={'amount': 200, 'method': 'mpesa', 'reference': 'DEALREF01'})
    assert money(db, amos)[1:] == ('paid', 0, 0)


def test_unpaid_order_gets_the_lower_price_without_a_refund_promise(app, login, db, deal):
    paid_join(app, login, db, deal, 'amos')
    beth_client, beth = join(login, db, deal, 'beth', 'Lipa na M-Pesa')      # prompt sent, not paid yet
    login('admin', 'adminpass').post(f'/admin/deals/{deal}/end')
    total, status, due, deal_due = money(db, beth)
    assert (status, due, deal_due) == ('unpaid', 0, 0)
    assert b'back to your M-Pesa' not in beth_client.get(f'/orders/{beth}').data
    pay(app, db, beth, amount=total)                                  # pays the new total: nothing owed
    assert money(db, beth)[1:3] == ('paid', 0)


def test_overpaying_the_old_amount_after_the_price_fell_is_owed_back(app, login, db, deal):
    paid_join(app, login, db, deal, 'amos')
    _, beth = join(login, db, deal, 'beth', 'Lipa na M-Pesa')
    old_total = db().execute('SELECT total_amount FROM orders WHERE id=?', (beth,)).fetchone()[0]
    # Only amos (paid) counts; make one buyer enough for 1,800 so the price still falls
    c = db(); c.execute("UPDATE group_deals SET tiers=? WHERE id=?", (json.dumps([[1, 1800]]), deal)); c.commit()
    c = db(); c.execute("UPDATE order_items SET price=2000 WHERE deal_id=?", (deal,)); c.commit()
    login('admin', 'adminpass').post(f'/admin/deals/{deal}/end')
    new_total = db().execute('SELECT total_amount FROM orders WHERE id=?', (beth,)).fetchone()[0]
    assert new_total == old_total - 200
    pay(app, db, beth, amount=old_total)
    assert money(db, beth)[1:4] == ('refund_due', 200, 0)


def test_cancelling_a_paid_deal_order_owes_the_whole_payment_once(app, login, db, deal):
    _, amos = join(login, db, deal, 'amos', 'Lipa na M-Pesa')
    pay(app, db, amos)
    paid = db().execute('SELECT amount_paid FROM orders WHERE id=?', (amos,)).fetchone()[0]
    paid_join(app, login, db, deal, 'beth')
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/deals/{deal}/end')
    admin.post(f'/admin/orders/update_status/{amos}', data={'status': 'Cancelled'})
    assert money(db, amos)[1:] == ('refund_due', paid, 0)               # not paid + 200


# ------------------------------------------------------------------ returns
@pytest.fixture(autouse=True)
def private_folder(app, tmp_path):
    folder = tmp_path / 'proofs'
    folder.mkdir()
    app.config['PROOF_FOLDER'] = str(folder)


def delivered(login, db, checkout_details):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 3})                     # 3 x T-shirt 899 = 2,697 (+ pickup, free)
    jane.post('/cart/add/7', data={'quantity': 1})                     # + a 650 novel
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    oid = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped'})
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Delivered', 'override_reason': 'test'})
    return jane, admin, oid


def return_items(jane, db, oid, picks):
    items = dict(db().execute('SELECT product_id, id FROM order_items WHERE order_id=?', (oid,)).fetchall())
    data = {f'qty_{items[p]}': str(q) for p, q in picks.items()}
    data.update({'reason': 'faulty', 'wants': 'refund', 'details': 'Broken', 'photos': [(fake_png(), 'p.png')]})
    jane.post(f'/orders/{oid}/return', data=data, content_type='multipart/form-data')
    return db().execute('SELECT MAX(id) FROM return_requests').fetchone()[0]


def move(admin, rid, status, **extra):
    return admin.post(f'/admin/returns/{rid}', data={'status': status, **extra}, follow_redirects=True)


def test_return_refund_is_capped_at_the_items_in_it(login, db, checkout_details):
    jane, admin, oid = delivered(login, db, checkout_details)
    rid = return_items(jane, db, oid, {3: 1})                           # one 899 T-shirt
    move(admin, rid, 'approved'); move(admin, rid, 'received')
    assert 'max="899"' in admin.get(f'/admin/returns/{rid}').data.decode()
    assert b'can refund at most KSh 899' in move(admin, rid, 'refunded', refund_amount='3347', refund_ref='RET0001').data
    move(admin, rid, 'refunded', refund_amount='899', refund_ref='RET0001')
    assert db().execute('SELECT status, refund_amount FROM return_requests WHERE id=?', (rid,)).fetchone() == ('refunded', 899)


def test_second_return_is_limited_by_what_was_already_refunded(login, db, checkout_details):
    jane, admin, oid = delivered(login, db, checkout_details)
    c = db(); c.execute('UPDATE orders SET total_amount = 2000 WHERE id=?', (oid,)); c.commit()   # e.g. a promo code took some off
    first = return_items(jane, db, oid, {3: 2})                         # 1,798 of items
    move(admin, first, 'approved'); move(admin, first, 'received'); move(admin, first, 'refunded', refund_amount='1798', refund_ref='RET0001')
    second = return_items(jane, db, oid, {3: 1, 7: 1})                 # 1,549 of items, but only 202 of the payment is left
    move(admin, second, 'approved'); move(admin, second, 'received')
    assert b'can refund at most KSh 202' in move(admin, second, 'refunded', refund_amount='1549', refund_ref='RET0002').data
    move(admin, second, 'refunded', refund_amount='202', refund_ref='RET0002')
    assert db().execute('SELECT SUM(refund_amount) FROM return_requests').fetchone()[0] == 2000


def test_deal_saving_sent_back_does_not_shrink_what_a_return_can_refund(app, login, db, deal):
    """Paid 2,000, the deal ended at 1,800 and the 200 went back: returning the kettle can still refund 1,800."""
    _, amos = join(login, db, deal, 'amos', 'Lipa na M-Pesa')
    pay(app, db, amos)
    paid_join(app, login, db, deal, 'beth')
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/deals/{deal}/end')
    admin.post(f'/admin/orders/{amos}/refund', data={'amount': 200, 'method': 'mpesa', 'reference': 'DEALREF01'})
    admin.post(f'/admin/orders/update_status/{amos}', data={'status': 'Shipped'})
    admin.post(f'/admin/orders/update_status/{amos}', data={'status': 'Delivered', 'override_reason': 'test'})
    total, delivery = db().execute('SELECT total_amount, delivery_fee FROM orders WHERE id=?', (amos,)).fetchone()
    amos_client = login('amos', 'pass1234')
    rid = return_items(amos_client, db, amos, {5: 1})
    move(admin, rid, 'approved'); move(admin, rid, 'received')
    move(admin, rid, 'refunded', refund_amount=str(total), refund_ref='RET0003')
    assert db().execute('SELECT status, refund_amount FROM return_requests WHERE id=?', (rid,)).fetchone() == ('refunded', total)
    assert total == 1800 + delivery
