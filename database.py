"""
Data access layer.

PantryStock — inventory tracking for small food pantries.
Copyright (C) 2026 The Starving Martian.
Licensed under the GNU AGPL v3.0 only. See the LICENSE file.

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
import logging
import secrets
import time
import os
from contextlib import contextmanager
from datetime import datetime, date

import config

# Propagates to the root logger, so this lands in the web server's error log
# (Passenger/Gunicorn stderr). It deliberately does not go through app.logger:
# database.py must stay importable without Flask.
logger = logging.getLogger(__name__)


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

    # Databases created before sources were configurable have a CHECK
    # constraint baked into the items table that only allows the two original
    # source names. SQLite can't drop a CHECK with ALTER TABLE, so this
    # rebuilds the table once (own connection, FKs off) before anything else
    # touches the schema.
    _drop_items_source_check()

    with get_db() as db:
        # --- Categories ---
        # Categories are defined in the app (not hard-coded) so the pantry can
        # organise items however they like — "Canned Vegetables", "Pasta",
        # "Baby Food", etc. Each category carries a target_level: the number of
        # items the pantry wants to keep on hand across that category. The
        # shopping-list report compares current stock against this target to
        # work out how much to buy.
        db.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                target_level INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # --- Sources ---
        # Where stock comes from ("Purchased", "Second Harvest", "TEFAP"...).
        # Originally hard-coded to two values; now app-defined so the pantry
        # can add government commodities or split donation streams without a
        # code change. deduct_priority orders the distribution rollover —
        # lower numbers are drawn down first. active=0 hides a source from
        # the receiving forms without touching historical data.
        db.execute("""
            CREATE TABLE IF NOT EXISTS sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                deduct_priority INTEGER NOT NULL DEFAULT 100,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # --- Racks ---
        # The storage locations stock physically lives on ("A3", "Freezer 2").
        # shelving_unit on items used to be free text typed into every form,
        # which drifted into near-duplicates ("Freezer 2" / "freezer2"). The
        # admin now maintains the canonical list here and the item forms offer
        # it as a dropdown, with a type-it-in escape hatch for one-offs.
        # active=0 retires a rack from the dropdowns without rewriting the
        # items still assigned to it.
        db.execute("""
            CREATE TABLE IF NOT EXISTS racks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                sort_order INTEGER NOT NULL DEFAULT 100,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # --- Items table ---
        # Each row is a unique (barcode, source) combination. Two rows can
        # share the same barcode if one is "Purchased" and the other is
        # "Second Harvest" — the pantry needs to track these separately for
        # reporting to funders. Those two rows are treated as the *same
        # logical product* for grouping, rollover deductions, and category
        # totals (matched by barcode, or by name when there's no barcode).
        #
        # barcode is nullable because donated items (e.g., homemade snack
        # packs) won't have one. For those, we generate a placeholder ID
        # on creation so they can still be looked up and edited.
        #
        # weight_per_unit is in ounces. We standardise on oz because most
        # pantry items are labeled in oz; lbs can be derived by dividing
        # by 16 in reports. Nullable because not all items have a
        # meaningful weight (e.g., "1 box of assorted canned goods").
        #
        # category_id is nullable — an item may be uncategorised. ON DELETE
        # SET NULL so removing a category doesn't destroy inventory rows.
        #
        # source is a name from the sources table, stored as text rather than
        # a foreign key so renaming/deactivating a source can't orphan
        # inventory rows. The routes validate it against the sources table.
        db.execute("""
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                barcode TEXT,
                quantity INTEGER NOT NULL DEFAULT 0,
                weight_per_unit REAL,
                source TEXT NOT NULL,
                category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # Migration for databases created before category_id existed. SQLite
        # can't do "ADD COLUMN IF NOT EXISTS", so we attempt it and swallow the
        # "duplicate column" error on databases that already have it.
        try:
            db.execute(
                "ALTER TABLE items ADD COLUMN category_id INTEGER "
                "REFERENCES categories(id) ON DELETE SET NULL"
            )
        except sqlite3.OperationalError:
            pass

        # earliest_expiration (YYYY-MM-DD) drives the "expiring soon" report.
        # It's a single coarse date per item — the soonest-to-expire stock on
        # the shelf — not per-lot tracking, which would need a bigger model.
        try:
            db.execute("ALTER TABLE items ADD COLUMN earliest_expiration TEXT")
        except sqlite3.OperationalError:
            pass

        # shelving_unit (free-text location like "A3" or "Freezer 2") records
        # where an item physically lives so the Distribute page can be walked
        # one shelf at a time. Nullable — most existing items won't have one
        # until staff fill it in via the edit/receive forms.
        try:
            db.execute("ALTER TABLE items ADD COLUMN shelving_unit TEXT")
        except sqlite3.OperationalError:
            pass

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
        #
        # households_served / individuals_served are the headline numbers
        # nearly every food-pantry grant asks for. They're entered by staff
        # on the Distribute page, nullable because older days won't have them.
        db.execute("""
            CREATE TABLE IF NOT EXISTS pantry_days (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day_date TEXT NOT NULL UNIQUE,
                notes TEXT,
                households_served INTEGER,
                individuals_served INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # Migrations for databases created before the served counts existed.
        for column in ("households_served", "individuals_served"):
            try:
                db.execute(f"ALTER TABLE pantry_days ADD COLUMN {column} INTEGER")
            except sqlite3.OperationalError:
                pass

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

        # --- Receipts ---
        # One row per receiving event. Distributions have always been recorded
        # as events, but receiving used to just bump items.quantity — which
        # made "how much did we receive from Second Harvest this quarter?"
        # unanswerable. total_weight is captured at receipt time (quantity ×
        # weight_per_unit, when known) so later edits to the item's weight
        # don't rewrite history.
        db.execute("""
            CREATE TABLE IF NOT EXISTS receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                received_date TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                total_weight REAL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # --- Adjustments ---
        # Stock corrections that are neither receiving nor distribution:
        # spoilage, expired product pulled from the shelf, damage, miscounts.
        # quantity_change is signed (negative = stock removed). Tracking the
        # reason separately from distributions keeps waste out of the "food
        # given to neighbors" numbers and feeds the waste report.
        db.execute("""
            CREATE TABLE IF NOT EXISTS adjustments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                adjusted_date TEXT NOT NULL,
                quantity_change INTEGER NOT NULL,
                reason TEXT NOT NULL,
                notes TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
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

        # Seed the two original sources if the table is empty (first run or
        # first run after the configurable-sources upgrade). Second Harvest
        # gets the lower priority number so donated stock is drawn down first,
        # preserving the app's original rollover behaviour.
        cursor = db.execute("SELECT COUNT(*) as cnt FROM sources")
        if cursor.fetchone()["cnt"] == 0:
            db.execute(
                "INSERT INTO sources (name, deduct_priority) VALUES (?, ?)",
                ("Second Harvest", 10)
            )
            db.execute(
                "INSERT INTO sources (name, deduct_priority) VALUES (?, ?)",
                ("Purchased", 20)
            )

        # Adopt any source names present on items but missing from the sources
        # table (defensive — e.g. a hand-edited database), so every item's
        # source is always resolvable.
        db.execute("""
            INSERT INTO sources (name, deduct_priority)
            SELECT DISTINCT source, 100 FROM items
            WHERE source NOT IN (SELECT name FROM sources)
        """)

        # Seed the rack list from whatever locations staff already typed into
        # items, so the dropdown is populated on the first run after this
        # upgrade instead of starting empty. Runs every startup (it's a no-op
        # once every location is known), which also adopts any one-off
        # location typed into an item form later.
        db.execute("""
            INSERT INTO racks (name)
            SELECT DISTINCT TRIM(shelving_unit) FROM items
            WHERE shelving_unit IS NOT NULL AND TRIM(shelving_unit) != ''
              AND TRIM(shelving_unit) NOT IN (SELECT name FROM racks)
        """)


def _drop_items_source_check():
    """
    One-time migration: rebuild the items table without the original
    CHECK(source IN ('Purchased', 'Second Harvest')) constraint, so new
    sources defined in the sources table can actually be used.

    SQLite can't drop a CHECK constraint in place, so this is the standard
    create-copy-drop-rename dance. It runs on its own connection with foreign
    keys OFF (dropping the old table would otherwise violate the FKs pointing
    at it from distributions) and in one transaction so a crash mid-way leaves
    the original table intact. No-op on databases that were created without
    the CHECK, so it's safe to call on every startup.
    """
    conn = sqlite3.connect(config.DATABASE_PATH, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='items'"
        ).fetchone()
        if row is None or "CHECK" not in (row["sql"] or ""):
            return

        # Copy whichever optional columns this database has already grown.
        existing = {r["name"] for r in conn.execute("PRAGMA table_info(items)")}
        columns = ["id", "name", "barcode", "quantity", "weight_per_unit",
                   "source", "created_at", "updated_at"]
        extra_defs = ""
        if "category_id" in existing:
            columns.append("category_id")
            extra_defs += ",\n                category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL"
        if "earliest_expiration" in existing:
            columns.append("earliest_expiration")
            extra_defs += ",\n                earliest_expiration TEXT"
        if "shelving_unit" in existing:
            columns.append("shelving_unit")
            extra_defs += ",\n                shelving_unit TEXT"
        column_list = ", ".join(columns)

        conn.isolation_level = None  # manual transaction control
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN")
        conn.execute(f"""
            CREATE TABLE items_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                barcode TEXT,
                quantity INTEGER NOT NULL DEFAULT 0,
                weight_per_unit REAL,
                source TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')){extra_defs}
            )
        """)
        conn.execute(
            f"INSERT INTO items_new ({column_list}) SELECT {column_list} FROM items"
        )
        conn.execute("DROP TABLE items")
        conn.execute("ALTER TABLE items_new RENAME TO items")
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_items_barcode_source
            ON items(barcode, source)
            WHERE barcode IS NOT NULL
        """)
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.OperationalError:
            pass
        raise
    finally:
        conn.close()


def _seed_default_pins(db):
    """
    Insert the default volunteer and admin PINs on first run. These come
    from config (which reads from environment variables), so they can be
    set before first deploy without editing code.

    PINs published in this repository are refused outside development: seeding
    only runs while the pins table is empty, so a publicly known PIN written
    here could not afterwards be corrected by setting the environment variable
    that was supposed to prevent it. Leaving the table empty keeps that fix
    working, and security.py turns the empty table into a 503 page explaining
    what to set. See security.seeding_published_defaults_is_allowed().
    """
    # Imported here rather than at module scope: security.py reads this module,
    # and a top-level import either way round would be circular.
    import security

    requested = [("volunteer", config.DEFAULT_VOLUNTEER_PIN),
                 ("admin", config.DEFAULT_ADMIN_PIN)]

    if not security.seeding_published_defaults_is_allowed():
        published = config.PUBLISHED_DEFAULT_PINS
        refused = [role for role, pin in requested if pin == published.get(role)]
        if refused:
            logger.warning(
                "Refusing to create a PIN for %s: the configured value is a "
                "default published in PantryStock's README. Set %s to values "
                "of your own and restart.",
                " and ".join(refused),
                " and ".join(
                    "DEFAULT_%s_PIN" % role.upper() for role in refused
                ),
            )
            requested = [
                (role, pin) for role, pin in requested if role not in refused
            ]

    for role, pin in requested:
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
# Sources
# ---------------------------------------------------------------------------

def get_all_sources():
    """
    Return every source, active or not, ordered by deduction priority.
    Used by the admin Sources page and anywhere historical data may carry a
    deactivated source name.
    """
    with get_db() as db:
        return db.execute(
            "SELECT * FROM sources ORDER BY deduct_priority, name"
        ).fetchall()


def get_active_sources():
    """Return only active sources (the ones offered on receiving forms)."""
    with get_db() as db:
        return db.execute(
            "SELECT * FROM sources WHERE active = 1 ORDER BY deduct_priority, name"
        ).fetchall()


def get_source_names():
    """Set of all known source names (for validating form input)."""
    with get_db() as db:
        rows = db.execute("SELECT name FROM sources").fetchall()
        return {row["name"] for row in rows}


def add_source(name, deduct_priority):
    """Create a source. Name must be unique. Returns the new id."""
    with get_db() as db:
        cursor = db.execute(
            "INSERT INTO sources (name, deduct_priority) VALUES (?, ?)",
            (name, deduct_priority)
        )
        return cursor.lastrowid


def update_source(source_id, name, deduct_priority, active):
    """
    Rename a source and/or change its priority or active flag. Renaming
    also rewrites the name on items, receipts and adjustments live through
    items, so history follows the rename (items store the name as text).
    """
    with get_db() as db:
        old = db.execute(
            "SELECT name FROM sources WHERE id = ?", (source_id,)
        ).fetchone()
        db.execute(
            "UPDATE sources SET name = ?, deduct_priority = ?, active = ? WHERE id = ?",
            (name, deduct_priority, 1 if active else 0, source_id)
        )
        if old and old["name"] != name:
            db.execute(
                "UPDATE items SET source = ? WHERE source = ?",
                (name, old["name"])
            )


def count_items_for_source(name):
    """How many item rows use this source (guards deletion)."""
    with get_db() as db:
        row = db.execute(
            "SELECT COUNT(*) AS cnt FROM items WHERE source = ?", (name,)
        ).fetchone()
        return row["cnt"]


def delete_source(source_id):
    """
    Delete a source. The route only allows this when no items use it —
    otherwise the admin should deactivate instead so history keeps meaning.
    """
    with get_db() as db:
        db.execute("DELETE FROM sources WHERE id = ?", (source_id,))


def _source_priority_map(db):
    """Map of source name → deduct_priority for ordering rollover deductions."""
    rows = db.execute("SELECT name, deduct_priority FROM sources").fetchall()
    return {row["name"]: row["deduct_priority"] for row in rows}


# ---------------------------------------------------------------------------
# Racks (storage locations)
# ---------------------------------------------------------------------------

def get_all_racks():
    """
    Return every rack, active or not, in walking order (sort_order then name).
    Used by the admin Racks page, which needs to see retired racks too.
    """
    with get_db() as db:
        return db.execute(
            "SELECT * FROM racks ORDER BY sort_order, name"
        ).fetchall()


def get_active_racks():
    """Return only active racks — the ones offered in the item-form dropdowns."""
    with get_db() as db:
        return db.execute(
            "SELECT * FROM racks WHERE active = 1 ORDER BY sort_order, name"
        ).fetchall()


def add_rack(name, sort_order=100):
    """Create a rack. Name must be unique. Returns the new id."""
    with get_db() as db:
        cursor = db.execute(
            "INSERT INTO racks (name, sort_order) VALUES (?, ?)",
            (name, sort_order)
        )
        return cursor.lastrowid


def update_rack(rack_id, name, sort_order, active):
    """
    Rename a rack and/or change its order or active flag. A rename rewrites
    shelving_unit on every item that pointed at the old name (items store the
    location as text), so relabelling a shelf doesn't strand inventory.
    """
    with get_db() as db:
        old = db.execute(
            "SELECT name FROM racks WHERE id = ?", (rack_id,)
        ).fetchone()
        db.execute(
            "UPDATE racks SET name = ?, sort_order = ?, active = ? WHERE id = ?",
            (name, sort_order, 1 if active else 0, rack_id)
        )
        if old and old["name"] != name:
            db.execute(
                "UPDATE items SET shelving_unit = ? WHERE shelving_unit = ?",
                (name, old["name"])
            )


def count_items_for_rack(name):
    """How many item rows sit on this rack (guards deletion)."""
    with get_db() as db:
        row = db.execute(
            "SELECT COUNT(*) AS cnt FROM items WHERE shelving_unit = ?", (name,)
        ).fetchone()
        return row["cnt"]


def delete_rack(rack_id):
    """
    Delete a rack. The route only allows this when no items are on it —
    otherwise the admin should deactivate it instead.
    """
    with get_db() as db:
        db.execute("DELETE FROM racks WHERE id = ?", (rack_id,))


# ---------------------------------------------------------------------------
# Item CRUD
# ---------------------------------------------------------------------------

def get_all_items():
    """
    Return all inventory items, ordered by name for easy scanning. Each row
    includes the resolved category name (or NULL) via a LEFT JOIN so the
    inventory list can show it without a second query.
    """
    with get_db() as db:
        return db.execute(
            """SELECT i.*, c.name AS category_name
               FROM items i
               LEFT JOIN categories c ON i.category_id = c.id
               ORDER BY i.name, i.source"""
        ).fetchall()


def get_item_by_id(item_id):
    """Return a single item by primary key, or None."""
    with get_db() as db:
        return db.execute(
            """SELECT i.*, c.name AS category_name
               FROM items i
               LEFT JOIN categories c ON i.category_id = c.id
               WHERE i.id = ?""",
            (item_id,)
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


def create_item(name, barcode, quantity, weight_per_unit, source, category_id=None,
                earliest_expiration=None, shelving_unit=None):
    """
    Insert a new item. Returns the new item's ID.

    barcode, weight_per_unit, category_id, earliest_expiration and
    shelving_unit can be None. If barcode is provided and a row with that
    (barcode, source) already exists, SQLite's unique index will raise an
    IntegrityError — the caller should catch that and redirect to the
    "add to existing" flow.
    """
    with get_db() as db:
        cursor = db.execute(
            """INSERT INTO items (name, barcode, quantity, weight_per_unit, source,
                                  category_id, earliest_expiration, shelving_unit)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (name, barcode or None, quantity, weight_per_unit, source,
             category_id, earliest_expiration or None, shelving_unit or None)
        )
        return cursor.lastrowid


def update_item(item_id, name, barcode, quantity, weight_per_unit, source,
                category_id=None, earliest_expiration=None, shelving_unit=None):
    """Update all fields on an existing item."""
    with get_db() as db:
        db.execute(
            """UPDATE items
               SET name = ?, barcode = ?, quantity = ?, weight_per_unit = ?,
                   source = ?, category_id = ?, earliest_expiration = ?,
                   shelving_unit = ?, updated_at = datetime('now')
               WHERE id = ?""",
            (name, barcode or None, quantity, weight_per_unit, source,
             category_id, earliest_expiration or None, shelving_unit or None,
             item_id)
        )


def update_item_expiration_if_earlier(item_id, expiration):
    """
    Set an item's earliest_expiration from a receiving entry, but only if the
    item has no date yet or the new stock expires sooner. The stored date
    tracks the soonest-to-expire stock on the shelf; when old stock rotates
    out, staff clear or bump the date on the Edit page.
    """
    if not expiration:
        return
    with get_db() as db:
        db.execute(
            """UPDATE items
               SET earliest_expiration = ?, updated_at = datetime('now')
               WHERE id = ? AND (earliest_expiration IS NULL
                                 OR earliest_expiration > ?)""",
            (expiration, item_id, expiration)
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
# Categories
# ---------------------------------------------------------------------------

def get_all_categories():
    """
    Return all categories with a live count of how many items each holds and
    the current total on-hand stock across those items (both sources). Ordered
    by name for a stable admin list.
    """
    with get_db() as db:
        return db.execute(
            """SELECT c.id, c.name, c.target_level, c.created_at,
                      COUNT(i.id) AS item_count,
                      COALESCE(SUM(i.quantity), 0) AS current_stock
               FROM categories c
               LEFT JOIN items i ON i.category_id = c.id
               GROUP BY c.id
               ORDER BY c.name"""
        ).fetchall()


def get_category(category_id):
    """Return a single category by id, or None."""
    with get_db() as db:
        return db.execute(
            "SELECT * FROM categories WHERE id = ?", (category_id,)
        ).fetchone()


def add_category(name, target_level):
    """Create a category. Returns the new id. Name must be unique."""
    with get_db() as db:
        cursor = db.execute(
            "INSERT INTO categories (name, target_level) VALUES (?, ?)",
            (name, target_level)
        )
        return cursor.lastrowid


def update_category(category_id, name, target_level):
    """Rename a category and/or change its target level."""
    with get_db() as db:
        db.execute(
            "UPDATE categories SET name = ?, target_level = ? WHERE id = ?",
            (name, target_level, category_id)
        )


def delete_category(category_id):
    """
    Delete a category. Items previously in it keep existing — their
    category_id is set to NULL by the ON DELETE SET NULL foreign key, so no
    inventory is lost, the items just become uncategorised.
    """
    with get_db() as db:
        db.execute("DELETE FROM categories WHERE id = ?", (category_id,))


# ---------------------------------------------------------------------------
# Logical product grouping (source rollover)
# ---------------------------------------------------------------------------
#
# Storage keeps one row per (item, source), but for distribution the pantry
# thinks in terms of a single physical product whose stock happens to come
# from two sources. Two rows are the "same product" when they share a barcode,
# or — for donated items without one — when they share an exact name. These
# helpers collapse the rows into products and split a deduction across the
# sources, Second Harvest first by default, rolling the overflow into the
# other source.

def _group_key(row):
    """
    Key that identifies which logical product an item row belongs to.
    Barcode when present (a scanned product), otherwise the name (donated
    items without a barcode). The name is lowercased so casing differences
    don't split a product in two.
    """
    if row["barcode"]:
        return ("barcode", row["barcode"])
    return ("name", (row["name"] or "").lower())


def get_item_groups():
    """
    Return inventory collapsed into logical products for the distribute page.

    Each group is a dict:
        {
          "rep_id": <id of a representative row to pass back in the form>,
          "name": <display name>,
          "barcode": <barcode or None>,
          "category_name": <category or None>,
          "shelving_unit": <where it's stored, or None>,
          "total_quantity": <sum across sources>,
          "sources": {"Second Harvest": qty, "Purchased": qty, ...},
        }

    Groups are ordered by name. The representative id lets the form identify
    the product with a single value; the server re-derives the full group
    from it when recording a distribution.
    """
    items = get_all_items()
    with get_db() as db:
        priority = _source_priority_map(db)
    groups = {}
    rep_priority = {}
    for row in items:
        key = _group_key(row)
        g = groups.get(key)
        row_priority = priority.get(row["source"], 999)
        if g is None:
            g = {
                "rep_id": row["id"],
                "name": row["name"],
                "barcode": row["barcode"],
                "category_name": row["category_name"],
                "shelving_unit": row["shelving_unit"],
                "total_quantity": 0,
                "sources": {},
            }
            groups[key] = g
            rep_priority[key] = row_priority
        g["total_quantity"] += row["quantity"]
        # A product's source rows sit mixed on one shelf, so any non-empty
        # shelving_unit in the group identifies where the whole product lives.
        if not g["shelving_unit"] and row["shelving_unit"]:
            g["shelving_unit"] = row["shelving_unit"]
        # Sum in case name-matching ever yields two rows of the same source.
        g["sources"][row["source"]] = g["sources"].get(row["source"], 0) + row["quantity"]
        # Prefer the highest-priority source's row as the representative so
        # the default deduction source is always resolvable from rep_id alone.
        if row_priority < rep_priority[key]:
            g["rep_id"] = row["id"]
            rep_priority[key] = row_priority
    return sorted(groups.values(), key=lambda g: g["name"].lower())


def _get_group_rows(db, item):
    """
    Given one item row, return every row in its logical product group,
    ordered by each source's deduct_priority (lowest first) for stable
    allocation.
    """
    if item["barcode"]:
        rows = db.execute(
            "SELECT * FROM items WHERE barcode = ?", (item["barcode"],)
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM items WHERE barcode IS NULL AND lower(name) = ?",
            ((item["name"] or "").lower(),)
        ).fetchall()
    priority = _source_priority_map(db)
    return sorted(rows, key=lambda r: (priority.get(r["source"], 999), r["source"]))


def _allocate_deduction(distributed, ordered_rows):
    """
    Split a total `distributed` quantity across the group's rows, which are
    already ordered by deduction priority (highest priority first).

    Returns a list of [row, quantity_out] pairs.

    - When distributed > 0: take from each row up to its on-hand, spilling the
      remainder into the next row. The last (lowest-priority) row absorbs
      whatever is left, so it can go negative if the whole product was
      over-distributed — matching the existing "counts can exceed on-hand"
      behaviour, which the caller surfaces as a warning.
    - When distributed <= 0 (a correction that *adds* stock back, or no
      change): the whole amount goes onto the highest-priority row.
    """
    allocations = [[row, 0] for row in ordered_rows]
    if not allocations:
        return allocations
    if distributed <= 0:
        allocations[0][1] = distributed
        return allocations

    remaining = distributed
    last = len(allocations) - 1
    for idx, pair in enumerate(allocations):
        row = pair[0]
        if idx == last:
            pair[1] = remaining
            remaining = 0
        else:
            take = min(remaining, max(row["quantity"], 0))
            pair[1] = take
            remaining -= take
    return allocations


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


def get_pantry_day_by_date(day_date):
    """Return the pantry day row for a date, or None (never creates one)."""
    with get_db() as db:
        return db.execute(
            "SELECT * FROM pantry_days WHERE day_date = ?", (day_date,)
        ).fetchone()


def update_pantry_day_details(pantry_day_id, households_served,
                              individuals_served, notes):
    """
    Save the day's headline numbers — households and individuals served —
    plus free-form notes. These are the figures grant reports lead with, so
    they're captured on the same page where distributions are entered.
    """
    with get_db() as db:
        db.execute(
            """UPDATE pantry_days
               SET households_served = ?, individuals_served = ?, notes = ?
               WHERE id = ?""",
            (households_served, individuals_served, notes, pantry_day_id)
        )


# ---------------------------------------------------------------------------
# Receipts (received-stock log)
# ---------------------------------------------------------------------------

def record_receipt(item_id, quantity, received_date, total_weight=None):
    """
    Log a receiving event. If total_weight isn't supplied, it's computed from
    the item's current weight_per_unit (when known) and stored on the receipt,
    so the historical record survives later edits to the item.
    """
    with get_db() as db:
        if total_weight is None:
            row = db.execute(
                "SELECT weight_per_unit FROM items WHERE id = ?", (item_id,)
            ).fetchone()
            if row and row["weight_per_unit"]:
                total_weight = quantity * row["weight_per_unit"]
        db.execute(
            """INSERT INTO receipts (item_id, received_date, quantity, total_weight)
               VALUES (?, ?, ?, ?)""",
            (item_id, received_date, quantity, total_weight)
        )


def get_received_data(start_date, end_date):
    """
    Received-stock detail for a date range: one row per item with summed
    quantities and weights. Mirrors get_report_data for the receiving side.
    """
    with get_db() as db:
        return db.execute(
            """SELECT i.name, i.barcode, i.source,
                      SUM(r.quantity) AS total_quantity,
                      SUM(r.total_weight) AS total_weight
               FROM receipts r
               JOIN items i ON r.item_id = i.id
               WHERE r.received_date >= ? AND r.received_date <= ?
               GROUP BY r.item_id
               ORDER BY i.source, i.name""",
            (start_date, end_date)
        ).fetchall()


def get_received_summary(start_date, end_date):
    """Received-stock totals by source for a date range."""
    with get_db() as db:
        return db.execute(
            """SELECT i.source,
                      SUM(r.quantity) AS total_quantity,
                      SUM(r.total_weight) AS total_weight
               FROM receipts r
               JOIN items i ON r.item_id = i.id
               WHERE r.received_date >= ? AND r.received_date <= ?
               GROUP BY i.source
               ORDER BY i.source""",
            (start_date, end_date)
        ).fetchall()


def get_received_by_source_category(start_date, end_date):
    """
    Received-stock totals for a date range grouped by source and category —
    the raw rows behind the monthly receiving report. unweighed_quantity
    counts units received with no recorded weight, so the report can flag
    that the pound totals undercount.
    """
    with get_db() as db:
        return db.execute(
            """SELECT i.source,
                      COALESCE(c.name, 'Uncategorized') AS category,
                      SUM(r.quantity) AS total_quantity,
                      SUM(r.total_weight) AS total_weight,
                      SUM(CASE WHEN r.total_weight IS NULL THEN r.quantity
                               ELSE 0 END) AS unweighed_quantity
               FROM receipts r
               JOIN items i ON r.item_id = i.id
               LEFT JOIN categories c ON i.category_id = c.id
               WHERE r.received_date >= ? AND r.received_date <= ?
               GROUP BY i.source, category
               ORDER BY i.source, category""",
            (start_date, end_date)
        ).fetchall()


def get_recent_receipts(limit=300):
    """
    Recent receiving events with their item's name/source, newest first.
    Backs the receiving log, where a mis-entered received date can be fixed
    after the fact (e.g. a delivery logged under today's date that actually
    arrived last week).
    """
    with get_db() as db:
        return db.execute(
            """SELECT r.id, r.received_date, r.quantity, r.total_weight,
                      r.created_at, i.name, i.source, i.barcode
               FROM receipts r
               JOIN items i ON r.item_id = i.id
               ORDER BY r.received_date DESC, r.created_at DESC, r.id DESC
               LIMIT ?""",
            (limit,)
        ).fetchall()


def get_receipt_by_id(receipt_id):
    """Return a single receipt row (with its item's name/source), or None."""
    with get_db() as db:
        return db.execute(
            """SELECT r.id, r.received_date, r.quantity, r.total_weight,
                      i.name, i.source
               FROM receipts r
               JOIN items i ON r.item_id = i.id
               WHERE r.id = ?""",
            (receipt_id,)
        ).fetchone()


def update_receipt_date(receipt_id, received_date):
    """Correct the received_date on an already-logged receipt."""
    with get_db() as db:
        db.execute(
            "UPDATE receipts SET received_date = ? WHERE id = ?",
            (received_date, receipt_id)
        )


# ---------------------------------------------------------------------------
# Adjustments (waste / corrections)
# ---------------------------------------------------------------------------

# Reason codes offered in the UI. "Other" is a catch-all; the notes field
# carries the specifics. Kept here so the route and report share one list.
ADJUSTMENT_REASONS = ["Spoilage", "Expired", "Damaged", "Miscount", "Other"]


def record_adjustment(item_id, quantity_change, reason, notes, adjusted_date):
    """
    Apply a signed stock adjustment (negative = removed) and log why.
    The quantity update and the log row are one transaction so the audit
    trail can't drift from the actual stock level. Returns the new quantity.
    """
    with get_db() as db:
        db.execute(
            """INSERT INTO adjustments (item_id, adjusted_date, quantity_change,
                                        reason, notes)
               VALUES (?, ?, ?, ?, ?)""",
            (item_id, adjusted_date, quantity_change, reason, notes)
        )
        db.execute(
            """UPDATE items
               SET quantity = quantity + ?, updated_at = datetime('now')
               WHERE id = ?""",
            (quantity_change, item_id)
        )
        row = db.execute(
            "SELECT quantity FROM items WHERE id = ?", (item_id,)
        ).fetchone()
        return row["quantity"] if row else None


def get_adjustments(start_date, end_date):
    """Adjustment detail rows for a date range, newest first."""
    with get_db() as db:
        return db.execute(
            """SELECT a.*, i.name, i.barcode, i.source, i.weight_per_unit
               FROM adjustments a
               JOIN items i ON a.item_id = i.id
               WHERE a.adjusted_date >= ? AND a.adjusted_date <= ?
               ORDER BY a.adjusted_date DESC, a.id DESC""",
            (start_date, end_date)
        ).fetchall()


def get_adjustment_summary(start_date, end_date):
    """
    Totals by reason for a date range. quantity_removed counts only stock
    taken off the shelf (the waste number); net_change includes add-backs
    such as miscount corrections.
    """
    with get_db() as db:
        return db.execute(
            """SELECT reason,
                      COUNT(*) AS entry_count,
                      SUM(CASE WHEN quantity_change < 0
                               THEN -quantity_change ELSE 0 END) AS quantity_removed,
                      SUM(quantity_change) AS net_change
               FROM adjustments
               WHERE adjusted_date >= ? AND adjusted_date <= ?
               GROUP BY reason
               ORDER BY quantity_removed DESC""",
            (start_date, end_date)
        ).fetchall()


def _upsert_distribution(db, pantry_day_id, item_id, quantity_out, total_weight):
    """
    Insert or accumulate a distribution record for one item on one pantry day.

    If a record already exists (incremental entry or a correction), add to its
    totals rather than creating a duplicate. Skips writing entirely when there
    is nothing to record (zero quantity and no weight) so we don't litter the
    day with empty rows for the non-deducted source of a product.
    """
    if quantity_out == 0 and not total_weight:
        return
    existing = db.execute(
        """SELECT id, total_weight AS existing_weight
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


def record_distribution_by_count(pantry_day_id, rep_item_id, new_count,
                                 priority_source="Second Harvest", total_weight=None):
    """
    Record a distribution for a whole *product* by entering its remaining
    on-hand count after a pantry day (the post-pantry physical inventory).

    A product may hold stock from two sources (Second Harvest + Purchased) that
    sit mixed on the shelf, so the count is entered once for the product as a
    whole. The amount distributed is computed as (combined on-hand - new_count)
    and then deducted from the sources one at a time: `priority_source` first
    (Second Harvest by default), rolling any overflow into the other source.
    This keeps donated (Second Harvest) stock drawn down first while still
    reconciling the physical count in a single step.

    A separate distribution record is written per source so grant reports keep
    their by-source breakdown. total_weight, if given, is split across the
    sources in proportion to how much each contributed.

    The whole read-compute-write happens in one transaction so it's atomic and
    safe under concurrent access (SQLite serializes writes).

    Returns a tuple (quantity_out, new_count, prev_qty):
    - quantity_out: total amount distributed across the product. Negative if
      the new count exceeds combined on-hand (a correction that adds stock).
    - new_count: the product's combined on-hand after this update.
    - prev_qty: the product's combined on-hand before this update.
    Returns None if the representative item doesn't exist.
    """
    with get_db() as db:
        rep = db.execute(
            "SELECT * FROM items WHERE id = ?", (rep_item_id,)
        ).fetchone()
        if rep is None:
            return None

        rows = _get_group_rows(db, rep)
        # Order rows so the chosen priority source is drawn down first; the
        # rest follow their configured deduct_priority (the rows arrive from
        # _get_group_rows already in that order, and Python's sort is stable).
        ordered = sorted(
            rows, key=lambda r: 0 if r["source"] == priority_source else 1
        )
        prev_qty = sum(r["quantity"] for r in ordered)
        quantity_out = prev_qty - new_count

        allocations = _allocate_deduction(quantity_out, ordered)

        # Split weight in proportion to each source's positive contribution.
        positive_total = sum(q for _, q in allocations if q > 0)

        for row, qty_out in allocations:
            weight_share = None
            if total_weight is not None:
                if positive_total > 0:
                    weight_share = total_weight * (qty_out / positive_total) if qty_out > 0 else None
                else:
                    # No positive deductions (a pure add-back) — attach the
                    # whole weight to the priority row so it isn't lost.
                    weight_share = total_weight if row["id"] == ordered[0]["id"] else None

            _upsert_distribution(db, pantry_day_id, row["id"], qty_out, weight_share)

            # SET on-hand to (previous - what left this source). The product's
            # combined total then equals the entered count.
            db.execute(
                """UPDATE items
                   SET quantity = quantity - ?, updated_at = datetime('now')
                   WHERE id = ?""",
                (qty_out, row["id"])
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


def get_shopping_list():
    """
    Build the shopping-list report: for each category, compare current stock
    (summed across all items in it, both sources) against its target level and
    report the shortfall.

    Returns a list of dicts ordered by name:
        {"id", "name", "target_level", "current_stock", "needed"}
    where `needed` = max(0, target_level - current_stock). Categories that are
    already at or above target report needed = 0; the UI can choose to hide
    them. Categories with a target_level of 0 have effectively opted out of the
    shopping list (needed will always be 0).
    """
    with get_db() as db:
        rows = db.execute(
            """SELECT c.id, c.name, c.target_level,
                      COALESCE(SUM(i.quantity), 0) AS current_stock
               FROM categories c
               LEFT JOIN items i ON i.category_id = c.id
               GROUP BY c.id
               ORDER BY c.name"""
        ).fetchall()

    result = []
    for row in rows:
        needed = row["target_level"] - row["current_stock"]
        result.append({
            "id": row["id"],
            "name": row["name"],
            "target_level": row["target_level"],
            "current_stock": row["current_stock"],
            "needed": needed if needed > 0 else 0,
        })
    return result


def get_served_summary(start_date, end_date):
    """
    Households/individuals served across a date range, plus how many pantry
    days actually had distributions. Days are counted from distribution
    activity (not pantry_days rows) because viewing the Distribute page
    creates an empty row for the viewed date.
    """
    with get_db() as db:
        served = db.execute(
            """SELECT SUM(households_served) AS households,
                      SUM(individuals_served) AS individuals
               FROM pantry_days
               WHERE day_date >= ? AND day_date <= ?""",
            (start_date, end_date)
        ).fetchone()
        days = db.execute(
            """SELECT COUNT(DISTINCT pd.id) AS cnt
               FROM pantry_days pd
               JOIN distributions d ON d.pantry_day_id = pd.id
               WHERE pd.day_date >= ? AND pd.day_date <= ?""",
            (start_date, end_date)
        ).fetchone()
        return {
            "households": served["households"] or 0,
            "individuals": served["individuals"] or 0,
            "pantry_days": days["cnt"] or 0,
        }


def get_monthly_distribution_trends(start_date, end_date):
    """
    Distribution totals grouped by calendar month and source, for the trends
    report. Months come back as 'YYYY-MM' strings, ordered oldest first.
    """
    with get_db() as db:
        return db.execute(
            """SELECT substr(pd.day_date, 1, 7) AS month, i.source,
                      SUM(d.quantity_out) AS total_quantity,
                      SUM(d.total_weight) AS total_weight
               FROM distributions d
               JOIN pantry_days pd ON d.pantry_day_id = pd.id
               JOIN items i ON d.item_id = i.id
               WHERE pd.day_date >= ? AND pd.day_date <= ?
               GROUP BY month, i.source
               ORDER BY month, i.source""",
            (start_date, end_date)
        ).fetchall()


def get_monthly_served_trends(start_date, end_date):
    """Households/individuals served grouped by calendar month."""
    with get_db() as db:
        return db.execute(
            """SELECT substr(day_date, 1, 7) AS month,
                      SUM(households_served) AS households,
                      SUM(individuals_served) AS individuals
               FROM pantry_days
               WHERE day_date >= ? AND day_date <= ?
               GROUP BY month
               ORDER BY month""",
            (start_date, end_date)
        ).fetchall()


def get_monthly_received_trends(start_date, end_date):
    """Received-stock totals grouped by calendar month and source."""
    with get_db() as db:
        return db.execute(
            """SELECT substr(r.received_date, 1, 7) AS month, i.source,
                      SUM(r.quantity) AS total_quantity,
                      SUM(r.total_weight) AS total_weight
               FROM receipts r
               JOIN items i ON r.item_id = i.id
               WHERE r.received_date >= ? AND r.received_date <= ?
               GROUP BY month, i.source
               ORDER BY month, i.source""",
            (start_date, end_date)
        ).fetchall()


def get_category_velocity(start_date, end_date):
    """
    How fast each category moves: total quantity distributed in the window
    and the number of pantry days (days with any distribution activity) it
    was spread over. The shopping list divides the two to show an average
    per pantry day and a "pantry days of stock left" figure.

    Returns ({category_id: total_distributed}, pantry_day_count). Negative
    distribution records (count corrections) are excluded so a correction
    can't deflate a category's velocity.
    """
    with get_db() as db:
        day_row = db.execute(
            """SELECT COUNT(DISTINCT pd.id) AS cnt
               FROM pantry_days pd
               JOIN distributions d ON d.pantry_day_id = pd.id
               WHERE pd.day_date >= ? AND pd.day_date <= ?""",
            (start_date, end_date)
        ).fetchone()
        rows = db.execute(
            """SELECT i.category_id,
                      SUM(CASE WHEN d.quantity_out > 0
                               THEN d.quantity_out ELSE 0 END) AS total_out
               FROM distributions d
               JOIN pantry_days pd ON d.pantry_day_id = pd.id
               JOIN items i ON d.item_id = i.id
               WHERE pd.day_date >= ? AND pd.day_date <= ?
                 AND i.category_id IS NOT NULL
               GROUP BY i.category_id""",
            (start_date, end_date)
        ).fetchall()
        per_category = {row["category_id"]: row["total_out"] or 0 for row in rows}
        return per_category, (day_row["cnt"] or 0)


def get_slow_movers(days):
    """
    Items with stock on hand that haven't been distributed in the last
    `days` days (or ever). last_distributed is NULL for never-distributed
    items, which sort first — they're the longest-stuck stock.
    """
    with get_db() as db:
        return db.execute(
            """SELECT i.id, i.name, i.barcode, i.source, i.quantity,
                      i.earliest_expiration, c.name AS category_name,
                      MAX(pd.day_date) AS last_distributed
               FROM items i
               LEFT JOIN categories c ON i.category_id = c.id
               LEFT JOIN distributions d
                      ON d.item_id = i.id AND d.quantity_out > 0
               LEFT JOIN pantry_days pd ON d.pantry_day_id = pd.id
               WHERE i.quantity > 0
               GROUP BY i.id
               HAVING last_distributed IS NULL
                   OR last_distributed < date('now', ?)
               ORDER BY last_distributed, i.name""",
            (f"-{int(days)} days",)
        ).fetchall()


def get_expiring_items(within_days):
    """
    Items with stock on hand whose earliest_expiration falls within the next
    `within_days` days — including dates already past, which the report
    flags as expired. Ordered soonest first.
    """
    with get_db() as db:
        return db.execute(
            """SELECT i.*, c.name AS category_name
               FROM items i
               LEFT JOIN categories c ON i.category_id = c.id
               WHERE i.quantity > 0
                 AND i.earliest_expiration IS NOT NULL
                 AND i.earliest_expiration <= date('now', ?)
               ORDER BY i.earliest_expiration, i.name""",
            (f"+{int(within_days)} days",)
        ).fetchall()


def get_expiring_counts(within_days=30):
    """(expired, expiring_soon) counts for the dashboard tiles."""
    with get_db() as db:
        row = db.execute(
            """SELECT
                 SUM(CASE WHEN earliest_expiration < date('now')
                          THEN 1 ELSE 0 END) AS expired,
                 SUM(CASE WHEN earliest_expiration >= date('now')
                           AND earliest_expiration <= date('now', ?)
                          THEN 1 ELSE 0 END) AS expiring
               FROM items
               WHERE quantity > 0 AND earliest_expiration IS NOT NULL""",
            (f"+{int(within_days)} days",)
        ).fetchone()
        return (row["expired"] or 0, row["expiring"] or 0)


def get_last_pantry_day_summary():
    """
    The most recent pantry day that had distribution activity, with its
    totals — the dashboard's "last pantry day" tile. None if no pantry day
    has been recorded yet.
    """
    with get_db() as db:
        return db.execute(
            """SELECT pd.id, pd.day_date, pd.households_served,
                      pd.individuals_served,
                      SUM(d.quantity_out) AS items_out,
                      SUM(d.total_weight) AS weight_out
               FROM pantry_days pd
               JOIN distributions d ON d.pantry_day_id = pd.id
               GROUP BY pd.id
               ORDER BY pd.day_date DESC
               LIMIT 1"""
        ).fetchone()


def get_total_on_hand():
    """Total items on hand across the whole inventory (dashboard tile)."""
    with get_db() as db:
        row = db.execute(
            "SELECT COALESCE(SUM(quantity), 0) AS total FROM items"
        ).fetchone()
        return row["total"]


# ---------------------------------------------------------------------------
# Backup / export
# ---------------------------------------------------------------------------

def backup_database_bytes():
    """
    Produce a consistent snapshot of the SQLite database as bytes, using the
    online backup API so an in-progress write can't corrupt the copy. The
    admin Backup button streams this to the browser.
    """
    import tempfile

    src = _get_connection()
    try:
        fd, tmp_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            dest = sqlite3.connect(tmp_path)
            try:
                src.backup(dest)
            finally:
                dest.close()
            with open(tmp_path, "rb") as f:
                return f.read()
        finally:
            os.unlink(tmp_path)
    finally:
        src.close()


# Tables included in the CSV export, in dump order. Deliberately excludes
# pins (hashes/salts don't belong in a spreadsheet) and login_attempts
# (ephemeral rate-limit data).
EXPORT_TABLES = ["categories", "sources", "items", "pantry_days",
                 "distributions", "receipts", "adjustments"]


def export_table(table):
    """
    Return (column_names, rows) for one of the whitelisted EXPORT_TABLES.
    Raises ValueError for anything else so the route can't be talked into
    dumping arbitrary tables.
    """
    if table not in EXPORT_TABLES:
        raise ValueError(f"Table not exportable: {table}")
    with get_db() as db:
        cursor = db.execute(f"SELECT * FROM {table}")
        columns = [d[0] for d in cursor.description]
        return columns, cursor.fetchall()
