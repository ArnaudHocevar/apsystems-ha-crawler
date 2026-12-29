"""Hourly history of the six daily energy counters, read from the portal.

The history is stored as external statistics, named "... (History)" in the
Energy dashboard. They are separate from the sensors' own statistics, which an
integration cannot write to. Only statistics named by ``_statistic_id`` are
ever written or deleted here.

Every statistic is a running total, so its hours must be written in order.
Two operations are therefore enough:
* append: add the hours after the last one stored. Runs at every startup, and
  from the backfill service.
* rebuild: delete everything and write it again (backfill service only).

Edge cases:
* The portal's timestamps are not UTC, see ``_hour_start``.
* The latest hour is left out until it is complete. It could not be corrected
  later without rewriting everything after it.
* A day without data is skipped. The total simply continues the day after.
* An error during the download writes and deletes nothing.
* Clocks going back: two hours share the same local time, so their energy is
  stored in the first one. The total of the day is right.
* Time zones with a half-hour offset: midnight falls inside a UTC hour, so
  two days share that hour. Days are added up before anything is written.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any

import homeassistant.util.dt as dt_util
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)
from homeassistant.core import HomeAssistant

from .api import ApsystemsCloudCrawlerClient
from .const import (
    BACKFILL_COMPLETE_AFTER,
    BACKFILL_MAX_DAYS,
    DAILY_ENERGY_BATCH_FIELDS,
    DAILY_ENERGY_SENSORS,
    DOMAIN,
    MAX_PLAUSIBLE_INTERVAL_KWH,
)

_LOGGER = logging.getLogger(__name__)

# Energy in kWh by counter (DE0-DE5), then by start of the hour in UTC.
type HourlyEnergy = defaultdict[str, defaultdict[datetime, float]]

_PORTAL_TIME_ZONE = timezone(timedelta(hours=8))

# HA's external statistic_id validation only allows lowercase
# letters/digits/underscore after the domain colon.
_INVALID_STATISTIC_ID_CHARS = re.compile(r"[^a-z0-9_]+")
_REPEATED_UNDERSCORES = re.compile(r"_+")


def _sanitize_entry_id(entry_id: str) -> str:
    """Make a config entry_id safe to embed in an external statistic_id.

    Entry ids are ULIDs and may contain uppercase letters (invalid here) or
    start with a digit (actually fine per HA's regex, but we don't rely on
    that). Lowercase it and replace any disallowed character with an
    underscore, collapsing repeats and trimming leading/trailing
    underscores so the result can never produce an invalid "__" sequence or
    a leading/trailing underscore once combined with the surrounding
    "entry_"/"_<suffix>" parts.
    """
    sanitized = _INVALID_STATISTIC_ID_CHARS.sub("_", entry_id.lower())
    sanitized = _REPEATED_UNDERSCORES.sub("_", sanitized).strip("_")
    return sanitized


def _statistic_id(entry_id: str, de_key: str) -> str:
    suffix = DAILY_ENERGY_SENSORS[de_key]["key"]
    return f"{DOMAIN}:entry_{_sanitize_entry_id(entry_id)}_{suffix}"


def _metadata(entry_id: str, title: str, de_key: str) -> StatisticMetaData:
    meta = DAILY_ENERGY_SENSORS[de_key]
    return StatisticMetaData(
        has_mean=False,
        # We only ever report a cumulative `sum` (no mean/min/max), so
        # mean_type is NONE. HA logs a deprecation warning ("doesn't specify
        # mean_type... will stop working in 2026.11") if this is omitted.
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        # "(History)" suffix is deliberate: this statistic_id is a distinct
        # entry from the native `sensor.xxx` entity of the same metric in
        # HA's Energy-dashboard source picker (both are valid, selectable,
        # unit_class=energy "sum" statistics - the picker has no way to
        # know they're related). Without a visibly different name the two
        # are easy to confuse; a user who adds the *sensor* as their Energy
        # source will see no backfilled history (HA's public recorder API
        # has no way for a custom integration to write external history
        # into an entity's own statistic_id - only this separate,
        # explicitly-namespaced one). See README's "Energy dashboard"
        # section for which one to pick and why.
        name=f"{title} {meta['name']} (History)",
        source=DOMAIN,
        statistic_id=_statistic_id(entry_id, de_key),
        unit_of_measurement="kWh",
        # Same deprecation class as mean_type (unit_class is also checked by
        # HA's `report_usage` and will become required in 2026.11); "energy"
        # matches UnitOfEnergy.KILO_WATT_HOUR's unit class.
        unit_class="energy",
    )


async def _async_last_point(
    hass: HomeAssistant, statistic_id: str
) -> tuple[datetime, float] | None:
    """Return the end time and the running total of the last stored hour."""
    result = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum"}
    )
    if not (rows := result.get(statistic_id)):
        return None
    return datetime.fromtimestamp(rows[0]["end"], tz=UTC), rows[0]["sum"] or 0.0


def _hour_start(ts_millis: float, day: date) -> datetime:
    """Return the UTC hour that a portal timestamp of ``day`` belongs to.

    The portal takes the plant's local time and encodes it as if it were UTC+8.
    Noon in Paris arrives as 04:00 UTC. Reading it in UTC+8 gives the local
    time back. The plant is assumed to be in Home Assistant's time zone.

    Raises ValueError if the result is not within ``day``: the portal then uses
    another encoding, and storing the data would put it at the wrong hours.
    """
    local = datetime.fromtimestamp(ts_millis / 1000, tz=_PORTAL_TIME_ZONE).replace(tzinfo=None)
    midnight = datetime.combine(day, time())
    next_midnight = midnight + timedelta(days=1)
    if not midnight <= local <= next_midnight:
        raise ValueError(f"portal time {local} is not within {day}")
    if local == next_midnight:  # End of the last interval, still part of this day.
        local -= timedelta(minutes=1)

    utc = local.replace(tzinfo=dt_util.get_default_time_zone()).astimezone(UTC)
    return utc.replace(minute=0, second=0, microsecond=0)


def _add_day(hourly: HourlyEnergy, batch: dict[str, Any], day: date) -> None:
    """Add one day of 5-minute portal values to the hourly energy."""
    hours = [_hour_start(ts_millis, day) for ts_millis in batch["time"]]
    for de_key, fields in DAILY_ENERGY_BATCH_FIELDS.items():
        values = batch.get(fields["series"]) or []
        if len(values) != len(hours):
            _LOGGER.warning("Skipping %s on %s: incomplete portal data", de_key, day)
            continue
        for hour, value in zip(hours, values, strict=True):
            try:
                energy = float(value)
            except (TypeError, ValueError):
                continue
            # Written this way round so that NaN is refused too.
            if not abs(energy) <= MAX_PLAUSIBLE_INTERVAL_KWH:
                _LOGGER.warning("Ignoring implausible %s value %s at %s", de_key, value, hour)
                continue
            hourly[de_key][hour] += energy


async def async_backfill_date_range(
    hass: HomeAssistant,
    entry_id: str,
    title: str,
    client: ApsystemsCloudCrawlerClient,
    start_date: date,
    end_date: date,
    *,
    pace_seconds: float = 0,
    rebuild: bool = False,
) -> int:
    """Store the history from ``start_date`` to ``end_date``, both included.

    Hours that are already stored are skipped, unless ``rebuild`` is set: all
    stored history is then deleted first, also from before ``start_date``.

    Returns the number of hourly values written, for all counters together.
    """
    hourly: HourlyEnergy = defaultdict(lambda: defaultdict(float))
    for offset in range((end_date - start_date).days + 1):
        if offset:
            await asyncio.sleep(pace_seconds)  # Do not flood the portal.
        day = start_date + timedelta(days=offset)
        batch = await client.async_get_power_on_current_day_batch(f"{day:%Y%m%d}")
        if batch and batch.get("time"):
            _add_day(hourly, batch, day)
        else:
            _LOGGER.warning("The portal has no data for %s, skipping this day", day)

    if not hourly:
        return 0
    if rebuild:
        get_instance(hass).async_clear_statistics(
            [_statistic_id(entry_id, de_key) for de_key in DAILY_ENERGY_SENSORS]
        )

    written = 0
    newest_complete_hour = dt_util.utcnow() - BACKFILL_COMPLETE_AFTER
    for de_key, energy_by_hour in hourly.items():
        last = None if rebuild else await _async_last_point(hass, _statistic_id(entry_id, de_key))
        stored_until, total = last or (None, 0.0)
        points: list[StatisticData] = []
        for hour, energy in sorted(energy_by_hour.items()):
            if hour > newest_complete_hour or (stored_until and hour < stored_until):
                continue
            total += energy
            points.append(StatisticData(start=hour, state=energy, sum=total))
        if points:
            async_add_external_statistics(hass, _metadata(entry_id, title, de_key), points)
            written += len(points)
    return written


async def async_backfill_statistics(
    hass: HomeAssistant,
    entry_id: str,
    title: str,
    client: ApsystemsCloudCrawlerClient,
    activation_date: date | None = None,
) -> None:
    """Append what is missing since the last stored hour. Runs at every startup.

    Goes back BACKFILL_MAX_DAYS at most, and never before ``activation_date``.
    """
    today = dt_util.now().date()
    start_date = today - timedelta(days=BACKFILL_MAX_DAYS - 1)
    if activation_date is not None:
        start_date = max(start_date, activation_date)

    last_points = [
        await _async_last_point(hass, _statistic_id(entry_id, de_key))
        for de_key in DAILY_ENERGY_SENSORS
    ]
    stored_until = [point[0] for point in last_points if point is not None]
    if len(stored_until) == len(last_points):  # Otherwise a counter has no history yet.
        start_date = max(start_date, dt_util.as_local(min(stored_until)).date())

    written = await async_backfill_date_range(hass, entry_id, title, client, start_date, today)
    _LOGGER.debug("Startup backfill wrote %d hourly values", written)
