# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2841 — the charged energy shows when the car measured it.

``battery_state_report.charge_energy`` had no capture time, so it could not be
compared with the meter of a wallbox. It belongs to the same report as the
``battery_state_report.soc`` leaf and shares its time entry (72e1ae0b), so it is
checked for uniqueness on its own key and never counted together with the SoC.
"""
from __future__ import annotations

import random

import pytest

from custom_components.vag_connect.cariad.auth import _eu_data_act as eda
from custom_components.vag_connect.cariad.models import VehicleData
from tests.test_2096_pair_capture_times import (
    CHARGING,
    MARKERS,
    ODO_STAMP,
    ODO_STATE,
    ODO_VALUE,
    PLUG,
    SOC_STAMP,
    SOC_STATE,
    SOC_VALUE,
    _attrs,
    _map,
    _p,
    _vehicle,
)

ENERGY_KEY = "e532aed3-190a-3ff0-bfa4-2e05c61c929e"
LEAF_KEY = "506cb83e-f99f-3af3-bbeb-0429b69a78d9"
REPORT_TS_KEY = "72e1ae0b-580f-371a-b3b7-730a66df681e"
NAME = "battery_state_report.charge_energy"
TS = "2026-12-01T15:51:04Z"

ENERGY = _p(ENERGY_KEY, NAME, "4.0")
LEAF = _p(LEAF_KEY, "battery_state_report.soc", "30")
STAMP = _p(REPORT_TS_KEY, "car_captured_time", TS)
ATTR = "charge_session_energy_kwh"


def _file() -> list[dict[str, str]]:
    return [ENERGY, LEAF, STAMP, *MARKERS, CHARGING]


def test_the_energy_shows_its_own_time() -> None:
    d = _map(_file())
    assert d.charge_session_energy_kwh == pytest.approx(4.0)
    attrs = _attrs(_vehicle(d), ATTR)
    assert attrs["freshness_source"] == "point"
    assert attrs["data_captured_at"].startswith("2026-12-01T15:51:04")


def test_the_time_does_not_depend_on_the_list_order() -> None:
    rng = random.Random(72)
    seen = set()
    for _ in range(100):
        items = _file()
        rng.shuffle(items)
        d = _map(items)
        seen.add((d.charge_session_energy_kwh, d.field_captured_ts.get(ATTR),
                  d.battery_soc, d.field_captured_ts.get("battery_soc")))
    assert len(seen) == 1
    assert next(iter(seen))[1] is not None


def test_the_energy_does_not_disturb_the_soc_pair() -> None:
    """Both share one time entry. The SoC pairs exactly as without the energy."""
    paired = eda._collect_paired_ts({"data": _file()})
    assert set(paired) == {REPORT_TS_KEY, ENERGY_KEY}
    assert paired[REPORT_TS_KEY] == paired[ENERGY_KEY]
    alone = eda._collect_paired_ts({"data": [LEAF, STAMP]})
    assert alone == {REPORT_TS_KEY: paired[REPORT_TS_KEY]}
    with_e, without_e = _map(_file()), _map([LEAF, STAMP, *MARKERS, CHARGING])
    assert with_e.battery_soc == without_e.battery_soc == 30
    assert with_e.field_captured_ts["battery_soc"] == (
        without_e.field_captured_ts["battery_soc"])


def test_the_energy_keeps_its_time_when_the_hv_pair_gives_the_soc() -> None:
    """The case that makes the SoC time useless for the energy: a newer HV pair."""
    hv = [_p(SOC_VALUE["key"], SOC_VALUE["dataFieldName"], "32"), SOC_STATE,
          _p(SOC_STAMP["key"], "timestamp", "2026-12-01T16:05:00Z")]
    d = _map([*_file(), *hv])
    assert d.battery_soc == 32
    assert d.field_captured_ts["battery_soc"].startswith("2026-12-01T16:05:00")
    assert d.field_captured_ts[ATTR].startswith("2026-12-01T15:51:04")


@pytest.mark.parametrize("items", [
    [ENERGY, STAMP, _p(REPORT_TS_KEY, "car_captured_time", "2026-12-01T16:20:00Z")],
    [ENERGY, _p(ENERGY_KEY, NAME, "7.5"), STAMP],
    [ENERGY, LEAF],
    [_p("c3e6a888-39a6-376b-8f20-ebda00e02cb5", NAME, "4.0"), STAMP],
    [{"dataFieldName": NAME, "value": "4.0"}, STAMP],
], ids=["two times", "two values", "no time", "other key", "no key"])
def test_without_a_unique_pair_no_time_is_recorded(items: list[dict[str, str]]) -> None:
    d = _map([MARKERS[0], *items, MARKERS[1]])
    assert d.charge_session_energy_kwh is not None
    assert ATTR not in d.field_captured_ts
    assert "data_captured_at" not in _attrs(_vehicle(d), ATTR)


@pytest.mark.parametrize("value", ["-1", "abc", ""])
def test_a_dropped_value_leaves_no_time_behind(value: str) -> None:
    """A lone time would make an old snapshot look fresh in the capture age."""
    d = _map([_p(ENERGY_KEY, NAME, value), LEAF, STAMP])
    assert d.charge_session_energy_kwh is None
    assert ATTR not in d.field_captured_ts
    assert ATTR not in d.field_source_leaf


def test_two_soc_values_leave_the_energy_pair_alone() -> None:
    other = _p(LEAF_KEY, "battery_state_report.soc", "55")
    paired = eda._collect_paired_ts({"data": [ENERGY, LEAF, other, STAMP]})
    assert set(paired) == {ENERGY_KEY}


def _map_export(items: list[dict[str, str]]) -> VehicleData:
    """Like ``_map``, but in the ``Data`` container of a real export, which is
    where ``dataset_key`` comes from."""
    ts: dict[str, float] = {}
    syn: dict[str, set[str]] = {}
    contested: dict[str, set[str]] = {}
    uuids: dict[str, set[str]] = {}
    inh: set[str] = set()
    paired: set[str] = set()
    flat = eda._walk_fields(
        {"Data": items}, ts, syn, contested, uuids, None, inh, paired
    )
    return eda.map_dataset_to_vehicle_data(
        flat, VehicleData(vin="X"), ts, syn, contested, uuids, inh, paired
    )


def test_nothing_else_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: the same file with the shared pairing switched off.

    ``dataset_key`` is the key of the newest point, and the last one in the list
    when several share that time. The energy now has the time of its report, so
    listed after the SoC it takes over from it. Nothing else may move."""
    items = [ODO_VALUE, ODO_STATE, ODO_STAMP, PLUG, CHARGING,
             STAMP, LEAF, *MARKERS, ENERGY]
    now = _map_export(items).to_dict()
    monkeypatch.setattr(eda, "_SHARED_TS_BY_VALUE_KEY", {})
    before = _map_export(items).to_dict()
    assert {k for k in now if now[k] != before[k]} == {
        "field_captured_ts", "dataset_key"}
    assert (before["dataset_key"], now["dataset_key"]) == (LEAF_KEY, ENERGY_KEY)
    stamps = dict(now["field_captured_ts"])
    assert stamps.pop(ATTR).startswith("2026-12-01T15:51:04")
    assert stamps == before["field_captured_ts"]
