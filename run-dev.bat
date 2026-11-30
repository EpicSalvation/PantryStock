@echo off
:: Run the PantryStock development server (HTTP, no HTTPS required for localhost).
:: Open http://localhost:5000 after it starts.
set SESSION_COOKIE_SECURE=0
:: Development mode: allows the published default PINs (1234 / 9999) and a
:: generated SECRET_KEY, which the app otherwise refuses to serve on. Both are
:: harmless on localhost and both are fatal on a public server, so never set
:: PANTRYSTOCK_DEV there. See security.py.
set PANTRYSTOCK_DEV=1
python app.py
