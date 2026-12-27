# SPDX-License-Identifier: AGPL-3.0-or-later
"""My Porsche overview → Vehicle Data Scout → local repair preview."""
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote

import pytest

from custom_components.vag_connect.cariad._reporter_pipeline import ensure_unexpected_keys_issue
from custom_components.vag_connect.cariad._unexpected_keys import detect_unexpected
from custom_components.vag_connect.cariad.api.porsche import PorscheClient
from custom_components.vag_connect.coordinator import VagConnectCoordinator
from custom_components.vag_connect.sensor import ReporterSensor, SENSOR_DESCRIPTIONS


def _scan(*items: object) -> dict[str, str]:
    return {
        f.path: f.sample_masked
        for f in detect_unexpected("porsche", "overview", {"measurements": list(items)})
    }


def test_known_fields_and_unavailable_measurements_stay_quiet() -> None:
    assert not _scan(
        {"key": "CHARGING_SUMMARY", "value": {"status": "CHARGING", "targetSoC": 80}},
        {"key": "CHARGING_RATE", "value": {"chargingPowerkW": 7, "chargingPower": 0}},
        {"key": "BATTERY_LEVEL", "value": {"percent": 72, "lastModified": "date"}},
        {"key": "TIRE_PRESSURE_FRONT_LEFT", "value": {"actualPressureBar": 2.5}},
        {"key": "OPEN_STATE_WINDOW_REAR_RIGHT", "value": {"isOpen": False}},
        {"key": "HVAC_SUMMARY", "value": {"status": "OFF", "targetTemperature": 290}},
        {"key": "CHARGING_SESSION_HISTORY", "value": {"list": [{"startSoC": 20}]}},
        {"key": "BATTERY_CONDITION", "status": {"isEnabled": False}, "value": {"stale": 42}},
    )


@pytest.mark.parametrize("bad", [None, 42, [], {}, "oops", False])
def test_bad_entry_does_not_hide_the_next_measurement(bad: object) -> None:
    valid = {"key": "BATTERY_CONDITION", "value": {"batteryTemperatureK": 290.5}}
    assert _scan(bad, {"key": bad, "value": {"newField": True}},
                 {"key": "E_RANGE", "value": bad}, valid) == {
        "measurements.BATTERY_CONDITION.batteryTemperatureK": "<float>",
    }


def test_only_schema_names_and_types_leave_the_measurement() -> None:
    assert _scan(
        {"key": "GPS_LOCATION", "value": {"location": {"lat": 1}}},
        {"key": "DESTINATIONS", "value": {"destinationEntries": [{"name": "private"}]}},
        {"key": "MDK_PAIRING_PASSWORD", "value": {"password": "private"}},
        {"key": "USER@example.org", "value": {"bad": 1}},
        {"key": "NEW_MEASUREMENT", "value": {
            "private@example.org": 1, "key.1": True, "field123456789": True,
            "token": "private", "nested": {"unmapped": 23}, "items": ["private"],
            "missing": None, "enabled": False, "counter": 0,
        }},
    ) == {
        "measurements.NEW_MEASUREMENT.nested.unmapped": "<int>",
        "measurements.NEW_MEASUREMENT.items": "<list>",
        "measurements.NEW_MEASUREMENT.enabled": "<bool>",
        "measurements.NEW_MEASUREMENT.counter": "<int>",
    }


@pytest.mark.asyncio
async def test_repeated_polls_feed_sensor_and_prefilled_repair_once() -> None:
    coord = MagicMock()
    coord.entry.data = {"brand": "porsche"}
    coord.unexpected_findings = {}
    coord.vehicles = coord.data = {"X": {"vin": "X"}}
    item = {"key": "CHARGING_RATE", "value": {"chargingPower": 7, "maxChargingPowerkW": 11.55}}
    overview = {"vin": "X", "commands": {"private": 1}, "measurements": [item, item]}
    client = PorscheClient.__new__(PorscheClient)
    client._get = AsyncMock(return_value=overview)
    coord._cariad_client = client
    for _ in range(2):
        await client.get_status("X")
        VagConnectCoordinator._scan_for_unexpected_keys(coord, "X")
    desc = next(d for d in SENSOR_DESCRIPTIONS if d.key == "api_observer_findings")
    sensor = ReporterSensor(coord, "X", desc)
    assert sensor.native_value == 1
    path = "measurements.CHARGING_RATE.maxChargingPowerkW"
    assert sensor._platform_attributes()["paths"] == [path]
    with patch("custom_components.vag_connect.cariad._reporter_pipeline.ir.async_create_issue") as create:
        ensure_unexpected_keys_issue(
            hass=MagicMock(), entry_id="test", brand="porsche",
            findings=coord.unexpected_findings["X"].values(),
        )
    url = unquote(create.call_args.kwargs["learn_more_url"])
    assert path in url and "<float>" in url
    assert "private" not in url and "11.55" not in url


def test_nested_records_are_deduplicated_and_keep_unusual_schema_names() -> None:
    items = {"key": "CHARGING_2", "value": {
        "plug-1": {"AC_current": 3, "newSettingV2": True},
        "history": [{"amount": 100}, {"amount": 200, "extraField": "redacted"}],
        "GPS_LOCATION": {"details": "private"},
        "nested": {"id_0123456789abcdef": "private", "mail@example.org": "private"},
        "deep": {"a": {"b": {"c": {"d": {"e": {"f": 42}}}}}},
    }}
    assert _scan(items) == {
        "measurements.CHARGING_2.plug-1.AC_current": "<int>",
        "measurements.CHARGING_2.plug-1.newSettingV2": "<bool>",
        "measurements.CHARGING_2.history.amount": "<int>",
        "measurements.CHARGING_2.history.extraField": "<str>",
    }


@pytest.mark.parametrize("overview", [{}, {"commands": {"private": 1}}, {"measurements": "private"}])
def test_overview_never_falls_back_to_raw_samples(overview: dict) -> None:
    assert not list(detect_unexpected("porsche", "overview", overview))


def test_known_forecast_and_departure_fields_allow_nested_discovery() -> None:
    assert _scan(
        {"key": "CHARGING_SUMMARY", "value": {
            "showTimestamp": True, "targetDateTimeWithOffset": "2027-01-03T08:30:00+01:00",
            "reason": {"warning": "low", "newReason": True},
        }},
        {"key": "DEPARTURES", "value": {"list": [{
            "id": 1, "isEnabled": True, "triggerDateTimeWithOffset": "2027-01-03T09:30:00+01:00",
            "chargingOption": {"newOption": False},
        }]}},
    ) == {
        "measurements.CHARGING_SUMMARY.reason.newReason": "<bool>",
        "measurements.DEPARTURES.list.chargingOption.newOption": "<bool>",
    }
