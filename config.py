"""
Application configuration.

PantryStock — inventory tracking for small food pantries.
Copyright (C) 2026 The Starving Martian.
Licensed under the GNU AGPL v3.0 only. See the LICENSE file.

All settings live here so deployment can override them via environment variables
without touching code. The defaults are sane for local development; production
overrides come from the environment. (There is no .env support — see DEPLOYING.md;
set these in the cPanel "Python App" environment or your systemd unit instead.)

Two settings have no safe default and the app refuses to serve without them:
SECRET_KEY, and PINs that are not the ones published in this repository. See
security.py for what is enforced and how to get out of a lockout.
"""

import os
import secrets

# --- Flask core ---

# SECRET_KEY signs session cookies. In production this MUST be a stable,
# unpredictable value set via the environment variable. If it changes between
# restarts every volunteer gets logged out — and on shared hosting, where
# several Passenger workers each import this module, a generated key differs
# per worker, so volunteers get logged out unpredictably mid-shift.
SECRET_KEY = os.environ.get("SECRET_KEY", secrets.token_hex(32))

# Whether the key above was generated rather than supplied. Recorded at import
# because the generated value is indistinguishable from a real one afterwards.
# security.py turns this into a refusal to serve outside development.
SECRET_KEY_IS_GENERATED = "SECRET_KEY" not in os.environ

# --- Database ---

# Path to the SQLite file. Relative paths resolve from the app's working
# directory, which on shared hosting is usually the app root. The data layer
# checks that this directory is writable on startup.
DATABASE_PATH = os.environ.get("DATABASE_PATH", "pantry.db")

# --- Session / security ---

# How long (seconds) a volunteer stays logged in after entering the PIN.
# 8 hours covers a full pantry day without forcing re-auth mid-shift.
SESSION_LIFETIME_SECONDS = int(os.environ.get("SESSION_LIFETIME_SECONDS", "28800"))

# Cookies are Secure + HttpOnly + SameSite=Lax. Secure means they only
# travel over HTTPS, which is mandatory for camera access anyway.
# Set SESSION_COOKIE_SECURE=0 for local HTTP-only development.
SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "1") != "0"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"

# --- Rate limiting (PIN brute-force protection) ---

# After this many failed PIN attempts from one IP, lock that IP out for
# LOCKOUT_DURATION_SECONDS. At 5 attempts / 15 minutes, a brute-forcer
# needs ~21 days to try 10,000 PINs — plenty of time to notice in logs.
MAX_PIN_ATTEMPTS = int(os.environ.get("MAX_PIN_ATTEMPTS", "5"))
LOCKOUT_DURATION_SECONDS = int(os.environ.get("LOCKOUT_DURATION_SECONDS", "900"))

# --- Default PINs ---

# These are only used on first-run to seed the database. After that, PINs
# are managed through the admin interface.
DEFAULT_VOLUNTEER_PIN = os.environ.get("DEFAULT_VOLUNTEER_PIN", "1234")
DEFAULT_ADMIN_PIN = os.environ.get("DEFAULT_ADMIN_PIN", "9999")

# The values published in this repository. Because they are published, they are
# not secrets for anybody: a deployment still answering to the admin PIN below
# is one guess away from a one-click download of the entire database, PIN hashes
# included. security.py refuses to serve while either is live, so these literals
# must stay in sync with the defaults above.
PUBLISHED_DEFAULT_PINS = {
    "volunteer": "1234",
    "admin": "9999",
}

# --- Startup security enforcement (see security.py) ---

# Development mode: allows a generated SECRET_KEY and the published default
# PINs, because neither matters on localhost. run-dev.bat sets this. Never set
# it on a server that is reachable from the internet.
DEV_MODE = os.environ.get("PANTRYSTOCK_DEV", "0") == "1"

# Escape hatch for an existing deployment that is already running on a default
# PIN and would otherwise be locked out of the admin page it needs in order to
# change that PIN. Set it, log in, change the PIN, then remove it. While it is
# set, every page carries a warning banner.
ALLOW_INSECURE_DEFAULTS = os.environ.get("ALLOW_INSECURE_DEFAULTS", "0") == "1"

# --- Source code offer (AGPL section 13) ---

# PantryStock is AGPL-3.0-only, so everyone who uses it over a network is
# entitled to its source. The footer link rendered from this value is how that
# offer is made, which means an unmodified deployment complies automatically.
#
# IF YOU MODIFY PANTRYSTOCK AND RUN IT FOR OTHERS, point this at your own
# repository or at a download of your modified source. Leaving it pointed at
# upstream while running changed code does not satisfy section 13.
SOURCE_URL = os.environ.get(
    "SOURCE_URL", "https://github.com/EpicSalvation/PantryStock"
)

# --- Open Food Facts ---

# Base URL for the product lookup API. No API key needed — it's a free,
# community-maintained database. We hit it on new barcode scans to try
# auto-filling the product name so volunteers don't have to type it.
OFF_API_URL = "https://world.openfoodfacts.org/api/v0/product/{barcode}.json"

# Timeout for the external API call in seconds. Volunteers are standing in
# a pantry scanning items — if the lookup is slow, skip it and let them type.
OFF_API_TIMEOUT = int(os.environ.get("OFF_API_TIMEOUT", "5"))

# Open Food Facts blocks requests with a generic/unidentified User-Agent
# (returns 403). Their API policy requires each app to identify itself with
# a descriptive UA, ideally including a contact. Override via env in prod.
OFF_USER_AGENT = os.environ.get(
    "OFF_USER_AGENT", "PantryStock/1.0 (food pantry inventory app)"
)

# How many recent log lines to keep in memory for the admin Logs page. Older
# lines are dropped as new ones arrive. Kept in memory only (see app.py).
LOG_BUFFER_SIZE = int(os.environ.get("LOG_BUFFER_SIZE", "500"))

# --- Reports ---

# How far back (days) the shopping list looks when computing how fast each
# category moves. Longer windows smooth out unusual pantry days; shorter ones
# react faster to demand shifts.
VELOCITY_WINDOW_DAYS = int(os.environ.get("VELOCITY_WINDOW_DAYS", "90"))

# Default "expiring soon" horizon (days) for the dashboard tile and the
# expiration report's initial view.
EXPIRING_SOON_DAYS = int(os.environ.get("EXPIRING_SOON_DAYS", "30"))

# Display name used on printable reports and the bulletin-board poster.
PANTRY_DISPLAY_NAME = os.environ.get("PANTRY_DISPLAY_NAME", "Our Food Pantry")
