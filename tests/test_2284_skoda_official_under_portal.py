# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2284 (@EosReborn) — the Škoda official API stayed unused under a portal fallback.

The mysmob token exchange answered 403, the entry fell back to the EU Data Act
portal, and the portal had no data request, so every poll brought no data. The
official API key stored in the entry still worked, but nothing read it:

1. ``official_only`` was checked AFTER the portal branch of ``get_status``, so
   the portal fallback bypassed the mode.
2. The official failover ran only when the primary read raised. A poll with no
   data is not an error, so the car stayed frozen for days.

Pinned here: the routing order in ``get_status``, the shared failover helper,
the manual refresh end to end, the poll loop's no-data branch (structurally,
the loop does not return), and no second official request in one poll.
"""
from __future__ import annotations

import asyncio
import pathlib
import threading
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


def _portal_client(mode: str, official_result: VehicleData | None) -> SkodaClient:
    c = SkodaClient.__new__(SkodaClient)
    c._official_mode = mode
    c._official_5xx_streak = 0
    c._official_skip_until = 0.0
    c._supplementary_official = _official(official_result)
    c._eu_portal = MagicMock()
    c._eu_portal.get_vehicle_data = AsyncMock(
        return_value=VehicleData(vin="VIN1", no_data=True)
    )
    return c


# ── get_status routing ───────────────────────────────────────────────────────


def test_official_only_is_read_before_the_portal_fallback() -> None:
    c = _portal_client("official_only", VehicleData(vin="VIN1", battery_soc=50))

    got = asyncio.run(c.get_status("VIN1"))

    assert got.battery_soc == 50
    c._eu_portal.get_vehicle_data.assert_not_awaited()


def test_official_only_without_an_official_reading_still_reads_the_portal() -> None:
    c = _portal_client("official_only", None)

    got = asyncio.run(c.get_status("VIN1"))

    assert got.no_data is True
    c._eu_portal.get_vehicle_data.assert_awaited_once_with("VIN1")


def test_auto_mode_still_reads_the_portal_first() -> None:
    c = _portal_client("auto", VehicleData(vin="VIN1", battery_soc=50))

    got = asyncio.run(c.get_status("VIN1"))

    assert got.no_data is True
    c._supplementary_official.get_status.assert_not_awaited()


# ── the shared helper ────────────────────────────────────────────────────────


def _bare(client: object, mode: str = "auto") -> VagConnectCoordinator:
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord._cariad_client = client
    coord.entry = SimpleNamespace(options={}, data={"skoda_official_mode": mode})
    return coord


def test_the_helper_tags_the_official_reading() -> None:
    client = SimpleNamespace(
        official_failover_read=AsyncMock(
            return_value=VehicleData(vin="VIN1", battery_soc=50, no_data=True)
        )
    )

    got = asyncio.run(_bare(client)._revive_from_official("VIN1"))

    assert got is not None
    assert got.battery_soc == 50
    assert got.no_data is False
    assert got.source_channel == "skoda_official"
    assert got.field_sources.get("battery_soc") == "skoda_official"


def test_the_helper_stays_off_in_mysmob_only() -> None:
    read = AsyncMock(return_value=VehicleData(vin="VIN1", battery_soc=50))
    client = SimpleNamespace(official_failover_read=read)

    assert asyncio.run(_bare(client, "mysmob_only")._revive_from_official("VIN1")) is None
    read.assert_not_awaited()


def test_the_helper_is_a_no_op_for_other_brands_and_fail_soft() -> None:
    assert asyncio.run(_bare(SimpleNamespace())._revive_from_official("VIN1")) is None
    client = SimpleNamespace(
        official_failover_read=AsyncMock(side_effect=RuntimeError("boom"))
    )
    assert asyncio.run(_bare(client)._revive_from_official("VIN1")) is None
    client = SimpleNamespace(official_failover_read=AsyncMock(return_value=None))
    assert asyncio.run(_bare(client)._revive_from_official("VIN1")) is None


def test_no_second_official_request_for_a_payload_it_served() -> None:
    read = AsyncMock(return_value=VehicleData(vin="VIN1", battery_soc=60))
    coord = _bare(SimpleNamespace(official_live_read=read))
    enriched = {"vin": "VIN1", "battery_soc": 50, "source_channel": "skoda_official"}

    asyncio.run(coord._merge_official_live("VIN1", enriched))

    read.assert_not_awaited()
    assert enriched["battery_soc"] == 50


def test_a_portal_payload_still_gets_the_official_merge() -> None:
    read = AsyncMock(return_value=VehicleData(vin="VIN1", battery_soc=60))
    coord = _bare(SimpleNamespace(official_live_read=read))
    enriched = {"vin": "VIN1", "battery_soc": 50, "source_channel": "eu_data_act"}

    asyncio.run(coord._merge_official_live("VIN1", enriched))

    read.assert_awaited_once_with("VIN1")


# ── the manual refresh, end to end ───────────────────────────────────────────


def _refresh_coordinator(mode: str) -> VagConnectCoordinator:
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord.hass = MagicMock()
    coord.entry = SimpleNamespace(
        options={}, data={"skoda_official_mode": mode}, entry_id="e1", title="t"
    )
    coord._vehicles_lock = threading.Lock()
    coord._was_available = True
    coord._started = True
    client = MagicMock()
    client.get_status = AsyncMock(return_value=VehicleData(vin="VIN1", no_data=True))
    client.supplementary_readers = MagicMock(return_value=[])
    client.official_failover_read = AsyncMock(
        return_value=VehicleData(vin="VIN1", battery_soc=50, odometer_km=13781)
    )
    coord._cariad_client = client
    coord._persist_website_cookies = MagicMock()
    coord._persist_supplementary_cookies = MagicMock()
    coord._persist_companion_rate_limit = MagicMock()
    coord.vehicles = {"VIN1": {"vin": "VIN1", "battery_soc": 41, "odometer_km": 13607}}
    return coord


def test_a_no_data_refresh_is_served_from_the_official_api() -> None:
    coord = _refresh_coordinator("auto")

    asyncio.run(coord._async_update_data())

    got = coord.vehicles["VIN1"]
    assert got["battery_soc"] == 50
    assert got["odometer_km"] == 13781
    coord._cariad_client.official_failover_read.assert_awaited_once_with("VIN1")


def test_mysmob_only_keeps_the_old_snapshot() -> None:
    coord = _refresh_coordinator("mysmob_only")

    asyncio.run(coord._async_update_data())

    assert coord.vehicles["VIN1"]["battery_soc"] == 41
    coord._cariad_client.official_failover_read.assert_not_awaited()


# ── the poll loop's no-data branch ───────────────────────────────────────────


def test_the_poll_loops_no_data_branch_tries_the_official_api() -> None:
    """``_poll_loop`` never returns, so its branch is pinned by its source: the
    official helper runs after the supplementary revive and before the old
    snapshot is republished."""
    import custom_components.vag_connect.coordinator as coord_mod

    lines = pathlib.Path(coord_mod.__file__).read_text(encoding="utf-8").splitlines()
    anchors = [
        i for i, line in enumerate(lines)
        if line.strip() == "fresh[vin] = old"
        and any("_revive_from_supplementary" in lines[j] for j in range(max(0, i - 20), i))
    ]
    assert len(anchors) == 1, anchors
    window = "\n".join(lines[anchors[0] - 20:anchors[0] + 1])
    sup = window.index("_revive_from_supplementary(")
    off = window.index("self._revive_from_official(vin)")
    old = window.index("old = self._without_stale_held(")
    assert sup < off < old
