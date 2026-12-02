# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#1917 (@tdrieshof, @InfObject) — judge ``last_seen_at`` by its recorded owner.

The stale verdict used to take ``min(stamp age, last_seen_at age)`` whenever any
live channel had contributed ANY value. A portal car whose live channel sent only
master data (a model name) then read the portal's ``last_seen_at`` as live. The
merge already records which channel owns ``last_seen_at``
(``field_sources["last_seen_at"]``), so the verdict now asks that, and
``reconcile`` keeps the owner together with a carried or kept value.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from custom_components.vag_connect.cariad.vehicle_cache import reconcile
from custom_components.vag_connect.coordinator import _capture_age_s

H = 3600.0
PORTAL = "eu_data_act"
LIVE = "website_authproxy"


def _ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _near(actual: float | None, expected_hours: float, tol_h: float = 0.3) -> bool:
    return actual is not None and abs(actual - expected_hours * H) < tol_h * H


def _car(owner, *, seen_h=22, stamp_h=47, channel=f"{PORTAL}+{LIVE}") -> dict:
    data = {
        "source_channel": channel,
        "last_seen_at": _ago(seen_h),
        "field_captured_ts": {"battery_soc": _ago(stamp_h)},
    }
    if owner is not None:
        data["field_sources"] = {"last_seen_at": owner}
    return data


class TestTheVerdictReadsTheOwner:
    def test_portal_owner_beside_a_master_data_only_live_channel(self) -> None:
        age = _capture_age_s(_car(PORTAL))
        assert _near(age, 47), f"portal clock must not read as live, got {age}"

    def test_live_owner_newer_than_the_stamps_takes_the_min(self) -> None:
        age = _capture_age_s(_car(LIVE, seen_h=16.3, stamp_h=82.5))
        assert _near(age, 16.3), f"live owner: fresher clock wins, got {age}"

    def test_live_owner_older_than_the_stamp_keeps_the_stamp(self) -> None:
        age = _capture_age_s(_car(LIVE, seen_h=30, stamp_h=1))
        assert _near(age, 1), f"got {age}"

    def test_no_owner_falls_back_to_the_proxy_live(self) -> None:
        age = _capture_age_s(_car(None))
        assert _near(age, 22), f"no owner + live contributor: old behaviour, got {age}"

    def test_no_owner_falls_back_to_the_proxy_batch_only(self) -> None:
        age = _capture_age_s(_car(None, channel=PORTAL))
        assert _near(age, 47), f"got {age}"

    def test_blank_owner_counts_as_missing(self) -> None:
        for blank in ("", "  ", 42, None, ["x"]):
            data = _car("x")
            data["field_sources"] = {"last_seen_at": blank}
            assert _near(_capture_age_s(data), 22), repr(blank)
            data["source_channel"] = PORTAL
            assert _near(_capture_age_s(data), 47), repr(blank)

    def test_a_held_owner_is_not_live(self) -> None:
        assert _near(_capture_age_s(_car("drivepulse")), 47)

    def test_a_gap_fill_only_owner_is_not_live(self) -> None:
        assert _near(_capture_age_s(_car("tibber")), 47)

    def test_the_other_batch_spelling_is_batch_too(self) -> None:
        assert _near(_capture_age_s(_car("data_act_portal")), 47)

    def test_owner_wins_over_the_contributor_proxy_both_ways(self) -> None:
        # batch-only channel set, but a live owner recorded: the owner decides
        age = _capture_age_s(_car(LIVE, channel=PORTAL))
        assert _near(age, 22), f"got {age}"


class TestReconcileKeepsValueAndOwnerTogether:
    def test_kept_newer_recorded_value_keeps_its_portal_owner(self) -> None:
        previous = {"vin": "X", "last_seen_at": _ago(22),
                    "field_sources": {"last_seen_at": PORTAL}}
        fresh = {"vin": "X", "last_seen_at": _ago(30),
                 "source_channel": f"{PORTAL}+{LIVE}",
                 "field_sources": {"last_seen_at": LIVE}}
        merged, _ = reconcile(previous, fresh)
        assert merged["last_seen_at"] == previous["last_seen_at"]
        assert merged["field_sources"]["last_seen_at"] == PORTAL
        merged.update(source_channel=f"{PORTAL}+{LIVE}",
                      field_captured_ts={"battery_soc": _ago(47)})
        assert _near(_capture_age_s(merged), 47)
        # the poll's own map was not mutated
        assert fresh["field_sources"]["last_seen_at"] == LIVE

    def test_swapped_sources_keep_the_live_owner_and_min_applies(self) -> None:
        previous = {"vin": "X", "last_seen_at": _ago(22),
                    "field_sources": {"last_seen_at": LIVE}}
        fresh = {"vin": "X", "last_seen_at": _ago(30),
                 "source_channel": f"{PORTAL}+{LIVE}",
                 "field_sources": {"last_seen_at": PORTAL}}
        merged, _ = reconcile(previous, fresh)
        assert merged["field_sources"]["last_seen_at"] == LIVE
        merged.update(source_channel=f"{PORTAL}+{LIVE}",
                      field_captured_ts={"battery_soc": _ago(47)})
        assert _near(_capture_age_s(merged), 22)

    def test_a_silent_recorded_owner_is_not_written_back(self) -> None:
        """Review finding: the connectivity status counts field_sources
        entries, so a channel that sent nothing in this poll must not get the
        kept value's entry. The entry is removed instead (the fresh owner
        describes a different value), and the verdict uses the proxy."""
        previous = {"vin": "X", "last_seen_at": _ago(22),
                    "field_sources": {"last_seen_at": LIVE}}
        fresh = {"vin": "X", "last_seen_at": _ago(30), "source_channel": PORTAL,
                 "field_sources": {"last_seen_at": PORTAL, "model": PORTAL}}
        merged, _ = reconcile(previous, fresh)
        assert merged["last_seen_at"] == previous["last_seen_at"]
        assert "last_seen_at" not in merged["field_sources"]
        assert LIVE not in merged["field_sources"].values()

    def test_a_carried_value_of_a_silent_owner_gets_no_owner(self) -> None:
        previous = {"vin": "X", "last_seen_at": _ago(22),
                    "field_sources": {"last_seen_at": LIVE}}
        fresh = {"vin": "X", "source_channel": PORTAL,
                 "field_sources": {"model": PORTAL}}
        merged, _ = reconcile(previous, fresh)
        assert merged["last_seen_at"] == previous["last_seen_at"]
        assert "last_seen_at" not in merged["field_sources"]

    def test_kept_value_without_a_recorded_owner_drops_the_fresh_owner(self) -> None:
        previous = {"vin": "X", "last_seen_at": _ago(22)}
        fresh = {"vin": "X", "last_seen_at": _ago(30),
                 "field_sources": {"last_seen_at": LIVE, "model": LIVE}}
        merged, _ = reconcile(previous, fresh)
        assert merged["last_seen_at"] == previous["last_seen_at"]
        assert "last_seen_at" not in merged["field_sources"]
        assert merged["field_sources"]["model"] == LIVE

    def test_two_polls_a_carried_value_keeps_its_portal_owner(self) -> None:
        poll1 = {
            "vin": "X", "last_seen_at": _ago(22), "source_channel": PORTAL,
            "field_sources": {"last_seen_at": PORTAL},
            "field_captured_ts": {"battery_soc": _ago(47)},
        }
        first, _ = reconcile(None, poll1)
        assert _near(_capture_age_s(first), 47)
        poll2 = {
            "vin": "X", "last_seen_at": None,
            "source_channel": f"{PORTAL}+{LIVE}",
            "field_sources": {"model": LIVE},
            "field_captured_ts": {"battery_soc": _ago(47)},
            "model": "Q6 e-tron",
        }
        second, _ = reconcile(first, poll2)
        assert second["last_seen_at"] == poll1["last_seen_at"]
        assert second["field_sources"]["last_seen_at"] == PORTAL
        assert second["field_sources"]["model"] == LIVE
        assert _near(_capture_age_s(second), 47), _capture_age_s(second)

    def test_carried_value_without_a_previous_owner_gets_none(self) -> None:
        previous = {"vin": "X", "last_seen_at": _ago(22)}
        fresh = {"vin": "X", "last_seen_at": None,
                 "field_sources": {"last_seen_at": LIVE}}
        merged, _ = reconcile(previous, fresh)
        assert merged["last_seen_at"] == previous["last_seen_at"]
        assert "last_seen_at" not in merged.get("field_sources", {})
