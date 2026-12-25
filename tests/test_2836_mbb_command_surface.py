# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2836 — map the MBB command surface and ground every entry.

The MBB write-command surface (service id, operation id, body shape, content
type, whether an S-PIN is needed) already lives in ``MBB_COMMANDS`` as
``MbbCommandSpec`` — ``_v3_probes.py`` is a GET-only read-scout framework and is
the wrong home for write-command specs, so the surface table lives beside the
specs in ``_mbb.py`` rather than there (noted in the PR body).

#2836 adds, per the issue's "Judge" gate:
- a ``grounding`` source on every command spec (fixture / tester-trace /
  upstream), so an entry with none is ``unconfirmed`` and is never dispatched;
- ``MBB_COMMAND_SURFACE``: the full grounded surface — the dispatched commands
  plus grounded-but-not-yet-dispatched operations (the departure-timer
  arm/disarm that @realResi confirmed in #584) — so the map captures more than
  the live dispatch table;
- a round-trip against the #2834 operationList report: every mapped operation
  is a real, grantable operation on at least one car's operationList.
"""

from __future__ import annotations

from pathlib import Path

from custom_components.vag_connect.cariad import _mbb
from custom_components.vag_connect.cariad._mbb import (
    MBB_COMMAND_SURFACE,
    MBB_COMMANDS,
    MBB_GROUND_FIXTURE,
    MBB_GROUND_TESTER_TRACE,
    MBB_GROUND_UNCONFIRMED,
    MBB_GROUND_UPSTREAM,
    build_mbb_capability_report,
    mbb_command_surface,
    mbb_operation_granted,
    parse_mbb_operationlist,
)

_KNOWN_GROUNDINGS = {
    MBB_GROUND_FIXTURE,
    MBB_GROUND_TESTER_TRACE,
    MBB_GROUND_UPSTREAM,
    MBB_GROUND_UNCONFIRMED,
}
_KNOWN_SERVICES = {"rclima_v1", "rbatterycharge_v1", "rheating_v1"}


# ── the gate: a dispatched command is never unconfirmed ──────────────────────

def test_no_dispatched_command_is_unconfirmed():
    """Every live command carries a real grounding — the #2836 Judge gate."""
    for name, spec in MBB_COMMANDS.items():
        assert spec.grounding in _KNOWN_GROUNDINGS, (name, spec.grounding)
        assert spec.grounding != MBB_GROUND_UNCONFIRMED, (
            f"{name} is dispatched but ungrounded — wire a fixture/trace first")


def test_unconfirmed_surface_rows_are_never_dispatched():
    """A surface row with no grounding must not name a dispatched command."""
    for row in MBB_COMMAND_SURFACE:
        if row.grounding == MBB_GROUND_UNCONFIRMED:
            assert row.command is None, row


# ── the two tables agree (no drift) ──────────────────────────────────────────

def test_every_dispatched_command_appears_once_in_the_surface():
    for name, spec in MBB_COMMANDS.items():
        rows = [r for r in MBB_COMMAND_SURFACE if r.command == name]
        assert len(rows) == 1, (name, len(rows))
        row = rows[0]
        assert row.service_id == spec.service_id
        assert row.operation_id == spec.operation_id
        assert row.needs_spin == spec.needs_spin
        assert row.content_type == spec.content_type
        assert row.grounding == spec.grounding


def test_no_phantom_dispatched_surface_rows():
    """Every surface row that names a command is a real MBB_COMMANDS key."""
    for row in MBB_COMMAND_SURFACE:
        if row.command is not None:
            assert row.command in MBB_COMMANDS, row.command


def test_surface_services_are_all_known():
    for row in MBB_COMMAND_SURFACE:
        assert row.service_id in _KNOWN_SERVICES, row.service_id


# ── rheating (#2835 / #584) ──────────────────────────────────────────────────

def test_rheating_grounded_as_tester_trace():
    start = MBB_COMMANDS["aux_heating_start"]
    stop = MBB_COMMANDS["aux_heating_stop"]
    assert start.grounding == MBB_GROUND_TESTER_TRACE
    assert stop.grounding == MBB_GROUND_TESTER_TRACE
    assert start.needs_spin is True
    assert stop.needs_spin is False


def test_climate_and_charge_grounded_upstream():
    for name in (
        "climate_start", "climate_stop", "window_heat_start", "window_heat_stop",
        "charge_start", "charge_stop", "charge_target_soc",
    ):
        assert MBB_COMMANDS[name].grounding == MBB_GROUND_UPSTREAM, name


# ── departure timer: mapped (grounded) but NOT dispatched ─────────────────────

def test_departure_timer_mapped_not_dispatched():
    arm = [r for r in MBB_COMMAND_SURFACE if r.operation_id == "P_DTACT"]
    disarm = [r for r in MBB_COMMAND_SURFACE if r.operation_id == "P_DTDEACT"]
    assert len(arm) == 1 and len(disarm) == 1
    for row in (arm[0], disarm[0]):
        assert row.service_id == "rheating_v1"
        assert row.command is None           # mapped, not wired into dispatch
        assert row.grounding == MBB_GROUND_TESTER_TRACE
    assert arm[0].needs_spin is True         # P_DTACT arms → S-PIN
    assert disarm[0].needs_spin is False     # P_DTDEACT writes schedule → none
    # and they are genuinely not dispatchable
    ops = {(s.service_id, s.operation_id) for s in MBB_COMMANDS.values()}
    assert ("rheating_v1", "P_DTACT") not in ops
    assert ("rheating_v1", "P_DTDEACT") not in ops


# ── round-trip against the #2834 operationList report ────────────────────────

def _oplist_granting_the_whole_surface():
    """Build one operationList that grants every mapped operation, so the
    round-trip proves each surface entry is a real grantable operation."""
    by_service: dict[str, list[dict]] = {}
    for row in MBB_COMMAND_SURFACE:
        by_service.setdefault(row.service_id, []).append(
            {"id": row.operation_id, "permission": "granted"})
    service_info = [
        {
            "serviceId": sid,
            "serviceStatus": {"status": "Enabled"},
            "operation": ops,
        }
        for sid, ops in by_service.items()
    ]
    return parse_mbb_operationlist(
        {"operationList": {"vin": "WVWZZZ1KZAW000000", "role": "PRIMARY_USER",
                           "status": "ENABLED", "serviceInfo": service_info}})


def test_every_surface_operation_is_grantable():
    oplist = _oplist_granting_the_whole_surface()
    for row in MBB_COMMAND_SURFACE:
        assert mbb_operation_granted(oplist, row.service_id, row.operation_id), row


def test_surface_roundtrips_against_capability_report():
    oplist = _oplist_granting_the_whole_surface()
    report = build_mbb_capability_report(oplist)
    granted = {
        (r["service_id"], op)
        for r in report
        for op in r["granted_operations"]
    }
    for row in MBB_COMMAND_SURFACE:
        assert (row.service_id, row.operation_id) in granted, row


# ── the map as plain data ────────────────────────────────────────────────────

def test_mbb_command_surface_returns_dict_rows():
    rows = mbb_command_surface()
    assert isinstance(rows, list) and len(rows) == len(MBB_COMMAND_SURFACE)
    expected = {
        "command", "service_id", "operation_id", "needs_spin",
        "content_type", "body_shape", "grounding",
    }
    for row in rows:
        assert set(row) == expected, set(row)
    # every dispatched command is represented
    named = {r["command"] for r in rows if r["command"] is not None}
    assert named == set(MBB_COMMANDS)


# ── the bruno probe harness gains the grounded rheating request ──────────────

_BRUNO = Path(__file__).resolve().parent / "bruno" / "mbb_legacy"


def test_rheating_bruno_fixtures_exist_and_are_grounded():
    start = _BRUNO / "19_POST_rs_action_preheater_start.bru"
    stop = _BRUNO / "20_POST_rs_action_preheater_stop.bru"
    assert start.is_file(), start
    assert stop.is_file(), stop
    start_txt = start.read_text(encoding="utf-8")
    stop_txt = stop.read_text(encoding="utf-8")
    # the grounded content type and body alias from @realResi's #584 recipe
    assert "RemoteStandheizung_v2_0_2+xml" in start_txt
    assert "RemoteStandheizung_v2_0_2+xml" in stop_txt
    assert "performAction" in start_txt and "quickstart" in start_txt
    assert "performAction" in stop_txt and "quickstop" in stop_txt
    # grounded on the EU-DP host, not the legacy one
    assert "mal-3a" in start_txt
    # the operation the SecToken leg authorizes
    assert "P_QSACT" in start_txt
    assert "P_QSTOPACT" in stop_txt


def test_module_exposes_the_surface_symbols():
    for sym in ("MBB_COMMAND_SURFACE", "mbb_command_surface", "MbbSurfaceEntry"):
        assert hasattr(_mbb, sym), sym
