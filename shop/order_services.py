"""Services bought with an order: "Mount it for me, +KSh 3,000" under Add to cart, in the cart and at checkout.

- Which products: a fixed-price service (mounting, setup) is offered on products whose name has one of its
  words (Services > edit > "Offer on products named", e.g. "TV, television"). The price is the size option
  that fits the product name (a 55" TV takes the 50" to 65" price), else the service's lowest price.
- The choice lives in the session ({product_id: service_id}), for guests and accounts alike, and only counts
  while that product is in the cart.
- Checkout: one line per chosen service, plus the area's technician travel fee once. Promo codes and store
  credit don't apply to services (the wallet can pay, as for the rest of the order). It is paid with the
  order, whatever way the order is paid. A pickup point, or an area technicians don't cover, can't have a
  service: those lines are left out and the page says so.
- The order keeps the lines in `order_services`. When the order is delivered, `book_delivered()` (run by
  shop/jobs.py) makes each booking for the first free time from the next day, already paid and waiting for
  the shop to confirm a technician. The customer gets the booking link and can move it for free.
"""
from flask import session

from shop import services as SV
from shop.statuses import DELIVERED

SESSION_KEY = 'svc_addons'


def offer_for(conn, product_name, services=None):
    """{'service', 'option', 'price'} for the first switched-on fixed-price service that fits this product."""
    for s in services if services is not None else SV.list_services(conn):
        if s['kind'] == SV.FIXED and SV.matches_product(s, product_name):
            option = SV.guess_option(s, product_name)
            opts = {o['label']: o['price'] for o in SV.service_options(s)}
            price = opts.get(option) if option else None
            if price is None:
                option, price = None, SV.from_price(s)
            if price and price > 0:
                return {'service': s, 'option': option, 'price': SV.money(price)}
    return None


def chosen():
    return dict(session.get(SESSION_KEY) or {})


def set_choice(product_id, service_id):
    picks = chosen()
    if service_id:
        picks[str(product_id)] = int(service_id)
    else:
        picks.pop(str(product_id), None)
    session[SESSION_KEY] = picks


def clear():
    session.pop(SESSION_KEY, None)


def cart_offers(conn, cart_items):
    """For the cart page: {product_id: offer + 'chosen'} for every cart product that can have a service."""
    services = SV.list_services(conn)
    picks = chosen()
    out = {}
    for item in cart_items:
        pid = item['product_id']
        if pid in out:
            continue
        offer = offer_for(conn, item['name'], services)
        if offer:
            out[pid] = dict(offer, chosen=picks.get(str(pid)) == offer['service']['id'])
    return out


def lines_for_cart(conn, cart_items):
    """The services chosen for products that are in the cart (checked again: still on, still fits)."""
    names = {i['product_id']: i['name'] for i in cart_items}
    return [{'product_id': pid, 'item': names[pid], 'service_id': o['service']['id'], 'service_name': o['service']['name'],
             'option_label': o['option'], 'price': o['price']}
            for pid, o in cart_offers(conn, cart_items).items() if o['chosen']]


def priced(lines, zone):
    """(lines, travel_fee, note) for the chosen delivery option. note says why services were left out."""
    if not lines:
        return [], 0.0, None
    if not zone:
        return lines, 0.0, None
    if zone.get('kind') == 'pickup':
        return [], 0.0, 'Installation needs a delivery address, so it is left out for pickup.'
    if not zone.get('services_cover', 1):
        return [], 0.0, f"Our technicians don't cover {zone['name']} yet, so installation is left out. Ask us on WhatsApp."
    return lines, SV.money(zone.get('travel_fee')), None


def save(conn, order_id, lines, travel_fee):
    for n, line in enumerate(lines):
        conn.execute('''INSERT INTO order_services (order_id, service_id, product_id, item, option_label, price, travel_fee)
                        VALUES (?, ?, ?, ?, ?, ?, ?)''',
                     (order_id, line['service_id'], line['product_id'], line['item'][:120], line['option_label'],
                      line['price'], travel_fee if n == 0 else 0))


def for_order(conn, order_id):
    return [dict(r) for r in conn.execute('''SELECT os.*, s.name AS service_name FROM order_services os
                                             JOIN services s ON s.id = os.service_id WHERE os.order_id = ? ORDER BY os.id''',
                                          (order_id,)).fetchall()]


@SV.with_links
def book_delivered(limit=50):
    """Background job: book the services of delivered orders. Returns how many bookings were made."""
    from shop import booking_actions as A
    from shop.db import get_db_connection
    made = []
    with get_db_connection() as conn:
        rows = conn.execute('''SELECT os.id FROM order_services os JOIN orders o ON o.id = os.order_id
                               WHERE os.booking_id IS NULL AND o.status = ? ORDER BY os.id LIMIT ?''', (DELIVERED, limit)).fetchall()
    for r in rows:
        with get_db_connection() as conn:
            booking_id = _book_one(conn, r['id'])
            conn.commit()
        if booking_id:
            made.append(booking_id)
    for booking_id in made:
        with get_db_connection() as conn:
            b = SV.load(conn, booking_id)
        A.order_booked_messages(b)
    return len(made)


def _book_one(conn, row_id):
    from shop import booking_actions as A
    row = conn.execute('''SELECT os.*, o.user_id, o.contact_name, o.contact_phone, o.shipping_address, o.delivery_landmark,
                                 o.delivery_lat, o.delivery_lng, o.delivery_zone FROM order_services os
                          JOIN orders o ON o.id = os.order_id WHERE os.id = ? AND os.booking_id IS NULL''', (row_id,)).fetchone()
    if not row:
        return None
    service = SV.get_service(conn, row['service_id'], active_only=False)
    r = SV.rules()
    free = SV.first_free_days(SV.availability(conn, service, r), 1)
    if not free:
        return None                                 # fully booked for now: tried again on the next run
    day = free[0]
    avail = SV.availability(conn, service, r)[day]
    slot = next(s['key'] for s in avail['slots'] if s['left'])
    zone = conn.execute("SELECT id, name FROM delivery_zones WHERE name = ? AND kind = 'delivery'", (row['delivery_zone'],)).fetchone()
    d = {'user_id': row['user_id'], 'order_id': row['order_id'], 'option_label': row['option_label'], 'option_price': SV.money(row['price']),
         'addon_label': None, 'addon_price': 0, 'travel_fee': SV.money(row['travel_fee']), 'item': row['item'], 'problem': None,
         'customer_note': None, 'contact_name': row['contact_name'], 'contact_phone': row['contact_phone'],
         'zone_id': zone['id'] if zone else None, 'zone_name': zone['name'] if zone else row['delivery_zone'],
         'address': row['shipping_address'], 'landmark': row['delivery_landmark'], 'lat': row['delivery_lat'],
         'lng': row['delivery_lng'], 'day': day, 'slot': slot, 'pay': 'order', 'booked_by': 'shop'}
    booking_id = A.create(conn, service, d, r)
    conn.execute('UPDATE order_services SET booking_id = ? WHERE id = ?', (booking_id, row_id))
    return booking_id
