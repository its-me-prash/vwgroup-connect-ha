# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2284 (@EosReborn) — the "official_only" reading carried no channel name.

``SkodaClient.get_status`` returned the official reading untagged. The
coordinator then booked every field to its primary channel: ``eu_data_act`` on a
portal fallback, the brand slug otherwise. The connectivity sensor of the
official API showed idle (0 values) while the portal showed active, and the
official values were treated as portal values.

Pinned here: the reading leaves ``get_status`` tagged ``skoda_official``, keeps
that name through ``_merge_supplementary``, and is counted under the official
channel in the connectivity map. Without an official reading the portal read is
unchanged and is still labelled as the portal.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from custom_components.vag_connect.cariad.api.skoda import SkodaClient
from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.coordinator import VagConnectCoordinator


def _official(result: VehicleData | None) -> MagicMock:
    off = MagicMock()
    off.over_rate_limit_for = MagicMock(return_value=False)
    off.get_status = AsyncMock(return_value=result)
    return off


def _client(official_result: VehicleData | None, *, portal: bool) -> SkodaClient:
    c = SkodaClient.__new__(SkodaClient)
    c._official_mode = "official_only"
    c._official_5xx_streak = 0
    c._official_skip_until = 0.0
    c._supplementary_official = _official(official_result)
    c._eu_portal = None
    if portal:
        c._eu_portal = MagicMock()
        c._eu_portal.get_vehicle_data = AsyncMock(
            return_value=VehicleData(vin="VIN1", battery_soc=77)
        )
    return c


def _coordinator(client: object) -> VagConnectCoordinator:
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord._cariad_client = client
    coord.entry = SimpleNamespace(
        options={}, data={"brand": "skoda", "skoda_official_mode": "official_only"}
    )
    return coord


def _official_reading() -> VehicleData:
    return VehicleData(vin="VIN1", battery_soc=50, odometer_km=13781)


# (a) get_status tags the official reading ─────────────────────────────────────


def test_official_only_on_the_portal_fallback_tags_the_reading() -> None:
    c = _client(_official_reading(), portal=True)

    got = asyncio.run(c.get_status("VIN1"))

    assert got.battery_soc == 50
    assert got.source_channel == "skoda_official"
    assert got.field_sources["battery_soc"] == "skoda_official"
    assert got.field_sources["odometer_km"] == "skoda_official"
    assert set(got.field_sources.values()) == {"skoda_official"}
    c._eu_portal.get_vehicle_data.assert_not_awaited()
    assert got.no_data is False


# (b) the merge keeps it on a portal fallback ──────────────────────────────────


def test_the_merge_keeps_skoda_official_on_the_portal_fallback() -> None:
    c = _client(_official_reading(), portal=True)
    coord = _coordinator(c)
    assert coord._primary_channel_name() == "eu_data_act"

    served = asyncio.run(c.get_status("VIN1"))
    c.supplementary_readers = lambda vin: []  # type: ignore[method-assign]
    got = asyncio.run(coord._merge_supplementary("VIN1", served))

    assert got.source_channel == "skoda_official"
    assert set(got.field_sources.values()) == {"skoda_official"}
    assert "eu_data_act" not in got.field_sources.values()


# (c) and with the mysmob backend healthy ──────────────────────────────────────


def test_the_merge_keeps_skoda_official_when_mysmob_is_healthy() -> None:
    c = _client(_official_reading(), portal=False)
    coord = _coordinator(c)
    assert coord._primary_channel_name() == "skoda"

    served = asyncio.run(c.get_status("VIN1"))
    c.supplementary_readers = lambda vin: []  # type: ignore[method-assign]
    got = asyncio.run(coord._merge_supplementary("VIN1", served))

    assert got.source_channel == "skoda_official"
    assert set(got.field_sources.values()) == {"skoda_official"}
    assert "skoda" not in got.field_sources.values()


# (d) no official reading: the portal read is unchanged ────────────────────────


def test_without_an_official_reading_the_portal_is_read_and_labelled_as_portal() -> None:
    c = _client(None, portal=True)
    coord = _coordinator(c)

    got = asyncio.run(c.get_status("VIN1"))
    assert got.battery_soc == 77
    assert got.source_channel is None  # the client does not tag a portal read
    c._eu_portal.get_vehicle_data.assert_awaited_once_with("VIN1")

    c.supplementary_readers = lambda vin: []  # type: ignore[method-assign]
    merged = asyncio.run(coord._merge_supplementary("VIN1", got))
    assert merged.source_channel == "eu_data_act"
    assert set(merged.field_sources.values()) == {"eu_data_act"}


# (e) the connectivity map counts the official channel ─────────────────────────


def test_the_connectivity_map_counts_the_values_under_the_official_channel() -> None:
    c = _client(_official_reading(), portal=True)
    coord = _coordinator(c)
    coord._channel_last_active = {}

    served = asyncio.run(c.get_status("VIN1"))
    c.supplementary_readers = lambda vin: []  # type: ignore[method-assign]
    merged = asyncio.run(coord._merge_supplementary("VIN1", served))
    status = coord._compute_channel_status(
        "VIN1", {"field_sources": merged.field_sources}
    )

    assert status["skoda_official"]["active"] is True
    assert status["skoda_official"]["active_values"] > 0
    assert status["skoda_official"]["active_values"] == len(merged.field_sources)
    assert status["eu_data_act"]["active"] is False
    assert status["eu_data_act"]["active_values"] == 0
