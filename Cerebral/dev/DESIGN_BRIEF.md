# Cerebral design brief: "Departures"

Goal (Kaleo's words): make Cerebral "more dynamic, lively, interesting, professional... give it more character".
Today it is a tidy but anonymous white-and-green dashboard. It should look like it belongs to
The Travel Agency (TTA), a NYC cannabis dispensary whose whole brand is a travel agency.

## The idea
Cerebral is the departures hall. Stores are destinations with airport-style codes
(DTBK, 5TH, SOHO, USQ), headline numbers are boarding passes, alerts are the departures
board, weeks are flights. Use the motif with restraint: two or three strong moments
(masthead, KPI passes, board ticker), then calm, legible analytics below. No clip-art
planes everywhere, no emoji. It must still read as a serious tool a GM opens on Monday.

## Brand facts (from TTA's brand book)
- Palette "Barricade": red `#EE3923`, orange `#FA3200`, cream `#FBF6EA`. Black pages are also on-brand.
- Typeface: Orpheus Pro (commercial; not on Google Fonts). Use `'Orpheus Pro', 'Instrument Serif', Georgia, serif`
  for display, italic welcome ("psychedelic type art" spirit: big italic serif headlines).
- Imagery: sky and clouds, grainy soft gradients (a red-pink dome under a blue/lavender halo).
  Reproduce with CSS gradients + an SVG noise grain; no image files, no external images.
- Do not draw or imitate the TTA logo. Wordmark stays as text: "Cerebral" + "The Travel Agency".

## Tokens (theme.css :root). Names are a contract between agents.
Existing machine-read names must keep working: accent, accent-soft, warn, muted, bad, tint-band,
series-1..9, cat-<category>. New names:

    --brand:       #FA3200   chrome only: active nav, masthead, rules, focus
    --brand-deep:  #EE3923
    --paper:       #FBF6EA   page background
    --card:        #FFFDF7   card / panel surface
    --night:       #15110F   masthead + sidebar (dark surfaces)
    --sky:         #A9B8F2   lavender-blue halo
    --dusk:        #F6A6B4   pink dome
    --good:        (green)   positive deltas
    --bad:         (oxblood, clearly darker than --brand) negative deltas, always with an arrow or word, never colour alone
    --font-display, --font-body, --font-mono

`--accent` stays the PRIMARY DATA colour (bars, lines) and must not be the brand orange:
orange-red on a chart reads as "bad". Brand orange is for chrome. Chart colours must sit well on
the cream paper and stay colour-blind distinguishable.
Body type stays Inter; numbers stay IBM Plex Mono (it already gives the airport-board feel).

## Motion ("dynamic, lively")
- KPI numbers count up / flip in on load; cards and sections fade-and-rise in a short stagger.
- Hover lift on cards and pills; active nav pill slides/glows; charts animate in.
- Subtle only: 150-450 ms, ease-out, nothing loops forever except an optional very slow sky drift in the masthead.
- Everything wrapped in `@media (prefers-reduced-motion: no-preference)`.
- NEVER animate with `transform` on an ancestor of a Streamlit dropdown/popover: it breaks menu positioning
  (this bug has been fixed once already in theme.css; read the note there).

## Hard rules for every agent
1. Display only. Do not change any number, query, filter, threshold or data logic. No change to `publish*.py`, `tta_*.py`, `checks.py`, ETL.
2. `python dev/smoke_test.py` must still PASS when you finish. Deep links `?tab=<slug>` must keep working.
3. No new pip packages. App is deployed on Streamlit Cloud (`streamlit>=1.45`; installed here: see `pip show streamlit`).
4. Stay inside the files you own (listed in your task). If you need something from another agent's file, use the token/API names in this brief, and write a note in `dev/handoff/<your-name>.md` instead of editing their file.
5. Copy is plain English, professional but conversational. Never invent figures in copy; numbers come from the data.
6. theme.css: the first `:root { }` block is machine-read (see the comment at the top of that file). Follow its rules exactly.
7. Do not `git commit`, `git stash`, `git checkout` or reset anything. Other agents are editing the same working tree right now.
8. The fake data file `Cerebral/cerebral_dash.duckdb` is already installed. Never delete it. Always pass `--keep` to `dev/screenshot.py`, use your own `--port`, and pass `--out` as an ABSOLUTE path under `dev/shots/<your-name>/`.
9. Look at your own screenshots (Read the PNGs) and iterate until it looks designed, not just restyled. Check 1440 wide and phone (390x844).
10. Light theme only; do not add a dark mode. ASCII only in .py files (use \uXXXX escapes for special characters).
