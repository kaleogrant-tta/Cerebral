"""
Weekly Category Scorecard.

    python scorecard.py                     # latest complete week, all stores
    python scorecard.py --store DTBK        # one store
    python scorecard.py --week 2026-W22     # a specific week

Implements the framework's sections 2, 3 and 5:
  Panel A  category scorecard, normalised per 100 baskets
  Panel B  control-limit alerts and run rules
  Panel C  channel index
  Panel D  loyalty

Everything is expressed as a rate rather than a raw total, so traffic swings
do not masquerade as category swings.
"""

from __future__ import annotations

import argparse
import sys

import duckdb
import pandas as pd

STORES = {1: "DTBK", 2: "5AVE", 3: "SOHO", 4: "USQ"}
BASELINE_WEEKS = 13
TREND_WEEKS = 8


def hr(c="-", n=78):
    print(c * n)


def fmt(v, dp=1, suffix=""):
    if pd.isna(v):
        return "—"
    return f"{v:,.{dp}f}{suffix}"


# ---------------------------------------------------------------------------

def latest_week(con, store_filter):
    row = con.execute(f"""
        SELECT iso_year, iso_week, COUNT(DISTINCT date_key) AS days
        FROM fact_basket WHERE NOT is_return {store_filter}
        GROUP BY 1,2 HAVING days >= 7
        ORDER BY iso_year DESC, iso_week DESC LIMIT 1
    """).fetchone()
    if not row:
        row = con.execute(f"""
            SELECT iso_year, iso_week FROM fact_basket
            WHERE NOT is_return {store_filter}
            GROUP BY 1,2 ORDER BY 1 DESC, 2 DESC LIMIT 1
        """).fetchone()
    return int(row[0]), int(row[1])


def week_series(con, store_filter):
    """Category x week, normalised. One row per category-week."""
    return con.execute(f"""
        WITH bw AS (
            SELECT iso_year, iso_week,
                   COUNT(*) AS baskets,
                   COUNT(DISTINCT date_key) AS days_open,
                   SUM(basket_net) AS net_all
            FROM fact_basket WHERE NOT is_return {store_filter}
            GROUP BY 1,2
        ),
        cw AS (
            SELECT iso_year, iso_week, category,
                   SUM(net_sales)    AS net,
                   SUM(gross_margin) AS gm,
                   SUM(units)        AS units,
                   COUNT(DISTINCT basket_id) AS baskets_with
            FROM fact_line WHERE NOT is_return {store_filter}
            GROUP BY 1,2,3
        ),
        sk AS (
            -- shelf context per category-week, so a penetration dip is read
            -- against what was actually in stock rather than as pure demand
            SELECT iso_year, iso_week, {_CAT_CASE} AS category,
                   COUNT(DISTINCT product) FILTER (
                       WHERE floor_start > 0 OR floor_end > 0 OR sold_units > 0) AS skus_in_stock,
                   COUNT(DISTINCT product) FILTER (WHERE stockout_floor)         AS skus_out,
                   SUM(floor_end)                                               AS floor_units_end
            FROM fact_inventory_week WHERE 1=1 {store_filter}
            GROUP BY 1,2,3
        )
        SELECT cw.iso_year, cw.iso_week, cw.category,
               cw.net, cw.gm, cw.units, cw.baskets_with,
               bw.baskets, bw.days_open, bw.net_all,
               cw.baskets_with::DOUBLE / bw.baskets              AS penetration,
               cw.net / bw.baskets * 100                         AS per100,
               cw.gm / NULLIF(cw.net,0)                          AS margin_pct,
               sk.skus_in_stock, sk.skus_out, sk.floor_units_end
        FROM cw JOIN bw USING (iso_year, iso_week)
        LEFT JOIN sk ON sk.iso_year = cw.iso_year AND sk.iso_week = cw.iso_week
                    AND sk.category = cw.category
        ORDER BY cw.iso_year, cw.iso_week, cw.category
    """).df()


STOCK_DROP = 0.80   # in-stock SKUs under 80% of the 4-week norm reads as a supply problem

# fact_inventory_week keeps Dutchie's raw category names; sales use the canonical
# ones, so map inventory onto the same names before joining (same map as the ETL).
from tta_config import CATEGORY_MAP
_CAT_CASE = ("CASE category " + " ".join(
    f"WHEN '{k.replace(chr(39), chr(39)*2)}' THEN '{v}'" for k, v in CATEGORY_MAP.items())
    + " ELSE category END")

# ---- stock read: shared by this script and the GM Scorecard tab ------------
# Pure functions (no pandas, no database) so the tab and the command line give
# the same answer from the same numbers. Tested in dev/test_scorecard_stock.py.
STOCK_WEEKS = 4       # the "norm" is the mean of up to this many prior weeks
STOCK_MIN_WEEKS = 4   # the tab wants all four before it names a likely cause


def _blank(v) -> bool:
    return v is None or v != v          # None or NaN


def stock_index(now, prior, min_weeks: int = 1):
    """This week's in-stock products against the mean of the prior weeks.

    `prior` is oldest-to-newest; only the last STOCK_WEEKS entries are used and
    blanks (None / NaN) among them are skipped. Returns (index, norm), where
    index 0.80 means "80% of the norm", or (None, None) when this week is
    blank, fewer than `min_weeks` prior weeks carry a number, or the norm is 0.
    """
    if _blank(now):
        return None, None
    vals = [float(v) for v in list(prior)[-STOCK_WEEKS:] if not _blank(v)]
    if len(vals) < max(1, min_weeks):
        return None, None
    base = sum(vals) / len(vals)
    if not base:
        return None, None
    return float(now) / base, base


def stock_read(down, now, prior, min_weeks: int = STOCK_MIN_WEEKS) -> str:
    """Where to look first when a category is down. A pointer, not proof.

    down   True / False, or None when there is too little sales history to say
    now    products in stock this week (None when the stock columns are NULL)
    prior  products in stock in the earlier weeks, oldest to newest

    Returns one of
      "not_down"       sales are not down, nothing to explain
      "short_history"  too few earlier weeks (of sales or of stock) to compare
      "cant_tell"      down, but no stock number for this week
      "supply"         down, and in-stock products are under STOCK_DROP of norm
      "demand"         down, and in-stock products are at STOCK_DROP or above
    Exactly STOCK_DROP (80%) reads as "demand", the same strict "<" the
    command-line alert uses.
    """
    if down is None:
        return "short_history"
    if not down:
        return "not_down"
    if _blank(now):
        return "cant_tell"
    idx, _ = stock_index(now, prior, min_weeks)
    if idx is None:
        return "short_history"
    return "supply" if idx < STOCK_DROP else "demand"


def stock_note(hist, r):
    """Availability index: this week's in-stock SKUs vs the trailing 4-week mean."""
    if "skus_in_stock" not in hist:
        return None, ""
    idx, base = stock_index(r.skus_in_stock, hist.skus_in_stock)
    if idx is None:
        return None, ""
    out = int(r.skus_out) if pd.notna(r.skus_out) else 0
    return idx, (f" | in-stock SKUs {int(r.skus_in_stock)} vs 4-wk avg {base:.0f} "
                 f"({idx*100:.0f}%), {out} stocked out")


# One definition of "worth an alert", shared by scorecard.py, cerebral_app.py
# and cerebral_public.py (import these, do not copy them).
#   ALERT_Z        how many of the category's OWN week-to-week standard
#                  deviations (prior BASELINE_WEEKS weeks, current week left
#                  out) the latest week must sit from its baseline average
#   ALERT_MIN_PTS  and the move must also be at least this big in absolute
#                  terms (0.02 = 2 percentage points of penetration)
#   ALERT_RUN      weeks in a row on one side of the baseline before the
#                  "persistent shift" rule fires
ALERT_Z = 3.0
ALERT_MIN_PTS = 0.02
ALERT_RUN = 10


def control_limits(hist: pd.Series, n_baskets: float | None = None):
    """Empirical control limits on penetration.

    `hist` is the baseline: the prior BASELINE_WEEKS weeks, EXCLUDING the week
    being tested. Returns (mean, lower, upper) where the band half-width is the
    larger of ALERT_Z baseline standard deviations and ALERT_MIN_PTS, so a point
    outside the band is exactly one with |z| > ALERT_Z AND a move of at least
    ALERT_MIN_PTS. `n_baskets` is accepted for backward compatibility and unused
    (the old binomial band ignored real week-to-week variation).
    """
    hist = pd.to_numeric(hist, errors="coerce").dropna()
    if len(hist) < 4:
        return None, None, None
    p = float(hist.mean())
    sd = float(hist.std(ddof=1))
    w = max(ALERT_Z * sd, ALERT_MIN_PTS)
    return p, p - w, p + w


def run_rules(hist: pd.Series) -> str | None:
    """ALERT_RUN consecutive on one side, or 6 consecutive in one direction."""
    if len(hist) < 7:
        return None
    base = hist.iloc[:-1].mean()
    lastn = hist.tail(ALERT_RUN)
    if len(lastn) >= ALERT_RUN:
        if (lastn > base).all():
            return f"{ALERT_RUN} consecutive weeks above baseline"
        if (lastn < base).all():
            return f"{ALERT_RUN} consecutive weeks below baseline"
    last6 = hist.tail(6)
    d = last6.diff().dropna()
    if len(d) >= 5 and (d > 0).all():
        return "6 consecutive weeks rising"
    if len(d) >= 5 and (d < 0).all():
        return "6 consecutive weeks falling"
    return None


# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="tta.duckdb")
    ap.add_argument("--store", help="DTBK / 5AVE / SOHO / USQ")
    ap.add_argument("--week", help="e.g. 2026-W22")
    args = ap.parse_args()

    con = duckdb.connect(args.db, read_only=True)

    sf = ""
    label = "ALL STORES"
    if args.store:
        key = next((k for k, v in STORES.items() if v == args.store.upper()), None)
        if not key:
            print(f"Unknown store {args.store}. Use one of {list(STORES.values())}")
            return 1
        sf = f" AND store_key = {key}"
        label = args.store.upper()

    if args.week:
        y, w = args.week.upper().split("-W")
        yr, wk = int(y), int(w)
    else:
        yr, wk = latest_week(con, sf)

    df = week_series(con, sf)
    if df.empty:
        print("No data in the database.")
        return 1

    cur = df[(df.iso_year == yr) & (df.iso_week == wk)]
    if cur.empty:
        print(f"No data for {yr}-W{wk:02d}.")
        return 1

    # ordered list of weeks up to the reporting week
    weeks = (df[["iso_year", "iso_week"]].drop_duplicates()
               .sort_values(["iso_year", "iso_week"]).reset_index(drop=True))
    idx = weeks[(weeks.iso_year == yr) & (weeks.iso_week == wk)].index
    pos = int(idx[0]) if len(idx) else len(weeks) - 1
    prev = weeks.iloc[pos - 1] if pos > 0 else None
    hist_weeks = weeks.iloc[max(0, pos - BASELINE_WEEKS):pos]

    tot_baskets = cur.baskets.iloc[0]
    tot_net = cur.net.sum()
    days = min(int(cur.days_open.iloc[0]), 7)

    # ---- header --------------------------------------------------------
    print()
    hr("=")
    print(f"  WEEKLY CATEGORY SCORECARD — {label} — {yr}-W{wk:02d}"
          f"   ({days} trading day(s))")
    hr("=")

    if prev is not None:
        p = df[(df.iso_year == prev.iso_year) & (df.iso_week == prev.iso_week)]
        pb, pn = p.baskets.iloc[0], p.net.sum()
        print(f"  Baskets     {tot_baskets:>9,}    vs prior week "
              f"{(tot_baskets/pb-1)*100:+.1f}%")
        print(f"  Net sales   {tot_net:>9,.0f}    vs prior week "
              f"{(tot_net/pn-1)*100:+.1f}%")
        print(f"  Avg basket  {tot_net/tot_baskets:>9,.2f}    vs prior week "
              f"{((tot_net/tot_baskets)/(pn/pb)-1)*100:+.1f}%")
    else:
        print(f"  Baskets {tot_baskets:,}   Net sales {tot_net:,.0f}   "
              f"Avg basket {tot_net/tot_baskets:,.2f}")

    # ---- Panel A -------------------------------------------------------
    print()
    print("  PANEL A — CATEGORY SCORECARD")
    hr()
    print(f"  {'Category':<13}{'Net $':>11}{'% tot':>7}{'$/100bkt':>10}"
          f"{'ΔWoW':>8}{'Pen %':>8}{'ΔPen':>8}{'GM%':>7}{'Trend':>9}")
    hr()

    alerts: list[str] = []
    for _, r in cur.sort_values("net", ascending=False).iterrows():
        cat = r.category
        h = df[(df.category == cat) & df.set_index(["iso_year", "iso_week"]).index
               .isin(list(zip(hist_weeks.iso_year, hist_weeks.iso_week)))]
        h = h.sort_values(["iso_year", "iso_week"])

        d_per100 = d_pen = float("nan")
        if prev is not None:
            pr = df[(df.category == cat) & (df.iso_year == prev.iso_year)
                    & (df.iso_week == prev.iso_week)]
            if len(pr):
                d_per100 = (r.per100 / pr.per100.iloc[0] - 1) * 100
                d_pen = (r.penetration - pr.penetration.iloc[0]) * 100

        trend = ""
        series = pd.concat([h.per100, pd.Series([r.per100])]).tail(TREND_WEEKS)
        if len(series) >= 4:
            x = range(len(series))
            slope = pd.Series(list(series)).corr(pd.Series(list(x)))
            if pd.notna(slope):
                trend = f"{slope*100:+.0f}"

        print(f"  {cat:<13}{r.net:>11,.0f}{r.net/tot_net*100:>6.1f}%"
              f"{r.per100:>10,.0f}{fmt(d_per100,1,'%'):>8}"
              f"{r.penetration*100:>7.1f}%{fmt(d_pen,1,'pp'):>8}"
              f"{r.margin_pct*100:>6.1f}%{trend:>9}")

        # control limits on penetration
        if len(h) >= 4:
            base, lcl, ucl = control_limits(h.penetration, r.baskets)
            if base is not None:
                if r.penetration < lcl:
                    idx, note = stock_note(h, r)
                    why = ("" if idx is None else
                           " - likely SUPPLY-driven, not demand" if idx < STOCK_DROP
                           else " - shelf was normal, read as demand")
                    alerts.append(
                        f"{cat}: penetration {r.penetration*100:.1f}% is BELOW "
                        f"lower control limit {lcl*100:.1f}% (baseline {base*100:.1f}%){why}{note}")
                elif r.penetration > ucl:
                    alerts.append(
                        f"{cat}: penetration {r.penetration*100:.1f}% is ABOVE "
                        f"upper control limit {ucl*100:.1f}% (baseline {base*100:.1f}%)")
            idx, note = stock_note(h, r)
            if idx is not None and idx < STOCK_DROP and (lcl is None or r.penetration >= lcl):
                alerts.append(f"{cat}: in-stock SKUs at {idx*100:.0f}% of 4-wk norm"
                              f"{note} - penetration holding for now, watch it")
            rr = run_rules(pd.concat([h.penetration, pd.Series([r.penetration])]))
            if rr:
                alerts.append(f"{cat}: {rr} on penetration")

    # ---- Panel B -------------------------------------------------------
    print()
    print("  PANEL B — ALERTS")
    hr()
    if not alerts:
        n = len(hist_weeks)
        print(f"  No control-limit breaches or run-rule signals "
              f"({n} week baseline).")
        if n < 8:
            print("  Baseline is short; alerts get more reliable past 8 weeks.")
    else:
        for a in alerts:
            print(f"  !  {a}")

    # ---- Panel C -------------------------------------------------------
    ch = con.execute(f"""
        WITH t AS (
            SELECT channel, category, SUM(net_sales) net
            FROM fact_line
            WHERE NOT is_return AND iso_year = {yr} AND iso_week = {wk} {sf}
            GROUP BY 1,2
        )
        SELECT category, channel, net,
               net / SUM(net) OVER (PARTITION BY channel)  AS share_in_ch,
               SUM(net) OVER (PARTITION BY category) / SUM(net) OVER () AS share_all
        FROM t
    """).df()

    if not ch.empty:
        ch["index"] = ch.share_in_ch / ch.share_all * 100
        piv = ch.pivot_table(index="category", columns="channel",
                             values="index", aggfunc="first")
        order = cur.sort_values("net", ascending=False).category.tolist()
        piv = piv.reindex([c for c in order if c in piv.index])
        print()
        print("  PANEL C — CHANNEL INDEX   (100 = neutral, >115 over-indexes)")
        hr()
        cols = [c for c in ["In-Store", "Non-Stop", "Delivery"] if c in piv.columns]
        print(f"  {'Category':<13}" + "".join(f"{c:>12}" for c in cols))
        hr()
        for cat, row in piv.iterrows():
            cells = ""
            for c in cols:
                v = row.get(c)
                mark = "*" if pd.notna(v) and (v >= 115 or v <= 85) else " "
                cells += f"{fmt(v,0):>11}{mark}"
            print(f"  {cat:<13}{cells}")

    # ---- Panel D -------------------------------------------------------
    loy = con.execute(f"""
        SELECT channel,
               COUNT(*) AS baskets,
               SUM(CASE WHEN used_redemption THEN 1 ELSE 0 END) AS redeemed,
               SUM(loyalty_redeem) AS redeem_val,
               AVG(CASE WHEN used_redemption THEN basket_net END) AS avg_redeem_bkt,
               AVG(CASE WHEN NOT used_redemption THEN basket_net END) AS avg_other_bkt
        FROM fact_basket
        WHERE NOT is_return AND iso_year = {yr} AND iso_week = {wk} {sf}
        GROUP BY 1 ORDER BY baskets DESC
    """).df()

    if not loy.empty:
        print()
        print("  PANEL D — LOYALTY")
        hr()
        print(f"  {'Channel':<13}{'Baskets':>10}{'Redeem':>9}{'Rate':>8}"
              f"{'Value $':>11}{'Redeem bkt':>12}{'Other bkt':>11}")
        hr()
        for _, r in loy.iterrows():
            rate = r.redeemed / r.baskets * 100 if r.baskets else 0
            print(f"  {r.channel:<13}{r.baskets:>10,}{int(r.redeemed):>9,}"
                  f"{rate:>7.1f}%{r.redeem_val:>11,.0f}"
                  f"{fmt(r.avg_redeem_bkt,2):>12}{fmt(r.avg_other_bkt,2):>11}")
        tot_r = loy.redeemed.sum()
        print()
        print(f"  Redemption reached {tot_r/loy.baskets.sum()*100:.1f}% of baskets, "
              f"${loy.redeem_val.sum():,.0f} "
              f"({loy.redeem_val.sum()/tot_net*100:.1f}% of net sales).")
        print("  Redeemer baskets are larger by construction (offers require a")
        print("  specific purchase) — not evidence of incremental lift.")

    print()
    hr("=")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
