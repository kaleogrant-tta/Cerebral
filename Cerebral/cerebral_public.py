"""
Cerebral — read-only dashboard.

Deliberately a separate file from cerebral_app.py rather than a flag on it.
A flag can be mis-set; a separate app that only knows how to read the slim
schema cannot expose Ops or customer data, because neither is reachable
from here.

Reads cerebral_dash.duckdb — pre-aggregated, no customer identifiers of any
kind. Built by publish.py at the end of each scheduled refresh and pulled
from Drive on startup.

Local:
    python -m streamlit run cerebral_public.py

Deployed (Streamlit Community Cloud): set these in the app's Secrets —

    APP_PASSWORD = "something-long"
    TTA_DRIVE_STATE = "17GL1j3sAO1fexQb4RG5LTANGPO_TBbnj"

    [gcp_service_account]
    ...contents of the service account JSON...
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from glossary import GLOSSARY, SECTIONS, marker, section_note, tip
from loyalty_tab import render_loyalty
from retention_tab import render_retention
from events_tab import render_events
from audiences_tab import render_audiences
from discounting_tab import render_discounting
from bei_tab import render_bei
from brand_roi import render_brand_roi
from channel_promo import render_channel_promo
from promo_calendar import render_promo_calendar
import scorecard_tab
from scorecard import (ALERT_MIN_PTS, ALERT_RUN, ALERT_Z,
                       control_limits as control_band, run_rules as run_rule)
from scorecard_prefill import fetch_prefill


# --- rewards menu, for the off-menu picks panel ------------------------
# (brand substring, category, optional size regex on product)
# Matched on brand + form, not product name: the menu says "Rythm Infused
# Pre-Roll 1G" while the POS says "Rythm Remix Infused Pre Roll Multi Pack
# Strawberry Sour Diesel 5pk".
# Size is tested only where one brand+category spans two tiers -- Rythm
# Flower is 3.5g at 1,000 and 28g at 3,000.
REWARD_MENU = {
    100: [("travel agency", "Accessory", None)],
    200: [("nanticoke", "Pre-Roll", None),
          ("foy", "Edible", None)],
    500: [("rythm", "Pre-Roll", None),
          ("rythm", "Edible", None),
          ("wana", "Edible", None),
          ("papa", "Topical", None),
          ("incredibles", "Edible", None)],
    1000: [("rythm", "Pre-Roll", None),
           ("rythm", "Flower", r"3\.5"),
           ("rythm", "Vape", None),
           ("dark heart", "Flower", r"3\.5")],
    1500: [("rythm", "Concentrate", None),
           ("select", "Vape", None)],
    3000: [("rythm", "Flower", r"\b28")],
}


def _tier_points(offer_name):
    """Pull the points tier out of 'Travel Club 1000 Points Substitution'."""
    m = re.search(r"([0-9][0-9,]*)\s*points?", str(offer_name), re.I)
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", ""))
    except ValueError:
        return None


def is_on_menu(offer_name, brand, category, product):
    """True when the item taken IS the advertised reward for that tier."""
    pts = _tier_points(offer_name)
    if pts is None or pts not in REWARD_MENU:
        return False
    b = str(brand or "").lower()
    c = str(category or "")
    p = str(product or "")
    for want_brand, want_cat, size_rx in REWARD_MENU[pts]:
        if want_brand in b and c == want_cat:
            if size_rx and not re.search(size_rx, p, re.I):
                continue
            return True
    return False
# --- end rewards menu --------------------------------------------------

DASH_FILE = "cerebral_dash.duckdb"
CACHE_MINUTES = 30
BASELINE_WEEKS = 13
# Brand trend labels: ±20% and at least $5,000 net in BOTH halves, otherwise
# "too small to call" (small brands swing by more than 10% on pure noise).
TREND_BAND_PCT = 20.0
TREND_MIN_BASE = 5000.0
# Scorecard week-on-week deltas are blank when the category had fewer than
# this many baskets in either week (tiny categories swing 20-40% on noise).
WOW_MIN_BASKETS = 50

STORES = {1: "DTBK", 2: "5th Avenue", 3: "Soho", 4: "Union Square"}

# Mirrors PRODUCT_WEEK_MIN_NET in publish.py. Only used for captions, so a
# drift between the two is cosmetic rather than a wrong number — but keep
# them in step.
PRODUCT_FLOOR = 250

# Mirrors BRAND_ALIASES in publish.py. The published tables already arrive
# consolidated, so this is only for the Takeover tab's fallback path, which
# reads raw fact_line off the local build when no published table is there.
# Keys are lowercased and whitespace-collapsed before lookup.
BRAND_ALIASES = {
    "ruby": "Ruby",
    "ruby farms": "Ruby",
}


def canon_brand(s: "pd.Series") -> "pd.Series":
    """Rewrite a brand column to canonical names, leaving unknowns alone."""
    if not BRAND_ALIASES:
        return s
    key = (s.astype("string").str.strip().str.lower()
            .str.replace(r"\s+", " ", regex=True)
            .str.replace(r"[.,]+$", "", regex=True))
    return key.map(BRAND_ALIASES).fillna(s)

st.set_page_config(page_title="Cerebral", layout="wide",
                   initial_sidebar_state="auto")

# ===========================================================================
# Theme
#
# The look lives in theme.css ("Departures"), next to this file. Its first
# :root block is the single source of truth for colour: the variables are
# parsed out and handed to Plotly, so changing --accent there restyles the
# page chrome and the charts together.
#
# DEFAULT_CSS is only a safety net for a deploy where theme.css is missing or
# unreadable: the same colour tokens plus a few essentials, so the app still
# comes up in the right palette (cream paper, blue data, dark sidebar) rather
# than in Streamlit's defaults. It is deliberately NOT a copy of the full
# stylesheet, and it is never written over an existing theme.css. If you
# change a token value in theme.css, change it here too.
# ===========================================================================

DEFAULT_CSS = r""":root {
  --accent: #2B50AA;
  --accent-soft: #8FA6DB;
  --warn: #C4860C;
  --bad: #8E1F2B;
  --good: #1F7A4D;
  --ink: #1D1512;
  --body: #3D312B;
  --muted: #74655A;
  --rule: #D9CDB8;
  --brand: #FA3200;
  --brand-deep: #EE3923;
  --paper: #FBF6EA;
  --card: #FFFDF7;
  --night: #15110F;
  --sky: #A9B8F2;
  --dusk: #F6A6B4;
  --series-1: #2B50AA;
  --series-2: #C4860C;
  --series-3: #128A6E;
  --series-4: #4E90D6;
  --series-5: #B4478C;
  --series-6: #7A8B2E;
  --series-7: #7B55C7;
  --series-8: #D8728C;
  --series-9: #9C5A1E;
  --cat-flower: #128A6E;
  --cat-pre-roll: #C4860C;
  --cat-vape: #2B50AA;
  --cat-edible: #B4478C;
  --cat-concentrate: #4E90D6;
  --cat-accessory: #9C5A1E;
  --cat-cbd: #7B55C7;
  --cat-tincture: #D8728C;
  --cat-topical: #7A8B2E;
  --tint: #FFFDF7;
  --tint-band: rgba(43, 80, 170, .10);
  --alert-bg: rgba(29, 21, 18, .04);
  --font-display: 'Orpheus Pro', 'Instrument Serif', Georgia, 'Times New Roman', serif;
  --font-body: 'Inter', system-ui, -apple-system, 'Segoe UI', sans-serif;
  --font-mono: 'IBM Plex Mono', ui-monospace, 'SF Mono', Menlo, monospace;
  --font-data: 'IBM Plex Mono', ui-monospace, 'SF Mono', Menlo, monospace;
  --max-width: 1440px;
  --pad-top: 2.5rem;
  --ground: #FBF6EA;
  --surface: #FFFDF7;
  --surface-2: #F3ECDB;
  --hairline: rgba(29, 21, 18, .16);
  --hairline-soft: rgba(29, 21, 18, .08);
  --night-2: #241C19;
  --night-line: rgba(251, 246, 234, .14);
  --on-night: #FBF6EA;
  --on-night-dim: #B9AC9C;
  --signal: #FA3200;
  --signal-ink: #B8300F;
  --signal-glow: rgba(250, 50, 0, .22);
  --signal-wash: rgba(250, 50, 0, .07);
  --lift-1: 0 1px 0 rgba(61, 40, 20, .05), 0 1px 3px rgba(61, 40, 20, .06);
  --lift-2: 0 2px 4px rgba(61, 40, 20, .07), 0 6px 14px rgba(61, 40, 20, .07);
  --lift-3: 0 4px 8px rgba(61, 40, 20, .08), 0 14px 30px rgba(61, 40, 20, .11);
  --lift-4: 0 8px 16px rgba(61, 40, 20, .12), 0 26px 52px rgba(61, 40, 20, .16);
  --ease: cubic-bezier(.22, .61, .36, 1);
  --ease-out: cubic-bezier(.16, 1, .3, 1);
  --dur-fast: 120ms;
  --dur: 200ms;
  --dur-enter: 420ms;
  --radius: 10px;
  --radius-sm: 6px;
  --radius-lg: 16px;
  --fs-h1: 3.2rem;
  --fs-h2: 2.5rem;
  --fs-h3: 2.1rem;
  --fs-h4: 1.8rem;
  --fs-h5: 1.42rem;
  --fs-body: .94rem;
  --fs-small: .84rem;
  --fs-micro: .72rem;
  --space-1: .35rem;
  --space-2: .65rem;
  --space-3: 1rem;
  --space-4: 1.6rem;
  --space-5: 2.4rem;
  --rail-width: 17.5rem;
  --nav-tray: transparent;
}

.stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] { background-color: var(--paper); }
[data-testid="stMainBlockContainer"] { padding-top: 2.5rem; max-width: 1440px; }
[data-testid="stSidebar"] { background-color: var(--night); }
[data-testid="stMarkdownContainer"] :is(h1, h2, h3, h4, h5) {
  font-family: var(--font-display); font-style: italic; font-weight: 400; color: var(--ink);
}
[data-testid="stPlotlyChart"], [data-testid="stMetric"] {
  background: var(--card); border: 1px solid var(--rule); border-radius: 10px;
}
[data-testid="stMetric"] { padding: .7rem .9rem; }
[data-testid="stMetricValue"] { font-family: var(--font-mono); color: var(--ink); }
.howto, .alert {
  margin: .2rem 0 .9rem; padding: .7rem .9rem;
  border: 1px dashed var(--rule); border-radius: 10px;
  background: var(--card); color: var(--body); font-size: .9rem; line-height: 1.55;
}
.alert.a-bad { border-left: 3px solid var(--bad); }
.alert.a-warn { border-left: 3px solid var(--warn); }
.alert.a-ok { border-left: 3px solid var(--good); }
.note { color: var(--muted); font-size: .84rem; line-height: 1.5; }
.gloss-entry { margin: .1rem 0 .9rem 0; }
.gloss-entry b { color: var(--ink); }
.gloss-body { color: var(--body); font-size: .9rem; line-height: 1.55; }
"""

CSS_FILE = Path(__file__).parent / "theme.css"


def _parse_root(css: str) -> dict:
    m = re.search(r":root\s*\{(.*?)\}", css, re.S)
    if not m:
        return {}
    out = {}
    for line in m.group(1).splitlines():
        line = line.split("/*")[0]
        hit = re.match(r"\s*--([\w-]+)\s*:\s*([^;]+);", line)
        if hit:
            out[hit.group(1).strip()] = hit.group(2).strip()
    return out


def load_theme() -> dict:
    """Inject the stylesheet and return the colour palette."""
    try:
        css = CSS_FILE.read_text(encoding="utf-8")
    except Exception:
        css = DEFAULT_CSS
    st.markdown(f"<style>\n{css}\n</style>", unsafe_allow_html=True)
    return _parse_root(css) or _parse_root(DEFAULT_CSS)


PALETTE = load_theme()

# One Plotly template for every chart in the app (fonts, colourway, hover,
# margins, transitions) — see charts.py. Tab modules call charts.apply()
# themselves; this makes bare go.Figure() calls pick it up too.
import charts  # noqa: E402
charts.apply_charts_template(PALETTE)

# Display components (masthead, boarding-pass KPI cards, departures board,
# section headers, empty states). Their CSS ships from ui.py, not theme.css.
import ui  # noqa: E402
ui.inject_css(force=True)   # always once per run, even on a same-thread rerun
import heat  # noqa: E402

ACCENT      = PALETTE.get("accent", "#2B50AA")
ACCENT_SOFT = PALETTE.get("accent-soft", "#8FA6DB")
WARN        = PALETTE.get("warn", "#C4860C")
MUTED       = PALETTE.get("muted", "#74655A")
BAD         = PALETTE.get("bad", "#8E1F2B")
BAND        = PALETTE.get("tint-band", "rgba(43, 80, 170, .10)")
SERIES      = [PALETTE[f"series-{i}"] for i in range(1, 10)
               if f"series-{i}" in PALETTE] or [ACCENT]

# Category -> colour, bound by name so it is stable across store filters,
# week windows and category selections.
CATEGORY_ORDER = ["Flower", "Pre-Roll", "Vape", "Edible", "Concentrate",
                  "Accessory", "CBD", "Tincture", "Topical"]
CAT_COLORS = {}
for _i, _c in enumerate(CATEGORY_ORDER):
    _key = "cat-" + _c.lower().replace(" ", "-")
    CAT_COLORS[_c] = PALETTE.get(_key, SERIES[_i % len(SERIES)])


def cat_color(name: str) -> str:
    """Colour for a category, falling back deterministically for anything
    not in the canonical list — a hash, not position, so a new category
    still gets the same colour every time."""
    if name in CAT_COLORS:
        return CAT_COLORS[name]
    return SERIES[hash(str(name)) % len(SERIES)]


# ===========================================================================
# Access
# ===========================================================================

def secret(key: str, default=None):
    """Read a Streamlit secret without exploding when none are configured.

    st.secrets always exists as an attribute, so hasattr() is not a guard —
    it is the lookup that raises. Locally there is no secrets.toml and that
    is fine.
    """
    try:
        return st.secrets.get(key, default)
    except Exception:
        return default


def gate() -> bool:
    pw = secret("APP_PASSWORD")
    if not pw:
        return True                              # no password configured
    if st.session_state.get("_ok"):
        return True
    _, mid, _ = st.columns([1, 1.2, 1])
    with mid:
        st.markdown("## Cerebral")
        st.caption("Category analytics · The Travel Agency")
        st.markdown("")
        with st.form("gate_form", border=False):
            entered = st.text_input("Password", type="password",
                                    placeholder="Enter the dashboard password")
            go_in = st.form_submit_button("Open dashboard", type="primary",
                                          use_container_width=True)
        if go_in or entered:
            if entered == pw:
                st.session_state["_ok"] = True
                st.rerun()
            elif go_in:
                st.error("That password is not right. Try again.")
    return False


# ===========================================================================
# Data
# ===========================================================================

# Why the last load_db() attempt failed — shown on the no-data screen so a
# deployment problem names itself instead of guessing. Kept INSIDE the
# cached return value: a cached None skips the function body, so reasons
# recorded in a module-level list would be wiped on the next rerun.
LOAD_DB_WHYS: list[str] = []


@st.cache_resource(ttl=CACHE_MINUTES * 60)
def _load_db_cached() -> tuple[str | None, list[str]]:
    """Local file if present, otherwise pull the published copy from Drive.

    Returns (path, reasons). reasons is empty on success; on failure it
    names the stage that broke so the caller can show it.
    """
    # Look next to the script, then one level up (repo root when the app
    # lives in a subfolder, as on Streamlit Cloud), then the launch
    # directory — so the bundled data file always wins over Drive.
    here = Path(__file__).resolve().parent
    for local in (here / DASH_FILE, here.parent / DASH_FILE, Path(DASH_FILE)):
        if local.exists():
            return str(local), []

    whys: list[str] = []
    sa = secret("gcp_service_account")
    folder = secret("TTA_DRIVE_STATE") or os.environ.get("TTA_DRIVE_STATE")
    if not sa:
        whys.append("the `gcp_service_account` secret is missing "
                    "or empty in the app's Streamlit settings")
    if not folder:
        whys.append("the `TTA_DRIVE_STATE` secret is missing "
                    "or empty in the app's Streamlit settings")
    if not sa or not folder:
        return None, whys

    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload

    try:
        info = dict(sa) if not isinstance(sa, str) else json.loads(sa)
        creds = Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/drive.readonly"])
        svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        # supportsAllDrives + corpora=allDrives: without them a folder that
        # lives in a SHARED drive searches as if it were empty.
        res = svc.files().list(
            q=f"'{folder}' in parents and name = '{DASH_FILE}' and trashed = false",
            orderBy="modifiedTime desc",
            fields="files(id,name,size,modifiedTime)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
            corpora="allDrives").execute().get("files", [])
    except Exception as e:
        msg = str(e).replace("\n", " ")[:300]
        whys.append(f"Drive access failed — {type(e).__name__}: {msg}")
        return None, whys
    if not res:
        whys.append(
            f"the credentials work, but there is no file named `{DASH_FILE}` "
            "in the Drive folder that `TTA_DRIVE_STATE` points to — either the "
            "folder ID is wrong or the publish step has not uploaded it there")
        return None, whys

    try:
        dest = Path(tempfile.gettempdir()) / DASH_FILE
        with open(dest, "wb") as fh:
            dl = MediaIoBaseDownload(
                fh, svc.files().get_media(fileId=res[0]["id"],
                                          supportsAllDrives=True),
                chunksize=4 * 1024 * 1024)
            done = False
            while not done:
                _, done = dl.next_chunk()
        return str(dest), []
    except Exception as e:
        msg = str(e).replace("\n", " ")[:300]
        whys.append(f"the file was found (modified {res[0].get('modifiedTime', '?')}) "
                    f"but the download failed — {type(e).__name__}: {msg}")
        return None, whys


def load_db() -> str | None:
    global LOAD_DB_WHYS
    path, LOAD_DB_WHYS = _load_db_cached()
    return path


@st.cache_data(ttl=CACHE_MINUTES * 60)
def q(sql: str) -> pd.DataFrame:
    """Run a query, returning an empty frame if the table is not there.

    The app and the published data file are versioned independently: the code
    deploys from git the moment it is pushed, while the data file only changes
    when the scheduled run rebuilds it. So a new tab can go live hours before
    the table it reads exists.

    A missing table should degrade that one section, not take down the whole
    dashboard. Every caller already handles an empty frame, because a store
    filter can legitimately return nothing.
    """
    path = load_db()
    if not path:
        return pd.DataFrame()
    con = duckdb.connect(path, read_only=True)
    try:
        return con.execute(sql).df()
    except duckdb.CatalogException:
        return pd.DataFrame()
    except Exception:
        raise
    finally:
        con.close()


def table_exists(name: str) -> bool:
    path = load_db()
    if not path:
        return False
    con = duckdb.connect(path, read_only=True)
    try:
        return con.execute(
            "SELECT COUNT(*) FROM duckdb_tables() WHERE table_name = ?",
            [name]).fetchone()[0] > 0
    except Exception:
        return False
    finally:
        con.close()


def has_col(table: str, col: str) -> bool:
    """True when the published table exists AND carries the column.

    The published file and the app deploy on separate clocks: a column added
    to publish.py only appears after the next refresh, while the app goes
    live on push. A missing column must hide its section, not crash it —
    q() only swallows missing-TABLE errors, not missing-column ones.
    """
    if not table_exists(table):
        return False
    path = load_db()
    if not path:
        return False
    con = duckdb.connect(path, read_only=True)
    try:
        cols = con.execute(f"SELECT * FROM {table} LIMIT 0").df().columns
        return col in cols
    except Exception:
        return False
    finally:
        con.close()


def pct_change(late, early):
    """Percentage change, returning float NaN where there is no baseline.

    Products and brands absent from the first half have zero early sales.
    Dividing by pd.NA yields NAType, which has no __round__ and breaks every
    downstream format call — numpy NaN renders as an empty cell instead.

    Both arguments must be Series. Passing a bound method — which is what
    `frame.ne` or `frame.count` silently gives you — raises here with a clear
    message rather than a dimension error from deep inside pandas.
    """
    import numpy as np
    for label, v in (("late", late), ("early", early)):
        if not isinstance(v, pd.Series):
            raise TypeError(
                f"pct_change({label}=...) expected a Series, got "
                f"{type(v).__name__}. If you used frame.colname, the column "
                f"name collides with a DataFrame method — use "
                f"frame['colname'] instead."
            )
    e = pd.to_numeric(early, errors="coerce").astype("float64")
    l = pd.to_numeric(late, errors="coerce").astype("float64")
    return np.where(e > 0, (l / e.replace(0, np.nan) - 1) * 100, np.nan)


def howto(key: str) -> None:
    """Render the plain-language note for a section."""
    txt = section_note(key)
    if txt:
        body = txt.replace("\n\n", "<br><br>")
        st.markdown(f'<div class="howto"><b>How to read this.</b> {body}</div>',
                    unsafe_allow_html=True)


def heading(text: str, term: str | None = None) -> None:
    """Section heading, with a hover definition on the heading itself rather
    than the term repeated after it."""
    if term and tip(term):
        st.markdown(f"##### {marker(term, text)}", unsafe_allow_html=True)
    else:
        st.markdown(f"##### {text}")


def sfilter(keys: list[int]) -> str:
    if not keys or len(keys) == len(STORES):
        return ""
    return f" WHERE store_key IN ({','.join(map(str, keys))})"


def and_filter(keys: list[int]) -> str:
    if not keys or len(keys) == len(STORES):
        return ""
    return f" AND store_key IN ({','.join(map(str, keys))})"


# ===========================================================================
# Analysis helpers
# ===========================================================================

# control_band() and run_rule() are imported from scorecard.py (one shared
# definition of the alert thresholds: ALERT_Z, ALERT_MIN_PTS, ALERT_RUN).


# ===========================================================================
# App
# ===========================================================================

if not gate():
    st.stop()

if load_db() is None:
    ui.masthead()
    st.error("No published data available.")
    if LOAD_DB_WHYS:
        st.markdown("**What went wrong**")
    for why in LOAD_DB_WHYS:
        st.markdown(f"- {why}")
    st.markdown("""
The dashboard reads `cerebral_dash.duckdb`, built by the scheduled refresh
and pulled from Google Drive using the app's secrets.
""")
    st.button("Try again", icon=":material/refresh:", key="retry_load",
              on_click=lambda: (st.cache_data.clear(),
                                _load_db_cached.clear()))
    st.stop()

meta = q("SELECT * FROM dash_meta").iloc[0]

# The masthead and the departures board sit at the top of the page but are
# filled in at the END of the script (see "Hero" below), once the store pick,
# the window and the helpers they summarise all exist.
_HERO = st.container()

# ---- sidebar rail: brand block, then the two global filters ------------
ui.sidebar_brand()
picked = st.sidebar.multiselect("Stores", list(STORES.values()),
                                default=list(STORES.values()), key="stores",
                                help="Applies to every section.")
keys = [k for k, v in STORES.items() if v in picked] or list(STORES)
wf, af = sfilter(keys), and_filter(keys)

cw = q(f"""
    SELECT iso_year, iso_week, category,
           SUM(net) AS net, SUM(gm) AS gm, SUM(units) AS units,
           SUM(baskets_with) AS baskets_with
    FROM dash_category_week {wf}
    GROUP BY 1,2,3
""")
bw = q(f"""
    SELECT iso_year, iso_week, SUM(baskets) AS baskets,
           SUM(net) AS net, SUM(redeem_baskets) AS redeem_baskets,
           SUM(redeem_value) AS redeem_value, MAX(days_open) AS days_open
    FROM dash_basket_week {wf}
    GROUP BY 1,2
""")

if cw.empty or bw.empty:
    with _HERO:
        ui.masthead(stores=list(STORES.values()), selected=[STORES[k] for k in keys])
    st.error("No data for the selected stores.")
    st.stop()

df = cw.merge(bw[["iso_year", "iso_week", "baskets", "days_open"]],
              on=["iso_year", "iso_week"])
df["penetration"] = df.baskets_with / df.baskets
df["per100"] = df.net / df.baskets * 100
df["margin_pct"] = pd.to_numeric(df.gm, errors="coerce") / \
    pd.to_numeric(df.net, errors="coerce").replace(0, float("nan"))
df["wk_date"] = pd.to_datetime(
    df.iso_year.astype(str) + "-W" + df.iso_week.astype(str).str.zfill(2) + "-1",
    format="%G-W%V-%u", errors="coerce")
# Plotly draws points in row order, so unsorted data produces a scribble.
df = df.sort_values(["category", "wk_date"]).reset_index(drop=True)

weeks = (df[["iso_year", "iso_week"]].drop_duplicates()
           .sort_values(["iso_year", "iso_week"]).reset_index(drop=True))

# A trailing partial week is the single most misleading thing a dashboard can
# show: two days against seven reads as a 70% collapse. The week is kept and
# compared PER TRADING DAY, and labelled, rather than dropped — three days of
# data is still information.
# The latest ISO week is partial only if the data stops before that week's
# Sunday. (days_open is NOT used for this: Monday 00:00-01:00 delivery orders
# make some complete weeks read as 8 "days", so a median of it misfires.)
_last = weeks.iloc[-1]
_last_wk_start = pd.Timestamp.fromisocalendar(int(_last.iso_year),
                                              int(_last.iso_week), 1)
_last_txn = pd.Timestamp(meta.last_txn).normalize()
PARTIAL_WEEK = bool(_last_txn < _last_wk_start + pd.Timedelta(days=6))
PARTIAL_DAYS = int(min(7, max(1, (_last_txn - _last_wk_start).days + 1)))
n_wk = st.sidebar.slider("Weeks shown", 4, max(len(weeks), 4),
                         min(26, len(weeks)), key="n_weeks",
                         help="How many of the most recent weeks every "
                              "section covers.")
keep = set(zip(weeks.iso_year.tail(n_wk), weeks.iso_week.tail(n_wk)))
dfv = df[df.apply(lambda r: (r.iso_year, r.iso_week) in keep, axis=1)]
dfv = dfv.sort_values(["category", "wk_date"])

# ---------------------------------------------------------------- window
# The slider used to move charts only, so a tab could show eight weeks of
# trend above a brand table covering thirteen months. Everything that CAN be
# scoped to the window now is; the exceptions are named where they occur.
#
# iso_year * 100 + iso_week gives one sortable integer per week, which keeps
# the SQL to a plain IN list instead of a row-comparison the older DuckDB
# builds on Streamlit Cloud do not all support.
WIN = weeks.tail(n_wk)
WIN_FULL = n_wk >= len(weeks)
WIN_IDS = [int(y) * 100 + int(w)
           for y, w in zip(WIN.iso_year, WIN.iso_week)]
COND_WEEK = "" if WIN_FULL else \
    f"(iso_year * 100 + iso_week) IN ({','.join(map(str, WIN_IDS))})"
COND_STORE = "" if len(keys) == len(STORES) else \
    f"store_key IN ({','.join(map(str, keys))})"

_win_dates = pd.to_datetime(
    WIN.iso_year.astype(str) + "-W"
    + WIN.iso_week.astype(str).str.zfill(2) + "-1",
    format="%G-W%V-%u", errors="coerce")
WIN_START = _win_dates.min()
WIN_END = _win_dates.max() + pd.Timedelta(days=6) if len(_win_dates) else None


def scoped(*extra: str, where: bool = True) -> str:
    """Store + window filter, plus any extra conditions.

    where=True returns a WHERE clause, where=False an AND fragment to append
    to a query that already has one. Empty conditions drop out, so a full
    window over all stores costs nothing.
    """
    parts = [p for p in (COND_STORE, COND_WEEK, *extra) if p]
    if not parts:
        return ""
    joined = " AND ".join(parts)
    return f" WHERE {joined}" if where else f" AND {joined}"


def day_scoped(*extra: str, col: str = "day", where: bool = True) -> str:
    """Same window, expressed as dates, for day-grained tables.

    dash_redemption_day and dash_brand_day carry a date rather than an ISO
    week, so they cannot use the integer week list.
    """
    parts = [p for p in (COND_STORE, *extra) if p]
    if not WIN_FULL and WIN_START is not None:
        parts.append(f"{col} BETWEEN DATE '{WIN_START:%Y-%m-%d}' "
                     f"AND DATE '{WIN_END:%Y-%m-%d}'")
    if not parts:
        return ""
    joined = " AND ".join(parts)
    return f" WHERE {joined}" if where else f" AND {joined}"


def win_halves(frame: pd.DataFrame, value: str, by: list[str] | None = None):
    """Split a week-grained frame into early/late halves OF THE WINDOW.

    dash_brand_trend bakes its halves in at publish time against the whole
    file, so it cannot answer "which way is this moving in the last eight
    weeks". This does the same split against whatever the slider selected.
    """
    if frame.empty:
        return pd.DataFrame(columns=(by or []) + ["early", "late"])
    f = frame.copy()
    f["_wk"] = f.iso_year.astype(int) * 100 + f.iso_week.astype(int)
    ordered = sorted(f["_wk"].unique())
    # A partial trailing week is not comparable with full ones: leave it out
    # of the late half (only when it is the newest week in this frame).
    if PARTIAL_WEEK and len(ordered) > 2:
        _lw = int(weeks.iloc[-1].iso_year) * 100 + int(weeks.iloc[-1].iso_week)
        if ordered[-1] == _lw:
            f = f[f["_wk"] != _lw]
            ordered = ordered[:-1]
    # Equal week counts in both halves: an odd window drops its oldest week.
    if len(ordered) % 2 == 1 and len(ordered) > 1:
        f = f[f["_wk"] != ordered[0]]
        ordered = ordered[1:]
    cut = ordered[len(ordered) // 2] if len(ordered) > 1 else ordered[0] + 1
    f["_half"] = f["_wk"].map(lambda v: "early" if v < cut else "late")
    grp = (by or []) + ["_half"]
    piv = (f.groupby(grp, as_index=False)[value].sum()
             .pivot_table(index=by or None, columns="_half", values=value,
                          aggfunc="sum", fill_value=0))
    for col in ("early", "late"):
        if col not in piv.columns:
            piv[col] = 0.0
    piv = piv.reset_index() if by else piv
    return piv


# The old fragments stay: plenty of queries are deliberately whole-file.
wfw, afw = scoped(), scoped(where=False)
if not WIN_FULL:
    ui.sidebar_note(
        f"{WIN_START:%b} {WIN_START.day} to {WIN_END:%b} {WIN_END.day}, {WIN_END.year}"
        f" \u00b7 {n_wk} of {len(weeks)} weeks")

st.sidebar.divider()
# "Data through": what the published file covers and when it was built.
ui.sidebar_stamp(
    "Data through", ui.fmt_day(meta.last_txn, year=True) or str(meta.last_txn)[:10],
    [f"{int(meta.n_baskets):,} baskets since {ui.fmt_day(meta.first_txn, year=True) or str(meta.first_txn)[:10]}",
     f"Built {str(meta.built_at)[:16]}"])


def _refresh_data():
    """Drop every cached query and the cached file handle, so the next run
    re-reads the published file (and re-pulls it from Drive when deployed).
    scorecard_con is deliberately left alone: it is the one WRITE connection
    and closing it mid-session would drop a half-filled form's DuckDB lock."""
    st.cache_data.clear()
    _load_db_cached.clear()
    st.session_state.pop("_cb_board_memo", None)


st.sidebar.button("Refresh data", icon=":material/refresh:", key="refresh_data",
                  on_click=_refresh_data, use_container_width=True,
                  help="Clear cached results and reload the published data.")

label = "All stores" if len(keys) == len(STORES) else ", ".join(STORES[k] for k in keys)


def _week_totals() -> pd.DataFrame:
    """One row per week of the window: net, baskets, trading days and the
    per-day versions. Shared by the Charts headline row and the board."""
    wk = (dfv.groupby(["iso_year", "iso_week", "wk_date"])
             .agg(net=("net", "sum"), baskets=("baskets", "first"),
                  days=("days_open", "max"))
             .reset_index().sort_values("wk_date"))
    # days_open can read 8 on a complete week (Monday-after-midnight delivery
    # orders), so a divisor never exceeds 7.
    wk["days"] = wk["days"].clip(upper=7)
    wk["atv"] = wk.net / wk.baskets
    wk["net_pd"] = wk.net / wk.days
    wk["bkt_pd"] = wk.baskets / wk.days
    return wk


# ---------------------------------------------------------------- charts
def section_charts():
    # Week-over-week: one week against the one before it, for the Monday
    # call. Ignores the "Weeks shown" slider on purpose; follows the store
    # filter. Everything below the toggle is the usual windowed view.
    wow = st.toggle(
        "Week over week", value=False, key="wow_view",
        help="Compare one week with the week immediately before it and "
             "nothing else. The window slider does not apply here.")
    if wow:
        import wow_board
        wow_board.render(q, keys, STORES, weeks, PARTIAL_WEEK, charts,
                         ACCENT, BAD, MUTED, cat_color, tip)
        return

    wk = _week_totals()
    cur = wk.iloc[-1]
    prev = wk.iloc[-2] if len(wk) > 1 else None

    is_partial = bool(PARTIAL_WEEK and len(wk))

    if is_partial:
        st.markdown(
            f'<div class="alert a-warn">The latest week is still in progress '
            f'— <b>{PARTIAL_DAYS} of 7 days</b>. '
            f'Its totals are therefore lower than a full week, so the headline '
            f'figures below are shown <b>per trading day</b> to stay '
            f'comparable. Charts show actual totals.</div>',
            unsafe_allow_html=True)

    _vs = "on the week before"
    if is_partial:
        d_net = (cur.net_pd / prev.net_pd - 1) * 100 if prev is not None else None
        d_bkt = (cur.bkt_pd / prev.bkt_pd - 1) * 100 if prev is not None else None
        _kpis = [
            ui.kpi("Net sales per day", f"${cur.net_pd:,.0f}",
                   f"{d_net:+.1f}%" if d_net is not None else None, delta_note=_vs,
                   help="Net sales divided by trading days, so a part-finished "
                        "week compares fairly with a complete one. "
                        + tip("net sales")),
            ui.kpi("Baskets per day", f"{cur.bkt_pd:,.0f}",
                   f"{d_bkt:+.1f}%" if d_bkt is not None else None, delta_note=_vs,
                   help="Transactions per trading day. " + tip("basket")),
        ]
    else:
        _kpis = [
            ui.kpi("Net sales, latest week", f"${cur.net:,.0f}",
                   f"{(cur.net/prev.net-1)*100:+.1f}%" if prev is not None else None,
                   delta_note=_vs, help=tip("net sales")),
            ui.kpi("Baskets", f"{int(cur.baskets):,}",
                   f"{(cur.baskets/prev.baskets-1)*100:+.1f}%" if prev is not None else None,
                   delta_note=_vs, help=tip("basket")),
        ]
    _kpis += [
        ui.kpi("Average basket", f"${cur.atv:,.2f}",
               f"{(cur.atv/prev.atv-1)*100:+.1f}%" if prev is not None else None,
               delta_note=_vs,
               help="Unaffected by a partial week \u2014 it is already a per-basket "
                    "figure. " + tip("average basket")),
        ui.kpi("Weeks shown", f"{len(wk)}",
               help="How many weeks of history the charts below cover. "
                    "Change it with the slider in the sidebar."),
    ]
    ui.kpi_row(_kpis)

    st.divider()
    L, R = st.columns([3, 2])

    with L:
        heading("Net sales and basket count by week")
        howto("revenue_traffic")
        fig = go.Figure()
        fig.add_bar(x=wk.wk_date, y=wk.net, name="Net sales",
                    marker_color=ACCENT, opacity=.75)
        fig.add_scatter(x=wk.wk_date, y=wk.baskets, name="Baskets", yaxis="y2",
                        line=dict(color=MUTED, width=2))
        # fixedrange on both y-axes: y2 overlays y, and plotly rescales
        # them independently, so any zoom or pan detaches the Baskets line
        # from the bars it is drawn against.
        fig.update_layout(xaxis=dict(fixedrange=True),
                          yaxis=dict(title="Net $", tickformat="$~s",
                                     fixedrange=True),
                          yaxis2=dict(title="Baskets", overlaying="y",
                                      side="right", showgrid=False,
                                      tickformat=",.0f", fixedrange=True),
                          hovermode="x unified")
        # Toolbar stays, minus every button that changes an axis range:
        # with fixedrange set they would do nothing, and a dead button is
        # worse than no button. scrollZoom off so the wheel scrolls the
        # page rather than the plot.
        charts.show(fig, key="pc1", kind="line", config=charts.plotly_config_static)

    with R:
        st.markdown("##### Category share of revenue")
        mix = dfv.groupby("category").net.sum().reset_index().sort_values(
            "net", ascending=False)
        fig = px.pie(mix, values="net", names="category", hole=.58,
                     color="category",
                     color_discrete_map={c: cat_color(c)
                                         for c in mix.category})
        # Labels sit inside the ring so nothing is clipped at the frame
        # edge; Plotly drops any label that will not fit, and the small
        # slices stay reachable on hover.
        fig.update_traces(textposition="inside", textinfo="percent+label",
                          insidetextorientation="horizontal",
                          hovertemplate="%{label}<br>%{value:$,.0f}"
                                        "<extra></extra>")
        fig.update_layout(showlegend=False)
        charts.show(fig, key="pc2", kind="pie", height=320,
                    margin=dict(l=10, r=10, t=10, b=10))

    # ---------------------------------------------------- transactions
    st.divider()
    heading("Transactions by week", "basket")
    st.markdown(
        '<p class="note">One transaction is one completed basket, returns '
        'excluded. This is the volume line underneath revenue: net sales can '
        'hold up on a smaller number of larger baskets, and the two need to '
        'be read together.</p>', unsafe_allow_html=True)

    @st.fragment
    def _frag_transactions():
        tx = q(f"""
        SELECT iso_year, iso_week, SUM(baskets) AS baskets,
               MAX(days_open) AS days_open
        FROM dash_basket_week {wfw} GROUP BY 1,2
    """)
        if not tx.empty:
            tx["wk_date"] = pd.to_datetime(
                tx.iso_year.astype(str) + "-W"
                + tx.iso_week.astype(str).str.zfill(2) + "-1",
                format="%G-W%V-%u", errors="coerce")
            tx = tx.sort_values("wk_date")

            tc1, tc2 = st.columns([3, 1])
            with tc2:
                per_day = st.checkbox(
                    "Per trading day", value=bool(PARTIAL_WEEK),
                    help="Divides each week by the days it actually traded. A "
                         "week in progress, or one containing a closure, "
                         "otherwise reads as a collapse in volume.")
            tx["value"] = (tx.baskets / tx.days_open.clip(upper=7)
                          if per_day else tx.baskets)
            tx["trend"] = tx["value"].rolling(4, min_periods=2).mean()

            _cur, _prev = tx.iloc[-1], (tx.iloc[-2] if len(tx) > 1 else None)
            with tc1:
                ui.kpi_row([
                    ui.kpi(
                        "Transactions per day" if per_day else "Transactions, latest week",
                        f"{_cur.value:,.0f}",
                        f"{(_cur.value / _prev.value - 1) * 100:+.1f}%"
                        if _prev is not None and _prev.value else None),
                    ui.kpi("4-week average", f"{_cur.trend:,.0f}",
                           help="The latest point of the trend line. Week-to-week "
                                "movement is mostly noise; this is the level."),
                    ui.kpi("Window total", f"{tx.baskets.sum():,.0f}",
                           help="Every transaction across the weeks and stores "
                                "currently selected."),
                ])

            fig = go.Figure()
            fig.add_bar(x=tx.wk_date, y=tx.value, name="Transactions",
                        marker_color=ACCENT, opacity=.7)
            fig.add_scatter(x=tx.wk_date, y=tx.trend, name="4-week average",
                            line=dict(color=MUTED, width=2.4))
            fig.update_layout(yaxis=dict(title="Transactions per day" if per_day
                                         else "Transactions",
                                         tickformat=",.0f"),
                              xaxis_title="", hovermode="x unified")
            charts.show(fig, key="pc_tx", kind="line")
    _frag_transactions()

    # ---------------------------------------------- new vs returning
    st.divider()
    heading("New and returning customers by week")

    @st.fragment
    def _frag_new_returning():
        _nr_store = ("store_key = 0" if len(keys) == len(STORES)
                     else f"store_key IN ({','.join(map(str, keys))})")
        _nr_scope_label = st.radio(
            "Who counts as a customer",
            ["Loyalty-identified only", "Everyone in the POS"],
            horizontal=True, key="nr_scope",
            help="Customers without a loyalty ID are keyed on a hash of their "
                 "name. Two people sharing a name collapse into one key, and "
                 "every collision turns a genuinely new customer into a "
                 "returning one — so the second option understates new "
                 "customers. Its trend is usable; its level is not.")
        _nr_scope = ("resolved" if _nr_scope_label.startswith("Loyalty")
                     else "all")

        nr = q(f"""
        SELECT iso_year, iso_week, segment,
               SUM(customers) AS customers, SUM(net) AS net
        FROM dash_newret_week
        WHERE id_scope = '{_nr_scope}' AND {_nr_store}
              {(' AND ' + COND_WEEK) if COND_WEEK else ''}
        GROUP BY 1,2,3
    """)

        if nr.empty:
            st.markdown(
                '<div class="alert a-warn">This chart needs '
                '<code>dash_newret_week</code>, which the next scheduled rebuild '
                'will create. Everything else on this tab is unaffected.</div>',
                unsafe_allow_html=True)
        else:
            nr["wk_date"] = pd.to_datetime(
                nr.iso_year.astype(str) + "-W"
                + nr.iso_week.astype(str).str.zfill(2) + "-1",
                format="%G-W%V-%u", errors="coerce")

            # The first weeks of loaded history have nothing before them, so
            # every customer in them looks new. Dropping those weeks is the
            # difference between a trend and a cliff that is an artefact of
            # where the data starts.
            _nrm = q("SELECT * FROM dash_newret_meta")
            _burn = 4
            _cut = None
            if not _nrm.empty:
                _burn = int(_nrm.iloc[0].get("burn_in_weeks", 4) or 4)
                _cut = pd.to_datetime(_nrm.iloc[0].first_txn) + \
                    pd.Timedelta(weeks=_burn)
                nr = nr[nr.wk_date >= _cut]

            if nr.empty:
                st.markdown(
                    f'<p class="note">The selected window sits inside the first '
                    f'{_burn} weeks of loaded history, where everyone counts as '
                    f'new. Widen the window to see this.</p>',
                    unsafe_allow_html=True)
            else:
                piv = (nr.pivot_table(index="wk_date", columns="segment",
                                      values="customers", aggfunc="sum")
                         .fillna(0).sort_index())
                for _c in ("New", "Returning"):
                    if _c not in piv.columns:
                        piv[_c] = 0.0
                piv["total"] = piv.New + piv.Returning
                piv["new_share"] = (piv.New / piv.total.replace(0, np.nan)) * 100

                _c2, _p2 = piv.iloc[-1], (piv.iloc[-2] if len(piv) > 1 else None)
                _half = max(1, len(piv) // 2)
                _early, _late = piv.New.iloc[:_half].mean(), piv.New.iloc[-_half:].mean()
                ui.kpi_row([
                    ui.kpi("New customers, latest week", f"{_c2.New:,.0f}",
                           f"{(_c2.New / _p2.New - 1) * 100:+.1f}%"
                           if _p2 is not None and _p2.New else None,
                           help="Customers whose first ever purchase, across "
                                "the whole loaded history, falls in that week."),
                    ui.kpi("Returning", f"{_c2.Returning:,.0f}",
                           f"{(_c2.Returning / _p2.Returning - 1) * 100:+.1f}%"
                           if _p2 is not None and _p2.Returning else None,
                           help="Everyone else who shopped that week."),
                    ui.kpi("New as % of customers", f"{_c2.new_share:,.1f}%",
                           f"{_c2.new_share - _p2.new_share:+.1f}pp"
                           if _p2 is not None and pd.notna(_p2.new_share) else None,
                           help="Acquisition rate. Falling share with flat "
                                "totals means the base is ageing, not growing."),
                    ui.kpi("New, window trend",
                           f"{(_late / _early - 1) * 100:+.1f}%" if _early else "\u2014",
                           help="Average weekly new customers in the second "
                                "half of the window against the first."),
                ])

                fig = go.Figure()
                fig.add_bar(x=piv.index, y=piv.Returning, name="Returning",
                            marker_color=MUTED, opacity=.55)
                fig.add_bar(x=piv.index, y=piv.New, name="New",
                            marker_color=ACCENT)
                fig.add_scatter(x=piv.index, y=piv.new_share, name="New %",
                                yaxis="y2", line=dict(color=WARN, width=2.4))
                fig.update_layout(barmode="stack", yaxis=dict(title="Customers", tickformat=",.0f"),
                                  yaxis2=dict(title="New %", overlaying="y",
                                              side="right", showgrid=False,
                                              ticksuffix="%", rangemode="tozero"),
                                  xaxis_title="", hovermode="x unified")
                charts.show(fig, key="pc_nr", kind="line")

                _notes = ["A customer is new in the week of their first ever "
                          "purchase and returning in every week after it, so the "
                          "two bars sum to that week's customer count."]
                if _cut is not None:
                    _notes.append(f"The first {_burn} weeks of history are "
                                  f"excluded — with nothing loaded before them, "
                                  f"everyone in them reads as new.")
                if len(keys) != len(STORES):
                    _notes.append("With a store filter applied, a customer who "
                                  "shopped two of the selected stores in one week "
                                  "is counted once per store. Select all stores "
                                  "for the exact chain figure.")
                st.markdown('<p class="note">' + " ".join(_notes) + "</p>",
                            unsafe_allow_html=True)
    _frag_new_returning()

    st.divider()
    heading("Dollars per 100 baskets", "$/100 baskets")
    howto("per100")
    order = dfv.groupby("category").net.sum().sort_values(ascending=False).index.tolist()
    @st.fragment
    def _frag_per100():
        cc1, cc2 = st.columns([3, 1])
        with cc1:
            pick = st.multiselect("Categories", order, default=order[:4])
        with cc2:
            smooth = st.checkbox("4-week average", value=True,
                                 help="Averages each point with the three weeks "
                                      "before it. Week-to-week noise is large "
                                      "enough to hide the trend underneath.")
        if pick:
            d = dfv[dfv.category.isin(pick)].sort_values(["category", "wk_date"]).copy()
            ycol, ylab = "per100", "$ per 100 baskets"
            if smooth:
                d["smoothed"] = (d.groupby("category")["per100"]
                                  .transform(lambda x: x.rolling(4, min_periods=2).mean()))
                ycol, ylab = "smoothed", "$ per 100 baskets (4-week average)"
            fig = px.line(d, x="wk_date", y=ycol, color="category",
                          markers=not smooth,
                          category_orders={"category": [c for c in CATEGORY_ORDER
                                                        if c in pick]},
                          color_discrete_map={c: cat_color(c) for c in pick})
            fig.update_traces(line=dict(width=2.6),
                              marker=dict(size=6),
                              hovertemplate="%{y:$,.0f}<extra>%{fullData.name}</extra>")
            fig.update_layout(yaxis_title=ylab, xaxis_title="",
                              hovermode="x unified")
            fig.update_yaxes(zeroline=False,
                             tickformat="$,.0f")
            fig.update_xaxes(showgrid=True)
            charts.show(fig, key="pc3", kind="line")
    _frag_per100()

    st.divider()
    heading("Penetration with control limits", "penetration")
    howto("control_chart")
    @st.fragment
    def _frag_penetration():
        cat = st.selectbox("Category", order)
        d = dfv[dfv.category == cat].sort_values(["iso_year", "iso_week"]).copy()
        if len(d) >= 5:
            # Same rule as the Alerts panel: baseline = prior 13 weeks, the
            # week being tested left out; half-width = ALERT_Z baseline SDs,
            # never narrower than ALERT_MIN_PTS.
            _prior = d.penetration.shift(1).rolling(BASELINE_WEEKS, min_periods=4)
            d["base"] = _prior.mean()
            d["hw"] = np.maximum(ALERT_Z * _prior.std(ddof=1), ALERT_MIN_PTS)
            d["ucl"], d["lcl"] = d.base + d.hw, d.base - d.hw
            fig = go.Figure()
            fig.add_scatter(x=d.wk_date, y=d.ucl * 100, line=dict(width=0),
                            showlegend=False, hoverinfo="skip")
            fig.add_scatter(x=d.wk_date, y=d.lcl * 100, line=dict(width=0),
                            fill="tonexty", fillcolor=BAND,
                            name="control band", hoverinfo="skip")
            fig.add_scatter(x=d.wk_date, y=d.base * 100, name="baseline",
                            line=dict(color=MUTED, dash="dot", width=1.5))
            fig.add_scatter(x=d.wk_date, y=d.penetration * 100, name="penetration",
                            mode="lines+markers", line=dict(color=ACCENT, width=2.5))
            br = d[(d.penetration > d.ucl) | (d.penetration < d.lcl)]
            if len(br):
                fig.add_scatter(x=br.wk_date, y=br.penetration * 100, mode="markers",
                                name="outside limits",
                                marker=dict(color=BAD, size=11, symbol="circle-open",
                                            line=dict(width=2.5)))
            fig.update_layout(yaxis_title="% of baskets containing this category",
                              xaxis_title="", hovermode="x unified")
            fig.update_yaxes(ticksuffix="%")
            charts.show(fig, key="pc4", kind="line")
    _frag_penetration()

    st.divider()
    A, B = st.columns(2)
    with A:
        heading("Channel mix by week", "channel")
        ch = q(f"""
            SELECT iso_year, iso_week, channel, SUM(baskets) AS baskets
            FROM dash_basket_week {wfw} GROUP BY 1,2,3
        """)
        if not ch.empty:
            ch = ch.merge(ch.groupby(["iso_year", "iso_week"]).baskets.sum()
                            .rename("tot"), on=["iso_year", "iso_week"])
            ch["share"] = ch.baskets / ch.tot * 100
            ch = ch[ch.apply(lambda r: (r.iso_year, r.iso_week) in keep, axis=1)]
            ch["wk_date"] = pd.to_datetime(
                ch.iso_year.astype(str) + "-W" +
                ch.iso_week.astype(str).str.zfill(2) + "-1",
                format="%G-W%V-%u", errors="coerce")
            ch = ch.sort_values(["channel", "wk_date"])

            # One panel per channel with its own y-axis. In-Store runs near 90%
            # and the others near 5%, so a stacked or shared-axis chart flattens
            # exactly the movement worth seeing.
            share_of = (ch.groupby("channel").baskets.sum()
                          / ch.baskets.sum() * 100).to_dict()
            order_ch = [c for c in ["In-Store", "Non-Stop", "Delivery"]
                        if c in share_of]
            # same channel colours as the Retention section
            cmap = {"In-Store": ACCENT, "Non-Stop": charts.color("series-2"),
                    "Delivery": charts.color("series-3")}

            fig = px.line(ch, x="wk_date", y="share", color="channel",
                          facet_row="channel",
                          category_orders={"channel": order_ch},
                          color_discrete_map=cmap)
            fig.update_yaxes(matches=None, showticklabels=True,
                             ticksuffix="%", gridcolor="rgba(0,0,0,.07)",
                             title_text="")
            fig.update_xaxes(gridcolor="rgba(0,0,0,.04)", title_text="")
            fig.update_traces(line=dict(width=2.4))
            fig.for_each_annotation(lambda a: a.update(
                text=a.text.split("=")[-1]
                     + f"  ·  {share_of.get(a.text.split('=')[-1], 0):.0f}% of baskets",
                font=dict(size=12)))
            fig.update_layout(showlegend=False)
            charts.show(fig, key="pc5", kind="line", height=420, margin=dict(l=0, r=0, t=24, b=0))
            st.markdown('<p class="note">Each channel has its own scale, so a '
                        'small channel\'s movement is visible rather than '
                        'flattened by the large one. The label shows how much '
                        'of total volume each carries.</p>',
                        unsafe_allow_html=True)

    with B:
        heading("Category by channel — index", "channel index")
        ci = q(f"""
            WITH t AS (SELECT channel, category, SUM(net) AS net
                       FROM dash_category_week {wfw} GROUP BY 1,2)
            SELECT category, channel,
                   net / SUM(net) OVER (PARTITION BY channel)
                   / (SUM(net) OVER (PARTITION BY category) / SUM(net) OVER ())
                   * 100 AS idx
            FROM t
        """)
        if not ci.empty:
            piv = ci.pivot(index="category", columns="channel", values="idx")
            piv = piv.reindex([c for c in order if c in piv.index])
            cols = [c for c in ["In-Store", "Non-Stop", "Delivery"] if c in piv.columns]
            fig = px.imshow(piv[cols], text_auto=".0f", aspect="auto",
                            color_continuous_scale=[
                                [0, charts.color("bad")], [0.5, "#EDE6D8"],
                                [1, charts.color("good")]],
                            origin="upper",
                            zmin=40, zmax=160)
            fig.update_traces(textfont_size=13)
            fig.update_layout(coloraxis_showscale=False, xaxis_title="",
                              yaxis_title="")
            charts.show(fig, key="pc6", kind="heat")
            howto("channel_grid")

# -------------------------------------------------------------- insights
def _category_alerts(alert_weeks: pd.DataFrame) -> list:
    """Control-limit breaches and run-rule signals on category penetration
    for the last week of `alert_weeks`: a list of (severity, category,
    message), bad first. Used by Insights and by the board."""
    from model_lab_tab import model_note as _model_note
    _model_key = int(keys[0]) if len(keys) == 1 else 0
    alerts = []
    if len(alert_weeks) >= 5:
        cy, cwk = alert_weeks.iloc[-1]
        hist = alert_weeks.iloc[max(0, len(alert_weeks) - 1 - BASELINE_WEEKS):
                                len(alert_weeks) - 1]
        hk = set(zip(hist.iso_year, hist.iso_week))
        latest = df[(df.iso_year == cy) & (df.iso_week == cwk)]
        tot = latest.net.sum()
        for _, r in latest.iterrows():
            if tot and r.net / tot < 0.01:      # too small for limits to mean anything
                continue
            h = df[(df.category == r.category)
                   & df.apply(lambda x: (x.iso_year, x.iso_week) in hk, axis=1)]
            h = h.sort_values(["iso_year", "iso_week"])
            if len(h) < 4:
                continue
            base, lcl, ucl = control_band(h.penetration)
            if base is not None:
                if r.penetration < lcl:
                    alerts.append(("bad", r.category,
                        f"penetration {r.penetration*100:.1f}% is below the lower "
                        f"alert limit {lcl*100:.1f}% (baseline {base*100:.1f}%)"
                        + _model_note(q=q, table_exists=table_exists,
                                      store_key=_model_key, category=r.category,
                                      iso_year=int(cy), iso_week=int(cwk))))
                elif r.penetration > ucl:
                    alerts.append(("ok", r.category,
                        f"penetration {r.penetration*100:.1f}% is above the upper "
                        f"alert limit {ucl*100:.1f}% (baseline {base*100:.1f}%)"))
            rr = run_rule(pd.concat([h.penetration, pd.Series([r.penetration])]))
            if rr:
                alerts.append(("bad" if ("below" in rr or "falling" in rr) else "ok",
                               r.category, rr + " on penetration"))
    alerts.sort(key=lambda a: 0 if a[0] == "bad" else 1)
    return alerts


def _scorecard_frame(sc_weeks: pd.DataFrame) -> pd.DataFrame:
    """Category rows for the last week of `sc_weeks`, with week-over-week
    change in $/100 baskets (d100) and in penetration (dpen) where both weeks
    have enough baskets to read. Used by Insights and by the board."""
    cy, cwk = sc_weeks.iloc[-1]
    cur = df[(df.iso_year == cy) & (df.iso_week == cwk)].copy()
    if len(sc_weeks) > 1:
        py, pw = sc_weeks.iloc[-2]
        pv = df[(df.iso_year == py) & (df.iso_week == pw)][
            ["category", "per100", "penetration", "baskets_with"]].rename(
            columns={"per100": "pp", "penetration": "pn",
                     "baskets_with": "bw_prev"})
        cur = cur.merge(pv, on="category", how="left")
        cur["d100"] = (cur.per100 / cur.pp - 1) * 100
        cur["dpen"] = (cur.penetration - cur.pn) * 100
        _thin = (cur.baskets_with < WOW_MIN_BASKETS) | (cur.bw_prev < WOW_MIN_BASKETS)
        cur.loc[_thin, ["d100", "dpen"]] = np.nan
    return cur


def section_insights():
    from model_lab_tab import render_tldr as _render_tldr, model_note as _model_note
    _render_tldr(q=q, keys=keys, stores=STORES, table_exists=table_exists, howto=howto, on_pick=go_to)
    st.divider()
    _model_key = int(keys[0]) if len(keys) == 1 else 0

    st.markdown("#### Alerts")
    howto("alerts")

    # Alerts run on the last COMPLETE week: a two-day week gives a noisy
    # penetration figure, which produces alarming alerts about nothing.
    alert_weeks = weeks.iloc[:-1] if PARTIAL_WEEK else weeks
    if PARTIAL_WEEK and len(weeks) >= 2:
        _aw = alert_weeks.iloc[-1]
        st.markdown(
            f'<p class="note">Assessed on the last complete week '
            f'({int(_aw.iso_year)}-W{int(_aw.iso_week):02d}). The week in '
            f'progress has too few days for the control limits to mean '
            f'anything.</p>', unsafe_allow_html=True)

    alerts = _category_alerts(alert_weeks)
    if not alerts:
        st.markdown('<div class="alert a-ok">No control-limit breaches or '
                    'run-rule signals in the latest week.</div>',
                    unsafe_allow_html=True)
    for sev, cat, msg in alerts:
        st.markdown(f'<div class="alert a-{sev}"><b>{cat}</b> — {msg}</div>',
                    unsafe_allow_html=True)


    st.divider()
    sc_weeks = weeks.iloc[:-1] if PARTIAL_WEEK else weeks
    cy, cwk = sc_weeks.iloc[-1]
    st.markdown(f"#### Category scorecard — {int(cy)}-W{int(cwk):02d}"
                + ("  (last complete week)" if PARTIAL_WEEK else ""))
    howto("scorecard")
    cur = _scorecard_frame(sc_weeks)
    cur = cur.sort_values("net", ascending=False)
    st.dataframe(pd.DataFrame({
        "Category": cur.category,
        "Net $": cur.net.round(0),
        "% total": (cur.net / cur.net.sum() * 100).round(1),
        "$/100 bkt": cur.per100.round(0),
        "Δ WoW %": pd.to_numeric(cur.get("d100", pd.Series(dtype=float)),
                                 errors="coerce").round(1),
        "Penetration %": (cur.penetration * 100).round(1),
        "Δ pen pp": pd.to_numeric(cur.get("dpen", pd.Series(dtype=float)),
                                  errors="coerce").round(2),
        "Margin %": pd.to_numeric(cur.margin_pct * 100, errors="coerce").round(1),
    }), use_container_width=True, hide_index=True, column_config={
        "Net $": st.column_config.NumberColumn(
            help=tip("net sales"), format="$%d"),
        "% total": st.column_config.NumberColumn(
            help="This category's share of all revenue this week.",
            format="%.1f%%"),
        "$/100 bkt": st.column_config.NumberColumn(
            help=tip("$/100 baskets"), format="$%d"),
        "Δ WoW %": st.column_config.NumberColumn(
            help="Change in $/100 baskets versus last week. " + tip("Δ WoW")
                 + f" Blank when the category had under {WOW_MIN_BASKETS} "
                   "baskets in either week - too few to read.",
            format="%.1f%%"),
        "Penetration %": st.column_config.NumberColumn(
            help=tip("penetration"), format="%.1f%%"),
        "Δ pen pp": st.column_config.NumberColumn(
            help="Change in penetration versus last week. " + tip("pp"),
            format="%.2f"),
        "Margin %": st.column_config.NumberColumn(
            help=tip("gross margin"), format="%.1f%%"),
    })

    st.divider()
    st.markdown("#### Which categories get bought together")
    howto("lift")
    lift = q(f"""
        WITH p AS (SELECT cat_a, cat_b, SUM(joint_baskets) AS n
                   FROM dash_pairs {wf} GROUP BY 1,2),
        b AS (SELECT category, SUM(cat_baskets) AS cb,
                     MAX(multi_baskets) AS mb
              FROM dash_pair_base {wf} GROUP BY 1),
        t AS (SELECT SUM(mb) AS total FROM (
                SELECT DISTINCT store_key, multi_baskets AS mb
                FROM dash_pair_base {wf}))
        SELECT p.cat_a, p.cat_b, p.n AS baskets,
               (p.n::DOUBLE / (SELECT total FROM t))
               / ((ba.cb::DOUBLE / (SELECT total FROM t))
                  * (bb.cb::DOUBLE / (SELECT total FROM t))) AS lift
        FROM p JOIN b ba ON ba.category = p.cat_a
               JOIN b bb ON bb.category = p.cat_b
        WHERE p.n >= 50 ORDER BY lift
    """)
    @st.fragment
    def _frag_pair_drill():
        if not lift.empty:
            # The published pairs only cover baskets holding 2+ categories, and
            # lift is measured against category shares of THOSE baskets. In
            # such baskets two big categories cannot both be "the" category
            # chosen twice, so unrelated pairs sit well below 1.0 (the neutral
            # value is not 1.0). Judge each pair against the median pair.
            lift_med = float(lift.lift.median())
            lift["rel"] = lift.lift / lift_med if lift_med > 0 else float("nan")
            lift["Read"] = lift.rel.apply(
                lambda v: "substitutes" if v < .7 else
                          ("affinity" if v > 1.3 else "independent"))
            st.caption(
                f"Lift here is measured only in baskets holding two or more "
                f"categories, where even unrelated pairs land below 1.0. So "
                f"pairs are read against the median pair ({lift_med:.2f}): "
                f"'substitutes' means well below the median (under 0.7x), "
                f"'affinity' well above it (over 1.3x). These are relative "
                f"reads, not proof that customers choose between the two.")
            st.dataframe(pd.DataFrame({
                "Pair": lift.cat_a + "  +  " + lift.cat_b,
                "Lift": lift.lift.round(2),
                "vs median pair": lift.rel.round(2),
                "Baskets": lift.baskets,
                "What it means": lift.Read,
            }), use_container_width=True, hide_index=True, column_config={
                "Pair": st.column_config.TextColumn(
                    help="The two categories being compared."),
                "Lift": st.column_config.NumberColumn(
                    help=tip("co-purchase lift"), format="%.2f"),
                "Baskets": st.column_config.NumberColumn(
                    help="How many transactions contained both. Bigger numbers "
                         "make the result more reliable.", format="%d"),
                "What it means": st.column_config.TextColumn(
                    help="Compared with the median pair, because lift is "
                         "measured in multi-category baskets only. "
                         "Substitutes — well below the median (under 0.7x). "
                         "Affinity — well above it (over 1.3x). "
                         "Independent — near the median."),
                "vs median pair": st.column_config.NumberColumn(
                    help="This pair's lift divided by the median lift across "
                         "all pairs shown.", format="%.2f"),
            })


        # ---- drill-down: brands and products behind a category pair ---------
        if not lift.empty:
            st.markdown("##### Go deeper on a pair")
            st.markdown('<p class="note">Pick a pair to see which brands and '
                        'products sit behind the category-level read, and what it '
                        'suggests for buying.</p>', unsafe_allow_html=True)

            labels = [f"{r.cat_a} + {r.cat_b}  ({r.lift:.2f}, {r.rel:.2f}x median — {r.Read})"
                      for _, r in lift.iterrows()]
            choice = st.selectbox("Category pair", labels, key="pairpick")
            row = lift.iloc[labels.index(choice)]
            ca, cb, lv, read = row.cat_a, row.cat_b, float(row.rel), row.Read
            raw_lift = float(row.lift)

            bt = q(f"""
            SELECT category, brand,
                   SUM(net_early) AS net_early, SUM(net_late) AS net_late,
                   SUM(units_early) AS u_early, SUM(units_late) AS u_late,
                   SUM(net_total) AS net_total
            FROM dash_brand_trend
            WHERE category IN ('{ca}','{cb}') {af}
            GROUP BY 1,2 HAVING SUM(net_total) >= 2000
        """)

            if bt.empty:
                ui.empty("Not enough brand-level volume in this pair to break down.")
            else:
                bt["change"] = pct_change(bt.net_late, bt.net_early)
                def _dir(r):
                    if min(r.net_early, r.net_late) < TREND_MIN_BASE:
                        return "too small to call"
                    v = r.change
                    if pd.isna(v):
                        return "too small to call"
                    return ("growing" if v > TREND_BAND_PCT else
                            "declining" if v < -TREND_BAND_PCT else "flat")
                bt["dir"] = bt.apply(_dir, axis=1)

                # --- the recommendation ---------------------------------------
                # Built from this pair's own brands and figures rather than a
                # template with names substituted in. Every claim below names the
                # brand and the number behind it, so it can be checked.
                a_side = bt[bt.category == ca].sort_values("net_total", ascending=False)
                b_side = bt[bt.category == cb].sort_values("net_total", ascending=False)

                def movers(side, n=2):
                    v = side.dropna(subset=["change"])
                    up = v[v.dir == "growing"].sort_values("change", ascending=False).head(n)
                    dn = v[v.dir == "declining"].sort_values("change").head(n)
                    return up, dn

                def name_list(frame, with_cat=False):
                    """Brand names with their trend. Include the category when the
                list mixes both sides — a brand can sell in two categories with
                different trajectories, and unlabelled it reads as a
                contradiction."""
                    parts = []
                    for _, r in frame.iterrows():
                        tag = f" in {r.category}" if with_cat else ""
                        gone = " — now at zero" if r.change <= -99 else ""
                        parts.append(f"**{r.brand}**{tag} ({r.change:+.0f}%{gone})")
                    return ", ".join(parts)

                a_up, a_dn = movers(a_side)
                b_up, b_dn = movers(b_side)
                a_chg, b_chg = a_side.change.median(), b_side.change.median()
                a_top = a_side.iloc[0] if len(a_side) else None
                b_top = b_side.iloc[0] if len(b_side) else None

                # strongest co-purchased brand combination, for affinity reads
                bp_top = q(f"""
                SELECT brand_a, brand_b, SUM(joint_baskets) AS baskets
                FROM dash_brand_pairs
                WHERE cat_a = '{ca}' AND cat_b = '{cb}' {af}
                GROUP BY 1,2 ORDER BY baskets DESC LIMIT 1
            """)

                lines = []

                if read == "substitutes":
                    strength = ("strongly" if lv < 0.5 else
                                "moderately" if lv < 0.6 else "mildly")
                    lines.append(
                        f"These two are {strength} less likely than the typical pair to share a basket, so **{ca}** and "
                        f"**{cb}** may be alternatives rather than bought together (lift {raw_lift:.2f}, {lv:.2f}x the median pair). If so, demand "
                        f"may move between them rather than disappear if "
                        f"you cut one - worth checking before acting.")

                    if pd.notna(a_chg) and pd.notna(b_chg) and abs(a_chg - b_chg) > 15:
                        up_cat, dn_cat = (cb, ca) if b_chg > a_chg else (ca, cb)
                        up_side = b_up if b_chg > a_chg else a_up
                        dn_side = a_dn if b_chg > a_chg else b_dn
                        detail = ""
                        if len(up_side):
                            detail += (f" The movement is concentrated in "
                                       f"{name_list(up_side)} within {up_cat}.")
                        if len(dn_side):
                            detail += (f" On the {dn_cat} side, {name_list(dn_side)} "
                                       f"{'are' if len(dn_side) > 1 else 'is'} "
                                       f"giving ground.")
                        lines.append(
                            f"Demand is shifting toward **{up_cat}**.{detail} Weight "
                            f"the buy that way rather than carrying full depth in "
                            f"both — you are currently funding two ranges to serve "
                            f"one customer decision.")
                    else:
                        lines.append(
                            f"Neither side is clearly winning — {ca} is moving "
                            f"{a_chg:+.0f}% and {cb} {b_chg:+.0f}%. Both are earning "
                            f"their place, so avoid promoting them against each "
                            f"other in the same week: you would be discounting a "
                            f"sale you were already getting.")

                    if a_top is not None and b_top is not None:
                        lines.append(
                            f"Before cutting depth, check the brand table. "
                            f"**{a_top.brand}** carries ${a_top.net_total:,.0f} of "
                            f"{ca} and **{b_top.brand}** ${b_top.net_total:,.0f} of "
                            f"{cb} — a category-level signal usually comes down to "
                            f"a handful of brands while the rest are unaffected.")

                elif read == "affinity":
                    lines.append(
                        f"**{ca}** and **{cb}** get bought together "
                        f"{'far ' if lv > 1.8 else ''}more than the typical pair "
                        f"(lift {raw_lift:.2f}, {lv:.2f}x the median pair).")
                    if len(bp_top):
                        r0 = bp_top.iloc[0]
                        lines.append(
                            f"The strongest combination is **{r0.brand_a}** with "
                            f"**{r0.brand_b}** — {int(r0.baskets):,} transactions "
                            f"contained both. That is the obvious bundle: it "
                            f"formalises what customers already do rather than "
                            f"trying to create a new habit.")
                    lines.append(
                        f"Treat par levels as linked. A stockout in {ca} now costs "
                        f"you {cb} sales as well, so they should not be ordered "
                        f"independently.")
                    growing = pd.concat([a_up.head(1), b_up.head(1)])
                    if len(growing):
                        lines.append(
                            f"{name_list(growing, with_cat=True)} "
                            f"{'are' if len(growing) > 1 else 'is'} growing — the "
                            f"strongest candidates to feature in the pairing.")

                else:
                    lines.append(
                        f"**{ca}** and **{cb}** have no meaningful relationship "
                        f"(lift {raw_lift:.2f}, {lv:.2f}x the median pair). Buying, pricing and merchandising "
                        f"decisions on one carry no implication for the other.")
                    interesting = pd.concat([a_up.head(1), a_dn.head(1),
                                             b_up.head(1), b_dn.head(1)])
                    if len(interesting):
                        lines.append(
                            f"Within them, though, "
                            f"{name_list(interesting, with_cat=True)} "
                            f"{'are' if len(interesting) > 1 else 'is'} moving "
                            f"enough to be worth a separate look.")

                n_bask = int(row.baskets)
                lines.append(
                    f"*Based on {n_bask:,} transactions containing both categories.*"
                    + ("  Confidence is limited at this volume." if n_bask < 300 else ""))

                # the lines are written with markdown emphasis, but they are shown
                # inside an HTML block, where markdown is not read: convert it.
                _sug = "<br><br>".join(lines)
                _sug = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", _sug)
                _sug = re.sub(r"(?<![*\w])\*([^*]+)\*(?![*\w])", r"<i>\1</i>", _sug)
                st.markdown('<div class="howto"><b>What this suggests.</b> '
                            + _sug + "</div>",
                            unsafe_allow_html=True)

                # --- brand detail ---------------------------------------------
                st.markdown("**Brands in these categories**")
                show = bt.sort_values("net_total", ascending=False).head(18)
                st.dataframe(pd.DataFrame({
                    "Category": show.category,
                    "Brand": show.brand,
                    "Net $": show.net_total.round(0),
                    "Change %": pd.to_numeric(show.change, errors="coerce").round(1),
                    "Direction": show.dir,
                }), use_container_width=True, hide_index=True, column_config={
                    "Net $": st.column_config.NumberColumn(
                        help="Net sales across the whole loaded period.",
                        format="$%d"),
                    "Change %": st.column_config.NumberColumn(
                        help="Second half of the period versus the first half. "
                             "Shows which way the brand is moving.",
                        format="%.1f%%"),
                    "Direction": st.column_config.TextColumn(
                        help=f"Growing is more than +{TREND_BAND_PCT:.0f}%, declining "
                             f"is worse than -{TREND_BAND_PCT:.0f}%, anything "
                             f"between is flat. A brand needs at least "
                             f"${TREND_MIN_BASE:,.0f} net in BOTH halves to be "
                             f"labelled; smaller ones read 'too small to call'."),
                })

                # --- brand pairs ----------------------------------------------
                bp = q(f"""
                SELECT brand_a, brand_b, SUM(joint_baskets) AS baskets
                FROM dash_brand_pairs
                WHERE cat_a = '{ca}' AND cat_b = '{cb}' {af}
                GROUP BY 1,2 ORDER BY baskets DESC LIMIT 12
            """)
                if not bp.empty:
                    st.markdown(f"**Brand combinations actually bought together**")
                    st.dataframe(pd.DataFrame({
                        f"{ca} brand": bp.brand_a,
                        f"{cb} brand": bp.brand_b,
                        "Baskets": bp.baskets,
                    }), use_container_width=True, hide_index=True,
                        column_config={"Baskets": st.column_config.NumberColumn(
                            help="Transactions containing both. These are the "
                                 "specific combinations customers already choose.",
                            format="%d")})

                # --- product movers: one table per category, side by side -------
                st.markdown("**Top products in these categories**")
                tca, tcb = st.columns(2)
                shown = 0
                # dash_product_trend bakes its early/late split against the whole
                # file, so it cannot follow the window. Where the week-level
                # product table exists, use it and split the window itself.
                for tcol, cat in ((tca, ca), (tcb, cb)):
                    csql = cat.replace("'", "''")
                    if table_exists("dash_brand_product_week"):
                        raw = q(f"""
                        SELECT brand, product, iso_year, iso_week,
                               SUM(net) AS net
                        FROM dash_brand_product_week
                        {scoped(f"category = '{csql}'")}
                        GROUP BY 1,2,3,4
                    """)
                        if raw.empty:
                            pt = pd.DataFrame()
                        else:
                            raw["net"] = pd.to_numeric(raw.net,
                                                       errors="coerce").fillna(0)
                            pt = (raw.groupby(["brand", "product"], as_index=False)
                                     .net.sum()
                                     .rename(columns={"net": "net_total"}))
                            hv = win_halves(raw, "net", by=["brand", "product"])
                            pt = pt.merge(hv, on=["brand", "product"], how="left")
                            pt = pt.rename(columns={"early": "net_early",
                                                    "late": "net_late"})
                            pt = pt.nlargest(10, "net_total")
                    else:
                        pt = q(f"""
                        SELECT brand, product,
                               SUM(net_early) AS net_early,
                               SUM(net_late) AS net_late,
                               SUM(net_total) AS net_total
                        FROM dash_product_trend
                        WHERE category = '{csql}' {af}
                        GROUP BY 1,2 ORDER BY net_total DESC LIMIT 10
                    """)
                    with tcol:
                        st.markdown(f"**{cat}**")
                        if pt.empty:
                            st.caption(f"No {cat} movement in this period.")
                            continue
                        pt["change"] = pct_change(pt.net_late, pt.net_early)
                        shown += 1
                        st.dataframe(pd.DataFrame({
                            "Brand": pt.brand,
                            "Product": pt["product"],
                            "Net $": pt.net_total.round(0),
                            "Change %": pd.to_numeric(
                                pt.change, errors="coerce").round(1),
                        }), use_container_width=True, hide_index=True,
                            column_config={
                                "Net $": st.column_config.NumberColumn(
                                    format="$%d"),
                                "Change %": st.column_config.NumberColumn(
                                    help="Second half versus first half of the "
                                         "selected window.",
                                    format="%.1f%%"),
                            })
                if shown:
                    st.markdown('<p class="note">Product names change often as '
                                'SKUs turn over, so read these as examples of '
                                'where the movement sits rather than a stable '
                                'ranking.</p>', unsafe_allow_html=True)
    _frag_pair_drill()

    inv = q(f"""
        SELECT category, SUM(inv_cost) AS inv_cost, SUM(qoh) AS qoh,
               SUM(skus) AS skus, MAX(snapshot_date) AS snap
        FROM dash_inventory {wf} GROUP BY 1
    """)
    if not inv.empty and inv.inv_cost.sum() > 0:
        st.divider()
        st.markdown("#### Inventory efficiency")
        howto("inventory")
        recent = weeks.tail(4)
        rk = set(zip(recent.iso_year, recent.iso_week))
        s = df[df.apply(lambda r: (r.iso_year, r.iso_week) in rk, axis=1)]
        s = s.groupby("category").agg(net=("net", "sum"), units=("units", "sum"))
        j = s.join(inv.set_index("category"), how="inner").reset_index()
        j["ssi"] = (j.net / j.net.sum()) / (j.inv_cost / j.inv_cost.sum())
        j["days"] = j.qoh / (j.units / 28)
        j = j.sort_values("net", ascending=False)
        st.dataframe(pd.DataFrame({
            "Category": j.category,
            "Net $ (4 wks)": j.net.round(0),
            "Inventory @ cost": j.inv_cost.round(0),
            "SKUs": j.skus,
            "SSI": j.ssi.round(2),
            "Days supply": j.days.round(0),
        }), use_container_width=True, hide_index=True, column_config={
            "Net $ (4 wks)": st.column_config.NumberColumn(
                help="Net sales over the last four weeks.", format="$%d"),
            "Inventory @ cost": st.column_config.NumberColumn(
                help=tip("inventory at cost"), format="$%d"),
            "SKUs": st.column_config.NumberColumn(
                help=tip("skus"), format="%d"),
            "SSI": st.column_config.NumberColumn(
                help=tip("ssi"), format="%.2f"),
            "Days supply": st.column_config.NumberColumn(
                help=tip("days supply"), format="%d"),
        })
        st.markdown(f'<p class="note">Stock position as at {inv.snap.max()}. '
                    f'Sellable stock only — sales floor, vault and day vault.'
                    f'</p>', unsafe_allow_html=True)


# ------------------------------------------------------------------- brands
def section_brands():
    HAVE_BW = table_exists("dash_brand_week")
    HAVE_BPW = table_exists("dash_brand_product_week")

    if not WIN_FULL and not HAVE_BW:
        st.markdown(
            f'<div class="alert a-warn">This tab is showing the whole loaded '
            f'period, not your {n_wk}-week window — the published file '
            f'predates week-level brand data. It will follow the slider after '
            f'the next refresh.</div>', unsafe_allow_html=True)

    # Brands that were merged under one name, said out loud. Silently
    # collapsing two POS spellings into one row is the kind of thing that
    # costs you a meeting when a partner's own numbers do not match.
    if table_exists("dash_brand_alias"):
        al = q("SELECT * FROM dash_brand_alias ORDER BY canonical, net DESC")
        if not al.empty:
            merged = (al.groupby("canonical")["alias"]
                        .apply(lambda s: sorted(set(s)))
                        .to_dict())
            bits = "; ".join(
                f"<b>{c}</b> ← {', '.join(a for a in v if a != c)}"
                for c, v in merged.items()
                if len([a for a in v if a != c]))
            if bits:
                st.markdown(
                    f'<p class="note">Consolidated brands: {bits}. These '
                    f'arrive from the POS under more than one spelling and '
                    f'are reported here as one business.</p>',
                    unsafe_allow_html=True)

    st.markdown("#### Brand scorecard")
    st.markdown('<div class="howto"><b>How to read this.</b> Revenue tells you '
                'what a brand sells. It does not tell you whether the brand '
                '<i>brought the customer in</i> or was simply bought by '
                'someone already coming.<br><br>'
                'That distinction is what this table adds. A brand appearing '
                'in many first-ever baskets is doing acquisition work — it is '
                'worth more to the business than its sales line suggests. A '
                'brand bought mostly by established customers is riding '
                'traffic you already had.</div>', unsafe_allow_html=True)

    # ---- source the scorecard ------------------------------------------
    # Preferred path is dash_brand_week, which carries the week and so can
    # be cut to the slider window. dash_brand_scorecard is the fallback for
    # files built before that table existed; it is whole-period by
    # construction and cannot respond to the window.
    if HAVE_BW:
        bw_raw = q(f"""
            SELECT brand, category, iso_year, iso_week,
                   SUM(net) AS net, SUM(gm) AS gm, SUM(units) AS units,
                   SUM(baskets) AS baskets,
                   SUM(first_basket_customers) AS first_basket,
                   SUM(established_customers)  AS established
            FROM dash_brand_week {wfw}
            GROUP BY 1,2,3,4
        """)
        if bw_raw.empty:
            bs = pd.DataFrame()
        else:
            for c in ("net", "gm", "units", "baskets", "first_basket",
                      "established"):
                bw_raw[c] = pd.to_numeric(bw_raw[c], errors="coerce").fillna(0)
            bs = (bw_raw.groupby("brand", as_index=False)
                        .agg(net=("net", "sum"), gm=("gm", "sum"),
                             units=("units", "sum"),
                             first_basket=("first_basket", "sum"),
                             established=("established", "sum")))
            # A brand's headline category is where most of its money sat in
            # the window — not MIN(category), which is alphabetical accident.
            topcat = (bw_raw.groupby(["brand", "category"], as_index=False)
                            .net.sum()
                            .sort_values("net", ascending=False)
                            .drop_duplicates("brand")
                            .set_index("brand")["category"])
            bs["category"] = bs.brand.map(topcat)
            # First-basket / established counts: dash_brand_week holds them
            # per week, so summing it counts a repeat shopper once for every
            # week they bought (about 2x) and a two-category first basket
            # twice. On the full window use the scorecard's own distinct
            # counts instead. Brands the scorecard does not carry keep their
            # weekly first-basket sum and get no established count (no ratio).
            if WIN_FULL and table_exists("dash_brand_scorecard"):
                sc_cnt = q(f"""
                    SELECT brand,
                           SUM(first_basket_customers) AS sc_first,
                           SUM(established_customers)  AS sc_est
                    FROM dash_brand_scorecard {sfilter(keys)} GROUP BY 1
                """)
                if not sc_cnt.empty:
                    bs = bs.merge(sc_cnt, on="brand", how="left")
                    has_sc = bs.sc_first.notna()
                    bs["first_basket"] = bs.sc_first.where(has_sc, bs.first_basket)
                    bs["established"] = bs.sc_est.where(has_sc, float("nan"))
                    bs = bs.drop(columns=["sc_first", "sc_est"])
            if HAVE_BPW:
                sk = q(f"""
                    SELECT brand, COUNT(DISTINCT product) AS skus
                    FROM dash_brand_product_week {wfw} GROUP BY 1
                """)
                bs = bs.merge(sk, on="brand", how="left")
            else:
                bs["skus"] = float("nan")
            # Trend against the window's own halves, not the file's.
            half = win_halves(bw_raw, "net", by=["brand"])
            half["trend"] = pct_change(half["late"], half["early"])
            bs = bs.merge(half[["brand", "trend"]], on="brand", how="left")
    else:
        bs = q(f"""
            SELECT brand,
                   MIN(primary_category)            AS category,
                   SUM(net)                         AS net,
                   SUM(gm)                          AS gm,
                   SUM(units)                       AS units,
                   SUM(skus)                        AS skus,
                   SUM(first_basket_customers)      AS first_basket,
                   SUM(established_customers)       AS established
            FROM dash_brand_scorecard {sfilter(keys)}
            GROUP BY 1
        """)
        if not bs.empty:
            bt_all = q(f"""
                SELECT brand, SUM(net_early) AS net_early,
                       SUM(net_late) AS net_late
                FROM dash_brand_trend {sfilter(keys)} GROUP BY 1
            """)
            bt_all["trend"] = pct_change(bt_all["net_late"],
                                         bt_all["net_early"])
            bs = bs.merge(bt_all[["brand", "trend"]], on="brand", how="left")

    if bs.empty:
        ui.empty("No brand data for the selected stores and window.")
    else:
        # The revenue floor has to scale with the window: $5,000 over
        # thirteen months and $5,000 over four weeks are not the same ask,
        # and a fixed floor empties the table as you narrow the slider.
        floor_default = max(250, int(round(5000 * n_wk / max(len(weeks), 1)
                                           / 250)) * 250)
        min_net = st.slider("Minimum revenue to include", 250, 100000,
                            min(floor_default, 100000), step=250, format="$%d",
                            help="Small brands produce unstable ratios. Raise "
                                 "this to focus on brands with enough volume "
                                 "to rank meaningfully. The default scales "
                                 "with the number of weeks you have selected.")
        bs = bs[bs.net >= min_net].copy()

        if bs.empty:
            ui.empty("No brands above that revenue threshold in this window.")
        else:
            bs["margin"] = pd.to_numeric(bs.gm, errors="coerce") / \
                pd.to_numeric(bs.net, errors="coerce").replace(0, float("nan")) * 100
            bs["acq_share"] = bs.first_basket / max(bs.first_basket.sum(), 1) * 100

            est_total = bs.established.sum()
            # Established-customer counts are per week in dash_brand_week, so
            # summing them across a multi-week window counts a repeat buyer
            # once per week they shopped. On the whole file the counts above
            # come from dash_brand_scorecard (distinct customers); on a
            # narrowed window there is no valid denominator, so it is hidden.
            has_tenure = est_total > 0 and (WIN_FULL or not HAVE_BW)
            if has_tenure:
                bs["acq_ratio"] = (bs.first_basket /
                                   bs.established.replace(0, float("nan")))
            else:
                bs["acq_ratio"] = float("nan")
                if est_total <= 0:
                    st.warning(
                        "The loaded window is too short to tell new customers "
                        "from established ones — nobody in it is yet 90 days "
                        "past their first purchase. Acquisition ratio is "
                        "hidden until there is more history. Everything else "
                        "below is valid.")
                else:
                    st.info(
                        "Acquisition ratio is a whole-period measure — its "
                        "denominator counts customers 90+ days established, "
                        "which cannot be summed across a narrowed window "
                        "without double-counting repeat buyers. Set the "
                        "slider to all weeks to see it. First-basket counts "
                        "below are exact at any window.")

            def z(col):
                x = pd.to_numeric(bs[col], errors="coerce").fillna(0)
                sd = x.std(ddof=0)
                return (x - x.mean()) / sd if sd else x * 0

            weights = {"net": .30, "acq_share": .25, "acq_ratio": .20,
                       "margin": .15, "trend": .10}
            if not has_tenure:                     # redistribute acq_ratio
                weights["net"] += .10
                weights["acq_share"] += .10
                weights["acq_ratio"] = 0.0
            bs["score"] = sum(w * z(c) for c, w in weights.items() if w > 0)
            bs = bs.sort_values("score", ascending=False).reset_index(drop=True)

            cut_first = bs.score.quantile(.80)
            cut_biz = bs.score.quantile(.50)
            bs["tier"] = bs.score.apply(
                lambda v: "First" if v >= cut_first else
                          ("Business" if v >= cut_biz else "Economy"))

            ui.kpi_row([
                ui.kpi("Brands ranked", f"{len(bs):,}"),
                ui.kpi("First tier", f"{(bs.tier == 'First').sum()}",
                       help="Top quintile by composite score."),
                ui.kpi("Business tier", f"{(bs.tier == 'Business').sum()}"),
                ui.kpi("Economy tier", f"{(bs.tier == 'Economy').sum()}"),
            ])

            period_help = ("Net sales across the selected window."
                           if not WIN_FULL else
                           "Net sales across the loaded period.")
            cols = {
                "Brand": bs.brand,
                "Category": bs.category,
                "Suggested tier": bs.tier,
                "Net $": bs.net.round(0),
                "Margin %": bs.margin.round(1),
                "Trend %": pd.to_numeric(bs.trend, errors="coerce").round(1),
                "First-basket customers": bs.first_basket,
                "% of all first baskets": bs.acq_share.round(2),
            }
            if has_tenure:
                cols["Acquisition ratio"] = bs.acq_ratio.round(2)
            cols["Score"] = bs.score.round(2)

            st.dataframe(pd.DataFrame(cols), use_container_width=True,
                         hide_index=True, column_config={
                "Suggested tier": st.column_config.TextColumn(
                    help="First is the top 20% by score, Business the next 30%, "
                         "Economy the rest. A starting point for the tier "
                         "conversation, not a decision."),
                "Net $": st.column_config.NumberColumn(
                    help=period_help, format="$%d"),
                "Margin %": st.column_config.NumberColumn(
                    help=tip("gross margin"), format="%.1f%%"),
                "Trend %": st.column_config.NumberColumn(
                    help="Second half of the selected window versus the "
                         "first half.",
                    format="%.1f%%"),
                "First-basket customers": st.column_config.NumberColumn(
                    help="Customers whose first-ever purchase here included "
                         "this brand. The clearest evidence a brand pulls "
                         "people in rather than being picked up by regulars.",
                    format="%d"),
                "% of all first baskets": st.column_config.NumberColumn(
                    help="This brand's share of all first-basket appearances. "
                         "Compare against its share of revenue — a brand well "
                         "above its revenue share is punching up on "
                         "acquisition.", format="%.2f%%"),
                "Acquisition ratio": st.column_config.NumberColumn(
                    help="First-basket customers divided by customers who are "
                         "90+ days established. Above 1.0 means the brand "
                         "over-indexes on new customers; below 0.75 means it "
                         "is bought mainly by regulars.", format="%.2f"),
                "Score": st.column_config.NumberColumn(
                    help="Composite: 30% revenue, 25% share of first baskets, "
                         "20% acquisition ratio, 15% margin, 10% trend. "
                         "Standardised, so 0 is average and ±1 is one standard "
                         "deviation.", format="%.2f"),
            })

            st.divider()
            st.markdown("##### Acquisition against revenue")
            st.markdown('<p class="note">Brands above the diagonal contribute '
                        'more to acquisition than their revenue would predict. '
                        'Those are the ones worth protecting on shelf and '
                        'pricing keenly, whatever their sales rank.</p>',
                        unsafe_allow_html=True)
            plot = bs.copy()
            plot["rev_share"] = plot.net / plot.net.sum() * 100
            fig = px.scatter(plot, x="rev_share", y="acq_share",
                             size="net", color="tier", hover_name="brand",
                             color_discrete_map={"First": ACCENT,
                                                 "Business": ACCENT_SOFT,
                                                 "Economy": MUTED},
                             size_max=34)
            lim = max(plot.rev_share.max(), plot.acq_share.max()) * 1.05
            fig.add_shape(type="line", x0=0, y0=0, x1=lim, y1=lim,
                          line=dict(color=MUTED, dash="dot", width=1))
            fig.update_layout(xaxis_title="% of revenue",
                              yaxis_title="% of first-basket appearances")
            fig.update_xaxes(ticksuffix="%")
            fig.update_yaxes(ticksuffix="%")
            charts.show(fig, key="pc7", kind="scatter")

            over = plot[plot.acq_share > plot.rev_share * 1.25].nlargest(
                5, "acq_share")
            under = plot[plot.rev_share > plot.acq_share * 1.25].nlargest(
                5, "rev_share")
            c1, c2 = st.columns(2)
            with c1:
                st.markdown("**Punching above their weight on acquisition**")
                if len(over):
                    for _, r in over.iterrows():
                        st.markdown(
                            f'<div class="alert a-ok"><b>{r.brand}</b> — '
                            f'{r.acq_share:.1f}% of first baskets on '
                            f'{r.rev_share:.1f}% of revenue</div>',
                            unsafe_allow_html=True)
                else:
                    st.markdown('<p class="note">None stand out.</p>',
                                unsafe_allow_html=True)
            with c2:
                st.markdown("**Selling well, acquiring little**")
                if len(under):
                    for _, r in under.iterrows():
                        st.markdown(
                            f'<div class="alert a-warn"><b>{r.brand}</b> — '
                            f'{r.rev_share:.1f}% of revenue on '
                            f'{r.acq_share:.1f}% of first baskets</div>',
                            unsafe_allow_html=True)
                else:
                    st.markdown('<p class="note">None stand out.</p>',
                                unsafe_allow_html=True)

            st.markdown('<p class="note">Neither list is a verdict. A brand '
                        'bought mainly by regulars may be exactly why those '
                        'regulars keep coming — that is retention value, and '
                        'it is real. The point is that the two roles are '
                        'different and should not be priced identically.</p>',
                        unsafe_allow_html=True)

    # ------------------------------------------------------ brand deep dive
    st.divider()
    st.markdown("#### Brand deep dive")
    st.markdown('<div class="howto"><b>How to read this.</b> Pick a brand and '
                'see the company it keeps. <b>Where its revenue sits</b> shows '
                'which categories the brand actually wins in and which way '
                'each is moving. <b>Top SKUs</b> drills into a single '
                'category to rank the brand\'s individual products. '
                '<b>Bought together</b> lists the other '
                'brands most often found in the same transactions — your '
                'readiest bundle and cross-promo candidates. <b>What it '
                'pulls along</b> rolls those partners up by category, which '
                'is the buying read: a stockout on this brand costs you '
                'sales there too.</div>', unsafe_allow_html=True)

    if HAVE_BW:
        bl = q(f"""
            SELECT brand, SUM(net) AS net
            FROM dash_brand_week {wfw}
            GROUP BY 1 HAVING SUM(net) >= 250
            ORDER BY net DESC
        """)
        pick_help = ("Brands with at least $250 net sales in the selected "
                     "window, A–Z. Type to search.")
    else:
        bl = q(f"""
            SELECT brand, SUM(net) AS net
            FROM dash_brand_scorecard {sfilter(keys)}
            GROUP BY 1 HAVING SUM(net) >= 1000
            ORDER BY net DESC
        """)
        pick_help = ("Brands with at least $1,000 net sales in the loaded "
                     "period, A–Z. Type to search.")

    if bl.empty:
        ui.empty("No brand data for the selected stores and window.")
    else:
        # The query keeps the biggest brand on top so it can be the default,
        # but the list itself reads A-Z: people look brands up by name.
        brand_opts = sorted(bl.brand.tolist(), key=str.casefold)
        top_brand = brand_opts.index(bl.brand.iloc[0])

        @st.fragment
        def _frag_brand_deep():
            pick = st.selectbox("Pick a brand", brand_opts, index=top_brand,
                                key="deep_brand", help=pick_help)
            psql = pick.replace("'", "''")            # safe inside SQL literals

            def num0(v):
                v = pd.to_numeric(v, errors="coerce")
                return float(v) if pd.notna(v) else 0.0

            # ---- snapshot ---------------------------------------------------
            if HAVE_BW:
                bwd = q(f"""
                SELECT category, iso_year, iso_week,
                       SUM(net) AS net, SUM(gm) AS gm, SUM(units) AS units,
                       SUM(first_basket_customers) AS first_basket
                FROM dash_brand_week
                {scoped(f"brand = '{psql}'")}
                GROUP BY 1,2,3
            """)
                for c in ("net", "gm", "units", "first_basket"):
                    if c in bwd.columns:
                        bwd[c] = pd.to_numeric(bwd[c], errors="coerce").fillna(0)
                net = float(bwd.net.sum()) if not bwd.empty else 0.0
                gm = float(bwd.gm.sum()) if not bwd.empty else 0.0
                units = float(bwd.units.sum()) if not bwd.empty else 0.0
                fb = int(bwd.first_basket.sum()) if not bwd.empty else 0
                hv = win_halves(bwd, "net")
                e = float(hv["early"].sum()) if len(hv) else 0.0
                l = float(hv["late"].sum()) if len(hv) else 0.0
            else:
                sc = q(f"""
                SELECT SUM(net) AS net, SUM(gm) AS gm, SUM(units) AS units,
                       SUM(first_basket_customers) AS first_basket
                FROM dash_brand_scorecard
                WHERE brand = '{psql}' {and_filter(keys)}
            """).iloc[0]
                tr = q(f"""
                SELECT SUM(net_early) AS e, SUM(net_late) AS l
                FROM dash_brand_trend
                WHERE brand = '{psql}' {and_filter(keys)}
            """).iloc[0]
                net, gm = num0(sc.net), num0(sc.gm)
                units, fb = num0(sc.units), int(num0(sc.first_basket))
                e, l = num0(tr.e), num0(tr.l)
                bwd = pd.DataFrame()

            trend = (l / e - 1) * 100 if e > 0 else float("nan")

            ui.kpi_row([
                ui.kpi("Net sales", f"${net:,.0f}"),
                ui.kpi("Gross margin",
                       f"{gm / net * 100:.1f}%" if net > 0 else "\u2014",
                       help=tip("gross margin")),
                ui.kpi("Units", f"{int(units):,}"),
                ui.kpi("Trend (2nd half vs 1st)",
                       f"{trend:+.1f}%" if pd.notna(trend) else "\u2014",
                       help="Net sales in the second half of the selected "
                            "window versus the first half."),
            ])
            if fb:
                st.markdown(f'<p class="note"><b>{fb:,}</b> customers had '
                            f'<b>{pick}</b> in their first-ever basket — '
                            f'acquisition value on top of the sales line.</p>',
                            unsafe_allow_html=True)

            # ---- year-to-date weekly sales ------------------------------------
            # Deliberately NOT scoped to the slider: the ask is "how has this
            # brand done this year", and an 8-week window answers a different
            # question. Stores still follow the sidebar. The year is the newest
            # ISO year in the brand table rather than the wall clock, so an old
            # file (or the test fixture) still draws something sensible.
            if HAVE_BW:
                st.markdown("##### Net sales by week, year to date")
                _yr = q(f"SELECT MAX(iso_year) AS y FROM dash_brand_week"
                        f"{sfilter(keys)}")
                ytd_year = (int(_yr.y.iloc[0]) if not _yr.empty
                            and pd.notna(_yr.y.iloc[0]) else None)
                ytd = pd.DataFrame()
                if ytd_year is not None:
                    ytd = q(f"""
                    SELECT iso_year, iso_week, SUM(net) AS net
                    FROM dash_brand_week
                    WHERE brand = '{psql}' AND iso_year = {ytd_year}
                          {and_filter(keys)}
                    GROUP BY 1,2
                    ORDER BY 1,2
                """)
                if not ytd.empty:
                    ytd["net"] = pd.to_numeric(ytd.net, errors="coerce").fillna(0)
                    ytd["wk_date"] = pd.to_datetime(
                        ytd.iso_year.astype(str) + "-W"
                        + ytd.iso_week.astype(str).str.zfill(2) + "-1",
                        format="%G-W%V-%u", errors="coerce")
                    ytd = ytd.dropna(subset=["wk_date"]).sort_values("wk_date")
                if len(ytd) < 2:
                    ui.empty(f"Not enough weeks of {pick} sales this year to "
                            f"draw a year-to-date line yet.")
                else:
                    _stores_txt = ("all stores" if len(keys) == len(STORES)
                                   else ", ".join(STORES.get(k, str(k))
                                                  for k in keys))
                    st.markdown(
                        f'<p class="note">Weekly net sales for <b>{pick}</b> '
                        f'across every ISO week of {ytd_year} in the file, '
                        f'for {_stores_txt}. This chart ignores the week '
                        f'slider on purpose — the rest of this page follows '
                        f'it.</p>', unsafe_allow_html=True)

                    fig = charts.fig_base(kind="line")
                    fig.add_scatter(x=ytd.wk_date, y=ytd.net, name=pick,
                                    mode="lines+markers",
                                    line=dict(color=ACCENT, width=2),
                                    marker=dict(size=5),
                                    hovertemplate="week of %{x|%b %d}<br>"
                                                  "$%{y:,.0f}<extra></extra>")
                    # Same shading as the Takeovers tab, for the same brand
                    # match (case-insensitive substring on the takeover
                    # patterns), so a bump has its explanation drawn on it.
                    _x_lo = ytd.wk_date.min()
                    _x_hi = ytd.wk_date.max() + pd.Timedelta(days=6)
                    for tk in TAKEOVERS:
                        if not any(p in pick.lower() for p in tk["patterns"]):
                            continue
                        _s = max(pd.Timestamp(tk["start"]), _x_lo)
                        _e = min(pd.Timestamp(tk["end"]), _x_hi)
                        if _s > _e:
                            continue
                        fig.add_vrect(x0=_s, x1=_e, fillcolor=ACCENT,
                                      opacity=0.15, line_width=0,
                                      annotation_text="takeover",
                                      annotation_position="top left")
                    # The trailing week is flagged the way the rest of the app
                    # does: kept, but marked so a short week does not read as
                    # a collapse.
                    _lw = int(weeks.iloc[-1].iso_year) * 100 \
                        + int(weeks.iloc[-1].iso_week)
                    _last_pt = ytd.iloc[-1]
                    if PARTIAL_WEEK and int(_last_pt.iso_year) * 100 \
                            + int(_last_pt.iso_week) == _lw:
                        fig.add_scatter(x=[_last_pt.wk_date], y=[_last_pt.net],
                                        mode="markers", name="week in progress",
                                        marker=dict(size=9, color=WARN),
                                        hovertemplate=f"week in progress — "
                                                      f"{PARTIAL_DAYS} of 7 days"
                                                      "<br>$%{y:,.0f}"
                                                      "<extra></extra>")
                    fig.update_layout(showlegend=False, xaxis_title="",
                                      yaxis=dict(title="Net $",
                                                 tickformat=charts.fmt_money()))
                    charts.show(fig, key="brand_ytd", kind="line")
                    if PARTIAL_WEEK and int(_last_pt.iso_year) * 100 \
                            + int(_last_pt.iso_week) == _lw:
                        st.caption(f"The last point (the yellow dot) is the week in "
                                   f"progress — {PARTIAL_DAYS} of 7 days.")

            # ---- category mix + co-purchases ---------------------------------
            if HAVE_BW and not bwd.empty:
                cm = (bwd.groupby("category", as_index=False).net.sum()
                         .query("net > 0").sort_values("net", ascending=False))
                cmh = win_halves(bwd, "net", by=["category"])
                cm = cm.merge(cmh, on="category", how="left")
                cm["net_early"] = cm["early"].fillna(0)
                cm["net_late"] = cm["late"].fillna(0)
            else:
                cm = q(f"""
                SELECT category,
                       SUM(net_total) AS net,
                       SUM(net_early) AS net_early,
                       SUM(net_late)  AS net_late
                FROM dash_brand_trend
                WHERE brand = '{psql}' {and_filter(keys)}
                GROUP BY 1 HAVING SUM(net_total) > 0
                ORDER BY net DESC
            """)

            # Co-purchase pairs are published without a week, so this block is
            # whole-file whatever the slider says. Labelled rather than hidden:
            # pairing behaviour is stable enough that the lifetime read is still
            # the right input for bundling.
            bp = q(f"""
            SELECT other, other_cat, SUM(baskets) AS baskets FROM (
                SELECT brand_b AS other, cat_b AS other_cat,
                       SUM(joint_baskets) AS baskets
                FROM dash_brand_pairs
                WHERE brand_a = '{psql}' {and_filter(keys)}
                GROUP BY 1, 2
                UNION ALL
                SELECT brand_a, cat_a, SUM(joint_baskets)
                FROM dash_brand_pairs
                WHERE brand_b = '{psql}' {and_filter(keys)}
                GROUP BY 1, 2
            ) u
            WHERE other <> '{psql}'
            GROUP BY 1, 2
        """)
            if not bp.empty:
                bp = bp.rename(columns={"other": "partner",
                                        "other_cat": "partner_cat"})

            left, right = st.columns(2)

            with left:
                st.markdown("##### Where its revenue sits")
                if cm.empty:
                    ui.empty("No category detail for this brand in the selected "
                            "window.")
                else:
                    cm["share"] = cm.net / cm.net.sum() * 100
                    cm["change"] = pct_change(cm["net_late"], cm["net_early"])
                    cplot = cm.sort_values("net")
                    fig = px.bar(cplot, x="net", y="category", orientation="h",
                                 color="category",
                                 color_discrete_map={c: cat_color(c)
                                                     for c in cplot.category},
                                 text=cplot["share"].map("{:.0f}%".format))
                    fig.update_traces(textposition="outside", cliponaxis=False)
                    fig.update_layout(showlegend=False,
                                      xaxis_title="", yaxis_title="")
                    fig.update_xaxes(showticklabels=False)
                    charts.show(fig, key="deep_cm", kind="hbar", height=90 + 46 * len(cplot))
                    st.caption("Bar labels are each category's share of the "
                               "brand's net sales.")

                    st.dataframe(pd.DataFrame({
                        "Category": cm.category,
                        "Net $": cm.net.round(0),
                        "% of brand": cm["share"].round(1),
                        "Change %": pd.to_numeric(cm["change"],
                                                  errors="coerce").round(1),
                    }), use_container_width=True, hide_index=True, column_config={
                        "Net $": st.column_config.NumberColumn(format="$%d"),
                        "% of brand": st.column_config.NumberColumn(
                            help="Share of this brand's net sales.",
                            format="%.1f%%"),
                        "Change %": st.column_config.NumberColumn(
                            help="Second half of the selected window versus the "
                                 "first. Shows which way the brand is moving "
                                 "inside each category.", format="%.1f%%"),
                    })

            with right:
                st.markdown("##### Bought together")
                if bp.empty:
                    ui.empty("No co-purchase data for this brand — either it is "
                            "usually bought alone, or the published file "
                            "predates brand-pair tracking.")
                else:
                    tot = (bp.groupby("partner", as_index=False)
                             .agg(baskets=("baskets", "sum")))
                    # a partner's category is the one where it co-occurs with
                    # the picked brand most often
                    pcat = (bp.sort_values("baskets", ascending=False)
                              .drop_duplicates("partner")
                              .set_index("partner")["partner_cat"])
                    tot["category"] = tot.partner.map(pcat)
                    tot = tot.sort_values("baskets", ascending=False)
                    tot["share"] = tot.baskets / tot.baskets.sum() * 100

                    for _, r in tot.head(3).iterrows():
                        st.markdown(
                            f'<div class="alert a-ok"><b>{pick} + '
                            f'{r.partner}</b> — {int(r.baskets):,} transactions '
                            f'contained both ({r.share:.1f}% of all {pick} '
                            f'pairings)</div>', unsafe_allow_html=True)

                    show = tot.head(12)
                    st.dataframe(pd.DataFrame({
                        "Partner brand": show.partner,
                        "Category": show.category,
                        "Baskets together": show.baskets,
                        "% of pairings": show["share"].round(1),
                    }), use_container_width=True, hide_index=True, column_config={
                        "Baskets together": st.column_config.NumberColumn(
                            help="Transactions containing both brands.",
                            format="%d"),
                        "% of pairings": st.column_config.NumberColumn(
                            help="Of all transactions where this brand appeared "
                                 "alongside any other brand, how often it was "
                                 "this one.", format="%.1f%%"),
                    })
                    if not WIN_FULL:
                        st.markdown('<p class="note">Pairings cover the whole '
                                    'loaded period, not your selected window — '
                                    'basket co-occurrence is published without a '
                                    'week.</p>', unsafe_allow_html=True)
                    st.markdown('<p class="note">Partners from other categories '
                                'are cross-sells — bundle and merchandise them '
                                'together. Brands from this brand\'s own '
                                'category that never appear here are likely '
                                'substitutes: customers choose between you, not '
                                'in addition to you.</p>', unsafe_allow_html=True)

            # ---- top SKUs within a category ----------------------------------
            st.markdown("##### Top SKUs")
            if not HAVE_BPW:
                ui.empty("Product-level brand detail is not in the published file "
                        "yet. It appears after the next refresh.")
            else:
                cats = q(f"""
                SELECT category, SUM(net) AS net
                FROM dash_brand_product_week
                {scoped(f"brand = '{psql}'")}
                GROUP BY 1 HAVING SUM(net) > 0
                ORDER BY net DESC
            """)
                if cats.empty:
                    ui.empty(f"No product-level sales for {pick} in this window.")
                else:
                    cl, cr = st.columns([2, 1])
                    # Same idea as the brand picker: A-Z list, biggest
                    # category selected by default.
                    cat_opts = sorted(cats.category.tolist(), key=str.casefold)
                    cat_pick = cl.selectbox(
                        "Category", cat_opts,
                        index=cat_opts.index(cats.category.iloc[0]),
                        key="deep_cat",
                        help="Categories this brand sold in during the selected "
                             "window, A–Z.")
                    rank_by = cr.selectbox("Rank by", ["Net $", "Units",
                                                       "Baskets", "Margin %"],
                                           key="deep_rank")
                    csql = cat_pick.replace("'", "''")

                    sk = q(f"""
                    SELECT product, iso_year, iso_week,
                           SUM(net) AS net, SUM(gm) AS gm,
                           SUM(units) AS units, SUM(baskets) AS baskets
                    FROM dash_brand_product_week
                    {scoped(f"brand = '{psql}'", f"category = '{csql}'")}
                    GROUP BY 1,2,3
                """)
                    if sk.empty:
                        ui.empty("No SKUs for that combination in this window.")
                    else:
                        for c in ("net", "gm", "units", "baskets"):
                            sk[c] = pd.to_numeric(sk[c], errors="coerce").fillna(0)
                        agg = (sk.groupby("product", as_index=False)
                                 .agg(net=("net", "sum"), gm=("gm", "sum"),
                                      units=("units", "sum"),
                                      baskets=("baskets", "sum")))
                        hv = win_halves(sk, "net", by=["product"])
                        agg = agg.merge(hv, on="product", how="left")
                        agg["trend"] = pct_change(agg["late"], agg["early"])
                        agg["margin"] = agg.gm / agg.net.replace(0, float("nan")) * 100
                        agg["share"] = agg.net / agg.net.sum() * 100
                        agg["wks"] = (sk[sk.units > 0]
                                      .groupby("product").size()
                                      .reindex(agg["product"]).fillna(0).values)

                        sort_col = {"Net $": "net", "Units": "units",
                                    "Baskets": "baskets",
                                    "Margin %": "margin"}[rank_by]
                        agg = agg.sort_values(sort_col, ascending=False)

                        # A slider needs room to move. Brands with a handful of
                        # SKUs in a category are common — show them all rather
                        # than asking for a choice between 5 and 5.
                        if len(agg) <= 6:
                            show = agg
                        else:
                            n_show = st.slider("SKUs to show", 5,
                                               min(50, len(agg)),
                                               min(15, len(agg)),
                                               key="deep_sku_n")
                            show = agg.head(n_show)

                        top3 = agg.nlargest(3, "net").net.sum()
                        ui.kpi_row([
                            ui.kpi("SKUs sold", f"{len(agg):,}"),
                            ui.kpi(f"{cat_pick} net", f"${agg.net.sum():,.0f}"),
                            ui.kpi("Top 3 SKU concentration",
                                   f"{top3 / agg.net.sum() * 100:.0f}%",
                                   help="Share of this brand's revenue in this "
                                        "category coming from its three biggest "
                                        "SKUs. High concentration means the "
                                        "brand's performance here is really one "
                                        "or two products \u2014 treat those par "
                                        "levels as critical."),
                        ])

                        st.dataframe(pd.DataFrame({
                            "SKU": show["product"],
                            "Net $": show.net.round(0),
                            "% of category": show["share"].round(1),
                            "Units": show.units.astype(int),
                            "Baskets": show.baskets.astype(int),
                            "Margin %": show.margin.round(1),
                            "Trend %": pd.to_numeric(show["trend"],
                                                     errors="coerce").round(1),
                            "Weeks selling": show.wks.astype(int),
                        }), use_container_width=True, hide_index=True,
                            column_config={
                            "Net $": st.column_config.NumberColumn(format="$%d"),
                            "% of category": st.column_config.NumberColumn(
                                help="Share of this brand's net sales within "
                                     "this category and window.",
                                format="%.1f%%"),
                            "Margin %": st.column_config.NumberColumn(
                                help=tip("gross margin"), format="%.1f%%"),
                            "Trend %": st.column_config.NumberColumn(
                                help="Second half of the selected window versus "
                                     "the first half.", format="%.1f%%"),
                            "Baskets": st.column_config.NumberColumn(
                                help="Transactions containing this SKU.",
                                format="%d"),
                            "Weeks selling": st.column_config.NumberColumn(
                                help="Weeks in the window where this SKU moved "
                                     "at least one unit. A high net on few weeks "
                                     "is a drop, not a staple.", format="%d"),
                        })

                        splot = show.sort_values("net")
                        fig = px.bar(splot, x="net", y="product",
                                     orientation="h",
                                     color_discrete_sequence=[cat_color(cat_pick)])
                        fig.update_layout(showlegend=False,
                                          xaxis_title="net $", yaxis_title="")
                        charts.show(fig, key="deep_sku", kind="hbar", height=120 + 26 * len(splot))
                        st.markdown(
                            f'<p class="note">SKUs below '
                            f'${PRODUCT_FLOOR:,.0f} in lifetime net sales are not '
                            f'published at product level, so a very long tail of '
                            f'one-off items will not appear here.</p>',
                            unsafe_allow_html=True)

            # ---- category pull, full width -----------------------------------
            if not bp.empty:
                st.markdown("##### What it pulls along")
                st.markdown('<p class="note">The partner brands above, rolled '
                            'up by category: when this brand is in the basket, '
                            'these are the aisles the rest of the basket comes '
                            'from. Treat par levels as linked — running out '
                            'here costs sales there.</p>',
                            unsafe_allow_html=True)
                bycat = (bp.groupby("partner_cat", as_index=False)
                           .agg(baskets=("baskets", "sum"))
                           .sort_values("baskets", ascending=False))
                fig = px.bar(bycat, x="partner_cat", y="baskets",
                             color="partner_cat",
                             color_discrete_map={c: cat_color(c)
                                                 for c in bycat.partner_cat})
                fig.update_layout(showlegend=False,
                                  xaxis_title="",
                                  yaxis_title="baskets together")
                fig.update_yaxes(gridcolor="rgba(0,0,0,.07)")
                charts.show(fig, key="deep_pull", kind="bar")
        _frag_brand_deep()


# -------------------------------------------------------------- accessories
def section_accessories():
    ui.section("Accessory performance by store")
    st.markdown(
        '<div class="howto"><b>How to read this tab.</b> Pick a week and '
        'compare the stores on how accessories move: how often an accessory '
        'makes it into a basket, what share of revenue the category earns, '
        'and the long tail — SKUs that sold exactly one unit, what those '
        'sales were worth, and SKUs down to their last unit on the sales '
        'floor (restock candidates).</div>',
        unsafe_allow_html=True)

    ACC_SHORT = {1: "DTBK", 4: "USQ", 2: "5th AVE", 3: "SoHo"}
    acc_keys = [k for k in ACC_SHORT if k in keys]

    _wkopts = weeks.copy()
    _wkopts["wk_date"] = pd.to_datetime(
        _wkopts.iso_year.astype(str) + "-W"
        + _wkopts.iso_week.astype(str).str.zfill(2) + "-1",
        format="%G-W%V-%u", errors="coerce")
    _wklabels = [
        f"Week of {d:%b} {d.day}, {d:%Y}" if pd.notna(d)
        else f"{y} week {w}"
        for d, y, w in zip(_wkopts.wk_date, _wkopts.iso_year,
                           _wkopts.iso_week)]
    # Deliberately built from `weeks`, not WIN: the week picker offers every
    # week in the published file regardless of where the sidebar slider sits.
    # Narrowing it would hide history for no reason — you pick one week here
    # anyway. The window total column below is what respects the slider.
    acc_pick = st.selectbox("Week", list(range(len(_wkopts))),
                            format_func=lambda i: _wklabels[i],
                            index=len(_wkopts) - 1, key="acc_week")
    st.caption(
        f"Week list covers the full published range — all {len(_wkopts)} "
        f"weeks, {_wkopts.wk_date.min():%b %d, %Y} to "
        f"{_wkopts.wk_date.max():%b %d, %Y}. The sidebar slider does not "
        f"trim it; it drives the window column only.")
    wy = int(_wkopts.iso_year.iloc[acc_pick])
    ww = int(_wkopts.iso_week.iloc[acc_pick])
    if PARTIAL_WEEK and acc_pick == len(_wkopts) - 1:
        st.markdown(
            f'<div class="alert a-warn">This week is still in progress — '
            f'<b>{PARTIAL_DAYS} trading day'
            f'{"s" if PARTIAL_DAYS != 1 else ""} so far</b>. Counts and '
            f'revenue will grow as the week completes; the two percentage '
            f'rows are already comparable.</div>',
            unsafe_allow_html=True)

    acc_cat = q(f"""
        SELECT store_key,
               SUM(CASE WHEN category ILIKE 'Accessor%' THEN baskets_with
                        ELSE 0 END) AS acc_baskets,
               SUM(CASE WHEN category ILIKE 'Accessor%' THEN net
                        ELSE 0 END) AS acc_net
        FROM dash_category_week
        WHERE iso_year = {wy} AND iso_week = {ww} {af}
        GROUP BY 1
    """)
    acc_tot = q(f"""
        SELECT store_key, SUM(baskets) AS baskets, SUM(net) AS net
        FROM dash_basket_week
        WHERE iso_year = {wy} AND iso_week = {ww} {af}
        GROUP BY 1
    """)

    # The single-unit rows need product-level detail. Those tables are
    # published by the refresh on its own schedule, so until they exist the
    # rows show a dash instead of failing.
    have_apw = table_exists("dash_acc_product_week")
    have_api = table_exists("dash_acc_product_inv")
    acc_single = q(f"""
        SELECT store_key,
               COUNT(*) FILTER (units = 1) AS single_skus,
               COALESCE(SUM(net) FILTER (units = 1), 0) AS single_net
        FROM dash_acc_product_week
        WHERE iso_year = {wy} AND iso_week = {ww} {af}
        GROUP BY 1
    """) if have_apw else pd.DataFrame()
    acc_onhand = q(f"""
        SELECT store_key, COUNT(*) FILTER (qoh = 1) AS single_onhand
        FROM dash_acc_product_inv
        WHERE snapshot_date = (SELECT MAX(snapshot_date)
                               FROM dash_acc_product_inv) {af}
        GROUP BY 1
    """) if have_api else pd.DataFrame()

    def acc_lookup(frame: pd.DataFrame, store_key: int, col: str):
        if frame.empty or "store_key" not in frame.columns:
            return None
        hit = frame.loc[frame.store_key == store_key, col]
        if hit.empty or pd.isna(hit.iloc[0]):
            return None
        return float(hit.iloc[0])

    ACC_ROWS = ["% transactions w/ accessory",
                "% revenue by category",
                "# single unit skus sold",
                "revenue of single unit skus sold",
                "# single unit skus on hand"]
    acc_tbl = pd.DataFrame(index=ACC_ROWS,
                           columns=[ACC_SHORT[k] for k in acc_keys])
    for k in acc_keys:
        baskets = acc_lookup(acc_tot, k, "baskets")
        net_tot = acc_lookup(acc_tot, k, "net")
        acc_b = acc_lookup(acc_cat, k, "acc_baskets")
        acc_n = acc_lookup(acc_cat, k, "acc_net")
        s_skus = acc_lookup(acc_single, k, "single_skus")
        s_net = acc_lookup(acc_single, k, "single_net")
        s_oh = acc_lookup(acc_onhand, k, "single_onhand")
        col = ACC_SHORT[k]
        acc_tbl.loc["% transactions w/ accessory", col] = (
            f"{acc_b / baskets:.2%}"
            if acc_b is not None and baskets else "—")
        acc_tbl.loc["% revenue by category", col] = (
            f"{acc_n / net_tot:.2%}"
            if acc_n is not None and net_tot else "—")
        acc_tbl.loc["# single unit skus sold", col] = (
            f"{int(s_skus)}" if s_skus is not None else "—")
        acc_tbl.loc["revenue of single unit skus sold", col] = (
            f"${s_net:,.0f}" if s_net is not None else "—")
        acc_tbl.loc["# single unit skus on hand", col] = (
            f"{int(s_oh)}" if s_oh is not None else "—")

    if acc_keys and not acc_tot.empty:
        st.dataframe(acc_tbl, use_container_width=True)
    else:
        st.caption("No data for the selected stores in this week.")

    # ---- the same two ratios across the slider window --------------------
    # One week is a small sample for a category this thin: a single busy
    # Saturday moves accessory penetration by a point. The window read is
    # the one to act on; the week above is for spotting the outlier.
    st.markdown("##### Across the selected window")
    accw_cat = q(f"""
        SELECT store_key,
               SUM(CASE WHEN category ILIKE 'Accessor%' THEN baskets_with
                        ELSE 0 END) AS acc_baskets,
               SUM(CASE WHEN category ILIKE 'Accessor%' THEN net
                        ELSE 0 END) AS acc_net
        FROM dash_category_week {wfw}
        GROUP BY 1
    """)
    accw_tot = q(f"""
        SELECT store_key, SUM(baskets) AS baskets, SUM(net) AS net
        FROM dash_basket_week {wfw}
        GROUP BY 1
    """)
    ACCW_ROWS = ["% transactions w/ accessory", "% revenue by category",
                 "accessory net $"]
    accw_tbl = pd.DataFrame(index=ACCW_ROWS,
                            columns=[ACC_SHORT[k] for k in acc_keys])
    for k in acc_keys:
        col = ACC_SHORT[k]
        baskets = acc_lookup(accw_tot, k, "baskets")
        net_tot = acc_lookup(accw_tot, k, "net")
        acc_b = acc_lookup(accw_cat, k, "acc_baskets")
        acc_n = acc_lookup(accw_cat, k, "acc_net")
        accw_tbl.loc["% transactions w/ accessory", col] = (
            f"{acc_b / baskets:.2%}" if acc_b is not None and baskets else "—")
        accw_tbl.loc["% revenue by category", col] = (
            f"{acc_n / net_tot:.2%}" if acc_n is not None and net_tot else "—")
        accw_tbl.loc["accessory net $", col] = (
            f"${acc_n:,.0f}" if acc_n is not None else "—")
    if acc_keys and not accw_tot.empty:
        st.dataframe(accw_tbl, use_container_width=True)
        st.caption(
            f"{len(WIN)} week{'s' if len(WIN) != 1 else ''}, "
            f"{WIN_START:%b %d, %Y} → {WIN_END:%b %d, %Y}. Move the sidebar "
            f"slider to change this.")

    st.markdown(
        '<p class="note"><b>Single unit</b> means exactly one unit: sold '
        'one unit in the chosen week, or one unit left on the sales floor. '
        'On-hand counts come from the latest inventory snapshot, so they '
        'read “right now” rather than as of the chosen week.</p>',
        unsafe_allow_html=True)
    if not (have_apw and have_api):
        st.markdown(
            '<p class="note">The last three rows light up after the next '
            'data refresh publishes product-level accessory detail — the '
            'two percentage rows already run on existing tables.</p>',
            unsafe_allow_html=True)


# -------------------------------------------------------------- redemptions
def section_redemptions():
    ui.section("Loyalty redemptions")
    st.markdown('<div class="howto"><b>How to read this tab.</b> '
                'Redemptions are discounts given back to loyalty members. '
                'A high redemption rate means many customers are using their '
                'points — usually good, because engaged members buy more often. '
                'But watch the cost: if redemption dollars grow faster than '
                'net sales, the program is eating margin. The sweet spot is '
                'high redemption rate with low redemption cost as a percent '
                'of revenue, and high sales per redeeming basket.</div>',
                unsafe_allow_html=True)

    # --- Store-level redemption analytics (from dash_basket_week) ---
    red = q(f"""
        SELECT iso_year, iso_week,
               SUM(baskets) AS baskets,
               SUM(redeem_baskets) AS redeem_baskets,
               SUM(redeem_value) AS redeem_value,
               SUM(net) AS net
        FROM dash_basket_week {wfw}
        GROUP BY 1,2
        ORDER BY 1,2
    """)
    red_store = q(f"""
        SELECT store_key,
               SUM(baskets) AS baskets,
               SUM(redeem_baskets) AS redeem_baskets,
               SUM(redeem_value) AS redeem_value,
               SUM(net) AS net
        FROM dash_basket_week {wfw}
        GROUP BY 1
    """)

    if red.empty or red.redeem_baskets.sum() == 0:
        ui.empty("No redemption data in the published file.")
    else:
        red["wk_date"] = pd.to_datetime(
            red.iso_year.astype(str) + "-W" + red.iso_week.astype(str).str.zfill(2) + "-1",
            format="%G-W%V-%u", errors="coerce")
        red = red.sort_values("wk_date").reset_index(drop=True)
        red["redeem_rate"] = red.redeem_baskets / red.baskets.replace(0, float("nan"))
        red["redeem_per_basket"] = red.redeem_value / red.baskets.replace(0, float("nan"))
        red["redeem_pct_of_net"] = red.redeem_value / red.net.replace(0, float("nan"))

        # Use latest week with actual redemption activity for metrics
        red_active = red[red.redeem_baskets > 0].copy()
        if len(red_active) >= 2:
            cur = red_active.iloc[-1]
            prev = red_active.iloc[-2]
        elif len(red_active) == 1:
            cur = red_active.iloc[-1]
            prev = None
        else:
            cur = red.iloc[-1]
            prev = red.iloc[-2] if len(red) > 1 else None

        def fmt_delta(cur_val, prev_val):
            if prev_val is None or pd.isna(prev_val) or prev_val == 0:
                return None
            return f"{(cur_val/prev_val-1)*100:+.1f}%"

        _dash = "\u2014"
        ui.kpi_row([
            ui.kpi("Redemption Rate",
                   f"{cur.redeem_rate*100:.1f}%" if pd.notna(cur.redeem_rate) and cur.redeem_rate > 0 else _dash,
                   fmt_delta(cur.redeem_rate, prev.redeem_rate) if prev is not None else None,
                   help="Share of baskets that included a loyalty redemption."),
            ui.kpi("Redemption Value",
                   f"${cur.redeem_value:,.0f}" if pd.notna(cur.redeem_value) and cur.redeem_value > 0 else _dash,
                   fmt_delta(cur.redeem_value, prev.redeem_value) if prev is not None else None,
                   help="Total value redeemed in the latest active week."),
            ui.kpi("Avg Redemption / Basket",
                   f"${cur.redeem_per_basket:.2f}" if pd.notna(cur.redeem_per_basket) and cur.redeem_per_basket > 0 else _dash,
                   fmt_delta(cur.redeem_per_basket, prev.redeem_per_basket) if prev is not None else None,
                   help="Average discount per total basket."),
            ui.kpi("Redemptions as % of Net",
                   f"{cur.redeem_pct_of_net*100:.1f}%" if pd.notna(cur.redeem_pct_of_net) and cur.redeem_pct_of_net > 0 else _dash,
                   fmt_delta(cur.redeem_pct_of_net, prev.redeem_pct_of_net) if prev is not None else None,
                   help="Redemption value divided by net sales."),
        ])

        st.divider()
        L, R = st.columns([3, 2])

        with L:
            heading("Redemption value and rate by week")
            st.markdown('<p class="note">The bars show total dollars redeemed; '
                        'the line shows what share of baskets included a '
                        'redemption.</p>', unsafe_allow_html=True)
            fig = go.Figure()
            fig.add_bar(x=red.wk_date, y=red.redeem_value, name="Redemption $",
                        marker_color=ACCENT, opacity=.75)
            fig.add_scatter(x=red.wk_date, y=red.redeem_rate*100, name="Redemption rate %",
                            yaxis="y2", line=dict(color=WARN, width=2))
            # fixedrange on both y-axes: y2 overlays y and plotly rescales
            # them independently, so a zoom or pan detaches the rate line
            # from the bars.
            fig.update_layout(xaxis=dict(fixedrange=True),
                              yaxis=dict(title="Redemption $", tickformat="$~s",
                                         fixedrange=True),
                              yaxis2=dict(title="Rate %", overlaying="y", side="right",
                                          showgrid=False, tickformat=".1f",
                                          ticksuffix="%", fixedrange=True),
                              hovermode="x unified")
            charts.show(fig, key="pc8", kind="line", config=charts.plotly_config_static)

        with R:
            st.markdown("##### Redemption by store")
            if len(keys) > 1 and not red_store.empty:
                red_store["store"] = red_store.store_key.map(STORES)
                red_store["redeem_rate"] = red_store.redeem_baskets / red_store.baskets.replace(0, float("nan"))
                red_store = red_store.sort_values("redeem_value", ascending=False)
                red_store["label"] = red_store.apply(
                    lambda r: f"${r.redeem_value/1e3:.0f}k<br>({r.redeem_rate*100:.1f}%)", axis=1)
                fig = px.bar(red_store, x="store", y="redeem_value",
                             color="redeem_rate",
                             color_continuous_scale=[
                                 [0, ACCENT_SOFT], [1, ACCENT]],
                             text="label")
                fig.update_traces(textposition="outside", textfont_size=11,
                                  cliponaxis=False)
                fig.update_layout(yaxis_title="Redemption $", xaxis_title="",
                                  coloraxis_colorbar=dict(title="Rate %",
                                                          tickformat=".1%"))
                fig.update_yaxes(tickformat="$~s")
                charts.show(fig, key="pc9", kind="bar")
                st.markdown('<p class="note"><b>Bar height</b> = total redemption '
                            'dollars. <b>Colour</b> = redemption rate (darker blue '
                            '= higher engagement); the rate is also printed '
                            'on each bar.</p>',
                            unsafe_allow_html=True)
            else:
                st.markdown('<p class="note">Select multiple stores in the '
                            'sidebar to compare redemption performance.</p>',
                            unsafe_allow_html=True)

        # --- Redemptions by method (channel) ------------------------------
        if has_col("dash_redemption_day", "channel"):
            red_ch = q(f"""
                SELECT channel,
                       SUM(redemptions)  AS redemptions,
                       SUM(redeem_value) AS redeem_value
                FROM dash_redemption_day {day_scoped()}
                GROUP BY 1 ORDER BY redeem_value DESC
            """)
            if not red_ch.empty and red_ch.redemptions.sum() > 0:
                st.divider()
                st.markdown("#### Redemptions by method")
                st.markdown(
                    '<div class="howto"><b>How to read this.</b> Method is '
                    '<b>how the order was taken</b> — rung at an '
                    '<b>In-Store</b> register, placed on <b>Non-Stop</b>, or '
                    'sent out for <b>Delivery</b> — mapped from the register '
                    'each redemption went through. Use it to see where '
                    'loyalty value is actually being claimed: a method with '
                    'lots of redemptions but low redemption dollars is many '
                    'small claims; the reverse is a few big ones.</div>',
                    unsafe_allow_html=True)
                tot_v = red_ch.redeem_value.sum()
                tot_n = red_ch.redemptions.sum()
                Lc, Rc = st.columns([2, 3])
                with Lc:
                    st.dataframe(pd.DataFrame({
                        "Method": red_ch.channel,
                        "Redemptions": red_ch.redemptions,
                        "Redemption $": red_ch.redeem_value.round(0),
                        "% of value": (red_ch.redeem_value
                                       / tot_v * 100).round(1),
                        "$ per claim": (red_ch.redeem_value
                                        / red_ch.redemptions.replace(
                                            0, np.nan)).round(2),
                    }), use_container_width=True, hide_index=True,
                        column_config={
                            "Redemptions": st.column_config.NumberColumn(
                                format="%d"),
                            "Redemption $": st.column_config.NumberColumn(
                                format="$%d"),
                            "% of value": st.column_config.NumberColumn(
                                format="%.1f%%"),
                            "$ per claim": st.column_config.NumberColumn(
                                format="$%.2f"),
                        })
                with Rc:
                    red_ch["label"] = red_ch.apply(
                        lambda r: f"{int(r.redemptions):,} claims · "
                                  f"{r.redeem_value/tot_v*100:.0f}% of $",
                        axis=1)
                    fig = px.bar(red_ch.sort_values("redeem_value"),
                                 x="redeem_value", y="channel",
                                 orientation="h", text="label",
                                 color_discrete_sequence=[ACCENT])
                    fig.update_traces(textposition="outside",
                                      textfont_size=11, cliponaxis=False)
                    fig.update_layout(xaxis_title="Redemption $",
                                      yaxis_title="",
                                      xaxis=dict(tickformat="$~s"))
                    charts.show(fig, key="pc_channel", kind="hbar", height=260)

        st.divider()

        # --- Store scorecard ---------------------------------------------
        if not red_store.empty and len(keys) > 1:
            st.markdown("#### Store redemption scorecard")
            st.markdown('<div class="howto"><b>How to read the scorecard.</b> '
                        '<b>Redemption Rate</b> is engagement. '
                        '<b>Redemption Cost %</b> is the true price of the program. '
                        '<b>Sales / Redeem Bkt</b> is total store sales divided by the '
                        'number of redeeming baskets.</div>',
                        unsafe_allow_html=True)

            red_store["redeem_rate"] = red_store.redeem_baskets / red_store.baskets.replace(0, float("nan"))
            red_store["redeem_pct_of_net"] = red_store.redeem_value / red_store.net.replace(0, float("nan"))
            red_store["sales_per_redeem_basket"] = red_store.net / red_store.redeem_baskets.replace(0, float("nan"))

            by_rate = red_store.sort_values("redeem_rate", ascending=False)

            h1, h2, h3, h4 = st.columns(4)
            with h1:
                top = by_rate.iloc[0]
                st.markdown(f'<div class="alert a-ok"><b>Most redeemed</b><br>'
                            f'{STORES.get(top.store_key, top.store_key)} — '
                            f'{top.redeem_rate*100:.1f}%</div>',
                            unsafe_allow_html=True)
            with h2:
                bot = by_rate.iloc[-1]
                st.markdown(f'<div class="alert a-warn"><b>Least redeemed</b><br>'
                            f'{STORES.get(bot.store_key, bot.store_key)} — '
                            f'{bot.redeem_rate*100:.1f}%</div>',
                            unsafe_allow_html=True)
            with h3:
                top_c = red_store.sort_values("redeem_pct_of_net").iloc[0]
                st.markdown(f'<div class="alert a-ok"><b>Lowest redemption cost</b><br>'
                            f'{STORES.get(top_c.store_key, top_c.store_key)} — '
                            f'{top_c.redeem_pct_of_net*100:.1f}% of net</div>',
                            unsafe_allow_html=True)
            with h4:
                bot_c = red_store.sort_values("redeem_pct_of_net").iloc[-1]
                st.markdown(f'<div class="alert a-warn"><b>Highest redemption cost</b><br>'
                            f'{STORES.get(bot_c.store_key, bot_c.store_key)} — '
                            f'{bot_c.redeem_pct_of_net*100:.1f}% of net</div>',
                            unsafe_allow_html=True)
            st.caption("Cards show how often each store redeems (share of baskets with a "
                       "redemption) and what the programme costs it (redemption dollars as a "
                       "share of net sales). Sales / Redeem Bkt is not a return: it is just "
                       "average basket divided by redemption rate, so it is lowest where "
                       "redemption is highest.")

            st.dataframe(pd.DataFrame({
                "Store": red_store.store_key.map(STORES),
                "Baskets": red_store.baskets,
                "Redeem Baskets": red_store.redeem_baskets,
                "Redemption $": red_store.redeem_value.round(0),
                "Net $": red_store.net.round(0),
                "Redemption Rate %": (red_store.redeem_rate * 100).round(1),
                "Redemption Cost %": (red_store.redeem_pct_of_net * 100).round(1),
                "Sales / Redeem Bkt": red_store.sales_per_redeem_basket.round(0),
            }), use_container_width=True, hide_index=True, column_config={
                "Redemption $": st.column_config.NumberColumn(format="$%d"),
                "Net $": st.column_config.NumberColumn(format="$%d"),
                "Redemption Rate %": st.column_config.NumberColumn(format="%.1f%%"),
                "Redemption Cost %": st.column_config.NumberColumn(format="%.1f%%"),
                "Sales / Redeem Bkt": st.column_config.NumberColumn(format="$%d"),
            })

        st.divider()
        heading("Redemptions as % of net sales")
        st.markdown('<p class="note">A steady 3-5% is healthy. A spike to 8-10% '
                    'means either a major promotion or runaway point accumulation. '
                    'A decline below 2% means customers are not engaging.</p>',
                    unsafe_allow_html=True)
        fig = px.line(red, x="wk_date", y=red.redeem_pct_of_net*100,
                      markers=True, color_discrete_sequence=[WARN])
        fig.update_traces(line=dict(width=2.5), marker=dict(size=6),
                          hovertemplate="%{y:.1f}%<extra></extra>")
        fig.update_layout(yaxis_title="% of net sales", xaxis_title="",
                          hovermode="x unified", showlegend=False)
        fig.update_yaxes(ticksuffix="%")
        charts.show(fig, key="pc10", kind="line")

    # --- Brand redemption section (from original author, when table exists) ---
    st.divider()
    st.markdown("#### Brand performance in redeeming baskets")
    st.markdown('<div class="howto"><b>How to read this.</b> Alpine records a '
                'redemption against a basket, but its offers are named after '
                'the product they discount. Matching the offer name to the '
                'basket contents recovers which brand the money was spent '
                'on.<br><br>'
                'The column that matters most is <b>first-visit redeemers</b>. '
                'An offer redeemed by someone on their first-ever visit bought '
                'you a customer. One redeemed by a regular discounted a sale '
                'you were already getting. Both can be worth doing — but they '
                'are different purchases.</div>', unsafe_allow_html=True)

    rd = q(f"""
        SELECT brand, category,
               SUM(redemptions)            AS redemptions,
               SUM(redeem_value)           AS spend,
               SUM(redeemers)              AS redeemers,
               SUM(first_visit_redeemers)  AS first_visit,
               SUM(established_redeemers)  AS established,
               SUM(avg_basket * redemptions) AS basket_x_red,
               SUM(CASE WHEN avg_basket IS NOT NULL THEN redemptions END) AS basket_w
        FROM dash_brand_redemption {wf}
        GROUP BY 1,2
    """)

    if not table_exists("dash_brand_redemption"):
        ui.empty("The published data file predates this tab. It will populate "
                "after the next scheduled refresh rebuilds it.")
    elif rd.empty or rd.spend.sum() == 0:
        ui.empty("No redemption data yet. Redemption attribution runs during "
                "the ETL, so periods loaded before it existed do not have it "
                "— a full reload populates them.")
    else:
        attributed = rd[rd.brand.notna()]
        unattributed = rd[rd.brand.isna()]
        total = rd.spend.sum()

        fv = attributed.first_visit.sum()
        est = attributed.established.sum()
        ui.kpi_row([
            ui.kpi("Total redeemed", f"${total:,.0f}",
                   help="Value of loyalty offers redeemed in the loaded period."),
            ui.kpi("Redemptions", f"{int(rd.redemptions.sum()):,}"),
            ui.kpi("Attributed to a brand",
                   f"{attributed.spend.sum()/total*100:.0f}%",
                   help="The rest could not be matched to a product with confidence."),
            ui.kpi("First-visit redeemers", f"{int(fv):,}",
                   help="Customers who redeemed on their first-ever visit."),
        ])

        if est > 0:
            share_new = fv / max(fv + est, 1) * 100
            tone = "a-ok" if share_new > 40 else "a-warn"
            st.markdown(
                f'<div class="alert {tone}">Of redeemers whose tenure is '
                f'known, <b>{share_new:.0f}%</b> were on their first visit and '
                f'<b>{100-share_new:.0f}%</b> were established 90+ days. '
                f'{"Weighted toward acquisition." if share_new > 40 else "Weighted toward customers who were already returning."}'
                f'</div>', unsafe_allow_html=True)

        st.divider()
        st.markdown("##### By brand")
        a = attributed.groupby("brand", as_index=False).agg(
            category=("category", "first"), redemptions=("redemptions", "sum"),
            spend=("spend", "sum"), redeemers=("redeemers", "sum"),
            first_visit=("first_visit", "sum"),
            established=("established", "sum"),
            basket_x_red=("basket_x_red", "sum"),
            basket_w=("basket_w", "sum")).sort_values("spend", ascending=False)
        # Weighted by redemptions (the table has no basket count), not an
        # average of per-row averages.
        a["avg_basket"] = a.basket_x_red / a.basket_w.replace(0, float("nan"))
        a["cost_per_redeemer"] = a.spend / a.redeemers.replace(0, float("nan"))

        st.dataframe(pd.DataFrame({
            "Brand": a.brand,
            "Category": a.category,
            "Redemptions": a.redemptions,
            "Spend $": a.spend.round(0),
            "Redeemers": a.redeemers,
            "First-visit": a.first_visit,
            "Established": a.established,
            "Cost per redeemer": a.cost_per_redeemer.round(2),
            "Avg basket (weighted)": a.avg_basket.round(2),
        }), use_container_width=True, hide_index=True, column_config={
            "Redemptions": st.column_config.NumberColumn(format="%d"),
            "Spend $": st.column_config.NumberColumn(format="$%d"),
            "Redeemers": st.column_config.NumberColumn(format="%d"),
            "First-visit": st.column_config.NumberColumn(format="%d"),
            "Established": st.column_config.NumberColumn(format="%d"),
            "Cost per redeemer": st.column_config.NumberColumn(format="$%.2f"),
            "Avg basket (weighted)": st.column_config.NumberColumn(format="$%.2f"),
        })
        st.caption("Avg basket is weighted by redemptions across stores and categories. "
                   "Redeemers, First-visit and Established are summed across stores, so a "
                   "person who redeemed at two stores is counted twice.")

        if a.brand.astype(str).str.startswith(
                ("Secret Drops", "Travel Club Substitution")).any():
            st.markdown(
                '<p class="note"><b>Secret Drops</b> and <b>Travel Club '
                'Substitution</b> rows are promo families, not brands — the '
                'offer never names a product (mystery bags and out-of-stock '
                'swaps). Pick one in the drill-down below to see what '
                'customers actually received.</p>', unsafe_allow_html=True)

        if len(unattributed) and unattributed.spend.sum() > 0:
            st.markdown(
                f'<p class="note">${unattributed.spend.sum():,.0f} across '
                f'{int(unattributed.redemptions.sum()):,} redemptions could '
                f'not be matched to a brand or promo family.</p>',
                unsafe_allow_html=True)

        @st.fragment
        def _frag_redeem_sku():
            # --- Brand → SKU redemption drill-down -------------------------
            st.divider()
            st.markdown("##### Which SKUs were redeemed, by brand")
            st.markdown(
                '<div class="howto"><b>How to read this.</b> Pick a brand — or a '
                'promo family like Secret Drops — to see what was actually rung '
                'up for its redemptions. The same offer appears under different '
                'names over time ("Loyalty …", the "Loytaly …" typo, "Travel '
                'Club …"), so rows group by the product, not the offer name. '
                'Where a menu item was swapped at the register, the SKU shown is '
                'the one the customer actually received. A substitution that '
                'could not be traced to a product is listed as unresolved rather '
                'than by its offer name, so it is never mistaken for a SKU.'
                '</div>',
                unsafe_allow_html=True)

            brand_opts = sorted(attributed.brand.dropna().unique())
            sel_brand = st.selectbox("Select a brand", brand_opts,
                                     key="redeem_brand_sku")

            # Group by the matched product (strain-level) when the published file
            # has it; older files only carry offer names. Offer-name variants —
            # "Loyalty …", the "Loytaly …" typo — roll up into one row per strain.
            try:
                sku = q(f"""
                SELECT CASE
                         WHEN product IS NOT NULL THEN product
                         WHEN lower(offer_name) LIKE '%substitution%'
                           THEN 'Not resolved to a product'
                         ELSE offer_name
                       END AS sku,
                       CASE
                         WHEN product IS NULL
                          AND lower(offer_name) LIKE '%substitution%'
                           THEN 'Unresolved'
                         ELSE category
                       END AS category,
                       SUM(redemptions) AS redemptions,
                       SUM(redeem_value) AS spend,
                       SUM(avg_basket * redemptions)
                         / NULLIF(SUM(CASE WHEN avg_basket IS NOT NULL
                                           THEN redemptions END), 0) AS avg_basket
                FROM dash_offer_performance
                WHERE brand = '{sel_brand.replace("'", "''")}' {af}
                GROUP BY 1,2
                ORDER BY spend DESC
            """)
                if not len(sku):
                    raise ValueError("empty")
            except Exception:
                sku = q(f"""
                SELECT offer_name AS sku, category,
                       SUM(redemptions) AS redemptions,
                       SUM(redeem_value) AS spend,
                       SUM(avg_basket * redemptions)
                         / NULLIF(SUM(CASE WHEN avg_basket IS NOT NULL
                                           THEN redemptions END), 0) AS avg_basket
                FROM dash_offer_performance
                WHERE brand = '{sel_brand.replace("'", "''")}' {af}
                GROUP BY 1,2
                ORDER BY spend DESC
            """)

            if sku.empty:
                ui.empty(f"No redeemed offers matched to {sel_brand}.")
            else:
                sku["cost_per_redemption"] = sku.spend / sku.redemptions.replace(
                    0, float("nan"))

                _real = sku[sku.sku.astype(str) != "Not resolved to a product"]
                ui.kpi_row([
                    ui.kpi("SKUs redeemed", f"{len(_real):,}"),
                    ui.kpi("Redemptions", f"{int(sku.redemptions.sum()):,}"),
                    ui.kpi("Redemption $", f"${sku.spend.sum():,.0f}"),
                ])

                st.dataframe(pd.DataFrame({
                    "SKU / Offer": sku.sku,
                    "Category": sku.category,
                    "Redemptions": sku.redemptions,
                    "Spend $": sku.spend.round(0),
                    "Cost each": sku.cost_per_redemption.round(2),
                    "Avg basket (weighted)": sku.avg_basket.round(2),
                }), use_container_width=True, hide_index=True, column_config={
                    "Redemptions": st.column_config.NumberColumn(format="%d"),
                    "Spend $": st.column_config.NumberColumn(format="$%d"),
                    "Cost each": st.column_config.NumberColumn(format="$%.2f"),
                    "Avg basket (weighted)": st.column_config.NumberColumn(format="$%.2f"),
                })

                top = sku.head(15)
                fig = px.bar(top, x="spend", y="sku", orientation="h",
                             color_discrete_sequence=[ACCENT],
                             labels={"spend": "Redemption $", "sku": ""})
                fig.update_layout(yaxis=dict(autorange="reversed"))
                fig.update_xaxes(tickformat="$~s")
                charts.show(fig, key="pc17", kind="hbar", height=max(280, 36 * len(top)))

            # --- Off-menu picks: what redeemers chose instead -------------------
            st.divider()
            st.markdown("##### Chosen instead — off-menu picks")
            st.markdown(
                '<div class="howto"><b>How to read this.</b> A substitution is '
                'rung when the reward a customer wants is not in stock — they '
                'pick something of similar value and the discount is written '
                'down to the price of that item. Because the discount equals '
                'what they took, the item is identifiable from the amount. Rows '
                'where the customer received the advertised reward are excluded, '
                'so what remains is the demand your rewards menu is not serving '
                '— ranked by redemption dollars, a ready-made shortlist of '
                'candidates. Not every substitution resolves; the unmatched '
                'count is shown below.</div>',
                unsafe_allow_html=True)
            subs_raw = q(f"""
            SELECT offer_name, brand, product AS sku, category,
                   SUM(redemptions)  AS redemptions,
                   SUM(redeem_value) AS spend
            FROM dash_offer_performance
            WHERE match_method = 'substituted-line'
              AND lower(offer_name) LIKE '%substitution%'
              AND product IS NOT NULL {af}
            GROUP BY 1,2,3,4
        """)
            if subs_raw.empty:
                ui.empty("No substitutions resolved yet. They appear after the "
                        "next data rebuild, once re-matching has run.")
            else:
                on = subs_raw.apply(
                    lambda r: is_on_menu(r.offer_name, r.brand, r.category, r.sku),
                    axis=1)
                kept, menu_rows = subs_raw[~on], subs_raw[on]

                subs = (kept.groupby(["sku", "category"], as_index=False)
                            .agg(redemptions=("redemptions", "sum"),
                                 spend=("spend", "sum"),
                                 offers=("offer_name", "nunique"))
                            .sort_values("spend", ascending=False))

                if subs.empty:
                    ui.empty("Every resolved substitution was the advertised "
                             "reward \u2014 no off-menu picks in this window.",
                             title="Nothing off the menu")
                else:
                    st.dataframe(pd.DataFrame({
                        "SKU chosen": subs.sku,
                        "Category": subs.category,
                        "Times picked": subs.redemptions,
                        "Redemption $": subs.spend.round(0),
                        "Via # of tiers": subs.offers,
                    }), use_container_width=True, hide_index=True, column_config={
                        "Times picked": st.column_config.NumberColumn(format="%d"),
                        "Redemption $": st.column_config.NumberColumn(format="$%d"),
                        "Via # of tiers": st.column_config.NumberColumn(
                            format="%d"),
                    })

                    st.markdown("###### Where the gap is, by tier")
                    tier = (kept.assign(tier=kept.offer_name)
                                .groupby(["tier", "category"], as_index=False)
                                .agg(picks=("redemptions", "sum"),
                                     spend=("spend", "sum"))
                                .sort_values(["tier", "spend"], ascending=False))
                    st.dataframe(pd.DataFrame({
                        "Tier": tier.tier,
                        "Category taken": tier.category,
                        "Times picked": tier.picks,
                        "Redemption $": tier.spend.round(0),
                    }), use_container_width=True, hide_index=True, column_config={
                        "Times picked": st.column_config.NumberColumn(format="%d"),
                        "Redemption $": st.column_config.NumberColumn(format="$%d"),
                    })

                if len(menu_rows):
                    st.markdown(
                        f'<p class="note">'
                        f'{int(menu_rows.redemptions.sum()):,} substitutions were '
                        f'the advertised reward for their tier and are excluded '
                        f'above — the discount is also used as the ordinary way '
                        f'to ring a reward, so substitution volume is an upper '
                        f'bound on stockouts, not a measure of them.</p>',
                        unsafe_allow_html=True)

                unres = q(f"""
                SELECT SUM(redemptions) AS n
                FROM dash_offer_performance
                WHERE match_method = 'unmatched'
                  AND lower(offer_name) LIKE '%substitution%' {af}
            """)
                if len(unres) and pd.notna(unres.n.iloc[0]) and unres.n.iloc[0]:
                    st.markdown(
                        f'<p class="note">{int(unres.n.iloc[0]):,} substitutions '
                        f'could not be resolved to a product — usually a '
                        f'redemption worth more than anything in the basket, or a '
                        f'reward split across items.</p>',
                        unsafe_allow_html=True)

            st.divider()
            st.markdown("##### Spend against basket size")
            st.markdown('<p class="note">Each point is a brand or promo family. '
                        'Right means redeemed often; up means customers spend '
                        'big when they redeem. The upper right is where the '
                        'programme is earning its keep.</p>',
                        unsafe_allow_html=True)
            fig = px.scatter(a, x="redemptions", y="avg_basket", size="spend",
                             color="category", hover_name="brand", size_max=38,
                             color_discrete_map={c: cat_color(c)
                                                 for c in a.category.unique()})
            fig.update_layout(xaxis_title="Redemptions",
                              yaxis_title="Average basket $")
            fig.update_yaxes(tickformat="$,.0f")
            charts.show(fig, key="pc11", kind="scatter")

            off = q(f"""
            SELECT offer_name, brand, category,
                   SUM(redemptions) AS redemptions,
                   SUM(redeem_value) AS spend,
                   SUM(avg_basket * redemptions)
                     / NULLIF(SUM(CASE WHEN avg_basket IS NOT NULL
                                       THEN redemptions END), 0) AS avg_basket
            FROM dash_offer_performance {wf}
            GROUP BY 1,2,3 ORDER BY spend DESC
        """)
            if not off.empty:
                st.divider()
                st.markdown("##### Individual offers")
                off["cost_per_redemption"] = off.spend / off.redemptions.replace(
                    0, float("nan"))
                st.dataframe(pd.DataFrame({
                    "Offer": off.offer_name,
                    "Brand": off.brand,
                    "Redemptions": off.redemptions,
                    "Spend $": off.spend.round(0),
                    "Cost each": off.cost_per_redemption.round(2),
                    "Avg basket (weighted)": off.avg_basket.round(2),
                }), use_container_width=True, hide_index=True, column_config={
                    "Spend $": st.column_config.NumberColumn(format="$%d"),
                    "Cost each": st.column_config.NumberColumn(format="$%.2f"),
                    "Avg basket (weighted)": st.column_config.NumberColumn(format="$%.2f"),
                })

            st.markdown('<p class="note">These figures describe what redemptions '
                        'cost and who used them. They do not show whether the '
                        'offer caused the visit — redeemers are your most engaged '
                        'customers by construction.</p>', unsafe_allow_html=True)
        _frag_redeem_sku()



# -------------------------------------------------------------- projections
def section_projections():
    ui.section("Next quarter projection",
               blurb=f"A straight-line fit over the last "
                     f"**{min(26, len(WIN))} complete weeks** of your selected "
                     f"window (at most 26, and a partial latest week is left out), "
                     f"extended 13 weeks forward. It has no seasonal term. Use as a "
                     f"baseline, not a forecast.")
    if len(WIN) < 12:
        st.markdown(
            f'<div class="alert a-warn">A 13-week projection off '
            f'{len(WIN)} weeks of history will swing hard on one unusual '
            f'week. Widen the sidebar window to at least 12 weeks before '
            f'quoting these numbers.</div>', unsafe_allow_html=True)
    proj_bw = q(f"""
        SELECT iso_year, iso_week, SUM(baskets) AS baskets, SUM(net) AS net
        FROM dash_basket_week {wfw}
        GROUP BY 1,2
        ORDER BY 1,2
    """)
    if len(proj_bw) < 8:
        ui.empty("Not enough weekly history to build a projection.")
    else:
        proj_bw["wk_date"] = pd.to_datetime(
            proj_bw.iso_year.astype(str) + "-W" + proj_bw.iso_week.astype(str).str.zfill(2) + "-1",
            format="%G-W%V-%u", errors="coerce")
        proj_bw = proj_bw.sort_values("wk_date").reset_index(drop=True)
        # A partial latest week would pull the line down: fit on complete
        # weeks only, and project forward from the last complete week.
        _lw_date = pd.Timestamp.fromisocalendar(
            int(weeks.iloc[-1].iso_year), int(weeks.iloc[-1].iso_week), 1)
        fit_bw = (proj_bw[proj_bw.wk_date < _lw_date]
                  if PARTIAL_WEEK and proj_bw.wk_date.iloc[-1] == _lw_date
                  else proj_bw).reset_index(drop=True)
        if len(fit_bw) < 8:
            ui.empty("Not enough complete weeks to build a projection.")
            return
        trend_n = min(26, len(fit_bw))
        trend_bw = fit_bw.tail(trend_n).copy().reset_index(drop=True)
        trend_bw["x"] = range(len(trend_bw))
        z_b = np.polyfit(trend_bw.x, trend_bw.baskets, 1)
        z_n = np.polyfit(trend_bw.x, trend_bw.net, 1)
        _res = trend_bw.net - np.polyval(z_n, trend_bw.x)
        res_sd = float(np.std(_res, ddof=2)) if len(trend_bw) > 2 else 0.0
        last_date = fit_bw.wk_date.iloc[-1]
        future_dates = pd.date_range(start=last_date + pd.Timedelta(weeks=1),
                                     periods=13, freq="W-MON")
        future_x = range(len(trend_bw), len(trend_bw) + 13)
        proj_baskets = np.maximum(np.polyval(z_b, future_x), 0)
        proj_net = np.maximum(np.polyval(z_n, future_x), 0)
        proj_df = pd.DataFrame({
            "wk_date": future_dates,
            "projected_baskets": proj_baskets,
            "projected_net": proj_net
        })
        total_proj_net = proj_df.projected_net.sum()
        total_proj_baskets = proj_df.projected_baskets.sum()
        cur_quarter = fit_bw.tail(13).net.sum()
        cur_baskets = fit_bw.tail(13).baskets.sum()
        ui.kpi_row([
            ui.kpi("Projected Quarter Net", f"${total_proj_net:,.0f}",
                   f"{(total_proj_net/cur_quarter-1)*100:+.1f}% vs last 13 wks"),
            ui.kpi("Projected Baskets", f"{total_proj_baskets:,.0f}",
                   f"{(total_proj_baskets/cur_baskets-1)*100:+.1f}% vs last 13 wks"),
            ui.kpi("Projected ATV", f"${total_proj_net/total_proj_baskets:.2f}"),
            ui.kpi("Trend weeks used", f"{trend_n}"),
        ])
        st.divider()
        heading("Projected net sales by week")
        fig = go.Figure()
        # Quiet band: +/- 2 residual standard deviations of the weekly fit.
        _band = 2 * res_sd
        _hex = WARN.lstrip("#")
        _fill = (f"rgba({int(_hex[0:2], 16)},{int(_hex[2:4], 16)},"
                 f"{int(_hex[4:6], 16)},0.12)" if len(_hex) == 6
                 else "rgba(150,150,150,0.12)")
        fig.add_scatter(x=proj_df.wk_date,
                        y=proj_df.projected_net + _band, mode="lines",
                        line=dict(width=0), hoverinfo="skip",
                        showlegend=False)
        fig.add_scatter(x=proj_df.wk_date,
                        y=np.maximum(proj_df.projected_net - _band, 0),
                        mode="lines", line=dict(width=0), fill="tonexty",
                        fillcolor=_fill, hoverinfo="skip",
                        name="Typical weekly range")
        fig.add_scatter(x=proj_bw.wk_date, y=proj_bw.net, name="Historical",
                        mode="lines+markers", line=dict(color=ACCENT, width=2),
                        marker=dict(size=5))
        fig.add_scatter(x=proj_df.wk_date, y=proj_df.projected_net,
                        name="Projected", mode="lines+markers",
                        line=dict(color=WARN, width=2, dash="dash"),
                        marker=dict(size=5))
        fig.update_layout(yaxis=dict(title="Net $", tickformat="$~s"),
                          xaxis_title="", hovermode="x unified")
        charts.show(fig, key="pc15", kind="line")
        st.caption(
            f"Straight-line fit over the last {trend_n} complete weeks"
            + (" (the partial latest week is shown but not fitted)"
               if len(fit_bw) < len(proj_bw) else "")
            + f". Shaded band: plus or minus 2 residual standard deviations "
              f"(${_band:,.0f} a week), the usual week-to-week scatter around "
              f"the line. It does not include seasonality or the chance that "
              f"the trend itself changes, so real misses can be larger.")
        st.divider()
        heading("Category projections")
        proj_cat = q(f"""
            SELECT iso_year, iso_week, category, SUM(net) AS net
            FROM dash_category_week {wfw}
            GROUP BY 1,2,3
            ORDER BY 1,2,3
        """)
        if not proj_cat.empty:
            proj_cat["wk_date"] = pd.to_datetime(
                proj_cat.iso_year.astype(str) + "-W" +
                proj_cat.iso_week.astype(str).str.zfill(2) + "-1",
                format="%G-W%V-%u", errors="coerce")
            proj_cat = proj_cat.sort_values(["category", "wk_date"])
            if PARTIAL_WEEK:       # same rule as above: fit complete weeks
                proj_cat = proj_cat[proj_cat.wk_date < _lw_date]
            cat_rows = []
            for cat, g in proj_cat.groupby("category"):
                g = g.tail(min(26, len(g))).copy().reset_index(drop=True)
                if len(g) >= 4:
                    g["x"] = range(len(g))
                    try:
                        z = np.polyfit(g.x, g.net, 1)
                        future = np.maximum(
                            np.polyval(z, range(len(g), len(g) + 13)), 0)
                        cat_rows.append({
                            "category": cat,
                            "projected_quarter": future.sum(),
                            "trend_weekly": z[0],
                            "latest_13wk": g.net.tail(13).sum()
                        })
                    except Exception:
                        pass
            if cat_rows:
                cat_proj = pd.DataFrame(cat_rows).sort_values(
                    "projected_quarter", ascending=False)
                cat_proj["vs_last_quarter"] = (
                    cat_proj.projected_quarter / cat_proj.latest_13wk - 1) * 100
                st.dataframe(pd.DataFrame({
                    "Category": cat_proj.category,
                    "Projected Quarter $": cat_proj.projected_quarter.round(0),
                    "vs Last 13 Wks %": cat_proj.vs_last_quarter.round(1),
                    "Weekly Trend $": cat_proj.trend_weekly.round(0),
                }), use_container_width=True, hide_index=True, column_config={
                    "Projected Quarter $": st.column_config.NumberColumn(
                        format="$%d"),
                    "vs Last 13 Wks %": st.column_config.NumberColumn(
                        format="%.1f%%"),
                    "Weekly Trend $": st.column_config.NumberColumn(
                        format="$%d"),
                })
                fig = go.Figure()
                fig.add_bar(x=cat_proj.category, y=cat_proj.latest_13wk,
                            name="Last 13 wks", marker_color=ACCENT, opacity=.7)
                fig.add_bar(x=cat_proj.category, y=cat_proj.projected_quarter,
                            name="Projected 13 wks", marker_color=WARN,
                            opacity=.7)
                fig.update_layout(yaxis=dict(title="Net $", tickformat="$~s"),
                                  xaxis_title="", barmode="group",
                                  hovermode="x unified")
                charts.show(fig, key="pc16", kind="bar")
            else:
                ui.empty("Not enough category history to project.")

# ----------------------------------------------------------------- glossary
def section_terms():
    ui.section("What the terms mean",
               blurb="Everything on this dashboard, in plain language. Terms "
                     "with a dotted underline elsewhere show a short version "
                     "on hover.")

    groups = [
        ("Money and volume",
         ["net sales", "basket", "average basket", "gross margin", "units"]),
        ("The metrics that matter most",
         ["$/100 baskets", "penetration"]),
        ("Reading the charts",
         ["control limits", "baseline", "run rule", "Δ WoW", "pp"]),
        ("Channels",
         ["channel", "channel index"]),
        ("How categories relate",
         ["co-purchase lift", "substitutes", "affinity"]),
        ("Inventory",
         ["SSI", "days supply", "inventory at cost", "SKUs", "sellable stock"]),
        ("Promos (Promo Lab)",
         ["qualifying", "applied", "near miss", "est. discount",
          "break-even volume lift"]),
        ("Models (Model Lab, TL;DR)",
         ["regression", "coefficient", "residual", "R²", "backtest",
          "stock as a control"]),
    ]

    for title, terms in groups:
        st.markdown(f"##### {title}")
        for t in terms:
            body = GLOSSARY.get(t.lower(), "")
            if not body:
                continue
            body = body.replace("\n\n", "<br><br>")
            st.markdown(
                f'<div class="gloss-entry"><b>{t}</b><br>'
                f'<span class="gloss-body">{body}</span></div>',
                unsafe_allow_html=True)
        st.markdown("")

    st.divider()
    st.markdown("##### A note on reading any of this")
    st.markdown(
        '<p class="note">These figures describe what happened, not why. A '
        'category falling outside its normal range is a reason to ask a '
        'question, not an answer. The most common causes — a stockout, a '
        'price change, a competitor promotion, a menu reshuffle — do not '
        'appear in this data at all, and someone on the floor will usually '
        'know which one it was.</p>', unsafe_allow_html=True)


def render_winback_model():
    """Win-back model (the original Promo Lab): churn by category/store/brand + ROI estimates.
    Rendered as the "Win-back model" sub-tab of the Promo Lab tab (promo_lab_tab.py).
    Uses fact_line locally, or the privacy-safe dash_promo_* tables online."""
    import os
    import numpy as np
    import pandas as pd

    st.markdown("##### Win-back model - discount intelligence & break-even")
    st.caption("Where lapsed buyers concentrate, and the break-even on a win-back discount. "
               "Margins come from the data; the win-back rate is your assumption, not a prediction.")
    st.markdown('<p class="note"><b>How to read this.</b> This tab answers one question: where is it worth spending discount dollars? Here <b>churn</b> means <b>customers who last bought this category at this store more than N days ago, across the whole history</b> (N is the lapse window below). It includes one-time buyers from years ago, and someone who stopped buying a category at one store but shops elsewhere still counts. That is why churn is above 90% almost everywhere. Every figure is a <b>break-even threshold, not a prediction</b>: it shows what a win-back promo would have to achieve to pay for its own discount, given the win-back rate you assume. Nothing here is a measured response rate until a real campaign measures one.</p>', unsafe_allow_html=True)

    # ---------- data: full detail locally, privacy-safe aggregates online ----------
    pub_cat, pub_brand = pd.DataFrame(), pd.DataFrame()
    df = q("""SELECT customer_key, store_key, txn_ts, category, brand,
                     basket_id, net_sales, gross_margin
              FROM fact_line WHERE customer_key IS NOT NULL""")
    if df.empty:
        try:
            import duckdb
            for cand in [os.path.join(os.path.dirname(os.path.abspath(__file__)), "tta.duckdb"),
                         r"C:\Users\User\cerebral\Cerebral\tta.duckdb"]:
                if os.path.exists(cand):
                    try:
                        con = duckdb.connect(cand, read_only=True)
                        df = con.execute("""SELECT customer_key, store_key, txn_ts, category, brand,
                                                   basket_id, net_sales, gross_margin
                                            FROM fact_line WHERE customer_key IS NOT NULL""").df()
                        con.close()
                    except Exception:
                        pass
                if not df.empty:
                    break
        except Exception:
            pass

    if not df.empty:
        work = df.copy()
        work["txn_ts"] = pd.to_datetime(work["txn_ts"], errors="coerce")
        work = work.dropna(subset=["txn_ts", "customer_key"])
        today = work["txn_ts"].max()

        def build_pub(dim):
            pc = (work.groupby(["store_key", dim, "customer_key"])
                      .agg(last=("txn_ts", "max"), n=("basket_id", "nunique"),
                           spend=("net_sales", "sum"), gm=("gross_margin", "sum"))
                      .reset_index())
            days = (today - pc["last"]).dt.days
            pc["repeat"] = (pc["n"] > 1).astype(int)
            for wdays in (30, 45, 60, 90):
                pc[f"churned_{wdays}"] = (days > wdays).astype(int)
                pc[f"lapsed_spend_{wdays}"] = pc["spend"] * pc[f"churned_{wdays}"]
            return (pc.groupby(["store_key", dim])
                      .agg(customers=("customer_key", "count"),
                           repeat_buyers=("repeat", "sum"),
                           spend_sum=("spend", "sum"), gm_sum=("gm", "sum"),
                           **{f"churned_{w}": (f"churned_{w}", "sum") for w in (30, 45, 60, 90)},
                           **{f"lapsed_spend_{w}": (f"lapsed_spend_{w}", "sum") for w in (30, 45, 60, 90)})
                      .reset_index())

        pub_cat = build_pub("category")
        pub_brand = build_pub("brand") if work["brand"].notna().any() else pd.DataFrame()
    else:
        pub_cat = q("SELECT * FROM dash_promo_category")
        pub_brand = q("SELECT * FROM dash_promo_brand")

    if pub_cat.empty:
        st.warning("No customer-level data found. The published file needs a rebuild "
                   "(publish.py) that includes the dash_promo tables.")
        return

    # ---------- assumptions ----------
    a1, a2, a3, a4 = st.columns(4)
    LAPSE = a1.selectbox("Lapse window (days)", [30, 45, 60, 90], index=0,
                         help="No purchase within this window = churned")
    WINBACK = a2.slider("Expected win-back rate", 1, 40, 10) / 100
    DISCOUNT = a3.slider("Discount depth", 5, 50, 20) / 100
    MIN_CUST = a4.slider("Min customers per segment", 5, 100, 30)

    CH, LS = f"churned_{LAPSE}", f"lapsed_spend_{LAPSE}"

    def roi_table(pub, group_cols):
        g = pub.groupby(group_cols).agg(
            customers=("customers", "sum"), repeat_buyers=("repeat_buyers", "sum"),
            spend_sum=("spend_sum", "sum"), gm_sum=("gm_sum", "sum"),
            churned=(CH, "sum"), lapsed_spend=(LS, "sum")).reset_index()
        g["churn_rate"] = (g["churned"] / g["customers"].clip(lower=1) * 100).round(1)
        g["repeat_rate"] = (g["repeat_buyers"] / g["customers"].clip(lower=1) * 100).round(1)
        g["real_margin"] = np.where(g["spend_sum"] > 0, g["gm_sum"] / g["spend_sum"], 0.5)
        g["avg_lapsed_spend"] = (g["lapsed_spend"] / g["churned"].clip(lower=1)).round(0)
        g["reachable"] = g["churned"].astype(int)
        g["expected_winbacks"] = (g["reachable"] * WINBACK).round(1)
        g["incr_revenue"] = (g["expected_winbacks"] * g["avg_lapsed_spend"]).round(0)
        g["promo_cost"] = (g["incr_revenue"] * DISCOUNT).round(0)
        g["incr_profit"] = (g["incr_revenue"] * g["real_margin"]).round(0)
        g["net_gain"] = (g["incr_profit"] - g["promo_cost"]).round(0)
        g = g[(g["customers"] >= MIN_CUST) & (g["reachable"] >= 5)]
        return g.sort_values("net_gain", ascending=False)

    RENAME = {"category": "Segment", "customers": "Customers", "churned": "Lapsed",
              "churn_rate": "Churn %", "repeat_rate": "Repeat %",
              "avg_lapsed_spend": "Avg lapsed spend $", "reachable": "Targetable",
              "expected_winbacks": "Expected win-backs", "incr_revenue": "Incr. revenue $",
              "promo_cost": "Promo cost $", "net_gain": "Net gain $",
              "real_margin": "Real margin", "store_key": "Store", "brand": "Brand"}
    MONEY_FMT = {"Avg lapsed spend $": "${:,.0f}", "Incr. revenue $": "${:,.0f}",
                 "Promo cost $": "${:,.0f}", "Net gain $": "${:,.0f}",
                 "Real margin": "{:.0%}"}

    # Channel & Day Promo and Promo Calendar used to be nested here; they are
    # now top-level sub-tabs of the Promo Lab (promo_lab_tab.py).
    tab1, tab2, tab3, tab4 = st.tabs(
        ["Churn Map (Categories)", "Store Opportunities", "Brand Promos",
         "Brand Discount ROI"])

    # Declared here, rendered here. Tab ORDER comes from the list above, so
    # this block sitting ahead of `with tab1:` costs nothing and keeps the
    # three original blocks untouched.
    with tab4:
        render_brand_roi(q=q, keys=keys, stores=STORES,
                         heading=None, table_exists=table_exists,
                         accent=ACCENT, series=SERIES)

    with tab1:
        st.markdown('<p class="note"><b>What you are looking at.</b> Each row is a product category across all stores. <b>Churn %</b> is the share of that category customers who have not come back within the lapse window. <b>Real margin</b> comes straight from your sales data, not a guess. <b>Targetable</b> is how many lapsed customers you could actually send an offer to. The greener the Net gain column, the more sense a discount makes there.</p>', unsafe_allow_html=True)
        seg = roi_table(pub_cat, ["category"])
        show = seg[["category", "customers", "churned", "churn_rate", "repeat_rate",
                    "real_margin", "avg_lapsed_spend", "expected_winbacks",
                    "incr_revenue", "promo_cost", "net_gain"]].rename(columns=RENAME)
        st.markdown("**Segments ranked by break-even net gain (at your assumed win-back rate)**")
        st.dataframe(show.style.format(MONEY_FMT)
                     .background_gradient(subset=["Net gain $"], cmap="Greens"),
                     use_container_width=True, hide_index=True)

    with tab2:
        st.markdown('<p class="note"><b>How to use this.</b> The first table picks the single best promo for each store - start there. The dropdown below it shows every category inside one store. The verdict table at the bottom tells you whether a store needs one targeted offer (churn concentrated in a few categories) or a store-wide event like a double-points week (churn spread across nearly everything).</p>', unsafe_allow_html=True)
        store_seg = roi_table(pub_cat, ["store_key", "category"])
        store_seg["store_key"] = store_seg["store_key"].map(STORES).fillna(store_seg["store_key"].astype(str))
        st.markdown("**Each store's single best promo (highest net gain)**")
        if not store_seg.empty:
            idx = store_seg.groupby("store_key")["net_gain"].idxmax()
            best = store_seg.loc[idx][["store_key", "category", "reachable", "churn_rate",
                                       "expected_winbacks", "incr_revenue",
                                       "promo_cost", "net_gain"]].rename(columns=RENAME)
            st.dataframe(best.style.format(MONEY_FMT), use_container_width=True, hide_index=True)

        st.markdown("**Drill into a store**")
        pick = st.selectbox("Store", sorted(store_seg["store_key"].unique()), key="promo_store_pick")
        drill = store_seg[store_seg["store_key"] == pick][
            ["category", "customers", "churned", "churn_rate", "reachable",
             "expected_winbacks", "incr_revenue", "promo_cost", "net_gain"]
        ].rename(columns=RENAME)
        st.dataframe(drill.style.format(MONEY_FMT), use_container_width=True, hide_index=True)

        st.markdown("**Store-wide promo signal**")
        sw = store_seg.groupby("store_key").agg(
            segments=("category", "count"),
            high_churn_segs=("churn_rate", lambda s: (s > 50).sum()),
            total_net=("net_gain", "sum")).reset_index()
        sw["verdict"] = np.where(
            sw["high_churn_segs"] >= sw["segments"] * 0.6,
            "Store-wide event (e.g., double-points week)",
            "Targeted segment discounts")
        st.dataframe(sw.rename(columns={"store_key": "Store", "segments": "Segments",
                                        "high_churn_segs": "High-churn segments",
                                        "total_net": "Total net gain $"})
                     .style.format({"Total net gain $": "${:,.0f}"}),
                     use_container_width=True, hide_index=True)

    with tab3:
        st.markdown('<p class="note"><b>What this means.</b> Brands ranked by the break-even gain from winning back their lapsed buyers (last bought the brand at this store more than N days ago). A <b>positive net gain</b> only means the promo pays for itself if your assumed win-back rate is reached - it is a threshold, not a forecast. A negative one means the discount would cost more than it brings back. Small dollar figures mean interesting but not a priority.</p>', unsafe_allow_html=True)
        st.markdown("**Brands ranked by break-even net gain**")
        if pub_brand.empty:
            st.warning("No brand data in this build.")
        else:
            brand = roi_table(pub_brand, ["brand"])
            show = brand[["brand", "customers", "churn_rate", "repeat_rate", "real_margin",
                          "reachable", "expected_winbacks", "incr_revenue", "promo_cost",
                          "net_gain"]].rename(columns=RENAME)
            st.dataframe(show.style.format(MONEY_FMT)
                         .background_gradient(subset=["Net gain $"], cmap="Greens"),
                         use_container_width=True, hide_index=True)

    positive = roi_table(pub_cat, ["store_key", "category"])
    positive = positive[positive["net_gain"] > 0]
    st.divider()
    st.metric("Store x category segments with positive net gain at your assumptions", f"{len(positive):,}")
    st.caption("Customers are counted once per store x category, so segment totals "
               "are not a head-count and are not added up here.")

    st.download_button("Download full ROI table (CSV)",
                       positive.rename(columns=RENAME).to_csv(index=False),
                       "promo_lab_roi.csv", "text/csv", key="promo_download")


# ===========================================================================
# Brand Takeover tracker
# ===========================================================================

# The takeover calendar. Add a new takeover by copying one of these blocks.
# `patterns` are matched case-insensitively against the brand field, so
# spelling variants ("RYTHM", "Rythm") roll up into one takeover.
TAKEOVERS = [
    {"name": "Rythm (GTI)", "start": "2026-03-01", "end": "2026-03-31",
     "notes": "Full month, GTI-scale",
     "patterns": ["rythm", "rhythm"]},
    {"name": "Select (Curaleaf)", "start": "2026-04-01", "end": "2026-04-15",
     "notes": "420 campaign — first half",
     "patterns": ["select"]},
    {"name": "Dark Heart (Curaleaf)", "start": "2026-04-16", "end": "2026-04-30",
     "notes": "420 campaign — second half",
     "patterns": ["dark heart", "darkheart"]},
    {"name": "Woodstock", "start": "2026-05-01", "end": "2026-05-14",
     "notes": "Staff samples arrived May 11",
     "patterns": ["woodstock"]},
    {"name": "Timeless", "start": "2026-05-14", "end": "2026-06-07",
     "notes": "Installed across all 4 stores May 14",
     "patterns": ["timeless"]},
    {"name": "Ruby Farms", "start": "2026-07-16", "end": "2026-08-17",
     "notes": "4-week SBC, all 4 stores + e-comm",
     "patterns": ["ruby farms", "ruby"]},
    {"name": "Wyld", "start": "2026-09-15", "end": "2026-10-18",
     "notes": "5-week takeover, Wyld brand only (Good Tide excluded)",
     "patterns": ["wyld"]},
    {"name": "Kiva (Camino)", "start": "2026-12-01", "end": "2027-01-03",
     "notes": "Kiva SBC, all 4 stores. Dec 1-15 Camino 3 for $65; Dec 16-Jan 3 B3G1 all Kiva brands",
     "patterns": ["kiva", "camino", "lost farm"]},
]


def _fact_sql(cols: list[str]) -> str | None:
    """Build a fact_line SELECT from whatever columns the local build
    actually carries. Older files have no product or units column, and a
    hard-coded SELECT would fail outright there."""
    have = set(cols)
    if not {"store_key", "txn_ts", "brand", "basket_id",
            "net_sales"}.issubset(have):
        return None
    sel = ["store_key", "txn_ts", "brand", "basket_id", "net_sales"]
    if "gross_margin" in have:
        sel.append("gross_margin")
    for cand in ("units", "quantity", "qty"):
        if cand in have:
            sel.append(f"{cand} AS units")
            break
    for cand in ("product", "product_name", "sku", "item_name"):
        if cand in have:
            sel.append(f"{cand} AS product")
            break
    return f"SELECT {', '.join(sel)} FROM fact_line WHERE brand IS NOT NULL"


@st.cache_data(ttl=CACHE_MINUTES * 60)
def _fact_line() -> pd.DataFrame:
    """Full line detail: published file first, then the local build — the
    same two-step the Promo Lab uses."""
    cols = list(q("SELECT * FROM fact_line LIMIT 0").columns)
    if cols:
        sql = _fact_sql(cols)
        out = q(sql) if sql else pd.DataFrame()
        if not out.empty and "brand" in out.columns:
            out["brand"] = canon_brand(out["brand"])
        return out
    import duckdb
    for cand in [os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "tta.duckdb"),
                 r"C:\Users\User\cerebral\Cerebral\tta.duckdb"]:
        if not os.path.exists(cand):
            continue
        try:
            con = duckdb.connect(cand, read_only=True)
            cols = [r[1] for r in
                    con.execute("PRAGMA table_info('fact_line')").fetchall()]
            sql = _fact_sql(cols)
            out = con.execute(sql).df() if sql else pd.DataFrame()
            con.close()
            if not out.empty:
                if "brand" in out.columns:
                    out["brand"] = canon_brand(out["brand"])
                return out
        except Exception:
            pass
    return pd.DataFrame()


@st.cache_data(ttl=CACHE_MINUTES * 60)
def takeover_daily() -> pd.DataFrame:
    """Day x store x brand sales: day, store_key, brand, net, units, baskets,
    gm (whichever of the last three exist).

    The published dashboard file is weekly by design; day-level numbers come
    from a small dash_brand_day table once the refresh builds it, or from
    fact_line directly when the app runs next to the full local data."""
    d = q("SELECT * FROM dash_brand_day")
    if not d.empty:
        d = d.rename(columns={"date": "day"})
        d["day"] = pd.to_datetime(d["day"], errors="coerce")
        return d.dropna(subset=["day"])

    fl = _fact_line()
    if fl.empty:
        return pd.DataFrame()
    fl["day"] = pd.to_datetime(fl["txn_ts"], errors="coerce").dt.normalize()
    fl = fl.dropna(subset=["day"])
    agg = {"net": ("net_sales", "sum"),
           "baskets": ("basket_id", "nunique")}
    if "units" in fl.columns:
        agg["units"] = ("units", "sum")
    if "gross_margin" in fl.columns:
        agg["gm"] = ("gross_margin", "sum")
    return (fl.groupby(["day", "store_key", "brand"])
              .agg(**agg).reset_index())


def takeover_stats(daily: pd.DataFrame, tk: dict, keys: list[int]) -> dict:
    """Per-day rates for the takeover window and its two baselines.

    Everything is a PER CALENDAR DAY rate. Takeover windows do not align
    with the ISO weeks the rest of the dashboard uses, and a takeover can
    still be in progress — raw totals would mislead in both cases."""
    start = pd.Timestamp(tk["start"])
    end = pd.Timestamp(tk["end"])
    pat = "|".join(re.escape(p) for p in tk["patterns"])

    d = daily[daily.store_key.isin(keys)]
    if d.empty:
        return {}
    last_day = d.day.max()
    b = d[d.brand.fillna("").str.lower().str.contains(pat, na=False)]
    matched = sorted(b.brand.dropna().unique().tolist())

    if last_day < start:
        return {"status": "upcoming", "matched": matched}
    eff_end = min(end, last_day)
    status = "active" if last_day < end else "done"

    def rates(frame, lo, hi, tot):
        n = (hi - lo).days + 1
        if n <= 0:
            return None
        w = frame[(frame.day >= lo) & (frame.day <= hi)]
        t = tot[(tot.day >= lo) & (tot.day <= hi)]
        net = w.net.sum()
        tot_net = t.net.sum()
        return {"days": n, "net": net, "net_pd": net / n,
                "baskets_pd": (w.baskets.sum() / n
                               if "baskets" in w.columns else np.nan),
                "units_pd": (w.units.sum() / n
                             if "units" in w.columns else np.nan),
                "share": net / tot_net * 100 if tot_net > 0 else np.nan,
                "gm_pct": (w.gm.sum() / net * 100
                           if ("gm" in w.columns and net > 0) else np.nan)}

    during = rates(b, start, eff_end, d)
    prior = rates(b, start - pd.Timedelta(days=28),
                  start - pd.Timedelta(days=1), d)

    # Rest-of-period baseline: the brand's average day from its FIRST SALE
    # (not from the first loaded day, when most of these brands did not exist
    # on the menu), leaving out every takeover window for the same brand.
    sold = b[b.net > 0]
    first_sale = sold.day.min() if len(sold) else None
    if first_sale is None or pd.isna(first_sale):
        first_sale = last_day
    own = [t for t in TAKEOVERS if set(t["patterns"]) & set(tk["patterns"])]
    all_days = pd.date_range(first_sale, last_day, freq="D")
    in_win = np.zeros(len(all_days), dtype=bool)
    for t in own:
        in_win |= ((all_days >= pd.Timestamp(t["start"]))
                   & (all_days <= pd.Timestamp(t["end"])))
    n_out = int((~in_win).sum())

    def _outside(frame):
        f = frame[frame.day >= first_sale]
        for t in own:
            f = f[(f.day < pd.Timestamp(t["start"]))
                  | (f.day > pd.Timestamp(t["end"]))]
        return f

    b_out = _outside(b)
    tot_out = _outside(d).net.sum()
    net_out = b_out.net.sum()
    nd = n_out if n_out > 0 else np.nan
    period = {"days": n_out, "net": net_out, "net_pd": net_out / nd,
              "since": first_sale,
              "baskets_pd": (b_out.baskets.sum() / nd
                             if "baskets" in b_out.columns else np.nan),
              "units_pd": (b_out.units.sum() / nd
                           if "units" in b_out.columns else np.nan),
              "share": net_out / tot_out * 100 if tot_out > 0 else np.nan,
              "gm_pct": (b_out.gm.sum() / net_out * 100
                         if ("gm" in b_out.columns
                             and net_out > 0) else np.nan)}

    return {"status": status, "matched": matched, "start": start,
            "end": end, "eff_end": eff_end, "last_day": last_day,
            "during": during, "prior": prior, "period": period,
            "planned_days": (end - start).days + 1}


def _lift(now, base):
    if base and base > 0:
        return (now / base - 1) * 100
    return np.nan


def render_takeovers():
    ui.section("Brand takeovers")
    st.markdown(
        '<div class="howto"><b>How to read this.</b> Each takeover window is '
        'measured <b>per day</b> and compared against two baselines, side by '
        'side: the <b>4 weeks before</b> the takeover, and the brand\'s '
        'average day <b>since its first sale</b>, leaving out its own takeover windows. Per-day rates '
        'keep a half-month takeover (Select, Dark Heart) comparable with a '
        'full-month one (Rythm), and they keep a takeover that is still '
        'running honest.<br><br>'
        '<b>Share of store</b> is the brand\'s slice of total store sales — '
        'the number that tells you whether the takeover moved the brand or '
        'whether the whole store simply had a good month. A takeover that '
        'lifts the brand\'s sales but not its share mostly rode the '
        'tide.</div>', unsafe_allow_html=True)

    # ---- campaign goal thermometers (config/takeover_goals.json) ----------
    from takeover_thermo import render_thermometers as _render_thermo
    if _render_thermo(takeover_daily(), TAKEOVERS, keys, STORES):
        st.divider()

    # ---- promos running now (any programme), from the dash_promo_* tables --
    from takeover_promos import render_current_promos as _render_current_promos
    _render_current_promos(q=q, keys=keys, stores=STORES, table_exists=table_exists,
                           accent=ACCENT, warn=WARN, bad=BAD, series=SERIES)
    st.divider()

    daily = takeover_daily()
    if daily.empty:
        ui.empty(
            "This tab reads day-level brand sales. On your own computer it "
            "uses the full local data file automatically. Online it fills in "
            "after the next data refresh — the refresh now publishes the "
            "small daily table (`dash_brand_day`) it reads.")
        return

    for col in ("units", "baskets", "gm"):
        if col not in daily.columns:
            daily[col] = np.nan

    # ---- scorecard across all takeovers -----------------------------------
    rows = []
    details = {}
    for tk in TAKEOVERS:
        s = takeover_stats(daily, tk, keys)
        details[tk["name"]] = s
        # %-d is Unix-only; building the day number by hand works everywhere.
        _s, _e = pd.Timestamp(tk["start"]), pd.Timestamp(tk["end"])
        win = f"{_s:%b} {_s.day} – {_e:%b} {_e.day}"
        if not s or s.get("status") == "upcoming":
            rows.append({"Takeover": tk["name"], "Window": win,
                         "Status": "Upcoming", "Net/day": np.nan,
                         "vs prior 4 wks %": np.nan,
                         "vs period avg %": np.nan,
                         "Baseline since": "",
                         "Share during %": np.nan,
                         "Share prior %": np.nan,
                         "Baskets/day": np.nan})
            continue
        du, pr, pe = s["during"], s["prior"], s["period"]
        rows.append({
            "Takeover": tk["name"], "Window": win,
            "Status": ("In progress — day "
                       f"{du['days']} of {s['planned_days']}"
                       if s["status"] == "active" else "Complete"),
            "Net/day": du["net_pd"],
            "vs prior 4 wks %": _lift(du["net_pd"],
                                      pr["net_pd"] if pr else np.nan),
            "vs period avg %": _lift(du["net_pd"], pe["net_pd"]),
            "Baseline since": f"{pe['since']:%Y-%m-%d}",
            "Share during %": du["share"],
            "Share prior %": pr["share"] if pr else np.nan,
            "Baskets/day": du["baskets_pd"],
        })
    score = pd.DataFrame(rows)

    st.markdown("##### Takeover scorecard")
    st.markdown('<p class="note">Every window, ranked side by side. The two '
                '<b>vs</b> columns are the lift in sales per day against each '
                'baseline. <b>vs period avg</b> is the brand\'s average day '
                'since its first sale (date in the <b>Baseline since</b> '
                'column), excluding its takeover windows.</p>',
                unsafe_allow_html=True)
    # heat_table with no shading: same formats, but a blank prints as a dash
    # instead of the word "None" (an upcoming takeover has no numbers yet).
    _score_sty = heat.heat_table(score, {}, {
            "Net/day": "${:,.0f}", "vs prior 4 wks %": "{:+.0f}%",
            "vs period avg %": "{:+.0f}%", "Share during %": "{:.1f}%",
            "Share prior %": "{:.1f}%", "Baskets/day": "{:,.1f}"})
    st.dataframe(_score_sty, column_config=heat.blank_config(_score_sty),
                 use_container_width=True, hide_index=True)
    st.download_button("Download scorecard (CSV)", score.to_csv(index=False),
                       "takeover_scorecard.csv", "text/csv", key="tk_dl")

    @st.fragment
    def _frag_takeover_detail():
        # ---- detail view -------------------------------------------------------
        st.divider()
        pick = st.selectbox("Takeover to inspect",
                            [t["name"] for t in TAKEOVERS], key="tk_pick")
        tk = next(t for t in TAKEOVERS if t["name"] == pick)
        s = details[pick]

        st.caption(f"**{pick}** · {tk['start']} → {tk['end']} · {tk['notes']}")
        if s.get("matched"):
            st.caption("Matched brand names in the data: "
                       + ", ".join(s["matched"]))

        if not s or s.get("status") == "upcoming":
            ui.empty("This takeover has not started yet in the loaded data.")
            return
        du, pr, pe = s["during"], s["prior"], s["period"]
        if du["net"] <= 0:
            st.warning("No sales for this brand inside the takeover window. "
                       "Check the matched brand names above against the menu.")
            return

        if s["status"] == "active":
            st.markdown(
                f'<div class="alert a-warn">This takeover is <b>still running</b> '
                f'— day <b>{du["days"]} of {s["planned_days"]}</b>. Figures are '
                f'per day, so they are comparable, but the story is not '
                f'finished.</div>', unsafe_allow_html=True)

        ui.kpi_row([
            ui.kpi("Net sales / day", f"${du['net_pd']:,.0f}",
                   (f"{_lift(du['net_pd'], pr['net_pd']):+.0f}% vs prior 4 wks"
                    if pr and pr["net_pd"] > 0 else None)),
            ui.kpi("Share of store", f"{du['share']:.1f}%",
                   (f"{du['share'] - pr['share']:+.1f} pts vs prior"
                    if pr and pd.notna(pr["share"]) else None)),
            ui.kpi("Baskets w/ brand / day", f"{du['baskets_pd']:,.1f}",
                   (f"{_lift(du['baskets_pd'], pr['baskets_pd']):+.0f}%"
                    if pr and pr["baskets_pd"] > 0 else None),
                   delta_note="vs prior 4 wks")
            if pd.notna(du["baskets_pd"]) else None,
            ui.kpi("Units / day", f"{du['units_pd']:,.1f}",
                   (f"{_lift(du['units_pd'], pr['units_pd']):+.0f}%"
                    if pr and pr["units_pd"] > 0 else None),
                   delta_note="vs prior 4 wks")
            if pd.notna(du["units_pd"]) else None,
        ])

        # --- the two baselines, side by side ------------------------------------
        st.markdown("##### During the takeover vs both baselines")
        base_rows = []
        for label, r in (("During takeover", du),
                         ("Prior 4 weeks", pr),
                         (f"Since first sale, excl. takeovers ({pe['since']:%Y-%m-%d})", pe)):
            if not r:
                continue
            base_rows.append({
                "Period": label, "Days": r["days"],
                "Net/day": r["net_pd"], "Units/day": r["units_pd"],
                "Baskets/day": r["baskets_pd"], "Share of store %": r["share"],
                "Margin %": r["gm_pct"]})
        _base_sty = heat.heat_table(pd.DataFrame(base_rows), {}, {
                "Net/day": "${:,.0f}", "Units/day": "{:,.1f}",
                "Baskets/day": "{:,.1f}", "Share of store %": "{:.1f}%",
                "Margin %": "{:.0f}%"})
        st.dataframe(_base_sty, column_config=heat.blank_config(_base_sty),
                     use_container_width=True, hide_index=True)
        st.caption(f"Baseline: the brand's average day since first sale on "
                   f"{pe['since']:%Y-%m-%d} ({pe['days']} days), excluding its "
                   f"takeover windows.")

        # --- per-store breakdown -------------------------------------------------
        st.markdown("##### Store by store")
        st.markdown('<p class="note">Where the takeover landed. A brand that only '
                    'moved in one store tells you where its audience actually '
                    'shops — useful when negotiating the next takeover.</p>',
                    unsafe_allow_html=True)
        st_rows = []
        for k in keys:
            ds = takeover_stats(daily, tk, [k])
            if not ds or not ds.get("during") or ds["during"]["net"] <= 0:
                continue
            d_s, p_s = ds["during"], ds["prior"]
            st_rows.append({
                "Store": STORES.get(k, str(k)),
                "Net/day": d_s["net_pd"],
                "vs prior 4 wks %": _lift(d_s["net_pd"],
                                          p_s["net_pd"] if p_s else np.nan),
                "Share during %": d_s["share"],
                "Share prior %": p_s["share"] if p_s else np.nan,
                "Baskets/day": d_s["baskets_pd"]})
        if st_rows:
            _st_sty = heat.heat_table(pd.DataFrame(st_rows), {}, {
                    "Net/day": "${:,.0f}", "vs prior 4 wks %": "{:+.0f}%",
                    "Share during %": "{:.1f}%", "Share prior %": "{:.1f}%",
                    "Baskets/day": "{:,.1f}"})
            st.dataframe(_st_sty, column_config=heat.blank_config(_st_sty),
                         use_container_width=True, hide_index=True)
        else:
            ui.empty("No per-store data for this takeover and store selection.")

        # --- daily chart with the window shaded ----------------------------------
        st.markdown("##### Daily sales, takeover window shaded")
        pat = "|".join(re.escape(p) for p in tk["patterns"])
        b_all = daily[daily.store_key.isin(keys)
                      & daily.brand.fillna("").str.lower().str.contains(pat,
                                                                        na=False)]
        ts = (b_all.groupby("day").net.sum().reset_index().sort_values("day"))
        fig = px.bar(ts, x="day", y="net",
                     color_discrete_sequence=[ACCENT_SOFT],
                     labels={"day": "", "net": "Net sales $ / day"})
        fig.add_vrect(x0=s["start"], x1=s["eff_end"], fillcolor=ACCENT,
                      opacity=0.15, line_width=0,
                      annotation_text="takeover", annotation_position="top left")
        if pr and pr["net_pd"] > 0:
            fig.add_hline(y=pr["net_pd"], line_dash="dot", line_color="#888",
                          annotation_text="prior 4 wks / day",
                          annotation_position="bottom right")
        if pe["net_pd"] > 0:
            fig.add_hline(y=pe["net_pd"], line_dash="dash", line_color=ACCENT,
                          annotation_text="since first sale / day",
                          annotation_position="top right")
        fig.update_layout(showlegend=False)
        fig.update_yaxes(tickformat="$~s")
        charts.show(fig, key="tk_chart", kind="bar", margin=dict(l=0, r=0, t=20, b=0))

        # --- the offers that ran inside this takeover (promos.py + dash_promo_*) -
        st.divider()
        from takeover_promos import render_takeover_offers as _render_takeover_offers
        _render_takeover_offers(q=q, keys=keys, stores=STORES, tk=tk,
                                table_exists=table_exists, accent=ACCENT,
                                warn=WARN, bad=BAD, series=SERIES)

        # --- top products during the window (local detail only) ------------------
        fl = _fact_line()
        if not fl.empty and "product" in fl.columns:
            fl["day"] = pd.to_datetime(fl["txn_ts"], errors="coerce").dt.normalize()
            win = fl[(fl.day >= s["start"]) & (fl.day <= s["eff_end"])
                     & fl.store_key.isin(keys)
                     & fl.brand.fillna("").str.lower().str.contains(pat, na=False)]
            if not win.empty:
                top = (win.groupby("product")
                          .agg(net=("net_sales", "sum"),
                               baskets=("basket_id", "nunique"))
                          .reset_index()
                          .sort_values("net", ascending=False).head(12))
                st.markdown("##### What sold during the takeover")
                st.dataframe(pd.DataFrame({
                    "Product": top["product"],
                    "Net $": top.net.round(0),
                    "Baskets": top.baskets,
                }), use_container_width=True, hide_index=True, column_config={
                    "Net $": st.column_config.NumberColumn(format="$%d"),
                    "Baskets": st.column_config.NumberColumn(format="%d"),
                })

        # --- GWP / redemptions for the brand -------------------------------------
        like = "(" + " OR ".join(
            "LOWER(brand) LIKE '%" + p.replace("'", "''") + "%'"
            for p in tk["patterns"]) + ")"
        inwin = pd.DataFrame()
        has_inwin = False
        # Window-scoped only. dash_offer_performance carries no dates, so the
        # whole-period view it powered has moved to the Discounting tab, where a
        # 58-week baseline is the expected frame. A takeover page shows only
        # numbers scoped to the takeover.
        if table_exists("dash_redemption_day"):
            inwin = q(f"""
            SELECT SUM(redemptions) AS redemptions,
                   SUM(redeem_value) AS spend
            FROM dash_redemption_day
            WHERE {like} {af}
              AND day BETWEEN '{tk["start"]}'
                          AND '{s["eff_end"]:%Y-%m-%d}'
        """)
            has_inwin = (not inwin.empty
                         and pd.notna(inwin.redemptions.iloc[0])
                         and inwin.redemptions.iloc[0] > 0)
            if has_inwin:
                st.divider()
                st.markdown("##### Discount-attached sales in the window")
                st.markdown('<p class="note">Sales lines for this brand that had '
                            'a discount or promotion applied <b>during the '
                            'takeover window</b>. These are paid baskets — worth '
                            'checking against the sell-through above, since '
                            'discounting can flatter a takeover. Free GWP units '
                            'are counted separately below. Whole-period offer '
                            'analysis lives on the Discounting tab.</p>',
                            unsafe_allow_html=True)
                ui.kpi_row([
                    ui.kpi("Discounted units",
                           f"{int(inwin.redemptions.iloc[0]):,}"),
                    ui.kpi("Net sales", f"${inwin.spend.iloc[0]:,.0f}"),
                    ui.kpi("Avg unit price",
                           f"${inwin.spend.iloc[0] / max(inwin.redemptions.iloc[0], 1):,.2f}"),
                ])

        # --- GWP reconciliation: received vs processed ---------------------------
        if table_exists("dash_gwp_receipt"):
            # Promo stock usually lands a few days BEFORE the takeover opens.
            # Count receipts from 14 days ahead of launch, or a brand whose
            # delivery arrived early shows units out the door against zero
            # received.
            rec_from = (pd.Timestamp(tk["start"]) - pd.Timedelta(days=14)).date()
            rec = q(f"""
            SELECT product, product_sku,
                   SUM(units_received) AS received
            FROM dash_gwp_receipt
            WHERE {like} {af}
              AND day BETWEEN '{rec_from}' AND '{s["eff_end"]:%Y-%m-%d}'
            GROUP BY 1,2 ORDER BY received DESC
        """)
            if not rec.empty and rec.received.sum() > 0:
                st.divider()
                st.markdown("##### GWP reconciliation — in the door vs out of it")
                st.markdown(
                    '<div class="howto"><b>How to read this.</b> The big tile is '
                    '<b>GWP so far</b>: every gift unit that left the shop during '
                    'the promotion, and it moves with each refresh. <b>Received</b> '
                    'is the GWP stock that arrived for the window, from the '
                    'inventory receipt reports — deliveries often land a few days '
                    'before launch, so the two weeks ahead of the window count '
                    'too. <b>On the GWP SKU</b> is units '
                    'rung properly on the promo\'s own "(GWP)" item. '
                    '<b>Mis-rung</b> is the discrepancy you asked about: sale '
                    'lines where staff keyed the <b>SKU number</b> instead of '
                    'the product — spotted because the line\'s "product" is a '
                    'bare number, and identified by matching that number back '
                    'to the receipt SKU. <b>Still out there</b> is stock on the '
                    'shelf — or units to chase down.</div>',
                    unsafe_allow_html=True)

                skus = ",".join("'" + str(x).replace("'", "''") + "'"
                                for x in rec.product_sku.unique())
                sus = q(f"""
                SELECT product AS sku, SUM(units) AS misrung,
                       COUNT(*) AS lines, SUM(net) AS net
                FROM dash_suspect_lines
                WHERE product IN ({skus}) {af}
                  AND day BETWEEN '{tk["start"]}' AND '{s["eff_end"]:%Y-%m-%d}'
                GROUP BY 1
            """) if table_exists("dash_suspect_lines") else pd.DataFrame()

                merged = rec.merge(
                    sus.rename(columns={"sku": "product_sku"}),
                    on="product_sku", how="left")
                for c in ("misrung", "lines", "net"):
                    if c not in merged:
                        merged[c] = 0
                merged[["misrung", "lines", "net"]] = \
                    merged[["misrung", "lines", "net"]].fillna(0)

                # Offer-attached sales lines for the brand in the window. This is
                # NOT a GWP unit count — it counts paid lines that carried any
                # promotion — so it is shown as context only and never used as
                # the out-the-door basis below.
                offer_lines = (float(inwin.redemptions.iloc[0])
                               if has_inwin else np.nan)

                # Properly-rung GWP: units sold on the promo's own "(GWP)" SKU,
                # published per product per day as dash_gwp_day. Preferred over
                # the brand-level loyalty count because it is per SKU and moves
                # daily while the promotion runs.
                rung = pd.DataFrame()
                if table_exists("dash_gwp_day"):
                    rung = q(f"""
                    SELECT product, SUM(units) AS rung
                    FROM dash_gwp_day
                    WHERE {like} {af}
                      AND day BETWEEN '{tk["start"]}'
                                  AND '{s["eff_end"]:%Y-%m-%d}'
                    GROUP BY 1
                """)
                has_rung = not rung.empty
                if has_rung:
                    merged = merged.merge(rung, on="product", how="left")
                if "rung" not in merged:
                    merged["rung"] = 0.0
                merged["rung"] = merged["rung"].fillna(0)
                rung_tot = float(merged.rung.sum())

                # The headline: how many GWP units left the shop during the
                # window, by whatever route — rung on the GWP SKU (preferred) or
                # loyalty redemptions (fallback) — plus mis-rung lines.
                # Only units rung on the promo's own "(GWP)" SKU count as a gift
                # leaving the shop. The brand-level offer count was previously
                # used as a fallback here, which conflated promo-attached paid
                # sales with free goods and could put out-the-door in the
                # thousands against a 100-unit drop.
                basis = rung_tot if has_rung else 0
                out_door = merged.misrung.sum() + basis
                received_tot = rec.received.sum()

                # Attach rate: GWP issued per paid brand unit in the window —
                # the number to watch if the offer is "GWP with any purchase".
                attach = np.nan
                du = s.get("during") or {}
                _upd = du.get("units_pd")
                if has_rung and _upd is not None and pd.notna(_upd):
                    paid = _upd * du.get("days", 0) - rung_tot
                    if paid > 0:
                        attach = out_door / paid * 100

                # --- hero tile: GWP so far ------------------------------------
                _ee = s["eff_end"]
                pct_stock = out_door / received_tot if received_tot > 0 else 0
                sub = (f"{pct_stock:.0%} of the stock is out the door"
                       + (f" · attach rate {attach:.1f}% of paid "
                          f"{tk['name']} units" if pd.notna(attach) else "")
                       + f" · data through {_ee:%b} {_ee.day}"
                         " · updates with every refresh")
                st.markdown(
                    '<div style="background:var(--tint);border:1px solid '
                    'var(--rule);border-left:4px solid var(--accent);'
                    'border-radius:10px;padding:1rem 1.3rem;'
                    'margin:.5rem 0 1rem 0;">'
                    '<div style="font-size:.76rem;text-transform:uppercase;'
                    'letter-spacing:.09em;color:var(--muted);">GWP so far — '
                    + tk["name"] + '</div>'
                    '<div style="font-size:2.5rem;font-weight:700;'
                    'color:var(--ink);line-height:1.15;">'
                    f"{int(out_door):,}"
                    '<span style="font-size:1.05rem;font-weight:400;'
                    'color:var(--muted);"> of '
                    f"{int(received_tot):,} received</span></div>"
                    f'<div style="font-size:.85rem;color:var(--body);">'
                    f'{sub}</div></div>', unsafe_allow_html=True)

                # Which method moved the GWP: channel split of the properly-rung
                # units (In-Store register / Non-Stop / Delivery).
                if has_col("dash_gwp_day", "channel"):
                    gwp_ch = q(f"""
                    SELECT channel, SUM(units) AS units
                    FROM dash_gwp_day
                    WHERE {like} {af}
                      AND day BETWEEN '{tk["start"]}'
                                  AND '{s["eff_end"]:%Y-%m-%d}'
                    GROUP BY 1 ORDER BY units DESC
                """)
                    if not gwp_ch.empty and gwp_ch.units.sum() > 0:
                        bits = " · ".join(
                            f"**{r.channel}** {int(r.units):,}"
                            for r in gwp_ch.itertuples())
                        st.markdown("GWP by method: " + bits +
                                    "  \n*(properly-rung units only — mis-rung "
                                    "lines are counted in the tile above)*")

                remaining = received_tot - out_door
                ui.kpi_row([
                    ui.kpi("GWP out the door", f"{int(out_door):,}",
                           help="Every GWP unit that left during the window, "
                                "by any route."),
                    ui.kpi("Received", f"{int(received_tot):,}"),
                    ui.kpi("On the GWP SKU", f"{int(rung_tot):,}",
                           help="Units rung on the promo's own '(GWP)' "
                                "item \u2014 per SKU, inside the window.")
                    if has_rung else
                    ui.kpi("On the GWP SKU", "\u2014",
                           help="Per-SKU GWP sales (dash_gwp_day) are not "
                                "published yet, so only mis-rung lines are "
                                "counted above. Out-the-door will read low "
                                "until the next refresh."),
                    ui.kpi("Mis-rung", f"{int(merged.misrung.sum()):,}",
                           help="Sale lines keyed as a bare SKU number, matched "
                                "to these GWP receipts."),
                    ui.kpi("Still out there", f"{int(remaining):,}",
                           help="Received minus out-the-door. Includes stock "
                                "still on the shelf \u2014 check the back of house "
                                "before chasing a gap."),
                ])

                tbl = pd.DataFrame({
                    "GWP item": merged["product"],
                    "SKU": merged["product_sku"],
                    "Received": merged.received.round(0),
                    "Mis-rung": merged.misrung.round(0),
                    "Mis-ring value $": merged.net.round(0),
                })
                cfg = {
                    "Received": st.column_config.NumberColumn(format="%d"),
                    "Mis-rung": st.column_config.NumberColumn(format="%d"),
                    "Mis-ring value $": st.column_config.NumberColumn(format="$%d"),
                }
                if has_rung:
                    tbl.insert(3, "On GWP SKU", merged.rung.round(0))
                    tbl["% of stock"] = (
                        (merged.rung + merged.misrung)
                        / merged.received.replace(0, np.nan) * 100).round(0)
                    cfg["On GWP SKU"] = st.column_config.NumberColumn(format="%d")
                    cfg["% of stock"] = st.column_config.NumberColumn(format="%d%%")
                st.dataframe(tbl, use_container_width=True, hide_index=True,
                             column_config=cfg)
                if merged.misrung.sum() > 0:
                    st.markdown(
                        '<div class="alert a-warn"><b>Mis-rung GWP found.</b> '
                        'The lines above were keyed by SKU number rather than '
                        'processed as gift-with-purchase. They count as ordinary '
                        'sales in the till, which understates the GWP programme '
                        'and muddies the brand\'s real margin.</div>',
                        unsafe_allow_html=True)
    _frag_takeover_detail()


def section_promo_lab():
    from promo_lab_tab import render_promo_lab as _render_promo_lab_tab
    _render_promo_lab_tab(q=q, keys=keys, stores=STORES, heading=heading,
                          table_exists=table_exists, accent=ACCENT, series=SERIES,
                          warn=WARN, bad=BAD, takeovers=TAKEOVERS,
                          partial_week=PARTIAL_WEEK, legacy=render_winback_model)

import numpy as np

# ===========================================================================
# Visual Merchandising tab
# ===========================================================================
# Paste this block into cerebral_public.py next to the Takeover tracker, add
# "Visual Merch" to the st.tabs() list (t_vm), and mount it with:
#
#     with t_vm:
#         render_vm()
#
# It uses the module globals the other tabs use: q(), STORES, keys, keep, WIN.
# Data comes from dash_vm_* tables built by publish_vm.py; every section
# degrades to an info box if the tables are not in the loaded file yet.

TIERS = ["Top", "Middle", "Bottom"]
VM_MIN_WEEKS = 3                                  # per brand-store, each bucket


def _vm_where() -> str:
    """Store + week filter matching the sidebar, in SQL."""
    wk = ",".join(f"({y},{w})" for y, w in sorted(keep))
    cond = f"(iso_year, iso_week) IN ({wk})"
    if len(keys) != len(STORES):
        cond += f" AND store_key IN ({','.join(map(str, keys))})"
    return cond


VM_COMPARED_TO = ("Compared to: the same brand's weeks with no recorded floor-set "
                  "placement, in the same store. Not the store average, not the prior period.")


def _vm_pairs(treated: pd.DataFrame, baseline: pd.DataFrame,
              min_t: int = VM_MIN_WEEKS, min_b: int = VM_MIN_WEEKS) -> pd.DataFrame:
    """One row per brand-store with enough weeks in both buckets:
    median net while treated, median net in baseline, and the ratio."""
    if treated.empty or baseline.empty:
        return pd.DataFrame(columns=["median_t", "size_t", "median_b", "size_b", "ratio"])
    t = treated.groupby(["brand", "store_key"]).net.agg(["median", "size"])
    b = baseline.groupby(["brand", "store_key"]).net.agg(["median", "size"])
    j = t.join(b, lsuffix="_t", rsuffix="_b", how="inner")
    j = j[(j.size_t >= min_t) & (j.size_b >= min_b) & (j.median_b > 0)].copy()
    j["ratio"] = j.median_t / j.median_b
    return j


def _vm_lift(treated: pd.DataFrame, baseline: pd.DataFrame):
    """Median over brand-stores of (median net treated / median net baseline) - 1."""
    j = _vm_pairs(treated, baseline)
    if j.empty:
        return None, 0
    return float(j.ratio.median() - 1), len(j)


def _vm_lift_table(bw: pd.DataFrame, col: str, order: list[str],
                   population: pd.Index | None = None) -> pd.DataFrame:
    """Lift by `col`. If `population` (a brand-store index) is given, every row is
    computed on those brand-stores only, so rows and headline agree on who is
    being measured; the per-row week threshold then drops to 2."""
    base = bw[bw.placement_state == "none"]
    rows = []
    for v in order:
        sub = bw[bw[col] == v]
        if sub.empty:
            continue
        if population is not None:
            sub = sub.set_index(["brand", "store_key"]).loc[
                sub.set_index(["brand", "store_key"]).index.intersection(population)].reset_index()
            j = _vm_pairs(sub, base, min_t=2)
        else:
            j = _vm_pairs(sub, base)
        rows.append({col: v,
                     "Brand-weeks": len(sub),
                     "Brand-stores": len(j),
                     "Net/wk placed": j.median_t.median() if len(j) else np.nan,
                     "Net/wk baseline": j.median_b.median() if len(j) else np.nan,
                     "Lift": (j.ratio.median() - 1) if len(j) else np.nan})
    return pd.DataFrame(rows)


def _vm_tier_pairs(bw: pd.DataFrame, min_weeks: int = 2) -> pd.DataFrame:
    """Shelf-to-shelf: brand-stores that spent >= min_weeks on each of two tiers,
    compared against themselves. Answers 'is Top better than Middle?' directly."""
    placed = bw[bw.best_tier.notna()]
    g = placed.groupby(["brand", "store_key", "best_tier"]).net.agg(["median", "size"])
    g = g[g["size"] >= min_weeks]["median"].unstack("best_tier")
    rows = []
    for hi, lo in (("Top", "Middle"), ("Top", "Bottom"), ("Middle", "Bottom")):
        if hi not in g or lo not in g:
            continue
        p = g[[hi, lo]].dropna()
        p = p[p[lo] > 0]
        if p.empty:
            continue
        rows.append({"Comparison": f"{hi} vs {lo}",
                     "Brand-stores": len(p),
                     f"Net/wk on higher tier": p[hi].median(),
                     f"Net/wk on lower tier": p[lo].median(),
                     "Higher tier vs lower": (p[hi] / p[lo]).median() - 1,
                     "Share doing better on higher": (p[hi] > p[lo]).mean()})
    return pd.DataFrame(rows)


_LIFT_FMT = {"Net/wk placed": "${:,.0f}", "Net/wk baseline": "${:,.0f}", "Lift": "{:+.0%}",
             "Net/wk on higher tier": "${:,.0f}", "Net/wk on lower tier": "${:,.0f}",
             "Higher tier vs lower": "{:+.0%}", "Share doing better on higher": "{:.0%}"}


def render_vm():
    ui.section("Visual merchandising")
    st.markdown(
        '<div class="howto"><b>How to read this.</b> Each brand-store-week is '
        'tagged with where the brand sat on the floor that week, from the '
        'floor-set workbook. <b>Lift</b> compares a brand against itself in the '
        'same store: its median weekly net while on a shelf, divided by its '
        'median weekly net in weeks with no recorded placement. Brands that are '
        'on shelf every week have no baseline and drop out of the lift figures '
        '(they still appear in the tables). Weeks inside a Brand Takeover are '
        'kept out of the generic lift figures — a Takeover is kiosk featuring '
        'plus whatever the floor set gave the brand that week, not a store-wide '
        'display — and get their own cross-reference section below.</div>',
        unsafe_allow_html=True)

    cond = _vm_where()
    bw = q(f"SELECT * FROM dash_vm_brand_week WHERE {cond}")
    if bw.empty:
        ui.empty("No floor-set data in the loaded file for this window. "
                "Run vm_ingest.py then publish_vm.py, or widen the week slider.")
        return
    n_tk = int(bw.in_takeover.sum())
    bw = bw[~bw.in_takeover.astype(bool)]

    # ---- headline ---------------------------------------------------------
    placed = bw[bw.shelf_slots > 0]
    base = bw[bw.placement_state == "none"]
    pairs = _vm_pairs(placed, base)          # the one population every lift uses
    population = pairs.index
    shelf_lift = (pairs.ratio.median() - 1) if len(pairs) else None
    ui.kpi_row([
        ui.kpi("Brand-weeks on shelf", f"{len(placed):,}"),
        ui.kpi("Net from placed brands", f"{placed.net.sum() / max(bw.net.sum(), 1):.0%}",
               help="Share of all brand net in the window earned by brands on a "
                    "recorded shelf position that week"),
        ui.kpi("Shelf lift vs no placement",
               "\u2014" if shelf_lift is None else f"{shelf_lift:+.0%}",
               help=(f"{len(pairs)} brand-stores with \u2265{VM_MIN_WEEKS} placed weeks and "
                     f"\u2265{VM_MIN_WEEKS} unplaced weeks. Median net/wk placed "
                     f"${pairs.median_t.median():,.0f} vs ${pairs.median_b.median():,.0f} "
                     f"unplaced.") if len(pairs) else None),
        ui.kpi("Takeover brand-weeks set aside", f"{n_tk:,}",
               help="Brand-store-weeks inside a Takeover window, excluded from the "
                    "figures above; see the Takeover cross-reference below"),
    ])
    st.markdown(f'<p class="note">{VM_COMPARED_TO} Every lift table below is computed '
                f'on the same {len(pairs)} brand-stores as the headline, so the rows are '
                f'slices of one population rather than separate samples. Lift is a median '
                f'of per-brand ratios, so rows do not add up to the headline the way a '
                f'total would.</p>', unsafe_allow_html=True)

    # ---- by tier / spotlight ---------------------------------------------
    left, right = st.columns(2)
    with left:
        st.markdown("##### Lift by shelf tier")
        t = _vm_lift_table(bw, "best_tier", TIERS, population)
        st.dataframe(t.style.format(_LIFT_FMT, na_rep="—"),
                     use_container_width=True, hide_index=True)
        st.markdown('<p class="note">Tier = the highest shelf the brand held that week '
                    'in that store. Net/wk columns are the median brand-store\'s weekly '
                    'net, placed vs unplaced — read the $ before the %.</p>',
                    unsafe_allow_html=True)
    with right:
        st.markdown("##### Spotlight vs regular shelf")
        bw["kind"] = np.where(bw.spotlight_slots > 0, "spotlight",
                              np.where(bw.shelf_slots > 0, "regular shelf", "none"))
        t = _vm_lift_table(bw, "kind", ["regular shelf", "spotlight"], population)
        st.dataframe(t.style.format(_LIFT_FMT, na_rep="—"),
                     use_container_width=True, hide_index=True)
        st.markdown('<p class="note">"spotlight" = at least one slot that week in a '
                    'themed/spotlight fixture (TTA Spotlight, Loyalty, Roots of '
                    'Cannabis, Future of Flower, brand spotlights). Same comparison: '
                    'the brand\'s own unplaced weeks.</p>',
                    unsafe_allow_html=True)

    # ---- shelf to shelf ---------------------------------------------------
    st.markdown("##### Shelf to shelf — same brand, different tier")
    tp = _vm_tier_pairs(bw)
    if tp.empty:
        ui.empty("No brand-store spent 2+ weeks on two different tiers in this window.")
    else:
        st.dataframe(tp.style.format(_LIFT_FMT, na_rep="—"),
                     use_container_width=True, hide_index=True)
        st.markdown('<p class="note">Compared to: the same brand-store\'s own weeks on '
                    'the lower tier (not unplaced weeks). Only brand-stores with 2+ '
                    'weeks on each of the two tiers count, so this is the direct answer '
                    'to "does moving up a shelf help?" — the last column is how often '
                    'it did.</p>', unsafe_allow_html=True)

    # ---- by bay type ------------------------------------------------------
    st.markdown("##### Where placements earn the most")
    pw = q(f"""SELECT store_key, iso_year, iso_week, pos_brand AS brand, bay_type,
                      shelf_tier, net
               FROM dash_vm_placement_week
               WHERE pos_brand IS NOT NULL AND {cond}""")
    if not pw.empty:
        bay = (pw.groupby(["bay_type", "shelf_tier"])
                 .agg(**{"Brand-weeks": ("brand", "size"), "Brands": ("brand", "nunique"),
                         "Median net / wk": ("net", "median")})
                 .reset_index())
        bay["shelf_tier"] = pd.Categorical(bay.shelf_tier, TIERS, ordered=True)
        bay = bay.sort_values(["bay_type", "shelf_tier"])
        st.dataframe(bay.style.format({"Median net / wk": "${:,.0f}"}, na_rep="—"),
                     use_container_width=True, hide_index=True)
        st.markdown('<p class="note">Raw medians, not lift — a Flower bay earns more '
                    'than a Wellness bay because flower sells more, not because the '
                    'fixture works better. Use it to compare tiers <i>within</i> a bay '
                    'type.</p>', unsafe_allow_html=True)

    # ---- movers -----------------------------------------------------------
    st.markdown("##### Biggest movers")
    st.markdown('<p class="note">Brand-stores whose placement changed from one week to '
                'the next, ranked by the change in weekly net. Direction of the '
                'move is in <b>from → to</b>.</p>', unsafe_allow_html=True)
    d = bw.sort_values(["brand", "store_key", "iso_year", "iso_week"]).copy()
    g = d.groupby(["brand", "store_key"])
    d["prev_state"], d["prev_tier"], d["prev_net"] = \
        g.placement_state.shift(), g.best_tier.shift(), g.net.shift()
    mv = d[d.prev_state.notna() &
           ((d.prev_state != d.placement_state) | (d.prev_tier.fillna("") != d.best_tier.fillna("")))].copy()
    if mv.empty:
        ui.empty("No placement changes inside the selected weeks.")
    else:
        mv["Δ net"] = mv.net - mv.prev_net
        mv["Δ %"] = mv["Δ net"] / mv.prev_net.replace(0, np.nan)
        mv["from → to"] = (mv.prev_state + "/" + mv.prev_tier.fillna("—") + " → " +
                           mv.placement_state + "/" + mv.best_tier.fillna("—"))
        mv["Store"] = mv.store_key.map(STORES)
        mv = mv.reindex(mv["Δ net"].abs().sort_values(ascending=False).index).head(15)
        st.dataframe(mv[["brand", "Store", "week_start", "from → to", "prev_net", "net",
                         "Δ net", "Δ %"]]
                     .rename(columns={"brand": "Brand", "week_start": "Week of",
                                      "prev_net": "Net before", "net": "Net after"})
                     .style.format({"Net before": "${:,.0f}", "Net after": "${:,.0f}",
                                    "Δ net": "${:+,.0f}", "Δ %": "{:+.0%}"}, na_rep="—"),
                     use_container_width=True, hide_index=True)

    # ---- stock-adjusted view ---------------------------------------------
    st.markdown("##### Stock on the floor — the confounder")
    has_stock = "floor_end" in bw.columns and bw.floor_end.notna().any()
    if not has_stock:
        ui.empty("No stock history in the loaded file yet. Once inv_ingest.py has run "
                "(Dutchie Current Inventory + Inventory Adjustments exports), this section "
                "shows lift with stockout weeks removed, wasted slots, and sell-through by tier.")
    else:
        sw = bw[bw.floor_end.notna()]
        cov = f"{sw.week_start.min():%b %d} → {sw.week_start.max():%b %d}"
        st.markdown(
            f'<p class="note">Stock history covers {cov}. A brand-store-week is a '
            f'<b>stockout</b> when the brand had nothing left on the sales floor at the '
            f'end of the week, or every product it had on the floor ran dry during it. '
            f'Vault stock does not count — it cannot sell. Weeks where a product\'s '
            f'opening stock is unknowable are neither in nor out; they are dropped from '
            f'the "stockout weeks removed" figures.</p>', unsafe_allow_html=True)

        # 1. lift with stockout weeks removed, next to the unadjusted figure
        clean = sw[sw.brand_stockout.eq(False)]          # NULL = unknown, not clean
        a = _vm_pairs(sw[sw.shelf_slots > 0], sw[sw.placement_state == "none"])
        b_ = _vm_pairs(clean[clean.shelf_slots > 0], clean[clean.placement_state == "none"])
        n_wasted = int((sw.shelf_slots > 0).__and__(sw.brand_stockout.fillna(False).astype(bool)).sum())
        ui.kpi_row([
            ui.kpi("Shelf lift, stock weeks only",
                   "\u2014" if a.empty else f"{a.ratio.median() - 1:+.0%}",
                   help=f"{len(a)} brand-stores, same formula as the headline, restricted to weeks with stock data"),
            ui.kpi("Shelf lift, stockout weeks removed",
                   "\u2014" if b_.empty else f"{b_.ratio.median() - 1:+.0%}",
                   help=f"{len(b_)} brand-stores. Placed and unplaced weeks both exclude stockouts"),
            ui.kpi("Wasted slots (placed but stocked out)", f"{n_wasted:,}",
                   help="Brand-store-weeks with a recorded shelf position where the brand ran out on the floor"),
        ])

        left, right = st.columns(2)
        with left:
            st.markdown("**Lift by tier, stockout weeks removed**")
            pop = b_.index
            t = _vm_lift_table(clean, "best_tier", TIERS, pop)
            st.dataframe(t.style.format(_LIFT_FMT, na_rep="—"),
                         use_container_width=True, hide_index=True)
            st.markdown(f'<p class="note">{VM_COMPARED_TO} Both sides exclude stockout '
                        'weeks, so a tier is no longer penalised for weeks it had nothing '
                        'to sell.</p>', unsafe_allow_html=True)
        with right:
            st.markdown("**Floor sell-through by tier**")
            pl = sw[(sw.shelf_slots > 0) & sw.floor_sell_through.notna()]
            stt = (pl.groupby("best_tier")
                     .agg(**{"Brand-weeks": ("brand", "size"),
                             "Median sell-through": ("floor_sell_through", "median"),
                             "Median floor units start": ("floor_start", "median"),
                             "Median days of supply": ("days_of_supply_floor", "median")})
                     .reindex(TIERS).dropna(how="all").reset_index()
                     .rename(columns={"best_tier": "Tier"}))
            st.dataframe(stt.style.format({"Median sell-through": "{:.0%}",
                                           "Median floor units start": "{:,.0f}",
                                           "Median days of supply": "{:,.0f}"}, na_rep="—"),
                         use_container_width=True, hide_index=True)
            st.markdown('<p class="note">Sell-through = units sold ÷ (units on the floor at '
                        'the start of the week + units moved to the floor during it). This '
                        'separates "Top sells more" from "Top gets stocked more".</p>',
                        unsafe_allow_html=True)

        ws_ = sw[(sw.shelf_slots > 0) & sw.brand_stockout.fillna(False).astype(bool)].copy()
        if not ws_.empty:
            with st.expander(f"Wasted slots — {len(ws_)} placed brand-weeks that stocked out"):
                ws_["Store"] = ws_.store_key.map(STORES)
                st.dataframe(ws_.sort_values(["week_start", "Store"])
                             [["Store", "week_start", "brand", "best_tier", "shelf_slots", "bay_types",
                               "floor_start", "moved_to_floor", "inv_sold_units", "floor_end", "net"]]
                             .rename(columns={"week_start": "Week of", "brand": "Brand",
                                              "best_tier": "Tier", "shelf_slots": "Slots",
                                              "bay_types": "Bays", "floor_start": "Floor start",
                                              "moved_to_floor": "Moved to floor",
                                              "inv_sold_units": "Sold", "floor_end": "Floor end",
                                              "net": "Net"})
                             .style.format({"Floor start": "{:,.0f}", "Moved to floor": "{:,.0f}",
                                            "Sold": "{:,.0f}", "Floor end": "{:,.0f}",
                                            "Net": "${:,.0f}"}, na_rep="—"),
                             use_container_width=True, hide_index=True)

    # ---- takeover cross-reference -----------------------------------------
    st.markdown("##### Takeover cross-reference — what was actually on display")
    st.markdown(
        '<p class="note">A Takeover buys kiosk featuring, not the floor. This lines '
        'the brand\'s floor-set positions up against its sales <b>by category</b>, '
        'week by week, for the window and the 4 weeks before it — so a flower-wall '
        'window that moved mid-Takeover shows up next to that week\'s flower '
        'sales. Weeks are the same ISO weeks as the rest of the dashboard, so '
        'edge weeks are partly in and partly out of the window.</p>',
        unsafe_allow_html=True)
    @st.fragment
    def _frag_vm_xref():
        xref = q("SELECT * FROM dash_vm_takeover_xref")
        if xref.empty:
            ui.empty("No Takeover cross-reference in the loaded file yet.")
        else:
            if len(keys) != len(STORES):
                xref = xref[xref.store_key.isin(keys)]
            tks = list(dict.fromkeys(xref.takeover))
            tk_pick = st.selectbox("Takeover", tks, key="vm_tk")
            x = xref[xref.takeover == tk_pick].copy()
            x["Store"] = x.store_key.map(STORES)
            x["display"] = x.display.fillna("— not on floor set —")

            # summary: per store x category, prior-4 avg vs during avg, with the
            # most common display in each phase
            def _mode(v):
                v = v.dropna()
                return v.mode().iloc[0] if not v.empty else "—"
            summ = (x.groupby(["Store", "category", "phase"])
                      .agg(net=("net", "mean"), slots=("slots", "mean"), display=("display", _mode))
                      .unstack("phase"))
            summ.columns = [f"{a}|{b}" for a, b in summ.columns]
            need = {"net|prior 4 wks", "net|during"}
            if need.issubset(summ.columns):
                summ["Δ net/wk"] = summ["net|during"] / summ["net|prior 4 wks"].replace(0, np.nan) - 1
                out = summ.reset_index()[["Store", "category", "net|prior 4 wks", "net|during",
                                          "Δ net/wk", "display|prior 4 wks", "display|during"]]
                out = out.rename(columns={"category": "Category",
                                          "net|prior 4 wks": "Prior 4 wks avg",
                                          "net|during": "During avg",
                                          "display|prior 4 wks": "Typical display before",
                                          "display|during": "Typical display during"})
                out = out[(out["Prior 4 wks avg"] > 0) | (out["During avg"] > 0)]
                st.dataframe(out.style.format({"Prior 4 wks avg": "${:,.0f}", "During avg": "${:,.0f}",
                                               "Δ net/wk": "{:+.0%}"}, na_rep="—"),
                             use_container_width=True, hide_index=True)
            st.markdown('<p class="note">Read the display columns before the % — a category '
                        'that gained a window AND a Takeover in the same week cannot '
                        'separate the two; one whose display did not change is a cleaner '
                        'read of the kiosk on its own.</p>', unsafe_allow_html=True)

            with st.expander("Week by week"):
                cat_pick = st.multiselect("Categories", sorted(x.category.unique()),
                                          default=[c for c in ("Flower", "Vape", "Pre-Roll", "Edible")
                                                   if c in set(x.category)], key="vm_tk_cat")
                wk = x[x.category.isin(cat_pick)].sort_values(["Store", "category", "iso_year", "iso_week"])
                st.dataframe(wk[["Store", "category", "week_start", "phase", "covered_days",
                                 "slots", "display", "net", "units"]]
                             .rename(columns={"category": "Category", "week_start": "Week of",
                                              "phase": "Phase", "covered_days": "Days in window",
                                              "slots": "Slots", "display": "On display",
                                              "net": "Net", "units": "Units"})
                             .style.format({"Net": "${:,.0f}", "Units": "{:,.0f}"}, na_rep="—"),
                             use_container_width=True, hide_index=True)
    _frag_vm_xref()

    # ---- brand drill ------------------------------------------------------
    st.markdown("##### Brand drill-down")
    @st.fragment
    def _frag_vm_brand():
        opts = sorted(bw.loc[bw.shelf_slots > 0, "brand"].unique())
        pick = st.selectbox("Brand", opts, key="vm_brand")
        one = bw[bw.brand == pick].copy()
        one["Store"] = one.store_key.map(STORES)
        chart = one.pivot_table(index="week_start", columns="Store", values="net", aggfunc="sum")
        st.line_chart(chart)
        st.dataframe(one.sort_values(["Store", "week_start"])
                     [["Store", "week_start", "placement_state", "best_tier", "shelf_slots",
                       "spotlight_slots", "bay_types", "takeover", "net", "units", "baskets"]]
                     .assign(placement_state=lambda f: f.placement_state)
                     .rename(columns={"week_start": "Week of", "placement_state": "State",
                                      "best_tier": "Tier", "shelf_slots": "Slots",
                                      "spotlight_slots": "Spotlight", "bay_types": "Bays",
                                      "takeover": "Takeover"})
                     .style.format({"net": "${:,.0f}", "units": "{:,.0f}"}, na_rep="—"),
                     use_container_width=True, hide_index=True)
        # every recorded position for that brand in the window
        pos = q(f"""SELECT store_key, week_start, bay_raw, shelf_tier, position_label,
                       brand_raw, product_hint, comment
                FROM dash_vm_placement_week
                WHERE pos_brand = '{pick.replace("'", "''")}' AND {cond}
                ORDER BY store_key, week_start, bay_raw""")
        if not pos.empty:
            pos.insert(0, "Store", pos.pop("store_key").map(STORES))
            with st.expander(f"Every recorded position for {pick} ({len(pos)})"):
                st.dataframe(pos, use_container_width=True, hide_index=True)
    _frag_vm_brand()

    # ---- data quality -----------------------------------------------------
    with st.expander("Floor-set coverage and data quality"):
        cov = q(f"""SELECT store_key, week_start, bay_raw, shelf_tier,
                           sum(positions) AS positions, sum(filled) AS filled,
                           sum(brand_matched) AS brand_matched
                    FROM dash_vm_coverage WHERE {cond}
                    GROUP BY ALL HAVING sum(filled) < sum(positions)
                    ORDER BY store_key, week_start, bay_raw""")
        st.markdown("**Positions with no entry**")
        if cov.empty:
            st.success("Every recorded position has an entry in this window.")
        else:
            cov.insert(0, "Store", cov.pop("store_key").map(STORES))
            st.dataframe(cov, use_container_width=True, hide_index=True)

        st.markdown("**Floor-set names that did not match a POS brand**")
        st.markdown('<p class="note">Accessory items are expected here. A real brand '
                    'in this list is either a spelling to add to vm_brand_alias.csv '
                    'or a brand with no sales in the loaded data.</p>',
                    unsafe_allow_html=True)
        un = q("SELECT vm_brand, method FROM dash_vm_brand_resolve "
               "WHERE pos_brand IS NULL ORDER BY vm_brand")
        st.dataframe(un, use_container_width=True, hide_index=True)

        st.markdown("**Ingest log**")
        log = q("SELECT sheet, placements, notes, weeks, warnings, ingested_at "
                "FROM dash_vm_ingest_log ORDER BY store, month")
        st.dataframe(log, use_container_width=True, hide_index=True)
        bad = log[log.warnings.fillna("").str.len() > 0] if not log.empty else log
        if not bad.empty:
            st.markdown(f'<div class="alert a-warn">{len(bad)} sheet(s) produced no '
                        'placements — see the warnings column.</div>',
                        unsafe_allow_html=True)


def section_takeovers():
    render_takeovers()

def section_visual_merch():
    render_vm()


# ---------------------------------------------------------------- loyalty
def section_loyalty():
    render_loyalty(q=q, keys=keys, keep=keep, stores=STORES,
                   heading=heading, table_exists=table_exists,
                   partial_week=PARTIAL_WEEK)


# ------------------------------------------------ retention
def section_retention():
    render_retention(q=q, keys=keys, stores=STORES,
                     heading=heading, table_exists=table_exists)


# --------------------------------------------- visit rhythm
def section_visit_rhythm():
    from frequency_tab import render_frequency as _render_frequency
    _render_frequency(q=q, keys=keys, stores=STORES, heading=heading,
                      table_exists=table_exists, howto=howto)


# --------------------------------------------------- events
def section_events():
    render_events(q=q, keys=keys, stores=STORES,
                  heading=heading, table_exists=table_exists)


# ------------------------------------------- audiences x events
def section_audiences():
    render_audiences(q=q, keys=keys, stores=STORES,
                     heading=heading, table_exists=table_exists)


# ------------------------------------------------------------ discounting
def section_discounting():
    render_discounting(q=q, keys=keys, keep=keep, stores=STORES,
                       heading=heading, table_exists=table_exists,
                       accent=ACCENT, series=SERIES)


# -------------------------------------------------------- brand efficiency
def section_brand_efficiency():
    render_bei(q=q, keys=keys, stores=STORES,
               heading=heading, table_exists=table_exists,
               accent=ACCENT, series=SERIES)
    from model_lab_tab import render_brand_block as _render_brand_block
    _render_brand_block(q=q, keys=keys, stores=STORES, heading=heading,
                        table_exists=table_exists, accent=ACCENT)


def section_model_lab():
    from model_lab_tab import render_model_lab as _render_model_lab
    _render_model_lab(q=q, keys=keys, stores=STORES, heading=heading,
                      table_exists=table_exists, accent=ACCENT, warn=WARN,
                      bad=BAD, series=SERIES)


# ------------------------------------------------------------ GM scorecard
# The one WRITING tab. Submissions cannot live in cerebral_dash.duckdb:
# publish.py replaces that file wholesale on every refresh, the app opens it
# read_only, and on Cloud it is a re-downloaded copy in the temp directory.
# They go to their own file, and prefill reads the published one separately.
SCORECARD_DB = str(Path(__file__).resolve().parent / "cerebral_scorecard.duckdb")


@st.cache_resource
def scorecard_con():
    """Write connection to the submissions file, opened once per process.

    DuckDB allows one writer per file. That holds fine for a single local
    session; two GMs on separate Cloud sessions would contend, which is why
    this is not a multi-store deployment yet.
    """
    con = duckdb.connect(SCORECARD_DB)
    scorecard_tab.ensure_schema(con)
    return con


def scorecard_prefill(_con, store, week_start):
    """Prefill from the published file, not the submissions file.

    render() hands its own write connection to prefill_fn; that connection
    knows nothing about dash_* tables, so this ignores it and opens the
    published copy read-only for the duration of the lookup.
    """
    path = load_db()
    if not path:
        return {}
    dash = duckdb.connect(path, read_only=True)
    try:
        return fetch_prefill(dash, store, week_start)
    finally:
        dash.close()


def section_gm_scorecard():
    try:
        scorecard_tab.render(scorecard_con(), user_email=None,
                             prefill_fn=scorecard_prefill)
    except Exception as exc:
        st.error(f"The scorecard tab failed to load — {type(exc).__name__}: {exc}")
        st.caption("Every other tab is read-only and unaffected.")



# ===========================================================================
# Navigation
#
# The old page built 17 st.tabs and ran every body on every rerun, so a store
# change re-queried and re-rendered sections nobody was looking at. Now one
# section is selected (a pill strip that still reads like tabs) and ONLY that
# section's function runs. Everything the sections share -- df, dfv, weeks,
# WIN, keys, wf/af, scoped() and friends -- is computed once above, as module
# globals, exactly as before.
#
# The selection is mirrored to the ?tab= query parameter, so a link opens on a
# section and a reload keeps the place. Section names and slugs are the old
# tab names; they are shown in two levels (see NAV_GROUPS below).
# ===========================================================================

NAV = [
    ("Charts",              "charts",         section_charts),
    ("Insights",            "insights",       section_insights),
    ("Brands",              "brands",         section_brands),
    ("Brand Efficiency",    "brand-efficiency", section_brand_efficiency),
    ("Accessories",         "accessories",    section_accessories),
    ("Redemptions",         "redemptions",    section_redemptions),
    ("Discounting",         "discounting",    section_discounting),
    ("Loyalty",             "loyalty",        section_loyalty),
    ("Retention",           "retention",      section_retention),
    ("Visit rhythm",        "visit-rhythm",   section_visit_rhythm),
    ("Events",              "events",         section_events),
    ("Audiences",           "audiences",      section_audiences),
    ("Takeovers",           "takeovers",      section_takeovers),
    ("Visual Merch",        "visual-merch",   section_visual_merch),
    ("Projections",         "projections",    section_projections),
    ("Model Lab",           "model-lab",      section_model_lab),
    ("Promo Lab",           "promo-lab",      section_promo_lab),
    ("GM Scorecard",        "gm-scorecard",   section_gm_scorecard),
    ("What the terms mean", "terms",          section_terms),
]
_NAV_LABELS = [n[0] for n in NAV]
_NAV_BY_SLUG = {n[1]: n[0] for n in NAV}
_NAV_SLUG = {n[0]: n[1] for n in NAV}
_NAV_FN = {n[0]: n[2] for n in NAV}

# Two levels: six groups across the top, that group's sections underneath.
# NAV above is still the list of sections (label, ?tab= slug, function); this
# only says which group each one sits in and in what order. A section left
# out of every group is appended to the last one, so it can never go missing.
NAV_GROUPS = [
    ("Overview",  ["Charts", "Insights", "GM Scorecard"]),
    ("Products",  ["Brands", "Brand Efficiency", "Accessories", "Visual Merch"]),
    ("Customers", ["Loyalty", "Retention", "Visit rhythm", "Audiences", "Redemptions", "Discounting"]),
    ("Marketing", ["Takeovers", "Promo Lab", "Events"]),
    ("Forecast",  ["Projections", "Model Lab"]),
    ("Help",      ["What the terms mean"]),
]
NAV_GROUPS = [(g, [x for x in labs if x in _NAV_FN]) for g, labs in NAV_GROUPS]
_grouped = {x for _, labs in NAV_GROUPS for x in labs}
NAV_GROUPS[-1][1].extend(x for x in _NAV_LABELS if x not in _grouped)
NAV_GROUPS = [(g, labs) for g, labs in NAV_GROUPS if labs]
_GROUP_NAMES = [g for g, _ in NAV_GROUPS]
_GROUP_SECTIONS = dict(NAV_GROUPS)
_GROUP_OF = {x: g for g, labs in NAV_GROUPS for x in labs}


def _sec_key(group: str) -> str:
    """Widget key of a group's second-level pills (each group remembers the
    section it was last on)."""
    return "nav_sec_" + re.sub(r"[^a-z0-9]+", "_", group.lower()).strip("_")


def _tab_from_url() -> str | None:
    """Section label named by ?tab=, accepting a slug or the label itself."""
    raw = st.query_params.get("tab")
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if not raw:
        return None
    raw = str(raw).strip().lower()
    if raw in _NAV_BY_SLUG:
        return _NAV_BY_SLUG[raw]
    for lab in _NAV_LABELS:
        if lab.lower() == raw or lab.lower().replace(" ", "-") == raw:
            return lab
    return None


def go_to(target) -> None:
    """Open a section, given its label or ?tab= slug. Safe as a button
    callback: it only sets the two navigation values, before the pills draw."""
    lab = _NAV_BY_SLUG.get(str(target).strip().lower(), target)
    if lab not in _GROUP_OF:
        return
    st.session_state["nav_group"] = _GROUP_OF[lab]
    st.session_state[_sec_key(_GROUP_OF[lab])] = lab


# ---- where are we? ------------------------------------------------------
# State is two plain values, read fresh on every run (no callbacks to miss):
# st.session_state["nav_group"] and one "nav_sec_<group>" per group.
_url_pick = _tab_from_url()
if st.session_state.get("nav_group") not in _GROUP_NAMES:
    if st.session_state.get("nav_group") is None and "_group_last" in st.session_state:
        # A pill can be clicked off, leaving nothing selected. Put it back.
        st.session_state["nav_group"] = st.session_state["_group_last"]
    else:
        go_to(_url_pick or st.session_state.get("section") or _NAV_LABELS[0])
        if st.session_state.get("nav_group") not in _GROUP_NAMES:
            go_to(_NAV_LABELS[0])
elif (_url_pick and st.query_params.get("tab") != st.session_state.get("_tab_written")):
    # The URL changed from outside (back button, pasted link): follow it.
    go_to(_url_pick)

_grp = st.session_state["nav_group"]
_skey = _sec_key(_grp)
if st.session_state.get(_skey) not in _GROUP_SECTIONS[_grp]:
    _was = st.session_state.get("_sec_last_" + _grp)
    st.session_state[_skey] = _was if _was in _GROUP_SECTIONS[_grp] else _GROUP_SECTIONS[_grp][0]
_sec = st.session_state[_skey]


# ---- Hero: masthead + departures board (fills the slot made at the top) --
def _board_items() -> list[dict]:
    """Up to five one-line facts for the board. Every figure comes from a
    helper a section already uses; nothing is computed specially for it."""
    out: list[dict] = []
    _vs = "on the week before"

    def _dir(pct) -> str:
        return f"up {abs(pct):.1f}%" if pct > 0 else (f"down {abs(pct):.1f}%" if pct < 0 else "flat")

    # 1. the Charts headline: net sales against the week before
    try:
        wk = _week_totals()
        if len(wk) >= 2:
            cur, prev = wk.iloc[-1], wk.iloc[-2]
            if PARTIAL_WEEK:
                d = (cur.net_pd / prev.net_pd - 1) * 100
                txt = (f"Net sales ${cur.net_pd:,.0f} a day with {PARTIAL_DAYS} of 7 days in, "
                       f"{_dir(d)} {_vs}")
            else:
                d = (cur.net / prev.net - 1) * 100
                txt = f"Net sales ${cur.net:,.0f}, {_dir(d)} {_vs}"
            if pd.notna(d):
                out.append(dict(tone="info", tag="Week so far" if PARTIAL_WEEK else "This week",
                                text=txt, gate="Charts", target="charts"))
    except Exception:
        pass

    # 2. Insights: the first control-limit / run-rule alert, if there is one
    done_weeks = weeks.iloc[:-1] if PARTIAL_WEEK else weeks
    try:
        alerts = _category_alerts(done_weeks)
        if alerts:
            sev, cat, msg = alerts[0]
            more = f" (+{len(alerts) - 1} more)" if len(alerts) > 1 else ""
            out.append(dict(tone=sev, text=f"{cat}: {str(msg).split(' Model:')[0]}{more}",
                            gate="Insights", target="insights"))
    except Exception:
        pass

    # 3. the top TL;DR lines (dash_insights), in the order Insights lists them
    try:
        if table_exists("dash_insights"):
            ins = q("SELECT * FROM dash_insights")
            if not ins.empty and "headline" in ins.columns:
                want = set(int(k) for k in keys)
                if len(keys) == len(STORES):
                    want.add(0)
                ins = ins[ins.store_key.isin(want)].copy()
                ins["_rank"] = ins.severity.map({"bad": 0, "warn": 1, "ok": 2, "info": 3}).fillna(4)
                ins["_store_rank"] = (ins.store_key != 0).astype(int)
                ins = ins.sort_values(["_rank", "_store_rank", "magnitude"],
                                      ascending=[True, True, False])
                for r in ins.head(2).itertuples(index=False):
                    slug = str(r.section) if str(r.section) in _NAV_BY_SLUG else "insights"
                    who = "" if int(r.store_key) == 0 else f"{ui.store_code(r.store)}: "
                    out.append(dict(
                        tone=r.severity if r.severity in ("bad", "warn", "ok", "info") else "info",
                        tag={"question": "Question", "suggestion": "Suggestion"}.get(r.kind),
                        text=who + str(r.headline), gate=_NAV_BY_SLUG[slug], target=slug))
    except Exception:
        pass

    # 4. the takeover on the calendar for the latest day of data
    try:
        _day = pd.Timestamp(meta.last_txn).normalize()
        for tk in TAKEOVERS:
            t0, t1 = pd.Timestamp(tk["start"]), pd.Timestamp(tk["end"])
            if t0 <= _day <= t1:
                out.append(dict(tone="info", tag="On now",
                                text=f"{tk['name']} takeover, {t0:%b} {t0.day} to {t1:%b} {t1.day}",
                                gate="Takeovers", target="takeovers"))
                break
    except Exception:
        pass

    # 5. the category that moved most week over week on the Insights scorecard
    try:
        if len(done_weeks) > 1:
            sc = _scorecard_frame(done_weeks)
            sc = sc[pd.to_numeric(sc.get("d100"), errors="coerce").notna()]
            if not sc.empty:
                r = sc.loc[sc.d100.abs().idxmax()]
                out.append(dict(tone="info", tag="Biggest mover",
                                text=f"{r.category}: $ per 100 baskets {_dir(float(r.d100))} {_vs}",
                                gate="Insights", target="insights"))
    except Exception:
        pass
    return out[:5]


def _hero() -> None:
    _lw = weeks.iloc[-1]
    _d0 = pd.Timestamp.fromisocalendar(int(_lw.iso_year), int(_lw.iso_week), 1)
    _d1 = min(_d0 + pd.Timedelta(days=6), pd.Timestamp(meta.last_txn).normalize())
    _span = (f"{_d0.day}\u2013{_d1.day} {_d1:%b}" if _d0.month == _d1.month
             else f"{_d0.day} {_d0:%b}\u2013{_d1.day} {_d1:%b}")
    _wk_txt = f"W{int(_lw.iso_week):02d} \u00b7 {_span}"
    if PARTIAL_WEEK:
        _wk_txt += f" ({PARTIAL_DAYS} of 7 days)"
    # The departures board belongs to the Overview. Every other group gets the
    # slim masthead alone, so its data starts near the top of the page.
    _overview = _grp == _GROUP_NAMES[0]
    items = []
    if _overview:
        try:
            _bk = (tuple(keys), str(WIN_START), str(WIN_END), str(meta.built_at))
            _memo = st.session_state.get("_cb_board_memo")
            if not _memo or _memo[0] != _bk:
                _memo = (_bk, _board_items())
                st.session_state["_cb_board_memo"] = _memo
            items = _memo[1]
        except Exception:
            items = []
    ui.masthead(
        stores=list(STORES.values()), selected=[STORES[k] for k in keys],
        facts=[("Week in view", _wk_txt),
               ("Window", f"{n_wk} of {len(weeks)} weeks"),
               ("Data through", ui.fmt_day(meta.last_txn))],
        attached=bool(items), compact=not _overview)
    if items:
        ui.board(items, on_pick=go_to)


with _HERO:
    _hero()

# ---- the two rows of navigation ------------------------------------------
with st.container(key="cb_nav"):
    st.pills("Area", _GROUP_NAMES, key="nav_group", label_visibility="collapsed")
    if len(_GROUP_SECTIONS[_grp]) > 1:
        st.pills("Section", _GROUP_SECTIONS[_grp], key=_skey,
                 label_visibility="collapsed")

st.session_state["_group_last"] = _grp
st.session_state["_sec_last_" + _grp] = _sec
st.session_state["section"] = _sec          # plain value, kept for anything that reads it
if st.query_params.get("tab") != _NAV_SLUG[_sec]:
    st.query_params["tab"] = _NAV_SLUG[_sec]
st.session_state["_tab_written"] = _NAV_SLUG[_sec]

with st.spinner(f"Loading {_sec}…"):
    _NAV_FN[_sec]()

ui.footer([f"Data through {ui.fmt_day(meta.last_txn, year=True)}",
           f"{int(meta.n_baskets):,} baskets",
           f"Built {str(meta.built_at)[:16]}"])
