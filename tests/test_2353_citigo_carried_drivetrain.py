# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
import pytest

from custom_components.vag_connect.cariad.vehicle_cache import reconcile


@pytest.mark.parametrize("model", ["Citigo-e", "CITIGOe iV", "  Citigo-e   iV "])
def test_citigo_e_does_not_return_cached_combustion_evidence(model):
    previous = {
        "fuel_level": 0,
        "combustion_range_km": 110,
        "battery_soc": 71,
        "field_imported_from_export": ["fuel_level", "battery_soc"],
        "field_sources": {"fuel_level": "eu_data_act", "battery_soc": "eu_data_act"},
    }
    fresh = {"model": model, "has_battery": True, "is_electric": True,
             "has_combustion": False, "is_hybrid": False}
    out, _ = reconcile(previous, fresh)
    assert out["is_electric"] is True
    assert out["has_combustion"] is False
    assert out["is_hybrid"] is False
    assert out.get("fuel_level") is None
    assert out.get("combustion_range_km") is None
    assert out["battery_soc"] == 71
    assert "fuel_level" not in out.get("field_sources", {})
    assert "fuel_level" not in out.get("field_imported_from_export", [])
    assert previous["fuel_level"] == 0
    again, _ = reconcile(out, fresh)
    assert again.get("fuel_level") is None
    assert again["is_hybrid"] is False


@pytest.mark.parametrize(
    "fresh",
    [
        {"model": "Citigo", "has_combustion": True},
        {"model": "Superb iV", "has_combustion": True, "has_battery": True},
        {"model": None, "has_battery": True},
        {"model": "Citigo-e", "has_battery": True},
        {"model": "Citigo-e", "is_electric": True, "has_combustion": True},
        {"model": "Citigo-e", "is_electric": True, "is_hybrid": True},
        {"model": "Citigo-e", "is_electric": True,
         "field_sources": {"model": "skoda_official"}},
        {"model": "Citigo-e", "is_electric": True, "combustion_range_km": 0},
    ],
)
def test_fuel_kept_when_identity_is_unclear_or_current_data_conflicts(fresh):
    out, _ = reconcile({"fuel_level": 28}, fresh)
    assert out["fuel_level"] == 28
    assert out["has_combustion"] is True
