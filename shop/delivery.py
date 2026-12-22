"""Packing proof (photos/video of the exact item before dispatch) and the delivery PIN."""
import hashlib
import hmac
import os
import secrets
import uuid

from flask import current_app
from itsdangerous import BadSignature, SignatureExpired

from shop.extensions import token_serializer
from shop.security import is_real_image

VIDEO_EXTENSIONS = {'mp4', 'mov', 'm4v', '3gp', 'webm'}
PHOTO_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
MAX_PROOF_FILES = 10
MAX_VIDEO_MB = 25


def _extension(filename):
    return filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''


def is_real_video(file_storage):
    """MP4/MOV/3GP files have 'ftyp' at byte 4; WebM starts with the EBML header."""
    head = file_storage.stream.read(16)
    file_storage.stream.seek(0)
    return head[4:8] == b'ftyp' or head.startswith(b'\x1a\x45\xdf\xa3')


def is_real_webp(file_storage):
    head = file_storage.stream.read(16)
    file_storage.stream.seek(0)
    return head[:4] == b'RIFF' and head[8:12] == b'WEBP'


def classify_proof_upload(file_storage):
    """'photo', 'video', or None if the file isn't a real photo/video (checked by content, not just the name)."""
    ext = _extension(file_storage.filename or '')
    if ext in PHOTO_EXTENSIONS and (is_real_image(file_storage) or is_real_webp(file_storage)):
        return 'photo'
    if ext in VIDEO_EXTENSIONS and is_real_video(file_storage):
        return 'video'
    return None


def save_proof_file(file_storage):
    """Save into the private proof folder; returns the stored file name."""
    ext = _extension(file_storage.filename or '')
    name = uuid.uuid4().hex + (f'.{ext}' if ext in PHOTO_EXTENSIONS | VIDEO_EXTENSIONS else '')   # keep the type, drop the name
    path = os.path.join(current_app.config['PROOF_FOLDER'], name)
    if ext in PHOTO_EXTENSIONS:
        from shop.images import save_clean_image
        try:
            save_clean_image(file_storage, path)     # removes GPS/camera data from staff phone photos
            return name
        except ValueError:
            file_storage.stream.seek(0)            # already checked as a picture: keep the original
    file_storage.save(path)
    return name


def proof_file_path(name):
    # name comes from our own database, but never let it point outside the folder
    folder = os.path.realpath(current_app.config['PROOF_FOLDER'])
    path = os.path.realpath(os.path.join(folder, name))
    return path if path.startswith(folder + os.sep) and os.path.isfile(path) else None


def delete_proof_file(name):
    path = proof_file_path(name)
    if path:
        try:
            os.remove(path)
        except OSError as e:
            current_app.logger.error(f'Could not delete proof file {name}: {e}')


def new_delivery_pin():
    return f'{secrets.randbelow(10000):04d}'


def _pin_tag(order_id):
    """Short fingerprint of the order's current PIN and rider: a new PIN (order sent again) or another rider retires
    the old links."""
    from shop.db import get_db_connection
    with get_db_connection() as conn:
        row = conn.execute('SELECT delivery_pin, rider_id FROM orders WHERE id = ?', (order_id,)).fetchone()
    pin = (row['delivery_pin'] if row else None) or ''
    if row and row['rider_id']:
        pin += f":{row['rider_id']}"
    return hmac.new(current_app.config['SECRET_KEY'].encode(), f'rider:{order_id}:{pin}'.encode(), hashlib.sha256).hexdigest()[:12]


def rider_token(order_id):
    return token_serializer().dumps({'o': order_id, 'p': _pin_tag(order_id)}, salt='rider-link')


def order_from_rider_token(token):
    """Order id from a rider link, or None if the link is invalid, older than RIDER_LINK_DAYS,
    or made for an earlier PIN."""
    try:
        data = token_serializer().loads(token, salt='rider-link', max_age=current_app.config['RIDER_LINK_DAYS'] * 86400)
        order_id = int(data['o'])
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        return None
    return order_id if hmac.compare_digest(str(data.get('p', '')), _pin_tag(order_id)) else None


# --- The rider could not deliver ---
# key: (what the rider picks, what the customer reads in the order's updates)
FAIL_REASONS = {
    'no_answer': ('Nobody answers the phone', 'The rider could not reach anyone by phone. We will call to plan another delivery.'),
    'later': ('They want another time', 'Another delivery time was asked for. We will call to agree on it.'),
    'address': ("I can't find the address", 'The rider could not find the address. We will call for directions.'),
    'no_money': ("They can't pay now", 'The payment was not ready. We will call to plan another delivery.'),
    'refused': ("They don't want the parcel", 'The parcel was not accepted. We will call about it.'),
}
MAX_FAIL_REPORTS_PER_DAY = 6


def report_failed_delivery(order_id, reason):
    """The rider says why the parcel wasn't handed over: shown in the order's updates, and staff get an alert.
    The order stays Shipped, so the same link and PIN still work if the customer calls back. Returns (ok, message)."""
    from shop import alerts, statuses as S
    from shop.db import get_db_connection
    from shop.payments import record_order_status
    from shop.security import log_activity, rate_limited, record_rate_event
    if reason not in FAIL_REASONS:
        return False, 'Choose what happened.'
    label, note = FAIL_REASONS[reason]
    key = f'order:{order_id}'
    if rate_limited('delivery_fail', f'{key}:{reason}', 1, 10) or rate_limited('delivery_fail', key, MAX_FAIL_REPORTS_PER_DAY, 24 * 60):
        return True, 'This is already saved for the shop. Call them if you need an answer now.'       # tapped twice
    with get_db_connection() as conn:
        order = conn.execute('SELECT status FROM orders WHERE id = ?', (order_id,)).fetchone()
        if not order or order['status'] != S.SHIPPED:
            return False, "This order isn't out for delivery right now. Check with the shop."
        record_order_status(conn, order_id, S.DELIVERY_ATTEMPTED, note)
        conn.commit()
    record_rate_event('delivery_fail', f'{key}:{reason}')
    record_rate_event('delivery_fail', key)
    log_activity('Rider could not deliver', details=f'Order ID: {order_id}, {label}')
    sent = alerts.delivery_problem(order_id, label)
    if not sent or not any(sent.values()):          # no alert phone or email set up (or SMS held back at night)
        return True, 'Saved for the shop. Please also call or WhatsApp them now, so they see it. Keep the parcel until they answer.'
    return True, 'Thank you, the shop has been told and will call the customer. Keep the parcel until the shop calls you.'


def failed_deliveries(conn):
    """Orders still out for delivery whose latest update is a failed attempt: staff need to call the customer."""
    from shop import statuses as S
    return conn.execute('''SELECT o.id, o.contact_name, h.note, h.created_at FROM orders o
                           JOIN order_status_history h ON h.id = (SELECT MAX(id) FROM order_status_history WHERE order_id = o.id)
                           WHERE o.status = ? AND h.status = ? ORDER BY h.id''', (S.SHIPPED, S.DELIVERY_ATTEMPTED)).fetchall()
