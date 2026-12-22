"""Admin panel (/admin/...). Every page here requires an admin account."""
from flask import Blueprint, current_app, flash, redirect, request, url_for
from flask_login import current_user

from shop import roles

bp = Blueprint('admin', __name__)


@bp.before_request
def require_admin():
    # Second line of defence: each view also has @admin_required, but a new admin page
    # added without it is still protected.
    if not current_user.is_authenticated:
        return redirect(url_for('auth.login', next=None))
    if not current_user.is_admin:
        flash('Unauthorized access. Admin privileges required.', 'danger')
        return redirect(url_for('store.index'))
    if current_app.config.get('REQUIRE_ADMIN_2FA') and not current_user.totp_enabled:
        flash('For security, admins must turn on two-step login before using the admin panel.', 'warning')
        return redirect(url_for('account.setup'))
    # Each staff role opens only its own pages (shop/roles.py); a page not listed there is owner-only
    if request.endpoint and request.endpoint != 'admin.admin_home' and not roles.can(current_user, request.endpoint):
        home = roles.home(current_user)
        if request.endpoint != 'admin.admin_dashboard':
            flash(f"Your staff role ({roles.LABELS[roles.role_of(current_user)]}) can't open that page. "
                  'Ask the shop owner if you need it.', 'warning')
        return redirect(url_for(home))


from shop.admin import bulk, catalog, categories, dashboard, deals, launch, mpesa, packing, payments, people, promos, returns, sales, services, settings, team, wallets  # noqa: E402  (importing registers the admin pages)

__all__ = ['bp', 'bulk', 'catalog', 'categories', 'dashboard', 'deals', 'launch', 'mpesa', 'packing', 'payments', 'people', 'promos', 'returns', 'sales', 'services', 'settings', 'team', 'wallets']


@bp.after_request
def fresh_shop_values(response):
    """Any staff save (settings, categories, products...) clears the short shop caches in this process."""
    if request.method == 'POST':
        from shop.helpers import forget_cached
        forget_cached()
    return response
