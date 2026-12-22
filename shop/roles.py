"""Staff roles: who may open which admin page (critique H7).

- owner: everything, including shop settings, members, wallets, refunds, payments and the activity log.
- manager: day-to-day selling: orders, products, categories, promos, deals, banners, returns, reports, taking in
  cash from riders and technicians, and service bookings (confirming, assigning, moving, cancelling with money back
  to the wallet, quotes) and the services themselves (prices, areas, booking rules).
  Can't send money back (refunds), touch wallets, settings, riders, technicians or staff accounts.
- packer: the orders list, packing slips and proofs, and moving a confirmed order to Shipped. No bookings.

`users.is_admin` still says "staff (can open the admin panel)"; `users.role` says how much they can do.
A staff account without a role is treated as owner (accounts made before roles existed).

The admin blueprint checks every request against this table, so a new admin page is owner-only until
it is added below.
"""
from shop import statuses as S

OWNER = 'owner'
MANAGER = 'manager'
PACKER = 'packer'
ROLES = (OWNER, MANAGER, PACKER)
LABELS = {OWNER: 'Owner', MANAGER: 'Manager', PACKER: 'Packer'}
HELP = {
    OWNER: 'Everything, including settings, staff, wallets and refunds.',
    MANAGER: 'Orders, products, promos, deals, returns, service bookings and reports. No refunds, wallets, settings or staff.',
    PACKER: 'Orders list, packing slips and photos, and marking orders as shipped.',
}

PACKER_PAGES = frozenset({
    'admin.admin_orders', 'admin.admin_order_details', 'admin.admin_update_order_status',
    'admin.admin_upload_proof', 'admin.admin_delete_proof',
    'admin.admin_packing_slip', 'admin.admin_packing_slips', 'admin.admin_order_rider',
    'admin.admin_alerts_summary',
})

MANAGER_PAGES = PACKER_PAGES | frozenset({
    'admin.admin_dashboard', 'admin.admin_confirm_delivery', 'admin.admin_export_orders',
    'admin.report_sales_over_time', 'admin.report_visitors', 'admin.report_sales_by_product', 'admin.report_low_stock',
    'admin.admin_products', 'admin.admin_add_product', 'admin.admin_edit_product', 'admin.admin_delete_product',
    'admin.admin_product_status', 'admin.admin_product_categories',
    'admin.admin_import_products', 'admin.admin_import_products_confirm', 'admin.admin_import_template',
    'admin.admin_export_products',
    'admin.admin_promotions', 'admin.admin_add_promotion', 'admin.admin_edit_promotion', 'admin.admin_delete_promotion',
    'admin.admin_promo_codes', 'admin.admin_edit_promo_code', 'admin.admin_toggle_promo_code',
    'admin.admin_deals', 'admin.admin_end_deal', 'admin.admin_extend_deal',
    'admin.admin_returns', 'admin.admin_return',
    'admin.admin_team', 'admin.admin_team_person', 'admin.admin_team_cash',
    'admin.admin_bookings', 'admin.admin_booking', 'admin.admin_booking_action', 'admin.admin_add_booking',
    'admin.admin_services', 'admin.admin_edit_service', 'admin.admin_new_service',
})

# A packer only moves a confirmed order on to Shipped
PACKER_MOVES = frozenset({(S.PROCESSING, S.SHIPPED), (S.PAID, S.SHIPPED)})


def role_of(user):
    if not getattr(user, 'is_authenticated', False) or not getattr(user, 'is_admin', False):
        return None
    role = getattr(user, 'role', None)
    return role if role in ROLES else OWNER


def can(user, endpoint):
    """May this user open this admin page?"""
    role = role_of(user)
    if role == OWNER:
        return True
    if role == MANAGER:
        return endpoint in MANAGER_PAGES
    if role == PACKER:
        return endpoint in PACKER_PAGES
    return False


def can_move_order(user, old, new):
    role = role_of(user)
    if role == OWNER:
        return True
    if role == MANAGER:
        return new != S.REFUNDED          # a refund means money goes back: owner only
    if role == PACKER:
        return (old, new) in PACKER_MOVES
    return False


def can_refund(user):
    return role_of(user) == OWNER


def home(user):
    """Where this staff member lands in the admin panel."""
    return 'admin.admin_dashboard' if can(user, 'admin.admin_dashboard') else 'admin.admin_orders'
