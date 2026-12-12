# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2394 — an aux-heating-only car must not 404 on climatisation/start.

A petrol A6/S6 that reports ``auxiliaryHeating`` but
no ``climatisation`` capability still had its climate start sent to
``POST .../climatisation/start`` → 404. The myAudi app drives the engine
pre-heater for such cars. So when the car explicitly lacks the climatisation
capability AND advertises the pre-heater, route the generic climate start/stop
to the aux-heating command instead.

Conservative: only an explicit climatisation ``False`` *and* an explicit aux
``True`` reroute. Unknown (``None``) capabilities stay on the normal path —
we cannot know better, and must not change behaviour for the common case.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.coordinator import VagConnectCoordinator

VIN = "WAUZZZTESTVHN0001"


def _coord(*, climate: bool | None, aux: bool | None) -> VagConnectCoordinator:
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord.entry = MagicMock()
    coord.entry.data = {"brand": "audi"}
    coord.vehicles = {VIN: {}}
    caps = {"command_start_climate": climate, "command_start_aux_heating": aux}
    coord.command_capability_supported = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda _vin, cmd: caps.get(cmd)
    )
    coord._ppe_climate_kwargs = MagicMock(return_value={})  # type: ignore[method-assign]
    coord._cariad_cmd_optimistic = AsyncMock()  # type: ignore[method-assign]
    coord.async_start_aux_heating = AsyncMock()  # type: ignore[method-assign]
    coord.async_stop_aux_heating = AsyncMock()  # type: ignore[method-assign]
    return coord


class TestAuxOnlyRoute:
    @pytest.mark.asyncio
    async def test_start_routes_to_aux_when_climatisation_absent(self) -> None:
        coord = _coord(climate=False, aux=True)
        await coord.async_start_climatisation(VIN)
        coord.async_start_aux_heating.assert_awaited_once_with(VIN)
        coord._cariad_cmd_optimistic.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stop_routes_to_aux_when_climatisation_absent(self) -> None:
        coord = _coord(climate=False, aux=True)
        await coord.async_stop_climatisation(VIN)
        coord.async_stop_aux_heating.assert_awaited_once_with(VIN)
        coord._cariad_cmd_optimistic.assert_not_awaited()


class TestNormalPathUnchanged:
    @pytest.mark.parametrize("climate", [True, None])
    @pytest.mark.asyncio
    async def test_start_uses_climatisation_when_supported_or_unknown(
        self, climate: bool | None
    ) -> None:
        coord = _coord(climate=climate, aux=True)
        await coord.async_start_climatisation(VIN)
        coord.async_start_aux_heating.assert_not_awaited()
        coord._cariad_cmd_optimistic.assert_awaited_once()
        args = coord._cariad_cmd_optimistic.await_args.args
        assert args[:2] == (VIN, "command_start_climate")

    @pytest.mark.asyncio
    async def test_no_aux_route_without_explicit_aux_support(self) -> None:
        # climatisation explicitly absent but aux unknown → do NOT invent an
        # aux command; stay on the normal path (entity is hidden anyway).
        coord = _coord(climate=False, aux=None)
        await coord.async_start_climatisation(VIN)
        coord.async_start_aux_heating.assert_not_awaited()
        coord._cariad_cmd_optimistic.assert_awaited_once()
