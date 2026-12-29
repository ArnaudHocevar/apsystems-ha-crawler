"""Tests for the history backfill (statistics.py).

The recorder is replaced by a fake that remembers what was written, and the
portal by a fake that encodes its times as described in ``_hour_start``.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import homeassistant.util.dt as dt_util
import pytest
from homeassistant.components.recorder.statistics import valid_statistic_id

from custom_components.apsystems_cloud_crawler import statistics
from custom_components.apsystems_cloud_crawler.const import (
    DAILY_ENERGY_BATCH_FIELDS,
    DAILY_ENERGY_SENSORS,
)
from custom_components.apsystems_cloud_crawler.statistics import (
    _hour_start,
    _statistic_id,
    async_backfill_date_range,
    async_backfill_statistics,
)

PARIS = ZoneInfo("Europe/Paris")
SOLAR = _statistic_id("entry123", "DE2")
NOV_1, NOV_2, NOV_3 = date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3)


def portal_time(local: datetime) -> int:
    """Encode a local time as the portal does: as if it were UTC+8, whatever its time zone."""
    return int(local.replace(tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)


class FakePortal:
    """Returns 0.1 kWh for each 5 minutes up to ``now``, i.e. 1.2 kWh per hour."""

    def __init__(self, now: datetime, missing: tuple[date, ...] = ()) -> None:
        self.now = now.replace(tzinfo=None)
        self.missing = missing
        self.requested: list[date] = []

    async def async_get_power_on_current_day_batch(self, day: str) -> dict[str, Any] | None:
        midnight = datetime.strptime(day, "%Y%m%d")  # noqa: DTZ007
        self.requested.append(midnight.date())
        if midnight.date() in self.missing:
            return None
        times = [midnight + timedelta(minutes=5 * i) for i in range(288)]
        times = [t for t in times if t < self.now]
        return {"time": [portal_time(t) for t in times]} | {
            fields["series"]: ["0.1"] * len(times) for fields in DAILY_ENERGY_BATCH_FIELDS.values()
        }


class FakeRecorder:
    """Keeps the hourly points of each statistic in memory."""

    def __init__(self) -> None:
        self.points: dict[str, dict[datetime, Any]] = {}

    async def async_add_executor_job(self, func: Callable[..., Any], *args: Any) -> Any:
        return func(*args)

    def async_clear_statistics(self, statistic_ids: list[str]) -> None:
        for statistic_id in statistic_ids:
            self.points.pop(statistic_id, None)

    def add(self, _hass: Any, metadata: Any, points: list[Any]) -> None:
        stored = self.points.setdefault(metadata["statistic_id"], {})
        stored.update({point["start"]: point for point in points})

    def last(self, _hass: Any, _count: int, statistic_id: str, *_: Any) -> dict[str, Any]:
        if not (stored := self.points.get(statistic_id)):
            return {}
        start = max(stored)
        end = (start + timedelta(hours=1)).timestamp()
        return {statistic_id: [{"end": end, "sum": stored[start]["sum"]}]}


@pytest.fixture
def recorder() -> Iterator[FakeRecorder]:
    """Set Home Assistant to Paris time, with an empty fake recorder."""
    fake = FakeRecorder()
    previous = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(PARIS)
    with (
        patch.object(statistics, "get_instance", return_value=fake),
        patch.object(statistics, "get_last_statistics", fake.last),
        patch.object(statistics, "async_add_external_statistics", fake.add),
    ):
        yield fake
    dt_util.set_default_time_zone(previous)


@contextmanager
def at(now: datetime) -> Iterator[None]:
    """Make Home Assistant's clock show the given time."""
    with (
        patch.object(dt_util, "utcnow", return_value=now.astimezone(UTC)),
        patch.object(dt_util, "now", return_value=now),
    ):
        yield


async def backfill(
    now: datetime, start: date, end: date, *, missing: tuple[date, ...] = (), rebuild: bool = False
) -> int:
    """Run a backfill at the given local time."""
    with at(now):
        return await async_backfill_date_range(
            None, "entry123", "S", FakePortal(now, missing), start, end, rebuild=rebuild
        )


@pytest.mark.parametrize(
    ("day", "time_zone", "utc_hour"),
    [
        (date(2026, 9, 20), "Europe/Paris", 10),  # The three dates of issue 7.
        (date(2026, 10, 28), "Europe/Paris", 11),
        (date(2026, 11, 30), "Europe/Paris", 11),
        (date(2026, 11, 30), "America/New_York", 17),
        (date(2026, 11, 30), "Australia/Sydney", 1),
    ],
)
def test_noon_at_the_plant_is_stored_at_noon(day: date, time_zone: str, utc_hour: int) -> None:
    noon = portal_time(datetime(day.year, day.month, day.day, 12, tzinfo=UTC))
    with patch.object(dt_util, "get_default_time_zone", return_value=ZoneInfo(time_zone)):
        stored = _hour_start(noon, day)
    assert stored == datetime(day.year, day.month, day.day, utc_hour, tzinfo=UTC)


def test_midnight_at_the_end_belongs_to_the_day_that_ends(recorder: FakeRecorder) -> None:
    end_of_day = portal_time(datetime(2026, 11, 2, tzinfo=PARIS))
    assert _hour_start(end_of_day, NOV_1) == datetime(2026, 11, 1, 22, tzinfo=UTC)


def test_another_time_encoding_is_refused(recorder: FakeRecorder) -> None:
    real_utc = datetime(2026, 11, 1, 20, tzinfo=UTC).timestamp() * 1000
    with pytest.raises(ValueError, match="not within"):
        _hour_start(real_utc, NOV_1)


async def test_total_continues_over_a_day_without_data(recorder: FakeRecorder) -> None:
    now = datetime(2026, 11, 4, 12, tzinfo=PARIS)
    await backfill(now, NOV_1, NOV_3, missing=(NOV_2,))
    stored = recorder.points[SOLAR]
    assert len(recorder.points) == 6
    assert len(stored) == 48
    assert stored[max(stored)]["sum"] == pytest.approx(48 * 1.2)


async def test_restart_in_the_middle_of_an_hour_loses_nothing(recorder: FakeRecorder) -> None:
    """The unfinished hour is left out, then written in full by the next run."""
    await backfill(datetime(2026, 11, 1, 10, 20, tzinfo=PARIS), NOV_1, NOV_1)
    assert max(recorder.points[SOLAR]) == datetime(2026, 11, 1, 8, tzinfo=UTC)

    await backfill(datetime(2026, 11, 2, 12, tzinfo=PARIS), NOV_1, NOV_1)
    stored = recorder.points[SOLAR]
    assert len(stored) == 24
    assert all(point["state"] == pytest.approx(1.2) for point in stored.values())
    assert stored[max(stored)]["sum"] == pytest.approx(24 * 1.2)


async def test_rebuild_replaces_everything(recorder: FakeRecorder) -> None:
    now = datetime(2026, 11, 4, 12, tzinfo=PARIS)
    await backfill(now, NOV_2, NOV_3)
    assert await backfill(now, NOV_1, NOV_1) == 0  # Older days need a rebuild.

    await backfill(now, NOV_1, NOV_3, rebuild=True)
    stored = recorder.points[SOLAR]
    assert len(stored) == 72
    assert stored[max(stored)]["sum"] == pytest.approx(72 * 1.2)


async def test_failed_rebuild_keeps_the_history(recorder: FakeRecorder) -> None:
    now = datetime(2026, 11, 4, 12, tzinfo=PARIS)
    await backfill(now, NOV_1, NOV_3)
    await backfill(now, NOV_1, NOV_1, missing=(NOV_1,), rebuild=True)
    assert len(recorder.points[SOLAR]) == 72


async def test_clocks_going_back_keep_the_total_of_the_day(recorder: FakeRecorder) -> None:
    day = date(2026, 10, 25)
    await backfill(datetime(2026, 11, 4, tzinfo=PARIS), day, day)
    stored = recorder.points[SOLAR]
    assert stored[max(stored)]["sum"] == pytest.approx(24 * 1.2)


async def test_half_hour_time_zone_loses_nothing_at_midnight(recorder: FakeRecorder) -> None:
    india = ZoneInfo("Asia/Kolkata")
    dt_util.set_default_time_zone(india)
    await backfill(datetime(2026, 11, 4, tzinfo=india), NOV_1, NOV_2)
    stored = recorder.points[SOLAR]
    assert stored[max(stored)]["sum"] == pytest.approx(48 * 1.2)


@pytest.mark.parametrize("bad_value", ["999.0", "nan", None, ""])
async def test_bad_value_is_ignored(recorder: FakeRecorder, bad_value: str | None) -> None:
    hourly: statistics.HourlyEnergy = statistics.defaultdict(lambda: statistics.defaultdict(float))
    times = [portal_time(datetime(2026, 11, 1, 10, minute, tzinfo=PARIS)) for minute in (0, 5, 10)]
    statistics._add_day(hourly, {"time": times, "producedEnergy": ["0.1", bad_value, "0.2"]}, NOV_1)
    assert list(hourly["DE2"].values()) == [pytest.approx(0.3)]


async def test_startup_west_of_utc_resumes_on_the_local_day(recorder: FakeRecorder) -> None:
    """At 21:00 in New York it is already the next day in UTC."""
    new_york = ZoneInfo("America/New_York")
    dt_util.set_default_time_zone(new_york)
    await backfill(datetime(2026, 11, 1, 21, tzinfo=new_york), NOV_1, NOV_1)

    now = datetime(2026, 11, 1, 23, tzinfo=new_york)
    portal = FakePortal(now)
    with at(now):
        await async_backfill_statistics(None, "entry123", "S", portal)
    assert portal.requested == [NOV_1]


@pytest.mark.parametrize(("activation_date", "days"), [(None, 7), (NOV_2, 2)])
async def test_first_startup_respects_the_activation_date(
    recorder: FakeRecorder, activation_date: date | None, days: int
) -> None:
    now = datetime(2026, 11, 3, 12, tzinfo=PARIS)
    portal = FakePortal(now)
    with at(now):
        await async_backfill_statistics(None, "entry123", "S", portal, activation_date)
    assert len(portal.requested) == days
    assert portal.requested[-1] == NOV_3


def test_metadata_sets_mean_type_and_unit_class_for_energy_sum_statistics():
    """Regression test for a real HA deprecation warning: omitting
    ``mean_type``/``unit_class`` from StatisticMetaData logs "doesn't
    specify mean_type... will stop working in 2026.11". We only ever report
    a cumulative sum (no mean/min/max), so mean_type must be
    StatisticMeanType.NONE, and unit_class must be "energy" to match
    kWh."""
    from homeassistant.components.recorder.models import StatisticMeanType

    from custom_components.apsystems_cloud_crawler.statistics import _metadata

    for de_key in DAILY_ENERGY_SENSORS:
        meta = _metadata("entry123", "My Station", de_key)
        assert meta["mean_type"] == StatisticMeanType.NONE
        assert meta["unit_class"] == "energy"
        assert meta["has_mean"] is False
        assert meta["has_sum"] is True


def test_statistic_id_is_always_valid_per_ha_rule():
    """Regression test for a real HA bug: config entry ids are ULIDs (see
    homeassistant.util.ulid), rendered in UPPERCASE Crockford base32 and
    sometimes starting with a digit. HA's external statistic_id validation
    (recorder.statistics.valid_statistic_id) only allows lowercase
    letters/digits/underscore (no leading/trailing/double underscore) after
    the domain colon, so a raw, un-sanitized entry_id with uppercase
    letters previously produced an invalid id and
    `async_add_external_statistics` raised
    `HomeAssistantError("Invalid statistic_id")` for every real-world
    install. Covers a realistic uppercase ULID-shaped entry_id (which can
    start with a digit) to prevent regression."""
    entry_ids = [
        "2c9f95c795926c87019594129f31635",  # digit-leading hex (also valid)
        "01M49GGB055ZF0QF0827N1PPE5",  # realistic uppercase ULID, digit-leading
        "01JABCXYZDEF0123456789ABCD",  # another uppercase ULID shape
    ]
    for entry_id in entry_ids:
        for de_key in DAILY_ENERGY_SENSORS:
            statistic_id = _statistic_id(entry_id, de_key)
            assert valid_statistic_id(statistic_id), (
                f"generated statistic_id {statistic_id!r} for entry_id "
                f"{entry_id!r} is invalid per HA's own validator"
            )
