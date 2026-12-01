# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2178 — the data request also asks for the "Vehicle Status" cluster.

VW's dictionary lists 14 fields only under "Vehicle Status", among them
``boardnetBatteryVoltageIndication`` (the 12 V reading a T-Roc owner was
missing), and the six default clusters do not include it. Whether the portal
takes that cluster is not verified, so the kickoff asks with it first and, if
the portal refuses or the request does not show up on readback, asks again
with the six default clusters alone. A dead session is never retried.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.vag_connect.cariad.auth._data_act_scraper import (
    _DEFAULT_DATA_CLUSTERS,
    DataActScraper,
    DataActSessionExpiredError,
)

_VIN = "WVWZZZA1ZKW000000"
_SIX = list(_DEFAULT_DATA_CLUSTERS)
_WITH_VS = [*_DEFAULT_DATA_CLUSTERS, "Vehicle Status"]


class _Resp:
    def __init__(self, status: int) -> None:
        self.status = status

    async def __aenter__(self) -> "_Resp":
        return self

    async def __aexit__(self, *_a: Any) -> bool:
        return False

    async def text(self, errors: str | None = None) -> str:
        return "Invalid DataClusters"

    async def json(self, content_type: Any = None) -> Any:
        return {}


class _ScriptedSession:
    def __init__(self, statuses: list[int]) -> None:
        self.statuses = statuses
        self.post_calls: list[dict] = []

    def post(self, url: str, **kw: Any) -> _Resp:
        self.post_calls.append(kw["json"])
        index = min(len(self.post_calls) - 1, len(self.statuses) - 1)
        return _Resp(self.statuses[index])


def _scraper(sess: Any, readback: Any = "READBACK_IDENTIFIER_0001") -> DataActScraper:
    s = DataActScraper(sess, brand_name="volkswagen")
    s._fetch_csrf_token = AsyncMock(return_value=None)  # type: ignore[method-assign]
    s.get_active_custom_request_identifier = AsyncMock(  # type: ignore[method-assign]
        return_value=readback if not isinstance(readback, list) else None,
        side_effect=readback if isinstance(readback, list) else None,
    )
    return s


def _plan(sess: _ScriptedSession) -> list[tuple[str, list[str]]]:
    return [(b["Duration"], b["DataClusters"]) for b in sess.post_calls]


@pytest.mark.asyncio
async def test_the_first_request_asks_for_vehicle_status_too() -> None:
    sess = _ScriptedSession([201])
    ident = await _scraper(sess).kickoff_custom_data_request(_VIN)
    assert ident == "READBACK_IDENTIFIER_0001"
    assert _plan(sess) == [("No Expiry", _WITH_VS)]


@pytest.mark.asyncio
async def test_a_refused_extra_cluster_falls_back_to_the_six() -> None:
    """Both durations refused with the extra cluster: the third request is the
    old one, six clusters and no expiry, and it gives the feed."""
    sess = _ScriptedSession([400, 400, 201])
    ident = await _scraper(sess).kickoff_custom_data_request(_VIN)
    assert ident == "READBACK_IDENTIFIER_0001"
    assert _plan(sess) == [
        ("No Expiry", _WITH_VS),
        ("One Month", _WITH_VS),
        ("No Expiry", _SIX),
    ]


@pytest.mark.asyncio
async def test_an_inert_request_with_the_extra_cluster_falls_back_too() -> None:
    """Accepted but not on readback (an unknown cluster could be taken and
    ignored): the six are tried next, as for an inert duration."""
    sess = _ScriptedSession([201, 201, 201])
    s = _scraper(sess, readback=[None, None, "READBACK_IDENTIFIER_0003"])
    assert await s.kickoff_custom_data_request(_VIN) == "READBACK_IDENTIFIER_0003"
    assert _plan(sess)[2] == ("No Expiry", _SIX)


@pytest.mark.asyncio
async def test_one_month_with_the_extra_cluster_is_tried_before_dropping_it() -> None:
    """A refused "No Expiry" keeps the extra cluster for "One Month"."""
    sess = _ScriptedSession([400, 201])
    assert await _scraper(sess).kickoff_custom_data_request(_VIN)
    assert _plan(sess) == [("No Expiry", _WITH_VS), ("One Month", _WITH_VS)]


@pytest.mark.asyncio
async def test_a_dead_session_is_not_retried_with_the_six() -> None:
    sess = _ScriptedSession([401])
    with pytest.raises(DataActSessionExpiredError):
        await _scraper(sess).kickoff_custom_data_request(_VIN)
    assert len(sess.post_calls) == 1


@pytest.mark.asyncio
async def test_all_four_refused_reports_the_last_status() -> None:
    sess = _ScriptedSession([400, 400, 400, 422])
    s = _scraper(sess)
    assert await s.kickoff_custom_data_request(_VIN) is None
    assert len(sess.post_calls) == 4
    assert s.last_kickoff_status == 422


@pytest.mark.asyncio
async def test_explicit_clusters_are_sent_as_given_without_fallback() -> None:
    sess = _ScriptedSession([400, 400, 201])
    s = _scraper(sess)
    assert await s.kickoff_custom_data_request(_VIN, data_clusters=("Charging",)) is None
    assert _plan(sess) == [("No Expiry", ["Charging"]), ("One Month", ["Charging"])]


def test_the_six_defaults_are_unchanged() -> None:
    """The fallback is exactly the set the portal UI sent (trace 2026-07-17)."""
    assert set(_DEFAULT_DATA_CLUSTERS) == {
        "All Data", "Charging", "Driving Behaviour",
        "Maintenance Related Information", "Parking Data", "Vehicle Warning Lights",
    }
