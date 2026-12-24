#!/usr/bin/env python3
"""
Three small tabs in the "Cerebral" Google Sheet for the weekly idea panel.

The panel that reviews Union Square's numbers every week can only read the
Google Sheet, and until now the Sheet held one table (agg_category_week). It
kept asking for three things that are already in tta.duckdb. This script
publishes them as totals only: no customer keys, no basket ids, no names.

    python publish_panel_sheets.py --src ..\\tta.duckdb --dry-run   # look, write nothing
    python publish_panel_sheets.py --src /tmp/tta_work/tta.duckdb  # write the three tabs

TABS (in-store sales only, returns left out, same ISO weeks as agg_category_week)

  agg_hour_week          one row per store x ISO week x day of week x hour
      store_key, iso_year, iso_week
      day_of_week   1 = Monday ... 7 = Sunday (the real calendar day)
      hour          0-23, the real clock hour the sale was rung up
      baskets, net_sales, gross_margin
      Covers the newest HOUR_WEEKS weeks (enough for a year-on-year read).
      Note: the business week ends Monday 01:00, so a sale at 00:30 on a
      Monday sits in the week before, with day_of_week = 1.

  agg_newret_week        one row per store x ISO week (store_key 0 = all stores)
      baskets                 every in-store basket
      baskets_with_customer   baskets tied to any customer key
      baskets_resolved        baskets tied to a real loyalty id (not a name hash)
      customers_resolved      distinct loyalty ids that week
      new_customers           of those, ids whose FIRST EVER purchase (any store,
                              any channel, whole loaded history) fell in this week
      returning_customers     the rest
      baskets_new, baskets_returning, margin_new, margin_returning
      customers_all, new_customers_all, returning_customers_all,
      baskets_new_all, baskets_returning_all, margin_new_all, margin_returning_all
                              the same split over EVERY customer key, including
                              the name-hash keys given to people with no loyalty id
      Customer counts under MIN_CUSTOMERS are left blank.
      Which to use: a first-time visitor rarely has a loyalty id yet, so the
      loyalty-id columns see almost no new customers (61 across all four
      stores in ISO 2026 week 49). Use the _all columns for "how many new
      people came in". They lean low, because two people with the same name
      share one name-hash key and the second one looks like a returner, so
      trust the trend more than the level. Early weeks of a store's history
      overstate "new" because there is no earlier history.

  agg_flower_size_week   one row per store x ISO week x pack size
      size_bucket   1g | 3.5g (eighth) | 7g (quarter) | 14g (half oz) |
                    28g (ounce) | over 28g (bulk) | other size | size not in name
                    ("over 28g" is the 56g / 70g / 84g bags; "other size" is
                    odd packs such as 4g moon rocks)
      units, net_sales, gross_margin, baskets_containing
      The size is read out of the product name. --dry-run prints how much of
      flower sales could not be sized and the top product names that failed.

SAFETY
  * Reads tta.duckdb read-only. Never writes to it.
  * Builds all three tables first and only then touches the Sheet, so a
    failure leaves the Sheet as it was.
  * Runs as its own refresh step with continue-on-error, so a problem here
    never blocks the dashboard.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

import duckdb
import pandas as pd

SRC_DB = Path("..") / "tta.duckdb"
CHANNEL = "In-Store"
HOUR_WEEKS = 62              # newest weeks kept in agg_hour_week
MIN_CUSTOMERS = 25           # small-cell rule, same as the dash file
MAX_ROWS = 60_000            # a tab bigger than this is a bug, not data

TABS = ["agg_hour_week", "agg_newret_week", "agg_flower_size_week"]

RESOLVED = "regexp_matches(CAST(customer_key AS VARCHAR), '^[0-9]+$')"

FORBIDDEN_COL = re.compile(r"(customer_key|customer_id|basket_id|phone|email|address|patient|alpine_id|"
                           r"display_name|first_name|last_name|hash|^name$|^product$)", re.I)

# ---------------------------------------------------------------------------
# flower pack size, read from the product name
# ---------------------------------------------------------------------------
BUCKETS = ["1g", "3.5g (eighth)", "7g (quarter)", "14g (half oz)", "28g (ounce)",
           "over 28g (bulk)", "other size", "size not in name"]
_STANDARD = [(1.0, "1g"), (3.5, "3.5g (eighth)"), (7.0, "7g (quarter)"),
             (14.0, "14g (half oz)"), (28.0, "28g (ounce)")]

_GRAMS = re.compile(r"(?<![\d.])(\d+\.\d+|\.\d+|\d+)\s*(?:grams?|gr|g)\b")
_OZ_FRAC = re.compile(r"(?<![\d/])(1/8|1/4|1/2)\s*(?:th)?\s*(?:oz|ounce)")
_OZ_NUM = re.compile(r"(?<![\d./])(\d+\.\d+|\.\d+|\d+)\s*(?:oz|ounces?)\b")
_WORDS = [(re.compile(r"\beighths?\b"), "3.5g (eighth)"),
          (re.compile(r"\bquarters?\b"), "7g (quarter)"),
          (re.compile(r"\bhalf\s*(?:oz|ounce)\b"), "14g (half oz)"),
          (re.compile(r"\b(?:oz|ounce)\b"), "28g (ounce)")]


def _from_grams(g: float) -> str:
    for std, name in _STANDARD:
        if abs(g - std) <= 0.06 * std + 0.01:      # 3.5 vs 3.54, 28 vs 28.3
            return name
    if g > 28.0 * 1.06 + 0.01:                     # 56g, 70g, 84g bags
        return "over 28g (bulk)"
    return "other size"


def size_bucket(product) -> str:
    """Pack size of a flower product, from its name. Pure function."""
    if product is None:
        return "size not in name"
    s = str(product).lower()
    m = _GRAMS.search(s)
    if m:
        return _from_grams(float(m.group(1)))
    m = _OZ_FRAC.search(s)
    if m:
        return {"1/8": "3.5g (eighth)", "1/4": "7g (quarter)", "1/2": "14g (half oz)"}[m.group(1)]
    m = _OZ_NUM.search(s)
    if m:
        return _from_grams(float(m.group(1)) * 28.0)
    for rx, name in _WORDS:
        if rx.search(s):
            return name
    return "size not in name"


# ---------------------------------------------------------------------------
# the three tables
# ---------------------------------------------------------------------------
def build_hour(con: duckdb.DuckDBPyConnection, weeks: int = HOUR_WEEKS) -> pd.DataFrame:
    return con.execute(f"""
        WITH wk AS (
            SELECT DISTINCT iso_year, iso_week FROM fact_basket
            WHERE NOT is_return AND channel = '{CHANNEL}'
            ORDER BY iso_year DESC, iso_week DESC LIMIT {int(weeks)}
        )
        SELECT b.store_key, b.iso_year, b.iso_week, b.day_of_week,
               CAST(hour(b.txn_ts) AS INTEGER)      AS hour,
               COUNT(*)                             AS baskets,
               ROUND(SUM(b.basket_net), 2)          AS net_sales,
               ROUND(SUM(b.basket_margin), 2)       AS gross_margin
        FROM fact_basket b JOIN wk USING (iso_year, iso_week)
        WHERE NOT b.is_return AND b.channel = '{CHANNEL}'
        GROUP BY 1,2,3,4,5
        ORDER BY b.iso_year DESC, b.iso_week DESC, b.store_key, b.day_of_week, hour
    """).df()


def build_newret(con: duckdb.DuckDBPyConnection, min_customers: int = MIN_CUSTOMERS) -> pd.DataFrame:
    df = con.execute(f"""
        WITH first AS (          -- first ever purchase, whole history, any store or channel
            SELECT customer_key,
                   arg_min(iso_year, txn_ts) AS fy,
                   arg_min(iso_week, txn_ts) AS fw
            FROM fact_basket
            WHERE NOT is_return AND customer_key IS NOT NULL
            GROUP BY 1
        ),
        b AS (
            SELECT fb.store_key, fb.iso_year, fb.iso_week, fb.customer_key,
                   fb.basket_margin,
                   (fb.customer_key IS NOT NULL)                              AS known,
                   (fb.customer_key IS NOT NULL AND {RESOLVED.replace('customer_key', 'fb.customer_key')}) AS resolved,
                   (f.fy = fb.iso_year AND f.fw = fb.iso_week)                AS is_new
            FROM fact_basket fb LEFT JOIN first f USING (customer_key)
            WHERE NOT fb.is_return AND fb.channel = '{CHANNEL}'
        ),
        g AS (
            SELECT store_key, iso_year, iso_week, customer_key, basket_margin, known, resolved, is_new FROM b
            UNION ALL
            SELECT 0 AS store_key, iso_year, iso_week, customer_key, basket_margin, known, resolved, is_new FROM b
        )
        SELECT store_key, iso_year, iso_week,
               COUNT(*)                                                       AS baskets,
               COUNT(*) FILTER (WHERE known)                                  AS baskets_with_customer,
               COUNT(*) FILTER (WHERE resolved)                               AS baskets_resolved,
               COUNT(DISTINCT customer_key) FILTER (WHERE resolved)           AS customers_resolved,
               COUNT(DISTINCT customer_key) FILTER (WHERE resolved AND is_new)     AS new_customers,
               COUNT(DISTINCT customer_key) FILTER (WHERE resolved AND NOT is_new) AS returning_customers,
               COUNT(*) FILTER (WHERE resolved AND is_new)                    AS baskets_new,
               COUNT(*) FILTER (WHERE resolved AND NOT is_new)                AS baskets_returning,
               ROUND(COALESCE(SUM(basket_margin) FILTER (WHERE resolved AND is_new), 0), 2)     AS margin_new,
               ROUND(COALESCE(SUM(basket_margin) FILTER (WHERE resolved AND NOT is_new), 0), 2) AS margin_returning,
               COUNT(DISTINCT customer_key) FILTER (WHERE known)              AS customers_all,
               COUNT(DISTINCT customer_key) FILTER (WHERE known AND is_new)       AS new_customers_all,
               COUNT(DISTINCT customer_key) FILTER (WHERE known AND NOT is_new)   AS returning_customers_all,
               COUNT(*) FILTER (WHERE known AND is_new)                       AS baskets_new_all,
               COUNT(*) FILTER (WHERE known AND NOT is_new)                   AS baskets_returning_all,
               ROUND(COALESCE(SUM(basket_margin) FILTER (WHERE known AND is_new), 0), 2)     AS margin_new_all,
               ROUND(COALESCE(SUM(basket_margin) FILTER (WHERE known AND NOT is_new), 0), 2) AS margin_returning_all
        FROM g GROUP BY 1,2,3
        ORDER BY iso_year DESC, iso_week DESC, store_key
    """).df()
    # small-cell rule: a customer count under the threshold is blanked, along
    # with the basket and margin figures that describe the same few people
    for cnt, deps in (("new_customers", ["baskets_new", "margin_new"]),
                      ("returning_customers", ["baskets_returning", "margin_returning"]),
                      ("customers_resolved", []),
                      ("new_customers_all", ["baskets_new_all", "margin_new_all"]),
                      ("returning_customers_all", ["baskets_returning_all", "margin_returning_all"]),
                      ("customers_all", [])):
        small = df[cnt] < min_customers
        for c in [cnt] + deps:
            df[c] = df[c].astype(object).where(~small, None)
    return df


def build_flower(con: duckdb.DuckDBPyConnection) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Returns (the tab, a per-product-name table used only by --dry-run)."""
    names = con.execute(f"""
        SELECT product, SUM(net_sales) AS net_sales, SUM(units) AS units
        FROM fact_line
        WHERE NOT is_return AND channel = '{CHANNEL}' AND category = 'Flower'
        GROUP BY 1
    """).df()
    names["size_bucket"] = [size_bucket(p) for p in names["product"]]
    con.register("_flower_size", names[["product", "size_bucket"]])
    df = con.execute(f"""
        SELECT l.store_key, l.iso_year, l.iso_week, s.size_bucket,
               ROUND(SUM(l.units), 2)        AS units,
               ROUND(SUM(l.net_sales), 2)    AS net_sales,
               ROUND(SUM(l.gross_margin), 2) AS gross_margin,
               COUNT(DISTINCT l.basket_id)   AS baskets_containing
        FROM fact_line l
        JOIN _flower_size s ON s.product IS NOT DISTINCT FROM l.product
        WHERE NOT l.is_return AND l.channel = '{CHANNEL}' AND l.category = 'Flower'
        GROUP BY 1,2,3,4
        ORDER BY l.iso_year DESC, l.iso_week DESC, l.store_key, s.size_bucket
    """).df()
    con.unregister("_flower_size")
    return df, names


def build_all(con: duckdb.DuckDBPyConnection) -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
    flower, names = build_flower(con)
    tabs = {"agg_hour_week": build_hour(con),
            "agg_newret_week": build_newret(con),
            "agg_flower_size_week": flower}
    for tab, df in tabs.items():
        bad = [c for c in df.columns if FORBIDDEN_COL.search(c)]
        if bad:
            raise RuntimeError(f"{tab} carries identifying column(s) {bad} - refusing to publish")
        if len(df) > MAX_ROWS:
            raise RuntimeError(f"{tab} has {len(df):,} rows, above the {MAX_ROWS:,} cap")
    return tabs, names


# ---------------------------------------------------------------------------
# report (what --dry-run prints; also printed on a real run)
# ---------------------------------------------------------------------------
def pick_full_week(recent) -> tuple[int, int]:
    """recent = [(iso_year, iso_week, baskets), ...] newest first. Returns the
    newest week with at least half the baskets of the biggest one listed."""
    top = max(int(r[2]) for r in recent)
    for yy, ww, n in recent:
        if int(n) * 2 >= top:
            return int(yy), int(ww)
    return int(recent[0][0]), int(recent[0][1])


def report(con: duckdb.DuckDBPyConnection, tabs: dict[str, pd.DataFrame], names: pd.DataFrame) -> None:
    hour, newret, flower = (tabs[t] for t in TABS)
    recent = con.execute(f"""SELECT iso_year, iso_week, COUNT(*) AS n FROM fact_basket
                             WHERE NOT is_return AND channel = '{CHANNEL}'
                             GROUP BY 1, 2 ORDER BY 1 DESC, 2 DESC LIMIT 6""").fetchall()
    if not recent:
        print("  no in-store sales found in this database")
        return
    # An old copy of the database can end on a sliver of a week (a few dozen
    # baskets). The checks below use the newest week that looks whole: at
    # least half the size of the biggest of the last six.
    y, w = pick_full_week(recent)
    print(f"  newest week in this database: ISO {int(recent[0][0])} week {int(recent[0][1])}")
    if (y, w) != (int(recent[0][0]), int(recent[0][1])):
        print(f"  that week is only a sliver here, so the checks use ISO {y} week {w}")
    for tab in TABS:
        print(f"  {tab:<22} {len(tabs[tab]):>7,} rows")

    print(f"\n  CHECK 1 - hours add up to the week (ISO {y} week {w}, in-store baskets)")
    has_agg = con.execute("SELECT COUNT(*) FROM duckdb_tables() WHERE table_name='agg_category_week'").fetchone()[0]
    for sk in sorted(hour["store_key"].unique()):
        mine = int(hour[(hour.store_key == sk) & (hour.iso_year == y) & (hour.iso_week == w)]["baskets"].sum())
        line = f"    store {sk}: {mine:,} baskets across the hours"
        if has_agg:
            ref = con.execute(f"""SELECT MAX(total_baskets) FROM agg_category_week
                                  WHERE store_key={int(sk)} AND iso_year={y} AND iso_week={w}
                                    AND channel='{CHANNEL}'""").fetchone()[0]
            if ref is not None:
                line += f" | agg_category_week says {int(ref):,} -> " + ("MATCH" if int(ref) == mine else "DIFFERENT")
        print(line)

    print(f"\n  CHECK 2 - how much of the traffic new/returning can see (ISO {y} week {w})")
    nw = newret[(newret.iso_year == y) & (newret.iso_week == w)]
    for _, r in nw.iterrows():
        b = int(r["baskets"]) or 1
        label = "all stores" if int(r["store_key"]) == 0 else f"store {int(r['store_key'])}"
        def _n(col):
            v = r[col]
            return "blank" if v is None or pd.isna(v) else f"{int(v):,}"
        print(f"    {label:<10} {b:>6,} baskets | with a loyalty id {int(r['baskets_resolved'])/b:5.1%}"
              f" | loyalty ids only: new {_n('new_customers')}, returning {_n('returning_customers')}"
              f" | every customer key: new {_n('new_customers_all')}, returning {_n('returning_customers_all')}")
    print(f"    (blank = under {MIN_CUSTOMERS} customers, left out on purpose)")

    print("\n  CHECK 3 - flower pack sizes read from product names (whole history, in-store)")
    tot = float(names["net_sales"].sum()) or 1.0
    by = names.groupby("size_bucket")["net_sales"].sum()
    for bkt in BUCKETS:
        v = float(by.get(bkt, 0.0))
        print(f"    {bkt:<18} {v/tot:6.1%} of flower sales")
    miss = names[names["size_bucket"].isin(["size not in name", "other size", "over 28g (bulk)"])].sort_values("net_sales", ascending=False)
    unsized = float(names.loc[names["size_bucket"] == "size not in name", "net_sales"].sum()) / tot
    print(f"    could not be sized: {unsized:.1%} of flower sales")
    if len(miss):
        print("    top product names that did not land in a standard size (name -> bucket, share of flower sales):")
        for _, r in miss.head(25).iterrows():
            nm = str(r["product"]).encode("ascii", "replace").decode("ascii")
            print(f"      {nm[:70]:<70} -> {r['size_bucket']:<16} {float(r['net_sales'])/tot:5.1%}")


# ---------------------------------------------------------------------------
# Sheets
# ---------------------------------------------------------------------------
def write_sheets(tabs: dict[str, pd.DataFrame], sheet_id: str) -> None:
    import gspread
    from tta_drive import credentials

    wb = gspread.authorize(credentials()).open_by_key(sheet_id)
    for tab, df in tabs.items():
        out = df.astype(object).where(pd.notna(df), "")
        values = [out.columns.tolist()] + out.values.tolist()
        try:
            ws = wb.worksheet(tab)
            ws.clear()
        except gspread.WorksheetNotFound:
            ws = wb.add_worksheet(tab, rows=len(df) + 10, cols=max(len(df.columns), 5))
        ws.update(values, value_input_option="RAW")
        print(f"    published {tab}: {len(df):,} rows")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--src", default=str(SRC_DB), help="path to tta.duckdb (opened read-only)")
    ap.add_argument("--dry-run", action="store_true", help="build and report, write nothing to the Sheet")
    args = ap.parse_args()

    src = Path(args.src)
    if not src.exists():
        print(f"RESULT: STOPPED - database not found at {src}")
        return 1
    con = duckdb.connect(str(src), read_only=True)
    try:
        tabs, names = build_all(con)
        report(con, tabs, names)
    finally:
        con.close()

    if args.dry_run:
        print("\nRESULT: OK - dry run only, nothing was written to the Sheet")
        return 0

    sheet_id = os.environ.get("TTA_SHEET_ID")
    if not sheet_id:
        print("\nRESULT: STOPPED - TTA_SHEET_ID is not set, nothing was written")
        return 1
    print("\n  writing to the Sheet")
    write_sheets(tabs, sheet_id)
    print("\nRESULT: OK - three panel tabs published")
    return 0


if __name__ == "__main__":
    sys.exit(main())
