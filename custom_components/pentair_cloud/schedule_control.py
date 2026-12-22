"""Set one end of a relay's schedule: read, write, then wait for the device.

The device keeps the window in seconds after midnight UTC, and Home
Assistant shows and takes it as local time. Converting uses today's date, so
where the UTC offset changes (daylight saving time) a window set before the
change runs an hour off after it, as the device keeps UTC.

A schedule command takes the relay's own lock, so it never runs alongside the
relay's on or off: those decide from the schedule, and must not act on times
that are about to change.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .field_control import FieldState, FieldWrite, async_set_field
from .relay import (
    DAY,
    VERIFY_INTERVAL,
    VERIFY_TIMEOUT,
    Relay,
    ScheduleEnd,
    schedule_blocker,
    schedule_invalid,
    schedule_time,
)
from .relay_control import (
    DATA_RELAYS,
    DATA_SCHEDULES,
    RelayState,
    pending_schedule_change,
)

if TYPE_CHECKING:
    from .coordinator import PentairDeviceDataUpdateCoordinator


def to_utc_seconds(value: time, now: datetime) -> int:
    """Return a local time of day as seconds after midnight UTC, as of ``now``."""
    local_now = dt_util.as_local(now)
    local = datetime.combine(
        local_now.date(), value.replace(tzinfo=None), tzinfo=local_now.tzinfo
    )
    utc = local.astimezone(UTC)
    return (utc.hour * 3600 + utc.minute * 60 + utc.second) % DAY


def local_time_exists(value: time, now: datetime) -> bool:
    """Return whether a local time of day happens today (not when clocks go forward)."""
    local_now = dt_util.as_local(now)
    local = datetime.combine(
        local_now.date(), value.replace(tzinfo=None), tzinfo=local_now.tzinfo
    )
    back = dt_util.as_local(local.astimezone(UTC))
    return back.time().replace(tzinfo=None) == value.replace(tzinfo=None)


def to_local_time(seconds: int, now: datetime) -> time:
    """Return seconds after midnight UTC as a local time of day, as of ``now``.

    The inverse of `to_utc_seconds`: it takes the moment in today's local day
    (by the date `to_utc_seconds` uses) that falls at those seconds UTC. On
    the 25 hour day when clocks go back, those seconds come round twice, at
    two local times; the next one still to come is shown, or the later once
    both have passed. So a time just set can read back as the other one
    until that has passed, and a window can briefly read start after stop;
    either reading saves back unchanged.
    """
    local_now = dt_util.as_local(now)
    day_start = datetime.combine(
        local_now.date(), time(), tzinfo=local_now.tzinfo
    ).astimezone(UTC)
    moment = datetime.combine(day_start.date(), time(), tzinfo=UTC) + timedelta(
        seconds=seconds % DAY
    )
    if moment < day_start:
        moment += timedelta(days=1)
    later = moment + timedelta(days=1)
    if dt_util.as_local(later).date() == local_now.date() and moment < now:
        moment = later
    return dt_util.as_local(moment).time()


async def async_set_schedule_time(
    hass: HomeAssistant,
    coordinator: PentairDeviceDataUpdateCoordinator,
    relay: Relay,
    end: ScheduleEnd,
    value: time,
    *,
    shown_seconds: int | None = None,
    verify_timeout: float = VERIFY_TIMEOUT,
    verify_interval: float = VERIFY_INTERVAL,
) -> None:
    """Set the schedule's start or stop, raising unless it is confirmed.

    `shown_seconds` is the device time the entity shows. A value equal to the
    local time shown for it keeps those seconds: on the day clocks go forward
    one hour UTC has no local time of its own, so its shown time converts back
    to a different value, and saving it unchanged must not move the schedule.
    """
    now = dt_util.utcnow()
    if shown_seconds is not None and to_local_time(shown_seconds, now) == value:
        seconds = shown_seconds
    else:
        if value.second or value.microsecond:
            raise ServiceValidationError(
                f"Unable to set relay {relay.number}'s schedule {end} to "
                f"{value.strftime('%H:%M:%S')}: it must be a whole minute, "
                "nothing sent"
            )
        if not local_time_exists(value, now):
            # 02:30 on the day clocks go forward: it would land at 03:30
            raise ServiceValidationError(
                f"Unable to set relay {relay.number}'s schedule {end} to "
                f"{value.strftime('%H:%M')}: that time doesn't exist today, "
                "as clocks change, nothing sent"
            )
        seconds = to_utc_seconds(value, now)
        if end == "stop" and seconds == 0:
            # A stop at midnight UTC is the end of the day, 86400. It is
            # accepted only where the device has 86400 already (so nothing is
            # sent); where the device has 0, the shown time keeps 0, above, and
            # a time picked while the entity was out of date is refused.
            seconds = DAY
    shown = value.strftime("%H:%M")

    relays = hass.data.setdefault(DATA_RELAYS, {})
    relay_state = relays.setdefault((coordinator.device_id, relay.number), RelayState())
    states = hass.data.setdefault(DATA_SCHEDULES, {})
    key = (coordinator.device_id, relay.number)
    state = states.setdefault((*key, end), FieldState(lock=relay_state.lock))
    other_end: ScheduleEnd = "stop" if end == "start" else "start"
    states.setdefault((*key, other_end), FieldState(lock=relay_state.lock))

    def blocker(device: dict) -> str | None:
        if pending_schedule_change(hass, coordinator, relay, device, (other_end,)):
            # The other end may only be Pentair's echo of an unconfirmed
            # write, so a window checked against it might not run
            return (
                f"its last {other_end} change is not yet confirmed, so try "
                f"again after the next device report, or set the {other_end} again"
            )
        return schedule_blocker(relay, device["fields"])

    await async_set_field(
        hass,
        coordinator,
        state,
        FieldWrite(
            key=relay.start if end == "start" else relay.stop,
            value=seconds,
            read=lambda fields: schedule_time(relay, end, fields),
            blocker=blocker,
            # The device's current time for this end is accepted unchecked:
            # writing it changes nothing, and it replaces a stuck unconfirmed
            # write even when the window was since changed in the app to one
            # not accepted here. Not when that time is this end's own
            # unconfirmed write, which may be only Pentair's echo of it.
            invalid=lambda fields: (
                None
                if schedule_time(relay, end, fields) == seconds
                and state.unconfirmed != seconds
                else schedule_invalid(relay, end, seconds, fields)
            ),
            prefix=f"Unable to set relay {relay.number}'s schedule {end} to {shown}",
            name=f"relay {relay.number} schedule {end} {shown}",
        ),
        verify_timeout=verify_timeout,
        verify_interval=verify_interval,
    )
