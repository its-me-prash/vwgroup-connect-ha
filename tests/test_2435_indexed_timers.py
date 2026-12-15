# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthetic read-only indexed timer observations for #2435."""
from unittest.mock import MagicMock

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.sensor import SENSOR_DESCRIPTIONS, VagConnectSensor

P = "profile_state_report.profiles."


def test_reported_timer_slots_keep_scopes_and_indices_separate() -> None:
    fields = _walk_fields([
        {"dataFieldName": "timers.[0].timer_id", "value": "1"},
        {"dataFieldName": "timers.[0].activation_state", "value": "false"},
        {"dataFieldName": P + "[2].timers.[3].timer_id", "value": "12"},
        {"dataFieldName": P + "[2].timers.[3].activation_state", "value": "true"},
        {"dataFieldName": P + "[2].timers.[3].charge_option", "value": "false"},
        {"dataFieldName": P + "[2].timers.[3].clima_option", "value": "true"},
        {"dataFieldName": P + "[2].preferred_charging_times.[3].id", "value": "10"},
        {"dataFieldName": P + "[2].preferred_charging_times.[3].start_time", "value": "22:30"},
        {"dataFieldName": P + "[2].preferred_charging_times.[3].end_time", "value": "24:00"},
        {"dataFieldName": P + "[2].preferred_charging_times.[3].is_activated", "value": "false"},
    ])
    d = VehicleData(vin="X", departure_timer_1_enabled=True,
                    departure_timer_1_time="07:00", charging_profiles_count=4)
    d = map_dataset_to_vehicle_data(fields, d)
    assert d.departure_timer_1_enabled is True
    assert d.departure_timer_1_time == "07:00"
    assert d.charging_profiles_count == 4
    assert d.eu_data_act_timer_slots == [
        {"kind": "vehicle_timer", "index": 0, "timer_id": 1, "activation_state": False},
        {"kind": "profile_timer", "profile_index": 2, "index": 3, "timer_id": 12,
         "activation_state": True, "charge_option": False, "clima_option": True},
        {"kind": "preferred_charging_time", "profile_index": 2, "index": 3, "id": 10,
         "start_time": "22:30", "end_time": "24:00", "is_activated": False},
    ]
    assert not (set(fields) & set(d.raw_unmapped_fields))


def test_invalid_and_contested_profile_leaves_remain_unmapped() -> None:
    prefix = P + "[0].timers.[0]."
    window = P + "[0].preferred_charging_times.[1]."
    fields = {prefix + "timer_id": "65535", prefix + "activation_state": "unknown",
              prefix + "charge_option": "true", prefix + "clima_option": "false",
              window + "start_time": "24:01", window + "end_time": "bad",
              window + "is_activated": "false"}
    d = map_dataset_to_vehicle_data(
        fields, VehicleData(vin="X"),
        contested={prefix + "charge_option": {"true", "false"}},
    )
    assert d.eu_data_act_timer_slots == [
        {"kind": "profile_timer", "profile_index": 0, "index": 0, "clima_option": False},
        {"kind": "preferred_charging_time", "profile_index": 0, "index": 1,
         "is_activated": False},
    ]
    assert {prefix + "timer_id", prefix + "activation_state", prefix + "charge_option",
            window + "start_time", window + "end_time"} <= d.raw_unmapped_fields.keys()


def test_sensor_counts_only_reported_slots_and_does_not_invent_departure() -> None:
    d = map_dataset_to_vehicle_data({"timers.[1].activation_state": "false"}, VehicleData(vin="X"))
    assert d.departure_timer_2_time is None
    desc = next(x for x in SENSOR_DESCRIPTIONS if x.key == "eu_data_act_timer_slots")
    coord = MagicMock()
    coord.data = {"X": d.to_dict()}
    coord.vehicles = coord.data
    coord.is_read_only = MagicMock(return_value=True)
    coord.last_update_success = True
    sensor = VagConnectSensor(coord, "X", desc)
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["slots"] == [
        {"kind": "vehicle_timer", "index": 1, "activation_state": False},
    ]
    coord.data["X"]["eu_data_act_timer_slots"] = []
    assert sensor.native_value is None
    assert not (sensor.extra_state_attributes or {}).get("slots")
