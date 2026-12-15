# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#922 — persistent per-seat selection for climate pre-conditioning.

The ``start_climate_control`` service already accepts ``seat_fl/fr/rl/rr``, but
the plain climate entity (turn on) and the ``start_climatisation`` service heat
whatever zones the car reports by default. This adds a stored per-seat choice
(four CONFIG switches, kept in ``entry.options``) that the climate start reads,
so turning climate on from the UI or an automation pre-heats exactly the chosen
seats. Audi + VW EU only — other backends drop the zone flags.
"""
from __future__ import annotations

import types
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.coordinator import VagConnectCoordinator

VIN = "WAUZZZTESTVHN0001"


def _coord(brand: str = "audi") -> VagConnectCoordinator:
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord.entry = types.SimpleNamespace(data={"brand": brand}, options={})

    def _update(entry: object, *, options: dict) -> None:
        entry.options = options  # type: ignore[attr-defined]

    coord.hass = MagicMock()
    coord.hass.config_entries.async_update_entry = _update
    coord._ppe_climate_kwargs = MagicMock(return_value={})  # type: ignore[method-assign]
    coord._cariad_cmd_optimistic = AsyncMock()  # type: ignore[method-assign]
    coord.async_start_climate_control = AsyncMock()  # type: ignore[method-assign]
    return coord


class TestSeatSelectionStore:
    def test_round_trip_one_seat(self) -> None:
        coord = _coord()
        coord.set_climate_seat(VIN, "fl", True)
        assert coord.is_climate_seat_on(VIN, "fl") is True
        for pos in ("fr", "rl", "rr"):
            assert coord.is_climate_seat_on(VIN, pos) is False

    def test_default_all_off(self) -> None:
        coord = _coord()
        assert coord._climate_seat_selection(VIN) == {
            "fl": False, "fr": False, "rl": False, "rr": False,
        }

    def test_selection_is_per_vin(self) -> None:
        coord = _coord()
        coord.set_climate_seat(VIN, "fl", True)
        other = "WAUZZZTESTVHN0002"
        assert coord.is_climate_seat_on(other, "fl") is False


class TestClimateStartRouting:
    @pytest.mark.asyncio
    async def test_no_seats_uses_plain_start(self) -> None:
        coord = _coord()
        await coord.async_start_climatisation(VIN)
        coord.async_start_climate_control.assert_not_awaited()
        coord._cariad_cmd_optimistic.assert_awaited_once()
        assert coord._cariad_cmd_optimistic.await_args.args[:2] == (
            VIN, "command_start_climate",
        )

    @pytest.mark.asyncio
    async def test_selected_seats_route_to_rich_start(self) -> None:
        coord = _coord()
        coord.set_climate_seat(VIN, "fl", True)
        coord.set_climate_seat(VIN, "rr", True)
        await coord.async_start_climatisation(VIN)
        coord._cariad_cmd_optimistic.assert_not_awaited()
        coord.async_start_climate_control.assert_awaited_once_with(
            VIN, seat_fl=True, seat_fr=False, seat_rl=False, seat_rr=True,
        )

    @pytest.mark.asyncio
    async def test_non_cariad_brand_never_routes(self) -> None:
        # A stale seat option on a non-Audi/VW entry must not reroute (and must
        # not risk recursion through async_start_climate_control's fallback).
        coord = _coord(brand="skoda")
        coord.set_climate_seat(VIN, "fl", True)
        await coord.async_start_climatisation(VIN)
        coord.async_start_climate_control.assert_not_awaited()
        coord._cariad_cmd_optimistic.assert_awaited_once()


class TestSeatSwitchDelegates:
    """The switch is a thin CONFIG toggle over the coordinator store."""

    def _switch(self, pos: str = "fl"):
        from custom_components.vag_connect.switch import VagClimateSeatSelectSwitch

        sw = VagClimateSeatSelectSwitch.__new__(VagClimateSeatSelectSwitch)
        sw._vin = VIN
        sw._pos = pos
        sw.coordinator = MagicMock()
        sw.async_write_ha_state = MagicMock()
        return sw

    def test_is_on_reads_coordinator(self) -> None:
        sw = self._switch()
        sw.coordinator.is_climate_seat_on.return_value = True
        assert sw.is_on is True
        sw.coordinator.is_climate_seat_on.assert_called_once_with(VIN, "fl")

    @pytest.mark.asyncio
    async def test_turn_on_sets_true(self) -> None:
        sw = self._switch("rr")
        await sw.async_turn_on()
        sw.coordinator.set_climate_seat.assert_called_once_with(VIN, "rr", True)
        sw.async_write_ha_state.assert_called_once()

    @pytest.mark.asyncio
    async def test_turn_off_sets_false(self) -> None:
        sw = self._switch("rl")
        await sw.async_turn_off()
        sw.coordinator.set_climate_seat.assert_called_once_with(VIN, "rl", False)
        sw.async_write_ha_state.assert_called_once()
