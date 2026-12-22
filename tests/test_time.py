"""IntelliConnect relay schedule time tests against Home Assistant."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, time
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.pentair_cloud import (
    field_control,
    relay_control,
    schedule_control,
    time as time_platform,
)
from custom_components.pentair_cloud.field_control import FieldState
from custom_components.pentair_cloud.relay import (
    RELAY_1,
    in_window,
    schedule_invalid,
    schedule_time,
)
from custom_components.pentair_cloud.relay_control import DATA_RELAYS, RelayState
from custom_components.pentair_cloud.schedule_control import (
    DATA_SCHEDULES,
    async_set_schedule_time,
    to_local_time,
    to_utc_seconds,
)
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from tests.conftest import (
    INTELLICONNECT_ID,
    FakeIntelliConnect,
    relay_fields,
    setup_integration,
)

START = "time.pool_relay_1_schedule_start"
STOP = "time.pool_relay_1_schedule_stop"
FAST = {"verify_timeout": 0.3, "verify_interval": 0.01}


@pytest.fixture
def client() -> FakeIntelliConnect:
    """Return a fake client whose relay runs 9000 to 14400 s after midnight UTC."""
    return FakeIntelliConnect(relay_fields())


@pytest.fixture(autouse=True)
async def time_env(
    hass: HomeAssistant, client: FakeIntelliConnect, enable_custom_integrations: None
) -> Iterator[None]:
    """Run in Phoenix (UTC-7 all year) on the fake's clock, confirming quickly."""
    await hass.config.async_set_time_zone("America/Phoenix")
    with (
        patch.object(relay_control, "_now_ms", lambda: client.clock_ms),
        patch.object(field_control, "_now_ms", lambda: client.clock_ms),
        patch.object(
            time_platform,
            "async_set_schedule_time",
            partial(async_set_schedule_time, **FAST),
        ),
        patch.object(
            time_platform,
            "_utcnow",
            lambda: datetime.fromtimestamp(client.clock_ms / 1000, UTC),
        ),
    ):
        yield


async def _set(hass: HomeAssistant, entity: str, value: str) -> None:
    await hass.services.async_call(
        "time", "set_value", {ATTR_ENTITY_ID: entity, "time": value}, blocking=True
    )


def _coordinator(hass: HomeAssistant) -> Any:
    entry = hass.config_entries.async_entries("pentair_cloud")[0]
    return entry.runtime_data.device_coordinators[0]


async def test_times_are_created_in_local_time(
    hass: HomeAssistant, client: FakeIntelliConnect, entity_registry: er.EntityRegistry
) -> None:
    await setup_integration(hass, client)
    # 9000 and 14400 seconds after midnight UTC are 19:30 and 21:00 in Phoenix
    assert hass.states.get(START).state == "19:30:00"
    assert hass.states.get(STOP).state == "21:00:00"
    assert hass.states.get(START).attributes["friendly_name"] == (
        "Pool Relay 1 schedule start"
    )
    entry = entity_registry.async_get(STOP)
    assert entry is not None
    assert entry.unique_id.endswith("relay1_schedule_stop")


async def test_no_times_without_the_schedule_fields(hass: HomeAssistant) -> None:
    await setup_integration(hass, FakeIntelliConnect(relay_fields(stop=None)))
    assert hass.states.async_entity_ids("time") == []


async def test_device_without_fields_gets_no_times(hass: HomeAssistant) -> None:
    client = FakeIntelliConnect(relay_fields())
    client.script(None)  # type: ignore[arg-type]
    await setup_integration(hass, client)
    assert hass.states.async_entity_ids("time") == []


@pytest.mark.parametrize(
    ("entity", "value", "write"),
    [
        (STOP, "21:30", {"ra2": "16200"}),
        (START, "19:00", {"ra1": "7200"}),
        # 17:00 in Phoenix is midnight UTC
        (START, "17:00", {"ra1": "0"}),
    ],
)
async def test_time_is_written_in_utc_and_confirmed(
    hass: HomeAssistant,
    client: FakeIntelliConnect,
    entity: str,
    value: str,
    write: dict[str, str],
) -> None:
    await setup_integration(hass, client)
    key, seconds = next(iter(write.items()))
    old = relay_fields()
    new = old | {key: {"value": seconds, "name": key}}
    client.script(old, old, new)
    reads = client.read_count
    await _set(hass, entity, value)
    assert client.writes == [write]
    # Planning read, one still old, then confirmed
    assert client.read_count - reads == 3
    assert hass.states.get(entity).state == f"{value}:00"


async def test_nothing_is_sent_when_already_set(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    reads = client.read_count
    await _set(hass, START, "19:30")
    assert client.writes == []
    assert client.read_count - reads == 1


@pytest.mark.parametrize(
    ("entity", "value", "reason"),
    [
        # Past the stop, 21:00
        (START, "21:30", "after its stop"),
        (START, "21:00", "the same"),
        # Before the start, 19:30
        (STOP, "19:00", "after its stop"),
        # 17:30 is 00:30 UTC: the window would cross midnight UTC
        (STOP, "17:30", "after its stop"),
        (STOP, "17:00", "midnight UTC"),
    ],
)
async def test_window_that_would_not_run_is_refused(
    hass: HomeAssistant,
    client: FakeIntelliConnect,
    entity: str,
    value: str,
    reason: str,
) -> None:
    await setup_integration(hass, client)
    with pytest.raises(ServiceValidationError, match=f"{reason}.*nothing sent"):
        await _set(hass, entity, value)
    assert client.writes == []


async def test_seconds_are_refused(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    reads = client.read_count
    with pytest.raises(ServiceValidationError, match="whole minute"):
        await _set(hass, STOP, "21:30:15")
    assert client.writes == []
    assert client.read_count == reads


@pytest.mark.parametrize(
    "setup",
    [
        lambda c: setattr(c, "online", False),
        lambda c: setattr(c, "report_age_ms", 200_000),
        lambda c: c.script(relay_fields(start="x")),
        lambda c: c.script(relay_fields(stop="86401")),
    ],
)
async def test_untrustworthy_state_sends_nothing(
    hass: HomeAssistant, client: FakeIntelliConnect, setup: Any
) -> None:
    await setup_integration(hass, client)
    setup(client)
    with pytest.raises(HomeAssistantError, match="nothing sent"):
        await async_set_schedule_time(
            hass, _coordinator(hass), RELAY_1, "stop", time(21, 30), **FAST
        )
    assert client.writes == []


@pytest.mark.parametrize(
    "setup",
    [
        lambda c: setattr(c, "online", False),
        lambda c: setattr(c, "report_age_ms", 200_000),
        lambda c: c.script(relay_fields(stop="x")),
    ],
)
async def test_untrustworthy_state_makes_it_unavailable(
    hass: HomeAssistant, client: FakeIntelliConnect, setup: Any
) -> None:
    await setup_integration(hass, client)
    assert hass.states.get(START).state == "19:30:00"
    setup(client)
    await _coordinator(hass).async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(START).state == "unavailable"


async def test_unconfirmed_write_is_remembered_and_sent_again(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    # The cloud echoes the new stop, but no report after the write comes
    client.script(relay_fields(), relay_fields(stop="16200"))
    client.reports = False
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, STOP, "21:30")
    state = hass.data[DATA_SCHEDULES][(INTELLICONNECT_ID, 1, "stop")]
    assert state.unconfirmed == 16200
    # The field reads 16200, but only the echo: the write is sent again
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, STOP, "21:30")
    assert client.writes == [{"ra2": "16200"}, {"ra2": "16200"}]
    # A report after the writes shows it, so it applied and nothing is sent
    client.reports = True
    await _set(hass, STOP, "21:30")
    assert len(client.writes) == 2
    assert state.unconfirmed is None


async def test_schedule_waits_for_a_relay_command(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A schedule change shares the relay's lock with its on and off."""
    await setup_integration(hass, client)
    relays = hass.data.setdefault(DATA_RELAYS, {})
    lock = relays.setdefault((INTELLICONNECT_ID, 1), RelayState()).lock
    await lock.acquire()
    client.script(relay_fields(), relay_fields(), relay_fields(stop="16200"))
    task = hass.async_create_task(_set(hass, STOP, "21:30"))
    for _ in range(20):
        await asyncio.sleep(0)
    assert client.writes == []
    assert not task.done()
    lock.release()
    await asyncio.wait_for(task, 5)
    assert client.writes == [{"ra2": "16200"}]
    assert (
        hass.data[DATA_SCHEDULES][(INTELLICONNECT_ID, 1, "stop")].lock
        is hass.data[DATA_RELAYS][(INTELLICONNECT_ID, 1)].lock
    )


async def test_relay_command_waits_for_a_schedule_change(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """The lock is shared when the schedule is set before any relay command."""
    await setup_integration(hass, client)
    assert DATA_RELAYS not in hass.data or not hass.data[DATA_RELAYS]
    client.script(relay_fields(), relay_fields(), relay_fields(stop="16200"))
    await _set(hass, STOP, "21:30")
    assert (
        hass.data[DATA_SCHEDULES][(INTELLICONNECT_ID, 1, "stop")].lock
        is hass.data[DATA_RELAYS][(INTELLICONNECT_ID, 1)].lock
    )


@pytest.mark.parametrize(
    ("end", "value", "start", "stop", "blocked"),
    [
        ("start", 7200, "9000", "14400", False),
        ("start", 14399, "9000", "14400", False),
        ("start", 14400, "9000", "14400", True),
        ("stop", 9001, "9000", "14400", False),
        ("stop", 9000, "9000", "14400", True),
        ("stop", 0, "9000", "14400", True),
        ("stop", 86400, "9000", "14400", True),
        ("stop", 86400, "9000", "86400", False),
        # A device stop of 0 is midnight, as for 86400
        ("start", 79200, "82800", "0", False),
        ("start", 79200, "82800", "86400", False),
        ("start", 0, "3600", "0", True),
        ("stop", 0, "3600", "14400", True),
        ("stop", 0, "3600", "0", False),
        ("stop", 0, "0", "14400", True),
    ],
)
def test_schedule_invalid(
    end: Any, value: int, start: str, stop: str, blocked: bool
) -> None:
    values = relay_fields(start=start, stop=stop)
    assert (schedule_invalid(RELAY_1, end, value, values) is not None) is blocked
    if not blocked:
        # The window that results is one the switch reads as running
        new = relay_fields(
            start=str(value) if end == "start" else start,
            stop=str(value) if end == "stop" else stop,
        )
        start_s = schedule_time(RELAY_1, "start", new)
        assert start_s is not None
        assert in_window(RELAY_1, new, start_s)


async def test_conversion_follows_daylight_saving(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("America/New_York")
    winter = datetime(2026, 1, 15, 12, tzinfo=UTC)
    summer = datetime(2026, 7, 15, 12, tzinfo=UTC)
    assert to_utc_seconds(time(19, 30), winter) == 1800  # 00:30 UTC
    assert to_utc_seconds(time(19, 30), summer) == 84600  # 23:30 UTC
    assert to_local_time(1800, winter) == time(19, 30)
    assert to_local_time(84600, summer) == time(19, 30)


async def test_conversion_round_trips_in_phoenix(hass: HomeAssistant) -> None:
    now = datetime(2026, 12, 19, 2, 40, tzinfo=UTC)
    for minute in range(0, 1440, 7):
        value = time(minute // 60, minute % 60)
        assert to_local_time(to_utc_seconds(value, now), now) == value
    assert to_local_time(86400, now) == time(17, 0)


async def test_unconfirmed_change_to_the_other_end_blocks(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A window must not be checked against an end the device may not have."""
    await setup_integration(hass, client)
    # The stop moves to 23:00 (21600 UTC) in the cloud's echo only
    client.script(relay_fields(), relay_fields(stop="21600"))
    client.reports = False
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, STOP, "23:00")
    # A start of 22:00 fits the echoed stop, not the device's 21:00, and no
    # report since shows that the device has the new stop
    client.script(relay_fields(stop="21600"))
    writes = len(client.writes)
    with pytest.raises(HomeAssistantError, match="stop.*nothing sent"):
        await _set(hass, START, "22:00")
    assert len(client.writes) == writes


async def test_other_end_is_free_once_a_report_shows_its_change(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A later device report showing the stop clears the block on the start."""
    await setup_integration(hass, client)
    client.script(relay_fields(), relay_fields(stop="21600"))
    client.reports = False
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, STOP, "23:00")
    client.reports = True
    client.clock_ms += 120_000
    client.script(relay_fields(stop="21600"), relay_fields(start="18000", stop="21600"))
    await _set(hass, START, "22:00")
    assert client.writes[-1] == {"ra1": "18000"}
    pending = hass.data[DATA_SCHEDULES][(INTELLICONNECT_ID, 1, "stop")]
    assert pending.unconfirmed is None


@pytest.mark.parametrize(
    ("now", "value"),
    [
        # New York's changeover days, either side of midnight UTC
        (datetime(2026, 3, 8, 12, tzinfo=UTC), time(20, 0)),
        (datetime(2026, 3, 8, 3, tzinfo=UTC), time(20, 0)),
        (datetime(2026, 11, 1, 12, tzinfo=UTC), time(20, 0)),
        (datetime(2026, 11, 1, 3, tzinfo=UTC), time(23, 30)),
        (datetime(2026, 7, 15, 3, 30, tzinfo=UTC), time(0, 15)),
        # The local evening before a change, when the UTC date is already the next
        (datetime(2026, 3, 8, 2, tzinfo=UTC), time(19, 0)),
        (datetime(2026, 3, 8, 2, tzinfo=UTC), time(19, 30)),
        (datetime(2026, 11, 1, 4, tzinfo=UTC), time(19, 0)),
    ],
)
async def test_conversion_round_trips_on_any_day(
    hass: HomeAssistant, now: datetime, value: time
) -> None:
    await hass.config.async_set_time_zone("America/New_York")
    assert to_local_time(to_utc_seconds(value, now), now) == value


async def test_reviewers_evening_case(hass: HomeAssistant) -> None:
    """23:00 UTC on 2026-03-07 is 18:00 in New York, and 18:00 writes it back."""
    await hass.config.async_set_time_zone("America/New_York")
    now = datetime(2026, 3, 8, 2, tzinfo=UTC)
    assert to_local_time(82800, now) == time(18, 0)
    assert to_utc_seconds(time(18, 0), now) == 82800


async def test_existing_midnight_stop_is_kept(hass: HomeAssistant) -> None:
    """A device stop of 86400 shows as 17:00, and setting 17:00 sends nothing."""
    client = FakeIntelliConnect(relay_fields(start="82800", stop="86400"))
    await setup_integration(hass, client)
    assert hass.states.get(STOP).state == "17:00:00"
    await _set(hass, STOP, "17:00")
    assert client.writes == []


async def test_unreadable_window_is_not_a_validation_error(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await setup_integration(hass, client)
    client.script(relay_fields(start="x"))
    with pytest.raises(HomeAssistantError, match="can't be read") as err:
        await async_set_schedule_time(
            hass, _coordinator(hass), RELAY_1, "stop", time(21, 30), **FAST
        )
    assert not isinstance(err.value, ServiceValidationError)


async def test_unconfirmed_schedule_change_blocks_the_relay(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """On or off must not decide from times a pending write may change."""
    await setup_integration(hass, client)
    client.script(relay_fields(), relay_fields(stop="16200"))
    client.reports = False
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, STOP, "21:30")
    writes = len(client.writes)
    client.reports = True
    # A fresh report that still shows the old stop: the write may yet land
    client.script(relay_fields())
    with pytest.raises(HomeAssistantError, match="schedule stop change.*nothing sent"):
        await relay_control.async_set_relay(
            hass, _coordinator(hass), RELAY_1, False, **FAST
        )
    assert len(client.writes) == writes
    # Once a report after the write shows it, the relay command goes ahead
    client.script(relay_fields(mode="3", output="7", stop="16200"))
    await relay_control.async_set_relay(hass, _coordinator(hass), RELAY_1, True, **FAST)
    assert hass.data[DATA_SCHEDULES][(INTELLICONNECT_ID, 1, "stop")].unconfirmed is None


async def test_saving_the_shown_time_on_spring_forward_day_sends_nothing(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """04:30 UTC is not in New York's 2026-03-08; its shown time must not move it."""
    await hass.config.async_set_time_zone("America/New_York")
    client.script(relay_fields(start="16200", stop="36000"))
    client.clock_ms = int(datetime(2026, 3, 8, 12, tzinfo=UTC).timestamp() * 1000)
    await setup_integration(hass, client)
    shown = hass.states.get(START).state
    with patch.object(
        schedule_control.dt_util,
        "utcnow",
        lambda: datetime.fromtimestamp(client.clock_ms / 1000, UTC),
    ):
        # The shown time really does convert back to a different value
        assert (
            schedule_control.to_utc_seconds(
                time.fromisoformat(shown), schedule_control.dt_util.utcnow()
            )
            != 16200
        )
        await _set(hass, START, shown)
    assert client.writes == []


async def test_write_whose_wait_read_nothing_still_clears(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """With no report read after the write, the next two reports decide."""
    await setup_integration(hass, client)
    lock = (
        hass.data.setdefault(DATA_RELAYS, {})
        .setdefault((INTELLICONNECT_ID, 1), RelayState())
        .lock
    )
    pending = FieldState(lock=lock)
    pending.unconfirmed = 16200
    pending.unconfirmed_written = client.clock_ms - 60_000
    hass.data.setdefault(DATA_SCHEDULES, {})[(INTELLICONNECT_ID, 1, "stop")] = pending
    client.script(relay_fields(mode="3", output="7", stop="16200"))
    # The first report read only sets the cutoff, as the write's wait would have
    with pytest.raises(HomeAssistantError, match="schedule stop change"):
        await relay_control.async_set_relay(
            hass, _coordinator(hass), RELAY_1, True, **FAST
        )
    client.clock_ms += 33_000
    await relay_control.async_set_relay(hass, _coordinator(hass), RELAY_1, True, **FAST)
    assert pending.unconfirmed is None


async def test_a_time_that_does_not_exist_today_is_refused(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    await hass.config.async_set_time_zone("America/New_York")
    await setup_integration(hass, client)
    day = datetime(2026, 3, 8, 12, tzinfo=UTC)
    with (
        patch.object(schedule_control.dt_util, "utcnow", lambda: day),
        pytest.raises(ServiceValidationError, match="doesn't exist today"),
    ):
        await async_set_schedule_time(
            hass, _coordinator(hass), RELAY_1, "start", time(2, 30), **FAST
        )
    assert client.writes == []


@pytest.mark.parametrize(
    "day", [datetime(2026, 3, 8, 12, tzinfo=UTC), datetime(2026, 11, 1, 12, tzinfo=UTC)]
)
async def test_only_the_skipped_hour_is_refused(
    hass: HomeAssistant, day: datetime
) -> None:
    """Every minute that happens on a changeover day is accepted."""
    await hass.config.async_set_time_zone("America/New_York")
    missing = [
        (h, m)
        for h in range(24)
        for m in range(60)
        if not schedule_control.local_time_exists(time(h, m), day)
    ]
    assert missing == ([(2, m) for m in range(60)] if day.month == 3 else [])


def test_fall_back_day_shows_the_time_still_to_come() -> None:
    """04:30 UTC is 00:30 and 23:30 in New York on 2026-11-01."""
    import zoneinfo

    with patch.object(
        schedule_control.dt_util,
        "DEFAULT_TIME_ZONE",
        zoneinfo.ZoneInfo("America/New_York"),
    ):
        early = datetime(2026, 11, 1, 4, 0, tzinfo=UTC)  # 00:00 EDT
        noon = datetime(2026, 11, 1, 17, 0, tzinfo=UTC)
        to_local = schedule_control.to_local_time
        assert to_local(16200, early) == time(0, 30)
        assert to_local(16200, noon) == time(23, 30)
        assert to_local(schedule_control.to_utc_seconds(time(23, 30), noon), noon) == (
            time(23, 30)
        )


async def test_write_with_no_report_after_it_is_sent_again(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A write no report was read after is re-sent, even if the device shows it."""
    await setup_integration(hass, client)
    lock = (
        hass.data.setdefault(DATA_RELAYS, {})
        .setdefault((INTELLICONNECT_ID, 1), RelayState())
        .lock
    )
    pending = FieldState(lock=lock)
    pending.unconfirmed = 16200
    pending.unconfirmed_written = client.clock_ms - 60_000
    hass.data.setdefault(DATA_SCHEDULES, {})[(INTELLICONNECT_ID, 1, "stop")] = pending
    client.script(relay_fields(stop="16200"), relay_fields(stop="16200"))
    await _set(hass, STOP, "21:30")
    assert client.writes == [{"ra2": "16200"}]
    assert pending.unconfirmed is None


async def test_report_from_before_the_write_does_not_clear_it(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A report after the cutoff but before the write, by HA's clock, proves nothing."""
    await setup_integration(hass, client)
    lock = (
        hass.data.setdefault(DATA_RELAYS, {})
        .setdefault((INTELLICONNECT_ID, 1), RelayState())
        .lock
    )
    pending = FieldState(lock=lock)
    pending.unconfirmed = 16200
    pending.unconfirmed_since = client.clock_ms - 600_000
    pending.unconfirmed_written = client.clock_ms + 60_000
    hass.data.setdefault(DATA_SCHEDULES, {})[(INTELLICONNECT_ID, 1, "stop")] = pending
    client.script(relay_fields(mode="3", output="7", stop="16200"))
    with pytest.raises(HomeAssistantError, match="schedule stop change.*nothing sent"):
        await relay_control.async_set_relay(
            hass, _coordinator(hass), RELAY_1, True, **FAST
        )
    assert pending.unconfirmed == 16200


async def test_stuck_change_clears_by_setting_the_shown_time(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A write that never landed, then a midnight-UTC window set in the app."""
    await setup_integration(hass, client)
    client.script(relay_fields(), relay_fields(stop="16200"))
    client.reports = False
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, STOP, "21:30")
    # The app sets 16:00-22:00, which crosses midnight UTC
    client.reports = True
    client.clock_ms += 120_000
    app = relay_fields(start="82800", stop="18000")
    client.script(app, app)
    with pytest.raises(HomeAssistantError, match="schedule stop change"):
        await relay_control.async_set_relay(
            hass, _coordinator(hass), RELAY_1, True, **FAST
        )
    client.script(app, relay_fields(start="82800", stop="18000"))
    await _set(hass, STOP, "22:00")
    assert client.writes[-1] == {"ra2": "18000"}
    pending = hass.data[DATA_SCHEDULES][(INTELLICONNECT_ID, 1, "stop")]
    assert pending.unconfirmed is None


async def test_device_stop_of_zero_saves_back_unchanged(hass: HomeAssistant) -> None:
    """A stop of 0 shows as 17:00 in Phoenix, and saving 17:00 sends nothing."""
    client = FakeIntelliConnect(relay_fields(start="82800", stop="0"))
    await setup_integration(hass, client)
    assert hass.states.get(STOP).state == "17:00:00"
    await _set(hass, STOP, "17:00")
    assert client.writes == []


async def test_midnight_stop_picked_while_out_of_date_sends_nothing(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """The entity still shows 21:00; the device already stops at 86400."""
    await setup_integration(hass, client)
    client.script(relay_fields(stop="86400"))
    await _set(hass, STOP, "17:00")
    assert client.writes == []


async def test_shown_time_with_seconds_saves_back(hass: HomeAssistant) -> None:
    """A device start of 3630 shows as 18:00:30, and saving it sends nothing."""
    client = FakeIntelliConnect(relay_fields(start="3630"))
    await setup_integration(hass, client)
    assert hass.states.get(START).state == "18:00:30"
    await _set(hass, START, "18:00:30")
    assert client.writes == []


async def test_resending_an_echoed_write_is_checked_again(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """The echo of an unconfirmed start is not the device's own time."""
    await setup_integration(hass, client)
    client.script(relay_fields(), relay_fields(start="12600"))
    client.reports = False
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, START, "20:30")  # 12600 UTC
    # The app moves the stop to 03:20 UTC before the device reports
    client.script(relay_fields(start="12600", stop="12000"))
    writes = len(client.writes)
    with pytest.raises(ServiceValidationError, match="after its stop"):
        await _set(hass, START, "20:30")
    assert len(client.writes) == writes


async def test_confirmed_write_saves_back_after_an_app_change(
    hass: HomeAssistant, client: FakeIntelliConnect
) -> None:
    """A write confirmed late, then the app crosses midnight: saving it is a no-op."""
    await setup_integration(hass, client)
    client.script(relay_fields(), relay_fields(stop="16200"))
    client.reports = False
    with pytest.raises(HomeAssistantError, match="may still apply"):
        await _set(hass, STOP, "21:30")  # 16200 UTC
    # It applied, and the app then moved the start to 23:00 UTC
    client.reports = True
    client.script(relay_fields(start="82800", stop="16200"))
    writes = len(client.writes)
    await _set(hass, STOP, "21:30")
    assert len(client.writes) == writes
