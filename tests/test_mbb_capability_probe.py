# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure classification core of the read-only MBB capability probe (#584, #2833).

Why this file exists: grounding the MBB command path on real cars has to stop
being a guess per owner and become a per-VIN, per-brand capability matrix, where
every cell carries its proof. The probe a tester runs is read-only by
construction — it reads captured data and does safe GETs, never a command, never
the S-PIN three-leg — and this is the part that turns those raw answers into
matrix cells without touching the network.

The decisions pinned here are the ones a wrong guess, or a real tester (#584,
realResi's EU-DP Passat), already cost us:
- "Enabled in the operationList" is NOT "usable": an operation counts only when
  its own ``permission`` is "granted". A service Enabled with every operation
  denied (realResi's ``rlu_v1``, LOCK/UNLOCK denied) is ``granted_no_ops``, not
  available — flagging it as a command surface was the bug.
- "granted in the operationList" is NOT "usable with this client": a granted
  service can still answer 403 ``CF.security.9007`` / rolesandrights on the data
  plane (the FIND_CAR system-id block) — a distinct verdict from a plain deny.
- era is read from the service HOST, not the model year — a ``/fs-car/`` base is
  legacy Car-Net, an ``/api/bs/`` base modern. An EU-DP car can expose either.
- the integration diagnostics (#2834) is a valid input too: it carries
  ``mbb_capability`` with ``service_id`` / ``granted_operations`` and no host, so
  it yields capability without an era, keyed per masked VIN.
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


# ── op_granted: only permission "granted" counts ─────────────────────────────

def test_op_granted_true_only_for_granted() -> None:
    assert H.op_granted({"id": "LOCK", "permission": "granted"}) is True


@pytest.mark.parametrize("perm", ["denied", "", "GRANTED_LATER", None])
def test_op_granted_false_for_anything_else(perm: str | None) -> None:
    assert H.op_granted({"id": "LOCK", "permission": perm}) is False


def test_op_granted_missing_permission_is_false() -> None:
    assert H.op_granted({"id": "LOCK"}) is False


# ── host_era: the plane is read from the host, never assumed ─────────────────

def test_fs_car_host_is_legacy() -> None:
    assert H.host_era("https://msg.volkswagen.de/fs-car/bs/cf/v1/Vw/DE/vehicles/X") == "legacy"


def test_api_bs_host_is_modern() -> None:
    assert H.host_era("https://mal-1a.prd.ece.vwg-connect.com/api/bs/climatisation/v1") == "modern"


@pytest.mark.parametrize("uri", ["", None, "https://example.test/something/else"])
def test_unknown_host_is_unknown(uri: str | None) -> None:
    assert H.host_era(uri) == "unknown"


# ── verdict_for: enabled + a granted op + the read decide ────────────────────

def test_not_enabled_beats_everything() -> None:
    assert H.verdict_for(False, True, {"http": 200, "err": ""}) == "not_granted"


def test_enabled_but_no_granted_op_is_no_ops() -> None:
    # realResi's rlu_v1: Enabled, every operation denied.
    assert H.verdict_for(True, False, None) == "granted_no_ops"
    assert H.verdict_for(True, False, {"http": 200, "err": ""}) == "granted_no_ops"


def test_granted_without_a_read_is_unprobed() -> None:
    assert H.verdict_for(True, True, None) == "granted_unprobed"


def test_granted_and_200_is_usable() -> None:
    assert H.verdict_for(True, True, {"http": 200, "err": ""}) == "usable"


@pytest.mark.parametrize("err", ["CF.security.9007", "rolesandrights.5020", "cf.security.1"])
def test_system_id_block_is_granted_not_usable(err: str) -> None:
    assert H.verdict_for(True, True, {"http": 403, "err": err}) == "granted_not_usable"


def test_other_403_is_a_plain_deny() -> None:
    assert H.verdict_for(True, True, {"http": 403, "err": "gw.error.validation"}) == "granted_denied"


def test_non_403_failure_is_an_error() -> None:
    assert H.verdict_for(True, True, {"http": 500, "err": ""}) == "granted_error"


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
            "operation": [
                {"id": "G_STATUS", "permission": "granted"},
                {"id": "P_START_CLIMA_EL", "permission": "granted"},
                {"id": "P_STOP", "permission": "granted"},
            ],
        },
        {
            "serviceId": "carfinder_v1",
            "status": "Enabled",
            "serviceConfiguration": {
                "baseUri": {"content": "https://msg.volkswagen.de/fs-car/bs/cf/v1/Vw/DE/vehicles/{vin}"}
            },
            "operation": [{"id": "G_FIND_CAR", "permission": "granted"}],
        },
        {
            "serviceId": "rbatterycharge_v1",
            "serviceStatus": {"status": "Enabled"},
            "invocationUrl": {
                "content": "https://mal-1a.prd.ece.vwg-connect.com/api/bs/batterycharge/v1/vehicles/{vin}"
            },
            "operation": [{"id": "P_START_CHARGING", "permission": "granted"}],
        },
        {
            # realResi's case: Enabled, every operation denied (incl. LOCK/UNLOCK).
            "serviceId": "rlu_v1",
            "serviceStatus": {"status": "Enabled"},
            "invocationUrl": {
                "content": "https://mal-1a.prd.ece.vwg-connect.com/api/bs/rlu/v1/vehicles/{vin}"
            },
            "operation": [
                {"id": "LOCK", "permission": "denied"},
                {"id": "UNLOCK", "permission": "denied"},
            ],
        },
        {
            "serviceId": "statusreport_v1",
            "serviceStatus": {"status": "Disabled"},
            "operation": [{"id": "G_STATUS", "permission": "granted"}],
        },
    ]
}
_READS = {
    "rclima_v1": {"http": 200, "err": ""},
    "carfinder_v1": {"http": 403, "err": "CF.security.9007"},
    # rbatterycharge_v1 absent -> granted but unprobed
    # rlu_v1 absent, and all its ops are denied anyway
}


def _by_id(rows: dict[str, Any]) -> dict[str, Any]:
    return {r["service"]: r for r in rows["services"]}


def test_rows_carry_every_verdict() -> None:
    rows = _by_id(H.build_capability_rows(_OPLIST, _READS))
    assert rows["rclima_v1"]["verdict"] == "usable"
    assert rows["carfinder_v1"]["verdict"] == "granted_not_usable"
    assert rows["rbatterycharge_v1"]["verdict"] == "granted_unprobed"
    assert rows["rlu_v1"]["verdict"] == "granted_no_ops"
    assert rows["statusreport_v1"]["verdict"] == "not_granted"


def test_denied_command_is_not_exposed() -> None:
    # The whole realResi fix: rlu_v1 lists LOCK/UNLOCK but both are denied, so it
    # neither exposes a command nor grants any op.
    rows = _by_id(H.build_capability_rows(_OPLIST, _READS))
    rlu = rows["rlu_v1"]
    assert rlu["enabled"] is True
    assert rlu["ops"] == ["LOCK", "UNLOCK"]
    assert rlu["granted_ops"] == []
    assert rlu["exposes_command"] is False


def test_granted_command_is_exposed() -> None:
    rows = _by_id(H.build_capability_rows(_OPLIST, _READS))
    assert rows["rclima_v1"]["exposes_command"] is True  # P_START_CLIMA_EL granted
    assert rows["rbatterycharge_v1"]["exposes_command"] is True
    assert rows["carfinder_v1"]["exposes_command"] is False  # only a granted read


def test_mixed_permissions_keep_only_granted_ops() -> None:
    oplist = {
        "serviceInfo": [
            {
                "serviceId": "rclima_v1",
                "serviceStatus": {"status": "Enabled"},
                "invocationUrl": {"content": "https://x/api/bs/climatisation/v1/vehicles/{vin}"},
                "operation": [
                    {"id": "G_STATUS", "permission": "granted"},
                    {"id": "P_START_CLIMA_EL", "permission": "denied"},
                ],
            }
        ]
    }
    row = _by_id(H.build_capability_rows(oplist, {"rclima_v1": {"http": 200, "err": ""}}))["rclima_v1"]
    assert row["ops"] == ["G_STATUS", "P_START_CLIMA_EL"]
    assert row["granted_ops"] == ["G_STATUS"]
    assert row["exposes_command"] is False  # the command op is denied
    assert row["verdict"] == "usable"  # the granted read answered 200


def test_row_shape_is_fixed() -> None:
    rows = _by_id(H.build_capability_rows(_OPLIST, _READS))
    for r in rows.values():
        assert set(r) == {
            "service", "enabled", "ops", "granted_ops",
            "exposes_command", "host_era", "read", "verdict",
        }


def test_host_era_is_read_per_service() -> None:
    rows = _by_id(H.build_capability_rows(_OPLIST, _READS))
    assert rows["rclima_v1"]["host_era"] == "modern"
    assert rows["carfinder_v1"]["host_era"] == "legacy"


def test_era_hint_is_mixed_when_both_planes_present() -> None:
    out = H.build_capability_rows(_OPLIST, _READS)
    assert out["era_hint"] == "mixed"


def test_no_ops_service_does_not_define_the_era() -> None:
    # rlu_v1 is Enabled on a modern host but grants nothing; a modern-only car
    # whose only usable service is on the legacy plane must not read as mixed.
    oplist = {
        "serviceInfo": [
            _OPLIST["serviceInfo"][1],  # carfinder, legacy, granted
            _OPLIST["serviceInfo"][3],  # rlu, modern, all denied
        ]
    }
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


# ── the diagnostics (#2834) input: mbb_capability, no host ───────────────────

_DIAG_REPORTS = [
    {"service_id": "rclima_v1", "enabled": True,
     "license_status": "ACTIVE", "license_expiry": None,
     "granted_operations": ["G_STATUS", "P_START_CLIMA_EL"]},
    {"service_id": "rlu_v1", "enabled": True,
     "license_status": "ACTIVE", "license_expiry": None,
     "granted_operations": []},  # realResi's rlu_v1 as it reaches diagnostics
    {"service_id": "statusreport_v1", "enabled": False,
     "license_status": "EXPIRED", "license_expiry": "2026-06-16T22:34:00Z",
     "granted_operations": []},
]


def test_diagnostics_reports_build_rows() -> None:
    rows = _by_id(H.build_rows_from_reports(_DIAG_REPORTS))
    assert rows["rclima_v1"]["verdict"] == "granted_unprobed"
    assert rows["rclima_v1"]["exposes_command"] is True
    assert rows["rlu_v1"]["verdict"] == "granted_no_ops"
    assert rows["statusreport_v1"]["verdict"] == "not_granted"


def test_diagnostics_has_no_host_era() -> None:
    out = H.build_rows_from_reports(_DIAG_REPORTS)
    assert out["era_hint"] == "unknown"
    for r in out["services"]:
        assert r["host_era"] == "unknown"
        # diagnostics lists only grantable ops, so ops == granted_ops
        assert r["ops"] == r["granted_ops"]


def test_extract_mbb_capability_from_diagnostics_doc() -> None:
    doc = {"data": {"mbb_capability": {"WVWZZZ****1234": _DIAG_REPORTS}}}
    cap = H.extract_mbb_capability(doc)
    assert list(cap) == ["WVWZZZ****1234"]
    # a raw operationList doc has no mbb_capability
    assert H.extract_mbb_capability(_OPLIST) == {}


def test_diagnostics_doc_is_redacted() -> None:
    doc = {"mbb_capability": {"WVWZZZ****1234": _DIAG_REPORTS}}
    cap = H.extract_mbb_capability(doc)
    out = {vin: H.build_rows_from_reports(r) for vin, r in cap.items()}
    blob = json.dumps(out).lower()
    assert "token" not in blob
