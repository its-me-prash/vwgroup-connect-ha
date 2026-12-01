# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2174 — the portal's plain true/false parking light booleans are not read.

An Audi Q4 sends ``parking_light_left`` / ``parking_light_right`` as ``true``
while the lights are off (reporter awood-ops checked the raw delivery and the
car). Decision of the maintainer, 2026-12-01: where the light would come ONLY
from those booleans, the three fields stay unknown. The enum, the plural int
enum and the export dialect's ON / OFF values still fill them.
"""
from __future__ import annotations

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData


def _map(fields: dict) -> VehicleData:
    return map_dataset_to_vehicle_data(dict(fields), VehicleData(vin="X"))


def test_plain_true_booleans_leave_everything_unknown() -> None:
    d = _map({"parking_light_left": "true", "parking_light_right": "true"})
    assert d.parking_light is None
    assert d.parking_light_left is None
    assert d.parking_light_right is None
    assert "parking_light" not in d.field_source_leaf
    assert "parking_light_left" not in d.field_source_leaf
    assert "parking_light_right" not in d.field_source_leaf


def test_plain_false_booleans_are_not_read_either() -> None:
    d = _map({"parking_light_left": "false", "parking_light_right": "false"})
    assert d.parking_light is None
    assert d.parking_light_left is None
    assert d.parking_light_right is None


def test_nested_boolean_spelling_is_not_read() -> None:
    d = _map({
        "parkinglightstate.parking_light_left": "true",
        "parkinglightstate.parking_light_right": "true",
    })
    assert d.parking_light is None
    assert d.parking_light_left is None
    assert d.parking_light_right is None


def test_enum_off_still_reads_off() -> None:
    d = _map({
        "parking_lights_info.left_status.value": "OFF",
        "parking_lights_info.right_status.value": "OFF",
    })
    assert d.parking_light_left is False
    assert d.parking_light_right is False
    assert d.parking_light is False


def test_enum_on_still_reads_on() -> None:
    d = _map({
        "parking_lights_info.left_status.value": "ON",
        "parking_lights_info.right_status.value": "OFF",
    })
    assert d.parking_light_left is True
    assert d.parking_light_right is False
    assert d.parking_light is True


def test_kept_source_wins_over_suppressed_boolean() -> None:
    d = _map({
        "parking_light_left": "true",
        "parking_light_right": "true",
        "parking_lights_info.left_status.value": "OFF",
        "parking_lights_info.right_status.value": "OFF",
    })
    assert d.parking_light_left is False
    assert d.parking_light_right is False
    assert d.parking_light is False


def test_plural_int_enum_still_fills_state() -> None:
    assert _map({"parking_lights": "2"}).parking_lights_state == "off"
    assert _map({"parking_lights": "5"}).parking_lights_state == "both"


def test_export_dialect_on_off_under_the_plain_name_unchanged() -> None:
    d = _map({"parking_light_left": "ON", "parking_light_right": "OFF"})
    assert d.parking_light_left is True
    assert d.parking_light_right is False
    assert d.parking_light is True
    d = _map({"parking_light_left": "OFF", "parking_light_right": "OFF"})
    assert d.parking_light is False
