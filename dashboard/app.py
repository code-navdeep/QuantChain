"""
app — the Dash application factory, and nothing else.

`create_app()` owns the app: `Dash()`, the Flask `secret_key`, the credential
check, `BasicAuth`, the security-header hook and the layout. `__main__` turns a
`DashboardCredentialsError` back into the same fatal message and non-zero exit the
old module-level `sys.exit` produced — identical at the command line, catchable
everywhere else.

⚠ IMPORTING THIS MODULE IS FREE. No app, no Flask server, no database read, and no
way to terminate the interpreter. That is what moving the app behind this factory
bought, and it is why the pytest suite can import the dashboard at all.

⚠ THE IMPORTS BELOW ARE THE COMPLETE SET. NOTHING HERE IS RE-BOUND FOR ANYONE ELSE.

While the dashboard was being split into modules (finished 2026-08-29), this
file re-bound every name it moved out, so call
sites and tests could go on reaching them as `dashboard.app.<name>`. When the
split finished that left **116 imported names with no reader in this file**.
Every test was then repointed at the module that OWNS what it uses, and they were
swept.

Do not add one back. An import here that exists so something *else* can reach a
name rebuilds the two-names-for-one-thing problem the split removed, and hides
which module actually owns it. If a test needs `get_card_style`, it imports
`dashboard.theme` — and it must, because a monkeypatch only reaches a function
through the globals of the module that DEFINES it.
"""

import logging
import os
import secrets
import sys

import dash_auth as _dash_auth
from dash import Dash
from dotenv import load_dotenv
from flask import request as _flask_request

from dashboard.layout import build_layout
from dashboard.scores import get_latest_scores
from services import bootstrap

# Load .env for standalone mode; no-op in Docker where env vars come via env_file
load_dotenv(override=False)

# Setup logging with both console and file output — same shape as engine.py.
# StreamHandler() defaults to STDERR, so messages stay visible in
# `docker logs dashboard`; the file handler persists them to the bind-mounted
# data/logs/dashboard.log, which survives container recreation. The file handler
# comes from services.bootstrap so that the ROTATION POLICY (20 MB a file, five
# kept, since 2026-11-17) is defined once for all five services; the rest of this
# block stays here because the dashboard's bootstrap differs (override=False,
# no force) and is pinned by tests/test_construction.py.
#
# MUST come after load_dotenv above: LOG_LEVEL is read from the environment
# here, and reading it first would silently ignore a value set in .env.
#
# ⚠ RELATIVE TO THE WORKING DIRECTORY, exactly like the database paths in
# dashboard/reads.py — the
# path lives in bootstrap.LOG_DIR. This was derived from __file__, with a
# comment claiming that protected against a stray data/logs. It did the opposite
# once this file moved into dashboard/ on 2026-08-28: it resolved to
# <root>/dashboard/data/logs and CREATED that directory — inside the image rather
# than the bind mount, so dashboard.log was destroyed on every container
# recreation, which is the exact loss the logging block was added to prevent.
#
# The argument for __file__ was hollow even before the move: DB_PATH and the
# other database paths, now in dashboard/reads.py, are plain "data/x.db", so a
# wrong working directory would take out the databases long before the log.
log_level = os.getenv('LOG_LEVEL', 'INFO')

logging.basicConfig(
    level=getattr(logging, log_level),
    format=bootstrap.LOG_FORMAT,
    handlers=[
        logging.StreamHandler(),
        bootstrap.file_handler("dashboard.log")
    ]
)
logger = logging.getLogger(__name__)


# ============================================================================
# SECURITY SETUP — auth, CORS, and HTTP security headers
# ============================================================================
#
# The app itself — Dash(), the Flask secret_key, the credential check and
# BasicAuth — is built by create_app() near the bottom of this file, NOT here.
#
# The credential check used to be a module-level `sys.exit(...)`, which meant
# IMPORTING THIS FILE COULD TERMINATE THE INTERPRETER. That is why the dashboard
# was kept out of the pytest suite until this changed: any test importing it, directly or through a
# submodule, would kill the runner the moment credentials were absent. It is now
# DashboardCredentialsError, raised by create_app() and turned back into the same
# fatal message and non-zero exit by __main__ — identical behaviour at the command
# line, catchable everywhere else.
#
# What stays here is configuration, not app state: three constants derived from an
# env var, read by _apply_security_headers below.

# CORS allowlist and security constants (computed once at startup)
_DASHBOARD_PORT = os.getenv('DASHBOARD_PORT', '8055')
_ALLOWED_ORIGINS = frozenset({
    f'http://localhost:{_DASHBOARD_PORT}',
    f'http://127.0.0.1:{_DASHBOARD_PORT}',
})
# CSP: permissive enough for Dash inline scripts but blocks all foreign domains
# and iframe embedding. 'unsafe-inline'/'unsafe-eval' required by Dash/Plotly.
_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; "
    "img-src 'self' data:; "
    f"connect-src 'self' ws://localhost:{_DASHBOARD_PORT} ws://127.0.0.1:{_DASHBOARD_PORT}; "
    "frame-ancestors 'none'; "
    "object-src 'none'; "
    "base-uri 'self';"
)


def _apply_security_headers(response):
    """
    Attach security headers to every HTTP response.

    Registered by create_app() via app.server.after_request(...) rather than by a
    decorator here. It is a FLASK hook and needs the server instance, so unlike the
    24 @callback functions it has no app-independent form. The function stays at
    module scope — readable and directly testable with a fake response — and only
    the registration lives in the factory.
    """
    # CORS — reflect only known loopback origins; never echo an unknown origin
    origin = _flask_request.headers.get('Origin', '')
    if origin in _ALLOWED_ORIGINS:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Vary'] = 'Origin'
    # Replace Werkzeug version string with a generic value
    response.headers['Server'] = 'QuantChain'
    # Clickjacking
    response.headers['X-Frame-Options'] = 'DENY'
    # MIME-type sniffing
    response.headers['X-Content-Type-Options'] = 'nosniff'
    # Referrer leakage
    response.headers['Referrer-Policy'] = 'no-referrer'
    # XSS / foreign-resource loading
    response.headers['Content-Security-Policy'] = _CSP
    return response



# ⚠⚠ THIS IMPORT IS WHAT MAKES EVERY CONTROL ON THE PAGE WORK. DO NOT REMOVE IT
# AS AN UNUSED IMPORT — nothing in this file references the name.
#
# The 24 @callback functions register into dash's module-level registry when
# their module is imported, and _setup_server() merges that registry into the app
# at SERVER START. A callbacks module that is never imported contributes NOTHING,
# and the failure is silent in the worst way: the page renders perfectly and
# every button, tab, drawer and pill is inert, with no exception and no log line.
#
# Explicitly here, and deliberately NOT from dashboard/__init__.py — that would
# drag every reader, builder, pandas and plotly into any import of any dashboard
# submodule, including the pure chart builders the tests exercise without an app.
#
# tests/test_dashboard_app.py::test_all_callbacks_reach_the_app is the only guard
# that exists for this.
from dashboard import callbacks          # noqa: E402,F401


class DashboardCredentialsError(RuntimeError):
    """
    DASHBOARD_USER / DASHBOARD_PASSWORD missing or blank.

    Raised by create_app() where a module-level `sys.exit(...)` used to sit. The
    fail-safe is unchanged — the dashboard still refuses to start without
    credentials — but a raise can be caught, and a sys.exit at import scope could
    not: it terminated the interpreter of whatever imported this file.
    """


_CREDENTIALS_MESSAGE = (
    "\nFATAL: DASHBOARD_USER and DASHBOARD_PASSWORD must be set in .env.\n"
    "The dashboard refuses to start without credentials.\n"
    "Add to .env:\n"
    "  DASHBOARD_USER=<username>\n"
    "  DASHBOARD_PASSWORD=<password>\n"
)


def create_app(df_scores=None):
    """
    Build the Dash app — server config, auth, security headers and layout.

    Everything the app needs now happens HERE rather than at import, so importing
    this module has no app, no Flask server, no database read and no way to
    terminate the interpreter.

    Args:
        df_scores: initial scores frame for the table. Fetched when omitted; a
                   caller can pass a synthetic frame to build an app without a
                   database.

    Raises:
        DashboardCredentialsError: if either credential is missing or blank.

    > ⚠ CREDENTIALS ARE CHECKED FIRST, before the scores fetch. That preserves the
    > old ordering, where the module-level sys.exit sat above the module-level
    > get_latest_scores() — a misconfigured deployment still dies before touching a
    > database. Moving the check below the fetch would be a silent behaviour change.

    > ⚠ CALL THIS ONCE PER PROCESS. The 24 `@callback` functions register into
    > dash's module-level GLOBAL_CALLBACK_MAP, and `_setup_server()` **pops** them
    > into the app that starts first (dash.py:1533-1543). A second app built in the
    > same process would therefore come up with no callbacks at all — every control
    > inert, no error anywhere. Only __main__ calls this.
    """
    user = os.getenv('DASHBOARD_USER', '').strip()
    password = os.getenv('DASHBOARD_PASSWORD', '').strip()
    if not user or not password:
        raise DashboardCredentialsError(_CREDENTIALS_MESSAGE)

    if df_scores is None:
        df_scores = get_latest_scores()

    # ⚠ assets_folder MUST be named, and from the WORKING DIRECTORY. Left to itself,
    # Dash joins the directory of the module that created the app with 'assets'
    # (dash.py: os.path.join(flask.helpers.get_root_path(name), assets_folder)).
    # This module is dashboard/app.py, so that is /app/dashboard/assets — which does
    # not exist — while ledger.css, the self-hosted Bootstrap and the fonts live at
    # /app/assets. Until the 2026-08-28 move the app was dashboard.py at the root and
    # the default happened to be right; after it every stylesheet 404'd silently and
    # the page rendered bare, first seen on the 2026-11-16 rebuild. Same hazard as a
    # data path derived from a module's own __file__: correct only while the module
    # stays where it is — here computed inside Dash instead.
    app = Dash(__name__, title='QuantChain',
               assets_folder=os.path.abspath('assets'))

    # 256-bit random secret key — lives in process memory only, rotates on every
    # restart. Required for dash_auth to sign its session cookie; without it Flask
    # emits "Session is not available" on every authenticated request.
    app.server.secret_key = secrets.token_hex(32)

    _dash_auth.BasicAuth(app, {user: password})

    # Registered, not decorated — see _apply_security_headers.
    app.server.after_request(_apply_security_headers)

    app.layout = build_layout(df_scores)

    # Was `print(f"Loaded {len(df_scores)} asset-expiry combinations")` in __main__,
    # which can no longer count them. A print inside a factory is the thing the
    # logging rules exist to prevent; the other startup banner stays a print.
    logger.info("Loaded %d asset-expiry combinations", len(df_scores))
    return app


if __name__ == '__main__':
    import logging as _logging
    _logging.getLogger('werkzeug').setLevel(_logging.WARNING)

    # Hard-disable Werkzeug interactive debugger regardless of env var state
    os.environ.pop('FLASK_DEBUG', None)
    os.environ.pop('WERKZEUG_DEBUG_PIN', None)

    # Standalone default is loopback; Docker sets DASHBOARD_HOST=0.0.0.0 via
    # docker-compose environment so the container can receive forwarded traffic
    host = os.getenv('DASHBOARD_HOST', '127.0.0.1')
    port = int(os.getenv('DASHBOARD_PORT', '8055'))

    try:
        app = create_app()
    except DashboardCredentialsError as exc:
        # Identical operator-facing behaviour to the old module-level sys.exit:
        # the same message on stderr, the same non-zero exit status.
        sys.exit(str(exc))

    print(f"Starting QuantChain dashboard on http://{host}:{port}")
    app.run(
        debug=False,
        host=host,
        port=port,
        use_reloader=False,
        dev_tools_hot_reload=False,
    )
