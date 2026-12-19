# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2742 / #2706 — wire the continuous EU Data Act position into the
device_tracker for the two undocumented non-``persLocation`` shapes.

* STRUCTURED (ID.7, #2742): ``location.latitude.value`` / ``location.longitude
  .value`` leaves, each with a ``.state`` of ``"VALID"`` and a top-level
  ``location_valid`` flag.
* FLAT (VW e-up!, #2706): bare ``latitude`` / ``longitude`` leaves (companion
  ``direction`` as heading).

Both feed the SAME ``d.latitude``/``d.longitude`` the tracker reads, fill-if-empty
so ``persLocation`` and the brand-native/vw.de channels keep winning. The guards
are the persLocation ones (``_coord_pair``: float, in-range, not 0/0); the
structured form is additionally gated on its validity flag. Integer microdegrees
(what an ID.7 really sends) are scaled to degrees; a value that is still out of
range is dropped, not placed.

Redaction is unchanged and lives on ``diagnostics._scrub``'s key-name
``_GPS_KEYS`` rule, which already masks ``latitude``/``longitude`` on the mapped
VehicleData (see tests/test_2661_coordinate_redaction_complete.py); surfacing the
pin reuses that path and adds no new way for a coordinate to leave un-redacted.

Every coordinate here is invented and uses at most one decimal, per
``CONTRIBUTING.md`` (no real GPS in the repo).
"""
from __future__ import annotations

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _coord_pair,
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData


def _map(points: list[dict], field_ts: dict | None = None) -> VehicleData:
    fields = _walk_fields({"data": points})
    return map_dataset_to_vehicle_data(
        fields, VehicleData(vin="X"), field_ts=field_ts
    )


def _pt(name: str, value: str) -> dict:
    return {"dataFieldName": name, "value": value, "key": name}


# ── the helper ────────────────────────────────────────────────────────────────
def test_coord_pair_accepts_and_rejects() -> None:
    assert _coord_pair("50.8", "4.4") == (50.8, 4.4)
    assert _coord_pair(50.8, 4.4) == (50.8, 4.4)
    # out of range, 0/0, and junk → dropped
    assert _coord_pair("0", "0") == (None, None)
    assert _coord_pair("999", "4.4") == (None, None)
    assert _coord_pair(None, "4.4") == (None, None)
    assert _coord_pair("abc", "4.4") == (None, None)


def test_coord_pair_scales_integer_microdegrees() -> None:
    assert _coord_pair("50800000", "4400000") == (50.8, 4.4)
    assert _coord_pair(50800000, 4400000) == (50.8, 4.4)
    # southern / western hemisphere
    assert _coord_pair("-33900000", "-70600000") == (-33.9, -70.6)
    # both axes scale together: next to the Greenwich meridian the longitude
    # alone would pass for whole degrees
    assert _coord_pair("51500000", "100") == (51.5, 0.0001)


def test_coord_pair_does_not_guess_other_encodings() -> None:
    # still out of range after scaling (1e-7 degrees)
    assert _coord_pair("508000000", "44000000") == (None, None)
    # a decimal value is never microdegrees, and one axis is not enough
    assert _coord_pair("50800000.5", "4400000.5") == (None, None)
    assert _coord_pair("50800000", "4.4") == (None, None)


# ── structured form (#2742, ID.7) ──────────────────────────────────────────────
def test_structured_valid_flag_populates_position() -> None:
    d = _map([
        _pt("location.latitude.value", "50.8"),
        _pt("location.longitude.value", "4.4"),
        _pt("location_valid", "true"),
        _pt("location.heading.value", "326"),
    ])
    assert d.latitude == 50.8
    assert d.longitude == 4.4
    assert d.heading == 326


def test_structured_per_axis_state_valid_populates_position() -> None:
    # No top-level location_valid; the per-axis .state == VALID is enough.
    d = _map([
        _pt("location.latitude.value", "50.8"),
        _pt("location.longitude.value", "4.4"),
        _pt("location.latitude.state", "VALID"),
        _pt("location.longitude.state", "VALID"),
    ])
    assert d.latitude == 50.8
    assert d.longitude == 4.4


def test_structured_without_a_valid_signal_is_not_trusted() -> None:
    # Values present but neither the flag nor the states say valid → no pin.
    d = _map([
        _pt("location.latitude.value", "50.8"),
        _pt("location.longitude.value", "4.4"),
        _pt("location_valid", "false"),
        _pt("location.latitude.state", "INVALID"),
        _pt("location.longitude.state", "INVALID"),
    ])
    assert d.latitude is None
    assert d.longitude is None


def test_structured_microdegrees_populate_position() -> None:
    # The shape a real ID.7 export carries: integer microdegrees, VALID states,
    # location_valid, and no capture time on the points.
    d = _map([
        _pt("location.latitude.value", "50800000"),
        _pt("location.longitude.value", "4400000"),
        _pt("location.latitude.state", "VALID"),
        _pt("location.longitude.state", "VALID"),
        _pt("location_valid", "true"),
    ])
    assert d.latitude == 50.8
    assert d.longitude == 4.4


def test_structured_microdegrees_still_need_a_valid_position() -> None:
    d = _map([
        _pt("location.latitude.value", "50800000"),
        _pt("location.longitude.value", "4400000"),
        _pt("location_valid", "false"),
    ])
    assert d.latitude is None
    assert d.longitude is None


def test_structured_out_of_range_value_is_dropped() -> None:
    # Out of range even as microdegrees → no wrong pin.
    d = _map([
        _pt("location.latitude.value", "508000000"),
        _pt("location.longitude.value", "44000000"),
        _pt("location_valid", "true"),
    ])
    assert d.latitude is None
    assert d.longitude is None


# ── flat form (#2706, e-up!) ───────────────────────────────────────────────────
def test_flat_latitude_longitude_populate_position_and_heading() -> None:
    d = _map([
        _pt("latitude", "50.8"),
        _pt("longitude", "4.4"),
        _pt("direction", "90"),
    ])
    assert d.latitude == 50.8
    assert d.longitude == 4.4
    assert d.heading == 90


def test_flat_zero_island_is_dropped() -> None:
    d = _map([_pt("latitude", "0"), _pt("longitude", "0")])
    assert d.latitude is None
    assert d.longitude is None


# ── fill-if-empty precedence ────────────────────────────────────────────────────
def test_perslocation_wins_over_the_new_forms() -> None:
    # persLocation runs first; the structured/flat fallback must not overwrite it.
    d = _map([
        _pt("persLocation", "[51.5, 0.1]"),
        _pt("location.latitude.value", "50.8"),
        _pt("location.longitude.value", "4.4"),
        _pt("location_valid", "true"),
        _pt("latitude", "48.2"),
        _pt("longitude", "2.3"),
    ])
    assert d.latitude == 51.5
    assert d.longitude == 0.1


def test_structured_wins_over_flat_when_both_present() -> None:
    d = _map([
        _pt("location.latitude.value", "50.8"),
        _pt("location.longitude.value", "4.4"),
        _pt("location_valid", "true"),
        _pt("latitude", "48.2"),
        _pt("longitude", "2.3"),
    ])
    assert d.latitude == 50.8
    assert d.longitude == 4.4


# ── capture-time pairing ────────────────────────────────────────────────────────
def test_position_captured_at_pairs_with_the_leaf_stamp() -> None:
    d = _map(
        [
            _pt("location.latitude.value", "50.8"),
            _pt("location.longitude.value", "4.4"),
            _pt("location_valid", "true"),
        ],
        field_ts={"location.latitude.value": 1765000000.0},
    )
    assert d.latitude == 50.8
    assert d.position_captured_at is not None


# ── the Scout stays quiet ───────────────────────────────────────────────────────
def test_position_leaves_are_consumed_from_the_scout() -> None:
    d = _map([
        _pt("location.latitude.value", "50.8"),
        _pt("location.longitude.value", "4.4"),
        _pt("location.latitude.state", "VALID"),
        _pt("location.longitude.state", "VALID"),
        _pt("location.altitude.value", "120"),
        _pt("location.heading.value", "326"),
        _pt("location_valid", "true"),
        _pt("latitude", "50.8"),
        _pt("longitude", "4.4"),
        _pt("altitude", "120"),
        _pt("direction", "90"),
        _pt("precision", "10"),
    ])
    unmapped = d.raw_unmapped_fields or {}
    for leaf in (
        "location.latitude.value", "location.longitude.value",
        "location.latitude.state", "location.longitude.state",
        "location.altitude.value", "location.heading.value", "location_valid",
        "latitude", "longitude", "altitude", "direction", "precision",
    ):
        assert leaf not in unmapped, leaf
        assert f"eu_data_act.{leaf}" not in unmapped, leaf


# ── explicit-invalid veto (from the two-family implementation cross-check) ──────
def test_negative_location_valid_vetoes_the_flat_fallback() -> None:
    # #2742: an explicit location_valid=false means "ignore this reading" — it must
    # also veto the flat fallback, not only the structured form.
    d = _map([
        _pt("location_valid", "false"),
        _pt("latitude", "50.8"),
        _pt("longitude", "4.4"),
    ])
    assert d.latitude is None
    assert d.longitude is None


def test_valid_flag_does_not_override_an_invalid_axis_state() -> None:
    # A positive location_valid must not override an explicit INVALID axis state.
    d = _map([
        _pt("location.latitude.value", "50.8"),
        _pt("location.longitude.value", "4.4"),
        _pt("location_valid", "true"),
        _pt("location.latitude.state", "INVALID"),
        _pt("location.longitude.state", "VALID"),
    ])
    assert d.latitude is None
    assert d.longitude is None


def test_valid_states_do_not_override_a_negative_location_valid() -> None:
    # Two VALID axis states must not override an explicit location_valid=false.
    d = _map([
        _pt("location.latitude.value", "50.8"),
        _pt("location.longitude.value", "4.4"),
        _pt("location_valid", "false"),
        _pt("location.latitude.state", "VALID"),
        _pt("location.longitude.state", "VALID"),
    ])
    assert d.latitude is None
    assert d.longitude is None


def test_heading_is_not_taken_when_the_position_is_vetoed() -> None:
    d = _map([
        _pt("location_valid", "false"),
        _pt("location.heading.value", "180"),
    ])
    assert d.heading is None


def test_a_half_set_position_is_never_overwritten() -> None:
    # A degenerate half-state (one axis already set) must be left alone, not
    # replaced wholesale by the fallback.
    fields = _walk_fields({"data": [
        _pt("latitude", "48.2"),
        _pt("longitude", "2.3"),
    ]})
    pre = VehicleData(vin="X")
    pre.latitude = 47.0  # longitude stays None
    out = map_dataset_to_vehicle_data(fields, pre)
    assert out.latitude == 47.0
    assert out.longitude is None
