"""The rest of the December design review (customer and staff), after the quick fixes in
test_quick_design_fixes.py: missing products, M-Pesa and delivery wording, checkout on phones,
wallet and credit, the order status button, the orders list, plain-English Launch check and more."""


def zone(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


# ---------------------------------------------------------------- shop side
def test_link_to_a_missing_product_shows_the_not_found_page(app):
    r = app.test_client().get('/product/9999')
    assert r.status_code == 404
    page = r.get_data(as_text=True)
    assert "We couldn't find that page" in page and 'Product not found' not in page   # not the home page with a red bar


def test_delivery_page_only_promises_paying_online_when_checkout_offers_it(app):
    page = app.test_client().get('/delivery-info').get_data(as_text=True)
    assert 'when you order' in page                                     # M-Pesa online is set up in the tests
    app.config['MPESA_ENABLED'] = False                                 # e.g. waiting for the till
    page = app.test_client().get('/delivery-info').get_data(as_text=True)
    assert 'when you order' not in page
    assert 'Cash on Delivery' in page and 'cash or M-Pesa' in page


def _cart_delivery(page):
    return page.split('id="cart-delivery">')[1].split('</dd>')[0].strip()


def test_cart_shows_the_delivery_fee_like_the_product_page(login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})                                # 899
    assert _cart_delivery(jane.get('/cart').get_data(as_text=True)) == 'From KSh 150, or pick up free'
    c = db()                                                                     # her usual area: the suburbs
    c.execute("INSERT INTO saved_addresses (user_id, label, contact_name, contact_phone, address, delivery_zone_id, is_default) "
              "VALUES (2, 'Home', 'Jane', '0712345678', 'Kilimani', ?, 1)", (zone(db, 'Nairobi suburbs'),))
    c.commit()
    assert _cart_delivery(jane.get('/cart').get_data(as_text=True)) == 'KSh 250 to Nairobi suburbs'
    jane.post('/cart/add/1', data={'quantity': 1})                                # 4,999 more: free there
    assert _cart_delivery(jane.get('/cart').get_data(as_text=True)) == 'Free in Nairobi suburbs'


def test_checkout_says_why_delivery_is_free(login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/1', data={'quantity': 1})                                # 4,999: free in Nairobi
    page = jane.post('/checkout', data={'delivery_zone': zone(db, 'Nairobi CBD'), 'apply_promo': '1',
                                        'promo_code': ''}).get_data(as_text=True)
    assert 'id="summary-delivery">Free: over KSh 3,000<' in page
    assert 'data-free-why="Free pickup"' in page                                 # for the live total on the page


def test_cart_says_what_credit_and_wallet_will_do_at_checkout(login, db):
    c = db()
    c.execute("INSERT INTO credits (user_id, amount, kind) VALUES (2, 300, 'welcome')")
    c.execute("INSERT INTO wallet_entries (user_id, amount, kind, note) VALUES (2, 500, 'topup', 'x')")
    c.commit()
    jane = login('jane', 'janepass')
    jane.post('/cart/add/1', data={'quantity': 1})
    note = jane.get('/cart').get_data(as_text=True).split('id="cart-money-note"')[1].split('</p>')[0]
    assert 'invite credit takes <strong>KSh 300</strong> off' in note
    assert '<strong>KSh 500</strong> in your wallet' in note and 'Pay from my wallet' in note
    guest = login('nobody', 'x')
    guest.post('/cart/add/1', data={'quantity': 1})
    assert 'cart-money-note' not in guest.get('/cart').get_data(as_text=True)


def test_phone_checkout_can_fold_the_areas_not_picked(login, db):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    page = jane.get('/checkout').get_data(as_text=True)
    assert 'id="zone-list"' in page and 'id="zone-change"' in page and 'Change delivery area' in page


def test_wallet_and_invite_pages_show_all_the_customers_money(login, db):
    jane = login('jane', 'janepass')
    assert 'id="wallet-credit"' not in jane.get('/account/wallet').get_data(as_text=True)   # no credit: nothing extra
    c = db()
    c.execute("INSERT INTO credits (user_id, amount, kind) VALUES (2, 200, 'welcome')")
    c.execute("INSERT INTO wallet_entries (user_id, amount, kind, note) VALUES (2, 500, 'topup', 'x')")
    c.commit()
    page = jane.get('/account/wallet').get_data(as_text=True)
    box = page.split('id="wallet-credit"')[1].split('</div>\n    {% endif %}')[0]
    assert 'Invite credit' in box and 'KSh 200' in box and 'Altogether you have <strong>KSh 700</strong>' in box
    page = jane.get('/account/invite').get_data(as_text=True)
    assert 'id="invite-wallet"' in page and 'KSh 700 altogether' in page


def test_phone_menu_links_straight_to_orders_wallet_and_invites(login):
    page = login('jane', 'janepass').get('/').get_data(as_text=True)
    menu = page.split('id="navbarNav"')[1].split('id="userDropdown"')[0]
    for text in ('My orders', 'My wallet', 'Invite friends'):
        assert text in menu


def set_settings(db, **values):
    c = db()
    for k, v in values.items():
        c.execute('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value', (k, v))
    c.commit()


def test_whatsapp_float_steps_aside_on_phones_where_the_page_has_its_own_button(app, db):
    set_settings(db, whatsapp='0712345678')
    home = app.test_client().get('/').get_data(as_text=True)
    assert 'class="wa-float"' in home                                    # home: the float everywhere
    product = app.test_client().get('/product/4').get_data(as_text=True)   # sold out: the float covered the note
    assert 'class="wa-float wa-float-wide-only"' in product


# ---------------------------------------------------------------- staff side
def place_order(login, db, details, product=3):
    jane = login('jane', 'janepass')
    jane.post(f'/cart/add/{product}', data={'quantity': 1})
    jane.post('/checkout', data={**details, 'payment_method': 'Cash on Delivery'})
    return db().execute('SELECT MAX(id) FROM orders').fetchone()[0]


def delivery_details(db):
    return {'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone(db, 'Nairobi CBD'),
            'shipping_address': 'Moi Avenue, Nairobi'}


def test_order_page_has_one_big_next_step_and_folds_the_rest(login, db):
    oid = place_order(login, db, delivery_details(db))
    admin = login('admin', 'adminpass')
    page = admin.get(f'/admin/orders/{oid}').get_data(as_text=True)
    main = page.split('id="main-step-form"')[1].split('</form>')[0]
    assert 'name="status" value="Shipped"' in main and 'Send with rider' in main
    other = page.split('<summary>Other changes</summary>')[1].split('</details>')[0]
    assert '<option value="Cancelled">' in other and '<option value="Shipped">' not in other
    assert '<details class="other-changes mt-3" >' in page                       # folded while a big button shows
    admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Shipped'})
    assert db().execute('SELECT status FROM orders WHERE id=?', (oid,)).fetchone()[0] == 'Shipped'
    page = admin.get(f'/admin/orders/{oid}').get_data(as_text=True)
    assert 'id="main-step-form"' not in page                                     # now the PIN box is the next step
    assert 'Confirm delivered' in page and 'Other changes' in page


def test_big_button_promises_no_email_for_a_guest_order(app, login, db, checkout_details):
    guest = app.test_client()
    guest.post('/cart/add/5', data={'quantity': 1})
    guest.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    oid = db().execute('SELECT MAX(id) FROM orders').fetchone()[0]
    page = login('admin', 'adminpass').get(f'/admin/orders/{oid}').get_data(as_text=True)
    main = page.split('id="main-step-form"')[1].split('</form>')[0]
    assert 'Ready for pickup' in main and 'By email' not in main
    assert 'Guest order: no email or SMS goes out' in main
    assert 'told by email' not in page                                           # nor the "are you sure?" box


def test_pickup_order_says_ready_for_pickup(login, db, checkout_details):
    oid = place_order(login, db, checkout_details)
    page = login('admin', 'adminpass').get(f'/admin/orders/{oid}').get_data(as_text=True)
    assert 'Ready for pickup' in page.split('id="main-step-form"')[1].split('</form>')[0]


def test_orders_list_shows_what_was_bought_and_the_row_opens_the_order(login, db, checkout_details):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 2})
    jane.post('/cart/add/5', data={'quantity': 1})
    jane.post('/cart/add/7', data={'quantity': 1})
    jane.post('/checkout', data={**checkout_details, 'payment_method': 'Cash on Delivery'})
    page = login('admin', 'adminpass').get('/admin/orders').get_data(as_text=True)
    assert 'class="row-link"' in page and 'stretched-link' in page
    assert '<span class="cell-items">2 x Cotton T-Shirt, Electric Kettle +1 more</span>' in page


def test_items_summary_words():
    from shop.admin.sales import items_summary
    assert items_summary([]) == ''
    assert items_summary([{'quantity': 1, 'name': 'Kettle', 'variant_label': None}]) == 'Kettle'
    assert items_summary([{'quantity': 1, 'name': 'T-shirt', 'variant_label': 'M'}]) == 'T-shirt (M)'


def test_launch_check_speaks_plainly_and_says_who_fixes_what(login):
    page = login('admin', 'adminpass').get('/admin/launch-check').get_data(as_text=True)
    item = page.split("The shop&#39;s login security key is missing or weak", 1)[1].split('</li>')[0]
    assert 'Your developer fixes this' in item and 'Details for your developer' in item
    assert 'FLASK_SECRET_KEY' in item.split('<details')[1]                      # the technical part is folded away
    assert 'Copy to send' in item
    item = page.split('Shop contact details missing')[1].split('</li>')[0]
    assert 'Open Shop settings' in item and 'Your developer fixes this' not in item


def test_cli_still_prints_the_technical_details(app):
    out = app.test_cli_runner().invoke(args=['preflight']).output
    assert 'FLASK_SECRET_KEY' in out and 'login security key' in out


def test_backup_warning_only_for_the_owner_in_plain_words(app, login, db):
    from werkzeug.security import generate_password_hash
    from shop import backups
    with app.app_context():
        backups.record(False, 'Backup failed while saving the database.')
    page = login('admin', 'adminpass').get('/admin/dashboard').get_data(as_text=True)
    banner = page.split('class="setup-alert backup-alert')[1].split('</details>')[0]
    assert 'Backup problem</strong>' not in banner and 'the last backup failed' in banner
    assert 'Your developer fixes this' in banner and 'backup.log' in banner.split('<details')[1]
    c = db()
    c.execute("INSERT INTO users (username, email, password_hash, is_admin, confirmed, role) "
              "VALUES ('mary', 'm@example.com', ?, 1, 1, 'manager')", (generate_password_hash('marypass12345'),))
    c.commit()
    page = login('mary', 'marypass12345').get('/admin/dashboard').get_data(as_text=True)
    assert 'backup-alert' not in page


def test_settings_page_keeps_server_words_for_the_developer(app, login):
    app.config['MPESA_ENABLED'] = False
    page = login('admin', 'adminpass').get('/admin/settings').get_data(as_text=True)
    before = page.split('Details for your developer')[0]
    assert 'MPESA_CONSUMER_KEY' not in before and '.env' not in before
    assert 'MPESA_CONSUMER_KEY' in page


def test_editing_a_promo_code_puts_the_form_first(login, db):
    admin = login('admin', 'adminpass')
    admin.post('/admin/promo-codes', data={'code': 'SAVE100', 'kind': 'amount', 'value': '100', 'per_customer': '1',
                                           'is_active': 'y'})
    cid = db().execute("SELECT id FROM promo_codes WHERE code='SAVE100'").fetchone()[0]
    page = admin.get('/admin/promo-codes').get_data(as_text=True)
    assert page.index('Your codes') < page.index('id="code-form"')                  # adding: list first
    page = admin.get(f'/admin/promo-codes/{cid}/edit').get_data(as_text=True)
    assert page.index('id="code-form"') < page.index('Your codes')                  # editing: form at the top
    assert 'Edit: SAVE100' in page


def test_new_code_and_delivery_forms_are_as_wide_as_their_lists(login):
    admin = login('admin', 'adminpass')
    assert 'id="code-form" style=' not in admin.get('/admin/promo-codes').get_data(as_text=True)
    assert 'id="zone-form" style=' not in admin.get('/admin/delivery').get_data(as_text=True)


def test_admin_phone_menu_has_a_close_button_and_the_sound_button_a_label(login):
    page = login('admin', 'adminpass').get('/admin/dashboard').get_data(as_text=True)
    assert 'id="sidebarClose"' in page and 'aria-label="Close the menu"' in page
    sound = page.split('id="orderSound"')[1].split('</button>')[0]
    assert '<span class="d-md-none">Sound</span>' in sound


def test_status_pill_in_a_heading_is_centred(app):
    import os
    css = open(os.path.join(app.root_path, '..', 'static', 'css', 'admin.css')).read()
    assert '.dash-head-actions .status-badge{display:inline-flex;align-items:center' in css


def test_readable_colours_and_bigger_tap_targets(app):
    import os
    css = open(os.path.join(app.root_path, '..', 'static', 'css', 'theme.css')).read()
    assert '.btn-whatsapp{background:#0f7a40' in css and 'background:#25d366' not in css   # white text readable
    assert '.product-card-category{' in css and 'color:var(--sky)}' not in css.split('.product-card-category{')[1][:200]
    dot = css.split('.promo-dot{')[1].split('}')[0]                      # a finger-sized button; the small dot is drawn inside
    assert 'min-width:24px' in dot and 'height:24px' in dot
    assert '.footer-links a,.footer-contact a{display:inline-block;padding:.3rem 0}' in css
