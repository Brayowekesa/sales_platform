"""One definition of "orders placed" and "money received" (critique H4)."""
from shop import revenue
from shop.payments import mpesa_callback_signature
import shop.views.orders as ov


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


def place(client, db, method, **extra):
    client.post('/cart/add/3', data={'quantity': 1})                    # 899 + 150 delivery
    client.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
                                   'shipping_address': 'Moi Ave', 'payment_method': method, **extra})
    return db().execute('SELECT MAX(id) FROM orders').fetchone()[0]


def numbers(app, db):
    from shop.db import get_db_connection
    with app.app_context(), get_db_connection() as c:
        return revenue.orders_placed(c, '2000-01-01 00:00:00'), revenue.money_received(c, '2000-01-01 00:00:00')


def test_money_is_counted_when_it_comes_in(app, login, db, monkeypatch):
    monkeypatch.setattr(ov, 'lipa_na_mpesa_stk_push', lambda amount, phone, oid: {'ResponseCode': '0', 'CheckoutRequestID': f'ws_{oid}'})
    jane, admin = login('jane', 'janepass'), login('admin', 'adminpass')
    cod = place(jane, db, 'Cash on Delivery')
    assert numbers(app, db) == ((1, 1049), 0)                           # placed, but no money yet
    mpesa = place(jane, db, 'Lipa na M-Pesa')
    assert numbers(app, db) == ((1, 1049), 0)                           # waiting for M-Pesa: not placed
    with app.app_context():
        sig = mpesa_callback_signature(str(mpesa))
    app.test_client().post(f'/mpesa_callback?order_id={mpesa}&sig={sig}', json={'Body': {'stkCallback': {
        'ResultCode': 0, 'CheckoutRequestID': f'ws_{mpesa}', 'ResultDesc': 'ok', 'CallbackMetadata': {
            'Item': [{'Name': 'Amount', 'Value': 1049}, {'Name': 'MpesaReceiptNumber', 'Value': 'RCPT000001'}]}}}})
    assert numbers(app, db) == ((2, 2098), 1049)
    admin.post(f'/admin/orders/update_status/{cod}', data={'status': 'Shipped'})
    admin.post(f'/admin/orders/update_status/{cod}', data={'status': 'Delivered', 'override_reason': 'test'})
    assert numbers(app, db) == ((2, 2098), 2098)                        # cash collected
    admin.post(f'/admin/orders/update_status/{mpesa}', data={'status': 'Cancelled'})
    assert numbers(app, db) == ((1, 1049), 2098)                        # the money is still with us until refunded
    admin.post(f'/admin/orders/{mpesa}/refund', data={'amount': 1049, 'method': 'mpesa', 'reference': 'RFD0001'})
    assert numbers(app, db) == ((1, 1049), 1049)


def test_wallet_counts_when_spent_not_when_topped_up(app, login, db):
    login('admin', 'adminpass').post('/admin/wallets/2', data={'action': 'topup', 'amount': '5000', 'reference': 'TOPUP0001'})
    assert numbers(app, db) == ((0, 0), 0)
    place(login('jane', 'janepass'), db, 'Cash on Delivery', use_wallet='1')
    assert numbers(app, db) == ((1, 1049), 1049)
