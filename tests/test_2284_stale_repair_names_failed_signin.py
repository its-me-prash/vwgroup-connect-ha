# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2284 (@EosReborn) - the stale-data repair names a failed primary sign-in.

The reporter's Škoda entry signs in, the token exchange answers HTTP 403, and
the integration carries on through the read-only EU Data Act portal. After 72 h
without a fresh capture the repair offered only two causes (parked car, lapsed
portal feed) and said nothing about the sign-in that had failed.

``authenticate()`` now remembers that the primary strategy (#0) failed, and the
HTTP status where the raiser knew one. The coordinator hands both to the
repair, which switches to ``stale_data_signin``. Only a flag and an integer are
stored, never an error text, URL or body. The by-design VW/Audi attestation
wall does not count. Every other car keeps the old text.
"""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.vag_connect.cariad.exceptions import (
    AuthenticationError,
    EuropeAttestationError,
)
from custom_components.vag_connect.coordinator import VagConnectCoordinator
from custom_components.vag_connect.repairs import (
    _SIGNIN_STATUS_UNKNOWN,
    raise_issue_stale_data,
)

_VIN = "WVWZZZAUZFW000000"
_IR = "custom_components.vag_connect.repairs.ir"
_ROOT = Path(__file__).parents[1] / "custom_components" / "vag_connect"
_LANGS = ("cs", "da", "de", "en", "es", "fi", "fr", "it", "nb", "nl", "pl", "sv")


# ── authenticate() remembers a failed primary sign-in ───────────────────────


def _err(status: int | None, cls: type = AuthenticationError) -> AuthenticationError:
    e = cls("Škoda token exchange failed (secret-looking text)")
    if status is not None:
        e.status = status
    return e


def _client(idk: Any) -> Any:
    """A real Škoda client: idk strategy #0 = *idk*, portal strategy #1 works."""
    from custom_components.vag_connect.cariad.api.skoda import SkodaClient

    c = SkodaClient(MagicMock(), "u@t.de", "pw")
    c._auth.authenticate = idk
    c._arm_eu_portal = AsyncMock(return_value=None)
    return c


def _failing(err: BaseException) -> Any:
    async def _boom(*_a: Any, **_k: Any) -> Any:
        raise err
    return _boom


def _ok(*_a: Any, **_k: Any) -> Any:
    async def _fine() -> Any:
        return MagicMock(auth_cookies=None)
    return _fine()


def _run(c: Any) -> None:
    asyncio.run(c.authenticate())


def test_positive_control_a_working_primary_leaves_nothing_behind() -> None:
    c = _client(_ok)
    _run(c)
    assert c._primary_signin_failed is False
    assert c._primary_signin_status is None


def test_a_403_on_the_primary_is_remembered_as_the_integer() -> None:
    c = _client(_failing(_err(403)))
    _run(c)
    c._arm_eu_portal.assert_awaited()  # the fallback really took over
    assert c._primary_signin_failed is True
    assert c._primary_signin_status == 403
    assert type(c._primary_signin_status) is int


def test_an_error_without_a_status_is_failed_but_unknown() -> None:
    """No number is invented; nothing of the message is kept."""
    c = _client(_failing(_err(None)))
    _run(c)
    assert c._primary_signin_failed is True
    assert c._primary_signin_status is None


def test_a_non_authentication_exception_at_idx0_counts_too() -> None:
    boom = RuntimeError("https://example.invalid/cb#access_token=SECRET")
    boom.status = 502  # type: ignore[attr-defined]
    c = _client(_failing(boom))
    _run(c)
    assert (c._primary_signin_failed, c._primary_signin_status) == (True, 502)
    assert "SECRET" not in repr(vars(c).get("_primary_signin_status"))


def test_the_eu_attestation_wall_does_not_count() -> None:
    """VW/Audi fail strategy #0 by design; the repair must not add the line."""
    c = _client(_failing(_err(400, EuropeAttestationError)))
    _run(c)
    c._arm_eu_portal.assert_awaited()
    assert c._primary_signin_failed is False
    assert c._primary_signin_status is None


def test_a_later_good_sign_in_clears_the_note() -> None:
    c = _client(_failing(_err(403)))
    _run(c)
    assert c._primary_signin_failed is True
    c._auth.authenticate = _ok
    _run(c)
    assert c._primary_signin_failed is False
    assert c._primary_signin_status is None


def test_a_bool_is_not_stored_as_a_status() -> None:
    c = _client(_failing(_err(True)))  # type: ignore[arg-type]
    _run(c)
    assert c._primary_signin_failed is True
    assert c._primary_signin_status is None


def test_the_skoda_token_exchange_carries_its_status() -> None:
    """Drive the real exchange with a mocked 403 answer."""
    from custom_components.vag_connect.cariad.auth.idk import IDKAuth
    from custom_components.vag_connect.cariad.models import BRAND_SKODA

    resp = AsyncMock()
    resp.status = 403
    resp.text = AsyncMock(return_value="denied")
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post = MagicMock(return_value=resp)

    auth = IDKAuth(session, BRAND_SKODA)
    with pytest.raises(AuthenticationError) as exc:
        asyncio.run(auth._exchange_code_skoda("CODE", "VERIFIER"))
    assert exc.value.status == 403
    assert str(exc.value) == (
        "Škoda token exchange failed HTTP 403 (body 6 chars) — non-JSON body"
    )
    assert AuthenticationError("x").status is None


# ── the repair ──────────────────────────────────────────────────────────────


def _raise(lang: str = "en", **kw: Any) -> dict:
    hass = MagicMock()
    hass.config.language = lang
    with patch(_IR) as ir:
        raise_issue_stale_data(
            hass, "entry1", _VIN,
            masked_vin="***000000", age_hours=96, car="Škoda Enyaq", **kw,
        )
    return ir.async_create_issue.call_args.kwargs


def test_a_known_status_switches_the_text_and_fills_the_placeholder() -> None:
    got = _raise(signin_failed=True, signin_status=403)
    assert got["translation_key"] == "stale_data_signin"
    ph = got["translation_placeholders"]
    # #1917 added "field" and "source"; with no basis given they read "unknown"
    assert ph == {
        "car": "Škoda Enyaq", "vin": "***000000", "age": "96", "status": "403",
        "field": "unknown", "source": "unknown",
    }
    assert got["is_fixable"] is False


def test_without_a_failed_sign_in_the_old_text_stays_exactly() -> None:
    got = _raise()
    assert got["translation_key"] == "stale_data"
    assert "status" not in got["translation_placeholders"]
    # a status alone, without the flag, changes nothing either
    got = _raise(signin_status=403)
    assert got["translation_key"] == "stale_data"
    assert "status" not in got["translation_placeholders"]


@pytest.mark.parametrize("lang", _LANGS)
def test_an_unknown_status_shows_the_word_in_the_ui_language(lang: str) -> None:
    got = _raise(lang, signin_failed=True, signin_status=None)
    word = got["translation_placeholders"]["status"]
    assert word == _SIGNIN_STATUS_UNKNOWN[lang]
    assert word not in ("?", "None", "")


def test_unknown_language_and_regional_codes_fall_back_sensibly() -> None:
    assert _raise("de-CH", signin_failed=True)["translation_placeholders"]["status"] == "unbekannt"
    assert _raise("xx", signin_failed=True)["translation_placeholders"]["status"] == "unknown"
    assert _raise("", signin_failed=True)["translation_placeholders"]["status"] == "unknown"


def test_the_unknown_words_cover_every_shipped_language() -> None:
    assert set(_SIGNIN_STATUS_UNKNOWN) == set(_LANGS)


# ── the coordinator hands the note over ─────────────────────────────────────


def _coord(client: Any) -> VagConnectCoordinator:
    c = VagConnectCoordinator.__new__(VagConnectCoordinator)
    c.hass = MagicMock()
    c.hass.async_add_executor_job = AsyncMock(return_value=None)
    c.entry = MagicMock()
    c.entry.data = {"brand": "skoda", "username": "t@t.com", "password": "x", "spin": ""}
    c.entry.options = {"scan_interval": 10}
    c.entry.entry_id = "entryX"
    c._vehicles_lock = threading.Lock()
    c._cariad_client = client
    c.vehicle_static_info = {}
    c._was_available = True
    c.data = None
    c.vehicles = {}
    return c


def _stale_call(client: Any) -> Any:
    stamp = (datetime.now(tz=timezone.utc) - timedelta(hours=100)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    data = {"vin": _VIN, "latitude": None, "longitude": None, "last_seen_at": stamp}
    with patch("custom_components.vag_connect.repairs.raise_issue_stale_data") as raise_m, \
            patch("custom_components.vag_connect.repairs.clear_stale_data_issue"):
        asyncio.run(_coord(client)._enrich(data))
    raise_m.assert_called_once()
    return raise_m.call_args.kwargs


def _plain_client(**attrs: Any) -> Any:
    cl = MagicMock()
    cl._image_data = {}
    cl._eu_portal = None
    cl._supplementary_eu_portal = None
    for k, v in attrs.items():
        setattr(cl, k, v)
    return cl


def test_the_coordinator_passes_the_failure_and_the_status() -> None:
    kw = _stale_call(_plain_client(_primary_signin_failed=True, _primary_signin_status=403))
    assert kw["signin_failed"] is True
    assert kw["signin_status"] == 403


def test_the_coordinator_passes_unknown_as_none() -> None:
    kw = _stale_call(_plain_client(_primary_signin_failed=True, _primary_signin_status=None))
    assert kw["signin_failed"] is True
    assert kw["signin_status"] is None


def test_a_mocked_client_is_not_read_as_a_failed_sign_in() -> None:
    """MagicMock attributes are Mocks, never True and never an int."""
    kw = _stale_call(_plain_client())
    assert kw["signin_failed"] is False
    assert kw["signin_status"] is None


def test_a_status_without_the_flag_is_dropped() -> None:
    kw = _stale_call(_plain_client(_primary_signin_failed=False, _primary_signin_status=403))
    assert kw["signin_failed"] is False
    assert kw["signin_status"] is None


# ── translations ────────────────────────────────────────────────────────────


def _files() -> list[Path]:
    return [_ROOT / "strings.json"] + [_ROOT / "translations" / f"{x}.json" for x in _LANGS]


@pytest.mark.parametrize("path", _files(), ids=lambda p: p.name)
def test_the_new_text_exists_with_the_right_placeholders(path: Path) -> None:
    import re

    issues = json.loads(path.read_text(encoding="utf-8"))["issues"]
    new = issues["stale_data_signin"]
    assert issues["stale_data"]["title"] == new["title"]
    assert set(re.findall(r"\{(\w+)\}", new["description"])) == {"age", "status", "field", "source"}
    assert set(re.findall(r"\{(\w+)\}", new["title"])) == {"car", "age"}
    assert "—" not in new["description"] and "–" not in new["description"]
    # #2284: the text states only what the code knows, no causal claims
    assert "{car}" not in new["description"] and "{vin}" not in new["description"]
    # the old text is untouched by name and still has no status placeholder
    assert "{status}" not in issues["stale_data"]["description"]


_REMOVED_CLAIMS_EN = (
    "that is why",
    "not caused by the car being parked",
    "no fresh readings arrive",
    "are still tried in the meantime",
)


@pytest.mark.parametrize("path", _files(), ids=lambda p: p.name)
def test_no_description_repeats_the_removed_causal_claims(path: Path) -> None:
    desc = json.loads(path.read_text(encoding="utf-8"))["issues"]["stale_data_signin"][
        "description"
    ]
    low = desc.lower()
    for claim in _REMOVED_CLAIMS_EN:
        assert claim not in low
    # the parked-car case stays open: the text must not rule it out
    assert desc.count("{status}") == 1 and desc.count("{age}") == 1
