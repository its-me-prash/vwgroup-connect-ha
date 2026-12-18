# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2628 (joergk78, Passat B9) — a stale EU Data Act oil-service value must not
override a newer vw.de reading.

The EU-DA portal export freezes the maintenance interval until its continuous
export catches up; the vw.de maintenance body carries the car's real
``carCapturedTimestamp``. The merge now treats the service/oil interval group as
one reset event and lets the freshest per-field stamp win. A stamped vw.de
reading beats the unstamped portal value; an unstamped challenger never wins; an
EU-DA-only car keeps its value.

Synthetic values only — no VIN, user id, cookies or real telemetry.
"""
from __future__ import annotations

from custom_components.vag_connect.cariad._channel_merge import merge_channels
from custom_components.vag_connect.cariad.models import VehicleData

_PORTAL = "eu_data_act"
_LIVE = "website_authproxy"
_T_OLD = "2026-11-01T06:00:00Z"
_T_NEW = "2026-12-10T06:00:00Z"

_GROUP = (
    "service_km", "service_due_in_days", "service_due_at",
    "oil_service_km", "oil_service_due_in_days", "oil_service_at",
)


def _v(vals: dict, stamps: dict | None = None) -> VehicleData:
    return VehicleData(vin="V1", field_captured_ts=stamps or {}, **vals)


def test_stamped_vwde_supersedes_unstamped_portal() -> None:
    # The reported bug: portal shows the pre-reset "overdue" interval (unstamped),
    # vw.de shows the post-reset values with a real stamp.
    portal = _v({
        "service_km": 0, "service_due_in_days": -10, "service_due_at": -10,
        "oil_service_km": 0, "oil_service_due_in_days": -10, "oil_service_at": -10,
    })
    live = _v(
        {
            "service_km": 30000, "service_due_in_days": 365, "service_due_at": 365,
            "oil_service_km": 15000, "oil_service_due_in_days": 365,
            "oil_service_at": 365,
        },
        {f: _T_NEW for f in _GROUP},
    )
    m = merge_channels([(_PORTAL, portal), (_LIVE, live)])
    assert m.oil_service_due_in_days == 365
    assert m.service_due_in_days == 365
    assert m.oil_service_at == 365
    for f in _GROUP:
        assert m.field_sources[f] == _LIVE, f


def test_newer_portal_stamp_keeps_portal() -> None:
    portal = _v(
        {"oil_service_due_in_days": 200},
        {"oil_service_due_in_days": _T_NEW},
    )
    live = _v(
        {"oil_service_due_in_days": 50},
        {"oil_service_due_in_days": _T_OLD},
    )
    m = merge_channels([(_PORTAL, portal), (_LIVE, live)])
    assert m.oil_service_due_in_days == 200
    assert m.field_sources["oil_service_due_in_days"] == _PORTAL


def test_newer_live_stamp_wins_over_stamped_portal() -> None:
    portal = _v(
        {"oil_service_due_in_days": 200},
        {"oil_service_due_in_days": _T_OLD},
    )
    live = _v(
        {"oil_service_due_in_days": 365},
        {"oil_service_due_in_days": _T_NEW},
    )
    m = merge_channels([(_PORTAL, portal), (_LIVE, live)])
    assert m.oil_service_due_in_days == 365
    assert m.field_sources["oil_service_due_in_days"] == _LIVE


def test_unstamped_challenger_cannot_win() -> None:
    # Both unstamped: no evidence of freshness, the primary/batch owner stays.
    portal = _v({"oil_service_due_in_days": 200})
    live = _v({"oil_service_due_in_days": 50})
    m = merge_channels([(_PORTAL, portal), (_LIVE, live)])
    assert m.oil_service_due_in_days == 200
    assert m.field_sources["oil_service_due_in_days"] == _PORTAL


def test_eu_da_only_car_keeps_value() -> None:
    portal = _v({"oil_service_due_in_days": 120})
    m = merge_channels([(_PORTAL, portal)])
    assert m.oil_service_due_in_days == 120
    assert m.field_sources["oil_service_due_in_days"] == _PORTAL


def test_vwde_only_car_keeps_value() -> None:
    live = _v(
        {"oil_service_due_in_days": 120},
        {"oil_service_due_in_days": _T_NEW},
    )
    m = merge_channels([(_LIVE, live)])
    assert m.oil_service_due_in_days == 120
    assert m.field_sources["oil_service_due_in_days"] == _LIVE
