"""
PantryStock smoke suite.

Scope: the things that would hurt a real pantry if they broke — the app not
booting, auth not holding, the database backup leaking, PIN brute-force
protection failing. Not feature coverage.

The centrepiece is test_every_route_requires_auth: it walks the live URL map
and asserts that every route except an explicit public allowlist turns an
anonymous visitor away. A new route added without @login_required fails the
suite, which is the failure mode that matters for an app that holds a church's
inventory and grant-reporting data behind a 4-digit PIN.
"""

import sqlite3

import pytest

from conftest import TEST_ADMIN_PIN, TEST_VOLUNTEER_PIN

# Routes that are intentionally reachable without a session. Anything not
# listed here must reject anonymous access. Adding to this list should be a
# deliberate decision, which is the point of keeping it explicit.
PUBLIC_ENDPOINTS = {"static", "login", "logout"}

# Dummy values for URL parameters, by Werkzeug converter class. The sweep only
# needs a syntactically valid URL — the auth check fires before any lookup, so
# the dummy never has to correspond to a real row.
DUMMY_BY_CONVERTER = {
    "IntegerConverter": 1,
    "FloatConverter": 1.0,
    "UUIDConverter": "00000000-0000-0000-0000-000000000000",
}
DUMMY_FALLBACK = "x"


def _concrete_urls(app):
    """Yield (endpoint, method, url) for every non-public rule in the URL map."""
    for rule in app.url_map.iter_rules():
        if rule.endpoint in PUBLIC_ENDPOINTS:
            continue
        values = {
            name: DUMMY_BY_CONVERTER.get(type(converter).__name__, DUMMY_FALLBACK)
            for name, converter in rule._converters.items()
        }
        url = rule.build(values, append_unknown=False)[1]
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            yield rule.endpoint, method, url


# ---------------------------------------------------------------------------
# Boot
# ---------------------------------------------------------------------------

def test_app_boots_and_initialises_database(client):
    """First request lazily creates the schema and serves the login page."""
    response = client.get("/login")
    assert response.status_code == 200
    assert b"<form" in response.data


def test_root_redirects_anonymous_to_login(client):
    response = client.get("/")
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


# ---------------------------------------------------------------------------
# Auth — the sweep
# ---------------------------------------------------------------------------

def test_every_route_requires_auth(app, client):
    """
    No route outside PUBLIC_ENDPOINTS may serve content to an anonymous client.

    A 302 to /login is the expected response. A 200 means the route is exposed;
    a 500 means auth did not run before the view body. Both are failures.
    """
    exposed = []
    for endpoint, method, url in _concrete_urls(app):
        response = client.open(url, method=method)
        redirected_to_login = (
            response.status_code in (301, 302, 303, 307, 308)
            and "/login" in response.headers.get("Location", "")
        )
        if not redirected_to_login:
            exposed.append(f"{method} {url} ({endpoint}) -> {response.status_code}")

    assert not exposed, "routes reachable without auth:\n  " + "\n  ".join(exposed)


def test_route_sweep_actually_covered_routes(app):
    """Guard against the sweep silently testing nothing."""
    assert len(list(_concrete_urls(app))) >= 40


# ---------------------------------------------------------------------------
# Auth — login behaviour
# ---------------------------------------------------------------------------

def test_valid_volunteer_pin_logs_in(client):
    response = client.post("/login", data={"pin": TEST_VOLUNTEER_PIN})
    assert response.status_code == 302


def test_invalid_pin_rejected(client):
    response = client.post("/login", data={"pin": "00000"})
    assert response.status_code == 401


def test_empty_pin_does_not_authenticate(client):
    client.post("/login", data={"pin": ""})
    assert client.get("/").status_code == 302


def test_shipped_default_pins_are_not_accepted_in_test_db(client):
    """
    The test database is seeded with explicit test PINs, so the shipped
    defaults must fail. If this ever passes, a fixture is leaking the
    insecure 1234/9999 defaults into the suite and every auth test below
    becomes meaningless.
    """
    assert client.post("/login", data={"pin": "1234"}).status_code == 401


def test_logout_clears_session(volunteer_client):
    assert volunteer_client.get("/").status_code == 200
    volunteer_client.get("/logout")
    assert volunteer_client.get("/").status_code == 302


def test_login_next_param_rejects_open_redirect(client):
    response = client.post(
        "/login?next=https://evil.example.com/steal",
        data={"pin": TEST_VOLUNTEER_PIN},
    )
    assert response.status_code == 302
    assert "evil.example.com" not in response.headers["Location"]


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

def test_pin_brute_force_triggers_lockout(client, app):
    """
    After MAX_PIN_ATTEMPTS bad PINs the app must stop checking PINs at all
    (429), not merely keep returning 401. Without this, a 4-digit PIN space
    is exhaustible in minutes.
    """
    import config

    for _ in range(config.MAX_PIN_ATTEMPTS):
        client.post("/login", data={"pin": "00000"})

    response = client.post("/login", data={"pin": "00000"})
    assert response.status_code == 429

    # A correct PIN must also be refused while the IP is locked out.
    locked = client.post("/login", data={"pin": TEST_VOLUNTEER_PIN})
    assert locked.status_code == 429


# ---------------------------------------------------------------------------
# Backup routes — regression guard for the THE-9 blocker
# ---------------------------------------------------------------------------

BACKUP_ROUTES = ["/admin/backup/database", "/admin/backup/csv"]


@pytest.mark.parametrize("route", BACKUP_ROUTES)
def test_backup_routes_reject_anonymous(client, route):
    response = client.get(route)
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]
    assert b"SQLite format" not in response.data


@pytest.mark.parametrize("route", BACKUP_ROUTES)
def test_backup_routes_reject_volunteer(volunteer_client, route):
    """
    A volunteer PIN is shared with everyone who works a pantry day. It must
    not be enough to walk away with the whole database — which contains the
    admin PIN hash and salt.
    """
    response = volunteer_client.get(route)
    assert response.status_code == 302
    assert "/admin" not in response.headers["Location"]
    assert b"SQLite format" not in response.data


def test_admin_can_download_database_backup(admin_client):
    """The backup is the pantry's only disaster recovery. It must work."""
    response = admin_client.get("/admin/backup/database")
    assert response.status_code == 200
    assert response.data.startswith(b"SQLite format 3\x00")
    assert "attachment" in response.headers["Content-Disposition"]


def test_database_backup_is_a_readable_sqlite_file(admin_client, tmp_path):
    """A backup that cannot be opened is not a backup."""
    response = admin_client.get("/admin/backup/database")
    restored = tmp_path / "restored.db"
    restored.write_bytes(response.data)

    conn = sqlite3.connect(str(restored))
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    finally:
        conn.close()

    assert "items" in tables
    assert "pins" in tables


def test_admin_can_download_csv_backup(admin_client):
    response = admin_client.get("/admin/backup/csv")
    assert response.status_code == 200
    assert response.data.startswith(b"PK")  # zip magic


def test_csv_backup_excludes_pin_material(admin_client):
    """PIN hashes and salts must never leave via the spreadsheet export."""
    import io
    import zipfile

    response = admin_client.get("/admin/backup/csv")
    with zipfile.ZipFile(io.BytesIO(response.data)) as zf:
        names = zf.namelist()
        assert "pins.csv" not in names
        blob = b"".join(zf.read(n) for n in names).lower()

    assert b"pin_hash" not in blob
    assert b"salt" not in blob


# ---------------------------------------------------------------------------
# Session and transport hardening
# ---------------------------------------------------------------------------

def test_session_cookie_flags_are_hardened(app):
    assert app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"


def test_csp_is_delivered_on_rendered_pages(client):
    """
    PantryStock ships its CSP as a <meta http-equiv> tag in base.html rather
    than an HTTP response header. This test pins the policy that actually
    exists so a template refactor cannot drop it silently.

    Known gap, recorded rather than asserted: X-Content-Type-Options and
    X-Frame-Options cannot be set via meta tags and are not sent at all. See
    the "Known gaps" section of DEPLOYING.md.
    """
    body = client.get("/login").data
    assert b'http-equiv="Content-Security-Policy"' in body


def test_session_cookie_is_not_readable_by_javascript(client):
    """HttpOnly on the session cookie is what keeps a PIN session out of XSS reach."""
    response = client.post("/login", data={"pin": TEST_VOLUNTEER_PIN})
    cookies = [v for k, v in response.headers if k == "Set-Cookie"]
    session_cookies = [c for c in cookies if c.startswith("session=")]
    assert session_cookies, f"no session cookie issued: {cookies}"
    assert all("HttpOnly" in c for c in session_cookies)
