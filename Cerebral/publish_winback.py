"""
publish_winback.py -- build the win-back tables (dash_winback_*) in cerebral_dash.duckdb.

Runs from Cerebral/ AFTER publish.py has built the dash file. It ATTACHes the
source DB read-only as `src`, reads fact_line and fact_basket, and writes
aggregate-only tables. No customer_key, basket_id or any other identifier is
written -- a leak check on the column names runs at the end and raises if one
slips through.

    python publish_winback.py --src ../tta.duckdb --dash cerebral_dash.duckdb
    python publish_winback.py --check          # row counts of the win-back tables

WHAT IT MEASURES
  The Promo Lab "Win-back model" used to ask the reader to guess a win-back
  rate. These tables replace the guess with what history shows: of the
  customers who stopped buying a category, how many came back on their own.

  * A purchase in a segment = a non-return basket with a known customer and
    more than $0 of the category in it (a free gift line does not count).
    Several baskets on one day count as one purchase day; the first basket of
    the day stands for it.
  * Segments: store x category (store_key 1-4) and chain x category
    (store_key 0: the customer's purchases of the category at ANY store).
  * Lapsed at L days (L = 30, 45, 60): the customer bought, and the next L
    days passed with no purchase in the segment. The "lapse day" is purchase
    day + L. A next purchase exactly L days later is NOT a lapse; L+1 is.
    A lapse only counts once its day has been reached in the data.
  * Cohort = everyone whose lapse day falls in a calendar month. A customer
    can lapse again later (buy, go quiet again), so one person can sit in
    several cohorts, but never twice in one month.
  * Natural return = bought in the segment again within 30 / 60 days AFTER the
    lapse day (lapse day + 1 .. lapse day + 30 / 60). Nothing here knows about
    offers: this is simply what happened, offers or not.
  * A cohort is "closed" when its last lapse day + 60 is on or before the last
    day of data, so everyone in it has had the full 60 days. Newer cohorts are
    "accruing": the lapsed count is published, the return figures are NULL.
  * Return basket = the first basket of the return day. "With a discount" means
    that basket had a non-zero discount_amt or used a loyalty redemption.
    This is a description of who came back, NOT the effect of a discount.

SMALL-CELL RULE (MIN_CUSTOMERS, default 25)
  A figure is only published when it rests on at least MIN_CUSTOMERS distinct
  customers:
    * a cohort / segment with fewer lapsed customers keeps its row but every
      number is NULL (status / suppressed says so);
    * return-basket averages need that many customers who returned;
    * the with / without discount basket averages need that many each;
    * newly_lapsed below the threshold is NULL.
  Return COUNTS inside a published cohort are kept (they are the rate times a
  base of 25+), which is the usual reading of the rule.

TABLES (column names are the contract with winback_tab.py and checks.py)
  dash_winback_cohort   one row per store_key x category x lapse_days x cohort_month
      store_key      INTEGER  1-4, 0 = chain
      category       VARCHAR
      lapse_days     INTEGER  30 / 45 / 60
      cohort_month   DATE     first day of the month the lapse days fall in
      status         VARCHAR  'closed' | 'accruing' | 'suppressed'
      lapsed         BIGINT   customers who crossed the lapse line that month
      returned_30    BIGINT   ... of whom bought again within 30 days (closed only)
      returned_60    BIGINT   ... within 60 days (closed only)
      rate_30        DOUBLE   returned_30 / lapsed, 0-1 (closed only)
      rate_60        DOUBLE   returned_60 / lapsed, 0-1 (closed only)

  dash_winback_segment  one row per store_key x category x lapse_days, the last
                        POOL_MONTHS closed cohorts added together
      store_key, category, lapse_days   as above
      suppressed       BOOLEAN  TRUE = under the small-cell rule, numbers NULL
      cohorts          INTEGER  closed months pooled
      first_cohort     DATE
      last_cohort      DATE
      lapsed           BIGINT   lapses in those months (a person who lapses twice counts twice)
      lapsed_people    BIGINT   distinct customers behind `lapsed`
      returned_30      BIGINT
      returned_60      BIGINT
      rate_30          DOUBLE
      rate_60          DOUBLE
      return_net_mean    DOUBLE  mean basket_net of the return basket (returns within 60 days)
      return_net_median  DOUBLE  median of the same
      return_cat_net_mean DOUBLE mean spend on the category itself in that basket
      returned_60_disc   BIGINT  returns within 60 days whose basket carried a discount
      returned_60_nodisc BIGINT  ... and those that did not
      disc_net_mean      DOUBLE  mean return basket_net, discounted returns
      nodisc_net_mean    DOUBLE  mean return basket_net, the others
      newly_lapsed     BIGINT   customers whose lapse day fell in the last 30 days of data
                                and who have not bought in the segment since

  dash_winback_meta     one row
      data_first, data_through  DATE   first / last sales day read
      min_customers             INTEGER the small-cell threshold used
      pool_months               INTEGER
      lapse_windows             VARCHAR '30,45,60'
      closed_cohorts            INTEGER distinct closed months
      cells_suppressed          INTEGER cohort + segment rows blanked by the rule
      built_at                  TIMESTAMP

NOT BUILT: brand-level return rates. Brand x store x month cells are thin and
cannot be checked against the threshold without the real data, so brands stay
on the descriptive view (dash_promo_brand).

CAVEATS THE TAB REPEATS
  * Customer identity is imperfect. A walk-in keyed by name hash who later
    joins loyalty can look like one customer who lapsed and a new one who
    appeared, so lapsing is somewhat overstated and returning understated.
  * fact_line.net_sales is quantity x the period-average price, so the
    category spend in a return basket is approximate; basket_net is exact.

Also here: break_even(), the arithmetic behind the tab's calculator, as a pure
function so dev/test_winback.py can check it by hand.
"""
from __future__ import annotations

import argparse
import os
import datetime as dt
import re
import sys
import time
from pathlib import Path

import duckdb

SRC_DB = Path("..") / "tta.duckdb"
DASH_DB = Path("cerebral_dash.duckdb")

TABLES = ["dash_winback_cohort", "dash_winback_segment", "dash_winback_meta"]
MIN_CUSTOMERS = 25           # small-cell threshold (the privacy rule for the dash file)
LAPSE_WINDOWS = (30, 45, 60)
FOLLOW_SHORT, FOLLOW_LONG = 30, 60
POOL_MONTHS = 12             # closed cohorts pooled into dash_winback_segment
NEW_LAPSE_DAYS = 30          # "newly lapsed" = lapse day within this many days of the data's end

FORBIDDEN_COL = re.compile(r"(customer_key|customer_id|basket_id|phone|email|address|patient|alpine_id|"
                           r"display_name|first_name|last_name|hash|^name$)", re.I)


# ---------------------------------------------------------------------------
# the calculator's arithmetic
# ---------------------------------------------------------------------------
def break_even(natural_rate: float, discount: float, margin: float,
               pool: float | None = None, spend: float | None = None) -> dict:
    """How many EXTRA customers must an offer bring back to pay for itself?

    natural_rate  share of lapsed customers who come back anyway (0-1)
    discount      offer depth on the category (0-1)
    margin        gross margin on the category at full price (0-1)
    pool, spend   optional: lapsed customers offered, and category spend per
                  return visit at shelf price, to put dollars on it

    Per lapsed customer offered, with spend S at shelf price:
        given away to people who would have come back anyway = natural_rate x S x discount
        earned on each extra customer, after their discount  = S x (margin - discount)
        break-even extra rate = natural_rate x discount / (margin - discount)
    S cancels, so the break-even rate does not depend on basket size.

    verdict:
        'never'      discount >= margin: every extra sale loses money
        'impossible' natural + extra needed is more than everyone who lapsed
        'steep'      needs more extra customers than come back on their own
        'possible'   otherwise (a threshold to beat, not a forecast)
    """
    r = min(max(float(natural_rate), 0.0), 1.0)
    d = min(max(float(discount), 0.0), 1.0)
    m = float(margin)
    out = dict(natural_rate=r, discount=d, margin=m, extra_rate=None, total_rate=None,
               verdict="never", per_100_anyway=r * 100, per_100_extra=None)
    if m - d > 1e-9:
        x = r * d / (m - d)
        out.update(extra_rate=x, total_rate=r + x, per_100_extra=x * 100)
        out["verdict"] = "impossible" if r + x > 1 + 1e-9 else "steep" if x > r + 1e-9 else "possible"
    if pool is not None and spend is not None:
        anyway = r * pool
        out["anyway"] = anyway
        out["giveaway"] = anyway * spend * d                      # margin handed to the come-back-anyway group
        out["margin_per_extra"] = spend * (m - d)
        out["extra_needed"] = None if out["extra_rate"] is None else out["extra_rate"] * pool
    return out


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _to_date(k: int) -> dt.date:
    return dt.date(k // 10000, (k // 100) % 100, k % 100)


def _cols(con, table: str, schema_prefix: str) -> set:
    db = schema_prefix.rstrip(".") or con.execute("SELECT current_database()").fetchone()[0]
    return {r[0] for r in con.execute(
        "SELECT column_name FROM duckdb_columns() WHERE database_name = ? AND table_name = ?",
        [db, table]).fetchall()}


def leak_check(con) -> list[str]:
    """Column names in dash_winback_* that look like identifiers."""
    bad = []
    for (t,) in con.execute("SELECT table_name FROM duckdb_tables() WHERE database_name = current_database() "
                            "AND table_name LIKE 'dash_winback_%'").fetchall():
        for row in con.execute(f"PRAGMA table_info('{t}')").fetchall():
            if FORBIDDEN_COL.search(row[1]):
                bad.append(f"{t}.{row[1]}")
    return bad


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------
def build_winback(con, src_attached: bool = True, min_customers: int = MIN_CUSTOMERS,
                  pool_months: int = POOL_MONTHS) -> dict:
    """All-or-nothing wrapper: if any stage fails, the dash file is left exactly
    as it was (no half-written dash_winback_* tables, no customer-level temp
    tables), so one failed feature cannot block the rest of the Monday upload."""
    con.execute("BEGIN TRANSACTION")
    try:
        out = _build_winback(con, src_attached=src_attached, min_customers=min_customers,
                             pool_months=pool_months)
        con.execute("COMMIT")
        return out
    except BaseException:
        con.execute("ROLLBACK")
        raise


def _build_winback(con, src_attached: bool = True, min_customers: int = MIN_CUSTOMERS,
                   pool_months: int = POOL_MONTHS) -> dict:
    """Write the dash_winback_* tables into the database `con` is connected to.

    src_attached=True: fact_line / fact_basket are read from the attached
    database `src`; False: they are in the main schema (tests).
    Returns {table: rowcount}.
    """
    S = "src." if src_attached else ""
    n = int(min_customers)
    bcols = _cols(con, "fact_basket", S)
    first_dk, last_dk = con.execute(
        f"SELECT min(date_key), max(date_key) FROM {S}fact_basket WHERE NOT is_return").fetchone()
    if last_dk is None:
        raise SystemExit("fact_basket is empty -- nothing to build")
    first_day, last_day = _to_date(first_dk), _to_date(last_dk)
    disc = " OR ".join(x for x in (
        "coalesce(b.discount_amt, 0) <> 0" if "discount_amt" in bcols else None,
        "coalesce(b.used_redemption, FALSE)" if "used_redemption" in bcols else None) if x) or "FALSE"
    if disc == "FALSE":
        print("  ! fact_basket has neither discount_amt nor used_redemption - every return counts as 'no discount'")
    print(f"  sales data {first_day} -> {last_day}; lapse windows {LAPSE_WINDOWS}; "
          f"small-cell threshold {n} customers")

    # 1. one row per customer x segment x purchase day (first basket of the day),
    #    store segments and the chain segment (store 0) stacked.
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE wb_days AS
        WITH lc AS (
            SELECT basket_id, store_key, category, sum(net_sales) AS cat_net
            FROM {S}fact_line
            WHERE NOT is_return AND category IS NOT NULL
            GROUP BY 1, 2, 3 HAVING sum(net_sales) > 0
        ),
        bc AS (
            SELECT b.store_key, lc.category, b.customer_key AS ck,
                   make_date(b.date_key // 10000, (b.date_key // 100) % 100, b.date_key % 100) AS day,
                   b.txn_ts, b.basket_net, lc.cat_net, ({disc}) AS disc
            FROM lc JOIN {S}fact_basket b
              ON b.basket_id = lc.basket_id AND b.store_key = lc.store_key
            WHERE NOT b.is_return AND b.customer_key IS NOT NULL
        ),
        seg AS (
            SELECT store_key AS seg_store, * EXCLUDE (store_key) FROM bc
            UNION ALL
            SELECT 0 AS seg_store, * EXCLUDE (store_key) FROM bc
        )
        SELECT seg_store, category, ck, day,
               arg_min(basket_net, txn_ts) AS bnet,
               arg_min(cat_net, txn_ts)    AS cnet,
               arg_min(disc, txn_ts)       AS disc
        FROM seg GROUP BY 1, 2, 3, 4""")

    # 2. each purchase day with the NEXT purchase day in the same segment.
    con.execute("""
        CREATE OR REPLACE TEMP TABLE wb_seq AS
        SELECT seg_store, category, ck, day,
               lead(day)  OVER w AS next_day,
               lead(bnet) OVER w AS next_bnet,
               lead(cnet) OVER w AS next_cnet,
               lead(disc) OVER w AS next_disc
        FROM wb_days
        WINDOW w AS (PARTITION BY seg_store, category, ck ORDER BY day)""")
    con.execute("DROP TABLE wb_days")

    # 3. lapse events for every window. back = days from the lapse day to the next purchase.
    last_sql = f"DATE '{last_day}'"
    parts = []
    for L in LAPSE_WINDOWS:
        parts.append(f"""
            SELECT seg_store, category, ck, {L} AS lapse_days,
                   day + {L} AS lapse_day,
                   date_diff('day', day + {L}, next_day) AS back,
                   next_bnet, next_cnet, next_disc
            FROM wb_seq
            WHERE (next_day IS NULL OR date_diff('day', day, next_day) > {L})
              AND day + {L} <= {last_sql}""")
    con.execute("CREATE OR REPLACE TEMP TABLE wb_ev AS " + " UNION ALL ".join(parts))
    con.execute("DROP TABLE wb_seq")
    # a cohort month is closed when its last day + 60 is inside the data
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE wb_evm AS
        SELECT *, CAST(date_trunc('month', lapse_day) AS DATE) AS cohort_month,
               (last_day(lapse_day) + {FOLLOW_LONG} <= {last_sql}) AS closed
        FROM wb_ev""")
    con.execute("DROP TABLE wb_ev")

    for t in TABLES:
        con.execute(f"DROP TABLE IF EXISTS {t}")

    # 4. monthly cohorts
    con.execute(f"""
        CREATE TABLE dash_winback_cohort AS
        WITH g AS (
            SELECT seg_store AS store_key, category, lapse_days, cohort_month,
                   bool_and(closed) AS closed,
                   count(*) AS lapsed, count(DISTINCT ck) AS people,
                   count(*) FILTER (WHERE back <= {FOLLOW_SHORT}) AS r30,
                   count(*) FILTER (WHERE back <= {FOLLOW_LONG})  AS r60
            FROM wb_evm GROUP BY 1, 2, 3, 4
        )
        SELECT CAST(store_key AS INTEGER) AS store_key, category,
               CAST(lapse_days AS INTEGER) AS lapse_days, cohort_month,
               CASE WHEN people < {n} THEN 'suppressed' WHEN closed THEN 'closed' ELSE 'accruing' END AS status,
               CASE WHEN people >= {n} THEN lapsed END AS lapsed,
               CASE WHEN people >= {n} AND closed THEN r30 END AS returned_30,
               CASE WHEN people >= {n} AND closed THEN r60 END AS returned_60,
               CASE WHEN people >= {n} AND closed THEN r30 / lapsed::DOUBLE END AS rate_30,
               CASE WHEN people >= {n} AND closed THEN r60 / lapsed::DOUBLE END AS rate_60
        FROM g ORDER BY 1, 2, 3, 4""")

    # 5. segments: the last `pool_months` closed cohorts pooled, plus the newly lapsed
    con.execute(f"""
        CREATE TABLE dash_winback_segment AS
        WITH months AS (
            SELECT lapse_days, cohort_month,
                   row_number() OVER (PARTITION BY lapse_days ORDER BY cohort_month DESC) AS rn
            FROM (SELECT DISTINCT lapse_days, cohort_month FROM wb_evm WHERE closed)
        ),
        ev AS (
            SELECT e.* FROM wb_evm e
            JOIN months m ON m.lapse_days = e.lapse_days AND m.cohort_month = e.cohort_month
            WHERE m.rn <= {int(pool_months)}
        ),
        g AS (
            SELECT seg_store, category, lapse_days,
                   count(DISTINCT cohort_month) AS cohorts,
                   min(cohort_month) AS first_cohort, max(cohort_month) AS last_cohort,
                   count(*) AS lapsed, count(DISTINCT ck) AS people,
                   count(*) FILTER (WHERE back <= {FOLLOW_SHORT}) AS r30,
                   count(*) FILTER (WHERE back <= {FOLLOW_LONG})  AS r60,
                   count(DISTINCT ck) FILTER (WHERE back <= {FOLLOW_LONG}) AS r60_people,
                   avg(next_bnet)    FILTER (WHERE back <= {FOLLOW_LONG}) AS net_mean,
                   median(next_bnet) FILTER (WHERE back <= {FOLLOW_LONG}) AS net_median,
                   avg(next_cnet)    FILTER (WHERE back <= {FOLLOW_LONG}) AS cat_mean,
                   count(*) FILTER (WHERE back <= {FOLLOW_LONG} AND next_disc)     AS r60_disc,
                   count(*) FILTER (WHERE back <= {FOLLOW_LONG} AND NOT next_disc) AS r60_nodisc,
                   count(DISTINCT ck) FILTER (WHERE back <= {FOLLOW_LONG} AND next_disc)     AS disc_people,
                   count(DISTINCT ck) FILTER (WHERE back <= {FOLLOW_LONG} AND NOT next_disc) AS nodisc_people,
                   avg(next_bnet) FILTER (WHERE back <= {FOLLOW_LONG} AND next_disc)     AS disc_mean,
                   avg(next_bnet) FILTER (WHERE back <= {FOLLOW_LONG} AND NOT next_disc) AS nodisc_mean
            FROM ev GROUP BY 1, 2, 3
        ),
        fresh AS (
            SELECT seg_store, category, lapse_days, count(DISTINCT ck) AS newly
            FROM wb_evm
            WHERE back IS NULL AND lapse_day > {last_sql} - {NEW_LAPSE_DAYS}
            GROUP BY 1, 2, 3
        ),
        keys AS (
            SELECT seg_store, category, lapse_days FROM g
            UNION SELECT seg_store, category, lapse_days FROM fresh
        )
        SELECT CAST(k.seg_store AS INTEGER) AS store_key, k.category,
               CAST(k.lapse_days AS INTEGER) AS lapse_days,
               (coalesce(g.people, 0) < {n}) AS suppressed,
               CASE WHEN g.people >= {n} THEN CAST(g.cohorts AS INTEGER) END AS cohorts,
               CASE WHEN g.people >= {n} THEN g.first_cohort END AS first_cohort,
               CASE WHEN g.people >= {n} THEN g.last_cohort END  AS last_cohort,
               CASE WHEN g.people >= {n} THEN g.lapsed END AS lapsed,
               CASE WHEN g.people >= {n} THEN g.people END AS lapsed_people,
               CASE WHEN g.people >= {n} THEN g.r30 END AS returned_30,
               CASE WHEN g.people >= {n} THEN g.r60 END AS returned_60,
               CASE WHEN g.people >= {n} THEN g.r30 / g.lapsed::DOUBLE END AS rate_30,
               CASE WHEN g.people >= {n} THEN g.r60 / g.lapsed::DOUBLE END AS rate_60,
               CASE WHEN g.people >= {n} AND g.r60_people >= {n} THEN g.net_mean END   AS return_net_mean,
               CASE WHEN g.people >= {n} AND g.r60_people >= {n} THEN g.net_median END AS return_net_median,
               CASE WHEN g.people >= {n} AND g.r60_people >= {n} THEN g.cat_mean END   AS return_cat_net_mean,
               CASE WHEN g.people >= {n} AND g.r60_people >= {n} THEN g.r60_disc END   AS returned_60_disc,
               CASE WHEN g.people >= {n} AND g.r60_people >= {n} THEN g.r60_nodisc END AS returned_60_nodisc,
               CASE WHEN g.people >= {n} AND g.disc_people >= {n} THEN g.disc_mean END     AS disc_net_mean,
               CASE WHEN g.people >= {n} AND g.nodisc_people >= {n} THEN g.nodisc_mean END AS nodisc_net_mean,
               CASE WHEN f.newly >= {n} THEN f.newly END AS newly_lapsed
        FROM keys k
        LEFT JOIN g     ON g.seg_store = k.seg_store AND g.category = k.category AND g.lapse_days = k.lapse_days
        LEFT JOIN fresh f ON f.seg_store = k.seg_store AND f.category = k.category AND f.lapse_days = k.lapse_days
        ORDER BY 1, 2, 3""")
    con.execute("DROP TABLE wb_evm")

    closed = con.execute("SELECT count(DISTINCT cohort_month) FROM dash_winback_cohort WHERE status = 'closed'").fetchone()[0]
    supp = con.execute("""SELECT (SELECT count(*) FROM dash_winback_cohort WHERE status = 'suppressed')
                               + (SELECT count(*) FROM dash_winback_segment WHERE suppressed)""").fetchone()[0]
    con.execute("""CREATE TABLE dash_winback_meta AS
                   SELECT CAST(? AS DATE) AS data_first, CAST(? AS DATE) AS data_through,
                          CAST(? AS INTEGER) AS min_customers, CAST(? AS INTEGER) AS pool_months,
                          CAST(? AS VARCHAR) AS lapse_windows, CAST(? AS INTEGER) AS closed_cohorts,
                          CAST(? AS INTEGER) AS cells_suppressed, CAST(? AS TIMESTAMP) AS built_at""",
                [first_day, last_day, n, int(pool_months), ",".join(str(x) for x in LAPSE_WINDOWS),
                 closed, supp, dt.datetime.now().replace(microsecond=0)])

    bad = leak_check(con)
    if bad:
        raise RuntimeError("dash_winback_* tables carry identifier-looking columns: " + ", ".join(bad))
    return {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}


def summary(con) -> list[str]:
    """A few plain lines about what was just built."""
    out = []
    st = dict(con.execute("SELECT status, count(*) FROM dash_winback_cohort GROUP BY 1").fetchall())
    out.append(f"cohort rows: {st.get('closed', 0):,} closed, {st.get('accruing', 0):,} accruing, "
               f"{st.get('suppressed', 0):,} under the small-cell threshold")
    ns, nsup = con.execute("SELECT count(*), count(*) FILTER (WHERE suppressed) FROM dash_winback_segment").fetchone()
    out.append(f"segments: {ns:,} ({nsup:,} suppressed)")
    for L, lapsed, r30, r60 in con.execute("""
            SELECT lapse_days, sum(lapsed), sum(returned_30), sum(returned_60)
            FROM dash_winback_segment WHERE store_key = 0 AND NOT suppressed GROUP BY 1 ORDER BY 1""").fetchall():
        if lapsed:
            out.append(f"chain, {L}-day lapse: {int(lapsed):,} lapses, {r30 / lapsed:.1%} back within 30 days, "
                       f"{r60 / lapsed:.1%} within 60 (all categories pooled)")
    if not st.get("closed"):
        out.append("no closed cohort yet - the data does not reach 60 days past a full month of lapses")
    return out


# ---------------------------------------------------------------------------
def check(dash: Path) -> int:
    if not dash.exists():
        print(f"{dash} not found"); return 1
    con = duckdb.connect(str(dash), read_only=True)
    for t in TABLES:
        try:
            cnt = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            print(f"  {t:<28}{cnt:>9,} rows")
        except Exception:
            print(f"  {t:<28}  MISSING")
    con.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="build the dash_winback_* tables")
    ap.add_argument("--src", type=Path, default=SRC_DB, help="tta.duckdb (read-only)")
    ap.add_argument("--dash", type=Path, default=DASH_DB, help="cerebral_dash.duckdb to write into")
    ap.add_argument("--check", action="store_true", help="print row counts of the win-back tables and exit")
    ap.add_argument("--min-customers", type=int, default=MIN_CUSTOMERS,
                    help=f"small-cell threshold (default {MIN_CUSTOMERS}; do not lower it for a published file)")
    a = ap.parse_args()
    if a.check:
        return check(a.dash)
    if not a.src.exists():
        print(f"{a.src} not found"); return 1
    if not a.dash.exists():
        print(f"{a.dash} not found -- run publish.py first"); return 1
    t0 = time.time()
    con = duckdb.connect(str(a.dash))
    # Optional memory cap for a small PC: set CEREBRAL_DUCKDB_MEMORY (e.g. 2GB).
    # No cap by default - a cap that is too low makes DuckDB stop rather than slow down.
    if os.environ.get("CEREBRAL_DUCKDB_MEMORY"):
        con.execute(f"SET memory_limit = '{os.environ['CEREBRAL_DUCKDB_MEMORY']}'")
    con.execute("SET preserve_insertion_order = false")
    con.execute(f"ATTACH '{a.src}' AS src (READ_ONLY)")
    print(f"== publish_winback  src={a.src}  dash={a.dash}")
    counts = build_winback(con, src_attached=True, min_customers=a.min_customers)
    for ln in summary(con):
        print("  " + ln)
    con.execute("DETACH src")
    con.close()
    for t, cnt in counts.items():
        print(f"  {t:<28}{cnt:>9,} rows")
    print(f"  done in {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
