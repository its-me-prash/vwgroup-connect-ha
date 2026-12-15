# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthetic tests for indexed plug details (#2435)."""
from unittest.mock import MagicMock

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.sensor import SENSOR_DESCRIPTIONS, VagConnectSensor


def test_plug_details_preserve_flat_and_existing_connection_fields() -> None:
    fields = _walk_fields([
        {"dataFieldName": "plug_states.[0].plug_connection_state", "value": "PLUG_CONNECTION_STATE_CONNECTED"},
        {"dataFieldName": "plug_states.[0].lock_state", "value": "PLUG_LOCK_STATE_LOCKED"},
        {"dataFieldName": "plug_states.[0].flap_lock_state", "value": "FLAP_LOCK_STATE_UNLOCKED"},
        {"dataFieldName": "plug_states.[0].infrastructure_state", "value": "INFRASTRUCTURE_STATE_READY"},
        {"dataFieldName": "plug_states.[0].plug_position", "value": "PLUGPOSITION_REARRIGHT1"},
        {"dataFieldName": "plug_states.[4].flap_lock_state", "value": "FLAP_LOCK_STATE_ERROR"},
        {"dataFieldName": "plug_states.[4].infrastructure_state", "value": "INFRASTRUCTURE_STATE_ACTIVE"},
        {"dataFieldName": "plug_states.[4].plug_position", "value": "PLUGPOSITION_FRONT"},
    ])
    d = VehicleData(vin="X", charging_plug1_flap_lock_state="locked",
                    charging_plug1_infrastructure_state="unavailable", flap_lock_state="locked")
    d = map_dataset_to_vehicle_data(fields, d)
    assert d.plug_connected is True
    assert d.plug_lock_state == "PLUG_LOCK_STATE_LOCKED"
    assert d.charging_plug1_flap_lock_state == "locked"
    assert d.charging_plug1_infrastructure_state == "unavailable"
    assert d.flap_lock_state == "locked"
    assert d.charging_plug2_flap_lock_state is None
    assert d.eu_data_act_plug_details == [
        {"plug_index": 0, "flap_lock_state": "UNLOCKED", "infrastructure_state": "READY",
         "plug_position": "REARRIGHT1"},
        {"plug_index": 4, "flap_lock_state": "ERROR", "infrastructure_state": "ACTIVE",
         "plug_position": "FRONT"},
    ]
    assert not (set(fields) & set(d.raw_unmapped_fields))


def test_invalid_unknown_and_contested_details_do_not_create_ports() -> None:
    fields = {
        "plug_states.[0].flap_lock_state": "FLAP_LOCK_STATE_INVALID",
        "plug_states.[3].plug_position": "PLUGPOSITION_FUTURE",
        "plug_states.[3].infrastructure_state": "INFRASTRUCTURE_STATE_INVALID",
        "plug_states.[3].flap_lock_state": "FLAP_LOCK_STATE_LOCKED",
    }
    contested = {"plug_states.[3].flap_lock_state": {"FLAP_LOCK_STATE_LOCKED", "FLAP_LOCK_STATE_UNLOCKED"}}
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin="X"), contested=contested)
    assert d.eu_data_act_plug_details == []
    assert d.charging_plug1_flap_lock_state is None
    assert d.charging_plug2_flap_lock_state is None
    assert set(fields) <= d.raw_unmapped_fields.keys()


def test_legacy_spellings_are_supported_without_arbitrary_conflict_resolution() -> None:
    fields = {
        "plug_states.5.flap_lock_state": "FLAP_LOCK_STATE_LOCKED",
        "plug_states[5].flap_lock_state": "FLAP_LOCK_STATE_LOCKED",
        "plug_states.[6].flap_lock_state": "FLAP_LOCK_STATE_LOCKED",
        "plug_states.6.flap_lock_state": "FLAP_LOCK_STATE_UNLOCKED",
    }
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin="X"))
    assert d.eu_data_act_plug_details == [{"plug_index": 5, "flap_lock_state": "LOCKED"}]
    assert "plug_states.5.flap_lock_state" not in d.raw_unmapped_fields
    assert "plug_states[5].flap_lock_state" not in d.raw_unmapped_fields
    assert {"plug_states.[6].flap_lock_state", "plug_states.6.flap_lock_state"} <= d.raw_unmapped_fields.keys()


def test_sensor_count_matches_reported_slots_and_uses_unavailable() -> None:
    d = map_dataset_to_vehicle_data(
        {"plug_states.[2].infrastructure_state": "INFRASTRUCTURE_STATE_UNAVAILABLE"},
        VehicleData(vin="X"),
    )
    desc = next(x for x in SENSOR_DESCRIPTIONS if x.key == "eu_data_act_plug_details")
    coord = MagicMock()
    coord.data = {"X": d.to_dict()}
    coord.vehicles = coord.data
    coord.is_read_only = MagicMock(return_value=True)
    coord.last_update_success = True
    sensor = VagConnectSensor(coord, "X", desc)
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["plugs"] == [
        {"plug_index": 2, "infrastructure_state": "UNAVAILABLE"},
    ]
    coord.data["X"]["eu_data_act_plug_details"] = []
    assert sensor.native_value is None
    assert not (sensor.extra_state_attributes or {}).get("plugs")
