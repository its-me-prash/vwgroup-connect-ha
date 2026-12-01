# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2076 (@EcksteinU, ID.3 on the EU Data Act portal) — Vehicle Status unknown
although the parking brake is engaged.

Maintainer decision of 2026-12-01: when nothing else says what the car is
doing, ``parking_brake_engaged is True`` yields ``vehicle_state == "PARKED"``.
This is an inference from the parking brake, not a driving state the car sent,
so it carries a ``derived:`` provenance entry. Any other evidence (offline,
driving, charging, the existing #1415 / online PARKED rules) keeps priority
exactly as before; a released or unknown brake changes nothing.
"""
from __future__ import annotations

import asyncio

import pytest


def _enrich(data: dict) -> dict:
    from tests.test_coordinator import TestEnrich

    coord = TestEnrich()._make_coord()
    return asyncio.run(coord._enrich(data))


#: A portal car that sent no online flag and no driving / charging signal.
NO_EVIDENCE = {
    "is_online": None,
    "is_driving": None,
    "is_charging": None,
    "latitude": None,
    "longitude": None,
}


def test_brake_engaged_without_other_evidence_is_parked() -> None:
    out = _enrich(dict(NO_EVIDENCE, parking_brake_engaged=True))
    assert out["vehicle_state"] == "PARKED"


def test_the_inference_is_recorded_as_derived() -> None:
    out = _enrich(
        dict(NO_EVIDENCE, parking_brake_engaged=True, field_sources={})
    )
    assert out["field_sources"]["vehicle_state"] == "derived:parking_brake_engaged"


def test_is_driving_is_not_touched() -> None:
    out = _enrich(dict(NO_EVIDENCE, parking_brake_engaged=True))
    assert out["is_driving"] is None


@pytest.mark.parametrize("brake", [False, None], ids=["released", "unknown"])
def test_brake_released_or_unknown_stays_unknown(brake) -> None:
    out = _enrich(dict(NO_EVIDENCE, parking_brake_engaged=brake))
    assert out.get("vehicle_state") is None


def test_other_evidence_wins_over_the_brake() -> None:
    brake = dict(NO_EVIDENCE, parking_brake_engaged=True)
    assert _enrich(dict(brake, is_driving=True))["vehicle_state"] == "DRIVING"
    assert _enrich(
        dict(brake, is_charging=True, plug_connected=True)
    )["vehicle_state"] == "CHARGING"
    assert _enrich(dict(brake, is_online=False))["vehicle_state"] == "OFFLINE"


def test_a_state_the_client_already_set_is_not_overwritten() -> None:
    out = _enrich(
        dict(NO_EVIDENCE, parking_brake_engaged=True, vehicle_state="DRIVING")
    )
    assert out["vehicle_state"] == "DRIVING"


def test_existing_parked_rules_carry_no_brake_provenance() -> None:
    """Existing PARKED sources keep their own reading; no derived entry."""
    out = _enrich(
        dict(NO_EVIDENCE, is_online=True, parking_brake_engaged=True,
             field_sources={})
    )
    assert out["vehicle_state"] == "PARKED"
    assert "vehicle_state" not in out["field_sources"]
