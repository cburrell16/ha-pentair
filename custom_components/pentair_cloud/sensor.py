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
    UnitOfMass,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PentairConfigEntry
from .const import DOMAIN, SECRET_FIELDS
from .entity import PentairEntity
from .helpers import convert_timestamp, get_field_value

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

    if not entities:
        return

    async_add_entities(entities)


async def _async_remove_secret_entities(
    hass: HomeAssistant, config_entry: PentairConfigEntry
) -> None:
    """Remove sensors created for secret fields by earlier versions.

    Checked against the registry rather than the device payload, so they are
    removed even if a device no longer reports the field. Their recorded
    history is purged too, as removing an entity doesn't remove its states.
    """
    entity_registry = er.async_get(hass)
    removed = [
        entry.entity_id
        for entry in er.async_entries_for_config_entry(
            entity_registry, config_entry.entry_id
        )
        if entry.domain == SENSOR_DOMAIN
        and entry.platform == DOMAIN
        and entry.unique_id.rpartition("-")[2] in SECRET_FIELDS
    ]
    for entity_id in removed:
        entity_registry.async_remove(entity_id)

    if not removed:
        return
    if hass.services.has_service(RECORDER_DOMAIN, "purge_entities"):
        _LOGGER.info("Purging recorded history of removed sensors: %s", removed)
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
                "Couldn't purge the recorded history of removed sensors that "
                "exposed a security key or password. Purge them with the "
                "recorder.purge_entities action: %s",
                ", ".join(removed),
                exc_info=True,
            )
    else:
        # The registry entries are gone, so a later setup can't retry this
        _LOGGER.warning(
            "Removed sensors that exposed a security key or password, but the "
            "recorder isn't available to purge their history. If they were "
            "recorded, purge them with the recorder.purge_entities action: %s",
            ", ".join(removed),
        )


class PentairSensorEntity(PentairEntity, SensorEntity):
    """Pentair sensor entity."""

    entity_description: PentairSensorEntityDescription

    @property
    def native_value(self) -> str | float | datetime | None:
        """Return the value reported by the sensor."""
        if isinstance(device_data := self.get_device(), dict):
            return self.entity_description.value_fn(device_data)
        return None
