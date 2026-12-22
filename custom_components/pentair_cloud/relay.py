"""Decisions for IntelliConnect (PIF0) relay control, free of Home Assistant.

Each relay has a mode field and an output field, plus a daily schedule window:

==========  ==========================================================
``r?0``     mode: ``2`` follows the schedule, ``3`` is on until changed
``r?1``     schedule start, seconds after midnight UTC
``r?2``     schedule stop, seconds after midnight UTC
``r?4``     output: ``0`` is off, anything else is on
==========  ==========================================================

Only the two mode values above are understood and written. Any other mode is
refused, since what it does to the relay is not known.

A command starts from a fresh read and becomes a :class:`Plan`:

* ``write``: send the mode, then wait for the device to report it
* ``verify``: the mode is already right but the output has not followed yet,
  so send nothing and wait for the device to report it
* ``noop``: already in the requested state
* ``refuse``: the state is unreadable or not understood, or the request can't
  hold (turning the relay off while its schedule keeps it on)

The cloud returns a written mode before the device has acted on it, and the
output follows some seconds later. So a command only counts as confirmed once
the mode and the output both match in a device report that is newer than the
write, and the schedule in that report still lets the state hold.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Final, Literal

MODE_SCHEDULE: Final = "2"
MODE_ON: Final = "3"

DAY: Final = 86400

# How long a command waits for the device to report the new state. It takes
# a report made after the write, and the output follows the mode by 10 to 15
# seconds, so often the second report. An IntelliConnect watched for a day
# reported every 33 seconds on average, with 1 gap in 100 over 85 seconds and
# the longest at 138 seconds.
VERIFY_TIMEOUT: Final = 150
# Reports come about every 33 seconds, so reading more often than this only
# adds requests
VERIFY_INTERVAL: Final = 10
# Don't plan on a state the schedule is about to change: it would flip again
# while the command is still waiting to be confirmed.
PLAN_MARGIN: Final = VERIFY_TIMEOUT + 60
# When confirming, the state must still hold for this long. This is smaller
# than PLAN_MARGIN because that margin shrinks while the command waits.
CONFIRM_MARGIN: Final = 30
# A device that has not reported for this long is not acted on, as its fields
# may no longer describe it.
STALE_REPORT: Final = 180


@dataclass(frozen=True)
class Relay:
    """The fields of one IntelliConnect relay."""

    number: int
    mode: str
    start: str
    stop: str
    output: str


RELAY_1: Final = Relay(1, mode="ra0", start="ra1", stop="ra2", output="ra4")


@dataclass(frozen=True)
class Plan:
    """What to do for a relay command."""

    action: Literal["write", "verify", "noop", "refuse"]
    # write: the mode to send. verify: the mode that must still be set.
    mode: str | None = None
    # write and verify: the output that confirms the command
    expect_on: bool | None = None
    reason: str = ""
    # refuse: the relay's own schedule is the reason, which the user can change
    by_schedule: bool = False


def field_value(fields: Any, key: str) -> str | None:
    """Return a field's value as a string, or None if it is absent or malformed."""
    if not isinstance(fields, dict):
        return None
    raw = fields.get(key)
    if isinstance(raw, dict):
        raw = raw.get("value")
    if raw is None or isinstance(raw, (dict, list)):
        return None
    return str(raw).strip()


def is_on(relay: Relay, fields: Any) -> bool | None:
    """Return whether the relay's output is on, or None if it can't be read."""
    if (output := field_value(fields, relay.output)) is None:
        return None
    try:
        return int(output) != 0
    except ValueError:
        return None


def _window(relay: Relay, fields: Any) -> tuple[int, int] | None:
    """Return the schedule window, or None if it can't be read.

    Out of range values are treated as unreadable rather than wrapped, since
    a window must not be invented from bad data.
    """
    start = field_value(fields, relay.start)
    stop = field_value(fields, relay.stop)
    for value in (start, stop):
        # isdigit alone accepts characters, and lengths, that int() rejects
        if not (value and value.isascii() and value.isdigit() and len(value) <= 5):
            return None
    if not (0 <= int(start) < DAY and 0 <= int(stop) <= DAY):
        return None
    return int(start), int(stop)


def in_window(relay: Relay, fields: Any, now: int) -> bool | None:
    """Return whether the schedule is active, or None if it can't be read.

    ``now`` is seconds after midnight UTC. A window may cross midnight, and an
    empty one (start equals stop) is never active.
    """
    if (window := _window(relay, fields)) is None:
        return None
    start, stop = window
    now %= DAY
    if start == stop:
        return False
    return start <= now < stop if start < stop else (now >= start or now < stop)


def seconds_until_start(relay: Relay, fields: Any, now: int) -> int | None:
    """Return the seconds until the schedule next starts.

    None if the window can't be read or is empty, as an empty window never starts.
    """
    window = _window(relay, fields)
    if window is None or window[0] == window[1]:
        return None
    return (window[0] - now % DAY) % DAY


def seconds_until_stop(relay: Relay, fields: Any, now: int) -> int | None:
    """Return the seconds until the active schedule stops, or None if not active."""
    if not in_window(relay, fields, now):
        return None
    if (window := _window(relay, fields)) is None:
        return None
    return (window[1] - now % DAY) % DAY or DAY


def _off_blocker(relay: Relay, fields: Any, now: int, margin: int) -> str | None:
    """Return why the relay can't be turned off right now, or None if it can."""
    active = in_window(relay, fields, now)
    if active is None:
        return "its schedule can't be read, so turning it off can't be confirmed"
    if active:
        return "its schedule is active and keeps it on"
    until = seconds_until_start(relay, fields, now)
    if until is not None and until < margin:
        return f"its schedule starts in {until} seconds and would turn it back on"
    return None


def plan(
    relay: Relay, fields: Any, want_on: bool, now: int, *, pending: bool = False
) -> Plan:
    """Decide what to do for an on or off request.

    ``pending`` means an earlier write was sent but never confirmed by a device
    report, or the relay didn't follow a mode that was already set. A mode the
    cloud shows may then only be what was written, not what the device has. So
    while it is pending there is no "nothing to do": the mode the plan relies
    on is written again and then confirmed.
    """
    result = _plan(relay, fields, want_on, now)
    if pending and result.action in ("noop", "verify"):
        # Turning on keeps schedule mode when the schedule keeps the relay on,
        # so it still turns off when the window ends. Turning off only gets
        # this far when the schedule allows it.
        return Plan(
            "write",
            mode=field_value(fields, relay.mode) if want_on else MODE_SCHEDULE,
            expect_on=want_on,
            reason="an earlier write may not have reached the device",
        )
    return result


def _plan(relay: Relay, fields: Any, want_on: bool, now: int) -> Plan:
    """Decide what to do from the fields alone."""
    mode = field_value(fields, relay.mode)
    on = is_on(relay, fields)
    if mode is None or on is None:
        return Plan("refuse", reason="its state can't be read")
    if mode not in (MODE_SCHEDULE, MODE_ON):
        return Plan("refuse", reason=f"it is in mode {mode}, which is not understood")

    if want_on:
        if on and mode == MODE_ON:
            return Plan("noop", reason="already on")
        left = seconds_until_stop(relay, fields, now)
        scheduled = left is not None and left >= PLAN_MARGIN
        if on and scheduled:
            # Leave it to the schedule, as on mode would outlast the window
            return Plan("noop", reason="already on by its schedule")
        if mode == MODE_ON or scheduled:
            # The mode says on and the output has yet to follow
            return Plan("verify", mode=mode, expect_on=True)
        # Following the schedule, which is over, about to end or unreadable.
        # Even if the output still reads on, it is about to turn off.
        return Plan("write", mode=MODE_ON, expect_on=True)

    if blocker := _off_blocker(relay, fields, now, PLAN_MARGIN):
        # Refused even if the output reads off, as the schedule may be about
        # to turn it on
        return Plan(
            "refuse",
            reason=blocker,
            by_schedule=in_window(relay, fields, now) is not None,
        )
    if mode == MODE_ON:
        return Plan("write", mode=MODE_SCHEDULE, expect_on=False)
    if on:
        # The schedule is over and the output has yet to follow
        return Plan("verify", mode=mode, expect_on=False)
    return Plan("noop", reason="already off")


def confirmed(relay: Relay, planned: Plan, fields: Any, now: int) -> bool:
    """Return whether the fields show the planned state, and that it will hold.

    The schedule is checked again on every read, as it can be edited in the
    Pentair Home app while the command waits.
    """
    if planned.mode is None or planned.expect_on is None:
        return False
    if field_value(fields, relay.mode) != planned.mode:
        return False
    if is_on(relay, fields) is not planned.expect_on:
        return False
    if not planned.expect_on:
        return _off_blocker(relay, fields, now, CONFIRM_MARGIN) is None
    if planned.mode == MODE_SCHEDULE:
        left = seconds_until_stop(relay, fields, now)
        return left is not None and left >= CONFIRM_MARGIN
    return True


def last_report(device: Any) -> int | None:
    """Return when an online device last reported, in epoch milliseconds.

    None if the device is offline or the time can't be read.
    """
    if not isinstance(device, dict) or device.get("online") is not True:
        return None
    delivered = device.get("delivered")
    if isinstance(delivered, bool) or not isinstance(delivered, (int, float)):
        return None
    return int(delivered) if math.isfinite(delivered) else None


def report_blocker(device: Any, now_ms: int) -> str | None:
    """Return why the device's fields can't be trusted, or None if they can."""
    if not isinstance(device, dict) or device.get("online") is not True:
        return "the device is offline"
    if (delivered := last_report(device)) is None:
        return "the time of its last report can't be read"
    if now_ms - delivered > STALE_REPORT * 1000:
        return f"it last reported {(now_ms - delivered) // 1000} seconds ago"
    return None


def reported_after(device: Any, after_ms: int) -> bool:
    """Return whether the device has reported since ``after_ms``."""
    delivered = last_report(device)
    return delivered is not None and delivered > after_ms


ScheduleEnd = Literal["start", "stop"]


def schedule_time(relay: Relay, end: ScheduleEnd, fields: Any) -> int | None:
    """Return one end of the schedule window, in seconds after midnight UTC.

    None unless the whole window can be read, as a change to one end is
    checked against the other.
    """
    if (window := _window(relay, fields)) is None:
        return None
    return window[0] if end == "start" else window[1]


def schedule_blocker(relay: Relay, fields: Any) -> str | None:
    """Return why the schedule can't be changed from these fields, or None."""
    if _window(relay, fields) is None:
        return "its schedule can't be read"
    return None


def schedule_invalid(
    relay: Relay, end: ScheduleEnd, value: int, fields: Any
) -> str | None:
    """Return why the window that results would not run, or None.

    The window kept by the device is in UTC. One that crosses midnight UTC is
    refused: `in_window` reads one, but the device has not been seen to run
    one, so the switch could not rely on it. A stop at midnight UTC (86400,
    or 0 as `in_window` reads it) is accepted only in the form the device
    already has, as it has not been seen to take one written.
    """
    if (window := _window(relay, fields)) is None:
        return None  # `schedule_blocker` refuses this
    start, stop = (value, window[1]) if end == "start" else (window[0], value)
    if end == "stop" and value in (0, DAY) and window[1] != value:
        return "a stop at midnight UTC isn't supported"
    if stop == 0 and start != 0:
        # A stop of 0 is midnight, as `in_window` reads it (a start of 0 with
        # it is an empty window, refused below)
        stop = DAY
    if start == stop:
        return "its start and stop would be the same"
    if start > stop:
        return "its start would be after its stop in UTC, the device's clock"
    return None
