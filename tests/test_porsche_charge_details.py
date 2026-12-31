# SPDX-License-Identifier: AGPL-3.0-or-later
"""Porsche charging and departure details from the Cayenne Electric Scout report #2865."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.cariad._unexpected_keys import detect_unexpected
from custom_components.vag_connect.cariad.api.porsche import PorscheClient
from custom_components.vag_connect.sensor import SENSOR_DESCRIPTIONS, VagConnectSensor


async def read(values, enabled=True):
    client = PorscheClient.__new__(PorscheClient)
    client._get = AsyncMock(return_value={"modelType": {"engine": "BEV"}, "measurements": [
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
async def test_details():
    stamp = "2026-01-02T03:04:00+01:00"
    item = {"id": "test", "startChargingDateTimeWithOffset": stamp, "averageChargingPowerkW": 0,
            "plugInDateTimeWithOffset": stamp}
    values = {"CHARGING_SESSION_HISTORY": {"list": [item, item]},
              "DIRECT_CHARGING": {"status": "HIDDEN"},
              "CHARGING_SETTINGS": {"automaticPlugState": "LOCK", "warningThreshold": 0},
              "DEPARTURES": {"list": [{"id": 2, "isEnabled": False, "chargingOption": "OFF", "isClimatizationEnabled": False,
                                       "triggerDateTime": stamp[:-6]}]}}
    data = await read(values)
    assert data["charge_mode"] is None
    for k, expected in (("charging_warning_threshold", 0),
                        ("last_charging_session_avg_kw", 0)):
        assert entity(data, k).native_value == expected
    sessions = entity(data, "last_charging_session_avg_kw")._key_platform_attributes()["recent_sessions"]
    assert len(sessions) == 1 and sessions[0]["plugged_in_at"] == stamp and "id" not in sessions[0]
    from custom_components.vag_connect.binary_sensor import BINARY_DESCRIPTIONS, VagConnectBinarySensor

    coord = MagicMock()
    coord.vehicles = coord.data = {"X": data}
    coord.entry.data = {"brand": "porsche"}
    unlock = next(d for d in BINARY_DESCRIPTIONS if d.key == "auto_unlock_when_charged")
    assert VagConnectBinarySensor(coord, "X", unlock).is_on is False
    assert not any(d.key == "automatic_plug_state" for d in SENSOR_DESCRIPTIONS)
    for slot in (1, 2, 3):
        desc = next(d for d in BINARY_DESCRIPTIONS if d.key == f"departure_timer_{slot}_enabled")
        timer = VagConnectBinarySensor(coord, "X", desc)
        assert timer.is_on is False
        expected = {"charging_option": "OFF", "climate_enabled": False, "trigger_time": stamp[:-6]}
        assert timer._platform_attributes() == (expected if slot == 2 else None)
    assert data["departure_timer_enabled_count"] is None
    assert data["departure_timer_2_at"] is None
    disabled = await read(values, False)
    assert disabled["departure_options"] is None
    assert disabled["auto_unlock_when_charged"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [None, "UNKNOWN", "UNLOCK", True, {}])
async def test_unverified_plug_setting_stays_unknown(setting):
    data = await read({"CHARGING_SETTINGS": {"automaticPlugState": setting}})
    assert data["auto_unlock_when_charged"] is None


@pytest.mark.asyncio
async def test_invalid_details():
    data = await read({"CHARGING_SETTINGS": {"warningThreshold": True},
                       "CHARGING_SESSION_HISTORY": {"list": [{"averageChargingPowerkW": True}]},
                       "DEPARTURES": {"list": [{"id": 1, "triggerDateTime": "NOT_VALID"}]}})
    assert data["charging_warning_threshold"] is data["departure_options"] is None
    assert not data["recent_charging_sessions"]


@pytest.mark.asyncio
async def test_charging_settings_are_independent_of_live_state():
    data = await read({
        "CHARGING_SUMMARY": {"status": "CHARGING", "mode": "DIRECT", "type": "AC", "targetSoC": 100},
        "DIRECT_CHARGING": {"status": "HIDDEN"},
        "CHARGING_SETTINGS": {"automaticPlugState": "LOCK", "warningThreshold": 80},
    })
    threshold = entity(data, "charging_warning_threshold")
    assert threshold.native_value == 80
    assert threshold.native_unit_of_measurement == "%"
    assert data["target_soc"] == 100
    assert data["charge_mode"] == "DIRECT"
    assert "direct_charging_status" not in data
    assert not any(d.key == "direct_charging_status" for d in SENSOR_DESCRIPTIONS)
    assert data["is_charging"] is True
    assert data["auto_unlock_when_charged"] is False
    assert data["plug_lock_state"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("value", "expected"), [(-1, None), (100, 100), (101, None)])
async def test_warning_threshold_range(value, expected):
    data = await read({"CHARGING_SETTINGS": {"warningThreshold": value}})
    assert data["charging_warning_threshold"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "expected"), [
    ("SINGLE_DEPARTURE", "single_departure"),
    ("DIRECT", "direct"), ("PROFILE", "profile"), ("UNKNOWN", None), (None, None), ({}, None),
])
async def test_read_only_charge_mode(monkeypatch, mode, expected):
    from custom_components.vag_connect import sensor

    values = {"CHARGING_SUMMARY": {"mode": mode, "type": "AC"}}
    if mode == "SINGLE_DEPARTURE":
        values["CHARGING_SUMMARY"]["status"] = "CHARGING_COMPLETED"
    data = await read(values)
    assert (await read(values, False))["charge_mode"] is None
    assert data["charge_mode"] == (mode if expected else None)
    coord = MagicMock()
    coord.vehicles = coord.data = {"X": data}
    coord.entry.data = {"brand": "porsche"}
    coord.entry.options = {}
    coord.entry.runtime_data = coord
    coord.is_companion.return_value = False
    coord.command_method_available.return_value = False
    register = MagicMock()
    monkeypatch.setattr(sensor, "register_dynamic_spawner", register)
    await sensor.async_setup_entry(MagicMock(), coord.entry, MagicMock())
    build = register.call_args.args[3]

    def modes():
        return [s for s in build("X", data) if isinstance(s, sensor.VagCompanionChargeModeSensor)]

    if expected is None:
        assert not modes()
        return
    (entity_mode,) = modes()
    assert entity_mode.native_value == expected
    assert expected in entity_mode.options
    coord.command_method_available.return_value = True
    assert not modes()


def test_scout_charge_details_keeps_unknown_fields() -> None:
    stamp = "2026-03-01T10:00:00+01:00"
    payload = {"measurements": [
        {"key": "CHARGING_SESSION_HISTORY", "value": {"list": [{
            "id": "test", "averageChargingPowerkW": 7.5, "endChargingDateTimeWithOffset": stamp,
            "plugInDateTimeWithOffset": stamp, "plugOutDateTimeWithOffset": stamp,
        }, {"futureField": 1}]}},
        {"key": "CHARGING_SETTINGS", "value": {"automaticPlugState": "LOCK", "warningThreshold": 80}},
        {"key": "DIRECT_CHARGING", "value": {"status": "HIDDEN", "futureStatus": "test"}},
        {"key": "DEPARTURES", "value": {"list": [{
            "chargingOption": "OFF", "isClimatizationEnabled": False, "triggerDateTime": stamp[:-6],
        }]}},
    ]}
    findings = detect_unexpected("porsche", "overview", payload)
    assert {f.path: f.sample_masked for f in findings} == {
        "measurements.CHARGING_SESSION_HISTORY.list.futureField": "<int>",
        "measurements.DIRECT_CHARGING.futureStatus": "<str>",
    }


def _scheduled_climate():
    at = "2026-03-01T15:00:00+01:00"
    return {
        "DEPARTURES": {"list": [{
            "id": 2, "isEnabled": True, "isClimatizationEnabled": True,
            "triggerDateTimeWithOffset": at, "chargingOption": "OFF",
        }]},
        "CHARGING_SUMMARY": {"status": "CHARGING_COMPLETED", "climatization": {
            "temperature": 294.65, "targetDateTimeWithOffset": at,
        }},
        "HVAC_SUMMARY": {"status": "OFF", "targetDateTimeWithOffset": "2026-03-01T14:00:00Z"},
    }


@pytest.mark.asyncio
async def test_scheduled_climate_on_existing_timer_only():
    from datetime import datetime
    from custom_components.vag_connect.binary_sensor import BINARY_DESCRIPTIONS, VagConnectBinarySensor
    from custom_components.vag_connect.calendar import VagChargingScheduleCalendar

    values = _scheduled_climate()
    data = await read(values)
    assert entity(data, "target_temperature").native_value == 21.5
    assert data["climate_ready_at"] is data["charge_target_time"] is None
    assert data["climatisation_active"] is False
    coord = MagicMock()
    coord.vehicles = coord.data = {"X": data}
    coord.entry.data = {"brand": "porsche"}
    desc = next(d for d in BINARY_DESCRIPTIONS if d.key == "departure_timer_2_enabled")
    timer = VagConnectBinarySensor(coord, "X", desc)
    assert timer._platform_attributes() == {
        "climate_enabled": True, "charging_option": "OFF",
        "climate_target_at": "2026-03-01T15:00:00+01:00",
    }
    cal = VagChargingScheduleCalendar.__new__(VagChargingScheduleCalendar)
    cal._vin = "X"
    cal.coordinator = coord
    events = cal._events_between(datetime.fromisoformat("2026-03-01T13:00:00+00:00"), None)
    assert len(events) == 1
    assert events[0].summary == "Porsche planned departure"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["HVAC_SUMMARY", "CHARGING_SUMMARY"])
async def test_either_climate_timestamp_can_match(source):
    values = _scheduled_climate()
    del values[source]
    values["CLIMATIZER_STATE"] = {"targetTemperature": 293.15}
    data = await read(values)
    assert data["departure_options"]["2"]["climate_target_at"] == data["departure_timer_2_at"]
    assert data["target_temperature"] == 20.0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["disabled", "off", "ambiguous", "different_day", "missing"])
async def test_no_unmatched_departure_climate(case):
    values = _scheduled_climate()
    slots = values["DEPARTURES"]["list"]
    if case == "disabled":
        slots[0]["isEnabled"] = False
    elif case == "off":
        slots[0]["isClimatizationEnabled"] = False
    elif case == "ambiguous":
        slots.append(dict(slots[0], id=1))
    elif case == "different_day":
        slots[0]["triggerDateTimeWithOffset"] = "2026-03-02T15:00:00+01:00"
    else:
        slots.clear()
    data = await read(values)
    assert data["target_temperature"] is None
    assert all("climate_target_at" not in o for o in (data["departure_options"] or {}).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["2026-03-01T15:00:00", "2026-03-01T15:00:00Z", "bad", True])
async def test_reject_invalid_or_conflicting_climate_times(bad):
    values = _scheduled_climate()
    values["HVAC_SUMMARY"]["targetDateTimeWithOffset"] = bad
    data = await read(values)
    assert "climate_target_at" not in data["departure_options"]["2"]
    assert data["target_temperature"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [True, 21.5, 0, 400, float("nan"), "294.65"])
async def test_invalid_departure_temperature(bad):
    values = _scheduled_climate()
    values["CHARGING_SUMMARY"]["climatization"]["temperature"] = bad
    assert (await read(values))["target_temperature"] is None


@pytest.mark.asyncio
async def test_primary_temperature_wins_over_departure():
    values = _scheduled_climate()
    values["HVAC_SUMMARY"]["targetTemperature"] = 295.15
    assert (await read(values))["target_temperature"] == 22.0


def test_scout_departure_climate_only_recognises_known_fields():
    values = _scheduled_climate()
    values["CHARGING_SUMMARY"]["climatization"]["futureField"] = 1
    values["HVAC_SUMMARY"]["futureField"] = 2
    payload = {"measurements": [{"key": k, "value": v} for k, v in values.items()]}
    assert {f.path for f in detect_unexpected("porsche", "overview", payload)} == {
        "measurements.CHARGING_SUMMARY.climatization.futureField",
        "measurements.HVAC_SUMMARY.futureField",
    }
