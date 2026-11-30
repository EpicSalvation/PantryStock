"""
WSGI entry point.

PantryStock — inventory tracking for small food pantries.
Copyright (C) 2026 The Starving Martian.
Licensed under the GNU AGPL v3.0 only. See the LICENSE file.

Both Gunicorn (VPS) and cPanel's Passenger look for an 'application' callable
in this module. By exposing app as 'application' here, the same code deploys
under either hosting model without changes.

Gunicorn usage:  gunicorn wsgi:application --bind 0.0.0.0:8000
Passenger:       point the cPanel "Python App" startup file at this file;
                 Passenger looks for 'application' by convention.
"""

from app import app as application

# Passenger specifically requires a callable named 'application' at module
# scope. Gunicorn can use any name via the CLI (e.g., wsgi:app), but
# 'application' is the conventional default.
