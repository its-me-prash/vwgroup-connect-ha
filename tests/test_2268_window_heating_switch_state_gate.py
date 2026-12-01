# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2268 — the window heating switch on Volkswagen and Audi.

Their capability list has no window heating id of its own, so the switch was
offered whenever ``climatisation`` was listed. An A6 e-tron with no window
heating state refused the command. Where climatisation is the only sign, the
switch now also needs a reported window heating state; everything else keeps
today's gate.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.vag_connect import coordinator as coord_mod
from custom_components.vag_connect import switch as switch_mod
from custom_components.vag_connect.coordinator import VagConnectCoordinator

VIN = "WAUZZZTESTVIN0001"


class _Client:
    async def command_start_climate(self, *_a, **_k): ...
    async def command_stop_climate(self, *_a, **_k): ...
    async def command_start_window_heating(self, *_a, **_k): ...
    async def command_stop_window_heating(self, *_a, **_k): ...


def _fake_coord(brand: str, caps: dict[str, bool | None]):
    """Enough of a coordinator for the real ``window_heating_rests_on_climatisation``."""
    return SimpleNamespace(
        entry=SimpleNamespace(data={"brand": brand}),
        vehicle_supports_capability=lambda _vin, cap: caps.get(cap),
    )


def _rests(brand: str, caps: dict[str, bool | None], car_net: bool = False) -> bool:
    fake = _fake_coord(brand, caps)
    channel = object() if car_net else None
    with patch.object(coord_mod, "_mbb_command_channel_client", return_value=channel):
        return VagConnectCoordinator.window_heating_rests_on_climatisation(fake, VIN)


@pytest.mark.parametrize("brand", ["volkswagen", "audi"])
def test_climatisation_only_rests_on_climatisation(brand):
    assert _rests(brand, {"climatisation": True}) is True


@pytest.mark.parametrize("caps", [
    {"climatisation": True, "windowHeating": True},   # explicit id listed
    {},                                                  # list not loaded
    {"climatisation": None},                             # unknown
    {"climatisation": False},                            # climatisation absent
])
def test_other_capability_states_do_not(caps):
    assert _rests("audi", caps) is False


@pytest.mark.parametrize("brand", ["volkswagen", "audi"])
def test_entry_with_a_car_net_channel_is_left_alone(brand):
    # Also while its service list is missing: Car-Net cars may report no
    # window heating state at all.
    assert _rests(brand, {"climatisation": True}, car_net=True) is False


def test_real_channel_lookup_without_car_net():
    # Unpatched: a client without Car-Net strategy or flag is not a channel.
    fake = _fake_coord("audi", {"climatisation": True})
    fake._cariad_client = SimpleNamespace(_tokens=SimpleNamespace(strategy="auth0"))
    assert VagConnectCoordinator.window_heating_rests_on_climatisation(fake, VIN) is True
    fake._cariad_client._tokens.strategy = "mbb"
    assert VagConnectCoordinator.window_heating_rests_on_climatisation(fake, VIN) is False


@pytest.mark.parametrize("brand", ["seat", "cupra", "skoda", ""])
def test_brands_with_their_own_window_heating_id_are_left_alone(brand):
    assert _rests(brand, {"climatisation": True}) is False


def _build(vehicle: dict, rests: bool) -> set[str]:
    coord = MagicMock()
    coord.is_companion = MagicMock(return_value=False)
    coord.is_read_only = MagicMock(return_value=False)
    coord.command_capability_supported = MagicMock(return_value=True)
    coord.command_method_available = MagicMock(return_value=True)
    coord.window_heating_rests_on_climatisation = MagicMock(return_value=rests)
    coord._cariad_client = _Client()
    coord.vehicles = coord.data = {VIN: dict(vehicle)}
    entry = MagicMock()
    entry.runtime_data = coord
    entry.data = {"brand": "audi"}
    entry.options = {}
    built: list = []

    def spawner(_entry, _coord, _add, build):
        built.extend(build(VIN, dict(vehicle)))

    with patch("homeassistant.helpers.entity_registry.async_get", return_value=MagicMock()), \
            patch.object(switch_mod, "register_dynamic_spawner", spawner):
        asyncio.run(switch_mod.async_setup_entry(
            MagicMock(), entry, lambda e, **_k: built.extend(e),
        ))
    return {type(e).__name__ for e in built}


def test_no_state_and_climatisation_only_hides_the_switch():
    names = _build({"vin": VIN}, rests=True)
    assert "VagWindowHeatingSwitch" not in names
    # The climatisation switch is not touched.
    assert "VagClimatisationSwitch" in names


@pytest.mark.parametrize("field", ["window_heating_front", "window_heating_back"])
@pytest.mark.parametrize("value", [False, True])
def test_a_reported_state_keeps_the_switch(field, value):
    assert "VagWindowHeatingSwitch" in _build({"vin": VIN, field: value}, rests=True)


def test_other_cars_keep_the_switch_without_state():
    assert "VagWindowHeatingSwitch" in _build({"vin": VIN}, rests=False)
