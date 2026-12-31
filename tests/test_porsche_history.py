# SPDX-License-Identifier: AGPL-3.0-or-later
"""Porsche trip and alarm history from the Cayenne Electric Scout report #2865."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.cariad._unexpected_keys import detect_unexpected
from custom_components.vag_connect.cariad.api.porsche import PorscheClient
from custom_components.vag_connect.sensor import (
    SENSOR_DESCRIPTIONS,
    PorscheHistorySensor,
    VagConnectSensor,
    async_setup_entry,
)


async def read(values, enabled=True):
    client = PorscheClient.__new__(PorscheClient)
    client._get = AsyncMock(
        return_value={
            "measurements": [
                {"key": k, "value": v, "status": {"isEnabled": enabled}}
                for k, v in values.items()
            ]
        }
    )
    data = (await client.get_status("X")).to_dict()
    client._get.assert_awaited_once()
    return data


def entity(data, key):
    coord = MagicMock()
    coord.vehicles = coord.data = {"X": data}
    coord.entry.data = {"brand": "porsche"}
    desc = next(d for d in SENSOR_DESCRIPTIONS if d.key == key)
    cls = VagConnectSensor if key == "alarm_reason" else PorscheHistorySensor
    return cls(coord, "X", desc)


@pytest.mark.asyncio
async def test_history():
    rows = [
        {
            "tripEndTime": f"2026-03-0{i}T10:00:00Z",
            "distanceKm": i,
            "avgSpeedKmh": 0,
            "drivingTimeMinutes": 8,
            "avgKwhPerHundredKm": -1.2,
            "private": "omit",
        }
        for i in range(1, 8)
    ]
    values = {
        "TRIP_STATISTICS_" + k + "_HISTORY": {"list": rows}
        for k in ("SHORT_TERM", "LONG_TERM", "CYCLIC")
    }
    values["CAR_ALARMS_HISTORY"] = {
        "list": [
            {"triggeredDateTime": "2026-01-01T11:00:00+02:00", "type": "OLDER"},
            {"triggeredDateTime": "2026-01-01T10:00:00Z", "type": "INTERIOR"},
        ]
    }
    data = await read(values)
    for key in (
        "last_trip_distance_km",
        "lifetime_trip_distance_km",
        "cyclic_trip_distance_km",
    ):
        data[key] = 9
        sensor = entity(data, key)
        assert sensor.native_value == 9
        attrs = sensor._key_platform_attributes()
        assert attrs["history_count"] == 7
        recent = attrs["recent_trips"]
        assert [row["distance_km"] for row in recent] == list(range(7, 0, -1))
        assert "recent_trips" in sensor._unrecorded_attributes
        assert recent[0] == {
            "timestamp": "2026-03-07T10:00:00+00:00",
            "distance_km": 7,
            "avg_speed_kmh": 0,
            "duration_min": 8,
            "avg_electric_kwh_100km": -1.2,
        }
    assert data["trip_count"] is None  # The backend window is not a full logbook.
    assert "short_term_trip_history" not in data
    assert (
        entity(data, "last_trip_distance_km")._key_platform_attributes()["recent_trips"]
        == data["recent_trips"]
    )
    alarm = entity(data, "last_alarm_at")
    assert alarm.native_value.hour == 10
    assert len(alarm._key_platform_attributes()["recent_alarms"]) == 2
    assert entity(data, "alarm_reason").native_value == "INTERIOR"
    assert (await read(values, False))["last_alarm_at"] is None


@pytest.mark.asyncio
async def test_bad_history():
    data = await read(
        {
            "CAR_ALARMS_HISTORY": {"list": [{"triggeredDateTime": "bad"}]},
            "TRIP_STATISTICS_LONG_TERM_HISTORY": {
                "list": [None, {"tripEndTime": "2026-01-01"}]
            },
            "TRIP_STATISTICS_SHORT_TERM_HISTORY": {"list": []},
        }
    )
    assert data["last_alarm_at"] is data["long_term_trip_history"] is None
    assert data["recent_trips"] == []
    assert entity(data, "last_trip_distance_km")._key_platform_attributes() is None


@pytest.mark.asyncio
async def test_history_windows_do_not_overwrite_one_another():
    values = {}
    for i, key in enumerate(("SHORT_TERM", "LONG_TERM", "CYCLIC"), 1):
        values[f"TRIP_STATISTICS_{key}_HISTORY"] = {
            "list": [{"tripEndTime": "2026-03-01T12:00:00Z", "distanceKm": i}]
        }
    data = await read(values)
    assert data["recent_trips"][0]["distance_km"] == 1
    assert data["long_term_trip_history"][0]["distance_km"] == 2
    assert data["cyclic_trip_history"][0]["distance_km"] == 3
    assert data["last_trip_distance_km"] is None


@pytest.mark.asyncio
async def test_history_setup():
    alarms = [
        {"triggeredDateTime": f"2026-03-{n:02}T00:00:00Z", "type": "TEST"}
        for n in range(1, 21)
    ]
    data = await read({"CAR_ALARMS_HISTORY": {"list": alarms}})
    data.update(
        cyclic_trip_distance_km=0,
        cyclic_trip_history=[{"distance_km": 1}],
        last_trip_distance_km=3,
        recent_trips=[{"distance_km": i} for i in range(7)],
    )
    assert not any(d.key.endswith("_trip_history_count") for d in SENSOR_DESCRIPTIONS)
    for brand in ("porsche", "volkswagen"):
        coord = MagicMock()
        coord.vehicles = coord.data = {"X": data}
        coord.is_companion.return_value = coord.read_capability_hidden.return_value = (
            False
        )
        entry = coord.entry
        entry.runtime_data = coord
        entry.options = {}
        entry.data = {"brand": brand}
        added = []
        await async_setup_entry(MagicMock(), entry, added.extend)
        sensors = {
            e.entity_description.key: e
            for e in added
            if isinstance(e, VagConnectSensor)
        }
        if brand == "porsche":
            attrs = sensors["last_alarm_at"]._key_platform_attributes()
            assert attrs["history_count"] == len(attrs["recent_alarms"]) == 20
            assert (
                sensors["cyclic_trip_distance_km"]._key_platform_attributes()[
                    "history_count"
                ]
                == 1
            )
        else:
            assert sensors["last_alarm_at"]._key_platform_attributes() is None
            assert (
                len(
                    sensors["last_trip_distance_km"]._key_platform_attributes()[
                        "recent_trips"
                    ]
                )
                == 5
            )


def test_scout_history_keeps_unknown_fields() -> None:
    trip = {"distanceKm": 4, "avgSpeedKmh": 20, "drivingTimeMinutes": 12,
            "avgKwhPerHundredKm": 18.5, "tripEndTime": "2026-03-01T10:00:00Z"}
    payload = {"measurements": [
        {"key": "TRIP_STATISTICS_SHORT_TERM_HISTORY", "value": {"list": [trip]}},
        {"key": "TRIP_STATISTICS_LONG_TERM_HISTORY", "value": {"list": [trip]}},
        {"key": "TRIP_STATISTICS_CYCLIC_HISTORY", "value": {"list": [trip, {"futureField": 1}]}},
        {"key": "CAR_ALARMS_HISTORY", "value": {"list": [
            {"type": "test", "triggeredDateTime": trip["tripEndTime"], "futureAlarm": False},
        ]}},
    ]}
    findings = detect_unexpected("porsche", "overview", payload)
    assert {f.path: f.sample_masked for f in findings} == {
        "measurements.TRIP_STATISTICS_CYCLIC_HISTORY.list.futureField": "<int>",
        "measurements.CAR_ALARMS_HISTORY.list.futureAlarm": "<bool>",
    }
