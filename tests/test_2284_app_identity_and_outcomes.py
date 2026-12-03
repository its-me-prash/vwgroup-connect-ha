# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2284 — pin the two halves of the fix that the rest of the suite leaves
unasserted:

(A) the MyŠkoda app-identity header set now rides the token EXCHANGE and the
    REFRESH, not just the key-management route — this is the change meant to stop
    the exchange answering 403 while the app keeps working. Without an assertion,
    dropping the ``**_skoda_identity_headers()`` spread would keep the suite green
    and silently revert the fix.
(B) every outcome of the official read now records a ``probe_outcomes`` label, so
    a silently-skipped read is visible in diagnostics instead of looking like the
    portal simply had no data. Four of these paths (no key, rate-limited,
    failure-streak pause, 401) left no trace before.

Plus the wiring that makes (A) faithful: one installation id, derived from the
account so it is stable across a restart and identical on the key route and the
exchange/refresh, and the HA locale mirrored onto the auth layer.
"""
from __future__ import annotations

import re
import time
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.cariad._util import (
    SKODA_APP_USER_AGENT,
    skoda_install_id,
)
from custom_components.vag_connect.cariad.api.skoda import SkodaClient
from custom_components.vag_connect.cariad.auth.idk import IDKAuth
from custom_components.vag_connect.cariad.exceptions import (
    AuthenticationError,
    UpstreamUnavailableError,
)
from custom_components.vag_connect.cariad.models import BRAND_SKODA

_BRAND_UA = BRAND_SKODA.user_agent  # "MySkoda/1.0 Android" — the bare UA we no longer send
_TRACEPARENT = re.compile(r"00-[0-9a-f]{32}-[0-9a-f]{16}-00")


def _assert_app_identity(h: dict, *, lang: str, country: str, install_id: str) -> None:
    """The ni0 header set, byte-for-byte, with Content-Type/Accept preserved and
    the bare brand UA replaced by the app UA."""
    assert h["User-Agent"] == SKODA_APP_USER_AGENT
    assert h["User-Agent"] != _BRAND_UA
    assert h["X-APP-VERSION-NAME"] == "8.19.0"
    assert h["X-APP-VERSION-CODE"] == "261106003"
    assert h["X-APP-PLATFORM"] == "Android"
    assert h["X-APP-INSTALLATION-ID"] == install_id
    assert h["X-DEVICE-LANGUAGE"] == lang
    assert h["X-DEVICE-COUNTRY"] == country
    assert _TRACEPARENT.fullmatch(h["traceparent"])
    assert h["Content-Type"] == "application/json"
    assert h["Accept"] == "application/json"


def _auth_capturing_post(status: int) -> tuple[IDKAuth, MagicMock]:
    """An IDKAuth whose session.post records its headers and returns ``status``."""
    resp = MagicMock()
    resp.status = status
    resp.text = AsyncMock(return_value="x")
    resp.json = AsyncMock(return_value={})
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post = MagicMock(return_value=resp)
    auth = IDKAuth(session, BRAND_SKODA)
    auth._ha_language = "en-GB"      # region subtag dropped → "en"
    auth._ha_country = "ch"          # lower-case → "CH"
    auth._skoda_install_id = "install-fixed-2284"
    return auth, session


# ---------------------------------------------------------------------------
# (A) exchange + refresh carry the app identity
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_token_exchange_sends_the_app_identity_headers() -> None:
    auth, session = _auth_capturing_post(403)   # non-200: headers built before the raise
    with pytest.raises(AuthenticationError):
        await auth._exchange_code_skoda("CODE", "VERIFIER")
    headers = session.post.call_args.kwargs["headers"]
    _assert_app_identity(headers, lang="en", country="CH", install_id="install-fixed-2284")


@pytest.mark.asyncio
async def test_token_refresh_sends_the_app_identity_headers() -> None:
    auth, session = _auth_capturing_post(503)   # 5xx → UpstreamUnavailableError
    with pytest.raises(UpstreamUnavailableError):
        await auth._refresh_skoda("refresh-token")
    headers = session.post.call_args.kwargs["headers"]
    _assert_app_identity(headers, lang="en", country="CH", install_id="install-fixed-2284")


@pytest.mark.asyncio
async def test_a_missing_ha_locale_falls_back_to_valid_iso_on_the_exchange() -> None:
    """Without an HA locale the exchange still sends a valid ISO default, never an
    empty X-DEVICE-* that could itself trip the backend."""
    auth, session = _auth_capturing_post(403)
    auth._ha_language = ""
    auth._ha_country = ""
    with pytest.raises(AuthenticationError):
        await auth._exchange_code_skoda("CODE", "VERIFIER")
    headers = session.post.call_args.kwargs["headers"]
    assert headers["X-DEVICE-LANGUAGE"] == "en"
    assert headers["X-DEVICE-COUNTRY"] == "DE"


# ---------------------------------------------------------------------------
# (B) every official-read outcome is recorded
# ---------------------------------------------------------------------------
def _client_with_official(off) -> SkodaClient:
    c = SkodaClient.__new__(SkodaClient)
    c.probe_outcomes = {}
    c._supplementary_official = off
    c._official_skip_until = 0.0
    c._official_5xx_streak = 0
    return c


def _official(**kw) -> MagicMock:
    off = MagicMock()
    off.has_key_for.return_value = kw.get("has_key", True)
    off.over_rate_limit_for.return_value = kw.get("over_rate", False)
    off.get_status = AsyncMock(
        return_value=kw.get("returns"), side_effect=kw.get("raises")
    )
    return off


_VIN = "TMBJJ7NE0M0000001"


async def _read(off, *, skip_until: float | None = None) -> SkodaClient:
    c = _client_with_official(off)
    if skip_until is not None:
        c._official_skip_until = skip_until
    await c._official_read_rate_safe(_VIN)
    return c


@pytest.mark.asyncio
async def test_outcome_not_armed() -> None:
    c = _client_with_official(None)
    await c._official_read_rate_safe(_VIN)
    assert c.probe_outcomes["skoda_official_read"] == "not armed"


@pytest.mark.asyncio
async def test_outcome_no_key() -> None:
    c = await _read(_official(has_key=False))
    assert c.probe_outcomes["skoda_official_read"] == "no key for this car"


@pytest.mark.asyncio
async def test_outcome_rate_limited() -> None:
    c = await _read(_official(over_rate=True))
    assert c.probe_outcomes["skoda_official_read"] == "rate-limited (key budget spent)"


@pytest.mark.asyncio
async def test_outcome_failure_streak_pause() -> None:
    c = await _read(_official(), skip_until=time.monotonic() + 100)
    assert c.probe_outcomes["skoda_official_read"].startswith("paused ")
    assert c.probe_outcomes["skoda_official_read"].endswith("s (failure streak)")


@pytest.mark.asyncio
async def test_outcome_401_key_rejected() -> None:
    c = await _read(_official(raises=AuthenticationError("401")))
    assert c.probe_outcomes["skoda_official_read"] == "401 key rejected"


@pytest.mark.asyncio
async def test_outcome_generic_error_names_the_type_only() -> None:
    c = await _read(_official(raises=ValueError("boom detail")))
    assert c.probe_outcomes["skoda_official_read"] == "error:ValueError"
    # the exception MESSAGE ("boom detail") must not leak into the label
    assert "boom" not in c.probe_outcomes["skoda_official_read"]


@pytest.mark.asyncio
async def test_outcome_no_data() -> None:
    c = await _read(_official(returns=None))
    assert c.probe_outcomes["skoda_official_read"] == "no data"


@pytest.mark.asyncio
async def test_outcome_ok() -> None:
    from custom_components.vag_connect.cariad.models import VehicleData

    c = await _read(_official(returns=VehicleData(vin=_VIN, battery_soc=50)))
    assert c.probe_outcomes["skoda_official_read"] == "ok"


@pytest.mark.asyncio
async def test_no_outcome_label_ever_carries_the_vin_or_a_key() -> None:
    """Diagnostics is a shared download; the label must stay free of the VIN and
    of any key material, whatever the outcome — even when the backend error text
    the call saw contained something key-shaped."""
    offs = [
        None,
        _official(has_key=False),
        _official(over_rate=True),
        _official(raises=AuthenticationError("401 secret-key-abc")),
        _official(raises=ValueError("key=SECRET-VALUE")),
        _official(returns=None),
    ]
    for off in offs:
        c = await _read(off)
        label = c.probe_outcomes["skoda_official_read"]
        assert _VIN not in label
        assert "secret" not in label.lower()


# ---------------------------------------------------------------------------
# wiring: one stable id, shared by key route and exchange/refresh; locale mirrored
# ---------------------------------------------------------------------------
def test_install_id_is_derived_stable_and_shared_with_the_auth_layer() -> None:
    c = SkodaClient(MagicMock(), "User@Example.com", "pw")
    # well-formed UUID, derived from the account (not a per-process random)
    uuid.UUID(c._skoda_install_id)
    assert c._skoda_install_id == skoda_install_id("user@example.com")  # case-folded
    # mirrored onto the auth layer in __init__ …
    assert c._auth._skoda_install_id == c._skoda_install_id
    # … so the key route and the exchange/refresh present the SAME id
    assert (
        c._keygen_headers()["X-APP-INSTALLATION-ID"]
        == c._auth._skoda_identity_headers()["X-APP-INSTALLATION-ID"]
        == c._skoda_install_id
    )


def test_install_id_is_the_same_across_two_clients_of_one_account() -> None:
    """The throw-away config-flow client and the coordinator client are separate
    objects; both must carry the same id (and it survives a restart)."""
    a = SkodaClient(MagicMock(), "owner@example.com", "pw")
    b = SkodaClient(MagicMock(), "owner@example.com", "pw2")
    assert a._skoda_install_id == b._skoda_install_id
    other = SkodaClient(MagicMock(), "someone-else@example.com", "pw")
    assert other._skoda_install_id != a._skoda_install_id


def test_setting_the_ha_locale_propagates_to_the_auth_exchange_headers() -> None:
    c = SkodaClient(MagicMock(), "owner@example.com", "pw")
    c._ha_language = "en-GB"
    c._ha_country = "ch"
    h = c._auth._skoda_identity_headers()
    assert h["X-DEVICE-LANGUAGE"] == "en"
    assert h["X-DEVICE-COUNTRY"] == "CH"
