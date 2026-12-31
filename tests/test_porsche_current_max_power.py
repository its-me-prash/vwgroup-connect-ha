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


async def test_independent_charging_maxima_across_updates():
    data = await read({"chargingPowerkW": 7.1, "currentMaxChargingPowerkW": 7.4, "maxChargingPowerkW": 11})
    sensors = await setup(data)
    power = sensors["charging_power_kw"]
    assert power.native_value == 7.1
    assert power.extra_state_attributes["current_max_charging_power_kw"] == 7.4
    assert "current_max_charging_power_kw" not in sensors
    assert data["max_charging_power_kw"] is None

    # A missing current maximum must not inherit the previous value or session maximum.
    data.update(await read({"chargingPowerkW": 7.1, "maxChargingPowerkW": 11}))
    assert "current_max_charging_power_kw" not in (power.extra_state_attributes or {})
    data.update(await read({"chargingPowerkW": 0, "currentMaxChargingPowerkW": 0}))
    assert power.extra_state_attributes["current_max_charging_power_kw"] == 0
    data["is_charging"] = False
    assert "current_max_charging_power_kw" not in (power.extra_state_attributes or {})


@pytest.mark.parametrize("bad", [None, False, -1, "11", float("inf"), float("nan"), {}, []])
async def test_invalid_current_maximum_preserves_other_power_readings(bad):
    data = await read({"chargingPowerkW": 6, "maxChargingPowerkW": 8, "currentMaxChargingPowerkW": bad})
    assert data["current_max_charging_power_kw"] is None
    assert data["charging_power_kw"] == 6


@pytest.mark.parametrize("options", [
    {"status": "NOT_PLUGGED"}, {"status": "PAUSED"}, {"status": None},
    {"disabled": "CHARGING_RATE"}, {"disabled": "CHARGING_SUMMARY"},
])
async def test_inactive_or_disabled_current_maximum(options):
    data = await read({"currentMaxChargingPowerkW": 10}, **options)
    assert data["current_max_charging_power_kw"] is None
