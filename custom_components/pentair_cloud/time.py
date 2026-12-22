"""Support for Pentair times."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time

from homeassistant.components.time import TimeEntity, TimeEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import PentairConfigEntry
from .entity import PentairEntity
from .relay import RELAY_1, Relay, ScheduleEnd, report_blocker, schedule_time
from .schedule_control import async_set_schedule_time, to_local_time


def _utcnow() -> datetime:
    return dt_util.utcnow()


@dataclass(frozen=True, kw_only=True)
class PentairTimeEntityDescription(TimeEntityDescription):
    """Pentair time entity description."""

    relay: Relay
    end: ScheduleEnd


TIME_MAP: dict[str, tuple[PentairTimeEntityDescription, ...]] = {
    # IntelliConnect
    "PIF0": tuple(
        PentairTimeEntityDescription(
            key=f"relay{relay.number}_schedule_{end}",
            translation_key=f"relay_schedule_{end}",
            translation_placeholders={"number": str(relay.number)},
            relay=relay,
            end=end,
        )
        for relay in (RELAY_1,)
        for end in ("start", "stop")
    ),
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: PentairConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Pentair times using config entry."""
    coordinator = config_entry.runtime_data

    entities = [
        PentairRelayScheduleEntity(
            coordinator=device_coordinator,
            config_entry=config_entry,
            description=description,
            device_id=device_id,
        )
        for device_coordinator in coordinator.device_coordinators
        if isinstance(data := device_coordinator.get_device_data(), dict)
        and isinstance(device_id := data.get("deviceId"), str)
        and isinstance(device_type := data.get("deviceType"), str)
        and isinstance(fields := data.get("fields"), dict)
        for description in TIME_MAP.get(device_type, ())
        # Skip a relay the device doesn't report
        if description.relay.start in fields and description.relay.stop in fields
    ]

    if not entities:
        return

    async_add_entities(entities)


class PentairRelayScheduleEntity(PentairEntity, TimeEntity):
    """IntelliConnect relay schedule start or stop, in local time.

    Unavailable while the device's fields can't be trusted or the window can't
    be read. Home Assistant skips a service call for an unavailable entity
    without an error. See `schedule_control` for how the device's UTC times
    are converted, and `relay.schedule_invalid` for what is refused.
    """

    entity_description: PentairTimeEntityDescription

    @property
    def available(self) -> bool:
        """Return whether the device's fields can be trusted, as commands do."""
        now = _utcnow()
        return (
            super().available
            and report_blocker(self.get_device(), int(now.timestamp() * 1000)) is None
            and self.native_value is not None
        )

    @property
    def native_value(self) -> time | None:
        """Return the schedule's start or stop in local time."""
        if not isinstance(device := self.get_device(), dict):
            return None
        description = self.entity_description
        seconds = schedule_time(
            description.relay, description.end, device.get("fields")
        )
        return None if seconds is None else to_local_time(seconds, _utcnow())

    async def async_set_value(self, value: time) -> None:
        """Set the schedule's start or stop. Its reads update the state as it goes."""
        description = self.entity_description
        device = self.get_device()
        shown = (
            schedule_time(description.relay, description.end, device.get("fields"))
            if isinstance(device, dict)
            else None
        )
        await async_set_schedule_time(
            self.hass,
            self.coordinator,
            description.relay,
            description.end,
            value,
            shown_seconds=shown,
        )
