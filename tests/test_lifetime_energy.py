"""Tests for the running total in lifetime_energy.py (no Home Assistant needed)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.apsystems_cloud_crawler.const import DROP_HOLD_TIME
from custom_components.apsystems_cloud_crawler.hold_drop import HeldCounter
from custom_components.apsystems_cloud_crawler.lifetime_energy import (
    LifetimeTotal,
    add_reading,
)

NOW = datetime(2026, 12, 20, 23, 0, 23, tzinfo=UTC)


def test_first_reading_is_only_a_starting_point() -> None:
    total = add_reading(LifetimeTotal(100.0), 23.5, NOW)
    assert total == LifetimeTotal(100.0, HeldCounter(23.5))


def test_increase_adds_the_difference() -> None:
    total = add_reading(LifetimeTotal(10.0, HeldCounter(5.0)), 7.5, NOW)
    assert total == LifetimeTotal(12.5, HeldCounter(7.5))


def test_missing_reading_changes_nothing() -> None:
    total = LifetimeTotal(10.0, HeldCounter(5.0))
    assert add_reading(total, None, NOW) == total


def test_short_drop_adds_nothing() -> None:
    total = add_reading(LifetimeTotal(100.0, HeldCounter(23.5)), 0.0, NOW)
    total = add_reading(total, 23.6, NOW + timedelta(minutes=1))
    assert total.energy == pytest.approx(100.1)


def test_accepted_reset_adds_everything_used_since_the_reset() -> None:
    total = add_reading(LifetimeTotal(100.0, HeldCounter(23.5)), 0.0, NOW)
    total = add_reading(total, 0.2, NOW + DROP_HOLD_TIME)
    assert total.energy == pytest.approx(100.2)
    assert total.counter == HeldCounter(0.2)


def test_small_correction_by_the_portal_is_not_a_reset() -> None:
    total = add_reading(LifetimeTotal(100.0, HeldCounter(18.1)), 17.9, NOW)
    total = add_reading(total, 17.9, NOW + DROP_HOLD_TIME)
    assert total == LifetimeTotal(100.0, HeldCounter(17.9))


def test_double_reset_seen_on_2026_12_21_counts_grid_import_once() -> None:
    """Grid import: reset, yesterday's 18.094 again for 4 minutes, reset.

    Import then grows by 0.012 kWh per minute, as it did that night.
    """
    total = LifetimeTotal(1555.935, HeldCounter(18.094))
    for minute in range(60):
        reading = 18.094 if 1 <= minute < 5 else 0.012 * minute
        total = add_reading(total, reading, NOW + timedelta(minutes=minute))

    assert total.energy == pytest.approx(1555.935 + 0.012 * 59)
