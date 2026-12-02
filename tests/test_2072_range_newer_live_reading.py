# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2072 (Mogsug, Tayron) — a combustion car's main range follows a newer
volkswagen.de reading over the portal's (EU Data Act) value.

The portal delivers ``range_km`` with every dataset, so the gap-fill and the
#2228/#2238 rules never replaced it. Rule at the end of reconcile(): the live
combustion (or total) range replaces the portal's non-zero main range when its
own capture time is not in the future and EITHER the portal range has no time of
its own (none, borrowed, unparsable, in the future: maintainer decision, the
live reading wins) OR both have their own and the live one is strictly newer.
Never writes 0, never touches a car with high-voltage battery evidence.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any

from custom_components.vag_connect.cariad._channel_merge import merge_channels
from custom_components.vag_connect.cariad.auth._eu_data_act import (
    _walk_fields,
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.cariad.vehicle_cache import reconcile

VIN = "WVWZZZ00000000001"
PORTAL = "eu_data_act"
LIVE = "website_authproxy"

T_PORTAL_28 = "2026-11-27T08:11:59+00:00"
T_LIVE_28 = "2026-11-28T12:46:04+00:00"
T_PORTAL_RESTART = "2026-11-28T12:45:59+00:00"
T_LIVE_29 = "2026-11-28T23:21:58+00:00"


def _portal(
    rng: int | None = 700, ts: str | None = T_PORTAL_28, own: bool | None = True,
    **kw: Any,
) -> VehicleData:
    d = VehicleData(vin=VIN, range_km=rng, total_range_km=rng, **kw)
    if ts is not None:
        d.field_captured_ts["range_km"] = ts
    if own is not None and ts is not None:
        d.field_captured_inherited["range_km"] = not own
    return d


def _live(
    comb: int | None = 690, ts: str | None = T_LIVE_28, fuel: int = 92, **kw: Any,
) -> VehicleData:
    d = VehicleData(vin=VIN, fuel_level=fuel, combustion_range_km=comb, **kw)
    if ts is not None:
        d.field_captured_ts["combustion_range_km"] = ts
    return d


def _stored(**kw: object) -> dict[str, Any]:
    base: dict[str, Any] = {
        "vin": VIN, "range_km": 700, "total_range_km": 700, "fuel_level": 92,
        "has_battery": False, "has_combustion": True,
        "field_sources": {"range_km": PORTAL, "total_range_km": PORTAL},
    }
    base.update(kw)
    return base


def _poll(
    previous: dict[str, Any], *pairs: tuple[str, VehicleData],
) -> tuple[dict[str, Any], list[str]]:
    return reconcile(previous, asdict(merge_channels(list(pairs))))


def _both(
    portal: VehicleData, live: VehicleData, previous: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    return _poll(previous or _stored(), (PORTAL, portal), (LIVE, live))


# --- positive: the reporter's numbers ----------------------------------------

def test_28_nov_live_690_newer_than_portal_700() -> None:
    out, notes = _both(_portal(), _live())
    assert out["range_km"] == 690
    assert out["field_sources"]["range_km"] == LIVE
    assert out["field_captured_ts"]["range_km"] == T_LIVE_28
    assert LIVE in out["source_channel"]
    assert any("#2072" in n for n in notes)
    assert "range_km" not in (out.get("field_carried_since") or {})
    assert out["total_range_km"] == 700
    assert out["field_sources"]["total_range_km"] == PORTAL


def test_restart_case_five_seconds_newer_wins() -> None:
    out, _ = _both(
        _portal(690, T_PORTAL_RESTART), _live(690, "2026-11-28T12:46:04+00:00"),
        _stored(range_km=690),
    )
    assert out["range_km"] == 690
    assert out["field_sources"]["range_km"] == LIVE


def test_same_result_with_either_read_order() -> None:
    a, _ = _poll(_stored(), (PORTAL, _portal()), (LIVE, _live()))
    b, _ = _poll(_stored(), (LIVE, _live()), (PORTAL, _portal()))
    assert a["range_km"] == b["range_km"] == 690
    assert a["field_sources"]["range_km"] == b["field_sources"]["range_km"] == LIVE


# --- maintainer decision: portal time not its own -> live wins ----------------

def test_29_nov_portal_without_capture_time_loses_to_live() -> None:
    out, notes = _both(_portal(590, None), _live(530, T_LIVE_29, 70))
    assert out["range_km"] == 530
    assert out["field_sources"]["range_km"] == LIVE
    assert any("#2072" in n for n in notes)


def test_borrowed_portal_stamp_loses_to_live() -> None:
    out, _ = _both(_portal(own=False), _live(690, "2026-11-20T00:00:00+00:00"))
    assert out["range_km"] == 690


def test_portal_stamp_without_mark_loses_to_live() -> None:
    out, _ = _both(_portal(own=None), _live())
    assert out["range_km"] == 690


def test_unparsable_or_future_portal_stamp_loses_to_live() -> None:
    out, _ = _both(_portal(ts="not-a-time"), _live())
    assert out["range_km"] == 690
    future = (datetime.now(tz=timezone.utc) + timedelta(days=3)).isoformat()
    out, _ = _both(_portal(ts=future), _live())
    assert out["range_km"] == 690


# --- boundary and negatives ---------------------------------------------------

def test_equal_stamps_keep_the_portal() -> None:
    out, _ = _both(_portal(ts=T_LIVE_28), _live())
    assert out["range_km"] == 700
    assert out["field_sources"]["range_km"] == PORTAL


def test_portal_own_and_newer_keeps_the_portal() -> None:
    out, _ = _both(_portal(700, "2026-11-28T13:00:00+00:00"), _live())
    assert out["range_km"] == 700
    assert out["field_sources"]["range_km"] == PORTAL


def test_live_without_stamp_never_replaces() -> None:
    out, _ = _both(_portal(ts=None), _live(ts=None))
    assert out["range_km"] == 700
    assert out["field_sources"]["range_km"] == PORTAL


def test_live_stamp_in_the_future_or_unparsable_never_replaces() -> None:
    future = (datetime.now(tz=timezone.utc) + timedelta(days=3)).isoformat()
    out, _ = _both(_portal(), _live(ts=future))
    assert out["range_km"] == 700
    out, _ = _both(_portal(), _live(ts="garbage"))
    assert out["range_km"] == 700


def test_live_source_that_never_counts_as_live_is_ignored() -> None:
    out, _ = _poll(_stored(), (PORTAL, _portal()), ("tibber", _live()))
    assert out["range_km"] == 700
    assert out["field_sources"]["range_km"] == PORTAL


def test_zero_or_missing_live_range_is_never_taken() -> None:
    out, _ = _both(_portal(), _live(0))
    assert out["range_km"] == 700
    out, _ = _both(_portal(), _live(None))
    assert out["range_km"] == 700


def test_live_range_only_in_the_stored_snapshot_is_not_used() -> None:
    # The stored live reading would win on its own (own, newer time, live
    # owner), so only the "delivered by this poll" rule keeps the portal value.
    stored = _stored(
        combustion_range_km=690,
        field_sources={"range_km": PORTAL, "total_range_km": PORTAL,
                       "combustion_range_km": LIVE},
        field_captured_ts={"combustion_range_km": T_LIVE_28},
    )
    out, _ = _poll(stored, (PORTAL, _portal()), (LIVE, _live(None, None)))
    assert out["range_km"] == 700


def test_portal_zero_still_goes_through_the_old_rule() -> None:
    out, notes = _both(_portal(0, None), _live(690, None))
    assert out["range_km"] == 690
    assert any("range_km was 0" in n for n in notes)


# --- high-voltage evidence: untouched -----------------------------------------

def test_battery_in_this_poll_blocks_the_rule() -> None:
    out, _ = _both(_portal(battery_soc=50, has_battery=True), _live())
    assert out["range_km"] == 700


def test_hybrid_in_the_stored_snapshot_blocks_the_rule() -> None:
    out, _ = _both(_portal(), _live(), _stored(is_hybrid=True))
    assert out["range_km"] == 700
    out, _ = _both(_portal(), _live(), _stored(has_battery=True))
    assert out["range_km"] == 700


# --- the mapper marks the portal range's own time ------------------------------

def _mapped(item: dict[str, str]) -> VehicleData:
    ts: dict[str, float] = {}
    syn: dict[str, set[str]] = {}
    inh: set[str] = set()
    flat = _walk_fields({"data": [item]}, ts, syn, {}, {}, None, inh, set())
    return map_dataset_to_vehicle_data(
        flat, VehicleData(vin="X"), ts, syn, {}, {}, inh, set()
    )


def test_mapper_marks_an_own_range_time_and_leaves_the_stamp_alone() -> None:
    own = _mapped({"dataFieldName": "range", "value": "700",
                   "timestampUtc": "2026-11-27T08:11:59Z"})
    assert own.range_km == 700
    assert own.field_captured_inherited.get("range_km") is False
    assert "range_km" in own.field_captured_ts
    bare = _mapped({"dataFieldName": "range", "value": "700"})
    assert "range_km" not in bare.field_captured_inherited
    assert "range_km" not in bare.field_captured_ts


def test_a_newer_portal_total_range_is_not_a_live_reading() -> None:
    """A batch-owned candidate never replaces the portal's own headline."""
    portal = _portal()
    portal.total_range_km = 740
    portal.field_captured_ts["total_range_km"] = "2026-11-28T20:00:00+00:00"
    out, _ = _poll(_stored(), (PORTAL, portal))
    assert out["range_km"] == 700
    assert out["field_sources"]["range_km"] == PORTAL
