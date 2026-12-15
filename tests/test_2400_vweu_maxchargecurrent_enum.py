# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2400 (@HWE70) — surface the ``maxChargeCurrentAC`` STRING enum on the BFF path.

On PPE/MEB cars (Audi Q4/Q6 e-tron) the CARIAD BFF reports
``charging.chargingSettings.value.maxChargeCurrentAC`` as a string enum
(``"maximum"`` / ``"reduced"``), not an amperage. The parser ran it through
``safe_int`` and, getting ``None``, dropped it — so the value never surfaced and
the numeric "Max AC charge current" stayed unknown (which is correct on an
enum-only car). The enum is now read into ``max_charge_current_ac`` with the SAME
upper token the EU Data Act portal and the companion channel already use
(#2198 → ``MAXIMUM`` / ``REDUCED``), so the existing read-only diagnostic sensor
shows it on all three channels. No write is sent on this path (the write body for
an enum car is not yet captured), so the numeric setter is unaffected.
"""
from __future__ import annotations


def _vw_client():
    from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient

    client = VWEUClient.__new__(VWEUClient)
    client._vehicle_metadata = {}
    return client


def _raw(max_charge_current_ac):
    return {
        "charging": {
            "chargingSettings": {
                "value": {"maxChargeCurrentAC": max_charge_current_ac},
            },
        },
    }


def test_string_enum_maximum_surfaces_uppercased() -> None:
    data = _vw_client()._parse_status("VINX", _raw("maximum"), parking={})
    assert data.max_charge_current_ac == "MAXIMUM"
    # The numeric entity stays unknown — correct on an enum-only car.
    assert data.charge_max_ac_ampere is None


def test_string_enum_reduced_surfaces_uppercased() -> None:
    data = _vw_client()._parse_status("VINX", _raw("reduced"), parking={})
    assert data.max_charge_current_ac == "REDUCED"
    assert data.charge_max_ac_ampere is None


def test_numeric_amperage_stays_numeric_and_sets_no_enum() -> None:
    # Regression: a car that reports amps (Golf 7 GTE, #90) is unchanged — the
    # number is kept and the enum field is NOT populated.
    data = _vw_client()._parse_status("VINX", _raw(16), parking={})
    assert data.charge_max_ac_ampere == 16
    assert data.max_charge_current_ac is None


def test_absent_leaves_both_none() -> None:
    data = _vw_client()._parse_status("VINX", {"charging": {}}, parking={})
    assert data.max_charge_current_ac is None
    assert data.charge_max_ac_ampere is None


# ── hardening (crosscheck): only a plausible short enum token is taken ───────

def test_whitespace_padded_enum_is_trimmed_and_uppercased() -> None:
    data = _vw_client()._parse_status("VINX", _raw("  reduced  "), parking={})
    assert data.max_charge_current_ac == "REDUCED"


def test_junk_or_mixed_string_is_not_surfaced() -> None:
    # A value with a digit ("16A") or an unexpected non-alpha string is not a
    # plausible enum → not surfaced (and not mistaken for an amperage).
    for bad in ("16A", "6.5A", "!!!"):
        data = _vw_client()._parse_status("VINX", _raw(bad), parking={})
        assert data.max_charge_current_ac is None, bad


def test_overlong_backend_string_is_rejected() -> None:
    data = _vw_client()._parse_status("VINX", _raw("X" * 300), parking={})
    assert data.max_charge_current_ac is None
