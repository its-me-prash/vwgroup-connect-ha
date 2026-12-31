# SPDX-License-Identifier: AGPL-3.0-or-later
"""My Porsche active charging measurements, with synthetic payloads."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.cariad.api.porsche import PorscheClient
from custom_components.vag_connect.sensor import VagConnectSensor, async_setup_entry

pytestmark = pytest.mark.asyncio


async def read(rate, status="CHARGING", kind="AC", disabled=None):
    client = PorscheClient.__new__(PorscheClient)
    values = {
        "CHARGING_SUMMARY": {"status": status, "type": kind, "mode": "DIRECT"},
        "CHARGING_RATE": rate,
    }
    client._get = AsyncMock(return_value={
        "modelType": {"engine": "BEV"},
        "measurements": [
            {"key": k, "value": v, "status": {"isEnabled": k != disabled}}
            for k, v in values.items()
        ],
    })
    data = (await client.get_status("X")).to_dict()
    client._get.assert_awaited_once()
    return data


async def setup(data):
    coord = MagicMock()
    coord.vehicles = coord.data = {"X": data}
    coord.is_companion.return_value = False
    coord.read_capability_hidden.return_value = False
    entry = coord.entry
    entry.runtime_data = coord
    entry.options = {"read_only": True}
    entry.data = {"brand": "porsche"}
    added = []
    await async_setup_entry(MagicMock(), entry, added.extend)
    return {s.entity_description.key: s for s in added if isinstance(s, VagConnectSensor)}


async def test_live_charging_sensors_and_stop():
    data = await read({"chargingPowerkW": 7.1, "chargingPower": 0, "maxChargingPowerkW": 7.4,
                       "chargingRatekmPerMin": 0.74, "chargingRate": 999})
    sensors = await setup(data)
    assert sensors["charging_type"].native_value == "AC"
    assert sensors["charging_rate_kmh"].native_value == 44.4
    power = sensors["charging_power_kw"]
    assert power.native_value == 7.1
    assert power.extra_state_attributes["session_max_charging_power_kw"] == 7.4
    assert data["max_charging_power_kw"] is None
    assert "session_max_charging_power_kw" not in sensors
    # Even if the coordinator retains a previous reading, hide it when idle.
    data["is_charging"] = False
    assert power.native_value == sensors["charging_rate_kmh"].native_value == 0
    assert "session_max_charging_power_kw" not in (power.extra_state_attributes or {})


async def test_completed_charge_at_startup():
    data = await read({}, status="CHARGING_COMPLETED")
    assert data["charging_power_kw"] is data["charging_rate_kmh"] is None
    sensors = await setup(data)
    for key in ("charging_power_kw", "charging_rate_kmh"):
        assert sensors[key].native_value == 0
    data.update(await read({"chargingPowerkW": 7.1, "chargingRatekmPerMin": 0.74}))
    assert sensors["charging_power_kw"].native_value == 7.1
    assert sensors["charging_rate_kmh"].native_value == 44.4


@pytest.mark.parametrize("status", ["NOT_PLUGGED", "PAUSED", "CHARGING", "UNKNOWN", None])
async def test_no_idle_sensors_without_completed_charge(status):
    sensors = await setup(await read({}, status=status))
    assert "charging_power_kw" not in sensors
    assert "charging_rate_kmh" not in sensors


async def test_dc_and_zero_rate():
    data = await read({"chargingPower": 50, "chargingRatekmPerMin": 0, "chargingRate": 8,
                       "maxChargingPowerkW": 100}, status="CHARGING_DC", kind="dc")
    assert data["charging_type"] == "DC"
    assert data["charging_rate_kmh"] == 0
    assert data["charging_power_kw"] == 50
    assert data["session_max_charging_power_kw"] == 100


@pytest.mark.parametrize("bad", [None, True, -1, "1.5", float("nan"), float("inf"), {}, []])
async def test_bad_values_and_no_unit_guess(bad):
    data = await read({"chargingRatekmPerMin": bad, "chargingRate": 0.5,
                       "maxChargingPowerkW": bad}, kind=bad)
    assert data["charging_type"] is None
    assert data["charging_rate_kmh"] is None
    assert data["session_max_charging_power_kw"] is None


@pytest.mark.parametrize("status", ["NOT_PLUGGED", "PAUSED", None])
async def test_stale_values(status):
    data = await read({"chargingRatekmPerMin": 2, "maxChargingPowerkW": 100}, status=status)
    assert data["charging_type"] is data["charging_rate_kmh"] is data["session_max_charging_power_kw"] is None


async def test_disabled_and_legacy_measurements():
    rate = {"chargingRatekmPerMin": 2, "maxChargingPowerkW": 100}
    for key in ("CHARGING_RATE", "CHARGING_SUMMARY"):
        data = await read(rate, disabled=key)
        assert data["charging_rate_kmh"] is data["session_max_charging_power_kw"] is None
        assert data["charging_type"] == ("AC" if key == "CHARGING_RATE" else None)
    data = await read({"chargingRate": 1.2, "chargingPower": 4.1}, kind="UNKNOWN")
    assert data["charging_rate_kmh"] is data["charging_type"] is None
    assert data["charging_power_kw"] == 4.1


@pytest.mark.parametrize(("kind", "expected"), [
    ("AC", "AC"), ("dc", "DC"), ("UNKNOWN", None), (None, None), ({}, None),
])
async def test_completed_charge_type(kind, expected):
    data = await read({"chargingRatekmPerMin": 1, "maxChargingPowerkW": 11},
                      status="CHARGING_COMPLETED", kind=kind)
    assert data["charging_type"] == expected
    assert data["charging_rate_kmh"] is data["session_max_charging_power_kw"] is None
    sensors = await setup(data)
    if expected is None:
        assert "charging_type" not in sensors
    else:
        assert sensors["charging_type"].native_value == expected
        data.update(await read({}, status="NOT_PLUGGED", kind=kind))
        assert sensors["charging_type"].native_value is None
