# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2928 (@tgRCA) — the Audi EU browser sign-in worked for about an hour, then
every poll failed and "the reason is not logged".

**Measured against the code, not inferred.** The browser sign-in mints an
``auth0`` token set. When the short-lived bearer expires, ``_refresh_tokens``
runs the ``auth0`` branch, which calls ``Auth0Grant.refresh``. A dead refresh
token (``invalid_grant``) already logs a WARNING and raises ``AuthenticationError``
so the coordinator starts a reauth. But any OTHER refusal — a public client
refused a refresh, a 5xx, an odd body — is classified transient: it raises
``TokenRefreshRetryError``, the coordinator de-escalates it as a self-healing
hiccup, and the next poll simply tries again. On the Audi EU path that refusal
is not self-healing, so it loops every poll with no reauth prompt until the data
refresh budget trips and logs "Token refresh budget spent". That ERROR points to
"the errors above this line" — but on this branch nothing was logged above it, so
the owner genuinely saw no reason.

This pins the one line that now has to survive: the first transient refusal of an
episode says why, once, at WARNING (visible in Home Assistant without debug
logging), carrying only the HTTP status and OAuth error code — never the token.
It must not repeat on every poll (that is the #1866 mistake), and a later episode
after a recovery must be news again.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from custom_components.vag_connect.cariad.api import base as _base
from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient
from custom_components.vag_connect.cariad.auth import _auth0
from custom_components.vag_connect.cariad.exceptions import TokenRefreshRetryError
from custom_components.vag_connect.cariad.models import TokenSet

_MODULE = "custom_components.vag_connect.cariad.api.base"

# The refusal text Auth0Grant.refresh builds for a transient rejection: HTTP
# status and OAuth error code only, with the description body explicitly
# withheld. This is what str(err) carries into the log — no token, no body.
_REFUSAL = (
    "Auth0 refresh: transient rejection HTTP 400 invalid_client "
    "(0-byte description withheld)"
)
_REFRESH_TOKEN = "RT-secret-value-that-must-never-be-logged"


class _Sess:
    def get(self, url: str, headers: Any = None) -> Any:  # pragma: no cover
        raise AssertionError("no network in these tests")


def _auth0_client() -> VWEUClient:
    """A client holding a real auth0 token set — the browser-sign-in shape.

    The ``auth0`` branch in ``_refresh_tokens`` is brand-agnostic; #2928 is its
    Audi instance, and VWEUClient is the proven offline harness for it.
    """
    c = VWEUClient(_Sess(), "u@t.de", "pw")
    c._tokens = TokenSet(
        access_token="STALE_BEARER",
        refresh_token=_REFRESH_TOKEN,
        id_token="id",
        expires_at=0.0,
        strategy="auth0",
    )
    return c


def _make_refresh_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raise(self: Any, refresh_token: str, *, id_token: str = "") -> TokenSet:
        raise TokenRefreshRetryError(_REFUSAL)

    monkeypatch.setattr(_auth0.Auth0Grant, "refresh", _raise)


def _make_refresh_succeed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ok(self: Any, refresh_token: str, *, id_token: str = "") -> TokenSet:
        return TokenSet(
            access_token="NEW_BEARER",
            refresh_token=_REFRESH_TOKEN,
            id_token="id",
            expires_at=0.0,
            strategy="auth0",
        )

    monkeypatch.setattr(_auth0.Auth0Grant, "refresh", _ok)


# ── the line that has to exist ─────────────────────────────────────────────


def test_the_transient_refusal_is_logged_at_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The headline: the refusal now says why, at WARNING, which HA shows without
    debug logging. Before the fix this branch raised and logged nothing."""
    _make_refresh_raise(monkeypatch)
    c = _auth0_client()

    with caplog.at_level(logging.WARNING, logger=_MODULE):
        with pytest.raises(TokenRefreshRetryError):
            asyncio.run(c._refresh_tokens(stale_access_token="STALE_BEARER"))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings, "the refusal is invisible — exactly what #2928 reported"
    text = warnings[0].getMessage()
    assert "refused" in text
    assert "HTTP 400 invalid_client" in text, (
        "the status and error code are the reason the owner needs to see"
    )


def test_the_token_is_never_in_the_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Secret discipline: the reason is logged, the refresh token is not."""
    _make_refresh_raise(monkeypatch)
    c = _auth0_client()

    with caplog.at_level(logging.DEBUG, logger=_MODULE):
        with pytest.raises(TokenRefreshRetryError):
            asyncio.run(c._refresh_tokens(stale_access_token="STALE_BEARER"))

    for r in caplog.records:
        assert _REFRESH_TOKEN not in r.getMessage()


def test_it_does_not_repeat_on_every_poll(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#1866 is the precedent: a refusal that shouts every poll reads as a runaway
    loop. Three refusals in one window (the budget is 3) — one WARNING, not three."""
    _make_refresh_raise(monkeypatch)
    c = _auth0_client()

    with caplog.at_level(logging.WARNING, logger=_MODULE):
        async def _three() -> None:
            for _ in range(_base._REFRESH_MAX_PER_HOUR):
                with pytest.raises(TokenRefreshRetryError):
                    await c._refresh_tokens(stale_access_token="STALE_BEARER")

        asyncio.run(_three())

    refusal_warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "refused" in r.getMessage()
    ]
    assert len(refusal_warnings) == 1, (
        f"the refusal shouted {len(refusal_warnings)} times"
    )


def test_a_later_episode_is_news_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The flag clears the moment a refresh succeeds, so a car that recovers and
    then is refused again reports the second episode too."""
    _make_refresh_raise(monkeypatch)
    c = _auth0_client()

    with pytest.raises(TokenRefreshRetryError):
        asyncio.run(c._refresh_tokens(stale_access_token="STALE_BEARER"))
    assert c._refresh_reason_reported is True

    # the refresh succeeds on a later poll: the episode is over. The
    # stale_access_token must equal the current bearer, or the #1078
    # single-flight guard short-circuits before the refresh runs.
    _make_refresh_succeed(monkeypatch)
    asyncio.run(c._refresh_tokens(stale_access_token="STALE_BEARER"))
    assert c._tokens.access_token == "NEW_BEARER"
    assert c._refresh_reason_reported is False, (
        "a successful refresh must end the episode via _notify_tokens_changed"
    )

    # and a fresh refusal after that is news again (current bearer is now NEW)
    _make_refresh_raise(monkeypatch)
    with pytest.raises(TokenRefreshRetryError):
        asyncio.run(c._refresh_tokens(stale_access_token="NEW_BEARER"))
    assert c._refresh_reason_reported is True


def test_a_dead_refresh_token_path_is_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hard-reject path (invalid_grant → AuthenticationError → reauth) keeps
    its own WARNING inside refresh() and must still propagate. This fix only adds
    a line on the transient sibling; it does not catch AuthenticationError."""
    from custom_components.vag_connect.cariad.exceptions import AuthenticationError

    async def _reauth(self: Any, refresh_token: str, *, id_token: str = "") -> TokenSet:
        raise AuthenticationError("Auth0 refresh rejected: HTTP 403 invalid_grant")

    monkeypatch.setattr(_auth0.Auth0Grant, "refresh", _reauth)
    c = _auth0_client()

    with pytest.raises(AuthenticationError):
        asyncio.run(c._refresh_tokens(stale_access_token="STALE_BEARER"))
    # the transient flag is for the retry path only; a reauth is not an episode
    assert c._refresh_reason_reported is False
