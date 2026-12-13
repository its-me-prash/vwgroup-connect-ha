# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#968 companion pairing — add-on status sensor (task 3).

A per-entry diagnostic enum that shows the ADB Bridge add-on's /health phases,
refreshed on the existing poll cadence. It must stay visible while the car read
fails (an unpaired add-on answers /health but has no phone), so the user can
watch the pairing phase after submitting a code. Only the add-on's own phase
names appear — never an IP, serial, token or pairing code.
"""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.vag_connect.companion.transport import CompanionTransportError
from custom_components.vag_connect.coordinator import VagConnectCoordinator
from custom_components.vag_connect.sensor import (
    _ADDON_STATUS_OPTIONS,
    VagCompanionAddonStatusSensor,
    _companion_addon_status_value,
)

_CONNECTED = {
    "connected": True,
    "token_required": True,
    "adb_server_phase": "ready",
    "pairing_phase": "not_requested",
    "connection_phase": "connected",
    "selection_phase": "bound",
}


# ── the pure phase → status mapping ───────────────────────────────────────────

@pytest.mark.parametrize(
    ("health", "expected"),
    [
        (None, None),
        ("not a dict", None),
        ({"unreachable": True}, "unreachable"),
        (_CONNECTED, "connected"),
        # connected wins even if an old pairing phase lingers
        (dict(_CONNECTED, pairing_phase="paired"), "connected"),
        ({"connected": False, "pairing_phase": "waiting"}, "pairing"),
        ({"connected": False, "pairing_phase": "pairing"}, "pairing"),
        ({"connected": False, "pairing_phase": "ambiguous"}, "needs_address"),
        ({"connected": False, "pairing_phase": "paired_needs_manual_address"}, "needs_address"),
        ({"connected": False, "pairing_phase": "failed"}, "pairing_failed"),
        ({"connected": False, "pairing_phase": "expired"}, "pairing_failed"),
        ({"connected": False, "pairing_phase": "needs_fresh_request"}, "pairing_failed"),
        ({"connected": False, "pairing_phase": "timeout"}, "pairing_failed"),
        ({"connected": False, "pairing_phase": "not_requested", "adb_server_phase": "starting"}, "starting"),
        ({"connected": False, "connection_phase": "waiting_for_adb_server"}, "starting"),
        # #2407 review: the bridge's _connect() sets this after `adb connect`
        # succeeds but before the device is online (compatible mode, where
        # pairing runs) — a bring-up state, not the resting "waiting_for_phone".
        ({"connected": False, "connection_phase": "awaiting_device"}, "starting"),
        ({"connected": False, "adb_server_phase": "failed"}, "adb_error"),
        ({"connected": False, "adb_server_phase": "timeout"}, "adb_error"),
        # add-on up, answered, nothing pairing, no phone → the resting state
        ({"connected": False, "pairing_phase": "not_requested", "adb_server_phase": "ready"}, "waiting_for_phone"),
        ({"connected": False}, "waiting_for_phone"),
    ],
)
def test_status_mapping(health: Any, expected: str | None) -> None:
    assert _companion_addon_status_value(health) == expected


def test_every_mapped_value_is_a_declared_option() -> None:
    # Any value the mapper can return must be in the sensor's enum options, or
    # HA logs an "state not in options" error at runtime.
    for health in (
        None, {"unreachable": True}, _CONNECTED,
        {"connected": False, "pairing_phase": "waiting"},
        {"connected": False, "pairing_phase": "ambiguous"},
        {"connected": False, "pairing_phase": "failed"},
        {"connected": False, "adb_server_phase": "starting"},
        {"connected": False, "adb_server_phase": "failed"},
        {"connected": False},
    ):
        value = _companion_addon_status_value(health)
        assert value is None or value in _ADDON_STATUS_OPTIONS


# ── the coordinator refresh (runs on the poll, survives a failed read) ────────

class _FakeTransport:
    def __init__(self, result: Any = None, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc

    async def health(self) -> dict[str, Any]:
        if self._exc is not None:
            raise self._exc
        return self._result


def _bare_coordinator(client: Any) -> VagConnectCoordinator:
    coord = object.__new__(VagConnectCoordinator)
    coord._cariad_client = client
    return coord


def test_refresh_stores_health_on_success() -> None:
    coord = _bare_coordinator(MagicMock(_transport=_FakeTransport(result=_CONNECTED)))
    asyncio.run(coord._refresh_companion_addon_status())
    assert coord.companion_addon_status == _CONNECTED


def test_refresh_stores_unreachable_on_error() -> None:
    coord = _bare_coordinator(
        MagicMock(_transport=_FakeTransport(exc=CompanionTransportError("add-on down")))
    )
    asyncio.run(coord._refresh_companion_addon_status())
    assert coord.companion_addon_status == {"unreachable": True}


def test_refresh_is_a_noop_without_an_addon_transport() -> None:
    # A direct/relay transport has no health() — nothing to report, no crash.
    class _Plain:
        pass

    coord = _bare_coordinator(MagicMock(_transport=_Plain()))
    asyncio.run(coord._refresh_companion_addon_status())
    assert coord.companion_addon_status is None


def test_refresh_is_a_noop_without_a_client() -> None:
    coord = _bare_coordinator(None)
    asyncio.run(coord._refresh_companion_addon_status())
    assert coord.companion_addon_status is None


# ── the sensor entity ─────────────────────────────────────────────────────────

def _sensor(status: Any) -> VagCompanionAddonStatusSensor:
    coord = MagicMock()
    coord.entry.data = {}
    coord.companion_addon_status = status
    return VagCompanionAddonStatusSensor(coord, "WVWZZZ")


def test_sensor_native_value_maps_from_coordinator() -> None:
    assert _sensor({"connected": False, "pairing_phase": "waiting"}).native_value == "pairing"
    assert _sensor(_CONNECTED).native_value == "connected"
    assert _sensor(None).native_value is None


def test_sensor_stays_available_during_pairing() -> None:
    # The whole point: the car read fails while pairing, but this sensor must
    # stay visible to show the phase.
    assert _sensor({"connected": False, "pairing_phase": "waiting"}).available is True


def test_sensor_attributes_expose_raw_phases_but_no_secrets() -> None:
    attrs = _sensor(_CONNECTED)._platform_attributes()
    assert attrs == {
        "connected": True,
        "pairing_phase": "not_requested",
        "connection_phase": "connected",
        "adb_server_phase": "ready",
        "selection_phase": "bound",
        "token_required": True,
    }
    # health() never emits an IP/serial/token, so there is nothing sensitive to
    # surface — the attribute set is a fixed allowlist of phase names only.
    assert set(attrs) <= {
        "connected", "pairing_phase", "connection_phase",
        "adb_server_phase", "selection_phase", "token_required",
    }


def test_sensor_attributes_none_when_unreachable_or_unknown() -> None:
    assert _sensor({"unreachable": True})._platform_attributes() is None
    assert _sensor(None)._platform_attributes() is None
