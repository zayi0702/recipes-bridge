# recipes-bridge

App API for the Zayi Recipes Android app, in front of Mealie
(`recipes.zayi.my.id`). A single stdlib-only Python file
(`bridge.py`, no dependencies) in `python:3.12-alpine`
containers on Oracle, blue and green on the `zayi-web`
network. Caddy routes `/api/app/*` and `/api/app-update*` on
the recipes host to this bridge. Every other path goes to
Mealie, unchanged.

## What it does

- Sign-in with the site ID and password, checked with
  zayi-auth inside the network. Returns a device token,
  stored hashed in `app-data/`. One password only. The
  Mealie API token lives in `mealie-token.txt` on the box
  and never leaves this server.
- Bilingual search index over title, tags, categories,
  tools, and ingredient foods. Mealie search alone gave
  different totals for "ayam" and "chicken" (433 vs 115,
  measured 2026-12-07). This index makes both languages
  agree. Twin tags pair into one chip.
- Home rows, filters, recipe detail, favourites (synced to
  Mealie), cooked log, shopping list (Mealie list, amounts
  merge), meal plan with shuffle and copy-last-week, share
  import through Mealie scrape with a link-only fallback,
  image proxy, update mirror with Range.

## Run

`docker-compose.yml` runs `recipes-bridge` (blue) and
`recipes-bridge-green`. Deploy: update `bridge.py`, restart
green, check `/health`, then restart blue. Rollback: swap
the Caddy upstream order or restore the previous file.

Mounted, not in this repo: `service-secret.txt` (shared with
zayi-auth, read-only), `mealie-token.txt` (Mealie API token,
read-only), `app-data/` (device tokens hashed, cooked log,
search index cache), `app-update/` (update APK and manifest,
read-only).

Tests: `python3 tests/test_bridge.py`.
