"""Admin: bulk product upload (Excel/CSV, preview then import) and Excel/CSV downloads of orders and stock."""
from datetime import datetime, timezone

from flask import Response, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop import bulk
from shop.db import DatabaseError, get_db_connection
from shop.helpers import to_local
from shop.pricing import send_wishlist_alerts
from shop.security import admin_required, log_activity

from shop.admin import bp
from shop.admin.sales import order_list_filters

XLSX_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def _download(data, filename, mimetype):
    return Response(data, mimetype=mimetype, headers={
        'Content-Disposition': f'attachment; filename="{filename}"',
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
    })


def _today():
    return to_local(datetime.now(timezone.utc)).strftime('%Y-%m-%d')


# ---------------------------------------------------------------- import
@bp.route('/products/import', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_import_products():
    limits = {'max_mb': bulk.MAX_UPLOAD_BYTES // (1024 * 1024), 'max_rows': bulk.MAX_ROWS}
    if request.method == 'GET':
        return render_template('admin/import_products.html', title='Import products', step='upload', **limits)
    upload = request.files.get('file')
    if not upload or not upload.filename:
        flash('Choose your Excel (.xlsx) or CSV file first.', 'warning')
        return render_template('admin/import_products.html', title='Import products', step='upload', **limits)
    try:
        parsed = bulk.read_upload(upload)
    except bulk.ImportFileError as e:
        flash(str(e), 'danger')
        return render_template('admin/import_products.html', title='Import products', step='upload', **limits)
    with get_db_connection() as conn:
        plan = bulk.plan_import(conn, parsed)
    token = bulk.save_preview(current_user.id, upload.filename, parsed)
    return render_template('admin/import_products.html', title='Check the import', step='preview', plan=plan,
                           token=token, filename=upload.filename, **limits)


@bp.route('/products/import/confirm', methods=['POST'])
@login_required
@admin_required
def admin_import_products_confirm():
    token = request.form.get('token', '')
    if request.form.get('action') == 'cancel':
        bulk.discard_preview(token)
        flash('Import cancelled. Nothing was changed.', 'info')
        return redirect(url_for('admin.admin_import_products'))
    stored = bulk.load_preview(token, current_user.id, claim=True)
    if stored is None:
        flash('This preview has expired or was already imported. Please upload the file again.', 'warning')
        return redirect(url_for('admin.admin_import_products'))
    # photos given as web links are downloaded now, before the database work (a failed one just skips the photo)
    from shop.photo_links import fetch_for_import
    photo_problems = fetch_for_import(stored, current_app.config['UPLOAD_FOLDER'])
    try:
        with get_db_connection() as conn:
            # checked again against the shop as it is now (stock or products may have changed since the preview)
            plan = bulk.plan_import(conn, stored)
            created, updated, alerts = bulk.run_import(conn, plan)
            conn.commit()
    except DatabaseError as e:
        current_app.logger.error(f'Bulk import failed, nothing saved: {e}', exc_info=True)
        log_activity('Admin bulk import failed', user_id=current_user.id, details=f'{stored.get("filename")}: {e}'[:500])
        flash('The import failed and nothing was saved. Please try again, or contact support if it keeps happening.', 'danger')
        return redirect(url_for('admin.admin_import_products'))
    for product_id, found in alerts:
        send_wishlist_alerts(product_id, found)
    counts = plan['counts']
    names = {r['line']: r['name'] for r in plan['rows']}
    result = {'created': created, 'updated': updated, 'same': counts['same'], 'skipped': counts['error'],
              'rows': counts['rows'], 'filename': stored.get('filename'),
              'photo_problems': [(line, names.get(line) or '', why) for line, why in sorted(photo_problems.items())]}
    log_activity('Admin bulk import', user_id=current_user.id,
                 details=f'{result["filename"]}: {created} created, {updated} updated, '
                         f'{counts["same"]} rows unchanged, {counts["error"]} rows skipped')
    return render_template('admin/import_products.html', title='Import finished', step='done', plan=plan, result=result)


@bp.route('/products/import/template.<fmt>')
@login_required
@admin_required
def admin_import_template(fmt):
    if fmt == 'xlsx':
        return _download(bulk.xlsx_bytes(bulk.template_sheets()), 'products-template.xlsx', XLSX_TYPE)
    if fmt == 'csv':
        return _download(bulk.csv_bytes(bulk.COLUMNS, bulk.TEMPLATE_EXAMPLES), 'products-template.csv', 'text/csv')
    return redirect(url_for('admin.admin_import_products'))


# ---------------------------------------------------------------- exports
@bp.route('/products/export.xlsx')
@login_required
@admin_required
def admin_export_products():
    with get_db_connection() as conn:
        rows, truncated = bulk.product_export_rows(conn)
    notes = [['Products and stock, exported ' + to_local(datetime.now(timezone.utc)).strftime('%d %b %Y, %H:%M') + ' (Nairobi time).'],
             ['One row per size/colour (or per product without sizes/colours).'],
             ['Use it as a stock-take sheet: change the stock or price and import it again '
              '(Products > Import from Excel/CSV). The product_id column is for reference only.'],
             ['Stock counted here replaces the stock in the shop when imported, so import it soon after counting.']]
    if truncated:
        notes.append([f'Only the first {bulk.MAX_EXPORT_ROWS:,} rows are included.'])
    data = bulk.xlsx_bytes([
        {'title': 'Products', 'header': bulk.PRODUCT_EXPORT_HEADER, 'rows': rows,
         'widths': [38, 20, 10, 14, 8, 44, 8, 10, 12, 26, 10], 'formats': {2: '#,##0.##', 3: '#,##0.##'}},
        {'title': 'Instructions', 'header': None, 'rows': notes + [['']] + [[line] for line in bulk.TEMPLATE_NOTES],
         'widths': [120]}])
    log_activity('Admin exported products', user_id=current_user.id, details=f'{len(rows)} rows')
    return _download(data, f'products-stock-{_today()}.xlsx', XLSX_TYPE)


@bp.route('/orders/export.<fmt>')
@login_required
@admin_required
def admin_export_orders(fmt):
    if fmt not in ('xlsx', 'csv'):
        return redirect(url_for('admin.admin_orders'))
    where_sql, params, query_params, _ = order_list_filters(request.args)
    with get_db_connection() as conn:
        rows, truncated = bulk.order_export_rows(conn, where_sql, params)
    filtered = ', '.join(f'{k} = {v}' for k, v in query_params.items()) or 'all orders'
    log_activity('Admin exported orders', user_id=current_user.id, details=f'{fmt}, {filtered}, {len(rows)} rows'[:500])
    name = f'orders-{_today()}.{fmt}'
    if fmt == 'csv':
        if truncated:
            rows.append([f'Only the first {bulk.MAX_EXPORT_ROWS:,} rows are included - narrow the filter.'])
        return _download(bulk.csv_bytes(bulk.ORDER_EXPORT_HEADER, rows), name, 'text/csv')
    notes = [['Orders exported ' + to_local(datetime.now(timezone.utc)).strftime('%d %b %Y, %H:%M') + ' (Nairobi time).'],
             [f'Filter: {filtered}.'],
             ['One row per item. Order total and delivery fee repeat on each item of the same order - '
              'add up "Line total" for item sales, not "Order total".']]
    if truncated:
        notes.append([f'Only the first {bulk.MAX_EXPORT_ROWS:,} rows are included - narrow the filter to get the rest.'])
    data = bulk.xlsx_bytes([
        {'title': 'Orders', 'header': bulk.ORDER_EXPORT_HEADER, 'rows': rows, 'widths': bulk.ORDER_EXPORT_WIDTHS,
         'formats': {1: 'yyyy-mm-dd hh:mm', **{i: '#,##0.00' for i in bulk.ORDER_MONEY_COLUMNS}}},
        {'title': 'About', 'header': None, 'rows': notes, 'widths': [110]}])
    return _download(data, name, XLSX_TYPE)
