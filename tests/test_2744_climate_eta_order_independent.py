# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2744 — a contested climate ETA must not flip with the export's array order.

The EU Data Act array feed ships several historical climate records (the state
and its remaining-time ETA) as bare points with no per-record capture time, and
VW reorders the flat list between exports. ``climatisation_state`` was already
withheld as contested when no unique newest resolves, but its sibling
``remaining_climate_time`` still fell through to the no-timestamp last-wins
fallback, which is pure array position: the ID.Buzz report of #2744 read 0 min
in one export and 25 min in the next from the SAME records. A contested ETA is
now withheld too, so the field reads unavailable instead of flipping. A
unanimous or otherwise resolvable ETA is unaffected.
"""
from __future__ import annotations

from typing import Any

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData


def _run(items: list[dict[str, Any]]) -> tuple[VehicleData, dict[str, set[str]]]:
    ts: dict[str, float] = {}
    syn: dict[str, set[str]] = {}
    contested: dict[str, set[str]] = {}
    uuid: dict[str, set[str]] = {}
    delivery: dict[str, set[str]] = {}
    inh: set[str] = set()
    paired: set[str] = set()
    flat = _walk_fields({"data": items}, ts, syn, contested, uuid, delivery, inh, paired)
    vd = map_dataset_to_vehicle_data(
        flat, VehicleData(vin="X"), ts, syn, contested, uuid, inh, paired
    )
    return vd, contested


# Three historical climate readings, each a bare point with no own capture time,
# plus their three conflicting ETAs. No per-point timestamp, so neither the state
# nor the ETA has a resolvable newest.
_STATES = [
    {"dataFieldName": "climatisation_state", "value": "CLIMATISATION_STATE_VENTILATION", "key": "s-vent"},
    {"dataFieldName": "climatisation_state", "value": "CLIMATISATION_STATE_HEATING", "key": "s-heat"},
    {"dataFieldName": "climatisation_state", "value": "CLIMATISATION_STATE_OFF", "key": "s-off"},
]
_ETAS = [
    {"dataFieldName": "remaining_climate_time", "value": "1800s", "key": "e-1800"},
    {"dataFieldName": "remaining_climate_time", "value": "1500s", "key": "e-1500"},
    {"dataFieldName": "remaining_climate_time", "value": "0s", "key": "e-0"},
]
_ORDER_A = _STATES + _ETAS
_ORDER_B = list(reversed(_ETAS)) + list(reversed(_STATES))


def test_contested_climate_eta_is_withheld_and_order_independent() -> None:
    a, ca = _run(_ORDER_A)
    b, cb = _run(_ORDER_B)
    # The state is contested either way, so it is unavailable (unchanged).
    assert a.climatisation_state is None and b.climatisation_state is None
    assert a.climatisation_active is None and b.climatisation_active is None
    # The ETA must not depend on array order: withheld because it is contested.
    assert a.climate_remaining_time_min is None
    assert b.climate_remaining_time_min is None
    # Same records, different export order -> identical ETA verdict.
    assert a.climate_remaining_time_min == b.climate_remaining_time_min
    # The conflict is still recorded for diagnostics, both orders alike.
    assert ca.get("remaining_climate_time") == {"1800s", "1500s", "0s"}
    assert cb.get("remaining_climate_time") == {"1800s", "1500s", "0s"}


def test_a_unanimous_eta_still_shows_when_the_state_is_contested() -> None:
    # Same contested state, but every ETA record agrees: not contested, so the
    # ETA is NOT withheld. 1500 s = 25 min still shows.
    etas = [
        {"dataFieldName": "remaining_climate_time", "value": "1500s", "key": f"e{i}"}
        for i in range(3)
    ]
    vd, contested = _run(_STATES + etas)
    assert vd.climatisation_state is None  # still contested
    assert vd.climate_remaining_time_min == 25
    assert "remaining_climate_time" not in contested


def test_a_single_resolvable_reading_is_unaffected() -> None:
    # One clear climate reading with its own time + one ETA: nothing contested.
    items = [
        {
            "dataFieldName": "climatisation_state",
            "value": "CLIMATISATION_STATE_HEATING",
            "key": "s",
            "timestampUtc": "2026-12-18T15:00:00Z",
        },
        {"dataFieldName": "remaining_climate_time", "value": "1500s", "key": "e"},
    ]
    vd, contested = _run(items)
    assert vd.climatisation_state == "HEATING"
    assert vd.climate_remaining_time_min == 25
    assert "remaining_climate_time" not in contested
