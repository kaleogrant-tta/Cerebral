"""
frequency_tab.py -- the "Visit rhythm" section for cerebral_public.py.

How often customers come back, by store. Reads only the dash_freq_* tables
(built by publish_frequency.py) through the app's own q() helper, so it
inherits the read-only connection, the cache and the missing-table tolerance.
Aggregates only: no customer-level rows ever reach this module.

This view DESCRIBES visiting habits. It does not explain or forecast weekly
sales, and nothing in it should be worded as if it did (a "due back" index was
tested on the real data in Nov 2026 and did not track weekly baskets).

Wire into cerebral_public.py:

    def section_visit_rhythm():
        from frequency_tab import render_frequency
        render_frequency(q=q, keys=keys, stores=STORES, heading=heading,
                         table_exists=table_exists, howto=howto)

    NAV: ("Visit rhythm", "visit-rhythm", section_visit_rhythm)

The sidebar store picker decides the "focus": one store picked -> that store
next to the chain; several or all picked -> the chain, with the picked stores
in the tables and charts. Medians cannot be added up across stores, so a
multi-store pick is never blended into one number.
"""

from __future__ import annotations

import pandas as pd
import plotly.express as px
import streamlit as st

import charts
import ui

CHAIN = "All stores"
WEEKS_SHOWN = 52          # weekly charts show at most this many weeks
POOL_WEEKS = 4            # closed cohort weeks pooled for the first-timer card
SIZE_ORDER = ["1 unit", "2 units", "3-4 units", "5+ units"]


# ---------------------------------------------------------------- helpers
def _wide(fn, obj, **kw):
    """st.dataframe width API changed; support both builds."""
    try:
        return fn(obj, width="stretch", **kw)
    except TypeError:
        return fn(obj, use_container_width=True, **kw)


def _days(x):
    return "-" if pd.isna(x) else f"{x:.0f} days" if float(x).is_integer() else f"{x:.1f} days"


def _num(x, d=0):
    return "-" if pd.isna(x) else f"{x:,.{d}f}"


def _money(x):
    return "-" if pd.isna(x) else f"${x:,.0f}"


def _pct(x):
    return "-" if pd.isna(x) else f"{x * 100:.1f}%"


def _store_colors(stores):
    order = ["series-2", "series-3", "series-1", "series-7"]      # same order as events_tab.STORE_COLORS
    out = {name: charts.color(order[i % len(order)]) for i, (_, name) in enumerate(sorted(stores.items()))}
    out[CHAIN] = charts.color("muted")
    return out


def _named(df, stores):
    """Add a `store` name column; chain rows (store_key 0) become "All stores"."""
    if df.empty:
        return df.assign(store=pd.Series(dtype="object"))
    df = df.copy()
    df["store"] = df.store_key.map(lambda k: CHAIN if int(k) == 0 else stores.get(int(k), f"Store {int(k)}"))
    return df


def _last_weeks(df, n=WEEKS_SHOWN, col="week_start"):
    if df.empty:
        return df
    df = df.copy()
    df[col] = pd.to_datetime(df[col])
    keep = sorted(df[col].dropna().unique())[-n:]
    return df[df[col].isin(keep)]


def _week_label(row) -> str:
    return f"{int(row.iso_year)}-W{int(row.iso_week):02d}"


def _latest(df, store_key):
    """The newest row for one store, or None."""
    d = df[df.store_key == store_key]
    if d.empty:
        return None
    return d.sort_values("week_start").iloc[-1]


# ---------------------------------------------------------------- render
def render_frequency(q, keys, stores, heading=None, table_exists=None, howto=None, **_):
    """Render the Visit rhythm section.

    q             -- the app's cached query helper
    keys          -- selected store_key list from the sidebar
    stores        -- the STORES dict {store_key: name}
    heading       -- the app's heading() helper (optional)
    table_exists  -- the app's table_exists() helper (optional)
    howto         -- the app's howto() helper (optional)
    """
    H = heading or (lambda t, term=None: st.markdown(f"##### {t}"))
    S = lambda t: st.markdown(f"#### {t}")

    ui.section("Visit rhythm", kicker="Customers",
               blurb="How often customers come back to each store, how active the regulars are, "
                     "and whether first-timers return.")

    if table_exists and not table_exists("dash_freq_store_week"):
        ui.empty("The visit-rhythm tables are not in this data file yet. They arrive with the next "
                 "Monday refresh once `publish_frequency.py` is part of it.",
                 title="Visit rhythm is not published yet")
        return

    wk = q("SELECT * FROM dash_freq_store_week")
    if wk.empty:
        ui.empty("The visit-rhythm tables are empty in this data file.",
                 hint="Check the `publish_frequency.py` step of the Monday refresh.")
        return

    meta = q("SELECT * FROM dash_freq_meta")
    m = meta.iloc[0] if not meta.empty else {}
    min_n = int(m.get("min_customers", 25) or 25)
    win = int(m.get("window_weeks", 26) or 26)
    ret_days = int(m.get("return_days", 30) or 30)
    next_days = int(m.get("next_days", 60) or 60)
    reg_min = int(m.get("regular_min_visits", 3) or 3)

    keys = [int(k) for k in (keys or [])]
    all_picked = (not keys) or len(keys) >= len(stores)
    focus = keys[0] if len(keys) == 1 else 0
    focus_name = stores.get(focus, CHAIN) if focus else CHAIN
    shown = sorted(stores) if all_picked else sorted(keys)        # stores in tables and bar charts
    colors = _store_colors(stores)
    order = [stores[k] for k in sorted(stores)] + [CHAIN]

    if howto:
        howto("visit_rhythm")
    st.caption(
        "**This page describes visiting habits. It does not explain or forecast weekly sales.** "
        "We tested whether counting customers who are \"due back\" tracks week-to-week baskets, "
        "and it did not, so no such index is shown. Use these numbers to watch how habits drift "
        "over months, not to account for last week.")
    st.caption(
        f"A visit is one customer at one store on one day (several receipts the same day count once; "
        f"returns are left out). Any number built from fewer than {min_n} customers is withheld and shows "
        f"as a dash or a gap. Counts of \"new\" customers are approximate: some people start under one "
        f"record and are merged onto their loyalty ID later.")
    if not all_picked and len(keys) > 1:
        st.caption("Several stores are picked, so the cards show all stores together (a median cannot be "
                   "added up across stores). Pick a single store to see its cards next to the chain's.")

    wk = _named(wk, stores)
    wk["week_start"] = pd.to_datetime(wk.week_start)
    reg = _named(q("SELECT * FROM dash_freq_regulars"), stores)
    if not reg.empty:
        reg["week_start"] = pd.to_datetime(reg.week_start)
    nc = _named(q("SELECT * FROM dash_freq_newcomer"), stores)
    if not nc.empty:
        nc["week_start"] = pd.to_datetime(nc.week_start)
        nc["accruing"] = nc.accruing.fillna(False).astype(bool)

    # ---- headline ---------------------------------------------------------
    def _pooled(store_key):
        """First-timer return over the last few closed cohort weeks: (any, same, newcomers)."""
        if nc.empty:
            return None
        d = nc[(nc.store_key == store_key) & ~nc.accruing].sort_values("week_start").tail(POOL_WEEKS)
        n = d.newcomers.sum()
        if d.empty or not n:
            return None
        return d.back_30d_any.sum() / n, d.back_30d_same.sum() / n, int(n), len(d)

    def _vs(text):
        return None if focus == 0 else f"All stores: {text}"

    f_wk, c_wk = _latest(wk, focus), _latest(wk, 0)
    f_rg = _latest(reg, focus) if not reg.empty else None
    c_rg = _latest(reg, 0) if not reg.empty else None
    f_nc, c_nc = _pooled(focus), _pooled(0)
    wk_lbl = _week_label(f_wk) if f_wk is not None else (_week_label(c_wk) if c_wk is not None else "")
    withheld = f"withheld (under {min_n} customers)"
    reg_weeks = int(f_rg.weeks_in_window) if f_rg is not None else win

    # Days between visits: prefer the steadier figure (returns within the cap, pooled over
    # the trailing window); fall back for a data file built before those columns existed.
    has_26w, has_90 = "median_gap_days_26w" in wk.columns, "median_gap_days_90" in wk.columns
    gap_cap = int(m.get("gap_cap_days", 90) or 90) if len(meta) else 90
    week_col = "median_gap_days_90" if has_90 else "median_gap_days"

    def _gap(row):
        for c in ("median_gap_days_26w", "median_gap_days_90", "median_gap_days"):
            if c in row.index and pd.notna(row[c]):
                return row[c]
        return None

    if has_26w:
        gap_basis = f"last {win} weeks, returns within {gap_cap} days"
        gap_help = (f"Over the last {win} complete weeks, of the visits by customers who had been in during "
                    f"the previous {gap_cap} days, half came back sooner than this many days after their "
                    f"previous visit (to any store) and half later. Returns after more than {gap_cap} days "
                    f"are a long absence, not part of the usual rhythm, and are counted separately below. "
                    f"First-ever visits are left out.")
    else:
        gap_basis = f"week {wk_lbl}" if wk_lbl else None
        gap_help = ("Of the visits in the latest complete week by customers who had been in before, "
                    "half came back sooner than this many days after their previous visit (to any store) "
                    "and half later. First-ever visits have no previous visit and are left out.")

    cards = [
        ui.kpi(f"Typical days between visits, {focus_name}",
               _days(_gap(f_wk)) if f_wk is not None else None,
               note=" \u00b7 ".join(x for x in (
                   gap_basis,
                   _vs(_days(_gap(c_wk))) if c_wk is not None else None,
                   withheld if f_wk is None else None) if x),
               help=gap_help),
        ui.kpi(f"Visits per regular, last {reg_weeks} weeks",
               _num(f_rg.avg_visits, 1) if f_rg is not None else None,
               note=" \u00b7 ".join(x for x in (
                   f"{_money(f_rg.avg_spend)} spent per regular" if f_rg is not None else withheld,
                   _vs(f"{_num(c_rg.avg_visits, 1)} visits, {_money(c_rg.avg_spend)}") if c_rg is not None else None)
                   if x),
               help=f"A regular is a customer with {reg_min} or more visits to this store in the last "
                    f"{reg_weeks} complete weeks. This is their average number of visits and average net "
                    f"spend at this store over those weeks."),
        ui.kpi("Regulars who shop weekly or more",
               _pct(f_rg.weekly_plus_share) if f_rg is not None else None,
               note=" \u00b7 ".join(x for x in (
                   f"of {int(f_rg.regulars):,} regulars" if f_rg is not None else withheld,
                   _vs(_pct(c_rg.weekly_plus_share)) if c_rg is not None else None) if x),
               help=f"Share of regulars with at least one visit per week on average over the window "
                    f"({reg_weeks} or more visits in {reg_weeks} weeks)."),
        ui.kpi(f"First-timers back within {ret_days} days",
               _pct(f_nc[0]) if f_nc else None,
               note=" \u00b7 ".join(x for x in (
                   f"same store {_pct(f_nc[1])}" if f_nc else withheld,
                   f"last {f_nc[3]} closed weeks, about {f_nc[2]:,} newcomers" if f_nc else None,
                   _vs(_pct(c_nc[0])) if c_nc else None) if x),
               help=f"Of customers whose first-ever visit was at this store, the share who visited any "
                    f"TTA store again within {ret_days} days. Pooled over the most recent weeks whose "
                    f"{ret_days}-day window has fully closed; newer weeks are still accruing."),
    ]
    ui.kpi_row(cards, columns=4)
    st.caption("How to read the cards: each one is a habit measured on customers we can follow, for "
               f"{focus_name}. They do not say why a number is what it is, and a difference between "
               "stores is a difference in who shops there as much as in how the store performs.")

    st.divider()

    # ---- median days between visits, over time ----------------------------
    S("Days between visits, week by week")
    g = _last_weeks(wk[wk[week_col].notna()])
    if g.empty:
        ui.empty(f"No week has {min_n} returning customers yet, so there is no median to show.")
    else:
        y_label = (f"Median days since previous visit (returns within {gap_cap} days)" if has_90
                   else "Median days since previous visit")
        fig = px.line(g.sort_values(["store", "week_start"]), x="week_start", y=week_col,
                      color="store", color_discrete_map=colors, category_orders={"store": order},
                      labels={week_col: y_label, "week_start": "", "store": ""})
        fig.update_traces(selector=dict(name=CHAIN), line=dict(dash="dot"))
        fig.update_yaxes(rangemode="tozero")
        charts.show(fig, key="freq_gap", kind="line")
        note = ("Each point: for that week's visits by customers who had been in before, the middle "
                "number of days since their previous visit to any store. A lower line means that store's "
                "returning visitors had been in more recently. "
                + (f"Returns after more than {gap_cap} days are left out here, because one long-absent "
                   f"customer coming back says nothing about how often active customers visit; the table "
                   f"below shows how many there were. " if has_90 else "")
                + "It leaves out first-ever visits, says "
                "nothing about customers who did not come that week, and does not tell you how busy "
                "the week was.")
        first_day = pd.to_datetime(m.get("first_day")) if len(meta) else pd.NaT
        if pd.notna(first_day) and g.week_start.min() < first_day + pd.Timedelta(weeks=26):
            note += (" The data starts on " + ui.fmt_day(first_day, year=True) + ": in the first months "
                     "nobody has a long history yet, so early gaps look shorter than they really are.")
        st.caption(note)
        latest = wk[wk.week_start == wk.week_start.max()]
        latest = latest[latest.store_key.isin(shown + [0])].sort_values("store_key")
        with st.expander(f"Latest week in numbers ({wk_lbl})"):
            _wide(st.dataframe, pd.DataFrame({
                "Store": latest.store,
                "Visits": latest.visits.map(_num),
                "Customers": latest.customers.map(_num),
                **({f"Median days, returns within {gap_cap} days": latest.median_gap_days_90.map(_days),
                    f"Same, pooled over {win} weeks": latest.median_gap_days_26w.map(_days),
                    f"Returning visits after {gap_cap}+ days": latest.long_gap_share.map(_pct)}
                   if has_26w else {}),
                "Median days, every returning visit": latest.median_gap_days.map(_days),
                "Visits that were a first-ever visit": latest.first_visit_share.map(_pct),
            }), hide_index=True)
            st.caption("\"All stores\" treats the four stores as one shop, so a customer who visits two "
                       "stores on one day counts once there; it is slightly less than the stores added up.")

    st.divider()

    # ---- regulars ---------------------------------------------------------
    S("How active the regulars are")
    if reg.empty:
        ui.empty(f"No store has {min_n} regulars in the window yet, or the data is younger than 13 weeks.")
    else:
        last_reg = reg[reg.week_start == reg.week_start.max()]
        last_reg = last_reg[last_reg.store_key.isin(shown + [0])].sort_values("store_key")
        r0 = last_reg.iloc[0]
        H(f"Regulars over the {int(r0.weeks_in_window)} weeks to {ui.fmt_day(r0.window_end, year=True)}")
        _wide(st.dataframe, pd.DataFrame({
            "Store": last_reg.store,
            "Regulars": last_reg.regulars.map(_num),
            "Share of the store's customers": (last_reg.regulars / last_reg.customers).map(_pct),
            "Visits per regular": last_reg.avg_visits.map(lambda x: _num(x, 1)),
            "Spend per regular": last_reg.avg_spend.map(_money),
            "Weekly or more": last_reg.weekly_plus_share.map(_pct),
        }), hide_index=True)
        st.caption(
            f"A regular is anyone with {reg_min} or more visits to that store in the window; visits and "
            f"spend are per regular, at that store, over the whole window (not per week). \"Weekly or more\" "
            f"means at least one visit per week on average. The \"All stores\" row counts a customer's visits "
            f"across all four stores, so it is not an average of the rows above. This does not show whether "
            f"regulars are being won or lost; a store can score high simply because its occasional "
            f"shoppers are few.")
        g = _last_weeks(reg)
        if g.week_start.nunique() > 1:
            H("Visits per regular, each week looking back over the same window")
            fig = px.line(g.sort_values(["store", "week_start"]), x="week_start", y="avg_visits",
                          color="store", color_discrete_map=colors, category_orders={"store": order},
                          labels={"avg_visits": "Visits per regular", "week_start": "", "store": ""})
            fig.update_traces(selector=dict(name=CHAIN), line=dict(dash="dot"))
            charts.show(fig, key="freq_reg", kind="line")
            st.caption(
                f"Each point looks back over the {win} weeks ending that week (fewer while the data is younger than that), so neighbouring points share "
                f"most of their data and the line moves slowly by design. Read the direction over a couple "
                f"of months; a one-week wiggle means nothing.")

    st.divider()

    # ---- first-timers -----------------------------------------------------
    S(f"Do first-timers come back within {ret_days} days?")
    if nc.empty:
        ui.empty(f"No week has {min_n} first-time customers at a store yet.")
    else:
        closed = nc[~nc.accruing]
        n_open = int(nc[(nc.store_key == focus) & nc.accruing].week_start.nunique())
        g = _last_weeks(closed)
        if g.empty:
            ui.empty(f"No cohort week has a full {ret_days} days of follow-up yet.")
        else:
            fig = px.line(g.sort_values(["store", "week_start"]), x="week_start", y="rate_30d_any",
                          color="store", color_discrete_map=colors, category_orders={"store": order},
                          labels={"rate_30d_any": f"Back within {ret_days} days (any store)",
                                  "week_start": "Week of first visit", "store": ""})
            fig.update_traces(selector=dict(name=CHAIN), line=dict(dash="dot"))
            fig.update_yaxes(tickformat=".0%", rangemode="tozero")
            charts.show(fig, key="freq_new", kind="line")
        st.caption(
            f"Each point is one week's first-time customers at a store and the share who visited any TTA "
            f"store again within {ret_days} days. Only weeks whose {ret_days}-day window has fully closed "
            f"are drawn"
            + (f"; the {n_open} newest week{'s are' if n_open != 1 else ' is'} still accruing and left off"
               if n_open else "")
            + ". Weekly groups are small, so single weeks jump around: look at the level over a quarter. "
              "A first-timer is the first time we see that customer record, which is not always the "
              "person's true first visit, and tourists who never could return are in the base.")
        d = nc[nc.store_key == focus].sort_values("week_start").tail(10).iloc[::-1]
        if not d.empty:
            H(f"Recent first-visit weeks, {focus_name}")
            _wide(st.dataframe, pd.DataFrame({
                "Week of first visit": [_week_label(r) for r in d.itertuples()],
                "First-timers (approx.)": d.newcomers.map(_num),
                f"Back within {ret_days} days, any store":
                    [("still accruing" if a else _pct(v)) for a, v in zip(d.accruing, d.rate_30d_any)],
                f"Back within {ret_days} days, same store":
                    [("still accruing" if a else _pct(v)) for a, v in zip(d.accruing, d.rate_30d_same)],
            }), hide_index=True)
            st.caption(f"\"Still accruing\" means fewer than {ret_days} days have passed since the end of "
                       f"that week, so a rate now would be too low; it is filled in once the window closes.")

        # by first category
        cat = _named(q("SELECT * FROM dash_freq_newcomer_cat"), stores)
        cf = cat[cat.store_key == focus].sort_values("rate_30d_any", ascending=False) if not cat.empty else cat
        if cf.empty:
            st.caption("Return by what first-timers bought first is not available for "
                       f"{focus_name} (too few first-timers per category, or the data file has no "
                       "category split).")
        else:
            r0 = cf.iloc[0]
            H(f"By what they bought first, {focus_name}")
            L, R = st.columns([3, 2])
            with L:
                fig = px.bar(cf.iloc[::-1], x="rate_30d_any", y="first_category", orientation="h",
                             labels={"rate_30d_any": f"Back within {ret_days} days (any store)",
                                     "first_category": ""})
                fig.update_traces(marker_color=charts.color("accent"))
                fig.update_xaxes(tickformat=".0%", rangemode="tozero")
                charts.show(fig, key="freq_cat", kind="bar")
            with R:
                _wide(st.dataframe, pd.DataFrame({
                    "First basket was mostly": cf.first_category,
                    "First-timers": cf.newcomers.map(_num),
                    "Back, any store": cf.rate_30d_any.map(_pct),
                    "Back, same store": cf.rate_30d_same.map(_pct),
                }), hide_index=True)
            st.caption(
                f"First-timers from {ui.fmt_day(r0.window_start, year=True)} to "
                f"{ui.fmt_day(r0.window_end, year=True)} (weeks with a closed {ret_days}-day window), grouped "
                f"by the category that made up most of their first visit's spend. This shows who tends to "
                f"come back, not what makes them come back: people who start with flower may simply be "
                f"more regular users, so steering a newcomer to another category would not change their "
                f"habit. Categories with fewer than {min_n} first-timers are left out.")

    st.divider()

    # ---- basket size ------------------------------------------------------
    S("Days to the next visit, by basket size")
    bs = _named(q("SELECT * FROM dash_freq_by_size"), stores)
    bs = bs[bs.store_key.isin(shown + [0])] if not bs.empty else bs
    if bs.empty:
        ui.empty(f"Not enough history yet: this needs visits that are at least {next_days} days old.")
    else:
        r0 = bs.iloc[0]
        g = bs[bs.median_days_to_next.notna()].sort_values(["band_order", "store_key"])
        if not g.empty:
            fig = px.bar(g, x="size_band", y="median_days_to_next", color="store", barmode="group",
                         color_discrete_map=colors,
                         category_orders={"store": order, "size_band": SIZE_ORDER},
                         labels={"median_days_to_next": "Median days to next visit", "size_band": "Units in the visit",
                                 "store": ""})
            charts.show(fig, key="freq_size", kind="bar")
        fb = bs[bs.store_key == focus].sort_values("band_order")
        if not fb.empty:
            _wide(st.dataframe, pd.DataFrame({
                f"Units in the visit ({focus_name})": fb.size_band,
                "Visits": fb.visits.map(_num),
                f"Followed by another visit within {next_days} days": fb.back_60d_share.map(_pct),
                "Median days to that next visit": fb.median_days_to_next.map(_days),
            }), hide_index=True)
        st.caption(
            f"Visits from {ui.fmt_day(r0.window_start, year=True)} to {ui.fmt_day(r0.window_end, year=True)}, "
            f"grouped by how many units were bought that day. The median is over visits that were followed "
            f"by another visit (any store) within {next_days} days; the table also gives the share that were. "
            f"Rule: only visits at least {next_days} days old are counted, because newer ones have not had "
            f"time to show a late return and would make every gap look shorter. Where bigger baskets are followed "
            f"by a longer wait, that is a stock-up pattern; it does not mean selling someone more will keep them away, "
            f"and it says nothing about total spend over the period.")


render = render_frequency
