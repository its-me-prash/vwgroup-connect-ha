# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthetic EU Data Act indexed profile regression for #2435."""
from unittest.mock import MagicMock

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.sensor import SENSOR_DESCRIPTIONS, VagConnectSensor


def test_indexed_soc_stays_profile_specific() -> None:
    fields = {
        "settings.target_soc": "90",
        "profile_state_report.profiles.[2].target_soc": "80",
        "profile_state_report.profiles.[2].minimum_soc": "20",
        "profile_state_report.profiles.[0].target_soc": "60",
        "profile_state_report.profiles.[0].minimum_soc": "0",
        "profile_state_report.profiles.[1].target_soc": "65535",
        "profile_state_report.profiles.[3].target_soc": "101",
        "profile_state_report.profiles.[4].minimum_soc": "12.5",
        "profile_state_report.profiles.[2].future_setting": "1",
    }
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin="X"))
    assert d.target_soc == 90
    assert d.active_charging_profile_target_soc_pct is None
    assert d.charging_profiles_count is None
    assert d.eu_data_act_profile_soc == [
        {"profile_index": 0, "target_soc_pct": 60, "min_battery_soc_pct": 0},
        {"profile_index": 2, "target_soc_pct": 80, "min_battery_soc_pct": 20},
    ]
    assert "profile_state_report.profiles.[2].target_soc" not in d.raw_unmapped_fields
    # 5.13.0 (#2435): the residual eu_data_act_profiles sweep now consumes
    # un-named profile leaves like future_setting so the Scout stops re-filing
    # them. The SoC mapper above is unaffected — it still maps only minimum/
    # target SoC (see eu_data_act_profile_soc assertion above). An out-of-range
    # SoC leaf is a NAMED family the sweep leaves alone, so it stays discoverable.
    assert "profile_state_report.profiles.[2].future_setting" not in d.raw_unmapped_fields
    assert d.eu_data_act_profiles == [
        {"profile_index": 2, "fields": {"future_setting": "1"}},
    ]
    assert "profile_state_report.profiles.[3].target_soc" in d.raw_unmapped_fields


def test_realistic_flat_log_does_not_invent_global_target() -> None:
    fields = _walk_fields([
        {"dataFieldName": "profile_state_report.profiles.[0].target_soc", "value": "70"},
        {"dataFieldName": "profile_state_report.profiles.[1].minimum_soc", "value": "30"},
    ])
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin="X"))
    assert d.target_soc is None
    assert d.eu_data_act_profile_soc == [
        {"profile_index": 0, "target_soc_pct": 70},
        {"profile_index": 1, "min_battery_soc_pct": 30},
    ]


def test_preserve_existing_profile_list_and_count() -> None:
    existing = [{"id": 9, "target_soc_pct": 75}]
    d = VehicleData(vin="X", charging_profiles=existing, charging_profiles_count=1)
    map_dataset_to_vehicle_data({"profile_state_report.profiles.[0].target_soc": "80"}, d)
    assert d.charging_profiles == existing
    assert d.charging_profiles_count == 1
    assert d.eu_data_act_profile_soc == [{"profile_index": 0, "target_soc_pct": 80}]


def test_no_valid_profile_does_not_create_phantom_count() -> None:
    d = map_dataset_to_vehicle_data({
        "profile_state_report.profiles.[0].target_soc": "invalid",
        "profile_state_report.profiles.[1].minimum_soc": "-1",
        "profile_state_report.profiles.[2].target_soc": "0",
        "profile_state_report.profiles.[3].minimum_soc": "60",
    }, VehicleData(vin="X"))
    assert d.eu_data_act_profile_soc == []
    assert d.charging_profiles_count is None


def test_unresolved_conflict_is_not_mapped() -> None:
    key = "profile_state_report.profiles.[0].target_soc"
    d = map_dataset_to_vehicle_data(
        {key: "80"}, VehicleData(vin="X"), contested={key: {"80", "90"}},
    )
    assert d.eu_data_act_profile_soc == []
    assert key in d.raw_unmapped_fields


def test_sensor_count_and_attributes_use_same_list() -> None:
    d = map_dataset_to_vehicle_data({
        "profile_state_report.profiles.[0].target_soc": "80",
    }, VehicleData(vin="X"))
    desc = next(x for x in SENSOR_DESCRIPTIONS if x.key == "eu_data_act_profile_soc")
    coord = MagicMock()
    coord.data = {"X": d.to_dict()}
    coord.vehicles = coord.data
    coord.is_read_only = MagicMock(return_value=False)
    coord.last_update_success = True
    s = VagConnectSensor(coord, "X", desc)
    assert s.native_value == 1
    assert s.extra_state_attributes["profiles"] == [
        {"profile_index": 0, "target_soc_pct": 80},
    ]
    coord.data["X"]["eu_data_act_profile_soc"] = []
    assert s.native_value is None
    assert not (s.extra_state_attributes or {}).get("profiles")
