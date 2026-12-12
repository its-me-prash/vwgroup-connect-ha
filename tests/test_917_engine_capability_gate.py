# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2394 — remote engine start/stop capability + brand gate.

A petrol A6/S6 that reports no remote-start
capability, the "Start engine" service hits ``POST .../engine/{VIN}/start``
and gets a 400/502 that reads like an integration bug. The honest answer is
a ``feature_not_supported`` ServiceValidationError, decided before the command
is ever dispatched — the same brand + tri-state capability gate
``async_unlock_trunk`` already uses (see ``test_4712_porsche_unlock_trunk``).

Wiring only: the engine wire format is covered by ``test_v1140_audi_pack``.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from homeassistant.exceptions import ServiceValidationError

from custom_components.vag_connect.coordinator import VagConnectCoordinator

VIN = "WAUZZZTESTVHN0001"


def _coord(brand: str = "audi", *, cap: bool | None = None) -> VagConnectCoordinator:
    """A coordinator stubbed down to what the engine gate touches."""
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord.entry = MagicMock()
    coord.entry.data = {"brand": brand}
    coord.vehicles = {VIN: {}}
    coord._cariad_cmd = AsyncMock()  # type: ignore[method-assign]
    coord.command_capability_supported = MagicMock(  # type: ignore[method-assign]
        return_value=cap
    )
    return coord


class TestRouting:
    @pytest.mark.asyncio
    async def test_start_routes_to_command_engine_start(self) -> None:
        coord = _coord()
        await coord.async_engine_start(VIN)
        coord._cariad_cmd.assert_awaited_once_with(VIN, "command_engine_start")

    @pytest.mark.asyncio
    async def test_stop_routes_to_command_engine_stop(self) -> None:
        coord = _coord()
        await coord.async_engine_stop(VIN)
        coord._cariad_cmd.assert_awaited_once_with(VIN, "command_engine_stop")


class TestBrandGate:
    @pytest.mark.parametrize(
        "brand", ["volkswagen", "skoda", "seat", "cupra", "porsche", "volkswagen_na", ""]
    )
    @pytest.mark.asyncio
    async def test_non_audi_brand_rejected(self, brand: str) -> None:
        coord = _coord(brand=brand)
        with pytest.raises(ServiceValidationError) as err:
            await coord.async_engine_start(VIN)
        assert err.value.translation_key == "feature_not_supported"
        coord._cariad_cmd.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_brand_match_is_case_insensitive(self) -> None:
        coord = _coord(brand="Audi")
        await coord.async_engine_start(VIN)
        coord._cariad_cmd.assert_awaited_once()


class TestCapabilityGate:
    @pytest.mark.asyncio
    async def test_explicit_false_blocks_start(self) -> None:
        coord = _coord(cap=False)
        with pytest.raises(ServiceValidationError) as err:
            await coord.async_engine_start(VIN)
        assert err.value.translation_key == "feature_not_supported"
        coord._cariad_cmd.assert_not_awaited()
        coord.command_capability_supported.assert_called_once_with(
            VIN, "command_engine_start"
        )

    @pytest.mark.asyncio
    async def test_explicit_false_blocks_stop(self) -> None:
        coord = _coord(cap=False)
        with pytest.raises(ServiceValidationError) as err:
            await coord.async_engine_stop(VIN)
        assert err.value.translation_key == "feature_not_supported"
        coord._cariad_cmd.assert_not_awaited()
        coord.command_capability_supported.assert_called_once_with(
            VIN, "command_engine_stop"
        )

    @pytest.mark.parametrize("gate", [True, None])
    @pytest.mark.asyncio
    async def test_true_and_unknown_both_pass(self, gate: bool | None) -> None:
        """Tri-state: only an explicit False blocks. None (empty capability
        cache) must never block an Audi engine command."""
        coord = _coord(cap=gate)
        await coord.async_engine_start(VIN)
        coord._cariad_cmd.assert_awaited_once()
