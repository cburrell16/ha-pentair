"""Set a pump program's speed: read, write, then wait for the device to confirm.

The command itself is `field_control.async_set_field`. Commands for a program
run one at a time, apart from relay commands and other programs'.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN
from .field_control import FieldState, FieldWrite, async_set_field
from .pump import MAX_RPM, MIN_RPM, PumpProgram, requested_rpm, speed, speed_blocker
from .relay import VERIFY_INTERVAL, VERIFY_TIMEOUT

if TYPE_CHECKING:
    from .coordinator import PentairDeviceDataUpdateCoordinator

# What is remembered about a program's speed between commands
ProgramState = FieldState

DATA_PROGRAMS: HassKey[dict[tuple[str, int], ProgramState]] = HassKey(
    f"{DOMAIN}_pump_programs"
)


async def async_set_program_speed(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    program: PumpProgram,
    value: float,
    *,
    verify_timeout: float = VERIFY_TIMEOUT,
    verify_interval: float = VERIFY_INTERVAL,
    unless: Callable[[dict[str, Any]], str | None] | None = None,
) -> None:
    """Set a program's speed, raising `HomeAssistantError` unless it is confirmed.

    `unless`, given the device as read under the program's lock, returns why
    the write is no longer wanted, which refuses it like any blocker. It is
    called for every such read, also one refused for another reason.
    """
    if (rpm := requested_rpm(value)) is None:
        raise ServiceValidationError(
            f"Unable to set program {program.number}'s speed to {value}: it must be "
            f"a whole number of rpm from {MIN_RPM} to {MAX_RPM}, nothing sent"
        )

    states = hass.data.setdefault(DATA_PROGRAMS, {})
    state = states.setdefault((coordinator.device_id, program.number), ProgramState())

    def blocker(device: dict[str, Any]) -> str | None:
        # `unless` sees every read, whatever else refuses the write: the
        # caller may be watching the device through it
        other = unless(device) if unless else None
        return speed_blocker(program, device["fields"]) or other

    await async_set_field(
        hass,
        coordinator,
        state,
        FieldWrite(
            key=program.speed,
            value=rpm,
            read=lambda fields: speed(program, fields),
            blocker=blocker,
            prefix=f"Unable to set program {program.number}'s speed to {rpm} rpm",
            name=f"pump program {program.number} speed {rpm}",
        ),
        verify_timeout=verify_timeout,
        verify_interval=verify_interval,
    )
