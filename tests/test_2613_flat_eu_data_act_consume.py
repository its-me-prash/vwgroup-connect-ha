# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2613 — flat ``eu_data_act.*`` leaves on 5.13.x.

Family 1 (cyclic trip computer + terminal/ignition status + parking start) is
mapped, so its values become visible and leave the Vehicle Data Scout. Family 3
(driver identity/presence) is consumed as metadata. Family 2 (position) is now
surfaced as the device_tracker pin (#2742/#2706) and consumed from the Scout; the
#2661 redaction rides on diagnostics._scrub's _GPS_KEYS key-name rule over the
mapped latitude/longitude. A genuinely new leaf must never be over-suppressed.
"""
from __future__ import annotations

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData

_K = "11111111-1111-1111-1111-111111111111"


def _point(name: str, value: str, key: str = _K) -> dict:
    return {"dataFieldName": name, "value": value, "key": key}


def _parse(*points: dict) -> VehicleData:
    payload = {"data": list(points)}
    ft: dict = {}
    fs: dict = {}
    c: dict = {}
    fu: dict = {}
    fields = _walk_fields(payload, ft, fs, c, fu)
    return map_dataset_to_vehicle_data(fields, VehicleData(vin="X"), ft, fs, c, fu)


def _ru(d: VehicleData) -> dict:
    return d.raw_unmapped_fields or {}


def test_family1_cyclic_trip_maps_and_leaves_scout() -> None:
    d = _parse(
        _point("cycle_data_average_speed", "47"),
        _point("cycle_data_average_fuel_consumption", "60"),  # /10 -> 6.0
        _point("cycle_data_average_electr_engine_consumption", "180"),  # /10 -> 18.0
        _point("cycle_data_average_recuperation", "25"),  # /10 -> 2.5
        _point("cycle_data_range_gain_distance", "120"),  # *0.1 -> 12.0
        _point("cycle_data_zero_emission_distance", "50"),  # *0.1 -> 5.0
        _point("cycle_data_start_mileage", "54210"),
        _point("cycle_data_travel_time", "38"),
    )
    assert d.cyclic_trip_avg_speed_kmh == 47
    assert abs(d.cyclic_trip_avg_fuel_consumption_l_100km - 6.0) < 1e-6
    assert abs(d.cyclic_trip_avg_electric_consumption_kwh_100km - 18.0) < 1e-6
    assert abs(d.cyclic_trip_avg_recuperation_kwh_100km - 2.5) < 1e-6
    assert abs(d.cyclic_trip_range_gain_km - 12.0) < 1e-6
    assert abs(d.cyclic_trip_zero_emission_km - 5.0) < 1e-6
    assert d.cyclic_trip_start_mileage_km == 54210
    assert d.cyclic_trip_duration_min == 38
    ru = _ru(d)
    for leaf in (
        "cycle_data_average_speed",
        "cycle_data_average_fuel_consumption",
        "cycle_data_average_electr_engine_consumption",
        "cycle_data_average_recuperation",
        "cycle_data_range_gain_distance",
        "cycle_data_zero_emission_distance",
        "cycle_data_start_mileage",
        "cycle_data_travel_time",
    ):
        assert leaf not in ru, f"{leaf} must be consumed, not re-filed to the Scout"


def test_short_term_avg_speed_fills_last_trip() -> None:
    # The repo already treats short_term_data as the last trip (mileage/time).
    d = _parse(_point("short_term_data_average_speed", "33"))
    assert d.last_trip_avg_speed_kmh == 33
    assert "short_term_data_average_speed" not in _ru(d)


def test_terminals_map_and_parking_consumed() -> None:
    d = _parse(
        _point("clampstate", "clamp_S_off"),
        _point("clamp_15.state", "on"),
        _point("clamp_s.state", "off"),
        _point("parking_time", "2026-12-15T06:31:36Z"),
    )
    assert d.terminal_state == "clamp_S_off"
    assert d.terminal_15_state == "on"
    assert d.terminal_s_state == "off"
    ru = _ru(d)
    # terminals mapped, parking_time consumed (uncertain semantics) — all leave.
    for leaf in ("clampstate", "clamp_15.state", "clamp_s.state", "parking_time"):
        assert leaf not in ru


def test_2706_current_speed_maps_and_flat_position_is_consumed() -> None:
    # #2706 (@Ozoneor, VW e-up!): the flat export spells instantaneous speed
    # ``current_speed`` and ships position as separate lat/long/altitude/
    # direction/precision leaves, plus second-row climate-zone flags.
    d = _parse(
        _point("current_speed", "0"),
        _point("latitude", "52.5"),
        _point("longitude", "13.4"),
        _point("altitude", "134"),
        _point("direction", "176"),
        _point("precision", "6"),
        _point("setting_zone_enabled_rear_left_second_", "true"),
        _point("setting_zone_enabled_rear_right_second", "false"),
    )
    # current_speed is the same datum as speed -> km/h
    assert d.current_speed_kmh == 0.0
    # flat position + second-row zone flags are consumed (gone from the Scout)
    ru = _ru(d)
    for leaf in (
        "latitude", "longitude", "altitude", "direction", "precision",
        "setting_zone_enabled_rear_left_second_",
        "setting_zone_enabled_rear_right_second",
    ):
        assert leaf not in ru, leaf
        assert f"eu_data_act.{leaf}" not in ru, leaf
    # #2742/#2706: the flat position is now surfaced as the device_tracker pin
    # (fill-if-empty; redacted in diagnostics by the _GPS_KEYS key-name rule).
    assert d.latitude == 52.5
    assert d.longitude == 13.4
    assert d.heading == 176


def test_family3_identity_and_held_leaves_consumed() -> None:
    d = _parse(
        _point("drivers_presence", "true"),
        _point("number_offline_users", "2"),
        _point("phone_number_list_hash", "abc123"),
        _point("profile_state_report.active_profile", "0"),
        _point("actuation", "7"),
        _point("clamp_s.is_set", "true"),
    )
    ru = _ru(d)
    for leaf in (
        "drivers_presence",
        "number_offline_users",
        "phone_number_list_hash",
        "profile_state_report.active_profile",
        "actuation",
        "clamp_s.is_set",
    ):
        assert leaf not in ru


def test_vehicle_user_lists_indexed_consumed() -> None:
    d = _parse(
        _point("vehicle_user_lists.[0].profile_hash", "h0"),
        _point("vehicle_user_lists.[1].profile_hash", "h1"),
    )
    ru = _ru(d)
    leaked = [k for k in ru if k.replace("eu_data_act.", "").startswith("vehicle_user_lists")]
    assert not leaked, f"indexed identity leaves must be consumed, leaked: {leaked}"


def test_new_leaf_still_surfaces() -> None:
    # No over-suppression: a genuinely new flat leaf must still reach the Scout.
    d = _parse(_point("totally_new_portal_leaf_xyz", "42"))
    assert any("totally_new_portal_leaf_xyz" in k for k in _ru(d))


def test_structured_position_is_consumed_and_redacted_via_the_pin() -> None:
    # #2742: the structured position is now consumed — it feeds the device_tracker
    # pin when a validity signal is present, and is read-and-discarded otherwise —
    # so it no longer floods the Scout. #2661 redaction is unchanged: it rides on
    # diagnostics._scrub's _GPS_KEYS key-name rule over the mapped latitude/
    # longitude (tests/test_2661_coordinate_redaction_complete.py), not on leaving
    # the raw leaf in discovery.
    d = _parse(
        _point("location.latitude.value", "47.1"),
        _point("location.longitude.value", "8.1"),
    )
    # No validity flag or VALID state -> not trusted, so no pin is placed...
    assert d.latitude is None
    assert d.longitude is None
    # ...and the leaf is consumed, not left in discovery for the Scout.
    assert not any("location.latitude" in k for k in _ru(d))
