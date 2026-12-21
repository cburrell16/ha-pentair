"""Water softener sensor tests."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

try:
    from pytest_homeassistant.common import MockConfigEntry
except ImportError:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pentair_cloud.const import DOMAIN
from custom_components.pentair_cloud.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

SOFTENER_ID = "softener-device"

# Field codes, names, units and value formats from a Foleo (POE1) softener
SOFTENER_FIELDS: dict[str, tuple[str, str, str]] = {
    "s24": ("vol_used_4m_lastregen", "gal", "91.4"),
    "s28": ("volume_left", "gal", "441.2"),
    "s29": ("reserve_capacity", "gal", "160.9"),
    "s30": ("no_of_regens", "NA", "8"),
    "s38": ("last_error", "NA", "0"),
    "s55": ("day_volume_used", "gal", "92.5"),
    "s56": ("avg_water_use_1", "gal", "71.3"),
    "s62": ("avg_water_use_7", "gal", "63.9"),
    "s65": ("WiFi SSID", "None", "Home network"),
    "s8": ("regen_trigr_hour", "hr", "2"),
    "t5": ("curr_flow_rate", "gal/min", "0"),
}


def softener_device(**values: str) -> dict[str, Any]:
    """Return a softener payload, with optional field values replaced."""
    return {
        "deviceId": SOFTENER_ID,
        "deviceType": "POE1",
        "pname": "Foleo Water Softener",
        "productInfo": {"maker": "Pentair", "model": "Foleo", "nickName": "Softener"},
        "delivered": 1797884543834,
        "fields": {
            code: {
                "name": name,
                "unit": unit,
                "category": "status",
                "value": values.get(code, value),
            }
            for code, (name, unit, value) in SOFTENER_FIELDS.items()
        },
    }


class FakePentair:
    """Stand-in for pypentair's Pentair client."""

    def __init__(self, device: dict[str, Any]) -> None:
        self.device = device

    def get_auth(self) -> None:
        return None

    def get_devices(self) -> dict[str, Any]:
        return {"data": [self.device]}

    def get_device(self, device_id: str) -> dict[str, Any]:
        return {"data": self.device}


async def setup_integration(
    hass: HomeAssistant, client: FakePentair, *registered: str
) -> MockConfigEntry:
    """Set up the integration, registering sensors with these field codes first."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"username": "user@example.com", "access_token": "token"},
        unique_id="user@example.com",
        version=1,
        minor_version=2,
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for code in registered:
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{SOFTENER_ID}-{code}",
            config_entry=entry,
            suggested_object_id=f"softener_{SOFTENER_FIELDS[code][0]}",
            entity_category=EntityCategory.DIAGNOSTIC,
        )
    with patch("custom_components.pentair_cloud.Pentair", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _entity_id(hass: HomeAssistant, code: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{SOFTENER_ID}-{code}"
    )
    assert entity_id is not None
    return entity_id


def _entity(hass: HomeAssistant, code: str) -> Any:
    return hass.data["sensor"].get_entity(_entity_id(hass, code))


@pytest.mark.parametrize(
    ("code", "name", "device_class", "state_class", "unit", "category"),
    [
        (
            "s28",
            "Soft water remaining",
            SensorDeviceClass.VOLUME_STORAGE,
            SensorStateClass.MEASUREMENT,
            "gal",
            None,
        ),
        (
            "s55",
            "Water used today",
            SensorDeviceClass.WATER,
            SensorStateClass.TOTAL_INCREASING,
            "gal",
            None,
        ),
        (
            "s24",
            "Water used since regeneration",
            SensorDeviceClass.WATER,
            SensorStateClass.TOTAL_INCREASING,
            "gal",
            None,
        ),
        (
            "t5",
            "Water flow",
            SensorDeviceClass.VOLUME_FLOW_RATE,
            SensorStateClass.MEASUREMENT,
            "gal/min",
            None,
        ),
        (
            "s29",
            "Reserve capacity",
            SensorDeviceClass.VOLUME_STORAGE,
            SensorStateClass.MEASUREMENT,
            "gal",
            EntityCategory.DIAGNOSTIC,
        ),
        (
            "s56",
            "Average water use 1",
            SensorDeviceClass.VOLUME,
            None,
            "gal",
            EntityCategory.DIAGNOSTIC,
        ),
        (
            "s62",
            "Average water use 7",
            SensorDeviceClass.VOLUME,
            None,
            "gal",
            EntityCategory.DIAGNOSTIC,
        ),
        (
            "s30",
            "Regenerations",
            None,
            SensorStateClass.TOTAL_INCREASING,
            None,
            EntityCategory.DIAGNOSTIC,
        ),
        (
            "s8",
            "Regeneration hour",
            None,
            None,
            None,
            EntityCategory.DIAGNOSTIC,
        ),
    ],
)
async def test_known_softener_sensors(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    code: str,
    name: str,
    device_class: SensorDeviceClass | None,
    state_class: SensorStateClass | None,
    unit: str | None,
    category: EntityCategory | None,
) -> None:
    await setup_integration(hass, FakePentair(softener_device()))

    entity = _entity(hass, code)
    assert entity.name == name
    assert entity.device_class == device_class
    assert entity.state_class == state_class
    assert entity.native_unit_of_measurement == unit
    assert entity.entity_category == category


async def test_values_are_numbers_and_volumes_convert(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """New sensors show the unit system's units; the device reports gallons."""
    await setup_integration(hass, FakePentair(softener_device()))

    volume_left = hass.states.get(_entity_id(hass, "s28"))
    assert volume_left.attributes["unit_of_measurement"] == "L"
    assert float(volume_left.state) == pytest.approx(441.2 * 3.785411784, abs=0.01)
    assert _entity(hass, "s30").native_value == 8
    assert hass.states.get(_entity_id(hass, "s8")).state == "2"


async def test_non_numeric_value_is_unknown(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    await setup_integration(hass, FakePentair(softener_device(s28="NA", t5="nan")))

    assert hass.states.get(_entity_id(hass, "s28")).state == "unknown"
    assert hass.states.get(_entity_id(hass, "t5")).state == "unknown"


async def test_other_fields_keep_their_reported_names(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    await setup_integration(hass, FakePentair(softener_device()))

    entity = _entity(hass, "s38")
    assert entity.name == "Last_error"
    assert entity.native_unit_of_measurement is None
    assert entity.entity_category == EntityCategory.DIAGNOSTIC
    assert hass.states.get(_entity_id(hass, "s38")).state == "0"


async def test_existing_sensors_are_kept_and_updated(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Sensors created by earlier versions keep their entity ids and history."""
    await setup_integration(hass, FakePentair(softener_device()), "s28")

    entity_id = _entity_id(hass, "s28")
    assert entity_id == "sensor.softener_volume_left"
    registry_entry = er.async_get(hass).async_get(entity_id)
    assert registry_entry.entity_category is None
    assert registry_entry.original_name == "Soft water remaining"
    assert registry_entry.original_device_class == SensorDeviceClass.VOLUME_STORAGE
    assert hass.states.get(entity_id).state == "441.2"


async def test_diagnostics_redact_the_softener_ssid(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    entry = await setup_integration(hass, FakePentair(softener_device()))

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    device = diagnostics["get_device"]["***vice"]["data"]
    assert device["fields"]["s65"] == "**REDACTED**"
    assert device["fields"]["s28"]["value"] == "441.2"
    assert "Home network" not in str(diagnostics)
