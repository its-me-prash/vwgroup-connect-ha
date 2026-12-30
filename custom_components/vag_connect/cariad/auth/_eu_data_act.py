"""VW EU Data Act portal connector — cookie-session login + ZIP data delivery.

v2.12.0 (#388 swebachus / #393 SniperWCW) — the only third-party auth path
left open for VW passenger cars. Live-tested 2026-06-07: every token-based
WeConnect route is closed (hybrid response_type → Auth0 403, code-flow token
exchange needs a client_secret we don't have, device-grant → 403
unauthorized_client). The EU Data Act portal is the one route VW must keep
open under Regulation (EU) 2023/2854 Arts. 4-6.

Architecture (fundamentally different from our token-based BFF clients):
  1. OIDC authorization-code login against identity.vwgroup.io, but the
     portal's OWN backend (``/services/callbacklogin``) consumes the code
     and sets **session cookies**. We never exchange the code ourselves —
     the portal is a confidential Auth0 client; we can't.
  2. Authenticated reads go to ``{portal}/proxy_api/...`` using those
     cookies, returning ZIP archives with a JSON dataset inside.
  3. The dataset is keyed by EU Data Act field names; we map a curated
     subset onto our ``VehicleData`` model.

Trade-offs (documented for users): read-only (no remote commands),
~15-minute data cadence, and the user must enable a one-time "continuous
data request" on the portal first.

Login mechanics + endpoint paths adapted from MIT-licensed community
projects (the CarConnectivity / Home Assistant VW EU Data Act connectors)
that independently reverse-engineered the portal's public web flow.
Attribution in LEGAL.md.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import logging
import math
import os
import re
import time
import uuid
import zipfile
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from aiohttp import ClientConnectionError, ClientSession, ClientTimeout

from .._util import (
    SOC_TS_FUTURE_MARGIN_S,
    drop_charge_sentinel,
    drop_odometer_sentinel,
    is_https_on_domains,
    retry_after_seconds,
)
from ..exceptions import (
    AuthenticationError,
    CariadError,
    EmailTwoFactorRequiredError,
    MarketingConsentError,
    PortalInteractionRequiredError,
    TermsAndConditionsError,
    TwoFactorRequiredError,
    UpstreamUnavailableError,
)
from ..models import VehicleData
from ._data_act_scraper import pick_active_15min_identifier

_LOGGER = logging.getLogger(__name__)

_PORTAL_BASE = "https://eu-data-act.vwgroup-datahub.com"
# The portal's previous host. It answers 301 to ``_PORTAL_BASE`` since
# 2026-11-16; kept only as an exact allowlist entry (see ``_LOGIN_HOSTS``).
_LEGACY_PORTAL_HOST = "eu-data-act.drivesomethinggreater.com"
_IDENTITY_BASE = "https://identity.vwgroup.io"
# #465 — the migrated brands' identity provider since the 2026-12 portal
# "IDK 2.0" migration (Audi/Škoda/Bentley moved here; the rest stay on
# _IDENTITY_BASE). The portal's brand-login servlet routes each brand to the
# right one, and a migrated brand's authorize + sign-in + OAuth-resume hops all
# run here — so this host MUST be a login host (see ``_LOGIN_HOSTS``) or the
# redirect-follow would refuse the whole migrated chain.
_IDENTITY_NEW_BASE = "https://group.identity.vwgroup.io"
_AUTHORIZE_URL = f"{_IDENTITY_BASE}/oidc/v1/authorize"
_PORTAL_REDIRECT_URI = f"{_PORTAL_BASE}/login"
# The portal's brand-login servlet. With ``brand=<ENUM>&method=login`` it 302s
# to the per-brand authorize URL (the portal picks old vs migrated IdP) AND sets
# the ``login_nonce`` cookie the migrated callback later checks (#465). This is
# the login entry point since the migration; the self-built _AUTHORIZE_URL above
# is the fallback for when the servlet does not answer.
_AUTH_START_PATH = "/services/redirect/authentication"
# The two identity-provider hosts, old and migrated. Used to validate the
# servlet's authorize URL, to allow the credential POST (IdP only), and (below)
# as login-redirect hosts.
_IDENTITY_HOSTS: frozenset[str] = frozenset({
    (urlparse(_IDENTITY_BASE).netloc or "").lower(),
    (urlparse(_IDENTITY_NEW_BASE).netloc or "").lower(),
})

# v2.12.0 — per-brand EU Data Act portal OAuth config. The portal serves
# the whole VW Group, but the OAuth client + the brand suffix in the
# ``state`` (``{country}__{language}__{BRAND}``) select which brand's
# vehicles the account sees. The portal connector is wired as a fallback
# in every brand's auth chain (see api/base.py), so it must pick the
# right config per brand — otherwise a CUPRA falling through to the
# portal would authenticate with VW's client + state.
#
# client_id sources / verification (2026-06-07):
#   - VW: 9b58543e — community-proven, end-to-end on #388.
#   - CUPRA/SEAT: f85e5b69 — from the community EUDA constants, scope
#     "openid profile cars". Both client+state combos handshake-verified
#     (302 → signin).
# Load-balancer / infrastructure cookies the portal sets on its OWN domain even
# for an ANONYMOUS session. An authenticated cookie session also carries a real
# session cookie here; if the portal-domain jar holds ONLY these, the login never
# authenticated (the #1340 shape). (#1340 login-success hardening)
_PORTAL_INFRA_COOKIES: frozenset[str] = frozenset({"affinity"})


def _domain_covers_host(cookie_domain: str, host: str) -> bool:
    """True if a cookie scoped to *cookie_domain* would be sent to *host* — the
    cookie's domain is the host itself OR a parent of it. A bare substring test
    misses a PARENT-domain cookie (e.g. ``.vwgroup-datahub.com`` for host
    ``eu-data-act.vwgroup-datahub.com``) and would then false-flag a real
    authenticated session as anonymous. (#1340 login-success hardening)
    """
    d = (cookie_domain or "").lstrip(".")
    return bool(d) and (host == d or host.endswith("." + d))

# Brands not listed fall back to the VW entry with a brand-derived state
# suffix; account-level verification for those follows in a later release.
_EUDA_VW = {
    "client_id": "9b58543e-1c15-4193-91d5-8a14145bebb0@apps_vw-dilab_com",
    "scope": "openid cars profile",
    "state_brand": "VOLKSWAGEN_PASSENGER_CARS",
}
_EUDA_CUPRA_SEAT = {
    "client_id": "f85e5b69-e3b2-43aa-9c0d-1b7d0e0b576f@apps_vw-dilab_com",
    "scope": "openid profile cars",
}
# #1340 (@cyrano330) — Audi, Škoda and Bentley each have their OWN EU Data Act
# portal OIDC client. Reusing the VW client made login "succeed" (it lands on the
# portal host) while leaving the session ANONYMOUS, so every proxy_api data read
# 401'd. Each id is grounded from the portal's per-brand login redirect — the
# authorize call for that brand 302s to identity.vwgroup.io/signin-service/<id> —
# and is the same id every other EU-Data-Act reader uses.
_EUDA_AUDI_CLIENT_ID = "cc29b87a-5e9a-4362-aecf-5adea6b01bbb@apps_vw-dilab_com"
_EUDA_SKODA_CLIENT_ID = "3ea88bf9-1d4e-4a68-b3ad-4098c1f1d246@apps_vw-dilab_com"
_EUDA_BENTLEY_CLIENT_ID = "d38aac0f-3d89-4a63-8538-b75b31322c7b@apps_vw-dilab_com"
_EUDA_BRANDS: dict[str, dict[str, str]] = {
    "volkswagen": _EUDA_VW,
    # #1316 — VW Commercial Vehicles (Nutzfahrzeuge): SAME portal client as
    # passenger VW, only the state_brand differs. Must be explicit — the unknown-
    # brand fallback (~L3489) would build "VOLKSWAGEN_COMMERCIAL" (brand.upper()),
    # missing the "_VEHICLES" suffix the live-confirmed state needs (2026-09-02).
    "volkswagen_commercial": {**_EUDA_VW, "state_brand": "VOLKSWAGEN_COMMERCIAL_VEHICLES"},
    "cupra": {**_EUDA_CUPRA_SEAT, "state_brand": "CUPRA"},
    "seat": {**_EUDA_CUPRA_SEAT, "state_brand": "SEAT"},
    "skoda": {**_EUDA_VW, "client_id": _EUDA_SKODA_CLIENT_ID, "state_brand": "SKODA"},
    "audi": {**_EUDA_VW, "client_id": _EUDA_AUDI_CLIENT_ID, "state_brand": "AUDI"},
    "bentley": {**_EUDA_VW, "client_id": _EUDA_BENTLEY_CLIENT_ID, "state_brand": "BENTLEY"},
}

# #465 — brands the portal migrated to group.identity.vwgroup.io. Their login
# MUST start at the servlet (it sets the ``login_nonce`` the migrated callback
# checks); the self-built fallback cannot complete for them. So a TRANSIENT
# servlet failure for these must surface as transient (retried) rather than be
# swallowed into a doomed login that raises a permanent-looking error (#465
# crosscheck). Keyed on the brand label (``brand.lower()``); a brand NOT listed
# keeps the working self-built fallback, so a future migration degrades safely.
# #2890 — Volkswagen and VW Commercial Vehicles joined the migration around
# 2026-12-27; until then the servlet handed VW the old-host authorize, so they
# were absent here. Added so a transient servlet failure for a now-migrated VW
# retries instead of falling back to the old-host self-built URL, which the
# migrated callback refuses — the login reports OK and then every call is 401.
_MIGRATED_BRANDS: frozenset[str] = frozenset(
    {"audi", "skoda", "bentley", "volkswagen", "volkswagen_commercial"}
)

_VEHICLES_PATH = "/proxy_api/consent/me/vehicles"
_RELATION_PATH = "/proxy_api/vum/v2/users/me/relations/{vin}"
_METADATA_PATH = "/proxy_api/euda-apim/datarequest/vehicles/{vin}/metadata/partial"
# v2.18.0 (Phase C) — the one-time historical export's metadata endpoint. The
# read path is otherwise identical to the 15-min feed's; only the metadata path
# and the ``type`` header differ (all vs partial). Proven from a real trace.
_ALL_METADATA_PATH = "/proxy_api/euda-apim/datarequest/vehicles/{vin}/metadata/all"
_LIST_PATH = "/proxy_api/euda-apim/datadelivery/vehicles/{vin}/{identifier}/list"
_DOWNLOAD_PATH = (
    "/proxy_api/euda-apim/datadelivery/vehicles/{vin}/{identifier}/download"
)

# The sign-in steps below talk to the IDP, which is a browser flow: v2.10.x
# (#388/#393) the WAF in front of it started answering 403 to a non-browser
# agent, and a plain browser string is what fixed it. That is why this one
# stays as it is.
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)

# #1740 — the portal's operator asked that requests to the PORTAL domain carry
# a dedicated agent, so they can attribute traffic and report problems back to
# the project causing them. That is a different set of requests from the login
# steps above: it is _get_json (vehicles, metadata, delivery list, relation)
# and the dataset download, which until now went out under the HTTP library's
# default name.
#
# The version is handed in once at setup rather than read from manifest.json
# here: this module is imported from inside coroutines, so a file read at
# import time would be I/O on the event loop.
_PORTAL_UA_PRODUCT = "HA_vag_connect"
_portal_ua_version: str = ""


def set_integration_version(version: str) -> None:
    """Record the integration version for the portal user-agent.

    Called once from the coordinator at setup. Empty or missing simply omits
    the version from the agent; it never blocks or fails a request.
    """
    global _portal_ua_version
    _portal_ua_version = (version or "").strip()


def _portal_user_agent() -> str:
    """``HA_vag_connect/<version>``, or the bare product when unknown."""
    return (
        f"{_PORTAL_UA_PRODUCT}/{_portal_ua_version}"
        if _portal_ua_version
        else _PORTAL_UA_PRODUCT
    )
_NO_CONTENT_SUFFIX = "_no_content_found.zip"
# The portal hop that sets the authenticated session cookie. Everything
# after it is AEM content the login does not need.
_PORTAL_CALLBACK_PATH = "/services/callbacklogin"
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_LOGIN_REDIRECTS = 10

# ── Login-redirect allowlist, ported from the operator's own reference ────────
# The portal operator (@VWGroupDatahub) implemented this login flow in two
# community projects himself and asked the remaining maintainers, in the service
# notice of 2026-10-06, to "review and adopt the relevant login-flow changes
# already implemented for EVCC and ioBroker.vw-connect". Those two carry one
# guard this module did not: every login redirect must target the identity
# provider or the portal, and nothing else.
#
# Why it matters here more than in their Go version: Go's http.Client applies the
# RFC rules for us — body dropped on 301/302/303, kept on 307/308 — and the
# reference rejects a foreign hop in CheckRedirect BEFORE the request is made, so
# the question of what travels never arises. This module walks the chain itself
# with allow_redirects=False, and measured before this guard existed:
#
#   * a 307/308 across a host boundary kept method AND body, and the body of the
#     first hop is the username and password. The drop below only covers
#     301/302/303, which is correct HTTP and was never the whole problem;
#   * the Referer was set on every hop including a cross-host one, so the
#     previous URL — which on an OIDC chain carries ``code`` and ``state`` —
#     reached a foreign host even though Authorization and Cookie were stripped;
#   * the foreign response's HTML was handed to the landing classifier, which
#     lets whoever controls that host steer the login verdict.
#
# There is no PKCE on this path (none in the reference either — it is a property
# of the portal's flow, not of this client), so a leaked ``code`` would be
# redeemable. The allowlist closes all three at once by never making the request.
#
# Hosts are derived from the two base constants rather than written out again, so
# a move of either leaves one place to change. Compared as ``netloc`` and
# case-folded, which is what Go's ``strings.EqualFold(u.Host, …)`` does: a URL
# carrying an explicit ``:443`` is a different Host there too, and matching the
# reference matters more than being clever about it.
_LOGIN_HOSTS: frozenset[str] = _IDENTITY_HOSTS | frozenset({
    (urlparse(_PORTAL_BASE).netloc or "").lower(),
    # The old portal host 301s to the new one since 2026-11-16. Kept as an
    # exact entry (no wildcard, no suffix match) for the transition: a hop to
    # it receives nothing it did not receive before.
    _LEGACY_PORTAL_HOST,
})
# _IDENTITY_HOSTS covers BOTH identity.vwgroup.io and the migrated
# group.identity.vwgroup.io (#465): a migrated brand's chain hops through the
# new host, and without it here the follow below would refuse the login.

# The portal's authenticated landing page. The reference pins this shape in a
# table (``TestIsUserPage``) and the lookalikes it rejects are the point:
# ``/content/euda-other/…`` is not this prefix, ``notuser.html`` is not this
# filename, and ``…/user.html/`` with a trailing slash is not this page either.
#
# Since 2026-11-16 the page lives at ``/<lang>/<country>/user.html``; the
# earlier ``/content/euda/<lang>/<country>/user.html`` shape is still accepted.
_USER_PAGE_PATH_RE = r"(?:/content/euda)?/[a-z]{2}/[a-z]{2}/user\.html"

# The two callbacks that complete the optional marketing-consent step without
# granting anything. The reference validates scheme, host AND the exact path,
# because "contains a callback parameter" is not the same as "is the callback".
_MARKETING_CALLBACK_PATHS = (
    "/oidc/v1/oauth/client/callback",
    "/oidc/v1/oauth/client/callback/success",
)


def _is_login_host(netloc: str) -> bool:
    """True when *netloc* is the identity provider or the portal.

    ``isLoginHost`` in the reference. Everything else is refused rather than
    contacted — see the note above ``_LOGIN_HOSTS``.
    """
    return (netloc or "").lower() in _LOGIN_HOSTS


def _authorize_url_from_redirect(location: str) -> str | None:
    """Return the per-brand authorize URL from the portal login servlet's 302.

    The servlet either 302s straight to the identity provider's authorize URL,
    or to its own ``…redirect.html?redirect=<authorize URL>`` forwarder. Either
    way the real target must be https, carry no userinfo and sit on one of the
    two identity-provider hosts — the Location is portal-controlled and we then
    GET it with the login headers, so an off-host or non-TLS target is refused
    (None), and the caller falls back to the self-built URL. (#465)
    """
    if not location:
        return None
    try:
        absolute = urljoin(_PORTAL_BASE, location)
        parsed = urlparse(absolute)
        target = absolute
        if (parsed.netloc or "").lower() == (urlparse(_PORTAL_BASE).netloc or "").lower():
            target = (parse_qs(parsed.query).get("redirect") or [""])[0]
        if not target:
            return None
        t = urlparse(target)
        scheme = t.scheme
        netloc = (t.netloc or "").lower()
        has_userinfo = bool(t.username or t.password)
    except ValueError:
        # #465 crosscheck — a malformed, portal-controlled Location (e.g. an
        # invalid IPv6 host) makes urljoin/urlparse raise ``ValueError``. That
        # must degrade to the documented None so the caller falls back to the
        # self-built URL, never escape the login as an unexpected crash.
        return None
    if scheme != "https" or has_userinfo:
        return None
    if netloc not in _IDENTITY_HOSTS:
        return None
    return target


def _require_idp_post_host(action_url: str) -> None:
    """Refuse to POST credentials anywhere but the identity provider (#465).

    The password is only ever posted to the IdP sign-in endpoint; the portal
    never receives it (its callback is a GET with the code in the URL — grounded
    in the live redirect trace). This is least-privilege for the one request
    that carries the password, and the defence the per-hop ``_is_login_host``
    guard in ``_follow_login_redirects`` does not give the FIRST request. Uses
    ``AuthenticationError`` to match that guard's refused-host behaviour.
    """
    parsed = urlparse(action_url)
    if parsed.scheme != "https" or (parsed.netloc or "").lower() not in _IDENTITY_HOSTS:
        raise AuthenticationError(
            "EU Data Act portal: refusing to send credentials to a non-identity "
            f"host ({(parsed.netloc or '?').lower()})"
        )


def _is_user_page(url: str) -> bool:
    """True when *url* is the portal's authenticated landing page.

    ``isUserPage`` in the reference, including the cases its table pins: query
    and fragment are irrelevant, a trailing slash or an extra segment is not
    this page, and a lookalike prefix, filename or host is not either.

    Parsed components only, never substring tests on the raw URL: the reference
    table contains ``<portal>.example.org`` precisely because a
    ``startswith("https://portal")`` check would accept it.
    """
    parts = urlparse(url)
    if parts.scheme != "https":
        return False
    if (parts.netloc or "").lower() != (urlparse(_PORTAL_BASE).netloc or "").lower():
        return False
    path = parts.path or ""
    return re.fullmatch(_USER_PAGE_PATH_RE, path) is not None


def _valid_marketing_callback(url: str) -> bool:
    """True when *url* is one of the two real marketing-consent callbacks.

    ``validMarketingCallback`` in the reference: https, the identity provider's
    host, and one of two exact paths. A callback parameter that points anywhere
    else is refused — that is how a consent page would otherwise become a
    redirect primitive.
    """
    parts = urlparse(url)
    if parts.scheme != "https":
        return False
    if (parts.netloc or "").lower() != (urlparse(_IDENTITY_BASE).netloc or "").lower():
        return False
    return (parts.path or "") in _MARKETING_CALLBACK_PATHS


# The single-page marketing question the identity provider has shown since late
# October 2026 to accounts that never answered it (first seen on SEAT and CUPRA
# accounts). Unlike the older page it carries no ``callback=``; it carries
# ``relayState`` and ``state``, and its "not now" button posts exactly those two
# fields to the same path plus ``/skip``. Nothing is granted by that POST — it is
# the decline, the same outcome the callback-follow above produces.
_MARKETING_CONSENT_PAGE_SUFFIX = "/login/ui/marketing-consent"


def _marketing_consent_skip_request(
    url: str,
) -> tuple[str, list[tuple[str, str]]] | None:
    """``(skip_url, form_fields)`` when *url* is the single-page marketing question.

    Recognised only on https, only on the identity provider's own host, only
    when the path ends in ``/login/ui/marketing-consent`` and only when both
    ``relayState`` and ``state`` are present. The skip target is built from the
    page's own host and path, never taken from anything the page names, so it
    cannot point anywhere else. The ``/skip`` URL itself is not this page — its
    path does not end in the suffix — so a re-landing there cannot trigger a
    second POST.
    """
    parts = urlparse(url)
    if parts.scheme != "https":
        return None
    if (parts.netloc or "").lower() != (urlparse(_IDENTITY_BASE).netloc or "").lower():
        return None
    path = (parts.path or "").rstrip("/")
    if not path.endswith(_MARKETING_CONSENT_PAGE_SUFFIX):
        return None
    query = parse_qs(parts.query)
    relay_state = query.get("relayState", [""])[0]
    state = query.get("state", [""])[0]
    if not relay_state or not state:
        return None
    skip_url = f"https://{parts.netloc}{path}/skip"
    return skip_url, [("relayState", relay_state), ("state", state)]

# Junk sentinels the portal uses for state STRINGS (no active session / single-
# port car / infra not up / no reading). Any of these means "no value" → the
# field stays None instead of surfacing the literal token as a phantom reading.
_CHARGE_STATE_JUNK = frozenset(
    {"invalid", "unavailable", "notavailable", "error", "unknown"}
)
_TIMEOUT_S = 60
# v2.12.4 (#428/#429/#430/#431) — statuses that mean "the portal is having a
# bad moment", not "your session is dead". During the VW-side all-brands
# outage (since late May 2026) the data endpoints 500 constantly; that's a
# transient server fault, not an auth failure, so we treat it as "no data
# this poll" (the data_act_no_data notice already explains the outage) instead
# of raising AuthenticationError and triggering pointless re-login churn + a
# stream of error reports. 401/403 still mean a genuinely expired session.
# v2.17.4 — 400/429 on the SOFT data-polling GETs (datadelivery list/download,
# metadata) are a provisioning-window / soft-throttle transient, NOT an auth
# failure. Without them a soft 400 fell through to raise AuthenticationError →
# a pointless re-login loop (the churn v2.12.4 fixed for 5xx). They return "no
# data this poll"; kept OUT of _RETRIABLE_STATUSES so we don't hammer the portal
# (one quiet skip, no backoff-retry). Hard (soft=False) calls still raise on 400.
_TRANSIENT_STATUSES = (400, 404, 410, 429, 500, 502, 503, 504)
# v2.13.1 — of those, only the genuinely transient server errors are worth
# retrying with backoff; 404/410 ("data request not provisioned yet") are a
# stable state and return "no data" immediately, so we don't add latency to
# the common not-set-up case.
_RETRIABLE_STATUSES = frozenset({500, 502, 503, 504})
# #465 — statuses that mean the PORTAL is down or throttling us, as opposed to
# 400/404/410 ("your data request isn't provisioned") and 401/403 ("your session
# is the problem"). On a hard call these raise UpstreamUnavailableError, so the
# enumeration caller's re-login branch is bypassed. 429 is included even though
# it is not retried: being throttled is still not a credentials failure.
_PORTAL_OUTAGE_STATUSES = frozenset(_RETRIABLE_STATUSES | {429})
# #465 observability — of the soft-transient statuses, these mean the PORTAL is
# erroring/throttling (a VW-side outage → portal_health "portal_error"), as opposed
# to 400/404/410 which mean "the data request isn't provisioned / no delivery yet"
# (→ "delivery_not_ready"). Splitting them keeps a normal wait from reading as a fault.
_PORTAL_OUTAGE_STATUSES = frozenset({429, 500, 502, 503, 504})
_PORTAL_RETRY_DELAYS = (3.0, 6.0)  # backoff (s) before giving up on a soft call
# #1969 — the portal answers a burst with 429 and a SHORT, explicit
# ``Retry-After`` ("try again in 4 seconds"), and we honoured none of it. 429 is
# kept out of _RETRIABLE_STATUSES deliberately ("one quiet skip, no
# backoff-retry"), which is right as a refusal to hammer and wrong as an answer
# to a server that has just said exactly how long to wait. Waiting out a
# cooldown the server itself named is the opposite of hammering.
#
# Capped, and taken at most ONCE per call: a server that keeps answering 429
# must not be able to hold a poll open. A cooldown far beyond this cap is not a
# cooldown but an outage, and the existing path already reports that as one.
_PORTAL_RETRY_AFTER_MAX_S = 30
# On a transient download error we fall back to the next-older listed dataset
# (TommiG1 loops the listing newest→oldest). Capped so a full-portal outage where
# every file 5xxs cannot turn one poll into many hammering requests.
_MAX_DATASET_FALLBACK = 3

# v4.7.11 (#465 BooM80) — cap the value-less-field sample surfaced on the
# connector/diagnostics. The full distinct count is kept separately; the list is
# a sorted, bounded sample so a partial export (dozens of empty names) can't bloat
# the state attributes / diagnostics payload.
_VALUELESS_FIELD_CAP = 40


def _request_start_date(meta: Any, identifier: str) -> str | None:
    """ISO ``StartDate`` of the metadata descriptor whose Identifier matches
    ``identifier`` — i.e. WHEN that data request was created — or None.

    Tolerant of the portal's two real shapes: a list of descriptors (the 15-min
    metadata) and the bare-dict "all"/legacy dialect. Only a string StartDate is
    returned; anything else yields None so a diagnostic sensor stays blank rather
    than showing junk.
    """
    def _sd(node: Any) -> str | None:
        if not isinstance(node, dict):
            return None
        ident = (
            node.get("Identifier")
            or node.get("identifier")
            or node.get("dataRequestId")
        )
        if identifier and ident and str(ident) == str(identifier):
            sd = (
                node.get("StartDate")
                or node.get("startDate")
                or node.get("start_date")
            )
            return sd if isinstance(sd, str) and sd else None
        return None

    hit = _sd(meta)  # direct descriptor / bare-dict "all"
    if hit:
        return hit
    seq: Any = meta
    if isinstance(meta, dict):
        seq = meta.get("items") or meta.get("requests") or meta.get("data") or []
    if isinstance(seq, list):
        for node in seq:
            hit = _sd(node)
            if hit:
                return hit
    return None


# ── HTML / templateModel parsing (community-proven mechanics) ──────────────

class _FormParser(HTMLParser):
    """Extract the first <form> action and all hidden/input fields."""

    def __init__(self) -> None:
        super().__init__()
        self.action: str | None = None
        self.fields: dict[str, str] = {}
        self._in_form = False
        self._done = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._done:
            return
        a = dict(attrs)
        if tag == "form" and self.action is None:
            self.action = a.get("action")
            self._in_form = True
        elif tag == "input" and self._in_form:
            name = a.get("name")
            if name:
                self.fields[name] = a.get("value") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._in_form:
            self._in_form = False
            self._done = True


def _extract_template_model(html: str) -> dict[str, Any]:
    """Extract the VW identity ``templateModel`` JSON embedded in the page.

    The SPA-rendered signin/authenticate pages carry their form state
    (hmac, relayState, prefilled email, error) in a JS object rather than
    HTML inputs. Brace-matched extraction handles nested objects.
    """
    idx = html.find("templateModel")
    if idx == -1:
        return {}
    brace = html.find("{", idx)
    if brace == -1:
        return {}
    depth = 0
    for i in range(brace, len(html)):
        c = html[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(html[brace : i + 1])
                except ValueError:
                    return {}
                return parsed if isinstance(parsed, dict) else {}
    return {}


def _extract_csrf(html: str) -> str | None:
    """Pull the csrf_token out of the identity page's JS."""
    m = re.search(r"csrf_token\s*[:=]\s*['\"]([^'\"]+)['\"]", html)
    return m.group(1) if m else None


def _login_fields(html: str) -> tuple[dict[str, str], str | None]:
    """Collect the fields needed to POST a VW identity login step.

    Merges HTML hidden inputs with the JS templateModel/csrf so it works
    whether the page renders inputs server-side (email step) or via JS
    (password step). Returns (fields, form_action).
    """
    form = _FormParser()
    form.feed(html)
    fields: dict[str, str] = dict(form.fields)
    model = _extract_template_model(html)
    if model:
        for key in ("hmac", "relayState"):
            if model.get(key):
                fields[key] = model[key]
        email = (model.get("emailPasswordForm") or {}).get("email")
        if email:
            fields.setdefault("email", email)
    csrf = _extract_csrf(html)
    if csrf:
        fields.setdefault("_csrf", csrf)
    return fields, form.action


def _single_page_login_keys(fields: dict[str, str]) -> tuple[str, str] | None:
    """Return ``(identifier_key, password_key)`` when this is a ONE-PAGE form.

    #1947 — the classic flow asks for the identifier and the password on two
    separate pages, and the first carries a token that binds the two steps
    together. A page that asks for both at once has no second step to bind, so
    that token is simply absent — and until this function existed, its absence
    was read as "we failed to understand the page" and the password was never
    sent at all.

    The distinguishing fact is not the missing token. It is that the page
    offers an identifier input **and** a password input simultaneously, which
    the two-step pages never do. Keyed on that rather than on the absence,
    because "a shape we recognise" is a claim we can make and "not the shape we
    knew" is not.

    Returns ``None`` for anything that is not unambiguously a one-page form, so
    a page we genuinely cannot read still fails loudly instead of being posted
    a password on a guess.
    """
    if "password" not in fields:
        return None
    for identifier in ("username", "email", "identifier", "user", "userId"):
        if identifier in fields:
            return identifier, "password"
    return None


def _resolve_action(base_url: str, action: str | None) -> str:
    """Resolve a form ``action`` against *base_url*, guarding the
    doubled-``/login/login/`` trap.

    The signin-service login pages sometimes ship a RELATIVE action that
    already starts with ``login/`` (e.g. ``login/authenticate``). Joining
    that to a base whose path is ``.../login/identifier`` yields
    ``.../login/login/authenticate`` — the IDP rejects the duplicated
    segment with HTTP 400 (verified via swebachus's v2.11.4 source review
    on #388). When there's no action at all, fall back to the base URL
    with its query stripped (the page we already landed on is the right
    POST target). Finally, collapse any ``/login/login/`` the join may
    still produce — that segment pair is never legitimate in the
    signin-service path structure.
    """
    if action:
        resolved = urljoin(base_url, action)
    else:
        resolved = base_url.split("?", 1)[0]
    return resolved.replace("/login/login/", "/login/")


def _consent_form_fields(html: str) -> tuple[list[tuple[str, str]], str | None]:
    """Parse the consent grant <form> into ORDERED (name, value) pairs.

    Unlike ``_login_fields`` (dict-based — fine for credential steps), the
    consent form emits ``consentedScopes`` ONCE PER granted scope
    (``<input name=consentedScopes value=profile>``,
    ``<input name=consentedScopes value=cars>``). A dict would keep only the
    last and silently drop the mandatory ``profile`` scope → the grant
    endpoint rejects it. So we keep a list and PRESERVE repeats (RaimondB's
    root-cause for #527). Buttons (the Allow button has no name; Cancel is
    ``name='cancel' value='true'``) are excluded so the payload is the hidden
    inputs ONLY. Returns ``(pairs, form_action)`` where ``form_action`` is the
    raw form ``action`` (typically EMPTY on the consent page — meaning POST
    back to the current URL, query intact).
    """

    class _P(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.action: str | None = None
            self.pairs: list[tuple[str, str]] = []
            self._in = False
            self._done = False

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            if self._done:
                return
            a = dict(attrs)
            if tag == "form" and self.action is None:
                self.action = a.get("action")
                self._in = True
            elif tag == "input" and self._in:
                name = a.get("name")
                if name:
                    self.pairs.append((name, a.get("value") or ""))

        def handle_endtag(self, tag: str) -> None:
            if tag == "form" and self._in:
                self._in = False
                self._done = True

    parser = _P()
    parser.feed(html)
    return parser.pairs, parser.action


def _terms_fields_from_model(
    html: str,
) -> tuple[list[tuple[str, str]], str | None]:
    """Rebuild the terms-and-conditions POST body for the CLIENT-RENDERED variant.

    #2399 — on some portal clients the T&C page is rendered by the page's own
    script (``useClientRendering: true``) with no ``<form>``/``<input>`` in the
    HTML, so ``_consent_form_fields`` finds nothing and the accept can never
    proceed. The fields the page's script submits come from the ``templateModel``
    and the page ``csrf_token`` instead. This mirrors that body exactly: for each
    legal document (skipping ``importerTermsOfUse``) the seven ordered
    ``legalDocuments[i].*`` fields — with the three booleans sent as ``"yes"`` /
    ``"no"`` STRINGS, not ``true``/``false`` — then ``_csrf`` / ``relayState`` /
    ``hmac``. The form action is ``/signin-service/v1/<clientId>/terms-and-conditions``
    taken from ``clientLegalEntityModel.clientId``.

    Returns ``([], None)`` when the model carries no legal documents, so the
    caller still fails loudly (and leaves it to the typed Repair) rather than
    POSTing an empty body on a page we could not read.
    """
    model = _extract_template_model(html)
    # The templateModel is untrusted page content: a wrong-typed ``legalDocuments``
    # (not a list) or ``clientLegalEntityModel`` (not a dict) must not crash the
    # login — guard the types rather than assume them.
    raw_docs = model.get("legalDocuments")
    docs = (
        [
            d
            for d in raw_docs
            if isinstance(d, dict) and d.get("name") != "importerTermsOfUse"
        ]
        if isinstance(raw_docs, list)
        else []
    )
    if not docs:
        return [], None

    def _yn(value: Any) -> str:
        # The flags arrive as JSON true/false; a firmware that ships them as
        # strings must not read "false"/"no" as consent (plain truthiness would).
        if isinstance(value, str):
            return "yes" if value.strip().lower() in ("true", "yes", "1", "on") else "no"
        return "yes" if value else "no"

    def _s(value: Any) -> str:
        # A JSON null on a present key serialises as an empty field, not "None".
        return "" if value is None else str(value)

    pairs: list[tuple[str, str]] = []
    for i, doc in enumerate(docs):
        pairs += [
            (f"legalDocuments[{i}].name", _s(doc.get("name"))),
            (f"legalDocuments[{i}].language", _s(doc.get("language"))),
            (f"legalDocuments[{i}].version", _s(doc.get("version"))),
            (f"legalDocuments[{i}].updated", _yn(doc.get("updated"))),
            (f"legalDocuments[{i}].countryCode", _s(doc.get("countryCode"))),
            (f"legalDocuments[{i}].skippable", _yn(doc.get("skippable"))),
            (f"legalDocuments[{i}].declinable", _yn(doc.get("declinable"))),
        ]
    csrf = _extract_csrf(html)
    if csrf:
        pairs.append(("_csrf", csrf))
    if model.get("relayState"):
        pairs.append(("relayState", _s(model.get("relayState"))))
    if model.get("hmac"):
        pairs.append(("hmac", _s(model.get("hmac"))))
    cle = model.get("clientLegalEntityModel")
    client_id = cle.get("clientId") if isinstance(cle, dict) else None
    # Only a clientId free of URL-control characters may be built into the POST
    # path — ``/``, ``?``, ``#``, ``\`` or whitespace could reshape the target
    # (and divert _csrf/hmac/relayState). The real portal client is
    # ``<uuid>@apps_vw-dilab_com``, which never carries them.
    if not (isinstance(client_id, str) and client_id
            and not set(client_id) & set("/?#\\ \t")):
        client_id = None
    action = (
        f"/signin-service/v1/{client_id}/terms-and-conditions"
        if client_id
        else None
    )
    return pairs, action


def _login_error(html: str) -> str | None:
    """Return a human-readable login error from the page, if present."""
    model = _extract_template_model(html)
    err = model.get("error") or model.get("errorCode")
    if isinstance(err, dict):
        return err.get("text") or err.get("errorCode") or str(err)
    return str(err) if err else None


_URL_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _safe_url(url: str) -> str:
    """Return host+path of *url* with the query AND fragment STRIPPED and any
    UUID-shaped PATH segment masked.

    Query/fragment on the signin-service flow carry ``relayState`` / ``code`` /
    login tokens, and the consent grant page carries the account UUID as a **path**
    segment (``/signin-service/v1/consent/users/<uuid>/…``) — never log any of it.
    This yields only the part that is safe to log (host + path, UUIDs masked) so
    #527 reporters' real failure step can be pinned from a debug log without
    leaking secrets. (#1355 — a bare host+path leaked the path UUID.)
    """
    try:
        p = urlparse(url)
        return _URL_UUID_RE.sub("<uuid>", f"{p.netloc}{p.path}")
    except Exception:  # noqa: BLE001
        return "<unparseable-url>"


_VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")


def _safe_api_url(url: str) -> str:
    """Like :func:`_safe_url`, but ALSO masks the 17-char VIN path segment.

    The proxy_api data paths embed the full VIN (and a data-request identifier
    UUID) as PATH segments — ``/…/vehicles/<VIN>/<identifier>/download``.
    ``_safe_url`` strips the query and masks the UUID identifier, but a VIN is
    not UUID-shaped and would survive. This masks it too, so neither the VIN
    nor the request identifier reaches a log line or an exception message a
    tester copy-pastes. (#1355)
    """
    return _VIN_RE.sub("<vin>", _safe_url(url))


# v2.15.4 (#527) — interstitial markers. The portal login lands on the
# signin-service host (or re-renders the credential page) for MANY reasons
# besides bad credentials: T&C, marketing consent, 2FA/OTP, onboarding,
# region selection, soft rate-limit. The historic code classified ALL of
# these as "check email and password" purely from a URL substring. These
# markers (URL fragments + templateModel keys/page identifiers) let us raise
# the SAME typed exceptions the main auth chain (idk.py) already raises, so
# the coordinator/config_flow's existing branches fire and the user gets an
# actionable, non-credential message. Substrings mirror idk.py.
_TC_MARKERS = ("terms-and-conditions", "/u/terms", "termsandconditions")
_CONSENT_MARKERS = (
    "consent/marketing", "/u/consent", "marketing-consent", "marketingconsent",
)
_EMAIL_2FA_MARKERS = (
    "/u/email-challenge", "email-otp", "email-code", "send-email-code",
)
_2FA_MARKERS = ("/u/mfa", "two-factor", "2fa", "totp", "mfa-challenge")
_ONBOARDING_MARKERS = (
    "onboarding", "region-select", "select-region", "country-select",
    "/u/login/identifier-first",
)
_RATELIMIT_MARKERS = ("too-many", "rate-limit", "ratelimit", "throttl")

# v2.15.5 (#527 follow-on) — GENERIC OAuth/IDP consent page. Distinct from the
# MARKETING-consent interstitial (_CONSENT_MARKERS): this is the standard
# signin-service grant page the IDP shows AFTER credentials when the OAuth
# client needs an authorization grant the account has not yet given. Confirmed
# on v2.15.4 diagnostics (sarahlesage): the portal credential POST lands on
# ``identity.vwgroup.io/signin-service/v1/consent/users/{uid}/{client}`` with
# templateModel pageType='consent', status 200 — a generic consent grant, not a
# marketing opt-in. The user already entered creds + wants the integration
# authorized, so the official-app behaviour is to ACCEPT the grant. We mirror
# that (auto-accept in login()); the classifier markers below are the fallback
# for when auto-accept does not complete the login.
_GENERIC_CONSENT_MARKERS = ("/signin-service/v1/consent/", "/consent/users/")
_GENERIC_CONSENT_PAGETYPES = ("consent",)

# #1234 (@eddieari, ID.7 GTX) — pageTypes that must NOT be bucketed as
# "invalid_credentials". A genuine wrong password re-renders a login step WITH a
# password errorCode (caught by the cred_codes branch below); these are different
# failure modes and telling the user to "check your password" sends them down the
# wrong path. Confirmed live: the same, re-verified credentials cycled through
# loginIdentifier / loginAuthenticate (status 200) and browserFeaturesMissingError
# / generalErrorBranded (400) across polls — the IDP was blocking the automated
# login, not rejecting the password.
#   • login-flow STEP pages re-served at status 200 = the flow never completed
_LOGIN_FLOW_STEP_PAGETYPES = ("loginidentifier", "loginauthenticate")
#   • the IDP's own block/error pages (browser-feature / bot detection, generic)
_NONCRED_ERROR_PAGETYPES = ("browserfeaturesmissingerror", "generalerrorbranded")


def _is_generic_consent_page(
    landing_url: str, page_type: str, blob: str
) -> bool:
    """True if the landing is the generic IDP/OAuth consent grant page (#527).

    Matches on the signin-service consent URL family, the consent VIN-less
    ``/consent/users/`` path, OR a templateModel pageType of ``consent``.
    Deliberately does NOT match the MARKETING-consent interstitial (that is
    handled by _CONSENT_MARKERS → MarketingConsentError) — the generic grant
    page is the standard "authorize this client" page, not a marketing opt-in.
    """
    url_l = landing_url.lower()
    if any(m in url_l for m in _GENERIC_CONSENT_MARKERS):
        return True
    if page_type and page_type.lower() in _GENERIC_CONSENT_PAGETYPES:
        return True
    return any(m in blob for m in _GENERIC_CONSENT_MARKERS)


def classify_portal_login_failure(
    landing_url: str, landing_html: str
) -> tuple[AuthenticationError | None, dict[str, str]]:
    """Classify a non-completed portal login landing.

    Returns ``(exc, log_ctx)`` where:
      * ``exc`` is a TYPED ``AuthenticationError`` subclass to raise, or
        ``None`` when the landing is a genuine bad-credential re-render
        (caller raises the credential catch-all).
      * ``log_ctx`` is a secret-free dict (page-type / error / errorCode
        keys only — NEVER email/password/tokens/relayState/code) suitable
        for a DEBUG/WARNING log line.

    Order matters: machine-readable interstitial markers first (so a real
    "accept the T&C" page never surfaces as "wrong password"), then the
    templateModel error/errorCode, then the credential fallback.
    """
    haystack = f"{landing_url}\n{landing_html}".lower()
    model = _extract_template_model(landing_html) or {}
    err = model.get("error")
    err_code = model.get("errorCode")
    if isinstance(err, dict):
        err_code = err_code or err.get("errorCode")
        err = err.get("text") or err.get("errorCode")
    page_type = model.get("template") or model.get("templateName") or ""

    log_ctx: dict[str, str] = {}
    if err:
        log_ctx["error"] = str(err)[:120]
    if err_code:
        log_ctx["errorCode"] = str(err_code)[:120]
    if page_type:
        log_ctx["pageType"] = str(page_type)[:120]

    blob = f"{haystack} {str(err_code).lower()} {str(page_type).lower()}"

    # #1234 — a DEBUG line at the classification point itself. The failure path
    # used to emit only the caller's single WARNING with no preceding DEBUG, so a
    # reporter who enabled debug logging saw nothing about WHY it was classified.
    _LOGGER.debug(
        "EU-DA portal login classify: pageType=%r errorCode=%r url=%s",
        str(page_type)[:80], str(err_code)[:80], _safe_url(landing_url),
    )

    # v4.7.10 (#1417, also mps222 in #1337) — a generalErrorBranded /
    # browserFeaturesMissingError 400 that happens to LAND ON the T&C (or
    # marketing-consent) URL is an IDP block/error page, NOT a pending
    # terms/marketing interstitial: the URL substring is in the blob but the
    # pageType says the IDP errored out before rendering the real interstitial.
    # The _TC_MARKERS check ran first and mis-classified it as
    # terms_and_conditions, so the UI told the user to accept terms that are not
    # pending. Skip the URL-substring marker buckets for these error pageTypes
    # and let the _NONCRED_ERROR_PAGETYPES branch below surface the honest error.
    _noncred_error_page = str(page_type).lower() in _NONCRED_ERROR_PAGETYPES

    # 1. Interstitials we recognise — reuse the main-chain exceptions.
    if not _noncred_error_page and any(m in blob for m in _TC_MARKERS):
        log_ctx.setdefault("classified", "terms_and_conditions")
        return TermsAndConditionsError(), log_ctx
    if not _noncred_error_page and any(m in blob for m in _CONSENT_MARKERS):
        log_ctx.setdefault("classified", "marketing_consent")
        return MarketingConsentError(), log_ctx
    # Email-OTP must be checked BEFORE the generic 2FA family (subclass).
    if any(m in blob for m in _EMAIL_2FA_MARKERS):
        log_ctx.setdefault("classified", "email_two_factor_required")
        return EmailTwoFactorRequiredError(), log_ctx
    if any(m in blob for m in _2FA_MARKERS):
        log_ctx.setdefault("classified", "two_factor_required")
        return TwoFactorRequiredError(), log_ctx
    if any(m in blob for m in _ONBOARDING_MARKERS):
        log_ctx.setdefault("classified", "portal_interaction_required")
        return PortalInteractionRequiredError("onboarding / region step"), log_ctx
    if any(m in blob for m in _RATELIMIT_MARKERS):
        log_ctx.setdefault("classified", "portal_interaction_required")
        return PortalInteractionRequiredError("temporary block / rate limit"), log_ctx

    # 1b. Generic OAuth/IDP consent grant page (#527). Checked AFTER the
    #     marketing-consent markers (so a marketing opt-in still maps to
    #     MarketingConsentError) but BEFORE the credential fallback so this
    #     non-credential page never surfaces as "check password". This is the
    #     classifier-side FALLBACK for when login()'s auto-accept could not
    #     complete the grant (e.g. the IDP changed the form shape). The user
    #     then gets the actionable "complete the consent in a browser" message.
    if _is_generic_consent_page(landing_url, str(page_type), blob):
        log_ctx.setdefault("classified", "portal_interaction_required")
        return (
            PortalInteractionRequiredError("consent / terms acceptance"),
            log_ctx,
        )

    # 2. A machine-readable error/errorCode that is NOT one of the known
    #    bad-credential codes → carry the real reason as a non-credential
    #    failure (we couldn't prove it's the password).
    cred_codes = {
        "login.error.password_invalid",
        "login.errors.password_invalid",
        "incorrect_credentials",
        "invalid_credentials",
        "log.in.error.wrong.credentials",
    }
    err_code_l = str(err_code or "").lower()
    if err_code and err_code_l not in cred_codes:
        log_ctx.setdefault("classified", "portal_interaction_required")
        return (
            PortalInteractionRequiredError(f"portal error {err_code}"),
            log_ctx,
        )

    # 2b. #1234 — a login-flow STEP page or an IDP block/error page, WITHOUT a
    #     password errorCode (those are caught above). These are not a wrong
    #     password: the flow simply never completed, or the IDP blocked the
    #     automated login. Surface the real reason instead of "check your
    #     password" so the reporter isn't sent to re-enter correct credentials.
    #     GUARD: only when there is NO credential errorCode — a genuine wrong
    #     password re-renders the authenticate step WITH ``password_invalid``
    #     (err_code_l is in cred_codes), and that must still be invalid_credentials.
    _page_l = str(page_type).lower()
    if err_code_l not in cred_codes:
        if _page_l in _LOGIN_FLOW_STEP_PAGETYPES:
            log_ctx.setdefault("classified", "portal_interaction_required")
            return (
                PortalInteractionRequiredError(
                    f"login flow did not complete — the IDP re-served the "
                    f"{page_type} step (not a wrong password)"
                ),
                log_ctx,
            )
        if _page_l in _NONCRED_ERROR_PAGETYPES:
            log_ctx.setdefault("classified", "portal_interaction_required")
            return (
                PortalInteractionRequiredError(
                    f"VW login was blocked before the password could be checked "
                    f"({page_type})"
                ),
                log_ctx,
            )

    # 3. Genuine bad-credential re-render (or no machine-readable reason at
    #    all): let the caller raise the credential catch-all.
    log_ctx.setdefault("classified", "invalid_credentials")
    return None, log_ctx


# ── Dataset parsing + curated field mapping ────────────────────────────────

# v2.13.0 (P1) — timestamp keys carried alongside a datapoint/report node.
# Sibling keys on a data-point node whose VALUE is that point's capture time.
# Read as the point's own, genuine freshness (as opposed to the dataset floor).
#
# v4.10.0 (#1688, @Datendieb) — ``timestampUtc`` was missing, and it is the most
# common spelling there is: 411 occurrences across the archived captures,
# against 140 for the bare ``timestamp``. The lookup is an exact dict access, so
# on every car whose points carry THAT spelling the walker read no per-point
# timestamp at all. Three things followed, all invisible: the per-field capture
# map came back empty (``field_captured_ts: {}`` — exactly what the reporter
# saw), the #529 coherence cap had nothing to cap with, and latest-wins
# resolution for a contested field fell back to array order instead of real
# freshness. His portal file carries every point at 16:59/17:00 while the car's
# own capture field is frozen five days earlier, which is what produced a
# "105 hours old" verdict on data minutes old.
_TS_KEYS = (
    "capturedAt", "carCapturedTimestamp", "timestampUtc", "timestamp",
    "recordedAt", "lastUpdated", "ts", "time", "datetime",
)


def _parse_ts(value: Any) -> float | None:
    """Best-effort timestamp → comparable float (epoch seconds). Never raises.

    Handles epoch seconds, epoch milliseconds (heuristic: > 1e12 → ms) and
    ISO-8601 strings. Unparseable → None (caller falls back to array order).

    v4.10.0 — a NON-FINITE value is unparseable, same as a word. ``NaN`` and
    ``Infinity`` are valid JSON literals, so one can arrive in a capture-time
    field, and ``float()`` accepts both. The resolved timestamp is a SORT KEY
    for picking the freshest of several candidates, and every comparison against
    NaN is False — so one junk stamp made "freshest" arbitrary, which silently
    picks a stale reading over a current one. (``last_seen_at`` itself was never
    at risk: the conversion to a timestamp string already catches the
    ValueError. The ranking had no such guard.)
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        if not math.isfinite(f):
            return None
        return f / 1000.0 if f > 1e12 else f
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            f = float(s)
            if not math.isfinite(f):
                return None
            return f / 1000.0 if f > 1e12 else f
        except ValueError:
            pass
        try:
            from datetime import datetime

            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError):
            return None
    return None


# v2.15.0a11 — data-quality hardening (EU Data Act read path).
# Sentinel markers the portal ships for "no reading": uint16 / int32 / uint32
# max. A raw 65535 in an SoC/range field is "unknown", not a real value —
# keeping it poisons HA long-term statistics irreversibly.
# v2.17.4 — plus INT32_MIN (-2147483648): a distinct signed "no reading" nonsense
# the maintenance/service COUNTDOWN ships. It MUST drop here, BEFORE the sign
# transform that negates a negative countdown — else -2147483648 negates into a
# spurious +2,147,483,648 km service_km/oil_service_km leak (TommiG1 #39).
_GLOBAL_SENTINELS: frozenset[float] = frozenset(
    {-2147483648.0, 65535.0, 2147483647.0, 4294967295.0}
)

# Field-specific sentinels — TABLE-DRIVEN (case-insensitive substring on the
# flattened field name) so the rule set stays extensible instead of hardcoded.
_FIELD_SENTINELS: tuple[tuple[str, frozenset[float]], ...] = (
    ("remaining_charging_time", frozenset({-1.0})),
    ("remainingchargingtime", frozenset({-1.0})),
    ("tyre_pressure_actual", frozenset({0.0, 1.0})),  # 0=unsupported 1=invalid
    ("tirepressure", frozenset({0.0, 1.0})),
    # v2.15.3 — pressure DELTA-vs-target family: 0=unsupported 1=invalid,
    # >1=valid int (mirrors the tyre_pressure_actual rule).
    ("tyre_pressure_differential", frozenset({0.0, 1.0})),
    # v2.15.4 (#538) — REQUIRED/target per-wheel pressure family: same dict
    # convention (0=unsupported 1=invalid, >1=valid int) as the actual family.
    ("tyre_pressure_required", frozenset({0.0, 1.0})),
)

# Monotonic fields must never regress: an out-of-order OLDER snapshot must not
# lower a higher reading — pick the larger numeric value, not just latest-ts.
_MONOTONIC_HINTS: tuple[str, ...] = (
    "odometer", "mileage", "kilometre", "kilometer", "total_distance",
)

# Field names whose VALUE is itself the dataset capture timestamp.
_CAPTURED_NAME_HINTS: tuple[str, ...] = (
    "car_captured", "carcaptured", "captured_timestamp", "capturedtimestamp",
    "captured_time", "capturedtime", "captured_utc",
)

# #2096 — a flat export is an unordered event log, so the "nearest capture entry
# before the value" is an accident of list order. Two values can be tied to
# their own capture time by KEY instead: the portal ships a ``timestamp`` entry
# under a fixed key beside each of them. The pairs rest on behaviour, not on a
# published description: in the ID.7 exports of #2096 the value and its time
# key are nearly always present together, and the time changes every time the
# value changes. The same keys appear in CUPRA Born exports. The guard in
# _collect_paired_ts drops a pair that is not unique in an export. Value key ->
# key of its time entry. The value NAMES pair the same way (the UUIDs are the
# stable half, the names cover exports that carry no ``key``), except the leaf,
# which pairs by key only.
_SOC_TS_KEY = "3f5a294b-b672-3963-83d8-bfb54e5b943d"
_ODO_TS_KEY = "067f539c-85fe-3067-9c29-d63e177e3712"
# The battery_state_report.soc leaf has a time of its own too: the
# car_captured_time entry under this key. Paired by KEY only, never by name:
# other points share the name battery_state_report.soc (#1195).
_LEAF_SOC_KEY = "506cb83e-f99f-3af3-bbeb-0429b69a78d9"
_LEAF_SOC_TS_KEY = "72e1ae0b-580f-371a-b3b7-730a66df681e"
# The current energy content (energy_contents.current_energy_content
# .physical_value) has a time of its own too: the car_captured_utc_timestamp
# entry under this key. That entry is also a running capture marker in the list
# (see _CAPTURED_NAME_HINTS); the pair does not change that, it only gives the
# energy value this one time as its own. Paired by KEY only, never by name.
_ENERGY_KEY = "84e64812-6eaa-3477-b587-0c5b02d8446f"
_ENERGY_TS_KEY = "12c88f08-e0f5-3798-9b69-ab3d38ccbad8"
# The charged energy of the session (battery_state_report.charge_energy) is part
# of the same report as the leaf SoC, so it shares that report's time entry. On
# one ID.7 its increases between these times add up to 90.0 kWh over 7 charging
# sessions, against 97.1 kWh on the meter of the wallbox. The time of the shown
# SoC is no substitute: that SoC can come from the HV pair, which has another
# time.
# Two values share one time entry here, so the energy is checked for uniqueness
# on its own (in _collect_paired_ts): counted together with the SoC, 30 % and
# 4.0 kWh would look like two values of one reading and neither would pair.
# Paired by KEY only: the catalogue lists three more points with this name.
_SESSION_ENERGY_KEY = "e532aed3-190a-3ff0-bfa4-2e05c61c929e"
_SHARED_TS_BY_VALUE_KEY: dict[str, str] = {
    _SESSION_ENERGY_KEY: _LEAF_SOC_TS_KEY,  # battery_state_report.charge_energy
}
_PAIRED_TS_BY_VALUE_KEY: dict[str, str] = {
    "ac1108b1-b8cc-3db9-a663-03d387e42223": _SOC_TS_KEY,  # battery_level_HV.value
    "2a9de7f7-a846-3d18-9883-650de9c4e4e1": _SOC_TS_KEY,  # battery_level_HV.state
    "30cc36fd-71ca-3c09-9296-e94ebd47bd2b": _ODO_TS_KEY,  # mileage.value
    "a04d086d-70bb-30c2-8361-68da66b4fd97": _ODO_TS_KEY,  # mileage.state
    _LEAF_SOC_KEY: _LEAF_SOC_TS_KEY,  # battery_state_report.soc
    _ENERGY_KEY: _ENERGY_TS_KEY,  # energy_contents.current_energy_content.physical_value
}
_PAIRED_TS_BY_NAME: dict[str, str] = {
    "battery_level_hv.value": _SOC_TS_KEY,
    "battery_level_hv.state": _SOC_TS_KEY,
    "mileage.value": _ODO_TS_KEY,
    "mileage.state": _ODO_TS_KEY,
}
_PAIRED_VALUE_UUIDS: frozenset[str] = frozenset({
    "ac1108b1-b8cc-3db9-a663-03d387e42223",  # battery_level_HV.value
    "30cc36fd-71ca-3c09-9296-e94ebd47bd2b",  # mileage.value
    _LEAF_SOC_KEY,  # battery_state_report.soc
    # Its label does not end in ".value", so without this line the uniqueness
    # guard in _collect_paired_ts would never count the energy values.
    _ENERGY_KEY,  # energy_contents.current_energy_content.physical_value
})
# #2096 — targets that record a capture time ONLY when it is the value's own
# (a key pair, or a real per-point stamp: the walker gives a direct stamp
# precedence over a pair). A stamp inherited from a running capture marker is
# not recorded at all: it would add an entry to ``field_captured_ts`` for every
# portal car, and the readers of that map (capture age, last_seen) take the
# newest entry.
_OWN_STAMP_ONLY_TARGETS: frozenset[str] = frozenset({
    "battery_available_kwh", "charge_session_energy_kwh",
})
# Targets whose ``data_captured_at`` is shown only when the stamp is the value's
# OWN (paired, or a real per-point stamp), never when it was borrowed from a
# neighbouring capture entry. The stamp itself is recorded either way; the
# borrowed ones are listed in ``field_captured_inherited`` (display only).
_DISPLAY_OWN_STAMP_TARGETS: frozenset[str] = frozenset({"battery_soc", "odometer_km"})
# #1881 — targets whose OWN stamp is marked for ``reconcile`` only. Only an own
# stamp gets an entry (False); a borrowed one gets none. The display skips a
# stamp only on True, so what a sensor shows does not change for these.
# #2072 — ``range_km`` joins: reconcile compares its own time with volkswagen.de.
_GUARD_OWN_STAMP_TARGETS: frozenset[str] = frozenset({"climatisation_state", "range_km"})


def _collect_paired_ts(payload: Any) -> dict[str, float]:
    """Key -> time of the ``timestamp`` entry that pairs with a value (#2096).

    Collected over the WHOLE payload before the walk, so the result cannot
    depend on where in the list an entry sits. A key is returned only when the
    file holds exactly one distinct time under it AND exactly one distinct
    value under the paired value entries (``.value``, not ``.state``).

    A value that SHARES its time entry with another one
    (``_SHARED_TS_BY_VALUE_KEY``) is returned under its own value key instead,
    under the same two conditions, counted for that value alone."""
    wanted = {*_PAIRED_TS_BY_VALUE_KEY.values(), *_SHARED_TS_BY_VALUE_KEY.values()}
    seen: dict[str, set[float]] = {}
    values: dict[str, set[str]] = {}
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            k = node.get("key")
            if isinstance(k, str) and k.strip().lower() in wanted and "value" in node:
                parsed = _parse_ts(node.get("value"))
                if parsed is not None:
                    seen.setdefault(k.strip().lower(), set()).add(parsed)
            ts_key = _PAIRED_TS_BY_VALUE_KEY.get(str(k).strip().lower()) if k else None
            name = node.get("dataFieldName")
            if ts_key is None and isinstance(name, str):
                ts_key = _PAIRED_TS_BY_NAME.get(name.strip().lower())
            if ts_key is not None and "value" in node:
                label = str(k or name).strip().lower()
                if label.endswith(".value") or label in _PAIRED_VALUE_UUIDS:
                    values.setdefault(ts_key, set()).add(str(node["value"]).strip())
            shared = str(k).strip().lower() if k else ""
            if shared in _SHARED_TS_BY_VALUE_KEY and "value" in node:
                values.setdefault(shared, set()).add(str(node["value"]).strip())
            stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
        elif isinstance(node, list):
            stack.extend(v for v in node if isinstance(v, (dict, list)))
    # A file with several snapshots (#465, #529) carries one entry per snapshot
    # under the SAME key, and a flat list does not say which value belongs to
    # which. One time for the whole file (the newest, or any other) would stamp
    # every value with it and let the list order decide again, so a key that
    # carries more than one distinct time pairs nothing. The same holds for a
    # key whose file carries several distinct values: a time entry beside only
    # one of them says nothing about the others.
    paired = {
        k: next(iter(v))
        for k, v in seen.items()
        if len(v) == 1 and len(values.get(k, ())) == 1
    }
    for value_key, shared_ts in _SHARED_TS_BY_VALUE_KEY.items():
        times = seen.get(shared_ts, set())
        if len(times) == 1 and len(values.get(value_key, ())) == 1:
            paired[value_key] = next(iter(times))
    return paired

# v2.17.4 — MEB/ID.x ships some data-points (notably the primary electric range,
# EU dict UUID 0ca40e18 "Value of the primary range") under a GENERIC
# ``dataFieldName`` ("value"/"unit"/…) that only the per-point ``key`` UUID
# disambiguates. Four dict entries share the name "value", so name-keying
# collapses them onto one last-wins field and the range is lost on ID.3/4/5/7.
# The flattener additionally keys such points by their ``key`` UUID so first()
# can resolve them by UUID.
_GENERIC_FIELD_NAMES: frozenset[str] = frozenset(
    # v2.18.2 — "open" added: the feed ships opening states as a generic ``open``
    # boolean point carrying its dictionary UUID in ``key`` (like the range point),
    # so it must count as generic for the UUID-alias below to disambiguate it.
    {"value", "unit", "state", "timestamp", "is_set", "type", "open"}
)
# v2.17.5 — ONLY alias the UUIDs we actually MAP. The 2.17.4 blanket alias
# emitted an ``eu_data_act.<uuid>`` key for EVERY generic-named point, which
# flooded the Vehicle Data Scout with dozens of unmapped timestamp/state UUID
# names per car ("46 new fields"). We now alias solely these known-mapped UUIDs;
# every other generic point keeps only its bare name + value (still Scout-visible,
# so discovery is unaffected) and no longer spams unmapped UUID rows.
_MAPPED_UUIDS: frozenset[str] = frozenset({
    "0ca40e18-0564-3eda-bcc0-7aee9ef44f04",  # primary range (electric on BEV / combustion on PHEV)
    # v2.18.2 (#794/#807) — single-boolean opening states. The feed encodes them
    # UUID-keyed under a generic ``open`` leaf; ~10 opening UUIDs share that leaf,
    # so the bare name collides and is meaningless without the UUID. Alias the
    # ones that fold cleanly into an existing single entity (trunk / engine hood /
    # front sunroof). Windows & doors are per-position (dict key ``[*]``) → later.
    "25ed3407-82de-353e-9f3e-f37952731932",  # trunk.open
    "8540dd41-556c-3e41-aea9-3e28f8d80a2a",  # enginehood.open
    "3d219e22-1311-3112-a9cc-f8db86a69a9f",  # sunrooffront.open
    "f5fa6f61-ea56-3be8-97e6-acc8543cc49e",  # "open" — sun roof opening status
    # v2.29.x — SoC/range/odometer UUID fallback layer, grounded in openWB's
    # `vweuda/libeuda.py` (commit e47e7e9, parse_vehicle_data). We resolve these
    # signals primarily by dataFieldName; this widens coverage to portal-only
    # cars (carnet-dead MEB/ID.x) whose export carries the value under a generic
    # leaf keyed ONLY by content-UUID, where our name path yields nothing. These
    # are aliased here and wired as the LAST-resort names in first() below, so
    # they can never out-compete a real name match. A UUID that never appears is
    # inert. NOTE: not yet confirmed against our own portal-only captures — safe
    # dormant hardening until a live capture proves the UUID surfaces for us.
    "ae0294b4-1286-3e98-a818-1485b8d88430",  # SoC (state_of_charge, primary — openWB)
    "ac1108b1-b8cc-3db9-a663-03d387e42223",  # SoC fallback
    "0a18a053-b4b0-3db1-be44-a6c5dba629b1",  # SoC fallback (Skoda-ish per openWB)
    "f89ed652-d104-3fa6-b7e2-ab7543309e7b",  # SoC fallback
    "506cb83e-f99f-3af3-bbeb-0429b69a78d9",  # SoC fallback
    "153e8c40-4c6c-3c17-a11b-0ecc35d55b81",  # cruising_range_combined (catalogue v2.0.0; openWB mislabels it "primary")
    "41c0805c-43e5-313e-9dfb-356cb8d20f7c",  # odometer (primary per openWB)
    "30cc36fd-71ca-3c09-9296-e94ebd47bd2b",  # odometer fallback
})

# #1195 (hangout6690, ID.3) — the EU Data Act portal ships TWO
# ``battery_state_report.soc`` points under DIFFERENT content-UUIDs: the live SoC
# and a "SoC at charge start" snapshot (confirmed against the official EU Data Act
# data dictionary, Continuous Data V6.0). The charge-start leaf is only updated —
# and re-stamped with a fresh capture time — when a charging session BEGINS, so
# the freshness resolver lets its stale value win the live SoC right after a
# charge starts (his car: charge-start 37% beating the live 24%). These UUIDs are
# the known charge-start-SoC datums; the walker remaps them onto a distinct leaf
# so they never compete for the live ``battery_state_report.soc``. The live SoC
# UUID (506cb83e) keeps the canonical leaf and wins. More UUIDs can be added here
# as reporters surface them; inert for any car that never ships this UUID.
_CHARGE_START_SOC_UUIDS: frozenset[str] = frozenset({
    "93b55324-6628-36df-8f76-8eba797fc59c",  # "SoC at charge start" (#1195)
    # #1380 (hangout6690) — his ID.3 ships two MORE charge-start-SoC UUIDs under
    # the same battery_state_report.soc leaf; a file that carries only one of
    # these (no live 506cb83e) otherwise re-latched the stale charge-start value.
    "7bddd5e7-43a4-3878-bd63-9502782f77a5",  # "SoC at charge start" (#1380)
    "bd4b6d50-b574-31e6-8141-8787ca5fec8c",  # "SoC at charge start" (#1380)
})

# #1022 — charge_power is emitted under the SAME dataFieldName
# (battery_state_report.charge_power) by several dict UUIDs with DIFFERENT units,
# so the UUID (not the value's fractional part) is the true scale discriminator.
# c8cb205f is described as "The float value" = already kW; the other three state
# "resolution of 0,1 kW" = deci-kW. These UUIDs are aliased in the walker EVEN on
# a non-generic leaf (see below) so the mapper can scale per encoding instead of
# guessing from decimals (which breaks on a car charging at an exact integer kW).
_CP_KW_UUIDS: frozenset[str] = frozenset({
    "c8cb205f-01c6-3c81-bda1-059b99ae6515",  # "The float value …" = kW, unscaled
})
_CP_DECI_UUIDS: frozenset[str] = frozenset({
    "44ed0d61-98c4-36df-b860-b077929a5797",  # "resolution of 0,1 kW" = deci-kW
    "8087d3b7-03bd-350a-95ef-bd8cb3ba20fa",
    "885d1abd-799d-344a-bf02-0d07c6d6eebf",
})
_CP_ENCODING_UUIDS: frozenset[str] = _CP_KW_UUIDS | _CP_DECI_UUIDS

# #1022 / #717 — charge_rate has the SAME split as charge_power above:
# battery_state_report.charge_rate is emitted under several dict UUIDs with
# different units, so the UUID (not the value) is the real scale discriminator.
# 1efb6000 is "The float value" (already km/h) and 732b602c is the canonical
# "Charge Rate" tagged unit=kmPerHour, while 0c60a14f / 1edd4c7f / 9e366e14 all
# say "resolution of 0,1" (deci) and 370c2092 (actual_charge_rate) is the same
# deci datum. Without this an ID.7 sending a plain 68.0 km/h (1efb6000) was
# divided to 6.8, and a car sending a deci 149 (0c60a14f) needs the /10 to reach
# 14.9. These UUIDs are aliased in the walker even on the non-generic charge_rate
# leaf so the mapper can scale per encoding.
_CR_KMH_UUIDS: frozenset[str] = frozenset({
    "1efb6000-6b54-366a-9233-d320699687cf",  # "The float value …" = km/h, unscaled
    "732b602c-ec3a-3f77-805f-77ec03bf0e5a",  # canonical "Charge Rate", unit=kmPerHour
})
_CR_DECI_UUIDS: frozenset[str] = frozenset({
    "0c60a14f-116d-3ccd-b551-940a0814364e",  # "resolution of 0,1" = deci km/h
    "1edd4c7f-90b3-3ca4-a748-3b78132aab1d",
    "9e366e14-a8ce-30b4-a204-b573596d1dbf",
    "370c2092-d983-38e4-861f-91482b7cff54",  # actual_charge_rate, same deci datum (#931)
})
_CR_ENCODING_UUIDS: frozenset[str] = _CR_KMH_UUIDS | _CR_DECI_UUIDS

# Every UUID whose value the walker must alias even off a non-generic leaf, so
# the mapper can pick the scale from the encoding instead of guessing.
_SCALE_ENCODING_UUIDS: frozenset[str] = _CP_ENCODING_UUIDS | _CR_ENCODING_UUIDS


def _num(value: Any) -> float | None:
    """Coerce a leaf value to float for sentinel/monotonic checks, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", "."))
        except (ValueError, AttributeError):
            return None
    return None


def _is_sentinel(name: str, value: Any) -> bool:
    """True if *value* is a "no reading" sentinel for field *name*."""
    n = _num(value)
    if n is None:
        return False
    low = name.lower()
    # v4.7.x (competitor-parity, rafaelhutter) — 65535 (0xFFFF) is VW's uint16
    # "no reading" marker on BOUNDED fields (SoC/range/charge-time/temp), but it
    # is a perfectly plausible reading on a CUMULATIVE odometer-class distance:
    # a car sitting at exactly 65,535 km. Name-agnostic dropping (via
    # _GLOBAL_SENTINELS) would blank that. Carve the mileage/odometer/lifetime
    # family out of the 65535 rule — "mileage"/"odometer" match every named
    # odometer + lifetime-distance source and NO bounded field (service/oil
    # intervals carry "distance", not "mileage"). The dedicated
    # drop_odometer_sentinel (2,000,000 km ceiling) still screens the real uint32
    # odometer sentinels; the three 32-bit markers stay global for all fields.
    if n == 65535.0 and ("mileage" in low or "odometer" in low):
        return False
    if n in _GLOBAL_SENTINELS:
        return True
    return any(needle in low and n in sents for needle, sents in _FIELD_SENTINELS)


def _is_monotonic(name: str) -> bool:
    low = name.lower()
    return any(h in low for h in _MONOTONIC_HINTS)


def _dataset_captured_ts(payload: Any) -> float | None:
    """Max capture timestamp across the dataset.

    A leaf whose NAME marks it a capture time and whose VALUE is the timestamp.
    Used as the default freshness floor for value-fields that carry no sibling
    timestamp, so even bare ``{soc: 80}`` fields rank by dataset freshness rather
    than collapsing to ``-inf`` (last-in-array).
    """
    best: float | None = None

    def consider(raw: Any) -> None:
        nonlocal best
        ts = _parse_ts(raw)
        if ts is not None and (best is None or ts > best):
            best = ts

    def scan(node: Any) -> None:
        if isinstance(node, dict):
            fname = node.get("dataFieldName") or node.get("name")
            if (
                isinstance(fname, str)
                and "value" in node
                and any(h in fname.lower() for h in _CAPTURED_NAME_HINTS)
            ):
                consider(node.get("value"))
            for k, val in node.items():
                if isinstance(k, str) and any(
                    h in k.lower() for h in _CAPTURED_NAME_HINTS
                ):
                    consider(val)
                if isinstance(val, (dict, list)):
                    scan(val)
        elif isinstance(node, list):
            for item in node:
                scan(item)

    scan(payload)
    return best


def _walk_fields(
    payload: Any,
    _ts_out: dict[str, float] | None = None,
    _syn_out: dict[str, set[str]] | None = None,
    _contested_out: dict[str, set[str]] | None = None,
    _uuid_out: dict[str, set[str]] | None = None,
    _delivery_out: dict[str, set[str]] | None = None,
    _inherited_out: set[str] | None = None,
    _paired_out: set[str] | None = None,
) -> dict[str, str]:
    """Flatten the EU Data Act dataset into ``{field_name: value}``.

    The portal ZIP contains a JSON dataset whose shape varies by firmware
    (flat eGolf vs structured MEB). We walk it defensively, collecting any
    node that carries a recognizable ``dataFieldName``/``name``+``value``
    pair, plus dotted-path fallbacks for nested ``{report: {field: v}}``
    shapes.

    v2.13.0 (P1) — LATEST-WINS. The portal ships an unordered event-log, so
    the same field can appear at several timestamps; the old first-wins
    ``setdefault`` picked an arbitrary (often oldest) value, which is why SoC /
    odometer jumped around for everyone on the portal. We keep, per field, the
    candidate with the freshest *genuine* per-point timestamp (read from a
    sibling ``_TS_KEYS`` key on the same node).

    b13 (#465 RaAdNe): VW returns several data points with the SAME logical
    name (e.g. four ``target_soc`` candidates, two ``soc`` values). We pick by
    genuine freshness, never by array order: a real per-point timestamp beats the
    inherited dataset floor, and the strictly-newer of two real timestamps wins.
    Fields nested inside an array (e.g. inside ``chargingProfiles[]``) no longer
    collapse onto the bare top-level key. Single-occurrence datasets are
    unaffected, so existing shape tests stay green.

    v2.15.4 (#529): snapshot COHERENCE. The ZIP is a flat, append-ordered
    multi-snapshot log; resolving each field independently let soc, odometer and
    last_seen surface from DIFFERENT snapshots — odometer in particular was
    lifted by a within-ZIP monotonic MAX from an arbitrary older snapshot while
    last_seen tracked the newest one, manufacturing a phantom "moved at night".
    Two changes make every field resolve to its latest available sample, so the
    surfaced values no longer contradict each other (the odometer is never from
    an older block than last_seen):
      1. Drop the odometer/mileage monotonic-MAX. Odometer now resolves to its
         latest-cct sample like every other field, so it tracks the same latest
         samples as soc/last_seen instead of a numeric max from an arbitrary
         older block. The "never goes backwards" guarantee (a11) is NOT lost —
         it is owned across polls by ``vehicle_cache.reconcile``
         (MONOTONIC_INCREASING_FIELDS), which rejects a regression vs the last
         PERSISTED value. That is the right layer: a within-ZIP max conflated
         genuinely-distinct snapshots; the persisted-value guard does not. (Note
         the a11 monotonic tests still pass — in each the newer timestamp legit-
         imately carries the higher reading, which latest-cct selects anyway.)
      2. On a tie with NO real per-point timestamp on either candidate, take the
         LAST write, not the first. The portal log is append-ordered, so a later
         duplicate is the newer sample. This flips the old first-seen tie-break
         that surfaced the stale earlier value (#529 S5/S6); it only affects the
         degenerate no-timestamp tie — real #465 payloads carry car_captured_time
         and resolve by freshness regardless, so #465 stays fixed.

    ``_ts_out`` (optional): if a dict is passed, it is filled with the RESOLVED
    real per-point capture ts of each surfaced field (only fields whose winning
    sample carried a genuine ts). #529 step 2 uses this so ``last_seen_at`` is
    never advanced past the snapshot the surfaced odometer actually came from.

    ``_syn_out`` (optional): if a dict is passed, it is filled with an EXPLICIT,
    bidirectional synonym map ``{spelling -> {the other spelling(s)}}`` recording,
    per PHYSICAL data-point node, the bare-leaf and container-qualified spellings
    we emit for the SAME datum (the v2.15.4 overreport fix below emits BOTH). This
    is the no-suppression-safe replacement for the old leaf+value heuristic in
    ``first()``: two synonyms ALWAYS originate from one node, so two distinct nodes
    that merely share a leaf name (e.g. ``battery_state_report.soc`` vs
    ``front_left_tyre.soc``) are NEVER synonyms and can never cross-collapse — even
    if their values happen to be equal.

    ``_delivery_out`` (optional, #465 BooM80): if a dict is passed, it is filled
    with the distinct ``dataFieldName``s VW actually delivered a value for
    (``"valued"``) vs those it shipped with a capture timestamp but NO ``value``
    (``"valueless"``). VW's EU-DA export can ship a field's NAME + when but omit
    the reading (BooM80's official export: 10 names, only 3 valued), so the raw
    feed looks "complete" while most fields carry nothing. Read-only visibility —
    a value-less point is still not surfaced (there is nothing to surface).
    Envelope-noise + credential names are excluded from both sets.
    """
    # name -> (value_str, ts, ts_real, ts_inherited); ts_real distinguishes a
    # genuine per-point timestamp from the inherited dataset-level floor
    # (-inf=unknown). ts_inherited flags a "real" ts that a point INHERITED from
    # a running ``car_captured_time`` marker in the flat event-log rather than
    # its OWN sibling timestamp — that ts is order-dependent (VW reorders the log
    # between exports), so it must not be trusted to decide a value conflict (#465).
    best: dict[str, tuple[str, float, bool, bool, bool]] = {}
    # #1088 — per-name value occurrence counts, so a contest with a clear
    # majority (the same reading repeated) can be resolved by mode instead of
    # left ambiguous. Only consulted for names that end up contested.
    counts: dict[str, dict[str, int]] = {}
    # #2204 — per name and per value, the content UUIDs of the points that
    # delivered that value under that name. A Scout row shows the winning value,
    # so it may name only the keys of the points that sent THAT value: a point
    # whose value lost (older, or outvoted by #1088) and a sibling attribute of
    # the same name never lend their key to the row.
    value_uuids: dict[str, dict[str, set[str]]] = {}
    dataset_ts = _dataset_captured_ts(payload)  # a11: dataset-level freshness floor
    paired_ts = _collect_paired_ts(payload)  # #2096: key-paired capture times
    # #2096 — names whose current best candidate has a key-paired time.
    paired_best: set[str] = set()
    climate_candidates: dict[str, list[tuple[float | None, str]]] = {}

    def add(
        name: Any,
        value: Any,
        ts: float | None,
        ts_real: bool,
        ts_inherited: bool = False,
        ts_shown_inherited: bool | None = None,
        point_uuid: str = "",
        paired: bool = False,
        point_has_own_time: bool = False,
    ) -> None:
        if not (isinstance(name, str) and name and value is not None):
            return
        if not isinstance(value, (str, int, float, bool)):
            return
        if name == "climatisation_state" and isinstance(value, str):
            state = value.strip().upper().replace("CLIMATISATION_STATE_", "")
            if state and state != "INVALID" and not _is_sentinel(name, value):
                climate_candidates.setdefault(state, []).append(
                    (ts if point_has_own_time else None, value)
                )
        vc = counts.setdefault(name, {})
        vc[str(value)] = vc.get(str(value), 0) + 1
        if point_uuid:
            value_uuids.setdefault(name, {}).setdefault(str(value), set()).add(
                point_uuid
            )
        # NO-SUPPRESSION (hard rule): sentinels ("no reading" / uint-max) must
        # NOT be dropped from the flattened surface here — that removed the
        # field from raw_unmapped (Scout) entirely, even for fields we never
        # consume but whose name merely contains a sentinel needle. We keep the
        # field Scout-visible; the sentinel VALUE is skipped only at mapping
        # time in first(), so no sentinel ever lands on a mapped target.
        cand = ts if ts is not None else float("-inf")
        cand_real = ts_real and ts is not None
        cand_inh = bool(ts_inherited) and cand_real
        # #2096 display only: was the stamp borrowed from a running marker? Kept
        # apart from ``cand_inh`` so that the conflict choice stays exactly as it
        # was (the UUID alias add never passed ``ts_inherited``).
        cand_shown = (
            bool(ts_inherited if ts_shown_inherited is None else ts_shown_inherited)
            and cand_real
        )
        prev = best.get(name)
        if prev is None:
            best[name] = (str(value), cand, cand_real, cand_inh, cand_shown)
            if paired:
                paired_best.add(name)
            return
        # #2096 — several points can share one name (#1195: a frozen
        # battery_state_report.soc under another key). A time paired by key is
        # evidence; a time borrowed from the list order is not. So a paired
        # candidate beats a borrowed one whatever the two times are, and the
        # pair is not recorded as contested.
        if paired and name not in paired_best and (prev[3] or not prev[2]):
            best[name] = (str(value), cand, True, False, False)
            paired_best.add(name)
            # A contest between the borrowed candidates before it is void: the
            # #1088 majority step would otherwise put one of their values next
            # to this paired time.
            if _contested_out is not None:
                _contested_out.pop(name, None)
            return
        # On an equal time the paired candidate stays, so that the list order
        # does not decide between the two.
        if not paired and name in paired_best and (
            cand_inh or not cand_real or cand == prev[1]
        ):
            return
        # #529: ALL fields (incl. monotonic odometer/mileage) resolve by genuine
        # freshness so they come from the same snapshot. Cross-poll monotonic
        # protection lives in vehicle_cache.reconcile, not here.
        prev_real = prev[2]
        prev_inh = prev[3]
        if cand_real and prev_real:
            # >= not >: a newer real ts wins, AND on an EQUAL real ts (two samples
            # in the SAME snapshot block, #529 S6) the later-appended one wins —
            # the log is append-ordered, so last-in-block is the newer reading.
            # #465 (Arno-MA-73): an INHERITED running-marker ts is order-dependent
            # — VW reorders the flat log, so the same stale record can inherit a
            # newer-looking marker and out-rank the real value (ID.4 SoC flipping
            # 57<->81). So a conflict is contested not only on an EQUAL ts but
            # whenever EITHER side's ts was inherited; reconcile-against-last
            # (order-independent) then decides instead of the array ordering.
            if (
                str(value) != prev[0]
                and _contested_out is not None
                and not _is_envelope_noise(name)
                and (cand == prev[1] or cand_inh or prev_inh)
            ):
                # The separating signal (append order OR an inherited marker) is
                # not evidence. Record both so a later layer that knows the
                # previous poll can prefer the plausible one. The pick below is
                # unchanged, so this is observation only — reconcile overrides it.
                _contested_out.setdefault(name, set()).update({prev[0], str(value)})
            if cand >= prev[1]:
                best[name] = (str(value), cand, True, cand_inh, cand_shown)
        elif cand_real and not prev_real:
            best[name] = (str(value), cand, True, cand_inh, cand_shown)  # real beats floor
        elif not cand_real and not prev_real:
            # #529 S5/S6: no real ts on either → append-ordered log ⇒ last wins.
            # #1088: but when the two values DISAGREE and neither carries a real
            # capture time, "last wins" is just array position — and the portal
            # dialects don't agree on order (an ID.7 export appends the STALE
            # sample last, surfacing e.g. 76 over the real 50). Record both so
            # vehicle_cache.reconcile can pick the candidate closest to the last
            # persisted value instead of trusting position. The pick below is
            # unchanged (still last), so #529 is not regressed — this only adds a
            # reconciliation hook for the previously-silent no-timestamp tie.
            if (
                str(value) != prev[0]
                and _contested_out is not None
                and not _is_envelope_noise(name)
            ):
                _contested_out.setdefault(name, set()).update({prev[0], str(value)})
            best[name] = (str(value), cand, False, False, False)
        # else: incumbent is real and candidate is not → keep the real one.
        if best[name] is not prev:
            if paired:
                paired_best.add(name)
                # #2096 — as on the early return above: the paired time must not
                # go out with a value that the #1088 majority step picks from
                # the contest before it.
                if _contested_out is not None:
                    _contested_out.pop(name, None)
            else:
                paired_best.discard(name)

    def walk(
        node: Any,
        prefix: str = "",
        node_ts: float | None = None,
        node_ts_real: bool = False,
        in_array: bool = False,
        node_ts_inherited: bool = False,
    ) -> None:
        if isinstance(node, dict):
            ts, ts_real, ts_inh = node_ts, node_ts_real, node_ts_inherited
            own_ts = False  # #465: node carried its OWN sibling timestamp key
            for tk in _TS_KEYS:
                if tk in node:
                    parsed = _parse_ts(node[tk])
                    if parsed is not None:
                        # OWN per-point timestamp — reliable, NOT inherited (#465).
                        ts, ts_real, ts_inh = parsed, True, False
                        own_ts = True
                        break
            # data-point shape: {dataFieldName|name: X, value: Y}
            fname = node.get("dataFieldName") or node.get("name")
            # #2096 — a paired value (battery_level_HV / mileage) takes the time
            # of its OWN ``timestamp`` entry, found by key, as a genuine own
            # stamp. Without that entry it keeps whatever it inherited, which is
            # then reported as inherited (and so never as its capture time).
            _pair_key = node.get("key")
            _pair_key = _pair_key.strip().lower() if isinstance(_pair_key, str) else ""
            _pair_uuid = _PAIRED_TS_BY_VALUE_KEY.get(_pair_key) or _PAIRED_TS_BY_NAME.get(
                fname.strip().lower() if isinstance(fname, str) else ""
            )
            if _pair_key in _SHARED_TS_BY_VALUE_KEY:
                _pair_uuid = _pair_key  # its time is returned under its own key
            _paired = False
            if _pair_uuid is not None and "value" in node and not own_ts:
                _pt = paired_ts.get(_pair_uuid)
                if _pt is not None:
                    ts, ts_real, ts_inh = _pt, True, False
                    _paired = True
            # #1195 — a battery_state_report.soc point keyed by a known
            # "SoC at charge start" UUID must NOT feed the live-SoC pool (its stale
            # value is re-stamped fresh at charge start and would out-freshen the
            # live reading). Remap it onto a distinct leaf: the value is still kept
            # (never suppressed), just no longer mistaken for the live SoC, so the
            # live battery_state_report.soc (UUID 506cb83e) wins cleanly.
            _sc_key = node.get("key")
            if (
                isinstance(fname, str)
                and fname.strip().lower() == "battery_state_report.soc"
                and isinstance(_sc_key, str)
                and _sc_key.strip().lower() in _CHARGE_START_SOC_UUIDS
            ):
                fname = "battery_state_report.soc_at_charge_start"
            # v4.7.11 (#465 BooM80) — field-delivery honesty. Classify this data
            # point on ONE axis so diagnostics can read "N of M": a point VW
            # shipped a value for is "valued"; one it delivered with its OWN
            # capture timestamp but no ``value`` is "valueless" — a name VW sent
            # empty (BooM80's official export: 10 names, 3 valued) that otherwise
            # vanished here silently and made a thin feed look complete. Require
            # own_ts (not merely an inherited floor) so a plain nested container
            # that happens to carry a ``name`` is not miscounted. Distinct names;
            # envelope-noise + credential names excluded from both sets.
            if (
                _delivery_out is not None
                and isinstance(fname, str) and fname.strip()
                and not _is_envelope_noise(fname)
                and fname.rsplit(".", 1)[-1] not in _CREDENTIAL_FIELDS
            ):
                if "value" in node:
                    _delivery_out.setdefault("valued", set()).add(fname.strip())
                elif own_ts:
                    _delivery_out.setdefault("valueless", set()).add(fname.strip())
            if fname is not None and "value" in node:
                # Lowercased to match the dictionary + mapping forms.
                pkey = node.get("key")
                pkey_l = pkey.strip().lower() if isinstance(pkey, str) else ""
                # #1100-#1117 — record which content-UUID a data point came
                # from, so the Scout report can name it. Ten different opening
                # UUIDs share the bare ``open`` leaf, so a report that says only
                # "open" is the same row for every reporter and nobody — us
                # included — can tell which opening it belongs to. Ten people
                # filed that identical row in a day. This does not change any
                # field name or mapping (the value is annotated at report time,
                # see raw_unmapped_fields); it just stops throwing away the one
                # piece of information that makes the row actionable.
                #
                # #2204 — recorded for every named point, under exactly the
                # names its value is stored under (the name here, the container
                # path below), not only for the generic names, and handed to
                # ``add`` with the value so that only the keys of the points
                # that sent the shown value reach the row (``value_uuids``). The
                # Scout looked any other name up by its last segment, so
                # ``battery_level.value`` on a CUPRA Raval was shown with the
                # UUID of the range point, the one point there named just
                # ``value``, and the reporter read it as the field's own. Only a
                # UUID-shaped key counts, because the report labels it ``uuid``.
                _point_uuid = pkey_l if _ENVELOPE_UUID_RE.match(pkey_l) else ""
                # #2096 — a generic name ("value") is shared by many points: the
                # pair goes to the UUID alias below, not to the shared name.
                _generic = (isinstance(fname, str)
                            and fname.strip().lower() in _GENERIC_FIELD_NAMES)
                add(
                    fname, node.get("value"), ts, ts_real, ts_inh,
                    point_uuid=_point_uuid, paired=_paired and not _generic,
                    point_has_own_time=own_ts,
                )
                # v2.17.4/v2.17.5 — when the leaf name is a GENERIC token, also key
                # by the per-point ``key`` UUID so points that collide on a bare
                # name (many "value" points on MEB/ID.x) don't collapse and first()
                # can resolve them by UUID (e.g. 0ca40e18 → primary range). Only
                # UUIDs we actually MAP are aliased (_MAPPED_UUIDS) — aliasing every
                # generic point flooded the Scout with unmapped UUID rows (2.17.4
                # regression).
                # Alias by UUID for (a) generic-leaf points whose UUID we map, OR
                # (b) the charge power / charge rate encoding UUIDs regardless of
                # leaf name: the SAME dataFieldName (battery_state_report.charge_power
                # or .charge_rate) is emitted by several UUIDs with different units,
                # and only the UUID says the scale (#1022/#717). (b) is a tight,
                # curated carve-out — everything else still requires the generic-leaf
                # gate.
                if pkey_l and (
                    (isinstance(fname, str)
                     and fname.strip().lower() in _GENERIC_FIELD_NAMES
                     and pkey_l in _MAPPED_UUIDS)
                    or pkey_l in _SCALE_ENCODING_UUIDS
                ):
                    add(pkey_l, node.get("value"), ts, ts_real,
                        ts_shown_inherited=ts_inh, paired=_paired)
                    # v2.24.2 (#959, #960, #961) — record the pair as synonyms,
                    # exactly like the container-qualified branch below already
                    # did. Without it the bare generic leaf was never reclaimed
                    # once first() consumed its UUID twin, so it re-surfaced as
                    # an "undiscovered field" on every single poll. Three people
                    # filed the identical one-row report for a bare ``open`` in
                    # one day, and that row is unactionable anyway: roughly ten
                    # opening UUIDs share the leaf, so no reporter can say which
                    # one it belongs to. Suppressing the leaf is NOT the answer
                    # here (see the no-suppression note further down); the leaf
                    # is genuinely consumed, the bookkeeping just never said so.
                    if _syn_out is not None and isinstance(fname, str):
                        _alias = pkey_l
                        _syn_out.setdefault(fname, set()).add(_alias)
                        _syn_out.setdefault(_alias, set()).add(fname)
                # v2.15.4 overreport fix: a data-point node reached through a
                # container (e.g. slope_consumption_values.ascent_slope_consumption
                # .physical_value) carries its full dotted path in ``prefix``. Emit
                # that CONTAINER-QUALIFIED key IN ADDITION to the bare leaf so (1)
                # the dotted first() forms actually match in the realistic portal
                # shape, and (2) ascent vs descent disambiguate — the bare leaf
                # ``physical_value`` is SHARED by both siblings and latest-wins
                # would otherwise collapse them to one value. The leftover bare
                # synonym is reclaimed by first()'s synonym-collapse so it does not
                # become a new chronic raw_unmapped re-reporter.
                if prefix and not in_array:
                    # #2204 — the qualified key carries the same point's UUID,
                    # so the Scout names it when this spelling is the row shown.
                    add(
                        prefix, node.get("value"), ts, ts_real, ts_inh,
                        point_uuid=_point_uuid, paired=_paired,
                    )
                    # Record the bare/qualified pair as EXPLICIT synonyms of each
                    # other (bidirectional). They come from THIS one physical node,
                    # so first()'s synonym-collapse is precise: it never touches a
                    # same-leaf field emitted by a DIFFERENT node.
                    if _syn_out is not None and isinstance(fname, str):
                        _syn_out.setdefault(fname, set()).add(prefix)
                        _syn_out.setdefault(prefix, set()).add(fname)
            for k, val in node.items():
                if k in ("dataFieldName", "name", "value"):
                    continue
                key = f"{prefix}.{k}" if prefix else str(k)
                if isinstance(val, (str, int, float, bool)):
                    add(key, val, ts, ts_real, ts_inh)
                    # b13 (#465): only emit the BARE name outside an array — a
                    # field inside e.g. chargingProfiles[] must not collapse
                    # onto the top-level key and clobber the active value.
                    if not in_array:
                        add(str(k), val, ts, ts_real, ts_inh)
                else:
                    walk(val, key, ts, ts_real, in_array, ts_inh)
        elif isinstance(node, list):
            # v2.15.1 (#465 RaAdNe): the portal ships a flat, ORDERED event-log
            # where each snapshot's capture time arrives as its OWN data-point
            # (``dataFieldName: car_captured_time``) rather than a sibling key, so
            # the per-point ts logic above never fires for it. Carry the running
            # capture time across the list so every following field inherits its
            # snapshot's REAL timestamp. Without it, a field repeated across
            # snapshots (e.g. ``settings.target_soc`` 100 then 80 after battery-care
            # lowered it) ties on the dataset floor and first-seen wins — surfacing
            # the stale 100 instead of the current 80 the car/app actually show.
            run_ts, run_real, run_inh = node_ts, node_ts_real, node_ts_inherited
            for item in node:
                if isinstance(item, dict):
                    ifn = item.get("dataFieldName") or item.get("name")
                    if (
                        isinstance(ifn, str)
                        and "value" in item
                        and any(h in ifn.lower() for h in _CAPTURED_NAME_HINTS)
                    ):
                        parsed = _parse_ts(item.get("value"))
                        if parsed is not None:
                            # #465: the following items INHERIT this running marker
                            # ts by adjacency — order-dependent (VW reorders the
                            # log), so flag it inherited. A conflict between two
                            # inherited-ts values is then reconciled against the
                            # last poll instead of trusting array order.
                            run_ts, run_real, run_inh = parsed, True, True
                walk(
                    item, prefix, run_ts, run_real,
                    in_array=True, node_ts_inherited=run_inh,
                )

    walk(payload, node_ts=dataset_ts)  # a11: bare fields inherit dataset freshness
    # #1088 — mode-aware contest resolution. When one field turns up several
    # times under a single capture time (a name-collision across UUIDs), a value
    # the export REPEATS is the real reading and a singleton twin is the stale
    # one (@PeterPrelo's ID export: 71 once vs 60 twice → 60). If one contested
    # value has a strictly higher occurrence count, resolve to it here and drop
    # it from the contested set: it is no longer genuinely ambiguous, so
    # reconcile's closest-to-last must not second-guess it and possibly latch the
    # stale twin. A true tie (each value once, e.g. #465's 57 vs 81) has no mode
    # and stays contested for reconcile to settle against the last known value.
    if _contested_out is not None:
        for name in list(_contested_out.keys()):
            vc = counts.get(name) or {}
            ranked = sorted(
                ((vc.get(v, 0), v) for v in _contested_out[name]),
                reverse=True,
            )
            if len(ranked) >= 2 and ranked[0][0] > ranked[1][0]:
                winner = ranked[0][1]
                prev = best.get(name)
                if prev is not None:
                    best[name] = (winner, prev[1], prev[2], prev[3], prev[4])
                del _contested_out[name]
    # #1881: list order, count and a nearby archive marker cannot tell an
    # old climate reading from a new one. Require a unique newest state,
    # and a plausible directly attached time from every candidate.
    if len(climate_candidates) > 1:
        climate_name = "climatisation_state"
        paired_best.discard(climate_name)
        latest_plausible = time.time() + SOC_TS_FUTURE_MARGIN_S
        own = [
            (stamp, state, raw)
            for state, points in climate_candidates.items()
            for stamp, raw in points
            if stamp is not None and 0 < stamp <= latest_plausible
        ]
        latest = max((stamp for stamp, _, _ in own), default=float("-inf"))
        latest_states = {state for stamp, state, _ in own if stamp == latest}
        if (
            len(own) == sum(map(len, climate_candidates.values()))
            and len(latest_states) == 1
        ):
            raw = min(raw for stamp, _, raw in own if stamp == latest)
            best[climate_name] = (raw, latest, True, False, False)
            if _contested_out is not None:
                _contested_out.pop(climate_name, None)
        else:
            # A climate-only archive still arrived: retain an empty leaf,
            # but expose neither a guessed state nor any borrowed time.
            best[climate_name] = ("", float("-inf"), False, False, False)
            if _contested_out is not None:
                _contested_out[climate_name] = set(climate_candidates)
    # #2744 — the climate ETA (``remaining_climate_time``) belongs to a specific
    # climate reading. When the portal ships several conflicting ETAs with no
    # resolvable newest (no own per-point time), the no-timestamp last-wins
    # fallback picks one by ARRAY ORDER, so the same records in a different
    # export order read 0 min vs 25 min (ID.Buzz, #2744). Withhold a contested
    # ETA (retain an empty leaf) so the field reads unavailable instead of
    # flipping with list order — the same ambiguity-over-guess rule already
    # applied to ``climatisation_state`` just above. A unanimous or
    # mode-resolved ETA is not contested and still shows.
    if _contested_out is not None:
        for _eta in ("remaining_climate_time", "remaining_climatisation_time"):
            if len(_contested_out.get(_eta, ())) > 1 and _eta in best:
                best[_eta] = ("", float("-inf"), False, False, False)
    if _uuid_out is not None:
        # #2204 — only the keys of the points that sent the value the row shows,
        # taken after the #1088 mode pass above, which can change that value.
        for name, entry in best.items():
            keys = value_uuids.get(name, {}).get(entry[0])
            if keys:
                _uuid_out.setdefault(name, set()).update(keys)
    if _ts_out is not None:
        # Expose only GENUINE (real) per-point capture timestamps; floor/unknown
        # (-inf) carry no snapshot identity and must not constrain last_seen.
        for k, (_v, ts_v, ts_real_v, _inh_v, shown_v) in best.items():
            if ts_real_v:
                _ts_out[k] = ts_v
                if shown_v and _inherited_out is not None:
                    _inherited_out.add(k)
                if k in paired_best and _paired_out is not None:
                    _paired_out.add(k)  # #2096: the time came from a key pair
    return {k: v[0] for k, v in best.items()}


def _to_float(raw: str | None) -> float | None:
    """Portal scalar → float, or ``None`` when there is no usable number.

    v4.10.0 — NON-FINITE values return None. ``float("nan")`` and
    ``float("inf")`` SUCCEED, and Python's json decoder accepts bare ``NaN`` /
    ``Infinity`` literals by default, so such a token really can arrive in a
    portal payload. Passing it on was harmful in three distinct ways:

    * ``_to_int`` raised ``ValueError: cannot convert float NaN to integer``,
      and it is called 66 times in this mapper — one junk token would abort the
      whole snapshot's mapping, discarding every good field beside it.
    * a NaN assigned to a mapped field reaches ``to_dict()`` and the diagnostics
      download, which HA serialises with the stdlib encoder — that emits the
      bare literal ``NaN``, which strict JSON parsers reject, so the dump a
      reporter attaches to an issue can no longer be read back.
    * a field with no range guard accepts it silently. Guards of the shape
      ``0 <= v <= 255`` do NOT let NaN through (every comparison against NaN is
      False, so such a guard rejects it) — which is exactly why the guard-less
      assignments are the exposed ones.

    Found by the non-finite case of the climatisation-duration tests (#1689);
    the same class of bug was caught by review in the vw.de fuel parser.
    """
    if raw is None:
        return None
    try:
        val = float(str(raw).replace(",", "."))
    except (ValueError, TypeError):
        return None
    return val if math.isfinite(val) else None


def _to_int(raw: str | None) -> int | None:
    f = _to_float(raw)
    return int(f) if f is not None else None


def _lead_float(raw: str | None) -> float | None:
    """Leading float of a '<number> Unit_<X>' portal scalar (#1622), else None.

    The EU Data Act BMS/BCM leaves ship their value with the unit appended as a
    token (e.g. "3644.0 Unit_MilliVolt"), which ``_to_float`` rejects. The
    quantity is fixed by the field name, so we take the leading number and leave
    the unit token to be validated in tests. Mirrors the split already used for
    ``shortTermAverageConsumption`` below.
    """
    if raw is None:
        return None
    parts = str(raw).split()
    return _to_float(parts[0]) if parts else None


# v4.10.0 (#1661, @dasebi91's ID.7 on ID.SW 5.6) — the portal also delivers whole
# UDS diagnostic responses, base64-encoded, under keys shaped
# ``LL_<ecu>UDS_ReadDataByIdentMeasuValue_<name>_0x<DID>`` (plus an optional
# ``_<n>`` instance suffix when the same DID arrives from several logical links).
# The official V6.0 catalogue lists 77 of them across 14 control units, so these
# are dispatched on the DID — the stable part — rather than on the full field
# name: the ECU prefix and the instance suffix carry no semantics, and matching
# whole names would miss every ``_0x1E0E_1`` variant another car ships.
_UDS_KEY_RE = re.compile(
    r"UDS_ReadDataByIdentMeasuValue_.*?_(0x[0-9A-Fa-f]+)(?:_\d+)?$"
)

# The DIDs we decode, lower-cased. Everything else stays Scout-visible: an
# envelope we cannot interpret must keep being reported, not be swallowed.
#   0x2AB6 cluster range display      0x2AF7 12 V battery health
#   0x27C3 outside humidity sensor    0x2BD  standard ambient conditions
#   0x1E0E/0F HV pack temp extremes   0x1E33/34 HV cell voltage extremes
_UDS_HANDLED_DIDS = frozenset(
    {"0x2ab6", "0x2af7", "0x27c3", "0x2bd", "0x1e0e", "0x1e0f", "0x1e33", "0x1e34"}
)

# DIDs whose base64 payload is a BARE NUMBER instead of a diagnostic envelope.
# ``_uds_envelope`` json-loads the payload and then requires a dict, so a bare
# number yields nothing and the dispatch loop never marks the key used — which
# is exactly how five Audis came to report these four on every poll (#1767).
#   0x4E94-97 remaining operation time of each wheel's tyre-pressure sensor
_UDS_SCALAR_DIDS: dict[str, str] = {
    "0x4e94": "fl",
    "0x4e95": "fr",
    "0x4e96": "rl",
    "0x4e97": "rr",
}

# The CAN "signal not available" byte. Four of the five cars reporting the DIDs
# above send it on all four wheels, so it is screened like the sentinels the
# per-wheel pressure families already drop. Anything else in the byte range is
# published: nothing evidences a second sentinel for this family.
_UDS_SCALAR_NOT_AVAILABLE = 255


def _uds_bare_scalar(raw: str | None) -> float | None:
    """Decode a base64 UDS payload that is a bare number, not an envelope.

    ``"MTIw "`` is the base64 of ``120`` plus the unit token the portal appends
    even when the unit is empty (#1772), so the same leading-token split
    ``_uds_envelope`` uses applies here.

    Returns the number for ANY payload that decodes to one, sentinels included.
    Reading a sentinel is an interpretation, so the field counts as handled and
    the caller's plausibility screen decides whether to publish it. Without
    that, the cars sending 255 would keep reporting the field as undiscovered.
    """
    if not raw:
        return None
    token = str(raw).split()
    if not token:
        return None
    try:
        text = base64.b64decode(token[0], validate=True).decode("ascii")
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError):
        return None
    return _to_float(text.strip())


def _uds_envelope(raw: str | None) -> tuple[dict[str, str], str | None]:
    """Decode one base64 UDS envelope into ``({param: value}, capture_ts)``.

    The payload is a JSON document (``diagDataResults_Response_Schema_V1.3``)
    whose values sit in ``DiagnosticData[].DataObjects[].Values[]``, sometimes one
    level deeper inside a ``Structure`` list. Only nodes reporting success are
    read, so a refused or timed-out ECU read can never be mistaken for a reading.
    Fail-soft throughout: anything unexpected yields ``({}, None)`` and the field
    stays Scout-visible rather than producing a half-parsed value.
    """
    if not raw:
        return {}, None
    # v4.12.1 (#1772, @HeBraun's ID.4 / #1769, @derschneewolf) — in the UDS and
    # BMS/BCM field families the portal appends its unit token to a value even
    # when the unit is empty, so an envelope arrives as ``"<base64> "`` and can
    # arrive as ``"<base64> Unit_X"``. Scope deliberately stated narrowly: the
    # append is evidenced on these families (#1622 for the scalars, #1769 for
    # the envelopes) and NOT on the top-level continuous leaves — a survey of
    # the live third-party portal readers found none that splits a value on
    # whitespace, and several parse the plain fields with parsers that would
    # reject a stray space outright, so those fields cannot be carrying one.
    # ``validate=True`` rejects any character outside
    # the alphabet, a space included, so the whole envelope was discarded — and
    # because the dispatch loop only marks a key used after a NON-empty decode,
    # that is exactly how an ID.4 came to report all eight DIDs we decode as
    # new fields. Base64 never contains whitespace, so the leading token is the
    # payload; this is the split ``_lead_float`` already uses for the scalar
    # leaves (#1622, ``"3644.0 Unit_MilliVolt"``). Strictness is kept: only the
    # separator is forgiven, a corrupt payload still yields nothing.
    token = str(raw).split()
    if not token:
        return {}, None
    try:
        doc = json.loads(base64.b64decode(token[0], validate=True))
    except (ValueError, TypeError, binascii.Error):
        return {}, None
    if not isinstance(doc, dict):
        return {}, None
    nodes = doc.get("DiagnosticData")
    if not isinstance(nodes, list):
        return {}, None
    params: dict[str, str] = {}
    captured: str | None = None

    def _collect(val: Any) -> None:
        if isinstance(val, list):
            for item in val:
                _collect(item)
            return
        if not isinstance(val, dict):
            return
        name = val.get("ParamShortName")
        if isinstance(name, str):
            inner = val.get("Value")
            if isinstance(inner, (str, int, float)) and name not in params:
                params[name] = str(inner)
            _collect(val.get("Structure"))

    for node in nodes:
        if not isinstance(node, dict):
            continue
        if str(node.get("DiagNodeStatus", "")).lower() != "success":
            continue
        ts = node.get("Timestamp")
        if isinstance(ts, str) and captured is None:
            captured = ts
        for obj in node.get("DataObjects") or ():
            if not isinstance(obj, dict):
                continue
            if str(obj.get("Result", "Success")).lower() != "success":
                continue
            _collect(obj.get("Values"))
    return params, captured


def _overflow_flag(raw: str | None, current: bool | None) -> bool | None:
    """#1661 — a BMS counter's "übergelaufen" flag, fill-if-empty.

    The signal reports the literal token ``Ueberlauf`` when the counter has
    wrapped at least once, and a negated form otherwise. Only those two shapes
    are believed: an unrecognised token leaves the flag unset rather than
    claiming the counter is intact, because the flag's whole job is to say
    whether the kWh total beside it can be trusted.
    """
    if current is not None or raw is None:
        return current
    token = str(raw).strip().lower()
    if not token:
        return current
    negated = token.startswith(("kein", "nicht", "no_", "not_")) or "nicht_ueber" in token
    if "ueberlauf" in token or "overflow" in token:
        return not negated
    return current


def _parse_pers_location(value: Any) -> tuple[float | None, float | None]:
    """#1378/#923 — parse the MEB portal ``persLocation`` leaf into a validated
    ``(lat, lon)``. Škoda Elroq (and other MEB cars) DO ship the vehicle position
    in the continuous feed under ``persLocation`` = ``"[<lat>, <lon>]"`` (a bracketed decimal pair as a
    *string*, six decimals) —
    the sample #923 was waiting for (the position module's docstring assumed the
    continuous feed carried none). Returns ``(None, None)`` unless the value is a
    two-element numeric pair inside real-world bounds and not the null-island
    ``0,0`` sentinel — so a malformed value, a charging/destination coordinate, or
    a placeholder can never be mistaken for the car's position. Conservative by
    design: it only trusts a well-formed, in-range pair.
    """
    pair: Any = value
    if isinstance(value, str):
        s = value.strip()
        try:
            pair = json.loads(s)
        except (ValueError, TypeError):
            parts = [p.strip() for p in s.strip("[]").split(",")]
            pair = parts if len(parts) == 2 else None
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        return (None, None)
    try:
        lat = float(pair[0])
        lon = float(pair[1])
    except (ValueError, TypeError):
        return (None, None)
    if (
        -90.0 <= lat <= 90.0
        and -180.0 <= lon <= 180.0
        and not (lat == 0.0 and lon == 0.0)
    ):
        return (lat, lon)
    return (None, None)


def _whole_number(raw: Any) -> bool:
    """True for an integer reading (``50800000`` / ``"50800000"``), not ``"50.8"``."""
    return re.fullmatch(r"[+-]?[0-9]+", str(raw).strip()) is not None


def _coord_pair(lat_raw: Any, lon_raw: Any) -> tuple[float | None, float | None]:
    """#2742/#2706 — validate two SEPARATE scalar coordinate leaves into a
    ``(lat, lon)`` in degrees.

    The structured (``location.latitude.value`` + ``location.longitude.value``)
    and flat (``latitude``/``longitude``) continuous-export position forms ship
    the coordinates as separate leaves, not the bracketed ``persLocation`` string.
    Same acceptance rule as :func:`_parse_pers_location`: a well-formed, in-range
    pair that is not the ``0,0`` null-island, else ``(None, None)``.

    Integer MICRODEGREES are scaled to degrees first. Confirmed on one raw ID.7
    export (#2742, @VasekCZ81): both structured leaves were 8-digit integers that
    matched the parked position once divided by 1,000,000. VW's 2.0.0 catalog
    agrees: it types those leaves as ``int`` and gives its ``Latitude`` /
    ``Longitude`` points the unit ``microdegrees``. [Inference] for the flat
    lower-case leaves, whose raw values nobody has shown yet.

    Only a pair of WHOLE numbers that cannot be degrees is scaled, and both axes
    together, so a decimal-degree pair is read as before. Whatever is still out
    of range after scaling is dropped: an unknown encoding yields no fix.
    """
    lat = _to_float(lat_raw)
    lon = _to_float(lon_raw)
    if lat is None or lon is None:
        return (None, None)
    if (
        (abs(lat) > 90.0 or abs(lon) > 180.0)
        and _whole_number(lat_raw)
        and _whole_number(lon_raw)
    ):
        lat, lon = lat / 1_000_000, lon / 1_000_000
    if (
        -90.0 <= lat <= 90.0
        and -180.0 <= lon <= 180.0
        and not (lat == 0.0 and lon == 0.0)
    ):
        return (lat, lon)
    return (None, None)


def _dur_to_min(raw: str | None) -> int | None:
    """Parse a charging/climate duration to whole minutes (v2.15.2, #511 Ra72xx).

    The EU portal sends seconds with a trailing ``s`` (e.g. ``"2400s"`` = 40 min,
    ``"0s"`` = 0). A bare number is treated as already-minutes (older firmwares),
    preserving the previous behaviour.
    """
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    if s.endswith("s"):
        f = _to_float(s[:-1])
        return int(f // 60) if f is not None else None
    f = _to_float(s)
    return int(f) if f is not None else None


# #1202 (CUPRA Raval) — SEAT/CUPRA ship the remaining charge time as a value+unit
# pair, the unit being the dictionary enum TIME_UNIT_* (not the "2400s" form that
# _dur_to_min handles).
_TIME_UNIT_TO_MIN: dict[str, float] = {
    "time_unit_milliseconds": 1.0 / 60000.0,
    "time_unit_seconds": 1.0 / 60.0,
    "time_unit_minutes": 1.0,
    "time_unit_hours": 60.0,
    "time_unit_days": 1440.0,
}


def _finished_time_to_min(value: str | None, unit: str | None) -> int | None:
    """Convert a ``remaining_time_finished`` value+unit pair to whole minutes.

    #1202 (CUPRA Raval) — the SEAT/CUPRA dialect for "time until charging
    finishes": a number plus a separate ``TIME_UNIT_*`` enum. An unknown or
    ``TIME_UNIT_UNDEFINED`` unit is treated as minutes (the portal's usual scale
    for a bare number), matching ``_dur_to_min``.
    """
    f = _to_float(value)
    if f is None:
        return None
    factor = _TIME_UNIT_TO_MIN.get(str(unit or "").strip().lower(), 1.0)
    return int(f * factor)


def _local_wallclock(raw: str | None) -> str | None:
    """Normalise a timestamp the feed states as LOCAL wall-clock time.

    #1903 (@keylogicjohan) — the charge-timer fields arrive as the car's own
    wall-clock time carrying a ``Z``. His ID.7 in Sweden (UTC+2) reported
    ``2026-10-20T18:28:00Z`` for a session the charger itself logged starting at
    ``18:28:00+02:00``, so the ``Z`` is wrong rather than the clock. Taken at
    face value the sensors and the charging calendar were two hours late.

    His report is also what made this fixable narrowly rather than globally:
    the OTHER timestamps in the same feed are genuinely UTC — he cross-checked
    ``last_seen_at`` against ``instrument_cluster_time`` and they agree. So this
    is not a feed-wide offset needing the car's timezone; it is two fields that
    are naive local wearing a UTC suffix, and only those two call this.

    Naive is NOT an option as the output. Every timestamp consumer in this
    integration reads a naive value as UTC (``raw.replace(tzinfo=timezone.utc)``
    in the sensor layer, ``dt.replace(tzinfo=dt_util.UTC)`` in the calendar), so
    stripping the suffix would re-introduce the same two-hour error one layer
    down. The wall-clock reading is therefore re-stamped with the system's local
    zone, which is the Home Assistant timezone in every normal install.

    The limitation, stated rather than hidden: for a car in a different timezone
    from the Home Assistant instance this is wrong by the difference between
    them, and the feed carries nothing that would let us do better — the
    correct value is only knowable in the car's own local time.

    A numeric value is an epoch, which is absolute and needs none of this, so it
    is handed to :func:`_epoch_or_iso` unchanged.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        float(s)
    except (ValueError, TypeError):
        pass
    else:
        return _epoch_or_iso(s)
    from datetime import datetime  # noqa: PLC0415

    try:
        parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s  # unparseable — pass through, same contract as _epoch_or_iso
    local_zone = datetime.now().astimezone().tzinfo
    return parsed.replace(tzinfo=local_zone).isoformat()


def _epoch_or_iso(raw: str | None) -> str | None:
    """Normalise a capture timestamp to ISO-8601 UTC.

    v2.15.1 — epoch seconds (or milliseconds) → ISO-8601 UTC string; an
    already-ISO string passes through unchanged. Unparseable → None.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    # Numeric → epoch seconds (ms heuristic: > 1e12).
    try:
        f = float(s)
    except (ValueError, TypeError):
        return s  # non-numeric → assume it's already an ISO/string timestamp
    from datetime import datetime, timezone

    if f > 1e12:
        f /= 1000.0
    try:
        return datetime.fromtimestamp(f, tz=timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def _plausible_iso_ts(raw: object) -> str | None:
    """Return a stripped ISO-8601 string, or None for a placeholder/invalid time.

    The EU portal reports "no value" as the Unix epoch (``1970-01-01T00:00:00Z``)
    or year 1; both are rejected, as is anything that is not ISO-parseable (a
    TIMESTAMP sensor raises on it). A real time passes through unchanged.
    """
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.year < 2000:
        return None
    return s


def _is_miles(unit_raw: str | None) -> bool:
    """True if a portal distance-unit companion field denotes miles.

    The portal ships either a string (``MILES``/``MILE``/``MI``/``KM``…) or a
    numeric enum (``0`` = km, ``1`` = miles) — the numeric ``1`` case is a known
    miles-vs-km pitfall confirmed against real UK/US portal payloads.
    """
    if unit_raw is None:
        return False
    return str(unit_raw).strip().lower() in ("miles", "mile", "mi", "1")


# Source leaves whose unit is FIXED at kilometres, so a value taken from them
# must never go through the miles post-process — not even on a car whose
# ``mileage.unit`` companion says miles.
#
# Grounded in the official V6.0 catalogue (1891 continuous field definitions),
# which models the question structurally: a unit COMPANION exists for exactly
# eight data points (``mileage.unit``, ``distance.unit``, the two
# ``estimatedcruisingrange*.unit``, ``battery_state_report.cruising_ranges.[*]
# .unit``, ``service_maintenances.[*].due_in_{distance,time}.unit`` and
# ``tires.[*].unit``) — those are the points whose unit varies per car, which is
# also why ``mileage`` itself is documented with NO unit at all. Every leaf
# below instead declares ``km`` in its own unit column, several of them in the
# description as well ("in kilometer", "always in km", "in each case in
# kilometers"). Scaling those by 1.60934 on a miles car produced a 1.6x error
# rather than fixing one.
#
# ``inspection_distance`` is the snake-case spelling of the camel-case
# ``inspectionDistance`` the catalogue documents as "(km)"; same datum, so it
# travels with it. ``_UDS_KM_SOURCE`` marks the values decoded from the
# instrument-cluster DID 0x2AB6 block, which is read ONLY when that envelope
# states its unit is kilometres (see the gate there) — km by construction.
# Those two were never actually scaled, because that block is decoded further
# down than the post-process runs; recording their source is insurance, so the
# escape is explicit rather than a property of where the lines happen to sit.
_UDS_KM_SOURCE = "uds:0x2ab6"
_FIXED_KM_LEAVES: frozenset[str] = frozenset({
    "cruising_range_primary_engine",
    "cruising_range_secondary_engine",
    "cruising_range_combined",
    "inspectionDistance", "inspection_distance",
    "maintenance_interval_distance_until_inspection",
    "maintenance_interval_distance_until_oil_change",
    "maintenance_interval_monthly_mileage",
    "short_term_data_mileage", "short_term_data_start_mileage",
    "long_term_data_mileage", "long_term_data_start_mileage",
    # #1403 — both one-time-export range names declare kilometres in the
    # catalogue ("Estimated cruising range in kilometer"; unit column "km"), so
    # the miles post-process must leave them alone. Without this a UK car whose
    # display unit is miles would have its 148 km published as 238.
    "cruisingRangeElectricInKm", "batteryStatus.cruisingRange.range",
    _UDS_KM_SOURCE,
})


_ENUM_PREFIXES = (
    "CHARGE_STATE_", "CHARGE_MODE_", "CHARGING_MODE_",
    "IMMEDIATE_ACTION_STATE_",
    # v2.15.1 — charge-type / scenario / charge-reason enum families.
    "CHARGE_TYPE_", "CHARGING_SCENARIO_", "PROFILE_CHARGE_REASON_",
    # v2.15.3 — charge-settings enum families (#465/#514 settings.* block).
    # NOTE: the dict enum tokens are MAX_CHARGE_CURRENT_{INVALID,REDUCED,MAXIMUM,
    # MAX} — the prefix is MAX_CHARGE_CURRENT_ (NOT *_AC_, which is the field
    # name suffix, not the value prefix).
    "CHARGE_MODE_SELECTION_", "MAX_CHARGE_CURRENT_", "AUTO_UNLOCK_AC_",
    "BCAM_ACTIVATION_",
    # v2.15.4 — next-charging-timer reachability enum family (#521/#522 Scout).
    # Tokens: TARGET_REACHABILITY_{INVALID,CALCULATING,REACHABLE,NOT_REACHABLE}.
    # (report_type has no dict-listed values yet — no prefix; _shorten_enum keeps
    # its raw value until a real sample confirms one.)
    "TARGET_REACHABILITY_",
    # v2.15.5 — report-trigger reason enum family (update_reason, many VW-EU
    # Scouts). Tokens: UPDATE_REASON_{INVALID,CHARGING,CLAMP15_OFF,CLAMP15_ON,
    # CLIMATISATION,OTHER} — dict-confirmed, so _shorten_enum strips the prefix.
    "UPDATE_REASON_",
    # v4.10.0 (#1444) — battery-care-mode notification family. Only the INVALID
    # token actually carries the prefix in the catalogue's value list; the rest
    # are already bare, so _shorten_enum simply passes them through.
    "BCAM_NOTIFICATION_",
    # v4.10.0 — the envelope delivery marker's family (leaf ``trigger``). Only
    # TRIGGER_NO_REASON observed so far, across 22 Scouts and four brands; the
    # prefix is stripped so the sensor reads "NO_REASON" rather than shouting
    # the protocol family at the user. See portal_delivery_trigger.
    "TRIGGER_",
    # #1403 grounding — the plug families. The catalogue documents
    # PLUG_CONNECTION_STATE_{INVALID,CONNECTED,DISCONNECTED} (name
    # plug_states.[*].plug_connection_state, cluster "All Data") and the
    # PLUG_LOCK_STATE_/FLAP_LOCK_STATE_ families appear in our own fixtures.
    # Without the prefix the verbose token reached the connected test verbatim
    # and matched nothing, so a CONNECTED plug published plug_connected=False.
    "PLUG_CONNECTION_STATE_", "PLUG_LOCK_STATE_", "FLAP_LOCK_STATE_",
)

# v2.15.1 — labels appended to ``available_charge_modes`` per truthy
# charge_mode_selection_options flag. ONE list attribute, no per-flag entity.
_CHARGE_MODE_SUPPORT_LABELS: tuple[tuple[str, str], ...] = (
    ("immediate_charging", "IMMEDIATE"),
    ("timer_charging", "TIMER"),
    ("timer_charging_climatization", "TIMER_WITH_CLIMATISATION"),
    ("preferred_charging_times", "PREFERRED_CHARGING_TIMES"),
    ("only_own_current", "ONLY_OWN_CURRENT"),
    ("home_storage_charging", "HOME_STORAGE"),
    ("immediate_discharging", "IMMEDIATE_DISCHARGING"),
)


def _shorten_enum(value: str | None) -> str | None:
    """Strip a verbose VW protocol prefix from an enum label for display
    (e.g. ``CHARGE_STATE_CHARGING_HV_BATTERY`` → ``CHARGING_HV_BATTERY``).
    Already-short / non-prefixed values pass through unchanged."""
    if not isinstance(value, str):
        return value
    up = value.upper()
    # v2.15.3 — match the LONGEST applicable prefix, not the first listed: the
    # families overlap (``CHARGE_MODE_`` is a prefix of ``CHARGE_MODE_SELECTION_``)
    # so first-match would strip too little. Longest-first is order-independent.
    best = ""
    for pref in _ENUM_PREFIXES:
        if up.startswith(pref) and len(value) > len(pref) and len(pref) > len(best):
            best = pref
    return value[len(best):] if best else value


# #931 (2026-07, Golf GTE — SparkyDan555) — the portal's charge rate is
# unit-TAGGED by a companion enum (dict UUIDs 1f9c6e86 / 9ca09c8a / f01dccee:
# CHARGE_RATE_UNIT_INVALID, _KM_PER_H, _KM_PER_MIN, _MILES_PER_H,
# _MILES_PER_MIN). We publish ``charging_rate_kmh`` as km/h, so a miles-tagged
# rate must be converted or the sensor's declared unit is simply untrue — the
# reporter's car tags ``miles_per_h`` and its rate read far too fast in HA.
_MILES_TO_KM = 1.609344


def _charge_rate_to_kmh(value: float, unit: str | None) -> float:
    """Normalise a portal charge rate to km/h using its companion unit enum.

    An absent / unknown / INVALID unit passes through unchanged: km/h is what
    the canonical dict entry (UUID 732b602c, unit=kmPerHour) already means, so
    "no unit" must never silently rescale an already-correct value. Matching is
    on the enum TAIL and case-insensitive because the portal ships both the
    verbose dict spelling and a shortened lowercase variant of the same token.
    """
    if not isinstance(unit, str) or not unit:
        return value
    u = unit.strip().upper()
    if u.endswith(("PER_MIN", "PERMIN")):
        value *= 60.0
    if "MILE" in u:
        value *= _MILES_TO_KM
    return value


# b1/A6 — cap raw-discovery fields kept on the diagnostic sensor's attributes,
# so a pathological payload can't bloat the recorder / state machine.
_RAW_FIELD_CAP = 250

# Fields that are credential material rather than anything about the car.
# ``idp_idt`` is an identity token for the ACCOUNT HOLDER: the portal puts it in
# the export because the export is built for the signed-in person. We never read
# it, and VW's own dictionary describes it only as "The string value of 'idp
# IDt'".
#
# This is a deliberate, single exception to the rule that every discovered field
# stays visible until it is mapped. Everywhere else that rule holds, because a
# hidden field is a field nobody ever maps. Here the alternative is worse:
# keeping the name means eventually mapping it, and mapping it would write a
# token that identifies a real person into the entity state, from where it
# travels into every backup and every diagnostics download attached to an issue.
# Our own masker is the only reason it did not already appear in full in a
# public bug report.
#
# Withheld, not silently dropped: the count is logged on every poll, so the
# behaviour is observable rather than invisible.
_CREDENTIAL_FIELDS: frozenset[str] = frozenset({
    "idp_idt",
    # Scout 2026-09-25 (#1510) — a signed auth/attestation token whose value is a
    # hex blob embedding the VIN plus a cryptographic signature. Credential +
    # identity material, never vehicle data; withheld entirely (not merely
    # silenced) so the VIN never reaches the diagnostic sensor or a public Scout
    # report — one Scout issue already surfaced a decodable VIN inside this blob.
    "auth_signature_response",
})

# b14 — NO field suppression. Policy (Prash): never hide Scout/raw fields; every
# portal field is surfaced so it can be mapped. (The b10 ``_SCOUT_SKIP_FIELDS`` /
# ``_is_noise`` filter was removed — we map everything, we don't suppress.)
#
# v2.18.1 — the ONE carve-out (Prash's ruling 2026-07-17): pure ENVELOPE /
# IDENTITY metadata is not vehicle data and not mappable — the account id, the
# VIN, poll/message envelope timestamps, the generic per-point names the export
# reuses on every datum (state / value / unit / key), and the raw per-export
# point UUIDs (whose real meaning is recovered via the Data Dictionary join, not
# the Scout). They repeat on every poll and would otherwise flood the Scout
# forever, so they ARE dropped from the raw/Scout surface. Anything with a real,
# vehicle-specific field name still surfaces — the no-suppression rule holds for
# everything except this metadata repetition.
# NOTE (v2.20.1): do NOT union this with ``_GENERIC_FIELD_NAMES``. The two sets
# serve different purposes and are intentionally NOT identical: the generic set
# drives the flattener's UUID-aliasing, whereas this set silences pure envelope
# noise for the Vehicle Data Scout. The generic-but-ambiguous leaves ``open`` /
# ``type`` / ``is_set`` are DELIBERATELY left Scout-visible under the
# no-suppression policy (see test_v2181_ambiguous_open_stays_visible, #794/#807)
# until their meaning is known — carving them would suppress an unidentified
# real field, which the mapping policy forbids.
_ENVELOPE_NOISE_LEAVES: frozenset[str] = frozenset({
    "user_id", "userid", "vin", "timestamp", "timestamputc",
    "echo", "message_id", "state", "value", "unit", "key",
    # Scout 2026-09-25 (#1447–1460, Prash's ruling) — portal SESSION / REQUEST
    # envelope metadata, not vehicle data: the consent/auth level and the export
    # request's transaction id repeat on every poll and describe the request, not
    # the car. Leaf-matched, so the meaningful charging-session
    # ``ocpp_transaction_id`` (a DIFFERENT leaf) stays fully Scout-visible — the
    # no-suppression rule still holds for everything with a real field name.
    "auth_level", "transaction_id",
})
_ENVELOPE_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
# Unanchored — masks a UUID embedded ANYWHERE in a string (e.g. the IDP session
# cookies literally NAMED ``s_<uuid>`` / ``d_<uuid>``, where the UUID is in the
# name itself). Used by the redacted 401 auth-state dump (#1340).
_EMBEDDED_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


# Containers that are the ENVELOPE itself rather than a part of the car: the
# walker emits both the bare leaf and a container-qualified twin, so these are
# the prefixes that must not make a generic leaf look like a real field name.
# ``eu_data_act`` is our own endpoint tag; ``Data`` and ``dataPoints`` are the
# portal's response wrappers. None of the three appears in the official field
# catalogue, which is the test: a container the catalogue names is part of the
# car, a container it does not name is packaging.
_ENVELOPE_CONTAINERS: frozenset[str] = frozenset({
    "eu_data_act", "data", "datapoints",
})


def _is_envelope_noise(key: str) -> bool:
    """True for account / VIN / envelope-timestamp / generic-name / point-UUID
    keys — the v2.18.1 carve-out from the no-suppression rule (see comment
    above). Matched on the leaf so bare and container-qualified spellings both
    catch (``vin`` and ``eu_data_act.vin``; ``Data.key`` → ``key``).

    v4.12.1 (#1780, @kmeinderink) — a leaf match ALONE was far too blunt. In the
    one-time export's dialect the generic leaf is part of the official field
    name: ``door_info.front_left.door_status.value`` is catalogued under exactly
    that name, and silencing it on its ``value`` leaf hid **231 published
    fields** from the Vehicle Data Scout — the whole ``*_info.*.value`` family,
    the ``.unit`` companions that would let us map a quantity without guessing
    its scale, and ``tires.[*].state`` among others. That is why nobody ever
    filed these: discovery could not see them, and the reporter had to find his
    own door and window states by reading his downloaded export by hand.

    So a generic leaf only counts as noise when it is generic all the way up —
    bare, or qualified by nothing but the envelope container. One further dot of
    real path means the catalogue has a name for it and the no-suppression rule
    applies. The 142 catalogue entries that are bare ``timestamp`` /
    ``message_id`` / ``state`` / ``value`` stay silenced, which is what the
    carve-out was for.
    """
    leaf = key.rsplit(".", 1)[-1].strip().lower()
    if leaf not in _ENVELOPE_NOISE_LEAVES and not _ENVELOPE_UUID_RE.match(leaf):
        return False
    path = key.strip().lower()
    head, _, rest = path.partition(".")
    if rest and head in _ENVELOPE_CONTAINERS:
        path = rest
    return "." not in path


# v4.7.12 (Scout #1421 follow-up) — containers whose ``.is_set`` present-flag the
# EU Data Act export ships as a SEPARATE data point ("<container>.is_set": true).
# Consumed as metadata in map_dataset_to_vehicle_data (see there for WHY none of
# them feeds an entity). Deliberately NOT folded into _ENVELOPE_NOISE_LEAVES: that
# set silences a leaf under EVERY container, which would also hide the is_set of a
# container we have not identified yet — the no-suppression policy forbids that.
# Named, already-mapped containers only.
_IS_SET_METADATA_CONTAINERS: tuple[str, ...] = (
    "acknowledge",
    "battery_level_HV",
    "enginehood",
    # #2457/#2486/#2512: the primary cruising-range estimate is an already-mapped
    # range source (see estimatedcruisingrangeprimary.value below) and already
    # supplies a .state companion (_STATE_COMPANION_CONTAINERS); consume its
    # .is_set present-flag as metadata too, for the same reason.
    "estimatedcruisingrangeprimary",
    "hvbatterytemperature",
    "mileage",
    "outdoor_temperature",
    "trunk",
)

# Containers that ship a VALIDITY COMPANION beside their reading: a
# ``<container>.state`` leaf valued VALID or INVALID, saying whether the
# sibling value from the same container can be trusted. Scout #1797 (VW ID.3
# Neo Life: enginehood + trunk), #1803 and #1795 (CUPRA Raval: the primary
# range) reported these on every poll because nothing consumed them, which is
# how four issues came to describe the same three leaves.
#
# Named, already-mapped containers only, exactly like
# ``_IS_SET_METADATA_CONTAINERS`` above and for the same reason: a blanket rule
# over every ``*.state`` leaf would also consume the companion of a container
# we have not identified yet, and the no-suppression policy forbids hiding a
# field we do not actually use. An unknown container's companion stays visible
# to the Scout, which is correct — that one is a real discovery.
_STATE_COMPANION_CONTAINERS: tuple[str, ...] = (
    "enginehood",
    "estimatedcruisingrangeprimary",
    "trunk",
)


def map_dataset_to_vehicle_data(
    fields: dict[str, str],
    d: VehicleData,
    field_ts: dict[str, float] | None = None,
    field_syn: dict[str, set[str]] | None = None,
    contested: dict[str, set[str]] | None = None,
    field_uuids: dict[str, set[str]] | None = None,
    field_ts_inherited: set[str] | None = None,
    field_ts_paired: set[str] | None = None,
) -> VehicleData:
    """Map a curated subset of EU Data Act fields onto ``VehicleData``.

    v2.12.0 ships the ~15 highest-value fields users care about (odometer,
    SoC, range, charging state, doors). The long tail of the 300+ field
    dictionary follows in later v2.12.x once live payloads confirm shapes.
    ``fields`` may carry both the bare name (``soc``) and dotted variants
    (``battery_state_report.soc``); we try both.
    """
    used: set[str] = set()
    syn = field_syn or {}
    # The leaf the LAST first()/first_freshest() call actually matched. A one-slot
    # box rather than a return value so the ~200 existing call sites stay
    # untouched; read it through ``first_src()`` (below), never directly, so the
    # read can never drift away from its call.
    _matched: list[str | None] = [None]
    # attr -> the source leaf its value came from, recorded AT THE ASSIGNMENT.
    # Only the distance attributes need it, for the miles post-process: whether a
    # value must be scaled is a property of the SOURCE leaf, not of the target
    # attribute (several of these attributes have both km-documented and
    # unit-variable sources). Recorded at the assignment and not inside first(),
    # because one first() call can feed different attributes depending on the
    # drivetrain, and because a fill-if-empty guard can skip an assignment whose
    # first() call already matched.
    dist_src: dict[str, str] = {}

    def _record(attr: str | None, chosen: str | None, names: tuple[str, ...]) -> None:
        """v4.7.11 (#465/#529/#1218 parity ADOPT) — stash the RESOLVED source
        leaf's genuine capture time (and any unsettled tie) under the TARGET
        VehicleData attribute, so an EU-DA sensor can expose per-value freshness.

        Called from first()/first_freshest() with the leaf ACTUALLY chosen, so the
        recorded ts always belongs to the value the mapper assigns — no duplicated
        candidate lists, no drift if the alias order changes. ``field_ts`` holds
        ONLY genuine per-point timestamps (the dataset floor is filtered out in
        _walk_fields), so a recorded entry always means the sensor's freshness is
        a real "point", never the floor that stampless fields inherit from
        ``_dataset_captured_ts`` — which is the newest CAR-CAPTURED stamp in
        the export, not a 15-minute age: #1688 had that field frozen five days
        behind every data point in the same file. Ambiguity reuses the same
        ``contested`` map the freshness resolver already built: a genuine, non-mode
        -resolvable tie on the chosen leaf (or one of the call's aliases) is noted
        so the reading's uncertainty is visible per entity. Opt-in per call site
        (``record_as``) — the mapper has 200+ assignments and only the sensor-
        facing ones need freshness; adding a site is a one-word kwarg."""
        if not attr:
            return
        if chosen is not None:
            # #465 — the leaf's NAME, before anything else: a capture time is
            # only useful once you know what it is the capture time OF, and a
            # leaf that carries no timestamp still needs to be nameable.
            d.field_source_leaf[attr] = chosen
            ts = (field_ts or {}).get(chosen)
            if attr in _OWN_STAMP_ONLY_TARGETS and (
                field_ts_inherited is None or chosen in field_ts_inherited
            ):
                ts = None  # borrowed from a neighbouring entry: not recorded
            if ts is not None:
                iso = _epoch_or_iso(str(ts))
                if iso:
                    d.field_captured_ts[attr] = iso
                    # #2096 — recorded as before; the display alone leaves out
                    # a stamp borrowed from a neighbouring list entry. False
                    # says that the stamp is the value's own, so that
                    # reconcile can compare two samples by time.
                    if attr in _DISPLAY_OWN_STAMP_TARGETS:
                        d.field_captured_inherited[attr] = (
                            chosen in (field_ts_inherited or ())
                        )
                    elif (
                        attr in _GUARD_OWN_STAMP_TARGETS
                        and chosen not in (field_ts_inherited or ())
                    ):
                        d.field_captured_inherited[attr] = False
        if attr in _OWN_STAMP_ONLY_TARGETS:
            return  # #2096: the stamp is all that is added for these targets
        for cand in [c for c in (chosen, *names) if c]:
            vals = (contested or {}).get(cand)
            if vals and len(vals) > 1:
                ordered = sorted(vals)
                d.ambiguous_fields[attr] = (
                    f"{len(ordered)} candidates disagree: {' vs '.join(ordered)}"
                )
                break

    def first(*names: str, record_as: str | None = None) -> str | None:
        _matched[0] = None
        for n in names:
            if n in fields:
                val = fields[n]
                # A sentinel ("no reading") value must never be assigned to a
                # mapped target.
                #
                # v2.25.0 — but it must still be CONSUMED. A field first() is
                # asked for is, by definition, a mapped field (only mapped names
                # are ever passed here), so a sentinel on it is "this mapped
                # field has no current value", NOT an undiscovered field. Leaving
                # it Scout-visible (the pre-2.25.0 behaviour) made every mapped
                # field re-report to the Scout on every poll for as long as the
                # car sent the sentinel — e.g. tyre pressure reading "1"=invalid
                # re-filed #958/#969/#970 endlessly. Same class as the v2.24.2
                # value_type reclaim. Consume it (and its walker synonyms) so it
                # stops re-surfacing; the sensor simply stays unavailable until a
                # real value arrives. UNmapped fields never reach first(), so
                # their sentinels still surface for discovery — the
                # no-suppression policy for genuinely-new fields is intact.
                if _is_sentinel(n, val):
                    used.add(n)
                    for other in syn.get(n, frozenset()):
                        if other in fields:
                            used.add(other)
                    continue
                used.add(n)
                # v2.15.4 synonym-collapse (no-suppression-safe): bare / dotted /
                # container-qualified spellings of the SAME field coexist in
                # ``fields`` because the walker emits BOTH the bare leaf AND the
                # full dotted path for a data-point node nested under a container.
                # Once we consume one spelling, mark every OTHER spelling of the
                # same datum used so it stops re-surfacing in raw_unmapped_fields.
                # "Other spellings" = (a) the remaining explicit ``*names`` of this
                # call, and (b) the matched name's EXPLICIT synonyms — the bare/
                # qualified twins recorded by _walk_fields for the one physical node
                # that emitted them. Because a synonym pair always originates from a
                # SINGLE node, two distinct nodes that merely share a leaf name
                # (e.g. battery_state_report.soc vs front_left_tyre.soc) are NEVER
                # synonyms and can never cross-collapse — even with equal values.
                # ascent/descent slope each carry their OWN container-qualified
                # synonym, so the shared bare ``physical_value`` is reclaimed by
                # whichever was matched first without conflating the two values.
                for other in names:
                    if other != n and other in fields:
                        used.add(other)
                for other in syn.get(n, frozenset()):
                    if other in fields:
                        used.add(other)
                _record(record_as, n, names)
                _matched[0] = n
                return val
        return None

    def first_src(*names: str, record_as: str | None = None) -> tuple[str | None, str | None]:
        """``first()``, plus WHICH leaf it matched.

        The miles post-process at the end of this function needs the source, not
        just the value: several distance attributes can be filled either from a
        leaf the catalogue documents in kilometres or from one whose unit varies
        per car, and only the latter may be scaled. Reading the match through
        this wrapper (rather than the one-slot box directly) keeps the read
        welded to its call — a later edit cannot slip another first() in
        between.
        """
        val = first(*names, record_as=record_as)
        return val, _matched[0]

    def first_idx(prefix: str, index: int, leaf: str) -> str | None:
        """Read one item of the 2026-12 array dialect.

        The continuous export switched several datasets from flat names
        (``open_state_front_left_door``) to ``dataset.[n].field``. Older exports
        and some cars use ``dataset.n.field``; try both and let ``first()``
        consume every present spelling so the Scout stays quiet.
        """
        return first(
            f"{prefix}.[{index}].{leaf}",
            f"{prefix}.{index}.{leaf}",
            f"{prefix}[{index}].{leaf}",
        )

    def _map_2026_12_array_dialect(data: VehicleData) -> None:
        """Fill existing fields from the 2026-12-15 array-shaped export.

        Observed live in the continuous export of 2026-12-15 (not in the V6.0
        data dictionary yet). This is a fill-if-empty fallback: the old flat
        dialect keeps winning where a car still sends it. Every new leaf is
        consumed through ``first_idx``/``first`` even when it has no target, so
        the Vehicle Data Scout stops filing them without inventing entities.
        """
        _slots = ("frontLeft", "frontRight", "rearLeft", "rearRight")
        _slot_by_position = {
            "FIRST_ROW_LEFT": "frontLeft",
            "FIRST_ROW_RIGHT": "frontRight",
            "SECOND_ROW_LEFT": "rearLeft",
            "SECOND_ROW_RIGHT": "rearRight",
        }

        def _as_bool(raw: Any) -> bool | None:
            text = str(raw).strip().lower()
            if text in ("true", "1", "open", "opened"):
                return True
            if text in ("false", "0", "closed"):
                return False
            return None

        def _slot(prefix: str, index: int) -> str:
            pos = first_idx(prefix, index, "position")
            return _slot_by_position.get(
                str(pos or "").strip().upper(), _slots[index]
            )

        # doors.[i] -> open/locked/safe/state/position. Index 0 carries no
        # position on the reference car, so the fixed order is the fallback.
        _locks: dict[str, bool] = {}
        _door_opened: dict[str, bool] = {}
        for index in range(4):
            slot = _slot("doors", index)
            opened = _as_bool(first_idx("doors", index, "open"))
            if opened is not None:
                _door_opened[slot] = opened
            locked = _as_bool(first_idx("doors", index, "locked"))
            if locked is not None:
                _locks[slot] = locked
            first_idx("doors", index, "safe")
            first_idx("doors", index, "state")
            # #1816: consume the per-slot present-flag of this already-mapped,
            # named container as metadata (no entity, no inferred state) so the
            # Scout stops re-filing it. Named-container only, exactly like the
            # flat _IS_SET_METADATA_CONTAINERS set — an unidentified container's
            # is_set still surfaces, per the no-suppression policy.
            first_idx("doors", index, "is_set")
        # #2554 — on some cars (MEB) the portal never sends ``open=false`` for a
        # shut door; a stale ``open=true`` then sticks on a locked, parked car.
        # Trust a ``true`` only when a sibling door reports an explicit ``false``,
        # proof that this car does send ``false`` here. Without that proof the
        # slot is left unknown rather than reported open. An explicit ``false`` is
        # always trusted. (The upstream HA_VAG-EU-Data-Act project reached the
        # same verdict: a bare ``open=true`` on these payloads is not trustworthy.)
        _door_false_seen = any(v is False for v in _door_opened.values())
        for slot, opened in _door_opened.items():
            if slot in data.doors_individual:
                continue
            if opened and not _door_false_seen:
                continue
            data.doors_individual[slot] = opened
        if data.doors_individual and data.doors_open is None:
            data.doors_open = any(data.doors_individual.values())
        if data.doors_locked is None and len(_locks) == 4:
            data.doors_locked = all(_locks.values())

        # windows.[i] -> open/position/state. True means CLOSED in the model.
        _window_opened: dict[str, bool] = {}
        for index in range(4):
            slot = _slot("windows", index)
            opened = _as_bool(first_idx("windows", index, "open"))
            if opened is not None:
                _window_opened[slot] = opened
            first_idx("windows", index, "state")
            first_idx("windows", index, "is_set")  # #1816: present-flag, as doors above
            # #1816: the open-percentage companion of this already-mapped window
            # slot (#2487 ships windows.[*].percent_open); metadata, no entity.
            first_idx("windows", index, "percent_open")
        # #2554 — same stuck-``true`` guard as the doors above: a window
        # ``open=true`` is trusted only when a sibling reports an explicit
        # ``open=false``. The model stores ``not opened`` (True == CLOSED).
        _window_false_seen = any(v is False for v in _window_opened.values())
        for slot, opened in _window_opened.items():
            if slot in data.windows_individual:
                continue
            if opened and not _window_false_seen:
                continue
            data.windows_individual[slot] = not opened
        if data.windows_individual and data.windows_open is None:
            data.windows_open = any(
                value is False for value in data.windows_individual.values()
            )

        # plug_states.[0] -> the charging plug shape used by the existing
        # plug_connected/plug_lock_state/plug_state fields.
        plug = first_idx("plug_states", 0, "plug_connection_state")
        if plug is not None:
            token = str(plug).strip().upper()
            if data.plug_connected is None:
                if "DISCONNECTED" in token:
                    data.plug_connected = False
                elif "CONNECTED" in token:
                    data.plug_connected = True
            if data.plug_state is None:
                data.plug_state = plug
        plug_lock = first_idx("plug_states", 0, "lock_state")
        if plug_lock is not None and data.plug_lock_state is None:
            data.plug_lock_state = plug_lock
        # #2435: array indices do not identify primary/secondary ports. Keep
        # these documented details as separate read-only observations, without
        # overwriting old flat values or duplicating connection/lock mapping.
        plug_candidates: dict[tuple[int, str], list[tuple[str, str]]] = {}
        for key, raw in fields.items():
            match = re.fullmatch(
                r"plug_states(?:\.\[(0|[1-9][0-9]{0,2})\]|"
                r"\[(0|[1-9][0-9]{0,2})\]|\.(0|[1-9][0-9]{0,2}))"
                r"\.(flap_lock_state|infrastructure_state|plug_position)", key
            )
            if match is not None:
                index = int(next(v for v in match.groups()[:3] if v is not None))
                plug_candidates.setdefault((index, match[4]), []).append((key, raw))
        details: dict[int, dict[str, int | str]] = {}
        enum_specs = {
            "flap_lock_state": ("FLAP_LOCK_STATE_", {"LOCKED", "UNLOCKED", "ERROR"}),
            "infrastructure_state": ("INFRASTRUCTURE_STATE_", {"UNAVAILABLE", "READY", "ACTIVE"}),
            "plug_position": ("PLUGPOSITION_", {
                "FRONTLEFT1", "FRONTLEFT2", "FRONTRIGHT1", "FRONTRIGHT2",
                "REARLEFT1", "REARLEFT2", "REARRIGHT1", "REARRIGHT2", "FRONT",
            }),
        }
        for (index, leaf), candidates in plug_candidates.items():
            # Different spellings of a slot may coexist; don't pick one
            # arbitrarily when readings disagree.
            if any(contested and len(contested.get(key, set())) > 1 for key, _ in candidates):
                continue
            values = {raw for _, raw in candidates}
            if len(values) != 1:
                continue
            raw = next(iter(values))
            prefix, allowed = enum_specs[leaf]
            if not isinstance(raw, str) or not raw.startswith(prefix):
                continue
            token = raw.removeprefix(prefix)
            if token not in allowed:
                continue
            details.setdefault(index, {"plug_index": index})[leaf] = token
            used.update(key for key, _ in candidates)
        data.eu_data_act_plug_details = [details[i] for i in sorted(details)]

        # #2636: consumption_values.[i] -> consumption per speed-threshold band.
        # Read-only diagnostic keyed on the reported speed_threshold_index (the
        # semantic index), NOT the array position. The unit of ``consumption`` is
        # not documented in any dictionary version, so nothing is derived -- the
        # raw float is surfaced as-is. consumption_value_type (PSD/REAL/...)
        # qualifies the whole set and is consumed + surfaced as context, not as
        # its own entity. Grounded in the 2026-12-15 array-dialect diagnostics.
        cv_raw: dict[int, dict[str, str]] = {}
        cv_keys: dict[int, set[str]] = {}
        for key, raw in fields.items():
            cv_match = re.fullmatch(
                r"consumption_values(?:\.\[(0|[1-9][0-9]{0,2})\]|"
                r"\[(0|[1-9][0-9]{0,2})\]|\.(0|[1-9][0-9]{0,2}))"
                r"\.(consumption|speed_threshold_index)", key
            )
            if cv_match is None:
                continue
            # A slot reported under disagreeing sources is not trusted.
            if contested and len(contested.get(key, set())) > 1:
                continue
            idx = int(next(v for v in cv_match.groups()[:3] if v is not None))
            cv_raw.setdefault(idx, {})[cv_match[4]] = raw
            cv_keys.setdefault(idx, set()).add(key)
        cv_entries: list[tuple[int, float, set[str]]] = []
        for idx, cv_leaves in cv_raw.items():
            threshold = _to_int(cv_leaves.get("speed_threshold_index"))
            consumption = _to_float(cv_leaves.get("consumption"))
            if threshold is None or threshold < 1 or consumption is None:
                continue
            cv_entries.append((threshold, consumption, cv_keys[idx]))
        # Two array slots claiming the SAME semantic index are ambiguous; drop
        # that index rather than pick one arbitrarily (same spirit as the plug
        # slot consistency gate above).
        seen = [t for t, _, _ in cv_entries]
        cv_final: dict[int, tuple[dict[str, float | int], set[str]]] = {}
        for threshold, consumption, keyset in cv_entries:
            if seen.count(threshold) != 1:
                continue
            cv_final[threshold] = (
                {"speed_threshold_index": threshold, "consumption": consumption},
                keyset,
            )
        if cv_final:
            data.eu_data_act_consumption_values = [
                cv_final[t][0] for t in sorted(cv_final)
            ]
            for t in cv_final:
                used.update(cv_final[t][1])
        # #2812: consumption_value_type qualifies the per-band consumption set,
        # but the 5.16.0 export also sends it standalone with no
        # consumption_values array at all. Consume and surface it on the same
        # context attribute either way (known metadata, feeds no entity of its
        # own) so the Scout stops re-filing it. The flat ``driving_mode`` leaf
        # shipped beside it is deliberately left in raw_unmapped_fields as a
        # genuine discovery under #1816 (the no-suppression policy, test_4712).
        value_type = first(
            "consumption_value_type",
            record_as="eu_data_act_consumption_value_type",
        )
        if value_type is not None:
            data.eu_data_act_consumption_value_type = str(value_type)

        # service_maintenances.[i] -> due_in_time.current_value / service_type.
        # The two items are filled unevenly; consume both fields on both.
        for index in range(2):
            due = first_idx(
                "service_maintenances", index, "due_in_time.current_value"
            )
            if due is not None and data.service_due_in_days is None:
                days = _to_int(due)
                if days is not None:
                    data.service_due_in_days = -days if days < 0 else days
                    if data.service_due_at is None:
                        data.service_due_at = data.service_due_in_days
            first_idx("service_maintenances", index, "service_type")
            # #1816: the unit companion of due_in_time (one of the eight per-car
            # unit points, see the miles-scaling note above); consume it as
            # metadata, exactly as the cruising_ranges.[*].unit companion below.
            first_idx("service_maintenances", index, "due_in_time.unit")
            # #1816: the restriction-reason companion of due_in_time
            # (RESTRICTION_REASON_NOT_CALCULATED when the car cannot yet compute
            # the interval) — metadata beside the already-mapped service item,
            # same treatment as .unit. Grounded in the 2026-12-15 diagnostics of
            # #2464, #2470 and #2484.
            first_idx("service_maintenances", index, "due_in_time.restriction_reason")

        # battery_state_report.cruising_ranges.[0] -> range fallback. Only a
        # KM reading; never overwrite an existing value from the old dialect.
        cruising = first_idx(
            "battery_state_report.cruising_ranges", 0, "range"
        )
        engine = first_idx(
            "battery_state_report.cruising_ranges", 0, "engine_type"
        )
        unit = first_idx("battery_state_report.cruising_ranges", 0, "unit")
        range_km = _to_int(cruising)
        if (
            range_km is not None
            and "KM" in str(unit or "").strip().upper()
        ):
            if (
                data.electric_range_km is None
                and "ELECTRIC" in str(engine or "").strip().upper()
            ):
                data.electric_range_km = range_km
            if data.range_km is None:
                data.range_km = range_km

        # #2435: keep complete, reported engine-range slots independent of
        # the legacy index-0 fallback and headline/primary/secondary ranges.
        # A slot index is not an engine priority. Accept only the observed KM
        # unit and the seven valid indexed engine tokens in the data dictionary
        # (docs/EU_DATA_ACT_DATA_DICTIONARY.md, cruising_ranges.engine_type).
        # The JSON catalogue types range as number; preserve fractional values
        # rather than rounding this observation into a legacy range sensor.
        range_slots: dict[int, dict[str, list[tuple[str, str]]]] = {}
        for key, raw in fields.items():
            match = re.fullmatch(
                r"battery_state_report\.cruising_ranges"
                r"(?:\.\[(0|[1-9][0-9]{0,2})\]|"
                r"\[(0|[1-9][0-9]{0,2})\]|\.(0|[1-9][0-9]{0,2}))"
                r"\.(range|engine_type|unit)", key
            )
            if match is not None:
                index = int(next(v for v in match.groups()[:3] if v is not None))
                range_slots.setdefault(index, {}).setdefault(match[4], []).append((key, raw))

        reported_ranges: list[dict[str, int | float | str]] = []
        engine_types = {
            "ENGINE_TYPE_TYPE_IS_ELECTRIC", "ENGINE_TYPE_TYPE_IS_GAS",
            "ENGINE_TYPE_TYPE_IS_PETROL", "ENGINE_TYPE_PETROL_DIESEL",
            "ENGINE_TYPE_PETROL_GASOLINE", "ENGINE_TYPE_GAS_CNG",
            "ENGINE_TYPE_GAS_LPG",
        }
        for index, leaves in sorted(range_slots.items()):
            if set(leaves) != {"range", "engine_type", "unit"}:
                continue
            candidates = [pair for pairs in leaves.values() for pair in pairs]
            if any(contested and len(contested.get(key, set())) > 1 for key, _ in candidates):
                continue
            if any(len({raw for _, raw in pairs}) != 1 for pairs in leaves.values()):
                continue
            raw_range = leaves["range"][0][1]
            engine_type = leaves["engine_type"][0][1]
            unit = leaves["unit"][0][1]
            distance = _to_float(raw_range)
            if (
                unit != "RANGE_UNIT_KM"
                or engine_type not in engine_types
                or distance is None
                or distance < 0
                or _is_sentinel(leaves["range"][0][0], raw_range)
            ):
                continue
            reported_ranges.append({
                "range_index": index,
                "range_km": distance,
                "engine_type": engine_type,
            })
            used.update(key for key, _ in candidates)
        data.eu_data_act_cruising_ranges = reported_ranges

        # aggregated_driver_notifications.[i] -> count only. The export carries
        # no subject/severity, so last_notification_subject stays unset.
        notifications = 0
        for index in range(50):
            notification_id = first_idx(
                "aggregated_driver_notifications", index, "notification_id"
            )
            timestamp = first_idx(
                "aggregated_driver_notifications", index, "timestamp"
            )
            history = first_idx(
                "aggregated_driver_notifications",
                index,
                "is_history_notification",
            )
            # #1816: consume the two present-flag companions of each notification
            # (the export carries no subject/severity, so they feed no entity) so
            # the Scout stops re-filing them on every poll.
            # #2807: do this at EVERY index, not only up to the first gap. The
            # continuous export is sparse — a car carried a full notification at
            # [0] and companion-only entries at [3] and [6] (no id/timestamp) —
            # and the old `break` on the first id/timestamp/history-less index
            # left those higher companions unconsumed, so the Scout re-filed them
            # on 5.16.0. An index that carries a real notification still counts.
            first_idx(
                "aggregated_driver_notifications", index, "is_active_notification"
            )
            first_idx(
                "aggregated_driver_notifications", index, "is_filtered_notification"
            )
            if (
                notification_id is not None
                or timestamp is not None
                or history is not None
            ):
                notifications += 1
        if notifications and data.notifications_count is None:
            data.notifications_count = notifications

        # Read-only datasets with no target yet: consume them so the Scout stays
        # quiet. They remain visible in the raw diagnostics.
        for index in range(10):
            first_idx(
                "setup_speed_thresholds", index, "speed_threshold_index"
            )
            first_idx(
                "setup_speed_thresholds",
                index,
                "speed_threshold.physical_value",
            )
            first_idx(
                "setup_speed_thresholds", index, "speed_threshold.value_type"
            )
        for index in range(4):
            first_idx("setup_speed_limits", index, "driving_mode_type")
            first_idx("setup_speed_limits", index, "speed_limit.physical_value")
            first_idx("setup_speed_limits", index, "speed_limit.value_type")
        for index in range(10):
            first_idx("timers", index, "timer_id")
            first_idx("timers", index, "activation_state")

        # #2636: raw per-ECU CAN signals the array dialect mirrors under their
        # internal mnemonics (``<signal>_XIX_<module>_XIX_<platform>``). Each
        # duplicates a value an existing sensor already shows -- odometer_km,
        # current_speed_kmh, cabin_temp, and the clamp/terminal cluster (#2613)
        # -- so consume them as metadata to stop the Scout re-filing them; they
        # stay in the raw diagnostics download. Anchored on each mnemonic prefix,
        # NOT a broad ``_XIX_`` match, so an unrelated new signal still surfaces
        # for discovery. The odometer one is DELIBERATELY not fed into
        # odometer_km: a misparsed high value would ratchet a TOTAL_INCREASING
        # sensor irreversibly, and odometer_km already has a stable
        # UUID-grounded source (confirmed with two independent model families).
        _xix_redundant = (
            "KBI_Kilometerstand_XIX_",  # odometer -> odometer_km
            "ESP_v_Signal_XIX_",        # road speed -> current_speed_kmh
            "KL_Innen_Temp_XIX_",       # cabin temperature -> cabin_temp
            "ZAS_Kl_15_XIX_",           # terminal 15 -> clamp cluster (#2613)
        )
        for key in list(fields):
            if key not in used and any(key.startswith(p) for p in _xix_redundant):
                used.add(key)

        # Top-level aggregate ``open`` is left untouched on purpose: its
        # semantics are not confirmed (it was true while doors_open and
        # windows_open were both false), and the existing Scout policy keeps an
        # ambiguous bare ``open`` visible rather than suppressing it.

    def first_freshest(
        *names: str,
        record_as: str | None = None,
        accept: Callable[[str, str], bool] | None = None,
    ) -> str | None:
        """Like ``first()``, but when the SAME datum is reported under multiple
        DIFFERENT-source aliases that disagree, pick the FRESHEST by capture
        time instead of the first in list order (#465, Arno-MA-73: portal SoC
        oscillating 57<->81 because a stale alias out-ranked a newer one).

        The common case is unchanged: bare/dotted spellings of ONE node share a
        timestamp, so the tie-break falls back to the canonical list order and
        the selected value is identical to ``first()``. Only when two genuinely
        different-timestamped sources conflict does freshness decide. A candidate
        WITH a timestamp always beats one without. Same sentinel-skip + used /
        synonym bookkeeping as ``first()`` (every present alias is consumed).
        ``accept`` excludes unusable candidates before ranking without re-exposing
        their already-mapped fields to the Scout.
        """
        # (ts, -idx, name, value): newest ts wins; ties keep the FIRST-listed name.
        cands: list[tuple[float, int, str, str]] = []
        excluded: set[str] = set()
        for idx, n in enumerate(names):
            if n not in fields:
                continue
            val = fields[n]
            if _is_sentinel(n, val):
                used.add(n)
                for other in syn.get(n, frozenset()):
                    if other in fields:
                        used.add(other)
                continue
            used.add(n)
            for other in syn.get(n, frozenset()):
                if other in fields:
                    used.add(other)
            if accept is not None and not accept(n, val):
                excluded.add(n)
                continue
            ts = (field_ts or {}).get(n)
            cands.append((ts if ts is not None else float("-inf"), -idx, n, val))
        if not cands:
            return None
        cands.sort(reverse=True)
        best = cands[0]
        # #465 diagnostic trace: when candidates DISAGREE, log each name/value/ts
        # and the selected one so a reporter can confirm the resolution. Field
        # names + SoC integers + capture times carry no PII.
        if len({c[3] for c in cands}) > 1:
            _LOGGER.debug(
                "EU Data Act freshness-resolved field: candidates=%s selected=%s=%s",
                [(c[2], c[3], None if c[0] == float("-inf") else c[0]) for c in cands],
                best[2], best[3],
            )
        _record(record_as, best[2], tuple(n for n in names if n not in excluded))
        _matched[0] = best[2]
        return best[3]

    def freshest_by_value(*names: str) -> str | None:
        """Pick the capture-timestamp field whose VALUE is the newest, not the
        first in list order (#1218, Lagaff86). These fields ARE timestamps, so a
        packet that mixes subreports from different capture times — a fresh
        ``car_captured_time`` next to a much older ``car_captured_utc_timestamp``
        — must anchor freshness on the newest instant present, or a stale sibling
        latches ``last_seen_at`` and the car is falsely reported hours/days old
        (``first()`` took ``utc_timestamp`` first and latched it). Mirrors
        ``_dataset_captured_ts`` (max of capture values) but scoped to these named
        fields, with the same sentinel-skip + consume bookkeeping as ``first()``
        so every present alias is still reclaimed from the Scout. A value that
        does not parse cannot rank, but is kept as a last-resort fallback so this
        never returns None where ``first()`` would have found something. NOTE:
        instants are compared as parsed; a naive-local vs UTC spelling can skew by
        a few hours, immaterial next to the multi-hour/-day gap this guards."""
        first_present: str | None = None
        best_val: str | None = None
        best_ts = float("-inf")
        for n in names:
            if n not in fields:
                continue
            val = fields[n]
            if _is_sentinel(n, val):
                used.add(n)
                for other in syn.get(n, frozenset()):
                    if other in fields:
                        used.add(other)
                continue
            used.add(n)
            for other in syn.get(n, frozenset()):
                if other in fields:
                    used.add(other)
            if first_present is None:
                first_present = val
            ts = _parse_ts(val)
            if ts is not None and ts > best_ts:
                best_ts = ts
                best_val = val
        return best_val if best_val is not None else first_present

    # Scout #1797/#1803/#1795 — the validity companions. Read them FIRST, so
    # every gated read below can consult the result. The sibling leaves are
    # still consumed at their own call sites whatever the state says: a
    # withheld value must not hand its leaf back to the Scout as undiscovered.
    #
    # Every sample observed so far reads VALID, so the withholding branch is a
    # safeguard rather than a behaviour change — it only ever drops a reading
    # the portal itself flagged as not valid. Mirrors the ``battery_level_HV``
    # pair that #1088 resolves the same way, a few lines below.
    _distrusted: set[str] = set()
    for _container in _STATE_COMPANION_CONTAINERS:
        _state_raw = first(f"{_container}.state")
        if _state_raw is None:
            continue
        _state_txt = str(_state_raw).strip()
        # Recorded so the datum stays visible in to_dict()/diagnostics even
        # though it gets no entity (same treatment as speed_ratio_calibration).
        d.validity_companions[_container] = _state_txt
        if _state_txt.upper() != "VALID":
            _distrusted.add(_container)
            _LOGGER.debug(
                "EU Data Act: %s.state reads %s, withholding that container's "
                "own reading for this poll",
                _container, _state_txt,
            )

    # #1088 (ggfbrkt6mc-max, ID.Buzz) — some cars ship battery_state_report.soc
    # TWICE, and VW stamps the STALE value with the NEWER capture time, so the
    # freshness resolver below picks the wrong one AND contested_fields never
    # flags it (the two timestamps genuinely differ, so it is not a tie). The
    # battery_level_HV pair is single-occurrence and VW marks it VALID/INVALID:
    # when VALID it is the authoritative HV SoC (verified on the reporter's export
    # — value 36 VALID vs the contested leaf's stale 18). Prefer it. Inert for the
    # vast majority of cars that don't ship the HV pair or mark it non-VALID
    # (falls through to the existing freshness resolution unchanged).
    _hv_names = (
        "battery_level_HV.value",
        "battery_level_HV.battery_level_HV.value",
        "ac1108b1-b8cc-3db9-a663-03d387e42223",
    )
    _hv_state = first("battery_level_HV.state", "battery_level_HV.battery_level_HV.state")
    _hv_raw = first(*_hv_names)
    _hv_val = _to_int(_hv_raw)
    _hv_val_src = _matched[0]  # #2096: the time and leaf go with this entry
    _hv_soc = (
        _hv_val
        if (isinstance(_hv_state, str) and _hv_state.strip().upper() == "VALID"
            and _hv_val is not None and 0 <= _hv_val <= 100)
        else None
    )

    # v4.7.8 (#1195/#1380) — the charge-report SoC leaf the walker splits off
    # (the SoC at the last charge start/stop report, NOT live). Surfaced as its
    # own reading so the Scout stops re-reporting it as "undiscovered" on every
    # poll (11 auto-issues in one day) — Scout policy: map, never suppress.
    d.battery_soc_charge_report = _to_int(first("battery_state_report.soc_at_charge_start"))

    # #465 — SoC is the one field observed to ship under disagreeing aliases
    # (a stale 57 vs the fresh 81); resolve it by capture time, not list order.
    _soc_names = ("battery_state_report.soc", "soc", "stateOfChargeInPercent",
                        "state_of_charge",
                        # self-audit (Enyaq / MEB-Entry, e-up): these cars ship the
                        # traction SoC under a bespoke leaf "currentSoc" whose
                        # per-point UUID (0a18a053…) is in _MAPPED_UUIDS but is
                        # never aliased into the flat dict because the leaf is not
                        # generic (see the alias gate above). Matching the leaf by
                        # name recovers their SoC; inert for cars that don't send it.
                        "currentSoc", "current_soc", "currentsoc",
                        # b13 (#504) — legacy Car-Net charger dialect: the HV
                        # battery level IS the traction SoC. Kept LAST so the
                        # canonical sources win when a car reports both, and
                        # only the charger-dialect cars (which carry nothing
                        # else) fall back to it.
                        "battery_level_HV.value",
                        "battery_level_HV.battery_level_HV.value",
                        # v2.15.3 (#517) — charger-dialect alias: dict defines
                        # hv_soc as "state of charge for the high voltage
                        # battery" (identical semantic to battery_level_HV).
                        # LAST fallback only — never out-competes the canonical
                        # soc/battery_state_report.soc keys; just widens
                        # coverage for cars that report nothing else.
                        "hv_soc",
                        # #1164 (morpheusbdf) — the charging-status message
                        # carries its own HV SoC (dict: "Indicates the current
                        # charging status for the battery", type number, unit %;
                        # UUID 081f3121-0f89-3553-b7a2-f79bd5537479). Kept LAST-
                        # resort like the other charger-dialect aliases so the
                        # canonical soc / hv_soc keys always win when a car reports
                        # both — that also makes it safe if a car ever ships it as
                        # a setpoint rather than the live pack SoC (it can never
                        # out-compete a real reading, only widen coverage).
                        "battery_charging_status_soc",
                        # v2.18.0 (#702) — Touareg-era legacy Car-Net export.
                        # These cars ship a flat {dataFieldName, value} dataset
                        # whose names are fully qualified (RBC.*/RTS.*/RDT.*),
                        # with no bare-leaf twin, so none of the keys above ever
                        # match and the car reads as "no data at all". LAST, for
                        # the same reason as the charger-dialect aliases.
                        "RBC.vehicleStates.[0].soc",
                        # v2.29.x — UUID last-resort (openWB vweuda catalog).
                        # Only reached when NO named SoC source matched, i.e. a
                        # portal-only car that ships SoC as a generic point keyed
                        # solely by content-UUID. Aliased via _MAPPED_UUIDS above.
                        "ae0294b4-1286-3e98-a818-1485b8d88430",
                        "ac1108b1-b8cc-3db9-a663-03d387e42223",
                        "0a18a053-b4b0-3db1-be44-a6c5dba629b1",
                        "f89ed652-d104-3fa6-b7e2-ab7543309e7b",
                        "506cb83e-f99f-3af3-bbeb-0429b69a78d9")
    # Filter before ranking: a newer invalid value must not mask an older usable
    # one. With an explicitly invalid state, exclude the same physical HV
    # point through all of its aliases, but keep an independent legacy hv_soc
    # point and preserve the existing fallback when no validity flag was sent.
    _excluded_hv: set[str] = set()
    if _hv_state is not None and str(_hv_state).strip().upper() != "VALID":
        _excluded_hv.update(_hv_names)
        for _hn in _hv_names:
            _excluded_hv.update(syn.get(_hn, ()))

    def _soc_candidate(name: str, value: str) -> bool:
        pct = _to_int(value)
        return name not in _excluded_hv and pct is not None and 0 <= pct <= 100

    # Always consume every known alias so it cannot resurface in the Scout,
    # even if the VALID-gated HV pair below supersedes the selected candidate.
    _leaf_soc = _to_int(first_freshest(
        *_soc_names, record_as="battery_soc", accept=_soc_candidate,
    ))
    soc = _hv_soc if _hv_soc is not None else _leaf_soc
    _soc_from_hv = _hv_soc is not None
    if _hv_soc is not None:
        # #2096 — the VALID HV pair and the leaf are two samples of one series,
        # taken at different times. When both carry a time of their OWN (paired
        # by key, not borrowed from a neighbour), the newer sample wins, with its
        # value and its time together. Otherwise prefer HV (#1088), unless its
        # time is unknown and the canonical paired leaf corroborates its value.
        def _own_ts(name: str | None) -> float | None:
            if name is None or name in (field_ts_inherited or ()):
                return None
            return (field_ts or {}).get(name)

        _hv_ts = (
            _own_ts(_hv_val_src)
            if _hv_val_src in (field_ts_paired or ()) else None
        )
        # The leaf's time counts only when it came from its key pair (72e1ae0b).
        # The pair is looked up by its own name: first_freshest can pick another
        # SoC name with a newer borrowed time, and that one has no pair.
        _pair_src: str | None = None
        _pair_val: int | None = None
        _leaf_ts: float | None = None
        _pair_tied = False
        for _pn in _soc_names:
            if _pn in _hv_names or _pn not in (field_ts_paired or ()) or _pn not in fields:
                continue
            _pv = None if _is_sentinel(_pn, fields[_pn]) else _to_int(fields[_pn])
            _pt = _own_ts(_pn)
            # #2096 — a car clock that jumped ahead is no newer sample
            if _pt is not None and _pt > time.time() + SOC_TS_FUTURE_MARGIN_S:
                _pt = None
            if _pv is not None and 0 <= _pv <= 100 and _pt is not None:
                if _leaf_ts is None or _pt > _leaf_ts:
                    _pair_src, _pair_val, _leaf_ts = _pn, _pv, _pt
                    _pair_tied = False
                elif _pt == _leaf_ts and _pv != _pair_val:
                    _pair_tied = True
        # On exact agreement a timed leaf can stand on its own; do not assign
        # its timestamp to HV or infer agreement from matching truncated ints.
        _corroborates_untimed_hv = (
            _own_ts(_hv_val_src) is None
            and _pair_src is not None
            and _pair_src in ("battery_state_report.soc", _LEAF_SOC_KEY)
            and _pair_src not in (contested or {})
            and _to_float(fields.get(_pair_src)) == _to_float(_hv_raw)
        )
        if (
            not _pair_tied and _pair_val is not None
            and _leaf_ts is not None
            and (_corroborates_untimed_hv or (_hv_ts is not None and _leaf_ts > _hv_ts))
        ):
            soc = _pair_val
            # the recorded time, leaf and ambiguity go with the paired value;
            # a contest of the other SoC names is not about it
            d.field_captured_ts.pop("battery_soc", None)
            d.field_source_leaf.pop("battery_soc", None)
            d.field_captured_inherited.pop("battery_soc", None)
            d.ambiguous_fields.pop("battery_soc", None)
            _record("battery_soc", _pair_src, ())
        else:
            d.field_captured_ts.pop("battery_soc", None)
            d.field_source_leaf.pop("battery_soc", None)
            d.field_captured_inherited.pop("battery_soc", None)
            d.ambiguous_fields.pop("battery_soc", None)  # the leaves' contest
            _record("battery_soc", _hv_val_src, ())
    if soc is not None:
        d.battery_soc = soc
        d.has_battery = True
        # #1195 — record whether this SoC came from the reliable VALID HV pair or
        # only the battery_state_report.soc leaf, so reconcile can hold the
        # recorded value when a partial poll drops the HV pair and leaves only the
        # frozen leaf (soulriding's CUPRA Born datasets 11/13/14; #465 Arno-MA-73).
        # #2096 — True also when a newer paired leaf gave the value: the flag
        # says that the VALID pair was in the export, not where the value came
        # from (that is in ``field_source_leaf``).
        d.battery_soc_from_hv = _soc_from_hv
        # #2096 — reconcile compares two SoC samples by time only when the time
        # came from a key pair; any other own stamp is no evidence there, and
        # neither is a time ahead of the clock when it is recorded.
        _soc_src = d.field_source_leaf.get("battery_soc")
        _soc_pt = (field_ts or {}).get(_soc_src) if _soc_src else None
        if (
            "battery_soc" in d.field_captured_ts
            and _soc_src in (field_ts_paired or ())
            and _soc_pt is not None
            and _soc_pt <= time.time() + SOC_TS_FUTURE_MARGIN_S
        ):
            d.battery_soc_ts_paired = True

    # #1403 (@placidcasual98, Audi A6 e-tron Avant, PPE) — the one-time export
    # spells the traction SoC differently from the 15-minute feed, and every
    # alias above is a FEED spelling. Of the 17 names in the chain exactly one
    # ("soc") is catalogued under Historical Export, so his downloaded file
    # carried a charge level of 31 under a name no lookup asked for and the car
    # read as having no battery at all. Measured on his exact field set: every
    # attribute None and has_battery False, with all of it in
    # raw_unmapped_fields. Same bug class as the #702 Touareg dialect and the
    # #1780 body dialect: we never asked for the export's spelling.
    #
    # Deliberately a separate ``if ... is None`` + ``first()`` step and NOT more
    # names on the chain above. Position in ``first_freshest`` is only a
    # TIE-BREAK: its sort key is the capture timestamp, and a candidate with a
    # timestamp always beats one without (see its own docstring), so "kept
    # LAST" would not have stopped these from out-ranking a live reading on a
    # car that reports both. ``first()`` is genuinely first-present-wins, and
    # the guard means this can only ever fill a gap.
    #   batteryStatus.currentSOC_pct  92a91c75, %, integer (0-100),
    #       "The current SOC of HV- Battery between 0 and 100% SOC"
    #   currentSOCInPct               2daa693b, Percent, unsignedInt,
    #       "State of charge of the HV- battery"
    #   Stateofcharge                 399733fa, %, int,
    #       "State of charge for vehicles with an electric battery in percentage"
    # LvsocValue (fa91cac5) is the LOW voltage starter battery and is pointedly
    # NOT here: one letter apart, and conflating the two would report the 12 V
    # battery as the traction pack. Nor is any ChargingEvent.[N].* session
    # value: the index is not a time order, this reporter has eleven sessions,
    # and a session's charge level is not the car's current one.
    if d.battery_soc is None:
        _xpt_soc = _to_int(first("batteryStatus.currentSOC_pct",
                                 "currentSOCInPct", "Stateofcharge"))
        if _xpt_soc is not None and 0 <= _xpt_soc <= 100:
            d.battery_soc = _xpt_soc
            d.has_battery = True

    _odo_val, _odo_src = first_src("mileage.value", "mileage", "odometer", "totalMileage",
                        # v2.29.x — UUID last-resort (openWB vweuda catalog).
                        "41c0805c-43e5-313e-9dfb-356cb8d20f7c",
                        "30cc36fd-71ca-3c09-9296-e94ebd47bd2b",
                        record_as="odometer_km")
    odo = _to_int(_odo_val)
    if odo is not None:
        # v3.0.2 (#1122) — _GLOBAL_SENTINELS drops the RAW uint32 sentinel here,
        # but not its 0.1-km-scaled form (429_496_729); the shared guard does.
        d.odometer_km = drop_odometer_sentinel(odo)
        if d.odometer_km is not None:
            dist_src["odometer_km"] = _odo_src or ""

    # #1378/#923 — MEB portal cars (Skoda Elroq …) ship the vehicle position in
    # the CONTINUOUS feed under ``persLocation`` ("[lat, lon]") — the sample #923
    # had been waiting for. Parse it defensively (validated pair, in-range, not
    # 0/0; a charging/destination coord or a placeholder can't pass) and map the
    # companion ``heading``. Cars that don't ship persLocation are unaffected —
    # their position keeps coming from the brand-native parkingposition path.
    _pers_raw = first("persLocation")
    _pers_lat, _pers_lon = _parse_pers_location(_pers_raw)
    if _pers_raw is not None and (_pers_lat is None or _pers_lon is None):
        # v4.7.13 (#923, ftothem) — the leaf is consumed by ``first()`` whether we
        # could read it or not, so a rejected pin used to vanish from both the
        # Scout and field_sources: a reporter's diagnostics could not tell "VW never
        # sent a position" apart from "it arrived in a shape we refused". Say so
        # once per parse — shape only, never the coordinates themselves.
        d.position_rejected_shape = type(_pers_raw).__name__
        _LOGGER.debug(
            "EU Data Act: persLocation present but not a usable coordinate pair "
            "(type=%s, len=%s) — position left to the other channels",
            type(_pers_raw).__name__,
            len(_pers_raw) if isinstance(_pers_raw, (str, list, tuple)) else "?",
        )
    if _pers_lat is not None and _pers_lon is not None:
        d.latitude = _pers_lat
        d.longitude = _pers_lon
        # Pair the coordinates with THEIR OWN capture time, exactly like the
        # brand-native / vw.de position writers. Without it a multi-channel merge
        # (e.g. a prefer-vw.de or prefer-eu-data car, #1376) would gap-fill
        # position_captured_at from a DIFFERENT channel's fix and misjudge the
        # persLocation pin's staleness.
        if field_ts and "persLocation" in field_ts:
            _pos_iso = _epoch_or_iso(str(field_ts["persLocation"]))
            if _pos_iso:
                d.position_captured_at = _pos_iso
    _heading = _to_int(first("heading"))
    if _heading is not None and 0 <= _heading <= 360:
        d.heading = _heading % 360

    # #1378 (Škoda Elroq) — short-term (recent) average electric consumption. The
    # portal ships it WITH a unit ("15.8 kWh/100km"), so take the leading number.
    # Only trust it as an ELECTRIC figure when the unit says so (kWh/Wh); a PHEV
    # that ships this leaf as a fuel value (l/100km) must not be mislabelled into
    # the electric sensor. Distinct from the per-trip average; feeds its own sensor.
    _stc_raw = str(first("shortTermAverageConsumption") or "")
    _stc_parts = _stc_raw.split()
    _stc = _to_float(_stc_parts[0]) if _stc_parts else None
    _stc_unit = _stc_parts[1].lower() if len(_stc_parts) > 1 else ""
    if _stc is not None and _stc >= 0:
        if "wh" in _stc_unit:
            d.short_term_avg_electric_consumption_kwh_100km = _stc
        elif _stc_unit.startswith("l"):
            # v4.7.8 — the data dictionary names this leaf "short term FUEL
            # consumption", so l/100km is its DOCUMENTED shape, not an edge case.
            # v4.7.6 consumed it here and then dropped it (a Scout no-suppression
            # violation on every ICE/PHEV car); it gets its own fuel sensor.
            d.short_term_avg_fuel_consumption_l_100km = _stc

    # #1375 (Audi S6 TDI) — SCR/AdBlue engine-start counter (diagnostic).
    # v4.7.8 — per the dictionary "<=13 number of restarts, ==14 driveability,
    # ==15 no_driveability": 14/15 are STATUS codes, not a count. Recording
    # them as a TOTAL_INCREASING value made HA's statistics see a meter reset
    # when the real count came back; only the count range is a count.
    _scr = _to_int(first("scr_number_of_engine_starts"))
    if _scr is not None and 0 <= _scr <= 13:
        d.engine_starts_count = _scr

    # #1378 — ``tripId`` is a per-trip UUID (identifier only, no sensor value).
    # Consume it so the Scout stops re-reporting it as an "undiscovered field"
    # every poll; it is metadata, not a suppressed reading.
    first("tripId")

    # v4.7.8 (#1396, CUPRA Raval) — anti-theft alarm reason (``dwa`` = Diebstahl-
    # warnanlage), e.g. "ALARM_REASON_DRIVERSDOOROPEN". Kept verbatim: the enum
    # set is not documented, so no value is rewritten or dropped.
    _dwa = first("dwa_alarm_reason")
    if _dwa is not None and str(_dwa).strip():
        d.alarm_reason = str(_dwa).strip()

    # v4.7.8 (#1396, CUPRA Raval) — a bare ``data`` leaf carrying a base64 DER
    # packet. Decoded it holds two GeneralizedTime stamps ten minutes apart plus
    # small counters — an export ENVELOPE (poll window), not a vehicle reading;
    # the same class as the v2.18.1 envelope carve-out (tripId precedent).
    # Consumed so the Scout stops re-reporting it every poll; nothing here is a
    # value a sensor could show. Revisit if a decoded shape ever carries data.
    first("data")

    # #465 (zdravac) — vehicleIsStandingStill (dict UUID 0010398f-5fda-39af-9e7a-
    # 25db8c2e623a, cluster "Parking Data", boolean "current motion state").
    # Cataloged in the dictionary but never wired; surfaces via the existing
    # is_driving sensor, inverted (standing still ⇒ not driving). Not every VIN
    # sends it (a data-availability gap on VW's side, not a parsing one — zdravac's
    # own car omits it), so it's fail-soft: only set when actually present, and
    # only when a brand parser hasn't already resolved is_driving.
    _still = first("vehicleIsStandingStill",
                   "0010398f-5fda-39af-9e7a-25db8c2e623a")
    if _still is not None and d.is_driving is None:
        _sv = str(_still).strip().lower()
        if _sv in ("false", "0", "no"):
            d.is_driving = True
        elif _sv in ("true", "1", "yes"):
            d.is_driving = False

    # ── b14 (#555 Passat GTE 1.4 eHybrid / #565 Tiguan eHybrid) ─────────────
    # PHEV electric/combustion range disambiguation.
    #
    # The portal ships TWO standalone range fields, primary + secondary, with no
    # companion engine_type on those flat fields themselves. The old code blindly
    # mapped cruising_range_primary_engine -> electric_range_km. That assumption
    # ("primary == electric") holds for BEVs (ID.x: a single electric engine) but
    # is INVERTED on MQB PHEVs (Passat/Tiguan GTE), where the PRIMARY engine is
    # the COMBUSTION engine and the SECONDARY engine is electric — so the VW app
    # shows electric 20 km / combustion 380 km while we showed them swapped.
    #
    # Grounded signal (eu_data_dictionary): the engine_type enum tokens are
    # ENGINE_TYPE_TYPE_IS_ELECTRIC vs ENGINE_TYPE_PETROL_GASOLINE /
    # _PETROL_DIESEL / _GAS_CNG / _GAS_LPG / _TYPE_IS_GAS / _TYPE_IS_PETROL. A
    # top-level engine_type, when present, names the PRIMARY engine's fuel type;
    # an explicit combustion token there proves a combustion-primary PHEV.
    #
    # We pick the orientation from the SAFEST grounded rule, in order:
    #   1. explicit top-level engine_type names the primary engine's fuel:
    #        electric token  -> primary is electric  (BEV / electric-primary)
    #        combustion token -> primary is combustion (PHEV)
    #   2. no usable engine_type, but BOTH a secondary range AND a fuel reading
    #      exist -> it's a PHEV with a combustion primary (a pure BEV has no fuel
    #      and no secondary range), so primary == combustion.
    #   3. otherwise default to the historical primary == electric (BEV-safe:
    #      pure electrics with only one range keep electric_range_km exactly as
    #      before).
    et_raw = first("engine_type", "battery_state_report.cruising_ranges.0.engine_type")
    et = (et_raw or "").upper()
    _pri_raw_val, _pri_src = first_src(
        "cruising_range_primary_engine", "primaryEngineRange",
        # #1220 (CUPRA Raval, new platform) — the primary range ships under the
        # OFFICIAL EU-DA dict leaf ``estimatedcruisingrangeprimary(.value)``, which
        # the chain never consumed, so the range silently dropped and only
        # ``.is_set`` poked through to the Scout. A named source AFTER the
        # canonical spellings, so cars that ship both keep their existing value.
        "estimatedcruisingrangeprimary.value", "estimatedcruisingrangeprimary",
        # v2.17.4 — MEB/ID.x ships the primary range as a UUID-only "value" point.
        # The engine-type logic below still routes it correctly (electric on a
        # BEV, combustion on a PHEV), so wiring it here needs no orientation care.
        # 153e8c40 is the catalogue's "cruising_range_combined" (v2.0.0, cluster
        # "All Data, Breakdown"), NOT a primary-range UUID — openWB mislabels it
        # "primary". 0ca40e18 ("Value of the primary range") is the genuine primary
        # UUID and is tried FIRST: when a car ships both, the real primary range
        # must win, otherwise the combined figure fills the slot and the #1970
        # guards below then clear it as a phantom, losing the real primary. The
        # combined UUID stays as the final fallback on purpose: on a BEV combined ==
        # the electric range, so it fills the (electric) primary slot (pinned by the
        # test_1970 BEV cases); on a PHEV it is a combined phantom cleared by G2/G3.
        # Both come after the named leaves.
        "0ca40e18-0564-3eda-bcc0-7aee9ef44f04",
        "153e8c40-4c6c-3c17-a11b-0ecc35d55b81",
    )
    primary_raw = _to_int(_pri_raw_val)
    # Scout #1803/#1795 — the companion governs the value only when it actually
    # CAME from that container. A canonical spelling such as
    # ``cruising_range_primary_engine`` is a different data point with its own
    # validity, so it must survive an invalid container. The leaf stays consumed
    # either way; only the belief is withdrawn.
    if "estimatedcruisingrangeprimary" in _distrusted and (
        _pri_src or ""
    ).startswith("estimatedcruisingrangeprimary"):
        primary_raw = None
    _sec_raw_val, _sec_src = first_src(
        "cruising_range_secondary_engine",
        # #1220 — official secondary-range dict leaf (PHEV combustion range).
        "estimatedcruisingrangesecondary.value", "estimatedcruisingrangesecondary",
    )
    secondary_raw = _to_int(_sec_raw_val)
    has_fuel = (
        first("fuel_level_current_level", "tank_current_level",
              "fuelLevel_pct", "fuel_level", "fuelLevel") is not None
    )
    _ELECTRIC_TOKENS = ("ELECTRIC",)
    _COMBUSTION_TOKENS = ("PETROL", "GASOLINE", "DIESEL", "_GAS", "CNG", "LPG")
    if any(t in et for t in _ELECTRIC_TOKENS):
        primary_is_combustion = False
    elif any(t in et for t in _COMBUSTION_TOKENS):
        primary_is_combustion = True
    else:
        # No usable engine_type: a secondary range + a fuel reading => PHEV with
        # a combustion primary engine. (A pure BEV reports neither.)
        primary_is_combustion = secondary_raw is not None and has_fuel

    if primary_is_combustion:
        # PHEV, combustion-primary: primary range is combustion, secondary is
        # electric (this is the #555/#565 swap fix).
        if primary_raw is not None and d.combustion_range_km is None:
            d.combustion_range_km = primary_raw
            dist_src["combustion_range_km"] = _pri_src or ""
        if secondary_raw is not None and d.electric_range_km is None:
            d.electric_range_km = secondary_raw
            dist_src["electric_range_km"] = _sec_src or ""
    else:
        # BEV / electric-primary (UNCHANGED behaviour): primary range is the
        # electric range, secondary (if any) stays on its own sensor below.
        if primary_raw is not None and d.electric_range_km is None:
            d.electric_range_km = primary_raw
            dist_src["electric_range_km"] = _pri_src or ""

    # range_km — the headline "range" sensor. Keep the legacy ordering (the bare
    # ``range``/total spellings first, then the primary engine range) untouched
    # so the existing range_km behaviour is preserved for every car.
    _rng_val, _rng_src = first_src(
        "range", "cruising_range_primary_engine",
        "totalRange_km", "primaryEngineRange",
        # #1220 (CUPRA Raval) — official primary-range dict leaf.
        "estimatedcruisingrangeprimary.value",
        "estimatedcruisingrangeprimary",
        "153e8c40-4c6c-3c17-a11b-0ecc35d55b81",
        "0ca40e18-0564-3eda-bcc0-7aee9ef44f04",
        record_as="range_km")
    rng = _to_int(_rng_val)
    # Same container, second destination: the headline range_km reads the leaf
    # through its own chain, so gating only the primary-engine read above would
    # publish the withheld value here instead.
    if "estimatedcruisingrangeprimary" in _distrusted and (
        _rng_src or ""
    ).startswith("estimatedcruisingrangeprimary"):
        rng = None
    # #1403 grounding — the one-time export states its own engine type, and we
    # were throwing it away. The nested export shape ships
    # ``batteryStatus.cruisingRange.{range,engineType}``, and the walker emits
    # the bare leaves ``range`` / ``engineType`` beside the dotted names. Bare
    # ``range`` is the FIRST alias of the headline chain above, while neither
    # engine-type spelling is in ``et_raw`` -- so orientation fell through to
    # the BEV-safe default and the fallback below copied the headline range
    # into electric_range_km. Measured on
    # {"batteryStatus":{"cruisingRange":{"range":"380",
    #  "engineType":"ENGINE_TYPE_PETROL_GASOLINE"}}}: electric_range_km=380,
    # has_battery=True, is_electric=True -- a petrol car read as an electric
    # one, with a petrol range on the EV range sensor.
    #
    # Read deliberately HERE and not by widening ``et_raw``: adding this leaf
    # to the shared orientation gate was measured to REGRESS the combustion-
    # primary PHEVs (Passat/Tiguan GTE, #555/#565), whose per-engine container
    # can report ELECTRIC while their primary range is the petrol one. Scoped
    # to this fallback it cannot touch them: by the time they reach it their
    # electric_range_km is already set from the secondary range, so the
    # fallback never fires. It changes exactly one case -- a dataset that
    # names a combustion engine AND would otherwise have its range copied to
    # the electric sensor by default.
    _xpt_et = (first("batteryStatus.cruisingRange.engineType",
                     "engineType") or "").upper()
    _xpt_combustion = any(tok in _xpt_et for tok in _COMBUSTION_TOKENS)
    if rng is not None:
        d.range_km = rng
        dist_src["range_km"] = _rng_src or ""
        if _xpt_combustion:
            # The payload says combustion: route the headline range to the
            # combustion sensor instead of inventing an electric one. Honest
            # placement beats dropping it -- this IS that car's range.
            if d.combustion_range_km is None:
                d.combustion_range_km = rng
                dist_src["combustion_range_km"] = _rng_src or ""
        elif d.electric_range_km is None:
            d.electric_range_km = rng
            dist_src["electric_range_km"] = _rng_src or ""

    # #1403 — the export's own electric-range spellings, same gap as the SoC
    # above. Gap-fill only, and skipped outright when the dataset names a
    # combustion engine, in which case the range was already routed to the
    # combustion sensor just above.
    #   cruisingRangeElectricInKm          048a99d0, unsignedInt,
    #       "Estimated cruising range in kilometer"
    #   batteryStatus.cruisingRange.range  087e56ae, km, integer,
    #       "The range of the corresponding engine."
    # The second one is read as the self-describing pair it is: the container
    # states an engine type and that engine's range, so with the type absent or
    # electric its range IS the electric range. It is NOT fed into the shared
    # orientation gate, which stays untouched for the reason given above.
    # ChargingEvent.[*].BatteryStatus.[*].cruisingRangeElectricKm is excluded:
    # that is the per-session leaf, and the bare "cruisingRangeElectricKm" this
    # reporter quoted exists in NO catalogue entry in any spelling.
    if _xpt_combustion:
        # The container names a combustion engine, so its range belongs on the
        # combustion sensor. Only reachable in the FLAT envelope: the nested
        # shape also emits a bare "range" twin, which the headline chain above
        # already routed. cruisingRangeElectricInKm is pointedly not read here,
        # since its own name and catalogue entry say electric.
        if d.combustion_range_km is None:
            _xpt_cr_val, _xpt_cr_src = first_src(
                "batteryStatus.cruisingRange.range")
            _xpt_cr = _to_int(_xpt_cr_val)
            if _xpt_cr is not None:
                d.combustion_range_km = _xpt_cr
                dist_src["combustion_range_km"] = _xpt_cr_src or ""
    elif d.electric_range_km is None:
        _xpt_rng_val, _xpt_rng_src = first_src(
            "cruisingRangeElectricInKm", "batteryStatus.cruisingRange.range")
        _xpt_rng = _to_int(_xpt_rng_val)
        if _xpt_rng is not None:
            d.electric_range_km = _xpt_rng
            dist_src["electric_range_km"] = _xpt_rng_src or ""

    # #717 / #764 — the portal reports charge power at 0.1-kW resolution (deci-kW),
    # so battery_state_report.charge_power / charge_power / charging_power all scale
    # /10 (EU data dict UUID 44ed0d61: "actual charge power … resolution of 0,1 kW";
    # the #717 reporter saw 65 → 6.5 kW). #764 (Motii08, Leon VZ e-Hybrid) settled
    # charging_power with a live charging export: value 19 while charging at max
    # 11 kW AC → 1.9 kW, so 19 kW raw is physically impossible — it IS deci-kW, not
    # already-kW as the old #518 "convention" assumed (dict UUID 978be4ed states no
    # unit/resolution, only "Power of charging"). Only chargePower_kW (kW by name)
    # stays UNSCALED.
    # #1022 (ID.7, MEB) — but NOT every car uses that encoding. This one sends
    # 10.399994 while on an 11 kW AC wallbox, i.e. already kW, and dividing it
    # by ten reported 1.0 kW. The discriminator is the fractional part: a
    # deci-kW reading counts whole 0.1-kW steps, so it arrives as an integer
    # (65, 19), while a value carrying decimals is already in kW. Verified
    # against all three grounded reports: 65 -> 6.5, 19 -> 1.9, 10.399994 ->
    # 10.4. Integer readings keep behaving exactly as before.
    # #1022 — prefer the UUID-tagged encoding, the dict's true scale discriminator
    # (c8cb205f is a float already in kW; the deci UUIDs count 0.1-kW steps). This
    # fixes the exact-integer-kW case the fractional heuristic below cannot: an ID.7
    # charging at a round 11 kW would otherwise be read as deci and shown as 1.1 kW.
    # Fall back to the name + fractional heuristic only when no encoding-UUID point
    # is present (cars that ship the field name without a mapped UUID).
    cp_kw_uuid = _to_float(first(*sorted(_CP_KW_UUIDS)))
    cp_deci_uuid = _to_float(first(*sorted(_CP_DECI_UUIDS)))
    if cp_kw_uuid is not None:
        d.charging_power_kw = round(cp_kw_uuid, 1)
    elif cp_deci_uuid is not None:
        d.charging_power_kw = round(cp_deci_uuid / 10.0, 1)
    else:
        cp_deci = _to_float(first(
            "battery_state_report.charge_power", "charge_power", "charging_power",
        ))
        if cp_deci is not None:
            if cp_deci % 1 != 0:
                d.charging_power_kw = round(cp_deci, 1)
            else:
                d.charging_power_kw = round(cp_deci / 10.0, 1)
        else:
            cp_kw = _to_float(first("chargePower_kW"))
            if cp_kw is not None:
                d.charging_power_kw = cp_kw

    # 2.15.1 — the charger dialect reports charged energy
    # (battery_state_report.charge_energy). The EU data dictionary defines this
    # as PER-SESSION ("charged energy in kWh, 0..1000, EV must be connected to
    # charger" — a gauge that reads 0.0 when idle), NOT a lifetime total. So it
    # belongs on the per-session sensor (charge_session_energy_kwh), not the
    # lifetime total_charged_energy_kwh. (The CUPRA/SEAT chargeEnergyInKwh field
    # IS genuinely lifetime and is mapped separately — left untouched.)
    _ce_names = ("battery_state_report.charge_energy", "charge_energy",
                 "chargedEnergy_kWh")
    _ce_raw, _ce_src = first_src(*_ce_names)
    ce = _to_float(_ce_raw)
    if ce is not None and ce >= 0:
        d.charge_session_energy_kwh = ce
        # #2841 — only once the value is accepted: a time without a value would
        # still count as the newest capture and make an old snapshot look fresh.
        _record("charge_session_energy_kwh", _ce_src, _ce_names)

    # #1403 grounding — "targetSOC_pct" (capital O-C) exists in NO catalogue
    # entry in any spelling, so on an exact lookup it can never match; the real
    # one-time-export name is "targetSoc_pct" (catalogue 5ec53403, integer, %,
    # "The maximum charge level the battery should be charged as specified by
    # the user"). The dead spelling is kept -- it costs one tuple slot and some
    # firmware may yet ship it -- and the real name goes immediately after it,
    # which is order-safe because first() is first-present-wins.
    tsoc = _to_int(first("settings.target_soc", "target_soc", "targetSOC_pct",
                         "targetSoc_pct",
                         record_as="target_soc"))
    if tsoc is not None:
        d.target_soc = tsoc

    # #2435: report only documented timer observations, never infer departure
    # times, a registered/active profile or a writable timer from an array slot.
    # A profile index, timer/window index and supplied ID are separate facts.
    timer_slots: dict[tuple[int, int, int], dict[str, int | str | bool]] = {}
    for key, raw in fields.items():
        if contested and len(contested.get(key, set())) > 1:
            continue
        top = re.fullmatch(
            r"timers\.\[(0|[1-9][0-9]{0,2})\]\.(timer_id|activation_state)", key
        )
        nested = re.fullmatch(
            r"profile_state_report\.profiles\.\[(0|[1-9][0-9]{0,2})\]"
            r"\.(timers|preferred_charging_times)\.\[(0|[1-9][0-9]{0,2})\]"
            r"\.(timer_id|activation_state|charge_option|clima_option|id|"
            r"start_time|end_time|is_activated)", key
        )
        if top is not None:
            scope, profile_index, index, leaf = 0, -1, int(top[1]), top[2]
            kind = "vehicle_timer"
        elif nested is not None:
            profile_index, index, leaf = int(nested[1]), int(nested[3]), nested[4]
            scope = 1 if nested[2] == "timers" else 2
            kind = "profile_timer" if scope == 1 else "preferred_charging_time"
            allowed_leaves = (
                ("timer_id", "activation_state", "charge_option", "clima_option")
                if scope == 1 else ("id", "start_time", "end_time", "is_activated")
            )
            if leaf not in allowed_leaves:
                continue
        else:
            continue
        if not isinstance(raw, str):
            continue
        value: int | str | bool
        if leaf in ("timer_id", "id"):
            if not re.fullmatch(r"[1-9][0-9]?", raw):
                continue
            value = int(raw)
            if value > (2 if scope == 0 else 20):
                continue
        elif leaf in ("start_time", "end_time"):
            # Portal dictionary documents UTC HH:MM; keep it verbatim and
            # leave any other time representation for future discovery.
            if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00", raw):
                continue
            value = raw
        else:
            if raw.lower() not in ("true", "false"):
                continue
            value = raw.lower() == "true"
        slot = timer_slots.setdefault((scope, profile_index, index), {"kind": kind, "index": index})
        if profile_index >= 0:
            slot["profile_index"] = profile_index
        slot[leaf] = value
        used.add(key)
    d.eu_data_act_timer_slots = [timer_slots[k] for k in sorted(timer_slots)]

    # #2435: the EU Data Act dictionary documents indexed profile SoC
    # options (minimum 0..50, target 50..100, both in steps of ten).
    # An index is only an array position, not a stable ID or active profile.
    # Do not alias these leaves to the global target or the live profile list.
    profile_soc: dict[int, dict[str, int]] = {}
    for key, raw in fields.items():
        match = re.fullmatch(
            r"profile_state_report\.profiles\.\[(0|[1-9][0-9]{0,2})\]\.(minimum_soc|target_soc)",
            key,
        )
        if match is None or (contested and len(contested.get(key, set())) > 1):
            continue
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,3}(?:\.0+)?", raw):
            continue
        index = int(match[1])
        value = int(raw.split(".", 1)[0])
        is_minimum = match[2] == "minimum_soc"
        allowed = range(0, 51, 10) if is_minimum else range(50, 101, 10)
        if value not in allowed:
            continue
        profile = profile_soc.setdefault(index, {"profile_index": index})
        profile["min_battery_soc_pct" if is_minimum else "target_soc_pct"] = value
        used.add(key)
    d.eu_data_act_profile_soc = [profile_soc[i] for i in sorted(profile_soc)]

    # #2435: the dictionary describes a timer-specific MAX/REDUCED mode,
    # not an amperage or the vehicle's current global AC setting.
    profile_current: dict[int, str] = {}
    for key, raw in fields.items():
        match = re.fullmatch(
            r"profile_state_report\.profiles\.\[(0|[1-9][0-9]{0,2})\]\.max_charge_current",
            key,
        )
        if match is None or (contested and len(contested.get(key, set())) > 1):
            continue
        if raw not in ("MAX_CHARGE_CURRENT_MAX", "MAX_CHARGE_CURRENT_REDUCED"):
            continue
        profile_current[int(match[1])] = raw.removeprefix("MAX_CHARGE_CURRENT_")
        used.add(key)
    d.eu_data_act_profile_current = [
        {"profile_index": i, "mode": profile_current[i]}
        for i in sorted(profile_current)
    ]

    # #2435 / 2026-12-15 array dialect — the profile block also ships a profile
    # type, per-profile options, a uuid and other leaves that the named mappers
    # above do not claim (SoC #2442, current mode #2507, timers and preferred
    # windows #2510). Sweep up every REMAINING uncontested
    # profile_state_report.profiles.[n].<leaf> as a read-only diagnostic so the
    # Vehicle Data Scout stops re-filing it. Observation only: never alias to the
    # global target/current or the live profile list. The named families are left
    # untouched on purpose — an invalid or contested value there stays in
    # raw_unmapped for discovery, exactly as those mappers intend.
    _named_profile_leaves = ("minimum_soc", "target_soc", "max_charge_current")
    _named_profile_prefixes = ("timers.", "preferred_charging_times.")
    profiles_raw: dict[int, dict[str, str]] = {}
    for key, raw in fields.items():
        m = re.fullmatch(
            r"profile_state_report\.profiles\.\[(0|[1-9][0-9]{0,2})\]\.(.+)", key
        )
        if m is None or key in used:
            continue
        leaf = m[2]
        if leaf in _named_profile_leaves or leaf.startswith(_named_profile_prefixes):
            continue
        if contested and len(contested.get(key, set())) > 1:
            continue
        used.add(key)
        if isinstance(raw, str) and raw != "":
            profiles_raw.setdefault(int(m[1]), {})[leaf] = raw
    d.eu_data_act_profiles = [
        {"profile_index": i, "fields": profiles_raw[i]} for i in sorted(profiles_raw)
    ]

    # #1739 (awood-ops) — resolve by FRESHEST capture, not alias order: a car can
    # ship charging_state under disagreeing aliases from different captures (a
    # stale "charging" out-ranking a newer "not ready"), which kept is_charging
    # stuck on and fired the plug lift on an unplugged car. Same stale-alias trap
    # #465 fixed for SoC; at equal capture time the canonical order still wins.
    cs = first_freshest("charging_state_report.current_charge_state", "current_charge_state",
               "chargingState", "charging_state", record_as="charging_state")
    if cs:
        # is_charging from the RAW value; store a shortened label for display
        # (a13/A4 — strips verbose VW enum prefixes). #764 — the portal one-time
        # export reports the active state as ``chargingHvBattery`` (Motii08's Leon
        # VZ e-Hybrid, confirmed charging: SoC 50 %, power 1.9 kW, 230 min left);
        # ``chargingDcActive`` is the DC counterpart of the AC state already here.
        # Without these the charging binary_sensor read OFF while actively charging.
        # #1002 / #1022 — the 15-min feed spells the SAME state in SCREAMING_SNAKE
        # with a prefix (CHARGE_STATE_CHARGING_HV_BATTERY), which never matched the
        # camelCase tuple, so MEB cars (ID.5 / ID.7) read OFF while actively
        # charging. Normalise both dialects to one form (drop the state prefix and
        # underscores) before matching, so CHARGE_STATE_CHARGING_HV_BATTERY and the
        # one-time export's chargingHvBattery both land on the same token.
        cs_norm = re.sub(
            r"^(?:charge|charging)_?state_?", "", cs.strip().lower(),
        ).replace("_", "")
        d.is_charging = cs_norm in (
            "charging", "chargingacactive", "chargingdcactive",
            "charginghvbattery", "active",
        )
        # #923-sweep — never publish the no-reading sentinel; is_charging above
        # is derived from raw cs and is unaffected. Assign only a real value so a
        # sentinel can't clobber a good reading from another channel.
        _cs_clean = drop_charge_sentinel(_shorten_enum(cs))
        if _cs_clean is not None:
            d.charging_state = _cs_clean

    else:
        # v2.18.0 (#702) — the Touareg-era legacy export reports charging as a
        # BOOLEAN, not the VW state enum. It deliberately does NOT ride the
        # ``cs`` lookup above: "true" is not in that enum tuple, so a charging
        # car would come out as NOT charging. Only consulted when the canonical
        # state is absent, so nothing changes for cars that ship both.
        _legacy_chg = first("RBC.vehicleStates.[0].charging")
        if _legacy_chg is not None:
            d.is_charging = str(_legacy_chg).strip().lower() in ("true", "1")

    cmode = first("charging_state_report.charge_mode", "charge_mode",
                  # v2.18.0 (#702) — Touareg-era legacy export (e.g.
                  # TIMER_BASED_CHARGING). Enum-shaped like the canonical
                  # sources, so it can share this lookup; LAST as always.
                  "RBC.chargerSettings.[0].chargeModeSelection.value")
    if cmode:
        d.charge_mode = _shorten_enum(cmode)

    tmin = _to_float(first("min_temperature", "battery_min_temperature"))
    if tmin is not None:
        d.hv_battery_min_temperature_c = tmin
    tmax = _to_float(first("max_temperature", "battery_max_temperature"))
    if tmax is not None:
        d.hv_battery_max_temperature_c = tmax

    # #1622 (VW E3 VLAN Scout) — raw BMS cell-level telemetry. Each value ships
    # as "<number> Unit_<X>" (see _lead_float). For every field list BOTH the
    # eu_data_act.-qualified path AND the bare leaf: the flattener emits both
    # spellings for a wrapper scalar and does NOT synonym-link them, so both must
    # be first() candidates or the leaf re-floods the Scout every poll.
    # Cell-temperature extremes reuse the existing hv_battery_min/max_temperature_c
    # (same physical quantity); fill-if-empty so a BFF/portal pack-temp still wins,
    # while first() consumes the BMS twins off the Scout regardless.
    _bms_tmin = _lead_float(first(
        "eu_data_act.BMS_IstTemperatur_niedrigste_XIX_BMS_11_XIX_E3V_VLAN_Connect",
        "BMS_IstTemperatur_niedrigste_XIX_BMS_11_XIX_E3V_VLAN_Connect"))
    if _bms_tmin is not None and d.hv_battery_min_temperature_c is None:
        d.hv_battery_min_temperature_c = round(_bms_tmin, 1)
    _bms_tmax = _lead_float(first(
        "eu_data_act.BMS_IstTemperatur_hoechste_XIX_BMS_11_XIX_E3V_VLAN_Connect",
        "BMS_IstTemperatur_hoechste_XIX_BMS_11_XIX_E3V_VLAN_Connect"))
    if _bms_tmax is not None and d.hv_battery_max_temperature_c is None:
        d.hv_battery_max_temperature_c = round(_bms_tmax, 1)
    # Cell voltage extremes — kept in mV (the raw integer datum, no lossy divide).
    _bms_vmax = _lead_float(first(
        "eu_data_act.BMS_IstZellspannung_hoechste_XIX_BMS_11_XIX_E3V_VLAN_Connect",
        "BMS_IstZellspannung_hoechste_XIX_BMS_11_XIX_E3V_VLAN_Connect"))
    if _bms_vmax is not None:
        d.hv_cell_voltage_max_mv = _bms_vmax
    _bms_vmin = _lead_float(first(
        "eu_data_act.BMS_IstZellspannung_niedrigste_XIX_BMS_11_XIX_E3V_VLAN_Connect",
        "BMS_IstZellspannung_niedrigste_XIX_BMS_11_XIX_E3V_VLAN_Connect"))
    if _bms_vmin is not None:
        d.hv_cell_voltage_min_mv = _bms_vmin
    # Coolant return temperature (°C).
    _bms_coolant = _lead_float(first(
        "eu_data_act.BMS_RuecklaufTemperatur_XIX_BMS_25_XIX_E3V_VLAN_Connect",
        "BMS_RuecklaufTemperatur_XIX_BMS_25_XIX_E3V_VLAN_Connect"))
    if _bms_coolant is not None:
        d.hv_battery_coolant_return_temp_c = round(_bms_coolant, 1)
    # Battery capacity (Ah).
    _bms_cap = _lead_float(first(
        "eu_data_act.BMS_Kapazitaet_02_XIX_BMS_04_XIX_E3V_VLAN_Connect",
        "BMS_Kapazitaet_02_XIX_BMS_04_XIX_E3V_VLAN_Connect"))
    if _bms_cap is not None:
        d.hv_battery_capacity_ah = round(_bms_cap, 1)
    # Recuperated energy: ships in watt-seconds; HA ENERGY needs kWh (/ 3.6e6).
    _bms_recup = _lead_float(first(
        "eu_data_act.BMS_Rekuperation_XIX_BMS_05_XIX_E3V_VLAN_Connect",
        "BMS_Rekuperation_XIX_BMS_05_XIX_E3V_VLAN_Connect"))
    if _bms_recup is not None:
        d.hv_battery_recuperation_kwh = round(_bms_recup / 3_600_000, 3)
    # Pack voltage (V).
    _bms_pack_v = _lead_float(first(
        "eu_data_act.BMS_Spannung_XIX_BMS_20_XIX_E3V_VLAN_Connect",
        "BMS_Spannung_XIX_BMS_20_XIX_E3V_VLAN_Connect"))
    if _bms_pack_v is not None:
        d.hv_battery_pack_voltage_v = round(_bms_pack_v, 1)

    # v4.10.0 (#1661, @dasebi91's ID.7 on ID.SW 5.6) — the same raw-signal dialect,
    # but this car ships a DIFFERENT signal set: the extremes come off BMS_28
    # instead of BMS_11 and it adds whole control units we had never seen deliver
    # (HVL charge socket, HVLE, eTM thermal management, KL climate, KBI/BCM1
    # cluster). Every name and unit below is grounded in the official V6.0 field
    # catalogue (@Testius007's export, archived under #923): 34 of 34 of this
    # car's unmapped leaves are listed there, with the descriptions quoted inline.
    def _sig(name: str) -> str | None:
        """One raw signal, both spellings. See the #1622 note above: the
        flattener emits the qualified path AND the bare leaf without linking
        them, so naming only one leaves the twin to re-flood the Scout."""
        return first(f"eu_data_act.{name}", name)

    # "Aktueller Strom der Batterie. Stromrichtung: Ladestrom wird mit positivem
    # Vorzeichen" — so the sign is meaningful and is NOT normalised away:
    # discharging reads negative, exactly as the car reports it.
    _bms_cur = _lead_float(_sig("BMS_Strom_XIX_BMS_20_XIX_E3V_VLAN_Connect"))
    if _bms_cur is not None:
        d.hv_battery_current_a = round(_bms_cur, 2)
    # "Zähler: Energieentnahme aus der HV-Batterie" — a counter in watt-seconds,
    # same scaling as the recuperation counter above.
    _bms_cons = _lead_float(_sig("BMS_Verbrauch_XIX_BMS_05_XIX_E3V_VLAN_Connect"))
    if _bms_cons is not None:
        d.hv_battery_consumption_kwh = round(_bms_cons / 3_600_000, 3)
    # "…mindestens 1x übergelaufen" — the wrap flags for those two counters. They
    # decide whether the kWh totals above can be trusted, so they are surfaced
    # rather than dropped. Only an explicit value is believed; an unrecognised
    # token stays None instead of silently reading "fine".
    d.hv_battery_consumption_overflow = _overflow_flag(
        _sig("BMS_Verbrauch_Ueberlauf_XIX_BMS_05_XIX_E3V_VLAN_Connect"),
        d.hv_battery_consumption_overflow)
    d.hv_battery_recuperation_overflow = _overflow_flag(
        _sig("BMS_Rekuperation_Ueberlauf_XIX_BMS_05_XIX_E3V_VLAN_Connect"),
        d.hv_battery_recuperation_overflow)
    # "Kühlmittel-Vorlauftemperatur" — the feed-side twin of the return
    # temperature #1622 already mapped.
    _bms_feed = _lead_float(
        _sig("BMS_VorlaufTemperatur_XIX_BMS_25_XIX_E3V_VLAN_Connect"))
    if _bms_feed is not None:
        d.hv_battery_coolant_feed_temp_c = round(_bms_feed, 1)
    # "Status Ventil; wassergekühltes Batteriesystem" — coolant shut-off valves.
    for _n, _attr in (
        ("BMS_Status_Ventil1_XIX_BMS_25_XIX_E3V_VLAN_Connect",
         "hv_battery_valve_1_state"),
        ("BMS_Status_Ventil2_XIX_BMS_25_XIX_E3V_VLAN_Connect",
         "hv_battery_valve_2_state"),
    ):
        _v = _sig(_n)
        if _v is not None and getattr(d, _attr) is None:
            setattr(d, _attr, str(_v).strip() or None)
    # "Momentanwert: Temperatur der Traktionsbatterie" — the pack's own headline
    # temperature, into the existing battery_temp (fill-if-empty).
    _bms_temp = _lead_float(_sig("BMS_Temperatur_XIX_BMS_25_XIX_E3V_VLAN_Connect"))
    if _bms_temp is not None and d.battery_temp is None:
        d.battery_temp = round(_bms_temp, 1)
    # "Aktuelle Spannung an den Batterie-HV-Anschlüssen" — the same quantity as
    # the pack voltage above, measured at the terminals. Fill-if-empty so a car
    # shipping both keeps the BMS_Spannung reading, while this leaf is still
    # consumed off the Scout and a car shipping only this one gets a value.
    _bms_link_v = _lead_float(
        _sig("BMS_Spannung_Zwischenkreis_XIX_BMS_20_XIX_E3V_VLAN_Connect"))
    if _bms_link_v is not None and d.hv_battery_pack_voltage_v is None:
        d.hv_battery_pack_voltage_v = round(_bms_link_v, 1)
    # "RTM-Signal: Nummer (ID) des Moduls/der Zelle mit der aktuell höchsten/
    # niedrigsten …" — where in the pack the extreme sits. Module and cell (or
    # sensor) arrive as two leaves; both are consumed and reported as one
    # "module/cell" location so the pair reads as the single fact it is.
    for _mod, _idx, _attr in (
        ("BMS_IstZellSpannungMax_Modul_ID_XIX_BMS_28_XIX_E3V_VLAN_Connect",
         "BMS_IstZellSpannungMax_Zell_ID_XIX_BMS_28_XIX_E3V_VLAN_Connect",
         "hv_cell_voltage_max_location"),
        ("BMS_IstZellSpannungMin_Modul_ID_XIX_BMS_28_XIX_E3V_VLAN_Connect",
         "BMS_IstZellSpannungMin_Zell_ID_XIX_BMS_28_XIX_E3V_VLAN_Connect",
         "hv_cell_voltage_min_location"),
        ("BMS_IstTemperaturMax_Modul_ID_XIX_BMS_28_XIX_E3V_VLAN_Connect",
         "BMS_IstTemperaturMax_Sensor_ID_XIX_BMS_28_XIX_E3V_VLAN_Connect",
         "hv_battery_temp_max_location"),
        ("BMS_IstTemperaturMin_Modul_ID_XIX_BMS_28_XIX_E3V_VLAN_Connect",
         "BMS_IstTemperaturMin_Sensor_ID_XIX_BMS_28_XIX_E3V_VLAN_Connect",
         "hv_battery_temp_min_location"),
    ):
        _mv, _iv = _lead_float(_sig(_mod)), _lead_float(_sig(_idx))
        if _mv is not None and _iv is not None and getattr(d, _attr) is None:
            setattr(d, _attr, f"{int(_mv)}/{int(_iv)}")
    # "Soll-Kühlwasservolumenstrom von Pumpe 1 Kühlkreis HV Komponenten" and
    # "Wassertemperatur 1 Kühlkreis HV Komponenten" — the HV coolant loop.
    _etm_flow = _lead_float(
        _sig("eTM_Pumpe1_Volumenstrom_XIX_eTM_01_XIX_E3V_VLAN_Connect"))
    if _etm_flow is not None:
        d.hv_coolant_pump_flow_lpm = round(_etm_flow, 1)
    _etm_temp = _lead_float(_sig("eTM_Temperatur_1_XIX_eTM_01_XIX_E3V_VLAN_Connect"))
    if _etm_temp is not None:
        d.hv_coolant_temp_c = round(_etm_temp, 1)
    # "Isttemperatur SAC". @dasebi91's car reports exactly -40.0 °C, which is the
    # bottom of the signal's range and the classic "no reading" sentinel for
    # these temperature signals — so it is consumed but never assigned.
    _sac = _lead_float(_sig("HVLE_Temperatur_XIX_IPB_03_XIX_E3V_VLAN_Connect"))
    if _sac is not None and _sac > -40 and d.hv_sac_temperature_c is None:
        d.hv_sac_temperature_c = round(_sac, 1)
    # "Status der Klimatisierung und Wärmepumpe wird ausgegeben" and the blower's
    # target voltage.
    _kl = _sig("KL_K_Status_XIX_Klima_EV_06_XIX_E3V_VLAN_Connect")
    if _kl is not None and d.climate_heatpump_state is None:
        d.climate_heatpump_state = str(_kl).strip() or None
    _blow = _lead_float(_sig("KL_Geblspng_Soll_XIX_Klima_12_XIX_E3V_VLAN_Connect"))
    if _blow is not None:
        d.climate_blower_target_v = round(_blow, 1)
    # Scout #1863 (@Massen88, ID.4 Pro). Each signal gets its OWN consuming
    # _sig() call, which is not only about reading it: an unconsumed leaf keeps
    # being reported as new on every poll, so the Scout re-files it. These six
    # were filed exactly that way.
    #
    # "Gesamt-Ist-Leistung fuer Komfort- und Thermomanagement", sampled as
    # "0.0 Unit_Watt" with the car idle.
    _kl_pwr = _lead_float(_sig("KL_IstLeistung_XIX_Klima_EV_06_XIX_E3V_VLAN_Connect"))
    if _kl_pwr is not None and d.climate_power_w is None:
        d.climate_power_w = round(_kl_pwr, 1)
    # "gemessene relative Luftfeuchte", sampled as "65.5 Unit_PerCent". Bounded
    # before it is believed: a relative humidity outside 0-100 is not a reading,
    # and these portal leaves do ship out-of-range sentinels (the SAC
    # temperature above is consumed-but-dropped at exactly -40).
    _kl_hum = _lead_float(
        _sig("FS_Luftfeuchte_rel_XIX_Klima_Sensor_01_XIX_E3V_VLAN_Connect"))
    if _kl_hum is not None and 0 <= _kl_hum <= 100 and d.climate_humidity_pct is None:
        d.climate_humidity_pct = round(_kl_hum, 1)
    # Three BMS enum strings and one fault status. Stripped because the portal
    # ships these with a trailing space ("inaktiv ", "iO "), and an empty string
    # after stripping is absence, not a state.
    for _sig_name, _attr in (
        ("BMS_DC_Ladeprofil_XIX_BMS_26_XIX_E3V_VLAN_Connect",
         "hv_dc_charging_profile"),
        ("BMS_KundenWarnung_XIX_BMS_07_XIX_E3V_VLAN_Connect",
         "hv_battery_warning"),
        ("BMS_Ladevorgang_aktiv_XIX_BMS_24_XIX_E3V_VLAN_Connect",
         "hv_charging_signal_active"),
        ("BCM1_FStatus_Aussentemp_ungef_XIX_Klima_Sensor_02_MQB_XIX_E3V_VLAN_Connect",
         "outside_temp_sensor_status"),
    ):
        _raw = _sig(_sig_name)
        if _raw is not None and getattr(d, _attr) is None:
            setattr(d, _attr, str(_raw).strip() or None)
    # "Stellt den Status des Ladesteckers hinsichtlich Präsenz zur Verfügung".
    # @dasebi91's car reports "Init" — the uninitialised state, which must NOT be
    # read as "no cable": only an explicit gesteckt/nicht-gesteckt is believed.
    _plug_sig = _sig("HVL_Steckerstatus_XIX_HVL_01_XIX_E3V_VLAN_Connect")
    if _plug_sig is not None and d.plug_connected is None:
        _ps = str(_plug_sig).strip().lower()
        if "gesteckt" in _ps:
            d.plug_connected = "nicht" not in _ps
    # Outside temperature, three ways on this car: the cluster's damped value
    # ("gefilterter"), the CSO topic (documented by the catalogue as KELVIN — the
    # existing deci-Kelvin path would turn 290.65 K into -244 °C) and the raw
    # sensor ("ungefilterter"). Each gets its own consuming call so none re-floods
    # the Scout; the damped cluster value is preferred because that is the number
    # the driver sees.
    _ot = _lead_float(
        _sig("KBI_Aussen_Temp_gef_XIX_Temperaturen_01_XIX_E3V_VLAN_Connect"))
    if _ot is not None and d.outside_temp is None:
        d.outside_temp = round(_ot, 1)
    _ot_k = _lead_float(_sig("cso_v1_drivingenvironment_outdoorTemperature_subscribe"))
    if _ot_k is not None and d.outside_temp is None and 200 < _ot_k < 340:
        d.outside_temp = round(_ot_k - 273.15, 1)
    _ot_raw = _lead_float(
        _sig("BCM1_Aussen_Temp_ungef_XIX_Klima_Sensor_02_MQB_XIX_E3V_VLAN_Connect"))
    if _ot_raw is not None and d.outside_temp is None:
        d.outside_temp = round(_ot_raw, 1)

    # v2.17.5 — qualified door-lock fields win over the bare ``locked`` leaf: a
    # ``trunk.locked`` container ALSO emits a bare ``locked`` (cross-container
    # collision) that would otherwise mis-set doors_locked from the trunk state.
    locked = first("doors_locked", "doorLockStatus", "locked")
    if locked is not None:
        d.doors_locked = str(locked).lower() in ("true", "locked", "1")

    whs = first("window_heating_state", "windowHeatingState")
    if whs is not None:
        on = str(whs).lower() == "on"
        d.window_heating_front = on
        d.window_heating_back = on

    lifetime = _to_int(first(
        "cso_v1_vehicle_tripstatistics_total_mileage_subscribe",
        "total_mileage", "overallMileage",
    ))
    if lifetime is not None:
        d.lifetime_distance_km = lifetime

    # a12 — additional high-confidence portal fields (purely additive; every
    # existing mapping above is untouched). Names tried defensively via first().
    # v2.15.4 (#523) — actual_charge_rate (dict UUID 370c2092) has its OWN
    # unit=null, so the dict does NOT mark it km/h. It is folded into
    # charging_rate_kmh as the "actual" variant of the same charge-rate family
    # the canonical `Charge Rate` entry (dict UUID 732b602c, unit=kmPerHour)
    # already represents — i.e. the km/h rate charging_rate_kmh maps. Added as
    # the LAST alias so canonical/report-shaped keys still win when both appear.
    # #717 — battery_state_report.charge_rate / charge_rate are RAW
    # 0.1-resolution portal values (dict UUID 0c60a14f: "actual rate … range
    # 0..3000 with a resolution of 0,1"; reporter saw 149 → 14.9), so /10.
    # #931 — actual_charge_rate is the SAME deci-encoded portal datum (its own
    # dict entry 370c2092 carries unit=null, i.e. it is NOT the km/h-tagged
    # canonical one) and was the source of the reporter's 10x-too-fast reading,
    # so it now gets /10 too. It keeps its LAST position in the alias order so
    # canonical/report-shaped keys still win when several appear. Only
    # chargeRate_kmph / charging_rate_kmh stay UNSCALED — those are the BFF/OLA
    # camelCase keys, which really are whole km/h.
    crate_unit = first("battery_state_report.charge_rate_unit", "charge_rate_unit")
    crate_kmh: float | None = None
    # #1022 / #717 — prefer the UUID-tagged encoding, the dict's true scale
    # discriminator (1efb6000 / 732b602c are already km/h; the deci UUIDs count
    # 0.1-km/h steps). This fixes the ID.7 case the /10 rule below gets wrong: a
    # plain 68.0 km/h under 1efb6000 must NOT be divided down to 6.8. Fall back to
    # the name-based rule only when no encoding-UUID point is present.
    cr_kmh_uuid = _to_float(first(*sorted(_CR_KMH_UUIDS)))
    cr_deci_uuid = _to_float(first(*sorted(_CR_DECI_UUIDS)))
    if cr_kmh_uuid is not None:
        crate_kmh = cr_kmh_uuid
    elif cr_deci_uuid is not None:
        crate_kmh = cr_deci_uuid / 10.0
    else:
        crate_deci = _to_float(first("battery_state_report.charge_rate", "charge_rate"))
        if crate_deci is not None:
            crate_kmh = crate_deci / 10.0
        else:
            crate_plain = _to_float(first("chargeRate_kmph", "charging_rate_kmh"))
            if crate_plain is not None:
                crate_kmh = crate_plain
            else:
                crate_actual = _to_float(first("actual_charge_rate"))
                if crate_actual is not None:
                    crate_kmh = crate_actual / 10.0
    if crate_kmh is not None:
        # #931 — honour the companion unit enum so the km/h sensor is truthful
        # on cars that report the rate in miles (or per minute).
        d.charging_rate_kmh = round(
            _charge_rate_to_kmh(
                crate_kmh, crate_unit if isinstance(crate_unit, str) else None,
            ),
            1,
        )

    # #1403 grounding — three defects in four lines, all measured on the
    # reporter's own export (plugConnectionState =
    # "PLUG_CONNECTION_STATE_CONNECTED"):
    #  (1) the raw value never passed through _shorten_enum, so the verbose
    #      token was compared against ("connected", ...) and matched nothing --
    #      a connected plug published plug_connected=FALSE, not None. A
    #      definite wrong answer is worse than an absent one.
    #  (2) the same verbose token was published as the plug_state label, while
    #      every sibling enum in this file goes through _shorten_enum.
    #  (3) PLUG_CONNECTION_STATE_INVALID is a documented no-reading token and
    #      likewise became a confident False. drop_charge_sentinel already
    #      handles prefixed dialects by testing the segment after the last
    #      underscore, so INVALID now leaves both attributes unset.
    # plugStatusItem.plugConnectionState is the one-time export's spelling of
    # the same datum (catalogue 17e75411, "The current plug connection state");
    # appended LAST. #1739 (awood-ops) — resolve by FRESHEST capture so a stale
    # "connected" cannot out-rank a newer "disconnected". Position is now only a
    # tie-break at equal capture time, so appending last stays safe.
    plug = drop_charge_sentinel(_shorten_enum(
        first_freshest("charging_plug1_connectionstate", "plug_connection_state",
              "plugConnectionState", "plug_state",
              "plugStatusItem.plugConnectionState", record_as="plug_state")))
    if plug is not None:
        d.plug_state = plug
        d.plug_connected = str(plug).lower() in ("connected", "plugged", "true", "1")

    # b1/A1 — flat MQB / PHEV schema fields (Golf GTE, Passat GTE, e-Golf, Taigo,
    # Polo…). `_walk_fields` already emits both flat + dotted; these add the flat
    # names to the curated map so legacy/PHEV cars get real telemetry over the EU
    # Data Act portal instead of empty entities. Only unambiguous explicit-field
    # mappings here — primary/electric range stays for the EV-type detection
    # (B3) to avoid mislabelling a PHEV's ICE range as electric.
    # v2.15.3 — tank_current_level is the EU-portal dialect name for the fuel
    # percent (distinct from fuel_level_current_level already tried first).
    # Scout #1430 (Škoda Octavia) — ``fuelLevel`` is the Škoda EU-portal leaf for
    # the tank percent, alongside the VW/portal dialect names already tried.
    # #465 — ``record_as`` here is not about freshness. Five aliases,
    # first present wins, and two reporters have now disputed the number this
    # line produces; without the leaf name recorded, neither dispute could be
    # settled from diagnostics. A disputed field is exactly the one that has to
    # say where it came from.
    fuel = _to_int(first("fuel_level_current_level", "tank_current_level",
                         "fuelLevel_pct", "fuel_level", "fuelLevel",
                         record_as="fuel_level"))
    if fuel is not None:
        d.fuel_level = fuel

    # Scout #1225 (ChibiDanjo, VW TGI) — cng_gas_level is the EU-portal leaf for
    # the CNG tank level (dict UUID c129d05d, "Gas level in percentage"). Feeds the
    # existing cng_level_pct field/sensor already populated on the SEAT/CUPRA and
    # VW-EU OLA paths; first() consumes the leaf so it stops surfacing in the Scout.
    cng = _to_int(first("cng_gas_level", "cngLevel_pct", "cng_level_pct"))
    if cng is not None:
        d.cng_level_pct = cng

    v12 = _to_float(first("boardnetBatteryVoltageIndication", "boardnet_battery_voltage"))
    if v12 is not None:
        d.voltage_12v = v12

    oil = _to_int(first("oil_level_actual_level", "oilLevel_pct", "oil_level_pct"))
    if oil is not None:
        d.oil_level_pct = oil

    # v2.15.4 (#521/#522) — outdoor_temperature is the EU-portal dialect alias
    # for the same ambient reading (dict: "Current outdoor temperature in °C").
    # Added LAST so the dK-carrying outside_temperature wins when both appear;
    # the > 200 guard below already handles dK-vs-°C either way, so the plain-°C
    # outdoor_temperature sample (e.g. 31.5) passes through untouched.
    # Unreleased (Scout #938/#947) — the portal also ships this datum
    # SELF-QUALIFIED (`outdoor_temperature.outdoor_temperature`, i.e. the same
    # leaf nested under its own container). The walker's bare/dotted synonym
    # pair only reclaims the spelling first() actually matched, so without the
    # dotted alias the self-qualified key re-surfaced in the Scout on every
    # poll. Same datum, same plain-°C encoding — added LAST, no new entity.
    otemp = _to_float(first("outsideTemperatureIndication", "outside_temperature",
                            "outside_temp", "outdoor_temperature",
                            "outdoor_temperature.outdoor_temperature"))
    if otemp is not None:
        # flat MQB ships outside temp in deci-Kelvin (e.g. 2981 = 24.95 °C); an
        # already-°C value (e.g. 17.1) stays as-is — no ambient temp is > 200 °C.
        d.outside_temp = round(otemp / 10 - 273.15, 1) if otemp > 200 else otemp

    # `outdoor_temperature.temperature` — EU-DA one-time-export dialect of the
    # ambient reading (dict UUID f2e30577). SAME offset encoding as the cabin
    # sensor (74039fb6): raw 0..1460 = 0.1 °C with a -46 offset (0->-46 °C,
    # 1460->100 °C), raw 1461..2513 = the 0.25 °F alternative → °C. This nested
    # spelling is NOT the flat plain-°C `outdoor_temperature` consumed above, so
    # it needs the offset formula — the deci-Kelvin/passthrough path would
    # misread raw 675 as -205 °C (the exact bug fixed for cabin in v2.19.1).
    # Fallback only: fills outside_temp when neither the dK nor the flat-°C
    # alias was present. `measurement_state` gates validity when carried.
    if d.outside_temp is None:
        _odt_state = first("outdoor_temperature.measurement_state")
        _odt = _to_float(first("outdoor_temperature.temperature"))
        if _odt is not None and (
            _odt_state is None
            or str(_odt_state).lower()
            not in ("invalid", "error", "measurement_invalid", "not_available")
        ):
            if _odt <= 1460:
                d.outside_temp = round(_odt * 0.1 - 46.0, 1)
            else:
                d.outside_temp = round(
                    ((_odt - 1461) * 0.25 - 51.0 - 32.0) * 5.0 / 9.0, 1
                )

    # v2.17.1 (Scout #701, VW ID.7) — EU-portal HV-battery + cabin temps.
    # `hvbatterytemperature.{min,max}_temperature` feed the same
    # battery_temp (min) / battery_temp_max (max) sensors the CARIAD-BFF
    # fills from temperatureHvBattery{Min,Max}_K, so portal-only cars get
    # them too. Same >200 deci-Kelvin guard as the ambient reading; only
    # fill when the BFF channel hasn't already provided a value.
    hv_min = _to_float(first("hvbatterytemperature.min_temperature"))
    if hv_min is not None and d.battery_temp is None:
        d.battery_temp = round(hv_min / 10 - 273.15, 1) if hv_min > 200 else hv_min
    hv_max = _to_float(first("hvbatterytemperature.max_temperature"))
    if hv_max is not None and d.battery_temp_max is None:
        d.battery_temp_max = round(hv_max / 10 - 273.15, 1) if hv_max > 200 else hv_max

    # v2.18.0 (#702) — Touareg-era legacy Car-Net export: climate target temp,
    # also deci-Kelvin (2930 = 19.85 °C), with the same measurement-state
    # companion as the in-cabin reading below. Same >200 dK guard, so a plain-°C
    # dialect would pass through untouched.
    _legacy_tt_state = first("RPC.climaterSettings.[0].targetTemperatureMeasurementState")
    _legacy_tt = _to_float(first("RPC.climaterSettings.[0].targetTemperature"))
    if (
        _legacy_tt is not None
        and d.target_temperature is None
        and (
            _legacy_tt_state is None
            or str(_legacy_tt_state).lower()
            not in ("invalid", "error", "measurement_invalid", "not_available")
        )
    ):
        d.target_temperature = (
            round(_legacy_tt / 10 - 273.15, 1) if _legacy_tt > 200 else _legacy_tt
        )

    # Scout 2026-09-30 (#1624/#1630/#1629/#1626) — the modern MEB portal ships the
    # climate target temperature under the nested climatisation_settings block as a
    # raw bus value: 0..255 maps to 10..35.5 °C in 0.1 °C steps (the official
    # dictionary encoding; four cross-samples 70/120/130 → 17/22/23 °C confirm it).
    # The legacy deci-Kelvin path above would misread it (its >200 guard passes a
    # value like 130 straight through as 130 °C), so decode it here on its own,
    # guarded to the documented 0..255 range, and fill only if nothing else already
    # provided the target (BFF / brand-native / legacy win). List both the qualified
    # path and the bare leaf so the nested scalar is reclaimed from the Scout (same
    # convention as climatisation_without_hv_power below).
    _portal_tt = _to_float(first(
        "eu_data_act.climatisation_settings.target_temperature",
        "climatisation_settings.target_temperature",
        "target_temperature",
    ))
    if (
        _portal_tt is not None
        and d.target_temperature is None
        and 0.0 <= _portal_tt <= 255.0
    ):
        d.target_temperature = round(_portal_tt * 0.1 + 10.0, 1)

    # v4.10.0 (Scout #1689 + 13 more, 12 accounts) — the OTHER leaf in that same
    # nested block: ``climatisation_settings.duration``. It is NOT in the
    # official V6.0 catalogue, so neither its unit nor its meaning is known: a
    # run length, a configured timer length and a remaining time each want a
    # different sensor and a different unit. All fourteen reports read 0, and in
    # the seven that also carried ``climatisation_state`` it was OFF — which
    # points at a run-time without proving it (the other seven did not list the
    # state at all, so theirs is unknown, not different).
    #
    # Mapped as a RAW, unitless diagnostic value rather than held: a held leaf
    # is re-reported on every poll by every car that has it, which is what those
    # fourteen reports are. It deliberately does NOT feed
    # ``climate_remaining_time_min`` — that field is catalogue-documented in
    # minutes, and filling it from an unknown unit would clobber a known-good
    # value with a guess.
    #
    # ONLY the container-qualified spellings are candidates. The walker also
    # emits a BARE ``duration`` leaf for this node, but "duration" is generic
    # enough that a second node can carry it too (verified: with a
    # ``charging_timer.duration`` present, the bare leaf holds the OTHER node's
    # last-wins value) — so naming it here would map a foreign number into this
    # field on any car where this node is absent. The ambiguous twin is instead
    # reclaimed below, under two conditions that are each necessary.
    _clima_dur_names = (
        "eu_data_act.climatisation_settings.duration",
        "climatisation_settings.duration",
    )
    _clima_dur_src = next((n for n in _clima_dur_names if n in fields), None)
    _clima_dur = _to_float(first(*_clima_dur_names))
    if _clima_dur is not None and d.climatisation_duration_raw is None:
        d.climatisation_duration_raw = _clima_dur
    if _clima_dur_src is not None and "duration" in fields:
        # Reclaim the ambiguous bare twin so the Scout stops re-filing it — but
        # only when it can be nothing else, or we would silence a genuinely
        # undiscovered reading (the no-suppression policy).
        #
        # (1) No OTHER node may carry a ``duration`` leaf. ``eu_data_act.
        #     duration`` counts as another node here and is deliberately NOT
        #     exempt: the walker emits the bare twin UNPREFIXED, so a key
        #     spelled ``eu_data_act.duration`` can only be a ``duration``
        #     sitting directly under the dataset root — a different datum. An
        #     earlier version of this block exempted it and consumed it, which
        #     made a root-level ``duration`` of 45 vanish from the Scout while
        #     being mapped nowhere (found by an adversarial review of this
        #     change, reproduced, fixed here).
        # (2) The twin's VALUE must equal the qualified node's. Two shapes emit
        #     a foreign ``duration`` with NO dotted spelling for condition (1)
        #     to see — a data-point node whose field name is plainly "duration",
        #     and a node inside an array — and in both the bare leaf then holds
        #     the foreign value. Equality is what separates "this is our node's
        #     twin" from "this is someone else's reading"; a foreign 1234 next
        #     to our 0 no longer gets consumed.
        #
        # What stays unavoidable: a root-level ``duration`` with the SAME value
        # as ours in a dataset that is not root-wrapped is indistinguishable
        # from the twin, so it is consumed. Nothing is lost by it — the value is
        # identical — but it is a known limit rather than an oversight.
        _other_dur = [
            k for k in fields
            if k != "duration"
            and k.rsplit(".", 1)[-1] == "duration"
            and k not in _clima_dur_names
        ]
        if not _other_dur and fields["duration"] == fields[_clima_dur_src]:
            used.add("duration")

    # v2.18.0 (#702) — Touareg-era legacy export: the charger's picked AC
    # current limit in amperes. It sits under ``chargerSettings``, so it is the
    # *setting* twin (what the user chose), not the live deliverable amperage.
    _legacy_mca = _to_int(first("RBC.chargerSettings.[0].maxChargeCurrentAmpere"))
    if _legacy_mca is not None and d.charge_max_ac_setting is None:
        d.charge_max_ac_setting = _legacy_mca

    # v2.18.0 (Phase C groundwork) — the legacy one-time export carries the
    # departure-timer minimum charge limit under ``RDT.timerBasicSettings
    # .[0].chargeMinLimit`` (a %). It is the same value the modern feed calls
    # ``charging.chargingSettings.value.minChargeLimit_pct`` (parsed into
    # ``min_soc`` in vw_eu.py), so this lights up the EXISTING min_soc sensor
    # for a car we only have a one-time export for — no new surface. Canonical
    # (modern feed) wins; this is the fallback.
    _legacy_min = _to_int(first("RDT.timerBasicSettings.[0].chargeMinLimit"))
    if _legacy_min is not None and d.min_soc is None:
        d.min_soc = _legacy_min

    # v2.18.0 (Phase C) — climatise-without-HV-power config flag. Official
    # dictionary: "regulating the temperature is allowed without a power
    # source." The RPC and RDT copies carry the same value; take whichever is
    # present.
    _legacy_cwhv = first(
        "RPC.climaterSettings.[0].climatisationWithoutHVPower",
        "RDT.timerBasicSettings.[0].climatisationWithoutHVPower",
        # Scout 2026-09-25 (#1449–1460) — modern MEB portal ships the same flag
        # under the nested climatisation_settings block. Same bool, same field.
        # List BOTH the qualified path AND the bare leaf: the flattener emits both
        # spellings for a nested scalar, and first() only reclaims (silences from
        # the Scout) the names it is given — omit the bare twin and it re-floods.
        "climatisation_settings.climatisation_without_hv_power",
        "climatisation_without_hv_power",
    )
    if _legacy_cwhv is not None and d.climatisation_without_hv_power is None:
        d.climatisation_without_hv_power = (
            str(_legacy_cwhv).strip().lower() in ("true", "1")
        )

    # Scout 2026-09-25 (#1449/#1451/#1452/#1453/#1454/#1455 + more) — the modern
    # portal reports the climate state as an enum "CLIMATISATION_STATE_OFF" /
    # "..._HEATING" / "..._COOLING" / "..._VENTILATION". The climatisation_state
    # sensor + model field already exist (brand-native paths fill them); wire the
    # portal leaf too, stripping the redundant prefix so it reads in the same
    # OFF/HEATING format the other channels use, and derive climatisation_active
    # the way the brand parsers do. Fill-if-empty (a brand-native read wins).
    _cs = first("climatisation_state")
    _climate_conflict = (contested or {}).get("climatisation_state")
    if not _cs and _climate_conflict:
        ordered = sorted(_climate_conflict)
        d.contested_fields["climatisation_state"] = ordered
        if d.climatisation_state is None:
            d.ambiguous_fields["climatisation_state"] = (
                f"{len(ordered)} candidates disagree: {' vs '.join(ordered)}"
            )
    if isinstance(_cs, str) and _cs.strip() and d.climatisation_state is None:
        _csv = _cs.strip().upper().replace("CLIMATISATION_STATE_", "")
        if _csv and _csv != "INVALID":
            d.climatisation_state = _csv
            # #1881 - keep the leaf's own capture time (recorded here, not in
            # first(), so an INVALID state never records one).
            _record("climatisation_state", _matched[0], ("climatisation_state",))
            if d.climatisation_active is None:
                # Scout 2026-09-25 (#1492, Touareg eHybrid) — a car can report
                # "error" here (paired with climatisation_state_error_code below);
                # an errored system is NOT actively climatising, so OFF and ERROR
                # are both non-active.
                d.climatisation_active = _csv not in ("OFF", "ERROR")
    # Scout 2026-09-25 (#1492) — why climatisation was triggered (e.g. "immediate").
    # Climate twin of charging_reason; self-contained enum-shortening like the
    # state above. Fill-if-empty.
    _clim_reason = first("climatisation_reason_trigger", "climatisation_reason")
    if isinstance(_clim_reason, str) and _clim_reason.strip() and d.climatisation_reason is None:
        _crv = _clim_reason.strip().upper().replace("CLIMATISATION_REASON_TRIGGER_", "").replace("CLIMATISATION_REASON_", "")
        if _crv and _crv != "INVALID":
            d.climatisation_reason = _crv
            _record(
                "climatisation_reason", _matched[0],
                ("climatisation_reason_trigger", "climatisation_reason"),
            )
    # Scout 2026-09-28 (#1603, VW Passat eTSI) — the modern portal also ships a
    # bare climate on/off flag `climacontrol` ("true"/"false"). Official dict
    # 993a7694 (type=boolean): "Heating in the vehicle is in the preheating
    # state (flag)" — i.e. climatisation is running, the same datum the
    # climatisation_active binary sensor already exposes. Fold it in as a coarse
    # FALLBACK: the richer climatisation_state enum above (and any brand-native
    # read) already sets climatisation_active, so guard fill-if-empty. Call
    # first() so the leaf is consumed/reclaimed from the Scout even when already
    # filled; list BOTH twins — a plain-dict scalar emits both spellings unlinked.
    _climactrl = first("eu_data_act.climacontrol", "climacontrol")
    if _climactrl is not None and d.climatisation_active is None:
        d.climatisation_active = str(_climactrl).strip().lower() in ("true", "1")

    # `in_cabin_temperature.temperature` — current interior temperature. The
    # companion `measurement_state` flags validity; skip an explicitly invalid
    # reading but accept when the flag is absent (not all reports carry it).
    # ENCODING (EU-DA data dict 74039fb6): raw 0..1460 = 0.1 °C with a -46
    # offset (0->-46 °C, 1460->100 °C), so °C = raw*0.1 - 46; raw 1461..2513 is
    # the 0.25 °F alternative (1461->-51 °F), converted to °C. The old
    # deci-Kelvin formula was wrong — it returned ~-205 °C for a normal 22 °C
    # cabin (whose encoded raw is 680).
    cabin_state = first("in_cabin_temperature.measurement_state")
    cabin_t = _to_float(first("in_cabin_temperature.temperature"))
    if cabin_t is not None and (
        cabin_state is None
        or str(cabin_state).lower()
        not in ("invalid", "error", "measurement_invalid", "not_available")
    ):
        if cabin_t <= 1460:
            _ct = round(cabin_t * 0.1 - 46.0, 1)
        else:
            _ct = round(((cabin_t - 1461) * 0.25 - 51.0 - 32.0) * 5.0 / 9.0, 1)
        # #465 (Schraube11) — the encoding floor is -46 °C, and a "no reading"
        # sentinel lands right at the bottom (raw ~21 → -43.9 °C, a value his
        # cabin never actually reaches and that never changed). Keep the reading
        # only when it is a physically plausible cabin temperature, so a stuck
        # bottom-of-range sentinel doesn't surface as a real -44 °C.
        if -40.0 <= _ct <= 90.0:
            d.cabin_temp = _ct

    # `battery_state_report.charge_target_time` — ISO-8601 ts the pack
    # reaches its charge target (charging analog of climatisation_ready_at).
    # The portal ships 1970-01-01T00:00:00Z for "no target"; keep only a real,
    # parseable ISO time, and let the second key win when the first is a dummy.
    for _ctt_key in ("battery_state_report.charge_target_time", "charge_target_time"):
        _ctt = _plausible_iso_ts(first(_ctt_key))
        if _ctt is not None:
            d.charge_target_time = _ctt
            break

    # `max_number_users` — vehicle-profile seat/account capacity (diagnostic).
    mnu = _to_int(first("max_number_users"))
    if mnu is not None:
        d.max_number_users = mnu

    _sec_rng_val, _sec_rng_src = first_src("cruising_range_secondary_engine")
    sec_rng = _to_int(_sec_rng_val)
    if sec_rng is not None:
        d.secondary_engine_range_km = sec_rng
        dist_src["secondary_engine_range_km"] = _sec_rng_src or ""

    _comb_val, _comb_src = first_src("cruising_range_combined", "totalRange_km")
    comb_rng = _to_int(_comb_val)
    if comb_rng is not None:
        d.total_range_km = comb_rng
        dist_src["total_range_km"] = _comb_src or ""

    _insp_val, _insp_src = first_src("inspectionDistance", "inspection_distance")
    insp = _to_int(_insp_val)
    if insp is not None and d.service_km is None:
        d.service_km = insp
        dist_src["service_km"] = _insp_src or ""

    # b5 — flat MQB maintenance intervals + lock + window-heating that the raw
    # field discovery surfaced in real Golf-class portal payloads. Mapping them
    # gives the portal channel real service/lock telemetry without the (OTP-bound)
    # vw.de channel.
    #
    # SELF-AUDIT (TommiG1 #39/#36): the portal reports the "until service"
    # interval with an INCONSISTENT sign. Most cars send it NEGATIVE (e.g. -155 =
    # "155 days remaining"), but some send it already POSITIVE (also remaining).
    # We used to negate UNCONDITIONALLY, which flipped the positive-sign cars to a
    # false "overdue". Normalise to a positive countdown by negating only the
    # negative-sign readings; a genuinely-overdue value is ambiguous across the
    # two conventions, so we surface the magnitude rather than a wrong sign.
    def _svc(v: int) -> int:
        return -v if v < 0 else v

    _svc_km_val, _svc_km_src = first_src(
        "maintenance_interval_distance_until_inspection")
    svc_km = _to_int(_svc_km_val)
    if svc_km is not None and d.service_km is None:
        d.service_km = _svc(svc_km)
        dist_src["service_km"] = _svc_km_src or ""
    svc_days = _to_int(first("maintenance_interval__time_until_inspection"))
    if svc_days is not None:
        if d.service_due_in_days is None:
            d.service_due_in_days = _svc(svc_days)
        # v2.15.13 — also feed the existing DATE sensor (``service_due_at``)
        # on the EU-Data-Act path. Until now the portal reader set only the
        # int day-counter, so portal users saw "in N days" but the absolute
        # "due on <date>" sensor stayed empty (brand-native paths populate it,
        # the portal path didn't). Store the raw int day-offset; sensor.py
        # native_value converts int→``date.today()+N`` (local midnight).
        if d.service_due_at is None:
            d.service_due_at = _svc(svc_days)
    # Scout #1430 (Škoda Octavia) — ``inspectionOilDistance`` is the Škoda
    # EU-portal leaf for the distance until the next oil service.
    _oil_km_val, _oil_km_src = first_src(
        "maintenance_interval_distance_until_oil_change",
        "inspectionOilDistance")
    oil_km = _to_int(_oil_km_val)
    if oil_km is not None and d.oil_service_km is None:
        d.oil_service_km = _svc(oil_km)
        dist_src["oil_service_km"] = _oil_km_src or ""
    oil_days = _to_int(first("maintenance_interval__time_until_oil_change"))
    if oil_days is not None:
        if d.oil_service_due_in_days is None:
            d.oil_service_due_in_days = _svc(oil_days)
        if d.oil_service_at is None:
            d.oil_service_at = _svc(oil_days)

    # ``lock_state`` is a CHARGING field and never decided the doors. Read and
    # discarded, not mapped.
    #
    # The official data dictionary puts it in cluster "All Data, **Charging**",
    # next to ``plug_lock_state`` (44534a85), ``charging_plug1_lock_state`` and
    # ``charging_plug2_lock_state``. Every field that genuinely describes a door
    # or a closure sits in "All Data, **Vehicle Access**" — all six
    # ``locked_state_*``, all ``safe_state_*``, all ``open_state_*``, and
    # ``flap_lock_state``. Cluster membership is the same argument the plug/flap
    # targets in models.py already turn on, so it decides this too.
    #
    # The data agrees. In the two portal payloads on record that carry BOTH
    # spellings, the string and the per-door enums disagree in OPPOSITE
    # directions — which is what two different subjects look like, not a
    # contradiction:
    #   locked_state_* = 2 (locked) with lock_state = "unlocked"
    #   locked_state_* = 3 (unlocked) with lock_state = "locked"   (#709)
    # And the observed value set is ``locked`` / ``unlocked`` / **``new``** —
    # "new" is not a state a door reports.
    #
    # What it actually names is NOT established: the dictionary says only
    # "Describes the lock state", and ``plug_lock_state`` exists separately, so
    # folding it into the plug would be a guess. We publish nothing rather than
    # guess, and keep consuming it so the Scout does not re-file a KNOWN
    # (catalogued) field on every poll — the #958/#969/#970 failure mode.
    #
    # ``central_lock_state`` is deliberately NOT consumed here any more: it
    # appears nowhere in the dictionary, so if a car ever sends it that is a
    # genuinely new field and the Scout should surface it for discovery.
    first("lock_state")

    whf = first("window_heating_state_front")
    if whf is not None and d.window_heating_front is None:
        d.window_heating_front = str(whf).lower() in ("on", "active", "true", "1")
    whr = first("window_heating_state_rear")
    if whr is not None and d.window_heating_back is None:
        d.window_heating_back = str(whr).lower() in ("on", "active", "true", "1")

    # ── b10 — portal long-tail (doors/windows/trip/maintenance) ─────────────
    # Enum families resolved from the official data dictionary:
    #   lock-state    2=locked / 3=unlocked
    #   open-state    2=open   / 3=closed   (doors, hood, tailgate)
    #   window-lifter 2=open   / 3=closed
    #   0=unsupported, 1=invalid → ignore. position fields are % open (0=closed).

    # doors_locked from the PER-DOOR lock states. This is the authoritative
    # signal on the portal's payload (the bare `locked` field is absent/stale —
    # it was wrongly reporting an unlocked car), so it OVERRIDES the block above.
    # Door order is load-bearing below: the aggregate's capture stamp breaks a
    # tie by this order, so front-left wins a tie rather than an alphabetical
    # accident.
    _lock_names = (
        "locked_state_front_left_door",
        "locked_state_front_right_door",
        "locked_state__rear_left_door",   # double underscore in spec
        "locked_state_rear_right_door",
    )
    _locks = [_to_int(first(n)) for n in _lock_names]
    _tail_lock = _to_int(first("locked_state_tailgate"))
    # #1950 (@Adcad1970, Audi A6 e-tron) — the tailgate is NOT a door. It used to
    # be folded into the aggregation below, which broke both ways on a delivery
    # that carried only ``locked_state_tailgate``: doors_locked became an exact
    # mirror of trunk_locked, and a locked tailgate asserted "doors locked" on no
    # door evidence at all. Same hazard the dotted-spelling note at the bare
    # ``locked`` read above already guards against, in the other dialect — and the
    # historical ``door_info.*`` path below already aggregates doors only. So the
    # door verdict comes from door fields, and the tailgate goes to trunk_locked
    # alone; a tailgate-only payload now leaves doors_locked unset (unknown)
    # rather than stating something no field reported.
    _lock_vals = [v for v in _locks if v in (2, 3)]
    if _lock_vals:
        d.doors_locked = all(v == 2 for v in _lock_vals)  # any unlocked → False
        # #1950 (@Adcad1970) — stamp the verdict with the OLDEST reporting
        # door's capture time. An aggregate is only as trustworthy as its
        # stalest member: if one leaf was captured two days ago, "all doors
        # locked" is two days old however fresh the other three are, and the
        # freshest member would advertise a confidence the verdict does not
        # have. Only when EVERY reporting door carries a stamp — a leaf that
        # reported without one would make the oldest-of-the-rest too new, and
        # borrowing a sibling's time is the mistake this whole area is being
        # corrected for. Recorded here, inside the assigning branch, so the
        # stamp can never attach to a doors_locked that came from the bare
        # ``locked`` read above or from another channel.
        _reporting = [n for n, v in zip(_lock_names, _locks) if v in (2, 3)]
        _stamps = [
            (ts, n)
            for n in _reporting
            if (ts := (field_ts or {}).get(n)) is not None
        ]
        if len(_stamps) == len(_reporting):
            _record("doors_locked", min(_stamps, key=lambda s: s[0])[1], tuple(_reporting))
    if _tail_lock in (2, 3) and d.trunk_locked is None:
        d.trunk_locked = _tail_lock == 2
        # Single field, so no policy question: the tailgate's own stamp IS the
        # verdict's stamp.
        _record("trunk_locked", "locked_state_tailgate", ("locked_state_tailgate",))
    # v2.17.5 — the boolean ``trunk.locked`` dialect (dotted spelling so it never
    # collides with the door's bare ``locked``). "true" = trunk locked.
    # Consumed whatever the companion says (see _STATE_COMPANION_CONTAINERS);
    # only BELIEVED when the container did not flag itself invalid.
    _trunk_l = first("trunk.locked", "trunk_locked")
    if _trunk_l is not None and "trunk" not in _distrusted and d.trunk_locked is None:
        d.trunk_locked = str(_trunk_l).strip().lower() in ("true", "locked", "1")

    # open-state → doors_individual (True == OPEN, matching the vw_eu polarity)
    for _slot, _name in (
        ("frontLeft", "open_state_front_left_door"),
        ("frontRight", "open_state_front_right_door"),
        ("rearLeft", "open_state_rear_left_door"),
        ("rearRight", "open_state_rear_right_door"),
    ):
        _ov = _to_int(first(_name))
        if _ov in (2, 3):
            d.doors_individual[_slot] = _ov == 2
    if d.doors_individual and d.doors_open is None:
        d.doors_open = any(d.doors_individual.values())
    _tail_open = _to_int(first("open_state_tailgate"))
    if _tail_open in (2, 3) and d.trunk_open is None:
        d.trunk_open = _tail_open == 2
    # #1293 (@MirkoKas, VW) — the boolean ``trunk.open`` dialect (dotted spelling,
    # exactly like ``trunk.locked`` above): "true" = trunk open. Distinct from the
    # numeric ``open_state_tailgate`` enum and the UUID fallback below — a VW
    # portal was sending only this dotted string, so trunk_open stayed unset. Use
    # the dotted key (never the bare ``open``) so it can't collide with a door.
    _trunk_o = first("trunk.open", "trunk_open")
    if _trunk_o is not None and "trunk" not in _distrusted and d.trunk_open is None:
        d.trunk_open = str(_trunk_o).strip().lower() in ("true", "open", "1")
    _bonnet_open = _to_int(first("open_state_front_engine_bonnet"))
    if _bonnet_open in (2, 3) and d.hood_open is None:
        d.hood_open = _bonnet_open == 2
    # Scout 2026-09-25 (#1446, VW T-Roc Cabriolet) — some cars report the hood as
    # a PERCENTAGE ("position_of_hood"; official dict: "position of the car hood
    # in percentage and (0) for closed") instead of the open_state_* enum above.
    # 0 = closed, any positive opening = open. Fill-if-empty, so the enum read (or
    # a brand-native value) still wins when present.
    _hood_pct = _to_float(first("position_of_hood"))
    if _hood_pct is not None and d.hood_open is None:
        d.hood_open = _hood_pct > 0
    # Scout 2026-09-25 (#1454, #1462–1489 flood) — the MEB portal ships a
    # speedometer calibration curve as a nested block:
    # ``setup_real_speed_ratios.speed_ratio_x<N>_y<N>.{physical_value_x,
    # physical_value_y, value_type}`` (~4 control points). It is real per-vehicle
    # data but a FIXED factory calibration, not a live reading — so, like the
    # is_set metadata above, it gets no entity. We bundle the whole curve into one
    # diagnostic field (kept in to_dict()/diagnostics, so nothing is hidden — the
    # no-suppression policy holds) and consume the qualified leaves so they stop
    # flooding the Scout. Only the fully-qualified paths are reclaimed; the generic
    # last-wins bare twins (``physical_value_x``/``_y``, ``value_type``) are left as
    # the deliberately-visible generic leaves (they are not reported by the Scout).
    _speed_ratios: dict[str, dict[str, str]] = {}
    for _srk, _srv in fields.items():
        if _srk.startswith("setup_real_speed_ratios.speed_ratio_"):
            used.add(_srk)
            _parts = _srk.split(".")
            if len(_parts) >= 3:
                _speed_ratios.setdefault(_parts[1], {})[_parts[2]] = _srv
    if _speed_ratios and not d.speed_ratio_calibration:
        d.speed_ratio_calibration = _speed_ratios
    # state_of_hood — separate source field, same enum family (dict: unsupported
    # 0 / invalid 1 / open 2 / closed 3). Fold into hood_open as a fallback when
    # the open_state_front_engine_bonnet channel is absent.
    _hood_state = _to_int(first("state_of_hood"))
    if _hood_state in (2, 3) and d.hood_open is None:
        d.hood_open = _hood_state == 2

    # v2.18.2 (#794/#807) — UUID-keyed opening fallbacks. The 15-min feed can
    # ship an opening state as a generic ``open`` boolean point carrying its
    # dictionary ``key`` UUID instead of the descriptive ``open_state_*`` enum
    # above; the flattener aliases those by UUID (see _MAPPED_UUIDS). Fold the
    # single-boolean openings into the existing entities only when the enum path
    # didn't fire. Booleans → no 0/1 sentinel rule.
    # These two carry the SAME container's reading as the dotted dialect above,
    # so the validity companion governs them too (Scout #1797).
    if d.trunk_open is None:
        _t_uuid = first("25ed3407-82de-353e-9f3e-f37952731932")  # trunk.open
        if _t_uuid is not None and "trunk" not in _distrusted:
            d.trunk_open = str(_t_uuid).strip().lower() in ("true", "1")
    # #2341 — the walker aliases generic "open" to the UUID but preserves
    # an explicitly qualified name. Both are known spellings of the hood field.
    _hood_uuid = first("8540dd41-556c-3e41-aea9-3e28f8d80a2a")
    _hood_dotted = first("enginehood.open")
    if d.hood_open is None and "enginehood" not in _distrusted:
        for _hood_value in (_hood_uuid, _hood_dotted):
            _hood_bool = str(_hood_value).strip().lower()
            if _hood_bool in ("true", "1", "false", "0"):
                d.hood_open = _hood_bool in ("true", "1")
                break
    if d.sunroof_open is None:
        _sr_uuid = first(
            "3d219e22-1311-3112-a9cc-f8db86a69a9f",  # sunrooffront.open
            "f5fa6f61-ea56-3be8-97e6-acc8543cc49e",  # "open" — sun roof opening status
        )
        if _sr_uuid is not None:
            d.sunroof_open = str(_sr_uuid).strip().lower() in ("true", "1")

    # window-lifter state → windows_individual (True == CLOSED, per the model
    # convention) + windows_open aggregate; position is % open.
    for _slot, _name in (
        ("frontLeft", "state_front_left_door_window_lifter"),
        ("frontRight", "state_front_right_door_window_lifter"),
        ("rearLeft", "state_rear_left_door_window_lifter"),
        ("rearRight", "state_rear_right_door_window_lifter"),
    ):
        _wv = _to_int(first(_name))
        if _wv in (2, 3):
            d.windows_individual[_slot] = _wv == 3
    if d.windows_individual and d.windows_open is None:
        d.windows_open = any(v is False for v in d.windows_individual.values())
    for _slot, _name in (
        ("frontLeft", "position_front_left_door_window_lifter"),
        ("frontRight", "position_front_right_door_window_lifter"),
        ("rearLeft", "position_rear_left_door_window_lifter"),
        ("rearRight", "position_rear_right_door_window_lifter"),
    ):
        _pv = _to_int(first(_name))
        if _pv is not None:
            d.windows_position[_slot] = _pv

    # v4.12.1 (#1780, @kmeinderink's Audi Q4 e-tron) — the ONE-TIME export's own
    # body-state dialect. The continuous feed sends numeric enums
    # (``open_state_*`` 2/3) and the dotted booleans above; the historical export
    # instead sends STRING enums under per-part containers. All of them are
    # catalogued, every one in the ``Historical Export`` cluster:
    #
    #   door_info.<pos>.door_status.value              OPEN / CLOSED
    #   door_info.<pos>.door_lock_status.value         LOCKED / UNLOCKED
    #   window_info.<pos>.window_status.value          OPEN / CLOSED
    #   window_info.<pos>.window_percentage_open.value 0..100  (unit % published)
    #   trunk_lid_info.trunk_lid_status.value          OPEN / CLOSED
    #   trunk_lid_info.trunk_lid_lock_status.value     LOCKED / UNLOCKED
    #   hood_info.hood_status.value                    OPEN / CLOSED
    #
    # The reporter's doors/windows/boot/bonnet entities sat at ``unknown`` while
    # his own downloaded export carried CLOSED and LOCKED for every one of them —
    # we simply never asked for these names. His feed does not carry them at all
    # (he checked the diagnostics and corrected his own report), so for this car
    # the export is the only source there is.
    #
    # Fill-if-empty throughout, per slot as well as per field, so a live feed
    # always wins and an older config dump can never overwrite a current reading.
    # ``hood_lock_status`` is deliberately NOT mapped: the model has no hood-lock
    # field, and parsing a value no entity renders would consume it and remove it
    # from Scout discovery for nothing.
    def _hist_state(raw: Any, true_token: str, false_token: str) -> bool | None:
        """One export status string → bool, or ``None`` for anything else.

        Only the two documented tokens are believed. The family also carries
        UNSUPPORTED / INVALID / UNKNOWN on cars that cannot report a part, and
        folding those into ``False`` would tell an owner the boot is shut when
        the car never said so.
        """
        if raw is None:
            return None
        tok = str(raw).strip().upper()
        # The historical export reports a locked door as LOCKED_SAFE (the
        # dead-locked state), not the plain LOCKED the live dialect uses. Both
        # mean "locked"; treating the safe variant as unknown left doors_locked
        # unset on a historical-only import (live EUDA supplies it separately).
        if tok == true_token or (true_token == "LOCKED" and tok == "LOCKED_SAFE"):
            return True
        if tok == false_token:
            return False
        return None

    _HIST_SLOTS = (
        ("frontLeft", "front_left"),
        ("frontRight", "front_right"),
        ("rearLeft", "rear_left"),
        ("rearRight", "rear_right"),
    )

    # doors — ``doors_individual`` holds True == OPEN.
    for _slot, _part in _HIST_SLOTS:
        if _slot in d.doors_individual:
            continue
        _hd = _hist_state(
            first(f"door_info.{_part}.door_status.value"), "OPEN", "CLOSED"
        )
        if _hd is not None:
            d.doors_individual[_slot] = _hd
    if d.doors_individual and d.doors_open is None:
        d.doors_open = any(d.doors_individual.values())

    # door locks — one unlocked door makes the car unlocked, same rule as the
    # per-door enum path above.
    _hist_locks = [
        _hist_state(
            first(f"door_info.{_part}.door_lock_status.value"),
            "LOCKED", "UNLOCKED",
        )
        for _slot, _part in _HIST_SLOTS
    ]
    _hist_lock_vals = [v for v in _hist_locks if v is not None]
    if _hist_lock_vals and d.doors_locked is None:
        d.doors_locked = all(_hist_lock_vals)

    # windows — NOTE the inverted convention: ``windows_individual`` holds
    # True == CLOSED (see the window-lifter loop above), while the export reports
    # openness. Getting this backwards would report every closed window as open.
    for _slot, _part in _HIST_SLOTS:
        if _slot in d.windows_individual:
            continue
        _hw = _hist_state(
            first(f"window_info.{_part}.window_status.value"), "OPEN", "CLOSED"
        )
        if _hw is not None:
            d.windows_individual[_slot] = not _hw
    if d.windows_individual and d.windows_open is None:
        d.windows_open = any(v is False for v in d.windows_individual.values())

    # window opening percentage — the catalogue publishes the unit as %, so this
    # needs no scale guess. 0 = closed.
    for _slot, _part in _HIST_SLOTS:
        if _slot in d.windows_position:
            continue
        _hp = _to_int(first(f"window_info.{_part}.window_percentage_open.value"))
        if _hp is not None and 0 <= _hp <= 100:
            d.windows_position[_slot] = _hp

    # boot and bonnet
    _ht = _hist_state(
        first("trunk_lid_info.trunk_lid_status.value"), "OPEN", "CLOSED"
    )
    if _ht is not None and d.trunk_open is None:
        d.trunk_open = _ht
    _htl = _hist_state(
        first("trunk_lid_info.trunk_lid_lock_status.value"), "LOCKED", "UNLOCKED"
    )
    if _htl is not None and d.trunk_locked is None:
        d.trunk_locked = _htl
    _hh = _hist_state(first("hood_info.hood_status.value"), "OPEN", "CLOSED")
    if _hh is not None and d.hood_open is None:
        d.hood_open = _hh

    # #1798/#1802 — trailer detection, straight from the hitch module. Two Audis
    # report it and both sample the NEGATIVE spelling, so the positive one is
    # inferred from the pair rather than observed. ``_hist_state`` is reused for
    # exactly the reason stated at its definition: only the two documented
    # tokens are believed, and an unrecognised value stays unknown instead of
    # becoming a confident "nothing hooked up" the car never claimed. People
    # automate on a trailer, so a wrong False here is worse than no reading.
    if d.trailer_connected is None:
        d.trailer_connected = _hist_state(
            first("AAG_Anhaenger_erkannt"),
            "ANHAENGER_ERKANNT",
            "KEIN_ANHAENGER_ERKANNT",
        )

    # trip statistics (short-term → last trip, long-term → lifetime). Units from
    # the dictionary: mileage km, travel_time min, speed km/h. Consumption fields
    # (l/1000km, kWh/1000km) are deferred — current values look like sentinels;
    # they stay Scout-visible for a live A/B before we trust the scale.
    #
    # v4.10.0 — ``>= 0`` on the members that CANNOT be negative (a driven
    # distance, a travel time, an average speed). The three trip-odometer
    # endpoints further down already screen negatives; these did not, so a
    # garbage reading reached a DISTANCE/DURATION sensor and its long-term
    # statistics. Decided per field, not per prefix: the maintenance countdowns
    # in this same family are documented as going negative on purpose ("if this
    # limit was exceeded, this value indicates the distance that has been driven
    # since then") and are normalised by ``_svc`` instead — a blanket guard
    # would have turned a legitimately-overdue service into no reading at all.
    _st_dist_val, _st_dist_src = first_src("short_term_data_mileage")
    _st_dist = _to_float(_st_dist_val)
    if _st_dist is not None and _st_dist >= 0 and d.last_trip_distance_km is None:
        d.last_trip_distance_km = _st_dist
        dist_src["last_trip_distance_km"] = _st_dist_src or ""
    _st_time = _to_int(first("short_term_data_travel_time"))
    if _st_time is not None and _st_time >= 0 and d.last_trip_duration_min is None:
        d.last_trip_duration_min = _st_time
    _lt_speed = _to_float(first("long_term_data_average_speed"))
    if _lt_speed is not None and _lt_speed >= 0:
        d.lifetime_avg_speed_kmh = _lt_speed
    _lt_time = _to_int(first("long_term_data_travel_time"))
    if _lt_time is not None and _lt_time >= 0:
        d.lifetime_travel_time_min = _lt_time

    # maintenance — warning flags (1 == active) + average monthly mileage
    _oilw = _to_int(first("maintenance_interval_oil_change_warning"))
    if _oilw is not None and d.warning_oil is None:
        d.warning_oil = _oilw == 1
    _insw = _to_int(first("maintenance_interval_inspection_warning"))
    if _insw is not None:
        d.warning_inspection = _insw == 1
    _mm_val, _mm_src = first_src("maintenance_interval_monthly_mileage")
    _mm = _to_int(_mm_val)
    # "Indicates the distance driven monthly in kilometer" — a driven distance
    # despite the maintenance_interval_ prefix, so it gets the non-negative
    # guard while its countdown siblings above deliberately do not.
    if _mm is not None and _mm >= 0:
        d.monthly_mileage_km = _mm
        dist_src["monthly_mileage_km"] = _mm_src or ""

    # remaining times (minutes)
    _rcl = _dur_to_min(first("remaining_climatisation_time", "remaining_climate_time"))
    if _rcl is not None and d.climate_remaining_time_min is None:
        d.climate_remaining_time_min = _rcl
    # v2.15.1 — battery_state_report.remaining_charging_time_complete is the
    # preferred source; it joins this EXISTING chain ahead of the bare
    # remaining_charging_time. Single assignment — do not add a second line.
    _rch = _dur_to_min(first(
        "battery_state_report.remaining_charging_time_complete",
        "remaining_charging_time_complete",
        "remaining_charging_time",
    ))
    if _rch is not None and d.remaining_charge_time_min is None:
        d.remaining_charge_time_min = _rch
    # #1202 (CUPRA Raval) — SEAT/CUPRA dialect: remaining_time_finished is a
    # value+unit pair (TIME_UNIT_* enum) for the time until charging completes.
    # Consume BOTH leaves unconditionally (so they leave raw_unmapped / the Scout
    # even when a canonical source already set the value), but only USE it as a
    # LAST fallback so it never out-competes a real remaining_charging_time.
    _rtf_val = first("remaining_time_finished.remaining_time_finished_value")
    _rtf_unit = first("remaining_time_finished.remaining_time_finished_unit")
    if d.remaining_charge_time_min is None:
        _rtf = _finished_time_to_min(_rtf_val, _rtf_unit)
        if _rtf is not None:
            d.remaining_charge_time_min = _rtf

    # b1/A2 — distance-unit conversion. UK/US cars report distances in miles
    # plus a companion unit field; our sensors are km-typed, so convert once
    # here (km cars hit the no-op branch). Post-process so the individual field
    # mappings above stay untouched.
    #
    # v4.10.0 — per SOURCE LEAF, not per attribute. The companion field says
    # what unit the car DISPLAYS, and only the data points that ship a unit
    # companion of their own actually follow it; the rest of the portal's
    # distances declare a fixed km in the catalogue and arrive in km whatever
    # the car's display is set to. Scaling those was a 1.6x error on every
    # UK/US car — on the service interval, the oil interval, the monthly
    # average, the last-trip distance and, when a car ships the
    # ``cruising_range_*`` dialect, on the ranges as well. Each of these
    # attributes can be filled from EITHER kind of leaf, so the decision cannot
    # be made from the attribute name: ``dist_src`` carries the leaf that
    # actually filled it (recorded at the assignment), and a leaf in
    # ``_FIXED_KM_LEAVES`` is never scaled. An unknown source still scales,
    # which keeps the legacy/flat dialects (``range``, ``primaryEngineRange``,
    # ``totalRange_km``, the odometer family) behaving exactly as before —
    # those are the payloads the conversion was originally grounded on.
    #
    # NOTE on position: this loop runs in the MIDDLE of the mapper, so distance
    # mappings further down (the instrument-cluster DID block) were never
    # scaled at all. That stays as it is — moving the loop to the end would
    # start scaling values nobody has evidence about — but it does mean a new
    # distance mapping added BELOW this point silently opts out. Add it above,
    # or record its source leaf.
    # #1960 (revised after @cookp0) — the per-point cruising-range ``.unit``
    # companion reports the unit the car DISPLAYS, not the unit of the feed value.
    # His Audi Q4 e-tron (EU portal) ships ``estimatedcruisingrangeprimary.unit =
    # MILES`` while delivering the odometer and range in kilometres, so treating it
    # as a car-wide miles trigger multiplied a correct km odometer by 1.60934 (a
    # ~1.6x error) — a regression introduced in 5.3.0, where this ``or`` branch was
    # added. We still CONSUME the companion so the Scout stops re-filing it, but it
    # no longer drives conversion; only the global ``mileage.unit`` / ``range.unit``
    # / ``distance.unit`` companions do, as before 5.3.0. A car that ships only this
    # companion AND genuinely delivers miles values would need its own signal — none
    # is confirmed, and the display-preference case that IS confirmed must win.
    first("estimatedcruisingrangeprimary.unit", "estimatedcruisingrangesecondary.unit")
    if _is_miles(first("mileage.unit", "range.unit", "distance_unit", "distanceUnit")):
        for _attr in ("odometer_km", "range_km", "electric_range_km",
                      "combustion_range_km", "secondary_engine_range_km",
                      "total_range_km", "service_km", "oil_service_km",
                      "monthly_mileage_km", "last_trip_distance_km"):
            if dist_src.get(_attr) in _FIXED_KM_LEAVES:
                continue
            _val = getattr(d, _attr)
            if _val is not None:
                setattr(d, _attr, round(_val * 1.60934))

    # ── v2.15.1 — 2.15.0 plan: EU Data Act MAP-INTO-EXISTING + NEW fields ────
    # All additive and guarded; every existing mapping above is untouched.

    # charge_mode_selection_options (7 bools) → available_charge_modes labels.
    # Collapses to ONE list attribute (no per-flag entity). De-duplicated.
    for _opt, _label in _CHARGE_MODE_SUPPORT_LABELS:
        _mode_flag = first(
            f"charge_mode_selection_options.{_opt}",
            f"charge_mode_selection_options_{_opt}",
            _opt,
        )
        if (
            _mode_flag is not None
            and str(_mode_flag).lower() in ("true", "1", "set", "on", "yes")
            and _label not in d.available_charge_modes
        ):
            d.available_charge_modes.append(_label)

    # charge_type → charging_type (_shorten_enum, CHARGE_TYPE_ prefix added).
    # #1104 (Lagaff86) — screen the no-reading sentinel: an end-of-charge
    # CHARGE_TYPE_INVALID would otherwise reach Recorder as if it were a real
    # charging type and paint "invalid" history bands. Uses the SHARED sentinel
    # helper so the portal, the CARIAD BFF (vw_eu/Audi), Škoda and SEAT/CUPRA
    # all screen the same tokens — the first fix only covered this one path and
    # the reporter's Audi, which reads via the BFF, still leaked.
    _ctype = drop_charge_sentinel(
        first("charging_state_report.charge_type", "charge_type", "chargeType")
    )
    if _ctype is not None:
        _ctype_short = drop_charge_sentinel(_shorten_enum(_ctype))
        if _ctype_short is not None:
            d.charging_type = _ctype_short

    # charging_mode → charging_preferred_mode (guard is None so a BFF value
    # is never clobbered). #764 — drop the portal 'invalid'/etc. junk sentinels
    # the same way the plug-state strings do, so the literal 'invalid' never
    # surfaces as the preferred charging mode.
    _cmode = first("charging_mode", "chargingMode")
    if (
        _cmode is not None
        and d.charging_preferred_mode is None
        and str(_cmode).strip().lower() not in _CHARGE_STATE_JUNK
    ):
        d.charging_preferred_mode = _shorten_enum(_cmode)

    # #1020 — HV-battery calibration notifications. Every one of these is an
    # enum that VW's own data dictionary names and describes, so nothing is
    # inferred here: the car flags that a calibration is needed, asks (then
    # escalates twice), names the method it wants, and reports a failure with a
    # reason. Stored shortened for display, like the other enum states.
    for _cal_key, _cal_attr in (
        ("calibration_need_detected", "calibration_need_detected"),
        ("calibration_requests.calibration_request_initial",
         "calibration_request_initial"),
        ("calibration_requests.calibration_request_escalation_1",
         "calibration_request_escalation_1"),
        ("calibration_requests.calibration_request_escalation_2",
         "calibration_request_escalation_2"),
        ("calibration_request_method", "calibration_request_method"),
        ("calibration_failure", "calibration_failure"),
        ("calibration_failure_reason", "calibration_failure_reason"),
    ):
        _bare = _cal_key.rsplit(".", 1)[-1]
        _cal_val = first(_cal_key, _bare)
        if _cal_val and getattr(d, _cal_attr) is None:
            setattr(d, _cal_attr, _shorten_enum(_cal_val))

    # battery_care_mode.charge_bcam_threshold → battery_care_target_soc_pct.
    _bcam = _to_int(first("battery_care_mode.charge_bcam_threshold",
                          "charge_bcam_threshold"))
    if _bcam is not None:
        d.battery_care_target_soc_pct = _bcam
        # Some cars (the Audi Q4 e-tron is the known one) ship this threshold
        # and no settings.target_soc at all, so the headline charge-target
        # sensor was never created for them even though the car does have a
        # ceiling. When battery care is the only limit reported, it IS the
        # effective charge target, so fill the gap with it. Gap-fill only: an
        # explicit target_soc above always wins, and the battery-care value
        # stays available in its own sensor either way.
        if d.target_soc is None:
            d.target_soc = _bcam

    # energy_contents.{current,maximal}_energy_content.physical_value gated on
    # the companion value_type being valid.
    def _value_type_ok(*names: str) -> bool:
        vt = first(*names)
        # Companion is consumed (so it leaves raw_unmapped_fields) but only
        # gates: an explicit "invalid"/"error"/"0" token blocks the value.
        if vt is None:
            return True  # no gate present → don't block a real reading
        return str(vt).strip().lower() not in ("invalid", "error", "0", "false")

    # v2.24.2 (#963) — CALL ORDER MATTERS at every use site below. Consuming the
    # companion is a side effect of this helper, so it has to be the LEFT operand:
    # written as ``value is not None and _value_type_ok(...)`` Python short-circuits
    # whenever the physical value is absent, the companion is never consumed, and
    # the Scout re-reports the same value_type row on every poll forever. Cars that
    # ship the companion without the reading are exactly the ones that hit this, so
    # those owners get the report every poll and can never act on it.

    # physical_value is reported in 0.1-kWh units (100 Wh), so divide by 10 to
    # get kWh — e.g. raw 756 → 75.6 kWh, 461 → 46.1 kWh (#534, ID.4 2024).
    _cur_names = (
        "energy_contents.current_energy_content.physical_value",
        "current_energy_content.physical_value",
    )
    _cur_raw, _cur_src = first_src(*_cur_names)
    _cur_kwh = _to_float(_cur_raw)
    if _value_type_ok(
        "energy_contents.current_energy_content.value_type",
        "current_energy_content.value_type",
    ) and _cur_kwh is not None:
        d.battery_available_kwh = _cur_kwh / 10.0
        # #2096 — only after the value_type gate accepted the value, and only
        # an own time (see _OWN_STAMP_ONLY_TARGETS).
        _record("battery_available_kwh", _cur_src, _cur_names)
    _max_kwh = _to_float(first(
        "energy_contents.maximal_energy_content.physical_value",
        "maximal_energy_content.physical_value",
    ))
    if _value_type_ok(
        "energy_contents.maximal_energy_content.value_type",
        "maximal_energy_content.value_type",
    ) and _max_kwh is not None:
        d.battery_cap_kwh = _max_kwh / 10.0

    # Trip consumption averages (l/1000km → l/100km, kWh/1000km → kWh/100km).
    # Guard is None so we don't overwrite a value the structured path set.
    #
    # v4.10.0 — the FUEL and GAS averages get a non-negative guard (you cannot
    # un-burn petrol), the ELECTRIC and AUX ones deliberately do NOT: those are
    # net-energy figures, and a trip that recuperates more than it draws is a
    # real thing on a downhill run, so a negative reading there may be the
    # truth. Same reasoning keeps the recuperation averages further down
    # unguarded. If you are here to "fix the inconsistency", this is the
    # inconsistency, on purpose.
    _stf = _to_float(first("short_term_data_average_fuel_consumption"))
    if _stf is not None and _stf >= 0 and d.last_trip_avg_fuel_consumption_l_100km is None:
        d.last_trip_avg_fuel_consumption_l_100km = _stf / 10
    _ste = _to_float(first("short_term_data_average_electr_engine_consumption"))
    if _ste is not None and d.last_trip_avg_electric_consumption_kwh_100km is None:
        d.last_trip_avg_electric_consumption_kwh_100km = _ste / 10
    _ltf = _to_float(first("long_term_data_average_fuel_consumption"))
    if _ltf is not None and _ltf >= 0 and d.lifetime_avg_fuel_consumption_l_100km is None:
        d.lifetime_avg_fuel_consumption_l_100km = _ltf / 10
    _lte = _to_float(first("long_term_data_average_electr_engine_consumption"))
    if _lte is not None and d.lifetime_avg_electric_consumption_kwh_100km is None:
        d.lifetime_avg_electric_consumption_kwh_100km = _lte / 10

    # v2.15.3 (#517) — auxiliary-consumer + gas consumption averages.
    # Dict units: aux = "kwH/1000km", gas = "kg/1000km" → /10 for per-100km.
    _ltaux = _to_float(first("long_term_data_average_aux_consumer_consumption"))
    if _ltaux is not None and d.lifetime_avg_aux_consumption_kwh_100km is None:
        d.lifetime_avg_aux_consumption_kwh_100km = _ltaux / 10
    _staux = _to_float(first("short_term_data_average_aux_consumer_consumption"))
    if _staux is not None and d.last_trip_avg_aux_consumption_kwh_100km is None:
        d.last_trip_avg_aux_consumption_kwh_100km = _staux / 10
    _ltgas = _to_float(first("long_term_data_average_gas_consumption"))
    if _ltgas is not None and _ltgas >= 0 and d.lifetime_avg_gas_consumption_kg_100km is None:
        d.lifetime_avg_gas_consumption_kg_100km = _ltgas / 10
    _stgas = _to_float(first("short_term_data_average_gas_consumption"))
    if _stgas is not None and _stgas >= 0 and d.last_trip_avg_gas_consumption_kg_100km is None:
        d.last_trip_avg_gas_consumption_kg_100km = _stgas / 10

    # v2.15.3 (#517) — long-term range-gain + zero-emission distance. Dict unit
    # for both is "100m" (i.e. 0.1 km steps) → multiply by 0.1 for km.
    _ltrg = _to_float(first("long_term_data_range_gain_distance"))
    if _ltrg is not None and _ltrg >= 0 and d.lifetime_range_gain_km is None:
        d.lifetime_range_gain_km = _ltrg * 0.1
    _strg = _to_float(first("short_term_data_range_gain_distance"))
    if _strg is not None and _strg >= 0 and d.last_trip_range_gain_km is None:
        d.last_trip_range_gain_km = _strg * 0.1
    _ltze = _to_float(first("long_term_data_zero_emission_distance"))
    if _ltze is not None and _ltze >= 0 and d.lifetime_zero_emission_km is None:
        d.lifetime_zero_emission_km = _ltze * 0.1
    _stze = _to_float(first("short_term_data_zero_emission_distance"))
    if _stze is not None and _stze >= 0 and d.last_trip_zero_emission_km is None:
        d.last_trip_zero_emission_km = _stze * 0.1

    # v2.15.3 (#517) — trigger info about the last battery-charger update
    # (string enum, e.g. "other"). Shorten any verbose prefix. LOW value but
    # dict-confirmed; disabled-by-default at the entity layer.
    _bcut = first("last_battery_charger_update_trigger")
    if _bcut is not None and d.charger_update_trigger is None:
        d.charger_update_trigger = _shorten_enum(_bcut)
    # v2.16.2 (#636) — report-delivery trigger enum (ROA/ICL/USM/ICL_REMOTE/
    # ROA_REMOTE, "Trigger of the call service"). dict-confirmed, LOW; fail-soft
    # (only mapped when first() finds it), disabled-by-default at the entity.
    _trig = first("trigger_type")
    if _trig is not None and d.report_trigger is None:
        d.report_trigger = _shorten_enum(_trig)
    # v4.10.0 (#1637 and 21 more Scouts in two days) — the snapshot envelope's own
    # ``trigger`` leaf. Grounded against the official V6.0 field catalogue from
    # #923: it lists 6610 data points, ``trigger_type`` among them ("Trigger of
    # the call service": ROA/ICL/USM/…) and ``trigger`` NOWHERE. So this is the
    # delivery wrapper's marker, not a vehicle data point, and it does NOT belong
    # in report_trigger above — the vocabularies are disjoint (every sample to
    # date is TRIGGER_NO_REASON, i.e. the periodic feed had no specific reason).
    # It gets its own diagnostic field rather than being suppressed, so a car
    # that one day ships a REAL trigger surfaces it instead of us having hidden
    # the leaf. Both spellings are listed because the flattener emits the
    # eu_data_act-prefixed path AND the bare leaf; naming only one of them leaves
    # the twin in raw_unmapped_fields and the Scout keeps re-filing it.
    _ptrig = first("eu_data_act.trigger", "trigger")
    if _ptrig is not None and d.portal_delivery_trigger is None:
        d.portal_delivery_trigger = _shorten_enum(_ptrig)
    # NOTE: scope_potential_total (PPE-only, opaque) and echo (constant
    # heartbeat token) are intentionally NOT mapped — they stay Scout-visible
    # in raw_unmapped_fields (no first() call → no false signal).

    # v2.15.5 (#541) — V2G / bidirectional-charging charge-level limits. Dict
    # type=number, unit=null; description "Additional SOC range for
    # bidirectional charging" → percent. Upper / lower bidi charge-level limit.
    # first() drops the uint16 65535 sentinel; container + bare spellings tried.
    # (#541 reported only the two bidi_*_Soc limits; the V2G usage accounting
    # below arrived with #981.)
    _bidi_max = _to_int(first(
        "bidirectional_charging_mode.bidi_max_Soc", "bidi_max_Soc"))
    if _bidi_max is not None and d.bidi_max_charge_level_pct is None:
        d.bidi_max_charge_level_pct = _bidi_max
    _bidi_min = _to_int(first(
        "bidirectional_charging_mode.bidi_min_Soc", "bidi_min_Soc"))
    if _bidi_min is not None and d.bidi_min_charge_level_pct is None:
        d.bidi_min_charge_level_pct = _bidi_min

    # v2.26.0 (#981) — the rest of the bidirectional_charging_mode.* V2G usage
    # accounting + limits. dict type=number, unit=null → mapped UNITLESS. Each is
    # container + bare spelled, first() drops the uint16/int32 sentinels. Note
    # the portal's mixed-case ``quota_Threshold`` spelling (as shipped).
    for _src, _attr, _coerce in (
        ("amount_of_energy", "bidi_energy_used", _to_float),
        ("amount_of_energy_threshold", "bidi_energy_used_threshold", _to_float),
        ("numbers_of_cycles", "bidi_cycles", _to_int),
        ("numbers_of_cycles_threshold", "bidi_cycles_threshold", _to_int),
        ("operating_hours", "bidi_operating_hours", _to_float),
        ("operating_hours_threshold", "bidi_operating_hours_threshold", _to_float),
        ("quota", "bidi_quota", _to_float),
        ("quota_Threshold", "bidi_quota_threshold", _to_float),
    ):
        _val = _coerce(first(f"bidirectional_charging_mode.{_src}", _src))
        if _val is not None and getattr(d, _attr) is None:
            setattr(d, _attr, _val)

    # Unreleased (Scout #938/#947) — battery charging care mode (BCAM) score and
    # its threshold. Dict-confirmed type=number with unit=null (dict UUIDs
    # d3df7f3d / 2a12f8e6), so both stay UNITLESS with no device_class. Container
    # + bare spellings tried, mirroring the bidi pair above; first() drops the
    # uint16/int32 sentinels. The rest of the battery_care_mode.* family
    # (charge_bcam_threshold) stays Scout-visible; bcam_notification is
    # mapped just below (#1444).
    #
    # All three name the eu_data_act.-prefixed spelling FIRST. Verified by
    # running the walker on this payload: it emits
    # ``eu_data_act.battery_care_mode.<leaf>`` + the bare ``<leaf>`` and
    # records NO synonym pair for this node shape, so first()'s collapse has
    # nothing to work from unless the qualified name is listed explicitly.
    # Without it the qualified twin stayed unconsumed and the Scout re-filed
    # the leaf on every poll — which is what #1444 was.
    #
    # BOTH prefixed shapes are listed because the same datum arrives nested
    # on some cars and flat on others: nested gives
    # ``eu_data_act.battery_care_mode.<leaf>``, flat gives
    # ``eu_data_act.<leaf>``. Naming only one leaves the other re-flooding
    # for half the fleet.
    _bcam_score = _to_float(first(
        "eu_data_act.battery_care_mode.bcam_score",
        "eu_data_act.bcam_score",
        "battery_care_mode.bcam_score", "bcam_score"))
    if _bcam_score is not None and d.battery_care_score is None:
        d.battery_care_score = _bcam_score
    _bcam_thr = _to_float(first(
        "eu_data_act.battery_care_mode.bcam_score_threshold",
        "eu_data_act.bcam_score_threshold",
        "battery_care_mode.bcam_score_threshold", "bcam_score_threshold"))
    if _bcam_thr is not None and d.battery_care_score_threshold is None:
        d.battery_care_score_threshold = _bcam_thr
    # v4.10.0 (#1444, @josie127-neu) — the notification leaf the comment above
    # used to list as deliberately held. The official V6.0 catalogue documents
    # its enum, so there is nothing left to guess, and holding it meant the
    # Scout re-filed it on every poll. INVALID is the family's "no notification"
    # sentinel and is dropped to None rather than shown as a state.
    _bcam_note = first(
        "eu_data_act.battery_care_mode.bcam_notification",
        "eu_data_act.bcam_notification",
        "battery_care_mode.bcam_notification", "bcam_notification")
    if isinstance(_bcam_note, str) and _bcam_note.strip():
        _bn = _shorten_enum(_bcam_note.strip())
        if _bn and _bn.upper() != "INVALID" and d.battery_care_notification is None:
            d.battery_care_notification = _bn

    # v2.15.3 (#518) — EU-Data-Act charging-detail string family. All
    # dict-confirmed type=string with no enum list in the dictionary (the enum
    # tokens are only observed from samples: connected/disconnected, locked/
    # unlocked, initializing/notAvailable, …). We map each via first() with
    # _shorten_enum() for display consistency and store the lowercased junk
    # sentinels as None so single-port cars don't get a dead "invalid" entity.
    # NEVER suppressed at the field layer — two-port cars (plug2) exist and the
    # field is always defined; only this car's junk samples are skipped.
    def _charge_str(*names: str) -> str | None:
        raw = first(*names)
        if raw is None:
            return None
        # junk sentinels for these state strings (no active session / single-
        # port car / infra not yet up). Skip → field stays None (no phantom
        # entity) but the raw key is still consumed for discovery hygiene.
        if str(raw).strip().lower() in _CHARGE_STATE_JUNK:
            return None
        return _shorten_enum(raw)

    _atsoc = _charge_str("active_target_soc")
    if _atsoc is not None and d.active_target_soc is None:
        d.active_target_soc = _atsoc
    _ctd = _charge_str("charge_time_display")
    if _ctd is not None and d.charge_time_display is None:
        d.charge_time_display = _ctd

    _p1fl = _charge_str("charging_plug1_flap_lock_state")
    if _p1fl is not None and d.charging_plug1_flap_lock_state is None:
        d.charging_plug1_flap_lock_state = _p1fl
    _p1f = _charge_str("charging_plug1_flap_state")
    if _p1f is not None and d.charging_plug1_flap_state is None:
        d.charging_plug1_flap_state = _p1f
    _p1i = _charge_str("charging_plug1_infrastructure_state")
    if _p1i is not None and d.charging_plug1_infrastructure_state is None:
        d.charging_plug1_infrastructure_state = _p1i
    _p1l = _charge_str("charging_plug1_lock_state")
    if _p1l is not None and d.charging_plug1_lock_state is None:
        d.charging_plug1_lock_state = _p1l

    _p2c = _charge_str("charging_plug2_connectionstate")
    if _p2c is not None and d.charging_plug2_connectionstate is None:
        d.charging_plug2_connectionstate = _p2c
    _p2fl = _charge_str("charging_plug2_flap_lock_state")
    if _p2fl is not None and d.charging_plug2_flap_lock_state is None:
        d.charging_plug2_flap_lock_state = _p2fl
    _p2f = _charge_str("charging_plug2_flap_state")
    if _p2f is not None and d.charging_plug2_flap_state is None:
        d.charging_plug2_flap_state = _p2f
    _p2i = _charge_str("charging_plug2_infrastructure_state")
    if _p2i is not None and d.charging_plug2_infrastructure_state is None:
        d.charging_plug2_infrastructure_state = _p2i
    _p2l = _charge_str("charging_plug2_lock_state")
    if _p2l is not None and d.charging_plug2_lock_state is None:
        d.charging_plug2_lock_state = _p2l

    # v4.7.10 (#1413, Audi e-tron GT hietaki) — single-charge-port cars ship the
    # flap/plug states as BARE leaves (no charging_plug1_/plug2_ prefix): dict
    # UUIDs a0736cf5 flap_state, 68a41ffa flap_lock_state, 42c4a3cf
    # flap_error_state (all cluster Vehicle Access), 44534a85 plug_lock_state
    # (Charging). Only the prefixed variants were wired above, so these
    # re-reported to the Scout every poll. Map to their OWN targets, never
    # folding into plug1 (a two-port car sends both; the flap_* leaves also exist
    # on combustion tank-flap cars). Guarded on None so a prefixed reading wins.
    _fs = _charge_str("flap_state")
    if _fs is not None and d.flap_state is None:
        d.flap_state = _fs
    _fls = _charge_str("flap_lock_state")
    if _fls is not None and d.flap_lock_state is None:
        d.flap_lock_state = _fls
    _fes = _charge_str("flap_error_state")
    if _fes is not None and d.flap_error_state is None:
        d.flap_error_state = _fes
    _pls = _charge_str("plug_lock_state")
    if _pls is not None and d.plug_lock_state is None:
        d.plug_lock_state = _pls

    # parking_light_left / _right → aggregate parking_light + per-side fields.
    # #1780 — the one-time export spells these per side under its own container
    # and sends ON / OFF, which ``_truthy_light`` below already reads correctly.
    #
    # #2174 — maintainer's decision of 2026-12-01 (reverses the #1949 reading of
    # the plain portal booleans). An Audi Q4 sends parking_light_left / _right
    # as ``true`` while the lights are off (raw delivery checked against the car
    # by the reporter). A plain true/false is therefore not read: where the light
    # would come only from it, the three fields stay None. The enum
    # (parking_lights_info.*_status.value) and the export dialect's ON / OFF
    # under the same plain name (#1780) are not booleans and still fill them.
    # The suppressed names are still consumed by first() so the Scout does not
    # re-file them on every poll.
    def _light_side(
        enum_name: str, plain: str, nested: str,
    ) -> str | None:
        """The usable raw value for one side; a plain true/false gives None."""
        kept = first(enum_name)
        plain_val = first(plain, nested)
        if kept is not None:
            return kept
        if plain_val is not None and str(plain_val).strip().lower() in (
            "true", "false",
        ):
            return None
        return plain_val

    _pll = _light_side(
        "parking_lights_info.left_status.value",
        "parking_light_left", "parkinglightstate.parking_light_left",
    )
    _plr = _light_side(
        "parking_lights_info.right_status.value",
        "parking_light_right", "parkinglightstate.parking_light_right",
    )

    def _truthy_light(raw: str | None) -> bool | None:
        if raw is None:
            return None
        return str(raw).lower() in ("true", "1", "on")

    _pll_b = _truthy_light(_pll)
    _plr_b = _truthy_light(_plr)
    if _pll_b is not None:
        d.parking_light_left = _pll_b
    if _plr_b is not None:
        d.parking_light_right = _plr_b
    # v2.17.5 — parkinglightstate.is_set: some dialects send only this flag and
    # not the per-side lights above (mirrors the parking_brake.is_set precedent).
    #
    # v2.24.1 — ORDER FIX. ``is_set`` says "this container was populated", not
    # "the light is on", so it must never outrank a real reading. It used to be
    # evaluated FIRST, so a car sending is_set=true together with both per-side
    # lights explicitly off came out as "parking light on", and the per-side
    # branch below could no longer correct it because parking_light was no
    # longer None. Real per-side values now win; the flag survives only as the
    # fallback for dialects that send nothing else.
    _pls = first("parkinglightstate.is_set", "parkinglightstate_is_set")
    if d.parking_light is None:
        if _pll_b is not None or _plr_b is not None:
            d.parking_light = bool(_pll_b) or bool(_plr_b)
        elif _pls is not None:
            d.parking_light = str(_pls).strip().lower() in ("true", "1", "set")

    # Capture timestamp → last_seen_at. epoch-seconds→ISO-8601 UTC; ISO
    # passthrough. (_dataset_captured_ts already reads these for freshness —
    # surfacing is additive.)
    # v2.18.0 — the dotted spellings are listed alongside the bare ones. The
    # walker emits BOTH for a nested field, and first() only reclaims the
    # spellings it was told about: with bare-only names the dotted twin was
    # never marked used, so it resurfaced as a "new field" on every single
    # poll. That is what put profile_state_report.car_captured_time in front
    # of a reporter (#790) for a field we have read since v2.15.1.
    # #1218 (Lagaff86) — anchor on the FRESHEST capture instant present, not the
    # first name in this list. A mixed-capture export carries a fresh
    # car_captured_time next to a stale car_captured_utc_timestamp; first() latched
    # the stale one and reported the feed ~91 h old while same-day captures were
    # right there. freshest_by_value() takes the newest value (same log-reordering
    # quirk family as the #465 SoC work).
    _cap = freshest_by_value(
        "car_captured_utc_timestamp", "car_captured_time", "instrument_cluster_time",
        "profile_state_report.car_captured_utc_timestamp",
        "profile_state_report.car_captured_time",
        "profile_state_report.instrument_cluster_time",
    )
    # v4.10.0 (#1688, @Datendieb) — the car's own capture field can be FROZEN
    # while every data point in the same file is minutes old. His portal file
    # carries each point at 16:59/17:00 and the car's own field at 09:49 five
    # days earlier, so anchoring on the car's field reported "105 hours old" on
    # fresh data, and the one-directional b2 rule only cleared it for the single
    # poll in which a reading happened to change. When the newest GENUINE
    # per-point capture is newer than the car's own field, the car's field is
    # demonstrably not a freshness source for this snapshot: anchor on the data
    # instead, preferring the odometer's own point (so #529 still holds — the
    # anchor never runs ahead of the reading it describes).
    _newest_point = max(field_ts.values()) if field_ts else None
    # The odometer's own capture time, resolved through the leaf the odometer
    # was ACTUALLY read from rather than through a guessed name list. The first
    # version of this branch (and the #529 cap below, which it borrowed the list
    # from) matched four hardcoded names — but the odometer also resolves from
    # two opaque UUID leaves, and on such a car the list finds nothing. That
    # mattered: falling back to the newest point would put the anchor ahead of
    # the mileage it describes, the exact #529 failure this branch claims to
    # avoid. ``dist_src`` already records the matched leaf, so use it.
    _odo_leaf = dist_src.get("odometer_km") or ""
    _odo_point = (field_ts or {}).get(_odo_leaf) if _odo_leaf else None
    _cap_ts_for_staleness = _parse_ts(_cap) if _cap is not None else None
    # With a surfaced odometer, ONLY its own capture may anchor: if we cannot
    # identify it, leave the anchor to the existing path rather than advance
    # past the reading. With no odometer in this snapshot there is no reading to
    # run ahead of, so the newest point is a legitimate anchor. (This is why the
    # gate differs from the #529 cap's flat ``d.odometer_km is not None``: that
    # block caps TO the odometer and is pointless without one, while this one
    # must avoid overtaking it.)
    _anchor = _odo_point if d.odometer_km is not None else _newest_point
    if (
        d.last_seen_at is None
        and _anchor is not None
        and _newest_point is not None
        and (_cap_ts_for_staleness is None
             or _newest_point > _cap_ts_for_staleness)
    ):
        _anchor_iso = _epoch_or_iso(str(_anchor))
        if _anchor_iso is not None:
            d.last_seen_at = _anchor_iso
            _LOGGER.debug(
                "EU Data Act: anchored freshness on the per-point capture "
                "(%s) — the vehicle's own capture field was older or absent",
                _anchor_iso,
            )

    if _cap is not None and d.last_seen_at is None:
        cap_iso = _epoch_or_iso(_cap)
        # #529 step 2: never advance last_seen_at PAST the snapshot the surfaced
        # odometer actually came from. If the newest snapshot re-reported a
        # capture time but NOT the odometer, the odometer is genuinely older;
        # letting last_seen run ahead of it lets HA infer movement ("odometer
        # changed AND last_seen advanced") that never happened. Cap last_seen to
        # the odometer's resolved capture ts whenever the latter is older. We
        # only know the odometer's ts from field_ts (the _walk_fields out-param);
        # without it we fall back to the raw capture (pre-#529 behaviour).
        if field_ts and d.odometer_km is not None:
            # Resolved through the leaf the odometer was actually read from, not
            # a name list: it also resolves from two opaque UUID leaves, and on
            # such a car a four-name list finds nothing and the cap silently
            # stopped applying — the one thing it exists to prevent.
            odo_ts = field_ts.get(dist_src.get("odometer_km") or "")
            cap_ts = _parse_ts(_cap)
            if odo_ts is not None and cap_ts is not None and odo_ts < cap_ts:
                capped = _epoch_or_iso(str(odo_ts))
                if capped is not None:
                    cap_iso = capped
        d.last_seen_at = cap_iso

    # parking_brake.is_set → parking_brake_engaged (shared field).
    # Scout #947 — `parking_brake.parking_brake` is the same datum SELF-QUALIFIED
    # (leaf nested under its own container).
    #
    # v2.24.1 — PRECEDENCE FIX, same defect as the parking light above. These
    # used to share one ``first()`` with the is_set spellings listed first, and
    # the comment even said the is_set spellings were meant to win. They must
    # not: a payload carrying is_set=true alongside parking_brake=false made us
    # report the brake ENGAGED on a car that had said it was released. Read the
    # two groups separately so the real value wins and the flag is only a
    # fallback — and so BOTH spellings still get reclaimed by the synonym
    # collapse, which is what kept the dotted key out of the Scout.
    _pb_real = first("parking_brake.parking_brake", "parking_brake")
    _pb_flag = first("parking_brake.is_set", "parking_brake_is_set")
    _pb = _pb_real if _pb_real is not None else _pb_flag
    if _pb is not None:
        d.parking_brake_engaged = str(_pb).lower() in ("true", "1", "set")

    # v4.7.12 (Scout #1421 follow-up — VW ID.x portal export, 2026-09-16) — the
    # export ships seven container present-flags as their OWN data points, each
    # "<container>.is_set" = "true": acknowledge, battery_level_HV, enginehood,
    # hvbatterytemperature, mileage, outdoor_temperature, trunk. Every one of
    # those containers is already mapped (HV SoC, hood, HV battery temperature,
    # odometer, outdoor temperature, trunk), so the flag carries NO reading — it
    # only says "this container was populated". Unconsumed, all seven re-reported
    # to the Vehicle Data Scout as undiscovered fields on every single poll.
    #
    # Consume them as pure envelope metadata: no entity, no inference. Unlike
    # parking_brake.is_set / parkinglightstate.is_set above — which flag ONE
    # boolean datum and may therefore stand in as a last-resort fallback — these
    # sit on containers holding several leaves, so "populated" says nothing about
    # whether the bonnet or the boot is OPEN. Inferring a state from them would
    # report an open boot on a closed car, so enginehood/trunk get no fallback
    # here; the real open-state paths remain the only source. acknowledge is pure
    # envelope and has no target at all.
    #
    # The underscore twin is listed next to each dotted name for the flat
    # dialects, exactly like the two is_set sites above; a spelling the export
    # never ships is inert. first() does the Scout bookkeeping (marks the name
    # and its walker synonyms used), which is what drops them from
    # raw_unmapped_fields.
    for _isset_container in _IS_SET_METADATA_CONTAINERS:
        first(f"{_isset_container}.is_set", f"{_isset_container}_is_set")

    # bare `open` → sunroof: LOW confidence (3 dict definitions). Per the plan,
    # leave to raw_unmapped_fields until live-test; intentionally NOT mapped.

    # ── EU NEW fields ───────────────────────────────────────────────────────
    # #609 (CUPRA Tavascan) — the dict's CANONICAL name for these two enums is
    # the report-qualified form (dict UUIDs 0ba7abe4 / 1581d30c:
    # charging_state_report.charging_scenario / .immediate_action_state), so a
    # car that ships the flat dict-name key surfaced it unmapped. Add the dotted
    # alias FIRST (mirrors the charge_mode pattern above) so both the report-
    # shaped and bare-leaf spellings resolve onto the same existing entity.
    # #923-sweep — drop the no-reading sentinel at the source so a bare/prefixed
    # 'invalid' never reaches the sensor (and the _ACTIVE side-effect below stays
    # correct: INVALID is idle by the dictionary's own semantics).
    # #1739 (awood-ops) — freshest capture wins (see charging_state above): a
    # stale IMMEDIATELY_CHARGING_ACTIVE out-ranking a newer OFF fired the lift
    # below on an unplugged car.
    _cscn = drop_charge_sentinel(
        first_freshest("charging_state_report.charging_scenario",
              "charging_scenario", "chargingScenario")
    )
    if _cscn is not None:
        d.charging_scenario = _shorten_enum(_cscn)
        # #632 (@gr6803, CUPRA) — this portal firmware ships charging_scenario but
        # NOT current_charge_state, so the cs-derived is_charging above stayed OFF
        # while the car really was charging. The in-progress scenarios all end
        # _ACTIVE (IMMEDIATELY_CHARGING_ACTIVE / CHARGING_TO_DEPARTURE_TIME_ACTIVE
        # / OPTIMISED_CHARGING_ACTIVE).
        #
        # #1739 — but a *_ACTIVE scenario is the charging PLAN being active, which
        # is ALSO true on an UNPLUGGED, idle car (scheduled/optimised charging)
        # and on a plugged-in car still waiting for its departure time. So the
        # scenario ALONE must not claim the car is charging or that the cable is
        # in — that made an idle, unplugged Audi (@…, #1739) report its charging
        # port as connected. The honest signal is live power: charging_power_kw
        # > 0 means current is actually flowing, which proves BOTH that the car is
        # charging and that the plug is connected. Gating on it keeps the #632
        # CUPRA lift (a charging car reports power even when it ships no
        # current_charge_state) without the Audi false-positive, and leaves the
        # "plugged in, waiting for departure, 0 kW" state correctly not-charging.
        # Lift ONLY (never clear); plug_connected otherwise comes from the real
        # plug field, never from the plan.
        _scn_up = d.charging_scenario.upper() if isinstance(d.charging_scenario, str) else ""
        if _scn_up.endswith("_ACTIVE"):
            # "IMMEDIATELY_CHARGING_ACTIVE" means the car is charging NOW — it
            # cannot immediately-charge while unplugged — so it lifts on its own
            # (the #632 CUPRA, which ships no current_charge_state). The SCHEDULED
            # plans ("CHARGING_TO_DEPARTURE_TIME_ACTIVE" / "OPTIMISED_CHARGING_
            # ACTIVE") are "active" as a PLAN even on an unplugged car or one still
            # waiting for its departure time (#1739 Audi), so they lift ONLY when
            # live power confirms current is actually flowing. Lift only (never
            # clear); plug_connected otherwise comes from the real plug field.
            _charging_now = _scn_up.endswith("IMMEDIATELY_CHARGING_ACTIVE") or (
                d.charging_power_kw is not None and d.charging_power_kw > 0
            )
            if _charging_now:
                d.is_charging = True
                if d.plug_connected is None:
                    d.plug_connected = True

    _icas = first("charging_state_report.immediate_action_state",
                  "immediate_charge_action_state", "immediate_action_state")
    if _icas is not None:
        d.immediate_charge_action_state = _shorten_enum(_icas)

    # #923-sweep — sentinel-guard at the source (bare + prefixed 'invalid').
    _pcr = drop_charge_sentinel(first(
        "profile_charge_reason", "charge_reason",
        # v2.26.0 (#978) — the container-qualified spelling the portal also ships.
        "charging_state_report.profile_charge_reason",
    ))
    if _pcr is not None:
        d.profile_charge_reason = _shorten_enum(_pcr)

    # NOTE: charge_session_energy_kwh is already populated earlier from the real
    # dict key battery_state_report.charge_energy (with a >=0 guard). The block
    # that previously sat here used GUESSED names (charge_session_energy /
    # charge_session_energy_kwh) that never appear in the EU data dictionary, so
    # it never fired and only risked clobbering the real value — removed.

    _rcb = _dur_to_min(first(
        "battery_state_report.remaining_charging_time_bulk",
        "remaining_charging_time_bulk",
    ))
    if _rcb is not None:
        d.remaining_charge_time_bulk_min = _rcb

    _ostate = first("mileage.state")
    if _ostate is not None:
        d.odometer_state = _shorten_enum(_ostate)

    _ict = first(
        "instrument_cluster_time", "profile_state_report.instrument_cluster_time",
    )
    if _ict is not None:
        d.instrument_cluster_time = _ict

    # #604 Scout — battery_level_HV.state: dict-confirmed enum ("The enum value
    # of battery level HV state"); dict lists NO value tokens, so it's LOW
    # confidence (ships disabled-by-default) and _shorten_enum passes any
    # unknown-prefix value through unchanged. Distinct from battery_level_HV.value
    # (the charger-dialect SoC fallback above) — this is the report's own status
    # flag. Doubled-key form (battery_level_HV.battery_level_HV.state) mirrors the
    # dict's nested variant, same as the .value block.
    _hvbs = first("battery_level_HV.state",
                  "battery_level_HV.battery_level_HV.state")
    if _hvbs is not None:
        d.hv_battery_state = _shorten_enum(_hvbs)

    # data_error_detail — join non-empty of error_code/number/description,
    # filtering "#0"/"0" "no error" sentinels.
    _err_parts: list[str] = []
    for _en in ("error_code", "error_number", "error_description"):
        _ev = first(_en)
        if _ev is None:
            continue
        _evs = str(_ev).strip()
        if _evs and _evs not in ("#0", "0"):
            _err_parts.append(_evs)
    if _err_parts:
        d.data_error_detail = " ".join(_err_parts)

    # last_report_id — change-detector metadata. Surfaced as a diagnostic but
    # NOT consumed: per the b14 no-suppress policy (and the plan's "kept
    # Scout-visible" note for message_id/dataset_key) it must still appear in
    # raw_unmapped_fields, so we peek without marking it used.
    _rid = fields.get("message_id")
    if _rid is not None:
        d.last_report_id = _rid

    # Real EU data-dictionary keys (the previous first() names were guessed and
    # never matched, so these never populated). Dictionary unit is null for both,
    # so we store the raw numeric value as-is (no scale applied) until a live
    # payload confirms the unit; comment kept as a flag for that follow-up.
    _clim_e = _to_float(first(
        "additional_consumptions.interior_climatization_consumption"))
    if _clim_e is not None:
        d.climate_energy_consumption_kwh = _clim_e  # unit unconfirmed (dict: null)
    _res_e = _to_float(first("additional_consumptions.residual_consumption"))
    if _res_e is not None:
        d.residual_energy_consumption_kwh = _res_e  # unit unconfirmed (dict: null)
    # v2.15.7 (#547-#581 Scout) — battery-climatization energy. Dict UUID
    # 482e54c4 (type=number, unit=null, cluster "Climatisation and Heating"):
    # "Energy consumption for battery climtization for a given driving mode
    # (non-comfort-related)". Sibling of the interior/residual consumption keys
    # above; stored raw (no scale) until a live payload confirms the unit.
    _bat_clim_e = _to_float(first(
        "additional_consumptions.battery_climatization_consumption",
        "battery_climatization_consumption"))
    if _bat_clim_e is not None:
        d.battery_climatization_energy_kwh = _bat_clim_e  # unit unconfirmed (dict: null)

    _st_rec = _to_float(first("short_term_data_average_recuperation"))
    if _st_rec is not None:
        d.last_trip_avg_recuperation_kwh_100km = _st_rec / 10
    _lt_rec = _to_float(first("long_term_data_average_recuperation"))
    if _lt_rec is not None:
        d.lifetime_avg_recuperation_kwh_100km = _lt_rec / 10

    # dataset_key — LOW confidence, disabled-by-default. ZIP-envelope
    # metadata that the plan flags as possibly redundant with the message_id
    # change-detector; like last_report_id it is surfaced but NOT consumed, so
    # the bare key stays Scout-visible (b14 no-suppress policy).
    _dkey = fields.get("Data.key") or fields.get("dataset_key") or fields.get("key")
    if _dkey is not None:
        d.dataset_key = str(_dkey)

    # ── v2.15.2 — EU Data Act portal "charger detail" fields (#513 Scout) ────
    # All additive, guarded, EU-Data-Act-dialect only.
    _eps = drop_charge_sentinel(first("external_power_supply_state"))  # #923-sweep
    if _eps is not None:
        d.external_power_supply_state = _shorten_enum(_eps)

    _eflow = first("energy_flow")
    if _eflow is not None:
        d.energy_flow_active = str(_eflow).lower() in ("on", "true", "1", "active")

    # #923 (@naked-head) — the portal ships a bare 'invalid' here on cars that
    # don't expose a charging reason (MQB-schema residue), the same junk the
    # charge_type path already drops. Screen it before AND after the enum
    # shortening, since it can also arrive prefixed (CHARGING_REASON_INVALID).
    _creason = drop_charge_sentinel(first("charging_reason_trigger"))
    if _creason is not None:
        _creason_short = drop_charge_sentinel(_shorten_enum(_creason))
        if _creason_short is not None:
            d.charging_reason = _creason_short

    # charging_state_error_code — "0"/"0.0"/"#0" are the "no error" sentinels → None.
    # v2.15.3: normalise numerically so a float-typed "0.0" is also dropped.
    # v2.15.4 (#521): charging_state_report.error_code is the nested EU-portal
    # alias for the same code (dict-confirmed type=number) — added so the report-
    # shaped payload populates the same sensor; sentinel-drop still applies.
    _cerr = first("charging_state_error_code", "charging_state_report.error_code")
    if _cerr is not None:
        _cerrs = str(_cerr).strip()
        _cerrn = _to_float(_cerrs)
        if _cerrs and _cerrs != "#0" and _cerrn != 0:
            d.charging_error_code = _cerrs

    # v4.7.11 (#1421 @skornehl) — "ErrorReason" (single dict UUID b477dd84,
    # cluster "All Data"). Dict documents no enum → surface the RAW code; drop
    # the "0"/"0.0"/"#0" no-error sentinels the same way charging_error_code
    # does, so the sensor reads unavailable instead of a bogus "0".
    _ereason = first("ErrorReason")
    if _ereason is not None:
        _ereasons = str(_ereason).strip()
        _ereasonn = _to_float(_ereasons)
        if _ereasons and _ereasons != "#0" and _ereasonn != 0:
            d.error_reason = _ereasons

    # #923 — 'unsupported' is a no-reading sentinel here (a real value is a
    # minutes count); drop it so the target-SoC time sensor reads unavailable
    # rather than the literal word. Non-string values pass through untouched.
    _rtts = drop_charge_sentinel(first("remaining_charging_time_target_soc"))
    if _rtts is not None:
        d.remaining_time_target_soc = _rtts

    _led_c = first("led_color")
    if _led_c is not None:
        d.charge_led_color = _led_c

    _led_s = first("led_state")
    if _led_s is not None:
        d.charge_led_pattern = _led_s

    # ── v2.15.3 — EU Data Act portal new fields (#465/#514/#515/#516) ────────
    # All additive, guarded, EU-Data-Act-dialect only; mirrors the v2.15.1/2
    # style (first(), _shorten_enum, _ENUM_PREFIXES, sentinel drops).

    # A. Charging settings (settings.*  +  the singular setting.bcam_activation).
    _csel = first("settings.charge_mode_selection", "charge_mode_selection")
    if _csel is not None:
        d.charge_mode_selection = _shorten_enum(_csel)
    _mca = first("settings.max_charge_current_ac", "max_charge_current_ac")
    if _mca is not None:
        d.max_charge_current_ac = _shorten_enum(_mca)
    _aua = first("settings.auto_unlock_ac", "auto_unlock_ac")
    if _aua is not None:
        d.auto_unlock_charge_port = _shorten_enum(_aua)
    # setting.bcam_activation (singular) → battery_care_mode_active bool.
    _bcam_act = first("setting.bcam_activation", "bcam_activation")
    if _bcam_act is not None:
        d.battery_care_mode_active = (
            str(_bcam_act).upper().endswith("ACTIVATED")
            and "DEACTIVATED" not in str(_bcam_act).upper()
        )
    # #632 (gr6803 VW ID.7): the headline settings.target_soc is the raw
    # profile/cell ceiling (reads 100), but when Battery Care is active the car
    # stops at the lower Battery-Care threshold (80), so the target the user
    # actually set and sees is whichever binds first. Reconcile to that ceiling.
    # Gated on care being active and only ever LOWERS a present target, so cars
    # without Battery Care, or with it off, are untouched — and it never
    # resurrects a target that was gap-filled from the same threshold above.
    if (
        d.battery_care_mode_active
        and d.battery_care_target_soc_pct is not None
        and d.target_soc is not None
    ):
        d.target_soc = min(d.target_soc, d.battery_care_target_soc_pct)
    # charge_bulk_threshold (% SoC at which charging slows bulk→trickle).
    _cbt = _to_int(first("battery_state_report.charge_bulk_threshold",
                         "charge_bulk_threshold"))
    if _cbt is not None:
        d.charge_bulk_threshold_pct = _cbt
    # charge_rate_unit — LOW, disabled-by-default companion enum for the rate.
    _cru = drop_charge_sentinel(  # #923-sweep
        first("battery_state_report.charge_rate_unit", "charge_rate_unit"))
    if _cru is not None:
        d.charge_rate_unit = _shorten_enum(_cru)

    # B. Door / closure SAFE-state (2=safe 3=unsafe — INVERSE polarity of the
    # locked_state 2=locked/3=unlocked block above; do NOT reuse those helpers).
    # NOTE (polarity): the 2=safe/3=unsafe mapping is documented in the dict only
    # for the three door safe_state_* fields (front_right / rear_left /
    # rear_right). The bonnet + tailgate dict entries document ONLY
    # unsupported(0)/invalid(1)/unsafe(3) — no safe(2) — so a "3" on them is not a
    # reliable unsafe signal (see the aggregate note below).
    _bonnet_lock = _to_int(first("locked_state_front_engine_bonnet"))
    if _bonnet_lock in (2, 3):
        d.bonnet_locked = _bonnet_lock == 2
        # #1950 — single field, same as the tailgate: its own stamp is the
        # verdict's stamp. Inside the branch so an invalid 0/1 records nothing.
        _record(
            "bonnet_locked",
            "locked_state_front_engine_bonnet",
            ("locked_state_front_engine_bonnet",),
        )
    # v4.7.11 (grounded on a competing EU-Data-Act reader's issue #53, 2026-09-12): a live
    # SEAT/CUPRA delivery showed safe_state_front_engine_bonnet=3 while the bonnet
    # was CLOSED (open_state_front_engine_bonnet=3=closed in that same dataset).
    # The dict documents no safe(2) for bonnet/tailgate, so folding their "3" into
    # the roll-up flipped closures_secured to False on an actually-secured car.
    # Drop both from the aggregate — keep ONLY the three dict-confirmed door
    # safe_state_* fields (safe(2) documented). bonnet_locked above still comes
    # from locked_state_front_engine_bonnet. (No safe_state_front_left_door — it
    # is absent from the spec; the documented door set is front_right/rear_left/
    # rear_right.)
    _safe_vals = [
        _to_int(first(_n)) for _n in (
            "safe_state_front_right_door",
            "safe_state_rear_left_door", "safe_state_rear_right_door",
        )
    ]
    _safe_present = [v for v in _safe_vals if v in (2, 3)]
    # An all-"3" door reading is not a verdict, so it must not produce one.
    #
    # Measured 2026-11-03 over every portal payload on this machine (4442 files:
    # the attachment archive, our own tracker, and the competing readers' repos).
    # Four deliveries carry safe_state at all, and in those four:
    #
    #   safe_state_front_right_door   3, 3, 3, 3   — a 2 has NEVER been seen
    #   safe_state_rear_left_door     3, 3, 3, 3
    #   safe_state_rear_right_door    3, 3, 3, 3
    #
    # and in THREE of the four the doors are demonstrably locked
    # (``locked_state_* = 2``) with every ``open_state_* = 3`` (closed) and every
    # window at 0. So the documented safe(2) is unobserved on the doors, and the
    # old ``all(v == 2 …)`` could not be satisfied by any real car: the entity
    # published "not secured" permanently, on locked and shut cars.
    #
    # This is the same rule v4.7.11 already applied to the bonnet and the
    # tailgate, now reached by measurement instead of by the dictionary: a field
    # that only ever reports its negative value carries no information. The
    # difference is only HOW we know — for those two the dictionary documents no
    # safe(2) at all; for the doors it documents one that no car sends.
    #
    # So require one observed 2 before claiming anything. A 2 proves the car
    # implements the field, and from then on a 3 beside it is a real "unsafe"
    # (that pairing keeps working, which is why the mixed 2/3 case still reads
    # False). With no 2 anywhere the verdict stays None and the binary sensor
    # simply does not appear — it is in the no-phantom list in binary_sensor.py.
    #
    # The trade-off, stated rather than hidden: a car that genuinely implements
    # safe_state and reports every door unsafe would now say nothing instead of
    # False. Nothing in the corpus looks like that, while "sends a constant 3"
    # is 4 of 4 — and an actually open closure still surfaces on its own
    # ``doors_open`` / ``trunk_open`` / ``hood_open`` entity.
    # #1950 — record the two ingredients before the gate decides, because the
    # gate can only see this delivery. The capability is what survives (carried
    # in STATIC_MASTER_FIELDS); the all-unsafe observation is per delivery.
    if 2 in _safe_present:
        d.safe_state_implemented = True
    elif _safe_present:
        d.safe_state_all_unsafe = True
    if 2 in _safe_present:
        # Prash decision, 2026-10-28: this entity is published as "All closures
        # secured", and it was deciding that from three doors. Measured before
        # the change: three safe doors plus ``open_state_tailgate=2`` gave
        # ``closures_secured=True`` while ``trunk_open=True`` sat on the same
        # object. The name promised more than the arithmetic delivered, so the
        # arithmetic was widened rather than the name narrowed.
        #
        # Widened with the OPEN state of the boot and the bonnet, and
        # deliberately NOT with their ``safe_state_*`` fields. That is the whole
        # reason those two were dropped in v4.7.11: a live SEAT/CUPRA delivery
        # carried ``safe_state_front_engine_bonnet=3`` on a CLOSED bonnet, and
        # the dictionary documents no safe(2) for either of them, so a "3" there
        # is not a usable unsafe signal. ``d.trunk_open`` and ``d.hood_open`` are
        # already parsed further up from the open_state enums plus their dotted
        # and boolean dialects, so this inherits every spelling they handle.
        #
        # ``is not True`` and not ``is False``: a closure we cannot see must
        # neither force a False nor block a True. So the claim is "every closure
        # this delivery reported is secured" — which is as strong as the data
        # allows, and it now goes False exactly where it used to lie.
        d.closures_secured = (
            all(v == 2 for v in _safe_present)
            and d.trunk_open is not True
            and d.hood_open is not True
        )
    # Still CONSUME the two dropped leaves (their only consumer was the aggregate)
    # so the Scout does not re-report them as unmapped every poll; their unreliable
    # polarity means we read-and-discard rather than surface a value.
    first("safe_state_front_engine_bonnet")
    first("safe_state_tailgate")

    # state_* closures (2=open 3=closed; 0=unsupported/1=invalid → ignore).
    _sunroof_vals = [
        _to_int(first("state_sunroof_motor_hood_1")),
        _to_int(first("state_sunroof_motor_hood_3")),
    ]
    _sunroof_present = [v for v in _sunroof_vals if v in (2, 3)]
    if _sunroof_present and d.sunroof_open is None:
        d.sunroof_open = any(v == 2 for v in _sunroof_present)
    # v2.15.5 (#544) — sunroof motor hood 1 POSITION (%; 0=closed). Distinct
    # from the open/closed STATE above. Dict type=number, unit "%". first()
    # drops the uint16 65535 "no reading" sentinel; valid 0-100 survives.
    # v2.17.5 — hood_3 is the same sunroof-position % on cars that report only
    # that slot (we already merge hood_3 STATE into sunroof_open above), so fold
    # it in as a fallback rather than leaving the position sensor empty.
    _sunroof_pos = _to_int(first(
        "position_sunroof_motor_hood_1", "position_sunroof_motor_hood_3",
    ))
    if _sunroof_pos is not None and d.sunroof_position_pct is None:
        d.sunroof_position_pct = _sunroof_pos
    _svc_hatch = _to_int(first("state_service_hatch"))
    if _svc_hatch in (2, 3):
        d.service_hatch_open = _svc_hatch == 2
    _spoiler = _to_int(first("state_spoiler"))
    if _spoiler in (2, 3):
        d.spoiler_open = _spoiler == 2
    # v2.15.11 (#614) — spoiler POSITION (%; 0=closed). Distinct from the
    # open/closed STATE above. Dict type=number, unit "%". first() drops the
    # uint16 65535 "no reading" sentinel; a valid 0-100 survives. Mirrors the
    # sunroof_position_pct parse.
    _spoiler_pos = _to_int(first("position_spoiler"))
    if _spoiler_pos is not None and d.spoiler_position_pct is None:
        d.spoiler_position_pct = _spoiler_pos

    # C. Trip odometer endpoints (km). Guard >= 0: a distance/odometer is never
    # negative, so a negative reading is garbage whatever produced it.
    #
    # v4.10.0 note on the provenance of this guard: it was added in v2.19.1
    # citing #764 and a ``long_term_data_start_mileage = -1`` "not set yet"
    # sentinel. That specific observation is NOT in #764 (whose payload is all
    # 65535 / 1 tyre-and-charge sentinels) and could not be reproduced from any
    # archived payload — the one real trip-family capture we have (#709,
    # 2026-08-18) reports this family entirely positive (start_mileage 121492,
    # long-term 5431, short-term 38) and carries negatives ONLY on the
    # maintenance countdowns, which are documented as signed. So the guard is
    # kept on the "never negative" reasoning rather than on a -1 marker, and
    # the same reasoning was extended to its unguarded siblings above; the
    # attribution is corrected here rather than repeated.
    _lt_dist = _to_int(first("long_term_data_mileage"))
    if _lt_dist is not None and _lt_dist >= 0:
        d.lifetime_trip_distance_km = _lt_dist
    _lt_start = _to_int(first("long_term_data_start_mileage"))
    if _lt_start is not None and _lt_start >= 0:
        d.lifetime_trip_start_odometer_km = _lt_start
    _st_start = _to_int(first("short_term_data_start_mileage"))
    if _st_start is not None and _st_start >= 0:
        d.last_trip_start_odometer_km = _st_start
    # v4.10.0 (Scout #1655/#1578/#1579/#1681/#1687/#1492/#1592/#1603 — 10
    # reports, 7 accounts) — ``cycle_data_mileage``: the THIRD member of the
    # trip-computer family above, and the one the manufacturer's app shows as
    # "From refuelling" — "All journeys between two fill-ups" (its string
    # resources call the memory "cyclic", which is this field's ``cycle_``
    # prefix; see models.py for the full grounding). The leaf is NOT in the
    # official V6.0 catalogue, which is why it was held; two things settled
    # the unit.
    #
    # 1. The catalogue documents its two siblings with the identical
    #    ``*_data_mileage`` suffix — ``short_term_data_mileage`` /
    #    ``long_term_data_mileage``, "Overall Mileage for short/long term
    #    trips", unit **km**, category "Trip Statistics". Those two are mapped
    #    directly above and below with NO scale factor, so this one gets the
    #    same treatment: km, as delivered. (The ``*_distance`` siblings are the
    #    ones in 100 m steps — different suffix, different unit; mixing the two
    #    conventions up would be a factor-10 error.)
    # 2. @iansyder8 reported the same car twice on one day: 26432 at 14:25 UTC
    #    (#1578) and 26448 at 20:00 UTC (#1592). That establishes that it
    #    ACCUMULATES while driving — not an index, a status code or a countdown.
    #    It does not establish the unit on its own: +16 fits miles just as well.
    #    Point 1 is what fixes the unit.
    #
    # NOT added to the miles→km post-process above, and that is a decision, not
    # an omission. A review of this change argued it was a bug; the catalogue
    # settles it the other way. Unit companions exist for exactly four fields
    # (``mileage.unit``, ``distance.unit`` and the two cruising-range units) —
    # i.e. only those carry a per-car unit, which is why ``mileage`` itself is
    # documented with NO unit at all. Every ``*_data_mileage`` and
    # ``maintenance_interval_*`` field instead documents a FIXED ``km``
    # ("always in km" / "in each case in kilometers"). Converting this one on a
    # miles car would therefore introduce the 1.6x error, not remove it.
    #
    # Negatives and the uint32 markers are screened by
    # ``drop_odometer_sentinel`` (negative or >= 2,000,000 km -> None), which
    # also covers the family's -1 "not set yet" marker (#764: it leaked -1 km
    # onto a start odometer once already). Deliberately NOT written to
    # ``odometer_km``: whether this memory is resettable is still open (asked in
    # #1578), and filling the odometer from a resettable counter would be a
    # confident wrong answer on every car that has cleared it.
    #
    # BOTH prefixed spellings are listed: the leaf arrives bare on cars whose
    # dataset is flat and under an ``eu_data_act`` root on others, and naming
    # only one leaves the twin unconsumed — the #1444 lesson.
    _cycle_km = _to_float(drop_odometer_sentinel(
        first("eu_data_act.cycle_data_mileage", "cycle_data_mileage")
    ))
    if _cycle_km is not None and d.cyclic_trip_distance_km is None:
        d.cyclic_trip_distance_km = _cycle_km

    # D. Fuel / fluids / SCR.
    _oil_l = _to_float(first("oil_level_total_max"))
    if _oil_l is not None:
        d.oil_level_liters = _oil_l
    _oil_add = _to_float(first("oil_level_additional_oil_level"))
    if _oil_add is not None:
        d.oil_level_additional_pct = _oil_add
    _oil_dip = _to_int(first("oil_level_dipstick_indicator_function"))
    if _oil_dip is not None:
        d.oil_dipstick_active = _oil_dip == 1
    # v2.17.5 — oil_level_min_warning (dict 6933): a boolean LOW-oil-level lamp
    # (0=OK, 1=low). Distinct from the oil-CHANGE service lamp (warning_oil).
    # Feeds the existing oil_level_warning binary_sensor, until now only BFF-fed,
    # so VW combustion cars on the portal get oil-level-warning coverage too.
    _oil_w = first("oil_level_min_warning")
    if _oil_w is not None and d.oil_level_warning is None:
        d.oil_level_warning = str(_oil_w).strip().lower() in ("1", "true")
    # v2.18.1 — Scout #794 (@loungelizard2018): the raw oil-level STATUS string
    # the 15-min feed ships (e.g. "ok"/"minWarning"). pct/warning/liters are read
    # above; map the raw enum into the existing diagnostic ``oil_level_status``
    # field so it is CONSUMED, not surfaced as an unmapped Scout row. Raw string
    # only — no guessing the enum→warning semantics (warning is fed separately).
    _oil_s = first("oil_level_status")
    if _oil_s is not None and d.oil_level_status is None:
        d.oil_level_status = str(_oil_s).strip()
    # scr_range — AdBlue/SCR range (km). Empty string guarded by _to_int.
    _scr = _to_int(first("scr_range"))
    if _scr is not None and d.adblue_range_km is None:
        d.adblue_range_km = _scr
    # fuel_level__accuracy (double underscore): 0=measured 1=calculated.
    # #1164 (@morpheusbdf) — tank_accuracy (672acc16) is the tank-dialect twin of
    # the same 0/1 byte ("Accuracy of the fuel level with 0 or 1"); alias it as a
    # fallback so it is CONSUMED (leaves the Scout) and reuses the existing
    # fuel_level_estimated diagnostic — no new entity. Same 0=measured/1=calculated
    # polarity assumed from the parallel wording; would invert only if a live
    # payload proves otherwise.
    _fla = _to_int(first("fuel_level__accuracy", "tank_accuracy"))
    if _fla is not None:
        d.fuel_level_estimated = _fla == 1

    # E. Tyres — pressure DELTA vs target. The _FIELD_SENTINELS rule drops the
    # 0/1 (unsupported/invalid) sentinels in first()/_is_sentinel at map time, so
    # only a genuine >1 reading survives. Map the full corner+spare set defensively.
    for _attr, _name in (
        ("tyre_pressure_diff_fl", "tyre_pressure_differential_front_left"),
        ("tyre_pressure_diff_fr", "tyre_pressure_differential_front_right"),
        ("tyre_pressure_diff_rl", "tyre_pressure_differential_rear_left"),
        ("tyre_pressure_diff_rr", "tyre_pressure_differential_rear_right"),
        ("tyre_pressure_diff_spare", "tyre_pressure_differential_spare_tyre"),
    ):
        # #1819 — float, not int: _to_int truncates, so a 0.3 bar delta
        # became 0 and vanished into the sentinel rule.
        _tpd = _to_float(first(_name))
        if _tpd is not None:
            setattr(d, _attr, _tpd)

    # E'. Tyres — ACTUAL per-wheel pressure (#528 front pair, #538 rear+spare).
    # Same 0/1 sentinel rule as the diff family (dict: unsupported 0 / invalid 1
    # / valid int), dropped in first()/_is_sentinel via the
    # "tyre_pressure_actual" _FIELD_SENTINELS entry, so a surviving value is a
    # genuine reading. #538 (RichardL6) reported the rear pair + spare.
    for _attr, _name in (
        ("tyre_pressure_actual_fl", "tyre_pressure_actual_front_left"),
        ("tyre_pressure_actual_fr", "tyre_pressure_actual_front_right"),
        ("tyre_pressure_actual_rl", "tyre_pressure_actual_rear_left"),
        ("tyre_pressure_actual_rr", "tyre_pressure_actual_rear_right"),
        ("tyre_pressure_actual_spare", "tyre_pressure_actual_spare_tyre"),
    ):
        # #1819 (Kolbi) — the reported defect: the portal sends
        # "2.8" and _to_int truncated it to 2 on every corner. The value
        # is a measurement with one decimal, so read it as one. Rounding
        # would be equally wrong: 2.8 bar is not 3 bar.
        _tpa = _to_float(first(_name))
        if _tpa is not None:
            setattr(d, _attr, _tpa)

    # E''. Tyres — REQUIRED/target per-wheel pressure (#538). Same 0/1 sentinel
    # rule via the "tyre_pressure_required" _FIELD_SENTINELS entry. Unit
    # ("10kPA / Bar / PSI/ kPA") is ambiguous → unitless diagnostic, no
    # device_class, disabled-by-default (mirrors the actual family).
    for _attr, _name in (
        ("tyre_pressure_required_fl", "tyre_pressure_required_front_left"),
        ("tyre_pressure_required_fr", "tyre_pressure_required_front_right"),
        ("tyre_pressure_required_rl", "tyre_pressure_required_rear_left"),
        ("tyre_pressure_required_rr", "tyre_pressure_required_rear_right"),
        ("tyre_pressure_required_spare", "tyre_pressure_required_spare_tyre"),
    ):
        # #1819 — same truncation as the actual family above.
        _tpr = _to_float(first(_name))
        if _tpr is not None:
            setattr(d, _attr, _tpr)

    # E'''. #528/#538 — TPMS system-type. Classify the RAW actual-pressure family
    # via ``fields.get`` (read-only — does NOT touch the ``used`` set, so the
    # sentinel-consume bookkeeping the E' loop already did is untouched, and the
    # "1"s stay Scout-silent). ``first()`` can't be used here: it drops the "1"
    # sentinel to None. Any corner >1 is a genuine reading ("measured"); else any
    # corner ==1 is an indirect/no-numeric TPMS ("indirect"); all-0/absent → None
    # so no phantom entity spawns.
    # #1819 — _to_float, not _to_int. Truncation turned every corner between
    # 1.0 and 2.0 bar into exactly 1, which is the "invalid" marker, so a car
    # with a soft tyre was classified as having an indirect TPMS that reports no
    # numbers at all. That inverts the rule stated below, and it did so at the
    # one moment the reading matters most.
    _tpms_present = [
        _v for _v in (
            _to_float(fields.get(_n))
            for _n in (
                "tyre_pressure_actual_front_left",
                "tyre_pressure_actual_front_right",
                "tyre_pressure_actual_rear_left",
                "tyre_pressure_actual_rear_right",
                "tyre_pressure_actual_spare_tyre",
            )
        ) if _v is not None
    ]
    if _tpms_present:
        if any(_v > 1 for _v in _tpms_present):
            d.tpms_status = "measured"
        elif any(_v == 1 for _v in _tpms_present):
            d.tpms_status = "indirect"

    # F. Lights / energy / misc.
    # parking_lights (plural enum): 0=unsup 1=invalid 2=off 3=left 4=right 5=both.
    _plights = _to_int(first("parking_lights"))
    if _plights is not None and _plights >= 2:
        d.parking_lights_state = {
            2: "off", 3: "left", 4: "right", 5: "both",
        }.get(_plights)
    # bem_level — auxiliary/12V battery energy management level (%). Across every
    # captured diagnostic (53 vehicles, combustion + PHEV) this leaf only ever
    # arrives as 0 — a "no reading" placeholder, never a real 12V charge (a car
    # that can still report telemetry is never at a true 0%). Left through, the
    # BATTERY-device-class sensor publishes 0% and fires Home Assistant's
    # low-battery notifications on cars with no HV pack at all (#923, dtech77pl's
    # petrol Arteon "battery 0%"). Treat 0 as the unsupported-field sentinel; a
    # genuine non-zero reading (if a car ever ships one) still comes through.
    _bem = _to_int(first("bem_level"))
    if _bem:
        d.aux_battery_energy_pct = _bem
    # bem_alert_time — 12V battery BEM level-2 pre-warning alert time. #897
    # (SparkyDan555) carried an absolute ISO timestamp, but the dict type is
    # ``number`` ("delay after activation of the BEM2 pre-warning"): a bare small
    # number is a DELAY in seconds, not an epoch. Feeding that to _epoch_or_iso
    # would stamp a 1970 date on the TIMESTAMP sensor, so only treat it as an
    # absolute time when it's ISO-shaped (non-numeric) or a plausibly-absolute
    # epoch (>= ~1e9 s); skip a small numeric delay rather than mis-date it.
    _bem_alert = first("bem_alert_time")
    if _bem_alert is not None and d.aux_battery_bem_alert_at is None:
        _bem_raw = str(_bem_alert).strip()
        _bem_num = _to_float(_bem_raw)
        if _bem_num is None or _bem_num >= 1_000_000_000:
            d.aux_battery_bem_alert_at = _epoch_or_iso(_bem_raw)
    # active_warnings_in_instrument_cluster_* — RAW hex/interpreted bitmask only.
    # Do NOT attempt an enum decode we can't verify; surface the raw value as a
    # disabled-by-default diagnostic. VW ships this under several mask-suffix
    # variants (_feff_filtered, _fff, _0001[_filtered]) depending on the car — a VW
    # ID.4 reports `_fff` where we previously only read `_feff_filtered` (#1358
    # Scout) — so read whichever variant is present (first-freshest wins).
    _warn = first(
        "active_warnings_in_instrument_cluster_feff_filtered",
        "active_warnings_in_instrument_cluster_fff",
        "active_warnings_in_instrument_cluster_0001_filtered",
        "active_warnings_in_instrument_cluster_0001",
    )
    if _warn is not None and str(_warn).strip():
        d.dashboard_warnings_raw = str(_warn)
    # #1757 (VW Touareg eHybrid) — the HISTORY sibling of that mask, and a
    # different vocabulary: every sample so far is an absolute ISO timestamp,
    # never a mask. Four payloads from three reporters (#1164, #1230, #1276,
    # #1757) all carry one, so THE CODE WINS OVER THE DICTIONARY here — the
    # field catalogue declares this UUID a number, and anyone 'correcting' the
    # sensor to numeric would break a working timestamp.
    #
    # Only the ``_fff`` variant is read. ``_0001`` has never been delivered by
    # any car in the Scout archive and is declared Boolean, so consuming it
    # would mark it used and strip it from raw_unmapped_fields — costing us the
    # discovery and buying nothing.
    #
    # Timezone is NOT established: the value is tz-naive and HA stamps UTC on
    # it, while the portal does ship a local-time sibling family
    # (``instrument_cluster_time``), so a CEST car may read two hours early.
    # Settling that needs one payload correlated against its own
    # car_captured_time — until then the UTC reading is an assumption, not a
    # finding.
    _warn_at = first("history_active_warnings_in_instrument_cluster_fff")
    if _warn_at is not None and str(_warn_at).strip():
        d.dashboard_warnings_last_at = _epoch_or_iso(_warn_at)
    # #901 (Mezzo1973, volkswagen) — best-effort LOW-confidence mapping of four
    # newly-observed EU-Data-Act driving-telemetry fields. Types inferred from
    # the Scout samples; we do NOT invent enum values or units beyond speed's
    # documented km/h. All surface disabled-by-default.
    # #2706 (@Ozoneor, VW e-up!) — the 2026-12 flat export spells instantaneous
    # road speed ``current_speed`` (km/h, reporter-confirmed), prefixed
    # ``eu_data_act.`` on that dialect. Same datum as ``speed``.
    _speed = _to_float(first("speed", "current_speed", "eu_data_act.current_speed"))
    if _speed is not None:
        d.current_speed_kmh = _speed
    _ign = first("ignition")
    if _ign is not None:
        d.ignition_state = str(_ign)
    _bpi = _to_float(first("brakePressureIndication"))
    if _bpi is not None:
        d.brake_pressure_indication = _bpi
    _brk = first("driverIsBrakingIndication")
    if _brk is not None:
        d.driver_braking_active = str(_brk).strip().lower() not in (
            "0", "", "false", "no", "off",
        )
    # #1592 (Audi Q6 PPE Scout) — raw FlexRay/ESC brake-fluid warning lamp.
    # Ships enum "BCS_BrkFld_Warning_Off" (note trailing space) when the fluid
    # is OK. List BOTH the eu_data_act.-qualified path AND the bare leaf: the
    # flattener emits both spellings for a wrapper-level scalar and does not
    # synonym-link them, so the bare twin must be a first() candidate or it
    # re-floods the Scout.
    _brk_fld = first(
        "eu_data_act.BCS_BrkFldWarn_XIX_ESC_03_XIX_HCP1_FlexRay_A",
        "BCS_BrkFldWarn_XIX_ESC_03_XIX_HCP1_FlexRay_A",
    )
    if _brk_fld is not None and d.brake_fluid_warning is None:
        # Only the OFF sample is confirmed ("..._Off" = inactive). The OFF value
        # itself contains "Warning", so key on the ABSENCE of the "off" suffix,
        # not the presence of "Warning": non-empty and not "...off" => warning
        # active (the ON spelling is inferred until a live sample confirms it).
        _bf = str(_brk_fld).strip().lower()
        if _bf:
            d.brake_fluid_warning = not _bf.endswith("off")
    # climate_error_code / window_heating_error_code — drop "0"/"#0" like the
    # existing charging_state_error_code pattern.
    # Scout 2026-09-25 (#1492) — the MEB portal spells it
    # ``climatisation_state_error_code`` (present when climatisation_state ==
    # "error"); same target field, same sentinel handling.
    _clim_err = first("climate_error_code", "climatisation_state_error_code")
    if _clim_err is not None:
        _ces = str(_clim_err).strip()
        if _ces and _ces != "#0" and _to_float(_ces) != 0:
            d.climate_error_code = _ces
    _wh_err = first("window_heating_error_code")
    if _wh_err is not None:
        _whs = str(_wh_err).strip()
        if _whs and _whs != "#0" and _to_float(_whs) != 0:
            d.window_heating_error_code = _whs

    # ── v2.15.4 — EU Data Act portal new fields (#521/#522 Scout) ────────────
    # All additive, guarded, EU-Data-Act-dialect only; same style as 2.15.1-3.

    # Next-charging-timer info: estimated start/finish are dict-confirmed
    # type=string ISO timestamps (the service sends UTC) → ISO passthrough via
    # _epoch_or_iso. target_reachability is a dict-confirmed enum (shortened).
    _ncs = first(
        "profile_state_report.next_charging_timer_information.estimated_start_time",
        "next_charging_timer_information.estimated_start_time",
        # v2.15.4 overreport fix: bare leaf — the realistic data-point shape emits
        # the bare key; the leaf name is UNIQUE so this alias is safe. Listed here
        # so synonym-collapse also reclaims it from raw_unmapped.
        "estimated_start_time",
    )
    if _ncs is not None and d.next_charge_timer_start_at is None:
        # #1903 — stated as local wall-clock, not UTC. See
        # _local_wallclock; the other timestamps in this feed are
        # genuinely UTC and keep using _epoch_or_iso.
        d.next_charge_timer_start_at = _local_wallclock(_ncs)
    _ncf = first(
        "profile_state_report.next_charging_timer_information.estimated_finish_time",
        "next_charging_timer_information.estimated_finish_time",
        "estimated_finish_time",  # v2.15.4: unique bare leaf — safe alias.
    )
    if _ncf is not None and d.next_charge_timer_finish_at is None:
        # #1903 — stated as local wall-clock, not UTC. See
        # _local_wallclock; the other timestamps in this feed are
        # genuinely UTC and keep using _epoch_or_iso.
        d.next_charge_timer_finish_at = _local_wallclock(_ncf)
    _ncr = first(
        "profile_state_report.next_charging_timer_information.target_reachability",
        "next_charging_timer_information.target_reachability",
        "target_reachability",  # v2.15.4: unique bare leaf — safe alias.
    )
    if _ncr is not None and d.next_charge_target_reachability is None:
        # Dict tokens (target_reachability desc): TARGET_REACHABILITY_{INVALID,
        # CALCULATING,REACHABLE,NOT_REACHABLE}. INVALID/CALCULATING mean the
        # timer is uninitialized/uncomputed — surface them as unknown (None)
        # instead of a stale literal state. Keep REACHABLE / NOT_REACHABLE.
        _ncr_short = _shorten_enum(_ncr)
        if isinstance(_ncr_short, str) and _ncr_short.upper() in (
            "INVALID", "CALCULATING"
        ):
            _ncr_short = None
        if _ncr_short is not None:
            d.next_charge_target_reachability = _ncr_short
    # nextChargingTimer = which timer slot (1-15) is queued next. Dict-confirmed
    # type=number, unit=null ("Profile1: 1,2,3 ... Profile5: 13,14,15"). A bare
    # slot index → diagnostic NUMBER. _walk_fields keys data-point nodes by the
    # BARE dataFieldName (nextChargingTimer) plus a container-qualified twin;
    # list both the dotted forms and the bare leaf so synonym-collapse reclaims
    # the qualified twin and the realistic data-point shape resolves.
    _nctn = first(
        "profile_state_report.next_charging_timer_information.nextChargingTimer",
        "next_charging_timer_information.nextChargingTimer",
        "nextChargingTimer",
    )
    if _nctn is not None and d.next_charge_timer_number is None:
        d.next_charge_timer_number = _to_int(_nctn)

    # Slope consumption (ascent/descent) — dict-confirmed type=number,
    # unit=null (no scale applied; raw physical_value). Gated on the sibling
    # value_type being valid, exactly like the energy_contents pattern above.
    _asc_slope = _to_float(first(
        "slope_consumption_values.ascent_slope_consumption.physical_value",
        "ascent_slope_consumption.physical_value",
    ))
    if _value_type_ok(
        "slope_consumption_values.ascent_slope_consumption.value_type",
        "ascent_slope_consumption.value_type",
    ) and _asc_slope is not None:
        d.ascent_slope_consumption = _asc_slope
    _desc_slope = _to_float(first(
        "slope_consumption_values.descent_slope_consumption.physical_value",
        "descent_slope_consumption.physical_value",
    ))
    if _value_type_ok(
        "slope_consumption_values.descent_slope_consumption.value_type",
        "descent_slope_consumption.value_type",
    ) and _desc_slope is not None:
        d.descent_slope_consumption = _desc_slope

    # report_type — dict-confirmed enum metadata describing which report this
    # poll's payload is. (The dict lists NO values for report_type, so a token
    # like "REPORT_TYPE_CONSUMPTION_VALUES" is illustrative/unconfirmed; code
    # deliberately adds no prefix and passes the raw value through.)
    # LOW value (metadata, not telemetry) → disabled-by-default diagnostic, but
    # mapped (never Scout-suppressed). Shortened for display.
    _rtype = first("report_type")
    if _rtype is not None and d.report_type is None:
        d.report_type = _shorten_enum(_rtype)

    # result_app / result_master — generic delivery/sync "result" status enums
    # for the app-data and master-data channels. The dict lists NO values for
    # either (type=enum, unit=null), so — like report_type — code adds no
    # speculative prefix and passes the raw token through _shorten_enum for
    # display. LOW value (metadata, not telemetry) → disabled-by-default
    # diagnostic, but mapped (never Scout-suppressed).
    _rapp = first("result_app")
    if _rapp is not None and d.result_app is None:
        d.result_app = _shorten_enum(_rapp)
    _rmaster = first("result_master")
    if _rmaster is not None and d.result_master is None:
        d.result_master = _shorten_enum(_rmaster)

    # v2.15.5 — update_reason: why the report was sent to the backend
    # (UPDATE_REASON_* enum). dict-confirmed values, so the UPDATE_REASON_
    # prefix is in _ENUM_PREFIXES and _shorten_enum strips it for display
    # (UPDATE_REASON_CHARGING → CHARGING). LOW value (metadata, not telemetry)
    # → disabled-by-default diagnostic, but mapped (never Scout-suppressed).
    _ureason = first("update_reason")
    if _ureason is not None and d.update_reason is None:
        d.update_reason = _shorten_enum(_ureason)

    # ── v2.15.4 (#523) — EU Data Act portal new fields ───────────────────────
    # All additive, guarded, EU-Data-Act-dialect only.
    # Climatisation settings — dict type=string, Climatisation cluster. The
    # values are on/off/enabled-style strings ("Is short conditioning enabled",
    # "Is glass surface heating active", "Is extended conditioning in front
    # left/right zone enabled") → coerce to bool. No enum list in the dict, so
    # accept the common truthy tokens.
    def _setting_bool(raw: str | None) -> bool | None:
        # v2.15.4 — dict lists these as string with no enum; map known truthy/
        # falsy tokens, leave anything unrecognized (e.g. invalid/unsupported) as
        # None rather than a hard False, until a live payload pins the vocab.
        if raw is None:
            return None
        v = str(raw).strip().lower()
        if v in ("true", "1", "on", "enabled", "active", "activated", "yes"):
            return True
        if v in ("false", "0", "off", "disabled", "inactive", "deactivated", "no"):
            return False
        return None

    # Scout 2026-09-25 (#1449–1460) — the modern MEB portal reports these climate
    # element settings nested under
    # ``climatisation_settings.climatisation_element_settings.*`` with slightly
    # different leaf names (``is_climatisation_at_unlock``, ``zone_<pos>_enabled``,
    # incl. a rear ``_enabled`` pair the older ``setting_*`` dialect lacked). Same
    # booleans; add the nested paths as additional first() candidates so they fill
    # the SAME fields. Values arrive as "true"/"false" strings (_setting_bool).
    # List BOTH the qualified path AND the bare leaf: the flattener emits both
    # spellings for a nested scalar, and first() only reclaims (silences from the
    # Scout) the names it is passed — omit the bare twin and it re-floods the
    # raw-unmapped surface even though the value mapped fine.
    _cau = _setting_bool(first(
        "setting_climatisation_at_unlock",
        "climatisation_settings.climatisation_element_settings.is_climatisation_at_unlock",
        "is_climatisation_at_unlock",
    ))
    if _cau is not None and d.climatisation_at_unlock is None:
        d.climatisation_at_unlock = _cau
    # Scout 2026-09-30 (#1637) — the modern MEB portal ships the mirror-heating
    # enable under the nested climatisation_element_settings block too (the zone_*
    # leaves got their modern aliases, this one was missed). Same bool, same field;
    # list both the qualified path and the bare leaf so the nested scalar is
    # reclaimed from the Scout.
    _mhe = _setting_bool(first(
        "setting_mirror_heating_enabled",
        "eu_data_act.climatisation_settings.climatisation_element_settings.is_mirror_heating_enabled",
        "climatisation_settings.climatisation_element_settings.is_mirror_heating_enabled",
        "is_mirror_heating_enabled",
    ))
    if _mhe is not None and d.mirror_heating_enabled is None:
        d.mirror_heating_enabled = _mhe
    _zfl = _setting_bool(first(
        "setting_zone_enabled_front_left",
        "climatisation_settings.climatisation_element_settings.zone_front_left_enabled",
        "zone_front_left_enabled",
    ))
    if _zfl is not None and d.climate_zone_front_left_enabled is None:
        d.climate_zone_front_left_enabled = _zfl
    _zfr = _setting_bool(first(
        "setting_zone_enabled_front_right",
        "climatisation_settings.climatisation_element_settings.zone_front_right_enabled",
        "zone_front_right_enabled",
    ))
    if _zfr is not None and d.climate_zone_front_right_enabled is None:
        d.climate_zone_front_right_enabled = _zfr
    # v2.17.5 — the portal ships rear zones too (setting_zone_enabled_rear_*) but
    # only the front pair was aliased. Rear targets the BFF-shared
    # climate_zone_rear_left/right attrs (there is no _enabled twin for rear).
    # Scout 2026-09-25 — modern nested rear leaves added as extra candidates.
    _zrl = _setting_bool(first(
        "setting_zone_enabled_rear_left",
        "climatisation_settings.climatisation_element_settings.zone_rear_left_enabled",
        "zone_rear_left_enabled",
    ))
    if _zrl is not None and d.climate_zone_rear_left is None:
        d.climate_zone_rear_left = _zrl
    _zrr = _setting_bool(first(
        "setting_zone_enabled_rear_right",
        "climatisation_settings.climatisation_element_settings.zone_rear_right_enabled",
        "zone_rear_right_enabled",
    ))
    if _zrr is not None and d.climate_zone_rear_right is None:
        d.climate_zone_rear_right = _zrr
    # v2.17.5 — LIVE 'active' status twins of the *_enabled settings above
    # (state_mirror_heating_active / state_zone_active_*). active != enabled.
    _mha = _setting_bool(first("state_mirror_heating_active"))
    if _mha is not None and d.mirror_heating_active is None:
        d.mirror_heating_active = _mha
    _zafl = _setting_bool(first("state_zone_active_front_left"))
    if _zafl is not None and d.climate_zone_active_front_left is None:
        d.climate_zone_active_front_left = _zafl
    _zafr = _setting_bool(first("state_zone_active_front_right"))
    if _zafr is not None and d.climate_zone_active_front_right is None:
        d.climate_zone_active_front_right = _zafr
    _zarl = _setting_bool(first("state_zone_active_rear_left"))
    if _zarl is not None and d.climate_zone_active_rear_left is None:
        d.climate_zone_active_rear_left = _zarl
    _zarr = _setting_bool(first("state_zone_active_rear_right"))
    if _zarr is not None and d.climate_zone_active_rear_right is None:
        d.climate_zone_active_rear_right = _zarr
    # #1164 (@morpheusbdf) — STATIC per-zone availability (state_ext_cond_available_*,
    # dict type=string → _setting_bool). Consumed whenever present so the field
    # leaves raw_unmapped_fields (Scout stops re-flagging) and is visible in
    # diagnostics; no dedicated entity (see models.py note).
    _eafl = _setting_bool(first("state_ext_cond_available_front_left"))
    if _eafl is not None and d.climate_zone_available_front_left is None:
        d.climate_zone_available_front_left = _eafl
    _eafr = _setting_bool(first("state_ext_cond_available_front_right"))
    if _eafr is not None and d.climate_zone_available_front_right is None:
        d.climate_zone_available_front_right = _eafr
    _earl = _setting_bool(first("state_ext_cond_available_rear_left"))
    if _earl is not None and d.climate_zone_available_rear_left is None:
        d.climate_zone_available_rear_left = _earl
    _earr = _setting_bool(first("state_ext_cond_available_rear_right"))
    if _earr is not None and d.climate_zone_available_rear_right is None:
        d.climate_zone_available_rear_right = _earr

    # start_stop_action — dict type=string, "Indicates the action related to
    # charging". No dict-listed enum values → no confirmed prefix; _shorten_enum
    # passes unprefixed values through unchanged (so it is safe to apply).
    _ssa = drop_charge_sentinel(first("start_stop_action"))  # #923-sweep
    if _ssa is not None and d.start_stop_action is None:
        d.start_stop_action = _shorten_enum(_ssa)

    # start_stop_modification — dict type=string, "Contains the detail related
    # to start stop modification". Distinct field from start_stop_action; no
    # dict-listed enum → _shorten_enum passes unprefixed values through.
    _ssm = drop_charge_sentinel(first("start_stop_modification"))  # #923-sweep
    if _ssm is not None and d.start_stop_modification is None:
        d.start_stop_modification = _shorten_enum(_ssm)

    # #1316 (EcksteinU, VW T6.1 Kombi 2.0 TDI on the Nutzfahrzeuge feed) — a pure
    # combustion car can pick up a PHANTOM electric_range_km: the portal ships more
    # than one range figure (a headline ``range`` + the primary-engine range, or a
    # spurious secondary), and the b14 range block above mirrors one onto
    # electric_range_km when it is still None. That value would then cascade into
    # has_battery/is_hybrid just below and grow a bogus "electric range" sensor.
    # Suppress it when the car shows COMBUSTION evidence (fuel, CNG tank, or a
    # combustion ``engine_type`` token) and NO GENUINE electric evidence — HV SoC,
    # charging, an electric engine_type, or a POSITIVE secondary engine range.
    # EcksteinU's diagnostic carried ``cruising_range_secondary_engine = 0``, so the
    # test is a positive secondary (``bool(secondary_raw)``), not mere presence — a
    # 0 is noise, not a second powertrain. Reclaim the phantom as the combustion
    # range when that slot is empty, then clear it. BEV-safe: a BEV never reports
    # fuel/CNG, so combustion-evidence is False and this is inert.
    _combustion_evidence = (
        has_fuel
        or d.cng_level_pct is not None
        or any(t in et for t in _COMBUSTION_TOKENS)
    )
    _electric_evidence = (
        d.battery_soc is not None
        or d.charging_state is not None
        or bool(secondary_raw)
        or any(t in et for t in _ELECTRIC_TOKENS)
    )
    if (_combustion_evidence and not _electric_evidence
            and d.electric_range_km is not None):
        if d.combustion_range_km is None:
            d.combustion_range_km = d.electric_range_km
        d.electric_range_km = None

    # #1970 (@martinbos, Audi Q3 PHEV) — a plug-in keeps the #1316 screen above
    # INERT, because a real HV SoC counts as electric evidence. So a COMBINED
    # cruising range (the dictionary's 153e8c40 "cruising_range_combined", tried
    # by the primary-range and headline chains) that landed on electric_range_km
    # survives there as a phantom: his Q3 showed 150 km (~34 electric + ~116
    # petrol) on the EV range sensor. Key off the SOURCE, not engine_type — a PHEV
    # that ships its real electric range uses a different leaf (0ca40e18 / a named
    # one), so only the combined UUID is reclaimed, and only when the car has fuel,
    # so a pure BEV (combined == electric, no fuel) is untouched. Runs AFTER the
    # #1316 screen on purpose: a pure-combustion car has no SoC, so that screen
    # already moved its range to combustion_range_km and left electric None here,
    # which this guard then skips.
    if (
        has_fuel
        and d.electric_range_km is not None
        and dist_src.get("electric_range_km")
        == "153e8c40-4c6c-3c17-a11b-0ecc35d55b81"
    ):
        d.electric_range_km = None
        dist_src.pop("electric_range_km", None)

    # #1970 restfall — symmetric to the electric guard above, extended to the
    # combined != combustion shape (re-grounding follow-up). A
    # combustion-PRIMARY PHEV (engine_type names a combustion token, or a secondary
    # range + fuel imply one) that ships the combined UUID as its primary lands that
    # figure on combustion_range_km the same way an electric-primary PHEV lands it on
    # electric_range_km. Clear it whenever the car shows electric evidence AND the
    # combined figure is not the real combustion range:
    #   * electric_range_km is None  -> a lone combined phantom (the original case), or
    #   * electric_range_km is set but != combustion_range_km -> the combined SUM sits
    #     in the combustion slot while a real secondary fills electric (e.g. combined
    #     600, secondary 50) — a phantom too, so clear it.
    # KEEP only when combustion_range_km == electric_range_km: that is the fuel-reserve
    # carrier (test_1970_cached_combined_range_heal) where combustion reads 0, so the
    # combined value equals the electric one and the secondary leaf fills electric —
    # there the combined figure is the carrier the cache heal relies on, not a lone
    # phantom. range_km already carries the combined figure either way. A pure-
    # combustion car has no electric evidence, so it is never touched.
    if (
        _electric_evidence
        and d.combustion_range_km is not None
        and dist_src.get("combustion_range_km")
        == "153e8c40-4c6c-3c17-a11b-0ecc35d55b81"
        and (
            d.electric_range_km is None
            or d.electric_range_km != d.combustion_range_km
        )
    ):
        d.combustion_range_km = None
        dist_src.pop("combustion_range_km", None)

    # #1970 — name the leaf the electric range came from. ``_record`` only runs
    # for reads with ``record_as``, and this attribute is assigned from four
    # chains (primary, secondary, headline, export) through ``dist_src``. The
    # cache heal in vehicle_cache.py needs the name to tell a real electric
    # range, carried over a poll that lacked one, from a stored combined figure.
    if d.electric_range_km is not None and dist_src.get("electric_range_km"):
        d.field_source_leaf["electric_range_km"] = dist_src["electric_range_km"]

    # v4.10.0 (#1661, @dasebi91) — base64 UDS envelopes. This car's portal feed
    # carried 43 values of which only 12 mapped; ten of the rest were whole UDS
    # diagnostic responses, and inside them sat the car's own displayed range, its
    # full 12 V battery health cluster, an outside humidity sensor and the
    # odometer — all thrown away because the value was an opaque base64 string.
    # Dispatch is on the DID (see _UDS_KEY_RE), every assignment is fill-if-empty
    # so a brand-native read always wins, and every reading is range-checked: a
    # refused ECU read or a sensor sentinel must never become a plausible value.
    # Envelopes whose DID we do NOT map are deliberately left unconsumed so the
    # Scout keeps reporting them — the catalogue lists 77 and we map eight.
    _uds_seen: dict[str, dict[str, str]] = {}
    _uds_scalars: dict[str, float] = {}
    _uds_ts: str | None = None
    for _key in list(fields):
        _m = _UDS_KEY_RE.search(_key)
        if not _m:
            continue
        _did = _m.group(1).lower()
        if _did in _UDS_SCALAR_DIDS:
            # Bare-number payload (#1767). Marked used on ANY successful decode,
            # sentinel included, so the majority of cars that report 255 stop
            # offering the field; an undecodable payload stays Scout-visible.
            _uds_sval = _uds_bare_scalar(fields.get(_key))
            if _uds_sval is None:
                continue
            _uds_scalars.setdefault(_did, _uds_sval)
            used.add(_key)
            continue
        if _did not in _UDS_HANDLED_DIDS:
            continue
        _params, _cap = _uds_envelope(fields.get(_key))
        if not _params:
            continue
        _uds_seen.setdefault(_did, _params)
        if _cap and (_uds_ts is None or _cap > _uds_ts):
            _uds_ts = _cap
        used.add(_key)

    def _udsf(did: str, param: str, lo: float, hi: float) -> float | None:
        """A UDS param as a float, only when inside its plausible range."""
        val = _to_float((_uds_seen.get(did) or {}).get(param))
        return val if val is not None and lo <= val <= hi else None

    # DIDs 0x4E94-97 "<corner> tire pressure sensor remaining operation time".
    # Fill-if-empty per corner. The value is a single byte, so the screen keeps
    # 0..254 and drops only the not-available sentinel; the unit is unknown
    # (the catalogue documents neither), hence a unitless diagnostic.
    for _sdid, _slot in _UDS_SCALAR_DIDS.items():
        _sval = _uds_scalars.get(_sdid)
        if _sval is None or not 0 <= _sval < _UDS_SCALAR_NOT_AVAILABLE:
            continue
        _sattr = f"tyre_sensor_life_{_slot}"
        if getattr(d, _sattr, None) is None:
            setattr(d, _sattr, int(_sval))

    # DID 0x2AB6 "Calculated_value_range_display" — the range the instrument
    # cluster shows. Primary/secondary DRIVE map straight onto the existing
    # primary/secondary engine range fields, so no drivetrain guess is needed
    # (which drive is electric differs per car); the sum feeds total range. Only
    # trusted when the envelope says the unit is kilometres.
    if (_uds_seen.get("0x2ab6") or {}).get("Param_RangeUnitDispl", "").lower() in (
        "kilometre", "kilometer", "km",
    ):
        _r_sum = _udsf("0x2ab6", "Param_RangeSumDispl", 0, 2000)
        if _r_sum is not None and d.total_range_km is None:
            d.total_range_km = int(_r_sum)
            dist_src["total_range_km"] = _UDS_KM_SOURCE
        _r_pri = _udsf("0x2ab6", "Param_RangePrimaDriveDispl", 0, 2000)
        if _r_pri is not None and d.primary_engine_range_km is None:
            d.primary_engine_range_km = int(_r_pri)
        _r_sec = _udsf("0x2ab6", "Param_RangeSoncoDriveDispl", 0, 2000)
        if _r_sec is not None and d.secondary_engine_range_km is None:
            d.secondary_engine_range_km = int(_r_sec)
            dist_src["secondary_engine_range_km"] = _UDS_KM_SOURCE

    # DID 0x2AF7 "Low_voltage_battery" — the 12 V starter battery. Its state of
    # charge is NOT the traction SoC; see the field comments in models.py.
    _v12 = _udsf("0x2af7", "Param_BatteVolta", 6, 18)
    if _v12 is not None and d.voltage_12v is None:
        d.voltage_12v = round(_v12, 2)
    _s12 = _udsf("0x2af7", "Param_BatteStateOfCharg", 0, 100)
    if _s12 is not None and d.battery_12v_soc_pct is None:
        d.battery_12v_soc_pct = int(_s12)
    _t12 = _udsf("0x2af7", "Param_BatteTempe", -60, 120)
    if _t12 is not None and d.battery_12v_temperature_c is None:
        d.battery_12v_temperature_c = _t12
    _h12 = _udsf("0x2af7", "Param_BatteAgingCapac", 0, 100)
    if _h12 is not None and d.battery_12v_health_pct is None:
        d.battery_12v_health_pct = int(_h12)
    _c12 = _udsf("0x2af7", "Param_BatteCurre", -500, 500)
    if _c12 is not None and d.battery_12v_current_a is None:
        d.battery_12v_current_a = _c12
    # #2840 — the same envelope also carries the internal resistance, its
    # reference value, a second aging figure (power) and the taught-in capacity.
    # On an ID.7 three of the four sit one ``Structure`` level deeper, which
    # _uds_envelope already walks. Text instead of a number is dropped by the
    # float conversion.
    # [Inference] ``Norma`` as the reference value and ``TeachIn`` as a stored,
    # not measured, capacity are read from the parameter names; VW does not
    # document them.
    _r12 = _udsf("0x2af7", "Param_BatteInterResisActua", 0.1, 100)
    if _r12 is not None and d.battery_12v_resistance_mohm is None:
        d.battery_12v_resistance_mohm = _r12
    _n12 = _udsf("0x2af7", "Param_BatteInterResisNorma", 0.1, 100)
    if _n12 is not None and d.battery_12v_resistance_reference_mohm is None:
        d.battery_12v_resistance_reference_mohm = _n12
    _p12 = _udsf("0x2af7", "Param_BatteAgingPower", 0, 100)
    if _p12 is not None and d.battery_12v_power_health_pct is None:
        d.battery_12v_power_health_pct = int(_p12)
    _q12 = _udsf("0x2af7", "Param_TeachInBatteCapac", 1, 300)
    if _q12 is not None and d.battery_12v_taught_capacity_ah is None:
        d.battery_12v_taught_capacity_ah = _q12

    # DID 0x27C3 "Humidity_Sensor_Outside" — ambient air temperature, relative
    # humidity and dew point from one sensor.
    _air = _udsf("0x27c3", "Param_AirTempe", -60, 80)
    if _air is not None and d.outside_temp is None:
        d.outside_temp = _air
    _hum = _udsf("0x27c3", "Param_RelatHumid", 0, 100)
    if _hum is not None and d.outside_humidity_pct is None:
        d.outside_humidity_pct = int(_hum)
    _dew = _udsf("0x27c3", "Param_DewPoint", -60, 60)
    if _dew is not None and d.outside_dew_point_c is None:
        d.outside_dew_point_c = _dew

    # DID 0x2BD "Standard_ambient_conditions" — carries the odometer.
    _km = _udsf("0x2bd", "Param_KmMilea", 0, 3_000_000)
    if _km is not None and d.odometer_km is None:
        d.odometer_km = int(_km)

    # DIDs 0x1E0E / 0x1E0F / 0x1E33 / 0x1E34 — HV pack extremes, same readings
    # the BMS_11 raw signals carry on other cars but with finer resolution.
    _hvmax = _udsf("0x1e0e", "Param_MeasuTempe", -60, 120)
    if _hvmax is not None and d.hv_battery_max_temperature_c is None:
        d.hv_battery_max_temperature_c = _hvmax
    _hvmin = _udsf("0x1e0f", "Param_MeasuTempe", -60, 120)
    if _hvmin is not None and d.hv_battery_min_temperature_c is None:
        d.hv_battery_min_temperature_c = _hvmin
    _cvmax = _udsf("0x1e33", "Param_CellVolta", 1.5, 5.0)
    if _cvmax is not None and d.hv_cell_voltage_max_mv is None:
        d.hv_cell_voltage_max_mv = round(_cvmax * 1000, 1)
    _cvmin = _udsf("0x1e34", "Param_CellVolta", 1.5, 5.0)
    if _cvmin is not None and d.hv_cell_voltage_min_mv is None:
        d.hv_cell_voltage_min_mv = round(_cvmin * 1000, 1)

    # The envelopes carry a genuine per-read capture time. #923 (@Testius007)
    # asked for exactly this anchor and I had to answer that no payload carried
    # one yet; this is that payload. Freshest success node wins, fill-if-empty.
    if _uds_ts and d.last_seen_at is None:
        d.last_seen_at = _epoch_or_iso(_uds_ts) or _uds_ts

    # b1/B3 — derive drivetrain from the data actually present (fixes the
    # #37 class: an EV like the e-up! showing only combustion entities, or a
    # PHEV like the Golf GTE flagged as neither). Additive: only set flags True
    # on a clear signal; never force False, so other channels can still inform it.
    has_e = (d.battery_soc is not None or d.electric_range_km is not None
             or d.charging_state is not None)
    has_c = d.fuel_level is not None or d.combustion_range_km is not None
    # v4.10.0 (#1661, @dasebi91) — a traction pack counts as electric evidence in
    # its own right. That car is an ID.7 reporting a 218 Ah pack at 355.8 V with
    # per-cell voltages and pack temperatures, and it still came out
    # has_battery=False: its portal feed carries no SoC, no electric range and no
    # charging state, so none of the three tests above could fire and the entire
    # EV entity set stayed hidden. That is what the reporter experienced as
    # "missing battery SoC" — the SoC sensor was not missing a value, the car was
    # not recognised as electric at all.
    #
    # The threshold is the legal one: ECE R100 / ISO 6469 define high voltage as
    # above 60 V DC, so a 48 V mild-hybrid system can never satisfy it while any
    # real traction pack does. Deliberately sets has_battery ONLY and leaves
    # is_electric to the SoC/range path below: a pack voltage proves there is a
    # drive battery, but it does not prove the car has no engine, and claiming a
    # PHEV is a pure EV would be a confident wrong answer. Getting the entities to
    # appear is the fix; guessing the drivetrain is not part of it.
    # Kept as its own test rather than folded into has_e, because has_e also
    # drives the is_hybrid / is_electric verdicts further down and a pack must
    # not reach those.
    if (
        d.hv_battery_pack_voltage_v is not None
        and d.hv_battery_pack_voltage_v >= 60
    ):
        d.has_battery = True
    # #1902 (@keylogicjohan's ID.7) — the same class as #1661, for a feed that
    # carries the pack's energy content (REPORT_TYPE_ENERGY_CONTENTS) instead of
    # its voltage: no SoC, range, charging state or pack voltage, so the EV
    # entities stayed hidden although battery_available_kwh and battery_cap_kwh
    # were right there. A capacity in the traction-pack range is the same kind of
    # evidence and gets the same treatment: has_battery only, never is_electric.
    # 5 kWh is well above any 48 V mild-hybrid pack (under 2 kWh) and well below
    # the smallest plug-in hybrid pack.
    if d.battery_cap_kwh is not None and d.battery_cap_kwh >= 5:
        d.has_battery = True
    if has_e:
        d.has_battery = True
    if has_c:
        d.has_combustion = True
    if has_e and has_c:
        d.is_hybrid = True
    elif has_e:
        d.is_electric = True

    # 2026-12-15 — the continuous export switched doors/windows/plug/service/
    # cruising_ranges to ``dataset.[n].field`` and added notifications / speed
    # datasets. Run the fill-if-empty fallback before the Scout snapshot so every
    # consumed leaf is marked used and stops re-reporting.
    _map_2026_12_array_dialect(d)

    # v5.15.0 (#2613) — the flat ``eu_data_act.*`` leaves (no ``.[n]`` index)
    # the continuous export still ships on 5.13.x, which flooded the Vehicle
    # Data Scout (the #2583-#2694 wave). Handled here, right before the Scout
    # snapshot, so every leaf is marked ``used`` and stops re-filing. Families
    # per the #2613 hub:
    #   1. Trip computer ``cycle_data_*`` — the cyclic ("since refuelling")
    #      memory whose distance (``cycle_data_mileage``) is already mapped
    #      above; its siblings map onto the ``cyclic_trip_*`` family with the
    #      SAME scalings as the short_term/long_term reads.
    #      Terminal/ignition status (``clampstate`` observed ``clamp_S_off``;
    #      per-terminal ``clamp_15``/``clamp_s`` state) as raw diagnostics.
    #      ``parking_time`` (an ISO timestamp) is consumed only — its exact
    #      meaning is unconfirmed and a parking_started_at sensor already exists.
    #   3. Driver identity/presence — pure identifiers, consumed (never entities).
    # Both bare and ``eu_data_act.``-prefixed spellings are passed (cars send one
    # or the other, the #1444 lesson). Position (family 2) and raw CAN names
    # (family 4) are deliberately NOT touched: position stays redacted-but-
    # surfaced for #2661, opaque CAN leaves stay in discovery.

    def _euda(*names: str) -> str | None:
        return first(*[n for raw in names for n in (raw, f"eu_data_act.{raw}")])

    # Family 1 — cyclic trip computer (siblings of cycle_data_mileage above).
    _cy_spd = _to_float(_euda("cycle_data_average_speed"))
    if _cy_spd is not None and _cy_spd >= 0 and d.cyclic_trip_avg_speed_kmh is None:
        d.cyclic_trip_avg_speed_kmh = _cy_spd
    _cy_tt = _to_int(_euda("cycle_data_travel_time"))
    if _cy_tt is not None and _cy_tt >= 0 and d.cyclic_trip_duration_min is None:
        d.cyclic_trip_duration_min = _cy_tt
    _cy_sm = _to_int(_euda("cycle_data_start_mileage"))
    if _cy_sm is not None and _cy_sm >= 0 and d.cyclic_trip_start_mileage_km is None:
        d.cyclic_trip_start_mileage_km = _cy_sm
    _cy_fuel = _to_float(_euda("cycle_data_average_fuel_consumption"))
    if _cy_fuel is not None and _cy_fuel >= 0 and d.cyclic_trip_avg_fuel_consumption_l_100km is None:
        d.cyclic_trip_avg_fuel_consumption_l_100km = _cy_fuel / 10
    _cy_el = _to_float(_euda("cycle_data_average_electr_engine_consumption"))
    if _cy_el is not None and _cy_el >= 0 and d.cyclic_trip_avg_electric_consumption_kwh_100km is None:
        d.cyclic_trip_avg_electric_consumption_kwh_100km = _cy_el / 10
    _cy_aux = _to_float(_euda("cycle_data_average_aux_consumer_consumption"))
    if _cy_aux is not None and _cy_aux >= 0 and d.cyclic_trip_avg_aux_consumption_kwh_100km is None:
        d.cyclic_trip_avg_aux_consumption_kwh_100km = _cy_aux / 10
    _cy_gas = _to_float(_euda("cycle_data_average_gas_consumption"))
    if _cy_gas is not None and _cy_gas >= 0 and d.cyclic_trip_avg_gas_consumption_kg_100km is None:
        d.cyclic_trip_avg_gas_consumption_kg_100km = _cy_gas / 10
    _cy_rec = _to_float(_euda("cycle_data_average_recuperation"))
    if _cy_rec is not None and _cy_rec >= 0 and d.cyclic_trip_avg_recuperation_kwh_100km is None:
        d.cyclic_trip_avg_recuperation_kwh_100km = _cy_rec / 10
    _cy_rg = _to_float(_euda("cycle_data_range_gain_distance"))
    if _cy_rg is not None and _cy_rg >= 0 and d.cyclic_trip_range_gain_km is None:
        d.cyclic_trip_range_gain_km = _cy_rg * 0.1
    _cy_ze = _to_float(_euda("cycle_data_zero_emission_distance"))
    if _cy_ze is not None and _cy_ze >= 0 and d.cyclic_trip_zero_emission_km is None:
        d.cyclic_trip_zero_emission_km = _cy_ze * 0.1

    # short_term average speed fills the existing last-trip speed (the repo
    # already treats short_term_data as the last trip: mileage/time above).
    _st_spd = _to_float(_euda("short_term_data_average_speed"))
    if _st_spd is not None and _st_spd >= 0 and d.last_trip_avg_speed_kmh is None:
        d.last_trip_avg_speed_kmh = _st_spd

    # Terminal/ignition status (raw diagnostic strings) + parking-start stamp.
    _clamp = _euda("clampstate")
    if _clamp is not None and d.terminal_state is None:
        d.terminal_state = str(_clamp)
    _c15 = _euda("clamp_15.state")
    if _c15 is not None and d.terminal_15_state is None:
        d.terminal_15_state = str(_c15)
    _cs = _euda("clamp_s.state", "clamp_s.clamp_s.state")
    if _cs is not None and d.terminal_s_state is None:
        d.terminal_s_state = str(_cs)
    # #2742 (@Garyabarker1981-design, ID.7) / #2706 (@Ozoneor, VW e-up!) — the
    # continuous export also carries the live vehicle position in two undocumented
    # shapes the bracketed-``persLocation`` parser above does not read: a STRUCTURED
    # form (``location.latitude.value`` + ``location.longitude.value``, each with a
    # ``.state`` of ``"VALID"`` and a top-level ``location_valid`` flag — ID.7) and
    # a FLAT form (``latitude`` / ``longitude`` leaves — e-up!). Wire both into the
    # SAME latitude/longitude the device_tracker already reads, FILL-IF-EMPTY so
    # ``persLocation`` and the brand-native / vw.de channels keep winning. The
    # guards are the persLocation ones (float, in-range, not 0/0, via
    # ``_coord_pair``, which also scales the integer microdegrees an ID.7 sends);
    # a value in any other scale is dropped rather than placed. The
    # structured form is additionally gated on its own validity flag. Redaction is
    # inherited — these feed d.latitude/d.longitude, which diagnostics already
    # redact for the persLocation pin (the key-name ``_GPS_KEYS`` scrub), so
    # surfacing the pin adds no new path for a coordinate to leave un-redacted.
    # Fill only when there is NO position at all (both axes empty), never
    # overwriting a persLocation / brand-native fix or a half-set one.
    if d.latitude is None and d.longitude is None:
        _loc_valid = str(_euda("location_valid") or "").strip().lower()
        _lat_state = str(_euda("location.latitude.state") or "").strip().upper()
        _lon_state = str(_euda("location.longitude.state") or "").strip().upper()
        # An explicit "invalid" from ANY signal vetoes the pin and the heading:
        # the reporter (#2742) asked for location_valid to ignore bad readings, and
        # an INVALID axis state is the portal saying the fix is unusable. A veto
        # overrides a positive signal elsewhere, and applies to the flat form too,
        # so a car that flags its position bad never gets pinned from either shape.
        _pos_invalid = (
            _loc_valid in ("false", "0", "invalid")
            or _lat_state == "INVALID"
            or _lon_state == "INVALID"
        )
        _struct_valid = (
            _loc_valid in ("true", "1", "valid")
            or (_lat_state == "VALID" and _lon_state == "VALID")
        ) and not _pos_invalid
        _s_lat, _s_lon = _coord_pair(
            _euda("location.latitude.value"), _euda("location.longitude.value")
        )
        _f_lat, _f_lon = _coord_pair(_euda("latitude"), _euda("longitude"))
        _chosen: tuple[float, float, str] | None = None
        if _struct_valid and _s_lat is not None and _s_lon is not None:
            _chosen = (_s_lat, _s_lon, "location.latitude.value")
        elif not _pos_invalid and _f_lat is not None and _f_lon is not None:
            # The flat form (e-up!, #2706) carries no validity flag and relies on
            # the range/0-0 guard, like persLocation — but an explicit negative
            # signal, if the car sent one, still vetoes it.
            _chosen = (_f_lat, _f_lon, "latitude")
        if _chosen is not None:
            d.latitude, d.longitude, _stamp_leaf = _chosen
            # Pair the pin with ITS OWN capture time, like the persLocation writer.
            if field_ts:
                for _cand in (_stamp_leaf, f"eu_data_act.{_stamp_leaf}"):
                    if _cand in field_ts:
                        _iso = _epoch_or_iso(str(field_ts[_cand]))
                        if _iso:
                            d.position_captured_at = _iso
                        break
        if d.heading is None and not _pos_invalid:
            _heading_deg = _to_int(_euda("location.heading.value", "direction"))
            if _heading_deg is not None and 0 <= _heading_deg <= 360:
                d.heading = _heading_deg % 360
    # Consume the remaining family-1 twins (redundant / unit-undocumented), the
    # parking-start timestamp (uncertain semantics; a parking_started_at sensor
    # already exists and is fed elsewhere), and the family-3 identity leaves so
    # they leave the Scout. Read-and-discard. The position leaves are consumed here
    # too — whether or not the block above placed a pin (e.g. persLocation already
    # had) — so a car that ships them never re-files them to the Scout.
    # ``setting_zone_enabled_*_second_`` are second-row climate-zone flags distinct
    # from the mapped ``setting_zone_enabled_rear_{left,right}`` — consumed,
    # semantics unconfirmed.
    _euda(
        "clamp_15.value", "clamp_s.value", "clamp_s.is_set",
        "parking_time",
        "actuation",
        "drivers_presence", "number_offline_users", "phone_number_list_hash",
        "profile_state_report.active_profile",
        "latitude", "longitude", "altitude", "direction", "precision",
        "location.latitude.value", "location.longitude.value",
        "location.latitude.state", "location.longitude.state",
        "location.altitude.value", "location.altitude.state",
        "location.heading.value", "location.heading.state",
        "location_valid",
        "setting_zone_enabled_rear_left_second_",
        "setting_zone_enabled_rear_right_second",
    )
    # vehicle_user_lists.[n].{user_id,profile_hash} — indexed identifiers; any
    # index, either spelling.
    for _k in list(fields):
        _bare = _k[len("eu_data_act."):] if _k.startswith("eu_data_act.") else _k
        if _bare.startswith("vehicle_user_lists"):
            used.add(_k)

    # a12 — surface the long tail: portal fields we did NOT consume this poll.
    # Debug-only, zero behaviour change. Feeds the Vehicle Data Scout and tells
    # us exactly which dictionary entries to add next, from REAL payloads —
    # beats a hand-maintained static dict that silently drops unknown fields.
    # v2.18.1 carve-out: drop envelope/identity/UUID repetition (see
    # _is_envelope_noise) — everything with a real field name still surfaces.
    unmapped = sorted(
        k for k in fields if k not in used and not _is_envelope_noise(k)
    )
    if unmapped:
        _LOGGER.debug(
            "EU Data Act: %d unmapped portal field(s): %s",
            len(unmapped), ", ".join(unmapped[:40]),
        )
        # b1/A6 — raw field discovery (same detection, both worlds): expose the
        # unmapped fields + their REAL values so the user can see everything the
        # backend sent, on one disabled diagnostic sensor. Capped to keep the
        # attribute payload sane; the debug log above already records the count.
        # PRIVACY (#718 et al.): the portal dataset carries the account UUID
        # (user_id) and the VIN as data fields. They are NOT suppressed from
        # discovery — the field NAMES stay so the Scout still surfaces them — but
        # their VALUES are redacted here, because this diagnostic attribute
        # otherwise exposes the REAL account UUID + full VIN (the Scout issue
        # itself already masks both). Match on the leaf name so both the bare
        # (`vin`) and container-qualified (`eu_data_act.vin`) spellings redact.
        if contested:
            d.contested_fields = {k: sorted(v) for k, v in contested.items()}
        # Credential-shaped fields are withheld entirely rather than redacted:
        # a redacted value still leaves the NAME in discovery, and a name in
        # discovery is a promise to map it one day. See _CREDENTIAL_FIELDS.
        withheld = [k for k in unmapped if k.rsplit(".", 1)[-1] in _CREDENTIAL_FIELDS]
        if withheld:
            _LOGGER.debug(
                "EU Data Act: withholding %d credential field(s) from discovery: %s",
                len(withheld), ", ".join(withheld),
            )
        def _discovery_value(key: str) -> str:
            """The value the Scout shows, annotated with its source UUID.

            #1100-#1117 — a generic leaf like ``open`` is shared by ~10 distinct
            content-UUIDs (doors, windows, sunroof, trunk, bonnet), so a report
            that says only ``open: true`` is literally the same row for every
            reporter and cannot be acted on — ten people filed exactly that row
            in one day. Naming the UUID makes each report identifiable and lets
            us map the field the moment one of them is pinned down. The field
            NAME is untouched (mappings key on it); only the displayed value
            gains the suffix.

            #2204 — looked up by the exact name only. The fallback to the last
            name segment gave ``battery_level.value`` the UUIDs of all points
            named just ``value`` and ``battery_level.state`` those of all
            points named ``state``: keys of other points, shown as the field's
            own. A name without a recorded UUID now shows its value alone.
            """
            if key.rsplit(".", 1)[-1] in ("user_id", "vin"):
                return "<redacted>"
            raw_value = str(fields[key])
            uuids = (field_uuids or {}).get(key)
            if not uuids:
                return raw_value
            # Short form: the first 8 hex chars identify the dictionary entry.
            marks = ", ".join(sorted(u.split("-")[0] for u in uuids))
            return f"{raw_value} (uuid {marks})"

        d.raw_unmapped_fields = {
            k: _discovery_value(k)
            for k in unmapped[:_RAW_FIELD_CAP]
            if k.rsplit(".", 1)[-1] not in _CREDENTIAL_FIELDS
        }
        if len(unmapped) > _RAW_FIELD_CAP:
            _LOGGER.debug(
                "EU Data Act: raw-discovery capped at %d of %d fields",
                _RAW_FIELD_CAP, len(unmapped),
            )

    return d


# ── The connector ──────────────────────────────────────────────────────────

def _raise_if_server_error(status: object, brand: str) -> None:
    """#1848 — raise the 5xx class for a server error during the sign-in.

    A server error is not a step the user could take. Raised as a refusal
    it asked for a new sign-in and was never retried, and on VW and Audi
    EU it was handed on as the attestation refusal; as
    ``UpstreamUnavailableError`` it is retried until the portal answers
    again. Only an int counts, since test doubles may carry anything.
    """
    if isinstance(status, int) and not isinstance(status, bool) and status >= 500:
        raise UpstreamUnavailableError(status, brand=brand)


class EUDataActConnector:
    """Cookie-authenticated VW EU Data Act portal client.

    Lifecycle: ``await login(email, password)`` once (populates the shared
    aiohttp session's cookie jar), then ``await get_vehicle_data(vin)`` per
    poll. ``login`` is re-invoked automatically by the caller on 401/403.
    """

    def __init__(
        self,
        session: ClientSession,
        *,
        brand: str = "volkswagen",
        country: str = "de",
        language: str = "de",
        access_token: str | None = None,
    ) -> None:
        # v4.12.1 — single-flight login state. One connector is shared by every
        # vehicle on an entry (built once in cariad/api/base.py) while the
        # coordinator reads each VIN concurrently, and seven call sites across
        # the brand clients re-login on a 401. Nothing serialised them, so a
        # multi-car account could fire several simultaneous logins at the portal
        # for one identity. See ``login`` for what the generation counter buys.
        self._login_lock: asyncio.Lock = asyncio.Lock()
        self._login_gen: int = 0
        self._login_error: BaseException | None = None
        self._session = session
        # #1848 — the brand as the user knows it, for messages that reach
        # the UI; ``_state`` below is the portal's country__language__brand
        # handshake value and reads as noise there.
        self._brand_label = brand.lower()
        cfg = _EUDA_BRANDS.get(brand.lower())
        if cfg is None:
            # Unknown brand → VW client with a brand-derived state suffix.
            # Handshake-valid; account-level coverage lands in a later release.
            cfg = {**_EUDA_VW, "state_brand": brand.upper()}
            _LOGGER.debug(
                "EU Data Act: no verified portal config for brand %r — "
                "falling back to the VW client with state suffix %s",
                brand, cfg["state_brand"],
            )
        self._client_id = cfg["client_id"]
        self._scope = cfg["scope"]
        self._state = f"{country}__{language}__{cfg['state_brand']}"
        # #465 — the brand ENUM for the portal brand-login servlet's ``brand=``
        # param, and the locale for its Referer. Stored so _portal_authorize_url
        # can ask the servlet which IdP this brand uses (old vs migrated).
        self._state_brand = cfg["state_brand"]
        self._country = country
        self._language = language
        self.logged_in = False
        # v2.12.2 — last per-poll data outcome, read by the coordinator to
        # raise/clear the "no vehicle data" repair issue:
        #   ""          → data mapped successfully
        #   "no_request" → metadata 404/500 / no data-request set up (or a
        #                  VW-side portal outage at the metadata layer)
        #   "empty"      → request exists but the portal delivered no dataset
        self.last_no_data_reason: str = ""
        # #465/#1027 — last actionable sign-in interstitial the portal login hit
        # (e.g. "terms_and_conditions"). A SUPPLEMENTARY portal fails PAST setup,
        # at runtime, so the setup-path Repair never fires; the coordinator reads
        # this each poll and surfaces the matching Repair. "" once login succeeds.
        self.last_login_interaction: str = ""
        # v2.13.0 — device-code/QR Bearer mode. When set, every proxy_api call
        # authenticates via ``Authorization: Bearer <token>`` (the device-grant
        # access_token, aud=portal client) instead of the cookie-scrape session,
        # and login() becomes a no-op. None → legacy cookie mode (unchanged).
        self._bearer: str | None = access_token
        # P1-5 — optional raw-dataset archive hook. When the user opts into the
        # diagnostic archive, the coordinator sets this to a fire-and-forget
        # callback ``(vin, raw_zip_bytes, filename) -> None`` that schedules a
        # bounded on-disk write in an executor. Left None (the default) means no
        # raw bytes ever touch the disk. Kept as a plain callback so the
        # connector stays Home-Assistant-free.
        self.on_raw_dataset: Callable[[str, bytes, str], None] | None = None
        # --- Stage-0 observability (surfaced as diagnostic sensors via
        # coordinator._enrich; #465/#1273). None/0 until the relevant event. ---
        # _last_soft_status: HTTP status of the most recent soft _get_json that
        # returned None, so get_vehicle_data can tell a 404 "not provisioned yet"
        # (→ delivery_not_ready) apart from a 5xx/429 portal outage (→ portal_error).
        self._last_soft_status: int | None = None
        # #1969 — throttling observability, and the reason it is PUBLIC like
        # ``last_no_data_reason``: the diagnostics download reads attributes off
        # this object by name, so a leading underscore would have made it a
        # field nobody can see. (``_last_soft_status`` above claims in its own
        # comment to be "surfaced as diagnostic sensors" and is in fact read
        # nowhere outside this module — measured, 31.10.2026. Not fixed here,
        # but not repeated either.)
        #
        # The open question these answer is whether this portal ever sends US a
        # short ``Retry-After``. It was measured from the outside by a reader of
        # the same portal, never on our own traffic, and a guess about a rate
        # limit is how a poll loop gets paced wrongly. One user's diagnostics
        # file now settles it: a count above zero with no seconds recorded means
        # we are throttled and told nothing; a count of zero means this has
        # never happened to us at all.
        self.throttle_count = 0
        self.last_retry_after_s: int | None = None
        self.last_throttle_honoured: bool | None = None
        # #1740 — the login-redirect allowlist is fail-closed, which is the right
        # direction for a step carrying a password and the wrong one to ship
        # blind: if the host list is ever wrong about a real flow, nobody gets
        # through. A silent fallback to the old permissive behaviour is NOT the
        # answer — whoever can trigger a foreign redirect would simply trigger
        # the fallback, and a gate with a bypass is not a gate. What makes
        # fail-closed safe to ship is that a wrong list becomes VISIBLE within
        # one poll instead of arriving as a bug report weeks later.
        #
        # Hosts only, never the URL. A refused login URL can carry ``code`` and
        # ``state``; the same rule the transport-error field below follows.
        self.refused_login_hosts: set[str] = set()
        self.refused_login_host_count = 0
        # #1932/#1933 — a soft miss that never got a response AT ALL. The
        # handler for (TimeoutError, ClientConnectionError) returned None
        # without touching _last_soft_status, so a portal we could not reach
        # was indistinguishable from one that answered "404, not provisioned".
        #
        # Measured, not inferred: on 2026-10-22 VW let the portal's TLS
        # certificate expire (NotAfter 23:59:59 UTC, renewed by ~08:25 UTC the
        # next morning). aiohttp raises ClientConnectorCertificateError for
        # that, which is a ClientConnectionError subclass, so every poll took
        # the branch above and the log told people to "enable the continuous
        # data request" — for a request that was alive and still producing
        # files. Users deleted working requests on that advice.
        #
        # Holds the exception CLASS name only. Never the message: a transport
        # error's __str__ can carry the full request URL.
        self._last_soft_transport_error: str | None = None
        # StartDate (ISO-8601) of the currently-active data request — i.e. WHEN the
        # portal data request was created. Refreshed each poll from the metadata.
        self.data_request_started_at: str | None = None
        # WHEN the portal last returned no usable data + HOW OFTEN it has this
        # session; last_snapshot_at is the inverse (when a real dataset last parsed).
        self.last_no_data_at: str | None = None
        self.no_data_count: int = 0
        self.last_snapshot_at: str | None = None
        # #465 — the portal's own ``createdOn`` of the dataset file we last read
        # (ISO-8601 UTC), NOT the time of our poll. ``last_snapshot_at`` moves on
        # every successful poll, even when the portal handed us the very same
        # file again; this one only moves when the portal produced a new file, so
        # a user can tell a fresh delivery from a re-read. None when the chosen
        # file's listing entry carried no readable creation time.
        self.last_dataset_created_at: str | None = None
        # #2209 - how many ``_no_content_found`` placeholders the last listing
        # held that are NEWER than the file we read (all of them when no file
        # was read). None until a listing held a placeholder or a file with a
        # creation time was read.
        self.last_newer_empty_files: int | None = None
        # v4.7.11 (#465 BooM80) — last dataset's field-delivery honesty. VW's
        # EU-DA export can ship a data point's NAME + capture timestamp but omit
        # the ``value`` (BooM80's official export: 10 names, only 3 valued), so
        # the raw feed reads "complete" while most fields carry nothing. Reset
        # per parse in get_vehicle_data. ``last_valued_count`` /
        # ``last_valueless_count`` are the full distinct totals (the "N of M"
        # ratio); ``last_valueless_fields`` is a sorted, capped sample of the
        # empty names for triage. Read-only observability, no behaviour change.
        self.last_valued_count: int = 0
        self.last_valueless_count: int = 0
        self.last_valueless_fields: list[str] = []

    @staticmethod
    def _now_iso() -> str:
        """UTC now as an ISO-8601 string (the TIMESTAMP sensors parse this)."""
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).isoformat()

    def _note_no_data(self, reason: str) -> None:
        """Record a no-data poll outcome: reason + timestamp + running count.

        Every early no-data return in ``get_vehicle_data`` funnels through here so
        the diagnostic sensors (last no-data time / count) stay in one place.
        """
        self.last_no_data_reason = reason
        self.last_no_data_at = self._now_iso()
        self.no_data_count += 1

    def _note_data_ok(self) -> None:
        """Record a successful dataset poll: clear the reason, stamp the snapshot."""
        self.last_no_data_reason = ""
        self.last_snapshot_at = self._now_iso()

    def _record_field_delivery(self, delivery: dict[str, set[str]]) -> None:
        """Reset + store the last dataset's field-delivery honesty (#465 BooM80).

        ``delivery`` is filled by ``_walk_fields``: ``"valued"`` = distinct
        ``dataFieldName``s VW delivered a value for, ``"valueless"`` = distinct
        names it shipped with a capture timestamp but no ``value``. Called on
        EVERY parse (before the empty-dataset early return) so the counters can
        never present a prior poll's ratio as the current one. The value-less
        names are still never surfaced as readings — this is visibility only.
        """
        valued = delivery.get("valued") or set()
        valueless = delivery.get("valueless") or set()
        self.last_valued_count = len(valued)
        self.last_valueless_count = len(valueless)
        self.last_valueless_fields = sorted(valueless)[:_VALUELESS_FIELD_CAP]

    def set_bearer(self, token: str) -> None:
        """Inject / refresh the device-grant access_token for Bearer mode.

        Switches the connector to header auth and marks it logged-in without a
        cookie-scrape login(). Called on auth and after every token refresh so
        the long-lived connector never carries a stale bearer (which would 401
        mid-poll)."""
        self._bearer = token
        self.logged_in = True
        self.last_login_interaction = ""

    async def _portal_authorize_url(self, headers: dict[str, str]) -> str | None:
        """Ask the portal's brand-login servlet for this brand's authorize URL.

        Mirrors the portal login button (#465): GET
        ``/services/redirect/authentication?brand=<ENUM>&method=login`` with
        redirects OFF and read the 302 ``Location``. That response sets the
        ``login_nonce`` (migrated brands) + ``affinity`` cookies in the jar, and
        the Location names the per-brand authorize URL on the right identity
        host — new (group.identity) for Audi/Škoda/Bentley, old for the rest.
        Returns the validated authorize URL, or None when the servlet does not
        answer with a usable one (transient failure, non-redirect, or an
        off-host Location); the caller then falls back to the self-built URL.
        Only the status/exception is logged — never the URL, nonce or cookies.
        """
        query = urlencode({"brand": self._state_brand, "method": "login"})
        referer = f"{_PORTAL_BASE}/{self._country}/{self._language}/login.html"
        try:
            async with self._session.get(
                f"{_PORTAL_BASE}{_AUTH_START_PATH}?{query}",
                headers={**headers, "Referer": referer},
                allow_redirects=False,
                timeout=ClientTimeout(total=_TIMEOUT_S),
            ) as resp:
                status = resp.status
                location = resp.headers.get("Location", "")
        except (TimeoutError, ClientConnectionError) as err:
            # Transient portal/network trouble starting the flow — not an auth
            # problem. For a MIGRATED brand (#465 crosscheck) the self-built
            # fallback cannot set login_nonce, so swallowing this would turn a
            # transient blip into a permanent-looking auth/interaction error;
            # raise it as the transient it is so the coordinator retries. For a
            # non-migrated brand the self-built URL still works — fall back.
            if self._brand_label in _MIGRATED_BRANDS:
                _LOGGER.debug(
                    "EU Data Act portal: brand-login servlet request failed (%s) "
                    "for migrated brand %s; treating as a transient outage",
                    type(err).__name__, self._brand_label,
                )
                raise UpstreamUnavailableError(
                    504, brand=self._brand_label
                ) from err
            _LOGGER.debug(
                "EU Data Act portal: brand-login servlet request failed (%s); "
                "falling back to the self-built authorize URL",
                type(err).__name__,
            )
            return None
        if self._brand_label in _MIGRATED_BRANDS:
            # Same reasoning as the timeout path above: a migrated brand's
            # callback refuses the self-built old-host URL, so a transient 5xx
            # from the servlet must retry as the outage it is rather than fall
            # back to a URL the portal will reject (#2890). A non-5xx
            # non-redirect (e.g. 403/404) is a genuine portal state and still
            # falls through to the fallback below.
            _raise_if_server_error(status, self._brand_label)
        if status not in _REDIRECT_STATUSES or not location:
            _LOGGER.debug(
                "EU Data Act portal: brand-login servlet did not redirect "
                "(HTTP %s); falling back to the self-built authorize URL",
                status,
            )
            return None
        authorize_url = _authorize_url_from_redirect(location)
        if authorize_url is None:
            _LOGGER.debug(
                "EU Data Act portal: brand-login servlet redirect was not a "
                "usable authorize URL; falling back to the self-built one"
            )
        return authorize_url

    async def _follow_login_redirects(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: Any = None,
    ) -> tuple[str, str, int]:
        """Walk the login redirect chain by hand, stopping at the callback.

        The portal's ``/services/callbacklogin`` is where the authenticated
        session cookie is set; it then redirects to an AEM content page we
        have no use for. aiohttp's own redirect following cannot stop there,
        so the chain is walked here and returned as soon as the callback has
        answered — the cookie is already in the jar by then.

        Reported and first implemented by @VWGroupDatahub, who maintains the
        portal side; the same change is in the reference integrations they
        point maintainers at. Returns ``(url, html, status)`` exactly like the
        ``async with`` blocks it replaces, so callers are unchanged otherwise.
        """
        current_method = method.upper()
        current_url = url
        current_headers = dict(headers or {})
        current_data = data
        portal_host = urlparse(_PORTAL_BASE).netloc

        for _hop in range(_MAX_LOGIN_REDIRECTS):
            request = (
                self._session.post
                if current_method == "POST"
                else self._session.get
            )
            kwargs: dict[str, Any] = {
                "headers": current_headers,
                "allow_redirects": False,
                "timeout": ClientTimeout(total=_TIMEOUT_S),
            }
            if current_data is not None:
                kwargs["data"] = current_data

            async with request(current_url, **kwargs) as resp:
                response_url = str(resp.url)
                response_html = await resp.text(errors="replace")
                status = resp.status
                location = resp.headers.get("Location", "")

            parsed = urlparse(response_url)
            if (
                parsed.netloc == portal_host
                and parsed.path.rstrip("/") == _PORTAL_CALLBACK_PATH
            ):
                _LOGGER.debug(
                    "EU Data Act portal: login chain stopped at the callback"
                    " — the session cookie is set, the page behind it is not"
                    " fetched"
                )
                return response_url, response_html, status

            if status not in _REDIRECT_STATUSES or not location:
                return response_url, response_html, status

            next_url = urljoin(response_url, location)
            next_parsed = urlparse(next_url)
            if next_parsed.scheme != "https":
                # Never step off TLS mid-login, and never hand a credentialed
                # header set to a custom scheme. Stop with what we have and
                # let the caller's classifier judge the landing.
                _LOGGER.debug(
                    "EU Data Act portal: refusing a non-https login redirect"
                )
                return response_url, response_html, status

            if not _is_login_host(next_parsed.netloc):
                # The operator's own guard, adopted from his reference
                # implementation (see the note on ``_LOGIN_HOSTS``). A hop out of
                # {identity provider, portal} is refused rather than followed,
                # and refused LOUDLY rather than returned softly: handing a
                # foreign landing to the classifier below is itself one of the
                # three ways this leaked, alongside the 307/308 body and the
                # Referer. The request is never made, so none of the three can
                # happen.
                #
                # Fail-closed on purpose. If the operator moves the identity
                # provider or the portal to a new host, every login stops here
                # with the refused host in the message — which is the right
                # failure for a step that carries a password, and the reason the
                # host is named: it turns "login broken" into one grep.
                _refused = (next_parsed.netloc or "?").lower()
                self.refused_login_hosts.add(_refused)
                self.refused_login_host_count += 1
                # WARNING, not debug. A user locked out by a wrong host list must
                # find the reason and the remedy in their own log rather than
                # filing "login broken" — the host is the one thing needed to fix
                # the list, and it is safe to print where the URL is not.
                _LOGGER.warning(
                    "EU Data Act portal: refused a login redirect to %s. The"
                    " login chain may only reach the identity provider or the"
                    " portal, so this hop was not followed and no credentials"
                    " were sent to it. If this host is legitimate — the operator"
                    " moving a login endpoint would look exactly like this —"
                    " please report it with this host name; it is the only"
                    " missing piece.",
                    _refused,
                )
                raise AuthenticationError(
                    "EU Data Act portal: refusing a login redirect to an"
                    f" unexpected host ({_refused}) — the chain"
                    " may only reach the identity provider or the portal"
                )

            if next_parsed.netloc != parsed.netloc:
                # Cross-host hop: drop anything credential-bearing we were
                # asked to carry. Session cookies travel in the jar, which is
                # host-scoped already.
                current_headers = {
                    k: v
                    for k, v in current_headers.items()
                    if k.lower() not in ("authorization", "cookie")
                }
            current_headers = {
                k: v
                for k, v in current_headers.items()
                if k.lower() != "referer"
            }
            current_headers["Referer"] = response_url

            if status in (301, 302, 303):
                # Same rule a browser applies: the body belongs to the first
                # request only. Re-posting credentials to the next hop is how
                # a password ends up somewhere it was never meant to go.
                current_method = "GET"
                current_data = None
            current_url = next_url

        raise AuthenticationError(
            "EU Data Act portal: login exceeded "
            f"{_MAX_LOGIN_REDIRECTS} redirects"
        )

    async def _skip_marketing_consent_landing(
        self, landing_url: str, headers: dict[str, str]
    ) -> tuple[str, str, int] | None:
        """Auto-continue past the OPTIONAL marketing-consent interstitial.

        Port of ``idk._skip_marketing_consent`` (evcc PR #29980) to the EU Data
        Act portal channel. The marketing-consent page's URL carries an OIDC
        ``callback=`` param; following it completes the login on the "not now"
        path — no marketing scopes granted, nothing accepted. The newer
        single-page variant without a callback is declined by
        ``_decline_marketing_consent_page`` instead. Returns the new
        ``(landing_url, html, status)`` on success, or ``None`` when the landing
        is NOT a marketing page, carries neither shape, or the follow fails — the
        caller then falls through to the existing ``MarketingConsentError`` (safe,
        no regression). The legal T&C page is intentionally NOT handled here — it
        has no "not now" path and auto-accepting it would assert legal consent on
        the user's behalf.
        """
        url_l = landing_url.lower()
        if not any(m in url_l for m in _CONSENT_MARKERS):
            return None
        callback = parse_qs(urlparse(landing_url).query).get("callback", [""])[0]
        if not callback:
            skip_request = _marketing_consent_skip_request(landing_url)
            if skip_request is not None:
                return await self._decline_marketing_consent_page(
                    landing_url, *skip_request, headers=headers,
                )
            _LOGGER.debug(
                "EU Data Act portal: marketing-consent page at %s has no callback"
                " — cannot auto-skip, leaving it to the classifier",
                _safe_url(landing_url),
            )
            return None
        cb_url = urljoin(landing_url, callback)
        # The callback is named by the page we landed on, i.e. by a remote
        # party, and we then FETCH it with the login headers attached. Pin it
        # before following: an absolute ``callback=https://elsewhere/`` would
        # otherwise send a request from the user's Home Assistant to a host of
        # someone else's choosing. Both reference implementations the portal
        # operator points maintainers at validate this target, and the
        # ioBroker one added exactly this check on 2026-10-08.
        #
        # Deliberately generous, because a false refusal is the more likely
        # harm: it ends the login in MarketingConsentError, and that is certain
        # where the diversion is hypothetical. Three things are accepted —
        #   * the host that served the consent page itself. A callback that
        #     resolves there is not a diversion; we are already talking to it,
        #     and this is what every RELATIVE callback resolves to.
        #   * vwgroup.io and its subdomains, which is where the measured
        #     callbacks point (identity.vwgroup.io/oidc/v1/...) and where the
        #     brand IDPs live (cupraid, skodaid, audi-id).
        #   * the portal's own host.
        # Anything else, and anything not https, falls through to the
        # classifier exactly as a missing callback already does.
        _landed_host = urlparse(landing_url).hostname or ""
        if not is_https_on_domains(
            cb_url, _landed_host, "vwgroup.io", urlparse(_PORTAL_BASE).hostname or "",
        ):
            _LOGGER.debug(
                "EU Data Act portal: the consent page at %s named an off-domain"
                " callback target — not following it, leaving the verdict to the"
                " classifier",
                _safe_url(landing_url),
            )
            return None
        try:
            result = await self._follow_login_redirects(
                "GET", cb_url, headers=headers,
            )
        except Exception as exc:  # noqa: BLE001
            # No exc_info: an aiohttp client error's str() can embed the raw
            # callback URL (code / relayState). Log only the exception TYPE. (#1355)
            _LOGGER.debug(
                "EU Data Act portal: marketing-consent auto-skip failed (%s)",
                type(exc).__name__,
            )
            return None
        # DEBUG, not INFO: this is a silent "not now" no-op the user can't act on
        # (nothing granted, nothing accepted) and VW injects the page on many
        # otherwise-normal logins — at INFO it would be recurring log noise.
        _LOGGER.debug(
            "EU Data Act portal: skipped optional marketing consent "
            "(followed callback, granted no marketing scopes)"
        )
        return result

    async def _decline_marketing_consent_page(
        self,
        page_url: str,
        skip_url: str,
        fields: list[tuple[str, str]],
        *,
        headers: dict[str, str],
    ) -> tuple[str, str, int] | None:
        """Press "not now" on the single-page marketing question, once.

        One POST of ``relayState`` and ``state`` to the page's own ``/skip``
        path, sent by hand without following redirects, with Referer and Origin
        on the identity host the way the page's own form sends them. Only a
        redirect counts as declined; its target must pass the same https and
        host allowlist as every other login hop before the remaining chain is
        walked to the portal callback. Origin is not carried past the POST — a
        browser drops it on the GET that follows a redirect.

        Called at most once per login, from the single place the landing is
        checked. If the page comes back after the POST, the result is returned
        unchanged and the caller's classifier raises ``MarketingConsentError``:
        there is no second POST and no loop. Any failure returns ``None``, which
        leaves the original landing to the same classifier. Nothing is granted
        on the user's behalf; the legal terms page is not handled here.
        """
        page = urlparse(page_url)
        post_headers = {
            k: v for k, v in headers.items() if k.lower() not in ("referer", "origin")
        }
        post_headers["Referer"] = page_url
        post_headers["Origin"] = f"https://{page.netloc}"
        try:
            async with self._session.post(
                skip_url,
                data=fields,
                headers=post_headers,
                allow_redirects=False,
                timeout=ClientTimeout(total=_TIMEOUT_S),
            ) as resp:
                status = resp.status
                location = resp.headers.get("Location", "")
            if status not in _REDIRECT_STATUSES or not location:
                _LOGGER.debug(
                    "EU Data Act portal: declining the marketing question at %s"
                    " answered HTTP %s without a redirect — leaving it to the"
                    " classifier",
                    _safe_url(page_url), status,
                )
                return None
            next_url = urljoin(skip_url, location)
            next_parts = urlparse(next_url)
            if next_parts.scheme != "https" or not _is_login_host(next_parts.netloc):
                _LOGGER.debug(
                    "EU Data Act portal: declining the marketing question"
                    " redirected to %s, outside the login hosts — not following"
                    " it, leaving it to the classifier",
                    (next_parts.netloc or "?").lower(),
                )
                return None
            follow_headers = {
                k: v for k, v in headers.items() if k.lower() not in ("referer", "origin")
            }
            follow_headers["Referer"] = skip_url
            result = await self._follow_login_redirects(
                "GET", next_url, headers=follow_headers,
            )
        except Exception as exc:  # noqa: BLE001
            # Type only: a client error's str() can embed relayState or state.
            _LOGGER.debug(
                "EU Data Act portal: declining the marketing question failed (%s)",
                type(exc).__name__,
            )
            return None
        if _marketing_consent_skip_request(result[0]) is not None:
            _LOGGER.debug(
                "EU Data Act portal: the marketing question at %s came back after"
                " declining it once — not posting again",
                _safe_url(result[0]),
            )
        else:
            _LOGGER.debug(
                "EU Data Act portal: declined the optional marketing question"
                " (no consent given) → %s",
                _safe_url(result[0]),
            )
        return result

    async def _request_login_redirects(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: Any = None,
    ) -> tuple[str, str, int]:
        """Follow login redirects, stopping on the portal callback response.

        The callback sets the authenticated portal cookie and then redirects to
        AEM user content. We need the callback response's cookies, not that page.
        """
        current_method = method.upper()
        current_url = url
        current_headers = dict(headers or {})
        current_data = data
        portal_host = urlparse(_PORTAL_BASE).netloc

        for redirect_count in range(11):
            request = (
                self._session.post
                if current_method == "POST"
                else self._session.get
            )
            request_kwargs: dict[str, Any] = {
                "headers": current_headers,
                "allow_redirects": False,
                "timeout": ClientTimeout(total=_TIMEOUT_S),
            }
            if current_data is not None:
                request_kwargs["data"] = current_data

            async with request(current_url, **request_kwargs) as resp:
                response_url = str(resp.url)
                response_html = await resp.text(errors="replace")
                status = resp.status
                response_headers = getattr(resp, "headers", {})
                location = response_headers.get("Location", "")

            parsed_response = urlparse(response_url)
            if (
                parsed_response.netloc == portal_host
                and parsed_response.path.rstrip("/") == "/services/callbacklogin"
            ):
                _LOGGER.debug(
                    "EU Data Act portal: stopped redirect following at "
                    "callbacklogin after receiving its response"
                )
                return response_url, response_html, status

            if status not in {301, 302, 303, 307, 308} or not location:
                return response_url, response_html, status
            if redirect_count == 10:
                raise AuthenticationError(
                    "EU Data Act portal: login exceeded redirect limit"
                )

            next_url = urljoin(response_url, location)
            next_host = urlparse(next_url).netloc
            if next_host != parsed_response.netloc:
                current_headers = {
                    key: value
                    for key, value in current_headers.items()
                    if key.lower() not in {"authorization", "cookie"}
                }
            current_headers = {
                key: value
                for key, value in current_headers.items()
                if key.lower() != "referer"
            }
            current_headers["Referer"] = response_url

            if status in {301, 302, 303} and current_method != "HEAD":
                current_method = "GET"
                current_data = None
            current_url = next_url

        raise AuthenticationError("EU Data Act portal: login redirect limit reached")

    @staticmethod
    def _is_consent_landing(landing_url: str, landing_html: str) -> bool:
        """True if the post-credential landing is the generic consent grant page.

        Mirrors the classifier's detection (URL family + templateModel
        pageType=='consent'), but excludes the MARKETING-consent interstitial:
        a marketing opt-in is a deliberate user choice we must NOT silently
        accept, so it stays on the MarketingConsentError path. The generic OAuth
        grant page (#527) is the only one we auto-accept here.
        """
        url_l = landing_url.lower()
        if any(m in url_l for m in _CONSENT_MARKERS):
            return False  # marketing opt-in → never auto-accept
        model = _extract_template_model(landing_html) or {}
        page_type = str(
            model.get("template") or model.get("templateName") or ""
        )
        blob = f"{url_l}\n{landing_html.lower()}"
        return _is_generic_consent_page(landing_url, page_type, blob)

    @staticmethod
    def _is_terms_landing(landing_url: str, landing_html: str) -> bool:
        """True if the post-credential landing is a legal terms-and-conditions wall.

        Detected exactly the way the fallback classifier does (``_TC_MARKERS`` in
        the URL/body, or a templateModel pageType of ``termsAndConditions``).
        Distinct from the generic OAuth consent grant (``_is_consent_landing``) and
        the marketing-consent interstitial — this is the account being asked to
        accept UPDATED legal terms after a valid credential step.
        """
        blob = f"{landing_url}\n{landing_html}".lower()
        if any(m in blob for m in _TC_MARKERS):
            return True
        model = _extract_template_model(landing_html) or {}
        page_type = str(
            model.get("template") or model.get("templateName") or ""
        ).lower()
        return "termsandconditions" in page_type

    async def _accept_consent_page(
        self, consent_url: str, consent_html: str
    ) -> tuple[str, str, int] | None:
        """Scrape + POST the consent grant form to ACCEPT it (#527).

        v2.15.7 — REWRITTEN per RaimondB's verified end-to-end diagnosis:

        1. The consent <form> action is EMPTY → the browser POSTs back to the
           CURRENT consent URL **including its query string** (hmac /
           relayState / callback / scopes), which the grant endpoint validates.
           ``_resolve_action`` would ``split('?', 1)[0]`` and discard the query
           (correct for the credential step, FATAL here → HTTP 400
           generalErrorBranded). So we ``urljoin`` against the FULL consent URL
           and, when the action is empty, POST straight back to ``consent_url``
           with the query intact.
        2. The form emits ``consentedScopes`` ONCE PER granted scope. A
           dict-based parse keeps only the last → drops mandatory ``profile``.
           ``_consent_form_fields`` returns an ordered list of pairs so the
           repeats survive (aiohttp form-encodes a list of tuples preserving
           every entry). It also means we do NOT inject the templateModel hmac
           that ``_login_fields`` would — the consent form has no hmac BODY
           field (hmac is the query param).
        3. The Allow button has NO name; Cancel is ``name='cancel'
           value='true'``. Buttons are excluded by the parser, so the accept
           payload is the hidden inputs ONLY.

        Returns the new ``(landing_url, landing_html, status)`` after the
        accept POST + redirect-follow, or ``None`` when the form could not be
        parsed (no usable fields) so the caller falls through to the typed
        non-credential classification (no silent loop — we accept once).
        """
        pairs, action = _consent_form_fields(consent_html)
        # Gate on the consent form's own anti-CSRF / scope fields. RaimondB's
        # form carried ``_csrf``; some variants carry ``consentedScopes``.
        names = {n for n, _ in pairs}
        if not ({"_csrf", "consentedScopes"} & names):
            _LOGGER.debug(
                "EU Data Act portal: consent page at %s carried no form "
                "fields — cannot auto-accept, leaving to classifier",
                _safe_url(consent_url),
            )
            return None
        # Empty action ⇒ POST to the FULL consent URL incl. query. Do NOT use
        # _resolve_action (it strips the query → 400 generalErrorBranded).
        accept_action = urljoin(consent_url, action) if action else consent_url
        try:
            new_landing, new_html, new_status = (
                await self._follow_login_redirects(
                    "POST",
                    accept_action,
                    data=pairs,
                    headers={"User-Agent": _USER_AGENT, "Referer": consent_url},
                )
            )
        except Exception as exc:  # noqa: BLE001 — best-effort accept
            _LOGGER.debug(
                "EU Data Act portal: consent accept POST failed (%s) — "
                "leaving to classifier", type(exc).__name__,
            )
            return None
        _LOGGER.debug(
            "EU Data Act portal: consent accepted → landing=%s status=%s",
            _safe_url(new_landing), new_status,
        )
        return new_landing, new_html, new_status

    async def _accept_terms_page(
        self, terms_url: str, terms_html: str
    ) -> tuple[str, str, int] | None:
        """Scrape + POST the terms-and-conditions form to ACCEPT it.

        v4.7.x — adopted from TommiG1/HA_VAG-EU-Data-Act, mirroring our own consent
        auto-accept (#527). A genuine brand-own T&C interstitial after a valid
        credential POST is the SAME Auth0 signin-service form as the consent grant
        (hidden ``_csrf`` / ``relayState`` / ``hmac``); consent and T&C differ only
        in the landing marker, so the accept is the same form-POST. The user has
        already authenticated and configured the integration to read their OWN car's
        data (EU Data Act, Art. 4), so accepting the updated terms completes the
        flow the user asked for — exactly as the official app does.

        Bounded: accept at most ONCE. If the form cannot be parsed (or the POST
        fails), return ``None`` and let the caller fall through to the typed
        ``TermsAndConditionsError`` Repair — and if the accept POST re-lands on a
        T&C page, the caller's ``landed_failed`` classification raises the same
        Repair, so there is never a silent loop (mirrors TommiG1's "raise if the
        terms form appears twice"). The wrong-CLIENT T&C artefact (#1340) is already
        eliminated at the source by the per-brand portal client_ids, so this only
        ever clears a real, account-level T&C update.

        v4.7.10 (#1417, also mps222 in #1337) — the T&C accept was still POSTing
        with the OLD consent-grant shape that v2.15.7 already root-caused and
        fixed for ``_accept_consent_page``: dict-based ``_login_fields`` (which
        also injects a templateModel ``hmac`` BODY field the signin-service form
        never has) + ``_resolve_action`` which ``split('?', 1)[0]`` strips the
        query on an EMPTY action → the IDP answers HTTP 400 generalErrorBranded
        at ``.../terms-and-conditions`` (exactly the reporter's log). The T&C
        interstitial is the SAME empty-action form as the consent grant, so we
        mirror it: ordered ``(name, value)`` pairs via ``_consent_form_fields``
        (no injected hmac body field) and, on an empty action, POST back to the
        FULL ``terms_url`` with its query (hmac/relayState/callback) intact.
        """
        pairs, action = _consent_form_fields(terms_html)
        # Gate on the form's own anti-CSRF / continuation fields — without them
        # this is not an acceptable T&C form and a POST would just 400.
        names = {n for n, _ in pairs}
        if not ({"_csrf", "hmac", "relayState"} & names):
            # #2399 — a client-rendered T&C page (``useClientRendering: true``)
            # ships no <form>/<input>, so there is nothing to scrape. Rebuild
            # the body the page's own script would submit, from the
            # templateModel + page csrf, and accept it the same way.
            rebuilt, rebuilt_action = _terms_fields_from_model(terms_html)
            if rebuilt:
                pairs, action = rebuilt, rebuilt_action
                names = {n for n, _ in pairs}
        if not ({"_csrf", "hmac", "relayState"} & names):
            _LOGGER.debug(
                "EU Data Act portal: T&C page at %s carried no form fields — "
                "cannot auto-accept, leaving to classifier",
                _safe_url(terms_url),
            )
            return None
        # Empty action ⇒ POST to the FULL terms URL incl. query. Do NOT use
        # _resolve_action (it strips the query → 400 generalErrorBranded).
        accept_action = urljoin(terms_url, action) if action else terms_url
        try:
            new_landing, new_html, new_status = (
                await self._follow_login_redirects(
                    "POST",
                    accept_action,
                    data=pairs,
                    headers={"User-Agent": _USER_AGENT, "Referer": terms_url},
                )
            )
        except Exception as exc:  # noqa: BLE001 — best-effort accept
            _LOGGER.debug(
                "EU Data Act portal: T&C accept POST failed (%s) — leaving to "
                "classifier", type(exc).__name__,
            )
            return None
        _LOGGER.debug(
            "EU Data Act portal: T&C accepted → landing=%s status=%s",
            _safe_url(new_landing), new_status,
        )
        return new_landing, new_html, new_status

    async def login(self, email: str, password: str) -> None:
        """Run the OIDC code-flow login; portal backend sets cookies.

        v2.15.8 (#576/#578) — a transport-level timeout/disconnect during the
        login HTTP round-trips (the priming GET, the authorize GET, the
        identifier/credential POSTs) is a portal hiccup, NOT a credential
        failure. A raw ``TimeoutError``/``ClientConnectionError`` here used to
        propagate out of ``get_status`` and land in the Error Reporter as if it
        were our bug. We now re-raise it as ``UpstreamUnavailableError`` — the
        same typed "backend temporarily unavailable" the coordinator already
        treats as a transient no-data poll (and explicitly does NOT escalate to
        the Reporter; #438/#465). Genuine auth failures (bad password,
        consent-required, attestation, 4xx) are raised INSIDE ``_login_impl`` as
        ``AuthenticationError`` / ``PortalInteractionRequiredError`` subclasses,
        which are NOT caught here, so they surface unchanged.

        v4.12.1 — SINGLE-FLIGHT. One connector serves every vehicle on an entry
        and the coordinator reads the VINs concurrently, so a three-car account
        could run three logins at once for one identity — and seven call sites
        across the brand clients call this on a 401. Two live portal readers
        shipped the same fix within two days of each other after meeting it in
        the field, which is a strong hint that the portal notices.

        The lock serialises; the generation counter is what makes a queued
        caller a no-op instead of a second login. A follower that was waiting
        while another login completed has nothing left to do: same credentials,
        same shared cookie jar. A failure also advances the generation and is
        re-raised to the followers rather than retried by each of them — seven
        sequential attempts with a wrong password is a worse outcome than one,
        and the identity provider is entitled to treat it as an attack. The next
        call after the window still gets a fresh attempt, so nothing is cached.
        """
        entry_gen = self._login_gen
        async with self._login_lock:
            if self._login_gen != entry_gen:
                # Another caller finished a login while we were queued.
                if self._login_error is not None:
                    raise self._login_error
                return
            try:
                await self._login_impl(email, password)
            except (TimeoutError, ClientConnectionError) as exc:
                # ONLY connection/timeouts map to transient. asyncio.TimeoutError
                # is an alias of the builtin TimeoutError on py3.11+, so it is
                # covered.
                transient = UpstreamUnavailableError(504, brand=self._brand_label)
                self._login_error = transient
                self._login_gen += 1
                raise transient from exc
            except BaseException as exc:
                # Every other failure — bad password, consent required,
                # attestation — is raised from inside _login_impl and must reach
                # the caller unchanged. Recorded so the followers see the same
                # verdict without re-attempting it.
                self._login_error = exc
                self._login_gen += 1
                raise
            self._login_error = None
            self._login_gen += 1

    async def _login_impl(self, email: str, password: str) -> None:
        """OIDC code-flow login worker (see ``login`` for the transient wrap).

        v2.13.0 — in device-code Bearer mode (``self._bearer`` set) this is a
        no-op: the device-grant already minted the token, so there is no SPA
        scrape to run (this is what retires the #388/#393 fragility)."""
        if self._bearer:
            self.logged_in = True
            return

        # #1842 (@ColinSainsbury, a Cupra, 2026-10-16) — the same closed-session
        # race as #1834, one function over. His report carries TWO tracebacks
        # from one incident: the first is get_vehicle_data -> _get_json, which
        # the guard in that function now answers, and the second is
        # get_status -> login -> _login_impl -> aiohttp's __aenter__ with the
        # bare RuntimeError("Session is closed").
        #
        # That second path was left unguarded on purpose, on the grounds that a
        # login beginning after the entry unloaded is not the poll loop and that
        # nobody had traced whether something upstream converted the error. The
        # trace settles it: login() catches TimeoutError and
        # ClientConnectionError, stores anything else as _login_error and
        # re-raises it unchanged, so a RuntimeError travels straight to the
        # error reporter and a shutdown race is filed as a crash. Reported, not
        # hypothetical, so the reason for leaving it open is gone.
        #
        # Checked here rather than in login()'s handler because this is the
        # first thing the function does that could touch the network, and
        # because the bearer path above must keep returning without a check it
        # does not need. CariadError and not AuthenticationError: the caller
        # replays the password on an auth error, which cannot help a session
        # that no longer exists.
        if getattr(self._session, "closed", False) is True:
            _LOGGER.debug(
                "EU Data Act: the entry's session is closed, so the portal "
                "login was not started (the entry is unloading or reloading)"
            )
            raise CariadError(
                "EU Data Act: the connection was closed before the portal "
                "login could start. That happens when the integration entry "
                "is unloaded or reloaded; nothing is wrong with the account, "
                "and the next setup opens a new one."
            )

        headers = {"User-Agent": _USER_AGENT}

        # 1. Start the login the way the portal's own login button does: ask its
        #    brand-login servlet for the authorize URL (#465). Since the 2026-12
        #    "IDK 2.0" migration the servlet routes each brand to the right IdP —
        #    migrated brands (Audi/Škoda/Bentley) to group.identity.vwgroup.io
        #    with a ``nonce`` bound to a ``login_nonce`` cookie the portal
        #    callback checks, the rest to the classic identity.vwgroup.io. The
        #    servlet serves EVERY brand (measured: VW gets the old-host authorize,
        #    Audi the new), so this one entry is migration-proof. Self-building
        #    the authorize URL (the pre-migration path) skips the login_nonce
        #    cookie, so the migrated callback then refuses the code — kept below
        #    ONLY as a fallback for when the servlet does not answer.
        authorize_url = await self._portal_authorize_url(headers)
        authorize_params: dict[str, str] | None = None
        if authorize_url is None:
            # No usable servlet answer. Fall back to the self-built classic
            # authorize: it works for the non-migrated brands; for a migrated
            # brand it cannot set login_nonce, so the chain lands without a
            # session and the classifier below raises the non-credential
            # PortalInteractionRequiredError — never "wrong password".
            _LOGGER.warning(
                "EU Data Act portal: brand-login servlet returned no authorize "
                "URL; falling back to the self-built identity URL"
            )
            authorize_url = _AUTHORIZE_URL
            authorize_params = {
                "client_id": self._client_id,
                "response_type": "code",
                "scope": self._scope,
                "state": self._state,
                "redirect_uri": _PORTAL_REDIRECT_URI,
                "prompt": "login",
            }
        # The authorize chain does NOT reach the portal callback, so aiohttp may
        # follow it with the library redirect follower, same as before the servlet
        # entry; the six credential/callback-reaching hops still use the manual
        # _follow_login_redirects. (Keep the kwarg below a literal: the source
        # guard in test_1740 counts exactly two library-follow hops.)
        async with self._session.get(
            authorize_url, params=authorize_params, headers=headers,
            allow_redirects=True, timeout=ClientTimeout(total=_TIMEOUT_S),
        ) as resp:
            signin_url = str(resp.url)
            signin_status = getattr(resp, "status", None)
            signin_html = await resp.text(errors="replace")
        # #1848 — a server error before any credential was sent is the
        # portal's side. Parsed as a form it read as "could not parse the
        # sign-in form", a refusal that is never retried.
        _raise_if_server_error(signin_status, self._brand_label)

        # 2. Read the sign-in page and work out WHICH page it is before
        #    assuming. #1947 — on 2026-10-26 the portal replaced the two-step
        #    sign-in with one that asks for the identifier and the password
        #    together. The old code required the token that binds step one to
        #    step two, so the new page failed the check and the password was
        #    never sent. Twelve reporters across SEAT and CUPRA, in three
        #    countries, within two days, and because the other sign-in route
        #    fails for those brands at the same moment the dialog told all of
        #    them their password was wrong.
        fields, action = _login_fields(signin_html)
        one_page = (
            _single_page_login_keys(fields) if "hmac" not in fields else None
        )
        if one_page is not None:
            # Both inputs on one page: fill both and post once. There is no
            # second page to fetch, so there is no second token to carry.
            identifier_key, password_key = one_page
            fields[identifier_key] = email
            fields[password_key] = password
            _LOGGER.debug(
                "EU Data Act portal: single-page sign-in form (identifier "
                "field %r); posting both credentials in one step",
                identifier_key,
            )
            single_action = _resolve_action(signin_url, action)
            _require_idp_post_host(single_action)
            landing, landing_html, status = await self._follow_login_redirects(
                "POST",
                single_action,
                data=fields,
                headers={**headers, "Referer": signin_url},
            )
        elif "hmac" not in fields:
            # Neither shape: the FIRST sign-in page is neither the two-step nor
            # the single-page form. The portal/IDP sign-in form changed (EU Data
            # Act 2.0.0, planned 2026-12-14, is a known trigger). No credential
            # has been sent yet, so this is NEVER a wrong password: raise the
            # non-credential PortalInteractionRequiredError so the UI says the
            # portal sign-in changed, not "check your password". Keep printing
            # the field names: that list is what let the reporters on #1947
            # identify the new page from the outside before anyone read the code.
            raise PortalInteractionRequiredError(
                "EU Data Act portal: the sign-in form was not recognised — the "
                f"portal sign-in flow may have changed (fields: {sorted(fields)})"
            )
        else:
            # 2a. POST email (identifier step).
            fields["email"] = email
            identifier_action = _resolve_action(signin_url, action)
            # #465 crosscheck — the e-mail is a credential-class value, so guard
            # its POST host exactly as the password step (below) and the single-
            # page form (above) do. This is a direct session.post, so without
            # this it is the one credential POST with NEITHER _require_idp_post_host
            # NOR the per-hop _is_login_host of _follow_login_redirects.
            _require_idp_post_host(identifier_action)
            async with self._session.post(
                identifier_action, data=fields,
                headers={**headers, "Referer": signin_url},
                allow_redirects=True, timeout=ClientTimeout(total=_TIMEOUT_S),
            ) as resp:
                authenticate_url = str(resp.url)
                identifier_status = getattr(resp, "status", None)
                authenticate_html = await resp.text(errors="replace")
            # #1848 — same for the identifier step: a 5xx here read as "no
            # password form returned (check email address ...)".
            _raise_if_server_error(identifier_status, self._brand_label)

            # 3. POST credentials (password step). The hmac on this page is a
            #    FRESH one bound to the password session.
            fields2, action2 = _login_fields(authenticate_html)
            if "hmac" not in fields2:
                err = _login_error(authenticate_html)
                if err:
                    # The IDP reported something machine-readable (typically a
                    # credential problem): keep the credential catch-all.
                    raise AuthenticationError(err)
                # No password form and no reported error: the identifier step
                # came back as a page we do not recognise. A wrong e-mail does
                # not land here (it re-renders the identifier step WITH its
                # token, or lands with password_invalid after the password POST);
                # this is a changed/stuck sign-in flow (EU Data Act 2.0.0, planned
                # 2026-12-14). Raise the non-credential error, not "check password".
                raise PortalInteractionRequiredError(
                    "EU Data Act portal: the identifier step did not return a "
                    "password form (the portal sign-in flow may have changed)"
                )
            fields2["email"] = email
            fields2["password"] = password
            # CRITICAL: post to the clean /login/authenticate URL. Posting to
            # authenticate_url (which carries ?relayState=) duplicates the
            # param and the IDP rejects it with HTTP 400. _resolve_action
            # strips the query AND guards the doubled-/login/login/ trap.
            authenticate_action = _resolve_action(authenticate_url, action2)
            _require_idp_post_host(authenticate_action)
            landing, landing_html, status = await self._follow_login_redirects(
                "POST",
                authenticate_action,
                data=fields2,
                headers={**headers, "Referer": authenticate_url},
            )

        # #1848 — a 5xx landing is the portal's server error. Checked before
        # the consent, terms and marketing handlers below: they read the page
        # and can POST a form from it, and a server error page is no
        # interstitial to accept. The same check after them covers a landing
        # that only an interstitial step produced.
        if isinstance(status, int) and status >= 500:
            self.last_login_interaction = ""
            _LOGGER.warning(
                "EU Data Act portal: login did not complete — "
                "landing=%s status=%s (server error)",
                _safe_url(landing), status,
            )
            _raise_if_server_error(status, self._brand_label)

        # 3b. (#527, v2.15.5) — generic OAuth/IDP consent grant page. After
        # correct credentials the IDP can interject a server-rendered consent
        # page (``/signin-service/v1/consent/users/{uid}/{client}``,
        # templateModel pageType='consent') asking the account to AUTHORIZE
        # this OAuth client. This is NOT a marketing opt-in and NOT a bad
        # password — the user already entered their creds and wants the
        # integration authorized, so accepting the grant is exactly what the
        # official app does. We scrape the consent form (hmac/_csrf/relayState
        # via the same _login_fields helper) and POST to accept it, then let
        # the portal complete the redirect back to the portal host. Bounded:
        # accept at most ONCE — if the result is still not a completed landing
        # we fall through to classify_portal_login_failure (which now also
        # recognises the consent page as a non-credential PortalInteraction).
        if self._is_consent_landing(landing, landing_html):
            _LOGGER.info(
                "EU Data Act portal: consent grant page at %s — auto-accepting "
                "(user already authenticated; mirrors official-app behaviour)",
                _safe_url(landing),
            )
            accepted = await self._accept_consent_page(landing, landing_html)
            if accepted is not None:
                landing, landing_html, status = accepted

        # 3c. Legal terms-and-conditions wall — auto-accept it, the same way we
        # accept the OAuth consent grant above (adopted from TommiG1; consent and
        # T&C are the SAME Auth0 form-POST, only the marker differs). The user has
        # authenticated and asked the integration to read their own car's data, so
        # accepting an updated-terms interstitial completes exactly the flow they
        # requested. Bounded to ONE attempt: on a parse/POST failure or a re-render
        # the ``landed_failed`` block below still raises the typed
        # ``TermsAndConditionsError`` Repair, so there is no silent loop. (The
        # wrong-CLIENT T&C artefact is already gone at the source via #1340's
        # per-brand client_ids, so this only clears a genuine account-level T&C.)
        if self._is_terms_landing(landing, landing_html):
            _LOGGER.info(
                "EU Data Act portal: terms-and-conditions page at %s — "
                "auto-accepting (user already authenticated; mirrors the consent "
                "grant + official-app behaviour)",
                _safe_url(landing),
            )
            accepted = await self._accept_terms_page(landing, landing_html)
            if accepted is not None:
                landing, landing_html, status = accepted

        # v4.6.0 — OPTIONAL marketing-consent interstitial. Distinct from the
        # generic OAuth grant AND the legal T&C wall above (both of which we now
        # auto-accept). VW randomly injects a
        # marketing-consent page after a valid login; its URL carries an OIDC
        # ``callback=`` that, when followed, completes the login WITHOUT granting
        # marketing scopes (the "not now" path). Port of idk._skip_marketing_consent
        # (evcc PR #29980) to the portal channel. Safe no-op: only fires on a
        # detected marketing page that carries a callback, or on the single-page
        # variant with relayState + state (declined with ONE POST to its /skip) —
        # otherwise it returns None and we fall through to the existing
        # MarketingConsentError. Called once here and nowhere else, so a page
        # that comes back after the decline is never posted a second time.
        skipped = await self._skip_marketing_consent_landing(landing, headers)
        if skipped is not None:
            landing, landing_html, status = skipped

        # A completed flow lands back on the portal host via
        # /services/callbacklogin. Anything else (HTTP >= 400, a
        # signin-service/'/error' re-render, or an off-host landing) is a
        # FAILURE — but the failure can be many things besides bad
        # credentials (#527). v2.15.4: consult the templateModel + known
        # interstitial markers FIRST and raise the matching TYPED exception
        # so the callers' existing branches fire; only fall back to the
        # credential catch-all when there is genuinely no machine-readable
        # non-credential reason.
        portal_host = urlparse(_PORTAL_BASE).netloc
        landed_failed = (
            status >= 400
            or "signin-service" in landing
            or "/error" in landing
            or urlparse(landing).netloc != portal_host
        )
        if landed_failed:
            # #1848 — status first, as at the two steps before. The
            # classifier below matches short substrings ("2fa", "throttl",
            # "onboarding") in the URL and the page, so an error page could
            # pass for a step the user has to take. A 5xx is the portal's own
            # server error whatever the page says, and not an interaction.
            if isinstance(status, int) and status >= 500:
                self.last_login_interaction = ""
                _LOGGER.warning(
                    "EU Data Act portal: login did not complete — "
                    "landing=%s status=%s (server error)",
                    _safe_url(landing), status,
                )
                _raise_if_server_error(status, self._brand_label)
            typed_exc, log_ctx = classify_portal_login_failure(
                landing, landing_html
            )
            # #465/#1027 — record an actionable interstitial (T&C / consent /
            # 2FA / portal step) so a SUPPLEMENTARY portal, which hits this at
            # runtime past setup, can still surface the matching Repair. A plain
            # credential failure (typed_exc is None) is NOT an interaction.
            self.last_login_interaction = (
                log_ctx.get("classified", "") if typed_exc is not None else ""
            )
            # Secret-free diagnostics: host+path (query STRIPPED), HTTP
            # status, and templateModel error/errorCode/page-type keys.
            # NEVER email/password/tokens/relayState/code/query strings.
            _LOGGER.warning(
                "EU Data Act portal: login did not complete — "
                "landing=%s status=%s ctx=%s",
                _safe_url(landing), status, log_ctx,
            )
            if typed_exc is not None:
                raise typed_exc
            # classify_portal_login_failure returned None → it could NOT
            # find a non-credential reason (a known bad-credential errorCode,
            # or no machine-readable reason on a signin-service re-render). In
            # both cases this is the genuine credential failure: raise the
            # credential catch-all so the user is told to check the password
            # ONLY here, where we actually believe it.
            if "signin-service" in landing or "/error" in landing:
                raise AuthenticationError(
                    "EU Data Act portal: login failed — check email and password"
                )
            # Off-host / HTTP-error landing with no recognisable reason: we
            # can't prove it's the password, so surface a NON-credential
            # failure (server-side / unexpected page) rather than blaming
            # the user's credentials.
            if status >= 400:
                raise PortalInteractionRequiredError(
                    f"login rejected (HTTP {status})"
                )
            raise PortalInteractionRequiredError(
                "login did not complete (unexpected landing page)"
            )
        # Login-success hardening (#1340 @cyrano330): "landed on the portal host"
        # is too weak — the portal's own login page is on the portal host too, so
        # a wrong portal client id yields a clean "login succeeded" and a 401 one
        # call later (exactly the #1340 disguise). In cookie mode an authenticated
        # session leaves a real session cookie on the portal domain; if the jar
        # holds ONLY the load balancer's cookie, the login never authenticated —
        # surface the (soft, self-healing) portal repair here instead of a
        # confusing downstream 401. Tight signature + env kill-switch, because
        # this runs on every login.
        if (
            not self._bearer
            and not os.getenv("VWEU_PORTAL_SESSION_CHECK_DISABLED")
            and self._portal_session_is_anonymous()
        ):
            _LOGGER.warning(
                "EU Data Act portal: landed on the portal host but the session "
                "is anonymous — not authorised (#1340)."
            )
            raise PortalInteractionRequiredError(
                "portal session not authorised (anonymous session)"
            )
        self.logged_in = True
        self.last_login_interaction = ""  # #465/#1027 — recovered → clear Repair
        _LOGGER.info(
            "EU Data Act portal: login succeeded (read-only, ~15min cadence)"
        )

    def _portal_session_is_anonymous(self) -> bool:
        """#1340 hardening: True when the portal-domain cookie jar carries ONLY
        infrastructure cookies (e.g. the load balancer's ``affinity``) — the
        signature of a login that landed on the portal host without actually
        authenticating. An authenticated cookie session also leaves a real
        session cookie on the portal domain, which lands outside
        ``_PORTAL_INFRA_COOKIES`` and makes this False.

        Fails OPEN (returns False) if the jar can't be read — a hardening check
        must never break a login on an edge case; the downstream 401 path still
        catches a genuinely anonymous session.
        """
        try:
            portal_host = urlparse(_PORTAL_BASE).netloc
            portal_cookies = {
                cookie.key
                for cookie in getattr(self._session, "cookie_jar", ())
                if _domain_covers_host(cookie.get("domain") or "", portal_host)
            }
        except Exception:  # noqa: BLE001 — never break login on a jar-read error
            return False
        return bool(portal_cookies) and portal_cookies <= _PORTAL_INFRA_COOKIES

    def _debug_dump_auth_state_on_401(
        self, url: str, sent_headers: dict[str, str], resp: Any
    ) -> None:
        """b13 (#1340 @cyrano330) — on a hard 401 from a proxy_api call, log a
        REDACTED snapshot of HOW the request was authenticated, so a tester's
        debug capture answers the open question behind the persistent portal 401:
        did the GET go out authenticated-but-refused, or anonymous/stale?

        Names + flags ONLY — never a token or cookie value; and the cookie NAME
        itself is UUID-masked, because the IDP session cookies are named
        ``s_<uuid>`` / ``d_<uuid>`` (the UUID lives in the name). Fires only when
        debug logging is on, once per connector instance, and can never break the
        request flow.
        """
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        if getattr(self, "_logged_401_auth_state", False):
            # One VW-EU setup hits the portal from ~3 call sites; log the snapshot
            # once so a pasted debug log stays readable (#1340 @cyrano330).
            return
        try:
            mode = "bearer" if self._bearer else "cookie"
            sent_authorization = "Authorization" in sent_headers
            cookies: list[str] = []
            # Derived fork-answer (#1340 @cyrano330): the cookies whose domain is
            # the PORTAL host. ['affinity'] only = anonymous session (our bug);
            # an auth cookie ('ath'/'access_token'/…) = authenticated-but-refused
            # (a real portal-side problem). One field decides which.
            portal_cookies: list[str] = []
            portal_host = urlparse(_PORTAL_BASE).netloc
            try:
                for cookie in self._session.cookie_jar:
                    name = _EMBEDDED_UUID_RE.sub("<uuid>", cookie.key)
                    dom = cookie.get("domain") or "?"
                    cookies.append(f"{name}@{dom}")
                    if _domain_covers_host(dom, portal_host):
                        portal_cookies.append(name)
            except Exception:  # noqa: BLE001
                cookies = ["<cookie jar unreadable>"]
            resp_hdrs = getattr(resp, "headers", {})
            www_auth = str(resp_hdrs.get("WWW-Authenticate", ""))
            # Log ONLY the challenge SCHEME (the token before the first space:
            # "Bearer"/"Basic"/…). The params that follow (realm / nonce /
            # error_description) are free text — never log them. And the request
            # URL goes through _safe_api_url so the VIN + identifier in the path
            # are masked, not just the query stripped. (#1355)
            www_auth_scheme = www_auth.split(" ", 1)[0] if www_auth else ""
            _LOGGER.debug(
                "EU Data Act 401 auth-state on %s: mode=%s sent_authorization=%s "
                "session_cookies=%s portal_domain_cookies=%s "
                "resp_www_authenticate_scheme=%r resp_set_cookie=%s "
                "(#1340 diagnostic — names/flags only, no secret values)",
                _safe_api_url(url), mode, sent_authorization, cookies or "<none>",
                portal_cookies or "<none>", www_auth_scheme, "Set-Cookie" in resp_hdrs,
            )
            self._logged_401_auth_state = True
        except Exception as exc:  # noqa: BLE001 — diagnostics must never break the flow
            # Class only, not exc_info — this guards the 401-diagnostic builder,
            # which has the VIN-path url + cookie names in scope; a traceback dump
            # could surface them. The failure class is enough to debug the dumper.
            _LOGGER.debug(
                "EU Data Act 401 auth-state dump failed (%s)", type(exc).__name__
            )

    async def _get_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        soft: bool = False,
        outage_statuses: tuple[int, ...] = (),
    ) -> Any:
        """GET + parse JSON. Raises AuthenticationError on HTTP >= 400.

        ``outage_statuses`` — #1964 (@Hollywoodchaos). The meaning of a 404 on
        this portal is ENDPOINT-DEPENDENT, and until now one rule was applied
        to all of them. On the metadata endpoint a 404 means "there is no such
        data request", which #1932 decided deliberately and pinned with a test.
        On vehicle ENUMERATION it means the portal cannot list the account's
        cars — he verified that in a browser, where the portal's own page fails
        with "Não foi possível carregar os seus veículos" — and we turned it
        into a session-expired repair card blaming his login.

        A call site that knows a status means "upstream problem, not your
        session" declares it here, and it is then treated exactly like the
        5xx/429 family: ``UpstreamUnavailableError``, which the coordinator
        already handles as a transient no-data poll and does NOT escalate.
        Nothing is implied for any other call site, so the #1932 decision on
        the metadata path stands untouched.

        v2.12.1 — ``soft=True`` returns None instead of raising for the
        transient "not provisioned yet" / portal-outage statuses
        (``_TRANSIENT_STATUSES``). Used for the data-request metadata
        endpoint, which 404s/500s on accounts where the continuous data
        request hasn't been enabled / hasn't propagated yet (#393, #424) —
        that's an expected transient, not a hard error.
        """
        # #1932 — reset per call, so the flag always describes THIS read. Its
        # sibling _last_soft_status is reset by its CALLERS instead, which left
        # the metadata path reading a status from an earlier poll; doing it
        # here closes that hole for the new flag by construction.
        self._last_soft_transport_error = None
        # v2.13.0 — Bearer mode: attach the device-grant token. Covers every
        # JSON proxy_api call (vehicles list, metadata, datadelivery list,
        # relation) since they all funnel through here. No-op in cookie mode.
        eff_headers = dict(headers or {})
        # #1740 — portal-domain traffic identifies itself.
        eff_headers.setdefault("User-Agent", _portal_user_agent())
        if self._bearer:
            eff_headers["Authorization"] = f"Bearer {self._bearer}"
        # v2.13.1 — the portal is flaky: transient 5xx come and go within
        # seconds (the whole portal ecosystem hit this). On a soft call we
        # back off and retry the genuinely-transient server errors a couple of
        # times before giving up as "no data this poll", recovering polls the
        # portal would otherwise drop. A 404/410 (request not provisioned)
        # returns immediately; a real 401/403 still raises.
        # #1834 (@travel-and-cache) — the session this connector was handed is
        # the entry's own, created with async_create_clientsession
        # (coordinator.py:1592), and the comment there says it: "unloading the
        # entry closes it; there is nothing to unwind by hand." So a poll still
        # in flight when the entry unloads or reloads reaches a closed session,
        # and aiohttp answers with a bare RuntimeError("Session is closed").
        # Nothing caught it: the handler below takes TimeoutError and
        # ClientConnectionError, a RuntimeError is neither, and the error
        # reporter has no exclusion list — so a shutdown race was filed as a
        # crash on 4.13.0.
        #
        # Checked here rather than in the handler because retrying is the one
        # thing that cannot help: the session will not reopen, and the retry
        # loop would burn its three backoff sleeps before giving up.
        #
        # NOT raised as UpstreamUnavailableError, even though that type is
        # already imported and would have been the quick move: its message tells
        # the user "server-side issue at VW … do NOT reconfigure", and this is
        # our own session going away locally. A false explanation is worse than
        # a plain one.
        # #1969 — one Retry-After wait per call, independent of the attempt
        # counter, so a 429 cooldown cannot multiply with the 5xx backoff.
        waited_retry_after = False
        for attempt in range(len(_PORTAL_RETRY_DELAYS) + 1):
            # Checked on EVERY attempt, not once before the loop. The first
            # version of this guard sat above the loop, on the reasoning that
            # retrying a closed session cannot help - true, and it left the
            # larger hole open. A retriable 5xx sleeps 3 s and then 6 s
            # (_PORTAL_RETRY_DELAYS) and comes back here, so an entry unloaded
            # during that sleep re-entered the request with no check at all and
            # the bare RuntimeError escaped exactly as in #1834. Measured: two
            # requests, one 3 s sleep, RuntimeError out of both the soft and the
            # hard path. The window is seconds wide rather than one await long,
            # and portal 5xx storms are documented in this very file, so it is
            # the likelier of the two races, not the edge case.
            #
            # One check at the top of the body covers entry and every re-entry,
            # which is why the pre-loop copy is gone rather than kept alongside.
            #
            # ``is True`` and not merely truthy: most tests here hand the
            # connector a MagicMock, whose auto-created ``.closed`` attribute is
            # a Mock and therefore truthy, which made this guard swallow nine
            # live tests the first time it was written. aiohttp's
            # ClientSession.closed is a real bool property, so the strict test is
            # exact for the thing that matters and inert for every stand-in.
            if getattr(self._session, "closed", False) is True:
                _LOGGER.debug(
                    "EU Data Act: the entry's session is closed, so %s was not "
                    "attempted on try %d (the entry is unloading or reloading; "
                    "the next setup gets a fresh session)",
                    _safe_api_url(url),
                    attempt + 1,
                )
                if soft:
                    return None
                raise CariadError(
                    "EU Data Act: the connection was closed while this read "
                    "was in flight. That happens when the integration entry is "
                    "unloaded or reloaded; nothing is wrong with the account, "
                    "and the next setup opens a new one."
                )

            try:
                async with self._session.get(
                    url, headers=eff_headers, timeout=ClientTimeout(total=_TIMEOUT_S),
                ) as resp:
                    if resp.status >= 400:
                        # Retry a retriable 5xx regardless of ``soft``. This
                        # used to sit inside the soft branch, so a HARD call
                        # (VIN enumeration is one) raised on the first portal
                        # hiccup with no retry at all, while a transport
                        # timeout on the very same call retried three times.
                        # The outcome after the retries is unchanged: soft
                        # gives up as "no data", hard still raises — which
                        # matters, because an empty VIN list is read as "this
                        # account has no cars" and fails setup outright.
                        # #1969 — a 429 with a short, explicit cooldown is the
                        # one case where the server has told us what to do.
                        # Before this, a throttled poll was simply lost: soft
                        # returned "no data", hard reported an outage, and the
                        # newest dataset was never reached. One wait, capped,
                        # and only when the header is present and parseable —
                        # a missing or absurd value leaves the old behaviour
                        # exactly as it was.
                        if resp.status == 429:
                            # Recorded for EVERY 429, before deciding whether
                            # to wait: the second one in a call and the
                            # over-cap case are exactly the observations that
                            # would otherwise be lost, and they are the ones
                            # that say whether our pacing is wrong.
                            _cooldown = retry_after_seconds(resp.headers)
                            self.throttle_count += 1
                            self.last_retry_after_s = _cooldown
                            self.last_throttle_honoured = False
                        if resp.status == 429 and not waited_retry_after:
                            if (
                                _cooldown is not None
                                and 0 < _cooldown <= _PORTAL_RETRY_AFTER_MAX_S
                            ):
                                self.last_throttle_honoured = True
                                waited_retry_after = True
                                _LOGGER.debug(
                                    "EU Data Act portal: throttled, waiting the "
                                    "%d s the portal asked for and retrying once",
                                    _cooldown,
                                )
                                await asyncio.sleep(_cooldown)
                                continue
                        if (
                            resp.status in _RETRIABLE_STATUSES
                            and attempt < len(_PORTAL_RETRY_DELAYS)
                        ):
                            await asyncio.sleep(_PORTAL_RETRY_DELAYS[attempt])
                            continue
                        if soft and resp.status in _TRANSIENT_STATUSES:
                            # Remember the status so a caller can tell a 404 "not
                            # provisioned yet" (delivery_not_ready) from a 5xx/429
                            # portal outage (portal_error).
                            self._last_soft_status = resp.status
                            return None
                        # #465 — a HARD call that ends on a portal-side outage
                        # status is an outage, not a dead session. It used to
                        # raise AuthenticationError with the status only in the
                        # message text, and the VIN-enumeration caller catches
                        # that bare, so a 503 lasting seconds made us refresh
                        # the token or REPLAY THE PASSWORD, retry, and then
                        # surface a "session expired" Repair blaming the user's
                        # login. Same misdiagnosis as the volkswagen.de 502
                        # (#1709) one channel over. UpstreamUnavailableError
                        # exists for exactly this — its docstring records people
                        # reconfiguring their integrations during the 502-storms
                        # because it "looked like wrong credentials" — and the
                        # coordinator already treats it as self-healing.
                        # 401/403 (real session problem) and 404/410 (not
                        # provisioned) are deliberately untouched.
                        if not soft and (
                            resp.status in _PORTAL_OUTAGE_STATUSES
                            or resp.status in outage_statuses
                        ):
                            raise UpstreamUnavailableError(
                                resp.status, brand=self._brand_label
                            )
                        if resp.status == 401:
                            self._debug_dump_auth_state_on_401(
                                url, eff_headers, resp
                            )
                        raise AuthenticationError(
                            f"EU Data Act GET {_safe_api_url(url)} → HTTP {resp.status}"
                        )
                    return await resp.json(content_type=None)
            except (TimeoutError, ClientConnectionError) as err:
                # v2.14.8 — a transport-level timeout/disconnect (portal slow or
                # briefly unreachable) is NOT an auth failure. Retry with the
                # same backoff as a transient 5xx; a soft call then gives up as
                # "no data this poll", a hard call re-raises. NEVER convert it to
                # AuthenticationError — that forces a pointless re-login (the
                # churn v2.12.4 fixed). Fixes #481-#483, where a TimeoutError from
                # _session.get bypassed the status-only retry entirely.
                if attempt < len(_PORTAL_RETRY_DELAYS):
                    await asyncio.sleep(_PORTAL_RETRY_DELAYS[attempt])
                    continue
                if soft:
                    # #1932 — record THAT the portal was unreachable, and with
                    # which exception class, so the caller stops reporting a
                    # transport failure as "your data request is missing".
                    self._last_soft_transport_error = type(err).__name__
                    return None
                raise
        return None

    async def list_vehicle_vins(self) -> list[str]:
        """Return the VINs consented on the portal.

        #1964 (@Hollywoodchaos) — ``outage_statuses`` declares that a 404 or
        410 HERE is the portal failing to list the account's cars, not a dead
        session and not "no such data request". He proved the distinction from
        the outside: logged into the portal in a browser with the same account,
        its own "Veículos associados" section fails with a technical error, so
        the 404 we received was the truth about the portal and not about his
        login. Before this, every status from 400 upwards on this call became
        an ``AuthenticationError``, and the caller turned that into the
        session-expired repair card — which told him to fix the one thing that
        was working.

        Deliberately NOT changed for the metadata endpoint, where #1932
        decided that a 404 means "no such data request" and pinned it with a
        test. Same status, two endpoints, two meanings; the rule now lives at
        the call site that knows which one it is.
        """
        payload = await self._get_json(
            f"{_PORTAL_BASE}{_VEHICLES_PATH}?viewPosition=FRONT_LEFT",
            outage_statuses=(404, 410),
        )
        vins: list[str] = []

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                vin = node.get("vin") or node.get("vehicleIdentificationNumber")
                if isinstance(vin, str) and len(vin) == 17 and vin not in vins:
                    vins.append(vin)
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(payload)
        return vins

    async def _download_dataset_raw(
        self, vin: str, identifier: str, name: str, request_type: str,
    ) -> tuple[bytes | None, bool, int | None]:
        """Download ONE dataset ZIP by name. Returns ``(raw|None, transient, status)``.

        ``(raw, False, 200)`` on success; ``(None, True, status)`` on a transient
        outage status (5xx/429/404); ``(None, True, None)`` on a transport
        timeout/disconnect. A non-transient ``>= 400`` (401/403 session-expired) is
        raised as ``AuthenticationError``, exactly as the single-download path did —
        so the caller's newest→oldest fallback only ever chases genuine outages,
        never a dead session. This GET bypasses ``_get_json``, so the Bearer header
        (v2.13.0) is merged in without clobbering the filename/type headers the
        download endpoint requires.
        """
        dl_headers = {
            "filename": name,
            "type": request_type,
            "User-Agent": _portal_user_agent(),  # #1740
        }
        if self._bearer:
            dl_headers["Authorization"] = f"Bearer {self._bearer}"
        try:
            async with self._session.get(
                f"{_PORTAL_BASE}{_DOWNLOAD_PATH.format(vin=vin, identifier=identifier)}",
                headers=dl_headers,
                timeout=ClientTimeout(total=_TIMEOUT_S),
            ) as resp:
                if resp.status in _TRANSIENT_STATUSES:
                    return None, True, resp.status
                if resp.status >= 400:
                    raise AuthenticationError(
                        f"EU Data Act portal: download → HTTP {resp.status}"
                    )
                return await resp.read(), False, resp.status
        except (TimeoutError, ClientConnectionError):
            # v2.14.8 — a transport timeout/disconnect on the ZIP download is a
            # portal hiccup, not a dead session; report it as transient.
            return None, True, None

    async def get_vehicle_data(
        self, vin: str, request_type: str = "partial"
    ) -> VehicleData:
        """Fetch the latest dataset for *vin* and map it to VehicleData.

        v2.18.0 (Phase C) — ``request_type`` selects the portal request family:
        ``"partial"`` is the 15-min live feed (the default, the coordinator's
        poll); ``"all"`` is the one-time historical export (config snapshot in
        the legacy Car-Net dialect). The two differ only in the metadata path
        and the ``type`` header sent to the datadelivery list/download — the
        parse is shared, since ``map_dataset_to_vehicle_data`` handles both
        dialects. Contract verified against real portal traces (2026-07-17).
        """
        meta_path = _ALL_METADATA_PATH if request_type == "all" else _METADATA_PATH
        d = VehicleData(vin=vin)
        # v2.15.0a10 (#481-residue) — assume "no data this poll" until the
        # dataset actually parses (cleared at the success return below). Every
        # early no-data return keeps this True, so the coordinator carries the
        # previous good values forward instead of blanking entities on a portal
        # timeout/outage. A brand-new car (no prior data) still appears.
        d.no_data = True
        # 1. metadata → identifier. Soft on 404/500: when the continuous
        # data request isn't set up / hasn't propagated yet, the endpoint
        # 404s or 500s. Treat that as "no data yet" — return the bare
        # VehicleData so the vehicle still appears and the data fills in
        # once the portal request goes active, instead of erroring every
        # poll (#393, #424).
        # #1850 (@indigomejor) — reset before the read, not after it. The flag
        # is only written in the soft+transient branch of _get_json, so a 200
        # leaves whatever an earlier poll put there; the message below now
        # reports this status, and reporting a stale one would be worse than
        # reporting none. Mirrors the reset before the listing read further
        # down. Nothing reads it between here and there.
        self._last_soft_status = None
        meta = await self._get_json(
            f"{_PORTAL_BASE}{meta_path.format(vin=vin)}", soft=True,
        )
        identifier = ""
        if request_type != "all":
            # #957/#966 — the 15-min poll now shares the SAME descriptor walk
            # the kickoff/coordinator path uses (``pick_active_15min_identifier``)
            # instead of a dict-only read. A list-shaped metadata payload (the
            # portal's actual shape) used to skip the ``isinstance(meta, dict)``
            # branch entirely, so ``identifier`` stayed empty and every poll
            # reported ``no_request`` even with an active feed. The walker also
            # skips expired descriptors and — since metadata is re-fetched each
            # poll — re-adopts a rotated Identifier automatically (delete+recreate
            # in the portal self-heals on the next poll, no restart needed).
            identifier = pick_active_15min_identifier(meta) or ""
        if not identifier and isinstance(meta, dict):
            # Legacy "all" export dialect + bare-dict responses carry the
            # identifier at the top level (no 15-min descriptor to walk).
            identifier = (
                meta.get("identifier")
                or meta.get("Identifier")
                or meta.get("dataRequestId")
                or ""
            )
        if not identifier:
            # #1932/#1933 — "no identifier" has two causes that call for
            # opposite actions from the user, so they must not share a message.
            # If the metadata read never reached the portal, NOTHING was learned
            # about the data request: that is a VW-side outage, which is exactly
            # what portal_error already means, and the request must be left
            # alone. Only a portal that ANSWERED and still named no identifier
            # is a genuine "not provisioned yet".
            #
            # ``meta is None`` is not load-bearing today: the flag is reset at
            # the top of every _get_json, and the metadata read is the last one
            # before this check, so a set flag already implies meta is None.
            # It is kept because that argument rests on call ORDER — insert one
            # soft read between them and the flag would describe that read
            # instead. Pairing the two makes the branch true by its own terms.
            if meta is None and self._last_soft_transport_error:
                self._note_no_data("portal_error")
                _LOGGER.warning(
                    "EU Data Act portal: could not be reached for %s (%s) — "
                    "this is a VW-side outage, not a problem with your account "
                    "or your consent. Your data request was NOT checked, so do "
                    "not change or delete it; polling resumes on its own once "
                    "the portal answers again.",
                    vin[-6:], self._last_soft_transport_error,
                )
                return d
            self._note_no_data("no_request")
            # #1850 (@indigomejor) — this line used to be the same sentence
            # whatever had happened, and it told a user whose data request was
            # demonstrably active to go and create one. The split in #1932/#1933
            # covers a portal that could not be REACHED; a portal that ANSWERS
            # with an error status lands here too. He had a 404 on this read at
            # 12:03, four `dataset listing unavailable (HTTP 404)` lines after
            # it, and a live request the whole time.
            #
            # The first attempt at this split was wrong, and #1932's own tests
            # caught it: they decide deliberately that a 404 IS the portal
            # saying "no such request", and that the advice must survive for it,
            # "the one case where the user does have something to do". Replacing
            # the advice for a 404 would have overridden that decision on the
            # strength of one report.
            #
            # So the defect is not that a 404 lands here. It is that the line
            # stated the advice as a certainty while his request was live. One
            # message, then: the advice stays verbatim, the status is named when
            # the read recorded one, and the caveat says what his case proves —
            # that this answer does not always mean the request is missing.
            # The reason string stays ``no_request`` either way: it feeds the
            # portal-health sensor's enum and its translations, and a new value
            # would have to be added in several places for a wording change.
            # The one-time historical export reaches this same branch through
            # _ALL_METADATA_PATH, where "continuous data request" is the wrong
            # noun: there is nothing continuous to enable, and telling someone
            # to go and create one sends them to the wrong control. Named as an
            # open loose end when the rest of this message was fixed, so it is
            # closed here rather than left as a known-wrong sentence.
            _one_time = request_type == "all"
            _LOGGER.info(
                "EU Data Act portal: no active %s found for %s%s. If you have "
                "not set one up, %s for this car on the VW data portal (it can "
                "take a while to propagate). If you already have one, leave it "
                "alone — the portal sometimes answers this way while a request "
                "is live, and it clears on its own. Vehicle will show with no "
                "data until then.",
                "historical data export" if _one_time else "data-request",
                vin[-6:],
                f" (the portal answered HTTP {self._last_soft_status})"
                if self._last_soft_status is not None
                else "",
                "request the historical data export"
                if _one_time
                else "enable the continuous data request",
            )
            return d
        # #465 observability — record WHEN this data request was created (its
        # StartDate) so a diagnostic sensor can show the active request's age.
        self.data_request_started_at = _request_start_date(meta, identifier)
        # 2. list datasets → newest non-empty zip. Soft on transient 5xx:
        # during the VW outage this endpoint 500s constantly (#428-#431).
        # A 500 here is the portal misbehaving, not a dead session, so we
        # surface it as "no data this poll" (data_act_no_data notice) rather
        # than raising AuthenticationError and re-logging in pointlessly.
        # A genuine 401/403 still raises (→ session-expired path).
        self._last_soft_status = None
        listing = await self._get_json(
            f"{_PORTAL_BASE}{_LIST_PATH.format(vin=vin, identifier=identifier)}",
            headers={"type": request_type},
            soft=True,
        )
        if listing is None:
            # A 404/410 here means "no delivery yet" (delivery_not_ready); a
            # 5xx/429 is a genuine VW-side outage (portal_error). _get_json records
            # which on a soft miss, so a normal wait isn't mislabelled a fault.
            # #1932 — a read that never got a response is the third case, and
            # it is an outage too. "empty" claims the portal answered and had
            # nothing for us, which is the opposite of what happened.
            unreachable = self._last_soft_transport_error
            self._note_no_data(
                "portal_error"
                if unreachable
                or (self._last_soft_status or 0) in _PORTAL_OUTAGE_STATUSES
                else "empty"
            )
            _LOGGER.info(
                "EU Data Act portal: dataset listing unavailable for %s (%s); "
                "treating as no data this poll.",
                vin[-6:],
                unreachable or f"HTTP {self._last_soft_status or 'n/a'}",
            )
            return d
        files = listing if isinstance(listing, list) else listing.get("files", [])
        # (name, delivery_ts) per content file; keep array index as the tie/
        # fallback order so a listing with no timestamp behaves as before.
        cands: list[tuple[str, float | None, int]] = []
        # #2209 - creation times of the listed placeholders, kept only to count
        # how many are newer than the file that ends up being read.
        placeholder_ts: list[float] = []
        placeholder_total = 0
        for idx, f in enumerate(files):
            if not isinstance(f, dict):
                continue
            name = f.get("name")
            if isinstance(name, str):
                # #529 step 4: prefer an explicit delivery timestamp over array
                # order (the array is NOT guaranteed newest-last). createdOn is
                # the portal's field (confirmed in the reference reader); accept
                # a few aliases defensively.
                dts = None
                for tk in ("createdOn", "created_on", "createdAt", "creationDate"):
                    if tk in f:
                        dts = _parse_ts(f.get(tk))
                        if dts is not None:
                            break
                if not name.endswith(_NO_CONTENT_SUFFIX):
                    cands.append((name, dts, idx))
                else:
                    placeholder_total += 1
                    if dts is not None:
                        placeholder_ts.append(dts)
        # #2209 - the count for THIS poll, set before any early return so no
        # path keeps the value of an earlier poll. No file read yet: every
        # listed placeholder is newer than nothing; None for an empty listing.
        # It is replaced below once a file has been chosen.
        self.last_newer_empty_files = (
            placeholder_total if (files if isinstance(files, list) else []) else None
        )
        if not cands:
            # #709 — distinguish the three "no usable file" cases so a stuck feed
            # is diagnosable: (a) the listing was empty, (b) the portal IS
            # generating 15-min files but every one is a "no content" placeholder
            # (the request is active, the car just hasn't fed telemetry into it —
            # usually starts once it's driven/woken), or (c) the file objects came
            # back in an unexpected shape (no "name"). Names are not logged (they
            # can carry identifiers); only counts.
            _flist = files if isinstance(files, list) else []
            _raw_n = len(_flist)
            _named = sum(
                1 for f in _flist
                if isinstance(f, dict) and isinstance(f.get("name"), str)
            )
            _nc = sum(
                1 for f in _flist
                if isinstance(f, dict)
                and isinstance(f.get("name"), str)
                and f["name"].endswith(_NO_CONTENT_SUFFIX)
            )
            if _raw_n and _named == _raw_n and _nc == _raw_n:
                self._note_no_data("no_content")
                _LOGGER.info(
                    "EU Data Act portal: %s has %d dataset file(s) this cycle but "
                    "all are 'no content' placeholders — the request is active, the "
                    "car just hasn't delivered telemetry into it yet (it usually "
                    "starts once the car is driven or woken). The vehicle will fill "
                    "in as soon as real data arrives.",
                    vin[-6:], _raw_n,
                )
            else:
                self._note_no_data("empty")
                _LOGGER.debug(
                    "EU Data Act portal: no usable dataset files for %s yet "
                    "(raw=%d, named=%d, no_content=%d, listing=%s)",
                    vin[-6:], _raw_n, _named, _nc, type(listing).__name__,
                )
            return d
        # Newest by delivery ts when present; files without a ts sort below those
        # with one (-inf), and ties / a fully-tsless listing fall back to array
        # order (the original names[-1] behaviour).
        # 3. download ZIP → JSON, newest→oldest with a transient fallback. On a
        # transient download error (5xx/429/timeout) we try the next-older listed
        # dataset instead of skipping the whole poll (adopted from TommiG1, which
        # loops the listing newest→oldest). A non-transient 401/403 still raises
        # (session expired), and a parsed-but-EMPTY newest is NEVER overridden by an
        # older dataset (only download outages fall back — we don't serve stale
        # telemetry as fresh). Capped at _MAX_DATASET_FALLBACK so a full outage
        # can't turn one poll into many hammering requests.
        ranked = [
            c[0] for c in sorted(
                cands,
                key=lambda c: (c[1] if c[1] is not None else float("-inf"), c[2]),
                reverse=True,
            )
        ]
        raw: bytes | None = None
        chosen: str | None = None
        saw_outage = False
        for name in ranked[:_MAX_DATASET_FALLBACK]:
            # #2208 — the download reaches the session directly (see its
            # docstring), so the per-attempt guard in _get_json does not cover
            # it. The metadata and the listing reads are two awaits before this
            # loop and every download is another one: an unload during any of
            # them closes the session under the running poll, and the next GET
            # raised aiohttp's bare RuntimeError("Session is closed") into the
            # error reporter. Checked right before each call, with no await
            # between the check and the request; ``is True`` for the reason
            # given in _get_json. No _note_no_data: the portal was not asked,
            # so there is no outcome to record, and the entry is going away.
            if getattr(self._session, "closed", False) is True:
                _LOGGER.debug(
                    "EU Data Act: the entry's session closed during the poll for "
                    "%s, so no dataset was downloaded (the entry is unloading or "
                    "reloading; the next setup gets a fresh session)",
                    vin[-6:],
                )
                return d
            got, _transient, st = await self._download_dataset_raw(
                vin, identifier, name, request_type
            )
            if got is not None:
                raw, chosen = got, name
                break
            if st is not None and st in _PORTAL_OUTAGE_STATUSES:
                saw_outage = True
        # #2209 - a file was chosen: count the placeholders listed after it;
        # unknown when it has no creation time to compare against. With no
        # file chosen the count set above (all listed placeholders) stands.
        if chosen is not None:
            _read_ts = next((c[1] for c in cands if c[0] == chosen), None)
            self.last_newer_empty_files = (
                sum(1 for t in placeholder_ts if t > _read_ts)
                if _read_ts is not None else None
            )
        if raw is None or chosen is None:
            # Every attempted dataset returned a transient outage / timeout — same
            # "don't burn the session, no data this poll" outcome as before.
            self._note_no_data("portal_error" if saw_outage else "empty")
            _LOGGER.info(
                "EU Data Act portal: all %d candidate dataset(s) returned a "
                "transient error for %s; treating as no data this poll.",
                min(len(ranked), _MAX_DATASET_FALLBACK), vin[-6:],
            )
            return d
        payload = _unzip_json(raw, chosen)
        field_ts: dict[str, float] = {}  # #529: resolved per-field capture ts
        field_syn: dict[str, set[str]] = {}  # v2.15.4: bare/qualified synonym map
        contested: dict[str, set[str]] = {}  # same capture time, disagreeing values
        field_uuids: dict[str, set[str]] = {}  # field name -> its points' content UUID(s)
        delivery: dict[str, set[str]] = {}  # #465: valued vs value-less names
        ts_inherited: set[str] = set()  # #2096: stamps borrowed from a neighbour
        ts_paired: set[str] = set()  # #2096: stamps paired by key
        fields = _walk_fields(
            payload, field_ts, field_syn, contested, field_uuids, delivery,
            ts_inherited, ts_paired,
        )
        # #465 BooM80 — record the value/value-less split BEFORE the empty-dataset
        # early return, so the diagnostic reflects THIS parse even when VW shipped
        # only names (all value-less → fields empty → treated as "no data").
        self._record_field_delivery(delivery)
        _LOGGER.debug(
            "EU Data Act portal: %s dataset carried %d fields (%d value-less)",
            vin[-6:], len(fields), self.last_valueless_count,
        )
        # v2.13.0 (P1) — an empty/no-content ZIP (now returned as {} instead of
        # raising) means no data this poll: flag it so the no-data notice fires,
        # and do NOT mark the vehicle online with a blank dataset.
        if not fields:
            self._note_no_data("empty")
            return d
        self._note_data_ok()
        # #465 — remember WHEN THE PORTAL created the file we just parsed. The
        # listing's createdOn was only a sort key until now.
        self.last_dataset_created_at = _epoch_or_iso(
            next((str(c[1]) for c in cands if c[0] == chosen and c[1] is not None), None)
        )
        d.no_data = False  # real dataset parsed → this is a genuine good poll
        d.connection_state = "online"
        # P1-5 — hand the RAW dataset ZIP to the opt-in diagnostic archive, but
        # only for a genuine dataset (fields parsed). Fire-and-forget: the
        # callback schedules a bounded executor write and any failure there must
        # never disturb the poll, so it is fully guarded.
        if self.on_raw_dataset is not None:
            try:
                self.on_raw_dataset(vin, raw, chosen)
            except Exception:  # noqa: BLE001  # pragma: no cover - defensive
                _LOGGER.debug("EU Data Act: raw-dataset archive hook failed")
        return map_dataset_to_vehicle_data(
        fields, d, field_ts, field_syn, contested, field_uuids, ts_inherited,
        ts_paired,
    )

    async def get_relation_nickname(self, vin: str) -> str | None:
        """Best-effort vehicle nickname from the relation endpoint."""
        try:
            rel = await self._get_json(
                f"{_PORTAL_BASE}{_RELATION_PATH.format(vin=vin)}",
                headers={"traceid": f"vehicle-relation-{uuid.uuid4()}"},
            )
        except Exception:  # noqa: BLE001
            return None
        if isinstance(rel, dict):
            nick = (rel.get("relation") or {}).get("vehicleNickname")
            return nick if isinstance(nick, str) else None
        return None


def _unzip_json(raw: bytes, name: str) -> dict[str, Any]:
    """Extract the JSON dataset from a portal ZIP, or ``{}`` if there is none.

    v2.13.0 (P1) — a 200 that returns an empty / no-content / corrupt ZIP is
    "no data this poll", NOT an authentication failure. Returning ``{}`` lets
    ``get_vehicle_data`` record ``last_no_data_reason="empty"`` instead of
    raising ``AuthenticationError``, which used to burn the session on a
    pointless re-login. The genuine auth decision is made by HTTP status at the
    call sites (401/403 → raise), never by ZIP-parse outcome.
    """
    if name.endswith(_NO_CONTENT_SUFFIX):
        return {}
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            members = [n for n in zf.namelist() if n.lower().endswith(".json")]
            if not members:
                return {}
            with zf.open(members[0]) as fh:
                parsed = json.loads(fh.read().decode("utf-8"))
            if not isinstance(parsed, dict):
                # A non-dict root was read as "no data this poll", which in a
                # log is indistinguishable from a genuinely empty delivery —
                # the one failure mode this project treats as worse than an
                # error. No real export has ever had one: every tracked fixture
                # is a dict root, and @Adcad1970's "flat list of 67 objects"
                # (#1950) is the Data array INSIDE one. So this deliberately
                # does not start handling the shape — inventing handling for a
                # payload nobody has seen is how untested branches are born.
                # It makes the case visible if VW ever ships it. Shape only:
                # no file name, no values.
                _LOGGER.warning(
                    "EU Data Act portal: the dataset JSON has a %s at its root "
                    "instead of an object (%d top-level item(s)) — this poll is "
                    "treated as empty. Nothing is wrong with your account; "
                    "please report this, it is a delivery shape we have not "
                    "seen.",
                    type(parsed).__name__,
                    len(parsed) if isinstance(parsed, (list, str)) else 0,
                )
                return {}
            return parsed
    except (zipfile.BadZipFile, ValueError, KeyError, OSError):
        return {}


def parse_export_zip(raw: bytes, vin: str, name: str = "export.zip") -> VehicleData:
    """Map a raw EU Data Act export ZIP (bytes) to VehicleData, fully offline.

    This is the exact parse the portal download path runs (unzip → flatten →
    map), split out so a ZIP the user downloaded from the VW data portal by hand
    imports identically to one the connector fetches itself — no portal session,
    no network. Mirrors ``get_vehicle_data``'s tail: ``no_data`` stays True and
    nothing is mapped when the ZIP has no usable JSON dataset, so a caller can
    tell an empty / wrong file from a real one.
    """
    d = VehicleData(vin=vin)
    d.no_data = True
    payload = _unzip_json(raw, name)
    field_ts: dict[str, float] = {}
    field_syn: dict[str, set[str]] = {}
    contested: dict[str, set[str]] = {}  # #1088 — same as get_vehicle_data
    field_uuids: dict[str, set[str]] = {}  # field name -> its points' content UUID(s)
    ts_inherited: set[str] = set()  # #2096
    ts_paired: set[str] = set()  # #2096
    fields = _walk_fields(
        payload, field_ts, field_syn, contested, field_uuids, None, ts_inherited,
        ts_paired,
    )
    if not fields:
        return d
    d.no_data = False  # real dataset parsed → mirror get_vehicle_data:3322
    return map_dataset_to_vehicle_data(
        fields, d, field_ts, field_syn, contested, field_uuids, ts_inherited,
        ts_paired,
    )
