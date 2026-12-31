# SPDX-License-Identifier: AGPL-3.0-or-later
"""My Porsche battery temperature and the two reported endpoints."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.cariad.api.porsche import PorscheClient
from custom_components.vag_connect.sensor import VagConnectSensor, async_setup_entry

pytestmark = pytest.mark.asyncio


async def read(condition, enabled=True):
    client = PorscheClient.__new__(PorscheClient)
    client._get = AsyncMock(return_value={
        "modelType": {"engine": "BEV"},
        "measurements": [{
            "key": "BATTERY_CONDITION", "value": condition, "status": {"isEnabled": enabled},
        }],
    })
    data = (await client.get_status("X")).to_dict()
    client._get.assert_awaited_once()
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
    return data, {e.entity_description.key: e for e in added if isinstance(e, VagConnectSensor)}


async def test_existing_sensor_keeps_cell_extrema_separate():
    data, sensors = await read({
        "batteryTemperatureK": 292.45, "minBatteryTemperatureK": 258.15, "maxBatteryTemperatureK": 338.15,
    })
    sensor = sensors["battery_temp_c"]
    assert sensor.native_value == 19.3
    assert sensor.entity_description.native_unit_of_measurement == "°C"
    assert not sensor.entity_description.entity_registry_enabled_default
    assert sensor._key_platform_attributes() == {
        "reported_min_temperature_c": -15.0, "reported_max_temperature_c": 65.0,
    }
    for key in ("battery_temp", "battery_temp_max", "hv_battery_min_temperature_c", "hv_battery_max_temperature_c"):
        assert data[key] is None
        assert key not in sensors
    assert not any(key.startswith("battery_reported_") for key in sensors)
    data["battery_temp_c"] = None
    assert sensor._key_platform_attributes() is None


@pytest.mark.parametrize("bad", [None, True, 0, -1, 999, float("nan"), float("inf"), "cold", {}, []])
async def test_independent_endpoints_and_zero(bad):
    _, sensors = await read({"batteryTemperatureK": 273.15, "minBatteryTemperatureK": bad,
                             "maxBatteryTemperatureK": 320.15})
    sensor = sensors["battery_temp_c"]
    assert sensor.native_value == 0
    assert sensor._key_platform_attributes() == {"reported_max_temperature_c": 47.0}
    data, sensors = await read({"batteryTemperatureK": bad, "minBatteryTemperatureK": 255.15})
    assert data["battery_temp_c"] is data["battery_reported_min_temperature_c"] is None
    assert "battery_temp_c" not in sensors


async def test_partial_and_disabled_measurements():
    values = {"batteryTemperatureK": 275.15, "minBatteryTemperatureK": 273.15}
    _, sensors = await read(values)
    assert sensors["battery_temp_c"]._key_platform_attributes() == {"reported_min_temperature_c": 0.0}
    _, sensors = await read({"batteryTemperatureK": 269.15})
    assert sensors["battery_temp_c"].native_value == -4
    assert sensors["battery_temp_c"]._key_platform_attributes() is None
    data, sensors = await read(values, enabled=False)
    assert data["battery_temp_c"] is None
    assert "battery_temp_c" not in sensors
