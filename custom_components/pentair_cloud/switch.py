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

    if not entities:
        return

    async_add_entities(entities)


class PentairRelaySwitchEntity(PentairEntity, SwitchEntity):
    """IntelliConnect relay switch.

    On sets the relay's mode to on, unless its schedule already has it on and
    is not about to end, and off returns it to its schedule. See the `relay` module for what is refused
    and when a command is confirmed.
    """

    entity_description: PentairSwitchEntityDescription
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
