import hashlib
import html
import importlib
import io
import json as json_module
import logging
import mimetypes
import os
import pathlib
import re
import secrets
import shutil
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from urllib.parse import quote, urlencode

from PIL import Image

import httpx
import requests
from flask import Flask, g, render_template, request, redirect, url_for, flash, jsonify, Response, session, stream_with_context
from flask_compress import Compress

# CSRF helper. Production must not run with CSRF silently disabled.
try:
    from flask_wtf import CSRFProtect
    from flask_wtf.csrf import generate_csrf
except Exception as exc:
    if os.environ.get('KINETIQO_PRODUCTION') == '1':
        raise RuntimeError('Flask-WTF must be installed in production to enable CSRF protection!') from exc
    CSRFProtect = None
    generate_csrf = None

from flask_login import LoginManager, login_user, logout_user, login_required, current_user
import flask_login.login_manager

# Ensure modern timezone-aware UTC datetime for Flask-Login remember cookie (Python 3.12+ deprecation of datetime.utcnow)
if hasattr(flask_login.login_manager, 'datetime'):
    class _FlaskLoginDateTime(datetime):
        @classmethod
        def utcnow(cls):
            return datetime.now(timezone.utc)

    flask_login.login_manager.datetime = _FlaskLoginDateTime
from kinetiqo.config import Config
from kinetiqo.gps_simplify import simplify_track, GPS_SIMPLIFICATION_THRESHOLDS
from kinetiqo.strava_description import (
    any_update_strava_template_configured,
    normalize_template,
    validate_template,
)
from kinetiqo.db.factory import create_repository
from kinetiqo.db.repository import UPDATE_STRAVA_FIELDS
from kinetiqo.logging_utils import configure_logging
from kinetiqo.web.fonts import (
    GOOGLE_FONTS,
    LOGIN_GOOGLE_FONTS_URL,
    ensure_fonts_local,
    ensure_poster_fonts_local,
    get_google_fonts,
    POSTER_GOOGLE_FONT_NAMES,
)
from kinetiqo.profile_sync import (
    seed_profile_from_strava,
    sync_all_profile_env_vars,
)
from kinetiqo.strava import StravaClient
from kinetiqo.sync import SyncService, STOP_SIGNAL_FILE
from kinetiqo.web.auth import (
    User,
    diagnose_login_failure,
    users,
    verify_login_credentials,
)
from kinetiqo.web.fitness import calculate_fitness_freshness
from kinetiqo.web.vo2max import (
    estimate_vo2max, estimate_vo2max_coggan, classify_vo2max, smooth_vo2max_history,
    filter_qualifying_rides, MIN_WATTS_SAMPLES,
)
from kinetiqo.web.stats import (
    compute_mega_stats, ACTIVITY_GROUPS, VALID_PERIODS as STATS_PERIODS,
)
from kinetiqo.web.fondo_o_meter import compute_fondo_o_meter, compute_achievements
from kinetiqo.chat.artifacts import get_chat_artifact
from kinetiqo.chat.encryption import encrypt_api_key, decrypt_api_key, ChatEncryptionError
from kinetiqo.chat.errors import (
    ChatError,
    ChatConfigurationError,
    ChatAuthenticationError,
    ChatRateLimitError,
)
from kinetiqo.chat.repository import ChatRepository
from kinetiqo.chat.service import ChatService
from kinetiqo.chat.providers import (
    PROVIDER_REGISTRY,
    get_provider_class,
    get_provider_manifest,
    list_all_provider_manifests,
)
from kinetiqo.chat.providers.anthropic import AnthropicChatProvider
from kinetiqo.chat.providers.gemini import GeminiChatProvider
from kinetiqo.chat.providers.kilo import KiloChatProvider
from kinetiqo.chat.providers.magnetapi import MagnetAPIChatProvider
from kinetiqo.chat.providers.mistral import MistralChatProvider
from kinetiqo.chat.providers.ollama import OllamaChatProvider
from kinetiqo.chat.providers.openrouter import OpenRouterChatProvider
from kinetiqo.chat.providers.payperq import PayPerQChatProvider
from kinetiqo.chat.providers.poe import PoeChatProvider
from kinetiqo.chat.providers.vercel import VercelChatProvider
from kinetiqo.web.renderers.base import (
    find_chromium_executable as _find_system_chromium,
    playwright_page,
)
from kinetiqo.web.renderers.activity_renderer import render_activity_artifact



"""Web UI for the Kinetiqo application.

This module defines the Flask application, mounts all web routes and JSON
API endpoints used by the browser UI, and provides utility helpers used by
those routes (tile provider configuration, simple caches, Playwright-based
export helpers, etc.). It intentionally keeps the view layer thin — heavy
data processing is delegated to modules under ``kinetiqo.web`` and the
database access is provided via the repository factory ``create_repository``.

Key features implemented here:
  * Flask routes for pages (activities, map, ftp, vo2max, stats, settings)
  * JSON API endpoints for charts and client-side rendering
  * Server-side OSM tile proxy that respects OSM tile usage policy
  * Playwright-driven pixel-perfect PNG/PDF export endpoints
  * Simple in-process TTL cache for expensive power computations

The module is intentionally documented with Google-style docstrings for the
public helpers to satisfy pydocstyle checks and provide richer automated
documentation.
"""

# --- Python version detection ---
import platform  # noqa: E402

logger = logging.getLogger("kinetiqo.web")

STRAVA_REAUTH_SCOPES = "activity:read_all,profile:read_all,activity:write"
STRAVA_AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"
STRAVA_RECONNECT_TITLE = "Reconnect with Strava"
STRAVA_RECONNECT_TEMPLATE = "strava_reconnect.html"
PNG_MIMETYPE = "image/png"
UTC_OFFSET_SUFFIX = "+00:00"
def _get_ai_provider_meta() -> dict[str, str]:
    manifests = list_all_provider_manifests()
    return {m["provider"]: m["display_name"] for m in manifests}


AI_PROVIDER_META = _get_ai_provider_meta()

# CSRF protection: enabled when Flask-WTF is available. In development, a generated secret is acceptable.
app = Flask(__name__, template_folder='./templates', static_folder='./static', static_url_path='/static')
# Secret key from environment in production; persist/reuse dev key otherwise.
secret = os.environ.get('SECRET_KEY')
if not secret:
    if os.environ.get('KINETIQO_PRODUCTION') == '1':
        raise RuntimeError('SECRET_KEY must be set in production!')
    dev_secret_file = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', '.cache', '.dev_secret_key'))
    try:
        if os.path.exists(dev_secret_file):
            with open(dev_secret_file, 'r', encoding='utf-8') as f:
                secret = f.read().strip()
        if not secret:
            secret = secrets.token_hex(32)
            os.makedirs(os.path.dirname(dev_secret_file), exist_ok=True)
            with open(dev_secret_file, 'w', encoding='utf-8') as f:
                f.write(secret)
    except Exception:
        secret = secrets.token_hex(32)
    os.environ['SECRET_KEY'] = secret
app.secret_key = secret

# Session & Remember Cookie Security
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["REMEMBER_COOKIE_HTTPONLY"] = True
app.config["REMEMBER_COOKIE_SAMESITE"] = "Lax"
app.config["REMEMBER_COOKIE_DURATION"] = timedelta(days=30)
app.config["TEMPLATES_AUTO_RELOAD"] = True
if os.environ.get("KINETIQO_PRODUCTION") == "1":
    app.config["SESSION_COOKIE_SECURE"] = True
    app.config["REMEMBER_COOKIE_SECURE"] = True
# Initialize CSRF if Flask-WTF is present.
if CSRFProtect is not None:
    csrf = CSRFProtect()
    csrf.init_app(app)
else:
    csrf = None


@app.route('/favicon.ico', methods=['GET'])
def favicon():
    # Serve the repository favicon via Flask static file to avoid 404s from browsers requesting /favicon.ico
    return app.send_static_file('favicon/favicon.ico')


# --- Response Compression (gzip / brotli) ---
Compress(app)

# --- Static Files MIME Type Configuration ---
# Add custom MIME types for common files if not already registered
mimetypes.add_type('text/css', '.css')
mimetypes.add_type('application/javascript', '.js')
mimetypes.add_type('application/json', '.json')
mimetypes.add_type('image/svg+xml', '.svg')
mimetypes.add_type('font/woff2', '.woff2')
mimetypes.add_type('font/woff', '.woff')
mimetypes.add_type('font/ttf', '.ttf')

# --- Startup Profile Synchronization (Runs EXACTLY ONCE on App Boot) ---
_startup_sync_done = False
_startup_sync_jobs_cleared = False
_startup_sync_lock = threading.Lock()

from kinetiqo.web.poster_filters import DEFAULT_PHOTO_FILTERS

def _deep_merge_dict(base: dict, override: dict) -> dict:
    """Recursively merge nested dictionaries without mutating input arguments.

    Args:
        base: Base dictionary containing default keys and structures.
        override: Override dictionary with customized or user-supplied values.

    Returns:
        New dictionary containing the recursively merged contents.
    """
    res = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(res.get(k), dict):
            res[k] = _deep_merge_dict(res[k], v)
        else:
            res[k] = v
    return res

# --- Poster export defaults and helpers ---
POSTER_DEFAULT_SETTINGS = {
    'posterSize': 1280,
    'ratio': '4/3',
    'boxVisible': {'boxTitle': True, 'boxStats': True, 'boxElevation': True},
    'statsVisible': { 'distance': True, 'elevation': True, 'speed': True, 'cadence': True, 'heartrate': True, 'time': True, 'avg_power': True, 'max_power': True },
    'bgType': 'image',
    'photoFilters': DEFAULT_PHOTO_FILTERS,
    'mapProvider': 'openstreetmap',
    'mapOpacity': 100,
    'mapToneColor': '',
    'toneOpacity': 50,
    'routeColor': '#38bdf8',
    'mapLineColor': '#38bdf8',
    'routeWidth': 4,
    'mapLineWidth': 4,
    'routeOpacity': 100,
    'mapLineOpacity': 100,
}

def merge_poster_settings(raw: dict) -> dict:
    """Merge user-provided poster settings with server-side defaults.

    Ensures the export code and Playwright init script always see a predictable
    minimal shape in localStorage so short-circuit checks (e.g. skipping the
    elevation chart wait) work reliably even when the client omits keys.
    """
    return _deep_merge_dict(POSTER_DEFAULT_SETTINGS, raw if isinstance(raw, dict) else {})


def ensure_startup_profile_sync() -> None:
    """Clear prior sync state and synchronize profile settings once per process.

    Runs when the web application handles its first request. Prior sync jobs are
    interrupted and the global lease is cleared so a stopped app cannot leave
    the next instance blocked by persisted in-progress state.
    """
    global _startup_sync_done, _startup_sync_jobs_cleared
    if _startup_sync_done and _startup_sync_jobs_cleared:
        return

    if app.config.get("TESTING", False):
        _startup_sync_done = True
        _startup_sync_jobs_cleared = True
        return

    with _startup_sync_lock:
        if _startup_sync_done and _startup_sync_jobs_cleared:
            return
        repo = None
        if not _startup_sync_jobs_cleared:
            repo = get_db()
            try:
                if hasattr(repo, "interrupt_active_sync_jobs"):
                    repo.interrupt_active_sync_jobs()
                _startup_sync_jobs_cleared = True
                logger.info("Cleared persisted active sync jobs and lease during application startup.")
            except Exception:
                logger.exception("Could not clear persisted sync state during application startup.")
                raise
        if _startup_sync_done:
            return
        try:
            if repo is None:
                repo = get_db()
            from kinetiqo.profile_sync import ensure_default_profile
            ensure_default_profile(config, repo)
            sync_all_profile_env_vars(config, repo)
            _startup_sync_done = True
            logger.info("Startup profile synchronization from environment completed successfully.")
        except Exception as e:
            logger.warning(f"Startup profile sync from environment failed: {e}")


def _profile_id(profile: Optional[dict]) -> Optional[int]:
    """Extract canonical internal profile id with legacy mock compatibility."""
    if not profile or not isinstance(profile, dict):
        return None
    val = profile.get('id')
    if val is None:
        val = profile.get('profile_id')
    if val is None:
        val = profile.get('athlete_id')
    return int(val) if val is not None else None


def mark_startup_sync_done() -> None:
    """Mark startup environment profile synchronization as completed."""
    global _startup_sync_done, _startup_sync_jobs_cleared
    _startup_sync_done = True
    _startup_sync_jobs_cleared = True


@app.before_request
def _run_startup_sync_once():
    """Ensure startup environment-to-DB profile sync runs once per worker process."""
    if not _startup_sync_done:
        ensure_startup_profile_sync()

# --- Self-hosted Google Fonts ---
# Downloads fonts on first startup; serves from /static/ afterward.
# Falls back transparently to the CDN URL if the download fails.
_BASE_FONTS_URL: str = ensure_fonts_local(app.static_folder)
_POSTER_FONTS_URL: str = ensure_poster_fonts_local(app.static_folder)


@app.after_request
def set_static_headers(response):
    """Set proper headers for static content and caching.

    Args:
        response (flask.Response): The response object returned by the
            view. The function mutates headers on this object in-place.

    Returns:
        flask.Response: The mutated response object (returned for Flask
        compatibility with after_request handlers).
    """
    if request.path.startswith('/static/'):
        # Set appropriate Cache-Control headers based on file type
        if request.path.endswith('.css') or request.path.endswith('.js'):
            # CSS and JS: cache for 1 year with immutable. Cache-busting is done
            # via the ?v=<app_version> query parameter appended by templates.
            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        elif request.path.endswith(('.woff', '.woff2', '.ttf', '.eot')):
            # Fonts: cache for 1 year
            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        elif request.path.endswith(('.jpg', '.jpeg', '.png', '.gif', '.svg', '.ico', '.webp')):
            # Images: cache for 30 days
            response.headers['Cache-Control'] = 'public, max-age=2592000'
        else:
            # Default: cache for 1 hour
            response.headers['Cache-Control'] = 'public, max-age=3600'

        # Ensure Content-Type is set correctly
        if 'Content-Type' not in response.headers:
            content_type, _ = mimetypes.guess_type(request.path)
            if content_type:
                response.headers['Content-Type'] = content_type

        # Add additional security headers for static content
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Access-Control-Allow-Origin'] = '*'

    elif request.path.startswith('/tiles/'):
        # OSM tile proxy responses: let the browser cache tiles for 24 h to
        # avoid redundant round-trips while keeping the map snappy.
        # Do NOT set no-store here — that would defeat the purpose of the proxy.
        response.headers['Cache-Control'] = 'public, max-age=86400'
        response.headers['X-Content-Type-Options'] = 'nosniff'

    else:
        # Prevent browser caching of API responses and dynamic pages.
        # This ensures that data freshly synced (e.g. new activities) is
        # visible immediately without requiring a hard refresh.
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'

    # Standard referrer policy for all page responses.
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'

    return response


# --- Configuration & Database ---
# Default config, will be overwritten by set_config
config = Config()
configure_logging(config.log_level)

# Expose csrf_token() to Jinja2 templates so templates can render a meta tag
if generate_csrf is not None:
    def _csrf_token():
        try:
            return generate_csrf()
        except Exception:
            return ''


    @app.context_processor
    def inject_csrf_token():
        return {'csrf_token': _csrf_token}
else:
    @app.context_processor
    def inject_csrf_token_noop():
        return {'csrf_token': lambda: ''}


def get_db():
    """Return a per-request database repository instance.

    The repository is created via :func:`kinetiqo.db.factory.create_repository`
    on first access and stored on :data:`flask.g` so it is scoped to the
    current request. The :func:`close_db` teardown handler will attempt to
    close the repository at the end of the request (if it exposes ``close``).

    Returns:
        Any: A concrete repository implementing the project's repository API.
    """
    if 'db_repo' not in g:
        g.db_repo = create_repository(config)
    return g.db_repo


@app.teardown_appcontext
def close_db(exception=None):
    """Close and cleanup the per-request repository stored on :data:`flask.g`.

    This function is registered as a Flask ``teardown_appcontext`` handler and
    will be invoked automatically at the end of each request. If the stored
    repository exposes a ``close()`` method it will be called; otherwise the
    repository object is simply discarded.

    Args:
        exception (Optional[BaseException]): Optional exception that caused
            the teardown. It is ignored by this function but included to match
            the Flask teardown handler signature.
    """
    repo = g.pop('db_repo', None)
    if repo is not None:
        try:
            repo.close()
        except Exception as e:
            logger.debug(f"Error closing per-request database connection: {e}", exc_info=True)


def set_config(new_config: Config):
    """Set the global configuration object used by the application.

    Args:
        new_config (Config): A :class:`kinetiqo.config.Config` instance. This
            replaces the module-level ``config`` used when creating
            per-request repositories and resolving API keys/feature flags.
    """
    global config
    config = new_config
    configure_logging(new_config.log_level)


def _build_strava_authorize_url(state: str) -> str:
    """Build the Strava OAuth authorize URL for reconnecting the account."""
    params = {
        "client_id": config.strava_client_id,
        "response_type": "code",
        "approval_prompt": "force",
        "scope": STRAVA_REAUTH_SCOPES,
        "redirect_uri": url_for("strava_oauth_callback", _external=True),
        "state": state,
    }
    return f"{STRAVA_AUTHORIZE_URL}?{urlencode(params)}"


# --- Login Configuration ---
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'


@login_manager.user_loader
def load_user(user_id):
    """Flask-Login ``user_loader`` callback.

    This function is called by Flask-Login to rehydrate a user from the
    session. It should return a :class:`kinetiqo.web.auth.User` instance or
    ``None`` if no matching user exists.

    Args:
        user_id (str): The user identifier stored in the session.

    Returns:
        Optional[User]: A :class:`kinetiqo.web.auth.User` instance or ``None``.
    """
    if user_id in users:
        return User(user_id)
    logger.debug("Flask-Login user_loader could not find session user=%r (configured=%s).", user_id, list(users.keys()))
    return None


def describe_cron(expression):
    """Return a human-friendly description for a cron expression.

    Supports simple patterns such as "*/N * * * *", daily, weekly, monthly,
    and yearly forms.
    If the expression is unrecognised the original expression is returned.
    """
    if not expression:
        return "Not scheduled"

    parts = expression.strip().split()
    if len(parts) != 5:
        return expression

    minute, hour, day, month, dow = parts

    day_names = {
        "0": "Sunday",
        "1": "Monday",
        "2": "Tuesday",
        "3": "Wednesday",
        "4": "Thursday",
        "5": "Friday",
        "6": "Saturday",
        "7": "Sunday",
        "sun": "Sunday",
        "mon": "Monday",
        "tue": "Tuesday",
        "wed": "Wednesday",
        "thu": "Thursday",
        "fri": "Friday",
        "sat": "Saturday",
    }

    def is_int(value):
        return value.isdigit()

    def describe_time(hour_value, minute_value):
        if not is_int(hour_value) or not is_int(minute_value):
            return None
        hour_num = int(hour_value)
        minute_num = int(minute_value)
        if hour_num > 23 or minute_num > 59:
            return None
        if hour_num == 0 and minute_num == 0:
            return "midnight"
        if hour_num == 12 and minute_num == 0:
            return "noon"
        return f"{hour_num:02d}:{minute_num:02d}"

    def describe_ordinal(value):
        if not is_int(value):
            return None
        number = int(value)
        if number < 1 or number > 31:
            return None
        suffix = "th"
        if number % 100 not in (11, 12, 13):
            suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
        return f"{number}{suffix}"

    def describe_weekdays(value):
        if "-" in value and "," not in value:
            w_range = value.split("-", 1)
            start_name = day_names.get(w_range[0].strip().lower())
            end_name = day_names.get(w_range[1].strip().lower())
            if start_name and end_name:
                return f"{start_name} through {end_name}"
        days = []
        for part in value.split(","):
            name = day_names.get(part.strip().lower())
            if name is None:
                return None
            days.append(name)
        if len(days) == 1:
            return days[0]
        return f"{', '.join(days[:-1])} and {days[-1]}"

    def parse_range(val, min_bound, max_bound):
        step = None
        if "/" in val:
            val, step_str = val.split("/", 1)
            if not is_int(step_str) or int(step_str) < 1:
                return None
            step = int(step_str)
        if "-" not in val:
            return None
        r_parts = val.split("-", 1)
        if len(r_parts) != 2 or not is_int(r_parts[0]) or not is_int(r_parts[1]):
            return None
        start, end = int(r_parts[0]), int(r_parts[1])
        if min_bound <= start <= end <= max_bound:
            return start, end, step
        return None

    if minute.startswith("*/") and hour == "*" and day == "*" and month == "*" and dow == "*":
        interval = minute.split("/", 1)[1]
        if is_int(interval) and int(interval) > 0:
            unit = "minute" if int(interval) == 1 else "minutes"
            return f"Every {interval} {unit}"

    # Hour range: e.g. "0 8-22 * * *" or "0 8-22 * * 1-5"
    hr_range = parse_range(hour, 0, 23)
    if hr_range and day == "*" and month == "*":
        h_start, h_end, h_step = hr_range
        step_phrase = f"every {h_step} hours" if h_step else "every hour"
        dow_phrase = ""
        if dow != "*":
            wks = describe_weekdays(dow)
            if wks:
                dow_phrase = f", {wks}"
            else:
                return expression

        if is_int(minute) and 0 <= int(minute) <= 59:
            return f"At minute {int(minute)} past {step_phrase} from {h_start} through {h_end}{dow_phrase}."
        if minute.startswith("*/"):
            m_step = minute.split("/", 1)[1]
            if is_int(m_step) and int(m_step) > 0:
                unit = "minute" if int(m_step) == 1 else "minutes"
                return f"Every {m_step} {unit} past {step_phrase} from {h_start} through {h_end}{dow_phrase}."
        if minute == "*":
            return f"Every minute past {step_phrase} from {h_start} through {h_end}{dow_phrase}."

    # Hourly at minute X: e.g. "0 * * * *" or "15 * * * *"
    if is_int(minute) and 0 <= int(minute) <= 59 and hour == "*" and day == "*" and month == "*" and dow == "*":
        return f"At minute {int(minute)} past every hour."

    time_description = describe_time(hour, minute)
    if time_description is None:
        return expression

    if day == "*" and month == "*" and dow == "*":
        return f"Daily at {time_description}"

    if day == "*" and month == "*" and dow != "*":
        weekdays = describe_weekdays(dow)
        if weekdays is not None:
            return f"Every {weekdays} at {time_description}"

    if day != "*" and month == "*" and dow == "*":
        ordinal = describe_ordinal(day)
        if ordinal is not None:
            return f"Monthly on the {ordinal} at {time_description}"

    if day != "*" and month != "*" and dow == "*":
        ordinal = describe_ordinal(day)
        if ordinal is not None and is_int(month):
            month_num = int(month)
            if 1 <= month_num <= 12:
                month_name = datetime(2000, month_num, 1).strftime("%B")
                return f"Yearly on {month_name} {ordinal} at {time_description}"

    return expression


def get_dynamic_limit_days():
    """Calculates dynamic limit days based on current date."""
    today = datetime.now()

    # This Week: Days since Monday (0 = Mon)
    # If today is Mon (0), we want 1 day (today). If Tue (1), 2 days.
    this_week = today.weekday() + 1

    # This Month: Days since 1st of month
    this_month = today.day

    # Helper to get days since start of X months ago
    def days_since_start_of_months_ago(n_months):
        year = today.year
        month = today.month

        target_month = month - n_months
        target_year = year

        while target_month <= 0:
            target_month += 12
            target_year -= 1

        first_of_target = today.replace(year=target_year, month=target_month, day=1)
        return (today - first_of_target).days + 1

    last_month = days_since_start_of_months_ago(1)
    last_2_months = days_since_start_of_months_ago(2)
    last_3_months = days_since_start_of_months_ago(3)
    last_6_months = days_since_start_of_months_ago(6)

    # This Year: Days since Jan 1st
    first_of_year = today.replace(month=1, day=1)
    this_year = (today - first_of_year).days + 1

    # Last Year: This year + Previous year
    first_of_last_year = first_of_year.replace(year=first_of_year.year - 1)
    last_year = (today - first_of_last_year).days + 1

    # Last Two Years: This year + Previous 2 years
    first_of_2_years_ago = first_of_year.replace(year=first_of_year.year - 2)
    last_2_years = (today - first_of_2_years_ago).days + 1

    return {
        'this_week': this_week,
        'last_7_days': 7,
        'last_14_days': 14,
        'this_month': this_month,
        'last_month': last_month,
        'last_2_months': last_2_months,
        'last_3_months': last_3_months,
        'last_6_months': last_6_months,
        'this_year': this_year,
        'last_year': last_year,
        'last_2_years': last_2_years
    }


# --- Routes ---

# Import additional routes from modules
from kinetiqo.web.progress import bp as progress_bp  # noqa: E402

app.register_blueprint(progress_bp)


@app.route('/', methods=['GET'])
def index():
    """Root route that redirects authenticated users to the activities page.

    If the current user is authenticated the function redirects to the main
    activities listing. Otherwise it redirects to the login page.

    Returns:
        Response: A Flask redirect response to either ``/activities`` or
        ``/login``.
    """
    if current_user.is_authenticated:
        return redirect(url_for('activities'))
    return redirect(url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    """Render the login form and authenticate users on POST.

    POST behaviour
    - Expects ``username`` and ``password`` form fields in the request form.
    - Optional ``remember`` checkbox to persist login across sessions.
    - On successful authentication the user is logged in via
      :func:`flask_login.login_user` and redirected to the activities page.
    - On failure the login template is rendered again and a flash message is
      shown.

    Returns:
        Response: The rendered login template on GET or on failed login, or a
        redirect to the activities page on successful authentication.
    """
    if current_user.is_authenticated:
        return redirect(url_for('activities'))

    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        remember = request.form.get('remember') in ('1', 'true', 'True', 'on', 'yes')

        if verify_login_credentials(username, password):
            user = User(username)
            login_user(user, remember=remember)
            logger.info("Web login succeeded for user=%r from %s (remember=%s).", username, request.remote_addr, remember)
            return redirect(url_for('activities'))
        else:
            diag = diagnose_login_failure(username, password)
            logger.warning(
                "Web login failed from %s: reason=%s submitted_user=%r configured_users=%s "
                "WEB_LOGIN=%s WEB_PASSWORD=%s submitted_pw_len=%d expected_pw_len=%s",
                request.remote_addr,
                diag["reason"],
                diag["submitted_user"],
                diag["configured_users"],
                diag["web_login_source"],
                diag["web_password_source"],
                diag["submitted_pw_len"],
                diag["expected_pw_len"],
            )
            flash('Invalid username or password')

    return render_template('login.html', current_year=datetime.now().year)



@app.route('/logout', methods=['POST'])
@login_required
def logout():
    """Log out the current user and redirect to the login page.

    Returns:
        Response: A Flask redirect response to the login page.
    """
    logout_user()
    return redirect(url_for('login'))


@app.route('/activities', methods=['GET'])
@login_required
def activities():
    """Render the activities listing page.

    The view attempts to load a recent set of activities from the database
    repository and passes them to the ``activities.html`` template. Errors
    during data loading are caught, logged and surfaced to the user via
    ``flask.flash``.

    Returns:
        Response: The rendered activities page.
    """
    # Load real data from database
    try:
        data = get_db().get_activities(limit=50)
    except Exception as e:
        logger.exception(f"Error fetching activities: {e}")
        flash(f"Error fetching activities: {e}")
        data = []

    ai_configured = False
    try:
        service = _chat_service()
        athlete_id = _chat_user_id()
        raw_default = service.repository.get_default_model(athlete_id) if hasattr(service.repository, 'get_default_model') else None
        configured = service.configured_providers(athlete_id) if hasattr(service, 'configured_providers') else []
        if configured and raw_default and raw_default.get('provider') and raw_default.get('model_id'):
            ai_configured = True
    except Exception:
        ai_configured = False

    return render_template('activities.html', title="Activities", activities=data, ai_configured=ai_configured)


# Available base map tile providers with Leaflet-compatible URL templates.
# Mapy.cz providers are always listed so the dropdown can show them as
# disabled when no MAPY_API_KEY is configured (free key from
# https://developer.mapy.cz).  Tiles are loaded directly by the browser.
def _build_tile_providers() -> dict:
    """Return the configured tile providers for the map dropdown.

    The returned mapping is Leaflet-compatible and includes provider names,
    URL templates and attribution strings. Some entries may be marked
    ``disabled`` when the project configuration lacks the required API key so
    the frontend can render them greyed-out.

    Returns:
        dict: Mapping provider_key -> provider metadata dict.
    """
    providers = {
        'openstreetmap': {
            'name': 'OpenStreetMap',
            # Tiles are fetched through our own proxy so the server can attach a
            # valid Referer and User-Agent header as required by OSM's tile usage
            # policy (https://operations.osmfoundation.org/policies/tiles/).
            'url': '/tiles/osm/{z}/{x}/{y}.png',
            'attr': '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
            'maxZoom': 19
        },
    }

    # Mapy.cz – use the official public API (no proxy required).
    # The API key is appended as a query-string parameter; Leaflet's
    # L.tileLayer() passes the URL through verbatim.
    api_key = config.mapy_api_key
    mapy_attr = ('&copy; <a href="https://www.seznam.cz/">Seznam.cz, a.s.</a>, '
                 '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>')
    if api_key:
        providers['mapy_basic'] = {
            'name': 'Mapy.cz (Basic)',
            'url': f'https://api.mapy.cz/v1/maptiles/basic/256/{{z}}/{{x}}/{{y}}?apikey={api_key}',
            'attr': mapy_attr,
            'maxZoom': 19
        }
        providers['mapy_outdoor'] = {
            'name': 'Mapy.cz (Outdoor)',
            'url': f'https://api.mapy.cz/v1/maptiles/outdoor/256/{{z}}/{{x}}/{{y}}?apikey={api_key}',
            'attr': mapy_attr,
            'maxZoom': 19
        }
    else:
        # No API key — include entries as disabled so the UI can show them
        # greyed-out with a hint that a key is needed.
        providers['mapy_basic'] = {
            'name': 'Mapy.cz (Basic)',
            'disabled': True,
            'url': '',
            'attr': mapy_attr,
            'maxZoom': 19
        }
        providers['mapy_outdoor'] = {
            'name': 'Mapy.cz (Outdoor)',
            'disabled': True,
            'url': '',
            'attr': mapy_attr,
            'maxZoom': 19
        }

    # Thunderforest – use the official tile API (no proxy required).
    # Free tier key from https://manage.thunderforest.com
    tf_key = config.thunderforest_api_key
    tf_attr = ('Maps &copy; <a href="https://www.thunderforest.com/">Thunderforest</a>, '
               'Data &copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors')
    if tf_key:
        providers['thunderforest_cycle'] = {
            'name': 'Thunderforest (OpenCycleMap)',
            'url': f'https://tile.thunderforest.com/cycle/{{z}}/{{x}}/{{y}}.png?apikey={tf_key}',
            'attr': tf_attr,
            'maxZoom': 22
        }
        providers['thunderforest_outdoors'] = {
            'name': 'Thunderforest (Outdoors)',
            'url': f'https://tile.thunderforest.com/outdoors/{{z}}/{{x}}/{{y}}.png?apikey={tf_key}',
            'attr': tf_attr,
            'maxZoom': 22
        }
    else:
        providers['thunderforest_cycle'] = {
            'name': 'Thunderforest (OpenCycleMap)',
            'disabled': True,
            'url': '',
            'attr': tf_attr,
            'maxZoom': 22
        }
        providers['thunderforest_outdoors'] = {
            'name': 'Thunderforest (Outdoors)',
            'disabled': True,
            'url': '',
            'attr': tf_attr,
            'maxZoom': 22
        }

    # MapTiler – use the official tile API (no proxy required).
    # Free tier key from https://cloud.maptiler.com/account/keys/
    mt_key = config.maptiler_api_key
    mt_attr = ('&copy; <a href="https://www.maptiler.com/">MapTiler</a>, '
               '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors')
    if mt_key:
        providers['maptiler_bright'] = {
            'name': 'MapTiler (Bright)',
            'url': f'https://api.maptiler.com/maps/bright-v2/{{z}}/{{x}}/{{y}}.png?key={mt_key}',
            'attr': mt_attr,
            'maxZoom': 20
        }
        providers['maptiler_outdoor'] = {
            'name': 'MapTiler (Outdoor)',
            'url': f'https://api.maptiler.com/maps/outdoor-v2/{{z}}/{{x}}/{{y}}.png?key={mt_key}',
            'attr': mt_attr,
            'maxZoom': 20
        }
        providers['maptiler_topo'] = {
            'name': 'MapTiler (Topo)',
            'url': f'https://api.maptiler.com/maps/topo-v2/{{z}}/{{x}}/{{y}}.png?key={mt_key}',
            'attr': mt_attr,
            'maxZoom': 20
        }
        providers['maptiler_satellite'] = {
            'name': 'MapTiler (Satellite)',
            'url': f'https://api.maptiler.com/maps/satellite/{{z}}/{{x}}/{{y}}.jpg?key={mt_key}',
            'attr': mt_attr,
            'maxZoom': 20
        }
        providers['maptiler_aquarelle'] = {
            'name': 'MapTiler (Aquarelle)',
            'url': f'https://api.maptiler.com/maps/aquarelle/{{z}}/{{x}}/{{y}}.png?key={mt_key}',
            'attr': mt_attr,
            'maxZoom': 20
        }
    else:
        # No API key — include entries as disabled so the UI can show them
        # greyed-out with a hint that a key is needed.
        providers['maptiler_bright'] = {
            'name': 'MapTiler (Bright)',
            'disabled': True,
            'url': '',
            'attr': mt_attr,
            'maxZoom': 20
        }
        providers['maptiler_outdoor'] = {
            'name': 'MapTiler (Outdoor)',
            'disabled': True,
            'url': '',
            'attr': mt_attr,
            'maxZoom': 20
        }
        providers['maptiler_topo'] = {
            'name': 'MapTiler (Topo)',
            'disabled': True,
            'url': '',
            'attr': mt_attr,
            'maxZoom': 20
        }
        providers['maptiler_satellite'] = {
            'name': 'MapTiler (Satellite)',
            'disabled': True,
            'url': '',
            'attr': mt_attr,
            'maxZoom': 20
        }
        providers['maptiler_aquarelle'] = {
            'name': 'MapTiler (Aquarelle)',
            'disabled': True,
            'url': '',
            'attr': mt_attr,
            'maxZoom': 20
        }

    # Geoapify – use the official raster tile API (no proxy required).
    # Free key from https://myprojects.geoapify.com.
    ga_key = config.geoapify_api_key
    ga_attr = ('Powered by <a href="https://www.geoapify.com/">Geoapify</a>, '
               '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors')
    geoapify_styles = {
        'geoapify_osm_bright': {
            'name': 'Geoapify (OSM Bright)',
            'style': 'osm-bright',
            'maxZoom': 20,
        },
        'geoapify_osm_carto': {
            'name': 'Geoapify (OSM Carto)',
            'style': 'osm-carto',
            'maxZoom': 20,
        },
        'geoapify_dark_matter': {
            'name': 'Geoapify (Dark Matter)',
            'style': 'dark-matter',
            'maxZoom': 20,
        },
    }
    for provider_key, provider in geoapify_styles.items():
        if ga_key:
            providers[provider_key] = {
                'name': provider['name'],
                'url': f"https://maps.geoapify.com/v1/tile/{provider['style']}/{{z}}/{{x}}/{{y}}.png?apiKey={ga_key}",
                'attr': ga_attr,
                'maxZoom': provider['maxZoom'],
            }
        else:
            providers[provider_key] = {
                'name': provider['name'],
                'disabled': True,
                'url': '',
                'attr': ga_attr,
                'maxZoom': provider['maxZoom'],
            }

    # CARTO – raster basemaps require an API key appended as ?key=<key>
    carto_key = config.carto_api_key
    carto_attr = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors &copy; <a href="https://carto.com/">CARTO</a>'
    if carto_key:
        providers['cartodbpositron'] = {
            'name': 'CartoDB (Positron)',
            'url': f'https://{{s}}.basemaps.cartocdn.com/light_all/{{z}}/{{x}}/{{y}}{{r}}.png?key={carto_key}',
            'attr': carto_attr,
            'maxZoom': 20
        }
        providers['cartodbdark'] = {
            'name': 'CartoDB (Dark)',
            'url': f'https://{{s}}.basemaps.cartocdn.com/dark_all/{{z}}/{{x}}/{{y}}{{r}}.png?key={carto_key}',
            'attr': carto_attr,
            'maxZoom': 20
        }
    else:
        providers['cartodbpositron'] = {
            'name': 'CartoDB (Positron)',
            'disabled': True,
            'url': '',
            'attr': carto_attr,
            'maxZoom': 20
        }
        providers['cartodbdark'] = {
            'name': 'CartoDB (Dark)',
            'disabled': True,
            'url': '',
            'attr': carto_attr,
            'maxZoom': 20
        }

    providers['esriworldimagery'] = {
        'name': 'Esri World Imagery',
        'url': 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
        'attr': '&copy; Esri, Maxar, Earthstar Geographics',
        'maxZoom': 18
    }

    return providers


# OSM tile subdomain pool — distribute load across a/b/c as recommended.
_OSM_SUBDOMAINS = ('a', 'b', 'c')


@app.route('/tiles/osm/<int:z>/<int:x>/<int:y>.png', methods=['GET'])
@login_required
async def osm_tile_proxy(z: int, x: int, y: int):
    """Server-side proxy for OpenStreetMap raster tiles.

    Args:
        z (int): Tile zoom level.
        x (int): Tile X coordinate.
        y (int): Tile Y coordinate.

    Returns:
        flask.Response: The raw tile bytes proxied from the OSM tile server
        with an appropriate content-type, or an error status on failure.

    The proxy sets a responsible ``User-Agent`` and ``Referer`` header when
    fetching tiles to comply with OSM tile usage policy.
    """
    if not (0 <= z <= 19):
        return Response('', status=400)

    # Distribute requests across the a/b/c OSM subdomains
    subdomain = _OSM_SUBDOMAINS[(x + y + z) % 3]
    tile_url = f"https://{subdomain}.tile.openstreetmap.org/{z}/{x}/{y}.png"

    # Identify ourselves to OSM as required by their policy
    app_referer = request.host_url.rstrip('/')
    user_agent = 'Kinetiqo/1.0 (personal fitness dashboard; +https://github.com/kinetiqo/kinetiqo)'

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            osm_resp = await client.get(
                tile_url,
                headers={
                    'User-Agent': user_agent,
                    'Referer': app_referer,
                },
                follow_redirects=True,
            )

        # Forward the tile (or the error status) straight to the browser.
        # The after_request hook will add Cache-Control: public, max-age=86400.
        return Response(
            osm_resp.content,
            status=osm_resp.status_code,
            mimetype=osm_resp.headers.get('content-type', PNG_MIMETYPE),
        )

    except httpx.TimeoutException:
        logger.warning(f"OSM tile proxy timeout: z={z} x={x} y={y}")
        return Response('', status=504)
    except Exception as e:
        logger.exception(f"OSM tile proxy error for z={z} x={x} y={y}: {e}")
        return Response('', status=502)


@app.route('/map', methods=['GET', 'POST'])
@login_required
def map_view():
    """Render the map page shell.

    The page itself is a thin shell; actual track geometry is loaded
    asynchronously by the browser via the ``/api/map/data`` endpoint. The
    view accepts optional form/query parameters to pre-select activities and
    rendering options.

    Returns:
        Response: The rendered map template or a redirect back to
        ``/activities`` for GET requests.
    """
    if request.method == 'GET':
        return redirect(url_for('activities'))

    # Get filter parameters
    activity_ids = request.form.getlist('activity_ids[]')

    # Map customization parameters
    color = request.values.get('color', '#FC4C02')
    width = request.values.get('width', '2')
    opacity = request.values.get('opacity', '100')
    map_opacity = request.values.get('map_opacity', '100')
    tone_opacity = request.values.get('tone_opacity', '50')
    map_tone_color = request.values.get('map_tone_color', '')
    basemap = request.values.get('basemap', 'openstreetmap')

    # Just render the template with IDs, don't generate map yet
    return render_template('map.html',
                           title="Activity Map",
                           activity_ids=activity_ids,
                           current_color=color,
                           current_width=width,
                           current_opacity=opacity,
                           current_map_opacity=map_opacity,
                           current_tone_opacity=tone_opacity,
                           current_map_tone_color=map_tone_color,
                           current_basemap=basemap,
                           tile_providers=_build_tile_providers())


@app.route('/api/map/data', methods=['POST'])
@login_required
def map_data_api():
    """API endpoint returning raw coordinate arrays as JSON.

    The server sends only compact [lat, lng] arrays and SQL-computed bounds;
    the client renders polylines directly with Leaflet's Canvas renderer.
    Response compression is handled automatically by flask-compress.

    Request JSON body::

        {
            "activity_ids": ["123", "456", ...]
        }

    Response JSON::

        {
            "activities": {
                "<id>": {"name": "...", "coords": [[lat, lng], ...]},
                ...
            },
            "bounds": [min_lat, min_lng, max_lat, max_lng],
            "activity_count": <int>,
            "point_count": <int>
        }
    """
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Invalid request body'}), 400

        activity_ids = data.get('activity_ids', [])
        if not activity_ids:
            return jsonify({'error': 'No activity IDs provided'}), 400

        repo = get_db()
        started_at = _time.perf_counter()

        # Step 1: Get activity names
        activities_data = repo.get_activities_by_ids(activity_ids)
        if not activities_data:
            return jsonify({'error': 'No activities found matching the filter criteria.'}), 404

        activity_names = {str(a['id']): a.get('name', f"Activity {a['id']}") for a in activities_data}

        # Step 2: Get compact coordinate arrays — [[lat, lng], ...] per activity
        streams_data = repo.get_streams_coords_for_activities(activity_ids)
        if not streams_data:
            return jsonify({'error': 'No GPS data found for the selected activities.'}), 404

        # Step 3: Get bounds via SQL aggregation (much faster than Python iteration)
        bounds = repo.get_streams_bounds_for_activities(activity_ids)
        if bounds is None:
            return jsonify({'error': 'No valid GPS coordinates found.'}), 404

        # Step 4: Build compact response with O(N) Haversine simplification
        profile = repo.get_profile()
        if profile and isinstance(profile, dict) and profile.get('gps_simplification') is not None:
            try:
                level = int(profile['gps_simplification'])
            except (ValueError, TypeError):
                level = getattr(config, 'gps_simplification', 0)
        else:
            level = getattr(config, 'gps_simplification', 0)
        threshold_meters = GPS_SIMPLIFICATION_THRESHOLDS.get(level, 0.0)
        total_points = 0
        activities_payload = {}
        for aid, coords in streams_data.items():
            if len(coords) < 2:
                continue
            if level > 0 and threshold_meters > 0.0:
                coords = simplify_track(coords, threshold_meters=threshold_meters)
            total_points += len(coords)
            activities_payload[aid] = {
                'name': activity_names.get(aid, f"Activity {aid}"),
                'coords': coords
            }

        if not activities_payload:
            return jsonify({'error': 'No valid GPS tracks found.'}), 404

        payload = {
            'activities': activities_payload,
            'bounds': list(bounds),  # [min_lat, min_lng, max_lat, max_lng]
            'activity_count': len(activities_payload),
            'point_count': total_points,
            'gps_simplification': level,
            'threshold_meters': threshold_meters,
        }

        # Serialize to compact JSON; flask-compress handles gzip/brotli
        # automatically so we no longer compress manually here.
        json_bytes = json_module.dumps(payload, separators=(',', ':')).encode('utf-8')
        uncompressed_len = len(json_bytes)

        response = Response(json_bytes, mimetype='application/json')
        response.headers['Content-Length'] = uncompressed_len

        # Custom header for client-side download progress tracking.
        # Browsers strip Content-Length when transparently decompressing gzip,
        # so the client reads this to know the final decompressed size.
        response.headers['X-Uncompressed-Length'] = uncompressed_len

        elapsed_seconds = _time.perf_counter() - started_at
        logger.debug(
            "Map data retrieved from database in %.3fs (activities=%d, points=%d)",
            elapsed_seconds,
            len(activities_payload),
            total_points,
        )

        return response

    except Exception as e:
        logger.exception(f"Error generating map data: {e}")
        return jsonify({'error': str(e)}), 500


def _compute_best_average_power(watts_series: list, duration_seconds: int) -> float:
    """Compute the best (maximum) average power over a sliding window.

    This function delegates to the canonical O(N) implementation in
    :mod:`kinetiqo.db.repository` so the algorithm is implemented in a
    central place and can be unit-tested independently of the web layer.

    Args:
        watts_series (list[float]): Sequence of power samples (typically
            sampled at 1 Hz).
        duration_seconds (int): Sliding window size in seconds to compute the
            average over (e.g. 300 for 5 minutes).

    Returns:
        float: Best (maximum) average power found for the given window size,
        or 0.0 if the input series is too short.
    """
    from kinetiqo.db.repository import compute_best_average_power
    return compute_best_average_power(watts_series, duration_seconds)


# Power Skills durations matching Strava's spider chart
POWER_SKILLS_DURATIONS = [
    {"label": "5s", "seconds": 5},
    {"label": "15s", "seconds": 15},
    {"label": "30s", "seconds": 30},
    {"label": "1m", "seconds": 60},
    {"label": "2m", "seconds": 120},
    {"label": "3m", "seconds": 180},
    {"label": "5m", "seconds": 300},
    {"label": "10m", "seconds": 600},
    {"label": "15m", "seconds": 900},
    {"label": "20m", "seconds": 1200},
    {"label": "30m", "seconds": 1800},
    {"label": "45m", "seconds": 2700},
    {"label": "60m", "seconds": 3600},
]


@app.route('/powerskills', methods=['GET', 'POST'])
@login_required
def powerskills():
    """Render the Power Skills spider chart for selected activities.

    The view accepts activity IDs either via POST form field
    ``activity_ids[]`` or via GET query string ``ids`` (comma-separated).
    It computes the best average power for a set of standard durations and
    passes the results to the template.

    Returns:
        Response: The rendered ``powerskills.html`` template.
    """
    # Accept activity IDs from POST (form) or GET (query string)
    if request.method == 'POST':
        activity_ids = request.form.getlist('activity_ids[]')
    else:
        # Fallback for GET, though not recommended for large selections
        ids_param = request.args.get('ids', '')
        activity_ids = [aid.strip() for aid in ids_param.split(',') if aid.strip()]

    if not activity_ids:
        flash("No activities selected.", "warning")
        return redirect(url_for('activities'))

    try:
        repo = get_db()

        # Fetch activity metadata for names and dates
        activities_meta = repo.get_activities_by_ids(activity_ids)
        activity_map = {}
        for a in activities_meta:
            # Format date nicely
            try:
                dt = datetime.fromisoformat(a['start_date'].replace('Z', UTC_OFFSET_SUFFIX))
                date_str = dt.strftime(config.date_format)
            except Exception:
                date_str = a['start_date']

            activity_map[str(a['id'])] = {
                'name': a.get('name', f"Activity {a['id']}"),
                'date': date_str
            }

        # Fetch watts stream data for selected activities
        watts_data = repo.get_watts_streams_for_activities(activity_ids)

        # Compute best average power for each duration across all activities
        power_data = []
        for d in POWER_SKILLS_DURATIONS:
            best_power = 0.0
            best_activity_id = None

            for aid, watts_list in watts_data.items():
                avg = _compute_best_average_power(watts_list, d["seconds"])
                if avg > best_power:
                    best_power = avg
                    best_activity_id = aid

            # Get details for the best activity
            activity_name = None
            activity_date = None
            if best_activity_id and best_activity_id in activity_map:
                activity_name = activity_map[best_activity_id]['name']
                activity_date = activity_map[best_activity_id]['date']

            power_data.append({
                "label": d["label"],
                "seconds": d["seconds"],
                "watts": int(round(best_power)),
                "activity_id": best_activity_id,
                "activity_name": activity_name,
                "activity_date": activity_date
            })

    except Exception as e:
        logger.exception(f"Error computing power skills: {e}")
        flash(f"An error occurred while computing power skills: {e}", "error")
        power_data = [{"label": d["label"], "seconds": d["seconds"], "watts": 0} for d in POWER_SKILLS_DURATIONS]

    return render_template(
        'powerskills.html',
        title="Power Skills",
        power_data=power_data,
        activity_count=len(activity_ids),
        power_data_json=json_module.dumps(power_data),
    )


# Ordered list of activity-goal categories surfaced in the Settings / Progress UI.
# Extend this list to support additional sport categories.
ACTIVITY_GOALS_TYPES = {
    1: {
        "name": "Cycling",
        "icon": "🚴",
        "strava_types": [
            "Ride", "VirtualRide", "EBikeRide", "EMountainBikeRide",
            "GravelRide", "MountainBikeRide", "Velomobile", "Handcycle",
        ],
    },
    2: {
        "name": "Walking",
        "icon": "🥾",
        "strava_types": ["Walk", "Hike"],
    },
}

# Period options shared across pages with a history chart
SUPPORTED_PERIODS = ["14", "30", "60", "90", "120", "365", "all"]

# Strava sport types considered as cycling
CYCLING_SPORT_TYPES = [
    'Ride', 'VirtualRide', 'EBikeRide', 'EMountainBikeRide',
    'GravelRide', 'MountainBikeRide', 'Velomobile', 'Handcycle',
]

# FTP is estimated as 95 % of the best 20-minute average power (the standard
# "20-Minute Test" protocol).
FTP_DURATION_SECONDS = 1200  # 20 minutes
FTP_FACTOR = 0.95

# VO2max MAP (Maximal Aerobic Power) is approximated from the best 5-minute
# average power — the same sliding-window function used by Power Skills.
VO2MAX_MAP_DURATION_SECONDS = 300  # 5 minutes


def _build_activity_map(cycling_activities):
    """Build a lightweight lookup map for activities.

    Args:
        cycling_activities (list[dict]): List of raw activity rows as returned
            by the repository. Each row is expected to contain at least
            ``id`` and ``start_date`` keys and may include ``name``.

    Returns:
        dict[str, dict]: Mapping of activity id (string) to a small dict with
        keys ``name``, ``date`` (formatted for display) and ``start_date_iso``.
    """
    activity_map = {}
    for a in cycling_activities:
        try:
            dt = datetime.fromisoformat(a['start_date'].replace('Z', UTC_OFFSET_SUFFIX))
            date_str = dt.strftime(config.date_format)
        except Exception:
            date_str = a['start_date']
        activity_map[str(a['id'])] = {
            'name': a.get('name', f"Activity {a['id']}"),
            'date': date_str,
            'start_date_iso': a['start_date'],
        }
    return activity_map


def _get_athlete_weight() -> tuple[float, str]:
    """Resolve athlete weight from the profile table or configured fallback.

    The resolution order is:
      1. Value from ``profile`` table (if present and > 0)
      2. ``config.athlete_weight`` from environment/config

    Returns:
        tuple[float, str]: ``(weight_kg, source)`` where *source* is a
        human-friendly label such as ``"profile"`` or ``"ATHLETE_WEIGHT env var"``.
    """
    try:
        repo = get_db()
        profile = repo.get_profile()
        if profile:
            w = float(profile.get("weight", 0) or 0)
            if w > 0:
                return w, "profile"

        seeded = seed_profile_from_strava(config, repo)
        if seeded:
            w = float(seeded.get("weight", 0) or 0)
            if w > 0:
                return w, "Strava"
    except Exception as e:
        logger.warning(f"Could not resolve athlete weight from profile table or Strava: {e}")

    # Fall back to env-var / config value
    if config.athlete_weight > 0:
        return config.athlete_weight, "ATHLETE_WEIGHT env var"

    return 0.0, ""


# --- Detect Playwright Chromium Version at Startup ---
try:
    from playwright.sync_api import sync_playwright

    def detect_chromium_version() -> Optional[str]:
        """
        Detect Chromium version using available Chromium installation.
        
        Tries the following in order:
        1. System-installed Chromium (via _find_system_chromium)
        2. Playwright-bundled Chromium (default)
        
        Returns:
            Version string if successful, None otherwise
        """
        try:
            with sync_playwright() as p:
                launch_kwargs = {'headless': True}

                # Try to find system Chromium first
                exe_path = _find_system_chromium()
                if exe_path:
                    launch_kwargs['executable_path'] = exe_path
                    logger.debug(f"Using system Chromium: {exe_path}")
                else:
                    logger.debug("Using Playwright's bundled Chromium")

                browser = p.chromium.launch(**launch_kwargs)
                version = browser.version
                browser.close()
                logger.info(f"Detected Chromium version: {version}")
                return version
        except Exception as e:
            logger.warning(f"Could not detect Chromium version: {e}")
            return None


    CHROMIUM_VERSION = detect_chromium_version()
except ImportError:
    CHROMIUM_VERSION = None

# --- Detect Python version at startup ---
PYTHON_VERSION = platform.python_version()


# ---------------------------------------------------------------------------
# In-memory TTL cache for expensive power computations
# ---------------------------------------------------------------------------
# The FTP / VO₂max pages and their chart-data API endpoints both call
# ``repo.get_best_power_per_activity()`` with the *same* parameters within
# seconds of each other (page render, then AJAX chart load).  On Firebird
# this query takes ~5 s because the pure-Python driver must transfer ~1.8 M
# raw watts rows.
#
# The cache stores the result keyed by ``(activity_ids_hash, duration,
# min_total_samples)`` with a configurable TTL (default 5 min).  This means:
#   • The chart API reuses the result the page just computed → 0 s.
#   • Navigating back to the page within the TTL is instant.
#   • After a sync adds new activities the cache expires naturally.
# ---------------------------------------------------------------------------

class _PowerCache:
    """Process-level TTL cache for best-power-per-activity results.

    This lightweight in-memory cache stores the result of
    ``repo.get_best_power_per_activity(activity_ids, duration, min_total)``
    keyed by a hash of the activity id list and the query parameters. It is
    intended to dramatically speed up round-trip scenarios where the page
    render triggers the same expensive query twice within a short interval
    (for example the initial page render followed immediately by an AJAX
    chart data request).

    Attributes:
        _DEFAULT_TTL (int): Default time-to-live for cache entries in seconds.
        _store (Dict[str, tuple]): Internal mapping key -> (timestamp, result).
        _lock (threading.Lock): Protects concurrent access to the store.
        _ttl (int): Effective TTL; can be adjusted on the instance.
    """

    _DEFAULT_TTL: int = 300  # 5 minutes

    def __init__(self) -> None:
        self._store: Dict[str, tuple] = {}  # key → (timestamp, result)
        self._lock = threading.Lock()
        self._ttl = self._DEFAULT_TTL

    # -- public API ----------------------------------------------------------

    def get_best_power(
            self,
            repo,
            activity_ids: List[str],
            duration_seconds: int,
            min_total_samples: int = 0,
    ) -> Dict[str, float]:
        """Return cached best-power-per-activity result or compute and cache it.

        The method first checks an in-process TTL cache and returns the cached
        result if it is still fresh. On a cache miss it calls
        ``repo.get_best_power_per_activity(...)`` to fetch the data and stores
        the result in the cache.

        Args:
            repo: Repository instance implementing ``get_best_power_per_activity``.
            activity_ids (List[str]): List of activity id strings to query.
            duration_seconds (int): Duration window in seconds (e.g. 1200 for 20m).
            min_total_samples (int, optional): Minimum number of samples required
                for an activity to be considered. Defaults to 0.

        Returns:
            Dict[str, float]: Mapping activity_id -> best average watts.
        """
        key = self._make_key(activity_ids, duration_seconds, min_total_samples)
        now = _time.monotonic()

        with self._lock:
            entry = self._store.get(key)
            if entry is not None:
                ts, result = entry
                if (now - ts) < self._ttl:
                    logger.debug("PowerCache HIT  (dur=%d, min=%d)", duration_seconds, min_total_samples)
                    return result

        # Cache miss — compute (outside the lock so other threads aren't blocked)
        result = repo.get_best_power_per_activity(
            activity_ids, duration_seconds, min_total_samples,
        )

        with self._lock:
            self._store[key] = (_time.monotonic(), result)
            # Lazy eviction: drop stale entries when the cache grows
            if len(self._store) > 50:
                self._evict(now)

        logger.debug("PowerCache MISS (dur=%d, min=%d, results=%d)", duration_seconds, min_total_samples, len(result))
        return result

    def invalidate(self) -> None:
        """Drop all cached entries (e.g. after a sync)."""
        with self._lock:
            self._store.clear()

    # -- internals -----------------------------------------------------------

    @staticmethod
    def _make_key(activity_ids: List[str], duration: int, min_total: int) -> str:
        """Create a stable cache key for the given query parameters.

        Args:
            activity_ids (List[str]): Activity id strings.
            duration (int): Duration seconds.
            min_total (int): Minimum total samples parameter.

        Returns:
            str: Deterministic string key used to lookup cache entries.
        """
        ids_hash = hashlib.sha256(",".join(sorted(activity_ids)).encode()).hexdigest()
        return f"{ids_hash}:{duration}:{min_total}"

    def _evict(self, now: float) -> None:
        """Remove entries older than TTL. Caller must hold ``_lock``.

        Args:
            now (float): Current monotonic timestamp used to compare entry ages.
        """
        stale = [k for k, (ts, _) in self._store.items() if (now - ts) >= self._ttl]
        for k in stale:
            del self._store[k]


_power_cache = _PowerCache()


@app.route('/ftp', methods=['GET'])
@login_required
def ftp():
    """Estimate FTP as 95% of the best 20-minute average power.

    The view computes the best 20-minute average power across cycling
    activities (optionally restricted by a period) and applies the configured
    FTP factor to produce the final estimate. Results and contextual
    information are rendered into ``ftp.html``.

    Returns:
        Response: The rendered FTP estimate page.
    """
    period = request.args.get('period', 'all')
    if period not in SUPPORTED_PERIODS:
        period = "all"

    ftp_watts = 0
    best_20min_watts = 0
    activity_name = None
    activity_date = None
    activity_id = None
    activity_count = 0
    error_message = None
    ftp_updated_msg = None

    try:
        repo = get_db()

        # Push the date cut-off to SQL so the DB returns only the relevant rows.
        # The composite index idx_activities_sport_start_date (sport, start_date DESC)
        # covers both the sport filter and the date predicate efficiently.
        from datetime import timedelta

        # Fetch cycling activities first (we'll compute an anchor date from the
        # returned rows and apply the period filter relative to the most
        # recent activity). This makes the period filter deterministic during
        # tests that use fixed activity timestamps.
        cycling_activities = repo.get_activity_ids_by_types(
            CYCLING_SPORT_TYPES, since_date=None, watts_only=True,
        )

        if period != 'all' and cycling_activities:
            # Compute anchor as the latest activity start_date and filter
            # activities relative to that anchor. This matches the user's
            # expectation of 'last N days' relative to recent data rather
            # than the current wall-clock time which may differ in CI.
            try:
                anchor = max(
                    datetime.fromisoformat(a['start_date'].replace('Z', UTC_OFFSET_SUFFIX)) for a in cycling_activities)
                since_cutoff = anchor - timedelta(days=int(period))
            except Exception:
                since_cutoff = None

            if since_cutoff is not None:
                filtered = []
                for a in cycling_activities:
                    try:
                        dt = datetime.fromisoformat(a['start_date'].replace('Z', UTC_OFFSET_SUFFIX))
                        if dt >= since_cutoff:
                            filtered.append(a)
                    except (ValueError, TypeError, KeyError):
                        continue
                cycling_activities = filtered

        activity_count = len(cycling_activities)

        if cycling_activities:
            activity_ids = [str(a['id']) for a in cycling_activities]
            activity_map = _build_activity_map(cycling_activities)

            # Compute best 20-min power.  The result is cached so the
            # subsequent /api/ftp_history AJAX call is instant.
            best_power = _power_cache.get_best_power(
                repo, activity_ids, FTP_DURATION_SECONDS,
            )

            for aid, avg in best_power.items():
                if avg > best_20min_watts:
                    best_20min_watts = avg
                    activity_id = aid
                    if aid in activity_map:
                        activity_name = activity_map[aid]['name']
                        activity_date = activity_map[aid]['date']

            ftp_watts = int(round(best_20min_watts * FTP_FACTOR))

            # Auto-sync computed FTP with DB profile if different
            ftp_updated_msg = None
            if ftp_watts > 0:
                prof = repo.get_profile()
                if prof:
                    current_db_ftp = prof.get('ftp')
                    if current_db_ftp is None or round(float(current_db_ftp)) != ftp_watts:
                        preserved_templates = {field: prof.get(field, '') for field in UPDATE_STRAVA_FIELDS}
                        repo.upsert_profile(
                            _profile_id(prof),
                            prof.get('first_name', ''),
                            prof.get('last_name', ''),
                            prof.get('weight', 0.0),
                            refresh_token=prof.get('refresh_token', '') or '',
                            ftp=float(ftp_watts),
                            gps_simplification=prof.get('gps_simplification'),
                            **preserved_templates
                        )
                        ftp_updated_msg = "FTP value in your profile has been updated."

    except Exception as e:
        logger.exception(f"Error computing FTP: {e}")
        error_message = str(e)

    return render_template(
        'ftp.html',
        title="FTP Estimate",
        ftp_watts=ftp_watts,
        activity_name=activity_name,
        activity_date=activity_date,
        activity_id=activity_id,
        activity_count=activity_count,
        error_message=error_message,
        ftp_updated_msg=ftp_updated_msg,
        current_period=period,
    )


@app.route('/api/ftp_history', methods=['GET'])
@login_required
def ftp_history():
    """Return per-ride FTP estimates as JSON for charting purposes.

    Query parameters:
        period (str): Time window to include (see ``SUPPORTED_PERIODS``).

    Returns:
        flask.Response: JSON payload with ``dates``, ``ftp_values`` and
        ``activity_names`` arrays, or an error payload on failure.
    """
    try:
        period = request.args.get('period', 'all')
        if period not in SUPPORTED_PERIODS:
            period = "all"

        repo = get_db()

        # Push the date cut-off to SQL — avoids loading the full activity list
        # into Python just to discard old rows.
        from datetime import timedelta

        # Fetch cycling activities first and then apply a period filter
        # relative to the latest activity. This ensures deterministic
        # behaviour for unit tests that use fixed timestamps.
        cycling_activities = repo.get_activity_ids_by_types(
            CYCLING_SPORT_TYPES, since_date=None, watts_only=True,
        )

        if not cycling_activities:
            return jsonify({'dates': [], 'ftp_values': [], 'activity_names': []})

        if period != 'all':
            try:
                anchor = max(
                    datetime.fromisoformat(a['start_date'].replace('Z', UTC_OFFSET_SUFFIX)) for a in cycling_activities)
                since_cutoff = anchor - timedelta(days=int(period))
            except Exception:
                since_cutoff = None

            if since_cutoff is not None:
                filtered = []
                for a in cycling_activities:
                    try:
                        dt = datetime.fromisoformat(a['start_date'].replace('Z', UTC_OFFSET_SUFFIX))
                        if dt >= since_cutoff:
                            filtered.append(a)
                    except (ValueError, TypeError, KeyError):
                        continue
                cycling_activities = filtered

        activity_map = _build_activity_map(cycling_activities)
        filtered_ids = list(activity_map.keys())

        if not filtered_ids:
            return jsonify({'dates': [], 'ftp_values': [], 'activity_names': []})

        # Compute per-ride FTP — typically a cache HIT from the /ftp page
        # render that fired moments ago with the same activity IDs.
        best_power = _power_cache.get_best_power(
            repo, filtered_ids, FTP_DURATION_SECONDS,
        )

        results = []
        for aid, avg in best_power.items():
            if avg > 0 and aid in activity_map:
                ftp_val = round(avg * FTP_FACTOR, 1)
                results.append({
                    'date': activity_map[aid]['start_date_iso'][:10],
                    'ftp': ftp_val,
                    'name': activity_map[aid]['name'],
                })

        # Sort chronologically
        results.sort(key=lambda r: r['date'])

        return jsonify({
            'dates': [r['date'] for r in results],
            'ftp_values': [r['ftp'] for r in results],
            'activity_names': [r['name'] for r in results],
        })

    except Exception as e:
        logger.exception(f"Error computing FTP history: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/fitness', methods=['GET'])
@login_required
def fitness():
    """Render the Fitness & Freshness chart page.

    Returns:
        Response: The rendered fitness page template.
    """
    period = request.args.get('period', '14')
    if period not in SUPPORTED_PERIODS:
        period = "14"

    return render_template('fitness.html', title="Fitness & Freshness", current_period=period)


@app.route('/api/fitness_data', methods=['GET'])
@login_required
def fitness_data():
    """API endpoint to compute and return fitness/freshness (CTL/ATL/TSB).

    Query parameters:
        period (str): Period length in days (defaults to '14').

    Returns:
        flask.Response: JSON payload produced by
        :func:`kinetiqo.web.fitness.calculate_fitness_freshness` or an error
        payload on failure.
    """
    try:
        period = request.args.get('period', '14')
        if period not in SUPPORTED_PERIODS:
            period = "14"

        data = calculate_fitness_freshness(get_db(), period)
        return jsonify(data)
    except Exception as e:
        logger.exception(f"Error calculating fitness data: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/vo2max', methods=['GET'])
@login_required
def vo2max():
    """Render the VO₂max estimation page.

    The view obtains athlete weight, computes the best 5-minute power per
    activity, estimates VO₂max using the Townsend method and passes the
    results to the template for display.

    Returns:
        Response: The rendered VO₂max page.
    """
    period = request.args.get('period', 'all')
    if period not in SUPPORTED_PERIODS:
        period = "all"

    vo2max_value = 0.0
    classification = "N/A"
    best_5min_watts = 0.0
    coggan_vo2max = 0.0
    ftp_watts_for_coggan = 0
    activity_name = None
    activity_date = None
    activity_id = None
    activity_count = 0
    error_message = None
    weight, weight_source = _get_athlete_weight()
    logger.info(f"VO2max page: athlete weight={weight}, source='{weight_source}'")

    if weight <= 0:
        error_message = (
            "Athlete weight is not configured. "
            "Go to Settings → Athlete to set your weight, "
            "or set the ATHLETE_WEIGHT environment variable (in kg)."
        )
    else:
        try:
            repo = get_db()

            # Push the date cut-off to SQL — the idx_activities_sport_start_date
            # index covers the combined (sport, start_date) predicate efficiently.
            from datetime import timedelta, timezone as tz
            since_date = None if period == 'all' else datetime.now(tz.utc) - timedelta(days=int(period))

            cycling_activities = repo.get_activity_ids_by_types(
                CYCLING_SPORT_TYPES, since_date=since_date, watts_only=True,
            )
            activity_count = len(cycling_activities)

            if cycling_activities:
                activity_ids = [str(a['id']) for a in cycling_activities]
                activity_map = _build_activity_map(cycling_activities)

                # Compute best 5-min power.  The result is cached so the
                # subsequent /api/vo2max_history AJAX call is instant.
                best_power = _power_cache.get_best_power(
                    repo, activity_ids, VO2MAX_MAP_DURATION_SECONDS,
                )

                for aid, avg in best_power.items():
                    if avg > best_5min_watts:
                        best_5min_watts = avg
                        activity_id = aid
                        if aid in activity_map:
                            activity_name = activity_map[aid]['name']
                            activity_date = activity_map[aid]['date']

                vo2max_value = round(estimate_vo2max(best_5min_watts, weight), 1)
                classification = classify_vo2max(vo2max_value)

                # Coggan FTP-based alternative estimate: FTP = 95 % of best 20-min power.
                # Uses the same power cache so no extra DB query is needed.
                best_20min = _power_cache.get_best_power(
                    repo, activity_ids, FTP_DURATION_SECONDS,
                )
                best_20min_watts = max(best_20min.values(), default=0.0)
                ftp_watts_for_coggan = int(round(best_20min_watts * FTP_FACTOR))
                coggan_vo2max = estimate_vo2max_coggan(ftp_watts_for_coggan, weight)

        except Exception as e:
            logger.exception(f"Error computing VO2max: {e}")
            error_message = str(e)

    return render_template(
        'vo2max.html',
        title="VO₂max Estimate",
        vo2max_value=vo2max_value,
        classification=classification,
        best_5min_watts=int(round(best_5min_watts)),
        coggan_vo2max=coggan_vo2max,
        ftp_watts_for_coggan=ftp_watts_for_coggan,
        athlete_weight=weight,
        weight_source=weight_source,
        activity_name=activity_name,
        activity_date=activity_date,
        activity_id=activity_id,
        activity_count=activity_count,
        error_message=error_message,
        current_period=period,
    )


@app.route('/api/vo2max_history', methods=['GET'])
@login_required
def vo2max_history():
    """Return per-ride VO₂max estimates as a JSON time-series for the chart.

    Query parameters:
        period (str): Period filter for included rides.

    Returns:
        flask.Response: JSON payload with dates, vo2max values and activity
        names, or an error payload on failure.
    """
    try:
        period = request.args.get('period', 'all')
        if period not in SUPPORTED_PERIODS:
            period = "all"

        weight, _ = _get_athlete_weight()
        if weight <= 0:
            return jsonify({
                               'error': 'Athlete weight not configured. Set it in Settings → Athlete or via ATHLETE_WEIGHT env var.'}), 400

        repo = get_db()

        # Push the date cut-off to SQL — avoids loading the full activity list
        # into Python just to discard old rows.
        from datetime import timedelta, timezone as tz
        since_date = None if period == 'all' else datetime.now(tz.utc) - timedelta(days=int(period))

        cycling_activities = repo.get_activity_ids_by_types(
            CYCLING_SPORT_TYPES, since_date=since_date, watts_only=True,
        )

        if not cycling_activities:
            return jsonify({'dates': [], 'vo2max_values': [], 'activity_names': []})

        activity_map = _build_activity_map(cycling_activities)
        filtered_ids = list(activity_map.keys())

        if not filtered_ids:
            return jsonify({'dates': [], 'vo2max_values': [], 'activity_names': []})

        # Compute best 5-min power per activity.
        # min_total_samples=MIN_WATTS_SAMPLES requires ≥20 min of power data
        # per activity so that short / incomplete rides are excluded.
        best_power = _power_cache.get_best_power(
            repo, filtered_ids, VO2MAX_MAP_DURATION_SECONDS,
            min_total_samples=MIN_WATTS_SAMPLES,
        )

        results = []
        for aid, best_5min in best_power.items():
            if best_5min > 0 and aid in activity_map:
                vo2 = round(estimate_vo2max(best_5min, weight), 1)
                results.append({
                    'date': activity_map[aid]['start_date_iso'][:10],
                    'vo2max': vo2,
                    'name': activity_map[aid]['name'],
                })

        results.sort(key=lambda r: r['date'])

        # Filter to qualifying rides (best per day, outlier rejection)
        qualified = filter_qualifying_rides(results)

        # Apply Firstbeat-style asymmetric EWMA smoothing
        smoothed = smooth_vo2max_history(qualified)

        return jsonify({
            'dates': [r['date'] for r in qualified],
            'vo2max_values': smoothed,
            'vo2max_raw': [r['vo2max'] for r in qualified],
            'activity_names': [r['name'] for r in qualified],
        })

    except Exception as e:
        logger.exception(f"Error computing VO2max history: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/stats', methods=['GET'])
@login_required
def stats():
    """Render the Mega Stats infographic page.

    The view determines an appropriate year range and athlete name (from the
    profile) and renders the stats infographic shell. Heavy aggregation is
    performed by the JSON API endpoint ``/api/stats_data`` which the page
    uses to populate charts.

    Returns:
        Response: The rendered stats page.
    """
    # Determine the year range from the earliest activity
    min_year = datetime.now().year
    try:
        repo = get_db()
        oldest = repo.get_activities_web(limit=1, sort_by='start_date', sort_order='ASC')
        if oldest:
            from kinetiqo.web.stats import parse_activity_date
            d = parse_activity_date(oldest[0].get('start_date'))
            if d:
                min_year = d.year
    except Exception as e:
        logger.warning(f"Could not determine earliest activity year: {e}")

    current_year = datetime.now().year

    # Get athlete profile for the infographic header
    athlete_name = ''
    try:
        profile = get_db().get_profile()
        if profile:
            first = profile.get('first_name', '') or ''
            last = profile.get('last_name', '') or ''
            athlete_name = f"{first} {last}".strip()
    except Exception:
        pass

    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    has_bg_image = (cache_dir / 'stats_bg.png').exists()

    return render_template(
        'stats.html',
        title="Mega Stats",
        min_year=min_year,
        current_year=current_year,
        athlete_name=athlete_name,
        activity_groups=ACTIVITY_GROUPS,
        has_bg_image=has_bg_image,
    )


@app.route('/api/stats_data', methods=['GET'])
@login_required
def stats_data_api():
    """Return computed Mega Stats as JSON for the infographic.

    Query parameters:
        year (int): Target year to compute stats for.
        period (str): Period selection (e.g. 'year').
        group (str): Activity group key.

    Returns:
        flask.Response: JSON object with computed statistics and metadata, or
        an error payload on failure.
    """
    try:
        year = request.args.get('year', default=datetime.now().year, type=int)
        period = request.args.get('period', 'year')
        if period not in STATS_PERIODS:
            period = 'year'
        group = request.args.get('group', 'walking')

        # Resolve activity types from the selected group
        group_info = ACTIVITY_GROUPS.get(group)
        if not group_info:
            return jsonify({'error': f'Unknown activity group: {group}'}), 400

        types = group_info['types']

        repo = get_db()

        # Fetch activities for the entire year (compute_mega_stats filters by period)
        start_date_str = f'{year}-01-01'
        end_date_str = f'{year}-12-31'

        activities = repo.get_activities_web(
            limit=100000,
            sort_by='start_date',
            sort_order='ASC',
            types=types,
            start_date=start_date_str,
            end_date=end_date_str,
        )

        stats = compute_mega_stats(activities, year, period)

        # Attach group metadata
        stats['group_key'] = group
        stats['group_name'] = group_info['name']
        stats['group_icon'] = group_info['icon']
        stats['group_noun'] = group_info['noun']

        # Attach athlete profile
        athlete_name = ''
        try:
            profile = repo.get_profile()
            if profile:
                first = profile.get('first_name', '') or ''
                last = profile.get('last_name', '') or ''
                athlete_name = f"{first} {last}".strip()
        except Exception:
            pass
        stats['athlete_name'] = athlete_name
        stats['start_date_display'] = _format_stats_date(stats.get('start_date'))
        stats['end_date_display'] = _format_stats_date(stats.get('end_date'))
        stats['generated_date_display'] = datetime.now().strftime(config.date_format)

        return jsonify(stats)

    except Exception as e:
        logger.exception(f"Error computing mega stats: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/fondo-o-meter', methods=['GET'])
@app.route('/fondoometer', methods=['GET'])
@app.route('/achievements', methods=['GET'])
@login_required
def fondo_o_meter():
    """Render the Fondo-o-meter infographic page.

    Displays a dynamic showcase of Fondo distance tiers, KOMs, and PRs.
    """
    min_year = datetime.now().year
    try:
        repo = get_db()
        oldest = repo.get_activities_web(limit=1, sort_by='start_date', sort_order='ASC')
        if oldest:
            from kinetiqo.web.stats import parse_activity_date
            d = parse_activity_date(oldest[0].get('start_date'))
            if d:
                min_year = d.year
    except Exception as e:
        logger.warning(f"Could not determine earliest activity year for Fondo-o-meter: {e}")

    current_year = datetime.now().year
    athlete_name = ''
    try:
        profile = get_db().get_profile()
        if profile:
            first = profile.get('first_name', '') or ''
            last = profile.get('last_name', '') or ''
            athlete_name = f"{first} {last}".strip()
    except Exception:
        pass

    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    has_bg_image = (cache_dir / 'fondo_o_meter_bg.png').exists() or (cache_dir / 'achievements_bg.png').exists()

    return render_template(
        'fondo-o-meter.html',
        title="Fondo-o-meter",
        min_year=min_year,
        current_year=current_year,
        athlete_name=athlete_name,
        activity_groups=ACTIVITY_GROUPS,
        has_bg_image=has_bg_image,
    )


# Backwards compatibility view function alias
achievements = fondo_o_meter


@app.route('/api/fondo_o_meter_data', methods=['GET'])
@app.route('/api/fondo-o-meter-data', methods=['GET'])
@app.route('/api/achievements_data', methods=['GET'])
@login_required
def fondo_o_meter_data_api():
    """Return computed Fondo-o-meter data as JSON for the infographic."""
    try:
        raw_year = request.args.get('year', default=str(datetime.now().year))
        group = request.args.get('group', 'cycling')

        is_all_time = str(raw_year).strip().lower() in ('all', 'all_time', '0')
        if is_all_time:
            year = 'all'
            start_date_str = None
            end_date_str = None
        else:
            try:
                year = int(raw_year)
            except (ValueError, TypeError):
                year = datetime.now().year
            start_date_str = f'{year}-01-01'
            end_date_str = f'{year}-12-31'

        group_info = ACTIVITY_GROUPS.get(group)
        if not group_info:
            return jsonify({'error': f'Unknown activity group: {group}'}), 400

        types = group_info['types']
        repo = get_db()

        activities = repo.get_activities_web(
            limit=100000,
            sort_by='start_date',
            sort_order='ASC',
            types=types,
            start_date=start_date_str,
            end_date=end_date_str,
        )

        data = compute_fondo_o_meter(activities, year, group)

        athlete_name = ''
        try:
            profile = repo.get_profile()
            if profile:
                first = profile.get('first_name', '') or ''
                last = profile.get('last_name', '') or ''
                athlete_name = f"{first} {last}".strip()
        except Exception:
            pass
        data['athlete_name'] = athlete_name

        return jsonify(data)
    except Exception as e:
        logger.exception(f"Error computing Fondo-o-meter data: {e}")
        return jsonify({'error': str(e)}), 500


# Backwards compatibility API function alias
achievements_data_api = fondo_o_meter_data_api


def _format_stats_date(date_value):
    """Format a stats date using the shared configured date format."""
    if not date_value:
        return ''
    try:
        dt = datetime.fromisoformat(str(date_value).replace('Z', UTC_OFFSET_SUFFIX))
    except Exception:
        return str(date_value)
    return dt.strftime(config.date_format)


@app.route('/logs', methods=['GET'])
def logs():
    """Render the sync logs page showing recent sync actions.

    The view fetches recent log rows from the repository and formats them
    into a monospaced text block that the template shows.

    Returns:
        Response: The rendered logs page.
    """
    try:
        logs_data = get_db().get_logs(limit=25)

        # Format logs as text
        log_text = f"{'DATETIME':<25} {'ACTION':<12} {'ADDED':<8} {'REMOVED':<8} {'TRIGGER':<10} {'USER':<10} {'RESULT':<10}\n"
        log_text += "-" * 95 + "\n"

        for log in logs_data:
            ts = log['timestamp']
            # Try to format timestamp nicely if it's a string
            try:
                dt = datetime.fromisoformat(ts.replace('Z', UTC_OFFSET_SUFFIX))
                ts_str = dt.strftime("%b %d, %Y %H:%M")
            except Exception:
                ts_str = str(ts)[:20]

            status = "success" if log['success'] else "failed"
            action = log.get('action', 'unknown') or 'unknown'
            user = log.get('user', '-') or '-'

            log_text += f"{ts_str:<25} {action:<12} {log['added']:<8} {log['removed']:<8} {log['trigger_source']:<10} {user:<10} {status:<10}\n"

    except Exception as e:
        logger.exception(f"Error fetching logs: {e}")
        log_text = f"Error fetching logs: {e}"
        if "doesn't exist" in str(e) or "does not exist" in str(e):
            log_text = "Table logs doesn't exist or is inaccessible"

    return render_template('logs.html', title="Sync Logs", log_text=log_text)


@app.route('/profile', methods=['GET'])
@login_required
def profile_page():
    """Render the Profile page shell.

    Returns:
        Response: The rendered profile template.
    """
    return render_template('profile.html', title="Profile")


@app.route('/settings', methods=['GET'])
@login_required
def settings():
    """Render the Settings page shell.

    Returns:
        Response: The rendered settings template.
    """
    return render_template('settings.html', title="Settings")


def _chat_service() -> ChatService:
    """Return the request-scoped service without exposing keys to web clients."""
    return ChatService(ChatRepository(get_db(), config.database_type), app.secret_key, config=config)


def _chat_user_id() -> str:
    """Get the authenticated chat owner identifier safely."""
    if not current_user.is_authenticated:
        raise PermissionError("Authentication is required.")
    return str(getattr(current_user, 'id', ''))


def _chat_error(error: Exception, status: int = 400):
    code = getattr(error, 'error_code', 'invalid_request')
    message = getattr(error, 'user_message', str(error))
    payload = {'code': code, 'message': message}
    suggestion = getattr(error, 'suggestion', None)
    if suggestion:
        payload['suggestion'] = suggestion
    return jsonify({'error': payload}), status


def _is_supported_ai_provider(provider: str) -> bool:
    clean = (provider or '').strip().lower()
    return clean in AI_PROVIDER_META or get_provider_class(clean) is not None


def _normalize_default_model(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    provider = str(value.get('provider') or '').strip().lower()
    model_id = str(value.get('model_id') or '').strip()
    if not provider or not model_id:
        return None
    return {'provider': provider, 'model_id': model_id}


def _decorate_models_with_default(repository: ChatRepository, athlete_id: str, provider: str, models: list[dict]) -> tuple[list[dict], dict | None]:
    default_model = _normalize_default_model(repository.get_default_model(athlete_id))
    default_provider = str((default_model or {}).get('provider') or '').strip().lower()
    default_model_id = str((default_model or {}).get('model_id') or '').strip()
    decorated: list[dict] = []
    for item in models:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get('id') or '').strip()
        if not model_id:
            continue
        model_copy = dict(item)
        model_copy['is_default'] = bool(default_provider == provider and default_model_id.lower() == model_id.lower())
        decorated.append(model_copy)
    return decorated, default_model


def _get_ai_disclaimer_md() -> str:
    """Read docs/AI-disclaimer.md from the repository or deployment root."""
    candidates = [
        pathlib.Path(__file__).resolve().parents[3] / "docs" / "AI-disclaimer.md",
        pathlib.Path(__file__).resolve().parents[2] / "docs" / "AI-disclaimer.md",
        pathlib.Path(os.getcwd()) / "docs" / "AI-disclaimer.md",
    ]
    for p in candidates:
        if p.exists() and p.is_file():
            try:
                return p.read_text(encoding="utf-8")
            except Exception:
                pass
    return ""


@app.route('/chat', methods=['GET'])
@app.route('/chat/<session_id>', methods=['GET'])
@login_required
def chat_page(session_id: str | None = None):
    """Render the persistent Kinetiqo AI Chat shell."""
    athlete_id = _chat_user_id()
    if session_id and not _chat_service().repository.get_session(athlete_id, session_id):
        return Response(status=404)
    user_name = ''
    try:
        profile = get_db().get_profile()
        if profile:
            first_name = (profile.get('first_name') or '').strip()
            last_name = (profile.get('last_name') or '').strip()
            full_name = f"{first_name} {last_name}".strip()
            if full_name:
                user_name = full_name
            elif profile.get('name'):
                user_name = str(profile['name']).strip()
    except Exception:
        pass
    if not user_name:
        user_name = getattr(current_user, 'name', None) or getattr(current_user, 'username', None) or getattr(current_user, 'id', '') or 'You'
    initial_prompts = []
    try:
        service = _chat_service()
        athlete_id = _chat_user_id()
        initial_prompts = service.repository.list_recent_prompts(athlete_id)
    except Exception:
        pass
    return render_template(
        'chat.html',
        title='AI Chat',
        initial_session_id=session_id,
        user_name=user_name,
        initial_prompts=initial_prompts,
        disclaimer_markdown=_get_ai_disclaimer_md(),
    )


@app.route('/api/chat/disclaimer', methods=['GET'])
@login_required
def chat_disclaimer_api():
    """Return the raw markdown content of docs/AI-disclaimer.md."""
    content = _get_ai_disclaimer_md()
    return jsonify({'disclaimer': content})


@app.route('/api/chat/prompts', methods=['GET'])
@login_required
def chat_prompts_api():
    try:
        service = _chat_service()
        athlete_id = _chat_user_id()
        prompts = service.repository.list_recent_prompts(athlete_id)
        return jsonify({'prompts': prompts})
    except Exception as exc:
        return jsonify({'prompts': [], 'error': str(exc)}), 500


@app.route('/api/chat/sessions', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_sessions_api():
    athlete_id = _chat_user_id()
    service = _chat_service()
    if request.method == 'GET':
        return jsonify({'sessions': [item.__dict__ for item in service.repository.list_sessions(athlete_id)]})
    if request.method == 'DELETE':
        service.repository.clear_history(athlete_id)
        return Response(status=204)
    data = request.get_json(silent=True) or {}
    try:
        item = service.create_session(athlete_id, data.get('provider', 'gemini'), data.get('model_id'))
        return jsonify({'session': item.__dict__}), 201
    except ChatError as exc:
        return _chat_error(exc, 422)


@app.route('/api/chat/sessions/<session_id>', methods=['PATCH', 'DELETE'])
@login_required
def chat_session_api(session_id: str):
    athlete_id = _chat_user_id()
    repository = _chat_service().repository
    if request.method == 'DELETE':
        repository.delete_session(athlete_id, session_id)
        return Response(status=204)
    data = request.get_json(silent=True) or {}
    title = data.get('title')
    if title is not None and (not isinstance(title, str) or not title.strip() or len(title.strip()) > 120):
        return _chat_error(ValueError('Conversation titles must be 1 to 120 characters.'), 422)
    try:
        repository.update_session(athlete_id, session_id, title=title.strip() if title else None, provider=data.get('provider'), model_id=data.get('model_id'))
        item = repository.get_session(athlete_id, session_id)
        return jsonify({'session': item.__dict__})
    except LookupError:
        return Response(status=404)


@app.route('/api/chat/sessions/<session_id>/messages', methods=['GET', 'POST'])
@login_required
def chat_messages_api(session_id: str):
    athlete_id = _chat_user_id()
    service = _chat_service()
    if request.method == 'GET':
        if not service.repository.get_session(athlete_id, session_id):
            return Response(status=404)
        return jsonify({'messages': [item.__dict__ for item in service.repository.list_messages(athlete_id, session_id)]})
    data = request.get_json(silent=True) or {}
    try:
        user_message, events = service.stream_turn(
            athlete_id,
            session_id,
            data.get('content', ''),
            data.get('model_id'),
            data.get('provider'),
        )
    except LookupError:
        return Response(status=404)
    except (ValueError, ChatError, ChatEncryptionError) as exc:
        return _chat_error(exc, 422)

    def encode(name: str, payload: dict) -> str:
        return f'event: {name}\ndata: {json_module.dumps(payload, separators=(",", ":"), default=str)}\n\n'

    def generate():
        yield encode('session', {'session_id': session_id})
        yield encode('user_message', {'message_id': user_message.message_id, 'seq': user_message.seq, 'created_at': user_message.created_at})
        try:
            for event in events:
                if event.type == 'text_delta':
                    yield encode('text_delta', {'text': event.text})
                elif event.type == 'tool_call':
                    yield encode('tool_call', {'tool': event.tool, 'arguments': event.arguments})
                elif event.type == 'tool_result':
                    yield encode('tool_result', {'tool': event.tool})
                elif event.type == 'usage':
                    yield encode('usage', {'input_tokens': event.input_tokens, 'output_tokens': event.output_tokens})
            chat_sess = service.repository.get_session(athlete_id, session_id)
            final_model = (chat_sess.model_id if chat_sess else None) or data.get('model_id')
            final_provider = (chat_sess.provider if chat_sess else None) or data.get('provider') or 'gemini'
            yield encode('completed', {'model_id': final_model, 'provider': final_provider})
        except ChatError as exc:
            yield encode('error', {'code': exc.error_code, 'message': exc.user_message})
        except Exception:
            logger.exception('Chat generation failed without logging prompt content.')
            yield encode('error', {'code': 'chat_error', 'message': 'Chat could not complete. Please try again.'})

    response = Response(stream_with_context(generate()), mimetype='text/event-stream')
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['X-Accel-Buffering'] = 'no'
    return response


@app.route('/api/chat/artifacts/<artifact_id>', methods=['GET'])
@login_required
def chat_artifact_api(artifact_id: str):
    clean_id = artifact_id[:-4] if artifact_id.endswith('.png') else artifact_id
    if not re.fullmatch(r'art_[a-fA-F0-9]{16}', clean_id):
        return Response(status=400)
    data = get_chat_artifact(clean_id)
    if not data:
        return Response(status=404)
    resp = Response(data, mimetype='image/png')
    resp.headers['Cache-Control'] = 'public, max-age=86400, immutable'
    return resp


@app.route('/api/chat/models', methods=['GET'])
@login_required
def chat_models_api():
    try:
        provider = request.args.get('provider', 'all')
        service = _chat_service()
        athlete_id = _chat_user_id()
        models_data = service.models(athlete_id, provider)
        raw_default = service.repository.get_default_model(athlete_id) if hasattr(service.repository, 'get_default_model') else None
        default_model = raw_default if isinstance(raw_default, dict) else None
        raw_fallbacks = service.repository.get_fallback_models(athlete_id) if hasattr(service.repository, 'get_fallback_models') else []
        fallback_models = raw_fallbacks if isinstance(raw_fallbacks, list) else []
        if provider == 'all':
            return jsonify({'providers': models_data, 'default_model': default_model, 'fallback_models': fallback_models})
        return jsonify({'models': models_data, 'default_model': default_model, 'fallback_models': fallback_models})
    except (ChatError, ChatEncryptionError) as exc:
        return _chat_error(exc, 422)


@app.route('/api/settings/ai/providers', methods=['GET', 'POST'])
@login_required
def chat_providers_settings_api():
    athlete_id = _chat_user_id()
    repository = _chat_service().repository
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        provider = str(data.get('provider') or '').strip().lower()
        if not _is_supported_ai_provider(provider):
            return _chat_error(ValueError('Unsupported AI provider.'), 422)
        existing_cfg = repository.get_provider_config(athlete_id, provider)
        if provider == 'ollama' and not existing_cfg.get('base_url'):
            existing_cfg['base_url'] = 'http://localhost:11434'
        repository.save_provider_config(athlete_id, provider, existing_cfg)
    configured = repository.list_configured_providers(athlete_id)
    enabled = repository.list_enabled_providers(athlete_id)
    all_providers = [{'provider': key, 'name': AI_PROVIDER_META[key]} for key in AI_PROVIDER_META]
    return jsonify({
        'configured_providers': configured,
        'enabled_providers': enabled,
        'all_providers': all_providers,
    })


@app.route('/api/settings/ai/default-model', methods=['GET', 'POST'])
@login_required
def chat_default_model_settings_api():
    athlete_id = _chat_user_id()
    repository = _chat_service().repository
    raw_fallbacks = repository.get_fallback_models(athlete_id) if hasattr(repository, 'get_fallback_models') else []
    fallback_models = raw_fallbacks if isinstance(raw_fallbacks, list) else []
    if request.method == 'GET':
        return jsonify({
            'default_model': _normalize_default_model(repository.get_default_model(athlete_id)),
            'fallback_models': fallback_models,
        })

    data = request.get_json(silent=True) or {}
    provider = str(data.get('provider') or '').strip().lower()
    model_id = str(data.get('model_id') or '').strip()
    if not _is_supported_ai_provider(provider):
        return _chat_error(ValueError('Unsupported AI provider.'), 422)
    if not model_id:
        return _chat_error(ValueError('Model ID is required.'), 422)
    repository.set_default_model(athlete_id, provider, model_id)
    if hasattr(repository, 'clear_fallback_model'):
        repository.clear_fallback_model(athlete_id, provider=provider, model_id=model_id)
    updated_fallbacks = repository.get_fallback_models(athlete_id) if hasattr(repository, 'get_fallback_models') else []
    return jsonify({
        'default_model': _normalize_default_model(repository.get_default_model(athlete_id)),
        'fallback_models': updated_fallbacks if isinstance(updated_fallbacks, list) else [],
    })


@app.route('/api/settings/ai/fallback-models', methods=['GET', 'POST'])
@login_required
def chat_fallback_models_settings_api():
    athlete_id = _chat_user_id()
    repository = _chat_service().repository
    if request.method == 'GET':
        return jsonify({'fallback_models': repository.get_fallback_models(athlete_id)})

    data = request.get_json(silent=True) or {}
    models_input = data.get('fallback_models')
    if not isinstance(models_input, list):
        return _chat_error(ValueError('fallback_models must be a list.'), 422)
    if len(models_input) > 3:
        return _chat_error(ValueError('Maximum 3 fallback models allowed.'), 422)

    cleaned: list[dict[str, str]] = []
    default_m = repository.get_default_model(athlete_id)
    for item in models_input:
        if not isinstance(item, dict):
            return _chat_error(ValueError('Each fallback model item must be an object.'), 422)
        provider = str(item.get('provider') or '').strip().lower()
        model_id = str(item.get('model_id') or '').strip()
        if not _is_supported_ai_provider(provider):
            return _chat_error(ValueError(f"Unsupported AI provider '{provider}'."), 422)
        if not model_id:
            return _chat_error(ValueError('Model ID is required for each fallback model.'), 422)
        if default_m and default_m.get('provider') == provider and default_m.get('model_id') == model_id:
            return _chat_error(ValueError(f"Model '{model_id}' is currently the default model and cannot be a fallback."), 422)
        if not any(x['provider'] == provider and x['model_id'] == model_id for x in cleaned):
            cleaned.append({'provider': provider, 'model_id': model_id})

    if len(cleaned) > 3:
        return _chat_error(ValueError('Maximum 3 fallback models allowed.'), 422)

    saved = repository.set_fallback_models(athlete_id, cleaned)
    return jsonify({'fallback_models': saved})


def _resolve_provider_class(provider_id: str):
    """Resolve provider class, checking globals first to respect unittest.mock.patch."""
    mapping = {
        "gemini": "GeminiChatProvider",
        "openrouter": "OpenRouterChatProvider",
        "vercel": "VercelChatProvider",
        "kilo": "KiloChatProvider",
        "poe": "PoeChatProvider",
        "ollama": "OllamaChatProvider",
        "mistral": "MistralChatProvider",
        "anthropic": "AnthropicChatProvider",
        "claude": "AnthropicChatProvider",
        "payperq": "PayPerQChatProvider",
        "ppq": "PayPerQChatProvider",
        "magnetapi": "MagnetAPIChatProvider",
        "magnet": "MagnetAPIChatProvider",
    }
    class_name = mapping.get(provider_id)
    if class_name and class_name in globals():
        return globals()[class_name]
    return get_provider_class(provider_id)


def handle_provider_settings_api(provider_id: str):
    """Unified handler for AI provider settings (GET, POST, DELETE)."""
    provider_id = (provider_id or "").strip().lower()
    if not _is_supported_ai_provider(provider_id):
        return _chat_error(ValueError('Unsupported AI provider.'), 404)
    athlete_id = _chat_user_id()
    repository = _chat_service().repository
    manifest = get_provider_manifest(provider_id) or {}
    auth_type = manifest.get('auth_type', 'api_key')
    provider_cls = _resolve_provider_class(provider_id)

    if request.method == 'GET':
        if auth_type == 'url_and_key':
            is_configured = repository.has_provider(athlete_id, provider_id)
            config_data = repository.get_provider_config(athlete_id, provider_id)
            has_key = repository.get_provider_key(athlete_id, provider_id) is not None
            models, default_model = _decorate_models_with_default(repository, athlete_id, provider_id, config_data.get('models', []))
            return jsonify({
                'configured': is_configured,
                'base_url': config_data.get('base_url', 'http://localhost:11434'),
                'has_api_key': has_key,
                'models': models,
                'default_model': default_model,
                'manifest': manifest,
            })

        encrypted_key = repository.get_provider_key(athlete_id, provider_id)
        has_key = encrypted_key is not None
        config_data = repository.get_provider_config(athlete_id, provider_id)
        current_models = list(config_data.get('models', []))
        model_mode = manifest.get('model_mode', 'curated')
        validate_on_refresh = manifest.get('validate_on_refresh', False)

        auth_error_message = None
        if has_key and provider_cls:
            try:
                api_key = decrypt_api_key(encrypted_key, app.secret_key) if encrypted_key else ""
                if model_mode == 'discovered':
                    provider = provider_cls(api_key)
                    models = [
                        {
                            'id': model.id,
                            'name': model.display_name,
                            'display_name': model.display_name,
                            'supports_tools': model.supports_tools,
                            'supports_vision': model.supports_vision,
                            'context_length': model.context_length,
                            'max_output_tokens': model.max_output_tokens,
                            'pricing': model.pricing,
                            'rate_limits': model.rate_limits,
                            'request_limits': model.request_limits,
                            'description': model.description,
                        }
                        for model in provider.list_models()
                    ]
                    config_data['models'] = models
                    repository.save_provider_config(athlete_id, provider_id, config_data)
                    current_models = models
                elif validate_on_refresh and current_models:
                    try:
                        provider = provider_cls(api_key, configured_models=current_models)
                    except TypeError:
                        provider = provider_cls(api_key)
                    refreshed_models = []
                    for model_item in current_models:
                        m_id = str((model_item or {}).get('id') or '').strip()
                        if not m_id:
                            continue
                        try:
                            refreshed = provider.validate_model(m_id)
                            refreshed_models.append(refreshed)
                        except Exception:
                            continue
                    if refreshed_models != current_models:
                        config_data['models'] = refreshed_models
                        repository.save_provider_config(athlete_id, provider_id, config_data)
                        current_models = refreshed_models
            except ChatAuthenticationError as exc:
                logger.warning('%s authentication check failed for athlete=%s: %s', provider_id, athlete_id, exc)
                auth_error_message = str(exc)
                current_models = repository.get_provider_config(athlete_id, provider_id).get('models', [])
            except Exception as exc:
                logger.warning('%s model refresh failed for athlete=%s: %s', provider_id, athlete_id, exc)
                current_models = repository.get_provider_config(athlete_id, provider_id).get('models', [])

        models, default_model = _decorate_models_with_default(repository, athlete_id, provider_id, current_models)
        payload = {
            'configured': has_key and not auth_error_message,
            'models': models,
            'default_model': default_model,
            'manifest': manifest,
        }
        if auth_error_message:
            payload['auth_error'] = auth_error_message
        return jsonify(payload)

    if request.method == 'DELETE':
        repository.remove_provider_key(athlete_id, provider_id)
        repository.clear_default_model(athlete_id, provider=provider_id)
        repository.clear_fallback_model(athlete_id, provider=provider_id)
        return Response(status=204)

    # POST
    data = request.get_json(silent=True) or {}
    if auth_type == 'url_and_key':
        raw_url = str(data.get('base_url') or '').strip() or 'http://localhost:11434'
        if not (raw_url.startswith('http://') or raw_url.startswith('https://')):
            return _chat_error(ValueError('Base URL must begin with http:// or https://'), 422)
        base_url = raw_url.rstrip('/')

        api_key = data.get('api_key')
        enc_key = ""
        if isinstance(api_key, str) and api_key.strip():
            if len(api_key.strip()) > 1024:
                return _chat_error(ValueError('API key is too long.'), 422)
            try:
                enc_key = encrypt_api_key(api_key.strip(), app.secret_key)
            except ChatEncryptionError as exc:
                return _chat_error(exc, 500)
        else:
            existing_key = repository.get_provider_key(athlete_id, provider_id)
            if data.get('keep_key') and existing_key:
                enc_key = existing_key

        discovered_models = []
        plain_key = api_key.strip() if (isinstance(api_key, str) and api_key.strip()) else (decrypt_api_key(enc_key, app.secret_key) if enc_key else "")
        if hasattr(provider_cls, 'test_connection'):
            try:
                connection_result = provider_cls.test_connection(base_url, plain_key)
                discovered_models = connection_result.get('models', [])
            except ChatAuthenticationError as exc:
                logger.warning("%s authorization failed on save for athlete=%s: %s", provider_id, athlete_id, exc)
                return _chat_error(exc, 401)
            except Exception as exc:
                logger.info("%s discovery on save skipped: %s", provider_id, exc)

        cfg = {'base_url': base_url}
        if discovered_models:
            cfg['models'] = discovered_models
        else:
            existing_cfg = repository.get_provider_config(athlete_id, provider_id)
            if existing_cfg.get('models'):
                cfg['models'] = existing_cfg['models']

        repository.save_provider_key(
            athlete_id,
            provider_id,
            enc_key,
            enabled=True,
            config=cfg,
        )
        return jsonify({
            'configured': True,
            'base_url': base_url,
            'has_api_key': bool(enc_key),
            'models': _decorate_models_with_default(repository, athlete_id, provider_id, cfg.get('models', []))[0],
            'default_model': _normalize_default_model(repository.get_default_model(athlete_id)),
        })

    api_key = data.get('api_key')
    if not isinstance(api_key, str) or not api_key.strip() or len(api_key) > 1024:
        return _chat_error(ValueError('Enter a valid API key.'), 422)
    clean_key = api_key.strip()
    try:
        discovered_models = None
        if provider_cls:
            try:
                provider = provider_cls(clean_key)
                if manifest.get('model_mode') == 'discovered':
                    discovered_models = [
                        {
                            'id': model.id,
                            'name': model.display_name,
                            'display_name': model.display_name,
                            'supports_tools': model.supports_tools,
                            'supports_vision': model.supports_vision,
                            'context_length': model.context_length,
                            'max_output_tokens': model.max_output_tokens,
                            'pricing': model.pricing,
                            'rate_limits': model.rate_limits,
                            'request_limits': model.request_limits,
                            'description': model.description,
                        }
                        for model in provider.list_models()
                    ]
                elif hasattr(provider, 'validate_credentials'):
                    provider.validate_credentials()
            except ChatAuthenticationError as exc:
                logger.warning('%s credentials rejected on save for athlete=%s: %s', provider_id, athlete_id, exc)
                return _chat_error(exc, 401)
            except ChatRateLimitError as exc:
                logger.warning('%s rate limit/balance error on save for athlete=%s: %s', provider_id, athlete_id, exc)
                return _chat_error(exc, 402)
            except Exception as exc:
                logger.warning('%s model validation/discovery on key save failed: %s', provider_id, exc)

        existing_config = repository.get_provider_config(athlete_id, provider_id)
        repository.save_provider_key(
            athlete_id,
            provider_id,
            encrypt_api_key(clean_key, app.secret_key),
            config=existing_config,
        )
        if discovered_models is not None:
            existing_config['models'] = discovered_models
            repository.save_provider_config(athlete_id, provider_id, existing_config)
            models = discovered_models
        else:
            models = list(existing_config.get('models', []))
        models, default_model = _decorate_models_with_default(repository, athlete_id, provider_id, models)
        return jsonify({'configured': True, 'models': models, 'default_model': default_model})
    except ChatEncryptionError as exc:
        return _chat_error(exc, 500)


def handle_provider_validate_model_api(provider_id: str):
    """Unified handler for AI model validation."""
    provider_id = (provider_id or "").strip().lower()
    if not _is_supported_ai_provider(provider_id):
        return _chat_error(ValueError('Unsupported AI provider.'), 404)
    athlete_id = _chat_user_id()
    repository = _chat_service().repository
    encrypted_key = repository.get_provider_key(athlete_id, provider_id)
    if not encrypted_key:
        name = AI_PROVIDER_META.get(provider_id, provider_id.title())
        return _chat_error(ChatConfigurationError(f"Configure {name} API key first."), 422)
    data = request.get_json(silent=True) or {}
    model_id = data.get('model_id')
    if not isinstance(model_id, str) or not model_id.strip():
        return _chat_error(ValueError("Model ID is required."), 422)
    clean_id = model_id.strip()
    try:
        api_key = decrypt_api_key(encrypted_key, app.secret_key)
        provider_cls = _resolve_provider_class(provider_id)
        provider = provider_cls(api_key)
        model_info = provider.validate_model(clean_id)
        return jsonify({'valid': True, 'model': model_info})
    except (ValueError, LookupError, ChatError) as exc:
        return _chat_error(exc, 422)
    except Exception as exc:
        logger.exception("%s model validation failed: %s", provider_id, exc)
        return _chat_error(exc, 500)


def handle_provider_models_api(provider_id: str):
    """Unified handler for adding and removing curated AI models."""
    provider_id = (provider_id or "").strip().lower()
    if not _is_supported_ai_provider(provider_id):
        return _chat_error(ValueError('Unsupported AI provider.'), 404)
    athlete_id = _chat_user_id()
    repository = _chat_service().repository
    encrypted_key = repository.get_provider_key(athlete_id, provider_id)
    if not encrypted_key:
        name = AI_PROVIDER_META.get(provider_id, provider_id.title())
        return _chat_error(ChatConfigurationError(f"Configure {name} API key first."), 422)
    data = request.get_json(silent=True) or {}
    model_id = data.get('model_id')
    if not isinstance(model_id, str) or not model_id.strip():
        return _chat_error(ValueError("Model ID is required."), 422)
    clean_id = model_id.strip()

    cfg = repository.get_provider_config(athlete_id, provider_id)
    current_models = list(cfg.get('models', []))

    if request.method == 'DELETE':
        new_models = [m for m in current_models if m.get('id', '').lower() != clean_id.lower()]
        cfg['models'] = new_models
        repository.save_provider_config(athlete_id, provider_id, cfg)
        repository.clear_default_model(athlete_id, provider=provider_id, model_id=clean_id)
        repository.clear_fallback_model(athlete_id, provider=provider_id, model_id=clean_id)
        models, default_model = _decorate_models_with_default(repository, athlete_id, provider_id, new_models)
        return jsonify({'models': models, 'default_model': default_model})

    # POST - add model
    if any(m.get('id', '').lower() == clean_id.lower() for m in current_models):
        models, default_model = _decorate_models_with_default(repository, athlete_id, provider_id, current_models)
        return jsonify({'models': models, 'default_model': default_model})

    try:
        api_key = decrypt_api_key(encrypted_key, app.secret_key)
        provider_cls = _resolve_provider_class(provider_id)
        provider = provider_cls(api_key)
        model_info = provider.validate_model(clean_id)
    except (ValueError, LookupError, ChatError) as exc:
        return _chat_error(exc, 422)

    current_models.append(model_info)
    cfg['models'] = current_models
    repository.save_provider_config(athlete_id, provider_id, cfg)
    models, default_model = _decorate_models_with_default(repository, athlete_id, provider_id, current_models)
    return jsonify({'models': models, 'default_model': default_model}), 201


def handle_provider_test_api(provider_id: str):
    """Unified handler for testing provider connection."""
    provider_id = (provider_id or "").strip().lower()
    if not _is_supported_ai_provider(provider_id):
        return _chat_error(ValueError('Unsupported AI provider.'), 404)
    athlete_id = _chat_user_id()
    repository = _chat_service().repository
    data = request.get_json(silent=True) or {}
    raw_url = str(data.get('base_url') or '').strip() or 'http://localhost:11434'
    if not (raw_url.startswith('http://') or raw_url.startswith('https://')):
        return _chat_error(ValueError('Base URL must begin with http:// or https://'), 422)
    base_url = raw_url.rstrip('/')

    api_key = data.get('api_key')
    if not api_key:
        encrypted_key = repository.get_provider_key(athlete_id, provider_id)
        if encrypted_key:
            try:
                api_key = decrypt_api_key(encrypted_key, app.secret_key)
            except Exception:
                api_key = ""
        else:
            api_key = ""

    provider_cls = _resolve_provider_class(provider_id)
    if not hasattr(provider_cls, 'test_connection'):
        return _chat_error(ValueError(f"Provider '{provider_id}' does not support connection testing."), 422)

    try:
        result = provider_cls.test_connection(base_url, api_key.strip() if isinstance(api_key, str) else "")
        cfg = repository.get_provider_config(athlete_id, provider_id)
        if result.get('models'):
            cfg['base_url'] = base_url
            cfg['models'] = result['models']
            repository.save_provider_config(athlete_id, provider_id, cfg)
        result['models'] = _decorate_models_with_default(repository, athlete_id, provider_id, result.get('models', []))[0]
        result['default_model'] = _normalize_default_model(repository.get_default_model(athlete_id))
        return jsonify(result)
    except (ConnectionError, TimeoutError, ValueError) as exc:
        return _chat_error(exc, 422)
    except Exception as exc:
        logger.exception("%s test connection failed: %s", provider_id, exc)
        return _chat_error(exc, 500)


# Generic Parameterized REST endpoints for all AI providers
@app.route('/api/settings/ai/providers/<provider_id>', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_generic_provider_settings_api(provider_id: str):
    return handle_provider_settings_api(provider_id)


@app.route('/api/settings/ai/providers/<provider_id>/models/validate', methods=['POST'])
@login_required
def chat_generic_provider_validate_model_api(provider_id: str):
    return handle_provider_validate_model_api(provider_id)


@app.route('/api/settings/ai/providers/<provider_id>/models', methods=['POST', 'DELETE'])
@login_required
def chat_generic_provider_models_api(provider_id: str):
    return handle_provider_models_api(provider_id)


@app.route('/api/settings/ai/providers/<provider_id>/test', methods=['POST'])
@login_required
def chat_generic_provider_test_api(provider_id: str):
    return handle_provider_test_api(provider_id)


# Backward-compatible legacy routes (delegating to unified generic handlers)
@app.route('/api/settings/ai/gemini', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_gemini_settings_api():
    return handle_provider_settings_api('gemini')


@app.route('/api/settings/ai/openrouter', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_openrouter_settings_api():
    return handle_provider_settings_api('openrouter')


@app.route('/api/settings/ai/openrouter/models/validate', methods=['POST'])
@login_required
def chat_openrouter_validate_model_api():
    return handle_provider_validate_model_api('openrouter')


@app.route('/api/settings/ai/openrouter/models', methods=['POST', 'DELETE'])
@login_required
def chat_openrouter_models_api():
    return handle_provider_models_api('openrouter')


@app.route('/api/settings/ai/vercel', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_vercel_settings_api():
    return handle_provider_settings_api('vercel')


@app.route('/api/settings/ai/vercel/models/validate', methods=['POST'])
@login_required
def chat_vercel_validate_model_api():
    return handle_provider_validate_model_api('vercel')


@app.route('/api/settings/ai/vercel/models', methods=['POST', 'DELETE'])
@login_required
def chat_vercel_models_api():
    return handle_provider_models_api('vercel')


@app.route('/api/settings/ai/kilo', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_kilo_settings_api():
    return handle_provider_settings_api('kilo')


@app.route('/api/settings/ai/kilo/models/validate', methods=['POST'])
@login_required
def chat_kilo_validate_model_api():
    return handle_provider_validate_model_api('kilo')


@app.route('/api/settings/ai/kilo/models', methods=['POST', 'DELETE'])
@login_required
def chat_kilo_models_api():
    return handle_provider_models_api('kilo')


@app.route('/api/settings/ai/poe', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_poe_settings_api():
    return handle_provider_settings_api('poe')


@app.route('/api/settings/ai/poe/models/validate', methods=['POST'])
@login_required
def chat_poe_validate_model_api():
    return handle_provider_validate_model_api('poe')


@app.route('/api/settings/ai/poe/models', methods=['POST', 'DELETE'])
@login_required
def chat_poe_models_api():
    return handle_provider_models_api('poe')


@app.route('/api/settings/ai/ollama', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_ollama_settings_api():
    return handle_provider_settings_api('ollama')


@app.route('/api/settings/ai/ollama/test', methods=['POST'])
@login_required
def chat_ollama_test_api():
    return handle_provider_test_api('ollama')


@app.route('/api/settings/ai/mistral', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_mistral_settings_api():
    return handle_provider_settings_api('mistral')


@app.route('/api/settings/ai/mistral/models/validate', methods=['POST'])
@login_required
def chat_mistral_validate_model_api():
    return handle_provider_validate_model_api('mistral')


@app.route('/api/settings/ai/mistral/models', methods=['POST', 'DELETE'])
@login_required
def chat_mistral_models_api():
    return handle_provider_models_api('mistral')


@app.route('/api/settings/ai/anthropic', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_anthropic_settings_api():
    return handle_provider_settings_api('anthropic')


@app.route('/api/settings/ai/anthropic/models/validate', methods=['POST'])
@login_required
def chat_anthropic_validate_model_api():
    return handle_provider_validate_model_api('anthropic')


@app.route('/api/settings/ai/anthropic/models', methods=['POST', 'DELETE'])
@login_required
def chat_anthropic_models_api():
    return handle_provider_models_api('anthropic')


@app.route('/api/settings/ai/payperq', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_payperq_settings_api():
    return handle_provider_settings_api('payperq')


@app.route('/api/settings/ai/payperq/models/validate', methods=['POST'])
@login_required
def chat_payperq_validate_model_api():
    return handle_provider_validate_model_api('payperq')


@app.route('/api/settings/ai/payperq/models', methods=['POST', 'DELETE'])
@login_required
def chat_payperq_models_api():
    return handle_provider_models_api('payperq')


@app.route('/api/settings/ai/magnetapi', methods=['GET', 'POST', 'DELETE'])
@login_required
def chat_magnetapi_settings_api():
    return handle_provider_settings_api('magnetapi')


@app.route('/api/settings/ai/magnetapi/models/validate', methods=['POST'])
@login_required
def chat_magnetapi_validate_model_api():
    return handle_provider_validate_model_api('magnetapi')


@app.route('/api/settings/ai/magnetapi/models', methods=['POST', 'DELETE'])
@login_required
def chat_magnetapi_models_api():
    return handle_provider_models_api('magnetapi')


@app.route('/strava/reconnect', methods=['GET'])
@login_required
def strava_reconnect():
    """Start a Strava OAuth reauthorization flow with the needed scopes."""
    if not config.strava_client_id or not config.strava_client_secret:
        flash('Strava reconnect is not configured. Set STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET.', 'error')
        return redirect(url_for('settings'))

    state = secrets.token_urlsafe(24)
    session['strava_oauth_state'] = state
    return redirect(_build_strava_authorize_url(state))


@app.route('/strava/callback', methods=['GET'])
@login_required
def strava_oauth_callback():
    """Complete the Strava OAuth reconnect flow."""
    error = request.args.get('error')
    if error:
        return render_template(
            STRAVA_RECONNECT_TEMPLATE,
            title=STRAVA_RECONNECT_TITLE,
            error_message=f'Strava cancelled the reconnect flow: {error}',
            settings_url=url_for('settings'),
        )

    code = request.args.get('code')
    state = request.args.get('state')
    expected_state = session.pop('strava_oauth_state', None)

    if not code:
        return render_template(
            STRAVA_RECONNECT_TEMPLATE,
            title=STRAVA_RECONNECT_TITLE,
            error_message='Strava did not return an authorization code.',
            settings_url=url_for('settings'),
        )

    if not state or state != expected_state:
        return render_template(
            STRAVA_RECONNECT_TEMPLATE,
            title=STRAVA_RECONNECT_TITLE,
            error_message='Strava reconnect state did not match. Please try again.',
            settings_url=url_for('settings'),
        )

    try:
        token_data = StravaClient(config).exchange_authorization_code(code)
        new_refresh_token = token_data.get('refresh_token', '')
        if new_refresh_token:
            config.strava_refresh_token = new_refresh_token

        repo = get_db()
        seeded_profile = seed_profile_from_strava(config, repo)
        weight = float(seeded_profile.get('weight', 0) or 0) if seeded_profile else 0.0

        return render_template(
            STRAVA_RECONNECT_TEMPLATE,
            title=STRAVA_RECONNECT_TITLE,
            success=True,
            refresh_token=new_refresh_token,
            scope=token_data.get('scope', ''),
            athlete=token_data.get('athlete', {}),
            seeded_weight=weight,
            settings_url=url_for('settings'),
        )
    except Exception as e:
        logger.exception(f"Error reconnecting with Strava: {e}")
        return render_template(
            STRAVA_RECONNECT_TEMPLATE,
            title=STRAVA_RECONNECT_TITLE,
            error_message=str(e),
            settings_url=url_for('settings'),
        )


@app.route('/fonts', methods=['GET'])
@login_required
def fonts_specimen_page():
    """Render the hidden Font Specimen page."""
    return render_template(
        "fonts.html",
        title="Font Specimen",
        fonts=GOOGLE_FONTS,
    )


@app.route('/license', methods=['GET'])
@login_required
def license_page():
    """Render the License & Credits page and inject diagnostic info.

    Injects detected Chromium and Python versions into the template for
    debugging and compatibility information.

    Returns:
        Response: The rendered license and credits page.
    """
    return render_template(
        'license.html',
        title="License & Credits",
        chromium_version=CHROMIUM_VERSION,
        python_version=PYTHON_VERSION
    )


@app.route('/api/settings', methods=['GET'])
@login_required
def get_settings():
    """Return runtime and database settings as JSON for the UI settings panel.

    The endpoint reads environment and repository-derived configuration and
    returns a JSON object used by the settings UI to display runtime status.

    Returns:
        flask.Response: JSON payload describing runtime and database settings.
    """
    full_sync = os.environ.get('FULL_SYNC', '')
    fast_sync = os.environ.get('FAST_SYNC', '')

    repo = get_db()
    db_type = config.database_type or 'unknown'
    db_host = None
    db_port = None

    # Prefer the repository's config if available, otherwise fall back to the global config
    db_config = getattr(repo, 'config', config)

    if db_type == 'mysql':
        db_host = config.mysql_host or getattr(db_config, 'mysql_host', 'unknown')
        db_port = config.mysql_port or getattr(db_config, 'mysql_port', 'unknown')
    elif db_type == 'postgresql':
        db_host = config.postgresql_host or getattr(db_config, 'postgresql_host', 'unknown')
        db_port = config.postgresql_port or getattr(db_config, 'postgresql_port', 'unknown')
    elif db_type == 'firebird':
        db_host = config.firebird_host or getattr(db_config, 'firebird_host', 'unknown')
        db_port = config.firebird_port or getattr(db_config, 'firebird_port', 'unknown')
    else:
        db_host = 'unknown'
        db_port = 'unknown'

    table_counts = repo.get_table_record_counts()

    return jsonify({
        'full_sync': {
            'expression': full_sync,
            'description': describe_cron(full_sync)
        },
        'fast_sync': {
            'expression': fast_sync,
            'description': describe_cron(fast_sync)
        },
        'database': {
            'type': db_type,
            'host': db_host,
            'port': db_port,
            'table_counts': table_counts
        }
    })


@app.route('/api/profile', methods=['GET'])
@login_required
def get_profile_api():
    """Return the athlete profile as JSON.

    Returns:
        flask.Response: The athlete profile as stored in the repository or a
        default empty profile if none exists. On error returns a 500 error
        payload.
    """
    try:
        ensure_startup_profile_sync()
        repo = get_db()
        profile = repo.get_profile()
        if not profile:
            default_profile = {
                'athlete_id': 0, 'first_name': '', 'last_name': '', 'weight': 0,
                'gps_simplification': getattr(config, 'gps_simplification', 0),
                'enable_weather_data': False,
            }
            default_profile.update(dict.fromkeys(UPDATE_STRAVA_FIELDS, ''))
            return jsonify(default_profile)
        # Never expose the Strava refresh token to the client — it is stored
        # in the database purely so it survives an app restart (see
        # kinetiqo.profile_sync) and has no business being in the UI/API.
        profile = {k: v for k, v in profile.items() if k != 'refresh_token'}
        if profile.get('gps_simplification') is None:
            profile['gps_simplification'] = getattr(config, 'gps_simplification', 0)
        else:
            profile['gps_simplification'] = int(profile['gps_simplification'])
            config.gps_simplification = int(profile['gps_simplification'])
        return jsonify(profile)
    except Exception as e:
        logger.exception(f"Error fetching profile: {e}")
        return jsonify({'error': str(e)}), 500


def _normalize_strava_agent_name(value: object) -> str:
    """Return the canonical slug used in ``{{agent-ai-<name>}}`` placeholders."""
    normalized = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")
    return normalized[:64]


def _strava_agents_config(profile: dict) -> dict:
    """Read the profile-owned JSON configuration for Strava AI agents."""
    raw = profile.get('strava_agents_config') or ''
    try:
        config_value = raw if isinstance(raw, dict) else json_module.loads(raw)
    except (TypeError, ValueError):
        config_value = {}
    agents = (config_value.get('agents') or []) if isinstance(config_value, dict) else []
    return {
        'enabled': bool(config_value.get('enabled', True)) if isinstance(config_value, dict) else True,
        'agents': [
            {'name': str(agent.get('name') or ''), 'prompt': str(agent.get('prompt') or '')}
            for agent in agents if isinstance(agent, dict) and agent.get('name')
        ],
    }


def _save_strava_agents_config(repo, profile: dict, config_value: dict) -> None:
    repo.upsert_profile(
        _profile_id(profile),
        str(profile.get('first_name') or ''),
        str(profile.get('last_name') or ''),
        float(profile.get('weight') or 0),
        refresh_token=str(profile.get('refresh_token') or ''),
        ftp=profile.get('ftp'),
        gps_simplification=profile.get('gps_simplification'),
        strava_agents_config=json_module.dumps(config_value),
        **{field: str(profile.get(field) or '') for field in UPDATE_STRAVA_FIELDS},
    )


@app.route('/api/profile/strava-agents', methods=['GET', 'POST', 'PUT'])
@login_required
def strava_agents_api():
    """List or create named AI agents used by Strava description templates."""
    repo = get_db()
    profile = repo.get_profile()
    if not profile:
        return jsonify({'error': 'No profile exists yet — initialize a profile first.'}), 404
    _ = _profile_id(profile)
    agents_config = _strava_agents_config(profile)
    agents = agents_config['agents']

    if request.method == 'GET':
        return jsonify({'agents': agents, 'enabled': agents_config['enabled']})

    if request.method == 'PUT':
        enabled = (request.get_json() or {}).get('enabled')
        if not isinstance(enabled, bool):
            return jsonify({'error': 'Enabled must be a boolean.', 'field': 'enabled'}), 422
        agents_config['enabled'] = enabled
        _save_strava_agents_config(repo, profile, agents_config)
        return jsonify({'enabled': enabled})

    data = request.get_json() or {}
    name = _normalize_strava_agent_name(data.get('name'))
    if not name:
        return jsonify({'error': 'Agent name must contain letters or numbers.', 'field': 'name'}), 422
    if any(agent['name'].lower() == name for agent in agents):
        return jsonify({'error': f'An agent named "{name}" already exists.', 'field': 'name'}), 422
    agent = {'name': name, 'prompt': str(data.get('prompt') or '').strip()}
    agents_config['agents'].append(agent)
    _save_strava_agents_config(repo, profile, agents_config)
    return jsonify({'agent': agent}), 201


@app.route('/api/profile/strava-agents/activities', methods=['GET'])
@login_required
def strava_agent_activities_api():
    """Return local activity-picker matches scoped to the signed-in athlete."""
    query = str(request.args.get('query') or '').strip()
    if len(query) < 2:
        return jsonify({'error': 'Enter at least two characters to search activities.', 'field': 'query'}), 422

    repo = get_db()
    profile = repo.get_profile()
    if not profile:
        return jsonify({'error': 'No profile exists yet — initialize a profile first.'}), 404

    activities, _, _ = repo.search_activities(
        profile_id=_profile_id(profile),
        filters={'keyword': query, 'sort_by': 'start_date', 'sort_order': 'desc'},
        limit=10,
    )
    return jsonify({
        'activities': [
            {
                'id': str(activity.get('id') or activity.get('activity_id') or ''),
                'name': str(activity.get('name') or ''),
                'sport': str(activity.get('sport') or activity.get('type') or ''),
                'start_date': activity.get('start_date') or '',
            }
            for activity in activities
        ],
    })


@app.route('/api/profile/strava-agents/try', methods=['POST'])
@login_required
def try_strava_agent_prompt_api():
    """Generate an uncached named-agent preview for one local activity."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Request body must be a JSON object.'}), 422
    prompt = data.get('prompt')
    activity_id = str(data.get('activity_id') or '').strip()
    if not isinstance(prompt, str) or not prompt.strip():
        return jsonify({'error': 'Agent prompt cannot be empty.', 'field': 'prompt'}), 422
    if not activity_id.isdigit():
        return jsonify({'error': 'Select a valid activity.', 'field': 'activity_id'}), 422

    repo = get_db()
    profile = repo.get_profile()
    if not profile:
        return jsonify({'error': 'No profile exists yet — initialize a profile first.'}), 404
    if not _strava_agents_config(profile)['enabled']:
        return jsonify({'error': 'Enable AI Agent before trying a prompt.', 'field': 'enabled'}), 422

    chat_service = _chat_service()
    prof_id = str(_profile_id(profile) or '')
    legacy_aid = str(profile.get('strava_athlete_id') or profile.get('athlete_id') or prof_id)
    default_model = _normalize_default_model(chat_service.repository.get_default_model(
        chat_service.repository.resolve_athlete_id(legacy_aid)
    ))
    if default_model is None:
        return jsonify({'error': 'Configure a default AI model before trying a prompt.', 'field': 'default_model'}), 422

    activities, _, _ = repo.search_activities(
        profile_id=_profile_id(profile),
        filters={'keyword': activity_id, 'sort_by': 'start_date', 'sort_order': 'desc'},
        limit=10,
    )
    activity = next(
        (
            candidate for candidate in activities
            if str(candidate.get('id') or candidate.get('activity_id') or '') == activity_id
        ),
        None,
    )
    if activity is None:
        return jsonify({'error': 'Selected activity was not found for this athlete.', 'field': 'activity_id'}), 404

    act_pk = activity.get('id') or activity.get('activity_id')
    if act_pk and not activity.get('weather_json') and hasattr(repo, 'get_activity_weather'):
        try:
            stored_weather = repo.get_activity_weather(act_pk)
            if isinstance(stored_weather, dict) and stored_weather.get('weather_json'):
                activity['weather_json'] = stored_weather['weather_json']
        except Exception as weather_err:
            logger.debug('Could not load weather for agent preview activity %s: %s', act_pk, weather_err)

    from kinetiqo.chat.agent_runner import run_agent_prompt

    response_text, status = run_agent_prompt(chat_service, legacy_aid, activity, prompt)
    if not response_text or status == 'failed':
        return jsonify({'error': 'AI could not generate a preview. Please try again.'}), 502
    return jsonify({'response': response_text, 'status': status})


@app.route('/api/profile/strava-agents/<string:name>', methods=['PUT', 'DELETE'])
@login_required
def strava_agent_api(name: str):
    """Update an agent prompt or remove an agent and its template placeholders."""
    normalized_name = _normalize_strava_agent_name(name)
    if not normalized_name or normalized_name != name:
        return jsonify({'error': 'Invalid agent name.', 'field': 'name'}), 422

    repo = get_db()
    profile = repo.get_profile()
    if not profile:
        return jsonify({'error': 'No profile exists yet — initialize a profile first.'}), 404
    _ = _profile_id(profile)
    agents_config = _strava_agents_config(profile)
    agents = agents_config['agents']
    if normalized_name not in {agent['name'] for agent in agents}:
        return jsonify({'error': 'Agent not found.'}), 404

    if request.method == 'PUT':
        data = request.get_json() or {}
        updated_name = _normalize_strava_agent_name(data.get('name', normalized_name))
        if not updated_name:
            return jsonify({'error': 'Agent name must contain letters or numbers.', 'field': 'name'}), 422
        if updated_name != normalized_name and updated_name in {agent['name'] for agent in agents}:
            return jsonify({'error': f'An agent named "{updated_name}" already exists.', 'field': 'name'}), 422

        prompt = str(data.get('prompt') or '').strip()
        if updated_name != normalized_name:
            template_updates = {
                field: str(profile.get(field) or "").replace(
                    f"{{{{agent-ai-{normalized_name}}}}}",
                    f"{{{{agent-ai-{updated_name}}}}}",
                )
                for field in UPDATE_STRAVA_FIELDS
            }
            for field, value in template_updates.items():
                profile[field] = value
                setattr(config, field, value)
            agents_config['agents'] = [
                {'name': updated_name, 'prompt': prompt} if agent['name'] == normalized_name else agent
                for agent in agents
            ]
            _save_strava_agents_config(repo, profile, agents_config)
        else:
            agents_config['agents'] = [
                {'name': agent['name'], 'prompt': prompt} if agent['name'] == normalized_name else agent
                for agent in agents
            ]
            _save_strava_agents_config(repo, profile, agents_config)
        invalidated = repo.purge_strava_agent_ai_responses(normalized_name)
        return jsonify({
            'agent': {'name': updated_name, 'prompt': prompt},
            'invalidated_cache_entries': invalidated,
        })

    referenced_by = [
        field for field in UPDATE_STRAVA_FIELDS
        if f"{{{{agent-ai-{normalized_name}}}}}" in str(profile.get(field) or "")
    ]
    confirm = bool((request.get_json() or {}).get('confirm'))
    if not confirm:
        return jsonify({'requires_confirmation': True, 'referenced_by': referenced_by}), 409

    if referenced_by:
        template_updates = {
            field: str(profile.get(field) or "").replace(f"{{{{agent-ai-{normalized_name}}}}}", "")
            for field in UPDATE_STRAVA_FIELDS
        }
        for field, value in template_updates.items():
            profile[field] = value
            setattr(config, field, value)
    agents_config['agents'] = [agent for agent in agents if agent['name'] != normalized_name]
    _save_strava_agents_config(repo, profile, agents_config)
    invalidated = repo.purge_strava_agent_ai_responses(normalized_name)
    return jsonify({'deleted': normalized_name, 'referenced_by': referenced_by, 'invalidated_cache_entries': invalidated})


@app.route('/api/profile/sync', methods=['POST'])
@login_required
def api_sync_profile_from_strava():
    """Manually fetch and sync athlete profile data (name, weight) from Strava.

    Returns:
        flask.Response: JSON payload with success status and the updated profile,
        or an error message with appropriate HTTP status code (e.g. 429 on rate limit).
    """
    try:
        repo = get_db()
        seeded = seed_profile_from_strava(config, repo, force=True)
        profile = repo.get_profile() or seeded or {}
        if not profile and not seeded:
            return jsonify({'error': 'Strava returned an empty or invalid athlete profile.'}), 400

        safe_profile = {k: v for k, v in profile.items() if k != 'refresh_token'}
        if safe_profile.get('gps_simplification') is None:
            safe_profile['gps_simplification'] = getattr(config, 'gps_simplification', 0)
        else:
            safe_profile['gps_simplification'] = int(safe_profile['gps_simplification'])

        first_name = safe_profile.get('first_name', '')
        last_name = safe_profile.get('last_name', '')
        weight = safe_profile.get('weight', 0)
        logger.info(f"Manual profile sync from Strava succeeded: {first_name} {last_name}, {weight} kg")
        return jsonify({
            'success': True,
            'message': 'Profile synchronized from Strava successfully.',
            'profile': safe_profile,
        })
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else 500
        if status_code == 429:
            err_msg = "Strava rate limit exceeded (429 Too Many Requests). Please wait a few minutes before trying again."
        elif status_code == 401:
            err_msg = "Strava authorization failed (401 Unauthorized). Please reconnect your Strava account."
        else:
            err_msg = f"Strava API error ({status_code}): {e}"
        logger.warning(f"Manual profile sync failed: {err_msg}")
        return jsonify({'error': err_msg}), status_code
    except Exception as e:
        logger.warning(f"Manual profile sync failed: {e}")
        return jsonify({'error': f"Failed to sync profile from Strava: {e}"}), 500


@app.route('/api/profile', methods=['PUT', 'POST'])
@login_required
def update_profile_api():
    """Update individual profile fields and Strava templates with validation.

    Expects a JSON body with optional ``first_name``, ``last_name``,
    ``weight``, ``ftp``, and ``update_strava_*`` templates.

    Returns:
        flask.Response: The updated profile on success, or an error payload
        with a suitable HTTP status code on validation/database failure.
    """
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Invalid request body'}), 400

        repo = get_db()
        existing = repo.get_profile()
        if not existing:
            return jsonify({'error': 'No profile exists yet — sync from Strava first.'}), 404
        agent_names = {agent['name'] for agent in _strava_agents_config(existing)['agents']}

        first_name = data.get('first_name', existing['first_name'])
        last_name = data.get('last_name', existing['last_name'])

        # Validate weight: must be a positive number (allow 0 to clear)
        if 'weight' in data:
            try:
                weight = float(data['weight'])
            except (TypeError, ValueError):
                return jsonify({'error': 'Weight must be a number.'}), 422
            if weight < 0:
                return jsonify({'error': 'Weight must be zero or positive.'}), 422
        else:
            weight = existing['weight']

        # Validate ftp: must be a positive number up to 1000 W (or None/null to clear)
        if 'ftp' in data:
            if data['ftp'] is None or data['ftp'] == '':
                ftp = None
            else:
                try:
                    ftp = float(data['ftp'])
                except (TypeError, ValueError):
                    return jsonify({'error': 'FTP must be a number.'}), 422
                if ftp <= 0 or ftp > 1000:
                    return jsonify({'error': 'FTP must be between 1 and 1000 W.'}), 422
        else:
            ftp = existing.get('ftp')

        # Validate gps_simplification: integer 0-10
        if 'gps_simplification' in data:
            try:
                gps_simplification = int(data['gps_simplification'])
            except (TypeError, ValueError):
                return jsonify({'error': 'GPS simplification level must be an integer (0-10).', 'field': 'gps_simplification'}), 422
            if not (0 <= gps_simplification <= 10):
                return jsonify({'error': 'GPS simplification level must be between 0 and 10.', 'field': 'gps_simplification'}), 422
            config.gps_simplification = gps_simplification
        else:
            gps_simplification = existing.get('gps_simplification')
            if gps_simplification is None:
                gps_simplification = getattr(config, 'gps_simplification', 0)
            else:
                gps_simplification = int(gps_simplification)
                config.gps_simplification = gps_simplification

        if 'enable_weather_data' in data:
            if not isinstance(data['enable_weather_data'], bool):
                return jsonify({'error': 'Weather preference must be true or false.', 'field': 'enable_weather_data'}), 422
            enable_weather_data = data['enable_weather_data']
        else:
            enable_weather_data = bool(existing.get('enable_weather_data', False))

        # UPDATE_STRAVA_* templates can be updated via GUI / API payload
        template_updates = {}
        for field in UPDATE_STRAVA_FIELDS:
            if field in data:
                val = str(data[field] or '')
                val = re.sub(r"^(?:✨\s*Kinetiqo(?:\s+AI)?|Kinetiqo(?:\s+AI)?\s*✨)[:\s]\s*", "", val).strip()
                val = normalize_template(val)
                is_valid, err_msg = validate_template(val, agent_names)
                if not is_valid:
                    return jsonify({'error': err_msg, 'field': field}), 422
                template_updates[field] = val
                setattr(config, field, val)
            else:
                val = existing.get(field, '')
                template_updates[field] = val
                setattr(config, field, val)

        prof_id = _profile_id(existing)
        repo.upsert_profile(prof_id, first_name, last_name, weight,
                            refresh_token=existing.get('refresh_token', '') or '',
                            ftp=ftp,
                            gps_simplification=gps_simplification,
                            enable_weather_data=enable_weather_data,
                            **template_updates)

        response_payload = {
            'id': prof_id,
            'profile_id': prof_id,
            'athlete_id': existing.get('strava_athlete_id') or existing.get('athlete_id') or prof_id,
            'strava_athlete_id': existing.get('strava_athlete_id'),
            'first_name': first_name,
            'last_name': last_name,
            'weight': weight,
            'ftp': ftp,
            'gps_simplification': gps_simplification,
            'enable_weather_data': enable_weather_data,
        }
        response_payload.update(template_updates)
        return jsonify(response_payload)
    except Exception as e:
        logger.exception(f"Error updating profile: {e}")
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Activity Goals API
# ---------------------------------------------------------------------------

def _build_goals_response(goals_rows: list) -> dict:
    """Merge DB goal rows with the activity goals catalogue for the UI.

    Args:
        goals_rows (list[dict]): Rows returned from the repository containing
            persisted goal values (may be empty).

    Returns:
        dict: Mapping string(activity_type_id) -> combined goal metadata and
        persisted values suitable for JSON serialization.
    """
    goals_by_type = {int(g['activity_type_id']): g for g in goals_rows}
    result = {}
    for type_id, meta in ACTIVITY_GOALS_TYPES.items():
        row = goals_by_type.get(type_id, {})
        result[str(type_id)] = {
            'activity_type_id': type_id,
            'name': meta['name'],
            'icon': meta['icon'],
            'strava_types': meta['strava_types'],  # needed by client pill/filter logic
            'weekly_distance_goal': row.get('weekly_distance_goal'),
            'monthly_distance_goal': row.get('monthly_distance_goal'),
            'yearly_distance_goal': row.get('yearly_distance_goal'),
            'weekly_elevation_goal': row.get('weekly_elevation_goal'),
            'monthly_elevation_goal': row.get('monthly_elevation_goal'),
            'yearly_elevation_goal': row.get('yearly_elevation_goal'),
        }
    return result


@app.route('/api/goals', methods=['GET'])
@login_required
def get_goals_api():
    """Return activity goals for the authenticated athlete.

    Returns:
        flask.Response: JSON mapping of activity goal configuration for the
        logged-in athlete or an error payload on failure.
    """
    try:
        profile = get_db().get_profile()
        if not profile:
            return jsonify(_build_goals_response([]))
        return jsonify(_build_goals_response(get_db().get_goals(_profile_id(profile))))
    except Exception as e:
        logger.exception(f"Error fetching goals: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/goals', methods=['PUT'])
@login_required
def update_goals_api():
    """Upsert activity goals for the authenticated athlete.

    Expects a JSON array of goal objects describing targets per activity type.

    Returns:
        flask.Response: ``{'success': True}`` on success or an error payload on
        failure.
    """
    try:
        data = request.get_json()
        if not data or not isinstance(data, list):
            return jsonify({'error': 'Expected a JSON array of goal objects'}), 400

        profile = get_db().get_profile()
        if not profile:
            return jsonify({'error': 'No profile exists yet — initialize a profile first.'}), 404

        prof_id = _profile_id(profile)

        def _parse(val):
            """Convert user input to a positive float or None (= unset)."""
            if val is None or val == '':
                return None
            try:
                v = float(val)
                return v if v > 0 else None
            except (TypeError, ValueError):
                return None

        repo = get_db()
        for item in data:
            type_id = int(item.get('activity_type_id', 0))
            if type_id not in ACTIVITY_GOALS_TYPES:
                continue
            repo.upsert_goal(
                prof_id,
                type_id,
                weekly_distance_goal=_parse(item.get('weekly_distance_goal')),
                monthly_distance_goal=_parse(item.get('monthly_distance_goal')),
                yearly_distance_goal=_parse(item.get('yearly_distance_goal')),
                weekly_elevation_goal=_parse(item.get('weekly_elevation_goal')),
                monthly_elevation_goal=_parse(item.get('monthly_elevation_goal')),
                yearly_elevation_goal=_parse(item.get('yearly_elevation_goal')),
            )

        return jsonify({'success': True})
    except Exception as e:
        logger.exception(f"Error updating goals: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/activities', methods=['GET', 'DELETE'])
def get_activities_api():
    """API endpoint to list activities (GET) or delete activities (DELETE).

    GET behaviour:
      - Supports pagination parameters ``page`` and ``per_page`` for server-side mode.
      - Supports filtering by ``types[]``, ``startDate`` and ``endDate``.

    DELETE behaviour:
      - Expects JSON body containing ``activity_ids`` and delegates to the
        bulk delete handler.

    Returns:
        flask.Response: JSON payload containing activity rows and aggregated
        totals in the ``data`` and ``totals`` keys respectively.
    """
    if request.method == 'DELETE':
        return delete_activities_api()

    # Check if pagination parameters are provided
    page = request.args.get('page', type=int)
    per_page = request.args.get('per_page', type=int)

    sort_column = request.args.get('sortColumn', 'start_date')
    sort_dir = request.args.get('sortDir', 'DESC')

    # Handle types filtering
    types = request.args.getlist('types[]')
    if not types:
        types = None

    # Handle date filtering
    start_date = request.args.get('startDate')
    end_date = request.args.get('endDate')

    if per_page is None:
        # Client-side processing mode: return all data
        # We use a very high limit to effectively fetch "all"
        limit = 100000
        offset = 0
    else:
        # Server-side processing mode
        if page is None:
            page = 1
        limit = per_page
        offset = (page - 1) * per_page

    try:
        repo = get_db()

        # Fetch activities directly from database
        activities = repo.get_activities_web(
            limit=limit,
            offset=offset,
            sort_by=sort_column,
            sort_order=sort_dir,
            types=types,
            start_date=start_date,
            end_date=end_date
        )

        # Calculate totals for the filtered dataset
        totals = repo.get_activities_totals(
            types=types,
            start_date=start_date,
            end_date=end_date
        )

        data = []
        for a in activities:
            # Format date
            try:
                # Parse ISO format (e.g., 2023-05-15T10:30:00Z)
                dt = datetime.fromisoformat(a['start_date'].replace('Z', UTC_OFFSET_SUFFIX))
                formatted_date = dt.strftime(config.date_format)
                # Keep original timestamp for sorting
                timestamp = int(dt.timestamp())
            except Exception as e:
                logger.warning(f"Could not parse date {a['start_date']}: {e}")
                formatted_date = a['start_date']
                timestamp = 0

            data.append({
                'id': a['id'],
                'strava_activity_id': a.get('strava_activity_id'),
                'garmin_activity_id': str(a['garmin_activity_id']) if a.get('garmin_activity_id') is not None else None,
                'name': a.get('name') or '',
                'type': a.get('type') or '',
                'date': {
                    'display': formatted_date,
                    'timestamp': timestamp
                },
                'distance': float(a.get('distance') or 0.0),
                'elevation': float(a.get('total_elevation_gain') or 0.0),
                'moving_time': int(a.get('moving_time') or 0),
                'average_speed': float(a.get('average_speed') or 0.0),
                'average_heartrate': int(a.get('average_heartrate') or 0),
                'average_watts': float(a.get('average_watts') or 0.0),
                'max_watts': float(a.get('max_watts') or 0.0),
                'weighted_average_watts': float(a.get('weighted_average_watts') or 0.0),
                'device_watts': int(a.get('device_watts')) if a.get('device_watts') is not None else None,
                'calories': float(a.get('calories')) if a.get('calories') is not None else None,
                'kilojoules': float(a.get('kilojoules')) if a.get('kilojoules') is not None else None,
                'achievement_count': int(a.get('achievement_count') or 0),
                'pr_count': int(a.get('pr_count') or 0),
                'suffer_score': int(a.get('suffer_score') or 0),
                'average_temp': float(a.get('average_temp')) if a.get('average_temp') is not None else None,
                'elev_high': float(a.get('elev_high')) if a.get('elev_high') is not None else None,
                'elev_low': float(a.get('elev_low')) if a.get('elev_low') is not None else None,
                'gear_id': a.get('gear_id') or None,
                'has_heartrate': bool(a.get('has_heartrate')) if a.get('has_heartrate') is not None else False,
                'workout_type': int(a.get('workout_type')) if a.get('workout_type') is not None else None,
                'ai_responses': a.get('ai_responses') or None,
                'weather': {
                    'temp_min': float(a['weather_temp_min']) if a.get('weather_temp_min') is not None else None,
                    'temp_max': float(a['weather_temp_max']) if a.get('weather_temp_max') is not None else None,
                    'temp_avg': float(a['weather_temp_avg']) if a.get('weather_temp_avg') is not None else None,
                    'temp_display': (
                        f"{round(float(a['weather_temp_avg']))}°C"
                        if a.get('weather_temp_min') is not None and a.get('weather_temp_max') is not None and round(float(a['weather_temp_min'])) == round(float(a['weather_temp_max']))
                        else f"{round(float(a['weather_temp_min']))}-{round(float(a['weather_temp_max']))}°C"
                        if a.get('weather_temp_min') is not None and a.get('weather_temp_max') is not None
                        else f"{round(float(a['weather_temp_avg']))}°C" if a.get('weather_temp_avg') is not None else ""
                    ),
                    'condition': a.get('weather_condition') or 'Unknown',
                    'condition_icon': a.get('weather_condition_icon') or 'clear-day',
                    'wind_deg': int(a['weather_wind_deg']) if a.get('weather_wind_deg') is not None else None,
                    'wind_cardinal': (
                        ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[round(int(a['weather_wind_deg']) / 45.0) % 8]
                        if a.get('weather_wind_deg') is not None else None
                    ),
                    'wind_speed': float(a['weather_wind_speed']) if a.get('weather_wind_speed') is not None else None,
                    'wind_gust_max': float(a['weather_wind_gust_max']) if a.get('weather_wind_gust_max') is not None else None,
                    'precipitation': a.get('weather_precipitation') or None
                } if a.get('weather_temp_avg') is not None else None
            })

        return jsonify({
            'data': data,
            'recordsTotal': len(data),  # This might be inaccurate if paginated, but for client-side it's fine.
            # For server-side, we should use count_activities.
            # But here we are mixing modes.
            # If per_page is set, we are doing server-side pagination.
            # recordsTotal should be total in DB.
            # recordsFiltered should be total matching filters.
            'totals': totals
        })
    except Exception as e:
        logger.exception(f"Error fetching activities: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/activities/<activity_id>', methods=['DELETE'])
@login_required
def delete_activity_api(activity_id):
    """Delete a single activity by its id.

    Args:
        activity_id (str): Identifier of the activity to delete.

    Returns:
        flask.Response: JSON success or error payload.
    """
    try:
        repo = get_db()

        repo.delete_activity(activity_id)
        _power_cache.invalidate()

        # Log the deletion
        try:
            repo.log_sync(added=0, removed=1, trigger="web", success=True, action="delete", user=getattr(current_user, 'id', 'admin'))
        except Exception as log_err:
            logger.exception(f"Failed to log deletion: {log_err}")

        return jsonify({'success': True, 'message': f'Activity {activity_id} deleted successfully'})
    except Exception as e:
        logger.exception(f"Error deleting activity {activity_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@login_required
def delete_activities_api():
    """Delete multiple activities provided in the request JSON.

    Expects a JSON body: {"activity_ids": ["123", "456", ...]}.

    Returns:
        flask.Response: JSON success or error payload.
    """
    activity_ids = request.json.get('activity_ids', [])
    if not activity_ids:
        return jsonify({'success': False, 'error': 'No activity IDs provided'}), 400

    try:
        repo = get_db()

        repo.delete_activities(activity_ids)
        _power_cache.invalidate()

        try:
            stats_res = repo.update_statistics()
            logger.info(f"Database statistics updated after bulk deletion of {len(activity_ids)} activities: {stats_res}")
        except Exception as opt_err:
            logger.warning(f"Failed to update database statistics after bulk deletion: {opt_err}")

        try:
            repo.log_sync(added=0, removed=len(activity_ids), trigger="web", success=True, action="delete_bulk",
                          user=getattr(current_user, 'id', 'admin'))
        except Exception as log_err:
            logger.exception(f"Failed to log bulk deletion: {log_err}")

        return jsonify({'success': True, 'message': f'{len(activity_ids)} activities deleted successfully'})
    except Exception as e:
        logger.exception(f"Error deleting activities: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/activities/purge-ai', methods=['POST'])
@login_required
def purge_ai_analysis_api():
    """Purge cached AI responses for specified activity IDs.

    Expects a JSON body: {"activity_ids": ["123", "456", ...]}.

    Returns:
        flask.Response: JSON success or error payload.
    """
    data = request.get_json(silent=True) or {}
    activity_ids = data.get('activity_ids', [])
    if not activity_ids:
        return jsonify({'success': False, 'error': 'No activity IDs provided'}), 400

    try:
        repo = get_db()
        repo.purge_activities_ai_responses(activity_ids)
        return jsonify({
            'success': True,
            'message': f'AI analysis purged for {len(activity_ids)} activities.',
            'purged_count': len(activity_ids),
        })
    except Exception as e:
        logger.exception(f"Error purging AI analysis: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


def _has_strava_description_templates() -> bool:
    """Return True if at least one UPDATE_STRAVA_* field in DB profile (or config fallback) is non-empty."""
    try:
        repo = get_db()
        profile = repo.get_profile()
        if profile and any(bool((profile.get(field) or "").strip()) for field in UPDATE_STRAVA_FIELDS):
            return True
    except Exception as e:
        logger.warning(f"Could not check Strava description templates in DB: {e}")

    return any_update_strava_template_configured(config)


def _is_weather_configured() -> bool:
    """Check if the Visual Crossing API key is configured."""
    return bool((getattr(config, "visual_crossing_api_key", None) or os.getenv("VISUAL_CROSSING_API_KEY", "")).strip())


@app.route('/sync', methods=['GET'])
@login_required
def sync_page():
    """Redirect /sync to /fastsync."""
    return redirect(url_for('fastsync'))


def _has_active_sync_for_user(repo) -> bool:
    """Return True strictly when the repo confirms an active sync job for the current user."""
    if repo is None or not hasattr(repo, 'has_active_sync_job'):
        return False
    try:
        user_id = str(getattr(current_user, 'id', 'admin'))
        if hasattr(repo, 'recover_expired_sync_jobs'):
            repo.recover_expired_sync_jobs()
        return repo.has_active_sync_job(user_id) is True
    except Exception:
        return False


def _build_sync_flow_summary(repo, profile=None) -> dict:
    """Summarize enabled sync providers and per-step workflow order for Fast/Full Sync UI."""
    from kinetiqo.sync_settings import (
        ALL_SYNC_STEPS,
        DEFAULT_SYNC_ORDER,
        SyncSettings,
        default_sync_settings,
        parse_sync_settings,
    )

    prof = profile if isinstance(profile, dict) else {}
    pid = _profile_id(prof) or 1
    strava_configured = bool(
        getattr(config, 'strava_client_id', '')
        and getattr(config, 'strava_client_secret', '')
        and (getattr(config, 'strava_refresh_token', '') or prof.get('refresh_token'))
    )

    settings = default_sync_settings(strava_enabled=strava_configured)
    if repo is not None and hasattr(repo, 'get_sync_settings'):
        try:
            raw = repo.get_sync_settings(pid, strava_enabled_fallback=strava_configured)
            if isinstance(raw, SyncSettings):
                settings = raw
            elif isinstance(raw, (dict, str)):
                settings = parse_sync_settings(raw, strava_enabled_fallback=strava_configured)
        except Exception:
            pass

    garmin_acct = None
    if repo is not None and hasattr(repo, 'get_active_provider_account'):
        try:
            cand = repo.get_active_provider_account(pid, 'garmin')
            if isinstance(cand, dict):
                garmin_acct = cand
        except Exception:
            pass

    garmin_connected = bool(garmin_acct and garmin_acct.get('status') == 'connected')
    garmin_enabled = bool(settings.providers.garmin.enabled)
    garmin_unofficial = bool(settings.providers.garmin.unofficial_connect_enabled)
    garmin_inbound = bool(
        garmin_enabled
        and garmin_connected
        and settings.directions.garmin_to_kinetiqo.source_only_action == 'import'
    )
    garmin_outbound_fit = bool(
        garmin_enabled
        and garmin_connected
        and garmin_unofficial
        and settings.providers.garmin.upload_missing_activities
        and settings.directions.kinetiqo_to_garmin.source_only_action == 'upload'
    )
    garmin_outbound_meta = bool(
        garmin_enabled
        and garmin_connected
        and garmin_unofficial
        and any(r not in ('target', 'skip') for r in settings.directions.kinetiqo_to_garmin.metadata.values())
    )
    garmin_outbound = bool(garmin_outbound_fit or garmin_outbound_meta)
    strava_enabled = bool(settings.providers.strava.enabled)
    strava_inbound = bool(
        strava_enabled
        and strava_configured
        and settings.directions.strava_to_kinetiqo.source_only_action == 'import'
    )
    weather_configured = _is_weather_configured()
    agents_cfg = _strava_agents_config(prof) if prof else {'enabled': True, 'agents': []}
    ai_agents_enabled = bool(agents_cfg.get('enabled', True))
    ai_agents_count = len(agents_cfg.get('agents', []))
    ai_agents_active = bool(ai_agents_enabled and ai_agents_count > 0)

    garmin_label = ''
    if garmin_acct:
        garmin_label = str(
            garmin_acct.get('display_name')
            or garmin_acct.get('external_account_id')
            or garmin_acct.get('external_user_id')
            or ''
        )

    sync_order = list(getattr(settings, 'sync_order', None) or DEFAULT_SYNC_ORDER)

    if not garmin_enabled:
        g2k_label, g2k_detail = 'Disabled', 'Disabled in Sync Options'
    elif not garmin_connected:
        g2k_label, g2k_detail = 'Not connected', 'Garmin account not connected'
    elif garmin_inbound:
        g2k_label, g2k_detail = 'Active', 'Imports activities & FIT streams'
    else:
        g2k_label, g2k_detail = 'Paused', 'Inbound paused in Sync Options'

    if not strava_configured:
        s2k_label, s2k_detail = 'Not configured', 'Strava API credentials not configured'
    elif not strava_enabled:
        s2k_label, s2k_detail = 'Disabled', 'Disabled in Sync Options'
    elif strava_inbound:
        s2k_label, s2k_detail = 'Active', 'Downloads activities & streams into Kinetiqo'
    else:
        s2k_label, s2k_detail = 'Paused', 'Ingestion paused'

    if not garmin_enabled:
        k2g_label, k2g_detail = 'Disabled', 'Disabled in Sync Options'
    elif not garmin_connected:
        k2g_label, k2g_detail = 'Not connected', 'Garmin account not connected'
    elif not garmin_unofficial:
        k2g_label, k2g_detail = 'Needs Unofficial', 'Requires Unofficial Connect API'
    elif garmin_outbound_fit and garmin_outbound_meta:
        k2g_label, k2g_detail = 'Active (FIT + Meta)', 'Uploads missing (latest first) & metadata'
    elif garmin_outbound_fit:
        k2g_label, k2g_detail = 'Active (FIT)', 'Uploads missing activities (latest first)'
    elif garmin_outbound_meta:
        k2g_label, k2g_detail = 'Active (Meta)', 'Pushes local metadata updates'
    else:
        k2g_label, k2g_detail = 'Paused', 'Outbound upload & metadata paused'

    if weather_configured:
        w_label, w_detail = 'Active', 'Fetches historical weather for outdoor activities'
    else:
        w_label, w_detail = 'API Key Missing', 'Set VISUAL_CROSSING_API_KEY to enable'

    if not ai_agents_enabled:
        a_label, a_detail = 'Disabled', 'AI agents disabled in Settings'
    elif ai_agents_count == 0:
        a_label, a_detail = 'No Agents', 'Configure AI agents in Settings'
    else:
        a_label, a_detail = 'Active', f'Triggers AI enrichment ({ai_agents_count} agent{"s" if ai_agents_count != 1 else ""})'

    has_strava_templates = _has_strava_description_templates()
    if not strava_configured:
        usd_label, usd_detail = 'Not configured', 'Strava API credentials not configured'
    elif not strava_enabled:
        usd_label, usd_detail = 'Disabled', 'Disabled in Sync Options'
    elif not has_strava_templates:
        usd_label, usd_detail = 'No Templates', 'Configure UPDATE_STRAVA_* templates in Settings'
    else:
        usd_label, usd_detail = 'Active', 'Updates Strava descriptions from templates'

    step_cards = {
        'garmin_to_kinetiqo': {
            'key': 'garmin_to_kinetiqo',
            'title': 'Garmin → Kinetiqo',
            'kind': 'direction',
            'source_icon': 'icons/garmin.svg',
            'target_icon': 'img/kinetiqo_logo.png',
            'source_alt': 'Garmin logo',
            'target_alt': 'Kinetiqo logo',
            'active': garmin_inbound,
            'accent': 'emerald',
            'status_label': g2k_label,
            'status_detail': g2k_detail,
        },
        'strava_to_kinetiqo': {
            'key': 'strava_to_kinetiqo',
            'title': 'Strava → Kinetiqo',
            'kind': 'direction',
            'source_icon': 'icons/strava.svg',
            'target_icon': 'img/kinetiqo_logo.png',
            'source_alt': 'Strava logo',
            'target_alt': 'Kinetiqo logo',
            'active': strava_inbound,
            'accent': 'orange',
            'status_label': s2k_label,
            'status_detail': s2k_detail,
        },
        'kinetiqo_to_garmin': {
            'key': 'kinetiqo_to_garmin',
            'title': 'Kinetiqo → Garmin',
            'kind': 'direction',
            'source_icon': 'img/kinetiqo_logo.png',
            'target_icon': 'icons/garmin.svg',
            'source_alt': 'Kinetiqo logo',
            'target_alt': 'Garmin logo',
            'active': garmin_outbound,
            'accent': 'sky',
            'status_label': k2g_label,
            'status_detail': k2g_detail,
        },
        'add_weather_info': {
            'key': 'add_weather_info',
            'title': 'Add weather info',
            'kind': 'weather',
            'source_icon': 'img/visual_crossing_logo.png',
            'target_icon': 'img/kinetiqo_logo.png',
            'source_alt': 'Visual Crossing logo',
            'target_alt': 'Kinetiqo logo',
            'active': weather_configured,
            'accent': 'amber',
            'status_label': w_label,
            'status_detail': w_detail,
        },
        'run_agent': {
            'key': 'run_agent',
            'title': 'Run agent',
            'kind': 'agent',
            'source_icon': '',
            'target_icon': 'img/kinetiqo_logo.png',
            'source_alt': 'AI agent icon',
            'target_alt': 'Kinetiqo logo',
            'active': ai_agents_active,
            'accent': 'purple',
            'status_label': a_label,
            'status_detail': a_detail,
        },
        'update_strava_description': {
            'key': 'update_strava_description',
            'title': 'Update Strava description',
            'kind': 'direction',
            'source_icon': 'img/kinetiqo_logo.png',
            'target_icon': 'icons/strava.svg',
            'source_alt': 'Kinetiqo logo',
            'target_alt': 'Strava logo',
            'active': bool(strava_configured and strava_enabled and has_strava_templates),
            'accent': 'orange',
            'status_label': usd_label,
            'status_detail': usd_detail,
        },
    }

    raw_step_enabled = getattr(settings, 'step_enabled', None) or {}
    step_enabled = {k: bool(raw_step_enabled.get(k, True)) for k in ALL_SYNC_STEPS}

    active_steps = []
    active_keys = set()
    for key in sync_order:
        card = step_cards.get(key)
        if card and card['active']:
            active_steps.append({
                'step': len(active_steps) + 1,
                'enabled': step_enabled.get(key, True),
                **card,
            })
            active_keys.add(key)

    inactive_steps = []
    for key in ALL_SYNC_STEPS:
        if key not in active_keys:
            card = dict(step_cards[key])
            if card['active']:
                card['status_label'] = 'Not in workflow'
            inactive_steps.append(card)

    return {
        'garmin_enabled': garmin_enabled,
        'garmin_connected': garmin_connected,
        'garmin_account_label': garmin_label,
        'garmin_inbound': garmin_inbound,
        'garmin_outbound_fit': garmin_outbound_fit,
        'garmin_outbound_meta': garmin_outbound_meta,
        'garmin_outbound': garmin_outbound,
        'strava_configured': strava_configured,
        'strava_enabled': strava_enabled,
        'strava_inbound': strava_inbound,
        'has_strava_templates': has_strava_templates,
        'weather_configured': weather_configured,
        'ai_agents_active': ai_agents_active,
        'has_active_sync': _has_active_sync_for_user(repo),
        'sync_order': sync_order,
        'step_enabled': step_enabled,
        'step_options': settings.step_options.model_dump(mode='json'),
        'ordered_directions': active_steps,
        'inactive_steps': inactive_steps,
    }


@app.route('/fullsync', methods=['GET'])
@login_required
def fullsync():
    """Render the Full Sync UI page which triggers a full Strava sync.

    Returns:
        Response: The rendered sync UI page configured for a full sync.
    """
    weather_configured = _is_weather_configured()
    repo = None
    profile = {}
    try:
        repo = get_db()
        profile = repo.get_profile() or {}
    except Exception:
        logger.debug("Could not load profile/sync flow for full sync page.")
    sync_flow = _build_sync_flow_summary(repo, profile)
    return render_template('sync.html', title="Full Sync", sync_type="full", limits=get_dynamic_limit_days(),
                           has_strava_templates=_has_strava_description_templates(),
                           weather_enabled=False,
                           weather_configured=weather_configured,
                           sync_flow=sync_flow)


@app.route('/fastsync', methods=['GET'])
@login_required
def fastsync():
    """Render the Fast Sync UI page for incremental syncs.

    Returns:
        Response: The rendered sync UI page configured for a fast/incremental sync.
    """
    weather_configured = _is_weather_configured()
    repo = None
    profile = {}
    try:
        repo = get_db()
        profile = repo.get_profile() or {}
        weather_enabled = bool(profile.get('enable_weather_data', False)) if weather_configured else False
    except Exception:
        logger.exception("Could not load weather preference for fast sync page.")
        weather_enabled = False
    sync_flow = _build_sync_flow_summary(repo, profile)
    return render_template('sync.html', title="Fast Sync", sync_type="fast",
                           has_strava_templates=_has_strava_description_templates(),
                           weather_enabled=weather_enabled,
                           weather_configured=weather_configured,
                           sync_flow=sync_flow)


# --- HTMX / Reactive API Endpoints ---

@app.route('/sync/start/<type>', methods=['POST'])
@login_required
def start_sync_ui(type):
    """Create a durable sync job and return an HTML fragment attaching to its read-only stream."""
    if type not in ('full', 'fast'):
        return jsonify({'error': 'Sync type must be full or fast.'}), 400
    try:
        limit_days = int(request.form.get('limit_days', '0')) if type == 'full' else 0
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid sync period.'}), 422
    if limit_days < 0:
        return jsonify({'error': 'Sync period must be zero or a positive number of days.'}), 422

    user_id = str(getattr(current_user, 'id', 'admin'))
    repo = get_db()
    repo.recover_expired_sync_jobs()
    if repo.has_active_sync_job(user_id):
        return jsonify({'error': 'You already have an active sync job.'}), 409

    from kinetiqo.sync_settings import (
        SyncSettings,
        default_sync_settings,
        parse_sync_settings,
    )

    profile = repo.get_profile() if hasattr(repo, 'get_profile') else {}
    prof = profile if isinstance(profile, dict) else {}
    profile_id = _profile_id(prof) or 1
    strava_configured = bool(
        getattr(config, 'strava_client_id', '')
        and getattr(config, 'strava_client_secret', '')
        and (getattr(config, 'strava_refresh_token', '') or prof.get('refresh_token'))
    )
    settings = default_sync_settings(strava_enabled=strava_configured)
    if hasattr(repo, 'get_sync_settings'):
        try:
            raw_ss = repo.get_sync_settings(profile_id, strava_enabled_fallback=strava_configured)
            if isinstance(raw_ss, SyncSettings):
                settings = raw_ss
            elif isinstance(raw_ss, (dict, str)):
                settings = parse_sync_settings(raw_ss, strava_enabled_fallback=strava_configured)
        except Exception:
            pass

    raw_step_enabled = getattr(settings, 'step_enabled', None) or {}

    if 'update_strava' in request.form:
        update_strava = request.form.get('update_strava') in ('on', 'true', '1')
    else:
        update_strava = (
            ('update_strava_description' in settings.sync_order)
            and bool(raw_step_enabled.get('update_strava_description', True))
        )

    if 'retrigger_ai_agents' in request.form:
        retrigger_ai_agents = request.form.get('retrigger_ai_agents') in ('on', 'true', '1')
    else:
        retrigger_ai_agents = bool(settings.step_options.run_agent.retrigger_ai_agents)

    weather_configured = _is_weather_configured()
    weather_skip_on_full_sync = bool(settings.step_options.add_weather_info.skip_on_full_sync)
    if weather_configured:
        if 'weather_data' in request.form:
            update_weather = 'on' in request.form.getlist('weather_data')
        else:
            update_weather = (
                ('add_weather_info' in settings.sync_order)
                and bool(raw_step_enabled.get('add_weather_info', True))
                and not (type == 'full' and weather_skip_on_full_sync)
            )
        if 'resync_weather' in request.form:
            resync_weather = request.form.get('resync_weather') in ('on', 'true', '1')
            if resync_weather and not update_weather:
                return jsonify({'error': 'Weather data must be enabled to resync existing weather.'}), 422
        else:
            resync_weather = bool(update_weather and settings.step_options.add_weather_info.resync_weather)
    else:
        update_weather = False
        resync_weather = False
    options = {
        'full_sync': type == 'full',
        'limit_days': limit_days,
        'update_strava': update_strava,
        'retrigger_ai_agents': retrigger_ai_agents,
        'update_weather': update_weather,
        'resync_weather': resync_weather,
    }
    job_id = secrets.token_urlsafe(24)
    repo.create_sync_job(job_id, type, user_id, options)

    def run_job() -> None:
        job_repo = None
        sync_service = None
        try:
            job_repo = create_repository(config)
            sync_service = SyncService(config)
            job_repo.update_sync_job(
                job_id,
                status='running',
                started_at=datetime.now(timezone.utc),
            )
            job_repo.append_sync_job_event(job_id, {'html': '<p class="block truncate">Sync worker started.</p>'})

            def cancellation_requested() -> bool:
                job = job_repo.get_sync_job(job_id)
                return bool(job and job.get('cancel_requested'))

            for progress in sync_service.sync(
                full_sync=options['full_sync'],
                trigger='web',
                user=user_id,
                limit_days=limit_days,
                update_strava=update_strava,
                retrigger_ai_agents=retrigger_ai_agents,
                update_weather=update_weather,
                resync_weather=resync_weather,
                cancel_requested=cancellation_requested,
                job_id=job_id,
            ):
                event_data = progress.partition('\n\n')[0]
                if event_data.startswith('data:'):
                    event_data = event_data[5:].lstrip()
                job_repo.append_sync_job_event(job_id, {'html': event_data})

            final_job = job_repo.get_sync_job(job_id) or {}
            terminal_status = 'cancelled' if final_job.get('cancel_requested') else 'completed'
            job_repo.update_sync_job(
                job_id,
                status=terminal_status,
                completed_at=datetime.now(timezone.utc),
            )
        except Exception as error:
            logger.exception("Web sync job %s failed.", job_id)
            if job_repo is not None:
                job_repo.update_sync_job(
                    job_id,
                    status='failed',
                    completed_at=datetime.now(timezone.utc),
                    error_message=str(error)[:1000],
                )
                job_repo.append_sync_job_event(job_id, {
                    'html': f'<p class="block truncate text-red-600">Sync failed: {html.escape(str(error))}</p>'
                })
        finally:
            if sync_service is not None:
                sync_service.close()
            if job_repo is not None:
                job_repo.close()
            _power_cache.invalidate()

    try:
        worker = threading.Thread(target=run_job, name=f'kinetiqo-sync-{job_id}', daemon=True)
        worker.start()
    except Exception as error:
        logger.exception("Could not schedule web sync job %s.", job_id)
        repo.update_sync_job(
            job_id,
            status='failed',
            completed_at=datetime.now(timezone.utc),
            error_message=str(error)[:1000],
        )
        return jsonify({'error': 'Could not schedule the sync worker.'}), 500
    sse_url = f"/api/sync/stream/{job_id}"

    safe_job_id = html.escape(job_id)
    return f'''
    <div id="sync-log-area" data-sync-job-id="{safe_job_id}" class="min-w-0 overflow-hidden">
        <div sse-connect="{sse_url}" class="min-w-0 overflow-hidden">
            <div id="sync-result" sse-swap="message" hx-swap="innerHTML" class="bg-gray-50 rounded-lg p-4 min-h-[200px] border border-gray-100 min-w-0 overflow-hidden">
                <div class="mb-4 min-w-0 overflow-hidden">
                    <div class="font-mono text-xs text-gray-600 overflow-y-auto min-w-0 w-full space-y-1" style="height: 500px; overflow-x: hidden;">
                        <p class="block max-w-full truncate">Initializing sync...</p>
                    </div>
                </div>
                <script>window.kinetiqoCurrentSyncJobId = {json_module.dumps(job_id)};</script>
                <div class="text-center pt-4 border-t border-gray-200">
                    <p class="text-sm font-medium mb-3 inline-flex items-center justify-center gap-2 sync-progress-text">
                        <img src="/static/img/kinetiqo-loading-32x32.webp" alt="Loading..." class="h-4 w-4 inline-block" width="16" height="16">
                        <span>Sync in progress...</span>
                    </p>
                </div>
            </div>
        </div>
    </div>
    
    <button id="start-sync-btn" hx-swap-oob="true" disabled
            class="px-5 py-2 bg-gray-400 text-white rounded-lg text-sm font-medium transition shadow-sm inline-flex items-center justify-center cursor-not-allowed">
        <img src="/static/img/kinetiqo-loading-32x32.webp" alt="Loading..." class="h-5 w-5 inline-block" width="20" height="20">
    </button>
    '''


@app.route('/api/sync/stream/<job_id>', methods=['GET'])
@login_required
def sync_stream(job_id):
    """Replay persisted progress events for a job owned by the authenticated user."""
    user_id = str(getattr(current_user, 'id', 'admin'))
    repository = get_db()
    job = repository.get_sync_job(job_id)
    if not job:
        return jsonify({'error': 'Sync job not found.'}), 404
    if str(job.get('owner_id')) != user_id:
        return jsonify({'error': 'You do not own this sync job.'}), 403
    try:
        after_sequence = max(0, int(request.headers.get('Last-Event-ID', '0')))
    except ValueError:
        return jsonify({'error': 'Invalid event sequence.'}), 400

    def generate():
        event_repo = create_repository(config)
        try:
            sequence = after_sequence
            while True:
                events = event_repo.get_sync_job_events(job_id, after_sequence=sequence)
                for event in events:
                    sequence = int(event['event_sequence'])
                    payload = event.get('payload') or {}
                    event_data = str(payload.get('html') or '')
                    yield f"id: {sequence}\nevent: message\ndata: {event_data}\n\n"
                current_job = event_repo.get_sync_job(job_id)
                if not current_job or current_job.get('status') in ('completed', 'failed', 'cancelled', 'interrupted'):
                    if not events:
                        break
                if not events:
                    yield ': keep-alive\n\n'
                    _time.sleep(0.5)
        finally:
            event_repo.close()

    return Response(generate(), mimetype='text/event-stream')


@app.route('/api/sync/stop/<job_id>', methods=['POST'])
@login_required
def stop_sync_job(job_id):
    """Request cancellation of a sync job owned by the authenticated user."""
    user_id = str(getattr(current_user, 'id', 'admin'))
    repo = get_db()
    changed = repo.request_sync_job_cancel(job_id, user_id)
    if not changed:
        existing = repo.get_sync_job(job_id) if hasattr(repo, 'get_sync_job') else None
        if (
            isinstance(existing, dict)
            and str(existing.get('owner_id')) == user_id
            and existing.get('status') in ('queued', 'running')
            and existing.get('cancel_requested')
        ):
            return '', 204
        return jsonify({'error': 'Active sync job not found or not owned by this user.'}), 404
    return '', 204


@app.route('/api/sync/stop', methods=['POST'])
@login_required
def stop_sync():
    """Signal the long-running sync process to stop via a filesystem flag.

    Returns:
        flask.Response: Empty 204 response on success or a JSON error payload
        on failure.
    """
    try:
        with open(STOP_SIGNAL_FILE, 'w') as f:
            f.write('stop')
        logger.info("Stop signal created.")
        return '', 204
    except Exception as e:
        logger.exception(f"Failed to create stop signal: {e}")
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Activity Detail Routes & Endpoints
# ---------------------------------------------------------------------------

@app.route('/activity/<activity_id>', methods=['GET'])
@login_required
def activity_detail(activity_id):
    """Render comprehensive Activity Detail view for a given activity ID."""
    repo = get_db()
    activity = repo.get_activity_detail(activity_id)
    if not activity:
        flash("Activity not found.")
        return redirect(url_for('activities'))

    # Load athlete profile
    profile = repo.get_profile()
    _ = session.get('athlete_id') or _profile_id(profile) or activity.get('profile_id')

    # Configured agents
    agents_cfg = _strava_agents_config(profile) if profile else {'enabled': True, 'agents': []}
    configured_agents = agents_cfg.get('agents', [])

    # Stream coverage
    coverage = {}
    try:
        coverage = repo.get_stream_coverage(int(activity_id))
    except Exception as e:
        logger.warning(f"Failed to get stream coverage for activity {activity_id}: {e}")

    # Compute analytical breakdowns server-side
    stream_rows = []
    try:
        stream_rows = repo.get_activity_stream_window(
            int(activity_id),
            columns=["ts", "distance", "altitude", "heartrate", "watts", "cadence", "speed", "lat", "lng", "grade_smooth", "moving"],
            max_rows=20000
        )
    except Exception as e:
        logger.warning(f"Failed to fetch streams for analytics for {activity_id}: {e}")

    from kinetiqo.analytics.activity_summary import build_activity_analytics
    ftp_val = profile.get('ftp') if profile else None
    analytics = build_activity_analytics(
        stream_rows,
        ftp=float(ftp_val) if ftp_val else None,
        max_hr=activity.get('max_heartrate')
    )

    # Weather
    weather = None
    try:
        weather = repo.get_activity_weather(activity_id)
    except Exception as e:
        logger.warning(f"Failed to fetch weather for {activity_id}: {e}")

    # Custom background image check
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'activity-detail-cache'
    cache_dir.mkdir(exist_ok=True)
    has_custom_image = (cache_dir / f"{activity_id}.png").exists()

    is_export = request.args.get('export') == '1'
    selected_agent = request.args.get('agent', '').strip()

    return render_template(
        'activity_detail.html',
        title=f"Activity: {activity.get('name', 'Detail')}",
        activity=activity,
        profile=profile,
        configured_agents=configured_agents,
        selected_agent=selected_agent,
        coverage=coverage,
        analytics=analytics,
        weather=weather,
        has_custom_image=has_custom_image,
        is_export=is_export,
        tile_providers=_build_tile_providers(),
    )


@app.route('/api/activity/<activity_id>/streams', methods=['GET'])
@login_required
def activity_streams(activity_id):
    """Return downsampled, timestamp-aligned streams for an activity."""
    max_points = request.args.get('max_points', 1500, type=int)
    max_points = max(100, min(max_points, 5000))
    repo = get_db()
    try:
        raw_rows = repo.get_activity_stream_window(
            int(activity_id),
            columns=["ts", "distance", "altitude", "heartrate", "watts", "cadence", "speed", "lat", "lng", "grade_smooth"],
            max_rows=20000
        )
        if not raw_rows:
            return jsonify({'has_streams': False, 'points': [], 'bounds': None})

        from kinetiqo.mcp.utils import downsample_stream_window
        downsampled, _ = downsample_stream_window(raw_rows, max_auto_samples=max_points)

        coords = [[float(r['lat']), float(r['lng'])] for r in downsampled if r.get('lat') is not None and r.get('lng') is not None]
        bounds = None
        if coords:
            lats = [c[0] for c in coords]
            lngs = [c[1] for c in coords]
            bounds = [[min(lats), min(lngs)], [max(lats), max(lngs)]]

        return jsonify({
            'has_streams': True,
            'points': downsampled,
            'bounds': bounds
        })
    except Exception as e:
        logger.exception(f"Failed to fetch streams for activity {activity_id}: {e}")
        return jsonify({'error': str(e), 'has_streams': False, 'points': [], 'bounds': None}), 500


@app.route('/api/activity/<activity_id>/ai-analyze', methods=['POST'])
@login_required
def activity_ai_analyze(activity_id):
    """Execute on-demand AI analysis for an activity and persist to activities.ai_responses."""
    payload = request.get_json(silent=True) or {}
    agent_name = str(payload.get('agent_name') or '').strip().lower()
    custom_directive = str(payload.get('custom_directive') or '').strip()

    if not agent_name:
        return jsonify({'success': False, 'error': 'Agent name is required.'}), 422

    repo = get_db()
    activity = repo.get_activity_detail(activity_id)
    if not activity:
        return jsonify({'success': False, 'error': 'Activity not found.'}), 404

    if not activity.get('weather_json') and hasattr(repo, 'get_activity_weather'):
        try:
            stored_weather = repo.get_activity_weather(activity_id)
            if isinstance(stored_weather, dict) and stored_weather.get('weather_json'):
                activity['weather_json'] = stored_weather['weather_json']
        except Exception as weather_err:
            logger.debug('Could not load weather for AI analyze activity %s: %s', activity_id, weather_err)

    profile = repo.get_profile()
    athlete_id = session.get('athlete_id') or _profile_id(profile) or activity.get('profile_id') or activity.get('athlete_id')
    agents_cfg = _strava_agents_config(profile) if profile else {'enabled': True, 'agents': []}
    configured_agents = {a.get('name', '').lower(): a.get('prompt', '') for a in agents_cfg.get('agents', [])}

    if agent_name not in configured_agents:
        return jsonify({'success': False, 'error': f"Agent '{agent_name}' is not configured in Settings."}), 422

    base_prompt = configured_agents[agent_name]
    full_prompt = base_prompt
    if custom_directive:
        full_prompt += f"\n\nAdditional Directive:\n{custom_directive}"

    from kinetiqo.chat.agent_runner import run_agent_prompt

    chat_service = _chat_service()
    resp_text, status = run_agent_prompt(
        chat_service=chat_service,
        athlete_id=str(athlete_id),
        activity=activity,
        athlete_prompt=full_prompt,
    )

    if resp_text:
        ai_responses = activity.get('ai_responses')
        if not isinstance(ai_responses, dict):
            ai_responses = {}
        token = f"agent-ai-{agent_name}"
        ai_responses[token] = resp_text
        try:
            repo.update_activity_ai_responses(int(activity_id), ai_responses)
        except Exception as save_err:
            logger.warning(f"Failed to update activity ai_responses: {save_err}")

        return jsonify({
            'success': True,
            'agent_name': agent_name,
            'response': resp_text,
            'status': status
        })
    else:
        return jsonify({
            'success': False,
            'error': f"AI generation failed: {status}. Check AI provider configuration in Settings."
        }), 422


@app.route('/api/activity/photo/<activity_id>', methods=['GET'])
@login_required
def activity_photo_get(activity_id):
    """Serve cached custom background image for an activity."""
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'activity-detail-cache'
    cache_dir.mkdir(exist_ok=True)
    cached = cache_dir / f"{activity_id}.png"
    if cached.exists():
        return Response(cached.read_bytes(), mimetype=PNG_MIMETYPE)
    return '', 404


@app.route('/api/activity/upload/<activity_id>', methods=['POST'])
@login_required
def activity_photo_upload(activity_id):
    """Upload custom background image for an activity."""
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'activity-detail-cache'
    cache_dir.mkdir(exist_ok=True)

    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    filename = file.filename.lower() if file.filename else ''
    allowed = ('.png', '.jpg', '.jpeg', '.webp', '.heic', '.heif')
    if not any(filename.endswith(ext) for ext in allowed):
        return jsonify({'error': 'Invalid file type. Allowed: PNG, JPG, WEBP, HEIC'}), 400

    try:
        raw = file.read()
        if not raw:
            return jsonify({'error': 'Uploaded file is empty'}), 400
        if filename.endswith(('.heic', '.heif')):
            import pillow_heif
            heif_file = pillow_heif.read_heif(raw)
            img = Image.frombytes(heif_file.mode, heif_file.size, heif_file.data, "raw")
        else:
            img = Image.open(io.BytesIO(raw))

        img = img.convert('RGB')
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        png_bytes = buf.getvalue()

        target = cache_dir / f"{activity_id}.png"
        target.write_bytes(png_bytes)
        return Response(png_bytes, mimetype=PNG_MIMETYPE)
    except Exception as e:
        logger.exception(f"Failed to process activity image upload: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/activity/clear-image/<activity_id>', methods=['POST'])
@login_required
def activity_photo_clear(activity_id):
    """Remove custom background image for an activity."""
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'activity-detail-cache'
    target = cache_dir / f"{activity_id}.png"
    if target.exists():
        try:
            target.unlink()
        except Exception as e:
            logger.warning(f"Failed to delete activity image {target}: {e}")
    return jsonify({'success': True})


@app.route('/api/activity/export/<activity_id>', methods=['POST'])
@login_required
def activity_export(activity_id):
    """Export the Activity Detail canvas as a pixel-perfect PNG or vector PDF via Playwright."""
    payload = request.get_json(silent=True) or {}
    export_format = str(payload.get('format', 'png')).lower()
    try:
        data_bytes = render_activity_artifact(activity_id, payload)
    except RuntimeError as e:
        logger.exception("Playwright package is not installed: %s", e)
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        safe_act_id = re.sub(r'[^a-zA-Z0-9_-]', '', str(activity_id))
        logger.exception("Activity export failed for %s: %s", safe_act_id, e)
        return jsonify({'error': str(e)}), 500

    repo = get_db()
    act_name = "activity"
    try:
        name_val = repo.get_activity_name(activity_id)
        if name_val:
            act_name = re.sub(r'[^a-zA-Z0-9_-]', '_', name_val)[:40]
    except Exception:
        pass

    if export_format == 'pdf':
        return Response(
            data_bytes,
            mimetype='application/pdf',
            headers={'Content-Disposition': f'attachment; filename="kinetiqo-activity-{activity_id}-{act_name}.pdf"'}
        )
    return Response(
        data_bytes,
        mimetype=PNG_MIMETYPE,
        headers={'Content-Disposition': f'attachment; filename="kinetiqo-activity-{activity_id}-{act_name}.png"'}
    )


@app.route('/poster/<activity_id>', methods=['GET'])
@login_required
def poster(activity_id):
    """Render the poster page for a given activity id.

    Args:
        activity_id (str): Activity identifier to render the poster for.

    Returns:
        Response: The rendered poster page or a redirect to activities if the
        activity cannot be found.
    """
    repo = get_db()
    # Fetch basic activity info from DB
    activities = repo.get_activities_by_ids([activity_id])
    activity = activities[0] if activities else None
    if not activity:
        flash("Activity not found.")
        return redirect(url_for('activities'))

    return render_template('poster.html', title="Activity Poster", activity=activity, tile_providers=_build_tile_providers())


@app.route('/api/poster/photo/<activity_id>', methods=['GET'])
@login_required
def poster_photo_get(activity_id):
    """Serve a cached poster photo or fetch it from Strava and cache it.

    Args:
        activity_id (str): Activity identifier for which to serve the poster photo.

    Returns:
        Response: PNG bytes on success, or an empty
        404 response on failure.
    """
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    cache_dir.mkdir(exist_ok=True)
    cached = cache_dir / f"{activity_id}.png"
    if cached.exists():
        return Response(cached.read_bytes(), mimetype=PNG_MIMETYPE)
    # Try to fetch from Strava if a linked strava_activity_id exists
    try:
        act = get_db().get_activity_detail(activity_id)
        strava_id = act.get('strava_activity_id') if act else None
        if not strava_id:
            return '', 404
        photo_url = _fetch_strava_activity_photo(str(strava_id))
        if photo_url:
            img_data = _download_and_convert_to_png(photo_url)
            if img_data:
                cached.write_bytes(img_data)
                return Response(img_data, mimetype=PNG_MIMETYPE)
    except Exception as e:
        logger.exception(f"Failed to fetch poster photo for {activity_id}: {e}")
    return '', 404


@app.route('/api/poster/photo/<activity_id>', methods=['POST'])
@login_required
def poster_photo_reload(activity_id):
    """Force re-download of the activity photo from Strava and cache it.

    Args:
        activity_id (str): Internal activity identifier whose photo should be reloaded.

    Returns:
        Response: PNG bytes on success or a JSON error payload on failure.
    """
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    cache_dir.mkdir(exist_ok=True)
    cached = cache_dir / f"{activity_id}.png"
    try:
        act = get_db().get_activity_detail(activity_id)
        strava_id = act.get('strava_activity_id') if act else None
        if not strava_id:
            return jsonify({'error': 'Activity is not linked to Strava'}), 404
        photo_url = _fetch_strava_activity_photo(str(strava_id))
        if photo_url:
            img_data = _download_and_convert_to_png(photo_url)
            if img_data:
                cached.write_bytes(img_data)
                return Response(img_data, mimetype=PNG_MIMETYPE)
        return jsonify({'error': 'No photo found on Strava'}), 404
    except Exception as e:
        logger.exception(f"Failed to reload poster photo for {activity_id}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/poster/upload/<activity_id>', methods=['POST'])
@login_required
def poster_photo_upload(activity_id):
    """Upload and store a custom image for an activity poster.

    The endpoint accepts common image formats and converts them to PNG for
    consistent use in the poster generator.

    Args:
        activity_id (str): Activity identifier to attach the uploaded image to.

    Returns:
        Response: PNG bytes of the converted image or a JSON error payload on
        failure.
    """
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    cache_dir.mkdir(exist_ok=True)

    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    filename = file.filename.lower() if file.filename else ''
    allowed = ('.png', '.jpg', '.jpeg', '.webp', '.heic', '.heif')
    if not any(filename.endswith(ext) for ext in allowed):
        return jsonify({'error': 'Invalid file type. Allowed: PNG, JPG, WEBP, HEIC'}), 400

    try:
        raw = file.read()
        if not raw:
            return jsonify({'error': 'Uploaded file is empty'}), 400
        # Convert to PNG
        if filename.endswith(('.heic', '.heif')):
            try:
                pillow_heif = importlib.import_module('pillow_heif')
                pillow_heif.register_heif_opener()
            except (ImportError, ModuleNotFoundError):
                return jsonify({'error': 'HEIC support not available (pillow-heif not installed)'}), 500
        from PIL import ImageOps
        img = Image.open(io.BytesIO(raw))
        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass
        if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
            bg = Image.new('RGB', img.size, (255, 255, 255))
            if img.mode != 'RGBA':
                img = img.convert('RGBA')
            bg.paste(img, mask=img.split()[3])
            img = bg
        else:
            img = img.convert('RGB')
        buf = io.BytesIO()
        img.save(buf, format='PNG', compress_level=1)
        png_data = buf.getvalue()
        cached = cache_dir / f"{activity_id}.png"
        cached.write_bytes(png_data)
        return Response(png_data, mimetype=PNG_MIMETYPE)
    except Exception as e:
        logger.exception(f"Failed to process uploaded image for {activity_id}: {e}")
        return jsonify({'error': f'Failed to process image: {e}'}), 500


@app.route('/api/poster/elevation/<activity_id>', methods=['GET'])
@login_required
def poster_elevation_data(activity_id):
    """Return elevation profile data (distance and altitude arrays) for an activity.

    Checks the local database first.  Only falls back to the Strava API if the
    activity has no streams cached locally (e.g. activity synced before streams
    support was added).

    Args:
        activity_id (str): Activity identifier whose streams to fetch.

    Returns:
        flask.Response: JSON object with ``distance`` and ``altitude`` arrays or
        empty arrays if unavailable.
    """
    try:
        repo = create_repository(config)
        distance_data, altitude_data = repo.get_elevation_streams_for_activity(activity_id)
        if distance_data and altitude_data:
            return jsonify({'distance': distance_data, 'altitude': altitude_data})

        # Not in DB — fall back to Strava (activity pre-dates streams sync)
        from kinetiqo.strava import StravaClient
        client = StravaClient(config)
        streams = client.get_streams(int(activity_id))
        distance_data = streams.get('distance', {}).get('data', [])
        altitude_data = streams.get('altitude', {}).get('data', [])
        return jsonify({'distance': distance_data, 'altitude': altitude_data})
    except Exception as e:
        logger.exception(f"Failed to get elevation data for {activity_id}: {e}")
        return jsonify({'distance': [], 'altitude': []})


@app.route('/api/stats/upload', methods=['POST'])
@login_required
def stats_photo_upload():
    """Upload and store a custom background image for Mega Stats.

    The endpoint accepts common image formats and converts them to PNG.

    Returns:
        Response: PNG bytes of the converted image or a JSON error payload on failure.
    """
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    cache_dir.mkdir(exist_ok=True)

    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    filename = file.filename.lower() if file.filename else ''
    allowed = ('.png', '.jpg', '.jpeg', '.webp', '.heic', '.heif')
    if not any(filename.endswith(ext) for ext in allowed):
        return jsonify({'error': 'Invalid file type. Allowed: PNG, JPG, WEBP, HEIC'}), 400

    try:
        raw = file.read()
        if not raw:
            return jsonify({'error': 'Uploaded file is empty'}), 400
        if filename.endswith(('.heic', '.heif')):
            try:
                pillow_heif = importlib.import_module('pillow_heif')
                pillow_heif.register_heif_opener()
            except (ImportError, ModuleNotFoundError):
                return jsonify({'error': 'HEIC support not available (pillow-heif not installed)'}), 500
        from PIL import ImageOps
        img = Image.open(io.BytesIO(raw))
        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass
        if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
            bg = Image.new('RGB', img.size, (255, 255, 255))
            if img.mode != 'RGBA':
                img = img.convert('RGBA')
            bg.paste(img, mask=img.split()[3])
            img = bg
        else:
            img = img.convert('RGB')
        buf = io.BytesIO()
        img.save(buf, format='PNG', compress_level=1)
        png_data = buf.getvalue()
        cached = cache_dir / "stats_bg.png"
        cached.write_bytes(png_data)
        return Response(png_data, mimetype=PNG_MIMETYPE)
    except Exception as e:
        logger.exception(f"Failed to process uploaded image for Mega Stats: {e}")
        return jsonify({'error': f'Failed to process image: {e}'}), 500


@app.route('/api/stats/image', methods=['GET'])
@login_required
def stats_photo_get():
    """Serve the custom background image for Mega Stats if one exists."""
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    cached = cache_dir / "stats_bg.png"
    if cached.exists():
        return Response(cached.read_bytes(), mimetype=PNG_MIMETYPE)
    return jsonify({'error': 'No background image found'}), 404


@app.route('/api/stats/image/reset', methods=['POST'])
@app.route('/api/stats/image', methods=['DELETE'])
@login_required
def stats_photo_reset():
    """Remove any stored custom background image for Mega Stats."""
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    cached = cache_dir / "stats_bg.png"
    if cached.exists():
        try:
            cached.unlink()
        except Exception as e:
            logger.warning(f"Could not delete cached stats image: {e}")
    return jsonify({'status': 'cleared'})


@app.route('/api/fondo_o_meter/upload', methods=['POST'])
@app.route('/api/fondo-o-meter/upload', methods=['POST'])
@app.route('/api/achievements/upload', methods=['POST'])
@login_required
def fondo_o_meter_photo_upload():
    """Upload and store a custom background image for Fondo-o-meter."""
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    cache_dir.mkdir(exist_ok=True)

    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    filename = file.filename.lower() if file.filename else ''
    allowed = ('.png', '.jpg', '.jpeg', '.webp', '.heic', '.heif')
    if not any(filename.endswith(ext) for ext in allowed):
        return jsonify({'error': 'Invalid file type. Allowed: PNG, JPG, WEBP, HEIC'}), 400

    try:
        raw = file.read()
        if not raw:
            return jsonify({'error': 'Uploaded file is empty'}), 400
        if filename.endswith(('.heic', '.heif')):
            try:
                pillow_heif = importlib.import_module('pillow_heif')
                pillow_heif.register_heif_opener()
            except (ImportError, ModuleNotFoundError):
                return jsonify({'error': 'HEIC support not available (pillow-heif not installed)'}), 500
        from PIL import ImageOps
        img = Image.open(io.BytesIO(raw))
        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass
        if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
            bg = Image.new('RGB', img.size, (255, 255, 255))
            if img.mode != 'RGBA':
                img = img.convert('RGBA')
            bg.paste(img, mask=img.split()[3])
            img = bg
        else:
            img = img.convert('RGB')
        buf = io.BytesIO()
        img.save(buf, format='PNG', compress_level=1)
        png_data = buf.getvalue()
        cached = cache_dir / "fondo_o_meter_bg.png"
        cached.write_bytes(png_data)
        # Also write legacy achievements_bg.png for backwards compat
        (cache_dir / "achievements_bg.png").write_bytes(png_data)
        return Response(png_data, mimetype=PNG_MIMETYPE)
    except Exception as e:
        logger.exception(f"Failed to process uploaded image for Fondo-o-meter: {e}")
        return jsonify({'error': f'Failed to process image: {e}'}), 500


# Backwards compatibility alias
achievements_photo_upload = fondo_o_meter_photo_upload


@app.route('/api/fondo_o_meter/image', methods=['GET'])
@app.route('/api/fondo-o-meter/image', methods=['GET'])
@app.route('/api/achievements/image', methods=['GET'])
@login_required
def fondo_o_meter_photo_get():
    """Serve the custom background image for Fondo-o-meter if one exists."""
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    cached = cache_dir / "fondo_o_meter_bg.png"
    if not cached.exists():
        cached = cache_dir / "achievements_bg.png"
    if cached.exists():
        return Response(cached.read_bytes(), mimetype=PNG_MIMETYPE)
    return jsonify({'error': 'No background image found'}), 404


# Backwards compatibility alias
achievements_photo_get = fondo_o_meter_photo_get


@app.route('/api/fondo_o_meter/image/reset', methods=['POST'])
@app.route('/api/fondo_o_meter/image', methods=['DELETE'])
@app.route('/api/fondo-o-meter/image/reset', methods=['POST'])
@app.route('/api/fondo-o-meter/image', methods=['DELETE'])
@app.route('/api/achievements/image/reset', methods=['POST'])
@app.route('/api/achievements/image', methods=['DELETE'])
@login_required
def fondo_o_meter_photo_reset():
    """Remove any stored custom background image for Fondo-o-meter."""
    cache_dir = pathlib.Path(os.path.dirname(os.path.abspath(__file__))) / 'posters-cache'
    for name in ["fondo_o_meter_bg.png", "achievements_bg.png"]:
        cached = cache_dir / name
        if cached.exists():
            try:
                cached.unlink()
            except Exception as e:
                logger.warning(f"Could not delete cached {name}: {e}")
    return jsonify({'status': 'cleared'})


# Backwards compatibility alias
achievements_photo_reset = fondo_o_meter_photo_reset



@app.route('/api/poster/export/<activity_id>', methods=['POST'])
@login_required
def poster_export(activity_id):
    """Export the activity poster as a pixel-perfect PNG using Playwright.

    The client POSTs the current poster settings as a JSON body.  This
    endpoint launches a headless Chromium, navigates to the poster page
    with those settings pre-loaded into localStorage (so ``renderPoster()``
    picks them up on the first paint), waits for every async element to
    finish rendering, then screenshots the ``#posterContainer`` element and
    streams the PNG bytes back to the browser as a file download.

    Chromium selection
    ------------------
    * In Docker / Production: system Chromium from ``chromium`` apt package,
      configured via ``PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/usr/bin/chromium``
      in the base image.
    * In local development: Playwright's bundled Chromium installed via
      ``playwright install chromium``.
    """
    import json as _json

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.exception('playwright package is not installed')
        return jsonify({'error': 'playwright is not installed on the server. '
                                 'Run: pip install playwright && playwright install chromium'}), 500

    settings_payload = request.get_json(silent=True) or {}
    # Support both legacy payload (settings directly) and new payload
    # { settings: {...}, positions: {...} }
    raw_settings = settings_payload.get('settings', settings_payload)
    positions_payload = settings_payload.get('positions', {}) if isinstance(settings_payload, dict) else {}
    # Merge with server-side defaults to ensure Playwright init script always has
    # the minimal keys the export logic expects (boxVisible, statsVisible, bgType)
    settings_obj = merge_poster_settings(raw_settings if isinstance(raw_settings, dict) else {})
    logger.info(
        f"Poster export request: activity={activity_id}, settings_keys={list(settings_obj.keys()) if isinstance(settings_obj, dict) else 'N/A'}, positions_provided={len(positions_payload) if isinstance(positions_payload, dict) else 0}")

    # ── Determine poster dimensions from settings ─────────────────────────
    poster_width = int(settings_obj.get('posterSize', 1280))
    # Clamp to a sensible range to prevent abuse
    poster_width = max(800, min(poster_width, 2048))

    # Parse the aspect ratio string (e.g. "4/3", "16/9", "1/1) to compute
    # the poster container's rendered height so the viewport is tall enough.
    ratio_str = settings_obj.get('ratio', '4/3')
    try:
        rw, rh = (int(x) for x in ratio_str.split('/'))
        poster_height = int(poster_width * rh / rw)
    except (ValueError, ZeroDivisionError):
        poster_height = int(poster_width * 3 / 4)  # fallback to 4:3

    # Viewport must be large enough for the poster to render at its full
    # requested size.  The page has a 256 px sidebar, a 320 px controls
    # panel, and ~48 px of padding/gaps.  We inject CSS later to force the
    # exact size, but the viewport still needs to be at least as large.
    viewport_width = poster_width + 700  # sidebar + controls + margin
    viewport_height = poster_height + 300  # nav bar + padding

    # ── Determine the URL Playwright should navigate to ──────────────────────
    # Always hit the local address so we bypass any external reverse-proxy
    # TLS termination.  The Flask dev server and gunicorn both bind on 4444;
    # fall back to the port embedded in request.host if different.
    host_header = request.host  # e.g. "localhost:4444" or "kinetiqo.example.com"
    port = host_header.split(':')[1] if ':' in host_header else '4444'
    internal_url = f"http://127.0.0.1:{port}/poster/{activity_id}"

    # ── Replay Flask session cookies so the protected route doesn't redirect ─
    cookies_for_playwright = []
    for name, value in request.cookies.items():
        cookies_for_playwright.append({
            'name': name,
            'value': value,
            'domain': '127.0.0.1',
            'path': '/'
        })

    # ── Resolve Chromium executable ────────────────────────────────────────
    # Try to find system Chromium first, then fall back to Playwright's
    # bundled Chromium.
    chromium_exe = _find_system_chromium()
    if chromium_exe:
        logger.info(f"Poster export will use: {chromium_exe}")
    else:
        logger.info("Poster export will use Playwright's bundled Chromium")

    try:
        with sync_playwright() as p:
            launch_kwargs: dict = {
                'headless': True,
                'args': [
                    '--no-sandbox',
                    '--disable-setuid-sandbox',
                    '--disable-dev-shm-usage',  # avoids /dev/shm exhaustion in Docker
                    '--disable-gpu',
                    '--font-render-hinting=none',  # crisper font rendering
                ],
            }
            if chromium_exe:
                launch_kwargs['executable_path'] = chromium_exe

            browser = p.chromium.launch(**launch_kwargs)

            context = browser.new_context(
                # Viewport sized to fit the poster container at its full
                # configured width plus room for the controls panel.
                viewport={'width': viewport_width, 'height': viewport_height},
                # 1:1 device pixel ratio so the exported PNG matches the
                # exact pixel dimensions chosen by the user (no scaling).
                device_scale_factor=1,
                # Declare support for web fonts loaded from fonts.googleapis.com
                # (the CSP on the page already allows them).
                ignore_https_errors=True,
            )

            # Replay session cookies (Flask-Login auth)
            if cookies_for_playwright:
                context.add_cookies(cookies_for_playwright)

            # Pre-populate localStorage BEFORE the page script runs so that
            # loadSettings() picks up the user's settings and saved positions
            # on the very first renderPoster() call — no need for a second
            # reload or manual injection. Both `settings` and `positions` are
            # optional in the payload; fall back to empty objects when missing.
            # Inject merged settings (server defaults merged with provided settings)
            merged_settings_json = _json.dumps(settings_obj)
            merged_positions_json = _json.dumps(positions_payload if isinstance(positions_payload, dict) else {})
            context.add_init_script(f"""
                (function() {{
                    try {{
                        window.localStorage.setItem('poster_settings_v2', JSON.stringify({merged_settings_json}));
                        window.localStorage.setItem('posterPositions_{activity_id}', JSON.stringify({merged_positions_json}));
                        const posterSettings = {merged_settings_json};
                        if (posterSettings.mapCenter && posterSettings.mapZoom !== undefined) {{
                            window.localStorage.setItem('posterMapView_{activity_id}', JSON.stringify({{
                                lat: posterSettings.mapCenter.lat,
                                lng: posterSettings.mapCenter.lng,
                                zoom: posterSettings.mapZoom
                            }}));
                        }}
                    }} catch(e) {{}}
                }})();
            """)

            page = context.new_page()

            # ── Navigate and wait for the network to settle ───────────────────
            # 'networkidle' fires once there are no in-flight requests for
            # 500 ms — covers the photo, SVG icons, elevation API call, and
            # all CDN assets (Chart.js, Google Fonts, Tailwind).
            page.goto(internal_url, wait_until='networkidle', timeout=30_000)

            # ── Wait for web fonts to be measured ─────────────────────────────
            # document.fonts.ready resolves after the browser has loaded every
            # font used on the page and updated all text layout boxes.
            page.wait_for_function('document.fonts.ready', timeout=10_000)

            # ── Wait for inline SVG icons ──────────────────────────────────────
            # loadInlineSvgs() fetches each icon via XHR and injects the <svg>
            # element into the DOM; check that the stat-icon spans have their
            # <svg> children inlined (distance, elevation, speed, time, cadence).
            # Require >=5 so the poster export waits for the cadence crank icon too.
            page.wait_for_function(
                "(function() {"
                "  var s = JSON.parse(localStorage.getItem('poster_settings_v2') || '{}');"
                "  var vis = s.statsVisible || { distance: true, elevation: true, speed: true, cadence: true, heartrate: true, time: true, avg_power: true, max_power: true };"
                "  var required = Object.keys(vis).filter(function(k){ return !!vis[k]; }).length || 1;"
                "  var found = document.querySelectorAll('.stat-icon svg').length;"
                "  return found >= required;"
                "})()",
                timeout=10_000
            )

            # ── Wait for the elevation Chart.js canvas to be painted ───────────
            # Chart.js renders synchronously once data arrives, but the canvas
            # element gets a non-zero width only after the first paint cycle.
            page.wait_for_function(
                """
(function() {
  var s = JSON.parse(localStorage.getItem('poster_settings_v2') || '{}');
  // If elevation chart disabled, skip waiting.
  // there's nothing to wait for — consider the chart-ready condition satisfied.
  if (s.boxVisible && s.boxVisible.boxElevation === false) return true;
  if (s.statsVisible && s.statsVisible.elevation === false) return true;
  var c = document.getElementById('elevationChart');
  if (!c) return true;
  if (c.width > 0) return true;
  if (typeof Chart !== 'undefined' && Chart.instances && Object.keys(Chart.instances).length > 0) return true;
  try { return (c.getContext && c.getContext('2d')) ? true : false; } catch(e) { return false; }
})()
""",
                timeout=30_000
            )

            # ── Wait for the background photo ─────────────────────────────────
            # The img is hidden (display:none) until onload fires and the JS
            # sets display:block.  If no photo is cached the src returns 404
            # and the element stays hidden — both states are terminal.
            page.wait_for_function(
                "(function() {"
                "  var img = document.getElementById('posterBg');"
                "  if (!img) return true;"
                "  return img.complete;"  # true for both loaded and errored
                "})()",
                timeout=15_000
            )

            # ── Wait for the background map (if map mode selected) ────────────
            page.wait_for_function(
                "(function() {"
                "  var s = JSON.parse(localStorage.getItem('poster_settings_v2') || '{}');"
                "  if (s.bgType !== 'map') return true;"
                "  var mapEl = document.getElementById('posterMap');"
                "  return mapEl && (mapEl.querySelector('.leaflet-tile') !== null || mapEl._fetchedActivityId !== undefined);"
                "})()",
                timeout=15_000
            )

            # Short settle: allow Chart.js entrance animations and any
            # micro-task queues to fully drain before we screenshot.
            page.wait_for_timeout(400)

            # ── Force exact poster dimensions ─────────────────────────────────
            # The page layout (sidebar + flex + controls panel) may constrain
            # the poster container to less than the requested width.  Override
            # all layout constraints so the container renders at pixel-perfect
            # dimensions matching the user's Poster Size × Ratio settings.
            page.evaluate(f"""
                (function() {{
                    var c = document.getElementById('posterContainer');
                    c.style.width    = '{poster_width}px';
                    c.style.maxWidth = '{poster_width}px';
                    c.style.minWidth = '{poster_width}px';
                    c.style.height   = '{poster_height}px';
                    c.style.flex     = 'none';
                    c.style.position = 'relative';
                    c.style.overflow = 'hidden';
                }})();
            """)

            # Let the browser re-layout and Chart.js resize after the
            # dimension override, then wait for a
            #
            page.wait_for_timeout(500)

            # Re-trigger Chart.js resize so the elevation chart fills the
            # new container dimensions.
            page.evaluate("""
                (function() {
                    var canvas = document.getElementById('elevationChart');
                    if (canvas && canvas.__chartjs_instance) {
                        canvas.__chartjs_instance.resize();
                    }
                    // Chart.js 4.x stores the instance on Chart.instances
                    if (typeof Chart !== 'undefined' && Chart.instances) {
                        Object.values(Chart.instances).forEach(function(c) { c.resize(); });
                    }
                })();
            """)
            page.wait_for_timeout(200)

            # ── Ensure drag UI is hidden in the headless page so the resize
            # handles (blue boxes) are not visible in the exported PNG.
            page.evaluate(
                "(function(){ var o = document.getElementById('posterOverlay'); if (o) o.classList.add('hide-drag-ui'); })();")
            page.wait_for_timeout(80)

            # ── Screenshot only the poster container ──────────────────────────
            # element.screenshot() crops to the element's bounding box,
            # ignoring the rest of the page (nav, controls, etc.).
            container = page.locator('#posterContainer')
            png_bytes = container.screenshot()

            context.close()
            browser.close()

        logger.info(
            f"Poster export OK: activity={activity_id}, "
            f"size={len(png_bytes) // 1024} KB"
        )
        return Response(
            png_bytes,
            mimetype=PNG_MIMETYPE,
            headers={
                'Content-Disposition':
                    f'attachment; filename="poster_{activity_id}.png"',
                'Content-Length': str(len(png_bytes)),
            }
        )

    except Exception as e:
        logger.exception(f"Playwright poster export failed for {activity_id}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/stats/export', methods=['POST'])
@login_required
def stats_export():
    """Export the Mega Stats infographic as a pixel-perfect PNG using Playwright.

    The client POSTs the current infographic settings (year, period, group, bg,
    width, height) as a JSON body.  Playwright loads /stats, injects the correct
    settings into the form controls, waits for the calendar to render, then
    repositions the #infographic-wrapper to (0,0) with no scale transform so the
    page screenshot captures exactly width×height pixels of the infographic.
    """
    import json as _json
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.exception('playwright package is not installed')
        return jsonify({'error': 'playwright is not installed on the server. '
                                 'Run: pip install playwright && playwright install chromium'}), 500

    payload = request.get_json(silent=True) or {}
    logger.info(f"Stats export request: {list(payload.keys()) if isinstance(payload, dict) else 'N/A'}")

    year = str(payload.get('year', ''))
    period = str(payload.get('period', 'year'))
    group = str(payload.get('group', 'walking'))
    bg = str(payload.get('bg', '#4a4a4a'))
    width = max(800, min(int(payload.get('width', 1280)), 2048))
    height = max(600, min(int(payload.get('height', 960)), 1600))
    font_size = str(payload.get('fontSize', '24'))
    font_family = str(payload.get('fontFamily', 'Inter'))
    has_image = bool(payload.get('hasImage', False))
    tint = str(payload.get('tint', ''))
    opacity = payload.get('opacity', 40)
    stats_column_width = str(payload.get('statsColumnWidth', '20'))
    export_format = str(payload.get('format', 'png')).lower()

    host_header = request.host
    port = host_header.split(':')[1] if ':' in host_header else '4444'
    internal_url = f"http://127.0.0.1:{port}/stats"

    cookies_for_playwright = [
        {'name': n, 'value': v, 'domain': '127.0.0.1', 'path': '/'}
        for n, v in request.cookies.items()
    ]
    chromium_exe = _find_system_chromium()
    if chromium_exe:
        logger.info(f"Stats export will use: {chromium_exe}")
    else:
        logger.info("Stats export will use Playwright's bundled Chromium")

    try:
        from flask import Response
        with sync_playwright() as p:
            launch_kwargs = {
                'headless': True,
                'args': [
                    '--no-sandbox',
                    '--disable-setuid-sandbox',
                    '--disable-dev-shm-usage',
                    '--disable-gpu',
                    '--font-render-hinting=none',
                ],
            }
            if chromium_exe:
                launch_kwargs['executable_path'] = chromium_exe

            browser = p.chromium.launch(**launch_kwargs)
            # Viewport must be at least as large as the infographic so that the
            # fixed-position element is fully painted by the GPU compositor.
            context = browser.new_context(
                viewport={'width': width, 'height': height},
                device_scale_factor=1,
                ignore_https_errors=True,
            )
            if cookies_for_playwright:
                context.add_cookies(cookies_for_playwright)

            page = context.new_page()
            page.goto(internal_url, wait_until='networkidle', timeout=30_000)
            page.wait_for_function('document.fonts.ready', timeout=10_000)
            page.wait_for_selector('#infographic-wrapper', state='visible', timeout=10_000)

            # ── Step 1: inject the correct settings into the form controls and
            #           trigger a re-fetch so the right year/period/group/bg is shown.
            _json.dumps(font_size)
            js_code = f"""
                (function() {{
                    function setVal(id, val) {{
                        var el = document.getElementById(id);
                        if (el) el.value = val;
                    }}
                    setVal('stats-year',   {_json.dumps(year)});
                    setVal('stats-period', {_json.dumps(period)});
                    setVal('stats-group',  {_json.dumps(group)});
                    setVal('stats-size',   {_json.dumps(str(width))});  // size only affects layout, handled below
                    var bg = document.getElementById('stats-bg');
                    if (bg) bg.value = {_json.dumps(bg)};
                    var ig = document.getElementById('infographic');
                    if (ig) ig.style.backgroundColor = {_json.dumps(bg)};
                    var statsWidthSlider = document.getElementById('stats-column-width');
                    if (statsWidthSlider) {{
                        statsWidthSlider.value = {_json.dumps(stats_column_width)};
                        if (typeof window.applyStatsColumnWidth === 'function') {{
                            window.applyStatsColumnWidth(statsWidthSlider.value);
                        }} else {{
                            statsWidthSlider.dispatchEvent(new Event('input'));
                        }}
                    }}
                    // Set font size slider and update
                    var fontSlider = document.getElementById('stats-title-font-size');
                    if (fontSlider) {{
                        fontSlider.value = {_json.dumps(font_size)};
                        updateStatsFontSize({_json.dumps(font_size)});
                    }}
                    // Set font family
                    var font = {_json.dumps(font_family)};
                    if (font) {{
                        var ig = document.getElementById('infographic');
                        if (ig) ig.style.setProperty('--stats-font-family', '"' + font + '", sans-serif');
                        var fontSel = document.getElementById('stats-font');
                        if (fontSel) fontSel.value = font;
                    }}
                    // Set background image, tint and opacity
                    var hasImage = {_json.dumps(has_image)};
                    var igBg = document.getElementById('ig-bg-image');
                    var igOv = document.getElementById('ig-bg-overlay');
                    var tint = {_json.dumps(tint)};
                    var opacity = {_json.dumps(opacity)};
                    var opVal = Number(opacity);
                    if (isNaN(opVal)) opVal = 40;

                    if (hasImage && igBg) {{
                        igBg.src = '/api/stats/image?t=' + Date.now();
                        igBg.style.display = 'block';
                    }} else if (igBg) {{
                        igBg.style.display = 'none';
                    }}

                    if (igOv) {{
                        if (tint && opVal > 0) {{
                            igOv.style.display = 'block';
                            igOv.style.backgroundColor = tint;
                            igOv.style.opacity = String(opVal / 100.0);
                        }} else if (hasImage && opVal > 0) {{
                            igOv.style.display = 'block';
                            igOv.style.backgroundColor = '#000000';
                            igOv.style.opacity = String(opVal / 100.0);
                        }} else {{
                            igOv.style.display = 'none';
                        }}
                    }}
                    var sel = document.getElementById('stats-year');
                    if (sel) sel.dispatchEvent(new Event('change'));
                }})();
            """
            page.evaluate(js_code)

            # ── Step 2: wait for the calendar to finish rendering.
            #            #ig-body goes from display:none → display:flex when data arrives.
            page.wait_for_function(
                "document.getElementById('ig-body') && "
                "document.getElementById('ig-body').style.display !== 'none'",
                timeout=20_000,
            )
            # Give the calendar dots an extra tick to paint
            page.wait_for_timeout(600)

            if has_image:
                try:
                    page.wait_for_function(
                        "!document.getElementById('ig-bg-image') || "
                        "document.getElementById('ig-bg-image').style.display === 'none' || "
                        "document.getElementById('ig-bg-image').complete",
                        timeout=5_000,
                    )
                except Exception:
                    pass

            # ── Step 3: reset the infographic to exact export dimensions and
            #            detach it from the flex layout so it covers the full
            #            viewport with no CSS transform applied.
            #            We move #infographic-wrapper to the body root and fix it
            #            at (0,0) so page.screenshot() captures exactly W×H px.
            page.evaluate(f"""
                (function() {{
                    try {{
                        var w = document.getElementById('infographic-wrapper');
                        if (!w) return;
                        // Move wrapper to body root to escape any parent clipping/transform
                        document.body.appendChild(w);
                        // Hide every other body child so nothing shows behind the infographic
                        Array.from(document.body.children).forEach(function(el) {{
                            if (el !== w) el.style.visibility = 'hidden';
                        }});
                        document.body.style.cssText = 'margin:0;padding:0;overflow:hidden;background:#000;';
                        // Apply exact pixel size with no transform
                        w.style.cssText = [
                            'display:block',
                            'position:fixed',
                            'top:0', 'left:0',
                            'width:{width}px',
                            'height:{height}px',
                            'transform:none',
                            'transform-origin:top left',
                            'border-radius:0',
                            'box-shadow:none',
                            'overflow:hidden',
                            'z-index:99999',
                            'background-color:' + {_json.dumps(bg)}
                        ].join(';') + ';';
                        // Ensure the infographic div inside fills completely
                        var ig = document.getElementById('infographic');
                        if (ig) {{
                            ig.style.width  = '100%';
                            ig.style.height = '100%';
                        }}
                    }} catch(e) {{ console.error('Stats export prep failed', e); }}
                }})();
            """)
            # Short pause so the browser repaints after the DOM changes
            page.wait_for_timeout(300)

            # ── Step 4: export as PNG or PDF
            if export_format == 'pdf':
                pdf_bytes = page.pdf(
                    width=f'{width}px',
                    height=f'{height}px',
                    print_background=True,
                    margin={'top': '0', 'right': '0', 'bottom': '0', 'left': '0'},
                    page_ranges=None,
                    display_header_footer=False
                )
                context.close()
                browser.close()
                logger.info(f"Stats PDF export OK: {width}x{height}, size={len(pdf_bytes) // 1024} KB")
                return Response(
                    pdf_bytes,
                    mimetype='application/pdf',
                    headers={
                        'Content-Disposition': 'attachment; filename="kinetiqo-megastats.pdf"',
                        'Content-Length': str(len(pdf_bytes)),
                    }
                )
            else:
                png_bytes = page.screenshot(
                    clip={'x': 0, 'y': 0, 'width': width, 'height': height}
                )
                context.close()
                browser.close()
                logger.info(f"Stats PNG export OK: {width}x{height}, size={len(png_bytes) // 1024} KB")
                return Response(
                    png_bytes,
                    mimetype=PNG_MIMETYPE,
                    headers={
                        'Content-Disposition': 'attachment; filename="kinetiqo-megastats.png"',
                        'Content-Length': str(len(png_bytes)),
                    }
                )
    except Exception as e:
        logger.warning(f"Playwright stats export failed: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/fondo_o_meter/export', methods=['POST'])
@app.route('/api/fondo-o-meter/export', methods=['POST'])
@app.route('/api/achievements/export', methods=['POST'])
@login_required
def fondo_o_meter_export():
    """Export the Fondo-o-meter infographic as a pixel-perfect PNG or PDF using Playwright."""
    import json as _json
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.exception('playwright package is not installed')
        return jsonify({'error': 'playwright is not installed on the server. '
                                 'Run: pip install playwright && playwright install chromium'}), 500

    payload = request.get_json(silent=True) or {}
    year = str(payload.get('year', ''))
    group = str(payload.get('group', 'cycling'))
    bg = str(payload.get('bg', '#4a4a4a'))
    width = max(800, min(int(payload.get('width', 1280)), 2048))
    height = max(600, min(int(payload.get('height', 960)), 1600))
    title_font_size = str(payload.get('titleFontSize', '24'))
    font_size = str(payload.get('fontSize', '14'))
    font_family = str(payload.get('fontFamily', 'Inter'))
    has_image = bool(payload.get('hasImage', False))
    tint = str(payload.get('tint', ''))
    opacity = payload.get('opacity', 40)
    arc_color = str(payload.get('arcColor', '#94C03B'))
    arc_width = str(payload.get('arcWidth', '100'))
    arc_size = str(payload.get('arcSize', payload.get('archSize', '100')))
    section_blur = str(payload.get('sectionBlur', '100'))
    vignette = payload.get('vignette', 0)
    crown_type = str(payload.get('crownType', 'kom'))
    logo_color = str(payload.get('logoColor', '#FFFFFF'))
    logo_size = str(payload.get('logoSize', '100'))
    logo_opacity = str(payload.get('logoOpacity', '100'))
    visible_metrics = payload.get('visibleMetrics', payload.get('visibleAchievements', {'fondo': True, 'koms': True, 'prs': True, 'thropies': True}))
    export_format = str(payload.get('format', 'png')).lower()

    host_header = request.host
    port = host_header.split(':')[1] if ':' in host_header else '4444'
    internal_url = f"http://127.0.0.1:{port}/fondo-o-meter"

    cookies_for_playwright = [
        {'name': n, 'value': v, 'domain': '127.0.0.1', 'path': '/'}
        for n, v in request.cookies.items()
    ]
    chromium_exe = _find_system_chromium()

    try:
        from flask import Response
        with sync_playwright() as p:
            launch_kwargs = {
                'headless': True,
                'args': [
                    '--no-sandbox',
                    '--disable-setuid-sandbox',
                    '--disable-dev-shm-usage',
                    '--disable-gpu',
                    '--font-render-hinting=none',
                ],
            }
            if chromium_exe:
                launch_kwargs['executable_path'] = chromium_exe

            browser = p.chromium.launch(**launch_kwargs)
            context = browser.new_context(
                viewport={'width': width, 'height': height},
                device_scale_factor=1,
                ignore_https_errors=True,
            )
            if cookies_for_playwright:
                context.add_cookies(cookies_for_playwright)

            page = context.new_page()
            page.goto(internal_url, wait_until='networkidle', timeout=30_000)
            page.wait_for_function('document.fonts.ready', timeout=10_000)
            page.wait_for_selector('#infographic-wrapper', state='visible', timeout=10_000)

            js_code = f"""
                (function() {{
                    function setVal(id, val) {{
                        var el = document.getElementById(id);
                        if (el) el.value = val;
                    }}
                    setVal('fondo-year',  {_json.dumps(year)});
                    setVal('fondo-group', {_json.dumps(group)});
                    setVal('fondo-size',  {_json.dumps(str(width))});
                    var bgInput = document.getElementById('fondo-bg');
                    if (bgInput) bgInput.value = {_json.dumps(bg)};
                    var w = document.getElementById('infographic-wrapper');
                    if (w) w.style.backgroundColor = {_json.dumps(bg)};
                    var ig = document.getElementById('infographic');
                    if (ig) ig.style.backgroundColor = 'transparent';

                    var titleFontSlider = document.getElementById('fondo-title-font-size');
                    if (titleFontSlider) {{
                        titleFontSlider.value = {_json.dumps(title_font_size)};
                        if (ig) ig.style.setProperty('--fondo-title-font-size', {_json.dumps(title_font_size)} + 'px');
                        var titleFontVal = document.getElementById('fondo-title-font-size-val');
                        if (titleFontVal) titleFontVal.textContent = {_json.dumps(title_font_size)} + 'px';
                    }}
                    var fontSlider = document.getElementById('fondo-font-size');
                    if (fontSlider) {{
                        fontSlider.value = {_json.dumps(font_size)};
                        if (ig) ig.style.setProperty('--fondo-font-size', {_json.dumps(font_size)} + 'px');
                        var fontVal = document.getElementById('fondo-font-size-val');
                        if (fontVal) fontVal.textContent = {_json.dumps(font_size)} + 'px';
                    }}
                    var font = {_json.dumps(font_family)};
                    if (font) {{
                        if (ig) {{
                            ig.style.setProperty('--fondo-font-family', '"' + font + '", sans-serif');
                            ig.style.fontFamily = '"' + font + '", sans-serif';
                        }}
                        var fontSel = document.getElementById('fondo-font');
                        if (fontSel) fontSel.value = font;
                    }}
                    var hasImage = {_json.dumps(has_image)};
                    var igBg = document.getElementById('ig-bg-image');
                    var igOv = document.getElementById('ig-bg-overlay');
                    var tint = {_json.dumps(tint)};
                    var opacity = {_json.dumps(opacity)};
                    var opVal = Number(opacity);
                    if (Number.isNaN(opVal)) opVal = 40;

                    var arcColor = {_json.dumps(arc_color)};
                    var arcColorInput = document.getElementById('fondo-arc-color');
                    if (arcColorInput && arcColor) arcColorInput.value = arcColor;

                    var arcWidth = {_json.dumps(arc_width)};
                    var arcWidthInput = document.getElementById('fondo-arc-width');
                    if (arcWidthInput && arcWidth) {{
                        arcWidthInput.value = arcWidth;
                        var arcWidthVal = document.getElementById('fondo-arc-width-val');
                        if (arcWidthVal) arcWidthVal.textContent = arcWidth + '%';
                    }}

                    var arcSize = {_json.dumps(arc_size)};
                    var arcSizeInput = document.getElementById('fondo-arc-size') || document.getElementById('fondo-arch-size');
                    if (arcSizeInput && arcSize) {{
                        arcSizeInput.value = arcSize;
                        var arcSizeVal = document.getElementById('fondo-arc-size-val') || document.getElementById('fondo-arch-size-val');
                        if (arcSizeVal) arcSizeVal.textContent = arcSize + '%';
                        if (ig) {{
                            var sc = Number(arcSize) / 100.0;
                            if (!Number.isNaN(sc)) ig.style.setProperty('--fondo-arc-text-scale', String(sc));
                        }}
                    }}

                    var sectionBlur = {_json.dumps(section_blur)};
                    var secBlurInput = document.getElementById('fondo-section-blur');
                    if (secBlurInput && sectionBlur) {{
                        secBlurInput.value = sectionBlur;
                        var secBlurVal = document.getElementById('fondo-section-blur-val');
                        if (secBlurVal) secBlurVal.textContent = sectionBlur + '%';
                        if (ig) {{
                            var bPx = (Number(sectionBlur) / 100.0) * 8.0;
                            if (!Number.isNaN(bPx)) ig.style.setProperty('--fondo-section-blur', bPx.toFixed(1) + 'px');
                        }}
                    }}

                    var vig = {_json.dumps(vignette)};
                    var vigVal = Number.parseInt(vig, 10);
                    if (Number.isNaN(vigVal)) vigVal = 0;
                    var vigSlider = document.getElementById('fondo-vignette');
                    if (vigSlider) vigSlider.value = String(vigVal);
                    var vigValSpan = document.getElementById('fondo-vignette-val');
                    if (vigValSpan) vigValSpan.textContent = (vigVal > 0 ? '+' : '') + vigVal + '%';
                    var vigEl = document.getElementById('ig-bg-vignette');
                    if (vigEl) {{
                        if (vigVal > 0) {{
                            var a = (vigVal / 50.0) * 0.85;
                            var ma = (vigVal / 50.0) * 0.35;
                            vigEl.style.display = 'block';
                            vigEl.style.background = 'radial-gradient(ellipse at center, rgba(0, 0, 0, 0) 35%, rgba(0, 0, 0, ' + ma.toFixed(3) + ') 70%, rgba(0, 0, 0, ' + a.toFixed(3) + ') 100%)';
                        }} else if (vigVal < 0) {{
                            var absVal = Math.abs(vigVal);
                            var a = (absVal / 50.0) * 0.8;
                            var ma = (absVal / 50.0) * 0.3;
                            vigEl.style.display = 'block';
                            vigEl.style.background = 'radial-gradient(ellipse at center, rgba(255, 255, 255, 0) 35%, rgba(255, 255, 255, ' + ma.toFixed(3) + ') 70%, rgba(255, 255, 255, ' + a.toFixed(3) + ') 100%)';
                        }} else {{
                            vigEl.style.display = 'none';
                            vigEl.style.background = 'none';
                        }}
                    }}

                    var logoColor = {_json.dumps(logo_color)};
                    var logoColorInput = document.getElementById('fondo-logo-color');
                    if (logoColorInput && logoColor) logoColorInput.value = logoColor;
                    var logoFlood = document.getElementById('logo-flood');
                    if (logoFlood && logoColor) logoFlood.setAttribute('flood-color', logoColor);

                    var logoSize = {_json.dumps(logo_size)};
                    var logoSizeInput = document.getElementById('fondo-logo-size');
                    if (logoSizeInput && logoSize) {{
                        logoSizeInput.value = logoSize;
                        var logoSizeVal = document.getElementById('fondo-logo-size-val');
                        if (logoSizeVal) logoSizeVal.textContent = logoSize + '%';
                        var scale = Number(logoSize) / 100.0;
                        if (ig && !Number.isNaN(scale)) ig.style.setProperty('--fondo-logo-scale', String(scale));
                    }}

                    var logoOpacity = {_json.dumps(logo_opacity)};
                    var logoOpInput = document.getElementById('fondo-logo-opacity');
                    if (logoOpInput && logoOpacity) {{
                        logoOpInput.value = logoOpacity;
                        var logoOpVal = document.getElementById('fondo-logo-opacity-val');
                        if (logoOpVal) logoOpVal.textContent = logoOpacity + '%';
                        var op = Number(logoOpacity) / 100.0;
                        if (ig && !Number.isNaN(op)) ig.style.setProperty('--fondo-logo-opacity', String(op));
                    }}

                    var visMetrics = {_json.dumps(visible_metrics)};
                    if (visMetrics) {{
                        ['fondo', 'koms', 'prs', 'thropies'].forEach(function(key) {{
                            var toggle = document.getElementById('toggle-' + key);
                            var col = document.getElementById('col-' + key);
                            if (toggle && visMetrics[key] !== undefined) {{
                                toggle.checked = visMetrics[key];
                                if (col) col.style.display = visMetrics[key] ? 'flex' : 'none';
                            }}
                        }});
                    }}

                    if (hasImage && igBg) {{
                        igBg.src = '/api/fondo_o_meter/image?t=' + Date.now();
                        igBg.style.display = 'block';
                    }} else if (igBg) {{
                        igBg.style.display = 'none';
                    }}

                    if (igOv) {{
                        if (tint && opVal > 0) {{
                            igOv.style.display = 'block';
                            igOv.style.backgroundColor = tint;
                            igOv.style.opacity = String(opVal / 100.0);
                        }} else if (hasImage && opVal > 0) {{
                            igOv.style.display = 'block';
                            igOv.style.backgroundColor = '#000000';
                            igOv.style.opacity = String(opVal / 100.0);
                        }} else {{
                            igOv.style.display = 'none';
                        }}
                    }}
                    var crownSel = document.getElementById('fondo-crown-type');
                    if (crownSel) {{
                        crownSel.value = {_json.dumps(crown_type)};
                        crownSel.dispatchEvent(new Event('change'));
                    }}
                    var sel = document.getElementById('fondo-year');
                    if (sel) sel.dispatchEvent(new Event('change'));
                }})();
            """
            page.evaluate(js_code)
            page.wait_for_function(
                "document.getElementById('ig-body') && "
                "document.getElementById('ig-body').style.display !== 'none'",
                timeout=20_000,
            )
            page.wait_for_timeout(600)

            if has_image:
                try:
                    page.wait_for_function(
                        "!document.getElementById('ig-bg-image') || "
                        "document.getElementById('ig-bg-image').style.display === 'none' || "
                        "(document.getElementById('ig-bg-image').complete && document.getElementById('ig-bg-image').naturalWidth > 0)",
                        timeout=5_000,
                    )
                except Exception:
                    pass

            page.evaluate(f"""
                (function() {{
                    try {{
                        var w = document.getElementById('infographic-wrapper');
                        if (!w) return;
                        document.body.appendChild(w);
                        Array.from(document.body.children).forEach(function(el) {{
                            if (el !== w) el.style.visibility = 'hidden';
                        }});
                        document.body.style.cssText = 'margin:0;padding:0;overflow:hidden;background:#000;';
                        w.style.cssText = [
                            'display:block',
                            'position:fixed',
                            'top:0', 'left:0',
                            'width:{width}px',
                            'height:{height}px',
                            'transform:none',
                            'transform-origin:top left',
                            'border-radius:0',
                            'box-shadow:none',
                            'overflow:hidden',
                            'margin:0',
                            'box-sizing:border-box',
                            'visibility:visible',
                            'background-color:' + {_json.dumps(bg)}
                        ].join(';') + ';';
                    }} catch(e) {{}}
                }})();
            """)
            page.wait_for_timeout(200)

            if export_format == 'pdf':
                pdf_bytes = page.pdf(
                    width=f"{width}px",
                    height=f"{height}px",
                    print_background=True,
                    margin={'top': '0', 'right': '0', 'bottom': '0', 'left': '0'},
                )
                context.close()
                browser.close()
                return Response(
                    pdf_bytes,
                    mimetype='application/pdf',
                    headers={
                        'Content-Disposition': 'attachment; filename="kinetiqo-fondo-o-meter.pdf"',
                        'Content-Length': str(len(pdf_bytes)),
                    }
                )
            else:
                png_bytes = page.screenshot(
                    clip={'x': 0, 'y': 0, 'width': width, 'height': height},
                    type='png',
                )
                context.close()
                browser.close()
                return Response(
                    png_bytes,
                    mimetype=PNG_MIMETYPE,
                    headers={
                        'Content-Disposition': 'attachment; filename="kinetiqo-fondo-o-meter.png"',
                        'Content-Length': str(len(png_bytes)),
                    }
                )
    except Exception as e:
        logger.warning(f"Playwright fondo-o-meter export failed: {e}")
        return jsonify({'error': str(e)}), 500


# Backwards compatibility alias
achievements_export = fondo_o_meter_export



def _fetch_strava_activity_photo(activity_id: str) -> str | None:
    """Fetch the primary photo URL for a Strava activity (highest resolution).

    Args:
        activity_id (str): Strava activity identifier.

    Returns:
        Optional[str]: URL of the best available photo size or ``None`` when
        no photo is available.
    """
    from kinetiqo.strava import StravaClient
    client = StravaClient(config)
    token = client._get_access_token()
    headers = {"Authorization": f"Bearer {token}"}

    # First try the activity photos endpoint which gives full-size URLs
    try:
        photos_url = f"https://www.strava.com/api/v3/activities/{activity_id}/photos?size=5000"
        r = requests.get(photos_url, headers=headers, timeout=15)
        r.raise_for_status()
        photos_list = r.json()
        if photos_list and len(photos_list) > 0:
            # Get the first (primary) photo
            photo = photos_list[0]
            urls = photo.get('urls', {})
            # size=5000 returns the largest available in the '5000' key
            return urls.get('5000') or urls.get('2048') or urls.get('1800') or urls.get('600') or None
    except Exception:
        pass

    # Fallback: activity detail endpoint
    url = f"https://www.strava.com/api/v3/activities/{activity_id}"
    r = requests.get(url, headers=headers, timeout=15)
    r.raise_for_status()
    data = r.json()
    photos = data.get('photos', {}).get('primary', {})
    if photos:
        urls = photos.get('urls', {})
        return urls.get('600') or urls.get('100') or None
    return None


def _download_and_convert_to_png(url: str) -> bytes | None:
    """Download an image URL and convert to PNG bytes."""
    r = requests.get(url, timeout=15)
    r.raise_for_status()
    img = Image.open(io.BytesIO(r.content))
    img = img.convert('RGB')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


@app.route('/latest-version', methods=['GET'])
async def latest_version():
    """Return an asynchronous message indicating whether a newer release exists.

    This endpoint delegates to :mod:`kinetiqo.version_check` and is safe to
    call from the web UI; the check is cached and non-blocking.
    """
    from kinetiqo.version_check import check_for_new_version
    message = await check_for_new_version()
    return jsonify({'message': message})


# ---------------------------------------------------------------------------
# Sync Options, Provider Connections & Match Review APIs
# ---------------------------------------------------------------------------

def _parse_epoch_or_iso(value) -> Optional[datetime]:
    """Convert a numeric Unix timestamp or ISO-8601 string into an aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip()
    try:
        return datetime.fromtimestamp(float(text), tz=timezone.utc)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _extract_garmin_token_status(garmin_acct: dict, profile_id: int) -> dict:
    """Safely extract non-secret Garmin token expiry metadata for Sync Options."""
    from kinetiqo.garmin.crypto import decrypt_garmin_secret, resolve_garmin_key_material

    now = datetime.now(timezone.utc)
    account_id = garmin_acct.get("id") or "primary"
    updated_dt = garmin_acct.get("updated_at")
    updated_iso = (
        (updated_dt.replace(tzinfo=timezone.utc) if updated_dt.tzinfo is None else updated_dt.astimezone(timezone.utc)).isoformat()
        if isinstance(updated_dt, datetime)
        else (str(updated_dt) if updated_dt else None)
    )
    status: dict = {
        "oauth1_present": False,
        "oauth2_present": False,
        "oauth2_expires_at": None,
        "oauth2_expires_in_seconds": None,
        "oauth2_refresh_expires_at": None,
        "oauth2_refresh_expires_in_seconds": None,
        "personal_api_present": False,
        "personal_api_access_present": False,
        "personal_api_refresh_present": False,
        "personal_api_expires_at": None,
        "personal_api_expires_in_seconds": None,
        "mfa_expires_at": None,
        "mfa_expires_in_seconds": None,
        "updated_at": updated_iso,
    }

    def _decrypt_any(cipher_text: Optional[str]) -> dict:
        if not cipher_text:
            return {}
        key_mat = resolve_garmin_key_material(config)
        for aid in ("primary", account_id):
            try:
                parsed = json_module.loads(
                    decrypt_garmin_secret(
                        str(cipher_text),
                        key_mat,
                        profile_id=profile_id,
                        account_id=aid,
                    )
                )
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                continue
        return {}

    try:
        tok_payload = _decrypt_any(garmin_acct.get("oauth_tokens_enc"))
        oauth1 = tok_payload.get("oauth1_token") if isinstance(tok_payload.get("oauth1_token"), dict) else {}
        oauth2 = tok_payload.get("oauth2_token") if isinstance(tok_payload.get("oauth2_token"), dict) else {}

        status["oauth1_present"] = bool(oauth1.get("oauth_token"))
        status["oauth2_present"] = bool(oauth2.get("access_token"))

        mfa_exp = _parse_epoch_or_iso(oauth1.get("mfa_expiration_timestamp"))
        if mfa_exp is not None:
            status["mfa_expires_at"] = mfa_exp.isoformat()
            status["mfa_expires_in_seconds"] = int((mfa_exp - now).total_seconds())

        o2_exp = _parse_epoch_or_iso(oauth2.get("expires_at"))
        if o2_exp is not None:
            status["oauth2_expires_at"] = o2_exp.isoformat()
            status["oauth2_expires_in_seconds"] = int((o2_exp - now).total_seconds())

        o2_ref_exp = _parse_epoch_or_iso(oauth2.get("refresh_token_expires_at"))
        if o2_ref_exp is not None:
            status["oauth2_refresh_expires_at"] = o2_ref_exp.isoformat()
            status["oauth2_refresh_expires_in_seconds"] = int((o2_ref_exp - now).total_seconds())

        personal_raw = _decrypt_any(garmin_acct.get("personal_api_key_enc"))
        personal = (
            personal_raw.get("personal_api")
            if isinstance(personal_raw.get("personal_api"), dict)
            else personal_raw
        )
        if isinstance(personal, dict) and (personal.get("access_token") or personal.get("refresh_token")):
            status["personal_api_present"] = True
            status["personal_api_access_present"] = bool(personal.get("access_token"))
            status["personal_api_refresh_present"] = bool(personal.get("refresh_token"))
            p_exp = _parse_epoch_or_iso(personal.get("expires_at"))
            if p_exp is not None:
                status["personal_api_expires_at"] = p_exp.isoformat()
                status["personal_api_expires_in_seconds"] = int((p_exp - now).total_seconds())
    except Exception:
        pass
    return status


def _sync_options_payload(repo, profile: Optional[dict], *, has_active_sync: Optional[bool] = None) -> dict:
    from kinetiqo.sync_settings import STRAVA_RISK_POLICY_VERSION, parse_sync_settings

    profile_id = _profile_id(profile) or 1
    strava_configured = bool(
        getattr(config, 'strava_client_id', '')
        and getattr(config, 'strava_client_secret', '')
        and (getattr(config, 'strava_refresh_token', '') or (profile or {}).get('refresh_token'))
    )
    raw_settings = repo.get_sync_settings(profile_id)
    settings = parse_sync_settings(raw_settings, strava_enabled_fallback=strava_configured)

    garmin_acct = repo.get_active_provider_account(profile_id, 'garmin')
    safe_garmin = None
    if isinstance(garmin_acct, dict):
        region = str(garmin_acct.get('personal_api_region') or 'com').strip().lower()
        domain = str(garmin_acct.get('domain') or ('garmin.cn' if region == 'cn' else 'garmin.com'))
        has_personal = bool(garmin_acct.get('personal_api_key_enc'))
        has_connect = bool(garmin_acct.get('oauth_tokens_enc') or garmin_acct.get('password_enc'))
        auth_mode = garmin_acct.get('auth_mode') or (
            'official_personal_api' if has_personal and not has_connect else 'unofficial_connect'
        )
        token_status = _extract_garmin_token_status(garmin_acct, profile_id)
        safe_garmin = {
            'id': garmin_acct.get('id'),
            'auth_mode': auth_mode,
            'external_user_id': garmin_acct.get('external_account_id') or garmin_acct.get('external_user_id'),
            'display_name': garmin_acct.get('display_name'),
            'domain': domain,
            'status': garmin_acct.get('status'),
            'has_personal_api': has_personal,
            'has_unofficial_connect': has_connect,
            'has_password': bool(garmin_acct.get('password_enc')),
            'has_personal_access_token': bool(token_status.get('personal_api_access_present')),
            'has_personal_refresh_token': bool(token_status.get('personal_api_refresh_present')),
            'token_status': token_status,
        }

    agents_cfg = _strava_agents_config(profile) if profile else {'enabled': True, 'agents': []}
    ai_agents_enabled = bool(agents_cfg.get('enabled', True))
    ai_agents_count = len(agents_cfg.get('agents', []))

    return {
        'settings': settings.model_dump(mode='json'),
        'garmin_account': safe_garmin,
        'strava_configured': strava_configured,
        'has_strava_templates': _has_strava_description_templates(),
        'weather_configured': _is_weather_configured(),
        'ai_agents_configured': bool(ai_agents_enabled and ai_agents_count > 0),
        'ai_agents_enabled': ai_agents_enabled,
        'ai_agents_count': ai_agents_count,
        'has_active_sync': _has_active_sync_for_user(repo) if has_active_sync is None else bool(has_active_sync),
        'strava_acknowledged': bool(
            profile and profile.get('strava_sync_acknowledged_version') == STRAVA_RISK_POLICY_VERSION
        ),
        'strava_policy_version': STRAVA_RISK_POLICY_VERSION,
    }


@app.route('/sync-options', methods=['GET'])
@login_required
def sync_options_page():
    """Render the dedicated Sync Options configuration & provider control center."""
    return render_template('sync_options.html', title='Sync Options')


@app.route('/api/sync-options', methods=['GET', 'PUT'])
@login_required
def sync_options_api():
    """Read or update validated synchronization settings."""
    from kinetiqo.profile_sync import ensure_default_profile
    from kinetiqo.sync_settings import (
        STRAVA_RISK_POLICY_VERSION,
        SyncSettings,
        serialize_sync_settings,
    )

    repo = get_db()
    profile = repo.get_profile() or ensure_default_profile(config, repo)
    profile_id = _profile_id(profile) or 1

    if request.method == 'GET':
        return jsonify(_sync_options_payload(repo, profile))

    data = request.get_json(silent=True) or {}
    raw_settings = data.get('settings') if isinstance(data.get('settings'), dict) else data
    try:
        validated = SyncSettings.model_validate(raw_settings)
    except Exception as exc:
        return jsonify({'error': f'Invalid sync settings: {exc}', 'field': 'settings'}), 422

    if validated.providers.strava.enabled:
        already_ack = bool(
            profile and profile.get('strava_sync_acknowledged_version') == STRAVA_RISK_POLICY_VERSION
        )
        ack_requested = bool(data.get('acknowledge_strava_terms'))
        if not already_ack and not ack_requested:
            return jsonify({
                'error': 'Acknowledge the Strava API policy-risk notice before enabling Strava sync.',
                'field': 'strava_acknowledged',
            }), 422
        if ack_requested and not already_ack:
            repo.record_strava_sync_acknowledgement(profile_id, STRAVA_RISK_POLICY_VERSION)

    active_sync_before_save = _has_active_sync_for_user(repo)
    repo.save_sync_settings(profile_id, serialize_sync_settings(validated))
    updated_profile = repo.get_profile() or profile
    return jsonify(_sync_options_payload(repo, updated_profile, has_active_sync=active_sync_before_save))


@app.route('/api/sync-options/order', methods=['PUT'])
@login_required
def sync_options_order_api():
    """Update only sync_order in profile.sync_settings_json."""
    from kinetiqo.profile_sync import ensure_default_profile
    from kinetiqo.sync_settings import (
        SyncSettings,
        parse_sync_settings,
        serialize_sync_settings,
    )

    repo = get_db()
    profile = repo.get_profile() or ensure_default_profile(config, repo)
    profile_id = _profile_id(profile) or 1
    strava_configured = bool(
        getattr(config, 'strava_client_id', '')
        and getattr(config, 'strava_client_secret', '')
        and (getattr(config, 'strava_refresh_token', '') or (profile or {}).get('refresh_token'))
    )
    current = parse_sync_settings(
        repo.get_sync_settings(profile_id),
        strava_enabled_fallback=strava_configured,
    )
    data = request.get_json(silent=True) or {}
    if 'sync_order' not in data:
        return jsonify({'error': 'sync_order is required.', 'field': 'sync_order'}), 422
    merged = current.model_dump(mode='json')
    merged['sync_order'] = data.get('sync_order')
    try:
        validated = SyncSettings.model_validate(merged)
    except Exception as exc:
        return jsonify({'error': f'Invalid sync order: {exc}', 'field': 'sync_order'}), 422
    active_sync_before_save = _has_active_sync_for_user(repo)
    repo.save_sync_settings(profile_id, serialize_sync_settings(validated))
    updated_profile = repo.get_profile() or profile
    return jsonify(_sync_options_payload(repo, updated_profile, has_active_sync=active_sync_before_save))


@app.route('/api/sync-options/step-options', methods=['PUT'])
@login_required
def sync_options_step_options_api():
    """Update per-step workflow flags in profile.sync_settings_json (read-only during active sync)."""
    from kinetiqo.profile_sync import ensure_default_profile
    from kinetiqo.sync_settings import (
        SyncSettings,
        parse_sync_settings,
        serialize_sync_settings,
    )

    repo = get_db()
    if _has_active_sync_for_user(repo):
        return jsonify({
            'error': 'Workflow step options are read-only while a sync is running.',
            'field': 'step_options',
        }), 409

    profile = repo.get_profile() or ensure_default_profile(config, repo)
    profile_id = _profile_id(profile) or 1
    strava_configured = bool(
        getattr(config, 'strava_client_id', '')
        and getattr(config, 'strava_client_secret', '')
        and (getattr(config, 'strava_refresh_token', '') or (profile or {}).get('refresh_token'))
    )
    current = parse_sync_settings(
        repo.get_sync_settings(profile_id),
        strava_enabled_fallback=strava_configured,
    )
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid step_options payload.', 'field': 'step_options'}), 422

    merged = current.model_dump(mode='json')
    step_opts = dict(merged.get('step_options') or {})
    weather_opts = dict(step_opts.get('add_weather_info') or {})
    agent_opts = dict(step_opts.get('run_agent') or {})

    raw_weather = data.get('add_weather_info') if isinstance(data.get('add_weather_info'), dict) else {}
    raw_agent = data.get('run_agent') if isinstance(data.get('run_agent'), dict) else {}

    for key in ('skip_on_full_sync', 'resync_weather'):
        if key in raw_weather:
            weather_opts[key] = bool(raw_weather[key])
        elif key in data:
            weather_opts[key] = bool(data[key])

    if 'retrigger_ai_agents' in raw_agent:
        agent_opts['retrigger_ai_agents'] = bool(raw_agent['retrigger_ai_agents'])
    elif 'retrigger_ai_agents' in data:
        agent_opts['retrigger_ai_agents'] = bool(data['retrigger_ai_agents'])

    step_opts['add_weather_info'] = weather_opts
    step_opts['run_agent'] = agent_opts
    merged['step_options'] = step_opts

    raw_step_enabled = data.get('step_enabled')
    if isinstance(raw_step_enabled, dict):
        cur_enabled = dict(merged.get('step_enabled') or {})
        for k, v in raw_step_enabled.items():
            cur_enabled[str(k)] = bool(v)
        merged['step_enabled'] = cur_enabled

    try:
        validated = SyncSettings.model_validate(merged)
    except Exception as exc:
        return jsonify({'error': f'Invalid step options: {exc}', 'field': 'step_options'}), 422

    active_sync_before_save = _has_active_sync_for_user(repo)
    repo.save_sync_settings(profile_id, serialize_sync_settings(validated))
    updated_profile = repo.get_profile() or profile
    return jsonify(_sync_options_payload(repo, updated_profile, has_active_sync=active_sync_before_save))


@app.route('/api/sync-options/reset', methods=['POST'])
@login_required
def reset_sync_options_api():
    """Reset synchronization settings back to safe defaults."""
    from kinetiqo.profile_sync import ensure_default_profile
    from kinetiqo.sync_settings import default_sync_settings, serialize_sync_settings

    repo = get_db()
    profile = repo.get_profile() or ensure_default_profile(config, repo)
    profile_id = _profile_id(profile) or 1
    strava_configured = bool(getattr(config, 'strava_client_id', '') and getattr(config, 'strava_refresh_token', ''))
    defaults = default_sync_settings(strava_enabled=strava_configured)
    repo.save_sync_settings(profile_id, serialize_sync_settings(defaults))
    return jsonify(_sync_options_payload(repo, profile))


@app.route('/api/providers/garmin/connect/login', methods=['POST'])
@login_required
def garmin_connect_login_api():
    """Authenticate Garmin Connect credentials and store AES-256-GCM encrypted session tokens."""
    from kinetiqo.garmin.crypto import encrypt_garmin_secret, redact_secrets, resolve_garmin_key_material
    from kinetiqo.garmin.unofficial_connect import GarminUnofficialClient
    from kinetiqo.profile_sync import ensure_default_profile

    data = request.get_json(silent=True) or {}
    email = str(data.get('email') or '').strip()
    password = str(data.get('password') or '')
    use_stored_pw = bool(data.get('use_stored_password'))
    domain = 'garmin.cn' if str(data.get('domain') or '').strip().lower() == 'garmin.cn' else 'garmin.com'
    confirm_switch = bool(data.get('confirm_account_switch'))

    repo = get_db()
    profile = repo.get_profile() or ensure_default_profile(config, repo)
    profile_id = _profile_id(profile) or 1

    if not password and use_stored_pw:
        from kinetiqo.garmin.crypto import decrypt_garmin_secret

        existing_acct = repo.get_active_provider_account(profile_id, 'garmin')
        if isinstance(existing_acct, dict) and existing_acct.get('password_enc'):
            key_mat = resolve_garmin_key_material(config)
            for aid in ('primary', existing_acct.get('id') or 'primary'):
                try:
                    password = decrypt_garmin_secret(
                        str(existing_acct['password_enc']),
                        key_mat,
                        profile_id=profile_id,
                        account_id=aid,
                    )
                    break
                except Exception:
                    continue

    if not email or not password:
        return jsonify({'error': 'Garmin email and password are required.', 'field': 'email'}), 422

    try:
        client = GarminUnofficialClient(domain=domain)
        auth_res = client.login(email, password)
        if auth_res.requires_mfa:
            mfa_state = dict(auth_res.mfa_state or {})
            try:
                key_mat = resolve_garmin_key_material(config)
                mfa_state['username_enc'] = encrypt_garmin_secret(
                    email,
                    key_mat,
                    profile_id=profile_id,
                    account_id='primary',
                )
                mfa_state['password_enc'] = encrypt_garmin_secret(
                    password,
                    key_mat,
                    profile_id=profile_id,
                    account_id='primary',
                )
            except Exception:
                pass
            return jsonify({'requires_mfa': True, 'mfa_state': mfa_state}), 202

        existing = repo.get_active_provider_account(profile_id, 'garmin')
        existing_ext_id = (
            existing.get('external_account_id') or existing.get('external_user_id')
            if isinstance(existing, dict)
            else None
        )
        if existing_ext_id and auth_res.user_id and str(existing_ext_id) != str(auth_res.user_id):
            if not confirm_switch:
                return jsonify({
                    'requires_confirmation': True,
                    'error': 'Connecting a different Garmin account archives prior credentials.',
                }), 409
            if existing.get('id') is not None:
                repo.archive_provider_account(profile_id, int(existing['id']))

        key_mat = resolve_garmin_key_material(config)
        user_enc = encrypt_garmin_secret(email, key_mat, profile_id=profile_id, account_id='primary')
        pw_enc = encrypt_garmin_secret(password, key_mat, profile_id=profile_id, account_id='primary')
        tok_enc = encrypt_garmin_secret(
            json_module.dumps(auth_res.tokens),
            key_mat,
            profile_id=profile_id,
            account_id='primary',
        )
        repo.upsert_provider_account(
            profile_id=profile_id,
            provider='garmin',
            external_account_id=auth_res.user_id,
            display_name=auth_res.display_name or None,
            personal_api_region='cn' if domain == 'garmin.cn' else 'com',
            status='connected',
            username_enc=user_enc,
            password_enc=pw_enc,
            oauth_tokens_enc=tok_enc,
        )
        return jsonify({'connected': True, 'user_id': auth_res.user_id, 'display_name': auth_res.display_name})
    except Exception as exc:
        return jsonify({'error': redact_secrets(str(exc), (password,))}), 401


@app.route('/api/providers/garmin/connect/mfa', methods=['POST'])
@login_required
def garmin_connect_mfa_api():
    """Verify Garmin Connect MFA code and persist encrypted tokens."""
    from kinetiqo.garmin.crypto import encrypt_garmin_secret, redact_secrets, resolve_garmin_key_material
    from kinetiqo.garmin.unofficial_connect import GarminUnofficialClient
    from kinetiqo.profile_sync import ensure_default_profile

    data = request.get_json(silent=True) or {}
    mfa_code = str(data.get('mfa_code') or '').strip()
    mfa_state = data.get('mfa_state') or {}
    if not mfa_code:
        return jsonify({'error': 'MFA verification code is required.', 'field': 'mfa_code'}), 422

    domain = 'garmin.cn' if str(mfa_state.get('domain') or '').strip().lower() == 'garmin.cn' else 'garmin.com'
    repo = get_db()
    profile = repo.get_profile() or ensure_default_profile(config, repo)
    profile_id = _profile_id(profile) or 1

    try:
        client = GarminUnofficialClient(domain=domain)
        auth_res = client.submit_mfa(mfa_code, mfa_state)
        key_mat = resolve_garmin_key_material(config)
        tok_enc = encrypt_garmin_secret(
            json_module.dumps(auth_res.tokens),
            key_mat,
            profile_id=profile_id,
            account_id='primary',
        )
        username_enc = mfa_state.get('username_enc') if isinstance(mfa_state, dict) else None
        password_enc = (
            (mfa_state.get('password_enc') or mfa_state.get('credentials_enc'))
            if isinstance(mfa_state, dict)
            else None
        )
        repo.upsert_provider_account(
            profile_id=profile_id,
            provider='garmin',
            external_account_id=auth_res.user_id,
            display_name=auth_res.display_name or None,
            personal_api_region='cn' if domain == 'garmin.cn' else 'com',
            status='connected',
            username_enc=username_enc,
            password_enc=password_enc,
            oauth_tokens_enc=tok_enc,
        )
        logger.info("Garmin Connect MFA connected for profile=%s domain=%s user=%r.", profile_id, domain, auth_res.user_id)
        return jsonify({'connected': True, 'user_id': auth_res.user_id, 'display_name': auth_res.display_name})
    except Exception as exc:
        safe_err = redact_secrets(str(exc), (mfa_code,))
        logger.warning("Garmin Connect MFA failed for profile=%s domain=%s: %s", profile_id, domain, safe_err)
        return jsonify({'error': safe_err}), 401


@app.route('/api/providers/garmin/personal-api', methods=['POST', 'DELETE'])
@login_required
def garmin_personal_api_save():
    """Save or clear encrypted Garmin Official Personal API OAuth2 credentials."""
    from kinetiqo.garmin.crypto import decrypt_garmin_secret, encrypt_garmin_secret, resolve_garmin_key_material
    from kinetiqo.profile_sync import ensure_default_profile

    repo = get_db()
    profile = repo.get_profile() or ensure_default_profile(config, repo)
    profile_id = _profile_id(profile) or 1

    data = request.get_json(silent=True) or {}
    if request.method == 'DELETE' or bool(data.get('clear')):
        repo.disconnect_provider_account(profile_id, 'garmin', mode='personal_api')
        return jsonify({'connected': False, 'cleared': True})

    access_token = str(data.get('access_token') or '').strip()
    refresh_token = str(data.get('refresh_token') or '').strip()
    keep_access = bool(data.get('keep_existing_access'))
    keep_refresh = bool(data.get('keep_existing_refresh'))
    domain = 'garmin.cn' if str(data.get('domain') or '').strip().lower() == 'garmin.cn' else 'garmin.com'

    key_mat = resolve_garmin_key_material(config)

    if keep_access or keep_refresh:
        existing_acct = repo.get_active_provider_account(profile_id, 'garmin')
        if isinstance(existing_acct, dict) and existing_acct.get('personal_api_key_enc'):
            for aid in ('primary', existing_acct.get('id') or 'primary'):
                try:
                    raw = json_module.loads(
                        decrypt_garmin_secret(
                            str(existing_acct['personal_api_key_enc']),
                            key_mat,
                            profile_id=profile_id,
                            account_id=aid,
                        )
                    )
                    stored_p = raw.get('personal_api') if isinstance(raw.get('personal_api'), dict) else raw
                    if isinstance(stored_p, dict):
                        if keep_access and not access_token:
                            access_token = str(stored_p.get('access_token') or '')
                        if keep_refresh and not refresh_token:
                            refresh_token = str(stored_p.get('refresh_token') or '')
                    break
                except Exception:
                    continue

    if not access_token:
        return jsonify({'error': 'Personal API access token is required.', 'field': 'access_token'}), 422

    tok_enc = encrypt_garmin_secret(
        json_module.dumps({'personal_api': {'access_token': access_token, 'refresh_token': refresh_token}}),
        key_mat,
        profile_id=profile_id,
        account_id='primary',
    )
    repo.upsert_provider_account(
        profile_id=profile_id,
        provider='garmin',
        personal_api_region='cn' if domain == 'garmin.cn' else 'com',
        status='connected',
        personal_api_key_enc=tok_enc,
    )
    return jsonify({'connected': True})


@app.route('/api/providers/garmin/test', methods=['POST'])
@login_required
def garmin_test_connection_api():
    """Verify live Garmin connectivity for the active profile."""
    from kinetiqo.multi_sync import build_garmin_adapter_from_account
    from kinetiqo.profile_sync import ensure_default_profile
    from kinetiqo.sync_settings import parse_sync_settings

    repo = get_db()
    profile = repo.get_profile() or ensure_default_profile(config, repo)
    profile_id = _profile_id(profile) or 1
    acct = repo.get_active_provider_account(profile_id, 'garmin')
    if not acct:
        return jsonify({'connected': False, 'error': 'No Garmin account connected.'}), 404
    settings = parse_sync_settings(repo.get_sync_settings(profile_id))
    adapter = build_garmin_adapter_from_account(config, repo, acct, settings, profile_id=profile_id)
    if adapter is None:
        return jsonify({'connected': False, 'error': 'Garmin credentials are not usable.'}), 400
    try:
        info = adapter.verify_connection()
        return jsonify(info)
    except Exception as exc:
        return jsonify({'connected': False, 'error': str(exc)}), 502


@app.route('/api/providers/garmin/disconnect', methods=['POST'])
@login_required
def garmin_disconnect_api():
    """Disconnect Garmin credentials, clear GARMINTOKENS workspace, and preserve local history."""
    from kinetiqo.garmin.mcp_bridge import wipe_garmintokens_dir
    from kinetiqo.profile_sync import ensure_default_profile

    repo = get_db()
    profile = repo.get_profile() or ensure_default_profile(config, repo)
    profile_id = _profile_id(profile) or 1
    repo.disconnect_provider_account(profile_id, 'garmin')
    wipe_garmintokens_dir()
    return jsonify({'disconnected': True})


@app.route('/api/sync/match-review', methods=['GET'])
@login_required
def sync_match_review_list_api():
    """List pending ambiguous cross-provider activity matches."""
    repo = get_db()
    profile = repo.get_profile()
    pid = _profile_id(profile) or 1
    items = repo.list_match_review_queue(pid, status='pending')
    return jsonify({'items': items})


@app.route('/api/sync/match-review/<int:item_id>/resolve', methods=['POST'])
@login_required
def sync_match_review_resolve_api(item_id: int):
    """Resolve an ambiguous match review item (confirm_link or reject/keep separate)."""
    data = request.get_json(silent=True) or {}
    action = str(data.get('action') or 'reject').strip().lower()
    if action not in ('confirm_link', 'reject'):
        return jsonify({'error': 'Action must be confirm_link or reject.'}), 422

    repo = get_db()
    profile = repo.get_profile()
    pid = _profile_id(profile) or 1
    status_val = 'confirmed' if action == 'confirm_link' else 'rejected'
    repo.resolve_match_review_item(item_id, pid, status_val, data.get('matched_activity_id'))
    return jsonify({'resolved': True, 'status': status_val})


@app.route('/api/sync/failed-uploads', methods=['GET'])
@login_required
def sync_failed_uploads_list_api():
    """List local activities whose Kinetiqo -> Garmin upload failed."""
    repo = get_db()
    profile = repo.get_profile()
    pid = _profile_id(profile) or 1
    return jsonify({'items': repo.list_failed_garmin_uploads(pid)})


@app.route('/api/sync/failed-uploads/<int:activity_id>/retry', methods=['POST'])
@login_required
def sync_failed_upload_retry_api(activity_id: int):
    """Clear failed retry counter so the next outbound sync re-attempts upload."""
    repo = get_db()
    profile = repo.get_profile()
    pid = _profile_id(profile) or 1
    acct = repo.get_active_provider_account(pid, 'garmin')
    acc_id = int(acct['id']) if isinstance(acct, dict) and acct.get('id') is not None else 0
    repo.upsert_provider_activity_association(
        profile_id=pid,
        provider_account_id=acc_id,
        provider='garmin',
        external_activity_id=f'pending:{activity_id}',
        activity_id=activity_id,
        sync_status='pending',
        retry_count=0,
        last_error=None,
    )
    return jsonify({'queued': True, 'activity_id': activity_id})


# Context processor to inject version into all templates
@app.context_processor
def inject_version():
    version = "dev"
    try:
        # Look for version.txt in the package root or project root
        base_dir = os.path.dirname(os.path.abspath(__file__))
        # Check current dir (kinetiqo/web/) -> ../../version.txt
        version_path = os.path.join(os.path.dirname(os.path.dirname(base_dir)), "version.txt")

        if os.path.exists(version_path):
            with open(version_path, "r") as vf:
                version = vf.read().strip()
    except Exception:
        pass

    def _versioned(url: str) -> str:
        """Append ?v=<version> cache-buster to local /static/ URLs."""
        if url.startswith('/static/'):
            return f"{url}?v={version}"
        return url

    return {
        'app_version': version,
        'current_year': datetime.now().year,
        'google_fonts': GOOGLE_FONTS,
        'base_google_fonts_url': _versioned(_BASE_FONTS_URL),
        'login_google_fonts_url': _versioned(LOGIN_GOOGLE_FONTS_URL),
        'poster_google_fonts_url': _versioned(_POSTER_FONTS_URL),
        'poster_google_fonts': get_google_fonts(*POSTER_GOOGLE_FONT_NAMES),
    }


@app.context_processor
def inject_strava_rate_limit():
    from kinetiqo.strava import get_active_rate_limit_warning
    return {'strava_rate_limit_warning': get_active_rate_limit_warning()}


def run_app():
    """Run the Flask development server (for local testing only)."""
    app.run(debug=True, port=4444, host='0.0.0.0')


if __name__ == '__main__':
    run_app()
