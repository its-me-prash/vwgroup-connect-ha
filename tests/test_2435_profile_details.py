# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2435 / 2026-12-15 array dialect — residual per-profile detail sweep.

The named EU Data Act profile sensors each map one family: SoC limits
(test_2435_indexed_profile_soc), the MAX/REDUCED current mode
(test_2435_indexed_profile_current) and timers / preferred windows
(test_2435_indexed_timers). The 2026-12-15 export also ships a profile type,
per-profile options and a uuid under ``profile_state_report.profiles.[n].*``.
``eu_data_act_profiles`` sweeps up ONLY those remaining families as a read-only
diagnostic so the Vehicle Data Scout stops re-filing them, while leaving the
named families (and anything contested) exactly where their own mappers put
them — never touching the global target/current or the live profile list.
"""
from unittest.mock import MagicMock

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.sensor import SENSOR_DESCRIPTIONS, VagConnectSensor

P = "profile_state_report.profiles."


def test_sweeps_only_unnamed_families_and_leaves_named_ones_to_their_sensors() -> None:
    fields = {
        # un-named families -> swept by eu_data_act_profiles
        P + "[0].profile_type": "SINGLE",
        P + "[0].profile_options.auto_unlock_ac": "false",
        P + "[0].profile_options.use_private_current_enabled": "true",
        P + "[0].profile_uuid": "abc-123",
        P + "[1].profile_type": "CYCLIC",
        # named families -> owned by their own mappers, NOT by the sweep
        P + "[0].minimum_soc": "20",
        P + "[0].target_soc": "80",
        P + "[0].max_charge_current": "MAX_CHARGE_CURRENT_MAX",
        P + "[0].timers.[0].timer_id": "7",
        P + "[0].preferred_charging_times.[0].start_time": "21:00",
    }
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin="X"))
    by_index = {p["profile_index"]: p["fields"] for p in d.eu_data_act_profiles}
    assert sorted(by_index) == [0, 1]
    # The sweep carries ONLY the un-named families, verbatim.
    assert by_index[0] == {
        "profile_type": "SINGLE",
        "profile_options.auto_unlock_ac": "false",
        "profile_options.use_private_current_enabled": "true",
        "profile_uuid": "abc-123",
    }
    assert by_index[1] == {"profile_type": "CYCLIC"}
    # Named-family leaves never leak into the sweep...
    for leaf in (
        "minimum_soc",
        "target_soc",
        "max_charge_current",
        "timers.[0].timer_id",
        "preferred_charging_times.[0].start_time",
    ):
        assert leaf not in by_index[0]
    # ...they are consumed by their own mappers (so still not Scout-flagged).
    assert d.eu_data_act_profile_soc == [
        {"profile_index": 0, "min_battery_soc_pct": 20, "target_soc_pct": 80},
    ]
    assert d.eu_data_act_profile_current == [{"profile_index": 0, "mode": "MAX"}]
    assert d.eu_data_act_timer_slots  # the timer + window slot are mapped
    # Every leaf above is off the Scout's list (swept or named-consumed).
    for key in fields:
        assert key not in d.raw_unmapped_fields


def test_invalid_named_family_value_stays_discoverable_not_swept() -> None:
    # An undocumented current token is not in #2507's allow-list; the sweep must
    # NOT grab it either, so it stays in raw_unmapped for discovery.
    key = P + "[0].max_charge_current"
    d = map_dataset_to_vehicle_data(
        {key: "MAX_CHARGE_CURRENT_BOGUS"}, VehicleData(vin="X")
    )
    assert d.eu_data_act_profile_current == []
    assert d.eu_data_act_profiles == []
    assert key in d.raw_unmapped_fields


def test_contested_unnamed_leaf_stays_visible() -> None:
    key = P + "[0].profile_type"
    d = map_dataset_to_vehicle_data(
        {key: "SINGLE"}, VehicleData(vin="X"), contested={key: {"SINGLE", "CYCLIC"}},
    )
    # A genuine conflict is not swallowed: it stays visible for diagnosis.
    assert key in d.raw_unmapped_fields
    assert d.eu_data_act_profiles == []


def test_sweep_never_touches_global_or_live_channels() -> None:
    d = map_dataset_to_vehicle_data(
        {
            P + "[0].profile_type": "SINGLE",
            P + "[0].profile_uuid": "abc-123",
        },
        VehicleData(vin="X"),
    )
    # Observation only — a slot detail must not become a global setting or a
    # registered-profile entry.
    assert d.target_soc is None
    assert d.charging_profiles == []
    assert d.charging_profiles_count is None
    assert d.active_charging_profile_name is None
    assert d.eu_data_act_profiles == [
        {
            "profile_index": 0,
            "fields": {"profile_type": "SINGLE", "profile_uuid": "abc-123"},
        },
    ]


def test_sensor_count_and_attributes_use_same_list() -> None:
    d = map_dataset_to_vehicle_data(
        {
            P + "[0].profile_type": "SINGLE",
            P + "[1].profile_type": "CYCLIC",
        },
        VehicleData(vin="X"),
    )
    desc = next(x for x in SENSOR_DESCRIPTIONS if x.key == "eu_data_act_profiles")
    coord = MagicMock()
    coord.data = {"X": d.to_dict()}
    coord.vehicles = coord.data
    coord.is_read_only = MagicMock(return_value=False)
    coord.last_update_success = True
    s = VagConnectSensor(coord, "X", desc)
    assert s.native_value == 2
    assert s.extra_state_attributes["profiles"] == [
        {"profile_index": 0, "fields": {"profile_type": "SINGLE"}},
        {"profile_index": 1, "fields": {"profile_type": "CYCLIC"}},
    ]
    coord.data["X"]["eu_data_act_profiles"] = []
    assert s.native_value is None
    assert not (s.extra_state_attributes or {}).get("profiles")
