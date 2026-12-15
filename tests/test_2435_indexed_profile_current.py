# SPDX-License-Identifier: AGPL-3.0-or-later
"""Indexed current is a per-profile mode, never an amperage or global limit."""
from unittest.mock import MagicMock

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.sensor import SENSOR_DESCRIPTIONS, VagConnectSensor

P = "profile_state_report.profiles."


def test_profile_current_preserves_global_and_profile_soc() -> None:
    fields = _walk_fields([
        {"dataFieldName": "settings.max_charge_current_ac", "value": "MAX_CHARGE_CURRENT_MAX"},
        {"dataFieldName": P + "[2].max_charge_current", "value": "MAX_CHARGE_CURRENT_REDUCED"},
        {"dataFieldName": P + "[0].max_charge_current", "value": "MAX_CHARGE_CURRENT_MAX"},
        {"dataFieldName": P + "[0].target_soc", "value": "80"},
    ])
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin="X"))
    assert d.max_charge_current_ac == "MAX"
    assert d.eu_data_act_profile_soc == [{"profile_index": 0, "target_soc_pct": 80}]
    assert d.eu_data_act_profile_current == [
        {"profile_index": 0, "mode": "MAX"},
        {"profile_index": 2, "mode": "REDUCED"},
    ]
    assert P + "[2].max_charge_current" not in d.raw_unmapped_fields


def test_bad_unknown_and_contested_current_stay_unmapped() -> None:
    contested = P + "[3].max_charge_current"
    fields = {
        P + "[0].max_charge_current": "MAX_CHARGE_CURRENT_INVALID",
        P + "[1].max_charge_current": "16",
        P + "[2].max_charge_current": "MAX_CHARGE_CURRENT_FUTURE",
        contested: "MAX_CHARGE_CURRENT_MAX",
    }
    d = map_dataset_to_vehicle_data(
        fields, VehicleData(vin="X"),
        contested={contested: {"MAX_CHARGE_CURRENT_MAX", "MAX_CHARGE_CURRENT_REDUCED"}},
    )
    assert d.eu_data_act_profile_current == []
    assert d.max_charge_current_ac is None
    assert set(fields) <= d.raw_unmapped_fields.keys()


def test_current_only_sensor_count_and_attributes() -> None:
    d = map_dataset_to_vehicle_data({
        P + "[4].max_charge_current": "MAX_CHARGE_CURRENT_REDUCED",
    }, VehicleData(vin="X"))
    desc = next(x for x in SENSOR_DESCRIPTIONS if x.key == "eu_data_act_profile_current")
    coord = MagicMock()
    coord.data = {"X": d.to_dict()}
    coord.vehicles = coord.data
    coord.is_read_only = MagicMock(return_value=True)
    coord.last_update_success = True
    s = VagConnectSensor(coord, "X", desc)
    assert s.native_value == 1
    assert s.extra_state_attributes["profiles"] == [{"profile_index": 4, "mode": "REDUCED"}]
    coord.data["X"]["eu_data_act_profile_current"] = []
    assert s.native_value is None
    assert not (s.extra_state_attributes or {}).get("profiles")
