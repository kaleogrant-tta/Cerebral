"""
publish_frequency.py -- build the "Visit rhythm" tables (dash_freq_*) in cerebral_dash.duckdb.

Runs from Cerebral/ AFTER publish.py has built the dash file. It ATTACHes the
source DB read-only as `src`, reads fact_basket only, and writes aggregate-only
dash_freq_* tables. No customer_key, basket_id or any other identifier is
written -- a leak check on the column names runs at the end and raises if one
slips through.

    python publish_frequency.py --src ../tta.duckdb --dash cerebral_dash.duckdb
    python publish_frequency.py --check        # row counts of the frequency tables

WHAT THIS IS, AND IS NOT
  These tables DESCRIBE visiting habits: how long customers leave between
  visits, how active regulars are, whether first-timers come back. They do not
  explain or forecast weekly sales. A "due back this week" index was probed on
  the real database in Nov 2026 and did not track week-over-week baskets
  (52-week correlations of about 0.13, -0.01, -0.32 and -0.25 across the four
  stores), so no such index is built here. Do not add one without new evidence.

DEFINITIONS
  visit     one customer at one store on one calendar day (date_key). Several
            baskets by the same customer at the same store on the same day are
            ONE visit; its spend and units are the sum of those baskets.
            Returns (is_return) are left out before anything is counted, and so
            are baskets with no customer_key (the real fact_basket has none;
            the made-up fixture does).
  chain     store_key 0. The four stores treated as one shop: a customer who
            shops two stores on one day is one chain visit. Chain visits are
            therefore slightly FEWER than the sum of the store rows; never add
            the chain row to the store rows.
  week      the ISO week of the visit's calendar day. Only complete weeks
            (Monday-Sunday fully inside the data) are published.
  gap       days since the customer's previous visit day at ANY store. A second
            store on the same day is not a "previous visit".
  newcomer  a customer whose first-ever visit day is in the cohort week; the
            cohort store is where that first visit happened (the earliest
            basket that day if there were two stores). Customer identity is
            imperfect -- some people start under a name hash and are merged
            onto a loyalty ID later -- so newcomer counts are APPROXIMATE, and
            everyone looks "new" in the first months of the data (Feb 2023).

SMALL-CELL RULE
  A row is published only when it is built from at least MIN_CUSTOMERS (25)
  distinct customers; a rate or median inside a published row is NULL when its
  own denominator is under 25 (for example the median gap needs 25 returning
  customers that week). Store rows that fail are simply absent.

TABLES (column names are the contract with frequency_tab.py)
  dash_freq_store_week     store x complete ISO week
      store_key, iso_year, iso_week, week_start (Monday),
      visits               visits in the week
      customers            distinct customers
      back_customers       distinct customers with an earlier visit day
      median_gap_days      median gap over the week's visits that have an
                           earlier visit (NULL under 25 back_customers)
      first_visit_share    share of the week's visits that are the customer's
                           first ever (any store)
      median_gap_days_90   the same median over returns within GAP_CAP_DAYS (90)
                           only: the rhythm of customers who are still active
      long_gap_share       share of returning visits after more than 90 days
      median_gap_days_26w  the capped median pooled over the trailing 26 weeks
                           (last REGULAR_ASOF_WEEKS weeks; NULL earlier)
  dash_freq_regulars       store x as-of week (the last REGULAR_ASOF_WEEKS
                           complete weeks), each over the WINDOW_WEEKS (26)
                           complete weeks ending with that week
      store_key, iso_year, iso_week, week_start, window_start, window_end,
      weeks_in_window      26, or fewer while the data is younger than that
                           (as-of weeks with under MIN_WINDOW_WEEKS are skipped)
      customers            customers with any visit at the store in the window
      regulars             customers with REGULAR_MIN_VISITS (3) or more
      avg_visits, avg_spend   per regular, over the window, at that store
      weekly_plus_share    share of regulars with at least one visit per week
                           on average (visits >= weeks_in_window)
  dash_freq_newcomer       cohort store x cohort week (complete weeks)
      store_key, iso_year, iso_week, week_start,
      newcomers
      accruing             TRUE while the week's last day + RETURN_DAYS (30) is
                           later than the last day of data; the four columns
                           below are then NULL
      back_30d_any, back_30d_same   newcomers with another visit day within
                           30 days at any store / at the cohort store
      rate_30d_any, rate_30d_same   the same as a share of newcomers
      (chain row: all newcomers; "same" = back at the store they started at)
  dash_freq_newcomer_cat   cohort store x main category of the first visit,
                           over the last WINDOW_WEEKS closed cohort weeks
      store_key, first_category, window_start, window_end,
      newcomers, back_30d_any, back_30d_same, rate_30d_any, rate_30d_same
      first_category = the category with the largest net in the first visit
      (from fact_basket's net_ex_<cat> columns; "Other" when no flagged
      category leads). Empty when the source has no net_ex_ columns.
  dash_freq_by_size        store x basket-size band (1, 2, 3-4, 5+ units)
      store_key, size_band, band_order, window_start, window_end,
      visits, customers,
      back_60d_share       share of those visits followed by another visit day
                           (any store) within NEXT_DAYS (60)
      back_customers       distinct customers behind those follow-up visits
      median_days_to_next  median days to that next visit, among visits that
                           had one within 60 days (NULL under 25 back_customers)
      Only visits whose 60-day follow-up window has fully closed are used: the
      window is the WINDOW_WEEKS x 7 days ending NEXT_DAYS before the last day
      of data. Counting newer visits would make gaps look shorter than they
      are, because their late returns have not happened yet.
  dash_freq_meta           one row: first_day, last_day, last complete week,
                           the constants above, visit count, built_at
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

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

SRC_DB = Path("..") / "tta.duckdb"
DASH_DB = Path("cerebral_dash.duckdb")

TABLES = [
    "dash_freq_store_week", "dash_freq_regulars", "dash_freq_newcomer",
    "dash_freq_newcomer_cat", "dash_freq_by_size", "dash_freq_meta",
]
MIN_CUSTOMERS = 25        # small-cell rule: nothing built from fewer customers is published
GAP_CAP_DAYS = 90         # a return after more than this is a long absence, not part of the rhythm
WINDOW_WEEKS = 26         # trailing window for regulars, first-category and basket-size tables
REGULAR_MIN_VISITS = 3    # visits at a store in the window that make a "regular"
REGULAR_ASOF_WEEKS = 52   # how many as-of weeks of dash_freq_regulars to publish
MIN_WINDOW_WEEKS = 13     # skip as-of weeks with less history than this
RETURN_DAYS = 30          # newcomer follow-up window
NEXT_DAYS = 60            # follow-up window for days-to-next-visit by basket size

SIZE_BANDS = [(1, "1 unit"), (2, "2 units"), (3, "3-4 units"), (4, "5+ units")]

# Columns that must never appear in a published table. `customers` and
# `back_customers` are counts and do not match.
FORBIDDEN_COL = re.compile(r"(customer_key|customer_id|basket_id|person|phone|email|address|patient|"
                           r"alpine_id|display_name|first_name|last_name|name_hash|hash|^name$)", re.I)


def _flag_categories() -> list:
    try:
        from tta_config import BASKET_FLAG_CATEGORIES
        return list(BASKET_FLAG_CATEGORIES)
    except Exception:
        return ["Flower", "Pre-Roll", "Vape", "Edible", "Concentrate", "Accessory"]


def _slug(cat: str) -> str:
    return cat.lower().replace("-", "_")       # same rule as tta_etl.py


def _src_columns(con, S: str) -> set:
    return {r[0] for r in con.execute(f"SELECT * FROM {S}fact_basket LIMIT 0").description}


def leak_check(con) -> list:
    """Names of dash_freq_* columns that look like identifiers (should be empty)."""
    bad = []
    for (t,) in con.execute("SELECT table_name FROM duckdb_tables() "
                            "WHERE table_name LIKE 'dash_freq_%'").fetchall():
        for row in con.execute(f"PRAGMA table_info('{t}')").fetchall():
            if FORBIDDEN_COL.search(row[1]):
                bad.append(f"{t}.{row[1]}")
    return bad


# ---------------------------------------------------------------------------
# stage 1: visits (temp tables only -- these carry customer_key and are dropped)
# ---------------------------------------------------------------------------
def _build_visits(con, S: str, cats: list) -> bool:
    """fq_visit (store level), fq_all (store + chain rows), fq_new (one row per
    customer: the first visit). Returns True when a first category could be worked out."""
    have = _src_columns(con, S)
    usable = [c for c in cats if f"net_ex_{_slug(c)}" in have]
    cat_sums = "".join(
        f", sum(basket_net - coalesce(net_ex_{_slug(c)}, basket_net)) AS c{i}" for i, c in enumerate(usable))
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE fq_visit AS
        SELECT customer_key, store_key,
               make_date(date_key // 10000, (date_key // 100) % 100, date_key % 100) AS day,
               sum(basket_net) AS net, sum(basket_units) AS units, min(txn_ts) AS first_ts
               {cat_sums}
        FROM {S}fact_basket
        WHERE NOT coalesce(is_return, FALSE) AND customer_key IS NOT NULL AND date_key IS NOT NULL
        GROUP BY 1, 2, 3""")

    # One row per customer per visit day (any store): the gap clock.
    con.execute("""
        CREATE OR REPLACE TEMP TABLE fq_cday AS
        SELECT customer_key, day, sum(net) AS net, sum(units) AS units,
               lag(day)  OVER w AS prev_day,
               lead(day) OVER w AS next_day,
               min(day)  OVER (PARTITION BY customer_key) AS first_day
        FROM fq_visit GROUP BY customer_key, day
        WINDOW w AS (PARTITION BY customer_key ORDER BY day)""")

    con.execute("""
        CREATE OR REPLACE TEMP TABLE fq_all AS
        SELECT v.customer_key, v.store_key, v.day, date_trunc('week', v.day)::DATE AS week_start,
               v.net, v.units, d.prev_day, d.next_day, d.first_day
        FROM fq_visit v JOIN fq_cday d USING (customer_key, day)
        UNION ALL
        SELECT customer_key, 0 AS store_key, day, date_trunc('week', day)::DATE,
               net, units, prev_day, next_day, first_day
        FROM fq_cday""")

    if usable:
        best = "greatest(" + ", ".join(f"c{i}" for i in range(len(usable))) + ")" if len(usable) > 1 else "c0"
        other = "net - (" + " + ".join(f"c{i}" for i in range(len(usable))) + ")"
        whens = " ".join(f"WHEN c{i} = {best} THEN '{c}'" for i, c in enumerate(usable))
        cat_expr = f"CASE WHEN {best} <= 0 OR {other} > {best} THEN 'Other' {whens} ELSE 'Other' END"
    else:
        cat_expr = "CAST(NULL AS VARCHAR)"
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE fq_new AS
        WITH v AS (
            SELECT customer_key, store_key, day, first_ts, {cat_expr} AS first_category,
                   lead(day) OVER (PARTITION BY customer_key, store_key ORDER BY day) AS next_same_day
            FROM fq_visit)
        SELECT v.customer_key, v.store_key, v.day AS first_day,
               date_trunc('week', v.day)::DATE AS week_start, v.first_category,
               d.next_day, v.next_same_day
        FROM v JOIN fq_cday d USING (customer_key, day)
        WHERE v.day = d.first_day
        QUALIFY row_number() OVER (PARTITION BY v.customer_key ORDER BY v.first_ts, v.store_key) = 1""")
    return bool(usable)


# ---------------------------------------------------------------------------
# stage 2: the published tables
# ---------------------------------------------------------------------------
def _store_week(con, first_week: dt.date, last_week: dt.date, min_customers: int,
                window_weeks: int = WINDOW_WEEKS, asof_weeks: int = REGULAR_ASOF_WEEKS,
                gap_cap: int = GAP_CAP_DAYS):
    """Weekly visits and days-between-visits per store.

    median_gap_days       every returning visit that week, however long the absence
    median_gap_days_90    only returns within `gap_cap` days: the visiting rhythm of
                          customers who are still active (matches the Nov 2026 probe)
    long_gap_share        share of returning visits that came after more than `gap_cap` days
    median_gap_days_26w   the capped median pooled over the trailing `window_weeks` weeks,
                          so one unusual week does not set the headline (last `asof_weeks` weeks)
    """
    cap, mn, W = int(gap_cap), int(min_customers), int(window_weeks)
    con.execute("""
        CREATE OR REPLACE TEMP TABLE fq_gap26 (store_key INTEGER, week_start DATE,
                                               med DOUBLE, back_customers BIGINT)""")
    asof = max(last_week - dt.timedelta(weeks=asof_weeks - 1), first_week)
    while asof <= last_week:
        con.execute(f"""
            INSERT INTO fq_gap26
            SELECT store_key, ?::DATE, median(date_diff('day', prev_day, day)), count(DISTINCT customer_key)
            FROM fq_all
            WHERE week_start BETWEEN ? AND ? AND prev_day IS NOT NULL
              AND date_diff('day', prev_day, day) <= {cap}
            GROUP BY store_key""", [asof, asof - dt.timedelta(weeks=W - 1), asof])
        asof += dt.timedelta(weeks=1)
    con.execute(f"""
        CREATE OR REPLACE TABLE dash_freq_store_week AS
        WITH a AS (
            SELECT store_key, week_start,
                   count(*) AS visits,
                   count(DISTINCT customer_key) AS customers,
                   count(DISTINCT customer_key) FILTER (WHERE prev_day IS NOT NULL) AS back_customers,
                   median(date_diff('day', prev_day, day)) FILTER (WHERE prev_day IS NOT NULL) AS med,
                   count(DISTINCT customer_key) FILTER (
                       WHERE prev_day IS NOT NULL AND date_diff('day', prev_day, day) <= {cap}) AS back_customers_90,
                   median(date_diff('day', prev_day, day)) FILTER (
                       WHERE prev_day IS NOT NULL AND date_diff('day', prev_day, day) <= {cap}) AS med90,
                   count(*) FILTER (WHERE prev_day IS NOT NULL) AS back_visits,
                   count(*) FILTER (
                       WHERE prev_day IS NOT NULL AND date_diff('day', prev_day, day) > {cap}) AS long_visits,
                   count(*) FILTER (WHERE day = first_day) AS firsts
            FROM fq_all WHERE week_start <= ? GROUP BY 1, 2)
        SELECT a.store_key::INTEGER AS store_key,
               isoyear(a.week_start)::INTEGER AS iso_year, weekofyear(a.week_start)::INTEGER AS iso_week,
               a.week_start,
               visits, customers, a.back_customers,
               CASE WHEN a.back_customers >= {mn} THEN a.med::DOUBLE END AS median_gap_days,
               firsts * 1.0 / visits AS first_visit_share,
               CASE WHEN back_customers_90 >= {mn} THEN med90::DOUBLE END AS median_gap_days_90,
               CASE WHEN a.back_customers >= {mn} THEN long_visits * 1.0 / back_visits END AS long_gap_share,
               CASE WHEN g.back_customers >= {mn} THEN g.med END AS median_gap_days_26w
        FROM a LEFT JOIN fq_gap26 g ON g.store_key = a.store_key AND g.week_start = a.week_start
        WHERE customers >= {mn}
        ORDER BY a.store_key, a.week_start""", [last_week])


def _regulars(con, first_week: dt.date, last_week: dt.date, min_customers: int,
              window_weeks: int, asof_weeks: int, min_window_weeks: int, min_visits: int):
    """One small query per as-of week over a customer-store-week table.

    The first version copied every customer-week to each of the 26 as-of weeks
    whose window contains it and grouped the lot in one statement. On the real
    database (Dec 2026 trial) that needed more memory than the PC had. Looping
    over at most 52 as-of weeks gives the same numbers with a small, flat
    memory footprint."""
    W, mv = int(window_weeks), int(min_visits)
    first_asof = max(last_week - dt.timedelta(weeks=asof_weeks - 1),
                     first_week + dt.timedelta(weeks=min_window_weeks - 1))
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE fq_cw AS
        SELECT customer_key, store_key, week_start, count(*) AS v, sum(net) AS n
        FROM fq_all
        WHERE week_start <= ? AND week_start > ?::DATE - INTERVAL ({W} * 7) DAY
        GROUP BY 1, 2, 3""", [last_week, first_asof])
    con.execute("""
        CREATE OR REPLACE TEMP TABLE fq_reg (
            asof_week DATE, store_key INTEGER, weeks_in_window INTEGER, customers BIGINT,
            regulars BIGINT, avg_visits DOUBLE, avg_spend DOUBLE, weekly_plus BIGINT)""")
    asof = first_asof
    while asof <= last_week:
        weeks_in_window = min(W, (asof - first_week).days // 7 + 1)
        con.execute(f"""
            INSERT INTO fq_reg
            SELECT ?::DATE, store_key, ?::INTEGER, count(*),
                   count(*) FILTER (WHERE v >= {mv}),
                   avg(v) FILTER (WHERE v >= {mv}),
                   avg(n) FILTER (WHERE v >= {mv}),
                   count(*) FILTER (WHERE v >= {mv} AND v >= ?)
            FROM (SELECT store_key, customer_key, sum(v) AS v, sum(n) AS n
                  FROM fq_cw WHERE week_start BETWEEN ? AND ? GROUP BY 1, 2)
            GROUP BY store_key""",
                    [asof, weeks_in_window, weeks_in_window, asof - dt.timedelta(weeks=W - 1), asof])
        asof += dt.timedelta(weeks=1)
    con.execute(f"""
        CREATE OR REPLACE TABLE dash_freq_regulars AS
        SELECT store_key::INTEGER AS store_key,
               isoyear(asof_week)::INTEGER AS iso_year, weekofyear(asof_week)::INTEGER AS iso_week,
               asof_week AS week_start,
               (asof_week - (weeks_in_window - 1) * 7)::DATE AS window_start,
               (asof_week + 6)::DATE AS window_end,
               weeks_in_window::INTEGER AS weeks_in_window,
               customers, regulars,
               avg_visits::DOUBLE AS avg_visits, avg_spend::DOUBLE AS avg_spend,
               weekly_plus * 1.0 / regulars AS weekly_plus_share
        FROM fq_reg WHERE regulars >= {int(min_customers)}
        ORDER BY store_key, asof_week""")


def _newcomers(con, last_day: dt.date, last_week: dt.date, min_customers: int,
               return_days: int, window_weeks: int, has_cat: bool):
    R = int(return_days)
    # A cohort week is closed when its Sunday + R days is on or before the last day of data.
    closed = f"(week_start + 6 + {R} <= DATE '{last_day}')"
    back_any = f"count(*) FILTER (WHERE next_day IS NOT NULL AND next_day <= first_day + {R})"
    back_same = f"count(*) FILTER (WHERE next_same_day IS NOT NULL AND next_same_day <= first_day + {R})"
    for chain in (False, True):
        key = "0" if chain else "store_key"
        con.execute(f"""
            CREATE OR REPLACE TEMP TABLE fq_nc_{'chain' if chain else 'store'} AS
            SELECT {key} AS store_key, week_start, count(*) AS newcomers, {closed} AS closed,
                   {back_any} AS b_any, {back_same} AS b_same
            FROM fq_new WHERE week_start <= ? GROUP BY 1, 2""", [last_week])
    con.execute(f"""
        CREATE OR REPLACE TABLE dash_freq_newcomer AS
        SELECT store_key::INTEGER AS store_key,
               isoyear(week_start)::INTEGER AS iso_year, weekofyear(week_start)::INTEGER AS iso_week, week_start,
               newcomers, NOT closed AS accruing,
               CASE WHEN closed THEN b_any END AS back_30d_any,
               CASE WHEN closed THEN b_same END AS back_30d_same,
               CASE WHEN closed THEN b_any * 1.0 / newcomers END AS rate_30d_any,
               CASE WHEN closed THEN b_same * 1.0 / newcomers END AS rate_30d_same
        FROM (SELECT * FROM fq_nc_store UNION ALL SELECT * FROM fq_nc_chain)
        WHERE newcomers >= {int(min_customers)}
        ORDER BY store_key, week_start""")

    # by first category: the last `window_weeks` closed cohort weeks
    last_closed = con.execute(
        f"SELECT max(week_start) FROM fq_new WHERE week_start <= ? AND {closed}", [last_week]).fetchone()[0]
    con.execute("""
        CREATE OR REPLACE TABLE dash_freq_newcomer_cat (
            store_key INTEGER, first_category VARCHAR, window_start DATE, window_end DATE,
            newcomers BIGINT, back_30d_any BIGINT, back_30d_same BIGINT,
            rate_30d_any DOUBLE, rate_30d_same DOUBLE)""")
    if has_cat and last_closed is not None:
        w0 = last_closed - dt.timedelta(weeks=int(window_weeks) - 1)
        first_seen = con.execute("SELECT min(week_start) FROM fq_new").fetchone()[0]
        w0 = max(w0, first_seen)
        for chain in (False, True):
            key = "0" if chain else "store_key"
            con.execute(f"""
                INSERT INTO dash_freq_newcomer_cat
                SELECT * FROM (
                    SELECT {key}::INTEGER AS store_key, first_category, ?::DATE, (?::DATE + 6)::DATE,
                           count(*) AS newcomers, {back_any}, {back_same},
                           {back_any} * 1.0 / count(*), {back_same} * 1.0 / count(*)
                    FROM fq_new WHERE week_start BETWEEN ? AND ? AND first_category IS NOT NULL
                    GROUP BY 1, 2)
                WHERE newcomers >= {int(min_customers)}""", [w0, last_closed, w0, last_closed])
    con.execute("DROP TABLE IF EXISTS fq_nc_store")
    con.execute("DROP TABLE IF EXISTS fq_nc_chain")


def _by_size(con, first_day: dt.date, last_day: dt.date, min_customers: int,
             next_days: int, window_weeks: int):
    N = int(next_days)
    w_end = last_day - dt.timedelta(days=N)
    w_start = max(first_day, w_end - dt.timedelta(days=int(window_weeks) * 7 - 1))
    names = " ".join(f"WHEN {o} THEN '{n}'" for o, n in SIZE_BANDS)
    hit = f"(next_day IS NOT NULL AND next_day <= day + {N})"
    con.execute(f"""
        CREATE OR REPLACE TABLE dash_freq_by_size AS
        WITH v AS (
            SELECT *, CASE WHEN round(units) = 1 THEN 1 WHEN round(units) = 2 THEN 2
                           WHEN round(units) BETWEEN 3 AND 4 THEN 3
                           WHEN round(units) >= 5 THEN 4 END AS band_order
            FROM fq_all WHERE day BETWEEN ? AND ?),
        a AS (
            SELECT store_key, band_order,
                   count(*) AS visits, count(DISTINCT customer_key) AS customers,
                   count(*) FILTER (WHERE {hit}) AS back_visits,
                   count(DISTINCT customer_key) FILTER (WHERE {hit}) AS back_customers,
                   median(date_diff('day', day, next_day)) FILTER (WHERE {hit}) AS med
            FROM v WHERE band_order IS NOT NULL GROUP BY 1, 2)
        SELECT store_key::INTEGER AS store_key,
               CASE band_order {names} END AS size_band, band_order::INTEGER AS band_order,
               ?::DATE AS window_start, ?::DATE AS window_end,
               visits, customers,
               back_visits * 1.0 / visits AS back_60d_share,
               back_customers,
               CASE WHEN back_customers >= {int(min_customers)} THEN med::DOUBLE END AS median_days_to_next
        FROM a WHERE customers >= {int(min_customers)}
        ORDER BY store_key, band_order""", [w_start, w_end, w_start, w_end])


def build_frequency(con, src_attached: bool = True, min_customers: int = MIN_CUSTOMERS,
                    window_weeks: int = WINDOW_WEEKS, regular_asof_weeks: int = REGULAR_ASOF_WEEKS,
                    min_window_weeks: int = MIN_WINDOW_WEEKS,
                    regular_min_visits: int = REGULAR_MIN_VISITS,
                    return_days: int = RETURN_DAYS, next_days: int = NEXT_DAYS) -> dict:
    """Write every dash_freq_* table into the database `con` is connected to.

    src_attached=True: fact_basket is read from the attached database `src`;
    False: it is in the main schema (tests). The keyword arguments exist so the
    unit tests can shrink the windows and the small-cell threshold; the Monday
    refresh always runs the defaults. Returns {table: rowcount}.
    """
    S = "src." if src_attached else ""
    cats = _flag_categories()
    has_cat = _build_visits(con, S, cats)
    first_day, last_day, n_visits = con.execute("SELECT min(day), max(day), count(*) FROM fq_visit").fetchone()
    if last_day is None:
        raise SystemExit("fact_basket has no customer visits -- nothing to build")
    # last complete week: the data must reach that week's Sunday
    last_sunday = last_day - dt.timedelta(days=(last_day.weekday() + 1) % 7)
    last_week = last_sunday - dt.timedelta(days=6)
    first_week = first_day - dt.timedelta(days=first_day.weekday())
    print(f"  visits {n_visits:,} ({first_day} -> {last_day}); last complete week starts {last_week}; "
          f"first-basket category {'available' if has_cat else 'NOT available (no net_ex_ columns)'}")

    # Publish all-or-nothing: a crash part-way must not leave half the tables behind
    # (the checks would then block the whole Monday upload for one new feature).
    con.execute("BEGIN TRANSACTION")
    try:
        _publish_tables(con, first_day, last_day, first_week, last_week, n_visits, has_cat, min_customers,
                        window_weeks, regular_asof_weeks, min_window_weeks, regular_min_visits,
                        return_days, next_days)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    finally:
        for t in TEMP_TABLES:
            con.execute(f"DROP TABLE IF EXISTS {t}")

    bad = leak_check(con)
    if bad:
        raise RuntimeError("dash_freq_* tables carry identifier-looking columns: " + ", ".join(bad))
    return {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}


TEMP_TABLES = ("fq_visit", "fq_cday", "fq_all", "fq_new", "fq_cw", "fq_reg", "fq_gap26")


def _publish_tables(con, first_day, last_day, first_week, last_week, n_visits, has_cat, min_customers,
                    window_weeks, regular_asof_weeks, min_window_weeks, regular_min_visits,
                    return_days, next_days):
    _store_week(con, first_week, last_week, min_customers, window_weeks, regular_asof_weeks)
    _regulars(con, first_week, last_week, min_customers, window_weeks, regular_asof_weeks,
              min_window_weeks, regular_min_visits)
    _newcomers(con, last_day, last_week, min_customers, return_days, window_weeks, has_cat)
    _by_size(con, first_day, last_day, min_customers, next_days, window_weeks)
    con.execute(f"""
        CREATE OR REPLACE TABLE dash_freq_meta AS
        SELECT ?::DATE AS first_day, ?::DATE AS last_day, ?::DATE AS last_week_start,
               isoyear(?::DATE)::INTEGER AS iso_year, weekofyear(?::DATE)::INTEGER AS iso_week,
               ?::INTEGER AS min_customers, ?::INTEGER AS window_weeks,
               ?::INTEGER AS regular_min_visits, ?::INTEGER AS return_days, ?::INTEGER AS next_days,
               ?::BIGINT AS visits, ?::BOOLEAN AS has_first_category, ?::TIMESTAMP AS built_at,
               {GAP_CAP_DAYS}::INTEGER AS gap_cap_days""",
                [first_day, last_day, last_week, last_week, last_week, min_customers, window_weeks,
                 regular_min_visits, return_days, next_days, n_visits, has_cat,
                 dt.datetime.now().replace(microsecond=0)])


def summary_lines(con) -> list:
    """A few plain lines for the refresh log: the latest numbers per store."""
    out = []
    rows = con.execute("""
        SELECT w.store_key, w.iso_year, w.iso_week, w.visits, w.median_gap_days, w.first_visit_share,
               w.median_gap_days_90, w.median_gap_days_26w, w.long_gap_share
        FROM dash_freq_store_week w
        WHERE w.week_start = (SELECT max(week_start) FROM dash_freq_store_week)
        ORDER BY w.store_key""").fetchall()
    f1 = lambda x: "  n/a" if x is None else f"{x:5.1f}"
    for sk, y, w, v, med, fs, m90, m26, lg in rows:
        out.append(f"  store {sk}  {y}-W{w:02d}  visits {v:>7,}  days between visits: within-90d {f1(m90)}"
                   f" (26-wk {f1(m26)}), all returns {f1(med)}; back after 90+ days "
                   f"{'n/a' if lg is None else f'{lg:.1%}'}; first-ever {fs:.1%}")
    rows = con.execute("""
        SELECT store_key, regulars, avg_visits, avg_spend, weekly_plus_share
        FROM dash_freq_regulars
        WHERE week_start = (SELECT max(week_start) FROM dash_freq_regulars) ORDER BY 1""").fetchall()
    for sk, n, av, sp, wp in rows:
        out.append(f"  store {sk}  regulars {n:>7,}  avg visits {av:4.1f}  avg spend ${sp:,.0f}  weekly+ {wp:.1%}")
    return out


# ---------------------------------------------------------------------------
def check(dash: Path) -> int:
    if not dash.exists():
        print(f"{dash} not found"); return 1
    con = duckdb.connect(str(dash), read_only=True)
    for t in TABLES:
        try:
            n = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            print(f"  {t:<28}{n:>9,} rows")
        except Exception:
            print(f"  {t:<28}  MISSING")
    con.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="build the dash_freq_* (Visit rhythm) tables")
    ap.add_argument("--src", type=Path, default=SRC_DB, help="tta.duckdb (read-only)")
    ap.add_argument("--dash", type=Path, default=DASH_DB, help="cerebral_dash.duckdb to write into")
    ap.add_argument("--check", action="store_true", help="print row counts of the frequency tables and exit")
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
    print(f"== publish_frequency  src={a.src}  dash={a.dash}")
    counts = build_frequency(con, src_attached=True)
    for ln in summary_lines(con):
        print(ln)
    con.execute("DETACH src")
    con.close()
    for t, n in counts.items():
        print(f"  {t:<28}{n:>9,} rows")
    print(f"  done in {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
