"""Sentry crash reports: the shop starts with SENTRY_DSN set, crashes are reported, customer data is not."""
import json

import pytest

from shop import error_reports

sentry_sdk = pytest.importorskip('sentry_sdk')


def test_crash_is_reported_without_customer_data(app):
    events = []
    app.config.update(SENTRY_DSN='https://key@sentry.example/1', PROPAGATE_EXCEPTIONS=False)

    @app.route('/crash', methods=['POST'])
    def crash():
        from flask import request
        phone = request.form['phone']
        raise RuntimeError('checkout broke' + phone[:0])

    app.config['WTF_CSRF_ENABLED'] = False
    # before_send sees the finished report; returning None keeps it from being sent
    error_reports.start(app, before_send=lambda event, hint: events.append(event),
                        auto_session_tracking=False, send_client_reports=False)      # and nothing else goes out
    try:
        r = app.test_client().post('/crash?token=QUERYVALUE', data={'phone': '0712000111', 'name': 'Akinyi'},
                                   headers={'Cookie': 'cart=COOKIEVALUE', 'X-Note': 'HEADERVALUE'},
                                   environ_base={'REMOTE_ADDR': '41.90.1.2'})
        assert r.status_code == 500
    finally:
        sentry_sdk.init()                       # reporting off again for the other tests
    assert events
    report = json.dumps(events, default=str)
    assert 'checkout broke' in report
    for private in ('0712000111', 'Akinyi', 'QUERYVALUE', 'COOKIEVALUE', 'HEADERVALUE', '41.90.1.2'):
        assert private not in report, private
