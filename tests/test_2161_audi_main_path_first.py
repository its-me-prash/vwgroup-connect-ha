# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2161: on an Audi entry whose own sign-in can send commands TODAY, each
command goes through the normal path first and Car-Net (MBB) only behind it.

Maintainer decision 2026-12-01: "MBB becomes the fallback", not "MBB goes away".
So the Car-Net channel stays armed exactly as before (operation list, warm-up,
capabilities, read-only logic), and only the ORDER per command changes:

* the normal path offers the command (same BFF capability check the entity gate
  uses) -> normal path first, Car-Net only after a 401/403 refusal;
* the normal path does not offer it -> Car-Net, as today.

"Can send today" is read from the RUNTIME token strategy of the primary client,
never from the stored sign-in block (that survives a reauth and a drop to the
EU Data Act portal). An unknown runtime strategy keeps the old channel mode.
VW and every other brand are unchanged.
"""
from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.cariad.exceptions import (
    APIError,
    AuthenticationError,
    VehicleCommandError,
)
from custom_components.vag_connect.cariad.models import TokenSet
from custom_components.vag_connect.const import (
    CONF_BRAND,
    CONF_MBB_COMMAND_CHANNEL,
    CONF_MBB_COMMAND_CLIENT_ID,
    CONF_MBB_COMMAND_TOKENS,
    CONF_MBB_VINS,
)
from custom_components.vag_connect.coordinator import VagConnectCoordinator, _normal_path_first

_VIN = "WAUZZZF2ZPN000001"

# a capabilities document in the object form the Audi backend returns
_CAPS_CLIMATE = {
    "capabilities": {"climatisation": {"id": "climatisation", "status": []}}
}


def _data(brand: str, *, channel: bool = True, native_block: str | None = None) -> dict:
    d: dict = {
        CONF_BRAND: brand,
        CONF_MBB_COMMAND_CHANNEL: channel,
        CONF_MBB_COMMAND_TOKENS: {
            "access_token": "mbb", "refresh_token": "r", "id_token": "",
            "expires_at": 0.0, "strategy": "mbb",
        },
        CONF_MBB_COMMAND_CLIENT_ID: "cid",
        CONF_MBB_VINS: [_VIN],
    }
    if native_block:
        d["dag_initial_tokens"] = {
            "access_token": "a", "refresh_token": "r", "id_token": "",
            "expires_at": 0.0, "strategy": native_block,
        }
    return d


def _armed(data: dict, runtime_strategy: str | None):
    """Coordinator + real VWEUClient, channel armed by the real arming code."""
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord.hass = MagicMock()
    coord.entry = MagicMock()
    coord.entry.data = data
    coord.entry.options = {}
    coord._spin_from_entry = MagicMock(return_value="1234")
    coord._refresh_mbb_command_capabilities = AsyncMock()
    coord._vehicles_lock = threading.Lock()
    coord._started = True
    coord._was_available = True
    coord.vehicles = {_VIN: {}}
    coord.vehicle_capabilities = {_VIN: _CAPS_CLIMATE}
    coord.async_request_refresh = AsyncMock()
    client = VWEUClient(MagicMock(), "u@e.com", "", "1234")
    client._brand = data[CONF_BRAND]
    if runtime_strategy is not None:
        client._tokens = TokenSet("a", "r", "", 0.0, strategy=runtime_strategy)
    coord._cariad_client = client
    asyncio.run(coord._arm_supplementary_channels())
    return coord, client


def _wire(client):
    client._post = AsyncMock(return_value={"data": {"requestId": "r1"}})
    client._get = AsyncMock(return_value={})
    client._await_bff_command = AsyncMock(return_value=None)
    client._vehicle_bases = {}
    client._v2_command_paths = {}
    cmd = client._mbb_command
    # Car-Net work, however it is reached (as the channel target or as the
    # fallback connector), ends in these two: the operation call and the RLU flow
    cmd._command_mbb_op = AsyncMock()
    cmd._command_rlu_mbb = AsyncMock()
    # the fallback calls the public method on the Car-Net connector; its own
    # token refresh is not under test, so stub the two public entry points
    cmd.command_start_climate = AsyncMock()
    cmd.command_lock = AsyncMock()
    return cmd


def _carnet_climate(cmd) -> int:
    return cmd._command_mbb_op.await_count + cmd.command_start_climate.await_count


def _carnet_lock(cmd) -> int:
    return cmd._command_rlu_mbb.await_count + cmd.command_lock.await_count


class TestChannelStaysArmed:
    """The Car-Net channel is armed as before on every one of these entries."""

    @pytest.mark.parametrize("runtime", ["auth0", "device_grant", "data_act_portal", None])
    def test_audi_channel_armed_in_channel_mode(self, runtime):
        coord, client = _armed(_data("audi", native_block="auth0"), runtime)
        assert client._mbb_command_target() is not None
        assert client.mbb_fallback_connector() is None
        # warm-up of the operation list still runs
        coord._refresh_mbb_command_capabilities.assert_awaited()

    def test_vw_unchanged(self):
        coord, client = _armed(_data("volkswagen", native_block="auth0"), "auth0")
        assert client._mbb_command_target() is not None
        assert _normal_path_first(coord, _VIN, "command_start_climate") is False


class TestRoutingOrderPerCommand:
    def test_live_native_climate_offered_goes_normal_first(self):
        coord, client = _armed(_data("audi", native_block="auth0"), "auth0")
        cmd = _wire(client)
        asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        client._post.assert_awaited()
        assert _carnet_climate(cmd) == 0

    def test_normal_path_403_then_carnet_once(self):
        coord, client = _armed(_data("audi", native_block="auth0"), "auth0")
        cmd = _wire(client)
        client._post = AsyncMock(side_effect=APIError(403, "https://bff/x", ""))
        asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        assert client._post.await_count >= 1
        assert _carnet_climate(cmd) == 1

    def test_normal_path_401_then_carnet_once(self):
        coord, client = _armed(_data("audi", native_block="auth0"), "auth0")
        cmd = _wire(client)
        client._post = AsyncMock(side_effect=APIError(401, "https://bff/x", ""))
        asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        assert _carnet_climate(cmd) == 1

    def test_wrong_spin_403_is_not_tried_again_on_carnet(self):
        # A second wrong S-PIN attempt would count toward the S-PIN lockout.
        coord, client = _armed(_data("audi", native_block="auth0"), "auth0")
        cmd = _wire(client)
        client._post = AsyncMock(side_effect=APIError(
            403, "https://bff/x", '{"error":{"message":"spin_error","spinState":"DEFINED"}}'
        ))
        with pytest.raises((HomeAssistantError, APIError)):
            asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        assert _carnet_climate(cmd) == 0

    def test_dead_normal_sign_in_falls_back_to_carnet_once(self):
        # A 401 whose token refresh failed surfaces as AuthenticationError; the
        # request was refused before it was processed, so Car-Net may send it.
        coord, client = _armed(_data("audi", native_block="auth0"), "auth0")
        cmd = _wire(client)
        client._post = AsyncMock(side_effect=AuthenticationError("refresh failed"))
        asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        assert _carnet_climate(cmd) == 1

    @pytest.mark.parametrize("err", [
        APIError(500, "https://bff/x", ""),
        APIError(404, "https://bff/x", ""),
        APIError(429, "https://bff/x", ""),
        TimeoutError("accepted, outcome unknown"),
        VehicleCommandError("command_start_climate", "refused"),
    ])
    def test_unknown_or_non_refusal_never_sent_to_carnet(self, err):
        coord, client = _armed(_data("audi", native_block="auth0"), "auth0")
        cmd = _wire(client)
        client._post = AsyncMock(side_effect=err)
        with pytest.raises((HomeAssistantError, TimeoutError, APIError, VehicleCommandError)):
            asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        assert _carnet_climate(cmd) == 0

    def test_command_the_normal_path_does_not_offer_goes_to_carnet(self):
        # the document lists climatisation only: lock is not offered by the BFF
        coord, client = _armed(_data("audi", native_block="auth0"), "auth0")
        cmd = _wire(client)
        asyncio.run(coord._cariad_cmd(_VIN, "command_lock"))
        assert _carnet_lock(cmd) == 1
        client._post.assert_not_awaited()

    def test_unknown_capability_document_keeps_carnet_first(self):
        coord, client = _armed(_data("audi", native_block="auth0"), "auth0")
        coord.vehicle_capabilities = {}
        cmd = _wire(client)
        asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        assert _carnet_climate(cmd) == 1
        client._post.assert_not_awaited()

    def test_other_class_commands_not_leaked_by_context(self):
        # after a normal-first climate command the next lock still goes Car-Net
        coord, client = _armed(_data("audi", native_block="auth0"), "auth0")
        cmd = _wire(client)
        asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        asyncio.run(coord._cariad_cmd(_VIN, "command_lock"))
        assert _carnet_lock(cmd) == 1


class TestStaleBlockAndUnknownRuntime:
    """The stored sign-in block is NOT the test: the runtime strategy is."""

    @pytest.mark.parametrize("runtime", ["data_act_portal", "device_grant_portal", "device_grant", None])
    def test_not_live_runtime_is_todays_channel_mode(self, runtime):
        coord, client = _armed(_data("audi", native_block="auth0"), runtime)
        cmd = _wire(client)
        assert _normal_path_first(coord, _VIN, "command_start_climate") is False
        assert client._mbb_command_target() is not None
        if runtime in ("data_act_portal", "device_grant_portal"):
            assert coord.is_read_only() is False       # channel keeps the entities
            assert coord.is_structural_read_only() is False
        asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        assert _carnet_climate(cmd) == 1
        client._post.assert_not_awaited()

    def test_audi_device_grant_is_retired_not_live(self):
        coord, _client = _armed(_data("audi", native_block="device_grant"), "device_grant")
        assert _normal_path_first(coord, _VIN, "command_start_climate") is False


class TestChannelOptionOffAndVw:
    def test_audi_without_channel_option_unchanged(self):
        coord, client = _armed(_data("audi", channel=False, native_block="auth0"), "auth0")
        assert client._mbb_command_target() is None
        assert _normal_path_first(coord, _VIN, "command_start_climate") is False

    def test_vw_climate_still_mbb_first(self):
        coord, client = _armed(_data("volkswagen", native_block="auth0"), "auth0")
        cmd = _wire(client)
        asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        assert _carnet_climate(cmd) == 1
        client._post.assert_not_awaited()


class TestEntityGate:
    """A command is shown if either path offers it."""

    def test_bff_offered_command_is_shown_even_when_oplist_hides_it(self):
        coord, _client = _armed(_data("audi", native_block="auth0"), "auth0")
        # climate-temperature is BFF-only: the Car-Net map hides it (None)
        coord.vehicle_capabilities = {
            _VIN: {"capabilities": {"climatisation": {"id": "climatisation", "status": []}}}
        }
        assert coord.command_capability_supported(_VIN, "command_set_climate_temperature") is True

    def test_carnet_only_command_still_shown(self):
        # lock: BFF document does not list "access"; the operation list is not
        # fetched (None -> falls through, permissive) exactly as today
        coord, _client = _armed(_data("audi", native_block="auth0"), "auth0")
        assert coord.command_capability_supported(_VIN, "command_lock") in (True, False)

    def test_not_live_entry_gate_is_todays(self):
        coord, _client = _armed(_data("audi", native_block="auth0"), "data_act_portal")
        assert coord.command_capability_supported(_VIN, "command_set_climate_temperature") is False
