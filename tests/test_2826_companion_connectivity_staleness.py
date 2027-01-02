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

from custom_components.vag_connect.binary_sensor import VagSourceConnectivitySensor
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


# ── the entity STATE, not just the coordinator (donjo3 re-confirmed on 5.17.0) ──
# #2831 made the active/last_active ATTRIBUTES reflect the phone link, but the
# binary_sensor's on/off STATE still read `armed`, which stays True while the
# add-on is configured — so the sensor kept showing "Connected" with the phone
# asleep. The companion channel now carries a `connected` verdict and the sensor
# reads it; cloud channels keep the armed semantics.

def _sensor(token: str, channel_status: dict) -> VagSourceConnectivitySensor:
    s = VagSourceConnectivitySensor.__new__(VagSourceConnectivitySensor)
    s._token = token
    s._vin = VIN
    s.coordinator = SimpleNamespace(data={VIN: {"channel_status": channel_status}})
    return s


def test_sensor_off_when_phone_disconnected() -> None:
    # armed True (add-on configured) but connected False → state must be OFF, not
    # the frozen "Connected" donjo3 kept seeing.
    s = _sensor(TOKEN, {TOKEN: {"armed": True, "active": False, "connected": False}})
    assert s.is_on is False


def test_sensor_on_when_phone_connected() -> None:
    s = _sensor(TOKEN, {TOKEN: {"armed": True, "active": True, "connected": True}})
    assert s.is_on is True


def test_sensor_cloud_channel_still_uses_armed() -> None:
    # a cloud channel has no `connected` key → armed semantics unchanged.
    s = _sensor("skoda", {"skoda": {"armed": True, "active": False}})
    assert s.is_on is True


def test_sensor_unknown_when_channel_gone() -> None:
    assert _sensor(TOKEN, {}).is_on is None


def test_coordinator_to_sensor_disconnected_reads_off() -> None:
    # End-to-end: the coordinator's channel_status feeds the sensor. A disconnected
    # add-on must surface as the entity being OFF, not just as standby attributes.
    coord = _companion_coord({"connected": False, "connection_phase": "waiting"})
    cs = coord._compute_channel_status(VIN, _DATA)
    assert cs[TOKEN]["connected"] is False
    assert _sensor(TOKEN, cs).is_on is False


def test_coordinator_to_sensor_connected_reads_on() -> None:
    coord = _companion_coord({"connected": True})
    cs = coord._compute_channel_status(VIN, _DATA)
    assert cs[TOKEN]["connected"] is True
    assert _sensor(TOKEN, cs).is_on is True


# ── the RETAINED-DATA path (donjo3 re-confirmed on 5.18.0) ──────────────────
# The sensor-state fix only bites when the success-path _compute_channel_status
# runs. A companion no-data poll (the phone dropped off the ADB bridge) keeps
# the last reading visible and `continue`s past that recompute, so channel_status
# froze on the last "connected" and the sensor only ever updated after a
# successful read — which never happens while the phone is gone, so it never
# showed Disconnected until a reload. _refresh_retained_companion_status folds
# the live /health verdict onto the retained data in the poll's retention
# branches.

_STALE_ON = {TOKEN: {"armed": True, "active": True, "connected": True}}


def test_retained_status_restamps_off_when_phone_gone() -> None:
    coord = _companion_coord({"connected": False, "connection_phase": "waiting"})
    retained = {"field_sources": dict(_DATA["field_sources"]), "channel_status": dict(_STALE_ON)}
    coord._refresh_retained_companion_status(VIN, retained)
    assert retained["channel_status"][TOKEN]["connected"] is False
    assert retained["channel_status"][TOKEN]["active"] is False
    assert _sensor(TOKEN, retained["channel_status"]).is_on is False


def test_retained_status_restamps_off_when_bridge_unreachable() -> None:
    coord = _companion_coord({"unreachable": True})
    retained = {"field_sources": dict(_DATA["field_sources"]), "channel_status": dict(_STALE_ON)}
    coord._refresh_retained_companion_status(VIN, retained)
    assert retained["channel_status"][TOKEN]["connected"] is False


def test_retained_status_keeps_on_when_phone_still_present() -> None:
    # A transient no-data read while the phone is still on the bridge must not
    # flip the sensor off.
    coord = _companion_coord({"connected": True})
    retained = {
        "field_sources": dict(_DATA["field_sources"]),
        "channel_status": {TOKEN: {"armed": True, "active": False, "connected": False}},
    }
    coord._refresh_retained_companion_status(VIN, retained)
    assert retained["channel_status"][TOKEN]["connected"] is True


def test_retained_status_is_noop_for_non_companion_entry() -> None:
    coord = _companion_coord({"connected": False})
    # A cloud (non-companion) entry: the re-stamp must not touch its channel map.
    coord.entry = SimpleNamespace(options={}, data={CONF_STRATEGY: "vw_eu", "brand": "vw"})
    keep = {"skoda": {"armed": True, "active": True}}
    retained = {"field_sources": {}, "channel_status": keep}
    coord._refresh_retained_companion_status(VIN, retained)
    assert retained["channel_status"] is keep  # untouched, same object
