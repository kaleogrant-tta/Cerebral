"""Week-over-week board: the brand Up / Down lists and the money formatting.

    python -m pytest dev/test_wow_board.py -q
"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wow_board  # noqa: E402


def _b2(changes):
    return pd.DataFrame({"brand": [f"B{i}" for i in range(len(changes))],
                         "d_net": changes})


def test_down_never_lists_a_brand_that_rose():
    up, down = wow_board.brand_movers(_b2([500, 300, 120, 40, 10, 5, 3, 2, 1]))
    assert down.empty                      # nothing fell, so nothing is listed
    assert len(up) == 8 and list(up.d_net)[:2] == [500, 300]


def test_up_never_lists_a_brand_that_fell():
    up, down = wow_board.brand_movers(_b2([-500, -300, -1]))
    assert up.empty
    assert list(down.d_net) == [-500, -300, -1]


def test_flat_brands_are_in_neither_list():
    up, down = wow_board.brand_movers(_b2([0, 0, 25, -25]))
    assert list(up.d_net) == [25] and list(down.d_net) == [-25]


def test_mixed_week_keeps_the_biggest_eight_each_way():
    up, down = wow_board.brand_movers(_b2(list(range(1, 13)) + [-n for n in range(1, 13)]))
    assert list(up.d_net) == [12, 11, 10, 9, 8, 7, 6, 5]
    assert list(down.d_net) == [-12, -11, -10, -9, -8, -7, -6, -5]


def test_money_has_thousands_commas_and_a_leading_minus():
    assert wow_board._money(217606) == "$217,606"
    assert wow_board._money(-8120.4) == "\u2212$8,120"
    assert wow_board._money(float("nan")) == ""
    assert wow_board._money_delta(40511) == "+$40,511"
    assert wow_board._money_delta(float("nan")) == ""
