# SPDX-License-Identifier: AGPL-3.0-or-later
"""Raw per-ECU _XIX_ CAN signals are consumed as metadata, not re-mapped (#2636).

The 2026-12-15 array dialect mirrors internal ECU mnemonics
(``<signal>_XIX_<module>_XIX_<platform>``) that each duplicate a value an
existing sensor already shows. They are consumed so the Vehicle Data Scout
stops re-filing them; the odometer one is NOT fed into odometer_km."""
from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData

# Exact field names and sample values from the #2636 report body (volkswagen).
_REDUNDANT = {
    "KBI_Kilometerstand_XIX_Diagnose_01_XIX_E3V_VLAN_Connect": "20648.0 Unit_KiloMeter",
    "ESP_v_Signal_XIX_ESP_21_XIX_E3V_VLAN_Connect": "4.76 Unit_KiloMeterPerHour",
    "KL_Innen_Temp_XIX_Klima_03_XIX_E3V_VLAN_Connect": "23.0 Unit_DegreCelsi",
    "ZAS_Kl_15_XIX_Klemmen_Status_01_XIX_E3V_VLAN_Connect": "aus",
}


def test_xix_signals_consumed_and_odometer_not_fed() -> None:
    fields = dict(_REDUNDANT)
    # An unrelated, unknown _XIX_ signal must STILL surface for discovery.
    fields["BMS_SOC_XIX_Batterie_02_XIX_E3V_VLAN_Connect"] = "55.0 Unit_Percent"
    d = map_dataset_to_vehicle_data(fields, VehicleData(vin="X"))
    # the four known-redundant signals are consumed (Scout stops re-filing)
    for consumed in _REDUNDANT:
        assert consumed not in d.raw_unmapped_fields
    # the raw odometer CAN signal is NOT fed into the monotonic odometer sensor
    assert d.odometer_km is None
    # the road-speed / cabin-temp signals did not hijack existing sensors
    assert d.current_speed_kmh is None
    assert d.cabin_temp is None
    # an unknown _XIX_ signal stays discoverable -- the prefix match is narrow
    assert "BMS_SOC_XIX_Batterie_02_XIX_E3V_VLAN_Connect" in d.raw_unmapped_fields


def test_xix_denoise_leaves_a_real_odometer_source_untouched() -> None:
    # A car that reports BOTH the documented odometer source and the raw CAN
    # mnemonic: the documented value wins, the raw mnemonic is only consumed.
    d = map_dataset_to_vehicle_data(
        {"KBI_Kilometerstand_XIX_Diagnose_01_XIX_E3V_VLAN_Connect": "20648.0 Unit_KiloMeter"},
        VehicleData(vin="X", odometer_km=123456),
    )
    assert d.odometer_km == 123456
    assert (
        "KBI_Kilometerstand_XIX_Diagnose_01_XIX_E3V_VLAN_Connect"
        not in d.raw_unmapped_fields
    )
