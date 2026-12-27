# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2840 — four more readings of the 12 V battery from DID 0x2AF7.

The "Low_voltage_battery" envelope also holds the internal resistance, the
reference value the car keeps beside it, a second aging figure (power) and the
taught-in capacity. On an ID.7 three of them sit one ``Structure`` level deeper
than the values read before.
"""
from __future__ import annotations

import base64
import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.vag_connect.cariad._channel_merge import merge_channels
from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _uds_envelope,
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.sensor import (
    _DATA_PRESENT_REQUIRED,
    SENSOR_DESCRIPTIONS,
    VagConnectSensor,
)

KEY_12V = "LL_GatewUDS_ReadDataByIdentMeasuValue_Low_voltage_battery_0x2AF7"
NEW_12V = (
    "battery_12v_resistance_mohm",
    "battery_12v_resistance_reference_mohm",
    "battery_12v_power_health_pct",
    "battery_12v_taught_capacity_ah",
)


def _nested(name: str, value: str, case: str = "Case_LINEAR") -> dict[str, Any]:
    """The ID.7 shape: the outer node has no value, the inner one has."""
    return {"ParamShortName": name, "Structure": [
        {"ParamShortName": case, "Structure": [
            {"ParamShortName": name, "Value": value}]}]}


def _env(*params: dict[str, Any], status: str = "Success") -> str:
    doc = {"DiagnosticData": [{
        "DiagNodeStatus": status, "Timestamp": "2026-12-01T08:00:00.000Z",
        "DataObjects": [{"Result": "Success", "Values": [
            {"ParamShortName": "Param_MatchRecorDataIdent", "Value": "2AF7"},
            {"ParamShortName": "Param_DataRecor", "Structure": list(params)},
        ]}],
    }]}
    return base64.b64encode(json.dumps(doc).encode()).decode()


def _flat(name: str, value: str) -> dict[str, Any]:
    return {"ParamShortName": name, "Value": value}


def _map_12v(*params: dict[str, Any], status: str = "Success",
             base: VehicleData | None = None) -> VehicleData:
    raw = _walk_fields({"eu_data_act": {KEY_12V: _env(*params, status=status)}})
    return map_dataset_to_vehicle_data(raw, base or VehicleData(vin="X"))


FULL = (
    _flat("Param_BatteVolta", "15.1"),
    _nested("Param_BatteInterResisActua", "5.4"),
    _nested("Param_BatteInterResisNorma", "5.0"),
    _flat("Param_BatteAgingCapac", "95"),
    _flat("Param_BatteAgingPower", "96"),
    _nested("Param_TeachInBatteCapac", "46"),
)


def test_the_nested_values_are_read() -> None:
    d = _map_12v(*FULL)
    assert d.battery_12v_resistance_mohm == pytest.approx(5.4)
    assert d.battery_12v_resistance_reference_mohm == pytest.approx(5.0)
    assert d.battery_12v_power_health_pct == 96
    assert d.battery_12v_taught_capacity_ah == pytest.approx(46)
    # the older figure stays what it was: health from the capacity
    assert d.battery_12v_health_pct == 95
    assert d.voltage_12v == pytest.approx(15.1)


def test_a_flat_layout_is_read_as_well() -> None:
    d = _map_12v(_flat("Param_BatteInterResisActua", "4.1"),
                 _flat("Param_TeachInBatteCapac", "68"))
    assert d.battery_12v_resistance_mohm == pytest.approx(4.1)
    assert d.battery_12v_taught_capacity_ah == pytest.approx(68)


@pytest.mark.parametrize(("param", "attr", "bad"), [
    ("Param_BatteInterResisActua", NEW_12V[0], ["0", "-1", "250", "invalid", ""]),
    ("Param_BatteInterResisNorma", NEW_12V[1], ["0", "-1", "250", "init", ""]),
    ("Param_BatteAgingPower", NEW_12V[2], ["-1", "255", "error"]),
    ("Param_TeachInBatteCapac", NEW_12V[3], ["0", "-5", "65535", "not taught"]),
])
def test_implausible_values_are_dropped(param: str, attr: str, bad: list[str]) -> None:
    for value in bad:
        assert getattr(_map_12v(_nested(param, value)), attr) is None, value


def test_a_refused_read_gives_nothing() -> None:
    d = _map_12v(*FULL, status="Failed")
    assert [getattr(d, a) for a in NEW_12V] == [None] * 4


def test_a_value_already_there_wins() -> None:
    d = _map_12v(*FULL, base=VehicleData(vin="X", battery_12v_resistance_mohm=3.3))
    assert d.battery_12v_resistance_mohm == pytest.approx(3.3)


def test_the_envelope_reader_needed_no_change() -> None:
    params, _ts = _uds_envelope(_env(*FULL))
    assert params["Param_BatteInterResisActua"] == "5.4"
    assert params["Param_TeachInBatteCapac"] == "46"


def test_the_sensors_exist_once_and_are_gated() -> None:
    found = {s.key: s for s in SENSOR_DESCRIPTIONS if s.key in NEW_12V}
    assert set(found) == set(NEW_12V)
    assert [s.key for s in SENSOR_DESCRIPTIONS if s.key in NEW_12V] == list(NEW_12V)
    for key, desc in found.items():
        assert desc.data_key == desc.translation_key == key
        assert hasattr(VehicleData(vin="X"), key)
        assert key in _DATA_PRESENT_REQUIRED  # no phantom entity on other cars


@pytest.mark.parametrize(("key", "value", "unit"), [
    (NEW_12V[0], 5.4, "mΩ"),
    (NEW_12V[1], 5.0, "mΩ"),
    (NEW_12V[2], 96, "%"),
    (NEW_12V[3], 46, "Ah"),
])
def test_the_entity_shows_the_value_and_starts_disabled(
    key: str, value: float, unit: str
) -> None:
    coord = MagicMock()
    coord.data = {"X": merge_channels([("eu_data_act", _map_12v(*FULL))]).to_dict()}
    coord.vehicles = coord.data
    coord.is_read_only = MagicMock(return_value=False)
    coord.last_update_success = True
    desc = next(s for s in SENSOR_DESCRIPTIONS if s.key == key)
    entity = VagConnectSensor(coord, "X", desc)
    assert entity.native_value == pytest.approx(value)
    assert entity.native_unit_of_measurement == unit
    assert entity.entity_registry_enabled_default is False
