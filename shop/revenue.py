"""The shop's two money numbers, defined once and used by the dashboard and every report.

- Orders placed: orders that are going ahead (not waiting for an M-Pesa payment, not failed, cancelled or
  refunded), by the day they were placed, at their full value (M-Pesa/cash plus wallet money).
- Money received: money that actually came in, by the day it came in (`orders.paid_at`): M-Pesa payments,
  cash collected on delivery, and wallet money spent on orders, minus refunds by the day they were sent
  (order refunds in the `refunds` table and refunds on returns).

Wallet top-ups are the customer's money held by the shop, not a sale: wallet money counts when it is spent.

Services (installs and repairs) are counted apart, from `booking_payments`: money in (M-Pesa, cash, wallet)
by the day it came in, minus refunds (to the wallet or by M-Pesa) by the day they were made.
"""

NOT_PLACED = ('Pending Payment', 'Payment Failed', 'Cancelled', 'Refunded')
MONEY_CAME_IN = ('paid', 'refund_due', 'partly_refunded', 'refunded')


def placed_sql(alias='o'):
    """SQL condition (and its values) for "this order is placed"."""
    return f"{alias}.status NOT IN ({','.join('?' * len(NOT_PLACED))})", list(NOT_PLACED)


def _between(column, start, end):
    return f"{column} >= ?" + (f" AND {column} < ?" if end else ''), [start] + ([end] if end else [])


def orders_placed(conn, start, end=None):
    """(number of orders, their value) placed between two UTC times."""
    cond, vals = placed_sql()
    when, wvals = _between('o.order_date', start, end)
    row = conn.execute(f'''SELECT COUNT(*) AS n, SUM(o.total_amount + COALESCE(o.wallet_used, 0)) AS value
                           FROM orders o WHERE {cond} AND {when}''', (*vals, *wvals)).fetchone()
    return row['n'] or 0, float(row['value'] or 0)


def received_rows(conn, start, end=None):
    """Money in and out between two UTC times, one (utc_time, amount) per movement (refunds negative)."""
    when, wvals = _between('o.paid_at', start, end)
    rows = [(r['t'], float(r['amount'] or 0)) for r in conn.execute(
        f'''SELECT o.paid_at AS t, COALESCE(o.amount_paid, 0) + COALESCE(o.wallet_used, 0) AS amount FROM orders o
            WHERE o.payment_status IN ({','.join('?' * len(MONEY_CAME_IN))}) AND {when}''',
        (*MONEY_CAME_IN, *wvals)).fetchall()]
    when, wvals = _between('f.created_at', start, end)
    rows += [(r['t'], -float(r['amount'] or 0)) for r in conn.execute(
        f'SELECT f.created_at AS t, f.amount FROM refunds f WHERE {when}', wvals).fetchall()]
    when, wvals = _between('r.updated_at', start, end)
    rows += [(r['t'], -float(r['amount'] or 0)) for r in conn.execute(
        f"SELECT r.updated_at AS t, r.refund_amount AS amount FROM return_requests r WHERE r.status = 'refunded' AND {when}",
        wvals).fetchall()]
    return rows


def money_received(conn, start, end=None):
    return round(sum(a for _, a in received_rows(conn, start, end)), 2)


def service_received_rows(conn, start, end=None):
    """Service money in and out between two UTC times, one (utc_time, amount) per movement (refunds negative)."""
    when, wvals = _between('COALESCE(p.updated_at, p.created_at)', start, end)
    return [(r['t'], float(r['amount'] or 0) * (-1 if r['status'] == 'refunded' else 1)) for r in conn.execute(
        f"""SELECT COALESCE(p.updated_at, p.created_at) AS t, p.amount_paid AS amount, p.status FROM booking_payments p
            WHERE p.status IN ('paid', 'late', 'refunded') AND {when}""", wvals).fetchall()]


def service_received(conn, start, end=None):
    return round(sum(a for _, a in service_received_rows(conn, start, end)), 2)
