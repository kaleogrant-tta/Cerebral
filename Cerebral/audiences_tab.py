"""
audiences_tab.py -- Audiences x Events tab for Cerebral.

Reads only the published dash_audience_* tables, so it works identically
against the local database and the deployed cerebral_dash.duckdb.

Entry point matches the other tabs in cerebral_public.py:

    from audiences_tab import render_audiences
    render_audiences(q=q, keys=keys, stores=STORES,
                     heading=heading, table_exists=table_exists)

`q` runs a query and returns an empty frame when the table is absent, so this
tab degrades gracefully if the code deploys before the data file carries the
dash_audience_* tables.
"""

from __future__ import annotations

import pandas as pd
import plotly.express as px
import streamlit as st

import charts
import ui


# --------------------------------------------------------------------------
# data
# --------------------------------------------------------------------------
def _load(q):
    cohorts = q("SELECT * FROM dash_audience_cohorts ORDER BY event_date")
    campaigns = q("SELECT * FROM dash_audience_campaigns ORDER BY campaign")
    meta_df = q("SELECT * FROM dash_audience_meta")
    returns = q("SELECT * FROM dash_audience_returns")
    meta = meta_df.iloc[0] if not meta_df.empty else None
    return cohorts, campaigns, meta, returns


def _day(v) -> str:
    """'12 Mar 2026' from a date / timestamp / string; the raw value if it
    will not parse."""
    try:
        t = pd.to_datetime(v)
        return f"{t.day} {t:%b %Y}"
    except Exception:
        return str(v)


# --------------------------------------------------------------------------
# pieces
# --------------------------------------------------------------------------
# The one loud moment on this tab: a dark "departures board" panel carrying
# the finding in a sentence. Colours and type come from theme.css tokens.
_HEADLINE_CSS = """<style>
.aud-lead {
  background: var(--night, #15110F); color: var(--on-night, #FBF6EA);
  border-radius: 12px; padding: 1.3rem 1.6rem 1.35rem; margin: .1rem 0 .9rem;
}
.aud-lead .aud-k {
  font: 500 .72rem/1.3 var(--font-mono, 'IBM Plex Mono', monospace);
  letter-spacing: .08em; text-transform: uppercase;
  color: var(--on-night-dim, #B9AC9C); margin: 0 0 .55rem;
}
.aud-lead .aud-s {
  font-family: var(--font-display, 'Instrument Serif', Georgia, serif);
  font-style: italic; font-weight: 400;
  font-size: clamp(1.45rem, 2.5vw, 2.05rem); line-height: 1.2;
  color: var(--on-night, #FBF6EA); margin: 0; max-width: 54rem;
}
.aud-lead .aud-n {
  font-family: var(--font-mono, 'IBM Plex Mono', monospace);
  font-style: normal; font-weight: 600; font-size: .92em;
  color: var(--dusk, #F6A6B4);
}
.aud-lead .aud-d {
  font: 400 .9rem/1.55 var(--font-body, 'Inter', sans-serif);
  color: var(--on-night-dim, #B9AC9C); margin: .7rem 0 0; max-width: 54rem;
}
</style>"""


def _headline(meta) -> None:
    pct = meta["pct_never_transacted"]
    # One line of HTML: indented markup would be read as a Markdown code block.
    st.markdown(
        _HEADLINE_CSS
        + '<div class="aud-lead"><p class="aud-k">The headline</p>'
        + f'<p class="aud-s"><span class="aud-n">{pct:.0f}%</span> '
        + 'of the people who sign up at our activations have never bought '
        + 'anything at The Travel Agency.</p>'
        + '<p class="aud-d">That holds for in-store activations, not just '
        + 'off-site festivals. It is a measurement, not a data gap: Alpine '
        + 'only issues a POS id once a POS record exists for that person.</p>'
        + '</div>',
        unsafe_allow_html=True,
    )


def _kpis(meta) -> None:
    ui.kpi_row([
        ui.kpi("Attendees measured", f"{int(meta['attendees']):,}",
               note=f"{int(meta['events_mapped'])} events"),
        ui.kpi("Have ever transacted", f"{int(meta['attendees_with_pos_record']):,}",
               note=f"{100 - meta['pct_never_transacted']:.0f}% of attendees"),
        ui.kpi("New customers acquired", f"{int(meta['new_customers']):,}",
               note="first purchase on or after the event"),
        ui.kpi("Revenue, 90 days", f"${meta['revenue_90d']:,.0f}",
               note="attendees only, post-event"),
    ])


def _event_table(cohorts: pd.DataFrame) -> None:
    n_new = int(cohorts["new_customers"].sum())
    n_ex = int(cohorts["existing_customers"].sum())
    r_new = float(cohorts["new_revenue_90d"].sum())
    r_ex = float(cohorts["existing_revenue_90d"].sum())
    ret_new = int(cohorts["new_returned_90d"].sum())
    ret_ex = int(cohorts["existing_returned_90d"].sum())

    # The split first, then the event-by-event table that adds up to it.
    ui.kpi_row([
        ui.kpi("New customers", f"{n_new:,}",
               note=f"{ret_new:,} returned within 90 days \u00b7 ${r_new:,.0f}"),
        ui.kpi("Existing customers", f"{n_ex:,}",
               note=f"{ret_ex:,} returned within 90 days \u00b7 ${r_ex:,.0f}"),
    ])
    if r_new + r_ex:
        share = 100 * r_ex / (r_new + r_ex)
        st.caption(
            f"Existing customers account for {share:.0f}% of the 90-day revenue that "
            "follows an activation. Acquisition and revenue are not the same story."
        )

    st.markdown("##### Event by event")
    df = cohorts.copy()
    df["Transacted"] = (df["pos_record_rate"] * 100).round(0).astype(int).astype(str) + "%"
    for c in ("new_revenue_90d", "existing_revenue_90d"):
        df[c] = df[c].map(lambda v: f"${v:,.0f}")
    _d = pd.to_datetime(df["event_date"], errors="coerce")
    if _d.notna().all():
        df["event_date"] = _d
    show = df[[
        "event_name", "event_date", "store", "roster", "Transacted",
        "new_customers", "new_returned_90d", "new_revenue_90d",
        "existing_customers", "existing_returned_90d", "existing_revenue_90d",
    ]].rename(columns={
        "event_date": "Date", "event_name": "Event", "store": "Store",
        "roster": "Attendees",
        "new_customers": "New",
        "new_returned_90d": "New returned 90d",
        "new_revenue_90d": "New rev 90d",
        "existing_customers": "Existing",
        "existing_returned_90d": "Existing returned 90d",
        "existing_revenue_90d": "Existing rev 90d",
    })
    st.dataframe(
        show, use_container_width=True, hide_index=True,
        column_config={
            "Event": st.column_config.TextColumn(pinned=True),
            "Date": st.column_config.DateColumn(format="D MMM YYYY"),
            "Attendees": st.column_config.NumberColumn(format="localized"),
            "Transacted": st.column_config.TextColumn(
                help="Share of attendees with any purchase on record."),
            "New": st.column_config.NumberColumn(format="localized"),
            "New returned 90d": st.column_config.NumberColumn(format="localized"),
            "Existing": st.column_config.NumberColumn(format="localized"),
            "Existing returned 90d": st.column_config.NumberColumn(format="localized"),
        })
    with st.expander("What New, Existing and the 90-day window mean"):
        st.markdown(
            "**New** = first-ever purchase on or after the event day. **Existing** = had "
            "already bought from us before it. Attendees who have never transacted appear "
            "in neither column, which is why New + Existing is well below Attendees. "
            "The 90-day window opens at each attendee's own first visit on or after the "
            "event, not at the event date -- so someone who reappears three weeks later "
            "still gets a full 90 days to come back."
        )


def _returns_chart(returns: pd.DataFrame, cohorts: pd.DataFrame) -> None:
    if returns.empty:
        ui.empty("No return data published.")
        return
    names = (
        cohorts.sort_values("roster", ascending=False)["event_name"].head(8).tolist()
    )
    pick = st.multiselect(
        "Events", options=cohorts["event_name"].tolist(), default=names[:4],
        key="aud_returns_pick",
    )
    if not pick:
        st.caption("Choose at least one event.")
        return
    sub = returns[returns["event_name"].isin(pick)]
    wide = sub.pivot_table(
        index="day_offset", columns="event_name", values="cum_returners", aggfunc="max"
    )
    long = (wide.reset_index()
            .melt(id_vars="day_offset", var_name="event_name",
                  value_name="cum_returners")
            .dropna(subset=["cum_returners"]))
    fig = px.line(long, x="day_offset", y="cum_returners", color="event_name",
                  labels={"day_offset": "Days since the event",
                          "cum_returners": "Attendees who transacted",
                          "event_name": ""})
    charts.show(fig, key="aud_returns", kind="line",
                height=charts.HEIGHTS["line"])
    st.caption(
        "Cumulative distinct attendees who transacted, by days since the event. "
        "A curve that flattens early means the event produced a spike, not a habit."
    )


def _campaigns(campaigns: pd.DataFrame) -> None:
    costed = campaigns[campaigns["net_cost_to_tta"].notna()].copy()
    uncosted = campaigns[campaigns["net_cost_to_tta"].isna()]

    if len(costed):
        costed["Cost"] = costed["net_cost_to_tta"].map(lambda v: f"${v:,.0f}")
        costed["Rev 90d"] = costed["revenue_90d"].map(lambda v: f"${v:,.0f}")
        costed["$ / new customer"] = costed["cost_per_new_customer"].map(
            lambda v: f"${v:,.0f}" if pd.notna(v) else "--")
        costed["Revenue per $"] = costed["revenue_per_dollar"].map(
            lambda v: f"{v:.2f}" if pd.notna(v) else "--")
        st.dataframe(
            costed[["campaign", "events", "attendees", "new_customers",
                    "Cost", "Rev 90d", "$ / new customer", "Revenue per $"]]
            .rename(columns={"campaign": "Campaign", "events": "Events",
                             "attendees": "Attendees", "new_customers": "New"}),
            use_container_width=True, hide_index=True,
            column_config={
                "Campaign": st.column_config.TextColumn(pinned=True),
                "Attendees": st.column_config.NumberColumn(format="localized"),
                "New": st.column_config.NumberColumn(
                    "New customers", format="localized"),
                "Cost": st.column_config.TextColumn("Cost to TTA"),
                "Rev 90d": st.column_config.TextColumn("Revenue, 90 days"),
                "Revenue per $": st.column_config.TextColumn(
                    "Revenue per $1 spent"),
            },
        )
    else:
        ui.empty(
            "Fill `cost_year_to_use` on the Campaigns tab of "
            "audience_event_mapping.xlsx, save in Excel, and re-publish.",
            title="No campaign costs entered yet")

    if len(uncosted):
        st.caption(
            "Awaiting cost from marketing: "
            + ", ".join(uncosted["campaign"].astype(str).tolist())
        )


def _caveats(meta, cohorts: pd.DataFrame) -> None:
    with st.expander("How to read this"):
        st.markdown(f"""
**What an attendee is.** Someone who gave us their details at an event and landed in
an Alpine audience. That is not the same as everyone who showed up -- it is the subset
engaged enough to sign up, which biases these figures *upward* against the general
population.

**Event dates come from the events calendar, not Alpine.** Alpine's audience-created
timestamp is when the list was uploaded and lags the event by 1 to 47 days in this data.
Where a cohort has enough purchasers, the `Date check` column independently confirms the
date from the purchase spike.

**"New" means first-ever purchase on or after the event day.** Not new to loyalty --
most of these audiences enrol everyone at signup, so the loyalty flag is useless here.

**{int(meta['audiences_total']) - int(meta['events_mapped'])} audiences are not shown.**
Some could not be tied to a calendar event; one is excluded because its membership is
defined by having purchased, which would make same-day conversion true by construction.

**Comparisons are within-cohort, not against a control group.** These numbers describe
what attendees did. They do not prove the event caused it. A proper control needs
non-attendees matched on first-purchase week and prior spend.

**Costs are per campaign, not per event.** Several activations share one budget line,
so cost per acquired customer is computed at campaign level. Every budget figure
supplied excludes creative and brand ambassadors, so all costs are understated.
        """)


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------
def render_audiences(q, keys=None, stores=None, heading=None,
                     table_exists=None, **kwargs) -> None:
    """Render the Audiences x Events tab.

    Signature mirrors render_events / render_loyalty. `keys` and `stores` are
    accepted for consistency but not used: these cohorts are defined by event
    attendance, not by the store/date window the rest of the dashboard filters
    on. Narrowing a 13-person dinner roster to a 13-week window would leave
    nothing to show.
    """
    ui.section("Audiences \u00d7 Events", kicker="Customers",
               blurb="What activations do for customer acquisition")

    if table_exists and not table_exists("dash_audience_cohorts"):
        ui.empty("The published data file predates this tab. It will populate "
                 "after the next refresh rebuilds it.")
        return

    cohorts, campaigns, meta, returns = _load(q)
    if cohorts.empty or meta is None:
        ui.empty("The published data file predates this tab. It will populate "
                 "after the next refresh rebuilds it.")
        return

    _headline(meta)
    _kpis(meta)

    st.caption(
        f"{_day(meta['date_min'])} to {_day(meta['date_max'])} \u00b7 "
        f"{int(meta['events_mapped'])} of {int(meta['audiences_total'])} audiences mapped \u00b7 "
        f"{int(meta['campaigns_costed'])} campaigns costed"
    )

    tab1, tab2, tab3 = st.tabs(["By event", "Return behaviour", "Cost per customer"])
    with tab1:
        _event_table(cohorts)
    with tab2:
        _returns_chart(returns, cohorts)
    with tab3:
        _campaigns(campaigns)

    _caveats(meta, cohorts)
