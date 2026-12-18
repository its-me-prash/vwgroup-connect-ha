# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Volkswagen.de website authproxy connector — OPT-IN, BETA, read-only.

v2.14.0 — a SECOND, attestation-free read channel for VW passenger cars,
parallel to (and independent of) the EU Data Act portal path. It rides the
confidential server-side OAuth client that ``www.volkswagen.de`` already
runs for its "myVolkswagen" web area, so it never touches the Play-Integrity
/ App-Check wall that killed the native WeConnect token path.

Architecture (mirrors the EU Data Act cookie connector, different host):
  1. GET ``/app/authproxy/login`` on ``www.volkswagen.de``. The authproxy
     starts an OIDC login and redirects us into the SAME Auth0 universal
     login at ``identity.vwgroup.io`` the rest of the integration already
     handles (email + password, optional email-OTP MFA).
  2. The authproxy's OWN backend consumes the OAuth code and sets first-
     party session cookies on ``www.volkswagen.de`` — we never exchange a
     code ourselves (we are not the confidential client; we cannot).
  3. Authenticated reads go to ``/app/authproxy/{fag}/proxy/...`` which the
     site reverse-proxies to the real VW backends. Some calls carry the
     literal header ``user-id: __userId__`` which the authproxy substitutes
     for the signed-in user's real id server-side.

This channel is **read-only** and dormant unless the user explicitly opts
into the "Volkswagen.de website (beta)" mode in the config flow. It is wired
additively into ``VWEUClient`` (see ``_website_proxy``) exactly the way the
EU Data Act portal connector is wired through ``_eu_portal`` — it never
changes behaviour for any other mode/brand.

We reuse the Auth0 form/cookie/MFA mechanics from ``idk.py`` and the
form-field/parse helpers from ``_eu_data_act.py`` rather than re-deriving
them. Endpoint paths and response field names were cross-checked against the
community VW website-portal connector (rafaelhutter/ha-volkswagen-connect,
MIT); the parser below is our own. v2.16.0 extends that cross-check to the
live-status read recipe: the shared ``traceId`` + ``Accept-Language: de-DE``
headers, the ``gdc=myvw-wcar-prod`` + ``resourceHost=myvw-vcf-prod`` query
pair, the ``len(warningLights)`` warning-count, and the ``transactionhistory``
``remotelockunlock`` + ``actionSuccess`` newest-first lock/unlock logic.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from aiohttp import ClientError, ClientSession, ClientTimeout, TooManyRedirects

from ._http2 import H2Session

from ..._canaries import CANARY_WEBSITE_AUTHPROXY
from .._util import drop_charge_sentinel, drop_odometer_sentinel
from .._bff_error_codes import decode_bff_error, reason_for_bff_code
from .._util import safe_error_token
from ..exceptions import (
    AuthProxyUnavailableError,
    APIError,
    AuthenticationError,
    CommandFailureReason,
    InvalidCredentialsError,
    WebsiteConsentRequiredError,
    WebsiteLoginIncompleteError,
)
from ..models import VehicleData
from ._eu_data_act import _login_fields, _login_error, _resolve_action, _TC_MARKERS

if TYPE_CHECKING:
    from .._authproxy import (
        AuthproxyImage,
        AuthproxyRelation,
        AuthproxyRelations,
        AuthproxyVehicleInfo,
    )

_LOGGER = logging.getLogger(__name__)

_SITE_BASE = "https://www.volkswagen.de"
_IDENTITY_BASE = "https://identity.vwgroup.io"
_REDIRECT_URL = (
    "https://www.volkswagen.de/de/besitzer-und-nutzer/myvolkswagen.html"
)

# The login trigger fans out across two upstream "function access groups"
# (``fag``): ``vw-de`` (the myVolkswagen web backend) and ``vwag-weconnect``
# (the WeConnect vehicle backend). Each gets its own scope set. The authproxy
# does the confidential OIDC exchange and lands the browser back on
# ``_REDIRECT_URL`` with first-party cookies set.
# #1659 — what a decoded BFF refusal actually asks the user to DO. Only codes
# the command path already classifies as an entitlement gap get a sentence, and
# the two gaps get DIFFERENT sentences: an expired subscription is fixed by
# paying, a not-entitled account by being enrolled for the service. Everything
# else (transient, consent, backend) gets none — inventing an action for a code
# we have not understood is how a reporter loses a day.
_ENTITLEMENT_HINTS: dict[CommandFailureReason, str] = {
    CommandFailureReason.SUBSCRIPTION_EXPIRED: (
        "this read needs an active paid connected-services subscription for "
        "this car; check it in the brand app."
    ),
    CommandFailureReason.NOT_ENTITLED: (
        "this account is not enrolled for that service on this car; enrol it "
        "in the brand app."
    ),
}

_LOGIN_PATH = "/app/authproxy/login"
_LOGIN_PARAMS: dict[str, str] = {
    "fag": "vw-de,vwag-weconnect",
    "scope-vw-de": (
        "profile,address,phone,carConfigurations,dealers,cars,vin,"
        "profession"
    ),
    "scope-vwag-weconnect": "openid,mbb",
    "prompt-vwag-weconnect": "none",
    "redirectUrl": _REDIRECT_URL,
    "sessionTimeout": "1800",
}

# Reverse-proxy data endpoints. ``{vin}`` is substituted per call.
_RELATIONS_PATH = (
    "/app/authproxy/vw-de/proxy/v2/users/me/relations?resourceHost=myvw-vum-prod"
)
# charging/status + maintenance/status are built at call time via
# _authproxy.build_charging_url / build_maintenance_url so they carry the
# per-platform ``gdc`` + live VCF host (#1357 — the param-less form returned no
# live body for MEB/ID.x cars).

# Realistic desktop browser identity — the authproxy fronts a public website
# and is content-negotiation sensitive on the login pages.
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)
_TIMEOUT_S = 60

# Transient server statuses worth a short backoff before we give up on a
# single poll, mirroring the EU Data Act connector's softening. A genuine
# 401/403 (session dead) is never swallowed here — it propagates so the
# caller can re-login.
_RETRIABLE_STATUSES = frozenset({500, 502, 503, 504})
_RETRY_DELAYS = (3.0, 6.0)

# A stale authproxy session answers data calls with 401/403 (and 428
# Precondition Required) — treat those as "re-login". NOT 412 Precondition
# Failed: verified live 2026-07-12 that 412 is a per-VEHICLE precondition — an
# MBB/Car-Net car queried with the WeConnect ``gdc`` 412s while the session is
# still fully valid (relations returns 200). Treating 412 as an auth failure
# re-logged in on every poll → email-OTP thrash + silent no-data for MBB cars.
# 412 now degrades to "no data this poll" (see ``_get_json``), and the optional
# live-status reads pass ``optional=True`` so a car that simply doesn't serve a
# given read (401/403) can't force a re-login loop either.
_AUTH_FAIL_STATUSES = frozenset({401, 403, 428})

# #632 — VW's silent SSO (prompt=none) now chains TWO OAuth dances through Auth0
# federation, so the resume redirect chain runs long — past aiohttp's default cap
# of 10 and, for some regional accounts, past our old 20. A too-low cap aborts a
# perfectly good resume with TooManyRedirects. 30 gives the federation chain room
# while still bounding a genuine redirect loop.
_MAX_SSO_REDIRECTS = 30

# v2.15.13 — PROACTIVE session-roll debounce. The vw.de authproxy session's
# downstream tokens expire ~30 min after the last login (our own
# ``sessionTimeout=1800``) and are NOT renewed by data reads, and the identity
# SSO behind the silent refresh lapses if it isn't exercised. The poll cadence
# is ~15 min, so on a slow/aliased cycle the SSO can die between polls; the NEXT
# read then eats a guaranteed auth-fail, and if the identity twin also lapsed it
# forces a full re-OTP (re-add). Rolling the session PROACTIVELY each cycle —
# well inside the 30-min window — keeps it alive; the debounce stops a multi-VIN
# poll from re-rolling within the same cycle. (This is a silent-degradation bug:
# the user just sees stale data on our #1 read-path hedge and files no issue.)
_PROACTIVE_ROLL_INTERVAL_S = 600.0

# v4.7.11 (parity ADOPT, #1229) — master data (model name / year / colour / engine)
# and the exterior render URL list are STATIC per car, yet both were re-fetched on
# EVERY poll in the get_vehicle_data tail (fill-only). Cache them per-VIN in memory
# on a monotonic-clock TTL so a car that already has its name + renders doesn't spend
# two extra GETs each cycle: master data barely changes → 24 h; the render URLs are
# public-CDN links but could rotate, so keep them on the shorter 6 h TTL.
_STATIC_MASTER_TTL_S = 86400
_STATIC_IMAGES_TTL_S = 21600

# v4.7.11 (#465/#632/#966) — OPT-IN credential re-login cooldown. When the silent
# SSO resume is dead AND the user opted in, refresh() may replay the stored
# password ONCE per this window (see relogin_if_allowed). 900 s ≈ one poll cycle,
# so a persistently dead SSO triggers at most one credential login — and thus at
# most one VW email-OTP — every ~15 min, never a per-VIN storm. Together with the
# v4.7.10 per-cycle resume latch this bounds retries from both directions.
_CRED_RELOGIN_COOLDOWN_S = 900.0

# v2.14.9 — cookie persistence spans BOTH hosts: the portal session cookies on
# www.volkswagen.de AND the ``auth0`` SSO cookie on identity.vwgroup.io. The
# SSO cookie is host-only (aiohttp exposes an empty domain for it), so it must
# be captured and broadcast across both hosts explicitly — otherwise the silent
# session-resume can't re-establish and every restart loops / re-prompts OTP.
_COOKIE_HOSTS = (f"{_SITE_BASE}/", f"{_IDENTITY_BASE}/")
# The authproxy login sets the website session cookies (``SESSION`` / ``salt``)
# with ``Path=/app/authproxy/``. ``filter_cookies()`` matches the path, so the
# root URL above returns NONE of them and the persisted cookie list silently
# dropped the pair. Without it a restart/resume reaches the BFF without the
# website session and reads can be refused (the measurements read answered
# 4004 missingUserConsent in that state). Export with
# the authproxy path as an extra filter target. aiohttp's filtered morsel has no
# path attribute, so these persist as root cookies — broader than the browser's
# scope, but still sent to every authproxy request and sufficient to resume.
_COOKIE_EXPORT_HOSTS = (*_COOKIE_HOSTS, f"{_SITE_BASE}/app/authproxy/")

# #1355 — redact a URL before it reaches a log OR a copy-pasteable exception
# message. The auth landing URLs on this flow carry the OAuth ``state`` / ``code``
# in the query (and the consent page carries the account UUID as a PATH segment),
# so a bare ``url[:80]`` slice is NOT redaction — the secret sits at the front or
# the tail. Mirror the ``_safe_url`` in idk.py / _eu_data_act.py: keep host+path
# only, drop query + fragment, mask UUID path segments.
_URL_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
# vw.de authproxy read URLs carry the VIN in the path (…/proxy/vehicles/{vin}/…);
# a VIN is owner-identifying PII, so mask it too. Canonical 17-char VIN charset,
# word-bounded — the surrounding literal path segments are lowercase, so no
# false-positive masking.
# v4.7.11 (#465) — MUST be a distinct name from the JSON-body ``_VIN_RE`` defined
# below (``"vin":"…"``): that one is assigned later at module scope and would
# otherwise SHADOW this one, so ``_safe_url`` silently stopped masking path VINs
# (the JSON pattern never matches a URL path). A newly-added INFO log surfaced the
# leak. Keep the two regexes separately named.
_URL_VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")


# #1827 — VW inserted an OPTIONAL advertising opt-in into the login chain on
# 2026-10-13/14 ("Personalised advertising tailored to your requirements"). It is
# NOT the marketing-consent page the IDP already served: different host and path
# (``consent.vwgroup.io/hooks/<name>`` rather than
# ``identity.vwgroup.io/v2/login/ui/marketing-consent``). The page offers a plain
# "Not now" link; following it answers 302 to the IDP's action-hook continue
# endpoint and the login finishes on the portal as before.
#
# Two reporters hit this within the same hours and the landing shows up in their
# logs as the generic "refresh did not land on the portal", because the chain
# simply ends on a host that is not volkswagen.de. Independently reported on
# another integration riding the same authproxy channel.
#
# WE DECLINE, ALWAYS, AND NEVER ACCEPT. The opt-in is optional advertising
# consent, and an integration has no business agreeing to that on a car owner's
# behalf — declining is both the honest default and what the page's own "Not
# now" does. Only a skip link the PAGE offers is followed, never one we build,
# so if VW stops offering it we stop skipping rather than guessing a URL.
#
# Matched by SHAPE (``/hooks/<anything>/skip``) rather than by the one hook name
# observed, so a second hook of the same kind needs no code change. The host is
# pinned, so the shape cannot match somewhere it was never meant to.
_ACTION_HOOK_HOST = "consent.vwgroup.io"
_ACTION_HOOK_SKIP_RE = re.compile(
    r"""href\s*=\s*["'](?P<href>[^"']*/hooks/[^"']*/skip\?[^"']*)["']""",
    re.IGNORECASE,
)

# #2200 (@zdravac, 5.6.1) — the identity provider's own consent question
# ("Einwilligung in die persönliche Gestaltung der digitalen Services", with
# "Ich stimme zu" / "Ich stimme nicht zu"). It has no skip link and is not ours
# to answer; after he answered it in a browser, the channel was added on the
# first try. Pinned host, and only a path whose LAST segment is ``consent``.
_IDENTITY_HOST = "identity.vwgroup.io"


def _is_consent_page(url: str) -> bool:
    """True when the sign-in stopped on a page that asks the account for consent.

    Two pages: the identity provider's ``.../consent`` question (#2200) and an
    optional hook on ``consent.vwgroup.io`` that the decline could not remove,
    because it offered no skip link or the decline request failed (#1827).
    Host compared exactly, so a host
    that merely starts with one of them does not count; the query is ignored.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host == _ACTION_HOOK_HOST:
        return True
    segments = [s for s in parsed.path.split("/") if s]
    return host == _IDENTITY_HOST and bool(segments) and segments[-1].lower() == "consent"


def _safe_url(url: str) -> str:
    """Host+path of *url*, query + fragment stripped, UUID + VIN path segments masked."""
    try:
        p = urlparse(url)
        safe = _URL_UUID_RE.sub("<uuid>", f"{p.netloc}{p.path}")
        return _URL_VIN_RE.sub("<vin>", safe) or "<empty-url>"
    except Exception:  # noqa: BLE001
        return "<unparseable-url>"


# A refusal field value is recorded only when it is a short word like
# ``invalid_token`` or a code of at most six digits like ``4007``: no spaces
# (never a sentence) and no mixed letters and digits (never a VIN, UUID or id).
_REFUSAL_TOKEN_RE = re.compile(r"\d{1,6}|[A-Za-z_.:-]{1,40}")
_MEDIA_TYPE_RE = re.compile(r"[a-z0-9.+-]{1,30}/[a-z0-9.+-]{1,60}")
_REFUSAL_FIELDS = ("code", "errorCode", "error", "status")


def _refusal_detail(body: str, content_type: str) -> str:
    """#923 — a label for the body of an optional read's 401/403, without PII.

    A known BFF code gives its number and name. Otherwise the short token
    values of ``code``, ``errorCode``, ``error`` and ``status`` (top level or
    under ``error``) are kept, then the top-level key names, then only the
    content type and length. Free text and other values are never kept. An
    empty body gives ``""``, so such a refusal still reads as the bare status.
    """
    if not body or not body.strip():
        return ""
    decoded = decode_bff_error(body)
    if decoded is not None:
        return f" (BFF {decoded[0]} {decoded[1]})"
    try:
        parsed = json.loads(body)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        err = parsed.get("error")
        container = err if isinstance(err, dict) else parsed
        parts = []
        for key in _REFUSAL_FIELDS:
            value = container.get(key)
            if isinstance(value, bool) or value is None:
                continue
            token = str(value)
            if _REFUSAL_TOKEN_RE.fullmatch(token):
                parts.append(f"{key}={token}")
        if parts:
            return f" ({', '.join(parts)})"
        keys = sorted(
            k for k in parsed if isinstance(k, str) and _REFUSAL_TOKEN_RE.fullmatch(k)
        )
        return f" (json keys: {', '.join(keys[:8]) or 'none'})"
    ctype = (content_type or "").split(";")[0].strip().lower()
    if not _MEDIA_TYPE_RE.fullmatch(ctype):
        ctype = "unknown type"
    return f" ({ctype}, {len(body)} chars)"


def _http_status_from_exc(exc: BaseException) -> str:
    """HTTP status pulled from an authproxy read exception for diagnostics.

    ``_get_json`` raises ``AuthenticationError(f"... -> HTTP {status}")``, so the
    status is the one thing attributable to a walled core read without threading
    it back up the stack. Returns the digits, or ``"auth-fail"`` when absent — a
    value-safe probe key, never the raw message."""
    m = re.search(r"HTTP (\d{3})((?: \(BFF [^)]+\))?)", str(exc))
    return (m.group(1) + m.group(2)) if m else "auth-fail"


def _redacted_cookie_summary(cookies: list[dict[str, Any]]) -> str:
    """A value-free, one-line summary of a cookie set for debug logging (#966).

    Lists each cookie's name, host and path plus expiry — but NEVER its value —
    so a resume that dies ~20-30s after a restart (@Jradon001) can be diagnosed
    from the cookie diff between the successful reload and the failing one,
    without ever writing a session secret to the log.
    """
    return ", ".join(
        f"{c.get('name', '?')}@{c.get('domain', '?')}{c.get('path', '')}"
        f" exp={c.get('expires') or '-'}"
        for c in cookies
    ) or "(none)"

# JSON-body VIN scan (relations parse, list_vehicle_vins) — distinct from the URL
# path masker ``_URL_VIN_RE`` above; see the shadow note there (#465).
_VIN_RE = re.compile(r'"vin"\s*:\s*"([A-HJ-NPR-Z0-9]{17})"')


def _to_float(raw: Any) -> float | None:
    """Best-effort float; tolerates comma decimals; never raises."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return float(str(raw).replace(",", "."))
    except (ValueError, TypeError):
        return None


def _to_int(raw: Any) -> int | None:
    """Best-effort int via float (so ``"82.0"`` → 82); never raises."""
    f = _to_float(raw)
    return int(f) if f is not None else None


def _kelvin_to_celsius(raw: Any) -> float | None:
    """Convert a Kelvin scalar to Celsius, rounded to 1 dp. None-safe."""
    k = _to_float(raw)
    return round(k - 273.15, 1) if k is not None else None


def _parse_captured_ts(raw: Any) -> datetime | None:
    """Parse a ``carCapturedTimestamp`` (ISO string or datetime) to a tz-aware
    UTC datetime, or None. Tolerant: unparseable / empty / wrong-type → None."""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str) and raw:
        try:
            ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return None


def _bump_last_seen(d: VehicleData, raw: Any) -> None:
    """v4.7.10 (#1419 Ra72xx) — advance ``d.last_seen_at`` to the freshest
    ``carCapturedTimestamp`` the vw.de mappers see. The stale_data Repair +
    data_stale binary anchor solely on ``last_seen_at``, which this LIVE channel
    never set → on a portal-supplemented VW EU car the only ``last_seen_at`` was
    the EU Data Act snapshot's frozen capture time (98 h), so the car was flagged
    "not updated in 98 h" every day even while vw.de delivered live readings.
    Advance-only across the payloads (charging blocks, maintenance, position);
    the raw ISO string is stored (``_capture_age_s`` already parses both types)."""
    new = _parse_captured_ts(raw)
    if new is None:
        return
    cur = _parse_captured_ts(d.last_seen_at)
    if cur is None or new > cur:
        d.last_seen_at = raw


def _stamp_captured(d: VehicleData, raw: Any, attr: str) -> None:
    """Record a block's ``carCapturedTimestamp`` as the capture time of *attr*.

    The vw.de bodies are the car's last upload, not a live reading: a parked
    car answers with the same values and the same stamp on every poll, so the
    poll time says nothing about how old a value is. ``_bump_last_seen`` keeps
    only the newest stamp across all blocks for the whole car; this keeps each
    value's own one in ``field_captured_ts``, which the merge carries for the
    owning channel and the entity shows as ``data_captured_at``.

    Called right where a mapper sets the value, like ``record_as`` in the
    portal mapper, so a value another block filled keeps that block's stamp.
    ISO 8601 in UTC, the form the portal stamps use. An unparseable or missing
    stamp records nothing.
    """
    ts = _parse_captured_ts(raw)
    if ts is not None:
        d.field_captured_ts[attr] = ts.astimezone(timezone.utc).isoformat()


def _newer_than_recorded(d: VehicleData, attr: str, raw_ts: Any) -> bool:
    """True when *raw_ts* is newer than the per-field stamp already recorded.

    The vw.de live mappers overwrite each other only by freshness, never by call
    order: ``charging/status`` and ``maintenance/status`` may answer with older
    car-captured stamps than the dedicated ``measurements`` read in the same poll.
    A missing incoming stamp is treated as "no evidence", so it can only fill an
    unstamped field, never replace a stamped one.
    """
    new = _parse_captured_ts(raw_ts)
    if new is None:
        return d.field_captured_ts.get(attr) is None
    old = _parse_captured_ts(d.field_captured_ts.get(attr))
    return old is None or new > old


def map_measurements_to_vehicle_data(payload: Any, d: VehicleData) -> VehicleData:
    """Map the dedicated VCF ``measurements`` body onto ``VehicleData``.

    Endpoint/form verified live on an ID.3 (WCAR, 2026-12-11)::

        vehicles/{vin}/measurements?gdc=myvw-wcar-prod
            &resourceHost=myvw-vcf-prod&id=range,fuelLevel,odometer

    This is the attestation-free read the myVolkswagen WeConnect feature app uses;
    it is fresher than both ``charging/status`` and the EU-DA batch, so every
    value is written only when its ``carCapturedTimestamp`` beats the per-field
    stamp already on the object. Range/fuel/odometer ids are optional — a car that
    serves only some of them simply fills those.
    """
    from .._authproxy import parse_vcf_measurements  # noqa: PLC0415

    entries = parse_vcf_measurements(payload)
    if not entries:
        return d

    _COMBUSTION = {"gasoline", "petrol", "diesel", "gas", "cng", "lpg"}

    def _set_int(attr: str, value: Any, ts: Any, *, lo: int = 0, hi: int | None = None) -> None:
        val = _to_int_str(value)
        if val is None or val < lo or (hi is not None and val > hi):
            return
        if not _newer_than_recorded(d, attr, ts):
            return
        setattr(d, attr, val)
        _stamp_captured(d, ts, attr)

    rng = entries.get("range") or {}
    rts = rng.get("ts")
    rprops = rng.get("props") or {}
    electric = _to_int_str(rprops.get("electricRange_km"))
    if electric is not None and electric >= 0:
        if _newer_than_recorded(d, "electric_range_km", rts):
            d.electric_range_km = electric
            _stamp_captured(d, rts, "electric_range_km")
        if _newer_than_recorded(d, "range_km", rts):
            d.range_km = electric
            _stamp_captured(d, rts, "range_km")
    for _name in (
        "dieselRange_km",
        "gasolineRange_km",
        "petrolRange_km",
        "gasRange_km",
        "cngRange_km",
        "lpgRange_km",
    ):
        if rprops.get(_name) is not None:
            _set_int("combustion_range_km", rprops.get(_name), rts)
            break
    _set_int("adblue_range_km", rprops.get("adBlueRange_km"), rts)

    fuel = entries.get("fuelLevel") or {}
    fts = fuel.get("ts")
    fprops = fuel.get("props") or {}
    soc = _to_int_str(fprops.get("currentSOC_pct"))
    if soc is not None and 0 <= soc <= 100 and _newer_than_recorded(d, "battery_soc", fts):
        d.battery_soc = soc
        d.has_battery = True
        d.is_electric = True
        _stamp_captured(d, fts, "battery_soc")
    level = _to_int_str(fprops.get("currentFuelLevel_pct"))
    if level is not None and 0 <= level <= 100 and _newer_than_recorded(d, "fuel_level", fts):
        d.fuel_level = level
        d.has_combustion = True
        _stamp_captured(d, fts, "fuel_level")
    _engine = str(fprops.get("primaryEngineType") or "").strip().lower()
    if _engine in ("electric", "ev"):
        d.is_electric = True
        d.has_battery = True
    elif _engine in _COMBUSTION:
        d.has_combustion = True

    odo_entry = entries.get("odometer") or {}
    ots = odo_entry.get("ts")
    oprops = odo_entry.get("props") or {}
    odo = drop_odometer_sentinel(_to_int_str(oprops.get("odometer_km")))
    if odo is not None and _newer_than_recorded(d, "odometer_km", ots):
        d.odometer_km = odo
        _stamp_captured(d, ots, "odometer_km")

    for _entry in entries.values():
        _bump_last_seen(d, _entry.get("ts"))
    return d


def map_charging_to_vehicle_data(payload: Any, d: VehicleData) -> VehicleData:
    """Map a ``charging/status`` response onto ``VehicleData``.

    The authproxy reverse-proxies the WeConnect charging surface, so the body
    is the familiar ``{"data": {"batteryStatus", "chargingStatus",
    "plugStatus"}}`` shape. Every read is defensive — a missing block or
    field leaves the corresponding ``VehicleData`` attribute at its default.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return d
    battery = data.get("batteryStatus")
    charging = data.get("chargingStatus")
    plug = data.get("plugStatus")
    battery = battery if isinstance(battery, dict) else {}
    charging = charging if isinstance(charging, dict) else {}
    plug = plug if isinstance(plug, dict) else {}
    # Each block carries its own capture time; the body's is the fallback.
    body_ts = data.get("carCapturedTimestamp")
    battery_ts = battery.get("carCapturedTimestamp") or body_ts
    charging_ts = charging.get("carCapturedTimestamp") or body_ts
    plug_ts = plug.get("carCapturedTimestamp") or body_ts

    soc = _to_int(battery.get("currentSOC_pct"))
    if soc is not None:
        d.battery_soc = soc
        d.has_battery = True
        d.is_electric = True
        _stamp_captured(d, battery_ts, "battery_soc")

    erange = _to_int(battery.get("cruisingRangeElectric_km"))
    if erange is not None:
        d.electric_range_km = erange
        _stamp_captured(d, battery_ts, "electric_range_km")
        if d.range_km is None:
            d.range_km = erange
            _stamp_captured(d, battery_ts, "range_km")

    tsoc = _to_int(battery.get("navigationTargetSOC_pct"))
    if tsoc is not None:
        d.target_soc = tsoc
        _stamp_captured(d, battery_ts, "target_soc")

    btemp = _kelvin_to_celsius(battery.get("temperatureHvBattery_K"))
    if btemp is not None:
        d.battery_temp_c = btemp

    # v4.7.2 — HV battery min/max cell temperature, the same leaves the BFF reads
    # (batteryStatus.value.{minTemperature_K,maxTemperature_K}); the authproxy body
    # carries them without the ``.value`` wrapper. Fail-soft: absent → unchanged.
    # These feed the existing hv_battery_{min,max}_temperature_c sensors, so the
    # vw.de channel now delivers cell temperatures the portal feed never carries.
    _bmin = _kelvin_to_celsius(
        battery.get("minTemperature_K") or battery.get("temperatureMin_K")
    )
    if _bmin is not None:
        d.hv_battery_min_temperature_c = _bmin
    _bmax = _kelvin_to_celsius(
        battery.get("maxTemperature_K") or battery.get("temperatureMax_K")
    )
    if _bmax is not None:
        d.hv_battery_max_temperature_c = _bmax

    state = drop_charge_sentinel(charging.get("chargingState"))  # #923-sweep
    if isinstance(state, str) and state:
        d.charging_state = state
        d.is_charging = state.lower() in ("charging", "chargepurposereachedandconservation")
        _stamp_captured(d, charging_ts, "charging_state")

    power = _to_float(charging.get("chargePower_kW"))
    if power is not None:
        d.charging_power_kw = power

    rate = _to_float(charging.get("chargeRate_kmph"))
    if rate is not None:
        d.charging_rate_kmh = rate

    eta = _to_int(charging.get("remainingChargingTimeToComplete_min"))
    if eta is not None:
        d.remaining_charge_time_nav_min = eta

    mode = charging.get("chargeMode")
    if isinstance(mode, str) and mode:
        d.charge_mode = mode

    # v4.7.2 — AC/DC charge type, same leaf the BFF reads
    # (chargingStatus.value.chargeType). Sentinel-guarded, fail-soft.
    ctype = drop_charge_sentinel(charging.get("chargeType"))
    if isinstance(ctype, str) and ctype:
        d.charging_type = ctype

    plug_state = plug.get("plugConnectionState")
    if isinstance(plug_state, str) and plug_state:
        d.plug_state = plug_state
        d.plug_connected = plug_state.lower() == "connected"
        _stamp_captured(d, plug_ts, "plug_state")

    lock_state = plug.get("plugLockState")
    if isinstance(lock_state, str) and lock_state:
        d.connector_locked = lock_state.lower() == "locked"

    ext = plug.get("externalPower")
    if isinstance(ext, str) and ext:
        d.external_power = ext.lower() not in ("unavailable", "off", "")

    # v4.7.10 (#1419) — anchor last_seen_at to the freshest capture the charging
    # body carries. Each status block stamps its own carCapturedTimestamp (BFF
    # shape, verified against the fixtures); take the newest across all of them so
    # the live vw.de read owns the freshness anchor instead of the stale portal.
    for _blk in (battery, charging, plug, data):
        _bump_last_seen(d, _blk.get("carCapturedTimestamp"))

    return d


def _to_int_str(raw: Any) -> int | None:
    """``fuel/status`` ships its numbers as strings ("76", "530", "100.0")."""
    val = _to_float_str(raw)
    return int(round(val)) if val is not None else None


def _to_float_str(raw: Any) -> float | None:
    """A ``fuel/status`` string number, or None.

    Non-finite tokens are rejected, not just malformed ones: ``float("nan")`` and
    ``float("inf")`` succeed, and Python's json decoder accepts bare ``NaN`` /
    ``Infinity`` literals by default, so such a value can reach here from a real
    response. Passing it on would then blow up in ``int(round(...))`` with a
    ValueError/OverflowError — neither of which the read's guard catches, so a
    single junk token would take down the whole poll and discard the charging and
    maintenance data already collected beside it. Found by an adversarial review.
    """
    if raw is None:
        return None
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None

def _fuel_engine_blocks(payload: Any) -> list[tuple[str, dict[str, str]]]:
    """Normalise a ``fuel/status`` body into ``[(engine_id, {name: value})]``.

    Two shapes are in the wild on the same endpoint, both captured by reporters
    on #1313:

    * the LIST form — ``{"data": [{"id": "primaryEngine", "properties":
      [{"name": "currentFuelLevel_pct", "value": "76"}, ...]}, ...]}``
    * the DICT form — ``{"primaryEngine": {"currentFuelLevel_pct": "76", ...},
      "secondaryEngine": {...}}``

    Both carry the numbers as STRINGS, unlike every other surface the
    integration parses, so the caller coerces. Anything else yields an empty
    list and the caller leaves the vehicle untouched.
    """
    out: list[tuple[str, dict[str, str]]] = []

    def _props(node: Any) -> dict[str, str]:
        props = node.get("properties") if isinstance(node, dict) else None
        if isinstance(props, list):
            return {
                str(p.get("name")): str(p.get("value"))
                for p in props
                if isinstance(p, dict) and p.get("name") is not None
                and p.get("value") is not None
            }
        if isinstance(node, dict):
            return {
                k: str(v) for k, v in node.items()
                if isinstance(k, str) and isinstance(v, (str, int, float))
            }
        return {}

    if not isinstance(payload, dict):
        return out
    data = payload.get("data", payload)
    if isinstance(data, list):
        for node in data:
            if isinstance(node, dict) and node.get("id"):
                props = _props(node)
                # the capture time sits on the NODE, beside "properties" — not
                # inside it. The live channel owns the freshness anchor, so losing
                # it here would make the stale-data repair misfire (#1419).
                ts = node.get("carCapturedTimestamp")
                if isinstance(ts, str) and ts:
                    props.setdefault("carCapturedTimestamp", ts)
                out.append((str(node["id"]), props))
        return out
    if isinstance(data, dict):
        for key in ("primaryEngine", "secondaryEngine"):
            if isinstance(data.get(key), dict):
                out.append((key, _props(data[key])))
    return out


def map_fuel_to_vehicle_data(payload: Any, d: VehicleData) -> VehicleData:
    """Map a ``fuel/status`` response onto ``VehicleData``.

    #1313 — the point of this read: on MBB plug-in hybrids the portal feed ships
    no drive-battery state of charge and ``charging/status`` is refused with
    ``4004 missingUserConsent``, so those cars have had no SoC at all. This body
    carries both drives, including ``currentSOC_pct``.

    Engines are matched on their ``engineType``, NOT on primary/secondary.
    Which drive is "primary" is a property of the car — on @realynot's Tiguan
    the petrol engine is primary and the electric one secondary — so keying on
    the position would mean guessing, while ``engineType`` states it outright.
    An engine whose type we do not recognise is skipped rather than assigned to
    whichever field happens to be free.

    Every assignment is fill-if-empty: a live brand-native or BFF read always
    wins, this is the fallback for cars that have nothing else.
    """
    blocks = _fuel_engine_blocks(payload)
    if not blocks:
        return d
    _COMBUSTION = {"gasoline", "petrol", "diesel", "cng", "lpg"}
    for _engine_id, props in blocks:
        etype = (props.get("engineType") or "").strip().lower()
        rng = _to_int_str(props.get("remainingRange_km"))
        ts = props.get("carCapturedTimestamp")
        if etype == "electric":
            soc = _to_int_str(props.get("currentSOC_pct"))
            if soc is not None and 0 <= soc <= 100 and d.battery_soc is None:
                d.battery_soc = soc
                _stamp_captured(d, ts, "battery_soc")
            if rng is not None and d.electric_range_km is None:
                d.electric_range_km = rng
                _stamp_captured(d, ts, "electric_range_km")
        elif etype in _COMBUSTION:
            lvl = _to_int_str(props.get("currentFuelLevel_pct"))
            if lvl is not None and 0 <= lvl <= 100 and d.fuel_level is None:
                d.fuel_level = lvl
                _stamp_captured(d, ts, "fuel_level")
            if rng is not None and d.combustion_range_km is None:
                d.combustion_range_km = rng
                _stamp_captured(d, ts, "combustion_range_km")
            oil = _to_float_str(props.get("currentOilLevel_pct"))
            if oil is not None and 0 <= oil <= 100 and d.oil_level_pct is None:
                d.oil_level_pct = int(round(oil))
    for _engine_id, props in blocks:
        _bump_last_seen(d, props.get("carCapturedTimestamp"))
    return d


def map_maintenance_to_vehicle_data(payload: Any, d: VehicleData) -> VehicleData:
    """Map a ``maintenance/status`` response onto ``VehicleData``.

    The authproxy passes the maintenance surface through verbatim, so the
    body is the WeConnect ``{"data": {"maintenanceStatus": {"value": {...}}}}``
    shape. We accept either the wrapped ``value`` node or a flat ``data``
    object so a backend reshuffle of the envelope still maps. Field names
    follow the CARIAD maintenance vocabulary the rest of the integration
    already parses. Negative "overdue" day counts are kept as-is — the
    sensor layer renders them.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return d
    status = data.get("maintenanceStatus")
    if isinstance(status, dict):
        node = status.get("value")
        if not isinstance(node, dict):
            node = status
    else:
        node = data
    ts = node.get("carCapturedTimestamp") or data.get("carCapturedTimestamp")

    odo = _to_int(node.get("mileage_km"))
    if odo is not None:
        d.odometer_km = drop_odometer_sentinel(odo)
        if d.odometer_km is not None:
            _stamp_captured(d, ts, "odometer_km")

    # #2628 — stamp every maintenance field with the block's carCapturedTimestamp
    # (as odometer_km above already is), so the channel merge can tell a fresh
    # vw.de reading from a stale EU-DA batch value and stop the batch from
    # outranking a newer vw.de service reset.
    insp_km = _to_int(node.get("inspectionDue_km"))
    if insp_km is not None:
        d.service_km = insp_km
        _stamp_captured(d, ts, "service_km")
    insp_days = _to_int(node.get("inspectionDue_days"))
    if insp_days is not None:
        d.service_due_in_days = insp_days
        _stamp_captured(d, ts, "service_due_in_days")
        # Feed and stamp the "due on" date sensor too, as the portal mapper does,
        # so a vw.de supersede carries the date with the day counter. Additive:
        # fill only when empty, never clobber a value another path set.
        if d.service_due_at is None:
            d.service_due_at = insp_days
            _stamp_captured(d, ts, "service_due_at")

    oil_km = _to_int(node.get("oilServiceDue_km"))
    if oil_km is not None:
        d.oil_service_km = oil_km
        _stamp_captured(d, ts, "oil_service_km")
    oil_days = _to_int(node.get("oilServiceDue_days"))
    if oil_days is not None:
        d.oil_service_due_in_days = oil_days
        _stamp_captured(d, ts, "oil_service_due_in_days")
        if d.oil_service_at is None:
            d.oil_service_at = oil_days
            _stamp_captured(d, ts, "oil_service_at")

    # b1 — capture the freshness anchor the real authproxy maintenance body
    # carries (verified live on a Golf GTE: data.carCapturedTimestamp). Feeds
    # the per-poll channel-merge freshness + a future data-age sensor.
    if isinstance(ts, str) and ts:
        d.maintenance_report_captured_at = ts

    # v4.7.10 (#1419) — same freshness anchor as the charging mapper. Keep the
    # dedicated maintenance_report_captured_at untouched; last_seen_at is the
    # cross-payload newest the stale_data Repair reads.
    _bump_last_seen(d, ts)

    return d


# ── tripdata ────────────────────────────────────────────────────────────────
# #1313 — which family each surface feeds. The split follows the convention the
# portal mapper already uses, so a car on both channels writes the same datum to
# the same place: short term is "the last trip", long term is the cumulative
# one, and cyclic is the refuel-cycle memory (surfaced as "Distance since
# refuelling" in 4.10.0).
#
# Keys per family: (distance, duration, speed, start-odometer, fuel, electric,
# gas, aux). ``None`` means this family has no field for that reading.
_TRIP_FAMILIES: dict[str, tuple[str | None, ...]] = {
    "shortterm": (
        "last_trip_distance_km", "last_trip_duration_min",
        "last_trip_avg_speed_kmh", "last_trip_start_odometer_km",
        "last_trip_avg_fuel_consumption_l_100km",
        "last_trip_avg_electric_consumption_kwh_100km",
        "last_trip_avg_gas_consumption_kg_100km",
        "last_trip_avg_aux_consumption_kwh_100km",
    ),
    "longterm": (
        "lifetime_trip_distance_km", "lifetime_travel_time_min",
        "lifetime_avg_speed_kmh", "lifetime_trip_start_odometer_km",
        "lifetime_avg_fuel_consumption_l_100km",
        "lifetime_avg_electric_consumption_kwh_100km",
        "lifetime_avg_gas_consumption_kg_100km",
        "lifetime_avg_aux_consumption_kwh_100km",
    ),
    # The refuel cycle has only a distance in the model; its averages describe
    # the whole tank rather than a trip and have no established home yet.
    "cyclic": ("cyclic_trip_distance_km", None, None, None,
               None, None, None, None),
}

# Each reading declares its own unit, so a backend that switches to mpg or
# miles cannot land a wrong number in a field named for the metric one.
_TRIP_UNITS: dict[str, str] = {
    "averageFuelConsumption": "l_per_100km",
    "averageElectricConsumption": "kWh_per_100km",
    "averageGasConsumption": "kg_per_100km",
    "averageAuxConsumption": "kWh_per_100km",
}


def _trip_node(payload: Any) -> dict[str, Any] | None:
    """The one trip object to map, out of either shape (#1313).

    The endpoint answers ``{"data": {...}}`` for ``/last`` and
    ``{"data": [...]}`` for a window. @realynot's capture of the window form is
    explicit that it is **unsorted** — "timestamps arrive out of order" — so the
    newest is selected by ``tripEndTimestamp`` rather than by position. Taking
    element zero would surface an arbitrary trip out of his 17.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, dict):
        return data
    if isinstance(data, list):
        trips = [t for t in data if isinstance(t, dict)]
        if not trips:
            return None
        # Sort by the timestamp as a string: these are ISO-8601 UTC with a
        # fixed shape, so lexical order is chronological. A trip without one
        # sorts oldest rather than winning by accident.
        return max(trips, key=lambda t: str(t.get("tripEndTimestamp") or ""))
    return None


def map_tripdata_to_vehicle_data(
    payload: Any, d: VehicleData, *, trip_type: str | None = None
) -> VehicleData:
    """Map a ``tripdata/{cyclic,shortterm,longterm}`` response onto ``VehicleData``.

    Owed to @realynot since 2026-09-17 (#1313), who captured all three surfaces
    from one session on a 2023 Tiguan eHybrid and flagged the edge cases himself.

    This is its own dialect, different from both the portal and the CARIAD BFF
    ``tripstatistics`` the integration already parses: keys are ``mileage_km`` /
    ``travelTime`` / ``averageSpeed_kmph``, consumption is a real float (``2.6``)
    rather than an integer to divide by ten, and every value has an imperial
    twin that is null on a metric car.

    ``travelTime`` is MINUTES. Not taken from the field name — checked against
    his own numbers, since distance ÷ time has to reproduce the reported average
    speed: 1454/2088 → 41.8 against 42 reported, 939/1406 → 40.1 against 40,
    28/48 → 35.0 against 36. Three for three.

    Two of his edge cases shape the code rather than just the tests:

    * **negative electric consumption is real.** A downhill leg ships
      ``-2.2``, which the website itself displays — net recuperation. So no
      non-negative guard here, unlike the portal's trip family where the same
      sign means a sentinel.
    * **nullable fuel fields on a hybrid** (a pure-electric leg): one reading
      being absent must not stop the rest of the trip mapping.

    Every value is fill-if-empty, because the portal and this channel can both
    be active on one car and whichever resolved first is as good.
    """
    node = _trip_node(payload)
    if not node:
        return d

    kind = str(node.get("tripType") or trip_type or "").strip().lower()
    # The body is the authority: it is what the car said, whereas the caller's
    # hint is only which URL was fetched.
    family = _TRIP_FAMILIES.get(kind)
    if family is None:
        return d
    (f_dist, f_time, f_speed, f_start,
     f_fuel, f_elec, f_gas, f_aux) = family

    def _fill(attr: str | None, value: Any) -> None:
        if attr is None or value is None:
            return
        if getattr(d, attr, None) is None:
            setattr(d, attr, value)

    def _consumption(key: str) -> float | None:
        """A consumption reading, only if it declares the unit we expect."""
        unit = node.get(f"{key}Unit")
        if unit is not None and str(unit) != _TRIP_UNITS[key]:
            return None
        # Sign preserved on purpose — see the docstring.
        return _to_float(node.get(key))

    # Distances and speed: the metric keys only. A miles car populates the
    # ``_mi`` / ``_mph`` twins instead, and writing those into a field named for
    # kilometres would be a silent wrong number rather than a missing one.
    _fill(f_dist, _to_float(node.get("mileage_km")))
    _fill(f_start, _to_int(node.get("startMileage_km")))
    _fill(f_speed, _to_float(node.get("averageSpeed_kmph")))
    _fill(f_time, _to_int(node.get("travelTime")))

    _fill(f_fuel, _consumption("averageFuelConsumption"))
    _fill(f_elec, _consumption("averageElectricConsumption"))
    _fill(f_gas, _consumption("averageGasConsumption"))
    _fill(f_aux, _consumption("averageAuxConsumption"))

    # Every surface carries the car's real total, screened by the shared
    # odometer sentinel guard like every other odometer source.
    odo = _to_int(node.get("overallMileage_km"))
    if odo is not None and d.odometer_km is None:
        d.odometer_km = drop_odometer_sentinel(odo)

    # Only the last trip has a meaningful "when did it end"; on the cumulative
    # and refuel-cycle surfaces the same timestamp is just "now".
    if kind == "shortterm":
        ts = node.get("tripEndTimestamp")
        if ts and d.last_trip_timestamp is None:
            d.last_trip_timestamp = str(ts)
        _bump_last_seen(d, ts)
    return d


class WebsiteAuthProxyConnector:
    """OPT-IN, read-only volkswagen.de website-authproxy client.

    Lifecycle:
      ``begin_login()`` once → ``"ok"`` (logged in) or ``"otp_required"``
      (email-OTP challenge pending — call ``submit_otp(code)``). Thereafter
      ``list_vehicle_vins()`` + ``get_vehicle_data(vin)`` per poll, and
      ``refresh()`` to silently re-establish the session via the persisted
      SSO cookie on a 401.

    This connector NEVER sends a command — it is a read channel only.
    """

    #: Marks this channel as command-free for any caller that introspects it.
    read_only: bool = True

    def __init__(
        self,
        session: ClientSession,
        email: str,
        password: str,
    ) -> None:
        # This connector is volkswagen.de, by construction and in every path
        # below. It took a ``brand`` argument until #1805: the runtime passed
        # the entry's real brand into it and the value was stored and never
        # read again, so an Audi entry got the Volkswagen site while the
        # signature said otherwise. @bzykcar's question was exactly "is there
        # an Audi sign-in path left", and a parameter that looks like the
        # answer is worse than no parameter: anyone wiring Audi through here
        # would have seen a working login and concluded the lever existed.
        # Supporting another brand means a real implementation, and that will
        # need more than an argument -- so it comes back WITH one.
        # Provenance canary — referenced so a port of this module carries the
        # marker. Semantically inert (see _canaries.py). Literal embedded for
        # the canary-watch grep: website_authproxy_provenance_b6tkd2x9_2026
        self._canary = CANARY_WEBSITE_AUTHPROXY
        # v4.10.0 (#1679, thanks @eurojojo / @fschulte2812 / @Joassens) —
        # www.volkswagen.de/app/authproxy/* answers only over HTTP/2 as of
        # 2026-10-03; over HTTP/1.1 EVERY authproxy path returns 502, which is
        # what killed this whole channel. aiohttp speaks HTTP/1.1 only, so the
        # session is wrapped in an h2 transport that keeps using this session's
        # cookie jar — the jar is what gets persisted, so export_cookies /
        # import_cookies and all seven call sites below stay untouched.
        # Typed loosely on purpose: the adapter deliberately implements only
        # the slice of ClientSession this connector uses (see _http2.py).
        #
        # #1805 — there was a second copy of the raw session on ``self`` here
        # (``self._aiohttp_session = session``), assigned once and read nowhere
        # in the repository. It was not holding the session alive either:
        # H2Session keeps its own reference, and a non-aiohttp double is kept
        # as ``self._session`` directly, so the object has a strong referent on
        # both branches below. Removed with the dead ``brand`` argument, and by
        # the same test — a value stored and never read is indistinguishable
        # from one that matters, which is how the brand argument stayed in long
        # enough to look like Audi support.
        #
        # Only a REAL aiohttp session is wrapped. The suite injects session
        # doubles (SimpleNamespace / AsyncMock) to drive the connector's own
        # logic; wrapping those would test the adapter's plumbing instead, and
        # the adapter has its own tests. The surface the connector relies on is
        # pinned separately by a contract test, so the two cannot drift.
        self._session: Any = (
            H2Session(session) if isinstance(session, ClientSession) else session
        )
        self._email = email
        self._password = password
        self.logged_in = False
        # Stashed between begin_login() and submit_otp(): the email-challenge
        # URL plus the Auth0 state needed to POST the OTP code.
        self._otp_url: str | None = None
        self._otp_state: str | None = None
        # The email-challenge page HTML — parsed in submit_otp for its hidden
        # form fields (_csrf / relayState / hmac), same as the password step.
        self._otp_html: str | None = None
        # v2.15.13 — monotonic clock of the last PROACTIVE session roll (see
        # maybe_roll). -inf = never → the first poll ALWAYS rolls, regardless of
        # the process's absolute time.monotonic() value. (0.0 was wrong: on a
        # freshly-booted host time.monotonic() can be < the debounce interval,
        # so 0.0 would wrongly debounce the very first roll — CI caught this on a
        # fresh runner where the tests passed on a long-uptime dev box.)
        self._last_roll: float = float("-inf")
        # v4.7.10 (#465, toglo) — sticky "the silent resume already proved this
        # SSO dead" flag. Set when a PROACTIVE roll (maybe_roll) hits a dead SSO,
        # reset only when a fresh proactive roll actually runs or a login/resume
        # succeeds. It stops the per-VIN REACTIVE refresh() from firing a SECOND
        # identical prompt=none GET at identity.vwgroup.io in the same cycle after
        # the proactive one already failed — one silent-resume attempt per cycle,
        # not one per VIN plus the roll. The "SSO dead -> re-login" verdict is
        # still raised (cheaply, without the extra GET), so the Repair flow is
        # unchanged.
        self._resume_dead_this_cycle: bool = False
        # v4.7.11 (#465/#632/#966) — OPT-IN: when the silent SSO resume dies, replay
        # the stored password ONCE (begin_login) instead of surfacing a re-add.
        # Default OFF; armed from CONF_VWDE_CRED_RELOGIN via the coordinator
        # (mirrors the test-cohort flag, live-reapplied by the options listener).
        # ``_last_cred_relogin`` is the monotonic stamp of the last credential
        # login attempt so a dead SSO can trigger at most one login (and at most
        # one VW email-OTP) per _CRED_RELOGIN_COOLDOWN_S. -inf = never tried.
        self.allow_cred_relogin: bool = False
        self._last_cred_relogin: float = float("-inf")
        # Per-VIN platform backend ("MBB"/"MEB"/…) learned from the relations
        # parse, so the live-status reads pick the right ``gdc`` — an MBB car
        # uses a different global-data-centre than a WeConnect car, and the
        # wrong gdc makes every read 412. Empty string = "known, no backend
        # field" (→ WeConnect default) so it isn't re-probed every read.
        self._vin_backend: dict[str, str] = {}
        # v3.0.0 — raw vw.de responses for the diagnostics export, so a vw.de
        # reporter's one-click "Download diagnostics" grounds the location / auth
        # issues (#923 / #966). Keyed by endpoint (VIN stripped from the key);
        # the bodies are redacted at export time. Bounded — one per endpoint.
        self.last_raw_responses: dict[str, Any] = {}
        # #923 — EXPERIMENTAL parkingposition probe, gated on the opt-in test
        # cohort (set by the coordinator from entry.data at arm time). Self-
        # limiting: it stops after a few no-coordinate polls so we never hammer
        # VW's proxy with a doomed request forever. If coordinates DO come back,
        # ``_position_available`` latches True and the read continues every poll
        # (it's a real feature at that point).
        self.probe_position: bool = False
        self._position_probe_tries: int = 0
        self._position_available: bool = False

        # SoH probe (4.3.2 batteryHealthState) — same opt-in test-cohort gate as
        # the GPS probe, own independent budget. ``_soh_subpath`` pins the first
        # candidate that returns a real %, so later polls issue a single request.
        self.probe_soh: bool = False
        self._soh_probe_tries: int = 0
        self._soh_available: bool = False
        self._soh_subpath: str | None = None
        # #1357 item 3 — usable (net) pack capacity kWh captured from the SAME SoH
        # body (parser existed but was never called). DIAGNOSTICS-ONLY: recorded for
        # the cohort; battery_available_kwh / battery_cap_kwh stay unfed until a live
        # capture confirms the value across cars.
        self._soh_capacity_kwh: float | None = None

        # #1357 (Ra72xx) — EXPERIMENTAL measurements/range probe, same opt-in test-
        # cohort gate as the GPS / SoH probes. Discovers whether the vw.de proxy
        # serves ``selectivestatus?jobs=measurements`` — the electricRange leaf a
        # portal-only ID.3 needs (its charging/status body carries no measurements
        # block), plus AdBlue range for diesels. ``_measurements_subpath`` pins the
        # first candidate that yields any range leaf. DIAGNOSTICS-ONLY until a #1357
        # capture confirms the leaf + allowlist-pass — no entity is fed.
        self.probe_measurements: bool = False
        self._measurements_probe_tries: int = 0
        self._measurements_available: bool = False
        self._measurements_subpath: str | None = None
        # Dedicated VCF measurements read (range/fuelLevel/odometer). A 4004 /
        # 403 / 404 is backed off for the interval below instead of latched
        # forever, so a genuinely refused session is not polled every cycle.
        # (The original 4004 was a malformed ``id``: the gdc passed as ids; see
        # build_vcf_measurements_url.)
        self._measurements_refused_until: float = 0.0
        # Monotonic time of the last measurements GET (0.0 = never → the first
        # poll after a connect always fetches). See _measurements_due().
        self._measurements_last_attempt: float = 0.0

        # #923/#1157 — last outcome of each experimental probe, surfaced in
        # diagnostics so the test cohort can see WHY a probe yielded nothing (a
        # 403/404/412 refusal vs a never-fired probe vs an empty 200). Values are
        # bare status labels only ("404", "412", "200 no-value") — no PII. Without
        # this a fail-soft probe left zero trace and the whole cohort was blind.
        self.probe_outcomes: dict[str, str] = {}
        # #1659 — one WARNING per refused read, not one per poll.
        self._entitlement_logged: set[str] = set()
        # Pre-flight durable-MBB eligibility per VIN, classified from the guest-
        # readable relations read (carnetIndicator / platform / role — see
        # _authproxy.mbb_eligibility). Observability only: surfaced in diagnostics
        # so a #584-class triage can tell up front whether arming MBB is even worth
        # it for a car, complementing the post-hoc mbb_no_legacy operationList
        # verdict. Nothing in the poll/command path reads it.
        self.mbb_eligibility: dict[str, str] = {}

        # v4.7.11 (parity ADOPT, #1229) — per-VIN in-memory TTL caches for the
        # STATIC vw.de reads (master data + exterior render URL list), keyed by
        # VIN → (monotonic_stored_at, value). On a cache hit within the TTL the
        # network GET is skipped and the cached object is reused with the SAME
        # fill-only semantics; a miss fetches + stores; a FAILED fetch keeps the
        # prior entry (fail-soft) so a transient hiccup never drops a good name /
        # render list. Cleared implicitly on connector re-create (new login).
        self._master_cache: dict[str, tuple[float, AuthproxyVehicleInfo]] = {}
        self._images_cache: dict[str, tuple[float, list[AuthproxyImage]]] = {}

    _POSITION_PROBE_MAX_TRIES = 4
    _SOH_PROBE_MAX_TRIES = 4
    _MEASUREMENTS_PROBE_MAX_TRIES = 4
    # A refused VCF measurements read backs off instead of latching forever, so
    # a genuinely refused session is not polled every cycle. 30 min matches the
    # website session lifetime. (The original 4004 was a malformed ``id``, not a
    # refusal; the read now sends the measurement ids.)
    _MEASUREMENTS_REFUSED_BACKOFF_S = 30 * 60
    # At most one measurements GET per 20 minutes. With the default 10-minute
    # poll that is every second poll; the first poll after a connect/reload
    # always fetches. The read only adds a potentially fresher stamp — the
    # primary charging/status already carries SoC/range every poll — so running
    # it on every cycle is not worth the extra request.
    _MEASUREMENTS_MIN_INTERVAL_S = 20 * 60

    def _measurements_due(self) -> bool:
        """Whether this poll should issue the dedicated measurements GET.

        Time-based, not field-based: a car that never serves one of the three
        ids would otherwise bypass a "field missing" check on every poll. The
        first poll after a connect/reload fetches (``last_attempt == 0``); a
        refusal is handled separately by ``_measurements_refused_until``.
        """
        last = getattr(self, "_measurements_last_attempt", 0.0)
        if last == 0.0:
            return True
        return (
            time.monotonic() - last
            >= self._MEASUREMENTS_MIN_INTERVAL_S
        )

    def _should_probe_soh(self) -> bool:
        """Whether to attempt the experimental vw.de battery-SoH read this poll.

        Latches on once a candidate subpath returns a real % (it becomes a real
        read), else runs while the user is opted into the test cohort and still
        within the self-limiting budget — so an opted-out user never issues the
        request, and an opted-in car whose proxy keeps refusing stops after
        ``_SOH_PROBE_MAX_TRIES`` polls.
        """
        if self._soh_available:
            return True
        return self.probe_soh and self._soh_probe_tries < self._SOH_PROBE_MAX_TRIES

    def _should_probe_position(self) -> bool:
        """Whether to attempt the experimental parkingposition read this poll.

        True once coordinates have been seen at least once (it latches on as a
        real feature), or while the user is opted into the test cohort and still
        within the self-limiting probe budget. False otherwise — so an opted-out
        user never issues the request, and an opted-in car whose proxy keeps
        refusing stops after ``_POSITION_PROBE_MAX_TRIES`` polls.
        """
        if self._position_available:
            return True
        return (
            self.probe_position
            and self._position_probe_tries < self._POSITION_PROBE_MAX_TRIES
        )

    def _should_probe_measurements(self) -> bool:
        """Whether to attempt the experimental vw.de measurements/range read this poll.

        Latches on once a candidate returns any range leaf (it becomes a real read),
        else runs while the user is opted into the test cohort and still within the
        self-limiting budget — mirroring the GPS / SoH probe gates, own budget. So an
        opted-out user never issues the request, and an opted-in car whose proxy keeps
        refusing stops after ``_MEASUREMENTS_PROBE_MAX_TRIES`` polls.
        """
        if self._measurements_available:
            return True
        return (
            self.probe_measurements
            and self._measurements_probe_tries < self._MEASUREMENTS_PROBE_MAX_TRIES
        )

    def _capture_raw(self, url: str, body: Any) -> None:
        """Stash a raw vw.de response for diagnostics, keyed by endpoint with the
        VIN stripped from the KEY (the body is redacted separately at export)."""
        try:
            import re  # noqa: PLC0415
            from urllib.parse import urlsplit  # noqa: PLC0415

            path = urlsplit(url).path
            key = re.sub(r"[A-HJ-NPR-Z0-9]{17}", "{vin}", path)
            key = key.split("/vehicles/")[-1]
            if "{vin}/" in key:
                key = key.split("{vin}/", 1)[-1]
            self.last_raw_responses["vwde:" + key.strip("/")] = body
        except Exception:  # noqa: BLE001 — capture must never break a read
            pass

    # ── login ──────────────────────────────────────────────────────────────

    def _csrf(self) -> str:
        """Current ``csrf_token`` cookie value, for the double-submit header.

        The authproxy enforces a double-submit CSRF check: the value of the
        ``csrf_token`` cookie must be echoed back in the ``x-csrf-token`` header
        on every read (and it rotates on each silent refresh). Returns "" if
        absent (never raises)."""
        from yarl import URL  # noqa: PLC0415
        try:
            jar = self._session.cookie_jar
            for host in _COOKIE_HOSTS:
                ck = jar.filter_cookies(URL(host)).get("csrf_token")
                if ck and ck.value:
                    return str(ck.value)
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": _USER_AGENT,
            "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
            # Per-request trace id. The myVolkswagen web app sends one on every
            # authproxy read, and some live-status endpoints (warninglights/last)
            # 400 without it. Harmless on the endpoints that ignore it, so it goes
            # on unconditionally. (Header recipe cross-checked against
            # rafaelhutter/ha-volkswagen-connect (MIT) website_portal.py:283.)
            "traceId": uuid.uuid4().hex,
        }
        # Double-submit CSRF: echo the csrf_token cookie into the header on every
        # request, or the authproxy rejects reads (the reads silently returned
        # {} / 412 without it).
        csrf = self._csrf()
        if csrf:
            headers["x-csrf-token"] = csrf
        if extra:
            headers.update(extra)
        return headers

    async def begin_login(self) -> str:
        """Drive authproxy → Auth0 email + password. Returns the next step.

        Returns ``"ok"`` when the session landed back on volkswagen.de
        (cookies set, logged in), or ``"otp_required"`` when the IDP wants an
        email-OTP code (the challenge URL + state are stashed for
        ``submit_otp``). Raises ``AuthenticationError`` on bad credentials or
        an unexpected flow.
        """
        self.logged_in = False
        self._otp_url = None
        self._otp_state = None

        # 1. Hit the authproxy login trigger; follow into Auth0 universal login.
        #    A hydrated (cookie-resumed) session changes the shape: it can land
        #    straight back on volkswagen.de already-logged-in, OR — if the
        #    persisted cookies are only partially valid — bounce the authproxy
        #    against the IDP (prompt=none) in a redirect loop. Cap the hops so a
        #    loop raises a clean, handled error instead of an unguarded crash,
        #    and treat an already-authenticated landing as success (no OTP).
        try:
            async with self._session.get(
                f"{_SITE_BASE}{_LOGIN_PATH}",
                params=_LOGIN_PARAMS,
                headers=self._headers(),
                allow_redirects=True,
                max_redirects=_MAX_SSO_REDIRECTS,
                timeout=ClientTimeout(total=_TIMEOUT_S),
            ) as resp:
                login_url = str(resp.url)
                login_html = await resp.text(errors="replace")
                login_status = resp.status
                _LOGGER.debug(
                    "Website authproxy begin_login GET → status %s, chain: %s",
                    login_status,
                    self._redirect_hosts(getattr(resp, "history", ()), login_url),
                )
        except TooManyRedirects as exc:
            # A resumed session looping between the authproxy and the IDP means
            # the persisted cookies are stale. Surface a normal auth failure so
            # the coordinator re-authenticates rather than crashing the poll.
            _LOGGER.debug(
                "Website authproxy begin_login GET redirect LOOP — chain: %s",
                self._redirect_hosts(getattr(exc, "history", ())),
            )
            raise AuthenticationError(
                "Website authproxy: redirect loop resuming the session "
                "(persisted cookies stale) — re-authentication needed"
            ) from exc

        if login_status >= 400:
            raise AuthenticationError(
                f"Website authproxy: login page HTTP {login_status}"
            )

        # Already authenticated? A valid resumed session lands back on
        # volkswagen.de WITHOUT passing through the identity login page — that
        # means the persisted cookies are still good, so we're in (no OTP).
        host = urlparse(login_url).hostname or ""
        if host.endswith("volkswagen.de") and "/u/login" not in login_url:
            self._finalise_login(login_url)
            return "ok"

        # #2138 (@erikbp) — a resume from saved cookies can land straight on the
        # identity provider's e-mail code page (``/u/mfa-email-challenge``): the
        # session is known, but the account wants a fresh code. That is the same
        # challenge the credential POST below can reach, not a dead login, so it
        # is stashed for ``submit_otp`` instead of failing with "did not reach
        # the VW identity login". Checked by URL and before the terms check,
        # which reads the page body and could match a footer link.
        if "/u/email-challenge" in login_url or "/u/mfa" in login_url:
            self._otp_url = login_url
            self._otp_html = login_html
            self._otp_state = (
                parse_qs(urlparse(login_url).query).get("state", [""])[0] or None
            )
            _LOGGER.debug("Website authproxy: email-OTP challenge on resume")
            return "otp_required"

        # #632 parity — a mandatory terms-and-conditions wall in the resume path
        # is NOT a dead session: the account has to accept an updated VW T&C once,
        # in a browser. Surface that actionable message instead of a generic
        # "session expired", which would otherwise loop the user forever.
        if any(m in (login_url + " " + login_html).lower() for m in _TC_MARKERS):
            raise AuthenticationError(
                "Website authproxy: Volkswagen is showing a terms-and-conditions "
                "wall that must be accepted before data flows again. Open "
                "volkswagen.de in a browser, sign in, accept the updated terms, "
                "then re-add the Volkswagen.de read channel from the integration "
                "options."
            )

        if "/u/login" not in login_url and "signin-service" not in login_url:
            raise AuthenticationError(
                "Website authproxy: did not reach the VW identity login "
                f"(landed at {_safe_url(login_url)})"
            )

        auth0_state = self._auth0_state(login_url, login_html)

        # 2. POST credentials to the Auth0 universal-login endpoint. The state
        #    travels in BOTH the URL query and the form body (the same pattern
        #    idk.py uses against this exact /u/login page).
        fields, action = _login_fields(login_html)
        fields["username"] = self._email
        fields["email"] = self._email
        fields["password"] = self._password
        if auth0_state:
            fields["state"] = auth0_state
        fields.setdefault("action", "default")
        post_url = _resolve_action(login_url, action)

        try:
            async with self._session.post(
                post_url,
                data=fields,
                headers=self._headers({"Referer": login_url}),
                allow_redirects=True,
                max_redirects=_MAX_SSO_REDIRECTS,
                timeout=ClientTimeout(total=_TIMEOUT_S),
            ) as resp:
                landed = str(resp.url)
                landed_html = await resp.text(errors="replace")
                landed_status = resp.status
                _LOGGER.debug(
                    "Website authproxy credential POST → status %s, chain: %s",
                    landed_status,
                    self._redirect_hosts(getattr(resp, "history", ()), landed),
                )
        except TooManyRedirects as exc:
            # The credential POST bouncing the authproxy against the IDP means
            # the flow can't settle — surface a clean auth failure rather than
            # an unguarded crash (mirrors the begin_login GET guard above).
            _LOGGER.debug(
                "Website authproxy credential POST redirect LOOP — chain: %s",
                self._redirect_hosts(getattr(exc, "history", ())),
            )
            raise AuthenticationError(
                "Website authproxy: redirect loop posting credentials "
                "— login could not complete"
            ) from exc

        if landed_status == 401:
            # The ONLY place this login may claim the credentials are wrong: the
            # IDP answered 401 to the credential POST itself. Every other failure
            # below stays a plain AuthenticationError so the config flow can tell
            # the user what actually happened instead of blaming their password
            # (#1679, #1313 — see InvalidCredentialsError).
            raise InvalidCredentialsError(
                "Website authproxy: invalid email or password"
            )
        if landed_status >= 400 and "email-challenge" not in landed:
            err = _login_error(landed_html)
            raise AuthenticationError(
                err or f"Website authproxy: login rejected (HTTP {landed_status})"
            )

        # 3. Email-OTP challenge? Stash the challenge URL + state and bail out
        #    so the UI can collect the code.
        # #1827 — the interactive path lands on the same hook. Decline it here
        # too, before the OTP test and before _finalise_login's host check,
        # which would otherwise read the interstitial as "login did not
        # complete".
        _declined = await self._decline_action_hook(landed, landed_html)
        if _declined is not None:
            landed, landed_status = _declined
            landed_html = ""

        if "/u/email-challenge" in landed or "/u/mfa" in landed:
            self._otp_url = landed
            self._otp_html = landed_html
            self._otp_state = (
                parse_qs(urlparse(landed).query).get("state", [auth0_state or ""])[0]
                or auth0_state
            )
            _LOGGER.debug("Website authproxy: email-OTP challenge pending")
            return "otp_required"

        self._finalise_login(landed)
        return "ok"

    async def submit_otp(self, code: str) -> bool:
        """POST the email-OTP code and finish the login. Returns success.

        Must be called after ``begin_login()`` returned ``"otp_required"``.
        Follows the post-challenge redirect chain back to volkswagen.de.
        """
        if not self._otp_url:
            raise AuthenticationError(
                "Website authproxy: no pending OTP challenge — call "
                "begin_login() first"
            )
        # The Auth0 email-challenge form carries hidden fields (_csrf /
        # relayState / hmac) AND a code input whose name is NOT always "code" —
        # it can be otp / mfa-code / token / passcode. Our form parser surfaces
        # value-less inputs, so the real field is present in ``fields``; set the
        # code into whichever the form actually carries. A hardcoded "code" left
        # the real field empty, so the IDP treated it as "no code entered",
        # re-issued a FRESH challenge (= a new email) and we bounced on
        # "email-challenge" forever — the "credential issue + new code every
        # attempt" loop. Also opt into any "remember" field so the SSO cookie
        # lives longer (helps the silent resume). Fall back to "code" only if the
        # form exposes no recognisable code field. (Mirrors the working
        # rafaelhutter authproxy flow.)
        fields, action = _login_fields(self._otp_html or "")
        code_clean = str(code).strip()
        matched = False
        matched_keys: list[str] = []
        for key in list(fields):
            kl = key.lower()
            if kl in (
                "code", "otp", "mfa-code", "mfa_code",
                "email-code", "passcode", "token",
            ):
                fields[key] = code_clean
                matched = True
                matched_keys.append(key)
            elif "remember" in kl:
                fields[key] = "true"
        if not matched:
            fields["code"] = code_clean
        if self._otp_state:
            fields.setdefault("state", self._otp_state)

        # #1827 — this method had NO logging at all, while begin_login above has
        # five lines. Two reporters hit the email-OTP step within the same hours
        # and one attached a full debug log: it ends at "email-OTP challenge
        # pending" and says nothing about the step that failed, so the log could
        # not distinguish the two causes. That is the #1712 lesson repeating —
        # the line that identifies the failure has to exist before the report.
        #
        # The FIELD NAMES are the load-bearing fact. The whole reason the
        # matching loop above exists (v2.14.10, and its test
        # tests/test_v21410_otp_field_name.py) is that the IDP's code input is
        # not always called "code": when none of the recognised names is present
        # the fallback writes "code", the IDP reads that as "no code entered",
        # re-issues a FRESH challenge — a new email — and the flow bounces on
        # the challenge page for ever. Both reporters describe exactly that
        # shape. If the IDP has renamed the field again, this line says so in
        # one glance instead of costing a round of "please enable debug first".
        #
        # Names only, never values: ``fields`` holds the code, the _csrf and the
        # hmac. Iterating the dict yields keys, and the code is not logged
        # anywhere here or below.
        _LOGGER.debug(
            "Website authproxy submit_otp: %s; form fields: %s",
            f"code set on {', '.join(matched_keys)}" if matched
            else "NO recognised code field in the form — fell back to 'code', "
                 "which the IDP may read as no code entered",
            ", ".join(sorted(fields)),
        )

        post_url = _resolve_action(self._otp_url, action)
        async with self._session.post(
            post_url,
            data=fields,
            headers=self._headers({"Referer": self._otp_url}),
            allow_redirects=True,
            # The vw-de-vwd login continues past ten redirects (oath/sso sets
            # vcap_journey, then the vwd callback and the site). The OTP POST
            # used the transport default of 10 and reported a loop; match the
            # credential POST's longer SSO budget.
            max_redirects=_MAX_SSO_REDIRECTS,
            timeout=ClientTimeout(total=_TIMEOUT_S),
        ) as resp:
            landed = str(resp.url)
            landed_html = await resp.text(errors="replace")
            landed_status = resp.status
            landed_chain = self._redirect_hosts(
                getattr(resp, "history", ()), landed,
            )

        # Same shape as the two begin_login lines, so a reporter's log reads as
        # one flow. ``_redirect_hosts`` emits hostnames only — it drops paths and
        # query strings on purpose, because the OAuth state and any tokens live
        # in the query.
        _LOGGER.debug(
            "Website authproxy submit_otp POST → status %s, chain: %s",
            landed_status, landed_chain,
        )

        # #1827 — the consent hook can also appear AFTER the e-mail code, and on
        # an account that uses one it appears ONLY there: begin_login returns
        # "otp_required" at the challenge page and never reaches its own
        # decline, so the fix that method got has never run for these users.
        #
        # Left alone, the interstitial comes back 200 and without
        # "email-challenge" in the URL, so the rejection check below waves it
        # through and _finalise_login judges the host instead. Measured, that
        # raises "login did not complete (ended at consent.vwgroup.io/hooks/...)"
        # — the very message #1827 was reported with, only from this method
        # rather than from refresh(). The user has a correct code in hand and is
        # told the login failed; asking for another code cannot help, because
        # the next one lands on the same page. Two reporters escaped only by
        # signing in at volkswagen.de in a browser and clicking "Not now" by
        # hand, one of them "by chance".
        #
        # Placed before the rejection check, as in begin_login: the decline only
        # ever removes a blocker (it returns None on any other host and on a
        # page with no skip link), so a genuinely rejected code still raises
        # below untouched.
        _declined = await self._decline_action_hook(landed, landed_html)
        if _declined is not None:
            landed, landed_status = _declined
            landed_html = ""

        if landed_status >= 400 or "email-challenge" in landed:
            err = _login_error(landed_html)
            # Which of the two conditions fired, and whether the page carried an
            # error at all. The page's own text is NOT logged: it is the IDP's
            # message, it can name the account, and it already travels to the
            # user in the exception below — logging it here would add a second
            # place for it to escape and no new information.
            _LOGGER.debug(
                "Website authproxy submit_otp rejected: %s at %s; "
                "page error text: %s",
                f"HTTP {landed_status}" if landed_status >= 400
                else "landed back on the email-challenge page",
                _safe_url(landed),
                "present" if err else "none",
            )
            # #1843 (@kalwados) — these are TWO different outcomes and they used
            # to raise the same class, which the options flow then reported as
            # "your username or password are wrong". He had just received the
            # e-mail code and typed it correctly; his credentials had been
            # accepted two steps earlier, which is WHY there was a code at all.
            #
            # An HTTP error is the site failing, not the code being wrong, and
            # AuthProxyUnavailableError already means exactly that ("server-side
            # failure, not your session"). Landing back on the challenge page is
            # the only outcome that is plausibly about the code itself — and even
            # then it is the CODE, never the password.
            if landed_status >= 400:
                # #1969 (@Ra72xx) — ``err`` was parsed three lines up and then
                # dropped on this path, so the one thing that could say WHY the
                # site refused was read and discarded. He was left with a bare
                # 400 and a dialog telling him to wait for an outage that was
                # not one. Keep the reason in the message where a human reads
                # it, and on the exception where the config flow can pick a
                # better wording for a 4xx than "temporarily unavailable".
                raise AuthProxyUnavailableError(
                    "Website authproxy: the site answered "
                    f"{landed_status} while checking the e-mail code — this is "
                    "a server-side failure, not your code or your password"
                    + (f" (the site said: {err})" if err else ""),
                    status=landed_status,
                    reason=err or None,
                )
            raise AuthenticationError(
                err or "Website authproxy: OTP rejected — check the code"
            )
        self._otp_url = None
        self._otp_state = None
        self._otp_html = None
        self._finalise_login(landed)
        return self.logged_in

    async def relogin_if_allowed(self) -> bool:
        """v4.7.11 (#465/#632/#966) — OPT-IN stored-password re-login for a dead
        silent resume. Returns ``True`` iff a fresh credential login landed us
        back on volkswagen.de (cookies rotated → the caller's normal persist path
        saves them). Parity ADOPT from the other vw.de cookie-camp project.

        No-op (returns ``False``) unless the user opted in (``allow_cred_relogin``)
        AND a password is held AND the monotonic cooldown has elapsed — so a
        persistently dead SSO can trigger at most one credential login, and thus
        at most one VW email-OTP, per ``_CRED_RELOGIN_COOLDOWN_S``. The stamp is
        taken BEFORE the attempt, so even a failing login consumes the cooldown
        (no hammering). An email-OTP challenge is deliberately NOT auto-answered
        (there is no code to enter, and the OTP path only lives on the
        interactive login): we log ONE actionable INFO line and return ``False``
        WITHOUT calling ``submit_otp`` — this is what stops the "fresh e-mail
        every refresh" storm ``refresh`` was written to avoid. Bad credentials /
        an unexpected flow (``AuthenticationError``) also return ``False``.
        """
        if not self.allow_cred_relogin or not self._password:
            return False
        now = time.monotonic()
        if (now - self._last_cred_relogin) < _CRED_RELOGIN_COOLDOWN_S:
            return False
        # Stamp BEFORE the attempt: a login that raises or needs OTP must still
        # burn the cooldown so the next dead-SSO poll can't immediately retry.
        self._last_cred_relogin = now
        try:
            result = await self.begin_login()
        except AuthenticationError:
            # Bad password / unexpected flow — fall back to the graceful re-add.
            return False
        if result == "otp_required":
            # A fresh e-mail code is required; we cannot enter it here, so surface
            # a single actionable line (no secrets) and let the caller raise the
            # normal "re-add the channel" verdict. We do NOT call submit_otp.
            _LOGGER.info(
                "Website authproxy: automatic stored-password re-login reached a "
                "VW e-mail code challenge — re-add the Volkswagen.de read channel "
                "from the integration options to enter the code"
            )
            return False
        # "ok" → begin_login()'s _finalise_login already set logged_in and cleared
        # the per-cycle latch; the caller can treat the session as live.
        return True

    async def refresh(self) -> None:
        """Silently re-establish the session via the persisted SSO cookie.

        The IDP keeps an SSO session cookie on ``identity.vwgroup.io`` after a
        successful login, so re-running the authproxy login trigger usually
        completes without a fresh password POST (the universal-login page
        recognises the session and redirects straight through). If the IDP
        instead re-prompts for credentials we fall back to the full
        ``begin_login`` flow; a surfaced OTP requirement raises so the caller
        can route the user back through the OTP UI.
        """
        # v4.7.10 (#465, toglo) — one silent-resume attempt per cycle. If the
        # PROACTIVE roll (maybe_roll) already declared this SSO dead this cycle,
        # the per-VIN reactive refresh() must NOT fire a second identical
        # prompt=none GET at the IDP — re-raise the same verdict cheaply. The flag
        # is cleared whenever a fresh proactive roll runs or a resume/login
        # succeeds, so a recovered SSO is picked up again.
        if self._resume_dead_this_cycle:
            raise AuthenticationError(
                "Website authproxy: SSO session expired — full re-login required"
            )
        # The silent resume issues the IDENTICAL request begin_login does, so it
        # needs the identical redirect budget. It used to run at aiohttp's
        # default of 10 hops while begin_login was deliberately given 20, and
        # _LOGIN_PARAMS fans out over two function-access groups (a two-leg
        # OAuth chain in one run), so a lengthened VW SSO chain aborted here
        # while the interactive login sailed through. A raw TooManyRedirects
        # also escaped as a redacted generic error, hiding the reason.
        try:
            async with self._session.get(
                f"{_SITE_BASE}{_LOGIN_PATH}",
                params=_LOGIN_PARAMS,
                headers=self._headers(),
                allow_redirects=True,
                max_redirects=_MAX_SSO_REDIRECTS,
                timeout=ClientTimeout(total=_TIMEOUT_S),
            ) as resp:
                landed = str(resp.url)
                status = resp.status
                # #1827 — the body is needed only to find a consent hook's skip
                # link, so it is read only when the chain ended on that one
                # host. Reading it for every off-portal landing would fetch and
                # discard a page on each dead-resume poll, and it would also
                # demand a ``text()`` from every existing test double that lands
                # off-portal for an unrelated reason.
                landed_html = (
                    await resp.text(errors="replace")
                    if urlparse(landed).hostname == _ACTION_HOOK_HOST
                    else ""
                )
        except TooManyRedirects as exc:
            # Same contract as begin_login: surface a normal auth failure so the
            # caller re-authenticates instead of a raw aiohttp error reaching
            # the poll. Hostnames only, so the OAuth state never lands in a log.
            _LOGGER.debug(
                "Website authproxy refresh GET redirect LOOP — chain: %s",
                self._redirect_hosts(getattr(exc, "history", ())),
            )
            raise AuthenticationError(
                "Website authproxy: redirect loop or over-long SSO chain "
                "resuming the session — re-authentication needed"
            ) from exc

        # prompt=none silent re-authorize: a LIVE Auth0 SSO cookie mints a fresh
        # portal session and lands us back on volkswagen.de. A DEAD SSO bounces
        # to the login page / returns ?error=… — in which case we must NOT fall
        # back to begin_login() (that would start the interactive flow and make
        # the IDP email a fresh OTP every refresh). Raise → the caller surfaces
        # a graceful re-add instead. OTP only ever lives on the interactive path.
        # #923/#875/#966 — classify on the landed HOST + PATH, never on the raw
        # URL. The old test was a bare substring match over the whole URL,
        # query string included, so a resume that landed correctly back on
        # volkswagen.de was still declared "SSO expired" whenever the callback
        # carried an IDP path inside a query parameter (redirect_uri=…/
        # signin-service/…). Three reporters described exactly that shape: the
        # OTP login succeeds and the session is reported expired seconds later,
        # so re-adding the channel produces new cookies and the very same
        # verdict — an endless Repair loop. ``begin_login`` has always done the
        # host-aware check (see its landing test); this brings ``refresh`` in
        # line with it.
        landed_parts = urlparse(landed)
        on_portal = landed_parts.netloc == urlparse(_SITE_BASE).netloc
        # #1827 — before any verdict: an optional consent hook is not a dead
        # session. Decline it and judge where the login actually ended up, so
        # the clauses below see the real landing instead of the interstitial.
        if not on_portal:
            _declined = await self._decline_action_hook(landed, landed_html)
            if _declined is not None:
                landed, status = _declined
                landed_parts = urlparse(landed)
                on_portal = (
                    landed_parts.netloc == urlparse(_SITE_BASE).netloc
                )
        landed_host = landed_parts.hostname or ""
        landed_path = landed_parts.path or ""
        # Log the chain unconditionally — hostnames only, so no OAuth state or
        # token ever reaches the log. Previously only the redirect-loop branch
        # logged it, which left a reporter's debug log unable to show where the
        # chain actually went: the single fact needed to tell a dead SSO from a
        # misclassified good one.
        # Mask the PATH too, not just the (already-dropped) query: the consent hop
        # carries the account UUID as a path segment (…/consent/users/<uuid>/…) and
        # a read path can carry the VIN. (#1355)
        _LOGGER.debug(
            "Website authproxy refresh GET landed host=%s path=%s status=%s",
            landed_host,
            _URL_VIN_RE.sub("<vin>", _URL_UUID_RE.sub("<uuid>", landed_path)),
            status,
        )
        # v4.10.0 (#1679 @eurojojo, #1313 @fschulte2812) — a SERVER error says
        # nothing about the session, so it must not be read as a dead SSO.
        # When www.volkswagen.de started serving the authproxy over HTTP/2 only,
        # every HTTP/1.1 request came back 502 — and a 502 is returned FOR the
        # login path, so it lands on exactly the path the "dead resume" test
        # below looks for. The consequences were the damaging part: it ran a
        # credential re-login (password POST, and an OTP mail on accounts with
        # the e-mail challenge) to recover from an outage it could not recover
        # from, and then told people to re-add the channel while their cookies
        # were still valid. Checked before every other verdict, and it never
        # touches relogin_if_allowed().
        if status >= 500:
            raise AuthProxyUnavailableError(
                "Website authproxy: the site answered "
                f"{status} — this is a server-side failure, not your session; "
                "the stored login is untouched and the next poll will retry"
            )

        # #1659 (@Joassens) — second dead-resume shape, and the one that made the
        # channel need a manual re-add after EVERY Home Assistant restart. The
        # refresh GET is itself aimed at _LOGIN_PATH, so landing back on that
        # exact path means the redirect chain never left the login endpoint: the
        # silent resume achieved nothing. It is on the portal host, and carries
        # neither /u/login nor /signin-service, so it matched none of the tests
        # below — it fell all the way through to the generic "refresh did not land
        # on the portal" raise, which skips relogin_if_allowed() entirely. Users
        # who opted into the credential re-login never got it, and the error told
        # them to re-add the channel instead. Kept as its own clause rather than
        # by loosening the IDP test above, so no other landing changes verdict.
        _back_on_login_endpoint = (
            on_portal and landed_path.rstrip("/") == _LOGIN_PATH.rstrip("/")
        )
        if _back_on_login_endpoint or (
            not on_portal
            and ("/u/login" in landed_path or "/signin-service" in landed_path)
        ):
            # v4.7.11 (#465/#632/#966) — the silent SSO resume is dead. When the
            # user opted in, do ONE cooldown-bounded credential re-login here
            # instead of surfacing a re-add: begin_login replays the stored
            # password and, on success, rotates fresh cookies (the caller's normal
            # persist path saves them). Bounded by the 15-min cooldown AND the
            # v4.7.10 per-cycle resume latch (the latch short-circuits above, so a
            # cycle whose proactive roll already tried this won't retry), so no
            # OTP-email storm / loop is possible. An OTP requirement or bad
            # credentials fall through to the same raise as before, so the opt-out
            # default preserves today's exact behaviour.
            if await self.relogin_if_allowed():
                return
            raise AuthenticationError(
                "Website authproxy: SSO session expired — full re-login required"
            )
        # Bounded through the shared gate: this parameter is upstream-supplied
        # free text and the message gets pasted into public issues. A value that
        # is not shaped like an error code still fails the refresh, it just does
        # not get quoted.
        sso_error_raw = parse_qs(landed_parts.query).get("error", [None])[0]
        if sso_error_raw:
            sso_error = safe_error_token(sso_error_raw) or "unrecognised"
            raise AuthenticationError(
                f"Website authproxy: silent refresh failed (error={sso_error})"
            )
        if status < 400 and on_portal and "/u/login" not in landed_path:
            self.logged_in = True
            # A successful refresh is itself the session roll for this window.
            # Without this the first poll right after arming runs maybe_roll
            # and refreshes a second time within seconds.
            self._last_roll = time.monotonic()
            # v4.7.10 (#465) — a live resume clears the per-cycle "SSO dead" latch
            # so the reactive path works again the moment the session recovers.
            self._resume_dead_this_cycle = False
            _LOGGER.info(
                "Website authproxy: silent refresh resumed the session"
                " (prompt=none, no OTP)"
            )
            return
        raise AuthenticationError(
            "Website authproxy: refresh did not land on the portal "
            f"({_safe_url(landed)})"
        )

    async def maybe_roll(self, *, force: bool = False) -> None:
        """v2.15.13 — PROACTIVELY roll the SSO session before it silently lapses.

        Called at the top of each poll cycle's authproxy reads. Debounced to
        ``_PROACTIVE_ROLL_INTERVAL_S`` so a multi-VIN poll rolls at most once per
        window. Best-effort: a failed roll NEVER breaks the poll — the reactive
        ``refresh()`` inside ``get_status``/``get_vehicles`` remains the safety
        net. See ``_PROACTIVE_ROLL_INTERVAL_S`` for why this exists (silent SSO
        death on our #1 read-path hedge). No-op until the first successful login
        (``logged_in``) so we never roll a session that was never established.
        """
        if not self.logged_in:
            return
        now = time.monotonic()
        if not force and (now - self._last_roll) < _PROACTIVE_ROLL_INTERVAL_S:
            return
        self._last_roll = now
        # v4.7.10 (#465, toglo) — a fresh proactive roll opens a new cycle: clear
        # the latch BEFORE the GET so the reactive refresh() is allowed again
        # unless THIS roll proves the SSO dead below. (On debounced cycles we
        # return above without touching the latch, so a prior dead verdict stays
        # sticky and the reactive path stays suppressed until the next real roll.)
        self._resume_dead_this_cycle = False
        try:
            await self.refresh()
        except AuthenticationError as exc:
            # A dead SSO on the proactive roll. Latch it so the per-VIN reactive
            # refresh() this cycle re-raises the verdict WITHOUT a second GET,
            # instead of hammering the IDP again. Still swallowed here — the roll
            # is opportunistic and must never break the poll.
            self._resume_dead_this_cycle = True
            _LOGGER.debug(
                "Website authproxy: proactive session roll found a dead SSO "
                "(%s); reactive refresh this cycle will re-use the verdict",
                type(exc).__name__,
            )
        except Exception as exc:  # noqa: BLE001
            # A proactive roll is opportunistic: if it fails (transient network),
            # swallow it and let the subsequent read's reactive refresh()/re-login
            # handle it. Never propagate from here. Log the exception CLASS only,
            # never exc_info — a chained aiohttp error's str() carries the
            # VIN-path read URL (PII).
            _LOGGER.debug(
                "Website authproxy: proactive session roll skipped (%s; will rely"
                " on the reactive path this cycle)",
                type(exc).__name__,
            )

    async def _decline_action_hook(
        self, landed: str, html: str
    ) -> "tuple[str, int] | None":
        """Decline an optional consent hook; return where the login then went.

        ``None`` means the caller's own verdict stands: either this is not such
        a hook, or the page offered no skip link. Both are deliberately
        non-fatal here — this method only ever removes a blocker, it never
        creates one.
        """
        if urlparse(landed).hostname != _ACTION_HOOK_HOST:
            return None
        match = _ACTION_HOOK_SKIP_RE.search(html or "")
        if match is None:
            _LOGGER.debug(
                "Website authproxy: landed on a consent hook at %s with no skip "
                "link on the page — leaving the verdict to the caller",
                _safe_url(landed),
            )
            return None
        _LOGGER.debug(
            "Website authproxy: declining the optional consent hook at %s",
            _safe_url(landed),
        )
        try:
            async with self._session.get(
                _resolve_action(landed, match.group("href")),
                headers=self._headers({"Referer": landed}),
                allow_redirects=True,
                max_redirects=_MAX_SSO_REDIRECTS,
                timeout=ClientTimeout(total=_TIMEOUT_S),
            ) as resp:
                after = str(resp.url)
                after_status = resp.status
                after_chain = self._redirect_hosts(
                    getattr(resp, "history", ()), after,
                )
        except (TooManyRedirects, ClientError, TimeoutError) as err:
            # Declining is best-effort: if it fails, the caller raises the same
            # thing it would have raised without us.
            _LOGGER.debug(
                "Website authproxy: declining the consent hook failed (%s)",
                type(err).__name__,
            )
            return None
        _LOGGER.debug(
            "Website authproxy: after declining → status %s, chain: %s",
            after_status, after_chain,
        )
        return after, after_status

    def _finalise_login(self, landed_url: str) -> None:
        """Mark logged-in iff we ended back on the volkswagen.de host, and the
        page we landed on is not an error page.

        The host check alone was not enough. VW serves its own error pages FROM
        volkswagen.de, and the status guard upstream only rejects ``>= 400``, so
        an error page returned with 200 satisfied both and the channel was
        marked live while storing nothing usable — reconfigure looked like it
        worked and the car quietly had no vw.de data. The silent-resume path
        seventy lines above has always refused to do that when the landing URL
        carries an ``error`` parameter; this is the same rule, applied to the
        interactive path that was missing it. (A competing integration shipped
        the same fix after the 2026-10-02 HTTP/2 outage, with the same symptom:
        "Reconfigure looked fine but stored nothing".)
        """
        host = urlparse(_SITE_BASE).netloc
        # PRESENCE disqualifies the login; the shape gate only decides whether
        # the value is quotable. Tying the rejection to quotability would have
        # let an unrecognised — i.e. exactly the suspicious — value through.
        landed_error_raw = parse_qs(urlparse(landed_url).query).get("error", [""])[0]
        if landed_error_raw:
            raise WebsiteLoginIncompleteError(
                "Website authproxy: login ended on an error page "
                f"(error={safe_error_token(landed_error_raw) or 'unrecognised'})"
            )
        if urlparse(landed_url).netloc == host:
            self.logged_in = True
            # A completed interactive login is the session roll for this window.
            self._last_roll = time.monotonic()
            # v4.7.10 (#465) — a full re-login clears the per-cycle "SSO dead"
            # latch so the reactive silent resume works again next cycle.
            self._resume_dead_this_cycle = False
            _LOGGER.info(
                "Website authproxy: login succeeded (read-only, beta)"
            )
        elif _is_consent_page(landed_url):
            # #2200 — same message, more specific class: the dialogs can tell
            # the user to answer the question once in a browser.
            raise WebsiteConsentRequiredError(
                "Website authproxy: login did not complete "
                f"(ended at {_safe_url(landed_url)}, a consent page)"
            )
        else:
            raise WebsiteLoginIncompleteError(
                "Website authproxy: login did not complete "
                f"(ended at {_safe_url(landed_url)})"
            )

    @staticmethod
    def _redirect_hosts(history: Any, final_url: str | None = None) -> str:
        """Hostname-only redirect chain, safe for DEBUG logging.

        Maps each hop in an aiohttp ``resp.history`` (or a ``TooManyRedirects``
        exception's ``.history``) to just its hostname and joins them with an
        arrow. It deliberately drops paths and query strings — the OAuth
        ``state`` and any tokens live in the query — so only hostnames are
        emitted. A repeating ``A → B → A → B`` pattern is exactly the loop
        signature we need to diagnose a stuck session-resume. Never raises.
        """
        hosts: list[str] = []
        try:
            for hop in history or ():
                hosts.append(urlparse(str(getattr(hop, "url", ""))).hostname or "?")
        except (TypeError, AttributeError):
            pass
        if final_url:
            hosts.append(urlparse(final_url).hostname or "?")
        return " → ".join(hosts) if hosts else "(no redirects)"

    @staticmethod
    def _auth0_state(login_url: str, html: str) -> str | None:
        """Pull the Auth0 ``state`` from the page (hidden input or URL query)."""
        m = re.search(
            r'name=["\']state["\']\s+value=["\']([^"\']+)["\']', html
        )
        if m:
            return m.group(1)
        return parse_qs(urlparse(login_url).query).get("state", [""])[0] or None

    # ── cookie persistence ─────────────────────────────────────────────────

    def export_cookies(self) -> list[dict[str, Any]]:
        """Serialise the authproxy session cookies for persistence.

        v2.14.9 — collect via ``cookie_jar.filter_cookies()`` for BOTH the
        volkswagen.de and identity.vwgroup.io hosts, rather than scanning the
        raw jar and filtering by a domain string. That string filter silently
        dropped the host-only ``auth0`` SSO cookie (aiohttp exposes an empty
        domain for host-only cookies), and WITHOUT that SSO cookie the silent
        resume can never re-establish the session — the restart redirect-loop /
        re-OTP bug. ``filter_cookies`` returns exactly the cookies each host
        would receive (host-only ones included) and nothing from other hosts,
        so it stays scoped to our two domains.
        """
        from yarl import URL  # noqa: PLC0415

        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        # #966 — a host-only cookie that import_cookies() broadcast to BOTH hosts
        # comes back from filter_cookies() for EACH host, and line "domain or
        # host_name" then stamps it with the filter-host, so the (domain,name,path)
        # key below sees two DIFFERENT domains and keeps both. That doubles the
        # host-only set every persist cycle (Arno-MA-73's watertight repro: an
        # 11-cookie login round-tripped to a 22-cookie restore, and the superseded
        # twin clobbered the still-good identity.vwgroup.io SSO cookie -> 401 on
        # the second restart). Collapse on (name, path, VALUE) too: a broadcast
        # twin is byte-identical so it folds to one, while #632's genuinely
        # different-per-host values (auth0 www vs idp) differ in value and are
        # still both kept. import re-broadcasts the survivor to both hosts anyway.
        seen_nv: set[tuple[str, str, str]] = set()
        try:
            jar = self._session.cookie_jar
        except Exception:  # noqa: BLE001
            return out
        for host in _COOKIE_EXPORT_HOSTS:
            try:
                filtered = jar.filter_cookies(URL(host))
            except Exception:  # noqa: BLE001
                continue
            host_name = URL(host).host or ""
            for name, morsel in filtered.items():
                _ck_domain = str(morsel["domain"] or host_name)
                _ck_path = str(morsel["path"] or "/")
                _ck_value = str(morsel.value)
                # #966 — fold the broadcast twin (same name+path+value, different
                # fabricated domain) before the #632 (domain,name,path) key.
                nv_key = (str(name), _ck_path, _ck_value)
                if nv_key in seen_nv:
                    continue
                # #632 — key the de-dup by (domain, name, path), NOT (name, value).
                # VW reuses cookie names (auth0 / auth0_compat / did / idkit_p / …)
                # across identity.vwgroup.io AND www.volkswagen.de with DIFFERENT
                # values; collapsing on name(+value) drops one host's copy, and on
                # the restore round-trip the identity-host SSO cookie is lost — the
                # silent resume then lands on /u/login. Per-account because which
                # value wins the collapse is iteration/value-dependent. (Grounded:
                # the reference vw.de website-portal project hit this exact failure
                # and converged on a (domain, name)-keyed export.)
                key = (_ck_domain, str(name), _ck_path)
                if key in seen:
                    continue
                seen.add(key)
                seen_nv.add(nv_key)
                try:
                    out.append({
                        "name": str(name),
                        "value": str(morsel.value),
                        "domain": _ck_domain,
                        "path": _ck_path,
                        "expires": str(morsel["expires"] or ""),
                        "secure": bool(morsel["secure"]),
                        "httponly": bool(morsel["httponly"]),
                    })
                except Exception:  # noqa: BLE001
                    continue
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "authproxy cookie export: %d cookie(s) — %s",
                len(out), _redacted_cookie_summary(out),
            )
        return out

    def import_cookies(self, cookies: list[dict[str, Any]]) -> None:
        """Hydrate persisted session cookies, broadcast to BOTH authproxy hosts.

        v2.14.9 — each persisted cookie is injected host-only against BOTH
        www.volkswagen.de AND identity.vwgroup.io. aiohttp loses the host for
        host-only cookies, so binding the ``auth0`` SSO cookie to a single host
        left it unreachable from the other; broadcasting to both guarantees the
        SSO cookie reaches identity.vwgroup.io (the linchpin of silent resume).
        An extra cookie a host doesn't expect is harmless. This (with the
        matching ``export_cookies`` fix) is what makes a restart resume the
        session instead of redirect-looping / re-prompting OTP.
        """
        if not cookies:
            return
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "authproxy cookie import: %d cookie(s) — %s",
                len(cookies), _redacted_cookie_summary(cookies),
            )
        try:
            from http.cookies import Morsel  # noqa: PLC0415
            from yarl import URL  # noqa: PLC0415
        except ImportError:
            return
        # VW reuses some cookie NAMES across the two hosts with DIFFERENT
        # values. Broadcasting those would make whichever entry is written last
        # win on BOTH hosts, so one host is guaranteed the wrong value (a
        # neighbouring project hit exactly this). Export already stamps each
        # cookie with its real host, so for a colliding name we bind per host
        # instead of broadcasting. Every non-colliding cookie — including the
        # host-only SSO cookie the broadcast exists for — is untouched.
        _values_per_name: dict[str, set[str]] = {}
        for ck in cookies:
            if isinstance(ck, dict) and ck.get("name") and ck.get("value") is not None:
                _values_per_name.setdefault(str(ck["name"]), set()).add(str(ck["value"]))
        colliding = {n for n, vals in _values_per_name.items() if len(vals) > 1}
        for ck in cookies:
            if not isinstance(ck, dict):
                continue
            name = ck.get("name")
            value = ck.get("value")
            if not name or value is None:
                continue
            # Scope guard: only ever inject cookies that belong to our two
            # hosts (export stamps every persisted cookie with its real host),
            # so a malformed/foreign entry is never broadcast. The host-only
            # SSO cookie now carries domain="identity.vwgroup.io" from export,
            # so it passes this guard (it was the empty-domain drop that broke).
            domain = str(ck.get("domain") or "")
            # #632 — exact host / registrable-suffix check, NOT a substring test.
            # The old `"vwgroup.io" not in domain` would wrongly ADMIT a foreign
            # `vwgroup.io.attacker.com`; a boundary check only accepts our two
            # cookie domains and their true subdomains.
            _d = domain.lstrip(".").lower()
            if not (
                _d == "volkswagen.de" or _d.endswith(".volkswagen.de")
                or _d == "vwgroup.io" or _d.endswith(".vwgroup.io")
            ):
                continue
            morsel: Morsel[str] = Morsel()
            morsel.set(str(name), str(value), str(value))
            # #923/#875/#966 — a DOMAIN cookie must be restored as a domain
            # cookie. Dropping the domain and re-binding host-only to our two
            # hosts means a cookie the IDP issued for ``.vwgroup.io`` is no
            # longer sent to any OTHER *.vwgroup.io hop in the authorize chain,
            # so the silent resume can fail even though the session is alive —
            # the "signed in fine, reported expired seconds later" loop.
            #
            # The comment that used to sit here claimed this matched a working
            # reference implementation. It matched that project's OLD code: they
            # hit this same bug and now restore the domain, their own note
            # saying the previous behaviour "silently broke the silent refresh
            # and forced a re-login" — our exact symptom. Host-only entries
            # (empty or non-dotted domain) keep the broadcast path below, which
            # is what makes the host-only SSO cookie reachable.
            _dotted = domain.startswith(".")
            if _dotted:
                try:
                    morsel["domain"] = domain
                except (KeyError, ValueError):
                    _dotted = False
            for attr in ("path", "expires", "secure", "httponly"):
                if attr in ck and ck[attr] not in (None, ""):
                    try:
                        morsel[attr] = ck[attr]
                    except (KeyError, ValueError):
                        pass
            targets: tuple[str, ...]
            if _dotted:
                # A true domain cookie is filed ONCE against its apex; aiohttp
                # then serves it to every host under that domain, which is the
                # whole point. Broadcasting it host-only would re-narrow it.
                targets = (f"https://{domain.lstrip('.')}/",)
            elif str(name) in colliding:
                # Ambiguous name: send this value only to the host it came from.
                targets = tuple(
                    h for h in _COOKIE_HOSTS if (URL(h).host or "") in domain
                ) or (_COOKIE_HOSTS[0],)
            else:
                targets = _COOKIE_HOSTS
            for host in targets:
                try:
                    # #923/#875/#966 — build a FRESH morsel per target. aiohttp
                    # stamps the response host onto the morsel it is handed, so
                    # re-using one object across the broadcast meant the second
                    # host re-filed the cookie under the FIRST host's domain and
                    # the jar kept only one copy. The host-only SSO cookie
                    # therefore never reached identity.vwgroup.io — the exact
                    # thing this broadcast exists to guarantee, silently not
                    # happening since it was written.
                    per_host: Morsel[str] = Morsel()
                    per_host.set(str(name), str(value), str(value))
                    for _a in ("domain", "path", "expires", "secure", "httponly"):
                        if morsel[_a] not in (None, ""):
                            try:
                                per_host[_a] = morsel[_a]
                            except (KeyError, ValueError):
                                pass
                    self._session.cookie_jar.update_cookies(
                        {str(name): per_host}, response_url=URL(host),
                    )
                except Exception:  # noqa: BLE001
                    continue

    async def session_alive(self) -> bool:
        """Probe the relations endpoint with the currently-loaded cookies.

        The resume partner to ``import_cookies``: a cheap authenticated read
        that tells us whether a persisted session is still good WITHOUT
        re-running the redirect-loop-prone ``/app/authproxy/login`` OAuth
        dance. Returns ``True`` only on a clean authenticated ``200``. A stale
        session — ``401``/``403``, or a ``3xx`` redirect to the login page —
        returns ``False`` WITHOUT following the hop (``allow_redirects=False``),
        so a dead session degrades to a fresh login instead of bouncing the
        authproxy against the IDP in a ``TooManyRedirects`` loop.

        On success it marks the connector logged-in so the caller can adopt the
        resumed session directly and skip ``begin_login()`` altogether.
        """
        url = f"{_SITE_BASE}{_RELATIONS_PATH}"
        headers = self._headers({
            "Accept": "application/json",
            "user-id": "__userId__",
            "Referer": _REDIRECT_URL,
        })
        try:
            async with self._session.get(
                url,
                headers=headers,
                allow_redirects=False,
                timeout=ClientTimeout(total=_TIMEOUT_S),
            ) as resp:
                # bool(...) because the session is typed loosely for the
                # h2 adapter, so resp.status is Any and mypy strict
                # rejects returning it from a -> bool function.
                alive = bool(resp.status == 200)
                _LOGGER.debug(
                    "Website authproxy resume probe → status %s (host %s)",
                    resp.status,
                    urlparse(str(resp.url)).hostname or "?",
                )
        except (ClientError, TimeoutError) as exc:
            _LOGGER.debug(
                "Website authproxy resume probe failed: %s", type(exc).__name__
            )
            return False
        if alive:
            self.logged_in = True
            # A resume is a session validation: do not let the next poll's
            # proactive roll re-mint the session immediately (a double login
            # right after arming can leave the new session refused).
            self._last_roll = time.monotonic()
            _LOGGER.info(
                "Website authproxy: resumed session still valid "
                "(read-only, beta) — skipped re-login"
            )
        return alive

    # ── reads ──────────────────────────────────────────────────────────────

    async def _get_json(
        self,
        url: str,
        *,
        accept: str = "application/json",
        soft: bool = False,
        optional: bool = False,
        record_as: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        """GET a reverse-proxy endpoint and parse JSON.

        Sends the per-endpoint ``Accept`` plus the literal
        ``user-id: __userId__`` placeholder the authproxy substitutes for the
        signed-in user's real id. On ``soft=True`` a transient 5xx returns
        ``None`` (after a short backoff) instead of raising — so a flaky
        backend just means "no data this poll" rather than a dead session.

        A 401/403 normally raises ``AuthenticationError`` so the caller can
        re-login — EXCEPT on an ``optional=True`` read, where a 4xx means "this
        car doesn't serve this endpoint" (not a dead session) and returns
        ``None``. 412 Precondition Failed always degrades to ``None`` (it is a
        per-vehicle precondition, e.g. the wrong-platform gdc, never a dead
        session). Session validity is decided by the core reads (relations /
        charging / maintenance), which keep raising on a genuine 401/403.
        (Backoff pattern mirrors the EU Data Act connector.)
        """
        headers = self._headers({
            "Accept": accept,
            "user-id": "__userId__",
            "Referer": _REDIRECT_URL,
        })
        if extra_headers:
            headers.update(extra_headers)
        for attempt in range(len(_RETRY_DELAYS) + 1):
            async with self._session.get(
                url,
                headers=headers,
                timeout=ClientTimeout(total=_TIMEOUT_S),
            ) as resp:
                if resp.status == 412:
                    # Per-vehicle precondition (e.g. a car queried with the other
                    # platform's gdc) — never a dead session → no data this poll.
                    _LOGGER.debug(
                        "Website authproxy GET %s → 412 precondition "
                        "(no data this poll)", _safe_url(url),
                    )
                    if record_as:
                        # #923 — the "(wrong-platform gdc?)" guess only fits a
                        # request that carried the MBB gdc. A WeConnect (WCAR)
                        # car, a car with no backend on record (the WeConnect
                        # gdc is the fallback) and a read without any gdc must
                        # not be blamed on the gdc. The request URL is what was
                        # actually sent, so it is the signal; no extra call.
                        from .._authproxy import _GDC_MBB  # noqa: PLC0415

                        _gdc_sent = parse_qs(urlparse(url).query).get("gdc", [])
                        self.probe_outcomes[record_as] = (
                            "412 precondition (wrong-platform gdc?)"
                            if _GDC_MBB in _gdc_sent
                            else "412 precondition"
                        )
                    return None
                if resp.status in _AUTH_FAIL_STATUSES:
                    if optional:
                        # #923 — record what the refusal says (a known BFF code,
                        # a bare code or the body's shape), not only "401", so
                        # a diagnostics file can tell refusals apart.
                        try:
                            _refusal = _refusal_detail(
                                await resp.text(errors="replace"),
                                (getattr(resp, "headers", None) or {}).get(
                                    "Content-Type", ""
                                ),
                            )
                        except Exception:  # noqa: BLE001
                            _refusal = ""
                        _LOGGER.debug(
                            "Website authproxy GET %s → HTTP %s%s (optional read "
                            "unavailable for this car — not a session failure)",
                            _safe_url(url), resp.status, _refusal,
                        )
                        if record_as:
                            self.probe_outcomes[record_as] = f"{resp.status}{_refusal}"
                        return None
                    # #2 — decode a KNOWN BFF error code from the body so a
                    # plain auth wall (dead session) is distinguishable from a
                    # per-consent refusal (e.g. userNotEnrolled) in diagnostics +
                    # the log. Structured code only (decode_bff_error never
                    # returns free text), so nothing sensitive is surfaced.
                    _detail = ""
                    _hint: str | None = None
                    try:
                        _decoded = decode_bff_error(
                            await resp.text(errors="replace")
                        )
                    except Exception:  # noqa: BLE001
                        _decoded = None
                    if _decoded is not None:
                        _detail = f" (BFF {_decoded[0]} {_decoded[1]})"
                        # #1659 (@Joassens) — the decoded code was precise and
                        # completely unactionable: he read "4007
                        # connectivityLicenseInactive" as a market/registration
                        # problem (so did I, in writing), spent a day on it, and
                        # then solved it by buying the paid Car-Net "Guide &
                        # Inform Plus" subscription — which is what the code says.
                        # The command path already classifies these codes; the
                        # read path recorded the raw name only.
                        #
                        # The WORDING differs per reason on purpose: an expired
                        # subscription is fixed by paying, a not-entitled account
                        # by being enrolled for the service. Telling someone to
                        # buy a subscription for userNotEnrolled would be a
                        # confident wrong answer.
                        #
                        # ``probe_outcomes`` deliberately keeps ONLY the decoded
                        # code: it is the machine-readable surface (diagnostics,
                        # tests, cross-report comparison). The sentence belongs in
                        # the log and on the raised error, where a human reads it.
                        _reason = reason_for_bff_code(_decoded[0])
                        _hint = (
                            _ENTITLEMENT_HINTS.get(_reason) if _reason else None
                        )
                        if _hint and (record_as or "") not in self._entitlement_logged:
                            self._entitlement_logged.add(record_as or "")
                            _LOGGER.warning(
                                "Website authproxy: %s refused with %s — %s "
                                "Nothing to fix in the integration.",
                                record_as or "a read", _decoded[1], _hint,
                            )
                    if record_as:
                        self.probe_outcomes[record_as] = f"{resp.status}{_detail}"
                    raise AuthenticationError(
                        f"Website authproxy GET {_safe_url(url)} → HTTP "
                        f"{resp.status}{_detail}"
                        + (f" — {_hint}" if _hint else "")
                    )
                if resp.status >= 400:
                    if (
                        soft
                        and resp.status in _RETRIABLE_STATUSES
                        and attempt < len(_RETRY_DELAYS)
                    ):
                        await asyncio.sleep(_RETRY_DELAYS[attempt])
                        continue
                    if soft:
                        _LOGGER.debug(
                            "Website authproxy GET %s → HTTP %s "
                            "(soft; no data this poll)", _safe_url(url), resp.status,
                        )
                        if record_as:
                            self.probe_outcomes[record_as] = str(resp.status)
                        return None
                    raise AuthenticationError(
                        f"Website authproxy GET {_safe_url(url)} → HTTP {resp.status}"
                    )
                body = await resp.json(content_type=None)
                self._capture_raw(url, body)
                if record_as:
                    # provisional; the caller refines to "200 no-value" when the
                    # body carries no usable reading (a degraded 200).
                    self.probe_outcomes[record_as] = "200"
                return body
        return None

    async def list_vehicle_vins(self) -> list[str]:
        """Return the 17-char VINs the signed-in account is related to.

        The relations payload nests the VIN under a per-vehicle relation
        object whose exact shape varies, so we scan the raw body for VIN
        tokens (the same robust approach used elsewhere for relation
        endpoints) and de-duplicate while preserving order.
        """
        url = f"{_SITE_BASE}{_RELATIONS_PATH}"
        headers = self._headers({
            "Accept": "application/json",
            "user-id": "__userId__",
            "Referer": _REDIRECT_URL,
        })
        async with self._session.get(
            url, headers=headers, timeout=ClientTimeout(total=_TIMEOUT_S),
        ) as resp:
            if resp.status in (401, 403):
                raise AuthenticationError(
                    f"Website authproxy: relations → HTTP {resp.status}"
                )
            if resp.status >= 400:
                raise AuthenticationError(
                    f"Website authproxy: relations → HTTP {resp.status}"
                )
            body = await resp.text(errors="replace")
        seen: list[str] = []
        for vin in _VIN_RE.findall(body):
            if vin not in seen:
                seen.append(vin)
        return seen

    async def get_relations(self) -> AuthproxyRelations | None:
        """Structured relations: VINs + ``mbbUserId`` + platform per vehicle.

        a13 — the clean counterpart to the regex ``list_vehicle_vins`` scan.
        Exposes ``mbbUserId`` (== the ``X-MbbUserId`` the MBB strategy needs) and
        ``modBackend`` (MBB vs MEB) so a future combined entry can self-discover
        VINs + user-id from the portal session instead of hard-coding them.
        Returns ``None`` on a transient backend hiccup (401/403 still raises).
        Also caches each VIN's platform backend for the live-status gdc pick.
        """
        from .._authproxy import mbb_eligibility, parse_relations  # noqa: PLC0415

        body = await self._get_json(f"{_SITE_BASE}{_RELATIONS_PATH}", soft=True)
        rels = parse_relations(body) if body is not None else None
        if rels is not None:
            for v in rels.vehicles:
                # Empty string = "seen, no backend field" → WeConnect default,
                # and marks the VIN cached so _ensure_backend won't re-probe.
                self._vin_backend[v.vin] = v.mod_backend or ""
                # Observability only (diagnostics) — the pre-flight MBB verdict.
                self.mbb_eligibility[v.vin] = mbb_eligibility(v)
            # #923 (@RobBuijs, ID. Buzz) — every gdc read answered 412 on a car
            # that is not MBB, and the file could not say which backend the
            # relations reported, so the gdc pick could not be checked. Record
            # the backend labels (no VIN) next to the 412 outcomes.
            if self._vin_backend:
                self.probe_outcomes["vwde_backend"] = ", ".join(
                    sorted({b or "(none)" for b in self._vin_backend.values()})
                )
        return rels

    def _gdc(self, vin: str) -> str:
        """The live-status ``gdc`` for *vin* from its cached platform backend."""
        from .._authproxy import gdc_for_backend  # noqa: PLC0415

        return gdc_for_backend(self._vin_backend.get(vin))

    async def _ensure_backend(self, vin: str) -> None:
        """Resolve *vin*'s platform (MBB/MEB) once so ``_gdc`` picks right.

        The live-status reads need the correct global-data-centre id (an MBB car
        uses a different gdc than a WeConnect car — the wrong one 412s). We learn
        the platform from the relations parse; fetch it once and cache it. A
        genuine 401/403 still propagates (dead session → re-login); any other
        hiccup is swallowed and leaves the WeConnect default in place.
        """
        if vin in self._vin_backend:
            return
        # #1827 — the relations read already walled for this VIN on this poll.
        # ``get_relations`` is the only thing this method can ask, so re-asking
        # buys a guaranteed second 401 and, worse, re-raises it into whichever
        # read called us — which is how a single relations wall used to cost the
        # warning-lights and lock-history reads too, each on a realm that may
        # well have answered. Leave the WeConnect default in place, exactly as
        # the non-auth branch below already does, and let the caller's own
        # endpoint decide.
        if vin in getattr(self, "_relations_walled", ()):
            return
        try:
            await self.get_relations()
        except AuthenticationError:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "Website authproxy: platform probe skipped for %s (%s)",
                vin[-6:], type(exc).__name__,
            )

    async def get_master_data(self, vin: str) -> AuthproxyVehicleInfo:
        """Market model name / engine / year / colour (text + code) for *vin*.

        Both reads are ``optional`` (as well as ``soft``): the rich ``details``
        endpoint (engine / year / colour-text / the ``specifications`` list) is
        the vehicle-FILE service, which 403s for a NON-PRIMARY relation — a guest
        on a family car, verified live 2026-08-26. The flat ``data`` endpoint,
        by contrast, returns ``modelName`` + colour code even for a guest. If
        ``details`` raised (403), we'd abort before ever reading ``data`` and a
        guest car would get NO model name — even though ``data`` carries it. So
        a per-car 4xx on either read degrades to ``None`` and we still parse
        whatever the other endpoint returned (session validity is gated by the
        core reads in ``get_vehicle_data``, which run first).

        v4.7.11 (parity ADOPT, #1229) — this data is STATIC per car but ran on
        every poll. Cache the result per-VIN on a 24 h monotonic TTL: a hit within
        the window returns the cached info WITHOUT the two GETs; a miss fetches +
        stores; if BOTH reads soft-fail (nothing parsed) a prior good entry is
        kept rather than caching an empty (fail-soft)."""
        from .._authproxy import (  # noqa: PLC0415
            AuthproxyVehicleInfo,
            build_vehicle_data_url,
            build_vehicle_details_url,
            parse_vehicle_data,
            parse_vehicle_details,
        )

        cached = self._master_cache.get(vin)
        if cached is not None and (time.monotonic() - cached[0]) < _STATIC_MASTER_TTL_S:
            return cached[1]

        info = AuthproxyVehicleInfo()
        got = False
        details = await self._get_json(
            build_vehicle_details_url(vin), soft=True, optional=True,
            record_as="vwde_master_details",  # #465 — see get_exterior_images
        )
        if details is not None:
            info = parse_vehicle_details(details, info)
            got = True
        data = await self._get_json(
            build_vehicle_data_url(vin), soft=True, optional=True,
            record_as="vwde_master_data",  # #465
        )
        if data is not None:
            info = parse_vehicle_data(data, info)
            got = True
        if not got:
            # both reads soft-failed → keep any prior good info, else the fresh
            # empty (the caller's fill-only tail then simply fills nothing).
            return cached[1] if cached is not None else info
        self._master_cache[vin] = (time.monotonic(), info)
        return info

    async def get_warning_lights(self, vin: str) -> int | None:
        """Count of currently-active dashboard warning lights for *vin*.

        BETA, fail-soft + OPTIONAL: any 4xx (incl. 401/403/412 — e.g. a car that
        doesn't serve this read) / parse-miss / empty body returns None; a
        transient 5xx is retried inside ``_get_json``. An empty ``warningLights``
        list is a valid "all OK ⇒ 0" reading (not None). This read never forces a
        re-login (see ``optional`` in ``_get_json``) — session validity is gated
        by the core reads. Uses the car's platform ``gdc`` (MBB vs WeConnect).
        ``Accept-Language: de-DE`` is load-bearing here (the endpoint 400s
        without a language) — sent by ``_headers()`` on every read.
        """
        from .._authproxy import (  # noqa: PLC0415
            build_warninglights_url,
            parse_warning_lights,
        )

        await self._ensure_backend(vin)
        body = await self._get_json(
            build_warninglights_url(vin, self._gdc(vin)),
            accept="*/*", soft=True, optional=True,
        )
        if body is None:
            return None
        count = parse_warning_lights(body)
        _LOGGER.debug(
            "Website authproxy warninglights %s → %s active", vin[-6:], count
        )
        return count

    async def get_parking_position(
        self, vin: str,
    ) -> tuple[float, float, str | None] | None:
        """Last-parked ``(lat, lon, carCapturedTimestamp)`` for *vin* — EXPERIMENTAL.

        Attempts the parkingposition read through the same WeConnect reverse-proxy
        realm that already carries charging + warning-lights. This is the one
        remaining attestation-free lever for VW EU GPS (#923): the CARIAD app
        backend's position endpoint is attestation-walled and 403 for EU passenger
        cars, and the EU Data Act live feed has no coordinate field. UNCONFIRMED —
        the proxy allowlist very likely excludes the position service, so this is
        fail-soft + optional exactly like ``get_warning_lights``: any 4xx / empty /
        parse-miss returns None and never forces a re-login. Returns coordinates
        only when the body actually carries a numeric lat+lon.
        """
        from .._authproxy import (  # noqa: PLC0415
            build_parkingposition_url,
            parse_parking_position,
        )

        await self._ensure_backend(vin)
        body = await self._get_json(
            build_parkingposition_url(vin, self._gdc(vin)),
            accept="*/*", soft=True, optional=True, record_as="parkingposition",
        )
        if body is None:
            return None
        parsed = parse_parking_position(body)
        if parsed is None:  # a degraded 200 that carried no coordinates
            self.probe_outcomes["parkingposition"] = "200 no-coords"
        _LOGGER.debug(
            "Website authproxy parkingposition %s → %s", vin[-6:],
            "coords" if parsed else "no coordinates in body",
        )
        return parsed

    async def get_battery_health(self, vin: str) -> float | None:
        """Battery State-of-Health % for *vin* via the vw.de proxy — EXPERIMENTAL.

        We Connect 4.3.2 added a native ``batteryHealthState`` capability, but the
        app reads it through the CARIAD BFF selectivestatus job
        (``stateOfHealth.ubeIndicator_pct``) which is Play-Integrity-walled (403 for
        VW EU passenger cars). Whether the attestation-free vw.de reverse-proxy
        exposes the same value — and at which subpath — is UNCONFIRMED, so this tries
        the ranked candidates in ``_SOH_PROBE_SUBPATHS`` and stops at the first that
        parses to a plausible %. Fail-soft + optional exactly like
        ``get_parking_position``: any 4xx / empty / parse-miss returns None and never
        forces a re-login. The raw body of every attempt is captured (VIN-stripped)
        into diagnostics by ``_get_json`` regardless, so a maintainer can inspect the
        real shape even when the parser declines. Once a candidate hits, its subpath
        is pinned so later polls issue a single request.
        """
        from .._authproxy import (  # noqa: PLC0415
            _SOH_PROBE_SUBPATHS,
            build_batteryhealth_url,
            parse_battery_health,
            parse_usable_battery_capacity,
        )

        await self._ensure_backend(vin)
        candidates = (
            (self._soh_subpath,) if self._soh_subpath else _SOH_PROBE_SUBPATHS
        )
        for subpath in candidates:
            base = subpath.split("?")[0]
            body = await self._get_json(
                build_batteryhealth_url(vin, subpath, self._gdc(vin)),
                accept="*/*", soft=True, optional=True, record_as=f"soh:{base}",
            )
            if body is None:
                continue
            # #1357 item 3 — capture usable (net) pack capacity kWh from the SAME
            # body (the parser existed but was never called). DIAGNOSTICS-ONLY:
            # recorded into probe_outcomes for the cohort (no PII — a kWh figure);
            # battery_available_kwh / battery_cap_kwh stay unfed until confirmed.
            _cap = parse_usable_battery_capacity(body)
            if _cap is not None:
                self._soh_capacity_kwh = _cap
                self.probe_outcomes[f"soh_cap:{base}"] = f"{_cap} kWh"
            soh = parse_battery_health(body)
            if soh is not None:
                self._soh_subpath = subpath
                _LOGGER.debug(
                    "Website authproxy SoH %s via %s → %.1f%%",
                    vin[-6:], base, soh,
                )
                return soh
            self.probe_outcomes[f"soh:{base}"] = "200 no-value"
        _LOGGER.debug("Website authproxy SoH probe %s → no usable value", vin[-6:])
        return None

    async def get_range_measurements(self, vin: str) -> dict[str, int] | None:
        """Range leaves via the vw.de ``selectivestatus?jobs=measurements`` read — EXPERIMENTAL.

        #1357 (Ra72xx): a portal-only ID.3 surfaces a null electric range because the
        EU-DA portal ships that leaf null AND the charging/status body the authproxy
        already reads carries no ``measurements`` block. The electric range for such
        firmware lives under ``measurements.rangeStatus.value.electricRange`` (the BFF
        reads it at vw_eu.py:3834); the diesel AdBlue range rides the same body. Whether
        the attestation-free vw.de proxy passes the measurements job is UNCONFIRMED —
        same allowlist risk as ``get_parking_position`` / ``get_battery_health`` — so
        this tries the ranked candidates in ``_MEASUREMENTS_PROBE_SUBPATHS`` fail-soft +
        optional, pins the first that yields any leaf, and records every attempt into
        ``probe_outcomes``. The raw body of every attempt is captured (VIN-stripped)
        into diagnostics by ``_get_json`` regardless. DIAGNOSTICS-ONLY: nothing here is
        fed to an entity until a live #1357 capture confirms the leaf + allowlist-pass.
        Returns the ``{field: int_km}`` leaves found, or None on a miss.
        """
        from .._authproxy import (  # noqa: PLC0415
            _MEASUREMENTS_PROBE_SUBPATHS,
            build_measurements_url,
            parse_range_measurements,
        )

        await self._ensure_backend(vin)
        candidates = (
            (self._measurements_subpath,)
            if self._measurements_subpath
            else _MEASUREMENTS_PROBE_SUBPATHS
        )
        for subpath in candidates:
            base = subpath.split("?")[0]
            body = await self._get_json(
                build_measurements_url(vin, subpath, self._gdc(vin)),
                accept="*/*", soft=True, optional=True,
                record_as=f"measurements:{base}",
            )
            if body is None:
                continue
            leaves = parse_range_measurements(body)
            if leaves:
                self._measurements_subpath = subpath
                # Refine the diagnostics label to the leaves seen (no PII — the range
                # FIELD names only, not values) so the cohort can confirm the #1357
                # electricRange leaf without needing the raw body. Still
                # DIAGNOSTICS-ONLY: not fed to any entity.
                self.probe_outcomes[f"measurements:{base}"] = "200 " + ",".join(
                    sorted(leaves)
                )
                _LOGGER.debug(
                    "Website authproxy measurements %s via %s → %s",
                    vin[-6:], base, sorted(leaves),
                )
                return leaves
            self.probe_outcomes[f"measurements:{base}"] = "200 no-range"
        _LOGGER.debug(
            "Website authproxy measurements probe %s → no usable range", vin[-6:]
        )
        return None

    async def get_measurements(self, vin: str) -> dict[str, Any] | None:
        """Live ``range``/``fuelLevel``/``odometer`` via the dedicated VCF read.

        Verified live on an ID.3 (WCAR, 2026-12-11): the myVolkswagen WeConnect
        feature app reads ``vehicles/{vin}/measurements?gdc=…&id=…`` directly —
        NOT the BFF ``selectivestatus?jobs=measurements`` path the proxy 404s.
        At most one GET per ``_MEASUREMENTS_MIN_INTERVAL_S`` (20 min; the first
        poll after a connect always fetches); fail-soft + optional like the other
        live reads (a car that doesn't serve it just leaves the fields to
        charging/maintenance). The raw body is captured for diagnostics under
        ``vwde_measurements``; the mapper applies per-field freshness, so an
        older charging/maintenance stamp can never overwrite a newer measurement.

        A 4004 missingUserConsent (or a 403/404) is backed off for
        ``_MEASUREMENTS_REFUSED_BACKOFF_S`` so a genuinely refused session is
        not polled every cycle, while a later attempt gets a fresh chance
        instead of a permanent latch. (The original 4004 came from a malformed
        ``id`` — the gdc passed as ids.)
        """
        from .._authproxy import build_vcf_measurements_url  # noqa: PLC0415

        if time.monotonic() < getattr(self, "_measurements_refused_until", 0.0):
            return None

        await self._ensure_backend(vin)
        # Record the attempt only when the GET is actually issued: a skip due to
        # the refusal backoff must not count as a fresh attempt.
        self._measurements_last_attempt = time.monotonic()
        body = await self._get_json(
            build_vcf_measurements_url(vin, gdc=self._gdc(vin)),
            accept="*/*",
            soft=True,
            optional=True,
            record_as="vwde_measurements",
            # The myVolkswagen WeConnect client sends the versioned content type
            # on this read; mirror it so the proxy/BFF sees the same request.
            extra_headers={"Content-Type": "application/json;version=1"},
        )
        if not isinstance(body, dict):
            _outcome = str(self.probe_outcomes.get("vwde_measurements") or "")
            if any(_code in _outcome for _code in ("4004", "403", "404")):
                self._measurements_refused_until = (
                    time.monotonic() + self._MEASUREMENTS_REFUSED_BACKOFF_S
                )
                _LOGGER.info(
                    "vw.de measurements refused for %s (%s); backing off %d min",
                    vin[-6:],
                    _outcome,
                    self._MEASUREMENTS_REFUSED_BACKOFF_S // 60,
                )
            return None
        self._measurements_refused_until = 0.0
        data = body.get("data")
        if not isinstance(data, list):
            return None
        ids = ",".join(
            str(entry.get("id"))
            for entry in data
            if isinstance(entry, dict) and entry.get("id")
        )
        if ids:
            self.probe_outcomes["vwde_measurements"] = f"200 ids={ids}"
        _LOGGER.debug("Website authproxy measurements %s → %s", vin[-6:], ids or "none")
        return body

    async def get_last_lock_action(self, vin: str) -> tuple[str, str | None] | None:
        """Last confirmed remote lock/unlock command for *vin*.

        Returns ``(action, iso_timestamp_or_None)`` where action is
        ``"lock"``/``"unlock"`` — the newest ``actionSuccess`` command, else
        the newest overall. BETA, fail-soft + OPTIONAL: any 4xx / parse-miss / no
        lock message returns None and never forces a re-login (an MBB car
        401/403s here). This is the command HISTORY, not a live lock state
        (that's attestation-gated). Uses the car's platform ``gdc``.
        """
        from .._authproxy import (  # noqa: PLC0415
            build_transactionhistory_url,
            parse_lock_history,
        )

        await self._ensure_backend(vin)
        body = await self._get_json(
            build_transactionhistory_url(vin, self._gdc(vin)),
            accept="*/*", soft=True, optional=True,
        )
        if body is None:
            return None
        result = parse_lock_history(body)
        if result is not None:
            _LOGGER.debug(
                "Website authproxy lock history %s → last %s @ %s",
                vin[-6:], result[0], result[1],
            )
        return result

    async def get_relation_detail(self, vin: str) -> AuthproxyRelation | None:
        """Per-VIN relation detail (nickname + plate) via the SINGULAR endpoint.

        Fallback for accounts whose LIST relations omit nickname/plate — the
        common path threads both from ``get_relations()`` already. Fail-soft.
        """
        from .._authproxy import (  # noqa: PLC0415
            build_relation_detail_url,
            parse_relation_detail,
        )

        body = await self._get_json(build_relation_detail_url(vin), soft=True)
        return parse_relation_detail(body) if body is not None else None

    async def get_capabilities(self, vin: str) -> set[str]:
        """Enabled WeConnect capability ids for *vin* (``usercapabilities``).

        v2.16.2 (rafaelhutter v0.5.20 parity — GAP 4.1). Additive, read-only,
        fail-soft: any 4xx / parse-miss returns an empty set (a transient 5xx is
        retried inside ``_get_json``); OPTIONAL — never forces a re-login (an MBB
        car 401/403s here), session validity is gated by the core reads. Sends
        the car's platform ``gdc`` and the versioned
        ``application/json;version=3`` Accept the endpoint requires. Deliberately
        NOT called from ``get_vehicle_data``/the poll path: our capability filter
        is best-effort metadata, and auto-gating a sole-vw.de entry on it could
        hide entities — so wiring it into the entity filter stays a maintainer
        decision. Exposed here for read parity + explicit opt-in use.
        """
        from .._authproxy import (  # noqa: PLC0415
            build_usercapabilities_accept,
            build_usercapabilities_url,
            parse_usercapabilities,
        )

        await self._ensure_backend(vin)
        body = await self._get_json(
            build_usercapabilities_url(vin, self._gdc(vin)),
            accept=build_usercapabilities_accept(),
            soft=True, optional=True,
        )
        if body is None:
            return set()
        return parse_usercapabilities(body)

    async def get_exterior_images(self, vin: str) -> list[AuthproxyImage]:
        """Exterior render URLs ({url, angle, viewDirection}) for *vin*.

        v4.7.11 (parity ADOPT, #1229) — the render list is STATIC per car but ran
        on every poll. Cache it per-VIN on a 6 h monotonic TTL (the URLs are
        public-CDN links but could rotate, so shorter than master data): a hit
        within the window returns the cached list WITHOUT the GET; a miss fetches
        + stores; a soft-failed fetch (no body) keeps the prior list (fail-soft)."""
        from .._authproxy import (  # noqa: PLC0415
            build_vehicle_images_url,
            parse_vehicle_images,
        )

        cached = self._images_cache.get(vin)
        if cached is not None and (time.monotonic() - cached[0]) < _STATIC_IMAGES_TTL_S:
            return cached[1]

        # #465 (toglo) — record the outcome so diagnostics can tell "the render
        # read was refused" apart from "it answered but carried nothing";
        # a successful read logs nothing, so the log alone cannot say.
        body = await self._get_json(
            build_vehicle_images_url(vin), soft=True, record_as="vwde_images",
        )
        if body is None:
            # fail-soft → reuse a prior good list rather than dropping the renders.
            return cached[1] if cached is not None else []
        images = parse_vehicle_images(body)
        self._images_cache[vin] = (time.monotonic(), images)
        return images

    def _tail_read_was_fresh(self, vin: str, since: float) -> bool:
        """Did a tail read actually reach the backend for *vin* this poll?

        #1827 — ``get_master_data`` serves ``_master_cache`` for 24 h without any
        network read, and past the TTL it returns the stale cached value when both
        of its reads soft-fail; ``get_exterior_images`` does the same over 6 h.
        Neither rewrites the cache stamp on those paths, so a stamp at or after
        the poll's start is exactly "this poll got an answer out of the session" —
        the thing the tail decision means to test, and the only thing a cache hit
        cannot fake.
        """
        for _cache in (
            getattr(self, "_master_cache", None),
            getattr(self, "_images_cache", None),
        ):
            if not _cache:
                continue
            _entry = _cache.get(vin)
            if _entry is not None and _entry[0] >= since:
                return True
        return False

    async def get_vehicle_data(self, vin: str) -> VehicleData:
        """Fetch charging + maintenance + live-status for *vin* → ``VehicleData``.

        Every read is ``soft`` / fail-soft — a transient backend hiccup or a
        parse-miss on any one leaves the corresponding fields unset instead of
        failing the whole poll. A real 401/403 on a CORE read (the relations
        preflight / charging / maintenance) no longer aborts the poll on its own:
        each is recorded and the remaining reads still run, and the decision at
        the end propagates only when neither a core read nor a tail read got an
        answer out of the session (#1827). The optional live-status reads and any
        412 precondition degrade to no-data instead. The vehicle is marked online
        once any data block parsed successfully.

        v2.16.0 (BETA, opt-in) — three additive read-path fields, all
        disabled-by-default at the sensor layer (unvalidated live endpoints):
          * ``active_warning_lights_count`` ← warninglights/last count
          * ``last_lock_action`` / ``last_lock_action_at`` ← transactionhistory
          * ``vehicle_nickname`` / ``license_plate`` ← relations parse
        Each is wrapped so its own failure can never break the poll.
        """
        d = VehicleData(vin=vin)
        got_data = False
        # #1827 — monotonic start of THIS poll. The tail decision at the end has
        # to tell a fresh read apart from a cache hit, and the two tail caches
        # already stamp themselves on their fresh-write path only; comparing
        # their stamp against this is enough, so no parallel bookkeeping.
        _poll_t0 = time.monotonic()
        # v4.7.11 (#465, toglo) — a per-car vw.de wall (401/403/412->Auth on a
        # core read: relations / charging / maintenance / the relation-detail
        # fallback) used to abort the whole poll BEFORE the tail reads below, so a
        # portal-primary VW whose live reads are walled never got its vw.de-only
        # STATIC master data (model / year / colour / renders) even though those
        # endpoints are independent and may still answer. Capture the core
        # failure, still run the fail-soft tail (cheap GETs on the SAME live
        # session — no extra login), then re-raise so _read_authproxy's
        # refresh+retry semantics stay identical. ``_core_read`` names the read in
        # flight so the wall is attributable in the log + diagnostics.
        _core_exc: AuthenticationError | APIError | None = None
        _core_read = "relations"
        # #1827 — set only by the relations AUTH wall below, never by the generic
        # branch beside it, because the two need different treatment at the
        # relation-detail fallback further down.
        _rels_walled = False
        # The same fact, reachable from ``_ensure_backend`` further down the call
        # stack. Keyed by VIN rather than a bare flag because several cars share
        # one connector, and cleared at the top of every poll so it describes
        # THIS poll — a sticky marker would keep suppressing the platform probe
        # long after the session recovered.
        if not hasattr(self, "_relations_walled"):
            self._relations_walled: set[str] = set()
        self._relations_walled.discard(vin)

        # Resolve the car's platform (MBB/MEB) up front so the live-status reads
        # below pick the correct gdc, and reuse the parsed relations for the
        # nickname/plate enrich at the end (one relations fetch, not two).
        try:
            rels: AuthproxyRelations | None = None
            try:
                rels = await self.get_relations()  # also populates self._vin_backend
            except AuthenticationError as exc:
                # #1827 (Fishermanjb) — a 401 here used to re-raise, unwinding
                # past the five remaining core reads (charging, maintenance, fuel
                # and the three trip memories). His car's relations endpoint was
                # walled while master data on the same poll answered, so charging
                # never ran, the vw.de snapshot carried no battery_soc, and the
                # merge correctly kept the batch feed's last capture — a SoC
                # several days old next to a live-looking channel.
                #
                # This is the veto #1 already removed for charging-vs-maintenance,
                # one read further up: relations is realm vw-de, charging is realm
                # vwag-weconnect, so a wall on the first is not proof the session
                # is dead. Record it, fall through, and let the tail decision at
                # the end make the live/dead call — it already does, and it is the
                # function's only dead-session gate.
                #
                # Cost when the car is NOT MEB: get_relations is the sole writer
                # of self._vin_backend, so after a wall _gdc falls back to the
                # WeConnect gdc, which an MBB car answers with 412 on all six
                # gdc-carrying reads. Each degrades to None plus a plain
                # "412 precondition" entry in diagnostics (the gdc guess in the
                # label is kept only for requests that sent the MBB gdc, #923;
                # here the WeConnect one went out). Not a new failure mode: the
                # non-auth branch below has fallen through with an unresolved gdc
                # since #1659 (see tests/test_1709_h2_response_signatures.py) —
                # this widens that window to the auth case rather than opening it.
                _core_exc = exc
                _rels_walled = True
                self._relations_walled.add(vin)
                self.probe_outcomes["vwde_core_read:relations"] = (
                    _http_status_from_exc(exc)
                )
                _LOGGER.info(
                    "vw.de relations preflight walled for %s (%s); running the "
                    "remaining core reads anyway (#1827)",
                    vin[-6:], exc,
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "Website authproxy relations preflight skipped for %s (%s)",
                    vin[-6:], type(exc).__name__,
                )

            # #1357 — build the live charging + maintenance URLs with the per-platform
            # gdc + live VCF host (get_relations above populated the backend cache so
            # self._gdc resolves right). The param-less form silently returned no live
            # body for MEB/ID.x cars, so SoC / cruisingRangeElectric_km / odometer fell
            # back to the stale portal feed — the #1357 electric-range gap.
            from .._authproxy import (  # noqa: PLC0415
                build_charging_url,
                build_fuel_url,
                build_maintenance_url,
                build_tripdata_url,
            )

            # #1 — charging (realm vwag-weconnect) and maintenance (realm vw-de)
            # each get their OWN auth-wall guard. A 403 on one realm is not proven
            # to be a dead session and must NOT skip the other read: before this,
            # a charging 403 aborted the whole block, so maintenance — and the
            # mileage it carries — never ran on three separate cars (#1313, #923).
            # Record each wall for diagnostics and continue; the decision at the
            # end re-raises only when nothing at all came back.
            _core_read = "charging"
            try:
                charging = await self._get_json(
                    build_charging_url(vin, self._gdc(vin)),
                    accept="*/*",
                    soft=True,
                    record_as="vwde_charging",
                )
                if isinstance(charging, dict):
                    map_charging_to_vehicle_data(charging, d)
                    got_data = True
            except (AuthenticationError, APIError) as exc:
                _core_exc = _core_exc or exc
                self.probe_outcomes[f"vwde_core_read:{_core_read}"] = (
                    _http_status_from_exc(exc)
                )
                _LOGGER.info(
                    "vw.de core read '%s' walled for %s (%s); continuing to the "
                    "next read (#1)", _core_read, vin[-6:], exc,
                )

            _core_read = "maintenance"
            try:
                maintenance = await self._get_json(
                    build_maintenance_url(vin, self._gdc(vin)),
                    accept="*/*",
                    soft=True,
                    record_as="vwde_maintenance",
                )
                if isinstance(maintenance, dict):
                    map_maintenance_to_vehicle_data(maintenance, d)
                    got_data = True
            except (AuthenticationError, APIError) as exc:
                _core_exc = _core_exc or exc
                self.probe_outcomes[f"vwde_core_read:{_core_read}"] = (
                    _http_status_from_exc(exc)
                )
                _LOGGER.info(
                    "vw.de core read '%s' walled for %s (%s); continuing (#1)",
                    _core_read, vin[-6:], exc,
                )

            # #1313 — fuel/status: the ONLY state-of-charge source on MBB plug-in
            # hybrids. Their portal feed carries no drive-battery SoC and their
            # charging/status is refused with 4004 missingUserConsent, so those
            # cars had no SoC at all. Same realm / gdc / resource host as the
            # maintenance read above, so it rides the session that already works;
            # own guard like the other two, because a wall here must not cost the
            # reads that already succeeded (#1 above).
            _core_read = "fuel"
            try:
                fuel = await self._get_json(
                    build_fuel_url(vin, self._gdc(vin)),
                    accept="*/*",
                    soft=True,
                    record_as="vwde_fuel",
                )
                if fuel is not None:
                    map_fuel_to_vehicle_data(fuel, d)
                    got_data = True
            except (AuthenticationError, APIError) as exc:
                _core_exc = _core_exc or exc
                self.probe_outcomes[f"vwde_core_read:{_core_read}"] = (
                    _http_status_from_exc(exc)
                )
                _LOGGER.info(
                    "vw.de core read '%s' walled for %s (%s); continuing (#1)",
                    _core_read, vin[-6:], exc,
                )

            # Dedicated VCF measurements — the live read the myVolkswagen WeConnect
            # feature app uses (verified 2026-12-11). One GET returns range,
            # fuelLevel and odometer, usually fresher than charging/status and the
            # EU-DA batch; the mapper resolves per-field freshness by capture time.
            _core_read = "measurements"
            if self._measurements_due():
                try:
                    measurements = await self.get_measurements(vin)
                    if isinstance(measurements, dict):
                        map_measurements_to_vehicle_data(measurements, d)
                        got_data = True
                except (AuthenticationError, APIError) as exc:
                    _core_exc = _core_exc or exc
                    self.probe_outcomes[f"vwde_core_read:{_core_read}"] = (
                        _http_status_from_exc(exc)
                    )
                    _LOGGER.info(
                        "vw.de core read '%s' walled for %s (%s); continuing (#1)",
                        _core_read, vin[-6:], exc,
                    )
            else:
                _LOGGER.debug(
                    "Website authproxy measurements skipped for %s "
                    "(20-minute cadence)",
                    vin[-6:],
                )

            # #1313 — tripdata: the consumption and trip figures the portal feed
            # withholds on MBB cars. @realynot captured all three memories in one
            # session; they answer 200 on the same realm / gdc / resource host as
            # the fuel and maintenance reads above, so they ride the session that
            # already works. Each memory gets its own guard for the same reason
            # the three reads above do: a wall on one must not cost the others.
            # The URL spelling is lowercase and unseparated, which is NOT the
            # ``tripType`` spelling inside the body.
            for _trip_type in ("shortterm", "longterm", "cyclic"):
                _core_read = f"tripdata_{_trip_type}"
                try:
                    trip = await self._get_json(
                        build_tripdata_url(vin, _trip_type, self._gdc(vin)),
                        accept="*/*",
                        soft=True,
                        record_as=f"vwde_tripdata_{_trip_type}",
                    )
                    if trip is not None:
                        map_tripdata_to_vehicle_data(trip, d)
                        got_data = True
                except (AuthenticationError, APIError) as exc:
                    _core_exc = _core_exc or exc
                    self.probe_outcomes[f"vwde_core_read:{_core_read}"] = (
                        _http_status_from_exc(exc)
                    )
                    _LOGGER.info(
                        "vw.de core read '%s' walled for %s (%s); continuing (#1)",
                        _core_read, vin[-6:], exc,
                    )

            # v2.16.0 — active dashboard warning-lights count (BETA, fail-soft).
            try:
                count = await self.get_warning_lights(vin)
                if count is not None:
                    d.active_warning_lights_count = count
                    got_data = True
            except AuthenticationError:
                raise
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "Website authproxy warninglights read skipped for %s (%s)",
                    vin[-6:], type(exc).__name__,
                )

            # v2.16.0 — last confirmed remote lock/unlock command (BETA, fail-soft).
            try:
                lock = await self.get_last_lock_action(vin)
                if lock is not None:
                    d.last_lock_action, d.last_lock_action_at = lock
                    got_data = True
            except AuthenticationError:
                raise
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "Website authproxy lock-history read skipped for %s (%s)",
                    vin[-6:], type(exc).__name__,
                )

            # v2.16.0 — nickname + licence plate from the relations LIST parse
            # (fetched up front above — reused here, no second round-trip). A miss
            # leaves both fields None; falls back to the singular per-VIN relation
            # detail only if the list omits this VIN.
            try:
                match = None
                if rels is not None:
                    match = next(
                        (v for v in rels.vehicles if v.vin == vin), None
                    )
                if match is None and not _rels_walled:
                    _core_read = "relations-detail"
                    match = await self.get_relation_detail(vin)
                elif match is None:
                    # #1827 — the singular fallback is the SAME endpoint family as
                    # the list that just walled: ``v2/users/me/relations/{vin}``
                    # against ``v2/users/me/relations``, same resource host
                    # (_authproxy.py:513-527). An auth wall on the list is a wall
                    # on that realm, so this would fire for a guaranteed second
                    # 401 and then re-raise, unwinding past the cohort-gated
                    # position / SoH / measurements probes — the very unwind the
                    # softening exists to stop. Skipping it belongs to the fix.
                    #
                    # The nickname and plate stay unset, which is where they were
                    # before the softening as well: the whole poll used to end at
                    # the wall. Only the auth wall sets the flag, so a non-auth
                    # preflight failure keeps using the fallback exactly as it has
                    # since #1659 — that one leaves the session intact, so the
                    # singular read can genuinely answer.
                    _LOGGER.debug(
                        "vw.de relation enrich skipped for %s: relations walled, "
                        "the singular fallback reads the same endpoint",
                        vin[-6:],
                    )
                if match is not None:
                    if match.nickname:
                        d.vehicle_nickname = match.nickname
                    if match.license_plate:
                        d.license_plate = match.license_plate
            except AuthenticationError:
                raise
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "Website authproxy relation enrich skipped for %s (%s)",
                    vin[-6:], type(exc).__name__,
                )

            # #923 — EXPERIMENTAL parkingposition read, gated on the opt-in test
            # cohort (``probe_position``, set by the coordinator from entry.data).
            # Attempts the same WeConnect proxy realm that already carries charging +
            # warning-lights — the only remaining attestation-free lever for VW EU GPS
            # (the CARIAD app position endpoint is attestation-walled + 403 for EU
            # passenger cars, and the EU Data Act live feed has no coordinate field).
            # Fail-soft, never forces a re-login. Self-limiting: it stops after a few
            # no-coordinate polls so a doomed request isn't sent forever; the moment
            # coordinates come back it latches on and keeps reading as a real feature.
            if self._should_probe_position():
                if not self._position_available:
                    self._position_probe_tries += 1
                try:
                    pos = await self.get_parking_position(vin)
                    if pos is not None:
                        d.latitude, d.longitude, _pos_ts = pos
                        if _pos_ts:
                            d.position_captured_at = _pos_ts
                            # v4.7.10 (#1419) — position carCapturedTimestamp also
                            # feeds the last_seen_at freshness anchor (advance-only).
                            _bump_last_seen(d, _pos_ts)
                        got_data = True
                        self._position_available = True
                except AuthenticationError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug(
                        "Website authproxy parkingposition read skipped for %s (%s)",
                        vin[-6:], type(exc).__name__,
                    )
                    # #1805 — record the failure, not just a debug line. An
                    # enabled probe that raised used to leave probe_outcomes as
                    # empty as one that never ran, so the cohort diagnostics
                    # could not tell "tried and was refused" from "never
                    # attempted" -- the same distinction _record() calls out for
                    # channels. Exception TYPE only: the message can carry a
                    # host or a path.
                    self.probe_outcomes["parkingposition"] = f"error:{type(exc).__name__}"

            # SoH probe (4.3.2 batteryHealthState) — same opt-in test-cohort gate as
            # the GPS probe. The app reads SoH via the attestation-walled BFF
            # selectivestatus job; this checks whether the attestation-free vw.de proxy
            # serves the same ``stateOfHealth.ubeIndicator_pct``. DIAGNOSTICS-ONLY: the
            # raw body is captured (redacted) for the shared cohort diagnostics; we do
            # NOT feed it to the SoH entity (which stays the user-nominal estimate) until
            # a real value is confirmed across cars. Fail-soft, self-limiting like GPS.
            if self._should_probe_soh():
                if not self._soh_available:
                    self._soh_probe_tries += 1
                try:
                    _soh = await self.get_battery_health(vin)
                    if _soh is not None:
                        self._soh_available = True
                except AuthenticationError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug(
                        "Website authproxy SoH probe skipped for %s (%s)",
                        vin[-6:], type(exc).__name__,
                    )
                    # #1805 — record the failure, not just a debug line. An
                    # enabled probe that raised used to leave probe_outcomes as
                    # empty as one that never ran, so the cohort diagnostics
                    # could not tell "tried and was refused" from "never
                    # attempted" -- the same distinction _record() calls out for
                    # channels. Exception TYPE only: the message can carry a
                    # host or a path.
                    self.probe_outcomes["soh"] = f"error:{type(exc).__name__}"

            # #1357 (Ra72xx) — EXPERIMENTAL measurements/range probe, same opt-in test-
            # cohort gate as the GPS / SoH probes. A portal-only ID.3 surfaces a null
            # electric range because the charging/status body carries no measurements
            # block; the electricRange leaf (and diesel AdBlue range) live under
            # selectivestatus?jobs=measurements, which the app reads via the attestation-
            # walled BFF. This checks whether the attestation-free vw.de proxy serves it.
            # DIAGNOSTICS-ONLY: the raw body + the leaves seen are captured for the cohort;
            # we do NOT feed electric_range_km / adblue_range_km / combustion_range_km
            # until a live #1357 capture confirms the leaf and the allowlist-pass (mirrors
            # the SoH probe's diagnostics-only contract above). Fail-soft, self-limiting.
            if self._should_probe_measurements():
                if not self._measurements_available:
                    self._measurements_probe_tries += 1
                try:
                    _leaves = await self.get_range_measurements(vin)
                    if _leaves:
                        self._measurements_available = True
                except AuthenticationError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug(
                        "Website authproxy measurements probe skipped for %s (%s)",
                        vin[-6:], type(exc).__name__,
                    )
                    # #1805 — record the failure, not just a debug line. An
                    # enabled probe that raised used to leave probe_outcomes as
                    # empty as one that never ran, so the cohort diagnostics
                    # could not tell "tried and was refused" from "never
                    # attempted" -- the same distinction _record() calls out for
                    # channels. Exception TYPE only: the message can carry a
                    # host or a path.
                    self.probe_outcomes["measurements"] = f"error:{type(exc).__name__}"

            if got_data:
                d.connection_state = "online"
        except (AuthenticationError, APIError) as exc:
            # #465 — a core read hit a per-car wall. Remember it, note WHICH
            # read + status once (host+path stay masked in the exc message; the
            # query is never included), and fall through to the independent
            # render/master-data tail before re-raising so the caller's
            # refresh+retry is unchanged.
            _core_exc = exc
            _status = _http_status_from_exc(exc)
            self.probe_outcomes[f"vwde_core_read:{_core_read}"] = _status
            _LOGGER.info(
                "vw.de core read '%s' walled for %s (%s); running the render/"
                "master-data tail anyway (#465)",
                _core_read, vin[-6:], exc,
            )

        # #1229 (Ra72xx) — surface the vw.de exterior renders as image entities.
        # This is the render source for VW-EU cars read over vw.de/portal, whose
        # CARIAD-BFF image endpoint is walled. get_exterior_images() already existed
        # but was never called; wire its {url, angle, viewDirection} list into
        # image_urls (one Image entity per view). Best-effort — never blocks the read.
        try:
            _imgs = await self.get_exterior_images(vin)
            _urls: dict[str, str] = {}
            for _i, _img in enumerate(_imgs):
                if not isinstance(_img.url, str) or not _img.url:
                    continue
                _parts = [p for p in (_img.view_direction, _img.angle) if p]
                _key = "_".join(_parts).strip().lower().replace(" ", "_") or f"view_{_i}"
                # keep every distinct URL even if two share a label
                if _key in _urls and _urls[_key] != _img.url:
                    _key = f"{_key}_{_i}"
                _urls[_key] = _img.url
            if _urls:
                d.image_urls = _urls
        except Exception:  # noqa: BLE001
            _LOGGER.debug("vw.de exterior images skipped for %s", vin[-6:])

        # Model name / year / colour for VW-EU portal + vw.de cars. Their model
        # source (the CARIAD-BFF vgql media block used for connected Audi/VW) is
        # walled, so the device fell back to "Volkswagen (2023)" with no model.
        # get_master_data() reads the vw.de "modelName" but — exactly like
        # get_exterior_images() above — existed and was never called. Wire it so
        # a portal car shows e.g. "Tiguan". Best-effort; only fills fields the
        # primary channel left empty (never overrides a real model).
        try:
            _info = await self.get_master_data(vin)
            if _info.model_name and not d.model:
                d.model = _info.model_name
            if _info.model_year and not d.model_year:
                # vw.de gives the year as a string ("2015"); VehicleData wants int.
                try:
                    d.model_year = int(str(_info.model_year).strip())
                except (ValueError, TypeError):
                    pass
            if _info.exterior_color_text and not d.exterior_color:
                d.exterior_color = _info.exterior_color_text
            # ``engine`` already arrives formatted as "110 kW (150 PS)" — the same
            # shape as the plug&play engine-power sensor — but was parsed and then
            # discarded. Reuse the existing engine_power sensor for it.
            if _info.engine and not d.engine_power:
                d.engine_power = _info.engine
            # The ``details`` endpoint carries the full equipment list (~148
            # name/origin pairs on the ID.3). It was parsed into spec_count and
            # then discarded. Expose it on the existing ``equipment_count``
            # diagnostic sensor as an attribute — no per-item entities.
            if _info.equipment and not d.equipment:
                d.equipment = list(_info.equipment)
                d.equipment_count = len(d.equipment)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("vw.de master-data skipped for %s", vin[-6:])

        # #465 — the tail (renders + master data) has now been attempted even on a
        # walled poll. v4.7.11 re-raised the core failure unconditionally here,
        # which threw ``d`` — and with it the freshly fetched colour / model /
        # renders — away: _read_authproxy turned the exception into a refresh +
        # retry (same wall again) and then None, so nothing from vw.de ever
        # reached the merge (toglo's 4.7.11 log: two 'walled' lines per poll,
        # pictures still unavailable). Decide by what the tail produced:
        #   • tail delivered something → the session is alive and the wall is
        #     per-car: return the partial snapshot (static fields only; the
        #     live fields stay None and the primary channel keeps them).
        #   • tail delivered nothing → the session is genuinely dead (or the
        #     car serves nothing at all): re-raise so the caller's refresh +
        #     retry runs exactly as before.
        if _core_exc is not None:
            # #1 — also keep the snapshot when a live core read (e.g. maintenance
            # after a charging wall) already produced data: the session is alive,
            # so re-raising would throw that data away and force a needless
            # refresh+retry.
            # #1827 — this used to read ``d.model or d.exterior_color or …``,
            # i.e. "is there a value", which a cache hit satisfies. Once a VIN sat
            # in ``_master_cache`` the tail "delivered" on every walled poll
            # forever, ``_tail_ok`` was permanently True, and the re-raise below —
            # the only thing that triggers _read_authproxy's refresh+retry
            # (api/base.py:608-613) and sole mode's reactive refresh
            # (api/vw_eu.py:844-846) — became unreachable for the life of the
            # connector instance. A genuinely dead session then had no reactive
            # recovery at all; only the proactive 10-minute ``maybe_roll`` was
            # left. Ask whether a read REACHED the backend this poll instead.
            # The static fields do not flicker when this re-raises: they are held
            # indefinitely one layer up by STATIC_MASTER_FIELDS
            # (vehicle_cache.py:97-100), which exists for exactly this case.
            _tail_ok = bool(got_data) or self._tail_read_was_fresh(vin, _poll_t0)
            if not _tail_ok:
                raise _core_exc
            _LOGGER.debug(
                "vw.de: returning master data / renders for %s despite the walled "
                "core read (partial snapshot, live fields left to the primary)",
                vin[-6:],
            )
        return d
