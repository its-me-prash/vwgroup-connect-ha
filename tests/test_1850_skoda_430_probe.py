# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#1850 (@indigomejor) — one probe request after 30 min of a Škoda 430 hold.

Decision of the maintainer, 2026-12-01: the flat 2 h hold after an HTTP 430 is
kept as the ceiling, but after ``_SKODA_430_PROBE_S`` (30 min) exactly ONE
request is let through. A 429 / 430 on it starts the full 2 h hold again from
that moment; a success lifts the hold. The 429 hold and every other brand are
unchanged.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components.vag_connect.cariad.api import base
from custom_components.vag_connect.cariad.api.base import (
    _LOCKOUT_429_S,
    _LOCKOUT_430_S,
    _SKODA_430_PROBE_S,
)
from custom_components.vag_connect.cariad.api.skoda import SkodaClient
from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.cariad.exceptions import APIError
from custom_components.vag_connect.cariad.models import TokenSet

_URL = "https://example.invalid/x"
_SLEEP = "custom_components.vag_connect.cariad.api.base.asyncio.sleep"


def _resp(status: int, headers: dict[str, str] | None = None) -> AsyncMock:
    resp = AsyncMock()
    resp.status = status
    resp.headers = {"Content-Type": "application/json", **(headers or {})}
    resp.json = AsyncMock(return_value={"ok": True})
    resp.text = AsyncMock(return_value="")
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


def _client(cls: type, responses: list[AsyncMock]) -> tuple[object, dict]:
    calls = {"i": 0}

    def side_effect(*_a: object, **_k: object) -> AsyncMock:
        r = responses[min(calls["i"], len(responses) - 1)]
        calls["i"] += 1
        if isinstance(r, BaseException):
            raise r
        return r

    session = MagicMock()
    session.request = MagicMock(side_effect=side_effect)
    client = cls(session, "u@t.de", "pw")
    client._tokens = TokenSet("acc", "ref", "id")
    return client, calls


class _Clock:
    """Controllable replacement for ``time.monotonic`` inside base."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    c = _Clock()
    with patch.object(base.time, "monotonic", new=c), patch(_SLEEP, new=AsyncMock()):
        yield c


async def _get(client) -> object:
    return await client._request("GET", _URL)


async def _held_by_430(responses: list[AsyncMock], cls: type = SkodaClient):
    client, calls = _client(cls, [_resp(430), *responses])
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 1
    assert client._rate_lockout_remaining() > _LOCKOUT_430_S - 5
    return client, calls


def test_probe_delay_is_30_minutes_and_below_the_hold() -> None:
    assert _SKODA_430_PROBE_S == 1800
    assert _SKODA_430_PROBE_S < _LOCKOUT_430_S


@pytest.mark.asyncio
async def test_no_request_before_30_minutes(clock: _Clock) -> None:
    client, calls = await _held_by_430([_resp(200)])
    clock.now += _SKODA_430_PROBE_S - 5
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 1, "a request left before the probe delay"


@pytest.mark.asyncio
async def test_exactly_one_probe_after_30_minutes_even_in_parallel(
    clock: _Clock,
) -> None:
    client, calls = await _held_by_430([_resp(430)])
    clock.now += _SKODA_430_PROBE_S + 1
    results = await asyncio.gather(
        *(_get(client) for _ in range(15)), return_exceptions=True
    )
    assert calls["i"] == 2, "more than one probe went out in the fan-out"
    assert all(isinstance(r, APIError) for r in results)


@pytest.mark.asyncio
async def test_failed_probe_430_holds_two_hours_from_the_probe(
    clock: _Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=base.__name__)
    client, calls = await _held_by_430([_resp(430)])
    clock.now += _SKODA_430_PROBE_S + 1
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 2
    remaining = client._rate_lockout_remaining()
    assert _LOCKOUT_430_S - 5 < remaining <= _LOCKOUT_430_S, remaining
    # and no second probe in that new hold, 30 min later
    clock.now += _SKODA_430_PROBE_S + 1
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 2
    assert "hold cleared" not in caplog.text


@pytest.mark.asyncio
async def test_failed_probe_429_also_holds_two_hours_without_retries(
    clock: _Clock,
) -> None:
    client, calls = await _held_by_430([_resp(429)])
    clock.now += _SKODA_430_PROBE_S + 1
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 2, "a 429 probe was retried"
    remaining = client._rate_lockout_remaining()
    assert _LOCKOUT_430_S - 5 < remaining <= _LOCKOUT_430_S, remaining


@pytest.mark.asyncio
async def test_failed_probe_429_with_retry_after_still_holds_two_hours(
    clock: _Clock,
) -> None:
    client, calls = await _held_by_430([_resp(429, {"Retry-After": "60"})])
    clock.now += _SKODA_430_PROBE_S + 1
    with pytest.raises(APIError):
        await _get(client)
    remaining = client._rate_lockout_remaining()
    assert _LOCKOUT_430_S - 5 < remaining <= _LOCKOUT_430_S, remaining


@pytest.mark.asyncio
async def test_successful_probe_resumes_polling(clock: _Clock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger=base.__name__)
    client, calls = await _held_by_430([_resp(200), _resp(200)])
    clock.now += _SKODA_430_PROBE_S + 1
    assert await _get(client) == {"ok": True}
    assert client._rate_lockout_remaining() == 0
    assert await _get(client) == {"ok": True}
    assert calls["i"] == 3
    assert [r.getMessage() for r in caplog.records if "hold cleared" in r.getMessage()] == [
        f"{client._brand.name} account rate-limit hold cleared after successful probe"
    ]


@pytest.mark.asyncio
async def test_429_retry_after_hold_gets_no_probe(clock: _Clock) -> None:
    client, calls = _client(SkodaClient, [_resp(429, {"Retry-After": "900"})])
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 1
    assert client._rate_probe_at is None
    assert client._rate_lockout_remaining() <= 900


@pytest.mark.asyncio
async def test_429_exhaustion_hold_is_unchanged_and_not_probed(
    clock: _Clock,
) -> None:
    client, calls = _client(SkodaClient, [_resp(429)])
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 4  # 1 + 3 retries, as before
    remaining = client._rate_lockout_remaining()
    assert _LOCKOUT_429_S - 5 < remaining <= _LOCKOUT_429_S
    assert client._rate_probe_at is None


@pytest.mark.asyncio
async def test_other_brands_keep_the_flat_hold(clock: _Clock) -> None:
    client, calls = await _held_by_430([_resp(200)], cls=VWEUClient)
    clock.now += _SKODA_430_PROBE_S + 1
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 1


# --- review round: exactly one request, and a probe that fails for another reason

@pytest.mark.asyncio
async def test_probe_503_is_one_request_and_arms_a_new_probe(clock: _Clock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger=base.__name__)
    client, calls = await _held_by_430([_resp(503), _resp(200)])
    clock.now += _SKODA_430_PROBE_S + 1
    with pytest.raises(APIError) as ei:
        await _get(client)
    assert ei.value.status == 503
    assert calls["i"] == 2, "the probe was retried after a 5xx"
    assert client._rate_lockout_remaining() > 0
    assert client._rate_probe_at is not None
    assert abs(client._rate_probe_at - (clock.now + _SKODA_430_PROBE_S)) < 1
    assert "hold cleared" not in caplog.text


@pytest.mark.asyncio
async def test_probe_connection_error_is_one_request_and_arms_a_new_probe(
    clock: _Clock,
) -> None:
    client, calls = await _held_by_430(
        [aiohttp.ServerDisconnectedError("down"), _resp(200)]
    )
    clock.now += _SKODA_430_PROBE_S + 1
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 2, "the probe was retried after a network error"
    assert client._rate_lockout_remaining() > 0
    assert client._rate_probe_at is not None


@pytest.mark.asyncio
async def test_probe_404_keeps_the_hold_and_arms_a_new_probe(clock: _Clock) -> None:
    client, calls = await _held_by_430([_resp(404), _resp(200)])
    clock.now += _SKODA_430_PROBE_S + 1
    with pytest.raises(APIError) as ei:
        await _get(client)
    assert ei.value.status == 404
    assert calls["i"] == 2
    assert client._rate_lockout_remaining() > 0
    assert abs(client._rate_probe_at - (clock.now + _SKODA_430_PROBE_S)) < 1
    # before the new probe time: still held, no request
    clock.now += _SKODA_430_PROBE_S - 5
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 2
    # 30 min after the first probe: the next one goes out and lifts the hold
    clock.now += 10
    assert await _get(client) == {"ok": True}
    assert calls["i"] == 3
    assert client._rate_lockout_remaining() == 0


@pytest.mark.asyncio
async def test_rearmed_probe_never_outlives_the_hold(clock: _Clock) -> None:
    client, calls = await _held_by_430([_resp(404)])
    # first probe late in the hold: the re-armed time lies after the hold ends
    clock.now += _LOCKOUT_430_S - 60
    with pytest.raises(APIError):
        await _get(client)
    assert calls["i"] == 2
    clock.now += _SKODA_430_PROBE_S + 1  # hold is over, nothing claims a probe
    assert client._rate_lockout_remaining() == 0
    assert not client._claim_rate_probe()


@pytest.mark.asyncio
async def test_scout_does_not_send_or_spend_its_interval_during_hold(
    clock: _Clock,
) -> None:
    client, calls = await _held_by_430([_resp(200)])

    assert await client.run_v3_probe_pass("TESTVIN") == 0
    assert calls["i"] == 1
    assert "TESTVIN" not in client._probe_last_pass_at

    # The existing one-request recovery path is still allowed to lift the hold.
    clock.now += _SKODA_430_PROBE_S
    assert await _get(client) == {"ok": True}
    assert calls["i"] == 2
    assert client._rate_lockout_remaining() == 0

    assert await client.run_v3_probe_pass("TESTVIN") > 0
    assert calls["i"] > 2


@pytest.mark.asyncio
async def test_queued_scout_request_rechecks_hold_at_send_time(
    clock: _Clock,
) -> None:
    client, calls = await _held_by_430([_resp(200)])
    clock.now += _SKODA_430_PROBE_S

    # A queued Scout request must not consume the dedicated recovery request.
    assert await client._probe_request(_URL) is None
    assert calls["i"] == 1

    assert await _get(client) == {"ok": True}
    assert calls["i"] == 2
