"""Pentair coordinator."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
import logging
import math
import time
from typing import Any

from pypentair import Pentair, PentairApiException
import requests

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.redact import async_redact_data
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .clw1 import validate_writable_fields
from .const import DOMAIN, TO_REDACT
from .helpers import diff_data, is_auth_error, merge_field_values

_LOGGER = logging.getLogger(__name__)
UPDATE_INTERVAL = 30
# The cloud can take several seconds to return a value after a write. Reading
# it back right away returns the old value and the entity flips back.
WRITE_REFRESH_DELAY = 10
# Written values win over polled values that still disagree for this long.
WRITE_HOLD = 15


async def _async_fetch(
    hass: HomeAssistant, func: Callable[..., Any], *args: Any
) -> Any:
    """Call the API, triggering reauth when the credentials are no longer valid."""
    try:
        return await hass.async_add_executor_job(func, *args)
    except Exception as err:  # pylint: disable=broad-except
        if is_auth_error(err):
            raise ConfigEntryAuthFailed(err) from err
        # The coordinator logs the failure, so only add the traceback for debugging
        _LOGGER.debug("Error updating Pentair data", exc_info=True)
        raise UpdateFailed(err) from err


def _log_changes(message: str, *args: Any, old: Any, new: Any) -> None:
    """Debug log the changes between two payloads, without account identifiers."""
    if _LOGGER.isEnabledFor(logging.DEBUG):
        changes = diff_data(
            async_redact_data(old, TO_REDACT), async_redact_data(new, TO_REDACT)
        )
        _LOGGER.debug(message, *args, changes or "no changes")


def _as_number(text: str) -> float | None:
    """Return a finite number parsed from text, or None if it isn't one."""
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _same_field_value(current: Any, value: str) -> bool:
    """Compare a polled field with a written value.

    Case and surrounding spaces are ignored, a missing or null value counts as
    empty, and numeric values are compared as numbers, so "50.0" matches "50".
    """
    polled = "" if current is None else str(current).strip().casefold()
    written = value.strip().casefold()
    if polled == written:
        return True
    polled_number = _as_number(polled)
    written_number = _as_number(written)
    return (
        polled_number is not None
        and written_number is not None
        and polled_number == written_number
    )


class PentairDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API."""

    def __init__(
        self, hass: HomeAssistant, config_entry: ConfigEntry, client: Pentair
    ) -> None:
        """Initialize."""
        self.api = client
        self.devices: dict[str, list[dict[str, Any]]] = {}
        self.device_coordinators: list[PentairDeviceDataUpdateCoordinator] = []

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )

    def get_device(self, device_id: str) -> dict | None:
        """Get device by id."""
        return next(
            (
                device
                for device in self.devices.get("data", [])
                if device["deviceId"] == device_id
            ),
            None,
        )

    def get_devices(self, device_type: str | None = None) -> list[dict]:
        """Get device by id."""
        return [
            device
            for device in self.devices.get("data", [])
            if device_type is None or device["deviceType"] == device_type
        ]

    async def _async_update_data(self):
        """Update data via library, refresh token if necessary."""
        if devices := await _async_fetch(self.hass, self.api.get_devices):
            _log_changes("Devices updated: %s", old=self.devices, new=devices)
            self.devices = devices
        return self.devices


class PentairDeviceDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the device endpoint."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: Pentair,
        device_id: str,
    ) -> None:
        """Initialize."""
        self.api = client
        self.device_id = device_id
        self._unsub_write_refresh: CALLBACK_TYPE | None = None
        self._held_fields: dict[str, tuple[str, float]] = {}
        self._shut_down = False

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )

    def get_device_data(self) -> dict | None:
        """Get the device data."""
        if self.data and (data := self.data.get("data")):
            return data
        return None

    async def async_set_fields(self, fields: dict[str, str]) -> None:
        """Write device fields.

        Reserved ``rsv*`` and location fields are rejected before anything is
        sent. The local payload is updated right away and the written values
        are held until the cloud reports them, then a delayed refresh confirms
        the device.
        """
        payload = validate_writable_fields(fields)
        try:
            await self.hass.async_add_executor_job(
                self.api.update_device, self.device_id, payload
            )
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("Error writing Pentair device fields", exc_info=True)
            if is_auth_error(err):
                if self.config_entry is not None:
                    self.config_entry.async_start_reauth(self.hass)
                raise HomeAssistantError(
                    "Pentair rejected the stored credentials, please reauthenticate"
                ) from err
            if isinstance(err, (PentairApiException, requests.RequestException)):
                # The request may have been applied, so read the device back
                # rather than leave the entity showing either value. Drop
                # earlier holds on these fields so the read-back shows the
                # cloud's value.
                for key in payload:
                    self._held_fields.pop(key, None)
                self._schedule_write_refresh()
            raise HomeAssistantError(f"Unable to update Pentair device: {err}") from err

        expires = time.monotonic() + WRITE_HOLD
        for key, value in payload.items():
            self._held_fields[key] = (value, expires)
        if (updated := merge_field_values(self.data, payload)) is not None:
            self.async_set_updated_data(updated)
        self._schedule_write_refresh()

    @callback
    def _schedule_write_refresh(self, delay: float = WRITE_REFRESH_DELAY) -> None:
        """Refresh once the cloud has had time to apply the latest write."""
        if self._shut_down:
            return
        if self._unsub_write_refresh:
            self._unsub_write_refresh()
        self._unsub_write_refresh = async_call_later(
            self.hass, delay, self._async_write_refresh
        )

    async def _async_write_refresh(self, _now: Any) -> None:
        """Run the delayed refresh scheduled after a write.

        If the cloud still hasn't returned a written value, refresh again once
        its hold ends, so the entity shows the cloud's value then rather than
        at the next regular poll.
        """
        self._unsub_write_refresh = None
        if self._shut_down:
            return
        # Refresh directly rather than through the debouncer, so the read has
        # run before the holds are checked below
        await self.async_refresh()
        now = time.monotonic()
        if not self.last_update_success or self.get_device_data() is None:
            # A failed or empty read leaves expired holds in place, so they are
            # dropped here. Otherwise this would keep rescheduling itself.
            # After a read with data, a hold that expired during it still gets
            # one more read below.
            for key, (_, expires) in list(self._held_fields.items()):
                if expires <= now:
                    del self._held_fields[key]
        if self._held_fields and self._unsub_write_refresh is None:
            expires = min(expires for _, expires in self._held_fields.values())
            self._schedule_write_refresh(max(expires - now, 0) + 1)

    def _apply_held_fields(self, device: dict[str, Any]) -> dict[str, Any]:
        """Keep recent writes until the cloud returns them or the hold ends."""
        now = time.monotonic()
        fields = (device.get("data") or {}).get("fields") or {}
        held: dict[str, str] = {}
        for key, (value, expires) in list(self._held_fields.items()):
            current = fields.get(key)
            if isinstance(current, dict):
                current = current.get("value")
            if expires <= now or _same_field_value(current, value):
                del self._held_fields[key]
            else:
                held[key] = value
        if held and (merged := merge_field_values(device, held)) is not None:
            return merged
        return device

    async def async_shutdown(self) -> None:
        """Cancel a pending write refresh before shutting down."""
        # A write refresh already running must not schedule another
        self._shut_down = True
        if self._unsub_write_refresh:
            self._unsub_write_refresh()
            self._unsub_write_refresh = None
        await super().async_shutdown()

    async def _async_update_data(self):
        """Update data via library, refresh token if necessary."""
        if device := await _async_fetch(self.hass, self.api.get_device, self.device_id):
            _log_changes(
                "Device %s updated: %s",
                "***" + self.device_id[-4:],
                old=self.data,
                new=device,
            )
            return self._apply_held_fields(device)
        return None
