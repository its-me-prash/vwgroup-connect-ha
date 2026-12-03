# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""VAG IDK authentication — PKCE/OAuth2 for VW EU, Audi, Škoda, SEAT, CUPRA.

Clean-room implementation of the standard PKCE flow documented in:
  IETF RFC 7636 — Proof Key for Code Exchange
  https://identity.vwgroup.io/.well-known/openid-configuration

No code copied from any GPL project. Auth flow discovered through
publicly available open-source research (see docs/research/VAG_GROUP_ECOSYSTEM.md).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import time
import uuid
from collections.abc import Iterable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlparse, urlunparse


from aiohttp import (
    ClientSession,
    ClientTimeout,
    InvalidURL,
    NonHttpUrlRedirectClientError,
)

from ._auth_config_resolver import AuthConfigResolver
from ..exceptions import (
    AuthenticationError,
    EmailTwoFactorRequiredError,
    EuropeAttestationError,
    MarketingConsentError,
    NorthAmericaAttestationError,
    TermsAndConditionsError,
    TwoFactorRequiredError,
    RateLimitError,
    TokenExpiredError,
    TokenRefreshRetryError,
    UpstreamUnavailableError,
)
from ..models import BrandConfig, TokenSet
from .._util import (
    host_in_domains, is_https_on_domains, oauth_error_code, oauth_error_label,
    skoda_app_identity_headers,
)

_LOGGER = logging.getLogger(__name__)


_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _safe_url(url: str) -> str:
    """Host+path of *url* with the query AND fragment STRIPPED and any UUID-shaped
    PATH segment masked.

    The OIDC hops on this legacy path carry ``code`` (the authorization JWT),
    ``user_id`` (a real account UUID), ``relayState`` and — on hybrid flows —
    ``access_token``/``id_token`` in the **query or fragment**, AND the consent
    page carries the account UUID as a **path** segment
    (``/signin-service/v1/consent/users/<uuid>/…``). Truncating the URL to N chars
    hides none of it. So: keep only host+path, drop the fragment, and mask UUID
    path segments — the redirect trace stays readable, the secrets never reach a
    pasted debug log. (#1340/#1355 @cyrano330)
    """
    try:
        p = urlparse(url)
        return _UUID_RE.sub("<uuid>", f"{p.netloc}{p.path}") or "<empty-url>"
    except Exception:  # noqa: BLE001
        return "<unparseable-url>"


def _field_names_digest(names: Iterable[str], *, limit: int = 8, width: int = 32) -> str:
    """Field NAMES only, capped — never values (#1712).

    The names identify which login variant was served (``sessionDataKey`` is not
    ``_csrf``); the values are the CSRF token and the hmac. This goes into an
    exception message that reporters paste into public issues verbatim, so it is
    bounded on purpose: a JS-rendered page can carry hundreds of inputs with long
    generated names, and an unbounded list would push the useful part of the line
    out of view.
    """
    ordered = sorted(set(names))
    if not ordered:
        return "(none)"
    shown = [n[:width] for n in ordered[:limit]]
    rest = len(ordered) - len(shown)
    return ", ".join(shown) + (f" (+{rest} more)" if rest > 0 else "")


def _token_exchange_detail(status: int, body: str) -> str:
    """Token-exchange failure text, with the OAuth error code when it has one.

    A bare "HTTP 400" does not say whether the client id is wrong, the code was
    already spent, the account lacks authorization or the method is refused; the
    code does (#1712). The reader is shared — see ``oauth_error_code``.
    """
    code = oauth_error_code(body)
    base = f"Token exchange failed HTTP {status} (body {len(body)} chars)"
    return f"{base} — {code}" if code else base


# #1712 — the OAuth error the CARIAD BFF token endpoint answers when the
# assertion headers do not satisfy it. Lower-case because ``oauth_error_code``
# returns the backend's own casing and this is compared case-insensitively;
# it is the one SPACED value in the archive (see ``safe_error_token``).
# Matches the 5-header variant the production path sends (HTTP 400). The
# attestation watcher (.github/workflows/vw-eu-attestation-watcher.yml) also
# knows an 8-header variant answered with HTTP 403 and plain
# ``invalid assertion``; no production call path sends that today, so it is
# not matched here — whoever switches to the 8-header set must widen both the
# status gate and this marker.
_EU_ATTESTATION_ERROR = "invalid assertion headers"

_AUTH_TIMEOUT = ClientTimeout(total=30)  # per-request timeout for auth flows
# v2.12.4 (#438) — token-endpoint statuses that mean "VW backend is having a
# bad moment", not "your refresh token is dead". A 5xx here is transient
# (gateway/Azure-WAF flakiness during the 2026 outage) → raise
# UpstreamUnavailableError so the coordinator tolerates it instead of
# triggering reauth. (400 still means a genuinely rejected refresh token.)
_TRANSIENT_TOKEN_STATUSES = (500, 502, 503, 504)

_IDK_BASE = "https://identity.vwgroup.io"
_SIGNIN_BASE = f"{_IDK_BASE}/signin-service/v1"
_AUTHORIZE_URL = f"{_IDK_BASE}/oidc/v1/authorize"

# ── CARIAD-BFF token endpoint (Audi + VW EU) ────────────────────────────────
# v2.5.4 (#313) — On 2026-05-28 VW shut down the legacy
# ``/login/v1/idk/token`` endpoint at the Azure Application Gateway WAF
# layer. Requests now return HTTP 403 from
# ``Microsoft-Azure-Application-Gateway/v2`` regardless of headers,
# query shape, or User-Agent. The replacement endpoint adopted by the
# official Volkswagen 3.63.2 + myAudi 5.5.1 APKs (and ported by
# evcc PR #30277 / volkswagencarnet PR #331 / ioBroker.vw-connect):
_CARIAD_TOKEN_URL = "https://emea.bff.cariad.digital/auth/v1/idk/oidc/token"

# #1012 — the value sent in the ``play_integrity_token`` field VW NA's con-veh
# token endpoint began requiring on 2026-07-30. VW checks presence, not that it
# is a genuine Play Integrity attestation (which cannot be minted off-device),
# so this placeholder is what the maintained third-party NA clients send too.
# The moment VW starts validating it, the exchange 401s again and this is the
# line to revisit — it is deliberately not a fabricated-looking real token.
_NA_PLAY_INTEGRITY_PLACEHOLDER = "unavailable"

# ── X-QMAuth signing for Audi + VW EU IDK token exchange ────────────────────
# v2.5.4 (#313) — Audi/VW EU's IDK token endpoint validates an
# ``x-qmauth`` HMAC-SHA256 header on both ``authorization_code`` and
# ``refresh_token`` grants. Values rotated upstream 2026-05-28 and
# captured by evcc PR #30292 (MIT) — cross-verified against
# arjenvrh/upstream (MIT) and upstream/ioBroker.vw-connect.
# Format: ``v1:<qmClientId>:<hmac_sha256(qmSecret, ts_hundred_seconds)>``
#
# v2.5.7 R2 — keep the PRIOR rotation pair as a fallback. ioBroker's
# pattern: try current first, then try prior on 4xx. Reduces blast
# radius when VW re-rotates while we wait for evcc/upstream to
# extract the new values via live testing. Phase 0 / Path 2.5 confirmed
# we cannot extract these from APK static analysis.
_QM_CLIENT_ID = "01da27b0"
_QM_SECRET = "1ab69925ac179aaa4e83abe671a9476d176418b85bd706f1436ca15be647989c"
_QM_PRIOR_CLIENT_ID = "c95f4fd2"  # pre-2026-05-28 rotation, evcc PR #30277 baseline
_QM_PRIOR_SECRET = "e47866378ef0658ce75d71007a809f34616b9635e2ec228245784c1f63e88d06"


def _calculate_x_qmauth(
    secret_hex: str | None = None,
    client_id: str | None = None,
    now: float | None = None,
) -> str:
    """Compute the ``x-qmauth`` header value.

    Python port of evcc PR #30292 (Go, MIT). The Audi/VW EU IDK token
    endpoint validates this header on both authorization-code and
    refresh-token grants. Time-bucket is 100-seconds (so the same value
    survives clock-skew up to ~100s between client and server).

    v2.5.6 (#313 follow-on) — secret + client_id are now caller-supplied
    so the ``AuthConfigResolver`` can inject APK-mined values. Defaults
    to the v2.5.4 hardcoded competitor-known constants when the caller
    omits them (e.g. unit tests).

    Args:
        secret_hex: 64-char hex HMAC secret. Defaults to ``_QM_SECRET``.
        client_id:  8-char hex client identifier. Defaults to ``_QM_CLIENT_ID``.
        now: Optional UNIX-epoch timestamp override (for tests). Default
            is ``time.time()`` at call time.

    Returns:
        Header value of the form ``v1:<clientId>:<hexHmac>``.
    """
    secret_hex = secret_hex or _QM_SECRET
    client_id = client_id or _QM_CLIENT_ID
    ts = int((now if now is not None else time.time()) / 100)
    secret_bytes = bytes.fromhex(secret_hex)
    sig = hmac.new(secret_bytes, str(ts).encode("ascii"), hashlib.sha256).hexdigest()
    return f"v1:{client_id}:{sig}"


def _cariad_token_headers(
    user_agent: str,
    *,
    qmauth_secret: str | None = None,
    qmauth_client_id: str | None = None,
    android_package_name: str = "de.myaudi.mobile.assistant",
    include_assertion: bool = False,
) -> dict[str, str]:
    """Return the header set for the CARIAD IDK token endpoint.

    v2.7.0b2 — DEFAULT FLIPPED to the 5-header set that
    upstream has used in production since 2026-05-28.
    Background: the v2.5.4 introduction of the 3-header assertion
    trio (``x-platform``, ``x-android-package-name``,
    ``x-assertion``) was a defensive "mimic the official app"
    measure based on early reverse engineering. We kept it as a
    superset on the theory that more headers = more
    anomaly-score-resilient.

    Reality (observed 2026-05-31): VW backend now validates the
    ``x-assertion`` value at the BFF layer. The dummy ``"0"``
    placeholder we (and iobroker.vw-connect 0.8.8 briefly) sent is
    rejected — the only valid value is a Google Play Integrity JWT
    signed by Google with VW's registered app fingerprint, which a
    Python integration cannot produce. So sending ``x-assertion: "0"``
    triggers the assertion check and fails; OMITTING the header
    entirely skips the check and the request passes.

    The 5-header set matches upstream v1.19.2+ which is
    confirmed working for many Audi users. v2.7.0b2 adopts it as
    default. Callers that need the 8-header superset (e.g. for
    future debugging) can pass ``include_assertion=True``.

    Per-brand details:
      - ``android_package_name`` is only relevant if
        ``include_assertion=True``. With the assertion trio absent,
        the package name is no longer transmitted to the backend.
      - ``user_agent`` + ``x-qmauth`` stay per-call.
    """
    headers = {
        "Content-Type":   "application/x-www-form-urlencoded",
        "Accept":         "application/json",
        "Accept-Charset": "utf-8",
        "User-Agent":     user_agent,
        "x-qmauth":       _calculate_x_qmauth(qmauth_secret, qmauth_client_id),
    }
    if include_assertion:
        headers.update({
            "x-platform":             "android",
            "x-android-package-name": android_package_name,
            "x-assertion":            "0",
        })
    return headers


class _CSRFParser(HTMLParser):
    """Minimal HTML parser — extracts hidden form fields from IDK login pages."""

    def __init__(self) -> None:
        super().__init__()
        self.fields: dict[str, str] = {}
        self.form_action: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag == "input" and attr.get("type") == "hidden":
            name = attr.get("name", "")
            value = attr.get("value", "")
            if name:
                self.fields[name] = value or ""
        if tag == "form" and not self.form_action:
            self.form_action = attr.get("action") or ""


def _pkce_pair() -> tuple[str, str]:
    """Generate a PKCE code_verifier + code_challenge (S256)."""
    verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def _extract_auth_code(location: str, redirect_uri: str) -> str | None:
    """Extract 'code' from a redirect-to-app URL.

    Tries query first (default for response_type=code), then fragment
    (default for response_type=code+id_token / hybrid). v1.26.3 fix.
    """
    return _extract_param_from_url(location, redirect_uri, "code")


def _extract_param_from_url(
    location: str, redirect_uri: str, param: str
) -> str | None:
    """Extract a named param from a redirect URL, checking query and fragment.

    For OIDC code-flow the params land in `?query`. For hybrid flow
    (response_type=code+id_token) they land in `#fragment`. v1.26.3.
    """
    prefix = redirect_uri.split("://")[0] + "://"
    if not location.startswith(prefix):
        return None
    parsed = urlparse(location)
    for source in (parsed.query, parsed.path.lstrip("?"), parsed.fragment):
        if not source:
            continue
        params = parse_qs(source)
        values = params.get(param)
        if values and values[0]:
            return values[0]
    return None


def _absolute_url(base: str, path: str) -> str:
    """Resolve a relative form action against the IDK base URL."""
    if path.startswith("http"):
        return path
    parsed = urlparse(base)
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def _make_absolute(base_url: str, location: str) -> str:
    """Resolve a Location header value to an absolute URL.

    Auth0 and other servers often return relative Location headers
    (e.g. '/v2/login/callback?...'). aiohttp requires absolute URLs.
    """
    if not location:
        return ""
    if location.startswith("http"):
        return location
    # Relative path — join with base
    parsed = urlparse(base_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    if location.startswith("/"):
        return base + location
    # Relative to current path directory
    from urllib.parse import urljoin
    return urljoin(base_url, location)


class IDKAuth:
    """Handles authentication against the VAG Identity Kit (IDK) server.

    Covers: VW EU, Audi, Škoda, SEAT, CUPRA. Also covers Volkswagen
    North America (US/CA) via per-instance URL overrides (see
    ``authorize_url_override`` / ``token_url_override`` /
    ``idk_base_override`` / ``signin_client_id_override``).

    Uses the caller's injected aiohttp.ClientSession — no requests dependency.
    """

    def __init__(
        self,
        session: ClientSession,
        brand: BrandConfig,
        *,
        authorize_url_override: str | None = None,
        token_url_override: str | None = None,
        idk_base_override: str | None = None,
        signin_client_id_override: str | None = None,
    ) -> None:
        """Construct an IDKAuth client.

        v2.3.0 (#269 roberttco) — VW NA support: the legacy default
        path uses ``identity.vwgroup.io`` for the EU IDP. VW NA users
        hit a different OAuth flow per matpoulin/CarConnectivity-
        connector-volkswagen-na (Apache-2.0):

        - **authorize_url_override**: full URL to GET for the initial
          authorize call. VW NA uses
          ``https://b-h-s.spr.{country}00.p.con-veh.net/oidc/v1/authorize``
          — co-located with the API base, not on identity.vwgroup.io.
          When None, falls back to ``_AUTHORIZE_URL``.

        - **token_url_override**: full URL for the OAuth2 token exchange
          (auth-code → access+refresh tokens) AND refresh-token calls.
          VW NA uses ``https://b-h-s.spr.{country}00.p.con-veh.net/oidc/v1/token``.
          When None, falls back to ``_get_token_endpoint()`` (which
          today handles cupra/seat/cariad-bff resolution).

        - **idk_base_override**: scheme+host for ``Origin`` header on
          Auth0 form POSTs. Mostly redundant for VW NA (which uses the
          legacy signin-service flow, not Auth0) but kept available for
          symmetric configuration. When None, falls back to ``_IDK_BASE``.

        - **signin_client_id_override**: client-GUID used to build the
          fallback signin-service URL when the form-action is missing
          from the HTML response. VW NA's signin-service uses a
          hardcoded NA GUID (``b680e751-...@apps_vw-dilab_com``)
          distinct from the ``MYVW_ANDROID`` API client_id.
        """
        self._session = session
        self._brand = brand
        self.user_id: str | None = None
        # #2284 — app-identity for the Škoda token exchange/refresh. The real
        # MyŠkoda app sends the full ``ni0`` header set (X-APP-*, X-DEVICE-*, the
        # app User-Agent, traceparent) on exchange-authorization-code; sending only
        # Content-Type/Accept with a made-up UA is the one app-vs-us difference
        # left on that call. SkodaClient mirrors the HA locale and a shared
        # installation id onto these after construction; empty values fall back to
        # the app's defaults inside the helper.
        self._ha_language: str = ""
        self._ha_country: str = ""
        self._skoda_install_id: str = ""
        # MBB-mode (hybrid flow) support: when authenticate(mbb_mode=True) is
        # called, the final app:// redirect URL is stored here so callers can
        # extract the cross-service-signed id_token from its query/fragment.
        # For Cariad-only callers this stays None and behaviour is unchanged.
        self.last_redirect_url: str | None = None
        # v2.3.0 — per-instance URL overrides for non-EU IDPs.
        self._authorize_url = authorize_url_override or _AUTHORIZE_URL
        self._token_url_override = token_url_override
        self._idk_base = idk_base_override or _IDK_BASE
        self._signin_base = (
            f"{idk_base_override}/signin-service/v1"
            if idk_base_override
            else _SIGNIN_BASE
        )
        self._signin_client_id = signin_client_id_override or self._brand.client_id
        # Set once per login from the signin URL we land on, see
        # _learn_signin_client_id. Kept separate so an explicit override always
        # wins and the configured value stays the fallback.
        self._signin_client_id_override = signin_client_id_override
        # v2.10.4 — user-supplied OAuth client_id override from the
        # OptionsFlow. Set via ``set_user_client_id_override`` after
        # construction (we do not add a constructor param here to
        # avoid touching every IDKAuth call-site). Passed into the
        # AuthConfigResolver so the resolver prepends it to the chain.
        self._user_client_id_override: str | None = None

    def set_user_client_id_override(self, value: str | None) -> None:
        """v2.10.4 — set the OAuth client_id paste-in from OptionsFlow.

        Called by the brand client after reading the config-entry
        options. Empty / whitespace-only / malformed values are
        silently ignored by the resolver downstream.
        """
        self._user_client_id_override = value if value else None

    def hydrate_session_cookies(self, cookies: list[dict[str, Any]]) -> None:
        """v2.8.0 — pre-load persisted IDP cookies into the session jar.

        The IDP (Auth0 at identity.vwgroup.io) issues a "remember-me /
        device-bound" cookie after a successful email-OTP challenge.
        On the same device fingerprint the cookie suppresses the OTP
        prompt for ~30 days. Persisting it across HA restarts means
        the user does not re-enter the OTP code every time the
        coordinator triggers a fresh authenticate() (which on the
        VW EU hybrid_full path is every ~2 hours).

        Filters to vwgroup.io-domain cookies so we never overwrite or
        leak cookies belonging to other integrations sharing HA's
        aiohttp client session.
        """
        if not cookies:
            return
        try:
            from http.cookies import Morsel  # noqa: PLC0415
            from yarl import URL  # noqa: PLC0415
        except ImportError:
            return
        for ck in cookies:
            if not isinstance(ck, dict):
                continue
            name = ck.get("name")
            value = ck.get("value")
            if not name or value is None:
                continue
            domain = str(ck.get("domain") or "")
            # Boundary check, not a substring test. ``"vwgroup.io" not in
            # domain`` ADMITTED ``vwgroup.io.attacker.com`` and
            # ``evil-vwgroup.io`` — a persisted cookie carrying either would be
            # restored into the jar here and then sent to that host on the next
            # request. The same mistake, and the fix for it, is documented at
            # the cookie-import guard in _website_authproxy.py (#632); this
            # copy had been left on the old form.
            if not host_in_domains(domain, "vwgroup.io"):
                continue
            morsel: Morsel[str] = Morsel()
            morsel.set(str(name), str(value), str(value))
            for attr in ("domain", "path", "expires", "secure", "httponly"):
                if attr in ck and ck[attr] not in (None, ""):
                    try:
                        morsel[attr] = ck[attr]
                    except (KeyError, ValueError):
                        pass
            url = URL(f"https://{domain.lstrip('.')}/")
            try:
                self._session.cookie_jar.update_cookies(
                    {str(name): morsel},
                    response_url=url,
                )
            except Exception:  # noqa: BLE001
                # If the cookie-jar rejects the morsel for any reason,
                # skip silently and let the auth flow handle the OTP.
                continue

    def capture_session_cookies(self) -> list[dict[str, Any]]:
        """v2.8.0 — serialise vwgroup.io-domain cookies for persistence.

        Returns a list of small dicts that round-trip through HA's
        Store helper. Domain-filtered so we never persist cookies that
        belong to other integrations sharing the aiohttp session.
        """
        out: list[dict[str, Any]] = []
        try:
            jar_iter = iter(self._session.cookie_jar)
        except Exception:  # noqa: BLE001
            return out
        for cookie in jar_iter:
            try:
                domain = cookie.get("domain") or cookie["domain"] or ""
            except (KeyError, AttributeError):
                continue
            # Boundary check on the way OUT too: a substring test would
            # copy a foreign cookie into the persisted blob, and the import
            # above would then be the only thing standing between it and the
            # jar. Two guards of the same shape, so neither can be the weak one.
            if not host_in_domains(str(domain), "vwgroup.io"):
                continue
            try:
                out.append({
                    "name": cookie.key,
                    "value": cookie.value,
                    "domain": str(domain),
                    "path": str(cookie.get("path") or "/"),
                    "expires": str(cookie.get("expires") or ""),
                    "secure": bool(cookie.get("secure") or False),
                    "httponly": bool(cookie.get("httponly") or False),
                })
            except Exception:  # noqa: BLE001
                continue
        return out

    async def authenticate(
        self,
        email: str,
        password: str,
        mfa_code: str | None = None,
        mbb_mode: bool = False,
        hybrid_full: bool = False,
    ) -> TokenSet:
        """Full login flow → returns access/refresh/id tokens.

        IDK migrated to Auth0 Universal Login (/u/login) in 2025.
        New flow:
          1. GET /oidc/v1/authorize → redirects to /u/login?state=AUTH0_STATE
          2. POST /usernamepassword/login with email+password (Auth0 API)
          3. Parse form_post HTML response, POST to /login/callback
          4. Follow redirects to app:// URI → extract auth code
          5. Exchange code for tokens (PKCE)

        mbb_mode (NEW v1.26.3 research):
          When True, requests OIDC HYBRID flow (response_type=code id_token,
          response_mode=query) instead of plain code flow. The hybrid-issued
          id_token in the authorize-redirect URL is signed for cross-service
          use and is the ONLY id_token format the legacy MBB OAuth endpoint
          (mbboauth-1d.prd.ece.vwg-connect.com) accepts. Mirrors evcc-io/evcc
          vehicle/vag/vwidentity/oauth2.go (Go reference, MIT). After this
          call returns, callers should parse id_token from
          self.last_redirect_url (the original token_set.id_token from the
          token-endpoint exchange is for app-only audience and MBB rejects it
          with HTTP 400 'Id token is invalid').

        hybrid_full (NEW v2.6.0 — BFF-bypass post 2026-05-27 WAF migration):
          When True, requests the FULL hybrid flow
          (response_type=code id_token token). Auth0 delivers access_token,
          id_token AND auth_code directly in the callback URL fragment. We
          parse all three and skip the BFF token exchange entirely — bypassing
          the Play Integrity wall that gates emea.bff.cariad.digital's token
          endpoint. Adds offline_access scope and action=default form field
          (Auth0 Universal Login requirements). Trade-off: no usable
          refresh_token in this flow — re-login every ~2 h is the accepted
          cost. Used by VW EU as default since v2.6.0.
        """
        verifier, challenge = _pkce_pair()
        pkce_state = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode()
        nonce = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode()

        # Step 1 — GET authorize, follow to Auth0 /u/login page
        # Response-type precedence: hybrid_full > mbb_mode > plain code.
        if hybrid_full:
            response_type = "code id_token token"
        elif mbb_mode:
            response_type = "code id_token"
        else:
            response_type = "code"
        scope = (
            f"{self._brand.scope} offline_access"
            if hybrid_full and "offline_access" not in self._brand.scope
            else self._brand.scope
        )
        params: dict[str, str] = {
            "client_id": self._brand.client_id,
            "redirect_uri": self._brand.redirect_uri,
            "response_type": response_type,
            "scope": scope,
            "state": pkce_state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        # Cariad-flow: force re-auth (helpful when user has multiple sessions).
        # MBB / hybrid_full: drop prompt=login because some IDK templates
        # reject it in combination with response_type containing id_token.
        if not (mbb_mode or hybrid_full):
            params["prompt"] = "login"
        # NOTE: deliberately do NOT set response_mode for MBB hybrid flow.
        # OIDC default for response_type=code+id_token is fragment, and our
        # extract code reads BOTH query and fragment. Some IDK Auth0 setups
        # reject explicit response_mode=query for hybrid as invalid_request.
        try:
            async with self._session.get(
                self._authorize_url,
                timeout=_AUTH_TIMEOUT, params=params, headers=self._base_headers(),
                allow_redirects=True,
            ) as resp:
                login_url = str(resp.url)
                html = await resp.text(errors="replace")
                _LOGGER.debug(
                    "IDK step1: status=%s url=%s html_len=%d",
                    resp.status, _safe_url(login_url), len(html),
                )
                initial_status = resp.status
        except NonHttpUrlRedirectClientError as exc:
            # #1439 (maki040) — warm SSO: Auth0 skipped /u/login and 302'd
            # straight to the app-scheme redirect_uri (e.g.
            # ``myaudi:///#access_token=...``), which aiohttp cannot follow so
            # it raises here. The callback fragment already carries the tokens,
            # so capture them instead of letting a valid auth crash and fall
            # through to the portal strategy.
            ref = str(exc.args[0]) if exc.args else ""
            return await self._warm_sso_callback_tokens(
                ref, hybrid_full, verifier
            )
        # v2.10.1 (#388 / #393) — when the Auth0 Universal Login front-end
        # rejects an Android UA at the WAF layer (observed 2026-05-31+),
        # retry once with a plain mobile-browser UA. Multiple users have
        # reported a 403 at this step even though the credentials are
        # correct. The retry leaves all other path semantics unchanged.
        if initial_status in (401, 403):
            browser_headers = {
                "Accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,"
                    "image/avif,image/webp,*/*;q=0.8"
                ),
                "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
                "User-Agent": (
                    "Mozilla/5.0 (Linux; Android 14; SM-S908B) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0.0.0 Mobile Safari/537.36"
                ),
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Upgrade-Insecure-Requests": "1",
            }
            async with self._session.get(
                self._authorize_url,
                timeout=_AUTH_TIMEOUT, params=params, headers=browser_headers,
                allow_redirects=True,
            ) as retry_resp:
                login_url = str(retry_resp.url)
                html = await retry_resp.text(errors="replace")
                _LOGGER.debug(
                    "IDK step1 browser-UA retry: status=%s url=%s html_len=%d",
                    retry_resp.status, _safe_url(login_url), len(html),
                )
                if retry_resp.status != 200:
                    raise AuthenticationError(
                        f"Authorization page HTTP {retry_resp.status} at "
                        f"{_safe_url(login_url)} (after browser-UA retry; first "
                        f"attempt was HTTP {initial_status})"
                    )
        elif initial_status != 200:
            raise AuthenticationError(
                f"Authorization page HTTP {initial_status} at {_safe_url(login_url)}"
            )

        # v2.24.0 — learn the signin client id from the URL we actually landed
        # on instead of assuming it equals the OAuth client we authorize with.
        # They are NOT always the same: on VW North America the con-veh host is
        # a proxy that runs its own inner OIDC flow, so the page we end up on
        # belongs to ITS client, not to ours. Getting this wrong only shows when
        # the served page has no parseable form action and we fall back to
        # building the URL ourselves (see the two _signin_client_id sites
        # below): the NA signin-service answers HTTP 500 for a client id it
        # cannot resolve, which surfaces as a confusing "server error" rather
        # than anything actionable. Parsing it costs nothing and is correct for
        # both the direct and the proxied case.
        self._learn_signin_client_id(login_url)

        # Determine which login variant we landed on
        if "/u/login" in login_url:
            # Auth0 Universal Login (new IDK, 2025+)
            return await self._authenticate_auth0(
                login_url, html, email, password, verifier, mfa_code,
                mbb_mode=mbb_mode, hybrid_full=hybrid_full,
            )

        # Legacy signin-service flow (kept as fallback)
        return await self._authenticate_legacy(
            html, email, password, verifier, mbb_mode=mbb_mode,
            # #1712 — pass the page we landed on so a parse failure can name it.
            login_url=login_url,
        )

    async def _warm_sso_callback_tokens(
        self, ref: str, hybrid_full: bool, verifier: str
    ) -> TokenSet:
        """Build tokens from a warm-SSO app-scheme callback (#1439).

        When Auth0 already holds a valid session it can 302 the authorize
        request straight to the brand's app-scheme ``redirect_uri`` instead of
        rendering ``/u/login``. aiohttp refuses to follow a non-http redirect
        and raises ``NonHttpUrlRedirectClientError``; ``ref`` is that callback
        URL. It already carries the OAuth result in its fragment, so extract it
        here rather than discarding a valid authentication.
        """
        self.last_redirect_url = ref
        # aiohttp hands us the redirect target as a yarl URL whose str() form
        # collapses the app-scheme ``myaudi:///`` to ``myaudi:/``, so the strict
        # ``scheme://`` prefix in _extract_param_from_url would miss it. Parse
        # here scheme-agnostically (query AND fragment), after a light scheme
        # sanity-check against the brand redirect_uri.
        want_scheme = urlparse(self._brand.redirect_uri).scheme
        parsed = urlparse(ref)
        if not want_scheme or parsed.scheme != want_scheme:
            raise AuthenticationError(
                f"Warm-SSO callback scheme {parsed.scheme!r} does not match the "
                f"expected redirect_uri scheme {want_scheme!r}"
            )
        fields: dict[str, str] = {}
        for _src in (parsed.query, parsed.fragment):
            if not _src:
                continue
            for _k, _v in parse_qs(_src).items():
                if _v and _v[0]:
                    fields.setdefault(_k, _v[0])
        access_tok = fields.get("access_token")
        id_tok = fields.get("id_token")
        code = fields.get("code")
        if hybrid_full and access_tok and id_tok:
            _LOGGER.debug(
                "IDK warm-SSO hybrid_full: captured access_token (%d) + "
                "id_token (%d) from the app-scheme callback",
                len(access_tok), len(id_tok),
            )
            return TokenSet(
                access_token=access_tok, refresh_token="", id_token=id_tok
            )
        if code:
            _LOGGER.debug("IDK warm-SSO: exchanging code from app-scheme callback")
            return await self._exchange_code(code, verifier)
        raise AuthenticationError(
            "Warm-SSO callback carried neither usable hybrid tokens nor an "
            "auth code"
        )

    async def _authenticate_auth0(
        self,
        login_url: str,
        html: str,
        email: str,
        password: str,
        verifier: str,
        mfa_code: str | None = None,
        mbb_mode: bool = False,
        hybrid_full: bool = False,
    ) -> TokenSet:
        """Auth0 Universal Login — combined username+password POST.

        Based on reverse-engineering of volkswagencarnet (MIT) which uses the
        SAME client_id and the SAME Auth0 /u/login page successfully:

          1. Parse <input name="state"> from the login page HTML
          2. POST {username, password, state} to /u/login?state=STATE
             with allow_redirects=False
          3. Follow redirects manually until app:// URI
          4. Exchange auth code (PKCE) — UNLESS hybrid_full=True, in which
             case access_token + id_token are extracted directly from the
             callback URL fragment (v2.6.0 BFF-bypass).
        """
        # Step 1 — extract state from hidden HTML input
        # Auth0 embeds state as <input type="hidden" name="state" value="...">
        # even in SPA pages. Fall back to URL query string if not found.
        state_from_html = self._parse_csrf_robust(html).fields.get("state", "")
        auth0_state: str = (
            state_from_html
            or parse_qs(urlparse(login_url).query).get("state", [""])[0]
        )
        if not auth0_state:
            raise AuthenticationError("Auth0: could not find state token.")

        _LOGGER.debug(
            "IDK Auth0: state_present=%s (from_html=%s)",
            bool(auth0_state), bool(state_from_html),
        )

        # Step 2 — POST credentials (combined, NOT identifier-first)
        # state goes BOTH in URL query AND in form body (volkswagencarnet pattern)
        login_form = {
            "username": email,
            "password": password,
            "state":    auth0_state,
        }
        # v2.6.0 — Auth0 Universal Login since 2026-05 requires the
        # `action=default` form field on the credential POST. Without it
        # the POST silently routes to identifier-first re-prompt rather
        # than performing the password check. Matches upstream
        # volkswagencarnet#333 + upstream/cc-connector-
        # volkswagen#109 behaviour.
        if hybrid_full:
            login_form["action"] = "default"
        # URL-encode state for URL construction (form body is encoded by aiohttp automatically)
        from urllib.parse import quote as _quote  # noqa: PLC0415
        post_url = f"{self._idk_base}/u/login?state={_quote(auth0_state, safe='')}"
        _LOGGER.debug(
            "IDK Auth0: brand=%s post_url=%s",
            self._brand.name, _safe_url(post_url),
        )

        try:
            async with self._session.post(
                post_url,
                timeout=_AUTH_TIMEOUT,
                data=login_form,
                headers=self._form_headers(),
                allow_redirects=False,  # follow manually to preserve cookies
            ) as resp:
                status   = resp.status
                raw_loc  = resp.headers.get("Location", "")
                # Resolve relative Location → absolute (volkwagencarnet pattern)
                location = _make_absolute(self._idk_base, raw_loc) if raw_loc else ""
                resp_html = await resp.text(errors="replace")
        except InvalidURL as exc:
            _LOGGER.error(
                "IDK Auth0: InvalidURL posting to %s — %s",
                _safe_url(post_url), type(exc).__name__,
            )
            raise AuthenticationError(
                f"Invalid login URL: {_safe_url(post_url)}"
            ) from exc

        _LOGGER.debug(
            "IDK Auth0 POST: status=%s location=%s",
            status, _safe_url(location) if location else "(none)",
        )

        if status == 400:
            # Parse error from Auth0 HTML response.
            # v1.24.1 (2026-05-08 audit): Auth0 error templates can echo the
            # submitted username/email back into the error string (sometimes
            # verbatim, sometimes inside a "for user X" phrase). Truncate +
            # mask the user's email before logging at WARNING level so we
            # don't leak PII to anyone tailing HA logs.
            err = self._extract_auth0_error(resp_html)
            err_safe = (err or "")[:120]
            if email:
                err_safe = err_safe.replace(email, "***@***")

            # v2.10.0 (#388 BalooDK + swebachus) — VW EU SPA-rendered
            # password page fallback. Around 2026-05-31 VW migrated Auth0
            # universal-login to the full-SPA template. The form-encoded
            # POST above returns 400 "wrong-email-credentials" even when
            # credentials are correct because the SPA's React code calls
            # the JSON variant of /u/login under the hood. Retry the SAME
            # URL with Content-Type: application/json + JSON body. Most
            # modern Auth0 deployments accept both; older form-encoded
            # path stays as primary to avoid regressing the legacy IDP.
            err_norm = (err or "").lower()
            is_spa_signal = (
                "wrong-email-credentials" in err_norm
                or "wrong-credentials" in err_norm
                or not err  # 400 with no error message at all
            )
            if is_spa_signal:
                _LOGGER.debug(
                    "IDK Auth0 400 (%s): retrying JSON SPA fallback",
                    err_safe or "no-message",
                )
                json_status = 0
                json_location = ""
                json_html = ""
                try:
                    async with self._session.post(
                        post_url,
                        timeout=_AUTH_TIMEOUT,
                        json=login_form,
                        headers={
                            **self._form_headers(),
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/html",
                        },
                        allow_redirects=False,
                    ) as json_resp:
                        json_status = json_resp.status
                        json_raw_loc = json_resp.headers.get("Location", "")
                        json_location = (
                            _make_absolute(self._idk_base, json_raw_loc)
                            if json_raw_loc else ""
                        )
                        json_html = await json_resp.text(errors="replace")
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug(
                        "IDK Auth0 JSON fallback POST failed: %s",
                        type(exc).__name__,
                    )

                if json_status in (200, 302, 303) and json_location:
                    _LOGGER.info(
                        "IDK Auth0 SPA-JSON fallback succeeded: status=%d",
                        json_status,
                    )
                    # Replace the local state so the redirect-follow
                    # loop below picks up the JSON path's redirect.
                    status = json_status
                    location = json_location
                    resp_html = json_html
                else:
                    _LOGGER.warning(
                        "IDK Auth0 400 + JSON-SPA fallback HTTP %d: %s",
                        json_status, err_safe,
                    )
                    raise AuthenticationError(
                        "Auth0 SPA login: both form-encoded and JSON "
                        "variants rejected. Credentials are probably "
                        "correct; the IDP likely expects an additional "
                        "SPA-computed parameter (CAPTCHA token, "
                        "fingerprint, etc) we are not sending. See "
                        "issue #388."
                    )
            else:
                _LOGGER.warning("IDK Auth0 400: %s", err_safe)
                raise AuthenticationError(
                    f"Auth0 login rejected (400): {err_safe or 'check email/password'}"
                )
        if status == 401:
            raise AuthenticationError("Invalid email or password.")
        if status == 429:
            raise RateLimitError()
        if status not in (302, 303):
            raise AuthenticationError(
                f"Auth0 POST returned HTTP {status} (body {len(resp_html)} chars)"
            )

        # Step 3 — follow redirect chain manually until app:// URI
        prefix = self._brand.redirect_uri.split("://")[0] + "://"
        ref = location
        for _ in range(15):
            if not ref:
                break
            # Capture user_id from redirect URL (SEAT/CUPRA pattern from pycupra)
            if "user_id" in ref:
                uid = parse_qs(urlparse(ref).query).get("user_id", [""])[0]
                if uid:
                    self.user_id = uid
                    _LOGGER.debug(
                        "IDK Auth0: captured user_id from redirect (present=%s)",
                        bool(uid),
                    )
            if ref.startswith(prefix):
                break
            # Detect MFA — v2.2.0 (#183 follow-on) discriminates Email-OTP
            # from authenticator-app TOTP so the Repair-issue surfaces the
            # right message (check inbox vs. open authenticator).
            is_email_2fa = "/u/email-challenge" in ref
            is_mfa = is_email_2fa or "/u/mfa" in ref
            if is_mfa:
                _LOGGER.debug(
                    "IDK Auth0: %s challenge at %s",
                    "Email-OTP" if is_email_2fa else "TOTP",
                    _safe_url(ref),
                )
                if mfa_code:
                    mfa_state = parse_qs(urlparse(ref).query).get("state", [auth0_state])[0]
                    async with self._session.post(
                        ref,
                        timeout=_AUTH_TIMEOUT,
                        data={"code": mfa_code, "state": mfa_state},
                        headers=self._form_headers(),
                        allow_redirects=False,
                    ) as mfa_resp:
                        raw = mfa_resp.headers.get("Location", "")
                        ref = _make_absolute(self._idk_base, raw) if raw else ""
                    continue
                else:
                    if is_email_2fa:
                        raise EmailTwoFactorRequiredError()
                    raise TwoFactorRequiredError()

            # v2.2.0 — Detect Marketing-Consent / T&C interstitial.
            # v2.5.1 — Try auto-skip BEFORE raising MarketingConsentError.
            # Cross-references for the 2026 consent-wall epidemic across all
            # VAG brands: pycupra #83, audi_connect PR #731 (#535/#735),
            # evcc PR #29980 (#29760), myskoda #976, our #309 (moltke69).
            # The IDP randomly interjects a consent screen into the OAuth
            # redirect chain. evcc's solution (merged 2026-05-17) is to
            # detect the ``/consent/marketing/`` interstitial and follow
            # the OIDC ``callback`` URL embedded in the consent request —
            # equivalent to the "not now / skip" path. Login completes with
            # ``consentedScopes=openid profile mbb`` only (no marketing
            # scopes granted). Reduces user friction: no Repair flow needed.
            # If auto-skip fails (callback missing, fetch errors), we fall
            # back to the v2.2.0 behaviour and raise MarketingConsentError
            # so the Repairs UI surfaces a deep-link to the brand portal.
            #
            # URL patterns we recognise:
            # - consent/marketing: legacy signin-service path (skippable)
            # - /u/consent: Auth0 Universal Login consent template
            # - cupraid.vwgroup.io: CUPRA portal-redirect for SEAT/Cupra
            # - skoda-id.vwgroup.io / skodaid.vwgroup.io: Skoda variants
            # - signin-service/v1/terms-and-conditions: T&C prompt (not skippable)
            # - audi-id.vwgroup.io / myaudi.de/consent: Audi-specific (added v2.5.1)
            consent_markers = (
                "consent/marketing",
                "/u/consent",
                "cupraid.vwgroup.io",
                "skoda-id.vwgroup.io",
                "skodaid.vwgroup.io",
                "audi-id.vwgroup.io",
                "myaudi.de/consent",
                "terms-and-conditions",
            )
            if any(marker in ref for marker in consent_markers):
                # T&C prompts cannot be skipped (legal acceptance required).
                # Marketing-consent / interstitials CAN be skipped via the
                # embedded OIDC callback URL (evcc PR #29980).
                if "terms-and-conditions" in ref:
                    _LOGGER.warning(
                        "IDK Auth0: T&C wall at %s — cannot auto-skip "
                        "(legal acceptance required)", _safe_url(ref),
                    )
                    raise TermsAndConditionsError()
                skipped = await self._skip_marketing_consent(ref)
                if skipped:
                    _LOGGER.info(
                        "IDK Auth0: marketing-consent auto-skipped (#309) → %s",
                        _safe_url(skipped),
                    )
                    ref = skipped
                    continue
                _LOGGER.warning(
                    "IDK Auth0: consent wall at %s — auto-skip failed, "
                    "raising MarketingConsentError for Repair flow",
                    _safe_url(ref),
                )
                raise MarketingConsentError()

            try:
                async with self._session.get(
                    ref,
                    timeout=_AUTH_TIMEOUT,
                    headers=self._base_headers(),
                    allow_redirects=False,
                ) as redir_resp:
                    raw_next = redir_resp.headers.get("Location", "")
                    if redir_resp.status in (301, 302, 303, 307, 308) and raw_next:
                        ref = _make_absolute(ref, raw_next)
                    else:
                        break
            except InvalidURL as exc:
                _LOGGER.error(
                    "IDK Auth0 redirect: InvalidURL '%s' — %s",
                    _safe_url(ref), type(exc).__name__,
                )
                break

        _LOGGER.debug("IDK Auth0: final redirect = %s", _safe_url(ref) if ref else "(none)")

        if not ref or not ref.startswith(prefix):
            # Print FULL URL on failure (esp. for /v2/login/ui/error which
            # carries error_description in query params we need to debug).
            raise AuthenticationError(
                f"Auth0: no app:// redirect after login. Last: {_safe_url(ref)}"
            )

        # Save final redirect URL so MBB-mode callers can extract the
        # cross-service-signed id_token from the query/fragment (v1.26.3).
        self.last_redirect_url = ref

        # v2.6.0 — hybrid_full short-circuit: Auth0 delivers access_token,
        # id_token AND auth_code directly in the callback URL fragment. We
        # parse all three and return WITHOUT calling _exchange_code — this
        # bypasses the Play Integrity wall on emea.bff.cariad.digital's
        # token endpoint that broke us on 2026-05-27.
        #
        # v2.8.0rc2 (task #59 — two-way recovery) — after the hybrid tokens
        # are safely captured, ALSO try to exchange the auth_code via the
        # standard token endpoint to opportunistically pick up a real
        # refresh_token. Two cases:
        #
        #   1. Play Integrity wall still enforced → exchange fails with
        #      403 / 400 / network error → swallow, return hybrid-only
        #      TokenSet (the v2.6.0 behaviour, no regression).
        #   2. IDP loosened the wall (as observed across the ecosystem
        #      around 2026-05-31) → exchange returns a token set with a
        #      usable refresh_token → use those tokens instead, so the
        #      next 2h boundary triggers refresh_tokens() rather than
        #      a full relogin.
        #
        # The hybrid-only tokens are kept as the fallback so this code
        # path is strictly additive: best case we gain a refresh_token,
        # worst case we behave identically to v2.6.0.
        if hybrid_full:
            id_tok = _extract_param_from_url(
                ref, self._brand.redirect_uri, "id_token"
            )
            access_tok = _extract_param_from_url(
                ref, self._brand.redirect_uri, "access_token"
            )
            if not id_tok or not access_tok:
                raise AuthenticationError(
                    f"Hybrid-full flow: missing id_token "
                    f"({bool(id_tok)}) or access_token ({bool(access_tok)}) "
                    f"in callback URL ({len(ref)} chars). Auth0 may have "
                    f"stripped the hybrid response_type for this client."
                )
            _LOGGER.debug(
                "IDK Auth0 hybrid_full: access_token (%d chars) + id_token "
                "(%d chars) captured from callback fragment",
                len(access_tok), len(id_tok),
            )
            hybrid_tokens = TokenSet(
                access_token=access_tok,
                refresh_token="",
                id_token=id_tok,
            )
            # Opportunistic refresh_token upgrade — see comment above.
            auth_code = _extract_param_from_url(
                ref, self._brand.redirect_uri, "code"
            )
            if auth_code:
                try:
                    exchanged = await self._exchange_code(auth_code, verifier)
                except Exception as exc:  # noqa: BLE001 — best-effort upgrade
                    _LOGGER.debug(
                        "IDK Auth0 hybrid_full: opportunistic code-exchange "
                        "for refresh_token failed (%s) — keeping hybrid-only "
                        "TokenSet (no regression vs v2.6.0)",
                        type(exc).__name__,
                    )
                else:
                    if exchanged.refresh_token:
                        _LOGGER.info(
                            "IDK Auth0 hybrid_full: opportunistic exchange "
                            "succeeded — refresh_token captured (next 2h "
                            "boundary will refresh instead of relogin)"
                        )
                        return exchanged
                    _LOGGER.debug(
                        "IDK Auth0 hybrid_full: opportunistic exchange "
                        "returned no refresh_token — keeping hybrid tokens"
                    )
            return hybrid_tokens

        # MBB-mode short-circuit: in hybrid flow the id_token is already in
        # the redirect URL (typically fragment). It's the cross-service-signed
        # token MBB validates against. We do NOT call _exchange_code because
        # the token endpoint may reject hybrid-flow codes, and the resulting
        # id_token would be app-audience (which MBB rejects). The MBB exchange
        # itself happens out-of-band via mbboauth-1d.prd.ece.vwg-connect.com.
        if mbb_mode:
            id_tok = _extract_param_from_url(
                ref, self._brand.redirect_uri, "id_token"
            )
            if not id_tok:
                raise AuthenticationError(
                    f"MBB hybrid-flow: no id_token in redirect URL "
                    f"({len(ref)} chars). Auth0 may have stripped "
                    f"response_type=id_token for this client."
                )
            _LOGGER.debug(
                "IDK Auth0 MBB hybrid: id_token captured (%d chars)", len(id_tok)
            )
            return TokenSet(access_token="", refresh_token="", id_token=id_tok)

        auth_code = _extract_auth_code(ref, self._brand.redirect_uri)
        if not auth_code:
            raise AuthenticationError(f"Auth0: no code in: {_safe_url(ref)}")

        _LOGGER.debug("IDK Auth0: got auth code, exchanging tokens")
        return await self._exchange_code(auth_code, verifier)

    @staticmethod
    def _extract_auth0_error(html: str) -> str:
        """Extract human-readable error from Auth0 400 response page."""
        for pattern in [
            r'data-error-code=["\']([^"\']+)["\']',
            r'"errorCode"\s*:\s*"([^"]+)"',
            r'class=["\']error[^"\']*["\'][^>]*>([^<]{5,80})<',
        ]:
            m = re.search(pattern, html)
            if m:
                return m.group(1)
        return ""

    async def _auth0_post_form(
        self,
        url: str,
        extra: dict[str, str],
    ) -> tuple[str, str]:
        """POST a form step in Auth0 Universal Login v2.

        Auth0 UL v2: state is in the URL query string, NOT in the body.
        CSRF is handled automatically via session cookies (set on page GET).
        Returns (final_url, response_html).
        """
        data = {**extra}  # NO state in body — Auth0 reads it from URL
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "text/html,application/xhtml+xml,*/*",
            "User-Agent": self._brand.user_agent,
            "Origin": self._idk_base,
            "Referer": url,
        }
        async with self._session.post(
            url,
            timeout=_AUTH_TIMEOUT,
            data=data,
            headers=headers,
            allow_redirects=True,
        ) as resp:
            final_url = str(resp.url)
            resp_html = await resp.text(errors="replace")
            _LOGGER.debug(
                "IDK Auth0 form POST %s → status=%s url=%s html_len=%d",
                _safe_url(url), resp.status, _safe_url(final_url), len(resp_html),
            )
            if resp.status == 401:
                raise AuthenticationError("Invalid email or password (Auth0 401).")
            if resp.status == 429:
                raise RateLimitError()
            if resp.status not in (200, 302, 400):
                raise AuthenticationError(
                    f"Auth0 form POST returned HTTP {resp.status} "
                    f"(body {len(resp_html)} chars)"
                )
            # 400: Auth0 returns login page again — caller decides what to do
            if resp.status == 400:
                _LOGGER.debug(
                    "IDK Auth0 form POST 400 — html_len=%d url=%s",
                    len(resp_html), _safe_url(final_url),
                )
        return final_url, resp_html

    async def _authenticate_legacy(
        self,
        html: str,
        email: str,
        password: str,
        verifier: str,
        mbb_mode: bool = False,
        login_url: str = "",
    ) -> TokenSet:
        """Legacy signin-service flow — ported 1:1 from upstream (arjenvrh, MIT).

        ``login_url`` is the page we actually landed on, carried in only so the
        parse failure can name it (#1712). It is never requested from here.

        upstream approach (confirmed working):
          1. Parse hidden form fields + form action from authorize page
          2. POST email with ALL step1 fields + cookies from step1 GET
          3. Extract hmac from JavaScript in response (JS-rendered, not in form)
          4. POST password using step1 fields + new hmac (NOT step2 fields!)
             with allow_redirects=False, cookies from step1
          5. Manually follow exactly 3 redirects (each with step1 cookies)
          6. Extract auth code from final redirect Location
        """
        # Step 1 — parse initial login page
        csrf1 = self._parse_csrf_robust(html)
        _LOGGER.debug(
            "IDK legacy: step1 fields=%s action=%s",
            list(csrf1.fields.keys()),
            _safe_url(csrf1.form_action) if csrf1.form_action else "(none)",
        )
        if not csrf1.fields.get("_csrf") and not csrf1.fields.get("hmac") \
                and not csrf1.fields.get("relayState"):
            # #1712 — this fires whenever the served page is not the classic
            # signin-service form, and the old message said nothing about which
            # page that was. The line that identifies it existed only at DEBUG,
            # so every report cost a round of "please enable debug logging
            # first". It matters because the dispatch upstream treats a page as
            # the Auth0 universal login ONLY when the landing URL contains
            # /u/login, while /v2/login/ui/* is live in the wild — a universal
            # login served under that path arrives here and dies exactly so.
            # Names, paths and the <form> presence identify the variant; values
            # and the query string stay out, see _safe_url and
            # _field_names_digest.
            raise AuthenticationError(
                "Could not parse IDK login page (legacy flow) — no form fields "
                f"found. Landed on: {_safe_url(login_url) if login_url else '(unknown)'}"
                f"; form action: {_safe_url(csrf1.form_action) if csrf1.form_action else '(none)'}"
                f"; <form> present: {'yes' if '<form' in html.lower() else 'no'}"
                f"; hidden fields: {_field_names_digest(csrf1.fields)}"
            )

        email_url = _absolute_url(
            self._idk_base,
            csrf1.form_action or f"{self._signin_base}/{self._signin_client_id}/login/identifier",
        )

        # upstream: submit_data starts with ALL step1 hidden fields + email
        submit_data: dict[str, str] = {**csrf1.fields, "email": email}

        # Step 2 — POST email (upstream: cookies=step1_cookies, allow_redirects=True)
        _LOGGER.debug("IDK legacy: posting email to %s", _safe_url(email_url))
        async with self._session.post(
            email_url,
            timeout=_AUTH_TIMEOUT, data=submit_data,
            headers=self._form_headers(), allow_redirects=True,
        ) as resp:
            if resp.status >= 500:
                # #915 — same misclassification one step earlier in the flow:
                # the identifier POST hits the same signin-service host, so a
                # VW-side 5xx here must also read as an outage, not as a
                # credentials problem (the email hasn't even been judged yet).
                raise UpstreamUnavailableError(resp.status, self._brand.name)
            if resp.status != 200:
                raise AuthenticationError(
                    f"Email POST HTTP {resp.status} at {_safe_url(email_url)}"
                )
            html2 = await resp.text()

        # Step 3 — extract hmac from JavaScript (upstream pattern)
        # "new HTML response uses JS to build form — extract hmac from embedded JS"
        hmac_matches = re.findall(r'"hmac"\s*:\s*"([0-9a-fA-F]+)"', html2)
        if hmac_matches:
            # upstream: UPDATE submit_data with new hmac, keep _csrf+relayState from step1
            submit_data["hmac"] = hmac_matches[0]
            # Password URL: replace "identifier" with "authenticate" in email_url
            pw_url = email_url.replace("identifier", "authenticate")
            _LOGGER.debug(
                "IDK legacy: hmac from JS, step1 fields kept, pw_url=%s",
                _safe_url(pw_url),
            )
        else:
            # Fallback: try form fields from password page
            csrf2 = self._parse_csrf_robust(html2)
            submit_data = {**csrf2.fields, "email": email, "password": password}
            if csrf2.form_action:
                pw_url = _absolute_url(self._idk_base, csrf2.form_action)
            else:
                pw_url = email_url.replace("identifier", "authenticate") \
                    if "identifier" in email_url \
                    else _absolute_url(
                        self._idk_base,
                        f"{self._signin_base}/{self._signin_client_id}/login/authenticate",
                    )
            _LOGGER.debug(
                "IDK legacy: no hmac in JS, using form fields=%s pw_url=%s",
                list(csrf2.fields.keys()), _safe_url(pw_url),
            )

        submit_data["password"] = password

        # Step 4 — POST password (upstream: allow_redirects=False, manual redirects)
        _LOGGER.debug(
            "IDK legacy: posting password to %s fields=%s",
            _safe_url(pw_url), list(submit_data.keys()),
        )
        async with self._session.post(
            pw_url,
            timeout=_AUTH_TIMEOUT, data=submit_data,
            headers=self._form_headers(), allow_redirects=False,
        ) as resp:
            pw_status = resp.status
            pw_loc = _make_absolute(pw_url, resp.headers.get("Location", ""))
            pw_body = await resp.text() if pw_status != 302 else ""

        _LOGGER.debug(
            "IDK legacy: password POST status=%s location=%s",
            pw_status, _safe_url(pw_loc) if pw_loc else "(none)",
        )

        if pw_status == 200:
            if "terms-and-conditions" in pw_body.lower():
                raise TermsAndConditionsError()
            # v2.2.0 (#183 follow-on) — discriminate Email-OTP 2FA from
            # generic / TOTP 2FA. Body markers observed on legacy signin-
            # service: "email-otp", "email-code", "send-email-code" all
            # indicate the IDP wants the user to check inbox for a code.
            pw_body_lc = pw_body.lower()
            if any(m in pw_body_lc for m in ("email-otp", "email-code", "send-email-code")):
                raise EmailTwoFactorRequiredError()
            if "two-factor" in pw_body_lc or "2fa" in pw_body_lc:
                raise TwoFactorRequiredError()
            # v2.29.x (sstur/vwapp) — a con-veh NA login returns THROTTLING as a
            # 200 signin-HTML page (marker "login.error.throttled"), not an HTTP
            # 429. Without this it fell to the "wrong credentials?" catch-all below
            # and was misreported as a bad password → a reauth prompt that then
            # fired more (throttled) login attempts. Classify it as the rate-limit
            # it is so the coordinator backs off instead.
            if "login.error.throttled" in pw_body_lc or "throttl" in pw_body_lc:
                raise RateLimitError()
            raise AuthenticationError(
                "Unexpected 200 after password POST — wrong credentials?"
            )
        if pw_status == 401:
            raise AuthenticationError("Invalid credentials (401).")
        if pw_status == 429:
            raise RateLimitError()
        # #915 (2026-07, VW Canada — vrouleau + amateurdeveloper) — a 5xx from
        # the signin-service is VW's own outage, NOT a wrong password: the same
        # account on the same code path returned a clean 302 earlier the same
        # day. Falling through to the catch-all below told those users "invalid
        # credentials" and fired a reauth prompt that could never succeed.
        # UpstreamUnavailableError is not an AuthenticationError, so setup and
        # the config flow surface it as a retryable backend outage instead.
        if pw_status >= 500:
            raise UpstreamUnavailableError(pw_status, self._brand.name)
        if pw_status not in (302, 303):
            raise AuthenticationError(
                f"Password POST HTTP {pw_status} at {_safe_url(pw_url)} "
                f"(body {len(pw_body)} chars)"
            )
        if not pw_loc:
            # v2.5.1 — audi_connect PR #731 inspiration: a missing Location
            # header after a 302/303 typically means the IDP is showing a
            # consent/terms page instead of redirecting. Give the user an
            # actionable hint rather than the cryptic raw header error.
            raise AuthenticationError(
                "Login redirect missing after password submission "
                f"(HTTP {pw_status}). The Audi/VW/Skoda IDP may be showing "
                "a consent or terms-of-service prompt that we couldn't "
                "auto-detect. Please log in once via the brand app or "
                "website, accept any pending agreements, then retry."
            )

        # Step 5 — follow redirect chain (upstream: 3 explicit GETs)
        prefix = self._brand.redirect_uri.split("://")[0] + "://"
        ref = pw_loc
        for hop in range(10):
            _LOGGER.debug("IDK legacy: redirect hop %d → %s", hop + 1, _safe_url(ref))
            if ref.startswith(prefix):
                break
            if "terms-and-conditions" in ref:
                raise TermsAndConditionsError()
            async with self._session.get(
                ref,
                timeout=_AUTH_TIMEOUT, headers=self._base_headers(), allow_redirects=False,
            ) as redir:
                next_loc = redir.headers.get("Location", "")
                if redir.status in (301, 302, 303, 307, 308) and next_loc:
                    ref = _make_absolute(ref, next_loc)
                else:
                    break

        _LOGGER.debug("IDK legacy: final ref=%s", _safe_url(ref))

        # Save final redirect URL so MBB-mode callers can extract the
        # cross-service-signed id_token from the query/fragment (v1.26.3).
        self.last_redirect_url = ref

        # MBB-mode short-circuit (same logic as auth0 path; legacy flow
        # may also return id_token in the URL when response_type includes it).
        if mbb_mode:
            id_tok = _extract_param_from_url(
                ref, self._brand.redirect_uri, "id_token"
            )
            if id_tok:
                return TokenSet(access_token="", refresh_token="", id_token=id_tok)
            # else fall through to normal code exchange

        auth_code = _extract_auth_code(ref, self._brand.redirect_uri)
        if not auth_code:
            raise AuthenticationError(f"Legacy: no code in: {_safe_url(ref)}")

        return await self._exchange_code(auth_code, verifier)

    async def refresh(self, refresh_token: str, code_verifier: str = "") -> TokenSet:
        """Exchange a refresh token for a fresh token set.

        Refresh endpoints differ by brand:
        - Škoda: proprietary endpoint on mysmob
        - SEAT/CUPRA: OLA endpoint (CUPRA includes client_secret)
        - VW EU/Audi: CARIAD BFF
        """
        if self._brand.name == "skoda":
            return await self._refresh_skoda(refresh_token)

        # SEAT and CUPRA both refresh via OLA endpoint
        if self._brand.name in ("seat", "cupra"):
            token_url = "https://ola.prod.code.seat.cloud.vwgroup.com/authorization/api/v1/token"
        else:
            # v2.5.12 — trigger Audi market-config refresh on refresh-token
            # path too. Throttled internally (24h TTL) so this is a no-op
            # after the first call per process. Ensures long-running HA
            # instances pick up Audi CDN updates over their lifetime, not
            # only at initial login.
            if self._brand.name == "audi":
                try:
                    from ._auth_config_resolver import (  # noqa: PLC0415
                        AuthConfigResolver,
                    )
                    _audi_resolver = AuthConfigResolver(
                        "audi",
                        hardcoded_client_id=self._brand.client_id,
                        hardcoded_qmauth_secret=_QM_SECRET,
                        hardcoded_qmauth_client_id=_QM_CLIENT_ID,
                        hardcoded_token_url=_CARIAD_TOKEN_URL,
                    )
                    await _audi_resolver.refresh_audi_market_config(self._session)
                except Exception:  # noqa: BLE001 — defense-in-depth
                    pass
            token_url = self._get_token_endpoint()

        data: dict[str, str] = {
            "client_id": self._brand.client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        if self._brand.client_secret:
            data["client_secret"] = self._brand.client_secret

        # #1012 — VW North America. The same con-veh server change that added
        # play_integrity_token to the code exchange applies to refresh, and the
        # server additionally binds the refresh to the original PKCE verifier,
        # so both travel on the refresh too. Without the token the refresh 401s;
        # without the verifier it 400s "Internal Service validation failure".
        # Both are scoped to the con-veh endpoint so the CARIAD-BFF and OLA
        # brands sharing this method are untouched. If the verifier was not
        # preserved (e.g. a token set from before this change), the refresh
        # falls through to the coordinator's full re-login rather than looping.
        if "con-veh" in token_url:
            data["play_integrity_token"] = _NA_PLAY_INTEGRITY_PLACEHOLDER
            if code_verifier:
                data["code_verifier"] = code_verifier

        # v2.5.4 (#313) — Audi + VW EU require the assertion header set
        # at the CARIAD BFF token endpoint AFTER the 2026-05-28 Azure
        # WAF migration. The header set must be sent on refresh too —
        # otherwise the access_token works for ~1h and then refresh
        # quietly starts returning 403 (the failure mode evcc PR #30292
        # documented). Other brands keep using the legacy form headers.
        # v2.5.11 — pass per-brand android_package_name (was hardcoded
        # to Audi pre-v2.5.11; latent VW-impersonates-Audi bug fixed).
        if self._brand.name in ("audi", "volkswagen"):
            headers = _cariad_token_headers(
                self._brand.user_agent,
                android_package_name=(
                    self._brand.android_package_name
                    or "de.myaudi.mobile.assistant"
                ),
            )
        else:
            headers = self._form_headers()

        async with self._session.post(
            token_url,
            timeout=_AUTH_TIMEOUT, data=data, headers=headers,
        ) as resp:
            if resp.status == 400:
                raise TokenExpiredError("Refresh token rejected — full re-login required.")
            # v2.12.4 (#438) — a 5xx on the token endpoint is a transient
            # gateway/backend fault (the VW Group Azure infra has been flaky
            # through the late-May 2026 outage), NOT a credentials problem.
            # Raising AuthenticationError here wrongly triggered the HA reauth
            # flow + filed Error-Reporter issues for a server-side blip.
            # UpstreamUnavailableError is not an AuthenticationError, so the
            # coordinator tolerates it (entities stay available via the
            # failure-tolerance window) and retries next poll instead of
            # prompting for re-login.
            if resp.status in _TRANSIENT_TOKEN_STATUSES:
                raise UpstreamUnavailableError(resp.status, self._brand.name)
            if resp.status == 401:
                # b10 — a 401 on the refresh endpoint is ``invalid_client`` (RFC
                # 6749 §5.2), i.e. a transient client-auth wobble on the shared
                # identity.vwgroup.io IDP — NOT a dead user grant (that comes
                # back as 400 → TokenExpiredError above). audi_connect saw exactly
                # this as a recurring "late-August VW token wobble" (#835/#840/
                # #843) where a hard reauth was a MISCLASSIFICATION — the token
                # had usually already rotated. Our own device-grant + MBB refresh
                # paths already treat invalid_client as retryable; harmonise the
                # IDK path so one blip self-heals next poll instead of bouncing
                # the user into reauth. A persistent 401 still reaches reauth via
                # the 3/hour token-refresh storm guard (base._refresh_tokens).
                raise TokenRefreshRetryError(
                    f"Token refresh returned HTTP {resp.status} "
                    "(invalid_client) — transient, retrying next poll"
                )
            if resp.status != 200:
                # 403 / other non-200 stay a genuine auth failure (unchanged from
                # #438): only 401 invalid_client is the evidenced-transient case.
                raise AuthenticationError(f"Token refresh returned HTTP {resp.status}")
            payload: dict[str, Any] = await resp.json()

        # #1012: the refreshed token set has to carry the verifier on, or only
        # the first refresh after a sign-in can replay it. Scoped by the same
        # con-veh marker that gates sending it, as the code exchange does, so
        # the field stays empty for every other brand.
        return self._parse_tokens(
            payload,
            fallback_refresh=refresh_token,
            code_verifier=code_verifier if "con-veh" in token_url else "",
        )

    def _skoda_identity_headers(self) -> dict[str, str]:
        """The MyŠkoda app-identity header set for the Škoda token exchange and
        refresh (#2284). Reads the HA locale and per-install id the coordinator
        mirrored onto us in __init__, but stays tolerant of an auth object built
        without __init__ (test doubles): a missing locale falls back to a valid
        ISO default inside the helper, and a missing install id is minted once and
        cached so it stays stable across exchange+refresh on the same object."""
        iid = getattr(self, "_skoda_install_id", "")
        if not iid:
            iid = str(uuid.uuid4())
            self._skoda_install_id = iid
        return skoda_app_identity_headers(
            getattr(self, "_ha_language", ""),
            getattr(self, "_ha_country", ""),
            iid,
        )

    async def _refresh_skoda(self, refresh_token: str) -> TokenSet:
        """Škoda uses a proprietary refresh endpoint."""
        url = (
            "https://mysmob.api.connect.skoda-auto.cz"
            "/api/v1/authentication/refresh-token?tokenType=CONNECT"
        )
        async with self._session.post(
            url, timeout=_AUTH_TIMEOUT,
            json={"token": refresh_token},
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                # #2284 — same app identity as the exchange above.
                **self._skoda_identity_headers(),
            },
        ) as resp:
            if resp.status == 400:
                raise TokenExpiredError("Škoda refresh token rejected.")
            # v2.12.4 (#438) — transient 5xx → upstream-unavailable, not auth.
            if resp.status in _TRANSIENT_TOKEN_STATUSES:
                raise UpstreamUnavailableError(resp.status, self._brand.name)
            if resp.status == 401:
                # b10 — same as the CARIAD refresh above: a 401 on the mysmob
                # refresh endpoint is a transient client-auth wobble, not a dead
                # token (which is 400 → TokenExpiredError). Retry next poll.
                raise TokenRefreshRetryError(
                    f"Škoda token refresh HTTP {resp.status} "
                    "(invalid_client) — transient, retrying next poll"
                )
            if resp.status != 200:
                raise AuthenticationError(f"Škoda token refresh HTTP {resp.status}")
            payload: dict[str, Any] = await resp.json()

        return self._parse_tokens(payload, fallback_refresh=refresh_token)

    # ── Auth0 Universal Login helpers ─────────────────────────────────────────

    @staticmethod
    def _extract_auth0_csrf(html: str) -> str:
        """Extract Auth0 CSRF token from page HTML (fallback if cookie missing)."""
        patterns = [
            r'"csrf"\s*:\s*"([^"]{8,})"',
            r"_csrf[\"']\s*:\s*[\"']([^\"']{8,})[\"']",
            r'name=["\']_csrf["\'][^>]+value=["\']([^"\']+)["\']',
            r'value=["\']([^"\']+)["\'][^>]+name=["\']_csrf["\']',
        ]
        for p in patterns:
            m = re.search(p, html)
            if m:
                return m.group(1)
        return ""

    async def _submit_auth0_callback(self, html: str) -> str | None:
        """Parse Auth0 form_post response and POST to /login/callback.

        After /usernamepassword/login, Auth0 returns an HTML page with:
          <form method="post" action="https://identity.vwgroup.io/login/callback">
            <input name="wctx" value="...">
            <input name="wresult" value="...">
          </form>
        We must POST these fields to continue the flow.
        """
        parser = _CSRFParser()
        parser.feed(html)

        # Also try regex for the hidden fields
        for tag in re.finditer(r"<input[^>]+>", html, re.IGNORECASE):
            t = tag.group(0)
            if 'type="hidden"' not in t.lower() and "type='hidden'" not in t.lower():
                continue
            nm = re.search(r'name=["\']([^"\']+)["\']', t)
            vm = re.search(r'value=["\']([^"\']*)["\']', t)
            if nm:
                parser.fields[nm.group(1)] = vm.group(1) if vm else ""

        if not parser.form_action and not parser.fields:
            # Might be a direct JSON response with location
            m = re.search(r'"location"\s*:\s*"([^"]+)"', html)
            if m:
                return m.group(1)
            _LOGGER.warning("Auth0 callback: no form fields in response (len=%d)", len(html))
            return None

        callback_url = parser.form_action or f"{self._idk_base}/login/callback"
        if not callback_url.startswith("http"):
            callback_url = self._idk_base + callback_url

        _LOGGER.debug("IDK Auth0: posting callback to %s fields=%s",
                      _safe_url(callback_url), list(parser.fields.keys()))

        async with self._session.post(
            callback_url,
            timeout=_AUTH_TIMEOUT,
            data=parser.fields,
            headers=self._form_headers(),
            allow_redirects=False,
        ) as resp:
            location = resp.headers.get("Location", "")
            _LOGGER.debug("IDK Auth0: callback status=%s location=%s",
                          resp.status, _safe_url(location))
            return location if location else None

    async def _follow_to_app_redirect_get(
        self, start_url: str, app_prefix_full: str
    ) -> str | None:
        """Follow GET redirects from a URL until we reach the app:// URI."""
        prefix = app_prefix_full.split("://")[0] + "://"
        location = start_url

        for _ in range(15):
            if location.startswith(prefix):
                return location
            if not location.startswith("http"):
                # Relative or app:// — return as-is
                return location if location.startswith(prefix) else None

            async with self._session.get(
                location,
                timeout=_AUTH_TIMEOUT,
                headers=self._base_headers(),
                allow_redirects=False,
            ) as resp:
                new_loc = resp.headers.get("Location", "")
                if resp.status in (301, 302, 303, 307, 308) and new_loc:
                    location = new_loc
                elif location.startswith(prefix):
                    return location
                else:
                    # Read body in case it's another form_post
                    body = await resp.text(errors="replace")
                    if "<form" in body.lower():
                        next_loc = await self._submit_auth0_callback(body)
                        if next_loc:
                            location = next_loc
                            continue
                    break

        return location if location.startswith(prefix) else None

    # ── Legacy signin-service helpers ─────────────────────────────────────────



    async def _follow_to_app_redirect(
        self, url: str, data: dict[str, str], app_prefix_full: str
    ) -> str | None:
        """POST data, then follow HTTP 302 redirects until we hit the app URI."""
        prefix = app_prefix_full.split("://")[0] + "://"
        async with self._session.post(
            url,
            timeout=_AUTH_TIMEOUT, data=data, headers=self._form_headers(), allow_redirects=False
        ) as resp:
            if resp.status == 200:
                body = await resp.text()
                body_lc = body.lower()
                if "terms-and-conditions" in body_lc:
                    raise TermsAndConditionsError()
                if "marketing" in body_lc and "consent" in body_lc:
                    raise MarketingConsentError()
                # v2.2.0 (#183 follow-on) — Email-OTP discrimination
                # (must come BEFORE the generic 2FA check; Email-OTP
                # bodies also contain "two-factor" boilerplate from the
                # IDP template).
                if any(m in body_lc for m in ("email-otp", "email-code", "send-email-code")):
                    raise EmailTwoFactorRequiredError()
                if "two-factor" in body_lc or "2fa" in body_lc:
                    raise TwoFactorRequiredError()
                raise AuthenticationError("Unexpected non-redirect after password submission.")
            if resp.status == 429:
                raise RateLimitError()
            if resp.status == 401:
                raise AuthenticationError("Password rejected — wrong credentials.")
            if resp.status not in (302, 303, 301, 307, 308):
                body = await resp.text()
                raise AuthenticationError(
                    f"Password POST returned HTTP {resp.status} at "
                    f"{_safe_url(url)} (body {len(body)} chars)"
                )
            raw_loc = resp.headers.get("Location", "")
            location = _make_absolute(url, raw_loc) if raw_loc else ""
            current_base = url
            _LOGGER.debug(
                "IDK legacy: password POST status=%s location=%s",
                resp.status, _safe_url(location) if location else "(none)",
            )
            if not location:
                raise AuthenticationError(
                    f"Password POST returned {resp.status} but no Location header."
                )

        # Follow redirect chain until app:// or max 10 hops
        for _ in range(10):
            if not location:
                _LOGGER.debug("IDK legacy: empty location in redirect chain")
                break
            # Capture user_id from redirect URL (SEAT/CUPRA pattern from pycupra)
            if "user_id" in location:
                uid = parse_qs(urlparse(location).query).get("user_id", [""])[0]
                if uid:
                    self.user_id = uid
                    _LOGGER.debug(
                        "IDK: captured user_id from redirect (present=%s)", bool(uid)
                    )
            if location.startswith(prefix):
                return location
            # v2.2.0 / v2.5.1 — Consent-wall detection (symmetric with
            # Auth0 flow above). v2.5.1 adds auto-skip via evcc-style
            # OIDC callback follow (PR #29980, our #309).
            if "terms-and-conditions" in location:
                raise TermsAndConditionsError()
            _consent_markers = (
                "consent/marketing",
                "/u/consent",
                "cupraid.vwgroup.io",
                "skoda-id.vwgroup.io",
                "skodaid.vwgroup.io",
                "audi-id.vwgroup.io",
                "myaudi.de/consent",
            )
            if any(marker in location for marker in _consent_markers):
                skipped = await self._skip_marketing_consent(location)
                if skipped:
                    _LOGGER.info(
                        "IDK legacy: marketing-consent auto-skipped (#309) → %s",
                        _safe_url(skipped),
                    )
                    location = skipped
                    continue
                _LOGGER.warning(
                    "IDK legacy: consent wall at %s — auto-skip failed, "
                    "raising MarketingConsentError",
                    _safe_url(location),
                )
                raise MarketingConsentError()
            _LOGGER.debug("IDK legacy: following redirect → %s", _safe_url(location))
            async with self._session.get(
                location,
                timeout=_AUTH_TIMEOUT, headers=self._base_headers(), allow_redirects=False
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    raw_next = resp.headers.get("Location", "")
                    current_base = location
                    location = _make_absolute(current_base, raw_next) if raw_next else ""
                elif location.startswith(prefix):
                    return location
                else:
                    _LOGGER.debug(
                        "IDK legacy: redirect chain ended — status=%s url=%s",
                        resp.status, _safe_url(location),
                    )
                    break

        return location if location.startswith(prefix) else None

    async def _exchange_code(self, code: str, verifier: str) -> TokenSet:
        """POST authorization code + PKCE verifier → tokens.

        Each brand uses a different token exchange mechanism:
        - VW EU / Audi: CARIAD BFF (standard OAuth)
        - CUPRA: IDK /oidc/v1/token (standard OAuth + client_secret)
        - SEAT: OLA /authorization/api/v1/token (standard OAuth, no secret)
        - Škoda: proprietary JSON API on mysmob (not OAuth)
        """
        if self._brand.name == "skoda":
            return await self._exchange_code_skoda(code, verifier)

        # v2.5.6 — APK-primary auth config with competitor fallback. The
        # resolver loads values from .app-atlas-apk-cache/{brand}.json
        # when available; falls back to v2.5.4 hardcoded constants if not.
        # v2.5.7 R2 — also pass the PRIOR qmauth pair as last-resort
        # fallback in case VW rotates again and we haven't ported the
        # new value yet.
        resolver = AuthConfigResolver(
            self._brand.name,
            hardcoded_client_id=self._brand.client_id,
            hardcoded_qmauth_secret=_QM_SECRET,
            hardcoded_qmauth_client_id=_QM_CLIENT_ID,
            hardcoded_token_url=_CARIAD_TOKEN_URL,
            prior_qmauth_secret=_QM_PRIOR_SECRET,
            prior_qmauth_client_id=_QM_PRIOR_CLIENT_ID,
            user_client_id_override=self._user_client_id_override,
        )
        # v2.5.7 R3 — try OIDC discovery for the token URL before
        # falling back to APK / hardcoded values. Best-effort: a
        # discovery failure silently uses whatever ``token_url()``
        # already returns. Throttled to once per hour per brand via
        # module-level cache so this adds zero extra latency on
        # repeated polls within the TTL window.
        if self._brand.name in ("audi", "volkswagen"):
            try:
                await resolver.refresh_via_discovery(self._session)
            except Exception:  # noqa: BLE001 — defense-in-depth
                pass
        # v2.5.12 — wire up the v2.5.11 Audi market-config layer.
        # Throttled to once per 24 h per (country, language) — first
        # call per HA process startup fetches the CDN, subsequent calls
        # within the TTL are a no-op. Only Audi brand actually fetches
        # (resolver.refresh_audi_market_config() returns {} for non-Audi).
        if self._brand.name == "audi":
            try:
                await resolver.refresh_audi_market_config(self._session)
            except Exception:  # noqa: BLE001 — defense-in-depth
                pass
        token_url = (
            resolver.token_url()
            if self._brand.name in ("audi", "volkswagen")
            else self._get_token_endpoint()
        )

        # v2.5.6 — OAuth client_id fallback chain. The retro-mining of
        # the 2026-05-27 APKs surfaced UUID@apps_vw-dilab_com values
        # that aren't our hardcoded canonical client_id but ARE in the
        # official app's DEX (purpose unknown — possibly region-specific
        # or new post-WAF preferred). We try the hardcoded canonical
        # first (worked for years; multi-source verified), then the APK
        # alternates, and only fail if ALL candidates return 4xx.
        # v2.14.11 — non-Audi/VW brands now ALSO walk their client_id chain
        # (canonical first, then ``_ALTERNATE_CLIENT_IDS[brand]``), but
        # WITHOUT the qmauth assertion layer (their IDPs don't sign one).
        #
        # v2.5.7 R2 — combined client_id × qmauth attempts list. For
        # CARIAD-BFF brands we build the Cartesian product of:
        #   - OAuth client_id chain (canonical + APK alternates)
        #   - qmauth chain (current + prior, in case VW re-rotated)
        # The size depends on the brand: Audi has 3 client_ids × 2 qmauth
        # tuples = 6, VW EU 4 × 2 = 8 (#1712's log: attempts #0–#6 moving on,
        # then the last one failing). The first 200 short-circuits the rest.
        if self._brand.name in ("audi", "volkswagen"):
            client_id_chain = resolver.oauth_client_id_chain()
            qmauth_chain = resolver.qmauth_chain()
            attempts: list[tuple[str, str, str]] = [
                (cid, qm_s, qm_c)
                for cid in client_id_chain
                for (qm_s, qm_c) in qmauth_chain
            ]
            _LOGGER.debug(
                "Token exchange (v2.5.7 resolver): brand=%s attempts=%d url=%s prov=%s",
                self._brand.name, len(attempts), token_url,
                resolver.provenance(),
            )
        else:
            # v2.14.11 — non-CARIAD brands (Skoda/SEAT/CUPRA/…) now also fall
            # back through their atlas alternates instead of being single-shot.
            # SAFETY: the proven hardcoded primary is tried FIRST, then the
            # ``_ALTERNATE_CLIENT_IDS[brand]`` alternates only if it 4xx's.
            # (We do NOT reuse oauth_client_id_chain() order verbatim here
            # because it appends the canonical LAST — fine for Audi/VW where
            # the APK cache surfaces the primary early, but these brands have
            # no APK cache, so we must pin the primary to the front.) They
            # carry NO qmauth assertion, so the qmauth tuple stays empty and
            # the header branch below uses ``_form_headers()`` unchanged.
            _primary = self._brand.client_id
            _alts = [
                cid for cid in resolver.oauth_client_id_chain()
                if cid != _primary
            ]
            client_id_chain = [_primary, *_alts]
            attempts = [(cid, "", "") for cid in client_id_chain]

        last_error: AuthenticationError | None = None
        # #1712 — the qmauth secrets that have drawn the attestation answer.
        # The chain carries the PRIOR qmauth pair on purpose (VW re-rotations),
        # and a stale secret plausibly earns the same answer, so one hit is not
        # yet proof of the wall. Every secret in the chain refused is.
        _qm_secrets = {qm_s for (_cid, qm_s, _qmc) in attempts}
        _attested_qm: set[str] = set()
        for idx, (client_id, qm_secret, qm_client_id) in enumerate(attempts):
            data: dict[str, str] = {
                "client_id": client_id,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._brand.redirect_uri,
                "code_verifier": verifier,
            }
            if self._brand.client_secret:
                data["client_secret"] = self._brand.client_secret

            # #1012 — VW North America. Since 2026-07-30 the con-veh token
            # endpoint (which proxies to CarnetSPAuthorizationServer /azs) has
            # required a ``play_integrity_token`` form field on the grant.
            # Without it the exchange returns exactly HTTP 401
            # {"errorCode":"INVALID_REQUEST","origin":"CarnetSPAuthorizationServer"},
            # which is what two US owners reported after their sign-in itself
            # succeeded. VW only checks the field is PRESENT, not that it is a
            # valid Play Integrity attestation, so a placeholder satisfies it
            # (confirmed against two independently-maintained live NA clients).
            # Scoped to the con-veh host by the token-url marker so the other
            # brands sharing this branch (Skoda/SEAT/CUPRA) are untouched, and
            # so the day VW starts validating the token this simply 401s again
            # rather than doing anything unsafe.
            if "con-veh" in self._get_token_endpoint():
                data["play_integrity_token"] = _NA_PLAY_INTEGRITY_PLACEHOLDER

            # v2.5.7 R2 — assertion headers signed with this attempt's qmauth.
            # v2.5.11 — per-brand x-android-package-name (was hardcoded to
            # Audi value pre-v2.5.11; latent VW-impersonation bug fixed).
            if self._brand.name in ("audi", "volkswagen"):
                headers = _cariad_token_headers(
                    self._brand.user_agent,
                    qmauth_secret=qm_secret,
                    qmauth_client_id=qm_client_id,
                    android_package_name=(
                        self._brand.android_package_name
                        or "de.myaudi.mobile.assistant"
                    ),
                )
            else:
                headers = self._form_headers()

            try:
                async with self._session.post(
                    token_url,
                    timeout=_AUTH_TIMEOUT, data=data, headers=headers,
                ) as resp:
                    if resp.status == 200:
                        if idx > 0:
                            _LOGGER.info(
                                "Token exchange (%s): fallback attempt #%d "
                                "succeeded (client_id=%s..%s, qmauth_cid=%s) — "
                                "primary candidates 4xx'd",
                                self._brand.name, idx,
                                client_id[:8] if client_id else "?",
                                client_id[-4:] if client_id else "?",
                                qm_client_id or "n/a",
                            )
                        payload: dict[str, Any] = await resp.json()
                        # #1012 — persist the PKCE verifier on the token set for
                        # the con-veh brands, whose refresh grant requires it
                        # replayed. Left empty for everyone else.
                        _keep_verifier = (
                            verifier if "con-veh" in self._get_token_endpoint()
                            else ""
                        )
                        return self._parse_tokens(
                            payload, code_verifier=_keep_verifier
                        )
                    body = await resp.text()
                    # v2.5.7 (#313 follow-on / 502 storm 2026-05-29) — 5xx
                    # responses from the CARIAD-BFF mean the VW backend is
                    # flapping (Azure WAF + upstream Azure incidents), NOT
                    # that the credentials are wrong. Raise the dedicated
                    # ``UpstreamUnavailableError`` so the config-flow /
                    # repair UI surfaces a non-credentials message and
                    # users do NOT reconfigure the integration in a panic.
                    # The _request retry layer handles its own 5xx retries
                    # at the API call layer; the auth path here doesn't
                    # retry because PKCE codes are single-use (a retry
                    # would just hit "code already used").
                    if 500 <= resp.status < 600:
                        _LOGGER.warning(
                            "Token exchange (%s): upstream HTTP %d — VW "
                            "backend flapping. Not a credentials issue.",
                            self._brand.name, resp.status,
                        )
                        raise UpstreamUnavailableError(
                            resp.status, brand=self._brand.name,
                        )
                    # #1165/#659 — VW North America put its con-veh SIGN-IN token
                    # exchange behind Play-Integrity attestation (~2026-07-30). It
                    # 401s with a CarnetSP INVALID_REQUEST body BEFORE any vehicle
                    # read, so without this it looked exactly like a wrong password
                    # and NA owners looped re-entering credentials. Fail fast (no
                    # client_id retry beats an attestation wall) with a dedicated
                    # error so the config flow can show the real reason.
                    if (
                        resp.status in (400, 401)
                        and "con-veh" in token_url
                        and "CarnetSP" in body
                    ):
                        _LOGGER.warning(
                            "Token exchange (%s): VW North America sign-in blocked "
                            "by device attestation (HTTP %d, CarnetSP). Not a "
                            "credentials issue.",
                            self._brand.name, resp.status,
                        )
                        raise NorthAmericaAttestationError(
                            "VW North America sign-in blocked by device "
                            f"attestation (HTTP {resp.status})"
                        )
                    # #1712 — the EU twin of the wall above. The login
                    # succeeded (code in hand); the exchange rejects the
                    # headers we sign it with. Only Audi/VW sign assertion
                    # headers, so only they are judged by this answer. The
                    # shipping app no longer carries the qmauth scheme at all
                    # (see ``EuropeAttestationError``), so once every qmauth
                    # secret has drawn this answer the remaining client_id
                    # candidates cannot change it: stop there instead of
                    # spending the whole chain (six rejected sign-ins per
                    # login on Audi, eight on VW EU; a refresh that fails
                    # falls back to a login).
                    if (
                        self._brand.name in ("audi", "volkswagen")
                        and resp.status in (400, 401)
                        and oauth_error_code(body).lower()
                        == _EU_ATTESTATION_ERROR
                    ):
                        _attested_qm.add(qm_secret)
                    if _attested_qm and _attested_qm >= _qm_secrets:
                        _LOGGER.warning(
                            "Token exchange (%s): sign-in blocked by VW device "
                            "attestation (HTTP %d, %s). The login itself "
                            "succeeded — this is not a credentials issue, and "
                            "no retry can pass it.",
                            self._brand.name, resp.status, _EU_ATTESTATION_ERROR,
                        )
                        raise EuropeAttestationError(
                            "Sign-in blocked by VW device attestation "
                            f"(HTTP {resp.status}, {_EU_ATTESTATION_ERROR})"
                        )
                    # 4xx → try next (client_id, qmauth) attempt.
                    if 400 <= resp.status < 500 and idx < len(attempts) - 1:
                        _LOGGER.debug(
                            "Token exchange (%s) attempt #%d (client_id=%s..%s, "
                            "qmauth_cid=%s) rejected HTTP %d — trying next",
                            self._brand.name, idx,
                            client_id[:8] if client_id else "?",
                            client_id[-4:] if client_id else "?",
                            qm_client_id or "n/a",
                            resp.status,
                        )
                        last_error = AuthenticationError(
                            _token_exchange_detail(resp.status, body)
                        )
                        continue
                    raise AuthenticationError(
                        _token_exchange_detail(resp.status, body)
                    )
            except (AuthenticationError, UpstreamUnavailableError):
                raise

        # Chain exhausted without success.
        raise last_error or AuthenticationError(
            "Token exchange: all client_id × qmauth candidates exhausted"
        )

    async def _exchange_code_skoda(self, code: str, verifier: str) -> TokenSet:
        """Škoda uses a proprietary token exchange — not standard OAuth."""
        url = (
            "https://mysmob.api.connect.skoda-auto.cz"
            "/api/v1/authentication/exchange-authorization-code?tokenType=CONNECT"
        )
        payload = {
            "code": code,
            "redirectUri": self._brand.redirect_uri,
            "verifier": verifier,
        }
        _LOGGER.debug("Škoda token exchange: %s", _safe_url(url))
        async with self._session.post(
            url, timeout=_AUTH_TIMEOUT, json=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                # #2284 — present the MyŠkoda app's full identity (incl. the app
                # User-Agent, which overrides the brand UA here) so the exchange
                # looks like the app, not a bare client. The read endpoints accept
                # our token without it, but this call is the one that started
                # answering 403 while the app kept working.
                **self._skoda_identity_headers(),
            },
        ) as resp:
            if resp.status != 200:
                body = await resp.text()
                # #2284 — the label says whether the answer carried an error
                # code, was JSON without one, or was not JSON at all. Only a
                # code-shaped value is ever shown, see ``oauth_error_code``.
                _exchange_err = AuthenticationError(
                    f"Škoda token exchange failed HTTP {resp.status} "
                    f"(body {len(body)} chars) — {oauth_error_label(body)}"
                )
                _exchange_err.status = resp.status  # #2284
                raise _exchange_err
            data: dict[str, Any] = await resp.json()

        return self._parse_tokens(data)

    async def _skip_marketing_consent(self, consent_url: str) -> str | None:
        """Auto-skip the optional VW/Audi marketing-consent interstitial (v2.5.1).

        Python port of evcc PR #29980 (`skipMarketingConsent`, merged
        2026-05-17, MIT). VW periodically interjects an optional consent
        page after an otherwise successful login. The page URL carries an
        OIDC ``callback=https://...`` query parameter that — when followed
        — completes the login WITHOUT granting marketing scopes (the
        "not now" path). This recovers transparently instead of forcing
        the user through a Repair flow.

        Args:
            consent_url: The full URL of the consent interstitial that
                we landed on in the redirect chain.

        Returns:
            The next ``Location`` header from following the callback URL,
            or ``None`` if auto-skip is not possible (callback missing,
            network error, unexpected response).
        """
        parsed = urlparse(consent_url)
        callback = parse_qs(parsed.query).get("callback", [""])[0]
        if not callback:
            _LOGGER.debug(
                "IDK consent-skip: no callback param in %s — cannot auto-skip",
                _safe_url(consent_url),
            )
            return None

        cb_url = _make_absolute(consent_url, callback)
        # Same guard as the EU Data Act port of this method, and for the same
        # reason: ``callback`` comes out of the consent page's own URL, so it is
        # chosen by a remote party, and the next line fetches it with this
        # client's headers. Accept the host that served the consent page (which
        # is what a relative callback resolves to) and vwgroup.io with its
        # subdomains, where the brand IDPs and the measured callbacks live.
        # Refuse everything else and fall through to the caller's existing
        # "cannot auto-skip" path rather than inventing a new failure.
        _consent_host = urlparse(consent_url).hostname or ""
        if not is_https_on_domains(cb_url, _consent_host, "vwgroup.io"):
            _LOGGER.debug(
                "IDK consent-skip: off-domain callback target on %s — not"
                " following it",
                _safe_url(consent_url),
            )
            return None
        try:
            async with self._session.get(
                cb_url,
                timeout=_AUTH_TIMEOUT,
                headers=self._base_headers(),
                allow_redirects=False,
            ) as cb_resp:
                next_loc = cb_resp.headers.get("Location", "")
                _LOGGER.debug(
                    "IDK consent-skip: callback %s → status=%s next=%s",
                    _safe_url(cb_url), cb_resp.status,
                    _safe_url(next_loc) if next_loc else "(none)",
                )
                if not next_loc:
                    return None
                return _make_absolute(cb_url, next_loc)
        except (InvalidURL, Exception) as exc:  # noqa: BLE001
            _LOGGER.warning(
                "IDK consent-skip: callback GET failed — %s",
                type(exc).__name__,
            )
            return None

    def _get_token_endpoint(self) -> str:
        """Return the correct token endpoint for the current brand.

        v2.3.0 — per-instance override wins over the brand-name lookup.
        VW NA constructs IDKAuth with ``token_url_override=
        f"{api_base}/oidc/v1/token"`` so the token-exchange + refresh
        calls go to the NA-specific con-veh.net host, not to the EU
        emea.bff.cariad.digital fallback.

        v2.5.4 (#313) — VW shut down the legacy ``/login/v1/idk/token``
        BFF endpoint at the Azure WAF layer on 2026-05-28. Audi + VW EU
        now use the OIDC-style ``/auth/v1/idk/oidc/token`` replacement.
        Cross-references: evcc PR #30277 + #30292 (MIT),
        volkswagencarnet PR #331, upstream/ioBroker.vw-connect.
        """
        if self._token_url_override:
            return self._token_url_override
        if self._brand.name == "cupra":
            return f"{_IDK_BASE}/oidc/v1/token"
        if self._brand.name == "seat":
            return "https://ola.prod.code.seat.cloud.vwgroup.com/authorization/api/v1/token"
        # VW EU, Audi, and others: CARIAD BFF — v2.5.4 migrated URL.
        return _CARIAD_TOKEN_URL

    def _parse_tokens(
        self,
        payload: dict[str, Any],
        fallback_refresh: str = "",
        code_verifier: str = "",
    ) -> TokenSet:
        """Parse token response into a TokenSet.

        Handles both snake_case (OAuth standard) and camelCase (Škoda proprietary).

        v2.11.3 — defensive ``fallback_refresh``: some IDK refresh-token
        responses return a fresh ``access_token`` but NO ``refresh_token``
        (the existing one stays valid for the rotation lifetime). Without
        the fallback the integration crashed with a hard ``AuthenticationError``
        and forced a full re-login. When the caller passes the previous
        refresh-token as ``fallback_refresh`` we keep using it instead of
        failing.
        """
        access = payload.get("access_token") or payload.get("accessToken")
        refresh = (
            payload.get("refresh_token")
            or payload.get("refreshToken")
            or fallback_refresh
        )
        id_tok = payload.get("id_token") or payload.get("idToken") or ""
        if not access:
            raise AuthenticationError(
                f"Token response missing access_token: {list(payload)}"
            )
        if not refresh:
            raise AuthenticationError(
                f"Token response missing refresh_token (no fallback): {list(payload)}"
            )
        return TokenSet(
            access_token=access,
            refresh_token=refresh,
            id_token=id_tok,
            # #1012: carried only when the caller passes it. Two callers do, the
            # con-veh code exchange and the con-veh refresh, which hands on the
            # one it was given, so it survives the whole token lifetime.
            code_verifier=code_verifier,
        )

    @staticmethod
    def _parse_csrf(html: str) -> _CSRFParser:
        parser = _CSRFParser()
        parser.feed(html)
        return parser

    @staticmethod
    def _parse_csrf_robust(html: str) -> _CSRFParser:
        """Parse CSRF from IDK login page — handles multiple page structures.

        IDK has changed their login page over the years:
        - Classic (2022): <input type="hidden" name="_csrf" value="...">
        - Modern (2024+): CSRF embedded in <script> JSON block
        - Also tries regex fallback for all hidden inputs.
        """
        parser = _CSRFParser()
        parser.feed(html)

        # Fallback 1 — regex over ALL hidden inputs (HTMLParser can miss JS-rendered)
        for tag in re.finditer(r"<input[^>]+>", html, re.IGNORECASE):
            t = tag.group(0)
            if 'type="hidden"' not in t.lower() and "type='hidden'" not in t.lower():
                continue
            nm = re.search(r'name=["\']([^"\']+)["\']', t)
            vm = re.search(r'value=["\']([^"\']*)["\']', t)
            if nm:
                parser.fields[nm.group(1)] = vm.group(1) if vm else ""

        # Fallback 2 — form action via regex
        if not parser.form_action:
            fm = re.search(r'action=["\']([^"\']+/login/[^"\']+)["\']', html)
            if fm:
                parser.form_action = fm.group(1)

        # Fallback 3 — CSRF in JSON/script blocks (modern IDK SPA pages)
        # e.g.: {"_csrf":"token","hmac":"hexval",...}
        # or:   window.__STORE__ = {...,"csrf":"token",...}
        if not parser.fields.get("_csrf"):
            for pattern in [
                r'"_csrf"\s*:\s*"([^"]{8,})"',
                r'"csrf"\s*:\s*"([^"]{8,})"',
                r'"csrfToken"\s*:\s*"([^"]{8,})"',
            ]:
                m = re.search(pattern, html)
                if m:
                    parser.fields["_csrf"] = m.group(1)
                    _LOGGER.debug("IDK: _csrf extracted via JSON pattern")
                    break

        if not parser.fields.get("hmac"):
            m = re.search(r'"hmac"\s*:\s*"([0-9a-fA-F]{20,})"', html)
            if m:
                parser.fields["hmac"] = m.group(1)
                _LOGGER.debug("IDK: hmac extracted via JSON pattern")

        return parser

    def _learn_signin_client_id(self, login_url: str) -> None:
        """Adopt the client id from the signin URL we actually landed on.

        The sign-in page lives at ``.../signin-service/v1/<client-id>[/...]``.
        That id is not necessarily the OAuth client we authorized with: VW North
        America proxies through ``con-veh``, which runs its own inner flow with
        its own client, so the page belongs to that one. We only ever use this
        value to rebuild a URL when the served page has no parseable form
        action, but getting it wrong there produces an unresolvable-client HTTP
        500 that reads like an outage. An explicit constructor override still
        wins, and anything unparseable leaves the configured value untouched.
        """
        if self._signin_client_id_override:
            return
        path = urlparse(login_url).path
        marker = "/signin-service/v1/"
        idx = path.find(marker)
        if idx == -1:
            return
        candidate = path[idx + len(marker):].split("/", 1)[0].strip()
        # Guard against the trailing "signin" segment some deployments use
        # (".../signin-service/v1/signin/<client-id>") and against junk.
        if candidate == "signin":
            rest = path[idx + len(marker) + len("signin/"):]
            candidate = rest.split("/", 1)[0].strip()
        if not candidate or len(candidate) < 8:
            return
        if candidate != self._signin_client_id:
            _LOGGER.debug(
                "IDK: adopting signin client id from the landed URL (%s -> %s)",
                self._signin_client_id[:12], candidate[:12],
            )
            self._signin_client_id = candidate

    def _base_headers(self) -> dict[str, str]:
        return {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "de-de",
            "User-Agent": self._brand.user_agent,
        }

    def _form_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json,text/html,*/*",
            "User-Agent": self._brand.user_agent,
        }
