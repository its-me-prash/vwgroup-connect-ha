# SPDX-License-Identifier: AGPL-3.0-or-later
"""Porsche service items from the Cayenne Electric Scout report #2865."""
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
async def test_service_items():
    item = {"id": "0001", "isVisible": False, "isActive": True, "criticality": 0,
            "timestampLastReset": "2026-03-01T10:00:00Z", "odometerLastReset": 0, "private": "omit"}
    values = {"SERVICE_PREDICTIONS": {"list": [item, None, {"id": "unknown"}]}}
    values["MAIN_SERVICE_RANGE"] = {"kilometers": 450}
    data = await read(values)
    assert data["service_km"] == 450
    assert data["service_campaign_count"] is None
    sensor = entity(data, "service_km")
    assert sensor.native_value == 450
    assert sensor._key_platform_attributes()["service_item_count"] == 1
    assert sensor._key_platform_attributes()["service_predictions"] == [
        {"code": "0001", "visible": False, "active": True, "criticality": 0,
         "last_reset": "2026-03-01T10:00:00+00:00", "odometer_last_reset_raw": 0}]
    assert (await read(values, False))["service_item_count"] is None


@pytest.mark.asyncio
async def test_bad_rows_and_limit():
    for rows, count in (([], 0), ([None], None), ([{"id": "0002", "criticality": True}] * 55, 55)):
        data = await read({"SERVICE_PREDICTIONS": {"list": rows}})
        assert data["service_item_count"] == count
        if count:
            assert len(entity(data, "service_km")._key_platform_attributes()["service_predictions"]) == 50
            assert data["service_predictions"][0] == {"code": "0002"}


@pytest.mark.asyncio
async def test_all_nine_components_on_existing_service_distance():
    expected = {
        "0007": "brake_fluid", "0016": "first_aid_kit", "0005": "brake_pads",
        "0003": "inspection", "0011": "tpms_battery_rear_right", "0012": "cabin_air_filter",
        "0010": "tpms_battery_rear_left", "0008": "tpms_battery_front_left",
        "0009": "tpms_battery_front_right",
    }
    rows = [{"id": code, "criticality": 1, "isActive": True, "isVisible": True} for code in expected]
    data = await read({"SERVICE_PREDICTIONS": {"list": rows},
                       "MAIN_SERVICE_RANGE": {"kilometers": 30000},
                       "MAIN_SERVICE_TIME": {"days": 700}})
    distance = entity(data, "service_km")
    assert distance.native_value == 30000
    assert entity(data, "service_due_in_days").native_value == 700
    assert not any(d.key == "service_item_count" for d in SENSOR_DESCRIPTIONS)
    attrs = distance.extra_state_attributes
    assert attrs["service_item_count"] == 9
    assert attrs["service_predictions"] == [
        {"code": code, "component": name, "criticality": 1, "status": "no_service_required",
         "active": True, "visible": True} for code, name in expected.items()
    ]


@pytest.mark.asyncio
async def test_unknown_codes_and_criticality_are_preserved():
    rows = [{"id": "9999", "criticality": 8, "isActive": False},
            {"id": "0003", "criticality": True}]
    data = await read({"SERVICE_PREDICTIONS": {"list": rows}})
    assert entity(data, "service_km")._key_platform_attributes() == {
        "service_item_count": 2,
        "service_predictions": [{"code": "9999", "criticality": 8, "active": False},
                                {"code": "0003", "component": "inspection"}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("km, rows, spawn", [
    (None, [{"id": "0003"}], True), (None, [], False), (None, None, False),
    (0, [], True), (1500, None, True),
])
async def test_service_sensor_creation(monkeypatch, km, rows, spawn):
    from custom_components.vag_connect import sensor

    values = {}
    if km is not None:
        values["MAIN_SERVICE_RANGE"] = {"kilometers": km}
    if rows is not None:
        values["SERVICE_PREDICTIONS"] = {"list": rows}
    data = await read(values)
    coord = MagicMock()
    coord.vehicles = coord.data = {"X": data}
    coord.entry.data = {"brand": "porsche"}
    coord.entry.options = {}
    coord.entry.runtime_data = coord
    coord.is_companion.return_value = False
    coord.read_capability_hidden.return_value = False
    register = MagicMock()
    monkeypatch.setattr(sensor, "register_dynamic_spawner", register)
    await sensor.async_setup_entry(MagicMock(), coord.entry, MagicMock())
    sensors = [s for s in register.call_args.args[3]("X", data)
               if isinstance(s, VagConnectSensor) and s.entity_description.key == "service_km"]
    assert len(sensors) == int(spawn)
    if spawn:
        assert sensors[0].native_value == km
        attrs = sensors[0]._key_platform_attributes()
        if rows is None:
            assert attrs is None
        else:
            assert attrs["service_item_count"] == len(rows)


@pytest.mark.asyncio
async def test_reset_reading_is_raw_and_independent_of_vehicle_mileage():
    data = await read({
        "MILEAGE": {"kilometers": 1200},
        "SERVICE_PREDICTIONS": {"list": [
            {"id": "0003", "odometerLastReset": 235},
            {"id": "0016", "odometerLastReset": False},
        ]},
    })
    items = entity(data, "service_km").extra_state_attributes["service_predictions"]
    assert items[0] == {"code": "0003", "component": "inspection", "odometer_last_reset_raw": 235}
    assert "odometer_last_reset_raw" not in items[1]
    assert data["odometer_km"] == 1200


def test_scout_service_items_keeps_unknown_fields() -> None:
    payload = {"measurements": [{"key": "SERVICE_PREDICTIONS", "value": {"list": [
        {"id": "test", "criticality": 0, "isActive": True, "isVisible": False,
         "odometerLastReset": 0, "timestampLastReset": "2026-03-01T10:00:00Z"},
        {"id": "other", "futureField": "test"},
    ]}}]}
    findings = detect_unexpected("porsche", "overview", payload)
    assert {f.path: f.sample_masked for f in findings} == {
        "measurements.SERVICE_PREDICTIONS.list.futureField": "<str>",
    }
