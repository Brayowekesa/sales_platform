"""Crash reports to Sentry (only when SENTRY_DSN is set).

sentry-sdk 3 collects form fields, IP addresses, cookies and variables unless told not to. Reports must
never hold customer data (names, phones, addresses, passwords), so everything optional is switched off:
what's left is the error, where in the code it happened, and the page address without its ?query.
"""

OFF = {'mode': 'off'}
NO_CUSTOMER_DATA = {
    'user_info': False,
    'cookies': OFF,
    'http_headers': {'request': OFF},
    'http_bodies': [],
    'url_query_params': OFF,
    'database_query_data': False,
    'queues': False,
    'stack_frame_variables': False,
    'graphql': {'document': False, 'variables': False},
    'gen_ai': {'inputs': False, 'outputs': False},
    'mcp': {'inputs': False, 'outputs': False},
}


def start(app, **extra):
    try:
        import sentry_sdk
        from sentry_sdk.integrations.flask import FlaskIntegration
    except ImportError:
        app.logger.warning('SENTRY_DSN is set but sentry-sdk is not installed.')
        return
    sentry_sdk.init(dsn=app.config['SENTRY_DSN'], integrations=[FlaskIntegration()],
                    data_collection=NO_CUSTOMER_DATA, traces_sample_rate=0.0, **extra)
