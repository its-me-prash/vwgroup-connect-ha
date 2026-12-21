# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#1970 restfall — the combustion-primary twin of test_1970_combined_range_not_electric.

The combined cruising range (UUID 153e8c40, catalogue "cruising_range_combined")
lands on electric_range_km for an electric-primary PHEV, and the existing guard
clears it there. But a combustion-PRIMARY PHEV (engine_type names a combustion
token, or a secondary range + fuel imply one) routes the same combined figure to
combustion_range_km, and the electric-only guard never looked at that slot — so
the phantom survived there.

The fix mirrors the electric guard: clear the combined phantom from
combustion_range_km too, but only when the car shows electric evidence (so it is
a PHEV where combined != the combustion range). A pure-combustion car has no
electric evidence and there combined == combustion, so it is kept — the same
asymmetry the BEV branch relies on.
"""
from __future__ import annotations

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData


def _map(fields: dict) -> VehicleData:
    return map_dataset_to_vehicle_data(dict(fields), VehicleData(vin="X"))


_COMBINED = "153e8c40-4c6c-3c17-a11b-0ecc35d55b81"   # "cruising_range_combined"
_PRIMARY = "0ca40e18-0564-3eda-bcc0-7aee9ef44f04"    # "Value of the primary range"


def test_combustion_primary_phev_combined_on_combustion_is_cleared() -> None:
    """A petrol-primary PHEV (fuel + a real HV SoC) that ships ONLY the combined
    UUID lands it on combustion_range_km. FAILS BEFORE THE FIX:
    combustion_range_km == 150."""
    d = _map({
        _COMBINED: "150",
        "engine_type": "ENGINE_TYPE_PETROL",
        "fuel_level": "40",
        "battery_level_HV.value": "50",
    })
    assert d.battery_soc == 50           # electric evidence => it is a PHEV
    assert d.combustion_range_km is None  # phantom cleared
    assert d.range_km == 150             # the combined figure stays honest here


def test_pure_combustion_car_keeps_its_combined_as_combustion_range() -> None:
    """Over-reach control: a pure-combustion car (diesel, fuel, NO SoC, no
    secondary) has no electric evidence, so combined == combustion there. The
    guard must NOT fire; combustion_range_km survives."""
    d = _map({
        _COMBINED: "600",
        "engine_type": "ENGINE_TYPE_DIESEL",
        "fuel_level": "40",
    })
    assert d.combustion_range_km == 600
    assert d.electric_range_km is None


def test_combined_on_combustion_with_a_real_electric_range_is_kept() -> None:
    """Boundary against over-reach. In the fuel-reserve shape the combustion
    range reads 0, so the combined value equals the electric one and sits in the
    combustion slot while the secondary leaf fills the electric range. Because a
    real electric range IS present, this combined value is the carrier the cache
    heal (test_1970_cached_combined_range_heal) relies on, not a lone phantom, so
    the guard must leave combustion_range_km alone. Only a combined phantom with
    NO electric range is cleared."""
    d = _map({
        _COMBINED: "34",
        "estimatedcruisingrangesecondary.value": "34",
        "fuel_level": "5",
        "battery_level_HV.value": "50",
    })
    assert d.electric_range_km == 34
    assert d.combustion_range_km == 34


def test_combustion_primary_from_a_named_leaf_survives() -> None:
    """A combustion-primary PHEV whose combustion range comes from a REAL named
    leaf (not the combined UUID) must NOT be zeroed — source, not value, decides."""
    d = _map({
        "cruising_range_primary_engine": "380",
        "cruising_range_secondary_engine": "20",
        "fuel_level": "60",
    })
    assert d.combustion_range_km == 380
    assert d.electric_range_km == 20


def test_combustion_primary_combined_sum_with_a_real_secondary_is_cleared() -> None:
    """Re-grounding follow-up: a combustion-primary PHEV
    that ships the combined UUID as its primary AND a distinct real secondary
    (electric) range lands the combined SUM on combustion_range_km. 600 is the
    whole-car combined range, not the petrol range (the secondary 50 is the real
    electric part), so it is a phantom and must be cleared — even though
    electric_range_km is set. FAILS BEFORE THE G3 REFINEMENT: combustion == 600.
    Distinct from test_combined_on_combustion_with_a_real_electric_range_is_kept,
    where combined == the electric value (the fuel-reserve carrier) and is kept."""
    d = _map({
        _COMBINED: "600",
        "cruising_range_secondary_engine": "50",
        "engine_type": "ENGINE_TYPE_PETROL",
        "fuel_level": "40",
        "battery_level_HV.value": "50",
    })
    assert d.electric_range_km == 50      # the real secondary (electric) range
    assert d.combustion_range_km is None  # the combined-sum phantom is cleared
    assert d.range_km == 600              # headline still carries the combined total
