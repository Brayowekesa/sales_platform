"""Saved delivery addresses (Home, Office, Mum's place): picked at checkout, managed at /account/addresses.

Every function takes an open connection and the owner's user id, and only ever touches that
customer's own addresses (an id that belongs to someone else behaves as if it doesn't exist).
"""
import re

from shop.forms import KENYAN_PHONE_RE

MAX_PER_USER = 10
LABEL_SUGGESTIONS = ('Home', 'Office')
GIFT_LABEL_SUGGESTIONS = ("Mum's place", "Dad's place")
LABEL_MAX = 30


class AddressError(Exception):
    """A problem the customer can fix (shown to them as-is)."""


def clean_phone(phone):
    """Same cleaning and check as the checkout form: spaces/dashes removed, Kenyan mobile number."""
    phone = (phone or '').replace(' ', '').replace('-', '')
    return phone if re.match(KENYAN_PHONE_RE, phone) else None


def clean_label(label):
    label = ' '.join((label or '').split())[:LABEL_MAX]
    for s in LABEL_SUGGESTIONS:                         # "home" -> "Home"
        if label.lower() == s.lower():
            return s
    return label


def parse_location(text):
    """'lat,lng' from the phone's GPS -> (lat, lng), or (None, None) if missing or not a real position."""
    try:
        lat, lng = (float(v) for v in (text or '').split(','))
    except ValueError:
        return None, None
    if -90 <= lat <= 90 and -180 <= lng <= 180:
        return lat, lng
    return None, None


def list_for(conn, user_id):
    """The customer's addresses: the default first, then the most recently used (or added)."""
    rows = conn.execute('''SELECT a.*, z.name AS zone_name, z.kind AS zone_kind, z.is_active AS zone_active
                           FROM saved_addresses a LEFT JOIN delivery_zones z ON z.id = a.delivery_zone_id
                           WHERE a.user_id = ?
                           ORDER BY a.is_default DESC, COALESCE(a.last_used_at, a.created_at) DESC, a.id DESC''',
                        (user_id,)).fetchall()
    return [dict(r) for r in rows]


def last_area(conn, user_id, zones):
    """The delivery area or pickup point (one of `zones`) of the customer's last order, or None. Gifts don't count:
    they went to someone else. An order keeps the area's name, so a renamed or closed area is simply asked for again."""
    row = conn.execute('''SELECT delivery_zone, delivery_method FROM orders
                          WHERE user_id = ? AND COALESCE(is_gift, 0) = 0 AND delivery_zone IS NOT NULL
                          ORDER BY order_date DESC, id DESC LIMIT 1''', (user_id,)).fetchone()
    return next((z for z in zones if row and z['name'] == row['delivery_zone']
                 and (z['kind'] == 'pickup') == (row['delivery_method'] == 'pickup')), None)


def get(conn, user_id, address_id):
    """One address, only if it belongs to this customer (None otherwise, or for a bad id)."""
    try:
        address_id = int(address_id)
    except (TypeError, ValueError):
        return None
    row = conn.execute('SELECT * FROM saved_addresses WHERE id = ? AND user_id = ?', (address_id, user_id)).fetchone()
    return dict(row) if row else None


def count(conn, user_id):
    return conn.execute('SELECT COUNT(*) FROM saved_addresses WHERE user_id = ?', (user_id,)).fetchone()[0]


def _check(conn, data):
    """Validated copy of an address, or AddressError."""
    label = clean_label(data.get('label'))
    name = ' '.join((data.get('contact_name') or '').split())
    phone = clean_phone(data.get('contact_phone'))
    address = (data.get('address') or '').strip()
    landmark = (data.get('landmark') or '').strip() or None
    if not label:
        raise AddressError('Give the address a name, e.g. Home or Office.')
    if not name or len(name) > 80:
        raise AddressError('Enter the name of the person receiving the order.')
    if not phone:
        raise AddressError('Enter a Kenyan number like 0712345678 or +254712345678.')
    if len(address) < 5 or len(address) > 300:
        raise AddressError('Enter the delivery address (street, building, town).')
    if landmark and len(landmark) > 200:
        raise AddressError('Keep the landmark under 200 characters.')
    zone = conn.execute("SELECT id FROM delivery_zones WHERE id = ? AND kind = 'delivery' AND is_active = 1",
                        (data.get('delivery_zone_id') or 0,)).fetchone()
    if not zone:
        raise AddressError('Choose a delivery area.')
    lat, lng = data.get('lat'), data.get('lng')
    if lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
        lat = lng = None
    return {'label': label, 'contact_name': name, 'contact_phone': phone, 'delivery_zone_id': zone['id'],
            'address': address, 'landmark': landmark, 'lat': lat, 'lng': lng, 'is_gift': 1 if data.get('is_gift') else 0}


def save(conn, user_id, data, address_id=None, replace_same_label=True):
    """Add an address, or update one. Saving under a label the customer already has (e.g. "Home")
    updates that address (or, with replace_same_label=False, is refused). Returns the address id; raises AddressError."""
    v = _check(conn, data)
    same_label = conn.execute('SELECT id, label FROM saved_addresses WHERE user_id = ? AND LOWER(label) = LOWER(?)',
                              (user_id, v['label'])).fetchone()
    if address_id is not None:
        if not get(conn, user_id, address_id):
            raise AddressError('That address is not on your account.')
        if same_label and same_label['id'] != int(address_id):
            raise AddressError(f"You already have an address called {same_label['label']}. Choose another name.")
        conn.execute('''UPDATE saved_addresses SET label = ?, contact_name = ?, contact_phone = ?, delivery_zone_id = ?,
                        address = ?, landmark = ?, lat = ?, lng = ?, is_gift = ? WHERE id = ? AND user_id = ?''',
                     (v['label'], v['contact_name'], v['contact_phone'], v['delivery_zone_id'], v['address'], v['landmark'],
                      v['lat'], v['lng'], v['is_gift'], int(address_id), user_id))
        return int(address_id)
    if same_label and not replace_same_label:
        raise AddressError(f"You already have an address called {same_label['label']}. Choose another name, or edit that one.")
    if same_label:
        v['label'] = same_label['label']               # keep the spelling they already have
    elif count(conn, user_id) >= MAX_PER_USER:
        raise AddressError(f'You can save up to {MAX_PER_USER} addresses. Delete one you no longer use first.')
    first = count(conn, user_id) == 0
    conn.execute('''INSERT INTO saved_addresses (user_id, label, contact_name, contact_phone, delivery_zone_id, address,
                                                 landmark, lat, lng, is_gift, is_default)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (user_id, label) DO UPDATE SET
                        contact_name = excluded.contact_name, contact_phone = excluded.contact_phone,
                        delivery_zone_id = excluded.delivery_zone_id, address = excluded.address,
                        landmark = excluded.landmark, lat = excluded.lat, lng = excluded.lng, is_gift = excluded.is_gift''',
                 (user_id, v['label'], v['contact_name'], v['contact_phone'], v['delivery_zone_id'], v['address'],
                  v['landmark'], v['lat'], v['lng'], v['is_gift'], 1 if first else 0))
    return conn.execute('SELECT id FROM saved_addresses WHERE user_id = ? AND label = ?', (user_id, v['label'])).fetchone()['id']


def delete(conn, user_id, address_id):
    """Delete one of the customer's addresses. If it was the default, the most recently used one takes over."""
    address = get(conn, user_id, address_id)
    if not address:
        return False
    conn.execute('DELETE FROM saved_addresses WHERE id = ? AND user_id = ?', (address['id'], user_id))
    if address['is_default']:
        rest = list_for(conn, user_id)
        if rest:
            set_default(conn, user_id, rest[0]['id'])
    return True


def set_default(conn, user_id, address_id):
    """Make this address the one checkout picks first. False if it isn't the customer's."""
    address = get(conn, user_id, address_id)
    if not address:
        return False
    conn.execute('UPDATE saved_addresses SET is_default = CASE WHEN id = ? THEN 1 ELSE 0 END WHERE user_id = ?',
                 (address['id'], user_id))
    return True


def mark_used(conn, user_id, address_id):
    conn.execute('UPDATE saved_addresses SET last_used_at = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?',
                 (int(address_id), user_id))
