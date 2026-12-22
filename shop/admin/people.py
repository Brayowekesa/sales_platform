"""Admin: members."""
from datetime import datetime
from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from werkzeug.security import generate_password_hash
from shop.models import end_other_sessions
from shop.db import IntegrityError, get_db_connection
from shop.forms import AdminResetPasswordForm, AdminUserForm
from shop.security import admin_required, log_activity

from shop.admin import bp


@bp.route('/members')
@login_required
@admin_required
def admin_members():
    page = max(1, min(request.args.get('page', 1, type=int), 10000))   # a huge or negative page can't break the query
    per_page = 10
    search = (request.args.get('q') or '').strip()[:60]
    staff_only = request.args.get('show') == 'staff'
    where, params = 'COALESCE(is_guest, 0) = 0', []     # guest-checkout rows aren't members
    if search:
        where += " AND (lower(username) LIKE ? OR lower(email) LIKE ? OR COALESCE(phone, '') LIKE ?)"
        params += [f'%{search.lower()}%'] * 2 + [f"%{search.replace(' ', '')}%"]
    if staff_only:
        where += ' AND is_admin = 1'

    with get_db_connection() as conn:
        total_members_data = conn.execute(f'SELECT COUNT(id) FROM users WHERE {where}', params).fetchone()
        total_members_count = total_members_data[0] if total_members_data else 0

        offset = (page - 1) * per_page
        raw_members = conn.execute(
            f'SELECT id, username, email, is_admin, role, confirmed, created_at FROM users WHERE {where} '
            'ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?',
            (*params, per_page, offset)
        ).fetchall()

        members = []
        for row in raw_members:
            member_dict = dict(row) # Convert the row to a mutable dictionary
            if member_dict.get('created_at') and isinstance(member_dict['created_at'], str):
                try:
                    # Attempt to parse the datetime string. Adjust format if necessary.
                    # Common SQLite DATETIME format is '%Y-%m-%d %H:%M:%S'
                    member_dict['created_at'] = datetime.strptime(member_dict['created_at'], '%Y-%m-%d %H:%M:%S')
                except ValueError:
                    current_app.logger.warning(f"Could not parse created_at string: {member_dict['created_at']} for user ID: {member_dict['id']}")
                    # member_dict['created_at'] = None # Or keep as string
            members.append(member_dict)

        total_pages = (total_members_count + per_page - 1) // per_page if total_members_count > 0 else 0
        pagination_query_params = {k: v for k, v in (('q', search), ('show', 'staff' if staff_only else '')) if v}

    return render_template(
        'admin/members.html',
        members=members, # Pass the processed list
        title='Members', search=search, staff_only=staff_only,
        total_count=total_members_count,
        current_page=page,
        total_pages=total_pages,
        endpoint='admin.admin_members',
        query_params=pagination_query_params
    )


def _taken(form, user_id=0):
    """Another account already has this username or email, whatever the capitals (as at sign-up): "Jane" and
    "jane" would be two accounts that both log in with the same name. Marks the field; True when taken."""
    taken = False
    with get_db_connection() as conn:
        for field, column in ((form.username, 'username'), (form.email, 'email')):
            if conn.execute(f'SELECT 1 FROM users WHERE lower({column}) = lower(?) AND id != ?', (field.data, user_id)).fetchone():
                field.errors = [*field.errors, f'Another account already uses this {column}.']
                taken = True
    return taken


@bp.route('/members/add', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_add_member():
    form = AdminUserForm() # AdminUserForm from app.py (Part 3)
    if form.validate_on_submit():
        if not form.password.data: # Password is required for new user
            form.password.errors = [*form.password.errors, 'Enter a password for the new account.']
        elif not _taken(form):
            try:
                hashed_password = generate_password_hash(form.password.data)
                with get_db_connection() as conn:
                    role = form.role.data or None
                    conn.execute('''
                        INSERT INTO users (username, email, password_hash, is_admin, role, confirmed, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ''', (form.username.data, form.email.data, hashed_password,
                          1 if role else 0, role,
                          1 if form.confirmed.data else 0))
                    conn.commit()
                flash('Member added successfully!', 'success')
                log_activity("Admin added member", user_id=current_user.id, details=f"Username: {form.username.data}")
                return redirect(url_for('admin.admin_members'))
            except IntegrityError:
                flash('Username or email already exists.', 'danger')
            except Exception as e:
                current_app.logger.exception(f"Error adding member: {e}")
                flash('Could not add member. Please try again; the details are in the server log.', 'danger')
                log_activity("Admin add member failed", user_id=current_user.id, details=f"Error: {str(e)}")
    return render_template('admin/add_edit_member.html', form=form, title='Add Member', action='Add')


@bp.route('/members/edit/<int:user_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_edit_member(user_id):
    with get_db_connection() as conn:
        member = conn.execute('SELECT id, username, email, is_admin, role, confirmed FROM users WHERE id = ?', (user_id,)).fetchone()
        other_owners = conn.execute(
            "SELECT COUNT(*) FROM users WHERE is_admin = 1 AND COALESCE(role, 'owner') = 'owner' AND id != ?",
            (user_id,)).fetchone()[0]
    
    if not member:
        flash('Member not found.', 'danger')
        return redirect(url_for('admin.admin_members'))

    # opens with the current details (obj= can't read a database row, so the name and email came up empty)
    form = AdminUserForm(data=dict(member)) if request.method == 'GET' else AdminUserForm()
    current_role = (member['role'] or 'owner') if member['is_admin'] else ''
    new_role = form.role.data or None
    if form.validate_on_submit() and user_id == current_user.id and (new_role or '') != current_role:
        flash("You can't change your own staff role or remove your own admin rights. Ask another owner to do it.", 'warning')
    elif form.validate_on_submit() and current_role == 'owner' and new_role != 'owner' and not other_owners:
        flash('The shop needs at least one owner. Make someone else an owner first.', 'warning')
    elif form.validate_on_submit() and not _taken(form, user_id):
        try:
            with get_db_connection() as conn:
                if form.password.data: # If new password is provided
                    hashed_password = generate_password_hash(form.password.data)
                    conn.execute('''
                        UPDATE users SET username = ?, email = ?, password_hash = ?, is_admin = ?, role = ?, confirmed = ?
                        WHERE id = ?
                    ''', (form.username.data, form.email.data, hashed_password,
                          1 if new_role else 0, new_role,
                          1 if form.confirmed.data else 0,
                          user_id))
                    end_other_sessions(conn, user_id)
                else: # Keep old password
                    conn.execute('''
                        UPDATE users SET username = ?, email = ?, is_admin = ?, role = ?, confirmed = ?
                        WHERE id = ?
                    ''', (form.username.data, form.email.data,
                          1 if new_role else 0, new_role,
                          1 if form.confirmed.data else 0,
                          user_id))
                conn.commit()
            flash('Member updated successfully!', 'success')
            log_activity("Admin edited member", user_id=current_user.id,
                         details=f"User ID: {user_id}" + (f", role: {current_role or 'customer'} -> {new_role or 'customer'}"
                                                         if (new_role or '') != current_role else ''))
            return redirect(url_for('admin.admin_members'))
        except IntegrityError:
            flash('Username or email already exists for another user.', 'danger')
        except Exception as e:
            current_app.logger.exception(f"Error updating member {user_id}: {e}")
            flash('Could not update member. Please try again; the details are in the server log.', 'danger')
            log_activity("Admin edit member failed", user_id=current_user.id, details=f"User ID: {user_id}, Error: {str(e)}")
    elif request.method == 'GET':
        # For GET, clear password fields from pre-population as they are not the actual passwords
        form.password.data = ""
        form.confirm_password.data = ""
        form.role.data = current_role
        form.confirmed.data = bool(member['confirmed'])
            
    return render_template('admin/add_edit_member.html', form=form, title='Edit Member', member=member, action='Edit')


@bp.route('/members/delete/<int:user_id>', methods=['POST'])
@login_required
@admin_required
def admin_delete_member(user_id):
    if user_id == current_user.id:
        flash('You cannot delete your own account.', 'danger')
        return redirect(url_for('admin.admin_members'))
    try:
        with get_db_connection() as conn:
            # Orders must keep their customer, so a member with orders can't be deleted
            has_orders = conn.execute("SELECT 1 FROM orders WHERE user_id = ? LIMIT 1", (user_id,)).fetchone()
            if has_orders:
                flash('This member has orders and cannot be deleted. Remove their admin rights or reset their password instead.', 'warning')
                return redirect(url_for('admin.admin_members'))
            # Wallet history is money the shop held for them: it is kept, so the member stays too
            if conn.execute("SELECT 1 FROM wallet_entries WHERE user_id = ? LIMIT 1", (user_id,)).fetchone():
                flash('This member has wallet history and cannot be deleted. Pay back any balance first; the history is kept.', 'warning')
                return redirect(url_for('admin.admin_members'))
            # Database schema's ON DELETE constraints should handle related data
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            conn.commit()
        flash('Member deleted successfully.', 'success')
        log_activity("Admin deleted member", user_id=current_user.id, details=f"Deleted User ID: {user_id}")
    except Exception as e:
        current_app.logger.exception(f"Error deleting member {user_id}: {e}")
        flash('Could not delete member. Please try again; the details are in the server log.', 'danger')
        log_activity("Admin delete member failed", user_id=current_user.id, details=f"Deleted User ID: {user_id}, Error: {str(e)}")
    return redirect(url_for('admin.admin_members'))


@bp.route('/members/reset-password/<int:user_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_reset_user_password(user_id):
    form = AdminResetPasswordForm() # AdminResetPasswordForm from app.py (Part 3)
    with get_db_connection() as conn:
        user = conn.execute("SELECT id, username FROM users WHERE id = ?", (user_id,)).fetchone()
    
    if not user:
        flash("User not found.", "danger")
        return redirect(url_for('admin.admin_members'))

    if form.validate_on_submit():
        new_password_hash = generate_password_hash(form.new_password.data)
        try:
            with get_db_connection() as conn:
                conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_password_hash, user_id))
                end_other_sessions(conn, user_id)
                conn.commit()
            flash(f"Password for {user['username']} has been reset.", "success")
            log_activity("Admin reset user password", user_id=current_user.id, details=f"Reset password for User ID: {user_id}")
            return redirect(url_for('admin.admin_edit_member', user_id=user_id)) # Or back to admin_members
        except Exception as e:
            current_app.logger.exception(f"Error resetting password for user {user_id}: {e}")
            flash('Could not reset password. Please try again; the details are in the server log.', 'danger')
            log_activity("Admin reset user password failed", user_id=current_user.id, details=f"User ID: {user_id}, Error: {str(e)}")
    return render_template('admin/reset_user_password.html', form=form, user=user, title=f"Reset Password for {user['username']}")
