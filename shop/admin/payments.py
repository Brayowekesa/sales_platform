"""Payments: every M-Pesa prompt and its result, for checking against the Safaricom statement."""
from datetime import datetime, time, timedelta, timezone

from flask import render_template, request
from flask_login import login_required

from shop import payment_records
from shop.admin import bp
from shop.admin.bulk import _download
from shop.bulk import csv_bytes
from shop.db import get_db_connection
from shop.helpers import SHOP_TZ, to_local
from shop.security import admin_required

PER_PAGE = 50
CSV_HEADER = ['Date', 'Order', 'Customer', 'Status', 'M-Pesa receipt', 'Amount asked', 'Amount paid',
              'Result', 'Order status', 'Payment status']


def _utc(day, end=False):
    """Start (or end) of a shop-local day, as a UTC database time."""
    try:
        d = datetime.strptime(day, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None
    if end:
        d += timedelta(days=1)
    return datetime.combine(d, time(0), SHOP_TZ).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _filters(args):
    where, params, kept = [], [], {}
    status = args.get('status')
    if status in payment_records.ALL:
        where.append('p.status = ?'); params.append(status); kept['status'] = status
    for key, end in (('from', False), ('to', True)):
        bound = _utc(args.get(key), end)
        if bound:
            where.append('p.created_at < ?' if end else 'p.created_at >= ?'); params.append(bound); kept[key] = args.get(key)
    q = (args.get('q') or '').strip().lstrip('#')[:30]
    if q:
        if q.isdigit():
            where.append('(p.order_id = ? OR p.mpesa_receipt = ?)'); params += [int(q), q.upper()]
        else:
            where.append('p.mpesa_receipt = ?'); params.append(q.upper())
        kept['q'] = q
    return (' WHERE ' + ' AND '.join(where)) if where else '', params, kept


SELECT = '''SELECT p.*, o.status AS order_status, o.payment_status, u.username
            FROM payments p JOIN orders o ON o.id = p.order_id JOIN users u ON u.id = o.user_id'''


@bp.route('/payments')
@login_required
@admin_required
def admin_payments():
    where, params, kept = _filters(request.args)
    page = max(1, min(request.args.get('page', 1, type=int), 10000))
    with get_db_connection() as conn:
        total = conn.execute(f'SELECT COUNT(*) FROM payments p{where}', tuple(params)).fetchone()[0]
        rows = conn.execute(f'{SELECT}{where} ORDER BY p.created_at DESC, p.id DESC LIMIT ? OFFSET ?',
                            tuple(params + [PER_PAGE, (page - 1) * PER_PAGE])).fetchall()
        sums = {r['status']: (r['n'], r['paid'] or 0) for r in conn.execute(
            f'SELECT p.status, COUNT(*) AS n, SUM(p.amount_paid) AS paid FROM payments p{where} GROUP BY p.status',
            tuple(params)).fetchall()}
    received = sum(v[1] for k, v in sums.items() if k in payment_records.MONEY_IN)
    return render_template('admin/payments.html', payments=rows, sums=sums, received=received, labels=payment_records.LABELS,
                           statuses=payment_records.ALL, filters=kept, current_page=page,
                           total_pages=(total + PER_PAGE - 1) // PER_PAGE, endpoint='admin.admin_payments',
                           query_params=kept, title='Payments')


@bp.route('/payments.csv')
@login_required
@admin_required
def admin_payments_csv():
    where, params, kept = _filters(request.args)
    with get_db_connection() as conn:
        rows = conn.execute(f'{SELECT}{where} ORDER BY p.created_at, p.id', tuple(params)).fetchall()
    data = [[to_local(r['created_at']), r['order_id'], r['username'], payment_records.LABELS.get(r['status'], r['status']),
             r['mpesa_receipt'] or '', r['amount_requested'], r['amount_paid'] or '', r['result_desc'] or '',
             r['order_status'], r['payment_status']] for r in rows]
    name = 'payments' + ''.join(f"-{kept[k]}" for k in ('from', 'to') if k in kept) + '.csv'
    return _download(csv_bytes(CSV_HEADER, data), name, 'text/csv')
