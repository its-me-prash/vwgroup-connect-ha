# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2835 — MBB commands on the EU-DP host: per-car setter + scoped #1766 gate,
aux-heating stop first.

Grounded on @realResi's physically-confirmed recipe (#584, 2026-12-23, a 2020
VW Passat Alltrack B8 Diesel with a factory Webasto, Car-Net, EU-DP host
``mal-3a``):

- ``rheating_v1`` start (``P_QSACT``, directory ``extAuth:SPIN``) and stop
  (``P_QSTOPACT``, no ``extAuth`` → no S-PIN) both POST to ``{base}/action``
  with content-type ``RemoteStandheizung_v2_0_2+xml`` and the
  ``<performAction …><quickstart>/<quickstop>`` body (the ``<action><type>``
  climater form returns ``400 gw.error.validation`` for this service).
- the stop carries **no SecToken at all** → no S-PIN is tried → no PIN-lock
  risk, so it is the command the #1766 gate opens first.
- the S-PIN legs for an EU-DP car run on ``MBB_EUDP_SETTER_BASE`` (``mal-3a``),
  not ``MBB_SETTER_BASE`` (``mal-1a``), whose operationList 401s for this car.

n=1, so start (S-PIN on a host confirmed for exactly one car) stays behind an
explicit opt-in set and is refused otherwise.
"""
from __future__ import annotations

import asyncio
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.vag_connect.cariad._mbb import (
    MBB_COMMANDS,
    MBB_EUDP_SETTER_BASE,
    MBB_SETTER_BASE,
    parse_mbb_operationlist,
)
from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.cariad.exceptions import (
    APIError,
    VehicleCommandError,
)

VIN = "WVWZZZ1KZAW000000"
_HOST = "mal-3a.prd.eu.dp.vwg-connect.com"


def _oplist() -> object:
    """rheating_v1 enabled on the EU-DP host, both ops granted."""
    resp = {
        "operationList": {
            "vin": VIN,
            "role": "PRIMARY_USER",
            "status": "ENABLED",
            "serviceInfo": [
                {
                    "serviceId": "rheating_v1",
                    "serviceStatus": {"status": "Enabled"},
                    "cumulatedLicense": {"status": "ACTIVATED"},
                    "invocationUrl": {
                        "content": f"https://{_HOST}/api/bs/rs/v1/vehicles/{VIN}/"
                    },
                    "operation": [
                        {"id": "P_QSACT", "permission": "granted"},
                        {"id": "P_QSTOPACT", "permission": "granted"},
                    ],
                },
            ],
        },
    }
    return parse_mbb_operationlist(resp, vin=VIN)


# leg-1 (op-auth challenge) and leg-2 (S-PIN completed) response shapes the real
# parsers accept; remainingTries -1 is the backend's "not tracked" sentinel, so
# spin_tries_low() does not block.
_CHALLENGE = {
    "securityPinAuthInfo": {
        "securityToken": "LEVEL1",
        "securityPinTransmission": {"challenge": "aabbccdd", "remainingTries": -1},
    }
}
_COMPLETED = {"securityToken": "SECTOKEN2"}


def _client(*, eudp: bool, optin: bool = False) -> VWEUClient:
    c = VWEUClient.__new__(VWEUClient)
    c._brand = types.SimpleNamespace(name="volkswagen")
    c._spin = "1234"  # hex-valid, even length
    c.mbb_eudp_oplist_vins = {VIN} if eudp else set()
    c.mbb_eudp_command_optin_vins = {VIN} if optin else set()
    c._mbb_oplist_explicit_denial = set()
    c._mbb_country_with_source = lambda: ("DE", "id_token")
    c._get_mbb_operationlist = AsyncMock(return_value=_oplist())
    c._mbb_get = AsyncMock(return_value=_CHALLENGE)          # leg 1
    c._mbb_post_json = AsyncMock(return_value=_COMPLETED)    # leg 2
    c._mbb_post_action = AsyncMock(return_value={})          # leg 3
    return c


def _leg1_urls(c: VWEUClient) -> list[str]:
    return [call.args[0] for call in c._mbb_get.await_args_list]


# ── the command spec table (pure, no client) ────────────────────────────────

def test_rheating_specs_use_the_performaction_body_never_action_type():
    start = MBB_COMMANDS["aux_heating_start"]
    stop = MBB_COMMANDS["aux_heating_stop"]
    for spec in (start, stop):
        assert spec.service_id == "rheating_v1"
        assert spec.action_subpath == "action"
        assert "RemoteStandheizung_v2_0_2+xml" in spec.content_type
        assert "<performAction" in spec.body
        assert "<action><type>" not in spec.body
    assert "quickstart" in start.body and start.operation_id == "P_QSACT"
    assert "quickstop" in stop.body and stop.operation_id == "P_QSTOPACT"
    # start needs the S-PIN, stop does not — the whole point of stop-first.
    assert start.needs_spin is True
    assert stop.needs_spin is False


# ── stop: no S-PIN leg, no SecToken (zero PIN-lock risk) ─────────────────────

def test_stop_sends_no_spin_leg_and_no_sectoken():
    c = _client(eudp=True)  # even an EU-DP car: stop is allowed, no opt-in
    asyncio.run(c._command_mbb_op(VIN, "aux_heating_stop"))
    # no S-PIN legs ran at all
    c._mbb_get.assert_not_awaited()
    c._mbb_post_json.assert_not_awaited()
    # the action POST ran with an EMPTY sec-token → no x-securityToken header
    c._mbb_post_action.assert_awaited_once()
    args = c._mbb_post_action.await_args.args
    url, sec_token, body = args[0], args[1], args[2]
    assert sec_token == ""
    # the action base is the service's own invocationUrl (rheating lives under
    # the .../bs/rs/v1/ path on mal-3a), with the "action" subpath appended.
    assert url.endswith("/action") and "/bs/rs/" in url and _HOST in url
    assert "quickstop" in body and "<performAction" in body


# ── per-car setter: EU-DP start routes the S-PIN legs to mal-3a ──────────────

def test_eudp_start_routes_spin_legs_to_eudp_setter_not_mal1a():
    c = _client(eudp=True, optin=True)
    asyncio.run(c._command_mbb_op(VIN, "aux_heating_start"))
    leg1 = _leg1_urls(c)[0]
    assert leg1.startswith(MBB_EUDP_SETTER_BASE)
    assert "mal-1a" not in leg1
    assert "rheating_v1/operations/P_QSACT" in leg1


def test_non_eudp_start_keeps_the_legacy_mal1a_setter():
    c = _client(eudp=False, optin=False)  # legacy MBB-primary car
    asyncio.run(c._command_mbb_op(VIN, "aux_heating_start"))
    leg1 = _leg1_urls(c)[0]
    assert leg1.startswith(MBB_SETTER_BASE)


# ── scoped gate: start on an EU-DP car needs the opt-in ──────────────────────

def test_eudp_start_without_optin_is_refused_before_any_leg():
    c = _client(eudp=True, optin=False)
    with pytest.raises(VehicleCommandError):
        asyncio.run(c._command_mbb_op(VIN, "aux_heating_start"))
    # refused BEFORE any S-PIN leg — nothing was sent
    c._mbb_get.assert_not_awaited()
    c._mbb_post_json.assert_not_awaited()
    c._mbb_post_action.assert_not_awaited()


def test_eudp_stop_is_allowed_without_optin():
    c = _client(eudp=True, optin=False)
    asyncio.run(c._command_mbb_op(VIN, "aux_heating_stop"))
    c._mbb_post_action.assert_awaited_once()


# ── cooldown (429 RS.business.1003) → a clear wait message ───────────────────

def test_cooldown_429_surfaces_a_clear_wait_message():
    c = _client(eudp=True)
    c._mbb_post_action = AsyncMock(
        side_effect=APIError(
            429,
            f"https://{_HOST}/api/bs/rs/v1/vehicles/{VIN}/action",
            '{"errorCode":"RS.business.1003","description":"Too many requests"}',
        )
    )
    with pytest.raises(VehicleCommandError) as ei:
        asyncio.run(c._command_mbb_op(VIN, "aux_heating_stop"))
    msg = str(ei.value).lower()
    assert "20" in msg or "wait" in msg or "too recent" in msg


# ── _mbb_post_action omits x-securityToken when the token is empty ───────────

class _FakeResp:
    def __init__(self, status: int, text: str = "{}") -> None:
        self.status = status
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def text(self):
        return self._text


class _FakeSession:
    def __init__(self) -> None:
        self.last_headers: dict | None = None

    def post(self, url, data=None, headers=None):
        self.last_headers = headers
        return _FakeResp(202)


def _post_client() -> VWEUClient:
    c = VWEUClient.__new__(VWEUClient)
    c._session = _FakeSession()
    c._mbb_ensure_fresh = AsyncMock(return_value=None)
    c._mbb_headers = lambda extra: dict(extra)  # passthrough
    return c


def test_post_action_omits_securitytoken_header_when_empty():
    c = _post_client()
    asyncio.run(c._mbb_post_action("https://x/action", "", "<x/>", "ct/xml"))
    assert "x-securityToken" not in c._session.last_headers


def test_post_action_sets_securitytoken_header_when_present():
    c = _post_client()
    asyncio.run(c._mbb_post_action("https://x/action", "SEC", "<x/>", "ct/xml"))
    assert c._session.last_headers.get("x-securityToken") == "SEC"


# ── aux-heating methods route to the MBB path instead of raising ─────────────

def _aux_client(target) -> VWEUClient:
    c = VWEUClient.__new__(VWEUClient)
    c._mbb_command_target = lambda: target
    c._command_mbb_op = AsyncMock(return_value=None)
    c._post_command = AsyncMock(return_value=None)
    c._spin = ""
    return c


def test_mbb_primary_stop_routes_instead_of_raising():
    tgt = SimpleNamespace(_command_mbb_op=AsyncMock(return_value=None))
    c = VWEUClient.__new__(VWEUClient)
    c._mbb_command_target = lambda: tgt
    c._post_command = AsyncMock(return_value=None)
    asyncio.run(c.command_stop_aux_heating(VIN))
    tgt._command_mbb_op.assert_awaited_once()
    assert tgt._command_mbb_op.await_args.args[1] == "aux_heating_stop"
    c._post_command.assert_not_awaited()  # did NOT fall through to the BFF


def test_mbb_primary_start_routes_instead_of_raising():
    tgt = SimpleNamespace(_command_mbb_op=AsyncMock(return_value=None))
    c = VWEUClient.__new__(VWEUClient)
    c._mbb_command_target = lambda: tgt
    c._post_command = AsyncMock(return_value=None)
    c._spin = "1234"
    asyncio.run(c.command_start_aux_heating(VIN, spin="1234"))
    tgt._command_mbb_op.assert_awaited_once()
    assert tgt._command_mbb_op.await_args.args[1] == "aux_heating_start"
    c._post_command.assert_not_awaited()


def test_non_mbb_stop_still_uses_the_bff():
    c = VWEUClient.__new__(VWEUClient)
    c._mbb_command_target = lambda: None
    c._post_command = AsyncMock(return_value=None)
    asyncio.run(c.command_stop_aux_heating(VIN))
    c._post_command.assert_awaited_once()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
