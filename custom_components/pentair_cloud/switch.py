"""Support for Pentair switches."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PentairConfigEntry
from .entity import PentairEntity
from .relay import RELAY_1, Relay, is_on, report_blocker
from .relay_control import async_set_relay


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
