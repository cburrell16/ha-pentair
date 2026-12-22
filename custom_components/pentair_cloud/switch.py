"""Support for Pentair switches."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import time
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from . import PentairConfigEntry
from .entity import PentairEntity
from .pump_run import RUN_PROGRAMS, RunProgram, is_running, nickname, pump_enabled
from .pump_run_control import (
    async_run_program,
    async_set_pump_enabled,
    settle_from_report,
)
from .relay import RELAY_1, STALE_REPORT, Relay, is_on, last_report, report_blocker
from .relay_control import async_set_relay

# Commands are serialized per relay in relay_control
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class PentairSwitchEntityDescription(SwitchEntityDescription):
    """Pentair switch entity description."""

    relay: Relay


SWITCH_MAP: dict[str, tuple[PentairSwitchEntityDescription, ...]] = {
    # IntelliConnect
    "PIF0": (
        PentairSwitchEntityDescription(
            key="relay1", translation_key="relay1", relay=RELAY_1
        ),
    ),
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: PentairConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Pentair switches using config entry."""
    coordinator = config_entry.runtime_data

    entities = [
        PentairRelaySwitchEntity(
            coordinator=device_coordinator,
            config_entry=config_entry,
            description=description,
            device_id=data["deviceId"],
        )
        for device_coordinator in coordinator.device_coordinators
        if (data := device_coordinator.get_device_data())
        for description in SWITCH_MAP.get(data["deviceType"], ())
        # Skip a relay the device doesn't report
        if description.relay.mode in data.get("fields", {})
    ]

    pumps = [
        (device_coordinator, data)
        for device_coordinator in coordinator.device_coordinators
        if isinstance(data := device_coordinator.get_device_data(), dict)
        and data.get("deviceType") == "PIF0"
        and isinstance(data.get("deviceId"), str)
        and isinstance(data.get("fields"), dict)
        # Skip a device that doesn't report the pump's status
        and all(key in data["fields"] for key in ("ifs1", "ifs2", "ifs4"))
    ]
    for device_coordinator, _data in pumps:
        # Every poll settles remembered pump commands and sends what is due,
        # on the coordinator rather than an entity, so this holds even with
        # every pump switch disabled
        config_entry.async_on_unload(
            device_coordinator.async_add_listener(
                _settle_listener(hass, device_coordinator)
            )
        )
    entities.extend(
        PentairProgramSwitchEntity(
            coordinator=device_coordinator,
            config_entry=config_entry,
            description=_program_description(program, data["fields"]),
            device_id=data["deviceId"],
        )
        for device_coordinator, data in pumps
        for program in RUN_PROGRAMS
    )
    entities.extend(
        PentairPumpEnabledSwitchEntity(
            coordinator=device_coordinator,
            config_entry=config_entry,
            description=SwitchEntityDescription(
                key="pump_enabled_switch", translation_key="pump_enabled"
            ),
            device_id=data["deviceId"],
        )
        for device_coordinator, data in pumps
    )

    if not entities:
        return

    async_add_entities(entities)


def _settle_listener(hass: HomeAssistant, device_coordinator: Any) -> CALLBACK_TYPE:
    """Return a coordinator listener that acts on each polled report."""

    @callback
    def _settle() -> None:
        settle_from_report(
            hass, device_coordinator, device_coordinator.get_device_data()
        )

    return _settle


@dataclass(frozen=True, kw_only=True)
class PentairProgramSwitchEntityDescription(SwitchEntityDescription):
    """Pentair pump program switch entity description."""

    program: RunProgram


def _program_description(
    program: RunProgram, fields: dict
) -> PentairProgramSwitchEntityDescription:
    """Name the switch after the program's name in the app, if it has one.

    The name is read when the switch is set up, so a later rename in the app
    shows after the integration reloads.
    """
    placeholders = {"number": str(program.number)}
    if name := nickname(program, fields):
        placeholders["name"] = name
    return PentairProgramSwitchEntityDescription(
        key=f"program{program.number}",
        translation_key="program_named" if name else "program",
        translation_placeholders=placeholders,
        program=program,
    )


class _StaleRefreshEntity(PentairEntity):
    """An entity whose availability follows the age of the device's report."""

    _unsub_stale: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        """Schedule the first stale-report refresh."""
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_stale)
        self._schedule_stale()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write the new state and reschedule the stale-report refresh."""
        self._schedule_stale()
        super()._handle_coordinator_update()

    @callback
    def _cancel_stale(self) -> None:
        if self._unsub_stale is not None:
            self._unsub_stale()
            self._unsub_stale = None

    @callback
    def _schedule_stale(self) -> None:
        """Write the state again once the last report passes the stale limit.

        Availability is only evaluated when the state is written, and polls
        are 30 seconds apart, so without this the switch would show available
        for up to a poll after commands start refusing.
        """
        self._cancel_stale()
        if (delivered := last_report(self.get_device())) is None:
            return
        now = time.time()
        # Just past the limit, which commands compare in whole milliseconds
        stale_at = delivered / 1000 + STALE_REPORT + 0.01
        if stale_at <= now:
            return  # Already stale, which the state just written shows
        # A report time from the future would be past what a datetime can
        # hold; checking again a stale limit from now is enough
        stale_at = min(stale_at, now + STALE_REPORT)

        @callback
        def _stale(_now: datetime) -> None:
            self._unsub_stale = None
            # Checks again if the report is still fresh, as after a capped wait
            self._schedule_stale()
            self.async_write_ha_state()

        self._unsub_stale = async_track_point_in_utc_time(
            self.hass, _stale, dt_util.utc_from_timestamp(stale_at)
        )


class PentairRelaySwitchEntity(_StaleRefreshEntity, SwitchEntity):
    """IntelliConnect relay switch.

    On sets the relay's mode to on, unless its schedule already has it on and
    is not about to end, and off returns it to its schedule. See the `relay` module for what is refused
    and when a command is confirmed.
    """

    entity_description: PentairSwitchEntityDescription

    @property
    def available(self) -> bool:
        """Return whether the device's fields can be trusted, as commands do.

        Home Assistant skips a service call for an unavailable entity without
        an error, so a script can't tell that nothing was sent.
        """
        device = self.get_device()
        return (
            super().available
            and report_blocker(device, int(time.time() * 1000)) is None
            and self.is_on is not None
        )

    @property
    def is_on(self) -> bool | None:
        """Return true if the relay's output is on."""
        if isinstance(device := self.get_device(), dict):
            return is_on(self.entity_description.relay, device.get("fields"))
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the relay on, leaving it alone if its schedule has it on."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Return the relay to its schedule, which must leave it off."""
        await self._async_set(False)

    async def _async_set(self, want_on: bool) -> None:
        """Run the command. Its reads update the state as it goes."""
        await async_set_relay(
            self.hass, self.coordinator, self.entity_description.relay, want_on
        )


class PentairProgramSwitchEntity(_StaleRefreshEntity, SwitchEntity):
    """IntelliConnect pump program switch.

    On runs the program. Off stops the pump and enables it again, so the
    pump's schedules keep running: at once, or for a program stopped during
    its own schedule, once no schedule window is open. With the heater on,
    off only turns the heater off, and leaves the pump running for its
    cool-down: turn it off again once that ends. See the
    `pump_run` module for what is refused and when a command is confirmed.
    """

    entity_description: PentairProgramSwitchEntityDescription

    @property
    def available(self) -> bool:
        """Return whether the device's fields can be trusted, as commands do."""
        device = self.get_device()
        return (
            super().available
            and report_blocker(device, int(time.time() * 1000)) is None
            and self.is_on is not None
        )

    @property
    def is_on(self) -> bool | None:
        """Return true if the pump is running the program."""
        if isinstance(device := self.get_device(), dict):
            return is_running(self.entity_description.program, device.get("fields"))
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Run the program."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the pump, then enable it again."""
        await self._async_set(False)

    async def _async_set(self, want_on: bool) -> None:
        """Run the command. Its reads update the state as it goes."""
        await async_run_program(
            self.hass, self.coordinator, self.entity_description.program, want_on
        )


class PentairPumpEnabledSwitchEntity(_StaleRefreshEntity, SwitchEntity):
    """IntelliConnect pump enabled switch.

    Off stops the pump and leaves it disabled, so no schedule runs, for
    `pump_run_control.HOLD`; Home Assistant then enables it again. Turning it
    off again starts the hold again. On enables it at once.
    """

    @property
    def available(self) -> bool:
        """Return whether the device's fields can be trusted, as commands do."""
        device = self.get_device()
        return (
            super().available
            and report_blocker(device, int(time.time() * 1000)) is None
            and self.is_on is not None
        )

    @property
    def is_on(self) -> bool | None:
        """Return true if the pump is enabled."""
        if isinstance(device := self.get_device(), dict):
            return pump_enabled(device.get("fields"))
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the pump."""
        await async_set_pump_enabled(self.hass, self.coordinator, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the pump and hold it off."""
        await async_set_pump_enabled(self.hass, self.coordinator, False)
