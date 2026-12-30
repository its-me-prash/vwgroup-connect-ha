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


def test_a_malformed_location_is_refused_not_raised() -> None:
    # #465 crosscheck — a malformed, portal-controlled Location (invalid IPv6
    # host) makes urljoin/urlparse raise ValueError. The validator must degrade
    # to None (caller falls back), never let the ValueError escape the login.
    assert _authorize_url_from_redirect("https://[invalid") is None
    # also when the portal forwarder's ?redirect= target is the malformed one
    assert _authorize_url_from_redirect(f"{_PORTAL}/x?redirect=https://[bad") is None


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
    def is_servlet(u: str) -> bool:
        return _eu_data_act._AUTH_START_PATH in u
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
    def is_servlet(u: str) -> bool:
        return _eu_data_act._AUTH_START_PATH in u
    conn, _sess = _conn([(is_servlet, _Resp(status=200, headers={}))])
    assert asyncio.run(conn._portal_authorize_url({"User-Agent": "x"})) is None


def test_portal_authorize_url_is_none_on_a_network_error_for_an_unmigrated_brand() -> None:
    # A non-migrated brand's self-built URL still works, so a transient servlet
    # failure degrades to None and the caller falls back. (#2890 moved VW into
    # the migrated set, so this uses an unmigrated brand — CUPRA.)
    def is_servlet(u: str) -> bool:
        return _eu_data_act._AUTH_START_PATH in u
    conn, _sess = _conn(
        [(is_servlet, _Resp(raise_exc=TimeoutError("slow portal")))], brand="cupra"
    )
    assert asyncio.run(conn._portal_authorize_url({"User-Agent": "x"})) is None


def test_portal_authorize_url_raises_transient_on_a_network_error_for_a_migrated_brand() -> None:
    # #465 crosscheck — a migrated brand cannot complete via the self-built URL
    # (no login_nonce), so swallowing a servlet timeout into None sent it down a
    # doomed login that raised a permanent-looking error. It must surface as the
    # transient it is (UpstreamUnavailableError → retried, not error-reported).
    def is_servlet(u: str) -> bool:
        return _eu_data_act._AUTH_START_PATH in u
    for brand in ("audi", "skoda", "bentley", "volkswagen", "volkswagen_commercial"):
        conn, _sess = _conn(
            [(is_servlet, _Resp(raise_exc=TimeoutError("slow portal")))], brand=brand
        )
        with pytest.raises(_eu_data_act.UpstreamUnavailableError):
            asyncio.run(conn._portal_authorize_url({"User-Agent": "x"}))


def test_portal_authorize_url_raises_transient_on_a_5xx_for_a_migrated_brand() -> None:
    # #2890 companion to the timeout case above: the servlet answers, but with a
    # 5xx. The non-redirect fallback would send a migrated brand to the self-built
    # old-host URL its callback refuses (login reports OK, then 401), so a 5xx must
    # surface as the transient outage it is (UpstreamUnavailableError → retried).
    def is_servlet(u: str) -> bool:
        return _eu_data_act._AUTH_START_PATH in u
    for brand in ("audi", "skoda", "bentley", "volkswagen", "volkswagen_commercial"):
        for status in (500, 502, 503):
            conn, _sess = _conn([(is_servlet, _Resp(status=status, headers={}))], brand=brand)
            with pytest.raises(_eu_data_act.UpstreamUnavailableError):
                asyncio.run(conn._portal_authorize_url({"User-Agent": "x"}))


def test_portal_authorize_url_is_none_on_a_5xx_for_an_unmigrated_brand() -> None:
    # A non-migrated brand's self-built URL still works, so a 5xx degrades to None
    # and the caller falls back — same contract as the network-error case.
    def is_servlet(u: str) -> bool:
        return _eu_data_act._AUTH_START_PATH in u
    conn, _sess = _conn([(is_servlet, _Resp(status=503, headers={}))], brand="cupra")
    assert asyncio.run(conn._portal_authorize_url({"User-Agent": "x"})) is None


def test_portal_authorize_url_falls_back_on_a_non_5xx_non_redirect_for_a_migrated_brand() -> None:
    # Scoping: only a server error retries. A 403/404 is a genuine portal state,
    # not a transient outage, so a migrated brand still falls through to the
    # fallback (and the caller then surfaces the portal-interaction repair).
    def is_servlet(u: str) -> bool:
        return _eu_data_act._AUTH_START_PATH in u
    for status in (403, 404):
        conn, _sess = _conn([(is_servlet, _Resp(status=status, headers={}))], brand="audi")
        assert asyncio.run(conn._portal_authorize_url({"User-Agent": "x"})) is None


def test_2890_volkswagen_brands_are_migrated() -> None:
    # #2890 — VW and VW Commercial Vehicles joined the group.identity migration
    # around 2026-12-27, so they must take the servlet-first path like the other
    # migrated brands; otherwise a transient servlet failure falls back to the
    # old-host self-built URL, which the migrated callback refuses (login reports
    # OK, then every call is 401).
    assert "volkswagen" in _eu_data_act._MIGRATED_BRANDS
    assert "volkswagen_commercial" in _eu_data_act._MIGRATED_BRANDS


# ── entry wiring: _login_impl fetches the SERVLET authorize, not the self-built ──

def test_login_impl_uses_the_servlet_authorize_url() -> None:
    """The servlet path is primary: _login_impl must GET the servlet-issued
    authorize URL and NEVER the self-built one. The sign-in page is left
    unparseable on purpose so the flow raises early — we assert the entry, not
    the downstream classification (covered elsewhere)."""
    def is_servlet(u: str) -> bool:
        return _eu_data_act._AUTH_START_PATH in u
    def is_new_authorize(u: str) -> bool:
        return u == _NEW_AUTHORIZE
    def is_self_built(u: str) -> bool:
        return u.startswith(_eu_data_act._AUTHORIZE_URL)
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


def test_the_email_identifier_step_refuses_an_off_host_post() -> None:
    """#465 crosscheck — the two-step sign-in's e-mail (identifier) POST must be
    host-guarded like the password step. A sign-in page whose step-1 form posts
    off the identity host must raise AuthenticationError BEFORE the e-mail is
    sent anywhere."""
    def is_servlet(u: str) -> bool:
        return _eu_data_act._AUTH_START_PATH in u
    def is_new_authorize(u: str) -> bool:
        return u == _NEW_AUTHORIZE
    signin = f"{_NEW}/u/login"
    # a two-step page (has ``hmac``, no password field) whose form posts off-host
    two_step_offhost = (
        '<form action="https://evil.example/steal">'
        '<input name="hmac" value="tok"><input name="email"></form>'
    )
    conn, sess = _conn(
        [
            (is_servlet, _Resp(status=302, headers={"Location": _NEW_AUTHORIZE})),
            (is_new_authorize, _Resp(status=200, url=signin, html=two_step_offhost)),
        ]
    )
    with pytest.raises(_eu_data_act.AuthenticationError):
        asyncio.run(conn._login_impl("user@example.com", "secret"))
    # the e-mail was never POSTed to the off-host target
    assert not any("evil.example" in p["url"] for p in sess.posts)
