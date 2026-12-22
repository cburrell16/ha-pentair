"""IntelliVibe zone light tests against Home Assistant."""

from __future__ import annotations

from typing import Any

import pytest

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
)
from homeassistant.const import ATTR_ENTITY_ID, ATTR_FRIENDLY_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from tests.conftest import (
    INTELLIVIBE_ID,
    FakePentair,
    intellivibe_device,
    setup_integration,
)

ZONE_1 = "light.pool_lights_zone_1"


async def _turn_on(hass: HomeAssistant, **kwargs: Any) -> None:
    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: ZONE_1, **kwargs}, blocking=True
    )


async def test_zone_lights_are_created_with_translated_names(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Each zone is a light named from the light.zone translation."""
    await setup_integration(hass, FakePentair([intellivibe_device()]))

    registry = er.async_get(hass)
    entries = sorted(
        entry.unique_id
        for entry in er.async_entries_for_config_entry(
            registry, hass.config_entries.async_entries("pentair_cloud")[0].entry_id
        )
        if entry.domain == "light"
    )
    assert entries == [f"{INTELLIVIBE_ID}-zone_{zone}" for zone in (1, 2, 3, 4)]

    names = [
        hass.states.get(f"light.pool_lights_zone_{zone}").attributes[ATTR_FRIENDLY_NAME]
        for zone in (1, 2, 3, 4)
    ]
    assert names == [f"Pool Lights Zone {zone}" for zone in (1, 2, 3, 4)]

    state = hass.states.get(ZONE_1)
    assert state.state == "on"
    assert state.attributes[ATTR_RGB_COLOR] == (4, 40, 255)
    assert state.attributes["color_mode"] == "rgb"


async def test_turn_on_writes_color_and_clears_show(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device()])
    await setup_integration(hass, client)

    await _turn_on(hass, **{ATTR_RGB_COLOR: (255, 0, 0)})

    assert client.writes == [
        (INTELLIVIBE_ID, {"l1d8": "1", "l1d2": "#ff000000", "l1d3": ""})
    ]


async def test_turn_on_writes_color_temperature(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device()])
    await setup_integration(hass, client)

    await _turn_on(hass, **{ATTR_COLOR_TEMP_KELVIN: 4000, ATTR_BRIGHTNESS: 255})

    assert client.writes == [
        (
            INTELLIVIBE_ID,
            {"l1d8": "1", "l1d4": "100", "l1d2": "K4000", "l1d3": ""},
        )
    ]


async def test_turn_on_writes_show_and_clears_color(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device()])
    await setup_integration(hass, client)

    await _turn_on(hass, **{ATTR_EFFECT: "Romance"})

    assert client.writes == [(INTELLIVIBE_ID, {"l1d8": "1", "l1d3": "3", "l1d2": ""})]


async def test_unknown_effect_raises(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device()])
    await setup_integration(hass, client)

    with pytest.raises((HomeAssistantError, ValueError)):
        await _turn_on(hass, **{ATTR_EFFECT: "Not a show"})

    assert client.writes == []


async def test_turn_off_writes_zone_state(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    client = FakePentair([intellivibe_device()])
    await setup_integration(hass, client)

    await hass.services.async_call(
        "light", "turn_off", {ATTR_ENTITY_ID: "light.pool_lights_zone_3"}, blocking=True
    )

    assert client.writes == [(INTELLIVIBE_ID, {"l3d8": "0"})]


async def test_color_mode_is_unknown_without_a_color_or_kelvin(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """On with a blank color, e.g. after clearing a show, reports unknown."""
    await setup_integration(hass, FakePentair([intellivibe_device(l1d2="", l1d3="")]))

    state = hass.states.get(ZONE_1)
    assert state.state == "on"
    assert state.attributes["color_mode"] == "unknown"
    assert state.attributes.get(ATTR_RGB_COLOR) is None
