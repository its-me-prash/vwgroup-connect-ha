# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#1805: consumption and energy for every trip of the app's trip list.

Since 5.9.0 ``recent_trips`` holds up to five trips from the app's short-term
list, but each entry carried only time, distance, duration and speed. The last
trip also had its averages and energy, read by ``_trip_consumption``. The list
entries now go through the same function, so the same field names, units and
scaling apply. A key appears in an entry only when the entry carries the
value. Everything here is synthetic; nothing was tried on a car.
"""
from __future__ import annotations

from typing import Any

import pytest

from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.cariad.models import VehicleData

_AVG_KEYS = (
    "avg_fuel_l_100km", "avg_electric_kwh_100km", "total_fuel_l", "total_electric_kwh",
)


def _trip(n: int, **extra: Any) -> dict[str, Any]:
    return {
        "tripEndTimestamp": f"2026-01-{n:02d}T10:00:00Z", "mileage_km": 10.0 * n,
        "travelTime": 10 + n, "averageSpeed_kmph": 30 + n, **extra,
    }


def _parse(trips: list[dict[str, Any]], *, final: bool = True) -> VehicleData:
    c = VWEUClient.__new__(VWEUClient)
    d = VehicleData(vin="V")
    env = VWEUClient._trip_envelope({"data": trips})
    if not final:
        env.pop("units")
    c._parse_trip_statistics(d, env, {})
    return d


def test_every_entry_carries_its_own_electric_average_and_energy() -> None:
    d = _parse([
        _trip(5, averageElectricConsumption=21.8, totalElectricConsumption=16.35),
        _trip(4, averageElectricConsumption=21.5, totalElectricConsumption=10.1),
        _trip(3, averageElectricConsumption=19.0, totalElectricConsumption=5.7),
    ])
    rows = d.recent_trips
    assert [r["avg_electric_kwh_100km"] for r in rows] == [
        pytest.approx(21.8), pytest.approx(21.5), pytest.approx(19.0),
    ]
    assert [r["total_electric_kwh"] for r in rows] == [
        pytest.approx(16.35), pytest.approx(10.1), pytest.approx(5.7),
    ]
    # the last trip's own fields are the first entry's numbers, unchanged
    assert d.last_trip_avg_electric_consumption_kwh_100km == pytest.approx(21.8)
    assert d.last_trip_total_electric_consumption_kwh == pytest.approx(16.35)


def test_a_total_that_the_entry_lacks_is_derived_like_the_last_trip_does() -> None:
    d = _parse([_trip(5, averageElectricConsumption=20.0), _trip(4)])
    assert d.recent_trips[0]["total_electric_kwh"] == pytest.approx(10.0)  # 20 * 50 / 100
    assert d.last_trip_total_electric_consumption_kwh == pytest.approx(10.0)
    assert not any(k in d.recent_trips[1] for k in _AVG_KEYS)


def test_fuel_entries_are_not_divided_on_the_app_route() -> None:
    d = _parse([_trip(10, averageFuelConsumption=6.8), _trip(5, averageFuelConsumption=7.4)])
    assert d.recent_trips[0]["avg_fuel_l_100km"] == pytest.approx(6.8)
    assert d.recent_trips[1]["avg_fuel_l_100km"] == pytest.approx(7.4)
    assert d.recent_trips[1]["total_fuel_l"] == pytest.approx(3.7)  # 7.4 * 50 / 100
    assert d.last_trip_avg_fuel_consumption_l_100km == pytest.approx(6.8)


def test_the_older_address_still_divides_by_ten_per_entry() -> None:
    d = _parse(
        [_trip(5, averageElectricEngineConsumption=218), _trip(4, averageFuelConsumption=68)],
        final=False,
    )
    assert d.recent_trips[0]["avg_electric_kwh_100km"] == pytest.approx(21.8)
    assert d.recent_trips[1]["avg_fuel_l_100km"] == pytest.approx(6.8)
    assert d.last_trip_avg_electric_consumption_kwh_100km == pytest.approx(21.8)


def test_a_declared_foreign_unit_gives_no_key_for_that_entry() -> None:
    d = _parse([
        _trip(5, averageElectricConsumption=21.8),
        _trip(4, averageElectricConsumption=35.0, averageElectricConsumptionUnit="mpg"),
    ])
    assert d.recent_trips[0]["avg_electric_kwh_100km"] == pytest.approx(21.8)
    assert "avg_electric_kwh_100km" not in d.recent_trips[1]


def test_entries_without_consumption_get_no_such_keys_and_no_zeros() -> None:
    d = _parse([_trip(5), _trip(4), _trip(3)])
    for row in d.recent_trips:
        assert set(row) == {"timestamp", "distance_km", "duration_min", "avg_speed_kmh"}
    assert d.last_trip_avg_electric_consumption_kwh_100km is None
    assert d.last_trip_total_electric_consumption_kwh is None


def test_a_real_zero_is_kept_and_a_non_number_is_dropped() -> None:
    d = _parse([
        _trip(5, averageElectricConsumption=0.0),
        _trip(4, averageElectricConsumption="21.8"),
    ])
    assert d.recent_trips[0]["avg_electric_kwh_100km"] == 0.0
    assert "avg_electric_kwh_100km" not in d.recent_trips[1]


def test_a_mixed_list_fills_only_the_entries_that_carry_values() -> None:
    d = _parse([
        _trip(5, averageElectricConsumption=21.8),
        _trip(4),
        _trip(3, averageElectricConsumption=18.2, totalElectricConsumption=5.5),
    ])
    r0, r1, r2 = d.recent_trips
    assert r0["avg_electric_kwh_100km"] == pytest.approx(21.8)
    assert not any(k in r1 for k in _AVG_KEYS)
    assert r2["avg_electric_kwh_100km"] == pytest.approx(18.2)
    assert r2["total_electric_kwh"] == pytest.approx(5.5)


def test_the_cap_of_five_and_the_order_are_unchanged() -> None:
    d = _parse([_trip(n, averageElectricConsumption=float(n)) for n in range(1, 9)])
    assert [r["timestamp"][8:10] for r in d.recent_trips] == ["08", "07", "06", "05", "04"]
    assert [r["avg_electric_kwh_100km"] for r in d.recent_trips] == [8.0, 7.0, 6.0, 5.0, 4.0]
    assert d.last_trip_timestamp == "2026-01-08T10:00:00Z"


def test_the_last_trip_values_do_not_depend_on_the_older_entries() -> None:
    newest = _trip(9, averageElectricConsumption=22.0, totalElectricConsumption=19.8)
    alone = _parse([newest])
    listed = _parse([newest, _trip(8, averageElectricConsumption=99.0)])
    for name in (
        "last_trip_avg_electric_consumption_kwh_100km",
        "last_trip_total_electric_consumption_kwh",
        "last_trip_distance_km",
        "last_trip_duration_min",
    ):
        assert getattr(alone, name) == getattr(listed, name)


@pytest.mark.parametrize("key", [
    "totalFuelConsumption_l", "totalFuelConsumption_L",
    "totalFuelConsumption", "fuelConsumption_l",
])
def test_every_direct_fuel_total_name_reaches_a_list_entry(key: str) -> None:
    # no average on the entry, so the value can only come from the direct total
    d = _parse([_trip(5), _trip(4, **{key: 3.3})])
    assert d.recent_trips[1]["total_fuel_l"] == pytest.approx(3.3)
    assert "avg_fuel_l_100km" not in d.recent_trips[1]


@pytest.mark.parametrize("key", [
    "totalElectricConsumption_kwh", "totalElectricEngineConsumption_kwh",
    "totalElectricConsumption",
])
def test_every_direct_electric_total_name_reaches_a_list_entry(key: str) -> None:
    d = _parse([_trip(5), _trip(4, **{key: 7.7})])
    assert d.recent_trips[1]["total_electric_kwh"] == pytest.approx(7.7)
    assert "avg_electric_kwh_100km" not in d.recent_trips[1]


def test_a_list_entry_reads_a_trip_exactly_like_the_last_trip() -> None:
    # same trip once as the newest (last trip) and once further down the list:
    # whatever the shared reader makes of it, including a direct total of 0,
    # both places must agree
    t = dict(averageElectricConsumption=20.0, totalElectricConsumption=0,
             averageElectricEngineConsumption=19.0)
    first = _parse([_trip(5, **t)])
    later = _parse([_trip(6), _trip(5, **t)])
    row = later.recent_trips[1]
    assert row.get("avg_electric_kwh_100km") == first.last_trip_avg_electric_consumption_kwh_100km
    assert row.get("total_electric_kwh") == first.last_trip_total_electric_consumption_kwh
