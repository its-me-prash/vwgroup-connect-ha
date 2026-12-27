# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""v2.15.12 (#584 follow-up) — aux-heating must not leak the MBB bearer.

CyberChris79's log showed a "start climate" on a diesel Passat (= engine
pre-heater / aux-heating) returning ``400 missing or invalid auth header``.
Root cause: on a legacy MBB-primary entry ``self._access_token`` is the MBB
bearer, but ``command_start_aux_heating`` sent it to the CARIAD BFF, which
rejects it. There is no verified MBB aux-heating (rheating) route, so instead
of leaking the wrong bearer the command now fails cleanly on MBB entries.

Non-MBB (portal / BFF / Audi) entries keep the existing BFF path unchanged.

#2835 superseded the hard block: an MBB-primary car now ROUTES aux heating
through the durable rheating path (``_command_mbb_op``) instead of raising. The
load-bearing property this file still guards is unchanged — the MBB bearer must
never reach the CARIAD BFF — so these tests now assert the route happens and the
BFF is never touched.
"""

from __future__ import annotations

import asyncio
from typing import Any

from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.cariad.models import TokenSet


class _Sess:
    def get(self, url: str, headers: Any = None) -> Any:  # pragma: no cover
        raise AssertionError("no network in these tests")


def _client() -> VWEUClient:
    c = VWEUClient(_Sess(), "u@t.de", "pw")
    c._tokens = TokenSet(
        access_token="BEARER", refresh_token="RT", id_token="i",
        expires_at=0.0, strategy="mbb",
    )
    return c


async def _boom(*a: Any, **k: Any) -> None:  # pragma: no cover
    raise AssertionError("CARIAD BFF must NOT be called on an MBB entry")


def test_start_aux_heating_routes_to_mbb_not_bff(monkeypatch) -> None:
    """#2835 superseded the hard block: an MBB-primary car now ROUTES aux
    heating through the durable rheating path (_command_mbb_op), it still must
    never touch the CARIAD BFF (which would reject the MBB bearer)."""
    c = _client()
    monkeypatch.setattr(c, "_mbb_command_target", lambda: c)
    c._post_command = _boom
    routed: list[tuple] = []

    async def _cap(vin, name, **kw):
        routed.append((vin, name))

    monkeypatch.setattr(c, "_command_mbb_op", _cap)
    asyncio.run(c.command_start_aux_heating("VINX", spin="1234"))
    assert routed == [("VINX", "aux_heating_start")]


def test_stop_aux_heating_routes_to_mbb_not_bff(monkeypatch) -> None:
    c = _client()
    monkeypatch.setattr(c, "_mbb_command_target", lambda: c)
    c._post_command = _boom
    routed: list[tuple] = []

    async def _cap(vin, name, **kw):
        routed.append((vin, name))

    monkeypatch.setattr(c, "_command_mbb_op", _cap)
    asyncio.run(c.command_stop_aux_heating("VINX"))
    assert routed == [("VINX", "aux_heating_stop")]


def test_start_aux_heating_hits_bff_on_non_mbb_entry(monkeypatch) -> None:
    """Non-MBB entry (target is None) → existing CARIAD BFF path, unchanged."""
    c = _client()
    monkeypatch.setattr(c, "_mbb_command_target", lambda: None)
    calls: list[tuple[str, str]] = []

    async def _cap(vin: str, path: str, **kw: Any) -> None:
        calls.append((vin, path))

    c._post_command = _cap
    asyncio.run(c.command_start_aux_heating("VINX"))
    assert calls == [("VINX", "auxiliaryheating/start")]


def test_stop_aux_heating_hits_bff_on_non_mbb_entry(monkeypatch) -> None:
    c = _client()
    monkeypatch.setattr(c, "_mbb_command_target", lambda: None)
    calls: list[tuple[str, str]] = []

    async def _cap(vin: str, path: str, **kw: Any) -> None:
        calls.append((vin, path))

    c._post_command = _cap
    asyncio.run(c.command_stop_aux_heating("VINX"))
    assert calls == [("VINX", "auxiliaryheating/stop")]
