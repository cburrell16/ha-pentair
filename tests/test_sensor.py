"""IntelliVibe sensor tests, including the upgrade cleanup."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from tests.conftest import (
    INTELLIVIBE_ID,
    PUMP_ID,
    FakePentair,
    intellivibe_device,
    pump_device,
    setup_integration,
)


def _unique_ids(hass: HomeAssistant, entry_id: str, domain: str = "sensor") -> set[str]:
    return {
        entry.unique_id
        for entry in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
        if entry.domain == domain
    }


def _native_unit(hass: HomeAssistant, entity_id: str) -> str | None:
    """Return the sensor's native unit, before any unit-system conversion."""
    return hass.data["sensor"].get_entity(entity_id).native_unit_of_measurement


def _entity_id(hass: HomeAssistant, unique_id: str, domain: str = "sensor") -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        domain, "pentair_cloud", unique_id
    )
    assert entity_id is not None
    return entity_id


async def test_intellivibe_sensors(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    entry = await setup_integration(
        hass, FakePentair([intellivibe_device(), pump_device()])
    )

    assert _unique_ids(hass, entry.entry_id) == {
        f"{INTELLIVIBE_ID}-last_report",
        f"{INTELLIVIBE_ID}-scs1",
        f"{INTELLIVIBE_ID}-sts1",
        f"{PUMP_ID}-last_report",
        f"{PUMP_ID}-s19",
    }
    current = hass.states.get(_entity_id(hass, f"{INTELLIVIBE_ID}-scs1"))
    assert current.state == "250"
    assert _native_unit(hass, current.entity_id) == "mA"
    temperature = hass.states.get(_entity_id(hass, f"{INTELLIVIBE_ID}-sts1"))
    assert _native_unit(hass, temperature.entity_id) == "°C"


async def test_upgrade_removes_old_intellivibe_field_sensors(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Generic field sensors from earlier versions are removed and purged."""
    old_fields = ["rsv11", "rsv12", "l1d8", "l2d2", "scs1", "sts1", "last_report"]
    registry_entries: list[dict[str, Any]] = [
        {
            "domain": "sensor",
            "unique_id": f"{INTELLIVIBE_ID}-{field}",
            "object_id": f"old_{field}",
        }
        for field in old_fields
    ]
    registry_entries += [
        {"domain": "sensor", "unique_id": f"{PUMP_ID}-s19", "object_id": "pump_s19"},
        {"domain": "sensor", "unique_id": f"{PUMP_ID}-s11", "object_id": "pump_s11"},
    ]
    purged: list[str] = []

    async def purge(call: Any) -> None:
        purged.extend(call.data["entity_id"])

    hass.services.async_register("recorder", "purge_entities", purge)

    entry = await setup_integration(
        hass,
        FakePentair([intellivibe_device(), pump_device()]),
        *registry_entries,
    )
    await hass.async_block_till_done()

    remaining = _unique_ids(hass, entry.entry_id)
    assert remaining == {
        f"{INTELLIVIBE_ID}-last_report",
        f"{INTELLIVIBE_ID}-scs1",
        f"{INTELLIVIBE_ID}-sts1",
        f"{PUMP_ID}-last_report",
        f"{PUMP_ID}-s19",
    }
    # The kept sensors keep their registry entries.
    registry = er.async_get(hass)
    assert (
        registry.async_get_entity_id(
            "sensor", "pentair_cloud", f"{INTELLIVIBE_ID}-scs1"
        )
        == "sensor.old_scs1"
    )
    assert set(purged) == {
        f"sensor.old_{field}" for field in ("rsv11", "rsv12", "l1d8", "l2d2")
    } | {"sensor.pump_s11"}


def _coordinator(entry: Any) -> Any:
    return next(
        dc
        for dc in entry.runtime_data.device_coordinators
        if dc.device_id == INTELLIVIBE_ID
    )


def _native_value(hass: HomeAssistant, entity_id: str) -> Any:
    return hass.data["sensor"].get_entity(entity_id).native_value


async def test_fahrenheit_reading_is_converted_to_celsius(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    await setup_integration(
        hass,
        FakePentair([intellivibe_device(sts1={"value": "70", "unit": "Fahrenheit"})]),
    )
    temperature_id = _entity_id(hass, f"{INTELLIVIBE_ID}-sts1")
    assert _native_unit(hass, temperature_id) == "°C"
    assert _native_value(hass, temperature_id) == 21.1


async def test_amp_reading_is_converted_to_milliamps(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    await setup_integration(
        hass, FakePentair([intellivibe_device(scs1={"value": "0.25", "unit": "A"})])
    )
    current_id = _entity_id(hass, f"{INTELLIVIBE_ID}-scs1")
    assert _native_unit(hass, current_id) == "mA"
    assert _native_value(hass, current_id) == 250


async def test_later_poll_with_another_unit_is_converted(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """The native unit stays fixed and each poll's reading is converted."""
    entry = await setup_integration(
        hass,
        FakePentair([intellivibe_device(sts1={"value": "70", "unit": "Fahrenheit"})]),
    )
    temperature_id = _entity_id(hass, f"{INTELLIVIBE_ID}-sts1")
    current_id = _entity_id(hass, f"{INTELLIVIBE_ID}-scs1")

    _coordinator(entry).async_set_updated_data(
        {
            "data": intellivibe_device(
                sts1={"value": "21", "unit": "Celsius"},
                scs1={"value": "0.2", "unit": "amps"},
            )
        }
    )
    await hass.async_block_till_done()

    assert _native_unit(hass, temperature_id) == "°C"
    assert _native_value(hass, temperature_id) == 21
    assert _native_unit(hass, current_id) == "mA"
    assert _native_value(hass, current_id) == 200


async def test_reading_without_unit_metadata_uses_native_unit(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    await setup_integration(
        hass,
        FakePentair(
            [intellivibe_device(sts1={"value": "21.5"}, scs1={"value": "250"})]
        ),
    )
    temperature_id = _entity_id(hass, f"{INTELLIVIBE_ID}-sts1")
    current_id = _entity_id(hass, f"{INTELLIVIBE_ID}-scs1")
    assert _native_unit(hass, temperature_id) == "°C"
    assert _native_value(hass, temperature_id) == 21.5
    assert _native_unit(hass, current_id) == "mA"
    assert _native_value(hass, current_id) == 250


async def test_upgrade_cleanup_uses_zone_lights_when_device_is_missing(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Old IntelliVibe sensors are removed even if the device isn't listed."""
    registry_entries: list[dict[str, Any]] = [
        {
            "domain": "sensor",
            "unique_id": f"{INTELLIVIBE_ID}-{field}",
            "object_id": f"old_{field}",
        }
        for field in ("rsv11", "l1d8", "scs1")
    ]
    registry_entries.append(
        {
            "domain": "light",
            "unique_id": f"{INTELLIVIBE_ID}-zone_1",
            "object_id": "old_zone_1",
        }
    )
    purged: list[str] = []

    async def purge(call: Any) -> None:
        purged.extend(call.data["entity_id"])

    hass.services.async_register("recorder", "purge_entities", purge)

    entry = await setup_integration(
        hass, FakePentair([pump_device()]), *registry_entries
    )
    await hass.async_block_till_done()

    remaining = _unique_ids(hass, entry.entry_id)
    assert f"{INTELLIVIBE_ID}-rsv11" not in remaining
    assert f"{INTELLIVIBE_ID}-l1d8" not in remaining
    assert f"{INTELLIVIBE_ID}-scs1" in remaining
    assert set(purged) == {"sensor.old_rsv11", "sensor.old_l1d8"}


async def test_history_is_purged_before_registry_entries_are_removed(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    purged: list[str] = []
    present_during_purge: list[bool] = []
    registry = er.async_get(hass)

    async def purge(call: Any) -> None:
        for entity_id in call.data["entity_id"]:
            purged.append(entity_id)
            present_during_purge.append(registry.async_get(entity_id) is not None)

    hass.services.async_register("recorder", "purge_entities", purge)
    entry = await setup_integration(
        hass,
        FakePentair([intellivibe_device(), pump_device()]),
        {
            "domain": "sensor",
            "unique_id": f"{INTELLIVIBE_ID}-rsv11",
            "object_id": "old_rsv11",
        },
        {"domain": "sensor", "unique_id": f"{PUMP_ID}-s11", "object_id": "pump_s11"},
    )
    await hass.async_block_till_done()

    assert set(purged) == {"sensor.old_rsv11", "sensor.pump_s11"}
    assert all(present_during_purge)
    remaining = _unique_ids(hass, entry.entry_id)
    assert f"{INTELLIVIBE_ID}-rsv11" not in remaining
    assert f"{PUMP_ID}-s11" not in remaining


async def test_registry_entries_are_kept_when_recorder_is_missing(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    entry = await setup_integration(
        hass,
        FakePentair([intellivibe_device()]),
        {
            "domain": "sensor",
            "unique_id": f"{INTELLIVIBE_ID}-rsv11",
            "object_id": "old_rsv11",
        },
    )
    await hass.async_block_till_done()

    assert f"{INTELLIVIBE_ID}-rsv11" in _unique_ids(hass, entry.entry_id)


async def test_registry_entries_are_kept_when_purge_fails(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    async def purge(call: Any) -> None:
        raise RuntimeError("purge failed")

    hass.services.async_register("recorder", "purge_entities", purge)
    entry = await setup_integration(
        hass,
        FakePentair([intellivibe_device()]),
        {
            "domain": "sensor",
            "unique_id": f"{INTELLIVIBE_ID}-rsv12",
            "object_id": "old_rsv12",
        },
    )
    await hass.async_block_till_done()

    assert f"{INTELLIVIBE_ID}-rsv12" in _unique_ids(hass, entry.entry_id)
