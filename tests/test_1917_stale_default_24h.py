# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#1917 - "Data stale" switches on after 24 h by default, not 72 h.

Maintainer decision of 2026-12-01. The reporter's Q6 showed values 47 h old with
"Data stale" off. The option ``stale_threshold_hours`` keeps its range (1 to
168) and an explicit value still wins; only the default moves. The stale-data
Repair keeps its own 72 h floor.
"""
from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.vag_connect.const import DEFAULT_STALE_THRESHOLD_HOURS
from custom_components.vag_connect.coordinator import VagConnectCoordinator

VIN = "WVWZZZ0000000917"
OPT = "stale_threshold_hours"


def _iso(hours_ago: float) -> str:
    dt = datetime.now(tz=timezone.utc) - timedelta(hours=hours_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _coord(options: dict | None = None) -> VagConnectCoordinator:
    c = VagConnectCoordinator.__new__(VagConnectCoordinator)
    c.hass = MagicMock()
    c.hass.async_add_executor_job = AsyncMock(return_value=None)
    c.entry = MagicMock()
    c.entry.data = {"brand": "volkswagen", "username": "t@t.com", "password": "x", "spin": ""}
    c.entry.options = {"scan_interval": 10, **(options or {})}
    c.entry.entry_id = "entryX"
    c._vehicles_lock = threading.Lock()
    c._cariad_client = MagicMock()
    c._cariad_client._image_data = {}
    c._cariad_client._eu_portal = None
    c._cariad_client._supplementary_eu_portal = None
    c.vehicle_static_info = {}
    c._was_available = True
    c.data = None
    c.vehicles = {}
    return c


def _enrich(c: VagConnectCoordinator, age_h: float):
    data = {"vin": VIN, "latitude": None, "longitude": None, "last_seen_at": _iso(age_h)}
    with patch("custom_components.vag_connect.repairs.raise_issue_stale_data") as raise_m, \
            patch("custom_components.vag_connect.repairs.clear_stale_data_issue"):
        out = asyncio.run(c._enrich(data))
    return out, raise_m


def test_the_default_is_24_hours() -> None:
    assert DEFAULT_STALE_THRESHOLD_HOURS == 24
    assert _coord()._stale_threshold_s() == 24 * 3600


def test_a_47_hour_old_capture_is_stale_by_default() -> None:
    """The reporter's Q6 case: 47 h old, "Data stale" stayed off."""
    assert _enrich(_coord(), 47)[0]["data_stale"] is True
    assert _enrich(_coord(), 20)[0]["data_stale"] is False


def test_an_explicit_value_still_wins() -> None:
    assert _enrich(_coord({OPT: 72}), 47)[0]["data_stale"] is False
    assert _enrich(_coord({OPT: 168}), 100)[0]["data_stale"] is False
    assert _coord({OPT: 48})._stale_threshold_s() == 48 * 3600


def test_an_entry_that_never_set_the_option_gets_the_new_default() -> None:
    c = _coord()
    c.entry.options = {"scan_interval": 10}
    assert OPT not in c.entry.options and OPT not in c.entry.data
    assert c._stale_threshold_s() == 24 * 3600


def test_the_repair_keeps_its_72_hour_floor() -> None:
    _out, raise_m = _enrich(_coord(), 47)
    raise_m.assert_not_called()
    _out, raise_m = _enrich(_coord(), 80)
    raise_m.assert_called_once()
