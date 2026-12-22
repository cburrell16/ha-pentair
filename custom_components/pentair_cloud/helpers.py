"""Helpers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
import logging
from time import time
from typing import Any

from botocore.exceptions import ClientError
from pypentair import PentairAuthenticationError
from pypentair.utils import get_api_field_name_and_value
from requests import HTTPError

_LOGGER = logging.getLogger(__name__)


def convert_timestamp(_ts: float) -> datetime | None:
    """Convert a timestamp to a datetime, or None if it is out of range."""
    try:
        return datetime.fromtimestamp(_ts / (1000 if _ts > time() else 1), UTC)
    except (OverflowError, OSError, ValueError):
        return None


def is_auth_error(err: BaseException) -> bool:
    """Return True if the error means the stored credentials are no longer valid.

    pypentair only wraps errors from the initial token check. A revoked or
    expired refresh token surfaces later as a Cognito `NotAuthorizedException`,
    and a rejected id token as an HTTP 401 from the API.
    """
    if isinstance(err, PentairAuthenticationError):
        return True
    if isinstance(err, ClientError):
        error = (err.response or {}).get("Error") or {}
        return error.get("Code") == "NotAuthorizedException"
    if isinstance(err, HTTPError) and err.response is not None:
        return err.response.status_code == 401
    return False


def get_field_value(key: str, data: dict) -> Any:
    """Get field value."""
    name, value = get_api_field_name_and_value(key, data["fields"].get(key))
    if key not in data["fields"]:
        _LOGGER.warning('%s key "%s" is missing in fields data', name, key)
    return value.get("value", value) if isinstance(value, dict) else value


class _Missing:
    """Placeholder for a key that is absent on one side of a diff."""

    def __repr__(self) -> str:
        return "<missing>"


MISSING = _Missing()


def diff_data(old: Any, new: Any, path: str = "root") -> dict[str, tuple[Any, Any]]:
    """Return `{path: (old, new)}` for each value that differs between two payloads.

    Nested dicts are compared key by key, and a key present on only one side is
    reported as `MISSING` on the other. Other values, including lists, are
    compared as a whole.
    """
    if isinstance(old, dict) and isinstance(new, dict):
        changes: dict[str, tuple[Any, Any]] = {}
        for key in [*old, *(key for key in new if key not in old)]:
            changes |= diff_data(
                old.get(key, MISSING), new.get(key, MISSING), f"{path}[{key!r}]"
            )
        return changes
    return {} if old == new else {path: (old, new)}


def merge_field_values(
    data: Mapping[str, Any] | None, fields: Mapping[str, str]
) -> dict[str, Any] | None:
    """Return a copy of a device payload with written field values applied."""
    if not isinstance(data, Mapping) or not isinstance(data.get("data"), Mapping):
        return None
    device = dict(data["data"])
    raw_fields = device.get("fields")
    if not isinstance(raw_fields, Mapping):
        return None
    device_fields = dict(raw_fields)
    for key, value in fields.items():
        current = device_fields.get(key)
        if isinstance(current, Mapping):
            device_fields[key] = {**current, "value": value}
        else:
            device_fields[key] = value
    device["fields"] = device_fields
    return {**data, "data": device}
