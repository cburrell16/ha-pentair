"""Decisions for IntelliConnect (PIF0) pump program speeds, free of Home Assistant.

An IntelliConnect drives a variable speed pump through four programs. Each
has a speed field and a field that says what the speed is measured in:

==============  ==============================================
``ifd4``-``7``  programs 1 to 4: speed
``ifd22``-``25``  programs 1 to 4: ``1`` means the speed is in rpm
==============  ==============================================

These were matched to the programs by watching the pump run each program at
the speed its field held. Only an rpm speed is read or written. Any other
value of the type field is refused, since the unit of the speed is then not
known.

A speed command writes the program's speed field, then waits for a device
report newer than the write that carries the new speed. Nothing else in the
data shows that the pump took it (the pump's actual speed only changes while
that program runs), so the reported field is the confirmation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from .relay import field_value

SET_TYPE_RPM: Final = "1"

# The IntelliFlo VSF's speed range, from Pentair's specification
MIN_RPM: Final = 450
MAX_RPM: Final = 3450


@dataclass(frozen=True)
class PumpProgram:
    """The fields of one IntelliConnect pump program."""

    number: int
    speed: str
    set_type: str


PUMP_PROGRAMS: Final = tuple(
    PumpProgram(number, speed=f"ifd{number + 3}", set_type=f"ifd{number + 21}")
    for number in range(1, 5)
)


def speed(program: PumpProgram, fields: Any) -> int | None:
    """Return the program's speed in rpm, or None if it can't be read as rpm."""
    if field_value(fields, program.set_type) != SET_TYPE_RPM:
        return None
    value = field_value(fields, program.speed)
    # isdigit alone accepts characters, and lengths, that int() rejects
    if not (value and value.isascii() and value.isdigit() and len(value) <= 5):
        return None
    return int(value)


def speed_blocker(program: PumpProgram, fields: Any) -> str | None:
    """Return why the program's speed can't be set, or None if it can."""
    set_type = field_value(fields, program.set_type)
    if set_type is None:
        return "its speed type can't be read"
    if set_type != SET_TYPE_RPM:
        return f"its speed type is {set_type!r}, not rpm"
    if speed(program, fields) is None:
        return "its speed can't be read"
    return None


def requested_rpm(value: Any) -> int | None:
    """Return the requested speed as whole rpm in range, or None if it isn't."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # NaN fails both comparisons, and a huge int is refused before any
    # conversion that would overflow
    if not MIN_RPM <= value <= MAX_RPM:
        return None
    return int(value) if value == int(value) else None
