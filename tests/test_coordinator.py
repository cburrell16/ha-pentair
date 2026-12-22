"""Device coordinator write tests against Home Assistant."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from botocore.exceptions import ClientError
from pypentair import PentairApiException, PentairAuthenticationError
import pytest
import requests

from custom_components.pentair_cloud.coordinator import (
    WRITE_HOLD,
    PentairDeviceDataUpdateCoordinator,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

try:
    from pytest_homeassistant.common import async_fire_time_changed
except ImportError:
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests.conftest import (
    INTELLIVIBE_ID,
    FakePentair,
    intellivibe_device,
    setup_integration,
)


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "nope"}}, "InitiateAuth")


async def _device_coordinator(
    hass: HomeAssistant, client: FakePentair
) -> PentairDeviceDataUpdateCoordinator:
    entry = await setup_integration(hass, client)
    return next(
        dc
        for dc in entry.runtime_data.device_coordinators
        if dc.device_id == INTELLIVIBE_ID
    )


def _field(coordinator: PentairDeviceDataUpdateCoordinator, key: str) -> Any:
    raw = coordinator.data["data"]["fields"][key]
    return raw.get("value") if isinstance(raw, dict) else raw


def _polled(key: str, value: str) -> dict[str, Any]:
    device = intellivibe_device()
    device["fields"][key] = {"value": value}
    return {"data": device}


async def test_write_updates_local_value_and_holds_it(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device(l1d3="")])
    coordinator = await _device_coordinator(hass, client)

    await coordinator.async_set_fields({"l1d3": "3"})

    assert client.writes == [(INTELLIVIBE_ID, {"l1d3": "3"})]
    assert _field(coordinator, "l1d3") == "3"
    assert "l1d3" in coordinator._held_fields

    # A stale poll still reporting the old value keeps the written one.
    assert (
        coordinator._apply_held_fields(_polled("l1d3", ""))["data"]["fields"]["l1d3"][
            "value"
        ]
        == "3"
    )
    # Once the cloud reports the written value, the hold ends.
    coordinator._apply_held_fields(_polled("l1d3", "3"))
    assert "l1d3" not in coordinator._held_fields


async def test_hold_ends_when_cloud_echoes_color_in_other_case(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """A hex color echoed in upper case still counts as the written value."""
    client = FakePentair([intellivibe_device()])
    coordinator = await _device_coordinator(hass, client)

    await coordinator.async_set_fields({"l1d2": "#04abff00"})
    assert "l1d2" in coordinator._held_fields

    result = coordinator._apply_held_fields(_polled("l1d2", "#04ABFF00"))
    assert "l1d2" not in coordinator._held_fields
    assert result["data"]["fields"]["l1d2"]["value"] == "#04ABFF00"


async def test_hold_ends_after_write_hold(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device(l1d3="")])
    coordinator = await _device_coordinator(hass, client)

    await coordinator.async_set_fields({"l1d3": "3"})
    value, expires = coordinator._held_fields["l1d3"]
    coordinator._held_fields["l1d3"] = (value, expires - WRITE_HOLD - 1)

    result = coordinator._apply_held_fields(_polled("l1d3", "4"))
    assert result["data"]["fields"]["l1d3"]["value"] == "4"
    assert coordinator._held_fields == {}


async def test_reserved_fields_are_rejected_before_writing(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device()])
    coordinator = await _device_coordinator(hass, client)

    with pytest.raises(ValueError, match="Refusing to write"):
        await coordinator.async_set_fields({"rsv3": "1"})

    assert client.writes == []


async def test_rejected_credentials_start_reauth(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device(l1d8="0")])
    coordinator = await _device_coordinator(hass, client)
    flows_before = len(hass.config_entries.flow.async_progress())

    def reject(device_id: str, fields: dict[str, str]) -> None:
        raise PentairAuthenticationError("rejected")

    client.update_device = reject  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_fields({"l1d8": "1"})
    await hass.async_block_till_done()

    assert len(hass.config_entries.flow.async_progress()) == flows_before + 1
    assert _field(coordinator, "l1d8") == "0"


async def test_cognito_not_authorized_starts_reauth(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device()])
    coordinator = await _device_coordinator(hass, client)

    def reject(device_id: str, fields: dict[str, str]) -> None:
        raise _client_error("NotAuthorizedException")

    client.update_device = reject  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_fields({"l1d8": "1"})
    await hass.async_block_till_done()

    assert hass.config_entries.flow.async_progress()


async def test_temporary_cognito_error_is_not_reauth(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device()])
    coordinator = await _device_coordinator(hass, client)

    def throttle(device_id: str, fields: dict[str, str]) -> None:
        raise _client_error("TooManyRequestsException")

    client.update_device = throttle  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_fields({"l1d8": "1"})
    await hass.async_block_till_done()

    assert not hass.config_entries.flow.async_progress()


async def test_unconfirmed_write_raises(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """The request may have been applied, so the error is raised to the caller."""
    client = FakePentair([intellivibe_device(l1d8="0")])
    coordinator = await _device_coordinator(hass, client)

    def fail(device_id: str, fields: dict[str, str]) -> None:
        raise PentairApiException("Unexpected response: not JSON")

    client.update_device = fail  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_fields({"l1d8": "1"})

    assert _field(coordinator, "l1d8") == "0"
    assert not hass.config_entries.flow.async_progress()


async def test_request_error_raises(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device()])
    coordinator = await _device_coordinator(hass, client)

    def fail(device_id: str, fields: dict[str, str]) -> None:
        raise requests.Timeout("timed out")

    client.update_device = fail  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_fields({"l1d8": "1"})


async def test_hold_ends_when_cleared_field_is_dropped(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """A field written as empty that the cloud returns as null counts as caught up."""
    client = FakePentair([intellivibe_device(l1d3="3")])
    coordinator = await _device_coordinator(hass, client)

    await coordinator.async_set_fields({"l1d3": ""})
    assert "l1d3" in coordinator._held_fields

    polled = _polled("l1d3", "")
    polled["data"]["fields"]["l1d3"] = {"value": None}
    coordinator._apply_held_fields(polled)
    assert "l1d3" not in coordinator._held_fields


async def test_hold_ends_when_cleared_field_is_missing(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device(l1d2="#0428ff00")])
    coordinator = await _device_coordinator(hass, client)

    await coordinator.async_set_fields({"l1d2": ""})
    assert "l1d2" in coordinator._held_fields

    polled = _polled("l1d2", "")
    del polled["data"]["fields"]["l1d2"]
    coordinator._apply_held_fields(polled)
    assert "l1d2" not in coordinator._held_fields


async def test_hold_ends_when_number_is_echoed_with_decimal(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device(l1d4="100")])
    coordinator = await _device_coordinator(hass, client)

    await coordinator.async_set_fields({"l1d4": "50"})
    assert "l1d4" in coordinator._held_fields

    coordinator._apply_held_fields(_polled("l1d4", "50.0"))
    assert "l1d4" not in coordinator._held_fields


async def test_display_is_reconciled_when_hold_ends(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """A write the cloud never returns shows the cloud's value once the hold ends."""
    client = FakePentair([intellivibe_device(l1d3="")])
    coordinator = await _device_coordinator(hass, client)

    await coordinator.async_set_fields({"l1d3": "3"})
    # The read-back still gets the old value, so the written one is kept
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert _field(coordinator, "l1d3") == "3"
    assert coordinator._unsub_write_refresh is not None

    value, expires = coordinator._held_fields["l1d3"]
    coordinator._held_fields["l1d3"] = (value, expires - WRITE_HOLD - 1)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=WRITE_HOLD + 2))
    await hass.async_block_till_done()

    assert _field(coordinator, "l1d3") == ""
    assert coordinator._held_fields == {}
    assert coordinator._unsub_write_refresh is None


async def test_failed_write_drops_earlier_hold(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """The read-back after an ambiguous failure shows the cloud's value."""
    client = FakePentair([intellivibe_device(l1d8="0")])
    coordinator = await _device_coordinator(hass, client)
    await coordinator.async_set_fields({"l1d8": "1"})
    assert "l1d8" in coordinator._held_fields

    def fail(device_id: str, fields: dict[str, str]) -> None:
        raise requests.Timeout("timed out")

    client.update_device = fail  # type: ignore[method-assign]
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_fields({"l1d8": "0"})

    assert "l1d8" not in coordinator._held_fields
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert _field(coordinator, "l1d8") == "0"


async def test_failing_reads_do_not_keep_refreshing(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """An expired hold is dropped even when the read-back fails."""
    client = FakePentair([intellivibe_device(l1d3="")])
    coordinator = await _device_coordinator(hass, client)
    await coordinator.async_set_fields({"l1d3": "3"})

    def fail(device_id: str) -> None:
        raise requests.Timeout("timed out")

    client.get_device = fail  # type: ignore[method-assign]
    value, expires = coordinator._held_fields["l1d3"]
    coordinator._held_fields["l1d3"] = (value, expires - WRITE_HOLD - 1)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()

    assert coordinator._held_fields == {}
    assert coordinator._unsub_write_refresh is None


async def test_write_refresh_does_not_rearm_after_shutdown(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device(l1d3="")])
    coordinator = await _device_coordinator(hass, client)
    await coordinator.async_set_fields({"l1d3": "3"})

    await coordinator.async_shutdown()
    await coordinator._async_write_refresh(None)

    assert coordinator._unsub_write_refresh is None


async def test_empty_reads_do_not_keep_refreshing(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """An expired hold is dropped when the read-back returns no device."""
    client = FakePentair([intellivibe_device(l1d3="")])
    coordinator = await _device_coordinator(hass, client)
    await coordinator.async_set_fields({"l1d3": "3"})

    client.get_device = lambda device_id: {}  # type: ignore[method-assign]
    value, expires = coordinator._held_fields["l1d3"]
    coordinator._held_fields["l1d3"] = (value, expires - WRITE_HOLD - 1)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()

    assert coordinator._held_fields == {}
    assert coordinator._unsub_write_refresh is None
