"""Run a relay command: read, plan, write, then wait for the device to confirm."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import time
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError
import requests

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN
from .helpers import is_auth_error
from .relay import (
    DAY,
    VERIFY_INTERVAL,
    VERIFY_TIMEOUT,
    Relay,
    ScheduleEnd,
    confirmed,
    field_value,
    last_report,
    plan,
    report_blocker,
    reported_after,
    schedule_time,
)

if TYPE_CHECKING:
    from .coordinator import PentairDeviceDataUpdateCoordinator
    from .field_control import FieldState

_LOGGER = logging.getLogger(__name__)


@dataclass
class RelayState:
    """What is remembered about a relay between commands.

    This is kept for as long as Home Assistant runs, not per config entry. A
    command carries on through a reload, so the relay's next command must
    still wait for it and still know about a write it could not confirm.
    """

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # The mode of a sent write that no device report has confirmed yet
    unconfirmed: str | None = None
    # The device's last report when that write returned, if it was read
    unconfirmed_since: int | None = None
    # When that write was sent, by Home Assistant's clock
    unconfirmed_written: int | None = None
    # The relay didn't follow a mode that was already set, so the device may
    # never have got it. The next command writes the mode again.
    resend: bool = False


DATA_RELAYS: HassKey[dict[tuple[str, int], RelayState]] = HassKey(f"{DOMAIN}_relays")
# Schedule writes per (device, relay, end), kept by `schedule_control`
DATA_SCHEDULES: HassKey[dict[tuple[str, int, ScheduleEnd], FieldState]] = HassKey(
    f"{DOMAIN}_relay_schedules"
)


class _WriteNotApplied(Exception):
    """The write did not reach the device."""


def _seconds_after_midnight_utc() -> int:
    return int(time.time()) % DAY


def _now_ms() -> int:
    return int(time.time() * 1000)


def _is_current(coordinator: PentairDeviceDataUpdateCoordinator) -> bool:
    """Return whether the coordinator still belongs to a loaded config entry.

    After an unload a coordinator's refresh returns without fetching and keeps
    its old data, which must not be read as the device's state.
    """
    entry = coordinator.config_entry
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        return False
    current = getattr(entry.runtime_data, "device_coordinators", ())
    return any(other is coordinator for other in current)


async def _async_read(
    coordinator: PentairDeviceDataUpdateCoordinator,
) -> dict | None:
    """Fetch the device, returning None unless the read is fresh and usable."""
    if not _is_current(coordinator):
        return None
    await coordinator.async_refresh()
    if not coordinator.last_update_success or not _is_current(coordinator):
        return None
    device = coordinator.get_device_data()
    if not isinstance(device, dict) or not isinstance(device.get("fields"), dict):
        return None
    return device


async def _async_write(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    fields: dict[str, str],
) -> str | None:
    """Send the write.

    Returns None if Pentair accepted it, or a message if it may or may not have
    applied. Raises `_WriteNotApplied` if it did not reach the device.

    A request that has started can't be stopped. So if this is cancelled (Home
    Assistant is stopping, say) it still waits for the request to end, and the
    relay's next command can't overlap with it.
    """
    request = hass.async_add_executor_job(
        coordinator.api.update_device, coordinator.device_id, fields
    )
    try:
        await asyncio.wait({request})
    except asyncio.CancelledError:
        await asyncio.wait({request})
        if not request.cancelled():
            request.exception()  # collected, as nobody is left to handle it
        raise
    try:
        request.result()
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Error writing Pentair relay fields", exc_info=True)
        if is_auth_error(err):
            if coordinator.config_entry is not None:
                coordinator.config_entry.async_start_reauth(hass)
            raise _WriteNotApplied(
                "Pentair rejected the stored credentials, please reauthenticate"
            ) from err
        if isinstance(err, (ClientError, requests.ConnectTimeout)):
            # Raised while renewing tokens or connecting, before anything is sent
            raise _WriteNotApplied(type(err).__name__) from err
        if (
            isinstance(err, requests.HTTPError)
            and err.response is not None
            and 400 <= err.response.status_code < 500
        ):
            raise _WriteNotApplied(
                f"Pentair refused it (HTTP {err.response.status_code})"
            ) from err
        # Anything else can follow a request Pentair received: a timeout
        # waiting for the reply, a dropped connection, a server error or a
        # reply that isn't the expected success. Only a read back can tell.
        return type(err).__name__
    return None


async def async_set_relay(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    relay: Relay,
    want_on: bool,
    *,
    verify_timeout: float = VERIFY_TIMEOUT,
    verify_interval: float = VERIFY_INTERVAL,
) -> None:
    """Turn a relay on or off, raising `HomeAssistantError` unless it is confirmed.

    Commands for a relay run one at a time. Once a command has started it runs
    on in its own task, even if the caller is cancelled (a stopped script,
    say). Otherwise the next command could start while the write is
    still on its way, read the old state and answer "already off", only for the
    late write to turn the relay on. Cancelling a command that is still waiting
    its turn sends nothing.
    """
    states = hass.data.setdefault(DATA_RELAYS, {})
    state = states.setdefault((coordinator.device_id, relay.number), RelayState())
    word = "on" if want_on else "off"

    await state.lock.acquire()
    try:
        task = hass.async_create_background_task(
            _async_command(
                hass,
                coordinator,
                relay,
                state,
                want_on,
                verify_timeout,
                verify_interval,
            ),
            f"{DOMAIN} relay {relay.number} {word}",
        )
    except BaseException:
        state.lock.release()
        raise
    # The caller waits on its own future, not on the task. Cancelling the
    # caller then cancels only that future, and the task's error is still
    # collected below (awaiting a shielded task would leave it for the event
    # loop to report as unhandled).
    result: asyncio.Future[None] = hass.loop.create_future()

    def done(finished: asyncio.Task[None]) -> None:
        state.lock.release()
        err = None if finished.cancelled() else finished.exception()
        if result.done():
            if err is not None:
                # The caller is gone, so this is the only place the error is seen
                _LOGGER.warning("Relay %s %s: %s", relay.number, word, err)
        elif finished.cancelled():
            result.cancel()
        elif err is not None:
            result.set_exception(err)
        else:
            result.set_result(None)

    task.add_done_callback(done)
    await result


def _schedule_pending(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    relay: Relay,
    device: dict,
) -> str | None:
    """Return why an unconfirmed schedule change blocks the command, or None.

    A schedule write that was sent but not confirmed may still apply, and the
    times read may be the device's old ones or only Pentair's copy of the
    write. Either way a decision from them could be undone when it lands. A
    write the device has reported since is forgotten, by
    `pending_schedule_change`.
    """
    if (end := pending_schedule_change(hass, coordinator, relay, device)) is None:
        return None
    return (
        f"its last schedule {end} change is not yet confirmed, so try again "
        f"after the next device report, or set the {end} again"
    )


def pending_schedule_change(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    relay: Relay,
    device: dict,
    ends: tuple[ScheduleEnd, ...] = ("start", "stop"),
) -> ScheduleEnd | None:
    """Return the first of `ends` with a schedule change still unconfirmed.

    A change the device has reported since its write is forgotten here: a
    report newer than both the first report read after the write (Pentair's
    clock) and the write itself (HA's clock), showing the value. If the
    write's own wait read no report, this read's report becomes that first
    one, and a newer report decides.
    """
    schedules = hass.data.get(DATA_SCHEDULES, {})
    for end in ends:
        pending = schedules.get((coordinator.device_id, relay.number, end))
        if pending is None or pending.unconfirmed is None:
            continue
        if pending.unconfirmed_since is None:
            pending.unconfirmed_since = last_report(device)
        if (
            reported_after(device, pending.unconfirmed_since)
            and pending.unconfirmed_written is not None
            and reported_after(device, pending.unconfirmed_written)
            and schedule_time(relay, end, device["fields"]) == pending.unconfirmed
        ):
            pending.forget()
            continue
        return end
    return None


async def _async_command(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    relay: Relay,
    state: RelayState,
    want_on: bool,
    verify_timeout: float,
    verify_interval: float,
) -> None:
    """Run the command. The relay's lock is held by the caller."""
    prefix = f"Unable to turn relay {relay.number} {'on' if want_on else 'off'}"

    if (device := await _async_read(coordinator)) is None:
        raise HomeAssistantError(f"{prefix}: its state can't be read, nothing sent")
    if blocker := report_blocker(device, _now_ms()):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    if blocker := _schedule_pending(hass, coordinator, relay, device):
        raise HomeAssistantError(f"{prefix}: {blocker}, nothing sent")
    before = last_report(device)

    if (
        state.unconfirmed is not None
        and state.unconfirmed_since is not None
        and reported_after(device, state.unconfirmed_since)
        and state.unconfirmed_written is not None
        and reported_after(device, state.unconfirmed_written)
        and field_value(device["fields"], relay.mode) == state.unconfirmed
    ):
        # The device has reported that mode since the write, so it applied and
        # nothing is left to arrive. A newer report without it proves nothing,
        # as the write can still be on its way.
        state.unconfirmed = None
        state.unconfirmed_since = None
        state.unconfirmed_written = None

    planned = plan(
        relay,
        device["fields"],
        want_on,
        _seconds_after_midnight_utc(),
        pending=state.unconfirmed is not None or state.resend,
    )
    if planned.action == "noop":
        return
    if planned.action == "refuse":
        # A refusal the user can act on (the schedule keeps the relay on) is
        # reported as a validation error rather than a failure. One caused by
        # the device's state is a failure.
        error = ServiceValidationError if planned.by_schedule else HomeAssistantError
        raise error(f"{prefix}: {planned.reason}, nothing sent")

    sent = planned.action == "write"
    unclear: str | None = None
    # Only a report newer than this confirms the command. It is a report time
    # returned by Pentair, so it holds whatever the difference between Home
    # Assistant's clock and Pentair's. For a verify, it is the report planned
    # from.
    cutoff: int | None = before
    # A write must also be confirmed by a report dated after it was sent, by
    # Home Assistant's clock. That rules out a report made before the write
    # that reached Pentair late. If Home Assistant's clock runs ahead of
    # Pentair's, confirming takes that much longer, and can fail from about
    # one to two minutes ahead (see the README). If it runs behind, the cutoff
    # above still applies.
    #
    # Known limits, both for a write made when the output already reads as
    # requested (turning on a relay whose schedule is about to end, say), as
    # only the mode can then show that the device acted:
    # - Pentair returns the written mode at once. It is assumed that a later
    #   device report carries the device's own mode, not the written one. If
    #   it does not, a write the device never got would be confirmed.
    # - Nothing in Pentair's data ties a report to a write. If Home
    #   Assistant's clock is behind and reports made before the write arrive
    #   late, they can confirm it.
    # The same holds for a write that follows an unconfirmed one: if Pentair
    # dropped it and delivered the earlier one afterwards, the reports that
    # confirmed it would not show that.
    written: int | None = None
    if sent and not _is_current(coordinator):
        raise HomeAssistantError(f"{prefix}: the integration reloaded, nothing sent")
    if sent and not callable(getattr(coordinator.api, "update_device", None)):
        # An older pypentair can still be loaded in Home Assistant's process,
        # after the integration was updated without a restart for example.
        # Checked here so it is not mistaken for a write that may have applied.
        raise HomeAssistantError(
            f"{prefix}: the loaded pypentair can't write (0.6.0 or later is "
            "needed; restart Home Assistant), nothing sent"
        )

    may_apply = False
    is_confirmed = False
    try:
        if sent:
            written = _now_ms()
            # For a write, the cutoff is the last report on the first read
            # after the write returned. That report may be older than the
            # write, but any newer one reached Pentair after the write did.
            cutoff = None
            may_apply = True
            try:
                unclear = await _async_write(
                    hass, coordinator, {relay.mode: str(planned.mode)}
                )
            except _WriteNotApplied as err:
                may_apply = False
                raise HomeAssistantError(f"{prefix}: {err}, nothing changed") from err
            # Sent, so from here an unconfirmed write is tracked instead
            state.resend = False

        deadline = time.monotonic() + verify_timeout
        while True:
            await asyncio.sleep(verify_interval)
            if not _is_current(coordinator):
                break
            if (device := await _async_read(coordinator)) is not None:
                if cutoff is None:
                    cutoff = last_report(device)
                elif (
                    reported_after(device, cutoff)
                    and (written is None or reported_after(device, written))
                    and report_blocker(device, _now_ms()) is None
                    and confirmed(
                        relay,
                        planned,
                        device["fields"],
                        _seconds_after_midnight_utc(),
                    )
                ):
                    is_confirmed = True
                    state.unconfirmed = None
                    state.unconfirmed_since = None
                    state.unconfirmed_written = None
                    return
            if time.monotonic() >= deadline:
                break
    finally:
        # However this ends without confirmation (timeout, reload, an error,
        # or cancellation as Home Assistant stops), a sent write may still
        # apply
        if may_apply and not is_confirmed:
            state.unconfirmed = planned.mode
            state.unconfirmed_since = cutoff
            state.unconfirmed_written = written

    if not sent:
        state.resend = True
        raise HomeAssistantError(
            f"{prefix}: nothing was sent as its mode was already set, but the relay "
            "did not follow. The next command will send it again"
        )
    detail = f" (Pentair's reply was unclear: {unclear})" if unclear else ""
    raise HomeAssistantError(
        f"{prefix}: the device did not confirm it{detail}. It may still apply, so "
        "check the Pentair Home app"
    )
