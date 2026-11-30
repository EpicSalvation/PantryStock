# PantryStock

A web-based food pantry inventory tracker with smartphone barcode scanning. Built for volunteers to use from their phones over the internet — no app install needed.

## Features

- **Barcode scanning** via phone camera (uses html5-qrcode library)
- **Auto-fill product names** from Open Food Facts API on new barcode scans
- **Manual entry** for items without barcodes
- **Inventory tracking** by item, quantity, weight (oz), and source
- **Configurable sources** — Purchased and Second Harvest out of the box; add TEFAP, community drives, etc. on the admin Sources page, each with its own rollover priority
- **Source rollover on distribution** — the same product's stock from different sources is tracked separately but drawn down together: deductions come out of the highest-priority source first (Second Harvest by default) and roll over into the others automatically (switchable per entry)
- **Receiving log** — every receiving event is recorded with date, quantity, and weight, so "how much did we receive from Second Harvest this quarter?" is answerable
- **Households & individuals served** — entered per pantry day; totals appear on reports and CSV exports (the headline grant numbers)
- **Categories & target levels** — define your own categories in the app, assign items to them, and set a target stock level per category
- **Pantry day distributions** — enter the remaining count after a pantry day; distributed amounts are calculated and stock levels are reconciled in one step
- **Reports** by date range with CSV export — distributed *and* received, by source, plus service totals
- **Monthly trends report** — items out by source (charted), pounds, received stock, and households served, month over month
- **Shopping-list report** — target-level shortfalls plus consumption velocity ("~2 pantry days of stock left") so fast movers stand out
- **Expiration tracking** — coarse earliest-expiration date per item, with an "expiring soon" report and dashboard tile
- **Slow-movers report** — stocked items that haven't moved in 30/60/90 days
- **Waste & adjustments** — remove stock with a reason (spoilage, expired, damaged, miscount); waste gets its own report instead of hiding in distribution numbers
- **Pantry day summary** — one-page printable record of a day, plus a **bulletin-board poster**: a celebratory one-pager of the day's impact for the sanctuary notice board
- **Dashboard** — at-a-glance tiles for stock on hand, categories below target, expiring items, and the last pantry day
- **One-click backups** — download the SQLite database or a CSV export of every table from the admin page
- **PIN-based access control** with admin and volunteer roles
- **Rate limiting** on PIN entry to prevent brute-force attacks
- **Multi-device concurrency** — multiple volunteers can scan simultaneously

## Quick Start (Local Development)

```bash
# Install dependencies
pip install -r requirements.txt
```

Run the development server (HTTP, no HTTPS required for localhost):

```bash
# macOS / Linux (bash, zsh)
SESSION_COOKIE_SECURE=0 PANTRYSTOCK_DEV=1 python app.py
```

```powershell
# Windows (PowerShell)
$env:SESSION_COOKIE_SECURE=0; $env:PANTRYSTOCK_DEV=1; python app.py
```

```bat
:: Windows (Command Prompt) — or just double-click run-dev.bat
set SESSION_COOKIE_SECURE=0 && set PANTRYSTOCK_DEV=1 && python app.py
```

Open http://localhost:5000. Default PINs:
- **Volunteer:** `1234`
- **Admin:** `9999`

> **`PANTRYSTOCK_DEV=1` is what allows those PINs, and it is for localhost
> only.** Because they are printed here, they are public knowledge, and admin
> access includes a one-click download of the entire database — so without
> that flag PantryStock refuses to create them and refuses to serve any page
> while one of them is live. Instead it returns a 503 naming what to set. The
> same applies to `SECRET_KEY`: unset outside development is a refusal, not a
> warning, because a generated key differs per worker process on shared
> hosting and logs volunteers out mid-shift.
>
> On a server, set `DEFAULT_ADMIN_PIN`, `DEFAULT_VOLUNTEER_PIN` and
> `SECRET_KEY` *before* the first run. See
> [DEPLOYING.md](DEPLOYING.md) section 1 — including how to recover a
> deployment that is already running on a default PIN.

## Running the Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/
```

The suite is a smoke suite, not feature coverage. It checks the things that
would hurt a real pantry: that the app boots, that every route outside an
explicit public allowlist turns away an anonymous visitor, that a volunteer PIN
cannot download the database, that the backup is a restorable SQLite file, that
the CSV export excludes PIN material, and that PIN brute-force lockout fires.

`tests/test_hardening.py` covers the release guarantees that would otherwise
disappear with one careless template edit: that the AGPL license text is
present, that every page offers the source (the app's own license obliges each
operator to), that no page loads JavaScript from a CDN, that the vendored
scanner library still matches upstream byte for byte, and that the app really
does refuse to serve on a published default PIN or a generated `SECRET_KEY`.

If you add a route, the auth sweep in `tests/test_smoke.py` will fail until the
route either authenticates or is deliberately added to `PUBLIC_ENDPOINTS`. That
is intentional.

## Recording a Pantry Day

Distributions are entered as a **post-pantry inventory count** rather than item-by-item as products go out the door:

1. After the pantry day, go to **Distribute** and pick the date (defaults to today).
2. For each **product**, select it and enter the **Remaining Stock Count** — the quantity still on the shelf across *both* sources. Enter `0` if it sold out.
3. The app calculates `distributed = previous combined on-hand − your count`, records that distribution for the day, and updates the product's on-hand level to your count.

This way the physical recount and the distribution numbers are captured together.

Also enter the day's **households served** and **individuals served** in the *Pantry Day Details* box on the Distribute page — these totals flow into the reports, the CSV exports, the printable day summary, and the bulletin-board poster.

### Source rollover

A product can hold stock from multiple sources — e.g. donated **Second Harvest** stock and **Purchased** stock — which usually sit mixed on the shelf. When you enter one combined count, the app splits the resulting deduction across the sources:

- It draws down the source with the lowest **deduction priority** number first (Second Harvest out of the box), then rolls any overflow into the next. So if a product has 8 Second Harvest + 5 Purchased on hand and you count 3 remaining (10 distributed), it records 8 out of Second Harvest and 2 out of Purchased.
- Use the **"Deduct from first"** selector on the Distribute page to draw down a different source first for that entry.
- Rows are treated as the same product when they **share a barcode**, or — for donated items without a barcode — when they **share the same name**. Each source still gets its own distribution record, so grant reports keep their by-source breakdown.

Notes:
- **Re-counting is safe.** Enter a new count for the same product/day and the distribution total self-corrects to `starting combined on-hand − latest count`.
- **A count higher than on-hand** is accepted (it records a negative adjustment, added back onto the priority source) but shows a warning — use it to fix a miscount, not to add new stock.
- **Receive stock *before* counting.** The distributed figure assumes nothing was received for that product between the start of the pantry day and your count. If you received stock mid-day, enter it on the **Receive** page first, then count.

### Printable day summary & bulletin poster

Every pantry day has two printable views (linked from the Distribute page and from single-day reports):

- **Day summary** (`Reports → pick a day → Printable Day Summary`) — the full record for the binder: service numbers, totals by source, item detail, notes. Printing strips the app chrome automatically.
- **Bulletin poster** (`Bulletin Poster`) — a celebratory one-pager (hero number, stat tiles, thank-you message) sized to a letter sheet, for the notice board. Set `PANTRY_DISPLAY_NAME` to put your pantry's real name on it.

## Sources, Receiving & Waste

- **Sources** are managed at *Admin → Sources*. Each has a **deduction priority** (rollover order) and an **active** flag. A source with inventory can't be deleted — deactivate it instead so history keeps meaning. Renaming a source renames it everywhere, including history.
- **Receiving** — the Receive page logs every receiving event (date, quantity, weight) alongside the stock bump. Backdate the *received date* when entering yesterday's delivery. The Reports page shows received totals next to distributed totals for the same range.
- **Expiration dates** are optional and coarse: one *earliest expiration* per item, meant to track the soonest-to-expire stock on the shelf. Entering a date while receiving only tightens the stored date (it never pushes it later); when old stock rotates out, bump or clear the date on the Edit page.
- **Waste & adjustments** — the **Adjust** button on any inventory item removes (or adds back) stock with a reason: Spoilage, Expired, Damaged, Miscount, Other. These feed the *Waste & Adjustments* report rather than the distribution numbers.

## Backups

*Admin → PIN Management → Data Backup* offers two one-click downloads: a consistent snapshot of the SQLite database (restore = drop the file back in place) and a zip of CSVs for every data table (PINs excluded). Download one after each pantry day and keep it somewhere that isn't the hosting account.

## Categories, Target Levels & Shopping List

Categories are **defined in the app**, not hard-coded:

1. An admin opens **Categories** and adds categories (e.g. "Canned Vegetables", "Pasta"), each with a **target level** — the total number of items you want to keep on hand across that category.
2. Volunteers assign items to a category on the **Receive** and **Edit** pages. Deleting a category doesn't delete its items — they just become uncategorised.
3. The **Shopping List** report sums each category's current stock (all sources) and subtracts it from the target to show how many items to buy. It defaults to showing only categories below target, with a toggle to show all and a CSV export.
4. Each row also shows **consumption velocity**: the category's average items out per pantry day (over the last `VELOCITY_WINDOW_DAYS`, 90 by default) and roughly how many pantry days the current stock lasts at that pace — so a fast mover stands out even while it's still above target.

## Deployment

**→ Read [DEPLOYING.md](DEPLOYING.md) before deploying to a public server.**

It covers the three settings you must change first, where to put the database
so it is not downloadable over HTTP, step-by-step cPanel and VPS instructions,
`curl` commands to verify your own deployment is not leaking data, and an
honest list of the app's known security gaps.

The short version:

```bash
# VPS with Gunicorn
pip install -r requirements.txt
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export DEFAULT_VOLUNTEER_PIN="your-pin" DEFAULT_ADMIN_PIN="your-admin-pin"
export DATABASE_PATH=/var/lib/pantrystock/pantry.db   # outside the web root
gunicorn wsgi:application --bind 127.0.0.1:8000 --workers 2
```

On cPanel shared hosting, use *Setup Python App* with `wsgi.py` as the startup
file — it keeps the application directory outside `public_html`, which is what
makes the default `DATABASE_PATH` safe. The app exposes a standard WSGI
`application` callable that both Gunicorn and Passenger expect.

A bundled `.htaccess` denies `.db` files, source files, and dotfiles as a
seatbelt for Apache hosts. It does nothing on nginx or Caddy — there, keeping
the database outside the document root is the only protection.

### Environment Variables

| Variable | Default | Description |
|---|---|---|
| `SECRET_KEY` | *(none — required)* | Flask session signing key. **The app refuses to serve without it** outside development: a generated key differs per worker and logs volunteers out mid-shift. |
| `DATABASE_PATH` | `pantry.db` | Path to SQLite database file |
| `SESSION_LIFETIME_SECONDS` | `28800` (8 hours) | How long a PIN login lasts |
| `SESSION_COOKIE_SECURE` | `1` | Set to `0` for local HTTP development |
| `MAX_PIN_ATTEMPTS` | `5` | Failed PINs before lockout |
| `LOCKOUT_DURATION_SECONDS` | `900` (15 min) | How long an IP is locked out |
| `DEFAULT_VOLUNTEER_PIN` | `1234` | Initial volunteer PIN (first run only). The default is refused outside development. |
| `DEFAULT_ADMIN_PIN` | `9999` | Initial admin PIN (first run only). The default is refused outside development. |
| `PANTRYSTOCK_DEV` | `0` | Localhost development: allows the published default PINs and a generated `SECRET_KEY`. **Never set this on a public server.** |
| `ALLOW_INSECURE_DEFAULTS` | `0` | Temporary escape hatch for a deployment already running on a default PIN: turns the refusal into a warning banner so you can sign in and change it. Remove it afterwards. |
| `SOURCE_URL` | this repository | Where the footer's "Source code" link points. **Repoint this at your own source if you modify PantryStock and run it for others** (AGPL section 13). |
| `OFF_API_TIMEOUT` | `5` | Timeout (seconds) for Open Food Facts API |
| `OFF_USER_AGENT` | `PantryStock/1.0 (food pantry inventory app)` | User-Agent sent to Open Food Facts (they reject generic UAs with 403) |
| `LOG_BUFFER_SIZE` | `500` | Recent log lines kept in memory for the admin Logs page |
| `VELOCITY_WINDOW_DAYS` | `90` | Look-back window for shopping-list consumption velocity |
| `EXPIRING_SOON_DAYS` | `30` | Horizon for the dashboard's "expiring soon" tile and the expiration report default |
| `PANTRY_DISPLAY_NAME` | `Our Food Pantry` | Name shown on the bulletin-board poster |

## Architecture

```
app.py          — Flask routes and request handling
database.py     — All SQL and data access (the only file that changes for Postgres)
config.py       — Configuration from environment variables
security.py     — Startup refusals (default PINs, missing SECRET_KEY)
wsgi.py         — WSGI entry point for Gunicorn / Passenger
templates/      — Jinja2 HTML templates
static/css/     — Stylesheet (mobile-first, no framework)
static/js/      — Vendored html5-qrcode scanner library (no CDN at runtime)
tests/          — Smoke suite and hardening guards (pytest)
.htaccess       — Apache hardening for shared hosting
DEPLOYING.md    — Self-hosting guide and security checklist
LICENSE         — GNU AGPL v3
```

## SQLite Concurrency Note

SQLite uses WAL mode for concurrent read access during writes. At pantry scale (a few volunteers, 1-2 writes/second peak), this is fine. If you see "database is locked" errors under sustained load, it's time to swap to Postgres — only `database.py` needs changes (connection handling and any SQLite-specific SQL).

## Security

- Every route except the PIN entry and logout pages requires an authenticated session; admin routes additionally require an admin-role PIN. Enforced by decorators and verified by a sweep over the whole route table in the test suite.
- PINs are hashed with SHA-256 + per-PIN salt (brute-force protection comes from rate limiting, not hash cost)
- Session cookies: `Secure`, `HttpOnly`, `SameSite=Lax`
- Rate limiting: 5 failed attempts per IP triggers a 15-minute lockout
- HTTPS is mandatory in production (required by browsers for camera access anyway)
- PantryStock refuses to serve while a PIN published in this README is live, or
  while `SECRET_KEY` is unset, instead of warning about it in a log file nobody
  reads. `security.py` explains each refusal and how to clear it.
- A Content Security Policy restricts script/style sources to this origin — no
  CDN is whitelisted, because the one JavaScript library is vendored into
  `static/js/`. It is delivered as a `<meta http-equiv>` tag in
  `templates/base.html`, not an HTTP response header.
- `X-Content-Type-Options` and `X-Frame-Options` are set by the bundled `.htaccess`, so they are present on Apache hosting and absent elsewhere.

The gaps in this posture — no CSRF tokens (`SameSite=Lax` is the only layer),
per-IP rate limiting shared by everyone behind one NAT address, and PIN hashes
that fall quickly to offline brute force if the database file is ever obtained
— are described in [DEPLOYING.md § Known gaps](DEPLOYING.md#6-known-gaps).

## License

PantryStock is free software under the
**GNU Affero General Public License, version 3 only** ([LICENSE](LICENSE)).

In plain terms:

- **Any church may download, deploy, modify and use it, free, forever.** No fee
  and nothing to sign.
- **If you modify it and let other people use it over a network, you owe those
  people your modified source.** That is AGPL section 13, and it is why the
  footer carries a "Source code" link: an unmodified deployment satisfies the
  obligation automatically. If you change the code, point `SOURCE_URL` at your
  own repository or source download.
- **Nobody can take it private.** A vendor may host PantryStock commercially,
  but their users are entitled to the source — so a pantry can always get the
  code and keep running it if that vendor disappears. GPL would not have
  achieved this, because hosting is not distribution.

Third-party components keep their own licenses: Flask (BSD-3-Clause), requests
(Apache-2.0), gunicorn (MIT), and the vendored html5-qrcode scanner library
(Apache-2.0 — see [static/js/README.md](static/js/README.md)). Product data
comes from Open Food Facts over their API; PantryStock stores the names it
looks up but never redistributes their database, so the ODbL terms on it are
not triggered.
