"""
Pytest fixtures for the PantryStock smoke suite.

Two rules shape everything here:

1. Never touch a real database. Every test gets a fresh SQLite file in a
   tmp_path, wired in by pointing config.DATABASE_PATH at it. database._get_connection()
   reads that value at call time, so patching the module attribute is enough —
   no environment variables, no import-order tricks.

2. Never touch the network. app.py calls the Open Food Facts API on barcode
   lookups; the fixtures below never exercise an authenticated barcode route,
   and test_smoke.py's anonymous sweep is redirected before any view body runs.
"""

import os
import sys

import pytest

# The app is a flat module layout (app.py, config.py, database.py at the repo
# root), so the repo root has to be importable.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import config  # noqa: E402
import database  # noqa: E402

# Known PINs for the test database. Deliberately not the shipped defaults, so
# a test passing can never depend on the insecure 1234/9999 values.
TEST_VOLUNTEER_PIN = "24680"
TEST_ADMIN_PIN = "13579"


@pytest.fixture
def app(tmp_path, monkeypatch):
    """A Flask app instance bound to a throwaway database."""
    db_path = tmp_path / "test_pantry.db"
    monkeypatch.setattr(config, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(database.config, "DATABASE_PATH", str(db_path))

    # Seed with test PINs rather than the shipped defaults.
    monkeypatch.setattr(config, "DEFAULT_VOLUNTEER_PIN", TEST_VOLUNTEER_PIN)
    monkeypatch.setattr(config, "DEFAULT_ADMIN_PIN", TEST_ADMIN_PIN)
    monkeypatch.setattr(database.config, "DEFAULT_VOLUNTEER_PIN", TEST_VOLUNTEER_PIN)
    monkeypatch.setattr(database.config, "DEFAULT_ADMIN_PIN", TEST_ADMIN_PIN)

    import app as app_module

    flask_app = app_module.app
    flask_app.config.update(TESTING=True)
    # Session cookies are Secure in production, which the test client does not
    # send over its pseudo-HTTP transport. Relax it so login tests can hold a session.
    flask_app.config["SESSION_COOKIE_SECURE"] = False

    # ensure_db() is a before_request hook guarded by a flag on the app object.
    # Clear it so each test re-initialises against its own tmp database.
    if hasattr(flask_app, "_db_initialized"):
        delattr(flask_app, "_db_initialized")

    yield flask_app

    if hasattr(flask_app, "_db_initialized"):
        delattr(flask_app, "_db_initialized")


@pytest.fixture
def client(app):
    """An anonymous test client."""
    return app.test_client()


def _login(client, pin):
    return client.post("/login", data={"pin": pin}, follow_redirects=False)


@pytest.fixture
def volunteer_client(app):
    """A client logged in with a volunteer-role PIN."""
    c = app.test_client()
    response = _login(c, TEST_VOLUNTEER_PIN)
    assert response.status_code == 302, (
        f"volunteer login failed: {response.status_code}"
    )
    return c


@pytest.fixture
def admin_client(app):
    """A client logged in with an admin-role PIN."""
    c = app.test_client()
    response = _login(c, TEST_ADMIN_PIN)
    assert response.status_code == 302, f"admin login failed: {response.status_code}"
    return c
