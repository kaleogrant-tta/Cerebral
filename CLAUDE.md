# Cerebral

TTA's sales dashboard: a Streamlit app fed by a weekly data refresh. This file
holds what you cannot work out from the code.

## Layout
- The app and every script live in `Cerebral/`. The app is `Cerebral/cerebral_public.py`.
- `archive/root-legacy/` holds old copies that used to sit at the repo root.
  Nothing runs from there; do not edit or import them.
- Real data is never in the repo. `tta.duckdb` (source) and `cerebral_dash.duckdb`
  (what the app reads) are git-ignored and live on Google Drive.

## Check your work
Run this from `Cerebral/` before saying a change works:

    python dev/check.py

It parses every file, builds made-up data, opens every tab and runs the unit
tests, in about a minute. GitHub runs the same script on every push
(`.github/workflows/checks.yml`). When you add a tab or a `dash_*` table, add it
to `dev/make_fixture.py` so the smoke test covers it.

`checks.py` is different: it checks the real numbers and runs inside the Monday
refresh (`.github/workflows/refresh.yml`) as a gate before the upload.

## Shipping
- App code goes live after a push to `main` and a reboot of the Streamlit Cloud app.
- Changes to ETL or `publish*.py` also need a fresh "Run workflow" of the refresh.
  "Re-run jobs" reuses the old commit.
- A fix on a side branch does nothing for the refresh until it is on `main`.

## Things to know
- The owner is a store manager, not a developer, and works from a flash drive
  by running scripts. Explain results in plain English, and hand over changes
  as something he can run, never as manual edits.
- Keep each file's existing line endings when patching, or the diff shows every line.
- `*.json` is git-ignored; config such as `Cerebral/config/takeover_goals.json`
  needs `git add -f`.
- Ask before anything that writes to the live database on Drive, and keep a
  backup first. Never upload a local `tta.duckdb` over the live one.
- No secrets in the repo. The app password belongs in Streamlit Cloud's
  secrets settings.
