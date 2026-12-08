"""Saved delivery addresses: saving one at checkout, picking it next time, only your own,
the 10-address limit, the account page, and pickup and gift orders."""
from shop import addresses


def zone(db, name='Nairobi CBD'):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name = ?', (name,)).fetchone()[0])


def pickup(db):
    return str(db().execute("SELECT id FROM delivery_zones WHERE kind = 'pickup'").fetchone()[0])


def order(client, product=1, **data):
    client.post(f'/cart/add/{product}', data={'quantity': 1})
    return client.post('/checkout', data={'payment_method': 'Cash on Delivery', **data}, follow_redirects=True)


def home_details(db, **extra):
    return {'contact_name': 'Jane Wambui', 'contact_phone': '0712 345 678', 'delivery_zone': zone(db),
            'shipping_address': 'Moi Avenue, Bihi Towers 3rd floor, Nairobi', 'landmark': 'Opposite the Hilton',
            'location': '-1.283300,36.816700', **extra}


def saved(db, user='jane'):
    return db().execute('''SELECT a.id, a.label, a.contact_name, a.contact_phone, a.address, a.landmark, a.lat, a.lng,
                                  a.is_gift, a.is_default, a.last_used_at
                           FROM saved_addresses a JOIN users u ON u.id = a.user_id WHERE u.username = ? ORDER BY a.id''',
                        (user,)).fetchall()


def last_order(db):
    return db().execute('''SELECT contact_name, contact_phone, shipping_address, delivery_zone, delivery_landmark,
                                  delivery_lat, delivery_method, is_gift, sender_name FROM orders ORDER BY id DESC''').fetchone()


def orders_count(db):
    return db().execute('SELECT COUNT(*) FROM orders').fetchone()[0]


def add_on_account_page(client, db, label, **extra):
    data = {'label': label, 'contact_name': 'Jane Wambui', 'contact_phone': '0712345678', 'delivery_zone': zone(db),
            'address': f'{label} road, house 4, Nairobi', 'landmark': '', 'location': ''}
    data.update(extra)
    return client.post('/account/addresses/new', data=data, follow_redirects=True)


def test_save_at_checkout_then_reuse(login, db):
    jane = login('jane', 'janepass')
    assert 'Deliver to' not in jane.get('/checkout', follow_redirects=True).data.decode()     # nothing saved yet
    page = order(jane, **home_details(db, save_address='y', save_label='home')).data.decode()
    assert 'Address saved as Home for your next order.' in page
    (aid, label, name, phone, address, landmark, lat, lng, is_gift, is_default, used), = saved(db)
    assert (label, name, phone, landmark, is_gift, is_default) == ('Home', 'Jane Wambui', '0712345678', 'Opposite the Hilton', 0, 1)
    assert address.startswith('Moi Avenue') and round(lat, 4) == -1.2833 and round(lng, 4) == 36.8167 and used

    # Next time: checkout shows it as a quick pick, already chosen and filled in
    jane.post('/cart/add/5', data={'quantity': 1})
    page = jane.get('/checkout').data.decode()
    assert 'Deliver to' in page and f'id="saved-{aid}"' in page and 'Moi Avenue, Bihi Towers' in page
    assert f'value="{aid}"' in page and 'checked' in page.split(f'id="saved-{aid}"')[1].split('>')[0]
    c = db(); c.execute("UPDATE saved_addresses SET last_used_at = '2020-01-01 00:00:00'"); c.commit()

    # Picking it is enough: the server fills in the rest (e.g. without JavaScript)
    jane.post('/checkout', data={'payment_method': 'Cash on Delivery', 'saved_address_id': str(aid)}, follow_redirects=True)
    name, phone, address, zone_name, landmark, lat, method, _, _ = last_order(db)
    assert (name, phone, zone_name, landmark, method) == ('Jane Wambui', '0712345678', 'Nairobi CBD', 'Opposite the Hilton', 'delivery')
    assert address.startswith('Moi Avenue') and round(lat, 4) == -1.2833
    assert not str(saved(db)[0][10]).startswith('2020')                                     # last used: now
    assert orders_count(db) == 2


def test_typed_details_win_over_the_saved_ones(login, db):
    jane = login('jane', 'janepass')
    order(jane, **home_details(db, save_address='y', save_label='Home'))
    aid = saved(db)[0][0]
    order(jane, **home_details(db, saved_address_id=str(aid), landmark='Blue gate this time'))
    assert last_order(db)[4] == 'Blue gate this time'
    assert saved(db)[0][5] == 'Opposite the Hilton'                                         # not changed without "save"


def test_another_customers_address_is_rejected(app, login, db):
    admin = login('admin', 'adminpass')
    order(admin, **home_details(db, contact_name='Admin Person', shipping_address='Secret street 42, Karen',
                                save_address='y', save_label='Home'))
    theirs = saved(db, 'admin')[0][0]
    before = orders_count(db)
    jane = login('jane', 'janepass')
    page = order(jane, saved_address_id=str(theirs), contact_name='Jane', contact_phone='0712345678',
                 delivery_zone=zone(db), shipping_address='').data.decode()
    assert 'That saved address is not on your account' in page and 'Secret street' not in page
    assert orders_count(db) == before
    page = order(jane, saved_address_id='not-a-number', **home_details(db)).data.decode()
    assert 'That saved address is not on your account' in page and orders_count(db) == before
    # Nor can it be seen, changed, deleted or made default from the account page
    assert jane.get(f'/account/addresses/{theirs}/edit').status_code == 404
    assert jane.post(f'/account/addresses/{theirs}/edit', data={'label': 'Mine'}).status_code == 404
    assert jane.post(f'/account/addresses/{theirs}/delete').status_code == 404
    assert jane.post(f'/account/addresses/{theirs}/default').status_code == 404
    assert 'Secret street' not in jane.get('/account/addresses').data.decode()
    assert saved(db, 'admin')[0][1] == 'Home' and len(saved(db, 'admin')) == 1
    with app.app_context():
        from shop.db import get_db_connection
        jane_id = db().execute("SELECT id FROM users WHERE username='jane'").fetchone()[0]
        with get_db_connection() as conn:
            assert addresses.get(conn, jane_id, theirs) is None
            assert not addresses.set_default(conn, jane_id, theirs) and not addresses.delete(conn, jane_id, theirs)


def test_ten_address_limit(login, db):
    jane = login('jane', 'janepass')
    for i in range(addresses.MAX_PER_USER):
        assert 'saved.' in add_on_account_page(jane, db, f'Place {i}').data.decode()
    assert len(saved(db)) == 10
    page = jane.get('/account/addresses').data.decode()
    assert 'Add an address</a>' not in page and 'the most you can keep' in page
    assert 'You can save up to 10 addresses' in add_on_account_page(jane, db, 'Eleventh').data.decode()
    assert len(saved(db)) == 10
    # At checkout the order still goes through; only the address isn't saved
    page = order(jane, **home_details(db, save_address='y', save_label='Office')).data.decode()
    assert 'Your order is placed, but the address was not saved: You can save up to 10 addresses' in page
    assert orders_count(db) == 1 and len(saved(db)) == 10
    # Saving under a name they already have updates that address instead
    page = order(jane, **home_details(db, save_address='y', save_label='place 3')).data.decode()
    assert 'Address saved as Place 3' in page and len(saved(db)) == 10
    assert saved(db)[3][4].startswith('Moi Avenue')


def test_account_page_add_edit_default_delete(login, db):
    jane = login('jane', 'janepass')
    assert 'No saved addresses yet' in jane.get('/account/addresses').data.decode()
    assert 'Saved addresses' in jane.get('/').data.decode()                                 # in the account menu
    page = add_on_account_page(jane, db, 'Home').data.decode()
    assert 'Address Home saved.' in page and 'Home road, house 4' in page
    add_on_account_page(jane, db, 'Office', location='-1.300000,36.800000')
    # Bad details are refused with the same checks as checkout
    page = add_on_account_page(jane, db, 'Gym', contact_phone='12345').data.decode()
    assert 'Enter a Kenyan number' in page
    assert 'already have an address called Home' in add_on_account_page(jane, db, 'home').data.decode()
    page = add_on_account_page(jane, db, 'Shop', delivery_zone=pickup(db)).data.decode()
    assert 'Not a valid choice' in page or 'Choose a delivery area' in page
    (home, *_), (office, *_) = saved(db)
    assert [r[9] for r in saved(db)] == [1, 0]                                              # the first one is the default

    page = jane.get(f'/account/addresses/{office}/edit').data.decode()
    assert 'Office road, house 4' in page and 'Map pin saved' in page
    page = jane.post(f'/account/addresses/{office}/edit', data={
        'label': 'Work', 'contact_name': 'Jane W', 'contact_phone': '+254 733 000 111', 'delivery_zone': zone(db, 'Nairobi suburbs'),
        'address': 'Westlands, Delta Towers', 'landmark': 'Next to the bank', 'location': '-1.300000,36.800000'},
        follow_redirects=True).data.decode()
    assert 'Address updated.' in page and 'Westlands, Delta Towers' in page and 'Nairobi suburbs' in page
    row = saved(db)[1]
    assert (row[1], row[2], row[3], row[5]) == ('Work', 'Jane W', '+254733000111', 'Next to the bank')
    assert 'already have an address called Home' in jane.post(f'/account/addresses/{office}/edit', data={
        'label': 'Home', 'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone(db),
        'address': 'Somewhere 12, Nairobi'}, follow_redirects=True).data.decode()

    assert 'Checkout will pick this address first' in jane.post(f'/account/addresses/{office}/default', follow_redirects=True).data.decode()
    assert [r[9] for r in saved(db)] == [0, 1]
    jane.post('/cart/add/1', data={'quantity': 1})
    with_cart = jane.get('/checkout').data.decode()
    assert with_cart.index('Work') < with_cart.index('Home road')                           # default listed first
    assert 'checked' in with_cart.split(f'id="saved-{office}"')[1].split('>')[0]

    assert 'Address deleted.' in jane.post(f'/account/addresses/{office}/delete', follow_redirects=True).data.decode()
    assert [(r[0], r[9]) for r in saved(db)] == [(home, 1)]                                 # the other one takes over as default


def test_list_order_default_then_most_recently_used(app, login, db):
    jane = login('jane', 'janepass')
    for label in ('Home', 'Office', 'Gym'):
        add_on_account_page(jane, db, label)
    ids = {r[1]: r[0] for r in saved(db)}
    c = db()
    c.execute("UPDATE saved_addresses SET last_used_at = '2026-01-01 10:00:00' WHERE id = ?", (ids['Office'],))
    c.execute("UPDATE saved_addresses SET last_used_at = '2026-02-01 10:00:00' WHERE id = ?", (ids['Gym'],))
    c.commit()
    jane_id = db().execute("SELECT id FROM users WHERE username='jane'").fetchone()[0]
    with app.app_context():
        from shop.db import get_db_connection
        with get_db_connection() as conn:
            assert [a['label'] for a in addresses.list_for(conn, jane_id)] == ['Home', 'Gym', 'Office']


def test_pickup_orders_need_and_save_no_address(login, db, checkout_details):
    jane = login('jane', 'janepass')
    order(jane, **home_details(db, save_address='y', save_label='Home'))
    aid = saved(db)[0][0]
    c = db(); c.execute("UPDATE saved_addresses SET last_used_at = NULL"); c.commit()
    page = order(jane, **checkout_details, saved_address_id=str(aid), save_address='y', save_label='Counter').data.decode()
    assert 'saved as' not in page
    _, _, address, _, landmark, lat, method, _, _ = last_order(db)
    assert method == 'pickup' and address.startswith('Pickup: ') and landmark is None and lat is None
    assert len(saved(db)) == 1 and saved(db)[0][10] is None                                  # not counted as used
    order(jane, **checkout_details)                                                         # plain pickup still fine
    assert orders_count(db) == 3


def test_gift_order_saves_and_reuses_the_receivers_address(login, db):
    jane = login('jane', 'janepass')
    gift = {'contact_name': 'Jane Wambui', 'contact_phone': '0712345678', 'is_gift': 'y',
            'recipient_name': 'Mama Wanjiku', 'recipient_phone': '0722 111 222', 'delivery_zone': zone(db, 'Greater Nairobi'),
            'shipping_address': 'Ruiru, Kamakis, house 12', 'landmark': 'Behind the church'}
    page = order(jane, **gift, save_address='y', save_label='Mums place').data.decode()
    assert 'Address saved as Mums place' in page
    (aid, label, name, phone, _, landmark, _, _, is_gift, *_), = saved(db)
    assert (label, name, phone, landmark, is_gift) == ('Mums place', 'Mama Wanjiku', '0722111222', 'Behind the church', 1)
    gift_row = last_order(db)
    assert gift_row[0] == 'Mama Wanjiku' and gift_row[7] == 1 and gift_row[8] == 'Jane Wambui'

    # The default is the gift address: checkout opens in "Send to someone else" mode, filled in
    jane.post('/cart/add/5', data={'quantity': 1})
    page = jane.get('/checkout').data.decode()
    assert 'data-gift="1"' in page and 'value="Mama Wanjiku"' in page and 'Ruiru, Kamakis' in page
    # Picking it again sends to Mum without typing anything but the sender's details
    jane.post('/checkout', data={'payment_method': 'Cash on Delivery', 'saved_address_id': str(aid), 'is_gift': 'y',
                                 'contact_name': 'Jane Wambui', 'contact_phone': '0712345678'}, follow_redirects=True)
    name, phone, address, zone_name, landmark, _, method, is_gift, sender = last_order(db)
    assert (name, phone, zone_name, landmark, is_gift, sender) == ('Mama Wanjiku', '0722111222', 'Greater Nairobi', 'Behind the church', 1, 'Jane Wambui')
    assert address.startswith('Ruiru') and orders_count(db) == 2


def test_checkout_without_saved_addresses_unchanged(login, db, checkout_details):
    """Promo codes and everything else keep working; a plain order saves nothing."""
    jane = login('jane', 'janepass')
    order(jane, **home_details(db))
    assert orders_count(db) == 1 and saved(db) == []
    page = jane.get('/account/addresses').data.decode()
    assert 'No saved addresses yet' in page
