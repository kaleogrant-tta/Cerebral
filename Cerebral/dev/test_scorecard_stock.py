"""
Unit tests for the supply / demand read behind the GM Scorecard's stock
context: scorecard.stock_index and scorecard.stock_read (shared by the
command-line scorecard and the tab), plus the query in
scorecard_prefill.stock_context on a tiny made-up dash file with known answers.

    python -m pytest -q dev/test_scorecard_stock.py      # from Cerebral/
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scorecard as sc
import scorecard_prefill as sp
import scorecard_tab as tab

NAN = float("nan")


# ------------------------------------------------------------ pure function
def test_supply_when_stock_well_under_norm():
    assert sc.stock_read(True, 60, [100, 100, 100, 100]) == "supply"


def test_demand_when_stock_normal():
    assert sc.stock_read(True, 98, [100, 100, 100, 100]) == "demand"


def test_exact_80_percent_is_demand_and_just_under_is_supply():
    # Same strict "<" as the command-line alert: 80% of norm is not "thin".
    assert sc.STOCK_DROP == 0.80
    assert sc.stock_read(True, 80, [100, 100, 100, 100]) == "demand"
    assert sc.stock_read(True, 112, [140, 140, 140, 140]) == "demand"   # 112/140 = 0.8
    assert sc.stock_read(True, 79, [100, 100, 100, 100]) == "supply"
    assert sc.stock_read(True, 81, [100, 100, 100, 100]) == "demand"


@pytest.mark.parametrize("blank", [None, NAN])
def test_cant_tell_when_this_week_has_no_stock_number(blank):
    assert sc.stock_read(True, blank, [100, 100, 100, 100]) == "cant_tell"


def test_too_little_history():
    assert sc.stock_read(True, 60, []) == "short_history"
    assert sc.stock_read(True, 60, [100, 100, 100]) == "short_history"
    # four weeks on the calendar, but two of them have no stock number
    assert sc.stock_read(True, 60, [None, NAN, 100, 100]) == "short_history"
    # too little SALES history to say whether it is down at all
    assert sc.stock_read(None, 60, [100, 100, 100, 100]) == "short_history"


def test_no_read_when_sales_are_not_down():
    # A thin shelf with sales holding is not given a cause.
    assert sc.stock_read(False, 10, [100, 100, 100, 100]) == "not_down"
    assert sc.stock_read(False, None, []) == "not_down"


def test_index_uses_only_the_last_four_weeks_and_skips_blanks():
    idx, base = sc.stock_index(50, [999, 100, 100, 100, 100])
    assert base == 100 and idx == 0.5
    idx, base = sc.stock_index(50, [None, 100, NAN, 300])      # min_weeks=1
    assert base == 200 and idx == 0.25
    assert sc.stock_index(50, [0, 0, 0, 0]) == (None, None)    # no norm to divide by
    assert sc.stock_index(None, [100] * 4) == (None, None)


def test_command_line_note_is_unchanged():
    # stock_note() now goes through stock_index(); its text must be what the
    # old inline arithmetic printed.
    hist = pd.DataFrame({"skus_in_stock": [150.0, 100, 100, 100, 100]})
    r = pd.Series({"skus_in_stock": 75.0, "skus_out": 9.0})
    idx, note = sc.stock_note(hist, r)
    assert idx == 0.75
    assert note == " | in-stock SKUs 75 vs 4-wk avg 100 (75%), 9 stocked out"
    # short history still gets a note on the command line (mean of what exists)
    idx, _ = sc.stock_note(pd.DataFrame({"skus_in_stock": [NAN, 50.0]}), r)
    assert idx == 1.5
    assert sc.stock_note(hist, pd.Series({"skus_in_stock": NAN, "skus_out": NAN})) == (None, "")
    assert sc.stock_note(pd.DataFrame({"x": [1]}), r) == (None, "")


def test_is_down_threshold():
    assert sp.is_down(0.90, 1.00) is True          # exactly 10% under counts
    assert sp.is_down(0.91, 0.95) is False
    assert sp.is_down(1.05, 0.80) is True          # either measure is enough
    assert sp.is_down(None, None) is None
    # the tab's wording quotes the threshold; keep the two together
    pct = f"{sp.DOWN_PCT * 100:.0f}% or more"
    assert pct in tab.STOCK_FOOTNOTE and pct in tab.stock_summary([])


# ------------------------------------------------- query on a tiny dash file
WEEK = dt.date(2026, 6, 29)                         # Monday of 2026-W27


def _dash(rows, baskets=1000, weeks=range(23, 28)):
    """rows: (iso_week, category, net, baskets_with, skus_in_stock, skus_out).
    Each is written twice (two channels) with the stock columns repeated, the
    way publish.py does it, so double counting would show."""
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE dash_basket_week (store_key INT, iso_year INT, "
                "iso_week INT, channel VARCHAR, baskets BIGINT, net DOUBLE)")
    con.execute("CREATE TABLE dash_category_week (store_key INT, iso_year INT, "
                "iso_week INT, channel VARCHAR, category VARCHAR, net DOUBLE, "
                "baskets_with BIGINT, skus_in_stock BIGINT, skus_out BIGINT)")
    for w in weeks:
        for ch in ("In-Store", "Delivery"):
            con.execute("INSERT INTO dash_basket_week VALUES (4, 2026, ?, ?, ?, 0)",
                        [w, ch, baskets // 2])
    for w, cat, net, bw, sku, out in rows:
        for ch in ("In-Store", "Delivery"):
            con.execute("INSERT INTO dash_category_week VALUES (4, 2026, ?, ?, ?, ?, ?, ?, ?)",
                        [w, ch, cat, net / 2, bw // 2, sku, out])
    return con


def _steady(cat, net=10_000, bw=400, sku=100, out=5):
    return [(w, cat, net, bw, sku, out) for w in range(23, 27)]


def test_stock_context_known_answers():
    rows = (_steady("Flower") + [(27, "Flower", 7_000, 300, 60, 25)]         # supply
            + _steady("Vape") + [(27, "Vape", 8_000, 330, 100, 4)]           # demand
            + _steady("Concentrate") + [(27, "Concentrate", 8_000, 330, None, None)]
            + _steady("Edibles") + [(27, "Edibles", 9_800, 395, 50, 30)]     # thin, not down
            + [(26, "Pre-Rolls", 5_000, 200, 80, 2), (27, "Pre-Rolls", 2_000, 90, 40, 9)]
            + _steady("Accessory") + [(27, "Accessory", 1, 1, 1, 1)])        # not a scorecard category
    got = {c["key"]: c for c in sp.stock_context(_dash(rows), 4, WEEK)}
    assert set(got) == {"flower", "vape", "concentrate", "edible", "preroll"}

    f = got["flower"]
    assert (f["skus_now"], f["skus_norm"], f["skus_out"]) == (60, 100, 25)   # not doubled by channel
    assert f["stock_vs_norm"] == pytest.approx(0.60)
    assert f["sales_vs_norm"] == pytest.approx(0.70)
    assert f["pen_vs_norm"] == pytest.approx(0.75)
    assert f["down"] is True and f["read"] == "supply"

    assert got["vape"]["read"] == "demand" and got["vape"]["stock_vs_norm"] == pytest.approx(1.0)
    c = got["concentrate"]
    assert c["read"] == "cant_tell" and c["skus_now"] is None and c["skus_out"] is None
    e = got["edible"]
    assert e["down"] is False and e["read"] == "not_down" and e["stock_vs_norm"] == pytest.approx(0.5)
    p = got["preroll"]                              # one earlier week only
    assert p["prior_weeks"] == 1 and p["down"] is None and p["read"] == "short_history"
    assert p["skus_norm"] is None and p["sales_vs_norm"] is None

    # the wording follows the read, and never names a cause it does not have
    reads = " ".join(tab.stock_reads(list(got.values())))
    assert "Flower - likely supply" in reads and "60 products in stock against a usual 100 (60%)" in reads
    assert "Vape - likely demand" in reads and "Concentrate - can't tell" in reads
    assert "Edibles" not in reads and "Pre-Rolls" not in reads
    table = {r["Category"]: r for r in tab.stock_table(list(got.values()))}
    assert table["Concentrate"]["Products in stock"] == "no data"
    assert table["Pre-Rolls"]["Read"] == "not enough history"
    assert table["Pre-Rolls"]["Usual (4-wk avg)"] == "-"
    hint = tab.oos_hint(list(got.values()))
    assert "Flower: 25 ran out (60 in stock, usual 100)" in hint and "Concentrate" not in hint


def test_stock_context_small_category_gets_no_direction():
    rows = [(w, "Concentrate", 900, 40, 30, 1) for w in range(23, 27)] + [(27, "Concentrate", 300, 12, 10, 8)]
    c = sp.stock_context(_dash(rows), 4, WEEK)[0]
    assert c["too_small"] is True and c["down"] is None
    assert tab.stock_table([c])[0]["Read"] == "too small to read"
    assert tab.stock_reads([c]) == []


def test_stock_context_all_null_and_old_file():
    rows = _steady("Flower", sku=None, out=None) + [(27, "Flower", 7_000, 300, None, None)]
    con = _dash(rows)
    c = sp.stock_context(con, 4, WEEK)[0]
    assert c["read"] == "cant_tell" and tab.oos_hint([c]) == ""
    # an older data file without the stock columns: no context, no exception
    con.execute("ALTER TABLE dash_category_week DROP COLUMN skus_in_stock")
    assert sp.stock_context(con, 4, WEEK) is None
    assert tab.oos_hint(None) == ""


def test_stock_context_crosses_a_year_boundary():
    # 2027-W01 starts Mon 4 Jan 2027; the four weeks before it are 2026-W50..W53.
    con = _dash([], weeks=[])
    for y, w in ((2026, 50), (2026, 51), (2026, 52), (2026, 53), (2027, 1)):
        con.execute("INSERT INTO dash_basket_week VALUES (4, ?, ?, 'In-Store', 1000, 0)", [y, w])
        last = (y, w) == (2027, 1)
        con.execute("INSERT INTO dash_category_week VALUES (4, ?, ?, 'In-Store', 'Flower', ?, ?, ?, 5)",
                    [y, w, 7_000 if last else 10_000, 300 if last else 400, 60 if last else 100])
    c = sp.stock_context(con, 4, dt.date(2027, 1, 4))[0]
    assert c["prior_weeks"] == 4 and c["read"] == "supply"
