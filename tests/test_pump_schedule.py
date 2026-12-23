"""IntelliConnect pump holds, heater handling for stops and running speed tests."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from functools import partial
import threading
from typing import Any
from unittest.mock import patch

import pytest
import requests

try:
    from pytest_homeassistant.common import mock_restore_cache_with_extra_data
except ImportError:
    from pytest_homeassistant_custom_component.common import (
        mock_restore_cache_with_extra_data,
    )

from custom_components.pentair_cloud import (
    button,
    field_control,
    number,
    pump_control,
    pump_run_control,
    relay_control,
    switch,
)
from custom_components.pentair_cloud.pump_run import (
    RUN_PROGRAMS,
    cool_down_left,
    heater_on,
    scheduled_run,
    schedules,
    schedules_clear_at,
)
from custom_components.pentair_cloud.pump_run_control import (
    DATA_RUN,
    HOLD,
    WINDOW_HOLD_MAX,
    RunState,
    _async_poll_action,
    _due,
    async_resume_schedule,
    async_run_program,
    async_set_manual_speed,
    async_set_pump_enabled,
)
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from tests.conftest import INTELLICONNECT_ID, setup_integration
from tests.test_pump_run import FakePump

QUICK_CLEAN = "switch.pool_program_3_quick_clean"
PUMP_ENABLED = "switch.pool_pump_enabled"
HELD_UNTIL = "sensor.pool_pump_held_until"
RESUME = "button.pool_resume_schedule"
SPEED_TARGET = "number.pool_pump_speed_target"
SET_SPEED = "button.pool_set_pump_speed"
FAST = {"verify_timeout": 0.3, "verify_interval": 0.01}
# The fake's clock starts at 08:00 UTC
START = datetime(2027, 1, 15, 8, 0, tzinfo=UTC)
assert START.timestamp() * 1000 == 1_800_000_000_000
# Program 3's speed and its type
SPEED_FIELDS = {"ifd6": "2850", "ifd24": "1"}
SPEED_KEYS = ("ifd4", "ifd5", "ifd6", "ifd7")


def schedule(
    modes: tuple[str, str, str, str] = ("1", "1", "1", "1"),
    windows: dict[int, tuple[int, int]] | None = None,
) -> dict[str, str]:
    """Return program mode and window fields, values as the device sends them."""
    values = {f"ifd{n - 1}": mode for n, mode in enumerate(modes, 1)}
    for n in range(1, 5):
        start, stop = (windows or {}).get(n, (0, 1))
        values[f"ifd{n + 7}"] = str(start)
        values[f"ifd{n + 11}"] = str(stop)
    return values


# Programs 1, 2 and 4 on schedules; 3 runs only when started
MANUAL_3 = schedule(("2", "2", "1", "2"))


def as_fields(values: dict[str, str]) -> dict[str, Any]:
    return {key: {"value": value, "name": key} for key, value in values.items()}


class FieldPump(FakePump):
    """A `FakePump` that also applies writes to other fields, after `delay`."""

    def __init__(self, extra: dict[str, str] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.state.update(extra or {})
        # A program speed write makes the pump prime, then go back to what it
        # ran, as an IntelliConnect was seen to
        self.primes_on_speed = False

    def update_device(self, device_id: str, fields: dict[str, str]) -> dict[str, Any]:
        result = super().update_device(device_id, fields)
        other = {key: value for key, value in fields.items() if key != "c1"}
        if other and self.write_error is None:
            at = self.read_count + self.delay
            self._effects.append((at, other))
            if self.primes_on_speed and any(k in other for k in SPEED_KEYS):
                running = {k: self.state[k] for k in ("ifs2", "ifs4")}
                self._effects.append((at, {"ifs2": "17", "ifs4": "2500"}))
                self._effects.append((at + self.priming, running))
        return result


@pytest.fixture
def client() -> FieldPump:
    return FieldPump(extra=SPEED_FIELDS, menu="3", rpm="2850")


@pytest.fixture(autouse=True)
def run_env(client: FieldPump, enable_custom_integrations: None) -> Iterator[None]:
    """Run commands on the fake's clock, with a short wait for confirmation."""
    with (
        patch.object(relay_control, "_now_ms", lambda: client.clock_ms),
        patch.object(pump_run_control, "_now_ms", lambda: client.clock_ms),
        patch.object(field_control, "_now_ms", lambda: client.clock_ms),
        patch.object(switch, "async_run_program", partial(async_run_program, **FAST)),
        patch.object(
            switch, "async_set_pump_enabled", partial(async_set_pump_enabled, **FAST)
        ),
        patch.object(
            button, "async_resume_schedule", partial(async_resume_schedule, **FAST)
        ),
        patch.object(
            button, "async_set_manual_speed", partial(async_set_manual_speed, **FAST)
        ),
        patch.object(
            number,
            "async_set_program_speed",
            partial(number.async_set_program_speed, **FAST),
        ),
        patch.object(pump_run_control, "VERIFY_TIMEOUT", FAST["verify_timeout"]),
        patch.object(pump_run_control, "VERIFY_INTERVAL", FAST["verify_interval"]),
        patch.object(
            pump_run_control,
            "async_set_program_speed",
            partial(pump_run_control.async_set_program_speed, **FAST),
        ),
        patch.object(switch.time, "time", lambda: client.clock_ms / 1000),
        patch.object(number.time, "time", lambda: client.clock_ms / 1000),
        patch.object(button.time, "time", lambda: client.clock_ms / 1000),
    ):
        yield


def _state(hass: HomeAssistant) -> RunState:
    return hass.data[DATA_RUN][INTELLICONNECT_ID]


def _commands(client: FakePump) -> list[str]:
    return [write["c1"] for write in client.writes if "c1" in write]


def _other_writes(client: FakePump) -> list[dict[str, str]]:
    return [write for write in client.writes if "c1" not in write]


async def _switch(hass: HomeAssistant, entity: str, on: bool) -> None:
    await hass.services.async_call(
        "switch",
        "turn_on" if on else "turn_off",
        {ATTR_ENTITY_ID: entity},
        blocking=True,
    )


async def _poll(hass: HomeAssistant, entry: Any) -> None:
    await entry.runtime_data.device_coordinators[0].async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)


# Decisions, from the live record's schedules


LIVE = schedule(
    ("2", "2", "1", "2"), {1: (990, 1350), 2: (150, 240), 3: (0, 1), 4: (1080, 1260)}
)


def at(hour: int, minute: int) -> datetime:
    return datetime(2027, 1, 15, hour, minute, tzinfo=UTC)


def test_schedules_read_only_scheduled_programs() -> None:
    assert schedules(as_fields(LIVE)) == {
        1: (990, 1350),
        2: (150, 240),
        4: (1080, 1260),
    }
    assert schedules(as_fields({})) == {}
    unreadable = LIVE | {"ifd1": "x"}
    assert schedules(as_fields(unreadable)) is None
    backwards = LIVE | {"ifd8": "1400"}
    assert schedules(as_fields(backwards)) is None
    # A timer program's window is not read, whatever it holds
    assert schedules(as_fields(LIVE | {"ifd10": "999", "ifd14": "1"})) is not None


def test_scheduled_run_is_the_programs_own_window() -> None:
    fields = as_fields(LIVE)
    assert scheduled_run(RUN_PROGRAMS[3], fields, at(18, 44)) is True
    assert scheduled_run(RUN_PROGRAMS[0], fields, at(18, 44)) is True
    assert scheduled_run(RUN_PROGRAMS[2], fields, at(18, 44)) is False
    assert scheduled_run(RUN_PROGRAMS[1], fields, at(12, 0)) is False
    # The stop minute is outside
    assert scheduled_run(RUN_PROGRAMS[3], fields, at(21, 0)) is False
    assert scheduled_run(RUN_PROGRAMS[3], as_fields({"ifd0": "x"}), at(18, 44)) is None


def test_overlapping_windows_hold_until_the_last_closes() -> None:
    fields = as_fields(LIVE)
    # Program 4's window sits inside program 1's: held until 22:30, plus a
    # minute
    assert schedules_clear_at(fields, at(18, 44)) == at(22, 31)
    assert schedules_clear_at(fields, at(3, 0)) == at(4, 1)
    now = at(12, 0)
    assert schedules_clear_at(fields, now) == now
    # Windows that meet at midnight are followed into the next day
    late = as_fields(schedule(("2", "2", "1", "1"), {1: (1380, 1440), 2: (0, 60)}))
    assert schedules_clear_at(late, at(23, 30)) == datetime(
        2027, 1, 16, 1, 1, tzinfo=UTC
    )
    assert schedules_clear_at(as_fields({"ifd0": "x"}), now) is None


def test_heater_and_cool_down_reads() -> None:
    assert heater_on(as_fields({"htd1": "1"}))
    assert not heater_on(as_fields({"htd1": "0"}))
    assert cool_down_left(as_fields({"htd14": "300"})) == 300
    assert cool_down_left(as_fields({})) is None


# Holds


async def test_stop_in_its_own_window_holds_until_the_windows_close(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 3 is scheduled 07:30 to 09:00, program 1 from 08:30 to 10:00
    client.state.update(schedule(("2", "1", "2", "1"), {1: (510, 600), 3: (450, 540)}))
    entry = await setup_integration(hass, client)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6"]
    assert hass.states.get(QUICK_CLEAN).state == "off"
    clear = datetime(2027, 1, 15, 10, 1, tzinfo=UTC)
    await _poll(hass, entry)
    assert hass.states.get(HELD_UNTIL).state == clear.isoformat()
    # Turning the program off again, or a poll before then, sends nothing
    await _switch(hass, QUICK_CLEAN, False)
    client.clock_ms = int(clear.timestamp() * 1000) - 60_000
    await _poll(hass, entry)
    assert _commands(client) == ["6"]
    # Once the windows have closed, a poll enables the pump
    client.clock_ms = int(clear.timestamp() * 1000)
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["6", "5"]
    assert _state(hass).owes_enable is False
    assert hass.states.get(HELD_UNTIL).state == "unknown"


def test_the_hold_is_four_hours() -> None:
    assert HOLD == 4 * 3600


async def test_stop_in_a_window_longer_than_the_hold_holds_to_its_end(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 3 is scheduled 07:30 to 16:40, longer than `HOLD` from 08:00:
    # ending the hold at 12:00 would let the schedule start it again
    client.state.update(schedule(("1", "1", "2", "1"), {3: (450, 1000)}))
    entry = await setup_integration(hass, client)
    await _switch(hass, QUICK_CLEAN, False)
    clear = datetime(2027, 1, 15, 16, 41, tzinfo=UTC)
    await _poll(hass, entry)
    assert hass.states.get(HELD_UNTIL).state == clear.isoformat()
    assert int(clear.timestamp() * 1000) > client.clock_ms + HOLD * 1000
    client.clock_ms += HOLD * 1000 + 60_000
    await _poll(hass, entry)
    assert _commands(client) == ["6"]


async def test_stop_in_windows_covering_the_day_is_held_at_most_a_day(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(schedule(("1", "1", "2", "2"), {3: (0, 720), 4: (720, 1440)}))
    await setup_integration(hass, client)
    stopped = client.clock_ms
    await _switch(hass, QUICK_CLEAN, False)
    # Set from the command's own clock, which moves a read or two on
    assert abs(_state(hass).enable_at - (stopped + WINDOW_HOLD_MAX * 1000)) <= 5000


async def test_the_held_until_sensor_says_what_the_hold_is_for(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    # Program 3 is scheduled 07:30 to 09:00: a stop in it is a schedule hold
    client.state.update(schedule(("1", "1", "2", "1"), {3: (450, 540)}))
    entry = await setup_integration(hass, client)
    assert hass.states.get(HELD_UNTIL).attributes["hold"] is None
    await _switch(hass, QUICK_CLEAN, False)
    await _poll(hass, entry)
    assert hass.states.get(HELD_UNTIL).attributes["hold"] == "schedule"
    await hass.async_block_till_done()
    saved = hass_storage["pentair_cloud.pump_run"]["data"][INTELLICONNECT_ID]
    assert saved["hold"] == "schedule"
    # Turning the pump off makes it a pump-off hold
    await _switch(hass, PUMP_ENABLED, False)
    await _poll(hass, entry)
    attrs = hass.states.get(HELD_UNTIL).attributes
    assert attrs["hold"] == "pump_off"
    assert attrs["held_since"] is not None
    # Resume ends the hold, and the kind with it
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
    )
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert hass.states.get(HELD_UNTIL).attributes["hold"] is None


async def test_a_refused_stop_keeps_the_hold_it_had(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # A pump-off hold already owed (set directly: the pump reads running, so
    # a stop is sent), then a stop in Quick clean's window that Pentair refuses
    client.state.update(schedule(("1", "1", "2", "1"), {3: (450, 540)}))
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await setup_integration(hass, client)
    state = pump_run_control._state(hass, INTELLICONNECT_ID)
    state.owes_enable = True
    state.enable_at = client.clock_ms + HOLD * 1000
    state.held_since = client.clock_ms
    state.hold = "pump_off"

    def refuse(device_id: str, fields: dict[str, str]) -> None:
        client.writes.append(fields)
        response = requests.Response()
        response.status_code = 400
        raise requests.HTTPError(response=response)

    client.update_device = refuse
    with pytest.raises(HomeAssistantError, match="nothing changed"):
        await _switch(hass, QUICK_CLEAN, False)
    assert client.writes
    assert state.hold == "pump_off"


async def test_stop_outside_its_window_enables_at_once(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 3's window is later; program 1's is open but is not the one run
    client.state.update(schedule(("2", "1", "2", "1"), {1: (450, 600), 3: (600, 700)}))
    await setup_integration(hass, client)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5"]


async def test_renewing_a_hold_shows_on_the_sensor_without_a_poll(
    hass: HomeAssistant, client: FieldPump
) -> None:
    from homeassistant.util import dt as dt_util

    entry = await setup_integration(hass, client)
    await _switch(hass, PUMP_ENABLED, False)
    await _poll(hass, entry)
    first = hass.states.get(HELD_UNTIL).state
    client.clock_ms += 3_600_000
    await _poll(hass, entry)
    await _switch(hass, PUMP_ENABLED, False)
    await hass.async_block_till_done()
    want = dt_util.utc_from_timestamp(_state(hass).enable_at / 1000).isoformat()
    assert want != first
    assert hass.states.get(HELD_UNTIL).state == want


async def test_start_refused_while_held_says_how_to_end_it(
    hass: HomeAssistant, client: FieldPump
) -> None:
    await setup_integration(hass, client)
    await _switch(hass, PUMP_ENABLED, False)
    with pytest.raises(HomeAssistantError, match="Resume schedule"):
        await _switch(hass, QUICK_CLEAN, True)


async def test_pump_off_holds_and_off_again_restarts_it(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    await _switch(hass, PUMP_ENABLED, False)
    assert _commands(client) == ["6"]
    await _poll(hass, entry)
    assert hass.states.get(PUMP_ENABLED).state == "off"
    began = client.clock_ms
    state = _state(hass)
    assert state.held_since is not None
    assert state.enable_at == state.held_since + HOLD * 1000
    attrs = hass.states.get(HELD_UNTIL).attributes
    assert attrs["held_since"] is not None
    # Off again later restarts the hold, writing nothing
    client.clock_ms += 3_600_000
    # A fresh report, or the switch is unavailable and the call is skipped
    await _poll(hass, entry)
    await _switch(hass, PUMP_ENABLED, False)
    assert _commands(client) == ["6"]
    # Set from the command's own clock, a read or two earlier
    assert 0 <= client.clock_ms + HOLD * 1000 - state.enable_at <= 5000
    # Not due a hold after the first off, due a hold after the second
    client.clock_ms = began + HOLD * 1000 + 60_000
    await _poll(hass, entry)
    assert _commands(client) == ["6"]
    client.clock_ms = state.enable_at
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["6", "5"]


async def test_pump_on_ends_the_hold(hass: HomeAssistant, client: FieldPump) -> None:
    entry = await setup_integration(hass, client)
    await _switch(hass, PUMP_ENABLED, False)
    await _poll(hass, entry)
    await _switch(hass, PUMP_ENABLED, True)
    assert _commands(client) == ["6", "5"]
    assert _state(hass).owes_enable is False
    assert _state(hass).enable_at is None
    # On while enabled sends nothing
    await _switch(hass, PUMP_ENABLED, True)
    assert _commands(client) == ["6", "5"]


async def test_a_restart_before_a_stop_is_saved_holds_the_pump_for_resume(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    # The gap left open: a stop's owed enable is saved once the command ends.
    # If Home Assistant stops before that, the restart finds nothing owed and
    # the stopped pump disabled, as after a disable in the app. It is held,
    # the held-until sensor says so, and Resume schedule enables it
    hass_storage.pop("pentair_cloud.pump_run", None)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    seen = client.clock_ms
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    await hass.async_block_till_done()
    state = _state(hass)
    assert client.writes == []
    assert state.owes_enable is True
    assert state.enable_at - seen <= HOLD * 1000 + 2000
    assert hass.states.get(HELD_UNTIL).attributes["hold"] == "pump_off"
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
    )
    assert _commands(client)[-1:] == ["5"]
    assert "6" not in _commands(client)


async def test_a_disable_in_the_app_is_held(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    seen = client.clock_ms
    await _poll(hass, entry)
    state = _state(hass)
    assert state.owes_enable is True
    assert client.writes == []
    assert state.enable_at is not None
    assert state.enable_at - seen <= HOLD * 1000 + 2000
    # Shown by the same poll, though the sensor wrote before it saw the disable
    await hass.async_block_till_done()
    assert hass.states.get(HELD_UNTIL).attributes["hold"] == "pump_off"
    # Enabled again in the app: nothing owed
    client.state.update({"ifs1": "10"})
    await _poll(hass, entry)
    assert state.owes_enable is False
    # Disabled again and left: enabled after the hold
    client.state.update({"ifs1": "4"})
    await _poll(hass, entry)
    client.clock_ms = state.enable_at
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["5"]


async def test_a_refused_held_enable_is_tried_again_later(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await _poll(hass, entry)
    client.clock_ms = _state(hass).enable_at
    original = client.update_device

    def refuse(device_id: str, fields: dict[str, str]) -> Any:
        # Pentair refuses it outright, so it did not reach the device
        client.writes.append(fields)
        response = requests.Response()
        response.status_code = 400
        raise requests.HTTPError(response=response)

    with patch.object(client, "update_device", refuse):
        await _poll(hass, entry)
        assert _commands(client) == ["5"]
        # The next polls wait before trying again
        await _poll(hass, entry)
        await _poll(hass, entry)
        assert _commands(client) == ["5"]
    # Tried again once the wait is over
    client.update_device = original
    client.clock_ms += 5 * 60_000
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["5", "5"]
    assert _state(hass).owes_enable is False


async def test_resume_stops_and_enables_now(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(schedule(("1", "1", "2", "1"), {3: (450, 540)}))
    await setup_integration(hass, client)
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
    )
    # Even within program 3's own window
    assert _commands(client) == ["6", "5"]


async def test_resume_ends_a_hold_and_idle_sends_nothing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    await _switch(hass, PUMP_ENABLED, False)
    await _poll(hass, entry)
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
    )
    assert _commands(client) == ["6", "5"]
    assert _state(hass).owes_enable is False
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
    )
    assert _commands(client) == ["6", "5"]


# The heater: never left on with the pump off. The pump running with the
# heater off is fine, so a stop with the heater on only turns the heater off.


async def test_a_stop_with_the_heater_on_turns_it_off_and_leaves_the_pump(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="turned it off and sent no stop"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _other_writes(client) == [{"htd1": "0"}]
    assert _commands(client) == []
    assert not _state(hass).owes_enable


async def test_pump_off_with_the_heater_on_turns_it_off_and_holds_nothing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="turned it off"):
        await _switch(hass, PUMP_ENABLED, False)
    # No stop waits for a poll to send
    for _ in range(3):
        client.clock_ms += 10 * 60_000
        await _poll(hass, entry)
    assert _commands(client) == []
    assert _state(hass).held_since is None


async def test_a_stop_during_the_cool_down_is_refused(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "0", "htd14": "240"})
    await setup_integration(hass, client)
    with pytest.raises(ServiceValidationError, match="cooling down .240 s left"):
        await _switch(hass, QUICK_CLEAN, False)
    with pytest.raises(ServiceValidationError, match="cooling down"):
        await _switch(hass, PUMP_ENABLED, False)
    assert client.writes == []


async def test_a_stop_after_the_cool_down_goes_through(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="turned it off"):
        await _switch(hass, QUICK_CLEAN, False)
    client.state["htd14"] = "300"
    client.clock_ms += 3 * 60_000
    await _poll(hass, entry)
    with pytest.raises(ServiceValidationError, match="cooling down"):
        await _switch(hass, QUICK_CLEAN, False)
    client.state["htd14"] = "0"
    client.clock_ms += 3 * 60_000
    await _poll(hass, entry)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5"]


async def test_a_stop_right_after_a_heater_off_is_refused(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Confirmed off, but the count has not started in the first reports
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="turned it off"):
        await _switch(hass, QUICK_CLEAN, False)
    assert client.state["htd1"] == "0"
    with pytest.raises(ServiceValidationError, match="moments ago"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == []
    client.clock_ms += 3 * 60_000
    await _poll(hass, entry)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5"]


async def test_a_stop_after_an_unconfirmed_heater_off_is_refused(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    await setup_integration(hass, client)
    client.delay = 10_000
    with pytest.raises(HomeAssistantError, match="heater off failed"):
        await _switch(hass, QUICK_CLEAN, False)
    # Pentair echoes the write: the heater reads off, the count 0
    client.state["htd1"] = "0"
    with pytest.raises(ServiceValidationError, match="moments ago"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == []


async def test_an_unconfirmed_heater_off_sends_no_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    await setup_integration(hass, client)
    client.delay = 10_000
    with pytest.raises(HomeAssistantError, match="heater off failed"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == []


async def test_resume_with_the_heater_on_is_refused_and_leaves_the_heater(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    await setup_integration(hass, client)
    with pytest.raises(ServiceValidationError, match="heater is on"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    assert client.writes == []


async def test_an_unreadable_count_with_the_heater_off_does_not_block_a_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # As before this change: a device that never reports the count stops
    client.state.update({"htd1": "0", "htd14": "?"})
    await setup_integration(hass, client)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5"]


async def test_heater_on_ends_a_hold(hass: HomeAssistant, client: FieldPump) -> None:
    entry = await setup_integration(hass, client)
    await _switch(hass, PUMP_ENABLED, False)
    await _poll(hass, entry)
    client.state.update({"htd1": "1"})
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["6", "5"]


# Manual speed: a target that sends nothing, and Set pump speed


async def _set_target(hass: HomeAssistant, value: float) -> None:
    await hass.services.async_call(
        "number",
        "set_value",
        {ATTR_ENTITY_ID: SPEED_TARGET, "value": value},
        blocking=True,
    )


async def _press_set(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: SET_SPEED}, blocking=True
    )


async def test_the_speed_target_sends_nothing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    # Before any is set, the target shows the manual program's own speed
    assert hass.states.get(SPEED_TARGET).state == "2850"
    await _set_target(hass, 3000)
    assert hass.states.get(SPEED_TARGET).state == "3000"
    assert client.writes == []


async def test_set_speed_writes_the_manual_program_then_starts_it(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 4 runs on its schedule; the manual program 3 is idle
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "3000"}]
    assert _commands(client) == ["3"]
    # The speed goes before the start, so the run starts at it
    assert client.writes.index({"ifd6": "3000"}) < client.writes.index({"c1": "3"})
    assert client.state["ifs2"] == "3"


async def test_set_speed_on_the_running_manual_program_only_writes_the_speed(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "2900"}]
    assert _commands(client) == []


async def test_set_speed_at_the_saved_speed_only_starts(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    await _set_target(hass, 2850)
    await _press_set(hass)
    assert _other_writes(client) == []
    assert _commands(client) == ["3"]


async def test_set_speed_never_writes_a_scheduled_program(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Every program runs on a schedule: there is no manual program
    client.state.update(schedule(("2", "2", "2", "2")) | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    with pytest.raises(ServiceValidationError, match="no program runs only when"):
        await _press_set(hass)
    assert client.writes == []


async def test_set_speed_refused_when_a_program_mode_is_unreadable(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 1's mode can't be read, so which is the manual one is unknown
    client.state.update(MANUAL_3 | {"ifd0": "?", "ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    with pytest.raises(ServiceValidationError, match="no program runs only when"):
        await _press_set(hass)
    assert client.writes == []


@pytest.mark.parametrize(
    ("heater", "match"),
    [
        ({"htd1": "1", "htd14": "0"}, "heater is on"),
        ({"htd1": "0", "htd14": "90"}, "cool-down"),
    ],
)
async def test_set_speed_refused_while_the_heater_needs_flow(
    hass: HomeAssistant, client: FieldPump, heater: dict[str, str], match: str
) -> None:
    # A speed write makes the pump prime, which drops the flow
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"} | heater)
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    with pytest.raises(ServiceValidationError, match=match):
        await _press_set(hass)
    assert client.writes == []


async def test_set_speed_refused_while_the_pump_is_disabled_writes_nothing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The start would be refused, so the speed is not written either
    client.state.update(MANUAL_3 | {"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    with pytest.raises(ServiceValidationError, match="disabled"):
        await _press_set(hass)
    assert client.writes == []


async def test_set_speed_reads_the_device_before_writing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    # The heater came on after the last poll
    client.state.update({"htd1": "1"})
    with pytest.raises(ServiceValidationError, match="heater is on"):
        await _press_set(hass)
    assert client.writes == []


async def test_the_speed_target_is_kept_across_a_restart(
    hass: HomeAssistant, client: FieldPump
) -> None:
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(SPEED_TARGET, "3100"),
                {
                    "native_max_value": 3450,
                    "native_min_value": 450,
                    "native_step": 5,
                    "native_unit_of_measurement": "rpm",
                    "native_value": 3100,
                },
            )
        ],
    )
    client.state.update(MANUAL_3 | {"ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    assert hass.states.get(SPEED_TARGET).state == "3100"
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "3100"}]


async def test_resume_after_set_speed_keeps_the_speed_and_stops_the_run(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    await _press_set(hass)
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
    )
    assert _commands(client) == ["3", "6", "5"]
    assert client.state["ifd6"] == "3000"


# Fifteenth review round


async def test_set_speed_waits_after_a_heater_off(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Home Assistant turned the heater off a moment ago; the reports don't
    # show its cool-down yet
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    pump_run_control._state(hass, INTELLICONNECT_ID).heater_off_at = client.clock_ms
    await _set_target(hass, 3000)
    with pytest.raises(ServiceValidationError, match="moments ago"):
        await _press_set(hass)
    assert client.writes == []


async def test_set_speed_refused_while_the_heater_is_unreadable(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955", "htd1": "?"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    with pytest.raises(ServiceValidationError, match="heater"):
        await _press_set(hass)
    assert client.writes == []


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"ifd2": "2"}, "no longer runs only when started"),
        ({"ifs1": "4", "ifs2": "0", "ifs4": "0"}, "disabled"),
        ({"ecs1": "1"}, "service mode"),
    ],
)
async def test_set_speed_rechecks_on_the_write_read(
    hass: HomeAssistant, client: FieldPump, change: dict[str, str], match: str
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    original = client.get_device
    reads = 0

    def changed(device_id: str) -> Any:
        # The button's own read passes; the write's fresh read, under the
        # speed lock, sees the change
        nonlocal reads
        reads += 1
        if reads == 2:
            client.state.update(change)
        return original(device_id)

    client.get_device = changed
    with pytest.raises(HomeAssistantError, match=match):
        await _press_set(hass)
    assert client.writes == []


# Sixteenth review round


async def test_resume_pressed_during_set_speed_wins(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    client.delay = 3  # the speed write takes a few reads to confirm
    setting = hass.async_create_task(_press_set(hass))
    # Resume is pressed while Set pump speed waits for its speed
    while not client.writes:
        await asyncio.sleep(0)
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
    )
    await setting
    # The run Set pump speed started is ended by the later Resume
    assert _commands(client) == ["3", "6", "5"]


async def test_set_speed_refused_while_a_stop_is_unconfirmed(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    await setup_integration(hass, client)
    client.ignore = {"6"}  # the device never acts on the stop
    with pytest.raises(HomeAssistantError):
        await _switch(hass, QUICK_CLEAN, False)
    client.ignore = set()
    await _set_target(hass, 3000)
    with pytest.raises(HomeAssistantError, match="stop"):
        await _press_set(hass)
    assert _other_writes(client) == []


async def test_a_target_never_set_follows_the_program_after_a_restart(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Saved before a restart, with no target set by the user
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(SPEED_TARGET, "2850"),
                {
                    "native_max_value": 3450,
                    "native_min_value": 450,
                    "native_step": 5,
                    "native_unit_of_measurement": "rpm",
                    "native_value": None,
                },
            )
        ],
    )
    # The program's speed changed while Home Assistant was stopped
    client.state.update(MANUAL_3 | {"ifd6": "3000", "ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    assert hass.states.get(SPEED_TARGET).state == "3000"


async def test_a_target_never_set_is_saved_as_unset(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    entity = hass.data["entity_components"]["number"].get_entity(SPEED_TARGET)
    assert entity.extra_restore_state_data.native_value is None
    await _set_target(hass, 3100)
    assert entity.extra_restore_state_data.native_value == 3100


# Seventeenth review round


async def test_set_speed_rechecks_the_heater_before_the_start(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    original = client.get_device

    def heater_comes_on(device_id: str) -> Any:
        # The heater comes on while the speed write is being confirmed
        if client.writes:
            client.state.update({"htd1": "1"})
        return original(device_id)

    client.get_device = heater_comes_on
    with pytest.raises(HomeAssistantError, match="heater is on"):
        await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "3000"}]
    assert _commands(client) == []


# Eighteenth review round


async def test_set_speed_on_the_running_manual_program_sends_no_start_while_it_primes(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    client.primes_on_speed = True
    client.priming = 6  # still priming when the start would read it
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "2900"}]
    assert _commands(client) == []


async def test_set_speed_start_rechecks_the_program_is_manual(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    original = client.get_device

    def made_scheduled(device_id: str) -> Any:
        # Program 3 is put on a schedule in the app during the speed write
        if client.writes:
            client.state.update({"ifd2": "2"})
        return original(device_id)

    client.get_device = made_scheduled
    with pytest.raises(HomeAssistantError, match="no longer runs only when"):
        await _press_set(hass)
    assert _commands(client) == []


async def test_only_a_timer_program_is_manual(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 1's mode is one not seen; program 3 is a timer
    client.state.update(schedule(("0", "2", "1", "2")) | {"ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "3000"}]
    assert _commands(client) == ["3"]


# Nineteenth review round


async def test_set_speed_starts_a_manual_run_that_ended_during_the_write(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    original = client.get_device

    def timer_ends(device_id: str) -> Any:
        # Program 3's timer runs out while the speed write is confirmed
        if client.writes and not _commands(client):
            client.state.update({"ifs2": "0", "ifs4": "0"})
        return original(device_id)

    client.get_device = timer_ends
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "2900"}]
    assert _commands(client) == ["3"]


async def test_set_speed_supersedes_another_start_while_the_manual_run_primes(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    client.primes_on_speed = True
    client.priming = 6
    await setup_integration(hass, client)
    # An earlier start of program 4 is on its way
    state = pump_run_control._state(hass, INTELLICONNECT_ID)
    state.unconfirmed = "4"
    state.unconfirmed_written = client.clock_ms
    await _set_target(hass, 2900)
    await _press_set(hass)
    # Program 3 is sent again, to be the latest start
    assert _commands(client) == ["3"]


async def test_set_speed_starts_the_manual_program_while_another_run_primes(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 4 runs on its schedule; the speed write to idle program 3 makes
    # the pump prime, as seen live, and program 3 must still be started
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    client.primes_on_speed = True
    client.priming = 6
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "2900"}]
    assert _commands(client) == ["3"]


# Hostile critic round 1


async def test_set_speed_not_started_when_the_speed_changed_after_the_write(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    original = pump_run_control.async_set_program_speed

    async def changed_elsewhere(*args: Any, **kwargs: Any) -> None:
        await original(*args, **kwargs)
        # Program 3's own speed number is moved once Set's write has landed
        client.state.update({"ifd6": "2600"})

    with (
        patch.object(pump_run_control, "async_set_program_speed", changed_elsewhere),
        pytest.raises(HomeAssistantError, match="speed was changed"),
    ):
        await _press_set(hass)
    assert _commands(client) == []


# Twentieth review round


async def test_set_speed_starts_when_another_program_took_over_before_the_write(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    client.primes_on_speed = True
    client.priming = 6
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    original = client.get_device
    reads = []

    def app_starts_4(device_id: str) -> Any:
        # Program 4 is started in the app after Set's first read
        reads.append(True)
        if len(reads) == 2:
            client.state.update({"ifs2": "4", "ifs4": "2955"})
        return original(device_id)

    client.get_device = app_starts_4
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "2900"}]
    assert _commands(client) == ["3"]


async def test_set_speed_finds_a_renamed_target(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    registry = er.async_get(hass)
    registry.async_update_entity(SPEED_TARGET, new_entity_id="number.renamed_target")
    await hass.async_block_till_done()
    await hass.services.async_call(
        "number",
        "set_value",
        {ATTR_ENTITY_ID: "number.renamed_target", "value": 3100},
        blocking=True,
    )
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "3100"}]
    assert _commands(client) == ["3"]


async def test_set_speed_refuses_with_the_target_disabled(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    er.async_get(hass).async_update_entity(
        SPEED_TARGET, disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError):
        await _press_set(hass)
    assert client.writes == []


# Twenty-first review round


async def test_set_speed_starts_when_another_program_takes_over_in_the_prime(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    client.primes_on_speed = True
    client.priming = 6
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    original = client.update_device

    def app_starts_4(device_id: str, fields: dict[str, str]) -> Any:
        result = original(device_id, fields)
        if "ifd6" in fields:
            # Program 4 is started in the app while the speed write primes:
            # the prime ends on program 4
            client._effects.append(
                (client.read_count + client.priming + 1, {"ifs2": "4", "ifs4": "2955"})
            )
        return result

    client.update_device = app_starts_4
    await _press_set(hass)
    assert _commands(client) == ["3"]


async def test_set_speed_sends_no_start_while_the_prime_never_ends(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    client.primes_on_speed = True
    client.priming = 10_000
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    with pytest.raises(HomeAssistantError, match="still priming"):
        await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "2900"}]
    assert _commands(client) == []


async def test_set_speed_waits_for_a_prime_that_shows_late(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    original = client.update_device

    def late_prime(device_id: str, fields: dict[str, str]) -> Any:
        result = original(device_id, fields)
        if "ifd6" in fields:
            # The prime shows only some reports after the speed, and
            # program 4, started in the app meanwhile, runs after it
            at = client.read_count + client.delay + 12
            client._effects.append((at, {"ifs2": "17", "ifs4": "2500"}))
            client._effects.append((at + 3, {"ifs2": "4", "ifs4": "2955"}))
        return result

    client.update_device = late_prime
    # The prime grace is min(PRIME_SHOW_GRACE, verify_timeout) of real time:
    # long enough here that the 12 reads before the prime fit in it even on a
    # loaded machine
    slow = partial(async_set_manual_speed, verify_timeout=3.0, verify_interval=0.01)
    with patch.object(button, "async_set_manual_speed", slow):
        await _press_set(hass)
    assert _commands(client) == ["3"]


async def test_set_speed_sends_no_start_when_the_app_started_it_before_the_write(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "0", "ifs4": "0"})  # idle
    client.primes_on_speed = True
    client.priming = 6
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    original = client.get_device
    reads = []

    def app_starts_3(device_id: str) -> Any:
        # Program 3 is started in the app after Set's first read
        reads.append(True)
        if len(reads) == 2:
            client.state.update({"ifs2": "3", "ifs4": "2850"})
        return original(device_id)

    client.get_device = app_starts_3
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "2900"}]
    assert _commands(client) == []


# Twenty-second review round


async def test_set_speed_at_the_running_speed_does_not_wait(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    await setup_integration(hass, client)
    await _set_target(hass, 2850)
    waited = []
    original = pump_run_control._async_wait_primed

    async def record(*args: Any, **kwargs: Any) -> None:
        waited.append(True)
        await original(*args, **kwargs)

    with patch.object(pump_run_control, "_async_wait_primed", record):
        await _press_set(hass)
    assert client.writes == []
    assert waited == []


async def test_set_speed_waits_when_an_earlier_speed_write_forces_a_write(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    client.primes_on_speed = True
    client.priming = 6
    await setup_integration(hass, client)
    # An earlier write of 2900 to program 3's speed is not confirmed, so the
    # target 2850 is written again even though the speed reads 2850
    speed_state = hass.data.setdefault(pump_control.DATA_PROGRAMS, {}).setdefault(
        (INTELLICONNECT_ID, 3), pump_control.ProgramState()
    )
    speed_state.unconfirmed = 2900
    speed_state.unconfirmed_since = client.clock_ms
    speed_state.unconfirmed_written = client.clock_ms
    await _set_target(hass, 2850)
    await _press_set(hass)
    assert _other_writes(client) == [{"ifd6": "2850"}]
    assert _commands(client) == []


# Twenty-third review round


async def test_set_speed_does_not_wait_out_a_prime_over_before_the_wait(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    client.primes_on_speed = True
    client.priming = 1  # over while the write is confirmed
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    reads = []
    original = pump_run_control._async_wait_primed

    async def counted(*args: Any, **kwargs: Any) -> None:
        before = client.read_count
        await original(*args, **kwargs)
        reads.append(client.read_count - before)

    with (
        patch.object(pump_run_control, "PRIME_SHOW_GRACE", 0.03),
        patch.object(pump_run_control, "_async_wait_primed", counted),
    ):
        await _press_set(hass)
    assert _commands(client) == []
    # Ended at the grace, not the 0.3 s timeout (about 30 reads)
    assert reads and reads[0] < 15


# Twenty-fourth review round


async def test_set_speed_sends_no_start_into_a_prime_after_the_grace(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3)  # program 3 runs at 2850
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    original_wait = pump_run_control._async_wait_primed

    async def then_primes(*args: Any, **kwargs: Any) -> None:
        await original_wait(*args, **kwargs)
        # The prime shows only after the grace, on the start's own read
        client.state.update({"ifs2": "17", "ifs4": "2500"})

    with (
        patch.object(pump_run_control, "PRIME_SHOW_GRACE", 0.03),
        patch.object(pump_run_control, "_async_wait_primed", then_primes),
        pytest.raises(HomeAssistantError, match="priming"),
    ):
        await _press_set(hass)
    assert _commands(client) == []


# Twenty-fifth review round


async def test_set_speed_waits_out_a_prime_of_the_manual_program_itself(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 3 was started already and is priming: its speed is the target,
    # so nothing is written, and a start would only prime it again
    client.state.update(MANUAL_3 | {"ifs2": "17", "ifs4": "2500"})
    await setup_integration(hass, client)
    await _set_target(hass, int(client.state["ifd6"]))
    client._effects.append((client.read_count + 3, {"ifs2": "3", "ifs4": "2850"}))
    await _press_set(hass)
    assert _commands(client) == []


async def test_set_speed_starts_after_a_prime_of_another_program(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "17", "ifs4": "2500"})
    await setup_integration(hass, client)
    await _set_target(hass, int(client.state["ifd6"]))
    # The prime was program 4's, which runs after it
    client._effects.append((client.read_count + 3, {"ifs2": "4", "ifs4": "2955"}))
    await _press_set(hass)
    assert _commands(client) == ["3"]


async def test_set_speed_sends_no_start_while_an_earlier_prime_never_ends(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "17", "ifs4": "2500"})
    await setup_integration(hass, client)
    await _set_target(hass, int(client.state["ifd6"]))
    with pytest.raises(HomeAssistantError, match="still priming"):
        await _press_set(hass)
    assert _commands(client) == []


async def test_set_speed_writes_then_waits_out_an_earlier_prime(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # A new speed while program 3 primes: written, then the prime waited out
    client.state.update(MANUAL_3 | {"ifs2": "17", "ifs4": "2500"})
    await setup_integration(hass, client)
    await _set_target(hass, 2900)
    client._effects.append((client.read_count + 6, {"ifs2": "3", "ifs4": "2900"}))
    await _press_set(hass)
    assert client.state["ifd6"] == "2900"
    assert _commands(client) == []


async def test_set_speed_ends_the_wait_once_an_earlier_prime_is_over(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "17", "ifs4": "2500"})
    await setup_integration(hass, client)
    await _set_target(hass, int(client.state["ifd6"]))
    reads = []
    original = pump_run_control._async_wait_primed

    async def counted(*args: Any, **kwargs: Any) -> None:
        # The earlier prime ends, program 3 running, before the wait reads
        client.state.update({"ifs2": "3", "ifs4": "2850"})
        before = client.read_count
        await original(*args, **kwargs)
        reads.append(client.read_count - before)

    with patch.object(pump_run_control, "_async_wait_primed", counted):
        await _press_set(hass)
    assert _commands(client) == []
    # Ended on the first report, not at the grace (about 30 reads)
    assert reads == [1]


async def test_set_speed_sends_no_start_into_a_prime_after_an_earlier_one(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "17", "ifs4": "2500"})
    await setup_integration(hass, client)
    await _set_target(hass, int(client.state["ifd6"]))
    original = pump_run_control._async_wait_primed

    async def primes_again(*args: Any, **kwargs: Any) -> None:
        # The earlier prime ends, then the pump primes again before the start
        client.state.update({"ifs2": "0", "ifs4": "0"})
        await original(*args, **kwargs)
        client.state.update({"ifs2": "17", "ifs4": "2500"})

    with (
        patch.object(pump_run_control, "_async_wait_primed", primes_again),
        pytest.raises(HomeAssistantError, match="priming again"),
    ):
        await _press_set(hass)
    assert _commands(client) == []


async def test_speed_target_refuses_a_fractional_speed(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    with pytest.raises(ServiceValidationError, match="whole number"):
        await _set_target(hass, 3000.9)
    assert hass.states.get(SPEED_TARGET).state == "3000"
    assert _commands(client) == []


async def test_set_speed_not_started_while_another_speed_write_is_pending(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    original = pump_run_control.async_set_program_speed

    async def other_write_pending(*args: Any, **kwargs: Any) -> None:
        await original(*args, **kwargs)
        # Program 3's own speed number sent 2600, not yet confirmed
        speed_state = hass.data[pump_control.DATA_PROGRAMS][(INTELLICONNECT_ID, 3)]
        speed_state.unconfirmed = 2600
        speed_state.unconfirmed_since = client.clock_ms
        speed_state.unconfirmed_written = client.clock_ms

    with (
        patch.object(pump_run_control, "async_set_program_speed", other_write_pending),
        pytest.raises(HomeAssistantError, match="still pending"),
    ):
        await _press_set(hass)
    assert _commands(client) == []


async def test_set_speed_not_started_while_another_speed_write_holds_the_lock(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(MANUAL_3 | {"ifs2": "4", "ifs4": "2955"})
    await setup_integration(hass, client)
    await _set_target(hass, 3000)
    original = pump_run_control.async_set_program_speed
    held: list[asyncio.Lock] = []

    async def other_write_waiting(*args: Any, **kwargs: Any) -> None:
        await original(*args, **kwargs)
        # Program 3's own speed number holds the lock, its write not yet sent
        lock = hass.data[pump_control.DATA_PROGRAMS][(INTELLICONNECT_ID, 3)].lock
        await lock.acquire()
        held.append(lock)

    try:
        with (
            patch.object(
                pump_run_control, "async_set_program_speed", other_write_waiting
            ),
            pytest.raises(HomeAssistantError, match="still pending"),
        ):
            await _press_set(hass)
    finally:
        for lock in held:
            lock.release()
    assert held
    assert _commands(client) == []


# Restarts


async def test_a_saved_hold_is_kept_across_a_restart(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    due = client.clock_ms + 600_000
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {
            INTELLICONNECT_ID: {
                "owes_enable": True,
                "owes_after": client.clock_ms - 60_000,
                "enable_at": due,
                "held_since": client.clock_ms - 120_000,
                "hold": "pump_off",
                # From an earlier version: ignored
                "speed_restore": {"3": [2850, [3000]]},
            }
        },
    }
    entry = await setup_integration(hass, client)
    state = _state(hass)
    # Its own hold, not a new one from seeing the pump disabled
    assert state.enable_at == due
    assert hass.states.get(HELD_UNTIL).attributes["hold"] == "pump_off"
    await _poll(hass, entry)
    assert _commands(client) == []
    client.clock_ms = due
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["5"]


@pytest.mark.parametrize("saved_hold", [None, "maintenance", 3])
async def test_a_saved_hold_of_no_known_kind_reads_as_unknown(
    hass: HomeAssistant,
    client: FieldPump,
    hass_storage: dict[str, Any],
    saved_hold: Any,
) -> None:
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    item: dict[str, Any] = {
        "owes_enable": True,
        "owes_after": client.clock_ms - 60_000,
        "enable_at": client.clock_ms + 600_000,
        "held_since": client.clock_ms - 120_000,
    }
    if saved_hold is not None:
        item["hold"] = saved_hold
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {INTELLICONNECT_ID: item},
    }
    await setup_integration(hass, client)
    attrs = hass.states.get(HELD_UNTIL).attributes
    # Still held, but not said to be a pump-off hold
    assert attrs["held_since"] is not None
    assert attrs["hold"] is None


async def test_a_heater_off_is_remembered_across_a_restart(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    await setup_integration(hass, client)
    original = client.update_device

    during: list[Any] = []

    def refuse(device_id: str, fields: dict[str, str]) -> Any:
        # Saved while the heater write is still on its way, as a restart
        # then must not lose it
        threading.Event().wait(0.3)
        entry = hass_storage.get("pentair_cloud.pump_run", {})
        during.append(entry.get("data", {}).get(INTELLICONNECT_ID, {}))
        client.writes.append(fields)
        response = requests.Response()
        response.status_code = 400
        raise requests.HTTPError(response=response)

    client.update_device = refuse
    with pytest.raises(HomeAssistantError):
        await _switch(hass, QUICK_CLEAN, False)
    client.update_device = original
    await hass.async_block_till_done()
    assert during and during[0].get("heater_off_at") is not None
    saved = hass_storage["pentair_cloud.pump_run"]["data"][INTELLICONNECT_ID]
    assert saved["heater_off_at"] is not None
    assert saved["heater_off_at"] == _state(hass).heater_off_at
    assert saved["heater_off_report"] is not None


async def test_a_saved_heater_off_refuses_a_stop_after_a_restart(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    # Pentair already echoes the heater off, with no cool-down count yet
    client.state.update({"htd1": "0", "htd14": "0"})
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {INTELLICONNECT_ID: {"heater_off_at": client.clock_ms}},
    }
    await setup_integration(hass, client)
    with pytest.raises(ServiceValidationError, match="moments ago"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == []


# Cool-down waits, after review


async def test_resume_refused_while_a_stop_is_unconfirmed(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"ifs2": "0", "ifs4": "0"})  # idle, enabled
    entry = await setup_integration(hass, client)
    # The stop reaches the device only much later
    client.ignore = {"6"}
    with pytest.raises(HomeAssistantError):
        await _switch(hass, PUMP_ENABLED, False)
    await _poll(hass, entry)
    with pytest.raises(HomeAssistantError, match="not confirmed"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    # The late stop arrives: the pump-off hold stands, and ends in an enable
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["6"]
    client.clock_ms += HOLD * 1000
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["6", "5"]


async def test_an_owed_enable_with_no_time_is_sent(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await _poll(hass, entry)
    state = _state(hass)
    state.enable_at = None
    state.held_since = None
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["5"]


# Second review round


async def test_an_unconfirmed_pump_on_is_retried_not_held(
    hass: HomeAssistant, client
) -> None:
    entry = await setup_integration(hass, client)
    await _switch(hass, PUMP_ENABLED, False)
    await _poll(hass, entry)
    assert _commands(client) == ["6"]
    # The enable is dropped by the device this time
    client.ignore = {"5"}
    with pytest.raises(HomeAssistantError, match="tries again shortly"):
        await _switch(hass, PUMP_ENABLED, True)
    client.ignore = set()
    # 20 minutes later: the unconfirmed enable has expired
    for _ in range(6):
        client.clock_ms += 5 * 60_000
        await _poll(hass, entry)
    assert _commands(client) == ["6", "5", "5"], "enable never retried; still held"


async def test_a_refused_pump_on_waits_before_a_poll_retries(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await _poll(hass, entry)
    original = client.update_device

    def refuse(device_id: str, fields: dict[str, str]) -> Any:
        client.writes.append(fields)
        response = requests.Response()
        response.status_code = 400
        raise requests.HTTPError(response=response)

    with (
        patch.object(client, "update_device", refuse),
        pytest.raises(HomeAssistantError, match="tries again shortly"),
    ):
        await _switch(hass, PUMP_ENABLED, True)
    client.update_device = original
    assert _commands(client) == ["5"]
    # Not straight away
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["5"]
    # Once the wait is over
    client.clock_ms += 5 * 60_000
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["5", "5"]


# Fifth review round


async def test_resume_supersedes_a_start_still_on_its_way(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"ifs2": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    client.ignore = {"3"}
    with pytest.raises(HomeAssistantError):
        await _switch(hass, QUICK_CLEAN, True)
    client.ignore = set()
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
    )
    assert _commands(client) == ["3", "6", "5"]


# Seventh review round: an action a poll queued is checked again once it runs


async def test_a_queued_enable_does_not_end_a_renewed_hold(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    await _switch(hass, PUMP_ENABLED, False)
    await _poll(hass, entry)
    assert _commands(client) == ["6"]
    client.clock_ms += HOLD * 1000 + 60_000
    coordinator = entry.runtime_data.device_coordinators[0]
    state = _state(hass)
    # A fresh report, with polls kept from starting anything themselves
    state.starting = True
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    # A poll decided the enable is due; before it runs, the pump is turned
    # off again, which renews the hold
    assert _due(state, coordinator.get_device_data()) == ("enable",)
    await _switch(hass, PUMP_ENABLED, False)
    state.starting = False
    await _async_poll_action(hass, coordinator, state, ("enable",))
    assert _commands(client) == ["6"]
    assert state.enable_at > client.clock_ms + (HOLD - 60) * 1000


async def test_a_dropped_enable_is_sent_again_for_the_heater(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    await _switch(hass, PUMP_ENABLED, False)
    await _poll(hass, entry)
    client.ignore = {"5"}
    with pytest.raises(HomeAssistantError):
        await _switch(hass, PUMP_ENABLED, True)
    client.ignore = set()
    client.state["htd1"] = "1"  # the heater, turned on in the app
    client.clock_ms += 60_000
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["6", "5", "5"]


# Holds and the heater


async def test_a_hold_is_refused_while_the_heater_needs_the_pump(
    hass: HomeAssistant, client: FieldPump
) -> None:
    await setup_integration(hass, client)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0", "htd1": "1"})
    with pytest.raises(ServiceValidationError, match="heater is on"):
        await hass.services.async_call(
            "switch",
            "turn_off",
            {ATTR_ENTITY_ID: PUMP_ENABLED},
            blocking=True,
        )
    assert _state(hass).held_since is None


# Tenth review round


async def test_an_entry_set_up_meanwhile_waits_for_the_saved_state(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {"other-device": {"heater_off_at": 123}},
    }
    from homeassistant.helpers.storage import Store

    original = Store.async_load
    release = asyncio.Event()

    async def slow(self: Store) -> Any:
        await release.wait()
        return await original(self)

    with patch.object(Store, "async_load", slow):
        first = hass.async_create_task(pump_run_control.async_load_states(hass))
        second = hass.async_create_task(pump_run_control.async_load_states(hass))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not second.done()
        release.set()
        await first
        await second
    assert hass.data[pump_run_control.DATA_RUN]["other-device"].heater_off_at == 123


async def test_a_refused_enable_with_the_heater_on_waits_before_a_poll_retries(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0", "htd1": "1"})
    original = client.update_device

    def refuse(device_id: str, fields: dict[str, str]) -> Any:
        client.writes.append(fields)
        response = requests.Response()
        response.status_code = 400
        raise requests.HTTPError(response=response)

    client.update_device = refuse
    entry = await setup_integration(hass, client)
    client.writes.clear()
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "switch", "turn_on", {ATTR_ENTITY_ID: PUMP_ENABLED}, blocking=True
        )
    client.update_device = original
    sent = len(_commands(client))
    client.clock_ms += 60_000
    await _poll(hass, entry)
    assert len(_commands(client)) == sent
    client.clock_ms += 5 * 60_000
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client)[-1] == "5"


async def test_a_saved_heater_off_ahead_of_now_is_taken_as_now(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {
            INTELLICONNECT_ID: {"heater_off_at": client.clock_ms + 30 * 86_400_000}
        },
    }
    await setup_integration(hass, client)
    # Taken as now: the wait still applies, but only from now
    assert _state(hass).heater_off_at is not None
    assert _state(hass).heater_off_at <= client.clock_ms


# Eleventh review round


async def test_a_failed_load_of_the_saved_state_is_tried_again(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    from homeassistant.helpers.storage import Store

    with (
        patch.object(Store, "async_load", side_effect=OSError("disk")),
        pytest.raises(OSError),
    ):
        await pump_run_control.async_load_states(hass)
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {"other-device": {"held_since": 5}},
    }
    await pump_run_control.async_load_states(hass)
    assert hass.data[pump_run_control.DATA_RUN]["other-device"].held_since == 5


# Twelfth review round


async def test_a_stop_right_after_a_heater_off_waits_on_a_clock_running_ahead(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.report_age_ms = -180_000  # Pentair's report clock 3 minutes ahead
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="turned it off"):
        await _switch(hass, QUICK_CLEAN, False)
    client.clock_ms += 10_000
    await _poll(hass, entry)
    with pytest.raises(ServiceValidationError, match="moments ago"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == []
    client.clock_ms += 3 * 60_000
    await _poll(hass, entry)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5"]


async def test_a_saved_heater_off_report_time_is_used_after_a_restart(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    client.report_age_ms = -180_000  # Pentair's report clock 3 minutes ahead
    client.state.update({"htd1": "0", "htd14": "0"})
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {
            INTELLICONNECT_ID: {
                "heater_off_at": client.clock_ms - 10_000,
                "heater_off_report": client.clock_ms + 170_000,
            }
        },
    }
    await setup_integration(hass, client)
    with pytest.raises(ServiceValidationError, match="moments ago"):
        await _switch(hass, QUICK_CLEAN, False)


async def test_the_heater_on_a_disabled_pump_is_enabled_despite_an_unconfirmed_start(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"ifs2": "0", "ifs4": "0", "htd1": "0", "htd14": "0"})
    entry = await setup_integration(hass, client)
    client.ignore = {"3"}
    with pytest.raises(HomeAssistantError):
        await _switch(hass, QUICK_CLEAN, True)
    client.ignore = set()
    # In the app: the pump disabled, then the heater turned on
    client.state.update({"ifs1": "4", "htd1": "1"})
    client.clock_ms += 60_000
    await _poll(hass, entry)
    assert _commands(client) == ["3", "5"]
    assert client.state["ifs1"] == "10"


# Thirteenth review round


async def test_a_lagging_last_report_does_not_shorten_the_heater_wait(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    # The last report read at the heater-off is 170 s old
    client.report_age_ms = 170_000
    # No report newer than the write comes in its wait, so it is unconfirmed
    with pytest.raises(HomeAssistantError, match="heater"):
        await _switch(hass, QUICK_CLEAN, False)
    client.report_age_ms = 0
    client.clock_ms += 5_000
    await _poll(hass, entry)
    with pytest.raises(ServiceValidationError, match="moments ago"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == []
    # Counted from the first report made after the write
    client.clock_ms += 2 * 60_000
    await _poll(hass, entry)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5"]


async def test_a_heater_off_is_refused_in_service_mode_on_the_write_read(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    await setup_integration(hass, client)
    original = client.get_device
    reads = 0

    def service(device_id: str) -> Any:
        # The stop's own read is clear; the heater write's fresh read finds
        # service mode
        nonlocal reads
        reads += 1
        if reads == 2:
            client.state["ecs1"] = "1"
        return original(device_id)

    client.get_device = service
    with pytest.raises(HomeAssistantError, match="service mode"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _other_writes(client) == []
    assert client.state["htd1"] == "1"


async def test_the_heater_wait_counts_from_the_first_report_after_the_write(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    # The device reports nothing new from the heater-off for 150 s, so the
    # write goes unconfirmed, then reports again
    client.reports = False
    with pytest.raises(HomeAssistantError, match="heater"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _state(hass).heater_off_seen is None
    client.clock_ms += 150_000
    await _poll(hass, entry)
    client.reports = True
    client.clock_ms += 10_000
    await _poll(hass, entry)
    seen = _state(hass).heater_off_seen
    assert seen is not None
    await hass.async_block_till_done()
    # Saved too
    assert (
        hass_storage["pentair_cloud.pump_run"]["data"][INTELLICONNECT_ID][
            "heater_off_seen"
        ]
        == seen
    )
    # 3 minutes since the write, but only 20 s of reports since the first
    # made after it
    client.clock_ms += 20_000
    with pytest.raises(ServiceValidationError, match="moments ago"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == []


async def test_a_saved_heater_off_report_waits_for_a_newer_report_after_a_restart(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    client.state.update({"htd1": "0", "htd14": "0"})
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {
            INTELLICONNECT_ID: {
                "heater_off_at": client.clock_ms - 300_000,
                "heater_off_report": client.clock_ms - 300_000,
            }
        },
    }
    await setup_integration(hass, client)
    # No report after the write was seen before the restart: the first one
    # seen now starts the wait
    with pytest.raises(ServiceValidationError, match="moments ago"):
        await _switch(hass, QUICK_CLEAN, False)


async def test_a_saved_first_report_after_a_heater_off_is_used_after_a_restart(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    client.state.update({"htd1": "0", "htd14": "0"})
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {
            INTELLICONNECT_ID: {
                "heater_off_at": client.clock_ms - 300_000,
                "heater_off_report": client.clock_ms - 300_000,
                "heater_off_seen": client.clock_ms - 180_000,
            }
        },
    }
    await setup_integration(hass, client)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5"]


# Fourteenth review round


async def test_the_heater_on_a_disabled_pump_is_enabled_despite_an_unconfirmed_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    # No report newer than the stop's cutoff comes, so it stays unconfirmed
    client.reports = False
    with pytest.raises(HomeAssistantError):
        await _switch(hass, PUMP_ENABLED, False)
    assert _state(hass).unconfirmed == "6"
    # The pump reads disabled, and the heater is turned on in the app
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0", "htd1": "1"})
    client.clock_ms += 60_000
    await _poll(hass, entry)
    assert _commands(client)[-1] == "5"


async def test_a_poll_enable_is_checked_on_its_own_read(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0", "htd1": "0"})
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    assert _state(hass).owes_enable  # held for `HOLD`
    client.state["htd1"] = "1"
    original_read = client.get_device
    original_write = client.update_device
    reads = 0
    last_read: list[str] = []
    at_write: list[str] = []

    def read(device_id: str) -> Any:
        # The heater is turned off in the app after the poll's first two reads
        nonlocal reads
        reads += 1
        if reads == 3:
            client.state["htd1"] = "0"
        last_read[:] = [client.state["htd1"]]
        return original_read(device_id)

    def write(device_id: str, fields: dict[str, str]) -> Any:
        at_write.append(last_read[0])
        return original_write(device_id, fields)

    client.get_device = read
    client.update_device = write
    client.clock_ms += 30_000
    await _poll(hass, entry)
    # An enable for the heater is sent only on a last read that shows it on
    assert at_write in ([], ["1"])


async def test_a_pentair_clock_corrected_back_does_not_hold_the_heater_wait(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.report_age_ms = -86_400_000  # a day ahead
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="turned it off"):
        await _switch(hass, QUICK_CLEAN, False)
    client.report_age_ms = 0  # corrected
    client.clock_ms += 5 * 60_000
    await _poll(hass, entry)
    with pytest.raises(ServiceValidationError, match="moments ago"):
        await _switch(hass, QUICK_CLEAN, False)
    client.clock_ms += 6 * 60_000
    await _poll(hass, entry)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5"]


async def test_a_heater_off_time_ahead_of_a_stepped_back_clock_is_taken_as_now(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="turned it off"):
        await _switch(hass, QUICK_CLEAN, False)
    # Home Assistant's clock steps back an hour; the device's does not
    with patch.object(pump_run_control, "_now_ms", lambda: client.clock_ms - 3_600_000):
        client.clock_ms += 3 * 60_000
        await _poll(hass, entry)
        with pytest.raises(ServiceValidationError, match="moments ago"):
            await _switch(hass, QUICK_CLEAN, False)
        client.clock_ms += 11 * 60_000
        await _poll(hass, entry)
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5"]


# A stop Home Assistant may have cut off: a saved stop start flags the hold
# that follows, and changes nothing that is sent

STORE = "pentair_cloud.pump_run"


def _saved(hass_storage: dict[str, Any]) -> dict[str, Any]:
    return hass_storage[STORE]["data"][INTELLICONNECT_ID]


def _seed(hass_storage: dict[str, Any], **item: Any) -> None:
    hass_storage[STORE] = {
        "version": 1,
        "key": STORE,
        "data": {INTELLICONNECT_ID: item},
    }


async def test_a_stop_saves_its_start_but_not_its_enable_until_it_ends(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    entered, release = threading.Event(), threading.Event()
    original = client.update_device

    def held(device_id: str, fields: dict[str, str]) -> Any:
        if fields.get("c1") == "6":
            entered.set()
            release.wait(5)
        return original(device_id, fields)

    with patch.object(client, "update_device", held):
        task = hass.async_create_task(_switch(hass, QUICK_CLEAN, False))
        try:
            assert await hass.async_add_executor_job(entered.wait, 5)
            for _ in range(200):
                if hass_storage.get(STORE) and _saved(hass_storage)["stop_started"]:
                    break
                await asyncio.sleep(0.01)
            saved = _saved(hass_storage)
            # The start is on disk while the stop goes out; its owed enable
            # is not, though it is set in memory
            assert saved["stop_started"] == client.clock_ms
            assert _state(hass).owes_enable is True
            assert saved["owes_enable"] is False
            assert saved["held_since"] is None
            # Nor does any other save while the stop is unconfirmed
            pump_run_control._async_save(hass)
            await hass.async_block_till_done()
            for _ in range(20):
                await asyncio.sleep(0.01)
            assert _saved(hass_storage)["owes_enable"] is False
        finally:
            release.set()
        await task
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _commands(client) == ["6", "5"]
    # The save when the command ends lands last, and clears the start
    saved = _saved(hass_storage)
    assert saved["stop_started"] is None
    assert saved["owes_enable"] is False
    assert _state(hass).stop_started is None


async def test_a_running_command_saves_another_devices_owed_fields_as_settled(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    entry = await setup_integration(hass, client)
    # Another pump mid-stop: its enable set in memory, not yet confirmed
    other = RunState(owes_enable=True, owes_after=1, held_since=2, hold="pump_off")
    other.settled = (False, None, None, None, None, None)
    hass.data.setdefault(DATA_RUN, {})["other-device"] = other
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await _poll(hass, entry)
    saved = hass_storage[STORE]["data"]["other-device"]
    assert saved["owes_enable"] is False
    assert saved["held_since"] is None
    # This pump's own hold, from no command, is saved as it is
    assert _saved(hass_storage)["owes_enable"] is True


async def test_a_restart_after_a_cut_off_stop_flags_the_hold_and_sends_nothing(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    _seed(hass_storage, owes_enable=False, stop_started=client.clock_ms - 30_000)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    state = _state(hass)
    attributes = hass.states.get(HELD_UNTIL).attributes
    assert attributes["hold"] == "pump_off"
    assert attributes["interrupted"] is True
    assert state.stop_started is None
    assert client.writes == []
    # The same hold as a disable in the app: enabled once it ends
    client.clock_ms = state.enable_at
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["5"]
    assert hass.states.get(HELD_UNTIL).attributes["interrupted"] is False


async def test_resume_ends_an_interrupted_hold(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    _seed(hass_storage, stop_started=client.clock_ms - 30_000)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    assert hass.states.get(HELD_UNTIL).attributes["interrupted"] is True
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
    )
    assert _commands(client)[-1:] == ["5"]
    assert hass.states.get(HELD_UNTIL).attributes["interrupted"] is False


async def test_a_saved_stop_start_with_the_pump_enabled_flags_nothing(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    _seed(hass_storage, stop_started=client.clock_ms - 30_000)
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    state = _state(hass)
    assert state.stop_started is None
    assert state.owes_enable is False
    assert hass.states.get(HELD_UNTIL).attributes["interrupted"] is False
    assert client.writes == []


@pytest.mark.parametrize("first", ["turning", "stale"])
async def test_a_saved_stop_start_waits_for_a_report_that_settles_it(
    hass: HomeAssistant,
    client: FieldPump,
    hass_storage: dict[str, Any],
    first: str,
) -> None:
    _seed(hass_storage, stop_started=client.clock_ms - 30_000)
    if first == "turning":
        # Disabled, still spinning down: no hold starts yet
        client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "900"})
    else:
        client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
        client.report_age_ms = 3_600_000
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    assert _state(hass).stop_started is not None
    assert _state(hass).owes_enable is False
    client.state.update({"ifs4": "0"})
    client.report_age_ms = 0
    await _poll(hass, entry)
    assert hass.states.get(HELD_UNTIL).attributes["interrupted"] is True
    assert _state(hass).stop_started is None
    assert client.writes == []


@pytest.mark.parametrize("hold", ["pump_off", "schedule"])
@pytest.mark.parametrize("marker", [False, True])
async def test_a_confirmed_hold_across_a_restart_is_unchanged_by_a_stop_start(
    hass: HomeAssistant,
    client: FieldPump,
    hass_storage: dict[str, Any],
    hold: str,
    marker: bool,
) -> None:
    due = client.clock_ms + 600_000
    _seed(
        hass_storage,
        owes_enable=True,
        owes_after=client.clock_ms - 60_000,
        enable_at=due,
        held_since=client.clock_ms - 120_000,
        hold=hold,
        stop_started=client.clock_ms - 30_000 if marker else None,
    )
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    state = _state(hass)
    assert state.enable_at == due
    assert state.stop_started is None
    attributes = hass.states.get(HELD_UNTIL).attributes
    assert attributes["hold"] == hold
    assert attributes["interrupted"] is False
    assert _commands(client) == []
    client.clock_ms = due
    await _poll(hass, entry)
    await _poll(hass, entry)
    assert _commands(client) == ["5"]


async def test_a_saved_stop_start_ahead_of_now_is_still_only_a_flag(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    _seed(hass_storage, stop_started=client.clock_ms + 86_400_000)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    state = _state(hass)
    assert hass.states.get(HELD_UNTIL).attributes["interrupted"] is True
    assert state.enable_at - client.clock_ms <= HOLD * 1000
    assert client.writes == []


async def test_an_enabled_report_from_before_the_stop_keeps_its_start(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    _seed(hass_storage, stop_started=client.clock_ms - 30_000)
    # Fresh enough to trust, but made before the stop began
    client.report_age_ms = 60_000
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    assert _state(hass).stop_started is not None
    client.report_age_ms = 0
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await _poll(hass, entry)
    assert hass.states.get(HELD_UNTIL).attributes["interrupted"] is True
    assert client.writes == []


async def test_a_debt_a_running_command_settled_is_not_saved_back(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    # Held off, then enabled in the app: the next command's fresh read clears
    # what is owed, and a save while it still runs must not write it back
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    assert _state(hass).owes_enable is True
    client.clock_ms += 60_000
    client.state.update({"ifs1": "10"})
    entered, release = threading.Event(), threading.Event()
    original = client.update_device

    def held(device_id: str, fields: dict[str, str]) -> Any:
        if "c1" in fields:
            entered.set()
            release.wait(5)
        return original(device_id, fields)

    with patch.object(client, "update_device", held):
        task = hass.async_create_task(_switch(hass, QUICK_CLEAN, True))
        try:
            assert await hass.async_add_executor_job(entered.wait, 5)
            assert _state(hass).owes_enable is False
            # Another pump's change saves every device meanwhile
            pump_run_control._async_save(hass)
            for _ in range(200):
                await asyncio.sleep(0.01)
                if _saved(hass_storage)["owes_enable"] is False:
                    break
            assert _saved(hass_storage)["owes_enable"] is False
        finally:
            release.set()
        await task


async def test_a_confirmed_stops_enable_is_saved_while_it_is_sent(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    entered, release = threading.Event(), threading.Event()
    original = client.update_device

    def held(device_id: str, fields: dict[str, str]) -> Any:
        if fields.get("c1") == "5":
            entered.set()
            release.wait(5)
        return original(device_id, fields)

    with patch.object(client, "update_device", held):
        task = hass.async_create_task(_switch(hass, QUICK_CLEAN, False))
        try:
            assert await hass.async_add_executor_job(entered.wait, 5)
            # The stop is confirmed: a save now keeps its owed enable
            pump_run_control._async_save(hass)
            for _ in range(200):
                await asyncio.sleep(0.01)
                if _saved(hass_storage)["owes_enable"] is True:
                    break
            assert _saved(hass_storage)["owes_enable"] is True
        finally:
            release.set()
        await task
