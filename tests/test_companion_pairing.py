# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#968 companion pairing — transport pair()/health() (task 1).

Pairing from Home Assistant without an add-on restart: HA forwards a six-digit
code (and optional pairing address) to the add-on's POST /pair, and reads the
add-on's phases from GET /health for a status sensor. The add-on does the actual
TLS/SPAKE2 pairing. Fixed reasons only — never the add-on's own text (it can
carry an IP or serial) — and the code/address/token are never logged.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from custom_components.vag_connect.companion.addon_transport import AddOnAdbTransport
from custom_components.vag_connect.companion.transport import CompanionTransportError


class _Resp:
    def __init__(self, status: int, payload: Any = None) -> None:
        self.status = status
        self._payload = payload

    async def json(self, content_type: Any = None) -> Any:
        return self._payload

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *_a: Any) -> bool:
        return False


class _Session:
    def __init__(self, get: Any = None, post: Any = None) -> None:
        self._get = get
        self._post = post
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url: str, **kw: Any) -> Any:
        self.calls.append(("GET", url, kw))
        if isinstance(self._get, Exception):
            raise self._get
        return self._get

    def post(self, url: str, **kw: Any) -> Any:
        self.calls.append(("POST", url, kw))
        if isinstance(self._post, Exception):
            raise self._post
        return self._post

    async def close(self) -> None:
        return None


def _t(session: _Session, token: str = "") -> AddOnAdbTransport:
    return AddOnAdbTransport("1.2.3.4", 8129, token=token, session=session)


# ── pair() ───────────────────────────────────────────────────────────────────

def test_pair_202_accepted_posts_code_to_pair() -> None:
    sess = _Session(post=_Resp(202, {"pairing_phase": "waiting"}))
    asyncio.run(_t(sess).pair("123456"))
    assert sess.calls[-1][0] == "POST" and sess.calls[-1][1].endswith("/pair")
    assert sess.calls[-1][2]["json"] == {"code": "123456"}


def test_pair_200_also_accepted() -> None:
    asyncio.run(_t(_Session(post=_Resp(200, {}))).pair("123456"))


def test_pair_sends_address_only_when_given() -> None:
    sess = _Session(post=_Resp(202, {}))
    asyncio.run(_t(sess).pair("123456", address="192.168.1.9:37215"))
    assert sess.calls[-1][2]["json"] == {"code": "123456", "address": "192.168.1.9:37215"}
    sess2 = _Session(post=_Resp(202, {}))
    asyncio.run(_t(sess2).pair("123456"))
    assert "address" not in sess2.calls[-1][2]["json"]


def test_pair_sends_token_header() -> None:
    sess = _Session(post=_Resp(202, {}))
    asyncio.run(_t(sess, token="secret").pair("123456"))
    assert sess.calls[-1][2]["headers"]["X-Token"] == "secret"


@pytest.mark.parametrize(
    ("status", "needle"),
    [
        (400, "six digits"),
        (403, "api_token"),
        (404, "too old"),
        (409, "already"),
        (413, "too large"),
        (500, "restart"),
    ],
)
def test_pair_status_maps_to_fixed_reason(status: int, needle: str) -> None:
    with pytest.raises(CompanionTransportError, match=needle):
        asyncio.run(_t(_Session(post=_Resp(status, {}))).pair("123456"))


def test_pair_unreachable_points_at_the_addon_without_leaking() -> None:
    sess = _Session(post=OSError("connect to 192.168.1.57:40125 refused"))
    with pytest.raises(CompanionTransportError) as err:
        asyncio.run(_t(sess).pair("123456"))
    msg = str(err.value)
    assert "add-on" in msg and "192.168" not in msg and "40125" not in msg


# ── health() ──────────────────────────────────────────────────────────────────

_FULL = {
    "connected": True,
    "token_required": True,
    "adb_server_phase": "ready",
    "pairing_phase": "paired",
    "connection_phase": "connected",
    "selection_phase": "bound",
}


def test_health_returns_all_phases() -> None:
    out = asyncio.run(_t(_Session(get=_Resp(200, _FULL))).health())
    assert out == _FULL


def test_health_unknown_phase_value_maps_to_unknown() -> None:
    payload = dict(_FULL, pairing_phase="some_new_value_from_a_newer_addon")
    out = asyncio.run(_t(_Session(get=_Resp(200, payload))).health())
    assert out["pairing_phase"] == "unknown"


def test_health_missing_token_required_is_none() -> None:
    payload = {k: v for k, v in _FULL.items() if k != "token_required"}
    out = asyncio.run(_t(_Session(get=_Resp(200, payload))).health())
    assert out["token_required"] is None


def test_health_disconnected_is_a_state_not_an_error() -> None:
    payload = {"connected": False, "pairing_phase": "waiting", "connection_phase": "waiting"}
    out = asyncio.run(_t(_Session(get=_Resp(200, payload))).health())
    assert out["connected"] is False
    assert out["pairing_phase"] == "waiting"
    assert out["adb_server_phase"] == "unknown"   # absent → unknown, no crash


def test_health_awaiting_device_is_a_known_connection_phase() -> None:
    # #2407 review against the bridge /pair contract (v0.2.2): the bridge sets
    # connection_phase="awaiting_device" in _connect() after `adb connect`
    # succeeds but before the device is online — in compatible mode, where
    # pairing runs. It must survive sanitising, not collapse to "unknown".
    payload = {"connected": False, "connection_phase": "awaiting_device"}
    out = asyncio.run(_t(_Session(get=_Resp(200, payload))).health())
    assert out["connection_phase"] == "awaiting_device"


def test_health_bad_token_raises() -> None:
    with pytest.raises(CompanionTransportError, match="token"):
        asyncio.run(_t(_Session(get=_Resp(403, {}))).health())


def test_health_http_error_raises() -> None:
    with pytest.raises(CompanionTransportError, match="500"):
        asyncio.run(_t(_Session(get=_Resp(500, {}))).health())


def test_health_unreachable_raises_without_leak() -> None:
    sess = _Session(get=OSError("boom 10.0.0.4"))
    with pytest.raises(CompanionTransportError) as err:
        asyncio.run(_t(sess).health())
    assert "10.0.0.4" not in str(err.value)


def test_health_non_dict_payload_raises() -> None:
    with pytest.raises(CompanionTransportError):
        asyncio.run(_t(_Session(get=_Resp(200, "not a dict"))).health())


# ── the code, address and token never reach the log ─────────────────────────

def test_pairing_secrets_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    sess = _Session(post=_Resp(202, {}), get=_Resp(200, _FULL))
    t = _t(sess, token="tok-abc-secret")
    asyncio.run(t.pair("654321", address="192.168.1.9:37215"))
    asyncio.run(t.health())
    blob = caplog.text
    for secret in ("654321", "192.168.1.9", "37215", "tok-abc-secret"):
        assert secret not in blob
