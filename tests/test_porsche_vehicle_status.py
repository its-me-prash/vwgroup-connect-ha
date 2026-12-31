# SPDX-License-Identifier: AGPL-3.0-or-later
"""Porsche vehicle diagnostics from the Cayenne Electric Scout report #2865."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.cariad._unexpected_keys import detect_unexpected
from custom_components.vag_connect.cariad.api.porsche import PorscheClient
from custom_components.vag_connect.sensor import SENSOR_DESCRIPTIONS, VagConnectSensor


async def read(values, enabled=True):
    client = PorscheClient.__new__(PorscheClient)
    client._get = AsyncMock(return_value={"measurements": [
        {"key": k, "value": v, "status": {"isEnabled": enabled}}
        for k, v in values.items()
    ]})
    data = (await client.get_status("X")).to_dict()
    client._get.assert_awaited_once()
    return data


def entity(data, key):
    coord = MagicMock()
    coord.vehicles = coord.data = {"X": data}
    coord.entry.data = {"brand": "porsche"}
    desc = next(d for d in SENSOR_DESCRIPTIONS if d.key == key)
    return VagConnectSensor(coord, "X", desc)


@pytest.mark.asyncio
async def test_vehicle_status():
    from custom_components.vag_connect.binary_sensor import BINARY_DESCRIPTIONS, VagConnectBinarySensor

    values = {"GLOBAL_PRIVACY_MODE": {"isEnabled": False}, "OTA_CONSENT_STATUS": {"isConsentGiven": True},
              "E_RANGE": {"kilometers": 389, "isRouteBasedRange": False}, "TIMEZONE": {"offset": "+05:30"},
              "BEM_LEVEL": {"status": "NORMAL", "supportedStatuses": ["NORMAL", 4]},
              "GLOBAL_TIMESTAMP": {"timestamp": "2026-03-01T10:00:00Z"}, "HVAC_SUMMARY": {"type": "CLIMATIZER", "status": "OFF"}}
    data = await read(values)
    coord = MagicMock()
    coord.vehicles = coord.data = {"X": data}
    coord.entry.data = {"brand": "porsche"}
    for key, expected in (("global_privacy_mode", False), ("ota_consent_given", True)):
        desc = next(d for d in BINARY_DESCRIPTIONS if d.key == key)
        assert not desc.entity_registry_enabled_default
        assert VagConnectBinarySensor(coord, "X", desc).is_on is expected
    assert entity(data, "data_captured_at").native_value.isoformat() == "2026-03-01T10:00:00+00:00"
    assert data["last_seen_at"] is data["last_updated_at"] is None
    assert data["climate_mode"] is data["ota_update_available"] is None
    assert not any(d.key == "route_based_range" for d in BINARY_DESCRIPTIONS)
    assert not any(d.key in ("climate_system_type", "vehicle_utc_offset") for d in SENSOR_DESCRIPTIONS)
    assert entity(data, "data_captured_at").extra_state_attributes["vehicle_utc_offset"] == "+05:30"
    climate = entity(data, "climatisation_state")
    assert climate.native_value == "OFF"
    assert climate.extra_state_attributes["climate_system_type"] == "CLIMATIZER"
    electric = entity(data, "electric_range_km")
    assert electric.native_value == 389
    assert electric.extra_state_attributes["route_based_range"] is False
    assert entity(data, "range_km")._key_platform_attributes() is None
    bem = entity(data, "bem_status")
    assert bem.native_value == "NORMAL"
    assert bem._key_platform_attributes() == {"supported_statuses": ["NORMAL"]}
    assert (await read(values, False))["global_privacy_mode"] is None


@pytest.mark.asyncio
async def test_invalid_status():
    data = await read({"GLOBAL_PRIVACY_MODE": {"isEnabled": 1}, "TIMEZONE": {"offset": "+26:00"},
                       "GLOBAL_TIMESTAMP": {"timestamp": "bad"}, "BEM_LEVEL": []})
    assert data["global_privacy_mode"] is data["vehicle_utc_offset"] is None
    assert data["bem_status"] is data["data_captured_at"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["NORMAL", "CRITICAL", "UNKNOWN_LEVEL"])
async def test_bem_management_status_is_independent_of_battery_measurements(status):
    data = await read({"BEM_LEVEL": {"status": status, "supportedStatuses": ["NORMAL", "CRITICAL"]}})
    bem = entity(data, "bem_status")
    assert not bem.entity_description.entity_registry_enabled_default
    assert bem.native_value == status
    assert bem.extra_state_attributes["supported_statuses"] == ["NORMAL", "CRITICAL"]
    for field in ("warning_12v_low", "battery_12v_soc_pct", "aux_battery_energy_pct",
                  "connection_state_battery_power_level", "voltage_12v", "battery_soc"):
        assert data[field] is None


@pytest.mark.asyncio
async def test_metadata_does_not_invent_parent_values_or_change_consent_meaning():
    values = {"E_RANGE": {"isRouteBasedRange": True}, "HVAC_SUMMARY": {"type": "CLIMATIZER"},
              "TIMEZONE": {"offset": "-03:30"}, "OTA_CONSENT_STATUS": {"isConsentGiven": False}}
    data = await read(values)
    assert data["ota_consent_given"] is False
    assert data["software_update_status"] is data["ota_update_available"] is None
    disabled = await read(values, False)
    for key, attribute, value in (("electric_range_km", "route_based_range", True),
                                  ("climatisation_state", "climate_system_type", "CLIMATIZER"),
                                  ("data_captured_at", "vehicle_utc_offset", "-03:30")):
        assert data[key] is None
        assert data[attribute] == value
        assert entity(disabled, key)._key_platform_attributes() is None


def test_scout_vehicle_status_keeps_unknown_fields() -> None:
    payload = {"measurements": [
        {"key": "BEM_LEVEL", "value": {"status": "NORMAL", "supportedStatuses": ["NORMAL"], "futureField": 0}},
        {"key": "GLOBAL_PRIVACY_MODE", "value": {"isEnabled": False}},
        {"key": "OTA_CONSENT_STATUS", "value": {"isConsentGiven": True}},
        {"key": "E_RANGE", "value": {"isRouteBasedRange": False}},
        {"key": "HVAC_SUMMARY", "value": {"type": "CLIMATIZER"}},
        {"key": "GLOBAL_TIMESTAMP", "value": {"timestamp": "2026-03-01T10:00:00Z"}},
        {"key": "TIMEZONE", "value": {"offset": "+01:00"}},
    ]}
    findings = detect_unexpected("porsche", "overview", payload)
    assert {f.path: f.sample_masked for f in findings} == {
        "measurements.BEM_LEVEL.futureField": "<int>",
    }
