"""Never-resetting totals for the four counters that lack one.

The portal reports a lifetime total for solar production and consumption only.
For battery charge/discharge and grid import/export this module builds one, by
adding up what the daily counter gains between polls.

Edge cases:
* First reading ever: a starting point only, nothing is added.
* New day: hold_drop.py decides when a drop is real. The counter's full value
  is then added, because all of it was used since the reset.
* Drop of less than 10%: a correction by the portal, nothing is added. Home
  Assistant uses the same limit to recognise a reset.
* Home Assistant restart: the total and the last reading are restored, so
  energy used in the meantime is added at the next poll.
* Home Assistant stopped over midnight: if the new day's counter is already
  above the last reading, only the difference is added, which is too little.
  The portal's date cannot be used to correct this: it can change before the
  counter resets, and the whole previous day would then be counted twice.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import homeassistant.util.dt as dt_util
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    LIFETIME_ENERGY_SENSORS,
    MANUFACTURER,
    MODEL,
    RESET_RATIO,
)
from .coordinator import ApsystemsCloudCrawlerCoordinator
from .hold_drop import HeldCounter, hold_drop


@dataclass(frozen=True, slots=True)
class LifetimeTotal:
    """The running total and the daily counter it was last updated from."""

    energy: float = 0.0
    counter: HeldCounter = field(default_factory=HeldCounter)


def add_reading(total: LifetimeTotal, reading: float | None, now: datetime) -> LifetimeTotal:
    """Return the total after one new reading of the daily counter."""
    counter = hold_drop(total.counter, reading, now)
    old, new = total.counter.value, counter.value

    if old is None or new is None:
        gained = 0.0
    elif new < RESET_RATIO * old:
        gained = new
    else:
        gained = max(new - old, 0.0)

    return LifetimeTotal(total.energy + gained, counter)


class ApsystemsLifetimeEnergySensor(
    CoordinatorEntity[ApsystemsCloudCrawlerCoordinator], RestoreEntity, SensorEntity
):
    """A synthesized, never-resetting lifetime total for one daily energy counter."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(
        self,
        coordinator: ApsystemsCloudCrawlerCoordinator,
        entry: ConfigEntry,
        meta: dict[str, str],
    ) -> None:
        super().__init__(coordinator)
        self._source_key = meta["source"]
        self._attr_name = meta["name"]
        self._attr_translation_key = meta["key"]
        self._attr_unique_id = f"{entry.entry_id}_{meta['key']}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer=MANUFACTURER,
            model=MODEL,
        )
        self._total = LifetimeTotal()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (restored := await self.async_get_last_extra_data()) is not None:
            saved = restored.as_dict()
            self._total = LifetimeTotal(saved["accumulated"], HeldCounter(saved["last_raw"]))
        self._add_reading()

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Saved by Home Assistant and given back after a restart."""
        return RestoredExtraData(
            {"accumulated": self._total.energy, "last_raw": self._total.counter.value}
        )

    @property
    def native_value(self) -> float:
        return self._total.energy

    def _add_reading(self) -> None:
        reading: float | None = getattr(self.coordinator.data, self._source_key)
        self._total = add_reading(self._total, reading, dt_util.utcnow())

    @callback
    def _handle_coordinator_update(self) -> None:
        self._add_reading()
        super()._handle_coordinator_update()


def create_lifetime_energy_sensors(
    coordinator: ApsystemsCloudCrawlerCoordinator, entry: ConfigEntry
) -> list[ApsystemsLifetimeEnergySensor]:
    """Build one lifetime sensor per entry in LIFETIME_ENERGY_SENSORS."""
    return [
        ApsystemsLifetimeEnergySensor(coordinator, entry, meta)
        for meta in LIFETIME_ENERGY_SENSORS.values()
    ]
