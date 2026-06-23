# PantryStock

A web-based food pantry inventory tracker with smartphone barcode scanning. Built for volunteers to use from their phones over the internet — no app install needed.

## Features

- **Barcode scanning** via phone camera (uses html5-qrcode library)
- **Auto-fill product names** from Open Food Facts API on new barcode scans
- **Manual entry** for items without barcodes
- **Inventory tracking** by item, quantity, weight (oz), and source (Purchased / Second Harvest)
- **Pantry day distributions** — enter the remaining count after a pantry day; distributed amounts are calculated and stock levels are reconciled in one step
- **Reports** by date range with CSV export (for grant reporting)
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
SESSION_COOKIE_SECURE=0 python app.py
```

```powershell
# Windows (PowerShell)
$env:SESSION_COOKIE_SECURE=0; python app.py
```

```bat
:: Windows (Command Prompt)
set SESSION_COOKIE_SECURE=0 && python app.py
```

Open http://localhost:5000. Default PINs:
- **Volunteer:** `1234`
- **Admin:** `9999`

**Change these immediately** via the Admin > PIN Management page.

## Recording a Pantry Day

Distributions are entered as a **post-pantry inventory count** rather than item-by-item as products go out the door:

1. After the pantry day, go to **Distribute** and pick the date (defaults to today).
2. For each item, select it and enter the **Remaining Stock Count** — the quantity still on the shelf. Enter `0` if it sold out.
3. The app calculates `distributed = previous on-hand − your count`, records that distribution for the day, and **sets** the item's on-hand level to your count.

This way the physical recount and the distribution numbers are captured together.

Notes:
- **Re-counting is safe.** Enter a new count for the same item/day and the distribution total self-corrects to `starting on-hand − latest count`.
- **A count higher than on-hand** is accepted (it records a negative adjustment) but shows a warning — use it to fix a miscount, not to add new stock.
- **Receive stock *before* counting.** The distributed figure assumes nothing was received for that item between the start of the pantry day and your count. If you received stock mid-day, enter it on the **Receive** page first, then count.

## Deployment

### Option A: VPS with Gunicorn (recommended)

```bash
pip install -r requirements.txt
gunicorn wsgi:application --bind 0.0.0.0:8000 --workers 2
```

Put nginx or Caddy in front for TLS termination. Set environment variables:

```bash
export SECRET_KEY="your-random-secret-key-here"
export DEFAULT_VOLUNTEER_PIN="your-pin"
export DEFAULT_ADMIN_PIN="your-admin-pin"
```

### Option B: cPanel Shared Hosting (Passenger)

1. Use cPanel's "Setup Python App" to create a Python application
2. Set the startup file to `wsgi.py`
3. Install dependencies via the cPanel Python app interface
4. Set `SECRET_KEY` in the environment variables section
5. Enable "Let's Encrypt" SSL in cPanel for HTTPS

The app exposes a standard WSGI `application` callable in `wsgi.py` that both Gunicorn and Passenger expect.

### Environment Variables

| Variable | Default | Description |
|---|---|---|
| `SECRET_KEY` | random (changes on restart!) | Flask session signing key. **Must be stable in production.** |
| `DATABASE_PATH` | `pantry.db` | Path to SQLite database file |
| `SESSION_LIFETIME_SECONDS` | `28800` (8 hours) | How long a PIN login lasts |
| `SESSION_COOKIE_SECURE` | `1` | Set to `0` for local HTTP development |
| `MAX_PIN_ATTEMPTS` | `5` | Failed PINs before lockout |
| `LOCKOUT_DURATION_SECONDS` | `900` (15 min) | How long an IP is locked out |
| `DEFAULT_VOLUNTEER_PIN` | `1234` | Initial volunteer PIN (first run only) |
| `DEFAULT_ADMIN_PIN` | `9999` | Initial admin PIN (first run only) |
| `OFF_API_TIMEOUT` | `5` | Timeout (seconds) for Open Food Facts API |
| `OFF_USER_AGENT` | `PantryStock/1.0 (food pantry inventory app)` | User-Agent sent to Open Food Facts (they reject generic UAs with 403) |
| `LOG_BUFFER_SIZE` | `500` | Recent log lines kept in memory for the admin Logs page |

## Architecture

```
app.py          — Flask routes and request handling
database.py     — All SQL and data access (the only file that changes for Postgres)
config.py       — Configuration from environment variables
wsgi.py         — WSGI entry point for Gunicorn / Passenger
templates/      — Jinja2 HTML templates
static/css/     — Stylesheet (mobile-first, no framework)
```

## SQLite Concurrency Note

SQLite uses WAL mode for concurrent read access during writes. At pantry scale (a few volunteers, 1-2 writes/second peak), this is fine. If you see "database is locked" errors under sustained load, it's time to swap to Postgres — only `database.py` needs changes (connection handling and any SQLite-specific SQL).

## Security

- PINs are hashed with SHA-256 + per-PIN salt (brute-force protection comes from rate limiting, not hash cost)
- Session cookies: `Secure`, `HttpOnly`, `SameSite=Lax`
- Rate limiting: 5 failed attempts per IP triggers a 15-minute lockout
- HTTPS is mandatory in production (required by browsers for camera access anyway)
- Content Security Policy header restricts script/style sources
