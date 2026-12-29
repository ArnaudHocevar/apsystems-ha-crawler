"""Sensor platform for the APSystems Cloud Crawler integration."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import homeassistant.util.dt as dt_util
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_ENABLE_GENERATOR_SENSORS, DAILY_ENERGY_SENSORS, DOMAIN, MANUFACTURER, MODEL
from .coordinator import ApsystemsCloudCrawlerCoordinator
from .hold_drop import HeldCounter, hold_drop
from .lifetime_energy import create_lifetime_energy_sensors
from .models import CloudCrawlerData

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class ApsystemsCloudCrawlerSensorDescription(SensorEntityDescription):
    """Describes an APSystems Cloud Crawler sensor entity."""

    value_fn: Callable[[CloudCrawlerData], StateType | datetime] = lambda data: None
    extra_attrs_fn: Callable[[CloudCrawlerData], dict[str, Any]] | None = None


def _storage_status_attrs(data: CloudCrawlerData) -> dict[str, Any]:
    attrs: dict[str, Any] = {}
    if data.abd:
        # Only ever expose the first battery pack entry for now; multi-pack
        # accounts are not supported in v1 (see models.py parse_control_info).
        attrs["abd"] = data.abd
    return attrs


SENSOR_DESCRIPTIONS: tuple[ApsystemsCloudCrawlerSensorDescription, ...] = (
    ApsystemsCloudCrawlerSensorDescription(
        key="grid_power",
        translation_key="grid_power",
        name="Grid Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.grid_power,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="load_power",
        translation_key="load_power",
        name="Load Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.load_power,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="pv_power",
        translation_key="pv_power",
        name="Solar Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.pv_power,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="storage_bat_power",
        translation_key="storage_bat_power",
        name="Battery Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.storage_bat_power,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="storage_soc",
        translation_key="storage_soc",
        name="Battery State of Charge",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.storage_soc,
        extra_attrs_fn=_storage_status_attrs,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="storage_status",
        translation_key="storage_status",
        name="Battery Status Code",
        # Raw numeric status code from the portal. The meaning of individual
        # codes (0/1/2/...) is not yet confirmed - TODO: map these to
        # human-readable states (e.g. idle/charging/discharging) once
        # confirmed against more observations. For now we just pass the
        # integer through.
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.storage_status,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="storage_capacity",
        translation_key="storage_capacity",
        name="Battery Capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.storage_capacity,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="last_report_time",
        translation_key="last_report_time",
        name="Last Report Time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.last_report_time,
    ),
    # Lifetime counters from getDashboardSummaryInfoAjax - genuine monotonic
    # server-side totals, complementary to the DE2/DE3 daily counters below.
    ApsystemsCloudCrawlerSensorDescription(
        key="pv_lifetime_energy",
        translation_key="pv_lifetime_energy",
        name="Solar Production Lifetime",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: data.pv_lifetime_energy,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="consume_lifetime_energy",
        translation_key="consume_lifetime_energy",
        name="Consumption Lifetime",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda data: data.consume_lifetime_energy,
    ),
    # Battery/grid strategy settings (slow-polled, see coordinator.py).
    # Field semantics are best-effort reverse-engineered guesses - see
    # models.parse_strategy for details and caveats.
    ApsystemsCloudCrawlerSensorDescription(
        key="strategy_mode",
        translation_key="strategy_mode",
        name="Battery Strategy Mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.strategy_mode,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="backup_reserve_soc",
        translation_key="backup_reserve_soc",
        name="Backup Reserve SOC",
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.backup_reserve_soc,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="peak_shaving_threshold",
        translation_key="peak_shaving_threshold",
        name="Peak Shaving Threshold",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.peak_shaving_threshold,
    ),
)

# Generator sensors - only set up when the enable_generator_sensors option is
# on (see coordinator.py / config_flow.py). Field semantics are best-effort
# reverse-engineered guesses, not confirmed APsystems documentation; fields
# too ambiguous to expose as dedicated entities remain available via
# raw_generator_realtime as an attribute on the status sensor.
GENERATOR_SENSOR_DESCRIPTIONS: tuple[ApsystemsCloudCrawlerSensorDescription, ...] = (
    ApsystemsCloudCrawlerSensorDescription(
        key="generator_power",
        translation_key="generator_power",
        name="Generator Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.generator_power,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="generator_voltage",
        translation_key="generator_voltage",
        name="Generator Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.generator_voltage,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="generator_frequency",
        translation_key="generator_frequency",
        name="Generator Frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.generator_frequency,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="generator_temperature",
        translation_key="generator_temperature",
        name="Generator Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.generator_temperature,
    ),
    ApsystemsCloudCrawlerSensorDescription(
        key="generator_status",
        translation_key="generator_status",
        name="Generator Status Code",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.generator_status,
        extra_attrs_fn=lambda data: dict(data.raw_generator_realtime),
    ),
)

# The six daily-resetting energy counters (DE0-DE5). HA's recorder handles
# the midnight reset of a total_increasing sensor; ApsystemsDailyEnergySensor
# makes sure it only sees one reset per day. The integration does NOT add these to the Energy
# dashboard automatically - the user picks which entities to use there
# themselves. See statistics.py for the separate, integration-owned
# external-statistics backfill that complements (but never replaces or
# overwrites) these entities' own sensor-backed statistics.
DAILY_ENERGY_DESCRIPTIONS: tuple[ApsystemsCloudCrawlerSensorDescription, ...] = tuple(
    ApsystemsCloudCrawlerSensorDescription(
        key=meta["key"],
        translation_key=meta["key"],
        name=meta["name"],
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    )
    for meta in DAILY_ENERGY_SENSORS.values()
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up APSystems Cloud Crawler sensors from a config entry."""
    coordinator: ApsystemsCloudCrawlerCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    descriptions = list(SENSOR_DESCRIPTIONS)
    if entry.options.get(CONF_ENABLE_GENERATOR_SENSORS, False):
        descriptions.extend(GENERATOR_SENSOR_DESCRIPTIONS)

    entities: list[SensorEntity] = [
        ApsystemsCloudCrawlerSensor(coordinator, entry, description) for description in descriptions
    ]
    entities.extend(
        ApsystemsDailyEnergySensor(coordinator, entry, description)
        for description in DAILY_ENERGY_DESCRIPTIONS
    )
    entities.extend(create_lifetime_energy_sensors(coordinator, entry))
    async_add_entities(entities)


class ApsystemsCloudCrawlerSensor(
    CoordinatorEntity[ApsystemsCloudCrawlerCoordinator], SensorEntity
):
    """Representation of a single APSystems Cloud Crawler sensor."""

    entity_description: ApsystemsCloudCrawlerSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ApsystemsCloudCrawlerCoordinator,
        entry: ConfigEntry,
        description: ApsystemsCloudCrawlerSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer=MANUFACTURER,
            model=MODEL,
        )

    @property
    def native_value(self) -> StateType | datetime:
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.coordinator.data is None or self.entity_description.extra_attrs_fn is None:
            return None
        return self.entity_description.extra_attrs_fn(self.coordinator.data)


class ApsystemsDailyEnergySensor(ApsystemsCloudCrawlerSensor, RestoreSensor):
    """A daily energy counter that ignores short-lived drops (see hold_drop.py)."""

    _counter = HeldCounter()

    async def async_added_to_hass(self) -> None:
        """Restore the last value, in case of a restart during a false reset."""
        await super().async_added_to_hass()
        restored = await self.async_get_last_sensor_data()
        if restored is not None and isinstance(restored.native_value, int | float):
            self._counter = HeldCounter(restored.native_value)
        self._read_counter()

    @property
    def native_value(self) -> float | None:
        return self._counter.value

    def _read_counter(self) -> None:
        reading: float | None = getattr(self.coordinator.data, self.entity_description.key)
        self._counter = hold_drop(self._counter, reading, dt_util.utcnow())

    @callback
    def _handle_coordinator_update(self) -> None:
        self._read_counter()
        super()._handle_coordinator_update()
