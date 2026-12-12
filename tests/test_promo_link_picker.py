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
