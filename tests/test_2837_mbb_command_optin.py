# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2837 — opt-in wiring for the EU-DP MBB S-PIN command path.

The #1766/#2835 gate (`VWEUClient._eudp_command_refused`) keeps an S-PIN
command refused for a car whose operationList came from the EU-DP host
(``mal-3a``) until the owner opts that VIN in — a wrong S-PIN on that host,
confirmed beyond one car for nobody, can lock the vehicle PIN.

#2835 shipped the gate reading ``self.mbb_eudp_command_optin_vins`` but nothing
ever populated it (empty default = nobody opted in). This wires the owner's
opt-in from config onto the command-capable client(s):

- ``VagConnectCoordinator._apply_mbb_eudp_command_optin`` reads
  ``CONF_MBB_EUDP_COMMAND_OPTIN_VINS`` (options-then-data) and threads the
  normalized VIN set onto the client and its MBB sub-connectors, idempotent and
  fail-soft, like the other ``_apply_*`` hooks.
- the options flow shows the field only when the MBB command channel is armed
  (the EU-DP-portal-primary case the gate holds back), with the PIN-lock caveat.

Fail-closed is the whole point: anything missing/garbled → empty set → refused.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.vag_connect.cariad._mbb import MBB_COMMANDS
from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.config_flow import VagConnectOptionsFlow
from custom_components.vag_connect.const import (
    CONF_BRAND,
    CONF_MBB_COMMAND_CHANNEL,
    CONF_MBB_EUDP_COMMAND_OPTIN_VINS,
    CONF_SCAN_INTERVAL,
)
from custom_components.vag_connect.coordinator import VagConnectCoordinator

VIN = "WVWZZZ1KZAW000000"
VIN2 = "WVWZZZ1KZAW999999"


# ── coordinator apply: config → client attribute ────────────────────────────

def _coord(options=None, data=None, client=None) -> VagConnectCoordinator:
    c = VagConnectCoordinator.__new__(VagConnectCoordinator)
    c.entry = MagicMock()
    c.entry.data = {**(data or {})}
    c.entry.options = {**(options or {})}
    c._cariad_client = client
    return c


def _client_with_subs():
    """A client plus a command sub-connector and an armed fallback."""
    return SimpleNamespace(
        _mbb_command=SimpleNamespace(),
        _mbb_fallback=SimpleNamespace(),
    )


def test_apply_threads_optin_from_options_onto_client_and_subs():
    client = _client_with_subs()
    c = _coord(options={CONF_MBB_EUDP_COMMAND_OPTIN_VINS: [VIN]}, client=client)
    asyncio.run(c._apply_mbb_eudp_command_optin())
    assert client.mbb_eudp_command_optin_vins == {VIN}
    # threaded onto the MBB sub-connectors too — the command may run on either
    assert client._mbb_command.mbb_eudp_command_optin_vins == {VIN}
    assert client._mbb_fallback.mbb_eudp_command_optin_vins == {VIN}


def test_apply_reads_data_when_options_absent():
    client = SimpleNamespace()
    c = _coord(data={CONF_MBB_EUDP_COMMAND_OPTIN_VINS: [VIN]}, client=client)
    asyncio.run(c._apply_mbb_eudp_command_optin())
    assert client.mbb_eudp_command_optin_vins == {VIN}


def test_apply_normalizes_case_and_separators():
    client = SimpleNamespace()
    # a comma/space string with mixed case → normalized upper set
    c = _coord(options={CONF_MBB_EUDP_COMMAND_OPTIN_VINS: f"{VIN.lower()}, {VIN2}"},
               client=client)
    asyncio.run(c._apply_mbb_eudp_command_optin())
    assert client.mbb_eudp_command_optin_vins == {VIN, VIN2}


def test_apply_failclosed_on_garbage_and_empty():
    for raw in (None, "", [], "   ", 12345, {"nope": 1}):
        client = SimpleNamespace()
        c = _coord(options={CONF_MBB_EUDP_COMMAND_OPTIN_VINS: raw}, client=client)
        asyncio.run(c._apply_mbb_eudp_command_optin())
        assert client.mbb_eudp_command_optin_vins == set(), raw


def test_apply_no_client_is_failsoft():
    c = _coord(options={CONF_MBB_EUDP_COMMAND_OPTIN_VINS: [VIN]}, client=None)
    # must not raise
    asyncio.run(c._apply_mbb_eudp_command_optin())


# ── end-to-end: the config value actually opens/closes the real gate ─────────

def _real_eudp_client() -> VWEUClient:
    c = VWEUClient.__new__(VWEUClient)
    c.mbb_eudp_oplist_vins = {VIN}       # this car's list came from the EU-DP host
    c.mbb_eudp_command_optin_vins = set()
    return c


def test_optin_wires_the_gate_open_end_to_end():
    start = MBB_COMMANDS["aux_heating_start"]   # needs_spin True
    assert start.needs_spin is True

    client = _real_eudp_client()
    # BOTH cars' lists came from the EU-DP host, so both are gated by default
    client.mbb_eudp_oplist_vins = {VIN, VIN2}
    # default: nobody opted in → the S-PIN command is refused on the EU-DP host
    assert client._eudp_command_refused(VIN, start) is True

    # owner opts ONE VIN in via config → the gate opens for that VIN only
    c = _coord(options={CONF_MBB_EUDP_COMMAND_OPTIN_VINS: [VIN]}, client=client)
    asyncio.run(c._apply_mbb_eudp_command_optin())
    assert client._eudp_command_refused(VIN, start) is False

    # the OTHER EU-DP car, not opted in, stays refused — opt-in is strictly per-car
    assert client._eudp_command_refused(VIN2, start) is True

    # clearing the opt-in closes the gate again
    c2 = _coord(options={CONF_MBB_EUDP_COMMAND_OPTIN_VINS: []}, client=client)
    asyncio.run(c2._apply_mbb_eudp_command_optin())
    assert client._eudp_command_refused(VIN, start) is True


def test_optin_does_not_open_no_spin_or_non_eudp():
    stop = MBB_COMMANDS["aux_heating_stop"]     # needs_spin False
    assert stop.needs_spin is False
    client = _real_eudp_client()
    c = _coord(options={CONF_MBB_EUDP_COMMAND_OPTIN_VINS: [VIN]}, client=client)
    asyncio.run(c._apply_mbb_eudp_command_optin())
    # no-S-PIN command was never gated → still allowed, opt-in irrelevant
    assert client._eudp_command_refused(VIN, stop) is False
    # a car NOT on the EU-DP host is unaffected by opt-in either way
    client.mbb_eudp_oplist_vins = set()
    assert client._eudp_command_refused(VIN, MBB_COMMANDS["aux_heating_start"]) is False


def test_optin_is_case_robust_against_vin_casing():
    # #2837 crosscheck hardening: the coordinator upper-cases the opt-in set, so
    # the gate must honour a valid opt-in even when the VIN reaches it lower-cased.
    # The oplist is populated from the same vin, so it stays case-consistent — this
    # exercises only the opt-in comparison, never the oplist (fail-open) side.
    start = MBB_COMMANDS["aux_heating_start"]   # needs_spin True
    lower = VIN.lower()
    client = VWEUClient.__new__(VWEUClient)
    client.mbb_eudp_oplist_vins = {lower}       # same source as the gate's vin
    client.mbb_eudp_command_optin_vins = set()
    # owner opts the VIN in; the coordinator upper-cases it
    c = _coord(options={CONF_MBB_EUDP_COMMAND_OPTIN_VINS: lower}, client=client)
    asyncio.run(c._apply_mbb_eudp_command_optin())
    assert client.mbb_eudp_command_optin_vins == {VIN}
    # the gate receives the lower-cased vin but must still open (opt-in honoured)
    assert client._eudp_command_refused(lower, start) is False
    # a different EU-DP car, not opted in, still stays refused
    client.mbb_eudp_oplist_vins = {lower, VIN2.lower()}
    assert client._eudp_command_refused(VIN2.lower(), start) is True


# ── options flow: field shown only when the command channel is armed ─────────

def _entry(data=None, options=None):
    entry = MagicMock()
    entry.data = {CONF_SCAN_INTERVAL: 5, CONF_BRAND: "volkswagen", **(data or {})}
    entry.options = options if options is not None else {}
    entry.runtime_data = MagicMock()
    entry.runtime_data.vehicles = {VIN: {"vin": VIN}}
    return entry


def _schema_keys(result) -> set[str]:
    return {str(k) for k in result["data_schema"].schema}


def test_optin_field_shown_only_when_command_channel_armed():
    armed = _entry(data={CONF_MBB_COMMAND_CHANNEL: True})
    res = asyncio.run(VagConnectOptionsFlow(armed).async_step_init(None))
    assert CONF_MBB_EUDP_COMMAND_OPTIN_VINS in _schema_keys(res)

    off = _entry()  # no command channel → no S-PIN-command opt-in field
    res2 = asyncio.run(VagConnectOptionsFlow(off).async_step_init(None))
    assert CONF_MBB_EUDP_COMMAND_OPTIN_VINS not in _schema_keys(res2)


def test_optin_field_prefilled_options_then_data():
    armed = _entry(
        data={CONF_MBB_COMMAND_CHANNEL: True,
              CONF_MBB_EUDP_COMMAND_OPTIN_VINS: "DATAVIN"},
        options={CONF_MBB_EUDP_COMMAND_OPTIN_VINS: VIN},
    )
    res = asyncio.run(VagConnectOptionsFlow(armed).async_step_init(None))
    default = next(
        (k.default() if callable(getattr(k, "default", None)) else None)
        for k in res["data_schema"].schema
        if str(k) == CONF_MBB_EUDP_COMMAND_OPTIN_VINS
    )
    assert default == VIN  # options win over data


def test_optin_field_persists_on_submit():
    armed = _entry(data={CONF_MBB_COMMAND_CHANNEL: True})
    flow = VagConnectOptionsFlow(armed)
    with patch.object(
        flow, "async_create_entry", return_value={"type": "create_entry"}
    ) as save:
        asyncio.run(flow.async_step_init(
            {CONF_SCAN_INTERVAL: 5, CONF_MBB_EUDP_COMMAND_OPTIN_VINS: VIN}
        ))
    assert save.call_args.kwargs["data"][CONF_MBB_EUDP_COMMAND_OPTIN_VINS] == VIN
