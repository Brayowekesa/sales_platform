"""Owner choices from the design critique: free delivery counts the items after discounts (L1).
(Invite credit after a confirmed phone: test_invite_friends.py; deals paid upfront: test_deals.py.)"""


def zone(db, name='Nairobi CBD'):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


def place(client, db, **extra):
    data = {'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone(db), 'shipping_address': 'Moi Ave',
            'payment_method': 'Cash on Delivery', **extra}
    return client.post('/checkout', data=data, follow_redirects=True)


def last(db):
    return db().execute('SELECT subtotal, discount, delivery_fee, total_amount FROM orders ORDER BY id DESC').fetchone()


def test_free_delivery_counts_items_after_the_promo_discount(login, db):
    c = db(); c.execute("INSERT INTO promo_codes (code, kind, value) VALUES ('OFF200', 'amount', 200)"); c.commit()
    jane = login('jane', 'janepass')
    jane.post('/cart/add/2', data={'quantity': 1})           # Smartphone, 24,999: far over the 3,000 line
    c.execute('UPDATE products SET price = 3100 WHERE id = 2'); c.commit()
    page = place(jane, db, promo_code='OFF200', apply_promo='1').data.decode()      # 3,100 - 200 = 2,900: under 3,000
    assert 'after your discount' in page
    place(jane, db, promo_code='OFF200')
    assert last(db) == (3100, 200, 150, 3050)
    jane.post('/cart/add/2', data={'quantity': 1})
    place(jane, db)                                           # no code: 3,100 reaches the line
    assert last(db) == (3100, 0, 0, 3100)
