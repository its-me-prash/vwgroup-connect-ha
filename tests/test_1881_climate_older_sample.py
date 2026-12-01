# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#1881 — an older climate reading must not replace a newer one between polls.

The reporter's export showed ``data_captured_at`` of the climate state going
backwards, and an older VENTILATION replacing a newer HEATING. ``reconcile``
now refuses a fresh ``climatisation_state`` whose OWN capture time is strictly
older than the recorded one, and keeps the fields that travel with it. Only an
own time counts: the mapper marks it in ``field_captured_inherited`` (False,
and only for an own time, so what the sensors show does not change). Equal
times are left to the later tie-break, a missing fresh value changes nothing.
"""
from __future__ import annotations

from typing import Any

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.cariad.vehicle_cache import reconcile

NEWER = "2026-11-29T22:53:24Z"
OLDER = "2026-11-28T10:49:43Z"


def _snap(
    state: str | None,
    ts: str | None,
    *,
    own: bool | None = True,
    active: bool | None = None,
    remaining: int | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "vin": "X",
        "climatisation_state": state,
        "climatisation_active": active,
        "climate_remaining_time_min": remaining,
        "climatisation_reason": reason,
        "field_captured_ts": {},
        "field_source_leaf": {},
        "field_captured_inherited": {},
    }
    if state is not None and ts is not None:
        d["field_captured_ts"] = {"climatisation_state": ts}
        d["field_source_leaf"] = {"climatisation_state": "climatisation_state"}
        if own is not None:
            d["field_captured_inherited"] = {"climatisation_state": not own}
    if reason is not None and ts is not None:
        d["field_captured_ts"]["climatisation_reason"] = ts
    return d


def _recorded() -> dict[str, Any]:
    return _snap("HEATING", NEWER, active=True, remaining=12, reason="IMMEDIATE")


def test_the_reporters_case_keeps_the_newer_heating() -> None:
    fresh = _snap("VENTILATION", OLDER, active=True, remaining=3, reason="TIMER")
    merged, notes = reconcile(_recorded(), fresh)
    assert merged["climatisation_state"] == "HEATING"
    assert merged["field_captured_ts"]["climatisation_state"] == NEWER
    assert merged["climatisation_active"] is True
    assert merged["climate_remaining_time_min"] == 12
    assert merged["climatisation_reason"] == "IMMEDIATE"
    assert merged["field_captured_ts"]["climatisation_reason"] == NEWER
    assert any("climatisation_state" in n and "older" in n for n in notes)


def test_the_kept_state_feeds_the_idle_gate_consistently() -> None:
    # recorded HEATING with a running ETA; the older fresh delivery says OFF.
    # Without the guard the #1231 gate would zero the ETA; kept, it stays.
    fresh = _snap("OFF", OLDER, active=False, remaining=0)
    merged, _ = reconcile(_snap("HEATING", NEWER, active=True, remaining=12), fresh)
    assert merged["climatisation_state"] == "HEATING"
    assert merged["climatisation_active"] is True
    assert merged["climate_remaining_time_min"] == 12


def test_a_newer_fresh_reading_wins() -> None:
    fresh = _snap("OFF", "2026-11-30T08:00:00Z", active=False, remaining=0)
    merged, _ = reconcile(_recorded(), fresh)
    assert merged["climatisation_state"] == "OFF"
    assert merged["field_captured_ts"]["climatisation_state"] == "2026-11-30T08:00:00Z"
    assert merged["climatisation_active"] is False


def test_equal_times_change_nothing() -> None:
    fresh = _snap("VENTILATION", NEWER, active=True, remaining=3)
    merged, _ = reconcile(_recorded(), fresh)
    assert merged["climatisation_state"] == "VENTILATION"
    assert merged["climate_remaining_time_min"] == 3


def test_a_borrowed_fresh_stamp_is_no_evidence() -> None:
    fresh = _snap("VENTILATION", OLDER, own=False, active=True)
    merged, _ = reconcile(_recorded(), fresh)
    assert merged["climatisation_state"] == "VENTILATION"


def test_a_borrowed_recorded_stamp_is_no_evidence() -> None:
    fresh = _snap("VENTILATION", OLDER, active=True)
    merged, _ = reconcile(_snap("HEATING", NEWER, own=False, active=True), fresh)
    assert merged["climatisation_state"] == "VENTILATION"


def test_a_stamp_without_a_mark_is_no_evidence() -> None:
    # a snapshot from before the mark existed, or from another channel
    fresh = _snap("VENTILATION", OLDER, own=None, active=True)
    merged, _ = reconcile(_recorded(), fresh)
    assert merged["climatisation_state"] == "VENTILATION"


def test_a_recorded_time_far_in_the_future_is_no_evidence() -> None:
    future = "2099-01-01T00:00:00Z"
    merged, _ = reconcile(
        _snap("HEATING", future, active=True), _snap("VENTILATION", OLDER, active=True)
    )
    assert merged["climatisation_state"] == "VENTILATION"


def test_a_fresh_value_of_none_changes_nothing_here() -> None:
    fresh = _snap(None, None)
    _, notes = reconcile(_recorded(), fresh)
    # the carry-forward rules decide, not the older-sample guard
    assert not any("older" in n for n in notes)


def test_the_mapper_marks_an_own_time_only() -> None:
    def mapped(items: list[dict[str, str]]) -> VehicleData:
        ts: dict[str, float] = {}
        syn: dict[str, set[str]] = {}
        inh: set[str] = set()
        flat = _walk_fields({"data": items}, ts, syn, {}, {}, None, inh, set())
        return map_dataset_to_vehicle_data(
            flat, VehicleData(vin="X"), ts, syn, {}, {}, inh, set()
        )

    own = mapped([{
        "dataFieldName": "climatisation_state",
        "value": "CLIMATISATION_STATE_HEATING",
        "timestampUtc": NEWER,
    }])
    assert own.field_captured_inherited.get("climatisation_state") is False
    # no time of its own: no mark, so the guard can never act on it
    bare = mapped([{
        "dataFieldName": "climatisation_state",
        "value": "CLIMATISATION_STATE_HEATING",
    }])
    assert "climatisation_state" not in bare.field_captured_inherited
