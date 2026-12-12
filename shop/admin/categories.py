"""Admin: product categories (names, menu order, shown in the menu or not)."""
from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop import categories
from shop.admin import bp
from shop.db import IntegrityError, get_db_connection
from shop.security import admin_required, log_activity


@bp.route('/products/categories', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_product_categories():
    if request.method == 'POST':
        action = request.form.get('action')
        try:
            with get_db_connection() as conn:
                if action == 'add':
                    name = categories.add(conn, request.form.get('name'))
                    message = f'Added "{name}".'
                elif action == 'save':
                    try:
                        position = int(request.form.get('sort_order') or 0)
                    except ValueError:
                        raise categories.CategoryError('Position must be a number.')
                    old, new = categories.update(conn, request.form.get('id', type=int) or 0, request.form.get('name'),
                                                 position, bool(request.form.get('is_active')))
                    message = f'Renamed "{old}" to "{new}" (its products moved with it).' if old != new else f'Saved "{new}".'
                elif action == 'delete':
                    message = f'Deleted "{categories.delete(conn, request.form.get("id", type=int) or 0)}".'
                else:
                    raise categories.CategoryError('Nothing to do.')
        except categories.CategoryError as e:
            flash(str(e), 'warning')
        except IntegrityError:
            flash('That name is already used by another category.', 'warning')
        else:
            flash(message, 'success')
            log_activity('Admin changed categories', user_id=current_user.id, details=message)
        return redirect(url_for('admin.admin_product_categories'))

    with get_db_connection() as conn:
        categories.adopt_missing(conn)
        rows = categories.all_categories(conn)
    return render_template('admin/categories.html', categories=rows, menu_size=categories.MENU_SIZE,
                           title='Categories')
