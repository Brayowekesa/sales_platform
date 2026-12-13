"""Phone layout: sticky bars that step aside, a cart row that fits a 320 px screen, the right keyboards."""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(path):
    with open(os.path.join(ROOT, path), encoding='utf-8') as f:
        return f.read()


def test_buy_bars_watch_the_button_they_repeat(app, login):
    page = app.test_client().get('/product/1').data.decode()
    assert 'data-watch="#add-to-cart-form"' in page and 'id="add-to-cart-form"' in page
    jane = login('jane', 'janepass')
    jane.post('/cart/add/1', data={'quantity': 1})
    cart = jane.get('/cart').data.decode()
    assert 'data-watch="#cart-checkout"' in cart and 'id="cart-checkout"' in cart
    js, css = read('static/js/main.js'), read('static/css/theme.css')
    assert ".buy-bar[data-watch]" in js and 'IntersectionObserver' in js
    assert '.buy-bar.is-away{' in css


def test_cart_update_button_only_hidden_when_javascript_saves_typed_numbers(app):
    page = app.test_client().get('/').data.decode()
    head = page.split('</head>')[0]
    assert "document.documentElement.classList.add('js')" in head     # set before the page is drawn
    css, js = read('static/css/theme.css'), read('static/js/main.js')
    assert '.js .qty-update{display:none}' in css and '.cart-controls{flex-wrap:wrap' in css
    assert ".cart-qty input[name=quantity]" in js


def test_reset_password_email_gets_the_email_keyboard(app):
    page = app.test_client().get('/reset_password').data.decode()
    assert 'inputmode="email"' in page and 'autocomplete="email"' in page
