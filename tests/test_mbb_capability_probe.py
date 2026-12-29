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
- era is read from the service HOST only where it is unambiguous, not the model
  year — a ``/fs-car/`` base is legacy Car-Net, an ``/api/cai/`` or CARIAD host
  modern. ``/api/bs/`` is the shared MBB plane (Car-Net AND We Connect, incl. the
  EU-DP host mal-3a), so it is ``unknown``, not a modern signal (@realResi).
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


# ── is_command_op: reads start G_, commands are P_/SET_/UNSET_/LOCK/UNLOCK ────

@pytest.mark.parametrize("op_id", [
    "P_START", "P_START_CLIMA_EL", "P_STOP", "LOCK", "UNLOCK",
    "SET_CUSTOMER_ENFORCEMENT", "UNSET_CUSTOMER_ENFORCEMENT",  # #584, @realResi
])
def test_command_ops_are_flagged(op_id: str) -> None:
    assert H.is_command_op(op_id) is True


@pytest.mark.parametrize("op_id", ["G_STATUS", "G_DATA", "G_FIND_CAR", "g_status"])
def test_read_ops_are_not_commands(op_id: str) -> None:
    assert H.is_command_op(op_id) is False


# ── _op_writes: the HTTP method is authoritative, the id prefix the fallback ──

def test_write_method_on_the_op_marks_a_command() -> None:
    assert H._op_writes({"id": "SET_CUSTOMER_ENFORCEMENT", "httpMethod": "PUT"}) is True
    assert H._op_writes({"id": "WHATEVER", "method": "POST"}) is True


def test_write_method_nested_in_invocation_url_marks_a_command() -> None:
    # #584, @realResi: a real list carries the method on the operation's own
    # invocationUrl, one level deeper than the operation dict.
    assert H._op_writes({
        "id": "removePairing",
        "invocationUrl": {"content": "https://x", "method": "DELETE"},
    }) is True
    assert H._op_writes({
        "id": "SET_CUSTOMER_ENFORCEMENT",
        "invocationUrl": {"content": "https://x", "method": "PUT"},
    }) is True


def test_a_read_id_stays_a_read_even_with_a_write_method() -> None:
    # #584, @realResi: statusreport_v1's G_CVDATA is a POST that returns data, so
    # the G_ read prefix must win over the method.
    assert H._op_writes({"id": "G_CVDATA", "invocationUrl": {"method": "POST"}}) is False
    assert H._op_writes({"id": "G_SOMETHING", "httpMethod": "POST"}) is False


def test_without_a_method_the_id_prefix_decides() -> None:
    assert H._op_writes({"id": "SET_CUSTOMER_ENFORCEMENT"}) is True
    assert H._op_writes({"id": "G_TRIPDATA"}) is False
    # no method and no state-changing prefix → stays a non-command (a known
    # limitation: a methodless camelCase op like revokePrimaryUser reads false).
    assert H._op_writes({"id": "revokePrimaryUser"}) is False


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


def test_api_bs_host_is_ambiguous_not_modern() -> None:
    # #584, @realResi: /api/bs/ is the shared MBB plane — Car-Net and We Connect
    # both ride it, and the EU-DP host mal-3a serves it too. The path cannot
    # name the era, so it must not be reported as modern.
    assert H.host_era("https://mal-1a.prd.ece.vwg-connect.com/api/bs/climatisation/v1") == "unknown"
    assert H.host_era("https://mal-3a.prd.eu.dp.vwg-connect.com/api/bs/rlu/v1") == "unknown"


@pytest.mark.parametrize("uri", [
    "https://mal-1a.prd.ece.vwg-connect.com/api/cai/vehicle/v1",
    "https://emea.bff.cariad.digital/vehicle/v1",
    "https://foo.cariad.digital/api/bs/x",  # a CARIAD host even on an /api/bs/ path
])
def test_cariad_plane_is_modern(uri: str) -> None:
    assert H.host_era(uri) == "modern"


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


@pytest.mark.parametrize("err", [
    "CF.security.9007", "rolesandrights.5020", "cf.security.1",
    "RS.security.9007", "VSR.security.9007",  # /fs-car/ XID_APP_VW block (@realResi)
])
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
    assert rlu["exposes_command"] == "no"


def test_granted_command_is_exposed() -> None:
    rows = _by_id(H.build_capability_rows(_OPLIST, _READS))
    assert rows["rclima_v1"]["exposes_command"] == "yes"  # P_START_CLIMA_EL granted
    assert rows["rbatterycharge_v1"]["exposes_command"] == "yes"
    assert rows["carfinder_v1"]["exposes_command"] == "no"  # only a granted G_ read


@pytest.mark.parametrize("op", [
    {"id": "SET_CUSTOMER_ENFORCEMENT", "permission": "granted", "httpMethod": "PUT"},
    {"id": "SET_CUSTOMER_ENFORCEMENT", "permission": "granted"},  # no method → id prefix
])
def test_set_op_exposes_a_command(op: dict[str, Any]) -> None:
    # #584, @realResi: trip_statistic_v1 grants SET_CUSTOMER_ENFORCEMENT (a PUT)
    # and used to read exposes_command:false because it is neither P_ nor LOCK.
    oplist = {"serviceInfo": [{
        "serviceId": "trip_statistic_v1",
        "serviceStatus": {"status": "Enabled"},
        "invocationUrl": {"content": "https://x/api/bs/tripstatistics/v1/vehicles/{vin}"},
        "operation": [{"id": "G_TRIPDATA", "permission": "granted"}, op],
    }]}
    row = _by_id(H.build_capability_rows(oplist, {}))["trip_statistic_v1"]
    assert row["exposes_command"] == "yes"


def test_build_reads_the_nested_invocation_url_method() -> None:
    # #584, @realResi: usermanagement_users_v1 grants removePairing as a DELETE
    # carried on the operation's own invocationUrl — exposes_command must see it.
    oplist = {"serviceInfo": [{
        "serviceId": "usermanagement_users_v1",
        "serviceStatus": {"status": "Enabled"},
        "invocationUrl": {"content": "https://x/api/bs/uic/v1/vehicles/{vin}"},
        "operation": [
            {"id": "getPairingStatus", "permission": "granted",
             "invocationUrl": {"content": "https://x", "method": "GET"}},
            {"id": "removePairing", "permission": "granted",
             "invocationUrl": {"content": "https://x", "method": "DELETE"}},
        ],
    }]}
    assert _by_id(H.build_capability_rows(oplist, {}))["usermanagement_users_v1"]["exposes_command"] == "yes"


# ── exposes_command is tri-state yes/no/unknown (#2877, @realResi) ────────────
def test_id_command_state_three_way() -> None:
    assert H._id_command_state("G_STATUS") == "read"
    assert H._id_command_state("P_START") == "command"
    assert H._id_command_state("LOCK") == "command"
    # a method-less id that matches no prefix is unknown, not a read
    assert H._id_command_state("revokePrimaryUser") == "unknown"
    assert H._id_command_state("assignPrimaryUser") == "unknown"


def test_op_command_state_method_wins_then_id() -> None:
    assert H._op_command_state({"id": "x", "httpMethod": "POST"}) == "command"
    assert H._op_command_state({"id": "x", "method": "GET"}) == "read"
    # G_ is a read even with a write method
    assert H._op_command_state({"id": "G_CVDATA", "invocationUrl": {"method": "POST"}}) == "read"
    # no method, no prefix → unknown
    assert H._op_command_state({"id": "revokePrimaryUser"}) == "unknown"


def test_exposes_state_folding() -> None:
    assert H._exposes_state(["command", "read", "unknown"]) == "yes"
    assert H._exposes_state(["read", "unknown"]) == "unknown"
    assert H._exposes_state(["read", "read"]) == "no"
    assert H._exposes_state([]) == "no"


def test_methodless_prefixless_granted_op_is_unknown() -> None:
    # #2877, @realResi: usermanagement lists assignPrimaryUser / revokePrimaryUser
    # with no HTTP method and no command prefix. The row cannot prove these are
    # reads, so exposes_command is "unknown", not "no".
    oplist = {"serviceInfo": [{
        "serviceId": "usermanagement_users_v1",
        "serviceStatus": {"status": "Enabled"},
        "invocationUrl": {"content": "https://x/api/bs/uic/v1/vehicles/{vin}"},
        "operation": [{"id": "revokePrimaryUser", "permission": "granted"}],
    }]}
    assert _by_id(H.build_capability_rows(oplist, {}))["usermanagement_users_v1"]["exposes_command"] == "unknown"


def test_command_beats_unknown_in_a_row() -> None:
    oplist = {"serviceInfo": [{
        "serviceId": "svc",
        "serviceStatus": {"status": "Enabled"},
        "invocationUrl": {"content": "https://x/api/bs/svc/v1/vehicles/{vin}"},
        "operation": [
            {"id": "assignPrimaryUser", "permission": "granted"},
            {"id": "P_DO", "permission": "granted"},
        ],
    }]}
    assert _by_id(H.build_capability_rows(oplist, {}))["svc"]["exposes_command"] == "yes"


def test_read_plus_unknown_is_unknown() -> None:
    oplist = {"serviceInfo": [{
        "serviceId": "svc",
        "serviceStatus": {"status": "Enabled"},
        "invocationUrl": {"content": "https://x/api/bs/svc/v1/vehicles/{vin}"},
        "operation": [
            {"id": "G_STATUS", "permission": "granted"},
            {"id": "assignPrimaryUser", "permission": "granted"},
        ],
    }]}
    assert _by_id(H.build_capability_rows(oplist, {}))["svc"]["exposes_command"] == "unknown"


def test_diagnostics_methodless_op_is_unknown() -> None:
    # The diagnostics path (#2834) carries no HTTP method, so a prefix-less op
    # there is unknown too — not silently no-command.
    reports = [{"service_id": "usermanagement_users_v1", "enabled": True,
                "granted_operations": ["assignPrimaryUser"]}]
    assert _by_id(H.build_rows_from_reports(reports))["usermanagement_users_v1"]["exposes_command"] == "unknown"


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
    assert row["exposes_command"] == "no"  # the command op is denied, G_STATUS reads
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
    # rclima is on an /api/bs/ host → the shared MBB plane, era not knowable.
    assert rows["rclima_v1"]["host_era"] == "unknown"
    assert rows["carfinder_v1"]["host_era"] == "legacy"


# a genuinely-modern service lives on a CARIAD host / an /api/cai/ path.
_CARIAD_SVC = {
    "serviceId": "wecharge_v1",
    "serviceStatus": {"status": "Enabled"},
    "invocationUrl": {"content": "https://emea.bff.cariad.digital/vehicle/v1/charging/{vin}"},
    "operation": [{"id": "P_START_CHARGING", "permission": "granted"}],
}


def test_era_hint_is_mixed_when_both_planes_present() -> None:
    # a legacy /fs-car/ service and a modern CARIAD service together → mixed.
    oplist = {"serviceInfo": [_OPLIST["serviceInfo"][1], _CARIAD_SVC]}  # carfinder + cariad
    assert H.build_capability_rows(oplist, {})["era_hint"] == "mixed"


def test_api_bs_only_car_has_no_known_era() -> None:
    # realResi's EU-DP Passat: every usable service is on /api/bs/, no /fs-car/
    # and no CARIAD host, so the probe cannot name the era and says so, rather
    # than guessing "modern" from the /api/bs/ path (the old bug).
    oplist = {"serviceInfo": [
        _OPLIST["serviceInfo"][0],  # rclima, /api/bs/, granted command
        _OPLIST["serviceInfo"][2],  # rbatterycharge, /api/bs/, granted command
    ]}
    out = H.build_capability_rows(oplist, {})
    assert {r["host_era"] for r in out["services"]} == {"unknown"}
    assert out["era_hint"] == "unknown"


def test_no_ops_service_does_not_define_the_era() -> None:
    # rlu_v1 is Enabled but grants nothing; a car whose only usable service is on
    # the legacy plane must read legacy, not be swayed by the all-denied service.
    oplist = {
        "serviceInfo": [
            _OPLIST["serviceInfo"][1],  # carfinder, legacy, granted
            _OPLIST["serviceInfo"][3],  # rlu, /api/bs/ (unknown), all denied
        ]
    }
    assert H.build_capability_rows(oplist, {})["era_hint"] == "legacy_car_net"


def test_era_hint_modern_only() -> None:
    oplist = {"serviceInfo": [_CARIAD_SVC]}  # a CARIAD host, granted command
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
    assert rows["rclima_v1"]["exposes_command"] == "yes"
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
