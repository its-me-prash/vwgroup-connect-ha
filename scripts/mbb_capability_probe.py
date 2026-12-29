#!/usr/bin/env python3
# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Build a per-VIN MBB capability row from a car's own answers — read-only, offline.

Why this exists (#584, #2833): grounding the MBB command path across real cars
and brands has to become a capability matrix, one row per VIN, where every cell
carries its own proof instead of a guess from the model year. This tool turns
the raw answers a car already gives into those rows. It is read-only by
construction: it classifies captured data, never sends a command, never does the
S-PIN three-leg, and never touches the network itself.

Two inputs are accepted:

* a raw operationList, as the MBB harness (``mbb_dag_test.py``) captures it — a
  JSON file that either *is* the operationList (has ``serviceInfo``) or carries
  it under an ``operationList`` key. Each ``operation`` carries a ``permission``
  ("granted"/…) and each service a host (``invocationUrl`` / ``baseUri``). This
  is the full row: grant, per-operation permission, host era, and — if a reads
  file is given — the live GET status.
* the integration's own diagnostics (#2834, #2846): its ``mbb_capability`` block
  — ``{masked_vin: [{"service_id", "enabled", "granted_operations", …}], …}`` —
  which a tester downloads in one click. It already applies per-operation
  permission upstream (``build_mbb_capability_report`` → ``mbb_operation_granted``),
  but it carries NO host, so ``host_era`` and ``era_hint`` stay "unknown" for
  this input and there is no live read. Output is keyed per masked VIN.

An operation counts as granted only when its ``permission`` is "granted" on an
Enabled service — the same rule the command path uses. A service that is Enabled
with every operation denied is ``granted_no_ops``, not available.

An optional second JSON file (operationList input only) maps each ``serviceId``
to the GET result already observed, ``{"rclima_v1": {"http": 200, "err": ""},
"carfinder_v1": {"http": 403, "err": "CF.security.9007"}}`` — the harness prints
exactly these, and ``_err_code_of`` there already strips everything but the
short, form-checked error code.

The output is redacted on purpose: service ids, grants, operation ids, the host
*era* (never the host URL, which embeds the VIN), the GET status and short error
code, and a verdict. No VIN, no token, no coordinates — safe for a tester to
paste into the thread.

# minimal: offline classifier over captured data; Upgrade: a live read-only GET
# loop that reuses the authenticated session from mbb_dag_test.py
# (``_host_discovery`` mints the MBB token and fetches the operationList) once
# that flow is refactored to return structured data instead of printing.

Usage:
    python scripts/mbb_capability_probe.py <operationlist-or-diagnostics.json> [reads.json]
"""
from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

# A command mutates vehicle state and, on the S-PIN services, walks the PIN
# counter on a wrong guess. The matrix only ever *flags* that a service grants
# one; nothing here sends it. Reads are the ``G_`` family.
_COMMAND_IDS = {"LOCK", "UNLOCK"}

# The authoritative "this operation writes" signal is the HTTP method the
# operationList gives per operation; the id prefix is only the fallback for an
# input that carries no method (the #2834 diagnostics). trip_statistic_v1 grants
# SET_CUSTOMER_ENFORCEMENT as a PUT, which no ``P_`` prefix catches (#584,
# @realResi).
_WRITE_METHODS = {"PUT", "POST", "DELETE", "PATCH"}

# A 403 carrying one of these is the data-plane system-id block (the app client
# ``XID_APP_VW`` denied), not a plain deny: the service is granted in the
# operationList yet unusable with this client. The ``/fs-car/`` hosts answer the
# same ``XID_APP_VW`` block as ``RS.security.9007`` / ``VSR.security.9007``, not
# only ``CF.security.9007`` (#584, Joassens' FIND_CAR 403 and @realResi).
_SYSTEM_ID_MARKERS = (
    "cf.security", "rs.security", "vsr.security", "rolesandrights", "rolesrights",
)


def _id_command_state(op_id: str) -> str:
    """Classify an operation from its id alone into one of three states:
    ``"read"`` (a ``G_…`` id), ``"command"`` (``P_``/``SET_``/``UNSET_`` or a
    known LOCK/UNLOCK id), or ``"unknown"`` — a method-less id that matches no
    prefix, e.g. ``revokePrimaryUser`` / ``assignPrimaryUser`` (#2877,
    @realResi). ``"unknown"`` is deliberately NOT folded into ``"read"``: the id
    prefix cannot prove such an op is a read. Where an HTTP method is known the
    caller uses ``_op_command_state`` instead; this is the id-only fallback."""
    u = str(op_id).strip().upper()
    if u.startswith("G_"):
        return "read"
    if u.startswith(("P_", "SET_", "UNSET_")) or u in _COMMAND_IDS:
        return "command"
    return "unknown"


def is_command_op(op_id: str) -> bool:
    """True if the operation id names a state change (a command). A method-less
    id that matches no prefix is NOT a command — but is not a proven read
    either; ``_id_command_state`` keeps that ``"unknown"`` distinction."""
    return _id_command_state(op_id) == "command"


def _op_command_state(op: dict[str, Any]) -> str:
    """Classify one operation into ``"command"``, ``"read"`` or ``"unknown"``.

    The HTTP method decides where the operationList gives one (authoritative);
    a ``G_`` id is a read even with a write method — statusreport_v1's
    ``G_CVDATA`` is a POST that returns data (@realResi). The method lives on the
    operation's own ``invocationUrl`` in a real list, not on the operation dict,
    so both nestings are accepted (#584, @realResi). With no method the id prefix
    decides, and an id that matches no prefix is ``"unknown"`` — not proof of a
    read (#2877, @realResi: 67/107 of his ops carried no method, and
    ``revokePrimaryUser`` / ``assignPrimaryUser`` match nothing).
    """
    op_id = str(op.get("id") or "")
    if op_id.strip().upper().startswith("G_"):
        return "read"
    inv = op.get("invocationUrl")
    inv_method = inv.get("method") if isinstance(inv, dict) else None
    method = str(
        op.get("httpMethod") or op.get("method") or inv_method or ""
    ).strip().upper()
    if method:
        return "command" if method in _WRITE_METHODS else "read"
    return _id_command_state(op_id)


def _op_writes(op: dict[str, Any]) -> bool:
    """True if an operation changes state — a thin bool view of
    ``_op_command_state`` where ``"unknown"`` counts as not a write."""
    return _op_command_state(op) == "command"


def _exposes_state(states: list[str]) -> str:
    """Fold the per-operation states of a service's granted ops into the row's
    ``exposes_command``: ``"yes"`` if any is a command, else ``"unknown"`` if any
    is unclassifiable, else ``"no"``. A method-less, prefix-less op is surfaced
    as ``"unknown"`` rather than silently as no-command — the way ``host_era``
    surfaces an unreadable plane (#2877, @realResi)."""
    if "command" in states:
        return "yes"
    if "unknown" in states:
        return "unknown"
    return "no"


def host_era(base_uri: str | None) -> str:
    """The connected-services plane, read from the service host only where the
    host is unambiguous, never assumed.

    ``/fs-car/`` is the classic Car-Net REST plane (legacy). ``/api/cai/`` and
    the CARIAD hosts (``cariad.digital`` / ``bff.cariad``) are the modern
    We Connect plane. ``/api/bs/`` is the MBB "business services" plane that
    BOTH Car-Net and We Connect ride, and that the EU Data Act host (mal-3a)
    also serves — so the path alone does NOT separate the eras, and we report
    ``unknown`` rather than guess a car's plane from it (#584, @realResi). The
    model year is never a signal.
    """
    u = str(base_uri or "").lower()
    if "/fs-car/" in u:
        return "legacy"
    if "/api/cai/" in u or "cariad.digital" in u or "bff.cariad" in u:
        return "modern"
    return "unknown"


def _is_system_id_block(err: str) -> bool:
    e = str(err or "").lower()
    return any(m in e for m in _SYSTEM_ID_MARKERS)


def op_granted(op: dict[str, Any]) -> bool:
    """True if an operation's ``permission`` is "granted".

    The same signal the integration's ``mbb_operation_granted`` uses: an
    operationList can list a denied command verbatim, so a missing or any other
    permission is NOT granted.
    """
    return str(op.get("permission", "")).strip().lower() == "granted"


def verdict_for(
    enabled: bool, has_granted_op: bool, read: dict[str, Any] | None
) -> str:
    """One service's verdict.

    ``not_granted``        service not Enabled.
    ``granted_no_ops``     Enabled but every operation denied — not available.
    ``granted_unprobed``   Enabled, at least one granted op, no GET observed.
    ``usable``             a granted service answered a GET 200.
    ``granted_not_usable`` a 403 carrying the data-plane system-id block.
    ``granted_denied``     any other 403.
    ``granted_error``      any other non-200.
    """
    if not enabled:
        return "not_granted"
    if not has_granted_op:
        return "granted_no_ops"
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


def _enabled(svc: dict[str, Any]) -> bool:
    status = (svc.get("serviceStatus") or {}).get("status") or svc.get("status")
    return str(status or "").strip().lower() == "enabled"


def _row(
    service: str,
    enabled: bool,
    ops: list[str],
    granted_ops: list[str],
    exposes_command: str,
    era: str,
    read: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "service": service,
        "enabled": enabled,
        "ops": ops,
        "granted_ops": granted_ops,
        "exposes_command": exposes_command,
        "host_era": era,
        "read": read if read else None,
        "verdict": verdict_for(enabled, bool(granted_ops), read),
    }


def _assemble(rows: list[dict[str, Any]]) -> dict[str, Any]:
    # The era a car lives on is read only from services that are actually
    # usable (Enabled AND with a granted op) — an Enabled-but-all-denied
    # service names a host but grants nothing, so it does not define the plane.
    eras = {
        r["host_era"]
        for r in rows
        if r["enabled"] and r["granted_ops"] and r["host_era"] in ("legacy", "modern")
    }
    if "legacy" in eras and "modern" in eras:
        era_hint = "mixed"
    elif "legacy" in eras:
        era_hint = "legacy_car_net"
    elif "modern" in eras:
        era_hint = "modern_we_connect"
    else:
        era_hint = "unknown"
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    return {"services": rows, "era_hint": era_hint, "counts": counts}


def build_capability_rows(
    operation_list: dict[str, Any], read_results: dict[str, Any]
) -> dict[str, Any]:
    """One VIN's matrix row from a raw operationList + observed GET results.

    Redacted: the host URL is reduced to its era, so no VIN leaks through the
    base URI. Per operation the ``permission`` decides what is granted.
    """
    services = (operation_list or {}).get("serviceInfo") or []
    rows: list[dict[str, Any]] = []
    for svc in services:
        if not isinstance(svc, dict):
            continue
        sid = str(svc.get("serviceId") or "?")
        enabled = _enabled(svc)
        ops_raw = [
            o
            for o in (svc.get("operation") or [])
            if isinstance(o, dict) and o.get("id")
        ]
        ops = [str(o["id"]) for o in ops_raw]
        granted_raw = [o for o in ops_raw if enabled and op_granted(o)]
        granted_ops = [str(o["id"]) for o in granted_raw]
        # Per-operation HTTP method is authoritative here (a raw operationList
        # carries it); the id prefix is only the fallback, and an op that is
        # neither read nor command makes the row "unknown", not "no".
        exposes = _exposes_state([_op_command_state(o) for o in granted_raw])
        era = host_era(_service_base(svc))
        read = read_results.get(sid)
        rows.append(
            _row(
                sid,
                enabled,
                ops,
                granted_ops,
                exposes,
                era,
                read if isinstance(read, dict) and read else None,
            )
        )
    return _assemble(rows)


def build_rows_from_reports(reports: list[Any]) -> dict[str, Any]:
    """One VIN's row block from the diagnostics ``mbb_capability`` report list.

    Each report is ``{service_id, enabled, granted_operations, …}``. The
    diagnostics already applied per-operation permission upstream, so
    ``granted_operations`` ARE the grantable ops. It lists no denied operations
    and no host, so ``ops`` == ``granted_ops`` and ``host_era`` is always
    "unknown" for this input.
    """
    rows: list[dict[str, Any]] = []
    for rep in reports:
        if not isinstance(rep, dict):
            continue
        sid = str(rep.get("service_id") or "?")
        enabled = bool(rep.get("enabled"))
        g = rep.get("granted_operations")
        granted_ops = [str(x) for x in g if isinstance(x, str)] if isinstance(g, list) else []
        # The diagnostics lists no HTTP method, so command detection falls back
        # to the id prefix; an op matching no prefix makes the row "unknown".
        exposes = _exposes_state([_id_command_state(o) for o in granted_ops])
        rows.append(_row(sid, enabled, granted_ops, granted_ops, exposes, "unknown", None))
    return _assemble(rows)


def extract_operation_list(doc: Any) -> dict[str, Any]:
    """Find a raw operationList in a captured JSON doc, tolerant of nesting."""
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


def extract_mbb_capability(doc: Any) -> dict[str, Any]:
    """Find the diagnostics ``mbb_capability`` block: ``{masked_vin: [reports]}``."""
    if not isinstance(doc, dict):
        return {}
    cand = doc.get("mbb_capability")
    if isinstance(cand, dict):
        return cand
    data = doc.get("data")
    if isinstance(data, dict):
        nested = data.get("mbb_capability")
        if isinstance(nested, dict):
            return nested
    return {}


def _main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0 if len(argv) >= 2 else 2
    doc = json.loads(pathlib.Path(argv[1]).read_text(encoding="utf-8"))
    reads: dict[str, Any] = {}
    if len(argv) > 2:
        loaded = json.loads(pathlib.Path(argv[2]).read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            reads = loaded
    oplist = extract_operation_list(doc)
    if oplist.get("serviceInfo"):
        print(json.dumps(build_capability_rows(oplist, reads), indent=2, sort_keys=True))
        return 0
    cap = extract_mbb_capability(doc)
    if cap:
        by_vin = {
            str(vin): build_rows_from_reports(reports if isinstance(reports, list) else [])
            for vin, reports in cap.items()
        }
        print(json.dumps({"by_vin": by_vin}, indent=2, sort_keys=True))
        return 0
    print(
        "no serviceInfo and no mbb_capability found — pass a raw operationList "
        "or the integration diagnostics (#2834).",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
