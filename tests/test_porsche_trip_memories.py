# SPDX-License-Identifier: AGPL-3.0-or-later
"""Porsche trip memories from the Cayenne Electric Scout report #2865."""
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
async def test_trip_memories():
    trip = {"avgSpeedKmh": 0, "drivingTimeMinutes": 10.0, "avgKwhPerHundredKm": 12.5,
            "tripEndTime": "2026-03-01T10:00:00Z"}
    data = await read({"TRIP_STATISTICS_SHORT_TERM": dict(trip, distanceKm=4.5),
                       "TRIP_STATISTICS_LONG_TERM": dict(trip, distanceKm=50.25),
                       "TRIP_STATISTICS_CYCLIC": trip})
    for key, expected in {
        "last_trip_distance_km": 4.5, "last_trip_duration_min": 10, "last_trip_avg_speed_kmh": 0,
        "short_term_avg_electric_consumption_kwh_100km": 12.5,
        "lifetime_trip_distance_km": 50.25, "lifetime_travel_time_min": 10, "lifetime_avg_speed_kmh": 0,
        "lifetime_avg_electric_consumption_kwh_100km": 12.5,
    }.items():
        assert entity(data, key).native_value == expected
    for period in ("short_term", "long_term", "cyclic"):
        assert entity(data, period + "_trip_ended_at").native_value.isoformat() == "2026-03-01T10:00:00+00:00"
    assert data["last_trip_timestamp"] == "2026-03-01T10:00:00+00:00"
    assert data["odometer_km"] is data["lifetime_distance_km"] is data["last_trip_reset_at"] is None


@pytest.mark.asyncio
async def test_invalid_trip():
    bad = {"distanceKm": True, "avgSpeedKmh": float("inf"), "drivingTimeMinutes": 0.1,
           "tripEndTime": "2026-03-01", "avgKwhPerHundredKm": "bad"}
    data = await read({"TRIP_STATISTICS_LONG_TERM": bad, "TRIP_STATISTICS_CYCLIC": []})
    for key in ("lifetime_trip_distance_km", "lifetime_travel_time_min", "lifetime_avg_speed_kmh",
                "lifetime_avg_electric_consumption_kwh_100km", "long_term_trip_ended_at"):
        assert data[key] is None
    data = await read({"TRIP_STATISTICS_LONG_TERM": {"distanceKm": 2}}, False)
    assert data["lifetime_trip_distance_km"] is None


@pytest.mark.asyncio
async def test_inline_trip_sensors_are_reachable():
    from custom_components.vag_connect.sensor import async_setup_entry

    data = await read({"TRIP_STATISTICS_SHORT_TERM": {"distanceKm": 0, "tripEndTime": "2026-03-01T10:00:00Z"},
                       "TRIP_STATISTICS_LONG_TERM": {"avgKwhPerHundredKm": 19.8}})
    data["has_battery"] = True
    for brand in ("porsche", "volkswagen"):
        coord = MagicMock()
        coord.vehicles = coord.data = {"X": data}
        coord.is_companion.return_value = False
        coord.read_capability_hidden.return_value = False
        entry = coord.entry
        entry.runtime_data = coord
        entry.options = {}
        entry.data = {"brand": brand}
        added = []
        await async_setup_entry(MagicMock(), entry, added.extend)
        descs = {e.entity_description.key: e.entity_description for e in added if hasattr(e, "entity_description")}
        assert "last_trip_distance_km" in descs
        assert "lifetime_avg_electric_consumption_kwh_100km" in descs
        assert "short_term_trip_distance_km" not in descs
        assert "last_trip_duration_min" not in descs
        if brand == "porsche":
            assert "short_term_trip_ended_at" in descs
            assert not descs["last_trip_distance_km"].entity_registry_enabled_default
            assert descs["last_trip_distance_km"].translation_key == "short_term_trip_distance_km"
        else:
            assert "short_term_trip_ended_at" not in descs
            assert descs["last_trip_distance_km"].translation_key == "last_trip_distance_km"


def test_scout_trip_memories_keeps_unknown_fields() -> None:
    trip = {"distanceKm": 4, "avgSpeedKmh": 20, "drivingTimeMinutes": 12,
            "avgKwhPerHundredKm": 18.5, "tripEndTime": "2026-03-01T10:00:00Z"}
    payload = {"measurements": [
        {"key": "TRIP_STATISTICS_SHORT_TERM", "value": trip},
        {"key": "TRIP_STATISTICS_LONG_TERM", "value": trip},
        {"key": "TRIP_STATISTICS_CYCLIC", "value": {"tripEndTime": trip["tripEndTime"], "futureField": 1}},
    ]}
    findings = detect_unexpected("porsche", "overview", payload)
    assert {f.path: f.sample_masked for f in findings} == {
        "measurements.TRIP_STATISTICS_CYCLIC.futureField": "<int>",
    }
