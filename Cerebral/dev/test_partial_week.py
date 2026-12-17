#!/usr/bin/env python3
"""
Unit tests for the partial-week hold-back rule in tta_etl.py.

    python -m pytest Cerebral/dev/test_partial_week.py -v   # from the repo root
    python Cerebral/dev/test_partial_week.py                # plain script

The rule: shifted_date = (txn_ts - WEEK_BOUNDARY_HOUR hours).date(); the last
complete Sunday is the latest shifted Sunday in the drop, and every row whose
shifted date is later than that Sunday is held back for the next drop.
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # Cerebral/
from tta_etl import WEEK_BOUNDARY_HOUR, held_back_mask, last_complete_sunday  # noqa: E402

# 2026-12-07 is a Monday, 2026-12-13 a Sunday, 2026-12-14 the next Monday.
SUN = dt.date(2026, 12, 13)


def _drop(*stamps: str) -> pd.Series:
    """A week of ordinary daytime orders Mon 7 Dec - Sun 13 Dec plus the
    extra timestamps given, so each test only states what makes it special."""
    base = [f"2026-12-{d:02d} {h:02d}:00" for d in range(7, 14) for h in (11, 15, 19)]
    return pd.to_datetime(pd.Series(base + list(stamps)))


def test_boundary_hour_is_one():
    # The tests below assume the Monday 01:00 business-week boundary.
    assert WEEK_BOUNDARY_HOUR == 1


def test_drop_ending_sunday_evening_holds_nothing():
    ts = _drop("2026-12-13 23:30")
    assert last_complete_sunday(ts) == SUN
    assert not held_back_mask(ts).any()


def test_drop_ending_monday_before_boundary_holds_nothing():
    # 00:30 Monday is 23:30 Sunday on the shifted clock: it belongs to the
    # closing week and must be written with it.
    ts = _drop("2026-12-14 00:30")
    assert last_complete_sunday(ts) == SUN
    assert not held_back_mask(ts).any()


def test_drop_ending_monday_afternoon_holds_monday_only():
    ts = _drop("2026-12-14 00:30", "2026-12-14 01:00", "2026-12-14 14:00")
    assert last_complete_sunday(ts) == SUN
    m = held_back_mask(ts)
    held = sorted(ts[m].dt.strftime("%Y-%m-%d %H:%M"))
    assert held == ["2026-12-14 01:00", "2026-12-14 14:00"]
    # every Sunday row survives, and so does Monday 00:30
    kept = ts[~m]
    assert (kept.dt.date == SUN).sum() == 3
    assert "2026-12-14 00:30" in set(kept.dt.strftime("%Y-%m-%d %H:%M"))


def test_drop_ending_wednesday_holds_mon_to_wed():
    ts = _drop("2026-12-14 12:00", "2026-12-15 12:00", "2026-12-16 09:00")
    assert last_complete_sunday(ts) == SUN
    m = held_back_mask(ts)
    assert sorted(ts[m].dt.date.unique()) == [dt.date(2026, 12, 14),
                                              dt.date(2026, 12, 15),
                                              dt.date(2026, 12, 16)]
    assert int(m.sum()) == 3
    assert int((~m).sum()) == 21


def test_shared_cutoff_applies_to_other_frames():
    # A basket / redemption frame trimmed with the cutoff from the line frame
    # agrees with the line frame row for row.
    lines = _drop("2026-12-14 00:30", "2026-12-14 14:00")
    cutoff = last_complete_sunday(lines)
    baskets = pd.to_datetime(pd.Series(["2026-12-13 20:00", "2026-12-14 00:30",
                                        "2026-12-14 14:00"]))
    assert held_back_mask(baskets, cutoff).tolist() == [False, False, True]


def test_empty_series_holds_nothing():
    ts = pd.Series([], dtype="datetime64[ns]")
    assert last_complete_sunday(ts) is None
    assert held_back_mask(ts).empty


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
