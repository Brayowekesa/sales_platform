"""Admin: product reviews - see every review, reply to it, hide or show it. New ones count in the admin alerts."""
from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from shop.db import get_db_connection
from shop.security import admin_required, log_activity

from shop.admin import bp

TABS = [('new', 'New'), ('all', 'All'), ('low', '1-2 stars'), ('unanswered', 'No reply yet'), ('hidden', 'Hidden')]
TAB_WHERE = {
    'new': 'r.seen_at IS NULL',
    'all': '1 = 1',
    'low': 'r.rating <= 2',
    'unanswered': "r.reply IS NULL AND COALESCE(r.status, 'visible') = 'visible'",
    'hidden': "r.status = 'hidden'",
}
REPLY_MAX = 1000


def _back(tab, review_id=None):
    """Back to the list, at the review just changed. The New tab is empty once the page was opened, so use All."""
    tab = tab if tab in TAB_WHERE and tab != 'new' else 'all'
    return redirect(url_for('admin.admin_reviews', tab=tab, _anchor=f'review-{review_id}' if review_id else None))


@bp.route('/reviews')
@login_required
@admin_required
def admin_reviews():
    tab = request.args.get('tab')
    with get_db_connection() as conn:
        counts = {key: conn.execute(f'SELECT COUNT(*) FROM reviews r WHERE {where}').fetchone()[0] or 0
                  for key, where in TAB_WHERE.items()}
        if tab not in TAB_WHERE:
            tab = 'new' if counts['new'] else 'all'
        rows = conn.execute(f'''
            SELECT r.id, r.rating, r.comment, r.created_at, r.status, r.reply, r.replied_at, r.seen_at,
                   r.product_id, p.name AS product_name, u.username, u.email
            FROM reviews r
            JOIN products p ON p.id = r.product_id
            JOIN users u ON u.id = r.user_id
            WHERE {TAB_WHERE[tab]}
            ORDER BY CASE WHEN r.seen_at IS NULL THEN 0 ELSE 1 END, r.created_at DESC, r.id DESC
            LIMIT 200''').fetchall()
        reviews = [dict(r) for r in rows]
        # Opening the page counts as seeing them: the "new" badge goes away on the next check
        new_ids = [r['id'] for r in reviews if r['seen_at'] is None]
        if new_ids:
            conn.execute(f"UPDATE reviews SET seen_at = CURRENT_TIMESTAMP WHERE id IN ({', '.join('?' for _ in new_ids)})",
                         new_ids)
            conn.commit()
    return render_template('admin/reviews.html', reviews=reviews, tabs=TABS, tab=tab, tab_counts=counts,
                           reply_max=REPLY_MAX, title='Reviews')


@bp.route('/reviews/<int:review_id>/reply', methods=['POST'])
@login_required
@admin_required
def admin_review_reply(review_id):
    tab = request.form.get('tab', 'all')
    reply = (request.form.get('reply') or '').strip()
    if len(reply) > REPLY_MAX:
        flash(f'Your reply is too long (at most {REPLY_MAX} characters).', 'warning')
        return _back(tab)
    with get_db_connection() as conn:
        if not conn.execute('SELECT 1 FROM reviews WHERE id = ?', (review_id,)).fetchone():
            flash('That review no longer exists.', 'warning')
            return _back(tab)
        when = 'CURRENT_TIMESTAMP' if reply else 'NULL'
        conn.execute(f'UPDATE reviews SET reply = ?, replied_at = {when}, seen_at = COALESCE(seen_at, CURRENT_TIMESTAMP) '
                     'WHERE id = ?', (reply or None, review_id))
        conn.commit()
    log_activity('Admin replied to a review' if reply else 'Admin removed a review reply', user_id=current_user.id,
                 details=f'Review ID: {review_id}')
    flash('Reply saved. Customers see it under the review.' if reply else 'Reply removed.', 'success')
    return _back(tab, review_id)


@bp.route('/reviews/<int:review_id>/visibility', methods=['POST'])
@login_required
@admin_required
def admin_review_visibility(review_id):
    tab = request.form.get('tab', 'all')
    status = 'hidden' if request.form.get('hide') == '1' else 'visible'
    with get_db_connection() as conn:
        if not conn.execute('SELECT 1 FROM reviews WHERE id = ?', (review_id,)).fetchone():
            flash('That review no longer exists.', 'warning')
            return _back(tab)
        conn.execute('UPDATE reviews SET status = ?, seen_at = COALESCE(seen_at, CURRENT_TIMESTAMP) WHERE id = ?',
                     (status, review_id))
        conn.commit()
    log_activity('Admin hid a review' if status == 'hidden' else 'Admin showed a review again', user_id=current_user.id,
                 details=f'Review ID: {review_id}')
    flash('Review hidden: customers no longer see it, and it no longer counts in the star rating.'
          if status == 'hidden' else 'Review shown again on the product page.', 'success')
    return _back(tab, review_id)
