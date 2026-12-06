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


def test_a_car_without_a_key_is_not_asked_and_pauses_nothing() -> None:
    """A no-data poll now reaches the official read for every car of the entry.
    A car without a key must not count as a failed read: the failure streak is
    channel-wide, so it would pause the official reads of the keyed cars too."""
    c = SkodaClient.__new__(SkodaClient)
    c._session = object()
    c._spin = "1234"
    c._official_5xx_streak = 0
    c._official_skip_until = 0.0
    c.arm_supplementary_official(api_key="", keys_by_vin={"VIN1": "key-1"})
    c._supplementary_official.get_status = AsyncMock(
        return_value=VehicleData(vin="VIN1", battery_soc=50)
    )

    assert asyncio.run(c._official_read_rate_safe("VIN2")) is None
    c._supplementary_official.get_status.assert_not_awaited()
    assert c._official_skip_until == 0.0
    assert c._official_5xx_streak == 0

    got = asyncio.run(c._official_read_rate_safe("VIN1"))
    assert got is not None and got.battery_soc == 50


def test_a_rejected_key_pauses_nothing_but_a_server_error_still_does() -> None:
    from custom_components.vag_connect.cariad.exceptions import (
        APIError,
        AuthenticationError,
    )

    c = SkodaClient.__new__(SkodaClient)
    c._official_5xx_streak = 0
    c._official_skip_until = 0.0
    c._supplementary_official = _official(None)
    c._supplementary_official.get_status = AsyncMock(
        side_effect=AuthenticationError("key rejected (401)")
    )

    assert asyncio.run(c._official_read_rate_safe("VIN2")) is None
    assert c._official_skip_until == 0.0
    assert c._official_5xx_streak == 0

    # the #1850 brake is unchanged for a server error
    c._supplementary_official.get_status = AsyncMock(
        side_effect=APIError(500, "vehicles/VIN1", "boom")
    )
    assert asyncio.run(c._official_read_rate_safe("VIN1")) is None
    assert c._official_5xx_streak == 1
    assert c._official_skip_until > 0.0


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


def test_the_helper_does_not_ask_twice_in_official_only() -> None:
    """In "official_only" get_status already asked the official API first. A
    rejected key does not start the pause any more, so without this the no-data
    fallback would send a second request in the same poll."""
    read = AsyncMock(return_value=VehicleData(vin="VIN1", battery_soc=50))
    client = SimpleNamespace(official_failover_read=read)

    assert asyncio.run(_bare(client, "official_only")._revive_from_official("VIN1")) is None
    read.assert_not_awaited()


def test_official_only_with_a_rejected_key_asks_once_per_poll() -> None:
    """End to end on the client and the helper: a 401 in get_status, then the
    portal's no-data answer, then the coordinator's fallback — one request."""
    from custom_components.vag_connect.cariad.exceptions import AuthenticationError

    c = _portal_client("official_only", None)
    c._supplementary_official.get_status = AsyncMock(
        side_effect=AuthenticationError("key rejected (401)")
    )
    coord = _bare(c, "official_only")

    got = asyncio.run(c.get_status("VIN1"))
    assert got.no_data is True
    assert asyncio.run(coord._revive_from_official("VIN1")) is None
    assert c._supplementary_official.get_status.await_count == 1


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


def test_no_second_request_when_a_supplementary_channel_was_merged_in() -> None:
    read = AsyncMock(return_value=VehicleData(vin="VIN1", battery_soc=60))
    coord = _bare(SimpleNamespace(official_live_read=read))
    enriched = {"vin": "VIN1", "source_channel": "skoda_official+eu_data_act"}

    asyncio.run(coord._merge_official_live("VIN1", enriched))

    read.assert_not_awaited()


def test_a_failover_reading_keeps_its_channel_through_the_merge() -> None:
    """The hard-failure path sends the revived snapshot through
    ``_merge_supplementary``. It used to label it with the primary channel, which
    booked the official values to the channel that had failed and let
    ``_merge_official_live`` ask the official API again in the same poll."""
    from custom_components.vag_connect.cariad._channel_merge import annotate_provenance

    coord = _bare(SimpleNamespace(supplementary_readers=lambda vin: []))
    coord._primary_channel_name = lambda: "skoda"  # type: ignore[method-assign]

    served = annotate_provenance("skoda_official", VehicleData(vin="VIN1", battery_soc=50))
    got = asyncio.run(coord._merge_supplementary("VIN1", served))
    assert got.source_channel == "skoda_official"
    assert got.field_sources["battery_soc"] == "skoda_official"

    plain = VehicleData(vin="VIN1", battery_soc=50)
    got = asyncio.run(coord._merge_supplementary("VIN1", plain))
    assert got.source_channel == "skoda"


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


def _startup_reads(
    client: SkodaClient, mode: str
) -> list[tuple[str, dict[str, object] | None, bool, bool]]:
    coord = _bare(client, mode)
    coord.refresh_capabilities = AsyncMock()
    coord._primary_channel_name = lambda: "eu_data_act"  # type: ignore[method-assign]
    coord._held_supplier = lambda vin: None  # type: ignore[method-assign]
    coord._enrich = AsyncMock(side_effect=lambda data: data)
    return asyncio.run(coord._setup_initial_reads(["VIN1"]))


def test_startup_tries_official_api_when_portal_has_no_data() -> None:
    client = _portal_client("prefer_official", VehicleData(vin="VIN1", battery_soc=63))

    [(_, data, failed, no_data)] = _startup_reads(client, "prefer_official")

    client._supplementary_official.get_status.assert_awaited_once_with("VIN1")
    assert not failed and not no_data
    assert data is not None
    assert data["battery_soc"] == 63
    assert data["source_channel"] == "skoda_official"


def test_startup_keeps_empty_result_when_official_key_is_rejected() -> None:
    from custom_components.vag_connect.cariad.exceptions import AuthenticationError

    client = _portal_client("prefer_official", None)
    client.probe_outcomes = {}
    client._supplementary_official.get_status.side_effect = AuthenticationError(
        "key rejected (401)"
    )

    [(_, data, failed, no_data)] = _startup_reads(client, "prefer_official")

    client._supplementary_official.get_status.assert_awaited_once_with("VIN1")
    assert not failed and no_data
    assert data is not None and data.get("battery_soc") is None
    assert client.probe_outcomes["skoda_official_read"] == "401 key rejected"


def test_startup_does_not_repeat_an_official_only_attempt() -> None:
    client = _portal_client("official_only", None)

    [(_, _, failed, no_data)] = _startup_reads(client, "official_only")

    client._supplementary_official.get_status.assert_awaited_once_with("VIN1")
    assert not failed and no_data


def test_startup_leaves_the_official_api_off_in_mysmob_only() -> None:
    client = _portal_client("mysmob_only", VehicleData(vin="VIN1", battery_soc=63))

    [(_, _, failed, no_data)] = _startup_reads(client, "mysmob_only")

    client._supplementary_official.get_status.assert_not_awaited()
    assert not failed and no_data


def test_startup_keeps_a_nonempty_portal_read() -> None:
    client = _portal_client("prefer_official", VehicleData(vin="VIN1", battery_soc=63))
    client._eu_portal.get_vehicle_data.return_value = VehicleData(
        vin="VIN1", battery_soc=45
    )

    [(_, data, failed, no_data)] = _startup_reads(client, "prefer_official")

    client._supplementary_official.get_status.assert_not_awaited()
    assert not failed and not no_data
    assert data is not None and data["battery_soc"] == 45
