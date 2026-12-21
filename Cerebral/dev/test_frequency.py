#!/usr/bin/env python3
"""
Unit tests for publish_frequency.py (the "Visit rhythm" tables).

    python -m pytest Cerebral/dev/test_frequency.py -v   # from the repo root
    python -m pytest dev/test_frequency.py -v            # from Cerebral/

A hand-built source of 18 baskets, small enough to check every answer on
paper. 2026-01-05 is a Monday; the data ends on Sunday 2026-03-29.

  A  store 1: Mon 5 Jan (TWO baskets: $20 flower + $30 edible, 1 unit each),
              12 Jan ($40, 1 unit), 19 Jan ($60, 3 units), 2 Feb ($10);
              plus a RETURN on 20 Jan that must be ignored
  B  store 1 on 6 Jan at 10:00 and store 2 the same day at 15:00,
     store 2 on 16 Jan, store 1 on 20 Feb
  C  store 1 on 7 Jan only (5 units) -- a customer with a single visit
  E  store 1: 13 Jan, then 13 Feb (31 days later: just outside 30)
  F  store 2: 14 Jan, then 13 Feb (30 days later: just inside 30);
     its first basket has no flagged category -> "Other"
  D  store 1: 2 Mar and 10 Mar -- a cohort whose 30-day window is still open
  Z  store 1 on Sun 29 Mar -- only there to make that Sunday the last day of data
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # Cerebral/
import publish_frequency as pf  # noqa: E402

CATS = ["flower", "pre_roll", "vape", "edible", "concentrate", "accessory"]
D = dt.date

#        cust store  date  hh   net  units main-category  is_return
ROWS = [
    ("A", 1, "2026-01-05", 10, 20.0, 1, "flower", False),
    ("A", 1, "2026-01-05", 17, 30.0, 1, "edible", False),      # same day, same store -> one visit
    ("A", 1, "2026-01-12", 12, 40.0, 1, "flower", False),
    ("A", 1, "2026-01-19", 12, 60.0, 3, "flower", False),
    ("A", 1, "2026-01-20", 12, -60.0, -3, "flower", True),     # a return: not a visit
    ("A", 1, "2026-02-02", 12, 10.0, 1, "flower", False),
    ("B", 1, "2026-01-06", 10, 25.0, 1, "flower", False),
    ("B", 2, "2026-01-06", 15, 25.0, 1, "flower", False),      # second store, same day
    ("B", 2, "2026-01-16", 12, 25.0, 1, "flower", False),
    ("B", 1, "2026-02-20", 12, 25.0, 1, "flower", False),
    ("C", 1, "2026-01-07", 12, 90.0, 5, "vape", False),        # never comes back
    ("E", 1, "2026-01-13", 12, 35.0, 1, "flower", False),
    ("E", 1, "2026-02-13", 12, 35.0, 1, "flower", False),      # day 31
    ("F", 2, "2026-01-14", 12, 15.0, 1, None, False),
    ("F", 2, "2026-02-13", 12, 15.0, 1, None, False),          # day 30
    ("D", 1, "2026-03-02", 12, 50.0, 2, "flower", False),
    ("D", 1, "2026-03-10", 12, 50.0, 2, "flower", False),
    ("Z", 1, "2026-03-29", 12, 5.0, 1, "flower", False),       # makes Sunday 29 Mar the last day
]


def make_src(with_cats: bool = True):
    con = duckdb.connect(":memory:")
    cat_cols = "".join(f", has_{c} BOOLEAN, net_ex_{c} DOUBLE" for c in CATS) if with_cats else ""
    con.execute(f"""CREATE TABLE fact_basket (
        basket_id BIGINT, store_key INTEGER, txn_ts TIMESTAMP, date_key INTEGER, iso_year INTEGER,
        iso_week INTEGER, day_of_week INTEGER, channel VARCHAR, customer_key VARCHAR,
        customer_known BOOLEAN, basket_net DOUBLE, basket_margin DOUBLE, basket_units DOUBLE,
        basket_lines INTEGER, distinct_cats INTEGER, loyalty_redeem DOUBLE, used_redemption BOOLEAN,
        is_return BOOLEAN, discount_amt DOUBLE{cat_cols})""")
    for i, (cust, store, day, hh, net, units, cat, ret) in enumerate(ROWS, 1):
        d = dt.date.fromisoformat(day)
        iso = d.isocalendar()
        vals = [i, store, dt.datetime(d.year, d.month, d.day, hh), int(d.strftime("%Y%m%d")), iso[0], iso[1],
                d.weekday() + 1, "In-Store", cust, True, net, net * .5, units, 1, 1, 0.0, False, ret, 0.0]
        if with_cats:
            for c in CATS:
                vals += [c == cat, 0.0 if c == cat else net]
        con.execute(f"INSERT INTO fact_basket VALUES ({','.join('?' * len(vals))})", vals)
    return con


def build(con=None, **kw):
    con = con or make_src()
    opts = dict(src_attached=False, min_customers=1, window_weeks=4, regular_asof_weeks=12,
                min_window_weeks=1)
    opts.update(kw)
    pf.build_frequency(con, **opts)
    return con


def row(con, sql, *params):
    cur = con.execute(sql, list(params))
    names = [d[0] for d in cur.description]
    r = cur.fetchone()
    return None if r is None else dict(zip(names, r))


def week(con, store, monday):
    return row(con, "SELECT * FROM dash_freq_store_week WHERE store_key = ? AND week_start = ?", store, monday)


# ------------------------------------------------------------------ store x week
def test_same_day_baskets_collapse_into_one_visit():
    con = build()
    w = week(con, 1, D(2026, 1, 5))
    # A (two baskets, one visit), B, C
    assert (w["visits"], w["customers"]) == (3, 3)
    assert w["first_visit_share"] == 1.0
    assert w["median_gap_days"] is None            # nobody had an earlier visit
    assert (w["iso_year"], w["iso_week"]) == (2026, 2)


def test_median_gap_by_hand():
    con = build()
    w = week(con, 1, D(2026, 1, 12))               # A (7 days since 5 Jan) and E (first ever)
    assert (w["visits"], w["back_customers"]) == (2, 1)
    assert w["median_gap_days"] == 7
    assert w["first_visit_share"] == 0.5
    c = week(con, 0, D(2026, 1, 12))               # chain: A 7 days, B 10 days (6 -> 16 Jan), E and F new
    assert c["visits"] == 4
    assert c["median_gap_days"] == 8.5
    assert c["first_visit_share"] == 0.5


def test_returns_are_not_visits():
    con = build()
    w = week(con, 1, D(2026, 1, 19))
    assert w["visits"] == 1                        # the 20 Jan return is not counted
    assert w["median_gap_days"] == 7
    # ... and it does not shorten the gap to A's next real visit (19 Jan -> 2 Feb)
    assert week(con, 1, D(2026, 2, 2))["median_gap_days"] == 14


def test_chain_counts_a_two_store_day_once():
    con = build()
    assert week(con, 2, D(2026, 1, 5))["visits"] == 1          # B at store 2
    assert week(con, 0, D(2026, 1, 5))["visits"] == 3          # A, B (once), C -- not 4
    # the same-day second store is not a "previous visit": B's gap on 16 Jan is 10, not 0
    assert week(con, 2, D(2026, 1, 12))["visits"] == 2         # B and F
    assert row(con, "SELECT min(median_gap_days) AS m FROM dash_freq_store_week")["m"] > 0


def test_only_complete_weeks():
    # drop the Sunday marker row: the data now ends Tue 10 Mar, so the week of 9 Mar is incomplete
    con = make_src()
    con.execute("DELETE FROM fact_basket WHERE customer_key = 'Z'")
    build(con)
    assert week(con, 1, D(2026, 3, 9)) is None
    assert week(con, 1, D(2026, 3, 2)) is not None
    m = row(con, "SELECT * FROM dash_freq_meta")
    assert (m["last_day"], m["last_week_start"]) == (D(2026, 3, 10), D(2026, 3, 2))


# ------------------------------------------------------------------ newcomers
def newc(con, store, monday):
    return row(con, "SELECT * FROM dash_freq_newcomer WHERE store_key = ? AND week_start = ?", store, monday)


def test_newcomer_return_within_30_days():
    con = build()
    n = newc(con, 1, D(2026, 1, 5))                # A, B (first basket was at store 1), C
    assert n["newcomers"] == 3 and n["accruing"] is False
    assert n["back_30d_any"] == 2                  # A, and B via store 2; C never returned
    assert n["back_30d_same"] == 1                 # B's next store-1 visit is 45 days later
    assert n["rate_30d_any"] == pytest.approx(2 / 3)
    assert newc(con, 2, D(2026, 1, 5)) is None     # B belongs to store 1's cohort only


def test_30_day_window_is_inclusive_of_day_30_only():
    con = build()
    e = newc(con, 1, D(2026, 1, 12))               # E came back on day 31
    f = newc(con, 2, D(2026, 1, 12))               # F came back on day 30
    assert (e["newcomers"], e["back_30d_any"]) == (1, 0)
    assert (f["newcomers"], f["back_30d_any"], f["back_30d_same"]) == (1, 1, 1)
    c = newc(con, 0, D(2026, 1, 12))
    assert (c["newcomers"], c["back_30d_any"], c["back_30d_same"]) == (2, 1, 1)


def test_open_cohort_is_marked_accruing_with_no_rate():
    con = build()
    d = newc(con, 1, D(2026, 3, 2))                # 8 Mar + 30 days is after 29 Mar
    assert d["newcomers"] == 1 and d["accruing"] is True
    assert d["back_30d_any"] is None and d["rate_30d_any"] is None and d["rate_30d_same"] is None
    # (D did come back on 10 Mar -- the rate is withheld anyway until the window closes)
    closed = row(con, "SELECT count(*) AS n FROM dash_freq_newcomer WHERE NOT accruing AND rate_30d_any IS NULL")
    assert closed["n"] == 0


def test_first_category_uses_the_whole_first_visit():
    con = build()
    got = {(r[0], r[1]): r[2:] for r in con.execute(
        "SELECT store_key, first_category, newcomers, back_30d_any, back_30d_same "
        "FROM dash_freq_newcomer_cat").fetchall()}
    assert got[(1, "Edible")] == (1, 1, 1)         # A: $30 edible beats $20 flower across the two baskets
    assert got[(1, "Flower")] == (2, 1, 0)         # B (back at another store) and E (day 31)
    assert got[(1, "Vape")] == (1, 0, 0)           # C
    assert got[(2, "Other")] == (1, 1, 1)          # F: no flagged category
    assert (0, "Flower") in got
    # D's cohort is still accruing, so it is not in the category table
    assert sum(v[0] for k, v in got.items() if k[0] == 0) == 5


def test_source_without_category_columns_still_builds():
    con = build(make_src(with_cats=False))
    assert row(con, "SELECT count(*) AS n FROM dash_freq_newcomer_cat")["n"] == 0
    assert row(con, "SELECT has_first_category AS h FROM dash_freq_meta")["h"] is False
    assert newc(con, 1, D(2026, 1, 5))["newcomers"] == 3


# ------------------------------------------------------------------ basket size
def test_days_to_next_visit_by_basket_size():
    con = build(window_weeks=26)
    got = {r[0]: r[1:] for r in con.execute(
        "SELECT size_band, visits, customers, back_60d_share, median_days_to_next, window_start, window_end "
        "FROM dash_freq_by_size WHERE store_key = 1").fetchall()}
    # only visits from 5 Jan to 28 Jan (60 days before the last day) are counted
    assert got["1 unit"][:4] == (3, 3, 1.0, 10)    # A 12 Jan -> 7, B 6 Jan -> 10, E 13 Jan -> 31
    assert got["2 units"][:4] == (1, 1, 1.0, 7)    # A 5 Jan: two 1-unit baskets = a 2-unit visit
    assert got["3-4 units"][:4] == (1, 1, 1.0, 14)
    assert got["5+ units"][:4] == (1, 1, 0.0, None)   # C never came back: no median
    assert got["1 unit"][4:] == (D(2026, 1, 5), D(2026, 1, 28))


# ------------------------------------------------------------------ regulars
def reg(con, store, monday):
    return row(con, "SELECT * FROM dash_freq_regulars WHERE store_key = ? AND week_start = ?", store, monday)


def test_regulars_on_a_trailing_window():
    con = build()                                  # 4-week window
    r = reg(con, 1, D(2026, 1, 19))                # only 3 weeks of history so far
    assert (r["weeks_in_window"], r["customers"], r["regulars"]) == (3, 4, 1)
    assert (r["avg_visits"], r["avg_spend"]) == (3, 150.0)     # A: $50 + $40 + $60, the return ignored
    assert r["weekly_plus_share"] == 1.0           # 3 visits in 3 weeks
    r = reg(con, 1, D(2026, 2, 2))                 # window 12 Jan - 8 Feb
    assert (r["weeks_in_window"], r["regulars"], r["avg_spend"]) == (4, 1, 110.0)
    assert r["weekly_plus_share"] == 0.0           # 3 visits in 4 weeks
    assert (r["window_start"], r["window_end"]) == (D(2026, 1, 12), D(2026, 2, 8))
    assert reg(con, 2, D(2026, 2, 2)) is None      # nobody has 3 visits at store 2


# ------------------------------------------------------------------ privacy
def test_default_threshold_is_25():
    assert pf.MIN_CUSTOMERS == 25
    import inspect
    assert inspect.signature(pf.build_frequency).parameters["min_customers"].default == 25
    con = make_src()
    pf.build_frequency(con, src_attached=False)    # defaults: every cell here is far too small
    for t in pf.TABLES:
        if t != "dash_freq_meta":
            assert con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0, t
    assert row(con, "SELECT min_customers AS m FROM dash_freq_meta")["m"] == 25


def test_small_cells_are_suppressed():
    con = build(min_customers=3)
    w = week(con, 1, D(2026, 1, 5))
    assert w["customers"] == 3 and w["median_gap_days"] is None
    assert week(con, 1, D(2026, 1, 12)) is None    # 2 customers: row withheld
    c = week(con, 0, D(2026, 1, 12))               # chain has 4 customers but only 2 returning ones
    assert c["customers"] == 4 and c["median_gap_days"] is None
    assert newc(con, 1, D(2026, 1, 5))["newcomers"] == 3
    assert newc(con, 1, D(2026, 1, 12)) is None
    assert row(con, "SELECT min(customers) AS m FROM dash_freq_by_size")["m"] >= 3
    assert row(con, "SELECT count(*) AS n FROM dash_freq_by_size WHERE back_customers < 3 "
                    "AND median_days_to_next IS NOT NULL")["n"] == 0
    assert row(con, "SELECT count(*) AS n FROM dash_freq_regulars")["n"] == 0


def test_no_identifier_columns_and_no_temp_tables_left():
    con = build()
    assert pf.leak_check(con) == []
    names = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    assert not {"fq_visit", "fq_cday", "fq_all", "fq_new"} & names
    for t in pf.TABLES:
        cols = [r[1] for r in con.execute(f"PRAGMA table_info('{t}')").fetchall()]
        assert "customer_key" not in cols
    con.execute("CREATE TABLE dash_freq_oops AS SELECT 'x' AS customer_key")
    assert pf.leak_check(con) == ["dash_freq_oops.customer_key"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))


def test_a_crash_part_way_leaves_no_tables_behind(monkeypatch):
    """The publish is all-or-nothing: if one stage fails, no dash_freq_* table
    and no customer-level temp table is left in the file."""
    con = make_src()

    def boom(*a, **k):
        raise MemoryError("planted failure")

    monkeypatch.setattr(pf, "_newcomers", boom)
    with pytest.raises(MemoryError):
        build(con)
    left = con.execute("select count(*) from duckdb_tables() "
                       "where table_name like 'dash_freq_%' or table_name like 'fq_%'").fetchone()[0]
    assert left == 0


def test_days_between_visits_capped_at_90_and_pooled(monkeypatch):
    """Week of Mon 1 Jun 2026 at store 1 has three returning visits with gaps of
    147, 7 and 15 days. Every return: median 15. Returns within 90 days (7, 15):
    median 11, and 1 of 3 returning visits is a long absence. Pooled over the
    4-week window (gaps 7, 15 and T's 9 from the week of 18 May): median 9."""
    rows = [
        ("P", 1, "2026-01-05", 12, 20.0, 1, "flower", False),
        ("P", 1, "2026-06-01", 12, 20.0, 1, "flower", False),   # back after 147 days
        ("Q", 1, "2026-05-25", 12, 20.0, 1, "flower", False),
        ("Q", 1, "2026-06-01", 12, 20.0, 1, "flower", False),   # 7 days
        ("R", 1, "2026-05-18", 12, 20.0, 1, "flower", False),
        ("R", 1, "2026-06-02", 12, 20.0, 1, "flower", False),   # 15 days
        ("T", 1, "2026-05-12", 12, 20.0, 1, "flower", False),
        ("T", 1, "2026-05-21", 12, 20.0, 1, "flower", False),   # 9 days, an earlier week
        ("Z", 1, "2026-06-07", 12, 5.0, 1, "flower", False),    # Sunday: completes the week
    ]
    monkeypatch.setattr(sys.modules[__name__], "ROWS", rows)
    assert pf.GAP_CAP_DAYS == 90
    con = build()
    w = week(con, 1, D(2026, 6, 1))
    assert w["median_gap_days"] == 15
    assert w["median_gap_days_90"] == 11
    assert w["long_gap_share"] == pytest.approx(1 / 3)
    assert w["median_gap_days_26w"] == 9
    # the week of 18 May has one capped return (T, 9 days) and nothing longer
    w2 = week(con, 1, D(2026, 5, 18))
    assert w2["median_gap_days_90"] == 9 and w2["long_gap_share"] == 0
    assert row(con, "SELECT gap_cap_days FROM dash_freq_meta")["gap_cap_days"] == 90
