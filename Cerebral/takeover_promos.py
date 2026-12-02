"""
takeover_promos.py -- the promo view inside the Takeovers tab.

Two pieces, both wired from cerebral_public.py:

  render_current_promos   "Promos running now" -- a compact strip at the top of
                          the tab. One row per active promo (any program):
                          qualifying baskets, applied %, units, net, estimated
                          discount, days left, "vs run-up" (the clean days before
                          the window, from dash_promo_baseline.base_days / base_note)
                          with the dollar change beside the %, and a per-store mini bar.
                          Then one line of promos starting in the next 14 days
                          and a link into Promo Lab for the full picture.
  render_takeover_offers  "Offers inside this takeover" -- in the selected
                          takeover's detail: one card per promo attached to it
                          (promos.py "takeover" field), one stacked daily chart
                          of qualifying baskets per offer across the whole
                          takeover with the offer boundaries marked, a per-store
                          table and plain-English alerts.

Everything is read from the aggregate-only dash_promo_* tables that
publish_promo.py writes; the maths and the wording come from promo_lab_tab so
the two tabs never disagree about a number. "Qualifying" = the basket looks
like the offer; "applied" = the price, or the till discount on the basket, shows
the deal was given (an estimate -- see publish_promo.py). The store
filter (keys) applies everywhere. A published file that predates the promo
tables gets one st.info from the strip and nothing from the offers block.
"""
from __future__ import annotations

import datetime as dt
import html

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import charts
import ui
from promo_lab_tab import (
    _card_css, _cards,
    MECHANIC_LABEL, PROMO_TABLES,
    _alert, _base, _base_help, _card, _day, _days_word, _defs, _df, _int, _money, _note,
    _pct, summarise,
)

SOON_DAYS = 14          # "starting soon" horizon for the strip
PROMO_LAB_HREF = "?tab=promo-lab"


# ---------------------------------------------------------------- shared loads
def _have_tables(table_exists) -> bool:
    if table_exists is None:
        return True
    return all(table_exists(t) for t in PROMO_TABLES)


def _load(q, keys):
    """defs, day rows (selected stores), baselines (selected stores)."""
    defs = _defs(q)
    if defs.empty:
        return defs, pd.DataFrame(), pd.DataFrame()
    return defs, _day(q, keys), _base(q, keys)


def _esc(s) -> str:
    return html.escape(str(s))


def _applied_cell(s: dict) -> str:
    if s["applied"] is None:
        return "n/a · gift"
    return _pct(s["applied_pct"]) if s["qualifying"] else "—"


def _window(s: dict) -> str:
    return f"{s['start']:%b} {s['start'].day} – {s['end']:%b} {s['end'].day}"


def _vs_split(s: dict) -> tuple[str, str]:
    """(headline, small line) for the 'vs run-up' tile — the same cases
    promo_lab_tab._vs_text covers, split so the % reads big and the $ sits under it."""
    dollars = (f"{_money(s['vs_dollar'], signed=True)}/day in brand sales"
               if np.isfinite(s.get("vs_dollar", np.nan)) else "")
    if s["status"] == "upcoming":
        return "—", "not started"
    if not s["has_base"]:
        return "—", "no run-up days in the data"
    if not s["base_qual_pd"]:
        return "new", "offer did not exist before" + (f" · {dollars}" if dollars else "")
    if not np.isfinite(s["vs"]):
        return "—", dollars
    if s["vs"] > 3:
        return f"{s['base_qual_pd']:.1f} → {s['qual_pd']:.1f}/day", dollars
    return _pct(s["vs"], signed=True), dollars


def _store_bars(w: pd.DataFrame, keys, stores, accent: str) -> str:
    """Horizontal CSS bars: qualifying baskets per store for one promo."""
    by = w.groupby("store_key").qualifying_baskets.sum() if not w.empty else pd.Series(dtype=float)
    vals = [(k, float(by.get(k, 0.0))) for k in keys]
    top = max([v for _, v in vals] + [1.0])
    rows = []
    for k, v in vals:
        pct = max(2.0, v / top * 100) if v > 0 else 0.0
        name = stores.get(k, k)
        rows.append(
            f'<div class="tp-bar"><span title="{_esc(name)}">{_esc(ui.store_code(name) or name)}</span>'
            f'<span><span style="width:{pct:.0f}%;background:{accent};"></span></span>'
            f'<span>{_int(v)}</span></div>')
    return "".join(rows)


def _tile(label: str, value: str, sub: str | None = None, title: str | None = None) -> str:
    t = f' title="{html.escape(title, quote=True)}"' if title else ""
    return (f'<div class="tp-tile"{t}><small>{label}</small><b>{value}</b>'
            + (f'<em>{sub}</em>' if sub else "") + "</div>")


def _strip_row(s: dict, w: pd.DataFrame, keys, stores, accent: str) -> str:
    """One active promo as a wide boarding pass: who, the numbers, the stores."""
    takeover = s.get("takeover")
    tag = f"{_esc(s['brand'])} \u00b7 {_esc(MECHANIC_LABEL.get(s['mechanic'], s['mechanic']))}"
    if takeover:
        tag += f" \u00b7 part of the {_esc(takeover)} takeover"
    vs_head, vs_sub = _vs_split(s)
    tiles = "".join([
        _tile("Qualifying", _int(s["qualifying"]), f"{_int(s['qual_pd'])} a day" if s["days_in"] else None),
        _tile("Applied", _applied_cell(s), "of qualifying" if s["applied"] is not None else "tracked below"),
        _tile("Brand units", _int(s["units"])),
        _tile("Brand net", _money(s["net"])),
        _tile("Est. discount", _money(s["est"])),
        _tile(f"vs run-up ({s['base_days']}d)" if s.get("base_days") else "vs run-up",
              _esc(vs_head), _esc(vs_sub) if vs_sub else None, title=_base_help(s)),
    ])
    return (
        f'<div class="tp-row pl-card pl-active" style="--pl-tone:{accent};">'
        f'<div class="tp-who">'
        f'<div class="pl-card-top"><span class="pl-status"><i></i>Running</span>'
        f'<span>{_esc(_days_word(s))}</span></div>'
        f'<div class="pl-card-name">{_esc(s["name"])}</div>'
        f'<div class="pl-card-meta">{tag}</div>'
        f'<div class="pl-route"><span>{s["start"]:%b} {s["start"].day}</span><i></i>'
        f'<span>{s["end"]:%b} {s["end"].day}</span></div>'
        f'</div>'
        f'<div class="tp-tiles">{tiles}</div>'
        f'<div class="tp-stores"><small>Qualifying by store</small>{_store_bars(w, keys, stores, accent)}</div>'
        '</div>')


_STRIP_CSS = """
<style data-cb>
.tp-row.pl-card { display: grid; grid-template-columns: minmax(15rem, 1.45fr) minmax(0, 2.7fr) minmax(10rem, 1.1fr);
  align-items: stretch; margin: .35rem 0 .7rem; }
.tp-who { min-width: 0; padding: .75rem 1rem .75rem 1.05rem; }
.tp-who .pl-card-name { min-height: 0; }
.tp-tiles { min-width: 0; display: grid; align-content: center;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: .75rem 1.1rem; padding: .75rem 1.1rem; border-left: 1.5px dashed var(--rule, #D9CDB8); position: relative; }
.tp-tiles::before, .tp-tiles::after { content: ""; position: absolute; left: -8px; width: 14px; height: 14px;
  border-radius: 50%; background: var(--paper, #FBF6EA); box-shadow: inset 0 0 0 1px var(--rule, #D9CDB8); }
.tp-tiles::before { top: -8px; clip-path: inset(50% 0 0 0); }
.tp-tiles::after { bottom: -8px; clip-path: inset(0 0 50% 0); }
.tp-tile { min-width: 0; }
.tp-tile small, .tp-stores > small { display: block; font: 500 .62rem/1.3 var(--font-mono, 'IBM Plex Mono', monospace);
  letter-spacing: .05em; text-transform: uppercase; color: var(--muted, #74655A); white-space: nowrap; }
.tp-tile b { display: block; margin-top: .1rem; font: 600 1.12rem/1.2 var(--font-mono, 'IBM Plex Mono', monospace);
  letter-spacing: -.03em; color: var(--ink, #1D1512); white-space: nowrap; }
.tp-tile em { display: block; font: 400 .72rem/1.3 var(--font-body, 'Inter', sans-serif); font-style: normal; color: var(--body, #3D312B); }
.tp-tile[title] small { text-decoration: underline dotted var(--rule, #D9CDB8); text-underline-offset: 3px; cursor: help; }
.tp-stores { min-width: 0; padding: .75rem 1rem .75rem .9rem; border-left: 1px solid var(--rule, #D9CDB8); }
.tp-stores > small { margin-bottom: .25rem; }
.tp-bar { display: grid; grid-template-columns: 2.6rem 1fr 2.4rem; align-items: center; gap: .4rem;
  font: 500 .72rem/1.6 var(--font-mono, 'IBM Plex Mono', monospace); }
.tp-bar > span:first-child { color: var(--muted, #74655A); letter-spacing: .04em; }
.tp-bar > span:nth-child(2) { height: .5rem; border-radius: 3px; background: color-mix(in srgb, var(--rule, #D9CDB8) 60%, transparent); overflow: hidden; }
.tp-bar > span:nth-child(2) > span { display: block; height: 100%; border-radius: 3px; }
.tp-bar > span:last-child { color: var(--ink, #1D1512); text-align: right; font-weight: 600; }
@media (max-width: 1180px) {
  .tp-row.pl-card { grid-template-columns: minmax(12rem, 1fr) minmax(0, 2.2fr); }
  .tp-stores { grid-column: 1 / -1; border-left: 0; border-top: 1px solid var(--rule, #D9CDB8); }
}
@media (max-width: 760px) {
  .tp-row.pl-card { grid-template-columns: 1fr; }
  .tp-tiles { grid-template-columns: repeat(2, minmax(0, 1fr)); border-left: 0; border-top: 1.5px dashed var(--rule, #D9CDB8); }
  .tp-tiles::before, .tp-tiles::after { top: -8px; bottom: auto; }
  .tp-tiles::before { left: -8px; clip-path: inset(0 0 0 50%); }
  .tp-tiles::after { left: auto; right: -8px; clip-path: inset(0 50% 0 0); }
}
</style>
"""


# ---------------------------------------------------------------- the strip
def render_current_promos(q, keys, stores, table_exists=None, accent=None,
                          warn=None, bad=None, series=None) -> None:
    """Compact 'Promos running now' strip for the top of the Takeovers tab."""
    accent = accent or charts.color("accent")
    warn = warn or charts.color("warn")
    bad = bad or charts.color("bad")
    keys = [int(k) for k in (keys or list(stores))]
    st.markdown("##### Promos running now")
    if not _have_tables(table_exists):
        ui.empty("Promo tracking arrives with the next data refresh \u2014 the published file does not "
                 "carry the promo tables (dash_promo_*) yet. Run publish_promo.py after publish.py.",
                 title="No promo tracking yet")
        return
    defs, d, b = _load(q, keys)
    if defs.empty:
        ui.empty("No promos in the calendar yet \u2014 add one to promos.py.", title="No promos yet")
        return
    last = defs.last_day.max()
    active = defs[defs.status == "active"].sort_values("start", ascending=False)
    soon = defs[(defs.status == "upcoming")
                & (defs.start <= last + dt.timedelta(days=SOON_DAYS))].sort_values("start")

    how = ("Every offer in the calendar that is open at the selected stores, whichever programme it "
          "belongs to. <b>Qualifying</b> = the basket looks like the offer; <b>applied</b> = the price, "
          "or the till discount on the basket, shows the deal was given (an estimate); <b>vs run-up</b> = "
          "qualifying baskets a day against the clean days before the window — days under another offer "
          "on the same brand are left out (hover the tile for what was used) — with the brand's daily "
          f"sales change beside it. Data through "
          f"{last:%b} {last.day}. "
          'Open <b>Promo Lab</b> (beside Takeovers in the menu above) for the day-by-day view, '
          "goals and the designer.")
    st.caption(f"Every offer in the calendar that is open at the selected stores, whichever programme it "
               f"belongs to. Data through {last:%b} {last.day}.")
    _card_css()
    st.markdown(_STRIP_CSS, unsafe_allow_html=True)

    if active.empty:
        ui.empty("Nothing is running right now.", title="No promos running")
    for _, defn in active.iterrows():
        pid = defn.promo_id
        s = summarise(pid, d, b, defn)
        s["takeover"] = defn.takeover if isinstance(defn.takeover, str) and defn.takeover else None
        w = d[(d.promo_id == pid) & d.in_window]
        st.markdown(_strip_row(s, w, keys, stores, accent), unsafe_allow_html=True)

    if not soon.empty:
        bits = []
        for _, defn in soon.iterrows():
            n = (defn.start - last).days
            when = "tomorrow" if n == 1 else f"in {n} days"
            bits.append(f"<b>{_esc(defn['name'])}</b> ({defn.start:%b} {defn.start.day}, {when})")
        _note("Starting soon: " + " · ".join(bits) + ".")
    elif active.empty:
        _note(f"Nothing in the calendar starts in the next {SOON_DAYS} days either.")
    with st.expander("How to read these promo rows"):
        _note(how)


# ---------------------------------------------------------------- the offers
def _short(name: str, n: int = 28) -> str:
    return name if len(name) <= n else name[: n - 1].rstrip() + "…"


def _stacked_chart(offers: pd.DataFrame, d: pd.DataFrame, tk: dict, last: dt.date,
                   series: list[str], key: str) -> None:
    """Qualifying baskets per day, one stacked trace per offer, across the takeover."""
    tk_start, tk_end = pd.Timestamp(tk["start"]).date(), pd.Timestamp(tk["end"]).date()
    eff_end = min(tk_end, last)
    fig = go.Figure()
    drew = False
    for i, (_, o) in enumerate(offers.iterrows()):
        w = d[(d.promo_id == o.promo_id) & d.in_window]
        rows = w.groupby("day", as_index=False).agg(qualifying=("qualifying_baskets", "sum"),
                                                     store_baskets=("store_baskets", "sum"))
        rows = rows[rows.store_baskets > 0]
        colour = series[i % len(series)]
        if not rows.empty:
            drew = True
            fig.add_trace(go.Bar(
                x=pd.to_datetime(rows.day), y=rows.qualifying, name=_short(o["name"]),
                marker_color=colour,
                hovertemplate="%{x|%a %b %e}<br>%{y:,} qualifying<extra>" + _short(o["name"], 40) + "</extra>"))
        lo, hi = max(o.start, tk_start), min(o.end, tk_end)
        if lo <= hi:
            fig.add_vrect(x0=pd.Timestamp(lo) - pd.Timedelta(hours=12), x1=pd.Timestamp(hi) + pd.Timedelta(hours=12),
                          fillcolor=charts._rgba(colour, 0.07), line_width=0)
            if lo > tk_start:
                fig.add_vline(x=pd.Timestamp(lo) - pd.Timedelta(hours=12),
                              line=dict(color=charts.color("muted"), dash="dot", width=1))
            fig.add_annotation(x=pd.Timestamp(lo) + (pd.Timestamp(hi) - pd.Timestamp(lo)) / 2, y=1.02,
                               yref="paper", text=f"<b>{_esc(_short(o['name'], 34))}</b>", showarrow=False,
                               font=dict(size=11, color=colour), xanchor="center", yanchor="bottom")
    if not drew:
        ui.empty("No qualifying baskets to chart for these offers at the selected stores yet.")
        return
    fig.update_layout(barmode="stack", xaxis_title="", yaxis_title="Qualifying baskets per day",
                      legend=dict(orientation="h", yanchor="bottom", y=-0.25, xanchor="left", x=0,
                                  traceorder="normal"),
                      margin=dict(l=0, r=0, t=34, b=0))
    fig.update_xaxes(range=[pd.Timestamp(tk_start) - pd.Timedelta(hours=18),
                            pd.Timestamp(eff_end) + pd.Timedelta(hours=18)])
    charts.show(fig, key=key, kind="bar", margin=dict(l=0, r=0, t=34, b=0))


def _store_table(offers: pd.DataFrame, d: pd.DataFrame, keys, stores) -> pd.DataFrame:
    rows = []
    for _, o in offers.iterrows():
        w = d[(d.promo_id == o.promo_id) & d.in_window]
        g = w.groupby("store_key").agg(
            qualifying=("qualifying_baskets", "sum"), applied=("applied_baskets", "sum"),
            units=("matched_units", "sum"), net=("matched_net", "sum"), est=("est_discount", "sum"),
            nearmiss=("nearmiss_baskets", "sum"))
        for k in keys:
            r = g.loc[k] if k in g.index else None
            qual = float(r.qualifying) if r is not None else 0.0
            rows.append({
                "Offer": o["name"],
                "Store": stores.get(k, str(k)),
                "Qualifying": qual,
                "Applied %": (float(r.applied) / qual * 100) if (r is not None and qual and o.mechanic != "gwp"
                                                                 and pd.notna(r.applied)) else np.nan,
                "Brand units": float(r.units) if r is not None else 0.0,
                "Brand net $": round(float(r.net)) if r is not None else 0.0,
                "Est. discount $": round(float(r.est)) if r is not None else 0.0,
                "Near misses": float(r.nearmiss) if r is not None else 0.0,
            })
    return pd.DataFrame(rows)


def _offer_alerts(summaries: list[dict]) -> list[tuple[str, str]]:
    out = []
    for s in summaries:
        if s["status"] == "upcoming":
            continue
        if s["applied"] is not None and s["qualifying"] >= 10 and s["applied_pct"] < 0.7:
            verb = "show" if s["status"] == "active" else "showed"
            tail = (" Either the offer is not being rung every time, or these baskets bought the brand "
                    "without asking for it — worth a check at the till." if s["status"] == "active"
                    else " Worth a word with the team before the next offer on this brand.")
            out.append((f"<b>{_esc(s['name'])}</b>: only {_pct(s['applied_pct'])} of the "
                        f"{_int(s['qualifying'])} qualifying baskets {verb} the deal in the price or the "
                        f"till discount.{tail}", "a-bad"))
        if s["status"] == "active" and s["days_in"] >= 3 and s["last3_days"] >= 3 and s["last3"] == 0:
            out.append((f"<b>{_esc(s['name'])}</b>: no qualifying baskets in the last 3 days of a running "
                        "offer. Either it has stopped landing or the brand pattern in promos.py is wrong — "
                        "check both.", "a-bad"))
    return out


def render_takeover_offers(q, keys, stores, tk: dict, table_exists=None, accent=None,
                           warn=None, bad=None, series=None) -> None:
    """'Offers inside this takeover' for the selected takeover's detail view."""
    if not _have_tables(table_exists):
        return                                  # the strip above already said so
    accent = accent or charts.color("accent")
    warn = warn or charts.color("warn")
    bad = bad or charts.color("bad")
    keys = [int(k) for k in (keys or list(stores))]
    series = series or [accent, warn] + [charts.color(f"series-{i}") for i in (3, 5, 7, 9)]
    defs, d, b = _load(q, keys)
    if defs.empty:
        return
    offers = defs[defs.takeover.fillna("") == tk["name"]].sort_values("start")
    st.markdown("##### Offers inside this takeover")
    if offers.empty:
        ui.empty("No basket-detected offers are attached to this takeover in promos.py.",
                 title="No offers attached")
        return
    last = defs.last_day.max()
    n = len(offers)
    how = (f"{n} offer{'s' if n != 1 else ''} ran inside the {_esc(tk['name'])} window, read from the baskets "
          "(there are no promo codes in the sales data). <b>Qualifying</b> = the basket looks like the "
          "offer; <b>applied</b> = the price, or the till discount on the basket, shows the deal was "
          "given (an estimate). \"vs the N clean days before\" compares qualifying baskets a day with the "
          "run-up to each offer; days under another offer on the same brand are left out, so when the "
          "offers follow each other the comparison reaches back to before the first one (hover the label "
          "on a card for what was used).")

    st.caption(f"{n} offer{'s' if n != 1 else ''} ran inside the {tk['name']} window, read from the baskets "
               "(there are no promo codes in the sales data).")
    summaries = [summarise(defn.promo_id, d, b, defn) for _, defn in offers.iterrows()]
    _cards(summaries, accent, warn)
    with st.expander("How to read these cards"):
        _note(how)

    for html_, tone in _offer_alerts(summaries):
        _alert(html_, tone)

    st.markdown("###### Qualifying baskets a day, offer by offer")
    _stacked_chart(offers, d, tk, last, series, key=f"tko_stack_{tk['name']}")
    _note("One colour per offer, stacked, across the whole takeover; the dotted lines are where one "
          "offer hands over to the next. Days before the takeover are not shown. Gift offers count "
          "baskets holding the brand — the free item itself is tracked in the GWP section below.")

    st.markdown("###### Store by store")
    tbl = _store_table(offers, d, keys, stores)
    _df(tbl, {
        "Qualifying": st.column_config.NumberColumn(format="localized"),
        "Applied %": st.column_config.NumberColumn(format="%d%%"),
        "Brand units": st.column_config.NumberColumn(format="localized"),
        "Brand net $": st.column_config.NumberColumn(format="dollar"),
        "Est. discount $": st.column_config.NumberColumn(format="dollar"),
        "Near misses": st.column_config.NumberColumn(
            format="%d", help="Baskets one step short of the offer (one unit short, or under the spend bar)."),
    })
    _note("Applied % is blank for gift-with-purchase offers. "
          '<b>Promo Lab</b> (beside Takeovers in the menu above) has each offer day by day, who bought '
          "it and what else was in the basket.")
