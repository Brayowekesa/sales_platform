"""Product suggestions: "Recently viewed" and "You may also like".

- Recently viewed: the last products a shopper opened, kept in their session cookie (works
  for guests too, nothing is stored on the server).
- You may also like: first products that customers bought together with these ones (from real
  orders), then products from the same category at a similar price. In-stock items on sale only.
"""
from flask import session

from shop.deals import NOT_COUNTED

RECENT_KEY = 'rv'
RECENT_MAX = 12


def remember_view(product_id):
    ids = [i for i in session.get(RECENT_KEY, []) if isinstance(i, int) and i != product_id]
    session[RECENT_KEY] = [product_id] + ids[:RECENT_MAX - 1]


def recent_ids(exclude=()):
    return [i for i in session.get(RECENT_KEY, []) if isinstance(i, int) and i not in exclude]


def _products(conn, ids):
    """Products in the given order (missing ones dropped)."""
    if not ids:
        return []
    marks = ', '.join('?' for _ in ids)
    rows = {r['id']: dict(r) for r in conn.execute(f"SELECT * FROM products WHERE id IN ({marks}) AND status = 'active'",
                                                   ids).fetchall()}
    return [rows[i] for i in ids if i in rows]


def recently_viewed(conn, exclude=(), limit=8):
    return _products(conn, recent_ids(exclude)[:limit])


def also_like(conn, product_ids, limit=8):
    """Suggestions for one product (product page) or several (the cart)."""
    product_ids = [int(i) for i in product_ids if i]
    if not product_ids:
        return []
    marks = ', '.join('?' for _ in product_ids)
    status_marks = ', '.join('?' for _ in NOT_COUNTED)
    # 1. bought together: other products in orders that contained these
    together = conn.execute(f'''
        SELECT oi2.product_id AS id, COUNT(DISTINCT oi2.order_id) AS n
        FROM order_items oi1
        JOIN orders o ON o.id = oi1.order_id AND o.status NOT IN ({status_marks})
        JOIN order_items oi2 ON oi2.order_id = oi1.order_id AND oi2.product_id NOT IN ({marks})
        JOIN products p ON p.id = oi2.product_id AND p.stock > 0 AND p.status = 'active'
        WHERE oi1.product_id IN ({marks})
        GROUP BY oi2.product_id ORDER BY n DESC, oi2.product_id DESC LIMIT ?''',
        (*NOT_COUNTED, *product_ids, *product_ids, limit)).fetchall()
    picked = [r['id'] for r in together]
    # 2. same category, closest price
    if len(picked) < limit:
        base = conn.execute(f'SELECT category, AVG(price) AS price FROM products WHERE id IN ({marks}) GROUP BY category',
                            product_ids).fetchall()
        for b in base:
            if not b['category']:
                continue
            skip = product_ids + picked
            skip_marks = ', '.join('?' for _ in skip)
            more = conn.execute(f'''SELECT id FROM products WHERE category = ? AND stock > 0 AND status = 'active' AND id NOT IN ({skip_marks})
                                    ORDER BY ABS(price - ?), id DESC LIMIT ?''',
                                (b['category'], *skip, float(b['price'] or 0), limit - len(picked))).fetchall()
            picked += [r['id'] for r in more]
            if len(picked) >= limit:
                break
    return _products(conn, picked[:limit])
