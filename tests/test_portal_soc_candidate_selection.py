# SPDX-License-Identifier: AGPL-3.0-or-later
"""Only publish a usable portal SoC with the provenance of the selected value."""
from datetime import datetime, timezone

import pytest

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from tests.test_2096_pair_capture_times import SOC_STATE, SOC_UUID, _p
from tests.test_2096_pair_capture_times import _map as _map_export


def _map(fields, **kwargs):
    return map_dataset_to_vehicle_data(fields, VehicleData(vin="X"), **kwargs)


@pytest.mark.parametrize(
    "value_key,state_key",
    [
        ("battery_level_HV.value", "battery_level_HV.state"),
        ("battery_level_HV.battery_level_HV.value",
         "battery_level_HV.battery_level_HV.state"),
        ("ac1108b1-b8cc-3db9-a663-03d387e42223", "battery_level_HV.state"),
    ],
)
def test_invalid_hv_value_cannot_return_through_an_alias(value_key, state_key):
    d = _map(
        {value_key: "30", state_key: "INVALID", "state_of_charge": "81"},
        field_ts={value_key: 1_750_000_010, "state_of_charge": 1_750_000_000},
    )
    assert d.battery_soc == 81
    assert d.field_source_leaf["battery_soc"] == "state_of_charge"
    assert value_key not in d.raw_unmapped_fields


def test_invalid_hv_alone_does_not_publish_a_percent():
    d = _map({"battery_level_HV.value": "30", "battery_level_HV.state": "INVALID"})
    assert d.battery_soc is None
    assert "battery_soc" not in d.field_source_leaf


def test_hv_legacy_dialect_without_validity_is_unchanged():
    d = _map({"battery_level_HV.value": "30"})
    assert d.battery_soc == 30
    assert d.battery_soc_from_hv is False


def test_invalid_hv_does_not_hide_distinct_hv_soc_leaf():
    d = _map({
        "battery_level_HV.value": "30",
        "battery_level_HV.state": "INVALID",
        "hv_soc": "81",
    })
    assert d.battery_soc == 81
    assert d.field_source_leaf["battery_soc"] == "hv_soc"


def test_newest_independently_paired_value_and_its_time_win():
    hv, old, new = "battery_level_HV.value", "battery_state_report.soc", "soc"
    now = 1_750_000_010
    d = _map(
        {hv: "30", "battery_level_HV.state": "VALID", old: "41", new: "81"},
        field_ts={hv: now - 2, old: now - 3, new: now},
        field_ts_paired={hv, old, new},
    )
    assert d.battery_soc == 81
    assert d.field_source_leaf["battery_soc"] == new
    assert d.field_captured_ts["battery_soc"] == datetime.fromtimestamp(
        now, timezone.utc
    ).isoformat()
    assert d.battery_soc_ts_paired is True


def test_out_of_range_latest_value_does_not_mask_valid_older_sample():
    fresh, old = "state_of_charge", "hv_soc"
    d = _map(
        {fresh: "255", old: "81"},
        field_ts={fresh: 1_750_000_010, old: 1_750_000_000},
    )
    assert d.battery_soc == 81
    assert d.field_source_leaf["battery_soc"] == old


def test_disagreeing_equally_new_paired_aliases_do_not_override_valid_hv():
    hv, a, b = "battery_level_HV.value", "battery_state_report.soc", "soc"
    latest = 1_750_000_010
    d = _map(
        {hv: "30", "battery_level_HV.state": "VALID", a: "41", b: "81"},
        field_ts={hv: latest - 2, a: latest, b: latest},
        field_ts_paired={hv, a, b},
    )
    assert d.battery_soc == 30
    assert d.field_source_leaf["battery_soc"] == hv


def test_untimed_hv_corroborated_by_the_independently_paired_leaf():
    hv, leaf = "battery_level_HV.value", "battery_state_report.soc"
    d = _map_export([
        _p(SOC_UUID, hv, "36.0"),
        SOC_STATE,
        _p("506cb83e-f99f-3af3-bbeb-0429b69a78d9", leaf, "36"),
        _p("72e1ae0b-580f-371a-b3b7-730a66df681e", "car_captured_time",
           "2026-11-13T12:00:00Z"),
    ])
    assert d.battery_soc == 36
    assert d.field_source_leaf["battery_soc"] == leaf
    assert d.field_captured_ts["battery_soc"] == "2026-11-13T12:00:00+00:00"
    assert d.field_captured_inherited["battery_soc"] is False
    assert d.battery_soc_from_hv is True  # the report contains a VALID HV sample
    assert d.battery_soc_ts_paired is True


@pytest.mark.parametrize("leaf_value, paired, inherited, alias", [
    ("35", True, False, "battery_state_report.soc"),
    ("36.5", True, False, "battery_state_report.soc"),
    ("36", True, True, "battery_state_report.soc"),
    ("36", False, False, "battery_state_report.soc"),
    ("36", True, False, "soc"),
])
def test_untimed_hv_keeps_priority_without_exact_corroboration(
    leaf_value, paired, inherited, alias,
):
    hv = "battery_level_HV.value"
    d = _map(
        {hv: "36", "battery_level_HV.state": "VALID", alias: leaf_value},
        field_ts={alias: 1_750_000_000},
        field_ts_paired={alias} if paired else set(),
        field_ts_inherited={alias} if inherited else set(),
    )
    assert d.battery_soc == 36
    assert d.field_source_leaf["battery_soc"] == hv
    assert "battery_soc" not in d.field_captured_ts
    assert d.battery_soc_ts_paired is None


def test_untimed_hv_keeps_priority_if_newest_paired_leaves_disagree():
    hv, leaf, alternative = "battery_level_HV.value", "battery_state_report.soc", "soc"
    d = _map(
        {hv: "36", "battery_level_HV.state": "VALID", leaf: "36", alternative: "37"},
        field_ts={leaf: 1_750_000_000, alternative: 1_750_000_000},
        field_ts_paired={leaf, alternative},
    )
    assert d.battery_soc == 36
    assert d.field_source_leaf["battery_soc"] == hv
    assert "battery_soc" not in d.field_captured_ts


def test_own_unpaired_hv_timestamp_is_not_replaced_on_agreement():
    hv, leaf = "battery_level_HV.value", "battery_state_report.soc"
    d = _map(
        {hv: "36", "battery_level_HV.state": "VALID", leaf: "36"},
        field_ts={hv: 1_750_000_000, leaf: 1_750_000_100},
        field_ts_paired={leaf},
    )
    assert d.field_source_leaf["battery_soc"] == hv
    assert d.field_captured_ts["battery_soc"] == datetime.fromtimestamp(
        1_750_000_000, timezone.utc
    ).isoformat()
