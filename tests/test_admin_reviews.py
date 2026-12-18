"""Reviews in the admin panel: a list with new ones counted in the alerts, replies, and hiding a review."""


def zone_id(db, name):
    return db().execute('SELECT id FROM delivery_zones WHERE name = ?', (name,)).fetchone()[0]


def buy(db, client, product_id=3, status=None):
    client.post(f'/cart/add/{product_id}', data={'quantity': 1})
    client.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678',
                                   'delivery_zone': zone_id(db, 'Nairobi CBD'), 'shipping_address': 'Moi Ave',
                                   'payment_method': 'Cash on Delivery'})
    if status:
        c = db(); c.execute('UPDATE orders SET status = ?', (status,)); c.commit()


def reviewed(app, login, db, comment='Really good tee', rating='5'):
    jane = login('jane', 'janepass')
    buy(db, jane, status='Delivered')
    jane.post('/product/3/review', data={'rating': rating, 'comment': comment})
    return jane


def review_id(db):
    return db().execute('SELECT id FROM reviews').fetchone()[0]


def test_new_review_is_counted_in_admin_alerts_until_staff_open_the_page(app, login, db):
    reviewed(app, login, db)
    admin = login('admin', 'adminpass')
    assert admin.get('/admin/alerts/summary').get_json()['reviews'] == 1
    page = admin.get('/admin/reviews')
    assert page.status_code == 200
    html = page.data.decode()
    assert 'Really good tee' in html and 'Cotton T-Shirt' in html and 'jane' in html and '>New<' in html
    assert admin.get('/admin/alerts/summary').get_json()['reviews'] == 0
    # still listed under All
    assert 'Really good tee' in admin.get('/admin/reviews?tab=all').data.decode()


def test_sidebar_links_to_reviews(app, login):
    html = login('admin', 'adminpass').get('/admin/reviews').data.decode()
    assert 'id="reviewsBadge"' in html and '/admin/reviews' in html


def test_edited_review_is_new_again(app, login, db):
    jane = reviewed(app, login, db)
    admin = login('admin', 'adminpass')
    admin.get('/admin/reviews')
    jane = login('jane', 'janepass')
    jane.post('/product/3/review', data={'rating': '4', 'comment': 'Changed my mind a bit'})
    assert login('admin', 'adminpass').get('/admin/alerts/summary').get_json()['reviews'] == 1


def test_reply_shows_under_the_review_and_can_be_removed(app, login, db):
    reviewed(app, login, db)
    admin = login('admin', 'adminpass')
    rid = review_id(db)
    resp = admin.post(f'/admin/reviews/{rid}/reply', data={'reply': 'Thank you, Jane!', 'tab': 'new'})
    assert resp.headers['Location'].endswith(f'/admin/reviews?tab=all#review-{rid}')   # not the now-empty New tab
    row = db().execute('SELECT reply, replied_at, seen_at FROM reviews').fetchone()
    assert row[0] == 'Thank you, Jane!' and row[1] and row[2]
    page = app.test_client().get('/product/3').data.decode()
    assert 'Thank you, Jane!' in page and 'Reply from' in page
    admin.post(f'/admin/reviews/{rid}/reply', data={'reply': '  ', 'tab': 'all'})
    assert db().execute('SELECT reply, replied_at FROM reviews').fetchone() == (None, None)
    assert 'Thank you, Jane!' not in app.test_client().get('/product/3').data.decode()


def test_too_long_reply_is_refused(app, login, db):
    reviewed(app, login, db)
    login('admin', 'adminpass').post(f'/admin/reviews/{review_id(db)}/reply', data={'reply': 'x' * 1001})
    assert db().execute('SELECT reply FROM reviews').fetchone()[0] is None


def test_hidden_review_leaves_the_product_page_and_the_rating(app, login, db):
    reviewed(app, login, db, comment='Spam spam spam', rating='1')
    admin = login('admin', 'adminpass')
    rid = review_id(db)
    admin.post(f'/admin/reviews/{rid}/visibility', data={'hide': '1'})
    assert db().execute('SELECT status FROM reviews').fetchone()[0] == 'hidden'
    page = app.test_client().get('/product/3').data.decode()
    assert 'Spam spam spam' not in page and 'Reviews (0)' in page and 'aggregateRating' not in page
    assert 'Spam spam spam' in admin.get('/admin/reviews?tab=hidden').data.decode()
    admin.post(f'/admin/reviews/{rid}/visibility', data={'hide': '0'})
    assert 'Spam spam spam' in app.test_client().get('/product/3').data.decode()


def test_customers_cannot_use_the_review_admin(app, login, db):
    reviewed(app, login, db)
    jane = login('jane', 'janepass')
    rid = review_id(db)
    assert jane.get('/admin/reviews').status_code == 302
    jane.post(f'/admin/reviews/{rid}/visibility', data={'hide': '1'})
    jane.post(f'/admin/reviews/{rid}/reply', data={'reply': 'I am the shop'})
    assert db().execute('SELECT status, reply FROM reviews').fetchone() == ('visible', None)


def test_staff_roles_for_reviews(app, login, db):
    reviewed(app, login, db)
    c = db(); c.execute("UPDATE users SET role = 'manager' WHERE username = 'admin'"); c.commit()
    assert login('admin', 'adminpass').get('/admin/reviews').status_code == 200
    c = db(); c.execute("UPDATE users SET role = 'packer' WHERE username = 'admin'"); c.commit()
    packer = login('admin', 'adminpass')
    assert packer.get('/admin/reviews').status_code == 302
    packer.post(f'/admin/reviews/{review_id(db)}/visibility', data={'hide': '1'})
    assert db().execute('SELECT status FROM reviews').fetchone()[0] == 'visible'


def test_customer_waiting_for_delivery_is_told_why_they_cannot_review_yet(app, login, db):
    jane = login('jane', 'janepass')
    buy(db, jane, status='Shipped')
    page = jane.get('/product/3').data.decode()
    assert 'on its way' in page and 'once it has been delivered' in page
    other = jane.get('/product/5').data.decode()
    assert 'on its way' not in other and 'Only customers who bought and received' in other
