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
from custom_components.pentair_cloud.pump import PumpProgram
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
    ENABLE_AFTER_HOLD,
    ENABLE_NOW,
    HEATER_COOL_WINDOW,
    HEATER_STOP_GIVE_UP,
    HOLD,
    HOLD_PUMP_OFF,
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
    # Counted from the first report made after the write. Settled then, but
    # the pump is still kept for the heater's cool-down
    client.clock_ms += 2 * 60_000
    await _poll(hass, entry)
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == []
    client.clock_ms += 6 * 60_000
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
                "heater_off_at": client.clock_ms - 460_000,
                "heater_off_report": client.clock_ms - 460_000,
                "heater_off_seen": client.clock_ms - 340_000,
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


# One press with the heater on: the heater is turned off, the stop waits for
# its cool-down, and a poll sends it. See docs/design/heater_stop.md.

MINUTE = 60_000


async def _minutes(hass: HomeAssistant, entry: Any, client: FieldPump, n: int) -> None:
    """Poll once a minute for `n` minutes, as the coordinator does."""
    for _ in range(n):
        client.clock_ms += MINUTE
        await _poll(hass, entry)


async def _poll_at(
    hass: HomeAssistant, entry: Any, client: FieldPump, now_ms: int
) -> None:
    """Poll so the report is read, and decided on, at exactly `now_ms`."""
    # The fake's clock moves on a second with each read
    client.clock_ms = now_ms - 1000
    await _poll(hass, entry)


async def _walk(hass: HomeAssistant, entry: Any, client: FieldPump, to_ms: int) -> None:
    """Poll about once a minute, the last poll deciding at exactly `to_ms`."""
    while to_ms - client.clock_ms > MINUTE:
        client.clock_ms += MINUTE - 1000
        await _poll(hass, entry)
    await _poll_at(hass, entry, client, to_ms)


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


async def _heater_stop(
    hass: HomeAssistant, client: FieldPump, entity: str = QUICK_CLEAN
) -> Any:
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    await _switch(hass, entity, False)
    return entry


async def test_one_stop_with_the_heater_on_turns_it_off_and_waits(
    hass: HomeAssistant, client: FieldPump
) -> None:
    before = client.clock_ms
    entry = await _heater_stop(hass, client)
    assert _other_writes(client) == [{"htd1": "0"}]
    assert _commands(client) == []
    state = _state(hass)
    assert state.pending_stop == ENABLE_NOW
    assert before < state.pending_asked <= state.heater_off_at
    assert state.heater_off_at == state.heater_cool_from
    assert state.pending_asked < state.heater_cool_from <= client.clock_ms
    assert state.pending_report == state.heater_cool_from
    assert not state.owes_enable
    attrs = hass.states.get(HELD_UNTIL).attributes
    assert attrs["pending_stop_asked"] == _iso(state.pending_asked)
    assert attrs["pending_stop_earliest"] == _iso(state.heater_cool_from + 5 * MINUTE)
    # The program stays on until the pump stops
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "on"


async def test_the_waiting_stop_is_sent_after_five_minutes_at_count_zero(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    due = _state(hass).heater_cool_from + 5 * MINUTE
    await _walk(hass, entry, client, due - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, due)
    assert _commands(client) == ["6", "5"]
    state = _state(hass)
    assert state.pending_stop is None
    assert state.heater_cool_from is None
    attrs = hass.states.get(HELD_UNTIL).attributes
    assert attrs["pending_stop_asked"] is None
    assert attrs["pending_stop_earliest"] is None
    # Sent once
    await _minutes(hass, entry, client, 3)
    assert _commands(client) == ["6", "5"]


async def test_a_pump_off_with_the_heater_on_waits_then_holds(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    assert _state(hass).pending_stop == ENABLE_AFTER_HOLD
    assert _state(hass).held_since is None
    await _minutes(hass, entry, client, 5)
    assert _commands(client) == ["6"]
    state = _state(hass)
    assert state.hold == HOLD_PUMP_OFF
    assert 0 <= client.clock_ms - (state.enable_at - HOLD * 1000) < 10_000


async def test_a_stop_in_its_window_waits_then_holds_for_the_window(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 3 is scheduled 07:30 to 09:00, program 1 from 08:30 to 10:00
    client.state.update(schedule(("2", "1", "2", "1"), {1: (510, 600), 3: (450, 540)}))
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 5)
    assert _commands(client) == ["6"]
    # 10:00, when the window closes, and a minute
    assert _state(hass).enable_at == at(10, 1).timestamp() * 1000


async def test_the_waiting_stop_waits_out_a_count(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    client.state["htd14"] = "240"
    await _minutes(hass, entry, client, 3)
    client.state["htd14"] = "60"
    await _minutes(hass, entry, client, 4)
    assert _commands(client) == []
    client.state["htd14"] = "0"
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == ["6", "5"]


@pytest.mark.parametrize("count", ["120", "?"])
async def test_a_count_stuck_or_unreadable_never_stops_and_is_given_up(
    hass: HomeAssistant,
    client: FieldPump,
    caplog: pytest.LogCaptureFixture,
    count: str,
) -> None:
    entry = await _heater_stop(hass, client)
    client.state["htd14"] = count
    gone = _state(hass).pending_asked + HEATER_STOP_GIVE_UP * 1000
    await _walk(hass, entry, client, gone - 1)
    assert _state(hass).pending_stop == ENABLE_NOW
    assert "left running" not in caplog.text
    await _poll_at(hass, entry, client, gone)
    assert _state(hass).pending_stop is None
    assert "The pump is left running" in caplog.text
    assert ("count: unreadable" if count == "?" else "count: 120 s") in caplog.text
    # Reading over afterwards sends nothing: the request is gone
    client.state["htd14"] = "0"
    await _minutes(hass, entry, client, 10)
    assert _commands(client) == []


async def test_a_count_that_rises_starts_the_wait_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # As seen on 2026-12-24: the count read 0, then 171 two minutes after the
    # heater went off
    entry = await _heater_stop(hass, client)
    first = _state(hass).heater_cool_from
    await _minutes(hass, entry, client, 2)
    assert _state(hass).heater_cool_from == first
    client.state["htd14"] = "171"
    await _minutes(hass, entry, client, 1)
    risen = _state(hass).heater_cool_from
    assert risen == client.clock_ms
    client.state["htd14"] = "0"
    await _walk(hass, entry, client, risen + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, risen + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_a_count_that_falls_does_not_start_the_wait_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    client.state["htd14"] = "260"
    await _minutes(hass, entry, client, 1)
    start = _state(hass).heater_cool_from
    assert start == client.clock_ms
    for count in ("200", "140", "80", "20"):
        client.state["htd14"] = count
        await _minutes(hass, entry, client, 1)
    assert _state(hass).heater_cool_from == start
    client.state["htd14"] = "0"
    await _poll_at(hass, entry, client, start + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_a_gap_in_reports_starts_the_wait_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    state = _state(hass)
    first = state.heater_cool_from
    # Exactly the gap allowed: still watched
    await _poll_at(hass, entry, client, state.pending_report + 180_000)
    assert state.heater_cool_from == first
    # A second more than it: the heater may have run unseen
    after = state.pending_report + 181_000
    await _poll_at(hass, entry, client, after)
    assert state.heater_cool_from == after
    await _walk(hass, entry, client, after + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, after + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_stale_reports_send_nothing_and_start_the_wait_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 1)
    # Pentair stops reporting: every poll reads the same old report
    last = client.clock_ms
    for _ in range(8):
        client.clock_ms += MINUTE
        client.report_age_ms = client.clock_ms - last
        await _poll(hass, entry)
    assert _commands(client) == []
    client.report_age_ms = 0
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == []
    assert _state(hass).heater_cool_from == client.clock_ms
    await _minutes(hass, entry, client, 5)
    assert _commands(client) == ["6", "5"]


async def test_an_unreadable_heater_mode_starts_the_wait_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    client.state["htd1"] = "?"
    await _minutes(hass, entry, client, 1)
    # Shown as starting again at the first report that can't be read
    assert _state(hass).heater_cool_from == client.clock_ms
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == []
    client.state["htd1"] = "0"
    await _minutes(hass, entry, client, 1)
    unread = _state(hass).heater_cool_from
    assert unread == client.clock_ms
    await _walk(hass, entry, client, unread + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, unread + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_the_heater_on_again_drops_the_waiting_stop(
    hass: HomeAssistant, client: FieldPump, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 2)
    client.state["htd1"] = "1"
    await _minutes(hass, entry, client, 1)
    assert _state(hass).pending_stop is None
    assert "The heater is on again" in caplog.text
    client.state["htd1"] = "0"
    await _minutes(hass, entry, client, 10)
    assert client.writes == [{"htd1": "0"}]


async def test_a_disable_in_the_app_drops_the_waiting_stop_and_is_held(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 2)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0", "htd14": "150"})
    await _minutes(hass, entry, client, 1)
    state = _state(hass)
    assert state.pending_stop is None
    assert state.hold == HOLD_PUMP_OFF
    assert state.enable_at == client.clock_ms + HOLD * 1000
    await _minutes(hass, entry, client, 10)
    assert _commands(client) == []


async def test_a_disable_in_the_app_drops_a_waiting_pump_off_and_sends_nothing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Not taken as a run that ended: the pump is already disabled
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    await _minutes(hass, entry, client, 2)
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await _minutes(hass, entry, client, 1)
    state = _state(hass)
    assert state.pending_stop is None
    assert state.hold == HOLD_PUMP_OFF
    assert _commands(client) == []


async def test_a_run_that_ends_drops_a_waiting_program_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    client.state.update({"ifs2": "0", "ifs4": "0", "htd14": "150"})
    await _minutes(hass, entry, client, 1)
    assert _state(hass).pending_stop is None
    client.state["htd14"] = "0"
    await _minutes(hass, entry, client, 10)
    assert _commands(client) == []


async def test_a_run_that_ends_still_waits_out_the_cool_down_for_a_pump_off(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The pump reads idle, but a schedule may start it again, which the
    # heater can use: the pump-off is no sooner than for a running pump
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    first = _state(hass).heater_cool_from
    client.state.update({"ifs2": "0", "ifs4": "0", "htd14": "150"})
    await _minutes(hass, entry, client, 2)
    assert _commands(client) == []
    client.state["htd14"] = "0"
    await _walk(hass, entry, client, first + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _minutes(hass, entry, client, 2)
    assert _commands(client) == ["6"]
    state = _state(hass)
    assert state.pending_stop is None
    assert state.hold == HOLD_PUMP_OFF
    assert 0 <= client.clock_ms - (state.enable_at - HOLD * 1000) < 10_000


async def test_an_unreadable_speed_is_not_a_run_that_ended(
    hass: HomeAssistant, client: FieldPump, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    client.state.update({"ifs4": "?", "htd14": "150"})
    await _minutes(hass, entry, client, 2)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_AFTER_HOLD
    # Not even tried
    assert "from a poll" not in caplog.text


async def test_a_new_heater_stop_drops_the_old_one_before_its_heater_off(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The heater is on again and no poll has seen it. The new heater-off is
    # not confirmed, but may apply: the old wait must not stand in for it
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 3)
    client.state["htd1"] = "1"
    client.delay = 10_000
    with pytest.raises(HomeAssistantError, match="heater off failed"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _state(hass).pending_stop is None
    client.state["htd1"] = "0"
    await _minutes(hass, entry, client, 12)
    assert _commands(client) == []


async def test_a_second_stop_takes_the_waiting_ones_place(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 1)
    start = _state(hass).heater_cool_from
    asked = _state(hass).pending_asked
    await _switch(hass, PUMP_ENABLED, False)
    assert client.writes == [{"htd1": "0"}]
    state = _state(hass)
    assert state.pending_stop == ENABLE_AFTER_HOLD
    assert state.heater_cool_from == start
    assert state.pending_asked == asked
    await _minutes(hass, entry, client, 4)
    assert _commands(client) == ["6"]
    assert _state(hass).hold == HOLD_PUMP_OFF


@pytest.mark.parametrize("what", ["start", "enable", "resume", "speed"])
async def test_a_newer_request_drops_the_waiting_stop(
    hass: HomeAssistant, client: FieldPump, what: str
) -> None:
    client.state.update(MANUAL_3)
    entry = await _heater_stop(hass, client)
    client.state["htd14"] = "30"
    await _minutes(hass, entry, client, 7)
    assert _state(hass).pending_stop == ENABLE_NOW
    if what == "start":
        await _switch(hass, QUICK_CLEAN, True)
    elif what == "enable":
        await _switch(hass, PUMP_ENABLED, True)
    elif what == "resume":
        # Refused while the count runs, and still the newest request
        with pytest.raises(
            ServiceValidationError, match="cooling down|a few minutes ago"
        ):
            await hass.services.async_call(
                "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
            )
    else:
        await _set_target(hass, 2000)
        with pytest.raises(ServiceValidationError, match="cool-down needs"):
            await _press_set(hass)
    assert _state(hass).pending_stop is None
    client.state["htd14"] = "0"
    await _minutes(hass, entry, client, 10)
    assert _commands(client) == []


async def test_a_stop_from_a_poll_never_turns_the_heater_off(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The heater comes on between the poll that found the stop due and the
    # stop's own read
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    client.clock_ms += MINUTE
    client._effects.append((client.read_count + 2, {"htd1": "1"}))
    await _poll(hass, entry)
    assert client.writes == [{"htd1": "0"}]
    assert _state(hass).pending_stop is None


async def test_a_waiting_stop_whose_write_fails_is_not_sent_again(
    hass: HomeAssistant, client: FieldPump, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    client.write_error = requests.ConnectionError("dropped")
    await _minutes(hass, entry, client, 1)
    assert "from a poll" in caplog.text
    assert _state(hass).pending_stop is None
    assert _commands(client) == ["6"]
    client.write_error = None
    await _minutes(hass, entry, client, 20)
    assert _commands(client) == ["6"]
    assert not _state(hass).owes_enable


async def test_a_waiting_stop_refused_before_its_write_waits_on(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    client.state["ecs1"] = "1"  # service mode: every command is refused
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_NOW
    client.state["ecs1"] = "0"
    # Tried again once the wait after a failed poll command is over
    await _minutes(hass, entry, client, 4)
    assert _commands(client) == []
    await _minutes(hass, entry, client, 2)
    assert _commands(client) == ["6", "5"]


async def test_the_wait_counts_from_the_heater_offs_confirmation(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The write takes 90 s to show: the five minutes are not counted from
    # the request, which would leave the heater 3.5 minutes of cooling
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    asked = client.clock_ms
    client.delay = 3
    read = client.get_device

    def slow(device_id: str) -> dict[str, Any]:
        if client.writes:
            client.clock_ms += 30_000
        return read(device_id)

    with patch.object(client, "get_device", slow):
        await _switch(hass, QUICK_CLEAN, False)
    state = _state(hass)
    assert asked < state.pending_asked < asked + 60_000
    confirmed = state.heater_cool_from
    # The window for other stops counts from the confirmation as well
    assert state.heater_off_at == confirmed
    assert confirmed >= state.pending_asked + 90_000
    await _walk(hass, entry, client, confirmed + 5 * MINUTE - 1)
    assert client.clock_ms > state.pending_asked + 5 * MINUTE
    assert _commands(client) == []
    await _poll_at(hass, entry, client, confirmed + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_an_unconfirmed_heater_off_leaves_no_stop_waiting(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    client.delay = 10_000
    with pytest.raises(HomeAssistantError, match="heater off failed"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _state(hass).pending_stop is None
    client.state["htd1"] = "0"
    await _minutes(hass, entry, client, 10)
    assert _commands(client) == []


async def test_a_waiting_stop_is_kept_across_a_restart_and_waits_again(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    client.state.update({"htd1": "0", "htd14": "0"})
    _seed(
        hass_storage,
        pending_stop=ENABLE_AFTER_HOLD,
        pending_asked=client.clock_ms - 4 * MINUTE,
        heater_off_at=client.clock_ms - 4 * MINUTE,
    )
    entry = await setup_integration(hass, client)
    state = _state(hass)
    assert state.pending_stop == ENABLE_AFTER_HOLD
    # The restart is a gap in the watch: five minutes from the first report,
    # which is the one read at setup
    first = state.heater_cool_from
    assert first is not None
    assert client.clock_ms - 5_000 <= first <= client.clock_ms
    attrs = hass.states.get(HELD_UNTIL).attributes
    assert attrs["pending_stop_asked"] == _iso(state.pending_asked)
    assert attrs["pending_stop_earliest"] == _iso(first + 5 * MINUTE)
    await _minutes(hass, entry, client, 1)
    assert state.heater_cool_from == first
    await _walk(hass, entry, client, first + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, first + 5 * MINUTE)
    assert _commands(client) == ["6"]
    assert _saved(hass_storage)["pending_stop"] is None


async def test_a_waiting_stop_is_saved(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    await _heater_stop(hass, client)
    await hass.async_block_till_done(wait_background_tasks=True)
    saved = _saved(hass_storage)
    assert saved["pending_stop"] == ENABLE_NOW
    assert saved["pending_program"] == 3
    assert saved["pending_asked"] == _state(hass).pending_asked is not None


async def test_a_waiting_stop_too_old_after_a_restart_is_dropped(
    hass: HomeAssistant,
    client: FieldPump,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client.state.update({"htd1": "0", "htd14": "0"})
    _seed(
        hass_storage,
        pending_stop=ENABLE_NOW,
        pending_program=3,
        pending_asked=client.clock_ms - HEATER_STOP_GIVE_UP * 1000,
    )
    entry = await setup_integration(hass, client)
    await _minutes(hass, entry, client, 10)
    assert _commands(client) == []
    assert _state(hass).pending_stop is None
    assert "The pump is left running" in caplog.text


@pytest.mark.parametrize(
    "item",
    [
        {"pending_stop": "later", "pending_asked": "now", "pending_program": 3},
        {"pending_stop": ENABLE_NOW, "pending_program": 3},
        # A program's stop that does not say which run it was for
        {"pending_stop": ENABLE_NOW, "pending_asked": "now"},
        {"pending_stop": ENABLE_NOW, "pending_asked": "now", "pending_program": "3"},
        {"pending_stop": ENABLE_NOW, "pending_asked": "soon", "pending_program": 3},
        {"pending_stop": None, "pending_asked": "now"},
    ],
)
async def test_a_saved_waiting_stop_that_makes_no_sense_is_not_loaded(
    hass: HomeAssistant,
    client: FieldPump,
    hass_storage: dict[str, Any],
    item: dict[str, Any],
) -> None:
    # Asked a moment ago, with the heater off and program 3 running: one
    # loaded by mistake would still be waiting after the report read at setup
    if item.get("pending_asked") == "now":
        item = {**item, "pending_asked": client.clock_ms - 1000}
    client.state.update({"htd1": "0", "htd14": "0"})
    _seed(hass_storage, **item)
    await setup_integration(hass, client)
    assert _state(hass).pending_stop is None


async def test_a_waiting_stop_asked_in_the_future_is_taken_as_asked_now(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    client.state.update({"htd1": "0", "htd14": "?"})
    _seed(
        hass_storage,
        pending_stop=ENABLE_NOW,
        pending_program=3,
        pending_asked=client.clock_ms + 86_400_000,
    )
    entry = await setup_integration(hass, client)
    assert _state(hass).pending_asked == client.clock_ms
    await _minutes(hass, entry, client, HEATER_STOP_GIVE_UP // 60)
    assert _state(hass).pending_stop is None


async def test_the_wait_holds_on_a_pentair_clock_running_ahead(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.report_age_ms = -180_000  # Pentair's report clock 3 minutes ahead
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    assert _commands(client) == []
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == ["6", "5"]


async def test_a_pentair_clock_put_back_sends_no_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.report_age_ms = -86_400_000  # a day ahead
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 2)
    client.report_age_ms = 0  # corrected: reports now read older than the last
    await _minutes(hass, entry, client, 1)
    assert _state(hass).heater_cool_from == client.clock_ms
    # Every report is older than the newest seen, so none decides: the wait
    # starts again on each, and the stop is given up at the half hour
    await _minutes(hass, entry, client, 20)
    assert _state(hass).heater_cool_from == client.clock_ms
    assert _state(hass).pending_stop == ENABLE_NOW
    await _minutes(hass, entry, client, 9)
    assert _state(hass).pending_stop is None
    assert _commands(client) == []


async def test_a_cached_report_decides_nothing_whatever_came_between(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Pentair's clock runs three minutes ahead. After the newest report,
    # two cached ones are read: 181 and then 120 seconds older, the second
    # reading idle from before the run. Neither is newer than the newest
    # seen, so the stop still waits, and goes out once reports are current
    client.report_age_ms = -180_000
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 3)
    newest = _state(hass).pending_newest
    client.report_age_ms = 2_000
    await _poll(hass, entry)
    client.state.update({"ifs2": "0", "ifs4": "0"})
    client.report_age_ms = -58_000
    await _poll(hass, entry)
    assert client.clock_ms + 58_000 < newest
    assert _state(hass).pending_stop == ENABLE_NOW
    assert _state(hass).pending_newest == newest
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    client.report_age_ms = -180_000
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == ["6", "5"]


async def test_a_home_assistant_clock_stepped_back_does_not_strand_the_wait(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    # Home Assistant's clock steps back an hour; the device's does not
    back = lambda: client.clock_ms - 3_600_000
    with (
        patch.object(pump_run_control, "_now_ms", back),
        patch.object(relay_control, "_now_ms", back),
    ):
        await _minutes(hass, entry, client, 1)
        assert _state(hass).heater_cool_from == back()
        assert _state(hass).pending_asked == back()
        await _minutes(hass, entry, client, 12)
    assert _commands(client) == ["6", "5"]


async def test_pump_off_on_a_disabled_pump_with_the_heater_on_still_refuses(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update(
        {"htd1": "1", "htd14": "0", "ifs1": "4", "ifs2": "0", "ifs4": "0"}
    )
    await setup_integration(hass, client)
    with pytest.raises(ServiceValidationError, match="turn the heater off first"):
        await _switch(hass, PUMP_ENABLED, False)
    assert client.writes == []
    assert _state(hass).pending_stop is None


async def test_the_same_report_read_again_and_again_is_no_watch(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Pentair's clock is a day ahead, so its reports never read stale, and
    # it stops reporting right after the heater-off: nothing shows the
    # heater since, so nothing is stopped on it
    client.report_age_ms = -86_400_000
    entry = await _heater_stop(hass, client)
    frozen = _state(hass).pending_report
    for _ in range(14):
        client.clock_ms += MINUTE
        client.report_age_ms = client.clock_ms + 1000 - frozen
        await _poll(hass, entry)
        assert _state(hass).pending_report == frozen
    assert _commands(client) == []
    # The wait is shown as starting again all the while
    assert _state(hass).heater_cool_from == client.clock_ms
    # Reports come again: five minutes from the first
    client.report_age_ms = -86_400_000
    await _minutes(hass, entry, client, 1)
    again = _state(hass).heater_cool_from
    assert again == client.clock_ms
    await _walk(hass, entry, client, again + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, again + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_the_same_report_read_for_the_gap_allowed_is_still_a_watch(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Pentair's clock a day ahead, so the report read again never reads
    # stale: only Home Assistant's clock can tell it is old
    client.report_age_ms = -86_400_000
    entry = await _heater_stop(hass, client)
    state = _state(hass)
    first, frozen, seen = (
        state.heater_cool_from,
        state.pending_report,
        state.pending_seen,
    )
    client.clock_ms = seen + 180_000 - 1000
    client.report_age_ms = client.clock_ms + 1000 - frozen
    await _poll(hass, entry)
    assert state.pending_report == frozen
    assert state.heater_cool_from == first
    client.clock_ms = seen + 182_000 - 1000
    client.report_age_ms = client.clock_ms + 1000 - frozen
    await _poll(hass, entry)
    assert state.pending_report == frozen
    assert state.heater_cool_from > first


async def test_a_count_risen_on_a_second_stops_read_starts_the_wait_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    client.clock_ms += 30_000
    client.state["htd14"] = "20"
    await _switch(hass, QUICK_CLEAN, False)
    risen = _state(hass).heater_cool_from
    assert client.clock_ms - 5000 < risen <= client.clock_ms
    assert _state(hass).pending_count == 20
    client.state["htd14"] = "0"
    await _walk(hass, entry, client, risen + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, risen + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_a_second_stop_with_the_heater_on_again_turns_it_off_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 3)
    first = _state(hass).heater_cool_from
    client.state["htd1"] = "1"
    await _switch(hass, PUMP_ENABLED, False)
    assert _other_writes(client) == [{"htd1": "0"}, {"htd1": "0"}]
    state = _state(hass)
    assert state.pending_stop == ENABLE_AFTER_HOLD
    assert state.heater_cool_from > first + 3 * MINUTE
    assert _commands(client) == []


async def test_a_count_first_seen_risen_on_the_first_poll_starts_the_wait_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The heater-off was confirmed on a report reading 0
    entry = await _heater_stop(hass, client)
    assert _state(hass).pending_count == 0
    client.state["htd14"] = "171"
    await _minutes(hass, entry, client, 2)
    risen = _state(hass).heater_cool_from
    assert risen == client.clock_ms - MINUTE - 1000
    client.state["htd14"] = "0"
    await _walk(hass, entry, client, risen + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, risen + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_a_waiting_program_stop_is_kept_across_a_restart(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    client.state.update({"htd1": "0", "htd14": "0"})
    _seed(
        hass_storage,
        pending_stop=ENABLE_NOW,
        pending_program=3,
        pending_asked=client.clock_ms - MINUTE,
    )
    entry = await setup_integration(hass, client)
    assert _state(hass).pending_program == 3
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == ["6", "5"]


async def test_a_waiting_pump_off_loads_without_a_program(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    _seed(
        hass_storage,
        pending_stop=ENABLE_AFTER_HOLD,
        pending_program=3,
        pending_asked=client.clock_ms,
    )
    await setup_integration(hass, client)
    assert _state(hass).pending_stop == ENABLE_AFTER_HOLD
    assert _state(hass).pending_program is None


async def test_another_program_running_drops_a_waiting_program_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 3 ends and program 1 starts between two polls: no report
    # shows the pump at 0 rpm, and the stop was never for program 1
    entry = await _heater_stop(hass, client)
    assert _state(hass).pending_program == 3
    await _minutes(hass, entry, client, 2)
    client.state.update({"ifs2": "1", "ifs4": "1800"})
    await _minutes(hass, entry, client, 1)
    assert _state(hass).pending_stop is None
    await _minutes(hass, entry, client, 10)
    assert _commands(client) == []


async def test_an_unreadable_running_program_keeps_a_program_stop_waiting(
    hass: HomeAssistant, client: FieldPump, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await _heater_stop(hass, client)
    client.state["ifs2"] = "?"
    await _minutes(hass, entry, client, 8)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_NOW
    assert "from a poll" not in caplog.text
    client.state["ifs2"] = "3"
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == ["6", "5"]


async def test_another_program_running_does_not_drop_a_waiting_pump_off(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    assert _state(hass).pending_program is None
    await _minutes(hass, entry, client, 2)
    client.state.update({"ifs2": "1", "ifs4": "1800"})
    await _minutes(hass, entry, client, 4)
    assert _commands(client) == ["6"]
    assert _state(hass).hold == HOLD_PUMP_OFF


async def test_a_second_stop_for_another_run_is_for_that_run(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    await _minutes(hass, entry, client, 1)
    await _switch(hass, QUICK_CLEAN, False)
    state = _state(hass)
    assert (state.pending_stop, state.pending_program) == (ENABLE_NOW, 3)
    await _switch(hass, PUMP_ENABLED, False)
    assert (state.pending_stop, state.pending_program) == (ENABLE_AFTER_HOLD, None)
    assert _commands(client) == []


async def test_the_wait_starts_at_the_first_report_that_reads_the_heater_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Unreadable at one report, then readable exactly the allowed gap later:
    # the three minutes between were not watched
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 3)
    client.state["htd1"] = "?"
    await _minutes(hass, entry, client, 1)
    unread = client.clock_ms
    client.state["htd1"] = "0"
    await _poll_at(hass, entry, client, unread + 180_000)
    assert _state(hass).heater_cool_from == unread + 180_000
    await _walk(hass, entry, client, unread + 180_000 + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, unread + 180_000 + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_a_stop_for_an_unconfirmed_start_waits_for_the_late_start(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 3's start is not confirmed, and the pump still reads idle,
    # with the heater on. Its stop must still be there when the start lands
    client.state.update({"htd1": "1", "htd14": "0", "ifs2": "0", "ifs4": "0"})
    client.ignore = {"3"}
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, QUICK_CLEAN, True)
    await _switch(hass, QUICK_CLEAN, False)
    state = _state(hass)
    assert (state.pending_stop, state.pending_program) == (ENABLE_NOW, 3)
    await _minutes(hass, entry, client, 2)
    assert state.pending_stop == ENABLE_NOW
    # The start lands late
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await _minutes(hass, entry, client, 6)
    assert _commands(client) == ["3", "6", "5"]


async def test_a_stop_for_a_start_taken_as_dropped_is_dropped_too(
    hass: HomeAssistant, client: FieldPump
) -> None:
    client.state.update({"htd1": "1", "htd14": "0", "ifs2": "0", "ifs4": "0"})
    client.ignore = {"3"}
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, QUICK_CLEAN, True)
    await _switch(hass, QUICK_CLEAN, False)
    await _minutes(hass, entry, client, 14)
    assert _state(hass).pending_stop == ENABLE_NOW
    await _minutes(hass, entry, client, 3)
    assert _state(hass).unconfirmed is None
    assert _state(hass).pending_stop is None
    assert _commands(client) == ["3"]


async def test_a_priming_pause_is_not_a_run_that_ended(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # A speed write in the app makes the pump prime, at 0 rpm for a moment:
    # its flow comes back, so the cool-down still needs waiting out
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    client.state.update({"ifs2": "17", "ifs4": "0", "htd14": "150"})
    await _minutes(hass, entry, client, 2)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_AFTER_HOLD
    client.state.update({"ifs2": "3", "ifs4": "2850", "htd14": "0"})
    await _minutes(hass, entry, client, 4)
    assert _commands(client) == ["6"]


async def test_a_program_shown_at_no_speed_is_not_a_run_that_ended(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    client.state.update({"ifs4": "0", "htd14": "150"})
    await _minutes(hass, entry, client, 2)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_AFTER_HOLD


async def test_priming_does_not_drop_a_waiting_program_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 3)
    client.state.update({"ifs2": "17", "ifs4": "2500"})
    await _minutes(hass, entry, client, 3)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_NOW
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == ["6", "5"]


async def test_a_program_paused_at_no_speed_keeps_its_stop_waiting(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    client.state["ifs4"] = "0"
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_NOW
    client.state["ifs4"] = "2850"
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == ["6", "5"]


async def test_a_refused_commands_read_is_part_of_the_watch(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # A second stop reads the heater's mode unreadable and is refused before
    # it gets as far as the waiting one: the read still breaks the watch
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    first = _state(hass).heater_cool_from
    client.clock_ms += 30_000
    client.state["htd1"] = "?"
    with pytest.raises(HomeAssistantError, match="heater is on can't be read"):
        await _switch(hass, QUICK_CLEAN, False)
    client.state["htd1"] = "0"
    await _minutes(hass, entry, client, 1)
    again = _state(hass).heater_cool_from
    assert again == client.clock_ms > first
    assert _commands(client) == []
    await _walk(hass, entry, client, again + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, again + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_a_paused_programs_stop_takes_a_waiting_pump_offs_place(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    await _minutes(hass, entry, client, 1)
    client.state["ifs4"] = "0"
    await _switch(hass, QUICK_CLEAN, False)
    state = _state(hass)
    assert (state.pending_stop, state.pending_program) == (ENABLE_NOW, 3)
    assert _commands(client) == []
    client.state["ifs4"] = "2850"
    await _minutes(hass, entry, client, 6)
    assert _commands(client) == ["6", "5"]


async def test_a_program_off_at_no_speed_with_no_stop_waiting_sends_nothing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # As before this change
    client.state.update({"htd1": "0", "htd14": "0", "ifs4": "0"})
    await setup_integration(hass, client)
    await _switch(hass, QUICK_CLEAN, False)
    assert client.writes == []


async def test_a_home_assistant_clock_jumping_ahead_does_not_shorten_the_wait(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Home Assistant's clock is put 100 s on; Pentair's reports keep
    # their own time, and by it five minutes have not passed
    entry = await _heater_stop(hass, client)
    start = _state(hass).cool_report
    await _minutes(hass, entry, client, 2)
    ahead = lambda: client.clock_ms + 100_000
    with (
        patch.object(pump_run_control, "_now_ms", ahead),
        patch.object(relay_control, "_now_ms", ahead),
    ):
        client.report_age_ms = 0
        await _minutes(hass, entry, client, 1)
        # Not a break in the watch: the wait still counts from the start
        assert _state(hass).cool_report == start
        await _walk_reports(hass, entry, client, start + 5 * MINUTE - 1000)
        assert _commands(client) == []
        await _minutes(hass, entry, client, 1)
        assert _commands(client)[:1] == ["6"]


async def _walk_reports(
    hass: HomeAssistant, entry: Any, client: FieldPump, to_report_ms: int
) -> None:
    """Poll about once a minute, the last report carrying `to_report_ms`."""
    while to_report_ms - client.clock_ms > MINUTE:
        client.clock_ms += MINUTE - 1000
        await _poll(hass, entry)
    client.clock_ms = to_report_ms - 1000
    await _poll(hass, entry)


# The heater-off's read before its write, and a read after it
@pytest.mark.parametrize("idle_at", [2, 3])
async def test_a_run_that_ends_while_the_heater_is_turned_off_queues_no_stop(
    hass: HomeAssistant, client: FieldPump, idle_at: int
) -> None:
    # One read during the heater-off shows the pump idle; by the time the
    # heater reads off, the app has started program 3 again. That is a new
    # run, which this stop was not asked for
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    client.delay = 3
    client._effects.append((client.read_count + idle_at, {"ifs2": "0", "ifs4": "0"}))
    client._effects.append(
        (client.read_count + idle_at + 1, {"ifs2": "3", "ifs4": "2850"})
    )
    await _switch(hass, QUICK_CLEAN, False)
    assert _other_writes(client) == [{"htd1": "0"}]
    assert client.state["htd1"] == "0"
    assert client.state["ifs2"] == "3"
    assert _state(hass).pending_stop is None
    await _minutes(hass, entry, client, 8)
    assert _commands(client) == []


async def test_another_program_seen_with_the_heater_unreadable_still_drops_the_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 1)
    client.state.update({"htd1": "?", "ifs2": "1", "ifs4": "1800"})
    await _minutes(hass, entry, client, 1)
    assert _state(hass).pending_stop is None
    client.state.update({"htd1": "0", "ifs2": "3", "ifs4": "2850"})
    await _minutes(hass, entry, client, 8)
    assert _commands(client) == []


async def test_an_untrusted_read_while_the_heater_is_turned_off_ends_no_run(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # One read during the heater-off is stale and shows the pump idle: that
    # says nothing about the run, so the stop is still queued
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    client.delay = 3
    client._effects.append((client.read_count + 3, {"ifs2": "0", "ifs4": "0"}))
    client._effects.append((client.read_count + 4, {"ifs2": "3", "ifs4": "2850"}))
    trusted = pump_run_control.report_blocker

    def stale_when_idle(device: dict, now: int) -> str | None:
        if device["fields"]["ifs2"]["value"] == "0":
            return "it has not reported for a while"
        return trusted(device, now)

    with patch.object(pump_run_control, "report_blocker", stale_when_idle):
        await _switch(hass, QUICK_CLEAN, False)
    assert _state(hass).pending_stop == ENABLE_NOW
    await _minutes(hass, entry, client, 6)
    assert _commands(client) == ["6", "5"]


async def test_a_late_start_that_runs_and_ends_during_the_heater_off_queues_no_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 3's start is unconfirmed. While the heater is turned off for
    # its stop, the start lands and the run then ends: nothing is left
    client.state.update({"htd1": "1", "htd14": "0", "ifs2": "0", "ifs4": "0"})
    client.ignore = {"3"}
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, QUICK_CLEAN, True)
    assert _state(hass).unconfirmed == "3"
    client.delay = 4
    client._effects.append((client.read_count + 3, {"ifs2": "3", "ifs4": "2850"}))
    client._effects.append((client.read_count + 5, {"ifs2": "0", "ifs4": "0"}))
    await _switch(hass, QUICK_CLEAN, False)
    assert client.state["htd1"] == "0"
    assert _state(hass).unconfirmed is None
    assert _state(hass).pending_stop is None
    # A new run of program 3, started in the app, is not stopped
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await _minutes(hass, entry, client, 8)
    assert _commands(client) == ["3"]


async def test_pentairs_clock_jumping_ahead_does_not_shorten_the_wait(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Pentair's reports jump 170 s ahead, less than the gap that breaks the
    # watch: by them five minutes pass early, by Home Assistant's clock not
    entry = await _heater_stop(hass, client)
    first = _state(hass).heater_cool_from
    await _minutes(hass, entry, client, 1)
    client.report_age_ms = -110_000
    await _minutes(hass, entry, client, 1)
    assert _state(hass).heater_cool_from == first
    await _walk(hass, entry, client, first + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _poll_at(hass, entry, client, first + 5 * MINUTE)
    assert _commands(client) == ["6", "5"]


async def test_a_jump_in_pentairs_report_times_starts_the_wait_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Home Assistant saw a report every minute, but their own times are
    # four minutes apart: reports between may have been missed
    entry = await _heater_stop(hass, client)
    first = _state(hass).heater_cool_from
    await _minutes(hass, entry, client, 1)
    client.report_age_ms = -180_000
    await _minutes(hass, entry, client, 1)
    assert _state(hass).heater_cool_from == client.clock_ms > first


async def test_a_pump_off_waits_out_priming_at_speed(
    hass: HomeAssistant, client: FieldPump, caplog: pytest.LogCaptureFixture
) -> None:
    # Cooled, but the pump primes: a stop would be refused, so none is tried
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    await _minutes(hass, entry, client, 4)
    client.state.update({"ifs2": "17", "ifs4": "2500"})
    await _minutes(hass, entry, client, 4)
    assert _commands(client) == []
    assert "from a poll" not in caplog.text
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == ["6"]


@pytest.mark.parametrize("field", ["ifs2", "ifs4"])
async def test_a_pump_off_waits_while_what_the_pump_does_cant_be_read(
    hass: HomeAssistant,
    client: FieldPump,
    caplog: pytest.LogCaptureFixture,
    field: str,
) -> None:
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    was = client.state[field]
    client.state[field] = "?"
    await _minutes(hass, entry, client, 8)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_AFTER_HOLD
    assert "from a poll" not in caplog.text
    client.state[field] = was
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == ["6"]


async def test_another_commands_unconfirmed_start_does_not_keep_a_program_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Only the stop's own program's unconfirmed start keeps it waiting
    entry = await _heater_stop(hass, client)
    _state(hass).unconfirmed = "1"
    _state(hass).unconfirmed_written = client.clock_ms
    client.state.update({"ifs2": "0", "ifs4": "0"})
    await _minutes(hass, entry, client, 1)
    assert _state(hass).pending_stop is None


async def test_a_refused_waiting_stop_does_not_put_off_an_enable_the_heater_needs(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The waiting stop is refused in service mode. A minute later the app
    # has the heater on and the pump disabled: its enable is sent at once,
    # not after the wait that follows a failed poll command
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    client.state["ecs1"] = "1"
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == []
    assert _state(hass).stop_after > client.clock_ms
    assert _state(hass).poll_after <= client.clock_ms
    client.state.update(
        {"ecs1": "0", "htd1": "1", "ifs1": "4", "ifs2": "0", "ifs4": "0"}
    )
    await _minutes(hass, entry, client, 2)
    assert _state(hass).pending_stop is None
    assert _commands(client) == ["5"]


async def test_a_report_older_than_one_seen_stops_nothing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # A minute in, a read returns a cached report from before the run, new
    # enough to be trusted: enabled, idle, heater off. The pump is running
    # for the cool-down, so the idle shortcut must not send the pump-off
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    client.state["htd14"] = "150"
    await _minutes(hass, entry, client, 1)
    seen = _state(hass).pending_report
    client.state.update({"ifs2": "0", "ifs4": "0", "htd14": "0"})
    client.report_age_ms = 90_000
    client.clock_ms += 10_000
    await _poll(hass, entry)
    assert _state(hass).pending_report == seen
    assert _commands(client) == []
    # Read again, it still decides nothing
    client.clock_ms += 10_000
    client.report_age_ms += 11_000
    await _poll(hass, entry)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_AFTER_HOLD
    # The newest report again: the wait starts over, and ends as usual
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    client.report_age_ms = 0
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == ["6"]


@pytest.mark.parametrize("how", ["resume", "on_then_off", "start_then_off"])
async def test_a_newer_request_cant_stop_the_pump_inside_the_cool_down(
    hass: HomeAssistant, client: FieldPump, how: str
) -> None:
    # Three minutes after the heater-off the count reads 0 and the
    # heater-off has settled. A newer request drops the waiting stop, and
    # the stop it then makes itself must not go out on those two alone
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 3)
    refusal = pytest.raises(ServiceValidationError, match="a few minutes ago")
    if how == "resume":
        with refusal:
            await hass.services.async_call(
                "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
            )
    elif how == "on_then_off":
        await _switch(hass, PUMP_ENABLED, True)
        with refusal:
            await _switch(hass, PUMP_ENABLED, False)
    else:
        await _switch(hass, QUICK_CLEAN, True)
        with refusal:
            await _switch(hass, QUICK_CLEAN, False)
    assert _state(hass).pending_stop is None
    assert "6" not in _commands(client)
    # Once the window is over, a stop is a stop again
    await _minutes(hass, entry, client, 5)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client)[-2:] == ["6", "5"]


async def test_a_program_speed_is_not_written_while_a_stop_waits(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # A speed write can pause the pump: not during the cool-down
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 3)
    blocker = pump_run_control.speed_write_blocker(hass, INTELLICONNECT_ID)

    def read() -> dict:
        return entry.runtime_data.device_coordinators[0].data["data"]

    assert "cool-down needs" in blocker(read())
    # And once it is dropped, for the rest of the window
    await _switch(hass, PUMP_ENABLED, True)
    assert _state(hass).pending_stop is None
    assert "cool-down needs" in blocker(read())
    await _minutes(hass, entry, client, 5)
    assert blocker(read()) is None


async def test_a_program_speed_is_not_written_while_a_stop_waits_past_the_window(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The count can't be read, so the stop waits on after the window
    entry = await _heater_stop(hass, client)
    client.state["htd14"] = "?"
    await _minutes(hass, entry, client, 12)
    assert _state(hass).pending_stop == ENABLE_NOW
    blocker = pump_run_control.speed_write_blocker(hass, INTELLICONNECT_ID)
    device = entry.runtime_data.device_coordinators[0].data["data"]
    assert "cool-down needs" in blocker(device)


async def test_an_older_report_with_the_heater_on_drops_nothing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # A cached report from before the heater-off, new enough to trust
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 1)
    client.state.update({"htd1": "1", "ifs2": "0", "ifs4": "0"})
    client.report_age_ms = 90_000
    client.clock_ms += 10_000
    await _poll(hass, entry)
    assert _state(hass).pending_stop == ENABLE_NOW
    client.state.update({"htd1": "0", "ifs2": "3", "ifs4": "2850"})
    client.report_age_ms = 0
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == ["6", "5"]


async def test_a_menu_not_known_keeps_a_program_stop_waiting(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Menu 9 was seen while the heater fired (2026-12-24): not the end of
    # the program's run, as far as is known
    entry = await _heater_stop(hass, client)
    client.state["ifs2"] = "9"
    await _minutes(hass, entry, client, 8)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_NOW
    client.state["ifs2"] = "3"
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == ["6", "5"]


async def test_an_idle_report_between_two_runs_sends_no_pump_off(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # One schedule ends and the next starts: the report between reads idle
    # with the cool-down counting. The next run's flow is not taken away
    entry = await _heater_stop(hass, client, PUMP_ENABLED)
    client.state.update({"ifs2": "0", "ifs4": "0", "htd14": "150"})
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == []
    client.state.update({"ifs2": "1", "ifs4": "1800"})
    await _minutes(hass, entry, client, 1)
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_AFTER_HOLD


async def test_a_waiting_stop_is_decided_again_on_the_commands_own_read(
    hass: HomeAssistant, client: FieldPump, caplog: pytest.LogCaptureFixture
) -> None:
    # The poll's report reads cooled; the read the stop makes itself, the
    # last before the write, shows the count running: it waits on, quietly
    entry = await _heater_stop(hass, client)
    first = _state(hass).heater_cool_from
    await _walk(hass, entry, client, first + 5 * MINUTE - 1)
    assert _commands(client) == []
    client._effects.append((client.read_count + 2, {"htd14": "100"}))
    await _poll_at(hass, entry, client, first + 5 * MINUTE)
    assert client.state["htd14"] == "100"
    assert _commands(client) == []
    assert _state(hass).pending_stop == ENABLE_NOW
    assert "from a poll" not in caplog.text


async def test_a_heater_off_that_never_went_out_can_be_tried_again_at_once(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Pentair refuses the heater-off write: nothing changed, the heater is
    # still on. The next press is not told it "was turned off moments ago"
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    original = client.update_device

    def refuse(device_id: str, fields: dict[str, str]) -> Any:
        response = requests.Response()
        response.status_code = 400
        raise requests.HTTPError(response=response)

    client.update_device = refuse
    with pytest.raises(HomeAssistantError):
        await _switch(hass, QUICK_CLEAN, False)
    assert client.state["htd1"] == "1"
    assert _state(hass).pending_stop is None
    client.update_device = original
    client.clock_ms += 30_000
    await _poll(hass, entry)
    await _switch(hass, QUICK_CLEAN, False)
    assert client.state["htd1"] == "0"
    assert _state(hass).pending_stop == ENABLE_NOW
    assert _commands(client) == []


async def test_a_stop_is_not_refused_for_a_cool_down_already_waited_out(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The waiting stop went out at five minutes. A program started and
    # stopped a minute later is inside the window by the clock, but the
    # cool-down it is for was watched to its end
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 6)
    assert _commands(client) == ["6", "5"]
    assert _state(hass).heater_off_at is None
    assert _state(hass).cool_window_from is None
    await _switch(hass, QUICK_CLEAN, True)
    await _minutes(hass, entry, client, 1)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5", "3", "6", "5"]


async def test_a_wait_that_started_again_is_kept_once_the_stop_is_dropped(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Reports stop from minute 4 to minute 10, so the heater was not
    # watched and the five minutes start again. Resume drops the waiting
    # stop a moment later: its own stop must not go out on the window from
    # the heater-off ten minutes ago, which is over
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    client.clock_ms += 6 * MINUTE
    await _poll(hass, entry)
    again = _state(hass).heater_cool_from
    assert again == client.clock_ms
    assert _state(hass).pending_stop == ENABLE_NOW
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    assert _state(hass).pending_stop is None
    await _minutes(hass, entry, client, 4)
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    assert _commands(client) == []


async def test_a_cached_report_during_the_heater_off_does_not_end_the_run(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # One read while the heater is turned off returns a cached report from
    # a minute before, reading idle; the reports after show program 3
    # still running. The stop is queued all the same
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    client.delay = 4
    read = client.get_device
    calls = {"n": 0}

    def cached(device_id: str) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] != 3:
            return read(device_id)
        was = dict(client.state), client.report_age_ms
        client.state.update({"ifs2": "0", "ifs4": "0"})
        client.report_age_ms = 60_000
        try:
            return read(device_id)
        finally:
            client.report_age_ms = was[1]
            client.state.update({"ifs2": was[0]["ifs2"], "ifs4": was[0]["ifs4"]})

    with patch.object(client, "get_device", cached):
        await _switch(hass, QUICK_CLEAN, False)
    assert calls["n"] > 3
    assert client.state["htd1"] == "0"
    assert _state(hass).pending_stop == ENABLE_NOW
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == ["6", "5"]


async def test_a_break_found_by_the_newer_requests_own_read_starts_the_window_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The count can't be read for eight minutes, so the stop waits on. Then
    # Resume is pressed, and its own read is the first to show the count
    # risen: a heater cycle nobody saw. The stop Resume makes is refused
    # for a window from that read, though the one from the heater-off
    # eight minutes ago is over
    async def resume() -> None:
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )

    entry = await _heater_stop(hass, client)
    client.state["htd14"] = "?"
    await _minutes(hass, entry, client, 8)
    assert _state(hass).pending_stop == ENABLE_NOW
    client.state["htd14"] = "50"
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await resume()
    assert _state(hass).pending_stop is None
    assert _state(hass).cool_window_from == client.clock_ms
    client.state["htd14"] = "0"
    await _minutes(hass, entry, client, 4)
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await resume()
    assert _commands(client) == []


async def test_a_speed_writes_read_of_the_heater_on_drops_the_waiting_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # At 4.5 minutes a program speed edit reads the heater on and is
    # refused. Half a minute later a poll reads it off with the count at 0:
    # the stop must not go out, the heater having been seen on since
    entry = await _heater_stop(hass, client)
    first = _state(hass).heater_cool_from
    await _walk(hass, entry, client, first + 4 * MINUTE)
    client.state["htd1"] = "1"
    client.clock_ms += 30_000
    blocker = pump_run_control.speed_write_blocker(hass, INTELLICONNECT_ID)
    assert "heater is on" in blocker(client.get_device(INTELLICONNECT_ID)["data"])
    assert _state(hass).pending_stop is None
    client.state["htd1"] = "0"
    await _minutes(hass, entry, client, 3)
    assert _commands(client) == []


async def test_a_superseded_stop_is_saved_as_superseded(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    await _heater_stop(hass, client)
    state = _state(hass)
    before = pump_run_control._saved_view(state)
    pump_run_control._supersede_pending(state, "a test")
    assert state.pending_stop is not None
    assert pump_run_control._saved_view(state) != before
    # Shown as gone at once, and never sent
    assert pump_run_control.pending_stop(hass, INTELLICONNECT_ID) is None
    pump_run_control._async_save(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    saved = _saved(hass_storage)
    assert saved["pending_stop"] == ENABLE_NOW
    assert saved["pending_superseded_by"] == "a test"


async def test_a_superseded_stop_restored_is_dropped_only_after_its_read_is_watched(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    # Superseded before a restart, by a request whose read failed. The
    # heater-off is long past. The first report after the restart is
    # watched before the stop is dropped: the restart is a gap in the watch
    # of the heater, so a stop asked for right after is refused
    client.state.update({"htd1": "0", "htd14": "0"})
    _seed(
        hass_storage,
        pending_stop=ENABLE_NOW,
        pending_asked=client.clock_ms - 20 * MINUTE,
        pending_program=3,
        pending_superseded_by="Pump enabled on",
        heater_off_at=client.clock_ms - 20 * MINUTE,
    )
    await setup_integration(hass, client)
    assert _state(hass).pending_stop is None
    assert _state(hass).cool_window_from is not None
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    assert _commands(client) == []


async def test_two_cached_reports_in_a_row_drop_nothing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The newest report shows program 3 running. Two reads then return
    # cached reports, two minutes and one minute older, the second reading
    # idle from before the run: it is older than the newest seen too
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 3)
    newest = _state(hass).pending_report
    client.report_age_ms = 121_000
    await _poll(hass, entry)
    client.state.update({"ifs2": "0", "ifs4": "0"})
    client.report_age_ms = 62_000
    await _poll(hass, entry)
    assert newest - 120_000 < client.clock_ms - 62_000 < newest
    assert _state(hass).pending_stop == ENABLE_NOW
    assert _state(hass).pending_newest == newest
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    client.report_age_ms = 0
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == ["6", "5"]


async def test_a_break_seen_as_the_stop_is_dropped_starts_the_window_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Reports stop from minute 4 to minute 10, and the first one after
    # shows program 1 running: the stop for program 3 is dropped on it.
    # The heater was not watched for six minutes all the same, so a Resume
    # right after is refused, though the window from the heater-off is over
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    client.clock_ms += 6 * MINUTE
    client.state.update({"ifs2": "1", "ifs4": "1800"})
    await _poll(hass, entry)
    assert _state(hass).pending_stop is None
    assert _state(hass).cool_window_from == client.clock_ms
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    assert _commands(client) == []


async def test_a_window_that_started_again_is_saved(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    # The watch broke at minute 10 and the stop was then dropped by Resume
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    client.clock_ms += 6 * MINUTE
    await _poll(hass, entry)
    broke = client.clock_ms
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    await hass.async_block_till_done()
    saved = hass_storage["pentair_cloud.pump_run"]["data"][INTELLICONNECT_ID]
    assert saved["cool_window_from"] == broke
    assert saved["pending_stop"] is None


async def test_a_saved_window_still_refuses_a_stop_after_a_restart(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    # Saved a minute ago, with the heater-off itself long past and no stop
    # waiting: a Resume after the restart is refused for the rest of it
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {
            INTELLICONNECT_ID: {
                "heater_off_at": client.clock_ms - 11 * MINUTE,
                "cool_window_from": client.clock_ms - MINUTE,
            }
        },
    }
    client.state.update({"htd1": "0", "htd14": "0"})
    await setup_integration(hass, client)
    assert _state(hass).cool_window_from is not None
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    assert _commands(client) == []


async def test_a_cached_reports_count_does_not_hide_a_rise(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Counts 240 then 180 on current reports. A cached report then reads
    # 240 again, and the next current one 210: up from 180, a heater cycle
    # nobody saw, though down from the cached 240. The wait starts again
    entry = await _heater_stop(hass, client)
    client.state["htd14"] = "240"
    await _minutes(hass, entry, client, 1)
    client.state["htd14"] = "180"
    await _minutes(hass, entry, client, 1)
    client.report_age_ms = 61_000
    client.state["htd14"] = "240"
    await _poll(hass, entry)
    assert _state(hass).pending_count == 180
    client.report_age_ms = 0
    client.state["htd14"] = "210"
    client.clock_ms += MINUTE
    await _poll(hass, entry)
    assert _state(hass).heater_cool_from == client.clock_ms


async def test_a_break_seen_as_the_stop_is_given_up_starts_the_window_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Reports stop at minute 4 and come back at minute 31, past the half
    # hour: the stop is given up on that report. The heater was not watched
    # meanwhile, so a Resume right after is refused
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    client.clock_ms += 27 * MINUTE
    await _poll(hass, entry)
    assert _state(hass).pending_stop is None
    assert _state(hass).cool_window_from == client.clock_ms
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    assert _commands(client) == []


async def test_a_program_speed_writes_read_is_watched_though_refused_for_its_speed(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The program's speed type can't be read, which refuses the write by
    # itself. The caller's check still sees the read: with the heater on in
    # it, the waiting stop is dropped
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    wrote: dict[str, Any] = {}

    async def capture(*args: Any, **kwargs: Any) -> None:
        wrote["write"] = args[3]

    coordinator = entry.runtime_data.device_coordinators[0]
    with patch.object(pump_control, "async_set_field", capture):
        await pump_control.async_set_program_speed(
            hass,
            coordinator,
            PumpProgram(1, speed="ifd4", set_type="ifd22"),
            2000,
            unless=pump_run_control.speed_write_blocker(hass, INTELLICONNECT_ID),
        )
    client.state["htd1"] = "1"
    client.clock_ms += 30_000
    device = client.get_device(INTELLICONNECT_ID)["data"]
    device["fields"].pop("ifd22", None)
    assert "speed type" in wrote["write"].blocker(device)
    assert _state(hass).pending_stop is None


async def test_a_cached_report_read_first_after_the_stop_is_queued_decides_nothing(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The very first poll after the heater-off returns a cached report
    # from a minute before, reading idle
    entry = await _heater_stop(hass, client)
    newest = _state(hass).pending_newest
    assert newest is not None
    client.state.update({"ifs2": "0", "ifs4": "0"})
    client.report_age_ms = 61_000
    await _poll(hass, entry)
    assert client.clock_ms - 61_000 < newest
    assert _state(hass).pending_stop == ENABLE_NOW
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    client.report_age_ms = 0
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == ["6", "5"]


async def test_a_cached_report_read_first_after_a_restart_decides_nothing(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    # A stop for program 3 was waiting when Home Assistant stopped. The
    # first report read after the restart is a cached one from before the
    # newest saved, reading idle
    client.state.update({"htd1": "0", "htd14": "0", "ifs2": "0", "ifs4": "0"})
    client.report_age_ms = 61_000
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {
            INTELLICONNECT_ID: {
                "heater_off_at": client.clock_ms - 2 * MINUTE,
                "pending_stop": ENABLE_NOW,
                "pending_asked": client.clock_ms - 2 * MINUTE,
                "pending_program": 3,
                "pending_newest": client.clock_ms - 5_000,
            }
        },
    }
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    assert _state(hass).pending_stop == ENABLE_NOW
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    client.report_age_ms = 0
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == ["6", "5"]


async def test_the_newest_report_seen_is_saved_with_the_waiting_stop(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    await _heater_stop(hass, client)
    await hass.async_block_till_done()
    saved = hass_storage["pentair_cloud.pump_run"]["data"][INTELLICONNECT_ID]
    assert saved["pending_stop"] == ENABLE_NOW
    assert saved["pending_newest"] == _state(hass).pending_newest is not None


async def test_a_stop_is_refused_soon_after_the_heater_was_seen_on(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The heater runs, and is turned off in the app. The count still reads
    # 0, as it can for the first minutes. A stop a minute later is refused,
    # with no stop waiting and no heater-off of Home Assistant's own
    client.state.update({"htd1": "1", "htd14": "0"})
    entry = await setup_integration(hass, client)
    await _minutes(hass, entry, client, 2)
    seen = _state(hass).heater_seen_on
    assert seen == client.clock_ms
    client.state["htd1"] = "0"
    await _minutes(hass, entry, client, 1)
    assert _state(hass).heater_seen_on == seen
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await _switch(hass, QUICK_CLEAN, False)
    blocker = pump_run_control.speed_write_blocker(hass, INTELLICONNECT_ID)
    device = entry.runtime_data.device_coordinators[0].data["data"]
    assert "cool-down needs" in blocker(device)
    assert _commands(client) == []
    assert client.state["htd1"] == "0"
    # Once the window from the last read of it on is over, it goes through
    await _walk(hass, entry, client, seen + HEATER_COOL_WINDOW * 1000 + 1000)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5"]


async def test_a_stop_dropped_for_the_heater_on_again_leaves_a_window(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The stop waits ten minutes on a count that can't be read, past the
    # window from the heater-off. Then the heater reads on, which drops it,
    # and a minute later off with the count at 0. A Resume then is refused
    entry = await _heater_stop(hass, client)
    client.state["htd14"] = "?"
    await _minutes(hass, entry, client, 10)
    assert _state(hass).pending_stop == ENABLE_NOW
    client.state.update({"htd1": "1", "htd14": "0"})
    await _minutes(hass, entry, client, 1)
    assert _state(hass).pending_stop is None
    client.state["htd1"] = "0"
    await _minutes(hass, entry, client, 1)
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    assert _commands(client) == []


async def test_the_heater_read_on_by_a_commands_own_reads_is_noted(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The heater comes on while a start is being confirmed, and is turned
    # off in the app before any poll. Only the start's own reads saw it on.
    # A stop right after, with the count at 0, is refused all the same
    client.state.update({"ifs2": "0", "ifs4": "0", "htd1": "0", "htd14": "0"})
    await setup_integration(hass, client)
    client.delay = 3
    client._effects.append((client.read_count + 2, {"htd1": "1"}))
    await _switch(hass, QUICK_CLEAN, True)
    assert client.state["htd1"] == "1"
    assert _state(hass).heater_seen_on is not None
    client.state["htd1"] = "0"
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["3"]


async def test_the_heater_read_on_at_setup_is_noted(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The first report, read before any poll, shows the heater on. It is
    # turned off in the app and a stop asked for before the next poll
    client.state.update({"htd1": "1", "htd14": "0"})
    await setup_integration(hass, client)
    assert _state(hass).heater_seen_on is not None
    client.state["htd1"] = "0"
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == []


async def test_a_waiting_stop_is_given_up_while_reports_stay_stale(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The device stops reporting: its last report goes stale and stays so.
    # The stop is still given up at the half hour, and a stop asked for
    # when reports come back is refused, the heater not having been watched
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 2)
    for minute in range(3, 32):
        client.report_age_ms = (minute - 2) * MINUTE
        await _minutes(hass, entry, client, 1)
    assert _state(hass).pending_stop is None
    assert _commands(client) == []
    # Reports come back (one poll, so the button is available again)
    client.report_age_ms = 0
    await _poll(hass, entry)
    with pytest.raises(ServiceValidationError, match="a few minutes ago"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
        )
    assert _commands(client) == []


async def test_the_report_read_at_setup_can_end_a_restored_stops_run(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    # A stop for program 3 was waiting when Home Assistant stopped. The
    # report read at setup shows program 1 running, so that run is over.
    # Program 3 is then started in the app before the first poll: it is a
    # new run, and is not stopped
    client.state.update({"htd1": "0", "htd14": "0", "ifs2": "1", "ifs4": "1800"})
    hass_storage["pentair_cloud.pump_run"] = {
        "version": 1,
        "key": "pentair_cloud.pump_run",
        "data": {
            INTELLICONNECT_ID: {
                "heater_off_at": client.clock_ms - 2 * MINUTE,
                "pending_stop": ENABLE_NOW,
                "pending_asked": client.clock_ms - 2 * MINUTE,
                "pending_program": 3,
            }
        },
    }
    entry = await setup_integration(hass, client)
    assert _state(hass).pending_stop is None
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await _minutes(hass, entry, client, 8)
    assert _commands(client) == []


async def test_the_heater_read_on_while_a_command_runs_drops_the_waiting_stop(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Another command holds the lock when a report shows the heater on, and
    # the heater reads off again by the next. The stop is dropped on that
    # report all the same: it is watched, though nothing is sent on it
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    state = _state(hass)
    await state.lock.acquire()
    try:
        client.state["htd1"] = "1"
        await _poll(hass, entry)
        assert state.pending_stop is None
    finally:
        state.lock.release()
    client.state["htd1"] = "0"
    await _minutes(hass, entry, client, 1)
    await _minutes(hass, entry, client, 8)
    assert _commands(client) == []


async def test_the_heater_read_on_while_a_command_runs_is_told_without_a_clock(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # As above, with Home Assistant's clock put back an hour meanwhile: the
    # read is counted, not timed
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 4)
    state = _state(hass)
    back = lambda: client.clock_ms - 3_600_000
    with (
        patch.object(pump_run_control, "_now_ms", back),
        patch.object(relay_control, "_now_ms", back),
    ):
        await state.lock.acquire()
        try:
            client.state["htd1"] = "1"
            await _poll(hass, entry)
        finally:
            state.lock.release()
        client.state["htd1"] = "0"
        await _minutes(hass, entry, client, 1)
        assert state.pending_stop is None
    assert _commands(client) == []


async def test_a_break_in_the_watch_seen_while_a_command_runs_starts_the_wait_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # At 4.5 minutes a report can't read the heater's mode, while another
    # command holds the lock. The wait starts again from it all the same,
    # so the stop does not go out at five minutes
    entry = await _heater_stop(hass, client)
    state = _state(hass)
    first = state.heater_cool_from
    await _walk(hass, entry, client, first + 4 * MINUTE)
    await state.lock.acquire()
    try:
        client.state["htd1"] = "?"
        client.clock_ms += 30_000
        await _poll(hass, entry)
    finally:
        state.lock.release()
    client.state["htd1"] = "0"
    await _minutes(hass, entry, client, 1)
    again = state.heater_cool_from
    assert again > first + 4 * MINUTE
    await _walk(hass, entry, client, again + 5 * MINUTE - 1)
    assert _commands(client) == []
    await _minutes(hass, entry, client, 2)
    assert _commands(client) == ["6", "5"]


async def test_the_newest_report_seen_is_saved_as_it_moves(
    hass: HomeAssistant, client: FieldPump, hass_storage: dict[str, Any]
) -> None:
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 3)
    await hass.async_block_till_done(wait_background_tasks=True)
    newest = _state(hass).pending_newest
    assert newest >= client.clock_ms - 5_000
    assert _saved(hass_storage)["pending_newest"] == newest


async def test_a_waited_stop_ends_a_window_that_had_started_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The watch breaks once (a count that rises), the wait starts again and
    # the stop goes out at its end. A program started and stopped a minute
    # later is not refused for the window from that break
    entry = await _heater_stop(hass, client)
    await _minutes(hass, entry, client, 1)
    client.state["htd14"] = "120"
    await _minutes(hass, entry, client, 1)
    assert _state(hass).cool_window_from is not None
    client.state["htd14"] = "0"
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == ["6", "5"]
    assert _state(hass).cool_window_from is None
    await _switch(hass, QUICK_CLEAN, True)
    await _minutes(hass, entry, client, 1)
    await _switch(hass, QUICK_CLEAN, False)
    assert _commands(client) == ["6", "5", "3", "6", "5"]


async def test_the_earliest_a_waiting_stop_can_go_is_not_guessed(
    hass: HomeAssistant, client: FieldPump
) -> None:
    await _heater_stop(hass, client)
    state = _state(hass)
    asked, earliest = pump_run_control.pending_stop(hass, INTELLICONNECT_ID)
    assert earliest == state.heater_cool_from + 5 * MINUTE
    # No start for the wait yet, as after a restart with no report read
    state.heater_cool_from = None
    assert pump_run_control.pending_stop(hass, INTELLICONNECT_ID) == (asked, None)


# An override shown in place of the program (menu 9, as when the heater fires)

DAILY_SKIM = "switch.pool_program_2_daily_skim"
FIRING = {"ifs2": "9", "ifs4": "3075", "htd1": "3", "htd14": "0"}


async def test_a_program_switch_stays_on_while_an_override_is_shown(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    assert hass.states.get(QUICK_CLEAN).state == "on"
    client.state.update(FIRING)
    await _poll(hass, entry)
    assert _state(hass).last_program == 3
    assert hass.states.get(QUICK_CLEAN).state == "on"
    assert hass.states.get(DAILY_SKIM).state == "off"
    # The program shows again once the override ends
    client.state.update({"ifs2": "3", "ifs4": "2850", "htd1": "0"})
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "on"


async def test_the_switch_stops_its_program_under_an_override_with_the_heater_on(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update(FIRING)
    await _poll(hass, entry)
    await _switch(hass, QUICK_CLEAN, False)
    assert _other_writes(client) == [{"htd1": "0"}]
    assert _commands(client) == []
    state = _state(hass)
    assert state.pending_stop == ENABLE_NOW
    assert state.pending_program == 3
    # Still on while the override is shown over it, and once it shows again
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "on"
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await _minutes(hass, entry, client, 7)
    assert _commands(client) == ["6", "5"]


async def test_another_programs_switch_does_nothing_under_an_override(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update(FIRING)
    await _poll(hass, entry)
    await _switch(hass, DAILY_SKIM, False)
    assert client.writes == []
    assert _state(hass).pending_stop is None


async def test_a_program_not_seen_before_the_override_reads_off(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Home Assistant started while the override was already shown: which
    # program is under it is not known, so no switch claims it
    client.state.update(FIRING)
    entry = await setup_integration(hass, client)
    await _poll(hass, entry)
    assert _state(hass).last_program is None
    assert hass.states.get(QUICK_CLEAN).state == "off"
    await _switch(hass, QUICK_CLEAN, False)
    assert client.writes == []


async def test_an_idle_pump_between_forgets_the_program(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update({"ifs2": "0", "ifs4": "0"})
    await _poll(hass, entry)
    assert _state(hass).last_program is None
    client.state.update(FIRING)
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "off"


async def test_an_override_at_no_speed_or_disabled_shows_no_program(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update({**FIRING, "ifs4": "0"})
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "off"
    assert _state(hass).last_program is None


async def test_an_older_report_drops_the_program_under_an_override(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update(FIRING)
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "on"
    # A cached report, from before the one just read
    client.report_age_ms = 60_000
    await _poll(hass, entry)
    assert _state(hass).last_program is None
    assert hass.states.get(QUICK_CLEAN).state == "off"


async def test_turning_on_the_program_under_an_override_still_sends_its_start(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The program remembered may be out of date (another started in the
    # app, unseen), so the start is not skipped
    entry = await setup_integration(hass, client)
    client.state.update(FIRING)
    await _poll(hass, entry)
    client.ignore.add("3")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, QUICK_CLEAN, True)
    assert _commands(client) == ["3"]
    # Its own start being unconfirmed doesn't hide it
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "on"


def test_an_override_counts_only_enabled_and_turning() -> None:
    from custom_components.pentair_cloud.pump_run import overridden

    on = {"ifs1": "10", "ifs2": "9", "ifs4": "3075"}
    assert overridden(on)
    assert not overridden({**on, "ifs1": "4"})
    assert not overridden({**on, "ifs4": "0"})
    assert not overridden({**on, "ifs2": "3"})
    assert not overridden({**on, "ifs4": "?"})


async def test_a_start_sent_under_an_override_forgets_the_program_under_it(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # The start may take effect under the override, where no report shows
    # it: which program runs there is no longer known
    entry = await setup_integration(hass, client)
    client.state.update(FIRING)
    await _poll(hass, entry)
    client.ignore.add("2")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, DAILY_SKIM, True)
    assert _commands(client) == ["2"]
    assert _state(hass).unconfirmed == "2"
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "off"
    client.writes.clear()
    await _switch(hass, QUICK_CLEAN, False)
    assert client.writes == []


async def test_a_start_not_shown_yet_leaves_no_program_known_under_an_override(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 2's start is sent while 3 runs, and reads after it still show
    # 3. It may take effect once the override hides the program
    entry = await setup_integration(hass, client)
    client.ignore.add("2")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, DAILY_SKIM, True)
    await _poll(hass, entry)
    assert _state(hass).last_program is None
    client.state.update(FIRING)
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "off"
    assert hass.states.get(DAILY_SKIM).state == "off"
    # Once it shows, it is the one known
    client.state.update({"ifs2": "2", "ifs4": "1450", "htd1": "0"})
    await _poll(hass, entry)
    client.state.update(FIRING)
    await _poll(hass, entry)
    assert hass.states.get(DAILY_SKIM).state == "on"
    assert hass.states.get(QUICK_CLEAN).state == "off"


async def test_a_start_the_pump_never_got_keeps_the_program_under_an_override(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update(FIRING)
    await _poll(hass, entry)
    response = requests.Response()
    response.status_code = 400
    client.write_error = requests.HTTPError(response=response)
    with pytest.raises(HomeAssistantError, match="nothing changed"):
        await _switch(hass, DAILY_SKIM, True)
    client.write_error = None
    await _poll(hass, entry)
    assert _state(hass).last_program == 3
    assert hass.states.get(QUICK_CLEAN).state == "on"


async def test_a_start_taken_as_dropped_lets_the_program_be_known_again(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.ignore.add("2")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, DAILY_SKIM, True)
    await _minutes(hass, entry, client, 5)
    assert _state(hass).last_program is None
    # Taken as dropped 15 minutes after it was sent, like any command
    await _minutes(hass, entry, client, 12)
    assert _state(hass).unconfirmed is None
    assert _state(hass).last_program == 3
    client.state.update(FIRING)
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "on"


async def test_a_stop_that_shows_lets_a_later_program_be_known(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.ignore.add("2")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, DAILY_SKIM, True)
    await _poll(hass, entry)
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: RESUME}, blocking=True
    )
    assert _commands(client) == ["2", "6", "5"]
    # A program a schedule then starts is known through an override
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await _poll(hass, entry)
    client.state.update(FIRING)
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "on"


async def test_an_unconfirmed_stop_or_enable_is_not_another_programs_start(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.state.update(FIRING)
    await _poll(hass, entry)
    state = _state(hass)
    for command, known in (("6", True), ("5", True), ("3", True), ("2", False)):
        state.unconfirmed = command
        assert pump_run_control._other_start(state, 3) is not known
    state.unconfirmed = None


async def test_a_start_under_an_override_is_not_forgotten_when_taken_as_dropped(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 2's start may have taken effect under the override. Once it
    # is taken as dropped, program 3 is still not the one known to run
    entry = await setup_integration(hass, client)
    client.state.update(FIRING)
    await _poll(hass, entry)
    client.ignore.add("2")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, DAILY_SKIM, True)
    await _minutes(hass, entry, client, 17)
    assert _state(hass).unconfirmed is None
    assert _state(hass).last_program is None
    assert hass.states.get(QUICK_CLEAN).state == "off"
    client.writes.clear()
    client.ignore.add("3")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, QUICK_CLEAN, True)
    assert _commands(client) == ["3"]


async def test_the_report_a_start_expires_on_still_shows_the_program(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.ignore.add("2")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, DAILY_SKIM, True)
    state = _state(hass)
    await _poll(hass, entry)
    while state.unconfirmed is not None:
        assert state.last_program is None
        await _minutes(hass, entry, client, 1)
    # The same report that took the start as dropped shows program 3
    assert state.last_program == 3


async def test_a_confirmed_start_is_known_at_once_after_anothers_unconfirmed_one(
    hass: HomeAssistant, client: FieldPump
) -> None:
    entry = await setup_integration(hass, client)
    client.ignore.add("2")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, DAILY_SKIM, True)
    await _poll(hass, entry)
    assert _state(hass).last_program is None
    # Program 3's start is sent again, as the latest, and confirmed
    await _switch(hass, QUICK_CLEAN, True)
    assert _commands(client) == ["2", "3"]
    assert _state(hass).unconfirmed is None
    assert _state(hass).last_program == 3


async def test_the_switch_goes_off_at_once_when_anothers_start_hides_its_program(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # No poll after the start times out: the switch is written again on
    # the change to what is remembered
    entry = await setup_integration(hass, client)
    client.state.update(FIRING)
    await _poll(hass, entry)
    assert hass.states.get(QUICK_CLEAN).state == "on"
    client.ignore.add("2")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _switch(hass, DAILY_SKIM, True)
    await hass.async_block_till_done()
    assert hass.states.get(QUICK_CLEAN).state == "off"


async def test_the_switch_goes_off_while_anothers_start_waits_to_be_confirmed(
    hass: HomeAssistant, client: FieldPump
) -> None:
    # Program 2's start may already run under the override while its
    # confirmation is waited for
    entry = await setup_integration(hass, client)
    client.state.update(FIRING)
    await _poll(hass, entry)
    client.ignore.add("2")
    seen: list[str] = []
    read = client.get_device

    def watched(device_id: str) -> dict[str, Any]:
        if _commands(client) == ["2"]:
            seen.append(hass.states.get(QUICK_CLEAN).state)
        return read(device_id)

    with (
        patch.object(client, "get_device", watched),
        pytest.raises(HomeAssistantError, match="did not confirm"),
    ):
        await _switch(hass, DAILY_SKIM, True)
    # Off from the second read made after the write, not only at the end
    assert len(seen) > 3
    assert "on" not in seen[2:]
    assert _state(hass).sending is None
