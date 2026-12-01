# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2272 (@peetervalk) — a pending one-time export must not write into the
continuous feed's no-data state on the shared portal object.

Before the fix every 30-minute export retry left ``last_no_data_reason`` set,
so the "no vehicle data yet" repair came up while the feed was healthy, and
the no-data sensors counted the retries.
"""
from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.vag_connect.cariad.models import VehicleData
from custom_components.vag_connect.coordinator import VagConnectCoordinator


class _Portal:
    """The feed left a clean state; the export answers 'not ready yet'."""

    def __init__(self) -> None:
        self.last_no_data_reason = ""
        self.last_no_data_at = "2026-11-29T22:00:00+00:00"
        self.no_data_count = 3
        self.last_snapshot_at = "2026-11-29T22:10:00+00:00"

    async def get_vehicle_data(self, vin: str, request_type: str = "partial") -> VehicleData:
        self.last_no_data_reason = "no_content"
        self.last_no_data_at = "2026-11-29T22:30:00+00:00"
        self.no_data_count += 1
        data = VehicleData(vin=vin)
        data.no_data = True
        return data


def _coord(portal: _Portal) -> VagConnectCoordinator:
    c = VagConnectCoordinator.__new__(VagConnectCoordinator)
    c._cariad_client = MagicMock()
    c._cariad_client._eu_portal = portal
    c.vehicles = {"V": {}}
    c._vehicles_lock = threading.Lock()
    return c


@pytest.mark.asyncio
async def test_not_ready_export_leaves_the_feed_state_alone() -> None:
    portal = _Portal()
    before = dict(vars(portal))
    with pytest.raises(ServiceValidationError) as err:
        await _coord(portal).async_import_historical_export("V")
    assert vars(portal) == before
    # The service still names the export's own reason.
    assert err.value.translation_placeholders == {"reason": "no_content"}
