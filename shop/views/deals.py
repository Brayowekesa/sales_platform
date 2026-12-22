"""Pamoja deals: public deal pages (shareable on WhatsApp) and joining a deal."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop.jobs import close_deals_from_web
from shop.db import get_db_connection
from shop.deals import bought_already, deal_info, never_above_normal, open_deals, utc_now_str
from shop.variants import load_variants, options_of, resolve_choice

bp = Blueprint('deals', __name__)


@bp.route('/deals')
def deal_list():
    close_deals_from_web()
    uid = current_user.id if current_user.is_authenticated else None
    with get_db_connection() as conn:
        deals = []
        for row in open_deals(conn):
            info = deal_info(conn, row, uid)
            info.update(product_name=row['product_name'], product_image=row['product_image'], normal_price=row['normal_price'])
            never_above_normal(info, row['normal_price'])
            deals.append(info)
    return render_template('deals/list.html', deals=deals, title='Pamoja deals')


@bp.route('/deals/<int:deal_id>')
def deal_page(deal_id):
    close_deals_from_web()
    uid = current_user.id if current_user.is_authenticated else None
    with get_db_connection() as conn:
        row = conn.execute('''SELECT d.*, p.name AS product_name, p.image AS product_image, p.price AS normal_price,
                                     p.description AS product_description, p.stock, p.status AS product_status
                              FROM group_deals d JOIN products p ON p.id = d.product_id WHERE d.id = ?''', (deal_id,)).fetchone()
        if not row or (row['product_status'] != 'active' and not (current_user.is_authenticated and current_user.is_admin)):
            abort(404)
        deal = deal_info(conn, row, uid)
        variants = load_variants(conn, row['product_id'])
    deal.update(product_name=row['product_name'], product_image=row['product_image'], normal_price=row['normal_price'],
                product_description=row['product_description'], stock=row['stock'])
    if deal['is_open']:
        never_above_normal(deal, row['normal_price'])
    return render_template('deals/deal.html', deal=deal, variants=variants, options=options_of(variants),
                           title=deal['title'] or f"Pamoja deal: {row['product_name']}")


@bp.route('/deals/<int:deal_id>/join', methods=['POST'])
@login_required
def join_deal(deal_id):
    try:
        quantity = int(request.form.get('quantity', 1))
    except (TypeError, ValueError):
        quantity = 1
    with get_db_connection() as conn:
        deal = conn.execute('''SELECT d.id, d.product_id, d.max_per_buyer, p.stock FROM group_deals d JOIN products p ON p.id = d.product_id
                               WHERE d.id = ? AND p.status = 'active' AND d.status = 'active' AND d.ends_at > ?''',
                            (deal_id, utc_now_str())).fetchone()
        if not deal:
            flash('Sorry, this Pamoja deal has ended.', 'info')
            return redirect(url_for('deals.deal_page', deal_id=deal_id))
        if deal['stock'] < 1:
            flash('Sorry, this item is sold out.', 'warning')
            return redirect(url_for('deals.deal_page', deal_id=deal_id))
        # Sizes/colours: the buyer picks one on the deal page (checked here too)
        variant, problem = resolve_choice(conn, deal['product_id'], request.form)
        if problem:
            flash(problem, 'warning')
            return redirect(url_for('deals.deal_page', deal_id=deal_id) + '#deal-join-form')
        variant_id = variant['id'] if variant else None
        # The per-person limit counts every size/colour of this deal already in the cart
        others = conn.execute('''SELECT COALESCE(SUM(quantity), 0) FROM carts WHERE user_id = ? AND deal_id = ?
                                 AND COALESCE(variant_id, 0) <> ?''', (current_user.id, deal_id, variant_id or 0)).fetchone()[0]
        bought = bought_already(conn, deal_id, current_user.id)
        allowed = deal['max_per_buyer'] - int(others or 0) - bought
        if bought >= deal['max_per_buyer']:
            flash(f"This deal allows {deal['max_per_buyer']} per person, and you have already ordered them.", 'info')
            return redirect(url_for('deals.deal_page', deal_id=deal_id))
        if allowed < 1:
            flash(f"This deal allows {deal['max_per_buyer']} per person, and they're already in your cart.", 'info')
            return redirect(url_for('cart.view_cart'))
        wanted = quantity
        quantity = max(1, min(quantity, allowed, variant['stock'] if variant else deal['stock']))
        existing = conn.execute('SELECT id FROM carts WHERE user_id = ? AND product_id = ? AND COALESCE(variant_id, 0) = ?',
                                (current_user.id, deal['product_id'], variant_id or 0)).fetchone()
        if existing:
            conn.execute('UPDATE carts SET quantity = ?, deal_id = ? WHERE id = ?', (quantity, deal_id, existing['id']))
        else:
            conn.execute('INSERT INTO carts (user_id, product_id, variant_id, quantity, deal_id) VALUES (?, ?, ?, ?, ?)',
                         (current_user.id, deal['product_id'], variant_id, quantity, deal_id))
    if quantity < wanted:
        flash(f"You can have {quantity} more in this deal, so that's what is in your cart.", 'info')
    flash("Almost in! Finish your order to lock your place in the deal.", 'success')
    return redirect(url_for('orders.checkout'))
