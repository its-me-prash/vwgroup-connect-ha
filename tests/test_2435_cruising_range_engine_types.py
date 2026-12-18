# SPDX-License-Identifier: AGPL-3.0-or-later
"""Additional catalogue-enum coverage from independent review."""
import pytest
from custom_components.vag_connect.cariad.auth._eu_data_act import map_dataset_to_vehicle_data
from custom_components.vag_connect.cariad.models import VehicleData


def slot(index, engine):
    base = f"battery_state_report.cruising_ranges.[{index}]"
    return {base + ".range": "42", base + ".unit": "RANGE_UNIT_KM",
            base + ".engine_type": engine}


def mapped(fields):
    return map_dataset_to_vehicle_data(fields, VehicleData(vin="X"))

# The enum for this indexed field is documented in docs/EU_DATA_ACT_DATA_DICTIONARY.md.
@pytest.mark.parametrize("engine", [
    "ENGINE_TYPE_GAS_CNG",
    "ENGINE_TYPE_GAS_LPG",
    "ENGINE_TYPE_PETROL_DIESEL",
    "ENGINE_TYPE_PETROL_GASOLINE",
    "ENGINE_TYPE_TYPE_IS_ELECTRIC",
    "ENGINE_TYPE_TYPE_IS_GAS",
    "ENGINE_TYPE_TYPE_IS_PETROL",
])
def test_documented_engine_type(engine):
    d = mapped(slot(9, engine=engine))
    assert d.eu_data_act_cruising_ranges == [
        {"range_index": 9, "range_km": 42, "engine_type": engine}
    ]


@pytest.mark.parametrize("engine", [
    "ENGINE_TYPE_INVALID",
    "ENGINE_TYPE_UNSUPPORTED",
    "ENGINE_TYPE_ELECTRIC",
    "ENGINE_TYPE_HYBRID_ELECTRIC",
])
def test_unlisted_or_sentinel_engine_type(engine):
    fields = slot(9, engine=engine)
    d = mapped(fields)
    assert d.eu_data_act_cruising_ranges == []
    assert fields.keys() <= d.raw_unmapped_fields.keys()
