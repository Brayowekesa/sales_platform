"""A cart for visitors who aren't logged in (critique H3).

Kept in the signed session cookie: [{'p': product_id, 'v': variant_id or None, 'q': quantity}, ...], at most
MAX_LINES lines. Nothing is stored on the server until the visitor logs in or signs up; then the lines join
their account cart (see merge_into, called on every login) and the session cart is emptied.

Pamoja deal prices need an account (the per-person limit), so guest lines are always at the normal price.
Guests can also check out with a name and phone number (shop/guest_orders.py); the order then lives on the server.
"""
from flask import session

KEY = 'gcart'
MAX_LINES = 30
MAX_QTY = 99
SIGNUP_KEY = 'signup_next'      # where to go after a sign-up from checkout (see auth.verify_email)


def items():
    """The guest cart, with anything malformed dropped (it lives in a cookie)."""
    out = []
    for it in session.get(KEY) or []:
        try:
            p, q = int(it['p']), int(it['q'])
            v = int(it['v']) if it.get('v') else None
        except (TypeError, ValueError, KeyError):
            continue
        if p > 0 and q > 0:
            out.append({'p': p, 'v': v, 'q': min(q, MAX_QTY)})
    return out[:MAX_LINES]


def _save(lines):
    if lines:
        session[KEY] = lines
    else:
        session.pop(KEY, None)
    session.modified = True


def count():
    return sum(it['q'] for it in items())


def quantity_of(product_id, variant_id):
    return sum(it['q'] for it in items() if it['p'] == product_id and it['v'] == (variant_id or None))


def add(product_id, variant_id, quantity, stock):
    """Add to the guest cart (never above stock). Returns False if the cart is full."""
    lines = items()
    for it in lines:
        if it['p'] == product_id and it['v'] == (variant_id or None):
            it['q'] = min(it['q'] + quantity, stock, MAX_QTY)
            _save(lines)
            return True
    if len(lines) >= MAX_LINES:
        return False
    lines.append({'p': product_id, 'v': variant_id or None, 'q': min(quantity, stock, MAX_QTY)})
    _save(lines)
    return True


def line_id(product_id, variant_id):
    """The cart page's id for a guest line. It names the item, not its place in the list: with a place, a second
    tap on Remove (or an old tab) would take out whatever moved up."""
    return (product_id << 32) | (variant_id or 0)


def set_quantity(line, quantity):
    """line: see line_id()."""
    lines = items()
    for it in lines:
        if line_id(it['p'], it['v']) == line:
            if quantity > 0:
                it['q'] = min(quantity, MAX_QTY)
            else:
                lines.remove(it)
            _save(lines)
            return


def remove(line):
    set_quantity(line, 0)


def clear():
    _save([])


def merge_into(conn, user_id):
    """After login/sign-up: move the guest lines into the account's cart (added to what is already there)."""
    from shop.variants import stock_of
    lines = items()
    if not lines:
        return 0
    moved = 0
    for it in lines:
        product = conn.execute("SELECT id FROM products WHERE id = ? AND status = 'active'", (it['p'],)).fetchone()
        if not product:
            continue                     # removed or no longer sold while they were browsing
        if it['v'] and not conn.execute('SELECT 1 FROM product_variants WHERE id = ? AND product_id = ? AND is_active = 1',
                                         (it['v'], it['p'])).fetchone():
            continue
        conn.execute('''INSERT INTO carts (user_id, product_id, variant_id, quantity) VALUES (?, ?, ?, ?)
                        ON CONFLICT (user_id, product_id, COALESCE(variant_id, 0))
                        DO UPDATE SET quantity = carts.quantity + excluded.quantity''',
                     (user_id, it['p'], it['v'], it['q']))
        stock = stock_of(conn, it['p'], it['v'])
        if stock > 0:                    # both carts together: not more than we have
            conn.execute('''UPDATE carts SET quantity = ? WHERE user_id = ? AND product_id = ? AND COALESCE(variant_id, 0) = ?
                            AND quantity > ?''', (stock, user_id, it['p'], it['v'] or 0, stock))
        moved += 1
    clear()
    return moved
