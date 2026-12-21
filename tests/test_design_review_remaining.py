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
