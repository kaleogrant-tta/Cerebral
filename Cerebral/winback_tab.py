"""
winback_tab.py -- the "Win-back model" sub-tab of the Promo Lab.

Until December 2026 this tab asked the reader to guess a win-back rate and
multiplied the guess into "expected win-backs", "incremental revenue" and "net
gain". It now starts from what history shows (publish_winback.py):

  1. What history shows   for one store (or the chain) and one lapse window:
                          how many customers stopped buying each category, and
                          what share bought it again within 30 / 60 days with
                          no targeted offer. A trend over the closed monthly
                          cohorts, and what the first basket back looked like
                          (with / without a discount -- descriptive only).
  2. Break-even           "how many EXTRA customers, beyond the ones who come
                          back anyway, must an offer bring back to pay for
                          itself". The come-back-anyway rate defaults to the
                          observed one; the arithmetic is
                          publish_winback.break_even().
  3. Where lapsed buyers  the older descriptive tables (dash_promo_category /
     concentrate          dash_promo_brand), with every column that multiplied
                          an assumed rate into dollars removed.

Reads dash_winback_segment / _cohort / _meta. When the data file predates
them the tab says so and the calculator falls back to a rate the reader sets,
labelled as an assumption. Nothing here reads a customer identifier; groups
under 25 customers arrive already blanked by the publisher.

cerebral_public.render_winback_model() is a thin wrapper around
render_winback(); promo_lab_tab._idea_winback() uses observed_for_keys().
"""
from __future__ import annotations

import os

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import charts
import ui
from publish_winback import MIN_CUSTOMERS, break_even
from promo_lab_tab import _df, _int, _money, _note, _pct

OBS_TABLES = ["dash_winback_segment", "dash_winback_cohort", "dash_winback_meta"]
LAPSE_CHOICES = [30, 45, 60]
ASSUMED_RATE = 0.10          # only used when no observed rate exists; always labelled as an assumption
ASSUMED_MARGIN = 0.50        # only used when the data has no margin for the category; labelled

ASSUMPTIONS = (
    "<b>What this assumes.</b> Everyone who comes back uses the offer, including the ones who would have "
    "come back anyway. The discount comes off this category only, and only the first visit back is counted: "
    "later visits by a customer you really did win back would help, and a customer who just comes in a bit "
    "sooner than they would have does not. The margin is this category's own margin in the sales data, and "
    "sending the offer is treated as free. The come-back-anyway rate is what happened in past months, with "
    "whatever offers were running then; it is a baseline, not a promise about next month."
)


# ---------------------------------------------------------------- data
def _have_observed(table_exists) -> bool:
    try:
        return all(table_exists(t) for t in OBS_TABLES) if table_exists else True
    except Exception:
        return False


def _load_observed(q, table_exists):
    """(segment, cohort, meta-row-or-None); empty frames when the tables are absent."""
    if not _have_observed(table_exists):
        return pd.DataFrame(), pd.DataFrame(), None
    try:
        seg = q("SELECT * FROM dash_winback_segment")
        coh = q("SELECT * FROM dash_winback_cohort")
        meta = q("SELECT * FROM dash_winback_meta")
    except Exception:
        return pd.DataFrame(), pd.DataFrame(), None
    if seg.empty or "rate_60" not in seg:
        return pd.DataFrame(), pd.DataFrame(), None
    if not coh.empty:
        coh["cohort_month"] = pd.to_datetime(coh["cohort_month"])
    return seg, coh, (meta.iloc[0] if not meta.empty else None)


def _margins(pub_cat: pd.DataFrame) -> dict:
    """{(store_key, category): margin} from the category table; store 0 = all stores together."""
    out = {}
    if pub_cat.empty or "gm_sum" not in pub_cat:
        return out
    for (s, c), g in pub_cat.groupby(["store_key", "category"]):
        if g.spend_sum.sum() > 0:
            out[(int(s), c)] = float(g.gm_sum.sum() / g.spend_sum.sum())
    for c, g in pub_cat.groupby("category"):
        if g.spend_sum.sum() > 0:
            out[(0, c)] = float(g.gm_sum.sum() / g.spend_sum.sum())
    return out


def observed_for_keys(q, keys, stores, table_exists=None, lapse_days: int = 30) -> pd.DataFrame:
    """Observed natural return by category for the selected stores (for the Ideas sub-tab).

    One store: that store's rows. Every store: the chain rows (store_key 0).
    A partial selection: the selected stores' rows added together.
    Columns: category, lapsed, rate_30, rate_60, spend (category $ in the first
    basket back, may be NaN), cohorts. Suppressed groups are left out.
    Empty frame when the tables are not in the data file.
    """
    seg, _, _ = _load_observed(q, table_exists)
    if seg.empty:
        return pd.DataFrame()
    keys = [int(k) for k in (keys or list(stores))]
    want = [0] if len(keys) >= len(stores) else keys
    s = seg[(seg.lapse_days == lapse_days) & seg.store_key.isin(want) & ~seg.suppressed.astype(bool)].copy()
    if s.empty:
        return pd.DataFrame()
    s["spend_w"] = s.return_cat_net_mean * s.returned_60
    s["ret_w"] = s.returned_60.where(s.return_cat_net_mean.notna())
    g = s.groupby("category", as_index=False).agg(
        lapsed=("lapsed", "sum"), r30=("returned_30", "sum"), r60=("returned_60", "sum"),
        spend_w=("spend_w", "sum"), ret_w=("ret_w", "sum"), cohorts=("cohorts", "max"))
    g["rate_30"] = g.r30 / g.lapsed
    g["rate_60"] = g.r60 / g.lapsed
    g["spend"] = g.spend_w / g.ret_w.replace(0, np.nan)
    return g[["category", "lapsed", "rate_30", "rate_60", "spend", "cohorts"]]


def _descriptive_frames(q):
    """dash_promo_category / dash_promo_brand, or the same shape built from a local source DB.
    Unchanged from the old tab: full detail locally, privacy-safe aggregates online."""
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
    if df.empty:
        return q("SELECT * FROM dash_promo_category"), q("SELECT * FROM dash_promo_brand")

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

    return build_pub("category"), (build_pub("brand") if work["brand"].notna().any() else pd.DataFrame())


# ---------------------------------------------------------------- small helpers
def _pts(x) -> str:
    return "\u2014" if x is None or not np.isfinite(x) else f"{x * 100:.1f} points"


def _num(v):
    return None if v is None or pd.isna(v) else float(v)


def _months(first, last) -> str:
    if first is None or pd.isna(first):
        return ""
    a, b = pd.Timestamp(first), pd.Timestamp(last)
    return f"{a:%b %Y}" if a == b else f"{a:%b %Y} \u2013 {b:%b %Y}"


def verdict_text(be: dict) -> str:
    """One plain sentence for each break_even() verdict."""
    v = be["verdict"]
    if v == "never":
        return ("The discount is as deep as the margin (or deeper), so each extra sale earns nothing. "
                "No return rate makes this offer pay for itself.")
    if v == "impossible":
        return (f"That adds up to {be['total_rate'] * 100:.0f} of every 100 lapsed customers coming back \u2014 more than "
                "everyone. At this depth the offer cannot pay for itself: most of the discount goes to people who "
                "were coming back anyway.")
    if v == "steep":
        return ("That is more extra customers than come back on their own, so the offer would have to more than "
                "double the natural return. Treat it as unlikely until a real test shows otherwise.")
    return ("That is the bar the offer has to clear, not a forecast. Nothing in this data says an offer will "
            "reach it; only a real test can.")


def worked_example(be: dict, pool: float, spend: float, who: str, cat: str) -> str:
    """The calculator's result as a store manager would say it.
    `be` must come from break_even(..., pool=pool, spend=spend)."""
    d, m, r = be["discount"], be["margin"], be["natural_rate"]
    txt = (f"<b>Worked example.</b> Send {d:.0%} off {cat} to {pool:,.0f} {who}. About {be['anyway']:,.0f} would "
           f"come back anyway ({r:.1%}), and the discount hands them about {_money(be['giveaway'])} "
           f"({be['anyway']:,.0f} \u00d7 ${spend:,.2f} \u00d7 {d:.0%}). ")
    if be["extra_needed"] is None:
        return txt + "Each extra customer earns nothing after the discount, so no number of them covers that."
    total = be["anyway"] + be["extra_needed"]
    earn = (f"Each extra customer earns about ${be['margin_per_extra']:,.2f} after the discount "
            f"(${spend:,.2f} \u00d7 ({m:.0%} \u2212 {d:.0%})). ")
    if be["verdict"] == "impossible":
        return txt + earn + (f"Covering that would take about {be['extra_needed']:,.0f} extra customers, and only "
                             f"{pool - be['anyway']:,.0f} of the {pool:,.0f} are left to win back. It cannot be done.")
    return txt + (f"Each extra customer earns about ${be['margin_per_extra']:,.2f} after the discount "
                  f"(${spend:,.2f} \u00d7 ({m:.0%} \u2212 {d:.0%})). "
                  f"So the offer needs about {be['extra_needed']:,.0f} extra customers \u2014 "
                  f"{be['per_100_extra']:.1f} more per 100, {total:,.0f} back in all \u2014 before it stops costing money.")


# ---------------------------------------------------------------- 1. what history shows
def _observed_panel(seg, coh, meta, store, store_name, L, accent, warn):
    n_min = int(meta["min_customers"]) if meta is not None and "min_customers" in meta else MIN_CUSTOMERS
    s = seg[(seg.store_key == store) & (seg.lapse_days == L)].copy()
    where = "at any store" if store == 0 else f"at {store_name}"
    st.markdown(f"###### What history shows \u2014 {store_name}, lapsed at {L} days")
    if s.empty:
        ui.empty(f"No lapse history for {store_name} at {L} days in this data file.")
        return None
    s["suppressed"] = s.suppressed.astype(bool)
    shown = s[~s.suppressed].sort_values("lapsed", ascending=False)
    hidden = sorted(s[s.suppressed].category)
    if shown.empty:
        ui.empty(f"Every category here rests on fewer than {n_min} customers, so nothing is shown.",
                 title="Groups too small to show")
        return None
    span = _months(shown.first_cohort.min(), shown.last_cohort.max())
    _note(f"Customers who bought the category {where}, then went <b>{L} days</b> without buying it again, "
          f"counted over the closed months {span}. <b>Back within 30 / 60 days</b> is the share who bought it "
          f"again in the 30 / 60 days after that point, <b>with no offer aimed at them</b> \u2014 the baseline any "
          "win-back offer has to beat. Someone who lapses twice in the period counts twice.")
    tbl = pd.DataFrame({
        "Category": shown.category,
        "Lapsed customers": shown.lapsed.astype(float),
        "Back within 30 days": shown.rate_30 * 100,
        "Back within 60 days": shown.rate_60 * 100,
        "First basket back (median)": shown.return_net_median,
        "Category spend in it (avg)": shown.return_cat_net_mean,
        "Lapsed in the last 30 days": shown.newly_lapsed,
    })
    _df(tbl, {
        "Lapsed customers": st.column_config.NumberColumn(format="%d", help="How many customers the rates rest on."),
        "Back within 30 days": st.column_config.NumberColumn(format="%.1f%%"),
        "Back within 60 days": st.column_config.NumberColumn(format="%.1f%%"),
        "First basket back (median)": st.column_config.NumberColumn(
            format="$%.0f", help="Whole basket, net, on the first visit back within 60 days."),
        "Category spend in it (avg)": st.column_config.NumberColumn(
            format="$%.0f", help="Approximate: line prices in the export are period averages."),
        "Lapsed in the last 30 days": st.column_config.NumberColumn(
            format="%d", help="Crossed the lapse line in the last 30 days of data and have not bought the category since. "
                              "These are the people the rates on the left apply to."),
    })
    if hidden:
        st.caption(f"Not shown, fewer than {n_min} customers: {', '.join(hidden)}. "
                   f"A blank in the table means the same thing for that one figure.")

    cats = list(shown.category)
    cat = st.selectbox("Category to look at", cats, key=f"wb_cat_{store}_{L}",
                       help="Drives the trend, the discount split and the break-even calculator below.")
    if cat not in cats:
        cat = cats[0]
    row = shown[shown.category == cat].iloc[0]

    # ---- trend over closed cohorts
    c = coh[(coh.store_key == store) & (coh.lapse_days == L) & (coh.category == cat)].sort_values("cohort_month")
    closed = c[c.status == "closed"]
    accruing = c[c.status == "accruing"]
    small = c[c.status == "suppressed"]
    if len(closed) >= 2:
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=closed.cohort_month, y=closed.rate_60, name="Back within 60 days",
                                 mode="lines+markers", line=dict(color=accent, width=2),
                                 customdata=closed.lapsed,
                                 hovertemplate="%{x|%b %Y}: %{y:.1%} of %{customdata:,} lapsed<extra>60 days</extra>"))
        fig.add_trace(go.Scatter(x=closed.cohort_month, y=closed.rate_30, name="Back within 30 days",
                                 mode="lines+markers", line=dict(color=warn, width=2, dash="dot"),
                                 customdata=closed.lapsed,
                                 hovertemplate="%{x|%b %Y}: %{y:.1%} of %{customdata:,} lapsed<extra>30 days</extra>"))
        fig.update_layout(yaxis_tickformat=".0%", yaxis_title=f"Share of lapsed {cat} buyers who came back",
                          xaxis_title="Month they lapsed", yaxis_rangemode="tozero",
                          xaxis=dict(tickformat="%b %Y", dtick="M1"))
        charts.show(fig, key=f"wb_trend_{store}_{L}", kind="small", height=260)
    elif len(closed) == 1:
        st.caption(f"Only one closed month so far ({closed.cohort_month.iloc[0]:%b %Y}), so there is no trend to draw yet.")
    bits = []
    if len(accruing):
        bits.append(f"{_months(accruing.cohort_month.min(), accruing.cohort_month.max())} "
                    f"({_int(accruing.lapsed.sum())} lapsed so far) "
                    f"{'is' if len(accruing) == 1 else 'are'} still inside the 60-day follow-up, so no rate is shown yet")
    if len(small):
        bits.append(f"{len(small)} month{'s' if len(small) != 1 else ''} with fewer than {n_min} customers "
                    f"{'is' if len(small) == 1 else 'are'} left out")
    if bits:
        st.caption("Each point is one month's lapsed customers. " + "; ".join(bits) + ".")

    # ---- with / without a discount: descriptive only
    if not pd.isna(row.returned_60_disc):
        nd, nn = float(row.returned_60_disc), float(row.returned_60_nodisc)
        tot = nd + nn
        if tot > 0:
            with_txt = "" if pd.isna(row.disc_net_mean) else f", average basket {_money(row.disc_net_mean)}"
            wo_txt = "" if pd.isna(row.nodisc_net_mean) else f", average basket {_money(row.nodisc_net_mean)}"
            _note(f"<b>How they came back.</b> Of the {_int(tot)} {cat} returns within 60 days, "
                  f"<b>{nd / tot:.0%}</b> were on a basket with a discount or loyalty redemption on it{with_txt}; "
                  f"<b>{nn / tot:.0%}</b> were at full price{wo_txt}. "
                  "<b>This describes who came back; it does not measure what a discount does.</b> People who were "
                  "coming back anyway use discounts too, and staff, neighbour and loyalty discounts are all in here. "
                  "The gap between the two groups is not lift.")
    return row


# ---------------------------------------------------------------- 2. break-even
def _calculator(row, cat, store, store_name, L, margins, observed: bool):
    st.markdown("###### What an offer has to beat")
    _note("An offer sent to lapsed customers also reaches the ones who were coming back anyway, and they get the "
          "discount for nothing. So the question is: <b>how many extra customers, beyond the ones who come back "
          "anyway, must the offer bring back to pay for itself?</b>")
    c1, c2, c3 = st.columns(3)
    window = c1.radio("Count returns within", [30, 60], horizontal=True, key="wb_window",
                      format_func=lambda d: f"{d} days", help="Roughly how long the offer stays open.")
    obs_rate = _num(row[f"rate_{window}"]) if (observed and row is not None) else None
    default = int(round((obs_rate if obs_rate is not None else ASSUMED_RATE) * 100))
    default = min(max(default, 0), 90)
    rate = c2.slider("Come back anyway (per 100 lapsed)", 0, 90, default, 1, format="%d%%",
                     key=f"wb_rate_{store}_{cat}_{L}_{window}_{int(obs_rate is not None)}") / 100
    depth = c3.slider("Discount on the category", 5, 60, 20, 5, format="%d%%", key="wb_depth") / 100
    if obs_rate is not None:
        c2.caption(f"Observed: **{obs_rate:.1%}** of {_int(row.lapsed)} lapsed customers "
                   f"({_months(row.first_cohort, row.last_cohort)}). Move the slider to test another figure.")
        use = obs_rate if abs(rate - round(obs_rate * 100) / 100) < 1e-9 else rate
    else:
        c2.caption("**Your assumption, not a measurement** \u2014 no observed rate is available for this group.")
        use = rate
    margin = margins.get((store, cat))
    margin_note = f"{cat} margin {store_name}, from the sales data"
    if margin is None:
        margin, margin_note = ASSUMED_MARGIN, "no margin for this category in the data file; 50% assumed"

    spend = _num(row.return_cat_net_mean) if (observed and row is not None) else None
    pool = _num(row.newly_lapsed) if (observed and row is not None) else None
    be = break_even(use, depth, margin, pool=pool if pool else 100.0, spend=spend if spend else 0.0)
    extra = be["extra_rate"]
    ui.kpi_row([
        ui.kpi("Come back anyway", f"{use * 100:.1f} of 100",
               note="Observed, no targeted offer" if obs_rate is not None and use == obs_rate else "Your figure"),
        ui.kpi("Extra the offer must bring back", "No rate works" if extra is None else f"+{extra * 100:.1f} of 100",
               note="Break-even, in percentage points" if extra is not None else "Discount is at or above the margin"),
        ui.kpi("Return rate needed in all", "\u2014" if extra is None else f"{be['total_rate'] * 100:.1f}%",
               note=f"against {use * 100:.1f}% with no offer"),
        ui.kpi("Margin used", f"{margin:.0%}", note=margin_note),
    ], columns=4)
    headline = (f'<b>Break-even extra return: {_pts(extra) if extra is not None else "none"}.</b> '
                f'{verdict_text(be)}')
    if be["verdict"] == "possible":
        _note(headline)
    else:
        st.markdown(f'<div class="alert a-warn">{headline}</div>', unsafe_allow_html=True)
    if spend and pool:
        who = (f"{cat} buyers {'chain-wide' if store == 0 else 'at ' + store_name} "
               f"who lapsed in the last 30 days")
        _note(worked_example(be, pool, spend, who, cat))
    elif spend:
        be100 = break_even(use, depth, margin, pool=100.0, spend=spend)
        _note(worked_example(be100, 100.0, spend, f"lapsed {cat} buyers", cat))
    else:
        _note(f"<b>Per 100 lapsed customers.</b> {use * 100:.0f} come back anyway and get {depth:.0%} off for nothing. "
              + ("" if extra is None else f"The offer has to bring back {extra * 100:.1f} more to cover that. ")
              + "A dollar example needs the typical basket of returning customers, which this group does not have yet.")
    _note(ASSUMPTIONS)


# ---------------------------------------------------------------- 3. where lapsed buyers concentrate
def _descriptive(pub_cat, pub_brand, keys, stores, L, brand_roi):
    st.markdown("###### Where lapsed buyers concentrate")
    _note(f"A different, wider count from the one above: <b>everyone who ever bought the category at the store "
          f"and whose last purchase of it was more than {L} days ago</b>, at any time in the data. It includes one-time "
          "buyers from years ago, which is why the lapsed share is high almost everywhere. Use it to see where "
          "the big groups are, not as a list of people an offer would bring back. "
          "Past spend is what those customers spent before they stopped; it is not money on the table.")
    m1, _ = st.columns([1, 2])
    min_cust = m1.slider("Smallest group to show (customers)", MIN_CUSTOMERS, 200, 30, 5, key="wb_min_cust",
                         help=f"Groups under {MIN_CUSTOMERS} customers are never shown.")
    CH, LS = f"churned_{L}", f"lapsed_spend_{L}"

    def table(pub, group_cols):
        if pub.empty or CH not in pub:
            return pd.DataFrame()
        g = pub.groupby(group_cols).agg(
            customers=("customers", "sum"), repeat_buyers=("repeat_buyers", "sum"),
            spend_sum=("spend_sum", "sum"), gm_sum=("gm_sum", "sum"),
            lapsed=(CH, "sum"), lapsed_spend=(LS, "sum")).reset_index()
        g = g[(g.customers >= min_cust) & (g.lapsed >= 5)]
        g["Lapsed %"] = g.lapsed / g.customers.clip(lower=1) * 100
        g["Bought more than once %"] = g.repeat_buyers / g.customers.clip(lower=1) * 100
        g["Margin %"] = np.where(g.spend_sum > 0, g.gm_sum / g.spend_sum.replace(0, np.nan), np.nan) * 100
        g["Past spend per lapsed customer"] = g.lapsed_spend / g.lapsed.clip(lower=1)
        g = g.rename(columns={"category": "Category", "brand": "Brand", "customers": "Customers", "lapsed": "Lapsed"})
        if "store_key" in g:
            g.insert(0, "Store", g.pop("store_key").map(stores).fillna("?"))
        keep = [c for c in ("Store", "Category", "Brand") if c in g] + [
            "Customers", "Lapsed", "Lapsed %", "Bought more than once %", "Margin %", "Past spend per lapsed customer"]
        return g[keep].sort_values("Lapsed", ascending=False)

    cfg = {
        "Customers": st.column_config.NumberColumn(format="%d"),
        "Lapsed": st.column_config.NumberColumn(format="%d", help=f"Last bought it more than {L} days ago."),
        "Lapsed %": st.column_config.NumberColumn(format="%.1f%%"),
        "Bought more than once %": st.column_config.NumberColumn(format="%.1f%%"),
        "Margin %": st.column_config.NumberColumn(format="%.0f%%", help="Gross margin in the sales data, not a guess."),
        "Past spend per lapsed customer": st.column_config.NumberColumn(format="$%.0f"),
    }
    sel_cat = pub_cat[pub_cat.store_key.isin(keys)] if not pub_cat.empty else pub_cat
    sel_brand = pub_brand[pub_brand.store_key.isin(keys)] if not pub_brand.empty else pub_brand
    by_store = table(sel_cat, ["store_key", "category"])
    names = ["By category", "By store", "By brand"] + (["Brand Discount ROI"] if brand_roi else [])
    tabs = st.tabs(names)
    with tabs[0]:
        t = table(sel_cat, ["category"])
        if t.empty:
            ui.empty("No category is above the size limit for the selected stores.")
        else:
            st.caption("Selected stores together. A customer who shops two stores is counted at each.")
            _df(t, cfg)
    with tabs[1]:
        if by_store.empty:
            ui.empty("No store x category group is above the size limit.")
        else:
            st.markdown("**Each store's largest lapsed group**")
            _df(by_store.loc[by_store.groupby("Store")["Lapsed"].idxmax()], cfg)
            picks = sorted(by_store.Store.unique())
            pick = st.selectbox("Store", picks, key="promo_store_pick_" + "_".join(picks))
            _df(by_store[by_store.Store == pick].drop(columns=["Store"]), cfg)
    with tabs[2]:
        t = table(sel_brand, ["brand"])
        if t.empty:
            ui.empty("No brand data in this build.")
        else:
            st.caption("Brands by how many of their buyers have stopped buying them. Return rates are not "
                       "measured per brand: the monthly groups are too small to publish safely.")
            _df(t, cfg)
    if brand_roi:
        with tabs[3]:
            brand_roi()
    if not by_store.empty:
        st.caption("Customers are counted once per store x category, so these are not head-counts and do not add up.")
        st.download_button("Download lapsed groups by store and category (CSV)", by_store.to_csv(index=False),
                           "winback_lapsed_groups.csv", "text/csv", key="promo_download")


# ---------------------------------------------------------------- entry point
def render_winback(q, keys, stores, table_exists=None, accent=None, series=None, warn=None,
                   brand_roi=None) -> None:
    accent = accent or charts.color("accent")
    warn = warn or charts.color("warn")
    keys = [int(k) for k in (keys or list(stores))]
    st.markdown("##### Win-back \u2014 who comes back on their own, and what an offer has to beat")
    st.caption("Observed return rates for lapsed buyers, then the break-even for a win-back discount. "
               "Rates and margins come from the data. Nothing here predicts what an offer will do.")

    seg, coh, meta = _load_observed(q, table_exists)
    pub_cat, pub_brand = _descriptive_frames(q)
    observed = not seg.empty
    if not observed and pub_cat.empty:
        st.warning("No win-back data found. The published file needs a rebuild that includes the "
                   "dash_promo and dash_winback tables (publish.py, then publish_winback.py).")
        return
    margins = _margins(pub_cat)

    opts = ([0] if len(keys) >= len(stores) else []) + [k for k in keys if k in stores]
    label = lambda k: "All stores (chain-wide)" if k == 0 else stores.get(k, str(k))
    a1, a2 = st.columns(2)
    # Keys carry the options: a keyed selectbox can keep a value that is no longer offered
    # when the sidebar store filter changes, and the tab would then show the wrong store.
    store = a1.selectbox("Store", opts, format_func=label, key="wb_store_" + "_".join(str(o) for o in opts),
                         help="Chain-wide counts a customer as lapsed only when they stopped buying the category at "
                              "every store. It is offered when all stores are selected in the sidebar.")
    L = a2.selectbox("Lapsed means no purchase of the category for", LAPSE_CHOICES, index=0,
                     format_func=lambda d: f"{d} days", key="wb_lapse")
    if store not in opts:
        store = opts[0]
    store_name = "all stores" if store == 0 else stores.get(store, str(store))

    if observed:
        row = _observed_panel(seg, coh, meta, store, store_name, L, accent, warn)
        if row is not None:
            _calculator(row, row.category, store, store_name, L, margins, observed=True)
    else:
        st.info("Observed return rates are not in this data file yet. They arrive with the next refresh "
                "(publish_winback.py). Until then the come-back-anyway rate below is your own assumption, "
                "not a measurement.")
        cats = sorted(pub_cat[pub_cat.store_key.isin([store] if store else keys)].category.dropna().unique())
        if cats:
            cat = st.selectbox("Category", cats, key=f"wb_cat_fallback_{store}")
            _calculator(None, cat, store, store_name, L, margins, observed=False)

    st.divider()
    _descriptive(pub_cat, pub_brand, keys, stores, L, brand_roi)

    n_min = int(meta["min_customers"]) if meta is not None and "min_customers" in meta else MIN_CUSTOMERS
    through = f" Data through {pd.Timestamp(meta['data_through']):%d %b %Y}." if meta is not None else ""
    st.caption(f"Small print. Any group built from fewer than {n_min} customers is hidden. Customer matching is "
               "imperfect: a walk-in who later joins loyalty can look like one customer who left and a new one who "
               "arrived, so lapsing is somewhat overstated and returning understated. Purchases without a known "
               f"customer are not in these counts at all.{through}")
