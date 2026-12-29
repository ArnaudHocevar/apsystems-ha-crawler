"""Ignore short-lived drops of a daily energy counter.

Just after midnight the portal can reset a counter, return yesterday's total
for a few minutes, and reset it again. On 2026-12-21 (Paris time) battery
charge went 1.122, 0 (00:00:23), 1.122 (00:01:25), 0 (00:05:35). Home Assistant
counts the return to 1.122 as new energy, so the day is counted twice.

A drop is therefore accepted only after the counter has stayed below its
previous value for DROP_HOLD_TIME. Until then the previous value is kept.

Edge cases:
* Late reset: harmless, Home Assistant only uses differences between readings.
* Old value returns: the wait starts again at the next drop.
* Missing reading: ignored, but the waiting time keeps running.
* Restart during the wait: callers restore the last value, and the wait starts
  again.
* Yesterday's total returns after more than DROP_HOLD_TIME: not detected.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .const import DAILY_ROLLOVER_EPSILON_KWH, DROP_HOLD_TIME


@dataclass(frozen=True, slots=True)
class HeldCounter:
    """The last accepted value, and when the drop being ignored started."""

    value: float | None = None
    drop_started: datetime | None = None


def hold_drop(counter: HeldCounter, reading: float | None, now: datetime) -> HeldCounter:
    """Return the counter after one new portal reading."""
    if reading is None:
        return counter
    if counter.value is None or reading >= counter.value - DAILY_ROLLOVER_EPSILON_KWH:
        return HeldCounter(reading)

    drop_started = counter.drop_started or now
    if now - drop_started >= DROP_HOLD_TIME:
        return HeldCounter(reading)
    return HeldCounter(counter.value, drop_started)
