"""The list under the search box while a customer types."""
import re

import pytest

from tests.test_search import add


def suggest(app, query, client=None):
    r = (client or app.test_client()).get('/search/suggest', query_string={'query': query}, headers={'User-Agent': 'Mozilla/5.0 (Android)'})
    assert r.status_code == 200 and r.mimetype == 'application/json'
    return r.get_json(), r


def rows(html):
    return [' '.join(re.sub(r'<[^>]+>', ' ', r).split()) for r in re.findall(r'<a role="option".*?</a>', html, re.S)]


@pytest.mark.parametrize('typed', ['ke', 'kett', 'electric ket', 'KETTLE', ' kettle  '])
def test_half_typed_words_find_the_product(app, typed):
    answer, _ = suggest(app, typed)
    assert any(r.startswith('Electric Kettle') and 'KSh' in r for r in rows(answer['html'])) and answer['count'] >= 1


@pytest.mark.parametrize('typed, product', [('pho', 'Smartphone X2'), ('ph', 'Smartphone X2'), ('snea', 'Running Shoes'), ('sneaker', 'Running Shoes')])
def test_the_start_of_another_name_is_enough(app, typed, product):
    assert any(r.startswith(product) for r in rows(suggest(app, typed)[0]['html']))


def test_see_all_leads_to_the_same_products(app, db):
    for i in range(8):
        add(db, f'Smartphone Z{i}')
    answer, _ = suggest(app, 'pho')
    link = re.search(r'suggest-all" href="([^"]+)"', answer['html']).group(1)
    total = re.search(r'See all (\d+) products', answer['html']).group(1)
    assert f'{total} products' in app.test_client().get(link.replace('&amp;', '&')).data.decode()


def test_nothing_for_one_letter_or_no_match(app):
    for typed in ('', 'k', '  k ', '%%', 'zzzqqqxxx', '\x00'):
        answer, _ = suggest(app, typed)
        assert answer['count'] == 0 and rows(answer['html']) == [], typed


def test_a_few_products_then_a_link_to_all(app):
    answer, _ = suggest(app, 'notebook')
    got = rows(answer['html'])
    assert answer['count'] == 6 and len(got) == 7 and got[-1] == 'See all 12 products'
    assert '/search?query=notebook' in answer['html']


def test_typos_and_close_matches_say_so(app):
    assert 'Showing <strong>kettle</strong>' in suggest(app, 'kettel')[0]['html']
    assert 'No exact match. These are close:' in suggest(app, 'samsung kettle')[0]['html']


def test_categories_and_services_are_offered(app, db):
    add(db, 'Frying Pan', 'Home & Kitchen')
    assert 'Home & Kitchen Category' in [r.replace('&amp;', '&') for r in rows(suggest(app, 'kitch')[0]['html'])]
    c = db()
    c.execute("UPDATE services SET is_active = 1")
    c.commit()
    add(db, 'Vitron TV 32')
    got = rows(suggest(app, 'tv repair')[0]['html'])
    assert got and all('Book a technician' in r for r in got)


def test_hidden_products_never_show_and_names_are_escaped(app, db):
    draft = add(db, 'Secret Gadget')
    c = db()
    c.execute("UPDATE products SET status = 'draft' WHERE id = ?", (draft,))
    c.commit()
    assert suggest(app, 'secret gadget')[0]['count'] == 0
    add(db, '<img src=x onerror=alert(1)> Lamp', stock=0)
    html = suggest(app, 'lamp')[0]['html']
    assert '<img src=x' not in html and '&lt;img src=x' in html and 'Sold out' in html


def test_typing_is_not_counted_as_searching(app, db, login):
    before = [db().execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('search_misses', 'activity_logs', 'page_views')]
    for typed in ('samsu', 'samsung kettle', 'nothinglikeit'):
        _, r = suggest(app, typed)
        assert 'noindex' in r.headers['X-Robots-Tag'] and 'private' in r.headers['Cache-Control']
    assert [db().execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('search_misses', 'activity_logs', 'page_views')] == before


def test_every_page_has_the_script(app):
    for path in ('/', '/search', '/search?query=kettle', '/nothing-here'):
        assert 'js/search.js' in app.test_client().get(path).data.decode(), path
