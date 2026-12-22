"""What the customer reads after ordering: emails, texts, cancelling, buying again and the receipt."""
from shop.extensions import mail
from shop.payments import mpesa_callback_signature
from tests import test_pay_again as PA

prompts = PA.prompts
COD = 'Cash on Delivery'


def last_order(db, what='id'):
    return db().execute(f'SELECT {what} FROM orders ORDER BY id DESC').fetchone()[0]


def to_jane(messages):
    return [m for m in messages if m.recipients == ['Jane@Example.com']]


def place(client, details, product=5, **more):
    client.post(f'/cart/add/{product}', data={'quantity': 1})
    return client.post('/checkout', data={**details, 'payment_method': COD, **more})


def test_gift_email_greets_the_buyer_not_the_receiver(login, db, checkout_details):
    jane = login('jane', 'janepass')
    with mail.record_messages() as sent:
        place(jane, {**checkout_details, 'contact_name': 'Jane Wanjiru'}, is_gift='y', recipient_name='Mama Achieng', recipient_phone='0722000111')
    m = to_jane(sent)[0]
    for body in (m.body, m.html):
        assert 'Hi Jane Wanjiru,' in body and 'Hi Mama' not in body
        assert 'Mama Achieng, 0722000111' in body
        assert "We'll text" not in body and 'tracking link you can send to Mama' in body.replace('&#39;', "'")     # texts are off


def test_cancelled_email_says_where_the_money_is(login, db, checkout_details):
    jane, admin = login('jane', 'janepass'), login('admin', 'adminpass')
    place(jane, checkout_details)
    with mail.record_messages() as sent:
        page = jane.post(f'/orders/{last_order(db)}/cancel', data={'reason': 'changed_mind'}, follow_redirects=True).get_data(as_text=True)
    assert "You haven't paid anything for it, so there is nothing to refund." in to_jane(sent)[0].body
    assert 'If you paid' not in to_jane(sent)[0].body and 'Changed my mind' not in to_jane(sent)[0].body
    assert 'Nothing was paid, so there is nothing to refund.' in page and 'M-Pesa prompt' not in page

    admin.post('/admin/wallets/2', data={'action': 'topup', 'amount': '5000', 'reference': 'TOPUP0001'})
    place(jane, checkout_details, use_wallet='1')
    with mail.record_messages() as sent:
        page = jane.post(f'/orders/{last_order(db)}/cancel', follow_redirects=True).get_data(as_text=True)
    assert 'KSh 2,199 is back in your wallet.' in to_jane(sent)[0].body
    assert 'Nothing was paid' not in page


def test_refund_emails_follow_the_money(login, db, checkout_details):
    jane, admin = login('jane', 'janepass'), login('admin', 'adminpass')
    place(jane, checkout_details)
    oid = last_order(db)
    c = db()
    c.execute("UPDATE orders SET status='Paid', payment_status='paid', amount_paid=total_amount WHERE id=?", (oid,))
    c.commit()
    with mail.record_messages() as sent:
        admin.post(f'/admin/orders/update_status/{oid}', data={'status': 'Cancelled'})
        admin.post(f'/admin/orders/{oid}/refund', data={'amount': '1000', 'method': 'mpesa', 'reference': 'SLK4H7X2PQ'})
        admin.post(f'/admin/orders/{oid}/refund', data={'amount': '1199', 'method': 'mpesa', 'reference': 'SLK4H7X2PR'})
    owed, part, done = to_jane(sent)
    assert 'We owe you KSh 2,199 and will send it back shortly.' in owed.body and 'cancelled' in owed.subject
    assert 'refund was sent' in part.subject and 'We have sent back KSh 1,000. We still owe you KSh 1,199' in part.body
    assert 'We have sent back KSh 2,199.' in done.body and 'owe' not in done.body
    receipt = jane.get(f'/orders/{oid}/receipt').get_data(as_text=True)
    assert 'Sent back to you' in receipt and 'We still owe you' not in receipt


def test_failed_mpesa_email_says_the_order_can_still_be_paid(app, login, db, prompts):
    jane, oid = PA.order_with_code(login, db)
    body = {'Body': {'stkCallback': {'CheckoutRequestID': last_order(db, 'transaction_id'), 'ResultCode': 1032,
                                     'ResultDesc': 'Request cancelled by user'}}}
    with app.app_context():
        sig = mpesa_callback_signature(oid)
    with mail.record_messages() as sent:
        app.test_client().post(f'/mpesa_callback?order_id={oid}&sig={sig}', json=body)
    text = to_jane(sent)[0].body
    assert 'nothing was paid' in text and 'We kept your order at the same prices: open it to pay again.' in text
    assert 'was cancelled' not in text and 'Request cancelled by user' not in text


def test_cancelling_while_a_prompt_is_out_says_to_ignore_it(login, db, prompts):
    jane, oid = PA.order_with_code(login, db)
    assert b'ignore it' in jane.post(f'/orders/{oid}/cancel', follow_redirects=True).data


def test_buy_again_is_honest_about_what_it_did(login, db, checkout_details):
    jane = login('jane', 'janepass')
    place(jane, checkout_details, product=6)                        # blender: 2 in stock, 1 left now
    oid = last_order(db)
    assert b'Added 1 item' in jane.post(f'/orders/{oid}/buy-again', follow_redirects=True).data
    r = jane.post(f'/orders/{oid}/buy-again', follow_redirects=True).data
    assert b'All we have of Blender Pro is already in your cart' in r and b'none of these items' not in r

    c = db()
    c.execute('DELETE FROM carts')
    c.execute("UPDATE products SET status='archived' WHERE id=6")
    c.commit()
    assert b'none of these items are available' in jane.post(f'/orders/{oid}/buy-again', follow_redirects=True).data
    assert db().execute('SELECT COUNT(*) FROM carts').fetchone()[0] == 0


def test_pickup_orders_say_pay_when_you_collect(login, checkout_details, db):
    jane = login('jane', 'janepass')
    page = place(jane, checkout_details, product=7).headers['Location']
    page = jane.get(page).get_data(as_text=True)
    assert 'pay when you collect it' in page and 'pay when it arrives' not in page
