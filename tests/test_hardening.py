"""
Licensing and hardening guards.

These cover the three things the board decided for the first public release:

  1. PantryStock ships under AGPL-3.0-only, and every page offers its source
     (section 13 of that license — the obligation falls on each church that
     runs it, so the app has to satisfy it on their behalf).
  2. The app refuses to serve on a PIN published in this repository, or with
     no stable SECRET_KEY.
  3. The barcode scanner library is served from this installation, not from a
     CDN, so scanning cannot break mid-pantry-day and no third party can run
     JavaScript on the page where volunteers type PINs.

Each is a property that silently disappears if someone edits a template, so
each gets an assertion rather than a line in a README.
"""

import hashlib
import os
import re

import pytest

import config
import database
import security
from conftest import TEST_ADMIN_PIN, TEST_VOLUNTEER_PIN, _reset_app_caches

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Upstream html5-qrcode 2.3.8, byte-identical to the published package. If this
# changes, either the library was updated (update static/js/README.md too) or
# something edited a vendored file, which is what the check is for.
VENDORED_SCANNER = os.path.join(
    REPO_ROOT, "static", "js", "html5-qrcode-2.3.8.min.js"
)
VENDORED_SCANNER_SHA256 = (
    "660b12437b1d747e3e68b8be0685c08cb728140110ad213f167b14b66f8b1d8e"
)


def _read(*parts):
    with open(os.path.join(REPO_ROOT, *parts), encoding="utf-8") as handle:
        return handle.read()


# ---------------------------------------------------------------------------
# License
# ---------------------------------------------------------------------------

def test_license_file_is_the_agpl_v3():
    """
    A deployment with no license gives no church permission to use it, which
    was the single highest-priority gap at triage.
    """
    text = _read("LICENSE")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in text
    assert "Version 3, 19 November 2007" in text
    # Section 13 is the whole reason AGPL was chosen over GPL: it is what
    # reaches a vendor who hosts PantryStock without redistributing it.
    assert "13. Remote Network Interaction" in text
    assert "END OF TERMS AND CONDITIONS" in text


def test_vendored_library_ships_its_own_license():
    """Apache-2.0 requires the license text to travel with the file."""
    text = _read("static", "js", "html5-qrcode-LICENSE.txt")
    assert "Apache License" in text
    assert "Version 2.0" in text
    assert "minhazav@gmail.com" in text  # upstream copyright holder


# ---------------------------------------------------------------------------
# AGPL section 13 — the source offer
# ---------------------------------------------------------------------------

def test_login_page_offers_the_source(client):
    """
    The login page is the only page an anonymous user sees. A volunteer who
    never signs in is still "interacting with it remotely through a computer
    network", so the offer has to be here too.
    """
    body = client.get("/login").data.decode()
    assert config.SOURCE_URL in body
    assert "Source code" in body


def test_authenticated_pages_offer_the_source(volunteer_client):
    body = volunteer_client.get("/").data.decode()
    assert config.SOURCE_URL in body
    assert "AGPL" in body


# Templates that legitimately do not inherit the footer. day_poster.html is a
# one-page celebration sheet for a bulletin board, not an app page — a license
# footer on a printed poster would be noise. Everything else must extend
# base.html, or it renders without the source offer.
TEMPLATES_WITHOUT_FOOTER = {"base.html", "_macros.html", "day_poster.html"}


def test_every_page_template_inherits_the_footer():
    orphans = []
    for name, path in _template_paths():
        if name in TEMPLATES_WITHOUT_FOOTER:
            continue
        with open(path, encoding="utf-8") as handle:
            if 'extends "base.html"' not in handle.read():
                orphans.append(name)
    assert not orphans, (
        "templates rendering without the source-offer footer: " + ", ".join(orphans)
    )


def test_source_link_follows_the_configured_url(client, monkeypatch):
    """
    A church that modifies PantryStock has to repoint the offer at its own
    source. If SOURCE_URL stopped reaching the footer, every modified
    deployment would be silently out of compliance.
    """
    monkeypatch.setattr(config, "SOURCE_URL", "https://example.org/our-fork")
    body = client.get("/login").data.decode()
    assert "https://example.org/our-fork" in body


# ---------------------------------------------------------------------------
# No CDN
# ---------------------------------------------------------------------------

SCRIPT_SRC = re.compile(r"""<script[^>]*\ssrc=["']([^"']+)["']""", re.IGNORECASE)


def _template_paths():
    template_dir = os.path.join(REPO_ROOT, "templates")
    for name in sorted(os.listdir(template_dir)):
        if name.endswith(".html"):
            yield name, os.path.join(template_dir, name)


def test_no_template_loads_a_script_from_another_host():
    """
    A CDN script tag is an availability dependency and a same-origin code
    execution path at once. Neither is acceptable on pages behind a PIN.
    """
    offenders = []
    for name, path in _template_paths():
        with open(path, encoding="utf-8") as handle:
            for src in SCRIPT_SRC.findall(handle.read()):
                if src.startswith(("http://", "https://", "//")):
                    offenders.append(f"{name}: {src}")
    assert not offenders, "external script sources:\n  " + "\n  ".join(offenders)


def test_csp_does_not_whitelist_any_remote_script_host(client):
    body = client.get("/login").data.decode()
    policy = re.search(
        r'http-equiv="Content-Security-Policy"\s+content="([^"]+)"', body
    )
    assert policy, "the CSP meta tag is gone"
    directives = dict(
        (part.split(None, 1) + [""])[:2]
        for part in (p.strip() for p in policy.group(1).split(";"))
        if part
    )
    assert "unpkg.com" not in policy.group(1)
    assert directives["script-src"].replace("'unsafe-inline'", "").strip() == "'self'"


def test_scan_page_loads_the_vendored_scanner(volunteer_client):
    body = volunteer_client.get("/scan").data.decode()
    assert "/static/js/html5-qrcode-2.3.8.min.js" in body
    # Checked against the rendered script tags, not the whole page: the
    # template's comment explains why the CDN was dropped and names it.
    remote = [
        src for src in SCRIPT_SRC.findall(body)
        if src.startswith(("http://", "https://", "//"))
    ]
    assert not remote, f"scan page still loads remote scripts: {remote}"


def test_vendored_scanner_is_served_and_unmodified(client):
    """
    Two failures to catch: the file missing from the deployment (scanning
    silently stops working) and the file having been edited (a vendored blob
    nobody can compare against upstream).
    """
    with open(VENDORED_SCANNER, "rb") as handle:
        payload = handle.read()
    assert hashlib.sha256(payload).hexdigest() == VENDORED_SCANNER_SHA256, (
        "static/js/html5-qrcode-2.3.8.min.js does not match upstream; see "
        "static/js/README.md"
    )

    response = client.get("/static/js/html5-qrcode-2.3.8.min.js")
    assert response.status_code == 200
    assert b"Html5Qrcode" in response.data


# ---------------------------------------------------------------------------
# Startup security gate
# ---------------------------------------------------------------------------

def _problem_ids(response_app):
    return {p["id"] for p in getattr(response_app, "_security_problems", [])}


def test_a_correctly_configured_deployment_is_not_blocked(client):
    """The gate must not fire on the fixture's good configuration."""
    assert client.get("/login").status_code == 200


def test_generated_secret_key_blocks_every_page(app, monkeypatch):
    """
    A per-process SECRET_KEY logs volunteers out mid-shift on multi-worker
    shared hosting, which is a mid-use failure, not a config nicety.
    """
    monkeypatch.setattr(config, "SECRET_KEY_IS_GENERATED", True)
    _reset_app_caches(app)
    client = app.test_client()

    response = client.get("/login")
    assert response.status_code == 503
    assert b"SECRET_KEY" in response.data
    assert "secret_key_generated" in _problem_ids(app)


def test_published_default_pin_blocks_every_page(app, monkeypatch):
    """
    The published admin PIN plus one-click database download is the whole
    security model gone. Nothing may be served while it authenticates.
    """
    client = app.test_client()
    assert client.get("/login").status_code == 200  # boots the schema

    database.add_pin("admin", config.PUBLISHED_DEFAULT_PINS["admin"], "test")
    _reset_app_caches(app)

    response = client.get("/login")
    assert response.status_code == 503
    assert "published_default_pin" in _problem_ids(app)
    # The page is public: it must not say anything about this pantry.
    assert config.PUBLISHED_DEFAULT_PINS["admin"].encode() not in response.data


def test_blocked_app_serves_no_data_anywhere(app, monkeypatch):
    """A 503 on the login page is worthless if any other route still answers."""
    monkeypatch.setattr(config, "SECRET_KEY_IS_GENERATED", True)
    _reset_app_caches(app)
    client = app.test_client()

    for url in ["/", "/login", "/scan", "/reports", "/admin/backup/database"]:
        assert client.get(url).status_code == 503, url
    # The stylesheet still has to load, or the explanation is unreadable.
    assert client.get("/static/css/style.css").status_code == 200


def test_published_defaults_are_not_seeded_into_a_fresh_install(app, monkeypatch):
    """
    Seeding happens only while the pins table is empty, so a published PIN
    written there could not afterwards be fixed by setting the environment
    variable that was meant to prevent it. The table is left empty instead,
    and the app says what to set.
    """
    monkeypatch.setattr(config, "DEFAULT_VOLUNTEER_PIN", "1234")
    monkeypatch.setattr(config, "DEFAULT_ADMIN_PIN", "9999")
    _reset_app_caches(app)
    client = app.test_client()

    response = client.get("/login")
    assert response.status_code == 503
    assert "no_pin_configured" in _problem_ids(app)
    assert database.verify_pin("9999") is None
    assert database.verify_pin("1234") is None


def test_escape_hatch_warns_instead_of_blocking(app, monkeypatch):
    """
    A deployment already running on a default PIN cannot reach the admin page
    to change that PIN while it is locked out. ALLOW_INSECURE_DEFAULTS is the
    documented way through, and it has to be visible on every page so it
    cannot be left on.
    """
    client = app.test_client()
    assert client.get("/login").status_code == 200
    database.add_pin("admin", config.PUBLISHED_DEFAULT_PINS["admin"], "test")

    monkeypatch.setattr(config, "ALLOW_INSECURE_DEFAULTS", True)
    _reset_app_caches(app)

    response = client.get("/login")
    assert response.status_code == 200
    assert b"Insecure configuration" in response.data
    assert b"ALLOW_INSECURE_DEFAULTS" in response.data


def test_development_mode_still_seeds_the_published_defaults(app, monkeypatch):
    """
    Localhost development has to keep working with the PINs the README
    documents, or the first thing a new contributor meets is a lockout.
    """
    monkeypatch.setattr(config, "DEV_MODE", True)
    monkeypatch.setattr(config, "DEFAULT_VOLUNTEER_PIN", "1234")
    monkeypatch.setattr(config, "DEFAULT_ADMIN_PIN", "9999")
    _reset_app_caches(app)
    client = app.test_client()

    assert client.get("/login").status_code == 200
    assert database.verify_pin("9999") == "admin"


def test_published_default_literals_match_the_shipped_defaults():
    """
    The refusal compares against literals in PUBLISHED_DEFAULT_PINS. If the
    shipped defaults were changed without updating them, the gate would stop
    recognising the PINs this repository actually publishes.
    """
    assert config.PUBLISHED_DEFAULT_PINS["volunteer"] == "1234"
    assert config.PUBLISHED_DEFAULT_PINS["admin"] == "9999"
    readme = _read("README.md")
    for pin in config.PUBLISHED_DEFAULT_PINS.values():
        assert pin in readme, (
            f"{pin} is treated as published but no longer appears in README.md"
        )


@pytest.mark.parametrize(
    "dev, hatch, expected",
    [(False, False, False), (True, False, True), (False, True, True)],
)
def test_enforcement_relaxation_rules(monkeypatch, dev, hatch, expected):
    monkeypatch.setattr(config, "DEV_MODE", dev)
    monkeypatch.setattr(config, "ALLOW_INSECURE_DEFAULTS", hatch)
    assert security.enforcement_is_relaxed() is expected
    assert security.seeding_published_defaults_is_allowed() is expected
