"""The APSystems Cloud Crawler integration."""
from __future__ import annotations

import logging
from datetime import date, timedelta

import homeassistant.util.dt as dt_util
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import ApsystemsCloudCrawlerClient, ApsystemsCloudCrawlerError
from .const import (
    CONF_ACTIVATION_DATE,
    CONF_BASE_URL,
    CONF_SCAN_INTERVAL,
    DEFAULT_BASE_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MANUAL_BACKFILL_MAX_DAYS,
    MANUAL_BACKFILL_PACE_SECONDS,
    MIN_SCAN_INTERVAL,
)
from .coordinator import ApsystemsCloudCrawlerCoordinator
from .statistics import async_backfill_date_range, async_backfill_statistics

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]

SERVICE_BACKFILL = "backfill"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_START_DATE = "start_date"
ATTR_END_DATE = "end_date"
ATTR_REBUILD = "rebuild"

BACKFILL_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): selector.ConfigEntrySelector(
            selector.ConfigEntrySelectorConfig(integration=DOMAIN)
        ),
        vol.Required(ATTR_START_DATE): cv.date,
        vol.Optional(ATTR_END_DATE): cv.date,
        vol.Optional(ATTR_REBUILD, default=False): cv.boolean,
    }
)


def _activation_date(entry: ConfigEntry) -> date | None:
    """Return the first day the portal can have data for, or None if not set."""
    value: str | None = entry.options.get(CONF_ACTIVATION_DATE)
    return date.fromisoformat(value) if value else None


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up APSystems Cloud Crawler from a config entry."""
    username = entry.data[CONF_USERNAME]
    password = entry.data[CONF_PASSWORD]
    base_url = entry.data.get(CONF_BASE_URL, DEFAULT_BASE_URL)

    # Each config entry gets its own dedicated aiohttp session (still backed
    # by HA's aiohttp connector infrastructure via async_create_clientsession,
    # fully async - no `requests`), rather than reusing HA's single shared
    # client session. The EMA portal authenticates purely via cookies, and a
    # shared session's cookie jar would be a single global jar: with two EMA
    # accounts configured, their session cookies would collide and
    # continuously log each other out. A dedicated session per entry avoids
    # that while still being a proper async aiohttp client.
    session = async_create_clientsession(hass)
    client = ApsystemsCloudCrawlerClient(session, username, password, base_url=base_url)

    scan_interval = entry.options.get(
        CONF_SCAN_INTERVAL, entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    )
    scan_interval = max(scan_interval, MIN_SCAN_INTERVAL)

    coordinator = ApsystemsCloudCrawlerCoordinator(
        hass, entry, client, update_interval=timedelta(seconds=scan_interval)
    )

    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryAuthFailed:
        await session.close()
        raise
    except Exception:
        await session.close()
        raise

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "session": session,
        "client": client,
    }

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Backfill external statistics for the daily energy counters. This is a
    # nice-to-have: failures here must never block setup or affect the
    # primary sensors, so they are caught and logged rather than raised.
    try:
        await async_backfill_statistics(
            hass, entry.entry_id, entry.title, client, _activation_date(entry)
        )
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception(
            "APSystems Cloud Crawler statistics backfill failed, continuing without it"
        )

    _async_register_backfill_service(hass)

    return True


def _async_register_backfill_service(hass: HomeAssistant) -> None:
    """Register the apsystems_cloud_crawler.backfill service (once, shared
    across all config entries)."""
    if hass.services.has_service(DOMAIN, SERVICE_BACKFILL):
        return

    async def _async_handle_backfill(call: ServiceCall) -> None:
        """Handle a user-invoked apsystems_cloud_crawler.backfill service call."""
        entry_id = call.data[ATTR_CONFIG_ENTRY_ID]
        entry = hass.config_entries.async_get_entry(entry_id)
        entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
        if entry is None or entry_data is None:
            raise HomeAssistantError(
                f"Unknown or not-loaded APSystems Cloud Crawler config entry: {entry_id}"
            )

        rebuild: bool = call.data[ATTR_REBUILD]
        today = dt_util.now().date()
        start_date: date = call.data[ATTR_START_DATE]
        # A rebuild deletes all history, so it always runs up to today.
        end_date: date = today if rebuild else call.data.get(ATTR_END_DATE, today)

        activation_date = _activation_date(entry)
        if activation_date is not None:
            start_date = max(start_date, activation_date)
        if end_date < start_date:
            raise HomeAssistantError(f"There are no days from {start_date} to {end_date}")

        days = (end_date - start_date).days + 1
        if activation_date is None and days > MANUAL_BACKFILL_MAX_DAYS:
            raise HomeAssistantError(
                f"{days} days is more than the limit of {MANUAL_BACKFILL_MAX_DAYS}. "
                "Set the plant activation date in the integration's options to lift it."
            )

        _LOGGER.info("Backfilling %s to %s for %s", start_date, end_date, entry.title)
        try:
            written = await async_backfill_date_range(
                hass,
                entry.entry_id,
                entry.title,
                entry_data["client"],
                start_date,
                end_date,
                pace_seconds=MANUAL_BACKFILL_PACE_SECONDS,
                rebuild=rebuild,
            )
        except (ApsystemsCloudCrawlerError, ValueError) as err:
            raise HomeAssistantError(f"Backfill failed, nothing was changed: {err}") from err
        if not written:
            raise HomeAssistantError(
                "Nothing was written: these days are already stored, or the portal has no data for "
                "them. To add days before the stored history, use the rebuild option."
            )
        _LOGGER.info("Backfill for %s wrote %d hourly values", entry.title, written)

    hass.services.async_register(
        DOMAIN, SERVICE_BACKFILL, _async_handle_backfill, schema=BACKFILL_SERVICE_SCHEMA
    )


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update (e.g. scan_interval change) by reloading the entry."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id)
        await data["session"].close()
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, SERVICE_BACKFILL)
    return unload_ok
