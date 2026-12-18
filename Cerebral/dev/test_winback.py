#!/usr/bin/env python3
"""
Unit tests for publish_winback.py: the lapse / natural-return tables and the
break-even arithmetic.

    python -m pytest Cerebral/dev/test_winback.py -v   # from the repo root
    python -m pytest dev/test_winback.py -v            # from Cerebral/

Every expected number below is worked out by hand from this little story.
All first purchases are Flower on Thu 1 Jan 2026; the data ends Tue 30 Jun 2026.

  who  first buy     second buy            gap   what it tests
  A    1 Jan (st 1)  -                     -     one purchase ever (plus a return
                                                 and a free gift line that must
                                                 NOT count as coming back)
  B    1 Jan (st 1)  31 Jan (st 1)         30    exactly 30 days: not lapsed at 30
  C    1 Jan (st 1)  3 Mar (st 1), disc.   61    back on day 31 after a 30-day lapse
  D    1 Jan (st 1)  2 Apr (st 1)          91    back on day 61 after a 30-day lapse
  E    1 Jan (st 1)  2 Mar (st 2)          60    another store: back for the chain,
                                                 not for store 1; exactly 60 days
  F    1 Jan (st 3, Vape)  3 Mar (st 3), paid with a loyalty redemption

Lapse day = purchase day + L. For L=30 a 1 Jan purchase lapses on 31 Jan
(January cohort); for L=60 on 2 Mar (March cohort).
Closed cohorts (month end + 60 <= 30 Jun): Jan, Feb, Mar, Apr. May, Jun accrue.
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # Cerebral/
import publish_winback as pw  # noqa: E402

D = dt.date


class _Src:
    """Tiny fact_line / fact_basket writer with the real column names."""

    def __init__(self):
        self.con = duckdb.connect(":memory:")
        self.con.execute("""
            CREATE TABLE fact_line (line_id VARCHAR, basket_id BIGINT, store_key INTEGER, txn_ts TIMESTAMP,
                date_key INTEGER, customer_key VARCHAR, product VARCHAR, category VARCHAR, brand VARCHAR,
                units DOUBLE, net_sales DOUBLE, gross_margin DOUBLE, is_return BOOLEAN);
            CREATE TABLE fact_basket (basket_id BIGINT, store_key INTEGER, txn_ts TIMESTAMP, date_key INTEGER,
                customer_key VARCHAR, basket_net DOUBLE, basket_margin DOUBLE, basket_units DOUBLE,
                loyalty_redeem DOUBLE, discount_amt DOUBLE, used_redemption BOOLEAN, is_return BOOLEAN);""")
        self.bid = 0

    def basket(self, cust, day, store=1, lines=(("Flower", 40.0),), hour=12, discount=0.0,
               redemption=False, is_return=False):
        self.bid += 1
        ts = dt.datetime(day.year, day.month, day.day, hour)
        dk = int(day.strftime("%Y%m%d"))
        net = sum(v for _, v in lines)
        for i, (cat, v) in enumerate(lines):
            self.con.execute("INSERT INTO fact_line VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             [f"L{self.bid}-{i}", self.bid, store, ts, dk, cust, f"{cat} item", cat, "Brand",
                              -1.0 if is_return else 1.0, v, v * 0.5, is_return])
        self.con.execute("INSERT INTO fact_basket VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         [self.bid, store, ts, dk, cust, net, net * 0.5, float(len(lines)),
                          10.0 if redemption else 0.0, discount, redemption, is_return])


@pytest.fixture(scope="module")
def story():
    s = _Src()
    d0 = D(2026, 1, 1)
    for c in "ABCDE":
        s.basket(c, d0)
    s.basket("A", D(2026, 2, 10), lines=(("Flower", -40.0),), is_return=True)   # a return is not a visit
    s.basket("A", D(2026, 2, 12), lines=(("Flower", 0.0), ("Edible", 20.0)))    # free gift flower: not a Flower purchase
    s.basket("B", D(2026, 1, 31))
    s.basket("C", D(2026, 3, 3), lines=(("Flower", 50.0), ("Vape", 30.0)), hour=10, discount=8.0)
    s.basket("C", D(2026, 3, 3), lines=(("Flower", 200.0),), hour=15)           # same day, later: ignored
    s.basket("D", D(2026, 4, 2), lines=(("Flower", 60.0),))
    s.basket("E", D(2026, 3, 2), store=2, lines=(("Flower", 40.0),))
    s.basket("F", d0, store=3, lines=(("Vape", 30.0),))
    s.basket("F", D(2026, 3, 3), store=3, lines=(("Vape", 35.0),), redemption=True)
    s.basket(None, D(2026, 6, 30), lines=(("Accessory", 5.0),))                 # sets the last day of data
    pw.build_winback(s.con, src_attached=False, min_customers=1)
    return s.con


def _cohort(con, store, cat, L, month):
    r = con.execute("""SELECT status, lapsed, returned_30, returned_60, rate_30, rate_60
                       FROM dash_winback_cohort WHERE store_key = ? AND category = ? AND lapse_days = ?
                         AND cohort_month = ?""", [store, cat, L, month]).fetchone()
    return r


def _segment(con, store, cat, L):
    cur = con.execute("SELECT * FROM dash_winback_segment WHERE store_key = ? AND category = ? AND lapse_days = ?",
                      [store, cat, L])
    row = cur.fetchone()
    return dict(zip([c[0] for c in cur.description], row)) if row else None


# ------------------------------------------------------------------ who is lapsed
def test_lapsed_at_30_days_store(story):
    # A, C, D lapse on 31 Jan; E too (the store-2 visit is not a store-1 purchase).
    # B bought again exactly 30 days later, so B is NOT lapsed at 30.
    # Only C is back within 60 days (day 31); nobody within 30.
    assert _cohort(story, 1, "Flower", 30, D(2026, 1, 1)) == ("closed", 4, 0, 1, 0.0, 0.25)


def test_lapsed_at_30_days_chain(story):
    # Chain-wide E came back on day 30 (2 Mar, at store 2): inside both windows.
    assert _cohort(story, 0, "Flower", 30, D(2026, 1, 1)) == ("closed", 4, 1, 2, 0.25, 0.5)


def test_day_31_and_day_61_of_the_follow_up(story):
    # C returned 31 days after the 30-day lapse day: misses the 30-day window, makes the 60-day one.
    # D returned 61 days after it: misses both.
    st, lapsed, r30, r60, *_ = _cohort(story, 1, "Flower", 30, D(2026, 1, 1))
    assert (r30, r60) == (0, 1)
    # At L=45 (lapse day 15 Feb, February cohort): C is back on day 16, D on day 46 (60-day window only).
    assert _cohort(story, 1, "Flower", 45, D(2026, 2, 1)) == ("closed", 4, 1, 2, 0.25, 0.5)


def test_lapsed_at_60_days(story):
    # Store 1, lapse day 2 Mar: A, C, D, E. C is back the next day, D on day 31.
    assert _cohort(story, 1, "Flower", 60, D(2026, 3, 1)) == ("closed", 4, 1, 2, 0.25, 0.5)
    # Chain: E bought again exactly 60 days later, so E is not lapsed at 60.
    assert _cohort(story, 0, "Flower", 60, D(2026, 3, 1)) == ("closed", 3, 1, 2, pytest.approx(1 / 3), pytest.approx(2 / 3))


def test_second_lapse_of_the_same_customer(story):
    # B's 31 Jan purchase lapses on 2 Mar at L=30 and B never returns.
    assert _cohort(story, 1, "Flower", 30, D(2026, 3, 1)) == ("closed", 1, 0, 0, 0.0, 0.0)
    # No customer is counted twice in one cohort month.
    assert story.execute("SELECT count(*) FROM dash_winback_cohort WHERE lapsed < 1").fetchone()[0] == 0


def test_single_purchase_customer_and_non_purchases(story):
    # A bought once. The return (10 Feb) and the free gift line (12 Feb) must not look like a visit:
    # at L=30 A is lapsed and not back (covered by the store count of 0 returns within 30 days),
    # and A's only later Flower "line" being $0 means no February / March Flower event exists for A.
    assert _cohort(story, 1, "Flower", 30, D(2026, 2, 1)) is None
    # The $20 Edible in that basket IS a purchase: A lapses in Edible on 14 Mar (12 Feb + 30).
    assert _cohort(story, 1, "Edible", 30, D(2026, 3, 1)) == ("closed", 1, 0, 0, 0.0, 0.0)


def test_accruing_cohort_has_no_rates(story):
    # D's 2 Apr purchase lapses on 2 May; May + 60 days runs past 30 Jun, so the cohort is still accruing.
    assert _cohort(story, 1, "Flower", 30, D(2026, 5, 1)) == ("accruing", 1, None, None, None, None)
    n = story.execute("""SELECT count(*) FROM dash_winback_cohort
                         WHERE status = 'accruing' AND (rate_30 IS NOT NULL OR rate_60 IS NOT NULL
                               OR returned_30 IS NOT NULL OR returned_60 IS NOT NULL)""").fetchone()[0]
    assert n == 0


def test_closed_cohorts_60_day_rate_never_below_30_day(story):
    bad = story.execute("SELECT count(*) FROM dash_winback_cohort WHERE status = 'closed' AND rate_60 < rate_30").fetchone()[0]
    assert bad == 0


# ------------------------------------------------------------------ return baskets, discount split
def test_segment_pools_closed_cohorts_store(story):
    s = _segment(story, 1, "Flower", 30)
    # Closed L=30 cohorts: Jan (A, C, D, E), Mar (B), Apr (C again, after the 3 Mar purchase).
    assert (s["lapsed"], s["lapsed_people"], s["returned_30"], s["returned_60"]) == (6, 5, 0, 1)
    assert s["rate_60"] == pytest.approx(1 / 6)
    # C's return basket is the 10:00 one: $80 in all, $50 of it Flower, with a discount.
    assert (s["return_net_mean"], s["return_net_median"], s["return_cat_net_mean"]) == (80.0, 80.0, 50.0)
    assert (s["returned_60_disc"], s["returned_60_nodisc"]) == (1, 0)
    assert s["disc_net_mean"] == 80.0 and s["nodisc_net_mean"] is None
    assert s["suppressed"] is False


def test_segment_with_and_without_discount_chain(story):
    s = _segment(story, 0, "Flower", 30)
    # Chain: Jan 4 lapses, Mar 1 (B), Apr 2 (C, and E after the 2 Mar purchase).
    assert (s["lapsed"], s["returned_30"], s["returned_60"]) == (7, 1, 2)
    # Returns: C ($80, discounted) and E ($40, no discount).
    assert (s["returned_60_disc"], s["returned_60_nodisc"]) == (1, 1)
    assert (s["disc_net_mean"], s["nodisc_net_mean"]) == (80.0, 40.0)
    assert (s["return_net_mean"], s["return_net_median"]) == (60.0, 60.0)


def test_loyalty_redemption_counts_as_discount(story):
    s = _segment(story, 3, "Vape", 30)
    assert (s["lapsed"], s["returned_60"], s["returned_60_disc"], s["returned_60_nodisc"]) == (2, 1, 1, 0)


def test_newly_lapsed(story):
    # L=60: D's 2 Apr purchase lapses on 1 Jun, inside the last 30 days, not back since.
    assert _segment(story, 1, "Flower", 60)["newly_lapsed"] == 1
    # L=30: nobody's lapse day falls in June.
    assert _segment(story, 1, "Flower", 30)["newly_lapsed"] is None


def test_meta_and_no_identifier_columns(story):
    first, through, n, closed = story.execute(
        "SELECT data_first, data_through, min_customers, closed_cohorts FROM dash_winback_meta").fetchone()
    assert (first, through, n) == (D(2026, 1, 1), D(2026, 6, 30), 1)
    assert closed == 4                                   # Jan, Feb, Mar, Apr
    assert pw.leak_check(story) == []
    names = [r[0] for r in story.execute(
        "SELECT column_name FROM duckdb_columns() WHERE table_name LIKE 'dash_winback_%'").fetchall()]
    assert not [c for c in names if "key" in c and c != "store_key"]


# ------------------------------------------------------------------ small-cell rule
def _crowd(min_customers=None):
    s = _Src()
    d0 = D(2026, 1, 1)
    for i in range(25):                                  # store 1: 25 lapsed, 3 of them return in February
        s.basket(f"S1-{i}", d0, store=1)
        if i < 3:
            s.basket(f"S1-{i}", D(2026, 2, 20), store=1, lines=(("Flower", 50.0),))
    for i in range(24):                                  # store 2: 24 lapsed - one short
        s.basket(f"S2-{i}", d0, store=2)
    s.basket(None, D(2026, 6, 30), lines=(("Accessory", 5.0),))
    if min_customers is None:
        pw.build_winback(s.con, src_attached=False)
    else:
        pw.build_winback(s.con, src_attached=False, min_customers=min_customers)
    return s.con


def test_default_threshold_is_25():
    assert pw.MIN_CUSTOMERS == 25
    con = _crowd()
    assert con.execute("SELECT min_customers FROM dash_winback_meta").fetchone()[0] == 25
    # 25 customers: published. 3 of 25 came back (20 Feb is day 20 after the 31 Jan lapse day).
    assert _cohort(con, 1, "Flower", 30, D(2026, 1, 1)) == ("closed", 25, 3, 3, 0.12, 0.12)
    # 24 customers: the row stays, every number is blank.
    assert _cohort(con, 2, "Flower", 30, D(2026, 1, 1)) == ("suppressed", None, None, None, None, None)
    assert _cohort(con, 0, "Flower", 30, D(2026, 1, 1))[:2] == ("closed", 49)
    s2 = _segment(con, 2, "Flower", 30)
    assert s2["suppressed"] is True
    assert all(v is None for k, v in s2.items() if k not in ("store_key", "category", "lapse_days", "suppressed"))
    # Store 1's rate is published, but the return-basket averages rest on 3 customers and are not.
    s1 = _segment(con, 1, "Flower", 30)
    assert s1["suppressed"] is False and s1["rate_60"] == pytest.approx(3 / 28)   # 25 Jan lapses + the 3 lapsing again
    assert s1["return_net_mean"] is None and s1["returned_60_disc"] is None and s1["nodisc_net_mean"] is None
    # No published count sits below the threshold.
    assert con.execute("SELECT count(*) FROM dash_winback_cohort WHERE lapsed < 25").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM dash_winback_segment WHERE lapsed_people < 25").fetchone()[0] == 0


def test_threshold_is_a_parameter():
    con = _crowd(min_customers=3)
    assert _cohort(con, 2, "Flower", 30, D(2026, 1, 1)) == ("closed", 24, 0, 0, 0.0, 0.0)
    assert _segment(con, 1, "Flower", 30)["return_net_mean"] == 50.0


# ------------------------------------------------------------------ break-even arithmetic
def test_break_even_worked_example():
    # 1,000 lapsed customers, 12% come back anyway, 20% off, 50% margin, $40 on the category per visit.
    #   come back anyway: 120. Discount handed to them: 120 x $40 x 20% = $960.
    #   each extra customer earns $40 x (50% - 20%) = $12 after the discount.
    #   extra customers needed: $960 / $12 = 80 = 8.0 points on top of the 12%.
    r = pw.break_even(0.12, 0.20, 0.50, pool=1000, spend=40.0)
    assert r["extra_rate"] == pytest.approx(0.08)
    assert r["total_rate"] == pytest.approx(0.20)
    assert r["giveaway"] == pytest.approx(960.0)
    assert r["margin_per_extra"] == pytest.approx(12.0)
    assert r["extra_needed"] == pytest.approx(80.0)
    assert r["anyway"] == pytest.approx(120.0)
    assert r["verdict"] == "possible"
    # the break-even rate does not depend on the basket size or the pool
    assert pw.break_even(0.12, 0.20, 0.50, pool=50, spend=95.0)["extra_rate"] == pytest.approx(0.08)


def test_break_even_natural_rate_too_high_to_pay():
    # 60% come back anyway, 25% off, 45% margin:
    #   extra needed = 0.60 x 0.25 / (0.45 - 0.25) = 0.75 -> 60% + 75% = 135% of the lapsed group.
    #   More than everyone: no offer at this depth can pay for itself.
    r = pw.break_even(0.60, 0.25, 0.45)
    assert r["extra_rate"] == pytest.approx(0.75)
    assert r["total_rate"] == pytest.approx(1.35)
    assert r["verdict"] == "impossible"


def test_break_even_other_verdicts():
    # discount as deep as the margin: every extra sale earns nothing, so it never pays
    r = pw.break_even(0.10, 0.50, 0.50)
    assert r["verdict"] == "never" and r["extra_rate"] is None
    assert pw.break_even(0.10, 0.60, 0.50, pool=100, spend=40)["extra_needed"] is None
    # 30% anyway, 30% off, 50% margin: needs 45 points extra - more than come back on their own
    r = pw.break_even(0.30, 0.30, 0.50)
    assert r["extra_rate"] == pytest.approx(0.45) and r["verdict"] == "steep"
    # nobody comes back anyway: nothing is given away, any extra customer is a gain
    r = pw.break_even(0.0, 0.20, 0.50)
    assert r["extra_rate"] == 0.0 and r["verdict"] == "possible"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
