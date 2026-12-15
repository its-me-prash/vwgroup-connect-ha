# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2367 read side — departure-timer times from climatisationTimersStatus.

Newer PPE/MEB firmwares report departure timers only under
``climatisationTimersStatus`` (two shapes, two parent blocks), so the legacy
``departureTimersStatus`` loop left ``departure_timer_N_time`` null:

* @janborc (Audi Q6 e-tron) — ``departureTimers.climatisationTimersStatus`` with
  a recurringTimer (local ``targetTime``) and a singleTimer (UTC ``...Z``), ids
  1 and 3 (not contiguous).
* @bzykcar (Audi RS e-tron GT) — ``climatisationTimers.climatisationTimersStatus``
  with singleTimers in local ``*Local`` form.

READ-ONLY: this only populates the diagnostic sensor; no car write, and the
settable timer entity is untouched.
"""
from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.vag_connect.cariad.api.vw_eu import (
    VWEUClient,
    _departure_timer_time_of_day,
)


def _parse(raw: dict) -> Any:
    return VWEUClient.__new__(VWEUClient)._parse_status("VIN", raw, parking={})


def _env(parent: str, timers: list[dict]) -> dict:
    return {parent: {"climatisationTimersStatus": {"value": {"timers": timers}}}}


@pytest.fixture
def _berlin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin HA's default time zone so the UTC→local conversion is deterministic."""
    from homeassistant.util import dt as dt_util

    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", ZoneInfo("Europe/Berlin"))


# ── @janborc Q6: departureTimers parent, recurring + UTC single, ids 1 & 3 ───

def test_q6_recurring_target_time_local(_berlin: None) -> None:
    raw = _env("departureTimers", [
        {"id": 1, "enabled": True, "recurringTimer": {
            "startTime": "05:00", "targetTime": "07:30",
            "recurringOn": {"mondays": True},
        }},
    ])
    d = _parse(raw)
    assert d.departure_timer_1_time == "07:30"   # target, not start
    assert d.departure_timer_1_enabled is True


def test_q6_single_utc_converted_to_local(_berlin: None) -> None:
    # 06:30Z in December Berlin (UTC+1) → 07:30 local, NOT the raw 06:30.
    raw = _env("departureTimers", [
        {"id": 3, "enabled": False, "singleTimer": {
            "startDateTime": "2026-12-14T05:30:00Z",
            "targetDateTime": "2026-12-14T06:30:00Z",
        }},
    ])
    d = _parse(raw)
    assert d.departure_timer_3_time == "07:30"
    assert d.departure_timer_3_enabled is False


def test_q6_noncontiguous_ids_leave_timer_2_null(_berlin: None) -> None:
    raw = _env("departureTimers", [
        {"id": 1, "enabled": True, "recurringTimer": {"targetTime": "07:30"}},
        {"id": 3, "enabled": False, "singleTimer": {
            "targetDateTime": "2026-12-14T06:30:00Z"}},
    ])
    d = _parse(raw)
    assert d.departure_timer_1_time == "07:30"
    assert d.departure_timer_2_time is None      # id 2 absent → untouched
    assert d.departure_timer_3_time == "07:30"


# ── @bzykcar RS e-tron GT: climatisationTimers parent, *Local single ─────────

def test_rsetron_single_local(_berlin: None) -> None:
    raw = _env("climatisationTimers", [
        {"id": 1, "enabled": False, "singleTimer": {
            "startDateTimeLocal": "2026-12-14T07:30:00",
            "targetDateTimeLocal": "2026-12-14T07:30:00",
        }},
        {"id": 2, "enabled": True, "singleTimer": {
            "targetDateTimeLocal": "2026-12-03T12:00:00"}},
    ])
    d = _parse(raw)
    assert d.departure_timer_1_time == "07:30"
    assert d.departure_timer_2_time == "12:00"
    assert d.departure_timer_2_enabled is True


# ── the legacy shape still wins when present ─────────────────────────────────

def test_legacy_departure_timers_status_unchanged() -> None:
    raw = {
        "departureTimers": {
            "departureTimersStatus": {"value": {"timers": [
                {"enabled": True, "departureTime": {"time": "06:15"}},
            ]}},
            # a climatisation list is also present, but must NOT override the
            # legacy per-timer fill.
            "climatisationTimersStatus": {"value": {"timers": [
                {"id": 1, "enabled": False, "recurringTimer": {"targetTime": "23:00"}},
            ]}},
        }
    }
    d = _parse(raw)
    assert d.departure_timer_1_time == "06:15"    # legacy wins
    assert d.departure_timer_1_enabled is True


# ── helper ───────────────────────────────────────────────────────────────────

def test_helper_prefers_target_over_start(_berlin: None) -> None:
    assert _departure_timer_time_of_day(
        {"recurringTimer": {"startTime": "05:00", "targetTime": "07:30"}}
    ) == "07:30"


def test_helper_local_single_takes_time_of_day() -> None:
    assert _departure_timer_time_of_day(
        {"singleTimer": {"targetDateTimeLocal": "2026-12-14T07:30:00"}}
    ) == "07:30"


@pytest.mark.parametrize("timer", [
    {},
    {"recurringTimer": {"targetTime": "nonsense"}},
    {"singleTimer": {"targetDateTime": "not-a-date"}},
    {"recurringTimer": "x"},
])
def test_helper_returns_none_on_junk(timer: dict) -> None:
    assert _departure_timer_time_of_day(timer) is None
