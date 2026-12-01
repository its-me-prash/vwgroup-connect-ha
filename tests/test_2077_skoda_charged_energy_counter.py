# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2077 — the Škoda total charged energy is counted from the sessions.

The charging-statistics answer only covers the last 90 days, so a sum over it
is not a lifetime figure, and the total sensor (TOTAL_INCREASING, never allowed
to fall) would rise once and then stall. Instead each finished session is added
once, keyed by its session id, and the count is kept across polls and restarts.
The entries below have the live shape of the capture in the issue (display
strings with a no-break space, ``details.sessionId``, ``isActiveSession``).
"""
from __future__ import annotations

import math

from custom_components.vag_connect.cariad.api.skoda import (
    SkodaClient,
    _CHARGE_LEDGER_MAX_KEYS,
    fold_charging_sessions,
)
from custom_components.vag_connect.coordinator import _charge_ledger_snapshot

VIN = "TMBJTEST0000000001"


def _entry(sid: str | None, kwh: str, *, active: bool = False,
           start: str = "05/11/2024, 19:33", end: str = "06/11/2024, 05:28") -> dict:
    details = {
        "formattedChargingStartTime": start,
        "formattedChargingEndTime": end,
        "chargingPowerType": "AC",
        "isActiveSession": active,
    }
    if sid is not None:
        details["sessionId"] = sid
    return {"id": "token", "primaryValue": kwh, "secondaryValue": "2h 11min",
            "details": details}


def test_the_first_answer_counts_every_finished_session() -> None:
    ledger, added = fold_charging_sessions(None, [
        _entry("s3", "~ 16 kWh"), _entry("s2", "~ 24 kWh"), _entry("s1", "~ 2 kWh"),
    ])
    assert added == 3
    assert ledger["total_kwh"] == 42.0


def test_the_same_answer_again_adds_nothing() -> None:
    entries = [_entry("s2", "~ 24 kWh"), _entry("s1", "~ 2 kWh")]
    ledger, _ = fold_charging_sessions(None, entries)
    again, added = fold_charging_sessions(ledger, entries)
    assert added == 0
    assert again["total_kwh"] == 26.0


def test_a_new_session_adds_its_energy_once() -> None:
    ledger, _ = fold_charging_sessions(None, [_entry("s1", "~ 2 kWh")])
    ledger, added = fold_charging_sessions(ledger, [_entry("s2", "~ 30 kWh"), _entry("s1", "~ 2 kWh")])
    assert added == 1
    assert ledger["total_kwh"] == 32.0


def test_a_running_session_counts_only_once_it_is_finished() -> None:
    ledger, added = fold_charging_sessions(None, [_entry("s1", "~ 5 kWh", active=True)])
    assert added == 0
    assert ledger["seen"] == []
    ledger, added = fold_charging_sessions(ledger, [_entry("s1", "~ 21 kWh")])
    assert added == 1
    assert ledger["total_kwh"] == 21.0


def test_an_unreadable_energy_is_left_for_later() -> None:
    """Three digits after a separator are not guessed (#2077 reader rule)."""
    ledger, added = fold_charging_sessions(None, [_entry("s1", "~ 1,234 kWh")])
    assert added == 0 and ledger["seen"] == []


def test_without_a_session_id_the_session_texts_are_the_key() -> None:
    e = _entry(None, "~ 7 kWh")
    ledger, added = fold_charging_sessions(None, [e])
    assert added == 1
    _, added = fold_charging_sessions(ledger, [e])
    assert added == 0
    # Without session id and without start/end text there is no stable key.
    bare = {"primaryValue": "~ 7 kWh", "details": {"chargingPowerType": "AC"}}
    _, added = fold_charging_sessions(None, [bare])
    assert added == 0


def test_a_broken_saved_ledger_starts_from_zero() -> None:
    for junk in ({"total_kwh": float("nan"), "seen": "x"}, {"total_kwh": -5},
                 {"total_kwh": True, "seen": [1, None]}, "junk", None):
        ledger, added = fold_charging_sessions(junk, [_entry("s1", "~ 3 kWh")])
        assert added == 1
        assert ledger["total_kwh"] == 3.0
        assert math.isfinite(ledger["total_kwh"])


def test_the_key_list_keeps_the_newest_keys() -> None:
    old = {"total_kwh": 1.0, "seen": [f"sid:old{i}" for i in range(_CHARGE_LEDGER_MAX_KEYS)]}
    ledger, added = fold_charging_sessions(old, [_entry("new", "~ 4 kWh")])
    assert added == 1
    assert len(ledger["seen"]) == _CHARGE_LEDGER_MAX_KEYS
    assert ledger["seen"][-1] == "sid:new"
    assert "sid:old0" not in ledger["seen"]


# ── the client and the restart ───────────────────────────────────────────────


def _client() -> SkodaClient:
    c = SkodaClient.__new__(SkodaClient)
    c._charge_ledger = {}
    return c


def test_no_total_before_a_session_was_counted() -> None:
    c = _client()
    assert c.charging_total_kwh(VIN) is None
    c._fold_charging_total(VIN, [_entry("s1", "~ 5 kWh", active=True)])
    assert c.charging_total_kwh(VIN) is None
    c._fold_charging_total(VIN, [_entry("s1", "~ 9 kWh")])
    assert c.charging_total_kwh(VIN) == 9.0


def test_a_restart_does_not_count_the_window_again() -> None:
    window = [_entry("s2", "~ 24 kWh"), _entry("s1", "~ 16 kWh")]
    before = _client()
    before._fold_charging_total(VIN, window)
    saved = _charge_ledger_snapshot(before)

    after = _client()
    assert after.restore_charge_ledger(saved) == 1
    after._fold_charging_total(VIN, window)
    assert after.charging_total_kwh(VIN) == 40.0
    after._fold_charging_total(VIN, [_entry("s3", "~ 10 kWh"), *window])
    assert after.charging_total_kwh(VIN) == 50.0


def test_restore_is_defensive_and_the_live_count_wins() -> None:
    c = _client()
    assert c.restore_charge_ledger(None) == 0
    assert c.restore_charge_ledger({VIN: "junk", 5: {}}) == 0
    c._fold_charging_total(VIN, [_entry("live", "~ 1 kWh")])
    assert c.restore_charge_ledger({VIN: {"total_kwh": 99.0, "seen": ["sid:x"]}}) == 0
    assert c.charging_total_kwh(VIN) == 1.0


def test_the_snapshot_never_breaks_the_vehicle_cache() -> None:
    class _NoLedger:
        pass

    class _Broken:
        def export_charge_ledger(self) -> dict:
            raise RuntimeError("boom")

    assert _charge_ledger_snapshot(None) == {}
    assert _charge_ledger_snapshot(_NoLedger()) == {}
    assert _charge_ledger_snapshot(_Broken()) == {}


# ── review findings ─────────────────────────────────────────────────────────


def test_a_non_finite_or_impossible_session_is_not_added() -> None:
    import json

    nan_entry = json.loads('{"primaryValue": {"value": NaN, "unit": "kWh"},'
                           ' "details": {"sessionId": "n", "isActiveSession": false}}')
    huge = {"primaryValue": {"value": 1e9, "unit": "kWh"},
            "details": {"sessionId": "h", "isActiveSession": False}}
    ledger, added = fold_charging_sessions(None, [nan_entry, huge, _entry("ok", "~ 12 kWh")])
    assert added == 1
    assert ledger["total_kwh"] == 12.0


def test_the_legacy_history_total_does_not_write_over_the_count() -> None:
    from custom_components.vag_connect.coordinator import _history_fields_for

    parsed = {"total_charged_energy_kwh": 800.0, "last_charging_session_kwh": 12.0}
    assert _history_fields_for(_client(), parsed) == {"last_charging_session_kwh": 12.0}
    assert _history_fields_for(object(), parsed) == parsed


def test_a_late_save_without_a_client_keeps_the_stored_count() -> None:
    from types import SimpleNamespace

    from custom_components.vag_connect.coordinator import VagConnectCoordinator

    live = _client()
    live._fold_charging_total(VIN, [_entry("s1", "~ 9 kWh")])
    coord = SimpleNamespace(_cariad_client=live)
    first = VagConnectCoordinator._charge_ledger_for_cache(coord)  # type: ignore[arg-type]
    assert first[VIN]["total_kwh"] == 9.0
    coord._cariad_client = None  # shut down before the debounced save ran
    assert VagConnectCoordinator._charge_ledger_for_cache(coord) == first  # type: ignore[arg-type]
