# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#465 — the EU Data Act login now starts at the portal's brand-login servlet.

Since the 2026-12 portal "IDK 2.0" migration the servlet routes each brand to the
right identity provider (migrated brands → group.identity.vwgroup.io with a
``login_nonce`` cookie the callback checks; the rest → identity.vwgroup.io). These
tests cover the new entry: the servlet request, extracting + validating the
authorize URL, the migrated host being a login host, and the credential-POST
host guard. The downstream classification/flow is covered elsewhere (those
modules force the self-built fallback via ``force_servlet_fallback``).
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlencode

import pytest

from custom_components.vag_connect.cariad.auth import _eu_data_act
from custom_components.vag_connect.cariad.auth._eu_data_act import (
    EUDataActConnector,
    _authorize_url_from_redirect,
    _require_idp_post_host,
)

_OLD = _eu_data_act._IDENTITY_BASE  # https://identity.vwgroup.io
_NEW = _eu_data_act._IDENTITY_NEW_BASE  # https://group.identity.vwgroup.io
_PORTAL = _eu_data_act._PORTAL_BASE
_OLD_AUTHORIZE = f"{_OLD}/oidc/v1/authorize?client_id=x&state=de__de__AUDI"
_NEW_AUTHORIZE = f"{_NEW}/authorize?client_id=x&nonce=abc&state=opaque"


class _Resp:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        url: str = "https://portal.invalid/",
        html: str = "",
        raise_exc: BaseException | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.url = url
        self._html = html
        self._raise = raise_exc

    async def __aenter__(self) -> "_Resp":
        if self._raise is not None:
            raise self._raise
        return self

    async def __aexit__(self, *_a: Any) -> bool:
        return False

    async def text(self, errors: str | None = None) -> str:
        return self._html


class _Session:
    """Routes requests to canned responses and records what it was asked."""

    closed = False

    def __init__(self, routes: list[tuple[Any, Any]]) -> None:
        self._routes = routes
        self.gets: list[dict[str, Any]] = []
        self.posts: list[dict[str, Any]] = []

    def get(self, url: str, **kw: Any) -> Any:
        self.gets.append({"url": url, "kw": kw})
        return self._match(url)

    def post(self, url: str, **kw: Any) -> Any:
        self.posts.append({"url": url, "kw": kw})
        return self._match(url)

    def _match(self, url: str) -> Any:
        for pred, resp in self._routes:
            if pred(url):
                return resp(url) if callable(resp) else resp
        raise AssertionError(f"no route for {url}")


# ── the migrated host is a login host ─────────────────────────────────────────

def test_the_migrated_identity_host_is_a_login_host() -> None:
    """Without this the redirect-follow would refuse the whole migrated chain."""
    from urllib.parse import urlparse

    new_host = (urlparse(_NEW).netloc or "").lower()
    assert _eu_data_act._is_login_host(new_host)
    assert new_host in _eu_data_act._IDENTITY_HOSTS
    assert new_host in _eu_data_act._LOGIN_HOSTS


# ── _authorize_url_from_redirect ──────────────────────────────────────────────

def test_a_direct_old_host_authorize_is_accepted() -> None:
    assert _authorize_url_from_redirect(_OLD_AUTHORIZE) == _OLD_AUTHORIZE


def test_a_direct_migrated_host_authorize_is_accepted() -> None:
    assert _authorize_url_from_redirect(_NEW_AUTHORIZE) == _NEW_AUTHORIZE


def test_a_portal_forwarder_is_unwrapped() -> None:
    """The servlet may 302 to its own redirect.html?redirect=<authorize>."""
    fwd = f"{_PORTAL}/content/euda/redirect.html?{urlencode({'redirect': _NEW_AUTHORIZE})}"
    assert _authorize_url_from_redirect(fwd) == _NEW_AUTHORIZE


def test_an_off_host_target_is_refused() -> None:
    assert _authorize_url_from_redirect("https://evil.example/authorize") is None


def test_a_non_tls_target_is_refused() -> None:
    assert _authorize_url_from_redirect("http://identity.vwgroup.io/oidc/v1/authorize") is None


def test_a_target_with_userinfo_is_refused() -> None:
    assert (
        _authorize_url_from_redirect("https://u:p@identity.vwgroup.io/oidc/v1/authorize")
        is None
    )


def test_an_empty_location_is_refused() -> None:
    assert _authorize_url_from_redirect("") is None


# ── _require_idp_post_host (F4: the password only ever goes to the IdP) ────────

def test_a_credential_post_to_the_old_idp_is_allowed() -> None:
    _require_idp_post_host(f"{_OLD}/signin-service/v1/xxx@apps_vw-dilab_com/login/authenticate")


def test_a_credential_post_to_the_migrated_idp_is_allowed() -> None:
    _require_idp_post_host(f"{_NEW}/u/login")


def test_a_credential_post_to_the_portal_is_refused() -> None:
    with pytest.raises(_eu_data_act.AuthenticationError):
        _require_idp_post_host(f"{_PORTAL}/services/callbacklogin")


def test_a_credential_post_over_plain_http_is_refused() -> None:
    with pytest.raises(_eu_data_act.AuthenticationError):
        _require_idp_post_host("http://identity.vwgroup.io/u/login")


# ── _portal_authorize_url ─────────────────────────────────────────────────────

def _conn(routes: list[tuple[Any, Any]], brand: str = "audi") -> tuple[EUDataActConnector, _Session]:
    sess = _Session(routes)
    conn = EUDataActConnector(sess, brand=brand)  # type: ignore[arg-type]
    return conn, sess


def test_portal_authorize_url_returns_the_servlet_authorize_and_sends_method_login() -> None:
    is_servlet = lambda u: _eu_data_act._AUTH_START_PATH in u
    conn, sess = _conn(
        [(is_servlet, _Resp(status=302, headers={"Location": _NEW_AUTHORIZE}))]
    )
    out = asyncio.run(conn._portal_authorize_url({"User-Agent": "x"}))
    assert out == _NEW_AUTHORIZE
    # the servlet was asked with brand=<ENUM>&method=login and redirects OFF
    assert len(sess.gets) == 1
    asked = sess.gets[0]
    assert "brand=AUDI" in asked["url"] and "method=login" in asked["url"]
    assert asked["kw"].get("allow_redirects") is False


def test_portal_authorize_url_is_none_when_the_servlet_does_not_redirect() -> None:
    is_servlet = lambda u: _eu_data_act._AUTH_START_PATH in u
    conn, _sess = _conn([(is_servlet, _Resp(status=200, headers={}))])
    assert asyncio.run(conn._portal_authorize_url({"User-Agent": "x"})) is None


def test_portal_authorize_url_is_none_on_a_network_error() -> None:
    is_servlet = lambda u: _eu_data_act._AUTH_START_PATH in u
    conn, _sess = _conn(
        [(is_servlet, _Resp(raise_exc=TimeoutError("slow portal")))]
    )
    assert asyncio.run(conn._portal_authorize_url({"User-Agent": "x"})) is None


# ── entry wiring: _login_impl fetches the SERVLET authorize, not the self-built ──

def test_login_impl_uses_the_servlet_authorize_url() -> None:
    """The servlet path is primary: _login_impl must GET the servlet-issued
    authorize URL and NEVER the self-built one. The sign-in page is left
    unparseable on purpose so the flow raises early — we assert the entry, not
    the downstream classification (covered elsewhere)."""
    is_servlet = lambda u: _eu_data_act._AUTH_START_PATH in u
    is_new_authorize = lambda u: u == _NEW_AUTHORIZE
    is_self_built = lambda u: u.startswith(_eu_data_act._AUTHORIZE_URL)
    conn, sess = _conn(
        [
            (is_servlet, _Resp(status=302, headers={"Location": _NEW_AUTHORIZE})),
            (is_new_authorize, _Resp(status=200, url=f"{_NEW}/u/login", html="<html>no form</html>")),
            # A self-built authorize GET would hit this and fail the test loudly.
            (is_self_built, _Resp(status=200, url=_OLD, html="<html/>")),
        ]
    )
    with pytest.raises(_eu_data_act.PortalInteractionRequiredError):
        asyncio.run(conn._login_impl("user@example.com", "secret"))
    fetched = [g["url"] for g in sess.gets]
    assert any(is_new_authorize(u) for u in fetched), "servlet authorize was not used"
    assert not any(is_self_built(u) for u in fetched), "fell back to the self-built URL"
