# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthetic tests for indexed EU Data Act consumption_values (#2636).

Shapes grounded in the 2026-12-15 array-dialect diagnostics (consumption as a
decimal string, speed_threshold_index as a string integer that is the SEMANTIC
index, consumption_value_type as a top-level enum)."""
from unittest.mock import MagicMock

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.sensor import SENSOR_DESCRIPTIONS, VagConnectSensor


def test_consumption_values_keyed_on_threshold_not_array_position() -> None:
    # Array order deliberately does NOT match the semantic index order.
    fields = {
        "consumption_values.[0].speed_threshold_index": "6",
        "consumption_values.[0].consumption": "1.705",
        "consumption_values.[1].speed_threshold_index": "1",
        "consumption_values.[1].consumption": "1.245",
        "consumption_value_type": "CONSUMPTION_VALUE_TYPE_PSD",
    }
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin="X"))
    # Sorted by the reported speed_threshold_index, not the array slot.
    assert d.eu_data_act_consumption_values == [
        {"speed_threshold_index": 1, "consumption": 1.245},
        {"speed_threshold_index": 6, "consumption": 1.705},
    ]
    assert d.eu_data_act_consumption_value_type == "CONSUMPTION_VALUE_TYPE_PSD"
    # Every consumed field leaves the Scout's raw set.
    assert not (set(fields) & set(d.raw_unmapped_fields))


def test_consumption_values_skip_invalid_ambiguous_and_contested() -> None:
    fields = {
        # valid, kept
        "consumption_values.[0].consumption": "1.2",
        "consumption_values.[0].speed_threshold_index": "1",
        # missing speed_threshold_index -> dropped, stays discoverable
        "consumption_values.[1].consumption": "1.9",
        # two array slots claim the SAME semantic index 3 -> both dropped
        "consumption_values.[2].consumption": "1.5",
        "consumption_values.[2].speed_threshold_index": "3",
        "consumption_values.[3].consumption": "1.6",
        "consumption_values.[3].speed_threshold_index": "3",
        # contested consumption -> that slot never trusted
        "consumption_values.[4].consumption": "1.1",
        "consumption_values.[4].speed_threshold_index": "7",
    }
    contested = {"consumption_values.[4].consumption": {"1.1", "9.9"}}
    d = map_dataset_to_vehicle_data(
        fields, VehicleData(vin="X"), contested=contested
    )
    assert d.eu_data_act_consumption_values == [
        {"speed_threshold_index": 1, "consumption": 1.2}
    ]
    # the one accepted slot is consumed
    assert "consumption_values.[0].consumption" not in d.raw_unmapped_fields
    assert "consumption_values.[0].speed_threshold_index" not in d.raw_unmapped_fields
    # every rejected slot stays visible for discovery
    for leftover in (
        "consumption_values.[1].consumption",
        "consumption_values.[2].speed_threshold_index",
        "consumption_values.[3].speed_threshold_index",
        "consumption_values.[4].consumption",
    ):
        assert leftover in d.raw_unmapped_fields


def test_consumption_values_absent_leaves_field_empty_and_type_unset() -> None:
    d = map_dataset_to_vehicle_data({}, VehicleData(vin="X"))
    assert d.eu_data_act_consumption_values == []
    assert d.eu_data_act_consumption_value_type is None


def test_consumption_values_sensor_count_and_attributes() -> None:
    d = map_dataset_to_vehicle_data(
        {
            "consumption_values.[0].consumption": "1.245",
            "consumption_values.[0].speed_threshold_index": "1",
            "consumption_value_type": "CONSUMPTION_VALUE_TYPE_REAL",
        },
        VehicleData(vin="X"),
    )
    desc = next(
        x for x in SENSOR_DESCRIPTIONS if x.key == "eu_data_act_consumption_values"
    )
    coord = MagicMock()
    coord.data = {"X": d.to_dict()}
    coord.vehicles = coord.data
    coord.is_read_only = MagicMock(return_value=True)
    coord.last_update_success = True
    sensor = VagConnectSensor(coord, "X", desc)
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["values"] == [
        {"speed_threshold_index": 1, "consumption": 1.245}
    ]
    assert sensor.extra_state_attributes["value_type"] == "CONSUMPTION_VALUE_TYPE_REAL"
    # empty -> count sensor goes unavailable, no stale attributes
    coord.data["X"]["eu_data_act_consumption_values"] = []
    assert sensor.native_value is None
    assert not (sensor.extra_state_attributes or {}).get("values")
