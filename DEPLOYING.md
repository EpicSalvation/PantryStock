# Deploying PantryStock

This guide is for someone who wants to run PantryStock for their own food
pantry on their own hosting. It assumes cheap shared hosting with cPanel, which
is what most churches have, and it assumes you are not a system administrator.

Work through it in order. The first section is not optional — skipping it
leaves your pantry's data readable by anyone who finds the site.

---

## 1. Before you deploy: three settings you must change

PantryStock ships with development defaults so that `run-dev.bat` works on a
laptop with no setup. Three of those defaults are dangerous on a public server.

| Setting | Default | Why it matters |
|---|---|---|
| `DEFAULT_ADMIN_PIN` | `9999` | Seeded into the database on first run. Admin access includes a one-click download of the entire database. `9999` is one of the first PINs anyone would try. |
| `DEFAULT_VOLUNTEER_PIN` | `1234` | Same, for read/write inventory access. |
| `SECRET_KEY` | a new random value **every time the app starts** | Signs session cookies. With the default, volunteers get logged out unpredictably — including mid-shift, because shared hosting runs several worker processes that each generate a different key. |

Set all three as environment variables before the first request ever reaches
the app. In cPanel this is *Setup Python App → Environment variables*.

```
SECRET_KEY=<64 random hex characters, see below>
DEFAULT_ADMIN_PIN=<your admin PIN>
DEFAULT_VOLUNTEER_PIN=<your volunteer PIN>
```

Generate a secret key:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

> **The PIN defaults only apply on first run.** They seed the `pins` table when
> the database is created. If you have already started the app once, changing
> the environment variables does nothing — change the PINs in
> *Admin → PIN Management* instead, and confirm `1234` and `9999` no longer work.

> **A `.env` file will not be read.** Nothing in PantryStock loads one. Despite
> the mention in `config.py`'s comments, you must set real environment
> variables through your host's control panel.

---

## 2. Where to put the database

PantryStock stores everything in one SQLite file — `pantry.db` by default.
That file contains every PIN's salted hash plus all your inventory and
grant-reporting history. It must not be reachable over HTTP.

**The safe arrangement** is for the application directory to live *outside*
your document root. cPanel's "Setup Python App" does this for you: it creates
the app in something like `/home/youruser/pantrystock` and serves it at a URL
through Passenger, with nothing in `public_html`. If you use that wizard and
leave `DATABASE_PATH` at its default, the database sits beside the code,
outside the web tree, and is unreachable. This is the recommended setup.

**The unsafe arrangement** is unzipping PantryStock into `public_html`
directly. Then `https://your-site/pantry.db` may be a plain file download, and
the PIN screen protects nothing. If you must do this, set `DATABASE_PATH` to
somewhere above the document root:

```
DATABASE_PATH=/home/youruser/pantry-data/pantry.db
```

Create that directory first and make sure it is writable; PantryStock checks
writability on startup and will tell you if it is not.

The bundled `.htaccess` denies `.db` files, source files, and dotfiles as a
seatbelt for this case. **It is Apache-only.** On nginx, LiteSpeed in
non-compatible mode, or Caddy it does nothing at all, and moving the database
out of the document root is the only protection.

---

## 3. Deploy

### Option A — cPanel shared hosting (Passenger)

1. *Setup Python App* → create an application. Pick Python 3.9 or newer.
2. Set the application startup file to `wsgi.py`. Passenger looks for the
   `application` callable, which `wsgi.py` exposes.
3. Upload the project files into the application directory.
4. Add the environment variables from section 1.
5. Install dependencies: use the app's *Run pip install* with
   `requirements.txt`. Do **not** install `requirements-dev.txt` on a server.
6. Enable Let's Encrypt SSL for the domain. HTTPS is not optional — session
   cookies are set `Secure`, so the app will not hold a login over plain HTTP,
   and barcode scanning needs a secure context for camera access.
7. Restart the application and open the URL.

### Option B — VPS with Gunicorn

```bash
pip install -r requirements.txt
export SECRET_KEY="..." DEFAULT_ADMIN_PIN="..." DEFAULT_VOLUNTEER_PIN="..."
export DATABASE_PATH=/var/lib/pantrystock/pantry.db
gunicorn wsgi:application --bind 127.0.0.1:8000
```

Put nginx or Apache in front of it to terminate TLS. Do not expose Gunicorn
directly. Keep `DATABASE_PATH` outside anything the web server serves.

---

## 4. Verify your own deployment

Run these against your live site **before** you put real data in it. Replace
the URL with your own. Each command must produce the result shown.

```bash
SITE=https://your-site.example/pantry

# The database must not be downloadable. Expect 404 or 403 — never 200.
curl -s -o /dev/null -w "%{http_code}\n" "$SITE/pantry.db"

# The admin backup route must bounce an anonymous visitor to the PIN screen.
# Expect 302 with a Location containing /login.
curl -s -o /dev/null -w "%{http_code} %{redirect_url}\n" "$SITE/admin/backup/database"

# Source and config must not be readable. Expect 403 or 404 — never 200.
curl -s -o /dev/null -w "%{http_code}\n" "$SITE/config.py"
curl -s -o /dev/null -w "%{http_code}\n" "$SITE/.env"

# The app itself must be up and must redirect to login. Expect 302 -> /login.
curl -s -o /dev/null -w "%{http_code} %{redirect_url}\n" "$SITE/"
```

If `$SITE/pantry.db` returns `200`, stop and fix section 2 before going
further — your data is public.

Then, in a browser, confirm that **`1234` and `9999` are both rejected** at the
PIN screen.

---

## 5. Back up

*Admin → PIN Management → Data Backup* gives you a one-click SQLite snapshot
and a zip of CSVs. The pantry's hosting account is otherwise the only copy of
years of grant data. Download a backup after each pantry day and keep it
somewhere that is not the hosting account.

Restoring is dropping the `.db` file back in place with the app stopped.

---

## 6. Known gaps

Stated plainly so you can judge the risk for your own pantry.

- **No CSRF tokens.** Form submissions are protected only by the session
  cookie's `SameSite=Lax` attribute, which blocks cross-site POSTs in all
  current browsers. This is adequate but it is one layer, not two.
- **PINs are hashed with salted SHA-256, not bcrypt or scrypt.** The design
  relies on rate limiting (5 attempts per 15 minutes per IP) rather than hash
  cost. This is reasonable for 4-8 digit PINs on hosting without C extensions,
  but it means a stolen database file yields PINs to offline brute force
  quickly — which is the real reason section 2 matters.
- **Rate limiting is per IP and stored in the database.** A pantry behind one
  shared NAT address shares a lockout budget.
- **`X-Content-Type-Options` and `X-Frame-Options` come from `.htaccess`, not
  the application.** On non-Apache hosting they are absent. The
  Content-Security-Policy is delivered as a `<meta>` tag and does apply
  everywhere.
- **No automated database migrations.** Schema changes are applied by guarded
  statements in `init_db()`. Back up before upgrading.
