"""Tests for the IntelliConnect relay decisions."""

from __future__ import annotations

import pytest

from custom_components.pentair_cloud import relay as r
from custom_components.pentair_cloud.relay import RELAY_1, Plan

from tests.conftest import relay_fields as fields

# Against the default 9000 to 14400 window
OUTSIDE, INSIDE, STARTING = 20000, 10000, 9000 - 30


def test_field_value_forms() -> None:
    assert r.field_value({"ra0": {"value": "3"}}, "ra0") == "3"
    assert r.field_value({"ra0": 3}, "ra0") == "3"
    assert r.field_value({"ra0": {"value": None}}, "ra0") is None
    assert r.field_value({"ra0": ["3"]}, "ra0") is None
    assert r.field_value({}, "ra0") is None
    assert r.field_value(None, "ra0") is None


@pytest.mark.parametrize(
    ("output", "expected"),
    [("0", False), ("7", True), ("-1", True), (None, None)]
    + [(bad, None) for bad in ("--7", "7.5", "", " ", "0x7", "on")],
)
def test_is_on(output: str | None, expected: bool | None) -> None:
    assert r.is_on(RELAY_1, fields(output=output)) is expected


@pytest.mark.parametrize(
    ("mode", "output", "want_on", "now", "action", "write", "expect_on"),
    [
        ("2", "0", True, OUTSIDE, "write", "3", True),
        # On by its schedule with time to spare: left to the schedule
        ("2", "7", True, INSIDE, "noop", None, None),
        ("3", "7", True, OUTSIDE, "noop", None, None),
        # The mode says on and the output is yet to follow: wait, send nothing
        ("3", "0", True, OUTSIDE, "verify", "3", True),
        ("2", "0", True, INSIDE, "verify", "2", True),
        # Scheduled on, but the schedule is over or about to end
        ("2", "7", True, 14401, "write", "3", True),
        ("2", "7", True, OUTSIDE, "write", "3", True),
        ("2", "7", True, 14399, "write", "3", True),
        ("2", "0", True, 14399, "write", "3", True),
        ("3", "7", False, OUTSIDE, "write", "2", False),
        ("3", "0", False, OUTSIDE, "write", "2", False),
        # The schedule would keep it on, or is about to turn it on
        ("3", "7", False, INSIDE, "refuse", None, None),
        ("3", "7", False, STARTING, "refuse", None, None),
        ("2", "7", False, INSIDE, "refuse", None, None),
        ("2", "0", False, INSIDE, "refuse", None, None),
        ("2", "0", False, OUTSIDE, "noop", None, None),
        ("2", "7", False, OUTSIDE, "verify", "2", False),
        # Modes that are not understood
        ("0", "0", True, OUTSIDE, "refuse", None, None),
        ("1", "7", False, OUTSIDE, "refuse", None, None),
        ("4", "0", True, OUTSIDE, "refuse", None, None),
        ("4", "0", False, OUTSIDE, "refuse", None, None),
    ],
)
def test_plan(
    mode: str,
    output: str,
    want_on: bool,
    now: int,
    action: str,
    write: str | None,
    expect_on: bool | None,
) -> None:
    planned = r.plan(RELAY_1, fields(mode, output), want_on, now)
    assert (planned.action, planned.mode, planned.expect_on) == (
        action,
        write,
        expect_on,
    )
    # Only the two understood modes are ever written
    assert planned.action != "write" or planned.mode in (r.MODE_SCHEDULE, r.MODE_ON)


def test_plan_refuses_unreadable_state() -> None:
    assert r.plan(RELAY_1, fields(mode=None), True, OUTSIDE).action == "refuse"
    assert r.plan(RELAY_1, fields(output=None), False, OUTSIDE).action == "refuse"
    assert r.plan(RELAY_1, None, True, OUTSIDE).action == "refuse"
    assert r.plan(RELAY_1, fields(output="--7"), True, OUTSIDE).action == "refuse"


@pytest.mark.parametrize(
    ("start", "stop"),
    [
        (None, "14400"),
        ("9000", None),
        ("90000", "100000"),
        ("86400", "100"),
        ("100", "86401"),
        ("x", "100"),
        # Digits to str.isdigit that int() rejects
        pytest.param("\u00b2", "100", id="superscript"),
        pytest.param("9" * 5000, "100", id="too-long"),
    ],
)
def test_unreadable_schedule(start: str | None, stop: str | None) -> None:
    """Off needs a readable schedule, on does not."""
    bad = {"start": start, "stop": stop}
    assert r.in_window(RELAY_1, fields(**bad), 20000) is None
    for mode, output in (("3", "7"), ("2", "7"), ("2", "0")):
        planned = r.plan(RELAY_1, fields(mode, output, **bad), False, 20000)
        assert planned.action == "refuse"
    assert r.plan(RELAY_1, fields("2", "0", **bad), True, 20000).action == "write"
    # Scheduled on can't be relied on when the window can't be read
    assert r.plan(RELAY_1, fields("2", "7", **bad), True, 10000).action == "write"


def test_schedule_window() -> None:
    day = fields()
    assert r.in_window(RELAY_1, day, 9000) is True
    assert r.in_window(RELAY_1, day, 14399) is True
    assert r.in_window(RELAY_1, day, 14400) is False
    assert r.in_window(RELAY_1, day, 8999) is False
    assert r.in_window(RELAY_1, day, r.DAY + 10000) is True
    assert r.seconds_until_start(RELAY_1, day, 8000) == 1000
    assert r.seconds_until_start(RELAY_1, day, 10000) == r.DAY - 1000
    assert r.seconds_until_stop(RELAY_1, day, 14399) == 1
    assert r.seconds_until_stop(RELAY_1, day, 20000) is None

    overnight = fields(start="80000", stop="3600")
    assert r.in_window(RELAY_1, overnight, 1000) is True
    assert r.in_window(RELAY_1, overnight, 85000) is True
    assert r.in_window(RELAY_1, overnight, 50000) is False
    assert r.seconds_until_stop(RELAY_1, overnight, 85000) == 5000

    to_midnight = fields(start="80000", stop="86400")
    assert r.in_window(RELAY_1, to_midnight, 85000) is True
    assert r.in_window(RELAY_1, to_midnight, 1000) is False


def test_empty_schedule_never_starts() -> None:
    empty = fields("3", "7", start="0", stop="0")
    assert r.in_window(RELAY_1, empty, 0) is False
    assert r.seconds_until_start(RELAY_1, empty, 86380) is None
    assert r.plan(RELAY_1, empty, False, 86380).action == "write"


def test_plan_margin_at_the_end_of_the_schedule() -> None:
    lagging = fields("2", "0")
    edge = 14400 - r.PLAN_MARGIN
    assert r.plan(RELAY_1, lagging, True, edge).action == "verify"
    assert r.plan(RELAY_1, lagging, True, edge + 1).action == "write"


def test_pending_write_leaves_no_noop() -> None:
    """With an unconfirmed write outstanding the requested state is written."""
    for mode, output, want_on in (
        ("2", "0", False),  # would be a noop
        ("3", "7", True),  # would be a noop
        ("3", "0", True),  # would be a verify
        ("2", "7", False),  # would be a verify
    ):
        planned = r.plan(RELAY_1, fields(mode, output), want_on, OUTSIDE, pending=True)
        assert (planned.action, planned.expect_on) == ("write", want_on)
        assert planned.mode == (r.MODE_ON if want_on else r.MODE_SCHEDULE)
    # A refusal stays a refusal
    planned = r.plan(RELAY_1, fields("2", "7"), False, INSIDE, pending=True)
    assert planned.action == "refuse"


def test_pending_write_keeps_the_schedule_on() -> None:
    """Turning on while the schedule keeps it on rewrites schedule mode, not on."""
    for output in ("7", "0"):  # would be a noop, then a verify
        planned = r.plan(RELAY_1, fields("2", output), True, INSIDE, pending=True)
        assert (planned.action, planned.mode, planned.expect_on) == (
            "write",
            r.MODE_SCHEDULE,
            True,
        )


def test_confirmed_needs_mode_and_output() -> None:
    on = Plan("write", mode="3", expect_on=True)
    off = Plan("write", mode="2", expect_on=False)
    # The cloud returns the mode before the output follows
    assert not r.confirmed(RELAY_1, on, fields("3", "0"), OUTSIDE)
    assert r.confirmed(RELAY_1, on, fields("3", "7"), OUTSIDE)
    assert r.confirmed(RELAY_1, on, fields("3", "7"), INSIDE)
    assert not r.confirmed(RELAY_1, on, fields("2", "7"), OUTSIDE)
    assert r.confirmed(RELAY_1, off, fields("2", "0"), OUTSIDE)
    assert not r.confirmed(RELAY_1, off, fields("2", "7"), OUTSIDE)
    assert not r.confirmed(RELAY_1, off, fields("2", None), OUTSIDE)
    assert not r.confirmed(RELAY_1, Plan("noop"), fields("2", "0"), OUTSIDE)


def test_confirmed_checks_the_schedule_in_each_read() -> None:
    """The schedule can be edited while a command waits."""
    off = Plan("write", mode="2", expect_on=False)
    assert r.confirmed(RELAY_1, off, fields("2", "0"), 20000)
    for start, stop in (("19000", "21000"), ("20020", "21000"), (None, "21000")):
        edited = fields("2", "0", start=start, stop=stop)
        assert not r.confirmed(RELAY_1, off, edited, 20000)

    scheduled = Plan("verify", mode="2", expect_on=True)
    assert r.confirmed(RELAY_1, scheduled, fields("2", "7"), INSIDE)
    assert not r.confirmed(RELAY_1, scheduled, fields("2", "7"), 14399)
    assert not r.confirmed(RELAY_1, scheduled, fields("2", "7"), OUTSIDE)


def test_planned_at_the_margin_can_still_be_confirmed() -> None:
    """The margin shrinks while a command waits, so confirming needs less."""
    edge = str(20000 + r.PLAN_MARGIN + 1)
    waits = (4, r.VERIFY_TIMEOUT, r.VERIFY_TIMEOUT + 25)

    scheduled = r.plan(RELAY_1, fields("2", "0", "19000", edge), True, 20000)
    assert scheduled.action == "verify"
    for wait in waits:
        after = fields("2", "7", "19000", edge)
        assert r.confirmed(RELAY_1, scheduled, after, 20000 + wait)

    off = r.plan(RELAY_1, fields("3", "7", edge, "30000"), False, 20000)
    assert (off.action, off.mode) == ("write", "2")
    after = fields("2", "0", edge, "30000")
    for wait in waits:
        assert r.confirmed(RELAY_1, off, after, 20000 + wait)
    assert not r.confirmed(RELAY_1, off, after, int(edge) - r.CONFIRM_MARGIN + 1)
    assert r.PLAN_MARGIN - r.VERIFY_TIMEOUT > r.CONFIRM_MARGIN + 25


def test_device_reports() -> None:
    now = 1_800_000_000_000
    fresh = {"online": True, "delivered": now - 1000}
    assert r.report_blocker(fresh, now) is None
    assert r.last_report(fresh) == now - 1000
    assert "offline" in r.report_blocker({"online": False, "delivered": now}, now)
    assert "offline" in r.report_blocker({"delivered": now}, now)
    assert "offline" in r.report_blocker(None, now)
    for bad in ("x", True, None, float("nan"), float("inf")):
        device = {"online": True, "delivered": bad}
        assert r.last_report(device) is None
        assert "can't be read" in r.report_blocker(device, now)
    stale = {"online": True, "delivered": now - r.STALE_REPORT * 1000 - 1}
    assert "last reported" in r.report_blocker(stale, now)

    assert r.reported_after(fresh, now - 1001)
    assert not r.reported_after(fresh, now - 1000)
    assert not r.reported_after({"online": False, "delivered": now}, 0)
    assert not r.reported_after(None, 0)
