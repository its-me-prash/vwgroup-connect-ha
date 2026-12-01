# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2161: on an Audi entry whose own sign-in can send commands, the normal path
goes first and the Car-Net (MBB) channel is only the fallback.

Maintainer decision 2026-12-01. Before: an armed Car-Net channel took ten
commands before the main path, so the PPE climate option never ran. Now an Audi
entry with a working native sign-in (device grant or myAudi browser sign-in)
arms the channel in the existing fallback-only mode. A Volkswagen entry, and an
Audi entry without such a sign-in (portal / Car-Net primary), stay as before.
"""
from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.cariad.exceptions import APIError
from custom_components.vag_connect.const import (
    CONF_BRAND,
    CONF_MBB_COMMAND_CHANNEL,
    CONF_MBB_COMMAND_CLIENT_ID,
    CONF_MBB_COMMAND_FALLBACK,
    CONF_MBB_COMMAND_TOKENS,
    CONF_MBB_VINS,
)
from custom_components.vag_connect.coordinator import VagConnectCoordinator

_VIN = "WAUZZZF2ZPN000001"


def _data(brand: str, native: str | None, **extra) -> dict:
    d: dict = {
        CONF_BRAND: brand,
        CONF_MBB_COMMAND_CHANNEL: True,
        CONF_MBB_COMMAND_TOKENS: {
            "access_token": "mbb", "refresh_token": "r", "id_token": "",
            "expires_at": 0.0, "strategy": "mbb",
        },
        CONF_MBB_COMMAND_CLIENT_ID: "cid",
        CONF_MBB_VINS: [_VIN],
    }
    if native:
        d["dag_initial_tokens"] = {
            "access_token": "a", "refresh_token": "r", "id_token": "",
            "expires_at": 0.0, "strategy": native,
        }
    d.update(extra)
    return d


def _armed_coord(data: dict):
    """A coordinator whose real _arm_supplementary_channels runs against a real
    VWEUClient, so the arming mode is observed on the client itself."""
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord.hass = MagicMock()
    coord.entry = MagicMock()
    coord.entry.data = data
    coord._spin_from_entry = MagicMock(return_value="1234")
    coord._refresh_mbb_command_capabilities = AsyncMock()
    client = VWEUClient(MagicMock(), "u@e.com", "", "1234")
    client._brand = data[CONF_BRAND]
    coord._cariad_client = client
    asyncio.run(coord._arm_supplementary_channels())
    return coord, client


class TestArmingMode:
    @pytest.mark.parametrize("strategy", ["device_grant", "auth0"])
    def test_audi_native_signin_arms_fallback_only(self, strategy):
        coord, client = _armed_coord(_data("audi", strategy))
        assert client._mbb_command_target() is None         # normal path first
        assert client.mbb_fallback_connector() is not None  # Car-Net behind it
        assert getattr(client, "_mbb_command", None) is None
        # no operationList warm-up: entity gating stays on the main path
        coord._refresh_mbb_command_capabilities.assert_not_awaited()

    def test_vw_entry_stays_mbb_first(self):
        _coord, client = _armed_coord(_data("volkswagen", "device_grant"))
        assert client._mbb_command_target() is not None
        assert client.mbb_fallback_connector() is None

    def test_audi_portal_entry_unchanged(self):
        # no native sign-in block -> portal entry, channel mode as before
        _coord, client = _armed_coord(_data("audi", None))
        assert client._mbb_command_target() is not None
        assert client.mbb_fallback_connector() is None

    def test_explicit_fallback_flag_still_works(self):
        d = _data("audi", "device_grant", **{CONF_MBB_COMMAND_FALLBACK: True})
        _coord, client = _armed_coord(d)
        assert client._mbb_command_target() is None
        assert client.mbb_fallback_connector() is not None


class TestClimateGoesToMainPath:
    def test_climate_start_uses_main_path_not_mbb(self):
        _coord, client = _armed_coord(_data("audi", "auth0"))
        client._post = AsyncMock(return_value={"data": {"requestId": "r1"}})
        client._get = AsyncMock(return_value={})
        client._await_bff_command = AsyncMock(return_value=None)
        client._vehicle_bases = {}
        client._v2_command_paths = {}
        fb = client.mbb_fallback_connector()
        fb.command_start_climate = AsyncMock()
        asyncio.run(client.command_start_climate(_VIN))
        client._post.assert_awaited()
        fb.command_start_climate.assert_not_awaited()


def _dispatch_coord(data: dict, primary_error: Exception | None):
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord.hass = MagicMock()
    coord.entry = MagicMock()
    coord.entry.data = data
    coord._vehicles_lock = threading.Lock()
    coord._started = True
    coord._was_available = True
    coord.vehicles = {_VIN: {}}
    coord.async_request_refresh = AsyncMock()
    client = MagicMock()
    client.command_start_climate = AsyncMock(side_effect=primary_error)
    fb = MagicMock()
    fb.command_start_climate = AsyncMock()
    client.mbb_fallback_connector = MagicMock(return_value=fb)
    coord._cariad_client = client
    coord._fb = fb
    return coord


class TestFallbackOnRefusal:
    def test_main_path_refuses_403_then_mbb_used_once(self):
        coord = _dispatch_coord(
            _data("audi", "device_grant"), APIError(403, "https://bff/x", "")
        )
        asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        coord._cariad_client.command_start_climate.assert_awaited_once()
        coord._fb.command_start_climate.assert_awaited_once()

    @pytest.mark.parametrize("err", [
        APIError(500, "https://bff/x", ""),
        APIError(404, "https://bff/x", ""),
        APIError(429, "https://bff/x", ""),
        TimeoutError("accepted, outcome unknown"),
    ])
    def test_unknown_or_non_refusal_outcome_never_sent_twice(self, err):
        coord = _dispatch_coord(_data("audi", "device_grant"), err)
        with pytest.raises((HomeAssistantError, TimeoutError)):
            asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        coord._fb.command_start_climate.assert_not_awaited()

    def test_vw_entry_no_retry_wiring_on_403(self):
        # VW stays MBB first; no fallback slot is armed, so a main-path 403
        # does not trigger a second send.
        coord = _dispatch_coord(
            _data("volkswagen", "device_grant"), APIError(403, "https://bff/x", "")
        )
        with pytest.raises(HomeAssistantError):
            asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        coord._fb.command_start_climate.assert_not_awaited()

    def test_audi_portal_entry_no_retry_wiring_on_403(self):
        coord = _dispatch_coord(_data("audi", None), APIError(403, "https://bff/x", ""))
        with pytest.raises(HomeAssistantError):
            asyncio.run(coord._cariad_cmd(_VIN, "command_start_climate"))
        coord._fb.command_start_climate.assert_not_awaited()
