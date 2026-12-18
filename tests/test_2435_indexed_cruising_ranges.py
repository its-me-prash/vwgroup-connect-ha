# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthetic acceptance tests for indexed cruising ranges (#2435)."""
from unittest.mock import MagicMock

import pytest

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.sensor import (
    SENSOR_DESCRIPTIONS,
    VagConnectSensor,
    _DATA_PRESENT_REQUIRED,
)

PREFIX = "battery_state_report.cruising_ranges"
ELECTRIC = "ENGINE_TYPE_TYPE_IS_ELECTRIC"
DIESEL = "ENGINE_TYPE_PETROL_DIESEL"


def slot(index, value="42", engine=ELECTRIC, unit="RANGE_UNIT_KM", style=".[{}]"):
    base = PREFIX + style.format(index)
    return {
        base + ".range": value,
        base + ".engine_type": engine,
        base + ".unit": unit,
    }


def mapped(fields, **kwargs):
    return map_dataset_to_vehicle_data(fields, VehicleData(vin="X"), **kwargs)


def test_sparse_slots_sorted_and_no_global_overwrite():
    fields = {**slot(12, "0"), **slot(2, "125.5", DIESEL), **slot(0, "88")}
    d = VehicleData(vin="X", range_km=250, electric_range_km=160,
                    combustion_range_km=90, total_range_km=300)
    d = map_dataset_to_vehicle_data(fields, d)
    assert d.eu_data_act_cruising_ranges == [
        {"range_index": 0, "range_km": 88, "engine_type": ELECTRIC},
        {"range_index": 2, "range_km": 125.5, "engine_type": DIESEL},
        {"range_index": 12, "range_km": 0, "engine_type": ELECTRIC},
    ]
    assert (d.range_km, d.electric_range_km, d.combustion_range_km, d.total_range_km) == (250, 160, 90, 300)
    assert not (fields.keys() & d.raw_unmapped_fields.keys())


def test_walker_preserves_nonzero_slot_and_does_not_infer_headline():
    original = slot(4)
    fields = _walk_fields([{"dataFieldName": k, "value": v} for k, v in original.items()])
    d = mapped(fields)
    assert d.eu_data_act_cruising_ranges == [
        {"range_index": 4, "range_km": 42, "engine_type": ELECTRIC}
    ]
    assert d.range_km is None and d.electric_range_km is None
    assert not (original.keys() & d.raw_unmapped_fields.keys())


@pytest.mark.parametrize("value", ["-1", "-0.5", "65535", "-2147483648", "2147483647",
                                    "4294967295", "NaN", "inf", "unknown", ""])
def test_invalid_range_remains_discoverable(value):
    fields = slot(3, value)
    d = mapped(fields)
    assert d.eu_data_act_cruising_ranges == []
    assert fields.keys() <= d.raw_unmapped_fields.keys()


@pytest.mark.parametrize("engine,unit", [
    ("ENGINE_TYPE_UNAVAILABLE", "RANGE_UNIT_KM"),
    ("ENGINE_TYPE_FUTURE_ELECTRIC", "RANGE_UNIT_KM"),
    (ELECTRIC, "RANGE_UNIT_UNKNOWN"), (ELECTRIC, "RANGE_UNIT_MI"),
    (ELECTRIC, "NOT_KM"),
])
def test_unknown_engine_or_unit_not_guessed(engine, unit):
    fields = slot(3, engine=engine, unit=unit)
    d = mapped(fields)
    assert d.eu_data_act_cruising_ranges == []
    assert fields.keys() <= d.raw_unmapped_fields.keys()


def test_incomplete_and_conflicting_slots_are_not_combined():
    fields = slot(1)
    del fields[PREFIX + ".[1].unit"]
    fields.update(slot(2))
    fields.update(slot(2, value="43", style="[{}]"))
    fields.update(slot(3))
    key = PREFIX + ".[3].range"
    d = mapped(fields, contested={key: {"42", "99"}})
    assert d.eu_data_act_cruising_ranges == []
    assert fields.keys() <= d.raw_unmapped_fields.keys()


def test_matching_aliases_deduplicated_and_other_leaves_visible():
    fields = {**slot(8, style=".{}"), **slot(8, style="[{}]"), **slot(8)}
    extra = PREFIX + ".[8].future_field"
    fields[extra] = "unknown"
    d = mapped(fields)
    assert d.eu_data_act_cruising_ranges == [
        {"range_index": 8, "range_km": 42, "engine_type": ELECTRIC}
    ]
    assert set(d.raw_unmapped_fields) & set(fields) == {extra}


def test_sensor_count_attributes_gate_and_empty_refresh():
    d = mapped(slot(4))
    desc = next(x for x in SENSOR_DESCRIPTIONS if x.key == "eu_data_act_cruising_ranges")
    assert desc.key in _DATA_PRESENT_REQUIRED
    assert desc.entity_category.value == "diagnostic"
    coord = MagicMock()
    coord.data = {"X": d.to_dict()}
    coord.vehicles = coord.data
    coord.is_read_only = MagicMock(return_value=True)
    coord.last_update_success = True
    sensor = VagConnectSensor(coord, "X", desc)
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["ranges"] == d.eu_data_act_cruising_ranges
    coord.data["X"]["eu_data_act_cruising_ranges"] = []
    assert sensor.native_value is None
    assert not (sensor.extra_state_attributes or {}).get("ranges")
    map_dataset_to_vehicle_data({}, d)
    assert d.eu_data_act_cruising_ranges == []
