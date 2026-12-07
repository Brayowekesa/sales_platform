"""Recently viewed (in the session, guests too) and "You may also like" (bought together, then same category)."""


def strip(html, title):
    """The product names inside one strip section."""
    start = html.find(f'>{title}')
    if start < 0:
        return None
    end = html.find('</section>', start)
    return html[start:end]


def test_recently_viewed_for_guests_newest_first(app):
    guest = app.test_client()
    assert strip(guest.get('/').data.decode(), 'Recently viewed') is None      # nothing viewed yet
    for pid in (3, 5, 1):
        guest.get(f'/product/{pid}')
    home = strip(guest.get('/').data.decode(), 'Recently viewed')
    assert home.index('Wireless Headphones') < home.index('Electric Kettle') < home.index('Cotton T-Shirt')
    page = guest.get('/product/5').data.decode()
    recent = strip(page, 'Recently viewed')
    assert 'Wireless Headphones' in recent and 'Electric Kettle' not in recent    # not the product you're on
    assert strip(guest.get('/?category=Books').data.decode(), 'Recently viewed') is None   # only on the main page


def test_also_like_prefers_bought_together_then_same_category(app, login, db):
    page = app.test_client().get('/product/5').data.decode()                   # kettle: no orders yet
    also = strip(page, 'You may also like')
    assert 'Blender Pro' in also and 'Wireless Headphones' not in also          # same category
    jane = login('jane', 'janepass')
    pickup = db().execute("SELECT id FROM delivery_zones WHERE kind='pickup'").fetchone()[0]
    jane.post('/cart/add/5', data={'quantity': 1})
    jane.post('/cart/add/7', data={'quantity': 1})                              # a book bought with the kettle
    jane.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': str(pickup),
                                 'payment_method': 'Cash on Delivery'})
    also = strip(app.test_client().get('/product/5').data.decode(), 'You may also like')
    assert also.index('Novel: The River') < also.index('Blender Pro')          # bought together comes first


def test_sold_out_items_are_not_suggested(app, db):
    c = db(); c.execute('UPDATE products SET stock = 0 WHERE id = 6'); c.commit()
    also = strip(app.test_client().get('/product/5').data.decode(), 'You may also like')
    assert also is None or 'Blender Pro' not in also


def test_cart_suggestions_skip_whats_already_in_it(app, login):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/5', data={'quantity': 1})
    also = strip(jane.get('/cart').data.decode(), 'You may also like')
    assert 'Blender Pro' in also and 'Electric Kettle' not in also
