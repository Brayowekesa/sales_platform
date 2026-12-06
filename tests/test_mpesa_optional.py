"""Without real Daraja details (no till yet) checkout offers Cash on Delivery only."""
import pytest


def zone_id(db, name):
    return str(db().execute('SELECT id FROM delivery_zones WHERE name=?', (name,)).fetchone()[0])


@pytest.mark.parametrize('change', [
    {'MPESA_CONSUMER_KEY': 'your_consumer_key'},                          # placeholder from .env.example
    {'MPESA_PASSKEY': ''},
    {'MPESA_CALLBACK_URL': 'https://yourdomain.com/mpesa_callback'},
    {'MPESA_CALLBACK_URL': 'http://127.0.0.1:5000/mpesa_callback'},       # not public https
    {'MPESA_ENABLED': False},                                              # switched off on purpose
])
def test_mpesa_hidden_until_set_up(app, login, db, change):
    app.config.update(change)
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    page = jane.get('/checkout').data.decode()
    assert 'Lipa na M-Pesa' not in page and 'id="mpesa-details"' not in page
    assert 'value="Cash on Delivery" required checked' in page or 'value="Cash on Delivery" required  checked' in page
    # a hand-made request for M-Pesa is refused, nothing is ordered
    r = jane.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
                                     'shipping_address': 'Moi Ave', 'payment_method': 'Lipa na M-Pesa'})
    assert b'not available yet' in r.data
    assert db().execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0
    # cash on delivery still works
    jane.post('/checkout', data={'contact_name': 'Jane', 'contact_phone': '0712345678', 'delivery_zone': zone_id(db, 'Nairobi CBD'),
                                 'shipping_address': 'Moi Ave', 'payment_method': 'Cash on Delivery'})
    assert db().execute('SELECT payment_method FROM orders').fetchone()[0] == 'Cash on Delivery'


def test_mpesa_shown_when_set_up(app, login):
    jane = login('jane', 'janepass')
    jane.post('/cart/add/3', data={'quantity': 1})
    page = jane.get('/checkout').data.decode()
    assert 'Lipa na M-Pesa' in page and 'id="mpesa-details"' in page
