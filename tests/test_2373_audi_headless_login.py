# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2373 — Audi headless credential sign-in (e-mail + password, no browser).

The browser step makes the owner fetch the authorization code by hand; this
driver fetches it for them by driving the Auth0 Universal Login page, then hands
the code to the SAME ``Auth0Grant.exchange_code``. It is additive: a captcha or
any wall it cannot clear falls back to the browser paste step, which has neither.

LIVE-VERIFIED once end to end on a real Audi account on 2026-12-10 (no browser,
no captcha, attestation-free exchange, same token the browser path yields).
These tests pin the mechanics against mocked HTTP hops — the combined /u/login
POST (not Porsche's identifier-first split), ACUL-context captcha detection (not
the ever-present keyword), the passkey decline, and that the password and e-mail
never reach a log.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs

import pytest

from custom_components.vag_connect import config_flow as cf
from custom_components.vag_connect.cariad.auth import _auth0 as a0
from custom_components.vag_connect.cariad.exceptions import (
    AuthenticationError,
    TokenRefreshRetryError,
)
from custom_components.vag_connect.cariad.models import TokenSet
from custom_components.vag_connect.const import CONF_PASSWORD, CONF_USERNAME

CALLBACK = "http://localhost:8080/myaudi-callback"
BASE = "https://group.identity.vwgroup.io"
AUTHZ = f"{BASE}/authorize?client_id=public&redirect_uri=x&state=ST"
EMAIL = "owner@example.invalid"
# A password distinctive enough to grep a log for.
PW = "correct-horse-battery-SECRET-7f3a"


def _audi_route() -> Any:
    return next(r for r in a0.routes_for("audi") if r.catchable)


def _acul(obj: dict[str, Any]) -> str:
    """A login page carrying an ACUL/transaction blob as Auth0 embeds it."""
    blob = base64.b64encode(json.dumps(obj).encode()).decode()
    return (
        "<html><head><title>Sign in</title></head><body>"
        # every real ULP page mentions captcha in its JS — a keyword, not a wall
        "<script>var hasCaptcha=false;/* captcha challenge robot */"
        f'window.__acul=atob("{blob}")</script></body></html>'
    )


def _seq_session(steps: list[tuple[int, str, str]]) -> MagicMock:
    """A session whose successive ``request`` calls return the given
    ``(status, Location, body)`` hops. Records (method, url, data) per call."""
    calls = iter(steps)
    record: list[tuple[str, str, Any]] = []

    def _request(method: str, url: str, **kw: Any) -> Any:
        record.append((method, url, kw.get("data")))
        status, loc, body = next(calls)
        resp = AsyncMock()
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)
        resp.status = status
        resp.headers = {"Location": loc}
        resp.text = AsyncMock(return_value=body)
        return resp

    session = MagicMock()
    session.request = MagicMock(side_effect=_request)
    session.record = record
    return session


@pytest.fixture(autouse=True)
def _no_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    """The driver sleeps 2.5s after the credential POST; don't wait in tests."""
    monkeypatch.setattr(a0.asyncio, "sleep", AsyncMock())


def _login(session: Any, **kw: Any) -> str:
    drv = a0.Auth0HeadlessLogin(session, brand="audi")
    return asyncio.run(
        drv.login(AUTHZ, _audi_route(), email=EMAIL, password=PW, **kw)
    )


# --- the combined login screen, end to end -------------------------------

_HAPPY = [
    (302, f"{BASE}/u/login?state=ST", ""),                        # GET /authorize
    (200, "", _acul({"screen": {"name": "login"}})),              # render the screen
    (302, f"{BASE}/authorize/resume?state=ST", ""),               # POST /u/login
    (302, "https://identity.vwgroup.io/continue?x=1", ""),        # resume hop 1
    (302, f"{CALLBACK}?code=HEADLESS_OK&state=ST", ""),           # hop 2 -> callback
]


class TestDriver:
    def test_combined_login_reaches_the_callback_code(self) -> None:
        assert _login(_seq_session(list(_HAPPY))) == "HEADLESS_OK"

    def test_login_posts_the_combined_shape_not_identifier_first(self) -> None:
        """VW-Group uses ONE POST with e-mail + password; the identifier-first
        split makes the resume reject the login. Pin the posted fields."""
        session = _seq_session(list(_HAPPY))
        _login(session)
        posts = [r for r in session.record
                 if r[0] == "POST" and "/u/login" in r[1]]
        assert len(posts) == 1, "exactly one credential POST, not a split pair"
        body = parse_qs(posts[0][2])
        assert body["username"] == [EMAIL]
        assert body["password"] == [PW]
        assert body["action"] == ["default"]
        assert body["js-available"] == ["true"]
        # never the identifier-first endpoint
        assert all("/u/login/identifier" not in r[1] for r in session.record)

    def test_existing_sso_session_short_circuits(self) -> None:
        """If /authorize answers with the code (a live SSO cookie), no form."""
        session = _seq_session([(302, f"{CALLBACK}?code=SSO&state=ST", "")])
        assert _login(session) == "SSO"

    def test_wrong_credentials_raise_authentication_error(self) -> None:
        steps = [
            (302, f"{BASE}/u/login?state=ST", ""),
            (200, "", _acul({"screen": {"name": "login"}})),
            (400, "", _acul({"screen": {"name": "login"}})),   # POST rejected
        ]
        with pytest.raises(AuthenticationError):
            _login(_seq_session(steps))

    def test_identifier_first_screen_falls_back(self) -> None:
        """If the tenant ever serves the split screen, the headless driver bows
        out (Unavailable) so the browser step — the proven path — takes over."""
        steps = [
            (302, f"{BASE}/u/login/identifier?state=ST", ""),
            (200, "", _acul({"screen": {"name": "login-id"}})),
        ]
        with pytest.raises(a0.Auth0HeadlessUnavailable):
            _login(_seq_session(steps))

    def test_real_captcha_at_the_screen_raises(self) -> None:
        steps = [
            (302, f"{BASE}/u/login?state=ST", ""),
            (200, "", _acul({"screen": {
                "name": "login", "captcha": {"image": "/c.png"}}})),
        ]
        with pytest.raises(a0.Auth0CaptchaRequired):
            _login(_seq_session(steps))

    def test_passkey_enrollment_is_declined_and_resumed(self) -> None:
        steps = [
            (302, f"{BASE}/u/login?state=ST", ""),
            (200, "", _acul({"screen": {"name": "login"}})),
            (302, f"{BASE}/authorize/resume?state=ST", ""),     # POST login
            (200, "", _acul({"screen": {"name": "passkey-enrollment"},
                             "transaction": {"state": "TX"}})),  # passkey screen
            (302, f"{BASE}/authorize/resume?state=ST2", ""),    # POST abort
            (302, f"{CALLBACK}?code=PK_OK&state=ST", ""),       # -> callback
        ]
        session = _seq_session(steps)
        assert _login(session) == "PK_OK"
        aborts = [r for r in session.record
                  if r[0] == "POST" and "abort-passkey-enrollment" in str(r[2])]
        assert len(aborts) == 1

    def test_network_failure_is_transient(self) -> None:
        session = MagicMock()
        session.request = MagicMock(side_effect=OSError("boom"))
        with pytest.raises(TokenRefreshRetryError):
            _login(session)

    def test_password_and_email_never_reach_a_log(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="custom_components.vag_connect")
        _login(_seq_session(list(_HAPPY)))
        assert PW not in caplog.text
        assert EMAIL not in caplog.text
        # the code is returned, not logged
        assert "HEADLESS_OK" not in caplog.text


# --- the pure ACUL helpers -------------------------------------------------

class TestAculHelpers:
    def test_captcha_keyword_alone_is_not_a_captcha(self) -> None:
        """The ULP JS always says "captcha"; only the ACUL context counts."""
        body = _acul({"screen": {"name": "login"}})
        assert "captcha" in body.lower()
        assert a0._acul_captcha_present(body) is False

    def test_acul_context_captcha_is_a_captcha(self) -> None:
        body = _acul({"screen": {"name": "login",
                                 "captcha": {"provider": "arkose"}}})
        assert a0._acul_captcha_present(body) is True

    def test_screen_name_prefers_context_then_path(self) -> None:
        body = _acul({"screen": {"name": "passkey-enrollment"}})
        assert a0._acul_screen_name(f"{BASE}/u/login", body) == "passkey-enrollment"
        # no context -> fall back to the /u/<name> path segment
        assert a0._acul_screen_name(f"{BASE}/u/login/identifier?x=1", "") == "login"

    def test_code_in_matches_the_callback_path_only(self) -> None:
        assert a0._code_in(f"{CALLBACK}?code=Z&state=x", CALLBACK) == "Z"
        assert a0._code_in("https://evil.example/cb?code=Z", CALLBACK) is None
        assert a0._code_in(f"{CALLBACK}?error=denied", CALLBACK) is None


# --- the config-flow step --------------------------------------------------

def _flow() -> Any:
    flow = cf.VagConnectConfigFlow()
    flow.hass = SimpleNamespace(  # type: ignore[assignment]
        config=SimpleNamespace(language="da", country="DK",
                               path=lambda *p: "/".join(p)),
    )
    flow.context = {}  # type: ignore[assignment]
    flow._auth0_brand = "audi"
    return flow


def _patch_login(monkeypatch: pytest.MonkeyPatch, *,
                 code: str | None = None, raise_: Exception | None = None) -> None:
    async def _fake(self: Any, authz: str, route: Any, *,
                    email: str, password: str) -> str:
        if raise_ is not None:
            raise raise_
        assert code is not None
        return code

    monkeypatch.setattr(a0.Auth0HeadlessLogin, "login", _fake)


@pytest.mark.asyncio
async def test_step_success_exchanges_and_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flow = _flow()
    _patch_login(monkeypatch, code="the-code")
    seen: list[tuple[str, str]] = []

    async def _exchange(self: Any, route: Any, code: str, verifier: str) -> TokenSet:
        seen.append((code, verifier))
        return TokenSet(access_token="A0", refresh_token="R0",
                        id_token="idt", expires_at=1.7e9, strategy="auth0")

    async def _finish(self: Any) -> dict[str, Any]:
        return {"type": "create_entry", "tokens": self._auth0_tokens}

    monkeypatch.setattr(a0.Auth0Grant, "exchange_code", _exchange)
    monkeypatch.setattr(cf.VagConnectConfigFlow, "_finish_auth0", _finish)

    result = await flow.async_step_audi_headless(
        {CONF_USERNAME: EMAIL, CONF_PASSWORD: PW}
    )
    assert result["type"] == "create_entry"
    assert seen == [("the-code", flow._auth0_verifier)]
    assert flow._auth0_tokens.strategy == "auth0"


@pytest.mark.asyncio
async def test_step_captcha_falls_back_to_the_browser_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flow = _flow()
    _patch_login(monkeypatch, raise_=a0.Auth0CaptchaRequired("captcha"))
    result = await flow.async_step_audi_headless(
        {CONF_USERNAME: EMAIL, CONF_PASSWORD: PW}
    )
    assert result["type"] == "form"
    assert result["step_id"] == "auth0"


@pytest.mark.asyncio
async def test_step_wrong_password_stays_with_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flow = _flow()
    _patch_login(monkeypatch, raise_=AuthenticationError("nope"))
    before = flow._auth0_state  # armed on first entry
    result = await flow.async_step_audi_headless(
        {CONF_USERNAME: EMAIL, CONF_PASSWORD: PW}
    )
    assert result["type"] == "form"
    assert result["step_id"] == "audi_headless"
    assert result["errors"] == {"base": "invalid_credentials"}
    # the spent attempt is re-armed for the retry
    assert flow._auth0_state != before


@pytest.mark.asyncio
async def test_step_network_error_is_cannot_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flow = _flow()
    _patch_login(monkeypatch, raise_=TokenRefreshRetryError("net"))
    result = await flow.async_step_audi_headless(
        {CONF_USERNAME: EMAIL, CONF_PASSWORD: PW}
    )
    assert result["type"] == "form"
    assert result["step_id"] == "audi_headless"
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.asyncio
async def test_step_first_render_has_no_error_and_arms_the_attempt() -> None:
    flow = _flow()
    result = await flow.async_step_audi_headless(None)
    assert result["type"] == "form"
    assert result["step_id"] == "audi_headless"
    assert result["errors"] == {}
    assert flow._auth0_url and flow._auth0_route is not None
