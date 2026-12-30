# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Volkswagen EU API client — emea.bff.cariad.digital."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Iterator
import contextlib
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .._mbb import MbbOperationList

from .._util import (
    compute_connection_state,
    drop_charge_sentinel,
    drop_odometer_sentinel,
    first_not_none,
    safe_float,
    safe_int,
)
from ..exceptions import (
    APIError,
    AuthenticationError,
    CommandFailureReason,
    PortalSessionExpiredError,
    SpinError,
    VehicleCommandError,
)
from ..models import BRAND_VW_EU, MYAUDI_APP_VERSION, VehicleData
from .base import CariadBaseClient

_LOGGER = logging.getLogger(__name__)

# #2161 — set around ONE command call by the coordinator when the normal path
# goes first on an Audi entry that also has the Car-Net channel armed. While it
# is set, ``_mbb_command_target()`` answers None, so every command method takes
# its normal (BFF) branch. A ContextVar and not a client flag, because commands
# of different classes run in parallel on the same client.
_NORMAL_PATH_FIRST: ContextVar[bool] = ContextVar("vag_normal_path_first", default=False)


@contextlib.contextmanager
def normal_command_path_first() -> Iterator[None]:
    """Make the commands awaited inside this block take the normal path."""
    token = _NORMAL_PATH_FIRST.set(True)
    try:
        yield
    finally:
        _NORMAL_PATH_FIRST.reset(token)

# Tyre wording inside a warning text (EN tyre/tire, DE Reifen*); word edges keep
# "entire"/"retire" out, and "Reifen" must start a word so "Fahrstreifen",
# "Seitenstreifen" and "greifen" stay out (a compound such as "Winterreifen" is
# then not matched either). Case-insensitive.
_TYRE_TEXT_RE = re.compile(r"\b(?:tyres?|tires?)\b|(?<![a-zäöüß])reifen", re.IGNORECASE)

_BASE = "https://emea.bff.cariad.digital"

# The core set below is the We Connect ``SelectiveStatusJob`` enum (androguard,
# com.volkswagen.weconnect 4.3.2: ``Lcom/volkswagen/common/utilsmodel/
# SelectiveStatusJob;`` = 21 members) PLUS ``lvBattery`` + ``tyrePressure``, which
# the current We Connect app no longer lists but which we keep on purpose: both are
# grounded (lvBattery parses ``lvBatteryStatus.value.batteryVoltage_V``, #23; tyre
# came in via cross-brand JOBS2QUERY) and the BFF ignores unknown job tokens, so
# keeping them is a harmless no-op on firmware that dropped them and still delivers
# 12V/tyre data on firmware that keeps them. NB: windowHeating / honkAndFlash /
# batteryHealthState are NOT part of this list: they are their own requests; do
# not add them here. parkingBrake IS a status job in the Audi app (myAudi 5.9.0,
# ``CapabilityStatusJob``, androguard) and is asked for below.
_SELECTIVE_STATUS_JOBS = ",".join([
    "access",
    # v2.11.0 (cross-brand upstream audit): activeVentilation job was
    # not requested but the parser at _parse_status reads from this
    # block - pre-v2.11.0 the field would have been None for any car
    # whose firmware doesn't ship ventilation data inside another sibling
    # block. audi_services.JOBS2QUERY lists it explicitly.
    "activeVentilation",
    "automation",
    "auxiliaryHeating",
    # 4.0.x (androguard, We Connect 4.3.2) — PHEVs (Golf/Passat GTE etc.) report
    # their parking-/pre-heater under a DISTINCT SelectiveStatusJob from the BEV
    # "auxiliaryHeating": "hybridCarAuxiliaryHeating" (verified enum member,
    # sibling of auxiliaryHeating above; fields hybridCarAuxiliaryHeating*). We
    # requested only the BEV variant, so PHEV aux-heat status was never fetched.
    # The BFF ignores job tokens a car doesn't support (proven: lvBattery/oilLevel
    # above are not in the 4.3.2 enum yet reads still succeed), so this is safe
    # cross-firmware.
    "hybridCarAuxiliaryHeating",
    "batteryChargingCare",
    # v2.11.0: also missing - batterySupport, chargingProfiles,
    # chargingTimers per audi_services.JOBS2QUERY + CC-VW connector jobs.
    "batterySupport",
    "charging",
    "chargingProfiles",
    "chargingTimers",
    "climatisation",
    "climatisationTimers",
    "departureProfiles",
    "departureTimers",
    "fuelStatus",
    # v1.12.0 (#23) — 12V starter battery status. Critical for older
    # vehicles with degrading 12V batteries that cause silent
    # API-no-response weeks before total failure. The CARIAD BFF
    # publishes voltage + warning state here on firmware that ships it.
    "lvBattery",
    "measurements",
    # v2.7.0b10 — Audi parity fix. Promoted from _v3_probes.py after
    # gap audit vs upstream confirmed both endpoints ship real
    # data on the standard /selectivestatus surface, we just never
    # asked for the job.
    "oilLevel",
    # The Audi app asks for the parking brake as a status job. An Audi S6 (C8)
    # does not answer it and the request is unharmed by that (HTTP 207, the
    # job is simply absent), so cars that do report it are the ones that gain.
    "parkingBrake",
    "tyrePressure",
    "readiness",
    "userCapabilities",
    "vehicleLights",
    "vehicleHealthInspection",
    "vehicleHealthWarnings",
])


def _find_flat(node: Any, key: str) -> Any:
    """Return the first value for *key* anywhere in the nested *node*.

    v2.15.1 — several flat BFF wire-keys (``petrolRange``, ``gasRange``,
    ``currentCngLevel_pct``, ``batteryCapacityNetto``, ``oilLevelResult``,
    ``engineStatus``, ``parkingBrakeStatus``, the per-corner ``*TireState`` /
    ``*TireErrorCode``…) are documented on the selectivestatus envelope, but
    the exact container under which a given firmware nests them is live-test
    gated (MED confidence per the 2.15.0 plan). A targeted depth-first scan
    for the exact key name is robust to placement without guessing the path,
    and returns the first non-container value found (matching the leaf-value
    semantics the rest of the parser relies on). Returns None if absent.
    """
    if isinstance(node, dict):
        if key in node and not isinstance(node[key], (dict, list)):
            return node[key]
        for val in node.values():
            found = _find_flat(val, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_flat(item, key)
            if found is not None:
                return found
    return None


# ── v2.19.1 (audit) — BFF command completion poll ──────────────────────────
# The CARIAD BFF 202-accepts a command, then runs it asynchronously against the
# vehicle. Without confirming, we report success on accept — so a command the
# vehicle later REJECTS looks successful (the #666 optimistic snap-back). We
# poll .../pendingrequests to a terminal status. Bounded so a slow backend can't
# hang the command; raises ONLY on an explicit failure for the matching id.
_BFF_CONFIRM_ATTEMPTS = 10
_BFF_CONFIRM_SLEEP_S = 3.0
_BFF_FAIL_STATES = frozenset(
    {"failed", "fail", "unsuccessful", "error", "errored", "rejected"}
)
_BFF_OK_STATES = frozenset(
    {"successful", "succeeded", "success", "completed", "done", "finished"}
)

# #2367 — a departure-timer time-of-day, e.g. "HH:MM" or the time part of an ISO
# datetime. Loose on hours (1-2 digits) to match both the recurring "HH:MM" and
# the split-out time of an ISO single-timer.
_HHMM_RE = re.compile(r"^\d{1,2}:\d{2}")


def _departure_timer_time_of_day(timer: dict[str, Any]) -> str | None:
    """Local ``"HH:MM"`` departure time from a ``climatisationTimersStatus`` entry.

    #2367 — newer PPE/MEB firmwares (Audi Q6 e-tron, RS e-tron GT) report
    departure timers only under ``climatisationTimersStatus``, in two shapes:

        recurringTimer: {"targetTime": "HH:MM", "startTime": ...}       (local)
        singleTimer:    {"targetDateTimeLocal": "...T07:30:00",          (local)
                         "targetDateTime": "...T06:30:00Z"}              (UTC)

    Returns the DEPARTURE (``target*``) time as local wall-clock, falling back to
    the start time. The UTC form is converted to HA-local so the shown time
    matches the car; anything that does not parse yields None, so the field stays
    null rather than showing a wrong time.
    """
    rec = timer.get("recurringTimer")
    if isinstance(rec, dict):
        tt = rec.get("targetTime") or rec.get("startTime")
        if isinstance(tt, str) and _HHMM_RE.match(tt.strip()):
            return tt.strip()[:5]
    single = timer.get("singleTimer")
    if isinstance(single, dict):
        # Local variants carry no tz ambiguity — take the time-of-day directly.
        for key in ("targetDateTimeLocal", "startDateTimeLocal"):
            val = single.get(key)
            if isinstance(val, str) and "T" in val:
                tod = val.split("T", 1)[1]
                if _HHMM_RE.match(tod):
                    return tod[:5]
        # UTC variants → convert to HA-local (follows the companion client's
        # lazy dt_util import; the api layer is otherwise HA-agnostic).
        for key in ("targetDateTime", "startDateTime"):
            val = single.get(key)
            if not isinstance(val, str) or not val.strip():
                continue
            try:
                dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
            except ValueError:
                continue
            try:
                from homeassistant.util import dt as dt_util  # noqa: PLC0415

                return dt_util.as_local(dt).strftime("%H:%M")
            except Exception:  # noqa: BLE001
                return dt.strftime("%H:%M")
    return None


# #2401 (@HWE70) — a charging/settings PUT can 200 and be silently discarded on
# PPE Audis (Q4 e-tron); it has no pendingrequests entry, so we confirm it by
# reading the stored setting back. Shorter window than the command poll above:
# this reads backend state, it does not wait on the car to actuate.
_SETTINGS_CONFIRM_ATTEMPTS = 4
_SETTINGS_CONFIRM_SLEEP_S = 2.0


def _iso_z_to_dt(value: Any) -> datetime | None:
    """Parse an ISO-8601 ``Z`` timestamp (carCapturedTimestamp) to an aware dt.

    Returns None for anything that is not a parseable timestamp string, so a
    caller can treat "no usable timestamp" as "cannot judge freshness".
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _settings_value_matches(got: Any, expected: Any) -> bool:
    """True if a read-back setting equals the written value (int-tolerant).

    The backend sometimes returns a numeric setting as a string; compare as
    ints when both sides parse, else fall back to equality.
    """
    gi, ei = safe_int(got), safe_int(expected)
    if gi is not None and ei is not None:
        return gi == ei
    return bool(got == expected)

# v4.7.11 — cap on the per-capability connected_services breakdown so a large
# capabilities array (scout #144 observed 54 items) can't bloat the diagnostic
# attribute payload.
_CONNECTED_SERVICES_CAP = 40


def _listable_cap_count(caps: list[Any]) -> int:
    """Capabilities the connected_services breakdown would list (dict, non-empty id)."""
    return sum(
        1 for c in caps
        if isinstance(c, dict) and isinstance(c.get("id"), str) and c.get("id")
    )

# #909 — cooldown for a gateway-DENIED MBB operationList. The denial is an
# enrolment/authorization verdict, so it only changes when the user fixes
# something in the brand app; 12 h matches the positive cache's TTL. A command
# pre-flight (force_refresh) bypasses it, so an explicit user action is never
# blocked by the cooldown.
#
# #584 (@Mjukes) — do NOT read this TTL as "and then we ask again". Since the
# early-September change, the same denial also records the durable
# ``mbb_no_legacy_vins`` verdict, and on an entry whose primary channel is
# read-only (portal or volkswagen.de reads, MBB only for commands) the warm-up
# skips such a car outright, so the cooldown expiring changes nothing there. On
# an entry whose primary IS the MBB channel the periodic read does come back
# after the TTL. Both shapes exist, which is why neither the log line nor this
# comment may promise a timer: a fix is picked up on a restart, a reload or a
# command attempt in either case.
_MBB_OPLIST_DENY_TTL = timedelta(hours=12)

# v2.24.2 — the long cooldown above is only justified for the explicit
# ``gw.error.authentication`` verdict. It was also being applied to any bare
# 401/403, and those are not all permanent: an expiring session, a brief ACL
# hiccup or a gateway having a bad minute all look the same from here. Treating
# them as a 12 h verdict meant one unlucky response could keep a perfectly fine
# car silent for half a day. They get a short backoff instead, long enough to
# stop per-poll hammering and short enough to self-heal unattended.
_MBB_OPLIST_SOFT_DENY_TTL = timedelta(minutes=30)

# A closure that is not a door must not decide the door verdict, and a closure
# that is not a window must not decide the window verdict. #1950 established the
# rule on the portal mapper; the same mistake was live here, for six brands,
# because the bonnet and the boot ride in ``access.accessStatus.value.doors`` and
# the roof rides in ``…value.windows``. Measured before the fix: four closed
# doors plus an open bonnet reported ``doors_open=True``; a boot-only delivery
# reported it on no door evidence at all; an open roof reported four closed
# windows as open.
#
# Until this fix neither the bonnet nor the roof had ANY other outlet in this
# file — ``hood_open`` and ``sunroof_open`` were never written — so their only
# effect was to corrupt the aggregate they did not belong to. They now get their
# own fields rather than simply being dropped.
#
# A DENY-list, deliberately: an unrecognised member keeps counting as a door or a
# window, exactly as before, so a new backend spelling cannot silently vanish.
_EU_NON_DOOR_MEMBERS = frozenset({"trunk", "bonnet", "hood", "tailgate", "boot"})
_EU_ROOF_MEMBERS = frozenset(
    {"roofcover", "sunroof", "sunroofrear", "sunrooffront", "moonroof", "panoroof"}
)


def _eu_member(name: object) -> str:
    """Normalise an access-array member name for the membership tests above."""
    return "".join(ch for ch in str(name).lower() if ch.isalnum())

# #1590 — an Audi Q4 the BFF does not serve returns a STRUCTURED 404 on
# selectivestatus every poll, spamming the Error Reporter and hammering a dead
# endpoint. A "not served" 404 is more persistent than a bare 401 (30 min) but
# far less definitive than the explicit gw.error.authentication verdict (12 h),
# so back off 6 h and re-probe unattended. Require N consecutive structured 404s
# (== the coordinator's _FAILURE_TOLERANCE) so one unlucky response never
# silences a car that normally works.
_SELECTIVESTATUS_UNSERVED_STRIKES = 3
_SELECTIVESTATUS_UNSERVED_TTL = timedelta(hours=6)


_NOT_ENROLLED_CODE = 2104


def _is_not_enrolled_404(err: APIError) -> bool:
    """True only for HTTP 404 whose JSON body carries ``error.code == 2104``.

    #2145 / #922: the BFF answers ``{"error":{"info":"Car is not enrolled
    anymore.","code":2104,...}}`` for a car that left the account. The
    structured code decides, never the message text; a non-JSON or differently
    shaped body is simply not this case.
    """
    if err.status != 404:
        return False
    try:
        payload = json.loads(str(getattr(err, "body", "") or ""))
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error")
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    return isinstance(code, int) and not isinstance(code, bool) and code == _NOT_ENROLLED_CODE


def _owner_nickname(value: Any, vin: str) -> str | None:
    """Return the owner-set nickname, or ``None`` if absent / equal to the VIN.

    myAudi/CARIAD defaults a vehicle "nickname" to the raw VIN when the owner
    never renamed the car. That VIN guard therefore has to travel *with* the
    nickname into its own field: dropping the nickname from the model slot
    without this would merely relocate a full VIN into the nickname sensor.
    """
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if not trimmed or trimmed.upper() == vin.strip().upper():
        return None
    return trimmed


def _bff_request_id(resp: Any) -> str | None:
    """Extract the async request id from a BFF 202 command response."""
    if not isinstance(resp, dict):
        return None
    data = resp.get("data")
    candidates = [data] if isinstance(data, dict) else []
    candidates.append(resp)
    for obj in candidates:
        for key in ("requestID", "requestId", "id"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _bff_status_for(pend: Any, request_id: str) -> str | None:
    """Find the status of ``request_id`` in a pendingrequests response.

    Returns the raw status string, or ``None`` when the request isn't listed
    (not started yet / already cleared / unexpected shape)."""
    items: list[Any] = []
    if isinstance(pend, dict):
        for key in ("data", "requests", "pendingrequests", "pendingRequests"):
            val = pend.get(key)
            if isinstance(val, list):
                items = val
                break
    elif isinstance(pend, list):
        items = pend
    for it in items:
        if not isinstance(it, dict):
            continue
        rid = it.get("id") or it.get("requestID") or it.get("requestId")
        if rid is not None and str(rid) == str(request_id):
            st = it.get("status") or it.get("state")
            return str(st) if st is not None else None
    return None


# #442 — per-profile / per-location charging target SoC for VW EU + Audi.
# Field names below are grounded in We Connect 4.2.1 (androguard string dump of
# the Moshi model classes: ChargingProfile(id=...), targetSOC_pct /
# targetStateOfChargePercent, options.autoUnlockPlugWhenCharged, and the GPS
# pointer vehiclePositionedInProfileID). The exact live nesting varies by
# firmware, so both helpers are defensive: every known spelling is tried and
# anything absent is skipped -- a shape we have not seen never raises and never
# fabricates a value.
_CP_TARGET_SOC_KEYS: tuple[str, ...] = (
    "targetSOC_pct", "targetStateOfChargePercent", "targetStateOfChargePercentage",
    "targetStateOfChargeInPercent", "targetSoc", "targetSOC",
)


def _bff_profile_target_soc(p: dict[str, Any]) -> int | None:
    """A single profile's target SoC (%), tried at the profile level and under a
    nested ``options`` / ``settings`` block."""
    for src in (p, p.get("options"), p.get("settings")):
        if not isinstance(src, dict):
            continue
        for key in _CP_TARGET_SOC_KEYS:
            val = src.get(key)
            if isinstance(val, bool):
                continue
            if isinstance(val, (int, float)):
                return int(val)
    return None


def _parse_bff_charging_profiles(value: Any) -> dict[str, Any]:
    """Parse the CARIAD-BFF charging-profiles block into the SAME shape the
    Skoda/SEAT/CUPRA path produces, so the existing per-profile entities light up
    for VW EU / Audi too (#442). Returns ``{}`` on any unusable shape so callers
    keep their stale cache. Pure function -- safe to test in isolation."""
    out: dict[str, Any] = {}
    if not isinstance(value, dict):
        return out
    raw_profiles = value.get("chargingProfiles")
    if not isinstance(raw_profiles, list):
        raw_profiles = value.get("profiles")
    if not isinstance(raw_profiles, list):
        return out
    flat: list[dict[str, Any]] = []
    for p in raw_profiles:
        if not isinstance(p, dict):
            continue
        pid = p.get("id")
        if pid is None:
            pid = p.get("profileId") or p.get("profileID")
        opts = p.get("options")
        opts = opts if isinstance(opts, dict) else {}
        flat.append({
            "id": pid,
            "name": p.get("name") or p.get("profileName"),
            "target_soc_pct": _bff_profile_target_soc(p),
            "max_charging_current": p.get("maxChargingCurrent")
            or opts.get("maxChargingCurrent"),
        })
    if not flat:
        return out
    out["charging_profiles"] = flat
    out["charging_profiles_count"] = len(flat)
    # Active profile: prefer the backend's GPS-derived "which profile is the car
    # parked in" pointer (mirrors Skoda's currentVehiclePositionProfile), else the
    # explicitly-active id. Surfacing its target SoC is the #442 payoff.
    active_id = value.get("vehiclePositionedInProfileID")
    if active_id is None:
        active_id = value.get("activeProfileId")
    if active_id is not None:
        for entry in flat:
            if entry.get("id") is not None and str(entry["id"]) == str(active_id):
                if entry.get("target_soc_pct") is not None:
                    out["active_charging_profile_target_soc_pct"] = entry["target_soc_pct"]
                if entry.get("name"):
                    out["active_charging_profile_name"] = entry["name"]
                break
    return out


def leg3_refusal_kind(err: Exception) -> str | None:
    """Name what the gateway refused on an MBB action, from its BODY.

    Returns ``"client-identity"``, ``"schema"``, or ``None`` for anything we have
    not measured, which must keep propagating unchanged.

    Reads the raw ``body`` attribute and never ``str(err)``. The APIError message
    is deliberately redacted to the status plus a masked URL so that re-raising it
    cannot leak the body (#1355), so a marker matched against that string can
    never fire. v4.13.0 shipped exactly that mistake: both branches below were
    unreachable, and two reporters kept getting the bare 403 we had told them was
    fixed. ``exceptions.py`` states the rule for this very reason, and three sites
    in this file were the only ones ignoring it.

    This is a module-level function rather than a branch inside the handler so a
    test can drive the SAME code with a real ``APIError``. The test that was
    supposed to cover it re-implemented the branch over a plain string and pinned
    it with a source-text grep, which passed happily while the handler fed it a
    value that could not match.
    """
    body = (getattr(err, "body", "") or "").lower()
    if not body:
        return None
    if ("xid_app_vw" in body or "rolesandrights.unauthorized" in body
            or "auth.forbidden" in body
            # #584 (@panther7) — his lock refusal carries this code and
            # nothing else we were matching. It is the same wall: the wake
            # handler in this file has matched "security.9007" alongside
            # xid_app_vw since v4.7.x for exactly this grant gap, so the
            # code alone is enough and we never have to ask a reporter for
            # a description our own logging deliberately does not print.
            or "security.9007" in body):
        return "client-identity"
    if "gw.error.validation" in body:
        return "schema"
    return None


def raise_if_leg3_refusal(err: Exception, command_name: str) -> None:
    """Raise a :class:`VehicleCommandError` naming what the gateway refused.

    Returns without raising when the body is one we have NOT measured, so the
    caller must re-raise. Hiding an unmeasured failure behind a reassuring
    sentence would turn a new fault into a silent one.

    Both MBB command paths call this. v4.13.0 put the classification inline in
    ``_command_mbb_op`` only, which covers climate, charge and the timers, while
    the lock and unlock path in ``_command_rlu_mbb`` had no handler on its leg-3
    action at all. So the reporter whose lock was refused got the same raw 403 a
    third time, in a release that credited him for the fix. One function, two
    call sites, rather than the prose duplicated next door (#584).
    """
    kind = leg3_refusal_kind(err)
    if kind == "client-identity":
        # The gateway accepted the S-PIN and then refused the client identity.
        # Nothing the owner can change: the licence was ACTIVATED, the
        # operationList granted the operation, and the S-PIN handshake
        # completed. A capture of the official app (4.6.4) shows it
        # authenticating purely as a CARIAD/BFF client with an attested token
        # and no MBB scope, so for such a car the command most likely never
        # travels this plane at all, and there is no setting that opens it.
        raise VehicleCommandError(
            command_name,
            "the car's gateway accepted your S-PIN and then refused "
            "this integration's client identity for commands. This is "
            "not your password, your S-PIN or your subscription \u2014 all "
            "three checked out. Some cars only accept commands from the "
            "manufacturer's own app, which authenticates in a way an "
            "open-source client cannot reproduce. Reads are unaffected.",
            # #584 (@panther7) \u2014 the kind was measured four lines up and then
            # thrown away, so the coordinator logged "classified as unknown"
            # directly above this sentence. Passing it keeps the markers in
            # ``leg3_refusal_kind`` as their single home while the verdict
            # travels with the error. NOT ``ATTESTATION_LOCKED``, which marks
            # the control unavailable for 24 h: this is a grant gap, not a
            # device-attestation challenge, and hiding his Lock button is a
            # change nobody asked for.
            failure_reason=CommandFailureReason.CLIENT_IDENTITY_REFUSED,
        ) from err
    if kind == "schema":
        # Observed on a 2017 car for setSettings carrying
        # targetStateOfChargeInPercent: the gateway validates the body against
        # this service's (older) schema BEFORE the permission check, so this
        # says the field is not in that car's schema, NOT that the operation is
        # forbidden. That reporter's operationList lists P_SETTINGS as granted,
        # which is why we do not hide the control.
        raise VehicleCommandError(
            command_name,
            "the car rejected the request as invalid rather than "
            "forbidden \u2014 this model's service version most likely does "
            "not accept this setting at all, even though your account "
            "is allowed to send it. Other commands are unaffected.",
            # The comment above says it: the account IS allowed to send this,
            # the car's older schema is what rejects it. That is what
            # ``WRONG_API_PROFILE`` means ("newer model uses a different
            # endpoint version"), and it is one of the members that records the
            # cause without touching availability \u2014 which is why the line above
            # can say "we do not hide the control" and now be true of the stat
            # as well as of the prose.
            failure_reason=CommandFailureReason.WRONG_API_PROFILE,
        ) from err


def body_has_marker(err: Exception, marker: str) -> bool:
    """True when the response BODY of *err* carries *marker*.

    Same reason as :func:`leg3_refusal_kind`: because the APIError message is
    redacted, the S-PIN-locked detection that tested the string never fired
    either, so a user whose S-PIN was locked got a generic failure instead of
    being told what to do about it.
    """
    return marker.lower() in (getattr(err, "body", "") or "").lower()

class VWEUClient(CariadBaseClient):
    """VW EU / WeConnect client — emea.bff.cariad.digital.

    Also serves as base for AudiClient (same endpoints, extra auth).
    Data paths documented in docs/research/VAG_GROUP_ECOSYSTEM.md.
    """

    # v4.7.12 (#584) — Home Assistant instance locale, pushed in by the
    # coordinator (fail-soft setattr) and inherited by the MBB sub-connectors;
    # the market-segment fallback reads ``_ha_country``.
    _ha_country: str = ""
    _ha_language: str = ""

    def __init__(self, session: Any, email: str, password: str, spin: str = "") -> None:
        super().__init__(session, BRAND_VW_EU, email, password, spin)
        # v2.1.0 (HomeRegion full wire-in) — per-VIN base URL cache.
        # Hydrated by ``get_vehicles`` after garage discovery; consumed
        # by ``_base_for_vin``. Empty dict → ``_base_for_vin`` falls
        # back to the default ``_BASE`` (EU/standard accounts, 99% of
        # users). Non-empty entries override per-VIN for non-EU /
        # imported / region-routed vehicles (closes the long-standing
        # plumbing gap for issue #75 + EXTERNAL_BLOCKED Track 3).
        self._vehicle_bases: dict[str, str] = {}
        # v2.1.0 — eager-init the HomeRegion cache so mypy strict
        # doesn't complain about ``hasattr``/redefine patterns. The
        # cache is shared across ``_resolve_home_regions`` (called by
        # ``get_vehicles``) and ``command_wake``'s MBB fallback.
        from .._home_region import HomeRegionCache  # noqa: PLC0415
        self._home_region_cache: HomeRegionCache = HomeRegionCache()
        # #2756 (@TheCableGuy99) — how many pendingrequests polls the command
        # confirm loop runs before reporting unconfirmed. Default is the fixed
        # 10 (x 3 s = 30 s); the coordinator raises it from the user's seconds
        # option (CONF_CONFIRM_TIMEOUT_S) for cars that wake slowly. Read in
        # ``_await_bff_command`` via getattr so a test that builds the client with
        # ``__new__`` (bypassing this init) falls back to the module default.
        self._confirm_attempts: int = _BFF_CONFIRM_ATTEMPTS

    def _base_for_vin(self, vin: str) -> str:
        """v2.1.0 — return per-VIN base URL or default ``_BASE``.

        Sync helper because the cache is pre-populated by ``get_vehicles``.
        Pre-v2.1.0 the integration hardcoded ``_BASE`` for every URL,
        which 403'd vehicles imported from non-EU regions or US-spec
        VW EU models. Now: any VIN whose ``mal-1a`` discovery returned
        a non-default ``baseUri.content`` routes through that base
        instead. Cache TTL is 7 days (set in ``HomeRegionCache``).

        Defensive ``getattr`` access — tests that bypass ``__init__``
        via ``VWEUClient.__new__`` won't have ``_vehicle_bases`` set,
        and the fallback to ``_BASE`` is exactly what we want anyway.
        """
        bases: dict[str, str] = getattr(self, "_vehicle_bases", {})
        return bases.get(vin, _BASE)

    def _garage_base(self) -> str:
        """Return the account garage base; regional subclasses may override."""
        return _BASE

    async def get_vehicles(self) -> list[str]:
        """Return list of VINs from the CARIAD garage."""
        # v2.14.0 — OPT-IN website-authproxy mode (read-only beta). When the
        # user explicitly chose it, VINs come from the authproxy relations
        # endpoint, not the BFF. Routed first + identically to the EU Data Act
        # portal below; dormant (proxy is None) for every other entry.
        web = getattr(self, "_website_proxy", None)
        if web is not None:
            # v2.15.13 — proactively roll the SSO before it silently lapses
            # (debounced; never raises). Keeps our #1 read-path hedge alive.
            await web.maybe_roll()
            try:
                web_vins: list[str] = await web.list_vehicle_vins()
            except AuthenticationError:
                await web.refresh()
                web_vins = await web.list_vehicle_vins()
            return web_vins

        # v2.12.0 — EU Data Act portal mode: the token-based CARIAD garage
        # is dead for VW EU, so VIN enumeration also has to come from the
        # portal (not just get_status). Without this the coordinator's
        # get_vehicles hits the dead BFF, gets nothing, and the entry ends
        # in setup_retry with "No vehicles found" even though the portal
        # login succeeded (surfaced by swebachus on #388).
        portal = getattr(self, "_eu_portal", None)
        if portal is not None:
            vins: list[str]
            try:
                vins = await portal.list_vehicle_vins()
            except AuthenticationError:
                # v2.13.0 — device-code/QR entries store no password; a 401
                # means the bearer expired → refresh it (re-injects a fresh
                # token into the connector). Legacy cookie entries re-scrape.
                if self._tokens and self._tokens.strategy == "device_grant_portal":
                    await self._refresh_tokens()
                else:
                    await portal.login(self._email, self._password)
                # b12 (#1340 @cyrano330) — a 401 on the SECOND enumeration, after
                # we already refreshed/re-logged-in, means the portal refuses to
                # authorise an otherwise-valid session (the IDK + portal logins
                # both succeeded). Mark it distinctly so the coordinator surfaces
                # the session-expired repair instead of "wrong password". A
                # genuinely bad credential fails at portal.login() above and never
                # reaches here.
                try:
                    vins = await portal.list_vehicle_vins()
                except AuthenticationError as err2:
                    raise PortalSessionExpiredError(str(err2)) from err2
            # Best-effort nickname enrichment from the relation endpoint.
            # The portal's ``relation.vehicleNickname`` is owner-typed free
            # text, so it belongs in its own ``nickname`` slot and never in
            # ``model``: the model reaches public reporter issue titles, the
            # HA device name and every entity_id. ``model`` stays present
            # (as None) because the debug log below subscripts m["model"].
            self._vehicle_metadata: dict[str, dict[str, Any]] = {}
            for pvin in vins:
                nick = await portal.get_relation_nickname(pvin)
                if nick:
                    self._vehicle_metadata[pvin] = {
                        "model": None,
                        "nickname": _owner_nickname(nick, pvin),
                        "model_year": None,
                    }
            if not vins:
                _LOGGER.warning(
                    "EU Data Act portal: login OK but the portal returned "
                    "no vehicle. Two common causes: (1) if you recently "
                    "changed your S-PIN or account settings, the brand may "
                    "require you to re-confirm as the primary user (Hauptnutzer) "
                    "in the brand app before it lists the car again; (2) the "
                    "data-sharing / continuous data request for this car is not "
                    "enabled yet on the VW data portal. Either way it can take a "
                    "while to propagate before the car reappears — your login is "
                    "fine, so this is not a credentials problem."
                )
            return cast(list[str], vins)

        # v2.15.0 — durable MBB strategy: the token-based CARIAD garage is
        # dead/attestation-gated for VW EU, so enumerate VINs via the legacy
        # MBB usermanagement endpoint with the durable MBB bearer (NOT the BFF,
        # and NOT self._get — that would send the bearer to the dead BFF host).
        if self._tokens and self._tokens.strategy == "mbb":
            return await self._get_vehicles_via_mbb()

        # b15 — garage-list resilience. myAudi 5.7.0 refactored the garage list
        # from ``/vehicle/v1/vehicles`` to ``/vehicles`` (a new garageinformation
        # module); CARIAD may eventually deprecate the old path. If the primary
        # BFF list fails (e.g. a future 404 on the retired path), don't die: for
        # Audi the vgql userVehicles list lives on a DIFFERENT host
        # (app-api.*.my.audi.com) and enumerates the whole account garage, so fall
        # back to it instead of returning no cars. Previously a 404 here raised
        # APIError BEFORE the vgql merge below could run, so get_vehicles() died
        # hard for Audi the moment the legacy path went away.
        try:
            data = await self._get(f"{self._garage_base()}/vehicle/v1/vehicles")
        except APIError as err:
            _LOGGER.warning(
                "VAG: BFF garage list failed (HTTP %s) — falling back to the vgql "
                "userVehicles enumeration.", getattr(err, "status", "?"),
            )
            await self.fetch_images()  # best-effort; populates self._image_data
            fb_vins = [v for v in (getattr(self, "_image_data", {}) or {}) if v]
            if fb_vins:
                _LOGGER.info(
                    "VAG: recovered %d vehicle(s) from the vgql garage after the "
                    "BFF list failed.", len(fb_vins),
                )
            return fb_vins
        vehicles: list[dict[str, Any]] = data.get("data", [])

        # Cache nickname/model per VIN — used in _parse_status to set device name
        # CARIAD returns: nickname (user-set in app), model, modelYear
        #
        # Privacy guard: the owner-set "nickname" is person-typed free text,
        # not a model designation, so it is NOT a _pick_model candidate. It
        # used to head that tuple, which put it in ``d.model`` and from there
        # into the public Vehicle Data Scout / Error Reporter issue titles,
        # the HA device name and every entity_id for the car. It now goes to
        # its own ``nickname`` slot (a redacted diagnostics key that already
        # has its own sensor). The ==VIN check stays on the model fields too,
        # since CARIAD has shipped the VIN in those as well.
        # (_reporter_pipeline._safe_model is the hard backstop, but filtering
        # here keeps device names + diagnostics clean too.)
        def _pick_model(v: dict[str, Any], vin: str) -> str | None:
            vin_u = vin.strip().upper()
            for candidate in (
                v.get("model"),
                v.get("carModel"),
            ):
                if not isinstance(candidate, str):
                    continue
                trimmed = candidate.strip()
                if trimmed and trimmed.upper() != vin_u:
                    return trimmed
            return None

        self._vehicle_metadata = {
            v["vin"]: {
                "model": _pick_model(v, v["vin"]),
                # Owner-typed name, kept OUT of the model slot (see above).
                "nickname": _owner_nickname(
                    v.get("nickname") or v.get("vehicleNick"), v["vin"]
                ),
                "model_year": v.get("modelYear") or v.get("model_year"),
                # #1538 — VW's own drivetrain classification for the car, e.g.
                # "CARNET_ENROLLMENT_APPLICATION:ICE" on a Golf GTD. Applied as an
                # additive drivetrain hint in _parse_status so an ICE car with an
                # empty telemetry feed is still typed has_combustion=True.
                "allocation_type": v.get("carnetAllocationType"),
            }
            for v in vehicles if v.get("vin")
        }
        # Filter unsupported platforms — prevents repeated 400 errors for legacy/PPC vehicles
        # enrollmentStatus: GDC_MISSING = vehicle not enrolled in digital services
        # devicePlatform: UNKNOWN = platform not supported by CARIAD BFF
        _UNSUPPORTED_ENROLLMENT = {"GDC_MISSING", "UNKNOWN", "NOT_ENROLLED"}
        _UNSUPPORTED_PLATFORM   = {"UNKNOWN"}

        supported: list[dict] = []
        skipped:   list[str]  = []
        for v in vehicles:
            vin = v.get("vin")
            if not vin:
                continue
            enrollment = v.get("enrollmentStatus", "")
            platform   = v.get("devicePlatform", "")
            if enrollment in _UNSUPPORTED_ENROLLMENT or platform in _UNSUPPORTED_PLATFORM:
                skipped.append(f"{vin[-6:]} [{enrollment}/{platform}]")
            else:
                supported.append(v)

        if skipped:
            _LOGGER.info(
                "VAG: skipping %d vehicle(s) with unsupported platform: %s",
                len(skipped), ", ".join(skipped),
            )

        vins = [v["vin"] for v in supported if v.get("vin")]
        if vehicles:
            # field NAMES only — values can carry the VIN/nickname (PII); the
            # debug intent is "which keys did CARIAD return".
            _LOGGER.debug(
                "VAG vehicles raw fields (first car): %s",
                sorted(vehicles[0].keys()),
            )
        _LOGGER.debug(
            "Found %d vehicle(s): %s",
            len(vins),
            {k[-6:]: m["model"] for k, m in self._vehicle_metadata.items()},
        )

        # v2.1.0 — HomeRegion full wire-in. Resolve per-VIN base URLs
        # in parallel, populate the cache that ``_base_for_vin`` reads.
        # Each call is best-effort — ``resolve_home_region`` returns
        # ``DEFAULT_BASE`` on any failure so the integration never
        # blocks on an optional discovery hop. Closes EXTERNAL_BLOCKED
        # Track 3 + Issue #75 plumbing.
        await self._resolve_home_regions(vins)

        # Fetch render images via shared base method (best-effort)
        await self.fetch_images()

        # Discovery from the vgql userVehicles list — it enumerates the WHOLE
        # account garage, so a car the modern BFF vehicle-list omits still shows,
        # with its model / year / render carried by the vgql. (audi_connect uses
        # this list as its primary source; we merge in anything the BFF missed.)
        # Per-VIN reads the BFF can't serve fail-soft, so the car appears with its
        # master data even if live telemetry is thin.
        for _seed_vin in getattr(self, "_image_data", {}) or {}:
            if _seed_vin and _seed_vin not in vins:
                _LOGGER.info(
                    "Audi: adding %s from the vgql garage (not in the BFF list)",
                    _seed_vin[-6:],
                )
                vins.append(_seed_vin)

        return vins

    async def _resolve_home_regions(self, vins: list[str]) -> None:
        """v2.1.0 — populate ``self._vehicle_bases`` from discovery.

        Reuses the existing ``HomeRegionCache`` instance lazily created
        by ``command_wake`` if it ran first; otherwise creates one. The
        7-day cache TTL means subsequent ``get_vehicles`` calls during
        the same HA session are essentially free (one dict lookup per
        VIN). Best-effort everywhere — failure is logged at DEBUG and
        the affected VIN falls through to ``_BASE``.
        """
        from .._home_region import resolve_home_region  # noqa: PLC0415
        import asyncio  # noqa: PLC0415

        async def _one(vin: str) -> tuple[str, str]:
            try:
                base = await resolve_home_region(
                    self, vin, cache=self._home_region_cache,
                )
            except Exception:  # noqa: BLE001
                base = _BASE
            return vin, base

        results = await asyncio.gather(
            *[_one(v) for v in vins],
            return_exceptions=True,
        )
        for r in results:
            if isinstance(r, BaseException):
                continue
            vin, base = r
            if base != _BASE:
                self._vehicle_bases[vin] = base

    async def get_capabilities(self, vin: str) -> dict[str, Any]:
        """Return CARIAD BFF capabilities document for *vin*.

        Endpoint identical for VW EU + Audi (same backend, different brand
        token). The JSON shape is roughly:
            {"capabilities": [{"id": "honkAndFlash", "status": [...]}, ...]}

        Failure raises ``APIError`` — caller should swallow it because
        capabilities are best-effort metadata, never load-bearing.
        """
        data = await self._get(f"{self._base_for_vin(vin)}/vehicle/v1/vehicles/{vin}/capabilities")
        return data if isinstance(data, dict) else {}

    async def get_trip_statistics(
        self, vin: str, kind: str = "shortTerm"
    ) -> dict[str, Any]:
        """v1.14.0 (#24) — Trip Stats from CARIAD-BFF.

        ``kind`` is ``"shortTerm"`` (per-ignition-cycle trips, "Seit Start")
        or ``"longTerm"`` (since-last-reset aggregates, "Seit Tanken /
        Gesamt"). Both return a list under ``tripDataList.tripData[]`` —
        callers sort by ``overallMileage`` descending and take ``[0]`` as
        the most recent trip (the audi #113 "aggregate-in-state"
        convention).

        Per-trip fields (verified across upstream, upstream,
        davidgiga1993/AudiAPI, ioBroker/vw-connect):
        - ``timestamp`` (ISO 8601 UTC) — trip end time
        - ``mileage`` (km) — distance of this trip
        - ``startMileage`` / ``overallMileage`` (km) — odometer at start/end
        - ``traveltime`` (minutes)
        - ``averageSpeed`` (km/h)
        - ``averageFuelConsumption`` (l/100 km × 10 — divide by 10)
        - ``averageElectricEngineConsumption`` (kWh/100 km × 10)
        - ``averageAuxConsumerConsumption`` (kWh/100 km × 10, often missing)

        Returns the raw response dict so the coordinator can parse + cache.
        Returns an empty dict if the response is not a JSON object (defensive
        against backend edge-cases — best-effort, never raises into the
        polling loop).

        Subscription-required (Audi connect Plus / WeConnect Plus) — if
        the user lacks the entitlement the backend returns 403; the
        capability-filter Phase 3 (#56, v1.13.0) gates this from the
        platform side via ``cap_id_for(brand, "command_trip_stats")``.
        """
        url = f"{self._base_for_vin(vin)}/vehicle/v1/vehicles/{vin}/tripstatistics"
        data = await self._get(url, params={"type": kind})
        return data if isinstance(data, dict) else {}

    async def find_charging_stations(
        self,
        latitude: float,
        longitude: float,
        radius_m: int = 5000,
        max_results: int = 25,
    ) -> list[dict[str, Any]]:
        """v2.0.0 (Big-Bang) — POI lookup for nearby charging stations.

        Returns up to ``max_results`` station dicts within ``radius_m``
        metres of (``latitude``, ``longitude``). Each dict carries the
        raw backend fields (typically: ``id``, ``name``, ``address``,
        ``location``, ``operator``, ``maxPowerInKW``, ``connectorTypes``,
        ``availability``).

        Backed by the Cariad-BFF POI service:
        ``GET /charging-stations/v1/locations``
        (verified live against EU CARIAD-BFF as of 2026-05). The exact
        path varies by client version; we use the POI v1 schema
        documented by upstream/cc-vw
        v0.10.3 (April 2026).

        Defensive: if the backend returns 404 or a non-dict body the
        method returns an empty list so the calling service never
        raises into the polling loop.
        """
        # v2.15.0 — durable MBB tenants have no CARIAD-BFF POI access; never
        # send the MBB bearer to the BFF host. POI lookup is unsupported on
        # MBB, so return an empty list (the documented no-result shape).
        if self._tokens and self._tokens.strategy == "mbb":
            return []
        url = f"{_BASE}/charging-stations/v1/locations"
        params: dict[str, Any] = {
            "latitude": str(latitude),
            "longitude": str(longitude),
            "radiusInMeters": str(int(radius_m)),
            "maxResults": str(int(max_results)),
        }
        try:
            data = await self._get(url, params=params)
        except APIError as exc:
            _LOGGER.debug("find_charging_stations: backend returned %s", exc)
            return []
        if not isinstance(data, dict):
            return []
        # Try the two known list keys (BFF uses ``stations`` in some
        # tenants and ``locations`` in others — both observed live).
        for key in ("stations", "locations", "data"):
            v = data.get(key)
            if isinstance(v, list):
                return v[: int(max_results)]
        return []

    async def _fetch_trip_statistics(
        self, vin: str, base: str
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """Fetch shortTerm/longTerm/cyclic trip statistics, throttled + cached.

        Trip stats change per-ignition at most, and for the vast majority of
        cars post-lockdown the CARIAD-BFF ``tripstatistics`` endpoint is dead
        (404). Firing all three query types on EVERY poll (3 GETs) only spammed
        404s and polluted the parser-health telemetry. So we fetch at most once
        per hour per VIN and cache the raw responses, then reuse them on the
        polls in between — the downstream parse still runs every poll, so the
        trip fields never flicker to empty between fetches. (coordinator's
        ``refresh_trip_statistics`` does the guarded shortTerm+longTerm refresh
        for the sensor values; this keeps get_status()'s own parse cheap+quiet.)

        Best-effort throughout: any failure yields empty dicts so the parsers
        leave the trip fields at their dataclass defaults and never break a poll.
        """
        if not hasattr(self, "_trip_stats_raw_cache"):
            self._trip_stats_raw_cache: dict[
                str, tuple[datetime, dict[str, Any], dict[str, Any], dict[str, Any]]
            ] = {}
        cached = self._trip_stats_raw_cache.get(vin)
        now = datetime.now(tz=timezone.utc)
        if cached is not None and (now - cached[0]) < timedelta(hours=1):
            return cached[1], cached[2], cached[3]

        trip_short: dict[str, Any] = {}
        trip_long: dict[str, Any] = {}
        trip_refuel: dict[str, Any] = {}
        url = f"{base}/vehicle/v1/vehicles/{vin}/tripstatistics"
        try:
            with self._parser_job("trip_statistics"):
                short_answered = False
                try:
                    trip_short = await self._get(url, params={"type": "shortTerm"})
                    short_answered = True
                    trip_long = await self._get(url, params={"type": "longTerm"})
                except APIError as err:
                    # #1805 — the CARIAD-BFF tripstatistics endpoint is simply
                    # ABSENT (404) on most post-lockdown cars and whole model lines
                    # (the RS e-tron GT reporter's case). That is "this car has no
                    # trip cluster", not a parser failure, so a 404 must not pollute
                    # parser_stats["trip_statistics"] (.fail / .last_error) — the
                    # telemetry that flags genuinely broken parses. A real server
                    # error (5xx) or anything else still propagates and counts; the
                    # hourly cache below already stops the endpoint being re-hit.
                    if err.status != 404:
                        raise
                if not short_answered:
                    # #1805: the short-term request itself answered 404. The
                    # Audi app does not use that address at all; it reads the
                    # trips from ``/trips/<vin>/<type>/last``. Ask there before
                    # concluding that the car has no trips. Once the old address
                    # has answered the short-term request, nothing changes.
                    trip_short, trip_long, trip_refuel = (
                        await self._fetch_trips_app_route(vin, base)
                    )
                else:
                    # v2.10.0 — "cyclic" = since-refuel / since-recharge aggregator
                    # (an Energy-Dashboard building block). Newer-firmware capability;
                    # some pre-2024 vehicles 404 it, so treat a miss as a soft-fail.
                    try:
                        trip_refuel = await self._get(url, params={"type": "cyclic"})
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        # Cache whatever we got — including empties on a dead endpoint, so a 404
        # host is not re-hit every poll for the next hour.
        self._trip_stats_raw_cache[vin] = (now, trip_short, trip_long, trip_refuel)
        return trip_short, trip_long, trip_refuel

    @staticmethod
    def _trip_envelope(answer: Any) -> dict[str, Any]:
        """Bring an answer of the app's trip address into ``{"tripData": [...]}``.

        The app reads the trip (or a list of trips) under ``data``. The trip
        itself has the field names ``_parse_trip_statistics`` already reads
        (``tripEndTimestamp``, ``mileage_km``, ``travelTime`` ...). Anything
        that is not a trip gives an empty dict, so the reader leaves its fields
        alone.

        #2136: the app's address answers in final units (21.8 kWh/100 km as a
        float), unlike the older ``tripstatistics`` address whose averages are
        tenths. The answer is marked ``"units": "final"`` so the reader knows
        not to divide. A list is sorted newest first, so ``tripData[0]`` is the
        newest; a trip without a timestamp sorts last.
        """
        data = answer.get("data", answer) if isinstance(answer, dict) else answer
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            return {}
        trips = [
            t for t in data
            if isinstance(t, dict) and ("tripEndTimestamp" in t or "mileage_km" in t)
        ]
        if not trips:
            return {}
        trips.sort(key=lambda t: str(t.get("tripEndTimestamp") or ""), reverse=True)
        return {"tripData": trips, "units": "final"}

    async def _fetch_trips_app_route(
        self, vin: str, base: str
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """#1805: trip statistics over the addresses the Audi app uses.

        ``GET <base>/vehicle/v1/trips/<vin>/<type>/last`` with the type in lower
        case: ``shortterm``, ``longterm``, ``cyclic`` (myAudi 5.9.0, androguard:
        the request builders append ``/trips/``, the VIN, ``/``, the lower-cased
        trip type and ``/last``). The short-term request decides: a 404 there
        means the car has no trips on this address either and nothing more is
        asked. The other two types are optional, as ``cyclic`` always was.

        Not confirmed on a car.
        """
        # The three addresses are written out in full, one literal each, so
        # the Bruno drift check can pair every one with its example request.
        try:
            short = self._trip_envelope(
                await self._get(f"{base}/vehicle/v1/trips/{vin}/shortterm/last")
            )
        except APIError as err:
            if err.status != 404:
                raise
            return {}, {}, {}
        if not short:
            return {}, {}, {}
        # #1805 follow-up (RS e-tron GT reporter): ``recent_trips`` held one
        # trip because ``/last`` answers one. The same address without ``/last``
        # is the app's list of short-term trips. That list address is NOT
        # confirmed on a car: it is inferred from the ``/last`` form. So it is
        # optional and soft: any error, 404 or an answer that is not a list of
        # more than one trip keeps the single last trip, as before. It rides in
        # the hourly cache with the rest, so it is asked once per cache period.
        try:
            listed = self._trip_envelope(
                await self._get(f"{base}/vehicle/v1/trips/{vin}/shortterm")
            )
            if len(listed.get("tripData", ())) > 1:
                # The ``/last`` trip stays in, so a list that lags behind it
                # can never move the last-trip values back to an older trip.
                seen = {str(t.get("tripEndTimestamp")) for t in listed["tripData"]}
                missing = [
                    t for t in short.get("tripData", ())
                    if str(t.get("tripEndTimestamp")) not in seen
                ]
                short = self._trip_envelope({"data": missing + listed["tripData"]})
        except Exception:  # noqa: BLE001 - optional, a miss is not a failure
            pass
        rest: list[dict[str, Any]] = []
        for url in (
            f"{base}/vehicle/v1/trips/{vin}/longterm/last",
            f"{base}/vehicle/v1/trips/{vin}/cyclic/last",
        ):
            try:
                rest.append(self._trip_envelope(await self._get(url)))
            except Exception:  # noqa: BLE001 - optional, a miss is not a failure
                rest.append({})
        return short, rest[0], rest[1]

    async def get_status(self, vin: str) -> VehicleData:
        """Fetch full vehicle status via selectivestatus."""
        # v2.14.0 — OPT-IN website-authproxy mode (read-only beta). Routed
        # first + identically to the EU Data Act portal below; on a stale
        # cookie session the connector re-establishes it via refresh().
        # Dormant (proxy is None) for every other entry.
        web = getattr(self, "_website_proxy", None)
        if web is not None:
            # v2.15.13 — proactively roll the SSO before it silently lapses
            # (debounced to once per ~10 min; best-effort, never raises).
            await web.maybe_roll()
            try:
                web_data: VehicleData = await web.get_vehicle_data(vin)
            except AuthenticationError:
                await web.refresh()
                web_data = await web.get_vehicle_data(vin)
            # v3.0.0 — this path returns early, before the selectivestatus
            # capture below, so surface the raw vw.de responses here instead;
            # otherwise a vw.de reporter's diagnostics carries no raw data to
            # ground the location / auth issues (#923 / #966).
            self.last_raw_responses = dict(getattr(web, "last_raw_responses", {}))
            # #923/#1157 — surface the sole-mode probe outcomes too. Merged in
            # place, NOT rebound: the line above may replace
            # ``last_raw_responses`` because that one is re-populated per poll by
            # design (base.py:282), but ``probe_outcomes`` is a long-lived sink
            # that other code writes into — #1827's per-channel labels come from
            # ``gather_and_merge`` by way of the coordinator, which runs AFTER
            # every ``get_status`` in the same poll (coordinator.py:4620 before
            # :4777; :4436 before :4465 at setup). Rebinding here dropped the
            # previous poll's labels at the start of the next one and left the
            # download with no channel lines for the whole window in between,
            # which under that scheme reads as "not attempted". The proxy never
            # writes a ``channel:`` key itself — only ``_record`` does — so there
            # was nothing in the fresh copy to put them back. ``.update()`` is
            # also what every other path already does with a connector's outcomes
            # (base.py:624); this was the only unconditional rebind in the tree.
            # Lazy-init guarded the same way base.py:622 does it, because this
            # client is built via ``__new__`` without ``__init__`` throughout the
            # suite (see the note at :430) — the attribute can be absent, and a
            # bare ``.update()`` would raise where the old rebind quietly worked.
            if not isinstance(getattr(self, "probe_outcomes", None), dict):
                self.probe_outcomes = {}
            self.probe_outcomes.update(getattr(web, "probe_outcomes", None) or {})
            return web_data

        # v2.12.0 — EU Data Act portal mode (read-only fallback). When the
        # token-based BFF strategies are exhausted, the auth resolver
        # retains a cookie-based portal connector on ``self._eu_portal``.
        # Route the whole status fetch through it; on a stale cookie
        # session (401/403 surfaced as AuthenticationError) re-login once.
        portal = getattr(self, "_eu_portal", None)
        if portal is not None:
            try:
                data: VehicleData = await portal.get_vehicle_data(vin)
            except AuthenticationError:
                # v2.13.0 — device-code/QR: refresh bearer (no stored password);
                # legacy cookie entries re-scrape via login().
                if self._tokens and self._tokens.strategy == "device_grant_portal":
                    await self._refresh_tokens()
                else:
                    await portal.login(self._email, self._password)
                data = await portal.get_vehicle_data(vin)
            return data

        # v2.15.0 — durable MBB strategy: route the whole status read through
        # the legacy VSR endpoint with the MBB bearer + registered X-Client-Id.
        # Never falls through to the dead BFF for MBB entries.
        if self._tokens and self._tokens.strategy == "mbb":
            return await self._get_status_via_mbb_vsr(vin)

        # v2.1.0 — per-VIN base URL via HomeRegion lookup.
        base = self._base_for_vin(vin)
        url = f"{base}/vehicle/v1/vehicles/{vin}/selectivestatus"

        # #1590 — per-VIN backoff when the BFF persistently 404s selectivestatus
        # (this car simply is not served here). Lazy-init like the MBB deny cache
        # so parser unit tests that build the client via __new__ don't AttributeError.
        if not hasattr(self, "_selectivestatus_404_strikes"):
            self._selectivestatus_404_strikes: dict[str, int] = {}
        if not hasattr(self, "_selectivestatus_unserved_until"):
            self._selectivestatus_unserved_until: dict[str, datetime] = {}
        if not hasattr(self, "selectivestatus_unserved_vins"):
            # public so diagnostics can surface it, like mbb_no_legacy_vins
            self.selectivestatus_unserved_vins: set[str] = set()
        _ss_now = datetime.now(tz=timezone.utc)
        _ss_until = self._selectivestatus_unserved_until.get(vin)
        if _ss_until is not None and _ss_until > _ss_now:
            # Backed off: skip the dead read (and the parking/trip/SoH gap-fills
            # on the same base) and return no_data, so the coordinator's stale-
            # cache + supplementary-revive path degrades the car gracefully
            # instead of raising every poll (no Error Reporter spam, no hammering).
            _LOGGER.debug(
                "selectivestatus backoff active for %s; skipping BFF read",
                vin[-6:],
            )
            return VehicleData(vin=vin, no_data=True)

        # v2.8.0 quick win D — vehicle_status job covers the full
        # selectivestatus fetch (parser-health telemetry).
        with self._parser_job("vehicle_status"):
            try:
                raw: dict[str, Any] = await self._get(
                    url, params={"jobs": _SELECTIVE_STATUS_JOBS},
                )
            except APIError as err:
                if err.status != 404:
                    raise
                from .._mbb import is_cariad_wrapper_404  # noqa: PLC0415

                _ss_body = str(getattr(err, "body", "") or "")
                # Transient 404s must self-heal via the coordinator's existing
                # de-escalation — never count a strike or back off for them: the
                # generic-router "404 page not found" edge blip and the cariad
                # wrapper-404 (retry:true / upstream) are NOT "car not served".
                if "404 page not found" in _ss_body or is_cariad_wrapper_404(_ss_body):
                    raise
                # #2145 / #922: code 2104 "Car is not enrolled anymore" is
                # definitive, so back off on the FIRST hit (same 6 h as below),
                # warn once and record nothing for the Error Reporter.
                if _is_not_enrolled_404(err):
                    _ss_first = vin not in self.selectivestatus_unserved_vins
                    self._selectivestatus_unserved_until[vin] = (
                        _ss_now + _SELECTIVESTATUS_UNSERVED_TTL
                    )
                    self.selectivestatus_unserved_vins.add(vin)
                    _LOGGER.log(
                        logging.WARNING if _ss_first else logging.DEBUG,
                        "selectivestatus for %s: the backend reports this car "
                        "as no longer enrolled for this account; backing off "
                        "%dh. The car can be removed from the account or "
                        "disabled in Home Assistant",
                        vin[-6:],
                        int(_SELECTIVESTATUS_UNSERVED_TTL.total_seconds() // 3600),
                    )
                    return VehicleData(vin=vin, no_data=True)
                # A clean structured 404. Below the threshold, behave exactly as
                # before (raise) so a one-off still surfaces and the hard-failure
                # revive still runs; only a persistent run backs off.
                _ss_strikes = self._selectivestatus_404_strikes.get(vin, 0) + 1
                self._selectivestatus_404_strikes[vin] = _ss_strikes
                if _ss_strikes < _SELECTIVESTATUS_UNSERVED_STRIKES:
                    raise
                _ss_first = vin not in self.selectivestatus_unserved_vins
                self._selectivestatus_unserved_until[vin] = (
                    _ss_now + _SELECTIVESTATUS_UNSERVED_TTL
                )
                self.selectivestatus_unserved_vins.add(vin)
                _LOGGER.log(
                    logging.WARNING if _ss_first else logging.DEBUG,
                    "selectivestatus 404 x%d for %s — the BFF does not serve "
                    "this car; backing off %dh, reads resume automatically if "
                    "it becomes served",
                    _ss_strikes,
                    vin[-6:],
                    int(_SELECTIVESTATUS_UNSERVED_TTL.total_seconds() // 3600),
                )
                return VehicleData(vin=vin, no_data=True)
        # A successful read clears any accumulated backoff state for this VIN.
        self._selectivestatus_404_strikes.pop(vin, None)
        self._selectivestatus_unserved_until.pop(vin, None)
        self.selectivestatus_unserved_vins.discard(vin)

        # Parking position (separate endpoint)
        parking: dict[str, Any] = {}
        try:
            with self._parser_job("parking_position"):
                parking = await self._get(
                    f"{base}/vehicle/v1/vehicles/{vin}/parkingposition"
                )
        except Exception as exc:  # noqa: BLE001
            # Best-effort: parkingposition is a separate endpoint that is
            # attestation/ACL-closed (403 XID_APP_VW) for VW EU passenger cars
            # post-lockdown. Log at debug so a #923-class diagnostic shows the
            # attempt+failure instead of a silent gap.
            _LOGGER.debug(
                "parkingposition fetch failed for %s: %s",
                vin[-6:], type(exc).__name__,
            )

        # v2.7.0b11 — Trip statistics (separate endpoint, shortTerm/longTerm/
        # cyclic). Lifetime and last-trip stats live here, NOT in
        # selectivestatus. Throttled + cached once per hour per VIN so a dead
        # (404) endpoint is not hit on every poll — see _fetch_trip_statistics.
        trip_short, trip_long, trip_refuel = await self._fetch_trip_statistics(
            vin, base
        )

        # 4.0.x — battery State-of-Health. We Connect 4.3.2 reads it via the BFF
        # sub-job ``selectivestatus?jobs=batteryHealthState`` (RE 2026-08-12), NOT
        # inside the main selectivestatus bundle. Attestation-walled (403) for VW
        # EU passenger cars post-lockdown, but Audi device-grant reads serve it, so
        # this fetch gives Audi a real SoH sensor. Best-effort: a 403 (VW EU) or 404
        # (a car without the capability) leaves battery_soh_pct at its default and
        # never breaks the poll.
        soh_raw: dict[str, Any] = {}
        try:
            with self._parser_job("battery_health"):
                soh_raw = await self._get(url, params={"jobs": "batteryHealthState"})
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "batteryHealthState fetch failed for %s: %s",
                vin[-6:], type(exc).__name__,
            )

        d = self._parse_status(vin, raw, parking)
        self._parse_trip_statistics(d, trip_short, trip_long)
        # v2.10.0 - refuel-trip parse. Separate method to keep the
        # shortTerm + longTerm parser untouched and ship a focused diff.
        self._parse_refuel_trip(d, trip_refuel)
        # SoH from the batteryHealthState sub-job above (value lives at
        # ``stateOfHealth.ubeIndicator_pct``; parse_battery_health walks for it).
        if soh_raw:
            from .._authproxy import (  # noqa: PLC0415
                parse_battery_health,
                parse_usable_battery_capacity,
            )

            _soh = parse_battery_health(soh_raw)
            if _soh is not None:
                d.battery_soh_pct = int(round(_soh))
            # The same batteryHealthState body also carries usable (net) capacity
            # in kWh (myAudi 5.7.0 StateOfHealth.usableBatteryCapacity) — the same
            # quantity as batteryCapacityNetto. Use it only as a GAP-FILL source
            # for the existing battery_cap_kwh sensor: the main selectivestatus /
            # EU-DA value wins when present, but a car whose main bundle omitted
            # net capacity gets it from the health read instead of nothing.
            if d.battery_cap_kwh is None:
                _cap = parse_usable_battery_capacity(soh_raw)
                if _cap is not None:
                    d.battery_cap_kwh = _cap

        # v1.25.0 PR-G — MBB VSR Phase 2 read-side fallback (Golf 7 GTE
        # Tank-Level use case). Triggers when:
        #   1. Cariad-BFF returned no fuel_level (older PHEV firmware
        #      ships ``fuelStatus.rangeStatus = {error}`` with no
        #      ``currentFuelLevel_pct``)
        #   2. AND the VIN is known-MBB-backed via MBBBackendCache
        #      (was set by a previous wrapper-404 wake fallback in
        #      v1.21.0 Phase 1)
        # Then we GET the legacy MBB ``/fs-car/bs/vsr/v1/.../status``
        # endpoint and parse field IDs ``0x030103000A`` (tank %) +
        # ``0x0301030005`` (total range km). Defensive: any failure
        # leaves ``d.fuel_level`` at None — entity stays unknown.
        if d.fuel_level is None:
            try:
                await self._maybe_fill_from_mbb_vsr(vin, d)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "MBB VSR fallback failed for %s — leaving fuel_level None: %s",
                    vin[-6:], type(err).__name__,
                )

        # v1.9.0 — Vehicle Data Scout opt-in. Endpoint names match
        # ``EXPECTED_KEYS["volkswagen"]`` (Audi inherits the table via
        # AudiClient(VWEUClient) — same backend, same shape).
        self.last_raw_responses = {}
        if isinstance(raw, dict):
            self.last_raw_responses["selectivestatus"] = raw
        if isinstance(parking, dict):
            self.last_raw_responses["parkingposition"] = parking
        if isinstance(soh_raw, dict) and soh_raw:
            self.last_raw_responses["batteryHealthState"] = soh_raw

        # ── carCapturedTimestamp → connection_state (v1.8.12 Multi-Brand) ────
        # CARIAD-BFF returns ``carCapturedTimestamp`` on the .value of every
        # status sub-object — confirmed live in
        # `upstream/volkswagencarnet` issue #921 (ID.4 2025 dump):
        #   access.accessStatus.value.carCapturedTimestamp
        #   charging.chargingStatus.value.carCapturedTimestamp
        #   charging.batteryStatus.value.carCapturedTimestamp
        #   climatisation.climatisationStatus.value.carCapturedTimestamp
        #   measurements.{range,odometer,fuelLevel}Status.value.carCapturedTimestamp
        #   parkingposition.carCapturedTimestamp (separate endpoint)
        # The recursive walk in compute_connection_state() handles the
        # nested .value.carCapturedTimestamp paths without per-brand
        # configuration. AudiClient inherits this since it uses the same
        # selectivestatus endpoint via VWEUClient.
        d.connection_state, d.last_seen_at = compute_connection_state(raw, parking)

        return d

    def _mbb_command_target(self) -> "VWEUClient | None":
        """b12 — which connector runs MBB commands. On an MBB-PRIMARY entry
        that's ``self`` (behaviour unchanged). On a read-only primary (EU Data
        Act portal) with an armed MBB command channel it's that second
        connector. None → no MBB path (falls through to the BFF, as before).
        #2161 — also None inside ``normal_command_path_first()``: the caller
        wants this one command on the normal path, Car-Net stays armed behind it."""
        if self._tokens and self._tokens.strategy == "mbb":
            return self
        if _NORMAL_PATH_FIRST.get():
            return None
        return getattr(self, "_mbb_command", None)

    async def arm_mbb_command_channel(
        self, tokens: Any, client_id: str, vins: list[str], spin: str = "",
        fallback_only: bool = False,
    ) -> bool:
        """b12 — arm a durable-MBB command connector ALONGSIDE this client.

        Two modes:
        - ``fallback_only=False`` (b12, read-only primary, e.g. EU Data Act
          portal): MBB *is* the command channel — commands route through it
          while reads stay on the primary. Stored as ``self._mbb_command`` so
          ``_mbb_command_target()`` returns it.
        - ``fallback_only=True`` (b15, TWO-WAY device-grant primary, e.g. Audi
          Car-Net on the CARIAD BFF): the BFF stays the command primary; this
          connector is stored as ``self._mbb_fallback`` and used ONLY by the
          coordinator's BFF-refusal retry path. ``_mbb_command_target()`` is
          deliberately left untouched so normal commands keep hitting the BFF —
          no regression for a working two-way Audi; MBB only steps in when the
          BFF refuses (401/403).

        Builds a second VWEUClient on the shared session (MBB = bearer, no
        IDP-cookie clobber). Fail-soft → False leaves the slot None and the
        primary unaffected. Skipped if THIS client is already MBB-primary."""
        if not tokens or not getattr(tokens, "access_token", ""):
            return False
        if self._tokens and self._tokens.strategy == "mbb":
            return False
        try:
            cmd = VWEUClient(
                self._session, self._email, self._password, spin or self._spin,
            )
            # v2.17.1 (#666) — inherit the PRIMARY's brand so the MBB URL
            # {Brand}/{country} segment is correct for Audi Car-Net as well as
            # VW (the legacy fs-car bs/* catalog was extracted from the Audi
            # DEX; both share the mbboauth/mal-1a hosts). VW→VW is a no-op.
            cmd._brand = self._brand
            cmd.set_persisted_tokens(tokens)
            cmd._mbb_client_id = client_id or ""
            cmd._mbb_manual_vins = list(vins or [])
            # #584 — the fetched-role diagnostic runs on WHICHEVER connector hits
            # the operationList (here the command sub-connector), so inherit the
            # primary's test-cohort flag; otherwise the probe never fires for the
            # read-only-primary shape (VW-EU portal/vw.de + armed MBB channel).
            cmd._test_cohort = getattr(self, "_test_cohort", False)
            # #584 — and the HA instance country (market-segment fallback).
            cmd._ha_country = getattr(self, "_ha_country", "")
            if fallback_only:
                self._mbb_fallback: "VWEUClient | None" = cmd
                _LOGGER.info(
                    "VW Group Connect: MBB command FALLBACK armed alongside the"
                    " two-way primary (BFF commands first, MBB only on refusal)."
                )
            else:
                self._mbb_command = cmd
                _LOGGER.info(
                    "VW Group Connect: MBB command channel armed alongside the"
                    " read-only primary (commands → MBB, reads → primary)."
                )
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "VW Group Connect: could not arm MBB command %s (%s) —"
                " primary unaffected.",
                "fallback" if fallback_only else "channel", type(err).__name__,
            )
            if fallback_only:
                self._mbb_fallback = None
            else:
                self._mbb_command = None
            return False

    def mbb_fallback_connector(self) -> "VWEUClient | None":
        """b15 — the armed MBB *fallback* connector (two-way device-grant
        primary), or None. Consumed by the coordinator's BFF-refusal command
        retry. Distinct from ``_mbb_command_target()``, which stays None on a
        device-grant primary so normal commands keep hitting the BFF."""
        return getattr(self, "_mbb_fallback", None)

    async def command_lock(self, vin: str, spin: str = "") -> None:
        """Lock vehicle — separate endpoint (primary) with combined endpoint as
        404-fallback, each tried on both /vehicle/v1/ and /vehicle/v2/ paths.

        v1.8.8 (Session 3B): HTTP-404-only fallback via
        ``_post_command_with_fallback_paths``. Auth failures, rate limits
        and 5xx errors propagate so ``classify_command_failure`` handles them.

        v1.9.1 (#92, Audi S6 C8 2021): the CARIAD BFF returns
        ``403 spin_error`` for **lock too** on premium Audi models when no
        S-PIN is sent (same behaviour the unlock path had). The S-PIN, when
        configured, is now included in the lock-unlock payload exactly the
        same way as ``command_unlock``. When the user has no S-PIN
        configured the call still proceeds and may legitimately succeed
        on older / non-premium models that don't enforce the S-PIN
        requirement on lock.
        """
        # v2.15.0 — durable MBB strategy uses the classic Car-Net RLU flow
        # (3-leg S-PIN secure-token handshake + lock action), NOT the BFF.
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_rlu_mbb(vin, spin=spin, lock=True)
            return
        # v2.20.0 (E5) — the SEPARATE route is the only one the current apps
        # (We Connect 4.1.1 / myAudi 5.6.0) expose; the combined lock-unlock
        # route 404s. Make separate primary so we stop wasting a 404 round-trip
        # per command; keep combined as the 404-fallback (zero-cost insurance).
        primary_payload: dict[str, Any] = {}
        fallback_payload: dict[str, Any] = {"action": "lock"}
        if spin or self._spin:
            primary_payload["spin"] = spin or self._spin
            fallback_payload["spin"] = spin or self._spin
        await self._post_command_with_fallback_paths(
            vin,
            primary_suffix="access/lock",
            primary_payload=primary_payload,
            fallback_suffix="access/lock-unlock",
            fallback_payload=fallback_payload,
        )

    async def command_unlock(self, vin: str, spin: str = "") -> None:
        """Unlock vehicle — S-PIN required if set.

        Same v1/v2 + separate/combined dispatch as ``command_lock``.
        S-PIN, when present, is included in *both* the separate-endpoint
        (primary) payload and the combined-endpoint 404-fallback payload (the
        legacy unlock endpoint accepts the PIN in the body, the same way the
        SecToken-using SEAT/CUPRA flow does in v1.8.4).
        """
        # v2.15.0 — durable MBB strategy uses the classic Car-Net RLU flow.
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_rlu_mbb(vin, spin=spin, lock=False)
            return
        # v2.20.0 (E5) — separate route primary, combined as 404-fallback.
        primary_payload: dict[str, Any] = {}
        fallback_payload: dict[str, Any] = {"action": "unlock"}
        if spin or self._spin:
            primary_payload["spin"] = spin or self._spin
            fallback_payload["spin"] = spin or self._spin
        await self._post_command_with_fallback_paths(
            vin,
            primary_suffix="access/unlock",
            primary_payload=primary_payload,
            fallback_suffix="access/lock-unlock",
            fallback_payload=fallback_payload,
        )

    # The on/off settings the Audi app's climatisation start carries next to the
    # target temperature and the mode (myAudi 5.9.0, androguard:
    # ``SetClimatisationSettings$ActionDTO``). Note the 'z' in the second one.
    _CLIMATE_SETTING_FLAGS: tuple[str, ...] = (
        "climatisationWithoutExternalPower",
        "climatizationAtUnlock",
        "windowHeatingEnabled",
        "zoneFrontLeftEnabled",
        "zoneFrontRightEnabled",
        "zoneRearLeftEnabled",
        "zoneRearRightEnabled",
    )

    async def _climate_start_body_from_settings(self, vin: str) -> dict[str, Any] | None:
        """The climatisation start body built from the car's current settings.

        #912: the Audi app sends ``POST .../climatisation/start`` with the
        same body it uses to save the settings: what the car currently reports
        (target temperature with its unit, the on/off settings above, the
        mode, and the two nested settings for ventilation and auxiliary
        heating). The status reports the temperature as ``targetTemperature_C``;
        the request carries ``targetTemperature`` plus ``targetTemperatureUnit``.
        ``heaterSource`` and the capture time are status-only and not sent.

        A key the car does not report is not sent and nothing is forced. Only
        the mode falls back to ``comfort``, which the PPE body always carried.
        Returns ``None`` when the car reports no settings AND when the read
        fails: a failed read must never fail the start. With the PPE option on,
        ``None`` means the start goes out without a body, so a failed read on a
        car that does report settings sends no body either (not observed on a
        car yet).

        Not confirmed on a car: built from the app's request classes.
        """
        try:
            raw = await self._get(
                f"{self._base_for_vin(vin)}/vehicle/v1/vehicles/{vin}/selectivestatus",
                params={"jobs": "climatisation"},
            )
            settings = raw["climatisation"]["climatisationSettings"]["value"]
        except Exception:  # noqa: BLE001 - unreadable settings, the earlier body goes out
            return None
        if not isinstance(settings, dict) or not settings:
            return None
        body: dict[str, Any] = {}
        temp = settings.get("targetTemperature_C")
        if isinstance(temp, (int, float)) and not isinstance(temp, bool):
            body["targetTemperature"] = float(temp)
            body["targetTemperatureUnit"] = "celsius"
        for key in self._CLIMATE_SETTING_FLAGS:
            if isinstance(settings.get(key), bool):
                body[key] = settings[key]
        for key in ("activeVentilationSettings", "auxiliaryHeatingSettings"):
            nested = settings.get(key)
            if isinstance(nested, dict) and nested:
                body[key] = dict(nested)
        mode = settings.get("climatisationMode")
        body["climatisationMode"] = mode if isinstance(mode, str) and mode else "comfort"
        return body

    async def command_start_climate(
        self, vin: str, ppe_mode: bool = False
    ) -> None:
        """Start pre-conditioning — separate endpoint (primary) with combined
        404-fallback, each on v1/v2.

        Default target temperature 21°C and window heating enabled match
        the previous separate-endpoint payload — kept so behaviour does
        not regress when the combined endpoint isn't available.

        v1.14.0 (#29) — ``ppe_mode=True`` is for PPE/PPC cars (Q6 e-tron,
        A6 e-tron, RS e-tron GT Facelift, A3 2024+ PHEV). The coordinator
        gates it via the ``CONF_FORCE_PPE_CLIMATE`` option (Audi-only,
        user-overridable since auto-detection is unreliable).

        #912/#1403 — in that mode the body is the car's own climatisation
        settings when it reports them, and there is no body at all when it
        reports none. The 404 fallback to the combined endpoint still carries
        ``{"action": "start"}``.
        """
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_mbb_op(vin, "climate_start")
            return
        start_body: dict[str, Any] | None
        if ppe_mode:
            # #912/#1403, two A6 e-tron on 17.11.2026: the car that reports its
            # settings started with them sent back as the body (status
            # successful, confirmed in the app); the car that reports none
            # stayed in_progress with {climatisationMode: comfort}, as it did
            # before with the three-key body. Q6 e-tron owners report that a
            # start without a body works. So: the car's own settings, else no
            # body. None from the builder means "no body".
            start_body = await self._climate_start_body_from_settings(vin)
        else:
            start_body = {
                "targetTemperature": 21.0,
                "targetTemperatureUnit": "celsius",
                "climatisationWithoutExternalPower": True,
                "windowHeatingEnabled": True,
            }
        # v2.20.0 (E5) — separate route primary, combined as 404-fallback.
        await self._post_command_with_fallback_paths(
            vin,
            primary_suffix="climatisation/start",
            primary_payload=start_body,
            fallback_suffix="climatisation/start-stop",
            fallback_payload={"action": "start"},
        )

    async def command_start_climate_control(
        self,
        vin: str,
        *,
        temp_c: float | None = None,
        glass_heating: bool | None = None,
        seat_fl: bool | None = None,
        seat_fr: bool | None = None,
        seat_rl: bool | None = None,
        seat_rr: bool | None = None,
        climatisation_at_unlock: bool | None = None,
        climatisation_mode: str | None = None,
        ppe_mode: bool = False,
    ) -> None:
        """v2.10.0 - rich climate-start payload for CARIAD BFF.

        Body keys + types match the cariad-bff /climatisation/start
        endpoint contract: each is optional, the backend keeps the
        existing setting for any omitted field. Posts directly to the
        separate-endpoint path (not the combined start-stop endpoint)
        because the combined endpoint only accepts ``{"action": "start"}``
        without per-seat / mode extensions.

        For seat heating: if any of the four seat flags is supplied,
        all four zone flags are emitted (defaulting unspecified seats
        to ``False``). Mixed per-seat + None inputs are treated as
        ``False`` for the unspecified seats so the user always sends
        a coherent zone configuration to the backend.

        #912 (2026-07, Audi A6 e-tron PPE) — ``ppe_mode`` mirrors the gate
        ``command_start_climate`` already has.

        #912/#1403 — in ``ppe_mode`` the car's reported settings are the base
        and the caller's choices go on top. With NO setting given
        (temperature, glass heating, seats, at-unlock, mode all ``None``) and
        a car that reports no settings, the start goes out without a request
        body, as in ``command_start_climate``.
        """
        base = self._base_for_vin(vin)
        url = f"{base}/vehicle/v1/vehicles/{vin}/climatisation/start"
        nichts_gewaehlt = all(
            v is None
            for v in (
                temp_c, glass_heating, seat_fl, seat_fr, seat_rl, seat_rr,
                climatisation_at_unlock, climatisation_mode,
            )
        )
        body: dict[str, Any] = {}
        if ppe_mode:
            # #912: start from the car's own settings, as the Audi app does,
            # and lay the caller's choices over them below. On an A6 e-tron
            # this body started the climatisation (17.11.2026, #1403).
            reported = await self._climate_start_body_from_settings(vin)
            if reported is None and nichts_gewaehlt:
                # #912/#1403: a car that reports no settings and a call that
                # names none: no body at all. {climatisationMode: comfort}
                # stayed in_progress and failed on an A6 e-tron.
                resp = await self._post(url)
                await self._await_bff_command(vin, base, resp)
                return
            if reported is None:
                # Settings not readable: the earlier PPE rule. The temperature
                # is dropped rather than failing the whole command.
                temp_c = None
                if climatisation_mode is None:
                    climatisation_mode = "comfort"
            else:
                body = dict(reported)
                if "targetTemperature" not in reported:
                    # A car that reports no target temperature is sent none.
                    temp_c = None
        if temp_c is not None:
            # #752 audit — the CARIAD climatisation/start action takes
            # targetTemperature + targetTemperatureUnit (as our own simpler
            # climate paths at command_start_climate + command_set_climate_
            # temperature already do), NOT targetTemperatureInCelsius, which the
            # backend silently ignores → the target temp was never applied on
            # rich climate start.
            body["targetTemperature"] = float(temp_c)
            body["targetTemperatureUnit"] = "celsius"
        if glass_heating is not None:
            body["windowHeatingEnabled"] = bool(glass_heating)
        if any(s is not None for s in (seat_fl, seat_fr, seat_rl, seat_rr)):
            body["zoneFrontLeftEnabled"] = (
                bool(seat_fl) if seat_fl is not None else False
            )
            body["zoneFrontRightEnabled"] = (
                bool(seat_fr) if seat_fr is not None else False
            )
            body["zoneRearLeftEnabled"] = (
                bool(seat_rl) if seat_rl is not None else False
            )
            body["zoneRearRightEnabled"] = (
                bool(seat_rr) if seat_rr is not None else False
            )
        if climatisation_at_unlock is not None:
            # #752 audit — CARIAD spells this key with a 'z'
            # (climatiZationAtUnlock), even though the rest of the body uses 's'
            # (climatisationMode / climatisationWithoutExternalPower). The 's'
            # variant is silently dropped, so the at-unlock toggle was a no-op.
            body["climatizationAtUnlock"] = bool(climatisation_at_unlock)
        if climatisation_mode is not None:
            body["climatisationMode"] = str(climatisation_mode)
        resp = await self._post(url, json=body)
        # #912 (@Mirjam9, Audi A6 PPE) — the *basic* climate command confirms via
        # the pendingrequests poll, but this rich path used a raw _post and skipped
        # it, so an async backend rejection (e.g. the PPE E:CV.PA.31) surfaced as a
        # false "OK". Route it through the same confirmation the basic path already
        # trusts. Best-effort: only raises on an EXPLICIT terminal rejection, so it
        # can never regress a working command (a rejection whose payload shape we
        # can't yet sample just falls through to accept, exactly as today).
        await self._await_bff_command(vin, base, resp)

    async def command_stop_climate(self, vin: str) -> None:
        """Stop pre-conditioning — separate endpoint (primary), combined 404-fallback."""
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_mbb_op(vin, "climate_stop")
            return
        # v2.20.0 (E5) — separate route primary, combined as 404-fallback.
        await self._post_command_with_fallback_paths(
            vin,
            primary_suffix="climatisation/stop",
            primary_payload={},
            fallback_suffix="climatisation/start-stop",
            fallback_payload={"action": "stop"},
        )

    async def command_start_charging(self, vin: str) -> None:
        """Start charging — separate endpoint (primary), combined 404-fallback."""
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_mbb_op(vin, "charge_start")
            return
        # v2.20.0 (E5) — separate route primary, combined as 404-fallback.
        await self._post_command_with_fallback_paths(
            vin,
            primary_suffix="charging/start",
            primary_payload={},
            fallback_suffix="charging/start-stop",
            fallback_payload={"action": "start"},
        )

    async def command_stop_charging(self, vin: str) -> None:
        """Stop charging — separate endpoint (primary), combined 404-fallback."""
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_mbb_op(vin, "charge_stop")
            return
        # v2.20.0 (E5) — separate route primary, combined as 404-fallback.
        await self._post_command_with_fallback_paths(
            vin,
            primary_suffix="charging/stop",
            primary_payload={},
            fallback_suffix="charging/start-stop",
            fallback_payload={"action": "stop"},
        )

    async def command_flash(
        self,
        vin: str,
        latitude: float | None = None,
        longitude: float | None = None,
        duration_s: int = 10,
        honk: bool = False,
    ) -> None:
        """Flash the lights — CARIAD-BFF ``honkandflash`` endpoint.

        v2.15.5 — corrected from the invented ``vehicleLights/flash`` +
        ``{"action":"flash"}`` shape (which the BFF rejected with a flat
        ``400 Bad Request``) to the real We Connect EU contract, grounded
        in the decompiled We Connect EU app:

        - **Path**: ``/vehicle/v1/vehicles/{vin}/honkandflash`` (literal in
          classes3.dex; routed via ``_post_command`` so it inherits the
          v1→v2 404 fallback every other command uses).
        - **Body**: a ``HonkAndFlashParameters`` → JSON keys ``duration_s`` /
          ``mode`` / ``userPosition`` (the last nesting ``latitude`` /
          ``longitude``). ``duration_s`` is the @SerialName of the app's
          ``durationInSeconds`` field (grounded in the decoded APK).
        - **Mode**: the CARIAD ``HonkAndFlashParameters$Mode`` enum has
          exactly two members — ``HONK_AND_FLASH`` and ``FLASH_ONLY``.
          Those are the names of the CONSTANTS. On the wire the apps send
          the serial names: ``honkandflash`` and ``flash``. The enum
          serializer of myAudi 5.6.0 and of We Connect 4.2.1 is built with
          exactly those two, and accepts ``honkflash`` as a second spelling
          when reading. We flash only by default, so ``mode = "flash"``.
          The constant names were sent here before; an Audi S6 (C8)
          answered them with ``invalidPayload`` (4101).
        - **duration**: integer seconds; the app exposes a
          ``HonkAndFlashDuration`` config — 10 s is a safe default.

        The app's ``HonkAndFlashViewModel`` gates the command on a known
        position (it shows ``location_disabled_alert`` and blocks the call
        without a fix), so the BFF very likely requires ``userPosition``.

        A known position goes out with the FIRST request. In the apps
        ``userPosition`` is a required element of the request
        (``HonkAndFlashParameters`` in myAudi 5.8.1: ``duration_s``, ``mode``
        and ``userPosition``, none of them optional), so they never send a
        flash without it. That request is one shape and its answer is final.

        Measured on an Audi S6 (C8) with an active licence: the request
        without a position was answered ``502`` with BFF code 2105
        (``requestIsIncorrect``); the car flashed once the request carried
        the position and the mode under its wire name. Before this, the
        position was only added after an HTTP ``400``, which that backend
        never sends, and the request without it was repeated four times
        (about 21 s of 5xx retries) ahead of the one that worked.

        Without a known position the bare body is still sent, so a car that
        never reported one is not shut out up front. A ``400`` to that body
        becomes an actionable ``APIError``; any other refusal is passed on
        unchanged.
        """
        # v2.17.3 — MBB gate (the footgun this fixes): command_flash was the
        # ONE write command missing the ``_mbb_command_target()`` guard that
        # command_lock/unlock/wake/start_climate all have. On a legacy Car-Net
        # (MBB) car the read-only primary bearer was POSTed to the CARIAD BFF
        # honkandflash endpoint, which answered ``400 {"info":"missing or
        # invalid auth header"}`` — and the retry branch below then masked it
        # as a bogus "requires userPosition / no GPS" message. There is no MBB
        # remote-honk-flash service wired, so surface an honest, actionable
        # error instead of leaking the bearer to the dead BFF host.
        if self._mbb_command_target() is not None:
            raise VehicleCommandError(
                "flash",
                "Honk & Flash isn't available on the MBB command channel — it "
                "needs the CARIAD BFF, which legacy Car-Net (MBB) cars don't "
                "have. Lock, unlock, climate and charge commands still work "
                "over MBB.",
            )
        # #752 (APK-grounded) — the wire key is ``duration_s`` (the app's
        # HonkAndFlashParameters uses @SerialName("duration_s") on
        # durationInSeconds); the old ``duration`` was an unknown key the backend
        # silently dropped, so the flash always ran the backend default length.
        # #1009 — the app's own signal screen offers both of these, and the
        # wire contract already carries them: the CARIAD ``Mode`` enum has
        # exactly HONK_AND_FLASH and FLASH_ONLY, and ``duration_s`` is plain
        # seconds. Defaults reproduce the previous fixed 10-second flash.
        body: dict[str, Any] = {
            # the serial names, not the names of the enum constants
            "mode": "honkandflash" if honk else "flash",
            "duration_s": int(duration_s),
        }
        if latitude is not None and longitude is not None:
            body["userPosition"] = {
                # Truncate to ~11 m precision, matching the SEAT path.
                "latitude": int(latitude * 10000) / 10000,
                "longitude": int(longitude * 10000) / 10000,
            }
        try:
            await self._post_command(vin, "honkandflash", json=body)
        except APIError as exc:
            if "userPosition" in body or exc.status != 400:
                raise
            # 400 to the bare body → most likely the BFF wants ``userPosition``
            # and there is none to send: surface an actionable hint instead
            # of an opaque "API error 400".
            raise APIError(
                400,
                f"{self._base_for_vin(vin)}"
                f"/vehicle/v1/vehicles/{vin}/honkandflash",
                "honk-and-flash rejected the bare body (the BFF likely "
                "requires userPosition) AND no GPS position is available "
                "for this vehicle. Wake the car / wait for a status poll "
                "so a parking position is reported, then retry. If GPS "
                "stays empty, check whether privacy-mode is enabled in "
                "the head-unit settings.",
            ) from exc

    async def command_wake(self, vin: str) -> None:
        """Wake vehicle — Cariad-BFF first, MBB legacy fallback.

        v1.9.1 (#92, Audi S6 C8 2021): premium Audi models return ``404``
        on the legacy ``/vehicle/v1/vehicles/{vin}/vehicleWakeup`` path.
        Same v1 → v2 dispatch we use for every other command — the
        ``_post_command`` helper auto-falls-back to ``/vehicle/v2/...``
        on a 404 and remembers the result per VIN so subsequent calls
        skip the dead path.

        v1.21.0 (Audi A4 B9 / Q5 2021 / VW Golf 7 user-report
        2026-05-07): older MIB3 cars (pre-PPE/MEB) reject Cariad-BFF
        completely — both v1 and v2 return Cariad-wrapper-404 with
        body marker ``"Upstream service responded"`` + ``retry:true``.
        These vehicles speak the **legacy MBB stack** instead.

        New strategy:
        1. Check ``MBBBackendCache`` — if VIN previously detected as
           MBB-backed, skip Cariad-BFF entirely + go straight to MBB
        2. Otherwise: try Cariad-BFF (v1+v2 fallback as before)
        3. If Cariad returns wrapper-404 → mark VIN as MBB-backed,
           resolve homeRegion, retry on MBB
        4. Cache the backend choice for 7 days

        See ``cariad/_mbb.py`` for backend-detection logic and
        ``cariad/_home_region.py`` for per-VIN read-base resolution.
        """
        from .._mbb import (  # noqa: PLC0415
            MBBBackendCache,
            is_cariad_wrapper_404,
        )

        # v2.15.0 — durable MBB strategy: never touch the CARIAD BFF. Go
        # straight to the MBB wake (which uses the MBB-headered poster), so
        # the bearer never leaks to the dead BFF host. Mirrors the gates on
        # get_status / command_lock / command_unlock.
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_wake_mbb(vin)
            return

        # v2.1.0 — ``_home_region_cache`` is now eager-init in __init__
        # (mypy strict). MBBBackendCache stays lazy because it's only
        # touched after the first wrapper-404 detection.
        if not hasattr(self, "_mbb_backend_cache"):
            self._mbb_backend_cache: MBBBackendCache = MBBBackendCache()

        # Step 1: cached backend?
        cached_backend = self._mbb_backend_cache.get(vin)

        if cached_backend == "mbb":
            # Skip Cariad entirely — go straight to MBB
            await self._command_wake_mbb(vin)
            return

        # Step 2: try Cariad-BFF (each suffix keeps the v1→v2 fallback).
        # 4.0.0 grounding (androguard, We Connect 4.3.2): the app has NO bare
        # 'vehiclewakeup' resource — it wakes via 'vehiclewakeuptrigger' (cap
        # vehicleWakeUpTrigger) and 'access/wakeup'. We try those grounded
        # spellings first, then keep the historical all-lowercase 'vehiclewakeup'
        # (#752 "proven" on the reference client) as a final fallback so no
        # working car regresses. A per-endpoint 404 advances to the next
        # spelling; a Cariad-wrapper-404 means the whole car is MBB-backed, so we
        # stop trying CARIAD suffixes and switch stacks; any other error (auth,
        # 5xx) or a 404 on the last suffix is a real failure and propagates.
        _wake_suffixes = ("vehiclewakeuptrigger", "access/wakeup", "vehiclewakeup")
        for _idx, _suffix in enumerate(_wake_suffixes):
            try:
                await self._post_command(vin, _suffix, json={})
                # Success — mark VIN as Cariad-backed if not already
                if cached_backend != "cariad":
                    self._mbb_backend_cache.set(vin, "cariad")
                return
            except APIError as err:
                # Marker lives in the response body. APIError's message is now
                # redacted (body stripped, #1355) but keeps the raw body as an
                # attribute — read that (fall back to the message for safety).
                if is_cariad_wrapper_404(f"{getattr(err, 'body', '')} {err}"):
                    break  # whole vehicle speaks MBB → switch to the legacy stack
                if (
                    getattr(err, "status", None) == 404
                    and _idx < len(_wake_suffixes) - 1
                ):
                    continue  # this spelling isn't served here — try the next
                raise

        # Reached only via the wrapper-404 break: the vehicle is MBB-backed.
        _LOGGER.info(
            "VAG wake: Cariad-wrapper-404 for vin ***%s — "
            "marking as MBB-backed and retrying via legacy path",
            vin[-6:],
        )
        # Step 3: detected MBB — cache the flag and retry
        self._mbb_backend_cache.set(vin, "mbb")
        await self._command_wake_mbb(vin)

    async def _command_wake_mbb(self, vin: str) -> None:
        """v1.21.0 — Wake via MBB legacy stack.

        Resolves per-VIN homeRegion (cached 7d), then POSTs to
        ``{readBase}/fs-car/bs/vsr/v1/{Brand}/{country}/vehicles/{vin}/requests``.
        """
        from .._mbb import build_mbb_wake_url, MBB_DEFAULT_READ_BASE  # noqa: PLC0415
        from .._home_region import resolve_home_region  # noqa: PLC0415

        # Resolve home region — defaults to MBB read-base if discovery fails
        try:
            read_base = await resolve_home_region(
                self, vin, cache=self._home_region_cache,
            )
        except Exception:  # noqa: BLE001
            read_base = MBB_DEFAULT_READ_BASE
        # If discovery returned the Cariad default, MBB needs the actual
        # read base — fall back to msg.volkswagen.de (most common).
        if "cariad.digital" in read_base or "bff.cariad" in read_base:
            read_base = MBB_DEFAULT_READ_BASE

        # Brand segment: Audi/VW. Country: for the durable MBB strategy use
        # the account's own country from the id_token (CH/DE/AT…); the legacy
        # IDK wrapper-404 path keeps the DE default.
        brand_name = self._brand.name  # 'volkswagen' or 'audi'
        country = self._mbb_country(
            token_ok=bool(self._tokens and self._tokens.strategy == "mbb"))
        url = build_mbb_wake_url(read_base, brand_name, country, vin)
        _LOGGER.debug(
            "MBB wake POST → %s (vin ***%s)",
            url.replace(vin, f"***{vin[-6:]}"),
            vin[-6:],
        )
        # v2.15.0 — for the durable MBB strategy the wake must carry the
        # registered X-Client-Id / X-MbbUserId headers (the MBB backend 403s
        # without them), so use the dedicated MBB poster. The legacy IDK-token
        # wrapper-404 fallback path (non-mbb entries on older MIB3 cars) keeps
        # its original ``self._post`` behaviour.
        if self._tokens and self._tokens.strategy == "mbb":
            try:
                await self._mbb_post_json(url, {})
            except APIError as exc:
                # v2.17.3 — the durable-MBB grant carries commands (RLU /
                # climate / charge via SecToken) but NOT the VSR data-refresh
                # plane: the VSR ``requests`` POST 403s with
                # ``VSR.security.9007 / systemId 'XID_APP_VW'``. That's a
                # structural scope gap for this token, not a transient error and
                # not a subscription lapse — surface it honestly instead of a
                # raw 403 traceback that reads as "unexpected exception".
                b = (exc.body or "").lower()
                if exc.status == 403 and (
                    "xid_app_vw" in b or "security.9007" in b
                ):
                    raise VehicleCommandError(
                        "wake",
                        "Remote wake isn't permitted for this car's MBB grant — "
                        "VW's status-refresh plane (VSR) is closed to this "
                        "token. The car still updates on its normal poll / push "
                        "cycle.",
                    ) from exc
                raise
        else:
            await self._post(url, json={})

    async def _maybe_fill_from_mbb_vsr(self, vin: str, d: VehicleData) -> None:
        """v1.25.0 PR-G — MBB VSR Phase 2 read-side fallback.

        When Cariad-BFF returns no ``fuel_level`` (Golf 7 GTE / older
        PHEV firmware ships ``fuelStatus.rangeStatus = {error}``), the
        underlying MBB OCU still publishes the field via the legacy
        VSR ``/fs-car/bs/vsr/v1/.../status`` endpoint. This is the
        read-side complement to v1.21.0's wake-side MBB fallback.

        Only fires when:
          1. ``d.fuel_level is None`` (Cariad gave us nothing)
          2. AND VIN is known-MBB-backed (set by previous wrapper-404
             event in MBBBackendCache; new VINs must hit a wake first
             to be classified)

        Defensive: any HTTP failure / empty response leaves
        ``d.fuel_level`` at None — entity stays "unknown".

        References:
          - upstream audi_models.py legacy IDS table for the
            field-IDs ``0x030103000A`` (tank %) + ``0x0301030005``
            (total range km)
          - upstream/weconnect-python — same field-IDs
            confirmed for VW EU MBB stack
        """
        from .._mbb import (  # noqa: PLC0415
            MBBBackendCache,
            MBB_DEFAULT_READ_BASE,
            MBB_VSR_FIELD_TANK_PCT,
            MBB_VSR_FIELD_TOTAL_RANGE_KM,
            build_mbb_vsr_status_url,
            parse_mbb_vsr_field,
        )
        from .._home_region import resolve_home_region  # noqa: PLC0415
        from .._util import safe_int  # noqa: PLC0415

        # v2.1.0 — ``_home_region_cache`` is now eager-init in __init__
        # (mypy strict). MBBBackendCache stays lazy.
        if not hasattr(self, "_mbb_backend_cache"):
            self._mbb_backend_cache = MBBBackendCache()

        # Only proceed if we KNOW the VIN is MBB-backed. Don't speculatively
        # probe MBB on every Cariad-BFF poll — too noisy for non-Golf 7
        # vehicles. The first wrapper-404 wake will set the flag.
        if self._mbb_backend_cache.get(vin) != "mbb":
            return

        # Resolve homeRegion-derived read base
        try:
            read_base = await resolve_home_region(
                self, vin, cache=self._home_region_cache,
            )
        except Exception:  # noqa: BLE001
            read_base = MBB_DEFAULT_READ_BASE
        if "cariad.digital" in read_base or "bff.cariad" in read_base:
            read_base = MBB_DEFAULT_READ_BASE

        url = build_mbb_vsr_status_url(read_base, self._brand.name, "DE", vin)
        _LOGGER.debug(
            "MBB VSR GET → %s (vin ***%s) — Phase 2 fallback for fuel_level",
            url.replace(vin, f"***{vin[-6:]}"), vin[-6:],
        )

        try:
            response = await self._get(url)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "MBB VSR fetch failed for ***%s: %s — leaving fuel_level None",
                vin[-6:], type(err).__name__,
            )
            return

        # Tank %
        tank_raw = parse_mbb_vsr_field(response, MBB_VSR_FIELD_TANK_PCT)
        tank_pct = safe_int(tank_raw)
        if tank_pct is not None:
            d.fuel_level = tank_pct
            _LOGGER.info(
                "MBB VSR Phase 2: filled fuel_level=%d%% for ***%s "
                "(Cariad-BFF was empty)", tank_pct, vin[-6:],
            )
        # Total range km — only fill if Cariad didn't already give us one
        if d.combustion_range_km is None:
            range_raw = parse_mbb_vsr_field(response, MBB_VSR_FIELD_TOTAL_RANGE_KM)
            range_km = safe_int(range_raw)
            if range_km is not None:
                d.combustion_range_km = range_km
                _LOGGER.info(
                    "MBB VSR Phase 2: filled combustion_range_km=%d for ***%s",
                    range_km, vin[-6:],
                )

    # ── v2.15.0 — durable MBB strategy: auth-isolated HTTP + read + RLU ─────
    #
    # All MBB requests carry the MBB bearer (``self._access_token`` for an
    # ``mbb`` entry) + the registered ``X-Client-Id`` (``self._mbb_client_id``)
    # via these DEDICATED getters/posters — never ``self._get``/``self._post``,
    # which would send the MBB bearer to the dead CARIAD BFF host. This keeps
    # the blast radius of the MBB strategy to exactly these methods.

    def _mbb_user_id(self) -> str:
        """Return the ``sub`` claim of the id_token (X-MbbUserId), or ''.

        Decodes only the public JWT payload — never the signature, never
        logged. Some MBB endpoints 403 without this header even when the
        security token is valid.
        """
        tok = self._tokens.id_token if self._tokens else ""
        if not tok:
            return ""
        try:
            payload = tok.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
        except (ValueError, IndexError, json.JSONDecodeError):
            return ""
        sub = claims.get("sub")
        return sub if isinstance(sub, str) else ""

    def _mbb_country_from_id_token(self) -> str | None:
        """Best-effort ISO-2 country for the MBB market segment.

        The fs-car path carries a ``{country}`` market segment (DE/CH/AT…).
        Most VW id_tokens carry a ``locale`` (e.g. ``de-CH``) or an explicit
        ``country`` claim; we read the region from there. Returns None when
        nothing usable is present (caller falls back to a candidate list).
        """
        tok = self._tokens.id_token if self._tokens else ""
        if not tok:
            return None
        try:
            payload = tok.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
        except (ValueError, IndexError, json.JSONDecodeError):
            return None
        for key in ("country", "countryCode", "market"):
            val = claims.get(key)
            if isinstance(val, str) and len(val) == 2:
                return val.upper()
        locale = claims.get("locale")
        if isinstance(locale, str) and "-" in locale:
            region = locale.split("-")[-1]
            if len(region) == 2:
                return region.upper()
        return None

    def _mbb_country_with_source(self, *, token_ok: bool = True) -> tuple[str, str]:
        """v4.7.12 (#584, pp2stay) — the ``{country}`` market segment of the fs-car
        action path, WITH its provenance so a refused action can be traced.

        Order: (1) the account's country/locale claim in the id_token (when the
        token is one we may read it from), (2) the Home Assistant instance
        country (``hass.config.country``, pushed in by the coordinator as
        ``_ha_country``), (3) ``DE`` — the historical hard default. A Dutch
        Passat GTE with a claim-less token used to be routed to ``/VW/DE/`` and
        refused at the market-scoped action; step (2) sends it to ``/VW/NL/``.
        """
        if token_ok:
            tok_country = self._mbb_country_from_id_token()
            if tok_country:
                return tok_country, "id_token"
        ha_country = str(getattr(self, "_ha_country", "") or "").strip().upper()
        if len(ha_country) == 2 and ha_country.isalpha():
            return ha_country, "home-assistant country"
        return "DE", "default"

    def _mbb_country(self, *, token_ok: bool = True) -> str:
        """Market segment only (see ``_mbb_country_with_source``)."""
        return self._mbb_country_with_source(token_ok=token_ok)[0]

    def _mbb_app_identity(self) -> tuple[str, str]:
        """``(X-App-Name, X-App-Version)`` for the active brand.

        The fs-car / usermanagement endpoints gate on the app-identification
        headers (grounded in the We Connect / myAudi app + the Bruno legacy
        fixtures). Audi uses ``myAudi``; everything else the VW We Connect id.
        """
        if self._brand.name == "audi":
            # The myAudi legacy connector sends its own versionName
            # (``de/quartettmobile/audi/connector/Connector`` headers); the
            # value comes from the one myAudi identity in ``models.py``.
            return "myAudi", MYAUDI_APP_VERSION
        # b13 (#503 dismantle / H5) — track the live We Connect version; the
        # fs-car endpoints reject stale versions. 4.1.1 → 4.2.1 (App Atlas
        # 2026-07) → 4.8.1 (2026-11-18 dismantle, versionCode 408010) → 4.10.1
        # (2026-11-24 dismantle, versionCode 410010; 0 new client-ids, MBB/fs-car
        # hosts unchanged). BrandConfig.user_agent in models.py names the
        # same build so the two channels agree.
        return "Volkswagen", "4.10.1"

    def _mbb_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        app_name, app_version = self._mbb_app_identity()
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "X-Client-Id": self._mbb_client_id,
            "Accept": "application/json",
            # The MBB fs-car endpoints reject calls without the app-identity
            # headers (usermanagement / rolesrights are picky); send them on
            # every MBB request so reads, enumeration and commands all carry
            # them. Grounded in the We Connect app + the mbb_legacy fixtures.
            "X-App-Name": app_name,
            "X-App-Version": app_version,
            "User-Agent": "okhttp/3.14.9",
        }
        uid = self._mbb_user_id()
        if uid:
            headers["X-MbbUserId"] = uid
        if extra:
            headers.update(extra)
        return headers

    async def _mbb_ensure_fresh(self, *, for_command: bool = False) -> None:
        """b11 — PROACTIVELY refresh the durable MBB bearer before it expires.

        The key MBB reads (operationList, VSR) run with ``_retry=False`` so a
        data-plane ACL 401 can't trigger a refresh storm — which means the
        reactive 401→refresh path is disabled for them. So the ONLY thing that
        keeps the bearer alive is this pre-flight check: when the token is within
        the 60s expiry skew, refresh it now via the durable MBB branch. (The
        operationList comment used to assume a "scheduled refresh" that never
        existed — this is it.) No-op for non-MBB strategies and fresh tokens.

        v2.15.12 (#584): ``for_command`` bills the refresh against the command
        storm budget so a command can't drain the data-plane's.
        """
        tok = self._tokens
        if tok and tok.strategy == "mbb" and tok.needs_refresh():
            await self._refresh_tokens(for_command=for_command)

    async def _mbb_get(
        self, url: str, *, _retry: bool = True, for_command: bool = False
    ) -> dict[str, Any]:
        """GET an MBB endpoint with the MBB bearer + registered X-Client-Id.

        Pre-flight refreshes the bearer if it's expiring (``_mbb_ensure_fresh``).
        On a 401 (expired MBB bearer) refresh ONCE via the durable MBB refresh
        branch and retry. These requests bypass ``base._request`` (the usual
        401→refresh trigger). The storm guard in ``_refresh_tokens`` bounds
        retries; ``_retry=False`` on the second attempt prevents recursion.

        v2.15.12 (#584): ``for_command`` routes any triggered refresh to the
        command storm budget (used by the command legs that GET via MBB).
        """
        await self._mbb_ensure_fresh(for_command=for_command)
        async with self._session.get(url, headers=self._mbb_headers()) as resp:
            text = await resp.text()
            if resp.status == 401 and _retry:
                await self._refresh_tokens(for_command=for_command)
                return await self._mbb_get(
                    url, _retry=False, for_command=for_command
                )
            if resp.status >= 400:
                raise APIError(resp.status, url, body=text)
            if not text:
                return {}
            try:
                loaded = json.loads(text)
            except ValueError:
                return {}
            return loaded if isinstance(loaded, dict) else {}

    async def _mbb_post_json(
        self, url: str, body: dict[str, Any], *, _retry: bool = True,
        for_command: bool = False,
    ) -> dict[str, Any]:
        """POST a JSON body to an MBB endpoint (leg-2 SPIN completion).

        Refreshes once on a 401 and retries (see ``_mbb_get``). v2.15.12 (#584):
        ``for_command`` bills any triggered refresh to the command storm budget.
        """
        await self._mbb_ensure_fresh(for_command=for_command)
        headers = self._mbb_headers({"Content-Type": "application/json"})
        async with self._session.post(url, json=body, headers=headers) as resp:
            text = await resp.text()
            if resp.status == 401 and _retry:
                await self._refresh_tokens(for_command=for_command)
                return await self._mbb_post_json(
                    url, body, _retry=False, for_command=for_command
                )
            if resp.status >= 400:
                raise APIError(resp.status, url, body=text)
            if not text:
                return {}
            try:
                loaded = json.loads(text)
            except ValueError:
                return {}
            return loaded if isinstance(loaded, dict) else {}

    async def _mbb_post_rlu(
        self, url: str, sec_token: str, *, _retry: bool = True,
        for_command: bool = False,
    ) -> dict[str, Any]:
        """POST the RLU lock/unlock action — EMPTY body, x-securityToken header.

        The lock/unlock verb is encoded in the URL path tail, NOT a body
        (the ``<rluAction>`` XML body is the deprecated pre-2019 variant).
        The Content-Type must still be the RemoteLockUnlock vendor type or
        the backend 415s. Refreshes once on a 401 and retries (see
        ``_mbb_get``) — but note the ``sec_token`` is action-bound, so a 401
        here is the bearer expiring, not the sec-token (which would 403).
        """
        from .._mbb import MBB_RLU_CONTENT_TYPE  # noqa: PLC0415

        await self._mbb_ensure_fresh(for_command=for_command)
        headers = self._mbb_headers({
            "Content-Type": MBB_RLU_CONTENT_TYPE,
            "x-securityToken": sec_token,
        })
        async with self._session.post(url, data=None, headers=headers) as resp:
            text = await resp.text()
            if resp.status == 401 and _retry:
                await self._refresh_tokens(for_command=for_command)
                return await self._mbb_post_rlu(
                    url, sec_token, _retry=False, for_command=for_command
                )
            if resp.status >= 400:
                raise APIError(resp.status, url, body=text)
            if not text:
                return {}
            try:
                loaded = json.loads(text)
            except ValueError:
                return {}
            return loaded if isinstance(loaded, dict) else {}

    async def _mbb_resolve_read_base(self, vin: str) -> str:
        """Resolve the per-VIN MBB read base via homeRegion (≠ setter host)."""
        from .._home_region import resolve_home_region  # noqa: PLC0415
        from .._mbb import MBB_DEFAULT_READ_BASE  # noqa: PLC0415

        try:
            read_base = await resolve_home_region(
                self, vin, cache=self._home_region_cache,
            )
        except Exception:  # noqa: BLE001
            read_base = MBB_DEFAULT_READ_BASE
        if "cariad.digital" in read_base or "bff.cariad" in read_base:
            read_base = MBB_DEFAULT_READ_BASE
        return read_base

    async def _get_vehicles_via_mbb(self) -> list[str]:
        """Enumerate paired VINs via the legacy MBB usermanagement endpoint.

        The account-level pairing call has no per-VIN homeRegion yet, and the
        ``{country}`` market segment varies by account (CH/DE/AT…). We try the
        id_token's country first, then common fallbacks, across the two known
        hosts, and return on the first candidate that yields VINs. Every
        candidate's HTTP status is logged so a persistent failure pinpoints the
        endpoint instead of a vague "APIError". On total failure we return []
        (never falling through to the dead BFF).
        """
        from .._mbb import (  # noqa: PLC0415
            MBB_DEFAULT_READ_BASE,
            build_mbb_vehicles_url,
            parse_mbb_vehicle_vins,
        )

        self._vehicle_metadata = {}

        # Primary path: user-supplied VIN(s). The durable MBB bearer is
        # ``sc2:fal``-scoped (vehicle function/status layer) and is REJECTED by
        # the account-level usermanagement garage endpoint (live-confirmed
        # 2026-06-21: HTTP 403 ``RS.security.9007`` "no permission for systemId
        # XID_APP_VW"). Vehicle-level reads/commands work with this token, so
        # the user enters the VIN directly in the MBB login and we use it.
        manual = [v for v in getattr(self, "_mbb_manual_vins", []) if v]
        if manual:
            _LOGGER.info(
                "MBB: using %d user-supplied VIN(s) (garage enumeration is "
                "not available to the fal-scoped MBB token).", len(manual),
            )
            return manual

        # Fallback (best-effort): try the usermanagement endpoint anyway, in
        # case some accounts/markets DO grant it. Single host — ``mal-1a`` is
        # /api-only and 404s for /fs-car (live-confirmed). Log each status.
        countries: list[str] = []
        tok_country = self._mbb_country_from_id_token()
        if tok_country:
            countries.append(tok_country)
        for c in ("CH", "DE", "AT"):
            if c not in countries:
                countries.append(c)

        host = MBB_DEFAULT_READ_BASE
        host_label = host.split("//")[-1].split("/")[0]
        last_status: int | str = "?"
        for country in countries:
            url = build_mbb_vehicles_url(host, self._brand.name, country)
            try:
                resp = await self._mbb_get(url)
            except APIError as err:
                last_status = err.status
                # body dropped — an MBB error body can echo the VIN; status is enough.
                _LOGGER.warning(
                    "MBB enum %s /%s → HTTP %s",
                    host_label, country, err.status,
                )
                continue
            except Exception as err:  # noqa: BLE001
                last_status = type(err).__name__
                _LOGGER.warning(
                    "MBB enum %s /%s → %s", host_label, country,
                    type(err).__name__,
                )
                continue
            vins = parse_mbb_vehicle_vins(resp)
            if vins:
                _LOGGER.info(
                    "MBB enumeration OK via %s /%s → %d vehicle(s)",
                    host_label, country, len(vins),
                )
                return vins
            _LOGGER.warning(
                "MBB enum %s /%s → HTTP 200 but no paired vehicles",
                host_label, country,
            )

        _LOGGER.warning(
            "MBB: no VIN available (enumeration last status %s, and no VIN was "
            "entered). Reconfigure the MBB login and enter your VIN — the "
            "durable token can't list the garage but works per-VIN.",
            last_status,
        )
        return []

    async def _get_mbb_operationlist(
        self, vin: str, *, for_command: bool = False, force_refresh: bool = False,
    ) -> "MbbOperationList | None":
        """Fetch + cache the per-VIN MBB operationList (service directory).

        Cached 12h — the licence/enrolment state changes rarely, and the call
        is on the setter host (mal-1a, ``/api`` prefix). Returns a parsed
        ``MbbOperationList`` or None on failure (caller treats None as
        "unknown" — it does NOT block the read).

        v2.15.12 (#584): ``for_command`` bills any proactive refresh triggered
        here to the command budget when this is fetched as a command pre-flight.

        ``force_refresh`` bypasses the 12h cache — used when a command's grant
        pre-check comes back negative, to rule out a stale/degraded cached list
        before deciding (a fresh operationList right after a reconfigure has
        been seen to briefly drop grants it lists again seconds later).
        """
        from .._mbb import (  # noqa: PLC0415
            MBB_SETTER_BASE,
            build_mbb_operationlist_url,
            parse_mbb_operationlist,
        )

        if not hasattr(self, "_mbb_oplist_cache"):
            self._mbb_oplist_cache: dict[
                str, tuple[MbbOperationList, datetime]
            ] = {}
        # #909 (2026-07, Audi e-tron GT — Lagaff86) — mirror of the positive
        # cache for the NON-RECOVERABLE denial below. A gateway 401 is an
        # enrolment/authorization verdict that cannot change within a poll
        # cycle, yet it was re-requested (and re-logged at WARNING) on every
        # single poll, spamming the log and burning a request per poll forever.
        if not hasattr(self, "_mbb_oplist_denied"):
            self._mbb_oplist_denied: dict[str, datetime] = {}
        # #2161 — which of the cooldowns above came from the explicit gateway
        # verdict (12 h) rather than a plain HTTP error (short backoff), so the
        # cooldown log line can say which one it is.
        if not hasattr(self, "_mbb_oplist_explicit_denial"):
            self._mbb_oplist_explicit_denial: set[str] = set()
        if not hasattr(self, "mbb_no_legacy_vins"):
            # #584 — VINs whose MBB operationList returned the definitive
            # ``gw.error.authentication`` verdict: no legacy Car-Net enrolment
            # for this car↔account (reads still work via EU-DA / vw.de; MBB
            # commands do not). Public so diagnostics can surface it and a
            # #584-class report is triageable at a glance instead of asking
            # for a debug log.
            self.mbb_no_legacy_vins: set[str] = set()
        if not hasattr(self, "mbb_eudp_oplist_vins"):
            # #1766 — VINs whose operationList came from the EU-DP host after
            # the legacy host refused it. Read-only: commands stay off for them.
            self.mbb_eudp_oplist_vins: set[str] = set()
        now = datetime.now(tz=timezone.utc)
        cached = self._mbb_oplist_cache.get(vin)
        if not force_refresh and cached and cached[1] > now:
            return cached[0]
        denied_until = self._mbb_oplist_denied.get(vin)
        if not force_refresh and denied_until is not None and denied_until > now:
            if vin in self._mbb_oplist_explicit_denial:
                _LOGGER.debug(
                    "MBB operationList ***%s: denied by the gateway, skipping "
                    "this car (cooldown to %s)",
                    vin[-6:], denied_until.isoformat(timespec="seconds"),
                )
            else:
                # #2161 — no explicit verdict, only an earlier HTTP error.
                _LOGGER.debug(
                    "MBB operationList ***%s: backing off after an HTTP error, "
                    "not a gateway denial (cooldown to %s)",
                    vin[-6:], denied_until.isoformat(timespec="seconds"),
                )
            return None

        url = build_mbb_operationlist_url(MBB_SETTER_BASE, vin)
        try:
            # v2.15.0a10 — _retry=False: a 401 here is the data-plane ACL
            # rejecting the MBB read, NOT an expired bearer. The default
            # 401→refresh would hammer the refresh endpoint every poll and trip
            # the refresh-storm guard (IP-ban risk, seen live). b11 — the bearer
            # is instead kept fresh PROACTIVELY by _mbb_ensure_fresh() inside
            # _mbb_get (refresh within the 60s expiry skew), so a genuine expiry
            # no longer leaves every read 401-ing until restart.
            resp = await self._mbb_get(
                url, _retry=False, for_command=for_command
            )
        except APIError as err:
            body = str(err.body)
            # #584 (2026-07-22, Mattheisen87) — a ``gw.error.authentication`` 401
            # on the operationList is NOT a stale bearer, so DO NOT refresh on it.
            # Proven twice: (1) a live Golf returns 200 on this exact call with the
            # integration's own header set, and (2) Mattheisen re-ran the full
            # device-code approval and a one-second-old, freshly-approved token
            # still 401s. It is a gateway/rolesrights AUTHORIZATION rejection
            # scoped to that vehicle↔account (Car-Net enrolment / primary-user),
            # which no token refresh or re-auth can change. v2.20.1 refreshed-and-
            # retried here on the (now-disproven) header-regression theory; that
            # never helped and, once per poll, fed the command refresh budget
            # until the storm guard raised a misleading "please reauthenticate".
            # So: log once, spend no refresh, return None (caller treats None as
            # "unknown" and does not block reads).
            if err.status == 401 and "gw.error.authentication" in body:
                # #1766 — the legacy host refuses this car, but on an enrolled
                # MBB_ODP car the same operationList answers on the EU-DP host.
                # Ask there before recording the no-legacy verdict.
                eudp = await self._get_mbb_operationlist_eudp(
                    vin, for_command=for_command
                )
                if eudp is not None:
                    self._mbb_oplist_denied.pop(vin, None)
                    self._mbb_oplist_explicit_denial.discard(vin)
                    self.mbb_no_legacy_vins.discard(vin)
                    self.mbb_eudp_oplist_vins.add(vin)
                    self._mbb_oplist_cache[vin] = (eudp, now + timedelta(hours=12))
                    return eudp
                # #909 — remember the denial so the next polls skip the call
                # entirely, and say it out loud only ONCE per vehicle: the
                # verdict never changes, so repeating the full explanation every
                # poll is pure log noise. Subsequent hits stay at DEBUG.
                first_denial = vin not in self._mbb_oplist_denied
                self._mbb_oplist_denied[vin] = now + _MBB_OPLIST_DENY_TTL
                self._mbb_oplist_explicit_denial.add(vin)  # #2161
                # #584 — record the durable no-legacy-enrolment verdict so
                # diagnostics can show it (this is the definitive verdict, not
                # the transient bare-401/403 backoff handled below).
                self.mbb_no_legacy_vins.add(vin)
                _LOGGER.log(
                    logging.WARNING if first_denial else logging.DEBUG,
                    "MBB operationList ***%s → 401 gw.error.authentication: the "
                    "legacy gateway refuses this car. Often the account is not "
                    "the primary user in the brand app, but it also happens on "
                    "fully enrolled accounts. With a volkswagen.de channel, "
                    "mbb_eligibility in the diagnostics tells them apart "
                    "('eligible' = the account side is fine; empty = that check "
                    "has not run). It is not an expired token — refreshing or "
                    "re-authenticating won't change it. MBB commands stay hidden "
                    "for this car; readings from volkswagen.de or the EU Data Act "
                    "portal are not affected. The periodic check does not ask "
                    "again while this verdict stands; a restart, a reload or a "
                    "command attempt does.",
                    vin[-6:],
                )
                # #584 — cohort-only, read-only leapfrog probe. The legacy
                # operationList/v3 is dead for this car, but the shipping app
                # reads the gate via the MODERN ``permissions/v1/…/fetched-role``
                # on the EU-DP host instead. Test whether that answers where v3
                # 401s, so an enrolled MBB_ODP reporter gives us the decisive
                # data point (200 vs 404 vs 401) without extracting a bearer or
                # exposing anything private — status codes only, into
                # ``probe_outcomes``. Default off; never runs for normal users.
                if getattr(self, "_test_cohort", False):
                    await self._probe_fetched_role_cohort(vin)
                return None
            if err.status in (401, 403):
                # v2.24.2 — a 401/403 WITHOUT the explicit gateway verdict above
                # used to earn the same 12 h cooldown, on the assumption that it
                # was an equally permanent ACL rejection. That assumption is not
                # safe: the same bare status also covers an expiring session and
                # a gateway having a bad minute, and one such response then kept
                # a working car silent for half a day. Short backoff instead, so
                # it stops the per-poll hammering that #909 was about but still
                # heals on its own without the user touching anything.
                first_denial = vin not in self._mbb_oplist_denied
                self._mbb_oplist_denied[vin] = now + _MBB_OPLIST_SOFT_DENY_TTL
                self._mbb_oplist_explicit_denial.discard(vin)  # #2161
                _LOGGER.log(
                    logging.WARNING if first_denial else logging.DEBUG,
                    "MBB operationList ***%s → HTTP %s. Backing off %d min "
                    "(no explicit gateway verdict, so this may be transient).",
                    vin[-6:], err.status,
                    int(_MBB_OPLIST_SOFT_DENY_TTL.total_seconds() // 60),
                )
                return None
            _LOGGER.warning(
                "MBB operationList ***%s → HTTP %s",
                vin[-6:], err.status,
            )
            return None
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "MBB operationList ***%s failed: %s", vin[-6:], type(err).__name__,
            )
            return None

        oplist = parse_mbb_operationlist(resp, vin)
        if oplist is not None:
            # #909 — a successful list means the denial is over (e.g. the user
            # became primary user in the app), so drop the negative cache.
            self._mbb_oplist_denied.pop(vin, None)
            self._mbb_oplist_explicit_denial.discard(vin)  # #2161
            self.mbb_no_legacy_vins.discard(vin)  # #584 — enrolment recovered
            self.mbb_eudp_oplist_vins.discard(vin)  # #1766 — legacy host is back
            self._mbb_oplist_cache[vin] = (oplist, now + timedelta(hours=12))
            enabled = [s for s in oplist.services.values() if s.enabled]
            _LOGGER.info(
                "MBB operationList ***%s: role=%s status=%s, %d/%d services "
                "enabled", vin[-6:], oplist.role, oplist.status,
                len(enabled), len(oplist.services),
            )
        return oplist

    async def _get_mbb_operationlist_eudp(
        self, vin: str, *, for_command: bool = False,
    ) -> "MbbOperationList | None":
        """#1766 — the operationList from ``MBB_EUDP_SETTER_BASE``, or None.

        Only called after the legacy host answered ``401
        gw.error.authentication``. Accepted only when the body parses into a
        list with at least one service: an empty envelope or an error body
        must not clear the no-legacy verdict. Read-only, never raises.
        """
        from .._mbb import (  # noqa: PLC0415
            MBB_EUDP_SETTER_BASE,
            build_mbb_operationlist_url,
            mbb_service_base,
            parse_mbb_operationlist,
        )

        url = build_mbb_operationlist_url(MBB_EUDP_SETTER_BASE, vin)
        try:
            resp = await self._mbb_get(
                url, _retry=False, for_command=for_command
            )
        except APIError as err:
            _LOGGER.debug(
                "MBB operationList ***%s on the EU-DP host → HTTP %s",
                vin[-6:], err.status,
            )
            return None
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "MBB operationList ***%s on the EU-DP host failed: %s",
                vin[-6:], type(err).__name__,
            )
            return None
        oplist = parse_mbb_operationlist(resp, vin)
        if oplist is None or not oplist.services:
            _LOGGER.debug(
                "MBB operationList ***%s on the EU-DP host: no usable list",
                vin[-6:],
            )
            return None
        enabled = [s for s in oplist.services.values() if s.enabled]
        _LOGGER.info(
            "MBB operationList ***%s: legacy host refused, EU-DP host answered "
            "(role=%s status=%s, %d/%d services enabled). Read-only: MBB "
            "commands stay hidden for this car.", vin[-6:], oplist.role,
            oplist.status, len(enabled), len(oplist.services),
        )
        # #1766 — log the host each service's own invocationUrl points at, so a
        # read that would go to the wrong host is visible instead of silent.
        try:
            country = self._mbb_country()
            hosts: dict[str, str | None] = {}
            for sid in sorted(oplist.services):
                base = mbb_service_base(
                    oplist, sid, brand=self._brand.name, country=country, vin=vin,
                )
                hosts[sid] = base.split("//")[-1].split("/")[0] if base else None
            _LOGGER.debug(
                "MBB operationList ***%s: host per service: %s", vin[-6:], hosts,
            )
        except Exception:  # noqa: BLE001 — logging only, never blocks the list
            pass
        return oplist

    async def _probe_fetched_role_cohort(self, vin: str) -> None:
        """#584 — cohort-only, READ-ONLY leapfrog probe. Fail-soft.

        The legacy ``operationlist/v3`` on ``mal-1a.prd.ece`` answered
        ``gw.error.authentication`` for this vehicle, but the shipping We Connect
        app (4.2.1/4.3.2, APK-verified) never calls operationlist — it reads the
        per-vehicle permission gate via ``rolesrights/permissions/v1/{Brand}/
        {country}/vehicles/{vin}/fetched-role`` on the newer EU-DP host
        ``mal-3a.prd.eu.dp``. This GETs that gate (EU-DP host, then the legacy
        host as a fallback) with the connector's OWN MBB bearer and records only
        the HTTP status into ``probe_outcomes`` — no VIN, no body, no token — so
        an enrolled MBB_ODP reporter can hand us the decisive 200-vs-404-vs-401
        signal from their diagnostics. A 200 here where operationlist/v3 401s
        means the modern gate is reachable and the existing ``authorization/v2``
        S-PIN command handshake could be wired for these cars.

        v4.7.10 (#584/#923): also probes the legacy ``operationlist/v3`` on the
        EU-DP host — the first real sample (Touran 2024) 404'd on both fetched-role
        hosts while operationlist/v3 on ``mal-1a.prd.ece`` answered 401, so this
        third data point tells us whether ``mal-3a.prd.eu.dp`` serves
        ``/api/rolesrights`` at all. Any 404 additionally records a body CLASS
        suffix (``404 gateway`` vs ``404``) to separate a Cariad wrapper-404 from a
        plain rolesrights 404 — status + class only, never the body.

        One-shot per VIN. Never raises, never refreshes, never writes to the car.
        """
        from .._mbb import (  # noqa: PLC0415
            MBB_EUDP_SETTER_BASE,
            MBB_SETTER_BASE,
            build_mbb_fetched_role_url,
            build_mbb_operationlist_url,
            is_cariad_wrapper_404,
            mbb_brand_segment,
        )

        if not hasattr(self, "_fetched_role_probed"):
            self._fetched_role_probed: set[str] = set()
        if vin in self._fetched_role_probed:
            return
        self._fetched_role_probed.add(vin)

        country = self._mbb_country()
        seg = mbb_brand_segment(self._brand.name)
        # v4.7.10 (#584/#923): each probe carries its own (key, url) because the
        # two rolesrights surfaces have different builders. The fetched-role gate
        # is {Brand}/{country}-scoped; operationlist/v3 is VIN-only. The keys keep
        # the seg/country dimension uniform for diagnostics regardless.
        targets = [
            # fetched-role gate — modern host the shipping app uses, then legacy
            (
                f"fetched_role:eudp:{seg}/{country}",
                build_mbb_fetched_role_url(
                    MBB_EUDP_SETTER_BASE, self._brand.name, country, vin
                ),
            ),
            (
                f"fetched_role:ece:{seg}/{country}",
                build_mbb_fetched_role_url(
                    MBB_SETTER_BASE, self._brand.name, country, vin
                ),
            ),
            # v4.7.10 (#584/#923): third data point — does mal-3a.prd.eu.dp serve
            # /api/rolesrights at all? Touran 2024 first sample 404'd on BOTH
            # fetched-role hosts while operationlist/v3 on mal-1a.prd.ece answered
            # 401 (route exists there). Probing operationlist/v3 on the EU-DP host
            # tells us whether the modern host carries the legacy rolesrights
            # surface or 404s it — decides where the S-PIN handshake can wire up.
            (
                f"operationlist_v3:eudp:{seg}/{country}",
                build_mbb_operationlist_url(MBB_EUDP_SETTER_BASE, vin),
            ),
        ]
        for key, url in targets:
            try:
                async with self._session.get(
                    url, headers=self._mbb_headers()
                ) as resp:
                    status = resp.status
                    body = await resp.text()
            except Exception as err:  # noqa: BLE001
                self.probe_outcomes[key] = f"error:{type(err).__name__}"
                continue
            if status == 200:
                # A role/permission doc came back — the modern gate answers.
                # Record only that it was a 200 with a role payload (no values).
                has_role = '"role"' in body or "fetched" in body.lower()
                self.probe_outcomes[key] = "200 role" if has_role else "200"
            elif status == 404:
                # v4.7.10 (#584/#923): a 404 is ambiguous — a Cariad/gateway
                # wrapper-404 (upstream unreachable, route present) vs a plain
                # rolesrights 404 (route absent on this host). Record the body
                # CLASS only via is_cariad_wrapper_404 — never the body itself.
                self.probe_outcomes[key] = (
                    "404 gateway" if is_cariad_wrapper_404(body) else "404"
                )
            else:
                self.probe_outcomes[key] = str(status)
        _LOGGER.debug(
            "MBB fetched-role cohort probe ***%s: %s",
            vin[-6:],
            {k: v for k, v in self.probe_outcomes.items()
             if k.startswith("fetched_role:")},
        )

    def _apply_mbb_subscription(
        self, d: VehicleData, oplist: "MbbOperationList | None",
    ) -> None:
        """Populate the subscription_* fields from the operationList status
        service licence (surfaces as the subscription sensors in HA)."""
        from .._mbb import mbb_operation_granted, mbb_subscription_active  # noqa: PLC0415

        d.subscription_active = mbb_subscription_active(oplist)
        # b1/B2 — "two-way available" symbol: at least one remote command
        # (climate or charge) granted on a currently-licensed service. None when
        # we have no operationList this poll (unknown), not False.
        d.mbb_two_way_available = None if oplist is None else (
            mbb_operation_granted(oplist, "rclima_v1", "P_START_CLIMA_NOSET")
            or mbb_operation_granted(oplist, "rbatterycharge_v1", "P_START")
        )
        if oplist is None:
            return
        svc = oplist.status_service
        if svc is None or not svc.license_expiry:
            return
        d.subscription_expiry_at = svc.license_expiry
        try:
            exp = datetime.fromisoformat(svc.license_expiry.replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            delta = exp - datetime.now(tz=timezone.utc)
            d.subscription_days_remaining = delta.days
        except (ValueError, TypeError):
            pass

    async def _get_status_via_mbb_vsr(self, vin: str) -> VehicleData:
        """Read vehicle status via the durable MBB VSR endpoint.

        Strongest for combustion/PHEV (tank %, total range, AdBlue); EV
        SoC/charging field IDs are not yet catalogued so those stay at the
        ``VehicleData`` defaults until a live VSR dump confirms them.
        """
        from .._mbb import (  # noqa: PLC0415
            MBB_VSR_FIELD_ADBLUE_RANGE_KM,
            MBB_VSR_FIELD_TANK_PCT,
            MBB_VSR_FIELD_TOTAL_RANGE_KM,
            build_mbb_vsr_status_url,
            mbb_subscription_active,
            mbb_vsr_field_ids as _mbb_vsr_field_ids,
            parse_mbb_vsr_field,
        )

        d = VehicleData(vin=vin)

        # ── operationList: the service directory. It tells us, authoritatively,
        # whether the vehicle-status service is LICENSED. The classic "no data"
        # case is an EXPIRED We Connect subscription — every paid service is
        # Disabled/noActiveLicense and the VSR read just 403s. Read it first so
        # we (a) surface the subscription state on the entity and (b) skip the
        # doomed VSR call (and its scary 403 log) when it's not licensed. ──
        oplist = await self._get_mbb_operationlist(vin)
        self._apply_mbb_subscription(d, oplist)
        if mbb_subscription_active(oplist) is False:
            _LOGGER.warning(
                "MBB ***%s: the vehicle-status service is not licensed — your "
                "We Connect subscription looks expired/inactive (renew it in "
                "the We Connect app). Skipping the status read; the "
                "subscription sensors still update.", vin[-6:],
            )
            return d

        read_base = await self._mbb_resolve_read_base(vin)
        country = self._mbb_country()
        host_label = read_base.split("//")[-1].split("/")[0]
        url = build_mbb_vsr_status_url(read_base, self._brand.name, country, vin)
        _LOGGER.info(
            "MBB VSR status GET → host=%s country=%s (vin ***%s)",
            host_label, country, vin[-6:],
        )
        try:
            # v2.15.0a10 — _retry=False, see _get_mbb_operationlist: avoid the
            # per-poll token-refresh storm when the data-plane ACL 401s the read.
            resp = await self._mbb_get(url, _retry=False)
        except APIError as err:
            # body dropped — the VSR error body can echo the VIN/request; the
            # masked VIN + host + country + status already give the diagnostic.
            _LOGGER.warning(
                "MBB VSR read ***%s via %s/%s → HTTP %s",
                vin[-6:], host_label, country, err.status,
            )
            return d
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "MBB VSR read failed for ***%s (%s/%s): %s",
                vin[-6:], host_label, country, type(err).__name__,
            )
            return d

        tank = safe_int(parse_mbb_vsr_field(resp, MBB_VSR_FIELD_TANK_PCT))
        if tank is not None:
            d.fuel_level = tank
        rng = safe_int(parse_mbb_vsr_field(resp, MBB_VSR_FIELD_TOTAL_RANGE_KM))
        if rng is not None:
            d.combustion_range_km = rng
        adblue = safe_int(parse_mbb_vsr_field(resp, MBB_VSR_FIELD_ADBLUE_RANGE_KM))
        if adblue is not None:
            d.adblue_range_km = adblue

        # Diagnostics: a 200 with an unexpected shape (or a car that hasn't
        # reported) leaves every field None. Surface the actual envelope so the
        # next round can map the real field IDs instead of guessing — list the
        # field IDs the car DID return (capped), or the top-level keys if the
        # StoredVehicleDataResponse envelope is missing entirely.
        mapped = [v for v in (tank, rng, adblue) if v is not None]
        if not mapped:
            field_ids = _mbb_vsr_field_ids(resp)
            if field_ids:
                _LOGGER.warning(
                    "MBB VSR ***%s via %s/%s → HTTP 200 but none of the mapped "
                    "fields were present. Field IDs the car returned: %s",
                    vin[-6:], host_label, country, ", ".join(field_ids[:40]),
                )
            else:
                _LOGGER.warning(
                    "MBB VSR ***%s via %s/%s → HTTP 200 but no StoredVehicleData "
                    "fields. Envelope top-level keys: %s",
                    vin[-6:], host_label, country,
                    list(resp.keys())[:10] if isinstance(resp, dict) else type(resp).__name__,
                )
        else:
            _LOGGER.info(
                "MBB VSR ***%s → mapped %d field(s): fuel=%s range=%s adblue=%s",
                vin[-6:], len(mapped), tank, rng, adblue,
            )
        return d

    async def _command_rlu_mbb(
        self, vin: str, *, spin: str = "", lock: bool = True,
    ) -> None:
        """Lock/unlock via the classic Car-Net 3-leg S-PIN SecToken + RLU flow.

        Leg 1: GET the SPIN challenge.  Leg 2: POST the hashed SPIN → level-2
        security token.  Leg 3: POST the empty-body lock/unlock action with
        ``x-securityToken`` → poll the request status. The S-PIN is validated
        locally first (a wrong hash burns one of the three allowed tries).
        """
        from .._mbb import (  # noqa: PLC0415
            MBB_SETTER_BASE,
            build_mbb_completed_body,
            build_mbb_rlu_action_url,
            build_mbb_spin_challenge_url,
            build_mbb_spin_completed_url,
            compute_spin_hash,
            mbb_operation_denied,
            mbb_operation_granted,
            parse_mbb_completed_token,
            parse_mbb_rlu_request_id,
            parse_mbb_spin_challenge,
            spin_tries_low,
            validate_spin_format,
        )

        verb = "lock" if lock else "unlock"
        # #584 / #2835 / #2837 — lock and unlock always need the S-PIN, and on
        # the EU-DP host (mal-3a) a wrong S-PIN, verified beyond one car for
        # nobody, can lock the vehicle PIN. _command_mbb_op (climate/charge/
        # heating) gates on this; this path did not, so a lock or unlock on an
        # EU-DP car that was never opted in ran all three S-PIN legs anyway —
        # the exact PIN-lock risk the gate exists to prevent. Refuse here,
        # before any leg, unless the VIN is explicitly opted in. A legacy-host
        # car is unaffected: the gate returns False for it.
        if self._eudp_command_refused(vin, needs_spin=True):
            raise VehicleCommandError(
                verb,
                f"{verb} is not available for this car yet: its Car-Net "
                "service list comes from the EU-DP host, which stays read-only "
                "for S-PIN commands until this car is opted in (a wrong S-PIN "
                "on that host can lock the vehicle PIN)")
        pin = spin or self._spin
        if not pin:
            raise SpinError("S-PIN required for MBB lock/unlock")
        validate_spin_format(pin)  # raises locally BEFORE burning a try
        # #2879 (@realResi) — mirror _command_mbb_op's operationList handling so
        # lock/unlock is not left less safe than climate/charge. Runs AFTER the
        # local S-PIN format check (as _command_mbb_op does), so a malformed PIN
        # still fails fast without a network fetch:
        #  * the early gate reads mbb_eudp_oplist_vins, which ONLY
        #    _get_mbb_operationlist fills. On a cold marker — a list fetch that
        #    failed once at start leaves the car in _mbb_no_legacy_vins and the
        #    periodic check skips it — the early gate sees an empty set and waves
        #    an EU-DP car through. Fetch the list here and gate again (#1807).
        #  * leg 1 is NOT a safe 403 for a denied LOCK/UNLOCK on every car: the
        #    EU-DP rlu_v1 answers leg 1 with a challenge even when the op is
        #    denied, so an EXPLICIT deny is refused up front. A missing grant
        #    stays advisory, exactly as in _command_mbb_op.
        op_id = "LOCK" if lock else "UNLOCK"
        oplist = await self._get_mbb_operationlist(vin, for_command=True)
        # #2161 — after a plain fetch error the periodic check retries soon, so
        # do not force a fresh fetch then; after an EXPLICIT gateway refusal it
        # does not, so a command press forces one (else an opted-in car stays
        # blocked after a single failed fetch).
        _soft_pause = (
            oplist is None
            and vin not in getattr(self, "_mbb_oplist_explicit_denial", set())
        )
        if not _soft_pause and not mbb_operation_granted(oplist, "rlu_v1", op_id):
            oplist = await self._get_mbb_operationlist(
                vin, for_command=True, force_refresh=True)
        if self._eudp_command_refused(vin, needs_spin=True):
            raise VehicleCommandError(
                verb,
                f"{verb} is not available for this car yet: its Car-Net "
                "service list comes from the EU-DP host, which stays read-only "
                "for S-PIN commands until this car is opted in (a wrong S-PIN "
                "on that host can lock the vehicle PIN)")
        if oplist is None:
            if vin in getattr(self, "_mbb_oplist_explicit_denial", set()):
                raise VehicleCommandError(
                    verb,
                    "the Car-Net gateway refused the service list for this car, "
                    f"so {verb} was not sent; a later command, a reload or a "
                    "restart asks again")
            raise VehicleCommandError(
                verb,
                "the Car-Net service list could not be fetched, so "
                f"{verb} was not sent; the integration asks again in about "
                "30 minutes")
        if mbb_operation_denied(oplist, "rlu_v1", op_id):
            raise VehicleCommandError(
                verb,
                f"{verb} is not available for this car: its Car-Net service "
                f"list marks {op_id} as denied, and attempting it anyway would "
                "risk burning an S-PIN try on a command the car refuses")

        setter = MBB_SETTER_BASE

        # v2.17.1 (#666) — leg 3 (the RLU action + its status poll) uses the
        # homeRegion READ base under /fs-car/bs/rlu/v1/{Brand}/{country}/…,
        # NOT the setter host. Resolve it up-front, mirroring the VSR path.
        # Legs 1-2 (the S-PIN rolesrights handshake) stay on the setter /api.
        from .._mbb import MBB_DEFAULT_READ_BASE  # noqa: PLC0415
        from .._home_region import resolve_home_region  # noqa: PLC0415
        try:
            read_base = await resolve_home_region(
                self, vin, cache=self._home_region_cache,
            )
        except Exception:  # noqa: BLE001
            read_base = MBB_DEFAULT_READ_BASE
        if "cariad.digital" in read_base or "bff.cariad" in read_base:
            read_base = MBB_DEFAULT_READ_BASE
        brand_name = self._brand.name
        country = self._mbb_country(
            token_ok=bool(self._tokens and self._tokens.strategy == "mbb"))

        # Leg 1 — challenge
        try:
            ch_resp = await self._mbb_get(
                build_mbb_spin_challenge_url(setter, vin, lock=lock),
                for_command=True,
            )
        except APIError as _e:
            # A locked S-PIN 403s here (mbbc.rolesandrights.securityPinLocked)
            # before any challenge — surface it as a clear S-PIN message, not a
            # raw 403 traceback.
            if body_has_marker(_e, "securitypinlocked"):
                raise SpinError(
                    "S-PIN is locked (too many wrong tries) — unlock it by "
                    "entering the correct S-PIN in the brand app, then retry."
                ) from _e
            raise
        level1, challenge, remaining = parse_mbb_spin_challenge(ch_resp)
        if not level1 or not challenge:
            raise VehicleCommandError(verb, "MBB SPIN challenge missing token/challenge")
        if spin_tries_low(remaining):
            raise SpinError(
                f"S-PIN has only {remaining} attempt(s) left — refusing to "
                "risk a lockout. Verify your S-PIN in the brand app first."
            )

        # Leg 2 — submit hashed SPIN, get the level-2 security token
        spin_hash = compute_spin_hash(pin, challenge)
        try:
            comp_resp = await self._mbb_post_json(
                build_mbb_spin_completed_url(setter),
                build_mbb_completed_body(level1, challenge, spin_hash),
                for_command=True,
            )
        except APIError as exc:
            # v2.17.3 — the backend rejected the S-PIN hash. Legs 1-2 of the
            # rolesrights handshake DID run (so the MBB grant permits the
            # operation), the PIN VALUE is simply wrong. Surface an actionable
            # SpinError instead of a raw 403 traceback — and note the lockout so
            # the user doesn't keep burning their remaining tries.
            if exc.status == 403 and "invalidsecuritypin" in (exc.body or "").lower():
                raise SpinError(
                    "The Security PIN was rejected by VW — double-check your "
                    "S-PIN in the We Connect / Car-Net app. After 3 wrong "
                    "attempts the PIN locks for a while."
                ) from exc
            raise
        sec_token = parse_mbb_completed_token(comp_resp)
        if not sec_token:
            raise VehicleCommandError(verb, "MBB SPIN completion returned no token")

        # Leg 3 — the action (empty body) + poll
        #
        # #584 (@panther7) — this call had NO handler. Legs 1 and 2 above
        # each guard their own APIError, so a refusal there is explained,
        # but the action itself propagated raw: his lock attempt surfaced as
        # a bare 403 traceback while the identical refusal on the climate
        # path produced a sentence. Same classifier, same wording, so the
        # two paths stop disagreeing about what the user is told.
        try:
            action_resp = await self._mbb_post_rlu(
                build_mbb_rlu_action_url(
                    read_base, brand_name, country, vin, lock=lock,
                ),
                sec_token,
                for_command=True,
            )
        except APIError as _e:
            raise_if_leg3_refusal(_e, verb)
            raise
        request_id = parse_mbb_rlu_request_id(action_resp)
        _LOGGER.info(
            "MBB %s sent for ***%s (request_id=%s)",
            verb, vin[-6:], request_id or "(none)",
        )
        if request_id:
            await self._poll_mbb_rlu(
                read_base, brand_name, country, vin, request_id, verb,
            )

    async def _poll_mbb_rlu(
        self, read_base: str, brand: str, country: str, vin: str,
        request_id: str, verb: str,
    ) -> None:
        """Poll the RLU request status until success/fail or timeout (~45s)."""
        from .._mbb import (  # noqa: PLC0415
            build_mbb_rlu_status_url,
            parse_mbb_rlu_status,
        )

        url = build_mbb_rlu_status_url(read_base, brand, country, vin, request_id)
        for _ in range(15):
            await asyncio.sleep(3)
            try:
                resp = await self._mbb_get(url, for_command=True)
            except Exception:  # noqa: BLE001
                continue
            status = parse_mbb_rlu_status(resp)
            if status in ("request_successful", "succeeded"):
                _LOGGER.info("MBB %s confirmed for ***%s", verb, vin[-6:])
                return
            if status in ("request_fail", "failed"):
                raise VehicleCommandError(
                    verb, f"MBB backend reported {status} (door open / key inside?)"
                )
        _LOGGER.warning(
            "MBB %s status poll timed out for ***%s — command may still complete",
            verb, vin[-6:],
        )

    async def _mbb_post_action(
        self, url: str, sec_token: str, body: str | None, content_type: str,
        *, _retry: bool = True, for_command: bool = False,
    ) -> dict[str, Any]:
        """POST an MBB write-command action (XML body) with the level-2
        x-securityToken + the vendor content-type. Refresh-once on 401.
        v2.15.12 (#584): ``for_command`` bills refreshes to the command budget."""
        await self._mbb_ensure_fresh(for_command=for_command)
        _h: dict[str, str] = {"Content-Type": content_type}
        # #2835 — a no-S-PIN command (e.g. rheating stop, P_QSTOPACT) posts with
        # no SecToken. Sending an empty x-securityToken would be rejected, so
        # omit the header entirely when there is no token — this matches the
        # gateway, which accepts the stop action with no x-securityToken at all.
        if sec_token:
            _h["x-securityToken"] = sec_token
        headers = self._mbb_headers(_h)
        data = body.encode("utf-8") if isinstance(body, str) else None
        async with self._session.post(url, data=data, headers=headers) as resp:
            text = await resp.text()
            if resp.status == 401 and _retry:
                await self._refresh_tokens(for_command=for_command)
                return await self._mbb_post_action(
                    url, sec_token, body, content_type, _retry=False,
                    for_command=for_command)
            if resp.status >= 400:
                raise APIError(resp.status, url, body=text)
            if not text:
                return {}
            try:
                loaded = json.loads(text)
            except ValueError:
                return {}
            return loaded if isinstance(loaded, dict) else {}

    def _eudp_command_refused(
        self, vin: str, spec: Any = None, *, needs_spin: bool | None = None,
    ) -> bool:
        """#1766 / #2835 — True when a command must be refused because this
        car's operationList came from the EU-DP host (``mal-3a``) and the
        command is not yet safe to send there.

        A no-S-PIN command (``needs_spin`` False, e.g. rheating stop) never
        touches the S-PIN counter, so it carries no PIN-lock risk and is always
        allowed. An S-PIN command is allowed only for a VIN explicitly opted in
        and confirmed for the EU-DP command path
        (``mbb_eudp_command_optin_vins``, empty by default) — because a wrong
        S-PIN on this host, verified beyond one car for nobody, locks the
        vehicle PIN. A car whose list came from the legacy host is unaffected.

        The command path (``_command_mbb_op``) passes the command ``spec`` and
        we read ``spec.needs_spin``; the lock/unlock path (``_command_rlu_mbb``)
        has no spec and passes ``needs_spin=True`` directly, since lock and
        unlock always need the S-PIN (#584).
        """
        if vin not in getattr(self, "mbb_eudp_oplist_vins", ()):
            return False
        _needs_spin = spec.needs_spin if needs_spin is None else needs_spin
        if not _needs_spin:
            return False
        # The opt-in set is normalised to upper-case VINs by the coordinator
        # (``_apply_mbb_eudp_command_optin``); normalise ``vin`` the same way so a
        # correctly entered opt-in is honoured whatever case the VIN reaches here
        # in. The oplist check above is left raw on purpose — it is populated with
        # this same ``vin`` (one source, so case-consistent), and upper-casing only
        # one side of it could wrongly read a car as off the EU-DP host.
        return vin.strip().upper() not in getattr(
            self, "mbb_eudp_command_optin_vins", ())

    async def _command_mbb_op(
        self, vin: str, command_name: str, *, spin: str = "",
        body_override: str | None = None,
    ) -> None:
        """Durable MBB write-command via the 3-leg SecToken flow, routed
        GENERICALLY through the operationList (per-service host = correct for
        any country/brand) and gated on the operation actually being granted.

        Live-confirmed that leg-1 (security-pin-auth-requested) = HTTP 200 for
        climate/charge — so this drives DURABLE two-way where data reads can't.
        """
        from .._mbb import (  # noqa: PLC0415
            MBB_COMMANDS,
            MBB_EUDP_SETTER_BASE,
            MBB_SETTER_BASE,
            build_mbb_action_url,
            build_mbb_completed_body,
            build_mbb_op_auth_url,
            build_mbb_spin_completed_url,
            compute_spin_hash,
            mbb_operation_granted,
            mbb_service_base,
            parse_mbb_action_request_id,
            parse_mbb_completed_token,
            parse_mbb_spin_challenge,
            spin_tries_low,
            validate_spin_format,
        )

        spec = MBB_COMMANDS.get(command_name)
        if spec is None:
            raise VehicleCommandError(command_name, "unknown MBB command")
        if self._eudp_command_refused(vin, spec):
            # #1766 / #2835 — the EU-DP operationList was read-only. The gate now
            # opens narrowly (see _eudp_command_refused): a no-S-PIN command
            # (rheating stop) carries no PIN-lock risk and is allowed; an S-PIN
            # command is allowed only for an opted-in, confirmed VIN. Everything
            # else is refused before anything is sent — a wrong S-PIN on this
            # host, verified beyond one car for nobody, locks the vehicle PIN.
            raise VehicleCommandError(
                command_name,
                "MBB commands are not available for this car yet (its service "
                "list comes from the EU-DP host, which stays read-only for "
                "S-PIN commands until this car is opted in; only the no-S-PIN "
                "stop is enabled there for now)")
        pin = ""
        if spec.needs_spin:
            pin = spin or self._spin
            if not pin:
                raise SpinError(f"S-PIN required for MBB {command_name}")
            validate_spin_format(pin)

        # operationList → per-service host (generic) + granted gate
        oplist = await self._get_mbb_operationlist(vin, for_command=True)
        # If the grant pre-check comes back negative, rule out a stale/degraded
        # cached operationList before deciding: a fresh list right after a
        # reconfigure has been seen to briefly drop grants it lists again
        # moments later (Prash's Golf: P_START/P_START_WND granted in a live
        # operationList, then "not granted" here just after re-entering the
        # S-PIN). Force one fresh fetch and re-evaluate against it.
        # #2161 — not during the short pause after a plain HTTP error: the
        # periodic check asks again after it (about 30 minutes), and a forced
        # fetch on every press would skip that pause. After an EXPLICIT gateway
        # refusal (12 h, and the periodic check no longer asks for this car) a
        # command press stays the way back, as before, so it still forces one.
        _soft_pause = (
            oplist is None
            and vin not in getattr(self, "_mbb_oplist_explicit_denial", set())
        )
        if not _soft_pause and not mbb_operation_granted(
                oplist, spec.service_id, spec.operation_id):
            oplist = await self._get_mbb_operationlist(
                vin, for_command=True, force_refresh=True)
        # #1807 follow-up — re-check the EU-DP marker now that the fetch above
        # has had its chance to set it. The gate near the top of this function
        # reads the same set, but nothing fills it except
        # _get_mbb_operationlist, which runs here rather than before it, so on a
        # cold marker (every fresh start until the first
        # _refresh_mbb_command_capabilities) the early gate sees an empty set
        # and a service call walks straight past it. The entity gate still hides
        # the controls, so this is a race rather than an open door, but what it
        # costs when lost is a locked vehicle PIN, which is why the second gate
        # exists at all. Same message as the early gate on purpose: the user's
        # situation is identical, only our bookkeeping differed.
        if self._eudp_command_refused(vin, spec):
            raise VehicleCommandError(
                command_name,
                "MBB commands are not available for this car yet (its service "
                "list comes from the EU-DP host, which stays read-only for "
                "S-PIN commands until this car is opted in; only the no-S-PIN "
                "stop is enabled there for now)")
        if oplist is None:
            # #2161 — the list never arrived. Do not blame the car for a service
            # list we do not have, and say what happens next: after a plain HTTP
            # error the periodic check asks again; after an explicit refusal by
            # the gateway it does not, only a command press, a reload or a
            # restart does.
            if vin in getattr(self, "_mbb_oplist_explicit_denial", set()):
                raise VehicleCommandError(
                    command_name,
                    "the Car-Net gateway refused the service list for this car, "
                    "so this command was not sent; a later command, a reload or "
                    "a restart asks again")
            raise VehicleCommandError(
                command_name,
                "the Car-Net service list could not be fetched, so this "
                "command was not sent; the integration asks again in about "
                "30 minutes")
        country, country_src = self._mbb_country_with_source()
        base = mbb_service_base(
            oplist, spec.service_id, brand=self._brand.name,
            country=country, vin=vin)
        if base is None:
            raise VehicleCommandError(
                command_name,
                f"{spec.service_id} not available on this vehicle "
                "(not in the operationList)")
        if not mbb_operation_granted(oplist, spec.service_id, spec.operation_id):
            # Still unconfirmed after a fresh fetch. The operationList grant is
            # ADVISORY, not authoritative — it varies by cache/client and has
            # produced false negatives on cars that DO grant the op. Do NOT hard-
            # block (that refuses a valid command with a misleading "check your
            # subscription" message); proceed and let the op-auth leg be the
            # authority. A genuinely-ungranted op 403s at leg-1 (rolesrights)
            # WITHOUT burning an S-PIN try — the S-PIN counter only moves at
            # leg-3 (security-pin-auth-completed) — so attempting is safe.
            _LOGGER.warning(
                "MBB %s: %s is not listed as granted in the operationList for "
                "***%s — attempting anyway (the op-auth leg is authoritative; a "
                "true not-granted 403s before any S-PIN try).",
                command_name, spec.operation_id, vin[-6:])

        # #584 (pp2stay) — say what the final action will target, PII-free:
        # service, whether the operationList grants the op, the per-service
        # host VW's list handed us (no VIN), and the market segment + source.
        # #584 — also log the COMMANDED service's own licence (we parse it but
        # only surfaced the status service's), so a charge/climate command that
        # fails on an expired per-service licence (e.g. rbatterycharge_v1) is
        # diagnosable without guessing from the shared subscription sensor.
        _cmd_svc = oplist.service(spec.service_id) if oplist is not None else None
        _LOGGER.info(
            "MBB %s: service=%s granted=%s host=%s market=%s (%s) "
            "licence=%s expiry=%s",
            command_name, spec.service_id,
            mbb_operation_granted(oplist, spec.service_id, spec.operation_id),
            base.split("//")[-1].split("/")[0], country, country_src,
            _cmd_svc.license_status if _cmd_svc else None,
            _cmd_svc.license_expiry if _cmd_svc else None,
        )
        # #2835 — per-car setter: an EU-DP car's S-PIN legs run on
        # MBB_EUDP_SETTER_BASE (mal-3a), where its operationList lives;
        # mal-1a 401s for such a car. Others keep the legacy setter.
        setter = (
            MBB_EUDP_SETTER_BASE
            if vin in getattr(self, "mbb_eudp_oplist_vins", ())
            else MBB_SETTER_BASE
        )
        sec = ""
        if spec.needs_spin:
            # Leg 1 — operation-specific SecToken challenge
            try:
                ch = await self._mbb_get(
                    build_mbb_op_auth_url(setter, vin, spec.service_id, spec.operation_id),
                    for_command=True)
            except APIError as _e:
                # A locked S-PIN 403s here (mbbc.rolesandrights.securityPinLocked)
                # before any challenge — surface a clear S-PIN message, not a raw 403.
                if body_has_marker(_e, "securitypinlocked"):
                    raise SpinError(
                        "S-PIN is locked (too many wrong tries) — unlock it by "
                        "entering the correct S-PIN in the brand app, then retry."
                    ) from _e
                raise
            level1, challenge, remaining = parse_mbb_spin_challenge(ch)
            if not level1 or not challenge:
                raise VehicleCommandError(command_name, "SecToken challenge missing")
            if spin_tries_low(remaining):
                raise SpinError(
                    f"S-PIN has only {remaining} attempt(s) left — refusing to risk "
                    "a lockout. Verify your S-PIN in the brand app first.")
            # Leg 2 — submit hashed S-PIN
            comp = await self._mbb_post_json(
                build_mbb_spin_completed_url(setter),
                build_mbb_completed_body(level1, challenge, compute_spin_hash(pin, challenge)),
                for_command=True)
            _tok = parse_mbb_completed_token(comp)
            if not _tok:
                raise VehicleCommandError(command_name, "SecToken completion returned no token")
            sec = _tok
        # Leg 3 — the action on the service's own host. #2835: a no-S-PIN
        # command (rheating stop) reaches here with sec="" and posts with no
        # x-securityToken; legs 1-2 never ran, so nothing touched the S-PIN
        # counter — that is why the stop carries no PIN-lock risk.
        url = build_mbb_action_url(base, spec.action_subpath)
        try:
            resp = await self._mbb_post_action(
                url, sec, body_override if body_override is not None else spec.body,
                spec.content_type, for_command=True)
        except APIError as _e:
            # #584 (@Joassens, 2017 Passat GTE, NL) — two refusals that arrive
            # HERE, after legs 1 and 2 have already succeeded, and that used to
            # surface as a raw 403/400 traceback. Both are measured, not guessed:
            # he instrumented all three legs and then captured the official app.
            raise_if_leg3_refusal(_e, command_name)
            # #2835 — the per-VIN command cooldown (a second command too soon)
            # comes back 429 RS.business.1003; say "wait", not a raw 429.
            if _e.status == 429 or body_has_marker(_e, "rs.business.1003"):
                raise VehicleCommandError(
                    command_name,
                    "a previous command was sent too recently — wait about "
                    "20 seconds and try again") from _e
            raise
        request_id = parse_mbb_action_request_id(resp)
        # NOTE: we deliberately do NOT poll for confirmation on the climater/
        # charger/timer actions. The action fires correctly above, but their
        # per-service status URL + response envelope differ from the RLU one
        # and aren't live-captured yet — reusing the RLU poll (different host +
        # path) would just 404 for ~45s and block the coordinator. HA reflects
        # the new state on the next poll cycle. (RLU keeps its own poll in
        # _command_rlu_mbb.) Wire a per-service _poll_mbb_action once the
        # climater/charger status shape is captured live.
        _LOGGER.info(
            "MBB command %s sent for ***%s (request_id=%s) — state updates "
            "on the next poll", command_name, vin[-6:], request_id or "(none)")

    # ── v1/v2 endpoint dispatch (Session 3A — #51, #74) ─────────────────────
    #
    # Newer premium Audi models (RS e-tron GT, Q6 e-tron, A3 2024+ on PPC/PPE)
    # and recent VW EU models (Passat 2025 B9) reject the /vehicle/v1/...
    # command paths with HTTP 404. The same logical commands exist under
    # /vehicle/v2/...  We learn the right prefix per VIN on the first 404
    # and remember it for subsequent commands. Cache is per-client-instance
    # so a coordinator restart re-learns (one extra 404 per cold start, OK).

    def _supports_v2_paths(self, vin: str) -> bool:
        """Return True if the v2 command prefix is known to work for *vin*."""
        flags: dict[str, bool] = getattr(self, "_v2_command_paths", {}) or {}
        return bool(flags.get(vin, False))

    def _mark_v2_active(self, vin: str) -> None:
        """Remember that v2 worked for *vin* — skip v1 on subsequent calls."""
        if not hasattr(self, "_v2_command_paths"):
            self._v2_command_paths: dict[str, bool] = {}
        if not self._v2_command_paths.get(vin, False):
            _LOGGER.info(
                "CARIAD command profile: %s now using /vehicle/v2/ paths",
                vin[-6:] if vin else "***",
            )
            self._v2_command_paths[vin] = True

    async def _post_command(
        self, vin: str, path_suffix: str, **kwargs: Any
    ) -> Any:
        """POST to /vehicle/v1/vehicles/{vin}/{suffix} with v2 fallback on 404.

        First call per VIN: try v1, on 404 retry v2 and remember.
        Subsequent calls: skip v1 if v2 is known to work for this VIN.
        Other 4xx/5xx errors propagate as-is — this only handles the
        version-mismatch case.
        """
        # audit hardening — normalise the VIN to upper-case before it enters the
        # BFF path. The CARIAD garage returns upper VINs, but a manually-entered
        # MBB VIN (or a mixed-case portal VIN) would otherwise 404; this also
        # keys the HomeRegion lookup consistently. (All fallback-path commands
        # route through here, so one normalisation covers every BFF command.)
        vin = vin.upper()
        # v2.1.0 — per-VIN base URL via HomeRegion lookup.
        base = self._base_for_vin(vin)
        if self._supports_v2_paths(vin):
            resp = await self._post(
                f"{base}/vehicle/v2/vehicles/{vin}/{path_suffix}", **kwargs,
            )
        else:
            try:
                resp = await self._post(
                    f"{base}/vehicle/v1/vehicles/{vin}/{path_suffix}", **kwargs,
                )
            except APIError as err:
                if getattr(err, "status", 0) != 404:
                    raise
                # v1 said the resource doesn't exist — try v2 once
                resp = await self._post(
                    f"{base}/vehicle/v2/vehicles/{vin}/{path_suffix}", **kwargs,
                )
                self._mark_v2_active(vin)
        # v2.19.1 (audit) — confirm the accepted command actually ran at the
        # vehicle (best-effort; only raises on an explicit rejection).
        await self._await_bff_command(vin, base, resp)
        return resp

    async def _await_bff_command(self, vin: str, base: str, resp: Any) -> None:
        """Confirm a just-accepted BFF command via the pendingrequests poll.

        The BFF 202-accepts, then runs the command asynchronously. We poll the
        matching request to a terminal status and raise VehicleCommandError on an
        explicit failure so the coordinator's optimistic revert fires. SAFE /
        best-effort: raises on an explicit failure for the matching request id,
        AND when the request was seen but stayed non-terminal for the WHOLE poll
        window (#912/#940 — the PPE "vehicle does not answer" / e:CV.PA.29 signature:
        the car never actuates and no rejection code ever reaches pendingrequests,
        only a perpetual in_progress). On no request id, a poll error, an unexpected
        shape, or a request that never appears at all (a fast command that cleared
        before we polled) it returns silently — never worse than the old
        fire-and-forget behaviour."""
        request_id = _bff_request_id(resp)
        if not request_id:
            return
        # #2756 — poll count comes from the per-entry confirm timeout the
        # coordinator set (getattr fallback for __new__ test clients).
        attempts = getattr(self, "_confirm_attempts", _BFF_CONFIRM_ATTEMPTS)
        saw_in_progress = False
        for _ in range(attempts):
            await asyncio.sleep(_BFF_CONFIRM_SLEEP_S)
            try:
                pend = await self._get(
                    f"{base}/vehicle/v1/vehicles/{vin}/pendingrequests"
                )
            except Exception:  # noqa: BLE001
                return  # poll unavailable → keep the old (accept) behaviour
            # #912 — opt-in: keep the raw pendingrequests body so a PPE reporter's
            # diagnostics carry the exact rejection shape (E:CV.PA.31) we can't map
            # yet. Reuses the already-fetched response — no extra request. Off for
            # everyone not in the test cohort; redacted at export.
            if getattr(self, "_test_cohort", False):
                self.command_captures["bff_pendingrequests"] = pend
            status = _bff_status_for(pend, request_id)
            if status is None:
                continue  # not listed yet / unknown → keep polling
            low = status.strip().lower()
            if low in _BFF_FAIL_STATES:
                raise VehicleCommandError(
                    "command",
                    "the vehicle did not carry out the command "
                    f"(status: {status})",
                )
            if low in _BFF_OK_STATES:
                return
            # any other value = the request is listed but has not terminalised
            # yet; remember we saw it and keep polling within the bound.
            saw_in_progress = True
        # Bound reached without a terminal status — two very different cases:
        if saw_in_progress:
            # #912 / #940 — the request was accepted and stayed non-terminal for
            # the ENTIRE window. That is the PPE "vehicle does not answer"
            # (e:CV.PA.29) signature: the car never actuates, and that code never
            # appears in pendingrequests, only a perpetual in_progress. Report it
            # as UNCONFIRMED so _cariad_cmd_optimistic reverts the optimistic UI
            # instead of leaving a false "OK". Distinct from the explicit rejection
            # above, and from the fast-clear case below (request never listed), so
            # a normally-fast command is never affected.
            raise VehicleCommandError(
                "command",
                "the vehicle did not confirm the command within "
                f"{int(attempts * _BFF_CONFIRM_SLEEP_S)}s "
                "(it may be asleep or unreachable)",
            )
        return  # never listed → keep the old optimistic-accept behaviour

    async def _confirm_charging_setting(
        self, vin: str, field: str, expected: Any, command_name: str,
    ) -> None:
        """Read charging/settings back and raise if the write was discarded.

        #2401 (@HWE70) — on PPE Audis (Q4 e-tron, 2026) the CARIAD BFF
        200-accepts a ``charging/settings`` PUT and silently discards it about
        half the time: a later capture carries the OLD value (@HWE70 measured a
        fresh ``carCapturedTimestamp`` with the unchanged ``targetSOC_pct``), so
        the timestamp is not the signal — the field value is. A settings PUT has
        no ``requests`` entry, so ``_await_bff_command`` cannot see it.

        Bounded, non-blocking read-back of
        ``charging.chargingSettings.value.<field>``:

        * the value reaches ``expected``                   → confirmed, return
        * a capture NEWER than the first read still shows the old value
          (@HWE70's exact discard signature)               → VehicleCommandError
          (the coordinator's optimistic revert fires and the UI shows it did not
          take)
        * otherwise — unreadable, or the value stayed old with no fresh capture
          to prove a discard within the window             → return silently

        The silent branch is deliberately conservative: reporting a write as
        failed when it has merely not propagated yet would be worse than the
        pre-2401 blind accept. It never blocks the event loop and is never worse
        than the old behaviour.
        """
        base = self._base_for_vin(vin)
        url = f"{base}/vehicle/v1/vehicles/{vin}/selectivestatus"
        baseline_ts: datetime | None = None
        for attempt in range(_SETTINGS_CONFIRM_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_SETTINGS_CONFIRM_SLEEP_S)
            try:
                raw = await self._get(url, params={"jobs": "charging"})
            except Exception:  # noqa: BLE001
                return  # read unavailable → keep the old (accept) behaviour
            got = self._val(raw, "charging", "chargingSettings", "value", field)
            if got is not None and _settings_value_matches(got, expected):
                return  # the write landed
            ts = _iso_z_to_dt(
                self._val(
                    raw, "charging", "chargingSettings", "value",
                    "carCapturedTimestamp",
                )
            )
            if baseline_ts is None:
                baseline_ts = ts
            elif ts is not None and ts > baseline_ts and got is not None:
                # A fresh capture that STILL carries the old value: the write was
                # taken and discarded (not a stale snapshot, not propagation lag).
                raise VehicleCommandError(
                    command_name,
                    "the vehicle accepted the charging setting but did not "
                    "apply it (a fresh reading still shows the previous value). "
                    "The CARIAD backend discards some charging-setting writes on "
                    "this vehicle — try again, or use the official app.",
                )
        return  # not verifiable within the window → old optimistic-accept

    async def _post_command_with_fallback_paths(
        self,
        vin: str,
        primary_suffix: str,
        primary_payload: dict[str, Any] | None,
        fallback_suffix: str,
        fallback_payload: dict[str, Any],
    ) -> Any:
        """POST a vehicle command with full v1/v2 + primary/fallback dispatch.

        Used by lock/unlock and climate/charging start/stop where the
        CARIAD BFF historically exposes both a combined endpoint
        (e.g. ``/access/lock-unlock`` with ``{"action": "lock"}``) and
        separate endpoints (e.g. ``/access/lock`` + ``/access/unlock``).

        Order of attempts (each via ``_post_command``, so each carries its
        own v1 → v2 fallback on 404):

        1. ``primary_suffix`` (v2.20.0 E5: the SEPARATE endpoint, e.g.
           ``/access/lock`` — the only form We Connect 4.1.1 / myAudi 5.6.0
           expose today; this is what actually succeeds)
        2. ``fallback_suffix`` (the legacy COMBINED endpoint, e.g.
           ``/access/lock-unlock`` with ``{"action": ...}`` — 404s on current
           firmware, kept purely as zero-cost insurance for any old vehicle)

        The previous implementation caught a bare ``except Exception`` and
        always fell back, which masked auth failures, rate limits and
        backend 500s as if they were endpoint mismatches. v1.8.8 narrows
        the fallback trigger to HTTP 404 only — every other error
        propagates so the coordinator's
        ``classify_command_failure`` can see it.

        #912/#1403 — ``primary_payload=None`` sends the primary request with no
        request body at all (no ``json`` argument; not an empty ``{}``). The
        fallback request always carries ``fallback_payload``.
        """
        primary_kwargs: dict[str, Any] = (
            {} if primary_payload is None else {"json": primary_payload}
        )
        try:
            return await self._post_command(
                vin, primary_suffix, **primary_kwargs,
            )
        except APIError as err:
            if getattr(err, "status", 0) != 404:
                raise
            return await self._post_command(
                vin, fallback_suffix, json=fallback_payload,
            )

    async def _settings_put_with_fallback(
        self,
        vin: str,
        path_suffix: str,
        put_body: dict[str, Any],
        post_body: dict[str, Any],
        command_name: str,
    ) -> None:
        """PUT a ``.../settings`` write (v1) with a legacy-POST fallback.

        v2.16.3/v2.17.0 (#666) — the CARIAD BFF exposes climatisation/settings
        and charging/settings as **PUT** (verified across four BFF-native
        clients: CarConnectivity audi/vw, volkswagencarnet, WeConnect-python).
        We historically POSTed them, which the gateway answers with **404**
        (not a clean 405) on the stricter PPE/MEB platform — that broke both
        climate temp-set and charge-target on Q4/Q6 e-tron (torstentosh, #666).

        Primary = PUT the v1 path directly (bypasses the shared v2-path flag,
        since every source uses v1 for these writes). Fallback = the legacy
        POST body via ``_post_command`` so any car that accepted the old form
        can't regress. If both return 404 the write isn't provisioned for this
        vehicle → a clean VehicleCommandError, not a raw 404 traceback.
        """
        base = self._base_for_vin(vin)
        put_url = f"{base}/vehicle/v1/vehicles/{vin}/{path_suffix}"
        try:
            await self._put(put_url, json=put_body)
            return
        except APIError as err:
            if getattr(err, "status", 0) not in (404, 405):
                raise
        try:
            await self._post_command(vin, path_suffix, json=post_body)
        except APIError as err:
            if getattr(err, "status", 0) != 404:
                raise
            raise VehicleCommandError(
                command_name,
                f"the '{path_suffix}' write isn't available on this vehicle "
                "via the current API (both PUT and the legacy POST returned "
                "404). On PPE/MEB vehicles (e.g. Q4/Q6 e-tron) some settings "
                "writes aren't exposed — use the official app instead.",
            ) from err

    async def command_set_target_soc(self, vin: str, target: int) -> None:
        """Set charge target SoC.

        v2.17.0 (#666) — charging/settings is a PUT (was POST → 404 on the
        PPE Q4; torstentosh's charge-target 404). MBB legacy path unchanged.
        """
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            from .._mbb import build_mbb_charger_settings_body  # noqa: PLC0415
            await _tgt._command_mbb_op(
                vin, "charge_target_soc",
                body_override=build_mbb_charger_settings_body(target))
            return
        await self._settings_put_with_fallback(
            vin, "charging/settings",
            put_body={"targetSOC_pct": target},
            post_body={"targetSOC_pct": target},
            command_name="set_target_soc",
        )
        # #2401 (@HWE70) — the PUT can 200 and be silently discarded on PPE
        # Q4 e-tron; read the stored target back and fail loudly on a confirmed
        # discard instead of reporting a false OK.
        await self._confirm_charging_setting(
            vin, "targetSOC_pct", int(target), "set_target_soc",
        )

    async def command_set_climate_temperature(self, vin: str, temp_c: float) -> None:
        """Set pre-conditioning temperature on the CARIAD BFF.

        v2.16.3 (#666) — the climatisation/settings write is a **PUT** with
        body ``{targetTemperature, targetTemperatureUnit:"celsius"}``, verified
        across four independent BFF-native clients (CarConnectivity audi/vw,
        volkswagencarnet, WeConnect-python). ``targetTemperature_C`` is the
        *read*-side field name — reusing it as the write field, plus POSTing a
        PUT-only route, made the gateway answer **404** (not a clean 405),
        which broke temperature-set — most visibly on the stricter PPE/MEB
        Audis (Q4/Q6 e-tron), where torstentosh's Q4 404'd on every attempt.

        Primary = the grounded PUT + correct body on the v1 path (competitors
        only ever use v1 for climate; the shared v2-path flag is deliberately
        bypassed so a VIN marked v2 by some *other* endpoint doesn't skip the
        working v1 climate route). Fallback = the legacy POST+``_C`` shape, so
        any car that somehow accepted the old form can't regress. If both
        return 404 the write genuinely isn't provisioned for this vehicle →
        a clean VehicleCommandError instead of a raw 404 traceback.
        """
        await self._settings_put_with_fallback(
            vin, "climatisation/settings",
            put_body={
                "targetTemperature": temp_c,
                "targetTemperatureUnit": "celsius",
            },
            post_body={"targetTemperature_C": temp_c},
            command_name="set_climate_temperature",
        )

    async def command_set_charge_mode(self, vin: str, mode: str) -> None:
        """Set the preferred charging mode.

        v2.19.1 (#752 audit) — charge mode has its OWN CARIAD BFF route
        ``charging/mode`` with body ``{"preferredChargeMode": <lowerCamel>}``,
        NOT ``charging/settings`` with a ``chargeMode`` field. That key is unknown
        on the settings route, so the setter 400'd / silently no-op'd (the same
        class as the auxiliaryheating spelling bug). The write value is
        lower-camelCase — a working myAudi client sends "manual"/"timer", and the
        multi-word modes follow the same camelCase the read side already aliases
        (e.g. preferredChargingTimes) — even though the READ enum is UPPER_SNAKE.
        (The exotic modes beyond manual/timer are best-effort until live-confirmed.)

        The values are the eight of the apps' ``ChargeModes.Mode`` (read from
        myAudi 5.8.1; the same literals are in We Connect 4.3.2). Seven are the
        plain lower-camelCase of the constant name; ``IMMEDIATE_CHARGING_OBD``
        is ``immediateChargingOBD`` with ``OBD`` in capitals.
        """
        _parts = [p for p in str(mode).strip().lower().split("_") if p]
        _mode = (
            _parts[0] + "".join(p.capitalize() for p in _parts[1:])
            if _parts else ""
        )
        if _mode == "immediateChargingObd":
            _mode = "immediateChargingOBD"
        await self._settings_put_with_fallback(
            vin, "charging/mode",
            put_body={"preferredChargeMode": _mode},
            post_body={"preferredChargeMode": _mode},
            command_name="set_charge_mode",
        )

    async def command_set_battery_care(self, vin: str, enabled: bool) -> None:
        """Toggle battery-care (charging-care) mode on the CARIAD BFF.

        v4.0.0 (androguard We Connect 4.3.2) — the app writes to
        ``charging/care/settings`` with ``BatteryCareModeRequest`` = the
        ``batteryCareMode`` enum ``ACTIVATED``/``DEACTIVATED`` (both strings
        confirmed in the DEX string pool alongside the ``BatteryCareModeRequest``
        JsonAdapter). Overrides the base ``NotImplementedError`` stub so the
        VW/Audi ``VagBatteryCareSwitch`` (spawned whenever the car reports a
        battery-care state) actually toggles instead of raising. No legacy
        Car-Net equivalent → a durable-MBB entry fails cleanly.
        """
        if self._mbb_command_target() is not None:
            raise VehicleCommandError(
                "command_set_battery_care",
                "battery care is not available on the legacy Car-Net two-way "
                "path — this vehicle uses MBB, which has no battery-care command",
            )
        mode = "ACTIVATED" if enabled else "DEACTIVATED"
        await self._settings_put_with_fallback(
            vin, "charging/care/settings",
            put_body={"batteryCareMode": mode},
            post_body={"batteryCareMode": mode},
            command_name="set_battery_care",
        )

    async def command_set_battery_care_target(self, vin: str, target_pct: int) -> None:
        """Set the battery-care top-charge target on the CARIAD BFF.

        v4.0.0 (androguard) — same ``charging/care/settings`` route, body
        ``{"batteryCareTargetSOC_pct": <int>}`` (wire-key confirmed in the DEX).
        Overrides the base stub. MBB has no equivalent → fail cleanly there.
        """
        if self._mbb_command_target() is not None:
            raise VehicleCommandError(
                "command_set_battery_care_target",
                "battery care is not available on the legacy Car-Net two-way "
                "path — this vehicle uses MBB, which has no battery-care command",
            )
        await self._settings_put_with_fallback(
            vin, "charging/care/settings",
            put_body={"batteryCareTargetSOC_pct": int(target_pct)},
            post_body={"batteryCareTargetSOC_pct": int(target_pct)},
            command_name="set_battery_care_target",
        )

    async def command_set_min_soc(self, vin: str, min_soc: int) -> None:
        """Set minimum SoC for PHEV (0–100%).

        v2.17.0 (#666) — charging/settings is a PUT (was POST → 404 on PPE).
        """
        await self._settings_put_with_fallback(
            vin, "charging/settings",
            put_body={"minChargeLimit_pct": min_soc},
            post_body={"minChargeLimit_pct": min_soc},
            command_name="set_min_soc",
        )

    async def command_set_max_charge_current(self, vin: str, ampere: int) -> None:
        """Set max AC charge current in Amperes.

        v1.12.0 (#91 follow-up + #90 verified) — body shape verified
        live in #90 (Golf 7 GTE returns ``maxChargeCurrentAC_A = 16``
        from chargingSettings GET, the symmetrical PUT body uses the
        same field name). Same chargingSettings endpoint as
        ``command_set_target_soc`` / ``command_set_charge_mode`` / etc.,
        so v1 → v2 fallback comes for free via ``_post_command``.

        Typical range: 6, 10, 13, 16, 32 A. The CARIAD BFF doesn't
        clamp invalid values server-side reliably — entity layer
        (``number.py``) enforces 6-32 A range.

        ️ [Inference] — verified on Golf 7 GTE READ side (#90 live
        scout dump = 16 A); WRITE side semantics not yet captured
        from official VW EU app traffic. If the backend rejects the
        write, the response goes through the standard
        ``classify_command_failure`` pipeline and surfaces as
        ``ServiceValidationError`` with the actual reason.

        v2.17.0 (#666) — charging/settings is a PUT (was POST → 404 on PPE).
        """
        await self._settings_put_with_fallback(
            vin, "charging/settings",
            put_body={"maxChargeCurrentAC_A": int(ampere)},
            post_body={"maxChargeCurrentAC_A": int(ampere)},
            command_name="set_max_charge_current",
        )

    async def command_start_window_heating(self, vin: str) -> None:
        """Start window heating (front windscreen + rear window)."""
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_mbb_op(vin, "window_heat_start")
            return
        # v2.20.0 (APK audit) — VW-EU 4.1.1 + Audi 5.6.0 use separate
        # windowheating/start + /stop routes (no climatisation/ prefix, no
        # start-stop combined route, empty body). _post_command adds the
        # v1→v2 404 fallback + pendingrequests confirmation.
        await self._post_command(vin, "windowheating/start", json={})

    async def command_stop_window_heating(self, vin: str) -> None:
        """Stop window heating."""
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_mbb_op(vin, "window_heat_stop")
            return
        await self._post_command(vin, "windowheating/stop", json={})

    async def command_start_active_ventilation(self, vin: str) -> None:
        """Start cabin active ventilation — airing without heating.

        v4.0.0 (androguard We Connect 4.3.2) — the app POSTs the one-word
        ``activeventilation/start`` route (cap ``activeVentilation``), empty
        body, exactly like ``windowheating/start``. ``_post_command`` adds the
        v1→v2 404 fallback + pendingrequests confirmation. This is a modern
        CARIAD-BFF feature with no legacy Car-Net equivalent, so a durable-MBB
        entry fails cleanly rather than leaking its bearer to the BFF.
        """
        if self._mbb_command_target() is not None:
            raise VehicleCommandError(
                "command_start_active_ventilation",
                "active ventilation is not available on the legacy Car-Net "
                "two-way path — this vehicle uses MBB, which has no active "
                "ventilation command",
            )
        await self._post_command(vin, "activeventilation/start", json={})

    async def command_stop_active_ventilation(self, vin: str) -> None:
        """Stop cabin active ventilation (see ``command_start_active_ventilation``)."""
        if self._mbb_command_target() is not None:
            raise VehicleCommandError(
                "command_stop_active_ventilation",
                "active ventilation is not available on the legacy Car-Net "
                "two-way path — this vehicle uses MBB, which has no active "
                "ventilation command",
            )
        await self._post_command(vin, "activeventilation/stop", json={})

    # v2.8.0 - Auxiliary heating (Standheizung).
    async def command_start_aux_heating(
        self,
        vin: str,
        spin: str = "",
        duration_min: int = 30,
        target_c: float = 21.0,  # noqa: ARG002 - pre-heater takes no target temp
    ) -> None:
        """Start engine pre-heater (Audi + VW EU CARIAD-BFF).

        Endpoint: ``POST /vehicle/v1/vehicles/{vin}/auxiliaryheating/start``
        — one word, matching the CARIAD read field ``auxiliaryHeating``. The
        earlier hyphenated ``auxiliary-heating`` (tried on v1 AND v2) 404'd for
        every Audi (#752). Body is the minimal
        ``{"duration_min": <int>, "spin": <S-PIN>}`` the myAudi backend accepts
        (community-verified against a working client) — the old
        ``{command, duration_in_min, target_temperature_in_kelvin}`` was an
        unverified APK-research guess, and the pre-heater request carries no
        target temperature (``target_c`` kept for signature parity, unused). The
        S-PIN is sent when configured.
        """
        # #2835 — a legacy MBB-primary entry's ``_access_token`` is the MBB
        # bearer, which the CARIAD BFF below rejects. Route such a car through
        # the durable rheating path (@realResi, #584: P_QSACT, performAction
        # body on the per-car setter) instead of the BFF. The EU-DP gate in
        # _command_mbb_op refuses a car not opted in for the S-PIN start, so
        # this never fires a blind S-PIN. Non-MBB entries use the BFF as before.
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_mbb_op(vin, "aux_heating_start", spin=spin)
            return
        _pin = spin or self._spin
        body: dict[str, Any] = {"duration_min": int(duration_min)}
        if _pin:
            body["spin"] = _pin
        await self._post_command(vin, "auxiliaryheating/start", json=body)

    async def command_stop_aux_heating(self, vin: str) -> None:
        """Stop engine pre-heater (Audi + VW EU CARIAD-BFF).

        ``POST /vehicle/v1/vehicles/{vin}/auxiliaryheating/stop`` (one word,
        #752) with an empty body — matching a working myAudi client's stop.
        v2 fallback on 404 via ``_post_command``.
        """
        # #2835 — route MBB-primary cars through the durable rheating stop
        # (P_QSTOPACT, no S-PIN, no SecToken → no PIN-lock risk) instead of
        # failing; non-MBB cars keep the CARIAD BFF path.
        _tgt = self._mbb_command_target()
        if _tgt is not None:
            await _tgt._command_mbb_op(vin, "aux_heating_stop")
            return
        await self._post_command(vin, "auxiliaryheating/stop", json={})

    async def command_set_departure_timer(
        self,
        vin: str,
        timer_id: int,
        enabled: bool,
        departure_time: str | None,
        recurring_on: list[str] | None = None,
        charging: bool | None = None,
        climatisation: bool | None = None,
        target_soc_pct: int | None = None,
        one_off_day: str | None = None,
    ) -> None:
        """Set a departure timer (1–3).

        Args:
            vin:            Vehicle VIN
            timer_id:       1, 2 or 3
            enabled:        True to enable, False to disable
            departure_time: "HH:MM" format, e.g. "07:30" (None = keep existing)
            recurring_on:   v2.0.0 (Big-Bang) — optional list of weekday
                            strings (``MONDAY``, ``TUESDAY``, …, ``SUNDAY``)
                            for weekly preheat. When provided, the timer
                            switches to ``recurring`` mode and fires on
                            each listed day; when None the existing
                            recurrence pattern (or one-off) is preserved.
                            Backed by CARIAD-BFF
                            ``/climatisation/timers`` ``recurringOn`` field.
            charging:       v4.7.11 — optional, whether the timer triggers a
                            charge. See the rich-setter note below.
            climatisation:  v4.7.11 — optional, whether the timer preconditions
                            the cabin. See the rich-setter note below.
            target_soc_pct: v4.7.11 — optional target battery SoC (10–100) the
                            timer charges to. See the rich-setter note below.
            one_off_day:    v4.7.11 — optional ISO date ("YYYY-MM-DD"); when
                            set, the timer fires once on that day (type
                            ``ONE_OFF``) instead of repeating. See below.
        """
        payload: dict[str, Any] = {"id": timer_id, "enabled": enabled}
        if departure_time:
            payload["departureTime"] = {"time": departure_time}
        if recurring_on:
            # Validate + uppercase: API only accepts the canonical list.
            valid = {"MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY",
                     "FRIDAY", "SATURDAY", "SUNDAY"}
            cleaned = [d.upper() for d in recurring_on if d.upper() in valid]
            if cleaned:
                payload["recurringOn"] = cleaned
                payload["type"] = "RECURRING"
        # v4.7.11 (departure-timer-rich-setter, myskoda #631/#640) — the
        # departure-timer DTO also carries charge/precondition enable flags, a
        # target SoC and a ONE_OFF (dated single-shot) variant; the field names
        # here MIRROR the documented DepartureTimerDto read shape (charging,
        # climatisation, targetBatteryStateOfChargeInPercent, type ∈ RECURRING|
        # ONE_OFF — see skoda.get_departure_timers). Those PUT names are INFERRED
        # from the read side, never confirmed against live BFF write traffic, so
        # only opted-in test-cohort entries send them — everyone else gets the
        # exact body shipped before, byte-for-byte, so a wrong field name can
        # never corrupt a real user's timer.
        rich = (charging, climatisation, target_soc_pct, one_off_day)
        if getattr(self, "_test_cohort", False):
            if charging is not None:
                payload["charging"] = charging
            if climatisation is not None:
                payload["climatisation"] = climatisation
            if target_soc_pct is not None:
                payload["targetBatteryStateOfChargeInPercent"] = target_soc_pct
            if one_off_day:
                # A dated single-shot timer, not a weekly repeat — drop any
                # recurring marker so the two modes can't disagree in one body.
                payload.pop("recurringOn", None)
                payload["type"] = "ONE_OFF"
                payload["singleTimer"] = {"startDateTime": one_off_day}
        elif any(x is not None for x in rich) and not getattr(
            self, "_dt_rich_ignored_logged", False
        ):
            # Log once: no VIN/URL (privacy) — just why the extras were dropped.
            self._dt_rich_ignored_logged = True
            _LOGGER.debug(
                "set_departure_timer: charging/climatisation/target-SoC/one-off "
                "fields ignored — opt into the test cohort to send them (the BFF "
                "write field names are still being verified)."
            )
        await self._post(
            f"{self._base_for_vin(vin)}/vehicle/v1/vehicles/{vin}/climatisation/timers",
            json=payload,
        )

    # ── data parsing ───────────────────────────────────────────────────────────

    @staticmethod
    def _trip_average(
        trip: dict[str, Any], key: str, final: bool, unit_key: str | None = None,
    ) -> float | None:
        """#2136: one consumption average on the right scale.

        A unit the trip declares (``<key>Unit``) decides: the per-100 unit the
        website dialect uses is taken as it stands, any other unit (mpg ...)
        gives no value rather than a wrong one. Without a unit the answer
        decides: the app route is in final units, the older ``tripstatistics``
        address ships tenths. ``unit_key`` names the ``_TRIP_UNITS`` entry when
        ``key`` is an older spelling of it. A negative value (net recuperation)
        is kept.
        """
        from ..auth._website_authproxy import _TRIP_UNITS  # noqa: PLC0415

        raw = trip.get(key)
        if not isinstance(raw, (int, float)):
            return None
        unit = trip.get(f"{key}Unit")
        if unit is not None:
            return float(raw) if str(unit) == _TRIP_UNITS.get(unit_key or key) else None
        return float(raw) if final else float(raw) / 10.0

    @classmethod
    def _trip_electric_average(cls, trip: dict[str, Any], final: bool) -> float | None:
        """The electric average under the older name, else the app's name (#1805).

        The older name wins when it is present; the scale and the unit follow
        the key that was read (#2136).
        """
        key = "averageElectricEngineConsumption"
        if trip.get(key) is None:
            key = "averageElectricConsumption"
        return cls._trip_average(
            trip, key, final, unit_key="averageElectricConsumption",
        )

    def _trip_consumption(
        self, trip: dict[str, Any], final: bool, distance_km: float | None,
    ) -> dict[str, float]:
        """The consumption averages and energy totals one trip carries (#1805).

        Used for the last trip and for every entry of the trip list, so the
        two cannot drift: same field names, same unit handling (``final``, a
        declared unit, the divide-by-ten of the older address, #2136).
        Returns only what the trip carries or what follows from it: ``avg_fuel``
        (l/100 km), ``avg_electric`` (kWh/100 km), ``total_fuel`` (l),
        ``total_electric`` (kWh). A total the trip does not carry is derived as
        average * distance / 100 from the same trip, and only when both exist.
        """
        out: dict[str, float] = {}
        avg_fuel = self._trip_average(trip, "averageFuelConsumption", final)
        if avg_fuel is not None:
            out["avg_fuel"] = avg_fuel
        avg_elec = self._trip_electric_average(trip, final)
        if avg_elec is not None:
            out["avg_electric"] = avg_elec
        # v2.10.0 Group A - per-trip totals. CARIAD BFF firmware ships these
        # directly under several key names; the canonical name is tried first
        # and a total is derived ONLY when no direct field is present, so a
        # backend-supplied total is never overwritten by a derived one.
        total_fuel = (
            trip.get("totalFuelConsumption_l")
            or trip.get("totalFuelConsumption_L")
            or trip.get("totalFuelConsumption")
            or trip.get("fuelConsumption_l")
        )
        if isinstance(total_fuel, (int, float)):
            out["total_fuel"] = float(total_fuel)
        elif avg_fuel is not None and distance_km is not None:
            out["total_fuel"] = round(avg_fuel * distance_km / 100.0, 2)
        total_elec = (
            trip.get("totalElectricConsumption_kwh")
            or trip.get("totalElectricEngineConsumption_kwh")
            or trip.get("totalElectricConsumption")
        )
        if isinstance(total_elec, (int, float)):
            out["total_electric"] = float(total_elec)
        elif avg_elec is not None and distance_km is not None:
            out["total_electric"] = round(avg_elec * distance_km / 100.0, 2)
        return out

    def _parse_trip_statistics(
        self,
        d: VehicleData,
        short_term: dict[str, Any],
        long_term: dict[str, Any],
    ) -> None:
        """v2.7.0b11 — populate trip + lifetime fields from tripstatistics.

        Cariad-BFF response shape (both shortTerm and longTerm):
            {"tripData": [
                {"tripEndTimestamp": "...", "mileage_km": 142,
                 "travelTime": 113, "averageSpeed_kmph": 75,
                 "averageFuelConsumption": 68,  # int x10 (=> 6.8 l/100km)
                 "averageElectricEngineConsumption": 0,  # int x10 (kWh/100km)
                 "averageRecuperation": 12,
                 "overallMileage_km": 143229,
                 ...},
                ...
            ]}

        shortTerm trips: last ~15 individual drives, ordered most-recent first.
        longTerm trips: cumulative aggregate per cycle (since last reset).

        We populate:
          - last_trip_* fields from shortTerm[0]
          - recent_trips list (5 entries) from shortTerm[:5] for the
            extra_state_attributes on the last_trip_distance_km sensor
          - lifetime_* fields from longTerm[0] (the active aggregate)
        """
        # ---- shortTerm: most recent trip + recent trips list ----
        short = short_term.get("tripData") if isinstance(short_term, dict) else None
        if isinstance(short, list) and short:
            last = short[0]
            if isinstance(last, dict):
                # mileage_km may be int or float
                mileage = last.get("mileage_km")
                if isinstance(mileage, (int, float)):
                    d.last_trip_distance_km = float(mileage)
                travel = last.get("travelTime")
                if isinstance(travel, (int, float)):
                    d.last_trip_duration_min = int(travel)
                avg_speed = last.get("averageSpeed_kmph")
                if isinstance(avg_speed, (int, float)):
                    d.last_trip_avg_speed_kmh = float(avg_speed)
                # #2136: tenths on the older address, final units on the app's.
                final = isinstance(short_term, dict) and short_term.get("units") == "final"
                cons = self._trip_consumption(last, final, d.last_trip_distance_km)
                if "avg_fuel" in cons:
                    d.last_trip_avg_fuel_consumption_l_100km = cons["avg_fuel"]
                if "avg_electric" in cons:
                    d.last_trip_avg_electric_consumption_kwh_100km = cons["avg_electric"]
                if "total_fuel" in cons:
                    d.last_trip_total_fuel_consumption_l = cons["total_fuel"]
                if "total_electric" in cons:
                    d.last_trip_total_electric_consumption_kwh = cons["total_electric"]
                ts = last.get("tripEndTimestamp")
                if isinstance(ts, str):
                    d.last_trip_timestamp = ts
                # v2.10.0 - trip-reset timestamp (audi_connect_ha
                # `shortterm_reset` parity). Field-name variants
                # observed across firmware: tripStartTimestamp,
                # resetTimestamp, dataResetAt.
                reset_ts = (
                    last.get("tripStartTimestamp")
                    or last.get("resetTimestamp")
                    or last.get("dataResetAt")
                )
                if isinstance(reset_ts, str):
                    d.last_trip_reset_at = reset_ts
            # Recent trips for extra_state_attributes: keep small.
            final = isinstance(short_term, dict) and short_term.get("units") == "final"
            recent: list[dict[str, Any]] = []
            for trip in short[:5]:
                if not isinstance(trip, dict):
                    continue
                row: dict[str, Any] = {
                    "timestamp": trip.get("tripEndTimestamp"),
                    "distance_km": trip.get("mileage_km"),
                    "duration_min": trip.get("travelTime"),
                    "avg_speed_kmh": trip.get("averageSpeed_kmph"),
                }
                # #1805: the consumption and energy of each listed trip, only
                # when the entry carries them. The averages use the key names
                # of the older tripstatistics route's ``recent_trips``
                # (coordinator.py); the totals follow ``last_trip_total_*``.
                tmil = trip.get("mileage_km")
                cons = self._trip_consumption(
                    trip, final, float(tmil) if isinstance(tmil, (int, float)) else None,
                )
                for src, dst in (
                    ("avg_fuel", "avg_fuel_l_100km"),
                    ("avg_electric", "avg_electric_kwh_100km"),
                    ("total_fuel", "total_fuel_l"),
                    ("total_electric", "total_electric_kwh"),
                ):
                    if src in cons:
                        row[dst] = cons[src]
                recent.append(row)
            d.recent_trips = recent

        # ---- longTerm: lifetime cumulative ----
        long_trips = long_term.get("tripData") if isinstance(long_term, dict) else None
        if isinstance(long_trips, list) and long_trips:
            first = long_trips[0]
            if isinstance(first, dict):
                lt_final = (
                    isinstance(long_term, dict) and long_term.get("units") == "final"
                )
                # Unchanged from before #2136 on purpose: a 0 odometer is no
                # reading, and lifetime_distance_km feeds a TOTAL_INCREASING
                # sensor that would read a 0 as a reset.
                lifetime_km = (
                    first.get("overallMileage_km")
                    or first.get("mileage_km")
                )
                if isinstance(lifetime_km, (int, float)):
                    d.lifetime_distance_km = float(lifetime_km)
                lt_fuel = self._trip_average(first, "averageFuelConsumption", lt_final)
                if lt_fuel is not None:
                    d.lifetime_avg_fuel_consumption_l_100km = lt_fuel
                lt_elec = self._trip_electric_average(first, lt_final)
                if lt_elec is not None:
                    d.lifetime_avg_electric_consumption_kwh_100km = lt_elec
                if lt_final:
                    # #2136: on the app's address the long-term trip is the
                    # window since the last reset, the same reading the website
                    # dialect maps to these fields. Explicit None tests: 0 is a
                    # valid reading. lifetime_distance_km above keeps its
                    # meaning (the odometer) on purpose.
                    win_km = first.get("mileage_km")
                    if isinstance(win_km, (int, float)):
                        d.lifetime_trip_distance_km = int(round(win_km))
                    win_start = first.get("startMileage_km")
                    if isinstance(win_start, (int, float)):
                        d.lifetime_trip_start_odometer_km = int(round(win_start))
                    win_time = first.get("travelTime")
                    if isinstance(win_time, (int, float)):
                        d.lifetime_travel_time_min = int(win_time)
                    win_speed = first.get("averageSpeed_kmph")
                    if isinstance(win_speed, (int, float)):
                        d.lifetime_avg_speed_kmh = float(win_speed)
                    # The app's totals over the same window; the fuel key
                    # comes with a capital L there. isinstance, not "or": 0 is
                    # a valid reading.
                    win_elec = first.get("totalElectricConsumption_kwh")
                    if isinstance(win_elec, (int, float)):
                        d.lifetime_trip_total_electric_consumption_kwh = float(win_elec)
                    win_fuel = first.get("totalFuelConsumption_L")
                    if not isinstance(win_fuel, (int, float)):
                        win_fuel = first.get("totalFuelConsumption_l")
                    if isinstance(win_fuel, (int, float)):
                        d.lifetime_trip_total_fuel_consumption_l = float(win_fuel)

    def _parse_refuel_trip(
        self,
        d: VehicleData,
        cyclic: dict[str, Any],
    ) -> None:
        """v2.10.0 - parse the cyclic / refuel trip aggregator.

        CARIAD BFF tripstatistics?type=cyclic ships the same field
        shape as shortTerm / longTerm but the data window is reset by
        the vehicle on every tank-fill or charge-completion event.
        Useful as the "kWh per charge" / "L per tank" Energy-Dashboard
        building block that today is missing in the HA-VAG ecosystem.

        Shape (per CARIAD BFF, mirrored from the shortTerm parser):
            {"tripData": [
                {"tripEndTimestamp": "...", "mileage_km": 412,
                 "travelTime": 387, "averageSpeed_kmph": 64,
                 "averageFuelConsumption": 58,  # int x10
                 "averageElectricEngineConsumption": 0,
                 "averageRecuperation": 18,
                 "totalElectricConsumption_kwh": 0,
                 "totalFuelConsumption_l": 23.4,
                 ...}
            ]}

        ``tripData[0]`` is the current cycle. Older cycles (one per
        previous refuel) tail behind in tripData[1:] but we expose
        only the current cycle as sensors; older cycles stay in the
        raw diagnostics dump for users that want history.
        """
        if not isinstance(cyclic, dict):
            return
        trips = cyclic.get("tripData")
        if not isinstance(trips, list) or not trips:
            return
        first = trips[0]
        if not isinstance(first, dict):
            return

        mileage = first.get("mileage_km")
        if isinstance(mileage, (int, float)):
            d.refuel_trip_distance_km = float(mileage)
        travel = first.get("travelTime")
        if isinstance(travel, (int, float)):
            d.refuel_trip_duration_min = int(travel)
        avg_speed = first.get("averageSpeed_kmph")
        if isinstance(avg_speed, (int, float)):
            d.refuel_trip_avg_speed_kmh = float(avg_speed)
        final = cyclic.get("units") == "final"  # #2136
        avg_fuel = self._trip_average(first, "averageFuelConsumption", final)
        if avg_fuel is not None:
            d.refuel_trip_avg_fuel_consumption_l_100km = avg_fuel
        avg_elec = self._trip_electric_average(first, final)
        if avg_elec is not None:
            d.refuel_trip_avg_electric_consumption_kwh_100km = avg_elec
        # Totals - some firmware ships these directly; others require
        # derivation from avg * distance. Try direct first, fall through
        # to the derived form when avg + distance are both present.
        total_fuel = first.get("totalFuelConsumption_l")
        if isinstance(total_fuel, (int, float)):
            d.refuel_trip_total_fuel_consumption_l = float(total_fuel)
        elif (
            d.refuel_trip_avg_fuel_consumption_l_100km is not None
            and d.refuel_trip_distance_km is not None
        ):
            d.refuel_trip_total_fuel_consumption_l = round(
                d.refuel_trip_avg_fuel_consumption_l_100km
                * d.refuel_trip_distance_km / 100.0, 2,
            )
        total_elec = first.get("totalElectricConsumption_kwh")
        if isinstance(total_elec, (int, float)):
            d.refuel_trip_total_electric_consumption_kwh = float(total_elec)
        elif (
            d.refuel_trip_avg_electric_consumption_kwh_100km is not None
            and d.refuel_trip_distance_km is not None
        ):
            d.refuel_trip_total_electric_consumption_kwh = round(
                d.refuel_trip_avg_electric_consumption_kwh_100km
                * d.refuel_trip_distance_km / 100.0, 2,
            )
        recup = first.get("averageRecuperation")
        if isinstance(recup, (int, float)):
            # Int x10 on the older address. On the app's address the answer is
            # in final units; the unit of this one field is not confirmed.
            d.refuel_trip_recuperation_kwh = (
                float(recup) if final else float(recup) / 10.0
            )
        ts = first.get("tripEndTimestamp")
        if isinstance(ts, str):
            d.refuel_trip_timestamp = ts

    def _parse_status(
        self,
        vin: str,
        raw: dict[str, Any],
        parking: dict[str, Any],
    ) -> VehicleData:
        """Map raw selectivestatus JSON → VehicleData.

        Path documentation: docs/research/VAG_GROUP_ECOSYSTEM.md
        """
        v = self._val
        d = VehicleData(vin=vin)

        # v2.8.0 quick win D — per-sub-job presence telemetry. The
        # selectivestatus response packs many logical jobs into one call;
        # this records which sub-blocks shipped so diagnostics can show
        # "tyre_pressure stopped flowing on 2026-06-01" without us having
        # to wrap every parser branch in a context manager.
        if isinstance(raw, dict):
            self._note_parser_job(
                "charging", present=isinstance(raw.get("charging"), dict),
            )
            self._note_parser_job(
                "climatisation",
                present=isinstance(raw.get("climatisation"), dict),
            )
            self._note_parser_job(
                "oil_level", present=isinstance(raw.get("oilLevel"), dict),
            )
            self._note_parser_job(
                "tyre_pressure",
                present=isinstance(raw.get("tyrePressure"), dict),
            )
            self._note_parser_job(
                "auxiliary_heating",
                present=isinstance(raw.get("auxiliaryHeating"), dict),
            )
            self._note_parser_job(
                "service_care",
                present=isinstance(raw.get("vehicleHealthInspection"), dict),
            )
            self._note_parser_job(
                "door_lock",
                present=isinstance(
                    self._val(raw, "access", "accessStatus", "value"),
                    dict,
                ),
            )

        # ── Model name + owner nickname from the vehicles list ────────────────
        # Two distinct slots on purpose: ``model`` is a generic designation
        # that may be published in a public reporter issue title and drives
        # the HA device name, while ``nickname`` is owner-typed text that
        # stays in the redacted ``vehicle_nickname`` field.
        meta = getattr(self, "_vehicle_metadata", {}).get(vin, {})
        if meta.get("model"):
            d.model = meta["model"]
        if meta.get("nickname"):
            d.vehicle_nickname = meta["nickname"]
        # The REST vehicles-list often carries NO model name (e.g. an Audi S6
        # returns an empty ``model``, so the device fell back to "Audi (2021)").
        # The vgql media block we already fetch for render images also carries
        # the proper localized designation — media.longName ("S6 Avant TDI") —
        # plus the exterior colour. Surface those, and fall back the model to the
        # media long/short name when the REST list gave nothing.
        img = getattr(self, "_image_data", {}).get(vin)
        if img is not None:
            if img.short_name and not d.media_short_name:
                d.media_short_name = img.short_name
            if img.long_name and not d.media_long_name:
                d.media_long_name = img.long_name
            if not d.model and (img.long_name or img.short_name):
                d.model = img.long_name or img.short_name
            if img.exterior_color and not d.exterior_color:
                d.exterior_color = img.exterior_color
            # A car discovered only via the vgql garage (not in the BFF list) has
            # no REST metadata, so take its model year from the vgql core block.
            if img.model_year and not d.model_year:
                d.model_year = img.model_year
            # vgql coverage (#928-audit, 2026-08-28) — authoritative drivetrain
            # classification + the stable customer-service id, both from the same
            # userVehicles query. Gap-fill only (never overwrite a real value).
            if img.drive_train and not d.drive_train:
                d.drive_train = img.drive_train
            if img.csid and not d.csid:
                d.csid = img.csid
        # v1.10.1 (#58) — safe_int. The model_year metadata sometimes
        # arrives as a 4-digit string and sometimes as int depending on
        # how the auth flow normalised the user profile JSON.
        d.model_year = safe_int(meta.get("model_year"), default=d.model_year)

        # #1538 — VW's relations response classifies the drivetrain explicitly via
        # ``carnetAllocationType`` (e.g. ``CARNET_ENROLLMENT_APPLICATION:ICE`` on a
        # Golf GTD). It is the one authoritative signal that survives an EMPTY
        # telemetry feed: an ICE car whose EU-Data-Act feed is no_content and whose
        # authproxy status carries no fuel/range block otherwise stays
        # has_combustion=False. Take the type after the last ':' and apply it as an
        # ADDITIVE hint — only ever set a flag True, never force False, so a richer
        # telemetry signal below still wins and this can't re-introduce a phantom
        # flag (cf. #1316). is_electric/is_hybrid are re-derived from these flags at
        # the end of the drivetrain parsing below.
        _atype = str(meta.get("allocation_type") or "").rsplit(":", 1)[-1].strip().upper()
        if _atype in ("ICE", "COMBUSTION"):
            d.has_combustion = True
        elif _atype in ("BEV", "ELECTRIC", "EV"):
            d.has_battery = True
        elif _atype in ("HYBRID", "PHEV", "PLUGINHYBRID", "PLUG_IN_HYBRID"):
            d.has_battery = True
            d.has_combustion = True

        # ── Charging ──────────────────────────────────────────────────────────
        # #923-sweep — drop the no-reading sentinel so 'invalid' never reaches the
        # sensor; is_charging below then correctly stays unknown (isinstance(None)).
        d.charging_state = drop_charge_sentinel(
            v(raw, "charging", "chargingStatus", "value", "chargingState"))
        # v2.0.1 (#131 follow-up) — defensive: keep is_charging None
        # when charging_state is missing (preserves "unknown" semantics).
        if isinstance(d.charging_state, str):
            d.is_charging = d.charging_state.upper() == "CHARGING"
        # The charging_scenario sensor exists and the EU-DA portal populates it,
        # but the BFF path never read chargingScenario — so it was permanently dark
        # on every BFF-primary car (Audi EU, audi_na, VW-EU-BFF). Read it here.
        _scenario = drop_charge_sentinel(  # #923-sweep
            v(raw, "charging", "chargingStatus", "value", "chargingScenario"))
        if isinstance(_scenario, str) and _scenario:
            d.charging_scenario = _scenario.strip().upper()
        d.charging_power_kw = v(raw, "charging", "chargingStatus", "value", "chargePower_kW")
        d.charging_rate_kmh = v(raw, "charging", "chargingStatus", "value", "chargeRate_kmph")

        # v2.10.0 - real-time (instant) charge rate, distinct from the
        # averaged chargeRate_kmph above. The CARIAD BFF ships this
        # under different keys across firmware generations; field-name
        # variants tried defensively. None when the firmware does not
        # expose a separate instant rate, in which case the existing
        # charging_rate_kmh remains the only signal.
        actual_rate = (
            v(raw, "charging", "actualChargeRate", "value")
            or v(raw, "charging", "chargingStatus", "value", "actualChargeRate")
            or v(raw, "charging", "chargingStatus", "value", "instantChargeRate_kW")
        )
        if isinstance(actual_rate, (int, float)):
            d.actual_charge_rate_kw = float(actual_rate)

        # v2.10.0 - Audi-only charging port LED color. Audi vehicles
        # ship a coloured LED ring around the charge port that signals
        # charging state to bystanders. The CARIAD BFF surfaces the
        # current colour string under several paths; defensive lookup
        # since not all Audi models report it (PPE Q6/A6 e-tron yes,
        # older B9 A4 no).
        # v2.11.0 (audi audit): consolidated with the post-block
        # ``ledColor`` write below into a single defensive chain so
        # the second assignment doesn't clobber a valid value with
        # None on PPE firmware. ``ledColor`` is the canonical upstream
        # key (audi_connect_ha); the three plugLedColor variants are
        # our scout-derived fallbacks for older / PPE shape variance.
        led_color = (
            v(raw, "charging", "plugStatus", "value", "ledColor")
            or v(raw, "access", "accessStatus", "value", "plugLedColor")
            or v(raw, "charging", "plugStatus", "value", "plugLedColor")
            or v(raw, "charging", "chargingStatus", "value", "plugLedColor")
        )
        led_color = drop_charge_sentinel(led_color)  # #923-sweep — 'invalid' → None
        if isinstance(led_color, str) and led_color:
            d.plug_led_color = led_color

        # v1.27.2 — scout #181 (Audi): pending charging-settings change requests.
        # Surfaced as a count diagnostic so users can verify their
        # putChargingSettings POSTs actually queued. Empty list = idle.
        pending = v(raw, "charging", "chargingSettings", "requests")
        if isinstance(pending, list):
            d.charging_settings_pending = len(pending)

        # v2.2.3 — scout #268 (VW EU arvcer, 2026-05-21): mirror of the
        # above pattern for ``charging.chargingStatus.requests`` (start/
        # stop charging commands queued on the chargingStatus side, vs.
        # putChargingSettings on the chargingSettings side). Same shape
        # ``[1 items]`` observed in the scout-report. Surfaced as
        # ``charging_status_pending`` so users can verify their
        # ``vag_connect.start_charging`` / ``stop_charging`` requests
        # actually queued at the backend. Defensive list-check keeps
        # the field None when the leaf is absent (phantom-gate honest).
        status_pending = v(raw, "charging", "chargingStatus", "requests")
        if isinstance(status_pending, list):
            d.charging_status_pending = len(status_pending)

        # v2.15.8 — scout #583 (Audi): third charging-side ``.requests``
        # sibling — ``charging.chargeMode.requests``. The chargeMode sub-job
        # gained its own pending-requests queue (mirror of chargingSettings /
        # chargingStatus): queued chargeMode-change POSTs (manual <-> timer).
        # Same ``[1 items]`` list shape — surfaced as a count so users can
        # verify a chargeMode change actually queued. None when leaf absent.
        mode_pending = v(raw, "charging", "chargeMode", "requests")
        if isinstance(mode_pending, list):
            d.charging_mode_pending = len(mode_pending)

        # v2.17.5 — fourth *.requests sibling: batteryChargingCare.
        # chargingCareSettings.requests counts queued battery-care changes
        # (we already parse batteryCareMode/batteryCareTargetSoc from this
        # container). Same [N items] count diagnostic; None when leaf absent.
        care_pending = v(
            raw, "batteryChargingCare", "chargingCareSettings", "requests"
        )
        if isinstance(care_pending, list):
            d.charging_care_pending = len(care_pending)

        # v2.18.0 — Scout #799: queued charge-PROFILE changes. Same [N items]
        # count diagnostic as the *_pending family; None when the leaf is absent.
        profiles_pending = v(raw, "automation", "chargingProfiles", "requests")
        if isinstance(profiles_pending, list):
            d.charging_profiles_pending = len(profiles_pending)

        # #442 — parse the profile LIST (not just the queued-change count above)
        # so the per-location target-SoC entities, which only lit up for
        # SEAT/CUPRA until now, populate for VW EU / Audi too. Try both firmware
        # container spellings; the defensive helper skips shapes we have not seen.
        cp_value = v(raw, "automation", "chargingProfiles", "value")
        if not isinstance(cp_value, dict):
            cp_value = v(raw, "chargingProfiles", "chargingProfilesStatus", "value")
        parsed_cp = _parse_bff_charging_profiles(cp_value)
        if parsed_cp.get("charging_profiles"):
            d.charging_profiles = parsed_cp["charging_profiles"]
            d.charging_profiles_count = parsed_cp.get("charging_profiles_count")
            _cp_soc = parsed_cp.get("active_charging_profile_target_soc_pct")
            if _cp_soc is not None:
                d.active_charging_profile_target_soc_pct = _cp_soc
            _cp_name = parsed_cp.get("active_charging_profile_name")
            if _cp_name:
                d.active_charging_profile_name = _cp_name

        # v2.18.0 — Scout #801: queued climate-TIMER schedule changes (distinct
        # from climatisation start/stop, which is climatisationStatus.requests).
        timers_pending = v(
            raw, "climatisationTimers", "climatisationTimersStatus", "requests"
        )
        if timers_pending is None:
            # Scout #1030 (Audi) — same queue under the ``automation`` container
            # and a SINGULAR "Timer", mirroring the duality that already exists
            # for charging profiles (automation.chargingProfiles.value.* vs
            # chargingProfiles.chargingProfilesStatus.*). Same meaning, same
            # target; only the spelling differs by firmware.
            timers_pending = v(
                raw, "automation", "climatisationTimer", "requests"
            )
        if isinstance(timers_pending, list):
            d.climatisation_timers_pending = len(timers_pending)

        # v2.3.0 — scout #264 (Audi moltke69 2026-05-19) — route-aware
        # smart charging fields. The Cariad-BFF backend ships a
        # navigation-aware SoC target (e.g. "charge until you have
        # enough for the next planned destination") and the companion
        # ETA. Distinct semantic from the static ``target_soc_pct`` /
        # ``remaining_charge_time_min`` siblings — kept as separate
        # entities so dashboards can show both ("static target: 90%
        # vs. nav target: 65%"). Defensive int-cast: backend ships
        # raw ints in Audi tests, but Skoda firmware has previously
        # surfaced floats on similar fields → safe-int handles both.
        nav_target = v(raw, "charging", "batteryStatus", "value", "navigationTargetSOC_pct")
        if isinstance(nav_target, (int, float)):
            d.nav_target_soc_pct = int(nav_target)
        nav_eta = v(raw, "charging", "chargingStatus", "value", "remainingChargingTimeNavigation_min")
        if isinstance(nav_eta, (int, float)):
            d.remaining_charge_time_nav_min = int(nav_eta)

        # We Connect app 4.8.1 (BatteryStatus.chargePowerLimitationReason, an
        # optional string-wrapper enum). The vocabulary is not known from the
        # app, so the raw token is passed through and never mapped or dropped.
        power_limit = v(raw, "charging", "batteryStatus", "value", "chargePowerLimitationReason")
        if isinstance(power_limit, str) and power_limit.strip():
            d.charge_power_limitation_reason = power_limit.strip()

        # v2.11.0: ``ledColor`` extraction consolidated into the
        # defensive chain at the top of this section so a second
        # unconditional write doesn't clobber a valid PPE plugLedColor.
        ext_power = v(raw, "charging", "plugStatus", "value", "externalPower")
        if isinstance(ext_power, str):
            d.external_power_available = ext_power.lower() == "available"

        # v1.26.0 Welle-6 Feature Backlog (#173) — Battery-Care for VW EU/Audi.
        # Skoda + CUPRA/SEAT have these via own paths since v1.17.5; VW EU/Audi
        # finally exposed via Cariad-BFF (paths from scout reports
        # #144/#145/#146/#147 — were silenced in v1.19.3, now wired as features).
        # v2.11.0 (volkswagencarnet vw_const source-verified): the
        # canonical parent block is `batteryChargingCare`, not
        # `charging`. Pre-v2.11.0 we read `charging.chargingCareSettings`
        # FIRST and the dedicated batteryChargingCare job (already in
        # _SELECTIVE_STATUS_JOBS) was a fallback - flipped the order
        # so the canonical source wins.
        care_mode = (
            v(raw, "batteryChargingCare", "chargingCareSettings", "value", "batteryCareMode")
            or v(raw, "charging", "chargingCareSettings", "value", "batteryCareMode")
        )
        if isinstance(care_mode, str):
            up = care_mode.upper()
            if up in ("ACTIVATED", "ACTIVE", "ON", "TRUE"):
                d.battery_care_enabled = True
            elif up in ("DEACTIVATED", "INACTIVE", "OFF", "FALSE"):
                d.battery_care_enabled = False
        care_target = (
            v(raw, "batteryChargingCare", "chargingCareSettings", "value", "batteryCareTargetSoc")
            or v(raw, "charging", "chargingCareSettings", "value", "batteryCareTargetSoc")
        )
        d.battery_care_target_soc_pct = safe_int(care_target)
        # v2.15.1 — flat `batteryCareTargetSOC_pct` is a FALLBACK ONLY behind the
        # canonical batteryChargingCare path above. Only fill it when that path
        # left the field None — do NOT double-map / clobber a real value.
        if d.battery_care_target_soc_pct is None:
            _bcare_flat = _find_flat(raw, "batteryCareTargetSOC_pct")
            d.battery_care_target_soc_pct = safe_int(_bcare_flat)

        # v1.26.0 — Auto-Unlock plug when charged. From scout #144 VW ID.4 Pro.
        auto_unlock_raw = v(raw, "charging", "chargingSettings", "value", "autoUnlockPlugWhenCharged")
        if isinstance(auto_unlock_raw, str):
            up = auto_unlock_raw.upper()
            if up in ("PERMANENT", "ON", "ACTIVATED", "TRUE", "YES"):
                d.auto_unlock_when_charged = True
            elif up in ("OFF", "DEACTIVATED", "FALSE", "NO"):
                d.auto_unlock_when_charged = False

        # v1.26.0 — Next-Charging-Timer info (read-side complement to v1.16.0
        # write-side). From scout #144/#145/#146/#147 (3-user convergence).
        # v2.15.4 (#530 audi) — some Audi firmware ships the same two fields
        # under a DIFFERENT container: ``chargingProfiles.chargingProfilesStatus
        # .value.nextChargingTimer.{id,targetSOCreachable}`` instead of the
        # ``automation.chargingProfiles.value.nextChargingTimer.*`` path. Keep
        # the automation path PRIMARY; the chargingProfilesStatus container is a
        # FALLBACK (first-non-null wins). Same model fields/entities/i18n.
        nct_id = v(raw, "automation", "chargingProfiles", "value", "nextChargingTimer", "id")
        if nct_id is None:
            nct_id = v(
                raw, "chargingProfiles", "chargingProfilesStatus", "value",
                "nextChargingTimer", "id",
            )
        d.next_charging_timer_id = safe_int(nct_id)
        nct_target = v(
            raw, "automation", "chargingProfiles", "value",
            "nextChargingTimer", "targetSOCreachable",
        )
        if nct_target is None:
            nct_target = v(
                raw, "chargingProfiles", "chargingProfilesStatus", "value",
                "nextChargingTimer", "targetSOCreachable",
            )
        nct_target = drop_charge_sentinel(nct_target)  # #923-sweep — 'invalid' → None
        if isinstance(nct_target, str) and nct_target:
            d.next_charging_timer_target_soc_reachable = nct_target

        # v1.10.1 (#58) — safe_int. New CARIAD firmware shipped this as
        # a stringified decimal at least once — see myskoda #503.
        remaining_min = safe_int(
            v(raw, "charging", "chargingStatus", "value", "remainingChargingTimeToComplete_min")
        )
        if remaining_min is not None:
            d.charge_complete_eta = datetime.now(tz=timezone.utc) + timedelta(minutes=remaining_min)

        d.battery_soc = v(raw, "charging", "batteryStatus", "value", "currentSOC_pct")
        # v1.10.0 (#94) — ``range_km`` headline assignment moved to the
        # consolidated PHEV-range block further down. Reading the battery
        # range here would clobber the per-engine logic for hybrids where
        # the battery range and the engine block disagree.

        # v2.8.0 — Pydantic dual-write scaffold removed (task #44 dead-
        # weight cleanup). The v2.2.0 Phase 5b foundation had a single
        # call site here whose return value was discarded, and its
        # import-time site-packages walk triggered "Detected blocking
        # call to listdir" warnings on every fresh HA startup. The
        # scaffold never grew past one model so it was removed rather
        # than expanded.

        plug_state = v(raw, "charging", "plugStatus", "value", "plugConnectionState")
        # v2.0.1 (#131 follow-up) — defensive parsing.
        if isinstance(plug_state, str):
            d.plug_connected = plug_state.upper() == "CONNECTED"
            # v2.17.5 (#770) — don't surface the CARIAD 'invalid'/'unsupported'
            # sentinel as a raw plug-state text sensor (the boolean above is
            # already safe via the positive == CONNECTED test). Mirror the
            # climatisation 'invalid' handling and keep the text state unknown.
            d.plug_state = (
                None
                if plug_state.upper() in ("INVALID", "UNSUPPORTED")
                else plug_state
            )
        else:
            d.plug_state = plug_state
        # v2.0.1 (#131 follow-up) — defensive parsing.
        plug_lock = v(raw, "charging", "plugStatus", "value", "plugLockState")
        if isinstance(plug_lock, str):
            d.connector_locked = plug_lock.upper() == "LOCKED"

        d.target_soc = v(raw, "charging", "chargingSettings", "value", "targetSOC_pct")
        # v2.11.0 (volkswagencarnet PR #328, merged 2026-06-01) - CARIAD-BFF
        # now exposes a dedicated chargeMode sub-job under selectivestatus
        # charging block. preferredChargeMode + availableChargeModes are
        # real backend additions (independent of the auth crisis). Values
        # observed: "manual", "timer", "preferredChargingTimes",
        # "timerChargingWithClimatisation".
        preferred = drop_charge_sentinel(  # #923-sweep
            v(raw, "charging", "chargeMode", "value", "preferredChargeMode"))
        if isinstance(preferred, str) and preferred:
            d.charging_preferred_mode = preferred
        available = v(raw, "charging", "chargeMode", "value", "availableChargeModes")
        if isinstance(available, list):
            d.available_charge_modes = [
                m for m in available if isinstance(m, str) and m
            ]
        d.charge_mode = (
            v(raw, "charging", "chargingStatus", "value", "chargeMode")
            or v(raw, "charging", "chargeMode", "value")
        )
        d.min_soc = v(raw, "charging", "chargingSettings", "value", "minChargeLimit_pct")
        # v1.10.1 (#58) — safe_float for max charge current too. The
        # ``_A`` field is a clean integer in #90's Live-Dump (16) but the
        # legacy enum form was a string ("MAXIMUM"); this normalises.
        max_ac = safe_float(
            v(raw, "charging", "chargingSettings", "value", "maxChargeCurrentAC_A")
        )
        if max_ac is not None:
            d.max_charge_current = max_ac
        d.auto_unlock_charge = (
            v(raw, "charging", "chargingSettings", "value", "autoUnlockPlugWhenChargedAC") == "ON"
        )

        # v3.0.2 (#1104, Lagaff86) — screen the no-reading sentinel like the
        # plug and climatisation states above already do. The BFF sends a bare
        # ``invalid`` (and ``unsupported``) when it has no charge type, which
        # used to land in Recorder as if it were a real type: an e-tron GT
        # logged 90 such episodes, mostly ``off -> invalid -> off`` while parked.
        charging_type = drop_charge_sentinel(
            v(raw, "charging", "chargingStatus", "value", "chargeType")
        )
        d.charging_type = charging_type

        # ── Drivetrain detection ───────────────────────────────────────────────
        # v1.11.1 (#96 root-cause fix) — VW Golf 7 GTE 2015 + Passat
        # B7/B8 GTE return ``fuelStatus.rangeStatus = {"error": ...}``
        # instead of the ``.value.primaryEngine/.secondaryEngine`` block.
        # Without these fallback paths, ``has_combustion`` stayed False
        # even though ``measurements.fuelLevelStatus.value.primaryEngineType
        # = "gasoline"`` was published — and the data-present gate then
        # blocked both the ``fuel_level`` and ``combustion_range_km``
        # entities. Issue #96 acceptance criteria documented this exactly
        # (evcc-io/evcc#19045 trace shows the same pattern on Passat GTE).
        #
        # Fix: collect engine types from FOUR sources (was 2):
        #   1. fuelStatus.rangeStatus.value.primaryEngine.type
        #   2. fuelStatus.rangeStatus.value.secondaryEngine.type
        #   3. measurements.fuelLevelStatus.value.primaryEngineType  ← NEW
        #   4. measurements.fuelLevelStatus.value.secondaryEngineType  ← NEW
        # AND treat ``carType="hybrid"`` as both battery+combustion (was
        # only matching substring "electric"/"gasoline"/"diesel"/"gas",
        # which missed pure "hybrid" — verified live on Passat GTE).
        primary_engine = v(raw, "fuelStatus", "rangeStatus", "value", "primaryEngine", "type")
        secondary_engine = v(raw, "fuelStatus", "rangeStatus", "value", "secondaryEngine", "type")
        # New: also read measurements engine-type fields. Same backend
        # value, different path — populated even when fuelStatus errors.
        ms_primary = v(raw, "measurements", "fuelLevelStatus", "value", "primaryEngineType")
        ms_secondary = v(raw, "measurements", "fuelLevelStatus", "value", "secondaryEngineType")
        # carType can live under either fuelStatus or measurements.
        car_type = (
            v(raw, "fuelStatus", "rangeStatus", "value", "carType")
            or v(raw, "measurements", "fuelLevelStatus", "value", "carType")
        )

        electric_types = {"electric", "ev"}
        combustion_types = {"gasoline", "petrol", "diesel", "gas", "cng", "lpg"}

        # Iterate ALL four engine-type fields; whichever the API publishes
        # is enough to set the drivetrain flag.
        for engine_type_raw in (primary_engine, secondary_engine, ms_primary, ms_secondary):
            if not engine_type_raw:
                continue
            lower = str(engine_type_raw).lower()
            if lower in electric_types:
                d.has_battery = True
            if lower in combustion_types:
                d.has_combustion = True

        if car_type:
            lower = str(car_type).lower()
            if "electric" in lower:
                d.has_battery = True
            if any(x in lower for x in ("gasoline", "petrol", "diesel", "gas")):
                d.has_combustion = True
            # v1.11.1 (#96) — pure ``hybrid`` / ``phev`` / ``plug-in
            # hybrid`` carType means BOTH drivetrains. Pre-1.11.1 missed
            # this and Passat GTE with carType="hybrid" but no engine
            # detail blocks ended up has_combustion=False.
            if lower in {"hybrid", "phev", "plug-in hybrid", "pluginhybrid", "plug_in_hybrid"}:
                d.has_battery = True
                d.has_combustion = True

        # v2.2.1 Phase 8 PR #2 — cross-brand engine-metadata expansion.
        # The variables ``ms_primary`` / ``ms_secondary`` / ``car_type``
        # are already read above for drivetrain-flag derivation. Now ALSO
        # populate the explicit fields that Skoda (PR #6/#220, PR #1
        # today) and CUPRA/SEAT (PR #3/#18) already use — same dataclass
        # fields, just expanded brand coverage. Audi inherits via
        # ``AudiClient(VWEUClient)`` automatically.
        #
        # Priority order for the type fields: fuelStatus block (richer
        # backend metadata) → measurements fallback (always populated).
        primary_eng = primary_engine or ms_primary
        if isinstance(primary_eng, str) and primary_eng:
            d.primary_engine_type = primary_eng
        secondary_eng = secondary_engine or ms_secondary
        if isinstance(secondary_eng, str) and secondary_eng:
            d.secondary_engine_type = secondary_eng
        if isinstance(car_type, str) and car_type:
            d.car_type = car_type

        # v2.2.1 Phase 8 PR #2/#4 — per-engine-block fuel level walk.
        # Walks both engine blocks and assigns:
        # - `secondary_engine_fuel_level_pct` from the combustion side
        #   of a PHEV (PR #2 original — Skoda parity).
        # - `primary_engine_fuel_level_pct` from the combustion side
        #   when it's the primary engine position (PR #4 cross-brand —
        #   Skoda already has this from driving-range path; this gives
        #   ICE-only VW/Audi the same field).
        #
        # The primary/secondary assignment is by POSITION in the
        # engine block, not by drivetrain. Modern PHEVs put electric
        # as primary + combustion as secondary; older Golf GTE 2015
        # firmware flipped it; ICE-only cars only have primary.
        for engine_path in (
            ("fuelStatus", "rangeStatus", "value", "primaryEngine"),
            ("fuelStatus", "rangeStatus", "value", "secondaryEngine"),
        ):
            engine_block = v(raw, *engine_path)
            if not isinstance(engine_block, dict):
                continue
            etype = (engine_block.get("type") or "").lower()
            if etype not in combustion_types:
                continue
            fuel_pct = safe_int(engine_block.get("currentFuelLevel_pct"))
            if fuel_pct is None:
                continue
            position = engine_path[-1]
            if position == "primaryEngine":
                d.primary_engine_fuel_level_pct = fuel_pct
            elif position == "secondaryEngine":
                d.secondary_engine_fuel_level_pct = fuel_pct

        d.is_electric = d.has_battery and not d.has_combustion
        d.is_hybrid = d.has_battery and d.has_combustion

        # ── Fuel / range ──────────────────────────────────────────────────────
        # v1.11.1 (#96 Track D) — fuel_level fallback from the engine
        # block. Older GTE firmware ships ``currentFuelLevel_pct``
        # INSIDE ``primaryEngine`` (when type=gasoline) — confirmed by
        # CarConnectivity log in #96. Try the well-known measurements
        # path first, fall back to whichever engine block is combustion.
        d.fuel_level = v(raw, "measurements", "fuelLevelStatus", "value", "currentFuelLevel_pct")
        if d.fuel_level is None:
            for engine_path in (
                ("fuelStatus", "rangeStatus", "value", "primaryEngine"),
                ("fuelStatus", "rangeStatus", "value", "secondaryEngine"),
            ):
                engine = v(raw, *engine_path)
                if not isinstance(engine, dict):
                    continue
                engine_type = (engine.get("type") or "").lower()
                if engine_type not in combustion_types:
                    continue
                fuel_pct = safe_int(engine.get("currentFuelLevel_pct"))
                if fuel_pct is not None:
                    d.fuel_level = fuel_pct
                    break

        # v1.10.0 (#94) — explicit per-energy-source range fields, plus
        # backward-compatible ``range_km``. Logic order matters:
        #
        # 1. Read the two CARIAD BFF engine blocks. Each carries its own
        #    ``type`` (electric/gasoline/diesel/...) plus its own
        #    ``remainingRange_km``. Older Audi diesels expose
        #    ``measurements.rangeStatus.value.dieselRange`` instead, so
        #    we fall through to that path when the engine blocks are empty.
        # 2. Map by *engine type* not by *position* — primary != electric
        #    forever. A Golf 7 GTE 2015 has primary=gasoline, secondary=
        #    electric in early firmware; modern PHEVs flip them around.
        # 3. ``total_range_km`` is its own field — only set when the API
        #    explicitly publishes it (PHEVs do, pure EVs don't).
        # 4. ``range_km`` (back-compat headline number) prefers electric
        #    for EV/PHEV, otherwise total, otherwise combustion.
        electric_types = {"electric", "ev"}
        combustion_types = {"gasoline", "petrol", "diesel", "gas", "cng", "lpg"}

        for engine_path in (
            ("fuelStatus", "rangeStatus", "value", "primaryEngine"),
            ("fuelStatus", "rangeStatus", "value", "secondaryEngine"),
        ):
            engine = v(raw, *engine_path)
            if not isinstance(engine, dict):
                continue
            engine_type = (engine.get("type") or "").lower()
            engine_range = engine.get("remainingRange_km")
            if engine_range is None:
                continue
            # v1.24.2 (audit): safe_int instead of bare int() try/except
            value = safe_int(engine_range)
            if value is None:
                continue
            if engine_type in electric_types:
                d.electric_range_km = value
            elif engine_type in combustion_types:
                d.combustion_range_km = value

        # Older Audi models (S6 TDI 2021, A6 e-tron, etc.) expose only the
        # combustion range under ``measurements.rangeStatus.value.dieselRange``
        # / ``gasolineRange`` — no ``fuelStatus.rangeStatus.value`` block.
        # Verified live on Audi S6 C8 2021 (#91).
        if d.combustion_range_km is None:
            for ms_field in ("dieselRange", "gasolineRange"):
                ms_val = v(raw, "measurements", "rangeStatus", "value", ms_field)
                if ms_val is None:
                    continue
                # CARIAD-BFF returns either a scalar km value OR a wrapped
                # ``{"distanceInKm": int}`` shape (the same dual-form shape
                # Skoda uses for its electricRange/combustionRange blocks).
                if isinstance(ms_val, dict):
                    ms_val = ms_val.get("distanceInKm")
                # v1.24.2 (audit): safe_int handles None + non-numeric
                parsed = safe_int(ms_val)
                if parsed is not None:
                    d.combustion_range_km = parsed

        # Total range — from explicit field if present.
        # v1.11.1 (#96 Track C) — older GTE firmware fails fuelStatus
        # with a ``Bad Gateway`` error object but still publishes total
        # range under ``measurements.rangeStatus.value.totalRange_km``
        # (verified via evcc-io/evcc#19045 Passat GTE trace). Both paths
        # tried in order — fuelStatus preferred when it works, falls
        # through to measurements when it doesn't.
        total_range = (
            v(raw, "fuelStatus", "rangeStatus", "value", "totalRange_km")
            or v(raw, "measurements", "rangeStatus", "value", "totalRange_km")
        )
        if total_range is not None:
            d.total_range_km = safe_int(total_range)

        # Back-compat ``range_km`` headline. Preference order matches
        # users' intuitive expectation — EVs/PHEVs see battery range as
        # primary, ICE see combustion or total.
        # v2.11.0 (volkswagencarnet source-verified): also try
        # `measurements.rangeStatus.value.electricRange` - some pure-EV
        # ID.x firmware ships only this leaf and our pre-v2.11.0 code
        # missed it.
        battery_range = (
            v(raw, "charging", "batteryStatus", "value", "cruisingRangeElectric_km")
            or v(raw, "measurements", "rangeStatus", "value", "electricRange")
        )
        if d.electric_range_km is None and battery_range is not None:
            # v1.24.2 (audit): safe_int — handles None/string/float defensively
            d.electric_range_km = safe_int(battery_range)
        if d.has_battery and d.electric_range_km is not None:
            d.range_km = d.electric_range_km
        elif d.total_range_km is not None:
            d.range_km = d.total_range_km
        elif d.combustion_range_km is not None:
            d.range_km = d.combustion_range_km

        adblue = v(raw, "measurements", "rangeStatus", "value", "adBlueRange")
        d.adblue_range_km = safe_int(adblue)

        # ── Measurements ──────────────────────────────────────────────────────
        d.odometer_km = drop_odometer_sentinel(
            v(raw, "measurements", "odometerStatus", "value", "odometer"))
        # v2.7.0b11 — outside temp ships under different key variants
        # depending on model year and brand. Try the canonical Cariad
        # name first, then Audi MY24+ variants observed in user logs.
        # All values are Kelvin; convert to Celsius after we find one.
        outside_raw = (
            v(raw, "measurements", "outsideTemperatureStatus", "value", "outsideTemperature_K")
            or v(raw, "measurements", "outsideTemperatureStatus", "value", "temperatureOutside_K")
            or v(raw, "measurements", "temperatureOutsideStatus", "value", "outsideTemperature_K")
            or v(raw, "measurements", "temperatureOutsideStatus", "value", "temperatureOutside_K")
        )
        outside_k = safe_float(outside_raw)
        d.outside_temp = round(outside_k - 273.15, 1) if outside_k is not None else None

        bat_min = v(raw, "measurements", "temperatureBatteryStatus", "value", "temperatureHvBatteryMin_K")
        bat_min_k = safe_float(bat_min)
        d.battery_temp = round(bat_min_k - 273.15, 1) if bat_min_k is not None else None

        # v2.2.0 Phase 7 PR #1 — HV battery max-temperature companion
        # to existing min (above). Both Celsius after K→C conversion.
        # Power-users monitoring thermal balance during DC fast-charging
        # want BOTH extremes, not just the min — the spread is the
        # diagnostic signal. Defensive: same safe_float + None guard.
        bat_max = v(raw, "measurements", "temperatureBatteryStatus", "value", "temperatureHvBatteryMax_K")
        bat_max_k = safe_float(bat_max)
        d.battery_temp_max = round(bat_max_k - 273.15, 1) if bat_max_k is not None else None

        # v2.10.0 Group A - HV battery min/max temperature from the
        # ``charging.batteryStatus.value`` block. Newer Born / Q4 e-tron
        # firmware ships ``minTemperature_K`` and ``maxTemperature_K``
        # under the charging block in addition to (or instead of) the
        # ``measurements.temperatureBatteryStatus`` block used above.
        # field-name variants tried defensively. Kelvin-to-Celsius
        # only when the raw value is > 200 (heuristic to distinguish
        # Kelvin from already-Celsius readings).
        hv_min_raw = (
            v(raw, "charging", "batteryStatus", "value", "minTemperature_K")
            or v(raw, "charging", "batteryStatus", "value", "minimumTemperature_K")
            or v(raw, "charging", "batteryStatus", "value", "temperatureMin_K")
        )
        hv_min_k = safe_float(hv_min_raw)
        if hv_min_k is not None:
            d.hv_battery_min_temperature_c = round(
                hv_min_k - 273.15 if hv_min_k > 200 else hv_min_k, 1,
            )
        hv_max_raw = (
            v(raw, "charging", "batteryStatus", "value", "maxTemperature_K")
            or v(raw, "charging", "batteryStatus", "value", "maximumTemperature_K")
            or v(raw, "charging", "batteryStatus", "value", "temperatureMax_K")
        )
        hv_max_k = safe_float(hv_max_raw)
        if hv_max_k is not None:
            d.hv_battery_max_temperature_c = round(
                hv_max_k - 273.15 if hv_max_k > 200 else hv_max_k, 1,
            )

        # v2.10.0 Group A - distinguish user-requested AC charge current
        # setting from the actual deliverable amperage the wallbox +
        # cable can support. Existing ``max_charge_current`` stays
        # populated from ``maxChargeCurrentAC_A`` for backward compat;
        # the two new fields below sit alongside as explicit setting /
        # actual pair. field-name variants tried defensively.
        ac_setting = (
            v(raw, "charging", "chargingSettings", "value", "maxChargeCurrentAC_setting")
            or v(raw, "charging", "chargingSettings", "value", "maxChargeCurrentACSetting")
            or v(raw, "charging", "chargingSettings", "value", "maxChargeCurrentAC_set")
        )
        ac_setting_int = safe_int(ac_setting)
        if ac_setting_int is not None:
            d.charge_max_ac_setting = ac_setting_int
        ac_ampere = (
            v(raw, "charging", "chargingSettings", "value", "maxChargeCurrentAC")
            or v(raw, "charging", "chargingStatus", "value", "maxChargeCurrentAC")
            or v(raw, "charging", "chargingSettings", "value", "maxChargeCurrentAC_actual")
        )
        ac_ampere_int = safe_int(ac_ampere)
        if ac_ampere_int is not None:
            d.charge_max_ac_ampere = ac_ampere_int
        elif isinstance(ac_ampere, str):
            # #2400 (@HWE70) — PPE/MEB cars (Q4/Q6 e-tron) report
            # ``maxChargeCurrentAC`` as a STRING enum ("maximum"/"reduced"), not
            # amps, so ``safe_int`` dropped it and the value never surfaced on the
            # BFF path. Feed the read-only ``max_charge_current_ac`` diagnostic
            # sensor the SAME upper token the EU Data Act portal and the companion
            # channel already write (#2198), so the three agree. Read-only on this
            # path: the numeric entity stays unknown (correct on an enum-only car)
            # and no write is sent on an unverified body.
            tok = ac_ampere.strip().upper()
            # Only a short alphabetic token is a plausible enum; guard against a
            # junk or overlong value from the untrusted backend reaching the state.
            if tok and len(tok) <= 32 and tok.replace("_", "").isalpha():
                d.max_charge_current_ac = tok

        # v2.10.0 Group A - Born MY24+ AC connector auto-release.
        # Field-name variants tried defensively. The boolean flag
        # surfaces under several names across firmware generations;
        # the enum ``autoReleaseState`` lives only on plugStatus.
        auto_release_raw = (
            v(raw, "charging", "chargingSettings", "value", "autoReleaseAcConnector")
            or v(raw, "charging", "plugStatus", "value", "autoUnlockPlugWhenCharged")
            or v(raw, "charging", "chargingSettings", "value", "autoReleaseAcConnectorEnabled")
        )
        if isinstance(auto_release_raw, bool):
            d.auto_release_ac_connector = auto_release_raw
        elif isinstance(auto_release_raw, str):
            up = auto_release_raw.upper()
            if up in ("PERMANENT", "ON", "ACTIVATED", "TRUE", "YES", "ENABLED"):
                d.auto_release_ac_connector = True
            elif up in ("OFF", "DEACTIVATED", "FALSE", "NO", "DISABLED"):
                d.auto_release_ac_connector = False
        auto_release_state = (
            v(raw, "charging", "plugStatus", "value", "autoReleaseState")
            or v(raw, "charging", "chargingStatus", "value", "autoReleaseState")
        )
        if isinstance(auto_release_state, str) and auto_release_state:
            d.auto_release_ac_connector_state = auto_release_state

        # v2.10.0 Group A - battery-preservation flag distinct from
        # battery_care. Born / ID.x setting that limits charging
        # dynamics (current ramp + thermal pre-conditioning) to
        # preserve cell longevity. field-name variants tried
        # defensively.
        opt_bat_raw = (
            v(raw, "charging", "chargingSettings", "value", "optimisedBatteryUse")
            or v(raw, "charging", "chargingSettings", "value", "optimizedBatteryUse")
            or v(raw, "charging", "chargingCareSettings", "value", "optimisedBatteryUse")
        )
        if isinstance(opt_bat_raw, bool):
            d.optimised_battery_use = opt_bat_raw
        elif isinstance(opt_bat_raw, str):
            up = opt_bat_raw.upper()
            if up in ("ACTIVATED", "ACTIVE", "ON", "TRUE", "ENABLED"):
                d.optimised_battery_use = True
            elif up in ("DEACTIVATED", "INACTIVE", "OFF", "FALSE", "DISABLED"):
                d.optimised_battery_use = False

        # v2.10.0 Group A - active ventilation (cabin air-circulation
        # without heating / cooling). Surfaces under the climatisation
        # block as a sibling status enum + remaining time. field-name
        # variants tried defensively. State is one of ``off`` /
        # ``running`` / ``finished``.
        vent_state = (
            v(raw, "climatisation", "climatisationStatus", "value", "ventilationState")
            or v(raw, "climatisation", "ventilationStatus", "value", "ventilationState")
            or v(raw, "climatisation", "climatisationStatus", "value", "activeVentilationState")
            # v2.21.0 — the backend also ships active ventilation under its own
            # ``activeVentilationStatus`` container using the generic
            # ``climatisationState`` name (#845/#856/#859). Consume that spelling
            # too so it stops surfacing on the Vehicle Data Scout.
            or v(raw, "climatisation", "activeVentilationStatus", "value", "climatisationState")
        )
        if isinstance(vent_state, str) and vent_state:
            d.active_ventilation_state = vent_state
        vent_remaining = (
            v(raw, "climatisation", "climatisationStatus", "value", "ventilationRemainingTimeInMinutes")
            or v(raw, "climatisation", "climatisationStatus", "value", "ventilationRemainingTime_min")
            or v(raw, "climatisation", "ventilationStatus", "value", "remainingTime_min")
            or v(raw, "climatisation", "activeVentilationStatus", "value", "remainingClimatisationTime_min")
        )
        vent_remaining_int = safe_int(vent_remaining)
        if vent_remaining_int is not None:
            d.active_ventilation_remaining_time_min = vent_remaining_int

        # v2.21.0 — MEB/PPE 12V-battery-support state, interim-silenced since
        # v2.12.0. Real ``enabled``/``disabled`` payloads from ~27 reporters
        # (#832 et al.) let us map it now instead of suppressing it.
        batt_support = v(
            raw, "batterySupport", "batterySupportStatus", "value", "batterySupport"
        ) or v(raw, "charging", "batterySupport", "batterySupportStatus", "value", "batterySupport")
        if isinstance(batt_support, str) and batt_support:
            d.battery_support_state = batt_support

        # v2.10.0 Group A - rear sunroof + Cabrio roof cover. Both are
        # window-array entries on the access.accessStatus.value.windows
        # block. ``sunRoofRear`` covers panoramic rear glass roofs;
        # ``roofCover`` covers convertible tops. Two paths checked:
        # (1) the existing ``windows_individual`` dict populated by the
        # access block walker above, (2) direct lookup against the
        # raw windows list as a fallback for firmware shapes the
        # walker did not capture.
        windows_dict = d.windows_individual or {}
        for key, target in (
            ("sunRoofRear", "sunroof_rear_closed"),
            ("sun_roof_rear", "sunroof_rear_closed"),
            ("roofCover", "roof_cover_closed"),
            ("roof_cover", "roof_cover_closed"),
        ):
            if key in windows_dict:
                # windows_individual maps id -> "open" boolean (True = open).
                # Closed = NOT open.
                setattr(d, target, not windows_dict[key])
        # Direct fallback: read the raw windows list, look for the
        # named entries, normalise status string against "closed".
        raw_windows = v(raw, "access", "accessStatus", "value", "windows") or []
        if isinstance(raw_windows, list):
            for w in raw_windows:
                if not isinstance(w, dict):
                    continue
                name = w.get("name") or w.get("location") or ""
                if not isinstance(name, str):
                    continue
                name_l = name.lower()
                status_raw = w.get("status")
                if isinstance(status_raw, list) and status_raw:
                    status_raw = status_raw[0]
                if isinstance(status_raw, dict):
                    status_raw = status_raw.get("value") or status_raw.get("status")
                if not isinstance(status_raw, str):
                    continue
                # v2.18.1 (#810, @lucson) — only a real open/closed status is
                # meaningful. Option-dependent roof parts on a car without one
                # report a non-open/closed sentinel ("unsupported"/"invalid");
                # treating that as "not closed" wrote False and rendered the
                # entity as 'open'. Skip so the descriptor stays None and the
                # phantom-entity guard (_DATA_PRESENT_REQUIRED) suppresses it.
                status_l = status_raw.lower()
                if status_l not in ("open", "closed"):
                    continue
                is_closed = status_l == "closed"
                if "sunroofrear" in name_l.replace("_", "") or name_l == "sun_roof_rear":
                    if d.sunroof_rear_closed is None:
                        d.sunroof_rear_closed = is_closed
                elif "roofcover" in name_l.replace("_", "") or name_l == "roof_cover":
                    if d.roof_cover_closed is None:
                        d.roof_cover_closed = is_closed

        # v2.10.0 Group A - 12V health bucket from connectionStatus or
        # the vehicleHealthInspection block. Companion to the v2.4.1
        # T1 ``connection_battery_power_level`` field that reads the
        # same logical signal from a different parent block on
        # other firmware shapes. field-name variants tried defensively.
        bpl = (
            v(raw, "connectionStatus", "batteryPowerLevel")
            or v(raw, "vehicleHealthInspection", "value", "battery12VLevel")
            or v(raw, "vehicleHealthInspection", "maintenanceStatus", "value", "battery12VLevel")
        )
        if isinstance(bpl, str) and bpl:
            d.connection_state_battery_power_level = bpl

        # v1.12.0 (#23) — 12V starter battery voltage. The CARIAD BFF
        # ``lvBattery`` job publishes voltage in volts (decimal, e.g.
        # 12.6 = healthy). Threshold for warning is 11.5 V (matches
        # volkswagencarnet PR #940 + ELM327 readings widely cited as
        # the "go to garage soon" line). Below 10.5 V the modem can't
        # keep itself awake and the integration will silently fail to
        # poll — that's the symptom users keep blaming on us.
        voltage_raw = v(raw, "lvBattery", "lvBatteryStatus", "value", "batteryVoltage_V")
        d.voltage_12v = safe_float(voltage_raw)
        if d.voltage_12v is not None:
            d.warning_12v_low = d.voltage_12v < 11.5

        # ── v2.0.0 (Big-Bang) — Vehicle alarm (issue #33) ─────────────────────
        # Cariad-BFF surfaces alarm telemetry under access.accessStatus.value.
        # Defensive: only populate when the field is explicitly present so
        # _DATA_PRESENT_REQUIRED in binary_sensor.py / sensor.py keeps
        # phantom entities away from cars that never publish these fields.
        alarm_raw = v(raw, "access", "accessStatus", "value", "vehicleAlarm")
        if isinstance(alarm_raw, str):
            d.alarm_active = alarm_raw.upper() == "ALARM"
        siren_raw = v(raw, "access", "accessStatus", "value", "siren")
        if isinstance(siren_raw, str):
            d.siren_active = siren_raw.upper() == "ACTIVE"
        last_alarm = (
            v(raw, "access", "accessStatus", "value", "lastAlarmAt")
            or v(raw, "access", "accessStatus", "value", "lastAlarmTimestamp")
        )
        if last_alarm:
            d.last_alarm_at = last_alarm

        # v2.10.0 (#389 scout 2026-06-02) — pending-action request list.
        # CARIAD BFF ships ``access.accessStatus.requests`` (and
        # sometimes ``access.accessStatus.value.requests``) when a
        # lock/unlock/climate command was dispatched and the vehicle
        # has not yet confirmed completion. Expose the most-recent
        # entry as 3 sensors so HA automations can wait for action
        # acknowledgement instead of guessing with a fixed sleep.
        requests_list = (
            v(raw, "access", "accessStatus", "requests")
            or v(raw, "access", "accessStatus", "value", "requests")
        )
        if isinstance(requests_list, list) and requests_list:
            # Field names observed: ``requestId``/``id``, ``operation``/
            # ``operationCode``/``type``, ``status``/``state``. Defensive
            # multi-key lookup mirrors the rest of vw_eu.py.
            latest = requests_list[-1] if isinstance(requests_list[-1], dict) else {}
            rid = (
                latest.get("requestId")
                or latest.get("id")
                or latest.get("requestID")
            )
            rop = (
                latest.get("operation")
                or latest.get("operationCode")
                or latest.get("type")
            )
            rst = (
                latest.get("status")
                or latest.get("state")
            )
            if isinstance(rid, str):
                d.pending_action_id = rid
            if isinstance(rop, str):
                d.pending_action_type = rop
            if isinstance(rst, str):
                d.pending_action_status = rst

        # ── Access / doors / windows ──────────────────────────────────────────
        # v2.0.1 (#131 user-reported follow-up) — defensive parsing.
        # Previously: ``d.doors_locked = X == "LOCKED"`` always assigned
        # True or False, even when X was None (missing field, .error
        # envelope, backend hiccup). Combined with the old
        # ``doors_locked: bool = False`` dataclass default that made HA
        # falsely show "Unlocked" for actually-locked cars during any
        # parser-miss scenario. New shape: only assign when the source
        # field is an actual string; otherwise leave the dataclass
        # default ``None`` so the entity stays "unknown" instead of
        # showing wrong state. Same fix applied to ``doors_open`` and
        # ``windows_open`` below.
        lock_raw = v(raw, "access", "accessStatus", "value", "doorLockStatus")
        if isinstance(lock_raw, str):
            d.doors_locked = lock_raw.upper() == "LOCKED"

        # We Connect app 4.8.1 (AccessStatus.safelockActive, a required
        # Boolean next to doorLockStatus). Only a real JSON boolean counts;
        # anything else stays None so the entity does not appear.
        safelock_raw = v(raw, "access", "accessStatus", "value", "safelockActive")
        if isinstance(safelock_raw, bool):
            d.safelock_active = safelock_raw

        # v2.7.0b10 — Audi parity fix. The old code only built the
        # per-door / per-window breakdown when overallStatus was
        # "UNSAFE". On a locked car (overallStatus == "SAFE", which is
        # the common case) the parser bailed out without populating
        # ``doors_individual`` / ``windows_individual`` / trunk lock,
        # so all the per-position entities (left front door, sun roof,
        # trunk lock, etc) stayed at None and rendered as "Unbekannt"
        # in HA. Audi-connect-ha iterates the arrays unconditionally;
        # that's the right shape. Always walk the doors + windows
        # arrays when they are present; rely on each entry's own
        # status field for the open/closed answer.
        from .._util import safe_get  # noqa: PLC0415
        doors: list[dict[str, Any]] = (
            v(raw, "access", "accessStatus", "value", "doors") or []
        )
        windows: list[dict[str, Any]] = (
            v(raw, "access", "accessStatus", "value", "windows") or []
        )
        overall = v(raw, "access", "accessStatus", "value", "overallStatus")
        # #1279 (@peterbauer1709, Audi S6 e-tron / PPE) — an accessStatus array
        # entry can carry ``status`` as a list of STRINGS (``["open"]``) OR of
        # OBJECTS (``[{"value": "open"}]``). We only read the object form via
        # ``status[0].value``, so a PPE car reporting the string form parsed to
        # empty windows *and* doors (windows_open False, windows_individual {})
        # even though the raw clearly said "open". Read either shape.
        # #1281 (@peterbauer1709, Audi S6 e-tron / PPE) — a *door* entry ships
        # BOTH its lock token and its open token in the SAME ``status`` list
        # (``["unlocked", "open"]``), so the earlier ``status[0]``-only read
        # returned the lock word ("unlocked") and every side door + the trunk
        # read as closed even when physically open. A bonnet/window carries a
        # single token (``["open"]``), which is why those already worked.
        # Collect the whole token set (string OR ``[{"value": ...}]`` object
        # form, #1279) and look for the specific token we want.
        def _acc_tokens(entry: dict[str, Any]) -> set[str]:
            out: set[str] = set()
            for s in (entry.get("status") or []):
                if isinstance(s, dict):
                    s = s.get("value") or s.get("status")
                if isinstance(s, str):
                    out.add(s.lower())
            return out

        if doors:
            door_tokens = {
                str(name): _acc_tokens(door)
                for door in doors
                if (name := door.get("name")) is not None
            }
            # ``doors_individual`` keeps EVERY member on purpose: _DOOR_TKEYS in
            # binary_sensor.py has translated keys for ``trunk`` and ``bonnet``,
            # and VagDoorSensor is documented as "eine einzelne Tür/Kofferraum/
            # Motorhaube". Those per-closure entities are intended, so dropping
            # them here would delete two supported entities to fix an aggregate.
            d.doors_individual = {
                name: "open" in tk for name, tk in door_tokens.items()
            }
            # The AGGREGATE is the defect: the bonnet and the boot are not doors
            # (see _EU_NON_DOOR_MEMBERS), so including them inverted the verdict
            # against the real doors and, on a delivery carrying no door at all,
            # fabricated one from a single non-door member.
            _door_only = {
                name: tk for name, tk in door_tokens.items()
                if _eu_member(name) not in _EU_NON_DOOR_MEMBERS
            }
            # Guarded, so a non-door-only delivery leaves the verdict UNKNOWN
            # instead of stating something no door reported.
            if _door_only:
                d.doors_open = any("open" in tk for tk in _door_only.values())
            # The bonnet's first outlet in this file. Before this its only
            # effect was to corrupt the door aggregate above.
            if d.hood_open is None:
                for _bn, _btk in door_tokens.items():
                    if _eu_member(_bn) in ("bonnet", "hood") and (
                        "open" in _btk or "closed" in _btk
                    ):
                        d.hood_open = "open" in _btk
                        break
            # The trunk rides in the doors array under name "trunk". Surface its
            # dedicated open + lock state — both were previously left null on the
            # two-token ``["unlocked", "closed"]`` shape (open never set at all,
            # lock only read from a top-level ``locked`` key that PPE omits).
            trunk_tk = door_tokens.get("trunk")
            if trunk_tk is not None:
                if "open" in trunk_tk or "closed" in trunk_tk:
                    d.trunk_open = "open" in trunk_tk
                if "locked" in trunk_tk:
                    d.trunk_locked = True
                elif "unlocked" in trunk_tk:
                    d.trunk_locked = False
            # Legacy shapes: other backends carry the trunk lock as a top-level
            # ``locked`` boolean or a ``lockState[0].value`` string instead.
            if d.trunk_locked is None:
                trunk = next(
                    (door for door in doors if door.get("name") == "trunk"),
                    None,
                )
                if trunk is not None:
                    trunk_locked_raw = (
                        trunk.get("locked")
                        if "locked" in trunk
                        else safe_get(trunk, "lockState[0].value")
                    )
                    if isinstance(trunk_locked_raw, bool):
                        d.trunk_locked = trunk_locked_raw
                    elif isinstance(trunk_locked_raw, str):
                        d.trunk_locked = trunk_locked_raw.lower() == "locked"
        elif overall == "SAFE":
            # Backend reported SAFE but didn't enumerate the doors
            # array. Honour the aggregate signal so the entity shows
            # False (closed) instead of Unknown.
            d.doors_open = False

        if windows:
            # Windows only. The note below already knew the roof rides in this
            # array ("an option-dependent roof on a car without one"); what it
            # did not do was keep it out of the aggregate, so an open roof
            # reported four closed windows as open.
            _win_only = [
                w for w in windows
                if _eu_member(w.get("name")) not in _EU_ROOF_MEMBERS
            ]
            if _win_only:
                d.windows_open = any("open" in _acc_tokens(w) for w in _win_only)
            # The roof's first outlet in this file.
            if d.sunroof_open is None:
                for _rw in windows:
                    if _eu_member(_rw.get("name")) in _EU_ROOF_MEMBERS:
                        _rtk = _acc_tokens(_rw)
                        if "open" in _rtk or "closed" in _rtk:
                            d.sunroof_open = "open" in _rtk
                            break
            # v2.18.1 (#810, @lucson) — windows_individual follows the documented
            # ``True == closed`` convention: the same one VagWindowSensor (which
            # inverts for the HA WINDOW device_class) and the EU-Data-Act portal
            # parser already use. Only entries with a real open/closed status are
            # stored; a non-open/closed sentinel (an option-dependent roof on a
            # car without one) is skipped so it can't surface as a phantom window.
            windows_individual: dict[str, bool] = {}
            windows_position: dict[str, int] = {}
            # ``_win_only``, not ``windows``: a roof member here became a WINDOW
            # entity named after the raw backend key, because there is no
            # translation for ``roofCover`` or ``sunRoofRear``.
            for w in _win_only:
                name = w.get("name")
                if name is None:
                    continue
                tk = _acc_tokens(w)
                if "open" in tk:
                    windows_individual[str(name)] = False  # True == closed
                elif "closed" in tk:
                    windows_individual[str(name)] = True
                else:
                    continue
                # #1279 — PPE cars ship an opening percentage (``windowOpen_pct``)
                # per window, so surface it instead of leaving windows_position {}.
                pct = w.get("windowOpen_pct")
                if isinstance(pct, (int, float)) and not isinstance(pct, bool):
                    windows_position[str(name)] = int(pct)
            d.windows_individual = windows_individual
            if windows_position:
                d.windows_position = windows_position
        elif overall == "SAFE":
            d.windows_open = False

        # ── Climatisation ─────────────────────────────────────────────────────
        # #923-sweep — drop the no-reading sentinel ('invalid'/unavailable) so it
        # never reaches the sensor; the active-derivation below (None → False)
        # stays correct and the #442 case-normalisation is now belt-and-suspenders.
        d.climatisation_state = drop_charge_sentinel(
            v(raw, "climatisation", "climatisationStatus", "value", "climatisationState"))
        # v2.15.0a9 — #442 (nekas123, Audi e-tron): the car can report
        # ``climatisationState = "invalid"`` (a degraded/no-data sentinel — seen
        # when climatisation can't start, e.g. at a low battery level). The old
        # check only treated OFF / CLIMATISATION_STATUS_UNAVAILABLE as inactive,
        # so "invalid" (and any case variant) fell through to active=True — a
        # false positive. Normalise case and treat the no-data sentinels as off.
        _clima = d.climatisation_state
        d.climatisation_active = (
            _clima is not None
            and str(_clima).strip().upper()
            not in ("OFF", "INVALID", "CLIMATISATION_STATUS_UNAVAILABLE", "UNSUPPORTED")
        )
        d.target_temperature = v(raw, "climatisation", "climatisationSettings", "value", "targetTemperature_C")

        # v2.2.3 — scout #272 (VW EU arvcer 2026-05-23): third member
        # of the ``*.requests`` queue-counter family (alongside
        # ``chargingStatus.requests`` and ``chargingSettings.requests``
        # parsed elsewhere in this file). Counts queued
        # ``start_climatisation`` / ``stop_climatisation`` commands at
        # the gateway. Same diagnostic semantic, same defensive
        # list-check, same phantom-honest None when leaf is absent.
        clim_pending = v(raw, "climatisation", "climatisationStatus", "requests")
        if isinstance(clim_pending, list):
            d.climatisation_status_pending = len(clim_pending)

        # v2.4.1 — scout #283 (VW EU Brinki99 2026-05-24): fourth and
        # final member of the ``*.requests`` queue-counter family on
        # the climatisationSettings side. Counts queued
        # ``set_climatisation_temperature`` / ``set_window_heating`` /
        # related settings-update commands at the gateway. Mirrors the
        # ``chargingSettings.requests`` parser from v1.27.2 #181 but
        # on the climate side. Audi inherits via brand-vererbung.
        clim_settings_pending = v(raw, "climatisation", "climatisationSettings", "requests")
        if isinstance(clim_settings_pending, list):
            d.climatisation_settings_pending = len(clim_settings_pending)

        # v2.4.1 — Scout Policy Compliance Audit T1: parse the
        # silenced-but-not-parsed leaves discovered in the v2.4.1 sweep
        # (see docs/SCOUT_POLICY.md). Each was already in EXPECTED_KEYS;
        # we're adding parsers + entities per the new "always parse"
        # policy. All disabled-by-default in sensor.py.
        #
        # HV battery cell temperature.
        bat_temp = v(raw, "charging", "batteryStatus", "value", "temp_C")
        if isinstance(bat_temp, (int, float)):
            d.battery_temp_c = float(bat_temp)
        # Climatisation: per-zone front + battery-only mode.
        cwep = v(raw, "climatisation", "climatisationSettings", "value", "climatisationWithoutExternalPower")
        if isinstance(cwep, bool):
            d.climate_without_external_power = cwep
        zfl = v(raw, "climatisation", "climatisationSettings", "value", "zoneFrontLeftEnabled")
        if isinstance(zfl, bool):
            d.climate_zone_front_left = zfl
        zfr = v(raw, "climatisation", "climatisationSettings", "value", "zoneFrontRightEnabled")
        if isinstance(zfr, bool):
            d.climate_zone_front_right = zfr
        # v2.15.9 (#597 audi Scout) — rear-zone enable siblings. Same
        # selectivestatus climatisationSettings.value.* namespace as the
        # front zones. Rear-zone-capable cars only → field stays None on
        # others (phantom-protected in binary_sensor.py).
        zrl = v(raw, "climatisation", "climatisationSettings", "value", "zoneRearLeftEnabled")
        if isinstance(zrl, bool):
            d.climate_zone_rear_left = zrl
        zrr = v(raw, "climatisation", "climatisationSettings", "value", "zoneRearRightEnabled")
        if isinstance(zrr, bool):
            d.climate_zone_rear_right = zrr
        # v2.16.2 (#671 audi Q6 Scout) — climatisation MODE readback
        # ("comfort" in the wild). Same climatisationSettings.value.*
        # namespace. Read-only diagnostic; data-present gated so cars that
        # omit it never get a phantom "unknown" entity.
        cmode = v(raw, "climatisation", "climatisationSettings", "value", "climatisationMode")
        if isinstance(cmode, str) and cmode:
            d.climate_mode = cmode
        # Climatisation: ETA in minutes from current to target temperature.
        crt = v(raw, "climatisation", "climatisationStatus", "value", "remainingClimatisationTime_min")
        if isinstance(crt, (int, float)):
            d.climate_remaining_time_min = int(crt)
        # Readiness: deeper connection-state diagnostics. These augment
        # the existing aggregate ``connection_state`` field with the
        # per-sub-key values for power-user automations.
        cbpl = v(raw, "readiness", "readinessStatus", "value", "connectionState", "batteryPowerLevel")
        if isinstance(cbpl, str):
            d.connection_battery_power_level = cbpl
        cact = v(raw, "readiness", "readinessStatus", "value", "connectionState", "isActive")
        if isinstance(cact, bool):
            d.connection_active = cact
        dpbw = v(raw, "readiness", "readinessStatus", "value", "connectionWarning", "dailyPowerBudgetWarning")
        if isinstance(dpbw, bool):
            d.daily_power_budget_warning = dpbw
        iblw = v(raw, "readiness", "readinessStatus", "value", "connectionWarning", "insufficientBatteryLevelWarning")
        if isinstance(iblw, bool):
            d.insufficient_battery_level_warning = iblw

        # v1.26.0 Welle-6 (#173) — climate-at-unlock + window-heating-enabled
        # SETTINGS (distinct from front/back STATES). Scout #144 VW ID.4 Pro.
        clim_at_unlock = v(raw, "climatisation", "climatisationSettings", "value", "climatizationAtUnlock")
        if isinstance(clim_at_unlock, bool):
            d.climate_at_unlock = clim_at_unlock
        wh_enabled = v(raw, "climatisation", "climatisationSettings", "value", "windowHeatingEnabled")
        if isinstance(wh_enabled, bool):
            d.window_heating_enabled = wh_enabled

        # v2.0.0 (Big-Bang) — heaterSource (issue #163, best-effort).
        # ID.x heat-pump cars publish ``heaterSource`` ("electric"/"fuel"
        # in the wild). Read-only sensor exposure since #163 has no
        # confirmed tester for write semantics yet. Field stays None for
        # vehicles that don't ship it → _DATA_PRESENT_REQUIRED skips the
        # sensor for them.
        heater_src = v(raw, "climatisation", "climatisationSettings", "value", "heaterSource")
        if isinstance(heater_src, str) and heater_src:
            d.heater_source = heater_src

        # v1.26.0 (#173) — capabilities_count diagnostic. From scout #144
        # (54 items observed). Useful for power-users debugging "why is
        # entity X missing for me?". Read from selectivestatus envelope.
        caps = v(raw, "userCapabilities", "capabilitiesStatus", "value")
        if isinstance(caps, list):
            d.capabilities_count = len(caps)

            # v2.2.0 Phase 2 PR #10/20 — VW EU/Audi parity to SEAT/CUPRA
            # PR #8+#9. The CARIAD-BFF capabilities array carries an
            # ``expirationDate`` per capability for subscription-gated
            # services (e.g. ``honkAndFlash``, ``parkingPosition``,
            # ``access``). We mirror the SEAT/CUPRA earliest-wins
            # aggregation: scan all capabilities, pick the EARLIEST
            # expiry, surface as both ``subscription_expiry_at``
            # (timestamp sensor) and ``subscription_active`` (tri-state
            # binary_sensor). Tri-state semantics preserved — perpetual
            # capabilities (no expiry leaf) stay None instead of False.
            #
            # Defensive: non-dict cap entries, non-string expiry, and
            # malformed ISO 8601 are silently skipped. If the whole
            # capabilities array has no expiry leaves anywhere → field
            # stays None → phantom-protected sensors never created.
            cap_earliest: str | None = None
            connected_services: list[dict[str, Any]] = []
            for cap in caps:
                if not isinstance(cap, dict):
                    continue
                # v4.7.11 (mirrors audi_connect_ha #854, merged 2026-09-14):
                # collect a compact per-capability {id, expires_at, status} row so
                # a user can see WHICH connected service is expiring or errored,
                # not just the earliest-wins aggregate below. Collected for EVERY
                # cap (entitled or not — an errored/lapsed cap is exactly what a
                # user wants to spot here), so it sits BEFORE the entitlement/
                # expiry skips that guard the aggregate. Capped to keep the
                # attribute payload sane.
                if len(connected_services) < _CONNECTED_SERVICES_CAP:
                    cap_id = cap.get("id")
                    if isinstance(cap_id, str) and cap_id:
                        _svc_exp = (
                            cap.get("expirationDate")
                            or cap.get("validUntil")
                            or cap.get("expiresAt")
                        )
                        connected_services.append({
                            "id": cap_id,
                            "expires_at": (
                                _svc_exp if isinstance(_svc_exp, str) and _svc_exp
                                else None
                            ),
                            "status": cap.get("status"),
                        })
                # v2.20.0 (#S6 license bug) — only ENTITLED capabilities count
                # toward the subscription expiry. CARIAD ships already-lapsed
                # ancillary caps (non-empty status: LicenseExpired / MissingLicense
                # / deactivated) that still carry a PAST expirationDate; without
                # this filter the earliest-wins scan latched onto one of those and
                # reported subscription_active=False + negative days-remaining even
                # for a car with an active primary subscription (Prash's Audi S6).
                # Same "empty status == entitled" rule the coordinator uses.
                cap_status = cap.get("status")
                if isinstance(cap_status, (list, tuple)) and any(
                    s not in (None, "") for s in cap_status
                ):
                    continue
                cap_exp = (
                    cap.get("expirationDate")
                    or cap.get("validUntil")
                    or cap.get("expiresAt")
                )
                if not isinstance(cap_exp, str) or not cap_exp:
                    continue
                if cap_earliest is None or cap_exp < cap_earliest:
                    cap_earliest = cap_exp
            if cap_earliest is not None:
                d.subscription_expiry_at = cap_earliest
                try:
                    # Same Z-suffix normalisation as seat_cupra.py to
                    # support ``fromisoformat`` on older HA / Python.
                    # NB: variable name ``cap_expiry_dt`` (not ``parsed``)
                    # because ``parsed`` is reused elsewhere in this
                    # function as ``int | None`` from ``safe_int`` — mypy
                    # would infer the wider union otherwise.
                    cap_expiry_dt = datetime.fromisoformat(
                        cap_earliest.replace("Z", "+00:00")
                    )
                    if cap_expiry_dt.tzinfo is None:
                        cap_expiry_dt = cap_expiry_dt.replace(
                            tzinfo=timezone.utc
                        )
                    now_utc = datetime.now(tz=timezone.utc)
                    d.subscription_active = cap_expiry_dt > now_utc
                    # v2.2.0 Phase 2 PR #11/20 — derived integer days
                    # remaining. Negative when expired (e.g. -3 means
                    # "expired 3 days ago"). Floor-divide via
                    # ``timedelta.days`` so partial days don't inflate.
                    d.subscription_days_remaining = (
                        cap_expiry_dt - now_utc
                    ).days
                except (ValueError, TypeError):
                    # Leave subscription_active at None — don't false-
                    # alarm perpetual users on a parse blip.
                    pass

            # v4.7.11 — surface the per-capability breakdown collected above
            # (only when at least one cap carried an id).
            if connected_services:
                d.connected_services = connected_services
            # Say how many listable caps the cap above left out.
            _listable = _listable_cap_count(caps)
            if _listable > len(connected_services):
                d.connected_services_omitted = _listable - len(connected_services)

        # v2.7.0b11 — windowHeatingStatus ships under different shapes
        # depending on brand / firmware. Try canonical nested name,
        # plus statusList variant, plus direct-array variant. First
        # non-empty list wins.
        wh_status = (
            v(raw, "climatisation", "windowHeatingStatus", "value", "windowHeatingStatus")
            or v(raw, "climatisation", "windowHeatingStatus", "value", "statusList")
            or v(raw, "climatisation", "windowHeatingStatus", "value", "windowHeatingStatusList")
            or v(raw, "climatisation", "windowHeatingStatus", "value")
            or []
        )
        if isinstance(wh_status, list):
            for wh in wh_status:
                if not isinstance(wh, dict):
                    continue
                location = (
                    wh.get("windowLocation")
                    or wh.get("location")
                    or wh.get("window")
                    or ""
                )
                state_raw = (
                    wh.get("windowHeatingState")
                    or wh.get("state")
                    or wh.get("status")
                )
                if not isinstance(state_raw, str) or not isinstance(location, str):
                    continue
                state = state_raw.upper() == "ON"
                loc_low = location.lower()
                if "front" in loc_low:
                    d.window_heating_front = state
                elif "rear" in loc_low or "back" in loc_low:
                    d.window_heating_back = state

        # Auxiliary heating (Standheizung, v2.8.0).
        # Cariad-BFF emits the ``auxiliaryHeating`` job since v2.7.0b10 (it
        # was the SELECTIVE_STATUS_JOBS promote that closed scout #366/#367).
        # Until now we only requested the job but never parsed the leaves.
        # Shape per Cariad vocabulary mirrors the climatisation block:
        #   auxiliaryHeating.auxiliaryHeatingStatus.value.{
        #       operationMode | climatisationState,
        #       remainingTime_min,
        #   }
        # Different firmwares ship one key or the other (some both); take
        # whichever is a non-empty string so older Audi MIB3 and newer
        # PPE/PPC both light up.
        # v2.11.0 (audi_connect_ha source-verified): older Audi A4 B9 /
        # MIB3 cars ship aux heating under `climatisation.auxiliary
        # HeatingStatus.value.climatisationState` (parent = climatisation,
        # NOT auxiliaryHeating). audi_connect_ha references this legacy
        # path; we missed it pre-v2.11.0.
        # 4.0.x — PHEVs answer the "hybridCarAuxiliaryHeating" job (now requested)
        # under the parallel "hybridCarAuxiliaryHeatingStatus" block; the value
        # shape mirrors the BEV one. Tried last so a car reporting both prefers
        # the canonical path; a firmware that names it differently simply falls
        # through and the field stays Scout-visible for a reporter to pin down.
        aux_state = (
            v(raw, "auxiliaryHeating", "auxiliaryHeatingStatus", "value", "operationMode")
            or v(raw, "auxiliaryHeating", "auxiliaryHeatingStatus", "value", "climatisationState")
            or v(raw, "climatisation", "auxiliaryHeatingStatus", "value", "climatisationState")
            or v(raw, "climatisation", "auxiliaryHeatingStatus", "value", "operationMode")
            or v(raw, "hybridCarAuxiliaryHeating", "hybridCarAuxiliaryHeatingStatus",
                 "value", "operationMode")
            or v(raw, "hybridCarAuxiliaryHeating", "hybridCarAuxiliaryHeatingStatus",
                 "value", "climatisationState")
        )
        if isinstance(aux_state, str) and aux_state:
            d.auxiliary_heating_status = aux_state
            d.aux_heating_active = aux_state.lower() in {
                "heating", "on", "heatingon", "active",
            }
        aux_rem = (
            v(raw, "auxiliaryHeating", "auxiliaryHeatingStatus", "value",
              "remainingTime_min")
            or v(raw, "climatisation", "auxiliaryHeatingStatus", "value",
                 "remainingTime_min")
            or v(raw, "hybridCarAuxiliaryHeating", "hybridCarAuxiliaryHeatingStatus",
                 "value", "remainingTime_min")
        )
        if isinstance(aux_rem, (int, float)):
            d.auxiliary_heating_remaining_min = int(aux_rem)

        # ── Readiness / online ─────────────────────────────────────────────────
        # Tri-state on purpose. ``v()`` returns None when the path is absent,
        # and ``None is True`` collapsed that to a definite False — so a
        # readiness reading that never arrived was reported as the car being
        # offline, which is exactly what models.py forbids in writing: "Parser
        # miss must NOT default to 'vehicle parked + offline'." vw_na, skoda
        # and seat_cupra all check the type first; this connector did not, and
        # it serves Audi as well as Volkswagen EU. On a feed that has stopped,
        # the field stops arriving too, so the entry confidently reported the
        # car offline while the official app showed it online (#1851, #1921).
        # Downstream is already tri-state aware: coordinator.py reads only an
        # explicit False as OFFLINE and leaves None unknown (#923).
        _ready = v(raw, "readiness", "readinessStatus", "value", "connectionState", "isOnline")
        if isinstance(_ready, bool):
            d.is_online = _ready
        # v2.2.0 Phase 7 PR #2 — telematics modem daily power budget.
        # When False the modem is rationing wake-ups to preserve 12V —
        # long poll intervals are the user-visible symptom. Surfaced
        # as binary_sensor so users can build "if power-budget
        # exhausted → warn" automations. Defensive: only assign when
        # backend returns a real bool (not None / missing).
        power_budget = v(
            raw, "readiness", "readinessStatus", "value",
            "connectionState", "dailyPowerBudgetAvailable",
        )
        if isinstance(power_budget, bool):
            d.daily_power_budget_available = power_budget

        # ── Vehicle health / service ──────────────────────────────────────────
        # ── Warning lights ────────────────────────────────────────────────────
        # v2.7.0b10 — distinguish "field missing" from "field present and
        # empty". Backend ships an empty list [] for a healthy car (no
        # active warnings) and a populated list when warnings fire. The
        # old code used ``or []`` which collapsed both into the same
        # branch but only ASSIGNED warning_* when the list was non-empty.
        # Result: a healthy car's warning sensors stayed at the dataclass
        # default None and rendered as "Unbekannt" in HA forever. Now
        # explicitly set False on empty list (true negative) and only
        # leave None when the field itself is genuinely absent from the
        # response (backend hiccup / capability-gated).
        warnings_raw = v(raw, "vehicleHealthWarnings", "warningLights", "value")
        # Current CARIAD-BFF firmware (Audi Q6 PPE, audi_na) wraps the warnings in a
        # dict {warningLights: [...], campaigns: [...]} instead of a bare list, and
        # the items now key the class under `category`/`type` (e.g. "LIGHTING" /
        # "stoWarning") rather than the old `warningType`. The previous
        # `isinstance(list)` + `warningType` code silently dropped every warning on
        # this firmware — a Q6 with 4 real active faults reported warning_count=0.
        # Unwrap BOTH shapes and read the class from category/type/warningType.
        warn_list: list = []
        campaigns_raw: list = []
        have_warnings_block = False
        if isinstance(warnings_raw, dict):
            have_warnings_block = True
            _wl = warnings_raw.get("warningLights")
            warn_list = _wl if isinstance(_wl, list) else []
            _cp = warnings_raw.get("campaigns")
            campaigns_raw = _cp if isinstance(_cp, list) else []
        elif isinstance(warnings_raw, list):  # older firmware: bare list
            have_warnings_block = True
            warn_list = warnings_raw
        if have_warnings_block:
            # The class token arrives under category, type, or the legacy
            # warningType depending on firmware — collect all three.
            warning_types = {
                str(t).upper()
                for w in warn_list if isinstance(w, dict)
                for t in (w.get("category"), w.get("type"), w.get("warningType"))
                if t
            }
            d.warning_oil     = "OIL" in warning_types or "OIL_LEVEL" in warning_types
            d.warning_engine  = "ENGINE" in warning_types or "CHECK_ENGINE" in warning_types
            # Audi ships tyre-pressure faults under the generic class "stoWarning";
            # only the text says tyre ("Loss of pressure ... check all tyres").
            # No language-independent code is known, so match narrow EN/DE terms in
            # the text as well (other account languages stay unrecognised).
            d.warning_tyre    = any("TYR" in t or "TIRE" in t for t in warning_types) or any(
                _TYRE_TEXT_RE.search(str(w.get("text") or w.get("message") or ""))
                for w in warn_list if isinstance(w, dict)
            )
            d.warning_brakes  = any("BRAKE" in t for t in warning_types)
            d.warning_count   = len(warn_list)
            d.warning_active  = len(warn_list) > 0
            # v2.7.0b11 — generic warning surfacer. The hardcoded set above misses
            # real warnings users care about (myAudi shows "STO-Warning, check towing
            # bracket", lighting faults, etc). Pack everything the backend reports
            # into a comma-joined string so the user sees what the app would show.
            messages = []
            for w in warn_list:
                if not isinstance(w, dict):
                    continue
                wtype = (w.get("category") or w.get("type")
                         or w.get("warningType") or "").strip()
                wtext = (w.get("text") or w.get("message") or "").strip()
                if wtype and wtext:
                    messages.append(f"{wtype}: {wtext}")
                elif wtype:
                    messages.append(wtype)
                elif wtext:
                    messages.append(wtext)
            d.warning_messages = ", ".join(messages) if messages else ""
            # Service / recall campaigns the app shows the owner (dealer actions +
            # software-update campaigns). Item: {eventId, text, type, timeOfOccurrence}.
            camp_texts = [
                (c.get("text") or "").strip()
                for c in campaigns_raw
                if isinstance(c, dict) and (c.get("text") or "").strip()
            ]
            d.service_campaign_count = len(camp_texts)
            d.service_campaigns = " | ".join(camp_texts) if camp_texts else ""

        # v2.7.0b10 — oilLevel job, parity with upstream.
        # CARIAD-BFF ships either a discrete status string (most
        # common) or a numeric percentage, depending on the model.
        # Surface both fields; the entity layer renders whichever
        # the user's car actually provides.
        oil_value = v(raw, "oilLevel", "oilLevelStatus", "value")
        if isinstance(oil_value, dict):
            oil_status = oil_value.get("value")
            if isinstance(oil_status, bool):
                # Some cars send true/false instead of a text (measured on an
                # Audi S6 C8). The app reads it as "oil level in order", so
                # false is the warning. There is no text to pass on, so
                # oil_level_status stays empty.
                d.oil_level_warning = not oil_status
            elif isinstance(oil_status, str):
                d.oil_level_status = oil_status
                # PROBLEM device class convention: True = warning,
                # False = OK. Unknown strings leave the bool None so
                # we don't render a fake OK on a car with a backend
                # path we haven't catalogued yet.
                lowered = oil_status.lower()
                if lowered in ("normal", "ok", "sufficient"):
                    d.oil_level_warning = False
                elif "warning" in lowered or "service" in lowered or "low" in lowered:
                    d.oil_level_warning = True
            oil_pct = oil_value.get("oilLevelPercentage")
            if isinstance(oil_pct, (int, float)):
                d.oil_level_pct = int(oil_pct)

        # v2.15.1 — flat `oilLevelResult` wire-key (BFF dialect). Maps into the
        # same oil_level_status field + derives oil_level_warning with the same
        # logic as the structured oilLevel block above. Guard is None so the
        # structured path (when present) stays authoritative. A true/false
        # oil level decides the warning and leaves the text empty, so the
        # warning is part of the guard: otherwise this fallback would run after
        # it and could overwrite the warning it had just set.
        if d.oil_level_status is None and d.oil_level_warning is None:
            oil_result = _find_flat(raw, "oilLevelResult")
            if isinstance(oil_result, str) and oil_result:
                d.oil_level_status = oil_result
                lowered = oil_result.lower()
                if lowered in ("normal", "ok", "sufficient"):
                    d.oil_level_warning = False
                elif "warning" in lowered or "service" in lowered or "low" in lowered:
                    d.oil_level_warning = True

        # v2.7.0b10 — tyrePressure job, parity with upstream.
        # Backend ships per-corner status + numeric pressure (kPa or bar
        # depending on firmware). Convert kPa->bar when needed (divide by
        # 100) so the sensor unit stays consistent. The warning bool is
        # already extracted from vehicleHealthWarnings above but the
        # tyrePressure job carries it explicitly too, so prefer this.
        # v2.10.0 (Scout audit 2026-06-02) — newer CARIAD-BFF firmware also
        # surfaces tire pressure on the ``measurements.tirePressureStatus.value``
        # branch (US naming) alongside the long-standing ``tyrePressure.*``
        # branch (EU naming). Read both, the second branch wins so the more
        # specific dedicated tyrePressure job stays authoritative.
        measurements_tyre = v(
            raw, "measurements", "tirePressureStatus", "value"
        )
        tyre_value = v(raw, "tyrePressure", "tyrePressureStatus", "value")
        if isinstance(measurements_tyre, dict) and not isinstance(tyre_value, dict):
            tyre_value = measurements_tyre
        if isinstance(tyre_value, dict):
            # Backend keys observed: currentTirePressure_FrontLeft_bar,
            # currentTirePressure_FrontLeft_kPa, currentValue_FL, etc.
            # Walk every key and route by suffix-pattern match.
            for key, value in tyre_value.items():
                if not isinstance(value, (int, float)):
                    continue
                klow = key.lower()
                bar_value: float | None = None
                if "_kpa" in klow or klow.endswith("kpa"):
                    bar_value = float(value) / 100.0
                elif "_bar" in klow or klow.endswith("bar"):
                    bar_value = float(value)
                if bar_value is None:
                    continue
                if "frontleft" in klow or "_fl" in klow:
                    d.tire_pressure_front_left_bar = round(bar_value, 2)
                elif "frontright" in klow or "_fr" in klow:
                    d.tire_pressure_front_right_bar = round(bar_value, 2)
                elif "rearleft" in klow or "_rl" in klow:
                    d.tire_pressure_rear_left_bar = round(bar_value, 2)
                elif "rearright" in klow or "_rr" in klow:
                    d.tire_pressure_rear_right_bar = round(bar_value, 2)
            warning_raw = tyre_value.get("overallStatus") or tyre_value.get("warningLight")
            if isinstance(warning_raw, str):
                lowered = warning_raw.lower()
                # b7 (grounded audit P1-6, INTERIM) — this branch used allow-list-GOOD
                # polarity (anything not in {ok,normal,off,false} → warning=True), so a
                # telemetry-ABSENT status (unavailable/unknown/notSupported/…) lit the
                # tyre PROBLEM sensor RED on a fault-free car. Demote the known "no data"
                # tokens out of the True path (leave the bool None, mirroring the oil
                # parser above — "don't render a fake OK") while any other non-OK token
                # still fires as a real fault. The full explicit-BAD polarity flip waits
                # on a byte capture of the tyrePressure overallStatus vocabulary.
                if lowered in ("ok", "normal", "off", "false", "none"):
                    d.tire_pressure_warning = False
                elif lowered in (
                    "unavailable", "unknown", "notsupported", "not_supported",
                    "unsupported", "invalid", "na", "n/a", "notavailable",
                    "not_available",
                ):
                    d.tire_pressure_warning = None
                else:
                    d.tire_pressure_warning = True
            elif isinstance(warning_raw, bool):
                d.tire_pressure_warning = warning_raw

            # v2.15.1 — per-corner tire STATE + ERROR CODE (BFF dialect NEW
            # fields). Walk the same value block: route by corner substring,
            # then by `state` vs `errorcode`/`errcode` in the key. State is a
            # lowercased passthrough string; errorcode is int with the 0/1
            # sentinels (unsupported / invalid) dropped to None.
            for key, value in tyre_value.items():
                klow = key.lower()
                corner: str | None = None
                if "frontleft" in klow or "_fl" in klow or klow.startswith("fl"):
                    corner = "fl"
                elif "frontright" in klow or "_fr" in klow or klow.startswith("fr"):
                    corner = "fr"
                elif "rearleft" in klow or "_rl" in klow or klow.startswith("rl"):
                    corner = "rl"
                elif "rearright" in klow or "_rr" in klow or klow.startswith("rr"):
                    corner = "rr"
                if corner is None:
                    continue
                if "errorcode" in klow or "errcode" in klow or "error_code" in klow:
                    ec = safe_int(value)
                    if ec is not None and ec not in (0, 1):
                        setattr(d, f"tire_pressure_{corner}_errorcode", ec)
                elif "state" in klow and "status" not in klow:
                    if isinstance(value, str) and value:
                        setattr(
                            d, f"tire_pressure_{corner}_state", value.lower()
                        )

        d.service_km = v(raw, "vehicleHealthInspection", "maintenanceStatus", "value", "inspectionDue_km")
        d.service_due_at = v(raw, "vehicleHealthInspection", "maintenanceStatus", "value", "inspectionDue_days")
        d.oil_service_km = v(raw, "vehicleHealthInspection", "maintenanceStatus", "value", "oilServiceDue_km")
        d.oil_service_at = v(raw, "vehicleHealthInspection", "maintenanceStatus", "value", "oilServiceDue_days")
        # v1.11.0 (#91 closure) — explicit raw int day-counts. Same backend
        # source as ``service_due_at``/``oil_service_at`` (which are
        # int-typed but exposed as DATE sensors via in-sensor.py
        # conversion). The new int sensors complement the date sensors
        # for users who want "5 days remaining" instead of "May 5, 2026".
        d.service_due_in_days = safe_int(d.service_due_at)
        d.oil_service_due_in_days = safe_int(d.oil_service_at)

        # v2.8.0 — brake service due-dates + preferred workshop (Quick Win C).
        # Same parent block as the legacy ``inspectionDue_days``/
        # ``oilServiceDue_days`` pair. Field-name probes follow the
        # observed CARIAD-BFF + competitor-integration shapes:
        #   - ``brakeFluidChange_days`` (CARIAD-BFF VW EU MEB)
        #   - ``brakeFluidChangeDue_days`` (Audi MLB Evo variant)
        #   - ``brakePadWearFrontInspection_days`` (CARIAD-BFF)
        #   - ``frontBrakePadWearInspection_days`` (Audi variant)
        # First non-None wins. Values are int "days from now"; the
        # ``days_or_date_to_iso`` helper anchors them to midnight UTC
        # so the TIMESTAMP-class sensor renders relative ("in 142 days").
        from .._util import (  # noqa: PLC0415
            compose_workshop_address,
            days_or_date_to_iso,
            normalize_workshop_string,
            workshop_phone_from_contact,
        )
        ms_value = v(raw, "vehicleHealthInspection", "maintenanceStatus", "value")
        if isinstance(ms_value, dict):
            brake_fluid_raw = first_not_none(
                ms_value.get("brakeFluidChange_days"),
                ms_value.get("brakeFluidChangeDue_days"),
                ms_value.get("brakeFluidChangeDue_at"),
                ms_value.get("brakeFluidChange_at"),
            )
            d.brake_fluid_change_due_at = days_or_date_to_iso(brake_fluid_raw)
            front_pads_raw = first_not_none(
                ms_value.get("brakePadWearFrontInspection_days"),
                ms_value.get("frontBrakePadWearInspection_days"),
                ms_value.get("brakePadFrontInspectionDue_days"),
                ms_value.get("brakePadWearFrontInspection_at"),
            )
            d.brake_pads_front_inspection_due_at = days_or_date_to_iso(front_pads_raw)
            rear_pads_raw = first_not_none(
                ms_value.get("brakePadWearRearInspection_days"),
                ms_value.get("rearBrakePadWearInspection_days"),
                ms_value.get("brakePadRearInspectionDue_days"),
                ms_value.get("brakePadWearRearInspection_at"),
            )
            d.brake_pads_rear_inspection_due_at = days_or_date_to_iso(rear_pads_raw)

            # Preferred workshop — CARIAD-BFF surfaces it alongside the
            # maintenance numbers on the same ``maintenanceStatus.value``
            # block. Defensive: shape varies (sometimes flat keys, often
            # a nested ``preferredServicePartner`` / ``servicePartner``
            # dict — same convention as Skoda's mysmob endpoint).
            workshop = (
                ms_value.get("preferredServicePartner")
                or ms_value.get("servicePartner")
                or ms_value.get("preferredWorkshop")
            )
            if isinstance(workshop, dict) and workshop:
                d.preferred_workshop_name = normalize_workshop_string(
                    workshop.get("name") or workshop.get("displayName"),
                )
                d.preferred_workshop_address = compose_workshop_address(
                    workshop.get("address") or workshop,
                )
                d.preferred_workshop_phone = workshop_phone_from_contact(
                    workshop.get("contact") or workshop,
                )

        # v1.11.0 (#91 closure) — vehicle lights aggregate.
        # Backend shape (from #90 + #91 Scout reports — ``[2 items]``,
        # exact element shape varies):
        #   vehicleLights.lightsStatus.value.lights = [
        #     {"name": "frontLeft", "status": "off"},   # common shape A
        #     {"id": "rearRight", "status": "on"},      # common shape B
        #     ...
        #   ]
        # We extract three things:
        #   1. ``lights_count`` — number of lights reporting "on"
        #      (always set when the array is present)
        #   2. ``lights_on`` — bool aggregate (count > 0)
        #   3. ``lights_individual`` — dict {name -> bool} when shape is
        #      recognised. Per-light entities (binary sensors per light)
        #      only register when this dict is populated, so unknown
        #      firmwares never get phantom entities.
        lights_arr = v(raw, "vehicleLights", "lightsStatus", "value", "lights")
        if isinstance(lights_arr, list):
            on_count = 0
            individual: dict[str, bool] = {}
            for light in lights_arr:
                if not isinstance(light, dict):
                    continue
                # Status: try "status" (most common), then "state".
                # May be a plain string ("on"/"off"), a dict
                # ({"value": "on"}), or a list of dicts (CARIAD-BFF
                # pattern — see doors/windows). All three normalise to
                # a single string we then compare case-insensitively.
                raw_status = light.get("status") or light.get("state")
                if isinstance(raw_status, list) and raw_status:
                    raw_status = raw_status[0]
                if isinstance(raw_status, dict):
                    raw_status = raw_status.get("value") or raw_status.get("status")
                is_on = (
                    isinstance(raw_status, str)
                    and raw_status.lower() == "on"
                )
                if is_on:
                    on_count += 1
                # Try to extract a stable name for the per-light dict.
                # Skip if no recognised name field — keeps unknown
                # shapes from polluting the per-light entity list.
                name = (
                    light.get("name")
                    or light.get("id")
                    or (light.get("location") or {}).get("position")
                )
                if isinstance(name, str) and name:
                    individual[name] = is_on
            d.lights_count = on_count
            d.lights_on = on_count > 0
            if individual:
                d.lights_individual = individual

        # ── Departure timers ──────────────────────────────────────────────────
        timers: list[dict[str, Any]] = v(raw, "departureTimers", "departureTimersStatus", "value", "timers") or []
        for i, timer in enumerate(timers[:3], 1):
            enabled = timer.get("enabled", False)
            time_str = timer.get("departureTime", {}).get("time") if timer.get("departureTime") else None
            setattr(d, f"departure_timer_{i}_enabled", enabled)
            setattr(d, f"departure_timer_{i}_time", time_str)
        # v2.2.0 Phase 7 PR #2 — aggregate count of enabled timers.
        # Saves users the templating effort of summing 3 separate
        # binary states. Defensive: only set when the timers list
        # is actually present (not just empty) — keeps the
        # phantom-protection gate honest.
        if timers:
            d.departure_timer_enabled_count = sum(
                1 for t in timers if t.get("enabled") is True
            )

        # v2.2.2 cross-brand expansion (#248 arvcer scout — climatisation
        # Timers reported as silenced-but-unwired). Mirror of departure
        # timers shape: `climatisationTimers.climatisationTimersStatus.
        # value.timers[*]`. Populates `d.climate_timer_enabled_count`
        # which Skoda already has from Phase 7 PR #4. VW EU/Audi parity.
        # Defensive: shape unverified per scout reporting `{2 keys}`
        # — assumption is mirror of departureTimers (timers + carCaptured
        # Timestamp). If the actual leaves differ on production, the
        # list-check guard keeps the field None (no false-positive
        # zero count) — phantom-gate stays honest.
        clim_timers: list[dict[str, Any]] = v(
            raw, "climatisationTimers", "climatisationTimersStatus",
            "value", "timers",
        ) or []
        # v2.3.0 — scout #264 (Audi moltke69 2026-05-19): newer Cariad-BFF
        # firmware moved the timers under a unified ``departureTimers`` parent
        # block with separate ``charging`` and ``climatisation`` sub-statuses.
        # Read that block on its own, so its list can feed the departure fields
        # (#2367) without the LEGACY climatisation list ever doing so (#2639).
        departure_block_timers: list[dict[str, Any]] = v(
            raw, "departureTimers", "climatisationTimersStatus",
            "value", "timers",
        ) or []
        # The climate COUNT may still come from either climatisation list — the
        # legacy path first, else the departure block's climatisation sub-status
        # (both are climatisation semantics for the count).
        if not clim_timers:
            clim_timers = departure_block_timers
        if clim_timers:
            d.climate_timer_enabled_count = sum(
                1 for t in clim_timers
                if isinstance(t, dict) and t.get("enabled") is True
            )
        # #2367 — on PPE/MEB firmwares (Audi Q6 e-tron) the departure timers can
        # live ONLY under ``departureTimers.climatisationTimersStatus``, so the
        # departureTimersStatus loop above left departure_timer_N null. Fill them
        # from THAT block, keyed by each timer's own id (ids need not be 1..3
        # contiguous — @janborc's Q6 reports 1 and 3).
        #
        # #2639 — but ONLY from the departure block, NEVER from the legacy
        # ``climatisationTimers.*`` list, which carries climatisation timers, not
        # departure timers. On MEB cars without a departureTimersStatus (Audi Q4
        # e-tron, @HWE70) the legacy list is present and was being mislabelled
        # into the departure fields (a 07:00Z climate timer shown as an 08:00
        # departure). A legacy-path list is climate; absent departure data stays
        # None, never a copy. READ-ONLY: no car write; the settable
        # departure-timer entity stays capability-gated as before.
        if not timers and departure_block_timers:
            for timer in departure_block_timers:
                if not isinstance(timer, dict):
                    continue
                tid = timer.get("id")
                if tid not in (1, 2, 3):
                    continue
                setattr(
                    d, f"departure_timer_{tid}_enabled",
                    bool(timer.get("enabled", False)),
                )
                tod = _departure_timer_time_of_day(timer)
                if tod is not None:
                    setattr(d, f"departure_timer_{tid}_time", tod)

        # ── Parking position ──────────────────────────────────────────────────
        # v1.27.1 hotfix: Cariad-BFF ``/vehicle/v1/vehicles/{vin}/parkingposition``
        # returns ``{"data": {"lat": ..., "lon": ..., "carCapturedTimestamp": ...}}``.
        # Pre-v1.27.1 parser read ``parking.get("lat")`` directly (no ``data``
        # unwrap) → always None → device_tracker never spawned because
        # ``device_tracker._has_gps()`` filter rejects None values silently.
        # Verified live response shape via ``scripts/verify_cariad_for_gte.py``
        # against Golf 7 GTE on 2026-05-11.
        if parking:
            parking_data = parking.get("data") if isinstance(parking, dict) else None
            if not isinstance(parking_data, dict):
                # Some legacy/historic responses or alternate firmwares may
                # ship lat/lon at top level — keep that as a fallback.
                parking_data = parking
            # #923 (2026-07, VW T-Roc — fight3) — only write coordinates the
            # response actually carries. A degraded backend answers 200 with an
            # empty data node; assigning ``.get("lat")`` unconditionally wrote
            # None over a perfectly good position, so the car jumped to "unknown
            # location" on every hiccup. Leaving them unset lets the last-known
            # position carry forward (see CARRY_FORWARD_FIELDS).
            lat = parking_data.get("lat")
            lon = parking_data.get("lon")
            if lat is not None and lon is not None:
                d.latitude = lat
                d.longitude = lon
                # v2.24.1 — record the BACKEND's capture time alongside the
                # coordinates. #923 made the position carry forward through an
                # outage, which is correct, but without this the carried value
                # had no age and read as current no matter how old it was.
                _pos_ts = parking_data.get("carCapturedTimestamp")
                if isinstance(_pos_ts, str) and _pos_ts:
                    d.position_captured_at = _pos_ts
            # v1.25.0 PR-A — Cross-brand parity: parking_address from
            # Cariad-BFF if present (Skoda mysmob ships
            # ``formattedAddress`` since v1.20.0). Cariad-BFF
            # ``parkingposition`` returns
            # ``{"address": {"city": "...", "country": "...", ...}}``
            # on most accounts; some firmwares also surface a
            # composed ``formattedAddress``. Saves the HA
            # reverse-geocoding round-trip when supplied.
            addr_block = parking_data.get("address") if isinstance(parking_data, dict) else None
            if isinstance(addr_block, dict):
                fa = addr_block.get("formattedAddress")
                if isinstance(fa, str) and fa:
                    d.parking_address = fa
                else:
                    # Compose from parts: street, city, country
                    parts = [
                        addr_block.get("street"),
                        addr_block.get("city"),
                        addr_block.get("country"),
                    ]
                    composed = ", ".join(p for p in parts if isinstance(p, str) and p)
                    if composed:
                        d.parking_address = composed
                if isinstance(addr_block.get("city"), str):
                    d.parking_city = addr_block["city"]

        # v2.2.1 Phase 8 PR #5 — cross-brand car_type derivation
        # fallback. VW EU already reads `carType` directly from
        # `fuelStatus` or `measurements` (Phase 8 PR #2), so this is
        # a NO-OP when the backend ships the field. Fires only on
        # rotated/missing-field firmware to give those users a
        # derived value. Audi inherits this automatically.
        from .._util import derive_car_type_if_missing  # noqa: PLC0415

        derive_car_type_if_missing(d)

        # ── v2.15.1 — flat BFF wire-key mapping (2.15.0 plan) ───────────────
        # Runs LAST so the structured engine/range blocks above stay
        # authoritative. Each flat key is scanned defensively via _find_flat
        # since its exact container on selectivestatus is live-test gated.

        # petrolRange → combustion_range_km, only if the structured block
        # left it None (guard is None so the engine block wins).
        if d.combustion_range_km is None:
            d.combustion_range_km = safe_int(_find_flat(raw, "petrolRange"))

        # gasRange (CNG) → cng_range_km preferred, else combustion_range_km.
        _gas = safe_int(_find_flat(raw, "gasRange"))
        if _gas is not None:
            if d.cng_range_km is None:
                d.cng_range_km = _gas
            elif d.combustion_range_km is None:
                d.combustion_range_km = _gas

        # currentCngLevel_pct → cng_level_pct (0–100).
        if d.cng_level_pct is None:
            d.cng_level_pct = safe_int(_find_flat(raw, "currentCngLevel_pct"))

        # batteryCapacityNetto → battery_cap_kwh. kWh vs Wh: a value > 500 is
        # treated as Wh and divided by 1000 (live-test heuristic).
        if d.battery_cap_kwh is None:
            _cap = safe_float(_find_flat(raw, "batteryCapacityNetto"))
            if _cap is not None:
                d.battery_cap_kwh = _cap / 1000.0 if _cap > 500 else _cap

        # parkingBrakeStatus → parking_brake_engaged (shared field). enum→bool.
        # The parkingBrake job sends its own block with a true/false value
        # (true = engaged, the shape the Audi app reads). When that block
        # carries a value it decides; the flat leaf is the older form.
        _pbrk_block = v(raw, "parkingBrake", "parkingBrakeStatus", "value", "value")
        _pbrk = (
            _pbrk_block
            if isinstance(_pbrk_block, bool)
            else _find_flat(raw, "parkingBrakeStatus")
        )
        if _pbrk is not None:
            if isinstance(_pbrk, bool):
                d.parking_brake_engaged = _pbrk
            elif isinstance(_pbrk, str):
                d.parking_brake_engaged = _pbrk.lower() in (
                    "engaged", "applied", "set", "on", "true", "active",
                )

        # — BFF NEW fields —
        # lpgRange → lpg_range_km.
        d.lpg_range_km = safe_int(_find_flat(raw, "lpgRange"))

        # engineStatus → engine_status (lowercased; bool→on/off).
        _eng = _find_flat(raw, "engineStatus")
        if isinstance(_eng, bool):
            d.engine_status = "on" if _eng else "off"
        elif isinstance(_eng, str) and _eng:
            d.engine_status = _eng.lower()

        # trip_avg_aux_consumption_kwh — LOW, unit ambiguous → NOT rescaled.
        _aux = safe_float(
            _find_flat(raw, "tripAverageAuxConsumption")
            or _find_flat(raw, "averageAuxiliaryConsumption")
        )
        if _aux is not None:
            d.trip_avg_aux_consumption_kwh = _aux

        # departure_charge_kwh — LOW.
        _dep = safe_float(
            _find_flat(raw, "departureCharge")
            or _find_flat(raw, "departureChargeEnergy_kwh")
        )
        if _dep is not None:
            d.departure_charge_kwh = _dep

        return d
