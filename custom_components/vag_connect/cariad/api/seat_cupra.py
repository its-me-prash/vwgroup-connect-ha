# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""SEAT/CUPRA API client — ola.prod.code.seat.cloud.vwgroup.com.

API endpoints based on upstream/pycupra (Apache-2.0) — clean-room reimplementation.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from aiohttp import ClientSession

from .._util import (
    first_not_none,
    compose_workshop_address,
    compute_connection_state,
    days_or_date_to_iso,
    drop_charge_sentinel,
    drop_odometer_sentinel,
    normalize_workshop_string,
    safe_float,
    safe_int,
    workshop_phone_from_contact,
)
from .._ola_headers import get_fallback_count, get_ola_headers
from ..exceptions import APIError, AuthenticationError, SpinError
from ..models import BRAND_CUPRA, BRAND_SEAT, BrandConfig, VehicleData
from .base import _COOKIE_SESSION_STRATEGIES, CariadBaseClient

_LOGGER = logging.getLogger(__name__)
_BASE = "https://ola.prod.code.seat.cloud.vwgroup.com"
# v2.10.0 (charging_statistics) - CARIAD charging-stats host. Lives on
# a separate vhost than the OLA mycar/charging endpoints but accepts
# the same Bearer access token from the SEAT/CUPRA IDK client. Reference:
# Timwun/Cupra-WeConnect-Bruno-Collection (charging_statistics +
# /charging_statistics/{vin}/power-curve sequences).
_CHARGING_HOST = "https://prod.emea.mobile.charging.cariad.digital"

# v2.4.1 (#281+#282) — number of consecutive 403s on OLA endpoints
# before we raise an HA Repair issue prompting the user to check for
# integration updates. Set conservatively to avoid false positives on
# transient backend errors (Cariad has occasional 5xx flutter on the
# OLA path too, which 403s on stale tokens).
_OLA_REPAIR_THRESHOLD = 5

# v2.20.0 (#S6 license-bug parity) — OLA ``serviceStatus`` values that mean
# the vehicle is NOT entitled to the service. A service in one of these
# states keeps its old expiry timestamp in the past; it must be excluded
# from the earliest-expiry aggregate so it can't show negative days while
# a live subscription runs. Enum harvested from the current myCUPRA/mySEAT
# 2.19.1 APK (ServiceStatus). Entitled states (ACTIVE/AVAILABLE/ENABLED/
# LICENSED) are intentionally absent → they count normally.
_NON_ENTITLED_SERVICE_STATUS: frozenset[str] = frozenset(
    {
        "EXPIRED",
        "LICENSE_EXPIRED",
        "MISSING",
        "LICENSE_MISSING",
        "INACTIVE",
        "LICENSE_INACTIVE",
        "DISABLED",
        "UNAVAILABLE",
        "SUBSCRIPTION_REQUIRED",
        "SUBSCRIPTION_NO",
        "SUBSCRIPTION_POSSIBLE",
        "SUBSCRIPTION_PENDING",
        "SUBSCRIPTION_WAITLIST",
    }
)

# v4.7.11 — cap on the per-service connected_services breakdown so a large
# ``mycar.services`` map can't bloat the diagnostic attribute payload.
_CONNECTED_SERVICES_CAP = 40


def _named_service_count(services: dict[Any, Any]) -> int:
    """Services the connected_services breakdown would list (dict data, non-empty name)."""
    return sum(
        1 for n, s in services.items()
        if isinstance(s, dict) and isinstance(n, str) and n
    )


class SeatCupraClient(CariadBaseClient):
    """SEAT/CUPRA API client.

    v2.4.1 (#281+#282) — Defense-in-depth against the 2026-05-20 OLA
    header-enforcement change (see ``cariad/_ola_headers.py`` module
    docstring for the full architecture):

    1. Inject brand-specific app-identifying headers on every request
       via ``_request()`` override (Layer 1: centralized constants).
    2. Honor OptionsFlow overrides for app_version + user_agent
       (Layer 2: see ``const.py`` CONF_OLA_APP_VERSION_OVERRIDE +
       CONF_OLA_USER_AGENT_OVERRIDE — read at construction time).
    3. On 403, retry with the next fallback header-set from
       ``_ola_headers.py`` (Layer 3: multi-version fallback chain).
    4. After N consecutive unrecoverable 403s, raise an HA Repair
       issue (Layer 4: actionable user signal).
    """

    def __init__(
        self,
        session: ClientSession,
        brand: str,
        email: str,
        password: str,
        spin: str = "",
        ola_app_version_override: str | None = None,
        ola_user_agent_override: str | None = None,
    ) -> None:
        brand_cfg: BrandConfig = BRAND_CUPRA if brand.lower() == "cupra" else BRAND_SEAT
        super().__init__(session, brand_cfg, email, password, spin)
        self._user_id: str | None = None
        # v2.4.1 (#281+#282) — OLA defense-in-depth state.
        self._ola_app_version_override = ola_app_version_override or None
        self._ola_user_agent_override = ola_user_agent_override or None
        # Counter for consecutive 403s after all fallbacks exhausted.
        # Reset to 0 on any successful response.
        self._ola_consecutive_403 = 0
        # Public flag readable by the coordinator to surface a Repair
        # issue when threshold is exceeded. Coordinator wires this to
        # ``repairs.raise_issue_ola_headers_outdated`` (added v2.4.1).
        self.ola_headers_repair_needed = False
        # v4.7.10 (#465 anju1337, also #779 cohort) — one-shot latch so the
        # runtime OLA-wall→EU-portal fallback in get_status arms AT MOST once
        # per client lifetime. Without it a portal-login failure would re-arm
        # (and re-log) on every poll; once _eu_portal is set the top-of-method
        # portal branch takes over so this only guards the failed-arm loop.
        self._ola_portal_fallback_tried = False
        # v2.4.1 — Scout Policy Compliance Audit T1: per-VIN caches
        # for license plate + nickname (from /v2/users/.../garage)
        # and parking-position map URLs (from /v1/vehicles/{vin}/
        # parkingposition). Surfaced as sensors in get_status().
        self._vin_to_license_plate: dict[str, str] = {}
        self._vin_to_nickname: dict[str, str] = {}
        # v2.11.3 — capabilities-count cache. The full capabilities list
        # rotates rarely (per pycupra commentary; OEM ships a static
        # capability set per vehicle generation). We fetch once per
        # 24h boundary and store just the count so the diagnostic
        # sensor stays populated without N polls/day worth of extra GETs.
        self._capabilities_count_cache: dict[str, tuple[int, float]] = {}
        # v2.10.10 (#392 heidle78) - static vehicle info cached per VIN
        # from the garage response. Pre-v2.10.10 the parser never set
        # model / modelYear / manufacturer / firmware on the dataclass
        # so every CUPRA / SEAT vehicle showed "Unbekannt" for those
        # device-card fields. Defensive multi-variant lookup because
        # the OLA garage payload has shifted spellings across firmware
        # revisions (pycupra references both ``model`` + ``modelName``,
        # ``modelYear`` + ``year``, etc.).
        self._vin_to_static_info: dict[str, dict[str, Any]] = {}
        # v4.4.0b3 — opt-in test-cohort locale A/B probe. The competitor lib
        # pycupra sends a STATIC ``Accept-Language: en_GB`` on every OLA read,
        # while we currently send none; grounding could not decide from source
        # whether adding it fixes localized strings (warning texts, service
        # labels, model) or merely FORCES English on a non-English account. This
        # captures, ONCE per VIN for opted-in users, the localized fields from a
        # default read vs an ``en_GB`` read so a real SEAT/CUPRA account settles
        # it. Off unless the coordinator flips ``_test_cohort`` (CONF_TEST_COHORT).
        self._test_cohort = False
        self.ola_locale_captures: dict[str, Any] = {}

    async def authenticate(self, mfa_code: str | None = None) -> None:
        """IDK auth + capture user_id from redirect chain."""
        # #2166 (@matroeh) — pass the code on; without it the code entered in
        # the config flow reached the IDK login as None.
        await super().authenticate(mfa_code=mfa_code)
        if self._auth.user_id:
            self._user_id = self._auth.user_id
            _LOGGER.debug("SEAT/CUPRA user_id from auth redirect: %s", self._user_id[:8])
        elif (_strategy := getattr(self._tokens, "strategy", None)) in _COOKIE_SESSION_STRATEGIES:
            # #1867 (@georghaberkorn68-ctrl) — after the fallback to the EU Data
            # Act portal (or the volkswagen.de website session) the entry holds
            # the cookie-session placeholder, not a token. Looking the user ID up
            # here sent that placeholder as a Bearer to the OLA host, got a 404
            # and logged "Could not fetch SEAT/CUPRA user ID" on every setup and
            # reload. The portal path reads the vehicle list and status without
            # it; the OLA paths that need it (garage list, capabilities, S-PIN
            # verify) still fetch it on demand.
            _LOGGER.debug(
                "SEAT/CUPRA: signed in via %s; no user ID lookup on the app API",
                _strategy,
            )
        else:
            await self._fetch_user_id()

    # ── v2.4.1 OLA defense-in-depth ────────────────────────────────────────
    async def _request(
        self, method: str, url: str, retry: bool = True, _attempt: int = 0,
        _ola_fallback: int = -1, **kwargs: Any,
    ) -> Any:
        """Override to inject OLA app-identifying headers + 403 fallback chain.

        v2.4.1 (#281+#282) — VW Group's OLA backend started enforcing
        app-identifying headers on 2026-05-20. Every request against
        ``ola.prod.code.seat.cloud.vwgroup.com`` MUST carry the brand-
        appropriate ``app-market`` + ``app-brand`` + ``app-version`` +
        ``origin`` headers (and ideally the matching ``User-Agent``).
        Otherwise the backend returns HTTP 403 Forbidden regardless
        of token validity — blocking ALL setup + operation entirely.

        Layer 1: inject the headers from ``_ola_headers.py``.
        Layer 2: honor user OptionsFlow overrides (``_ola_app_version_
                 override`` + ``_ola_user_agent_override``).
        Layer 3: on 403, retry once with the next fallback header-set.
        Layer 4: track consecutive 403s — when threshold exceeded, set
                 ``ola_headers_repair_needed`` flag so the coordinator
                 raises an HA Repair issue.
        """
        # #2167 (@matroeh) — the caller's own headers (the lock/unlock SecToken,
        # Accept-Language) are kept apart from the app set and handed to the 403
        # fallback below; before, the fallback recursed without them. The
        # fallback index is its own argument now: it used to be read from
        # ``_attempt``, which the shared ``_request`` also raises on every 5xx /
        # 429 / network retry, so such a retry walked the fallback chain too.
        # A retry from the shared path brings the headers of the attempt it
        # repeats, and keeps them (setdefault); a fallback attempt overrides the
        # app keys with its own set, since sending that set is its whole point.
        caller_headers = dict(kwargs.pop("headers", None) or {})
        ola_headers = get_ola_headers(
            self._brand.name,
            fallback_index=_ola_fallback,
            app_version_override=self._ola_app_version_override,
            user_agent_override=self._ola_user_agent_override,
        )
        headers = dict(caller_headers)
        for k, v in ola_headers.items():
            if _ola_fallback >= 0:
                headers[k] = v
            else:
                # Caller-supplied headers win on the first attempt.
                headers.setdefault(k, v)

        try:
            response = await super()._request(method, url, retry=retry, _attempt=_attempt, headers=headers, **kwargs)
            # Layer 4: reset 403 counter on any successful response.
            self._ola_consecutive_403 = 0
            self.ola_headers_repair_needed = False
            return response
        except APIError as exc:
            # Only intercept 403s from OLA — let other errors propagate.
            # v2.29.x — key on the numeric status, not a substring of str(exc):
            # str(APIError) embeds the URL + body[:200] ("API error {status} for
            # {url}: {body}"), so a non-403 (500 outage, 429, 400) whose body or
            # URL merely contains "403" (a trace id, an epoch-ms timestamp, a
            # nested code like 40399) used to be misread as a 403 — a wasted
            # fallback retry that also inflated _ola_consecutive_403 toward the
            # false "device-attestation lockdown" repair.
            if getattr(exc, "status", None) != 403 or "ola.prod" not in url:
                raise
            # Layer 3: try the next fallback header-set if available.
            fb_count = get_fallback_count(self._brand.name)
            nxt = _ola_fallback + 1
            if nxt < fb_count:
                # v2.24.2 (#779) — DEBUG, not WARNING. One poll fans out over
                # ~19 OLA endpoints, so on an attestation-walled account this
                # fired ~22 identical warnings inside a third of a second, every
                # poll, for a condition the user cannot do anything about. The
                # retry itself is routine defense-in-depth and is not news. The
                # signal the user actually needs is unchanged: the ERROR once
                # the fallbacks are exhausted, plus the Repair issue.
                _LOGGER.debug(
                    "OLA 403 on %s — retrying with fallback header-set "
                    "#%d/%d (defense-in-depth Layer 3)",
                    url[-60:], nxt + 1, fb_count,
                )
                return await self._request(
                    method, url, retry=False, _attempt=_attempt + 1,
                    _ola_fallback=nxt, headers=caller_headers, **kwargs,
                )
            # Layer 4: all fallbacks exhausted — count toward threshold.
            self._ola_consecutive_403 += 1
            if self._ola_consecutive_403 >= _OLA_REPAIR_THRESHOLD:
                # #779 — log ONCE on crossing the threshold, not on every 403:
                # one poll fans out over ~19 OLA endpoints, which used to flood
                # ~18 identical ERROR lines per stuck poll.
                if not self.ola_headers_repair_needed:
                    # #779 — a persistent OLA 403 is a VW server-side DEVICE-
                    # ATTESTATION lockdown (Firebase App Check / Play Integrity,
                    # #464), NOT a stale app-header we can bump. The Repair issue
                    # already says so; the old ERROR text ("check for an
                    # integration update") sent attestation-walled users chasing
                    # a phantom fix — rmalbrecht's Born still 403'd "Forbidden
                    # device detected" AFTER the v2.19.1 header bump. Match the
                    # Repair's honest wording and note the confirmed marker.
                    _body = (getattr(exc, "body", "") or "").lower()
                    _attest = (
                        "forbidden device detected" in _body
                        or "missing-device-token" in _body
                        or "aws-waf" in _body
                    )
                    _LOGGER.error(
                        "OLA 403 persistent (%d consecutive)%s — this is a VW "
                        "server-side device-attestation lockdown, not something "
                        "an integration/header update can fix; vehicle data still "
                        "flows via the EU Data Act portal where available. "
                        "Raising HA Repair issue.",
                        self._ola_consecutive_403,
                        " [device-attestation marker confirmed]" if _attest else "",
                    )
                self.ola_headers_repair_needed = True
            raise

    async def _fetch_user_id(self) -> None:
        """Fallback: extract user_id from JWT or API call."""
        if self._tokens and self._tokens.id_token:
            try:
                import base64  # noqa: PLC0415
                import json as _json  # noqa: PLC0415
                payload_b64 = self._tokens.id_token.split(".")[1]
                payload_b64 += "=" * (4 - len(payload_b64) % 4)
                payload = _json.loads(base64.urlsafe_b64decode(payload_b64))
                sub = payload.get("sub")
                if sub:
                    self._user_id = sub
                    _LOGGER.debug("SEAT/CUPRA user_id from JWT: %s", sub[:8])
                    return
            except Exception:  # noqa: BLE001
                pass

        try:
            data = await self._get(f"{_BASE}/v1/users")
            self._user_id = data.get("userId") or data.get("sub")
        except Exception as err:  # noqa: BLE001
            # #1866 — this used to be a bare message with nothing in it, so a
            # 401, a 403, a timeout and a malformed body all came out as the
            # same sentence. @georghaberkorn68-ctrl attached a twelve-minute
            # debug log in which this line is the only trace of the failure, and
            # the question put to him — was it 401 or 403? — could not be
            # answered from any log this code is able to produce.
            #
            # The class name and the status, and deliberately nothing else: an
            # APIError's message can carry the request URL and a response body,
            # which is the same reason the token-exchange failure next door logs
            # a byte count instead of its body.
            _status = getattr(err, "status", None)
            _LOGGER.warning(
                "Could not fetch SEAT/CUPRA user ID: %s%s",
                type(err).__name__,
                f" (HTTP {_status})" if _status else "",
            )

    async def _get_from_charging_host(self, path: str) -> dict[str, Any]:
        """v2.10.0 (charging_statistics) - GET on the CARIAD charging-stats host.

        Lives on a separate vhost (``prod.emea.mobile.charging.cariad.digital``)
        from the OLA mycar/charging endpoints, but accepts the same Bearer
        access token from the SEAT/CUPRA IDK client. The OLA defense-in-depth
        ``_request`` override only triggers its 403 fallback chain on
        ``ola.prod`` URLs, so this host bypasses it cleanly via ``self._session``
        + the standard CARIAD base ``_request`` retry loop.

        Soft-fails to ``{}`` on 401 / 403 (older firmware that does not expose
        the charging-stats host, accounts without an active charging
        subscription) and 404 (vehicle never recorded a session). Non-2xx
        beyond those propagate so transient backend issues still surface in
        diagnostics.
        """
        url = f"{_CHARGING_HOST}{path}"
        try:
            # Bypass the OLA-only _request override by calling the parent
            # CariadBaseClient._request directly. The OLA override gates on
            # ``ola.prod in url`` so calling self._request would route here
            # safely, but explicitly using super() makes it obvious that the
            # OLA app-identifying headers are NOT injected for this host
            # (it has its own header expectations - same Bearer auth, no
            # ``app-market`` / ``app-brand`` enforcement observed).
            data = await CariadBaseClient._request(self, "GET", url)
            return data if isinstance(data, dict) else {}
        except APIError as err:
            # Best-effort host: all APIError statuses soft-fail to {}
            # so a 5xx transient does not poison the get_status poll.
            # The diagnostics dump still surfaces the failure via the
            # parser_stats counter, this branch just keeps the rest of
            # the poll running.
            # `path` carries the VIN — status alone is enough for this soft-fail.
            _LOGGER.debug("charging_statistics soft-fail (%d)", err.status)
            return {}
        except Exception:  # noqa: BLE001 - best-effort host
            _LOGGER.debug("charging_statistics unexpected error - returning {}")
            return {}

    def _portal_credentials_stored(self) -> bool:
        """v4.7.11 (#306, D#1415) — can the runtime EU Data Act portal fallback
        sign in at all? ``_arm_eu_portal`` uses the stored e-mail + password; a
        browser-login (device-grant) entry stores a synthetic username and an
        empty password, so the answer is no and the arm must not be attempted
        silently. Password presence is the decisive bit."""
        return bool(getattr(self, "_password", None)) and bool(getattr(self, "_email", None))

    async def get_vehicles(self) -> list[str]:
        """Return VINs from garage.

        v2.4.1 — Scout Policy Compliance Audit T1: cache the
        ``licensePlate`` + ``name`` (nickname) fields from each
        vehicle dict so the per-vehicle parser can surface them as
        sensors. The garage response already includes these; we just
        weren't reading them.
        """
        # v2.12.6 — EU Data Act portal mode (read-only fallback). When the
        # OLA backend is blocked (CUPRA/SEAT behind VW's 2026-06 device-
        # attestation wall), the auth resolver retains a portal connector on
        # ``self._eu_portal``. VIN enumeration must come from the portal too —
        # otherwise the login falls back but the next poll still hits the dead
        # OLA garage and the entry ends with "no vehicles" (the same gap VW EU
        # closed for itself in #388).
        portal = getattr(self, "_eu_portal", None)
        if portal is not None:
            try:
                portal_vins: list[str] = await portal.list_vehicle_vins()
            except AuthenticationError:
                if self._tokens and self._tokens.strategy == "device_grant_portal":
                    await self._refresh_tokens()
                else:
                    await portal.login(self._email, self._password)
                portal_vins = await portal.list_vehicle_vins()
            return portal_vins
        try:
            if not self._user_id:
                await self._fetch_user_id()
            data = await self._get(f"{_BASE}/v2/users/{self._user_id}/garage/vehicles")
        except APIError as exc:
            # v2.12.7 — the native OLA backend is blocked (VW's device-
            # attestation wall returns 403 even though the IDP login
            # succeeded, so the login-time portal fallback never armed).
            # Arm the read-only EU Data Act portal now and serve VINs from
            # there instead of leaving the entry stuck with "no vehicles".
            if exc.status != 403:
                raise
            _LOGGER.warning(
                "%s OLA garage blocked (403) despite a valid login — arming "
                "the read-only EU Data Act portal fallback.",
                self._brand.name.upper(),
            )
            # v4.7.11 (#306, D#1415) — same credential gap as get_status: a
            # browser-login entry cannot sign in to the portal. Name the fix
            # before the doomed attempt raises into the reauth prompt (which
            # re-validates the OLA login and changes nothing).
            if not self._portal_credentials_stored():
                _LOGGER.warning(
                    "%s: the EU Data Act portal fallback needs an e-mail + "
                    "password sign-in, but this entry was set up with the "
                    "browser login (no password stored). Add the portal as a "
                    "read channel: Settings → Devices & Services → VW Group "
                    "Connect → Configure → \"Add or refresh the EU Data Act "
                    "portal read channel\" and sign in with your brand ID "
                    "e-mail and password.",
                    self._brand.name.upper(),
                )
            await self._arm_eu_portal()
            armed_vins: list[str] = await self._eu_portal.list_vehicle_vins()
            return armed_vins
        vehicles: list[dict[str, Any]] = data.get("vehicles", [])
        vins = []
        for vehicle in vehicles:
            vin = vehicle.get("vin")
            if not vin:
                continue
            vins.append(vin)
            # v2.4.1 T1: cache license plate + nickname per VIN.
            plate = vehicle.get("licensePlate")
            if isinstance(plate, str) and plate:
                self._vin_to_license_plate[vin] = plate
            nick = vehicle.get("name") or vehicle.get("vehicleNickname")
            if isinstance(nick, str) and nick:
                self._vin_to_nickname[vin] = nick
            # v2.10.12 (#392 heidle78 - pycupra source-verified) - the
            # OLA garage response nests model / year / brand under
            # ``specifications.factoryModel.{vehicleModel, modYear,
            # vehicleBrand}``. v2.10.10 guessed top-level keys
            # ``model`` / ``modelYear`` / ``brand`` and silently missed
            # the data on every CUPRA/SEAT vehicle. Cross-referenced
            # against pycupra (vehicle.py 2700-2743) which is the
            # established Python lib for this backend.
            info: dict[str, Any] = {}
            spec = vehicle.get("specifications") or {}
            fm = spec.get("factoryModel") or {} if isinstance(spec, dict) else {}
            # model: pycupra concatenates factoryModel.vehicleModel +
            # optional " " + specifications.carBody for the display name.
            # v2.11.0 follow-up (heidle78 #392 v2.10.12 trace): the
            # OLA API returns the literal string "default" as carBody
            # for many MJ22-23 Formentor PHEVs, which then surfaced
            # as the ugly model name "formentor default" in HA. Skip
            # the suffix when it is a generic placeholder. Also title-
            # case so "formentor" -> "Formentor" matches the official
            # CUPRA app's display style.
            base_model = fm.get("vehicleModel") if isinstance(fm, dict) else None
            if isinstance(base_model, str) and base_model:
                car_body = spec.get("carBody") if isinstance(spec, dict) else None
                _GENERIC_BODIES = {"default", "unknown", "n/a", "none", ""}
                if (
                    isinstance(car_body, str)
                    and car_body.strip().lower() not in _GENERIC_BODIES
                    and car_body.strip().lower() not in base_model.lower()
                ):
                    info["model"] = f"{base_model} {car_body}".title()
                else:
                    info["model"] = base_model.title()
            # Fallback to top-level for older firmware that may flatten.
            if not info.get("model"):
                top_model = vehicle.get("model") or vehicle.get("modelName")
                if isinstance(top_model, str) and top_model:
                    info["model"] = top_model
            # model_year: factoryModel.modYear (note: pycupra reads `modYear`,
            # NOT `modelYear`).
            my = fm.get("modYear") if isinstance(fm, dict) else None
            if my:
                try:
                    info["model_year"] = int(my)
                except (TypeError, ValueError):
                    pass
            # manufacturer: factoryModel.vehicleBrand (NOT garage `brand`).
            mfr = fm.get("vehicleBrand") if isinstance(fm, dict) else None
            if not (isinstance(mfr, str) and mfr):
                mfr = vehicle.get("brand") or vehicle.get("manufacturer")
            if isinstance(mfr, str) and mfr:
                info["manufacturer"] = mfr.upper()
            # firmware_version: pycupra does NOT expose this from garage.
            # Keep the guess as a defensive try (works if OLA ever
            # populates it) but don't expect it.
            firmware = (
                vehicle.get("firmwareVersion")
                or vehicle.get("softwareVersion")
            )
            if isinstance(firmware, str) and firmware:
                info["firmware_version"] = firmware
            if info:
                self._vin_to_static_info[vin] = info
        await self._fetch_renders(vins)
        await self.fetch_images()
        return vins

    async def get_capabilities(self, vin: str) -> dict[str, Any]:
        """Return the OLA capabilities document for *vin*.

        The response shape is roughly:
            {"capabilities": [{"id": "honk-and-flash", "status": [...]}, ...]}

        Caller is responsible for caching (handled by the coordinator with a
        24h TTL). Failure raises ``APIError`` — caller should swallow it
        because capabilities are best-effort metadata, never load-bearing.

        v1.17.1 — A/B fallback after Bruno-Collection research:
        - Bruno (seq 4): GET /v1/user/{userId}/vehicle/{vin}/capabilities (singular)
        - Our pre-v1.17.1: GET /v1/vehicles/{vin}/capabilities (plural)

        Both observed in upstream sources. Try our pre-v1.17.1 plural
        path first (status quo, no migration risk), fall back to
        Bruno's singular path on 404. If our path was actually the
        wrong one all along, this preserves capability fetching for
        accounts that need the singular variant.
        """
        try:
            data = await self._get(f"{_BASE}/v1/vehicles/{vin}/capabilities")
            return data if isinstance(data, dict) else {}
        except APIError as err:
            if err.status != 404:
                raise
            _LOGGER.debug(
                "OLA capabilities 404 on /v1/vehicles/{vin}/capabilities — "
                "trying Bruno-singular path /v1/user/{userId}/vehicle/{vin}/capabilities"
            )
        # Fallback to Bruno-Collection singular path (requires user_id).
        if not self._user_id:
            await self._fetch_user_id()
        if not self._user_id:
            return {}  # Can't build the singular URL without user_id
        try:
            data = await self._get(
                f"{_BASE}/v1/user/{self._user_id}/vehicle/{vin}/capabilities"
            )
            return data if isinstance(data, dict) else {}
        except APIError as err:
            if err.status == 404:
                return {}  # Both paths 404 — give up, return empty
            raise

    async def _read_climate_status_app_path(self, vin: str) -> dict[str, Any] | None:
        """Read the climate state from the 3.0.2 app's path (read-only fallback).

        ``GET v1/vehicles/{vin}/climate/status`` is what SEAT/CUPRA app 3.0.2
        calls (APK audit, ``v70/a.java``). Its response form is not documented in
        the audit, so nothing new is guessed: the payload goes through the same
        parser as the legacy one and is only used when that parser can read a
        climatisation state from it. Anything else (error, empty, other shape)
        returns None and the caller keeps the legacy 404, i.e. today's behaviour.
        """
        try:
            payload = await self._get(f"{_BASE}/v1/vehicles/{vin}/climate/status")
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "%s climate/status fallback failed: %s (HTTP %s)",
                self._brand.name.upper(), type(exc).__name__,
                getattr(exc, "status", None),
            )
            return None
        # Also narrows ``_get``'s Any for mypy; covered by the non-dict test.
        if not isinstance(payload, dict):
            return None
        v = self._val
        cs = v(payload, "climatisationStatus") or v(payload, "status") or payload
        # Only ``climatisationState`` counts: a bare generic ``state`` could be
        # any other field and the parser would read it as "climate on".
        if v(cs, "climatisationState") is None:
            _LOGGER.debug(
                "%s climate/status answered but carries no known state field",
                self._brand.name.upper(),
            )
            return None
        return payload

    async def _get_capabilities_count(self, vin: str) -> int | None:
        """v2.11.3 — cached per-VIN capabilities count.

        The full capability set rotates rarely (OEM ships a static list
        per vehicle generation), so we fetch once per 24h boundary and
        keep just the count. Soft-fails to None on error so the diagnostic
        sensor stays clean.
        """
        cached = self._capabilities_count_cache.get(vin)
        if cached is not None:
            count, fetched_at = cached
            if time.monotonic() - fetched_at < 86400:
                return count
        try:
            data = await self.get_capabilities(vin)
        except Exception:  # noqa: BLE001
            return cached[0] if cached else None
        if not isinstance(data, dict):
            return cached[0] if cached else None
        caps = data.get("capabilities")
        if isinstance(caps, list):
            count = len(caps)
        else:
            count = len(data)
        self._capabilities_count_cache[vin] = (count, time.monotonic())
        return count

    async def _fetch_renders(self, vins: list[str]) -> None:
        """Fetch vehicle render images from OLA renders endpoint."""
        for vin in vins:
            try:
                data = await self._get(f"{_BASE}/v2/vehicles/{vin}/renders")
                urls: dict[str, str] = {}
                for render in data if isinstance(data, list) else data.get("renders", []):
                    view = render.get("viewPoint") or render.get("type", "")
                    url = render.get("url", "")
                    if view and url:
                        urls[view] = url
                if urls:
                    from .graphql import VehicleImageData  # noqa: PLC0415
                    self._image_data[vin] = VehicleImageData(
                        vin=vin, image_urls=urls, short_name=None, long_name=None, exterior_color=None
                    )
                    _LOGGER.debug("SEAT/CUPRA renders for %s: %d views", vin[-6:], len(urls))
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Could not fetch renders for %s", vin[-6:])

    # ── v4.4.0b3 test-cohort: SEAT/CUPRA en_GB locale A/B ──────────────────
    _LOCALE_KEY_HINTS = (
        "name", "title", "desc", "text", "label", "model", "message", "type",
    )

    @staticmethod
    def _collect_localized_strings(obj: Any) -> dict[str, str]:
        """Curated, bounded, VIN/email-masked map of candidate *localized* leaf
        strings — human-readable text under name/title/desc/… keys. Codes,
        UUIDs, timestamps and pure numbers are skipped so the capture stays
        small and privacy-safe."""
        out: dict[str, str] = {}

        def _mask(s: str) -> str:
            s = re.sub(r"[A-HJ-NPR-Z0-9]{11,17}", lambda m: "***" + m.group(0)[-4:], s)
            return re.sub(r"[\w.+-]+@[\w.-]+\.\w+", "***@***", s)[:120]

        def _walk(o: Any, path: str, depth: int) -> None:
            if len(out) >= 40 or depth > 6:
                return
            if isinstance(o, dict):
                for k, v in o.items():
                    _walk(v, f"{path}.{k}" if path else str(k), depth + 1)
            elif isinstance(o, list):
                for i, v in enumerate(o[:10]):
                    _walk(v, f"{path}[{i}]", depth + 1)
            elif isinstance(o, str):
                key_l = path.rsplit(".", 1)[-1].lower()
                s = o.strip()
                if (
                    any(h in key_l for h in SeatCupraClient._LOCALE_KEY_HINTS)
                    and 2 <= len(s) <= 80
                    and re.search(r"[A-Za-z]", s)
                    and not re.fullmatch(r"[A-Z0-9_.:-]{8,}", s)   # skip codes/UUIDs
                    and not re.fullmatch(r"\d[\d.:T +-]*Z?", s)    # skip timestamps
                ):
                    out[path] = _mask(s)

        _walk(obj, "", 0)
        return out

    async def _probe_ola_locale(self, vin: str) -> None:
        """Opt-in A/B: read ``mycar`` once with our default headers and once with
        pycupra's static ``Accept-Language: en_GB``, and record the localized
        leaf strings from each. Lets a real SEAT/CUPRA account settle whether
        adding en_GB fixes localized strings or merely forces English. Runs once
        per VIN; fail-soft (never affects the real status read)."""
        if not getattr(self, "_test_cohort", False) or vin in self.ola_locale_captures:
            return
        url = f"{_BASE}/v5/users/{self._user_id}/vehicles/{vin}/mycar"
        try:
            default = await self._get(url)
            en_gb = await self._request("GET", url, headers={"Accept-Language": "en_GB"})
        except Exception as err:  # noqa: BLE001
            self.ola_locale_captures[vin] = {"error": type(err).__name__}
            return
        self.ola_locale_captures[vin] = {
            "note": (
                "mycar localized strings — 'default' = no Accept-Language (what we "
                "send today), 'en_GB' = what pycupra sends. If these differ, en_GB "
                "changes the language; compare against your app's language to see "
                "whether it would be a fix or a regression."
            ),
            "default": self._collect_localized_strings(default),
            "en_GB": self._collect_localized_strings(en_gb),
        }

    async def get_status(self, vin: str) -> VehicleData:
        """Fetch full status from OLA server."""
        # v2.12.6 — EU Data Act portal mode (read-only fallback). Route the
        # whole status read through the portal connector on ``self._eu_portal``
        # when the OLA backend is blocked (same pattern as VW EU).
        portal = getattr(self, "_eu_portal", None)
        if portal is not None:
            try:
                data: VehicleData = await portal.get_vehicle_data(vin)
            except AuthenticationError:
                if self._tokens and self._tokens.strategy == "device_grant_portal":
                    await self._refresh_tokens()
                else:
                    await portal.login(self._email, self._password)
                data = await portal.get_vehicle_data(vin)
            return data
        v = self._val
        d = VehicleData(vin=vin)

        # v4.4.0b3 — opt-in en_GB locale A/B (once per VIN, fail-soft, no effect
        # on the real read below). Off unless the coordinator flipped
        # ``_test_cohort`` on from CONF_TEST_COHORT.
        if getattr(self, "_test_cohort", False) and vin not in self.ola_locale_captures:
            await self._probe_ola_locale(vin)

        # v2.4.1 — Scout Policy Compliance Audit T1: surface the
        # garage-cached license plate + nickname per VIN. No extra
        # HTTP call needed — populated during get_vehicles().
        d.license_plate = self._vin_to_license_plate.get(vin)
        d.vehicle_nickname = self._vin_to_nickname.get(vin)
        # v2.10.10 (#392) - static info from the garage cache. Falls
        # back to None when the OLA garage list did not include the
        # field; the per-status loop below has another chance to
        # populate model/year via the mycar response.
        static_info = self._vin_to_static_info.get(vin, {})
        if static_info.get("model"):
            d.model = static_info["model"]
        if static_info.get("model_year"):
            d.model_year = static_info["model_year"]
        if static_info.get("manufacturer"):
            d.manufacturer = static_info["manufacturer"]
        if static_info.get("firmware_version"):
            d.firmware_version = static_info["firmware_version"]

        # v2.5.3 — OLA v1↔v5 fallback chain (#306 Mii/Tavascan/Leon FR-KL
        # null-cascade). PyCupra's pattern: when the modern ``/v5/mycar``
        # response is offline-state, fall back to the v1 endpoints which
        # the OLA backend caches server-side and returns even for offline
        # vehicles. We now ALWAYS fetch ``/v1/mileage`` in parallel so the
        # odometer + range cache is available as a fallback when v5 returns
        # null measurements. Other v1 endpoints (ranges, maintenance,
        # charging/info) were already in the gather; v2.5.3 widens their
        # field-variant coverage for older vehicle generations.
        results = await asyncio.gather(
            self._get(f"{_BASE}/v5/users/{self._user_id}/vehicles/{vin}/mycar"),
            self._get(f"{_BASE}/v1/vehicles/{vin}/parkingposition"),
            self._get(f"{_BASE}/v1/vehicles/{vin}/ranges"),
            self._get(f"{_BASE}/v2/vehicles/{vin}/status"),
            self._get(f"{_BASE}/v1/vehicles/{vin}/charging/status"),
            self._get(f"{_BASE}/v1/vehicles/{vin}/charging/info"),
            # v2.11.3 (#392 heidle78 v2.11.1 trace) - climatisation read
            # endpoint is /v1/.../climatisation/status. /v2/.../climatisation
            # is the COMMAND prefix only (used for /v2/.../climatisation/start
            # etc.) — hitting bare /v2/.../climatisation returns 404 No static
            # resource. pycupra source: API_CLIMATER_STATUS const.py line 109.
            self._get(f"{_BASE}/v1/vehicles/{vin}/climatisation/status"),
            self._get(f"{_BASE}/v1/vehicles/{vin}/maintenance"),
            self._get(f"{_BASE}/v1/vehicles/{vin}/remote-availability"),
            self._get(f"{_BASE}/v1/vehicles/{vin}/mileage"),  # v2.5.3 (#306)
            # v2.10.0 - dedicated warning-lights endpoint. OLA v3 ships
            # structured warning data here instead of nesting it inside
            # the mycar.vehicleHealthWarnings.warningLights envelope
            # that previously triggered repeated Scout reports (#384,
            # #389). Polling the dedicated endpoint gives us per-light
            # data we can expose as discrete entities.
            self._get(f"{_BASE}/v3/vehicles/{vin}/warninglights"),
            # v2.10.0 - settable battery-care config. GET for current
            # state + target SOC; the PUT companion lives in
            # command_set_battery_care(). Capability doc:
            # Timwun/Cupra-WeConnect-Bruno-Collection.
            self._get(f"{_BASE}/v1/vehicles/{vin}/charging/battery-care"),
            # v2.10.0 (charging_statistics) - historical charge session
            # data from the separate charging.cariad.digital host.
            # ``/charging_statistics`` returns aggregate + recent sessions;
            # ``/charging_statistics/{vin}/power-curve`` returns the most
            # recent session's per-sample power curve. Both soft-fail
            # to ``{}`` on 401/403/404 so older firmware and accounts
            # without an active subscription stay silent.
            self._get_from_charging_host("/charging_statistics"),
            self._get_from_charging_host(
                f"/charging_statistics/{vin}/power-curve"
            ),
            # v2.10.0 Group B - 5 new OLA endpoints. Each soft-fails to
            # ``{}`` via return_exceptions=True so older firmware that
            # does not expose them stays clean (401, 404 typical). The
            # parsers further down accept missing dicts gracefully.
            self._get(f"{_BASE}/v1/vehicles/{vin}/notifications"),
            # v2.11.3 — relation-status is the canonical pycupra source
            # for isOwner / canCommand (const.py API_RELATION_STATUS
            # line 125). The plain /v1/vehicles/{vin}/permissions path we
            # used in v2.10.x consistently 404'd; relation-status returns
            # the role + permission list that the parser already groks.
            self._get(
                f"{_BASE}/v1/users/{self._user_id}/vehicles/{vin}/relation-status"
            ) if self._user_id else self._get(
                f"{_BASE}/v1/vehicles/{vin}/permissions"
            ),
            self._get(
                f"{_BASE}/v1/vehicles/{vin}/measurements/engines"
            ),
            self._get(f"{_BASE}/v1/vehicles/{vin}/charging/profiles"),
            self._get(f"{_BASE}/v1/vehicles/{vin}/charging/modes"),
            # v2.11.2 (#392 heidle78 v2.11.0 trace) - canonical trip-data
            # endpoints. The `/v1/vehicles/{vin}/trips/{shortTerm,longTerm,
            # lastrefuel}` URLs we used in v2.11.0 do not exist on OLA;
            # they 404'd silently which is why every trip / lifetime field
            # stayed null after the v2.11.0 wire-up. The real endpoints
            # use the `driving-data/{type}` shape with from/to ISO date
            # range params. SHORT = per-trip + lifetime aggregate.
            # CYCLIC = per-tank / per-charge totals (refuel events).
            # The wide from/to range matches what the official app sends
            # when it first opens the trip-history view.
            self._get(
                f"{_BASE}/v1/vehicles/{vin}/driving-data/SHORT"
                "?from=1970-01-01T00:00:00Z&to=2099-12-31T09:59:01Z"
            ),
            self._get(
                f"{_BASE}/v1/vehicles/{vin}/driving-data/CYCLIC"
                "?from=1970-01-01T00:00:00Z&to=2099-12-31T09:59:01Z"
            ),
            return_exceptions=True,
        )
        (
            mycar, parking, ranges, status, charge_status, charge_info,
            climate, maintenance, availability,
            mileage_v1,  # v2.5.3 (#306)
            warninglights_v3,  # v2.10.0
            battery_care_settings,  # v2.10.0
            charging_stats,  # v2.10.0 (charging_statistics)
            charging_power_curve,  # v2.10.0 (charging_statistics)
            notifications_resp,  # v2.10.0 Group B
            permissions_resp,  # v2.10.0 Group B
            engine_measurements,  # v2.10.0 Group B
            charging_profiles_resp,  # v2.10.0 Group B
            charging_modes_resp,  # v2.10.0 Group B
            # v2.11.2: aux-heating dropped from gather (status lives inside
            # the climatisation/status payload, no separate endpoint exists).
            # trip endpoints corrected to driving-data/SHORT + CYCLIC.
            trip_short_data,  # v2.11.2
            trip_cyclic_data,  # v2.11.2
        ) = results

        # App 3.0.2 reads the climate state from ``v1/.../climate/status``; the
        # legacy ``climatisation/status`` is gone from the app, but whether the
        # server still serves it is unmeasured. So the legacy path stays first
        # and only its 404 triggers one read of the app's path.
        if isinstance(climate, APIError) and climate.status == 404:
            app_climate = await self._read_climate_status_app_path(vin)
            if app_climate is not None:
                climate = app_climate

        # v4.7.10 (#465 anju1337, also the #779 attestation-wall cohort) —
        # runtime OLA-wall → EU Data Act portal revive. get_vehicles arms the
        # portal only when the GARAGE call 403s, but VW's device-attestation
        # wall (#464) can 403 every PER-VIN endpoint while the garage still
        # answers 200 — the login succeeds, the coordinator logs "Manual
        # refresh OK", yet every telemetry field is None and the entry sits
        # dead forever (reauth is a no-op: it re-validates the same OLA creds
        # and reloads onto the same wall). Detect that here and mirror
        # get_vehicles' fallback. Guards against a single transient 403
        # flipping the car: we require EVERY substantive OLA endpoint to have
        # failed with an APIError 403 AND the exhausted-fallback counter to be
        # at/over the repair threshold (a lone transient 403 leaves the other
        # substantive reads 200, which resets that counter to 0 in _request).
        # ``substantive`` = the core per-VIN OLA telemetry reads only; the
        # optional Group-B / charging-host endpoints soft-fail by design and
        # must not gate the wall verdict.
        if getattr(self, "_eu_portal", None) is None and not self._ola_portal_fallback_tried:
            substantive = (
                mycar, parking, ranges, status, charge_status, charge_info,
                climate, maintenance, availability, mileage_v1,
            )
            wall = all(
                isinstance(r, APIError) and getattr(r, "status", None) == 403
                for r in substantive
            )
            if wall and self._ola_consecutive_403 >= _OLA_REPAIR_THRESHOLD:
                # Arm at most once per lifetime (latch before the await so a
                # login failure cannot loop), and log at WARNING once — mirror
                # get_vehicles' 403-fallback message.
                self._ola_portal_fallback_tried = True
                _LOGGER.warning(
                    "%s OLA per-VIN endpoints all blocked (403) despite a "
                    "valid login and a live garage — arming the read-only EU "
                    "Data Act portal fallback for status reads.",
                    self._brand.name.upper(),
                )
                # v4.7.11 (#306, D#1415) — the runtime portal arm signs in with
                # the stored e-mail + password. A browser-login (device-grant)
                # entry stores a synthetic username and NO password, so that
                # sign-in is doomed; it used to fail silently into no_data
                # behind the one-shot latch, leaving the owner with the WARNING
                # above and nothing else. Say exactly what to do instead.
                if not self._portal_credentials_stored():
                    _LOGGER.warning(
                        "%s: the EU Data Act portal fallback needs an e-mail + "
                        "password sign-in, but this entry was set up with the "
                        "browser login (no password stored). Add the portal as a "
                        "read channel: Settings → Devices & Services → VW Group "
                        "Connect → Configure → \"Add or refresh the EU Data Act "
                        "portal read channel\" and sign in with your brand ID "
                        "e-mail and password.",
                        self._brand.name.upper(),
                    )
                    d.no_data = True
                    return d
                try:
                    await self._arm_eu_portal()
                except Exception as arm_exc:  # noqa: BLE001
                    # Portal login failed — surface a no-data poll so the
                    # coordinator keeps last-known-good visible and its revive /
                    # runtime-kickoff machinery engages, instead of clobbering
                    # good telemetry with the all-None snapshot below.
                    # v4.7.11 — and say so (class only; no credentials/URLs).
                    _LOGGER.warning(
                        "%s: EU Data Act portal fallback sign-in failed (%s) — "
                        "readings stay at last-known values until the portal "
                        "channel is added or fixed in the integration options.",
                        self._brand.name.upper(), type(arm_exc).__name__,
                    )
                    d.no_data = True
                    return d
                portal_data: VehicleData = await self._eu_portal.get_vehicle_data(vin)
                return portal_data

        # v1.9.0 — Vehicle Data Scout opt-in. Endpoint names match
        # ``EXPECTED_KEYS["cupra"]`` (SEAT inherits the same table).
        # v2.5.3 — added ``mileage`` so the v1 cached-odometer block is
        # walked by the scout same as the other endpoints.
        self.last_raw_responses = {}
        for name, payload in (
            ("mycar", mycar),
            ("status", status),
            ("charging", charge_status),
            ("charging-info", charge_info),
            ("climatisation", climate),
            ("mileage", mileage_v1),  # v2.5.3 (#306)
        ):
            if isinstance(payload, dict):
                self.last_raw_responses[name] = payload

        # v2.8.0 quick win D — parser-health telemetry. Each OLA
        # endpoint maps to one logical job. Records per-call success
        # (got a dict) or failure (Exception in gather). Tracks the
        # same canonical job names as the other brands so cross-brand
        # diagnostics aggregation reads consistently.
        def _note(job: str, payload: Any) -> None:
            if isinstance(payload, BaseException):
                stats = self.parser_stats.setdefault(
                    job, {"success": 0, "fail": 0, "last_error": ""},
                )
                stats["fail"] = int(stats.get("fail", 0)) + 1
                stats["last_error"] = (
                    f"{type(payload).__name__}: {str(payload)[:160]}"
                )
            else:
                self._note_parser_job(job, present=isinstance(payload, dict))

        _note("vehicle_status", mycar)
        _note("charging", charge_status)
        _note("climatisation", climate)
        _note("parking_position", parking)
        _note("service_care", maintenance)
        # OLA flattens oil_level / tyre_pressure / auxiliary_heating
        # into the mycar payload. door_lock state lives in either:
        #  - ``mycar.access.accessStatus.value`` (older firmware), OR
        #  - ``status.doors`` from the /v2/vehicles/{vin}/status payload
        #    (current firmware — pycupra source-verified, const.py
        #    API_STATUS line 122).
        # v2.11.3 (#392 heidle78 v2.11.1 trace) — flip the presence check
        # to accept EITHER source so cars on the newer firmware no longer
        # report a false-positive "sub-job absent" failure even when the
        # parser actually populated door_locked / doors_individual fine.
        if isinstance(mycar, BaseException) and isinstance(status, BaseException):
            _note("door_lock", mycar)
        else:
            mycar_has = (
                isinstance(mycar, dict)
                and isinstance(
                    self._val(mycar, "access", "accessStatus", "value"), dict,
                )
            )
            status_has = (
                isinstance(status, dict)
                and isinstance(self._val(status, "doors"), dict)
            )
            self._note_parser_job(
                "door_lock", present=(mycar_has or status_has),
            )

        # ── Main vehicle data (mycar) ────────────────────────────────────────
        if isinstance(mycar, dict):
            measurements = v(mycar, "measurements") or {}
            d.odometer_km = drop_odometer_sentinel(v(measurements, "mileage", "value"))
            d.fuel_level = v(measurements, "fuelLevelStatus", "value", "currentFuelLevel_pct")
            d.battery_soc = v(measurements, "batteryStatus", "value", "currentSOC_pct")
            d.has_battery = d.battery_soc is not None

            # v2.8.1 #306 — user-selected preferred charging mode. The
            # OLA backend mirrors the brand-app setting under
            # ``mycar.services.charging.preferredChargeMode``. Known
            # enum values: "manual", "preferredChargingTimes",
            # "automaticUnlocked". Empty string means unset.
            pref_mode = drop_charge_sentinel(  # #923-sweep
                v(mycar, "services", "charging", "preferredChargeMode"))
            if isinstance(pref_mode, str) and pref_mode.strip():
                d.charging_preferred_mode = pref_mode

            # v2.8.1 #306 — area alarm event flag. Top-level
            # ``mycar.areaAlarm`` carries an event payload when the
            # vehicle has left a configured geofence. We expose the
            # boolean presence here; coordinator-side timestamp decay
            # to clear stale alarms after 15 minutes is in scope for
            # v2.8.2 (the harness for event-decay is not yet wired).
            area_alarm_block = v(mycar, "areaAlarm")
            if isinstance(area_alarm_block, dict) and area_alarm_block:
                d.area_alarm = True
            elif area_alarm_block is not None:
                d.area_alarm = False

            access = v(mycar, "access") or {}
            # v2.0.1 (#131 follow-up) — defensive parsing, see vw_eu.py
            # for the full rationale. Per-door + top-level fallbacks
            # below (lines ~265 + ~331) further refine the value.
            access_lock = v(access, "accessStatus", "value", "doorLockStatus")
            if isinstance(access_lock, str):
                d.doors_locked = access_lock.upper() == "LOCKED"

            # v2.2.0 Phase 2 PR #8/20 — Connect-subscription expiry.
            # ``mycar.services`` is a per-entitlement map (charging,
            # climatisation, windowHeating, etc.). Each entry MAY carry
            # an expiry timestamp under one of several key-name variants
            # (the OLA team has shipped 3 different spellings in 18 months
            # — pycupra commit 0f3b1c7 documents the rotation). We pick
            # the EARLIEST present expiry across all services so the user
            # sees "first to expire" (most-restrictive cap).
            #
            # Defensive: any malformed timestamp (non-ISO string, int,
            # None) is skipped silently. If no service has an expiry,
            # field stays None → phantom-protected sensor never created.
            services = v(mycar, "services")
            if isinstance(services, dict):
                earliest: str | None = None
                connected_services: list[dict[str, Any]] = []
                for svc_name, svc_data in services.items():
                    if not isinstance(svc_data, dict):
                        continue
                    # v4.7.11 (mirrors audi_connect_ha #854, merged 2026-09-14):
                    # collect a compact per-service {id, expires_at, status} row so
                    # a user sees WHICH connected service is expiring or errored,
                    # not just the earliest-wins aggregate below. Collected for
                    # EVERY service (entitled or not — an errored/lapsed service is
                    # exactly what a user wants to spot here), so it sits BEFORE the
                    # entitlement/expiry skips that guard the aggregate. Capped.
                    if len(connected_services) < _CONNECTED_SERVICES_CAP and isinstance(
                        svc_name, str
                    ) and svc_name:
                        _svc_status = svc_data.get("serviceStatus") or svc_data.get(
                            "status"
                        )
                        _svc_exp = (
                            svc_data.get("expirationDate")
                            or svc_data.get("validUntil")
                            or svc_data.get("expiresAt")
                        )
                        connected_services.append({
                            "id": svc_name,
                            "expires_at": (
                                _svc_exp if isinstance(_svc_exp, str) and _svc_exp
                                else None
                            ),
                            "status": _svc_status,
                        })
                    # v2.20.0 (#S6 license-bug parity) — only ENTITLED
                    # services count toward earliest-expiry. A lapsed
                    # service keeps its old expiry in the past; without
                    # this guard that stale date wins the earliest-wins
                    # race and shows negative "days remaining" even while
                    # a live subscription runs (Prash's S6 on the Audi
                    # side). OLA marks non-entitlement via serviceStatus
                    # (EXPIRED/MISSING/INACTIVE/…) and/or the boolean
                    # expirationDatePassed/Exhausted flags.
                    svc_status = svc_data.get("serviceStatus") or svc_data.get("status")
                    if (
                        isinstance(svc_status, str)
                        and svc_status.strip().upper() in _NON_ENTITLED_SERVICE_STATUS
                    ):
                        continue
                    if (
                        svc_data.get("expirationDatePassed") is True
                        or svc_data.get("expirationDateExhausted") is True
                    ):
                        continue
                    # Try the 3 known key-name variants in priority order
                    raw_expiry = (
                        svc_data.get("expirationDate")
                        or svc_data.get("validUntil")
                        or svc_data.get("expiresAt")
                    )
                    if not isinstance(raw_expiry, str) or not raw_expiry:
                        continue
                    # ISO 8601 strings sort lexicographically when
                    # they share the same format width (e.g. all
                    # "YYYY-MM-DDTHH:MM:SSZ" or all with offsets).
                    # earliest = min, so first iteration sets baseline.
                    if earliest is None or raw_expiry < earliest:
                        earliest = raw_expiry
                        _LOGGER.debug(
                            "subscription expiry candidate: service=%s "
                            "raw=%s (current earliest=%s)",
                            svc_name, raw_expiry, earliest,
                        )
                if earliest is not None:
                    d.subscription_expiry_at = earliest
                    # v2.2.0 Phase 2 PR #9/20 — companion boolean.
                    # Tri-state-preserving: only flip to True/False
                    # when we successfully parse a timestamp; on parse
                    # failure leave at None (don't false-alarm a user
                    # with perpetual entitlements just because our
                    # datetime parse choked on an unusual format).
                    #
                    # NB: uses the module-level ``datetime`` / ``timezone``
                    # imports (line 11). Inline ``from datetime import``
                    # shadows the module-level name as a function-local
                    # for the WHOLE ``get_status`` scope (Python lexer
                    # rule), causing UnboundLocalError on any prior
                    # reference inside the function.
                    try:
                        # Normalise trailing ``Z`` to ``+00:00`` for
                        # ``fromisoformat`` (Python 3.11+ accepts ``Z``
                        # natively but we keep this for older HA users).
                        exp_dt = datetime.fromisoformat(
                            earliest.replace("Z", "+00:00")
                        )
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                        now_utc = datetime.now(tz=timezone.utc)
                        d.subscription_active = exp_dt > now_utc
                        # v2.2.0 Phase 2 PR #11/20 — derived integer days
                        # remaining. Negative when expired (e.g. -3 means
                        # "expired 3 days ago"). Floor-divide so partial
                        # days don't inflate the count.
                        d.subscription_days_remaining = (
                            exp_dt - now_utc
                        ).days
                    except (ValueError, TypeError) as exc:
                        _LOGGER.debug(
                            "subscription_active: could not parse expiry "
                            "%s — leaving as None (raw_exc=%s)",
                            earliest, exc,
                        )
                # v4.7.11 — surface the per-service breakdown collected above
                # (only when at least one service carried a name).
                if connected_services:
                    d.connected_services = connected_services
                # Say how many named services the cap above left out.
                _listable = _named_service_count(services)
                if _listable > len(connected_services):
                    d.connected_services_omitted = _listable - len(connected_services)

            # v2.2.0 PR #18/20 (Scout #232 — matthias0304 2026-05-16) —
            # CUPRA PHEV companion to Skoda Scout #220. OLA mycar
            # ``engines.secondary`` is a 3-key block on PHEV variants
            # (Formentor PHEV, Leon e-Hybrid) mirroring the Skoda
            # ``driving-range.secondaryEngineRange`` shape. We reuse the
            # existing cross-brand ``secondary_engine_*`` fields from
            # PR #6 so phantom-protection gates + sensor descriptions
            # carry over automatically — zero new entities, zero new
            # translations needed.
            #
            # Observed shape (per matthias0304 scout + pycupra precedent):
            #   engines.secondary.{range, fuelLevel_pct, fuelType}
            #
            # Field-name variants tried defensively because OLA has
            # historically shipped multiple spellings before settling.
            engines = v(mycar, "engines")
            if isinstance(engines, dict):
                secondary = v(engines, "secondary")
                if isinstance(secondary, dict):
                    # Range — Skoda uses ``distanceInKm``, OLA observed
                    # variants: ``range``, ``rangeInKm``, ``distanceInKm``.
                    sec_range = (
                        secondary.get("range")
                        or secondary.get("rangeInKm")
                        or secondary.get("distanceInKm")
                    )
                    if isinstance(sec_range, (int, float)):
                        d.secondary_engine_range_km = int(sec_range)
                    # Engine type — Skoda uses ``engineType``, OLA observed
                    # ``fuelType`` (per pycupra Formentor PHEV dump).
                    sec_type = (
                        secondary.get("fuelType")
                        or secondary.get("engineType")
                    )
                    if isinstance(sec_type, str) and sec_type:
                        d.secondary_engine_type = sec_type
                    # Fuel level % — Skoda uses ``currentFuelLevelInPercent``,
                    # OLA observed ``fuelLevel_pct``.
                    sec_fuel = (
                        secondary.get("fuelLevel_pct")
                        or secondary.get("currentFuelLevelInPercent")
                    )
                    if isinstance(sec_fuel, (int, float)):
                        d.secondary_engine_fuel_level_pct = int(sec_fuel)

                # v2.2.0 Phase 7 PR #3 — parse the engines.primary block.
                # Silenced via wildcard since v1.16.1 but never read.
                # 3 known keys per r1150gs scout #122 + pycupra references:
                # `fuelType`, `tankCapacity`, `range` (last one redundant
                # with the separate `ranges` block — skip).
                #
                # Same defensive multi-variant lookup as the secondary
                # block (Scout #232 / PR #18) — OLA has historically
                # shipped alternative spellings for the same semantic.
                primary = v(engines, "primary")
                if isinstance(primary, dict):
                    primary_type = (
                        primary.get("fuelType")
                        or primary.get("engineType")
                    )
                    if isinstance(primary_type, str) and primary_type:
                        d.primary_engine_type = primary_type
                    tank_cap = (
                        primary.get("tankCapacity")
                        or primary.get("tankCapacityInLiters")
                        or primary.get("tankSize")
                    )
                    if isinstance(tank_cap, (int, float)) and tank_cap > 0:
                        d.fuel_tank_capacity_liters = int(tank_cap)
                    # v2.8.1 #306 — primary engine residual range. Mirror
                    # of the secondary_engine_range_km field that has
                    # existed since v1.26.0 / Scout #232. Same field-name
                    # variants tried defensively.
                    prim_range = (
                        primary.get("range")
                        or primary.get("rangeInKm")
                        or primary.get("distanceInKm")
                    )
                    if isinstance(prim_range, (int, float)):
                        d.primary_engine_range_km = int(prim_range)
                    # v2.8.1 #306 — CNG tank level. Primary engine entry
                    # carries levelPct for CNG vehicles (Mii Ecofuel,
                    # Leon TGI). For PHEV-CNG dual-fuel the secondary
                    # block carries it instead; the secondary branch
                    # above already populated fuel_level_pct from the
                    # same field if applicable.
                    if (primary_type or "").lower() == "cng":
                        level = primary.get("levelPct") or primary.get("level_pct")
                        if isinstance(level, (int, float)):
                            d.cng_level_pct = int(level)
                        if isinstance(prim_range, (int, float)):
                            d.cng_range_km = int(prim_range)
                # v2.8.1 #306 — same CNG check on secondary block (some
                # PHEV-CNG dual-fuel SEAT vehicles ship CNG on secondary).
                secondary_check = v(engines, "secondary")
                if isinstance(secondary_check, dict):
                    sec_type_check = (
                        secondary_check.get("fuelType")
                        or secondary_check.get("engineType") or ""
                    )
                    if sec_type_check.lower() == "cng":
                        sec_level = (
                            secondary_check.get("levelPct")
                            or secondary_check.get("level_pct")
                            or secondary_check.get("fuelLevel_pct")
                        )
                        if isinstance(sec_level, (int, float)):
                            d.cng_level_pct = int(sec_level)
                        sec_range_check = (
                            secondary_check.get("range")
                            or secondary_check.get("rangeInKm")
                            or secondary_check.get("distanceInKm")
                        )
                        if isinstance(sec_range_check, (int, float)):
                            d.cng_range_km = int(sec_range_check)

        # ── Ranges ───────────────────────────────────────────────────────────
        # v2.5.3 (#306) — widened field-name coverage. PyCupra-style
        # alternatives observed across firmware generations: ``electricRange``
        # vs ``electricRangeInKm`` vs ``primaryEngineRange.remainingRangeInKm``;
        # ``gasolineRange``/``dieselRange`` vs ``combustionRangeInKm``;
        # ``totalRange`` vs ``totalRangeInKm``. First non-None wins.
        if isinstance(ranges, dict):
            electric = first_not_none(
                v(ranges, "electricRange"),
                v(ranges, "electricRangeInKm"),  # v2.5.3
                v(ranges, "primaryEngineRange", "remainingRangeInKm"),  # v2.5.3
            )
            combustion = first_not_none(
                v(ranges, "gasolineRange"),
                v(ranges, "dieselRange"),
                v(ranges, "combustionRangeInKm"),  # v2.5.3
                v(ranges, "secondaryEngineRange", "remainingRangeInKm"),  # v2.5.3
            )
            d.range_km = first_not_none(
                electric,
                combustion,
                v(ranges, "totalRange"),
                v(ranges, "totalRangeInKm"),  # v2.5.3
            )
            d.has_combustion = combustion is not None
            d.adblue_range_km = first_not_none(
                v(ranges, "adBlueRange"),
                v(ranges, "adBlueRangeInKm"),  # v2.5.3
            )

        # ── Detailed vehicle status (doors, windows, trunk) ──────────────────
        # OLA `/v2/vehicles/{vin}/status` for SEAT/CUPRA returns a structured
        # tree, NOT the flat ``doorsOpenedCount`` shape that CARIAD BFF uses.
        # The real shape (verified against `upstream/pycupra/vehicle.py` lines
        # ~3100–3325, the pycupra dashboard reads identical paths):
        #
        #   status:
        #     doors:
        #       frontLeft:  { locked: bool, open: bool }
        #       frontRight: { locked: bool, open: bool }
        #       rearLeft:   { locked: bool, open: bool }
        #       rearRight:  { locked: bool, open: bool }
        #     windows:
        #       frontLeft:  "closed" | "open"      # string state
        #       frontRight: "closed" | "open"
        #       rearLeft:   "closed" | "open"
        #       rearRight:  "closed" | "open"
        #       sunroof:    "closed" | "open"      # sometimes here, sometimes top-level
        #     trunk:   { open: bool, locked?: bool }
        #     hood:    { open: bool }              # newer firmware
        #     sunroof: "closed" | "open"           # legacy/alternative position
        #
        # Pre-v1.8.9 used CARIAD-BFF flat keys (``doorsOpenedCount``,
        # ``doorClosedLeftFront`` etc.) which do not exist on OLA — so for
        # CUPRA Born / Formentor / Tavascan the door, window, trunk, hood
        # and sunroof entities silently never populated. Fix verified via
        # pycupra source — the legacy-flat fallback below stays in place
        # for the rare model that sends the older shape.
        if isinstance(status, dict):
            access_s = v(status, "access") or status
            doors_obj = v(status, "doors") or {}
            windows_obj = v(status, "windows") or {}
            trunk_obj = v(status, "trunk") or {}
            hood_obj = v(status, "hood") or {}

            # v2.8.1 #306 — parking light flag. OLA exposes the top-level
            # ``status.lights`` enum ("on" / "off") on Born + Mii firmware.
            # Some newer firmware ships it under
            # ``status.lights.parkingLightState`` instead.
            lights_raw = v(status, "lights")
            if isinstance(lights_raw, str):
                d.parking_light = lights_raw.lower() == "on"
            elif isinstance(lights_raw, dict):
                pl_state = lights_raw.get("parkingLightState")
                if isinstance(pl_state, str):
                    d.parking_light = pl_state.lower() == "on"

            # Per-door (locked + open). Aggregate ``doors_open`` and
            # ``doors_locked`` are derived once we have the dict.
            door_individual: dict[str, bool] = {}
            for pos in ("frontLeft", "frontRight", "rearLeft", "rearRight"):
                door = v(doors_obj, pos) or {}
                if not door:
                    continue
                # ``open`` may be bool or "open"/"closed" string — normalise.
                # v2.23.2 — store True == OPEN to match the project-wide
                # doors_individual convention (VW EU stores `status == "open"`,
                # and BinarySensorDeviceClass.DOOR treats True as "open"). The
                # old code stored `is_closed` here, which inverted every SEAT /
                # CUPRA per-door binary sensor (a closed door showed as open).
                open_raw = door.get("open")
                if isinstance(open_raw, bool):
                    is_open = open_raw
                elif isinstance(open_raw, str):
                    is_open = open_raw.lower() == "open"
                else:
                    is_open = None
                if is_open is not None:
                    door_individual[pos] = is_open
            if door_individual:
                d.doors_individual = door_individual
                d.doors_open = any(door_individual.values())
                # ``doors_locked`` is True only when every position reports
                # locked=True. If any position doesn't report (None),
                # fall back to the access endpoint or stay False.
                locked_states = []
                for pos in ("frontLeft", "frontRight", "rearLeft", "rearRight"):
                    door = v(doors_obj, pos) or {}
                    locked = door.get("locked")
                    if locked is not None:
                        locked_states.append(bool(locked))
                if locked_states:
                    d.doors_locked = all(locked_states)

            # Per-window (string-state). New ``windows_individual`` dict
            # mirrors ``doors_individual`` so binary sensors can expose
            # one entity per window.
            window_individual: dict[str, bool] = {}
            for pos in ("frontLeft", "frontRight", "rearLeft", "rearRight"):
                wstate = v(windows_obj, pos)
                if isinstance(wstate, str):
                    window_individual[pos] = wstate.lower() == "closed"
                elif isinstance(wstate, bool):
                    # Some firmware returns bool. Convention: True == closed.
                    window_individual[pos] = wstate
            if window_individual:
                d.windows_individual = window_individual
                d.windows_open = any(not closed for closed in window_individual.values())

            # Trunk + hood — both as nested {open, locked}. Sunroof can be
            # at status.sunroof OR status.windows.sunroof (pycupra checks
            # both due to firmware variance).
            if trunk_obj:
                trunk_open = trunk_obj.get("open")
                if trunk_open is not None:
                    d.trunk_open = bool(trunk_open) if isinstance(trunk_open, bool) else trunk_open == "open"
                trunk_locked = trunk_obj.get("locked")
                if trunk_locked is not None:
                    d.trunk_locked = bool(trunk_locked)
            if hood_obj:
                hood_open = hood_obj.get("open")
                if hood_open is not None:
                    d.hood_open = bool(hood_open) if isinstance(hood_open, bool) else hood_open == "open"
            # Sunroof can be at three different positions depending on
            # firmware/model. Issue #5 (CC-seatcupra) confirms ``sunRoof``
            # (camelCase with capital R) as a top-level field on Seat Leon
            # KL — verified live. pycupra checks both ``sunroof`` and
            # ``windows.sunroof`` due to firmware variance. Accept all three.
            sunroof_state = (
                v(status, "sunRoof")                # CC-seatcupra #5 — verified
                or v(status, "sunroof")              # pycupra path
                or v(windows_obj, "sunroof")         # pycupra alternative
            )
            if isinstance(sunroof_state, str):
                d.sunroof_open = sunroof_state.lower() == "open"
            elif isinstance(sunroof_state, bool):
                d.sunroof_open = sunroof_state

            # Engine state — top-level field on OLA `/v2/vehicles/{vin}/status`.
            # CC-seatcupra issue #50 reports ``engine: 'on' | 'off'`` from
            # multiple users (Seat Leon KL, Cupra Born). When 'on' the car
            # is being driven; this is the only reliable signal for driving
            # state because the official ``vehicle.state`` field stays at
            # ``parked`` for many users (CC-seatcupra issue #18).
            engine_state = v(status, "engine")
            if isinstance(engine_state, str):
                d.is_driving = engine_state.lower() == "on"
                if d.is_driving:
                    d.vehicle_state = "DRIVING"

            # v1.10.2 (#53 Gerhard's Born Live-Dump 2026-04-30) — newer
            # OLA firmware ships flat top-level overall fields ALONGSIDE
            # the structured `doors`/`windows`/etc. tree. Use them as a
            # backstop when the structured tree didn't yield a value:
            #   status.locked        : true/false (overall door-locked)
            #   status.lights        : "off" / "on" (vehicle lights state)
            #   status.hood.locked   : "false"/"true" string
            top_locked = v(status, "locked")
            if isinstance(top_locked, bool):
                # v2.0.1 (#131 follow-up): always honour an explicit
                # top-level boolean. Pre-v2.0.1 used ``and not
                # d.doors_locked`` which shadowed the top-level signal
                # whenever the access-block already set False — but
                # access-block-False during a parser miss meant we'd
                # incorrectly skip the more authoritative top-level
                # signal. Now: explicit bool always wins.
                d.doors_locked = top_locked
            top_hood_locked = v(status, "hood", "locked")
            if isinstance(top_hood_locked, str) and d.hood_open is None:
                # hood.locked is the inverse of hood.open — only set if
                # we don't already have an explicit hood.open value.
                d.hood_open = top_hood_locked.lower() == "false"

            # ── Legacy CARIAD-BFF-style flat fallback ────────────────────
            # If the new structured paths produced nothing (older firmware,
            # corrupted response, or a future OLA API change) fall back to
            # the pre-v1.8.9 flat shape. Defensive only — should not fire
            # for any current SEAT/CUPRA model verified against pycupra.
            if not door_individual and not window_individual:
                d.doors_open = v(access_s, "doorsOpenedCount", default=0) > 0
                d.windows_open = v(access_s, "windowsOpenedCount", default=0) > 0
                if d.trunk_open is None:
                    d.trunk_open = v(access_s, "trunk") == "OPEN" or v(access_s, "trunkOpen") is True
                if d.trunk_locked is None:
                    d.trunk_locked = v(access_s, "trunkLocked") is True or v(access_s, "trunkStatus") == "LOCKED"
                if d.hood_open is None:
                    d.hood_open = v(access_s, "hood") == "OPEN" or v(access_s, "hoodOpen") is True
                if d.sunroof_open is None:
                    d.sunroof_open = v(access_s, "sunroof") == "OPEN" or v(access_s, "sunroofOpen") is True

                doors_legacy: dict[str, bool] = {}
                for key in ("doorClosedLeftFront", "doorClosedRightFront",
                            "doorClosedLeftBack", "doorClosedRightBack"):
                    val = v(access_s, key)
                    if val is not None:
                        door_id = (key.replace("doorClosed", "")
                                   .replace("LeftFront", "frontLeft")
                                   .replace("RightFront", "frontRight")
                                   .replace("LeftBack", "rearLeft")
                                   .replace("RightBack", "rearRight"))
                        # The source field is named "doorClosed*", so True here
                        # means the door IS closed — but ``doors_individual``
                        # stores True == OPEN (v2.23.2, see the main path
                        # above), so the value has to be inverted on the way in.
                        # This dormant legacy path kept the pre-v2.23.2
                        # convention and was missed by that flip.
                        doors_legacy[door_id] = not bool(val)
                if doors_legacy:
                    d.doors_individual = doors_legacy

        # ── Charging status ──────────────────────────────────────────────────
        # OLA charging endpoint field-name variance. Path order is now
        # **real-world response first, legacy guesses last** (v1.8.9
        # methodology fix): the older paths in this file were inferred
        # from CARIAD-BFF / pycupra back when we had no live OLA dump.
        # Now that we have a verified live CUPRA Born response from
        # `upstream/cc-seatcupra` issue #109
        # (user "Rainer", 2026-03-27 — same OLA host, same brand),
        # those field names are known good and must be tried first so a
        # vehicle that returns BOTH shapes doesn't accidentally pick a
        # zero from a legacy field.
        #
        # /v1/vehicles/{vin}/charging — observed shapes:
        #   Real-world (Rainer #109 shape B):
        #     {"state": "notReadyForCharging", "chargedPowerInKw": 0.0,
        #      "remainingTimeInMinutes": 0, "type": "invalid", "mode": "manual"}
        #   Real-world (Rainer #109 shape A — same endpoint, alt firmware):
        #     {"status": "NotReadyForCharging", "currentPct": 43,
        #      "remainingTime": 0, "chargeMode": "manual",
        #      "preferredChargeMode": "manual", "active": false}
        #   Legacy (pre-v1.8.9 inferred, kept as defensive fallback):
        #     {"chargingState": ..., "chargePowerInKw": ...,
        #      "remainingTimeToFullyChargedInMinutes": ..., "chargeType": ...}
        if isinstance(charge_status, dict):
            bat = v(charge_status, "battery") or charge_status
            if d.battery_soc is None:
                # v1.10.2 (#53 — Gerhard's Born Live-Dump 2026-04-30):
                # newer OLA firmware ships ``battery.currentSocPercentage``
                # (camelCase, no underscores). Ranks first because Born
                # users on 2026+ firmware would otherwise see no SoC at
                # all — Rainer's #109 dump (used as v1.8.9 reference)
                # was already on a firmware that's been superseded.
                d.battery_soc = first_not_none(
                    v(bat, "currentSocPercentage"),  # Born 2026 firmware (#53)
                    v(charge_status, "currentPct"),  # Rainer #109 shape A — verified
                    v(bat, "stateOfChargeInPercent"),
                    v(bat, "currentSOC_pct"),
                )
                d.has_battery = d.battery_soc is not None

            # v2.5.9 (#331 matthias0304 + #332 ColinSainsbury — TWO CUPRA
            # Scout-Reports converging 2026-05-29). OLA backend now ships
            # ``battery.chargeEnergyInKwh`` — lifetime cumulative charge
            # energy delivered (kWh). Mirrors Skoda's
            # ``total_charged_energy_kwh`` (per #35 / v1.15.0) so the
            # cross-brand `sensor.total_charged_energy_kwh` Just Works.
            # Phantom-protected: only sets the field when the API returns
            # a non-None numeric value, so vehicles without this field
            # show no entity at all (HACS / SoC-pessimist owners stay
            # clean).
            # v2.11.0 (pycupra source-verified): chargeEnergyInKwh lives
            # at `charging.status.battery.chargeEnergyInKwh` on Born MY24+
            # (pycupra reads `charging.status.battery.chargeEnergyInKwh`
            # canonical). Pre-v2.11.0 we read `charging.battery.*` direct
            # and missed it on newer firmwares.
            status_bat = (
                v(charge_status, "status", "battery") or {}
            )
            charge_energy = (
                v(bat, "chargeEnergyInKwh")
                or v(status_bat, "chargeEnergyInKwh")
            )
            if isinstance(charge_energy, (int, float)) and charge_energy >= 0:
                d.total_charged_energy_kwh = float(charge_energy)

            # v1.10.2 (#53 Gerhard) — ``battery.estimatedRangeInKm`` is the
            # new short field. Only sets ``range_km`` if not already set
            # by the dedicated ranges endpoint (which we prefer when
            # available since it splits electric vs. combustion).
            if d.range_km is None:
                est_range = v(bat, "estimatedRangeInKm")
                est_int = safe_int(est_range)
                if est_int is not None:
                    d.range_km = est_int
                    if d.electric_range_km is None:
                        d.electric_range_km = est_int

            # v2.11.0 (#392 pycupra source-verified): the canonical
            # path is `charging.status.charging.*` on Born MY24+. Our
            # pre-v2.11.0 code only tried `charging.charging.*` (direct
            # nest) or top-level - silently returning None on firmwares
            # that wrap the block under `.status.` (which pycupra
            # confirms is current shape).
            chg = (
                v(charge_status, "status", "charging")
                or v(charge_status, "charging")
                or charge_status
            )
            d.charging_state = (
                v(chg, "state")             # Rainer #109 shape B — verified
                or v(chg, "status")         # Rainer #109 shape A — verified
                or v(chg, "chargingState")  # Legacy — inferred pre-v1.8.9
            )
            # Charging-state values are camelCase or PascalCase depending on
            # firmware; treat case-insensitively. v1.10.2 (#53 Gerhard):
            # newer Born firmware ships purely lowercase camelCase like
            # ``"notReadyForCharging"``, ``"readyForCharging"``,
            # ``"charging"`` — the case-insensitive comparison already
            # covers it but we explicitly document the lowercase pattern.
            d.is_charging = (
                isinstance(d.charging_state, str)
                and d.charging_state.lower() == "charging"
            )
            d.charging_power_kw = first_not_none(
                v(chg, "chargedPowerInKw"),  # Rainer #109 shape B — verified
                v(chg, "chargePowerInKw"),  # Legacy
                v(chg, "chargePower_kW"),  # Legacy
            )
            d.charging_rate_kmh = first_not_none(
                v(chg, "chargeRateInKmPerHour"),  # Rainer #109 shape A
                v(chg, "chargeRate_kmph"),  # Legacy CARIAD path
                v(chg, "rateInKmph"),  # v2.0.1 Scout #192 — Cupra Born MY26 ships this on the OLA charging endpoint
            )
            remaining = (
                v(chg, "remainingTimeInMinutes")  # Rainer #109 shape B — verified
                or v(chg, "remainingTime")        # Rainer #109 shape A — verified
                or v(chg, "remainingTimeToFullyChargedInMinutes")  # Legacy
                or v(chg, "remainingChargingTime")                  # Legacy
            )
            # v1.10.1 (#58) — safe_int. Multiple OLA firmwares ship the
            # remaining-time field as a stringified decimal occasionally;
            # bare int() crashed the entire status parse pre-1.10.1.
            remaining_int = safe_int(remaining)
            if remaining_int:
                d.charge_complete_eta = datetime.now(tz=timezone.utc) + timedelta(minutes=remaining_int)
            # v3.0.2 (#1104) — screen the no-reading sentinel per spelling, not
            # once at the end: a sentinel in the first slot used to win the
            # ``or`` chain outright and hide a real value in a legacy spelling.
            d.charging_type = first_not_none(
                drop_charge_sentinel(v(chg, "type")),  # Rainer #109 shape B
                drop_charge_sentinel(v(chg, "chargeType")),  # Legacy
                drop_charge_sentinel(v(chg, "chargingType")),  # Legacy
            )

            plug = v(charge_status, "plug") or {}
            # v1.10.2 (#53 Gerhard's Born Live-Dump) — newer OLA firmware
            # uses short field names ``plug.connection`` and ``plug.lock``
            # plus lowercase enum values ("connected"/"disconnected",
            # "locked"/"unlocked"). The previous parser only knew
            # ``plug.connectionState=="CONNECTED"`` shape — Born owners
            # on 2026 firmware saw plug_connected=False even with cable
            # plugged in. Read all three field-name variants and compare
            # case-insensitively against both casings.
            plug_state_raw = (
                v(plug, "connection")          # Born 2026 firmware (#53)
                or v(plug, "connectionState")     # Rainer #109 shape
                or v(plug, "plugConnectionState")  # Legacy CARIAD
            )
            d.plug_state = plug_state_raw
            d.plug_connected = (
                isinstance(plug_state_raw, str)
                and plug_state_raw.lower() == "connected"
            )
            plug_lock_raw = (
                v(plug, "lock")                # Born 2026 firmware (#53)
                or v(plug, "lockState")           # Rainer #109 shape
                or v(plug, "plugLockState")        # Legacy CARIAD
            )
            ext_power = v(plug, "externalPower")
            # v2.0.1 (#131 follow-up) — only assign when at least one of
            # the two source fields is present. Pre-v2.0.1 always
            # assigned False when both were missing, masking a real
            # "still locked, can't unplug yet" state during parser miss.
            if isinstance(plug_lock_raw, str) or isinstance(ext_power, str):
                d.connector_locked = (
                    isinstance(plug_lock_raw, str)
                    and plug_lock_raw.lower() == "locked"
                ) or (
                    isinstance(ext_power, str) and ext_power.upper() == "READY"
                )

            # v2.8.1 #306 — external power availability bool. Distinct
            # from ``plug_connected`` (cable present): this signals
            # whether the wallbox / charger is actually feeding power
            # through the cable. "available" = station is energising.
            if isinstance(ext_power, str):
                d.external_power = ext_power.lower() in (
                    "available", "ready", "stationokay",
                )

            # v2.8.1 #306 — energy-flow direction. OLA exposes a
            # composite ``charging.status.state`` enum (idle / charging /
            # discharging / V2L_active / ...). Aggregate to a bool that
            # answers "is the battery currently exchanging energy".
            flow_state = v(chg, "state") or v(charge_status, "state")
            if isinstance(flow_state, str):
                d.energy_flow = flow_state.lower() in (
                    "charging", "discharging", "v2l_active",
                    "preconditioning",
                )

        # v2.8.1 #306 — battery-care mode flag. OLA ships this under
        # /v1/charging/info under chargingCareSettings on Born MY24+
        # firmware. Absent on older firmware where the value is always
        # False, so default to None when the key is missing so the
        # sensor's phantom gate hides it.
        if isinstance(charge_info, dict):
            care_block = (
                v(charge_info, "chargingCareSettings")
                or v(charge_info, "settings", "chargingCareSettings")
            )
            if isinstance(care_block, dict):
                care_mode = care_block.get("batteryCareMode")
                if isinstance(care_mode, bool):
                    d.battery_care = care_mode

        # ── Charging info (settings) ─────────────────────────────────────────
        # OLA `/v2/vehicles/{vin}/charging/settings` field variance.
        # Real-world (Rainer #109): {"targetSoc_pct": 80, "maxChargeCurrentAC":
        # "maximum", "autoUnlockPlugWhenCharged": "off" | "on" | "permanent"}.
        # The "permanent" value is documented in issue #51 and means the
        # connector unlocks at any SoC, not just at full charge — so
        # ``auto_unlock_charge`` is True for both "on" and "permanent".
        if isinstance(charge_info, dict):
            # v2.10.12 (#392 pycupra source-verified) — these values live
            # nested under ``settings`` on /v1/charging/info. pycupra
            # (vehicle.py 3052-3072 + 3447-3454) reads:
            #   settings.targetSoc                    (no _pct suffix)
            #   settings.maxChargeCurrentAcInAmperes  (integer amps, primary)
            #   settings.maxChargeCurrentAc           (enum reduced|maximum, fallback)
            # Our pre-v2.10.12 top-level lookup hit nothing on most
            # CUPRA/SEAT firmwares. Try the nested path first, fall
            # back to legacy top-level for older shapes.
            settings = v(charge_info, "settings") or {}
            d.target_soc = first_not_none(
                (settings.get("targetSoc") if isinstance(settings, dict) else None),
                v(charge_info, "targetSoc_pct"),
                v(charge_info, "targetSOC_pct"),
                v(charge_info, "targetStateOfChargeInPercent"),
            )
            # v2.11.1 hotfix (#392 heidle78 v2.11.0 regression): the OLA
            # API returns `settings.maxChargeCurrentAc` as an enum string
            # ("maximum" / "reduced") on Formentor PHEV MJ22-23 firmware,
            # NOT as an integer amperage. HA sensor.max_charge_current
            # is device_class=current unit=A numeric so the raw enum
            # blew up entity rendering with ValueError. Now: prefer the
            # explicit integer field first, fall through to enum->amp
            # mapping verified by zackcornelius's VW NA APK decompile
            # (maximum/max -> 32 A, reduced/min/minimum -> 10 A).
            max_charge_raw = None
            if isinstance(settings, dict):
                max_charge_raw = (
                    settings.get("maxChargeCurrentAcInAmperes")
                    or settings.get("maxChargeCurrentAc")
                )
            if max_charge_raw is None:
                max_charge_raw = (
                    v(charge_info, "maxChargeCurrentAC")
                    or v(charge_info, "maxChargeCurrent")
                )
            if isinstance(max_charge_raw, (int, float)):
                d.max_charge_current = float(max_charge_raw)
            elif isinstance(max_charge_raw, str):
                _ENUM_TO_AMP = {
                    "maximum": 32.0, "max": 32.0,
                    "reduced": 10.0, "min": 10.0, "minimum": 10.0,
                }
                normalized = _ENUM_TO_AMP.get(max_charge_raw.lower())
                if normalized is not None:
                    d.max_charge_current = normalized
            # v2.11.0 (pycupra source-verified): min_soc lives at
            # `settings.minBatteryStateOfChargeInPercent` on /v1/charging/info.
            # Pre-v2.11.0 we never read it - sensor stayed null on every car.
            if isinstance(settings, dict):
                min_soc_raw = settings.get("minBatteryStateOfChargeInPercent")
                if isinstance(min_soc_raw, (int, float)):
                    d.min_soc = int(min_soc_raw)
            auto_raw = (
                (settings.get("autoUnlockPlugWhenCharged")
                 if isinstance(settings, dict) else None)
                or v(charge_info, "autoUnlockPlugWhenCharged")
            )
            auto_str = auto_raw.lower() if isinstance(auto_raw, str) else None
            d.auto_unlock_charge = (
                # #51: "permanent" is also "yes, unlock". Only "off"/None means no.
                auto_str in ("on", "permanent")
                or (settings.get("autoUnlockPlugWhenChargedAC") is True
                    if isinstance(settings, dict) else False)
                or v(charge_info, "autoUnlockPlugWhenChargedAC") is True
            )

        # ── Climate ──────────────────────────────────────────────────────────
        # CC-seatcupra issue #21 + #8 documented that ``climatisationTrigger``
        # can return ``"unsupported"`` on older Born firmware; pre-v1.8.9
        # treated this state as if the climate was off (since it didn't
        # match "off"/"on" exactly), which still happened to be correct,
        # but a bool ``is_climate_supported`` would let entity platforms
        # hide controls cleanly. For v1.8.9 we keep ``climatisation_active``
        # behaviour stable and just ensure ``"off"``, ``"OFF"``,
        # ``"unsupported"``, and any ``None`` all evaluate to False.
        if isinstance(climate, dict):
            # v2.11.4 (#411 heidle78 scout) — new climatisation response
            # shape from /v1/.../climatisation/status moves the state
            # sub-block under ``climatisationStatus`` and the window-heating
            # sub-block under ``windowHeatingStatus``. Fall back to
            # legacy ``status`` wrapper and to the bare root for older
            # firmwares.
            cs = (
                v(climate, "climatisationStatus")
                or v(climate, "status")
                or climate
            )
            whs = v(climate, "windowHeatingStatus") or cs
            d.climatisation_state = v(cs, "climatisationState") or v(cs, "state")
            _inactive_states = (None, "OFF", "off", "Off", "unsupported")
            d.climatisation_active = d.climatisation_state not in _inactive_states
            d.target_temperature = v(climate, "settings", "targetTemperature_K")
            # v1.24.2 (audit): safe_float for Kelvin → Celsius
            target_k = safe_float(d.target_temperature)
            if target_k is not None:
                d.target_temperature = round(target_k - 273.15, 1)
            if not d.target_temperature:
                # `targetTemperatureCelsius` (no "In") is the Rainer #109
                # Live-response variant; `targetTemperatureInCelsius` is the
                # newer settings-endpoint variant. Try both.
                d.target_temperature = (
                    v(climate, "settings", "targetTemperatureInCelsius")
                    or v(cs, "targetTemperatureCelsius")  # Rainer #109
                )
            # v2.11.0 (pycupra source-verified): climate_remaining_time_min
            # is in the climate payload at `.status.remainingClimatisationTime_min`,
            # we just never read it. Pycupra's `climatisation_time_left`
            # property reads this same key.
            rem_climate = v(cs, "remainingClimatisationTime_min")
            rem_climate_int = safe_int(rem_climate)
            if rem_climate_int is not None:
                d.climate_remaining_time_min = rem_climate_int
                # Derived `climate_ready_at` so HA can show a clock.
                from datetime import datetime as _dt, timedelta as _td  # noqa: PLC0415
                d.climate_ready_at = (
                    _dt.now(tz=timezone.utc) + _td(minutes=rem_climate_int)
                ).isoformat()
            d.outside_temp = v(cs, "outsideTemperature")
            # v1.24.2 (audit): safe_float defensive coerce for Kelvin → Celsius.
            # > 100 heuristic distinguishes Kelvin (Skoda/CUPRA returns ~280-310 K)
            # from already-converted Celsius values.
            outside = safe_float(d.outside_temp)
            if outside is not None and outside > 100:
                d.outside_temp = round(outside - 273.15, 1)
            # v2.11.4 — prefer windowHeatingStatus sub-block when present
            # (#411 heidle78 scout). Falls back to legacy in-status path.
            d.window_heating_front = (
                v(whs, "windowHeatingStateFront")
                or v(cs, "windowHeatingStateFront")
            ) == "ON"
            d.window_heating_back = (
                v(whs, "windowHeatingStateRear")
                or v(cs, "windowHeatingStateRear")
            ) == "ON"
            # v2.8.1 #306 — seat heating overall aggregate. OLA ships
            # ``airConditioning.seatHeatingSupport`` as a dict keyed by
            # seat position (frontLeft, frontRight, ...). Any seat in
            # ``"on"`` state flips the aggregate True.
            seat_block = v(climate, "seatHeatingSupport") or v(cs, "seatHeatingStatus")
            if isinstance(seat_block, dict):
                for entry in seat_block.values():
                    state = entry if isinstance(entry, str) else (
                        entry.get("state") if isinstance(entry, dict) else None
                    )
                    if isinstance(state, str) and state.lower() == "on":
                        d.seat_heating = True
                        break
                else:
                    d.seat_heating = False
            elif isinstance(seat_block, list):
                d.seat_heating = any(
                    isinstance(e, dict) and str(e.get("state", "")).lower() == "on"
                    for e in seat_block
                )

        # ── Parking ──────────────────────────────────────────────────────────
        # v2.0.0 (#53 follow-up to v1.27.1): defensive `data` envelope unwrap.
        # Cariad-BFF returns `{"data": {"lat": ..., "lon": ...}}`; OLA backend
        # may follow the same convention (some OLA versions wrap, some don't).
        # Without unwrap, `parking.get("lat")` returned None silently → no GPS
        # → command_flash always failed our pre-validation. Now unwraps `data`
        # transparently with fallback to top-level for backwards compat.
        if isinstance(parking, dict):
            _maybe_data = parking.get("data")
            parking_data: dict[str, Any] = _maybe_data if isinstance(_maybe_data, dict) else parking
            d.latitude = v(parking_data, "lat")
            d.longitude = v(parking_data, "lon")
            # v1.25.0 PR-A — Cross-brand parity: parking_address from
            # OLA backend if present (Skoda has it via mysmob since
            # v1.20.0). Tries common field names defensively. Saves
            # an HA reverse-geocoding round-trip when the backend
            # already supplied it.
            addr = (
                v(parking_data, "address", "formattedAddress")
                or v(parking_data, "formattedAddress")
                or v(parking_data, "address")
            )
            if isinstance(addr, str) and addr:
                d.parking_address = addr

            # v2.4.1 — Scout Policy Compliance Audit T1: parking map
            # renders. OLA's parkingposition endpoint includes Google-
            # Maps-style URLs (dark + light theme) of the parking
            # location. Useful for Lovelace cards that want to show a
            # static map without hitting Google Maps API directly.
            maps_data = v(parking_data, "maps") or {}
            if isinstance(maps_data, dict):
                dark = maps_data.get("darkMapUrl")
                light = maps_data.get("lightMapUrl")
                if isinstance(dark, str) and dark:
                    d.parking_map_url_dark = dark
                if isinstance(light, str) and light:
                    d.parking_map_url_light = light

        # ── Maintenance ──────────────────────────────────────────────────────
        # v2.5.3 (#306) — widened field-name coverage. PyCupra ports show
        # the OLA backend has shipped at least 3 naming conventions for
        # the same field across firmware generations. Order: snake_case →
        # camelCase → ``*InKm``/``*InDays`` (myskoda-style). First non-None
        # wins, so newer responses fall through cleanly.
        if isinstance(maintenance, dict):
            d.service_km = first_not_none(
                v(maintenance, "inspectionDue_km"),
                v(maintenance, "distanceToInspection"),
                v(maintenance, "inspectionDueInKm"),  # v2.5.3
                v(maintenance, "mileageRemainingForInspection"),  # v2.5.3 (Leon FR-KL variant)
            )
            d.service_due_at = first_not_none(
                v(maintenance, "inspectionDue_days"),
                v(maintenance, "daysToInspection"),
                v(maintenance, "inspectionDueInDays"),  # v2.5.3
                v(maintenance, "timeRemainingForInspection"),  # v2.5.3
            )
            d.oil_service_km = first_not_none(
                v(maintenance, "oilServiceDue_km"),
                v(maintenance, "distanceToOilChange"),
                v(maintenance, "oilServiceDueInKm"),  # v2.5.3
                v(maintenance, "mileageRemainingForOilService"),  # v2.5.3
            )
            d.oil_service_at = first_not_none(
                v(maintenance, "oilServiceDue_days"),
                v(maintenance, "daysToOilChange"),
                v(maintenance, "oilServiceDueInDays"),  # v2.5.3
                v(maintenance, "timeRemainingForOilService"),  # v2.5.3
            )
            # v2.8.1 #306 — AdBlue tank level (%). OLA ships this under
            # an opaque code key on diesel vehicles with SCR. Field-name
            # variants tried defensively since OLA has shipped both the
            # human-readable ``adblueLevel`` and the legacy CARIAD-style
            # ``0x02040C0001`` code key (per pycupra reference).
            adblue_lvl = (
                v(maintenance, "adblueLevel")
                or v(maintenance, "adBlueLevel")
                or v(maintenance, "0x02040C0001", "value")
            )
            if isinstance(adblue_lvl, (int, float)):
                d.adblue_level_pct = int(adblue_lvl)
            # v2.8.0 quick win C — brake-service + preferred-workshop.
            # OLA exposes both on the same /maintenance response when
            # the dealer has wired up the vehicle's service plan.
            # Field names mirror the Skoda mysmob shape so we accept
            # either variant; OLA-specific keys take precedence when
            # both are present.
            brake_fluid_raw = (
                v(maintenance, "brakeFluidChangeDueInDays")
                or v(maintenance, "brakeFluidServiceDueInDays")
                or v(maintenance, "brakeFluidChange_days")
            )
            d.brake_fluid_change_due_at = days_or_date_to_iso(brake_fluid_raw)
            front_pads_raw = (
                v(maintenance, "brakePadsFrontInspectionDueInDays")
                or v(maintenance, "brakePadFrontInspectionDueInDays")
            )
            d.brake_pads_front_inspection_due_at = days_or_date_to_iso(
                front_pads_raw
            )
            rear_pads_raw = (
                v(maintenance, "brakePadsRearInspectionDueInDays")
                or v(maintenance, "brakePadRearInspectionDueInDays")
            )
            d.brake_pads_rear_inspection_due_at = days_or_date_to_iso(
                rear_pads_raw
            )
            workshop = (
                v(maintenance, "preferredServicePartner")
                or v(maintenance, "preferredDealer")
            )
            if isinstance(workshop, dict) and workshop:
                d.preferred_workshop_name = normalize_workshop_string(
                    workshop.get("name") or workshop.get("displayName")
                )
                d.preferred_workshop_address = compose_workshop_address(
                    workshop.get("address") or workshop.get("location")
                )
                d.preferred_workshop_phone = workshop_phone_from_contact(
                    workshop.get("contact") or workshop
                )

        # v2.10.0 - dedicated warning-lights endpoint parser. OLA v3
        # returns a structured list of active warning lights instead
        # of the v5/mycar nested envelope that triggered repeated
        # Scout reports (#384, #389). Each light entry typically has:
        #   {"category": "ENGINE"|"BRAKES"|"TYRE"|"FLUID"|"OTHER",
        #    "name": "ENGINE_OIL_PRESSURE_LOW", "severity": "RED"|...,
        #    "icon": "...", "message": "..."}
        # We aggregate to per-category booleans + an overall count.
        if isinstance(warninglights_v3, dict):
            lights = (
                warninglights_v3.get("warningLights")
                or warninglights_v3.get("data", {}).get("warningLights")
                or []
            )
            if isinstance(lights, list):
                d.warning_count = len(lights)
                d.warning_active = bool(lights)
                # Per-category aggregation. Defensive cat-name comparison.
                cats = {
                    str(item.get("category") or "").upper()
                    for item in lights if isinstance(item, dict)
                }
                d.warning_engine = "ENGINE" in cats
                d.warning_brakes = "BRAKE" in cats or "BRAKES" in cats
                d.warning_tyre = "TYRE" in cats or "TIRE" in cats
                d.warning_oil = "OIL" in cats or "FLUID" in cats
                # Surface the human-readable messages so users can see
                # WHAT is wrong from a HA template.
                messages = [
                    str(item.get("message") or item.get("name") or "")
                    for item in lights if isinstance(item, dict)
                ]
                msgs_clean = [m for m in messages if m]
                if msgs_clean:
                    d.warning_messages = " | ".join(msgs_clean)

        # v2.10.0 - settable battery-care config (GET side). Read the
        # current preservation mode + target SOC so we can surface
        # them as switch + number entities. The PUT-side action lives
        # in command_set_battery_care() further down.
        if isinstance(battery_care_settings, dict):
            care_enabled = (
                battery_care_settings.get("batteryCareMode")
                or battery_care_settings.get("enabled")
            )
            if isinstance(care_enabled, bool):
                # If GET reports a definitive bool we trust it over the
                # value derived from /v1/charging/info above in
                # _DATA_PRESENT_REQUIRED protected sensor.
                d.battery_care = care_enabled
            # v2.11.0 (pycupra source-verified): `targetSocPercentage`
            # is the canonical key (no _ between Soc and Percentage,
            # matches pycupra's get_battery_care_target reader).
            care_target = (
                battery_care_settings.get("targetSocPercentage")
                or battery_care_settings.get("targetSOC_pct")
                or battery_care_settings.get("targetSocPct")
                or battery_care_settings.get("targetStateOfChargeInPercent")
            )
            if isinstance(care_target, (int, float)):
                # New field on the model captured below in v2.10.0.
                d.battery_care_target_soc_pct = int(care_target)

        # v2.10.0 (charging_statistics) - historical session aggregator
        # from the charging.cariad.digital host. Shape observed across the
        # Bruno-Collection reference response + community dumps:
        #   {
        #     "totalEnergyChargedInKwh": 1234.5,    # lifetime cumulative
        #     "totalEnergyCharged_kWh": 1234.5,     # alt camelCase variant
        #     "sessions": [
        #       {
        #         "startedAt": "2026-05-30T18:42:11Z",
        #         "energyChargedInKwh": 38.2,
        #         "durationInMinutes": 27,
        #         "currentType": "DC" | "AC",
        #         ...
        #       },
        #       ...
        #     ]
        #   }
        # Some firmwares nest the list under ``data.sessions``; both paths
        # accepted. Per-field naming variants tried defensively because
        # CARIAD has historically shipped multiple spellings (kWh vs _kWh,
        # durationInMinutes vs duration_min).
        if isinstance(charging_stats, dict) and charging_stats:
            # Lifetime cumulative kWh. Only overwrite if the OLA mycar
            # branch above did NOT already set it (``battery.chargeEnergyInKwh``
            # from v2.5.9 #331). When both sources are present we prefer
            # the OLA value because it ships on every poll, while the
            # charging-stats host updates only after a completed session.
            if d.total_charged_energy_kwh is None:
                lifetime = (
                    charging_stats.get("totalEnergyChargedInKwh")
                    or charging_stats.get("totalEnergyCharged_kWh")
                    or charging_stats.get("lifetimeEnergyChargedInKwh")
                )
                if isinstance(lifetime, (int, float)) and lifetime >= 0:
                    d.total_charged_energy_kwh = float(lifetime)

            sessions_raw = (
                charging_stats.get("sessions")
                or v(charging_stats, "data", "sessions")
                or []
            )
            if isinstance(sessions_raw, list) and sessions_raw:
                # Normalise each entry into the cross-brand session shape
                # used by Skoda's recent_charging_sessions (v1.15.0 #35).
                # Sessions whose required fields are missing are dropped
                # so the resulting list stays well-formed.
                normalised: list[dict[str, Any]] = []
                for s in sessions_raw:
                    if not isinstance(s, dict):
                        continue
                    ts = (
                        s.get("startedAt")
                        or s.get("startTimestamp")
                        or s.get("timestamp")
                    )
                    kwh = (
                        s.get("energyChargedInKwh")
                        or s.get("energyCharged_kWh")
                        or s.get("kwh")
                    )
                    dur = (
                        s.get("durationInMinutes")
                        or s.get("duration_min")
                        or s.get("durationMinutes")
                    )
                    ct = (
                        s.get("currentType")
                        or s.get("chargingType")
                        or s.get("type")
                    )
                    session_entry: dict[str, Any] = {}
                    if isinstance(ts, str) and ts:
                        session_entry["timestamp"] = ts
                    if isinstance(kwh, (int, float)):
                        session_entry["kwh"] = float(kwh)
                    if isinstance(dur, (int, float)):
                        session_entry["duration_min"] = int(dur)
                    if isinstance(ct, str) and ct:
                        session_entry["current_type"] = ct.upper()
                    if session_entry:
                        normalised.append(session_entry)

                if normalised:
                    # Cap at 5 to match the Skoda surface + avoid HA-
                    # recorder bloat. The full list is rarely useful in
                    # a state, and a power-user can query the charging-
                    # stats host directly for deeper history.
                    d.recent_charging_sessions = normalised[:5]
                    most_recent = normalised[0]
                    if "kwh" in most_recent and d.last_charging_session_kwh is None:
                        d.last_charging_session_kwh = most_recent["kwh"]
                    if (
                        "duration_min" in most_recent
                        and d.last_charging_session_duration_min is None
                    ):
                        d.last_charging_session_duration_min = (
                            most_recent["duration_min"]
                        )
                    if (
                        "timestamp" in most_recent
                        and d.last_charging_session_start is None
                    ):
                        d.last_charging_session_start = most_recent["timestamp"]
                    if (
                        "current_type" in most_recent
                        and d.last_charging_session_current_type is None
                    ):
                        d.last_charging_session_current_type = (
                            most_recent["current_type"]
                        )

        # v2.10.0 (charging_statistics) - per-session power-curve samples.
        # Shape observed:
        #   {"powerCurve": [{"timestamp": ..., "soc_pct": 42,
        #                    "power_kw": 124.5}, ...]}
        # Some firmwares ship the list under ``data.powerCurve`` or
        # ``samples`` / ``points``. Field-name variants tried defensively.
        if isinstance(charging_power_curve, dict) and charging_power_curve:
            curve_raw = (
                charging_power_curve.get("powerCurve")
                or charging_power_curve.get("samples")
                or charging_power_curve.get("points")
                or v(charging_power_curve, "data", "powerCurve")
                or []
            )
            if isinstance(curve_raw, list) and curve_raw:
                points: list[dict[str, Any]] = []
                for p in curve_raw:
                    if not isinstance(p, dict):
                        continue
                    ts = (
                        p.get("timestamp")
                        or p.get("at")
                        or p.get("sampledAt")
                    )
                    soc = (
                        p.get("soc_pct")
                        or p.get("socPct")
                        or p.get("stateOfChargeInPercent")
                    )
                    power = (
                        p.get("power_kw")
                        or p.get("powerKw")
                        or p.get("powerInKw")
                    )
                    point_entry: dict[str, Any] = {}
                    if isinstance(ts, str) and ts:
                        point_entry["timestamp"] = ts
                    if isinstance(soc, (int, float)):
                        point_entry["soc_pct"] = int(soc)
                    if isinstance(power, (int, float)):
                        point_entry["power_kw"] = float(power)
                    if point_entry:
                        points.append(point_entry)
                if points:
                    d.last_charging_power_curve_points = points

        # ── v2.10.0 Group B — Notifications endpoint ─────────────────────────
        # GET /v1/vehicles/{vin}/notifications returns the in-vehicle
        # notification list. Shape observed in the
        # Timwun/Cupra-WeConnect-Bruno-Collection reference:
        #   {"notifications": [
        #       {"subject": "...", "severity": "INFO"|"WARNING"|...,
        #        "timestamp": "...", "type": "...", ...},
        #       ...
        #   ]}
        # Some firmwares ship the list under ``data.notifications`` or
        # straight as a top-level list. All three paths handled
        # defensively.
        if isinstance(notifications_resp, dict):
            # Use explicit None check so that the present-but-empty
            # case (`{"notifications": []}`) yields count=0 instead of
            # falling through `or` short-circuit into the data-wrapped
            # variant lookup. Missing-key stays None so the sensor
            # stays unknown rather than showing 0.
            items = notifications_resp.get("notifications")
            if items is None:
                items = v(notifications_resp, "data", "notifications")
        elif isinstance(notifications_resp, list):
            items = notifications_resp
        else:
            items = None
        if isinstance(items, list):
            d.notifications_count = len(items)
            if items:
                first = items[0]
                if isinstance(first, dict):
                    subj = (
                        first.get("subject")
                        or first.get("title")
                        or first.get("name")
                        or first.get("message")
                    )
                    if isinstance(subj, str) and subj:
                        d.last_notification_subject = subj
                    sev = (
                        first.get("severity")
                        or first.get("priority")
                        or first.get("level")
                    )
                    if isinstance(sev, str) and sev:
                        d.last_notification_severity = sev

        # ── v2.10.0 Group B — Permissions endpoint ───────────────────────────
        # GET /v1/vehicles/{vin}/permissions returns the role + the
        # individual permission flags. Two shapes observed:
        #   A) {"role": "PRIMARY_USER"|"SECONDARY_USER"|"GUEST",
        #       "permissions": [{"name": "CAN_LOCK", ...}, ...]}
        #   B) {"isOwner": true, "canCommand": true, ...}
        # The parser prefers explicit booleans (shape B) when present;
        # otherwise it derives both flags from ``role`` + the
        # ``permissions[].name`` membership.
        if isinstance(permissions_resp, dict):
            is_owner_raw = (
                permissions_resp.get("isOwner")
                if isinstance(permissions_resp.get("isOwner"), bool)
                else None
            )
            can_cmd_raw = (
                permissions_resp.get("canCommand")
                if isinstance(permissions_resp.get("canCommand"), bool)
                else None
            )
            role = permissions_resp.get("role")
            perms_list = permissions_resp.get("permissions")
            perm_names: set[str] = set()
            if isinstance(perms_list, list):
                for p in perms_list:
                    if isinstance(p, dict):
                        n = p.get("name") or p.get("id")
                        if isinstance(n, str) and n:
                            perm_names.add(n.upper())
                    elif isinstance(p, str):
                        perm_names.add(p.upper())
            if is_owner_raw is not None:
                d.permission_is_owner = is_owner_raw
            elif isinstance(role, str) and role:
                role_u = role.upper()
                d.permission_is_owner = role_u in (
                    "PRIMARY_USER", "OWNER", "PRIMARY", "MAIN_USER",
                )
            if can_cmd_raw is not None:
                d.permission_can_command = can_cmd_raw
            elif d.permission_is_owner is True:
                d.permission_can_command = True
            elif perm_names:
                # Derive from per-permission entries. Any command-class
                # entry flags the account as able to send commands.
                d.permission_can_command = any(
                    cmd in perm_names
                    for cmd in (
                        "CAN_COMMAND",
                        "REMOTE_COMMANDS",
                        "REMOTE_CONTROL",
                        "CAN_LOCK",
                        "CAN_UNLOCK",
                        "CAN_START_CLIMATISATION",
                    )
                )

        # ── v2.10.0 Group B — Engine measurements endpoint ───────────────────
        # GET /v1/vehicles/{vin}/measurements/engines returns nested
        # temperature blocks. Shape observed:
        #   {"engines": [
        #       {"type": "primary",
        #        "oilTemperature": {"valueInKelvin": 363.15},
        #        "coolantTemperature": {"valueInCelsius": 87.4}},
        #       ...
        #   ]}
        # Firmware variance: some ship a flat dict instead of a list,
        # some ship Celsius directly, some ship Kelvin. The parser
        # accepts any of those + falls back to a top-level
        # ``oilTemperature`` / ``coolantTemperature`` block.
        def _read_temp_c(block: Any) -> float | None:
            """Read a temperature block. Accepts dict with one of
            ``valueInCelsius`` / ``valueInKelvin`` / ``value`` /
            ``temperature``; or a bare number which is treated as
            Kelvin when > 200 (sensible Celsius rarely exceeds 200)."""
            if isinstance(block, (int, float)):
                temp = float(block)
                return round(temp - 273.15, 1) if temp > 200 else round(temp, 1)
            if not isinstance(block, dict):
                return None
            celsius = block.get("valueInCelsius") or block.get("celsius")
            if isinstance(celsius, (int, float)):
                return round(float(celsius), 1)
            kelvin = block.get("valueInKelvin") or block.get("kelvin")
            if isinstance(kelvin, (int, float)):
                return round(float(kelvin) - 273.15, 1)
            raw = block.get("value") or block.get("temperature")
            if isinstance(raw, (int, float)):
                val = float(raw)
                return round(val - 273.15, 1) if val > 200 else round(val, 1)
            return None

        if isinstance(engine_measurements, dict):
            engines_block = engine_measurements.get("engines")
            target_engine: dict[str, Any] | None = None
            if isinstance(engines_block, list):
                # Prefer the primary engine; fall back to the first
                # entry that carries a temperature dict.
                for entry in engines_block:
                    if not isinstance(entry, dict):
                        continue
                    if str(entry.get("type", "")).lower() in (
                        "primary", "combustion", "ice",
                    ):
                        target_engine = entry
                        break
                if target_engine is None:
                    for entry in engines_block:
                        if isinstance(entry, dict):
                            target_engine = entry
                            break
            elif isinstance(engines_block, dict):
                target_engine = engines_block
            else:
                # Top-level fallback - some firmwares skip the
                # ``engines`` envelope entirely.
                target_engine = engine_measurements
            if isinstance(target_engine, dict):
                oil_temp = _read_temp_c(
                    target_engine.get("oilTemperature")
                    or target_engine.get("engineOilTemperature")
                )
                if oil_temp is not None:
                    d.engine_oil_temperature_c = oil_temp
                coolant_temp = _read_temp_c(
                    target_engine.get("coolantTemperature")
                    or target_engine.get("engineCoolantTemperature")
                )
                if coolant_temp is not None:
                    d.engine_coolant_temperature_c = coolant_temp

        # ── v2.10.0 Group B — Charging profiles endpoint ─────────────────────
        # GET /v1/vehicles/{vin}/charging/profiles returns the SEAT/CUPRA
        # flavour of the Skoda profiles surface. We reuse the existing
        # ``_parse_charging_profiles`` helper (defined in coordinator.py
        # for the Skoda flow) so the resulting dict shape is identical
        # and the same sensors light up across both brands. Lazy import
        # to avoid a circular dependency at module-load time
        # (coordinator imports the brand clients during setup).
        if isinstance(charging_profiles_resp, dict) and charging_profiles_resp:
            try:
                from ...coordinator import (  # noqa: PLC0415
                    _parse_charging_profiles,
                )
                parsed_profiles = _parse_charging_profiles(
                    charging_profiles_resp
                )
            except Exception:  # noqa: BLE001
                parsed_profiles = {}
            if isinstance(parsed_profiles, dict) and parsed_profiles:
                if "charging_profiles" in parsed_profiles:
                    d.charging_profiles = parsed_profiles["charging_profiles"]
                if "charging_profiles_count" in parsed_profiles:
                    d.charging_profiles_count = parsed_profiles[
                        "charging_profiles_count"
                    ]
                if "active_charging_profile_name" in parsed_profiles:
                    d.active_charging_profile_name = parsed_profiles[
                        "active_charging_profile_name"
                    ]
                if "active_charging_profile_target_soc_pct" in parsed_profiles:
                    d.active_charging_profile_target_soc_pct = parsed_profiles[
                        "active_charging_profile_target_soc_pct"
                    ]
                if "next_charging_time" in parsed_profiles:
                    d.next_charging_time = parsed_profiles[
                        "next_charging_time"
                    ]

        # ── v2.10.0 Group B — Charging modes endpoint ────────────────────────
        # GET /v1/vehicles/{vin}/charging/modes returns the list of
        # backend-allowed charge mode strings. Shape observed:
        #   {"availableChargeModes": ["manual",
        #                             "preferredChargingTimes",
        #                             "automaticUnlocked"]}
        # Variants tried defensively: top-level list, nested under
        # ``modes``, nested under ``data.modes``.
        modes_list: list[str] = []
        if isinstance(charging_modes_resp, dict):
            raw_modes = (
                charging_modes_resp.get("availableChargeModes")
                or charging_modes_resp.get("modes")
                or charging_modes_resp.get("chargeModes")
                or v(charging_modes_resp, "data", "modes")
                or v(charging_modes_resp, "data", "availableChargeModes")
            )
        elif isinstance(charging_modes_resp, list):
            raw_modes = charging_modes_resp
        else:
            raw_modes = None
        if isinstance(raw_modes, list):
            for m in raw_modes:
                if isinstance(m, str) and m:
                    modes_list.append(m)
                elif isinstance(m, dict):
                    mode_name = (
                        m.get("name") or m.get("id") or m.get("mode")
                    )
                    if isinstance(mode_name, str) and mode_name:
                        modes_list.append(mode_name)
        if modes_list:
            d.available_charge_modes = modes_list

        # v2.11.0 (pycupra source-verified) - trip statistics. Three
        # endpoints feeding distinct fields:
        # - shortTerm -> last_trip_*
        # - longTerm -> lifetime_*
        # - lastrefuel -> refuel_trip_*
        # Field names defensive (camelCase vs snake_case variants
        # observed across firmwares).
        def _safe_int(val: Any) -> int | None:
            return int(val) if isinstance(val, (int, float)) else None

        def _safe_float(val: Any) -> float | None:
            return float(val) if isinstance(val, (int, float)) else None

        # v2.11.2 (#392 heidle78 v2.11.0 trace): SHORT response carries
        # both per-trip entries AND lifetime aggregates on the same
        # payload. Top-level fields = lifetime; `data` / `tripDataList` /
        # entries[] = per-trip. CYCLIC response = per-tank / per-charge
        # totals (refuel events). The OLA shape returns
        # ``{"data": [...]}`` with entries OR a top-level object with
        # lifetime aggregates depending on dataType.
        def _trip_entries(resp: Any) -> list[dict[str, Any]]:
            if not isinstance(resp, dict):
                return []
            for key in ("data", "tripDataList", "entries", "trips"):
                inner = resp.get(key)
                if isinstance(inner, list):
                    return [e for e in inner if isinstance(e, dict)]
            return []

        def _trip_aggregate(resp: Any) -> dict[str, Any] | None:
            if not isinstance(resp, dict):
                return None
            # Lifetime aggregate sometimes lives at top level, sometimes
            # under `summary` / `overall` / `data` (when data is a dict
            # not a list).
            for key in ("summary", "overall", "aggregate"):
                inner = resp.get(key)
                if isinstance(inner, dict):
                    return inner
            data_node = resp.get("data")
            if isinstance(data_node, dict):
                return data_node
            # Fallback to the response root.
            return resp

        # ── SHORT: last trip + lifetime aggregate ──
        short_entries = _trip_entries(trip_short_data)
        if short_entries:
            last = short_entries[0]
            d.last_trip_distance_km = _safe_int(
                last.get("mileage_km") or last.get("mileage")
            )
            d.last_trip_duration_min = _safe_int(
                last.get("travelTime") or last.get("traveltime")
            )
            d.last_trip_avg_speed_kmh = _safe_int(
                last.get("averageSpeed_kmph") or last.get("averageSpeed")
            )
            d.last_trip_avg_fuel_consumption_l_100km = _safe_float(
                last.get("averageFuelConsumption")
            )
            d.last_trip_avg_electric_consumption_kwh_100km = _safe_float(
                last.get("averageElectricEngineConsumption")
            )
            ts = last.get("tripEndTimestamp") or last.get("timestamp")
            if isinstance(ts, str) and ts:
                d.last_trip_timestamp = ts
            # recent_trips compact list (last 10).
            recent: list[dict[str, Any]] = []
            for e in short_entries[:10]:
                recent.append({
                    "timestamp": e.get("tripEndTimestamp") or e.get("timestamp"),
                    "distance_km": e.get("mileage_km") or e.get("mileage"),
                    "duration_min": e.get("travelTime") or e.get("traveltime"),
                })
            d.recent_trips = recent
        short_agg = _trip_aggregate(trip_short_data)
        if isinstance(short_agg, dict):
            d.lifetime_distance_km = _safe_int(
                short_agg.get("overallMileage_km")
                or short_agg.get("overallMileage")
                or short_agg.get("totalMileage")
            )
            d.lifetime_avg_fuel_consumption_l_100km = _safe_float(
                short_agg.get("overallAverageFuelConsumption")
                or short_agg.get("averageFuelConsumption")
            )
            d.lifetime_avg_electric_consumption_kwh_100km = _safe_float(
                short_agg.get("overallAverageElectricConsumption")
                or short_agg.get("averageElectricEngineConsumption")
            )

        # ── CYCLIC: per-tank / per-charge refuel events ──
        cyclic_entries = _trip_entries(trip_cyclic_data)
        if cyclic_entries:
            rt = cyclic_entries[0]
            d.refuel_trip_distance_km = _safe_int(
                rt.get("mileage_km") or rt.get("mileage")
            )
            d.refuel_trip_duration_min = _safe_int(
                rt.get("travelTime") or rt.get("traveltime")
            )
            d.refuel_trip_avg_speed_kmh = _safe_int(
                rt.get("averageSpeed_kmph") or rt.get("averageSpeed")
            )
            d.refuel_trip_avg_fuel_consumption_l_100km = _safe_float(
                rt.get("averageFuelConsumption")
            )
            d.refuel_trip_avg_electric_consumption_kwh_100km = _safe_float(
                rt.get("averageElectricEngineConsumption")
            )
            d.refuel_trip_total_fuel_consumption_l = _safe_float(
                rt.get("totalFuelConsumption_l")
                or rt.get("totalFuelConsumption")
            )
            d.refuel_trip_total_electric_consumption_kwh = _safe_float(
                rt.get("totalElectricConsumption_kwh")
                or rt.get("totalElectricConsumption")
            )
            rts = rt.get("tripEndTimestamp") or rt.get("timestamp")
            if isinstance(rts, str) and rts:
                d.refuel_trip_timestamp = rts

        # v2.11.2 (#392 heidle78 v2.11.0 trace): aux-heating status lives
        # INSIDE the existing /v2/vehicles/{vin}/climatisation response
        # under `auxiliaryHeatingStatus.*`. The previous separate
        # /api/auxiliary-heating/v1/{vin}/status endpoint we added in
        # v2.11.0 does not exist on OLA - it 404'd silently, leaving the
        # fields null on every car. Read from the climate payload instead.
        # On Formentor PHEV (no fuel heater) the auxiliaryHeatingStatus
        # subblock is absent, which leaves the fields None as expected.
        if isinstance(climate, dict):
            aux_status = v(climate, "auxiliaryHeatingStatus") or {}
            if isinstance(aux_status, dict):
                aux_state = (
                    aux_status.get("climatisationState")
                    or aux_status.get("operationMode")
                )
                if isinstance(aux_state, str) and aux_state:
                    d.auxiliary_heating_status = aux_state
                    d.aux_heating_active = aux_state.lower() in (
                        "heating", "on", "heatingon", "active",
                    )
                aux_rem = (
                    aux_status.get("remainingTime_min")
                    or aux_status.get("remainingClimatisationTime_min")
                )
                if isinstance(aux_rem, (int, float)):
                    d.auxiliary_heating_remaining_min = int(aux_rem)
                # heater_source can ship on the status sub-block or the
                # climate-settings sub-block depending on firmware.
                heater_src = aux_status.get("heaterSource")
                if not heater_src:
                    aux_settings = v(climate, "auxiliaryHeatingSettings") or {}
                    if isinstance(aux_settings, dict):
                        heater_src = aux_settings.get("heaterSource")
                if not heater_src:
                    climate_settings = v(climate, "settings") or {}
                    if isinstance(climate_settings, dict):
                        heater_src = climate_settings.get("heaterSource")
                if isinstance(heater_src, str) and heater_src:
                    d.heater_source = heater_src

        # ── v2.5.3 — /v1/mileage fallback (#306 Mii/Tavascan/Leon FR-KL) ────
        # PyCupra dedicates an entire endpoint to the cached odometer
        # because the OLA backend serves this value even when ``/v5/mycar``
        # returns null measurements (offline vehicle). We only consume the
        # value as a FALLBACK — when ``mycar.measurements.mileage.value``
        # successfully populated ``d.odometer_km`` above, we keep that
        # (it's the freshest signal). When mycar was offline / empty, the
        # /v1/mileage response carries the last server-cached value.
        if isinstance(mileage_v1, dict) and d.odometer_km is None:
            # Field-name variants observed across firmware generations.
            # v2.10.12 (#392 pycupra source-verified) — `mileageKm` is the
            # canonical key pycupra uses for this endpoint and was missing
            # from our chain, so offline-state Formentor PHEVs came out
            # with odometer_km=null.
            odo = (
                v(mileage_v1, "mileageKm")
                or v(mileage_v1, "mileageInKm")
                or v(mileage_v1, "mileage")
                or v(mileage_v1, "odometer")
                or v(mileage_v1, "currentMileage")
                or v(mileage_v1, "value")
            )
            if isinstance(odo, (int, float)) and odo > 0:
                d.odometer_km = drop_odometer_sentinel(int(odo))
                if d.odometer_km is not None:
                    _LOGGER.debug(
                        "OLA v1 mileage fallback (%s): odometer_km=%d (mycar was null)",
                        vin[-6:], d.odometer_km,
                    )

        # ── v2.5.3 — doors_locked consistency safeguard (#306 follow-on) ────
        # When the OLA backend serves stale-cached data (typical when the
        # vehicle is offline), the per-door ``open`` flags may report
        # ``true`` while the door-lock state is ``LOCKED`` — physically
        # impossible since you can't open a locked door. The lock state
        # is more reliable than per-door position because the lock is a
        # binary discrete signal while position uses analog sensors that
        # can stick at the last-seen value. When the two contradict, trust
        # the lock and force per-door + rollup to "closed".
        if d.doors_locked is True and d.doors_open is True:
            _LOGGER.debug(
                "OLA stale-data safeguard (%s): doors_locked=True but "
                "doors_open=True — forcing doors closed (lock implies closed)",
                vin[-6:],
            )
            d.doors_open = False
            if d.doors_individual:
                # True == OPEN (the v2.23.2 convention this branch was missed
                # by), so "forcing closed" writes False. Writing True here made
                # the safeguard render every door as open on a locked car.
                d.doors_individual = {
                    pos: False for pos in d.doors_individual
                }

        # ── Availability ─────────────────────────────────────────────────────
        if isinstance(availability, dict):
            d.is_online = v(availability, "isOnline") is True or v(availability, "status") == "ONLINE"

        # ── Image data ───────────────────────────────────────────────────────
        img = self._image_data.get(vin)
        if img:
            d.image_urls = img.image_urls
            d.media_short_name = img.short_name
            d.media_long_name = img.long_name
            d.media_exterior_color = img.exterior_color

        # ── Drivetrain ───────────────────────────────────────────────────────
        # v2.10.8 (#392 heidle78 CUPRA Formentor PHEV diag): some firmware
        # versions ship the engines.primary block with a combustion fuelType
        # (gasoline / diesel) but DO NOT populate a combustion range in the
        # `ranges` block. The pre-v2.10.8 logic derived `has_combustion`
        # purely from the ranges block, so a Formentor PHEV with primary
        # gasoline + no combustion range came out classified is_hybrid=False,
        # has_combustion=False, which then suppressed fuel-tank / combustion
        # sensors downstream. Treat a non-electric primary_engine_type as
        # combustion regardless of whether the range field happens to
        # carry data on this particular response.
        pet = (d.primary_engine_type or "").lower()
        if pet and pet not in ("electric", "ev", "bev"):
            d.has_combustion = True
        d.is_electric = d.has_battery and not d.has_combustion
        d.is_hybrid = d.has_battery and d.has_combustion

        # v2.2.1 Phase 8 PR #5 — cross-brand car_type derivation.
        # CUPRA/SEAT OLA doesn't ship a direct `carType` field —
        # derive from has_battery + has_combustion + primary_engine_type.
        # Never overwrites a directly-read value (would be no-op if
        # OLA ever ships the field — defensive forward-compat).
        from .._util import derive_car_type_if_missing  # noqa: PLC0415

        derive_car_type_if_missing(d)

        # ── carCapturedTimestamp → connection_state (v1.8.12 Multi-Brand) ────
        # OLA backend returns ``carCapturedTimestamp`` on multiple
        # sub-responses (verified live in
        # `upstream/cc-seatcupra` issue #109,
        # Rainer's CUPRA Born 2026-03-27 dump shows it on
        # ``climatisationStatus`` and ``chargingSettings``).
        # Same Pattern as Škoda + VW EU; helper handles nested paths and
        # both string + datetime values.
        # v2.5.3 (#306) — include mileage_v1 because OLA stamps its
        # cached responses with ``carCapturedTimestamp`` and the v1
        # mileage block is often newer than the v5/mycar block on
        # offline vehicles (server keeps refreshing the cached value
        # opportunistically when the car briefly checks in).
        d.connection_state, d.last_seen_at = compute_connection_state(
            mycar, parking, ranges, status, charge_status, charge_info,
            climate, maintenance, availability, mileage_v1,
        )

        # v2.10.0 Group B - persist the available charge modes list so
        # the sensor.charging_preferred_mode ``extra_state_attributes``
        # hook can surface it without needing a dedicated entity. The
        # parser populates ``available_charge_modes`` above; coordinator
        # writes the VehicleData dict into ``vehicles[vin]`` during the
        # poll merge.

        # v2.11.3 — diagnostic capabilities_count sensor. Uses the 24h
        # cached helper so we don't hammer the capabilities endpoint
        # on every scan_interval tick.
        d.capabilities_count = await self._get_capabilities_count(vin)

        return d

    # ── Commands ─────────────────────────────────────────────────────────────

    async def _get_sec_token(self, spin: str) -> str:
        """Verify the S-PIN against OLA and return a SecToken.

        SEAT/CUPRA lock/unlock both require a per-call SecToken obtained
        from a separate `spin/verify` POST. Pycupra does this verbatim:
        POST `/v2/users/{userId}/spin/verify` with ``{"spin": "<pin>"}``,
        read ``securityToken`` from the response, then send that as the
        ``SecToken`` header on the actual lock/unlock POST.

        The S-PIN is passed plain — there's no client-side hashing,
        challenge/response or RSA. The OLA backend handles verification.
        """
        if not spin:
            raise SpinError("S-PIN required for SEAT/CUPRA lock/unlock.")
        if not self._user_id:
            await self._fetch_user_id()
        url = f"{_BASE}/v2/users/{self._user_id}/spin/verify"
        try:
            resp = await self._post(url, json={"spin": spin})
        except APIError as err:
            # 400/401 from /spin/verify means the PIN is wrong or the
            # account is locked. Surface a SpinError so HA can show the
            # right reauth/correct-pin prompt instead of a raw API error.
            raise SpinError(
                f"S-PIN verification failed (HTTP {getattr(err, 'status', '?')}). "
                "Update the S-PIN in the integration options."
            ) from err
        token = (resp or {}).get("securityToken") if isinstance(resp, dict) else None
        if not token:
            raise SpinError("S-PIN verify returned no securityToken.")
        return str(token)

    async def command_lock(self, vin: str, spin: str = "") -> None:
        """Lock the vehicle. Requires a verified S-PIN SecToken.

        v2.18.0 (#759) — accept a per-VIN S-PIN, exactly as ``command_unlock``
        below already does. Before this, lock ignored the argument and always
        used ``self._spin`` (the shared entry PIN captured at client build), so
        a two-car SEAT/CUPRA account with different S-PINs would unlock the
        right car but fail to lock it. ``spin or self._spin`` keeps single-PIN
        setups byte-identical.
        """
        token = await self._get_sec_token(spin or self._spin)
        # Empty body is intentional — pycupra/OLA expect no payload here,
        # only the SecToken header. _request adds the Authorization +
        # Content-Type headers automatically.
        await self._post(
            f"{_BASE}/v1/vehicles/{vin}/access/lock",
            headers={"SecToken": token},
        )

    async def command_unlock(self, vin: str, spin: str = "") -> None:
        """Unlock the vehicle. Requires a verified S-PIN SecToken."""
        token = await self._get_sec_token(spin or self._spin)
        await self._post(
            f"{_BASE}/v1/vehicles/{vin}/access/unlock",
            headers={"SecToken": token},
        )

    async def command_start_climate(self, vin: str) -> None:
        """v1.16.1 (#53 Gerhard CUPRA Born) — Fix 404 climatisation.

        OLA returns ``404 No static resource v2/vehicles/{vin}/climati``
        when posting ``{"action": "start"}`` to the bare endpoint. The
        action lives in the URL path, not the body — verified against
        ``upstream/pycupra/connection.py`` (``API_CLIMATER + '/start'``).

        Defensive: try the verified ``/start`` path first; on 404 fall
        back to the legacy bare endpoint with body action so any account
        that the legacy URL DID work for is not broken.
        """
        await self._post_climatisation_action(vin, "start")

    async def command_stop_climate(self, vin: str) -> None:
        """v1.16.1 (#53) — same fix as start."""
        await self._post_climatisation_action(vin, "stop")

    async def _post_climatisation_action(self, vin: str, action: str) -> None:
        """v1.16.1 (#53) — climatisation start/stop with v1/v2 fallback.

        Now uses generic ``_post_with_ab_fallback`` (v1.17.1).
        """
        await self._post_with_ab_fallback(
            primary_url=f"{_BASE}/v2/vehicles/{vin}/climatisation/{action}",
            primary_json={},
            fallback_url=f"{_BASE}/v2/vehicles/{vin}/climatisation",
            fallback_json={"action": action},
            label=f"climatisation {action}",
            vin=vin,
        )

    async def _post_with_ab_fallback(
        self,
        *,
        primary_url: str,
        primary_json: dict[str, Any] | None,
        fallback_url: str,
        fallback_json: dict[str, Any] | None,
        label: str,
        vin: str,
        primary_headers: dict[str, str] | None = None,
        fallback_headers: dict[str, str] | None = None,
    ) -> None:
        """v1.17.1 — generic A/B fallback POST.

        Try ``primary_url`` first. On 404 (only), fall back to
        ``fallback_url``. Non-404 errors propagate so Phase 2's
        ``classify_command_failure`` records subscription/spin/etc.
        properly.

        Pattern proven in v1.16.1 climatisation fix; extracted in
        v1.17.1 for reuse across the Bruno-Collection-discovered
        endpoints (window heating, ventilation, aux-heating,
        charging-requests/start, capabilities path, etc.) where
        Bruno + pycupra disagree on the exact path or where Cariad
        is in the middle of migrating away from ``/v1`` prefixes.
        """
        from ..exceptions import APIError  # noqa: PLC0415

        # base.py::_request does ``headers = kwargs.pop("headers", {})``
        # which returns None (not {}) if ``headers=None`` is explicitly
        # passed — that breaks downstream `headers["Authorization"] = ...`.
        # So only forward the headers kwarg when we actually have headers.
        primary_kwargs: dict[str, Any] = {"json": primary_json}
        if primary_headers:
            primary_kwargs["headers"] = primary_headers
        try:
            await self._post(primary_url, **primary_kwargs)
            return
        except APIError as err:
            if err.status != 404:
                raise
            # URLs dropped — they carry the raw VIN in the path; label + masked
            # vin already identify the fallback.
            _LOGGER.debug(
                "OLA %s: 404 on primary — falling back to legacy (vin ***%s)",
                label, vin[-6:],
            )
        fallback_kwargs: dict[str, Any] = {"json": fallback_json}
        if fallback_headers:
            fallback_kwargs["headers"] = fallback_headers
        await self._post(fallback_url, **fallback_kwargs)

    async def command_start_charging(self, vin: str) -> None:
        """v1.17.1 — A/B fallback after Bruno-Collection research.

        Bruno (seq 47): POST /vehicles/{vin}/charging/requests/start (no /v1, no body)
        Pre-v1.17.1: POST /v1/vehicles/{vin}/charging/actions body {"action":"start"}

        Bruno suggests Cariad migrated some endpoints away from /v1.
        Try Bruno path first; fall back to legacy /v1/.../actions on 404.
        """
        await self._post_with_ab_fallback(
            primary_url=f"{_BASE}/vehicles/{vin}/charging/requests/start",
            primary_json=None,
            fallback_url=f"{_BASE}/v1/vehicles/{vin}/charging/actions",
            fallback_json={"action": "start"},
            label="charging start",
            vin=vin,
        )

    async def command_stop_charging(self, vin: str) -> None:
        """v1.17.1 — A/B fallback. See command_start_charging doc."""
        await self._post_with_ab_fallback(
            primary_url=f"{_BASE}/vehicles/{vin}/charging/requests/stop",
            primary_json=None,
            fallback_url=f"{_BASE}/v1/vehicles/{vin}/charging/actions",
            fallback_json={"action": "stop"},
            label="charging stop",
            vin=vin,
        )

    async def command_flash(
        self,
        vin: str,
        latitude: float | None = None,
        longitude: float | None = None,
        duration_s: int = 10,  # noqa: ARG002 - value not grounded for this brand
        honk: bool = False,  # noqa: ARG002 - value not grounded for this brand
    ) -> None:
        """SEAT/CUPRA honk-and-flash.

        The OLA endpoint requires a `userPosition` field; without it the API
        returns HTTP 400 "internal-error". Mode must be lowercase "flash"
        (not "FLASH_ONLY"). Coordinates are truncated to 4 decimals (~11 m).

        ️ **[Inference] — semantic interpretation NOT verified against
        official My SEAT / My CUPRA app traffic.**

        We send the **vehicle's** last-known position rather than the
        user's phone GPS, because:

        - **Verified**: pycupra `vehicle.set_honkandflash` reads
          `findCarResponse.lat/lon` (vehicle position).
        - **Verified**: myskoda equivalent sends `PositionType.VEHICLE`.
        - **NOT verified**: whether the official My SEAT/CUPRA mobile
          apps populate the field from phone GPS or from the cached
          last-known vehicle position. We have NOT captured app traffic
          to confirm.

        Pragmatically the OLA endpoint accepts vehicle coordinates
        (verified live across multiple users on #53). The field name
        ``userPosition`` is likely a misnomer in the OLA contract — it
        appears to act as a server-side sanity token bound to *some*
        recent location. If a future capture of My SEAT/CUPRA app
        traffic shows it actually wants phone GPS, this needs revisiting.

        Status: **WORKING** for OLA endpoint, **INFERENCE** for
        semantic mapping to the official apps.
        """
        # v2.0.0 (#53 Gerhard CUPRA Born): try the call WITHOUT userPosition
        # first. Some firmware variants accept the bare body with just
        # ``mode``; only fall back to enforcing position if backend returns 400.
        # This unblocks users whose vehicle has never reported a recent GPS
        # position (first-install before first status poll, privacy-mode
        # suppressed GPS, etc.).
        url = f"{_BASE}/v1/vehicles/{vin}/honk-and-flash"
        try:
            await self._post(url, json={"mode": "flash"})
            return
        except APIError as exc:
            if exc.status != 400:
                raise
            # 400 from backend → likely the userPosition validation.
            # Retry with position if cached; otherwise raise an actionable
            # error explaining what to check.
            if latitude is None or longitude is None:
                raise APIError(
                    400,
                    url,
                    "honk-and-flash failed: backend rejected the bare body "
                    "(needs userPosition) AND no GPS position is cached for "
                    "this vehicle. Press the wake button first to force a "
                    "status poll, wait ~30s, then retry. If GPS stays empty, "
                    "check whether privacy-mode is enabled in the car's "
                    "head-unit settings.",
                ) from exc
            body = {
                "mode": "flash",
                "userPosition": {
                    "latitude": int(latitude * 10000) / 10000,
                    "longitude": int(longitude * 10000) / 10000,
                },
            }
            await self._post(url, json=body)

    async def command_wake(self, vin: str) -> None:
        await self._post(f"{_BASE}/v1/vehicles/{vin}/vehicle-wakeup/request", json={})

    async def command_set_target_soc(self, vin: str, target: int) -> None:
        # v2.20.0 (APK audit) — the bare /charging/actions route is gone; the OLA
        # (SEAT/CUPRA 2.19.1) moved to /charging/actions/update-settings, and the
        # field is targetSocPercentage (the old action-wrapper + targetSOC_pct
        # was foreign to the app and 404'd/ignored).
        await self._post(
            f"{_BASE}/v1/vehicles/{vin}/charging/actions/update-settings",
            json={"targetSocPercentage": target},
        )

    async def command_set_battery_care(self, vin: str, enabled: bool) -> None:
        """v2.10.0 - toggle the battery-care preservation mode on or off.

        OLA endpoint POST /v1/vehicles/{vin}/charging/battery-care.
        Defaults to a 50% target if the user has not set one yet
        (backend rejects the toggle without a target on first call).
        """
        # v2.20.0 (APK audit) — the OLA BatteryCareBody write field is ``enabled``;
        # ``batteryCareMode`` does not exist anywhere in the SEAT/CUPRA app.
        await self._post(
            f"{_BASE}/v1/vehicles/{vin}/charging/battery-care",
            json={"enabled": enabled},
        )

    async def command_set_battery_care_target(self, vin: str, target_pct: int) -> None:
        """v2.10.0 - set the battery-care top-charge target in percent.

        OLA endpoint POST /v1/vehicles/{vin}/charging/battery-care/target.
        Range 50 to 100 per backend rules; values outside that get
        rejected upstream. The integration does NOT clamp; bad values
        surface as a 400 error so the user sees the constraint.
        """
        # v2.20.0 (APK audit) — BatteryCareTarget write field is targetSocPercentage.
        await self._post(
            f"{_BASE}/v1/vehicles/{vin}/charging/battery-care/target",
            json={"targetSocPercentage": target_pct},
        )

    async def command_set_climate_temperature(self, vin: str, temp_c: float) -> None:
        # v2.20.0 (APK audit) — dedicated route /climatisation/settings with a
        # Celsius field; the bare /climatisation + action-wrapper + Kelvin
        # targetTemperature_K was the stale pre-#53 shape and foreign to the app.
        await self._post(
            f"{_BASE}/v2/vehicles/{vin}/climatisation/settings",
            json={"targetTemperatureInCelsius": temp_c},
        )

    async def command_start_window_heating(self, vin: str) -> None:
        """v1.17.1 — A/B fallback after Bruno-Collection research.

        Bruno (Timwun/Cupra-WeConnect-Bruno-Collection seq 50):
            POST /vehicles/{vin}/windowheating/requests/start (no /v1)
        Legacy (our pre-v1.17.1 path):
            POST /v2/vehicles/{vin}/climatisation
                 body={"action":"startWindowHeating"}

        We don't know which Cariad-firmware-cohort uses which — try the
        Bruno-verified path first, fall back to legacy on 404.
        """
        await self._post_with_ab_fallback(
            primary_url=f"{_BASE}/vehicles/{vin}/windowheating/requests/start",
            primary_json=None,
            fallback_url=f"{_BASE}/v2/vehicles/{vin}/climatisation",
            fallback_json={"action": "startWindowHeating"},
            label="window heating start",
            vin=vin,
        )

    async def command_stop_window_heating(self, vin: str) -> None:
        """v1.17.1 — A/B fallback. See command_start_window_heating doc."""
        await self._post_with_ab_fallback(
            primary_url=f"{_BASE}/vehicles/{vin}/windowheating/requests/stop",
            primary_json=None,
            fallback_url=f"{_BASE}/v2/vehicles/{vin}/climatisation",
            fallback_json={"action": "stopWindowHeating"},
            label="window heating stop",
            vin=vin,
        )

    # ── v1.17.1 — Bruno-Collection new commands ────────────────────────

    async def command_start_ventilation(self, vin: str) -> None:
        """v1.17.1 (Bruno seq 31) — Cabin ventilation (without heating).

        Endpoint: ``POST /v1/vehicles/{vin}/ventilation/start`` — no body.
        New OLA feature; NEVER existed in our integration before. No
        legacy fallback path possible. On 404 the per-VIN capability
        gate (Phase 3) catches it next reload.
        """
        await self._post(
            f"{_BASE}/v1/vehicles/{vin}/ventilation/start", json={}
        )

    async def command_stop_ventilation(self, vin: str) -> None:
        """v1.17.1 (Bruno seq 32) — Stop ventilation."""
        await self._post(
            f"{_BASE}/v1/vehicles/{vin}/ventilation/stop", json={}
        )

    async def command_start_aux_heating(
        self,
        vin: str,
        spin: str = "",
        **_ignored: Any,
    ) -> None:
        """v1.17.1 (Bruno seq 29 + pycupra) — Webasto auxiliary heating.

        SEAT/CUPRA PHEV/ICE Standheizung remote-start. Requires SecToken
        derived from S-PIN — same flow as ``command_lock`` /
        ``command_unlock`` (verified against pycupra).

        URL conflict between sources:
        - Bruno (seq 29):
            POST /v1/vehicles/{vin}/auxiliary-heating/start  + SecToken
        - Pycupra (`API_AUXILIARYHEATING`):
            POST /api/auxiliary-heating/v1/{vin}/start  + SecToken

        We try Bruno's path first (Bruno specs are typically newer), fall
        back to pycupra's on 404. Both verified to require SecToken on
        START (stop does not — see ``command_stop_aux_heating``).

        v2.8.0: ``**_ignored`` accepts ``duration_min`` / ``target_c``
        kwargs that the v2.8.0 Audi + VW EU client uses. OLA's
        ``auxiliary-heating/start`` endpoint takes no body, so we
        silently drop those kwargs on this brand path.
        """
        if not (spin or self._spin):
            raise SpinError(
                "S-PIN required for SEAT/CUPRA auxiliary heating start"
            )
        sec_token = await self._get_sec_token(spin or self._spin)
        await self._post_with_ab_fallback(
            primary_url=f"{_BASE}/v1/vehicles/{vin}/auxiliary-heating/start",
            primary_json={},
            fallback_url=(
                f"{_BASE}/api/auxiliary-heating/v1/{vin}/start"
            ),
            fallback_json={},
            label="aux-heating start",
            vin=vin,
            primary_headers={"SecToken": sec_token},
            fallback_headers={"SecToken": sec_token},
        )

    async def command_stop_aux_heating(self, vin: str) -> None:
        """v1.17.1 — Webasto stop. No SecToken (Bruno seq 30 confirmed)."""
        await self._post_with_ab_fallback(
            primary_url=f"{_BASE}/v1/vehicles/{vin}/auxiliary-heating/stop",
            primary_json={},
            fallback_url=(
                f"{_BASE}/api/auxiliary-heating/v1/{vin}/stop"
            ),
            fallback_json={},
            label="aux-heating stop",
            vin=vin,
        )

    async def get_battery_care(self, vin: str) -> dict[str, Any]:
        """v1.17.1 (Bruno seq 10) — Battery-care current status.

        ``GET /v1/vehicles/{vin}/charging/battery-care``
        Response: ``{"enabled": bool}``

        Best-effort: 404 → ``{}`` so coordinator's ``_DATA_PRESENT_REQUIRED``
        gate skips the entity rather than showing "unknown".
        """
        from ..exceptions import APIError  # noqa: PLC0415
        try:
            data = await self._get(
                f"{_BASE}/v1/vehicles/{vin}/charging/battery-care"
            )
            return data if isinstance(data, dict) else {}
        except APIError as err:
            if err.status == 404:
                return {}
            raise

    async def get_battery_care_target(self, vin: str) -> dict[str, Any]:
        """v1.17.1 (Bruno seq 11) — Battery-care target SoC.

        ``GET /v1/vehicles/{vin}/charging/battery-care/target``
        Response: ``{"targetSocPercentage": int}``
        """
        from ..exceptions import APIError  # noqa: PLC0415
        try:
            data = await self._get(
                f"{_BASE}/v1/vehicles/{vin}/charging/battery-care/target"
            )
            return data if isinstance(data, dict) else {}
        except APIError as err:
            if err.status == 404:
                return {}
            raise

    async def get_charging_profiles(self, vin: str) -> dict[str, Any]:
        """v2.10.0 Group B - SEAT/CUPRA charging profiles (read-only).

        GET /v1/vehicles/{vin}/charging/profiles. Mirrors the Skoda
        ``SkodaClient.get_charging_profiles`` surface so the coordinator
        helper ``refresh_charging_profiles`` works against both brands
        without a brand switch. The response shape parsed by
        ``coordinator._parse_charging_profiles`` is the same for both.

        Best-effort: 404 / 403 returns ``{}`` so the coordinator keeps
        the previously cached profile state when the endpoint flaps.
        """
        try:
            data = await self._get(
                f"{_BASE}/v1/vehicles/{vin}/charging/profiles"
            )
        except APIError as err:
            if err.status in (401, 403, 404):
                return {}
            raise
        return data if isinstance(data, dict) else {}

    async def get_charging_modes(self, vin: str) -> dict[str, Any]:
        """v2.10.0 Group B - SEAT/CUPRA allowed charge modes list.

        GET /v1/vehicles/{vin}/charging/modes returns the backend-allowed
        charging mode strings. Used by the parser to populate
        ``available_charge_modes`` which then surfaces as an attribute
        on the ``charging_preferred_mode`` sensor.

        Best-effort: 404 / 403 returns ``{}``.
        """
        try:
            data = await self._get(
                f"{_BASE}/v1/vehicles/{vin}/charging/modes"
            )
        except APIError as err:
            if err.status in (401, 403, 404):
                return {}
            raise
        return data if isinstance(data, dict) else {}

    async def command_update_charging_settings(
        self,
        vin: str,
        target_soc: int | None = None,
        max_charge_current: str | None = None,
        auto_unlock_charge: bool | None = None,
    ) -> None:
        """v2.10.0 Group B - settable charge plan PUT.

        POST /v1/vehicles/{vin}/charging/actions/update-settings with a
        body containing any subset of {targetSOC_pct, maxChargeCurrentAC,
        autoUnlockPlugWhenCharged}. Fields are omitted from the payload
        when the caller passes ``None`` so users can update only one
        setting at a time.

        Backend rejects empty bodies with a 400, so we raise a clear
        ValueError here when every field is None.
        """
        body: dict[str, Any] = {}
        if target_soc is not None:
            body["targetSOC_pct"] = int(target_soc)
        if max_charge_current is not None:
            body["maxChargeCurrentAC"] = str(max_charge_current)
        if auto_unlock_charge is not None:
            # OLA accepts the explicit "on" / "off" enum on this endpoint.
            body["autoUnlockPlugWhenCharged"] = (
                "on" if auto_unlock_charge else "off"
            )
        if not body:
            raise ValueError(
                "update_charging_settings: at least one of target_soc, "
                "max_charge_current or auto_unlock_charge must be set"
            )
        await self._post(
            f"{_BASE}/v1/vehicles/{vin}/charging/actions/update-settings",
            json=body,
        )

    async def find_charging_stations(
        self,
        latitude: float,
        longitude: float,
        radius_m: int = 5000,
        max_results: int = 25,
    ) -> list[dict[str, Any]]:
        """v2.10.0 Group B - OLA public charging-point catalog.

        GET /v1/charging/points (no VIN) is the SEAT/CUPRA equivalent of
        the Cariad-BFF ``/charging-stations/v1/locations`` endpoint that
        powers ``find_charging_stations`` on the VW EU / Audi side.

        Returns up to ``max_results`` station dicts within ``radius_m``
        metres of the supplied coordinates. Field shapes vary across
        firmware so the list contents are passed through verbatim - the
        coordinator service consumer reads them as opaque dicts.

        Best-effort: any non-2xx returns an empty list so the calling
        service never raises into the polling loop. Compatible with the
        existing service contract (list of station dicts).
        """
        url = f"{_BASE}/v1/charging/points"
        params: dict[str, Any] = {
            "latitude": str(latitude),
            "longitude": str(longitude),
            "radiusInMeters": str(int(radius_m)),
            "maxResults": str(int(max_results)),
        }
        try:
            data = await self._get(url, params=params)
        except APIError as exc:
            _LOGGER.debug(
                "find_charging_stations (OLA): backend returned %s", exc
            )
            return []
        if isinstance(data, list):
            return data[: int(max_results)]
        if not isinstance(data, dict):
            return []
        # Try the known list keys defensively - OLA has shipped
        # ``points``, ``stations``, ``locations`` across firmware
        # revisions.
        for key in ("points", "stations", "locations", "data"):
            entries = data.get(key)
            if isinstance(entries, list):
                return entries[: int(max_results)]
        return []

    async def command_send_destination(
        self,
        vin: str,
        latitude: float,
        longitude: float,
        name: str,
        *,
        city: str = "",
        country: str = "",
        state: str = "",
        street: str = "",
        house_number: str = "",
        zip_code: str = "",
        poi_provider: str = "vagOlaIntegration",
    ) -> None:
        """v1.17.1 (#36, Bruno seq 34) — Send destination to vehicle nav.

        Endpoint: ``PUT /v1/users/vehicles/{vin}/destination``
        Note the URL pattern omits ``{userId}`` — Bruno-verified literal.
        Body is a JSON ARRAY (not object) of destination dicts.

        We send a single destination per call; the API supports a list
        but most automations send one address at a time.

        ️ [Inference] — only Bruno cites this URL; pycupra source
        doesn't have a destination endpoint we could cross-validate
        against. Ship behind a capability gate (``command_send_destination``
        cap-id) plus per-call exception handling so a single 404 doesn't
        wreck other commands.
        """
        body = [{
            "address": {
                "city": city,
                "country": country,
                "state": state,
                "street": street,
                "houseNumber": house_number,
                "zipCode": zip_code,
            },
            "poiProvider": poi_provider,
            "geoCoordinate": {
                "latitude": latitude,
                "longitude": longitude,
            },
            "destinationName": name,
        }]
        url = f"{_BASE}/v1/users/vehicles/{vin}/destination"
        await self._request("PUT", url, json=body)
