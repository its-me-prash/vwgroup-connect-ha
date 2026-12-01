# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2161 — an operationList that never arrived must not read as "not in the list".

Two problems in ``_command_mbb_op`` when the Car-Net service list is None:

* The refusal said "not in the operationList", which blames the car for a list
  we never got. It now says the list could not be fetched and that the
  integration retries later. The old text stays for a list that exists and
  really lacks the service.
* During an operationList cooldown every command press forced a fresh fetch
  (``force_refresh`` bypasses the cooldown), so the backoff protected nothing.
  The forced refresh is for the "list came back but lacks the grant" healing
  case only, not for "no list at all".
"""
from __future__ import annotations

import asyncio
import types
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from custom_components.vag_connect.cariad._mbb import parse_mbb_operationlist
from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.cariad.exceptions import (
    APIError,
    VehicleCommandError,
)

VIN = "WVWZZZSYNTHET0001"
_URL = "https://mal-1a.prd.ece.vwg-connect.com/api/rolesrights/operationlist/v3"

_SPIN = {
    "serviceId": "rolesrights_securitypin_v1",
    "serviceStatus": {"status": "Enabled"},
    "invocationUrl": {"content":
        "https://mal-1a.prd.ece.vwg-connect.com/api/rolesrights/securitypin/v1/users/{userId}/"},
}
# A list that exists but has no climatisation service.
_LIST_WITHOUT_RCLIMA = {"operationList": {
    "vin": VIN, "role": "PRIMARY_USER", "status": "ENABLED",
    "serviceInfo": [_SPIN]}}


def _client(side_effect) -> VWEUClient:
    c = VWEUClient.__new__(VWEUClient)
    c._brand = types.SimpleNamespace(name="volkswagen")
    c._mbb_country_from_id_token = lambda: "DE"
    c._mbb_get = AsyncMock(side_effect=side_effect)
    c._refresh_tokens = AsyncMock(return_value=None)
    c._spin = "1234"
    return c


def _http_500(*_a, **_k):
    raise APIError(500, _URL, "")


def _future() -> datetime:
    return datetime.now(tz=timezone.utc) + timedelta(minutes=20)


class TestWording:
    def test_a_missing_list_says_it_could_not_be_fetched(self):
        c = _client(_http_500)
        with pytest.raises(VehicleCommandError) as err:
            asyncio.run(c._command_mbb_op(VIN, "climate_start"))
        msg = str(err.value)
        assert "could not be fetched" in msg
        assert "about 30 minutes" in msg
        assert "not in the operationList" not in msg

    def test_a_list_without_the_service_keeps_the_old_text(self):
        c = _client([_LIST_WITHOUT_RCLIMA, _LIST_WITHOUT_RCLIMA])
        with pytest.raises(VehicleCommandError) as err:
            asyncio.run(c._command_mbb_op(VIN, "climate_start"))
        assert "not in the operationList" in str(err.value)
        assert "could not be fetched" not in str(err.value)


class TestCooldownIsNotBypassed:
    def test_a_command_in_cooldown_makes_no_request(self):
        c = _client(_http_500)
        c._mbb_oplist_denied = {VIN: _future()}
        with pytest.raises(VehicleCommandError) as err:
            asyncio.run(c._command_mbb_op(VIN, "climate_start"))
        assert c._mbb_get.await_count == 0
        assert "could not be fetched" in str(err.value)

    def test_after_an_explicit_gateway_refusal_a_command_still_asks_once(self):
        # The periodic check no longer asks for such a car, so a command press
        # stays the way back (second review, 2026-12-01); the text names it.
        def _refused(*_a, **_k):
            raise APIError(401, _URL, '{"error":"gw.error.authentication"}')
        c = _client(_refused)
        c._get_mbb_operationlist_eudp = AsyncMock(return_value=None)
        c.mbb_no_legacy_vins = {VIN}
        c.mbb_eudp_oplist_vins = set()
        c._mbb_oplist_denied = {VIN: _future()}
        c._mbb_oplist_explicit_denial = {VIN}
        with pytest.raises(VehicleCommandError) as err:
            asyncio.run(c._command_mbb_op(VIN, "climate_start"))
        assert c._mbb_get.await_count == 1
        assert "gateway refused the service list" in str(err.value)
        assert "about 30 minutes" not in str(err.value)

    def test_a_cached_list_missing_the_service_still_forces_one_refresh(self):
        # Regression: the Reconfigure-healing refresh must stay.
        c = _client([_LIST_WITHOUT_RCLIMA])
        oplist = parse_mbb_operationlist(_LIST_WITHOUT_RCLIMA, VIN)
        assert oplist is not None
        c._mbb_oplist_cache = {VIN: (oplist, _future())}
        with pytest.raises(VehicleCommandError) as err:
            asyncio.run(c._command_mbb_op(VIN, "climate_start"))
        assert c._mbb_get.await_count == 1
        assert "not in the operationList" in str(err.value)


class TestDenialKindInLog:
    def test_soft_cooldown_is_named_as_an_http_error(self, caplog):
        c = _client(_http_500)
        c._mbb_oplist_denied = {VIN: _future()}
        with caplog.at_level("DEBUG"):
            asyncio.run(c._get_mbb_operationlist(VIN))
        assert any("HTTP error" in r.getMessage() for r in caplog.records)
        assert not any("denied by the gateway" in r.getMessage()
                       for r in caplog.records)

    def test_explicit_denial_is_named_as_a_gateway_denial(self, caplog):
        c = _client(_http_500)
        c._mbb_oplist_denied = {VIN: _future()}
        c._mbb_oplist_explicit_denial = {VIN}
        with caplog.at_level("DEBUG"):
            asyncio.run(c._get_mbb_operationlist(VIN))
        assert any("denied by the gateway" in r.getMessage()
                   for r in caplog.records)
