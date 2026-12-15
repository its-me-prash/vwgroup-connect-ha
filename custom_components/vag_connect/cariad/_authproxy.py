# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure builders + parsers for the volkswagen.de **authproxy** data endpoints.

The myVolkswagen web portal reads vehicle-file data through a server-side
reverse-proxy on its own domain::

    https://www.volkswagen.de/app/authproxy/{realm}/proxy/{backend-path}?resourceHost={host}

Auth is a volkswagen.de **session cookie + X-CSRF-TOKEN** (double-submit); the
real Bearer is attached server-side and never reaches the client. These helpers
cover the static / semi-static **vehicle-file** reads — NOT live remote status,
which the portal does not expose for legacy MBB cars:

* ``relations``  → VIN + ``mbbUserId`` + platform (``modBackend``) discovery
* ``details`` / ``data`` → market model name, engine, colour (text + code)
* ``vehicleimages`` → exterior render URLs

Grounded on real captured responses (Golf GTE, MBB, 2026-06). Everything here is
pure (no I/O) so it unit-tests against fixtures; the session/transport lives in
``auth/_website_authproxy.py``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote

_AUTHPROXY_BASE = "https://www.volkswagen.de/app/authproxy"
_REALM_VWDE = "vw-de"
# The live-status endpoints (warninglights / transactionhistory / charging /
# maintenance) route through the WeConnect vehicle backend, a DIFFERENT
# function-access-group than the vehicle-file reads. Endpoint/param recipe
# cross-checked against rafaelhutter/ha-volkswagen-connect (MIT)
# website_portal.py:390,416; the parser below is our own.
_REALM_WECONNECT = "vwag-weconnect"

# Backend ``resourceHost`` ids the authproxy routes to (observed in captures).
_HOST_VUM = "myvw-vum-prod"
_HOST_VCF = "cwat-group-vehicle-file-service-prod"
_HOST_VILMA = "myvw-vilma-proxy-prod"
# Live-status endpoints pair a ``gdc`` (global-data-centre) id with a DIFFERENT
# VCF host than the static vehicle-file reads use above. Cross-checked against
# rafaelhutter website_portal.py:328,391,417 (MIT); our own builders below.
_HOST_VCF_LIVE = "myvw-vcf-prod"
_GDC_WCAR = "myvw-wcar-prod"  # WeConnect / MEB (ID.x) global-data-centre
_GDC_MBB = "myvw-mbb-prod"  # legacy MBB / Car-Net global-data-centre


def gdc_for_backend(mod_backend: str | None) -> str:
    """Map a vehicle's ``modBackend`` (from relations) to its live-status gdc.

    The myVolkswagen web app sends ``gdc=myvw-mbb-prod`` for legacy MBB/Car-Net
    cars and ``gdc=myvw-wcar-prod`` for WeConnect (MEB/ID.x) cars. Sending the
    WeConnect gdc to an MBB car makes every live-status read return HTTP 412
    Precondition Failed (verified live 2026-07-12 on an MBB Golf GTE — the web
    app itself calls ``…/tripdata/cyclic/last?gdc=myvw-mbb-prod``). Unknown /
    missing backend falls back to the WeConnect gdc (the historical default).
    """
    # #632 parity — the relations sentinel is SUFFIXED on real cars (e.g.
    # "MBB_ODP"), not a bare "MBB". An exact `== "MBB"` mis-routed those Car-Net
    # cars to the WeConnect gdc and 412'd every live-status read (no
    # warning-lights / lock-history / maintenance). Match the MBB prefix instead.
    return (
        _GDC_MBB
        if (mod_backend or "").strip().upper().startswith("MBB")
        else _GDC_WCAR
    )


def build_authproxy_url(
    path: str,
    *,
    realm: str = _REALM_VWDE,
    resource_host: str | None = None,
    gdc: str | None = None,
) -> str:
    """Assemble a ``/app/authproxy/{realm}/proxy/{path}`` URL.

    ``gdc`` + ``resource_host`` become query params (``gdc`` first, matching
    the order the myVolkswagen web app sends). Either may be omitted.
    """
    url = f"{_AUTHPROXY_BASE}/{realm}/proxy/{path.lstrip('/')}"
    params = []
    if gdc:
        params.append(f"gdc={gdc}")
    if resource_host:
        params.append(f"resourceHost={resource_host}")
    if params:
        url += "?" + "&".join(params)
    return url


def build_warninglights_url(vin: str, gdc: str | None = None) -> str:
    """Active dashboard warning-lights list (``warninglights/last``).

    Realm is the WeConnect vehicle backend, NOT ``vw-de``. Carries both
    ``gdc`` + the live VCF host, matching the myVolkswagen web app. ``gdc``
    selects the global-data-centre per car platform (see
    :func:`gdc_for_backend`); None keeps the historical WeConnect default.
    """
    return build_authproxy_url(
        f"vehicles/{vin}/warninglights/last",
        realm=_REALM_WECONNECT,
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )


def build_charging_url(vin: str, gdc: str | None = None) -> str:
    """Live charging + battery status (``charging/status``).

    #1357 — carries ``gdc`` + the live VCF host, exactly like the warning-lights
    read (and the myVolkswagen web app / the other vw.de-reading integration).
    WITHOUT the ``gdc`` the WeConnect proxy returns no live charging body for
    MEB/ID.x cars: verified on an ID.3 (#1357) whose warning-lights read — WITH the
    gdc — populates, while the param-less charging read yielded nothing, so SoC and
    ``cruisingRangeElectric_km`` fell back to the stale EU-Data-Act portal feed and
    the electric-range sensor stayed empty. ``gdc`` selects the global-data-centre
    per platform (:func:`gdc_for_backend`); None keeps the WeConnect default.
    """
    return build_authproxy_url(
        f"vehicles/{vin}/charging/status",
        realm=_REALM_WECONNECT,
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )


def build_maintenance_url(vin: str, gdc: str | None = None) -> str:
    """Service / maintenance status (``maintenance/status``).

    #1357 — ``vw-de`` realm, but the myVolkswagen web app (and the other
    vw.de-reading integration) send ``gdc`` + the live VCF host here too; without
    them the read yields no odometer / service-interval body for MEB/ID.x cars, so
    those fields fell back to the portal feed exactly like the charging read.
    """
    return build_authproxy_url(
        f"vehicles/{vin}/maintenance/status",
        realm=_REALM_VWDE,
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )


def build_fuel_url(vin: str, gdc: str | None = None) -> str:
    """Energy state of both drives (``fuel/status``) — the MBB PHEV SoC source.

    #1313: on MBB plug-in hybrids the portal feed ships no drive-battery state of
    charge and ``charging/status`` is refused with ``4004 missingUserConsent``,
    so those cars have had NO state of charge at all. ``fuel/status`` answers 200
    on the same realm / gdc / resource host as the maintenance read and carries
    both engines — @realynot confirmed it keeps answering across a lapsed and
    renewed subscription, and @fschulte2812 confirmed the identical shape on a
    different model year.
    """
    return build_authproxy_url(
        f"vehicles/{vin}/fuel/status",
        realm=_REALM_VWDE,
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )


def build_tripdata_url(
    vin: str, trip_type: str, gdc: str | None = None, *, last: bool = True
) -> str:
    """Trip-computer memories (``tripdata/{type}``) — the MBB consumption source.

    #1313: @realynot captured all three surfaces in one session on a 2023 Tiguan
    eHybrid, with the CSRF double-submit this channel already sends. They answer
    200 on the same realm / gdc / resource host as the fuel and maintenance
    reads, so they ride the session that already works.

    ``trip_type`` is ``cyclic`` (refuel cycle), ``shortterm`` (the last trip) or
    ``longterm`` (cumulative) — the spelling the URL uses, lowercase and
    unseparated, which is NOT the ``tripType`` spelling inside the body
    (``shortTerm`` / ``longTerm``).

    ``last=True`` asks for the single newest memory, which is all the sensors
    need. Without it the endpoint answers a window of individual trips — 17 on
    his month — which the parser also accepts, but polling a month of history
    every cycle would be wasteful for a reading that is one object.
    """
    tail = f"vehicles/{vin}/tripdata/{trip_type}"
    return build_authproxy_url(
        f"{tail}/last" if last else tail,
        realm=_REALM_VWDE,
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )


def build_parkingposition_url(vin: str, gdc: str | None = None) -> str:
    """Last-parked GPS position (``parkingposition``) — EXPERIMENTAL / UNCONFIRMED.

    Mirrors the warning-lights recipe exactly (WeConnect realm + live VCF host +
    per-platform ``gdc``), on the theory that the reverse-proxy which already
    passes charging + warning-lights may also pass position. This is NOT confirmed:
    the myVolkswagen website has no "where's my car" map, so the proxy allowlist
    very likely excludes the position service — expect 403/404/412. Wired
    best-effort behind a live probe (#923); if a portal-enrolled car returns
    ``{"data": {"lat", "lon"}}`` here, it becomes real live GPS for every VW EU
    authproxy user. The underlying source of truth is the CARIAD BFF
    ``/vehicle/v1/vehicles/{vin}/parkingposition`` (attestation-walled, 403 for VW
    EU post-lockdown), so this proxy path is the only remaining attestation-free
    lever.

    Live re-test 2026-12-11 (ID.3, WCAR): the proxy passes the call and the BFF
    answers **401 / 4003 unauthorizedCall** — with both realms, every resource
    host, ``Accept`` versions 1/2/3, the real ``User-Id`` and ``X-MbbUserId``,
    and with/without ``gdc``. ``usercapabilities`` lists ``parkingPosition`` as
    enabled, so this is not a missing capability and no parameter fixes it: the
    website identity is not authorized for the live-position service. The
    myVolkswagen web app never calls this endpoint either. Do not keep probing
    it speculatively; the self-limiting gate below already handles the repeats.
    """
    return build_authproxy_url(
        f"vehicles/{vin}/parkingposition",
        realm=_REALM_WECONNECT,
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )


def parse_parking_position(
    body: object,
) -> tuple[float, float, str | None] | None:
    """Extract ``(lat, lon, carCapturedTimestamp)`` from a parkingposition body.

    Same shape contract as the CARIAD-BFF read (vw_eu.py): coordinates live under
    ``data`` (``{"data": {"lat", "lon", "carCapturedTimestamp"}}``), with a
    top-level fallback for legacy/alternate firmwares. Returns ``None`` unless the
    body carries BOTH a numeric lat and lon — a degraded 200 with an empty data
    node must not overwrite a good last-known position with None (#923). The
    timestamp is returned as the raw ISO string (or None), matching how the BFF
    path stores ``position_captured_at``.
    """
    if not isinstance(body, dict):
        return None
    node = body.get("data")
    if not isinstance(node, dict):
        node = body  # top-level fallback
    lat = node.get("lat")
    lon = node.get("lon")
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return None
    if isinstance(lat, bool) or isinstance(lon, bool):  # bool is an int subclass
        return None
    ts = node.get("carCapturedTimestamp")
    ts_str = ts if isinstance(ts, str) and ts else None
    return float(lat), float(lon), ts_str


# Candidate vw.de reverse-proxy subpaths for the We Connect 4.3.2
# ``batteryHealthState`` capability, ranked most-likely-first. UNCONFIRMED — the
# app fetches SoH via the BFF selectivestatus job (Play-Integrity-walled, 403 for
# VW EU); whether the attestation-free vw.de proxy exposes it, and under which
# subpath, is exactly what the opt-in SoH probe discovers. (1) the exact app form
# in case the proxy passes selectivestatus through; (2)/(3) dedicated
# per-capability subpaths mirroring the warninglights / parkingposition shape.
_SOH_PROBE_SUBPATHS: tuple[str, ...] = (
    "selectivestatus?jobs=batteryHealthState",
    "batteryhealthstate",
    "batteryhealth",
)


def build_batteryhealth_url(vin: str, subpath: str, gdc: str | None = None) -> str:
    """One candidate vw.de battery-SoH probe URL for *vin* — EXPERIMENTAL/UNCONFIRMED.

    *subpath* is one of :data:`_SOH_PROBE_SUBPATHS` and may carry its own query
    (the selectivestatus candidate does: ``?jobs=batteryHealthState``); that query
    is merged AFTER the proxy's own ``gdc``/``resourceHost`` params so the URL
    stays single-``?``. WeConnect realm + live VCF host + per-platform ``gdc``,
    exactly like the warning-lights / parkingposition probes — the only remaining
    attestation-free lever, since the BFF selectivestatus path that actually serves
    ``stateOfHealth.ubeIndicator_pct`` is Play-Integrity-walled (4.3.2 RE
    2026-08-12: ``GET /vehicle/v1/vehicles/{vin}/selectivestatus?jobs=batteryHealthState``).
    """
    base_path, _, query = subpath.partition("?")
    url = build_authproxy_url(
        f"vehicles/{vin}/{base_path}",
        realm=_REALM_WECONNECT,
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )
    if query:
        url += ("&" if "?" in url else "?") + query
    return url


def parse_battery_health(body: object) -> float | None:
    """Extract the battery State-of-Health % from a vw.de SoH-probe body.

    We Connect 4.3.2 reads SoH via the BFF selectivestatus job
    ``batteryHealthState``; the value lives at ``stateOfHealth.ubeIndicator_pct``
    (a %, "usable battery energy" — there is NO separate numeric ``stateOfHealth``
    scalar, ``ubeIndicator_pct`` IS the SoH figure). Because the vw.de proxy subpath
    (if it serves this at all) is UNCONFIRMED and may wrap the value differently than
    the BFF envelope, this WALKS the response for the first numeric
    ``ubeIndicator_pct`` rather than assuming a fixed nesting. Returns None unless a
    plausible percentage (0 < x ≤ 100, non-bool) is found — a degraded 200 with an
    empty node must never masquerade as a real reading. (The raw body is captured for
    diagnostics upstream regardless, so a parse-miss still leaves the real shape
    inspectable.)
    """
    def _walk(node: object) -> float | None:
        if isinstance(node, dict):
            for k, v in node.items():
                if (
                    k == "ubeIndicator_pct"
                    and isinstance(v, (int, float))
                    and not isinstance(v, bool)
                ):
                    return float(v)
                found = _walk(v)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = _walk(item)
                if found is not None:
                    return found
        return None

    val = _walk(body)
    if val is not None and 0 < val <= 100:
        return val
    return None


def parse_usable_battery_capacity(body: object) -> float | None:
    """Extract usable (net) battery capacity in kWh from a batteryHealthState body.

    myAudi 5.7.0's ``connectedvehicle/batteryhealthstate`` model exposes
    ``StateOfHealth.usableBatteryCapacity`` (a Double, kWh) next to the SoH %
    (``ubeIndicator_pct``, parsed by :func:`parse_battery_health`). We already
    fetch the ``selectivestatus?jobs=batteryHealthState`` response for the SoH
    read, so this walks the SAME body for the capacity field — best-effort:
    returns None unless a plausible pack capacity is present, so a car whose
    envelope doesn't carry it simply leaves the sensor unavailable. Defensive on
    unit: a value that looks like Wh (> 300) is scaled to kWh.
    """
    def _walk(node: object) -> float | None:
        if isinstance(node, dict):
            for k, v in node.items():
                if (
                    k == "usableBatteryCapacity"
                    and isinstance(v, (int, float))
                    and not isinstance(v, bool)
                ):
                    return float(v)
                found = _walk(v)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = _walk(item)
                if found is not None:
                    return found
        return None

    val = _walk(body)
    if val is None:
        return None
    if val > 300:  # looks like Wh, not kWh — scale down
        val /= 1000.0
    if 1 < val <= 300:
        return round(val, 1)
    return None


# ── #1357 measurements / range probe (EXPERIMENTAL / UNCONFIRMED) ────────────
# Some pure-EV ID.x firmware ships the electric range ONLY under
# ``measurements.rangeStatus.value.electricRange`` (NOT under the charging job's
# ``cruisingRangeElectric_km``) — which is why a portal-only ID.3 (#1357, Ra72xx)
# surfaces a null electric range while the CARIAD BFF, which reads the measurements
# fallback (vw_eu.py:3834), shows it. The charging/status body the authproxy already
# fetches carries NO ``measurements`` block, so filling that gap needs a separate
# ``selectivestatus?jobs=measurements`` read. Whether the attestation-free vw.de
# reverse-proxy passes that job is UNCONFIRMED (same allowlist risk as the
# parkingposition / SoH probes) → it ships behind the opt-in test cohort, fail-soft,
# DIAGNOSTICS-ONLY (the raw body is captured redacted; no entity is fed) until a live
# capture from the #1357 car confirms the leaf and the allowlist-pass. Candidates
# ranked app-form-first: (1) the exact BFF form; (2) with fuelStatus for per-engine
# ranges; (3) a dedicated measurements subpath in case the proxy passes only that.
_MEASUREMENTS_PROBE_SUBPATHS: tuple[str, ...] = (
    "selectivestatus?jobs=measurements",
    "selectivestatus?jobs=fuelStatus,measurements",
    "measurements",
)

# Engine-``type`` buckets — mirror vw_eu.py:3769-3770 so the authproxy parser maps a
# per-engine range by TYPE (primary != electric forever) exactly like the BFF.
_ELECTRIC_ENGINE_TYPES = frozenset({"electric", "ev"})
_COMBUSTION_ENGINE_TYPES = frozenset(
    {"gasoline", "petrol", "diesel", "gas", "cng", "lpg"}
)


def build_measurements_url(vin: str, subpath: str, gdc: str | None = None) -> str:
    """One candidate vw.de measurements/range probe URL — EXPERIMENTAL/UNCONFIRMED.

    Same recipe as the SoH / parkingposition probes (WeConnect realm + live VCF host
    + per-platform ``gdc``); *subpath* is one of :data:`_MEASUREMENTS_PROBE_SUBPATHS`
    and may carry its own ``?jobs=…`` query, merged AFTER the proxy's own params so
    the URL stays single-``?``. The BFF form the app uses is
    ``GET /vehicle/v1/vehicles/{vin}/selectivestatus?jobs=measurements`` (Play-
    Integrity-walled); this probes whether the attestation-free proxy serves it.
    """
    base_path, _, query = subpath.partition("?")
    url = build_authproxy_url(
        f"vehicles/{vin}/{base_path}",
        realm=_REALM_WECONNECT,
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )
    if query:
        url += ("&" if "?" in url else "?") + query
    return url


# ── VCF measurements (attestation-free, verified live 2026-12-11) ────────────
# The myVolkswagen WeConnect feature app reads this dedicated endpoint (not the
# BFF ``selectivestatus`` job, which the proxy 404s):
#
#   GET …/vwag-weconnect/proxy/vehicles/{vin}/measurements
#       ?gdc=myvw-wcar-prod&resourceHost=myvw-vcf-prod
#       &id=range,fuelLevel,odometer
#
# Live test on an ID.3 (WCAR) returned fresher SoC/range/odometer than both
# ``charging/status`` and the EU-DA batch. ``id`` is a comma-separated list of
# measurement ids; the body is ``{"data": [{"id", "carCapturedTimestamp",
# "properties": [{"name", "value"}]}]}``.
_VCF_MEASUREMENT_IDS = "range,fuelLevel,odometer"


def build_vcf_measurements_url(
    vin: str, ids: str = _VCF_MEASUREMENT_IDS, gdc: str | None = None
) -> str:
    """Dedicated VCF measurements read URL (range/fuelLevel/odometer).

    Same authproxy recipe as the live charging/maintenance reads (WeConnect realm,
    live VCF host, per-platform ``gdc``); ``id`` is merged after the proxy params so
    the URL keeps a single ``?``.
    """
    base = build_authproxy_url(
        f"vehicles/{vin}/measurements",
        realm=_REALM_WECONNECT,
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )
    return f"{base}&id={quote(ids, safe=',')}"


def parse_vcf_measurements(body: object) -> dict[str, dict[str, Any]]:
    """Parse the VCF ``measurements`` body into ``{id: {"ts", "props"}}``.

    Defensive: a non-dict body, a missing ``data`` list or malformed entries yield
    an empty/partial map rather than raising. Values stay strings; the mapper
    coerces them. Ids are the server's own (``range``, ``fuelLevel``, ``odometer``).
    """
    if not isinstance(body, dict):
        return {}
    data = body.get("data")
    if not isinstance(data, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for entry in data:
        if not isinstance(entry, dict):
            continue
        entry_id = _s(entry.get("id"))
        if not entry_id:
            continue
        props: dict[str, Any] = {}
        raw_props = entry.get("properties")
        if isinstance(raw_props, list):
            for prop in raw_props:
                if not isinstance(prop, dict):
                    continue
                name = _s(prop.get("name"))
                if name:
                    props[name] = prop.get("value")
        out[entry_id] = {
            "ts": entry.get("carCapturedTimestamp"),
            "props": props,
        }
    return out


def _range_km(value: object) -> int | None:
    """Coerce a CARIAD range leaf to an int km, or None.

    Handles the BFF's dual form (vw_eu.py:3804-3805): a scalar km value OR a wrapped
    ``{"distanceInKm": int}`` (the shape Škoda / some firmwares use). Rejects bools
    and non-numeric junk; a plausible non-negative range is rounded to int. 0 is a
    legitimate reading (empty tank / flat battery), unlike a SoH percentage.
    """
    if isinstance(value, dict):
        value = value.get("distanceInKm")
    if isinstance(value, bool):  # bool is an int subclass
        return None
    if isinstance(value, (int, float)):
        km = int(round(value))
        return km if km >= 0 else None
    return None


def parse_range_measurements(body: object) -> dict[str, int]:
    """Extract range leaves from a vw.de ``selectivestatus?jobs=measurements`` body.

    Mirrors the CARIAD-BFF range mapping (vw_eu.py:3772-3847) but returns only the
    leaves actually present, WITHOUT choosing a headline range (that is the channel
    merge's job). Because the vw.de proxy envelope is UNCONFIRMED and may wrap the
    payload differently than the BFF, this WALKS the body for every ``rangeStatus``
    block — the ``measurements`` one and the ``fuelStatus`` one may both be present —
    and reads the known wire keys from each (first-found wins), a tolerant approach
    identical to :func:`parse_battery_health`.

    Leaves (exact BFF wire keys):
      * ``rangeStatus.value.electricRange`` and a per-engine
        ``primary/secondaryEngine{type,remainingRange_km}`` typed electric
        → ``electric_range_km``   (#1357 item 1)
      * ``dieselRange`` / ``gasolineRange`` (scalar or ``{distanceInKm}``), or a
        combustion-typed engine's ``remainingRange_km`` → ``combustion_range_km``
      * ``totalRange_km`` → ``total_range_km``
      * ``adBlueRange`` → ``adblue_range_km``   (#1357 item 2)

    Returns ``{}`` when nothing usable is found — a degraded 200 must feed no entity.
    """
    blocks: list[dict[str, Any]] = []

    def _collect(node: object) -> None:
        if isinstance(node, dict):
            for key, val in node.items():
                if key == "rangeStatus" and isinstance(val, dict):
                    inner = val.get("value")
                    blocks.append(inner if isinstance(inner, dict) else val)
                _collect(val)
        elif isinstance(node, list):
            for item in node:
                _collect(item)

    _collect(body)

    out: dict[str, int] = {}
    for rs in blocks:
        # fuelStatus form: per-engine, mapped by TYPE not by position.
        for engine_key in ("primaryEngine", "secondaryEngine"):
            engine = rs.get(engine_key)
            if not isinstance(engine, dict):
                continue
            etype = str(engine.get("type") or "").lower()
            km = _range_km(engine.get("remainingRange_km"))
            if km is None:
                continue
            if etype in _ELECTRIC_ENGINE_TYPES:
                out.setdefault("electric_range_km", km)
            elif etype in _COMBUSTION_ENGINE_TYPES:
                out.setdefault("combustion_range_km", km)
        # measurements form: named scalar leaves (first-found wins).
        for leaf, field_name in (
            ("electricRange", "electric_range_km"),
            ("dieselRange", "combustion_range_km"),
            ("gasolineRange", "combustion_range_km"),
            ("totalRange_km", "total_range_km"),
            ("adBlueRange", "adblue_range_km"),
        ):
            if field_name in out or leaf not in rs:
                continue
            km = _range_km(rs.get(leaf))
            if km is not None:
                out[field_name] = km
    return out


def build_transactionhistory_url(vin: str, gdc: str | None = None) -> str:
    """Remote-command history (lock/unlock lives here). Realm ``vw-de``.

    ``gdc`` selects the global-data-centre per car platform (see
    :func:`gdc_for_backend`); None keeps the historical WeConnect default.
    """
    return build_authproxy_url(
        f"vehicles/{vin}/transactionhistory",
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )


def build_relation_detail_url(vin: str) -> str:
    """Per-VIN relation detail — ``{"relation": {...}}`` (nickname + plate).

    The singular counterpart to :func:`build_relations_url`. Only needed if
    the LIST endpoint ever omits nickname/plate for an account; the list
    parse already surfaces both field names for the common case.
    """
    return build_authproxy_url(
        f"v2/users/me/relations/{vin}", resource_host=_HOST_VUM
    )


def build_relations_url() -> str:
    """User↔vehicle relations (the VIN list + mbbUserId)."""
    return build_authproxy_url("v2/users/me/relations", resource_host=_HOST_VUM)


def build_vehicle_details_url(vin: str, locale: str = "de-DE") -> str:
    """Master data + the long ``specifications`` equipment list."""
    return build_authproxy_url(
        f"vehicles/{vin}/details/{locale}", resource_host=_HOST_VCF
    )


def build_vehicle_data_url(vin: str, locale: str = "de-DE") -> str:
    """Flat core record: vin, modelName, exteriorColor (code)."""
    return build_authproxy_url(f"vehicles/{vin}/data/{locale}", resource_host=_HOST_VCF)


def build_vehicle_images_url(vin: str) -> str:
    """Exterior render URLs (model-key + hash based, not VIN-specific)."""
    return build_authproxy_url(
        f"vehicleimages/exterior/{vin}", resource_host=_HOST_VILMA
    )


def build_usercapabilities_url(vin: str, gdc: str | None = None) -> str:
    """Per-vehicle capability list (``usercapabilities``). Realm ``vw-de``.

    v2.16.2 (rafaelhutter v0.5.20 parity — GAP 4.1) — the myVolkswagen web app
    reads the enabled-capabilities set for a car at
    ``application/json;version=3`` (see ``build_usercapabilities_accept``);
    the caller must send that Accept. Endpoint/Accept-version cross-checked
    against rafaelhutter/ha-volkswagen-connect (MIT) website_portal.py:22; the
    URL builder + parser here are our own. Additive read-only metadata — nothing
    in the poll path consumes it yet, so activating capability gating on a
    sole-vw.de entry stays a maintainer decision (it can hide entities).
    """
    return build_authproxy_url(
        f"vehicles/{vin}/usercapabilities",
        realm=_REALM_WECONNECT,
        resource_host=_HOST_VCF_LIVE,
        gdc=gdc or _GDC_WCAR,
    )


def build_usercapabilities_accept() -> str:
    """The versioned Accept the usercapabilities endpoint requires.

    Kept as a named helper (not an inline literal) so the one place that
    encodes the ``version=3`` contract is testable and reusable.
    """
    return "application/json;version=3"


# ── relations (VIN + mbbUserId discovery) ─────────────────────────────────────
@dataclass
class AuthproxyRelation:
    """One vehicle the account is related to."""

    vin: str
    nickname: str | None = None
    license_plate: str | None = None
    role: str | None = None
    role_status: str | None = None
    enrollment_status: str | None = None
    primary_car: bool = False
    mod_backend: str | None = None  # "MBB" / "MEB" / …
    relation_id: str | None = None
    euda_scoped: bool = False
    # Car-Net provisioning signals (live-verified 2026-08-26): a guest / not-yet-
    # enrolled relation carries ``carnetIndicator: false`` even on an MBB car, so
    # these gate the durable MBB two-way pre-flight (see :func:`mbb_eligibility`).
    carnet_indicator: bool = False
    carnet_allocation_type: str | None = None


@dataclass
class AuthproxyRelations:
    """Parsed ``/v2/users/me/relations`` — user identity + vehicle list."""

    user_id: str | None = None  # idKitUserId
    mbb_user_id: str | None = None  # mbbUserId (== X-MbbUserId)
    legal_entity: str | None = None  # VOLKSWAGEN / AUDI / …
    vehicles: list[AuthproxyRelation] = field(default_factory=list)

    @property
    def vins(self) -> list[str]:
        return [v.vin for v in self.vehicles if v.vin]


def _s(val: Any) -> str | None:
    """Coerce to a non-empty stripped string, else None."""
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def parse_relations(raw: Any) -> AuthproxyRelations | None:
    """Parse the relations body into :class:`AuthproxyRelations`.

    Returns None only when the body isn't a dict at all; a dict with no
    relations yields an empty vehicle list (still carries the user identity).
    """
    if not isinstance(raw, dict):
        return None
    raw_user = raw.get("user")
    user: dict[str, Any] = raw_user if isinstance(raw_user, dict) else {}
    out = AuthproxyRelations(
        user_id=_s(user.get("idKitUserId")),
        mbb_user_id=_s(user.get("mbbUserId")),
        legal_entity=_s(user.get("legalEntityCode")),
    )
    relations = raw.get("relations")
    if not isinstance(relations, list):
        return out
    for rel in relations:
        if not isinstance(rel, dict):
            continue
        raw_veh = rel.get("vehicle")
        veh: dict[str, Any] = raw_veh if isinstance(raw_veh, dict) else {}
        vin = _s(veh.get("vin"))
        if not vin:
            continue
        tags = rel.get("tags")
        out.vehicles.append(
            AuthproxyRelation(
                vin=vin,
                nickname=_s(rel.get("vehicleNickname")),
                license_plate=_s(rel.get("licensePlate")),
                role=_s(rel.get("role")),
                role_status=_s(rel.get("roleStatus")),
                enrollment_status=_s(rel.get("enrollmentStatus")),
                primary_car=rel.get("primaryCar") is True,
                mod_backend=_s(veh.get("modBackend")),
                relation_id=_s(rel.get("relationId")),
                euda_scoped=isinstance(tags, list) and "EUDA_SCOPED" in tags,
                carnet_indicator=rel.get("carnetIndicator") is True,
                carnet_allocation_type=_s(rel.get("carnetAllocationType")),
            )
        )
    return out


def parse_relation_detail(raw: Any) -> AuthproxyRelation | None:
    """Parse the SINGULAR ``/relations/{vin}`` body → one :class:`AuthproxyRelation`.

    Shape is ``{"relation": {...}}`` (competitor website_portal.py:493), the same
    per-vehicle relation object the list endpoint nests under ``relations[*]`` —
    so we reuse the identical ``vehicleNickname`` / ``licensePlate`` field names.
    Returns None when the body isn't a dict with a relation object carrying a VIN.
    """
    if not isinstance(raw, dict):
        return None
    rel = raw.get("relation")
    if not isinstance(rel, dict):
        return None
    raw_veh = rel.get("vehicle")
    veh: dict[str, Any] = raw_veh if isinstance(raw_veh, dict) else {}
    vin = _s(veh.get("vin"))
    if not vin:
        return None
    tags = rel.get("tags")
    return AuthproxyRelation(
        vin=vin,
        nickname=_s(rel.get("vehicleNickname")),
        license_plate=_s(rel.get("licensePlate")),
        role=_s(rel.get("role")),
        role_status=_s(rel.get("roleStatus")),
        enrollment_status=_s(rel.get("enrollmentStatus")),
        primary_car=rel.get("primaryCar") is True,
        mod_backend=_s(veh.get("modBackend")),
        relation_id=_s(rel.get("relationId")),
        euda_scoped=isinstance(tags, list) and "EUDA_SCOPED" in tags,
        carnet_indicator=rel.get("carnetIndicator") is True,
        carnet_allocation_type=_s(rel.get("carnetAllocationType")),
    )


# ── durable MBB two-way pre-flight (from the guest-readable relations read) ────
# The vw.de relations read returns a per-vehicle relation object — attestation-
# free, one GET, readable even for a guest — that carries both the car's platform
# (``modBackend``) and this account's Car-Net provisioning (``carnetIndicator`` /
# role / enrollment). That is exactly the signal needed to decide, BEFORE any MBB
# device-grant login + register→exchange round-trip, whether the durable MBB
# Car-Net two-way channel is worth arming for a given car. Today that is only
# learned post-hoc from the BFF operationList after the user has opted in and
# logged in; this classifier turns the cheap relations read into a pre-flight.
MbbEligibility = Literal["eligible", "not_provisioned", "not_mbb", "unknown"]


def mbb_eligibility(relation: "AuthproxyRelation") -> MbbEligibility:
    """Pre-flight the durable MBB Car-Net two-way for one related vehicle.

    Verified live 2026-08-26 on a guest account: an MBB car whose relation shows
    ``carnetIndicator=false`` + ``enrollmentStatus=NOT_STARTED`` + ``role=UNKNOWN``
    cannot command — so blindly arming MBB there wastes a device-grant login. The
    classifier reads that same relation up front:

    * ``"eligible"`` — an MBB/Car-Net car this account can command: Car-Net is
      provisioned (``carnetIndicator`` true), or it is a primary / genuinely
      enrolled relation.
    * ``"not_provisioned"`` — an MBB car, but this account has no Car-Net access
      yet (a guest / not-enrolled relation). The MBB login would not command →
      don't offer or attempt it.
    * ``"not_mbb"`` — a WeConnect / MEB (ID.x) car. The legacy Car-Net path does
      not apply (its two-way is the modern BFF, not MBB).
    * ``"unknown"`` — the relation carries no platform signal to decide on.

    Note: this only gates; the caller still pairs an ``"eligible"`` result with
    the user-level ``mbbUserId`` (X-MbbUserId) from :class:`AuthproxyRelations`.
    """
    backend = (relation.mod_backend or "").strip().upper()
    if not backend:
        return "unknown"
    # #632 parity — the sentinel is suffixed on real cars ("MBB_ODP"), so match
    # the prefix, exactly as :func:`gdc_for_backend` does for the live-status gdc.
    if not backend.startswith("MBB"):
        return "not_mbb"
    if relation.carnet_indicator:
        return "eligible"
    # No explicit Car-Net flag → fall back to the account's relationship. A guest
    # sits at role=UNKNOWN / enrollment=NOT_STARTED; a real owner is the primary
    # car or a PRIMARY_USER whose enrollment has actually started.
    enrolled = (relation.enrollment_status or "").strip().upper()
    has_enrollment = enrolled not in {"", "NOT_STARTED"}
    role = (relation.role or "").strip().upper()
    if has_enrollment and (relation.primary_car or role == "PRIMARY_USER"):
        return "eligible"
    return "not_provisioned"


# ── live-status parsers (warning lights + lock history) ───────────────────────
def parse_warning_lights(raw: Any) -> int | None:
    """Count of currently-active dashboard warning lights.

    ``warninglights/last`` → ``body.data.warningLights`` is a JSON list; an
    EMPTY list is a valid "all OK ⇒ 0" reading, so only a missing/non-list
    node returns None. Logic mirrors competitor website_portal.py:398-403 (MIT);
    parser is our own.
    """
    if not isinstance(raw, dict):
        return None
    data = raw.get("data")
    if not isinstance(data, dict):
        return None
    lights = data.get("warningLights")
    if not isinstance(lights, list):
        return None
    return len(lights)


def parse_lock_history(raw: Any) -> tuple[str, str | None] | None:
    """Last confirmed remote lock/unlock command from the transaction log.

    NOT a live lock sensor — the live door/lock state sits behind the
    attestation-secured tier. This surfaces the newest ``remotelockunlock``
    command instead. Filter/sort/prefer-success logic cross-checked against
    competitor website_portal.py:424-443 (MIT); parser is our own:

    * keep messages with ``category == "remotelockunlock"`` and
      ``action in {"lock", "unlock"}``
    * sort ascending by ISO ``timestamp`` string
    * prefer the newest with ``actionSuccess`` truthy, else the newest overall
    * return ``(action, timestamp_or_None)`` — None when no lock message exists.
    """
    if not isinstance(raw, dict):
        return None
    data = raw.get("data")
    if not isinstance(data, dict):
        return None
    messages = data.get("messages")
    if not isinstance(messages, list):
        return None
    locks = [
        m
        for m in messages
        if isinstance(m, dict)
        and m.get("category") == "remotelockunlock"
        and m.get("action") in ("lock", "unlock")
    ]
    if not locks:
        return None
    locks.sort(key=lambda m: m.get("timestamp") or "")
    confirmed = [m for m in locks if m.get("actionSuccess")]
    chosen = (confirmed or locks)[-1]
    action = _s(chosen.get("action"))
    if not action:
        return None
    ts = _s(chosen.get("timestamp"))
    return action, ts


# ── master data (details + data) ──────────────────────────────────────────────
@dataclass
class AuthproxyVehicleInfo:
    """Merged master-data view from the ``details`` + ``data`` endpoints."""

    vin: str | None = None
    model_name: str | None = None
    model_year: str | None = None
    engine: str | None = None
    exterior_color_text: str | None = None  # "Oryxweiß Perlmutteffekt"
    exterior_color_code: str | None = None  # "0R"
    spec_count: int = 0
    # The full ``specifications`` equipment list from ``details/{locale}``.
    # Kept as name/origin pairs so the coordinator can expose it as attributes on
    # the existing ``equipment_count`` sensor (no 148 single entities).
    equipment: list[dict[str, str | None]] = field(default_factory=list)


def parse_vehicle_details(raw: Any, into: AuthproxyVehicleInfo | None = None) -> AuthproxyVehicleInfo:
    """Fill model/engine/year/colour-text + the equipment list from ``details/{locale}``."""
    info = into or AuthproxyVehicleInfo()
    if not isinstance(raw, dict):
        return info
    info.model_name = _s(raw.get("modelName")) or info.model_name
    info.model_year = _s(raw.get("modelYear")) or info.model_year
    info.engine = _s(raw.get("engine")) or info.engine
    info.exterior_color_text = _s(raw.get("exteriorColorText")) or info.exterior_color_text
    specs = raw.get("specifications")
    if isinstance(specs, list):
        info.spec_count = len(specs)
        info.equipment = [
            {"name": _s(item.get("codeText")), "origin": _s(item.get("origin"))}
            for item in specs
            if isinstance(item, dict) and _s(item.get("codeText"))
        ]
    return info


def parse_vehicle_data(raw: Any, into: AuthproxyVehicleInfo | None = None) -> AuthproxyVehicleInfo:
    """Fill vin + colour-code (+ model name) from the flat ``data/{locale}``."""
    info = into or AuthproxyVehicleInfo()
    if not isinstance(raw, dict):
        return info
    info.vin = _s(raw.get("vin")) or info.vin
    info.model_name = _s(raw.get("modelName")) or info.model_name
    info.exterior_color_code = _s(raw.get("exteriorColor")) or info.exterior_color_code
    return info


# ── exterior images ───────────────────────────────────────────────────────────
@dataclass
class AuthproxyImage:
    url: str
    angle: str | None = None  # Left / Right / Center
    view_direction: str | None = None  # Side / Back / Front


def parse_vehicle_images(raw: Any) -> list[AuthproxyImage]:
    """Parse the structured ``images[]`` (preferred) or fall back to ``imageUrls[]``."""
    if not isinstance(raw, dict):
        return []
    images = raw.get("images")
    out: list[AuthproxyImage] = []
    if isinstance(images, list):
        for img in images:
            if not isinstance(img, dict):
                continue
            url = _s(img.get("url"))
            if not url:
                continue
            out.append(
                AuthproxyImage(
                    url=url,
                    angle=_s(img.get("angle")),
                    view_direction=_s(img.get("viewDirection")),
                )
            )
    if out:
        return out
    # Fallback: flat list of plain URL strings.
    urls = raw.get("imageUrls")
    if isinstance(urls, list):
        out = [AuthproxyImage(url=u) for u in urls if _s(u)]
    return out


def primary_image_url(images: list[AuthproxyImage]) -> str | None:
    """Pick a sensible hero render: prefer a Front view, then anything."""
    for img in images:
        if (img.view_direction or "").lower() == "front":
            return img.url
    return images[0].url if images else None


# ── usercapabilities (GAP 4.1, additive read-only metadata) ───────────────────
def parse_usercapabilities(raw: Any) -> set[str]:
    """Parse a ``usercapabilities`` body into the set of enabled capability ids.

    v2.16.2 (rafaelhutter v0.5.20 parity — GAP 4.1). The WeConnect capabilities
    surface is a ``{"capabilities": [{"id": "...", "status": [...]}...]}`` list;
    a capability counts as ENABLED when it carries no blocking ``status`` codes
    (an empty/absent ``status`` = available). Tolerates a bare list body and a
    flat ``["id", ...]`` list. Pure + defensive: a non-dict/parse-miss yields an
    empty set — never raises. Nothing in the poll path consumes this yet (see
    the connector docstring); it exists so the endpoint has read parity and is
    unit-testable without flipping capability gating on any live entry.
    """
    caps: Any
    if isinstance(raw, dict):
        caps = raw.get("capabilities")
    elif isinstance(raw, list):
        caps = raw
    else:
        return set()
    if not isinstance(caps, list):
        return set()
    enabled: set[str] = set()
    for cap in caps:
        if isinstance(cap, str):
            cid = _s(cap)
            if cid:
                enabled.add(cid)
            continue
        if not isinstance(cap, dict):
            continue
        cid = _s(cap.get("id"))
        if not cid:
            continue
        status = cap.get("status")
        # A capability with any status code(s) is disabled/degraded for this
        # user (the web app greys it out); no status = available.
        if isinstance(status, list) and status:
            continue
        enabled.add(cid)
    return enabled
