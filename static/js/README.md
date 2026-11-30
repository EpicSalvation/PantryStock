# Vendored third-party JavaScript

PantryStock ships the one JavaScript library it needs instead of loading it
from a CDN at runtime.

## Why it is vendored rather than loaded from unpkg.com

The barcode scanner used to pull `html5-qrcode` from `https://unpkg.com` on
every visit to the Scan page. That had two consequences a pantry actually
feels:

1. **It breaks mid-pantry-day.** If unpkg is down, slow, or blocked by the
   church's network filter, scanning stops working while volunteers are
   standing at the receiving table. Nothing in the app can recover from that,
   and the page gives no useful error.
2. **It is a third party with script access to a page behind a PIN.** A
   hijacked or substituted CDN response runs arbitrary JavaScript on the same
   origin as the rest of PantryStock, including the pages where volunteers
   type PINs. A subresource-integrity hash would have closed the tampering
   half of that, but not the outage half.

Vendoring closes both, and it makes the download from GitHub self-contained:
unzip it onto a host and the scanner works with no outbound requests at all.
With no CDN in the page, `script-src` in the Content-Security-Policy
(`templates/base.html`) is now `'self'`.

## What is here

| File | Origin |
| --- | --- |
| `html5-qrcode-2.3.8.min.js` | https://unpkg.com/html5-qrcode@2.3.8/html5-qrcode.min.js |
| `html5-qrcode-LICENSE.txt` | https://unpkg.com/html5-qrcode@2.3.8/LICENSE |

* **Library:** html5-qrcode 2.3.8 — https://github.com/mebjas/html5-qrcode
* **Copyright:** 2020 Minhaz (`minhazav@gmail.com`)
* **License:** Apache License 2.0 (full text in `html5-qrcode-LICENSE.txt`)
* **SHA-256:** `660b12437b1d747e3e68b8be0685c08cb728140110ad213f167b14b66f8b1d8e`

The file is **byte-identical to the published package** — no edits, no
re-minification, no prepended banner. That is deliberate: it means anyone can
re-download the upstream artifact and confirm the hash matches, which is the
only way to tell a vendored dependency from an unreviewed blob. CI checks the
hash on every run (`.github/workflows/ci.yml`), so an accidental edit or a
line-ending conversion fails the build.

Apache 2.0 is compatible with PantryStock's own AGPL-3.0-only license: it
permits redistribution provided the license text travels with the file and
the copyright notice is retained, which is what this directory does. The
upstream package contains no `NOTICE` file, so section 4(d) does not apply.

## Updating the library

```bash
curl -O https://unpkg.com/html5-qrcode@<version>/html5-qrcode.min.js
curl -o html5-qrcode-LICENSE.txt https://unpkg.com/html5-qrcode@<version>/LICENSE
sha256sum html5-qrcode.min.js
```

Then rename the file to include the version, update the `<script src>` in
`templates/scan.html`, update the hash in this file and in
`tests/test_hardening.py` (`VENDORED_SCANNER_SHA256`), and run the suite.
Keeping the version in the filename means a stale browser or proxy cache
cannot serve the old library against new app code.
