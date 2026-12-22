"""A Pamoja deal while online M-Pesa is off: only the wallet can pay, and the checkout says exactly what to do."""
import pytest

from tests import test_deals as D

deal, fake_mpesa = D.deal, D.fake_mpesa


@pytest.fixture
def amos(app, login, deal):
    app.config['MPESA_CONSUMER_KEY'] = ''
    client = login('amos', 'pass1234')
    client.post(f'/deals/{deal}/join', data={'quantity': 1})                          # KSh 2,000, collected for free
    return client


def give(db, amount):
    c = db()
    c.execute("INSERT INTO wallet_entries (user_id, amount, kind, note) SELECT id, ?, 'topup', 'test' FROM users WHERE username = 'amos'", (amount,))
    c.commit()


def place(client, details, **extra):
    return client.post('/checkout', data={**details, **extra}, follow_redirects=True).get_data(as_text=True).replace('&#34;', '"')


def test_an_empty_or_short_wallet_says_how_much_to_add(amos, db, checkout_details):
    page = amos.get('/checkout').get_data(as_text=True)
    assert 'Your wallet is empty.' in page and 'Add money first' in page and 'Pay when your order arrives' not in page
    assert 'Your wallet has KSh 0 and this order costs KSh 2,000: add KSh 2,000' in place(amos, checkout_details)
    give(db, 1500)
    for extra in ({}, {'use_wallet': '1'}, {'payment_method': 'Cash on Delivery'}):
        page = place(amos, checkout_details, **extra)
        assert 'add KSh 500 to your wallet first' in page and 'choose how you will pay' not in page
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0


def test_enough_in_the_wallet_says_tick_it_and_then_it_works(amos, db, checkout_details):
    give(db, 5000)
    assert 'Tick <strong>Pay from my wallet</strong>' in amos.get('/checkout').get_data(as_text=True)
    assert 'Tick "Pay from my wallet" and press Place order again' in place(amos, checkout_details)
    place(amos, checkout_details, use_wallet='1')
    assert db().execute('SELECT payment_method, status FROM orders').fetchall() == [('Wallet', 'Paid')]


def test_other_carts_and_mpesa_shops_are_as_before(app, login, deal, checkout_details):
    client = login('amos', 'pass1234')
    client.post(f'/deals/{deal}/join', data={'quantity': 1})
    page = client.get('/checkout').get_data(as_text=True)
    assert 'value="Lipa na M-Pesa"' in page and 'deal-wallet-help' not in page
    assert 'choose how you will pay' in place(client, checkout_details)


def test_a_normal_cart_still_says_when_to_pay(app, login):
    app.config['MPESA_CONSUMER_KEY'] = ''
    jane = login('jane', 'janepass')
    jane.post('/cart/add/5', data={'quantity': 1})
    page = jane.get('/checkout').get_data(as_text=True)
    assert 'Pay when your order arrives' in page and 'deal-wallet-help' not in page
