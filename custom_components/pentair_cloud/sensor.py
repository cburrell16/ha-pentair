"""Support for Pentair sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import logging
import math
from typing import Any, Final

from homeassistant.components.sensor import (
    DOMAIN as SENSOR_DOMAIN,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfMass,
    UnitOfTemperature,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PentairConfigEntry
from .clw1 import (
    CURRENT_FIELD,
    DEVICE_TYPE as INTELLIVIBE,
    TEMPERATURE_FIELD,
    ZONES,
    sensor_reading,
)
from .const import DOMAIN, SECRET_FIELDS
from .entity import PentairEntity
from .helpers import convert_timestamp, get_field_value
from .pump_run_control import (
    held_since,
    hold_interrupted,
    hold_kind,
    hold_until,
    pending_stop,
    run_state_signal,
)

_LOGGER = logging.getLogger(__name__)

# Not imported from the recorder, which may not be loaded
RECORDER_DOMAIN = "recorder"

UNIT_MAP = {"kg": UnitOfMass.KILOGRAMS}


@dataclass(frozen=True, kw_only=True)
class PentairSensorEntityDescription(SensorEntityDescription):
    """Pentair sensor entity description."""

    value_fn: Callable[[dict], Any]


# Fields whose meaning is known, by the name the device reports for them, as
# their codes differ between device types. Softeners report volumes in US
# gallons whatever units the Pentair account uses.
KNOWN_FIELDS: Final[dict[str, SensorEntityDescription]] = {
    description.key: description
    for description in (
        SensorEntityDescription(
            key="volume_left",
            translation_key="volume_left",
            device_class=SensorDeviceClass.VOLUME_STORAGE,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfVolume.GALLONS,
        ),
        SensorEntityDescription(
            key="day_volume_used",
            translation_key="day_volume_used",
            device_class=SensorDeviceClass.WATER,
            state_class=SensorStateClass.TOTAL_INCREASING,
            native_unit_of_measurement=UnitOfVolume.GALLONS,
        ),
        SensorEntityDescription(
            key="vol_used_4m_lastregen",
            translation_key="vol_used_4m_lastregen",
            device_class=SensorDeviceClass.WATER,
            state_class=SensorStateClass.TOTAL_INCREASING,
            native_unit_of_measurement=UnitOfVolume.GALLONS,
        ),
        SensorEntityDescription(
            key="curr_flow_rate",
            translation_key="curr_flow_rate",
            device_class=SensorDeviceClass.VOLUME_FLOW_RATE,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfVolumeFlowRate.GALLONS_PER_MINUTE,
        ),
        SensorEntityDescription(
            key="reserve_capacity",
            translation_key="reserve_capacity",
            device_class=SensorDeviceClass.VOLUME_STORAGE,
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfVolume.GALLONS,
        ),
        *(
            SensorEntityDescription(
                key=f"avg_water_use_{number}",
                translation_key="avg_water_use",
                translation_placeholders={"number": str(number)},
                device_class=SensorDeviceClass.VOLUME,
                entity_category=EntityCategory.DIAGNOSTIC,
                native_unit_of_measurement=UnitOfVolume.GALLONS,
            )
            for number in range(1, 8)
        ),
        SensorEntityDescription(
            key="no_of_regens",
            translation_key="no_of_regens",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL_INCREASING,
        ),
        SensorEntityDescription(
            key="regen_trigr_hour",
            translation_key="regen_trigr_hour",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    )
}


def _as_number(value: Any) -> float | int | None:
    """Return a reported value as a number, or None if it isn't one."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def _field_description(field: str, field_data: dict) -> PentairSensorEntityDescription:
    """Return the description of a sensor for a device field."""
    name = (field_data.get("name") or field).strip()
    if known := KNOWN_FIELDS.get(name.lower()):
        return PentairSensorEntityDescription(
            key=field,
            translation_key=known.translation_key,
            translation_placeholders=known.translation_placeholders,
            device_class=known.device_class,
            entity_category=known.entity_category,
            native_unit_of_measurement=known.native_unit_of_measurement,
            state_class=known.state_class,
            value_fn=lambda data: _as_number(get_field_value(field, data)),
        )
    unit = UNIT_MAP.get(field_data.get("unit"))
    return PentairSensorEntityDescription(
        key=field,
        name=name.capitalize(),
        entity_category=(
            None if field_data.get("category") == "data" else EntityCategory.DIAGNOSTIC
        ),
        native_unit_of_measurement=unit,
        state_class=SensorStateClass.MEASUREMENT if unit else None,
        translation_key=field,
        value_fn=lambda data: get_field_value(field, data),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: PentairConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Pentair sensors using config entry."""
    coordinator = config_entry.runtime_data
    await _async_remove_secret_entities(hass, config_entry)

    entities: list[PentairSensorEntity] = []
    for device_coordinator in coordinator.device_coordinators:
        if data := device_coordinator.get_device_data():
            entities.append(
                PentairSensorEntity(
                    coordinator=device_coordinator,
                    config_entry=config_entry,
                    description=PentairSensorEntityDescription(
                        key="last_report",
                        device_class=SensorDeviceClass.TIMESTAMP,
                        entity_category=EntityCategory.DIAGNOSTIC,
                        translation_key="last_report",
                        value_fn=lambda data: (
                            convert_timestamp(ts)
                            if (ts := data.get("delivered"))
                            else None
                        ),
                    ),
                    device_id=data["deviceId"],
                )
            )
            if data.get("deviceType") == INTELLIVIBE:
                # Zone fields are lights. Skip the generic field dump so
                # reserved rsv* values (including location) are not recorded
                # as sensors. Current and temperature are added explicitly.
                entities.extend(
                    PentairSensorEntity(
                        coordinator=device_coordinator,
                        config_entry=config_entry,
                        description=description,
                        device_id=data["deviceId"],
                    )
                    for description in _intellivibe_sensors()
                )
                continue
            for field, field_data in data.get("fields", {}).items():
                if field in SECRET_FIELDS:
                    continue
                if not isinstance(field_data, dict):
                    continue
                entities.append(
                    PentairSensorEntity(
                        coordinator=device_coordinator,
                        config_entry=config_entry,
                        description=_field_description(field, field_data),
                        device_id=data["deviceId"],
                    )
                )

    pump_holds = [
        PentairPumpHoldSensorEntity(
            coordinator=device_coordinator,
            config_entry=config_entry,
            description=SensorEntityDescription(
                key="pump_held_until",
                translation_key="pump_held_until",
                device_class=SensorDeviceClass.TIMESTAMP,
            ),
            device_id=data["deviceId"],
        )
        for device_coordinator in coordinator.device_coordinators
        if isinstance(data := device_coordinator.get_device_data(), dict)
        and data.get("deviceType") == "PIF0"
        and isinstance(data.get("deviceId"), str)
        and isinstance(data.get("fields"), dict)
        and all(key in data["fields"] for key in ("ifs1", "ifs2", "ifs4"))
    ]

    if not entities and not pump_holds:
        return

    async_add_entities([*entities, *pump_holds])


class PentairPumpHoldSensorEntity(PentairEntity, SensorEntity):
    """When Home Assistant enables the IntelliConnect pump it holds off.

    Unknown while no hold is set. Its ``held_since`` attribute says when the
    hold began, for an alert on a long one.
    """

    async def async_added_to_hass(self) -> None:
        """Write the state again whenever the remembered hold changes.

        A command changes the hold after its last refresh, and a poll sees a
        disable in the app after this entity has written: without this, the
        sensor would show the old hold until the next poll.
        """
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                run_state_signal(self._device_id),
                self.async_write_ha_state,
            )
        )

    @property
    def native_value(self) -> datetime | None:
        """Return when the held pump is enabled again."""
        if (until := hold_until(self.hass, self._device_id)) is None:
            return None
        return convert_timestamp(until)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return when the hold began, and what it is for."""
        since = held_since(self.hass, self._device_id)
        waiting = pending_stop(self.hass, self._device_id)
        return {
            "held_since": None
            if since is None
            else convert_timestamp(since).isoformat(),
            # pump_off: turned off in Home Assistant or the app; schedule: a
            # stop during a scheduled run, held until the windows close
            "hold": hold_kind(self.hass, self._device_id),
            # True: the hold followed a stop Home Assistant may have cut off
            # by stopping or restarting; held as turned off all the same
            "interrupted": hold_interrupted(self.hass, self._device_id),
            # A stop asked for with the heater on, waiting for its cool-down:
            # when it was asked for, and the earliest it is sent. Both None
            # when none waits; the earliest also until the wait has a start.
            "pending_stop_asked": None
            if waiting is None
            else convert_timestamp(waiting[0]).isoformat(),
            "pending_stop_earliest": None
            if waiting is None or waiting[1] is None
            else convert_timestamp(waiting[1]).isoformat(),
        }


def _intellivibe_sensors() -> tuple[PentairSensorEntityDescription, ...]:
    """Current draw and controller temperature for an IntelliVibe."""
    return (
        PentairSensorEntityDescription(
            key=CURRENT_FIELD,
            device_class=SensorDeviceClass.CURRENT,
            native_unit_of_measurement=UnitOfElectricCurrent.MILLIAMPERE,
            state_class=SensorStateClass.MEASUREMENT,
            translation_key="current_draw",
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=lambda data: sensor_reading(data, CURRENT_FIELD),
        ),
        PentairSensorEntityDescription(
            key=TEMPERATURE_FIELD,
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            translation_key="controller_temperature",
            value_fn=lambda data: sensor_reading(data, TEMPERATURE_FIELD),
        ),
    )


# Sensors an IntelliVibe still has: the last report and the CLW1 sensors, whose
# keys are the same fields earlier versions exposed as generic sensors.
_INTELLIVIBE_KEPT_SENSORS = {
    "last_report",
    *(description.key for description in _intellivibe_sensors()),
}


def _intellivibe_device_ids(
    hass: HomeAssistant, config_entry: PentairConfigEntry
) -> set[str]:
    """Return the IntelliVibe device ids known from data or earlier setups.

    A device that isn't listed this time is recognized by the zone lights an
    earlier setup of this version registered for it. Only IntelliVibe devices
    get zone lights.
    """
    device_ids = {
        device_coordinator.device_id
        for device_coordinator in config_entry.runtime_data.device_coordinators
        if (data := device_coordinator.get_device_data())
        and data.get("deviceType") == INTELLIVIBE
    }
    entity_registry = er.async_get(hass)
    for entry in er.async_entries_for_config_entry(
        entity_registry, config_entry.entry_id
    ):
        device_id, _, key = entry.unique_id.rpartition("-")
        if (
            entry.domain == "light"
            and entry.platform == DOMAIN
            and key in {f"zone_{zone}" for zone in ZONES}
        ):
            device_ids.add(device_id)
    return device_ids


def _is_removed_sensor(entry: er.RegistryEntry, intellivibe_ids: set[str]) -> bool:
    """Return True for a sensor earlier versions created that is obsolete."""
    if entry.domain != SENSOR_DOMAIN or entry.platform != DOMAIN:
        return False
    device_id, _, key = entry.unique_id.rpartition("-")
    if key in SECRET_FIELDS:
        return True
    # Earlier versions made a sensor for every IntelliVibe field, including
    # the reserved rsv* fields that hold the controller's location. The zones
    # are lights now, so those generic field sensors are removed.
    return device_id in intellivibe_ids and key not in _INTELLIVIBE_KEPT_SENSORS


async def _async_remove_secret_entities(
    hass: HomeAssistant, config_entry: PentairConfigEntry
) -> None:
    """Remove sensors created by earlier versions that are no longer used.

    This covers secret fields on any device and the generic field sensors of
    IntelliVibe devices. Checked against the registry rather than the device
    payload, so they are removed even if a device no longer reports the field.
    Their recorded history is purged too, as removing an entity doesn't remove
    its states.
    """
    entity_registry = er.async_get(hass)
    intellivibe_ids = _intellivibe_device_ids(hass, config_entry)
    removed = [
        entry.entity_id
        for entry in er.async_entries_for_config_entry(
            entity_registry, config_entry.entry_id
        )
        if _is_removed_sensor(entry, intellivibe_ids)
    ]
    if not removed:
        return

    # Purge the history first. The registry entries are only removed once the
    # purge is queued, so if the recorder isn't loaded or the purge fails, the
    # entries stay and the next setup tries again.
    if not hass.services.has_service(RECORDER_DOMAIN, "purge_entities"):
        _LOGGER.warning(
            "Keeping unused sensors from earlier versions, such as secret "
            "fields or old IntelliVibe field sensors, because the recorder "
            "isn't available to purge their history. Setup will try again: %s",
            ", ".join(removed),
        )
        return
    _LOGGER.info("Purging recorded history of unused sensors: %s", removed)
    try:
        # Blocking only waits for the recorder to queue the purge
        await hass.services.async_call(
            RECORDER_DOMAIN,
            "purge_entities",
            {ATTR_ENTITY_ID: removed},
            blocking=True,
        )
    except Exception:  # pylint: disable=broad-except
        _LOGGER.warning(
            "Couldn't purge the recorded history of unused sensors from "
            "earlier versions, such as secret fields or old IntelliVibe field "
            "sensors, so they are kept and setup will try again: %s",
            ", ".join(removed),
            exc_info=True,
        )
        return
    for entity_id in removed:
        entity_registry.async_remove(entity_id)


class PentairSensorEntity(PentairEntity, SensorEntity):
    """Pentair sensor entity."""

    entity_description: PentairSensorEntityDescription

    @property
    def native_value(self) -> str | float | datetime | None:
        """Return the value reported by the sensor."""
        if isinstance(device_data := self.get_device(), dict):
            return self.entity_description.value_fn(device_data)
        return None
