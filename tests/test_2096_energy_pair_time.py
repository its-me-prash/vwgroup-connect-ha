# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2096 — the available-energy value gets its own capture time.

``energy_contents.current_energy_content.physical_value`` (key 84e64812) has a
``car_captured_utc_timestamp`` entry under key 12c88f08 in the same exports
(61 of 61 changes on one ID.7). The pair is by KEY only. The time is recorded
for ``battery_available_kwh`` only when it is the value's OWN: a unique key
pair or a real per-point stamp. A time borrowed from a neighbouring capture
marker is never recorded for it. The range pair and the #1195 energy check are
not part of this change.
"""
from __future__ import annotations

import random
from typing import Any

import pytest

from custom_components.vag_connect.cariad.auth import _eu_data_act as eda
from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from tests.test_2096_pair_capture_times import (
    CHARGING,
    MARKERS,
    _attrs,
    _control,
    _map,
    _p,
    _vehicle,
    _walk_all,
)

ENERGY_KEY = "84e64812-6eaa-3477-b587-0c5b02d8446f"
ENERGY_TS_KEY = "12c88f08-e0f5-3798-9b69-ab3d38ccbad8"
ENERGY_TS = "2026-11-11T06:04:30Z"
NAME = "energy_contents.current_energy_content.physical_value"
VT_NAME = "energy_contents.current_energy_content.value_type"

ENERGY = _p(ENERGY_KEY, NAME, "461")
ENERGY_VT = _p("fbe8bab2-0000-0000-0000-000000000001", VT_NAME, "valid")
ENERGY_STAMP = _p(ENERGY_TS_KEY, "car_captured_utc_timestamp", ENERGY_TS)
MAXIMAL = _p("09ed1319-7b17-31c6-ba74-817ce91a4c1d",
             "energy_contents.maximal_energy_content.physical_value", "756")


def _full() -> list[dict[str, str]]:
    return [ENERGY, ENERGY_VT, ENERGY_STAMP, MAXIMAL, *MARKERS, CHARGING]


def _stamp(d: VehicleData) -> str | None:
    return d.field_captured_ts.get("battery_available_kwh")


def test_the_pair_is_in_the_key_tables() -> None:
    assert eda._PAIRED_TS_BY_VALUE_KEY[ENERGY_KEY] == ENERGY_TS_KEY
    assert ENERGY_KEY in eda._PAIRED_VALUE_UUIDS
    paired = eda._collect_paired_ts({"data": _full()})
    assert list(paired) == [ENERGY_TS_KEY]


def test_range_and_maximal_are_not_paired() -> None:
    assert "0ca40e18-0564-3eda-bcc0-7aee9ef44f04" not in eda._PAIRED_TS_BY_VALUE_KEY
    assert MAXIMAL["key"] not in eda._PAIRED_TS_BY_VALUE_KEY
    assert "range_km" not in eda._DISPLAY_OWN_STAMP_TARGETS
    assert "battery_available_kwh" not in eda._DISPLAY_OWN_STAMP_TARGETS


def test_the_own_stamp_does_not_depend_on_list_order() -> None:
    seen: set[str | None] = set()
    rng = random.Random(2096)
    for _ in range(100):
        items = _full()
        rng.shuffle(items)
        d = _map(items)
        assert d.battery_available_kwh == pytest.approx(46.1)
        seen.add(_stamp(d))
    assert len(seen) == 1
    only = next(iter(seen))
    assert only is not None and only.startswith("2026-11-11T06:04:30")


def test_the_sensor_shows_the_own_time_as_a_point() -> None:
    attrs = _attrs(_vehicle(_map(_full())), "battery_available_kwh")
    assert attrs["freshness_source"] == "point"
    assert attrs["data_captured_at"].startswith("2026-11-11T06:04:30")


def test_no_pair_and_a_borrowed_stamp_records_nothing() -> None:
    d = _map([MARKERS[0], ENERGY, ENERGY_VT, MARKERS[1], CHARGING])
    assert d.battery_available_kwh == pytest.approx(46.1)
    assert "battery_available_kwh" not in d.field_captured_ts
    assert "battery_available_kwh" not in d.field_captured_inherited
    attrs = _attrs(_vehicle(d), "battery_available_kwh")
    assert attrs["freshness_source"] == "dataset"
    assert "data_captured_at" not in attrs


def test_the_mapper_drops_a_borrowed_stamp_itself() -> None:
    """With an inherited set that names the leaf, or none at all, the mapper
    records no time for the energy value; with a set that does not name it, it
    does (that is a stamp the point owns)."""
    ts = {NAME: 1762841070.0}  # 2025-11-11 06:04:30 UTC

    def run(inherited: set[str] | None) -> VehicleData:
        return map_dataset_to_vehicle_data(
            {NAME: "461"}, VehicleData(vin="X"), ts, None, None, None,
            inherited, set(),
        )

    assert run({NAME}).battery_available_kwh == pytest.approx(46.1)
    assert "battery_available_kwh" not in run({NAME}).field_captured_ts
    assert "battery_available_kwh" not in run(None).field_captured_ts
    assert run(set()).field_captured_ts["battery_available_kwh"].startswith(
        "2025-11-11T06:04:30"
    )


def test_a_real_per_point_stamp_is_recorded() -> None:
    own = {"key": "55555555-0000-0000-0000-000000000001", "dataFieldName": NAME,
           "value": "461", "timestampUtc": "2026-11-12T08:00:00Z"}
    stamp = _stamp(_map([MARKERS[0], own, MARKERS[1]]))
    assert stamp is not None and stamp.startswith("2026-11-12T08:00:00")


def test_a_direct_stamp_keeps_precedence_over_the_pair() -> None:
    direct = {**ENERGY, "timestampUtc": "2026-11-12T08:00:00Z"}
    stamp = _stamp(_map([direct, ENERGY_VT, ENERGY_STAMP]))
    assert stamp is not None and stamp.startswith("2026-11-12T08:00:00")


def test_a_rejected_value_type_records_no_stamp() -> None:
    bad = _p(ENERGY_VT["key"], VT_NAME, "invalid")
    d = _map([ENERGY, bad, ENERGY_STAMP])
    assert d.battery_available_kwh is None
    assert "battery_available_kwh" not in d.field_captured_ts


def test_the_time_key_stays_a_running_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A different value after 12c88f08 keeps exactly the time and the
    inheritance state it has without the pairing."""
    items = [ENERGY_STAMP, CHARGING, ENERGY, MARKERS[0]]
    got_walk = _walk_all(items)
    d = _map(items)
    _control(monkeypatch)
    want_walk = _walk_all(items)
    want = _map(items)
    assert d.field_captured_ts["charging_state"].startswith("2026-11-11T06:04:30")
    assert d.field_captured_ts["charging_state"] == want.field_captured_ts[
        "charging_state"
    ]
    assert d.field_captured_inherited.get("charging_state") == (
        want.field_captured_inherited.get("charging_state")
    )
    assert got_walk[1].get("charging_state") == want_walk[1].get("charging_state")
    assert ("charging_state" in got_walk[5]) == ("charging_state" in want_walk[5])


def test_one_value_one_time_pairs_and_repeats_still_pair() -> None:
    assert eda._collect_paired_ts({"data": [ENERGY, ENERGY_STAMP]})
    assert eda._collect_paired_ts(
        {"data": [ENERGY, ENERGY_STAMP, ENERGY, ENERGY_STAMP]}
    )
    assert _stamp(_map([ENERGY, ENERGY_STAMP, ENERGY])) is not None


def test_two_values_pair_nothing() -> None:
    other = _p(ENERGY_KEY, NAME, "470")
    assert eda._collect_paired_ts({"data": [ENERGY, other, ENERGY_STAMP]}) == {}
    assert _stamp(_map([MARKERS[0], ENERGY, other, ENERGY_STAMP])) is None


def test_two_times_pair_nothing() -> None:
    later = _p(ENERGY_TS_KEY, "car_captured_utc_timestamp", "2026-11-11T07:00:00Z")
    assert eda._collect_paired_ts({"data": [ENERGY, ENERGY_STAMP, later]}) == {}
    assert _stamp(_map([ENERGY, ENERGY_STAMP, later])) is None


def test_the_same_name_under_another_key_is_not_paired() -> None:
    stranger = _p("66666666-0000-0000-0000-000000000001", NAME, "461")
    assert eda._collect_paired_ts({"data": [stranger, ENERGY_STAMP]}) == {}
    d = _map([stranger, ENERGY_STAMP])
    assert d.battery_available_kwh == pytest.approx(46.1)
    assert _stamp(d) is None


def test_a_key_less_point_is_not_paired_by_name() -> None:
    nameonly: dict[str, Any] = {"dataFieldName": NAME, "value": "461"}
    assert eda._collect_paired_ts({"data": [nameonly, ENERGY_STAMP]}) == {}
