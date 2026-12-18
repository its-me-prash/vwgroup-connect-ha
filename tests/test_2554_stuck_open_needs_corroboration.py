# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2554 — a stuck ``open=true`` on the 2026-12 array export must not be trusted.

On some cars (MEB) the continuous export never sends ``open=false`` for a shut
door or window; a stale ``open=true`` then sticks on a locked, parked car, and
the old mapper reported every door/window open. The corroboration rule: trust a
``true`` only when a sibling index reports an explicit ``false`` — proof the car
does send ``false`` on this container. Without that proof the slot stays
unknown; an explicit ``false`` is always trusted.

Synthetic fields only — no VIN, user id, cookies or real telemetry.
"""
from __future__ import annotations

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData

VIN = "WVWZZZTESTVHN2554"


# ── doors ────────────────────────────────────────────────────────────────────

def test_doors_all_true_no_false_stay_unknown() -> None:
    """The stuck-``true`` payload: every door open, none explicitly closed."""
    fields = {
        "doors.[0].open": "true",
        "doors.[1].open": "true",
        "doors.[1].position": "FIRST_ROW_RIGHT",
        "doors.[2].open": "true",
        "doors.[2].position": "SECOND_ROW_LEFT",
        "doors.[3].open": "true",
        "doors.[3].position": "SECOND_ROW_RIGHT",
    }
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin=VIN))
    assert d.doors_individual == {}
    assert d.doors_open is None


def test_doors_true_trusted_once_a_sibling_is_explicitly_false() -> None:
    """A real open door: one sibling reports ``false``, so ``true`` is trusted."""
    fields = {
        "doors.[0].open": "true",
        "doors.[1].open": "false",
        "doors.[1].position": "FIRST_ROW_RIGHT",
        "doors.[2].open": "false",
        "doors.[2].position": "SECOND_ROW_LEFT",
        "doors.[3].open": "false",
        "doors.[3].position": "SECOND_ROW_RIGHT",
    }
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin=VIN))
    assert d.doors_individual == {
        "frontLeft": True,
        "frontRight": False,
        "rearLeft": False,
        "rearRight": False,
    }
    assert d.doors_open is True


def test_doors_all_explicitly_closed_read_closed() -> None:
    fields = {
        "doors.[0].open": "false",
        "doors.[1].open": "false",
        "doors.[1].position": "FIRST_ROW_RIGHT",
    }
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin=VIN))
    assert d.doors_individual == {"frontLeft": False, "frontRight": False}
    assert d.doors_open is False


# ── windows (model stores ``not opened``: True == CLOSED) ─────────────────────

def test_windows_all_true_no_false_stay_unknown() -> None:
    fields = {
        "windows.[0].open": "true",
        "windows.[2].open": "true",
        "windows.[2].position": "SECOND_ROW_LEFT",
    }
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin=VIN))
    assert d.windows_individual == {}
    assert d.windows_open is None


def test_windows_true_trusted_once_a_sibling_is_explicitly_false() -> None:
    fields = {
        "windows.[0].open": "true",
        "windows.[1].open": "false",
        "windows.[1].position": "FIRST_ROW_RIGHT",
    }
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin=VIN))
    # frontLeft open (stored False), frontRight closed (stored True)
    assert d.windows_individual == {"frontLeft": False, "frontRight": True}
    assert d.windows_open is True


# ── fill-if-empty: the old dialect still wins ─────────────────────────────────

def test_existing_value_is_not_overwritten() -> None:
    data = VehicleData(vin=VIN)
    data.doors_individual = {"frontLeft": False}
    data.doors_open = False
    fields = {
        "doors.[0].open": "true",
        "doors.[1].open": "false",   # a false sibling exists, yet frontLeft is held
        "doors.[1].position": "FIRST_ROW_RIGHT",
    }
    map_dataset_to_vehicle_data(fields, data)
    assert data.doors_individual["frontLeft"] is False
    assert data.doors_open is False
