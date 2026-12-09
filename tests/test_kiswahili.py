"""English / Kiswahili: choosing the language, what is translated, safe redirects and complete catalogs."""
import json
import os
import re
import string

from shop import i18n

import pytest


@pytest.fixture
def client(app):
    return app.test_client()


def test_switch_to_kiswahili_and_back(client):
    page = client.get('/').data.decode()
    assert '<html lang="en">' in page and 'Kiswahili' in page
    r = client.get('/lang/sw?next=/cart')
    assert r.status_code == 302 and r.headers['Location'].endswith('/cart')
    page = client.get('/').data.decode()
    assert '<html lang="sw">' in page and 'Kikapu' in page and 'Wasiliana nasi' in page
    client.get('/lang/en?next=/')
    assert '<html lang="en">' in client.get('/').data.decode()


def test_language_link_never_sends_you_to_another_site(client):
    for bad in ('https://evil.example/', '//evil.example/x', '/\\evil.example', 'javascript:alert(1)'):
        r = client.get('/lang/sw', query_string={'next': bad})
        assert r.status_code == 302 and 'evil' not in r.headers['Location'] and 'javascript' not in r.headers['Location']
    assert client.get('/lang/xx?next=/').status_code == 302          # unknown language: English


def test_browser_that_prefers_swahili(client):
    assert '<html lang="sw">' in client.get('/', headers={'Accept-Language': 'sw-KE,sw;q=0.9,en;q=0.8'}).data.decode()
    assert '<html lang="en">' in client.get('/', headers={'Accept-Language': 'en-GB,en;q=0.9,sw;q=0.5'}).data.decode()


def test_admin_stays_in_english(login):
    admin = login('admin', 'adminpass')
    admin.get('/lang/sw')
    page = admin.get('/admin/orders').data.decode()
    assert 'Orders' in page and 'Oda zangu' not in page


def test_missing_or_broken_translation_falls_back_to_english(app):
    with app.test_request_context():
        from flask import g
        g.lang = 'sw'
        app.extensions['i18n']['sw']['Broken {n}'] = 'Imevunjika {x}'
        assert i18n.t('Not translated at all') == 'Not translated at all'
        assert i18n.t('Broken {n}', n=2) == 'Broken 2'
        assert i18n.tn(1, '{n} item', '{n} items') == 'bidhaa 1'


def test_catalogs_are_valid_and_keep_the_same_blanks():
    """Every translation must keep the {placeholders} of its English text and contain no HTML."""
    folder = i18n.FOLDER
    for name in os.listdir(os.path.join(folder, 'sw')):
        with open(os.path.join(folder, 'sw', name), encoding='utf-8') as f:
            data = json.load(f)
        for en, sw in data.items():
            if en.startswith('_') or not sw:
                continue
            fields = lambda s: sorted(f for _, f, _, _ in string.Formatter().parse(s) if f)
            assert fields(en) == fields(sw), (name, en, sw)
            assert not re.search(r'<[a-z/]', sw), (name, en)


def test_every_template_text_marked_for_kiswahili_is_translated():
    """Text inside t('...') in the shop templates should have a Kiswahili translation."""
    catalog = i18n.load_catalogs()['sw']
    root = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'templates')
    missing = []
    for dirpath, _, files in os.walk(root):
        if os.sep + 'admin' in dirpath or os.sep + 'emails' in dirpath or os.sep + 'print' in dirpath:
            continue
        for fn in files:
            text = open(os.path.join(dirpath, fn), encoding='utf-8').read()
            for m in re.finditer(r"\bt\(\s*'((?:[^'\\]|\\.)*)'", text) or []:
                key = m.group(1).replace("\\'", "'")
                if key not in catalog:
                    missing.append(f'{fn}: {key}')
            for m in re.finditer(r"\btn\([^,]+,\s*'((?:[^'\\]|\\.)*)',\s*'((?:[^'\\]|\\.)*)'", text):
                for key in m.groups():
                    if key.replace("\\'", "'") not in catalog:
                        missing.append(f'{fn}: {key}')
    assert not missing, 'Not translated yet:\n' + '\n'.join(sorted(set(missing)))


def test_sign_in_pages_in_kiswahili_with_language_switch(client):
    """Sign-in pages have no menu or footer, so they carry their own English | Kiswahili switch."""
    client.get('/lang/sw')
    login = client.get('/login').data.decode()
    assert '<html lang="sw">' in login
    assert 'Ingia kwenye akaunti yako' in login and 'Umesahau nenosiri?' in login and 'Rudi dukani' in login
    assert 'Jina la mtumiaji au barua pepe' in login and 'value="Ingia"' in login
    assert 'class="auth-lang' in login and '<strong lang="sw">Kiswahili</strong>' in login
    assert '/lang/en?next=/login' in login
    register = client.get('/register').data.decode()
    assert 'Fungua akaunti' in register and 'Angalau herufi 8.' in register and 'Thibitisha nenosiri' in register
    assert '<strong lang="sw">Kiswahili</strong>' in register and '/lang/en?next=/register' in register
    client.get('/lang/en')
    login = client.get('/login').data.decode()
    assert 'Log in to your account' in login and '<strong lang="en">English</strong>' in login and '/lang/sw?next=/login' in login


def test_cart_and_checkout_in_kiswahili(login):
    jane = login('jane', 'janepass')
    jane.get('/lang/sw')
    jane.post('/cart/add/1', data={'quantity': 1})
    cart = jane.get('/cart').data.decode()
    assert 'Kikapu chako' in cart and 'Endelea kulipa' in cart and 'Jumla ndogo' in cart
    assert 'Proceed to checkout' not in cart
    checkout = jane.get('/checkout').data.decode()
    assert 'Muhtasari wa oda' in checkout and 'Weka oda' in checkout and 'Lipa ukipokea' in checkout
    assert 'Jina kamili' in checkout and 'Ungependa kupata oda yako vipi?' in checkout
    assert 'Place order' not in checkout
