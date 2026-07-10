@echo off
:: Run the PantryStock development server (HTTP, no HTTPS required for localhost).
:: Open http://localhost:5000 after it starts.
set SESSION_COOKIE_SECURE=0
python app.py
