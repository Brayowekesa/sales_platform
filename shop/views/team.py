"""The private "My jobs" page of a rider or technician (no account needed): what is still to do, and the cash to hand in.
See shop/team.py."""
from flask import Blueprint, make_response, render_template, session, url_for

from shop import team
from shop.db import get_db_connection
from shop.delivery import rider_token

bp = Blueprint('team', __name__)


def back_link():
    """The "All my jobs" link on a delivery or job page, for someone who came from their own page on this phone."""
    token = session.get('my_jobs')
    return url_for('team.my_jobs', token=token) if token else None


@bp.route('/my-jobs/<token>')
def my_jobs(token):
    from shop.services import job_token
    with get_db_connection() as conn:
        p = team.person_from_token(conn, token)
        if p:
            jobs = team.open_jobs(conn, p['kind'], p['id'])
            cash = team.cash_lines(conn, p['kind'], p['id'])
            done = team.done_jobs(conn, p['kind'], p['id'])
            handins = team.handins(conn, p['kind'], p['id'], limit=5)
    if not p:
        session.pop('my_jobs', None)
        page = render_template('my_jobs.html', expired=True, title='Link expired')
    else:
        session['my_jobs'] = token
        for j in jobs:
            j['url'] = url_for('orders.rider_delivery', token=rider_token(j['id'])) if p['kind'] == team.RIDER else \
                url_for('services.job_page', token=job_token(j['booking']))
        page = render_template('my_jobs.html', p=p, jobs=jobs, cash=cash, done=done, handins=handins,
                               cash_total=sum(x['amount'] for x in cash), to_collect=sum(j['collect'] for j in jobs),
                               done_days=team.DONE_DAYS, title='My jobs')
    response = make_response(page, 200 if p else 410)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex'
    return response
