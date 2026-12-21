# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2765 — Škoda official public-API commands on a read-only portal primary.

A Škoda car whose native mysmob login fails at the token exchange falls back to
the read-only EU-Data-Act portal (strategy ``data_act_portal``). mysmob is now
being retired for third-party clients, but the owner can paste a MyŠkoda
public-API X-API-Key, which the official channel uses for BOTH reads and the six
commands it implements (charge / climate / active-ventilation start+stop).

Before this fix ``is_read_only()`` forced read-only for every portal strategy
with only an MBB exception, so command entities were never created and a command
was refused before dispatch — the official command path was unreachable. These
pin:
  * the ``is_read_only()`` exception for an armed official channel (mirrors MBB),
  * the ``mysmob_only`` opt-out and the no-key regression (still read-only),
  * the command-capability gate narrowing the spawned entities to exactly the
    six official commands (lock / aux-heating / window-heating stay hidden),
  * that a working-mysmob Škoda is unaffected (gate returns None → BFF decides).
"""
from __future__ import annotations

from unittest.mock import MagicMock

from custom_components.vag_connect.cariad.models import TokenSet
from custom_components.vag_connect.const import (
    CONF_BRAND,
    CONF_SKODA_OFFICIAL_API_KEY,
    CONF_SKODA_OFFICIAL_KEYS,
    CONF_SKODA_OFFICIAL_MODE,
)
from custom_components.vag_connect.coordinator import VagConnectCoordinator


def _coord(
    strategy: str,
    *,
    brand: str = "skoda",
    manual_key: str = "KEY-abc",
    keys_by_vin: dict | None = None,
    mode: str = "auto",
    official_armed: bool = True,
    has_key: bool = True,
) -> VagConnectCoordinator:
    """A coordinator built via __new__ (no I/O), wired for is_read_only +
    command_capability_supported. Methods and class attributes resolve because
    it is a real instance; only ``entry`` and ``_cariad_client`` are populated."""
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    data: dict = {
        CONF_BRAND: brand,
        "read_only_mode": False,
        CONF_SKODA_OFFICIAL_MODE: mode,
    }
    if manual_key:
        data[CONF_SKODA_OFFICIAL_API_KEY] = manual_key
    if keys_by_vin:
        data[CONF_SKODA_OFFICIAL_KEYS] = keys_by_vin
    coord.entry = MagicMock()
    coord.entry.data = data
    coord.entry.options = {}
    coord.vehicles = {}

    client = MagicMock()
    client._tokens = TokenSet(
        access_token="eu-data-act-portal-cookie-session",
        refresh_token="",
        id_token="",
        strategy=strategy,
    )
    client._mbb_command = None  # no MBB channel — keep the MBB gate at None
    if official_armed:
        official = MagicMock()
        official.has_key_for = MagicMock(return_value=has_key)
        client._supplementary_official = official
    else:
        client._supplementary_official = None
    coord._cariad_client = client
    return coord


# ── is_read_only — the gate ──────────────────────────────────────────────────

def test_portal_skoda_with_official_key_is_not_read_only() -> None:
    c = _coord("data_act_portal")
    assert c.is_read_only() is False  # commands enabled via the official channel


def test_portal_skoda_device_grant_also_opens() -> None:
    c = _coord("device_grant_portal")
    assert c.is_read_only() is False


def test_portal_skoda_without_a_key_stays_read_only() -> None:
    c = _coord("data_act_portal", manual_key="", official_armed=False)
    assert c.is_read_only() is True  # no official path → structural read-only


def test_portal_skoda_mysmob_only_mode_stays_read_only() -> None:
    # The user turned the official channel off → respect it, stay read-only.
    c = _coord("data_act_portal", mode="mysmob_only")
    assert c.is_read_only() is True


def test_portal_skoda_per_vin_key_opens() -> None:
    c = _coord(
        "data_act_portal",
        manual_key="",
        keys_by_vin={"VIN1": {"key": "K"}},
    )
    assert c.is_read_only() is False  # a per-VIN key is a key too


def test_non_skoda_portal_unaffected() -> None:
    # A VW portal entry must NOT be opened by the Škoda-only exception.
    c = _coord("data_act_portal", brand="volkswagen")
    assert c.is_read_only() is True


# ── _skoda_official_commands_armed ───────────────────────────────────────────

def test_armed_true_with_manual_key() -> None:
    assert _coord("data_act_portal")._skoda_official_commands_armed() is True


def test_armed_false_without_connector() -> None:
    c = _coord("data_act_portal", official_armed=False)
    assert c._skoda_official_commands_armed() is False


# ── _skoda_official_command_capability — narrows to the six ──────────────────

def test_capability_true_for_the_six_official_commands() -> None:
    c = _coord("data_act_portal")
    for cmd in (
        "command_start_charging",
        "command_stop_charging",
        "command_start_climate",
        "command_stop_climate",
        "command_start_active_ventilation",
        "command_stop_active_ventilation",
    ):
        assert c._skoda_official_command_capability("VIN1", cmd) is True, cmd


def test_capability_false_for_commands_without_an_official_route() -> None:
    c = _coord("data_act_portal")
    for cmd in (
        "command_lock",
        "command_unlock",
        "command_start_aux_heating",
        "command_start_window_heating",
        "command_set_target_soc",
    ):
        assert c._skoda_official_command_capability("VIN1", cmd) is False, cmd


def test_capability_false_when_vin_has_no_key() -> None:
    c = _coord("data_act_portal", has_key=False)
    assert c._skoda_official_command_capability("VIN1", "command_start_climate") is False


def test_capability_none_for_working_mysmob_skoda() -> None:
    # A normal (non-portal) strategy → gate returns None so the BFF caps decide.
    c = _coord("idk", official_armed=True)
    assert c._skoda_official_command_capability("VIN1", "command_start_climate") is None


def test_capability_none_when_not_armed() -> None:
    c = _coord("data_act_portal", official_armed=False, manual_key="")
    assert c._skoda_official_command_capability("VIN1", "command_start_climate") is None


# ── wiring: command_capability_supported consults the official gate ──────────

def test_command_capability_supported_uses_official_gate() -> None:
    c = _coord("data_act_portal")
    # climate is one of the six → shown; lock has no official route → hidden.
    assert c.command_capability_supported("VIN1", "command_start_climate") is True
    assert c.command_capability_supported("VIN1", "command_lock") is False
