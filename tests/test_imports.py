"""Import and metadata checks for the IntelliVibe platforms."""

from __future__ import annotations

from custom_components.pentair_cloud import PLATFORMS, light, sensor
from custom_components.pentair_cloud.const import TO_REDACT
from homeassistant.core import HomeAssistant


async def test_new_modules_import(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    assert callable(light.async_setup_entry)
    assert callable(sensor.async_setup_entry)


async def test_platforms_include_light(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    assert "light" in PLATFORMS


async def test_intellivibe_current_draw_is_diagnostic(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    current, temperature = sensor._intellivibe_sensors()
    assert current.translation_key == "current_draw"
    assert current.entity_category == "diagnostic"
    assert temperature.translation_key == "controller_temperature"
    assert getattr(temperature, "entity_category", None) is None


async def test_intellivibe_location_is_redacted(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    assert {"rsv11", "rsv12"} <= TO_REDACT
