# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Portal-safety: a per-entry local last-known-good cache of vehicle data.

A null / empty / failed poll (e.g. an EU Data Act portal outage) must never
blank the dashboard, the recorded values must survive a Home Assistant restart,
and an implausible reading — e.g. an odometer that jumps *backwards* — must be
rejected in favour of the recorded value, until real new data arrives.

This module is the pure reconcile/serialise logic; the coordinator owns the
``Store`` that actually reads/writes the snapshot to ``.storage``.
"""
from __future__ import annotations

import hashlib
import math
from datetime import datetime, timezone
from typing import Any

from ._util import (
    ODOMETER_ABS_JUMP_KM,
    SOC_TS_FUTURE_MARGIN_S,
    drop_odometer_sentinel,
    odometer_jump_ceiling_km,
)

VEHICLE_CACHE_VERSION = 1


def vehicle_cache_key(entry_id: str) -> str:
    """`.storage` key for an entry's last-known-good vehicle snapshot."""
    return f"vag_connect_vehicles_{entry_id}"


def account_identity_hash(identity: str | None) -> str | None:
    """A stable, privacy-safe fingerprint of the account a cached snapshot
    belongs to, used to discard that snapshot when an entry is re-authenticated
    onto a DIFFERENT account while keeping the same entry id (#1878).

    ``identity`` is the entry's account handle — its username / e-mail for a
    credential or token strategy, the BrandID ``sub`` UUID for a device login, or
    the VIN for a companion (ADB) entry, whichever the caller has. It is
    normalised ``strip().lower()`` (the same compare the config flow uses on
    usernames) so a cosmetic re-type of the same e-mail never triggers a false
    discard; lower-casing a UUID / VIN is harmless. Only a fingerprint is stored,
    never the handle itself.

    Returns ``None`` when there is no identity to hash. The load-side rule is to
    discard ONLY when a STORED hash is present and differs from the current one;
    an absent stored hash (a pre-#1878 snapshot) is kept and backfilled on the
    next save, so this never wipes every existing user's cache once on upgrade.
    """
    if not identity:
        return None
    norm = str(identity).strip().lower()
    if not norm:
        return None
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def drop_state_to_cache(
    high_water: datetime | None, overdue_streak: int,
) -> dict[str, Any]:
    """Serialise the drop-retry budget for the per-entry cache (#1850).

    Two scalars and no vehicle data: the newest capture anchor ever seen, and
    how many consecutive polls have found the next drop overdue without one
    landing. They live in the vehicle cache because that store is already
    per-entry and already survives a restart — which is the whole point.
    """
    return {
        "anchor": high_water.isoformat() if high_water is not None else None,
        "streak": int(overdue_streak),
    }


def drop_state_from_cache(
    raw: Any, now: datetime, max_streak: int,
) -> tuple[datetime | None, int]:
    """Restore the drop-retry budget, defensively (#1850).

    Returns ``(high_water, overdue_streak)``. Anything unreadable restores as a
    fresh entry — the behaviour before this change, never an exception: this
    runs during setup, where raising would cost the user their entry over a
    scheduling optimisation.

    Three choices that are deliberate, not incidental:

    * **A future anchor is clamped to ``now``.** This is the one way the fix
      could be worse than the bug: a stamp written while the host clock was
      wrong, or an edited store, would keep the mark ahead of every real
      capture and the budget would never arm again — alignment dead until
      someone deletes the file. Clamped, the worst case is one skipped refill.
    * **A naive stamp is read as UTC** rather than dropped. Dropping it would
      restore ``None``, and ``None`` is exactly the state that refills the
      budget — the bug this function exists to stop.
    * **An unreadable anchor does not hand back the streak.** They are
      independent; forgetting where we were is not a reason to also forget how
      much of the budget was already spent.

    ``max_streak`` is passed in rather than imported so this module stays free
    of the coordinator (and of a circular import).
    """
    if not isinstance(raw, dict):
        return None, 0

    streak_raw = raw.get("streak")
    # ``bool`` is an ``int`` in Python; ``True`` is not a streak of one.
    streak = (
        max(0, min(int(streak_raw), int(max_streak)))
        if isinstance(streak_raw, int) and not isinstance(streak_raw, bool)
        else 0
    )

    anchor: datetime | None = None
    anchor_raw = raw.get("anchor")
    if isinstance(anchor_raw, str) and anchor_raw:
        try:
            parsed: datetime | None = datetime.fromisoformat(anchor_raw)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            anchor = min(parsed, now)
    return anchor, streak


# #1973 — the 5xx retry memory. An entry not seen for this long is forgotten, on
# save and on restore, so a retired endpoint (or a car sold from the account)
# does not keep a mark for ever.
RETRY_5XX_MAX_AGE_S = 24 * 3600.0
_RETRY_5XX_MAX_ENTRIES = 64
_RETRY_5XX_MAX_KEY_LEN = 512
_RETRY_5XX_MAX_COUNT = 1000


def retry_memory_to_cache(
    counts: dict[str, int], stamps: dict[str, float], now: float, max_age_s: float,
) -> dict[str, dict[str, Any]]:
    """Serialise the 5xx retry memory for the per-entry cache (#1973).

    One ``{"spent": n, "at": epoch_seconds}`` per key. An entry without a
    stamp, or older than ``max_age_s``, is not written. The keys are method +
    path and so contain the VIN; the store is local to the config entry.
    """
    out: dict[str, dict[str, Any]] = {}
    for key, spent in counts.items():
        at = stamps.get(key)
        if at is None or now - at > max_age_s or spent < 1:
            continue
        out[key] = {"spent": int(spent), "at": float(at)}
    return out


def retry_memory_from_cache(
    raw: Any, now: float, max_age_s: float,
) -> dict[str, tuple[int, float]]:
    """Restore the 5xx retry memory, defensively (#1973).

    Returns ``{key: (spent, stamp)}``. Never raises; an entry that is
    malformed, or older than ``max_age_s``, is skipped on its own without
    costing the good ones. A stamp in the future (wrong clock, edited store) is
    clamped to ``now`` so it ages out instead of living for ever. The number of
    entries and the count are capped so an edited store cannot grow the memory.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, tuple[int, float]] = {}
    for key, entry in raw.items():
        if len(out) >= _RETRY_5XX_MAX_ENTRIES:
            break
        if (
            not isinstance(key, str) or not key
            or len(key) > _RETRY_5XX_MAX_KEY_LEN
            or not isinstance(entry, dict)
        ):
            continue
        spent = entry.get("spent")
        at = entry.get("at")
        if isinstance(spent, bool) or not isinstance(spent, int) or spent < 1:
            continue
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        if not math.isfinite(at):
            continue
        stamp = min(float(at), now)
        if now - stamp > max_age_s:
            continue
        out[key] = (min(spent, _RETRY_5XX_MAX_COUNT), stamp)
    return out


# Cumulative / slow telemetry: when a fresh poll omits the field (None) but we
# hold a recorded value, keep the recorded one ("old but visible") instead of
# blanking it. Volatile state (locks, charging, doors, windows, climate) is
# deliberately NOT here — a stale "unlocked" / "charging" reads as fact and is
# misleading, so those always reflect the latest poll (fresh-or-unknown).
CARRY_FORWARD_FIELDS: frozenset[str] = frozenset({
    "odometer_km",
    # NOT ``primary_engine_soc_pct`` (#1310, indigomejor): on a combustion Škoda
    # ``_primary_soc_or_none`` deliberately suppresses the 12V-SoC that mirrors the
    # fuel level by returning None. reconcile() can't tell "deliberately withheld"
    # from "poll omitted it", so carrying it forward resurrected the stale value —
    # latching the bogus 12V sensor at the last full-tank reading (100 %) forever,
    # since every future poll re-suppresses it. Same trap as the last-fill-up
    # fields below. A genuine distinct 12V reading is re-sent each poll anyway.
    "battery_soc",
    "fuel_level", "primary_engine_fuel_level_pct", "secondary_engine_fuel_level_pct",
    "range_km", "electric_range_km", "combustion_range_km", "total_range_km",
    "range_estimated_full_km", "range_wltp_km", "cng_range_km", "adblue_range_km",
    "primary_engine_range_km", "secondary_engine_range_km",
    "target_soc", "min_soc", "nav_target_soc_pct",
    "fuel_tank_capacity_liters",
    "service_km", "oil_service_km", "service_due_in_days", "oil_service_due_in_days",
    "last_seen_at",
    # #968 — companion: the app's sync time and the sync flow's last finding.
    # A read that cannot see the sync line (a sync in progress) or a poll
    # without a sync must not blank them.
    "companion_app_synced_at", "companion_request_state",
    # #1310 (indigomejor) — equipment_count comes and goes with a richer/leaner
    # payload but doesn't actually change poll-to-poll; blanking it to "unknown"
    # every time a poll omitted the block made it useless in automations/history.
    # NOT the last-fill-up fields: those are staleness-suppressed in _parse_fueling
    # (an implausibly old account session is dropped), and carrying them forward
    # would resurrect exactly the suppressed stale reading we just removed.
    "equipment_count",
    # #1310 (indigomejor) — lifetime_* are cumulative long-term aggregates the
    # source re-sends whole when it has data (EU Data Act portal for Škoda; the
    # 1h-cached trip-stats refresh for Audi/VW). A poll that omits the block used to
    # blank them to "unknown" between deliveries, making them useless in
    # history/automations. Carry the last value forward ("old but visible"); a
    # genuine owner reset ships a fresh non-None value that still wins in reconcile.
    # Never per-poll-suppressed (unlike primary_engine_soc_pct / last_refuel_*), so
    # the carry-forward trap above does not apply.
    "lifetime_distance_km", "lifetime_avg_speed_kmh", "lifetime_travel_time_min",
    "lifetime_avg_fuel_consumption_l_100km",
    "lifetime_avg_electric_consumption_kwh_100km",
    "lifetime_avg_recuperation_kwh_100km", "lifetime_trip_distance_km",
    "lifetime_trip_start_odometer_km", "lifetime_avg_aux_consumption_kwh_100km",
    "lifetime_trip_total_electric_consumption_kwh",
    "lifetime_trip_total_fuel_consumption_l",
    "lifetime_avg_gas_consumption_kg_100km", "lifetime_range_gain_km",
    "lifetime_zero_emission_km",
    # v4.10.0 (Scout #1655 + 9) — the third trip-computer memory, same reasoning
    # as its lifetime_* siblings two lines up: the portal re-sends the whole trip
    # block when it has one, so a poll that omits the block used to blank this to
    # "unknown" between deliveries. It is never per-poll-suppressed, and it is
    # deliberately NOT in MONOTONIC_INCREASING_FIELDS, so if the memory turns out
    # to be resettable a genuine reset still wins here instead of being latched.
    "cyclic_trip_distance_km",
})

# v4.7.11 (#465, toglo) — STATIC master data that ONLY the vw.de channel supplies
# for a portal-primary VW (model / year / colour / engine power / plate / nickname
# / render images). Unlike CARRY_FORWARD_FIELDS these are IMMUTABLE per car, so
# carry them forward INDEFINITELY when a poll omits them — a poll that lacks the
# vw.de supplement (its live reads walled, or the supplementary channel fail-softed
# to None) must never blank the model/colour/renders to "unknown". A fresh TRUTHY
# value always wins (a genuine correction / first fill). The hold triggers on any
# FALSY fresh value (None / "" / {} / []) — not just None — because image_urls
# defaults to {} (models.py __post_init__), so a bare ``is None`` check would miss
# the blanked-dict case. Kept separate from CARRY_FORWARD_FIELDS: the test is
# truthiness, and the carry is unconditional rather than staleness-bounded.
STATIC_MASTER_FIELDS: frozenset[str] = frozenset({
    "model", "model_year", "exterior_color", "engine_power",
    "license_plate", "vehicle_nickname", "image_urls",
})

# #1950 — facts a car has PROVED about itself, as opposed to master data a
# channel supplies. Same carry semantics as STATIC_MASTER_FIELDS (immutable
# per car, truthy wins, a poll that omits it must not blank it) and a
# separate set because the meaning is different: these are not vw.de master
# data, and the #465 test enumerates that set against a vw.de fixture. A
# capability shoehorned in there fails that test for the right reason — the
# set names a source, not just a behaviour.
#
# Deliberately NOT in CARRY_FORWARD_FIELDS, which is staleness-bounded: a
# capability cannot go stale, while a carried VALUE can — that is the trap
# that latched a suppressed 12V SoC at 100 % for good.
CAPABILITY_FIELDS: frozenset[str] = frozenset({
    "safe_state_implemented",
})

# #923 — the parked position belongs in the "old but visible" class too: a
# degraded parkingposition response that omits the coordinates does NOT mean the
# car moved, and blanking them sent the device_tracker to "unknown" mid-outage.
# A parked car is still where it last was, and the poll that brings real
# coordinates back overwrites these immediately.
#
# v2.24.1 — but NOT forever, and not as a bare pair. Held in CARRY_FORWARD_FIELDS
# these were carried with no age attached and across restarts, so a position from
# last week presented exactly like one from a minute ago, and the backend's own
# ``parkingPositionNotAvailable`` was masked rather than surfaced. They are now
# reconciled as one group under a TTL, address and city included: carrying
# coordinates while dropping the address left a half-position that read as a
# parser fault, and the address is the only staleness hint a user actually sees.
POSITION_FIELDS: tuple[str, ...] = (
    "latitude", "longitude", "parking_address", "parking_city",
)

# How long a recorded position may still be shown when the backend stops serving
# one. A parked car really does stay put, so this is generous; it exists to stop
# an indefinitely stale position, not to expire a legitimately parked one.
POSITION_MAX_AGE_S: int = 24 * 3600


def _parse_iso(raw: Any) -> datetime | None:
    """Best-effort ISO-8601 → aware datetime. ``None`` when unparseable."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _as_aware_dt(raw: Any) -> datetime | None:
    """Coerce a capture timestamp to an aware datetime — it may be a ``datetime``
    (BFF / Škoda paths) or an ISO string (EU Data Act portal). ``None`` otherwise."""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    return _parse_iso(raw)


def position_age_seconds(previous: dict[str, Any]) -> float | None:
    """Age of a recorded position, or ``None`` when it cannot be established.

    Prefers the backend's own capture time and falls back to ``last_seen_at``.
    An unknown age is deliberately NOT treated as expired: brands that never
    supply a timestamp would otherwise lose a working position entirely.
    """
    for key in ("position_captured_at", "last_seen_at"):
        # b7 (grounded audit P1-2) — use _as_aware_dt, NOT _parse_iso. Škoda/SEAT/
        # CUPRA set last_seen_at as a datetime object (compute_connection_state) and
        # never set position_captured_at; _parse_iso is string-only, so it returned
        # None for both → age None → the POSITION_MAX_AGE_S expiry was skipped and a
        # stale parked position was carried forward indefinitely for those brands
        # (the correct coercer already exists and is used elsewhere in this module).
        stamp = _as_aware_dt(previous.get(key))
        if stamp is not None:
            return (datetime.now(tz=timezone.utc) - stamp).total_seconds()
    return None


# #1917 — carried values that do not change on their own, so a long carry says
# nothing about them: the tank size, the WLTP rating, the equipment count, and
# the bookkeeping fields. Every other field in CARRY_FORWARD_FIELDS can be
# reported as carried too long. Listed by exclusion on purpose: a field added
# to CARRY_FORWARD_FIELDS later is reported unless someone decides otherwise.
CARRIED_NEVER_TOO_LONG: frozenset[str] = frozenset({
    "fuel_tank_capacity_liters", "range_wltp_km", "equipment_count",
    "last_seen_at", "companion_app_synced_at", "companion_request_state",
})


def carried_too_long(
    vehicle: dict[str, Any], threshold_s: float, now: datetime | None = None,
) -> list[str]:
    """Fields kept from an earlier poll for at least ``threshold_s`` (#1917).

    Sorted data keys from ``field_carried_since`` (set by ``reconcile``),
    without CARRIED_NEVER_TOO_LONG. Nothing changes a value; this only says
    which kept values are old. The age is counted from ``carried_since``, the
    poll in which the value stopped arriving, or from the value's own capture
    time when that is older: the value was at least that old when it stopped
    arriving. A capture time borrowed from a neighbouring entry of a portal
    export (#2096) is not the value's own and is not used, and a capture time
    in the future can never be the older one, so it cannot hide an old value.
    """
    marks = vehicle.get("field_carried_since")
    if not isinstance(marks, dict) or not marks:
        return []
    now = now or datetime.now(tz=timezone.utc)
    stamps = vehicle.get("field_captured_ts")
    stamps = stamps if isinstance(stamps, dict) else {}
    borrowed = vehicle.get("field_captured_inherited")
    borrowed = borrowed if isinstance(borrowed, dict) else {}
    out: list[str] = []
    for key, since in marks.items():
        if key in CARRIED_NEVER_TOO_LONG:
            continue
        anchor = _as_aware_dt(since)
        if anchor is None:
            continue
        own = None if borrowed.get(key) is True else _as_aware_dt(stamps.get(key))
        if own is not None and own < anchor:
            anchor = own
        if (now - anchor).total_seconds() >= threshold_s:
            out.append(key)
    return sorted(out)

# Fields that physically only ever increase. A fresh value below the recorded
# one is a bad reading (the portal occasionally serves a stale / zero odometer)
# — keep the recorded value so the "km" sensor never jumps backwards.
# b7 (grounded audit P1-5, INTERIM) — total_charged_energy_kwh is exposed as a
# TOTAL_INCREASING energy sensor but is summed from a trailing 50-session window
# (skoda.py get_charging_history has no nextCursor paging), so once a car has >50
# lifetime sessions an old session is evicted, the summed "total" DROPS, and HA
# reads the drop as a meter reset → phantom kWh spike in the Energy Dashboard.
# Clamping it here kills the spike (a no-op for cars under 50 sessions, where the
# window IS the true total). STOPGAP, not the real fix: for high-session cars the
# clamped value freezes near its peak rather than tracking a true lifetime total —
# the real fix (page nextCursor to a real cumulative, or import per-session HA
# long-term statistics) is staged pending a live Škoda charging-statistics fixture.
MONOTONIC_INCREASING_FIELDS: tuple[str, ...] = (
    "odometer_km",
    "total_charged_energy_kwh",
)

# #2054 (@zintheweb, T-Cross 1.0 TSI) — odometer jump guard thresholds.
# odometer_km is monotonic-protected, so a spuriously HIGH reading that reaches
# the cache latches forever (every correct lower value is then rejected as "went
# backwards"). The reported car jumped 26374 -> 100663 km inside one 15-min poll
# and stayed there; no channel had any plausibility ceiling. Thresholds favour
# ACCEPTING real data (a false reject only delays one poll and self-corrects; a
# false accept latches permanently) while still catching a sentinel-scale glitch:
#   * BURST — max plausible distance in a single poll. A real single-poll jump is
#     < ~200 km; over a 15-min poll even 50 km reads as ~4800 km/day, so a flat
#     km/day ceiling would false-positive. BURST absorbs that short-window spike.
#   * RATE  — max plausible sustained accumulation per day, to clear a long
#     offline-then-resume gap (a seasonal car offline for months).
#   * ABS   — absolute catastrophic ceiling, used only when the elapsed time
#     cannot be established; no real poll ever adds this many km.
# The three values live in ``_util`` (#2072: the channel merge uses the same
# ceiling and must not import this module).

# Raw portal field name -> the entity attribute it fills, for the contested
# reading resolver below. Deliberately explicit and NUMERIC-only: comparing a
# candidate to the last known value is only meaningful for a quantity that
# moves gradually. Enum fields turn up contested too (charge mode, charge
# state), but "closest to last" is meaningless there and preferring the
# previous one would just freeze the state, so they are left alone.
_CONTESTED_ATTR: dict[str, str] = {
    "battery_state_report.soc": "battery_soc",
    "soc": "battery_soc",
    "settings.target_soc": "target_soc",
    "target_soc": "target_soc",
    "mileage.value": "odometer_km",
    "mileage": "odometer_km",
    "odometer": "odometer_km",
}


# #1195 — the energy-content ratio (battery_available_kwh / battery_cap_kwh) is a
# DIRECT physical measurement of the pack charge. Across the whole diagnostics
# archive it tracks battery_soc to ~1 % (p50) / 4.3 % (p75); a gap this large
# (>= 15 %) only ever appeared on the one car whose SoC latched stale-high, so it
# is a safe, evidence-grounded threshold for "the SoC reading is wrong, trust the
# measurement". Below it, normal cars are never touched. (Behavioural signals —
# GPS, time-of-day, "charges at home" — were considered and rejected: they are
# proxies that would be strictly worse than this direct measurement, and add
# state, privacy exposure and failure modes for no gain.)
_SOC_ENERGY_LARGE_GAP = 15.0


def _energy_ratio(fresh: dict[str, Any]) -> float | None:
    """Fresh pack charge as a 0..100 % ratio, or None. Only ``fresh`` values, so a
    carried-forward stale energy reading never drives the choice."""
    avail = fresh.get("battery_available_kwh")
    cap = fresh.get("battery_cap_kwh")
    if (
        isinstance(avail, (int, float)) and not isinstance(avail, bool)
        and isinstance(cap, (int, float)) and not isinstance(cap, bool)
        and cap > 0 and avail >= 0
    ):
        ratio = avail / cap * 100.0
        if 0.0 <= ratio <= 100.0:
            return ratio
    return None


# #2134 — release conditions for the #1195 partial-dataset hold. Without them a
# car whose HV pair stopped arriving was held on the recorded value for good.
#   * MARGIN — how much nearer to the fresh energy ratio one SoC must be than the
#     other before the energy decides (a two-point difference is noise).
#   * MAX_AGE — with no conclusive energy figures, a held value this much older
#     than the leaf, while the car reported an odometer captured after the held
#     value, is released. Only the stamp is compared, not the odometer value.
_SOC_HOLD_RELEASE_MARGIN = 5.0
_SOC_HOLD_MAX_AGE_S = 24 * 3600


def _odometer_jump_note(
    new: Any, old: Any, fresh: dict[str, Any], previous: dict[str, Any],
) -> str | None:
    """The #2054 note when *new* jumps further above the recorded *old* odometer
    than the car can have driven since, or ``None`` when the reading stands.

    One place for the rule, so the guard in ``reconcile`` and the #2134 hold
    release judge a reading the same way.
    """
    if not (
        isinstance(new, (int, float)) and not isinstance(new, bool)
        and isinstance(old, (int, float)) and not isinstance(old, bool)
        and new > old
    ):
        return None
    jump = new - old
    t_old = _as_aware_dt(previous.get("last_seen_at"))
    t_new = _as_aware_dt(fresh.get("last_seen_at"))
    if t_old is not None and t_new is not None and t_new > t_old:
        elapsed_days = (t_new - t_old).total_seconds() / 86400.0
        ceiling = odometer_jump_ceiling_km(elapsed_days)
        if jump > ceiling:
            return (
                f"odometer_km jumped {old}->{new} (+{jump:.0f} km in "
                f"{elapsed_days:.3f} d, ceiling {ceiling:.0f}); kept {old} (#2054)"
            )
        return None
    if jump > ODOMETER_ABS_JUMP_KM:
        return (
            f"odometer_km jumped {old}->{new} (+{jump:.0f} km, no usable "
            f"capture-time delta; absolute ceiling {ODOMETER_ABS_JUMP_KM:.0f}); "
            f"kept {old} (#2054)"
        )
    return None


def _odometer_reading_rejected(
    fresh: dict[str, Any], previous: dict[str, Any],
) -> bool:
    """Whether ``reconcile`` will keep the recorded odometer instead of this
    poll's: a #2054 jump, or a reading below the recorded one (monotonic guard).
    """
    new = fresh.get("odometer_km")
    old = previous.get("odometer_km")
    if _odometer_jump_note(new, old, fresh, previous) is not None:
        return True
    return (
        isinstance(new, (int, float)) and not isinstance(new, bool)
        and isinstance(old, (int, float)) and not isinstance(old, bool)
        and new < old
    )


def _soc_hold_released(
    fresh: dict[str, Any],
    previous: dict[str, Any],
    leaf: float,
    held: float,
) -> tuple[str, bool] | None:
    """Evidence that the leaf-only SoC should replace the held HV value (#2134).

    Returns a short human-readable reason and whether the release ends the
    hold for good, or ``None`` to keep holding. A newer own leaf time proves
    only that this one sample is newer, not that the HV pair stopped, so it
    does not end the hold (#2096). An energy ratio nearer the held value vetoes
    every release (the frozen-leaf case the hold exists for). Unparseable
    stamps are no evidence, and neither is the capture time of an odometer
    reading that ``reconcile`` rejects further down (a #2054 jump or a
    backwards reading): the release runs before those guards, so it asks the
    same rule here.
    """
    ratio = _energy_ratio(fresh)
    if ratio is not None:
        leaf_far = abs(leaf - ratio)
        held_far = abs(held - ratio)
        if leaf_far - held_far >= _SOC_HOLD_RELEASE_MARGIN:
            return None  # veto: the energy agrees with the held value
        if held_far - leaf_far >= _SOC_HOLD_RELEASE_MARGIN:
            return (
                f"energy content {ratio:.1f} % sits nearer the leaf {leaf:g} "
                f"than the held {held:g}",
                True,
            )
    prev_ts = previous.get("field_captured_ts")
    fresh_ts = fresh.get("field_captured_ts")
    if not isinstance(prev_ts, dict) or not isinstance(fresh_ts, dict):
        return None
    held_ts = _as_aware_dt(prev_ts.get("battery_soc"))
    leaf_ts = _as_aware_dt(fresh_ts.get("battery_soc"))
    odo_ts = (
        None if _odometer_reading_rejected(fresh, previous)
        else _as_aware_dt(fresh_ts.get("odometer_km"))
    )
    if held_ts is not None and leaf_ts is not None and odo_ts is not None:
        age = (leaf_ts - held_ts).total_seconds()
        if age >= _SOC_HOLD_MAX_AGE_S and odo_ts > held_ts:
            return (
                f"held value is {age / 3600:.0f} h older than the leaf and the "
                "odometer was captured after it",
                True,
            )
    # #2096 — a leaf with a capture time of its OWN (paired by key) that is
    # newer than the held value is the newer sample. A frozen leaf keeps its
    # old time, so it still loses; a borrowed time is no evidence. Checked
    # after the age release, which ends the hold for good.
    _now = datetime.now(tz=timezone.utc)
    held_own = _soc_own_ts(previous, _now)
    leaf_own = _soc_own_ts(fresh, _now)
    if held_own is not None and leaf_own is not None and leaf_own > held_own:
        return (
            f"the leaf has its own capture time {leaf_own.isoformat()}, after "
            f"the held value's {held_own.isoformat()}",
            False,
        )
    return None


def _soc_own_ts(snapshot: dict[str, Any], now: datetime) -> datetime | None:
    """The SoC's own capture time, or None when it is no evidence (#2096).

    The parser marks an own time with False, and a time from a key pair with
    ``battery_soc_ts_paired``. Only a paired time counts: another own stamp
    can belong to a frozen leaf (#1195). A snapshot without the marks (an
    older version, another channel) gives no evidence, and neither does a time
    later than ``now`` plus ``SOC_TS_FUTURE_MARGIN_S``.
    """
    if snapshot.get("battery_soc_ts_paired") is not True:
        return None
    ts = snapshot.get("field_captured_ts")
    inherited = snapshot.get("field_captured_inherited")
    if not isinstance(ts, dict) or not isinstance(inherited, dict):
        return None
    if inherited.get("battery_soc") is not False:
        return None
    at = _as_aware_dt(ts.get("battery_soc"))
    if at is None or (at - now).total_seconds() > SOC_TS_FUTURE_MARGIN_S:
        return None
    return at


def _climate_own_ts(snapshot: dict[str, Any], now: datetime) -> datetime | None:
    """The climate state's own capture time, or None when it is no evidence (#1881).

    The portal mapper marks an own time with False in ``field_captured_inherited``
    and leaves a borrowed one unmarked. A snapshot without the mark (an older
    version, another channel) gives no evidence, and neither does a time later
    than ``now`` plus ``SOC_TS_FUTURE_MARGIN_S``.
    """
    ts = snapshot.get("field_captured_ts")
    inherited = snapshot.get("field_captured_inherited")
    if not isinstance(ts, dict) or not isinstance(inherited, dict):
        return None
    if inherited.get("climatisation_state") is not False:
        return None
    at = _as_aware_dt(ts.get("climatisation_state"))
    if at is None or (at - now).total_seconds() > SOC_TS_FUTURE_MARGIN_S:
        return None
    return at


def _soc_older_than_recorded(
    fresh: dict[str, Any], previous: dict[str, Any], now: datetime,
) -> bool:
    """Whether the fresh SoC is a sample older than the recorded one (#2096).

    Only own capture times count. The portal sometimes delivers an older
    snapshot, so a time can step back from one export to the next.
    """
    then = _soc_own_ts(previous, now)
    sample = _soc_own_ts(fresh, now)
    return then is not None and sample is not None and sample < then


_SOC_PROVENANCE_MAPS: tuple[str, ...] = (
    "field_captured_ts", "field_source_leaf", "field_captured_inherited",
)


def _restore_provenance(
    merged: dict[str, Any],
    previous: dict[str, Any],
    field: str,
    maps: tuple[str, ...] = _SOC_PROVENANCE_MAPS,
) -> None:
    """Give a recorded value kept in place of a fresh one its own entries in
    *maps*: by default its capture time, leaf and borrowed-time mark (#2134 for
    ``battery_soc``).

    ``merged`` starts as a shallow copy of ``fresh``, so its nested maps are
    copied before writing. A recorded value without a stamp must not wear the
    fresh reading's stamp, so that one is dropped.
    """
    for key in maps:
        mine = merged.get(key)
        if not isinstance(mine, dict):
            mine = {}
        mine = dict(mine)
        theirs = previous.get(key)
        if isinstance(theirs, dict) and field in theirs:
            mine[field] = theirs[field]
        else:
            mine.pop(field, None)
        if mine or key in merged:
            merged[key] = mine


def _restore_last_seen_owner(
    merged: dict[str, Any], previous: dict[str, Any],
) -> None:
    """#1917 — a carried or kept ``last_seen_at`` keeps its recorded owner,
    but only when that channel answered in this poll.

    The owner tells the stale verdict whether the clock is live or a batch
    date. It also counts for the connectivity status
    (``_compute_channel_status`` counts ``field_sources`` entries), so an owner
    that sent nothing in this poll must not be written back: it would show a
    silent channel as active. Same rule as ``_keep_recorded_provenance``. When
    the recorded owner did not answer, the entry is removed rather than left
    with the fresh poll's owner, which describes a different value; the stale
    verdict then falls back to the contributor set, as before #1917's change.
    """
    owners = previous.get("field_sources")
    owner = owners.get("last_seen_at") if isinstance(owners, dict) else None
    channel = merged.get("source_channel")
    answered = set(channel.split("+")) if isinstance(channel, str) else set()
    mine = merged.get("field_sources")
    mine = dict(mine) if isinstance(mine, dict) else {}
    if isinstance(owner, str) and owner in answered:
        mine["last_seen_at"] = owner
    else:
        mine.pop("last_seen_at", None)
    if mine or "field_sources" in merged:
        merged["field_sources"] = mine


# #1881 — what the portal fills beside the climate state and what is kept with it.
_CLIMATE_TRAVELLING_FIELDS: tuple[str, ...] = (
    "climatisation_state", "climatisation_active",
    "climate_remaining_time_min", "climatisation_reason",
)


def _restore_soc_provenance(
    merged: dict[str, Any], previous: dict[str, Any]
) -> None:
    """Give a held / carried ``battery_soc`` its own capture time and leaf (#2134),
    and its key-pair mark (#2096)."""
    if previous.get("battery_soc_ts_paired") is True:
        merged["battery_soc_ts_paired"] = True
    else:
        merged.pop("battery_soc_ts_paired", None)
    _restore_provenance(merged, previous, "battery_soc")


def _keep_recorded_provenance(
    merged: dict[str, Any], previous: dict[str, Any], field: str
) -> None:
    """A recorded value kept in place of a rejected reading (the #2054 odometer
    jump guard, the monotonic guard) gets back everything that describes it.

    Its capture time, leaf, borrowed-time mark and ambiguity note come from the
    recorded snapshot; whatever the rejected reading brought is dropped, and an
    entry the recorded value never had stays empty. Its owner comes back too,
    but only when the recorded snapshot names one and that channel answered in
    this poll (it is in ``source_channel``): the connectivity status counts the
    owners as this poll's contributors (coordinator ``_compute_channel_status``),
    so a channel that delivered nothing must not own a field. Otherwise, and
    for a cache without owners, the fresh owner stays rather than leaving a
    value with none. A value the one-time export filled in (#1780) keeps that
    mark, which the import branch dropped on the assumption that the fresh
    reading would win. Found reviewing #2249, where a kept odometer showed the
    capture time of the reading it rejected.
    """
    _restore_provenance(
        merged, previous, field, _SOC_PROVENANCE_MAPS + ("ambiguous_fields",)
    )
    owners = previous.get("field_sources")
    channel = merged.get("source_channel")
    answered = set(channel.split("+")) if isinstance(channel, str) else set()
    if (
        isinstance(owners, dict)
        and field in owners
        and owners[field] in answered
    ):
        mine = merged.get("field_sources")
        mine = dict(mine) if isinstance(mine, dict) else {}
        mine[field] = owners[field]
        merged["field_sources"] = mine
    marked = previous.get("field_imported_from_export")
    if isinstance(marked, list) and field in marked:
        kept = merged.get("field_imported_from_export")
        kept = list(kept) if isinstance(kept, list) else []
        if field not in kept:
            kept.append(field)
        merged["field_imported_from_export"] = kept


def _drop_soc_ambiguity(merged: dict[str, Any]) -> None:
    """Remove this poll's ``ambiguous_fields`` entry for a recorded SoC (#2096)."""
    amb = merged.get("ambiguous_fields")
    if isinstance(amb, dict) and "battery_soc" in amb:
        amb = dict(amb)
        amb.pop("battery_soc", None)
        merged["ambiguous_fields"] = amb


def _energy_reading_moved(fresh: dict[str, Any], previous: dict[str, Any]) -> bool:
    """Whether the pack-energy figures differ from the previous poll's (#2096).

    A flat portal delivery carries no usable capture time for the two energy
    values, so the one sign that they are live is that they change from one poll
    to the next. It is a weak sign: a change says the figure is new to us, not
    when the car measured it. No figures in the previous poll means there is
    nothing to compare with, and that is not evidence of movement.
    """
    then = _energy_ratio(previous)
    now = _energy_ratio(fresh)
    return then is not None and now is not None and now != then


def _resolve_contested_soc(
    numeric: list[float],
    old_val: float,
    fresh: dict[str, Any],
    previous: dict[str, Any],
) -> float:
    """Pick the correct value among contested SoC candidates (#1195, Fishermanjb).

    "Closest to the last-known value" LATCHES on a stale reading, so we break the
    tie with the energy-content ratio — a direct, stateless measurement of the
    pack charge that the archive shows tracks SoC to ~1 %:

    1. **Large disagreement → trust energy.** When the stale anchor disagrees with
       the fresh energy ratio by >= _SOC_ENERGY_LARGE_GAP the SoC is wrong (driven
       down, or the portal shipping a stale value) → take the candidate nearest the
       energy ratio. (The earlier "plugged + not-moved → prefer the higher" step
       was a regression: a car driven down then parked-and-plugged also matched it,
       so it wrongly latched the high stale value — Fishermanjb 94 while really ~73.)
    2. **Actively charging → SoC can only rise** → the higher candidate is real.
    3. **Energy ratio picks the nearest** on a small, clearly-discriminating gap.
    4. **Odometer advanced** → drop a candidate still equal to the frozen value.
    5. Otherwise closest-to-last (unchanged).
    """
    ratio = _energy_ratio(fresh)
    # 1) energy anchor, large gap → the stale SoC is wrong; trust the measurement.
    if ratio is not None and abs(old_val - ratio) >= _SOC_ENERGY_LARGE_GAP:
        return min(numeric, key=lambda v: abs(v - ratio))
    # 2) actively charging → SoC only rises → the higher candidate is the fresh one.
    if fresh.get("is_charging") is True and max(numeric) > old_val:
        return max(numeric)
    # 3) energy ratio picks the nearest candidate when it clearly favours one.
    if ratio is not None:
        by_ratio = min(numeric, key=lambda v: abs(v - ratio))
        others = [v for v in numeric if v != by_ratio]
        if others and all(abs(by_ratio - ratio) < abs(o - ratio) for o in others):
            return by_ratio
    # 4) the car moved (odometer advanced) → a candidate still equal to the frozen
    #    last value is stale; drop it and choose from the rest.
    prev_odo = previous.get("odometer_km")
    fresh_odo = fresh.get("odometer_km")
    if (
        isinstance(prev_odo, (int, float)) and not isinstance(prev_odo, bool)
        and isinstance(fresh_odo, (int, float)) and not isinstance(fresh_odo, bool)
        and fresh_odo > prev_odo
    ):
        non_frozen = [v for v in numeric if v != old_val]
        if non_frozen and len(non_frozen) < len(numeric):
            return min(non_frozen, key=lambda v: abs(v - old_val))
    # 5) unchanged: closest to the last-known value.
    return min(numeric, key=lambda v: abs(v - old_val))


def _heal_cached_sentinels(previous: dict[str, Any]) -> dict[str, Any]:
    """Purge a poisoned sentinel from a restored snapshot so it neither carries
    forward nor blocks a fresh reading (#1122).

    A pre-fix cache can hold an implausible odometer (``429_496_729`` km, the
    uint32/10 "no value" sentinel) written before ``drop_odometer_sentinel``
    existed. Left in ``previous`` it does DOUBLE damage in :func:`reconcile`: it
    is carried forward whenever a poll drops the sentinel to ``None`` (endlessly
    resurrecting itself), AND — because ``odometer_km`` is monotonic-increasing —
    it out-ranks the real low reading (``1_794 < 429_496_729`` → "went backwards,
    kept old"), actively blocking the true value from ever landing. Dropping it
    here lets the cache self-heal on the next poll, on ANY channel. Returns a
    shallow copy only when something was purged, else the original untouched.
    """
    odo = previous.get("odometer_km")
    if odo is not None and drop_odometer_sentinel(odo) is None:
        previous = dict(previous)
        previous.pop("odometer_km", None)

    # #1316 — a pre-fix cache can hold a PHANTOM electric_range_km on a pure
    # combustion car (a diesel/CNG the old mapper mislabelled hybrid). Once the
    # fixed mapper resolves the car as combustion-only, ``has_battery`` goes False,
    # but electric_range_km is a CARRY_FORWARD field: the fresh poll now yields
    # None, so :func:`reconcile` would re-latch the cached phantom forever, leaving
    # a self-contradictory snapshot (no battery, yet an electric range) that keeps
    # the stale sensor fed and shows in diagnostics. That contradiction — an
    # electric range with no battery on a combustion car — only ever arises from the
    # bug, so drop it here (and total_range_km when it merely duplicates range_km).
    # A genuine EV/PHEV cache keeps has_battery True, so this never touches a real
    # electric range.
    if (previous.get("electric_range_km") is not None
            and not previous.get("has_battery")
            and not previous.get("is_electric")
            and not previous.get("is_hybrid")
            and previous.get("has_combustion")):
        previous = dict(previous)
        previous.pop("electric_range_km", None)
        if previous.get("total_range_km") == previous.get("range_km"):
            previous.pop("total_range_km", None)
    return previous


#: The portal leaf the field catalogue calls ``cruising_range_combined``: the
#: electric and the combustion range added together (#1970).
_COMBINED_RANGE_LEAF = "153e8c40-4c6c-3c17-a11b-0ecc35d55b81"


def _heal_cached_combined_range(
    previous: dict[str, Any], fresh: dict[str, Any],
) -> dict[str, Any]:
    """Drop a stored electric range that is really the combined range (#1970).

    Before 5.4.0 the portal mapper put a plug-in hybrid's combined range on
    ``electric_range_km`` (@martinbos, Audi Q3: 150 km against a real 34).
    5.4.0 stopped writing it, but the field is a carry-forward field, so every
    poll's ``None`` brings the stored value back and the persisted snapshot
    keeps it for good. The #1316 heal does not reach it, because it only fires
    on a car without a battery.

    Nothing is dropped unless this poll's headline range came from the
    combined leaf on a car that reports fuel (the shape in which the mapper
    withholds the combined figure), no other channel can have delivered the
    value (its owner is the portal, or, once carry-forward has dropped the
    owner, the portal is the only channel the car reads), and no export import
    filled it in (#1780 carries those forward on purpose). An electric range
    this poll did bring wins over the stored one anyway.

    Then the leaf decides. Since this version the mapper names the leaf of the
    electric range and :func:`reconcile` carries the name along with a carried
    value. A value named after a real electric leaf is kept. A value named
    after the combined leaf itself is dropped: a delivery without a fuel level
    lets the mapper write the combined figure there, because its fuel guard
    reads that one delivery only, and the name then records the phantom's
    source. A value without a name was stored by 5.4.0 or earlier:

    * kept when it also sits on an engine's own range field: at fuel reserve
      the combustion range can read 0, a real electric range then equals the
      combined one, and the poll that split the range by engine stored it
      there too, which the phantom never came with;
    * if the portal delivered it in the last poll, dropped only when it equals
      that poll's ``range_km`` and that came from the combined leaf: the
      phantom was read from the same leaf in the same poll. 5.4.0 never
      delivered the combined figure in a poll that reported fuel, and a match
      with a LATER poll's combined range is a coincidence, not proof. A snapshot
      from before 5.1.0 names no leaf at all, so its phantom survives one
      poll and goes with the next under the rule below;
    * dropped when no channel owns it, because it was carried. Up to 5.4.0 the
      only value the portal put there without a real electric leaf behind it
      was the combined figure. This is where the heal can be wrong, in two
      narrow cases: a real electric range that 5.4.0 carried over a poll
      without one, dropped at the first poll of this version; and a value
      from a channel the car no longer reads, once the portal is the only one
      left. Either comes back with the next poll that delivers a real value.

    Returns a shallow copy only when the value is dropped.
    """
    from ._channel_merge import _BATCH_SOURCES  # noqa: PLC0415

    cached = previous.get("electric_range_km")
    if cached is None:
        return previous
    if fresh.get("fuel_level") is None:
        return previous
    fresh_leaves = fresh.get("field_source_leaf")
    if (not isinstance(fresh_leaves, dict)
            or fresh_leaves.get("range_km") != _COMBINED_RANGE_LEAF):
        return previous
    imported = previous.get("field_imported_from_export")
    if isinstance(imported, list) and "electric_range_km" in imported:
        return previous
    owners = previous.get("field_sources")
    owner = owners.get("electric_range_km") if isinstance(owners, dict) else None
    if owner is None:
        armed = previous.get("channel_status")
        if (not isinstance(armed, dict) or not armed
                or not set(armed) <= _BATCH_SOURCES):
            return previous
    elif owner not in _BATCH_SOURCES:
        return previous
    prev_leaves = previous.get("field_source_leaf")
    if not isinstance(prev_leaves, dict):
        prev_leaves = {}
    named = prev_leaves.get("electric_range_km")
    if named == _COMBINED_RANGE_LEAF:
        # A delivery without a fuel level stores the combined figure under the
        # combined leaf's own name (the mapper's fuel guard cannot fire there).
        # That name is the phantom's source, not proof of an electric range.
        previous = dict(previous)
        previous.pop("electric_range_km", None)
        return previous
    if named is not None:
        return previous
    if cached in (previous.get("secondary_engine_range_km"),
                  previous.get("combustion_range_km")):
        return previous
    if owner is not None and (
        prev_leaves.get("range_km") != _COMBINED_RANGE_LEAF
        or cached != previous.get("range_km")
    ):
        return previous
    previous = dict(previous)
    previous.pop("electric_range_km", None)
    return previous


def _carry_electric_range_leaf(
    merged: dict[str, Any], fresh: dict[str, Any], previous: dict[str, Any],
) -> None:
    """Keep the leaf name with a carried ``electric_range_km`` (#1970), in place.

    ``merged`` starts as the fresh poll, so a value carried from ``previous``
    arrives without its ``field_source_leaf`` entry. For this one field the
    name is evidence: :func:`_heal_cached_combined_range` keeps a named value
    and treats an unnamed one as stored by 5.4.0 or earlier. Without the name
    travelling along, a real electric range would count as old after one poll
    that lacked it. The fresh poll's map is copied, never modified.
    """
    if fresh.get("electric_range_km") is not None:
        return
    if merged.get("electric_range_km") is None:
        return
    prev_leaves = previous.get("field_source_leaf")
    leaf = (prev_leaves.get("electric_range_km")
            if isinstance(prev_leaves, dict) else None)
    if not isinstance(leaf, str) or not leaf:
        return
    leaves = merged.get("field_source_leaf")
    leaves = dict(leaves) if isinstance(leaves, dict) else {}
    leaves["electric_range_km"] = leaf
    merged["field_source_leaf"] = leaves


# Per-field provenance maps that name a field by key. A value removed by
# strip_held must not leave its owner, capture time or leaf behind, or a later
# reader would date or attribute a field that no longer has a value.
_PROVENANCE_MAPS: tuple[str, ...] = (
    "field_sources", "field_captured_ts", "field_source_leaf", "ambiguous_fields",
    "field_carried_since",
    "field_captured_inherited",
)


def strip_held(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Return *snapshot* without any value owned by a held push source.

    A held source (see ``_HELD_PUSH_SOURCES``) delivers a value when an event
    happens to arrive and reaches the car through a hand-set link, so the
    value can be days old and is not a read of this car. Kept in the cached
    snapshot it would be carried forward, anchor the SoC hold, serve as a
    comparison value and count as drivetrain evidence on every later poll.
    Removing it here keeps it out of all of those at once.

    Pure: the input and its nested maps are never modified. When nothing is
    owned by a held source the very same object is returned.
    """
    from ._channel_merge import is_held_source  # noqa: PLC0415

    owners = snapshot.get("field_sources")
    if not isinstance(owners, dict):
        return snapshot
    held = [k for k, src in owners.items() if is_held_source(src)]
    if not held:
        return snapshot
    return _drop_fields(snapshot, held)


def _drop_fields(snapshot: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    """Copy of *snapshot* with *keys* emptied and their provenance removed.

    The held source's token leaves ``source_channel`` once no field is owned by
    a held source any more. Pure: the input and its nested maps are untouched.
    """
    from ._channel_merge import (  # noqa: PLC0415
        _HELD_PUSH_SOURCES,
        is_held_source,
    )

    out = dict(snapshot)
    for key in keys:
        out[key] = None
    for map_name in _PROVENANCE_MAPS:
        mapping = out.get(map_name)
        if isinstance(mapping, dict):
            out[map_name] = {k: v for k, v in mapping.items() if k not in keys}
    owners = out.get("field_sources")
    still_held = isinstance(owners, dict) and any(
        is_held_source(src) for src in owners.values()
    )
    channel = out.get("source_channel")
    if isinstance(channel, str) and not still_held:
        kept = [t for t in channel.split("+") if t and t not in _HELD_PUSH_SOURCES]
        out["source_channel"] = "+".join(kept) or None
    return out


def _held_newer_than_recorded(
    field: str, fresh: dict[str, Any], previous: dict[str, Any],
) -> bool:
    """The merge's age gate for a held value, applied across two polls.

    Same evidence as inside one poll: the field is one where a held value may
    displace a batch value at all, the recorded value is the batch's and still
    carries its own capture time, and the held reading is newer by the margin.
    Anything less is no evidence, and the recorded value stands.
    """
    from ._channel_merge import (  # noqa: PLC0415
        _BATCH_SOURCES,
        _HELD_FRESHNESS_MARGIN_S,
        _HELD_SUPERSEDE_FIELDS,
        _parse_ts,
    )

    # An owner entry without a value has nothing to win with.
    if field not in _HELD_SUPERSEDE_FIELDS or fresh.get(field) is None:
        return False
    # Every map is checked for its type: these come from the cache on disk as
    # well, and a damaged one must read as "no evidence", never raise.
    owners = previous.get("field_sources")
    owner = owners.get(field) if isinstance(owners, dict) else None
    if not isinstance(owner, str) or owner not in _BATCH_SOURCES:
        return False
    held_stamps = fresh.get("field_captured_ts")
    recorded_stamps = previous.get("field_captured_ts")
    if not isinstance(held_stamps, dict) or not isinstance(recorded_stamps, dict):
        return False
    held_ts = _parse_ts(held_stamps.get(field))
    recorded_ts = _parse_ts(recorded_stamps.get(field))
    if held_ts is None or recorded_ts is None:
        return False
    return (held_ts - recorded_ts).total_seconds() >= _HELD_FRESHNESS_MARGIN_S


def _yield_held_to_recorded(
    fresh: dict[str, Any], previous: dict[str, Any],
) -> dict[str, Any]:
    """Take a held value back out of *fresh* where a recorded one would stand.

    A held push source only fills a field this car's own channels have nothing
    for. The channel merge sees one poll, so a poll that merely omits a field
    looks like a gap to it, and the held reading (up to its whole hold time
    old) would take the place of the recorded value that carry-forward keeps.
    The sensor would then jump to the dongle's value and back with every
    partial poll, and the recorded value would be lost for good.

    So a held value yields wherever ``previous`` (already free of held values)
    still has one for a carry-forward field, unless the age gate says the held
    reading is the newer one. Returns the very same object when nothing yields.

    The line this draws: linking never changes a value that would be shown
    without the link, it only fills what would otherwise be empty. That is why
    a field outside ``CARRY_FORWARD_FIELDS`` (of the four a held source can
    own, only ``voltage_12v``) does not yield: a poll that omits it shows
    nothing without the link, so the held reading fills a real gap there.

    A value a one-time export filled in (#1780, ``field_imported_from_export``)
    is carried forward too, whatever the field, and it stands without the age
    gate. The carry-forward of those reads "the fresh poll has a value" as a
    live reading and drops the import mark for good; a held value is not that
    reading. Let through, it would show for its hold time and then leave the
    field empty where the import alone had kept it filled, and an export
    cannot be fetched a second time.
    """
    from ._channel_merge import is_held_source  # noqa: PLC0415

    owners = fresh.get("field_sources")
    if not isinstance(owners, dict):
        return fresh
    marked = previous.get("field_imported_from_export")
    imported = (
        {key for key in marked if isinstance(key, str)}
        if isinstance(marked, list) else set()
    )
    yielding = [
        key for key, src in owners.items()
        if is_held_source(src)
        and previous.get(key) is not None
        and (
            key in imported
            or (
                key in CARRY_FORWARD_FIELDS
                and not _held_newer_than_recorded(key, fresh, previous)
            )
        )
    ]
    if not yielding:
        return fresh
    return _drop_fields(fresh, yielding)


def strip_runtime(data: dict[str, Any]) -> dict[str, Any]:
    """Drop runtime-only keys (``_client``, ``_poll_failed``, ``_restored``, …)
    so the snapshot is JSON-serialisable for the on-disk store."""
    return {k: v for k, v in data.items() if not str(k).startswith("_")}


def reconcile(
    previous: dict[str, Any] | None,
    fresh: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Merge a fresh poll over the last-known-good snapshot.

    * carry a recorded value forward when the fresh poll omitted it (``None``);
    * reject a monotonic field that went backwards (keep the recorded value).

    Returns ``(merged, notes)`` where ``notes`` are human-readable discrepancy
    lines for debug logging. A falsy ``previous`` returns ``fresh`` untouched.
    """
    if not previous:
        # #1231 — apply the climate idle-gate on the first poll too (no cache to
        # reconcile against; the gate depends only on this poll's own final state).
        # Only build a copy when it actually fires, so the "returns fresh untouched"
        # contract (v2.15.0b13) still holds for every other first poll.
        if (
            fresh.get("climatisation_active") is False
            and fresh.get("climate_remaining_time_min")
        ):
            return {**fresh, "climate_remaining_time_min": 0}, []
        return fresh, []
    # #1122 — a snapshot poisoned with a pre-fix odometer sentinel must not
    # resurrect itself (carry-forward) or block the real reading (monotonic).
    previous = _heal_cached_sentinels(previous)
    # A held push value must not outlive the poll that delivered it: stripped
    # here, it is neither carried forward nor an anchor or comparison value
    # for any rule below.
    previous = strip_held(previous)
    # And a held value this poll brought yields to a recorded one (see the
    # helper). ``fresh`` is rebound so every rule below reads the same picture.
    fresh = _yield_held_to_recorded(fresh, previous)
    # #1970 — a plug-in's stored combined range must not ride carry-forward
    # back onto the electric range. Needs the final ``fresh``, so it runs here.
    previous = _heal_cached_combined_range(previous, fresh)
    merged = dict(fresh)
    notes: list[str] = []
    for field in CARRY_FORWARD_FIELDS:
        if merged.get(field) is None and previous.get(field) is not None:
            merged[field] = previous[field]
            if field == "last_seen_at":
                # #1917 — the owner is the evidence for "live or batch clock"
                # and travels with the value, not with the poll.
                _restore_last_seen_owner(merged, previous)
    # #1970 — the electric range's leaf name is the heal's evidence; it
    # travels with a carried value.
    _carry_electric_range_leaf(merged, fresh, previous)
    # #465 — immutable vw.de master data: hold the last-known value when the fresh
    # poll's value is FALSY (None / "" / {} / []) but a truthy one was recorded. A
    # fresh truthy value always wins. Truthiness (not ``is None``) is deliberate so
    # a blanked image_urls == {} is held, not published as "no renders".
    for field in STATIC_MASTER_FIELDS | CAPABILITY_FIELDS:
        if not merged.get(field) and previous.get(field):
            merged[field] = previous[field]
    # #1780 — values a one-time export filled in (and marked) are carried forward
    # like CARRY_FORWARD_FIELDS, including the volatile/security fields (doors,
    # windows, locks) deliberately kept out of that set. The owner's call: a
    # one-time snapshot kept visible with its honest capture time beats blanking
    # it every poll on a car whose live feed never delivers these. The live
    # detector is the FRESH poll, NOT ``merged`` — the loops above may already
    # have carried a value from ``previous`` for a field that is ALSO a
    # CARRY_FORWARD_FIELD, and that is not a live reading. A non-None fresh value
    # is a real reading: it wins and permanently drops that key's mark, so the
    # field returns to the fresh-or-unknown rule from then on.
    imported = previous.get("field_imported_from_export")
    if isinstance(imported, list) and imported:
        still_imported: list[str] = []
        carried_src = dict(merged.get("field_sources") or {})
        carried_ts = dict(merged.get("field_captured_ts") or {})
        carried_inh = dict(merged.get("field_captured_inherited") or {})
        changed_src = False
        changed_ts = False
        changed_inh = False
        for key in imported:
            if fresh.get(key) is not None:
                continue  # feed delivered it live this poll — mark dropped
            if previous.get(key) is None:
                continue
            merged[key] = previous[key]
            prev_src = previous.get("field_sources")
            if (isinstance(prev_src, dict) and key in prev_src
                    and key not in carried_src):
                carried_src[key] = prev_src[key]
                changed_src = True
            prev_ts = previous.get("field_captured_ts")
            if (isinstance(prev_ts, dict) and key in prev_ts
                    and key not in carried_ts):
                carried_ts[key] = prev_ts[key]
                changed_ts = True
                prev_inh = previous.get("field_captured_inherited")
                # #2096 — False (an own time) is a mark too
                if (isinstance(prev_inh, dict)
                        and isinstance(prev_inh.get(key), bool)
                        and key not in carried_inh):
                    carried_inh[key] = prev_inh[key]
                    changed_inh = True
            still_imported.append(key)
        if changed_src:
            merged["field_sources"] = carried_src
        if changed_ts:
            merged["field_captured_ts"] = carried_ts
        if changed_inh:
            merged["field_captured_inherited"] = carried_inh
        if still_imported:
            merged["field_imported_from_export"] = still_imported
        else:
            merged.pop("field_imported_from_export", None)
    # #1950 (@Adcad1970) — finalise "all closures secured" now that the carried
    # capability is in hand. The mapper cannot do this: it is handed a fresh
    # VehicleData and sees one delivery, so it only knows whether a safe(2)
    # arrived in THIS one.
    #
    # The rule the mapper's own comment states is "a 2 proves the car implements
    # the field, and from then on a 3 beside it is a real unsafe". The
    # implementation scoped "from then on" to the same delivery. The reporter's
    # car does send the 2 — his sensor reached ``on`` — so every delivery with the
    # doors unlocked or open lost the proof and published unknown where off was
    # the honest answer, for hours at a time on a security-facing entity.
    #
    # Only the NEGATIVE verdict is reached here, and only from a positive
    # observation: this delivery carried door safe_state readings and none was a
    # 2. Absence still says nothing — a car that has never sent a 2 keeps its
    # None and no entity appears, which is the measured behaviour that #1739 and
    # the 4442-payload survey established and this does not touch.
    if (
        merged.get("closures_secured") is None
        and merged.get("safe_state_implemented")
        and merged.get("safe_state_all_unsafe")
    ):
        merged["closures_secured"] = False
    # #1195 partial-dataset SoC guard. The reliable live SoC is the single-
    # occurrence VALID ``battery_level_HV`` pair; a poll that OMITS it carries
    # only the ``battery_state_report.soc`` leaf, which VW stamps with a fresh-
    # looking capture time even when it is the frozen value from the last stop-
    # charging report. So on a car that normally reports HV, a leaf-only poll
    # would publish that stale leaf as a phantom SoC up/down while parked
    # (soulriding's CUPRA Born datasets 11/13/14; Arno-MA-73's 35-field poll #465).
    # When the recorded SoC came from HV and this poll's SoC is leaf-only, treat
    # the leaf as unreliable and hold the recorded value — exactly like an omitted
    # field. Inert for cars that never ship the HV pair (their SoC always reads as
    # leaf-only, so the recorded provenance is never HV and this never fires).
    # #1231 (Ra72xx): on a MULTI-channel car (e.g. vw.de PRIMARY + EU Data Act
    # supplementary) the channel merge can split provenance — ``battery_soc`` is
    # handed to the LIVE channel (website_authproxy) by the live-supersede pass,
    # while ``battery_soc_from_hv`` stays owned by the eu_data_act batch feed
    # (leaf-only → False). A live channel's SoC is an on-demand read and IS
    # reliable, so the leaf-only hold below must NOT fire for it — otherwise it
    # latches the fresh live value to EU-DA's ~15-min cadence (the SoC "bounces to
    # 55 when reality is 54" / lags symptom). Only hold when the fresh SoC itself
    # came from the batch feed, or when its source is unknown — the single-channel
    # EU-DA case this guard was written for (field_sources['battery_soc'] ==
    # 'eu_data_act'), which stays fully covered.
    from ._channel_merge import (  # noqa: PLC0415
        _BATCH_SOURCES,
        is_held_source,
        never_counts_as_live,
    )
    _fresh_soc_src = (fresh.get("field_sources") or {}).get("battery_soc")
    # A held push value is neither batch nor live: "not batch, so live" would
    # exempt a dongle reading that can be days old from the checks below. The
    # same goes for a gap-fill-only source (Tibber), which has no capture stamp.
    # ``_fresh_soc_is_held`` stays held-only: the dongle rules further down.
    _fresh_soc_is_held = is_held_source(_fresh_soc_src)
    _fresh_soc_is_live = (
        _fresh_soc_src is not None
        and _fresh_soc_src not in _BATCH_SOURCES
        and not never_counts_as_live(_fresh_soc_src)
    )
    _fresh_from_hv = merged.get("battery_soc_from_hv")
    _prev_from_hv = previous.get("battery_soc_from_hv")
    # #2096 — ``battery_soc_from_hv`` says that the export carried a VALID HV
    # pair, also when a newer paired leaf gave the value; which leaf gave it is
    # in ``field_source_leaf``. So a leaf win beside the pair does not end the
    # #1195 hold for the next leaf-only poll.
    _released = False
    # The recorded value is shown again: this poll's contested candidates
    # are not about it.
    _soc_kept = False
    # Kept because this delivery is an older snapshot (not a #1195 hold).
    _soc_from_older_poll = False
    # A leaf released on a newer own time is a dated sample, like a leaf that
    # beat the VALID pair in the parser (#2096).
    _soc_newer_sample = False
    # A leaf-only poll after a recorded HV value is the #1195 hold case. The
    # hold already keeps the recorded value, and only the hold can release it
    # on the energy figures (#2134). So the older-sample refusal leaves that
    # case to the hold.
    _soc_hold_case = (
        _prev_from_hv is True
        and _fresh_from_hv is False
        and previous.get("battery_soc") is not None
        and not _fresh_soc_is_live
    )
    if (
        not _fresh_soc_is_live
        and not _soc_hold_case
        and merged.get("battery_soc") is not None
        and previous.get("battery_soc") is not None
        and _soc_older_than_recorded(
            fresh, previous, datetime.now(tz=timezone.utc)
        )
    ):
        # #2096 — never replace a sample with an older one. The recorded value
        # keeps its own source flag, so that the flag says where it came from.
        if merged.get("battery_soc") != previous.get("battery_soc"):
            notes.append(
                f"battery_soc {merged.get('battery_soc')} is an older sample than "
                f"the recorded {previous['battery_soc']}; kept the recorded value"
            )
        merged["battery_soc"] = previous["battery_soc"]
        # the kept value gets back its key-pair mark, and with #2252 its own
        # time, leaf, ambiguity note, owner and export mark
        _restore_soc_provenance(merged, previous)
        _keep_recorded_provenance(merged, previous, "battery_soc")
        # the kept value keeps its own HV flag too: a VALID pair in the refused
        # delivery says nothing about the newer recorded value
        if previous.get("battery_soc_from_hv") is None:
            merged.pop("battery_soc_from_hv", None)
        else:
            merged["battery_soc_from_hv"] = previous["battery_soc_from_hv"]
        _soc_kept = True
        _soc_from_older_poll = True
    elif _soc_hold_case:
        # #2134 — the hold used to be permanent: a car whose HV pair stopped
        # arriving kept the recorded value for days, re-stamped with the
        # leaf's capture time. Release on evidence the leaf is the newer truth.
        _leaf_v = merged.get("battery_soc")
        _held_v = previous.get("battery_soc")
        _release: tuple[str, bool] | None = None
        if (
            isinstance(_leaf_v, (int, float)) and not isinstance(_leaf_v, bool)
            and isinstance(_held_v, (int, float)) and not isinstance(_held_v, bool)
        ):
            _release = _soc_hold_released(
                fresh, previous, float(_leaf_v), float(_held_v)
            )
        if _release is not None:
            _release_why, _released = _release
            _soc_newer_sample = not _released
            notes.append(
                f"battery_soc {_leaf_v} from the leaf replaces the held "
                f"{_held_v}: {_release_why} "
                + ("(hold released, #2134)" if _released
                   else "(newer sample; hold kept for the next poll, #2134)")
            )
        else:
            if merged.get("battery_soc") != previous.get("battery_soc"):
                notes.append(
                    f"battery_soc {merged.get('battery_soc')} came from the leaf "
                    f"only (no HV pair this poll); held recorded "
                    f"{previous['battery_soc']} (partial dataset, #1195)"
                )
            merged["battery_soc"] = previous["battery_soc"]
            # the held value keeps its own capture time, leaf and ambiguity,
            # whatever its source (#2096: a newer paired leaf)
            _restore_soc_provenance(merged, previous)
            _drop_soc_ambiguity(merged)
            _soc_kept = True
    elif (
        fresh.get("battery_soc") is None
        and previous.get("battery_soc") is not None
        and merged.get("battery_soc") == previous.get("battery_soc")
    ):
        # carried forward: same rule, the value keeps the time it was captured
        _restore_soc_provenance(merged, previous)
    # Provenance is sticky-True: a car that ever shipped a VALID HV pair reports
    # it normally, so remember that across partial polls (and across the carry-
    # forward above, where the fresh poll had no SoC at all). Only a #2134
    # release on energy or age ends it: the released car follows the leaf from
    # here on. A release on a newer own leaf time does not (#2096). A refused
    # older delivery does not set the flag: its VALID pair would otherwise
    # start the #1195 hold again after a #2134 release (#2096).
    if (_prev_from_hv is True and not _released) or (
        _fresh_from_hv is True and not _soc_from_older_poll
    ):
        merged["battery_soc_from_hv"] = True
    # Position — carried as ONE group and only when the fresh poll has no
    # coordinates at all. Topping a fresh position up with the previous
    # address would pin last week's street name onto this minute's
    # coordinates, which is worse than showing no address.
    if merged.get("latitude") is None and merged.get("longitude") is None:
        age = position_age_seconds(previous)
        # b9 (regression fix) — a parked car really is still where it was, so keep
        # the last-known pin VISIBLE even past the 24h freshness window, but flag it
        # stale so the map / automations can tell a fresh fix from a day-old one.
        # (b7 P1-2 dropped it entirely once the age became computable for the
        # datetime-stamp brands, so a car parked >24h — an airport, a holiday —
        # lost its device_tracker location.)
        for field in (*POSITION_FIELDS, "position_captured_at"):
            if merged.get(field) is None and previous.get(field) is not None:
                merged[field] = previous[field]
        # #923 — only a position that exists can be stale; a car that never
        # recorded one has nothing to flag.
        if (
            age is not None
            and age > POSITION_MAX_AGE_S
            and merged.get("latitude") is not None
            and merged.get("longitude") is not None
        ):
            merged["position_is_stale"] = True
            notes.append(
                f"recorded position is {age / 3600:.0f}h old "
                f"(limit {POSITION_MAX_AGE_S // 3600}h); kept but flagged stale"
            )
    # Contested readings: the export delivered one field twice under a single
    # capture time with different values, so the parser could only pick by
    # position in the array. That is not evidence, and it is what makes a
    # charge level flip between two numbers on a parked car. Here we know the
    # last good value, so we take the candidate closest to it: a real change
    # moves the reading gradually between polls, while the spurious twin sits
    # far away (typically a fixed placeholder that never tracks the car at
    # all). This ONLY runs where the parser already had to guess, so a reading
    # that was never contested is untouched.
    contested = fresh.get("contested_fields") or {}
    soc_was_contested = False
    if isinstance(contested, dict):
        for raw_name, candidates in contested.items():
            attr = _CONTESTED_ATTR.get(raw_name)
            if attr is None or not isinstance(candidates, (list, tuple, set)):
                continue
            old_val = previous.get(attr)
            if not isinstance(old_val, (int, float)) or isinstance(old_val, bool):
                continue
            numeric: list[float] = []
            for c in candidates:
                try:
                    numeric.append(float(c))
                except (TypeError, ValueError):
                    continue
            if len(numeric) < 2:
                continue
            if attr == "battery_soc":
                # #1195 — when this poll's SoC came from the single-occurrence,
                # VALID battery_level_HV pair, it is already authoritative: do NOT
                # let the contested LEAF candidates (which ship the live AND the
                # frozen value under one capture time) override it.
                # soc_was_contested stays False, so the energy-sanity guard below
                # is still reached; it has its own gate for a VALID HV reading
                # (#2096). The car that guard was built on (soc 94 vs 67 %) has
                # no HV pair in its payload (#1195, diagnostic of 2026-08-20).
                # #1231 — likewise skip when the SoC is owned by a LIVE channel
                # (vw.de / MBB / …). contested_fields is written ONLY by the EU-DA
                # batch feed, so on a multi-channel car these candidates are that
                # feed's leaf twins; resolving against them would overwrite a fresh
                # live SoC (handed over by the live-supersede merge) with a batch
                # value — the very clobber this whole family guards against. The
                # energy-sanity guard below is _fresh_soc_is_live-gated too, so a
                # live SoC stands untouched on both branches.
                # #2096 — likewise for a recorded value shown again, and for a
                # poll whose VALID pair lost to a newer paired leaf: that leaf
                # is a dated sample too, and its contest is already void.
                if (
                    merged.get("battery_soc_from_hv") is True
                    or _fresh_soc_is_live
                    or _soc_kept
                    or _soc_newer_sample
                    or fresh.get("battery_soc_ts_paired") is True
                ):
                    continue
                soc_was_contested = True
                # break a stuck-on-stale SoC latch with live evidence (energy-
                # content ratio / the car having moved), not just closest-to-last
                # which freezes on the old value.
                best_val = _resolve_contested_soc(
                    numeric, float(old_val), fresh, previous
                )
            else:
                best_val = min(numeric, key=lambda v: abs(v - float(old_val)))
            current = merged.get(attr)
            if isinstance(current, (int, float)) and not isinstance(current, bool):
                if float(current) != best_val:
                    notes.append(
                        f"{attr} was reported as {sorted(numeric)} under one "
                        f"capture time; kept {best_val} as the one consistent "
                        f"with the last reading {old_val}"
                    )
                    merged[attr] = (
                        int(best_val) if float(old_val).is_integer()
                        and best_val.is_integer() else best_val
                    )

    # #1195 — single-value energy sanity. A battery_soc that was NOT contested this
    # poll but sits a large margin ABOVE the fresh energy anchor on a car that is
    # NOT charging is a stale-stuck reading (Fishermanjb .5: soc 94 while the pack
    # energy is 67.6 %). The archive shows a >= 15 % gap only ever on that one car,
    # never a normal one. Trust the measurement: round() the ratio — it reads
    # ~usable/gross, a few % low, still far closer to reality than the stale value.
    #
    # Gated deliberately:
    #   * directional (soc - energy, not abs) — energy TRAILS soc during a charge,
    #     so a fresh-high soc over a lagging-low energy is the normal charge shape,
    #     NOT a stale reading; only soc ABOVE energy on a settled car is suspect;
    #   * not charging — the same charge-lag guard from the other side; and
    #   * skipped when soc was already contest-resolved above (that path has the
    #     candidate list and its own, richer evidence); and
    #   * skipped when the SoC came from a LIVE channel (#1231 Ra72xx). The energy
    #     anchor is the EU-DA batch feed's HV pack content; on a multi-channel car
    #     battery_soc is vw.de's DISPLAY SoC — a different measurement basis (usable-
    #     vs-gross + the display buffer sit it a few % above the ratio BY DESIGN) and
    #     the batch energy can itself be a frozen stop-charging block, so comparing
    #     the two is apples-to-oranges. A live SoC is a fresh on-demand read and is
    #     never second-guessed here; the single-channel EU-DA case (soc AND energy
    #     from the same feed, ``_fresh_soc_is_live`` False) still fires as before; and
    #   * skipped when the SoC IS a VALID ``battery_level_HV`` reading (#2096,
    #     jneuveglise). His CUPRA Born delivered HV 81 VALID after a night's
    #     charge to a target of 80, next to energy contents of 39.1 / 78.5 kWh
    #     (49.8 %); this guard turned the 81 into 50 on every poll after the
    #     first. Nothing in that flat delivery dates the two energy values, so
    #     nothing says the energy is the newer reading, and the VALID pair is the
    #     one the rest of this function already treats as reliable.
    #       - this poll's own VALID pair: never replaced. The price: a pair that
    #         is itself wrong is no longer corrected on the poll that carries it;
    #       - the recorded VALID reading, shown again because the poll has only
    #         the leaf (held above) or no SoC at all (carried): replaced only
    #         when the energy figures differ from the previous poll's. That is
    #         what this guard did before on every such poll; it is kept for this
    #         one case because nothing else releases a held reading downwards. A
    #         change is the one sign of a live figure a delivery offers, and a
    #         weak one, since it does not date the figure. With unchanged figures
    #         the sensor would flip between the HV value and the ratio with every
    #         delivery that happens to lack the pair.
    #     Both tests read the VALUE, not only the flag. The flag can be True while
    #     the charge level in hand is neither of the two: a level of unknown
    #     provenance next to a True record, or a held value taken back out of the
    #     poll. Those go through the guard as before, and so does every car that
    #     never sent the pair (the car this guard was built on has none in its
    #     payload: Fishermanjb's ID.4, #1195, diagnostic of 2026-08-20). A
    #     dongle-held value is never this poll's pair, whatever the flag says,
    #     and keeps its own handling below.
    #     A paired leaf that beat this poll's VALID pair, or a leaf released
    #     on a newer own time, is a dated sample like the pair, so it stands
    #     the same way; a recorded value counts
    #     on a car that sends the pair (#2096), whatever its source.
    _soc_is_fresh_hv = (
        (_fresh_from_hv is True or _soc_newer_sample)
        and fresh.get("battery_soc") is not None
        and not _fresh_soc_is_held
        and not _soc_kept
    )
    _soc_is_recorded_hv = (
        _prev_from_hv is True
        and not _soc_is_fresh_hv
        and merged.get("battery_soc") == previous.get("battery_soc")
    )
    # #2096 — a value kept against an older snapshot stands: the energy
    # figures come in that same older delivery, so they are no evidence
    # against the newer recorded reading.
    _hv_reading_stands = _soc_is_fresh_hv or _soc_from_older_poll or (
        _soc_is_recorded_hv and not _energy_reading_moved(fresh, previous)
    )
    if not soc_was_contested and not _fresh_soc_is_live and not _hv_reading_stands:
        _soc = merged.get("battery_soc")
        _sr = _energy_ratio(fresh)
        _cs = str(fresh.get("charging_state") or "").strip().upper()
        _charging = fresh.get("is_charging") is True or _cs == "CHARGING"
        if (
            isinstance(_soc, (int, float)) and not isinstance(_soc, bool)
            and _sr is not None and not _charging
            and _soc - _sr >= _SOC_ENERGY_LARGE_GAP
        ):
            if _fresh_soc_is_held:
                # The car's own pack energy contradicts the dongle's reading.
                # The held value is taken out rather than corrected: a derived
                # number must not carry the dongle's name and capture time,
                # and without the link this car shows no state of charge.
                notes.append(
                    f"held battery_soc {_soc} sat >= {_SOC_ENERGY_LARGE_GAP:.0f} "
                    f"above the pack energy ({_sr:.0f}%) on a not-charging car; "
                    "not shown"
                )
                merged = _drop_fields(merged, ["battery_soc"])
            else:
                notes.append(
                    f"battery_soc {_soc} sat >= {_SOC_ENERGY_LARGE_GAP:.0f} above the "
                    f"pack energy ({_sr:.0f}%) on a not-charging car; used the "
                    f"energy-derived {round(_sr)}"
                )
                merged["battery_soc"] = round(_sr)
                # #2096 — a derived number is no dated sample
                merged.pop("battery_soc_ts_paired", None)

    # #2054 — reject an implausible odometer UP-jump BEFORE the monotonic guard
    # below can freeze it forever. INGEST-only: this prevents a new car from
    # latching; it does not heal a cache already stuck high (those users reload
    # the integration once). Thresholds + rationale in the #2054 comment above ``_CONTESTED_ATTR``.
    _odo_old = previous.get("odometer_km")
    _jump_note = _odometer_jump_note(
        merged.get("odometer_km"), _odo_old, fresh, previous
    )
    if _jump_note is not None:
        notes.append(_jump_note)
        merged["odometer_km"] = _odo_old
        # The kept value keeps its own provenance, not that of the
        # reading just rejected (see _keep_recorded_provenance).
        _keep_recorded_provenance(merged, previous, "odometer_km")

    for field in MONOTONIC_INCREASING_FIELDS:
        new = merged.get(field)
        old = previous.get(field)
        if (
            isinstance(new, (int, float))
            and not isinstance(new, bool)
            and isinstance(old, (int, float))
            and not isinstance(old, bool)
            and new < old
        ):
            notes.append(f"{field} went backwards {old}->{new}; kept {old}")
            merged[field] = old
            _keep_recorded_provenance(merged, previous, field)

    # #465 (shaarkys) — last_seen_at is the car's OWN data-capture time; it only
    # moves forward. On the EU Data Act portal that timestamp arrives contested (a
    # fresh block next to a frozen one from an old stop-charging report); a poll
    # that ships only the OLDER stamp must NOT regress the recorded newer
    # last_seen_at, or the staleness repair fires a false "data is N hours old"
    # even though fresher readings are present (shaarkys: a stale 138h-old
    # car_captured_time latched while live values were current). Hold the newer
    # recorded value; a genuinely fresher reading (> recorded) still wins and
    # auto-clears the warning.
    _fresh_seen = _as_aware_dt(merged.get("last_seen_at"))
    _prev_seen = _as_aware_dt(previous.get("last_seen_at"))
    if _fresh_seen is not None and _prev_seen is not None and _fresh_seen < _prev_seen:
        notes.append(
            f"last_seen_at went backwards {previous.get('last_seen_at')} -> "
            f"{merged.get('last_seen_at')}; kept the newer recorded value (#465)"
        )
        merged["last_seen_at"] = previous["last_seen_at"]
        # #1917 — the kept value keeps its owner too.
        _restore_last_seen_owner(merged, previous)

    # #2894 (romainth, ID.4 EU Data Act) — position_captured_at is the parked
    # position's own capture time and only moves forward. The portal can replay an
    # older or cached fix out of order (a block captured 40+ h earlier arriving
    # minutes after a newer one), which walked "Parked since" backwards and could
    # pair this poll's coordinates with a different record's time. A poll whose
    # position is stamped strictly OLDER than the one already held must not replace
    # it: keep the newer fix together with the coordinates that belong to it, so a
    # newer valid position is never silently replaced by an older one. Only an own
    # capture time on both sides counts; a genuinely newer fix (>= recorded) still
    # wins. Mirror of the last_seen_at (#465) and climate (#1881) older-sample
    # guards. A recorded fix without coordinates cannot be kept, so the guard waits
    # for a real pin on both sides.
    _fresh_pos_at = _as_aware_dt(merged.get("position_captured_at"))
    _prev_pos_at = _as_aware_dt(previous.get("position_captured_at"))
    if (
        _fresh_pos_at is not None
        and _prev_pos_at is not None
        and _fresh_pos_at < _prev_pos_at
        and previous.get("latitude") is not None
        and previous.get("longitude") is not None
    ):
        notes.append(
            f"position_captured_at is an older sample "
            f"{merged.get('position_captured_at')} than the recorded "
            f"{previous.get('position_captured_at')}; kept the newer fix (#2894)"
        )
        for field in (*POSITION_FIELDS, "position_captured_at"):
            if previous.get(field) is not None:
                merged[field] = previous[field]

    # #1881 — never replace a climate reading with an older one. Only an own
    # capture time on both sides counts; equal times change nothing (the
    # tie-break is a later part of #1881). The state keeps the fields that
    # travel with it, and this runs before the #1231 gate below so that gate
    # sees the kept state. Which dataset fills climatisation_active and the
    # ETA is not recorded per field, so they are kept with the state: the
    # conservative choice, one consistent reading instead of a mix.
    if merged.get("climatisation_state") is not None and previous.get(
        "climatisation_state"
    ) is not None:
        _now_c = datetime.now(tz=timezone.utc)
        _clim_then = _climate_own_ts(previous, _now_c)
        _clim_new = _climate_own_ts(fresh, _now_c)
        if _clim_then is not None and _clim_new is not None and _clim_new < _clim_then:
            if merged.get("climatisation_state") != previous["climatisation_state"]:
                notes.append(
                    f"climatisation_state {merged.get('climatisation_state')} is an "
                    f"older sample than the recorded {previous['climatisation_state']}; "
                    "kept the recorded reading (#1881)"
                )
            for _cf in _CLIMATE_TRAVELLING_FIELDS:
                if previous.get(_cf) is None:
                    merged.pop(_cf, None)
                else:
                    merged[_cf] = previous[_cf]
            _keep_recorded_provenance(merged, previous, "climatisation_state")
            _keep_recorded_provenance(merged, previous, "climatisation_reason")
    # #1231 (Ra72xx) — climate ETA idle-gate. "Time remaining to target temp" is
    # only meaningful while climatisation is actually running. On a multi-channel
    # car the state is live-superseded to OFF (from a live channel) while the ETA
    # can stay owned by the EU Data Act batch feed, which re-sends the last run's
    # value indefinitely (the #1403 replay family). This runs on the FINAL merged
    # state, so it covers both a single-channel car and the cross-channel case
    # where the state and the ETA come from different channels. Only fires on an
    # explicit OFF (climatisation_active is False), never on unknown (None).
    if (
        merged.get("climatisation_active") is False
        and merged.get("climate_remaining_time_min")
    ):
        notes.append(
            f"climate_remaining_time_min {merged.get('climate_remaining_time_min')} "
            "held over from a finished run while climatisation reads off; zeroed (#1231)"
        )
        merged["climate_remaining_time_min"] = 0
    # Companion nav-read times travel with the values they date: a value carried
    # forward from the snapshot (e.g. restored after a restart) keeps its recorded
    # read time, so it still ages out. Fresh stamps always win, and a stamp is
    # never kept for a value this poll supplied itself.
    prev_stamps = previous.get("companion_nav_read_at") or {}
    if prev_stamps:
        stamps = dict(merged.get("companion_nav_read_at") or {})
        for key, at in prev_stamps.items():
            if key not in stamps and fresh.get(key) is None and merged.get(key) is not None:
                stamps[key] = at
        merged["companion_nav_read_at"] = stamps

    # #2353: a positively identified Citigo-e is battery-only; plain Citigo
    # is not. The official API can put a nickname in the model field, so
    # that source alone is not a reliable identity. Never discard fresh
    # conflicting evidence or infer anything from a default False flag.
    citigo_model = fresh.get("model")
    citigo_fields = (
        "fuel_level", "combustion_range_km",
        "primary_engine_fuel_level_pct", "secondary_engine_fuel_level_pct",
    )
    citigo_owners = fresh.get("field_sources") or {}
    if (
        fresh.get("is_electric") is True
        and isinstance(citigo_model, str)
        and " ".join(citigo_model.casefold().split())
        in {"citigo-e", "citigo-e iv", "citigoe", "citigoe iv"}
        and isinstance(citigo_owners, dict)
        and citigo_owners.get("model") != "skoda_official"
        and not fresh.get("has_combustion")
        and not fresh.get("is_hybrid")
        and all(fresh.get(field) is None for field in citigo_fields)
    ):
        stale_fuel = [field for field in citigo_fields if merged.get(field) is not None]
        if stale_fuel:
            merged = _drop_fields(merged, stale_fuel)
            marked = merged.get("field_imported_from_export")
            if isinstance(marked, list):
                keep = [field for field in marked if field not in stale_fuel]
                if keep:
                    merged["field_imported_from_export"] = keep
                else:
                    merged.pop("field_imported_from_export", None)

    # #1403 — re-derive the drivetrain flags from the evidence that SURVIVED
    # this merge, because the flags themselves do not survive it.
    #
    # CARRY_FORWARD_FIELDS holds battery_soc, electric_range_km, fuel_level and
    # combustion_range_km, but no has_* or is_* flag, and ``merged`` starts as a
    # copy of the FRESH poll. So a car whose charge level was filled in by the
    # one-time-export import kept the reading and lost the flag on the very next
    # poll: measured, reconcile({battery_soc: 31, has_battery: True}, a feed
    # snapshot with no battery fields) returns battery_soc 31 with
    # has_battery FALSE. Since that flag gates every electric entity before the
    # hide-empty gate, the entity appeared on import and vanished within the
    # next quarter hour, with its own value sitting in the snapshot.
    #
    # Derived through the SAME shared rule the channel merge and the import both
    # use, never a second copy of it, and the flags already in the snapshot are
    # passed in as asserted so the call can only ever promote. Only the two
    # has_* flags are written, and only upward: they are what the entity gate
    # reads, and leaving the is_electric / is_hybrid classification to its
    # existing owner means this can never produce a snapshot that claims both.
    #
    # The is_electric / is_hybrid classification is written too, and safely: the
    # flags in ``merged`` come from the FRESH poll alone (none of them is a
    # carry-forward field), so there is no stale True to contradict, and the
    # rule returns the two as mutually exclusive, so at most one of them is
    # ever promoted by a single call. Without this a plug-in hybrid kept its
    # readings and lost the word "hybrid" on every poll that omitted the flags.
    from ._channel_merge import (  # noqa: PLC0415
        drivetrain_from_evidence,
        held_blind_getter,
    )

    # A value this poll took from a held push source is not drivetrain
    # evidence: the rule only promotes, so one wrong reading would make a
    # combustion car a hybrid for good.
    _flags = drivetrain_from_evidence(
        held_blind_getter(merged.get, merged.get("field_sources")),
        asserted_battery=bool(merged.get("has_battery")),
        asserted_combustion=bool(merged.get("has_combustion")),
    )
    for _flag in ("has_battery", "has_combustion", "is_electric", "is_hybrid"):
        if not _flags.get(_flag) or merged.get(_flag):
            continue
        # A note only where the poll actually CONTRADICTED the evidence by
        # claiming False. An absent flag claims nothing, and noting that would
        # put a discrepancy line in every ordinary merge, which is what the
        # notes list exists to stand out from.
        _contradicted = merged.get(_flag, "absent") is False
        merged[_flag] = True
        if _contradicted:
            notes.append(
                f"{_flag} was reported False while the carried-forward "
                "evidence still supports it; re-derived as True (#1403)"
            )
    # #2072 first: a headline derived here is a new value, so the #1917
    # marker below must not call it carried. Comparing with the stored value
    # is not enough: a carried 720 replaced by this poll's 720 is equal and
    # still fresh, so the derived fields are skipped by name.
    _derived = _derive_combustion_headline(merged, previous, fresh, notes)
    _drop_carried_zero_combustion_range(merged, previous, fresh, notes)
    # #1917 — a carried value says so. Built from the FINAL result, because
    # later rules above can replace a carried value (the energy-derived
    # battery_soc) or take it out: a field counts as carried only if this poll
    # did not deliver it and the value it ends with is the recorded one.
    # ``field_carried_since`` maps it to the time of the poll in which it
    # started being carried; that time stays put while the value stays carried
    # and the field is gone as soon as a fresh value arrives. Marker only: no
    # value changes, nothing is dropped, no age limit.
    prev_carried = previous.get("field_carried_since")
    if not isinstance(prev_carried, dict):
        prev_carried = {}
    # A value from the portal export (#1780) is kept by the import branch above
    # and keeps its own provenance ("point"); it is not "carried" in this sense.
    imported_keys = merged.get("field_imported_from_export")
    if not isinstance(imported_keys, list):
        imported_keys = []
    carried_since: dict[str, str] = {}
    carried_now: str | None = None
    for field in CARRY_FORWARD_FIELDS:
        if (
            field not in imported_keys
            and field not in _derived
            and fresh.get(field) is None
            and previous.get(field) is not None
            and merged.get(field) is not None
            and merged[field] == previous[field]
        ):
            since = prev_carried.get(field)
            if not (isinstance(since, str) and since):
                if carried_now is None:
                    carried_now = datetime.now(tz=timezone.utc).isoformat()
                since = carried_now
            carried_since[field] = since
    if carried_since:
        merged["field_carried_since"] = carried_since
    else:
        merged.pop("field_carried_since", None)
    return merged, notes


def _drop_carried_zero_combustion_range(
    merged: dict[str, Any],
    previous: dict[str, Any],
    fresh: dict[str, Any],
    notes: list[str],
) -> None:
    """Drop the Tayron's carried 0 when both feeds contradict it (#2072).

    An absent dedicated reading is unknown, not the portal's total. Keep a
    zero this poll actually delivered, as well as export readings and cars
    with any high-voltage battery evidence, where total and fuel can differ.
    """
    field = "combustion_range_km"
    if (
        fresh.get(field) is not None
        or type(merged.get(field)) not in (int, float)
        or merged[field] != 0
        or not merged.get("has_combustion")
        or any(
            snapshot.get(flag)
            for snapshot in (merged, previous)
            for flag in ("has_battery", "is_hybrid", "is_electric")
        )
    ):
        return
    imported = merged.get("field_imported_from_export")
    if isinstance(imported, list) and field in imported:
        return
    owners = fresh.get("field_sources")
    if not isinstance(owners, dict) or owners.get("fuel_level") != "website_authproxy":
        return
    for evidence in ("fuel_level", "range_km", "total_range_km"):
        reading = fresh.get(evidence)
        if isinstance(reading, bool) or not isinstance(reading, (int, float)) or not reading > 0:
            return
    if not all(_is_batch_owned(fresh, key) for key in ("range_km", "total_range_km")):
        return
    merged.pop(field, None)
    _restore_provenance(
        merged, {}, field, _SOC_PROVENANCE_MAPS + ("field_sources", "ambiguous_fields"),
    )
    notes.append(f"{field} was a carried 0 contradicted by both feeds; dropped (#2072)")


def _is_batch_owned(snapshot: dict[str, Any], field: str) -> bool:
    """True when this poll's owner of *field* is a batch source (#2072)."""
    from ._channel_merge import _BATCH_SOURCES  # noqa: PLC0415

    owners = snapshot.get("field_sources")
    owner = owners.get(field) if isinstance(owners, dict) else None
    return isinstance(owner, str) and owner in _BATCH_SOURCES


def _own_ts(
    snapshot: dict[str, Any], field: str, now: datetime, *, borrowed_ok: bool = False,
) -> datetime | None:
    """The capture time of *field* when it is the value's own, else None (#2072).

    The portal mapper marks an own time with False in ``field_captured_inherited``;
    a missing mark or True is a borrowed time. ``borrowed_ok`` is for the live
    channel, which stamps a block with its own time and writes no mark (only an
    explicit True disqualifies). A time that does not parse or lies later than
    ``now`` plus ``SOC_TS_FUTURE_MARGIN_S`` is no evidence either.
    """
    ts = snapshot.get("field_captured_ts")
    marks = snapshot.get("field_captured_inherited")
    mark = marks.get(field) if isinstance(marks, dict) else None
    if mark is True or (mark is not False and not borrowed_ok):
        return None
    at = _as_aware_dt(ts.get(field)) if isinstance(ts, dict) else None
    if at is None or (at - now).total_seconds() > SOC_TS_FUTURE_MARGIN_S:
        return None
    return at


def _derive_combustion_headline(
    merged: dict[str, Any],
    previous: dict[str, Any],
    fresh: dict[str, Any],
    notes: list[str],
) -> frozenset[str]:
    """#2072 — replace a wrong headline range on a combustion car, in place.

    Returns the names of the fields it replaced (empty when nothing changed),
    so the #1917 carried marker can leave them out.

    Runs last, because only here are the carried values and the drivetrain
    evidence of earlier polls known; a single poll cannot tell a combustion car
    from a plug-in hybrid whose poll lacked the battery fields. Three cases, all
    taking the first of ``total_range_km`` and ``combustion_range_km`` above 0
    that THIS poll delivered (never a carried value), with the provenance of the
    field it was copied from:

    1. a final headline of 0 next to a tank this poll reports above 0 — a false
       low-fuel alarm (#2228);
    2. a headline this poll did not deliver, so the stored one is being
       carried, while this poll did deliver a range — on 5.6.1 a Tayron kept the
       portal's last 760 km for days while volkswagen.de, which has no headline
       for a combustion car, sent the 720 km the app showed.

    3. a non-zero headline this poll got from the portal (a batch owner) while
       a live channel (volkswagen.de) delivered a combustion or total range with
       a capture time of its own, not in the future, that is strictly newer than
       the portal headline's own capture time. A portal headline WITHOUT a
       capture time of its own (none, borrowed from a neighbouring entry, not
       parseable or in the future) loses to such a live reading: the
       maintainer decided that volkswagen.de wins when the portal time is not
       its own. When both times are their own, an equal or older live
       reading changes nothing.

    Left alone: a headline this poll delivered (other than a 0 in case 1 and
    the portal one in case 3), a headline that was never delivered, a real 0
    with an empty or unknown tank, and every car with high-voltage battery evidence in this merge or in the
    stored snapshot. Never writes 0. "Delivered by this poll" means present in
    this poll's data, not recently captured: the candidate keeps its own capture
    time, so an old reading stays recognisable. A value from the one-time export
    (#1780) is replaced like a carried one and loses its import mark.
    """
    head = merged.get("range_km")
    newer_mode = False
    now = datetime.now(tz=timezone.utc)
    head_ts: datetime | None = None
    if head == 0:
        fuel = fresh.get("fuel_level")
        if not isinstance(fuel, (int, float)) or isinstance(fuel, bool) or fuel <= 0:
            return frozenset()
        why = f"range_km was 0 with fuel_level {fuel}"
    elif head is not None and fresh.get("range_km") is None:
        _imp = merged.get("field_imported_from_export")
        if isinstance(_imp, list) and "range_km" in _imp:
            why = f"range_km {head} came from the one-time export (#1780)"
        else:
            why = f"range_km {head} was carried from an earlier poll"
    elif (
        isinstance(head, (int, float))
        and not isinstance(head, bool)
        and head > 0
        and fresh.get("range_km") is not None
        and _is_batch_owned(fresh, "range_km")
    ):
        # #2072 — the portal's own headline against a live reading's time.
        newer_mode = True
        head_ts = _own_ts(fresh, "range_km", now)
        why = (
            f"range_km {head} from the portal is "
            + ("older than" if head_ts is not None else "of unknown age against")
            + " a live reading"
        )
    else:
        return frozenset()
    for flag in ("has_battery", "is_hybrid", "is_electric"):
        if merged.get(flag) or previous.get(flag):
            return frozenset()
    for cand in ("total_range_km", "combustion_range_km"):
        val = fresh.get(cand)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
            continue
        if newer_mode:
            from ._channel_merge import (  # noqa: PLC0415
                never_counts_as_live,
            )
            _src = (fresh.get("field_sources") or {}).get(cand)
            if (
                not isinstance(_src, str)
                or _is_batch_owned(fresh, cand)
                or never_counts_as_live(_src)
            ):
                continue
            cand_ts = _own_ts(fresh, cand, now, borrowed_ok=True)
            if cand_ts is None or (head_ts is not None and cand_ts <= head_ts):
                continue
        merged["range_km"] = val
        _amb = merged.get("ambiguous_fields")
        if isinstance(_amb, dict) and "range_km" in _amb:
            merged["ambiguous_fields"] = {
                k: v for k, v in _amb.items() if k != "range_km"
            }
        notes.append(f"{why}; took {cand} {val} from this poll (#2072)")
        # #1780 — a reading from this poll replaces an imported value for good,
        # the same rule the import branch applies when the feed delivers it.
        _imp = merged.get("field_imported_from_export")
        if isinstance(_imp, list) and "range_km" in _imp:
            _rest = [k for k in _imp if k != "range_km"]
            if _rest:
                merged["field_imported_from_export"] = _rest
            else:
                merged.pop("field_imported_from_export", None)
        for key in (
            "field_sources", "field_captured_ts", "field_source_leaf",
            "field_captured_inherited",
        ):
            raw = merged.get(key)
            mapping = dict(raw) if isinstance(raw, dict) else {}
            mapping.pop("range_km", None)
            if cand in mapping:
                mapping["range_km"] = mapping[cand]
            if mapping or isinstance(raw, dict):
                merged[key] = mapping
        owner = (merged.get("field_sources") or {}).get("range_km")
        channel = merged.get("source_channel")
        if isinstance(owner, str) and owner:
            parts = channel.split("+") if isinstance(channel, str) and channel else []
            if owner not in parts:
                merged["source_channel"] = "+".join(sorted([*parts, owner]))
        return frozenset({"range_km"})
    return frozenset()
