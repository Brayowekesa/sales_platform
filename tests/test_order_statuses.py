"""Order status moves only along allowed steps; payment is tracked apart from delivery (critique C1)."""
import pytest

from shop.payments import mpesa_callback_signature
from shop import statuses as S


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


def place(client, db, method='Cash on Delivery', product=3, **extra):
    client.post(f'/cart/add/{product}', data={'quantity': 1})
    client.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
                                   'shipping_address': 'Moi Ave', 'payment_method': method, **extra})
    return db().execute('SELECT MAX(id) FROM orders').fetchone()[0]


def row(db, oid):
    return db().execute('SELECT status, payment_status, amount_paid, refund_due, refunded_amount, refund_reference '
                        'FROM orders WHERE id=?', (oid,)).fetchone()


def move(admin, oid, status, **extra):
    return admin.post(f'/admin/orders/update_status/{oid}', data={'status': status, **extra}, follow_redirects=True)


@pytest.fixture
def paid_mpesa_order(app, db, login, monkeypatch):
    import shop.views.orders as ov
    monkeypatch.setattr(ov, 'lipa_na_mpesa_stk_push', lambda amount, phone, oid: {'ResponseCode': '0', 'CheckoutRequestID': f'ws_{oid}'})
    oid = place(login('jane', 'janepass'), db, 'Lipa na M-Pesa')
    with app.app_context():
        sig = mpesa_callback_signature(str(oid))
    total = db().execute('SELECT total_amount FROM orders WHERE id=?', (oid,)).fetchone()[0]
    body = {'Body': {'stkCallback': {'ResultCode': 0, 'CheckoutRequestID': f'ws_{oid}', 'ResultDesc': 'ok', 'CallbackMetadata': {
        'Item': [{'Name': 'Amount', 'Value': total}, {'Name': 'MpesaReceiptNumber', 'Value': 'SLK4H7X2PQ'}]}}}}
    app.test_client().post(f'/mpesa_callback?order_id={oid}&sig={sig}', json=body)
    return oid, total


def test_every_status_has_a_rule():
    assert set(S.ORDER_NEXT) == set(S.ALL)
    assert all(set(nxt) <= set(S.ALL) for nxt in S.ORDER_NEXT.values())


@pytest.mark.parametrize('path, illegal', [
    (['Shipped', 'Delivered'], 'Pending'),
    (['Shipped', 'Delivered'], 'Processing'),
    (['Cancelled'], 'Paid'),
    (['Cancelled'], 'Shipped'),
    (['Shipped'], 'Cancelled'),
])
def test_illegal_status_moves_are_refused(login, db, path, illegal):
    oid = place(login('jane', 'janepass'), db)
    admin = login('admin', 'adminpass')
    for st in path:
        move(admin, oid, st, override_reason='test')
    before = row(db, oid)[0]
    page = move(admin, oid, illegal).data.decode()
    assert 'can only move to' in page
    assert row(db, oid)[0] == before


def test_admin_page_offers_only_the_next_steps(login, db):
    oid = place(login('jane', 'janepass'), db)
    admin = login('admin', 'adminpass')
    page = admin.get(f'/admin/orders/{oid}').data.decode()
    assert 'name="status" value="Shipped"' in page and '<option value="Paid">' in page     # big button + other changes
    assert '<option value="Delivered">' not in page
    move(admin, oid, 'Shipped'); move(admin, oid, 'Delivered', override_reason='test'); move(admin, oid, 'Refunded')
    assert 'a final status' in admin.get(f'/admin/orders/{oid}').data.decode()


def test_cash_on_delivery_is_paid_when_delivered(login, db):
    jane = login('jane', 'janepass')
    oid = place(jane, db)
    assert row(db, oid)[:2] == ('Processing', 'unpaid')
    admin = login('admin', 'adminpass')
    move(admin, oid, 'Shipped')
    pin = db().execute('SELECT delivery_pin FROM orders WHERE id=?', (oid,)).fetchone()[0]
    admin.post(f'/admin/orders/{oid}/confirm-delivery', data={'pin': pin})
    status, pay, paid, *_ = row(db, oid)
    assert (status, pay, paid) == ('Delivered', 'paid', 1049)            # 899 + 150 delivery
    assert db().execute('SELECT paid_at FROM orders WHERE id=?', (oid,)).fetchone()[0]


def test_mpesa_payment_is_recorded(db, paid_mpesa_order):
    oid, total = paid_mpesa_order
    assert row(db, oid)[:3] == ('Paid', 'paid', total)


def test_cancelling_a_paid_mpesa_order_owes_a_refund(login, db, paid_mpesa_order):
    oid, total = paid_mpesa_order
    admin = login('admin', 'adminpass')
    move(admin, oid, 'Cancelled')
    assert row(db, oid)[:4] == ('Cancelled', 'refund_due', total, total)
    assert b'We owe you' in login('jane', 'janepass').get(f'/orders/{oid}').data
    page = admin.get(f'/admin/orders/{oid}').data.decode()
    assert 'Refund due' in page and 'Record refund' in page
    listed = admin.get('/admin/orders?status=Refund+due').data.decode()
    assert f'#{oid}' in listed and 'Refund due <span class="count">1</span>' in listed
    # too much, or without the M-Pesa code: refused
    assert b'Only KSh' in admin.post(f'/admin/orders/{oid}/refund', data={'amount': total + 10, 'method': 'mpesa', 'reference': 'SLK1'},
                                     follow_redirects=True).data
    assert b'Enter the M-Pesa code' in admin.post(f'/admin/orders/{oid}/refund', data={'amount': 100, 'method': 'mpesa', 'reference': ''},
                                                  follow_redirects=True).data
    # part, then the rest
    admin.post(f'/admin/orders/{oid}/refund', data={'amount': 100, 'method': 'mpesa', 'reference': 'rfd 0001 aa'})
    assert row(db, oid)[1:5] == ('partly_refunded', total, total - 100, 100)
    admin.post(f'/admin/orders/{oid}/refund', data={'amount': total - 100, 'method': 'mpesa', 'reference': 'RFD0002BB'})
    assert row(db, oid)[1:] == ('refunded', total, 0, total, 'RFD0001AA RFD0002BB')
    assert b'Refund complete' in login('jane', 'janepass').get(f'/orders/{oid}').data
    assert b'No refund is due' in admin.post(f'/admin/orders/{oid}/refund', data={'amount': 1, 'method': 'mpesa', 'reference': 'RFD3'},
                                             follow_redirects=True).data
    # money already went back: the order can't be reopened
    assert b'already refunded' in move(admin, oid, 'Processing').data
    assert row(db, oid)[0] == 'Cancelled'


def test_reopening_before_the_refund_is_paid_again(login, db, paid_mpesa_order):
    oid, total = paid_mpesa_order
    admin = login('admin', 'adminpass')
    move(admin, oid, 'Cancelled')
    move(admin, oid, 'Processing')
    assert row(db, oid)[:4] == ('Processing', 'paid', total, 0)


def test_refund_to_wallet(login, db, paid_mpesa_order):
    oid, total = paid_mpesa_order
    admin = login('admin', 'adminpass')
    move(admin, oid, 'Cancelled')
    admin.post(f'/admin/orders/{oid}/refund', data={'amount': total, 'method': 'wallet'})
    assert row(db, oid)[1] == 'refunded'
    assert db().execute("SELECT SUM(amount) FROM wallet_entries WHERE user_id=2 AND kind='refund'").fetchone()[0] == total


def test_wallet_paid_order_cancelled_is_refunded_straight_away(login, db):
    admin = login('admin', 'adminpass')
    admin.post('/admin/wallets/2', data={'action': 'topup', 'amount': '5000', 'reference': 'TOPUP0001'})
    jane = login('jane', 'janepass')
    oid = place(jane, db, use_wallet='1')
    assert row(db, oid)[:2] == ('Paid', 'paid')
    jane.post(f'/orders/{oid}/cancel', data={'reason': 'changed_mind'})
    assert row(db, oid)[:4] == ('Cancelled', 'refunded', 0, 0)


def test_refunding_a_delivered_cash_order(login, db):
    oid = place(login('jane', 'janepass'), db)
    admin = login('admin', 'adminpass')
    move(admin, oid, 'Shipped'); move(admin, oid, 'Delivered', override_reason='test')
    move(admin, oid, 'Refunded')
    assert row(db, oid)[:4] == ('Refunded', 'refund_due', 1049, 1049)


def test_staff_marking_paid_records_the_money(login, db):
    oid = place(login('jane', 'janepass'), db)
    move(login('admin', 'adminpass'), oid, 'Paid')
    assert row(db, oid)[:3] == ('Paid', 'paid', 1049)
