# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2072 (Mogsug, Tayron: EU Data Act portal + volkswagen.de) — when the portal
(a batch source) owns the odometer and a live channel reports a strictly HIGHER
reading within the #2054 plausibility ceiling, the live reading wins, even
without a capture time. Maintainer decision of 2026-12-01 (it reverses the
earlier "primary wins" rule for the odometer).

Ceiling: 800 km burst + 1500 km/day over the elapsed time between the two
sources' ``field_captured_ts["odometer_km"]`` when both parse; with a stamp
missing, the burst allowance only. Equal or lower never takes over.
"""
from __future__ import annotations

from custom_components.vag_connect.cariad._channel_merge import merge_channels
from custom_components.vag_connect.cariad.models import VehicleData

_PORTAL = "eu_data_act"
_LIVE = "website_authproxy"
_T_PORTAL = "2026-11-10T07:07:00Z"
_T_LIVE = "2026-11-11T15:07:00Z"


def _v(odo, ts=None, **kw) -> VehicleData:
    return VehicleData(
        vin="V1", odometer_km=odo,
        field_captured_ts={"odometer_km": ts} if ts else {}, **kw,
    )


def test_reporter_numbers_live_wins_with_stamps():
    m = merge_channels([
        (_PORTAL, _v(23974, _T_PORTAL)), (_LIVE, _v(24043, _T_LIVE)),
    ])
    assert m.odometer_km == 24043
    assert m.field_sources["odometer_km"] == _LIVE
    assert _LIVE in m.source_channel
    assert m.field_captured_ts["odometer_km"] == _T_LIVE


def test_live_higher_without_stamp_wins_within_burst():
    m = merge_channels([(_PORTAL, _v(23974)), (_LIVE, _v(24043))])
    assert m.odometer_km == 24043
    assert m.field_sources["odometer_km"] == _LIVE


def test_one_stamp_missing_uses_burst_only():
    m = merge_channels([
        (_PORTAL, _v(23974, _T_PORTAL)), (_LIVE, _v(24043)),
    ])
    assert m.odometer_km == 24043


def test_live_lower_portal_stays():
    m = merge_channels([(_PORTAL, _v(24043)), (_LIVE, _v(23974))])
    assert m.odometer_km == 24043
    assert m.field_sources["odometer_km"] == _PORTAL


def test_equal_unchanged():
    m = merge_channels([(_PORTAL, _v(24043)), (_LIVE, _v(24043))])
    assert m.odometer_km == 24043
    assert m.field_sources["odometer_km"] == _PORTAL


def test_beyond_burst_without_stamps_portal_stays():
    m = merge_channels([(_PORTAL, _v(23974)), (_LIVE, _v(23974 + 900))])
    assert m.odometer_km == 23974
    assert m.field_sources["odometer_km"] == _PORTAL


def test_beyond_burst_allowed_by_elapsed_days_with_stamps():
    # +2000 km over 2 days: ceiling 800 + 3000 -> live wins
    m = merge_channels([
        (_PORTAL, _v(10000, "2026-11-01T00:00:00Z")),
        (_LIVE, _v(12000, "2026-11-03T00:00:00Z")),
    ])
    assert m.odometer_km == 12000


def test_2054_style_jump_portal_stays():
    m = merge_channels([
        (_PORTAL, _v(26374, "2026-10-24T14:00:00Z")),
        (_LIVE, _v(100663, "2026-10-24T14:15:00Z")),
    ])
    assert m.odometer_km == 26374
    assert m.field_sources["odometer_km"] == _PORTAL


def test_live_only_car_unchanged():
    m = merge_channels([(_LIVE, _v(24043))])
    assert m.odometer_km == 24043
    assert m.field_sources["odometer_km"] == _LIVE


def test_live_primary_portal_higher_keeps_live():
    m = merge_channels([(_LIVE, _v(24043)), (_PORTAL, _v(24100))])
    assert m.odometer_km == 24043
    assert m.field_sources["odometer_km"] == _LIVE


def test_tibber_style_never_counts_as_live_does_not_take_over():
    from custom_components.vag_connect.cariad._channel_merge import (
        never_counts_as_live,
    )
    import custom_components.vag_connect.cariad._channel_merge as cm
    nm = next(iter(cm._GAP_FILL_ONLY_SOURCES))
    assert never_counts_as_live(nm)
    m = merge_channels([(_PORTAL, _v(23974)), (nm, _v(24043))])
    assert m.odometer_km == 23974
