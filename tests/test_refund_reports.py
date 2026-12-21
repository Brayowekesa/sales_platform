"""Refunds on returns come off "money received" and the product numbers (dashboard, sales over time, sales by product)."""
import pytest

from test_returns import ask, delivered_order


@pytest.fixture(autouse=True)
def private_folder(app, tmp_path):
    app.config['PROOF_FOLDER'] = str(tmp_path)


def refund(login, db, checkout_details, amount):
    jane, oid = delivered_order(login, db, checkout_details, product=1, qty=2)     # 2 x KSh 4,999
    ask(jane, db, oid, qty=1)
    rid = db().execute('SELECT MAX(id) FROM return_requests').fetchone()[0]
    admin = login('admin', 'adminpass')
    admin.post(f'/admin/returns/{rid}', data={'status': 'approved', 'note': 'ok'})
    admin.post(f'/admin/returns/{rid}', data={'status': 'refunded', 'refund_amount': str(amount), 'refund_ref': 'CASH-0412'})
    return admin, oid


def test_refund_comes_off_sales_and_product_numbers(app, login, db, checkout_details):
    admin, oid = refund(login, db, checkout_details, 4999)
    page = admin.get('/admin/reports/sales-over-time').data.decode()
    received = page[page.index('Money received'):]
    assert '<span class="kpi-value">KSh 4,999</span>' in received[:400] and 'after KSh 4,999 refunded' in received[:600]
    placed = page[page.index('Orders placed'):]
    assert '<span class="kpi-value">KSh 9,998</span>' in placed[:400]           # the order itself still counts as placed
    page = admin.get('/admin/reports/sales-by-product').data.decode()
    assert '1 returned' in page
    row = page[page.index('Wireless Headphones'):]
    assert 'KSh 4,999' in row[:1500]
    page = admin.get('/admin/dashboard').data.decode()
    tile = page[page.index('Money received today'):]
    assert '<span class="kpi-value">KSh 4,999</span>' in tile[:400]


def test_whole_order_marked_refunded_is_not_counted_twice(app, login, db, checkout_details):
    admin, oid = refund(login, db, checkout_details, 4999)
    c = db(); c.execute("UPDATE orders SET status = 'Refunded' WHERE id = ?", (oid,)); c.commit()
    page = admin.get('/admin/reports/sales-over-time').data.decode()
    placed = page[page.index('Orders placed'):]
    assert '<span class="kpi-value">KSh 0</span>' in placed[:400]               # a refunded order isn't placed
    received = page[page.index('Money received'):]
    assert '<span class="kpi-value">KSh 4,999</span>' in received[:400]         # 9,998 came in, 4,999 went back, once
