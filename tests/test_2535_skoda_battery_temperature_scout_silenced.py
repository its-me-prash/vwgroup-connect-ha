# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2535 (+ the #2305–#2324 wave) — Škoda ships ``status.battery.temperature``
on the charging endpoint. ``valueInCelsius`` has fed ``battery_temp_c`` since
#2306, but ``EXPECTED_KEYS`` never registered the object, so the Vehicle Data
Scout kept re-filing the container as a new field on every poll.

The #2306 decision stands: no new entity, and the raw object stays in
diagnostics. ``EXPECTED_KEYS`` governs only the Scout scan, not the captured
raw response, so registering the paths silences the Scout while keeping the
data visible. This is the "silencer-lag-behind-parser" pattern again (cf. the
#2059 plug fields).
"""
from __future__ import annotations

from custom_components.vag_connect.cariad._unexpected_keys import detect_unexpected


def test_battery_temperature_object_is_not_flagged() -> None:
    # The exact #2306 raw shape under the charging status.
    payload = {
        "status": {
            "battery": {
                "stateOfChargeInPercent": 92,
                "temperature": {
                    "valueInCelsius": 12,
                    "state": "COLD",
                    "carCapturedTimestamp": "2026-12-03T10:13:38.633Z",
                },
            },
            "state": "CHARGING",
        }
    }
    flagged = [f.path for f in detect_unexpected("skoda", "charging", payload)]
    assert flagged == [], f"expected battery.temperature silenced, got {flagged}"


def test_a_genuinely_new_battery_child_is_still_flagged() -> None:
    """Targeted silence — an unrelated new battery child must still surface."""
    payload = {"status": {"battery": {"somethingBrandNew": 1}}}
    flagged = [f.path for f in detect_unexpected("skoda", "charging", payload)]
    assert any("somethingBrandNew" in p for p in flagged)


def test_a_new_temperature_child_is_still_flagged() -> None:
    """A new child UNDER temperature must still surface — the silence is scoped
    to the three known leaves, not the whole subtree."""
    payload = {
        "status": {"battery": {"temperature": {"valueInKelvin": 285}}}
    }
    flagged = [f.path for f in detect_unexpected("skoda", "charging", payload)]
    assert any("valueInKelvin" in p for p in flagged)
