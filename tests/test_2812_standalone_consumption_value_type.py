# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2812 (Vehicle Data Scout) — the flat ``consumption_value_type`` leaf was
consumed only when a ``consumption_values`` array was also present.

#2636 reads ``consumption_value_type`` as the context qualifier of the
per-band consumption set, but only inside the block guarded by a non-empty
array. The continuous export of 5.16.0 also sends it standalone, with no
``consumption_values`` at all, and then it stayed in ``raw_unmapped_fields`` and
the Scout re-filed it (#2812, #2816, #2820, #2822, #2823, #2825, #2828, #2829).

Pinned here: ``consumption_value_type`` is consumed and surfaced on the same
context attribute whether or not the array is present. The flat ``driving_mode``
leaf shipped beside it is deliberately NOT consumed — it is an identified value
that may yet deserve an entity, so it stays a genuine discovery under #1816
(the no-suppression policy, see test_4712).
"""
from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData


def _map(fields: dict[str, str]) -> VehicleData:
    return map_dataset_to_vehicle_data(dict(fields), VehicleData(vin="X"))


def test_standalone_consumption_value_type_is_consumed_and_surfaced() -> None:
    d = _map(
        {
            "consumption_value_type": "CONSUMPTION_VALUE_TYPE_PSD",
            "driving_mode": "DRIVING_MODE_TYPE_STANDARD_MODE",
        }
    )
    assert "consumption_value_type" not in d.raw_unmapped_fields
    assert d.eu_data_act_consumption_value_type == "CONSUMPTION_VALUE_TYPE_PSD"
    # driving_mode is an identified value, not metadata — kept for #1816.
    assert "driving_mode" in d.raw_unmapped_fields


def test_consumption_value_type_with_an_array_is_unchanged() -> None:
    d = _map(
        {
            "consumption_values.[0].speed_threshold_index": "1",
            "consumption_values.[0].consumption": "15.3",
            "consumption_value_type": "CONSUMPTION_VALUE_TYPE_REAL",
        }
    )
    assert "consumption_value_type" not in d.raw_unmapped_fields
    assert d.eu_data_act_consumption_value_type == "CONSUMPTION_VALUE_TYPE_REAL"
    assert d.eu_data_act_consumption_values
