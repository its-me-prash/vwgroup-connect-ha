# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2645 (@Olav-G, CUPRA Tavascan MY2027) — integer-encoded GPS leaked.

The 2026-12-15 array dialect ships a position as INTEGER microdegrees (e.g. the
string ``"48123456"``), not the decimal pair the maskers knew. ``mask_value``
returned an int verbatim and ``_LONE_COORD_RE`` only matched a decimal, so a
full-precision location survived into the PUBLIC Vehicle Data Scout report
(``unexpected_findings`` samples, built by ``mask_value``) and into the raw
diagnostics export (``raw_unmapped_fields``, scrubbed by ``diagnostics._scrub``).
``mask_value``'s own docstring had flagged this exact case as "belongs here with
a test".

The scale is unknown, so a coordinate-named field carrying such an integer is
REDACTED, not rounded. The existing decimal behaviour (#1378) is unchanged.

Every coordinate here is invented; no reporter value is in this repository.
"""
from __future__ import annotations

import re

import pytest

from custom_components.vag_connect.cariad._unexpected_keys import (
    detect_unexpected,
    is_integer_encoded_coordinate,
    mask_value,
)
from custom_components.vag_connect.diagnostics import _scrub

# A run of 4+ digits still carrying its full precision was not redacted.
_PRECISE_INT = re.compile(r"\d{4,}")


# ── the helper itself ────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "value,path",
    [
        ("48123456", "eu_data_act.latitude"),
        ("-4123456", "position.longitude"),
        (48123456, "eu_data_act.someGpsPoint"),
        ("8123456", "vehicle.geoLocation"),
    ],
)
def test_integer_microdegree_under_a_coordinate_name_is_detected(value, path) -> None:
    assert is_integer_encoded_coordinate(value, path) is True


@pytest.mark.parametrize(
    "value,path",
    [
        (2, "seatPosition"),            # a small enum under a position-ish name
        ("0", "doorPosition"),          # idem, as a string
        (48123456, "mileage"),          # a big int, but NOT a coordinate name
        ("48123456", "odometer_km"),    # idem
        ("48.123456", "latitude"),      # a decimal — handled by the #1378 path
        (True, "latitude"),             # a bool is never a coordinate
        (48123456, None),               # no path to identify it
    ],
)
def test_non_coordinate_or_decimal_is_not_treated_as_an_integer_coordinate(
    value, path
) -> None:
    assert is_integer_encoded_coordinate(value, path) is False


# ── the public Scout surface: mask_value ─────────────────────────────────────
def test_mask_value_redacts_an_integer_microdegree_string() -> None:
    assert mask_value("48123456", path_hint="eu_data_act.latitude") == "[coordinate]"


def test_mask_value_redacts_a_python_int_coordinate() -> None:
    assert mask_value(-48123456, path_hint="position.lon") == "[coordinate]"


def test_mask_value_leaves_a_plain_integer_sample_alone() -> None:
    # An ordinary unmapped integer under a non-coordinate name still surfaces
    # for field discovery — the redaction is scoped, not blanket.
    # A string sample keeps mask_value's usual quoting; the point is that the
    # digits survive (not redacted) under a non-coordinate name.
    assert mask_value("48123456", path_hint="eu_data_act.odometer") == '"48123456"'
    assert mask_value(42, path_hint="charge.remaining") == "42"


def test_mask_value_decimal_rounding_is_unchanged() -> None:
    # #1378 behaviour must survive: a decimal is still rounded, not redacted.
    assert mask_value(50.123456) == "50.1"
    assert mask_value("50.123456", path_hint="eu_data_act.latitude") == '"50.1"'


# ── end-to-end through the Scout walker ──────────────────────────────────────
def test_detect_unexpected_redacts_an_integer_coordinate_sample() -> None:
    payload = {"status": {"myGpsPoint": "48123456"}}
    found = {f.path: f.sample_masked for f in detect_unexpected("skoda", "charging", payload)}
    assert any("myGpsPoint" in p for p in found), found
    sample = next(v for p, v in found.items() if "myGpsPoint" in p)
    assert sample == "[coordinate]"
    assert not _PRECISE_INT.search(sample)


def test_detect_unexpected_keeps_a_non_coordinate_integer_visible() -> None:
    payload = {"status": {"someCounter": "48123456"}}
    found = {f.path: f.sample_masked for f in detect_unexpected("skoda", "charging", payload)}
    sample = next(v for p, v in found.items() if "someCounter" in p)
    assert "48123456" in sample


# ── the diagnostics export: _scrub(raw_unmapped_fields) ──────────────────────
def test_scrub_redacts_an_integer_coordinate_under_an_unknown_name() -> None:
    raw = {
        "eu_data_act.somePosition": "48123456",
        "eu_data_act.vehicleGeoLat": "8123456",
        "eu_data_act.odometer": "123456",   # not a coordinate name — kept
    }
    out = _scrub(raw, gps_round=False)
    assert out["eu_data_act.somePosition"] == "**REDACTED**"
    assert out["eu_data_act.vehicleGeoLat"] == "**REDACTED**"
    assert out["eu_data_act.odometer"] == "123456"


def test_scrub_integer_coordinate_is_redacted_even_when_gps_round_is_on() -> None:
    # Rounding needs the scale, which an integer microdegree does not carry, so
    # the opt-in round mode must still redact rather than emit a bogus number.
    out = _scrub({"eu_data_act.someLatitude": "48123456"}, gps_round=True)
    assert out["eu_data_act.someLatitude"] == "**REDACTED**"
