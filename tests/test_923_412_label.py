# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#923 — the recorded text of a 412 on a volkswagen.de read.

The "(wrong-platform gdc?)" guess was written for MBB cars. An ID. Buzz reports
backend WCAR, so the WeConnect gdc was the right one and the guess misled. The
label now keeps the guess only when the request itself carried the MBB gdc.
Diagnostics text only: the return value (None) and the control flow stay.
"""
from __future__ import annotations

from typing import Any

import pytest

from custom_components.vag_connect.cariad._authproxy import (
    build_charging_url,
    gdc_for_backend,
)
from custom_components.vag_connect.cariad.auth._website_authproxy import (
    WebsiteAuthProxyConnector,
)

_VIN = "WVWZZZ1KZAW000001"
_GUESS = "412 precondition (wrong-platform gdc?)"
_PLAIN = "412 precondition"


class _Resp:
    def __init__(self, status: int) -> None:
        self.status = status
        self.headers: dict[str, str] = {}

    async def __aenter__(self) -> "_Resp":
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None

    async def text(self, **_k: Any) -> str:
        return ""

    async def json(self, **_k: Any) -> Any:
        return {}


class _Sess:
    def __init__(self, status: int) -> None:
        self._status = status

    def get(self, *_a: Any, **_k: Any) -> _Resp:
        return _Resp(self._status)


def _conn(status: int = 412) -> WebsiteAuthProxyConnector:
    return WebsiteAuthProxyConnector(_Sess(status), "u@x.z", "pw")  # type: ignore[arg-type]


async def _record(conn: WebsiteAuthProxyConnector, url: str) -> Any:
    result = await conn._get_json(url, soft=True, optional=True, record_as="k")
    return result, conn.probe_outcomes.get("k")


@pytest.mark.asyncio
async def test_mbb_backend_keeps_the_gdc_guess() -> None:
    conn = _conn()
    conn._vin_backend[_VIN] = "MBB_ODP"
    result, label = await _record(conn, build_charging_url(_VIN, conn._gdc(_VIN)))
    assert result is None
    assert label == _GUESS


@pytest.mark.asyncio
async def test_wcar_backend_records_plain_412() -> None:
    conn = _conn()
    conn._vin_backend[_VIN] = "WCAR"
    assert conn._gdc(_VIN) == gdc_for_backend("WCAR")
    result, label = await _record(conn, build_charging_url(_VIN, conn._gdc(_VIN)))
    assert result is None
    assert label == _PLAIN


@pytest.mark.asyncio
async def test_unknown_backend_records_plain_412() -> None:
    """No backend on record: the WeConnect gdc went out (the fallback), so
    blaming the gdc would be a guess about a request that used the default.
    The honest text is the plain one."""
    conn = _conn()
    assert _VIN not in conn._vin_backend
    result, label = await _record(conn, build_charging_url(_VIN, conn._gdc(_VIN)))
    assert result is None
    assert label == _PLAIN


@pytest.mark.asyncio
async def test_read_without_gdc_records_plain_412() -> None:
    result, label = await _record(
        _conn(), "https://www.volkswagen.de/app/authproxy/vw-de/proxy/x"
    )
    assert result is None
    assert label == _PLAIN


@pytest.mark.asyncio
async def test_no_record_as_records_nothing() -> None:
    conn = _conn()
    assert await conn._get_json("https://www.volkswagen.de/app/authproxy/x") is None
    assert conn.probe_outcomes == {}


@pytest.mark.asyncio
async def test_other_statuses_unchanged() -> None:
    conn = _conn(200)
    url = build_charging_url(_VIN, conn._gdc(_VIN))
    result, label = await _record(conn, url)
    assert result == {}
    assert label == "200"
    # an optional 403 is still recorded by its own branch, never as a 412 label
    conn403 = _conn(403)
    result, label = await _record(conn403, url)
    assert result is None
    assert label is not None
    assert "412" not in label
