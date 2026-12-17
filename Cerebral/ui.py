"""
ui.py -- Cerebral's reusable display components ("Departures" design).

Display only: nothing here queries data or changes a number. Every public
function is safe to call with None / NaN / empty values, and every piece of
text you pass in is HTML-escaped for you.

    import ui

    ui.section("Loyalty", kicker="Customers", blurb="Who is in the programme.")
    ui.kpi_row([
        ui.kpi("Net sales", "$625,200", "+7.4%", delta_note="on the week before",
               help="Sales after discounts."),
        ui.kpi("Baskets", "10,409", "-1.2%"),
    ])
    ui.empty("No brand data for the selected stores and window.")

The stylesheet for these components ships from this module (class names all
start with cb-) and is injected automatically, once per script run, by the
first component that renders. theme.css does not style cb-* classes.

This module imports nothing from cerebral_public.py, so tab modules can use it.
"""
from __future__ import annotations

import html as _html
import math
import re

import streamlit as st

__all__ = [
    "inject_css", "masthead", "board", "kpi", "kpi_row", "kpi_card", "section",
    "empty", "sidebar_brand", "sidebar_stamp", "sidebar_note", "footer",
    "store_code", "fmt_day", "flap",
]

# Airport-style codes for the four stores. Unknown names fall back to their
# first four letters, so a fifth store still gets a code.
STORE_CODES = {
    "dtbk": "DTBK", "downtown brooklyn": "DTBK",
    "5th avenue": "5TH", "5th ave": "5TH", "fifth avenue": "5TH",
    "soho": "SOHO",
    "union square": "USQ", "usq": "USQ",
}

_DISPLAY = "'Orpheus Pro', 'Instrument Serif', Georgia, 'Times New Roman', serif"

# fractal noise, tiled: the film grain over the masthead sky
_GRAIN = ("url(\"data:image/svg+xml;utf8,"
          "%3Csvg xmlns='http://www.w3.org/2000/svg' width='220' height='220'%3E"
          "%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.9' "
          "numOctaves='2' stitchTiles='stitch'/%3E%3CfeColorMatrix type='saturate' values='0'/%3E"
          "%3C/filter%3E%3Crect width='220' height='220' filter='url(%23n)' opacity='.55'/%3E"
          "%3C/svg%3E\")")

_CSS = r"""
@import url('https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&display=swap');

/* the element that carries this stylesheet takes no room on the page */
[data-testid="stElementContainer"]:has(style[data-cb]) { display: none; }

.cb-mast, .cb-passes, .cb-section, .cb-empty, .cb-foot, .cb-side, .cb-board-head {
  --cb-display: __DISPLAY__;
  --cb-mono: var(--font-mono, 'IBM Plex Mono', ui-monospace, Menlo, monospace);
  --cb-body: var(--font-body, 'Inter', system-ui, sans-serif);
  --cb-ink: var(--ink, #1D1512);
  --cb-muted: var(--muted, #74655A);
  --cb-rule: var(--rule, #CFC3B4);
  --cb-ease: cubic-bezier(.16, 1, .3, 1);
}

/* ------------------------------------------------------------ masthead */
.cb-mast {
  position: relative;
  overflow: hidden;
  isolation: isolate;
  container: cbmast / inline-size;      /* sizes follow the band, not the window (the sidebar may be open) */
  border-radius: 14px;
  color: var(--night, #15110F);
  background: linear-gradient(180deg, #8C9EEB 0%, var(--sky, #A9B8F2) 52%, #CDD0F6 100%);
}
.cb-mast--board { border-radius: 14px 14px 0 0; }
.cb-mast::before {                       /* the dome: red core, pink rim */
  content: "";
  position: absolute; inset: -20% -10% -10% -10%;
  z-index: -2;
  background:
    radial-gradient(21% 96% at 46% 128%,
      var(--brand-deep, #EE3923) 0%, var(--brand, #FA3200) 34%,
      var(--dusk, #F6A6B4) 66%, rgba(246, 166, 180, .4) 84%, rgba(246, 166, 180, 0) 100%),
    radial-gradient(40% 70% at 4% -10%, rgba(255, 253, 247, .55) 0%, rgba(255, 253, 247, 0) 100%);
}
.cb-mast::after {                        /* grain */
  content: "";
  position: absolute; inset: 0;
  z-index: -1;
  background-image: __GRAIN__;
  mix-blend-mode: soft-light;
  opacity: .9;
  pointer-events: none;
}
.cb-mast-in {
  display: flex; align-items: flex-end; justify-content: space-between;
  gap: 1.5rem;
  padding: 1.05rem 1.6rem 1.1rem 1.6rem;
}
.cb-mast .cb-mast-org {
  margin: 0 0 .1rem .15rem;
  font: 600 .74rem/1.2 var(--cb-body);
  letter-spacing: .02em;
  color: inherit;
}
.cb-mast h1.cb-wordmark {
  margin: 0; padding: 0;
  font-family: var(--cb-display) !important;
  font-style: italic; font-weight: 400;
  font-size: clamp(3rem, 5.4vw, 4.6rem);
  font-size: clamp(2.7rem, 9.5cqi, 4.6rem);
  white-space: nowrap;
  line-height: .86; letter-spacing: -.02em;
  color: inherit !important;
  text-shadow: none;
}
.cb-mast h1.cb-wordmark a, .cb-mast h1.cb-wordmark [data-testid="stHeaderActionElements"] { display: none; }
.cb-mast-id { flex: none; }
.cb-mast-info { display: flex; flex-direction: column; align-items: flex-end; gap: .55rem; min-width: 0; }
.cb-codes { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: .3rem; margin: 0; padding: 0; list-style: none; }
.cb-codes li {
  margin: 0; padding: .16rem .5rem .14rem;
  font: 600 .86rem/1.25 var(--cb-mono);
  letter-spacing: .06em;
  border-radius: 5px;
  background: var(--night, #15110F);
  color: var(--on-night, #FBF6EA);
}
.cb-codes li.cb-off {                     /* not in view: an empty gate, not a cancelled one */
  background: rgba(255, 253, 247, .22);
  color: rgba(21, 17, 15, .62);
  font-weight: 500;
  box-shadow: inset 0 0 0 1px rgba(21, 17, 15, .26);
}
.cb-codes li.cb-on::before {             /* lamp: lit gates only (shape, not colour alone) */
  content: ""; display: inline-block;
  width: .38rem; height: .38rem; margin-right: .4rem;
  border-radius: 50%;
  background: var(--brand, #FA3200);
  vertical-align: .12em;
}
.cb-codes--all li.cb-on::before { display: none; }
.cb-facts { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: .2rem 1.4rem; margin: 0; }
.cb-facts div { text-align: right; }
.cb-facts dt {
  margin: 0;
  font: 500 .68rem/1.3 var(--cb-body);
  color: rgba(21, 17, 15, .72);
}
.cb-facts dd {
  margin: 0;
  font: 600 .9rem/1.3 var(--cb-mono);
  color: var(--night, #15110F);
  white-space: nowrap;
}
/* compact: the slim band used on every group but Overview */
.cb-mast--compact { border-radius: 12px; margin-bottom: .55rem; }
.cb-mast--compact .cb-mast-in { align-items: center; gap: 1rem; padding: .5rem 1.15rem .55rem 1.25rem; }
.cb-mast--compact .cb-mast-id { display: flex; align-items: baseline; gap: .7rem; min-width: 0; }
.cb-mast--compact h1.cb-wordmark { order: 0; font-size: 2.05rem; line-height: 1; letter-spacing: -.015em; }
.cb-mast--compact .cb-mast-org { order: 1; margin: 0; white-space: nowrap; font-size: .72rem; }
.cb-mast--compact .cb-mast-info { flex-direction: row; align-items: center; gap: .4rem 1.5rem; flex-wrap: wrap; justify-content: flex-end; }
.cb-mast--compact .cb-codes li { font-size: .76rem; padding: .12rem .42rem .1rem; }
.cb-mast--compact .cb-facts { gap: .1rem 1.2rem; }
.cb-mast--compact .cb-facts dt { font-size: .62rem; line-height: 1.2; }
.cb-mast--compact .cb-facts dd { font-size: .8rem; line-height: 1.25; }
.cb-mast--compact::before {
  background:
    radial-gradient(15% 150% at 31% 172%,
      var(--brand-deep, #EE3923) 0%, var(--brand, #FA3200) 30%,
      var(--dusk, #F6A6B4) 64%, rgba(246, 166, 180, .4) 84%, rgba(246, 166, 180, 0) 100%),
    radial-gradient(40% 70% at 4% -10%, rgba(255, 253, 247, .55) 0%, rgba(255, 253, 247, 0) 100%);
}
@container cbmast (max-width: 860px) {
  .cb-mast--compact .cb-facts div:nth-child(2) { display: none; }      /* "Window" is also in the sidebar */
}
@container cbmast (max-width: 640px) {
  .cb-mast--compact .cb-mast-org { display: none; }
}
@media (max-width: 760px) {
  .cb-mast.cb-mast--compact .cb-mast-in { flex-direction: row; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: .35rem .8rem; padding: .55rem .85rem .6rem .95rem; }
  .cb-mast--compact .cb-mast-org { display: none; }
  .cb-mast--compact h1.cb-wordmark { font-size: 1.9rem; }
  .cb-mast.cb-mast--compact .cb-mast-info { display: contents; }
  .cb-mast.cb-mast--compact .cb-codes { justify-content: flex-end; flex-wrap: nowrap; gap: .22rem; }
  .cb-mast--compact .cb-codes li { font-size: .7rem; padding: .1rem .34rem .08rem; letter-spacing: .04em; }
  .cb-mast.cb-mast--compact .cb-facts { flex: 1 1 100%; justify-content: flex-start; gap: 0 1rem; }
  .cb-mast.cb-mast--compact .cb-facts div { display: flex; align-items: baseline; gap: .35rem; }
  .cb-mast.cb-mast--compact .cb-facts div:nth-child(2) { display: none; }
  .cb-mast.cb-mast--compact::before {
    background:
      radial-gradient(46% 120% at 86% 150%,
        var(--brand-deep, #EE3923) 0%, var(--brand, #FA3200) 26%,
        var(--dusk, #F6A6B4) 60%, rgba(246, 166, 180, 0) 100%);
  }
}
@media (max-width: 760px) {
  .cb-mast-in { flex-direction: column; align-items: flex-start; gap: .8rem; padding: 1rem 1.05rem 1rem; }
  .cb-mast-info { align-items: flex-start; }
  .cb-codes, .cb-facts { justify-content: flex-start; }
  .cb-facts div { text-align: left; }
  .cb-mast::before {
    background:
      radial-gradient(70% 62% at 78% 112%,
        var(--brand-deep, #EE3923) 0%, var(--brand, #FA3200) 26%,
        var(--dusk, #F6A6B4) 60%, rgba(246, 166, 180, 0) 100%);
  }
  .cb-facts dd, .cb-facts dt { text-shadow: 0 0 10px rgba(255, 253, 247, .5); }
  .cb-facts { gap: .2rem 1.2rem; }
  .cb-facts div:nth-child(2) { display: none; }      /* phones: first and last fact only */
}

/* ------------------------------------------------------ departures board */
[class*="st-key-cb_board"].stVerticalBlock, div.st-key-cb_board {
  gap: 0 !important;
  margin-top: 0;
  padding: .35rem .5rem .45rem;
  background: var(--night, #15110F);
  border-radius: 0 0 14px 14px;
}
.cb-board-head {
  display: grid; grid-template-columns: 8.6rem minmax(0, 1fr) auto;
  gap: .9rem;
  margin: 0 0 .15rem;
  padding: .3rem .75rem .3rem;
  white-space: nowrap; overflow: hidden;
  border-bottom: 1px solid var(--night-line, rgba(251, 246, 234, .14));
  font: 500 .66rem/1.3 var(--cb-mono);
  letter-spacing: .08em;
  color: var(--on-night-dim, #B9AC9C);
}
.cb-board-head span:last-child { text-align: right; }
.st-key-cb_board [data-testid="stMarkdownContainer"]:has(> .cb-board-head) { margin-bottom: 0 !important; }
.st-key-cb_board [data-testid="stElementContainer"]:has(.cb-board-head),
.st-key-cb_board [data-testid="stMarkdown"]:has(.cb-board-head) { height: auto !important; min-height: 0; overflow: visible; }
.st-key-cb_board [class*="st-key-cb_board_row_"],
.st-key-cb_board .stButton,
.st-key-cb_board .stButton button > div,
.st-key-cb_board .stButton button > div > span,
.st-key-cb_board .stButton button > div > span > span { width: 100% !important; max-width: none; display: block; }
.st-key-cb_board .stButton button {
  width: 100%; min-height: 0;
  display: block;
  padding: .36rem .75rem;
  border: 0; border-radius: 6px;
  background: transparent;
  color: var(--on-night, #FBF6EA);
  text-align: left;
  box-shadow: none;
  transition: background 160ms ease-out;
}
.st-key-cb_board .stButton button:hover,
.st-key-cb_board .stButton button:focus-visible { background: rgba(251, 246, 234, .09); color: var(--on-night, #FBF6EA); }
.st-key-cb_board .stButton button:focus-visible { outline: 2px solid var(--brand, #FA3200); outline-offset: -2px; }
.st-key-cb_board .stButton button [data-testid="stMarkdownContainer"] { width: 100%; }
.st-key-cb_board .stButton button p {
  width: 100%; max-width: none;      /* the page caps paragraphs at reading width */
  display: grid; grid-template-columns: 8.6rem 1fr auto;
  align-items: baseline; gap: .9rem;
  margin: 0;
  font: 400 .9rem/1.4 var(--font-body, 'Inter', system-ui, sans-serif);
  color: #F7EBD3;
  text-align: left;
}
.st-key-cb_board .stButton button p strong {
  font: 600 .72rem/1.4 var(--font-mono, 'IBM Plex Mono', monospace);
  letter-spacing: .07em; text-transform: uppercase;
  color: #FFC24D;
  white-space: nowrap;
}
.st-key-cb_board .stButton button p strong::before {
  content: ""; display: inline-block;
  width: .5rem; height: .5rem; margin-right: .5rem;
  border-radius: 50%;
  background: currentColor;
  box-shadow: 0 0 8px currentColor;
  vertical-align: .02em;
}
.st-key-cb_board [class*="_tone_bad"] button p strong { color: #FF7B5C; }
.st-key-cb_board [class*="_tone_bad"] button p strong::before { border-radius: 1px; }   /* square lamp: shape, not colour alone */
.st-key-cb_board [class*="_tone_warn"] button p strong { color: #FFC24D; }
.st-key-cb_board [class*="_tone_ok"] button p strong { color: #86E0A9; }
.st-key-cb_board [class*="_tone_info"] button p strong { color: #B9C5F6; }
.st-key-cb_board .stButton button p em {
  font: 500 .74rem/1.4 var(--font-mono, 'IBM Plex Mono', monospace);
  font-style: normal;
  letter-spacing: .03em;
  color: var(--on-night-dim, #B9AC9C);
  white-space: nowrap;
  transition: color 160ms ease-out;
}
.st-key-cb_board .stButton button p em::after { content: " \203A"; color: var(--brand, #FA3200); font-weight: 700; }
.st-key-cb_board .stButton button:hover p em { color: var(--on-night, #FBF6EA); }
@media (max-width: 760px) {
  .cb-board-head { display: none; }
  .st-key-cb_board [class*="_row_3_"], .st-key-cb_board [class*="_row_4_"] { display: none !important; }
  .st-key-cb_board .stButton button p { grid-template-columns: 1fr auto; gap: .1rem .6rem; }
  .st-key-cb_board .stButton button p strong { grid-column: 1; }
  .st-key-cb_board .stButton button p em { grid-column: 2; grid-row: 1; }
  .st-key-cb_board .stButton button { padding: .45rem .55rem; border-bottom: 1px solid rgba(251, 246, 234, .1); border-radius: 0; }
}

/* ------------------------------------------------------------ navigation */
.st-key-cb_nav { gap: .35rem !important; }
.st-key-cb_nav .st-key-nav_group, .st-key-cb_nav [class*="st-key-nav_sec_"],
.st-key-cb_nav .st-key-nav_group [data-testid="stButtonGroup"],
.st-key-cb_nav .st-key-nav_group [role="radiogroup"] { width: 100% !important; max-width: none !important; }
.st-key-nav_group [role="radiogroup"] {
  gap: .1rem 1.5rem !important;
  padding: 0 .1rem !important;
  background: transparent !important;
  border: 0 !important; border-radius: 0 !important;
  border-bottom: 1px solid var(--rule, #CFC3B4) !important;
  box-shadow: none !important;
}
.st-key-nav_group [data-testid="stButtonGroup"] button[data-variant="pills"] {
  position: relative;
  min-height: 0;
  padding: .2rem .05rem .5rem !important;
  background: transparent !important;
  border: 0 !important; border-radius: 0 !important;
  box-shadow: none !important;
  color: var(--muted, #74655A) !important;
  transform: none !important;
}
.st-key-nav_group [data-testid="stButtonGroup"] button[data-variant="pills"] p {
  font-family: __DISPLAY__ !important;
  font-style: italic; font-weight: 400 !important;
  font-size: 1.5rem !important; line-height: 1.15 !important;
  letter-spacing: -.005em;
  color: inherit !important;
}
.st-key-nav_group [data-testid="stButtonGroup"] button[data-variant="pills"]::after {
  content: ""; position: absolute; left: 0; right: 0; bottom: -1px;
  height: 3px; border-radius: 3px 3px 0 0;
  background: var(--brand, #FA3200);
  transform: scaleX(0); transform-origin: 0 50%;
  transition: transform 260ms cubic-bezier(.16, 1, .3, 1);
}
.st-key-nav_group [data-testid="stButtonGroup"] button[data-variant="pills"]:hover { color: var(--ink, #1D1512) !important; }
.st-key-nav_group [data-testid="stButtonGroup"] button[data-variant="pills"]:hover::after { transform: scaleX(.35); }
.st-key-nav_group [data-testid="stButtonGroup"] button[data-variant="pills"][aria-checked="true"] { color: var(--ink, #1D1512) !important; }
.st-key-nav_group [data-testid="stButtonGroup"] button[data-variant="pills"][aria-checked="true"]::after { transform: scaleX(1); }
.st-key-nav_group [data-testid="stButtonGroup"] button[data-variant="pills"]:focus-visible { outline: 2px solid var(--brand, #FA3200); outline-offset: 3px; }

[class*="st-key-nav_sec_"] [role="radiogroup"] {
  gap: .35rem !important;
  padding: 0 !important;
  background: transparent !important;
  border: 0 !important; box-shadow: none !important;
}
[class*="st-key-nav_sec_"] [data-testid="stButtonGroup"] button[data-variant="pills"] {
  min-height: 0;
  padding: .28rem .8rem !important;
  border-radius: 999px !important;
  border: 1px solid var(--rule, #CFC3B4) !important;
  background: var(--card, #FFFDF7) !important;
  color: var(--body, #4A3B34) !important;
  box-shadow: none !important;
}
[class*="st-key-nav_sec_"] [data-testid="stButtonGroup"] button[data-variant="pills"] p {
  font-family: var(--font-body, 'Inter', system-ui, sans-serif) !important;
  font-size: .84rem !important; font-weight: 500 !important;
  color: inherit !important;
}
[class*="st-key-nav_sec_"] [data-testid="stButtonGroup"] button[data-variant="pills"]:hover { border-color: var(--ink, #1D1512) !important; color: var(--ink, #1D1512) !important; }
[class*="st-key-nav_sec_"] [data-testid="stButtonGroup"] button[data-variant="pills"][aria-checked="true"] {
  background: var(--night, #15110F) !important;
  border-color: var(--night, #15110F) !important;
  color: var(--on-night, #FBF6EA) !important;
}
[class*="st-key-nav_sec_"] [data-testid="stButtonGroup"] button[data-variant="pills"][aria-checked="true"] p { font-weight: 600 !important; }
[class*="st-key-nav_sec_"] [data-testid="stButtonGroup"] button[data-variant="pills"][aria-checked="true"] p::before {
  content: ""; display: inline-block;
  width: .42rem; height: .42rem; margin-right: .45rem;
  border-radius: 50%; background: var(--brand, #FA3200);
  vertical-align: .08em;
}
@media (max-width: 760px) {
  /* every area stays on screen: three to a row, each on its own hairline */
  .st-key-nav_group [role="radiogroup"] {
    display: grid !important; grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: .15rem .9rem !important; padding: 0 !important;
    border-bottom: 0 !important; overflow: visible;
  }
  .st-key-nav_group [data-testid="stButtonGroup"] button[data-variant="pills"] {
    width: 100%; min-width: 0; justify-content: flex-start;
    padding: .42rem 0 .4rem !important;
    border-bottom: 1px solid var(--rule, #CFC3B4) !important;
    text-align: left;
  }
  .st-key-nav_group [data-testid="stButtonGroup"] button[data-variant="pills"] p { font-size: 1.24rem !important; white-space: nowrap; }
  .st-key-cb_nav { gap: .6rem !important; }
  [class*="st-key-nav_sec_"] [role="radiogroup"] { flex-wrap: wrap !important; overflow: visible; }
}

/* ------------------------------------------------------- boarding passes */
.cb-passes {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 10.4rem), 1fr));
  gap: .8rem;
  margin: .1rem 0 .7rem;
}
.cb-passes[style*="--cols"] { grid-template-columns: repeat(var(--cols), minmax(0, 1fr)); }
.cb-passes > .cb-pass:only-child { max-width: 24rem; }
@media (max-width: 640px) {
  .cb-passes, .cb-passes[style*="--cols"] { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .cb-passes > .cb-pass:last-child:nth-child(odd) { grid-column: 1 / -1; max-width: none; }
}
.cb-pass {
  container-type: inline-size;
  position: relative;
  min-width: 0;
}
.cb-pass-in {
  position: relative;
  display: flex; align-items: stretch;
  height: 100%;
  background: var(--card, #FFFDF7);
  border: 1px solid var(--cb-rule);
  border-radius: 10px;
  box-shadow: 0 1px 0 rgba(29, 21, 18, .04), 0 6px 16px -12px rgba(29, 21, 18, .35);
  transition: box-shadow 200ms ease-out, border-color 200ms ease-out;
}
.cb-pass-in::before {                    /* carrier stripe */
  content: ""; position: absolute; left: -1px; top: 10px; bottom: 10px; width: 3px;
  border-radius: 0 3px 3px 0;
  background: var(--brand, #FA3200);
}
.cb-pass:hover .cb-pass-in { border-color: #B7A996; box-shadow: 0 1px 0 rgba(29, 21, 18, .05), 0 12px 22px -14px rgba(29, 21, 18, .5); }
.cb-pass-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; padding: .7rem .8rem .7rem 1rem; }
.cb-pass-main .cb-pass-value { margin-top: auto; }
.cb-pass-label {
  display: flex; align-items: flex-start; gap: .4rem;
  margin: 0 0 .28rem;
  font: 500 .7rem/1.3 var(--cb-mono);
  letter-spacing: .05em; text-transform: uppercase;
  color: var(--cb-muted);
}
.cb-help {
  flex: none;
  display: inline-grid; place-items: center;
  width: 1rem; height: 1rem; margin-top: -.02rem;
  border: 1px solid var(--cb-rule); border-radius: 50%;
  font: 600 .62rem/1 var(--cb-body);
  letter-spacing: 0; text-transform: none;
  color: var(--cb-muted);
  cursor: help;
}
.cb-help:hover, .cb-help:focus { border-color: var(--cb-ink); color: var(--cb-ink); outline: none; }
.cb-help:focus-visible { outline: 2px solid var(--brand, #FA3200); outline-offset: 2px; }
.cb-help::after {
  content: attr(data-tip);
  position: absolute; left: .5rem; right: .5rem; top: 2.1rem; z-index: 30;
  padding: .55rem .7rem;
  border-radius: 8px;
  background: var(--night, #15110F);
  color: var(--on-night, #FBF6EA);
  font: 400 .78rem/1.45 var(--cb-body);
  letter-spacing: 0; text-transform: none; text-align: left;
  box-shadow: 0 10px 24px -10px rgba(21, 17, 15, .6);
  opacity: 0; visibility: hidden; pointer-events: none;
  transition: opacity 140ms ease-out;
}
.cb-help:hover::after, .cb-help:focus::after { opacity: 1; visibility: visible; }
/* the open tip must sit above whatever the page draws next (dividers, charts) and above the cards beside it */
.cb-pass:has(.cb-help:hover), .cb-pass:has(.cb-help:focus) { z-index: 5; }
[data-testid="stElementContainer"]:has(.cb-help:hover),
[data-testid="stElementContainer"]:has(.cb-help:focus) { position: relative; z-index: 40; }
.cb-pass-value {
  font: 600 1.62rem/1.12 var(--cb-mono);
  font-size: clamp(1rem, calc((100cqi - 2rem) / (var(--len, 8) * .62)), 1.62rem);
  letter-spacing: -.035em;
  color: var(--cb-ink);
  white-space: nowrap;
  perspective: 300px;
}
.cb-pass--stub .cb-pass-value { font-size: clamp(1rem, calc((100cqi - 7.6rem) / (var(--len, 8) * .62)), 1.62rem); }
.cb-passes:has(.cb-pass--stub) .cb-pass--plain .cb-pass-in::after {    /* no delta, beside passes that have one: it ends in a printed code instead of a gap */
  content: ""; position: absolute; right: .85rem; top: .85rem; bottom: .85rem; width: 2.1rem;
  background: repeating-linear-gradient(90deg,
    var(--cb-rule) 0 2px, transparent 2px 4px, var(--cb-rule) 4px 5px, transparent 5px 8px,
    var(--cb-rule) 8px 11px, transparent 11px 13px, var(--cb-rule) 13px 14px, transparent 14px 17px);
  opacity: .75;
  pointer-events: none;
}
.cb-passes:has(.cb-pass--stub) .cb-pass--plain .cb-pass-main { padding-right: 3.5rem; }
.cb-passes:has(.cb-pass--stub) .cb-pass--plain .cb-pass-value { font-size: clamp(1rem, calc((100cqi - 4.7rem) / (var(--len, 8) * .62)), 1.62rem); }
.cb-pass-note { margin-top: .3rem; font: 400 .74rem/1.35 var(--cb-body); color: var(--cb-muted); }
.cb-pass-stub {
  position: relative;
  flex: none; width: 5.5rem;
  display: flex; flex-direction: column; justify-content: center; gap: .1rem;
  padding: .6rem .5rem .6rem .8rem;
  border-left: 1.5px dashed var(--cb-rule);
  color: var(--cb-muted);
}
.cb-pass-stub::before, .cb-pass-stub::after {       /* punched notches */
  content: ""; position: absolute; left: -8px;
  width: 14px; height: 14px; border-radius: 50%;
  background: var(--paper, #FBF6EA);
  box-shadow: inset 0 0 0 1px var(--cb-rule);
}
.cb-pass-stub::before { top: -8px; clip-path: inset(50% 0 0 0); }
.cb-pass-stub::after { bottom: -8px; clip-path: inset(0 0 50% 0); }
.cb-pass-delta { font: 600 .98rem/1.2 var(--cb-mono); letter-spacing: -.02em; white-space: nowrap; }
.cb-pass-arrow { display: inline-block; margin-right: .22rem; font-family: var(--cb-body); font-weight: 700; }
.cb-pass-word { font: 400 .68rem/1.3 var(--cb-body); color: var(--cb-muted); }
.cb-tone-good .cb-pass-delta { color: var(--good, #1F7A4D); }
.cb-tone-bad .cb-pass-delta { color: var(--bad, #8E1F14); }
.cb-tone-flat .cb-pass-delta { color: var(--cb-ink); }
@container (max-width: 13.9rem) {
  .cb-passes:has(.cb-pass--stub) .cb-pass--plain .cb-pass-in::after { display: none; }
  .cb-passes:has(.cb-pass--stub) .cb-pass--plain .cb-pass-main { padding-right: .8rem; }
  .cb-passes:has(.cb-pass--stub) .cb-pass--plain .cb-pass-value { font-size: clamp(1rem, calc((100cqi - 2rem) / (var(--len, 8) * .62)), 1.62rem); }
  .cb-pass-in { flex-direction: column; }
  .cb-pass-main { padding-bottom: .5rem; }
  .cb-pass--stub .cb-pass-value { font-size: clamp(1rem, calc((100cqi - 2rem) / (var(--len, 8) * .62)), 1.38rem); }
  .cb-pass-stub {
    width: auto; flex-direction: row; flex-wrap: wrap; align-items: baseline; justify-content: flex-start; gap: .1rem .45rem;
    padding: .4rem .8rem .5rem 1rem;
    border-left: 0; border-top: 1.5px dashed var(--cb-rule);
  }
  .cb-pass-stub::before, .cb-pass-stub::after { top: -8px; bottom: auto; clip-path: inset(0 0 0 50%); }
  .cb-pass-stub::after { left: auto; right: -8px; clip-path: inset(0 50% 0 0); }
}

.cb-sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }

/* split-flap text */
.cb-flap { display: inline-block; white-space: nowrap; }
.cb-flap > span { display: inline-block; white-space: pre; }

/* -------------------------------------------------------- section header */
.cb-section { margin: .5rem 0 .9rem; padding-bottom: .7rem; border-bottom: 1px solid var(--cb-rule); }
.cb-section .cb-kicker {
  display: flex; align-items: center; gap: .5rem;
  margin: 0 0 .2rem;
  font: 500 .72rem/1.3 var(--cb-mono);
  letter-spacing: .04em;
  color: var(--cb-muted);
}
.cb-section .cb-kicker::before { content: ""; width: 1.4rem; height: 2px; background: var(--brand, #FA3200); }
.cb-section h2.cb-section-title {
  margin: 0; padding: 0;
  font-family: var(--cb-display) !important;
  font-style: italic; font-weight: 400;
  font-size: clamp(1.75rem, 2.6vw, 2.3rem);
  line-height: 1.05; letter-spacing: -.012em;
  color: var(--cb-ink);
}
.cb-section h2.cb-section-title a { display: none; }
.cb-section .cb-blurb { margin: .45rem 0 0; max-width: 46rem; font: 400 .93rem/1.55 var(--cb-body); color: var(--body, #4A3B34); }

/* ----------------------------------------------------------- empty state */
.cb-empty {
  display: flex; align-items: center; gap: 1rem;
  margin: .2rem 0 .6rem;
  padding: .95rem 1.1rem;
  border: 1.5px dashed var(--cb-rule);
  border-radius: 10px;
  background: color-mix(in srgb, var(--card, #FFFDF7) 60%, transparent);
}
.cb-empty-mark {                          /* a route with no arrival yet */
  flex: none; position: relative;
  width: 3.2rem; height: 1.7rem;
  border: 1.5px dashed var(--cb-muted); border-bottom: 0;
  border-radius: 3.2rem 3.2rem 0 0;
  opacity: .75;
}
.cb-empty-mark::before, .cb-empty-mark::after {
  content: ""; position: absolute; bottom: -4px;
  width: 8px; height: 8px; border-radius: 50%;
}
.cb-empty-mark::before { left: -5px; background: var(--cb-ink); }
.cb-empty-mark::after { right: -5px; background: var(--card, #FFFDF7); box-shadow: inset 0 0 0 1.5px var(--cb-ink); }
.cb-empty-title { margin: 0; font: italic 400 1.22rem/1.2 var(--cb-display); color: var(--cb-ink); }
.cb-empty-msg { margin: .12rem 0 0; max-width: 44rem; font: 400 .9rem/1.5 var(--cb-body); color: var(--body, #4A3B34); }
.cb-empty-hint { margin: .25rem 0 0; font: 400 .8rem/1.45 var(--cb-body); color: var(--cb-muted); }
.cb-empty code { font: 500 .82em var(--cb-mono); padding: .05em .3em; border-radius: 4px; background: rgba(29, 21, 18, .06); color: inherit; }
@media (max-width: 520px) { .cb-empty-mark { display: none; } }

/* --------------------------------------------------------------- sidebar */
.cb-side { color: var(--on-night, #FBF6EA); }
.cb-side-brand { margin: 0 0 1.1rem; }
.cb-side-brand .cb-side-word { display: block; font: italic 400 2.1rem/1 var(--cb-display); letter-spacing: -.015em; color: var(--on-night, #FBF6EA); }
.cb-side-brand .cb-side-org { display: block; margin-top: .3rem; font: 500 .76rem/1.3 var(--cb-body); color: var(--on-night-dim, #B9AC9C); }
.cb-side-brand .cb-side-org::before { content: ""; display: inline-block; width: 1.1rem; height: 2px; margin-right: .45rem; background: var(--brand, #FA3200); vertical-align: .25em; }
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p.cb-side-note {
  margin: -.35rem 0 0;
  font-family: var(--font-mono, 'IBM Plex Mono', ui-monospace, Menlo, monospace) !important;
  font-size: .7rem !important; font-weight: 400 !important; line-height: 1.5 !important;
  letter-spacing: .01em;
  color: var(--on-night-dim, #B9AC9C) !important;
}
.cb-side-stamp { margin: 0 0 .7rem; padding: .7rem .8rem .75rem; border: 1px dashed var(--night-line, rgba(251, 246, 234, .22)); border-radius: 9px; }
.cb-side-stamp .cb-side-k { display: block; font: 500 .68rem/1.3 var(--cb-mono); letter-spacing: .05em; text-transform: uppercase; color: var(--on-night-dim, #B9AC9C); }
.cb-side-stamp .cb-side-v { display: block; margin: .12rem 0 .45rem; font: 600 1.02rem/1.25 var(--cb-mono); color: var(--on-night, #FBF6EA); }
.cb-side-stamp .cb-side-l { display: block; font: 400 .74rem/1.5 var(--cb-body); color: var(--on-night-dim, #B9AC9C); }

/* ---------------------------------------------------------------- footer */
.cb-foot {
  display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: .4rem 1.5rem;
  margin: 2.2rem 0 .4rem; padding-top: .8rem;
  border-top: 1px solid var(--cb-rule);
  color: var(--cb-muted);
}
.cb-foot-word { font: italic 400 1.15rem/1.2 var(--cb-display); color: var(--cb-ink); }
.cb-foot-word span { margin-left: .5rem; font: 500 .74rem/1.3 var(--cb-body); font-style: normal; color: var(--cb-muted); }
.cb-foot-facts { font: 400 .72rem/1.5 var(--cb-mono); }
.cb-foot-facts span + span::before { content: "/"; margin: 0 .55rem; opacity: .5; }

/* ---------------------------------------------------------------- motion */
@media (prefers-reduced-motion: no-preference) {
  @keyframes cb-flap-in {
    0%   { opacity: 0; transform: rotateX(-88deg); }
    55%  { opacity: 1; }
    100% { opacity: 1; transform: rotateX(0); }
  }
  @keyframes cb-rise {
    from { opacity: 0; translate: 0 8px; }
    to   { opacity: 1; translate: 0 0; }
  }
  @keyframes cb-drift {
    from { translate: -1.2% 0; }
    to   { translate: 1.2% -3%; }
  }
  .cb-flap > span {
    transform-origin: 50% 0;
    backface-visibility: hidden;
    animation: cb-flap-in 420ms var(--cb-ease, cubic-bezier(.16, 1, .3, 1)) both;
    animation-delay: calc(var(--i, 0) * 34ms + var(--cb-d, 0ms));
  }
  .cb-pass { animation: cb-rise 380ms var(--cb-ease) both; animation-delay: calc(var(--k, 0) * 60ms); }
  .cb-pass { --cb-d: calc(var(--k, 0) * 60ms + 120ms); }
  .cb-mast::before { animation: cb-drift 38s ease-in-out infinite alternate; }
  .st-key-cb_board .stButton button { animation: cb-flap-in 420ms cubic-bezier(.16, 1, .3, 1) both; transform-origin: 50% 0; }
  .st-key-cb_board [class*="_row_1_"] button { animation-delay: 70ms; }
  .st-key-cb_board [class*="_row_2_"] button { animation-delay: 140ms; }
  .st-key-cb_board [class*="_row_3_"] button { animation-delay: 210ms; }
  .st-key-cb_board [class*="_row_4_"] button { animation-delay: 280ms; }
}
"""


# ------------------------------------------------------------------ helpers
def _blank(v) -> bool:
    """True for None, NaN, NaT and empty / whitespace-only strings."""
    if v is None:
        return True
    try:
        if isinstance(v, float) and math.isnan(v):
            return True
    except Exception:
        pass
    try:
        if v != v:                       # NaN / NaT of any library
            return True
    except Exception:
        pass
    try:
        return str(v).strip() == "" or str(v).strip().lower() in ("nan", "nat", "none")
    except Exception:
        return True


def _esc(v) -> str:
    return "" if _blank(v) else _html.escape(str(v), quote=True)


def _inline_md(v) -> str:
    """Escape, then allow the two bits of markdown the old st.info texts use:
    `code` and **bold**."""
    s = _esc(v)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
    return s.replace("\n\n", "<br>").replace("\n", " ")


def _md_plain(v) -> str:
    """Make data-derived text safe inside a Streamlit widget label (markdown)."""
    s = "" if _blank(v) else str(v)
    s = re.sub(r"\s+", " ", s).strip()
    s = s.replace("<", "\u2039").replace(">", "\u203a")
    return re.sub(r"([\\`*_\[\]{}#$~:|])", r"\\\1", s)


def _html_out(markup: str, sidebar: bool = False) -> None:
    (st.sidebar if sidebar else st).markdown(markup, unsafe_allow_html=True)


def inject_css(force: bool = False) -> None:
    """Inject the cb-* stylesheet, once per script run. Every component calls
    this itself, so you only need it if you write cb-* markup by hand.

        ui.inject_css()
        st.markdown('<div class="cb-empty">...</div>', unsafe_allow_html=True)
    """
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        ctx = get_script_run_ctx()
    except Exception:
        ctx = None
    if ctx is not None:
        if getattr(ctx, "_cb_css_done", False) and not force:
            return
        try:
            setattr(ctx, "_cb_css_done", True)
        except Exception:
            pass
    css = _CSS.replace("__DISPLAY__", _DISPLAY).replace("__GRAIN__", _GRAIN)
    st.markdown(f"<style data-cb>{css}</style>", unsafe_allow_html=True)


def store_code(name) -> str:
    """Airport-style code for a store name.

        ui.store_code("Union Square")   # "USQ"
        ui.store_code("5th Avenue")     # "5TH"
    """
    if _blank(name):
        return ""
    k = str(name).strip().lower()
    if k in STORE_CODES:
        return STORE_CODES[k]
    return re.sub(r"[^A-Za-z0-9]", "", str(name)).upper()[:4]


def fmt_day(ts, year: bool = False) -> str:
    """A date the way the masthead writes it: "Sun 11 Oct". Returns "" when the
    value is missing or not a date.

        ui.fmt_day(meta.last_txn)              # "Sun 11 Oct"
        ui.fmt_day("2026-10-11", year=True)    # "Sun 11 Oct 2026"
    """
    if _blank(ts):
        return ""
    try:
        import pandas as pd
        t = pd.Timestamp(ts)
        if t is pd.NaT:
            return ""
        out = f"{t:%a} {t.day} {t:%b}"
        return f"{out} {t.year}" if year else out
    except Exception:
        return ""


def flap(text, delay_ms: int = 0) -> str:
    """HTML for text that flips in one character at a time, like a split-flap
    board. Returns a string for use inside your own markup; screen readers get
    the plain text, and with reduced motion it is simply the text.

        st.markdown(f'<p>{ui.flap("$625,200")}</p>', unsafe_allow_html=True)
    """
    s = "" if _blank(text) else str(text)
    if not s:
        return ""
    cells = "".join(f'<span style="--i:{i}">{_html.escape(ch)}</span>' for i, ch in enumerate(s[:40]))
    if len(s) > 40:
        cells += f"<span>{_html.escape(s[40:])}</span>"
    d = f' style="--cb-d:{int(delay_ms)}ms"' if delay_ms else ""
    return (f'<span class="cb-flap" role="text" aria-label="{_esc(s)}"{d}>'
            f'<span aria-hidden="true" style="display:contents">{cells}</span></span>')


# ----------------------------------------------------------------- masthead
def masthead(title="Cerebral", org="The Travel Agency", stores=None, selected=None,
             facts=None, attached: bool = False, compact: bool = False) -> None:
    """The hero band at the top of the app: sky gradient, wordmark, store codes
    and a few short facts (week in view, data freshness).

    stores    every store name, in display order; shown as airport codes
    selected  the names currently picked (None = all); the others are dimmed
    facts     list of (label, value) pairs, shown right-aligned; where room is
              short (phones, the compact band) the second one is dropped
    attached  True when ui.board() follows, so the two join into one block
    compact   True for the slim one-line band (used away from the Overview)

        ui.masthead(stores=["DTBK", "5th Avenue", "Soho", "Union Square"],
                    selected=["Union Square"],
                    facts=[("Week in view", "W41, 5-11 Oct"),
                           ("Data through", ui.fmt_day(meta.last_txn))])
    """
    inject_css()
    stores = [s for s in (stores or []) if not _blank(s)]
    sel = None if selected is None else {str(s) for s in selected}
    codes = ""
    for s in stores:
        on = sel is None or str(s) in sel
        codes += (f'<li class="{"cb-on" if on else "cb-off"}" '
                  f'title="{_esc(s)}{"" if on else " (not selected)"}">{_esc(store_code(s))}'
                  + ("" if on else '<span class="cb-sr"> not selected</span>') + "</li>")
    all_on = " cb-codes--all" if 'class="cb-off"' not in codes else ""
    fact_html = ""
    for pair in (facts or []):
        try:
            lab, val = pair
        except Exception:
            continue
        if _blank(val):
            continue
        fact_html += f"<div><dt>{_esc(lab)}</dt><dd>{_esc(val)}</dd></div>"
    info = ""
    if codes or fact_html:
        info = ('<div class="cb-mast-info">'
                + (f'<ul class="cb-codes{all_on}" aria-label="Stores in view">{codes}</ul>' if codes else "")
                + (f'<dl class="cb-facts">{fact_html}</dl>' if fact_html else "")
                + "</div>")
    _html_out(
        f'<div class="cb-mast{" cb-mast--board" if attached else ""}'
        f'{" cb-mast--compact" if compact and not attached else ""}"><div class="cb-mast-in">'
        f'<div class="cb-mast-id">'
        + (f'<p class="cb-mast-org">{_esc(org)}</p>' if not _blank(org) else "")
        + f'<h1 class="cb-wordmark">{_esc(title) or "Cerebral"}</h1></div>'
        f'{info}</div></div>')


# -------------------------------------------------------------------- board
_BOARD_TAGS = {"bad": "Needs a look", "warn": "Watch", "ok": "Good news", "info": "This week"}


def board(items, on_pick=None, key: str = "cb_board", max_rows: int = 5,
          head=("Status", "This week", "Section")) -> bool:
    """The departures board: a slim dark strip of one-line facts, each of which
    opens a section when clicked. Draws nothing (and returns False) when there
    are no items.

    items    list of dicts: text (the fact), tone ("bad" | "warn" | "ok" |
             "info"), tag (status word; defaults from tone), gate (name of the
             section it opens), target (handed to on_pick)
    on_pick  callable(target), run when a row is clicked; without it rows are
             display only

        ui.board([{"tone": "ok", "tag": "This week", "gate": "Charts", "target": "charts",
                   "text": "Net sales $625,200, up 7.4% on the week before"}],
                 on_pick=go_to_section)
    """
    rows = []
    for it in (items or []):
        if not isinstance(it, dict) or _blank(it.get("text")):
            continue
        rows.append(it)
        if len(rows) >= max(1, int(max_rows or 5)):
            break
    if not rows:
        return False
    inject_css()
    with st.container(key=key):
        if head:
            h = list(head) + ["", "", ""]
            _html_out('<div class="cb-board-head" aria-hidden="true">'
                      f"<span>{_esc(h[0])}</span><span>{_esc(h[1])}</span><span>{_esc(h[2])}</span></div>")
        for i, it in enumerate(rows):
            tone = str(it.get("tone") or "info").lower()
            tone = tone if tone in _BOARD_TAGS else "info"
            tag = it.get("tag") if not _blank(it.get("tag")) else _BOARD_TAGS[tone]
            text = str(it.get("text"))
            if len(text) > 170:
                text = text[:167].rstrip() + "\u2026"
            label = f"**{_md_plain(tag)}** {_md_plain(text)}"
            if not _blank(it.get("gate")):
                label += f" *{_md_plain(it.get('gate'))}*"
            kw = {}
            if callable(on_pick):
                kw = dict(on_click=on_pick, args=(it.get("target"),))
            st.button(label, key=f"{key}_row_{i}_tone_{tone}", type="tertiary",
                      help=None, **kw)
    return True


# ---------------------------------------------------------------- KPI passes
_DELTA_RX = re.compile(r"^\s*([+\-\u2212\u2013]?)\s*(\$?[\d][\d,]*\.?\d*\s?(?:%|pp|pts|pt|x)?)(.*)$", re.S)


def _is_zero(num: str) -> bool:
    digits = re.sub(r"[^\d.]", "", num or "")
    try:
        return float(digits or "0") == 0.0
    except Exception:
        return False


def kpi(label, value, delta=None, note=None, help=None, delta_note=None,
        inverse: bool = False, tone=None) -> dict:
    """Describe one headline number for ui.kpi_row(). Same idea as st.metric.

    label       what the number is
    value       the formatted number, e.g. "$625,200" (None / NaN shows a dash)
    delta       the change as st.metric takes it: "+7.4%", "-0.3pp",
                "+4.1% vs last 13 wks". The sign picks the arrow and the word.
    delta_note  words after "up" / "down", e.g. "on the week before"
    note        a small line under the number
    help        the old help= text; shown from the "?" on hover, focus or tap
    inverse     True when down is the good direction (colour flips, arrow does not)
    tone        "good" | "bad" | "flat" to force the delta colour, "off" for neutral

        ui.kpi("Average basket", "$60.06", "+1.3%", delta_note="on the week before",
               help="Net sales divided by baskets.")
    """
    return dict(label=label, value=value, delta=delta, note=note, help=help,
                delta_note=delta_note, inverse=inverse, tone=tone)


def _delta_parts(delta, delta_note, inverse, tone):
    """(arrow, magnitude, words, tone) or None when there is no delta."""
    if _blank(delta):
        return None
    raw = str(delta).strip()
    if isinstance(delta, (int, float)):
        raw = f"{delta:+,.1f}"
    m = _DELTA_RX.match(raw)
    if not m:
        return ("", raw, "" if _blank(delta_note) else str(delta_note), "flat")
    sign, num, tail = m.group(1), m.group(2).strip(), m.group(3).strip()
    if _is_zero(num):
        arrow, word, t = "\u2192", "flat", "flat"
    elif sign in ("-", "\u2212", "\u2013"):
        arrow, word, t = "\u2193", "down", ("good" if inverse else "bad")
    else:
        arrow, word, t = "\u2191", "up", ("bad" if inverse else "good")
    if tone in ("good", "bad", "flat"):
        t = tone
    elif tone == "off":
        t = "flat"
    extra = " ".join(x for x in (tail, "" if _blank(delta_note) else str(delta_note)) if x)
    words = f"{word} {extra}".strip()
    return (arrow, num, words, t)


def _pass_html(item, k: int = 0) -> str:
    if not isinstance(item, dict):
        return ""
    label = _esc(item.get("label"))
    val = "\u2014" if _blank(item.get("value")) else str(item.get("value"))
    helptxt = item.get("help")
    tip_html = ""
    if not _blank(helptxt):
        t = _esc(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", str(helptxt))).strip())
        tip_html = (f'<span class="cb-help" tabindex="0" role="note" aria-label="{t}" '
                    f'data-tip="{t}">?</span>')
    note = "" if _blank(item.get("note")) else f'<div class="cb-pass-note">{_esc(item.get("note"))}</div>'
    stub = ""
    d = _delta_parts(item.get("delta"), item.get("delta_note"), bool(item.get("inverse")), item.get("tone"))
    if d:
        arrow, num, words, tone = d
        stub = (f'<div class="cb-pass-stub cb-tone-{tone}">'
                f'<span class="cb-pass-delta">'
                + (f'<span class="cb-pass-arrow" aria-hidden="true">{arrow}</span>' if arrow else "")
                + f'{_esc(num)}</span>'
                + (f'<span class="cb-pass-word">{_esc(words)}</span>' if words else "")
                + "</div>")
    kind = " cb-pass--stub" if stub else ("" if note else " cb-pass--plain")
    return (f'<div class="cb-pass{kind}" style="--k:{int(k)};--len:{max(len(val), 1)}">'
            f'<div class="cb-pass-in">'
            f'<div class="cb-pass-main"><div class="cb-pass-label"><span>{label}</span>{tip_html}</div>'
            f'<div class="cb-pass-value">{flap(val)}</div>{note}</div>{stub}</div></div>')


def kpi_row(items, sidebar: bool = False, columns=None) -> None:
    """A row of boarding-pass KPI cards. Replaces `c = st.columns(n)` plus
    `c[i].metric(...)`. Cards wrap by themselves on narrow screens; None items
    are skipped, so conditional cards need no special handling. `columns=3`
    fixes the number of cards per row on wide screens (phones always get two);
    a single card on its own never stretches across the page.

        ui.kpi_row([
            ui.kpi("Net sales, latest week", "$625,200", "+7.4%", help=tip("net sales")),
            ui.kpi("Baskets", "10,409", "+6.0%"),
            ui.kpi("Weeks shown", "26", note="Change it in the sidebar."),
        ])
    """
    cards = [it for it in (items or []) if isinstance(it, dict)]
    if not cards:
        return
    inject_css()
    cols = ""
    try:
        if columns and int(columns) > 0:
            cols = f' style="--cols:{int(columns)}"'
    except (TypeError, ValueError):
        cols = ""
    _html_out(f'<div class="cb-passes"{cols}>' + "".join(_pass_html(it, k) for k, it in enumerate(cards))
              + "</div>", sidebar=sidebar)


def kpi_card(label, value, delta=None, note=None, help=None, delta_note=None,
             inverse: bool = False, tone=None) -> None:
    """One boarding-pass card on its own, for use inside an existing column.
    Same arguments as ui.kpi().

        with cols[0]:
            ui.kpi_card("Members", "12,480", "+2.1%", delta_note="on last month")
    """
    kpi_row([kpi(label, value, delta, note, help, delta_note, inverse, tone)])


# ----------------------------------------------------------- section header
_NAV_AREAS = {"overview", "products", "customers", "marketing", "forecast", "help"}


def section(title, kicker=None, blurb=None) -> None:
    """The standard header at the top of a section: small kicker, italic serif
    title, one or two sentences of plain-English blurb. `blurb` may use
    **bold** and `code`.

        ui.section("Loyalty redemptions", kicker="Customers",
                   blurb="Discounts given back to members, and what they cost.")
    """
    if _blank(title):
        return
    if not _blank(kicker) and str(kicker).strip().lower() in _NAV_AREAS:
        kicker = None      # the area is already lit in the navigation right above the title
    inject_css()
    _html_out('<div class="cb-section">'
              + (f'<p class="cb-kicker">{_esc(kicker)}</p>' if not _blank(kicker) else "")
              + f'<h2 class="cb-section-title">{_esc(title)}</h2>'
              + (f'<p class="cb-blurb">{_inline_md(blurb)}</p>' if not _blank(blurb) else "")
              + "</div>")


# -------------------------------------------------------------- empty state
def empty(message=None, title=None, hint=None, sidebar: bool = False) -> None:
    """A designed "nothing to show" panel. Drop-in for st.info(message) when
    the message means "no data here". `message` and `hint` may use **bold**
    and `code`.

        ui.empty("No brand data for the selected stores and window.")
        ui.empty("Redemption attribution runs during the nightly refresh.",
                 title="No redemptions yet", hint="Check back after the next refresh.")
    """
    inject_css()
    ttl = "Nothing to show here yet" if _blank(title) else str(title)
    _html_out('<div class="cb-empty" role="note"><div class="cb-empty-mark" aria-hidden="true"></div><div>'
              f'<p class="cb-empty-title">{_esc(ttl)}</p>'
              + (f'<p class="cb-empty-msg">{_inline_md(message)}</p>' if not _blank(message) else "")
              + (f'<p class="cb-empty-hint">{_inline_md(hint)}</p>' if not _blank(hint) else "")
              + "</div></div>", sidebar=sidebar)


# ------------------------------------------------------------------ sidebar
def sidebar_brand(title="Cerebral", org="The Travel Agency") -> None:
    """Wordmark block at the top of the (dark) sidebar.

        ui.sidebar_brand()
    """
    inject_css()
    _html_out('<div class="cb-side cb-side-brand">'
              f'<span class="cb-side-word">{_esc(title)}</span>'
              + (f'<span class="cb-side-org">{_esc(org)}</span>' if not _blank(org) else "")
              + "</div>", sidebar=True)


def sidebar_note(text) -> None:
    """A small mono caption in the sidebar, readable on the dark surface.

        ui.sidebar_note("13 Apr to 11 Oct 2026, 26 of 32 weeks")
    """
    if _blank(text):
        return
    inject_css()
    _html_out(f'<p class="cb-side cb-side-note">{_esc(text)}</p>', sidebar=True)


def sidebar_stamp(label, value, lines=None) -> None:
    """A stamped fact in the sidebar (used for "Data through"): small label,
    mono value, then a few quiet lines.

        ui.sidebar_stamp("Data through", "Sun 11 Oct 2026",
                         ["314,547 baskets", "Built 2026-10-12 06:10"])
    """
    if _blank(value) and not lines:
        return
    inject_css()
    extra = "".join(f'<span class="cb-side-l">{_esc(x)}</span>' for x in (lines or []) if not _blank(x))
    _html_out('<div class="cb-side cb-side-stamp">'
              f'<span class="cb-side-k">{_esc(label)}</span>'
              f'<span class="cb-side-v">{_esc(value) or "&mdash;"}</span>{extra}</div>', sidebar=True)


# ------------------------------------------------------------------- footer
def footer(facts=None, title="Cerebral", org="The Travel Agency") -> None:
    """The small closing line under every section.

        ui.footer(["Data through Sun 11 Oct 2026", "Built 2026-10-12 06:10"])
    """
    inject_css()
    bits = "".join(f"<span>{_esc(x)}</span>" for x in (facts or []) if not _blank(x))
    _html_out('<div class="cb-foot" role="contentinfo">'
              f'<div class="cb-foot-word">{_esc(title)}'
              + (f"<span>{_esc(org)}</span>" if not _blank(org) else "")
              + "</div>"
              + (f'<div class="cb-foot-facts">{bits}</div>' if bits else "")
              + "</div>")
