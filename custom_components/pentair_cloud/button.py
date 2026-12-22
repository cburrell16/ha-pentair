"""Support for Pentair buttons."""

from __future__ import annotations

import time

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PentairConfigEntry
from .const import DOMAIN
from .entity import PentairEntity
from .pump_run_control import async_resume_schedule, async_set_manual_speed
from .relay import report_blocker


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: PentairConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Pentair buttons using config entry."""
    coordinator = config_entry.runtime_data
    entities = [
        entity_class(
            coordinator=device_coordinator,
            config_entry=config_entry,
            description=ButtonEntityDescription(key=key, translation_key=key),
            device_id=data["deviceId"],
        )
        for device_coordinator in coordinator.device_coordinators
        if isinstance(data := device_coordinator.get_device_data(), dict)
        and data.get("deviceType") == "PIF0"
        and isinstance(data.get("deviceId"), str)
        and isinstance(data.get("fields"), dict)
        and all(key in data["fields"] for key in ("ifs1", "ifs2", "ifs4"))
        for key, entity_class in (
            ("resume_schedule", PentairResumeScheduleEntity),
            ("set_pump_speed", PentairSetSpeedEntity),
        )
    ]
    if entities:
        async_add_entities(entities)


class PentairResumeScheduleEntity(PentairEntity, ButtonEntity):
    """Return the IntelliConnect pump to its schedules.

    Stops whatever the pump runs and enables it at once, ending any hold.
    Program speeds are left as they are. A resume that would stop the pump
    is refused while the heater is on or its cool-down runs.
    """

    @property
    def available(self) -> bool:
        """Return whether the device's fields can be trusted, as commands do."""
        return (
            super().available
            and report_blocker(self.get_device(), int(time.time() * 1000)) is None
        )

    async def async_press(self) -> None:
        """Resume the schedule."""
        await async_resume_schedule(self.hass, self.coordinator)


class PentairSetSpeedEntity(PentairResumeScheduleEntity):
    """Run the IntelliConnect pump at the pump speed target.

    Writes the target as the manual program's speed and starts that program,
    overriding any schedule. Resume schedule ends the run. See
    `async_set_manual_speed` for what is refused.
    """

    async def async_press(self) -> None:
        """Run the pump at the target speed."""
        target = self.hass.states.get(
            er.async_get(self.hass).async_get_entity_id(
                "number", DOMAIN, f"{self._device_id}-speed_target"
            )
            or ""
        )
        if target is None or target.state in ("unknown", "unavailable"):
            raise ServiceValidationError(
                "Unable to set the pump's speed: the pump speed target has no "
                "value, nothing sent"
            )
        await async_set_manual_speed(self.hass, self.coordinator, float(target.state))
