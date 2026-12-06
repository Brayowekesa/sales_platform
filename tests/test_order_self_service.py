"""Customers can cancel before the order is sent, and buy an earlier order again."""
from shop.extensions import mail


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


def place(client, db, product=3, qty=2):
    client.post(f'/cart/add/{product}', data={'quantity': qty})
    client.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
                                   'shipping_address': 'Moi Ave', 'payment_method': 'Cash on Delivery'})
    return db().execute('SELECT MAX(id) FROM orders').fetchone()[0]


def stock(db, pid=3):
    return db().execute('SELECT stock FROM products WHERE id = ?', (pid,)).fetchone()[0]


def test_customer_cancels_before_it_ships_and_stock_returns(login, db):
    jane = login('jane', 'janepass')
    before = stock(db)
    oid = place(jane, db)
    assert stock(db) == before - 2
    page = jane.get(f'/orders/{oid}').data.decode()
    assert 'Need to cancel this order?' in page and 'Buy again' in page
    with mail.record_messages() as outbox:
        r = jane.post(f'/orders/{oid}/cancel', data={'reason': 'wrong_item', 'note': 'wanted size M'}, follow_redirects=True)
    assert b'has been cancelled' in r.data
    assert db().execute('SELECT status FROM orders WHERE id=?', (oid,)).fetchone()[0] == 'Cancelled'
    assert stock(db) == before                                           # back on sale
    note = db().execute("SELECT note FROM order_status_history WHERE order_id=? AND status='Cancelled'", (oid,)).fetchone()[0]
    assert 'Ordered the wrong item or size: wanted size M' in note
    assert len(outbox) == 1                                              # customer told by email
    jane.post(f'/orders/{oid}/cancel', data={'reason': 'other'})          # second tap does nothing more
    assert stock(db) == before


def test_cannot_cancel_once_shipped_or_someone_elses(login, db):
    jane = login('jane', 'janepass')
    oid = place(jane, db)
    login('admin', 'adminpass').post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped'})
    page = jane.get(f'/orders/{oid}').data.decode()
    assert 'Need to cancel this order?' not in page and 'contact us' in page
    r = jane.post(f'/orders/{oid}/cancel', data={'reason': 'changed_mind'}, follow_redirects=True)
    assert b'be cancelled here any more' in r.data
    assert db().execute('SELECT status FROM orders WHERE id=?', (oid,)).fetchone()[0] == 'Shipped'
    # another customer can't cancel or re-buy it
    c = db(); c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES('bob','bob@example.com',?,1)",
                        (__import__('werkzeug.security', fromlist=['x']).generate_password_hash('bobpass12'),)); c.commit()
    bob = login('bob', 'bobpass12')
    assert bob.post(f'/orders/{oid}/cancel', data={'reason': 'other'}).status_code == 404
    assert bob.post(f'/orders/{oid}/buy-again').status_code == 404


def test_buy_again_uses_todays_price_and_skips_sold_out(login, db):
    jane = login('jane', 'janepass')
    oid = place(jane, db, product=3, qty=2)
    c = db(); c.execute('UPDATE products SET price = 950 WHERE id = 3'); c.commit()
    r = jane.post(f'/orders/{oid}/buy-again', follow_redirects=True)
    assert b'Added 2 items to your cart at today' in r.data and b'KSh 950' in r.data
    assert db().execute('SELECT quantity FROM carts WHERE product_id = 3').fetchone()[0] == 2
    jane.post('/cart/empty')
    c = db(); c.execute('UPDATE products SET stock = 0 WHERE id = 3'); c.commit()
    r = jane.post(f'/orders/{oid}/buy-again', follow_redirects=True)
    assert b'none of these items are available' in r.data
    assert db().execute('SELECT COUNT(*) FROM carts').fetchone()[0] == 0


def test_buy_again_never_exceeds_stock(login, db):
    jane = login('jane', 'janepass')
    oid = place(jane, db, product=3, qty=3)
    c = db(); c.execute('UPDATE products SET stock = 2 WHERE id = 3'); c.commit()
    jane.post(f'/orders/{oid}/buy-again'); jane.post(f'/orders/{oid}/buy-again')
    assert db().execute('SELECT quantity FROM carts WHERE product_id = 3').fetchone()[0] == 2
