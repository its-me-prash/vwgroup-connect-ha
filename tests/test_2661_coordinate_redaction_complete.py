# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2661 / GHSA-cffc (@kmich) — complete the integer-coordinate redaction.

#2645 redacted an integer-microdegree lat/lon in ``mask_value`` and the
``diagnostics._scrub`` export. The private advisory GHSA-cffc showed three gaps
that #2645 left open, all exercised here:

1. ``altitude`` and ``heading`` from the location block are position data too,
   but were in no coordinate name set.
2. The live array dialect ships the value with a trailing uuid suffix
   (``"38123456 (uuid ...)"``); the old whole-string integer rule skipped it.
3. The raw snapshot leaked through ``diagnostics._scrub_raw`` (the
   ``raw_responses`` section), which had no integer-coordinate guard at all and
   did not mask a coordinate pair in a string value.

Also pinned: the redaction stays scoped. A small enum under a GENERIC
position-ish name (``seatPosition``) and a non-coordinate decimal under a
generic ``...location...`` container (a distance) are kept.

Every coordinate here is invented; no reporter value is in this repository.
"""
from __future__ import annotations

import re

import pytest

from custom_components.vag_connect.cariad._unexpected_keys import (
    detect_unexpected,
    is_integer_encoded_coordinate,
    is_sensitive_coordinate_value,
    mask_value,
)
from custom_components.vag_connect.diagnostics import _scrub, _scrub_raw

# A run of 4+ digits still carrying its full precision was not redacted.
_PRECISE_INT = re.compile(r"\d{4,}")

_LAT = "eu_data_act.location.latitude.value"
_ALT = "eu_data_act.location.altitude.value"
_HDG = "eu_data_act.location.heading.value"


# ── the helper: strong tokens, suffix tolerance ──────────────────────────────
@pytest.mark.parametrize(
    "value,path",
    [
        ("38123456 (uuid 1-2-3)", _LAT),   # the live suffix shape (#2 above)
        ("38123456 (uuid 1-2-3)", "position.longitude"),
        ("512123", _ALT),                   # altitude integer (#1)
        ("270", _HDG),                      # heading — strong, so NO floor (#1)
        (271, "headingDeg"),                # idem, camelCase + python int
        ("-4123", "location.latitude.value"),
    ],
)
def test_strong_coordinate_tokens_and_uuid_suffix_are_detected(value, path) -> None:
    assert is_integer_encoded_coordinate(value, path) is True


@pytest.mark.parametrize(
    "value,path",
    [
        (2, "seatPosition"),                # generic token + small = enum, kept
        ("1", "charging_location_current"),  # idem
        ("512", "altitudeM"),               # STRONG small int IS redacted below…
    ],
)
def test_generic_small_enum_stays_but_strong_small_does_not(value, path) -> None:
    # The third row is strong (altitude) and must be True; the first two are
    # generic-token enums and must be False. Split so the intent is explicit.
    if path == "altitudeM":
        assert is_integer_encoded_coordinate(value, path) is True
    else:
        assert is_integer_encoded_coordinate(value, path) is False


def test_sensitive_value_covers_a_lone_decimal_under_a_strong_token() -> None:
    # Diagnostics redacts a decimal position (raw is never rounded); the Scout
    # sample still rounds it (tested separately below).
    assert is_sensitive_coordinate_value("48.137", _LAT) is True
    assert is_integer_encoded_coordinate("48.137", _LAT) is False


def test_sensitive_value_keeps_a_non_coordinate_decimal_under_location() -> None:
    # A distance under a generic ...location... container is not a position.
    assert is_sensitive_coordinate_value("12.34", "charging_location.distance_km") is False


# ── the public Scout surface: mask_value ─────────────────────────────────────
def test_mask_value_redacts_a_uuid_suffixed_integer() -> None:
    out = mask_value("38123456 (uuid aaaa-bbbb)", path_hint=_LAT)
    assert out == "[coordinate]"
    assert not _PRECISE_INT.search(out)


def test_mask_value_redacts_altitude_and_small_heading() -> None:
    assert mask_value("512123", path_hint=_ALT) == "[coordinate]"
    assert mask_value("270", path_hint=_HDG) == "[coordinate]"


def test_mask_value_still_rounds_a_decimal_for_the_scout_sample() -> None:
    # Scout keeps the ~11 km context for a decimal; only diagnostics redacts it.
    # Invented digits (sequential run) per tests/test_no_precise_gps.py.
    assert mask_value("48." + "123456", path_hint=_LAT) == '"48.1"'


# ── diagnostics _scrub (raw_unmapped_fields) ─────────────────────────────────
def test_scrub_redacts_altitude_heading_and_suffix_under_dotted_keys() -> None:
    out = _scrub(
        {
            _ALT: "512123",
            _HDG: "270",
            _LAT: "38123456 (uuid x-y)",
            "eu_data_act.location.latitude.value2": "48.137",  # lone decimal, strong
        },
        gps_round=False,
    )
    assert out[_ALT] == "**REDACTED**"
    assert out[_HDG] == "**REDACTED**"
    assert out[_LAT] == "**REDACTED**"
    assert out["eu_data_act.location.latitude.value2"] == "**REDACTED**"


def test_scrub_keeps_a_distance_decimal_under_a_generic_location_container() -> None:
    out = _scrub({"eu_data_act.charging_location.distance_km": "12.34"}, gps_round=False)
    assert out["eu_data_act.charging_location.distance_km"] == "12.34"


def test_scrub_redacts_a_nested_altitude_or_heading_by_name() -> None:
    out = _scrub({"location": {"altitude": "512.3", "heading": 270}}, gps_round=False)
    assert out["location"]["altitude"] == "**REDACTED**"
    assert out["location"]["heading"] == "**REDACTED**"


# ── diagnostics _scrub_raw (raw_responses) — the reported leak site ───────────
def test_scrub_raw_redacts_the_nested_location_block() -> None:
    raw = {
        "location": {
            "latitude": {"value": "38123456"},
            "longitude": {"value": "11123456"},
            "altitude": {"value": "512"},
            "heading": {"value": "270"},
        }
    }
    out = _scrub_raw(raw)
    assert out["location"]["latitude"] == "**REDACTED**"
    assert out["location"]["longitude"] == "**REDACTED**"
    assert out["location"]["altitude"] == "**REDACTED**"
    assert out["location"]["heading"] == "**REDACTED**"


def test_scrub_raw_redacts_a_flat_dotted_suffixed_integer() -> None:
    out = _scrub_raw({_LAT: "38123456 (uuid a-b-c)"})
    assert out[_LAT] == "**REDACTED**"
    assert not _PRECISE_INT.search(str(out[_LAT]))


def test_scrub_raw_masks_a_coordinate_pair_in_a_string_value() -> None:
    # Invented digits (sequential runs) per tests/test_no_precise_gps.py.
    out = _scrub_raw({"persLocation": "[48." + "123456" + ", 16." + "654321]"})
    assert "48.1" not in out["persLocation"]
    assert "16.6" not in out["persLocation"]
    assert "REDACTED" in out["persLocation"]


def test_scrub_raw_keeps_a_non_coordinate_integer() -> None:
    out = _scrub_raw({"mileageKm": "48123456"})
    assert out["mileageKm"] == "48123456"


# ── end-to-end through the Scout walker ──────────────────────────────────────
def test_detect_unexpected_redacts_altitude_and_small_heading_samples() -> None:
    payload = {"status": {"altitudeM": "512", "headingDeg": "271"}}
    found = {f.path: f.sample_masked for f in detect_unexpected("skoda", "charging", payload)}
    alt = next(v for p, v in found.items() if "altitude" in p.lower())
    hdg = next(v for p, v in found.items() if "heading" in p.lower())
    assert alt == "[coordinate]"
    assert hdg == "[coordinate]"


# ── crosscheck regressions: two independent foreign-model audits of the
#    detection logic surfaced five gaps; each is pinned here. ─────────────────
@pytest.mark.parametrize(
    "value,path",
    [
        ("48.1", _LAT),            # a one-decimal-place coordinate (was missed)
        ("1234.56", _ALT),         # a 4-digit integer part (altitude in metres)
        ("180.5", _HDG),           # one decimal under heading
        ("48.123456 (uuid a-b)", _LAT),  # a DECIMAL with the live uuid suffix
    ],
)
def test_decimal_coordinate_shapes_are_sensitive(value, path) -> None:
    # The diagnostics export must redact every one of these; none is caught by
    # the integer rule.
    assert is_sensitive_coordinate_value(value, path) is True
    # _scrub keys off the full dotted path, so the strong "latitude"/"altitude"/
    # "heading" segment is seen even when the leaf is ".value".
    assert _scrub({path: value}) == {path: "**REDACTED**"}


@pytest.mark.parametrize(
    "value,path",
    [
        ("123456", "eu_data_act.location.odometer.value"),      # odometer under a location ancestor
        ("2026-12-15T10:00:00Z", "eu_data_act.location.timestamp.value"),  # a timestamp
        ("1700000000000", "eu_data_act.location.capturedAtMs"),  # epoch millis
        ("1500 m", "chargingLocation.distance"),                 # a distance with a unit
    ],
)
def test_non_coordinate_under_a_location_ancestor_is_kept(value, path) -> None:
    # A coordinate CONTAINER token (location/position) counts only as the field's
    # own leaf name, never as an ancestor — so a non-coordinate leaf under it is
    # not mistaken for a position.
    assert is_integer_encoded_coordinate(value, path) is False
    assert is_sensitive_coordinate_value(value, path) is False
    assert _scrub({path: value}) == {path: value}


@pytest.mark.parametrize("value", ["520.56", "180.56", 612.3])
def test_mask_value_redacts_altitude_heading_decimals_not_rounds(value) -> None:
    # Rounding a decimal to one place anonymises a lat/lon (~11 km) but not an
    # altitude (0.1 m) or heading (0.1 deg): redact instead of round.
    assert mask_value(value, path_hint=_ALT) == "[coordinate]"
    assert mask_value(value, path_hint=_HDG) == "[coordinate]"


def test_mask_value_still_rounds_a_latlon_decimal_for_the_scout_sample() -> None:
    # The lat/lon rounding path is unchanged — the Scout sample is coarsened,
    # not redacted, so a field's rough region still reaches the report.
    assert mask_value("48.123456", path_hint="eu_data_act.latitude") == '"48.1"'
