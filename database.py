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
        db.execute("""
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                barcode TEXT,
                quantity INTEGER NOT NULL DEFAULT 0,
                weight_per_unit REAL,
                source TEXT NOT NULL CHECK(source IN ('Purchased', 'Second Harvest')),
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


def create_item(name, barcode, quantity, weight_per_unit, source, category_id=None):
    """
    Insert a new item. Returns the new item's ID.

    barcode, weight_per_unit and category_id can be None. If barcode is
    provided and a row with that (barcode, source) already exists, SQLite's
    unique index will raise an IntegrityError — the caller should catch that
    and redirect to the "add to existing" flow.
    """
    with get_db() as db:
        cursor = db.execute(
            """INSERT INTO items (name, barcode, quantity, weight_per_unit, source, category_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (name, barcode or None, quantity, weight_per_unit, source, category_id)
        )
        return cursor.lastrowid


def update_item(item_id, name, barcode, quantity, weight_per_unit, source, category_id=None):
    """Update all fields on an existing item."""
    with get_db() as db:
        db.execute(
            """UPDATE items
               SET name = ?, barcode = ?, quantity = ?, weight_per_unit = ?,
                   source = ?, category_id = ?, updated_at = datetime('now')
               WHERE id = ?""",
            (name, barcode or None, quantity, weight_per_unit, source, category_id, item_id)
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
          "total_quantity": <sum across sources>,
          "sources": {"Second Harvest": qty, "Purchased": qty},
        }

    Groups are ordered by name. The representative id lets the form identify
    the product with a single value; the server re-derives the full group
    from it when recording a distribution.
    """
    items = get_all_items()
    groups = {}
    for row in items:
        key = _group_key(row)
        g = groups.get(key)
        if g is None:
            g = {
                "rep_id": row["id"],
                "name": row["name"],
                "barcode": row["barcode"],
                "category_name": row["category_name"],
                "total_quantity": 0,
                "sources": {},
            }
            groups[key] = g
        g["total_quantity"] += row["quantity"]
        # Sum in case name-matching ever yields two rows of the same source.
        g["sources"][row["source"]] = g["sources"].get(row["source"], 0) + row["quantity"]
        # Prefer a Second Harvest row as the representative so the default
        # deduction source is always resolvable from rep_id alone.
        if row["source"] == "Second Harvest":
            g["rep_id"] = row["id"]
    return sorted(groups.values(), key=lambda g: g["name"].lower())


def _get_group_rows(db, item):
    """
    Given one item row, return every row in its logical product group,
    ordered Second Harvest first then Purchased for stable allocation.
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
    order = {"Second Harvest": 0, "Purchased": 1}
    return sorted(rows, key=lambda r: order.get(r["source"], 2))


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
        # Order rows so the chosen priority source is drawn down first.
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
