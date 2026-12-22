"""Accounts: register, verify email, login/logout, password reset."""
from shop.views.account import start_two_factor_login
import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta
from markupsafe import Markup
from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user
from itsdangerous import BadSignature
from werkzeug.security import check_password_hash, generate_password_hash
from shop import guest_cart, referrals
from shop.db import IntegrityError, get_db_connection
from shop.extensions import token_serializer
from shop.forms import LoginCodeForm, LoginCodeRequestForm, LoginForm, RegistrationForm, RequestResetForm, ResetPasswordForm, VerifyEmailForm
from shop.models import end_other_sessions, forget_this_person, load_user
from shop.notifications import _password_fingerprint, send_account_exists_email, send_login_code_email, send_password_reset_email, send_verification_email
from shop.security import LOGIN_LOCK_MINUTES, LOGIN_MAX_FAILS_PER_ACCOUNT, LOGIN_MAX_FAILS_PER_ACCOUNT_ALL, LOGIN_MAX_FAILS_PER_IP, clear_rate_events, client_ip, is_safe_next_url, log_activity, rate_limited, record_rate_event


bp = Blueprint('auth', __name__)


MAX_VERIFICATION_ATTEMPTS = 5
VERIFY_FAILS_PER_IP = 30          # wrong verification codes per network per hour
VERIFY_EMAILS_PER_DAY = 5         # new-code emails per account per day

# Checked when the username/email doesn't exist, so a login takes the same time either way
# (otherwise the response time would tell an attacker which accounts exist)
_DUMMY_HASH = generate_password_hash('not-a-real-password')


def _may_send_code(user_id):
    """At most VERIFY_EMAILS_PER_DAY verification emails per account (stops email bombing)."""
    if rate_limited('verify_mail', str(user_id), VERIFY_EMAILS_PER_DAY, 24 * 60):
        return False
    record_rate_event('verify_mail', str(user_id))
    return True


def generate_verification_code():
    return f"{secrets.randbelow(1_000_000):06d}"


def is_allowed_registration_email(email):
    allowed = current_app.config.get('ALLOWED_REGISTER_EMAILS', set())
    normalized = (email or '').strip().lower()
    if not normalized:
        return False
    if not allowed:
        return True
    return normalized in allowed


def find_account(conn, identifier):
    """The account for what someone typed at login: their email, or their username in any mix of capitals
    (phone keyboards start with a capital). Old accounts whose names differ only in capitals need the exact name."""
    identifier = (identifier or '').strip()
    if '@' in identifier:
        return conn.execute('SELECT * FROM users WHERE lower(email) = lower(?)', (identifier,)).fetchone()
    rows = conn.execute('SELECT * FROM users WHERE lower(username) = lower(?)', (identifier,)).fetchall()
    return next((r for r in rows if r['username'] == identifier), rows[0] if len(rows) == 1 else None)


def _unfinished_signup(conn):
    """The account this browser just created and hasn't verified yet, or None."""
    email = session.get('signup_email')
    return conn.execute('SELECT id, username, email FROM users WHERE lower(email) = lower(?) AND COALESCE(confirmed, 0) = 0',
                        (email,)).fetchone() if email else None


@bp.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('store.index'))
    if is_safe_next_url(request.args.get('next')):
        session[guest_cart.SIGNUP_KEY] = request.args['next']      # e.g. back to checkout once verified
    form = RegistrationForm()
    if request.method == 'GET' and request.args.get('fix'):       # "Wrong email? Correct it" on the code page
        with get_db_connection() as conn:
            unfinished = _unfinished_signup(conn)
        if unfinished:
            form.username.data, form.email.data = unfinished['username'], unfinished['email']
    if form.validate_on_submit():
        email_value = form.email.data.lower()
        if rate_limited('register_ip', client_ip(), 10, 60):
            flash('Too many sign-ups from your network. Please try again later.', 'warning')
            return render_template('register.html', title='Register', form=form)
        if not is_allowed_registration_email(email_value):
            flash('This app is configured for approved email addresses only. Please use the registered administrator email.', 'danger')
            return render_template('register.html', title='Register', form=form)

        with get_db_connection() as conn:
            # Signing up again with the same name or email, before verifying, corrects that sign-up
            # (a mistyped email would otherwise hold the username for good)
            redo = _unfinished_signup(conn)
            if redo and form.username.data.lower() != redo['username'].lower() and email_value != redo['email'].lower():
                redo = None           # someone else signing up on the same phone
            redo_id = redo['id'] if redo else 0
            email_taken = conn.execute('SELECT 1 FROM users WHERE lower(email) = lower(?) AND id <> ?', (email_value, redo_id)).fetchone()
            name_taken = conn.execute('SELECT 1 FROM users WHERE lower(username) = lower(?) AND id <> ?', (form.username.data, redo_id)).fetchone()
        if name_taken:
            flash('This username is already taken. Please choose another.', 'danger')
            return render_template('register.html', title='Register', form=form)
        if email_taken:
            # Same answer as a new sign-up (don't reveal who has an account); the owner gets an email
            record_rate_event('register_ip', client_ip())
            send_account_exists_email(email_value)
            flash('Registration successful! Check your email for the 6-digit verification code.', 'success')
            return redirect(url_for('auth.verify_email', email=email_value))
        hashed_password = generate_password_hash(form.password.data)
        code = generate_verification_code()
        expires_at = (datetime.utcnow() + timedelta(minutes=15)).strftime('%Y-%m-%d %H:%M:%S')
        try:
            with get_db_connection() as conn:
                corrected = redo and conn.execute(
                    '''UPDATE users SET username = ?, email = ?, password_hash = ?, verification_code = ?,
                       verification_code_expires = ?, verification_attempts = 0 WHERE id = ? AND COALESCE(confirmed, 0) = 0''',
                    (form.username.data, email_value, hashed_password, code, expires_at, redo_id)).rowcount
                if not corrected:
                    cur = conn.execute(
                        'INSERT INTO users (username, email, password_hash, confirmed, verification_code, verification_code_expires) VALUES (?, ?, ?, ?, ?, ?)',
                        (form.username.data, email_value, hashed_password, 0, code, expires_at)
                    )
                    inviter = referrals.inviter_for_code(conn, session.get('ref')) if session.get('ref') else None
                    if inviter and referrals.invite_amount():
                        referrals.welcome_new_customer(conn, cur.lastrowid, inviter['id'])
                conn.commit()
            session.pop('ref', None)
            session['signup_email'] = email_value      # this browser may log straight in once the code is right
            record_rate_event('register_ip', client_ip())
            sent = send_verification_email(email_value, code)
            if sent:
                flash('Registration successful! Check your email for the 6-digit verification code.', 'success')
            else:
                flash("Your account is created, but we couldn't send the code email. Tap 'send a new code' below in a minute, or contact us.", 'warning')
            log_activity("User registration initiated", details=f"Username: {form.username.data}")
            return redirect(url_for('auth.verify_email', email=email_value))
        except IntegrityError:
            with get_db_connection() as conn:
                existing_username = conn.execute('SELECT id FROM users WHERE username = ?', (form.username.data,)).fetchone()
            if existing_username:
                flash('This username is already taken. Please choose another.', 'danger')   # usernames are public anyway
            else:
                # Don't reveal on the page that this email has an account: tell the owner by email instead
                record_rate_event('register_ip', client_ip())
                send_account_exists_email(email_value)
                flash('Registration successful! Check your email for the 6-digit verification code.', 'success')
                return redirect(url_for('auth.verify_email', email=email_value))
        except Exception as e:
            current_app.logger.exception('Request failed')
            flash('Sorry, something went wrong. Please try again.', 'danger')
            log_activity("User registration failed", details=f"Username: {form.username.data}, Error: {str(e)}")
    return render_template('register.html', title='Register', form=form)


@bp.route('/verify_email', methods=['GET', 'POST'])
def verify_email():
    default_email = request.args.get('email', '')
    form = VerifyEmailForm(email=default_email)
    if form.validate_on_submit():
        email = form.email.data
        submitted_code = form.verification_code.data.strip()

        ip = client_ip()
        if rate_limited('verify_fail_ip', ip, VERIFY_FAILS_PER_IP, 60):
            flash('Too many wrong codes from your network. Please wait an hour and try again.', 'danger')
            return render_template('verify_email.html', title='Verify Email', form=form)
        with get_db_connection() as conn:
            user = conn.execute('SELECT * FROM users WHERE lower(email) = lower(?)', (email,)).fetchone()
            if not user:
                record_rate_event('verify_fail_ip', ip)
                flash('That code is not right. Check the email address and the code.', 'danger')   # same as a wrong code
                return render_template('verify_email.html', title='Verify Email', form=form)

            if user['confirmed']:
                flash('Account already confirmed. Please login.', 'info')
                return redirect(url_for('auth.login'))

            expires_at = user['verification_code_expires']
            if not expires_at or datetime.strptime(expires_at, '%Y-%m-%d %H:%M:%S') < datetime.utcnow():
                if not _may_send_code(user['id']):
                    flash("We've sent several codes today. Please try again tomorrow, or contact us.", 'warning')
                    return render_template('verify_email.html', title='Verify Email', form=form)
                new_code = generate_verification_code()
                new_expires_at = (datetime.utcnow() + timedelta(minutes=15)).strftime('%Y-%m-%d %H:%M:%S')
                conn.execute(
                    'UPDATE users SET verification_code = ?, verification_code_expires = ?, verification_attempts = 0 WHERE id = ?',
                    (new_code, new_expires_at, user['id'])
                )
                conn.commit()
                send_verification_email(email, new_code)
                flash('Your verification code expired. A new one has been sent to your email.', 'warning')
                return redirect(url_for('auth.verify_email', email=email))

            # Count the try first, in one step, so parallel requests can't get extra guesses
            counted = conn.execute('UPDATE users SET verification_attempts = COALESCE(verification_attempts, 0) + 1 '
                                   'WHERE id = ? AND COALESCE(verification_attempts, 0) < ?',
                                   (user['id'], MAX_VERIFICATION_ATTEMPTS)).rowcount
            conn.commit()
            if not counted or not secrets.compare_digest(submitted_code.encode(), (user['verification_code'] or '').encode()):
                record_rate_event('verify_fail_ip', ip)
                attempts = (user['verification_attempts'] or 0) + 1
                if attempts >= MAX_VERIFICATION_ATTEMPTS:
                    if not _may_send_code(user['id']):
                        flash("Too many incorrect codes, and we've sent several codes today. Please try again tomorrow.", 'warning')
                        return render_template('verify_email.html', title='Verify Email', form=form)
                    # Too many wrong guesses: throw this code away and send a fresh one
                    new_code = generate_verification_code()
                    new_expires_at = (datetime.utcnow() + timedelta(minutes=15)).strftime('%Y-%m-%d %H:%M:%S')
                    conn.execute(
                        'UPDATE users SET verification_code = ?, verification_code_expires = ?, verification_attempts = 0 WHERE id = ?',
                        (new_code, new_expires_at, user['id'])
                    )
                    conn.commit()
                    send_verification_email(user['email'], new_code)
                    log_activity("Verification code reset after failed attempts", details=f"Email: {user['email']}")
                    flash('Too many incorrect codes. We sent a new code to your email.', 'warning')
                    return redirect(url_for('auth.verify_email', email=user['email']))
                flash(f'Invalid verification code. {MAX_VERIFICATION_ATTEMPTS - attempts} attempt(s) left.', 'danger')
                return render_template('verify_email.html', title='Verify Email', form=form)

            conn.execute(
                'UPDATE users SET confirmed = 1, verification_code = NULL, verification_code_expires = NULL, verification_attempts = 0 WHERE id = ?',
                (user['id'],)
            )
            conn.commit()

        log_activity("Email verified", details=f"Email: {email}")
        if (session.get('signup_email') or '').lower() == user['email'].lower():
            # Signed up in this browser a moment ago: log them in and carry on (e.g. back to checkout)
            session.pop('signup_email', None)
            next_page = session.pop(guest_cart.SIGNUP_KEY, None)
            login_user(load_user(user['id']))
            flash('Your account is verified and you are logged in.', 'success')
            with get_db_connection() as conn:
                invited = referrals.waiting_for_phone(conn, user['id'])
            if invited:
                flash(Markup('Your friend sent you {}. <a href="{}">Confirm your phone number</a> to get it.').format(
                    f'KSh {referrals.reward_amount():,.0f} credit', url_for('account.phone', next=next_page if is_safe_next_url(next_page) else None)), 'info')
            return redirect(next_page if is_safe_next_url(next_page) else url_for('store.index'))
        flash('Your account has been verified! You can now log in.', 'success')
        return redirect(url_for('auth.login'))

    return render_template('verify_email.html', title='Verify Email', form=form)


@bp.route('/verify_email/resend', methods=['POST'])
def resend_verification_code():
    """Send a fresh verification code (at most one per minute per account)."""
    email = (request.form.get('email') or '').strip().lower()
    if email:
        with get_db_connection() as conn:
            user = conn.execute('SELECT * FROM users WHERE lower(email) = lower(?)', (email,)).fetchone()
            if user and not user['confirmed']:
                expires = user['verification_code_expires']
                issued_at = (datetime.strptime(expires, '%Y-%m-%d %H:%M:%S') - timedelta(minutes=15)) if expires else None
                if issued_at and datetime.utcnow() - issued_at < timedelta(seconds=60):
                    flash('Please wait a minute before asking for another code.', 'warning')
                    return redirect(url_for('auth.verify_email', email=email))
                if not _may_send_code(user['id']):
                    flash("We've sent several codes today. Please try again tomorrow, or contact us.", 'warning')
                    return redirect(url_for('auth.verify_email', email=email))
                code = generate_verification_code()
                new_expires = (datetime.utcnow() + timedelta(minutes=15)).strftime('%Y-%m-%d %H:%M:%S')
                conn.execute('UPDATE users SET verification_code = ?, verification_code_expires = ?, verification_attempts = 0 WHERE id = ?',
                             (code, new_expires, user['id']))
                conn.commit()
                send_verification_email(user['email'], code)
    # Same message whether or not the account exists
    flash('If that account is waiting for verification, a new code has been sent.', 'info')
    return redirect(url_for('auth.verify_email', email=email))


@bp.route('/confirm/<token>')
def confirm_email(token):
    try:
        email = token_serializer().loads(token, salt='email-confirm', max_age=3600) # 1 hour expiry
    except BadSignature:   # expired or tampered link
        flash('The confirmation link is invalid or has expired.', 'danger')
        return redirect(url_for('auth.register'))

    with get_db_connection() as conn:
        user = conn.execute('SELECT * FROM users WHERE lower(email) = lower(?)', (email,)).fetchone()
        if not user:
            flash('User not found.', 'danger')
            return redirect(url_for('auth.register'))
        if user['confirmed']:
            flash('Account already confirmed. Please login.', 'info')
            return redirect(url_for('auth.login'))
        conn.execute('UPDATE users SET confirmed = 1 WHERE lower(email) = lower(?)', (email,))
        conn.commit()
    flash('Your account has been confirmed! You can now log in.', 'success')
    log_activity("Email confirmed", details=f"Email: {email}")
    return redirect(url_for('auth.login'))


@bp.route('/r/<code>')
def invite_link(code):
    """A friend's invite link: remember who invited them, then sign up."""
    with get_db_connection() as conn:
        inviter = referrals.inviter_for_code(conn, code)
    amount = referrals.invite_amount()
    if current_user.is_authenticated:
        flash('Invite links are for new customers - share your own from "Invite friends".', 'info')
        return redirect(url_for('store.index'))
    if inviter and not amount:
        flash('Invites are paused right now, but you are welcome to join!', 'info')
        return redirect(url_for('auth.register'))
    if not inviter:
        flash('That invite link is not valid any more, but you are welcome to join!', 'info')
        return redirect(url_for('auth.register'))
    session['ref'] = code.strip().upper()[:12]
    flash(f'Your friend invited you! Create an account and get KSh {amount:,.0f} off your first order.', 'success')
    return redirect(url_for('auth.register'))


@bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('store.index'))
    form = LoginForm()
    if form.validate_on_submit():
        login_identifier = form.login_identifier.data
        password = form.password.data
        with get_db_connection() as conn:
            user_data = find_account(conn, login_identifier)

            # Too many wrong passwords? The tight limit is per account *and* network, so someone
            # else typing a customer's username can't lock the customer out; a much higher limit
            # covers guessing from many networks. Either way an emailed code still gets them in.
            account_key = f"user:{user_data['id']}" if user_data else f"name:{login_identifier.lower()}"
            ip = client_ip()
            if (rate_limited('login_fail_account_ip', f'{account_key}|{ip}', LOGIN_MAX_FAILS_PER_ACCOUNT, LOGIN_LOCK_MINUTES)
                    or rate_limited('login_fail_account', account_key, LOGIN_MAX_FAILS_PER_ACCOUNT_ALL, LOGIN_LOCK_MINUTES)
                    or rate_limited('login_fail_ip', ip, LOGIN_MAX_FAILS_PER_IP, LOGIN_LOCK_MINUTES)):
                log_activity('Login blocked (too many failed attempts)', user_id=user_data['id'] if user_data else None, details=f"IP: {ip}")
                flash(f'Too many failed login attempts. Please wait {LOGIN_LOCK_MINUTES} minutes, or get a sign-in code by email.', 'danger')
                return render_template('login.html', title='Login', form=form, locked=True)

            if user_data:
                user_obj = load_user(user_data['id'])      # full user, incl. its current login version
                if user_obj.verify_password(password):
                    clear_rate_events('login_fail_account_ip', f'{account_key}|{ip}')
                    if user_obj.confirmed and user_data['totp_enabled']:
                        # Password is right; now ask for the authenticator code before logging in
                        start_two_factor_login(user_obj.id, form.remember.data, request.args.get('next'))
                        return redirect(url_for('account.login_code'))
                    if user_obj.confirmed:
                        login_user(user_obj, remember=form.remember.data)
                        log_activity('Logged in', user_id=user_obj.id)
                        flash('Logged in successfully.', 'success')
                        next_page = request.args.get('next')
                        if not is_safe_next_url(next_page):
                            next_page = None
                        return redirect(next_page or url_for('store.index'))
                    else:
                        flash('Please verify your email with the 6-digit code before logging in.', 'warning')
                        return redirect(url_for('auth.verify_email', email=user_obj.email))
                else:
                    flash('Invalid username/email or password.', 'danger')
            else:
                check_password_hash(_DUMMY_HASH, password)        # same time as a real check
                flash('Invalid username/email or password.', 'danger')
            # Only reached on a failed login
            record_rate_event('login_fail_account_ip', f'{account_key}|{ip}')
            record_rate_event('login_fail_account', account_key)
            record_rate_event('login_fail_ip', ip)
            if user_data:
                log_activity('Failed login', user_id=user_data['id'], details=f"IP: {ip}")
    return render_template('login.html', title='Login', form=form)


LOGIN_CODE_KEY = 'login_mail_code'
LOGIN_CODE_SECONDS = 10 * 60


def _login_code_mac(uid, code, expires):
    """Only a keyed hash goes in the (readable) session cookie, never the code itself."""
    key = current_app.config['SECRET_KEY'].encode()
    return hmac.new(key, f'login-code:{uid}:{code}:{expires}'.encode(), hashlib.sha256).hexdigest()


@bp.route('/login/email', methods=['GET', 'POST'])
def login_email_code():
    """Step 1 of logging in with an emailed one-time code (the way in while a login is locked)."""
    if current_user.is_authenticated:
        return redirect(url_for('store.index'))
    form = LoginCodeRequestForm()
    if request.method == 'GET' and request.args.get('who'):
        form.login_identifier.data = request.args['who'][:120]
    if form.validate_on_submit():
        ip = client_ip()
        if rate_limited('login_code_ip', ip, 5, 60):
            flash('Too many code requests. Please try again in an hour.', 'warning')
            return redirect(url_for('auth.login'))
        record_rate_event('login_code_ip', ip)
        with get_db_connection() as conn:
            user = find_account(conn, form.login_identifier.data)
        code = generate_verification_code()
        expires = int(time.time()) + LOGIN_CODE_SECONDS
        uid = user['id'] if user and user['confirmed'] else None
        nxt = request.args.get('next')
        # Same answer whether or not the account exists, so this can't be used to find accounts.
        session[LOGIN_CODE_KEY] = {'uid': uid, 'exp': expires, 'mac': _login_code_mac(uid, code, expires),
                                   'next': nxt if is_safe_next_url(nxt) else None}
        if uid and not rate_limited('login_code_mail', str(uid), 3, 60):
            record_rate_event('login_code_mail', str(uid))
            send_login_code_email(user['email'], code)
            log_activity('Sign-in code emailed', user_id=uid, details=f'IP: {ip}')
        flash('If that account exists, we have emailed it a 6-digit sign-in code.', 'info')
        return redirect(url_for('auth.login_email_enter'))
    return render_template('login_email.html', form=form, title='Log in with an emailed code')


@bp.route('/login/email/code', methods=['GET', 'POST'])
def login_email_enter():
    """Step 2: enter the emailed code."""
    pending = session.get(LOGIN_CODE_KEY)
    if not pending or time.time() > pending['exp']:
        session.pop(LOGIN_CODE_KEY, None)
        flash('That code has expired. Please ask for a new one.', 'info')
        return redirect(url_for('auth.login_email_code'))
    form = LoginCodeForm()
    if form.validate_on_submit():
        uid, mac = pending['uid'], pending['mac']
        fail_key = f'user:{uid}' if uid else f'ip:{client_ip()}'
        if rate_limited('login_code_fail', fail_key, 5, 15):
            session.pop(LOGIN_CODE_KEY, None)
            flash('Too many wrong codes. Please wait 15 minutes and ask for a new one.', 'danger')
            return redirect(url_for('auth.login'))
        right = uid and hmac.compare_digest(mac, _login_code_mac(uid, form.code.data.strip(), pending['exp']))
        if right and not rate_limited('login_code_used', mac, 1, 24 * 60):     # each code works once
            record_rate_event('login_code_used', mac)
            session.pop(LOGIN_CODE_KEY, None)
            clear_rate_events('login_code_fail', fail_key)
            clear_rate_events('login_fail_account_ip', f'user:{uid}|{client_ip()}')
            with get_db_connection() as conn:
                totp = conn.execute('SELECT totp_enabled FROM users WHERE id = ?', (uid,)).fetchone()['totp_enabled']
            if totp:     # the email replaces the password, not the authenticator
                start_two_factor_login(uid, False, pending['next'])
                return redirect(url_for('account.login_code'))
            login_user(load_user(uid))
            log_activity('Logged in (emailed code)', user_id=uid, details=f'IP: {client_ip()}')
            flash('Logged in successfully.', 'success')
            return redirect(pending['next'] or url_for('store.index'))
        record_rate_event('login_code_fail', fail_key)
        flash('That code is not right. Check the email and try again.', 'danger')
    return render_template('login_email.html', form=form, entering=True, title='Enter your sign-in code')


@bp.route('/logout', methods=['POST']) # CORRECTED: Use POST for logout
@login_required
def logout():
    log_activity('Logged out', user_id=current_user.id)
    forget_this_person()
    flash('You have been logged out.', 'success')
    return redirect(url_for('auth.login'))


@bp.route("/reset_password", methods=['GET', 'POST'])
def reset_request():
    """Email a reset link. Also for someone logged in who no longer knows their password."""
    back = url_for('account.security' if current_user.is_authenticated else 'auth.login')
    form = RequestResetForm()
    if request.method == 'GET' and current_user.is_authenticated:
        form.email.data = current_user.email
    if form.validate_on_submit():
        email_key = form.email.data.lower()
        if rate_limited('reset_ip', client_ip(), 5, 60) or rate_limited('reset_email', email_key, 3, 60):
            flash('Too many reset requests. Please try again in an hour.', 'warning')
            return redirect(back)
        record_rate_event('reset_ip', client_ip())
        record_rate_event('reset_email', email_key)
        with get_db_connection() as conn:
            user = conn.execute("SELECT * FROM users WHERE lower(email) = lower(?)", (email_key,)).fetchone()
        if user:
            send_password_reset_email(user['email'], user['password_hash'])
        # Same message either way so the form can't be used to check which emails have accounts
        flash('If an account with that email exists, a reset link has been sent.', 'info')
        return redirect(back)
    return render_template('reset_request.html', title='Reset Password', form=form)


@bp.route("/reset_password/<token>", methods=['GET', 'POST'])
def reset_token(token):
    # Works while logged in too: the link in the email must never silently do nothing
    try:
        email, fingerprint = token_serializer().loads(token, salt='password-reset', max_age=3600) # 1 hour expiry
    except (BadSignature, ValueError, TypeError):   # expired, tampered or old-format link
        flash('That reset link is invalid or has expired.', 'warning')
        return redirect(url_for('auth.reset_request'))
    with get_db_connection() as conn:
        user = conn.execute("SELECT id, password_hash FROM users WHERE lower(email) = lower(?)", (email,)).fetchone()
    if not user or not secrets.compare_digest(fingerprint, _password_fingerprint(user['password_hash'])):
        flash('That reset link has already been used. Please request a new one.', 'warning')
        return redirect(url_for('auth.reset_request'))

    form = ResetPasswordForm()
    if form.validate_on_submit():
        hashed_password = generate_password_hash(form.password.data)
        with get_db_connection() as conn:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hashed_password, user['id']))
            end_other_sessions(conn, user['id'])          # anyone logged in with the old password is logged out
            conn.commit()
        flash('Your password has been updated! You are now able to log in.', 'success')
        log_activity("Password reset successfully", details=f"Email: {email}")
        return redirect(url_for('auth.login'))
    return render_template('reset_token.html', title='Reset Password', form=form)
