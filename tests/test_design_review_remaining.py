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
