#!/usr/bin/env python3
# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Build a per-VIN MBB capability row from an operationList — read-only, offline.

Why this exists (#584, #2833): grounding the MBB command path across real cars
and brands has to become a capability matrix, one row per VIN, where every cell
carries its own proof instead of a guess from the model year. This tool turns
the raw answers a car already gives into that row. It is read-only by
construction: it classifies an operationList (and, if present, the HTTP status
of safe GET reads per service). It never sends a command, never does the S-PIN
three-leg, and never touches the network itself.

Input is an operationList as the integration's own diagnostics (the per-car
capability report, #2834) or the MBB harness (``mbb_dag_test.py``) already
captures it — a JSON file that either *is* the operationList (has
``serviceInfo``) or carries it under an ``operationList`` key. An optional second
JSON file maps each ``serviceId`` to the GET result already observed for it,
``{"rclima_v1": {"http": 200, "err": ""}, "carfinder_v1": {"http": 403, "err":
"CF.security.9007"}}`` — the harness prints exactly these, and
``_err_code_of`` there already strips everything but the short, form-checked
error code.

The output is redacted on purpose: it carries service ids, grants, operation
ids, the host *era* (never the host URL, which embeds the VIN), the GET status
and short error code, and a verdict. No VIN, no token, no coordinates — safe for
a tester to paste into the thread.

# minimal: offline classifier over a captured operationList; Upgrade: a live
# read-only GET loop that reuses the authenticated session from mbb_dag_test.py
# (``_host_discovery`` mints the MBB token and fetches the operationList) once
# that flow is refactored to return structured data instead of printing.

Usage:
    python scripts/mbb_capability_probe.py <operationlist.json> [reads.json]
"""
from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

# A command mutates vehicle state and, on the S-PIN services, walks the PIN
# counter on a wrong guess. The matrix only ever *flags* that a service exposes
# one; nothing here sends it. Reads are the ``G_`` family.
_COMMAND_IDS = {"LOCK", "UNLOCK"}

# A 403 carrying one of these is the data-plane system-id block (the app client
# ``XID_APP_VW`` denied), not a plain deny: the service is granted in the
# operationList yet unusable with this client (#584, Joassens' FIND_CAR 403).
_SYSTEM_ID_MARKERS = ("cf.security", "rolesandrights", "rolesrights")


def is_command_op(op_id: str) -> bool:
    """True if the operation changes state (a command), False for a read."""
    u = str(op_id).strip().upper()
    if u.startswith("G_"):
        return False
    return u.startswith("P_") or u in _COMMAND_IDS


def host_era(base_uri: str | None) -> str:
    """The connected-services plane, read from the service host, never assumed.

    ``/fs-car/`` is the legacy Car-Net plane; ``/api/bs/`` (and ``/api/cai/``)
    the modern We Connect / CARIAD one. An EU Data Act car can expose either, so
    the host is the only honest signal — the model year is not.
    """
    u = str(base_uri or "")
    if "/fs-car/" in u:
        return "legacy"
    if "/api/bs/" in u or "/api/cai/" in u:
        return "modern"
    return "unknown"


def _is_system_id_block(err: str) -> bool:
    e = str(err or "").lower()
    return any(m in e for m in _SYSTEM_ID_MARKERS)


def verdict_for(granted: bool, read: dict[str, Any] | None) -> str:
    """One service's verdict. The granted-but-not-usable split is the point."""
    if not granted:
        return "not_granted"
    if not read:
        return "granted_unprobed"
    http = read.get("http")
    if http == 200:
        return "usable"
    if http == 403:
        if _is_system_id_block(str(read.get("err", ""))):
            return "granted_not_usable"
        return "granted_denied"
    return "granted_error"


def _service_base(svc: dict[str, Any]) -> str:
    cfg = svc.get("serviceConfiguration") or {}
    base: Any = cfg.get("baseUri") or svc.get("invocationUrl") or {}
    if isinstance(base, dict):
        base = base.get("content")
    return str(base or "")


def _granted(svc: dict[str, Any]) -> bool:
    status = (svc.get("serviceStatus") or {}).get("status") or svc.get("status")
    return str(status or "").strip().upper() == "ENABLED"


def build_capability_rows(
    operation_list: dict[str, Any], read_results: dict[str, Any]
) -> dict[str, Any]:
    """Turn an operationList + observed GET results into one VIN's matrix row.

    Redacted: the host URL is reduced to its era, so no VIN leaks through the
    base URI. Command services are flagged but never carry anything but a GET.
    """
    services = (operation_list or {}).get("serviceInfo") or []
    rows: list[dict[str, Any]] = []
    eras: set[str] = set()
    counts: dict[str, int] = {}
    for svc in services:
        if not isinstance(svc, dict):
            continue
        sid = str(svc.get("serviceId") or "?")
        ops = [
            str(o.get("id"))
            for o in (svc.get("operation") or [])
            if isinstance(o, dict) and o.get("id")
        ]
        granted = _granted(svc)
        era = host_era(_service_base(svc))
        read = read_results.get(sid)
        verdict = verdict_for(granted, read if isinstance(read, dict) else None)
        rows.append(
            {
                "service": sid,
                "granted": granted,
                "ops": ops,
                "exposes_command": any(is_command_op(o) for o in ops),
                "host_era": era,
                "read": read if isinstance(read, dict) and read else None,
                "verdict": verdict,
            }
        )
        if granted and era in ("legacy", "modern"):
            eras.add(era)
        counts[verdict] = counts.get(verdict, 0) + 1
    if "legacy" in eras and "modern" in eras:
        era_hint = "mixed"
    elif "legacy" in eras:
        era_hint = "legacy_car_net"
    elif "modern" in eras:
        era_hint = "modern_we_connect"
    else:
        era_hint = "unknown"
    return {"services": rows, "era_hint": era_hint, "counts": counts}


def extract_operation_list(doc: Any) -> dict[str, Any]:
    """Find the operationList in a captured JSON doc, tolerant of nesting."""
    if isinstance(doc, dict):
        if "serviceInfo" in doc:
            return doc
        inner = doc.get("operationList")
        if isinstance(inner, dict):
            return inner
        data = doc.get("data")
        if isinstance(data, dict):
            nested = data.get("operationList")
            if isinstance(nested, dict):
                return nested
    return {}


def _main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0 if len(argv) >= 2 else 2
    op_doc = json.loads(pathlib.Path(argv[1]).read_text(encoding="utf-8"))
    reads: dict[str, Any] = {}
    if len(argv) > 2:
        loaded = json.loads(pathlib.Path(argv[2]).read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            reads = loaded
    oplist = extract_operation_list(op_doc)
    if not oplist.get("serviceInfo"):
        print("no serviceInfo found in the input — is this an operationList?", file=sys.stderr)
        return 1
    print(json.dumps(build_capability_rows(oplist, reads), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
