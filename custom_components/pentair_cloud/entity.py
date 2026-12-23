"""Pentair entities."""

from __future__ import annotations

from datetime import datetime
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import PentairDeviceDataUpdateCoordinator
from .relay import STALE_REPORT, last_report

if TYPE_CHECKING:
    from . import PentairConfigEntry


class PentairEntity(CoordinatorEntity[PentairDeviceDataUpdateCoordinator]):
    """Base class for Pentair entities."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: PentairDeviceDataUpdateCoordinator,
        config_entry: PentairConfigEntry,
        description: EntityDescription,
        device_id: str,
    ) -> None:
        """Construct a PentairEntity."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self.entity_description = description
        self._device_id = device_id
        self._attr_unique_id = f"{device_id}-{description.key}"

        device = self.get_device()
        info = device["productInfo"]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            manufacturer=info.get("maker"),
            model=device["pname"]
            + (f" ({model})" if (model := info.get("model")) else ""),
            name=info["nickName"],
            sw_version=device.get("fwVersion"),
        )

    def get_device(self) -> Any | None:
        """Get the device from the coordinator."""
        return self.coordinator.get_device_data()


class StaleRefreshEntity(PentairEntity):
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
        are 30 seconds apart, so without this the entity would show available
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
