"""
retention_tab.py -- the Retention tab for cerebral_public.py.

Reads only dash_retention_* through the app's q() helper.

Wire in:

    from retention_tab import render_retention
    ...
    with t_retention:
        render_retention(q=q, keys=keys, stores=STORES,
                         heading=heading, table_exists=table_exists)

NOTE ON FILTERS
---------------
Retention deliberately ignores the weeks slider. A customer's repeat rate is
a property of their whole history, not of a 26-week window: slice it and a
customer whose second order falls outside the window reads as never having
returned. The store filter DOES apply, on the store of the FIRST order.

IDENTITY SCOPE
--------------
publish_retention now writes every table twice, tagged with id_scope, so
EVERY query here must filter on it or the two populations stack and each
figure doubles.

    resolved  customers with a confirmed identity only
    bounded   plus name-hash keys carrying exactly one basket

A name hash can collapse several people into one record, which invents
repeat visits - hence 'resolved'. But a hash with ONE basket cannot fake a
repeat, and those customers are real one-timers. Dropping them removes only
non-repeaters from the denominator, so 'resolved' overstates repeat rate.
'bounded' is the lower bound and the default; the truth is between them.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import plotly.express as px
import streamlit as st
import charts
import heat
import ui

from heat import show_heat, matrix_heat

DAYS_PER_MONTH = 30.44

CHANNEL_ORDER = ["In-Store", "Delivery", "Non-Stop"]


def _channel_colors():
    """Channel colours from the shared chart palette (theme.css)."""
    return {
        "In-Store": charts.color("series-1"),
        "Delivery": charts.color("series-3"),
        "Non-Stop": charts.color("series-2"),
    }


def _rgb(name):
    h = charts.color(name).lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _mix(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _heat_palettes():
    """Table tints on the Departures palette, registered with heat.py under
    their own names (the stock blue / green ramps are left alone). Light end
    is the card colour so low values sit flat on the page."""
    card = _rgb("card")
    for name, tok in (("dep-data", "accent"), ("dep-alt", "series-3"),
                      ("dep-cost", "bad"), ("dep-quiet", "muted")):
        dark = _rgb(tok)
        heat.PALETTES[name] = (_mix(card, dark, .06),
                               _mix(card, dark, .62 if tok == "muted" else .85))


GAP_ORDER = ["0-7 days", "8-14 days", "15-30 days",
             "31-60 days", "61-90 days", "90+ days"]


def _money(x):
    return "-" if pd.isna(x) else f"${x:,.0f}"


def _money2(x):
    return "-" if pd.isna(x) else f"${x:,.2f}"


def _pct(x):
    return "-" if pd.isna(x) else f"{x * 100:.1f}%"


def _num(x, d=1):
    return "-" if pd.isna(x) else f"{x:,.{d}f}"


def _day(v):
    """'2 Mar 2026' from a date / timestamp / string; the raw value if it
    will not parse."""
    try:
        t = pd.to_datetime(v)
        return f"{t.day} {t:%b %Y}"
    except Exception:
        return str(v)


def _wide(fn, obj, **kw):
    try:
        return fn(obj, width="stretch", **kw)
    except TypeError:
        return fn(obj, use_container_width=True, **kw)


def _order(df, col="first_channel"):
    if df.empty:
        return df
    present = [c for c in CHANNEL_ORDER if c in set(df[col])]
    extra = [c for c in df[col].dropna().unique() if c not in CHANNEL_ORDER]
    return df.set_index(col).loc[present + extra].reset_index()


def _derive(df):
    if df.empty:
        return df
    d = df.copy()
    cu = pd.to_numeric(d.customers, errors="coerce").replace(0, np.nan)
    d["ltv"] = d.revenue / cu
    d["aov"] = d.revenue / pd.to_numeric(d.orders,
                                         errors="coerce").replace(0, np.nan)
    d["orders_per_cust"] = d.orders / cu
    d["repeat_rate"] = d.repeaters / cu
    d["sticky_rate"] = d.sticky / cu
    d["cust_share"] = d.customers / d.customers.sum()
    d["rev_share"] = d.revenue / d.revenue.sum()
    if "avg_lifespan_days" in d:
        d["lifespan_months"] = d.avg_lifespan_days / DAYS_PER_MONTH
    if "avg_gap_days" in d:
        d["freq_months"] = d.avg_gap_days / DAYS_PER_MONTH
    return d


SCOPE_LABELS = {
    "bounded": "Include one-time unmatched customers",
    "resolved": "Confirmed identities only",
}


def _scopes(q):
    """Which id_scope values the published file carries.

    Returns [] for a file built before scopes existed, in which case every
    query below runs unfiltered exactly as it used to.
    """
    try:
        df = q("SELECT DISTINCT id_scope FROM dash_retention_meta")
        return [x for x in df.id_scope.tolist() if x]
    except Exception:
        return []


def _where(scope, extra=None):
    """Scope predicate, plus an optional extra condition."""
    parts = ([f"id_scope = '{scope}'"] if scope else []) + \
            ([extra] if extra else [])
    return (" WHERE " + " AND ".join(parts)) if parts else ""


def render_retention(q, keys, stores, heading=None, table_exists=None,
                     howto=None):
    """Render the Retention tab. See module docstring for wiring."""
    H = heading or (lambda t, term=None: st.markdown(f"##### {t}"))

    if table_exists and not table_exists("dash_retention_summary"):
        ui.empty("Retention tables have not been published yet. Run "
                 "`publish.py` after adding `build_retention(con)`.")
        return

    S = lambda t: st.markdown(f"#### {t}")      # section heading (H = table / chart title)
    _heat_palettes()
    CHANNEL_COLORS = _channel_colors()
    ui.section("Retention", kicker="Customers",
               blurb="Who comes back after a first order, how soon, and "
                     "what they are worth, by the channel they first "
                     "bought on.")

    all_stores = not keys or len(keys) == len(stores)
    if howto:
        howto("retention")

    # ---- identity scope -------------------------------------------------
    # Two populations are published. Which one is on screen changes every
    # number below, so it is a visible control rather than a silent default.
    scopes = _scopes(q)
    scope = None
    if len(scopes) > 1:
        order = [s_ for s_ in ("bounded", "resolved") if s_ in scopes]
        order += [s_ for s_ in scopes if s_ not in order]
        scope = st.radio(
            "Which customers to count",
            order,
            format_func=lambda s_: SCOPE_LABELS.get(s_, s_),
            horizontal=True, key="ret_scope",
        )
    elif scopes:
        scope = scopes[0]

    meta = q(f"SELECT * FROM dash_retention_meta{_where(scope)}")
    who = None          # the "who is counted" note, shown under the headline
    if not meta.empty:
        m = meta.iloc[0]
        share = m.customers / max(m.all_customers, 1)
        base = (f"Based on {int(m.customers):,} customers "
                f"({share * 100:.0f}% of all transacting customers), "
                f"{_day(m.cov_start)} to {_day(m.cov_end)}. ")
        excl = m.get("excluded_multi_hash")
        tail = (
            "Customers matched only on name are excluded \u2014 common names "
            "collapse several people into one record and would invent "
            "repeat visits."
            if scope == "resolved" else
            "Includes name-matched customers with a single purchase: one "
            "basket cannot invent a repeat visit, and leaving them out drops "
            "genuine one-timers from the denominator, which flatters the "
            "repeat rate."
        )
        if excl is not None and not pd.isna(excl):
            tail += (f" Still excluded: {int(excl):,} name-matched records "
                     f"with several purchases, which may be more than one "
                     f"person.")
        st.caption(base)
        who = [tail]
        if len(scopes) > 1:
            who.append(
                "The true figures sit between the two views: one omits real "
                "one-time customers, the other may merge distinct people. "
                "Neither is wrong \u2014 compare like with like over time."
            )

    if all_stores:
        summ = _derive(_order(q(
            f"SELECT * FROM dash_retention_summary{_where(scope)}")))
    else:
        # Rebuild the headline from the cohort table for the chosen stores.
        ks = ",".join(str(k) for k in keys)
        coh = q("SELECT * FROM dash_retention_cohort"
                + _where(scope, f"first_store IN ({ks})"))
        if coh.empty:
            ui.empty("No retention data for the selected stores.")
            return
        summ = _derive(_order(
            coh.groupby("first_channel", as_index=False)
            .agg(customers=("customers", "sum"), orders=("orders", "sum"),
                 revenue=("revenue", "sum"), repeaters=("repeaters", "sum"),
                 sticky=("sticky", "sum"),
                 lifespan_days=("lifespan_days", "sum"))))
        summ["avg_lifespan_days"] = summ.lifespan_days / summ.customers
        summ["lifespan_months"] = summ.avg_lifespan_days / DAYS_PER_MONTH
        st.caption("Store view: customers are attributed to the store of "
                   "their **first** order.")

    if summ.empty:
        ui.empty("No retention data published.")
        return

    # ---- headline ------------------------------------------------------
    # "place a 2nd order" says what the number is, so it is a note, not a change.
    ui.kpi_row([
        ui.kpi(r.first_channel, _pct(r.repeat_rate),
               note=f"place a 2nd order \u00b7 {r.customers:,.0f} customers "
                    f"\u00b7 {_money(r.ltv)} each",
               help="Share of customers acquired on this channel who ever "
                    "ordered again.")
        for _, r in summ.iterrows()])
    if who:
        with st.expander("Who is counted, and why"):
            for para in who:
                st.markdown(para)

    st.divider()

    # ---- the CRO table -------------------------------------------------
    S("Retention by first-order channel")
    disp = pd.DataFrame({
        "First channel": summ.first_channel,
        "Customers": summ.customers,
        "% of customers": summ.cust_share,
        "Revenue": summ.revenue,
        "% of revenue": summ.rev_share,
        "Historical LTV": summ.ltv,
        "Average order": summ.aov,
        "Avg lifespan (mo)": summ.get("lifespan_months",
                                      pd.Series(dtype=float)),
        "Order freq (mo)": summ.get("freq_months", pd.Series(dtype=float)),
        "Orders per customer": summ.orders_per_cust,
        "Repeat rate": summ.repeat_rate,
        "Sticky rate (5+)": summ.sticky_rate,
    })
    show_heat(
        st, disp,
        shading={"% of customers": "dep-quiet", "% of revenue": "dep-quiet",
                 "Historical LTV": "dep-alt", "Average order": "dep-quiet",
                 "Avg lifespan (mo)": "dep-quiet", "Order freq (mo)": "dep-quiet",
                 "Orders per customer": "dep-quiet",
                 "Repeat rate": "dep-data", "Sticky rate (5+)": "dep-data"},
        fmt={"Customers": "{:,.0f}", "% of customers": "{:.0%}",
             "Revenue": "${:,.0f}", "% of revenue": "{:.0%}",
             "Historical LTV": "${:,.0f}", "Average order": "${:,.2f}",
             "Avg lifespan (mo)": "{:.1f}", "Order freq (mo)": "{:.1f}",
             "Orders per customer": "{:.1f}",
             "Repeat rate": "{:.0%}", "Sticky rate (5+)": "{:.0%}"},
        # a shorter gap between orders is the better outcome
        reverse=("Order freq (mo)",))

    if {"gap_p25", "gap_p75"} <= set(summ.columns) and all_stores:
        g = pd.DataFrame({
            "First channel": summ.first_channel,
            "25th percentile": summ.gap_p25,
            "Median": summ.gap_p50,
            "75th percentile": summ.gap_p75,
        })
        H("Days until the next order")
        show_heat(st, g,
                  shading={"25th percentile": "dep-quiet", "Median": "dep-quiet",
                           "75th percentile": "dep-quiet"},
                  fmt={c: "{:,.0f} days" for c in
                       ("25th percentile", "Median", "75th percentile")},
                  reverse=("25th percentile", "Median", "75th percentile"),
                  axis="table")

    st.caption(
        "**Repeat rate** is the share who ever placed a second order. "
        "**Sticky rate** is the share reaching five or more. **Lifespan** is "
        "first order to last, so it is bounded by how long we have observed "
        "each customer \u2014 see the cohort view below for a like-for-like "
        "comparison."
    )

    st.divider()

    # ---- first three baskets -------------------------------------------
    if not table_exists or table_exists("dash_retention_sequence"):
        seq = q(f"SELECT * FROM dash_retention_sequence"
                f"{_where(scope)} ORDER BY seq")
        if not seq.empty:
            S("The first three baskets")
            base = (seq[seq.seq == 1].set_index("first_channel")
                    .customers.to_dict())
            seq["survival"] = seq.apply(
                lambda r: r.customers / base.get(r.first_channel, np.nan),
                axis=1)

            L, R = st.columns(2)
            with L:
                piv = seq.pivot(index="first_channel", columns="seq_label",
                                values="survival")
                piv = piv.reindex([c for c in CHANNEL_ORDER
                                   if c in piv.index])
                H("Share of customers reaching each basket")
                matrix_heat(st, piv.rename_axis("First channel"),
                            fmt="{:.1%}", palette="dep-data")
            with R:
                piv2 = seq.pivot(index="first_channel", columns="seq_label",
                                 values="avg_value")
                piv2 = piv2.reindex([c for c in CHANNEL_ORDER
                                     if c in piv2.index])
                H("Average basket value")
                matrix_heat(st, piv2.rename_axis("First channel"),
                            fmt="${:,.2f}", palette="dep-alt")

            gaps = seq[seq.seq > 1]
            if not gaps.empty:
                piv3 = gaps.pivot(index="first_channel", columns="seq_label",
                                  values="median_days_since_prev")
                piv3 = piv3.reindex([c for c in CHANNEL_ORDER
                                     if c in piv3.index])
                H("Median days since the previous basket")
                matrix_heat(st, piv3.rename_axis("First channel"),
                            fmt="{:,.0f}", palette="dep-quiet", reverse=True)

            fig = px.bar(seq, x="seq_label", y="survival",
                         color="first_channel", barmode="group",
                         color_discrete_map=CHANNEL_COLORS,
                         labels={"survival": "Share reaching this basket",
                                 "seq_label": ""},
                         category_orders={"first_channel": CHANNEL_ORDER})
            fig.update_yaxes(tickformat=charts.fmt_pct())
            charts.show(fig, key="ret_seq", kind="bar")

            st.caption(
                "The drop from basket 1 to basket 2 is the single biggest "
                "leak in the funnel. Everything after it is comparatively "
                "gentle \u2014 a customer who returns once tends to keep "
                "returning."
            )

    st.divider()

    # ---- rolling six-month visit frequency ------------------------------
    if not table_exists or table_exists("dash_retention_rolling"):
        roll = q(f"SELECT * FROM dash_retention_rolling"
                 f"{_where(scope)} ORDER BY month")
        if not roll.empty:
            S("Visits per customer, rolling six months")
            roll["month"] = pd.to_datetime(roll.month)
            roll["visits_per_cust"] = roll.visits / \
                roll.customers.replace(0, np.nan)
            roll["repeat_rate"] = roll.repeat_customers / \
                roll.customers.replace(0, np.nan)

            full = st.checkbox(
                "Only months with a full six-month lookback", value=True,
                key="ret_roll_full",
                help="Early months cannot look back six months, so their "
                     "visit counts are mechanically low.")
            r = roll[roll.window_months >= 6] if full else roll

            if r.empty:
                ui.empty("No months yet have a full six-month lookback.")
            else:
                metric = st.radio(
                    "Show", ["Visits per customer", "Active customers",
                             "Share visiting twice or more"],
                    horizontal=True, key="ret_roll_metric")
                ycol = {"Visits per customer": "visits_per_cust",
                        "Active customers": "customers",
                        "Share visiting twice or more": "repeat_rate"}[metric]

                fig = px.line(r.sort_values("month"), x="month", y=ycol,
                              color="first_channel",
                              color_discrete_map=CHANNEL_COLORS,
                              labels={ycol: metric, "month": ""},
                              category_orders={"first_channel":
                                               CHANNEL_ORDER})
                if ycol == "repeat_rate":
                    fig.update_yaxes(tickformat=charts.fmt_pct())
                charts.show(fig, key="ret_rolling", kind="line")

                latest = r[r.month == r.month.max()]
                if not latest.empty:
                    st.caption(
                        f"Six months to {r.month.max():%b %Y}, by the channel "
                        f"each customer was acquired on.")
                    show_heat(st, pd.DataFrame({
                        "First channel": latest.first_channel,
                        "Active customers": latest.customers,
                        "Visits": latest.visits,
                        "Visits per customer": latest.visits_per_cust,
                        "Visited 2+ times": latest.repeat_rate,
                        "Visited 5+ times": latest.heavy_customers /
                        latest.customers.replace(0, np.nan),
                    }), shading={"Visits per customer": "dep-data",
                                 "Visited 2+ times": "dep-data",
                                 "Visited 5+ times": "dep-alt"},
                        fmt={"Active customers": "{:,.0f}",
                             "Visits": "{:,.0f}",
                             "Visits per customer": "{:.2f}",
                             "Visited 2+ times": "{:.0%}",
                             "Visited 5+ times": "{:.0%}"})

            st.caption(
                "Each point counts customers with at least one visit in the "
                "preceding six months and their visits in that window. "
                "Unlike the tables above this moves over time, so it shows "
                "whether frequency is improving or decaying. Chain-wide: a "
                "customer can visit several stores in six months, so the "
                "store filter does not apply here."
            )

    st.divider()

    # ---- gap distribution ----------------------------------------------
    if not table_exists or table_exists("dash_retention_gaps"):
        gp = q(f"SELECT * FROM dash_retention_gaps"
               f"{_where(scope)} ORDER BY bucket_order")
        if not gp.empty:
            S("When customers come back")
            gp["share"] = gp.gaps / gp.groupby("first_channel").gaps \
                                     .transform("sum")
            fig = px.bar(gp, x="gap_bucket", y="share", color="first_channel",
                         barmode="group", color_discrete_map=CHANNEL_COLORS,
                         labels={"share": "Share of return visits",
                                 "gap_bucket": ""},
                         category_orders={"gap_bucket": GAP_ORDER,
                                          "first_channel": CHANNEL_ORDER})
            fig.update_yaxes(tickformat=charts.fmt_pct())
            charts.show(fig, key="ret_gaps", kind="bar")

    # ---- cohorts --------------------------------------------------------
    if not table_exists or table_exists("dash_retention_cohort"):
        where = "first_store = 0" if all_stores else \
            "first_store IN (%s)" % ",".join(str(k) for k in keys)
        coh = q("SELECT * FROM dash_retention_cohort" + _where(scope, where))
        if not coh.empty:
            st.divider()
            S("By acquisition cohort")
            st.caption(
                "Customers grouped by the month of their first order. Recent "
                "cohorts have had less time to return, so read down a column "
                "rather than across \u2014 comparing a two-month-old cohort to a "
                "year-old one measures elapsed time, not quality."
            )
            g = (coh.groupby(["cohort_month", "first_channel"],
                             as_index=False)
                 .agg(customers=("customers", "sum"),
                      repeaters=("repeaters", "sum"),
                      revenue=("revenue", "sum"),
                      days_observed=("days_observed", "mean")))
            g["repeat_rate"] = g.repeaters / g.customers.replace(0, np.nan)
            g["cohort_month"] = pd.to_datetime(g.cohort_month)

            # A cohort is only "observed" for 90 days if its NEWEST member
            # has had 90 days, i.e. the end of the cohort month is at least
            # 90 days before the end of the data. (The average days observed
            # hides the newest customers and let young cohorts through.)
            try:
                data_end = pd.to_datetime(
                    q("SELECT MAX(cov_end) AS d FROM dash_retention_meta")
                    .d.iloc[0])
            except Exception:
                data_end = pd.NaT
            if pd.isna(data_end):
                data_end = (g.cohort_month.max() + pd.offsets.MonthEnd(0))
            g["accruing"] = ((g.cohort_month + pd.offsets.MonthEnd(0)
                              + pd.Timedelta(days=90)) > data_end)

            mature = st.checkbox(
                "Hide cohorts still accruing (under 90 days for every customer)",
                value=True,
                help="Excludes cohorts whose newest customers have not yet "
                     "had 90 days to return.")
            gg = g[~g.accruing] if mature else g
            st.caption(
                "Repeat rate here is 'ever ordered again', so it also rises "
                "with how long a cohort has been observed. Compare cohorts of "
                "similar age. Cohorts marked 'still accruing' have not yet "
                "had 90 days for every customer and will read low."
                + ("" if mature else " They are included below."))

            if not gg.empty:
                fig = px.line(gg.sort_values("cohort_month"),
                              x="cohort_month", y="repeat_rate",
                              color="first_channel",
                              color_discrete_map=CHANNEL_COLORS,
                              labels={"repeat_rate": "Repeat rate",
                                      "cohort_month": ""},
                              category_orders={"first_channel":
                                               CHANNEL_ORDER})
                fig.update_yaxes(tickformat=charts.fmt_pct())
                charts.show(fig, key="ret_cohort", kind="line")

                with st.expander("Cohort detail"):
                    t = gg.copy()
                    t["cohort"] = t.cohort_month.dt.strftime("%b %Y")
                    show_heat(st, pd.DataFrame({
                        "Cohort": t.cohort,
                        "First channel": t.first_channel,
                        "Customers": t.customers,
                        "Repeat rate": t.repeat_rate,
                        "Revenue": t.revenue,
                        "Days observed": t.days_observed,
                        "Status": np.where(t.accruing, "still accruing",
                                           "90+ days"),
                    }), shading={"Repeat rate": "dep-data", "Revenue": "dep-alt"},
                        fmt={"Customers": "{:,.0f}", "Repeat rate": "{:.0%}",
                             "Revenue": "${:,.0f}",
                             "Days observed": "{:,.0f}"})

    # ---- method ---------------------------------------------------------
    with st.expander("Method and caveats"):
        st.markdown(
            """
**Who is counted.** Only customers whose identity resolves to a real
POS or loyalty ID. Customers matched on name alone are excluded: common
names collapse several people into one record, which would show as one
person returning. This is the ETL's own warning about name-based identity,
applied here because retention is exactly the cross-period question it
warns against.

**First-order channel** is the channel of the earliest order *we can see*.
Coverage begins at the start of the window shown above, so a customer who
first shopped before then is attributed to their first observed order, not
their true first. Cohorts near the start of coverage are affected most.

**Repeat rate** \u2014 ever placed a second order. **Sticky rate** \u2014 reached five
or more. **Lifespan** \u2014 days from first to last order, which is censored by
how long we have observed each customer. **Order frequency** \u2014 average days
between consecutive orders, defined only for customers with two or more.

**The weeks slider does not apply.** Retention is a property of a
customer's whole history; windowing it would count a customer as lost
whenever their return fell outside the window. The store filter does apply,
on the store of the first order.

**Aggregates only.** No customer-level data reaches this dashboard, and
groups smaller than 25 customers are withheld.
            """)
