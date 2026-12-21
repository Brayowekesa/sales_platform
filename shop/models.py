"""The logged-in user."""
from flask import current_app, request, session
from flask_login import UserMixin, login_user, logout_user, user_logged_in
from werkzeug.security import check_password_hash
from shop.db import get_db_connection
from shop.extensions import login_manager


class User(UserMixin):
    def __init__(self, id, username, email, password_hash, is_admin=0, confirmed=0, totp_enabled=0, session_version=0,
                 role=None, is_guest=0):
        self.id = id
        self.username = username
        self.email = email
        self.password_hash = password_hash
        self.is_admin = is_admin
        self.confirmed = confirmed
        self.totp_enabled = bool(totp_enabled)   # two-step login turned on
        self.session_version = session_version or 0
        self.role = role                         # staff only: owner, manager or packer (see shop/roles.py)
        self.is_guest = bool(is_guest)           # a guest-checkout row: can never be logged in to

    def get_id(self):
        # Stored in the session and the "remember me" cookie. Raising session_version (password
        # changed, two-step login turned on/off) makes every older login stop working.
        return f'{self.id}.{self.session_version}'

    def verify_password(self, password):
        return check_password_hash(self.password_hash, password)


def load_user(user_id):
    """The user with this database id (or None)."""
    with get_db_connection() as conn:
        user_data = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user_data:
        return None
    return User(
        id=user_data['id'],
        username=user_data['username'],
        email=user_data['email'],
        password_hash=user_data['password_hash'],
        is_admin=user_data['is_admin'],
        confirmed=user_data['confirmed'],
        totp_enabled=user_data['totp_enabled'],
        session_version=user_data['session_version'],
        role=user_data['role'],
        is_guest=user_data['is_guest'],
    )


@login_manager.user_loader
def load_user_from_session(token):
    """Session/cookie value 'id.version' -> user, only if the version is still current."""
    try:
        user_id, version = (int(part) for part in str(token).split('.'))
    except ValueError:
        return None                      # old-style or tampered value: log in again
    user = load_user(user_id)
    if user and user.is_guest:
        return None                      # guest-checkout rows are never a login (see shop/guest_orders.py)
    return user if user and user.session_version == version else None


@user_logged_in.connect
def _bring_guest_orders(app, user):
    """Guest orders the person asked to keep ("Create an account" / "Log in" on the order page) join the account."""
    from flask import flash
    from shop import guest_orders
    ids = session.pop(guest_orders.CLAIM_KEY, None)
    if not ids:
        return
    try:
        with get_db_connection() as conn:
            moved = guest_orders.claim(conn, user.id, ids)
            if moved:
                conn.execute('''UPDATE users SET phone = COALESCE(phone, (SELECT CASE WHEN is_gift = 1 THEN sender_phone ELSE contact_phone END
                                                                FROM orders WHERE id = ?)) WHERE id = ?''',
                             (ids[-1], user.id))
        guest_orders.forget(ids)
        if moved:
            flash('Your order is now in your account, under My Orders.' if moved == 1
                  else f'Your {moved} orders are now in your account, under My Orders.', 'success')
    except Exception:
        app.logger.exception('Could not move guest orders into the account')


@user_logged_in.connect
def _bring_guest_cart(app, user):
    """Whatever a visitor put in their cart before logging in (or signing up) joins their account cart."""
    from shop import guest_cart
    if not guest_cart.items():
        return
    try:
        with get_db_connection() as conn:
            moved = guest_cart.merge_into(conn, user.id)
        if moved:
            from flask import flash
            flash('The items you added before logging in are in your cart.', 'info')
    except Exception:
        app.logger.exception('Could not move the guest cart into the account cart')


def end_other_sessions(conn, user_id):
    """Log the user out everywhere (call inside the transaction that changes their password/2FA)."""
    conn.execute('UPDATE users SET session_version = COALESCE(session_version, 0) + 1 WHERE id = ?', (user_id,))


def forget_this_person():
    """Log out on this device and forget everything this visitor did here: guest orders and bookings opened by their
    link, a typed promo code, recently viewed products... The next person on a shared phone or cyber cafe computer
    starts clean. (Cleared before logout_user(), which leaves a note in the session to drop the "remember me" cookie.)"""
    session.clear()
    logout_user()


def stay_logged_in(user_id):
    """After end_other_sessions() for the current user: keep THIS device logged in."""
    remember = bool(request.cookies.get(current_app.config.get('REMEMBER_COOKIE_NAME', 'remember_token')))
    login_user(load_user(user_id), remember=remember)
