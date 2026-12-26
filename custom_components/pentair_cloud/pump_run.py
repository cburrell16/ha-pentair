"""Decisions for running IntelliConnect (PIF0) pump programs, free of Home Assistant.

The Pentair Home app starts and stops the pump's programs by writing one
command field, ``c1``. The device acts on it but never reports it back:

========  =====================================================
``1``-``4``  run that program
``6``        stop the pump. This also disables it, so schedules
             don't run until it is enabled again
``5``        enable the pump
========  =====================================================

The app has no stop that leaves the pump enabled. Its own help says to stop
a program early, disable the pump, and that schedules run as usual once it
is enabled again. So stopping a program here sends ``6``, waits for the
device to report the pump disabled, then sends ``5`` and waits for it to
report the pump enabled.

As ``c1`` is never reported, a command is confirmed from the pump's status in
a device report newer than the write:

==========  ==================================================
``ifs1``    ``10`` while the pump is enabled (``4`` once stopped)
``ifs2``    the program running: ``1``-``4``, or ``0`` when idle.
            Other values are the pump doing something else, such
            as priming (``17``) or an override (``9``)
``ifs4``    the pump's speed in rpm
``ifs18``   alarm code, ``0`` when clear
``ecs1``    service mode, ``0`` when off
``htd1``    heater mode, ``0`` when the heater is off
==========  ==================================================

These were read from the app (Pentair Home 4.2.22) and checked by watching an
IntelliConnect: started, the pump primes for about half a minute (``ifs2``
reads ``17``) before the program shows, and stopped, ``ifs1`` reads ``4``
until the pump is enabled again.

What the app refuses, this refuses too: any command while service mode is on
or while the pump reports one of the alarms the app checks for. The app also
refuses to stop the pump while the heater is on, as the heater needs it to
cool down; `pump_run_control` turns the heater off instead and refuses the stop
while the cool-down runs. A start is also refused while the pump is disabled
(see `start_blocker`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from .relay import field_value

COMMAND: Final = "c1"
STOP: Final = "6"
ENABLE: Final = "5"

ENABLED: Final = 10
# The status a stop leaves, the only one seen after ``6``
STOPPED: Final = 4

# Alarm codes for which the app sends no command, and the one for which it
# sends no start
BLOCKING_ALARMS: Final = frozenset({16384, 128, 16512, -1})
START_BLOCKING_ALARM: Final = 8192
# The pump's status while it primes, before a program shows
PRIMING: Final = 17
# Shown in place of the program while something overrides its speed. Seen
# while the heater fired (2026-12-25): the pump ran at the heater's speed,
# and the program showed again once that ended. No field says which
# program is under it
OVERRIDE: Final = 9

# A program whose mode field reads this runs on a schedule: between its start
# and stop times, in minutes after midnight UTC. The app shows a program's
# times only for this mode. A program in another mode (``1`` is a timer) runs
# only when started.
SCHEDULED: Final = 2
# A program whose mode field reads this runs for a set time when started. The
# only other mode seen; a program in any other mode is never taken as manual.
TIMER: Final = 1
MINUTES_PER_DAY: Final = 24 * 60
# The enable held after a scheduled run is stopped is sent this long after
# the last window closes, so the device's own clock has passed it too
WINDOW_MARGIN: Final = timedelta(minutes=1)

HEATER: Final = "htd1"
# Seconds left of the heater's cool-down, during which the pump keeps running
# to cool the heat exchanger. The app's "stop cool down" sets it to 0.
COOL_DOWN: Final = "htd14"


@dataclass(frozen=True)
class RunProgram:
    """One IntelliConnect pump program, as run by the ``c1`` command."""

    number: int
    # The program's name as set in the Pentair Home app
    nickname: str

    @property
    def mode(self) -> str:
        """Return the field that says whether the program runs on a schedule."""
        return f"ifd{self.number - 1}"

    @property
    def start(self) -> str:
        """Return the field with the program's schedule start."""
        return f"ifd{self.number + 7}"

    @property
    def stop(self) -> str:
        """Return the field with the program's schedule stop."""
        return f"ifd{self.number + 11}"

    @property
    def command(self) -> str:
        """Return the ``c1`` value that runs the program."""
        return str(self.number)


RUN_PROGRAMS: Final = tuple(
    RunProgram(number, nickname=f"p{number + 4}") for number in range(1, 5)
)


def manual_program(fields: Any) -> RunProgram | None:
    """Return the program a manual speed runs as, or None if there is none.

    The lowest-numbered program that runs only when started, for a set time
    (its mode is `TIMER`). Scheduled programs, and programs in a mode not
    seen, are never picked, so a manual speed never changes the speed of a
    schedule. None if any program's mode can't be read, as which one is
    manual is then unknown.
    """
    modes = [_int(fields, program.mode) for program in RUN_PROGRAMS]
    if None in modes:
        return None
    for program, mode in zip(RUN_PROGRAMS, modes, strict=True):
        if mode == TIMER:
            return program
    return None


def _int(fields: Any, key: str) -> int | None:
    """Return a field as an integer, or None if it is absent or not one."""
    value = field_value(fields, key)
    if value is None:
        return None
    digits = value.removeprefix("-")
    # isdigit alone accepts characters, and lengths, that int() rejects
    if not (digits and digits.isascii() and digits.isdigit() and len(digits) <= 6):
        return None
    return int(value)


def nickname(program: RunProgram, fields: Any) -> str | None:
    """Return the program's name from the app, or None if it has none."""
    value = field_value(fields, program.nickname)
    return value or None


def pump_enabled(fields: Any) -> bool | None:
    """Return whether the pump is enabled, or None if it can't be read."""
    if (value := _int(fields, "ifs1")) is None:
        return None
    return value == ENABLED


def running_program(fields: Any) -> int | None:
    """Return the program the pump is running.

    0 if it runs none (idle, or doing something else such as priming), or
    None if this can't be read.
    """
    menu = _int(fields, "ifs2")
    rpm = _int(fields, "ifs4")
    if menu is None or rpm is None:
        return None
    if rpm <= 0 or not 1 <= menu <= 4:
        return 0
    return menu


def is_running(program: RunProgram, fields: Any) -> bool | None:
    """Return whether the pump is running the program, or None if unreadable."""
    if (running := running_program(fields)) is None:
        return None
    return running == program.number


def _blocker(fields: Any) -> str | None:
    """Return why no command may be sent, or None."""
    service = _int(fields, "ecs1")
    if service is None:
        return "whether it is in service mode can't be read"
    if service != 0:
        return "it is in service mode"
    alarm = _int(fields, "ifs18")
    if alarm is None:
        return "its alarm state can't be read"
    if alarm in BLOCKING_ALARMS:
        return f"the pump reports alarm {alarm}"
    if pump_enabled(fields) is None or running_program(fields) is None:
        return "its state can't be read"
    return None


def start_blocker(fields: Any) -> str | None:
    """Return why a program can't be started, or None if it can.

    A disabled pump is refused. The app offers to enable it when a program is
    started, but what it sends then has not been watched, so it is left to
    the app.
    """
    if blocker := _blocker(fields):
        return blocker
    if _int(fields, "ifs18") == START_BLOCKING_ALARM:
        return f"the pump reports alarm {START_BLOCKING_ALARM}"
    if pump_enabled(fields) is False:
        return "the pump is disabled, so enable it in the Pentair Home app first"
    return None


def enable_blocker(fields: Any) -> str | None:
    """Return why the pump can't be enabled, or None.

    The app checks the alarms and service mode before enabling, but not the
    heater, which only matters to a stop.
    """
    return _blocker(fields)


def turning(fields: Any) -> bool:
    """Return whether the pump's speed is above 0."""
    rpm = _int(fields, "ifs4")
    return rpm is not None and rpm > 0


def overridden(fields: Any) -> bool:
    """Return whether the pump runs under an override (``ifs2`` reads ``9``).

    Enabled and turning, with the override shown in place of its program.
    """
    return (
        pump_enabled(fields) is True
        and _int(fields, "ifs2") == OVERRIDE
        and turning(fields)
    )


def shown_menu(fields: Any) -> int | None:
    """Return the menu the pump shows (``ifs2``) as it is, or None if unreadable.

    Unlike `running_program`, a program still shown while the pump is at
    0 rpm (a pause within its run) reads as that program, not as none.
    """
    return _int(fields, "ifs2")


def rpm_zero(fields: Any) -> bool:
    """Return whether the pump's speed reads 0: readable, and not turning."""
    return _int(fields, "ifs4") == 0


def stop_blocker(fields: Any) -> str | None:
    """Return why the pump can't be stopped because of its state, or None."""
    if blocker := _blocker(fields):
        return blocker
    # A device without the field has no heater, as the app reads it: its
    # check never refuses then. A field that is there must be readable.
    if isinstance(fields, dict) and "htd1" in fields and _int(fields, "htd1") is None:
        return "whether the heater is on can't be read"
    return None


def priming(fields: Any) -> bool:
    """Return whether the pump is priming, before the program it runs shows.

    Which program it is about to run can't be told until then.
    """
    return pump_enabled(fields) is True and _int(fields, "ifs2") == PRIMING


def heater_blocker(fields: Any) -> str | None:
    """Return why the heater keeps the pump from stopping, or None.

    The app refuses to stop a running pump while ``htd1`` is 1 or more, as the
    heater needs the pump to cool down. Unlike the others, the user can fix
    this by turning the heater off. An unreadable heater state is
    `stop_blocker`'s.
    """
    heater = _int(fields, "htd1")
    if heater is not None and heater >= 1:
        return (
            "the heater is on and needs the pump to cool down, so turn the "
            "heater off first"
        )
    return None


def started(program: RunProgram, fields: Any) -> bool:
    """Return whether the fields show the program running."""
    return is_running(program, fields) is True


def stopped(fields: Any) -> bool:
    """Return whether the fields show the pump stopped by ``6``.

    Disabled (``ifs1`` 4), idle and not turning, as the device reported it
    after a stop. Any other status, even one that is not enabled, is not
    taken as the stop.
    Any program running, priming or a speed above 0 is not stopped.
    """
    return (
        _int(fields, "ifs1") == STOPPED
        and _int(fields, "ifs2") == 0
        and _int(fields, "ifs4") == 0
    )


def enabled(fields: Any) -> bool:
    """Return whether the fields show the pump enabled again by ``5``."""
    return pump_enabled(fields) is True


def shows(value: str, fields: Any) -> bool:
    """Return whether the fields show the effect of a ``c1`` value."""
    if value == STOP:
        return stopped(fields)
    if value == ENABLE:
        return enabled(fields)
    return str(running_program(fields)) == value


def schedules(fields: Any) -> dict[int, tuple[int, int]] | None:
    """Return the scheduled programs' windows, in minutes after midnight UTC.

    Keyed by program number. Empty if the device reports no program modes,
    as then it has no schedules this can read. None if a mode is there but
    can't be read, or a scheduled program's window can't be read or isn't a
    window within a day (a start at or after its stop has not been seen).
    """
    if not isinstance(fields, dict) or not any(
        program.mode in fields for program in RUN_PROGRAMS
    ):
        return {}
    windows: dict[int, tuple[int, int]] = {}
    for program in RUN_PROGRAMS:
        mode = _int(fields, program.mode)
        if mode is None:
            return None
        if mode != SCHEDULED:
            continue
        start = _int(fields, program.start)
        stop = _int(fields, program.stop)
        if start is None or stop is None or not 0 <= start < stop <= MINUTES_PER_DAY:
            return None
        windows[program.number] = (start, stop)
    return windows


def _minutes(now: datetime) -> float:
    """Return the minutes since midnight UTC."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return (now - midnight).total_seconds() / 60


def scheduled_run(program: RunProgram, fields: Any, now: datetime) -> bool | None:
    """Return whether the program's own schedule window is open, or None.

    None if the schedules can't be read. ``now`` must be in UTC.
    """
    if (windows := schedules(fields)) is None:
        return None
    if (window := windows.get(program.number)) is None:
        return False
    return window[0] <= _minutes(now) < window[1]


def schedules_clear_at(fields: Any, now: datetime) -> datetime | None:
    """Return when no schedule window is open, from ``now`` (UTC), or None.

    Windows that overlap or meet are followed through, today's and
    tomorrow's, so a stop in one program's window holds the pump off until
    every window around it has closed. Returns ``now`` if none is open.
    """
    if (windows := schedules(fields)) is None:
        return None
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    spans = [
        (day * MINUTES_PER_DAY + start, day * MINUTES_PER_DAY + stop)
        for day in (0, 1)
        for start, stop in windows.values()
    ]
    at = _minutes(now)
    while ends := [stop for start, stop in spans if start <= at < stop]:
        at = max(ends)
    if at == _minutes(now):
        return now
    return midnight + timedelta(minutes=at) + WINDOW_MARGIN


def heater_mode(fields: Any) -> int | None:
    """Return the heater's mode field, or None if it can't be read."""
    return _int(fields, HEATER)


def heater_on(fields: Any) -> bool:
    """Return whether the heater is on, as the app reads it for a stop."""
    heater = _int(fields, HEATER)
    return heater is not None and heater >= 1


def cool_down_left(fields: Any) -> int | None:
    """Return the heater's cool-down seconds left, or None if unknown."""
    return _int(fields, COOL_DOWN)
