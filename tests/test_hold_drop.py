"""Tests for hold_drop.py, including the real readings of 2026-12-21."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.apsystems_cloud_crawler.const import DROP_HOLD_TIME
from custom_components.apsystems_cloud_crawler.hold_drop import HeldCounter, hold_drop

NOW = datetime(2026, 12, 20, 23, 0, 23, tzinfo=UTC)


def test_increase_is_accepted_at_once() -> None:
    assert hold_drop(HeldCounter(5.0), 5.2, NOW) == HeldCounter(5.2)


def test_missing_reading_changes_nothing() -> None:
    counter = HeldCounter(5.0, drop_started=NOW)
    assert hold_drop(counter, None, NOW) == counter


def test_drop_is_ignored_until_it_has_lasted_long_enough() -> None:
    counter = hold_drop(HeldCounter(5.0), 0.1, NOW)
    assert counter.value == 5.0

    counter = hold_drop(counter, 0.2, NOW + DROP_HOLD_TIME - timedelta(seconds=1))
    assert counter.value == 5.0

    counter = hold_drop(counter, 0.3, NOW + DROP_HOLD_TIME)
    assert counter == HeldCounter(0.3)


def test_return_of_the_old_value_restarts_the_wait() -> None:
    counter = hold_drop(HeldCounter(5.0), 0.0, NOW)
    counter = hold_drop(counter, 5.0, NOW + timedelta(minutes=1))
    assert counter == HeldCounter(5.0)

    counter = hold_drop(counter, 0.0, NOW + DROP_HOLD_TIME)
    assert counter.value == 5.0


def test_double_reset_seen_on_2026_12_21_shows_one_single_reset() -> None:
    """Battery charge today: 1.122, 0, 1.122 again for 4 minutes, then 0."""
    counter = HeldCounter(1.122)
    published = []
    for minute in range(20):
        reading = 1.122 if 1 <= minute < 5 else 0.0
        counter = hold_drop(counter, reading, NOW + timedelta(minutes=minute))
        published.append(counter.value)

    # Yesterday's value is kept until 10 minutes after the final reset.
    assert published == [1.122] * 15 + [0.0] * 5
