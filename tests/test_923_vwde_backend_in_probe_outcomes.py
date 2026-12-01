# SPDX-License-Identifier: AGPL-3.0-or-later
"""#923 (@RobBuijs, ID. Buzz) — the backend the relations report reaches the
diagnostics, so a car whose every gdc read answers 412 shows which gdc rule
picked its gdc. Labels only, no VIN."""
from __future__ import annotations

from typing import Any

import pytest

from custom_components.vag_connect.cariad.auth._website_authproxy import (
    WebsiteAuthProxyConnector,
)

_VIN = "WVWZZZTESTVHN0001"


class _Resp:
    def __init__(self, data: Any) -> None:
        self.status = 200
        self._data = data

    async def __aenter__(self) -> "_Resp":
        return self

    async def __aexit__(self, *_a: Any) -> bool:
        return False

    async def text(self, errors: str | None = None) -> str:
        return ""

    async def json(self, content_type: Any = None) -> Any:
        return self._data


class _Session:
    def __init__(self, relations: dict) -> None:
        self._relations = relations

    def get(self, url: str, **kw: Any) -> _Resp:
        return _Resp(self._relations)


@pytest.mark.asyncio
@pytest.mark.parametrize(("vehicle", "label"), [
    ({"vin": _VIN, "modBackend": "MEB"}, "MEB"),
    ({"vin": _VIN, "modBackend": "MBB_ODP"}, "MBB_ODP"),
    ({"vin": _VIN}, "(none)"),
])
async def test_relations_backend_is_recorded_without_the_vin(vehicle: dict, label: str) -> None:
    conn = WebsiteAuthProxyConnector(_Session({"relations": [{"vehicle": vehicle}]}), "u@x.z", "pw")  # type: ignore[arg-type]
    await conn.get_relations()
    assert conn.probe_outcomes["vwde_backend"] == label
    assert _VIN not in str(conn.probe_outcomes)
