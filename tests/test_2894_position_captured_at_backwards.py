# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2894 — a replayed, older position fix must not walk "Parked since" backwards.

romainth compared 385 consecutive device-tracker records on an ID.4 (EU Data
Act) and saw ``position_captured_at`` move backwards 10 times, up to ~60 h, the
coordinates sometimes unchanged. ``parked_since`` maps straight to that field,
so it followed. ``reconcile`` now refuses a fresh position whose OWN capture
time is strictly older than the recorded one and keeps the newer fix together
with the coordinates that belong to it. Only an own time on both sides counts;
a genuinely newer fix still wins and equal times change nothing. Mirror of the
last_seen_at (#465) and climate (#1881) older-sample guards.
"""
from __future__ import annotations

from typing import Any

from custom_components.vag_connect.cariad.vehicle_cache import reconcile

NEWER = "2026-12-20T18:00:00Z"
OLDER = "2026-12-18T23:01:10Z"  # ~43 h earlier, the reporter's example gap


def _pos(
    lat: float | None,
    lon: float | None,
    captured_at: str | None,
    *,
    address: str | None = None,
) -> dict[str, Any]:
    return {
        "vin": "X",
        "latitude": lat,
        "longitude": lon,
        "parking_address": address,
        "position_captured_at": captured_at,
    }


def _recorded() -> dict[str, Any]:
    return _pos(48.1, 11.6, NEWER, address="Marienplatz")


def test_replayed_older_fix_with_same_coords_keeps_the_newer_stamp() -> None:
    # identical coordinates, a 43 h-earlier capture time 10 minutes later
    fresh = _pos(48.1, 11.6, OLDER)
    merged, notes = reconcile(_recorded(), fresh)
    assert merged["position_captured_at"] == NEWER
    assert merged["latitude"] == 48.1
    assert merged["longitude"] == 11.6
    assert merged["parking_address"] == "Marienplatz"
    assert any("position_captured_at" in n and "older" in n for n in notes)


def test_older_fix_with_changed_coords_is_still_refused() -> None:
    # 4 of the reporter's 10 cases had different coordinates; the newer fix wins
    fresh = _pos(47.0, 8.0, OLDER)
    merged, _ = reconcile(_recorded(), fresh)
    assert merged["position_captured_at"] == NEWER
    assert merged["latitude"] == 48.1
    assert merged["longitude"] == 11.6


def test_a_newer_fresh_fix_wins() -> None:
    newer_still = "2026-12-21T06:30:00Z"
    fresh = _pos(50.0, 8.5, newer_still)
    merged, notes = reconcile(_recorded(), fresh)
    assert merged["position_captured_at"] == newer_still
    assert merged["latitude"] == 50.0
    assert merged["longitude"] == 8.5
    assert not any("position_captured_at" in n and "older" in n for n in notes)


def test_equal_times_change_nothing() -> None:
    fresh = _pos(50.0, 8.5, NEWER)
    merged, _ = reconcile(_recorded(), fresh)
    assert merged["latitude"] == 50.0
    assert merged["position_captured_at"] == NEWER


def test_no_recorded_coordinates_means_no_guard() -> None:
    # a recorded capture time with no pin cannot be kept; take the fresh fix
    prev = _pos(None, None, NEWER)
    fresh = _pos(47.0, 8.0, OLDER)
    merged, _ = reconcile(prev, fresh)
    assert merged["latitude"] == 47.0
    assert merged["position_captured_at"] == OLDER


def test_a_fresh_fix_without_a_stamp_is_untouched() -> None:
    fresh = _pos(47.0, 8.0, None)
    merged, notes = reconcile(_recorded(), fresh)
    assert merged["latitude"] == 47.0
    assert not any("position_captured_at" in n and "older" in n for n in notes)
