# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2756 (@TheCableGuy99) — configurable command-confirmation timeout.

The BFF confirm loop polled a fixed 10 x 3 s = 30 s window. A 2025 Audi S6 that
has been asleep can take 70-80 s to actuate, so the integration reported the
command unconfirmed before the car answered. The poll count is now per-entry:
the coordinator converts the user's timeout (seconds) to attempts (where the
real 3 s interval lives) and the loop honours it, defaulting to the old 10.
"""
from __future__ import annotations

import asyncio
import types

import pytest

from custom_components.vag_connect import coordinator as coord_mod
from custom_components.vag_connect.cariad.api import vw_eu
from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.cariad.exceptions import VehicleCommandError
from custom_components.vag_connect.const import CONF_CONFIRM_TIMEOUT_S


@pytest.fixture(autouse=True)
def _instant_sleep(monkeypatch) -> None:
    # Make each poll's sleep instant WITHOUT changing _BFF_CONFIRM_SLEEP_S, so
    # the real 3 s interval still drives both the attempts->window message and
    # the coordinator's seconds->attempts conversion.
    async def _nosleep(*_a, **_k):
        return None

    monkeypatch.setattr(vw_eu.asyncio, "sleep", _nosleep)


def _client(get_resp):
    from unittest.mock import AsyncMock
    c = VWEUClient.__new__(VWEUClient)  # bypass __init__, like the #752 tests
    c._get = AsyncMock(return_value=get_resp)
    return c


_IN_PROGRESS = {"data": [{"id": "R1", "status": "inProgress"}]}
_OK = {"data": [{"id": "R1", "status": "successful"}]}
_RESP = {"data": {"requestID": "R1"}}


# ── the loop honours the per-entry attempts ──────────────────────────────────
def test_loop_polls_exactly_the_configured_attempts() -> None:
    c = _client(_IN_PROGRESS)
    c._confirm_attempts = 5
    with pytest.raises(VehicleCommandError):
        asyncio.run(c._await_bff_command("VINX", "https://b", _RESP))
    assert c._get.await_count == 5


def test_loop_falls_back_to_the_module_default_without_the_attr(monkeypatch) -> None:
    # A client built via __new__ (no __init__) has no _confirm_attempts — the
    # getattr fallback must use the module default, not raise.
    monkeypatch.setattr(vw_eu, "_BFF_CONFIRM_ATTEMPTS", 4)
    c = _client(_IN_PROGRESS)
    assert not hasattr(c, "_confirm_attempts")
    with pytest.raises(VehicleCommandError):
        asyncio.run(c._await_bff_command("VINX", "https://b", _RESP))
    assert c._get.await_count == 4


def test_a_confirmed_command_returns_immediately_regardless_of_the_window() -> None:
    c = _client(_OK)
    c._confirm_attempts = 40  # a long timeout must not delay a fast confirm
    asyncio.run(c._await_bff_command("VINX", "https://b", _RESP))
    assert c._get.await_count == 1


def test_the_unconfirmed_message_reports_the_configured_window() -> None:
    c = _client(_IN_PROGRESS)
    c._confirm_attempts = 40  # 40 x 3 s = 120 s
    with pytest.raises(VehicleCommandError) as ei:
        asyncio.run(c._await_bff_command("VINX", "https://b", _RESP))
    assert "120s" in str(ei.value)


# ── the coordinator converts the user's seconds to attempts ──────────────────
def _apply(timeout_value) -> int:
    client = types.SimpleNamespace(_confirm_attempts=-1)
    me = types.SimpleNamespace(
        _cariad_client=client,
        entry=types.SimpleNamespace(data={CONF_CONFIRM_TIMEOUT_S: timeout_value}),
    )
    coord_mod.VagConnectCoordinator._apply_confirm_timeout(me)
    return client._confirm_attempts


@pytest.mark.parametrize(
    ("seconds", "attempts"),
    [(30, 10), (120, 40), (31, 11), (15, 5), (300, 100)],
)
def test_seconds_convert_to_ceil_attempts(seconds, attempts) -> None:
    assert _apply(seconds) == attempts


@pytest.mark.parametrize(
    ("seconds", "attempts"),
    [(0, 5), (10, 5), (14, 5), (600, 100), (3600, 100)],
)
def test_out_of_range_seconds_are_clamped_to_the_bounds(seconds, attempts) -> None:
    # A value that bypassed the UI selector (import/YAML) is clamped to 15..300 s
    # (5..100 attempts), not honoured verbatim.
    assert _apply(seconds) == attempts


@pytest.mark.parametrize("bad", ["not-a-number", "nan", "inf", "-inf", 10 ** 400])
def test_bad_or_non_finite_value_falls_back_to_the_default(bad) -> None:
    assert _apply(bad) == 10  # DEFAULT 30 s / 3 s


def test_missing_option_uses_the_default() -> None:
    client = types.SimpleNamespace(_confirm_attempts=-1)
    me = types.SimpleNamespace(
        _cariad_client=client,
        entry=types.SimpleNamespace(data={}),  # user never set it
    )
    coord_mod.VagConnectCoordinator._apply_confirm_timeout(me)
    assert client._confirm_attempts == 10


def test_a_client_without_the_attr_is_left_alone() -> None:
    # SEAT/CUPRA / portal-only clients have no _confirm_attempts — skipped, no raise.
    client = types.SimpleNamespace()  # no _confirm_attempts
    me = types.SimpleNamespace(
        _cariad_client=client,
        entry=types.SimpleNamespace(data={CONF_CONFIRM_TIMEOUT_S: 120}),
    )
    coord_mod.VagConnectCoordinator._apply_confirm_timeout(me)
    assert not hasattr(client, "_confirm_attempts")


# ── Audi really carries the attribute, so the timeout reaches it (regression) ─
def test_audi_client_has_confirm_attempts_so_the_timeout_applies() -> None:
    # AudiClient subclasses VWEUClient but its __init__ calls CariadBaseClient
    # directly (VWEUClient hardcodes BRAND_VW_EU), bypassing the line that sets
    # _confirm_attempts. Without the attribute the coordinator's
    # _apply_confirm_timeout skips the car (the hasattr guard above) and the
    # user's command-confirm timeout is silently ignored on every Audi.
    from custom_components.vag_connect.cariad.api.audi import AudiClient

    audi = AudiClient(None, "e@example.com", "pw", "1234")  # type: ignore[arg-type]
    assert audi._confirm_attempts == vw_eu._BFF_CONFIRM_ATTEMPTS

    # and the coordinator can now raise it from the user's seconds option
    me = types.SimpleNamespace(
        _cariad_client=audi,
        entry=types.SimpleNamespace(data={CONF_CONFIRM_TIMEOUT_S: 120}),
    )
    coord_mod.VagConnectCoordinator._apply_confirm_timeout(me)
    assert audi._confirm_attempts == 40  # 120 s / 3 s
