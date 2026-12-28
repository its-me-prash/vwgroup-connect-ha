# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure classification core of the read-only MBB capability probe (#584, #2833).

Why this file exists: grounding the MBB command path on real cars has to stop
being a guess per owner and become a per-VIN, per-brand capability matrix, where
every cell carries its proof. The probe a tester runs is read-only by
construction — it reads the operationList and does safe GETs, never a command,
never the S-PIN three-leg — and this is the part that turns those raw answers
into matrix cells without touching the network.

The decisions pinned here are the ones a wrong guess already cost us on the
thread:
- "granted in the operationList" is NOT "usable with this client": a service can
  be ENABLED for the primary user yet answer 403 on the data plane because the
  app's system id is denied (``CF.security.9007`` / rolesandrights). That is a
  distinct verdict from a plain deny.
- age/era is read from the service HOST, not assumed from the model year — a
  ``/fs-car/`` base is the legacy Car-Net plane, an ``/api/bs/`` base the modern
  one. An EU-DP car can expose either, so the host is the only honest signal.
- a service that exposes a command (LOCK, P_START…) is flagged, but the probe
  still only ever carries a GET result for it. Nothing here can represent a
  command having been sent.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
from typing import Any

import pytest

_PROBE = pathlib.Path("scripts/mbb_capability_probe.py")


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("_mbb_capability_probe", _PROBE)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_mbb_capability_probe"] = mod
    spec.loader.exec_module(mod)
    return mod


H = _load()


# ── is_command_op: reads start G_, commands are P_/LOCK/UNLOCK ───────────────

@pytest.mark.parametrize("op_id", ["P_START", "P_START_CLIMA_EL", "P_STOP", "LOCK", "UNLOCK"])
def test_command_ops_are_flagged(op_id: str) -> None:
    assert H.is_command_op(op_id) is True


@pytest.mark.parametrize("op_id", ["G_STATUS", "G_DATA", "G_FIND_CAR", "g_status"])
def test_read_ops_are_not_commands(op_id: str) -> None:
    assert H.is_command_op(op_id) is False


# ── host_era: the plane is read from the host, never assumed ─────────────────

def test_fs_car_host_is_legacy() -> None:
    assert H.host_era("https://msg.volkswagen.de/fs-car/bs/cf/v1/Vw/DE/vehicles/X") == "legacy"


def test_api_bs_host_is_modern() -> None:
    assert H.host_era("https://mal-1a.prd.ece.vwg-connect.com/api/bs/climatisation/v1") == "modern"


@pytest.mark.parametrize("uri", ["", None, "https://example.test/something/else"])
def test_unknown_host_is_unknown(uri: str | None) -> None:
    assert H.host_era(uri) == "unknown"


# ── verdict_for: the granted-but-not-usable split is the whole point ─────────

def test_not_granted_beats_everything() -> None:
    assert H.verdict_for(False, {"http": 200, "err": ""}) == "not_granted"


def test_granted_without_a_read_is_unprobed() -> None:
    assert H.verdict_for(True, None) == "granted_unprobed"


def test_granted_and_200_is_usable() -> None:
    assert H.verdict_for(True, {"http": 200, "err": ""}) == "usable"


@pytest.mark.parametrize("err", ["CF.security.9007", "rolesandrights.5020", "cf.security.1"])
def test_system_id_block_is_granted_not_usable(err: str) -> None:
    assert H.verdict_for(True, {"http": 403, "err": err}) == "granted_not_usable"


def test_other_403_is_a_plain_deny() -> None:
    assert H.verdict_for(True, {"http": 403, "err": "gw.error.validation"}) == "granted_denied"


def test_non_403_failure_is_an_error() -> None:
    assert H.verdict_for(True, {"http": 500, "err": ""}) == "granted_error"


# ── build_capability_rows: the matrix row for one VIN ────────────────────────

_OPLIST = {
    "serviceInfo": [
        {
            "serviceId": "rclima_v1",
            "serviceStatus": {"status": "Enabled"},
            "serviceConfiguration": {
                "baseUri": {
                    "content": "https://mal-1a.prd.ece.vwg-connect.com/api/bs/climatisation/v1/vehicles/{vin}"
                }
            },
            "operation": [{"id": "G_STATUS"}, {"id": "P_START_CLIMA_EL"}, {"id": "P_STOP"}],
        },
        {
            "serviceId": "carfinder_v1",
            "status": "Enabled",
            "serviceConfiguration": {
                "baseUri": {"content": "https://msg.volkswagen.de/fs-car/bs/cf/v1/Vw/DE/vehicles/{vin}"}
            },
            "operation": [{"id": "G_FIND_CAR"}],
        },
        {
            "serviceId": "rlu_v1",
            "serviceStatus": {"status": "Enabled"},
            "invocationUrl": {
                "content": "https://mal-1a.prd.ece.vwg-connect.com/api/bs/rlu/v1/vehicles/{vin}"
            },
            "operation": [{"id": "LOCK"}, {"id": "UNLOCK"}],
        },
        {
            "serviceId": "statusreport_v1",
            "serviceStatus": {"status": "Disabled"},
            "operation": [{"id": "G_STATUS"}],
        },
    ]
}
_READS = {
    "rclima_v1": {"http": 200, "err": ""},
    "carfinder_v1": {"http": 403, "err": "CF.security.9007"},
    # rlu_v1 deliberately absent: a command service we did not GET -> unprobed
}


def _by_id(rows: dict[str, Any]) -> dict[str, Any]:
    return {r["service"]: r for r in rows["services"]}


def test_rows_carry_the_four_verdicts() -> None:
    rows = _by_id(H.build_capability_rows(_OPLIST, _READS))
    assert rows["rclima_v1"]["verdict"] == "usable"
    assert rows["carfinder_v1"]["verdict"] == "granted_not_usable"
    assert rows["rlu_v1"]["verdict"] == "granted_unprobed"
    assert rows["statusreport_v1"]["verdict"] == "not_granted"


def test_command_services_are_flagged_but_never_fired() -> None:
    rows = _by_id(H.build_capability_rows(_OPLIST, _READS))
    assert rows["rclima_v1"]["exposes_command"] is True
    assert rows["rlu_v1"]["exposes_command"] is True
    assert rows["carfinder_v1"]["exposes_command"] is False
    # a row carries only a read result, never a sent-command field.
    for r in rows.values():
        assert set(r) == {"service", "granted", "ops", "exposes_command", "host_era", "read", "verdict"}


def test_host_era_is_read_per_service() -> None:
    rows = _by_id(H.build_capability_rows(_OPLIST, _READS))
    assert rows["rclima_v1"]["host_era"] == "modern"
    assert rows["carfinder_v1"]["host_era"] == "legacy"


def test_era_hint_is_mixed_when_both_planes_present() -> None:
    out = H.build_capability_rows(_OPLIST, _READS)
    assert out["era_hint"] == "mixed"


def test_era_hint_legacy_only() -> None:
    oplist = {"serviceInfo": [_OPLIST["serviceInfo"][1]]}  # carfinder on fs-car
    assert H.build_capability_rows(oplist, {})["era_hint"] == "legacy_car_net"


def test_era_hint_modern_only() -> None:
    oplist = {"serviceInfo": [_OPLIST["serviceInfo"][0]]}  # rclima on api/bs
    assert H.build_capability_rows(oplist, {})["era_hint"] == "modern_we_connect"


def test_output_is_redacted_no_vin_or_token() -> None:
    blob = json.dumps(H.build_capability_rows(_OPLIST, _READS)).lower()
    assert "vin" not in blob
    assert "token" not in blob
    assert "{vin}" not in blob  # the base-URI VIN placeholder is not carried through


def test_empty_operation_list_is_handled() -> None:
    out = H.build_capability_rows({}, {})
    assert out["services"] == []
    assert out["era_hint"] == "unknown"
