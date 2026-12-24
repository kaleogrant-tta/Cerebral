#!/usr/bin/env python3
"""
Unit tests for publish_panel_sheets.py: the three idea-panel tabs.

    python -m pytest dev/test_panel_sheets.py -v            # from Cerebral/

Every expected number is worked out by hand from this little story (store 4,
in-store unless said). Weeks: ISO 2026 week 2 = Mon 5 Jan, week 3 = Mon 12 Jan.

  basket  when               who      margin  note
  1       Mon 5 Jan 10:15    111      10      first ever purchase of 111
  2       Mon 5 Jan 10:45    Habc      8      name-hash customer (not resolved)
  3       Tue 6 Jan 18:05    -         5      walk-in, no customer
  4       Fri 9 Jan 18:30    111      12      same week as 111's first -> still NEW
  5       Mon 12 Jan 10:20   111       7      week 3 -> RETURNING
  6       Mon 12 Jan 11:00   222       9      first ever purchase of 222 -> NEW
  7       Mon 12 Jan 11:30   333       4      Delivery; 333's first ever purchase
  8       Tue 13 Jan 12:00   333       6      in-store, same week as first -> NEW
  9       Tue 13 Jan 12:10   222      -9      a RETURN: never counted
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # Cerebral/
import publish_panel_sheets as pp  # noqa: E402

T = dt.datetime


def _src():
    con = duckdb.connect(":memory:")
    con.execute("""
        CREATE TABLE fact_basket (basket_id BIGINT, store_key INTEGER, txn_ts TIMESTAMP, date_key INTEGER,
            iso_year INTEGER, iso_week INTEGER, day_of_week INTEGER, channel VARCHAR, customer_key VARCHAR,
            basket_net DOUBLE, basket_margin DOUBLE, is_return BOOLEAN);
        CREATE TABLE fact_line (line_id VARCHAR, basket_id BIGINT, store_key INTEGER, txn_ts TIMESTAMP,
            iso_year INTEGER, iso_week INTEGER, channel VARCHAR, customer_key VARCHAR, product VARCHAR,
            category VARCHAR, units DOUBLE, net_sales DOUBLE, gross_margin DOUBLE, is_return BOOLEAN);
    """)
    baskets = [
        (1, T(2026, 1, 5, 10, 15), 2, 1, "In-Store", "111", 20, 10, False),
        (2, T(2026, 1, 5, 10, 45), 2, 1, "In-Store", "Habc", 16, 8, False),
        (3, T(2026, 1, 6, 18, 5), 2, 2, "In-Store", None, 10, 5, False),
        (4, T(2026, 1, 9, 18, 30), 2, 5, "In-Store", "111", 24, 12, False),
        (5, T(2026, 1, 12, 10, 20), 3, 1, "In-Store", "111", 14, 7, False),
        (6, T(2026, 1, 12, 11, 0), 3, 1, "In-Store", "222", 18, 9, False),
        (7, T(2026, 1, 12, 11, 30), 3, 1, "Delivery", "333", 8, 4, False),
        (8, T(2026, 1, 13, 12, 0), 3, 2, "In-Store", "333", 12, 6, False),
        (9, T(2026, 1, 13, 12, 10), 3, 2, "In-Store", "222", -18, -9, True),
    ]
    for bid, ts, wk, dow, ch, ck, net, mar, ret in baskets:
        con.execute("INSERT INTO fact_basket VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    [bid, 4, ts, int(ts.strftime("%Y%m%d")), 2026, wk, dow, ch, ck, net, mar, ret])
    lines = [
        # basket, week, channel, product, category, units, net, margin, is_return
        (1, 2, "In-Store", "Good Green Flower Sour Diesel 3.5g", "Flower", 1, 32, 16, False),
        (1, 2, "In-Store", "Rythm Flower Jet Fuel 3.54 g", "Flower", 1, 50, 25, False),
        (2, 2, "In-Store", "Find Flower Gas Lit 28g", "Flower", 1, 140, 60, False),
        (3, 2, "In-Store", "Find Flower Island Bloom 1oz", "Flower", 2, 280, 120, False),
        (4, 2, "In-Store", "House Flower Mystery Jar", "Flower", 1, 40, 20, False),
        (4, 2, "In-Store", "Dogwalkers Pre Roll 3.5g 5pk", "Pre-Roll", 1, 30, 15, False),
        (7, 3, "Delivery", "Good Green Flower Sour Diesel 3.5g", "Flower", 1, 32, 16, False),
        (9, 3, "In-Store", "Good Green Flower Sour Diesel 3.5g", "Flower", 1, 32, 16, True),
    ]
    for i, (bid, wk, ch, prod, cat, u, net, mar, ret) in enumerate(lines):
        con.execute("INSERT INTO fact_line VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [f"L{i}", bid, 4, T(2026, 1, 5), 2026, wk, ch, None, prod, cat, u, net, mar, ret])
    return con


@pytest.mark.parametrize("name,want", [
    ("Good Green Flower Sour Diesel 3.5g", "3.5g (eighth)"),
    ("Rythm Flower Jet Fuel 3.54 g", "3.5g (eighth)"),
    ("Find Flower Gas Lit 28g", "28g (ounce)"),
    ("Find Flower Island Bloom 1oz", "28g (ounce)"),
    ("Leal Flower Half Ounce Blue Dream", "14g (half oz)"),
    ("Dumbo Electric Ready to Roll 14g", "14g (half oz)"),
    ("Matter Zoap 1/8 oz", "3.5g (eighth)"),
    ("Hudson Flower Quarter Runtz", "7g (quarter)"),
    ("Mini Mart Flower 7 grams", "7g (quarter)"),
    ("Back Home Flower 1g", "1g"),
    ("Smalls Flower 4.2g", "other size"),
    ("SpaceBuds Moon Rocks Flower Blueberry Muffin 4g", "other size"),
    ("Find Flower Universe OG 70g", "over 28g (bulk)"),
    ("Find Flower Cherry Patties 70G", "over 28g (bulk)"),
    ("Hepworth Flower Bubble Fritter 56g", "over 28g (bulk)"),
    ("HVH Flower Farmers Blend 84g", "over 28g (bulk)"),
    ("Big Bag Flower 2oz", "over 28g (bulk)"),
    ("House Flower Mystery Jar", "size not in name"),
    ("Strain OG #18 Flower", "size not in name"),
    (None, "size not in name"),
])
def test_size_bucket(name, want):
    assert pp.size_bucket(name) == want


def test_hour_table():
    h = pp.build_hour(_src())
    # in-store, non-return baskets only: 1,2,3,4,5,6,8 = 7 (delivery 7 and return 9 left out)
    assert int(h["baskets"].sum()) == 7
    got = {(int(r.iso_week), int(r.day_of_week), int(r.hour)): (int(r.baskets), float(r.gross_margin))
           for r in h.itertuples()}
    assert got[(2, 1, 10)] == (2, 18.0)      # baskets 1 and 2
    assert got[(2, 2, 18)] == (1, 5.0)       # basket 3
    assert got[(2, 5, 18)] == (1, 12.0)      # basket 4
    assert got[(3, 1, 10)] == (1, 7.0)       # basket 5
    assert got[(3, 1, 11)] == (1, 9.0)       # basket 6 (delivery basket 7 at 11:30 is not here)
    assert got[(3, 2, 12)] == (1, 6.0)       # basket 8 (the return at 12:10 is not here)


def test_hour_table_keeps_only_newest_weeks():
    h = pp.build_hour(_src(), weeks=1)
    assert set(h["iso_week"]) == {3}


def test_newret_table():
    n = pp.build_newret(_src(), min_customers=0)
    row = {int(r.iso_week): r for r in n[n.store_key == 4].itertuples()}
    w2, w3 = row[2], row[3]
    # week 2: baskets 1,2,3,4. Known: 1,2,4. Loyalty id: 1,4 (both customer 111, new that week)
    assert (w2.baskets, w2.baskets_with_customer, w2.baskets_resolved) == (4, 3, 2)
    assert (w2.customers_resolved, w2.new_customers, w2.returning_customers) == (1, 1, 0)
    assert (w2.baskets_new, w2.baskets_returning) == (2, 0)
    assert (w2.margin_new, w2.margin_returning) == (22.0, 0.0)
    # every customer key: 111 and the name-hash customer Habc are both new in week 2
    assert (w2.customers_all, w2.new_customers_all, w2.returning_customers_all) == (2, 2, 0)
    assert (w2.baskets_new_all, w2.margin_new_all) == (3, 30.0)       # baskets 1, 2, 4
    # week 3 in-store: baskets 5 (111, returning), 6 (222, new), 8 (333, new: first purchase
    # was the delivery order the day before, in the same week)
    assert (w3.baskets, w3.baskets_with_customer, w3.baskets_resolved) == (3, 3, 3)
    assert (w3.customers_resolved, w3.new_customers, w3.returning_customers) == (3, 2, 1)
    assert (w3.margin_new, w3.margin_returning) == (15.0, 7.0)
    assert (w3.customers_all, w3.new_customers_all, w3.returning_customers_all) == (3, 2, 1)
    # the all-stores row (store_key 0) equals store 4 here, the only store
    all3 = n[(n.store_key == 0) & (n.iso_week == 3)].iloc[0]
    assert (all3.baskets, all3.new_customers) == (3, 2)


def test_newret_small_cells_are_blank():
    n = pp.build_newret(_src())                      # default threshold of 25
    assert n["new_customers"].isna().all() and n["margin_new"].isna().all()
    assert n["returning_customers"].isna().all()
    assert n["new_customers_all"].isna().all() and n["margin_new_all"].isna().all()
    assert (n["baskets"] > 0).all()                  # plain basket counts stay


def test_flower_table():
    f, names = pp.build_flower(_src())
    got = {r.size_bucket: (float(r.units), float(r.net_sales), int(r.baskets_containing))
           for r in f[f.iso_week == 2].itertuples()}
    assert got["3.5g (eighth)"] == (2.0, 82.0, 1)     # two eighths, both in basket 1
    assert got["28g (ounce)"] == (3.0, 420.0, 2)      # 28g in basket 2, two 1oz in basket 3
    assert got["size not in name"] == (1.0, 40.0, 1)
    # the pre-roll line, the delivery line and the return are all left out
    assert f[f.iso_week == 3].empty
    assert "Dogwalkers Pre Roll 3.5g 5pk" not in set(names["product"])


def test_no_identifying_columns_and_report_runs(capsys):
    con = _src()
    tabs, names = pp.build_all(con)
    assert list(tabs) == pp.TABS
    for df in tabs.values():
        assert not [c for c in df.columns if pp.FORBIDDEN_COL.search(c)]
    pp.report(con, tabs, names)
    out = capsys.readouterr().out
    assert "ISO 2026 week 3" in out and "could not be sized" in out


def test_pick_full_week_skips_a_sliver():
    # newest week has 68 baskets against about 10,000 in a normal week: use the one before
    assert pp.pick_full_week([(2026, 50, 68), (2026, 49, 9800), (2026, 48, 8100)]) == (2026, 49)
    # a normal newest week is kept, even if it is a quieter one
    assert pp.pick_full_week([(2026, 51, 9000), (2026, 50, 10100)]) == (2026, 51)
    # year boundary
    assert pp.pick_full_week([(2027, 1, 40), (2026, 53, 9500)]) == (2026, 53)
