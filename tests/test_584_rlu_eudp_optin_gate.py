# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#584 / #2835 / #2837 — the EU-DP opt-in gate also guards lock/unlock.

The #1766/#2835 gate (``_eudp_command_refused``) keeps an S-PIN command off the
EU-DP host (``mal-3a``) until the car is explicitly opted in, because a wrong
S-PIN there, verified beyond one car for nobody, can lock the vehicle PIN. That
gate was wired into ``_command_mbb_op`` (climate, charge, heating) but **not**
into ``_command_rlu_mbb`` (lock/unlock) — so a lock or unlock on an EU-DP car
that was never opted in ran all three S-PIN legs anyway, the exact PIN-lock risk
the gate exists to prevent (@realResi, #584, 2026-12).

Lock and unlock always need the S-PIN, so the gate is asked with
``needs_spin=True``. A legacy-host car (not in ``mbb_eudp_oplist_vins``) is
unaffected: the gate returns False for it and the flow proceeds as before.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.vag_connect.cariad._mbb import MBB_COMMANDS
from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.cariad.exceptions import VehicleCommandError

VIN = "WVWZZZ000000VIN01"
VIN2 = "WVWZZZ000000VIN02"


class _ReachedLeg1(Exception):
    """Sentinel: raised by the stubbed leg-1 call so a test can prove the gate
    was passed and execution reached the first network leg."""


def _oplist(perm: str = "granted"):
    """A minimal stand-in operationList: rlu_v1 Enabled with LOCK/UNLOCK at the
    given permission. Enough for mbb_operation_granted / mbb_operation_denied."""
    svc = SimpleNamespace(enabled=True, operations=[
        {"id": "LOCK", "permission": perm},
        {"id": "UNLOCK", "permission": perm},
    ])
    return SimpleNamespace(service=lambda sid: svc if sid == "rlu_v1" else None)


def _client(*, eudp: bool, optin: bool = False) -> VWEUClient:
    c = VWEUClient.__new__(VWEUClient)
    c.mbb_eudp_oplist_vins = {VIN} if eudp else set()
    c.mbb_eudp_command_optin_vins = {VIN} if optin else set()
    c._mbb_oplist_explicit_denial = set()
    c._spin = "1234"  # hex-valid, even length
    c._brand = SimpleNamespace(name="volkswagen")
    c._tokens = None
    c._home_region_cache = {}
    c._mbb_country = lambda **kw: "DE"  # type: ignore[method-assign]
    # #2879 — the flow now fetches the operationList before leg 1. Default to a
    # list that grants LOCK/UNLOCK, so an opted-in / legacy car still reaches
    # leg 1; individual tests override this.
    c._get_mbb_operationlist = AsyncMock(  # type: ignore[method-assign]
        return_value=_oplist("granted"))
    # Leg 1. If the gate refuses, this must never be awaited; if it passes,
    # reaching it raises the sentinel so the test sees the gate opened.
    c._mbb_get = AsyncMock(side_effect=_ReachedLeg1())  # type: ignore[method-assign]
    return c


def _patch_home_region(monkeypatch) -> None:
    import custom_components.vag_connect.cariad._home_region as _hr

    monkeypatch.setattr(
        _hr, "resolve_home_region",
        AsyncMock(return_value="https://msg.volkswagen.de"),
    )


# ── the gate as a unit: lock/unlock always need the S-PIN ────────────────────

def test_gate_refuses_eudp_not_opted_in_with_needs_spin_true():
    c = _client(eudp=True, optin=False)
    assert c._eudp_command_refused(VIN, needs_spin=True) is True


def test_gate_opens_for_opted_in_eudp_car():
    c = _client(eudp=True, optin=True)
    assert c._eudp_command_refused(VIN, needs_spin=True) is False


def test_gate_never_blocks_a_legacy_host_car():
    c = _client(eudp=False)
    assert c._eudp_command_refused(VIN, needs_spin=True) is False


def test_gate_keeps_its_spec_call_signature():
    # #2835/#2837 call the gate with a command spec; that path must keep working
    # unchanged alongside the new needs_spin keyword.
    c = _client(eudp=True, optin=False)
    start = MBB_COMMANDS["aux_heating_start"]  # needs_spin True
    stop = MBB_COMMANDS["aux_heating_stop"]    # needs_spin False
    assert c._eudp_command_refused(VIN, start) is True
    assert c._eudp_command_refused(VIN, stop) is False


# ── lock/unlock on the EU-DP host: refused before any S-PIN leg ──────────────

@pytest.mark.parametrize("lock", [True, False])
def test_eudp_not_opted_in_refuses_before_leg1(lock: bool):
    c = _client(eudp=True, optin=False)
    with pytest.raises(VehicleCommandError):
        asyncio.run(c._command_rlu_mbb(VIN, spin="1234", lock=lock))
    # the refusal came BEFORE the S-PIN handshake: leg 1 never ran
    c._mbb_get.assert_not_awaited()


@pytest.mark.parametrize("lock", [True, False])
def test_eudp_opted_in_reaches_leg1(monkeypatch, lock: bool):
    c = _client(eudp=True, optin=True)
    _patch_home_region(monkeypatch)
    # gate opens → flow proceeds to leg 1, which raises the sentinel
    with pytest.raises(_ReachedLeg1):
        asyncio.run(c._command_rlu_mbb(VIN, spin="1234", lock=lock))
    c._mbb_get.assert_awaited_once()


@pytest.mark.parametrize("lock", [True, False])
def test_legacy_host_car_is_unaffected(monkeypatch, lock: bool):
    c = _client(eudp=False)
    _patch_home_region(monkeypatch)
    # not an EU-DP car → gate stays out of the way → leg 1 is reached as before
    with pytest.raises(_ReachedLeg1):
        asyncio.run(c._command_rlu_mbb(VIN, spin="1234", lock=lock))
    c._mbb_get.assert_awaited_once()


# ── #2879 gap 1: the early gate can be cold, so re-gate after the fetch ───────

@pytest.mark.parametrize("lock", [True, False])
def test_cold_marker_refuses_after_the_fetch_fills_it(monkeypatch, lock: bool):
    # A failed list fetch at start left the EU-DP marker empty, so the early gate
    # does not know this car is EU-DP. The fetch here fills it; the second gate
    # must then refuse an un-opted-in car before leg 1.
    c = _client(eudp=False, optin=False)  # cold: VIN not yet in the marker
    _patch_home_region(monkeypatch)

    async def _fill(vin, **kw):
        c.mbb_eudp_oplist_vins.add(vin)  # what the real fetch does for an EU-DP car
        return _oplist("granted")

    c._get_mbb_operationlist = AsyncMock(side_effect=_fill)
    with pytest.raises(VehicleCommandError):
        asyncio.run(c._command_rlu_mbb(VIN, spin="1234", lock=lock))
    c._mbb_get.assert_not_awaited()


# ── #2879 gap 2: an explicitly denied LOCK/UNLOCK is refused up front ─────────

@pytest.mark.parametrize("lock", [True, False])
def test_explicitly_denied_op_is_refused_before_leg1(monkeypatch, lock: bool):
    # @realResi: on his EU-DP car leg 1 answers 200 + challenge even for a denied
    # LOCK/UNLOCK, so attempting it would burn an S-PIN try. An opted-in car with
    # the op denied must still be refused before leg 1.
    c = _client(eudp=True, optin=True)
    _patch_home_region(monkeypatch)
    c._get_mbb_operationlist = AsyncMock(return_value=_oplist("denied"))
    with pytest.raises(VehicleCommandError):
        asyncio.run(c._command_rlu_mbb(VIN, spin="1234", lock=lock))
    c._mbb_get.assert_not_awaited()


def test_missing_operationlist_refuses_before_leg1(monkeypatch):
    # No list at all (fetch failed, not an explicit gateway refusal) → refuse
    # rather than attempt blind, mirroring _command_mbb_op.
    c = _client(eudp=True, optin=True)
    _patch_home_region(monkeypatch)
    c._get_mbb_operationlist = AsyncMock(return_value=None)
    with pytest.raises(VehicleCommandError):
        asyncio.run(c._command_rlu_mbb(VIN, spin="1234", lock=True))
    c._mbb_get.assert_not_awaited()


def test_missing_grant_stays_advisory_and_reaches_leg1(monkeypatch):
    # A MISSING grant (op not listed at all) stays advisory, as in
    # _command_mbb_op — only an EXPLICIT denied is hard-refused. Opted-in car with
    # an rlu_v1 service that lists neither LOCK nor UNLOCK still reaches leg 1.
    c = _client(eudp=True, optin=True)
    _patch_home_region(monkeypatch)
    svc = SimpleNamespace(enabled=True, operations=[{"id": "OTHER", "permission": "granted"}])
    c._get_mbb_operationlist = AsyncMock(
        return_value=SimpleNamespace(service=lambda sid: svc if sid == "rlu_v1" else None))
    with pytest.raises(_ReachedLeg1):
        asyncio.run(c._command_rlu_mbb(VIN, spin="1234", lock=True))
    c._mbb_get.assert_awaited_once()
