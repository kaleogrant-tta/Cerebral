"""
takeover_thermo.py -- goal "thermometers" for brand takeovers (Takeovers tab).

One thermometer per store plus an all-stores total, the same way the store
thermometers work: units sold so far against the campaign goal, as a percent,
with a "pace" mark showing where the store should be by now if it sells evenly
across the whole window.

Goals live in config/takeover_goals.json, keyed by the takeover NAME exactly
as it appears in TAKEOVERS (cerebral_public.py):

    {
      "Kiva (Camino)": {
        "metric": "units",
        "source": "Zipline, Dec 1 2026 (Victoria Mahon)",
        "goals": {"1": 5750, "2": 4260, "3": 1860, "4": 3850}
      }
    }

store keys: 1 DTBK, 2 5th Avenue, 3 Soho, 4 Union Square. "metric" is "units"
or "net" (dollars). The brands counted are the takeover's own "patterns", so a
campaign that counts several brands (Kiva + Camino + Lost Farm) lists them all
there.

Numbers come from dash_brand_day (day x store x brand), which the Monday
refresh publishes -- so the thermometers move once a week, after each refresh,
and read "data through <last day loaded>". A thermometer is shown from a week
before the takeover starts until two weeks after it ends.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
from pathlib import Path

import pandas as pd
import streamlit as st

HERE = Path(__file__).resolve().parent
GOALS_PATH = HERE / "config" / "takeover_goals.json"

SHOW_BEFORE_DAYS = 7     # show an upcoming campaign this many days ahead
SHOW_AFTER_DAYS = 14     # keep a finished one up this long for the wrap-up

def _token(name: str, fallback: str) -> str:
    """A colour from theme.css (through charts.color), or the fallback when
    the theme has no usable 6-digit hex for it. Status chips append an alpha
    pair to these, so only plain #RRGGBB values are accepted."""
    try:
        import charts
        c = str(charts.color(name)).strip()
        if len(c) == 7 and c.startswith("#"):
            int(c[1:], 16)
            return c
    except Exception:
        pass
    return fallback


# TTA brand colours for the mercury and the tube; status colours are the
# app's own tokens (theme.css), so they follow the theme.
MERCURY_TOP = "#FA3200"
MERCURY_BOTTOM = "#EE3923"
TUBE = _token("paper", "#FBF6EA")
INK = _token("body", "#3D312B")
MUTED = _token("muted", "#74655A")
GOOD = _token("good", "#1F7A4D")
WARN = _token("warn", "#C4860C")
BAD = _token("bad", "#8E1F2B")
CARD = _token("card", "#FFFDF7")
RULE = _token("rule", "#D9CDB8")


def load_goals(path: Path = GOALS_PATH) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:   # a broken JSON should not take the tab down
        st.warning(f"config/takeover_goals.json could not be read: {exc}")
        return {}


def _fmt(v: float, metric: str) -> str:
    return f"${v:,.0f}" if metric == "net" else f"{v:,.0f}"


def campaign_progress(daily: pd.DataFrame, tk: dict, goal_cfg: dict,
                      keys: list[int], stores: dict) -> dict:
    """Plain numbers for one campaign: one row per store (in the store
    filter) plus 'All stores'. Pure pandas, no Streamlit -- easy to test."""
    metric = goal_cfg.get("metric", "units")
    col = "net" if metric == "net" else "units"
    start, end = pd.Timestamp(tk["start"]), pd.Timestamp(tk["end"])
    total_days = (end - start).days + 1

    if col not in daily.columns:      # older local build without units
        daily = daily.iloc[0:0]
    d = daily
    if not d.empty:
        pat = "|".join(re.escape(p) for p in tk["patterns"])
        d = d[d["brand"].fillna("").str.lower().str.contains(pat, na=False)]
        d = d[(d["day"] >= start) & (d["day"] <= end)]
    # "As of" = the last day the refresh loaded for ANY brand (a store that
    # sold none of the brand still has a real zero), capped to the window.
    last_loaded = daily["day"].max() if not daily.empty else pd.NaT
    # A few delivery orders rung just after midnight can leave a sliver of a
    # day at the end of a drop. Its units still count, but it is not a selling
    # day, so it must not move the pace line.
    if not daily.empty:
        tot = daily.groupby("day")[col].sum().sort_index()
        if len(tot) >= 8:
            usual = tot.iloc[-8:-1].median()
            if usual > 0 and tot.iloc[-1] < 0.25 * usual:
                last_loaded = tot.index[-2]
    asof = min(last_loaded, end) if pd.notna(last_loaded) else pd.NaT
    elapsed = 0 if pd.isna(asof) or asof < start else (asof - start).days + 1
    days_left = total_days - elapsed

    rows = []
    goals = {int(k): float(v) for k, v in goal_cfg.get("goals", {}).items()}
    for sk in [k for k in stores if k in keys and k in goals]:
        got = float(d.loc[d["store_key"] == sk, col].sum()) if not d.empty else 0.0
        rows.append({"store_key": sk, "label": stores[sk], "got": got,
                     "goal": goals[sk]})
    if len(rows) > 1:
        rows.append({"store_key": 0, "label": "All stores",
                     "got": sum(r["got"] for r in rows),
                     "goal": sum(r["goal"] for r in rows)})
    for r in rows:
        r["pct"] = r["got"] / r["goal"] if r["goal"] else 0.0
        r["pace_pct"] = elapsed / total_days
        r["expected"] = r["goal"] * r["pace_pct"]
        r["vs_pace"] = (r["got"] / r["expected"]) if r["expected"] else None
        r["need_per_day"] = (max(r["goal"] - r["got"], 0) / days_left) if days_left > 0 else None
    return {"metric": metric, "start": start, "end": end, "total_days": total_days,
            "elapsed": elapsed, "days_left": days_left, "asof": asof,
            "last_loaded": last_loaded, "rows": rows}


def _status(r: dict, elapsed: int) -> tuple[str, str]:
    if r["got"] >= r["goal"] and r["goal"] > 0:
        return "Goal reached", GOOD
    if elapsed == 0 or r["vs_pace"] is None:
        return "Not started", MUTED
    if r["vs_pace"] >= 1.0:
        return "Ahead of pace", GOOD
    if r["vs_pace"] >= 0.9:
        return "Just behind pace", WARN
    return "Behind pace", BAD


def _thermo_html(r: dict, p: dict) -> str:
    metric, elapsed = p["metric"], p["elapsed"]
    fill = max(min(r["pct"], 1.0), 0.0) * 100
    pace = max(min(r["pace_pct"], 1.0), 0.0) * 100
    status, colour = _status(r, elapsed)
    total = r["store_key"] == 0
    unit_word = "" if metric == "net" else " units"
    if r["need_per_day"] is not None and r["got"] < r["goal"] and elapsed > 0:
        need = f"Needs {_fmt(r['need_per_day'], metric)}/day from here"
    elif r["got"] >= r["goal"]:
        need = f"{_fmt(r['got'] - r['goal'], metric)} over goal"
    else:
        need = f"{_fmt(r['goal'] / p['total_days'], metric)}/day to hit goal"
    gap = ""
    if elapsed > 0 and r["got"] < r["goal"]:
        diff = r["got"] - r["expected"]
        sign = "+" if diff >= 0 else "\u2212"
        gap = (f'<div class="tt-gap" style="color:{colour}">{sign}{_fmt(abs(diff), metric)}'
               f' vs pace</div>')
    ticks = "".join(f'<div class="tt-tick" style="bottom:{t}%"></div>' for t in (25, 50, 75))
    pace_mark = "" if elapsed == 0 else (
        f'<div class="tt-pace" style="bottom:{pace:.1f}%"><span>pace</span></div>')
    return (
        f'<div class="tt-card{" tt-total" if total else ""}">'
        f'<div class="tt-name">{html.escape(r["label"])}</div>'
        f'<div class="tt-pct">{r["pct"] * 100:.0f}<small>%</small></div>'
        f'<div class="tt-wrap"><div class="tt-tube">{ticks}'
        f'<div class="tt-fill" style="height:{fill:.1f}%"></div>{pace_mark}</div>'
        f'<div class="tt-bulb"></div></div>'
        f'<div class="tt-count"><b>{_fmt(r["got"], metric)}</b> of {_fmt(r["goal"], metric)}{unit_word}</div>'
        f'<div class="tt-status" style="background:{colour}1A;color:{colour}">{status}</div>'
        f'{gap}<div class="tt-need">{need}</div>'
        f'</div>')


CSS = f"""<style>
.tt-head{{display:flex;flex-wrap:wrap;align-items:baseline;gap:.4rem 1rem;margin:.2rem 0 .1rem}}
.tt-title{{font-family:var(--font-display,Georgia,serif);font-style:italic;font-size:var(--fs-h5,1.42rem);font-weight:400;color:var(--ink,{INK})}}
.tt-meta{{color:{MUTED};font-size:.86rem}}
.tt-row{{display:flex;flex-wrap:wrap;gap:14px;margin:.6rem 0 .4rem}}
.tt-card{{flex:1 1 150px;max-width:210px;background:{CARD};border:1px solid {RULE};border-radius:12px;
  padding:14px 12px 12px;text-align:center;box-shadow:0 1px 2px rgba(0,0,0,.04)}}
.tt-total{{background:{TUBE};border-color:{RULE}}}
.tt-name{{font-family:var(--font-mono,ui-monospace,monospace);font-weight:500;color:{MUTED};font-size:.72rem;letter-spacing:.05em;text-transform:uppercase}}
.tt-pct{{font-family:var(--font-mono,ui-monospace,monospace);font-size:2rem;font-weight:600;letter-spacing:-.03em;line-height:1.05;color:var(--ink,{INK});margin:.15rem 0 .5rem}}
.tt-pct small{{font-size:1.05rem;font-weight:700;margin-left:1px}}
.tt-wrap{{position:relative;width:46px;height:212px;margin:0 auto 10px}}
.tt-tube{{position:absolute;left:11px;top:0;width:24px;height:178px;background:{TUBE};
  border:2px solid #E3D3BE;border-bottom:none;border-radius:12px 12px 0 0;overflow:visible}}
.tt-fill{{position:absolute;left:3px;right:3px;bottom:0;border-radius:8px 8px 0 0;
  background:linear-gradient(180deg,{MERCURY_TOP},{MERCURY_BOTTOM});transition:height .6s ease}}
.tt-bulb{{position:absolute;left:3px;bottom:0;width:40px;height:40px;border-radius:50%;
  background:radial-gradient(circle at 35% 35%,{MERCURY_TOP},{MERCURY_BOTTOM} 70%);border:2px solid #E3D3BE}}
.tt-tick{{position:absolute;left:-1px;width:7px;height:1px;background:#CDB99F}}
.tt-pace{{position:absolute;left:-9px;width:42px;height:0;border-top:2px dashed {INK}}}
.tt-pace span{{position:absolute;left:46px;top:-9px;font-size:.68rem;color:{INK};font-weight:700}}
.tt-count{{font-size:.86rem;color:{INK}}}
.tt-status{{display:inline-block;margin:.35rem 0 .15rem;padding:2px 9px;border-radius:999px;
  font-size:.76rem;font-weight:700}}
.tt-gap{{font-size:.8rem;font-weight:700}}
.tt-need{{font-size:.76rem;color:{MUTED};margin-top:.1rem}}
</style>"""


def render_thermometers(daily: pd.DataFrame, takeovers: list[dict], keys: list[int],
                        stores: dict, today: dt.date | None = None,
                        goals: dict | None = None) -> bool:
    """Draw a thermometer row for every takeover with goals that is running,
    about to start, or just finished. Returns True when anything was drawn."""
    goals = load_goals() if goals is None else goals
    if not goals:
        return False
    today = pd.Timestamp(today or dt.date.today())
    by_name = {t["name"]: t for t in takeovers}
    unknown = [n for n in goals if n not in by_name]
    if unknown:
        st.warning("takeover_goals.json names a takeover that is not in TAKEOVERS: "
                   + ", ".join(unknown))
    shown = False
    for name, cfg in goals.items():
        tk = by_name.get(name)
        if not tk:
            continue
        s, e = pd.Timestamp(tk["start"]), pd.Timestamp(tk["end"])
        if not (s - pd.Timedelta(days=SHOW_BEFORE_DAYS) <= today
                <= e + pd.Timedelta(days=SHOW_AFTER_DAYS)):
            continue
        p = campaign_progress(daily, tk, cfg, keys, stores)
        if not p["rows"]:
            continue
        if not shown:
            st.markdown(CSS, unsafe_allow_html=True)
        shown = True
        window = f"{s:%b} {s.day} \u2013 {e:%b} {e.day}"
        if p["elapsed"] == 0:
            when = (f"Starts {s:%a %b} {s.day}. The first numbers land with the "
                    f"Monday refresh after it starts.")
        else:
            a = p["asof"]
            when = (f"Day {p['elapsed']} of {p['total_days']} \u00b7 data through "
                    f"{a:%a %b} {a.day} \u00b7 updates with each Monday refresh")
        what = "net sales" if p["metric"] == "net" else "units"
        brands = ", ".join(x.title() for x in tk["patterns"])
        st.markdown(
            f'<div class="tt-head"><span class="tt-title">{html.escape(name)} goal</span>'
            f'<span class="tt-meta">{window} \u00b7 {when}</span></div>'
            f'<div class="tt-meta">Counts {what} of {html.escape(brands)}. The dashed line '
            f'is pace: where a store should be by now if it sold evenly across all '
            f'{p["total_days"]} days.</div>'
            f'<div class="tt-row">{"".join(_thermo_html(r, p) for r in p["rows"])}</div>',
            unsafe_allow_html=True)
        if cfg.get("source"):
            st.caption(f"Goals: {cfg['source']}")
    return shown
