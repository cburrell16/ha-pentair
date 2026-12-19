"""IntelliConnect relay switch tests against Home Assistant."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from functools import partial
import time
from typing import Any
from unittest.mock import patch

from botocore.exceptions import ClientError
from pypentair import PentairApiException, PentairAuthenticationError
import pytest
import requests

from custom_components.pentair_cloud import relay_control, switch
from custom_components.pentair_cloud.relay import RELAY_1
from custom_components.pentair_cloud.relay_control import DATA_RELAYS, async_set_relay
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from tests.conftest import (
    INTELLICONNECT_ID,
    FakeIntelliConnect,
    relay_fields as fields,
    setup_integration,
)

ENTITY = "switch.pool_relay_1"
OUTSIDE, INSIDE = 20000, 10000
FAST = {"verify_timeout": 0.3, "verify_interval": 0.01}


@pytest.fixture
def client() -> FakeIntelliConnect:
    """Return a fake client whose relay follows its schedule and is off."""
    return FakeIntelliConnect()


@pytest.fixture(autouse=True)
def relay_env(
    client: FakeIntelliConnect, enable_custom_integrations: None
) -> Iterator[dict[str, int]]:
    """Run commands on the fake's clock, with a short wait for confirmation."""
    env = {"now": OUTSIDE, "skew_ms": 0}
    with (
        patch.object(relay_control, "_seconds_after_midnight_utc", lambda: env["now"]),
        patch.object(
            relay_control, "_now_ms", lambda: client.clock_ms + env["skew_ms"]
        ),
        patch.object(switch, "async_set_relay", partial(async_set_relay, **FAST)),
        # The entity's availability uses the wall clock
        patch.object(switch.time, "time", lambda: client.clock_ms / 1000),
    ):
        yield env


async def _call(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call(
        "switch", service, {ATTR_ENTITY_ID: ENTITY}, blocking=True
    )


def _state(hass: HomeAssistant) -> Any:
    return hass.data[DATA_RELAYS][(INTELLICONNECT_ID, 1)]


def _new_state(hass: HomeAssistant) -> Any:
    return hass.data.setdefault(DATA_RELAYS, {}).setdefault(
        (INTELLICONNECT_ID, 1), relay_control.RelayState()
    )


def _coordinator(hass: HomeAssistant) -> Any:
    entry = hass.config_entries.async_entries("pentair_cloud")[0]
    return entry.runtime_data.device_coordinators[0]


async def test_switch_is_created(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    entry = await setup_integration(hass, client)
    registry = er.async_get(hass)
    switches = [
        item.unique_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.domain == "switch"
    ]
    assert switches == [f"{INTELLICONNECT_ID}-relay1"]
    state = hass.states.get(ENTITY)
    assert state.state == "off"
    assert state.attributes["friendly_name"] == "Pool Relay 1"


async def test_no_switch_without_the_relay_fields(hass: HomeAssistant) -> None:
    await setup_integration(hass, FakeIntelliConnect({"x1": {"value": "1"}}))
    assert hass.states.get(ENTITY) is None


async def test_on_is_confirmed_by_a_newer_report(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    # The mode comes back first, then the output follows
    client.script(
        fields("2", "0"), fields("3", "0"), fields("3", "0"), fields("3", "7")
    )
    reads = client.read_count
    await _call(hass, "turn_on")
    assert client.writes == [{"ra0": "3"}]
    # Planning read, baseline read, one with the output lagging, then confirmed
    assert client.read_count - reads == 4
    assert hass.states.get(ENTITY).state == "on"
    assert _state(hass).unconfirmed is None


async def test_off_returns_to_the_schedule(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields("3", "7"), fields("2", "0"))
    await _call(hass, "turn_off")
    assert client.writes == [{"ra0": "2"}]
    assert hass.states.get(ENTITY).state == "off"


@pytest.mark.parametrize(
    ("read", "service", "now"),
    [
        (fields("3", "7"), "turn_on", OUTSIDE),
        (fields("2", "0"), "turn_off", OUTSIDE),
        (fields("2", "7"), "turn_on", INSIDE),
    ],
)
async def test_nothing_is_sent_when_already_there(
    hass: HomeAssistant,
    client: FakeIntelliConnect,
    relay_env: dict[str, int],
    read: dict[str, Any],
    service: str,
    now: int,
) -> None:
    await setup_integration(hass, client)
    relay_env["now"] = now
    client.script(read)
    await _call(hass, service)
    assert client.writes == []


# A refusal the user can act on (the relay's own schedule keeps it on) is a
# ServiceValidationError, which Home Assistant reports as a validation error
# rather than a failure. A refusal caused by the device's state stays a plain
# HomeAssistantError.
@pytest.mark.parametrize(
    ("read", "service", "now", "match", "error"),
    [
        (
            fields("3", "7"),
            "turn_off",
            INSIDE,
            "schedule is active",
            ServiceValidationError,
        ),
        (
            fields("2", "0"),
            "turn_off",
            INSIDE,
            "schedule is active",
            ServiceValidationError,
        ),
        (
            fields("3", "7"),
            "turn_off",
            9000 - 30,
            "schedule starts in",
            ServiceValidationError,
        ),
        (
            fields("3", "7", start=None),
            "turn_off",
            OUTSIDE,
            "schedule can't be read",
            HomeAssistantError,
        ),
        (fields("4", "0"), "turn_on", OUTSIDE, "mode 4", HomeAssistantError),
        (fields("4", "0"), "turn_off", OUTSIDE, "mode 4", HomeAssistantError),
        (fields("2", None), "turn_on", OUTSIDE, "can't be read", HomeAssistantError),
    ],
)
async def test_refusals_send_nothing(
    hass: HomeAssistant,
    client: FakeIntelliConnect,
    relay_env: dict[str, int],
    read: dict[str, Any],
    service: str,
    now: int,
    match: str,
    error: type[HomeAssistantError],
) -> None:
    await setup_integration(hass, client)
    relay_env["now"] = now
    client.script(read)
    with pytest.raises(HomeAssistantError, match=match) as raised:
        await async_set_relay(
            hass, _coordinator(hass), RELAY_1, service == "turn_on", **FAST
        )
    assert type(raised.value) is error
    assert client.writes == []
    assert _state(hass).unconfirmed is None


class _ClientWithoutWrites(FakeIntelliConnect):
    """pypentair older than 0.6.0, which has no update_device."""

    def __getattribute__(self, name: str) -> Any:
        if name == "update_device":
            raise AttributeError(name)
        return super().__getattribute__(name)


async def test_pypentair_without_writes_sends_nothing(hass: HomeAssistant) -> None:
    # Seen live: an older pypentair still loaded in Home Assistant's process.
    # Nothing can have been sent, so no write may be remembered as pending.
    client = _ClientWithoutWrites(fields("2", "0"))
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="pypentair") as raised:
        await async_set_relay(hass, _coordinator(hass), RELAY_1, True, **FAST)
    assert "nothing sent" in str(raised.value)
    assert type(raised.value) is HomeAssistantError
    assert client.writes == []
    assert _state(hass).unconfirmed is None


async def test_failed_read_sends_nothing(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.read_error = requests.ConnectionError("down")
    with pytest.raises(HomeAssistantError, match="can't be read"):
        await async_set_relay(hass, _coordinator(hass), RELAY_1, True, **FAST)
    assert client.writes == []


@pytest.mark.parametrize(
    ("change", "match"),
    [({"online": False}, "offline"), ({"report_age_ms": 400_000}, "last reported")],
)
async def test_offline_or_stale_device_sends_nothing(
    hass: HomeAssistant, client: FakeIntelliConnect, change: dict[str, Any], match: str
) -> None:
    """A device that isn't reporting is not acted on, not even as "already off"."""
    await setup_integration(hass, client)
    for name, value in change.items():
        setattr(client, name, value)
    for want_on in (True, False):
        with pytest.raises(HomeAssistantError, match=match):
            await async_set_relay(hass, _coordinator(hass), RELAY_1, want_on, **FAST)
    assert client.writes == []
    assert hass.states.get(ENTITY).state == "unavailable"


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} error", response=response)


@pytest.mark.parametrize(
    "error",
    [
        PentairAuthenticationError("rejected"),
        _http_error(401),
        ClientError({"Error": {"Code": "NotAuthorizedException"}}, "InitiateAuth"),
    ],
)
async def test_rejected_credentials_start_reauth(
    hass: HomeAssistant, client: FakeIntelliConnect, error: Exception
) -> None:
    await setup_integration(hass, client)
    client.write_error = error
    with pytest.raises(HomeAssistantError, match="reauthenticate"):
        await _call(hass, "turn_on")
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]
    assert _state(hass).unconfirmed is None


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectTimeout("timeout"),
        _http_error(400),
        _http_error(403),
        ClientError({"Error": {"Code": "TooManyRequestsException"}}, "InitiateAuth"),
    ],
)
async def test_write_that_was_not_applied(
    hass: HomeAssistant, client: FakeIntelliConnect, error: Exception
) -> None:
    """Nothing reached the device, so nothing is waited for or remembered."""
    await setup_integration(hass, client)
    client.write_error = error
    reads = client.read_count
    with pytest.raises(HomeAssistantError, match="nothing changed"):
        await _call(hass, "turn_on")
    assert client.read_count - reads == 1
    assert _state(hass).unconfirmed is None


@pytest.mark.parametrize(
    "error",
    [
        PentairApiException("Unexpected response"),
        requests.ReadTimeout("timeout"),
        requests.ConnectionError("reset"),
        requests.exceptions.SSLError("tls"),
        _http_error(502),
        RuntimeError("unexpected"),
    ],
)
async def test_unclear_write_is_settled_by_reading_back(
    hass: HomeAssistant, client: FakeIntelliConnect, error: Exception
) -> None:
    """A write that may have applied is confirmed, or reported as unknown."""
    await setup_integration(hass, client)
    client.write_error = error
    client.script(fields("2", "0"), fields("3", "7"))
    await _call(hass, "turn_on")
    assert hass.states.get(ENTITY).state == "on"

    client.script(fields("3", "7"))  # the off never shows up
    with pytest.raises(HomeAssistantError, match="reply was unclear.*may still apply"):
        await _call(hass, "turn_off")
    assert _state(hass).unconfirmed == "2"


async def test_accepted_write_that_never_shows_up(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields("2", "0"), fields("3", "0"))  # mode returned, output never on
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _call(hass, "turn_on")
    assert _state(hass).unconfirmed == "3"


async def test_read_failures_while_waiting_are_tolerated(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields("3", "7"), fields("2", "0"))
    original = client.get_device
    calls = 0

    def flaky(device_id: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls in (2, 3):
            raise requests.ConnectionError("blip")
        return original(device_id)

    client.get_device = flaky  # type: ignore[method-assign]
    await _call(hass, "turn_off")
    assert client.writes == [{"ra0": "2"}]


async def test_lagging_output_is_waited_for_without_writing(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields("3", "0"), fields("3", "0"), fields("3", "7"))
    await _call(hass, "turn_on")
    assert client.writes == []

    client.script(fields("3", "0"))  # this time it never follows
    with pytest.raises(HomeAssistantError, match="nothing was sent"):
        await _call(hass, "turn_on")
    assert client.writes == []
    assert _state(hass).unconfirmed is None


async def test_device_must_report_after_the_write(
    hass: HomeAssistant, client: FakeIntelliConnect, relay_env: dict[str, int]
) -> None:
    """The output already matches and the mode comes back, but with no new report."""
    await setup_integration(hass, client)
    client.script(fields("2", "7"), fields("3", "7"))  # on, its schedule over
    client.reports = False
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _call(hass, "turn_on")
    assert client.writes == [{"ra0": "3"}]


@pytest.mark.parametrize("skew_ms", [-170_000, -10_000, 0])
async def test_report_made_during_the_write_does_not_confirm(
    hass: HomeAssistant,
    client: FakeIntelliConnect,
    relay_env: dict[str, int],
    skew_ms: int,
) -> None:
    """Even when Home Assistant's clock is behind Pentair's."""
    await setup_integration(hass, client)
    relay_env["skew_ms"] = skew_ms
    client.script(fields("2", "7"), fields("3", "7"))
    client.reports = False
    accept = client.update_device

    def report_while_writing(device_id: str, written: dict[str, str]) -> Any:
        client._delivered = client.clock_ms + 500
        client.clock_ms += 1000
        return accept(device_id, written)

    client.update_device = report_while_writing  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _call(hass, "turn_on")

    client.reports = True  # the device reports again and the retry is confirmed
    await _call(hass, "turn_on")
    assert _state(hass).unconfirmed is None


async def test_late_arriving_old_report_does_not_confirm(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A report newer than the last one can still be older than the write."""
    await setup_integration(hass, client)
    client.reports = False
    client._delivered = client.clock_ms - 170_000  # still fresh enough to act on
    client.script(fields("2", "7"), fields("3", "7"))  # on, its schedule over
    read = client.get_device
    reads = 0

    def delayed_report(device_id: str) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if reads == 3:  # after the planning read and the first one since the write
            client._delivered += 1000
            client.clock_ms += 20_000
        return read(device_id)

    client.get_device = delayed_report  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _call(hass, "turn_on")
    assert client.writes == [{"ra0": "3"}]
    assert reads >= 3


async def test_delayed_report_from_before_the_write_does_not_confirm(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A recent report that arrives late was still made before the write."""
    await setup_integration(hass, client)
    client.reports = False
    client._delivered = client.clock_ms - 60_000
    client.script(fields("2", "7"), fields("3", "7"))  # on, its schedule over
    read = client.get_device
    reads = 0

    def delayed_report(device_id: str) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if reads == 3:  # after the planning read and the first one since the write
            client._delivered += 30_000  # newer, yet 30 seconds before the write
        return read(device_id)

    client.get_device = delayed_report  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _call(hass, "turn_on")
    assert client.writes == [{"ra0": "3"}]
    assert reads >= 3
    assert _state(hass).unconfirmed == "3"


async def test_report_from_before_the_write_does_not_clear_an_unconfirmed_write(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    state = hass.data.setdefault(DATA_RELAYS, {}).setdefault(
        (INTELLICONNECT_ID, 1), relay_control.RelayState()
    )
    # A report newer than the one seen after the write, but older than the write
    state.unconfirmed, state.unconfirmed_since = "3", client.clock_ms - 60_000
    state.unconfirmed_written = client.clock_ms
    client.reports = False
    client._delivered = client.clock_ms - 30_000
    client.script(fields("3", "7"))
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _call(hass, "turn_on")
    assert client.writes == [{"ra0": "3"}]


@pytest.mark.parametrize(("ahead_ms", "confirms"), [(5_000, True), (120_000, False)])
async def test_home_assistant_clock_ahead_of_pentair(
    hass: HomeAssistant,
    client: FakeIntelliConnect,
    relay_env: dict[str, int],
    ahead_ms: int,
    confirms: bool,
) -> None:
    """Confirming takes that much longer, and fails safe when it is far ahead."""
    await setup_integration(hass, client)
    relay_env["skew_ms"] = ahead_ms
    client.script(fields("2", "0"), fields("3", "7"))
    command = async_set_relay(
        hass, _coordinator(hass), RELAY_1, True, verify_timeout=1, verify_interval=0.01
    )
    if confirms:
        reads = client.read_count
        await command
        assert client.read_count - reads > ahead_ms / 1000
        assert _state(hass).unconfirmed is None
    else:
        with pytest.raises(HomeAssistantError, match="may still apply"):
            await command
        assert _state(hass).unconfirmed == "3"


async def test_missing_report_times_still_time_out(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(fields("2", "0"), fields("3", "7"))
    accept = client.update_device

    def then_drop_reports(device_id: str, written: dict[str, str]) -> Any:
        client.omit_delivered = True
        return accept(device_id, written)

    client.update_device = then_drop_reports  # type: ignore[method-assign]
    reads = client.read_count
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await async_set_relay(
            hass,
            _coordinator(hass),
            RELAY_1,
            True,
            verify_timeout=0.05,
            verify_interval=0.01,
        )
    assert client.read_count - reads < 100
    state = _state(hass)
    assert not state.lock.locked()
    assert (state.unconfirmed, state.unconfirmed_since) == ("3", None)


async def test_off_is_written_after_an_unconfirmed_on(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """ "Already off" can't be trusted while a late on may still arrive."""
    await setup_integration(hass, client)
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _call(hass, "turn_on")  # reads stay off
    state = _state(hass)
    assert state.unconfirmed == "3"
    assert state.unconfirmed_since is not None

    client.writes.clear()
    await _call(hass, "turn_off")
    assert client.writes == [{"ra0": "2"}]
    assert state.unconfirmed is None


async def test_unconfirmed_write_clears_when_the_device_reports_it(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    state = hass.data.setdefault(DATA_RELAYS, {}).setdefault(
        (INTELLICONNECT_ID, 1), relay_control.RelayState()
    )
    state.unconfirmed, state.unconfirmed_since = "3", client.clock_ms
    state.unconfirmed_written = client.clock_ms
    client.script(fields("3", "7"))
    await _call(hass, "turn_on")
    assert client.writes == []
    assert state.unconfirmed is None


async def test_returned_mode_without_a_report_does_not_clear_it(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """The mode alone may be the cloud returning what was written."""
    await setup_integration(hass, client)
    state = hass.data.setdefault(DATA_RELAYS, {}).setdefault(
        (INTELLICONNECT_ID, 1), relay_control.RelayState()
    )
    client.script(fields("3", "7"))
    client.reports = False
    state.unconfirmed, state.unconfirmed_since = "3", client.clock_ms + 10_000_000
    state.unconfirmed_written = client.clock_ms
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _call(hass, "turn_on")
    assert client.writes == [{"ra0": "3"}]
    assert state.unconfirmed == "3"

    # Without a report time to compare with, only a confirmed command clears it
    client.reports = True
    state.unconfirmed_since = None
    client.writes.clear()
    await _call(hass, "turn_on")
    assert client.writes == [{"ra0": "3"}]
    assert state.unconfirmed is None


async def test_cancelled_caller_does_not_free_the_relay(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """The next command waits for a write whose caller was cancelled."""
    await setup_integration(hass, client)
    coordinator = _coordinator(hass)
    order: list[str] = []
    accept = client.update_device

    def slow(device_id: str, written: dict[str, str]) -> Any:
        order.append(f"write {written['ra0']} started")
        time.sleep(0.3)
        order.append(f"write {written['ra0']} ended")
        return accept(device_id, written)

    client.update_device = slow  # type: ignore[method-assign]
    on = hass.async_create_task(
        async_set_relay(hass, coordinator, RELAY_1, True, **FAST)
    )
    await asyncio.sleep(0.1)
    on.cancel()
    with pytest.raises(asyncio.CancelledError):
        await on
    try:
        await async_set_relay(hass, coordinator, RELAY_1, False, **FAST)
        order.append("off returned")
    except HomeAssistantError:
        order.append("off raised")
    assert order.index("write 3 ended") < len(order) - 1
    assert order[0] == "write 3 started"
    # The off was not answered from the state read before the on arrived
    assert {"ra0": "2"} in client.writes
    await hass.async_block_till_done()
    assert not _state(hass).lock.locked()


async def test_cancelling_a_queued_command_sends_nothing(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    state = hass.data.setdefault(DATA_RELAYS, {}).setdefault(
        (INTELLICONNECT_ID, 1), relay_control.RelayState()
    )
    await state.lock.acquire()  # another command is running
    queued = hass.async_create_task(
        async_set_relay(hass, _coordinator(hass), RELAY_1, True, **FAST)
    )
    await asyncio.sleep(0.05)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    state.lock.release()
    await asyncio.sleep(0.05)
    assert client.writes == []
    assert not state.lock.locked()


async def test_commands_run_one_at_a_time(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    coordinator = _coordinator(hass)
    running = 0
    most = 0
    accept = client.update_device

    def slow(device_id: str, written: dict[str, str]) -> Any:
        nonlocal running, most
        running += 1
        most = max(most, running)
        time.sleep(0.05)
        running -= 1
        return accept(device_id, written)

    client.update_device = slow  # type: ignore[method-assign]
    client.script(
        fields("2", "0"),
        fields("3", "7"),
        fields("3", "7"),
        fields("3", "7"),
        fields("2", "0"),
    )
    await asyncio.gather(
        async_set_relay(hass, coordinator, RELAY_1, True, **FAST),
        async_set_relay(hass, coordinator, RELAY_1, False, **FAST),
    )
    assert client.writes == [{"ra0": "3"}, {"ra0": "2"}]
    assert most == 1


async def test_reload_while_waiting(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """The write is remembered across the reload, and old data is not trusted."""
    entry = await setup_integration(hass, client)
    old = _coordinator(hass)
    client.script(fields("2", "0"))  # the on never shows up
    command = hass.async_create_task(
        async_set_relay(
            hass, old, RELAY_1, True, verify_timeout=5, verify_interval=0.05
        )
    )
    await asyncio.sleep(0.2)
    assert client.writes == [{"ra0": "3"}]
    with patch("custom_components.pentair_cloud.Pentair", return_value=client):
        assert await hass.config_entries.async_reload(entry.entry_id)
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await command
    assert _state(hass).unconfirmed == "3"

    # A command still holding the old coordinator sends nothing
    client.writes.clear()
    with pytest.raises(HomeAssistantError, match="nothing sent"):
        await async_set_relay(hass, old, RELAY_1, False, **FAST)
    assert client.writes == []

    # The new switch knows about the unconfirmed on, so off is written
    await _call(hass, "turn_off")
    assert client.writes == [{"ra0": "2"}]


async def test_command_cancelled_during_the_write_is_remembered(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """Home Assistant cancels running commands when it stops."""
    await setup_integration(hass, client)
    order: list[str] = []
    accept = client.update_device

    def slow(device_id: str, written: dict[str, str]) -> Any:
        time.sleep(0.3)
        order.append(f"write {written['ra0']} ended")
        return accept(device_id, written)

    client.update_device = slow  # type: ignore[method-assign]
    command = hass.async_create_task(
        relay_control._async_command(
            hass, _coordinator(hass), RELAY_1, _new_state(hass), True, 0.3, 0.01
        )
    )
    await asyncio.sleep(0.1)
    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command
    # The command only ended once the write had, and the write is remembered
    assert order == ["write 3 ended"]
    assert _state(hass).unconfirmed == "3"

    client.update_device = accept  # type: ignore[method-assign]
    client.writes.clear()
    await _call(hass, "turn_off")  # reads still show off, yet off is written
    assert client.writes == [{"ra0": "2"}]


async def test_command_cancelled_while_waiting_is_remembered(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    command = hass.async_create_task(
        relay_control._async_command(
            hass, _coordinator(hass), RELAY_1, _new_state(hass), True, 5, 0.05
        )
    )
    await asyncio.sleep(0.2)
    assert client.writes == [{"ra0": "3"}]
    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command
    assert _state(hass).unconfirmed == "3"


async def test_old_coordinator_data_is_not_trusted_after_a_reload(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """Its refresh no longer fetches, so "already off" would come from old data."""
    entry = await setup_integration(hass, client)
    old = _coordinator(hass)
    with patch("custom_components.pentair_cloud.Pentair", return_value=client):
        assert await hass.config_entries.async_reload(entry.entry_id)
    assert old.data and old.last_update_success
    for want_on in (False, True):
        with pytest.raises(HomeAssistantError, match="can't be read, nothing sent"):
            await async_set_relay(hass, old, RELAY_1, want_on, **FAST)
    assert client.writes == []


async def test_reload_during_the_wait_stops_it(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """Data the old coordinator still holds can't confirm a command."""
    entry = await setup_integration(hass, client)
    old = _coordinator(hass)
    client.script(fields("2", "0"), fields("3", "7"))
    read = client.get_device
    block = True

    def not_yet(device_id: str) -> dict[str, Any]:
        if block and client.writes:
            raise requests.ConnectionError("down")
        return read(device_id)

    client.get_device = not_yet  # type: ignore[method-assign]
    command = hass.async_create_task(
        async_set_relay(
            hass, old, RELAY_1, True, verify_timeout=5, verify_interval=0.05
        )
    )
    await asyncio.sleep(0.2)
    assert client.writes == [{"ra0": "3"}]
    block = False
    with patch("custom_components.pentair_cloud.Pentair", return_value=client):
        assert await hass.config_entries.async_reload(entry.entry_id)
    started = time.monotonic()
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await command
    assert time.monotonic() - started < 2
    assert _state(hass).unconfirmed == "3"


async def test_lagging_output_is_not_confirmed_by_a_late_old_report(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """With nothing written, only the freshness of the report can rule it out."""
    await setup_integration(hass, client)
    client.reports = False
    client._delivered = client.clock_ms - 170_000
    client.script(fields("3", "0"), fields("3", "7"))
    read = client.get_device
    reads = 0

    def delayed_report(device_id: str) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if reads == 2:
            client._delivered += 1000
            client.clock_ms += 20_000
        return read(device_id)

    client.get_device = delayed_report  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError, match="nothing was sent"):
        await _call(hass, "turn_on")
    assert client.writes == []


async def test_lagging_output_is_confirmed_by_the_next_report(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """Nothing was written, so any report after the one planned from counts."""
    await setup_integration(hass, client)
    client.script(fields("3", "0"), fields("3", "7"))
    reads = client.read_count
    await _call(hass, "turn_on")
    assert client.read_count - reads == 2
    assert client.writes == []


async def test_calls_on_an_unavailable_switch_are_skipped_by_home_assistant(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """Documented in the README: a service call can't report this case."""
    await setup_integration(hass, client)
    client.online = False
    await _coordinator(hass).async_refresh()
    assert hass.states.get(ENTITY).state == "unavailable"
    await _call(hass, "turn_on")
    assert client.writes == []
