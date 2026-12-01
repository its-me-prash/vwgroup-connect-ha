# SPDX-License-Identifier: AGPL-3.0-or-later
"""#923 (@Joassens, 5.8.0 diagnostics) — two redaction faults.

``csid`` (the car's Customer Service ID) went out in clear text, and the
``latitude``/``longitude`` entries of ``field_sources`` showed ``**REDACTED**``
where the channel name belongs.
"""
from __future__ import annotations

from custom_components.vag_connect.diagnostics import _scrub

VEH = {
    "csid": "0f1e2d3c-aaaa-bbbb-cccc-123456789abc",
    "latitude": 52.123456,
    "longitude": 4.654321,
    "field_sources": {"latitude": "audi", "longitude": "audi", "battery_soc": "eu_data_act"},
    "field_captured_ts": {"latitude": "2026-11-28T13:18:18Z"},
    "field_source_leaf": {"latitude": "[52.123456, 4.654321]"},
}


def test_csid_is_redacted() -> None:
    assert _scrub(VEH)["csid"] == "**REDACTED**"


def test_field_meta_maps_keep_their_channel_and_time() -> None:
    out = _scrub(VEH)
    assert out["field_sources"] == VEH["field_sources"]
    assert out["field_captured_ts"] == VEH["field_captured_ts"]


def test_the_coordinates_themselves_stay_redacted() -> None:
    out = _scrub(VEH)
    assert out["latitude"] == "**REDACTED**" and out["longitude"] == "**REDACTED**"
    # A coordinate pair inside a meta value is still masked by its pattern.
    assert "52.123456" not in str(out["field_source_leaf"])


def test_an_empty_csid_stays_visibly_empty() -> None:
    assert _scrub({"csid": None})["csid"] is None
