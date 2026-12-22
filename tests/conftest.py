"""Fixtures for the Pentair Home tests."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

INTELLIVIBE_ID = "iv-device"
PUMP_ID = "pump-device"
INTELLICONNECT_ID = "ic-device"


def intellivibe_device(**fields: Any) -> dict[str, Any]:
    """Return an IntelliVibe (CLW1) device payload."""
    base = {
        "l1d8": "1",
        "l1d2": "#0428ff00",
        "l1d3": "",
        "l1d4": "100",
        "scs1": {"value": "250", "unit": "mA"},
        "sts1": {"value": "21.5", "unit": "Celsius"},
        "rsv11": {"value": "1", "name": "rsv11"},
    }
    base.update(fields)
    return {
        "deviceId": INTELLIVIBE_ID,
        "deviceType": "CLW1",
        "pname": "IntelliVibe",
        "productInfo": {"maker": "Pentair", "nickName": "Pool Lights"},
        "fields": {
            key: value if isinstance(value, dict) else {"value": value, "name": key}
            for key, value in base.items()
        },
    }


def pump_device() -> dict[str, Any]:
    """Return an IntelliFlo pump payload with one generic field sensor."""
    return {
        "deviceId": PUMP_ID,
        "deviceType": "IF31",
        "pname": "IntelliFlo",
        "productInfo": {"maker": "Pentair", "nickName": "Pump"},
        "fields": {"s19": {"value": "1200", "name": "motor speed", "category": "data"}},
    }


class FakePentair:
    """Stand-in for pypentair's Pentair client."""

    def __init__(self, devices: list[dict[str, Any]]) -> None:
        self.devices = {device["deviceId"]: device for device in devices}
        self.writes: list[tuple[str, dict[str, str]]] = []

    def get_auth(self) -> None:
        return None

    def get_devices(self) -> dict[str, Any]:
        return {"data": list(self.devices.values())}

    def get_device(self, device_id: str) -> dict[str, Any]:
        return {"data": self.devices[device_id]}

    def update_device(self, device_id: str, fields: dict[str, str]) -> dict[str, Any]:
        self.writes.append((device_id, fields))
        return {"data": {"code": "set_device_success"}}

    def logout(self) -> None:
        return None


def relay_fields(
    mode: str | None = "2",
    output: str | None = "0",
    start: str | None = "9000",
    stop: str | None = "14400",
) -> dict[str, Any]:
    """Return relay 1 fields as the cloud sends them.

    The default schedule window is 9000 to 14400 seconds after midnight UTC.
    """
    values = {"ra0": mode, "ra4": output, "ra1": start, "ra2": stop}
    return {
        key: {"value": value, "name": key}
        for key, value in values.items()
        if value is not None
    }


class FakeIntelliConnect:
    """Stand-in for pypentair's client with one scripted IntelliConnect.

    Each read of the device takes the next entry of `reads` (the last one
    repeats) and advances a simulated clock by a second. By default every read
    carries a new device report made at that moment, which tests can switch
    off to model a device that has stopped reporting.
    """

    def __init__(self, fields: dict[str, Any] | None = None) -> None:
        self.reads: list[dict[str, Any]] = [fields or relay_fields()]
        self.writes: list[dict[str, str]] = []
        self.write_error: Exception | None = None
        self.clock_ms = 1_800_000_000_000
        self.online = True
        self.reports = True
        self.report_age_ms = 0
        self.omit_delivered = False
        self.read_error: Exception | None = None
        self.read_count = 0
        self._delivered: int | None = None

    def script(self, *reads: dict[str, Any]) -> None:
        """Replace the upcoming reads."""
        self.reads = list(reads)

    def get_auth(self) -> None:
        return None

    def logout(self) -> None:
        return None

    def get_devices(self) -> dict[str, Any]:
        return {"data": [{"deviceId": INTELLICONNECT_ID, "deviceType": "PIF0"}]}

    def get_device(self, device_id: str) -> dict[str, Any]:
        self.read_count += 1
        self.clock_ms += 1000
        if self.read_error is not None:
            raise self.read_error
        if self._delivered is None or self.reports:
            self._delivered = self.clock_ms - self.report_age_ms
        fields = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        device = {
            "deviceId": INTELLICONNECT_ID,
            "deviceType": "PIF0",
            "pname": "IntelliConnect",
            "productInfo": {"maker": "Pentair", "nickName": "Pool"},
            "online": self.online,
            "delivered": self._delivered,
            "fields": fields,
        }
        if self.omit_delivered:
            del device["delivered"]
        return {"data": device}

    def update_device(self, device_id: str, fields: dict[str, str]) -> dict[str, Any]:
        self.writes.append(fields)
        if self.write_error is not None:
            raise self.write_error
        return {"data": {"code": "set_device_success"}}


try:
    from pytest_homeassistant_custom_component.common import MockConfigEntry
except ImportError:  # Home Assistant 2026.12 ships the plugin as pytest_homeassistant
    from pytest_homeassistant.common import MockConfigEntry

# Imported so the patch target below is the module Home Assistant loads.
import custom_components.pentair_cloud  # noqa: F401
from custom_components.pentair_cloud.const import DOMAIN


async def setup_integration(
    hass: Any, client: Any, *registry_entries: dict[str, Any]
) -> MockConfigEntry:
    """Set up the integration with a fake client and optional registry entries."""
    from homeassistant.helpers import entity_registry as er

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"username": "user@example.com", "access_token": "token"},
        unique_id="user@example.com",
        version=1,
        minor_version=2,
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for item in registry_entries:
        registry.async_get_or_create(
            item["domain"],
            DOMAIN,
            item["unique_id"],
            config_entry=entry,
            suggested_object_id=item.get("object_id"),
        )
    with patch("custom_components.pentair_cloud.Pentair", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry
