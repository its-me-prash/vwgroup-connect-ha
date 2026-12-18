# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The 2026-12-15 continuous export switched to array-shaped datasets.

Observed live on an ID.3 (WCAR): ``doors.[n]``, ``windows.[n]``,
``plug_states.[0]``, ``service_maintenances.[n]``,
``battery_state_report.cruising_ranges.[0]``,
``aggregated_driver_notifications.[n]``, plus the read-only
``setup_speed_limits`` / ``setup_speed_thresholds`` / ``timers`` fields. The
old flat names are absent from that export, so the mapper has to understand the
new shape. Missing ``open`` leaves stay unknown, never ``False``.

Synthetic fields only — no VIN, user id, cookies or real telemetry.
"""
from __future__ import annotations

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData

VIN = "WVWZZZTESTVHN0001"


def _fields() -> dict[str, str]:
    fields = {
        "open": "true",
        # Four doors; index 1 deliberately has no ``open``.
        "doors.[0].open": "true",
        "doors.[0].locked": "true",
        "doors.[0].safe": "true",
        "doors.[0].state": "VALID",
        "doors.[1].locked": "true",
        "doors.[1].position": "FIRST_ROW_RIGHT",
        "doors.[1].safe": "true",
        "doors.[1].state": "VALID",
        "doors.[2].open": "true",
        "doors.[2].locked": "true",
        "doors.[2].position": "SECOND_ROW_LEFT",
        "doors.[2].safe": "true",
        "doors.[2].state": "VALID",
        "doors.[3].open": "true",
        "doors.[3].locked": "true",
        "doors.[3].position": "SECOND_ROW_RIGHT",
        "doors.[3].safe": "true",
        "doors.[3].state": "VALID",
        # Four windows; index 1/3 deliberately have no ``open``.
        "windows.[0].open": "true",
        "windows.[0].state": "VALID",
        "windows.[1].position": "FIRST_ROW_RIGHT",
        "windows.[1].state": "VALID",
        "windows.[2].open": "true",
        "windows.[2].position": "SECOND_ROW_LEFT",
        "windows.[2].state": "VALID",
        "windows.[3].position": "SECOND_ROW_RIGHT",
        "windows.[3].state": "VALID",
        # Charging plug.
        "plug_states.[0].plug_connection_state": "PLUG_CONNECTION_STATE_DISCONNECTED",
        "plug_states.[0].lock_state": "PLUG_LOCK_STATE_UNLOCKED",
        "plug_states.[0].flap_lock_state": "FLAP_LOCK_STATE_LOCKED",
        "plug_states.[0].infrastructure_state": "INFRASTRUCTURE_STATE_UNAVAILABLE",
        "plug_states.[0].plug_position": "PLUGPOSITION_REARRIGHT1",
        # Service intervals: the two items are filled unevenly.
        "service_maintenances.[0].due_in_time.current_value": "324",
        "service_maintenances.[1].service_type": "SERVICE_TYPE_OIL",
        # Range fallback.
        "battery_state_report.cruising_ranges.[0].range": "149",
        "battery_state_report.cruising_ranges.[0].engine_type": (
            "ENGINE_TYPE_TYPE_IS_ELECTRIC"
        ),
        "battery_state_report.cruising_ranges.[0].unit": "RANGE_UNIT_KM",
        # Notifications: count only, no subject/severity in the data.
        "aggregated_driver_notifications.[0].notification_id": "42819",
        "aggregated_driver_notifications.[0].timestamp": "2026-12-02T06:44:00Z",
        "aggregated_driver_notifications.[0].is_history_notification": "true",
        "aggregated_driver_notifications.[1].notification_id": "43082",
        "aggregated_driver_notifications.[1].timestamp": "2026-11-20T18:36:06Z",
        "aggregated_driver_notifications.[1].is_history_notification": "true",
        # Read-only datasets without a target yet.
        "setup_speed_thresholds.[0].speed_threshold_index": "1",
        "setup_speed_thresholds.[0].speed_threshold.physical_value": "14",
        "setup_speed_thresholds.[0].speed_threshold.value_type": (
            "VALUE_TYPE_PHYSICAL"
        ),
        "setup_speed_limits.[0].driving_mode_type": "DRIVING_MODE_TYPE_CURRENT_MODE",
        "setup_speed_limits.[0].speed_limit.physical_value": "250",
        "setup_speed_limits.[0].speed_limit.value_type": "VALUE_TYPE_PHYSICAL",
        "timers.[0].timer_id": "1",
        "timers.[0].activation_state": "false",
    }
    return fields


def test_2026_12_array_dialect_maps_existing_fields() -> None:
    data = map_dataset_to_vehicle_data(_fields(), VehicleData(vin=VIN))

    # #2554 — every door/window here reports ``open=true`` and NONE reports an
    # explicit ``false``. On MEB cars that is the stuck-``true`` signal, not an
    # open car; without a ``false`` sibling to corroborate it, the open state is
    # left unknown rather than reported open. The locks are a separate, explicit
    # signal and still resolve. (Corroborated mapping is covered in
    # test_2554_stuck_open_needs_corroboration.py.)
    assert data.doors_open is None
    assert data.doors_individual == {}
    assert data.doors_locked is True

    assert data.windows_open is None
    assert data.windows_individual == {}

    assert data.plug_connected is False
    assert data.plug_lock_state == "PLUG_LOCK_STATE_UNLOCKED"
    assert data.plug_state == "PLUG_CONNECTION_STATE_DISCONNECTED"

    assert data.service_due_in_days == 324
    assert data.electric_range_km == 149
    assert data.range_km == 149
    assert data.notifications_count == 2


def test_2026_12_array_dialect_never_overwrites_existing() -> None:
    """Fill-if-empty: an existing value (old dialect) always wins.

    The regression this guards: a user whose car still ships the old flat
    dialect, or whose value arrived through the UUID walker, must keep the
    exact value and its recorded freshness. If the array fallback overwrote
    it, the Home Assistant entity would jump to a different reading on the
    same ``unique_id`` — breaking the long-term-statistics series (e.g. the
    range history) and any automation that watches these states. The array
    export here carries DIFFERENT values; none may land.
    """
    data = VehicleData(vin=VIN)
    # Values as if the primary walker (old dialect / UUID) already set them.
    data.range_km = 200
    data.electric_range_km = 210
    data.doors_open = False
    data.doors_locked = False
    data.doors_individual = {"frontLeft": False}
    data.windows_open = False
    data.windows_individual = {"frontLeft": True}
    data.plug_connected = True
    data.plug_state = "PLUG_CONNECTION_STATE_CONNECTED"
    data.plug_lock_state = "PLUG_LOCK_STATE_LOCKED"
    data.service_due_in_days = 10
    data.notifications_count = 0
    # #2072 range_km reconcile stamp, as _set_freshness would have recorded it.
    data.field_captured_ts["range_km"] = "2026-12-10T08:00:00Z"
    data.field_captured_inherited["range_km"] = False

    # The array export (_fields) would set range_km=149, doors_open=True, etc.
    # on an empty object. On this pre-filled one, nothing may change.
    map_dataset_to_vehicle_data(_fields(), data)

    assert data.range_km == 200  # not 149 — the series keeps counting
    assert data.electric_range_km == 210
    assert data.doors_open is False
    assert data.doors_locked is False
    assert data.doors_individual["frontLeft"] is False  # not flipped to True
    assert data.windows_open is False
    assert data.windows_individual["frontLeft"] is True
    assert data.plug_connected is True
    assert data.plug_state == "PLUG_CONNECTION_STATE_CONNECTED"
    assert data.plug_lock_state == "PLUG_LOCK_STATE_LOCKED"
    assert data.service_due_in_days == 10
    assert data.notifications_count == 0
    # The freshness/reconcile stamp the array fallback never touches survives.
    assert data.field_captured_ts["range_km"] == "2026-12-10T08:00:00Z"
    assert data.field_captured_inherited["range_km"] is False


def test_2026_12_array_dialect_is_fully_consumed() -> None:
    """Every new leaf is consumed, so the Scout has nothing left to report."""
    data = map_dataset_to_vehicle_data(_fields(), VehicleData(vin=VIN))

    prefixes = (
        "doors.[",
        "windows.[",
        "plug_states.[",
        "service_maintenances.[",
        "battery_state_report.cruising_ranges.[",
        "aggregated_driver_notifications.[",
        "setup_speed_thresholds.[",
        "setup_speed_limits.[",
        "timers.[",
    )
    leftovers = [
        key
        for key in getattr(data, "raw_unmapped_fields", {})
        if any(key == prefix or key.startswith(prefix) for prefix in prefixes)
    ]
    assert leftovers == []
    # Top-level ``open`` is ambiguous and stays visible to the Scout by policy.
    assert "open" in getattr(data, "raw_unmapped_fields", {})
