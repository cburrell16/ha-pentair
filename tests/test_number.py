"""IntelliConnect pump program speed tests against Home Assistant."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from functools import partial
from typing import Any
from unittest.mock import patch

from pypentair import PentairApiException
import pytest
import requests

try:
    from pytest_homeassistant.common import async_fire_time_changed_exact
except ImportError:
    from pytest_homeassistant_custom_component.common import (
        async_fire_time_changed_exact,
    )

from custom_components.pentair_cloud import (
    field_control,
    number,
    pump_run_control,
    relay_control,
)
from custom_components.pentair_cloud.pump import PUMP_PROGRAMS, requested_rpm, speed
from custom_components.pentair_cloud.pump_control import (
    DATA_PROGRAMS,
    ProgramState,
    async_set_program_speed,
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

ENTITY = "number.pool_program_1_speed"
FAST = {"verify_timeout": 0.3, "verify_interval": 0.01}
SPEEDS = (1600, 1450, 2850, 2955)


def fields(
    first: int | str | None = 1600, set_type: str | None = "1", **other: Any
) -> dict[str, Any]:
    """Return the device's fields with program 1's speed and speed type set.

    The other programs keep the speeds an IntelliConnect was seen with.
    """
    values: dict[str, Any] = {
        "ifd4": first,
        "ifd22": set_type,
        "ifd5": SPEEDS[1],
        "ifd23": "1",
        "ifd6": SPEEDS[2],
        "ifd24": "1",
        "ifd7": SPEEDS[3],
        "ifd25": "1",
        **other,
    }
    return relay_fields() | {
        key: {"value": None if value is None else str(value), "name": key}
        for key, value in values.items()
        if not (value is None and key in ("ifd4", "ifd22"))
    }


@pytest.fixture
def client() -> FakeIntelliConnect:
    """Return a fake client whose program 1 runs at 1600 rpm."""
    return FakeIntelliConnect(fields())


@pytest.fixture(autouse=True)
def number_env(
    client: FakeIntelliConnect, enable_custom_integrations: None
) -> Iterator[dict[str, int]]:
    """Run commands on the fake's clock, with a short wait for confirmation."""
    env = {"skew_ms": 0}
    with (
        patch.object(
            relay_control, "_now_ms", lambda: client.clock_ms + env["skew_ms"]
        ),
        patch.object(
            field_control, "_now_ms", lambda: client.clock_ms + env["skew_ms"]
        ),
        patch.object(
            number,
            "async_set_program_speed",
            partial(async_set_program_speed, **FAST),
        ),
        # The entity's availability uses the wall clock
        patch.object(number.time, "time", lambda: client.clock_ms / 1000),
    ):
        yield env


async def _set(hass: HomeAssistant, value: float, entity: str = ENTITY) -> None:
    await hass.services.async_call(
        "number", "set_value", {ATTR_ENTITY_ID: entity, "value": value}, blocking=True
    )


def _state(hass: HomeAssistant, program: int = 1) -> ProgramState:
    return hass.data[DATA_PROGRAMS][(INTELLICONNECT_ID, program)]


def _coordinator(hass: HomeAssistant) -> Any:
    entry = hass.config_entries.async_entries("pentair_cloud")[0]
    return entry.runtime_data.device_coordinators[0]


async def test_numbers_are_created(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    entry = await setup_integration(hass, client)
    registry = er.async_get(hass)
    numbers = sorted(
        item.unique_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.domain == "number"
    )
    assert numbers == [f"{INTELLICONNECT_ID}-program{n}_speed" for n in (1, 2, 3, 4)]
    for n, rpm in enumerate(SPEEDS, start=1):
        state = hass.states.get(f"number.pool_program_{n}_speed")
        assert float(state.state) == rpm
        assert state.attributes["friendly_name"] == f"Pool Program {n} speed"
        assert state.attributes["unit_of_measurement"] == "rpm"
        assert state.attributes["min"] == 450
        assert state.attributes["max"] == 3450


async def test_no_numbers_without_the_program_fields(hass: HomeAssistant) -> None:
    await setup_integration(hass, FakeIntelliConnect(relay_fields()))
    assert hass.states.async_entity_ids("number") == []


async def test_program_without_its_speed_type_is_skipped(hass: HomeAssistant) -> None:
    await setup_integration(hass, FakeIntelliConnect(fields(set_type=None)))
    assert hass.states.get(ENTITY) is None
    assert hass.states.get("number.pool_program_2_speed") is not None


@pytest.mark.parametrize("set_type", ["0", "2", "", "x"])
async def test_speed_not_in_rpm_is_unavailable_and_refused(
    hass: HomeAssistant, set_type: str
) -> None:
    client = FakeIntelliConnect(fields(set_type=set_type))
    await setup_integration(hass, client)
    assert hass.states.get(ENTITY).state == "unavailable"
    with pytest.raises(HomeAssistantError, match="nothing sent"):
        await async_set_program_speed(
            hass, _coordinator(hass), PUMP_PROGRAMS[0], 1700, **FAST
        )
    assert client.writes == []


async def test_speed_is_confirmed_by_a_newer_report(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields(1600), fields(1600), fields(1700))
    reads = client.read_count
    await _set(hass, 1700)
    assert client.writes == [{"ifd4": "1700"}]
    # Planning read, baseline read, one still old, then confirmed
    assert client.read_count - reads == 3
    assert float(hass.states.get(ENTITY).state) == 1700
    assert _state(hass).unconfirmed is None


async def test_other_programs_write_their_own_field(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields(), fields(ifd7=3000))
    await _set(hass, 3000, "number.pool_program_4_speed")
    assert client.writes == [{"ifd7": "3000"}]


async def test_nothing_is_sent_when_already_set(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    reads = client.read_count
    await _set(hass, 1600)
    assert client.writes == []
    assert client.read_count - reads == 1


@pytest.mark.parametrize("value", [449, 3451, 1600.5, float("nan"), float("inf")])
async def test_bad_speeds_are_refused(
    hass: HomeAssistant, client: FakeIntelliConnect, value: float
) -> None:
    await setup_integration(hass, client)
    reads = client.read_count
    with pytest.raises(ServiceValidationError):
        await async_set_program_speed(
            hass, _coordinator(hass), PUMP_PROGRAMS[0], value, **FAST
        )
    assert client.writes == []
    assert client.read_count == reads


@pytest.mark.parametrize(
    ("value", "rpm"),
    [(450, 450), (3450, 3450), (1700.0, 1700), (True, None), ("1700", None)],
)
def test_requested_rpm(value: Any, rpm: int | None) -> None:
    assert requested_rpm(value) == rpm


@pytest.mark.parametrize(
    "raw", ["", " ", "-1", "1e3", "１６００", "123456", "16.0", None]
)
def test_unreadable_speed(raw: str | None) -> None:
    values = fields(raw)
    assert speed(PUMP_PROGRAMS[0], values) is None


@pytest.mark.parametrize(
    "setup",
    [
        lambda c: setattr(c, "online", False),
        lambda c: setattr(c, "report_age_ms", 200_000),
        lambda c: setattr(c, "omit_delivered", True),
        lambda c: c.script(fields("x")),
    ],
)
async def test_untrustworthy_state_sends_nothing(
    hass: HomeAssistant, client: FakeIntelliConnect, setup: Any
) -> None:
    await setup_integration(hass, client)
    setup(client)
    with pytest.raises(HomeAssistantError, match="nothing sent"):
        await async_set_program_speed(
            hass, _coordinator(hass), PUMP_PROGRAMS[0], 1700, **FAST
        )
    assert client.writes == []


async def test_failed_read_sends_nothing(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.read_error = requests.ConnectionError("down")
    with pytest.raises(HomeAssistantError, match="can't be read, nothing sent"):
        await async_set_program_speed(
            hass, _coordinator(hass), PUMP_PROGRAMS[0], 1700, **FAST
        )
    assert client.writes == []


class _ClientWithoutWrites(FakeIntelliConnect):
    def __getattribute__(self, name: str) -> Any:
        if name == "update_device":
            raise AttributeError(name)
        return super().__getattribute__(name)


async def test_pypentair_without_writes_sends_nothing(hass: HomeAssistant) -> None:
    client = _ClientWithoutWrites(fields())
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="pypentair.*nothing sent") as raised:
        await _set(hass, 1700)
    assert type(raised.value) is HomeAssistantError
    assert client.writes == []
    assert DATA_PROGRAMS not in hass.data or _state(hass).unconfirmed is None


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} error", response=response)


async def test_write_that_was_not_applied(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.write_error = _http_error(400)
    reads = client.read_count
    with pytest.raises(HomeAssistantError, match="nothing changed"):
        await _set(hass, 1700)
    assert client.read_count - reads == 1
    assert _state(hass).unconfirmed is None


@pytest.mark.parametrize(
    "error", [PentairApiException("Unexpected response"), requests.ReadTimeout("t")]
)
async def test_unclear_write_is_settled_by_reading_back(
    hass: HomeAssistant, client: FakeIntelliConnect, error: Exception
) -> None:
    await setup_integration(hass, client)
    client.write_error = error
    client.script(fields(1600), fields(1700))
    await _set(hass, 1700)
    assert float(hass.states.get(ENTITY).state) == 1700

    client.script(fields(1700))  # the next change never shows up
    with pytest.raises(HomeAssistantError, match="reply was unclear.*may still apply"):
        await _set(hass, 1800)
    assert _state(hass).unconfirmed == 1800


async def test_device_must_report_after_the_write(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """Pentair returns the written speed, but the device sends no new report."""
    await setup_integration(hass, client)
    client.script(fields(1600), fields(1700))
    client.reports = False
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, 1700)
    assert client.writes == [{"ifd4": "1700"}]
    assert _state(hass).unconfirmed == 1700


async def test_report_older_than_the_write_does_not_confirm(
    hass: HomeAssistant, client: FakeIntelliConnect, number_env: dict[str, int]
) -> None:
    """Home Assistant's clock is ahead, so reports predate the write by its clock."""
    await setup_integration(hass, client)
    number_env["skew_ms"] = 120_000
    client.script(fields(1600), fields(1700))
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, 1700)


async def test_unconfirmed_write_is_sent_again(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A speed that reads as requested is not trusted while a write is unconfirmed."""
    await setup_integration(hass, client)
    client.script(fields(1600))
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, 1700)
    assert _state(hass).unconfirmed == 1700

    # Back to 1600: it reads as 1600, but the 1700 may still arrive
    client.script(fields(1600), fields(1600), fields(1600))
    await _set(hass, 1600)
    assert client.writes == [{"ifd4": "1700"}, {"ifd4": "1600"}]
    assert _state(hass).unconfirmed is None


async def test_unconfirmed_write_clears_when_the_device_reports_it(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields(1600))
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, 1700)

    client.script(fields(1700))  # it arrived later
    await _set(hass, 1700)
    assert client.writes == [{"ifd4": "1700"}]
    assert _state(hass).unconfirmed is None


async def test_commands_run_one_at_a_time(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields(1600), fields(1600), fields(1700))
    first = hass.async_create_task(_set(hass, 1700))
    second = hass.async_create_task(_set(hass, 1700))
    await asyncio.gather(first, second)
    # The second saw the first's confirmed speed and sent nothing
    assert client.writes == [{"ifd4": "1700"}]


async def test_cancelled_caller_does_not_stop_the_command(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields(1600), fields(1600), fields(1600), fields(1700))
    caller = hass.async_create_task(_set(hass, 1700))
    while not client.writes:
        await asyncio.sleep(0)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert _state(hass).lock.locked()  # still running
    await hass.async_block_till_done(wait_background_tasks=True)
    # It ran on to confirm the speed, then let the next command in
    assert _state(hass).unconfirmed is None
    assert float(hass.states.get(ENTITY).state) == 1700
    assert not _state(hass).lock.locked()


async def test_reload_while_waiting(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """The entry goes away after the write: it stops waiting, and remembers it."""
    await setup_integration(hass, client)
    client.script(fields(1600))
    reads = client.read_count
    with (
        # Current until the write is sent, then gone
        patch.object(field_control, "_is_current", lambda _: not client.writes),
        pytest.raises(HomeAssistantError, match="may still apply"),
    ):
        await _set(hass, 1700)
    assert client.writes == [{"ifd4": "1700"}]
    # Only the planning read: nothing is read after the reload
    assert client.read_count - reads == 1
    assert _state(hass).unconfirmed == 1700


async def test_relay_and_program_commands_are_independent(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    state = hass.data.setdefault(DATA_PROGRAMS, {}).setdefault(
        (INTELLICONNECT_ID, 2), ProgramState()
    )
    await state.lock.acquire()  # program 2 busy
    try:
        client.script(fields(1600), fields(1600), fields(1700))
        await _set(hass, 1700)  # program 1 is not held up
    finally:
        state.lock.release()
    assert client.writes == [{"ifd4": "1700"}]


async def test_echo_without_a_later_report_does_not_confirm(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A report that arrived with the write is the baseline, not a confirmation.

    Pentair returns a written value at once, so the first read after the write
    can carry it whatever the device did. Only a report after that one counts.
    """
    await setup_integration(hass, client)
    client.script(fields(1600), fields(1700))
    original = client.get_device
    after_write = 0

    def get_device(device_id: str) -> dict[str, Any]:
        nonlocal after_write
        if client.writes:
            after_write += 1
            if after_write == 2:
                client.reports = False  # no report after the baseline read
        return original(device_id)

    client.get_device = get_device  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, 1700)
    assert _state(hass).unconfirmed == 1700


async def test_report_from_an_offline_device_does_not_confirm(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields(1600), fields(1700))
    original = client.get_device

    def get_device(device_id: str) -> dict[str, Any]:
        if client.writes:
            client.online = False
        return original(device_id)

    client.get_device = get_device  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, 1700)


async def test_reload_before_the_write_sends_nothing(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields(1600))
    with (
        patch.object(field_control, "_is_current", return_value=False),
        pytest.raises(HomeAssistantError, match="reloaded, nothing sent"),
    ):
        await _set(hass, 1700)
    assert client.writes == []


def _refuse(coro: Any, name: str) -> None:
    coro.close()  # never started
    raise RuntimeError("stopping")


async def test_lock_is_freed_if_the_command_can_not_start(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    with (
        patch.object(hass, "async_create_background_task", side_effect=_refuse),
        pytest.raises(RuntimeError),
    ):
        await _set(hass, 1700)
    assert not _state(hass).lock.locked()
    assert client.writes == []


@pytest.mark.parametrize("which", ["since", "written"])
async def test_echo_does_not_clear_an_unconfirmed_write(
    hass: HomeAssistant, client: FakeIntelliConnect, which: str
) -> None:
    """The speed reads as written, but the device hasn't reported since the write.

    Pentair returns a written value at once, so only a newer device report
    shows the write applied. Without one it is sent again, and not confirmed.
    """
    await setup_integration(hass, client)
    client.script(fields(1700))
    client.reports = False
    await hass.async_block_till_done()
    delivered = client.clock_ms + 1  # the next read's report time
    state = hass.data.setdefault(DATA_PROGRAMS, {}).setdefault(
        (INTELLICONNECT_ID, 1), ProgramState()
    )
    state.unconfirmed = 1700
    # One of the two times is after the device's last report
    state.unconfirmed_since = delivered + 10 if which == "since" else delivered - 10
    state.unconfirmed_written = delivered + 10 if which == "written" else delivered - 10
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, 1700)
    assert client.writes == [{"ifd4": "1700"}]


async def test_device_without_fields_gets_no_numbers(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    client = FakeIntelliConnect(fields())
    client.script(None)  # type: ignore[arg-type]
    await setup_integration(hass, client)
    assert hass.states.async_entity_ids("number") == []
    # Skipped, rather than the platform failing to set up
    assert "platform for number" not in caplog.text


@pytest.mark.parametrize(
    "setup",
    [
        lambda c: setattr(c, "online", False),
        lambda c: setattr(c, "report_age_ms", 200_000),
    ],
)
async def test_untrustworthy_state_makes_it_unavailable(
    hass: HomeAssistant, client: FakeIntelliConnect, setup: Any
) -> None:
    await setup_integration(hass, client)
    assert float(hass.states.get(ENTITY).state) == 1600
    setup(client)
    await _coordinator(hass).async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "unavailable"


async def test_command_cancelled_while_the_caller_waits(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """Home Assistant stopping cancels the command, and the caller is told."""
    await setup_integration(hass, client)
    client.script(fields(1600))
    tasks: list[asyncio.Task[Any]] = []
    create = hass.async_create_background_task

    def capture(coro: Any, name: str) -> asyncio.Task[Any]:
        tasks.append(create(coro, name))
        return tasks[-1]

    with patch.object(hass, "async_create_background_task", capture):
        caller = hass.async_create_task(_set(hass, 1700))
        while not client.writes:
            await asyncio.sleep(0)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)
    assert not _state(hass).lock.locked()
    assert _state(hass).unconfirmed == 1700


@pytest.mark.parametrize(
    "change",
    [
        {"deviceId": None},
        {"deviceType": ["PIF0"]},
    ],
)
async def test_malformed_device_gets_no_numbers(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, change: dict[str, Any]
) -> None:
    client = FakeIntelliConnect(fields())
    original = client.get_device

    def get_device(device_id: str) -> dict[str, Any]:
        response = original(device_id)
        response["data"] = response["data"] | change
        return response

    client.get_device = get_device  # type: ignore[method-assign]
    await setup_integration(hass, client)
    assert hass.states.async_entity_ids("number") == []
    assert "platform for number" not in caplog.text


def test_huge_request_is_refused() -> None:
    assert requested_rpm(10**400) is None
    assert requested_rpm(-(10**400)) is None


# The heater needs the pump's flow: a speed write, which primes the pump, is
# refused while it runs, cools down or may still be cooling down


@pytest.mark.parametrize(
    ("heater", "match"),
    [
        ({"htd1": "1"}, "heater is on"),
        ({"htd1": "0", "htd14": "120"}, "cool-down"),
        ({"htd1": "?"}, "can't be read"),
    ],
)
async def test_speed_refused_while_the_heater_needs_the_flow(
    hass: HomeAssistant,
    client: FakeIntelliConnect,
    heater: dict[str, str],
    match: str,
) -> None:
    await setup_integration(hass, client)
    client.script(fields(1600, **heater))
    with pytest.raises(HomeAssistantError, match=match):
        await _set(hass, 2000)
    assert client.writes == []


async def test_speed_set_with_the_heater_off_and_cooled_down(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    off = {"htd1": "0", "htd14": "0"}
    client.script(fields(1600, **off), fields(1600, **off), fields(2000, **off))
    await _set(hass, 2000)
    assert client.writes == [{"ifd4": "2000"}]


async def test_speed_refused_right_after_a_heater_off(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    # Home Assistant turned the heater off a moment ago; the reports don't
    # show its cool-down yet
    await setup_integration(hass, client)
    off = {"htd1": "0", "htd14": "0"}
    client.script(fields(1600, **off))
    with patch.object(pump_run_control, "_now_ms", lambda: client.clock_ms):
        pump_run_control._state(hass, INTELLICONNECT_ID).heater_off_at = client.clock_ms
        with pytest.raises(HomeAssistantError, match="moments ago"):
            await _set(hass, 2000)
    assert client.writes == []


async def test_a_program_speed_goes_unavailable_when_its_report_goes_stale(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """Without waiting for a poll, as for the switches."""
    entry = await setup_integration(hass, client)
    coordinator = entry.runtime_data.device_coordinators[0]
    coordinator.update_interval = None
    coordinator._unschedule_refresh()
    client.reports = False
    delivered = client._delivered
    assert delivered is not None
    assert hass.states.get(ENTITY).state == "1600"
    # At the limit it is still available, as writes still act then
    client.clock_ms = delivered + 180_000
    async_fire_time_changed_exact(
        hass, dt_util.utc_from_timestamp(delivered / 1000 + 180), fire_all=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "1600"
    # Within a moment of writes starting to refuse
    client.clock_ms = delivered + 180_011
    async_fire_time_changed_exact(
        hass, dt_util.utc_from_timestamp(delivered / 1000 + 180.011), fire_all=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "unavailable"
    # A fresh report makes it available again, and the timer is set anew
    client.reports = True
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "1600"
    fresh = client._delivered
    assert fresh > delivered
    client.reports = False
    client.clock_ms = fresh + 180_011
    async_fire_time_changed_exact(
        hass, dt_util.utc_from_timestamp(fresh / 1000 + 180.011), fire_all=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "unavailable"
