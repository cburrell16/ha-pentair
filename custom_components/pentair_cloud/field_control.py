"""Set one IntelliConnect field: read, write, then wait for the device to confirm.

Used for settings whose only evidence of taking effect is the field itself,
such as a pump program's speed or a relay's schedule times. It follows the
relay command in `relay_control`, and shares its read and write steps:
commands that share a lock run one at a time, a started command runs on even
if its caller is cancelled, and a sent write that no report has confirmed is
remembered, so the next command sends again instead of trusting a value that
may not be the device's.

Pentair returns a written value before the device has it. So a write counts
as confirmed only when a device report newer than the write carries the new
value. This relies on the device's own reports replacing the value Pentair
returned; nothing else in Pentair's data shows the device took it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .const import DOMAIN
from .relay import (
    VERIFY_INTERVAL,
    VERIFY_TIMEOUT,
    last_report,
    report_blocker,
    reported_after,
)
from .relay_control import (
    _async_read,
    _async_write,
    _is_current,
    _now_ms,
    _WriteNotApplied,
)

if TYPE_CHECKING:
    from .coordinator import PentairDeviceDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass
class FieldState:
    """What is remembered about a field between commands.

    Kept for as long as Home Assistant runs, for the reasons given on
    `relay_control.RelayState`. It is lost on a restart: a write left
    unconfirmed then is not sent again if the field reads as requested,
    since Pentair returns a written value before the device reports it.

    The lock may be shared with other commands that must not interleave with
    this field's, such as a relay's on and off.
    """

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # The value of a sent write that no device report has confirmed yet
    unconfirmed: int | None = None
    # The device's last report when that write returned, if it was read
    unconfirmed_since: int | None = None
    # When that write was sent, by Home Assistant's clock
    unconfirmed_written: int | None = None

    def forget(self) -> None:
        """Forget an unconfirmed write."""
        self.unconfirmed = None
        self.unconfirmed_since = None
        self.unconfirmed_written = None


@dataclass(frozen=True)
class FieldWrite:
    """One command: the field, the value to give it, and how to check it."""

    # The field written
    key: str
    # The requested value, written as its decimal string
    value: int
    # Reads the field's value from the device's fields, or None if unreadable
    read: Callable[[Any], int | None]
    # Returns why nothing may be written, from the device's report (its
    # `fields` and report times), or None
    blocker: Callable[[dict], str | None]
    # Starts every error message, as "Unable to ..."
    prefix: str
    # Names the background task and the log line of a late error
    name: str
    # Returns why the requested value can't be used given the device's other
    # fields, or None. Unlike `blocker`, the user can fix this by asking for
    # another value, so it raises `ServiceValidationError`.
    invalid: Callable[[Any], str | None] = lambda _fields: None
    # Shown each device read after the write, as it is read
    observed: Callable[[dict], None] = lambda _device: None


async def async_set_field(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: FieldState,
    request: FieldWrite,
    *,
    verify_timeout: float = VERIFY_TIMEOUT,
    verify_interval: float = VERIFY_INTERVAL,
) -> None:
    """Set the field, raising `HomeAssistantError` unless it is confirmed."""
    await state.lock.acquire()
    try:
        task = hass.async_create_background_task(
            _async_command(
                hass, coordinator, state, request, verify_timeout, verify_interval
            ),
            f"{DOMAIN} {request.name}",
        )
    except BaseException:
        state.lock.release()
        raise
    # As in `relay_control.async_set_relay`: the caller waits on its own
    # future, so cancelling it leaves the command running and its error is
    # still collected.
    result: asyncio.Future[None] = hass.loop.create_future()

    def done(finished: asyncio.Task[None]) -> None:
        state.lock.release()
        err = None if finished.cancelled() else finished.exception()
        if result.done():
            if err is not None:
                _LOGGER.warning("%s: %s", request.name, err)
        elif finished.cancelled():
            result.cancel()
        elif err is not None:
            result.set_exception(err)
        else:
            result.set_result(None)

    task.add_done_callback(done)
    await result


async def _async_command(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    state: FieldState,
    request: FieldWrite,
    verify_timeout: float,
    verify_interval: float,
) -> None:
    """Run the command. The state's lock is held by the caller."""
    prefix = request.prefix

    if (device := await _async_read(coordinator)) is None:
        raise HomeAssistantError(f"{prefix}: its state can't be read, nothing sent")
    if blocker := report_blocker(device, _now_ms()):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    if (
        state.unconfirmed is not None
        and state.unconfirmed_since is not None
        and reported_after(device, state.unconfirmed_since)
        and state.unconfirmed_written is not None
        and reported_after(device, state.unconfirmed_written)
        and request.read(device["fields"]) == state.unconfirmed
    ):
        # The device has reported that value since the write, so it applied
        # and nothing is left to arrive. Before the checks below, which
        # treat an unconfirmed value differently
        state.forget()

    if blocker := request.blocker(device):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    if reason := request.invalid(device["fields"]):
        raise ServiceValidationError(f"{prefix}: {reason}, nothing sent")

    if state.unconfirmed is None and request.read(device["fields"]) == request.value:
        return

    if not _is_current(coordinator):
        raise HomeAssistantError(f"{prefix}: the integration reloaded, nothing sent")
    if not callable(getattr(coordinator.api, "update_device", None)):
        raise HomeAssistantError(
            f"{prefix}: the loaded pypentair can't write (0.6.0 or later is "
            "needed; restart Home Assistant), nothing sent"
        )

    unclear: str | None = None
    # Only a report newer than both of these confirms the write: the last
    # report on the first read after the write returned (by Pentair's clock),
    # and the moment the write was sent (by Home Assistant's). See
    # `relay_control` for what each rules out and their limits.
    cutoff: int | None = None
    written = _now_ms()
    may_apply = True
    is_confirmed = False
    try:
        try:
            unclear = await _async_write(
                hass, coordinator, {request.key: str(request.value)}
            )
        except _WriteNotApplied as err:
            may_apply = False
            raise HomeAssistantError(f"{prefix}: {err}, nothing changed") from err

        deadline = time.monotonic() + verify_timeout
        while True:
            await asyncio.sleep(verify_interval)
            if not _is_current(coordinator):
                break
            if (device := await _async_read(coordinator)) is not None:
                request.observed(device)
                if cutoff is None:
                    cutoff = last_report(device)
                elif (
                    reported_after(device, cutoff)
                    and reported_after(device, written)
                    # An offline device has no report time, so the checks
                    # above already refuse it. Unlike the relay's, a report
                    # newer than the write can't be stale within the wait.
                    and request.read(device["fields"]) == request.value
                ):
                    is_confirmed = True
                    state.forget()
                    return
            if time.monotonic() >= deadline:
                break
    finally:
        if may_apply and not is_confirmed:
            state.unconfirmed = request.value
            state.unconfirmed_since = cutoff
            state.unconfirmed_written = written

    detail = f" (Pentair's reply was unclear: {unclear})" if unclear else ""
    raise HomeAssistantError(
        f"{prefix}: the device did not confirm it{detail}. It may still apply, so "
        "check the Pentair Home app"
    )
