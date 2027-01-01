"""The items of an order are always listed as they were bought. PostgreSQL gives rows in any order unless asked: after a
price change (a Pamoja deal closing) or a move to a new server they used to jump around."""
import ast
import html
import pathlib
import re

import pytest

from shop.delivery import rider_token
from shop.extensions import mail
from shop.gifts import gift_token


@pytest.fixture
def order(app, login, db, checkout_details):
    """(jane's client, order id, product names as bought): a gift of four products whose rows were shuffled afterwards."""
    jane = login('jane', 'janepass')
    c = db()
    ids = [r[0] for r in c.execute('SELECT id FROM products WHERE stock > 2 AND COALESCE(has_variants, 0) = 0 ORDER BY id LIMIT 4').fetchall()]
    for n, pid in enumerate(ids):          # names that can't be confused with anything else on the page
        c.execute('UPDATE products SET name = ? WHERE id = ?', (f'Thing-{"DBAC"[n]}', pid))
    c.commit()
    for pid in (ids[2], ids[0], ids[3], ids[1]):      # not the order of the products either
        jane.post(f'/cart/add/{pid}', data={'quantity': 1})
    cbd = c.execute("SELECT id FROM delivery_zones WHERE name = 'Nairobi CBD'").fetchone()[0]
    jane.post('/checkout', data={**checkout_details, 'delivery_zone': str(cbd), 'shipping_address': 'Plot 7, Test Road', 'payment_method': 'Cash on Delivery', 'is_gift': 'y',
                                 'recipient_name': 'Mama Jane', 'recipient_phone': '0722000111'})
    oid = c.execute('SELECT MAX(id) FROM orders').fetchone()[0]
    rows = [(r[0], r[1]) for r in c.execute('''SELECT oi.id, p.name FROM order_items oi JOIN products p ON p.id = oi.product_id
                                               WHERE oi.order_id = ? ORDER BY oi.id''', (oid,)).fetchall()]
    assert len(rows) == 4
    for i in (1, 0, 2):                    # PostgreSQL writes a changed row again at the end of the table
        c.execute('UPDATE order_items SET price = price + 1 WHERE id = ?', (rows[i][0],))
        c.commit()
    c.execute("UPDATE orders SET status = 'Shipped' WHERE id = ?", (oid,))      # the rider sees the items once it is sent
    c.commit()
    return jane, oid, [name for _, name in rows]


def listed(text, names):
    """The names in the order they first appear."""
    text = html.unescape(text)
    assert all(n in text for n in names), [n for n in names if n not in text]
    return sorted(names, key=text.index)


def test_customer_staff_rider_and_gift_pages(app, login, order):
    jane, oid, names = order
    with app.test_request_context():
        rider, gift = f'/deliver/{rider_token(oid)}', f'/gift/{gift_token(oid)}'
    admin = login('admin', 'adminpass')
    pages = [(jane, f'/orders/{oid}'), (jane, '/orders'), (admin, f'/admin/orders/{oid}'), (app.test_client(), rider), (app.test_client(), gift)]
    for client, path in pages:
        r = client.get(path)
        assert r.status_code == 200, path
        page = r.get_data(as_text=True)
        shown = names if path != '/orders' else [n for n in names if n in page]      # the list may show only the first few
        assert shown and listed(page, shown) == names[:len(shown)], path


def test_email_and_staff_alert(app, order):
    from shop.alerts import order_text
    from shop.db import get_db_connection
    from shop.notifications import notify_order_event
    _, oid, names = order
    with app.test_request_context(), mail.record_messages() as sent:
        notify_order_event(oid, 'placed')
        with get_db_connection() as conn:
            text = order_text(conn, conn.execute('SELECT * FROM orders WHERE id = ?', (oid,)).fetchone(), 'New order')
    assert [n for n in names if n in text] == names[:3] == listed(text, names[:3]) and '+1 more' in text
    bodies = [m.html or m.body for m in sent if names[0] in (m.html or m.body)]
    assert bodies and all(listed(b, names) == names for b in bodies)


def test_buy_again_fills_the_cart_in_the_same_order(order):
    jane, oid, names = order
    jane.post(f'/orders/{oid}/buy-again')
    assert listed(jane.get('/cart').get_data(as_text=True), names) == names


def test_every_list_of_an_orders_items_asks_for_an_order():
    """Whether PostgreSQL shuffles the rows depends on how it reads them that day, so the pages above can pass by luck."""
    missing = []
    for path in sorted((pathlib.Path(__file__).parent.parent / 'shop').rglob('*.py')):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.search(r'FROM\s+order_items', node.value) \
                    and re.search(r'\bp\.name\b', node.value) and 'oi.order_id = ?' in node.value and 'ORDER BY' not in node.value:
                missing.append(f'{path.name}:{node.lineno}')
    assert not missing, f'add ORDER BY oi.id: {missing}'
