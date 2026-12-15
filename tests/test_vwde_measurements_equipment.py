# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""vw.de: equipment list attributes + dedicated VCF measurements read.

Verified against the live vw.de response shape (ID.3, WCAR):

* ``details/de-DE`` carries the full ``specifications`` equipment list that
  used to be reduced to a count and discarded.
* ``vehicles/{vin}/measurements?gdc=…&resourceHost=myvw-vcf-prod&id=range,
  fuelLevel,odometer`` answers 200 and is fresher than ``charging/status`` and
  the EU-DA batch. The ``selectivestatus?jobs=measurements`` form the old probe
  used is 404.
"""
from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from custom_components.vag_connect.cariad import _authproxy as ap
from custom_components.vag_connect.cariad.auth._website_authproxy import (
    WebsiteAuthProxyConnector,
    _stamp_captured,
    map_measurements_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData

# Synthetic test VIN — never a real car.
VIN = "WVWZZZTESTVHN0001"


# ── equipment list ───────────────────────────────────────────────────────────

def test_parse_vehicle_details_keeps_the_equipment_list() -> None:
    info = ap.parse_vehicle_details(
        {
            "modelName": "Test Car",
            "modelYear": "2020",
            "specifications": [
                {"codeText": "Test-Paket 1", "origin": "P"},
                {"codeText": "Test-Paket 2", "origin": "L"},
                {"codeText": None, "origin": "X"},  # malformed item is skipped
            ],
        }
    )
    assert info.spec_count == 3
    assert info.equipment == [
        {"name": "Test-Paket 1", "origin": "P"},
        {"name": "Test-Paket 2", "origin": "L"},
    ]


# ── measurements URL / parser ────────────────────────────────────────────────

def test_vcf_measurements_url_recipe() -> None:
    url = ap.build_vcf_measurements_url(VIN)
    assert "/vwag-weconnect/proxy/vehicles/%s/measurements" % VIN in url
    assert url.count("?") == 1
    assert "gdc=myvw-wcar-prod" in url
    assert "resourceHost=myvw-vcf-prod" in url
    assert "id=range,fuelLevel,odometer" in url


def test_vcf_measurements_url_custom_ids_and_gdc() -> None:
    url = ap.build_vcf_measurements_url(VIN, "range", gdc="myvw-mbb-prod")
    assert "gdc=myvw-mbb-prod" in url
    assert "id=range" in url
    assert "fuelLevel" not in url


async def test_get_measurements_passes_gdc_as_gdc_not_as_ids() -> None:
    """Regression: the gdc is a keyword, not the second positional (``ids``).

    ``build_vcf_measurements_url(vin, ids, gdc)`` takes ``ids`` second. Passing
    ``self._gdc(vin)`` positionally sent ``?id=myvw-wcar-prod``, which the BFF
    answered with ``403 / 4004 missingUserConsent``.
    """
    from urllib.parse import parse_qs, urlparse

    conn = WebsiteAuthProxyConnector(None, "u@x.z", "pw")  # type: ignore[arg-type]
    conn._ensure_backend = AsyncMock()  # type: ignore[method-assign]
    conn._gdc = lambda vin: "myvw-wcar-prod"  # type: ignore[method-assign]
    seen: dict[str, str] = {}

    async def fake_get_json(url: str, **kwargs: object) -> dict[str, object]:
        seen["url"] = url
        conn.probe_outcomes["vwde_measurements"] = "200"
        return {"data": []}

    conn._get_json = fake_get_json  # type: ignore[method-assign]

    await conn.get_measurements(VIN)

    query = parse_qs(urlparse(seen["url"]).query)
    assert query["id"] == ["range,fuelLevel,odometer"]
    assert query["gdc"] == ["myvw-wcar-prod"]


def test_measurements_due_first_poll_then_20_minutes() -> None:
    """First poll always; then at most once per _MEASUREMENTS_MIN_INTERVAL_S."""
    conn = WebsiteAuthProxyConnector(None, "u@x.z", "pw")  # type: ignore[arg-type]
    assert conn._measurements_due() is True

    conn._measurements_last_attempt = time.monotonic()
    assert conn._measurements_due() is False

    conn._measurements_last_attempt = (
        time.monotonic() - conn._MEASUREMENTS_MIN_INTERVAL_S - 1
    )
    assert conn._measurements_due() is True


async def test_get_measurements_backoff_skip_does_not_count_as_attempt() -> None:
    """A skip due to the refusal backoff must not reset the cadence clock."""
    conn = WebsiteAuthProxyConnector(None, "u@x.z", "pw")  # type: ignore[arg-type]
    conn._ensure_backend = AsyncMock()  # type: ignore[method-assign]
    calls = 0

    async def fake_get_json(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1

    conn._get_json = fake_get_json  # type: ignore[method-assign]
    conn._measurements_refused_until = time.monotonic() + 60
    conn._measurements_last_attempt = 123.0

    assert await conn.get_measurements(VIN) is None
    assert calls == 0
    assert conn._measurements_last_attempt == 123.0


async def test_get_measurements_records_the_attempt() -> None:
    conn = WebsiteAuthProxyConnector(None, "u@x.z", "pw")  # type: ignore[arg-type]
    conn._ensure_backend = AsyncMock()  # type: ignore[method-assign]

    async def fake_get_json(*args: object, **kwargs: object) -> dict[str, object]:
        conn.probe_outcomes["vwde_measurements"] = "200 ids=range"
        return {"data": [{"id": "range", "properties": []}]}

    conn._get_json = fake_get_json  # type: ignore[method-assign]

    assert await conn.get_measurements(VIN) is not None
    assert conn._measurements_last_attempt > 0.0


_MEASUREMENTS = {
    "data": [
        {
            "id": "fuelLevel",
            "carCapturedTimestamp": "2026-01-02T03:04:05Z",
            "properties": [
                {"name": "currentSOC_pct", "value": "42"},
                {"name": "primaryEngineType", "value": "electric"},
            ],
        },
        {
            "id": "range",
            "carCapturedTimestamp": "2026-01-02T03:04:05Z",
            "properties": [
                {"name": "electricRange_km", "value": "123"},
                {"name": "primaryEngineType", "value": "electric"},
            ],
        },
        {
            "id": "odometer",
            "carCapturedTimestamp": "2026-01-02T03:04:05Z",
            "properties": [{"name": "odometer_km", "value": "12345"}],
        },
    ]
}


def test_parse_vcf_measurements_shape() -> None:
    parsed = ap.parse_vcf_measurements(_MEASUREMENTS)
    assert parsed["range"]["props"]["electricRange_km"] == "123"
    assert parsed["fuelLevel"]["props"]["currentSOC_pct"] == "42"
    assert parsed["odometer"]["props"]["odometer_km"] == "12345"
    assert parsed["range"]["ts"] == "2026-01-02T03:04:05Z"


def test_parse_vcf_measurements_is_defensive() -> None:
    assert ap.parse_vcf_measurements({"data": "nope"}) == {}
    assert ap.parse_vcf_measurements(None) == {}
    assert ap.parse_vcf_measurements({"data": [None, {"id": ""}]}) == {}


# ── mapper freshness ─────────────────────────────────────────────────────────

def _connector_payload() -> dict:
    return _MEASUREMENTS


def test_measurements_override_older_charging_and_maintenance_values() -> None:
    d = VehicleData(vin=VIN)
    d.battery_soc = 50
    d.electric_range_km = 100
    d.range_km = 100
    d.odometer_km = 12300
    _stamp_captured(d, "2026-01-02T03:00:00Z", "battery_soc")
    _stamp_captured(d, "2026-01-02T03:00:00Z", "electric_range_km")
    _stamp_captured(d, "2026-01-02T03:00:00Z", "range_km")
    _stamp_captured(d, "2026-01-02T03:01:00Z", "odometer_km")

    map_measurements_to_vehicle_data(_connector_payload(), d)

    assert d.battery_soc == 42
    assert d.electric_range_km == 123
    assert d.range_km == 123
    assert d.odometer_km == 12345
    assert d.field_captured_ts["battery_soc"].startswith("2026-01-02T03:04:05")


def test_measurements_never_replace_a_newer_value() -> None:
    d = VehicleData(vin=VIN)
    d.battery_soc = 44
    d.odometer_km = 12400
    _stamp_captured(d, "2026-01-02T04:00:00Z", "battery_soc")
    _stamp_captured(d, "2026-01-02T04:00:00Z", "odometer_km")

    map_measurements_to_vehicle_data(_connector_payload(), d)

    assert d.battery_soc == 44
    assert d.odometer_km == 12400


def test_measurements_fill_empty_fields() -> None:
    d = VehicleData(vin=VIN)
    map_measurements_to_vehicle_data(_connector_payload(), d)
    assert d.battery_soc == 42
    assert d.electric_range_km == 123
    assert d.odometer_km == 12345
    assert d.is_electric is True
    assert d.has_battery is True


@pytest.mark.asyncio
async def test_measurements_backs_off_after_a_refusal() -> None:
    """A 4004/403/404 must not become one failing GET on every poll."""
    conn = WebsiteAuthProxyConnector(None, "u@x.z", "pw")  # type: ignore[arg-type]
    conn._ensure_backend = AsyncMock()  # type: ignore[method-assign]
    calls = 0

    async def fake_get_json(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1
        conn.probe_outcomes["vwde_measurements"] = (
            "403 (BFF 4004 missingUserConsent)"
        )
        return None

    conn._get_json = fake_get_json  # type: ignore[method-assign]

    assert await conn.get_measurements(VIN) is None
    assert calls == 1
    assert conn._measurements_refused_until > 0

    # Inside the backoff window the refused session is not polled again.
    assert await conn.get_measurements(VIN) is None
    assert calls == 1

    # Once the window has passed the read is retried — a later re-login gets a
    # fresh attempt instead of a permanent latch.
    conn._measurements_refused_until = 0.0
    assert await conn.get_measurements(VIN) is None
    assert calls == 2


# ── historical export dialect ────────────────────────────────────────────────

def test_historical_locked_safe_counts_as_locked() -> None:
    """The one-time export says LOCKED_SAFE, not LOCKED; both mean locked."""
    from custom_components.vag_connect.cariad.auth import _eu_data_act as euda

    fields: dict[str, str] = {}
    for part in ("front_left", "front_right", "rear_left", "rear_right"):
        fields[f"door_info.{part}.door_status.value"] = "CLOSED"
        fields[f"door_info.{part}.door_lock_status.value"] = "LOCKED_SAFE"

    d = euda.map_dataset_to_vehicle_data(fields, VehicleData(vin=VIN))

    assert d.doors_locked is True
    assert d.doors_open is False
