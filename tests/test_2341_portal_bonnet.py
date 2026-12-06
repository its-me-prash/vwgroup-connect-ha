# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2341: qualified bonnet booleans in EU Data Act exports."""
from __future__ import annotations

import pytest

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData

_HOOD = "8540dd41-556c-3e41-aea9-3e28f8d80a2a"
_OTHER = "deadbeef-0000-4000-8000-000000000000"


def _dataset(*points: dict) -> dict:
    return {"data": list(points)}


def _parse(payload: dict) -> tuple[VehicleData, dict[str, set[str]]]:
    field_ts: dict[str, float] = {}
    field_syn: dict[str, set[str]] = {}
    contested: dict[str, set[str]] = {}
    field_uuids: dict[str, set[str]] = {}
    fields = _walk_fields(payload, field_ts, field_syn, contested, field_uuids)
    d = map_dataset_to_vehicle_data(
        fields, VehicleData(vin="X"), field_ts, field_syn, contested, field_uuids
    )
    return d, field_uuids


@pytest.mark.parametrize(
    ("point_name", "key", "value", "state", "enum", "expected"),
    [
        ("enginehood.open", _HOOD, True, "VALID", None, True),
        ("enginehood.open", _HOOD, False, "VALID", None, False),
        ("enginehood.open", _HOOD, True, "INVALID", None, None),
        ("enginehood.open", _HOOD, "unknown", "VALID", None, None),
        ("open", _HOOD, True, "VALID", None, True),
        ("open", _OTHER, True, "VALID", None, None),
        ("enginehood.open", _HOOD, True, "VALID", 3, False),
    ],
)
def test_read_only_the_qualified_or_known_bonnet_opening(
    point_name: str, key: str, value: bool | str, state: str,
    enum: int | None, expected: bool | None,
) -> None:
    points = [
        {"dataFieldName": point_name, "value": value, "key": key},
        {"dataFieldName": "enginehood.state", "value": state},
    ]
    if enum is not None:
        points.append({"dataFieldName": "open_state_front_engine_bonnet", "value": enum})
    vehicle, _ = _parse(_dataset(*points))
    assert vehicle.hood_open is expected
    assert "enginehood.open" not in (vehicle.raw_unmapped_fields or {})
