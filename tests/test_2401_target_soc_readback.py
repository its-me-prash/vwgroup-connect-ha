# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2401 (@HWE70) — charging target read-back confirmation.

On PPE Audis (Q4 e-tron, 2026) the CARIAD BFF 200-accepts a ``charging/settings``
PUT and silently discards it ~half the time: a later capture carries the OLD
value (@HWE70 measured a fresh ``carCapturedTimestamp`` with an unchanged
``targetSOC_pct``). A settings PUT has no ``requests`` entry, so the
pendingrequests poll can't see it. ``_confirm_charging_setting`` reads the stored
value back and:
  * returns when the value reaches the written target,
  * raises on @HWE70's exact signature (a fresh capture still carrying the old
    value),
  * returns silently when it cannot prove a discard — never a false failure.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from custom_components.vag_connect.cariad.api import vw_eu as _vw
from custom_components.vag_connect.cariad.api.vw_eu import (
    VWEUClient,
    _iso_z_to_dt,
    _settings_value_matches,
)
from custom_components.vag_connect.cariad.exceptions import VehicleCommandError

_T0 = "2026-12-12T20:37:11Z"   # @HWE70's measured capture times
_T1 = "2026-12-12T20:55:29Z"   # 18 min later — a genuine fresh capture


def _settings(target: Any, ts: str | None = _T0) -> dict:
    """A selectivestatus?jobs=charging envelope with the given stored target."""
    value: dict[str, Any] = {"targetSOC_pct": target}
    if ts is not None:
        value["carCapturedTimestamp"] = ts
    return {"charging": {"chargingSettings": {"value": value}}}


def _client(responses: list[Any]) -> VWEUClient:
    """A VWEUClient whose ``_get`` yields the queued responses (dict → returned,
    Exception → raised); the last entry repeats once the queue drains."""
    c = VWEUClient.__new__(VWEUClient)
    c._base_for_vin = lambda vin: "https://b"  # type: ignore[method-assign]
    queue = list(responses)

    async def _fake_get(url: str, params: Any = None) -> Any:
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    c._get = _fake_get  # type: ignore[method-assign]
    return c


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _instant(_s: float) -> None:
        return None

    monkeypatch.setattr(_vw.asyncio, "sleep", _instant)


def _confirm(c: VWEUClient) -> None:
    asyncio.run(c._confirm_charging_setting("VIN", "targetSOC_pct", 80, "set_target_soc"))


# ── confirmed landing ────────────────────────────────────────────────────────

def test_value_already_at_target_confirms() -> None:
    _confirm(_client([_settings(80)]))  # first read matches → no raise


def test_value_reaches_target_after_propagation() -> None:
    _confirm(_client([_settings(70), _settings(80)]))  # old → new, OK


def test_string_valued_readback_is_int_tolerant() -> None:
    _confirm(_client([_settings("80")]))  # "80" == 80


# ── confirmed discard: @HWE70's signature ───────────────────────────────────

def test_fresh_capture_with_old_value_raises() -> None:
    c = _client([_settings(70, ts=_T0), _settings(70, ts=_T1)])
    with pytest.raises(VehicleCommandError):
        _confirm(c)


# ── never a false failure ────────────────────────────────────────────────────

def test_old_value_without_fresh_capture_stays_silent() -> None:
    # Same timestamp every read: can't prove a discard → no raise (propagation
    # lag on a genuinely-applied write must not be reported as a failure).
    _confirm(_client([_settings(70, ts=_T0)]))


def test_unreadable_get_stays_silent() -> None:
    _confirm(_client([RuntimeError("network")]))  # GET error → silent


def test_absent_field_stays_silent() -> None:
    _confirm(_client([{"charging": {}}]))  # no chargingSettings → silent


def test_fresh_capture_but_field_absent_does_not_raise() -> None:
    # Timestamp advances but the field itself is missing: can't conclude discard.
    c = _client([
        {"charging": {"chargingSettings": {"value": {"carCapturedTimestamp": _T0}}}},
        {"charging": {"chargingSettings": {"value": {"carCapturedTimestamp": _T1}}}},
    ])
    _confirm(c)  # no raise


# ── the setter wires the confirm in (BFF path) ──────────────────────────────

def test_command_set_target_soc_confirms_on_bff_path() -> None:
    c = VWEUClient.__new__(VWEUClient)
    c._mbb_command_target = lambda: None  # type: ignore[method-assign]
    seen: dict[str, Any] = {}

    async def _put(*a: Any, **k: Any) -> None:
        seen["put"] = k.get("command_name") or (a[4] if len(a) > 4 else None)

    async def _confirm_m(vin: str, field: str, expected: Any, name: str) -> None:
        seen["confirm"] = (field, expected)

    c._settings_put_with_fallback = _put  # type: ignore[method-assign]
    c._confirm_charging_setting = _confirm_m  # type: ignore[method-assign]
    asyncio.run(c.command_set_target_soc("VIN", 80))
    assert seen["confirm"] == ("targetSOC_pct", 80)


# ── helpers ──────────────────────────────────────────────────────────────────

def test_iso_z_parses_and_orders() -> None:
    assert _iso_z_to_dt(_T1) > _iso_z_to_dt(_T0)  # type: ignore[operator]


@pytest.mark.parametrize("bad", [None, "", "not-a-date", 123])
def test_iso_z_rejects_junk(bad: Any) -> None:
    assert _iso_z_to_dt(bad) is None


@pytest.mark.parametrize(
    ("got", "expected", "match"),
    [(80, 80, True), ("80", 80, True), (70, 80, False), (None, 80, False)],
)
def test_settings_value_matches(got: Any, expected: Any, match: bool) -> None:
    assert _settings_value_matches(got, expected) is match
