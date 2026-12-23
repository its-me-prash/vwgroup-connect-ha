# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2826 (donjo3) — the companion (ADB) source connectivity sensor stuck on
"connected" / active while the phone was unreachable.

``_compute_channel_status`` books a channel "active" when it owns at least one
field of the merged reading (``field_sources``). On a companion entry the last
good phone reading is carried forward every poll, so those fields stay booked to
the companion channel even after the ADB Bridge add-on reports no phone
connected. The connectivity sensor then showed active with a ``last_active`` that
kept advancing, exactly when the phone was asleep.

Pinned here: when the add-on's /health (refreshed each poll into
``_companion_addon_status``) reports the phone is not connected, the companion
channel reads standby — ``active`` False, no fresh ``active_values``, and
``last_active`` is not refreshed. A connected add-on, and an entry whose health
has not been probed yet, are unaffected.
"""
from __future__ import annotations

from types import SimpleNamespace

from custom_components.vag_connect.const import CONF_STRATEGY, STRATEGY_COMPANION_ADB
from custom_components.vag_connect.coordinator import VagConnectCoordinator

VIN = "WVWZZZ000COMPANION"
TOKEN = "companion_adb"


def _companion_coord(addon_status: object) -> VagConnectCoordinator:
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord.entry = SimpleNamespace(
        options={}, data={CONF_STRATEGY: STRATEGY_COMPANION_ADB, "brand": "vw"}
    )
    coord._cariad_client = SimpleNamespace(
        _source_channel=TOKEN,
        _supplementary_authproxy=None,
        _supplementary_eu_portal=None,
        _supplementary_tibber=None,
        _supplementary_official=None,
    )
    coord._channel_last_active = {}
    if addon_status is not _UNSET:
        coord._companion_addon_status = addon_status
    return coord


_UNSET = object()
# 32 fields all carried forward under the companion channel, as donjo3 saw.
_DATA = {"field_sources": {f"field_{i}": TOKEN for i in range(32)}}


def test_no_phone_connected_reads_standby_not_active() -> None:
    coord = _companion_coord({"connected": False, "connection_phase": "waiting"})
    st = coord._compute_channel_status(VIN, _DATA)[TOKEN]
    assert st["active"] is False
    assert st["active_values"] == 0
    assert st["last_active"] is None  # not refreshed while the phone is asleep


def test_bridge_unreachable_reads_standby() -> None:
    coord = _companion_coord({"unreachable": True})
    st = coord._compute_channel_status(VIN, _DATA)[TOKEN]
    assert st["active"] is False
    assert st["active_values"] == 0


def test_phone_connected_still_reads_active() -> None:
    coord = _companion_coord({"connected": True})
    st = coord._compute_channel_status(VIN, _DATA)[TOKEN]
    assert st["active"] is True
    assert st["active_values"] == 32
    assert st["last_active"] is not None


def test_health_not_yet_probed_keeps_field_count_behaviour() -> None:
    # Conservative: before the first /health read we do not force standby, so a
    # genuinely live companion is never wrongly shown as disconnected on startup.
    coord = _companion_coord(_UNSET)
    st = coord._compute_channel_status(VIN, _DATA)[TOKEN]
    assert st["active"] is True
    assert st["active_values"] == 32
