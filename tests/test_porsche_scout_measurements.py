# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read the Cayenne Electric measurements from Scout report #2865."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.binary_sensor import BINARY_DESCRIPTIONS, VagConnectBinarySensor
from custom_components.vag_connect.cariad._unexpected_keys import detect_unexpected
from custom_components.vag_connect.cariad.api.porsche import PorscheClient
from custom_components.vag_connect.sensor import SENSOR_DESCRIPTIONS, VagConnectSensor


def _values() -> dict:
    return {
        "HVAC_SUMMARY": {
            "outdoorTemperature": 268.65, "triggerType": "STOP",
            "climateZonesEnabled": {
                "frontLeft": True, "frontRight": False, "rearLeft": False, "rearRight": True,
            },
        },
        "CHARGING_SETTINGS": {"batteryCareMode": False},
        "OPEN_STATE_SUNROOF_REAR": {"isOpen": False},
        "OTA_UPDATE_DETAILS": {"updateState": "NOT_AVAILABLE"},
        "TRIP_STATISTICS_CYCLIC": {
            "distanceKm": 72.5, "avgSpeedKmh": 42.8, "drivingTimeMinutes": 102,
            "avgKwhPerHundredKm": 19.7,
        },
        "TIRE_PRESSURE_FRONT_LEFT": {"differenceBar": -0.2, "actualPressureBar": 2.4},
        "TIRE_PRESSURE_FRONT_RIGHT": {"differenceBar": 0.0},
        "TIRE_PRESSURE_REAR_LEFT": {"differenceBar": 0.1},
        "TIRE_PRESSURE_REAR_RIGHT": {"differenceBar": -0.3},
    }


_EXPECTED = {
    "outside_temp": -4.5, "climatisation_reason": "STOP",
    "climate_zone_front_left": True, "climate_zone_front_right": False,
    "climate_zone_rear_left": False, "climate_zone_rear_right": True,
    "sunroof_rear_closed": True, "software_update_status": "NOT_AVAILABLE", "battery_care": False,
    "cyclic_trip_distance_km": 72.5, "cyclic_trip_avg_speed_kmh": 42.8,
    "cyclic_trip_duration_min": 102, "cyclic_trip_avg_electric_consumption_kwh_100km": 19.7,
    "tyre_pressure_diff_fl": -0.2, "tyre_pressure_diff_fr": 0.0,
    "tyre_pressure_diff_rl": 0.1, "tyre_pressure_diff_rr": -0.3,
}


def _overview(values: dict, enabled: bool = True) -> dict:
    return {"measurements": [
        {"key": key, "value": value, "status": {"isEnabled": enabled}}
        for key, value in values.items()
    ]}


async def _read(overview: dict) -> dict:
    client = PorscheClient.__new__(PorscheClient)
    client._get = AsyncMock(return_value=overview)
    data = await client.get_status("X")
    client._get.assert_awaited_once()
    return data.to_dict()


@pytest.mark.asyncio
async def test_existing_model_and_entities() -> None:
    data = await _read(_overview(_values()))
    assert {k: data[k] for k in _EXPECTED} == _EXPECTED
    assert data["tire_pressure_front_left_bar"] == 2.4
    assert data["tire_pressure_warning"] is None
    assert data["ota_update_available"] is None
    coord = MagicMock()
    coord.vehicles = coord.data = {"X": data}
    coord.entry.data = {"brand": "porsche"}
    for key, value in _EXPECTED.items():
        if key in {"software_update_status", "climatisation_reason"}:
            continue  # Raw status fields in diagnostics.
        if isinstance(value, bool):
            binary = next(d for d in BINARY_DESCRIPTIONS if d.key == key)
            assert VagConnectBinarySensor(coord, "X", binary).is_on is (
                not value if key == "sunroof_rear_closed" else value
            )
        else:
            sensor = next(d for d in SENSOR_DESCRIPTIONS if d.key == key)
            assert VagConnectSensor(coord, "X", sensor).native_value == value


@pytest.mark.asyncio
async def test_absent_disabled_and_malformed_measurements() -> None:
    for overview in (_overview({}), _overview(_values(), False)):
        data = await _read(overview)
        assert all(data[k] is None for k in _EXPECTED)
    data = await _read(_overview({
        "HVAC_SUMMARY": {"outdoorTemperature": 0, "triggerType": " ", "climateZonesEnabled": {"rearRight": 1}},
        "TIRE_PRESSURE_FRONT_LEFT": {"differenceBar": True},
        "TIRE_PRESSURE_REAR_LEFT": {"differenceBar": float("inf")},
        "TRIP_STATISTICS_CYCLIC": {
            "distanceKm": -1, "avgSpeedKmh": False, "drivingTimeMinutes": 3.5,
            "avgKwhPerHundredKm": float("nan"),
        },
        "CHARGING_SETTINGS": {"batteryCareMode": "false"},
        "OPEN_STATE_SUNROOF_REAR": {"isOpen": 0},
        "OTA_UPDATE_DETAILS": {"updateState": {}},
    }))
    assert all(data[k] is None for k in _EXPECTED)


@pytest.mark.asyncio
async def test_open_rear_roof_and_zero_cycle() -> None:
    data = await _read(_overview({
        "OPEN_STATE_SUNROOF_REAR": {"isOpen": True},
        "TRIP_STATISTICS_CYCLIC": {"distanceKm": 0, "avgSpeedKmh": 0, "drivingTimeMinutes": 0},
        "TRIP_STATISTICS_CYCLIC_HISTORY": {"list": [{"distanceKm": 200}]},
    }))
    assert data["sunroof_rear_closed"] is False
    assert data["cyclic_trip_distance_km"] == data["cyclic_trip_duration_min"] == 0
    assert data["cyclic_trip_avg_speed_kmh"] == 0


def test_scout_measurements_keeps_unknown_fields() -> None:
    values = _values()
    values["HVAC_SUMMARY"]["climateZonesEnabled"]["futureZone"] = True
    payload = _overview(values)
    findings = detect_unexpected("porsche", "overview", payload)
    assert {f.path: f.sample_masked for f in findings} == {
        "measurements.HVAC_SUMMARY.climateZonesEnabled.futureZone": "<bool>",
    }
