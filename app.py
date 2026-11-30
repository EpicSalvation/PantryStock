"""
Food Pantry Inventory Tracker — main application.

PantryStock — inventory tracking for small food pantries.
Copyright (C) 2026 The Starving Martian.

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU Affero General Public License, version 3, as published by
the Free Software Foundation. This program is distributed WITHOUT ANY WARRANTY;
without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the LICENSE file for the full license text.

If you modify PantryStock and run it for other people over a network, section
13 of that license requires you to offer them your modified source. Point the
SOURCE_URL setting at it; the footer link does the rest.

This is a Flask app for tracking pantry inventory using smartphone barcode
scanning. It's designed for a small team of volunteers accessing the app
from their phones over the internet.

Architecture decisions:
- Flask over FastAPI because the entire frontend is server-rendered HTML
  (no SPA, no async needed), and Flask's session/cookie handling is mature.
- No ORM — raw SQL in database.py keeps the data layer transparent and
  makes the Postgres migration path obvious (swap SQL dialect, done).
- Templates use Jinja2 with no frontend framework. The only JS-heavy page
  is the barcode scanner, which uses the html5-qrcode library.
"""

import csv
import io
import logging
import os
import time
import zipfile
import requests
from collections import deque
from functools import wraps
from datetime import datetime, timedelta, date

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, jsonify, Response, make_response
)

import config
import database
import security

# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

app = Flask(__name__)
app.secret_key = config.SECRET_KEY

# Session cookie configuration — these settings ensure cookies are only
# sent over HTTPS (Secure), can't be read by JavaScript (HttpOnly), and
# aren't sent on cross-site requests (SameSite=Lax). This is the minimum
# for a public-facing app that gates access with session cookies.
app.config["SESSION_COOKIE_SECURE"] = config.SESSION_COOKIE_SECURE
app.config["SESSION_COOKIE_HTTPONLY"] = config.SESSION_COOKIE_HTTPONLY
app.config["SESSION_COOKIE_SAMESITE"] = config.SESSION_COOKIE_SAMESITE
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(
    seconds=config.SESSION_LIFETIME_SECONDS
)


# ---------------------------------------------------------------------------
# In-memory log buffer for the admin Logs page
# ---------------------------------------------------------------------------

class RingBufferLogHandler(logging.Handler):
    """
    Keeps the most recent log records in memory so the admin Logs page can
    display them without shelling into the server.

    This is intentionally in-memory only: logs reset when the process
    restarts, and they are NOT shared across multiple worker processes. For a
    single-process pantry app that's an acceptable trade-off for zero setup
    (no log file path, no disk growth, no rotation). If this ever runs under
    multiple Gunicorn workers, switch to a shared file/handler instead.
    """

    def __init__(self, capacity):
        super().__init__()
        self.records = deque(maxlen=capacity)

    def emit(self, record):
        try:
            self.records.append({
                "time": datetime.fromtimestamp(record.created).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                "level": record.levelname,
                "message": record.getMessage(),
            })
        except Exception:
            self.handleError(record)


log_buffer = RingBufferLogHandler(capacity=config.LOG_BUFFER_SIZE)
# Capture INFO and above so routine events (e.g. "barcode not found") show up
# alongside warnings/errors. The logger's level must allow INFO too, otherwise
# records never reach the handler.
log_buffer.setLevel(logging.INFO)
app.logger.addHandler(log_buffer)
app.logger.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Initialise database on first request
# ---------------------------------------------------------------------------

@app.before_request
def ensure_db():
    """
    Lazy-init the database on the first request rather than at import time.
    This avoids issues with shared hosting where the app module may be
    imported in a context where the working directory isn't set yet.
    """
    if not getattr(app, '_db_initialized', False):
        database.init_db()
        app._db_initialized = True


# ---------------------------------------------------------------------------
# Refuse to serve on a dangerous configuration
# ---------------------------------------------------------------------------
#
# See security.py for what is checked and why. The check is evaluated once per
# process — it is a startup check, deliberately not a per-request one — but it
# has to run after ensure_db() because it asks the database which PINs are
# actually live rather than trusting config.

def _security_problems():
    """Cached per process. Registered after ensure_db, so the schema exists."""
    if not hasattr(app, "_security_problems"):
        app._security_problems = security.configuration_problems()
        for problem in app._security_problems:
            # ASCII only: this goes to a shared-hosting error log that may be
            # read through a cPanel viewer with no idea what encoding it is.
            app.logger.warning(
                "insecure configuration: %s - %s",
                problem["title"], problem["fix"],
            )
    return app._security_problems


@app.before_request
def enforce_secure_configuration():
    """
    Serve a 503 explaining the problem instead of running the app.

    This returns a page rather than raising, because the person who has to act
    on it is a volunteer looking at a browser: a 500 or a failed-to-start
    screen sends them to a log file they may have no way to read. Static files
    are still served so the page has its stylesheet.
    """
    if request.endpoint == "static":
        return None
    problems = _security_problems()
    if problems and not security.enforcement_is_relaxed():
        return render_template("insecure_config.html", problems=problems), 503
    return None


@app.context_processor
def inject_release_context():
    """
    Values every page needs.

    source_url backs the footer link that satisfies AGPL section 13 — the
    offer of source to everyone who uses PantryStock over a network — so it is
    injected globally rather than passed per view, and it must stay available
    on the login page, which is the only page an anonymous user ever sees.

    security_warnings is non-empty only when ALLOW_INSECURE_DEFAULTS or
    PANTRYSTOCK_DEV is suppressing the 503 above, so the banner makes a
    temporary escape hatch impossible to forget about.
    """
    warnings = []
    if security.enforcement_is_relaxed():
        try:
            warnings = _security_problems()
        except Exception:  # pragma: no cover - never break a page over a banner
            warnings = []
    return {
        "source_url": config.SOURCE_URL,
        "security_warnings": warnings,
        "dev_mode": config.DEV_MODE,
    }


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def login_required(f):
    """
    Decorator that redirects to the PIN entry page if the session doesn't
    have a valid auth token. Applied to every route that shows or modifies
    inventory data.
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            flash("Please enter your PIN to continue.", "warning")
            return redirect(url_for("login", next=request.url))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    """
    Decorator for admin-only routes (PIN management). Checks that the session
    was authenticated with an admin-role PIN, not just any valid PIN.
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            flash("Please enter your PIN to continue.", "warning")
            return redirect(url_for("login", next=request.url))
        if session.get("role") != "admin":
            flash("Admin access required.", "danger")
            return redirect(url_for("index"))
        return f(*args, **kwargs)
    return decorated


@app.template_global()
def source_badge(source):
    """
    CSS badge suffix for a source name. The two original sources keep their
    established colours; any source added later gets the neutral badge.
    """
    return {"Purchased": "purchased", "Second Harvest": "harvest"}.get(source, "other")


@app.template_global()
def pretty_date(day_date):
    """'2026-07-05' → 'Saturday, July 5, 2026' for printable reports."""
    try:
        parsed = datetime.strptime(day_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return day_date
    return f"{parsed.strftime('%A, %B')} {parsed.day}, {parsed.year}"


# Categorical chart palette (validated set — see the trends template). The two
# original sources keep hues matching their badges (blue = Purchased,
# green = Second Harvest); later sources take the remaining slots in fixed
# order so a source's colour never changes as data comes and goes.
CHART_PALETTE = ["#2a78d6", "#1baf7a", "#eda100", "#008300",
                 "#4a3aa7", "#e34948", "#e87ba4", "#eb6834"]


def _source_colors(source_names):
    """Map each source name to a stable chart colour."""
    fixed = {"Purchased": "#2a78d6", "Second Harvest": "#1baf7a"}
    colors = {}
    for name in source_names:
        if name in fixed:
            colors[name] = fixed[name]
    remaining = [c for c in CHART_PALETTE if c not in colors.values()]
    idx = 0
    for name in source_names:
        if name not in colors:
            colors[name] = remaining[idx % len(remaining)]
            idx += 1
    return colors


def _parse_date(raw, default):
    """Validate a YYYY-MM-DD form/query value, falling back to a default."""
    if raw:
        try:
            datetime.strptime(raw, "%Y-%m-%d")
            return raw
        except ValueError:
            pass
    return default


def _parse_optional_int(raw):
    """Blank → None, otherwise int (None on junk). For optional count fields."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


# Sentinel posted by the rack dropdowns when the user wants to type a location
# that isn't on the admin's list. Kept distinct from any plausible rack name.
OTHER_RACK = "__other__"


def _parse_category_id(raw):
    """
    Normalise a category_id coming from a form <select>. The blank option
    ("Uncategorised") posts an empty string, which we map to None so the item
    is stored without a category. Anything non-numeric also falls back to None
    rather than raising, since a stray value shouldn't 500 the request.
    """
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _resolve_shelving_unit(form):
    """
    Work out an item's storage location from the rack picker.

    The item forms post a dropdown of admin-defined racks (shelving_unit)
    plus a free-text box (shelving_unit_other) that's only used when the
    dropdown is set to the "Other" sentinel. That keeps locations consistent
    without blocking a one-off spot that isn't on the list yet. Blank in
    either path means "no location recorded".
    """
    choice = (form.get("shelving_unit") or "").strip()
    if choice == OTHER_RACK:
        return (form.get("shelving_unit_other") or "").strip() or None
    return choice or None


def get_client_ip():
    """
    Get the real client IP, accounting for reverse proxies. In production,
    the app sits behind a TLS-terminating proxy (nginx, Apache, Cloudflare)
    that sets X-Forwarded-For. We trust the first value in that header.

    On a hostile network you'd want to restrict which proxies are trusted,
    but for a pantry app behind a known hosting provider this is fine.
    """
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    """
    PIN entry page. GET shows the form, POST validates the PIN.

    Rate limiting: if the client IP has exceeded MAX_PIN_ATTEMPTS failed
    tries within the lockout window, we reject immediately without even
    checking the PIN. This makes brute-forcing impractical over the internet.
    """
    if request.method == "GET":
        return render_template("login.html")

    pin = request.form.get("pin", "").strip()
    ip = get_client_ip()

    # Check rate limit before doing any PIN verification.
    locked, remaining = database.is_ip_locked_out(ip)
    if locked:
        flash(
            f"Too many failed attempts. Try again in {remaining // 60 + 1} minutes.",
            "danger"
        )
        return render_template("login.html"), 429

    if not pin:
        flash("Please enter a PIN.", "warning")
        return render_template("login.html")

    role = database.verify_pin(pin)

    if role:
        # Success — set up the session and clear rate-limit state for this IP.
        database.record_login_attempt(ip, success=True)
        session.permanent = True
        session["authenticated"] = True
        session["role"] = role
        next_url = request.args.get("next") or request.form.get("next") or url_for("index")
        # Prevent open redirects by only allowing relative paths.
        if not next_url.startswith("/"):
            next_url = url_for("index")
        return redirect(next_url)
    else:
        database.record_login_attempt(ip, success=False)
        # Check if this attempt just triggered the lockout.
        locked, remaining = database.is_ip_locked_out(ip)
        if locked:
            flash(
                f"Too many failed attempts. Locked out for {remaining // 60 + 1} minutes.",
                "danger"
            )
        else:
            flash("Invalid PIN.", "danger")
        return render_template("login.html"), 401


@app.route("/logout")
def logout():
    """Clear the session and redirect to login."""
    session.clear()
    flash("Logged out.", "info")
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Main pages
# ---------------------------------------------------------------------------

@app.route("/")
@login_required
def index():
    """
    Dashboard / inventory list. An at-a-glance panel (stock on hand,
    categories below target, expiring stock, last pantry day) sits above the
    full item list so the state of the pantry is visible without opening a
    report.
    """
    items = database.get_all_items()

    shopping = database.get_shopping_list()
    below_target = sum(1 for row in shopping if row["needed"] > 0)
    expired, expiring = database.get_expiring_counts(config.EXPIRING_SOON_DAYS)
    dashboard = {
        "total_on_hand": database.get_total_on_hand(),
        "below_target": below_target,
        "expired": expired,
        "expiring": expiring,
        "expiring_days": config.EXPIRING_SOON_DAYS,
        "last_day": database.get_last_pantry_day_summary(),
    }
    return render_template("index.html", items=items, dashboard=dashboard)


# ---------------------------------------------------------------------------
# Barcode scanning and item lookup
# ---------------------------------------------------------------------------

@app.route("/scan")
@login_required
def scan():
    """
    Barcode scanner page. The actual scanning happens in JavaScript using
    the html5-qrcode library, which accesses the phone's camera through
    the browser. When a barcode is detected, JS calls our /api/lookup
    endpoint to check if it exists in the database.
    """
    return render_template("scan.html")


@app.route("/api/lookup/<barcode>")
@login_required
def api_lookup(barcode):
    """
    API endpoint called by the scanner JS when a barcode is detected.

    Returns JSON with:
    - items: list of matching items in our DB (may be 0, 1, or 2 — one
      per source)
    - product_name: name from Open Food Facts if the barcode is new to us,
      so the "create item" form can pre-fill the name field

    This is a read-only lookup — no inventory changes happen here.
    """
    items = database.search_items_by_barcode(barcode)
    result = {
        "barcode": barcode,
        "items": [dict(row) for row in items],
        "product_name": None,
    }

    # If the barcode isn't in our DB yet, try Open Food Facts to auto-fill
    # the product name. This saves volunteers from having to type "Great
    # Value Pinto Beans 15oz" on their phone keyboard.
    if not items:
        result["product_name"] = _lookup_product_name(barcode)

    return jsonify(result)


@app.route("/api/search")
@login_required
def api_search():
    """Search items by name substring. Used by the search-as-you-type UI."""
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"items": []})
    items = database.search_items_by_name(query)
    return jsonify({"items": [dict(row) for row in items]})


def _lookup_product_name(barcode):
    """
    Hit the Open Food Facts API to get a product name for a barcode.
    Returns the name string or None if not found / API is down.

    This is best-effort — the API is free and community-maintained, so
    coverage isn't perfect (especially for store-brand products). The UI
    always lets the volunteer override whatever we return here.
    """
    try:
        url = config.OFF_API_URL.format(barcode=barcode)
        headers = {"User-Agent": config.OFF_USER_AGENT}
        resp = requests.get(url, headers=headers, timeout=config.OFF_API_TIMEOUT)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("status") == 1:
                product = data.get("product", {})
                # Prefer the generic name, fall back to product_name.
                return (
                    product.get("product_name")
                    or product.get("generic_name")
                    or None
                )
            # status != 1 means OFF simply doesn't have this barcode. That's
            # an expected miss (store brands, new products), not an error.
            app.logger.info("OFF lookup: barcode %s not found", barcode)
        else:
            # A non-200 is a real problem (e.g. 403 from a missing/blocked
            # User-Agent, 429 rate limiting) and would otherwise be invisible.
            app.logger.warning(
                "OFF lookup failed for barcode %s: HTTP %s", barcode, resp.status_code
            )
    except (requests.RequestException, ValueError, KeyError) as exc:
        # Network errors, JSON parse errors, missing keys — all non-fatal.
        # The volunteer can just type the name manually, but log so genuine
        # outages don't masquerade as "product not found".
        app.logger.warning("OFF lookup error for barcode %s: %s", barcode, exc)
    return None


# ---------------------------------------------------------------------------
# Receiving stock
# ---------------------------------------------------------------------------

def _after_receive_redirect():
    """
    Where to land after a receive/create action. "Save & scan another" posts
    next=scan and bounces straight back to the scanner so a volunteer can keep
    working through a delivery; otherwise we return to the inventory list.
    """
    if request.form.get("next") == "scan":
        return url_for("scan")
    return url_for("index")


def _apply_receipt(item_id, quantity, received_date, expiration):
    """
    Add received stock to one item and log the receipt. Shared by the barcode
    "add to existing" form, the restock grid's per-row AJAX save, and the
    no-JS bulk submit. Returns a result dict:

        {"ok": True, "name": str, "on_hand": int, "added": int}

    or {"ok": False, "error": str} when the item can't be found.
    """
    item = database.get_item_by_id(item_id)
    if not item:
        return {"ok": False, "error": "Item not found."}
    new_qty = database.adjust_item_quantity(item_id, quantity)
    database.record_receipt(item_id, quantity, received_date)
    # New stock may expire sooner than what's already on the shelf.
    database.update_item_expiration_if_earlier(item_id, expiration)
    return {"ok": True, "name": item["name"], "on_hand": new_qty,
            "added": quantity}


@app.route("/receive", methods=["GET", "POST"])
@login_required
def receive():
    """
    Receive stock page. Three paths:
    1. Scan a barcode → arrives here via query param ?barcode=XXX
       - If item(s) exist, show form to add quantity to one of them
       - If new barcode, show form to create a new item (name pre-filled
         from Open Food Facts if available)
    2. Restock grid → a spreadsheet of every existing item with an
       "add quantity" box per row for quickly logging a delivery of routine
       items. Rows save individually via AJAX (bulk-save fallback without JS).
    3. New item form → create an item that isn't in inventory yet.
    """
    barcode = request.args.get("barcode")
    product_name = request.args.get("product_name")
    existing_items = []

    if barcode:
        existing_items = database.search_items_by_barcode(barcode)

    if request.method == "POST":
        action = request.form.get("action")
        today = datetime.now().strftime("%Y-%m-%d")
        # When a delivery is entered the next morning, the received date can
        # be backdated so the receiving report lands in the right period.
        received_date = _parse_date(request.form.get("received_date"), today)
        expiration = _parse_date(request.form.get("earliest_expiration"), None)

        if action == "add_to_existing":
            # Adding quantity to an existing item.
            item_id = int(request.form["item_id"])
            quantity = int(request.form["quantity"])
            result = _apply_receipt(item_id, quantity, received_date, expiration)
            flash(
                f"Added {quantity} to '{result['name']}'. "
                f"New quantity: {result['on_hand']}.",
                "success"
            )
            return redirect(_after_receive_redirect())

        elif action == "restock_bulk":
            # No-JS fallback for the restock grid: every add_<item_id> box with
            # a positive quantity is applied. Per-row expiration (exp_<item_id>)
            # is optional and only tightens the item's earliest date.
            count = 0
            for key, value in request.form.items():
                if not key.startswith("add_"):
                    continue
                value = value.strip()
                if value == "":
                    continue
                try:
                    item_id = int(key[len("add_"):])
                    quantity = int(value)
                except ValueError:
                    continue
                if quantity <= 0:
                    continue
                row_exp = _parse_date(request.form.get(f"exp_{item_id}"), None)
                _apply_receipt(item_id, quantity, received_date, row_exp)
                count += 1
            flash(
                f"Logged received stock for {count} "
                f"item{'' if count == 1 else 's'}.",
                "success"
            )
            return redirect(url_for("receive"))

        elif action == "create_new":
            # Creating a brand-new item (from barcode scan or manual entry).
            name = request.form["name"].strip()
            item_barcode = request.form.get("barcode", "").strip() or None
            quantity = int(request.form["quantity"])
            source = request.form["source"]
            category_id = _parse_category_id(request.form.get("category_id"))
            shelving_unit = _resolve_shelving_unit(request.form)

            if source not in database.get_source_names():
                flash("Unknown source. Pick one from the list.", "danger")
                return redirect(url_for("receive", barcode=item_barcode))

            # weight_per_unit is optional — parse it if provided.
            weight_str = request.form.get("weight_per_unit", "").strip()
            weight = float(weight_str) if weight_str else None

            try:
                item_id = database.create_item(
                    name, item_barcode, quantity, weight, source, category_id,
                    earliest_expiration=expiration, shelving_unit=shelving_unit
                )
                if quantity > 0:
                    database.record_receipt(item_id, quantity, received_date)
                flash(f"Created '{name}' with quantity {quantity}.", "success")
                return redirect(_after_receive_redirect())
            except Exception as e:
                # Most likely a unique constraint violation — the (barcode, source)
                # combination already exists. This can happen if two volunteers
                # scan the same new barcode simultaneously.
                if "UNIQUE" in str(e).upper():
                    flash(
                        f"An item with barcode '{item_barcode}' and source '{source}' "
                        "already exists. Try adding to it instead.",
                        "warning"
                    )
                    return redirect(url_for("receive", barcode=item_barcode))
                raise

    # Restock grid data — one row per existing item (each source separately,
    # since a receipt is logged against a specific source). Sortable by name
    # or by shelving unit so a delivery can be logged as it's put away.
    items = database.get_all_items()
    sort = request.args.get("sort", "name")
    if sort == "unit":
        items = sorted(items, key=lambda i: (
            not (i["shelving_unit"] or "").strip(),
            (i["shelving_unit"] or "").lower(),
            i["name"].lower(),
            i["source"],
        ))

    return render_template(
        "receive.html",
        barcode=barcode,
        product_name=product_name,
        existing_items=existing_items,
        items=items,
        sort=sort,
        categories=database.get_all_categories(),
        sources=database.get_active_sources(),
        racks=database.get_active_racks(),
        today=datetime.now().strftime("%Y-%m-%d"),
    )


@app.route("/receive/restock", methods=["POST"])
@login_required
def receive_restock():
    """
    AJAX endpoint for a single restock-grid row. Adds received quantity to one
    item and returns JSON so the page can update the row's on-hand and show a
    saved-checkmark without a reload.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    received_date = _parse_date(request.form.get("received_date"), today)
    expiration = _parse_date(request.form.get("earliest_expiration"), None)

    try:
        item_id = int(request.form["item_id"])
        quantity = int(request.form["quantity"])
    except (KeyError, ValueError):
        return jsonify({"ok": False, "error": "Invalid input."}), 400
    if quantity <= 0:
        return jsonify({"ok": False, "error": "Quantity must be above zero."}), 400

    result = _apply_receipt(item_id, quantity, received_date, expiration)
    return jsonify(result), (200 if result["ok"] else 400)


@app.route("/receipts", methods=["GET"])
@login_required
def receiving_log():
    """
    The receiving log — recent receipts, newest first, each with an inline
    date editor. This is the fix-it page for when a delivery was logged under
    the wrong received date (entered a day late, wrong month, etc.), which
    otherwise throws off the received-stock numbers on the reports.
    """
    receipts = database.get_recent_receipts()
    return render_template(
        "receiving_log.html",
        receipts=receipts,
        today=datetime.now().strftime("%Y-%m-%d"),
    )


@app.route("/receipts/<int:receipt_id>/date", methods=["POST"])
@login_required
def edit_receipt_date(receipt_id):
    """Correct the received date on a single logged receipt."""
    receipt = database.get_receipt_by_id(receipt_id)
    if not receipt:
        flash("Receipt not found.", "danger")
        return redirect(url_for("receiving_log"))

    new_date = _parse_date(request.form.get("received_date"), None)
    if not new_date:
        flash("Enter a valid date.", "warning")
        return redirect(url_for("receiving_log"))

    database.update_receipt_date(receipt_id, new_date)
    flash(
        f"Updated received date for '{receipt['name']}' to {new_date}.",
        "success"
    )
    return redirect(url_for("receiving_log"))


# ---------------------------------------------------------------------------
# Editing items
# ---------------------------------------------------------------------------

@app.route("/item/<int:item_id>/edit", methods=["GET", "POST"])
@login_required
def edit_item(item_id):
    """Edit an existing inventory item's details."""
    item = database.get_item_by_id(item_id)
    if not item:
        flash("Item not found.", "danger")
        return redirect(url_for("index"))

    if request.method == "POST":
        name = request.form["name"].strip()
        barcode = request.form.get("barcode", "").strip() or None
        quantity = int(request.form["quantity"])
        source = request.form["source"]
        category_id = _parse_category_id(request.form.get("category_id"))
        weight_str = request.form.get("weight_per_unit", "").strip()
        weight = float(weight_str) if weight_str else None
        expiration = _parse_date(request.form.get("earliest_expiration"), None)
        shelving_unit = _resolve_shelving_unit(request.form)

        if source not in database.get_source_names():
            flash("Unknown source. Pick one from the list.", "danger")
            return redirect(url_for("edit_item", item_id=item_id))

        database.update_item(item_id, name, barcode, quantity, weight, source,
                             category_id, earliest_expiration=expiration,
                             shelving_unit=shelving_unit)
        flash(f"Updated '{name}'.", "success")
        return redirect(url_for("index"))

    return render_template(
        "edit_item.html", item=item,
        categories=database.get_all_categories(),
        sources=database.get_all_sources(),
        racks=database.get_active_racks(),
    )


@app.route("/item/<int:item_id>/adjust", methods=["GET", "POST"])
@login_required
def adjust_item(item_id):
    """
    Stock adjustment with a reason — spoilage, expired product pulled from
    the shelf, damage, miscounts. Unlike a plain quantity edit, this leaves
    an audit record and feeds the waste report, so thrown-out food never
    inflates (or hides inside) the distribution numbers.
    """
    item = database.get_item_by_id(item_id)
    if not item:
        flash("Item not found.", "danger")
        return redirect(url_for("index"))

    if request.method == "POST":
        try:
            quantity = int(request.form["quantity"])
        except (KeyError, ValueError):
            quantity = 0
        direction = request.form.get("direction", "remove")
        reason = request.form.get("reason", "Other")
        if reason not in database.ADJUSTMENT_REASONS:
            reason = "Other"
        notes = request.form.get("notes", "").strip() or None
        today = datetime.now().strftime("%Y-%m-%d")
        adjusted_date = _parse_date(request.form.get("adjusted_date"), today)

        if quantity <= 0:
            flash("Enter a quantity greater than zero.", "warning")
            return redirect(url_for("adjust_item", item_id=item_id))

        delta = -quantity if direction == "remove" else quantity
        new_qty = database.record_adjustment(item_id, delta, reason, notes,
                                             adjusted_date)
        verb = "Removed" if delta < 0 else "Added"
        flash(
            f"{verb} {quantity} of '{item['name']}' ({reason}). "
            f"On-hand is now {new_qty}.",
            "warning" if new_qty is not None and new_qty < 0 else "success"
        )
        return redirect(url_for("index"))

    return render_template(
        "adjust_item.html", item=item,
        reasons=database.ADJUSTMENT_REASONS,
        today=datetime.now().strftime("%Y-%m-%d"),
    )


@app.route("/item/<int:item_id>/delete", methods=["POST"])
@login_required
def delete_item(item_id):
    """Delete an item. POST-only to prevent accidental deletion via GET."""
    item = database.get_item_by_id(item_id)
    if item:
        database.delete_item(item_id)
        flash(f"Deleted '{item['name']}'.", "success")
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Distributing stock (pantry day)
# ---------------------------------------------------------------------------

def _record_count(day_date, rep_id, new_count, priority_source, total_weight):
    """
    Apply one post-pantry count for a product group and return a result dict.

    Shared by the spreadsheet's per-row AJAX save and the no-JS bulk submit.
    The count is entered for a whole product (all sources combined); the
    representative row id (rep_id) identifies the group. Returns:

        {"ok": True, "changed": bool, "name": str, "on_hand": int,
         "quantity_out": int, "prev": int, "sources": {src: qty, ...}}

    or {"ok": False, "error": str} when the item can't be found. `changed`
    is False when the count already matches on-hand and there's no weight to
    log, so nothing is written.
    """
    pantry_day = database.get_or_create_pantry_day(day_date)
    item = database.get_item_by_id(rep_id)
    if not item:
        return {"ok": False, "error": "Item not found."}

    # The posted id is a group representative; matching on rep_id gives the
    # product's combined on-hand across its sources.
    group = next(
        (g for g in database.get_item_groups() if g["rep_id"] == rep_id),
        None
    )
    combined_qty = group["total_quantity"] if group else item["quantity"]
    if new_count == combined_qty and total_weight is None:
        return {
            "ok": True, "changed": False, "name": item["name"],
            "on_hand": combined_qty, "quantity_out": 0, "prev": combined_qty,
            "sources": dict(group["sources"]) if group else {},
        }

    quantity_out, new_qty, prev_qty = database.record_distribution_by_count(
        pantry_day["id"], rep_id, new_count, priority_source, total_weight
    )
    after = next(
        (g for g in database.get_item_groups() if g["rep_id"] == rep_id),
        None
    )
    return {
        "ok": True, "changed": True, "name": item["name"],
        "on_hand": new_qty, "quantity_out": quantity_out, "prev": prev_qty,
        "sources": dict(after["sources"]) if after else {},
    }


def _resolve_priority(raw, default):
    """Validate a posted priority-source name against the sources table."""
    if raw in database.get_source_names():
        return raw
    return default


@app.route("/distribute", methods=["GET", "POST"])
@login_required
def distribute():
    """
    Pantry day distribution page. Staff enter the *remaining* on-hand count
    of each item after the pantry day (the post-pantry physical inventory) in
    a spreadsheet-style grid — one row per product, sortable by shelving unit
    so a volunteer can walk the shelves and update one unit at a time. The
    page computes how much was distributed (previous on-hand - new count) and
    sets on-hand to the counted value, reconciling inventory and recording the
    distribution in one step.

    The page defaults to today's date but allows selecting a different date
    (e.g., entering yesterday's numbers the next morning).
    """
    today = datetime.now().strftime("%Y-%m-%d")
    selected_date = _parse_date(request.args.get("date"), today)

    # The rollover default: draw down the highest-priority source first
    # (Second Harvest out of the box). Sources are app-defined now, so both
    # the default and the selector options come from the sources table.
    active_sources = database.get_active_sources()
    default_priority = active_sources[0]["name"] if active_sources else "Second Harvest"

    if request.method == "POST":
        day_date = _parse_date(request.form.get("day_date"), today)
        pantry_day = database.get_or_create_pantry_day(day_date)

        # Saving the day's headline numbers (households/individuals served,
        # notes) shares this page with count entry — same form target,
        # different action value.
        if request.form.get("action") == "day_details":
            database.update_pantry_day_details(
                pantry_day["id"],
                _parse_optional_int(request.form.get("households_served")),
                _parse_optional_int(request.form.get("individuals_served")),
                request.form.get("notes", "").strip() or None,
            )
            flash(f"Saved day details for {day_date}.", "success")
            return redirect(url_for("distribute", date=day_date))

        # Bulk count save — the no-JS fallback for the spreadsheet. Each product
        # row posts count_<rep_id> (and optional weight_<rep_id>); blanks are
        # skipped. When JavaScript is on, rows save individually via AJAX and
        # their inputs are cleared, so this handler simply sees them blank.
        priority_source = _resolve_priority(
            request.form.get("priority_source"), default_priority
        )
        saved = 0
        for key, value in request.form.items():
            if not key.startswith("count_"):
                continue
            value = value.strip()
            if value == "":
                continue
            try:
                rep_id = int(key[len("count_"):])
                new_count = int(value)
            except ValueError:
                continue
            weight_str = request.form.get(f"weight_{rep_id}", "").strip()
            try:
                total_weight = float(weight_str) if weight_str else None
            except ValueError:
                total_weight = None
            result = _record_count(
                day_date, rep_id, new_count, priority_source, total_weight
            )
            if result.get("ok") and result.get("changed"):
                saved += 1
        flash(
            f"Saved {saved} count{'' if saved == 1 else 's'} for {day_date}.",
            "success"
        )
        return redirect(url_for("distribute", date=day_date))

    # Only products actually on the shelf are countable, so items that have
    # drawn down to zero drop off the grid until they're received again.
    groups = [g for g in database.get_item_groups() if g["total_quantity"] > 0]
    # Default sort is by shelving unit so the grid follows the physical layout;
    # items with no unit assigned sort to the bottom. "name" restores the
    # alphabetical order.
    sort = request.args.get("sort", "unit")
    if sort == "name":
        groups.sort(key=lambda g: g["name"].lower())
    else:
        groups.sort(key=lambda g: (
            not (g["shelving_unit"] or "").strip(),
            (g["shelving_unit"] or "").lower(),
            g["name"].lower(),
        ))

    pantry_day = database.get_or_create_pantry_day(selected_date)
    distributions = database.get_distributions_for_day(pantry_day["id"])

    return render_template(
        "distribute.html",
        groups=groups,
        sort=sort,
        selected_date=selected_date,
        pantry_day=pantry_day,
        distributions=distributions,
        sources=active_sources,
        default_priority=default_priority,
    )


@app.route("/distribute/record", methods=["POST"])
@login_required
def distribute_record():
    """
    AJAX endpoint for a single spreadsheet row. Records one product's
    post-pantry count and returns JSON so the page can update the row's
    on-hand, source split, and saved-checkmark without a reload.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    day_date = _parse_date(request.form.get("day_date"), today)
    active_sources = database.get_active_sources()
    default_priority = active_sources[0]["name"] if active_sources else "Second Harvest"

    try:
        rep_id = int(request.form["item_id"])
        new_count = int(request.form["new_count"])
    except (KeyError, ValueError):
        return jsonify({"ok": False, "error": "Invalid input."}), 400

    priority_source = _resolve_priority(
        request.form.get("priority_source"), default_priority
    )
    weight_str = request.form.get("total_weight", "").strip()
    try:
        total_weight = float(weight_str) if weight_str else None
    except ValueError:
        total_weight = None

    result = _record_count(
        day_date, rep_id, new_count, priority_source, total_weight
    )
    return jsonify(result), (200 if result["ok"] else 400)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

@app.route("/reports", methods=["GET"])
@login_required
def reports():
    """
    Report page. Shows distribution totals for a date range, broken down
    by item and by source. Also offers CSV export.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    start_date = _parse_date(request.args.get("start_date"), today)
    end_date = _parse_date(request.args.get("end_date"), today)

    report_data = database.get_report_data(start_date, end_date)
    summary = database.get_report_summary(start_date, end_date)
    served = database.get_served_summary(start_date, end_date)
    received_summary = database.get_received_summary(start_date, end_date)
    received_data = database.get_received_data(start_date, end_date)
    pantry_days = database.list_pantry_days()

    return render_template(
        "reports.html",
        report_data=report_data,
        summary=summary,
        served=served,
        received_summary=received_summary,
        received_data=received_data,
        start_date=start_date,
        end_date=end_date,
        pantry_days=pantry_days,
    )


@app.route("/reports/csv")
@login_required
def reports_csv():
    """
    Export report data as CSV. The browser downloads this as a file.
    Volunteers can open it in Excel / Google Sheets for further analysis
    or to attach to grant reports.
    """
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")

    if not start_date or not end_date:
        flash("Please select a date range for the CSV export.", "warning")
        return redirect(url_for("reports"))

    report_data = database.get_report_data(start_date, end_date)
    summary = database.get_report_summary(start_date, end_date)
    served = database.get_served_summary(start_date, end_date)
    received_summary = database.get_received_summary(start_date, end_date)
    received_data = database.get_received_data(start_date, end_date)

    # Build CSV in memory. Using StringIO so we don't need temp files.
    output = io.StringIO()
    writer = csv.writer(output)

    # Header section with date range and summary totals.
    writer.writerow(["Pantry Distribution Report"])
    writer.writerow([f"Date Range: {start_date} to {end_date}"])
    writer.writerow([])

    # Households/individuals served — the headline grant numbers.
    writer.writerow(["Service Summary"])
    writer.writerow(["Pantry Days", "Households Served", "Individuals Served"])
    writer.writerow([served["pantry_days"], served["households"],
                     served["individuals"]])
    writer.writerow([])

    # Summary by source.
    writer.writerow(["Distributed — Source Summary"])
    writer.writerow(["Source", "Total Quantity", "Total Weight (oz)"])
    for row in summary:
        writer.writerow([
            row["source"],
            row["total_quantity"] or 0,
            f"{row['total_weight']:.1f}" if row["total_weight"] else "N/A"
        ])
    writer.writerow([])

    # Received stock over the same range — funders often want received vs
    # distributed side by side.
    writer.writerow(["Received — Source Summary"])
    writer.writerow(["Source", "Total Quantity", "Total Weight (oz)"])
    for row in received_summary:
        writer.writerow([
            row["source"],
            row["total_quantity"] or 0,
            f"{row['total_weight']:.1f}" if row["total_weight"] else "N/A"
        ])
    writer.writerow([])

    # Detail rows — one per item.
    writer.writerow(["Distributed — Item Detail"])
    writer.writerow(["Item Name", "Barcode", "Source", "Weight/Unit (oz)",
                      "Total Quantity Out", "Total Weight Out (oz)"])
    for row in report_data:
        writer.writerow([
            row["name"],
            row["barcode"] or "N/A",
            row["source"],
            row["weight_per_unit"] if row["weight_per_unit"] else "N/A",
            row["total_quantity"] or 0,
            f"{row['total_weight']:.1f}" if row["total_weight"] else "N/A"
        ])
    writer.writerow([])

    writer.writerow(["Received — Item Detail"])
    writer.writerow(["Item Name", "Barcode", "Source",
                     "Total Quantity In", "Total Weight In (oz)"])
    for row in received_data:
        writer.writerow([
            row["name"],
            row["barcode"] or "N/A",
            row["source"],
            row["total_quantity"] or 0,
            f"{row['total_weight']:.1f}" if row["total_weight"] else "N/A"
        ])

    # Create the response with CSV content type and a download filename.
    csv_content = output.getvalue()
    response = make_response(csv_content)
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = (
        f"attachment; filename=pantry_report_{start_date}_to_{end_date}.csv"
    )
    return response


@app.route("/reports/shopping-list", methods=["GET"])
@login_required
def shopping_list():
    """
    Shopping-list report. For each category, compares current stock against the
    category's target level and shows how many items are needed to get back up
    to target. This turns the pantry's target levels into an actionable buy
    list. `show_all` reveals categories already at/above target too.

    Each row also carries consumption velocity — the category's average
    movement per pantry day over the recent window — so fast movers stand
    out even when they're technically still above target.
    """
    rows = _shopping_list_with_velocity()
    show_all = request.args.get("show_all") == "1"
    return render_template(
        "shopping_list.html",
        rows=rows,
        show_all=show_all,
        has_categories=bool(rows),
        velocity_window=config.VELOCITY_WINDOW_DAYS,
    )


def _shopping_list_with_velocity():
    """
    Shopping-list rows annotated with avg_per_day (average items distributed
    per pantry day over the velocity window) and days_left (pantry days until
    the category runs dry at that pace; None when it isn't moving).
    """
    rows = database.get_shopping_list()
    window_start = (
        datetime.now() - timedelta(days=config.VELOCITY_WINDOW_DAYS)
    ).strftime("%Y-%m-%d")
    today = datetime.now().strftime("%Y-%m-%d")
    per_category, day_count = database.get_category_velocity(window_start, today)

    for row in rows:
        total_out = per_category.get(row["id"], 0)
        avg = (total_out / day_count) if day_count else 0
        row["avg_per_day"] = avg
        row["days_left"] = (row["current_stock"] / avg) if avg > 0 else None
    return rows


@app.route("/reports/shopping-list/csv")
@login_required
def shopping_list_csv():
    """Export the shopping list as CSV for printing or sharing."""
    rows = _shopping_list_with_velocity()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Pantry Shopping List"])
    writer.writerow([f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}"])
    writer.writerow([])
    writer.writerow(["Category", "Target Level", "Current Stock", "Needed",
                     "Avg Out / Pantry Day", "Pantry Days of Stock Left"])
    for row in rows:
        writer.writerow([
            row["name"], row["target_level"], row["current_stock"], row["needed"],
            f"{row['avg_per_day']:.1f}",
            f"{row['days_left']:.1f}" if row["days_left"] is not None else "N/A",
        ])

    response = make_response(output.getvalue())
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = (
        "attachment; filename=pantry_shopping_list.csv"
    )
    return response


# ---------------------------------------------------------------------------
# Reporting — trends, slow movers, expiration, waste, day summaries
# ---------------------------------------------------------------------------

def _default_trends_start():
    """First day of the month 11 months back — a rolling 12-month window."""
    first = date.today().replace(day=1)
    year, month = first.year, first.month - 11
    while month <= 0:
        month += 12
        year -= 1
    return date(year, month, 1).strftime("%Y-%m-%d")


def _build_trends(start_date, end_date):
    """
    Pivot the monthly trend queries into one row per month for the template:
    per-source distributed quantities, distributed/received totals and
    weights, and households/individuals served.
    """
    dist_rows = database.get_monthly_distribution_trends(start_date, end_date)
    recv_rows = database.get_monthly_received_trends(start_date, end_date)
    served_rows = database.get_monthly_served_trends(start_date, end_date)

    # Sources in their configured order — the fixed order keeps each source's
    # chart colour stable no matter which months are in view.
    source_order = [s["name"] for s in database.get_all_sources()]
    seen = {r["source"] for r in dist_rows} | {r["source"] for r in recv_rows}
    sources = [s for s in source_order if s in seen]
    colors = _source_colors(source_order)

    months = sorted(
        {r["month"] for r in dist_rows} | {r["month"] for r in recv_rows}
    )
    by_month = {}
    for m in months:
        by_month[m] = {
            "month": m,
            "label": datetime.strptime(m, "%Y-%m").strftime("%b %Y"),
            "dist": {s: 0 for s in sources},
            "dist_total": 0,
            "dist_weight": 0.0,
            "recv_total": 0,
            "recv_weight": 0.0,
            "households": None,
            "individuals": None,
        }
    for r in dist_rows:
        entry = by_month[r["month"]]
        entry["dist"][r["source"]] = r["total_quantity"] or 0
        entry["dist_total"] += r["total_quantity"] or 0
        entry["dist_weight"] += r["total_weight"] or 0
    for r in recv_rows:
        entry = by_month[r["month"]]
        entry["recv_total"] += r["total_quantity"] or 0
        entry["recv_weight"] += r["total_weight"] or 0
    for r in served_rows:
        if r["month"] in by_month:
            by_month[r["month"]]["households"] = r["households"]
            by_month[r["month"]]["individuals"] = r["individuals"]

    rows = [by_month[m] for m in months]
    max_total = max((row["dist_total"] for row in rows), default=0)
    return rows, sources, colors, max_total


@app.route("/reports/trends")
@login_required
def trends():
    """
    Month-over-month view of the pantry's activity: items distributed (by
    source, charted), pounds out, stock received, and households served.
    This is the shape boards and grant renewals ask for.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    start_date = _parse_date(request.args.get("start_date"), _default_trends_start())
    end_date = _parse_date(request.args.get("end_date"), today)

    rows, sources, colors, max_total = _build_trends(start_date, end_date)
    return render_template(
        "report_trends.html",
        rows=rows,
        sources=sources,
        colors=colors,
        max_total=max_total,
        start_date=start_date,
        end_date=end_date,
    )


@app.route("/reports/trends/csv")
@login_required
def trends_csv():
    """Export the monthly trends as CSV."""
    today = datetime.now().strftime("%Y-%m-%d")
    start_date = _parse_date(request.args.get("start_date"), _default_trends_start())
    end_date = _parse_date(request.args.get("end_date"), today)
    rows, sources, _colors, _max = _build_trends(start_date, end_date)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Pantry Monthly Trends"])
    writer.writerow([f"Date Range: {start_date} to {end_date}"])
    writer.writerow([])
    header = ["Month"] + [f"Distributed — {s}" for s in sources] + [
        "Distributed Total", "Distributed Weight (lbs)",
        "Received Total", "Received Weight (lbs)",
        "Households Served", "Individuals Served",
    ]
    writer.writerow(header)
    for row in rows:
        writer.writerow(
            [row["label"]]
            + [row["dist"].get(s, 0) for s in sources]
            + [
                row["dist_total"],
                f"{row['dist_weight'] / 16.0:.1f}" if row["dist_weight"] else "N/A",
                row["recv_total"],
                f"{row['recv_weight'] / 16.0:.1f}" if row["recv_weight"] else "N/A",
                row["households"] if row["households"] is not None else "N/A",
                row["individuals"] if row["individuals"] is not None else "N/A",
            ]
        )

    response = make_response(output.getvalue())
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = (
        f"attachment; filename=pantry_trends_{start_date}_to_{end_date}.csv"
    )
    return response


@app.route("/reports/slow-movers")
@login_required
def slow_movers():
    """
    Items with stock that haven't been distributed in N days — the stuff to
    move to the front of the table before it expires.
    """
    try:
        days = int(request.args.get("days", "30"))
    except ValueError:
        days = 30
    days = max(1, min(days, 365))
    items = database.get_slow_movers(days)
    return render_template("report_slow_movers.html", items=items, days=days)


@app.route("/reports/expiring")
@login_required
def expiring():
    """Items whose earliest expiration falls within the selected horizon."""
    try:
        days = int(request.args.get("days", str(config.EXPIRING_SOON_DAYS)))
    except ValueError:
        days = config.EXPIRING_SOON_DAYS
    days = max(1, min(days, 365))
    items = database.get_expiring_items(days)
    today = datetime.now().strftime("%Y-%m-%d")
    return render_template("report_expiring.html", items=items, days=days,
                           today=today)


@app.route("/reports/waste")
@login_required
def waste_report():
    """
    Adjustment history for a date range, grouped by reason. This is the
    spoilage/waste record for food-safety logs — separate from distributions
    so waste never pollutes the "food given out" numbers.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    default_start = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    start_date = _parse_date(request.args.get("start_date"), default_start)
    end_date = _parse_date(request.args.get("end_date"), today)

    summary = database.get_adjustment_summary(start_date, end_date)
    detail = database.get_adjustments(start_date, end_date)
    return render_template(
        "report_waste.html",
        summary=summary,
        detail=detail,
        start_date=start_date,
        end_date=end_date,
    )


@app.route("/reports/waste/csv")
@login_required
def waste_csv():
    """Export the adjustment/waste log as CSV."""
    today = datetime.now().strftime("%Y-%m-%d")
    default_start = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    start_date = _parse_date(request.args.get("start_date"), default_start)
    end_date = _parse_date(request.args.get("end_date"), today)

    summary = database.get_adjustment_summary(start_date, end_date)
    detail = database.get_adjustments(start_date, end_date)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Pantry Waste & Adjustments Report"])
    writer.writerow([f"Date Range: {start_date} to {end_date}"])
    writer.writerow([])
    writer.writerow(["Summary by Reason"])
    writer.writerow(["Reason", "Entries", "Quantity Removed", "Net Change"])
    for row in summary:
        writer.writerow([row["reason"], row["entry_count"],
                         row["quantity_removed"], row["net_change"]])
    writer.writerow([])
    writer.writerow(["Detail"])
    writer.writerow(["Date", "Item", "Source", "Change", "Reason", "Notes"])
    for row in detail:
        writer.writerow([row["adjusted_date"], row["name"], row["source"],
                         row["quantity_change"], row["reason"],
                         row["notes"] or ""])

    response = make_response(output.getvalue())
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = (
        f"attachment; filename=pantry_waste_{start_date}_to_{end_date}.csv"
    )
    return response


def _parse_month(raw):
    """
    Validate a YYYY-MM query value. Defaults to last month — the receiving
    report is usually run just after a month closes.
    """
    if raw:
        try:
            return datetime.strptime(raw, "%Y-%m").date()
        except ValueError:
            pass
    return (date.today().replace(day=1) - timedelta(days=1)).replace(day=1)


def _shift_month(first, delta):
    """First day of the month delta months away from first."""
    year, month = divmod(first.year * 12 + first.month - 1 + delta, 12)
    return date(year, month + 1, 1)


def _build_received_report(month_start):
    """
    Pivot the receiving rows for one calendar month into a per-source
    summary and a per-source, per-category breakdown. Weights stay in oz
    here; templates and CSV convert to lbs.
    """
    start_date = month_start.strftime("%Y-%m-%d")
    end_date = (_shift_month(month_start, 1) - timedelta(days=1)).strftime("%Y-%m-%d")
    rows = database.get_received_by_source_category(start_date, end_date)

    # Sources in their configured order, with any retired/renamed source
    # names still on old items tacked on the end.
    order = [s["name"] for s in database.get_all_sources()]
    seen = []
    for r in rows:
        if r["source"] not in seen:
            seen.append(r["source"])
    sources = [s for s in order if s in seen] + [s for s in seen if s not in order]

    def blank(name):
        return {"name": name, "quantity": 0, "weight": 0.0, "unweighed": 0}

    def add(total, r):
        total["quantity"] += r["total_quantity"] or 0
        total["weight"] += r["total_weight"] or 0
        total["unweighed"] += r["unweighed_quantity"] or 0

    by_source = {s: dict(blank(s), categories=[]) for s in sources}
    grand = blank("Total")
    for r in rows:
        group = by_source[r["source"]]
        cat = blank(r["category"])
        add(cat, r)
        group["categories"].append(cat)
        add(group, r)
        add(grand, r)

    # Alphabetical categories, with "Uncategorized" sinking to the bottom.
    for group in by_source.values():
        group["categories"].sort(
            key=lambda c: (c["name"] == "Uncategorized", c["name"].lower())
        )

    return {
        "month": month_start.strftime("%Y-%m"),
        "label": month_start.strftime("%B %Y"),
        "start_date": start_date,
        "end_date": end_date,
        "sources": [by_source[s] for s in sources],
        "total": grand,
    }


@app.route("/reports/received")
@login_required
def received_report():
    """
    Monthly receiving report: pounds of food received, broken out by source
    (the number funders like Second Harvest ask for), with an optional
    per-category breakdown of items and pounds within each source.
    """
    month_start = _parse_month(request.args.get("month"))
    detail = request.args.get("detail") == "1"
    report = _build_received_report(month_start)
    return render_template(
        "report_received.html",
        report=report,
        detail=detail,
        prev_month=_shift_month(month_start, -1).strftime("%Y-%m"),
        next_month=_shift_month(month_start, 1).strftime("%Y-%m"),
    )


@app.route("/reports/received/csv")
@login_required
def received_report_csv():
    """Export the monthly receiving report (summary, plus detail if asked)."""
    month_start = _parse_month(request.args.get("month"))
    detail = request.args.get("detail") == "1"
    report = _build_received_report(month_start)

    def lbs(oz):
        return f"{oz / 16.0:.1f}"

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Pantry Food Received Report"])
    writer.writerow([f"Month: {report['label']}"])
    writer.writerow([f"Date Range: {report['start_date']} to {report['end_date']}"])
    writer.writerow([])
    writer.writerow(["Summary by Source"])
    writer.writerow(["Source", "Items Received", "Weight (lbs)",
                     "Items Without Weight"])
    for s in report["sources"]:
        writer.writerow([s["name"], s["quantity"], lbs(s["weight"]),
                         s["unweighed"]])
    t = report["total"]
    writer.writerow(["Total", t["quantity"], lbs(t["weight"]), t["unweighed"]])

    if detail:
        writer.writerow([])
        writer.writerow(["Detail by Source and Category"])
        writer.writerow(["Source", "Category", "Items Received",
                         "Weight (lbs)", "Items Without Weight"])
        for s in report["sources"]:
            for c in s["categories"]:
                writer.writerow([s["name"], c["name"], c["quantity"],
                                 lbs(c["weight"]), c["unweighed"]])
            writer.writerow([f"{s['name']} subtotal", "", s["quantity"],
                             lbs(s["weight"]), s["unweighed"]])
        writer.writerow(["Total", "", t["quantity"], lbs(t["weight"]),
                         t["unweighed"]])

    kind = "detail" if detail else "summary"
    response = make_response(output.getvalue())
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = (
        f"attachment; filename=pantry_received_{report['month']}_{kind}.csv"
    )
    return response


def _day_report_data(day_date):
    """
    Everything the day summary and poster need for one pantry day: the day
    row, distribution details, per-source totals, and best-effort pounds
    (recorded weights, falling back to quantity × weight_per_unit).
    """
    pantry_day = database.get_pantry_day_by_date(day_date)
    distributions = []
    if pantry_day:
        distributions = database.get_distributions_for_day(pantry_day["id"])

    items_out = sum(d["quantity_out"] for d in distributions if d["quantity_out"] > 0)
    ounces = 0.0
    for d in distributions:
        if d["quantity_out"] <= 0:
            continue
        if d["total_weight"]:
            ounces += d["total_weight"]
        elif d["weight_per_unit"]:
            ounces += d["quantity_out"] * d["weight_per_unit"]
    summary = database.get_report_summary(day_date, day_date)

    return {
        "pantry_day": pantry_day,
        "distributions": distributions,
        "summary": summary,
        "items_out": items_out,
        "pounds": ounces / 16.0,
    }


@app.route("/reports/day/<day_date>")
@login_required
def day_summary(day_date):
    """
    One-page printable summary of a single pantry day — the paper record
    for the binder. Print styles strip the navigation and buttons.
    """
    day_date = _parse_date(day_date, None)
    if not day_date:
        flash("Invalid date.", "danger")
        return redirect(url_for("reports"))
    data = _day_report_data(day_date)
    return render_template("day_summary.html", day_date=day_date, **data)


@app.route("/reports/day/<day_date>/poster")
@login_required
def day_poster(day_date):
    """
    The bulletin-board version: a celebratory one-pager of the day's impact
    (neighbors served, items shared, pounds of food) suitable for printing
    and hanging in the sanctuary. Standalone page — no app chrome.
    """
    day_date = _parse_date(day_date, None)
    if not day_date:
        flash("Invalid date.", "danger")
        return redirect(url_for("reports"))
    data = _day_report_data(day_date)
    return render_template(
        "day_poster.html",
        day_date=day_date,
        pantry_name=config.PANTRY_DISPLAY_NAME,
        **data
    )


# ---------------------------------------------------------------------------
# Admin routes — PIN management
# ---------------------------------------------------------------------------

@app.route("/admin/pins", methods=["GET"])
@admin_required
def admin_pins():
    """List all PINs (metadata only — the actual PIN values are hashed)."""
    pins = database.get_all_pins()
    return render_template("admin_pins.html", pins=pins)


@app.route("/admin/logs", methods=["GET"])
@admin_required
def admin_logs():
    """
    Show recent application logs (newest first) from the in-memory buffer.
    Handy for spotting things like Open Food Facts lookups failing without
    needing server/console access.
    """
    entries = list(reversed(log_buffer.records))
    return render_template("admin_logs.html", entries=entries)


@app.route("/admin/pins/add", methods=["POST"])
@admin_required
def admin_add_pin():
    """Add a new PIN."""
    role = request.form["role"]
    pin = request.form["pin"].strip()
    label = request.form.get("label", "").strip() or None

    if not pin:
        flash("PIN cannot be empty.", "danger")
        return redirect(url_for("admin_pins"))

    if role not in ("volunteer", "admin"):
        flash("Invalid role.", "danger")
        return redirect(url_for("admin_pins"))

    database.add_pin(role, pin, label)
    flash(f"Added new {role} PIN.", "success")
    return redirect(url_for("admin_pins"))


@app.route("/admin/pins/<int:pin_id>/update", methods=["POST"])
@admin_required
def admin_update_pin(pin_id):
    """Change an existing PIN's value and/or label."""
    new_pin = request.form["pin"].strip()
    label = request.form.get("label", "").strip() or None

    if not new_pin:
        flash("PIN cannot be empty.", "danger")
        return redirect(url_for("admin_pins"))

    database.update_pin(pin_id, new_pin, label)
    flash("PIN updated.", "success")
    return redirect(url_for("admin_pins"))


@app.route("/admin/pins/<int:pin_id>/delete", methods=["POST"])
@admin_required
def admin_delete_pin(pin_id):
    """
    Delete a PIN. Prevents deleting the last admin PIN to avoid lockout.
    """
    pins = database.get_all_pins()
    admin_pins = [p for p in pins if p["role"] == "admin"]

    # Check if this is the last admin PIN — don't allow deletion.
    target = next((p for p in pins if p["id"] == pin_id), None)
    if target and target["role"] == "admin" and len(admin_pins) <= 1:
        flash("Cannot delete the last admin PIN — you'd be locked out.", "danger")
        return redirect(url_for("admin_pins"))

    database.delete_pin(pin_id)
    flash("PIN deleted.", "success")
    return redirect(url_for("admin_pins"))


# ---------------------------------------------------------------------------
# Admin routes — category management
# ---------------------------------------------------------------------------

def _parse_target_level(raw):
    """Parse a target-level form value into a non-negative int (default 0)."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return value if value >= 0 else 0


@app.route("/admin/categories", methods=["GET"])
@admin_required
def admin_categories():
    """
    Manage categories and their target levels. Categories are defined here
    rather than hard-coded, and their target levels feed the shopping-list
    report.
    """
    categories = database.get_all_categories()
    return render_template("admin_categories.html", categories=categories)


@app.route("/admin/categories/add", methods=["POST"])
@admin_required
def admin_add_category():
    """Create a new category with a target level."""
    name = request.form.get("name", "").strip()
    target_level = _parse_target_level(request.form.get("target_level"))

    if not name:
        flash("Category name cannot be empty.", "danger")
        return redirect(url_for("admin_categories"))

    try:
        database.add_category(name, target_level)
        flash(f"Added category '{name}'.", "success")
    except Exception as e:
        if "UNIQUE" in str(e).upper():
            flash(f"A category named '{name}' already exists.", "warning")
        else:
            raise
    return redirect(url_for("admin_categories"))


@app.route("/admin/categories/<int:category_id>/update", methods=["POST"])
@admin_required
def admin_update_category(category_id):
    """Rename a category and/or change its target level."""
    name = request.form.get("name", "").strip()
    target_level = _parse_target_level(request.form.get("target_level"))

    if not name:
        flash("Category name cannot be empty.", "danger")
        return redirect(url_for("admin_categories"))

    try:
        database.update_category(category_id, name, target_level)
        flash("Category updated.", "success")
    except Exception as e:
        if "UNIQUE" in str(e).upper():
            flash(f"A category named '{name}' already exists.", "warning")
        else:
            raise
    return redirect(url_for("admin_categories"))


@app.route("/admin/categories/<int:category_id>/delete", methods=["POST"])
@admin_required
def admin_delete_category(category_id):
    """
    Delete a category. Items in it are not deleted — they become uncategorised
    (category_id set to NULL by the foreign key).
    """
    database.delete_category(category_id)
    flash("Category deleted. Items in it are now uncategorised.", "success")
    return redirect(url_for("admin_categories"))


# ---------------------------------------------------------------------------
# Admin routes — source management
# ---------------------------------------------------------------------------

def _parse_priority(raw):
    """Parse a deduct-priority form value (default 100, floor 0)."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 100
    return value if value >= 0 else 0


@app.route("/admin/sources", methods=["GET"])
@admin_required
def admin_sources():
    """
    Manage stock sources. Sources used to be hard-coded (Purchased / Second
    Harvest); defining them here lets the pantry add TEFAP or split donation
    streams. The deduction priority controls distribution rollover order.
    """
    sources = database.get_all_sources()
    usage = {s["name"]: database.count_items_for_source(s["name"]) for s in sources}
    return render_template("admin_sources.html", sources=sources, usage=usage)


@app.route("/admin/sources/add", methods=["POST"])
@admin_required
def admin_add_source():
    """Create a new source."""
    name = request.form.get("name", "").strip()
    priority = _parse_priority(request.form.get("deduct_priority"))

    if not name:
        flash("Source name cannot be empty.", "danger")
        return redirect(url_for("admin_sources"))

    try:
        database.add_source(name, priority)
        flash(f"Added source '{name}'.", "success")
    except Exception as e:
        if "UNIQUE" in str(e).upper():
            flash(f"A source named '{name}' already exists.", "warning")
        else:
            raise
    return redirect(url_for("admin_sources"))


@app.route("/admin/sources/<int:source_id>/update", methods=["POST"])
@admin_required
def admin_update_source(source_id):
    """Rename a source and/or change its priority or active state."""
    name = request.form.get("name", "").strip()
    priority = _parse_priority(request.form.get("deduct_priority"))
    active = request.form.get("active") == "1"

    if not name:
        flash("Source name cannot be empty.", "danger")
        return redirect(url_for("admin_sources"))

    try:
        database.update_source(source_id, name, priority, active)
        flash("Source updated.", "success")
    except Exception as e:
        if "UNIQUE" in str(e).upper():
            flash(f"A source named '{name}' already exists.", "warning")
        else:
            raise
    return redirect(url_for("admin_sources"))


@app.route("/admin/sources/<int:source_id>/delete", methods=["POST"])
@admin_required
def admin_delete_source(source_id):
    """
    Delete a source — only when no items use it. Sources with inventory
    history should be deactivated instead so old reports keep meaning.
    """
    sources = database.get_all_sources()
    target = next((s for s in sources if s["id"] == source_id), None)
    if not target:
        flash("Source not found.", "danger")
        return redirect(url_for("admin_sources"))

    if database.count_items_for_source(target["name"]) > 0:
        flash(
            f"'{target['name']}' has inventory items. Deactivate it instead "
            "of deleting so historical reports stay accurate.",
            "warning"
        )
        return redirect(url_for("admin_sources"))

    database.delete_source(source_id)
    flash(f"Deleted source '{target['name']}'.", "success")
    return redirect(url_for("admin_sources"))


# ---------------------------------------------------------------------------
# Admin routes — rack (storage location) management
# ---------------------------------------------------------------------------

def _parse_sort_order(raw):
    """Parse a rack sort-order form value (default 100, floor 0)."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 100
    return value if value >= 0 else 0


@app.route("/admin/racks", methods=["GET"])
@admin_required
def admin_racks():
    """
    Manage storage racks. The item forms offer this list as a dropdown so
    locations stay consistent instead of drifting into near-duplicates typed
    by hand. Sort order controls where a rack sits in those dropdowns — set it
    to match the order a volunteer walks the shelves.
    """
    racks = database.get_all_racks()
    usage = {r["name"]: database.count_items_for_rack(r["name"]) for r in racks}
    return render_template("admin_racks.html", racks=racks, usage=usage)


@app.route("/admin/racks/add", methods=["POST"])
@admin_required
def admin_add_rack():
    """Create a new rack."""
    name = request.form.get("name", "").strip()
    sort_order = _parse_sort_order(request.form.get("sort_order"))

    if not name:
        flash("Rack name cannot be empty.", "danger")
        return redirect(url_for("admin_racks"))

    try:
        database.add_rack(name, sort_order)
        flash(f"Added rack '{name}'.", "success")
    except Exception as e:
        if "UNIQUE" in str(e).upper():
            flash(f"A rack named '{name}' already exists.", "warning")
        else:
            raise
    return redirect(url_for("admin_racks"))


@app.route("/admin/racks/<int:rack_id>/update", methods=["POST"])
@admin_required
def admin_update_rack(rack_id):
    """Rename a rack and/or change its sort order or active state."""
    name = request.form.get("name", "").strip()
    sort_order = _parse_sort_order(request.form.get("sort_order"))
    active = request.form.get("active") == "1"

    if not name:
        flash("Rack name cannot be empty.", "danger")
        return redirect(url_for("admin_racks"))

    try:
        database.update_rack(rack_id, name, sort_order, active)
        flash("Rack updated.", "success")
    except Exception as e:
        if "UNIQUE" in str(e).upper():
            flash(f"A rack named '{name}' already exists.", "warning")
        else:
            raise
    return redirect(url_for("admin_racks"))


@app.route("/admin/racks/<int:rack_id>/delete", methods=["POST"])
@admin_required
def admin_delete_rack(rack_id):
    """
    Delete a rack — only when no items are stored on it. A rack still holding
    inventory should be deactivated instead, which hides it from the item
    forms without stranding those items' locations.
    """
    racks = database.get_all_racks()
    target = next((r for r in racks if r["id"] == rack_id), None)
    if not target:
        flash("Rack not found.", "danger")
        return redirect(url_for("admin_racks"))

    if database.count_items_for_rack(target["name"]) > 0:
        flash(
            f"'{target['name']}' still has items on it. Move them first, or "
            "deactivate the rack instead of deleting it.",
            "warning"
        )
        return redirect(url_for("admin_racks"))

    database.delete_rack(rack_id)
    flash(f"Deleted rack '{target['name']}'.", "success")
    return redirect(url_for("admin_racks"))


# ---------------------------------------------------------------------------
# Admin routes — backup
# ---------------------------------------------------------------------------

@app.route("/admin/backup/database")
@admin_required
def admin_backup_database():
    """
    Download a consistent snapshot of the SQLite database. One click, one
    file — cheap insurance for a volunteer-run org whose hosting account
    would otherwise hold the only copy of years of grant data.
    """
    data = database.backup_database_bytes()
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    response = make_response(data)
    response.headers["Content-Type"] = "application/octet-stream"
    response.headers["Content-Disposition"] = (
        f"attachment; filename=pantry_backup_{stamp}.db"
    )
    return response


@app.route("/admin/backup/csv")
@admin_required
def admin_backup_csv():
    """
    Download every data table as CSVs in one zip — a database backup a
    human can open in a spreadsheet. PINs and rate-limit data are excluded.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for table in database.EXPORT_TABLES:
            columns, rows = database.export_table(table)
            out = io.StringIO()
            writer = csv.writer(out)
            writer.writerow(columns)
            for row in rows:
                writer.writerow([row[c] for c in columns])
            zf.writestr(f"{table}.csv", out.getvalue())

    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    response = make_response(buffer.getvalue())
    response.headers["Content-Type"] = "application/zip"
    response.headers["Content-Disposition"] = (
        f"attachment; filename=pantry_export_{stamp}.zip"
    )
    return response


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------

@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404, message="Page not found."), 404


@app.errorhandler(500)
def server_error(e):
    return render_template("error.html", code=500, message="Something went wrong."), 500


# ---------------------------------------------------------------------------
# Development server
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # For local development only. In production, the app is served by
    # Gunicorn or Passenger via wsgi.py — this block is never reached.
    app.run(debug=True, host="0.0.0.0", port=5000)
