"""Promotion form: pick the banner's link (category, product, Pamoja deal) from a list."""
import json
import re


def options(html):
    return dict((v, label) for v, label in re.findall(r'<option value="([^"]*)"[^>]*>([^<]*)</option>', html))


def test_form_lists_pages_categories_products_and_open_deals(app, login, db):
    c = db()
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (5, 'Kettle deal', ?, 2, '2099-01-01 00:00:00')",
              (json.dumps([[1, 2000], [2, 1800]]),))
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (1, 'Old deal', ?, 2, '2000-01-01 00:00:00')",
              (json.dumps([[1, 2000], [2, 1800]]),))
    c.commit()
    html = login('admin', 'adminpass').get('/admin/promotions/add').data.decode()
    opts = options(html)
    assert opts[''].startswith('Nothing')
    assert opts['/?category=Electronics'] == 'Electronics'
    assert opts['/?category=Fashion+%26+Wear'] == 'Fashion &amp; Wear'
    assert opts['/product/1'] == 'Wireless Headphones · KSh 4,999'
    assert opts['/product/4'].endswith('sold out')                     # Running Shoes, stock 0
    assert 'Kettle deal' in opts.values() and 'Old deal' not in opts.values()   # only open deals
    assert opts['/deals'] == 'All Pamoja deals' and '__other' in opts
    assert 'js/promo_link.js' in html


def test_picked_link_is_saved_and_shown_selected_when_editing(app, login, db):
    adm = login('admin', 'adminpass')
    r = adm.post('/admin/promotions/add', data={'title': 'Headphones week', 'target_url': '/product/1',
                                                'display_order': 0, 'is_active': 'y'})
    assert r.status_code == 302
    pid, url = db().execute("SELECT id, target_url FROM promotions WHERE title = 'Headphones week'").fetchone()
    assert url == '/product/1'
    html = adm.get(f'/admin/promotions/edit/{pid}').data.decode()
    assert re.search(r'<option value="/product/1"\s+selected>', html)


def test_typed_link_still_works_and_shows_as_other(app, login, db):
    adm = login('admin', 'adminpass')
    adm.post('/admin/promotions/add', data={'title': 'Search sale', 'target_url': '/search?query=kettle', 'display_order': 0})
    pid = db().execute("SELECT id FROM promotions WHERE title = 'Search sale'").fetchone()[0]
    html = adm.get(f'/admin/promotions/edit/{pid}').data.decode()
    assert re.search(r'<option value="__other"\s+selected>', html) and 'value="/search?query=kettle"' in html
    r = adm.post('/admin/promotions/add', data={'title': 'Bad', 'target_url': 'category=Electronics', 'display_order': 0})
    assert 'Use a link that starts with /' in r.data.decode()                 # the check is unchanged


def _home_tile(client, title):
    html = client.get('/').data.decode()
    tile = re.search(r'<a class="promo-tile"[^>]*' + re.escape(title) + r'.*?</a>', html, re.S)
    assert tile, 'banner not on the home page'
    return tile.group(0)


def test_banner_without_image_uses_linked_product_photo(app, db):
    c = db()
    c.execute("UPDATE products SET image = 'images/og-default.png' WHERE id = 1")
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (1, 'Pamoja headphones', ?, 2, '2099-01-01 00:00:00')",
              (json.dumps([[1, 2000], [2, 1800]]),))
    deal_id = c.execute("SELECT id FROM group_deals WHERE title = 'Pamoja headphones'").fetchone()[0]
    c.execute("INSERT INTO promotions (title, target_url, display_order, is_active) VALUES ('Product banner', '/product/1', 0, 1)")
    c.execute("INSERT INTO promotions (title, target_url, display_order, is_active) VALUES ('Deal banner', ?, 1, 1)", (f'/deals/{deal_id}',))
    c.execute("INSERT INTO promotions (title, target_url, display_order, is_active) VALUES ('Category banner', '/?category=Electronics', 2, 1)")
    c.commit()
    for title in ('Product banner', 'Deal banner'):
        tile = _home_tile(app.test_client(), title)
        assert 'is-product' in tile and 'og-default' in tile and 'fa-tags' not in tile
    tile = _home_tile(app.test_client(), 'Category banner')                 # nothing to borrow: still the plain tile
    assert 'is-plain' in tile and 'fa-tags' in tile


def test_uploaded_banner_image_wins_and_missing_product_is_ignored(app, db):
    c = db()
    c.execute("UPDATE products SET image = 'images/og-default.png' WHERE id = 1")
    c.execute("INSERT INTO promotions (title, target_url, image_path, display_order, is_active) VALUES ('Own picture', '/product/1', 'images/logo_light.png', 0, 1)")
    c.execute("INSERT INTO promotions (title, target_url, display_order, is_active) VALUES ('Gone product', '/product/99999', 1, 1)")
    c.commit()
    tile = _home_tile(app.test_client(), 'Own picture')
    assert 'logo_light' in tile and 'is-product' not in tile
    tile = _home_tile(app.test_client(), 'Gone product')
    assert 'is-plain' in tile
