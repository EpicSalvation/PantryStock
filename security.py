"""
Startup security enforcement.

PantryStock — inventory tracking for small food pantries.
Copyright (C) 2026 The Starving Martian.
Licensed under the GNU AGPL v3.0 only. See the LICENSE file.

WHY THIS MODULE EXISTS

PantryStock is meant to be downloaded and deployed by a church volunteer, not
by a sysadmin. Two of its defaults were dangerous in exactly that situation:

  * The volunteer and admin PINs were seeded from values published in this
    repository (1234 and 9999). Admin access includes a one-click download of
    the whole database, PIN hashes and salts included, so a deployment still
    answering to 9999 has no security model at all — and "9999" is among the
    first guesses anybody makes.
  * SECRET_KEY fell back to a value generated per process. On shared hosting
    several Passenger workers each import config.py and each generate a
    different key, so sessions signed by one worker are rejected by the next
    and volunteers get logged out unpredictably, mid-shift.

Documentation did not fix either one, so the app now refuses to serve. Pages
return 503 with the specific fix rather than a blank error, because the person
who has to act on it is reading a browser, not a log file.

HOW TO GET OUT OF A LOCKOUT

A deployment that is *already* running on a default PIN cannot reach the admin
page to change that PIN while locked out. Set ALLOW_INSECURE_DEFAULTS=1, log
in, change the PIN, then remove the variable. Every page carries a warning
banner while it is set.

WHAT THIS DOES NOT DO

It does not judge PIN quality. A pantry that chooses 1111 gets no complaint,
because there is no defensible line between a weak PIN and a good one at four
digits — the brute-force protection in app.py is what defends that. This
module only refuses values that are *published*, which is a different and
unarguable problem.
"""

import config
import database


def configuration_problems():
    """
    Return the list of security problems blocking normal service.

    Each entry is a dict with:
      id     — stable identifier, used by tests
      title  — one line, shown as a heading
      detail — why it matters to this pantry
      fix    — what the deployer must actually do

    The database schema must already exist (app.py calls this after init_db),
    because the PIN check asks the database what is live rather than trusting
    config: an admin who changed the PIN through the UI is fine even though
    config.DEFAULT_ADMIN_PIN still holds the published value.
    """
    problems = []

    if config.SECRET_KEY_IS_GENERATED:
        problems.append({
            "id": "secret_key_generated",
            "title": "SECRET_KEY is not set",
            "detail": (
                "Session cookies are being signed with a key generated when "
                "this process started. On shared hosting each worker process "
                "generates a different key, so volunteers are logged out at "
                "unpredictable moments, and every restart logs everyone out."
            ),
            "fix": (
                "Set a SECRET_KEY environment variable to a long random value "
                "and restart. Generate one with: python -c \"import secrets; "
                "print(secrets.token_hex(32))\""
            ),
        })

    live_defaults = sorted(_published_default_pins_in_use())
    if live_defaults:
        problems.append({
            "id": "published_default_pin",
            "title": "A PIN published in this repository is still active",
            "detail": (
                "The {} PIN is one of the defaults printed in PantryStock's "
                "own README, so it is public knowledge. Admin access includes "
                "downloading the entire database — every PIN hash, every "
                "inventory and distribution record — in one click."
            ).format(" and ".join(live_defaults)),
            "fix": (
                "Set ALLOW_INSECURE_DEFAULTS=1, restart, sign in, change the "
                "PINs on the Admin page, then remove ALLOW_INSECURE_DEFAULTS "
                "and restart again."
            ),
        })

    if not _any_pin_configured():
        problems.append({
            "id": "no_pin_configured",
            "title": "No PINs are configured",
            "detail": (
                "PantryStock refused to seed the published default PINs, so "
                "the database has no PIN at all and nobody can sign in. This "
                "is the expected state of a fresh install that has not been "
                "given its own PINs yet."
            ),
            "fix": (
                "Set DEFAULT_VOLUNTEER_PIN and DEFAULT_ADMIN_PIN to values of "
                "your own choosing (not 1234 or 9999) and restart. They are "
                "read once, to create the first two PINs."
            ),
        })

    return problems


def _published_default_pins_in_use():
    """Roles whose published default PIN currently authenticates."""
    in_use = set()
    for role, pin in config.PUBLISHED_DEFAULT_PINS.items():
        if database.verify_pin(pin) is not None:
            in_use.add(role)
    return in_use


def _any_pin_configured():
    """True if the pins table holds at least one PIN."""
    with database.get_db() as db:
        return db.execute("SELECT COUNT(*) AS cnt FROM pins").fetchone()["cnt"] > 0


def enforcement_is_relaxed():
    """
    True when problems should warn instead of blocking.

    Development needs a working app on localhost, where neither problem is
    reachable by anyone. ALLOW_INSECURE_DEFAULTS is the deliberate, documented
    escape hatch for a live deployment that has to reach its own admin page in
    order to fix itself.
    """
    return config.DEV_MODE or config.ALLOW_INSECURE_DEFAULTS


def seeding_published_defaults_is_allowed():
    """
    Whether database.py may seed the published default PINs on first run.

    Refusing means a fresh install starts with an empty pins table instead of
    a publicly known one. That matters: the seeded value cannot be corrected by
    setting an environment variable afterwards, because seeding only happens
    while the table is empty. Leaving it empty keeps DEFAULT_ADMIN_PIN working
    as the fix.
    """
    return enforcement_is_relaxed()
