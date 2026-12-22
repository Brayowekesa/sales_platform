"""Product search with the words customers really type: plurals, any order, joined or apart, other names, typos."""
import re

import pytest

from shop.db import get_db_connection
from shop.search import find, top_misses


def add(db, name, category='Electronics', stock=5, price=1000, description=''):
    c = db()
    c.execute('INSERT INTO products (name, description, category, stock, price) VALUES (?, ?, ?, ?, ?)', (name, description, category, stock, price))
    c.commit()
    return c.execute('SELECT MAX(id) FROM products').fetchone()[0]


def names(app, query, **kw):
    with app.app_context(), get_db_connection() as conn:
        found = find(conn, query, 20, **kw)
    return [r['name'] for r in found.rows], found


def page(app, query, **args):
    return app.test_client().get('/search', query_string={'query': query, **args}).data.decode()


@pytest.mark.parametrize('query, product', [
    ('kettles', 'Electric Kettle'), ('kettle electric', 'Electric Kettle'), ('Kettle, ELECTRIC!', 'Electric Kettle'),
    ('cheap kettle', 'Electric Kettle'), ('t shirt', 'Cotton T-Shirt'), ('tshirt', 'Cotton T-Shirt'), ('T-Shirts', 'Cotton T-Shirt'),
    ('tee', 'Cotton T-Shirt'), ('shirt cotton', 'Cotton T-Shirt'), ('smart phone', 'Smartphone X2'), ('smartphone 128 gb', 'Smartphone X2'),
    ('head phones', 'Wireless Headphones'), ('earphones', 'Wireless Headphones'), ('sneakers', 'Running Shoes'),
    ('blender 600w', 'Blender Pro'), ('blenders for home and kitchen', 'Blender Pro')])
def test_finds_what_customers_mean(app, query, product):
    rows, found = names(app, query)
    assert rows == [product] and not found.partial and not found.corrected


@pytest.mark.parametrize('typed, product', [('kettel', 'Electric Kettle'), ('ketle', 'Electric Kettle'), ('headphnes', 'Wireless Headphones'),
                                            ('electrik kettle', 'Electric Kettle'), ('blendar', 'Blender Pro')])
def test_typos_find_the_product_and_say_so(app, typed, product):
    rows, found = names(app, typed)
    assert product in rows and found.corrected
    assert f'Showing results for <strong>{found.corrected}</strong>' in page(app, typed)


def test_best_match_first_and_no_accidental_matches(app, db):
    add(db, 'Phone Holder')
    add(db, 'Open Shelf', 'Home & Kitchen', description='A women document holder.')
    assert names(app, 'phone')[0] == ['Phone Holder', 'Smartphone X2', 'Wireless Headphones']
    for short in ('men', 'pen'):
        assert names(app, short)[0] == []                     # not "women", "open" or "document"
    add(db, "Men's Belt", 'Fashion & Wear')
    assert names(app, 'mens belt')[0] == names(app, "men's belts")[0] == ["Men's Belt"]


def test_sizes_and_colours_are_searched(app, db):
    pid = add(db, 'Rubber Slippers', 'Fashion & Wear')
    c = db()
    c.execute("INSERT INTO product_variants (product_id, size, colour, stock) VALUES (?, '42', 'Maroon', 3)", (pid,))
    c.execute("INSERT INTO product_variants (product_id, size, colour, stock, is_active) VALUES (?, '43', 'Purple', 3, 0)", (pid,))
    c.commit()
    assert names(app, 'maroon slippers 42')[0] == ['Rubber Slippers']
    assert names(app, 'purple slippers')[1].partial           # that colour is no longer offered


def test_close_matches_are_labelled_and_the_owner_still_hears_about_it(app):
    html = page(app, 'samsung kettle')
    assert 'Nothing matches all of those words. These are close:' in html and 'Electric Kettle' in html
    page(app, '%%%')                                          # not a product anybody looked for
    with app.app_context(), get_db_connection() as conn:
        assert top_misses(conn, '2000-01-01', '2999-12-31') == [{'term': 'samsung kettle', 'searches': 1}]


def test_sort_pages_and_page_past_the_end(app):
    low, high = (names(app, 'notebook', sort=s)[1].rows for s in ('price_low', 'price_high'))
    assert low[0]['price'] < low[-1]['price'] and high[0]['price'] == low[-1]['price']
    with app.app_context(), get_db_connection() as conn:
        pages = [[r['id'] for r in find(conn, 'notebook', 5, n).rows] for n in (1, 2, 3)]
        assert [len(p) for p in pages] == [5, 5, 2] and len(set(sum(pages, []))) == 12
        assert find(conn, 'notebook', 5, 99).page == 3
    html = page(app, 'notebook', page=99, sort='price_low')
    assert 'Notebook A5' in html and re.search(r'value="price_low" selected', html)


def test_search_can_be_changed_on_the_results_page(app):
    html = page(app, 'kettle').split('class="page-heading"')[1]
    assert 'type="search" name="query" value="kettle"' in html


@pytest.mark.parametrize('query', ['\x00', 'kettle\x00', '%', '_', "'", '’', '\\', '"', '🙂', '-', 'x' * 5000, 'a b c d e f g h i j k l', 'the'])
def test_odd_text_never_breaks_the_page(app, query):
    assert app.test_client().get('/search', query_string={'query': query}).status_code == 200


def test_looking_for_a_technician_leads_to_services(app, db):
    c = db()
    row = c.execute("SELECT id, name, slug FROM services WHERE lower(name) LIKE '%repair%' ORDER BY id").fetchone()
    c.execute('UPDATE services SET is_active = 1 WHERE id = ?', (row[0],)); c.commit()
    assert f'/services/{row[2]}/book' in page(app, 'repair')
    assert 'Need a technician?' not in page(app, 'kettle')
