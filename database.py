"""
Data access layer.

All SQL lives here behind plain-Python functions so the rest of the app never
sees a cursor. This is the only file that would need a rewrite for a Postgres
migration — every function's signature and return shape stays the same; only
the SQL dialect and connection handling changes.

SQLite concurrency note: SQLite uses file-level locking. Reads can happen
concurrently, but writes serialize. At pantry scale (a handful of volunteers,
maybe 1-2 writes per second at peak) this is fine. If you start seeing
"database is locked" errors under sustained load, it's time to swap to
Postgres — change the connection factory below and adjust any SQLite-specific
SQL (there isn't much).

WAL mode is enabled on init to allow concurrent readers during a write,
which is the main practical improvement for multi-phone access.
"""

import sqlite3
import hashlib
import secrets
import time
import os
from contextlib import contextmanager
from datetime import datetime, date

import config


def _get_connection():
    """
    Create a new SQLite connection with settings tuned for a multi-user web app.

    Each request gets its own connection (no connection pooling needed for SQLite).
    Row factory is set to sqlite3.Row so results act like dicts, which makes
    template rendering and JSON serialization straightforward.
    """
    conn = sqlite3.connect(
        config.DATABASE_PATH,
        timeout=10,  # wait up to 10s for a write lock before raising
    )
    conn.row_factory = sqlite3.Row
    # WAL (Write-Ahead Logging) mode lets readers proceed while a writer is
    # active. Without it, a write locks out all readers, which would make the
    # app feel sluggish when two volunteers are scanning simultaneously.
    conn.execute("PRAGMA journal_mode=WAL")
    # Foreign keys are off by default in SQLite — we need them for cascading
    # deletes on pantry-day distribution records.
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def get_db():
    """
    Context manager that yields a connection and commits on clean exit,
    rolls back on exception. Every route that touches the DB should use:

        with get_db() as db:
            db.execute(...)

    This ensures we never leave a transaction dangling, which would hold
    SQLite's write lock and block other volunteers.
    """
    conn = _get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Schema initialisation
# ---------------------------------------------------------------------------

def init_db():
    """
    Create tables if they don't exist. Called once at app startup.

    The schema is intentionally simple — no ORMs, no migration framework.
    For a pantry-scale app this is easier to reason about and debug.
    If the schema needs to evolve, add ALTER TABLE statements here guarded
    by try/except (SQLite doesn't support IF NOT EXISTS on ALTER).
    """
    # Sanity-check that we can actually write to the database directory.
    # Some shared hosting environments restrict filesystem writes to
    # specific directories, and the error you get is unhelpful.
    db_dir = os.path.dirname(os.path.abspath(config.DATABASE_PATH))
    if not os.access(db_dir, os.W_OK):
        raise RuntimeError(
            f"Cannot write to database directory: {db_dir}. "
            "Check filesystem permissions on your hosting environment."
        )

    with get_db() as db:
        # --- Items table ---
        # Each row is a unique (barcode, source) combination. Two rows can
        # share the same barcode if one is "Purchased" and the other is
        # "Second Harvest" — the pantry needs to track these separately for
        # reporting to funders.
        #
        # barcode is nullable because donated items (e.g., homemade snack
        # packs) won't have one. For those, we generate a placeholder ID
        # on creation so they can still be looked up and edited.
        #
        # weight_per_unit is in ounces. We standardise on oz because most
        # pantry items are labeled in oz; lbs can be derived by dividing
        # by 16 in reports. Nullable because not all items have a
        # meaningful weight (e.g., "1 box of assorted canned goods").
        db.execute("""
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                barcode TEXT,
                quantity INTEGER NOT NULL DEFAULT 0,
                weight_per_unit REAL,
                source TEXT NOT NULL CHECK(source IN ('Purchased', 'Second Harvest')),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # Unique constraint on (barcode, source) — but only when barcode is
        # not null. SQLite treats each NULL as distinct, so this naturally
        # allows multiple no-barcode items without a partial index.
        db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_items_barcode_source
            ON items(barcode, source)
            WHERE barcode IS NOT NULL
        """)

        # --- Pantry days ---
        # A "pantry day" is a distribution event on a specific date.
        # The table exists so we can attach distribution records to a
        # specific day and generate per-day reports.
        db.execute("""
            CREATE TABLE IF NOT EXISTS pantry_days (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day_date TEXT NOT NULL UNIQUE,
                notes TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # --- Distribution records ---
        # Each row records how much of one item was given out on one pantry
        # day. Quantities are entered by staff at day's end (not scanned
        # per-item), so these are aggregated totals.
        #
        # total_weight is stored directly rather than computed from
        # quantity * weight_per_unit because: (a) staff might weigh bulk
        # items directly, (b) weight_per_unit might be null, and (c) the
        # weight_per_unit on the item might change over time and we want
        # the historical record to be accurate.
        db.execute("""
            CREATE TABLE IF NOT EXISTS distributions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pantry_day_id INTEGER NOT NULL,
                item_id INTEGER NOT NULL,
                quantity_out INTEGER NOT NULL DEFAULT 0,
                total_weight REAL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (pantry_day_id) REFERENCES pantry_days(id) ON DELETE CASCADE,
                FOREIGN KEY (item_id) REFERENCES items(id) ON DELETE CASCADE
            )
        """)

        # --- PINs ---
        # Stores hashed PINs with roles. "volunteer" gets normal access;
        # "admin" additionally gets PIN management and (future) admin routes.
        # PINs are hashed with SHA-256 + a per-PIN salt. Not bcrypt because
        # PINs are short numeric strings — the rate limiter is what actually
        # stops brute-forcing, not hash cost.
        db.execute("""
            CREATE TABLE IF NOT EXISTS pins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL CHECK(role IN ('volunteer', 'admin')),
                pin_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                label TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # --- Rate-limit tracking ---
        # Tracks failed PIN attempts per IP for brute-force protection.
        # Rows are ephemeral — old entries are cleaned up periodically.
        db.execute("""
            CREATE TABLE IF NOT EXISTS login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ip_address TEXT NOT NULL,
                attempted_at REAL NOT NULL,
                success INTEGER NOT NULL DEFAULT 0
            )
        """)

        # Seed default PINs if the pins table is empty (first run).
        cursor = db.execute("SELECT COUNT(*) as cnt FROM pins")
        if cursor.fetchone()["cnt"] == 0:
            _seed_default_pins(db)


def _seed_default_pins(db):
    """
    Insert the default volunteer and admin PINs on first run. These come
    from config (which reads from environment variables), so they can be
    set before first deploy without editing code.
    """
    for role, pin in [("volunteer", config.DEFAULT_VOLUNTEER_PIN),
                      ("admin", config.DEFAULT_ADMIN_PIN)]:
        salt = secrets.token_hex(16)
        pin_hash = _hash_pin(pin, salt)
        db.execute(
            "INSERT INTO pins (role, pin_hash, salt, label) VALUES (?, ?, ?, ?)",
            (role, pin_hash, salt, f"Default {role} PIN")
        )


# ---------------------------------------------------------------------------
# PIN hashing and verification
# ---------------------------------------------------------------------------

def _hash_pin(pin, salt):
    """
    Hash a PIN with SHA-256 and a salt. Returns the hex digest.

    We use SHA-256 rather than bcrypt/scrypt because PINs are short numeric
    codes (4-8 digits). The security model here relies on rate limiting to
    prevent brute-force, not on hash computation cost. SHA-256 is fast to
    verify (good UX) and universally available (no C extensions needed on
    shared hosting).
    """
    return hashlib.sha256(f"{salt}:{pin}".encode()).hexdigest()


def verify_pin(pin):
    """
    Check a PIN against all stored PINs. Returns the role ('volunteer' or
    'admin') if matched, or None if no match.

    We check every stored PIN rather than stopping at the first match
    because we want to return the highest-privilege role if the same PIN
    is used for multiple roles (unlikely but not prevented by the schema).
    In practice, a pantry will have 1-3 PINs total.
    """
    with get_db() as db:
        rows = db.execute("SELECT role, pin_hash, salt FROM pins").fetchall()
        matched_role = None
        for row in rows:
            if _hash_pin(pin, row["salt"]) == row["pin_hash"]:
                # Prefer admin over volunteer if somehow both match.
                if row["role"] == "admin" or matched_role is None:
                    matched_role = row["role"]
        return matched_role


def get_all_pins():
    """
    Return all PIN records (without the actual hash — just metadata for
    the admin UI to display). Used on the admin PIN management page.
    """
    with get_db() as db:
        return db.execute(
            "SELECT id, role, label, created_at FROM pins ORDER BY role, id"
        ).fetchall()


def add_pin(role, pin, label=None):
    """Add a new PIN. Returns the new row's ID."""
    salt = secrets.token_hex(16)
    pin_hash = _hash_pin(pin, salt)
    with get_db() as db:
        cursor = db.execute(
            "INSERT INTO pins (role, pin_hash, salt, label) VALUES (?, ?, ?, ?)",
            (role, pin_hash, salt, label)
        )
        return cursor.lastrowid


def delete_pin(pin_id):
    """
    Delete a PIN by ID. The admin UI should prevent deleting the last admin
    PIN (otherwise you'd be locked out of admin), but we don't enforce that
    here — the route handler checks before calling this.
    """
    with get_db() as db:
        db.execute("DELETE FROM pins WHERE id = ?", (pin_id,))


def update_pin(pin_id, new_pin, label=None):
    """Change an existing PIN's value and optionally its label."""
    salt = secrets.token_hex(16)
    pin_hash = _hash_pin(new_pin, salt)
    with get_db() as db:
        if label is not None:
            db.execute(
                "UPDATE pins SET pin_hash = ?, salt = ?, label = ? WHERE id = ?",
                (pin_hash, salt, label, pin_id)
            )
        else:
            db.execute(
                "UPDATE pins SET pin_hash = ?, salt = ? WHERE id = ?",
                (pin_hash, salt, pin_id)
            )


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

def record_login_attempt(ip, success):
    """
    Log a PIN attempt (pass or fail) for rate-limiting purposes.
    Also cleans up old entries to prevent the table from growing forever.
    """
    now = time.time()
    with get_db() as db:
        db.execute(
            "INSERT INTO login_attempts (ip_address, attempted_at, success) VALUES (?, ?, ?)",
            (ip, now, 1 if success else 0)
        )
        # Purge attempts older than the lockout window — they're no longer
        # relevant for rate-limit decisions and we don't need them for audit.
        cutoff = now - config.LOCKOUT_DURATION_SECONDS
        db.execute("DELETE FROM login_attempts WHERE attempted_at < ?", (cutoff,))


def is_ip_locked_out(ip):
    """
    Check if an IP has exceeded the failed-attempt threshold within the
    lockout window. Returns (is_locked, seconds_remaining).

    We count only failed attempts (success=0) in the window. A successful
    login does NOT reset the counter — this prevents an attacker who knows
    one PIN from using it to reset their attempt count while brute-forcing
    another.
    """
    now = time.time()
    cutoff = now - config.LOCKOUT_DURATION_SECONDS
    with get_db() as db:
        row = db.execute(
            """SELECT COUNT(*) as cnt, MIN(attempted_at) as earliest
               FROM login_attempts
               WHERE ip_address = ? AND attempted_at > ? AND success = 0""",
            (ip, cutoff)
        ).fetchone()
        if row["cnt"] >= config.MAX_PIN_ATTEMPTS:
            # Calculate when the oldest attempt in the window will expire,
            # which is when the IP becomes unblocked.
            seconds_remaining = int(config.LOCKOUT_DURATION_SECONDS - (now - row["earliest"]))
            return True, max(seconds_remaining, 0)
        return False, 0


# ---------------------------------------------------------------------------
# Item CRUD
# ---------------------------------------------------------------------------

def get_all_items():
    """Return all inventory items, ordered by name for easy scanning."""
    with get_db() as db:
        return db.execute(
            "SELECT * FROM items ORDER BY name, source"
        ).fetchall()


def get_item_by_id(item_id):
    """Return a single item by primary key, or None."""
    with get_db() as db:
        return db.execute(
            "SELECT * FROM items WHERE id = ?", (item_id,)
        ).fetchone()


def search_items_by_barcode(barcode):
    """
    Find all items matching a barcode. Returns a list because the same
    barcode can exist under both "Purchased" and "Second Harvest" sources.
    """
    with get_db() as db:
        return db.execute(
            "SELECT * FROM items WHERE barcode = ? ORDER BY source",
            (barcode,)
        ).fetchall()


def search_items_by_name(query):
    """
    Case-insensitive substring search on item name. Used for the manual
    lookup / search UI when a volunteer can't scan a barcode.
    """
    with get_db() as db:
        return db.execute(
            "SELECT * FROM items WHERE name LIKE ? ORDER BY name, source",
            (f"%{query}%",)
        ).fetchall()


def create_item(name, barcode, quantity, weight_per_unit, source):
    """
    Insert a new item. Returns the new item's ID.

    barcode and weight_per_unit can be None. If barcode is provided and
    a row with that (barcode, source) already exists, SQLite's unique
    index will raise an IntegrityError — the caller should catch that
    and redirect to the "add to existing" flow.
    """
    with get_db() as db:
        cursor = db.execute(
            """INSERT INTO items (name, barcode, quantity, weight_per_unit, source)
               VALUES (?, ?, ?, ?, ?)""",
            (name, barcode or None, quantity, weight_per_unit, source)
        )
        return cursor.lastrowid


def update_item(item_id, name, barcode, quantity, weight_per_unit, source):
    """Update all fields on an existing item."""
    with get_db() as db:
        db.execute(
            """UPDATE items
               SET name = ?, barcode = ?, quantity = ?, weight_per_unit = ?,
                   source = ?, updated_at = datetime('now')
               WHERE id = ?""",
            (name, barcode or None, quantity, weight_per_unit, source, item_id)
        )


def adjust_item_quantity(item_id, delta):
    """
    Add delta to an item's quantity (positive for receiving, negative for
    distributing). Allows the quantity to go below zero — the spec says
    to warn but not block, since manual counts won't always reconcile.

    Uses a single UPDATE with arithmetic rather than SELECT-then-UPDATE
    to avoid race conditions when two volunteers adjust the same item
    simultaneously. SQLite serializes writes, so this is atomic.
    """
    with get_db() as db:
        db.execute(
            """UPDATE items
               SET quantity = quantity + ?, updated_at = datetime('now')
               WHERE id = ?""",
            (delta, item_id)
        )
        # Return the new quantity so the caller can warn if it went negative.
        row = db.execute("SELECT quantity FROM items WHERE id = ?", (item_id,)).fetchone()
        return row["quantity"] if row else None


def delete_item(item_id):
    """
    Delete an item and all its distribution records (cascading).
    This is destructive — the admin UI should confirm before calling.
    """
    with get_db() as db:
        db.execute("DELETE FROM items WHERE id = ?", (item_id,))


# ---------------------------------------------------------------------------
# Pantry days and distributions
# ---------------------------------------------------------------------------

def get_or_create_pantry_day(day_date):
    """
    Get (or create) the pantry day record for a given date string (YYYY-MM-DD).
    Returns the pantry_day row. This idempotent design means volunteers don't
    need to explicitly "start" a pantry day — it's created on first use.
    """
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM pantry_days WHERE day_date = ?", (day_date,)
        ).fetchone()
        if row:
            return row
        db.execute(
            "INSERT INTO pantry_days (day_date) VALUES (?)", (day_date,)
        )
        return db.execute(
            "SELECT * FROM pantry_days WHERE day_date = ?", (day_date,)
        ).fetchone()


def list_pantry_days():
    """Return all pantry days, most recent first."""
    with get_db() as db:
        return db.execute(
            "SELECT * FROM pantry_days ORDER BY day_date DESC"
        ).fetchall()


def record_distribution_by_count(pantry_day_id, item_id, new_count, total_weight=None):
    """
    Record a distribution by entering the *remaining* on-hand count after a
    pantry day (i.e. the post-pantry physical inventory). The amount
    distributed is computed as (current on-hand - new_count), and the item's
    on-hand quantity is SET to new_count. This lets staff reconcile the
    physical count and the distribution numbers in a single step.

    The whole read-compute-write happens in one transaction so it's atomic and
    safe under concurrent access (SQLite serializes writes).

    Returns a tuple (quantity_out, new_count, prev_qty):
    - quantity_out: computed amount distributed. Can be negative if the new
      count is higher than the recorded on-hand (e.g. correcting an earlier
      entry, or stock that was received but not yet entered).
    - new_count: the on-hand quantity after this update (== the entered count).
    - prev_qty: the on-hand quantity before this update.
    Returns None if the item doesn't exist.
    """
    with get_db() as db:
        row = db.execute(
            "SELECT quantity FROM items WHERE id = ?", (item_id,)
        ).fetchone()
        if row is None:
            return None
        prev_qty = row["quantity"]
        quantity_out = prev_qty - new_count

        # Upsert the distribution record for this item/day. If one already
        # exists (incremental entry, or a correction), add to its totals
        # rather than creating a duplicate — same semantics as before, so a
        # re-count for the same item accumulates correctly. With the absolute
        # SET below, the stored quantity_out always reflects
        # (starting on-hand - latest count) as long as no stock was received
        # in between.
        existing = db.execute(
            """SELECT id, total_weight as existing_weight
               FROM distributions
               WHERE pantry_day_id = ? AND item_id = ?""",
            (pantry_day_id, item_id)
        ).fetchone()

        if existing:
            new_weight = existing["existing_weight"]
            if total_weight is not None:
                new_weight = (existing["existing_weight"] or 0) + total_weight

            db.execute(
                """UPDATE distributions
                   SET quantity_out = quantity_out + ?, total_weight = ?
                   WHERE id = ?""",
                (quantity_out, new_weight, existing["id"])
            )
        else:
            db.execute(
                """INSERT INTO distributions (pantry_day_id, item_id, quantity_out, total_weight)
                   VALUES (?, ?, ?, ?)""",
                (pantry_day_id, item_id, quantity_out, total_weight)
            )

        # SET on-hand to the counted value (absolute), not a relative
        # decrement — the count *is* the new truth after a physical inventory.
        db.execute(
            """UPDATE items
               SET quantity = ?, updated_at = datetime('now')
               WHERE id = ?""",
            (new_count, item_id)
        )
        return (quantity_out, new_count, prev_qty)


def get_distributions_for_day(pantry_day_id):
    """
    Get all distribution records for a pantry day, joined with item details
    for display. Returns rows with item name, source, barcode, quantities.
    """
    with get_db() as db:
        return db.execute(
            """SELECT d.*, i.name, i.barcode, i.source, i.weight_per_unit
               FROM distributions d
               JOIN items i ON d.item_id = i.id
               WHERE d.pantry_day_id = ?
               ORDER BY i.name, i.source""",
            (pantry_day_id,)
        ).fetchall()


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def get_report_data(start_date, end_date):
    """
    Generate report data for a date range (inclusive). Returns a list of
    rows with item details and aggregated distribution totals.

    The GROUP BY produces one row per (item, source) combination, summing
    all distributions in the date range. This matches the reporting
    requirement: totals broken down by item and by source.
    """
    with get_db() as db:
        return db.execute(
            """SELECT i.name, i.barcode, i.source, i.weight_per_unit,
                      SUM(d.quantity_out) as total_quantity,
                      SUM(d.total_weight) as total_weight
               FROM distributions d
               JOIN pantry_days pd ON d.pantry_day_id = pd.id
               JOIN items i ON d.item_id = i.id
               WHERE pd.day_date >= ? AND pd.day_date <= ?
               GROUP BY d.item_id
               ORDER BY i.source, i.name""",
            (start_date, end_date)
        ).fetchall()


def get_report_summary(start_date, end_date):
    """
    Aggregate totals by source for the report header. Returns rows like:
    [{"source": "Purchased", "total_quantity": 150, "total_weight": 2400.0},
     {"source": "Second Harvest", "total_quantity": 80, "total_weight": 1200.0}]
    """
    with get_db() as db:
        return db.execute(
            """SELECT i.source,
                      SUM(d.quantity_out) as total_quantity,
                      SUM(d.total_weight) as total_weight
               FROM distributions d
               JOIN pantry_days pd ON d.pantry_day_id = pd.id
               JOIN items i ON d.item_id = i.id
               WHERE pd.day_date >= ? AND pd.day_date <= ?
               GROUP BY i.source
               ORDER BY i.source""",
            (start_date, end_date)
        ).fetchall()
