# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cross-channel data merge (b1/C1).

VW EU vehicles can be reachable over several read channels at once, each
carrying a *different* slice of the truth — e.g. for a Golf GTE:

    brand-native / MBB  → fuel level, commands
    EU Data Act portal  → SoC, charging, climate
    vw.de web (authproxy) → VIN, odometer, service, master data

No single channel is complete, so this layer takes the per-channel snapshots
for one VIN and produces a single merged ``VehicleData`` that is the union of
what each channel knows. This generalises the long-standing endpoint-specific
fuel merge (BFF ← MBB VSR) into a field-level, provenance-tracked union.

Pure + deterministic — no I/O, no HA imports. The coordinator owns *when* to
call it; this module only owns *how* the snapshots combine.

Merge rule (gap-fill, priority order):
- ``sources`` are ordered highest-trust first.
- For every field, the first non-None value in priority order wins. A channel
  therefore never overwrites a higher-trust channel's reading; it only fills
  gaps. Disjoint fields (the common case) combine without conflict.
- Drivetrain flags are unioned across all channels (additive detection) and
  ``is_electric`` / ``is_hybrid`` are re-derived from the merged result.
- ``source_channel`` records the channels that actually contributed a value.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable
from dataclasses import fields
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from ._util import odometer_jump_ceiling_km

if TYPE_CHECKING:
    from .models import VehicleData

_LOGGER = logging.getLogger(__name__)

# Identity / bookkeeping fields the merge must never touch.
_SKIP_FIELDS = frozenset(
    {"vin", "source_channel", "field_sources",
     # v4.7.11 (#465/#529/#1218) — per-value freshness + ambiguity bookkeeping.
     # Like ``field_sources`` these are attribute-keyed provenance, not readings:
     # the generic gap-fill must never merge them field-by-field (that would mix a
     # ts onto a field a different channel owns). merge_channels rebuilds them from
     # the final ``field_sources`` instead, so the ts always tracks the surviving
     # value.
     "field_captured_ts", "ambiguous_fields", "field_source_leaf",
     "field_captured_inherited",
     "no_data", "has_battery",
     "has_combustion", "is_electric", "is_hybrid"}
)

# The EU Data Act portal's continuous feed is a ~15-minute BATCH export that
# ships frozen stop-charging blocks (a snapshot from the last charge, re-sent —
# sometimes re-stamped with a fresh capture time). Every other channel (vw.de
# web, the CARIAD BFF, MBB, SEAT/CUPRA OLA, the brand-native reads) is a LIVE
# read. For live telemetry — SoC, charging, plug, range, climate — a live
# channel's reading must therefore always beat the batch feed's, regardless of
# which channel is configured as primary; otherwise a stale batch value wins the
# gap-fill and the reading jumps backwards mid-charge (Ra72xx, #1195-family).
# This mirrors a competing integration's portal-supersedes-EU-DA dedup, but is
# brand-agnostic (keyed on channel + field, never on brand).
_BATCH_SOURCES = frozenset({"eu_data_act"})

_LIVE_TELEMETRY = frozenset({
    # battery / SoC / range
    "battery_soc", "target_soc", "electric_range_km",
    # #2072 — fuel level is the non-monotonic combustion twin of
    # electric_range_km: a live read (vw.de / BFF) must beat a stale or frozen
    # EU-DA batch after a refuel, exactly as the EV range already does. The old
    # exclusion cited the "BFF <- MBB VSR merge", but that is a WITHIN-vw_eu
    # fallback (fetch MBB VSR when the BFF returns no fuel), not a cross-channel
    # merge, so it does not govern this precedence. Non-monotonic → no odometer-
    # style regression.
    "fuel_level",
    # charging live state
    "charging_state", "is_charging", "charging_scenario", "charging_reason",
    "charging_preferred_mode",
    # charge power / rate / time / energy
    "charging_power_kw", "charging_rate_kmh", "actual_charge_rate_kw",
    "charge_complete_eta", "remaining_time_target_soc", "charge_session_energy_kwh",
    # plug / connector
    "plug_state", "plug_connected", "connector_locked",
    # power flow
    "external_power_supply_state", "energy_flow_active",
    # climate live state
    "climatisation_state", "climatisation_active",
    # climate ETA (#1231) — the "time remaining to target temp" twin of the
    # charge-time ETA above; a live channel must win over a stale portal batch
    # value, exactly as remaining_time_target_soc does.
    "climate_remaining_time_min",
})

# Volatile physical closure/lock state. Same reasoning as _LIVE_TELEMETRY: when
# the batch feed is primary it can carry a ≥15-minute-stale (and, like the charge
# blocks, sometimes frozen-and-re-stamped) door/window/lock snapshot, while a live
# channel's on-demand read reflects the car's current closure state. A stale
# "locked"/"closed" reading here is worse than for telemetry — it's the kind of
# thing an automation ("warn me if a door is open") acts on — so a live channel's
# reading must win exactly as it does for SoC/charging.
#
# Deliberately EXCLUDES the fields where "highest-priority live channel wins" is
# NOT a safe proxy for "freshest":
#   - odometer_km: monotonic and monotonic-protected elsewhere; a lower-priority
#     live channel could hold a staler (lower) value → regression (see the
#     odometer test). Gap-fill / primary must stand, except for the #2072
#     rule further down: a strictly higher, plausible live value displaces a
#     batch-owned odometer.
#   - position (lat/lon/position_captured_at): governed by its own carry-forward
#     TTL in vehicle_cache.reconcile, which already reasons about capture age.
#   - service_*/master data: effectively static, so the batch's capture age is
#     irrelevant whatever it turns out to be (it is not bounded by the 15-minute
#     publish cadence — see the 98 h-frozen case below).
_LIVE_CLOSURE = frozenset({
    "doors_locked", "doors_open", "windows_open",
    "doors_individual", "windows_individual", "windows_position",
    "trunk_open", "trunk_locked", "hood_open", "bonnet_locked",
})

# Fields a live channel supersedes when the batch feed owns them (see the loop
# below). Telemetry + volatile closure state; never the monotonic/static/TTL-
# managed fields excluded above.
_LIVE_SUPERSEDE = _LIVE_TELEMETRY | _LIVE_CLOSURE

# Held push snapshots: a THIRD source class next to batch and live.
#
# A channel in this set does not answer a read. It delivers a value when an
# event happens to arrive (a phone app after a trip, a dongle on ignition) and
# the integration then HOLDS that value until the next one. So it is neither a
# batch export nor a live read, and every rule that reasons "not batch, hence
# live" would be wrong about it: the value can be days old.
#
# It also arrives without the car's identity. The VIN guard in merge_channels
# compares VINs, and for these sources the VIN comes from a link the user set
# by hand, so that guard cannot catch a wrong car. The rules that key on this
# set stand in for it: such a source may fill only the fields named below,
# never proves a drivetrain, never dates the car (``last_seen_at``), and may
# displace a batch value only when it is measurably newer.
_HELD_PUSH_SOURCES = frozenset({"drivepulse"})

# The only fields a held source may contribute at all, by gap-fill or otherwise.
_HELD_FILLABLE_FIELDS = frozenset({
    "fuel_level", "battery_soc", "range_km", "voltage_12v",
})

# Of those, the fields where a held value may displace a BATCH value that is
# older by at least the margin. ``battery_soc`` is deliberately absent: whether
# a dongle reports the display value or the raw BMS value is not established,
# and a sensor that alternates between the two would jump.
_HELD_SUPERSEDE_FIELDS = frozenset({"fuel_level"})
_HELD_FRESHNESS_MARGIN_S = 900.0

# #2628 — the maintenance interval group. These share one real-world event (a
# service, which resets the whole group at once), so they are merged by capture
# freshness as a unit: the source with the newest per-field stamp wins. The vw.de
# maintenance body stamps them with its carCapturedTimestamp; the EU-DA portal's
# flat/dotted maintenance export carries no per-field stamp, so a stamped vw.de
# reading supersedes an unstamped batch value (which is otherwise frozen until
# the portal's continuous export catches up — the stale-override @joergk78
# reported). Among two stamped sources the newer stamp wins; an unstamped
# challenger never wins.
_SERVICE_FRESHNESS_FIELDS = frozenset({
    "service_km",
    "service_due_in_days",
    "service_due_at",
    "oil_service_km",
    "oil_service_due_in_days",
    "oil_service_at",
})


def is_held_source(owner: object) -> bool:
    """True when *owner* names a held push source.

    For an owner read out of a snapshot's ``field_sources``. A snapshot can
    come from the cache on disk, and a damaged entry (a list where a channel
    name belongs) must read as "not held" rather than raise: a bare ``in`` on
    the frozenset would try to hash it, and this check runs for every car,
    linked or not.
    """
    return isinstance(owner, str) and owner in _HELD_PUSH_SOURCES


# Gap-fill-only sources: a FOURTH class next to batch, live and held.
#
# A channel in this set fills a field only where every channel before it left
# the field empty, and never takes one over. Tibber (v2.19.0) promised exactly
# that, but the live-supersede rule below arrived a month later and decides
# "live" by exclusion, so Tibber silently became a live channel: it replaced
# portal values for charge, plug, climate and closures. It carries no per-field
# capture stamp, so there is no evidence it could win on age either.
#
# Unlike a held source it reaches the car by VIN, so the held rules that stand
# in for a hand-set link (field whitelist, no drivetrain proof, stripping after
# the hold time) do not apply. Only the "never live" part is shared, through
# ``never_counts_as_live`` below.
_GAP_FILL_ONLY_SOURCES = frozenset({"tibber"})


def never_counts_as_live(owner: object) -> bool:
    """True when *owner* names a source that must never count as live.

    Held push and gap-fill-only sources. Use it wherever a rule asks "is this a
    live read?" or "does this value prove the car's own feed is alive?". Do not
    read it as "not batch": a batch value is not live either, but its changes
    still prove that the feed moved. Tolerates damaged cache entries like
    ``is_held_source``.
    """
    return isinstance(owner, str) and (
        owner in _HELD_PUSH_SOURCES or owner in _GAP_FILL_ONLY_SOURCES
    )


def _captured_ts(vd: "VehicleData | None", f_name: str) -> Any:
    """The raw per-field capture stamp *vd* carries for *f_name*, if any."""
    stamps = getattr(vd, "field_captured_ts", None)
    return stamps.get(f_name) if isinstance(stamps, dict) else None


def _parse_ts(raw: Any) -> datetime | None:
    """Tolerant stamp parser for the held-supersede age gate.

    Accepts an ISO string (``Z`` or an offset) or a ``datetime``; a naive time
    is taken as UTC. Anything else is ``None``, which the gate reads as "no
    evidence", so the batch value stands.
    """
    if isinstance(raw, datetime):
        ts = raw
    elif isinstance(raw, str) and raw:
        try:
            ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def merge_channels(
    sources: list[tuple[str, "VehicleData"]],
) -> "VehicleData":
    """Merge per-channel snapshots for one VIN into a single ``VehicleData``.

    ``sources`` is ``[(channel_name, VehicleData), …]`` ordered highest-trust
    first and must be non-empty. Returns a new merged object (inputs are not
    mutated); ``source_channel`` is set to the "+"-joined contributors.
    """
    if not sources:
        raise ValueError("merge_channels requires at least one source")

    from .models import VehicleData  # noqa: PLC0415

    base_name, base = sources[0]
    merged = copy.deepcopy(base)
    contributors: set[str] = set()

    # A field is "unset" when it still equals the construction default — this
    # treats None, [], {} and a default ``False`` uniformly as "no data", so a
    # freshly-built empty snapshot never looks like a contributor.
    ref = VehicleData(vin=base.vin)
    defaults = {f.name: getattr(ref, f.name) for f in fields(ref)}

    def _unset(name: str, value: object) -> bool:
        return bool(value == defaults[name])

    # v2.18.0 (A2) — per-field provenance, rebuilt from scratch on every merge.
    field_sources: dict[str, str] = {}

    # Seed contributors + provenance from the base. Every field the base
    # actually carries is attributed to the base channel.
    for f in fields(merged):
        if f.name in _SKIP_FIELDS:
            continue
        if not _unset(f.name, getattr(merged, f.name)):
            contributors.add(base_name)
            field_sources[f.name] = base_name

    for name, vd in sources[1:]:
        if vd.vin and base.vin and vd.vin != base.vin:
            # never merge across VINs — a programming error upstream
            continue
        for f in fields(merged):
            if f.name in _SKIP_FIELDS:
                continue
            if name in _HELD_PUSH_SOURCES and f.name not in _HELD_FILLABLE_FIELDS:
                # A held snapshot may carry more than this, but its link to the
                # car is hand-set, so only the short list is trusted at all.
                continue
            if _unset(f.name, getattr(merged, f.name)):
                new = getattr(vd, f.name)
                if not _unset(f.name, new):
                    # deepcopy so a mutable value (dict/list, e.g.
                    # raw_unmapped_fields / available_charge_modes) is NOT
                    # shared with the source snapshot — otherwise a later
                    # mutation of either object would corrupt the other.
                    setattr(merged, f.name, copy.deepcopy(new))
                    contributors.add(name)
                    # This channel filled the gap, so it owns the reading.
                    field_sources[f.name] = name

    # Live supersede: a stale EU-DA batch value must never outrank a live
    # channel's reading. For every superseding field (live telemetry + volatile
    # closure state) the batch feed currently owns, hand it to the highest-
    # priority live channel that actually has a reading. No-op when no live
    # channel is present (EU-DA-only cars keep their value) or when a live channel
    # already owns the field. Order-preserving (walks ``sources`` in priority
    # order) and provenance-correct.
    # A held push source is not live (its value can be days old), so it neither
    # arms this block nor takes part in it; its own, age-gated rule follows.
    # A gap-fill-only source (Tibber) is not live either and has no rule here.
    if any(
        nm not in _BATCH_SOURCES and not never_counts_as_live(nm)
        for nm, _ in sources
    ):
        for f_name in _LIVE_SUPERSEDE:
            if field_sources.get(f_name) not in _BATCH_SOURCES:
                continue  # a live channel already owns it, or nobody set it
            for nm, vd in sources:
                if nm in _BATCH_SOURCES or never_counts_as_live(nm):
                    continue
                live_val = getattr(vd, f_name, None)
                if not _unset(f_name, live_val):
                    setattr(merged, f_name, copy.deepcopy(live_val))
                    field_sources[f_name] = nm
                    contributors.add(nm)
                    break

    # #2072 (Mogsug, Tayron: EU-DA portal + volkswagen.de) — odometer: a live
    # channel's strictly HIGHER, plausible reading wins over a batch-owned one,
    # even without a capture time. Maintainer decision of 2026-12-01; it reverses
    # the earlier "primary wins" rule (the odometer stays out of _LIVE_SUPERSEDE
    # because a lower-priority live source can hold a staler, LOWER value — the
    # strictly-higher test keeps that guarantee). Plausibility is the #2054 ingest
    # ceiling: burst + rate * elapsed days between the two sources' odometer
    # capture stamps when both parse, the burst alone otherwise.
    _odo_cur = merged.odometer_km
    if (
        field_sources.get("odometer_km") in _BATCH_SOURCES
        and isinstance(_odo_cur, (int, float))
        and not isinstance(_odo_cur, bool)
    ):
        _odo_owner = field_sources["odometer_km"]
        _odo_batch_vd = next((vd for nm, vd in sources if nm == _odo_owner), None)
        _odo_batch_ts = _parse_ts(_captured_ts(_odo_batch_vd, "odometer_km"))
        for nm, vd in sources:
            if nm in _BATCH_SOURCES or never_counts_as_live(nm):
                continue
            live_odo = getattr(vd, "odometer_km", None)
            if (
                not isinstance(live_odo, (int, float))
                or isinstance(live_odo, bool)
                or live_odo <= _odo_cur
            ):
                continue
            live_ts = _parse_ts(_captured_ts(vd, "odometer_km"))
            elapsed_days = 0.0
            if _odo_batch_ts is not None and live_ts is not None:
                elapsed_days = max(
                    0.0, (live_ts - _odo_batch_ts).total_seconds() / 86400.0
                )
            if live_odo - _odo_cur > odometer_jump_ceiling_km(elapsed_days):
                continue
            merged.odometer_km = int(live_odo)  # the field is typed int
            field_sources["odometer_km"] = nm
            contributors.add(nm)
            break

    # Held supersede: a held value may displace a batch value only when BOTH
    # carry a capture stamp and the held one is newer by the margin. Without two
    # stamps there is no evidence of which is fresher, and channel class says
    # nothing here (unlike live vs batch), so the batch stands. Runs after the
    # live block, so a field a live channel already took is no longer batch-owned.
    for f_name in _HELD_SUPERSEDE_FIELDS:
        owner = field_sources.get(f_name)
        if owner not in _BATCH_SOURCES:
            continue
        batch_vd = next((vd for nm, vd in sources if nm == owner), None)
        batch_ts = _parse_ts(_captured_ts(batch_vd, f_name))
        if batch_ts is None:
            continue
        for nm, vd in sources:
            if nm not in _HELD_PUSH_SOURCES:
                continue
            held_val = getattr(vd, f_name, None)
            if _unset(f_name, held_val):
                continue
            held_ts = _parse_ts(_captured_ts(vd, f_name))
            if held_ts is None:
                continue
            if (held_ts - batch_ts).total_seconds() >= _HELD_FRESHNESS_MARGIN_S:
                setattr(merged, f_name, copy.deepcopy(held_val))
                field_sources[f_name] = nm
                contributors.add(nm)
                break

    # #2628 (joergk78, Passat B9) — service/oil intervals: freshest capture wins
    # per field, treating the group as one reset event. The owner's stamp is the
    # bar; a source that has the field set AND a strictly-newer stamp takes it.
    # An unstamped owner (the EU-DA portal export, which stamps none of these)
    # is beaten by the first stamped reading — a live vw.de maintenance body —
    # so a stale batch value stops outranking a newer vw.de service reset. An
    # unstamped challenger cannot win; an EU-DA-only car (no stamped source) keeps
    # its value. Mirrors the position rule's "a stamp beats no stamp".
    for f_name in _SERVICE_FRESHNESS_FIELDS:
        s_owner = field_sources.get(f_name)
        if s_owner is None:
            continue
        s_owner_vd = next((vd for nm, vd in sources if nm == s_owner), None)
        s_best_ts = _parse_ts(_captured_ts(s_owner_vd, f_name))
        s_best_nm: str | None = None
        s_best_val: object = None
        for nm, vd in sources:
            if nm == s_owner:
                continue
            cand = getattr(vd, f_name, None)
            if _unset(f_name, cand):
                continue
            cand_ts = _parse_ts(_captured_ts(vd, f_name))
            if cand_ts is None:
                continue  # an unstamped challenger has no evidence of freshness
            if s_best_ts is None or cand_ts > s_best_ts:
                s_best_ts = cand_ts
                s_best_nm = nm
                s_best_val = cand
        if s_best_nm is not None:
            setattr(merged, f_name, copy.deepcopy(s_best_val))
            field_sources[f_name] = s_best_nm
            contributors.add(s_best_nm)

    # v4.7.8 (#923/#1378) — position: FRESHEST capture wins, not merge order.
    # The EU-DA batch feed can now carry a pin (``persLocation``), and with the
    # portal as PRIMARY its batch pin — hours or days old on a car that has not
    # woken, not 15 minutes — would outrank a live vw.de fix via
    # plain gap-fill (position is deliberately outside the live-supersede set:
    # capture AGE, not channel class, is the right judge). Among every source
    # that has a pin AND a parseable capture time, take the newest; a source
    # without a timestamp can't win over one that has one.
    _best_nm: str | None = None
    _best_vd: VehicleData | None = None
    _best_ts: datetime | None = None
    for nm, vd in sources:
        if nm in _HELD_PUSH_SOURCES:
            continue  # a pin over a hand-set link is not this car's position
        lat = getattr(vd, "latitude", None)
        lon = getattr(vd, "longitude", None)
        ts_raw = getattr(vd, "position_captured_at", None)
        if lat is None or lon is None or not ts_raw:
            continue
        try:
            ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if _best_ts is None or ts > _best_ts:
            _best_nm, _best_vd, _best_ts = nm, vd, ts
    if (
        _best_nm is not None
        and _best_vd is not None
        and field_sources.get("latitude") != _best_nm
    ):
        for f_name in ("latitude", "longitude", "position_captured_at", "heading"):
            val = getattr(_best_vd, f_name, None)
            if val is not None:
                setattr(merged, f_name, copy.deepcopy(val))
                field_sources[f_name] = _best_nm
        contributors.add(_best_nm)

    # v4.7.10 (#1419 Ra72xx) — last_seen_at: FRESHEST capture wins, not merge
    # order. It anchors the stale_data Repair + data_stale binary, but was plain
    # primary-first gap-fill and outside the live-supersede set. With the EU-DA
    # portal contributing, its 15-min batch (here 98 h-frozen) snapshot would win
    # over a live vw.de read via gap-fill → a false "not updated in 98 h" daily.
    # Like position, capture AGE (not channel class) is the right judge: among
    # every source that carries a parseable last_seen_at, the newest wins; a
    # source without one can't win. Values are heterogeneous (datetime from the
    # BFF/Škoda, ISO string from EU-DA/vw.de) — parse tolerant, skip unparseable.
    def _ls_dt(vd: "VehicleData") -> datetime | None:
        raw = getattr(vd, "last_seen_at", None)
        if isinstance(raw, datetime):
            return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        if isinstance(raw, str) and raw:
            try:
                ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                return None
            return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        return None

    _ls_nm: str | None = None
    _ls_vd: VehicleData | None = None
    _ls_ts: datetime | None = None
    for nm, vd in sources:
        if nm in _HELD_PUSH_SOURCES:
            # A held event is not a contact with the car; letting it date the
            # car would hide a stale read path behind a fresh-looking anchor.
            continue
        ls_dt = _ls_dt(vd)
        if ls_dt is None:
            continue
        if _ls_ts is None or ls_dt > _ls_ts:
            _ls_nm, _ls_vd, _ls_ts = nm, vd, ls_dt
    if (
        _ls_nm is not None
        and _ls_vd is not None
        and field_sources.get("last_seen_at") != _ls_nm
    ):
        merged.last_seen_at = copy.deepcopy(_ls_vd.last_seen_at)
        field_sources["last_seen_at"] = _ls_nm
        contributors.add(_ls_nm)

    _merge_drivetrain(merged, sources, field_sources)

    # Provenance = the channels that actually contributed a value: "+"-joined
    # when several did, the single channel name when only one had data, None
    # when nothing did (every channel empty).
    if len(contributors) > 1:
        merged.source_channel = "+".join(sorted(contributors))
    elif contributors:
        merged.source_channel = next(iter(contributors))

    # v2.18.0 (A2) — per-field provenance. Unlike source_channel this is set
    # even for a single-channel merge, so an entity can always answer "where
    # did my value come from" rather than only on multi-channel entries.
    merged.field_sources = field_sources

    # v4.7.11 (#465/#529/#1218) — carry per-value freshness + ambiguity, rebuilt
    # from scratch each merge exactly like field_sources. For every field, take
    # the entry from the SAME source that OWNS it in ``field_sources`` (computed
    # above, AFTER live-supersede / position / last_seen overrides), so the
    # timestamp always belongs to the value that actually survived. EU-DA, a
    # held push source and the vw.de status mappers record capture times (the
    # ambiguity notes and leaf names come from EU-DA only); when a live channel
    # supersedes an EU-DA field, the EU-DA ts goes with it and the field keeps
    # the live channel's own stamp if that channel recorded one.
    name_to_vd: dict[str, VehicleData] = {}
    for nm, vd in sources:
        name_to_vd.setdefault(nm, vd)
    captured_ts: dict[str, str] = {}
    ambiguous: dict[str, str] = {}
    source_leaf: dict[str, str] = {}
    captured_inherited: dict[str, bool] = {}
    for f_name, owner in field_sources.items():
        owner_vd = name_to_vd.get(owner)
        if owner_vd is None:
            continue
        src_ts = getattr(owner_vd, "field_captured_ts", None)
        if isinstance(src_ts, dict):
            iso = src_ts.get(f_name)
            if isinstance(iso, str) and iso:
                captured_ts[f_name] = iso
                # #2096 — the "borrowed stamp" mark follows its stamp
                src_inh = getattr(owner_vd, "field_captured_inherited", None)
                if isinstance(src_inh, dict) and isinstance(src_inh.get(f_name), bool):
                    captured_inherited[f_name] = src_inh[f_name]
        # #465 — rebuilt from the surviving owner exactly like the ts above,
        # so a leaf name can never outlive the value it described.
        src_leaf = getattr(owner_vd, "field_source_leaf", None)
        if isinstance(src_leaf, dict):
            leaf = src_leaf.get(f_name)
            if isinstance(leaf, str) and leaf:
                source_leaf[f_name] = leaf
        src_amb = getattr(owner_vd, "ambiguous_fields", None)
        if isinstance(src_amb, dict):
            note = src_amb.get(f_name)
            if isinstance(note, str) and note:
                ambiguous[f_name] = note
    merged.field_captured_ts = captured_ts
    merged.field_captured_inherited = captured_inherited
    merged.ambiguous_fields = ambiguous
    merged.field_source_leaf = source_leaf

    # ``merged`` is fully independent: base was deep-copied (above) and every
    # gap-filled value was deep-copied on assignment, so no mutable field is
    # shared with any source snapshot.
    return merged


def annotate_provenance(channel: str, data: "VehicleData") -> "VehicleData":
    """Record single-channel provenance on *data*, in place.

    v2.18.0 (B2) — a car with no supplementary channel never reaches
    :func:`merge_channels`, so it had no provenance at all: its entities could
    not say where their values came from, which is exactly the common case.

    This applies the same "does this field carry a value" rule as the merge and
    nothing else. It deliberately does NOT route the snapshot through
    ``merge_channels``: that would also re-derive the drivetrain flags
    (:func:`_merge_drivetrain`), silently changing EV/PHEV classification for
    every single-channel car — a different change wearing this one's clothes.
    """
    from .models import VehicleData  # noqa: PLC0415

    ref = VehicleData(vin=data.vin)
    defaults = {f.name: getattr(ref, f.name) for f in fields(ref)}

    sources: dict[str, str] = {}
    for f in fields(data):
        if f.name in _SKIP_FIELDS:
            continue
        if not bool(getattr(data, f.name) == defaults[f.name]):
            sources[f.name] = channel

    data.field_sources = sources
    if sources:
        data.source_channel = channel
    return data


_BATTERY_EVIDENCE: tuple[str, ...] = (
    "battery_soc", "electric_range_km", "charging_state",
)
_COMBUSTION_EVIDENCE: tuple[str, ...] = ("fuel_level", "combustion_range_km")


def drivetrain_from_evidence(
    get: Callable[[str], Any],
    *,
    asserted_battery: bool = False,
    asserted_combustion: bool = False,
) -> dict[str, bool]:
    """This project's single drivetrain rule, as a mapping of flags to set.

    ADDITIVE and positive-evidence only: a flag goes True on a clear signal and
    is never forced False, so a channel that knows nothing about combustion can
    never flatten a PHEV into an EV. ``asserted_*`` carries the flags already
    believed (from other channels, or from the snapshot being merged into), so
    passing them in is what makes the function unable to demote.

    ``get`` reads one field by name — ``snapshot.get`` for a dict,
    ``lambda k: getattr(obj, k, None)`` for a ``VehicleData``. Extracted in
    v4.12.1 (#1776) so the one-time-export import can use the very rule
    :func:`_merge_drivetrain` already applies, instead of growing a second
    implementation of it next door.
    """
    has_battery = bool(asserted_battery) or any(
        get(k) is not None for k in _BATTERY_EVIDENCE
    )
    has_combustion = bool(asserted_combustion) or any(
        get(k) is not None for k in _COMBUSTION_EVIDENCE
    )
    flags: dict[str, bool] = {
        "has_battery": has_battery,
        "has_combustion": has_combustion,
    }
    # Only claim a CLASSIFICATION when there is something to classify: a car we
    # know nothing about must stay unclassified rather than be called an EV.
    if has_battery or has_combustion:
        flags["is_electric"] = has_battery and not has_combustion
        flags["is_hybrid"] = has_battery and has_combustion
    return flags


def held_blind_getter(
    get: Callable[[str], Any], field_sources: Any,
) -> Callable[[str], Any]:
    """Wrap *get* so a field owned by a held push source reads as ``None``.

    For the callers of :func:`drivetrain_from_evidence`. A held value is not
    evidence of a drivetrain: it reaches the car through a hand-set link, and
    the rule is additive, so one wrong reading would turn a combustion car into
    a hybrid for good. ``field_sources`` is the per-field owner map of the same
    snapshot; anything that is not a mapping means "no owners known" and leaves
    *get* unchanged in effect.
    """
    owners = field_sources if isinstance(field_sources, dict) else {}

    def _get(key: str) -> Any:
        if is_held_source(owners.get(key)):
            return None
        return get(key)

    return _get


def _merge_drivetrain(
    merged: "VehicleData",
    sources: list[tuple[str, "VehicleData"]],
    field_sources: dict[str, str] | None = None,
) -> None:
    """Union the additive drivetrain flags across channels and re-derive the
    EV/PHEV/ICE classification from the merged result.

    ``field_sources`` is the merge's per-field owner map; a field a held push
    source owns is read as absent, and a held source's own asserted flags are
    not counted, because the rule only ever adds and a hand-set link may point
    at the wrong car.
    """
    for name, value in drivetrain_from_evidence(
        held_blind_getter(lambda k: getattr(merged, k, None), field_sources),
        asserted_battery=any(
            vd.has_battery for n, vd in sources if n not in _HELD_PUSH_SOURCES
        ),
        asserted_combustion=any(
            vd.has_combustion for n, vd in sources
            if n not in _HELD_PUSH_SOURCES
        ),
    ).items():
        setattr(merged, name, value)


def _record(sink: dict[str, str] | None, channel: str, label: str) -> None:
    """Write a PII-free per-channel outcome into the diagnostics sink.

    Mirrors how this project already surfaces this class of thing (see the
    coordinator's ``_skoda_probe``): a short label under a stable key, no-op when
    there is no sink, so every existing caller is unaffected. Namespaced
    ``channel:`` because ``probe_outcomes`` otherwise holds per-READ entries, and
    the distinction between "this read walled" and "this whole channel dropped
    out" is the one #1827 needed and could not make.
    """
    if sink is not None:
        sink[f"channel:{channel}"] = label


async def gather_and_merge(
    primary_name: str,
    primary: "VehicleData",
    suppliers: list[tuple[str, Awaitable["VehicleData | None"]]],
    preferred: str | None = None,
    outcomes: dict[str, str] | None = None,
) -> "VehicleData":
    """Read supplementary channels concurrently and merge them onto ``primary``.

    The async layer over :func:`merge_channels` for the C1 multi-channel poll:
    ``primary`` is the already-fetched highest-trust snapshot (e.g. brand-native
    / MBB) and ``suppliers`` are ``(channel_name, awaitable→VehicleData|None)``
    read coroutines for read-only channels (EU Data Act portal, vw.de). They run
    concurrently; a supplier that raises or returns None is skipped (a read-only
    fallback failing must never sink the whole poll). Returns ``primary`` verbatim
    when there are no suppliers or none succeed — so single-channel polling is
    byte-for-byte unchanged. The merge keeps ``primary`` highest priority, so a
    read-only channel only ever fills gaps; command routing is untouched.
    """
    if not suppliers:
        return primary
    results = await asyncio.gather(
        *(awaitable for _name, awaitable in suppliers),
        return_exceptions=True,
    )
    # #1827 — this poll's channel set has to be EXCLUSIVE, not cumulative. A
    # channel that stops being offered at all — switched off, or its arming
    # failed so it never reaches ``suppliers`` — would otherwise leave its last
    # label standing for the life of the client, because ``probe_outcomes`` is
    # never cleared: the two ``= {}`` sites on it are lazy-init guards for
    # ``__new__``-built doubles, followed by ``.update()``
    # (api/base.py:620-624, api/porsche.py:486-487). A stale ``ok`` next to a
    # channel that is not even being attempted is worse than no label — it is
    # exactly the "an entry here does not date a poll" trap this change exists
    # to close, and leaving it would have planted a fresh one. Dropping the
    # namespace converts that false claim into an absence, and absence already
    # reads as "not attempted" under this scheme.
    #
    # Only ``channel:`` is dropped; the per-READ entries beside it belong to the
    # connector and are merged up separately. Consequence worth naming: the sink
    # is not VIN-namespaced (no key in it is), so on an entry with several cars
    # the labels describe the car merged last rather than all of them.
    #
    # Re-checked after the vw.de sole-mode path stopped REBINDING the sink
    # (vw_eu.py used to do ``self.probe_outcomes = dict(getattr(web, ...))`` on
    # every ``get_status``). That rebind was not a second mechanism for this job
    # and removing it does not make this one redundant — it reached exactly one
    # brand's one mode, it dropped the per-read entries along with the labels,
    # and it ran at a moment that has nothing to do with the channel set. On every
    # other primary — BFF, MBB, the EU-DP portal, Porsche, Škoda, companion — the
    # sink has only ever been created once and mutated in place, so this clearing
    # was already the only thing keeping a dropped channel's last label from
    # standing for the life of the client. It is now the only one on the vw.de
    # path too.
    #
    # Known gap, deliberately not papered over here: this sweep cannot run for an
    # entry whose LAST supplementary channel is switched off, because the
    # coordinator returns at coordinator.py:4152-4157 (``if not suppliers``)
    # before calling this function at all. Moving the sweep ahead of this
    # function's own ``if not suppliers`` return (above) would not help for the
    # same reason: the function is never entered. Such an entry keeps its final
    # labels; closing that needs a clear on the coordinator's early-return path,
    # which is its own change.
    if outcomes is not None:
        for _stale in [k for k in outcomes if k.startswith("channel:")]:
            del outcomes[_stale]

    sources: list[tuple[str, "VehicleData"]] = [(primary_name, primary)]
    for (name, _awaitable), res in zip(suppliers, results):
        if isinstance(res, BaseException):
            # #1827 — the skip itself used to be DEBUG-only, and that made a real
            # report undecidable: a stale batch value and a skipped live channel
            # produce the same download, because when every supplier is skipped
            # the ``len(sources) == 1`` return below hands back the primary and
            # the live-supersede rule never runs. Record it so the next person to
            # hit this answers the question by attaching a file instead of being
            # asked to turn on debug logging first (the #1712 lesson).
            #
            # TYPE only, never str(res): a message on this path can carry the
            # request URL, and on the authproxy path that URL has carried tokens.
            _record(outcomes, name, f"failed:{type(res).__name__}")
            _LOGGER.debug("supplementary channel %s failed, skipped: %s",
                          name, type(res).__name__)
            continue
        if res is None:
            # Distinct from a failure on purpose: "ran and had nothing" and "fell
            # over" are exactly the two cases #1827 could not tell apart.
            _record(outcomes, name, "no_data")
            continue
        _record(outcomes, name, "ok")
        sources.append((name, res))
    if len(sources) == 1:
        return primary
    # #1357 — per-VIN read priority. The per-field winner is the ORDER of this
    # list (merge_channels keeps sources[0] highest-trust and lets lower channels
    # only fill gaps). When the caller names a ``preferred`` channel, stable-sort
    # it to the front so it wins every field it carries while the others keep
    # filling the rest. ``list.sort`` is stable, so every other tie-break — and
    # thus the whole merge — is byte-for-byte identical to today when ``preferred``
    # is None/"auto" or names the channel already at the front.
    #
    # NOTE: the preference reorders EVERY field the channel carries, INCLUDING
    # position (lat/lon). The winning channel's ``position_captured_at`` travels
    # with it, so freshness is still surfaced — but a caller that prefers a channel
    # whose position is staler than another's will show the preferred channel's
    # older fix (the whole point of the option is "trust this channel", so this is
    # intended; the motivating case prefers the FRESHER channel).
    #
    # A held push source can never be preferred: at the front it would become
    # the base and own every field it carries, past every rule above.
    if preferred and preferred != "auto" and preferred not in _HELD_PUSH_SOURCES:
        sources.sort(key=lambda s: 0 if s[0] == preferred else 1)
    return merge_channels(sources)
