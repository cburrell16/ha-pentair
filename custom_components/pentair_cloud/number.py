"""Support for Pentair numbers."""

from __future__ import annotations

from dataclasses import dataclass
import time

from homeassistant.components.number import (
    NumberEntity,
    NumberEntityDescription,
    NumberExtraStoredData,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import REVOLUTIONS_PER_MINUTE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PentairConfigEntry
from .entity import PentairEntity, StaleRefreshEntity
from .pump import MAX_RPM, MIN_RPM, PUMP_PROGRAMS, PumpProgram, requested_rpm, speed
from .pump_control import async_set_program_speed
from .pump_run import manual_program
from .pump_run_control import speed_write_blocker
from .relay import report_blocker


@dataclass(frozen=True, kw_only=True)
class PentairNumberEntityDescription(NumberEntityDescription):
    """Pentair number entity description."""

    program: PumpProgram


NUMBER_MAP: dict[str, tuple[PentairNumberEntityDescription, ...]] = {
    # IntelliConnect
    "PIF0": tuple(
        PentairNumberEntityDescription(
            key=f"program{program.number}_speed",
            translation_key="program_speed",
            translation_placeholders={"number": str(program.number)},
            native_min_value=MIN_RPM,
            native_max_value=MAX_RPM,
            native_step=1,
            native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
            mode=NumberMode.BOX,
            program=program,
        )
        for program in PUMP_PROGRAMS
    ),
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: PentairConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Pentair numbers using config entry."""
    coordinator = config_entry.runtime_data

    entities = [
        PentairProgramSpeedEntity(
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
        for description in NUMBER_MAP.get(device_type, ())
        # Skip a program the device doesn't report
        if description.program.speed in fields
        and description.program.set_type in fields
    ]

    targets = [
        PentairSpeedTargetEntity(
            coordinator=device_coordinator,
            config_entry=config_entry,
            description=NumberEntityDescription(
                key="speed_target",
                translation_key="speed_target",
                native_min_value=MIN_RPM,
                native_max_value=MAX_RPM,
                native_step=5,
                native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
                mode=NumberMode.SLIDER,
            ),
            device_id=device_id,
        )
        for device_coordinator in coordinator.device_coordinators
        if isinstance(data := device_coordinator.get_device_data(), dict)
        and isinstance(device_id := data.get("deviceId"), str)
        and data.get("deviceType") == "PIF0"
        and isinstance(fields := data.get("fields"), dict)
        and all(key in fields for key in ("ifs2", "ifs4"))
    ]

    if not entities and not targets:
        return

    async_add_entities([*entities, *targets])


class PentairProgramSpeedEntity(StaleRefreshEntity, NumberEntity):
    """IntelliConnect pump program speed.

    Unavailable while the device's fields can't be trusted or the speed isn't
    in rpm. Home Assistant skips a service call for an unavailable entity
    without an error. See the `pump` module for what is refused and when a
    change is confirmed.
    """

    entity_description: PentairNumberEntityDescription

    @property
    def available(self) -> bool:
        """Return whether the device's fields can be trusted, as commands do."""
        device = self.get_device()
        return (
            super().available
            and report_blocker(device, int(time.time() * 1000)) is None
            and self.native_value is not None
        )

    @property
    def native_value(self) -> int | None:
        """Return the program's speed in rpm."""
        if isinstance(device := self.get_device(), dict):
            return speed(self.entity_description.program, device.get("fields"))
        return None

    async def async_set_native_value(self, value: float) -> None:
        """Set the program's speed. Its reads update the state as it goes."""
        await async_set_program_speed(
            self.hass,
            self.coordinator,
            self.entity_description.program,
            value,
            # The write makes the pump prime: refused while the heater needs
            # the pump's flow
            unless=speed_write_blocker(self.hass, self.coordinator.device_id),
        )


class PentairSpeedTargetEntity(PentairEntity, RestoreNumber):
    """The speed Set pump speed runs the pump at.

    Kept in Home Assistant only: setting it sends nothing, as each speed
    written to the pump makes it prime. Until one is set it shows the manual
    program's own speed (see `manual_program`). Kept across a restart.
    """

    _target: int | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the target set before a restart."""
        await super().async_added_to_hass()
        if (last := await self.async_get_last_number_data()) is not None and (
            last.native_value is not None
        ):
            self._target = int(last.native_value)

    @property
    def native_value(self) -> int | None:
        """Return the target, or the manual program's speed if none is set."""
        if self._target is not None:
            return self._target
        if not isinstance(device := self.get_device(), dict):
            return None
        fields = device.get("fields")
        if (program := manual_program(fields)) is None:
            return None
        return speed(PUMP_PROGRAMS[program.number - 1], fields)

    @property
    def extra_restore_state_data(self) -> NumberExtraStoredData:
        """Save only a target that was set, so an unset one keeps following."""
        return NumberExtraStoredData(
            self.native_max_value,
            self.native_min_value,
            self.native_step,
            self.native_unit_of_measurement,
            self._target,
        )

    async def async_set_native_value(self, value: float) -> None:
        """Keep the target. Nothing is sent."""
        # Home Assistant checks the range but not that the speed is whole:
        # a fraction is refused, as a program's own speed number refuses it,
        # rather than cut down to a speed that was not asked for
        if (rpm := requested_rpm(value)) is None:
            raise ServiceValidationError(
                f"Unable to set the pump speed target to {value}: it must be a "
                f"whole number of rpm from {MIN_RPM} to {MAX_RPM}, target kept"
            )
        self._target = rpm
        self.async_write_ha_state()
