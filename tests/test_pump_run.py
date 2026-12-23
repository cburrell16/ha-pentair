"""IntelliConnect pump program start and stop tests against Home Assistant."""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest
import requests

try:
    from pytest_homeassistant.common import async_fire_time_changed
except ImportError:
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.pentair_cloud import pump_run_control, relay_control, switch
from custom_components.pentair_cloud.pump_run import (
    RUN_PROGRAMS,
    heater_blocker,
    is_running,
    priming,
    pump_enabled,
    running_program,
    shows,
    start_blocker,
    stop_blocker,
    stopped,
)
from custom_components.pentair_cloud.pump_run_control import (
    DATA_RUN,
    ENABLE_RETRY,
    RunState,
    async_run_program,
)
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from tests.conftest import (
    INTELLICONNECT_ID,
    FakeIntelliConnect,
    relay_fields,
    setup_integration,
)

QUICK_CLEAN = "switch.pool_program_3_quick_clean"
PUMP_ENABLED = "switch.pool_pump_enabled"
ENABLED_SENSOR = "binary_sensor.pool_pump_enabled"
FAST = {"verify_timeout": 0.3, "verify_interval": 0.01}
NAMES = ("Normal circulation", "Daily Skim", "Quick clean", "In floor cleaning")
SPEEDS = {1: 1600, 2: 1450, 3: 2850, 4: 2955}


def status(
    enabled: str | None = "10",
    menu: str | None = "0",
    rpm: str | None = "0",
    alarm: str | None = "0",
    service: str | None = "0",
    heater: str | None = "0",
    names: tuple[str | None, ...] = NAMES,
) -> dict[str, Any]:
    """Return the device's fields with the pump's status, idle and enabled."""
    values: dict[str, str | None] = {
        "ifs1": enabled,
        "ifs2": menu,
        "ifs4": rpm,
        "ifs18": alarm,
        "ecs1": service,
        "htd1": heater,
    }
    for number, name in enumerate(names, start=1):
        # The app's names have a leading space
        values[f"p{number + 4}"] = None if name is None else f" {name}"
    return relay_fields() | {
        key: {"value": value, "name": key}
        for key, value in values.items()
        if value is not None
    }


class FakePump(FakeIntelliConnect):
    """An IntelliConnect whose pump acts on ``c1`` like the one watched.

    A command takes effect `delay` reads after it is written, and a program
    first primes (``ifs2`` 17) for `priming` reads. Setting `acts` to False
    models a device that never acts on the command.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(status(**kwargs))
        self.state = {
            key: value["value"]
            for key, value in self.reads[0].items()
            if key.startswith(("ifs", "ecs", "htd"))
        }
        self.delay = 1
        self.priming = 2
        self.acts = True
        self.ignore: set[str] = set()
        # After a write, the device sends this many more reports, then stops
        self.reports_after_write: int | None = None
        self._reports_left: int | None = None
        # After a write, reads fail until this is cleared
        self.fail_reads_after_write = False
        self._effects: list[tuple[int, dict[str, str]]] = []

    def get_device(self, device_id: str) -> dict[str, Any]:
        due = [effect for at, effect in self._effects if at <= self.read_count + 1]
        self._effects = [
            (at, effect) for at, effect in self._effects if at > self.read_count + 1
        ]
        for effect in due:
            self.state.update(effect)
        self.reads = [
            self.reads[0]
            | {key: {"value": value, "name": key} for key, value in self.state.items()}
        ]
        if self._reports_left is not None:
            self.reports = self._reports_left > 0
            self._reports_left -= 1
        return super().get_device(device_id)

    def update_device(self, device_id: str, fields: dict[str, str]) -> dict[str, Any]:
        result = super().update_device(device_id, fields)
        self._reports_left = self.reports_after_write
        if self.fail_reads_after_write:
            self.read_error = requests.ConnectionError("dropped")
        value = fields.get("c1")
        if not self.acts or value is None or value in self.ignore:
            return result
        at = self.read_count + self.delay
        if value == "6":
            self._effects.append((at, {"ifs1": "4", "ifs2": "0", "ifs4": "0"}))
        elif value == "5":
            self._effects.append((at, {"ifs1": "10"}))
        else:
            self._effects.append((at, {"ifs1": "10", "ifs2": "17", "ifs4": "2000"}))
            self._effects.append(
                (
                    at + self.priming,
                    {"ifs2": value, "ifs4": str(SPEEDS[int(value)])},
                )
            )
        return result


@pytest.fixture
def client() -> FakePump:
    """Return a fake client whose pump is enabled and idle."""
    return FakePump()


@pytest.fixture(autouse=True)
def run_env(
    client: FakePump, enable_custom_integrations: None
) -> Iterator[dict[str, int]]:
    """Run commands on the fake's clock, with a short wait for confirmation.

    `skew_ms` moves Home Assistant's clock against Pentair's.
    """
    env = {"skew_ms": 0}
    with (
        patch.object(
            relay_control, "_now_ms", lambda: client.clock_ms + env["skew_ms"]
        ),
        patch.object(
            pump_run_control, "_now_ms", lambda: client.clock_ms + env["skew_ms"]
        ),
        patch.object(switch, "async_run_program", partial(async_run_program, **FAST)),
        # What a poll sends waits as briefly
        patch.object(pump_run_control, "VERIFY_TIMEOUT", FAST["verify_timeout"]),
        patch.object(pump_run_control, "VERIFY_INTERVAL", FAST["verify_interval"]),
        # The entity's availability uses the wall clock
        patch.object(switch.time, "time", lambda: client.clock_ms / 1000),
    ):
        yield env


async def _call(hass: HomeAssistant, service: str, entity: str = QUICK_CLEAN) -> None:
    await hass.services.async_call(
        "switch", service, {ATTR_ENTITY_ID: entity}, blocking=True
    )


def _state(hass: HomeAssistant) -> RunState:
    return hass.data[DATA_RUN][INTELLICONNECT_ID]


async def _async_run(hass: HomeAssistant, want_on: bool, number: int = 3) -> None:
    """Run a command directly, as a refused one leaves the entity unchanged."""
    entry = hass.config_entries.async_entries("pentair_cloud")[0]
    device = entry.runtime_data.device_coordinators[0]
    await async_run_program(hass, device, RUN_PROGRAMS[number - 1], want_on, **FAST)


def _commands(client: FakePump) -> list[str]:
    return [write["c1"] for write in client.writes]


async def test_switches_and_sensor_are_created(
    hass: HomeAssistant, client: FakePump
) -> None:
    entry = await setup_integration(hass, client)
    registry = er.async_get(hass)
    unique_ids = sorted(
        item.unique_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.domain == "switch" and "program" in item.unique_id
    )
    assert unique_ids == [f"{INTELLICONNECT_ID}-program{n}" for n in (1, 2, 3, 4)]
    for number, name in enumerate(NAMES, start=1):
        entity = f"switch.pool_program_{number}_{name.lower().replace(' ', '_')}"
        state = hass.states.get(entity)
        assert state.state == "off"
        assert state.attributes["friendly_name"] == f"Pool Program {number} {name}"
    assert hass.states.get(ENABLED_SENSOR).state == "on"


async def test_program_without_a_name_is_numbered(hass: HomeAssistant) -> None:
    await setup_integration(hass, FakePump(names=(None, "", "Quick clean", None)))
    assert hass.states.get("switch.pool_program_1").state == "off"
    assert hass.states.get("switch.pool_program_2").state == "off"
    assert hass.states.get(QUICK_CLEAN).state == "off"


async def test_no_program_switches_without_the_pump_status(
    hass: HomeAssistant,
) -> None:
    await setup_integration(hass, FakeIntelliConnect(relay_fields()))
    assert [
        entity
        for entity in hass.states.async_entity_ids("switch")
        if "program" in entity
    ] == []


async def test_start_sends_the_program_and_waits_for_it(
    hass: HomeAssistant, client: FakePump
) -> None:
    await setup_integration(hass, client)
    await _call(hass, "turn_on")
    assert _commands(client) == ["3"]
    assert hass.states.get(QUICK_CLEAN).state == "on"
    assert _state(hass).unconfirmed is None


async def test_priming_is_not_running(hass: HomeAssistant, client: FakePump) -> None:
    client.state.update({"ifs2": "17", "ifs4": "2000"})
    await setup_integration(hass, client)
    assert hass.states.get(QUICK_CLEAN).state == "off"


async def test_start_while_running_sends_nothing(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    await setup_integration(hass, client)
    await _call(hass, "turn_on")
    assert client.writes == []


async def test_start_while_another_program_runs(hass: HomeAssistant) -> None:
    client = FakePump(menu="1", rpm="1600")
    await setup_integration(hass, client)
    assert hass.states.get("switch.pool_program_1_normal_circulation").state == "on"
    await _call(hass, "turn_on")
    assert _commands(client) == ["3"]
    assert hass.states.get(QUICK_CLEAN).state == "on"
    assert hass.states.get("switch.pool_program_1_normal_circulation").state == "off"


async def test_start_refused_while_disabled(hass: HomeAssistant) -> None:
    client = FakePump(enabled="4")
    await setup_integration(hass, client)
    assert hass.states.get(ENABLED_SENSOR).state == "off"
    with pytest.raises(HomeAssistantError, match="pump is disabled"):
        await _call(hass, "turn_on")
    assert client.writes == []


async def test_stop_refused_while_the_heater_cant_be_read(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850", heater="x")
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="heater is on can't be read") as err:
        await _call(hass, "turn_off")
    # Not something the user can fix
    assert not isinstance(err.value, ServiceValidationError)
    assert client.writes == []


async def test_stop_without_a_heater(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850", heater=None)
    await setup_integration(hass, client)
    await _call(hass, "turn_off")
    assert _commands(client) == ["6", "5"]


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"service": "1"}, "service mode"),
        ({"alarm": "16384"}, "alarm 16384"),
        ({"alarm": "-1"}, "alarm -1"),
        ({"alarm": None}, "alarm state can't be read"),
    ],
)
async def test_stop_refused(
    hass: HomeAssistant, fields: dict[str, Any], reason: str
) -> None:
    client = FakePump(menu="3", rpm="2850", **fields)
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match=reason):
        await _async_run(hass, False)
    assert client.writes == []


async def test_alarm_8192_refuses_only_a_start(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850", alarm="8192")
    await setup_integration(hass, client)
    await _call(hass, "turn_off")
    assert _commands(client) == ["6", "5"]
    with pytest.raises(HomeAssistantError, match="alarm 8192"):
        await _call(hass, "turn_on")
    assert _commands(client) == ["6", "5"]


async def test_stop_refused_while_priming(hass: HomeAssistant) -> None:
    client = FakePump(menu="17", rpm="2000")
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="priming"):
        await _call(hass, "turn_off")
    assert client.writes == []


async def test_stop_sends_stop_then_enable(
    hass: HomeAssistant, client: FakePump
) -> None:
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await setup_integration(hass, client)
    sent_at: dict[str, str] = {}
    original = client.update_device

    def record(device_id: str, fields: dict[str, str]) -> Any:
        # What the pump showed when each command was sent
        sent_at[fields["c1"]] = client.state["ifs1"]
        return original(device_id, fields)

    with patch.object(client, "update_device", record):
        await _call(hass, "turn_off")
    assert _commands(client) == ["6", "5"]
    # Enabled again only once the stop was seen
    assert sent_at == {"6": "10", "5": "4"}
    assert hass.states.get(QUICK_CLEAN).state == "off"
    assert hass.states.get(ENABLED_SENSOR).state == "on"
    assert _state(hass).unconfirmed is None


async def test_stop_while_not_running_sends_nothing(
    hass: HomeAssistant, client: FakePump
) -> None:
    await setup_integration(hass, client)
    await _call(hass, "turn_off")
    assert client.writes == []


async def test_stop_another_program_running_sends_nothing(hass: HomeAssistant) -> None:
    client = FakePump(menu="1", rpm="1600")
    await setup_integration(hass, client)
    await _call(hass, "turn_off")
    assert client.writes == []


async def test_stop_with_the_heater_on_turns_only_the_heater_off(
    hass: HomeAssistant,
) -> None:
    client = FakePump(menu="3", rpm="2850", heater="1")
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="heater"):
        await _call(hass, "turn_off")
    # This fake never applies the heater write, so it goes unconfirmed;
    # either way no stop is sent
    assert client.writes == [{"htd1": "0"}]


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"service": "1"}, "service mode"),
        ({"service": None}, "service mode can't be read"),
        ({"alarm": "16384"}, "alarm 16384"),
        ({"alarm": "8192"}, "alarm 8192"),
        ({"alarm": "128"}, "alarm 128"),
        ({"alarm": "16512"}, "alarm 16512"),
        ({"alarm": "-1"}, "alarm -1"),
        ({"alarm": None}, "alarm state can't be read"),
        ({"enabled": "x"}, "state can't be read"),
        ({"menu": None}, "state can't be read"),
    ],
)
async def test_start_refused(
    hass: HomeAssistant, fields: dict[str, Any], reason: str
) -> None:
    client = FakePump(**fields)
    await setup_integration(hass, client)
    coordinator = hass.config_entries.async_entries("pentair_cloud")[0]
    device = coordinator.runtime_data.device_coordinators[0]
    with pytest.raises(HomeAssistantError, match=reason):
        await async_run_program(hass, device, RUN_PROGRAMS[2], True, **FAST)
    assert client.writes == []


async def test_alarm_that_the_app_allows_does_not_block(hass: HomeAssistant) -> None:
    client = FakePump(alarm="4")
    await setup_integration(hass, client)
    await _call(hass, "turn_on")
    assert _commands(client) == ["3"]


async def test_stale_report_refuses_and_makes_it_unavailable(
    hass: HomeAssistant, client: FakePump
) -> None:
    await setup_integration(hass, client)
    client.reports = False
    client.clock_ms += 200_000
    coordinator = hass.config_entries.async_entries("pentair_cloud")[0]
    device = coordinator.runtime_data.device_coordinators[0]
    with pytest.raises(HomeAssistantError, match="last reported"):
        await async_run_program(hass, device, RUN_PROGRAMS[2], True, **FAST)
    assert client.writes == []
    assert hass.states.get(QUICK_CLEAN).state == "unavailable"


async def test_unreadable_status_is_unavailable(hass: HomeAssistant) -> None:
    await setup_integration(hass, FakePump(rpm="x"))
    assert hass.states.get(QUICK_CLEAN).state == "unavailable"


async def test_start_not_confirmed(hass: HomeAssistant, client: FakePump) -> None:
    client.acts = False
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="did not confirm it"):
        await _call(hass, "turn_on")
    assert _commands(client) == ["3"]
    assert _state(hass).unconfirmed == "3"


async def test_start_needs_a_report_newer_than_the_write(
    hass: HomeAssistant, client: FakePump
) -> None:
    await setup_integration(hass, client)
    # The pump acts, but the device sends no new report
    client.reports = False
    with pytest.raises(HomeAssistantError, match="did not confirm it"):
        await _call(hass, "turn_on")


async def test_stop_not_confirmed_does_not_enable(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"6"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="leave the pump disabled"):
        await _call(hass, "turn_off")
    # Enabling now could be undone by the stop arriving late
    assert _commands(client) == ["6"]
    assert _state(hass).unconfirmed == "6"


async def test_enable_not_confirmed(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"5"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="schedules won't run"):
        await _call(hass, "turn_off")
    assert _commands(client) == ["6", "5"]
    assert _state(hass).unconfirmed == "5"
    assert hass.states.get(ENABLED_SENSOR).state == "off"


async def test_enable_not_sent(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    await setup_integration(hass, client)
    original = client.update_device

    def refuse_enable(device_id: str, fields: dict[str, str]) -> Any:
        if fields["c1"] == "5":
            client.writes.append(fields)
            response = requests.Response()
            response.status_code = 400
            raise requests.HTTPError(response=response)
        return original(device_id, fields)

    with (
        patch.object(client, "update_device", refuse_enable),
        pytest.raises(
            HomeAssistantError, match="schedules won.t run while it is disabled"
        ),
    ):
        await _call(hass, "turn_off")
    assert _state(hass).unconfirmed is None


async def test_refused_write_changes_nothing(
    hass: HomeAssistant, client: FakePump
) -> None:
    response = requests.Response()
    response.status_code = 400
    client.write_error = requests.HTTPError(response=response)
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="nothing changed"):
        await _call(hass, "turn_on")
    assert _state(hass).unconfirmed is None


async def test_unconfirmed_start_is_stopped_even_if_it_reads_idle(
    hass: HomeAssistant, client: FakePump
) -> None:
    await setup_integration(hass, client)
    client.acts = False
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_on")
    # The start may still arrive, so "already off" can't be trusted
    client.acts = True
    await _call(hass, "turn_off")
    assert _commands(client) == ["3", "6", "5"]
    assert _state(hass).unconfirmed is None


async def test_late_confirmation_is_forgotten(
    hass: HomeAssistant, client: FakePump
) -> None:
    await setup_integration(hass, client)
    client.priming = 1000
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_on")
    assert _state(hass).unconfirmed == "3"
    # It runs after all, and a newer report shows it
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await _call(hass, "turn_on")
    assert _commands(client) == ["3"]
    assert _state(hass).unconfirmed is None


def test_decisions() -> None:
    fields = status(menu="3", rpm="2850")
    assert running_program(fields) == 3
    assert is_running(RUN_PROGRAMS[2], fields) is True
    assert is_running(RUN_PROGRAMS[0], fields) is False
    assert running_program(status(menu="9", rpm="2000")) == 0
    assert running_program(status(menu="3", rpm="0")) == 0
    assert running_program(status(menu="3", rpm=None)) is None
    assert pump_enabled(status(enabled="4")) is False
    assert pump_enabled(status(enabled="１０")) is None
    assert start_blocker(status()) is None
    assert stop_blocker(status(heater=None)) is None
    assert stop_blocker(status(heater="x")) == "whether the heater is on can't be read"
    assert heater_blocker(status(heater="x")) is None
    assert priming(status(menu="17", rpm="2000"))
    assert not priming(status(enabled="4", menu="17", rpm="0"))
    assert heater_blocker(status(heater="2")) is not None
    assert heater_blocker(status()) is None
    assert start_blocker(status(enabled="4")) is not None
    assert shows("6", status(enabled="4"))
    assert not shows("6", status(enabled="4", menu="3", rpm="2850"))
    assert shows("5", status())
    assert shows("3", fields)
    assert not shows("3", status())


async def test_late_stop_is_followed_by_the_enable(
    hass: HomeAssistant, client: FakePump
) -> None:
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    await setup_integration(hass, client)
    client.delay = 1000
    with pytest.raises(HomeAssistantError, match="leave the pump disabled"):
        await _call(hass, "turn_off")
    assert _state(hass).unconfirmed == "6"
    # The stop lands after all, leaving the pump disabled
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    client.delay = 1
    await _call(hass, "turn_off")
    assert _commands(client) == ["6", "5"]
    assert hass.states.get(ENABLED_SENSOR).state == "on"
    assert _state(hass).unconfirmed is None


@pytest.mark.parametrize(
    ("menu", "rpm"), [("1", "1600"), ("17", "2000"), ("0", "1200")]
)
def test_stop_needs_the_pump_stopped(menu: str, rpm: str) -> None:
    fields = status(enabled="4", menu=menu, rpm=rpm)
    assert not stopped(fields)
    assert not shows("6", fields)
    assert stopped(status(enabled="4"))


async def test_enable_failed_is_retried_by_the_next_stop(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    await setup_integration(hass, client)
    original = client.update_device

    def refuse_enable(device_id: str, fields: dict[str, str]) -> Any:
        if fields["c1"] == "5":
            client.writes.append(fields)
            response = requests.Response()
            response.status_code = 400
            raise requests.HTTPError(response=response)
        return original(device_id, fields)

    with (
        patch.object(client, "update_device", refuse_enable),
        pytest.raises(HomeAssistantError, match="tries again shortly"),
    ):
        await _call(hass, "turn_off")
    # A start is refused, and says how to get the pump back
    with pytest.raises(HomeAssistantError, match="turn a program off"):
        await _call(hass, "turn_on")
    # Turning it off again sends only the enable
    await _call(hass, "turn_off")
    assert _commands(client) == ["6", "5", "5"]
    assert hass.states.get(ENABLED_SENSOR).state == "on"
    assert _state(hass).owes_enable is False


async def test_pump_disabled_in_the_app_is_left_alone(hass: HomeAssistant) -> None:
    client = FakePump(enabled="4")
    await setup_integration(hass, client)
    await _call(hass, "turn_off")
    assert client.writes == []


async def test_owed_enable_is_dropped_once_enabled_elsewhere(
    hass: HomeAssistant, client: FakePump
) -> None:
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    client.ignore = {"5"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    # Enabled in the app, then later disabled in the app on purpose
    client.state.update({"ifs1": "10"})
    await _call(hass, "turn_off")
    assert _state(hass).owes_enable is False
    client.state.update({"ifs1": "4"})
    await _call(hass, "turn_off")
    assert _commands(client) == ["6", "5"]


async def test_a_confirmed_start_supersedes_an_unconfirmed_stop(
    hass: HomeAssistant, client: FakePump
) -> None:
    client.state.update({"ifs2": "1", "ifs4": "1600"})
    client.ignore = {"6"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off", "switch.pool_program_1_normal_circulation")
    await _call(hass, "turn_on")
    assert _commands(client) == ["6", "3"]
    # Taken to supersede the stop: commands act in the order sent, so the
    # stop acted first or was dropped, and the start's report shows the pump
    # enabled, so no enable is owed
    assert _state(hass).unconfirmed is None
    assert _state(hass).owes_enable is False


async def test_an_unrelated_pending_command_stops_nothing(
    hass: HomeAssistant, client: FakePump
) -> None:
    client.ignore = {"1"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_on", "switch.pool_program_1_normal_circulation")
    assert _state(hass).unconfirmed == "1"
    # Program 3 is off already, and only its own late start would need a stop
    await _async_run(hass, False)
    assert _commands(client) == ["1"]


async def test_an_unconfirmed_start_is_not_stopped_over_another_program(
    hass: HomeAssistant, client: FakePump
) -> None:
    client.ignore = {"3"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_on")
    client.state.update({"ifs2": "1", "ifs4": "1600"})
    with pytest.raises(HomeAssistantError, match="would stop program 1"):
        await _call(hass, "turn_off")
    assert _commands(client) == ["3"]


async def test_unconfirmed_command_without_a_read_is_settled_later(
    hass: HomeAssistant, client: FakePump
) -> None:
    await setup_integration(hass, client)
    client.fail_reads_after_write = True
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_on")
    assert _state(hass).unconfirmed == "3"
    assert _state(hass).unconfirmed_since is None
    client.fail_reads_after_write = False
    client.read_error = None
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    # The first read sets the report to beat, a newer one settles it
    await _async_run(hass, True)
    assert _state(hass).unconfirmed == "3"
    await _async_run(hass, True)
    assert _state(hass).unconfirmed is None
    assert _commands(client) == ["3"]


async def test_report_made_before_the_write_does_not_confirm(
    hass: HomeAssistant, client: FakePump
) -> None:
    await setup_integration(hass, client)
    # Every report is 100 seconds old: newer each read, but made before the write
    client.report_age_ms = 100_000
    with pytest.raises(HomeAssistantError, match="did not confirm it"):
        await _call(hass, "turn_on")


async def test_report_not_newer_than_the_first_read_does_not_confirm(
    hass: HomeAssistant, client: FakePump, run_env: dict[str, int]
) -> None:
    await setup_integration(hass, client)
    # Home Assistant's clock is behind, so the report the first read after
    # the write sees is already newer than the write by its clock
    run_env["skew_ms"] = -50_000
    client.reports_after_write = 1
    client.delay = 0
    with pytest.raises(HomeAssistantError, match="did not confirm it"):
        await _call(hass, "turn_on")


async def test_first_read_after_the_write_does_not_confirm(
    hass: HomeAssistant, client: FakePump
) -> None:
    await setup_integration(hass, client)
    client.reports_after_write = 1
    client.delay = 0
    client.priming = 0
    with pytest.raises(HomeAssistantError, match="did not confirm it"):
        await _call(hass, "turn_on")


async def test_unconfirmed_needs_a_report_after_the_write_to_be_forgotten(
    hass: HomeAssistant, client: FakePump, run_env: dict[str, int]
) -> None:
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    client.ignore = {"6"}
    await setup_integration(hass, client)
    # Home Assistant's clock is ahead: reports newer than the first read
    # after the stop were still made before it was sent, by its clock
    run_env["skew_ms"] = 50_000
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    # A start reads the state (and is refused, as the pump reads disabled)
    with pytest.raises(HomeAssistantError, match="disabled"):
        await _async_run(hass, True)
    assert _state(hass).unconfirmed == "6"


async def test_unconfirmed_needs_a_report_after_its_first_read_to_be_forgotten(
    hass: HomeAssistant, client: FakePump, run_env: dict[str, int]
) -> None:
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    client.ignore = {"6"}
    await setup_integration(hass, client)
    # Home Assistant's clock is behind, and the device stops reporting
    run_env["skew_ms"] = -50_000
    client.reports_after_write = 0
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    with pytest.raises(HomeAssistantError, match="disabled"):
        await _async_run(hass, True)
    assert _state(hass).unconfirmed == "6"


async def test_program_switch_goes_unavailable_when_the_report_is_stale(
    hass: HomeAssistant, client: FakePump
) -> None:
    await setup_integration(hass, client)
    entry = hass.config_entries.async_entries("pentair_cloud")[0]
    coordinator = entry.runtime_data.device_coordinators[0]
    coordinator.update_interval = None
    coordinator._unschedule_refresh()
    delivered = client._delivered
    client.reports = False
    client.clock_ms = delivered + 182_000
    async_fire_time_changed(
        hass, dt_util.utc_from_timestamp(delivered / 1000 + 182), fire_all=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(QUICK_CLEAN).state == "unavailable"


async def test_enable_not_confirmed_is_sent_again(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"5"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="schedules won't run"):
        await _call(hass, "turn_off")
    client.ignore = set()
    await _async_run(hass, False)
    assert _commands(client) == ["6", "5", "5"]
    assert _state(hass).owes_enable is False


async def test_retried_stop_refused_while_an_earlier_stop_is_unconfirmed(
    hass: HomeAssistant,
) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"6"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    # The program ends on its own schedule; the stop may still land
    client.state.update({"ifs2": "0", "ifs4": "0"})
    with pytest.raises(HomeAssistantError, match="earlier stop is not confirmed"):
        await _async_run(hass, False)
    assert _commands(client) == ["6"]


async def test_start_refused_while_running_and_a_stop_is_unconfirmed(
    hass: HomeAssistant,
) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"6"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    with pytest.raises(HomeAssistantError, match="earlier stop is not confirmed"):
        await _async_run(hass, True)
    assert _commands(client) == ["6"]


async def test_a_dropped_stop_expires_and_owes_nothing(
    hass: HomeAssistant, client: FakePump
) -> None:
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    client.ignore = {"6"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    # Before the expiry, it is still owed
    client.clock_ms += 600_000
    with pytest.raises(HomeAssistantError, match="earlier stop is not confirmed"):
        await _async_run(hass, False, number=1)
    assert _state(hass).owes_enable is True
    # Reports go on past the expiry without the stop showing
    client.clock_ms += 400_000
    await _async_run(hass, False, number=1)
    assert _state(hass).unconfirmed is None
    assert _state(hass).owes_enable is False
    # A disable later made in the app is left alone
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await _async_run(hass, False)
    assert _commands(client) == ["6"]


async def test_owed_enable_ignores_an_unreadable_heater(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"5"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    client.ignore = set()
    client.state["htd1"] = "x"
    await _async_run(hass, False)
    assert _commands(client) == ["6", "5", "5"]


async def test_owed_enable_waits_for_the_pump_to_slow_down(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"5"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    client.ignore = set()
    client.state["ifs4"] = "300"
    with pytest.raises(HomeAssistantError, match="slowing down"):
        await _async_run(hass, False)
    assert _commands(client) == ["6", "5"]


async def test_an_unconfirmed_start_is_not_stopped_over_an_override(
    hass: HomeAssistant, client: FakePump
) -> None:
    client.ignore = {"3"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_on")
    client.state.update({"ifs2": "9", "ifs4": "2000"})
    with pytest.raises(HomeAssistantError, match="what the pump is running"):
        await _async_run(hass, False)
    assert _commands(client) == ["3"]


async def test_start_while_running_is_resent_over_another_pending_start(
    hass: HomeAssistant,
) -> None:
    """The start is sent again, to be the latest command.

    Its confirmation only shows program 1 running, which it already was, so
    it can't show that the device acted on the resend (the relay's limit).
    """
    client = FakePump(menu="1", rpm="1600")
    client.ignore = {"3"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_on")
    assert _state(hass).unconfirmed == "3"
    await _async_run(hass, True, number=1)
    assert _commands(client) == ["3", "1"]
    assert _state(hass).unconfirmed is None


async def test_no_enable_if_the_stop_shows_a_blocking_alarm(
    hass: HomeAssistant,
) -> None:
    client = FakePump(menu="3", rpm="2850")
    await setup_integration(hass, client)
    original = client.update_device

    def stop_with_alarm(device_id: str, fields: dict[str, str]) -> Any:
        result = original(device_id, fields)
        if fields["c1"] == "6":
            client.state["ifs18"] = "128"
        return result

    with (
        patch.object(client, "update_device", stop_with_alarm),
        pytest.raises(HomeAssistantError, match="alarm 128"),
    ):
        await _call(hass, "turn_off")
    assert _commands(client) == ["6"]
    assert _state(hass).owes_enable is True


async def test_unconfirmed_start_and_a_pump_disabled_in_the_app(
    hass: HomeAssistant, client: FakePump
) -> None:
    client.ignore = {"3"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_on")
    client.state.update({"ifs1": "4"})
    with pytest.raises(HomeAssistantError, match="enable it again"):
        await _async_run(hass, False)
    assert _commands(client) == ["3"]


async def test_owed_enable_with_an_odd_status_and_no_speed(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"5"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    client.ignore = set()
    client.state.update({"ifs2": "9", "ifs4": "0"})
    await _async_run(hass, False)
    assert _commands(client) == ["6", "5", "5"]


@pytest.mark.parametrize("heater", [None, {}, []])
def test_a_heater_field_without_a_value_refuses_a_stop(heater: Any) -> None:
    fields = status(menu="3", rpm="2850")
    fields["htd1"] = heater if heater is None else {"value": heater, "name": "htd1"}
    assert stop_blocker(fields) == "whether the heater is on can't be read"


async def test_a_poll_settles_the_owed_enable(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"5"}
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    assert _state(hass).owes_enable is True
    # Enabled in the app, which a poll sees
    client.state.update({"ifs1": "10"})
    entry = hass.config_entries.async_entries("pentair_cloud")[0]
    await entry.runtime_data.device_coordinators[0].async_refresh()
    await hass.async_block_till_done()
    assert _state(hass).owes_enable is False
    # Disabled there later on purpose: turning a program off leaves it
    client.state.update({"ifs1": "4"})
    await _async_run(hass, False)
    assert _commands(client) == ["6", "5"]


async def test_a_poll_settles_with_every_program_switch_disabled(
    hass: HomeAssistant,
) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"5"}
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_off")
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.domain == "switch" and "program" in item.unique_id:
            registry.async_update_entity(
                item.entity_id, disabled_by=er.RegistryEntryDisabler.USER
            )
    await hass.async_block_till_done()
    client.state.update({"ifs1": "10"})
    await entry.runtime_data.device_coordinators[0].async_refresh()
    await hass.async_block_till_done()
    assert _state(hass).owes_enable is False


async def test_an_older_enabled_report_keeps_the_owed_enable(
    hass: HomeAssistant,
) -> None:
    client = FakePump(menu="3", rpm="2850")
    entry = await setup_integration(hass, client)
    before_stop = client._delivered
    original = client.update_device

    def refuse_enable(device_id: str, fields: dict[str, str]) -> Any:
        if fields["c1"] == "5":
            client.writes.append(fields)
            response = requests.Response()
            response.status_code = 400
            raise requests.HTTPError(response=response)
        return original(device_id, fields)

    with (
        patch.object(client, "update_device", refuse_enable),
        pytest.raises(HomeAssistantError, match="schedules won't run"),
    ):
        await _call(hass, "turn_off")
    assert _state(hass).owes_enable is True
    # A poll returns a report older than the one that showed the stop (made
    # after the stop was sent, before it acted), still fresh, enabled
    confirming = client._delivered
    assert confirming - 1 > before_stop
    stopped_state = dict(client.state)
    client.state.update({"ifs1": "10", "ifs2": "3", "ifs4": "2850"})
    client.reports = False
    client._delivered = confirming - 1
    await entry.runtime_data.device_coordinators[0].async_refresh()
    await hass.async_block_till_done()
    assert _state(hass).owes_enable is True
    # The current report shows it disabled again: turning off enables it
    client.state.update(stopped_state)
    client.reports = True
    await _async_run(hass, False)
    assert _commands(client) == ["6", "5", "5"]


async def test_owed_enable_clears_with_home_assistants_clock_ahead(
    hass: HomeAssistant, client: FakePump, run_env: dict[str, int]
) -> None:
    client.state.update({"ifs2": "3", "ifs4": "2850"})
    entry = await setup_integration(hass, client)
    run_env["skew_ms"] = 10_000
    original = client.update_device

    def refuse_enable(device_id: str, fields: dict[str, str]) -> Any:
        if fields["c1"] == "5":
            client.writes.append(fields)
            response = requests.Response()
            response.status_code = 400
            raise requests.HTTPError(response=response)
        return original(device_id, fields)

    with (
        patch.object(client, "update_device", refuse_enable),
        pytest.raises(HomeAssistantError, match="schedules won't run"),
    ):
        await _call(hass, "turn_off")
    # Enabled in the app moments later, by Pentair's clock
    client.state.update({"ifs1": "10"})
    await entry.runtime_data.device_coordinators[0].async_refresh()
    await hass.async_block_till_done()
    assert _state(hass).owes_enable is False


async def test_a_late_stop_shown_by_a_poll_sends_its_enable(
    hass: HomeAssistant,
) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"6"}
    entry = await setup_integration(hass, client)
    coordinator = entry.runtime_data.device_coordinators[0]
    with pytest.raises(HomeAssistantError, match="enables the pump again once"):
        await _call(hass, "turn_off")
    assert _commands(client) == ["6"]
    # The stop lands, and a poll shows it: the poll sends the enable
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _commands(client) == ["6", "5"]
    assert _state(hass).owes_enable is False


async def test_a_late_stop_shown_by_a_poll_keeps_the_owed_enable(
    hass: HomeAssistant,
) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"6"}
    entry = await setup_integration(hass, client)
    coordinator = entry.runtime_data.device_coordinators[0]
    with pytest.raises(HomeAssistantError, match="leave the pump disabled"):
        await _call(hass, "turn_off")
    # Not due yet, so polls only settle
    _state(hass).enable_at = client.clock_ms + 3_600_000
    # The stop lands, and a poll shows it
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass).unconfirmed is None
    shown = client._delivered
    # A poll returns an older report, from before the stop acted, enabled
    client.state.update({"ifs1": "10", "ifs2": "3", "ifs4": "2850"})
    client.reports = False
    client._delivered = shown - 1
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass).owes_enable is True
    # The current report shows it disabled, and the enable is due: a poll
    # sends it
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    client.reports = True
    _state(hass).enable_at = 0
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _commands(client) == ["6", "5"]


def test_only_the_seen_stopped_status_confirms_a_stop() -> None:
    assert stopped(status(enabled="4"))
    assert not stopped(status(enabled="999"))
    assert not shows("6", status(enabled="0"))


async def test_a_confirmed_start_settles_an_owed_enable(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    client.ignore = {"6"}
    entry = await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="leave the pump disabled"):
        await _call(hass, "turn_off")
    assert _state(hass).owes_enable is True
    client.ignore = set()
    await _async_run(hass, True, number=1)
    assert _state(hass).owes_enable is False
    # Disabled in the app before the next poll: turning off leaves it so
    client.state.update({"ifs1": "4", "ifs2": "0", "ifs4": "0"})
    await entry.runtime_data.device_coordinators[0].async_refresh()
    await hass.async_block_till_done()
    await _async_run(hass, False, number=1)
    assert _commands(client) == ["6", "1"]


async def test_refused_stop_write_owes_nothing(hass: HomeAssistant) -> None:
    client = FakePump(menu="3", rpm="2850")
    response = requests.Response()
    response.status_code = 400
    client.write_error = requests.HTTPError(response=response)
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="nothing changed"):
        await _call(hass, "turn_off")
    state = _state(hass)
    assert state.unconfirmed is None
    assert state.unconfirmed_written is None
    assert state.owes_enable is False
    assert state.owes_after is None


async def test_pump_on_with_an_older_enabled_report_sends_the_enable(
    hass: HomeAssistant, client: FakePump
) -> None:
    # After a stop whose enable Pentair refused, a poll returns a report older
    # than the one that showed the stop, still fresh, enabled. Pump enabled on
    # must not take it as enabled: the pump may still be disabled
    pump = FakePump(menu="3", rpm="2850")
    entry = await setup_integration(hass, pump)
    before_stop = pump._delivered
    original = pump.update_device

    def refuse_enable(device_id: str, fields: dict[str, str]) -> Any:
        if fields["c1"] == "5":
            pump.writes.append(fields)
            response = requests.Response()
            response.status_code = 400
            raise requests.HTTPError(response=response)
        return original(device_id, fields)

    with (
        patch.object(pump, "update_device", refuse_enable),
        pytest.raises(HomeAssistantError, match="schedules won't run"),
    ):
        await _call(hass, "turn_off")
    confirming = pump._delivered
    assert confirming - 1 > before_stop
    stopped_state = dict(pump.state)
    pump.state.update({"ifs1": "10", "ifs2": "3", "ifs4": "2850"})
    pump.reports = False
    pump._delivered = confirming - 1
    await entry.runtime_data.device_coordinators[0].async_refresh()
    await hass.async_block_till_done()
    sent = len(pump.writes)
    # Pump enabled on, while that older report is the latest: not taken as
    # enabled, so the enable stays owed, now due at once, and the hold ends
    await _call(hass, "turn_on", PUMP_ENABLED)
    state = _state(hass)
    assert state.owes_enable is True
    assert state.held_since is None
    assert state.enable_at is not None
    assert state.enable_at <= client.clock_ms + 5000
    # The current report shows the pump disabled: a poll enables it, once the
    # wait after the refused enable has passed
    pump.state.update(stopped_state)
    pump.reports = True
    # Home Assistant's clock here is the fixture client's
    client.clock_ms += ENABLE_RETRY * 1000 + 1000
    pump.clock_ms = client.clock_ms
    await entry.runtime_data.device_coordinators[0].async_refresh()
    # The poll sends the enable in a task of its own, after the save
    await hass.async_block_till_done(wait_background_tasks=True)
    # Sent; its confirmation is as for any enable, tested elsewhere
    assert _commands(pump)[sent:] == ["5"]
