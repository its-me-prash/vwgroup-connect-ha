# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Coordinator for VW Group Connect — async polling via own CARIAD API client.

Data flow:
  CARIAD client polls VAG API → poll_loop pushes to HA via async_set_updated_data
  → asyncio.run_coroutine_threadsafe → async_set_updated_data → entities update.

Thread safety:
  _vehicles_lock (threading.Lock) guards self.vehicles.
  CARIAD client (async) writes vehicles dict; HA entities read via coordinator data.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import threading
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CONF_BRAND,
    CONF_COUNTRY,
    CONF_ENABLE_PUSH_AUDI_VW,
    CONF_ENABLE_PUSH_FCM,
    CONF_ENABLE_PUSH_MQTT,
    CONF_ENABLE_REVERSE_GEOCODING,
    CONF_FORCE_PPE_CLIMATE,
    CONF_BATTERY_NOMINAL_KWH,
    CONF_FUEL_TANK_CAPACITY,
    CONF_KEEP_RAW_DATASETS,
    CONF_MBB_COMMAND_CHANNEL,
    CONF_MBB_COMMAND_FALLBACK,
    CONF_MBB_COMMANDS_BLOCKED_REASON,
    CONF_MEB_COMMANDS_UNAVAILABLE,
    CONF_PASSWORD,
    CONF_READ_ONLY,
    CONF_SCAN_INTERVAL,
    CONF_STALE_THRESHOLD_HOURS,
    CONF_SPIN,
    CONF_SPIN_BY_VIN,
    CONF_USERNAME,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STALE_THRESHOLD_HOURS,
    MAX_STALE_THRESHOLD_HOURS,
    MIN_STALE_THRESHOLD_HOURS,
    DOMAIN,
    EVENT_PUSH,
    advised_scan_interval_from_budget,
)
from homeassistant.helpers import device_registry as dr
from .cariad._channel_merge import (
    _BATCH_SOURCES,
    _HELD_PUSH_SOURCES,
    is_held_source,
    never_counts_as_live,
)
from .cariad._error_reporter import ErrorRingBuffer, record_error
from .cariad._reporter_pipeline import (
    ensure_error_reporter_issue,
    ensure_unexpected_keys_issue,
)
from .cariad._unexpected_keys import UnexpectedField, detect_unexpected
from .cariad._util import mask_email, mask_vin
from .cariad.exceptions import CommandFailureReason, CommandProfile
from .cariad.models import VehicleData

_LOGGER = logging.getLogger(__name__)

# #2272 — the continuous feed's no-data bookkeeping on the EU Data Act portal
# object (cariad/auth/_eu_data_act.py ``_note_no_data`` / ``_note_data_ok``).
# A one-time export fetch must leave it as the feed left it.
_PORTAL_FEED_STATE = (
    "last_no_data_reason", "last_no_data_at", "no_data_count", "last_snapshot_at",
)


def _portal_scraper_session(client: Any, shared: Any) -> Any:
    """The session that holds this entry's portal cookies.

    Since #1793 the portal logs in on a jar-isolated per-entry session, so the
    scraper must ride that one. On the shared session it carried no portal
    cookie after a restart, every kickoff check answered 401 and the
    session-expired repair opened on each startup.
    """
    return getattr(client, "_portal_session", None) or shared


def _age_s(raw: Any) -> float | None:
    """Seconds since ``raw`` (datetime or ISO string), or None. (#1688)

    Split out of :func:`_capture_age_s` so an age can be measured for a stamp
    that is NOT ``last_seen_at`` — the portal's own ``last_snapshot_at``, which
    answers a different question: not "when did the car record this" but "when
    did the portal last hand us anything".
    """
    if isinstance(raw, datetime):
        ts = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    elif isinstance(raw, str) and raw:
        try:
            ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    else:
        return None
    return (datetime.now(tz=timezone.utc) - ts).total_seconds()


# #1688 — readings whose CHANGE proves the feed is live. Deliberately a small,
# movement-shaped set: a value that only a driven, charged or opened car alters.
# A config echo (a target temperature, a charge limit) can change without the
# car reporting anything new, so none of those belong here.
_LIVENESS_FIELDS: tuple[str, ...] = (
    "odometer_km",
    "mileage_km",
    "battery_soc",
    "fuel_level",
    "electric_range_km",
    "combustion_range_km",
    "charging_state",
    "is_charging",
    "plug_connected",
    "doors_locked",
    "position_lat",
    "position_lon",
)


def _values_moved(
    previous: dict[str, Any] | None, current: dict[str, Any],
) -> str | None:
    """Name a reading that CHANGED between two polls, or None. (#1688)

    Used one-directionally: a change proves the data is live and overrides a
    frozen capture stamp, while no change proves nothing at all (a parked car
    repeats its readings for days, and that case must keep relying on the
    capture age or a genuinely dead feed would stop being reported).

    Returns the field name rather than a bool so the debug line can say WHICH
    reading moved — without printing the values, which include a position.
    """
    if not isinstance(previous, dict):
        return None
    # A reading relayed by a held push source (a dongle through a phone app)
    # says nothing about whether the car's own feed is alive: it changes after
    # every trip while the portal can be frozen for days. Counted here, one
    # such change would clear the stale-data Repair this rule exists to keep
    # honest, and the owner flipping back to the batch would do it again.
    # A gap-fill-only source (Tibber) is skipped for the same reason; a batch
    # value still counts, so the test is ``never_counts_as_live``, not "not batch".
    prev_owners = previous.get("field_sources")
    cur_owners = current.get("field_sources")

    def _held(owners: Any, key: str) -> bool:
        return isinstance(owners, dict) and never_counts_as_live(owners.get(key))

    for key in _LIVENESS_FIELDS:
        if key not in previous or key not in current:
            continue
        if _held(prev_owners, key) or _held(cur_owners, key):
            continue
        before, now = previous.get(key), current.get(key)
        if before is None or now is None:
            continue
        if before != now:
            return key
    return None


#: Side maps that describe WHERE a snapshot value came from and WHEN the car
#: captured it. They are ordinary keys in the snapshot dict, which is why the
#: gap-fill below has to treat them specially.
_PROVENANCE_MAPS = (
    "field_sources", "field_captured_ts", "field_source_leaf", "field_carried_since",
    "field_captured_inherited",
)


def _release_held(data: dict[str, Any], keys: list[str]) -> None:
    """Remove a held push source's side-map entries for *keys*, in place.

    For a field whose held value was just replaced by one of this car's own
    (the value itself is the caller's business). Without this the new value
    would keep the dongle's name and capture time. The held source's token
    leaves ``source_channel`` once it owns no field any more.
    """
    for name in (*_PROVENANCE_MAPS, "ambiguous_fields"):
        entries = data.get(name)
        if isinstance(entries, dict):
            for key in keys:
                entries.pop(key, None)
    owners = data.get("field_sources")
    if isinstance(owners, dict) and any(
        is_held_source(src) for src in owners.values()
    ):
        return
    channel = data.get("source_channel")
    if isinstance(channel, str):
        data["source_channel"] = "+".join(
            t for t in channel.split("+") if t and t not in _HELD_PUSH_SOURCES
        ) or None


_SOC_FLAGS = frozenset(
    {"battery_soc_from_hv", "battery_soc_ts_paired"}
)


def _gap_fill_from_export(
    current: dict[str, Any], hist: dict[str, Any]
) -> list[str]:
    """Fill empty fields in *current* from *hist*, provenance included.

    Returns the keys that were filled, so the caller can report whether the
    import gained anything.

    #1780 (@kmeinderink) — the provenance is the point of this function. A
    sensor's freshness attributes are built from the two side maps above:
    ``field_sources`` has to name ``eu_data_act`` before anything is added at
    all, and then ``field_captured_ts`` supplies ``data_captured_at`` and turns
    ``freshness_source`` from "dataset" into "point". Because those maps are
    themselves keys in the snapshot, the original loop skipped them whole on any
    car that already had a live feed: ``current["field_sources"]`` was not None,
    so nothing merged into it, and every imported value arrived anonymous and
    impossible to date. He measured that, and it is also why I told him the
    attributes would be there when they were not.

    The entries are copied per filled key and never as a whole map: for every
    other field those maps describe the LIVE feed, so replacing them wholesale
    would relabel live readings as imported.

    A live value is never clobbered, which is the rule this whole import rests
    on, and an entry already present in the destination map is left alone.

    A value owned by a held push source is not a live value in that sense. It
    is a dongle reading on loan, gone again once its hold time is over or the
    link is removed, and the next poll takes it out of the cached snapshot
    anyway. Left standing here it would turn the export's own reading away,
    and the field would end up empty where the import alone had filled it. So
    such a field counts as empty, and the held source's entries for it leave
    the side maps before the export's are copied in.
    """
    owners = current.get("field_sources")
    held_owned = {
        key for key, src in owners.items() if is_held_source(src)
    } if isinstance(owners, dict) else set()
    filled: list[str] = []
    released: list[str] = []
    for key, val in hist.items():
        if val is None or key in _PROVENANCE_MAPS or key in _SOC_FLAGS:
            continue
        if key in held_owned:
            current[key] = val
            filled.append(key)
            released.append(key)
        elif current.get(key) is None:  # never clobber a live value
            current[key] = val
            filled.append(key)
    # #2096 — the SoC flags describe the export's SoC: they go with it, and
    # never next to a live SoC. They get no import mark, because reconcile
    # carries them with the SoC itself. ``battery_soc_from_hv`` is sticky in
    # reconcile (the car sends the HV pair), so an export can set it but
    # never clear it.
    if "battery_soc" in filled:
        if hist.get("battery_soc_ts_paired") is True:
            current["battery_soc_ts_paired"] = True
        else:
            current.pop("battery_soc_ts_paired", None)
        if hist.get("battery_soc_from_hv") is True:
            current["battery_soc_from_hv"] = True
    if released:
        _release_held(current, released)
    for name in _PROVENANCE_MAPS:
        if name == "field_carried_since":
            continue  # #1917 — a carried mark is rebuilt per poll, never imported
        source = hist.get(name)
        if not isinstance(source, dict):
            continue
        dest = current.get(name)
        if not isinstance(dest, dict):
            dest = {}
            current[name] = dest
        for key in filled:
            if key in source and key not in dest:
                dest[key] = source[key]
    # #1780 — mark which keys this one-time export filled, so reconcile() can
    # carry them forward across polls (even the volatile/security fields kept out
    # of CARRY_FORWARD_FIELDS) while the live feed has not delivered them, and
    # drop the mark the moment a live reading arrives.
    if filled:
        marker = current.get("field_imported_from_export")
        if not isinstance(marker, list):
            marker = []
        current["field_imported_from_export"] = sorted(set(marker) | set(filled))
    return filled


_ENUM_OPTIONS: dict[str, frozenset[str]] | None = None


def _enum_options_by_data_key() -> dict[str, frozenset[str]]:
    """Each enum sensor's data key mapped to the states it will accept.

    Read from the sensor descriptors themselves rather than restated here, so an
    enum sensor added later is covered without anyone having to remember a second
    list — the completeness of this map is the whole point of it. ``sensor``
    imports this module, so the import is deferred and the result cached.
    """
    global _ENUM_OPTIONS  # noqa: PLW0603
    if _ENUM_OPTIONS is None:
        from .sensor import SENSOR_DESCRIPTIONS  # noqa: PLC0415

        # Bound to locals before the test, deliberately: a truthiness check on
        # ``getattr(desc, "options", None)`` does not narrow ``desc.options``
        # for the type checker, because it is a different expression. Strict
        # mypy rejected the comprehension form for exactly that reason.
        mapping: dict[str, frozenset[str]] = {}
        for desc in SENSOR_DESCRIPTIONS:
            options = getattr(desc, "options", None)
            data_key = getattr(desc, "data_key", None)
            if options and data_key:
                mapping[data_key] = frozenset(options)
        _ENUM_OPTIONS = mapping
    return _ENUM_OPTIONS


def normalize_enum_states(data: dict[str, Any]) -> None:
    """Fold every enum-sensor value in ``data`` onto its declared options.

    #1739 (@awood-ops) — Home Assistant does not degrade an out-of-vocabulary
    enum state to "unavailable"; it refuses to add the entity at all, with
    ``Error adding entity … provides state value 'X', which is not in the list of
    options``. So a value that misses by case costs the whole sensor.

    This has to run on **every** path that reaches the entities, not only on a
    poll. The cache restore during setup hands a stored snapshot straight to the
    platforms so they show recorded values instead of sitting unknown, and it
    deliberately does not enrich — enrichment only runs on a poll that parsed
    vehicle data. Since ``VEHICLE_CACHE_VERSION`` has never been bumped, a
    snapshot written before a given normaliser existed is still loaded verbatim
    today. That combination is how an upper-case ``DISCONNECTED`` reached an
    options list of two lower-case tokens on 5.1.3, at setup, before any poll.

    Folding to ``None`` rather than guessing is deliberate: an unrecognised token
    means we do not know the state, and inventing one would be worse than an
    unavailable sensor. All five options lists are lower-case, which is checked
    by a test so this ``lower()`` cannot quietly start destroying a value.

    **Why the call site in the cache restore is a bare one-liner.** Two existing
    guards box that block in from both sides. One requires ``_redecide_stale`` to
    appear within six lines after the line that flags a snapshot as restored; the
    other within four lines before the line that publishes it, so that a reader
    of either end sees the re-decide. An explanatory comment at that call site
    pushes the re-decide out of one window or the other and fails a test, which
    is why the explanation lives here instead. Note also that those guards scan
    for their anchors across the whole module and skip only ``#`` comments — so
    prose must not quote either anchor verbatim, or the documentation becomes a
    phantom third site with no re-decide after it. That cost a run to find.

    The call also sits *before* the re-decide rather than after: the two touch
    disjoint fields (this one the five enum keys, that one only ``data_stale``),
    so the order is immaterial, and this way the re-decide stays adjacent to the
    line it guards. Do not "tidy" either of those back.
    """
    for key, allowed in _enum_options_by_data_key().items():
        value = data.get(key)
        if value is None:
            continue
        folded = str(value).strip().lower()
        data[key] = folded if folded in allowed else None


# #1917 — a batch channel hands us a FILE whose contents can be hours or days
# older than the delivery; every other channel reads the car through a live
# session. Both real tokens of that family carry this marker (``eu_data_act`` as
# the merge contributor, ``data_act_portal`` as the auth strategy), so matching
# the marker rather than listing tokens is what keeps a future variant covered.
#
# The asymmetry is deliberate: a new BATCH channel misread as live would weaken
# the guard below, while a new LIVE channel misread as batch would re-open the
# 82-hour verdict this exists to end. The marker catches the family that keeps
# growing variants, and anything unrecognised stays on the old path.
_BATCH_CHANNEL_MARKERS: Final[tuple[str, ...]] = ("data_act",)


def _has_live_contributor(data: dict[str, Any]) -> bool:
    """True when a channel other than a batch export supplied a value for this car.

    ``source_channel`` is the "+"-joined set of tokens that actually contributed
    (``cariad/_channel_merge.py``), so a merged car names every channel behind it.

    Absent, blank or not a string returns **False**, which keeps the behaviour
    that predates #1917: a car we cannot classify stays on the old path rather
    than being moved silently onto the new one.

    A held push source is not a live contributor either. It relays a reading
    that can be days old and never sets ``last_seen_at``, so counting it would
    let that anchor outvote the batch stamps on a car whose only read path is
    the batch, which is the very case the anchor must not decide. A
    gap-fill-only source (Tibber) neither: no capture stamp, no ``last_seen_at``.
    """
    raw = data.get("source_channel")
    if not isinstance(raw, str) or not raw.strip():
        return False
    return any(
        tok
        and not never_counts_as_live(tok)
        and not any(marker in tok for marker in _BATCH_CHANNEL_MARKERS)
        for tok in (part.strip().lower() for part in raw.split("+"))
    )


def _last_seen_is_live_clock(data: dict[str, Any]) -> bool:
    """True when ``last_seen_at`` is a live channel's clock rather than a batch one.

    #1917 (@tdrieshof, @InfObject) — the merge records which channel supplied
    the newest ``last_seen_at`` (``field_sources["last_seen_at"]``), so that is
    the evidence to ask. The set of contributors is only a proxy: a live channel
    that sent nothing but master data (a model name) made it say "live" while
    the clock still came from the EU Data Act portal.

    A usable owner (a non-blank string) decides: live unless it is a batch
    source, a held push source or a gap-fill-only source. With no usable owner
    (an old cache entry, a damaged value) it falls back to the contributor
    proxy, which is the behaviour from before the owner was consulted.
    """
    owners = data.get("field_sources")
    owner = owners.get("last_seen_at") if isinstance(owners, dict) else None
    if isinstance(owner, str) and owner.strip():
        tok = owner.strip().lower()
        return (
            tok not in _BATCH_SOURCES
            and not any(marker in tok for marker in _BATCH_CHANNEL_MARKERS)
            and not is_held_source(tok)
            and not never_counts_as_live(tok)
        )
    return _has_live_contributor(data)


# Stamps that exist for the diagnostics only (#1881). The age verdict takes the
# NEWEST stamp of the map, so a fresh climate stamp beside an 82 h odometer
# would make the whole car read as fresh. They stay in ``field_captured_ts``
# (the per-sensor ``data_captured_at`` attribute and the diagnostics dump read
# them) and are left out here.
_AGE_IGNORED_STAMPS = frozenset({"climatisation_state", "climatisation_reason"})


def _capture_age_basis(data: dict[str, Any]) -> tuple[float | None, str | None]:
    """``(age_seconds, basis_key)``: the capture age and the field that set it. (#1917)

    The age is exactly what :func:`_capture_age_s` documents; ``basis_key`` is
    the ``field_captured_ts`` key whose stamp produced it, or ``"last_seen_at"``
    when that clock decided (the live-clock branch where it is strictly newer
    than every stamp, and the fall-through that reads it). It is None when the
    age is None. Among equal ages the lexicographically smallest key wins, so
    the answer does not depend on dict order. Stamps left out of the age (a held
    push source's, :data:`_AGE_IGNORED_STAMPS`, unparseable ones) can never be
    the basis.
    """
    stamps = data.get("field_captured_ts")
    if isinstance(stamps, dict):
        # A stamp on a field a held push source owns dates a relayed dongle
        # reading, not the car's feed. Left in, the newest stamp would be that
        # reading after every trip and a feed frozen for days would read as
        # minutes old. Same reasoning as the dongle "Datenstand" note at the
        # fall-through below; judged by the field's CURRENT owner, because the
        # stamp map itself carries no channel.
        owners = data.get("field_sources")
        if isinstance(owners, dict):
            stamps = {
                k: v for k, v in stamps.items()
                if not is_held_source(owners.get(k))
            }
        stamps = {k: v for k, v in stamps.items() if k not in _AGE_IGNORED_STAMPS}
        # No emptiness test on the map itself: it would be redundant. An empty
        # map and a map whose every stamp is unparseable both yield an empty
        # ``ages``, and the guard below already falls through for that — a
        # mutation run proved the extra condition unreachable.
        ages = [
            (a, str(k)) for k, v in stamps.items()
            if (a := _age_s(v)) is not None
        ]
        if ages:
            # A future-dated stamp yields a NEGATIVE age, and a negative value
            # wins min() outright: one broken clock among seventy would silence
            # the verdict for the other sixty-nine. Measured before this guard
            # existed: {+6 h, 90 h, 95 h} answered -6.0 h, so data_stale read
            # false on a feed that had been frozen for four days.
            #
            # So the newest capture is taken from the stamps that are NOT in the
            # future. Only when EVERY stamp is future-dated does the negative
            # answer stand -- that is the deliberate #465 behaviour, where a car
            # whose clock runs ahead raises no false alarm, and it is kept
            # because then there is no sane stamp to prefer over it.
            sane = [t for t in ages if t[0] >= 0]
            # smallest age == newest capture; (age, key) orders an exact tie by
            # the smaller field key, so the field named for it is deterministic.
            stamp_age, stamp_key = min(sane) if sane else min(ages)

            # #1917 (@InfObject) — he diagnosed the remaining half himself and
            # his reading was right: on a car where the map holds ONE entry,
            # "newest entry of the map" and "oldest thing we know" are the same
            # number, and it beat a ``last_seen_at`` that was better evidence.
            # His car: one portal stamp for target_soc at ~82.5 h against a
            # ``last_seen_at`` of ~16.3 h from a live channel, so the verdict
            # dated the whole merged vehicle at 82 h.
            #
            # Why the map is mostly the batch clock: ``field_captured_ts`` is
            # written by the EU Data Act mapper for the values it asks to record
            # (battery level, odometer, range, target charge level, charging
            # and plug state, fuel level, closures and a few more). The climate
            # state and reason are stamped too (#1881) but are left out of the
            # age verdict above. The vw.de status mappers stamp their values
            # with the body's ``carCapturedTimestamp`` as well. While that live
            # channel contributes, the branch below compares those stamps with
            # the live clock like the others. After the channel stops answering,
            # ``reconcile`` carries its values forward. Of those, only the battery
            # level keeps its stamp (the car's own capture time, so it never makes
            # the car look fresher than it is); the other carried values lose
            # theirs and drop out of the map. Values a one-time export filled in
            # are a separate case and keep their stamp when carried (#1780).
            # ``last_seen_at`` is written by eight channels. So a stamp
            # from the map may only override ``last_seen_at`` when that clock is
            # itself batch; where a live channel contributed, the fresher of the
            # two wins. The original portal-only case is untouched, because
            # there every contributor is batch and the stamp still decides.
            #
            # Whether ``last_seen_at`` is a live clock is read from its recorded
            # owner, ``field_sources["last_seen_at"]`` (#1917, @tdrieshof): a
            # live channel that sent only master data must not turn a portal
            # date into a live one. Only a snapshot without a usable owner (an
            # old cache) falls back to the contributor set, which is a proxy
            # and no guarantee. ``reconcile`` keeps the owner with the value
            # when it carries or keeps ``last_seen_at``.
            #
            # Deliberately NOT done here, both from the same comment on #1917:
            # the map is not dropped (it is right for the case it was built
            # for), and the age THRESHOLD is not touched — that is the open half
            # of the original report, and mixing a correctness fix with a tuning
            # decision would make both harder to judge.
            if _last_seen_is_live_clock(data):
                live_age = _age_s(data.get("last_seen_at"))
                if (
                    live_age is not None and live_age >= 0
                    and stamp_age >= 0 and live_age < stamp_age
                ):
                    # strictly newer: on an exact tie the stamp field stays
                    return live_age, "last_seen_at"
            return stamp_age, stamp_key
    # ``data_captured_at`` is deliberately NOT consulted. The My Porsche
    # overview stamp can lag individual readings. The KWP2000 dongle
    # documents its sync as refreshing "only when the car is driven / on
    # ignition". Anchoring the verdict on it would flag every dongle car parked
    # longer than the threshold, which is a parked car rather than a frozen
    # feed: the indicator exists to say the feed broke, not that the owner took
    # the train. Prash's decision, 2026-10-28. The dongle still surfaces that
    # stamp as the per-sensor *Data captured at* attribute, where it answers the
    # question it can actually answer.
    seen_age = _age_s(data.get("last_seen_at"))
    return seen_age, ("last_seen_at" if seen_age is not None else None)


def _capture_age_s(data: dict[str, Any]) -> float | None:
    """Seconds since the car itself captured the data, or None.

    #1917 (@tdrieshof, @HeinMelissen) — this used to read ``last_seen_at`` and
    its own docstring called that "the car's own data was captured". Measured on
    a portal-only Audi Q6 e-tron: the car was at 38 %, Home Assistant showed
    56 %, and nothing said the reading was two days old. The old anchor read
    about 22 hours where the newest per-field capture read about 47.

    #1950 (@Adcad1970) — and this paragraph used to explain that gap WRONGLY, by
    saying ``last_seen_at`` is "when the delivery was last seen". It is not a
    delivery clock. Every writer of it in this tree takes a CAPTURE stamp and
    none takes a poll time: ``compute_connection_state``
    (``cariad/_util.py``, freshest ``carCapturedTimestamp`` across sub-objects),
    ``_eu_data_act.py`` (freshest per-point capture or the vehicle's own capture
    field, capped to the odometer's own capture by #529),
    ``_data_act_scraper.py``, ``skoda_official.py`` and
    ``_website_authproxy.py`` (advance-only to a supplementary channel's
    freshest read). What makes it the wrong clock for THIS verdict is which
    capture it is: the freshest stamp known for the car, from any of those
    sources, which can be hours newer than the values actually surfaced. So the
    verdict was anchored on a real capture time — just not on the capture time
    of the data it was judging.

    **The capture time was already in the snapshot.** ``field_captured_ts`` is a
    documented provenance map (see ``_PROVENANCE_MAPS``); it already supplies the
    per-sensor ``data_captured_at`` attribute and flips ``freshness_source`` from
    "dataset" to "point". The per-sensor attributes knew the capture time while
    the staleness verdict did not. This function now looks at it.

    Preference, best evidence first:

    1. the **newest** entry of ``field_captured_ts`` — "when did the car last
       capture anything". A carried-forward field keeps its OLD stamp, which is
       the point: if every field is carried forward, every stamp is old, the
       newest is old, and the verdict fires.
    2. ``last_seen_at`` — the car's freshest capture across channels, i.e. the
       previous behaviour, so a channel that records no per-field capture time
       is unchanged.

    ``data_captured_at`` is deliberately NOT a step in this chain; the comment at
    the fall-through says why a dongle's "Datenstand" must not decide this.

    Parsing is delegated to :func:`_age_s`, which handles both a ``datetime``
    and an ISO string and returns None for anything else — so a missing or
    unparseable stamp falls through to the next source rather than flagging.
    A future-dated OCU clock still raises no false alarm (#465), but it can no
    longer mask sane stamps beside it: among many stamps the future-dated ones
    are ignored, and the negative age only stands when every stamp is one.

    The logic lives in :func:`_capture_age_basis`, which also says WHICH field
    set the age (#1917); this function returns its age and nothing else.
    """
    return _capture_age_basis(data)[0]


def _freshest_capture_age(
    current: dict[str, Any], previous: Any,
) -> tuple[float | None, str | None, str | None]:
    """``(age_s, basis_field, basis_source)`` of the fresher of two snapshots. (#1917)

    #1431 — the previous (advance-only held) snapshot wins only when its age is
    known and strictly smaller than this poll's, or when this poll has none.
    The basis field and its source token (``field_sources[basis]``) are read
    from the SAME snapshot that won, so the repair never names a field of one
    snapshot with the age of the other. The source is None unless it is a
    non-blank string.
    """
    snap = current
    age, basis = _capture_age_basis(current)
    if isinstance(previous, dict):
        prev_age, prev_basis = _capture_age_basis(previous)
        if prev_age is not None and (age is None or prev_age < age):
            snap, age, basis = previous, prev_age, prev_basis
    owners = snap.get("field_sources")
    source = owners.get(basis) if isinstance(owners, dict) and basis else None
    if not (isinstance(source, str) and source.strip()):
        source = None
    return age, basis, source


# Stage-0 EU-DA observability — map the portal connector's ``last_no_data_reason``
# to the user-facing portal-health enum. The reasons are set in
# ``_eu_data_act.py`` (no_request / no_content / empty); "" means data flowed.
_PORTAL_HEALTH_BY_REASON: dict[str, str] = {
    "no_request": "waiting_for_portal_data",  # no customised data request set up yet
    "no_content": "empty_snapshots",          # car asleep → only *_no_content_found.zip
    "empty": "delivery_not_ready",            # listing/metadata empty or not yet ready
    "portal_error": "portal_error",           # VW-side portal outage/throttle (5xx/429)
}
PORTAL_HEALTH_STATES = (
    "ok", "waiting_for_portal_data", "empty_snapshots", "delivery_not_ready",
    "portal_error", "stale",
)


def _portal_health(
    data: dict[str, Any], reason: str, age_s: float | None, stale_threshold_s: float | None,
) -> str:
    """Classify the EU Data Act portal feed's health for one vehicle.

    ``ok`` when data flowed and is within the staleness floor; ``stale`` when the
    poll succeeds but the car's own capture time has frozen past the floor (a
    lapsed feed presenting old data as live); otherwise the specific no-data
    reason from the connector. Distinguishes "the portal is stale/empty" from
    "the integration is broken", which is the whole point of the sensor.
    """
    # The portal connector's own ``last_no_data_reason`` is authoritative. When
    # EU-DA is a SUPPLEMENTARY channel the merged ``data`` comes from the primary
    # (BFF / vw.de) and carries no ``no_data`` flag, so gating the reason behind
    # ``data["no_data"]`` mis-read a portal that had never delivered as ``ok``
    # (#1273 @riteman: source_channel=website_authproxy, no snapshot ever received,
    # yet the health sensor said ``ok``). Honour the reason directly.
    if reason in _PORTAL_HEALTH_BY_REASON:
        return _PORTAL_HEALTH_BY_REASON[reason]
    if data.get("no_data"):
        return _PORTAL_HEALTH_BY_REASON.get(reason, "waiting_for_portal_data")
    if (
        age_s is not None
        and stale_threshold_s is not None
        and age_s >= stale_threshold_s
    ):
        return "stale"
    return "ok"
# Drop-anchored poll scheduling for EU Data Act portal entries. The portal
# delivers on its own ~15-min cadence; anchoring the next poll to the newest
# snapshot's capture time (+ a short delivery buffer) instead of a fixed offset
# from the last poll catches each drop shortly after it lands and retries fast
# when one is overdue — bounded so it can never poll faster than the floor or
# slower than the user's configured interval.
_DROP_BUFFER_S = 60
_DROP_RETRY_S = 60
# #1850 — how many consecutive overdue polls the fast retry is worth.
#
# The retry above is for a drop that is LATE: polling again in a minute catches
# a snapshot that is about to land, which is the whole point of aligning. It is
# not for a drop that is NOT COMING. On an entry whose portal feed has stopped,
# every poll finds the anchor unmoved, so the "overdue" branch fires forever and
# the clamp pins the cadence at the floor — for as long as the feed stays down,
# regardless of what the user configured. @indigomejor measured that: a
# ``scan_interval`` of 10 minutes polling every 3.4 minutes for three days,
# ~17/hour, ending in an account-level lockout. Raising the interval could not
# help, because the interval was only ever the upper bound.
#
# So the fast retry gets a budget. After this many consecutive overdue polls
# with no fresh capture, the configured interval is handed back; the first drop
# that actually lands resets the budget and alignment resumes. Three keeps the
# behaviour the alignment exists for (a drop one or two polls late is still
# caught quickly) and drops the behaviour nobody asked for.
_DROP_RETRY_MAX_STREAK = 3


# How far the capture anchor must move forward to count as a drop having landed.
#
# It cannot be an equality test. The poll loop does not keep the car's own
# ``last_seen_at``; it rebuilds the anchor as ``now - capture_age``, and the
# ``now`` it subtracts from is a different ``datetime.now()`` call than the one
# inside the age helper. So a feed that is completely frozen still yields a
# slightly different anchor on every poll — measured at a few microseconds — and
# an ``!=`` comparison reads every one of those as a fresh drop. That reset the
# streak on every poll, which left the budget below permanently unspent and the
# cadence pinned at the floor exactly as before. One second is orders of
# magnitude above that jitter and orders of magnitude below a real drop, which
# arrives on the portal's ~15-minute cadence.
_DROP_ANCHOR_ADVANCE_S = 1.0


def _retry_5xx_snapshot(client: Any) -> dict[str, Any]:
    """#1973 — the client's 5xx retry memory for the vehicle cache, or ``{}``.

    A brand client without the memory (Porsche, VW NA, companion), a double, or
    a failing export all give ``{}``: this runs inside the debounced save and
    must never stop the vehicle snapshot from being written.
    """
    export = getattr(client, "export_5xx_memory", None)
    if not callable(export):
        return {}
    try:
        out = export()
    except Exception:  # noqa: BLE001
        return {}
    return out if isinstance(out, dict) else {}


def _charge_ledger_snapshot(client: Any) -> dict[str, Any]:
    """#2077 — the client's charged-energy counts for the vehicle cache, or
    ``{}``. Same contract as ``_retry_5xx_snapshot``: a client without counts
    or a failing export never stops the vehicle snapshot from being written.
    """
    export = getattr(client, "export_charge_ledger", None)
    if not callable(export):
        return {}
    try:
        out = export()
    except Exception:  # noqa: BLE001
        return {}
    return out if isinstance(out, dict) else {}


def _history_fields_for(client: Any, parsed: dict[str, Any]) -> dict[str, Any]:
    """#2077 — the legacy charging-history fields this client may write.

    The legacy history total is a sum over the last 50 sessions, the same window
    problem as the statistics endpoint. A client that counts the charged energy
    itself (``charging_total_kwh``) owns the total, so the history must not
    write a second, different series into the same clamped field. Looked up
    on the client's type, so a test double's auto-created attribute does not
    count as a client that counts.
    """
    if callable(getattr(type(client), "charging_total_kwh", None)):
        return {k: v for k, v in parsed.items() if k != "total_charged_energy_kwh"}
    return parsed


def _drop_anchor_advanced(
    previous: datetime | None, current: datetime | None,
) -> bool:
    """True when the capture anchor moved forward enough to be a new snapshot.

    Deliberately one-directional: an anchor that goes *backwards* (a corrected
    clock, a car leaving the entry and taking the freshest capture with it) is
    not a drop, so it must not refill the retry budget.
    """
    if current is None:
        return False
    if previous is None:
        return True
    return (current - previous).total_seconds() > _DROP_ANCHOR_ADVANCE_S


def _drop_overdue(
    interval_s: int, newest_capture_at: datetime | None, now: datetime,
) -> bool:
    """True when the next portal drop is already later than expected.

    Shared by the scheduler and its caller so the streak is counted against the
    same condition the sleep is computed from, rather than against a second copy
    of the arithmetic that could drift away from it.
    """
    if newest_capture_at is None:
        return False
    target = newest_capture_at + timedelta(seconds=interval_s + _DROP_BUFFER_S)
    return (target - now).total_seconds() <= 0


def _drop_anchored_sleep_s(
    interval_s: int, newest_capture_at: datetime | None, now: datetime, floor_s: int,
    overdue_streak: int = 0,
) -> float:
    """Seconds to sleep until the next expected portal drop.

    Anchored to ``newest_capture_at + interval + buffer``; a drop already overdue
    (``<= now``) collapses to a short retry. The result is clamped to
    ``[floor_s, interval_s]`` so alignment can never poll faster than the floor
    nor slower than the configured interval. With no capture time it is a no-op
    (returns ``interval_s``).

    ``overdue_streak`` is how many consecutive polls have found the drop overdue
    without a fresh capture arriving. Once it reaches
    ``_DROP_RETRY_MAX_STREAK`` the fast retry has stopped paying for itself and
    the configured interval is returned instead — see that constant for why.
    """
    if newest_capture_at is None:
        return float(interval_s)
    if _drop_overdue(interval_s, newest_capture_at, now):
        if overdue_streak >= _DROP_RETRY_MAX_STREAK:
            # Through the same clamp as every other path: an early return of a
            # bare ``interval_s`` would hand back a sleep BELOW ``floor_s``
            # whenever the configured interval is shorter than the floor, which
            # is the one promise this function's docstring makes.
            return max(float(floor_s), float(interval_s))
        remaining = float(_DROP_RETRY_S)  # drop overdue → poll again soon
    else:
        target = newest_capture_at + timedelta(seconds=interval_s + _DROP_BUFFER_S)
        remaining = (target - now).total_seconds()
    return max(float(floor_s), min(remaining, float(interval_s)))


_PORTAL_5XX_BACKOFF_S = (300, 900, 1800)  # 5 / 15 / 30 min


def _portal_5xx_backoff_s(streak: int) -> float:
    """Escalating minimum sleep during a sustained EU-DA portal 5xx outage.

    ``streak`` 0 → 0.0 (no floor raised). 1→5 min, 2→15 min, 3+→30 min (saturates).
    Layered ON TOP of the drop-anchored scheduler: without it, a stale capture
    anchor collapses the sleep to ``_DROP_RETRY_S`` (~60 s) and we poll VW's portal
    every minute for hours during its own 5xx outage. This adopts TommiG1's
    5/15/30 min spacing, which also cuts our 429-throttle risk while VW is down."""
    if streak <= 0:
        return 0.0
    return float(_PORTAL_5XX_BACKOFF_S[min(streak, len(_PORTAL_5XX_BACKOFF_S)) - 1])


def _is_selfhealing_poll_error(err: object) -> bool:
    """True for a poll error that must NOT be escalated to the public Error
    Reporter, because it self-heals and is not our bug:

    - a transient VW-backend 5xx (``UpstreamUnavailableError`` or an ``APIError``
      with ``status >= 500``), or
    - a status-0 transient NETWORK error — DNS timeout / connection refused /
      mid-stream disconnect — which ``base._request`` tags ``"transient:"`` in the
      ``APIError`` body after its own retries, or at once for a call that is
      sent once (a command, #2241). (#814 was exactly a
      "Timeout while contacting DNS servers" on a user's Home Assistant host.)
    - a 429 (#933) — either the backend throttling us or, more often, our OWN
      client-side account cooldown, which ``base._request`` raises as a
      synthetic ``APIError(429, …, "rate-limit lockout active …")``. Our own
      protective pause is by definition not a backend failure and expires on its
      own, so escalating it to the public Error Reporter was pure noise.

    Auth-interaction errors are de-escalated separately (they trigger reauth).
    """
    from .cariad.exceptions import (  # noqa: PLC0415
        APIError,
        TokenRefreshRetryError,
        UpstreamUnavailableError,
    )

    # #1959 — a RAW transient network exception, not yet wrapped in an APIError.
    #
    # Every branch below tests an ``APIError``, and the status-0 branch
    # additionally requires the ``"transient:"`` tag that only
    # ``base._request`` writes. Five of the fifteen clients do not go through
    # it — PlugAndPlay/WCG (the dongle cloud), Porsche, Skoda-official and
    # VW-NA all build their own request path — so on those a connection reset
    # arrives here as a bare ``ClientConnectorError``, matches nothing, and is
    # escalated to the public Error Reporter as though it were our defect.
    #
    # That is what filed #1959: one "Connection reset by peer" against the
    # dongle cloud, on one car, over two days. Ordinary internet, presented as
    # a bug — and noise in that report teaches people to ignore the next one,
    # which costs far more than the blip.
    #
    # The tuple is imported rather than restated so there is one list of what
    # counts as transient. Guarding here rather than in each of the five
    # clients is deliberate: this is the gate every poll error passes, so one
    # check covers the clients that exist and the ones added later. (A standalone
    # client still does not inherit base's *retry*, so a single blip still fails
    # its poll — it just no longer asks the user to report it.)
    from .cariad.api.base import _TRANSIENT_NET_ERRORS  # noqa: PLC0415

    if isinstance(err, _TRANSIENT_NET_ERRORS):
        return True

    # A transiently-rejected token refresh (invalid_client / server_error / 5xx /
    # network) is a backend hiccup that self-heals on the next poll, not our bug —
    # de-escalate it from the public Error Reporter like a 5xx.
    if isinstance(err, (UpstreamUnavailableError, TokenRefreshRetryError)):
        return True

    # #2649 — the companion (ADB phone) channel is opt-in, best-effort, and reads
    # a real phone over the network. `uiautomator dump` returning nothing twice —
    # the phone asleep, the app backgrounded, the screen secured, the UI never
    # going idle, or Android killing the dump process ("Killed") — is an
    # environmental, self-recovering condition, not our defect, and the channel
    # already backs off 30 min doubling to six hours above this. The whole
    # CompanionTransportError class self-heals: a genuine failure on that channel
    # is the user's phone or ADB setup, which the public Error Reporter cannot act
    # on either. A defect in OUR code still raises its own type (ValueError,
    # KeyError, …), which this guard never touches — and so does a bare
    # RuntimeError, CompanionTransportError's base, which this does not suppress.
    from .companion.transport import CompanionTransportError  # noqa: PLC0415

    if isinstance(err, CompanionTransportError):
        return True

    if isinstance(err, APIError):
        status = getattr(err, "status", 0)
        if status >= 500 or status == 429:
            return True
        body = getattr(err, "body", None)
        if status == 0 and isinstance(body, str) and body.lstrip().startswith(
            "transient:"
        ):
            return True
        # A transient GATEWAY 404 on the main BFF read (#1233/#1242/#1244): the
        # emea.bff.cariad.digital edge intermittently returns the generic router
        # "404 page not found" for a selectivestatus call — a routing/deploy blip
        # that clears on the next poll (three Audi owners hit it inside the same
        # 16-second window on 2026-08-25), not a per-vehicle not-found. Same class
        # as a 5xx, so don't escalate it to the public Error Reporter. A STRUCTURED
        # 404 (a real "vehicle not found") has a different body and still reports.
        if status == 404 and isinstance(body, str) and "404 page not found" in body:
            return True
    return False

# v2.17.2 (#666) — how long an optimistically-set command value is held across
# polls before the backend state is trusted again. Long enough to cover a
# couple of poll cycles (VW reflects a command in ~10-60 s), short enough that a
# command that silently didn't take effect self-corrects within a few minutes.
_OPTIMISTIC_HOLD_SECONDS = 150.0

# Reverse-geocoded parking address (_compose_parking_location). Countries that
# write the street before the house number ("Main Street 12"); #2199 added "pl".
_ROAD_HOUSE_COUNTRIES = frozenset({"de", "at", "ch", "li", "pl"})
# #2199 — countries whose parking locality is the town, not the suburb or
# neighbourhood #1219 prefers, with the address as "<postcode> <town>, <street>".
_TOWN_FIRST_COUNTRIES = frozenset({"pl"})

# Minimum interval enforced by Audi/VW connector (Sekunden)
_CC_MIN_INTERVAL_S = 180
# #968 — after "Synchronise now", wait this long before re-reading the app: the
# app says the car takes "a few minutes" to answer.
_APP_SYNC_READBACK_S = 180.0

# Capabilities are mostly static (subscription tier, vehicle features) but
# can change when a user renews/cancels online services. 24h is a balance
# between picking up legitimate changes and avoiding unnecessary calls.
_CAPABILITIES_TTL = timedelta(hours=24)

# Per-VIN failure tolerance before marking the vehicle unavailable.
# Pattern from `mitch-dc/volkswagen_we_connect_id` #215: a single failed
# poll should not flip every entity on the vehicle to "unavailable" because
# the VAG backend is intermittently flaky (especially weekends and during
# software maintenance windows). Three consecutive failures is the same
# threshold the official We Connect ID app uses before showing an offline
# state to the user.
_FAILURE_TOLERANCE = 3

# Stale-cache window: even after exceeding the failure tolerance, keep
# reporting the vehicle as available if we have data younger than this
# window. Pattern from `skodaconnect/homeassistant-myskoda` #731: users
# strongly prefer "old but visible" over "unavailable" — automations
# triggered by the last known state are still useful, and the user can see
# from `last_updated_at` that the data is stale. 6 hours covers normal
# weekend backend outages without serving truly outdated data.
_STALE_CACHE_WINDOW = timedelta(hours=6)

# v1.12.0 (#55) — Smart-Wake budget. The vehicle limits remote wake-ups
# per day (typically 3-5 depending on backend) to protect the 12V
# battery. After the limit, the car silently ignores wake requests until
# midnight (UTC). Soft-cap at 3 to leave headroom for emergencies + match
# what upstream CC-* maintainers documented as safe for their
# backends. Reset is per-VIN at UTC midnight.
_WAKE_BUDGET_PER_DAY = 3

# v1.13.0 (#63 Phase 3) — anti-double-click cooldown for wake_vehicle.
# 5 minutes between wake-up triggers per VIN. User clicking the wake
# button twice in 30s would otherwise blow through the day budget.
_WAKE_COOLDOWN = timedelta(minutes=5)

# v1.13.0 (#63 Phase 2) — per-VIN per-command-class lock timeout.
# Holds the lock no longer than this many seconds before falling back
# (typical CARIAD command roundtrip is 10-30s; 60s is a safe upper bound
# even for slow weekend backend windows).
_COMMAND_LOCK_TIMEOUT = 60.0

# v2.20.0 — durable-MBB (legacy Car-Net) command pre-test map.
#
# When commands route through the durable MBB channel, the CARIAD-BFF
# ``/capabilities`` document is empty (the BFF read is ACL-closed for an MBB
# bearer — every data read 403s ``XID_APP_VW``, live-confirmed on a Golf 7 GTE
# 2026-07-19). So the AUTHORITATIVE per-VIN command directory is the MBB
# ``operationList`` (the rolesrights service directory, which the MBB bearer
# CAN read — 200). Each command entity maps to the Car-Net service that must be
# present + ``Enabled`` in that VIN's operationList for the command to be real.
# ``None`` = not a durable-MBB command → never available on this channel (a
# ``command_flash``/``command_wake`` is honk-flash / VSR-refresh, not a granted
# Car-Net operation), so it is hidden when the channel is MBB.
# Only commands with a REAL durable-MBB implementation (a ``_mbb_command_target``
# guard routing to ``_command_mbb_op`` / ``_command_rlu_mbb``) map to a service;
# their entity shows iff that Car-Net service is granted in the VIN's
# operationList. EVERY other command routes to the CARIAD BFF, which rejects the
# MBB bearer ("400 missing/invalid auth header") — so on an MBB-command entry
# they can only ever fail and are mapped to ``None`` (hidden), same as flash/wake.
# (verified against vw_eu.py 2026-07-20: set_climate_temperature/aux_heating/
# set_min_soc/set_max_charge_current/set_departure_timer are BFF-backed, and
# set_battery_care/start_ventilation have no VW-EU method at all.)
_MBB_COMMAND_SERVICE: dict[str, str | None] = {
    # real MBB commands — gate on the operationList service
    "command_lock": "rlu_v1",
    "command_start_climate": "rclima_v1",
    "command_start_window_heating": "rclima_v1",
    "command_start_charging": "rbatterycharge_v1",
    "command_set_target_soc": "rbatterycharge_v1",
    # BFF-only / unimplemented on MBB — always hide on an MBB-command entry
    "command_set_climate_temperature": None,
    "command_set_min_soc": None,
    "command_set_max_charge_current": None,
    "command_set_battery_care": None,
    "command_set_departure_timer": None,
    "command_start_ventilation": None,
    "command_start_aux_heating": None,
    "command_flash": None,
    "command_wake": None,
}


def _battery_soh_pct(cap: Any, nominal: Any) -> int | None:
    """Battery State of Health (%) = current max capacity / nameplate nominal, or
    None. Bounded to a plausibility band (0.6x..1.05x) so a per-entry nominal only
    applies to the car it actually fits: on a multi-car account the others get no
    SoH rather than a wrong one. VW ships no SoH field, so the nominal must come
    from the user (CONF_BATTERY_NOMINAL_KWH)."""
    if (
        isinstance(nominal, (int, float)) and not isinstance(nominal, bool)
        and nominal > 0
        and isinstance(cap, (int, float)) and not isinstance(cap, bool)
        and cap > 0
        and 0.6 * nominal <= cap <= 1.05 * nominal
    ):
        return round(cap / nominal * 100)
    return None


def evcc_charge_status(data: dict[str, Any]) -> str | None:
    """v2.22.0 — normalized IEC-61851 charge status for the evcc connector.

    evcc's custom-vehicle ``status`` reads only the FIRST character and raises
    on anything it doesn't recognise, so this returns strictly one of:
      ``"A"`` — unplugged, ``"B"`` — plugged (idle), ``"C"`` — charging.

    Returns ``None`` (field left unset → no phantom sensor) only for cars that
    report NO charging data at all (combustion). Any car with charging data
    always gets a valid A/B/C. See docs/EVCC.md.
    """
    if (
        data.get("plug_connected") is None
        and data.get("is_charging") is None
        and not data.get("charging_state")
    ):
        return None
    if data.get("is_charging") or data.get("charging_state") == "conservationCharging":
        return "C"
    if data.get("plug_connected"):
        return "B"
    return "A"


def _mbb_command_channel_client(coord: Any) -> Any | None:
    """Return the client that owns the durable-MBB command path for this
    entry, or None when commands do NOT route through MBB.

    Two shapes: (a) a read-only primary with an MBB command connector armed
    alongside (``client._mbb_command``, gated on the explicit
    ``CONF_MBB_COMMAND_CHANNEL`` flag); (b) an MBB-primary client
    (``strategy == 'mbb'``, e.g. Audi Car-Net). In both, the operationList
    lives on that client's ``_mbb_oplist_cache``. Anything else (BFF two-way
    Audi, Škoda, portal-only) returns None so the caller falls back to the
    normal CARIAD-BFF capability gate.

    Module-level (not a method) so it runs for real even when called with a
    MagicMock coordinator in tests — the gating is driven by the real
    ``entry.data`` dict + a string strategy compare, never by a mock attr.
    """
    client = getattr(coord, "_cariad_client", None)
    if client is None:
        return None
    # MBB-primary (e.g. Audi Car-Net): the client itself is the command path.
    # A string compare, so a mock ``_tokens`` never trips it.
    strat = getattr(getattr(client, "_tokens", None), "strategy", "")
    if strat == "mbb":
        return client
    # Read-only primary + MBB command channel armed alongside. Gate on the
    # explicit config flag — a real dict lookup, NOT ``getattr(client,
    # '_mbb_command')`` which a MagicMock test client would auto-vivify to a
    # truthy value — then hand back the armed connector.
    try:
        armed = bool(coord.entry.data.get(CONF_MBB_COMMAND_CHANNEL))
    except Exception:  # noqa: BLE001
        armed = False
    if not armed:
        return None
    cmd = getattr(client, "_mbb_command", None)
    return cmd if cmd is not None else None


def _static_info_model_year(info: dict[str, Any]) -> tuple[str | None, Any]:
    """Extract (model, model_year) from a Škoda ``/vehicle-information`` payload.

    Škoda's ``VehicleInformationDto`` nests ``model`` and ``modelYear`` under a
    ``vehicleSpecification`` object — only ``devicePlatform`` and ``renders`` sit
    at the top level. Grounded against the LIVE MyŠkoda 8.15.0 APK
    (``VehicleInformationDto.smali`` @Json ``vehicleSpecification``,
    ``VehicleSpecificationDto.smali`` @Json ``model`` / ``modelYear``). An earlier
    fix keyed on ``specification`` (the skodaconnect/myskoda *Python attribute*
    name, not the wire key), which never matched, so the Škoda device model +
    year stayed blank. Prefer a top-level value (other/forward-compat shapes),
    then ``vehicleSpecification``, then the old ``specification`` as a last resort.
    """
    spec = info.get("vehicleSpecification")
    if not isinstance(spec, dict):
        spec = info.get("specification")
    spec = spec if isinstance(spec, dict) else {}
    model = info.get("model")
    if not (isinstance(model, str) and model):
        cand = spec.get("model")
        model = cand if isinstance(cand, str) and cand else None
    year = info.get("modelYear") or spec.get("modelYear")
    return model, year


def _skoda_spec_extras(info: Any) -> dict[str, Any]:
    """MyŠkoda 8.18.0 — factory figures from the cached ``/vehicle-information``.

    *info* is ``vehicle_static_info[vin]["info"]``. The figures sit in
    ``vehicleSpecification`` (``VehicleSpecificationDto``; ``specification`` is
    the older Python-attribute spelling, see ``_static_info_model_year``):

    - ``battery.capacityInKWh`` → ``battery_capacity_spec_kwh`` (the myskoda
      docstring spells it ``capacityInKWH``; both are read);
    - ``maxChargingPowerInKW`` → ``max_charging_power_kw``;
    - ``engine.powerInKW`` → ``engine_power`` as ``"<n> kW"``, the string the
      existing engine-power sensor already shows for other sources.

    Zero, negative, boolean and non-numeric values are left out. Pure and total.
    """
    if not isinstance(info, dict):
        return {}
    spec = info.get("vehicleSpecification")
    if not isinstance(spec, dict):
        spec = info.get("specification")
    if not isinstance(spec, dict):
        return {}

    def _pos(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value) if value > 0 else None

    out: dict[str, Any] = {}
    battery = spec.get("battery")
    if isinstance(battery, dict):
        cap = _pos(battery.get("capacityInKWh", battery.get("capacityInKWH")))
        if cap is not None:
            out["battery_capacity_spec_kwh"] = cap
    charge = _pos(spec.get("maxChargingPowerInKW"))
    if charge is not None:
        out["max_charging_power_kw"] = charge
    engine = spec.get("engine")
    kw = _pos(engine.get("powerInKW")) if isinstance(engine, dict) else None
    if kw is not None:
        out["engine_power"] = f"{kw:g} kW"
    return out


def _audi_normal_path_live(coord: Any) -> bool:
    """#2161 — True for an Audi entry with the Car-Net channel option on
    whose PRIMARY client signs in with a strategy that can send commands today.

    Read from the runtime token strategy of the primary client, never from the
    stored ``dag_initial_tokens`` block: that block survives a reauth with
    email and password and a runtime drop to the EU Data Act portal (#1879).
    Only strings are compared. An unknown strategy (no tokens, e.g. while
    arming after a primary auth failure) answers False, which keeps the
    channel mode exactly as before."""
    try:
        data = coord.entry.data
        if not data.get(CONF_MBB_COMMAND_CHANNEL):
            return False
        brand = str(data.get(CONF_BRAND, "")).lower()
    except Exception:  # noqa: BLE001
        return False
    if brand != "audi":
        return False
    client = getattr(coord, "_cariad_client", None)
    strategy = getattr(getattr(client, "_tokens", None), "strategy", "")
    if not isinstance(strategy, str) or strategy not in ("device_grant", "auth0"):
        return False
    # device_grant is retired for Audi (#1364): only count what is live.
    from .cariad.auth._device_grant import qr_signin_live  # noqa: PLC0415

    return qr_signin_live(brand, strategy)


def _normal_path_first(coord: Any, vin: str, command_id: str) -> bool:
    """#2161 — send this command through the normal path before Car-Net?

    True only on an Audi entry whose normal path can send commands today
    (``_audi_normal_path_live``), with the Car-Net channel armed, and where
    the normal path positively offers THIS command: the same quirk table and
    BFF capability check the entity gate uses, answering True. Not offered or
    unknown -> False: Car-Net first, exactly as before. Any error in the
    decision itself also gives False, so it can never stop a command."""
    try:
        return _normal_path_first_checked(coord, vin, command_id)
    except Exception:  # noqa: BLE001 - the routing hint must not block a command
        _LOGGER.debug("#2161: normal-path check failed, Car-Net stays first", exc_info=True)
        return False


def _normal_path_first_checked(coord: Any, vin: str, command_id: str) -> bool:
    if not _audi_normal_path_live(coord):
        return False
    client = getattr(coord, "_cariad_client", None)
    if getattr(client, "_mbb_command", None) is None:
        return False
    from .cariad._my_quirks import is_command_suppressed  # noqa: PLC0415

    vehicle = (getattr(coord, "vehicles", None) or {}).get(vin) or {}
    if is_command_suppressed(
        "audi", vehicle.get("model"), vehicle.get("model_year"), command_id
    ):
        return False
    return _bff_command_capability(coord, vin, "audi", command_id) is True


def _bff_command_capability(
    coord: Any, vin: str, brand: str, command_id: str
) -> bool | None:
    """The CARIAD-BFF capability gate of one command (tri-state).

    The tail of ``command_capability_supported``, kept apart so the #2161
    routing asks exactly the question the entity gate asks."""
    from .cariad._capabilities import cap_id_for  # noqa: PLC0415

    cap_id = cap_id_for(brand, command_id)
    if cap_id is None:
        # No mapping registered → don't filter (Phase 2 fallback)
        return None
    if isinstance(cap_id, tuple):
        # Platform-variant ids (e.g. CHARGING / CHARGING_MEB): supported if
        # the car advertises ANY. True wins; all-unknown stays None (don't
        # hide); only an all-explicitly-absent set gates the control off.
        results = [coord.vehicle_supports_capability(vin, c) for c in cap_id]
        if any(r is True for r in results):
            return True
        if all(r is None for r in results):
            return None
        return False
    single: bool | None = coord.vehicle_supports_capability(vin, cap_id)
    return single


def _mbb_command_capability(
    coord: Any, vin: str, command_id: str
) -> bool | None:
    """v2.20.0 — strict per-VIN command pre-test from the MBB operationList.

    Returns True/False ONLY when this entry's commands route through the
    durable MBB channel; None otherwise (so ``command_capability_supported``
    falls through to the CARIAD-BFF capability gate for non-MBB cars).

    Policy (user choice 2026-07-19: *maximal streng*): a command entity is
    hidden when the operationList was FETCHED and positively shows the service
    absent or Disabled (never invent a two-way control the car proved it can't
    run) → returns False. But when the operationList could NOT be fetched for
    this VIN (not yet cached, or the read 401'd / failed — an expected
    condition) there is no proof either way, so v2.20.1 returns None and defers
    to the BFF gate rather than hiding a control that worked pre-v2.20.0. The
    operationList is fetched by ``_refresh_mbb_command_capabilities`` and cached
    12 h per VIN on the command client.
    """
    cmd = _mbb_command_channel_client(coord)
    if cmd is None:
        return None
    # #584/#1150 — this VIN's operationList returned the definitive
    # ``gw.error.authentication`` verdict (no legacy Car-Net enrolment), so the MBB
    # command channel can never work for it. Hide the control (False) instead of
    # leaving it visible to fail on every press. NOT triggered by a VSR 403
    # XID_APP_VW — that is the HEALTHY durable-MBB state (commands work, only the
    # data-read plane is closed) and is deliberately never added to the set.
    if vin in getattr(cmd, "mbb_no_legacy_vins", ()):
        return False
    # #1766 — the operationList came from the EU-DP host after the legacy host
    # refused it. That list is used for reads only; commands stay hidden.
    if vin in getattr(cmd, "mbb_eudp_oplist_vins", ()):
        return False
    if command_id not in _MBB_COMMAND_SERVICE:
        # A command we don't route via MBB — leave it to the BFF gate rather
        # than risk hiding a legitimate non-MBB control.
        return None
    service_id = _MBB_COMMAND_SERVICE[command_id]
    if service_id is None:
        # honk-flash / VSR-refresh etc. — not a granted Car-Net operation.
        return False
    cache = getattr(cmd, "_mbb_oplist_cache", None)
    entry = cache.get(vin) if isinstance(cache, dict) else None
    oplist = entry[0] if entry else None
    if oplist is None:
        # v2.20.1 — the operationList was NOT fetched for this VIN (never
        # cached, or the fetch 401'd / failed — an EXPECTED condition, see
        # vw_eu._get_mbb_operationlist which treats a 401 here as the data-plane
        # ACL and deliberately does not retry). "No proof EITHER way" must not
        # remove a control that worked pre-v2.20.0: return None so
        # command_capability_supported falls through to the BFF gate (permissive
        # on an empty cache) instead of hiding. The strict "never invent a
        # control the car proved it can't run" intent is preserved below — we
        # still return False when the operationList WAS fetched and positively
        # lacks or Disables the service. The spawner re-evaluates every refresh,
        # so an entity re-appears the moment a later operationList fetch succeeds.
        return None
    svc = oplist.service(service_id)
    return bool(svc is not None and svc.enabled)


# MyŠkoda 8.16.0 gates the whole public-API-key feature on this capability id (the
# settings screen reads it before it shows the key management at all). A car whose
# capability document is loaded and does NOT list it cannot mint a key, so trying
# anyway only produces a 400 per session and a misleading probe.
_SKODA_KEY_MGMT_CAPABILITY = "PUBLIC_API_KEY_MANAGEMENT"


def _capability_entries(caps: Any) -> list[dict[str, Any]] | None:
    """The entries of a cached capabilities document, or ``None`` when there are none to read.

    Two forms are in use for ``capabilities``:

    - a LIST of entries, each carrying its ``id`` (SEAT/CUPRA, Škoda);
    - an OBJECT keyed by capability id (the Volkswagen and Audi vehicle backend,
      measured on an Audi S6 C8: 52 entries next to ``parameters`` and ``vin``).
      An entry there normally repeats its ``id``; where it does not, the key is
      the id.

    ``None`` means "nothing to read" (no document, or ``capabilities`` has
    neither form), so callers must not gate on it. An empty list or object is a
    loaded document that lists nothing. Values that are not entries are
    skipped. This only reads the form: whether a document the backend flagged
    with ``errors`` may be used is each caller's decision, as it was before.
    Pure and total.
    """
    if not isinstance(caps, dict):
        return None
    items = caps.get("capabilities")
    if isinstance(items, list):
        return [entry for entry in items if isinstance(entry, dict)]
    if isinstance(items, dict):
        entries: list[dict[str, Any]] = []
        for key, entry in items.items():
            if not isinstance(entry, dict):
                continue
            entries.append(entry if entry.get("id") else {**entry, "id": key})
        return entries
    return None


def _capability_listed(caps: Any, capability_id: str) -> bool | None:
    """Is *capability_id* present in a cached capabilities document? Tri-state.

    - ``True``  — the document is loaded and lists the capability.
    - ``False`` — the document is loaded and does NOT list it.
    - ``None``  — no/unusable document, or the backend flagged ``errors`` on it, so
      nothing is known.

    PRESENCE only — deliberately NOT ``vehicle_supports_capability``, which also
    returns False for a listed-but-currently-limited capability. A transient status
    (battery, location, license) must not permanently stop an enrolment that would
    otherwise work; only explicit absence is proof the feature does not exist for
    this car. Pure + total."""
    if not isinstance(caps, dict):
        return None
    if isinstance(caps.get("errors"), list) and caps["errors"]:
        return None
    items = _capability_entries(caps)
    if items is None:
        return None
    return any(entry.get("id") == capability_id for entry in items)


def _parse_trip_statistics(
    short_resp: Any, long_resp: Any
) -> dict[str, Any]:
    """v1.14.0 (#24) — Pure parser for CARIAD-BFF tripstatistics responses.

    Returns a dict of ``last_trip_*`` + ``lifetime_*`` + ``recent_trips``
    fields ready to merge into ``coordinator.vehicles[vin]``. Empty dict
    on no usable data (preserves stale cache).

    Both endpoints share the same ``{tripDataList: {tripData: [...]}}``
    shape — sorted by ``overallMileage`` desc, ``[0]`` is the most
    recent. Consumption fields come back as integers ×10 (sources:
    upstream audi_services.py + upstream + ioBroker/vw-connect)
    so we divide by 10 to get human numbers (l/100km, kWh/100km).

    Pure function — safe to test in isolation, no I/O, no logging.
    """
    out: dict[str, Any] = {}

    def _extract_trips(resp: Any) -> list[dict[str, Any]]:
        if not isinstance(resp, dict):
            return []
        wrapper = resp.get("tripDataList")
        if not isinstance(wrapper, dict):
            return []
        trips = wrapper.get("tripData")
        if not isinstance(trips, list):
            return []
        # defensive: drop non-dict entries
        good = [t for t in trips if isinstance(t, dict)]
        # sort by overallMileage descending — newest at [0]
        good.sort(
            key=lambda t: t.get("overallMileage", 0)
            if isinstance(t.get("overallMileage"), (int, float))
            else 0,
            reverse=True,
        )
        return good

    def _div10(val: Any) -> float | None:
        if isinstance(val, (int, float)) and val > 0:
            return round(val / 10.0, 1)
        return None

    short_trips = _extract_trips(short_resp)
    long_trips = _extract_trips(long_resp)
    out["_shortterm_count"] = len(short_trips)
    out["_longterm_count"] = len(long_trips)

    # Last trip — from shortTerm (per-ignition cycle)
    if short_trips:
        last = short_trips[0]
        out["last_trip_distance_km"] = (
            float(last["mileage"]) if isinstance(last.get("mileage"), (int, float)) else None
        )
        out["last_trip_duration_min"] = (
            int(last["traveltime"]) if isinstance(last.get("traveltime"), (int, float)) else None
        )
        out["last_trip_avg_speed_kmh"] = (
            float(last["averageSpeed"])
            if isinstance(last.get("averageSpeed"), (int, float))
            else None
        )
        out["last_trip_avg_fuel_consumption_l_100km"] = _div10(
            last.get("averageFuelConsumption")
        )
        out["last_trip_avg_electric_consumption_kwh_100km"] = _div10(
            last.get("averageElectricEngineConsumption")
        )
        ts = last.get("timestamp")
        out["last_trip_timestamp"] = ts if isinstance(ts, str) else None

        # Keep only the 5 most-recent in extra_state_attributes (255-char
        # state limit avoidance, plus recorder bloat protection).
        out["recent_trips"] = [
            {
                "timestamp": t.get("timestamp"),
                "distance_km": t.get("mileage"),
                "duration_min": t.get("traveltime"),
                "avg_speed_kmh": t.get("averageSpeed"),
                "avg_fuel_l_100km": _div10(t.get("averageFuelConsumption")),
                "avg_electric_kwh_100km": _div10(
                    t.get("averageElectricEngineConsumption")
                ),
            }
            for t in short_trips[:5]
        ]

    # Lifetime — from longTerm (since-last-reset aggregate, take [0])
    if long_trips:
        agg = long_trips[0]
        out["lifetime_distance_km"] = (
            float(agg["overallMileage"])
            if isinstance(agg.get("overallMileage"), (int, float))
            else None
        )
        out["lifetime_avg_fuel_consumption_l_100km"] = _div10(
            agg.get("averageFuelConsumption")
        )
        out["lifetime_avg_electric_consumption_kwh_100km"] = _div10(
            agg.get("averageElectricEngineConsumption")
        )

    return out


def _parse_charging_history(resp: Any) -> dict[str, Any]:
    """v1.15.0 (#35) — Pure parser for Skoda mysmob charging-history.

    Response shape (verified myskoda/models/charging_history.py):
        {nextCursor, periods: [{totalChargedInKWh, sessions: [
            {startAt, chargedInKWh, durationInMinutes, currentType: AC|DC}
        ]}]}

    Returns dict ready for ``coordinator.vehicles[vin]``:
    - ``total_charged_energy_kwh`` — sum of every session's chargedInKWh
      across all periods (HA Energy Dashboard / TOTAL_INCREASING)
    - ``last_charging_session_*`` — the most-recent session by ``startAt``
    - ``recent_charging_sessions`` — last 5 sessions for attributes

    Empty dict on no usable data so callers can keep stale cache. Pure
    function — safe to test in isolation.
    """
    out: dict[str, Any] = {}
    if not isinstance(resp, dict):
        return out
    periods = resp.get("periods")
    if not isinstance(periods, list):
        return out

    # Collect all sessions across all periods, plus running cumulative.
    all_sessions: list[dict[str, Any]] = []
    total_kwh = 0.0
    has_any = False
    for period in periods:
        if not isinstance(period, dict):
            continue
        for s in period.get("sessions", []) or []:
            if not isinstance(s, dict):
                continue
            kwh = s.get("chargedInKWh")
            if isinstance(kwh, (int, float)):
                total_kwh += float(kwh)
                has_any = True
            all_sessions.append(s)

    if not has_any:
        return out

    out["total_charged_energy_kwh"] = round(total_kwh, 2)

    # Sort by start timestamp desc (newest first) for "last session" data
    def _start_key(s: dict[str, Any]) -> str:
        v = s.get("startAt")
        return v if isinstance(v, str) else ""

    all_sessions.sort(key=_start_key, reverse=True)
    if all_sessions:
        last = all_sessions[0]
        kwh = last.get("chargedInKWh")
        if isinstance(kwh, (int, float)):
            out["last_charging_session_kwh"] = round(float(kwh), 2)
        dur = last.get("durationInMinutes")
        if isinstance(dur, (int, float)):
            out["last_charging_session_duration_min"] = int(dur)
        ct = last.get("currentType")
        if isinstance(ct, str):
            out["last_charging_session_current_type"] = ct
        st = last.get("startAt")
        if isinstance(st, str):
            out["last_charging_session_start"] = st

        out["recent_charging_sessions"] = [
            {
                "start": s.get("startAt"),
                "kwh": (
                    round(float(s["chargedInKWh"]), 2)
                    if isinstance(s.get("chargedInKWh"), (int, float))
                    else None
                ),
                "duration_min": (
                    int(s["durationInMinutes"])
                    if isinstance(s.get("durationInMinutes"), (int, float))
                    else None
                ),
                "current_type": s.get("currentType")
                if isinstance(s.get("currentType"), str)
                else None,
            }
            for s in all_sessions[:5]
        ]

    return out


def _parse_fueling(resp: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """v2.31.0 (8.15.0 APK) — pure parser for the latest MyŠkoda pay-at-pump
    fill-up (READ-ONLY consumption data). ``FuelingSessionDto`` → flat
    ``vehicles[vin]`` fields. The masked ``formattedCardName`` is deliberately
    NOT surfaced. Empty/garbage → ``{}`` so no sensor spawns.

    #1310 (indigomejor) — this endpoint is ACCOUNT-level (no VIN), so on a new car
    (or a multi-car account) its "latest" fill-up can be an old session from a
    previous vehicle: he took delivery of a 2026 car and saw a 2024-10-25 fill-up at
    a station he never used. A latest fill-up more than a year old is implausible for
    a car we're actively polling, so treat it as stale → surface nothing rather than
    a misleading placeholder.
    """
    if not isinstance(resp, dict) or not resp:
        return {}
    out: dict[str, Any] = {}
    dt = resp.get("dateTime")
    if isinstance(dt, str) and dt:
        parsed: datetime | None
        try:
            parsed = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            ref = now or datetime.now(tz=timezone.utc)
            if (ref - parsed).days > 365:
                return {}  # stale account-level session, not this car's fill-up
        out["last_refuel_at"] = dt
    fuel = resp.get("fuelName")
    if isinstance(fuel, str) and fuel:
        out["last_refuel_fuel_type"] = fuel
    qty = resp.get("quantity")
    if isinstance(qty, (int, float)) and not isinstance(qty, bool):
        out["last_refuel_quantity"] = float(qty)
    price = resp.get("price")
    if isinstance(price, dict):
        total = price.get("total")
        if isinstance(total, (int, float)) and not isinstance(total, bool):
            out["last_refuel_cost"] = float(total)
        cur = price.get("currency")
        if isinstance(cur, str) and cur:
            out["last_refuel_currency"] = cur
    station = resp.get("gasStation")
    if isinstance(station, dict):
        name = station.get("name")
        if isinstance(name, str) and name:
            out["last_refuel_station"] = name
    return out


def _parse_parking(resp: Any) -> dict[str, Any]:
    """v2.31.0 (8.15.0 APK) — Škoda pay-to-park sessions (READ-ONLY) → the
    current/most-recent one as flat ``vehicles[vin]`` fields. Prefers an ACTIVE
    session (no ``stopTime``), else the newest by ``startTime``. Empty → ``{}``.
    """
    # 8.15.0 ParkingApi.getParkingSession (GET api/v1/parking/sessions/mine)
    # returns a SINGLE ParkingSessionDto object — not a list, not {sessions:[]}.
    # Wrap that bare object so the newest/active selection below still works,
    # while staying tolerant of a list / {sessions} shape if the API ever changes.
    sessions: Any
    if isinstance(resp, dict) and resp.get("startTime"):
        sessions = [resp]
    elif isinstance(resp, list):
        sessions = resp
    elif isinstance(resp, dict):
        sessions = resp.get("sessions")
    else:
        sessions = None
    if not isinstance(sessions, list):
        return {}
    sessions = [s for s in sessions if isinstance(s, dict) and s.get("startTime")]
    if not sessions:
        return {}
    active = [s for s in sessions if not s.get("stopTime")]
    pick = (
        active
        or sorted(sessions, key=lambda s: str(s.get("startTime")), reverse=True)
    )[0]
    out: dict[str, Any] = {"parking_session_active": not pick.get("stopTime")}
    loc = pick.get("location")
    if isinstance(loc, dict) and isinstance(loc.get("name"), str) and loc["name"]:
        out["parking_location"] = loc["name"]
    for src, dst in (("startTime", "parking_started_at"), ("stopTime", "parking_ended_at")):
        val = pick.get(src)
        if isinstance(val, str) and val:
            out[dst] = val
    amt = pick.get("priceAmount")
    if isinstance(amt, (int, float)) and not isinstance(amt, bool):
        out["parking_cost"] = float(amt)
    cur = pick.get("priceCurrency")
    if isinstance(cur, str) and cur:
        out["parking_currency"] = cur
    return out


_REMINDER_KEYS = {
    "TECHNICAL_INSPECTION": "reminder_technical_inspection",
    "SEASONAL_TYRE_CHANGE": "reminder_seasonal_tyre_change",
    "FIRST_AID_KIT": "reminder_first_aid_kit",
    "TYRE_REPAIR_KIT": "reminder_tyre_repair_kit",
}


# Same cap as the VW/SEAT/CUPRA parsers (``_CONNECTED_SERVICES_CAP``) so the
# attribute payload stays comparable; Škoda lists ~100 capabilities.
_SKODA_CONNECTED_SERVICES_CAP = 40


def _skoda_garage_extras(caps: Any) -> dict[str, Any]:
    """MyŠkoda 8.18.0 — display fields from the cached garage document.

    *caps* is what ``SkodaClient.get_capabilities`` cached in
    ``vehicle_capabilities[vin]``. Returns vehicle-data keys:

    - ``workshop_mode`` — ``workshopModeEnabled`` (False is real data, kept);
    - ``connectivity_sunset_impact`` — ``sunset2g3gImpact`` verbatim;
    - ``capabilities_count`` and ``connected_services`` — one
      ``{id, expires_at, status}`` row per capability, the same shape the VW and
      SEAT/CUPRA parsers fill, except that ``status`` is Škoda's ``statuses``
      LIST (``None`` when empty). Restricted rows come first so the cap never
      cuts the rows a user is looking for.

    Display only — nothing here feeds the capability gate. Pure and total.
    """
    if not isinstance(caps, dict):
        return {}
    out: dict[str, Any] = {}
    workshop = caps.get("workshopModeEnabled")
    if isinstance(workshop, bool):
        out["workshop_mode"] = workshop
    sunset = caps.get("sunset2g3gImpact")
    if isinstance(sunset, str) and sunset:
        out["connectivity_sunset_impact"] = sunset
    items = caps.get("capabilities")
    if isinstance(items, list):
        rows: list[dict[str, Any]] = []
        for entry in items:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                continue
            raw = entry.get("statuses")
            statuses = [s for s in raw if isinstance(s, str)] if isinstance(raw, list) else []
            expiry = entry.get("serviceExpiration")
            rows.append({
                "id": entry["id"],
                "expires_at": expiry if isinstance(expiry, str) and expiry else None,
                "status": statuses or None,
            })
        if rows:
            out["capabilities_count"] = len(rows)
            rows.sort(key=lambda r: r["status"] is None)  # stable: restricted first
            out["connected_services"] = rows[:_SKODA_CONNECTED_SERVICES_CAP]
    return out


# v4.7.12 (8.16.0 APK) — the same PredictiveMaintenanceDto grew a second
# top-level array ``predictions`` beside ``reminders``. PredictionTypeDto has
# exactly ONE value today (BRAKE_PADS); an unknown future type is dropped rather
# than guessed — same rule as _REMINDER_KEYS above.
_PREDICTION_KEYS = {
    "BRAKE_PADS": "brake_pads_prediction",
}


def _parse_predictions(predictions: Any) -> dict[str, Any]:
    """v4.7.12 (8.16.0 APK) — ``predictions: [PredictionDto{type, name, status,
    statusDescription, activeLeadId}]`` → flat per-type fields. State = the
    lowercased ``status``; the app renders ok / warning ("Replace soon") /
    critical ("Replace now") / NO_DATA from that same string.

    Unlike the reminders' "NOT_SET" sentinel (#1310), NO_DATA is NOT dropped: the
    app itself displays it (the wear model simply hasn't converged yet), and
    keeping it means the entity exists from the first poll and can still
    transition to ok/warning/critical later — a gated field that only shows up on
    a later poll would never spawn its sensor.
    """
    if not isinstance(predictions, list):
        return {}
    out: dict[str, Any] = {}
    for p in predictions:
        if not isinstance(p, dict):
            continue
        ptype = str(p.get("type"))
        key = _PREDICTION_KEYS.get(ptype)
        if not key:
            continue
        status = p.get("status")
        if not isinstance(status, str) or not status:
            continue
        out[key] = status.lower()
        out[f"{key}_type"] = ptype
        for src, dst in (
            ("name", f"{key}_name"),
            ("statusDescription", f"{key}_status_description"),
            ("activeLeadId", f"{key}_active_lead_id"),
        ):
            val = p.get(src)
            # activeLeadId is nullable in the DTO (no open service lead).
            if isinstance(val, str) and val:
                out[dst] = val
    return out


def _parse_predictive_maintenance(resp: Any) -> dict[str, Any]:
    """v2.31.0 (8.15.0 APK) — service reminders → per-type flat field. State =
    the ``dueDate`` (when it's due) if present, else the ``status``. Empty → {}.

    v4.7.12 (8.16.0 APK) — the same response also carries ``predictions``; the
    two arrays are optional and parsed independently, so a payload with only one
    of them still yields that one's fields.
    """
    if not isinstance(resp, dict):
        return {}
    out: dict[str, Any] = _parse_predictions(resp.get("predictions"))
    reminders = resp.get("reminders")
    if not isinstance(reminders, list):
        return out
    for r in reminders:
        if not isinstance(r, dict):
            continue
        key = _REMINDER_KEYS.get(str(r.get("type")))
        if not key:
            continue
        due = r.get("dueDate")
        status = r.get("status")
        val = (
            due if isinstance(due, str) and due
            else (status if isinstance(status, str) and status else None)
        )
        # #1310 (indigomejor) — a reminder the owner never configured comes back
        # with status "NOT_SET" and no dueDate. Surfacing that raw sentinel as the
        # sensor state is misleading (it's a truthy string, so automations doing
        # `states(...) not in ['unknown','unavailable']` treat it as a real
        # reading). Drop it → the field stays absent → the sensor reads unknown.
        if val and val != "NOT_SET":
            out[key] = val
    return out


def _parse_departure_timers(resp: Any) -> dict[str, Any]:
    """v2.31.0 (8.15.0 APK) — configured departure timers → per-timer time +
    enabled-count. Timer ids 1..3. Empty → {}."""
    timers = resp.get("timers") if isinstance(resp, dict) else None
    if not isinstance(timers, list):
        return {}
    out: dict[str, Any] = {}
    count = 0
    for t in timers:
        if not isinstance(t, dict):
            continue
        tid = t.get("id")
        if not isinstance(tid, int) or isinstance(tid, bool) or not 1 <= tid <= 3:
            continue
        tm = t.get("time")
        if isinstance(tm, str) and tm:
            out[f"departure_timer_{tid}_time"] = tm
        if t.get("enabled") is True:
            count += 1
    if out:
        out["departure_timer_enabled_count"] = count
    return out


def _parse_consents(resp: Any) -> dict[str, Any]:
    """v2.31.0 (8.15.0 APK) — mandatory + marketing consent state (read-only).
    Empty → {}."""
    if not isinstance(resp, dict):
        return {}
    out: dict[str, Any] = {}
    m = resp.get("mandatory")
    if isinstance(m, dict) and isinstance(m.get("consented"), bool):
        out["mandatory_consent_given"] = m["consented"]
        link = m.get("termsAndConditionsLink")
        if isinstance(link, str) and link:
            out["mandatory_consent_link"] = link
    mk = resp.get("marketing")
    if isinstance(mk, dict) and isinstance(mk.get("consented"), bool):
        out["marketing_consent_given"] = mk["consented"]
    return out


def _parse_charging_profiles(resp: Any) -> dict[str, Any]:
    """v1.16.0 (#25, #31) — Pure parser for Skoda charging-profiles
    response. Returns dict ready to merge into ``coordinator.vehicles[vin]``.

    The killer field is ``currentVehiclePositionProfile`` — the backend
    decides which of the user's profiles is active right now based on
    the vehicle's GPS position. That solves #25 (location-based target
    SoC) without us needing to do GPS-zone matching client-side.

    Empty dict on no usable data so callers can keep stale cache.
    Pure function — safe to test in isolation.
    """
    out: dict[str, Any] = {}
    if not isinstance(resp, dict):
        return out
    profiles = resp.get("chargingProfiles")
    if isinstance(profiles, list):
        # Project each profile to a flat attr-friendly dict (drop nested
        # objects that don't serialize cleanly into HA state attributes).
        flat_profiles: list[dict[str, Any]] = []
        for p in profiles:
            if not isinstance(p, dict):
                continue
            settings = p.get("settings") or {}
            min_soc = settings.get("minBatteryStateOfCharge") or {}
            location = p.get("location") or {}
            flat_profiles.append({
                "id": p.get("id"),
                "name": p.get("name"),
                "target_soc_pct": settings.get("targetStateOfChargeInPercent"),
                "max_charging_current": settings.get("maxChargingCurrent"),
                "auto_unlock_plug": settings.get("autoUnlockPlugWhenCharged"),
                "min_battery_soc_pct": min_soc.get(
                    "minimumBatteryStateOfChargeInPercent"
                ),
                # Round GPS to 2 decimals for attribute storage — full
                # precision lives in the device_tracker only.
                "location_lat": (
                    round(float(location["latitude"]), 2)
                    if isinstance(location.get("latitude"), (int, float))
                    else None
                ),
                "location_lon": (
                    round(float(location["longitude"]), 2)
                    if isinstance(location.get("longitude"), (int, float))
                    else None
                ),
                "preferred_times_count": len(
                    p.get("preferredChargingTimes") or []
                ),
                "timers_count": len(p.get("timers") or []),
            })
        out["charging_profiles"] = flat_profiles
        out["charging_profiles_count"] = len(flat_profiles)

    current = resp.get("currentVehiclePositionProfile")
    active_name: str | None = None
    if isinstance(current, dict):
        name = current.get("name")
        if isinstance(name, str):
            out["active_charging_profile_name"] = name
            active_name = name
        target = current.get("targetStateOfChargeInPercent")
        if isinstance(target, (int, float)):
            out["active_charging_profile_target_soc_pct"] = int(target)
        nxt = current.get("nextChargingTime")
        if isinstance(nxt, str) and nxt:
            out["next_charging_time"] = nxt

    # v2.15.10 — expose a top-level ``max_charging_current`` so the Skoda
    # charge-current select can read the current MAXIMUM/REDUCED state
    # without walking the nested ``charging_profiles`` list. The value is
    # only nested per-profile in the API (settings.maxChargingCurrent), so
    # we resolve the *active* profile: prefer the one whose name matches
    # ``currentVehiclePositionProfile.name``; else, if there's exactly one
    # profile, use it. Ambiguous multi-profile cases leave the field unset.
    flat = out.get("charging_profiles")
    if isinstance(flat, list) and flat:
        chosen: dict[str, Any] | None = None
        if active_name is not None:
            chosen = next(
                (p for p in flat if p.get("name") == active_name), None
            )
        if chosen is None and len(flat) == 1:
            chosen = flat[0]
        if isinstance(chosen, dict):
            mcc = chosen.get("max_charging_current")
            if isinstance(mcc, str) and mcc:
                out["max_charging_current"] = mcc
    return out


@dataclass
class FeatureState:
    """Per-VIN per-command state, populated lazily as commands are tried.

    Three orthogonal questions:

    - ``supported_by_vehicle`` — does the VIN have the capability registered
      in the manufacturer backend? Cleared by ``MISSING_CAPABILITY`` errors.
    - ``entitled_by_account`` — does the account currently have permission
      to invoke it? Cleared by ``SUBSCRIPTION_EXPIRED`` / ``NOT_ENTITLED``.
    - ``available_now`` — is the vehicle reachable / awake / responsive
      right now? Transient — reset on success or on every reload.

    ``None`` means "not yet determined" for all three. Don't infer anything
    from a None value; only use this once a real attempt has been made.

    v2.5.10 (#325 roberttco) — when a "definitive no" flag flips to False,
    the entity becomes permanently unavailable for the session. Pre-v2.5.10
    this required a HA restart to clear. v2.5.10 adds ``retry_after`` —
    24 hours after the flag flip, ``is_command_known_unsupported`` returns
    False again so the entity becomes available for one re-attempt. If the
    backend still says no, the flag re-flips immediately. If the backend
    now says yes (e.g. subscription renewed, model-year update), the
    entity stays available — auto-recovery without restart.
    """

    supported_by_vehicle: bool | None = None
    entitled_by_account: bool | None = None
    available_now: bool | None = None
    last_error: CommandFailureReason | None = None
    last_error_at: datetime | None = None
    # v2.5.10 (#325) — auto-recovery timestamp. None means "no recovery
    # attempt scheduled" (i.e. command has never been definitively
    # disabled OR command is currently working). When a definitive-no
    # flag is set, this is populated with now + 24h. ``is_command_known
    # _unsupported`` returns False once this is reached, prompting one
    # re-attempt cycle.
    retry_after: datetime | None = None


def entry_settings_fingerprint(
    data: Any | None, options: Any | None
) -> str:
    """v4.7.10 (#465, toglo) — a stable content hash of an entry's (data,
    options) pair, used by ``_async_update_listener`` to tell a coordinator-owned
    persistence write (rotated vw.de/MBB cookies+tokens, kickoff/state
    bookkeeping) apart from a genuine user options save. Sorted-key JSON so key
    order never matters; ``dict(...)`` coerces HA's read-only MappingProxy;
    ``default=str`` tolerates the odd non-JSON value; SHA-256 so no cookie or
    token material ever lingers in the stored fingerprint or a log line."""
    try:
        blob = json.dumps(
            {"data": dict(data or {}), "options": dict(options or {})},
            sort_keys=True, default=str,
        )
    except (TypeError, ValueError):
        blob = repr((sorted(dict(data or {}).items(), key=lambda kv: kv[0]),
                     sorted(dict(options or {}).items(), key=lambda kv: kv[0])))
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()


def _self_update_entry(
    coordinator: Any, *, data: Any | None = None, options: Any | None = None
) -> None:
    """v4.7.10 (#465, toglo) — the single funnel for EVERY coordinator-owned
    entry write. It records the fingerprint of the resulting (data, options)
    state BEFORE the write so ``_async_update_listener`` recognises our own
    write and skips its settings-changed refresh. Without this, each poll's
    cookie/token rotation looked like a user settings save -> the listener
    called ``async_request_refresh`` -> the next poll rotated again -> a
    self-sustaining ~10-16 s refresh loop that hammered identity.vwgroup.io
    and flip-flopped the Datenquelle sensors. Race-free: HA fires update
    listeners as tasks AFTER the write, so every pending listener observes
    this final state and matches (last write wins). Args mirror
    ``async_update_entry``: pass ``data`` and/or ``options``; whichever is
    omitted is left untouched (its current value seeds the fingerprint)."""
    # Module-level on purpose: the kickoff/persist paths are exercised in tests
    # through SimpleNamespace stand-ins for ``self`` that carry no methods.
    entry = coordinator.entry
    # getattr: test stand-ins for ``entry`` may carry only ``data``.
    new_data = getattr(entry, "data", {}) if data is None else data
    new_options = getattr(entry, "options", {}) if options is None else options
    coordinator._self_entry_write_fp = entry_settings_fingerprint(new_data, new_options)
    kwargs: dict[str, Any] = {}
    if data is not None:
        kwargs["data"] = data
    if options is not None:
        kwargs["options"] = options
    coordinator.hass.config_entries.async_update_entry(entry, **kwargs)


def _clear_carried_marker(vehicle: dict[str, Any], key: str) -> None:
    """#1917 — the official overlay runs after ``reconcile()`` and sets a value
    of its own; it takes the "carried" mark off that field, because
    ``reconcile()`` built the map before that value existed."""
    marks = vehicle.get("field_carried_since")
    if not isinstance(marks, dict) or key not in marks:
        return
    rest = {k: v for k, v in marks.items() if k != key}
    if rest:
        vehicle["field_carried_since"] = rest
    else:
        vehicle.pop("field_carried_since", None)


def _portal_fallback_unconfirmed(coordinator: Any, active_strategy: str) -> bool:
    """#1879 - True when the portal is only a FALLBACK for this entry and
    the owner has not yet allowed a standing data request.

    A portal entry (``entry_created_as_portal``) is never held; neither is an
    entry whose owner added the portal as a read channel themselves
    (``CONF_SUPPLEMENTARY_EU_PORTAL``) - both chose the portal.
    """
    from .const import (  # noqa: PLC0415
        CONF_PORTAL_FALLBACK_NOTICE,
        CONF_SUPPLEMENTARY_EU_PORTAL,
        PORTAL_FALLBACK_CONFIRMED,
        entry_created_as_portal,
    )

    data = coordinator.entry.data
    if active_strategy != "data_act_portal":
        return False
    if entry_created_as_portal(data) or data.get(CONF_SUPPLEMENTARY_EU_PORTAL):
        return False
    return bool(data.get(CONF_PORTAL_FALLBACK_NOTICE) != PORTAL_FALLBACK_CONFIRMED)


def _note_portal_fallback(coordinator: Any) -> None:
    """#1879 (c) - the first time an entry that was NOT created as a portal
    entry is served by the portal, raise ONE repair that says so and carries
    the confirmation for the standing data request. "Once" is persisted in
    ``entry.data`` (``CONF_PORTAL_FALLBACK_NOTICE``), so later polls and
    restarts stay quiet; the issue itself is persistent, so it is still there
    after a restart until the owner acts on it. Fail-soft: a notice must
    never break a poll."""
    try:
        from .const import (  # noqa: PLC0415
            CONF_DATA_ACT_IDENTIFIERS,
            CONF_PORTAL_FALLBACK_NOTICE,
            PORTAL_FALLBACK_RAISED,
        )

        tokens = getattr(getattr(coordinator, "_cariad_client", None), "_tokens", None)
        strategy = getattr(tokens, "strategy", "") if tokens else ""
        if not _portal_fallback_unconfirmed(coordinator, strategy):
            return
        # #2802 (DirkUHofmann) — do not prompt to authorise a standing request
        # when one is already active. On a CUPRA the OLA API is behind the
        # attestation wall, so the portal legitimately takes over at runtime and
        # carries data from an existing request; after a primary-strategy change
        # the card would otherwise appear with its premise already false. Active
        # identifiers (persisted per VIN, options folding to data) mean a request
        # is live and adopted — the provisioner is a no-op then — so the notice
        # is moot. The flag is left unset, so a true authless fallback with no
        # request still raises it, now and later. Matches the kickoff's read order.
        if (
            coordinator.entry.options.get(CONF_DATA_ACT_IDENTIFIERS)
            or coordinator.entry.data.get(CONF_DATA_ACT_IDENTIFIERS)
        ):
            return
        if coordinator.entry.data.get(CONF_PORTAL_FALLBACK_NOTICE):
            return  # already raised (or confirmed): once per entry
        # Persist FIRST: if the write failed we would rather stay silent than
        # repeat the card on every poll.
        _self_update_entry(
            coordinator,
            data={
                **coordinator.entry.data,
                CONF_PORTAL_FALLBACK_NOTICE: PORTAL_FALLBACK_RAISED,
            },
        )
        from .repairs import raise_issue_portal_fallback  # noqa: PLC0415

        raise_issue_portal_fallback(
            coordinator.hass,
            coordinator.entry.entry_id,
            coordinator.entry.data.get(CONF_BRAND, ""),
        )
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug(
            "Portal fallback notice skipped (%s)", type(exc).__name__,
        )


class VagConnectCoordinator(DataUpdateCoordinator):
    """Coordinates vehicle data via own CARIAD API client (direct async polling).

    update_interval=None — polling is handled by _poll_loop(), not HA scheduler.
    Updates flow: CARIAD client → _poll_loop → async_set_updated_data → Entities.
    """

    def __init__(self, hass: HomeAssistant, entry: Any) -> None:
        """Initialise coordinator."""
        self.entry = entry
        self._started = False
        self._was_available: bool = True  # tracks availability for log_when_unavailable
        self._cariad_client: Any = None
        # #465/#1027 — the portal sign-in interstitial Repair we last surfaced
        # (e.g. "terms_and_conditions"), so a good login clears exactly it, once.
        self._portal_interaction_reason: str = ""
        # v4.7.10 (#465, toglo) — fingerprint of the (data, options) state of the
        # LAST entry write WE originated (via ``_self_update_entry``). The update
        # listener compares the live entry against this and skips its
        # settings-changed refresh when they match, so our own cookie/token
        # persistence writes can't drive a self-sustaining refresh loop. None
        # until we've written once; never cleared (a genuine user change yields a
        # different fingerprint, so a stale value can never suppress a real save).
        self._self_entry_write_fp: str | None = None

        # v2.0.0 (Big-Bang) — Push manager lifecycle slots.
        # Wired by ``async_start_push_manager`` after the first
        # successful poll once the OAuth user_id + VIN list are known.
        # Each is None when the brand doesn't match, the OptionsFlow
        # toggle is OFF, or the lifecycle has been torn down.
        # ``state`` attribute on each manager is consumed by
        # system_health.py for at-a-glance push-channel diagnostics.
        self._skoda_push: Any = None
        self._cupra_seat_push: Any = None
        self._audi_vw_push: Any = None

        # v1.25.0 PR-D Phase 1A: command dispatcher owns lock-map +
        # wake-cooldown state. Coordinator delegates lock acquisition
        # + cooldown checks through the dispatcher. See
        # ``_command_dispatcher.py`` module docstring for refactor plan.
        from ._command_dispatcher import CommandDispatcher  # noqa: PLC0415
        self._dispatcher = CommandDispatcher(self)

        # Thread-safe dict for vehicle data
        self.vehicles: dict[str, Any] = {}
        self._vehicles_lock = threading.Lock()
        # v2.17.2 (#666) — optimistic-command hold: {vin: {key: (value, expiry)}}.
        # Keeps an optimistically-set value in place across polls until the
        # backend confirms it or the window elapses, so a command's UI effect
        # doesn't snap back for the ~10-60 s VW takes to reflect it.
        self._optimistic_hold: dict[str, dict[str, tuple[Any, float]]] = {}

        # Per-VIN poll success tracking — entities use this for availability
        # so a single failing vehicle doesn't blank out the others.
        self.vehicle_success: dict[str, bool] = {}
        # Drop-anchored scheduling — the freshest snapshot capture time seen so
        # far, used to align the next portal poll to the ~15-min drop cadence.
        self._newest_capture_at: datetime | None = None
        # #1850 — consecutive overdue polls with no fresh capture, and the anchor
        # the last decision was taken against. Together they stop the fast
        # drop-retry from pinning the cadence at the floor on a feed that has
        # stopped delivering; see _DROP_RETRY_MAX_STREAK.
        self._drop_overdue_streak = 0
        # #1850 (second round, @indigomejor) — the HIGH-WATER mark: the newest
        # capture anchor ever seen, monotone and never cleared. It replaces the
        # earlier ``_drop_anchor_seen``, which held the previous poll's anchor
        # including None. That field could not survive a restart even if it were
        # persisted: the first poll after a restart has not read the portal yet,
        # so it wrote None over the restored value and the second poll refilled
        # the budget exactly as before. Restored from the vehicle cache below.
        self._drop_anchor_high_water: datetime | None = None
        # Consecutive EU-DA portal 5xx outages → escalating poll backoff (5/15/30m).
        self._consecutive_portal_5xx = 0
        # #1941 — the push gate warns once per entry when the brand's client has
        # no user-id slot at all, which is a permanent condition rather than the
        # transient one the old debug line implied.
        self._push_user_id_unsupported_logged = False

        # Per-VIN consecutive-failure counter (v1.8.7). Reset to 0 on every
        # successful poll. Used by ``is_vehicle_available`` to apply
        # ``_FAILURE_TOLERANCE`` before flipping availability — prevents
        # single-poll flicker from breaking automations.
        self.vehicle_failure_count: dict[str, int] = {}

        # Per-VIN timestamp of the last successful poll (v1.8.7). Used by
        # ``is_vehicle_available`` together with ``_STALE_CACHE_WINDOW`` to
        # keep entities visible during transient backend outages. Also
        # exposed in diagnostics so users can see how stale the cached
        # state is.
        self.vehicle_last_good_at: dict[str, datetime] = {}
        # #1439 — per-VIN last Data Act kickoff failure reason (HTTP status),
        # surfaced in diagnostics so a portal 503/4xx stays visible during backoff.
        self._data_act_kickoff_error: dict[str, str] = {}

        # v2.15.5 — ABRP (A Better Routeplanner) per-VIN last-successfully-
        # sent telemetry fingerprint. The "ABRP data changed" binary sensor
        # is ON when the current telemetry fingerprint differs from this; the
        # abrp_send service writes the fresh fingerprint here on a 200 so the
        # sensor flips back OFF (idempotent automation trigger). Empty until
        # the first successful send for a VIN.
        self.abrp_last_sent_fingerprint: dict[str, tuple[Any, ...]] = {}

        # Spritmonitor.de charging log (spritmonitor_push.py). Created on the
        # first poll that finds a car switched on in the options; None until
        # then, so an entry that never uses it keeps no state and makes no call.
        self._spritmonitor: Any = None

        # Per-VIN capabilities cache. Hydrated best-effort during setup.
        # Read by Capability-Filter Phase 3 (v1.13.0) at PRE-entity-
        # creation gating in ``cariad/_capabilities.py:cap_id_for`` and
        # consumed by ``is_command_known_unsupported`` (line ~1010).
        self.vehicle_capabilities: dict[str, dict[str, Any]] = {}
        self._capabilities_fetched_at: dict[str, datetime] = {}

        # Per-VIN per-command feature state. Hydrated lazily as commands
        # succeed or fail; entry creation is deferred to keep memory tight.
        self.feature_states: dict[str, dict[str, FeatureState]] = {}

        # Per-VIN command profile (Session 3A). Brand clients read this to
        # pick the right URL prefix — e.g. AudiClient swaps /vehicle/v1/
        # for /vehicle/v2/ on PPE/Premium models that 404 the v1 paths.
        # Default UNKNOWN means "use the brand client's current default
        # and let it auto-detect". Persisted only in memory — gets re-
        # learned on every restart, which is cheap (one extra 404 per
        # cold start per VIN).
        self.vehicle_command_profile: dict[str, CommandProfile] = {}

        # Reverse-geocoding cache: {(round(lat,3), round(lon,3)): result}
        self._geocode_cache: dict[tuple[float, float], dict[str, str | None]] = {}

        # v1.9.0 — Vehicle Data Scout state. Per-VIN dict of
        # {path -> UnexpectedField}, de-duped so the same drift seen on
        # every poll only reports once. Surfaced via the
        # ``api_observer_findings`` sensor and the
        # ``vehicle_data_scout_findings`` HA repair issue.
        self.unexpected_findings: dict[str, dict[str, UnexpectedField]] = {}

        # v1.9.0 — Error Reporter ring buffer (last 20 captured exceptions).
        # Surfaced via the ``error_reporter_count`` sensor and the
        # ``error_reporter_findings`` HA repair issue. Bounded so memory
        # and the diagnostics export size stay predictable.
        self.error_buffer: ErrorRingBuffer = ErrorRingBuffer()

        # b14 (experimental) — state-transition detector feeding the named-trigger
        # platform (trigger.py). No-op until a trigger subscribes; fed ONLY on the
        # real data push (async_set_updated_data(data), not the optimistic echoes).
        from .trigger_detect import VehicleTransitionDetector  # noqa: PLC0415

        self._transition_detector = VehicleTransitionDetector()

        # update_interval=None: no HA-level polling
        # Updates arrive reactively via _on_cc_update → async_set_updated_data
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=None,
        )

    def register_transition_listener(
        self,
        event_key: str,
        vin: str | None,
        callback: Callable[[dict[str, Any]], None],
    ) -> Callable[[], None]:
        """b14 (experimental) — subscribe to a vehicle state-transition event
        (e.g. ``started_charging``), optionally scoped to one VIN. Used by the
        named-trigger platform; returns an unsubscribe callable."""
        return self._transition_detector.register(event_key, vin, callback)

    async def async_setup(self) -> bool:
        """Authenticate and fetch initial vehicle data via own CARIAD client."""
        # #1848 — set when setup went on via volkswagen.de after the main
        # sign-in was refused; async_setup_entry reports it after setup.
        self.primary_refusal_reason: str | None = None
        # #1848 — the error behind a setup that returns False, so
        # async_setup_entry can tell a server outage from "no vehicles".
        self.setup_failure: Exception | None = None
        from homeassistant.helpers.aiohttp_client import async_get_clientsession  # noqa: PLC0415
        from .cariad import CariadClientFactory  # noqa: PLC0415
        from .cariad.exceptions import (  # noqa: PLC0415
            AuthenticationError,
            DeviceLoginExpiredError,
            PortalSessionExpiredError,
            TokenRefreshRetryError,
            RateLimitError,
            UpstreamUnavailableError,
        )

        # #1740 - the portal operator asked that requests to their domain carry a
        # dedicated user-agent. Handed in here rather than read off disk in the
        # connector, which is imported from inside coroutines.
        try:
            from .cariad.auth._eu_data_act import (  # noqa: PLC0415
                set_integration_version,
            )
            set_integration_version(self._integration_version())
        except Exception:  # noqa: BLE001
            pass

        brand    = self.entry.data[CONF_BRAND]
        # v3.0.0-alpha — a companion (ADB) entry carries no username/password
        # (the phone is already signed in), so read these defensively rather
        # than with a hard key access that would KeyError before the companion
        # branch below is even reached.
        username = self.entry.data.get(CONF_USERNAME, "")
        password = self.entry.data.get(CONF_PASSWORD, "")
        spin     = self.entry.data.get(CONF_SPIN) or ""

        # v2.4.1 (#281+#282) — OLA defense-in-depth Layer 2: read the
        # advanced power-user overrides from entry.data (or empty if not
        # set). Forwarded only to SEAT/CUPRA clients via the factory;
        # other brands ignore the kwargs cleanly. Empty string / missing
        # = use _ola_headers.py built-in defaults.
        from .const import CONF_OLA_APP_VERSION_OVERRIDE, CONF_OLA_USER_AGENT_OVERRIDE  # noqa: PLC0415
        ola_app_v = self.entry.data.get(CONF_OLA_APP_VERSION_OVERRIDE) or None
        ola_ua    = self.entry.data.get(CONF_OLA_USER_AGENT_OVERRIDE) or None

        # v2.10.4 — read OAuth client_id override from entry options
        # (preferred, set via OptionsFlow) with fallback to entry.data
        # (legacy / config-flow-time override).
        from .const import CONF_CLIENT_ID_OVERRIDE  # noqa: PLC0415
        client_id_override = (
            self.entry.options.get(CONF_CLIENT_ID_OVERRIDE)
            or self.entry.data.get(CONF_CLIENT_ID_OVERRIDE)
            or ""
        ).strip() or None

        # v3.0.0-alpha — companion (ADB) channel. A companion entry is served by
        # the CompanionClient over network ADB, not a CARIAD network client. It
        # duck-types the same read/command surface, so everything after this
        # point (client_id override, first fetch, poll loop) treats it like any
        # other client; the token/portal/MBB attributes it lacks are all read
        # via getattr(..., default) elsewhere, so those paths no-op cleanly.
        from .const import CONF_STRATEGY, STRATEGY_COMPANION_ADB  # noqa: PLC0415
        # #1774 — declared before the strategy branch so the hand-over further
        # down reads unconditionally. Only the non-companion branch fills it; an
        # ADB companion entry never talks to the portal.
        portal_session: Any = None
        if self.entry.data.get(CONF_STRATEGY) == STRATEGY_COMPANION_ADB:
            import time  # noqa: PLC0415

            from .companion import CompanionClient  # noqa: PLC0415
            from .const import (  # noqa: PLC0415
                CONF_ADB_HOST,
                CONF_ADB_PORT,
                CONF_VIN,
                DEFAULT_ADB_PORT,
            )

            from .const import (  # noqa: PLC0415
                CONF_COMPANION_ADDON_TOKEN,
                CONF_COMPANION_AGENT_TOKEN,
                CONF_COMPANION_CLOSE_APP,
                CONF_COMPANION_READ_CHARGE_DETAIL,
                CONF_COMPANION_READ_CLIMATE_DETAIL,
                CONF_COMPANION_READ_CLIMATE_SETTINGS,
                CONF_COMPANION_READ_DEPARTURE_TIMES,
                CONF_COMPANION_READ_CHARGING_LOCATIONS,
                CONF_COMPANION_READ_DRIVING_DATA,
                CONF_COMPANION_READ_PARKING_POSITION,
                CONF_COMPANION_READ_VEHICLE_HEALTH,
                CONF_COMPANION_USE_ADDON,
                CONF_COMPANION_USE_RELAY,
                CONF_COMPANION_WAKE_SLEEP,
            )

            def _companion_opt(key: str) -> bool:
                """Companion opt-ins are set at setup and editable in options."""
                return bool(
                    self.entry.options.get(key, self.entry.data.get(key, False))
                )

            # v4.4.0 (#968) — each deeper nav path carries its own opt-in, so a
            # user who wants the odometer does not silently also get a walk
            # through the navigation screens for the parking position.
            _nav_opt_ins = {
                name
                for name, key in (
                    ("charge_detail", CONF_COMPANION_READ_CHARGE_DETAIL),
                    ("vehicle_health", CONF_COMPANION_READ_VEHICLE_HEALTH),
                    ("climate_detail", CONF_COMPANION_READ_CLIMATE_DETAIL),
                    ("climate_settings", CONF_COMPANION_READ_CLIMATE_SETTINGS),
                    ("departure_times", CONF_COMPANION_READ_DEPARTURE_TIMES),
                    ("charging_locations", CONF_COMPANION_READ_CHARGING_LOCATIONS),
                    ("driving_data", CONF_COMPANION_READ_DRIVING_DATA),
                    ("parking_position", CONF_COMPANION_READ_PARKING_POSITION),
                )
                if _companion_opt(key)
            }
            # v4.4.0 (#968) — relay mode: the phone's agent app calls US. Build
            # its broker before the client so the endpoint is live by the time
            # the first poll waits for the agent to check in.
            _relay_broker = None
            if bool(self.entry.data.get(CONF_COMPANION_USE_RELAY, False)):
                from .companion.relay import register_relay  # noqa: PLC0415

                _relay_broker = register_relay(
                    self.hass,
                    self.entry.entry_id,
                    str(self.entry.data.get(CONF_COMPANION_AGENT_TOKEN, "") or ""),
                )
            self._cariad_client = CompanionClient(
                brand=brand,
                vin=self.entry.data[CONF_VIN],
                host=self.entry.data[CONF_ADB_HOST],
                port=self.entry.data.get(CONF_ADB_PORT, DEFAULT_ADB_PORT),
                adbkey_path=self.hass.config.path(".storage", "vag_connect_adbkey"),
                time_fn=time.monotonic,
                # v4.4.0 — options THEN data (the convention elsewhere in this
                # file). The Options flow writes to entry.options, so reading
                # only entry.data left both companion toggles inert unless they
                # had been set during initial setup — a user who ticked "read
                # charge detail" afterwards saw nothing happen (#968).
                read_charge_detail=_companion_opt(CONF_COMPANION_READ_CHARGE_DETAIL),
                wake_sleep=_companion_opt(CONF_COMPANION_WAKE_SLEEP),
                close_app=_companion_opt(CONF_COMPANION_CLOSE_APP),
                lock_allowed=self.companion_lock_allowed,
                # #968 — when set, host/port above address the ADB Bridge
                # add-on rather than the phone (Android 11+ wireless debugging
                # needs the real adb binary, which the add-on bundles).
                use_addon=bool(
                    self.entry.data.get(CONF_COMPANION_USE_ADDON, False)
                ),
                addon_token=str(
                    self.entry.data.get(CONF_COMPANION_ADDON_TOKEN, "") or ""
                ),
                relay_broker=_relay_broker,
                nav_opt_ins=_nav_opt_ins,
            )
            # v2.26.0 (ckomma #21) — re-apply a rate-limit backoff persisted
            # before a restart, so an account lockout is not cleared just by
            # restarting HA.
            from .const import (  # noqa: PLC0415
                CONF_COMPANION_LAST_WRITE_AT,
                CONF_COMPANION_RATE_LIMIT_UNTIL,
            )
            _rl = self.entry.data.get(CONF_COMPANION_RATE_LIMIT_UNTIL)
            if _rl and hasattr(self._cariad_client, "restore_rate_limit"):
                self._cariad_client.restore_rate_limit(float(_rl))
            # Likewise the last command time, so a restart cannot shorten the
            # minimum gap between commands.
            _lw = self.entry.data.get(CONF_COMPANION_LAST_WRITE_AT)
            if _lw and hasattr(self._cariad_client, "restore_last_write"):
                self._cariad_client.restore_last_write(float(_lw))
        else:
            session = async_get_clientsession(self.hass)
            # #1774 (@kalwados) — one jar-isolated session per config entry, for
            # the EU Data Act portal only. The portal authenticates with cookies,
            # so Home Assistant's shared session meant two entries for two
            # accounts wrote their portal cookies into the same jar: the second
            # login overwrote the first and both entries read whichever car
            # authenticated last. He had both of his cars on both hubs with
            # neither working, which is exactly that.
            #
            # ``async_create_clientsession`` ties the session's cleanup to this
            # config entry, so unloading the entry closes it; there is nothing to
            # unwind by hand. Fail-soft: if the session cannot be created we pass
            # None and the client keeps its previous behaviour rather than
            # failing setup — a shared jar is a wrong reading, an exception here
            # would be no integration at all.
            try:
                from homeassistant.helpers.aiohttp_client import (  # noqa: PLC0415
                    async_create_clientsession,
                )
                portal_session = async_create_clientsession(self.hass)
            except Exception as _exc:  # noqa: BLE001
                _LOGGER.debug(
                    "VW Group Connect: no isolated portal session (%s); falling "
                    "back to the shared one. A second config entry for a "
                    "different portal account may read the wrong car.",
                    type(_exc).__name__,
                )
            self._cariad_client = CariadClientFactory.create(
                brand, session, username, password, spin,
                # v2.15.1 (#503) — Volkswagen US/Canada region. Only the
                # volkswagen_na client consumes it; every other brand ignores
                # the kwarg. Default "us" for entries created before this field.
                country=self.entry.data.get(CONF_COUNTRY, "us"),
                ola_app_version_override=ola_app_v,
                ola_user_agent_override=ola_ua,
            )
        # #1774 — hand the isolated portal session over AFTER construction, the
        # same way the locale and the MBB client id are handed over below. The
        # five brand clients that use the portal each define their own
        # ``__init__`` with a fixed signature, so threading a new keyword
        # through the factory would mean editing five constructors and the
        # factory for something only the portal cares about. The connector is
        # not built until the first poll, well after this point, so setting the
        # attribute here is in time.
        if portal_session is not None:
            try:
                self._cariad_client._portal_session = portal_session
            except Exception:  # noqa: BLE001
                _LOGGER.debug(
                    "VW Group Connect: could not attach the isolated portal "
                    "session; a second entry for a different portal account "
                    "may read the wrong car (#1774)."
                )

        # v4.7.12 (#584) — hand every brand client the HA instance locale so
        # market-scoped paths (MBB fs-car ``{country}``) can fall back to the
        # user's real country instead of a hard "DE". Fail-soft; the Škoda
        # keygen headers read the same attributes.
        try:
            setattr(self._cariad_client, "_ha_language", self.hass.config.language or "")
            setattr(self._cariad_client, "_ha_country", self.hass.config.country or "")
        except Exception:  # noqa: BLE001
            pass
        # v2.10.4 — push the user-supplied OAuth client_id override
        # onto the underlying IDKAuth instance so the AuthConfigResolver
        # prepends it to the chain. No-op when override is None.
        if client_id_override and hasattr(self._cariad_client, "_auth"):
            inner_auth = getattr(self._cariad_client, "_auth", None)
            if inner_auth is not None and hasattr(
                inner_auth, "set_user_client_id_override"
            ):
                inner_auth.set_user_client_id_override(client_id_override)

        # v2.14.0 — OPT-IN, BETA. When the entry was created via the
        # "Volkswagen.de website (beta)" config-flow option, flip the brand
        # client into website-authproxy mode BEFORE the first authenticate().
        # Gated on the explicit per-entry flag + brand == volkswagen + the
        # client supporting the setter, so this is a no-op for every other
        # entry and leaves all existing strategy paths untouched.
        from .const import (  # noqa: PLC0415
            CONF_WEBSITE_AUTHPROXY,
            CONF_WEBSITE_COOKIES,
        )
        if (
            brand == "volkswagen"
            and self.entry.data.get(CONF_WEBSITE_AUTHPROXY)
            and hasattr(self._cariad_client, "set_website_authproxy_mode")
        ):
            # v2.14.3 — hand the brand client the cookies the config flow
            # persisted after its login (incl. email-OTP). _arm_website_proxy
            # hydrates them before begin_login() so the session resumes without
            # re-prompting the OTP on this setup/restart. Empty list / absent =
            # the prior fresh-login behaviour (which re-raised on 2FA).
            persisted_cookies = self.entry.data.get(CONF_WEBSITE_COOKIES) or []
            self._cariad_client.set_website_authproxy_mode(
                True, cookies=persisted_cookies,
            )
            _LOGGER.info(
                "VW Group Connect: volkswagen.de website-authproxy mode enabled "
                "(opt-in, read-only beta) for this entry%s.",
                " — resuming from persisted cookies" if persisted_cookies
                else "",
            )

        # v1.19.2 (#118 eismarkt) — token persistence wire-up.
        # Load any persisted IDK tokens from HA storage BEFORE the
        # first authenticate() so HACS updates / HA restarts don't
        # force a full re-login (was burning ~2-3s + counting against
        # daily quota + occasionally triggering the v1.8.7 token-
        # refresh-storm protection on consecutive transient failures).
        # Hook the persistence callback so every successful refresh
        # writes back automatically.
        from homeassistant.helpers.storage import Store  # noqa: PLC0415
        from .cariad.auth._token_storage import (  # noqa: PLC0415
            TokenStorage,
            payload_version_for_brand,
            storage_key_for_entry,
            _STORAGE_VERSION,
        )
        store: Store[dict[str, Any]] = Store(
            self.hass,
            _STORAGE_VERSION,
            storage_key_for_entry(self.entry.entry_id),
        )
        # #118. The version this entry's file is WRITTEN under follows the
        # brand: Volkswagen US and Canada writes one that releases from before
        # it stored tokens discard instead of tripping over. Loading reads
        # either. See ``_READABLE_PAYLOAD_VERSIONS``.
        self._token_storage = TokenStorage(
            store, payload_version=payload_version_for_brand(brand),
        )
        persisted = await self._token_storage.load()

        # b13 — Portal-safety: restore the last-known-good vehicle snapshot so
        # entities show their recorded values immediately on restart (not
        # "unknown" until the first poll completes), and a first-poll outage
        # still has a cache to fall back to. Best-effort; never blocks setup.
        from homeassistant.helpers.json import JSONEncoder  # noqa: PLC0415
        from .cariad.vehicle_cache import (  # noqa: PLC0415
            VEHICLE_CACHE_VERSION,
            strip_held,
            vehicle_cache_key,
        )
        self._vehicle_store: Store[dict[str, Any]] = Store(
            self.hass,
            VEHICLE_CACHE_VERSION,
            vehicle_cache_key(self.entry.entry_id),
            encoder=JSONEncoder,
        )
        try:
            cached = await self._vehicle_store.async_load()
        except Exception:  # noqa: BLE001
            cached = None
        # #1850 (second round, @indigomejor) — restore the drop-retry budget
        # BEFORE the vehicle restore and independently of it: a store that holds
        # the budget but no vehicles still has to stop a restart handing the
        # three fast polls back. Defensive by contract; see the helper.
        _identity_ok = True
        if isinstance(cached, dict):
            from .cariad.vehicle_cache import (  # noqa: PLC0415
                account_identity_hash,
                drop_state_from_cache,
            )
            (
                self._drop_anchor_high_water,
                self._drop_overdue_streak,
            ) = drop_state_from_cache(
                cached.get("drop_state"),
                datetime.now(tz=timezone.utc),
                _DROP_RETRY_MAX_STREAK,
            )
            if self._drop_anchor_high_water is not None:
                _LOGGER.debug(
                    "EU Data Act portal: restored the drop-retry budget "
                    "(anchor %s, %d/%d polls spent) — a restart no longer "
                    "refills it (#1850)",
                    self._drop_anchor_high_water.isoformat(),
                    self._drop_overdue_streak, _DROP_RETRY_MAX_STREAK,
                )
            # #1973 — restore the 5xx retry memory the same defensive way.
            _restore_5xx = getattr(self._cariad_client, "restore_5xx_memory", None)
            if callable(_restore_5xx):
                try:
                    _n_5xx = _restore_5xx(
                        cached.get("retry_5xx"),  # 5xx-restore
                    )
                except Exception:  # noqa: BLE001
                    _n_5xx = 0
                if isinstance(_n_5xx, int) and _n_5xx > 0:
                    _LOGGER.debug(
                        "Restored the 5xx retry memory for %d endpoint(s) — "
                        "a restart no longer refills it (#1973)", _n_5xx,
                    )
            # #1878 — only resurrect the VEHICLE snapshot (SoC / position / …)
            # when it belongs to THIS entry's current account. A reauth onto a
            # different account keeps the same entry id, so the stored snapshot
            # would otherwise carry the old account's values. Discard ONLY on a
            # present-and-different stored fingerprint; an absent one (a pre-#1878
            # snapshot) is kept and backfilled on the next save, so no existing
            # cache is wiped once on upgrade. The drop-retry budget above is
            # account-independent and is never gated.
            from .const import CONF_VIN  # noqa: PLC0415
            _stored_identity = cached.get("identity_hash")
            _current_identity = account_identity_hash(
                self.entry.data.get(CONF_USERNAME)
                or self.entry.data.get(CONF_VIN)
            )
            if _stored_identity is not None and _stored_identity != _current_identity:
                _identity_ok = False
                _LOGGER.info(
                    "VW Group Connect: discarding the cached vehicle snapshot "
                    "for %s — it belongs to a different account than this "
                    "re-authenticated entry (#1878).", brand,
                )
        # #2077 — the charged-energy count belongs to the account like the
        # vehicle snapshot, so it is restored under the same identity check.
        if _identity_ok and isinstance(cached, dict):
            _restore_ledger = getattr(
                self._cariad_client, "restore_charge_ledger", None
            )
            if callable(_restore_ledger):
                try:
                    _restore_ledger(cached.get("charge_ledger"))
                except Exception:  # noqa: BLE001
                    pass
            _saved_ledger = cached.get("charge_ledger")
            if isinstance(_saved_ledger, dict) and _saved_ledger:
                self._charge_ledger_last = _saved_ledger
        if _identity_ok and cached and isinstance(cached.get("vehicles"), dict):
            _restored_vins: list[str] = []
            with self._vehicles_lock:
                for vin, vdata in cached["vehicles"].items():
                    if vin == "_meta" or vin in self.vehicles:
                        continue
                    if isinstance(vdata, dict):
                        # A held push value never comes back from the vehicle
                        # cache: the hold's own store is its only keeper, with
                        # its real capture time and an expiry. A still-fresh
                        # reading is merged again on the first read that brings
                        # data (a held value never fills a failed or empty
                        # read); an expired one, or one whose link was removed,
                        # is simply gone.
                        restored = dict(strip_held(vdata))
                        restored["_restored"] = True
                        restored["_poll_failed"] = False
                        normalize_enum_states(restored)  # #1739 — see docstring
                        self._redecide_stale(restored)
                        self.vehicles[vin] = restored
                        _restored_vins.append(vin)
            # #6 — seed the last-known-good time from the snapshot's own save
            # time so the availability gate tolerates a first failed poll after
            # a restart instead of blanking every entity, even though a valid
            # cached snapshot is loaded (entity_base requires last_good).
            self._seed_last_good_from_snapshot(cached.get("saved_at"), _restored_vins)
            self._seed_companion_synced_at(_restored_vins)
            _LOGGER.debug(
                "VW Group Connect portal-safety: restored %d cached vehicle(s) "
                "for %s", len(self.vehicles), brand,
            )

        # The sweep v4.12.0's changelog promised and never shipped. A repair id
        # carrying a raw VIN survives the upgrade that stopped new ones being
        # created, because the only deletes live inside the raise and clear of
        # that same repair — neither of which fires for an export parked in
        # "timed_out", nor for a vehicle that has stopped polling at all.
        #
        # #923 (@skornehl) — this used to sit inside the cache-restore branch
        # above, on the reasoning that restored VINs are the ones that can still
        # hold such a card. Both halves of that were too narrow: an entry with
        # no cached snapshot never swept at all, and the card he found belonged
        # to a sold, disabled vehicle that is in no VIN list this code can
        # build. The sweep now walks the issue registry itself, so it needs
        # neither the branch nor a complete VIN list, and it runs on every
        # setup.
        try:
            from .repairs import (  # noqa: PLC0415
                sweep_legacy_raw_vin_issues,
            )

            sweep_legacy_raw_vin_issues(
                self.hass, self.entry.entry_id, list(self.vehicles.keys())
            )
        except Exception:  # noqa: BLE001
            # Tidying old cards must never be the reason an entry fails to set
            # up. The leak is bad; an integration that will not start is worse,
            # and the card stays deletable by hand either way.
            _LOGGER.debug("legacy repair-id sweep skipped", exc_info=True)

        # b13 — setup flags an entry when the user asked for MBB commands but
        # the command channel could not be minted (the portal entry was created
        # read-only). Surface a clear repair so it's a known limit, not a
        # silent missing-command-entities failure.
        # #1809 — pick the notice by the RECORDED reason. The Car-Net verdict
        # ("the durable login answered Unknown user") is only told when the
        # backend actually answered it; an undetermined mint failure gets its
        # own wording rather than borrowing that one.
        # An entry written before the reason key existed has no reason, and
        # falls through to the behaviour it already had.
        _blocked_reason = str(
            self.entry.data.get(CONF_MBB_COMMANDS_BLOCKED_REASON, "") or ""
        )
        _issue_key = ""
        if self.entry.data.get(CONF_MEB_COMMANDS_UNAVAILABLE):
            _issue_key = "meb_commands_unavailable"
        elif _blocked_reason == "unknown":
            _issue_key = "mbb_mint_failed"
        from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415
        # The issue id follows the reason, so a Reconfigure that changes the
        # reason (or arms the channel) must take the previous notice down,
        # or two contradictory notices stand side by side for one entry.
        for _other in ("meb_commands_unavailable", "mbb_mint_failed"):
            if _other != _issue_key:
                ir.async_delete_issue(
                    self.hass, DOMAIN, f"{_other}_{self.entry.entry_id}"
                )
        if _issue_key:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"{_issue_key}_{self.entry.entry_id}",
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=_issue_key,
                translation_placeholders={"brand": self.entry.data.get(CONF_BRAND, "")},
            )

        # v2.7.0 — config_flow's browser-login (DAG) flow stashes the
        # initial tokens in entry.data["dag_initial_tokens"] because
        # the persistent storage hadn't been set up yet at that point.
        # Promote those into the persistent store on the first run, then
        # behave like a normal restart from cached tokens.
        if persisted is None:
            dag_initial = self.entry.data.get("dag_initial_tokens")
            if dag_initial:
                from .cariad.models import TokenSet  # noqa: PLC0415
                persisted = TokenSet(
                    access_token=str(dag_initial.get("access_token", "")),
                    refresh_token=str(dag_initial.get("refresh_token", "")),
                    id_token=str(dag_initial.get("id_token", "")),
                    expires_at=float(dag_initial.get("expires_at", 0.0)),
                    strategy=str(dag_initial.get("strategy", "")),
                )
                _LOGGER.debug(
                    "VW Group Connect: bootstrapping with DAG initial tokens "
                    "for %s (strategy=%s)", brand, persisted.strategy,
                )
                # Save immediately so the entry.data copy can be cleaned
                # up on a subsequent config_flow update.
                await self._token_storage.save(persisted)

            # v4.7.7 (#1337) — Porsche: the config flow already solved the
            # captcha and got a token; it stashed it in entry.data so the FIRST
            # coordinator setup reuses it (via the never-captcha-gated
            # /oauth/token refresh) instead of running a SECOND interactive login
            # — another captcha — right after setup. Promote it into the
            # persistent store; from then on it's a normal cached-token restart.
            porsche_initial = self.entry.data.get("porsche_initial_tokens")
            # v4.7.8 — only a token WITH a refresh_token is worth bridging: the
            # client silently ignores a refresh-less one while this code would
            # still skip authenticate(), leaving the entry with no token at all.
            if (
                persisted is None
                and porsche_initial
                and porsche_initial.get("refresh_token")
            ):
                from .cariad.models import TokenSet  # noqa: PLC0415
                persisted = TokenSet(
                    access_token=str(porsche_initial.get("access_token", "")),
                    refresh_token=str(porsche_initial.get("refresh_token", "")),
                    id_token=str(porsche_initial.get("id_token", "")),
                    expires_at=float(porsche_initial.get("expires_at", 0.0) or 0.0),
                    strategy=str(porsche_initial.get("strategy", "") or "porsche"),
                )
                _LOGGER.debug(
                    "VW Group Connect: bootstrapping Porsche with the config-flow "
                    "login token for %s — skipping a second interactive login",
                    brand,
                )
                await self._token_storage.save(persisted)
            # v4.7.8 — promoted or not (a reauth/reconfigure writes the store
            # directly AND stashes a copy here), the entry.data copy is never
            # the source of truth: strip it so no plaintext token lingers in
            # core.config_entries and no stale copy can be re-promoted later
            # (storage-version bump, corrupted file, .storage restore).
            if "porsche_initial_tokens" in self.entry.data:
                _cleaned = {
                    k: v for k, v in self.entry.data.items()
                    if k != "porsche_initial_tokens"
                }
                _self_update_entry(self, data=_cleaned)

        # VW EU Two-Way (650d46ca): when armed, the modern-BFF device-grant token
        # is the PRIMARY. Activate it from entry.data on the config_flow reload
        # (overriding an older primary); once the re-mint has saved a device_grant
        # token to storage, that fresher one wins on later restarts.
        from .const import (  # noqa: PLC0415
            CONF_VWEU_DEVICE_GRANT,
            CONF_VWEU_TWOWAY_EMAIL,
            CONF_VWEU_TWOWAY_PASSWORD,
            CONF_VWEU_TWOWAY_TOKENS,
        )
        if self.entry.data.get(CONF_VWEU_DEVICE_GRANT):
            _tw = self.entry.data.get(CONF_VWEU_TWOWAY_TOKENS) or {}
            if isinstance(_tw, dict) and _tw.get("access_token"):
                _tw_exp = float(_tw.get("expires_at", 0.0) or 0.0)
                _p_dg = (
                    persisted is not None
                    and getattr(persisted, "strategy", "") == "device_grant"
                )
                _p_exp = float(getattr(persisted, "expires_at", 0.0) or 0.0)
                # Activate the entry.data token when storage has no device_grant
                # token yet, OR when the entry.data token is FRESHER — a re-arm
                # (config_flow just minted a newer one) must not be shadowed by a
                # stale stored token from a prior account/password.
                if not _p_dg or _tw_exp > _p_exp:
                    from .cariad.models import TokenSet  # noqa: PLC0415
                    persisted = TokenSet(
                        access_token=str(_tw.get("access_token", "")),
                        refresh_token=str(_tw.get("refresh_token", "")),
                        id_token=str(_tw.get("id_token", "")),
                        expires_at=_tw_exp,
                        strategy="device_grant",
                    )
        elif (
            brand == "volkswagen"
            and persisted is not None
            and getattr(persisted, "strategy", "") == "device_grant"
        ):
            # Rollback: the user removed VW EU Two-Way, but a device_grant token is
            # still in storage. Discard it so the entry re-authenticates via the
            # normal chain instead of silently keeping the removed channel alive.
            # BRAND-GATED to volkswagen: 'device_grant' is ALSO the normal durable
            # strategy for Audi/Škoda/SEAT/CUPRA DAG entries — discarding theirs
            # here would throw away their refreshable token every restart (#118).
            persisted = None

        if persisted is not None:
            self._cariad_client.set_persisted_tokens(persisted)
            # v2.15.0 — thread the registered MBB X-Client-Id into the client
            # so the durable MBB strategy's refresh + VSR read + RLU command
            # all send the same client id that minted the bearer (a mismatch
            # 403s). No-op for every non-MBB entry (attribute defaults to "").
            if getattr(persisted, "strategy", "") == "mbb":
                self._cariad_client._mbb_client_id = self.entry.data.get(
                    "mbb_client_id", ""
                )
                # User-supplied VIN(s) — the fal-scoped MBB bearer can't list
                # the garage, so get_vehicles returns these directly.
                from .const import CONF_MBB_VINS  # noqa: PLC0415
                mbb_vins = self.entry.data.get(CONF_MBB_VINS) or []
                if isinstance(mbb_vins, str):
                    mbb_vins = [
                        v.strip().upper()
                        for v in mbb_vins.replace(",", " ").split()
                        if v.strip()
                    ]
                self._cariad_client._mbb_manual_vins = list(mbb_vins)
            # VW EU Two-Way (650d46ca): thread the stored credentials so the
            # base.py re-mint branch can headlessly renew the 1h token.
            if self.entry.data.get(CONF_VWEU_DEVICE_GRANT):
                from .cariad.auth._device_grant import (  # noqa: PLC0415
                    VWEU_TWOWAY_DISABLED,
                )
                if VWEU_TWOWAY_DISABLED:
                    # VW disabled the 650d46ca grant on 2026-08-18, so a re-mint
                    # can only 403. Do NOT thread the password (that keeps
                    # base.py from spending its 3/h re-mint budget on a dead
                    # login) and raise a one-time informational Repair so an
                    # existing user learns why + how to move on (MBB beta / EU-DA
                    # reads / remove the dead channel in options).
                    ir.async_create_issue(
                        self.hass,
                        DOMAIN,
                        f"vweu_twoway_disabled_{self.entry.entry_id}",
                        is_fixable=False,
                        is_persistent=False,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key="vweu_twoway_disabled",
                    )
                else:
                    self._cariad_client._vweu_email = self.entry.data.get(
                        CONF_VWEU_TWOWAY_EMAIL, ""
                    )
                    self._cariad_client._vweu_password = self.entry.data.get(
                        CONF_VWEU_TWOWAY_PASSWORD, ""
                    )
        # Fire-and-forget save callback — never blocks API path.
        self._cariad_client.on_tokens_changed = self._token_storage.save

        try:
            # If persisted tokens were loaded successfully, the next
            # API call will use them directly; the 401 path triggers
            # _refresh_tokens which writes back. We still call
            # authenticate() if NO persisted tokens exist (first setup,
            # storage cleared, or version mismatch).
            # v2.12.1 (#393) — the EU Data Act portal strategy persists a
            # cookie-session SENTINEL token (no usable bearer, and the
            # cookie jar isn't restored across restarts). Reusing it skips
            # the portal login, so the connector is never rebuilt and
            # get_vehicles falls through to the dead CARIAD BFF with the
            # sentinel → HTTP 400 "missing or invalid auth header". Force a
            # fresh login for that strategy so the cookie session + the
            # portal connector are re-established on every restart.
            # v2.14.0 — the website-authproxy sentinel is the same shape: a
            # cookie session, no usable bearer, and the cookie jar isn't
            # restored across restarts. Reusing it would skip the login and
            # leave _website_proxy unarmed → get_status falls through to the
            # dead BFF. Force a fresh login so the connector is rebuilt.
            persisted_is_portal = (
                persisted is not None
                and persisted.strategy in (
                    "data_act_portal", "website_authproxy",
                )
            )
            # #1848 — a refused main sign-in no longer takes a healthy
            # volkswagen.de channel down with it, see _may_continue_on_vwde.
            primary_refusal: AuthenticationError | None = None
            if persisted is None or persisted_is_portal:
                try:
                    await self._cariad_client.authenticate()
                except AuthenticationError as err:
                    if not self._may_continue_on_vwde(err, persisted):
                        raise
                    primary_refusal = err
                else:
                    # v2.14.3 — the website-authproxy login rotates the cookie
                    # jar; persist the fresh cookies back so the NEXT
                    # setup/restart resumes the session (and keeps skipping the
                    # OTP prompt). Guarded so it only ever touches
                    # website-authproxy entries.
                    self._persist_website_cookies()
            else:
                _LOGGER.debug(
                    "VW Group Connect: using persisted IDK tokens for %s "
                    "— skipping fresh login",
                    brand,
                )
            # v2.15.0b1 (C1) — arm any supplementary read channel (e.g. vw.de)
            # AFTER the primary authenticate, so the per-poll merge has it.
            # No-op when none configured; fail-soft (primary unaffected).
            await self._arm_supplementary_channels()
            refusal_vins: list[str] | None = None
            if primary_refusal is not None:
                refusal_vins = await self._vins_kept_after_primary_refusal()
                if not refusal_vins:
                    # The channels were armed for the check; setup fails, so
                    # nothing will close them on unload.
                    _close = getattr(self._cariad_client, "close_supplementary", None)
                    if _close is not None:
                        try:
                            await _close()
                        except Exception:  # noqa: BLE001
                            pass
                    raise primary_refusal
                self.primary_refusal_reason = self._auth_refusal_reason(
                    primary_refusal
                )
                _LOGGER.warning(
                    "VW Group Connect: the main sign-in for %s was refused "
                    "(%s). volkswagen.de still lists the car, so the entry "
                    "keeps running on it for %d vehicle(s); a new sign-in is "
                    "requested.",
                    brand,
                    self.primary_refusal_reason,
                    len(refusal_vins),
                )
            # v2.15.0b7 — pre-warm the EU Data Act dictionary cache OFF the event
            # loop so the Scout report's describe() lookups (which run in-loop)
            # never trigger a blocking 288 KB file read. lru_cached → one warm-up.
            try:
                from .cariad.auth import eu_data_dictionary as _dd  # noqa: PLC0415
                await self.hass.async_add_executor_job(_dd._load)
            except Exception:  # noqa: BLE001
                pass
            _enum_ok = False
            try:
                if refusal_vins is not None:
                    # #1848: the refused main channel cannot list; the cars
                    # come from the snapshot, and nothing is pruned.
                    vins = refusal_vins
                else:
                    vins = await self._cariad_client.get_vehicles()
                    _enum_ok = True
            except (AuthenticationError, TokenRefreshRetryError) as _first_err:
                # v2.21.1 (#875) — persisted IDK/legacy tokens can no longer be
                # refreshed (VW's device-attestation wall 403s the refresh). We
                # skipped the fresh login above because they weren't a portal
                # strategy, so ``_eu_portal`` was never armed and get_vehicles
                # hit the dead BFF path. The portal login ITSELF still works, so
                # don't kill the entry with "invalid credentials" — do the fresh
                # login we skipped and retry once. Portal-persisted / no-persisted
                # entries already did their fresh login above, so for them the
                # failure is genuine → re-raise unchanged.
                # #1222 — if that retry (or a portal / no-persisted primary) is
                # ALSO dead upstream (VW disabled the login on 2026-08-18), do NOT
                # tear the whole entry down: fall back to enumerating via the EU
                # Data Act portal, which serves reads independently of this
                # sign-in, so the eu_data_act sensors stay live and only the dead
                # channel is degraded (per-VIN reads resume via the poll loop's
                # supplementary revive). No EU Data Act channel → [] → re-raise →
                # original invalid_credentials behaviour (strict no-op).
                # #1947 follow-up — the catch above ALSO takes the transient
                # classification, and that is the whole fix. #1318 (2026-09-01)
                # reclassified every non-invalid_grant refresh rejection as
                # TokenRefreshRetryError, a deliberate SIBLING of
                # AuthenticationError so a blip would stop bouncing users to a
                # reauth prompt. This ladder was built 13 days earlier
                # (3d5b542d, 2026-08-19) and was never widened, so from that day
                # the very failure it exists for walked straight past it: the
                # catch-all at the end of async_setup returns False, and the
                # entry point renders that as "No vehicles found for this
                # account. The login itself worked" — on an account whose car is
                # plainly visible in the portal. @mortenmoulder called that
                # message "very strange", and he was right; it was never about
                # vehicles.
                # The sibling classification is correct for the POLL loop, which
                # keeps the entry live on its last snapshot while a hiccup
                # passes. Setup has no snapshot, so "transient" there means
                # retrying the same dead token file every 160 s with nothing in
                # the loop able to change the outcome. The only exit users found
                # was deleting the entry, which works solely because it wipes
                # .storage/vag_connect_tokens_<entry_id>. Widened here and ONLY
                # here: _is_selfhealing_poll_error keeps its classification, and
                # TokenRefreshRetryError stays a sibling (both pinned by tests).
                try:
                    if persisted is None or persisted_is_portal:
                        raise
                    # v4.7.8 (#1337) — Porsche's client already falls back to a
                    # fresh interactive login inside its own refresh path, so
                    # reaching here means that login ALREADY failed (captcha or
                    # dead credentials). A second identical attempt would only
                    # submit the same credentials twice per restart — the exact
                    # retry pressure that has locked Porsche accounts. Re-raise.
                    if brand == "porsche":
                        raise
                    # #1964: a stored browser (Auth0) session is never answered
                    # with the fresh sign-in below. On an entry that kept its
                    # password that sign-in is the password chain. Where its
                    # password variants are refused, the read-only portal
                    # sign-in at its end is what succeeds, and authenticate()
                    # hands that result to the token store: one failed request
                    # at start put a portal session where the browser session
                    # was, every later start loaded that, and nothing tried
                    # the browser session again or said it was gone. The
                    # password cannot bring that session back in any case.
                    # Whatever is raised here goes to the separate portal
                    # channel first (the except just below), as for Porsche;
                    # only when that serves no vehicle does it leave setup.
                    # Only the plain refusal (for one, a refresh token the
                    # sign-in service calls dead) is turned into "sign in
                    # again"; an entry without a password got that reason
                    # before as well, from authenticate() itself, but also
                    # for a mere blip. Everything else is raised as it came:
                    # the transient sibling ends in "not ready" and a retry
                    # with the same stored session, and a subclass that names
                    # its own cause (terms, consent, ...) keeps its own
                    # notice. A refusal that the refresh counts as transient
                    # but that never passes is retried without a prompt; the
                    # place to name such an answer is _HARD_REFRESH_ERRORS.
                    if persisted.strategy == "auth0":
                        if type(_first_err) is AuthenticationError:
                            raise DeviceLoginExpiredError(
                                "strategy=auth0"
                            ) from _first_err
                        raise
                    _LOGGER.info(
                        "VW Group Connect: persisted tokens for %s no longer "
                        "refresh (VW attestation wall) — falling back to a fresh "
                        "login and retrying vehicle enumeration",
                        brand,
                    )
                    await self._cariad_client.authenticate()
                    await self._arm_supplementary_channels()
                    vins = await self._cariad_client.get_vehicles()
                    _enum_ok = True
                except (AuthenticationError, TokenRefreshRetryError):
                    # #1947 follow-up — the retry can be refused the same
                    # transient way (the shared id_token login path raises it
                    # too, see auth/_mbboauth.py), so this rung needs the same
                    # pair. Without it the fresh login above only moves the dead
                    # end one step later and the portal is still never asked.
                    vins = await self._enumerate_via_eu_data_act_fallback()
                    if not vins:
                        raise
            except UpstreamUnavailableError as _list_err:
                # #2135 — the vehicle list answers 5xx (the portal moved on
                # 2026-11-16 and its list endpoint returned 503 on the new
                # host). An entry that already knows its cars starts with them
                # instead of failing setup; nothing is pruned because
                # ``_enum_ok`` stays False. A new setup has no cars to start
                # with, so it still fails and retries.
                vins = [v for v in self.vehicles if not str(v).startswith("_")]
                if not vins:
                    raise
                _LOGGER.warning(
                    "VW Group Connect: the vehicle list answered HTTP %s for "
                    "%s — starting with the %d car(s) from the last successful "
                    "start",
                    _list_err.status, brand, len(vins),
                )
            # #1628 — capture the authoritative account VIN set BEFORE the cache
            # fallback below, and ONLY from a genuine enumeration (get_vehicles);
            # never from the EU-DA fallback (can be partial) or the cache fallback.
            _account_vins = set(map(str, vins)) if (_enum_ok and vins) else None
            # Restart resilience: enumeration still empty (e.g. an acpp / read-only
            # silo whose first post-restart read 401'd, or a transient enumeration
            # failure) — fall back to the VINs already restored from the
            # last-known-good cache instead of tearing the entry down. get_status
            # then decides per-VIN (a raise keeps the restored snapshot via the
            # keep-loop), so entities show last-known-good rather than unavailable.
            if not vins:
                vins = [v for v in self.vehicles if not str(v).startswith("_")]
            if not vins:
                return False

            # #1628 (ekirchma) — a car removed from the account was polled forever:
            # the vehicle set is only enumerated at setup and cached VINs were never
            # reconciled against the live account, so a 404-ing deleted car kept
            # spamming the error log. On a genuine, non-empty enumeration, prune any
            # cached VIN no longer on the account (and its per-VIN sidecar state) so
            # a reload/restart clears it; the pruned VIN then leaves the pushed data
            # and _async_remove_stale_devices drops its device on the next push. The
            # authoritative-only gate means a partial/failed enumeration never drops
            # a real car (mirrors the cache-fallback safety above).
            if _account_vins is not None:
                self._prune_absent_vehicles(_account_vins, brand)

            # #923 — propagate the opt-in test-cohort flag to the vw.de
            # connector(s) (gates the experimental parkingposition probe) and
            # raise/clear the dismissible share-request Repair to match. Runs after
            # both arm paths; idempotent, fail-soft.
            try:
                await self._apply_test_cohort()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("test-cohort apply skipped (%s)", type(exc).__name__)

            # #2756 — push the per-entry command-confirmation timeout to the
            # primary client (VW/Audi BFF only; a no-op for brands without the
            # confirm loop). fail-soft, idempotent.
            try:
                self._apply_confirm_timeout()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("confirm-timeout apply skipped (%s)", type(exc).__name__)

            # v4.7.11 (#465/#632/#966) — arm the opt-in vw.de credential-relogin
            # flag on the website-authproxy connector(s). Runs after both arm
            # paths; idempotent, fail-soft.
            try:
                await self._apply_cred_relogin()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "vw.de cred-relogin apply skipped (%s)", type(exc).__name__
                )

            # #2837 (#1766/#2835) — thread the owner's EU-DP MBB S-PIN command
            # opt-in onto the command client(s). Fail-closed, idempotent, live.
            try:
                await self._apply_mbb_eudp_command_optin()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "MBB EU-DP command opt-in apply skipped (%s)",
                    type(exc).__name__,
                )

            # Skip vehicles the user has disabled in HA so a deactivated car
            # stops consuming the daily request budget. Reassigning here means
            # both the gather and the zip below use the filtered list.
            vins = self._active_vins(vins)
            # Škoda auto-enrollment to the official public API — mint a per-VIN
            # X-API-Key from the user's existing mysmob login so an already-logged-in
            # owner gets the durable official channel with zero effort, and new users
            # get it painlessly. Idempotent + fail-soft (never sinks the poll).
            try:
                await self._auto_enroll_skoda_official(vins)
            except Exception as exc:  # noqa: BLE001
                # class-only — the enroll path mints/handles the X-API-Key and hits
                # the VIN-path official API; a raw error can carry either.
                _LOGGER.debug(
                    "Škoda official auto-enroll skipped (%s)", type(exc).__name__
                )
            # Opt-in held push source: loaded before the first read, so a
            # still-fresh reading is merged on that read already. It starts
            # listening only at the end, once this setup has succeeded.
            await self._async_setup_drivepulse_hold()
            # #968 companion startup — a companion read is a full app-screen walk
            # (plus every enabled nav-read opt-in), so awaiting it here held
            # config-entry setup, and HA startup, open for minutes. Setup only
            # connects + enumerates; the restored snapshot (or a bare placeholder
            # on a first-ever setup) stands until the poll loop's immediate first
            # read in the background. Every other strategy still reads inline.
            if self.is_companion():
                self._seed_companion_placeholders(vins)
                prepared: list[tuple[str, dict[str, Any] | None, bool, bool]] = []
            else:
                prepared = await self._setup_initial_reads(vins)

            # v2.24.1 (#702) — the poll loop has guarded this since v2.15.0a10
            # (line ~1994) and this path never did, which made the fix only half
            # landed. A no-data portal response is NOT an exception: it returns a
            # bare VehicleData, so it arrived here with failed=False and wrote
            # blanks straight over the snapshot restored at line ~874. The first
            # poll afterwards then reconciled against those blanks (nothing left
            # to carry forward) and persisted them, so every restart of a car
            # whose setup poll came back empty destroyed its stored values for
            # good — and made ``import_historical_export`` a no-op for exactly
            # the users it exists for. Same two-stage treatment as the poll loop:
            # keep last-known-good VISIBLE on no-data, and reconcile a partial
            # payload instead of letting it blank recorded fields.
            from .cariad.vehicle_cache import reconcile  # noqa: PLC0415

            with self._vehicles_lock:
                for vin, prepared_data, failed, no_data in prepared:
                    if failed or prepared_data is None:
                        if hasattr(self, "vehicle_success"):
                            self.vehicle_success[vin] = False
                        continue
                    # "Old but visible": a VIN we have never seen still falls
                    # through, so a brand-new car appears on first setup.
                    if no_data and self.vehicles.get(vin):
                        self.vehicles[vin] = self._without_stale_held(
                            vin, self.vehicles[vin]
                        )
                        self.vehicles[vin]["_poll_failed"] = True
                        self._redecide_stale(self.vehicles[vin])
                        if hasattr(self, "vehicle_success"):
                            self.vehicle_success[vin] = False
                        _LOGGER.debug(
                            "VW Group Connect portal-safety %s: setup poll returned "
                            "no data; keeping the restored snapshot",
                            mask_vin(vin),
                        )
                        continue
                    prepared_data, _setup_disc = reconcile(
                        self.vehicles.get(vin), prepared_data
                    )
                    if _setup_disc:
                        _LOGGER.debug(
                            "VW Group Connect portal-safety %s (setup): %s",
                            mask_vin(vin), "; ".join(_setup_disc),
                        )
                    # #1954 (@InfObject, VW ID. Buzz) — the per-source
                    # connectivity sensors exist only for keys present in this
                    # map, and it was computed on the poll path only. So after
                    # every setup and every reload they sat at "unavailable
                    # (restored)" for up to a whole poll interval, which reads as
                    # "this source is broken" rather than "not measured yet".
                    # The compute is local-only — no await, no network — so there
                    # was never a reason to defer it. Fail-soft like the poll
                    # path: a compute hiccup must not sink setup.
                    try:
                        prepared_data["channel_status"] = (
                            self._compute_channel_status(vin, prepared_data)
                        )
                    except Exception as exc:  # noqa: BLE001
                        _LOGGER.debug(
                            "channel-status compute skipped at setup (%s)",
                            type(exc).__name__,
                        )
                    self.vehicles[vin] = self._apply_optimistic_hold(vin, prepared_data)
                    if hasattr(self, "vehicle_success"):
                        self.vehicle_success[vin] = True

            self._started = True
            found = len(self.vehicles)
            _LOGGER.info("VW Group Connect: setup complete — %d vehicle(s)", found)

            # #909 — the capabilities / static-info / MBB-command prefetches and
            # the Data Act kickoff are all best-effort ("never blocks setup"), but
            # awaiting them here still held config-entry setup open on a slow
            # backend. Run them in a background task and start the poll loop at its
            # end, so setup returns now and these fill in shortly after. Kept in
            # the same order as when they ran inline (prefetches, then poll loop),
            # so nothing writes the snapshot while the first poll tick is in
            # flight. None of these write self.vehicles (capabilities land in
            # self.vehicle_capabilities), so entity data is unaffected.
            async def _bg_finish() -> None:
                try:
                    # capabilities → self.vehicle_capabilities (entity platforms)
                    await asyncio.gather(
                        *[self.refresh_capabilities(vin) for vin in self.vehicles],
                        return_exceptions=True,
                    )
                    # Skoda static-info 24h cache (other brands return early)
                    await asyncio.gather(
                        *[self.refresh_static_info(vin) for vin in self.vehicles],
                        return_exceptions=True,
                    )
                    # durable-MBB command operationList warm (no-op off MBB), so
                    # granted command entities appear at first spawn
                    await self._refresh_mbb_command_capabilities()
                    # EU Data Act Custom Data Request first-time kickoff (portal
                    # strategies only, default ON; session-expiry surfaces a repair)
                    try:
                        await self._ensure_data_act_custom_request_kickoff()
                    except Exception as exc:  # noqa: BLE001
                        _LOGGER.debug(
                            "Data Act kickoff helper raised - non-fatal, continuing"
                            " (%s)", type(exc).__name__,
                        )
                except Exception as exc:  # noqa: BLE001 - a background task must not die silently
                    # class-only, not .exception() — this wraps the auth-arm + read
                    # kickoffs; a raw aiohttp error's str() carries the VIN-path URL.
                    _LOGGER.error(
                        "VW Group Connect: background setup finish failed (%s)",
                        type(exc).__name__,
                    )
                # Start background polling — after the prefetches, as it was inline.
                # #968 companion startup — a companion's first read was skipped
                # in setup, so its first tick runs at once (others sleep first).
                self.hass.async_create_background_task(
                    self._poll_loop(first_immediate=self.is_companion()),
                    f"{DOMAIN}_poll",
                )
                # #968 — a companion entry also asks the car itself for fresh
                # data, on its own clock (the poll above only re-reads the app).
                if self.is_companion():
                    self._companion_background_task(
                        self._companion_app_sync_loop(), f"{DOMAIN}_app_sync"
                    )

            # #1866 — clear a stale SEAT/CUPRA OLA repair here, not only in the
            # poll loop. An entry serving through the portal carried one at a
            # count of 535 since August because the only clear path sat behind a
            # completed poll iteration it never reached. Portal branch only; the
            # helper's docstring says why the rest waits for a poll.
            self._reconcile_ola_repair(at_setup=True)

            self.hass.async_create_background_task(
                _bg_finish(), f"{DOMAIN}_setup_finish"
            )
            if found > 0:
                # Only a setup that succeeded is ever shut down again, so only
                # that one may register bus listeners.
                self._start_drivepulse_hold()
            return found > 0

        except RateLimitError as err:
            raise ValueError("too_many_requests") from err
        except PortalSessionExpiredError as err:
            # b12 (#1340 @cyrano330) — login succeeded but the portal returned 401
            # on enumeration even after a re-login: the password is fine, so raise
            # the brand-aware session-expired repair (re-login via OptionsFlow),
            # the same one the runtime poll paths use, instead of the credential
            # catch-all. Raise ConfigEntryNotReady DIRECTLY (soft, retrying — the
            # portal session may recover) rather than ValueError: routing via
            # ValueError would ALSO fire __init__.raise_issue_auth_required, which
            # has no mapping for this reason and would register a SECOND, generic
            # "auth_failed" repair with a mirrored id — the user then sees the
            # repair twice (b12b, spotted by @cyrano330).
            from homeassistant.exceptions import (  # noqa: PLC0415
                ConfigEntryNotReady,
            )

            self._raise_data_act_session_expired_repair()
            raise ConfigEntryNotReady(
                "The EU Data Act portal signed you in but then refused the "
                "vehicle list (session not authorised) — see the repair notice."
            ) from err
        except AuthenticationError as err:
            # Every other refusal of the sign-in; the subclass decides the
            # reason, see _auth_refusal_reason (#1848 shares it).
            raise ValueError(self._auth_refusal_reason(err)) from err
        except Exception as err:  # noqa: BLE001
            # v2.7.2 — never log the raw exception message at ERROR
            # level. aiohttp.InvalidURL and similar carry the full
            # request URL in __str__, which on the OAuth callback path
            # is `weconnect://authenticated#access_token=<JWT>&id_token=
            # <JWT>&code=<JWT>...`. Those JWTs base64-decode to the
            # user's email and a working access token. Log type only at
            # ERROR; route the message to DEBUG for triage.
            # #1858 — the class name alone is useless for an ImportError:
            # "setup failed: ImportError" is where @thomascombe's triage
            # started and immediately stopped. He had to patch a local log in
            # to find that repairs.py was importing a name his core did not
            # have. An ImportError carries that in attributes rather than only
            # in its message:
            #   err.name       the module that failed  ("homeassistant.
            #                  components.repairs")
            #   err.name_from  the symbol that was missing from it
            #                  ("RepairsFlowResult"); 3.12+, hence getattr
            # Both are plain dotted names. Neither can carry a URL, an OAuth
            # code or a token, which is the whole reason str(err) is withheld
            # here — so these two are safe where the message is not.
            #
            # err.path is deliberately NOT logged. It is the filesystem path of
            # the module, and on anything other than HAOS it carries the
            # account name of whoever runs Home Assistant (measured: "...\
            # Users\<account>\...\site-packages\..."). That is personal
            # data for one line of triage convenience, and str(err) contains
            # it too, which is the second reason the message stays out.
            _detail = ""
            if isinstance(err, ImportError):
                _parts = [p for p in (err.name, getattr(err, "name_from", None)) if p]
                if _parts:
                    _detail = " [failed import: " + " -> ".join(_parts) + "]"
            # #1964: the class name alone is just as useless for an
            # UpstreamUnavailableError. Since 5.2.2 that class is raised for a
            # 404 or 410 on the EU Data Act portal's vehicle list as well as
            # for 5xx answers, and "setup failed: UpstreamUnavailableError"
            # does not say which. The reporter's log showed exactly that line,
            # and nobody could tell from it whether the portal was down or had
            # refused the list. A status code is not a secret; it is appended
            # on its own, as the sign-in strategy line in cariad/api/base.py
            # does (#1915), and NOT by un-redacting the message. Only an int
            # is taken: a foreign exception may call anything "status".
            _status = getattr(err, "status", None)
            if isinstance(_status, int):
                _detail += f" (HTTP {_status})"
            _LOGGER.error(
                "VW Group Connect setup failed: %s%s "
                "(message redacted, see DEBUG for details)",
                type(err).__name__,
                _detail,
            )
            # NB: NOT the raw err — the comment above is the reason (its str()
            # carries code=<JWT> → the user's email + a live token). The class
            # name is already logged at ERROR; nothing more is safe here. (#1355)
            _LOGGER.debug(
                "VW Group Connect setup failed details withheld (%s%s) — the"
                " exception message can carry an OAuth code/token",
                type(err).__name__,
                _detail,
            )
            self.setup_failure = err
            return False

    def _may_continue_on_vwde(self, err: Exception, persisted: Any) -> bool:
        """#1848 — may setup go on after the main sign-in refused ``err``?

        Only for an entry whose main channel is the EU Data Act portal with
        its stored session (``persisted.strategy == "data_act_portal"``),
        that has volkswagen.de configured as a supplementary channel and a
        stored vehicle snapshot, and only for a refusal that needs the user
        anyway (today it ends in a reauth prompt).

        - The stored portal session is required because it keeps the client
          read-only; without stored tokens it would offer command entities
          that fail and are orphaned once a reauth reloads the entry.
        - The snapshot is required because the setup read of a car goes
          through the main channel; without one no car could be set up, and
          the check is made before volkswagen.de is armed for nothing.
        - Not for an expired portal session, which is retried with its own
          repair, and not for an expired device login, whose notice routes to
          a QR sign-in the entry may not have.
        - Errors that are not refusals (a 5xx, a timeout, a rate limit) never
          get here: Home Assistant retries the setup for them and the main
          channel comes back by itself, while a setup that went on would
          leave it off until the next restart.
        """
        from .cariad.exceptions import (  # noqa: PLC0415
            DeviceLoginExpiredError,
            PortalSessionExpiredError,
        )
        from .const import CONF_SUPPLEMENTARY_AUTHPROXY  # noqa: PLC0415

        if isinstance(err, (PortalSessionExpiredError, DeviceLoginExpiredError)):
            return False
        if getattr(persisted, "strategy", None) != "data_act_portal":
            return False
        if not any(not str(v).startswith("_") for v in self.vehicles):
            return False
        return bool(self.entry.data.get(CONF_SUPPLEMENTARY_AUTHPROXY))

    async def _vins_kept_after_primary_refusal(self) -> list[str]:
        """#1848 — the cars to set up on after a refused main sign-in.

        The stored snapshot's cars, and only if the armed volkswagen.de
        channel lists at least one of them: that shows the channel works for
        this account. Empty otherwise, and the caller raises the refusal as
        before. Cars come from the snapshot because the setup read of a car
        goes through the main channel; a car without a snapshot would not be
        set up anyway. The poll loop then reads them from volkswagen.de via
        _revive_after_hard_failure. A car volkswagen.de does not list stays
        on its stored values and turns unavailable like any car whose reads
        fail.
        """
        web = getattr(self._cariad_client, "_supplementary_authproxy", None)
        lister = getattr(web, "list_vehicle_vins", None)
        known = [v for v in self.vehicles if not str(v).startswith("_")]
        if lister is None or not known:
            return []
        try:
            listed = {str(v).upper() for v in (await lister() or [])}
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "#1848 volkswagen.de vehicle list failed: %s", type(err).__name__
            )
            return []
        if not any(str(v).upper() in listed for v in known):
            return []
        return known

    @staticmethod
    def _auth_refusal_reason(err: Exception) -> str:
        """The setup reason for a refused sign-in (an AuthenticationError).

        One mapping for the setup error path and for #1848, which keeps an
        entry up on volkswagen.de and still has to report the same reason.
        PortalSessionExpiredError is handled before this and never reaches it.
        The checks run in this order because several classes are subclasses
        of others:

        - Email-OTP before its TwoFactorRequiredError parent (v2.2.0, #183).
        - #527: a non-credential EU Data Act portal stop (onboarding, region,
          soft block, or a portal error with a real errorCode) must not tell
          a user with a valid password to fix it.
        - #1813: an expired device login has no password to retry with; its
          own reason routes to the QR sign-in config_flow offers.
        - #1712: the sign-in worked and only the token exchange was refused,
          so "invalid credentials" would ask for a password that is right.
        """
        from .cariad.exceptions import (  # noqa: PLC0415
            DeviceLoginExpiredError,
            EmailTwoFactorRequiredError,
            EuropeAttestationError,
            MarketingConsentError,
            PortalInteractionRequiredError,
            TermsAndConditionsError,
            TwoFactorRequiredError,
        )

        for cls, reason in (
            (TermsAndConditionsError, "terms_and_conditions"),
            (MarketingConsentError, "marketing_consent"),
            (EmailTwoFactorRequiredError, "email_two_factor_required"),
            (TwoFactorRequiredError, "two_factor_required"),
            (PortalInteractionRequiredError, "portal_interaction_required"),
            (DeviceLoginExpiredError, "device_login_expired"),
            (EuropeAttestationError, "eu_signin_attestation"),
        ):
            if isinstance(err, cls):
                return reason
        return "invalid_credentials"

    def _entry_auth_dead(self, vins: list[str], results: list[Any]) -> bool:
        """True when EVERY car's read failed authentication on two consecutive
        polls AND this entry has no way to recover on its own.

        One poll is not enough: a token-endpoint hiccup surfaces as APIError
        (not auth) since 4.7.8, but a single all-auth-fail poll can still be a
        blip; two in a row means re-authentication is the only way out.

        Two entry shapes qualify, and the gate stays narrow on purpose because
        stopping the poll loop leaves every entity unavailable until the user
        acts. Brands whose auth path can still come back on its own are not
        included.

        - Porsche (v4.7.8, #1337): the refresh token is dead and the client's
          own fallback, a full interactive login, is failing on captcha or
          changed credentials.
        - A passwordless device-login entry (#1813, ratclma): the entry stores
          no password at all, so NO login strategy can succeed, which makes the
          failure provably permanent rather than merely likely. Before this,
          the per-VIN failures were only counted, so an Audi re-ran three
          doomed logins once an hour for seven hours with no reauth prompt,
          which is the same symptom #1337 fixed for Porsche and explicitly
          left open elsewhere. ``config_flow`` already routes exactly this
          entry shape to the QR sign-in, so the prompt lands somewhere useful.
        """
        from .cariad.exceptions import AuthenticationError  # noqa: PLC0415

        if not vins:
            return False
        # The same predicate config_flow uses to route a reauth to the QR step:
        # tokens that came from a device login, and no password to retry with.
        _passwordless = bool(
            self.entry.data.get("dag_initial_tokens")
            and not self.entry.data.get(CONF_PASSWORD)
        )
        if self.entry.data.get(CONF_BRAND) != "porsche" and not _passwordless:
            return False
        if results and all(isinstance(r, AuthenticationError) for r in results):
            n = getattr(self, "_auth_fail_polls", 0) + 1
            self._auth_fail_polls = n
            return n >= 2
        self._auth_fail_polls = 0
        return False

    def _trigger_reauth(self, reason: str) -> None:
        """Stop the poll loop and ask HA to start the reauth flow.

        Used when refresh + re-login both fail at runtime so the user gets a
        proper UI prompt instead of a silently failing integration that floods
        the log with retries.
        """
        self._started = False
        for vin in list(self.vehicles.keys()):
            self.vehicle_success[vin] = False
        try:
            self.entry.async_start_reauth(self.hass)
        except Exception:  # noqa: BLE001
            # entry may not support reauth in tests; the loop stop is enough.
            pass
        _LOGGER.error("VW Group Connect: stopping poll loop, reauth required (%s)", reason)

    # v2.9.0 - provenance canary, see ``_canaries.py``. Class-level
    # attribute so any port of the silent-recovery watchdog logic
    # carries the marker into the destination repo.
    _PROVENANCE_WATCHDOG = "watchdog_silentauth_provenance_n2vpw9c3_2026"

    async def _ensure_data_act_custom_request_kickoff(
        self, *, force: bool = False
    ) -> None:
        """v2.10.5 - check + first-time kickoff for the EU Data Act
        portal's 15-min Custom Data Request per VIN.

        No-op unless ALL three conditions hold:

        1. ``CONF_EU_DATA_ACT_AUTO_KICKOFF`` is True in entry.options
           (v2.17.1: default True — the integration can't receive data in
           portal mode without a request, so we provision one unless the
           user explicitly turned auto-kickoff off) OR ``force`` is set
           (the user pressed the manual "create data request" button, an
           explicit intent that bypasses the toggle).
        2. A cookie-authenticated portal is active, either as the primary
           ``"data_act_portal"`` strategy or as a supplementary channel.
           Bearer-only ``"device_grant_portal"`` entries must provision
           requests in the portal UI; this scraper requires cookie login.
        3. The DataActScraper is available (always true since
           v2.10.0; defensive check kept for future refactors).

        For each VIN: try ``get_active_custom_request_identifier``,
        and if it returns None, call ``kickoff_custom_data_request``.
        Resulting Identifiers are persisted to
        ``entry.options[CONF_DATA_ACT_IDENTIFIERS]`` keyed by VIN so
        subsequent polls can match without another metadata round-trip.

        Session expiry (HTTP 401) opens a Repairs issue
        ``data_act_session_expired`` and the kickoff is skipped this
        cycle.
        """
        from .const import (  # noqa: PLC0415
            CONF_DATA_ACT_IDENTIFIERS,
            CONF_EU_DATA_ACT_AUTO_KICKOFF,
            CONF_SUPPLEMENTARY_EU_PORTAL,
        )

        # #1848 — setup went on via volkswagen.de because the portal refused
        # the main sign-in. The portal session then has no cookies, so a
        # kickoff draws a 401: a second, misleading "session expired" repair
        # next to the refusal notice, and a 24 h backoff stamped on creating a
        # request after the new sign-in. The manual button still runs it.
        if not force and getattr(self, "primary_refusal_reason", None):
            return

        # #1879 — tell the owner of a native entry that the portal took over
        # (once), before any gate below can return.
        _note_portal_fallback(self)

        # v2.17.1 — default ON. The integration is useless in portal mode
        # without an active Custom Data Request, and the other community
        # EU-Data-Act readers simply refuse to install without one — so a user
        # who installs us but hasn't set one up manually just gets empty
        # entities. We ship the only provisioner that CAN create it, so we do,
        # unless the user explicitly turned it off. A one-time notification
        # tells them a request was created (see _notify_data_act_kickoff).
        if not force and not self.entry.options.get(
            CONF_EU_DATA_ACT_AUTO_KICKOFF,
            self.entry.data.get(CONF_EU_DATA_ACT_AUTO_KICKOFF, True),
        ):
            return

        tokens = getattr(self._cariad_client, "_tokens", None)
        active_strategy = getattr(tokens, "strategy", "") if tokens else ""
        # Device-grant portal entries have a bearer, not a cookie login. The
        # scraper cannot provision requests with that auth mode; neither the
        # isolated nor the shared session has portal cookies. Leave existing
        # bearer-backed reads alone and provision requests in the portal UI.
        if active_strategy == "device_grant_portal":
            if force:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="portal_request_requires_cookie_login",
                )
            _LOGGER.debug(
                "Data Act kickoff: skipped bearer-only portal entry; create "
                "the data request in the portal UI (scraper needs cookie login)",
            )
            return
        # b12 — AND a portal SUPPLEMENTARY armed on a non-portal primary (e.g.
        # MBB for commands) needs it too: without an active Custom Data Request
        # the portal returns no identifier → no_request → zero reads merged. The
        # supplementary portal already logged in on the entry's isolated
        # portal session (armed before this runs), which the scraper uses too.
        supp_portal = self.entry.data.get(CONF_SUPPLEMENTARY_EU_PORTAL)
        if (
            active_strategy != "data_act_portal"
            and not supp_portal
        ):
            _LOGGER.debug(
                "Data Act kickoff: skipped (strategy %r, no supplementary "
                "portal)", active_strategy,
            )
            return

        # #1879 (b) — an entry NOT created as a portal entry that the strategy
        # chain dropped onto the portal may READ there, but must not file a
        # standing Custom Data Request until the owner confirms it in the repair
        # (state "confirmed" in entry.data). The auto-kickoff option cannot stand
        # in for that consent: the options dialog renders it default-ON, so a
        # plain save would set it. The manual button (force) is explicit intent.
        if not force and _portal_fallback_unconfirmed(self, active_strategy):
            _LOGGER.debug(
                "Data Act kickoff: skipped - this entry was not created as a "
                "portal entry and the owner has not confirmed a standing "
                "request (see the repair notice)",
            )
            return

        from .cariad.auth._data_act_scraper import (  # noqa: PLC0415
            DataActScraper,
            DataActSessionExpiredError,
        )
        from homeassistant.helpers.aiohttp_client import (  # noqa: PLC0415
            async_get_clientsession,
        )

        session = _portal_scraper_session(
            getattr(self, "_cariad_client", None), async_get_clientsession(self.hass)
        )
        brand = self.entry.data[CONF_BRAND]
        scraper = DataActScraper(session, brand_name=brand)

        # v2.18.0 — options THEN data. The write below lands in entry.options,
        # but the update-listener immediately folds options into entry.data and
        # blanks entry.options (__init__.py), so an options-only read never
        # found the cached map and every setup re-probed the portal for
        # identifiers it had already resolved.
        existing_map = dict(
            self.entry.options.get(CONF_DATA_ACT_IDENTIFIERS)
            or self.entry.data.get(CONF_DATA_ACT_IDENTIFIERS)
            or {}
        )
        new_map = dict(existing_map)
        changed = False
        # b9 (#1273) — sibling {vin: iso} map of the last kickoff attempt, so we can
        # back off re-POSTing (see the guard below). Same options-then-data read as
        # the identifier map (the update-listener folds options into data).
        from .const import (  # noqa: PLC0415
            CONF_DATA_ACT_KICKOFF_TS,
            KICKOFF_REVERIFY_S,
        )
        kickoff_ts = dict(
            self.entry.options.get(CONF_DATA_ACT_KICKOFF_TS)
            or self.entry.data.get(CONF_DATA_ACT_KICKOFF_TS)
            or {}
        )
        new_ts = dict(kickoff_ts)

        # #1434 (follow-up to skornehl's PR #1435) — this per-VIN portal kickoff
        # is reachable from the periodic poll (_maybe_runtime_data_act_kickoff)
        # and from _async_update_data, so a user-disabled vehicle would still get
        # its Data Act request probed/kicked ~once/6h in portal mode. Filter it
        # like every other periodic path so a disabled car stays fully quiet.
        for vin in self._active_vins(list(self.vehicles)):
            # An unload is not a failed provisioning attempt. Persisting its
            # timestamp would delay the next setup by the full retry window.
            if getattr(session, "closed", False) is True:
                return
            try:
                active = await scraper.get_active_custom_request_identifier(vin)
                if getattr(session, "closed", False) is True:
                    return
                if active:
                    if new_map.get(vin) != active:
                        new_map[vin] = active
                        changed = True
                        _LOGGER.info(
                            "Data Act kickoff: VIN %s already has active "
                            "15min Custom Request (Identifier=%s...), "
                            "adopting it.",
                            mask_vin(vin), active[:8],
                        )
                    continue
                # b9 (#1273) — the anonymous-AEM probe above false-negatives, and the
                # portal 500s on a 2nd active request per VIN (one-active-request rule),
                # so a blind re-POST storms on every restart/reload. When we already
                # hold a cached Identifier that was re-verified within
                # KICKOFF_REVERIFY_S, trust it and skip the POST; past that window
                # re-verify once (the portal silently drops a request ~24-36h, so we
                # can't trust the cache forever).
                cached = existing_map.get(vin)
                ts_raw = kickoff_ts.get(vin)
                kicked_at = None
                if isinstance(ts_raw, str):
                    try:
                        kicked_at = datetime.fromisoformat(ts_raw)
                    except ValueError:
                        kicked_at = None
                if kicked_at is not None and kicked_at.tzinfo is None:
                    kicked_at = kicked_at.replace(tzinfo=timezone.utc)
                age_s = (
                    (datetime.now(tz=timezone.utc) - kicked_at).total_seconds()
                    if kicked_at is not None
                    else None
                )
                if cached and age_s is not None and age_s < KICKOFF_REVERIFY_S:
                    new_map[vin] = cached
                    continue
                # v4.7.13 (#1412, chrisbamtam) — the same backoff must hold when
                # there is NO Identifier yet. The attempt stamp was written before
                # every POST but only ever read on the cached branch, so a car the
                # portal refuses for an account-state reason (e.g. 400-0011,
                # "primary user relation is missing tag EUDA_SCOPED") was re-POSTed
                # on every setup/reload and every 6 h runtime retry — two requests
                # per pass, since both durations are tried (up to four since
                # #2178 adds a cluster set before the default one). A refusal like that
                # cannot be fixed by asking again, so wait out the same window; the
                # manual button (force=True) still bypasses it, which is the lever
                # for a user who has just fixed something on VW's side.
                if not cached and not force and age_s is not None:
                    if age_s < KICKOFF_REVERIFY_S:
                        _LOGGER.debug(
                            "Data Act kickoff: VIN %s was attempted %.0f h ago and "
                            "holds no Identifier — backing off (use the manual "
                            "button to retry now)",
                            mask_vin(vin), age_s / 3600.0,
                        )
                        continue
                # No fresh cached request — kick one off. Stamp the attempt FIRST
                # (and mark changed) so the backoff holds even if this POST fails,
                # persisted below — an unpersisted stamp wouldn't survive a restart.
                new_ts[vin] = datetime.now(tz=timezone.utc).isoformat()
                changed = True
                new_id = await scraper.kickoff_custom_data_request(vin)
                if getattr(session, "closed", False) is True:
                    return
                # #1439 — record why a kickoff made no request (portal HTTP
                # status) so the reason survives the backoff window and shows in
                # diagnostics without the user enabling debug logging.
                _kst = getattr(scraper, "last_kickoff_status", None)
                if _kst is not None:
                    self._data_act_kickoff_error[vin] = f"HTTP {_kst}"
                else:
                    self._data_act_kickoff_error.pop(vin, None)
                if new_id:
                    new_map[vin] = new_id
                    changed = True
                    _LOGGER.info(
                        "Data Act: created a continuous 15-min Custom Data "
                        "Request for VIN %s (Identifier=%s...) so data can flow.",
                        mask_vin(vin), new_id[:8],
                    )
                    self._notify_data_act_kickoff(vin)
            except DataActSessionExpiredError:
                # #1867 (@alagerqv) — BREAK, not return. The persist at the end
                # of this method is the ONLY thing that writes the attempt
                # stamp, and returning jumped straight past it: the comment
                # above the stamp promises it is "persisted below", and on this
                # path it never was. So the 24 h backoff window never started,
                # and the POST plus this repair re-fired on every setup and
                # every reload — his stamp sat frozen at 2026-10-10T06:53:06Z.
                #
                # Stamp this VIN too, if nothing has yet. Only the POST site
                # above reaches the stamp; a 401 from the probe
                # (get_active_custom_request_identifier) raises before it, and
                # that is a failed attempt exactly as much as a failed POST is.
                # Without this, the probe-side 401 would still leave no record
                # and keep re-firing.
                new_ts.setdefault(vin, datetime.now(tz=timezone.utc).isoformat())
                changed = True
                self._raise_data_act_session_expired_repair()
                break  # the session is dead for every VIN; stop, then persist
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "Data Act kickoff: VIN %s probe failed (%s) - skipping",
                    mask_vin(vin), type(exc).__name__,
                )

        if changed:
            _self_update_entry(
                self,
                options={
                    **self.entry.options,
                    CONF_DATA_ACT_IDENTIFIERS: new_map,
                    CONF_DATA_ACT_KICKOFF_TS: new_ts,
                },
            )

    def _notify_data_act_kickoff(self, vin: str) -> None:
        """One-time transparency notice that we created a portal data request."""
        try:
            from homeassistant.components import (  # noqa: PLC0415
                persistent_notification,
            )
            persistent_notification.async_create(
                self.hass,
                (
                    "VW Group Connect enabled a **continuous 15-minute data request** "
                    "on your VW Group EU Data Act portal account so the "
                    "integration can receive data. The first delivery can take "
                    "15–60 minutes. You can turn automatic provisioning off under "
                    "the integration's **Configure → EU Data Act auto-kickoff**."
                ),
                title="VW Group Connect: data request created",
                notification_id=f"vag_connect_dataact_kickoff_{vin[-6:]}",
            )
        except Exception:  # noqa: BLE001
            pass

    async def async_request_historical_export(self, vin: str) -> bool:
        """Phase C — ask the portal for a ONE-TIME historical export of *vin*.

        Distinct from the 15-min feed: this is a config snapshot (timers, charge
        profiles, climate settings) in the legacy Car-Net dialect. The portal
        builds the ZIP asynchronously (observed ~30 min, up to 24h). Once ready,
        ``async_import_historical_export`` fetches + merges it. Returns True when
        the request was accepted.
        """
        from homeassistant.helpers.aiohttp_client import (  # noqa: PLC0415
            async_get_clientsession,
        )

        from .cariad.auth._data_act_scraper import (  # noqa: PLC0415
            DataActScraper,
            DataActSessionExpiredError,
        )

        from .const import ONETIME_EXPORT_DISABLED  # noqa: PLC0415

        if ONETIME_EXPORT_DISABLED:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="historical_disabled",
            )
        client = getattr(self, "_cariad_client", None)
        tokens = getattr(client, "_tokens", None)
        if getattr(tokens, "strategy", "") == "device_grant_portal":
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="portal_request_requires_cookie_login",
            )
        session = _portal_scraper_session(client, async_get_clientsession(self.hass))
        scraper = DataActScraper(session, brand_name=self.entry.data[CONF_BRAND])
        try:
            # Wedge-guard (#923, @naked-head — field-corrected). The portal
            # enforces one PENDING request at a time, NOT one request total: a
            # one-time export submits fine alongside an active 15-min continuous
            # feed, and the feed keeps publishing (@naked-head confirmed this twice
            # from HA feed timestamps). The earlier guard checked the CONTINUOUS
            # request's identifier — which is active for essentially everyone via
            # auto-kickoff — so it refused every attempt and made the button
            # unreachable. Guard on OUR OWN pending one-time export instead, so we
            # never double-submit while one is in flight; a genuine duplicate is
            # rejected by the portal itself and surfaced from there.
            if self.historical_export_state(vin) == "pending":
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="historical_wedge_blocked",
                )
            ok = await scraper.kickoff_historical_export(vin)
        except DataActSessionExpiredError:
            self._raise_data_act_session_expired_repair()
            # The card alone is not enough here: this is a button press, and a
            # method that returns quietly draws a success tick. Same reason the
            # import beside it was changed for @placidcasual98 — the two halves
            # of the same feature should not disagree about whether a failure
            # is worth telling the user about.
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="portal_session_expired",
            ) from None
        # NOTE: a plain False is returned for a refusal rather than raised.
        # This method is also reached while Home Assistant is tearing the entry
        # down, where the session closes under the request and there is nobody
        # to tell — ``test_export_unload_returns_false_without_reauth_or_pending``
        # pins that, and an unload cannot be told apart from a refusal here
        # without the scraper reporting which it was. The BUTTON turns a False
        # into a visible error instead, because a button press always has
        # someone in front of it. (The session-expired branch above does raise:
        # it is unreachable during an unload, which the same test asserts.)
        if ok:
            # The portal gives this request no terminal state (it can silently
            # vanish ~24-36h later), so start our own client-side deadline clock.
            self._record_historical_pending(vin)
        return ok

    async def async_import_historical_export(self, vin: str) -> bool:
        """Phase C — fetch a READY one-time export for *vin* and merge its config
        fields into the live snapshot.

        Gap-fill only: a field is taken from the historical export ONLY where the
        live snapshot has none, so live telemetry (SoC, charging state, the
        drivetrain flags) is never overwritten by the older config dump — this is
        also why the legacy dialect's missing-combustion evidence can't flip a
        live PHEV to electric. Returns True if anything merged, False if the ZIP
        isn't ready yet (the portal generates it asynchronously).
        """
        # #923 — a supplementary portal (merged onto a command primary) exposes
        # the same ``get_vehicle_data``; without this a merged setup could
        # request the export but never import it (``_eu_portal`` is None there).
        portal = (
            getattr(self._cariad_client, "_eu_portal", None)
            or getattr(self._cariad_client, "_supplementary_eu_portal", None)
        )
        if portal is None or not hasattr(portal, "get_vehicle_data"):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="historical_portal_not_ready",
            )
        # #2272 (@peetervalk) — the export is fetched through the same portal
        # object as the continuous feed, and a "not ready yet" answer went into
        # the feed's no-data state: the "no vehicle data yet" repair came up
        # with every 30-minute export retry and the next feed poll cleared it,
        # and the no-data poll sensors counted the retries. Keep the export's
        # outcome out of that state; its own reason is read before restoring.
        saved = {a: getattr(portal, a) for a in _PORTAL_FEED_STATE if hasattr(portal, a)}
        try:
            historical = await portal.get_vehicle_data(vin, request_type="all")
            export_reason = getattr(portal, "last_no_data_reason", "") or "unknown"
        finally:
            for attr, value in saved.items():
                setattr(portal, attr, value)
        if getattr(historical, "no_data", True):
            # v2.24.2 — say which of the failure modes this was. This service
            # returned a bare False for several completely different outcomes
            # and logged nothing at all, so a user running it saw exactly the
            # same "nothing happened" whether no data request exists yet, the
            # portal was briefly down, or the export came back empty. The
            # connector already recorded the discriminator, we just never
            # showed it. Relevant right now because the people most likely to
            # run this are the ones recovering from the restart data loss.
            reason = export_reason
            _LOGGER.warning(
                "EU Data Act: the one-time historical export for %s returned no "
                "data (%s), so nothing was imported. If this says no_request, "
                "the one-time export has not been requested in the portal yet; "
                "if it says empty or no_content, the portal accepted the request "
                "but has not produced the file yet, which can take a while.",
                mask_vin(vin), reason,
            )
            # @placidcasual98 (#1403) — the log line above was added so this
            # service would stop being silent, and it still left the one place
            # the user is actually looking saying the opposite: returning False
            # ends the service call normally, so Home Assistant draws a green
            # tick. His old export had expired off the portal, he got that tick
            # with nothing imported, and only found out why by opening the
            # portal himself. "A message saying no file was found would have
            # saved me some time."
            #
            # Raising is what the branch twenty lines up already does for the
            # portal-not-ready case, and this is the same kind of outcome: a
            # user-triggered action that could not do the thing it was asked to
            # do. The log keeps the detail; the UI now at least says it failed.
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="historical_export_empty",
                translation_placeholders={"reason": reason},
            )
        hist = historical.to_dict()
        merged_any = False
        with self._vehicles_lock:
            current = self.vehicles.get(vin)
            if not isinstance(current, dict):
                # A portal-only car we had nothing for yet — take the snapshot.
                self.vehicles[vin] = hist
                merged_any = True
            else:
                if _gap_fill_from_export(current, hist):
                    merged_any = True
                # #1776 — the gap-fill above can never set a drivetrain flag,
                # and that single omission cost this whole service its point.
                # ``has_battery`` is a bool defaulting to False rather than
                # None, so ``current.get(key) is None`` skips it forever: the
                # export offers a state of charge AND the flag in the same
                # object, the value lands and the flag is refused. Every
                # electric entity is gated on that flag before anything else
                # (98 descriptions across sensor, binary_sensor and number),
                # and that gate is evaluated BEFORE the hide-empty one — which
                # is why a reporter saw no battery entity at all rather than one
                # reading unknown, and why switching "hide entities without
                # data" off changed nothing for him.
                #
                # Re-derived through the SAME rule the channel merge uses, not a
                # second implementation of it: additive, positive evidence only,
                # with the flags already believed passed in as asserted so the
                # recompute can only promote. A PHEV therefore cannot be
                # flattened into an EV by a dialect that carries no combustion
                # evidence — the exact hazard the gap-fill rule was protecting
                # against, now handled by the function instead of by refusing
                # to write at all.
                from .cariad._channel_merge import (  # noqa: PLC0415
                    drivetrain_from_evidence,
                    held_blind_getter,
                )
                # A value a held push source owns in the live snapshot is not
                # drivetrain evidence here either (see ``held_blind_getter``).
                for _flag, _flag_val in drivetrain_from_evidence(
                    held_blind_getter(current.get, current.get("field_sources")),
                    asserted_battery=bool(current.get("has_battery"))
                    or bool(hist.get("has_battery")),
                    asserted_combustion=bool(current.get("has_combustion"))
                    or bool(hist.get("has_combustion")),
                ).items():
                    if current.get(_flag) == _flag_val:
                        continue
                    current[_flag] = _flag_val
                    # Only a PROMOTION counts as having imported something.
                    # Writing a False flag into a snapshot that merely lacked
                    # the key changes nothing a user can see, and counting it
                    # would make this service report a successful import — and
                    # mark the export done — when it had nothing to give.
                    if _flag_val:
                        merged_any = True
        if merged_any:
            self.async_set_updated_data(dict(self.vehicles))
            # #1776 — and persist it. The snapshot was written in exactly one
            # place, inside the poll loop, so an import followed by a reload
            # discarded everything it had merged: a reload starts from an empty
            # dict and repopulates from disk alone, and ``async_shutdown`` never
            # flushes the store either. The advice we had been giving — "run the
            # import, then reload so the entities appear" — therefore threw the
            # import away unless a poll happened to run in between, which is
            # precisely the case this service exists for.
            self._save_vehicle_cache()
            _LOGGER.info(
                "EU Data Act: merged one-time historical export config fields "
                "for VIN %s", mask_vin(vin),
            )
        else:
            # v2.24.2 — the fourth silent outcome, and the most confusing one:
            # the export was fetched and parsed just fine, but every field it
            # carries already holds a live value, so the merge (which never
            # clobbers live data) had nothing to write. That is a success, not
            # a failure, and it looked identical to all the error cases.
            _LOGGER.info(
                "EU Data Act: the historical export for %s was read successfully "
                "but nothing needed importing — every field it contains already "
                "has a current value.", mask_vin(vin),
            )
        return merged_any

    # ── Stage-1 one-time export lifecycle (deadline + status) ────────────────
    def _historical_state(self) -> dict[str, Any]:
        """Per-VIN one-time-export lifecycle state, loaded once from entry.data."""
        st = getattr(self, "_historical_export_state", None)
        if st is None:
            from .const import CONF_HISTORICAL_EXPORT_STATE  # noqa: PLC0415
            raw = self.entry.data.get(CONF_HISTORICAL_EXPORT_STATE)
            st = dict(raw) if isinstance(raw, dict) else {}
            self._historical_export_state = st
        return st

    def _persist_historical_state(self) -> None:
        from .const import CONF_HISTORICAL_EXPORT_STATE  # noqa: PLC0415
        try:
            _self_update_entry(
                self,
                data={
                    **self.entry.data,
                    CONF_HISTORICAL_EXPORT_STATE: dict(self._historical_state()),
                },
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "historical-export state persist skipped (%s)", type(exc).__name__
            )

    def _record_historical_pending(self, vin: str) -> None:
        self._historical_state()[vin] = {
            "state": "pending",
            "submitted_at": datetime.now(tz=timezone.utc).isoformat(),
        }
        self._persist_historical_state()

    def historical_export_state(self, vin: str) -> str:
        """The lifecycle state for *vin*: idle / pending / done / timed_out."""
        s = self._historical_state().get(vin)
        return s.get("state", "idle") if isinstance(s, dict) else "idle"

    async def async_cancel_historical_export(self, vin: str) -> bool:
        """#1273 — user off-switch for a pending one-time historical export.

        Clears the pending state for *vin* so the poll loop stops re-attempting the
        import (which otherwise retries ~every 30 min until the deadline) and clears
        the paired timeout repair. A live *continuous* data request is untouched
        (different state). Returns True if a pending export existed.
        """
        st = self._historical_state()
        existed = st.pop(vin, None) is not None
        if existed:
            self._persist_historical_state()
            from .repairs import clear_issue_historical_timeout  # noqa: PLC0415
            clear_issue_historical_timeout(self.hass, self.entry.entry_id, vin)
            _LOGGER.info(
                "Historical export for %s cancelled by user request.", mask_vin(vin)
            )
        return existed

    async def _advance_historical_exports(self) -> None:
        """Poll-loop step: import a READY one-time export or time out a stuck one.

        Runs on the poll cadence but does real work rarely — only for a VIN with a
        pending export, and its import attempt is throttled to ~30 min. A ready
        export imports (→ done); one still pending past the client deadline is
        declared timed-out (Repair raised, pending cleared) so a silently-dropped
        export can never wedge a future attempt. Fail-soft — never breaks a poll.
        """
        from .const import HISTORICAL_EXPORT_DEADLINE_S  # noqa: PLC0415

        st = self._historical_state()
        pending = [
            v for v, s in st.items()
            if isinstance(s, dict) and s.get("state") == "pending"
        ]
        if not pending:
            return
        now = datetime.now(tz=timezone.utc)
        changed = False
        for vin in pending:
            def _parse(key: str) -> datetime:
                try:
                    d = datetime.fromisoformat(str(st[vin].get(key)))
                    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    return now
            if (now - _parse("submitted_at")).total_seconds() >= HISTORICAL_EXPORT_DEADLINE_S:
                st[vin] = {"state": "timed_out",
                           "submitted_at": st[vin].get("submitted_at")}
                changed = True
                try:
                    from .repairs import raise_issue_historical_timeout  # noqa: PLC0415
                    raise_issue_historical_timeout(
                        self.hass, self.entry.entry_id, vin, masked_vin=mask_vin(vin),
                    )
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug(
                        "historical timeout repair skipped (%s)", type(exc).__name__
                    )
                continue
            if st[vin].get("checked_at") and (now - _parse("checked_at")).total_seconds() < 1800:
                continue  # throttle import attempts to ~30 min
            st[vin]["checked_at"] = now.isoformat()
            changed = True
            try:
                if await self.async_import_historical_export(vin):
                    st[vin] = {"state": "done",
                               "submitted_at": st[vin].get("submitted_at")}
            except Exception as exc:  # noqa: BLE001 — not-ready-yet is not fatal
                # class-only — the import fetches the VIN-path export ZIP; a raw
                # aiohttp error's str() carries that URL.
                _LOGGER.debug("historical import retry for %s deferred (%s)",
                              vin[-6:], type(exc).__name__)
        if changed:
            self._persist_historical_state()

    async def async_import_export_file(self, vin: str, file_path: str) -> bool:
        """Phase C (local) — import a EU Data Act export ZIP the user downloaded
        from the portal by hand, instead of fetching it through the portal
        session. Same gap-fill contract as ``async_import_historical_export``: a
        field is taken only where the live snapshot has none, so live telemetry
        is never overwritten.

        The file is read from a Home Assistant allowed path (the config dir, or a
        directory in ``allowlist_external_dirs``); a relative name resolves under
        the config dir. Each failure raises a specific reason so the user is not
        left with the same silent no-op the portal path used to give.
        """
        import os  # noqa: PLC0415

        path = file_path.strip()
        if not os.path.isabs(path):
            path = self.hass.config.path(path)
        if not self.hass.config.is_allowed_path(path):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="export_file_not_allowed",
                translation_placeholders={"path": path},
            )

        def _read() -> bytes | None:
            try:
                if not os.path.isfile(path):
                    return None
                with open(path, "rb") as fh:
                    return fh.read()
            except OSError:
                return None

        raw = await self.hass.async_add_executor_job(_read)
        if raw is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="export_file_not_found",
                translation_placeholders={"path": path},
            )

        from .cariad.auth._eu_data_act import parse_export_zip  # noqa: PLC0415

        try:
            parsed = await self.hass.async_add_executor_job(
                parse_export_zip, raw, vin, os.path.basename(path)
            )
        except Exception as err:  # noqa: BLE001 - a hand-supplied file may be anything
            _LOGGER.warning(
                "EU Data Act: could not parse local export %s: %s",
                os.path.basename(path), type(err).__name__,
            )
            parsed = None
        if parsed is None or getattr(parsed, "no_data", True):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="export_file_no_data",
            )

        hist = parsed.to_dict()
        merged_any = False
        with self._vehicles_lock:
            current = self.vehicles.get(vin)
            if not isinstance(current, dict):
                # A car we had nothing for yet — take the snapshot.
                self.vehicles[vin] = hist
                merged_any = True
            else:
                if _gap_fill_from_export(current, hist):
                    merged_any = True
        if merged_any:
            self.async_set_updated_data(dict(self.vehicles))
            # #1780 — persist, like the one-time-export service does, so a
            # file-based import (and its carry-forward marker) survives a reload
            # instead of being discarded when the snapshot reloads from disk.
            self._save_vehicle_cache()
            _LOGGER.info(
                "EU Data Act: merged local export file %s into VIN %s",
                os.path.basename(path), mask_vin(vin),
            )
        else:
            _LOGGER.info(
                "EU Data Act: local export file for %s was read successfully but "
                "nothing needed importing — every field it contains already has a "
                "current value.", mask_vin(vin),
            )
        return merged_any

    async def _maybe_runtime_data_act_kickoff(self) -> None:
        """Re-provision the portal Custom Data Request at RUNTIME when a poll
        came back ``no_request`` (no active request on the portal).

        The startup kickoff handles the common case; this catches a request
        that never existed or disappeared while the integration is running, so
        "no data comes in" self-heals instead of sitting on empty entities.
        Rate-limited to once per 6 h so we never hammer the portal (which
        allows at most one active request per VIN anyway)."""
        import time  # noqa: PLC0415
        now = time.monotonic()
        # None sentinel = never fired → always allow the first runtime kickoff.
        # (Comparing against 0.0 would suppress it for the host's first 6 h of
        # uptime, because monotonic() starts near 0 on a fresh boot.)
        last = getattr(self, "_last_runtime_kickoff", None)
        if last is not None and now - last < 6 * 3600:
            return
        self._last_runtime_kickoff = now
        try:
            await self._ensure_data_act_custom_request_kickoff()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "Data Act runtime kickoff raised — non-fatal (%s)",
                type(exc).__name__,
            )

    async def async_create_data_act_request(self, vin: str | None = None) -> None:
        """User-triggered (button): (re)create/refresh the EU-Data-Act
        continuous data request now. Runs even when automatic provisioning
        is turned off — pressing the button is explicit intent (``force``).

        Raises when the portal refused, because a button that returns quietly
        draws a success tick in Home Assistant whatever happened. @Dulcow
        pressed this one, watched nothing happen, and worked out only from the
        portal itself that his request had never been created. The kickoff
        already records the portal's status for diagnostics — it just had no
        way to reach the person standing in front of the button.
        """
        import time  # noqa: PLC0415
        # Rate-limit the runtime auto-path after a manual press (a request
        # now exists), but the create itself always runs via force=True.
        self._last_runtime_kickoff = time.monotonic()
        if vin is not None:
            # Clear any status left by an earlier press, so what we read back
            # below is this attempt's verdict and not a stale one.
            self._data_act_kickoff_error.pop(vin, None)
        await self._ensure_data_act_custom_request_kickoff(force=True)
        if vin is not None:
            reason = self._data_act_kickoff_error.get(vin)
            if reason:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="data_act_request_refused",
                    translation_placeholders={"reason": str(reason)},
                )
        await self.async_request_refresh()

    def _raise_data_act_session_expired_repair(self) -> None:
        """v2.10.5 - open a Repairs issue when the portal session
        cookies expired and the integration needs the user to
        reauthenticate via the OptionsFlow re-login button.
        """
        from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

        # #1867 (@alagerqv) — the card appeared in his log with nothing next to
        # it saying why. The two raise sites now log their 401 at debug; this
        # one says the card is being raised, at a level a normal install
        # records, so "where did this come from" is answerable without turning
        # debug logging on first.
        _LOGGER.warning(
            "EU Data Act portal: the session was rejected (HTTP 401), raising "
            "the re-authentication notice. Reads through the portal stay on "
            "their last known values until it is signed in again."
        )
        # v4.7.8 remembered here that we had raised it, so the per-poll refresh
        # could clear it again once the portal session was demonstrably alive.
        # #1867 removed that: the flag lived on this coordinator instance while
        # the repair lives in Home Assistant's issue registry, so a reload left
        # the repair with nothing able to delete it. The clear now keys on the
        # evidence alone — data flowing through the portal — and needs no
        # memory of who raised it. Nothing is recorded here on purpose; a
        # write-only attribute reads like state that matters.
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"data_act_session_expired_{self.entry.entry_id}",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="data_act_session_expired",
            translation_placeholders={
                "brand": self.entry.data[CONF_BRAND],
            },
        )

    def _wire_dataset_archive(self) -> None:
        """P1-5 — point every EU-DA portal connector's raw-dataset hook at a
        bounded on-disk ring buffer, but only when the user opted in.

        Idempotent and cheap, so it is safe to call on every poll: it re-attaches
        the hook to whatever portal connector objects currently exist (primary or
        supplementary, armed at different times). When the option is off it is a
        no-op and no raw bytes ever touch the disk.
        """
        entry = getattr(self, "entry", None)
        if entry is None or not entry.data.get(CONF_KEEP_RAW_DATASETS):
            return
        archive = getattr(self, "_dataset_archive", None)
        if archive is None:
            from .cariad.dataset_archive import DatasetArchive  # noqa: PLC0415

            base = self.hass.config.path(
                ".storage", "vag_connect_datasets", self.entry.entry_id
            )
            archive = DatasetArchive(base)
            self._dataset_archive = archive

        def _hook(vin: str, raw: bytes, _name: str) -> None:
            # Fire-and-forget: the write + prune runs off the event loop. store()
            # never raises, so the un-awaited job resolves cleanly.
            self.hass.async_add_executor_job(archive.store, vin, raw)

        for attr in ("_eu_portal", "_supplementary_eu_portal"):
            portal = getattr(self._cariad_client, attr, None)
            if portal is not None and hasattr(portal, "on_raw_dataset"):
                portal.on_raw_dataset = _hook

    def _update_consent_repair(self) -> None:
        """v2.31.0 — surface a Repair when the Škoda account's MANDATORY consent
        is not granted (read from ``GET api/v2/consents/mandatory``). Non-fixable
        warning pointing the user to accept it in the MyŠkoda app; clears itself
        once granted. Marketing consent is optional → never a Repair, only the
        binary_sensor.
        """
        from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

        issue_id = f"mandatory_consent_{self.entry.entry_id}"
        missing = False
        with self._vehicles_lock:
            for v in self.vehicles.values():
                if isinstance(v, dict) and v.get("mandatory_consent_given") is False:
                    missing = True
                    break
        if not missing:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id,
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="mandatory_consent_missing",
            translation_placeholders={"brand": self.entry.data.get(CONF_BRAND, "")},
        )

    def _update_data_act_no_data_repair(self) -> None:
        """v2.12.2 (#393/#424) — raise/clear the "portal returned no data"
        repair issue for EU Data Act portal mode.

        The portal connector records ``last_no_data_reason`` each poll. When
        it's non-empty the portal logged in but delivered nothing — usually
        the VW-side all-brands outage that started late May 2026, or the
        user hasn't created a continuous data request yet. We surface a
        single actionable repair issue pointing them to check the portal
        website themselves; it auto-clears the moment data arrives.
        """
        from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

        # b12 — also surface the reason for a portal SUPPLEMENTARY (it records
        # the same last_no_data_reason); previously only the PRIMARY portal was
        # checked, so a supplementary portal returning no_request/empty failed
        # SILENTLY (the user saw "added but no data" with nothing in the log).
        portal = (
            getattr(self._cariad_client, "_eu_portal", None)
            or getattr(self._cariad_client, "_supplementary_eu_portal", None)
        )
        entry_id = self.entry.entry_id
        # #465/#1027 — a portal login can land on an actionable sign-in
        # interstitial (VW Group's updated Terms & Conditions, a marketing
        # consent, a 2FA / portal step). On a SUPPLEMENTARY portal this happens
        # at RUNTIME, past setup, so the setup-path Repair never fired and the
        # user saw only a log line. Surface the SAME actionable Repair here each
        # poll. It self-heals: the per-poll re-login clears the portal's flag the
        # moment the user accepts (out-of-band, in the app / browser), and the
        # Repair clears with it — no reload needed.
        _INTERACTION_REASONS = (
            "terms_and_conditions", "marketing_consent",
            "two_factor_required", "email_two_factor_required",
            "portal_interaction_required",
        )
        interaction = (
            getattr(portal, "last_login_interaction", "") if portal else ""
        )
        if isinstance(interaction, str) and interaction in _INTERACTION_REASONS:
            from .repairs import raise_issue_auth_required  # noqa: PLC0415
            raise_issue_auth_required(
                self.hass, entry_id, interaction,
                brand=self.entry.data.get(CONF_BRAND),
            )
            self._portal_interaction_reason = interaction
            # the interstitial is the real blocker — don't also nag "no data"
            ir.async_delete_issue(self.hass, DOMAIN, f"data_act_no_data_{entry_id}")
            return
        # recovered (or never blocked) → clear only the Repair we actually
        # raised, once, so a good login self-heals without per-poll churn.
        prev = getattr(self, "_portal_interaction_reason", "")
        if isinstance(prev, str) and prev in _INTERACTION_REASONS:
            ir.async_delete_issue(self.hass, DOMAIN, f"{entry_id}_{prev}")
            self._portal_interaction_reason = ""
        issue_id = f"data_act_no_data_{self.entry.entry_id}"
        reason = getattr(portal, "last_no_data_reason", "") if portal else ""
        # v4.7.8 — the "portal session expired" Repair (raised by setup, the
        # kickoff and the historical export) was never cleared, so it outlived
        # the re-login it asked for. Data flowing through the portal this poll
        # is proof the session is alive again → clear it. Deliberately NOT
        # cleared on a no-data poll: the kickoff can raise it mid-cycle and the
        # same cycle's empty dataset must not immediately erase it.
        #
        # #1867 (@Anoxym) — this used to require ``_data_act_session_expired_
        # pending`` as well, an attribute set on the coordinator instance that
        # raised the repair. A reload builds a new coordinator, so the new
        # instance answered False, while the repair itself lives in Home
        # Assistant's issue registry and survives the reload. The repair
        # therefore outlived every object able to delete it, and a user who had
        # signed in again kept being told their session was expired.
        #
        # The attribute was never part of the proof — data flowing through the
        # portal is just as good on the second instance as on the first. It was
        # there to avoid calling delete on every poll, and deleting an issue
        # that does not exist is a no-op, so it was saving nothing and costing
        # the reload. ``not reason`` is the condition that carries meaning and
        # it stays.
        if portal is not None and not reason:
            ir.async_delete_issue(
                self.hass, DOMAIN, f"data_act_session_expired_{entry_id}"
            )
        if portal is None or not reason:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="data_act_no_data",
            translation_placeholders={
                "brand": self.entry.data[CONF_BRAND],
                "cars": self._no_data_vehicle_labels(),
            },
        )

    def _no_data_vehicle_labels(self) -> str:
        """#1656 (@kalwados) — name the cars this warning is actually about.

        The Repair is raised per config entry, so an account with two cars of the
        same brand got "no vehicle data yet (volkswagen)" twice over with no way
        to tell which car was starved — and a mixed account really can have one
        car delivering while another does not (@kalwados' own ID.4 reads while the
        ID.3 does not, see #923). Only the vehicles currently flagged no-data are
        listed, so the title names the actual problem.

        VINs are masked. A Repair's text is local, but users paste it into issue
        reports — that is precisely how a raw VIN reached GitHub in #1626 — so it
        gets the same treatment as everything else that can be copied out.

        Falls back to the brand name, i.e. exactly the previous wording, whenever
        no per-vehicle state is available (a brand-new entry that has never had a
        successful read, or a test building the coordinator via ``__new__``).
        """
        # #1656 follow-up: @kalwados installed the release carrying the first
        # version of this and STILL saw only the brand. The reason is that the
        # two conditions are independent — this Repair is raised from the
        # PORTAL's ``last_no_data_reason``, while the first version only listed
        # vehicles whose own ``no_data`` flag was truthy. That flag is not a
        # reliable per-vehicle key (the poll paths record ``_poll_failed``
        # instead), so on the very accounts the Repair fires for, nothing matched
        # and it fell through to the brand name — i.e. the old wording.
        #
        # So: prefer the cars actually flagged, because on a mixed account naming
        # the one that is starved is the useful answer. When nothing is flagged,
        # name every car on the entry — the Repair means "this account's portal
        # delivers nothing", so all of them are affected. Only an entry with no
        # known cars at all falls back to the brand.
        flagged: list[str] = []
        known: list[str] = []
        for vin, veh in (getattr(self, "vehicles", None) or {}).items():
            if not isinstance(vin, str) or vin.startswith("_"):
                continue
            if not isinstance(veh, dict):
                continue
            masked = mask_vin(vin)
            model = veh.get("model") or veh.get("name")
            label = f"{model} ({masked})" if model else masked
            known.append(label)
            if veh.get("no_data"):
                flagged.append(label)
        return (
            ", ".join(sorted(flagged))
            or ", ".join(sorted(known))
            or str(self.entry.data.get(CONF_BRAND, ""))
        )

    def _primary_channel_name(self) -> str:
        """v2.15.0b1 (C1) — label for the primary channel, for merge provenance.

        The primary is the command-capable (or first-configured) channel; it
        stays highest priority in the merge so read-only supplementary channels
        only ever fill gaps."""
        from .const import CONF_WEBSITE_AUTHPROXY, is_companion_entry_data  # noqa: PLC0415
        data = self.entry.data
        if is_companion_entry_data(data):
            # The companion reads the brand's app, not its cloud: name the
            # transport (ADB / relay) the client reports, never the brand.
            token = getattr(self._cariad_client, "_source_channel", None)
            return token if isinstance(token, str) and token else "companion_adb"
        if data.get(CONF_WEBSITE_AUTHPROXY):
            return "website_authproxy"
        dag = data.get("dag_initial_tokens") or {}
        if dag.get("strategy") == "mbb":
            return "mbb"
        if getattr(self._cariad_client, "_eu_portal", None) is not None:
            return "eu_data_act"
        return str(data.get(CONF_BRAND, "")) or "primary"

    def _apply_confirm_timeout(self) -> None:
        """#2756 (@TheCableGuy99) — set the command-confirm poll count on the
        primary client from the per-entry timeout (seconds). VW/Audi BFF only:
        a client without ``_confirm_attempts`` (SEAT/CUPRA, portal-only) is
        skipped. The seconds->attempts conversion lives here, where the real 3 s
        poll interval applies, so the hot confirm loop stays a plain range().
        Read from ``entry.data`` (the options listener folds options into data)."""
        import math  # noqa: PLC0415

        from .cariad.api.vw_eu import _BFF_CONFIRM_SLEEP_S  # noqa: PLC0415
        from .const import (  # noqa: PLC0415
            CONF_CONFIRM_TIMEOUT_S,
            DEFAULT_CONFIRM_TIMEOUT_S,
            MAX_CONFIRM_TIMEOUT_S,
            MIN_CONFIRM_TIMEOUT_S,
        )

        client = self._cariad_client
        if client is None or not hasattr(client, "_confirm_attempts"):
            return
        raw = self.entry.data.get(CONF_CONFIRM_TIMEOUT_S, DEFAULT_CONFIRM_TIMEOUT_S)
        try:
            timeout_s = float(raw)
        except (TypeError, ValueError, OverflowError):
            timeout_s = float(DEFAULT_CONFIRM_TIMEOUT_S)
        if not math.isfinite(timeout_s):
            timeout_s = float(DEFAULT_CONFIRM_TIMEOUT_S)
        # Clamp to the option's own bounds so a value that bypassed the UI
        # selector (a config import, a hand-edited entry) cannot make the confirm
        # window absurdly short or long. The UI already enforces this range.
        timeout_s = min(max(timeout_s, MIN_CONFIRM_TIMEOUT_S), MAX_CONFIRM_TIMEOUT_S)
        client._confirm_attempts = max(1, math.ceil(timeout_s / _BFF_CONFIRM_SLEEP_S))

    async def _apply_test_cohort(self) -> None:
        """#923 — wire the opt-in test-cohort flag to the vw.de connector(s) and
        the dismissible share Repair. The flag is read from ``entry.data`` (the
        options listener folds options → data; ``entry.options`` is always {} at
        read time). The experimental parkingposition probe runs ONLY when this is
        on. The Repair is raised only when the user is BOTH opted in AND actually
        has a vw.de channel to test — otherwise it's cleared, so a non-vw.de or
        opted-out user never sees it."""
        from .const import CONF_TEST_COHORT  # noqa: PLC0415
        from .repairs import (  # noqa: PLC0415
            clear_issue_test_cohort_share,
            raise_issue_test_cohort_share,
        )

        cohort = bool(self.entry.data.get(CONF_TEST_COHORT))
        client = self._cariad_client
        has_web = False
        for attr in ("_website_proxy", "_supplementary_authproxy"):
            conn = getattr(client, attr, None)
            if conn is not None and hasattr(conn, "probe_position"):
                conn.probe_position = cohort
                if hasattr(conn, "probe_soh"):
                    conn.probe_soh = cohort  # 4.3.2 SoH probe, same opt-in
                if hasattr(conn, "probe_measurements"):
                    conn.probe_measurements = cohort  # #1357 range probe, same opt-in
                has_web = True

        # #912 — the BFF/Audi primary client captures a command's pendingrequests
        # body when opted in (to sample the PPE E:CV.PA.31 rejection). Flag it too,
        # and count it toward the share prompt: a PPE reporter (Audi, no vw.de
        # channel) must still be asked to share, or the capture never reaches us.
        # #1805 (@bzykcar) — ``hasattr`` was always true here. ``command_captures``
        # is created in the base client's ``__init__``, so every brand and every
        # auth strategy matched it, and the share prompt went to anyone who
        # enabled the cohort. He enabled it on a portal-only Audi, where there is
        # no command path at all, and was asked to share a capture his entry
        # cannot produce: the capture is written in the command confirm-poll, so
        # no command means no capture, ever.
        #
        # ``is_structural_read_only()`` is this project's own answer to "can this
        # entry send a command" (#543) — true exactly when the portal/website
        # strategy leaves no command path and no MBB channel is armed. SEAT/CUPRA
        # are structurally command-dead too and are counted by ``has_ola``
        # below, so they keep their prompt; the ``or`` further down is what makes
        # dropping them from THIS flag safe rather than silent.
        #
        # Still arm ``_test_cohort`` whenever the attribute exists: the flag also
        # gates captures the client may take on paths other than a command, and
        # narrowing the PROMPT must not narrow the opt-in itself.
        can_capture = client is not None and hasattr(client, "command_captures")
        if can_capture:
            client._test_cohort = cohort
        has_bff = can_capture and not self.is_structural_read_only()

        # v4.4.0b3 — SEAT/CUPRA en_GB locale A/B probe. The OLA client captures a
        # localized-string sample (default vs en_GB) once per VIN when opted in;
        # count it toward the share prompt so a SEAT/CUPRA reporter (no vw.de / BFF
        # channel) is still asked to share the capture, or it never reaches us.
        has_ola = client is not None and hasattr(client, "ola_locale_captures")
        if has_ola:
            client._test_cohort = cohort

        # v4.7.9 (#584/#923) — the MBB command connector is created by
        # _arm_supplementary_channels BEFORE this runs and copies a still-False
        # flag at creation; nothing ever pushed the real value down. So the
        # fetched-role cohort probe could never fire for an MBB_ODP reporter —
        # the exact car the cohort exists for (@Testius007's diagnostics exposed
        # it). Push the flag into both MBB sub-connectors and, when opting in,
        # fire the (one-shot, fail-soft) probe for cars whose operationList
        # verdict is already cached as no-legacy — otherwise the 12 h deny cache
        # hides the verdict branch (where the probe normally runs) until restart.
        for attr in ("_mbb_command", "_mbb_fallback"):
            sub = getattr(client, attr, None) if client is not None else None
            if sub is None:
                continue
            sub._test_cohort = cohort
            # #584 — sub-connectors armed before the client got its locale.
            sub._ha_country = getattr(client, "_ha_country", "") or ""
            probe = getattr(sub, "_probe_fetched_role_cohort", None)
            if cohort and callable(probe):
                for _vin in sorted(getattr(sub, "mbb_no_legacy_vins", None) or ()):
                    try:
                        await probe(_vin)
                    except Exception:  # noqa: BLE001 — probe is fail-soft by contract
                        pass

        if cohort and (has_web or has_bff or has_ola):
            raise_issue_test_cohort_share(self.hass, self.entry.entry_id)
        else:
            clear_issue_test_cohort_share(self.hass, self.entry.entry_id)

    async def _apply_cred_relogin(self) -> None:
        """v4.7.11 (#465/#632/#966) — wire the opt-in vw.de credential-relogin flag
        to the website-authproxy connector(s). When on, a dead silent SSO resume is
        recovered by ONE cooldown-bounded stored-password login instead of a re-add
        (see WebsiteAuthProxyConnector.relogin_if_allowed). Read from ``entry.data``
        (the options listener folds options → data; ``entry.options`` is always {}
        at read time). Idempotent, fail-soft; mirrors ``_apply_test_cohort`` so a
        live toggle takes effect without a restart."""
        from .const import CONF_VWDE_CRED_RELOGIN  # noqa: PLC0415

        allow = bool(self.entry.data.get(CONF_VWDE_CRED_RELOGIN))
        client = self._cariad_client
        if client is None:
            return
        for attr in ("_website_proxy", "_supplementary_authproxy"):
            conn = getattr(client, attr, None)
            if conn is not None and hasattr(conn, "allow_cred_relogin"):
                conn.allow_cred_relogin = allow

    async def _apply_mbb_eudp_command_optin(self) -> None:
        """#2837 (#1766/#2835) — thread the owner's per-VIN opt-in for the EU-DP
        MBB S-PIN command path onto the command-capable client(s). A car whose
        operationList came from the EU-DP host (``mal-3a``) keeps its S-PIN
        commands refused — a wrong S-PIN on that host can lock the vehicle PIN —
        until the owner opts their own VIN in. Read options-then-data (the update
        listener folds options→data and blanks options, so an options-only read
        would lose a saved value). Fail-closed: anything missing or garbled → an
        empty set → refused. Idempotent, fail-soft; mirrors ``_apply_cred_relogin``
        so a live toggle takes effect without a restart. Set on the client itself
        (MBB-primary) AND its MBB sub-connectors (a read-only primary with the
        command channel/fallback armed alongside) — the gate runs on whichever
        object dispatches the command."""
        from .const import CONF_MBB_EUDP_COMMAND_OPTIN_VINS  # noqa: PLC0415

        raw = self.entry.options.get(
            CONF_MBB_EUDP_COMMAND_OPTIN_VINS,
            self.entry.data.get(CONF_MBB_EUDP_COMMAND_OPTIN_VINS),
        )
        vins: set[str] = set()
        if isinstance(raw, str):
            vins = {
                v.strip().upper()
                for v in raw.replace(",", " ").split()
                if v.strip()
            }
        elif isinstance(raw, (list, tuple, set)):
            vins = {
                str(v).strip().upper()
                for v in raw
                if isinstance(v, str) and v.strip()
            }
        # else (None, int, dict, …) → empty set, the fail-closed default.

        client = self._cariad_client
        if client is None:
            return
        for obj in (
            client,
            getattr(client, "_mbb_command", None),
            getattr(client, "_mbb_fallback", None),
        ):
            if obj is not None:
                obj.mbb_eudp_command_optin_vins = set(vins)

    def _skoda_official_mode(self) -> str:
        """The configured Škoda official-API source mode (#1286). Options-then-data
        precedence like every other option; unknown/absent → the ``auto`` default."""
        from .const import (  # noqa: PLC0415
            CONF_SKODA_OFFICIAL_MODE,
            SKODA_OFFICIAL_MODE_DEFAULT,
            SKODA_OFFICIAL_MODES,
        )
        entry = getattr(self, "entry", None)
        if entry is None:
            return SKODA_OFFICIAL_MODE_DEFAULT
        mode = str(
            entry.options.get(
                CONF_SKODA_OFFICIAL_MODE,
                entry.data.get(
                    CONF_SKODA_OFFICIAL_MODE, SKODA_OFFICIAL_MODE_DEFAULT
                ),
            )
        )
        return mode if mode in SKODA_OFFICIAL_MODES else SKODA_OFFICIAL_MODE_DEFAULT

    def _read_priority_channel(self, vin: str) -> str | None:
        """#1357 — the preferred READ channel for ``vin`` (per-VIN), or None for
        the ``auto`` default. Reads the ``{VIN: mode}`` map options-then-data
        (never options-only — the update listener folds options into data and
        blanks options, so an options-only read would lose a saved map). Returns
        the channel name the merge should sort to the front (``website_authproxy``
        for ``prefer_website_authproxy``), else None so ``gather_and_merge`` keeps
        today's primary-first order untouched."""
        from .const import (  # noqa: PLC0415
            CONF_READ_PRIORITY,
            READ_PRIORITY_DEFAULT,
            READ_PRIORITY_MODES,
        )
        entry = getattr(self, "entry", None)
        if entry is None or not vin:
            return None
        raw = entry.options.get(
            CONF_READ_PRIORITY, entry.data.get(CONF_READ_PRIORITY)
        )
        if not isinstance(raw, dict):
            return None
        mode = str(
            raw.get(vin) or raw.get(str(vin).upper()) or READ_PRIORITY_DEFAULT
        )
        if mode not in READ_PRIORITY_MODES:
            mode = READ_PRIORITY_DEFAULT
        return "website_authproxy" if mode == "prefer_website_authproxy" else None

    def _push_official_mode(self, client: Any = None) -> None:
        """Push the configured source mode onto the Škoda client so its primary-read
        routing (``official_only``) reflects a live options change. Must run before
        each status gather; a no-op for non-Škoda clients (no ``set_official_mode``).
        Accepts an explicit ``client`` so the #584 captured-client path stays race-safe."""
        setter = getattr(
            client if client is not None else self._cariad_client,
            "set_official_mode", None,
        )
        if setter is not None:
            setter(self._skoda_official_mode())

    def _arm_official_from_map(self, keys_map: dict[str, Any]) -> None:
        """Arm the Škoda official failover channel from a persisted per-VIN key map
        ({vin: {key, id, validUntil}}).

        The manual key rides along deliberately. ``arm_supplementary_official``
        REPLACES the channel from what it is handed, and its own docstring calls
        ``api_key`` "the single manual-fallback key (applied to any VIN without
        its own)" — so arming from the map alone silently dropped it. A user who
        had typed a key for one car and then auto-enrolled another lost the typed
        one on the next re-arm, taking that car's read failover (and, since the
        command fallback landed, its commands) with it. Setup has always passed
        both; this is the same call shape.
        """
        arm = getattr(self._cariad_client, "arm_supplementary_official", None)
        if arm is None:
            return
        from .const import CONF_SKODA_OFFICIAL_API_KEY  # noqa: PLC0415

        # entry.data, never entry.options: the options flow writes through to
        # data here, so options is always {}.
        manual_key = str((self.entry.data or {}).get(CONF_SKODA_OFFICIAL_API_KEY) or "")
        by_vin = {
            str(vin).upper(): (rec.get("key") or "")
            for vin, rec in (keys_map or {}).items()
            if isinstance(rec, dict) and rec.get("key")
        }
        if by_vin:
            try:
                arm(api_key=manual_key, keys_by_vin=by_vin)
            except Exception as exc:  # noqa: BLE001
                # class-only — by_vin holds the per-VIN X-API-Key; a validation
                # error could echo the key value.
                _LOGGER.debug(
                    "Škoda official arm-from-map failed (%s)", type(exc).__name__
                )

    def _armed_data_channels(self, vin: str) -> list[str]:
        """Tokens of the read channels armed for this vehicle (data sources) —
        primary + supplementary + the Škoda official channel — enumerated WITHOUT
        creating reader coroutines. Order-stable, de-duplicated. Brand-agnostic."""
        client = self._cariad_client
        tokens: list[str] = [self._primary_channel_name()]
        for attr, token in (
            ("_supplementary_authproxy", "website_authproxy"),
            ("_supplementary_eu_portal", "eu_data_act"),
            ("_supplementary_tibber", "tibber"),
            ("_supplementary_official", "skoda_official"),
        ):
            if getattr(client, attr, None) is not None:
                tokens.append(token)
        seen: set[str] = set()
        out: list[str] = []
        for t in tokens:
            if t and t not in seen:
                seen.add(t)
                out.append(t)
        return out

    def _compute_channel_status(
        self, vin: str, data: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """Per-source connectivity status for the connectivity binary_sensors: for
        each armed data channel, whether it is currently contributing values
        (active) vs armed-but-idle (standby), how many readings it owns of the total,
        and when it last contributed. The Škoda official channel is now BOTH an
        active live source (it contributes on healthy cycles, tagged skoda_official)
        AND the hard-failure failover, so it is reported with its live count and
        failover:True."""
        field_sources = data.get("field_sources")
        if not isinstance(field_sources, dict):
            field_sources = {}
        total = len(field_sources)
        now_iso = datetime.now(tz=timezone.utc).isoformat()
        last = getattr(self, "_channel_last_active", None)
        if not isinstance(last, dict):
            last = {}
            self._channel_last_active = last
        vin_last: dict[str, str] = last.setdefault(vin, {})
        # #2826 (donjo3) — on a companion (ADB) entry the primary channel is the
        # phone. Its last good reading is carried forward every poll, so those
        # fields stay booked to the companion channel even after the ADB Bridge
        # reports no phone; counting them as a live contribution froze the
        # connectivity sensor on "active" and kept advancing last_active.
        companion_token = (
            self._primary_channel_name()
            if getattr(self, "entry", None) is not None and self.is_companion()
            else None
        )
        status: dict[str, dict[str, Any]] = {}
        for token in self._armed_data_channels(vin):
            if token == "skoda_official":
                # Active live source now: count the fields it actually contributed
                # this cycle. Still failover:True — it also serves on hard failure.
                n = sum(1 for t in field_sources.values() if t == token)
                active = n > 0
                if active:
                    vin_last[token] = now_iso
                status[token] = {
                    "armed": True, "failover": True, "active": active,
                    "active_values": n, "total_values": total,
                    "last_active": vin_last.get(token),
                }
                continue
            n = sum(1 for t in field_sources.values() if t == token)
            if token == companion_token and n and not self._companion_adb_live():
                # #2826 — carried-forward cache, not a live read: report standby.
                n = 0
            active = n > 0
            if active:
                vin_last[token] = now_iso
            entry: dict[str, Any] = {
                "armed": True, "failover": False, "active": active,
                "active_values": n, "total_values": total,
                "last_active": vin_last.get(token),
            }
            if token == companion_token:
                # #2826 (donjo3) — the connectivity sensor's STATE must track the
                # real phone link, not merely that the channel is armed. ``armed``
                # stays True while the add-on is configured, which froze the sensor
                # on "connected" even once the phone was asleep (#2831 fixed the
                # active/last_active attributes but not the on/off state). The
                # add-on /health (via _companion_adb_live) is the live verdict;
                # unprobed counts as connected, so startup never shows a false
                # disconnect.
                entry["connected"] = self._companion_adb_live()
            if token == "eu_data_act":
                entry["portal_health"] = data.get("portal_health")
                entry["minutes_since_last_snapshot"] = data.get(
                    "minutes_since_last_snapshot"
                )
                # #465 (BooM80) — carry the value/value-less split onto the portal
                # feed-health status the same way portal_health does.
                entry["fields_with_values"] = data.get("fields_with_values")
                entry["fields_delivered_without_values"] = data.get(
                    "fields_delivered_without_values"
                )
                entry["valueless_field_names"] = data.get("valueless_field_names")
            status[token] = entry
        return status

    def _reconcile_connectivity_entities(self) -> None:
        """Prune stale per-source connectivity binary_sensors from the registry.

        The connectivity sensors are created dynamically, one per armed read channel
        (unique_id ``{vin}_connectivity_{token}`` — see ``VagSourceConnectivity
        Sensor``). When an account's channel set changes across versions or a
        reconfigure — e.g. an EU-Data-Act *token*-path primary whose channel label
        differs from an earlier build's ``eu_data_act`` — the old sensor is never
        re-created and lingers in the registry forever as a permanent
        ``unknown``/``unavailable`` leftover the user has to delete by hand (#1340,
        cyrano330). This removes any ``{vin}_connectivity_{token}`` entity whose
        ``token`` is not in the vehicle's CURRENT ``channel_status`` (the exact keys
        the sensors are built from). Conservative + fail-soft: a VIN with no
        channel_status yet (its poll hasn't produced one) is skipped, so a sensor
        whose validity we cannot determine is never removed. Scoped to THIS config
        entry, so it can never touch another integration or a second VAG entry.
        """
        try:
            from homeassistant.helpers import (  # noqa: PLC0415
                entity_registry as er,
            )

            registry = er.async_get(self.hass)
            entries = er.async_entries_for_config_entry(
                registry, self.entry.entry_id
            )
            for vin, vdata in list((self.vehicles or {}).items()):
                cs = (
                    vdata.get("channel_status") if isinstance(vdata, dict) else None
                )
                if not isinstance(cs, dict) or not cs:
                    continue  # valid set unknown for this VIN → prune nothing
                valid = {f"connectivity_{token}" for token in cs}
                from .const import vehicle_unique_id  # noqa: PLC0415

                base = vehicle_unique_id(vin, "", companion=self.is_companion())
                prefix = f"{base}connectivity_"
                for entry in entries:
                    uid = entry.unique_id or ""
                    if not uid.startswith(prefix):
                        continue
                    key = uid[len(base):]  # "{vin}_" → "connectivity_{token}"
                    if key in valid:
                        continue
                    _LOGGER.info(
                        "VW Group Connect: removing orphaned connectivity entity "
                        "%s (that read channel is no longer armed for this "
                        "account)", entry.entity_id,
                    )
                    try:
                        registry.async_remove(entry.entity_id)
                    except Exception:  # noqa: BLE001 — keep pruning the rest
                        pass
        except Exception:  # noqa: BLE001 — housekeeping must never break the poll
            return

    def _note_portal_outage(self, portal_outage: bool) -> None:
        """Advance or reset the consecutive EU-DA portal 5xx-outage streak.

        Called once per poll cycle with whether the portal's last read was a
        transient outage (``last_no_data_reason == "portal_error"``). The streak
        drives ``_portal_5xx_backoff_s`` (5/15/30 min). Saturates at the interval
        count so it never overflows; any non-outage poll (fresh data, an ``empty``
        no-content drop, or a non-portal entry) resets it to 0."""
        if portal_outage:
            self._consecutive_portal_5xx = min(
                getattr(self, "_consecutive_portal_5xx", 0) + 1,
                len(_PORTAL_5XX_BACKOFF_S),
            )
        else:
            self._consecutive_portal_5xx = 0

    def _skoda_probe(self, key: str, label: str) -> None:
        """Write a PII-free outcome label into the client's ``probe_outcomes`` so the
        integration diagnostics surface it. No-op if the client has no such sink.
        Used to report what the (RE'd-but-live-untested) official key-mint route did,
        so real-world outcomes come back as diagnostics probes."""
        po = getattr(self._cariad_client, "probe_outcomes", None)
        if isinstance(po, dict):
            po[key] = label

    def _check_skoda_multi_integration(
        self, listing: Any, stored: dict[str, Any], our_vins: list[str]
    ) -> None:
        """From the official-API key listing, detect keys we did NOT create — a
        second integration/app reading the same official Škoda API on THIS car — and
        raise the ban-risk Repair. ``keysRemaining`` + account ``maxKeys`` gives
        keys-in-use; more than the keys WE hold for a VIN means someone else minted
        one too. PII-free, idempotent. Only VINs this integration actually manages
        are checked — a second, unmanaged Škoda on the same account legitimately has
        its own app key and must not trip the warning. A manually-pasted fallback key
        (the user's own) counts as ours so it never trips it either."""
        if not isinstance(listing, dict):
            return
        raw_max = listing.get("maxKeys")
        if not isinstance(raw_max, (int, str)):
            return
        try:
            max_keys = int(raw_max)
        except ValueError:
            return
        from .const import CONF_SKODA_OFFICIAL_API_KEY  # noqa: PLC0415
        has_manual_key = bool(self.entry.data.get(CONF_SKODA_OFFICIAL_API_KEY))
        stored_upper = {str(k).upper() for k in (stored or {})}
        managed = {str(v).upper() for v in (our_vins or [])} | stored_upper
        for vk in listing.get("vehicleKeys") or []:
            if not isinstance(vk, dict) or vk.get("vin") is None:
                continue
            vin_u = str(vk["vin"]).upper()
            if vin_u not in managed:
                continue  # a car we don't manage — its app key is not our concern
            try:
                remaining = int(vk.get("keysRemaining", max_keys))
            except (TypeError, ValueError):
                continue
            ours = (1 if vin_u in stored_upper else 0) + (1 if has_manual_key else 0)
            if (max_keys - remaining) > ours:
                from . import repairs  # noqa: PLC0415
                repairs.raise_issue_skoda_official_multi_integration(
                    self.hass, self.entry.entry_id
                )
                return

    async def _auto_enroll_skoda_official(self, vins: list[str]) -> None:
        """Auto-enroll a logged-in Škoda user in the official public API: mint a
        per-VIN X-API-Key from the EXISTING mysmob login, persist it, arm the
        official failover channel, and raise a one-time HA repair informing the
        user. Idempotent (mints only for VINs without a stored key, honours the
        5-keys/VIN quota) and fail-soft (never sinks the poll). Gated on a native
        mysmob login inside can_mint_official_key."""
        from . import repairs  # noqa: PLC0415
        from .const import CONF_BRAND, CONF_SKODA_OFFICIAL_KEYS  # noqa: PLC0415
        client = self._cariad_client
        if str(self.entry.data.get(CONF_BRAND, "")) != "skoda":
            return
        mode = self._skoda_official_mode()
        if mode == "mysmob_only":
            # Official channel switched off by the user → don't mint or arm it.
            self._skoda_probe(
                "skoda_official", "disabled by source mode (mysmob_only)"
            )
            return
        if not getattr(client, "can_mint_official_key", False):
            # Record WHY the official channel can't auto-enrol (portal-fallback or a
            # non-native login) so diagnostics explain its absence. PII-free.
            self._skoda_probe("skoda_official", "gate: not a native mysmob login")
            # Can't auto-mint (no native mysmob login) → offer the manual key+VIN repair.
            self._reconcile_skoda_manual_key_repair(vins)
            return
        # Feed the client the HA instance locale so the app-identity keygen headers
        # (X-DEVICE-LANGUAGE / X-DEVICE-COUNTRY) carry the user's real HA setting in
        # the ISO form the app sends, instead of a hardcoded default. Fail-soft.
        try:
            setattr(client, "_ha_language", self.hass.config.language or "")
            setattr(client, "_ha_country", self.hass.config.country or "")
        except Exception:  # noqa: BLE001
            pass
        mint = getattr(client, "mint_api_key", None)
        list_keys = getattr(client, "list_api_keys", None)
        if mint is None or list_keys is None:
            return
        # Mint each VIN at most once per HA session: a stored key means it already
        # succeeded; a VIN we already tried this session (and that failed) must not be
        # re-hammered every poll — its failure is captured in the keygen probe and it
        # gets a fresh attempt on the next restart.
        attempted = getattr(self, "_skoda_official_attempted", None)
        if not isinstance(attempted, set):
            attempted = set()
            self._skoda_official_attempted = attempted
        stored: dict[str, Any] = dict(self.entry.data.get(CONF_SKODA_OFFICIAL_KEYS) or {})
        stored_upper = {str(k).upper() for k in stored}
        to_mint = [
            v for v in vins
            if str(v).upper() not in stored_upper and str(v).upper() not in attempted
        ]
        # Capability gate (MyŠkoda 8.16.0): the app only offers key management when
        # the car advertises PUBLIC_API_KEY_MANAGEMENT, so a car whose capability
        # document is loaded and lacks it can't be enrolled — skip the POST instead of
        # spending a 400 on it. Unknown capabilities (not fetched / fetch failed) keep
        # the previous behaviour: we try and let the keygen probe record the outcome.
        # NOT added to ``attempted`` — the capability cache refreshes, so a car that
        # gains the capability later still gets minted without an HA restart.
        gated_out = [
            v for v in to_mint
            if _capability_listed(
                getattr(self, "vehicle_capabilities", {}).get(v),
                _SKODA_KEY_MGMT_CAPABILITY,
            )
            is False
        ]
        if gated_out:
            gated_upper = {str(v).upper() for v in gated_out}
            to_mint = [v for v in to_mint if str(v).upper() not in gated_upper]
            self._skoda_probe(
                "skoda_official",
                "gate: PUBLIC_API_KEY_MANAGEMENT capability not present for this car",
            )
            _LOGGER.debug(
                "Škoda official key mint skipped for %d car(s): %s not advertised",
                len(gated_out),
                _SKODA_KEY_MGMT_CAPABILITY,
            )
        if not to_mint:
            # Every VIN already has a key → nothing to mint; clear any manual-key repair.
            self._reconcile_skoda_manual_key_repair(vins)
            if stored:
                self._arm_official_from_map(stored)
                # #1850 (@indigomejor) — say so. This is the steady-state path:
                # it runs on EVERY poll of an already-enrolled entry, and it was
                # the only arming path that wrote no label, while the gate at
                # ~4029, the no-mint path below and the mint path all write one.
                #
                # The consequence is not an empty diagnostic but a STALE one:
                # whatever label was written last stands for the life of the
                # client. He switched source mode and his diagnostics kept
                # reporting "disabled by source mode (mysmob_only)" for a
                # channel that had since been armed — describing the setup he
                # used to have.
                #
                # A missing write, not a missing clear, and the fix is the
                # write. Clearing the dict would have been the wrong instrument:
                # #1901 deliberately put failure labels in there so a probe that
                # ran and was refused can be told apart from one that never ran,
                # and a clear at the wrong moment throws that away.
                self._skoda_probe(
                    "skoda_official", f"armed from {len(stored)} stored key(s)"
                )
                # Once per session: is ANOTHER integration/app using the same
                # official API on this account? (shared per-car budget → faster
                # rate-limit/ban). Only checked for already-enrolled users here —
                # the mint path below checks its own listing.
                if not getattr(self, "_skoda_multi_int_checked", False):
                    self._skoda_multi_int_checked = True
                    try:
                        self._check_skoda_multi_integration(await list_keys(), stored, vins)
                    except Exception as exc:  # noqa: BLE001
                        # class-only — list_keys() hits the official API and returns
                        # key material; a raw error can carry the URL or a key.
                        _LOGGER.debug(
                            "Škoda multi-integration check skipped (%s)",
                            type(exc).__name__,
                        )
            return
        # Quota check (maxKeys 5 per VIN) — one GET before minting.
        remaining: dict[str, int] = {}
        listing = await list_keys()
        self._check_skoda_multi_integration(listing, stored, vins)
        if isinstance(listing, dict):
            for vk in listing.get("vehicleKeys") or []:
                if isinstance(vk, dict) and vk.get("vin") is not None:
                    try:
                        remaining[str(vk["vin"]).upper()] = int(vk.get("keysRemaining", 0))
                    except (TypeError, ValueError):
                        pass
        newly: dict[str, Any] = {}
        quota_full = False
        for vin in to_mint:
            attempted.add(str(vin).upper())  # tried this session — don't re-hammer
            if remaining.get(str(vin).upper(), 1) <= 0:
                quota_full = True  # user already holds 5 keys for this VIN in the app
                continue
            minted = await mint(vin)
            if isinstance(minted, dict) and minted.get("key"):
                newly[str(vin).upper()] = {
                    "key": minted["key"],
                    "id": minted.get("id", ""),
                    "validUntil": minted.get("validUntil", ""),
                }
        if not newly:
            # Nothing minted this run (route rejected / quota full). Keep any stored
            # keys armed; if the only blocker was a full key quota, guide the user.
            if stored:
                self._arm_official_from_map(stored)
            self._skoda_probe(
                "skoda_official",
                "quota-full (5 keys/VIN in app)" if quota_full
                else "no key minted (see skoda_official_keygen probe)",
            )
            if quota_full:
                repairs.raise_issue_skoda_official_quota(self.hass, self.entry.entry_id)
            # Auto-mint produced no key (keygen rejected / quota) → manual key+VIN fallback.
            self._reconcile_skoda_manual_key_repair(to_mint)
            return
        full = {**stored, **newly}
        self._arm_official_from_map(full)
        # Persist for the next restart so we never re-mint (idempotent: a second run
        # sees the same data and async_update_entry is a no-op → no reload loop).
        _self_update_entry(
            self,
            data={**self.entry.data, CONF_SKODA_OFFICIAL_KEYS: full})
        repairs.raise_issue_skoda_official_enrolled(self.hass, self.entry.entry_id)
        # Keys minted → the manual key+VIN fallback is no longer needed.
        repairs.clear_issue_skoda_official_manual_key(self.hass, self.entry.entry_id)
        self._skoda_probe("skoda_official", f"enrolled ({len(newly)} new key(s))")

    def _reconcile_skoda_manual_key_repair(self, vins: list[str]) -> None:
        """Auto-mint stays the primary path; when it can't produce a key for a VIN
        (non-native login, or the keygen rejects it) this surfaces the interactive
        'paste your MyŠkoda API key + VIN' repair for the still-uncovered VINs — and
        clears it once every VIN has a key (minted OR manually supplied). #1286."""
        from . import repairs  # noqa: PLC0415
        from .const import CONF_SKODA_OFFICIAL_KEYS  # noqa: PLC0415
        stored = {
            str(k).upper() for k in (self.entry.data.get(CONF_SKODA_OFFICIAL_KEYS) or {})
        }
        missing = [str(v).upper() for v in vins if str(v).upper() not in stored]
        if missing:
            repairs.raise_issue_skoda_official_manual_key(
                self.hass, self.entry.entry_id, missing
            )
        else:
            repairs.clear_issue_skoda_official_manual_key(
                self.hass, self.entry.entry_id
            )

    async def _arm_supplementary_channels(self) -> None:
        """v2.15.0b1 (C1) — arm configured supplementary read channels on the
        client. No-op when none configured → single-channel setup unchanged;
        fail-soft so a supplementary channel never blocks setup."""
        from .const import (  # noqa: PLC0415
            CONF_SUPPLEMENTARY_AUTHPROXY,
            CONF_SUPPLEMENTARY_AUTHPROXY_COOKIES,
            CONF_SUPPLEMENTARY_EU_PORTAL,
            CONF_SUPPLEMENTARY_EU_PORTAL_PASSWORD,
            CONF_SUPPLEMENTARY_EU_PORTAL_USERNAME,
            CONF_SUPPLEMENTARY_TIBBER,
            CONF_SUPPLEMENTARY_TIBBER_TOKENS,
        )
        data = self.entry.data
        client = self._cariad_client

        # ── vw.de supplementary (cookie-based, OTP-bound) ───────────────────
        arm_web = getattr(client, "arm_supplementary_authproxy", None)
        if data.get(CONF_SUPPLEMENTARY_AUTHPROXY) and arm_web is not None:
            cookies = data.get(CONF_SUPPLEMENTARY_AUTHPROXY_COOKIES) or []
            armed = False
            try:
                armed = bool(await arm_web(cookies))
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "VW Group Connect: supplementary vw.de arming failed (%s)"
                    " — primary channel unaffected.", type(err).__name__,
                )
            # v2.25.0 (#966/#632) — arming runs refresh(), which rotates the
            # cookie jar. Write the fresh cookies back so the NEXT restart
            # resumes from a current session instead of replaying the original
            # OTP cookies until they expire. No-op guarded inside.
            if armed:
                self._persist_supplementary_cookies()
            # v2.15.0b5 — graceful "re-login" Repair when the OTP-bound vw.de
            # session can't resume; cleared once it arms again.
            from .repairs import (  # noqa: PLC0415
                clear_supplementary_reauth_issue,
                raise_issue_supplementary_reauth,
            )
            if not armed and getattr(client, "_supplementary_needs_reauth", False):
                # #1843 — name the car in the notice. Two entries on two
                # accounts produce two identical notices otherwise, and the
                # reporter could not tell which password belonged to which.
                # mask_vin keeps the last six characters, which is what this
                # project already uses to tell vehicles apart, and what he
                # asked for. Several vehicles on one entry are joined; an entry
                # with none yet falls back to its own title, so the placeholder
                # is never empty (Home Assistant raises on a missing one).
                _vins = [v for v in getattr(self, "vehicles", {}) if v != "_meta"]
                _car = ", ".join(mask_vin(v) for v in sorted(_vins)[:3])
                raise_issue_supplementary_reauth(
                    self.hass, self.entry.entry_id, _car or self.entry.title
                )
            else:
                clear_supplementary_reauth_issue(self.hass, self.entry.entry_id)
        else:
            # b11 — vw.de not configured (or just removed via the off-switch):
            # clear any stale "re-login" Repair so a removed channel stops nagging.
            from .repairs import (  # noqa: PLC0415
                clear_supplementary_reauth_issue,
            )
            clear_supplementary_reauth_issue(self.hass, self.entry.entry_id)

        # ── EU Data Act portal supplementary (email/pw, reliable) ───────────
        arm_portal = getattr(client, "arm_supplementary_eu_portal", None)
        if data.get(CONF_SUPPLEMENTARY_EU_PORTAL) and arm_portal is not None:
            try:
                await arm_portal(
                    data.get(CONF_SUPPLEMENTARY_EU_PORTAL_USERNAME),
                    data.get(CONF_SUPPLEMENTARY_EU_PORTAL_PASSWORD),
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "VW Group Connect: supplementary portal arming failed (%s)"
                    " — primary channel unaffected.", type(err).__name__,
                )

        # ── v2.19.0: TIBBER supplementary (OAuth2, read-only gap-fill) ──────
        arm_tibber = getattr(client, "arm_supplementary_tibber", None)
        if data.get(CONF_SUPPLEMENTARY_TIBBER) and arm_tibber is not None:
            try:
                armed = bool(
                    await arm_tibber(data.get(CONF_SUPPLEMENTARY_TIBBER_TOKENS))
                )
                if armed:
                    # the OAuth2 refresh token rotates in place — persist it back
                    # to entry.data so a restart never replays a consumed token.
                    src = getattr(client, "_supplementary_tibber", None)
                    if src is not None:
                        src.on_tokens_changed = self._persist_tibber_tokens
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "VW Group Connect: supplementary Tibber arming failed (%s)"
                    " — primary channel unaffected.", type(err).__name__,
                )

        # ── Škoda OFFICIAL public API — FAILOVER-ONLY (opt-in) ──────────────
        # Rate-limited (20 req/hour/key), so it is NOT a continuous-merge
        # supplementary channel: it is read ONLY when the primary mysmob channel
        # hard-fails (see _revive_after_hard_failure). Arming just hands the
        # client the key; get_status(vin) is called per-VIN on failover.
        from .const import (  # noqa: PLC0415
            CONF_SKODA_OFFICIAL_API_KEY,
            CONF_SKODA_OFFICIAL_KEYS,
        )
        arm_official = getattr(client, "arm_supplementary_official", None)
        single_key = data.get(CONF_SKODA_OFFICIAL_API_KEY) or ""
        key_map = data.get(CONF_SKODA_OFFICIAL_KEYS) or {}
        by_vin = {
            str(vin).upper(): (rec.get("key") or "")
            for vin, rec in key_map.items()
            if isinstance(rec, dict) and rec.get("key")
        }
        if (single_key or by_vin) and arm_official is not None:
            try:
                arm_official(api_key=single_key, keys_by_vin=by_vin or None)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "VW Group Connect: Škoda official-API failover arming failed"
                    " (%s) — primary channel unaffected.", type(err).__name__,
                )

        # ── b12: MBB COMMAND channel (commands on a read-only primary) ──────
        arm_cmd = getattr(client, "arm_mbb_command_channel", None)
        if data.get(CONF_MBB_COMMAND_CHANNEL) and arm_cmd is not None:
            from .cariad.models import TokenSet  # noqa: PLC0415
            from .const import (  # noqa: PLC0415
                CONF_MBB_COMMAND_CLIENT_ID,
                CONF_MBB_COMMAND_TOKENS,
                CONF_MBB_VINS,
            )
            tok = data.get(CONF_MBB_COMMAND_TOKENS) or {}
            cmd_tokens = TokenSet(
                access_token=str(tok.get("access_token", "")),
                refresh_token=str(tok.get("refresh_token", "")),
                id_token=str(tok.get("id_token", "")),
                expires_at=float(tok.get("expires_at", 0.0) or 0.0),
                strategy="mbb",
            )
            vins = data.get(CONF_MBB_VINS) or []
            if isinstance(vins, str):
                vins = [
                    v.strip().upper()
                    for v in vins.replace(",", " ").split() if v.strip()
                ]
            try:
                armed = bool(await arm_cmd(
                    cmd_tokens,
                    data.get(CONF_MBB_COMMAND_CLIENT_ID, ""),
                    list(vins),
                    # v2.17.x (#666) — options-first so an S-PIN added later via
                    # Options (lands in entry.options) is captured at arm time,
                    # not just one set in the initial config data.
                    self._spin_from_entry(),
                ))
                if armed:
                    # persist the rotated MBB bearer (durable refresh survives
                    # restarts) — separate slot from the primary's tokens.
                    cmd = getattr(client, "_mbb_command", None)
                    if cmd is not None:
                        cmd.on_tokens_changed = self._persist_mbb_command_tokens
                    # v2.20.0 — warm the per-VIN operationList so command
                    # entities gate on real grants at first spawn (never
                    # invent). Fail-soft; retried each refresh.
                    await self._refresh_mbb_command_capabilities()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "VW Group Connect: MBB command channel arming failed (%s)"
                    " — reads unaffected.", type(err).__name__,
                )

        # ── b15: MBB COMMAND FALLBACK (two-way device-grant primary, e.g. Audi) ─
        # Same durable-MBB bearer + storage as the channel above, but armed as a
        # FALLBACK (fallback_only=True → _mbb_fallback slot): the BFF stays the
        # command primary and MBB is used ONLY by the _cariad_cmd BFF-refusal
        # retry. Keeps a two-way Audi commandable if VW ever revokes its
        # device-grant (Škoda precedent 2026-08). No operationList warm-up here on
        # purpose — the fallback must NOT change command-entity visibility (that
        # stays on the BFF capability gate); the retry gates itself.
        if data.get(CONF_MBB_COMMAND_FALLBACK) and arm_cmd is not None:
            from .cariad.models import TokenSet  # noqa: PLC0415
            from .const import (  # noqa: PLC0415
                CONF_MBB_COMMAND_CLIENT_ID,
                CONF_MBB_COMMAND_TOKENS,
                CONF_MBB_VINS,
            )
            tok = data.get(CONF_MBB_COMMAND_TOKENS) or {}
            fb_tokens = TokenSet(
                access_token=str(tok.get("access_token", "")),
                refresh_token=str(tok.get("refresh_token", "")),
                id_token=str(tok.get("id_token", "")),
                expires_at=float(tok.get("expires_at", 0.0) or 0.0),
                strategy="mbb",
            )
            vins = data.get(CONF_MBB_VINS) or []
            if isinstance(vins, str):
                vins = [
                    v.strip().upper()
                    for v in vins.replace(",", " ").split() if v.strip()
                ]
            try:
                armed = bool(await arm_cmd(
                    fb_tokens,
                    data.get(CONF_MBB_COMMAND_CLIENT_ID, ""),
                    list(vins),
                    self._spin_from_entry(),
                    fallback_only=True,
                ))
                if armed:
                    # persist the rotated MBB bearer (durable refresh survives
                    # restarts) — shares the command-token slot with the channel.
                    fb = getattr(client, "_mbb_fallback", None)
                    if fb is not None:
                        fb.on_tokens_changed = self._persist_mbb_command_tokens
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "VW Group Connect: MBB command fallback arming failed (%s)"
                    " — BFF commands unaffected.", type(err).__name__,
                )

    def _self_update_entry(
        self, *, data: Any | None = None, options: Any | None = None
    ) -> None:
        """See the module-level ``_self_update_entry``."""
        _self_update_entry(self, data=data, options=options)

    async def _persist_mbb_command_tokens(self, tokens: Any) -> None:
        """b12 — write the MBB command channel's rotated bearer back to
        entry.data[CONF_MBB_COMMAND_TOKENS] so the durable refresh survives a
        restart. Separate from the primary's token storage. Fail-soft."""
        from .const import CONF_MBB_COMMAND_TOKENS  # noqa: PLC0415
        try:
            _self_update_entry(
                self,
                data={
                    **self.entry.data,
                    CONF_MBB_COMMAND_TOKENS: {
                        "access_token": tokens.access_token,
                        "refresh_token": tokens.refresh_token,
                        "id_token": tokens.id_token,
                        "expires_at": tokens.expires_at,
                        "strategy": "mbb",
                    },
                },
            )
        except Exception:  # noqa: BLE001
            pass

    async def _persist_tibber_tokens(self, tokens: Any) -> None:
        """v2.19.0 — write the Tibber channel's rotated OAuth2 bundle back to
        entry.data[CONF_SUPPLEMENTARY_TIBBER_TOKENS] so the durable refresh
        survives a restart. Fail-soft. The bundle is never logged."""
        from .const import CONF_SUPPLEMENTARY_TIBBER_TOKENS  # noqa: PLC0415
        if not isinstance(tokens, dict):
            return
        try:
            _self_update_entry(
                self,
                data={
                    **self.entry.data,
                    CONF_SUPPLEMENTARY_TIBBER_TOKENS: {
                        "access_token": tokens.get("access_token", ""),
                        "refresh_token": tokens.get("refresh_token", ""),
                        "client_id": tokens.get("client_id", ""),
                        "client_secret": tokens.get("client_secret", ""),
                    },
                },
            )
        except Exception:  # noqa: BLE001
            pass

    async def _async_setup_drivepulse_hold(self) -> None:
        """Load the opt-in held push source, if a car is linked. Does not listen yet.

        Must run before the first read: a restored snapshot has its held values
        stripped (see ``async_setup``), and the hold is what puts a still-fresh
        one back on the first read that brings data. Without a link this does
        nothing at all, so an entry that never opted in is untouched. Fail-soft:
        a problem here costs the supplementary values, never the setup.

        Loading and listening are two steps on purpose, see
        ``_start_drivepulse_hold``.
        """
        from .const import CONF_DRIVEPULSE_LINKS, DRIVEPULSE_HOLD_S  # noqa: PLC0415

        await self._async_stop_drivepulse_hold()
        links = (self.entry.data or {}).get(CONF_DRIVEPULSE_LINKS)
        if not isinstance(links, dict) or not links:
            return
        try:
            from .held_push import DrivePulseHold  # noqa: PLC0415

            hold = DrivePulseHold(
                self.hass, self.entry.entry_id, links, DRIVEPULSE_HOLD_S
            )
            await hold.async_load()
            self._drivepulse_hold: Any = hold
        except Exception as err:  # noqa: BLE001
            self._drivepulse_hold = None
            _LOGGER.debug(
                "held push source setup skipped (%s)", type(err).__name__
            )

    def _start_drivepulse_hold(self) -> None:
        """Start listening for trip events. Called only once setup has succeeded.

        A setup that fails is retried by Home Assistant with a NEW coordinator,
        and the failed one is never shut down. A listener registered before the
        outcome is known would stay behind, one more per retry, all of them
        writing the same store. A hold that was only loaded holds nothing open.
        """
        hold = getattr(self, "_drivepulse_hold", None)
        if hold is None:
            return
        try:
            hold.async_start()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "held push source could not start listening (%s)",
                type(err).__name__,
            )

    async def _async_stop_drivepulse_hold(self) -> None:
        """Stop the held push source and write what is still waiting.

        Used on shutdown, on reload and before a re-setup. Never raises.

        When the link is gone by now (removing it reloads the entry, which
        lands here) the readings are discarded instead and the store file is
        deleted, so unlinking leaves nothing of the foreign device behind.
        """
        from .const import CONF_DRIVEPULSE_LINKS  # noqa: PLC0415

        hold = getattr(self, "_drivepulse_hold", None)
        self._drivepulse_hold = None
        if hold is None:
            return
        try:
            if (self.entry.data or {}).get(CONF_DRIVEPULSE_LINKS):
                await hold.async_stop()
            else:
                await hold.async_discard()
        except Exception:  # noqa: BLE001 - teardown must not raise
            pass

    def _drop_stale_held_in_place(self, vin: str) -> None:
        """Apply ``_without_stale_held`` to the snapshot on record for *vin*.

        For the paths that leave ``self.vehicles[vin]`` untouched and publish
        it again as it is (a refresh that failed or brought no data).
        """
        current = (getattr(self, "vehicles", None) or {}).get(vin)
        if not isinstance(current, dict):
            return
        cleaned = self._without_stale_held(vin, current)
        if cleaned is not current:
            with self._vehicles_lock:
                self.vehicles[vin] = cleaned

    def _held_supplier(self, vin: str) -> "tuple[str, Any] | None":
        """The held push supplier for *vin*, or ``None`` when nothing fresh is held.

        Returns ``None`` far more often than not, on purpose: the supplier is
        only offered while a linked device's reading is inside the hold time,
        so the merge of an unlinked car, or of a linked one whose dongle has
        been silent, is the merge it always was.

        The drivetrain flags come from the snapshot already on record, never
        from the held reading itself: a generic dongle cannot tell which energy
        store a level belongs to, so fuel is only passed on to a car already
        known to burn it and state of charge only to one known to have a pack.
        """
        hold = getattr(self, "_drivepulse_hold", None)
        if hold is None:
            return None
        try:
            if not hold.has_fresh(vin):
                return None
        except Exception:  # noqa: BLE001
            return None
        # Imported before the coroutine exists: an import that failed after it
        # was created would leave a coroutine nobody awaits.
        from .cariad._drivepulse_source import CHANNEL  # noqa: PLC0415

        current = (getattr(self, "vehicles", None) or {}).get(vin) or {}
        has_battery = bool(current.get("has_battery"))
        has_combustion = bool(current.get("has_combustion"))

        async def _read() -> VehicleData | None:
            try:
                held: VehicleData | None = hold.vehicle_data(
                    vin, has_battery=has_battery, has_combustion=has_combustion
                )
            except Exception:  # noqa: BLE001 - never sink the poll
                return None
            return held

        return (CHANNEL, _read())

    def _without_stale_held(
        self, vin: str, snapshot: dict[str, Any]
    ) -> dict[str, Any]:
        """Drop held push values from a snapshot about to be shown again.

        The paths that re-publish the last snapshot (a failed or empty poll) do
        not run ``reconcile``, so nothing there would ever remove a held value.
        While the hold still has a fresh reading for this car the value stays,
        like every other "old but visible" one; once the hold time is over or
        the link is gone it must not linger for as long as the outage lasts.
        Returns the very same object when there is nothing to drop.
        """
        hold = getattr(self, "_drivepulse_hold", None)
        if hold is not None:
            try:
                if hold.has_fresh(vin):
                    return snapshot
            except Exception:  # noqa: BLE001
                pass
        from .cariad.vehicle_cache import strip_held  # noqa: PLC0415

        return strip_held(snapshot)

    async def _merge_supplementary(self, vin: str, primary: VehicleData) -> VehicleData:
        """v2.15.0b1 (C1) — union armed supplementary read-only channels onto
        the primary snapshot. No-op (returns ``primary`` unchanged) when no
        supplementary channel is armed, so single-channel polling is untouched.
        Fail-soft: any merge error keeps the primary — a read-only fallback must
        never sink the poll, and command routing is never touched."""
        from .cariad._channel_merge import annotate_provenance  # noqa: PLC0415

        # #2284 — a snapshot the Škoda official API served keeps that channel's
        # name: the failover after a failed primary read, and the "official_only"
        # read in SkodaClient.get_status. Labelled as the primary, its values
        # were booked to the channel that had just failed (or, in "official_only",
        # to the portal or mysmob channel that was not read at all), and
        # _merge_official_live asked the official API a second time this poll.
        origin = (
            "skoda_official"
            if getattr(primary, "source_channel", None) == "skoda_official"
            else self._primary_channel_name()
        )
        client = self._cariad_client
        readers = getattr(client, "supplementary_readers", None)
        suppliers = list(readers(vin)) if readers is not None else []
        # Opt-in held push source (a linked DrivePulse device). Appended LAST,
        # so it is the lowest source, and only when a fresh reading is actually
        # held for this car. That also covers a client that has no
        # supplementary readers of its own.
        # Looked up with getattr because the tests bind this method to minimal
        # stubs that carry only what the merge used before.
        held_reader = getattr(self, "_held_supplier", None)
        held_supplier = held_reader(vin) if held_reader is not None else None
        # True when the held source is the ONLY supplementary channel this poll.
        only_held = held_supplier is not None and not suppliers
        if held_supplier is not None:
            suppliers.append(held_supplier)
        if not suppliers:
            # A held source that has stopped supplying would otherwise leave its
            # last diagnostics label standing: the sweep that clears those lives
            # in gather_and_merge, which this branch never reaches. A stale "ok"
            # for a source that is no longer asked is worse than no label.
            _outcomes = getattr(client, "probe_outcomes", None)
            if isinstance(_outcomes, dict):
                for _tok in _HELD_PUSH_SOURCES:
                    _outcomes.pop(f"channel:{_tok}", None)
            # v2.18.0 (B2) — no supplementary channel to union, but the reading
            # still has an origin. Record it so a single-channel car can name
            # its source like everyone else; nothing else about the snapshot is
            # touched.
            return annotate_provenance(origin, primary)
        from .cariad._channel_merge import gather_and_merge  # noqa: PLC0415
        try:
            merged = await gather_and_merge(
                origin, primary, suppliers,
                preferred=self._read_priority_channel(vin),
                # #1827 — hand the client's probe sink along so a supplementary
                # channel dropping out shows up in the diagnostics instead of
                # only in a DEBUG line. Same sink the per-read outcomes use, so
                # the download gains ``channel:<name>`` entries beside them.
                outcomes=getattr(self._cariad_client, "probe_outcomes", None),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "C1 supplementary merge failed for %s — keeping primary: %s",
                mask_vin(vin), type(err).__name__,
            )
            if held_supplier is not None:
                # If the failure came before the gather, nobody awaited the
                # held reader; close it so it does not surface as a warning.
                try:
                    held_supplier[1].close()
                except Exception:  # noqa: BLE001
                    pass
            # Still attribute what we did get — losing provenance exactly when
            # a channel misbehaves is when it's most worth having.
            return annotate_provenance(origin, primary)
        # v4.7.10 (#465, toglo) — when every supplier failed or returned nothing,
        # gather_and_merge hands back the bare primary with no provenance, and the
        # rare all-default merge leaves source_channel None too. A healthy cycle
        # (no-suppliers branch above, or a contributing merge) always names an
        # origin, so leaving it None here flip-flopped the per-source/Datenquelle
        # sensor between polls. Attribute it to the primary channel like every
        # other single-channel reading.
        if getattr(merged, "source_channel", None) is None:
            merged = annotate_provenance(origin, merged)
        if getattr(primary, "no_data", False) and merged is not primary:
            # The primary brought nothing and the held source is the only one
            # that did. A dongle reading is not a contact with the car, so it
            # never stands in for a read that failed: the poll stays the empty
            # one it was. This also covers a car seen for the first time, where
            # the caller has no last snapshot to fall back to and would take
            # the merged result as a success. A gap-fill-only source (Tibber)
            # is not a contact with the car either: it hands over its last
            # known values, which can be days old on a parked car.
            _toks = [
                t for t in str(getattr(merged, "source_channel", "") or "").split("+")
                if t
            ]
            if _toks and all(never_counts_as_live(t) for t in _toks):
                merged = annotate_provenance(self._primary_channel_name(), primary)
        if only_held and merged is not primary:
            # The held source was the only other channel. A car without a
            # supplementary channel keeps the drivetrain flags its client set:
            # the no-suppliers branch above never re-derives them. Going
            # through the merge does, and a linked dongle must not be the
            # reason a car is classified differently, so the primary's flags
            # go back on. Linking then classifies exactly as not linking does.
            for _flag in (
                "has_battery", "has_combustion", "is_electric", "is_hybrid",
            ):
                setattr(merged, _flag, getattr(primary, _flag))
        # #966 — the suppliers just ran a vw.de read, which may have silently
        # refreshed the session and rotated its cookie jar. Persist the rotated
        # cookies now, after EVERY supplementary read, not only at arm and once at
        # the end of the poll loop. The setup-time "immediate full read" rotates
        # the SSO cookie ~3.5 s after arming on a path the post-loop persist never
        # reaches, so the entry kept the pre-refresh snapshot and the next restart
        # replayed a superseded SSO cookie -> "SSO session expired" (Arno-MA-73's
        # v3.2.3 repro). OUTSIDE the merge try + fail-soft so a persistence hiccup
        # can never discard the merged result; idempotent equality guard no-ops
        # unless the jar actually moved.
        try:
            self._persist_supplementary_cookies()
        except Exception:  # noqa: BLE001
            pass
        return merged

    async def _revive_from_supplementary(
        self, vin: str, empty_primary: VehicleData
    ) -> VehicleData | None:
        """v2.16.2 (rafaelhutter v0.5.20 parity — GAP 2.1) — when the PRIMARY
        channel returned ``no_data`` (e.g. EU Data Act portal outage), try to
        keep the entry live from a SUPPLEMENTARY read-only channel (e.g. vw.de
        authproxy) instead of dropping straight to stale-cache.

        Runs the same C1 gap-fill merge as :meth:`_merge_supplementary` but over
        the *empty* primary, then returns the merged snapshot ONLY if a
        supplementary channel actually contributed live data. In that case the
        stale ``no_data`` flag is cleared so the merged result flows through the
        normal success path. Returns ``None`` when no supplementary channel is
        armed or all of them failed/were empty — the caller then keeps the
        previous good data visible exactly as before.

        This does NOT alter source-priority in the healthy case: it only fires
        when the primary carries nothing, so it is pure gap-fill with no channel
        outranked. Single-channel entries have no suppliers → returns ``None`` →
        behaviour is byte-for-byte unchanged. Fail-soft: any error → ``None``.
        """
        try:
            merged = await self._merge_supplementary(vin, empty_primary)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "GAP-2.1 supplementary revive failed for %s: %s",
                mask_vin(vin), type(err).__name__,
            )
            return None
        # A supplementary channel contributed IFF the merge added a
        # provenance contributor beyond the (empty) primary. The empty
        # primary is never a contributor (all fields at construction
        # default), so any non-None source_channel means live data arrived.
        if merged is empty_primary or not getattr(merged, "source_channel", None):
            return None
        # A held push source alone never revives a poll. Its reading is a
        # relayed dongle value that can be days old, not a contact with the
        # car: counted as "live data arrived" it would reset the failure
        # counter and the last-good time on every poll, and a dead read path
        # would look healthy for as long as the hold time lasts. When a real
        # supplementary channel revived the poll, the held values ride along.
        # The same holds for a gap-fill-only source (Tibber): it always answers
        # with its last known values, so a dead read path would look healthy
        # for as long as Tibber is reachable.
        if all(
            never_counts_as_live(tok)
            for tok in str(merged.source_channel).split("+") if tok
        ):
            return None
        # Live supplementary data arrived — this is no longer a no-data poll.
        merged.no_data = False
        _LOGGER.debug(
            "GAP-2.1 %s: primary no_data but supplementary channel(s) %s "
            "served live data — keeping entry live.",
            mask_vin(vin), merged.source_channel,
        )
        return merged

    async def _enumerate_via_eu_data_act_fallback(self) -> list[str]:
        """#1222 setup fail-soft — when the PRIMARY sign-in is dead UPSTREAM (VW
        disabled the login that renews the token, 2026-08-18), keep the whole
        entry alive by enumerating VINs from the EU Data Act portal, which serves
        reads independently of that sign-in. The per-VIN reads then resume through
        the poll loop's supplementary revive on the first tick.

        Returns ``[]`` when no EU Data Act channel is configured or it cannot
        enumerate — the caller then keeps the ORIGINAL ``invalid_credentials``
        behaviour, so entries WITHOUT an EU Data Act channel are byte-for-byte
        unchanged (strict no-op). Fail-soft: any error → ``[]``.
        """
        client = self._cariad_client
        portal = (getattr(client, "_supplementary_eu_portal", None)
                  or getattr(client, "_eu_portal", None))
        if portal is None:
            # Primary auth may have raised before _arm_supplementary_channels
            # ran, so the portal is not armed yet — arm it now (fail-soft).
            try:
                await self._arm_supplementary_channels()
            except Exception:  # noqa: BLE001
                pass
            portal = getattr(client, "_supplementary_eu_portal", None)
        if portal is None or not hasattr(portal, "list_vehicle_vins"):
            return []
        try:
            vins = await portal.list_vehicle_vins()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("#1222 EU Data Act enumeration fallback failed: %s", type(err).__name__)
            return []
        if vins:
            _LOGGER.warning(
                "VW Group Connect: primary sign-in is dead upstream, but the EU "
                "Data Act portal still serves %d vehicle(s) — keeping the entry "
                "live on EU Data Act and flagging the dead channel for re-auth.",
                len(vins),
            )
        return list(vins or [])

    async def _revive_after_hard_failure(self, vin: str) -> "VehicleData | None":
        """v4.0.0 — when the PRIMARY ``get_status()`` RAISED (a *hard* failure —
        e.g. the two-way CARIAD-BFF read hit an auth / 5xx / network error), fall
        back to the read-only supplementary channels so the entry resumes on EU
        Data Act / vw.de **immediately** instead of freezing on last-known data.

        This closes the asymmetry the soft-empty path already handled: a bare
        ``no_data`` primary revives via :meth:`_revive_from_supplementary`, but an
        exception used to skip straight to stale-cache. It is exactly the
        "two-way fails/drops → EU Data Act immediately resumes" behaviour: the
        healthy case is untouched (BFF stays authoritative — this only runs when
        the BFF read raised), and single-channel entries have no suppliers so it
        is a no-op. Fail-soft: any error → ``None`` and the caller keeps
        last-known-good exactly as before.
        """
        client = self._cariad_client
        # 1) read-only supplementary channels (EU Data Act / vw.de), if any armed.
        readers = getattr(client, "supplementary_readers", None)
        if readers is not None and readers(vin):
            try:
                revived = await self._revive_from_supplementary(
                    vin, VehicleData(vin=vin)
                )
                if revived is not None:
                    return revived
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "hard-failure supplementary revive failed for %s: %s",
                    mask_vin(vin), type(err).__name__,
                )
        # 2) Škoda OFFICIAL public API, the last resort.
        return await self._revive_from_official(vin)

    async def _revive_from_official(self, vin: str) -> "VehicleData | None":
        """Read the Škoda official public API when the primary read failed (an
        error) or brought no data, and no supplementary channel had the car.

        Rate-limited to 20 req/hour/key, so it is read here only after the
        primary failed, plus on a healthy cycle in the merge modes
        (``_merge_official_live``). Brand-isolated: the method exists only on the
        Škoda client, so getattr → None for every other brand. Not in
        ``mysmob_only``, and not in ``official_only``, where ``get_status``
        already asked the official API first in the same poll.

        #2284 (@EosReborn) — the no-data case is new. When the mysmob login
        fails and the entry falls back to the EU Data Act portal, a portal
        without a data request answers every poll with no data. That is not an
        error, so the official key the entry still holds was never read and the
        car froze for days while the key itself worked.

        The snapshot is tagged ``skoda_official``: the fields come from that
        channel, and the connectivity status counts them under its name.
        """
        client = self._cariad_client
        official = getattr(client, "official_failover_read", None)
        # Not in "official_only" either: there get_status already asked the
        # official API first in this poll, and a second request seconds later
        # (after a rejected key, say) only spends the budget again.
        if official is None or self._skoda_official_mode() in (
            "mysmob_only", "official_only",
        ):
            return None
        try:
            off_data: VehicleData | None = await official(vin)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "official-API failover read failed for %s: %s",
                mask_vin(vin), type(err).__name__,
            )
            return None
        if off_data is None:
            return None
        from .cariad._channel_merge import annotate_provenance  # noqa: PLC0415

        off_data = annotate_provenance("skoda_official", off_data)
        off_data.no_data = False
        _LOGGER.info(
            "VW Group Connect: %s — primary read failed or brought no data, "
            "served from the official Škoda API (failover).", mask_vin(vin),
        )
        return off_data

    async def _merge_official_live(
        self, vin: str, enriched: dict[str, Any]
    ) -> None:
        """ACTIVE Škoda-official live read on a HEALTHY cycle: query the official
        manufacturer public API and merge its readings into the just-built primary
        payload as an authoritative live source (not merely a failover). Runs before
        _compute_channel_status so the connectivity map reflects the contribution.

        - Brand-isolated: official_live_read exists only on the Škoda client, so this
          is a no-op for every other brand (getattr → None).
        - Rate-safe: the 20/hour/key budget guard lives inside official_live_read,
          which self-skips at quota; fail-soft, so an official hiccup never sinks the
          poll.
        - Official wins for the fields it actually populated. asdict() emits every
          declared field including untouched False/0/"" defaults, which would clobber
          a real primary value — so a field is merged only when it differs from a
          fresh VehicleData baseline (i.e. the official parse genuinely set it).
        - last_seen_at is gap-filled only, never overwritten, so the vehicle's
          "last seen" can't jump backwards to an older official capture timestamp.
        """
        client = self._cariad_client
        read = getattr(client, "official_live_read", None)
        if read is None:
            return
        # #2284 — a payload the official failover served this poll (alone, or
        # merged with a supplementary channel) needs no second request against
        # the 20/hour budget.
        if "skoda_official" in str(enriched.get("source_channel") or "").split("+"):
            return
        try:
            off = await read(vin)
        except Exception as exc:  # noqa: BLE001
            # class-only — official_live_read hits the VIN-path API with the
            # X-API-Key; a raw aiohttp error re-leaks the VIN-URL the mask hides.
            _LOGGER.debug(
                "official live-read raised for %s (%s)",
                mask_vin(vin), type(exc).__name__,
            )
            return
        if off is None:
            return
        try:
            od = off.to_dict()
            base = VehicleData(vin=vin).to_dict()
        except Exception:  # noqa: BLE001
            return
        if not isinstance(od, dict) or not isinstance(base, dict):
            return
        field_sources = enriched.get("field_sources")
        if not isinstance(field_sources, dict):
            field_sources = {}
            enriched["field_sources"] = field_sources
        # b7 (grounded audit P1-4) — the official read is rate-limited/cached (20/h),
        # so it can carry a STALER value than the just-reconciled primary. The primary
        # poll was already monotonic-guarded by reconcile(), but this overlay runs
        # AFTER reconcile and raw-overwrote every differing field — so a lower cached
        # odometer jumped the km sensor backwards and persisted. Never let the official
        # overlay regress a physically-monotonic field; reuse the same field set the
        # rest of the pipeline enforces (reconcile / _channel_merge exclusion).
        from .cariad.vehicle_cache import (  # noqa: PLC0415
            MONOTONIC_INCREASING_FIELDS,
        )
        merged = 0
        for key, val in od.items():
            if key in ("vin", "field_sources", "source_channel"):
                continue
            if val is None or val == base.get(key):
                continue
            if isinstance(val, (str, list, dict)) and not val:
                continue
            if key == "last_seen_at":
                # advance-only: skip if the primary already carries a timestamp.
                if enriched.get(key):
                    continue
            if key in MONOTONIC_INCREASING_FIELDS:
                # never regress a monotonic field (e.g. odometer_km): a staler cached
                # official reading must not overwrite a fresher, higher primary value.
                # Gap-fill (existing None) and advance (>=) are fine; a decrease is not.
                existing = enriched.get(key)
                if (
                    isinstance(existing, (int, float))
                    and isinstance(val, (int, float))
                    and val < existing
                ):
                    continue
            if is_held_source(field_sources.get(key)):
                # The official value replaces a held push reading, so that
                # reading's capture stamp goes with it. Left behind under a
                # field the official channel now owns, the stale-data verdict
                # would date an official value by a phone's clock. The held
                # source's name leaves ``source_channel`` too once this was
                # its last field: nothing later would take it out, because
                # every cleanup looks for a field it still owns.
                _release_held(enriched, [key])
            enriched[key] = val
            field_sources[key] = "skoda_official"
            _clear_carried_marker(enriched, key)
            merged += 1
        if merged:
            _LOGGER.debug(
                "official live-source merged %d field(s) for %s",
                merged, mask_vin(vin),
            )

    async def _setup_initial_reads(
        self, vins: list[str]
    ) -> list[tuple[str, dict[str, Any] | None, bool, bool]]:
        """Fetch + merge + enrich the first status of every VIN during setup.

        Returns ``(vin, data, failed, no_data)`` per VIN for the reconcile pass
        in ``async_setup``. Not used for a companion entry (#968 companion
        startup): its first read runs in the background poll loop instead.
        """
        self._push_official_mode()  # #1286 — official_only routing before read
        # #1973: Škoda only. Load the garage document BEFORE the first read, so
        # the client's capability gate (battery-health on a petrol car) already
        # applies to it instead of paying a full 5xx retry ladder at every start.
        # 24 h cache + failure stamp: the fetches in _bg_finish and _enrich hit
        # it, so no request is added. A failed fetch leaves the list unknown and
        # battery-health is still tried once (permissive by design).
        if str(self.entry.data.get(CONF_BRAND, "")).lower() == "skoda":
            await asyncio.gather(
                *[self.refresh_capabilities(vin) for vin in vins],
                return_exceptions=True,
            )
        results = await asyncio.gather(
            *[self._cariad_client.get_status(vin) for vin in vins],
            return_exceptions=True,
        )

        # v2.18.0 (A1) — merge + enrich BEFORE taking the lock, then only
        # assign while holding it.
        #
        # Two reasons. (1) This path never merged at all: the poll loop
        # unions the armed supplementary channels onto the primary, this
        # one stored the raw primary, so the first snapshot after every
        # setup/restart was primary-only and supplementary fields stayed
        # blank until the first poll tick. (2) ``_vehicles_lock`` is a
        # threading.Lock, and awaiting while holding one parks the whole
        # event loop for any other task that tries to acquire it — the
        # merge does network I/O, so it must not run inside.
        prepared: list[tuple[str, dict[str, Any] | None, bool, bool]] = []
        for vin, result in zip(vins, results):
            if isinstance(result, Exception):
                # class + plain status only — a raw aiohttp error's str()
                # carries the VIN-path URL; APIError is already redacted.
                _rstatus = getattr(result, "status", None)
                _LOGGER.warning(
                    "Could not fetch status for %s: %s%s",
                    mask_vin(vin), type(result).__name__,
                    f" (HTTP {_rstatus})" if _rstatus else "",
                )
                prepared.append((vin, None, True, False))
                continue
            if isinstance(result, VehicleData):
                merged = await self._merge_supplementary(vin, result)
                # #2284: Give a configured Škoda fallback the same chance as
                # on a regular poll before retaining an old snapshot at setup.
                # The shared helper keeps the mode, quota and no-double-read rules.
                if merged.no_data:
                    revived = await self._revive_from_official(vin)
                    if revived is not None:
                        merged = revived
                data = merged.to_dict()
                data["_client"] = self._cariad_client
                prepared.append((
                    vin,
                    await self._enrich(data),
                    False,
                    bool(getattr(merged, "no_data", False)),
                ))
        return prepared

    def _seed_companion_placeholders(self, vins: list[str]) -> None:
        """#968 companion startup — give every companion VIN a vehicle dict by
        the time setup returns, without reading the phone.

        A restored last-known-good snapshot is left untouched. On a first-ever
        setup (no cache) a bare placeholder carrying only the VIN is seeded so
        setup does not raise NotReady; data-gated entities simply spawn on the
        first poll. ``vehicle_success`` is deliberately not set: nothing was read.
        """
        with self._vehicles_lock:
            for vin in vins:
                if not self.vehicles.get(vin):
                    self.vehicles[vin] = {
                        "vin": vin,
                        "_client": self._cariad_client,
                        "_poll_failed": False,
                    }

    async def _poll_loop(self, first_immediate: bool = False) -> None:
        """Background polling loop — runs independently of HA scheduler.

        Re-reads scan_interval from entry.options on every iteration so that
        Options-Flow changes take effect without a full integration reload.

        Nightly reduction (22:00–05:00): doubles the polling interval to reduce
        API calls and avoid rate limits during low-activity hours.

        #968 companion startup — ``first_immediate`` skips the sleep before the
        first iteration only (companion entries, whose setup read is deferred).
        """
        self._bind_companion_poll_to_entry()
        while self._started:
            # Re-read interval every iteration — picks up Options-Flow changes live
            interval_s = max(
                int(
                    self.entry.options.get(CONF_SCAN_INTERVAL)
                    or self.entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
                ) * 60,
                _CC_MIN_INTERVAL_S,
            )
            # Nightly reduction: double interval between 22:00 and 05:00 to cut
            # overnight cloud API calls. The local ADB companion channel has no
            # cloud quota, so the doubling only earns its keep there when its
            # wake/sleep opt-in is on (a slower night cadence then also halves
            # overnight phone-screen wakes). With a dedicated always-awake
            # companion phone it just stales the local data, so skip it (#1552).
            hour = datetime.now().hour
            nightly = hour >= 22 or hour < 5
            if nightly and not self._companion_skips_nightly_reduction():
                interval_s = interval_s * 2
                _LOGGER.debug("Nightly reduction active — interval doubled to %ds", interval_s)
            # Drop-anchored scheduling for EU-DA portal entries (daytime only, so
            # the nightly power-saving cadence is untouched): align the next poll
            # to when the portal's next ~15-min snapshot should land, and retry
            # fast when one is overdue. Bounded to [floor, interval]; a non-portal
            # entry (no connector) or a car we've never captured falls straight
            # through to the fixed interval.
            _portal = getattr(self._cariad_client, "_eu_portal", None) or getattr(
                self._cariad_client, "_supplementary_eu_portal", None
            )
            _cap_anchor = getattr(self, "_newest_capture_at", None)
            # #1850 — count consecutive overdue polls, so the fast retry gets a
            # budget instead of pinning the cadence at the floor for as long as
            # the feed stays down. A capture time we have not decided against
            # before means a drop landed: alignment is working, start over.
            _decision_now = datetime.now(tz=timezone.utc)
            # getattr with defaults, like `_newest_capture_at` above and the
            # rest of this loop: several tests drive the loop body on a
            # coordinator that never ran __init__, and an unconditional
            # attribute read here raises AttributeError for them. The previous
            # revision of this block happened to survive that only because its
            # `and` short-circuited before touching the attribute.
            self._drop_anchor_high_water = getattr(
                self, "_drop_anchor_high_water", None)
            self._drop_overdue_streak = getattr(self, "_drop_overdue_streak", 0)
            _streak_before = self._drop_overdue_streak
            _mark_before = self._drop_anchor_high_water
            # #1850 — only count, and only speak, where the drop-retry is
            # actually in play. The same two conditions the scheduling gate
            # below uses, because a budget spent on polls that never used the
            # retry is not a budget, and a stand-down message about a retry
            # that never ran is not information.
            if not nightly and _portal is not None:
                if _drop_anchor_advanced(self._drop_anchor_high_water, _cap_anchor):
                    self._drop_overdue_streak = 0
                    # Move the mark with the drop that just refilled the budget.
                    # Without this line the mark stays at its restored value (or
                    # at None on a new entry), every poll reads "advanced", the
                    # streak resets every time, and #1850 is back in full.
                    self._drop_anchor_high_water = _cap_anchor
                elif _drop_overdue(interval_s, _cap_anchor, _decision_now):
                    self._drop_overdue_streak += 1
                    if self._drop_overdue_streak == _DROP_RETRY_MAX_STREAK:
                        _LOGGER.debug(
                            "EU Data Act portal: %d polls with no fresh snapshot — "
                            "standing down from the %ds drop-retry to the configured "
                            "%ds until one lands (#1850)",
                            self._drop_overdue_streak, _DROP_RETRY_S, interval_s,
                        )
            # #1850 (second round) — persist on every change, not only when a
            # poll brought fresh vehicle data. The STREAK is the half that
            # actually holds the budget down: with only the mark persisted, a
            # restart restores a streak of 0 and the three fast polls happen
            # anyway. Reuses the existing debounced vehicle-cache store (one
            # write per 30 s at most, and polls are at least 180 s apart), so
            # this adds no store and no timer of its own.
            if (self._drop_overdue_streak != _streak_before
                    or self._drop_anchor_high_water != _mark_before):
                try:
                    self._save_vehicle_cache()
                except Exception:  # noqa: BLE001 — scheduling must not fail a poll
                    pass
            # #1850 (@indigomejor) — the streak block above counts and LOGS a
            # stand-down from the drop-retry on entries where the drop-retry
            # never ran: it sits before this gate, so a portal-less entry (and
            # any entry at night) emitted "N polls with no fresh snapshot —
            # standing down from the 60s drop-retry" while the gate below took
            # the else branch and used the plain interval. His measured cadence,
            # 621-643 s against a 600 s interval, is the proof that nothing
            # stood down — the number in the message was true, the action it
            # described never happened.
            #
            # Not only cosmetic, which is how it was reported: the streak also
            # kept climbing while the portal was off, so arming the portal later
            # began with the retry budget already spent and the fast retry never
            # got its first poll.
            if not nightly and _portal is not None and _cap_anchor is not None:
                sleep_s: float = _drop_anchored_sleep_s(
                    interval_s,
                    _cap_anchor,
                    _decision_now,
                    _CC_MIN_INTERVAL_S,
                    self._drop_overdue_streak,
                )
            else:
                sleep_s = float(interval_s)
            # Escalating backoff during a SUSTAINED portal 5xx outage. The previous
            # poll's ``last_no_data_reason`` is the signal: on ``portal_error``
            # (5xx/429/timeout) widen the sleep 5→15→30 min, replacing the ~60 s
            # drop-retry collapse that otherwise hammers VW's portal every minute
            # for hours during its own outage; any other outcome (fresh data, an
            # ``empty`` no-content drop, or a non-portal entry) resets the streak.
            # Adopted from TommiG1's SERVER_ERROR_BACKOFF_INTERVALS.
            _portal_outage = _portal is not None and getattr(
                _portal, "last_no_data_reason", ""
            ) == "portal_error"
            self._note_portal_outage(_portal_outage)
            _boff = _portal_5xx_backoff_s(self._consecutive_portal_5xx)
            if _boff > sleep_s:
                sleep_s = _boff
                _LOGGER.debug(
                    "EU Data Act portal 5xx streak %d → backing off, next poll "
                    "in %.0fs", self._consecutive_portal_5xx, sleep_s,
                )
            # #968 companion startup — setup skipped the inline read, so the
            # first tick reads now instead of an interval after the restart.
            if first_immediate:
                first_immediate = False
            else:
                await asyncio.sleep(sleep_s)
            if not self._started:
                break
            try:
                # Lazy-initialise per-VIN tracking so tests bypassing __init__ work.
                if not hasattr(self, "vehicle_success"):
                    self.vehicle_success = {}
                # #1434 — this background loop is the actual periodic
                # driver (update_interval is None; _async_update_data is not the
                # periodic path here), so it needs its own _active_vins() filter.
                # Without it, a vehicle the user disabled in HA keeps being polled
                # forever by this loop even though _async_update_data() already
                # skips it correctly.
                vins = self._active_vins(list(self.vehicles.keys()))
                # v2.20.0 — self-heal the durable-MBB command pre-test: re-warm
                # the operationList each poll (12h client cache → cache-hit
                # cheap) so a VIN whose setup warm transiently failed recovers on
                # a normal background poll rather than staying command-hidden
                # until a restart. update_interval is None here, so this loop —
                # not _async_update_data — is the periodic path. No-op non-MBB.
                await self._refresh_mbb_command_capabilities()
                # #968 — refresh the ADB Bridge add-on's /health phases on the
                # same cadence, before the read. The add-on answers /health even
                # with no phone connected, so the "Companion add-on status" sensor
                # shows the pairing phase while a not-yet-paired car's read fails.
                # No-op for every entry that does not reach the phone through the
                # add-on, and it never raises.
                await self._refresh_companion_addon_status()
                # #584 — capture the client up front. A Reconfigure unload nulls
                # self._cariad_client, and any await above (sleep / watchdog /
                # capability refresh) yields long enough for that to land mid-cycle;
                # the gather below would then raise "'NoneType' object has no
                # attribute 'get_status'". _async_update_data already guards this
                # way; the background poll loop needs the same. Skip this cycle
                # cleanly if the client is gone — the next cycle re-reads it, or the
                # loop exits on _started=False.
                _client = self._cariad_client
                if _client is None:
                    continue
                self._push_official_mode(_client)  # #1286 — official_only routing
                # #2071 — (re)attach the opt-in raw-dataset archive hook on the
                # PERIODIC path too. update_interval is None, so this loop (not
                # _async_update_data) is what runs after a restart; wiring it only
                # on the manual path silently stopped archiving. Idempotent + a
                # no-op when keep_raw_datasets is off.
                self._wire_dataset_archive()
                results = await asyncio.gather(
                    *[_client.get_status(vin) for vin in vins],
                    return_exceptions=True,
                )
                # v4.7.8 (#1337) — when EVERY car's read failed with an auth
                # error, re-authentication is the only way out: the per-VIN
                # failures below are only counted, so without this the entry
                # re-runs its doomed login up to 3x per hour indefinitely with
                # no reauth prompt. #1813 widened it from Porsche-only to
                # include a passwordless device-login entry, where the failure
                # is provably permanent because there is no password to retry
                # with. See _entry_auth_dead for why the gate stays narrow.
                if self._entry_auth_dead(vins, list(results)):
                    self._trigger_reauth(
                        "every vehicle read failed authentication on two "
                        "consecutive polls (refresh token dead)"
                    )
                fresh: dict[str, Any] = {}
                any_success = False
                # Lazy-initialise v1.8.7 tracking dicts so tests that bypass
                # __init__ (and pre-1.8.7 instances reloaded after upgrade)
                # still work.
                if not hasattr(self, "vehicle_failure_count"):
                    self.vehicle_failure_count = {}
                if not hasattr(self, "vehicle_last_good_at"):
                    self.vehicle_last_good_at = {}
                for vin, result in zip(vins, results):
                    if isinstance(result, Exception):
                        # v4.0.0 — hard primary failure (e.g. the two-way
                        # CARIAD-BFF read raised): try the read-only supplementary
                        # channels BEFORE falling back to stale cache, so a
                        # two-way outage resumes on EU Data Act / vw.de
                        # immediately instead of freezing on last-known data.
                        # Fail-soft + no-op without suppliers; a revived snapshot
                        # then flows through the normal VehicleData path below
                        # (reconcile, provenance, entity update).
                        _revived = await self._revive_after_hard_failure(vin)
                        if _revived is not None:
                            result = _revived
                    if isinstance(result, Exception):
                        _LOGGER.debug("Poll failed for %s: %s", mask_vin(vin), type(result).__name__)
                        old = self._without_stale_held(vin, self.vehicles.get(vin, {}))
                        old["_poll_failed"] = True
                        # #2826 — fold the live add-on /health verdict into the
                        # retained companion connectivity map (no-op otherwise).
                        self._refresh_retained_companion_status(vin, old)
                        self._redecide_stale(old)
                        fresh[vin] = old
                        self.vehicle_success[vin] = False
                        self.vehicle_failure_count[vin] = (
                            self.vehicle_failure_count.get(vin, 0) + 1
                        )
                        # v1.9.0 — Error Reporter capture. Per-VIN poll failure
                        # gets logged in the ring buffer with masked context so
                        # users can 1-click report it. Wrapped in try/except —
                        # error reporting must NEVER raise.
                        # v2.12.4 (#438) — but DON'T escalate a transient
                        # VW-backend 5xx (token-endpoint UpstreamUnavailableError,
                        # or a data endpoint that exhausted its 5xx retries) to
                        # the Error Reporter. It's not our bug and not actionable;
                        # this is what spammed #435-#439 during the late-May
                        # outage. The vehicle still keeps its last-known data
                        # (above) and recovers on the next poll.
                        from .cariad.exceptions import (  # noqa: PLC0415
                            AuthenticationError,
                        )
                        # v2.19.0 (#814) — de-escalate self-healing errors (5xx
                        # AND status-0 transient network/DNS errors) from the
                        # public Error Reporter; see _is_selfhealing_poll_error.
                        is_transient_upstream = _is_selfhealing_poll_error(result)
                        # v2.15.9 (#596) — a user-actionable auth-interaction
                        # (T&C / marketing-consent / 2FA / portal-interaction)
                        # re-hit on EVERY poll (the portal re-login walks into
                        # the same consent wall) used to fire record_error once
                        # per VIN per poll, flooding the Error Reporter (~20x).
                        # These already surface as a fixable Repair issue at
                        # setup (raise_issue_auth_required), and the OUTER
                        # poll-loop handler already de-escalates the same family
                        # (isinstance(err, AuthenticationError) → reauth, no
                        # record_error). The per-VIN handler was missing that
                        # guard. All five interaction classes subclass
                        # AuthenticationError, so one isinstance covers them.
                        # It is NOT a bug and NOT actionable by us — only by the
                        # user, via the Repair — so it must NOT be error-reported.
                        # Genuine failures (data-plane 403/500, parse errors,
                        # unexpected exceptions) are none of these types and
                        # still fall through to record_error below.
                        is_auth_interaction = isinstance(
                            result, AuthenticationError
                        )
                        if not is_transient_upstream and not is_auth_interaction:
                            try:
                                record_error(
                                    self.error_buffer,
                                    exception=result,
                                    brand=self.entry.data.get(CONF_BRAND, ""),
                                    vin=vin,
                                    model=self.vehicles.get(vin, {}).get("model"),
                                    model_year=self.vehicles.get(vin, {}).get("model_year"),
                                    firmware=self.vehicles.get(vin, {}).get("firmware_version"),
                                    endpoint="get_status",
                                )
                            except Exception:  # noqa: BLE001
                                pass
                    elif isinstance(result, VehicleData):
                        # v2.17.1 — on a portal no-data poll, make sure a
                        # continuous data request actually EXISTS on the portal
                        # and (re)provision it if not, so "no data comes in"
                        # self-heals instead of sitting on empty entities. Safe
                        # on transient outages too: it's rate-limited (6 h) and a
                        # no-op when a request already exists (it's just adopted,
                        # never duplicated), and it respects the auto-kickoff
                        # toggle + portal-strategy gate inside the helper.
                        if getattr(result, "no_data", False):
                            await self._maybe_runtime_data_act_kickoff()
                        # #1879 - the portal may take over mid-run (CUPRA/SEAT
                        # runtime fallback); persisted check, cheap, once.
                        _note_portal_fallback(self)
                        # v2.15.0a10 (#481-residue) — a no-data poll (e.g. EU
                        # Data Act portal timeout/outage) returns a bare
                        # VehicleData carrying only the VIN. If we already hold
                        # good data for this car, keep it VISIBLE ("old but
                        # visible") and count this as a failed poll so the
                        # stale-cache watchdog engages — instead of overwriting
                        # SoC/odometer with blanks and resetting the failure
                        # counter + last-good timestamp. A VIN we've never seen
                        # falls through so a brand-new car still appears.
                        if getattr(result, "no_data", False) and self.vehicles.get(vin):
                            # v2.16.2 (rafaelhutter v0.5.20 parity — GAP 2.1) —
                            # RESILIENCE: an EU-DA-primary outage must NOT hide a
                            # healthy vw.de (or other) SUPPLEMENTARY channel. His
                            # website_portal keeps serving when EU-DA fails
                            # (coordinator.py:163-179); we mirror that with our
                            # OWN code. Before falling back to "old but visible"
                            # stale-cache, attempt the supplementary merge onto
                            # this empty primary. If a supplementary channel is
                            # armed AND actually returned live data, that merged
                            # snapshot flows through the normal success path
                            # below (fresh + last-good + counter reset). This
                            # does NOT change source-priority in the healthy
                            # case: the primary is empty here, so nothing higher
                            # trust is overridden — it is pure gap-fill. Single-
                            # channel entries have no suppliers → merge is a
                            # no-op → the stale-cache path is byte-for-byte
                            # unchanged.
                            revived = await self._revive_from_supplementary(
                                vin, result
                            ) or await self._revive_from_official(vin)  # #2284
                            if revived is not None:
                                result = revived
                            else:
                                old = self._without_stale_held(vin, self.vehicles.get(vin, {}))
                                old["_poll_failed"] = True
                                self._refresh_retained_companion_status(vin, old)  # #2826
                                # #2209 — the portal has recorded THIS poll's
                                # outcome; show it, not the last good poll's.
                                self._apply_portal_diagnostics(
                                    old, _capture_age_s(old), self._stale_threshold_s()
                                )
                                self._redecide_stale(old)
                                fresh[vin] = old
                                self.vehicle_success[vin] = False
                                self.vehicle_failure_count[vin] = (
                                    self.vehicle_failure_count.get(vin, 0) + 1
                                )
                                continue
                        else:
                            # v2.15.0b1 (C1) — multi-channel merge: union any
                            # armed supplementary read-only channel (e.g. vw.de
                            # authproxy) onto the primary snapshot before
                            # storing. No-op for single-channel entries →
                            # returns result unchanged.
                            result = await self._merge_supplementary(vin, result)
                        # v1.10.1 (#58 Phase 2) — wrap to_dict + _enrich
                        # in their own try/except. A single VehicleData
                        # field with an unexpected type used to crash
                        # the whole vehicle's poll mid-update; now the
                        # vehicle stays available with its previous data
                        # and the failure goes to the Error Reporter.
                        try:
                            data = result.to_dict()
                            data["_client"] = self._cariad_client
                            data["_poll_failed"] = False
                            enriched = await self._enrich(data)
                        except Exception as parse_err:  # noqa: BLE001
                            _LOGGER.warning(
                                "VW Group Connect: post-parse failure for %s — "
                                "keeping previous data: %s",
                                mask_vin(vin), type(parse_err).__name__,
                            )
                            old = self._without_stale_held(vin, self.vehicles.get(vin, {}))
                            old["_poll_failed"] = True
                            self._redecide_stale(old)
                            fresh[vin] = old
                            self.vehicle_success[vin] = False
                            self.vehicle_failure_count[vin] = (
                                self.vehicle_failure_count.get(vin, 0) + 1
                            )
                            try:
                                record_error(
                                    self.error_buffer,
                                    exception=parse_err,
                                    brand=self.entry.data.get(CONF_BRAND, ""),
                                    vin=vin,
                                    model=self.vehicles.get(vin, {}).get("model"),
                                    model_year=self.vehicles.get(vin, {}).get("model_year"),
                                    firmware=self.vehicles.get(vin, {}).get("firmware_version"),
                                    endpoint="parse",
                                )
                            except Exception:  # noqa: BLE001
                                pass
                            continue
                        # b13 — Portal-safety: reconcile the fresh poll over
                        # the last-known-good snapshot — carry cumulative
                        # telemetry (SoC/odometer/range/…) forward when this
                        # poll omitted it, and reject a backwards odometer —
                        # so a partial portal payload never blanks a field and
                        # a glitched "km" reading never jumps down.
                        from .cariad.vehicle_cache import reconcile  # noqa: PLC0415
                        enriched, _discrepancies = reconcile(
                            self.vehicles.get(vin), enriched
                        )
                        if _discrepancies:
                            _LOGGER.debug(
                                "VW Group Connect portal-safety %s: %s",
                                mask_vin(vin), "; ".join(_discrepancies),
                            )
                        # Reconcile against any pending optimistic hold, exactly
                        # like the setup fetch (line ~1051) and the manual-refresh
                        # path (line ~4040). Without this the periodic poll wrote
                        # the raw backend snapshot straight over a just-issued
                        # command's optimistic value (e.g. lock → doors_locked
                        # snaps back to the stale poll reading for ~150 s).
                        # Škoda official public API as an ACTIVE live source: on a
                        # healthy cycle, merge the manufacturer API's readings into
                        # the primary payload (rate-safe, brand-isolated, fail-soft).
                        # Must run BEFORE _compute_channel_status so the connectivity
                        # map counts the official contribution. #1286 — only in the
                        # merge modes; "failover"/"official_only"/"mysmob_only" don't
                        # overlay official onto a healthy primary cycle.
                        if self._skoda_official_mode() in ("auto", "prefer_official"):
                            try:
                                await self._merge_official_live(vin, enriched)
                            except Exception as exc:  # noqa: BLE001
                                _LOGGER.debug(
                                    "official live-source merge skipped for %s (%s)",
                                    mask_vin(vin), type(exc).__name__,
                                )
                        # Per-source connectivity map for the connectivity
                        # binary_sensors (which sources this car is connected to,
                        # active vs standby, how many readings each provides). Fail-
                        # soft — a compute hiccup must never sink the poll.
                        try:
                            enriched["channel_status"] = self._compute_channel_status(
                                vin, enriched
                            )
                        except Exception as exc:  # noqa: BLE001
                            _LOGGER.debug(
                                "channel-status compute skipped (%s)",
                                type(exc).__name__,
                            )
                        fresh[vin] = self._apply_optimistic_hold(vin, enriched)
                        any_success = True
                        self.vehicle_success[vin] = True
                        self.vehicle_failure_count[vin] = 0
                        self.vehicle_last_good_at[vin] = datetime.now(tz=timezone.utc)
                        # v2.5.2 — Silent scout-channel expansion. Once per
                        # _PROBE_INTERVAL_S per VIN (default 1h), issue
                        # GETs against documented public open-source
                        # endpoints we don't currently call. Responses
                        # land in last_raw_responses and the scout walk
                        # below picks them up. Best-effort, fail-safe,
                        # never blocks production polling. Brand client
                        # gates on token-budget + circuit-breaker.
                        try:
                            if hasattr(self._cariad_client, "run_v3_probe_pass"):
                                await self._cariad_client.run_v3_probe_pass(vin)
                        except Exception:  # noqa: BLE001
                            pass
                        # v1.9.0 — Vehicle Data Scout. Inspect raw responses
                        # the brand client opted to stash; never blocks the
                        # poll if the detector itself raises.
                        try:
                            self._scan_for_unexpected_keys(vin, fresh.get(vin))
                        except Exception:  # noqa: BLE001
                            pass
                    else:
                        fresh[vin] = self._redecide_stale(
                            self._without_stale_held(vin, self.vehicles.get(vin, {}))
                        )
                        self.vehicle_success[vin] = False
                        self.vehicle_failure_count[vin] = (
                            self.vehicle_failure_count.get(vin, 0) + 1
                        )
                with self._vehicles_lock:
                    self.vehicles.update(fresh)
                    # Drop-anchored scheduling — remember the freshest snapshot
                    # capture time across all cars, so the next sleep aligns to
                    # the portal's ~15-min cadence. Reconstructed from the same
                    # capture-age helper the staleness watchdog uses.
                    _now_cap = datetime.now(tz=timezone.utc)
                    _newest_cap: datetime | None = None
                    for _vd in self.vehicles.values():
                        _cap_age = _capture_age_s(_vd)
                        if _cap_age is not None and _cap_age >= 0:
                            _cap_ts = _now_cap - timedelta(seconds=_cap_age)
                            if _newest_cap is None or _cap_ts > _newest_cap:
                                _newest_cap = _cap_ts
                    if _newest_cap is not None:
                        self._newest_capture_at = _newest_cap
                # b13 — Portal-safety: persist the merged snapshot (debounced)
                # so the recorded values survive a HA restart. Best-effort.
                try:
                    self._save_vehicle_cache()
                except Exception:  # noqa: BLE001
                    pass
                # #1340 — one-time registry cleanup: now that the first poll has
                # settled channel_status (all channels armed, incl. the in-poll
                # Škoda-official arm), prune connectivity sensors for channels this
                # account no longer arms (cyrano330's orphaned connectivity_eu_data_
                # act). Runs once per session; fail-soft, never blocks the poll.
                if not getattr(self, "_connectivity_reconciled", False):
                    self._connectivity_reconciled = True
                    self._reconcile_connectivity_entities()
                # Opt-in (default OFF): auto-provision monthly utility_meter helpers
                # for this account's cars. Runs once per session AFTER the first
                # poll (so the TOTAL_INCREASING source sensors exist in the
                # registry), only when the user enabled it, and as a background task
                # so it never blocks the poll (the helper is fully guarded).
                if not getattr(self, "_utility_meters_ensured", False):
                    self._utility_meters_ensured = True
                    from .const import CONF_AUTO_UTILITY_METERS  # noqa: PLC0415
                    if self.entry.data.get(CONF_AUTO_UTILITY_METERS):
                        from .utility_meter import (  # noqa: PLC0415
                            async_ensure_utility_meters,
                        )
                        self.hass.async_create_background_task(
                            async_ensure_utility_meters(
                                self.hass, self.entry, list(self.vehicles.keys())
                            ),
                            f"{DOMAIN}_utility_meters",
                        )
                # Stage-1 — advance any pending one-time historical export
                # (import when ready, time out when stuck). Real work only for a
                # VIN with a pending export; never breaks the poll.
                try:
                    await self._advance_historical_exports()
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug(
                        "historical-export advance skipped (%s)", type(exc).__name__
                    )
                # v2.25.0 (#966/#632) — the per-VIN _merge_supplementary above
                # may have refreshed the vw.de session on a mid-poll 401,
                # rotating its cookie jar. Persist the rotated cookies here (once
                # per poll, after the loop) so a long-uptime instance that never
                # hits a manual refresh still carries a CURRENT session across a
                # restart, not the aging setup-time snapshot. Idempotent: the
                # equality guard makes it a no-op unless the jar actually moved.
                #
                # #2723 — the SOLE-mode website-authproxy jar rotates the same way
                # on a mid-poll maybe_roll(), but _persist_website_cookies ran only
                # in async_setup and the manual refresh, never here. A vw.de-only
                # entry that never hit a manual refresh therefore replayed the
                # setup-time cookies on the next restart and failed with
                # "invalid_credentials". Persist the rotated website cookies in the
                # poll loop too, exactly as the manual refresh already does. Same
                # strict guard (website-authproxy entry, logged-in, changed jar),
                # so it is a no-op for every other entry.
                self._persist_website_cookies()
                self._persist_supplementary_cookies()
                # v2.26.0 (ckomma #21) — persist the companion rate-limit backoff
                # if it moved this poll. No-op for non-companion entries.
                self._persist_companion_rate_limit()
                # v1.9.0 — Refresh the two reporter repair issues. Cheap to
                # call: ``ensure_*_issue`` deletes when empty and updates
                # in-place when the IDs already exist.
                self._refresh_reporter_issues()
                # v2.12.2 — raise/clear the "EU Data Act portal: no data"
                # repair issue based on the portal connector's last outcome.
                try:
                    self._update_data_act_no_data_repair()
                except Exception:  # noqa: BLE001
                    pass  # a repair-issue update must never break the poll
                # v2.31.0 — raise/clear the Škoda mandatory-consent Repair.
                try:
                    self._update_consent_repair()
                except Exception:  # noqa: BLE001
                    pass
                # v1.14.0 (#24) — Trip Stats refresh, best-effort + cached
                # 1h. Brand-restricted to audi/volkswagen inside helper.
                # Runs after vehicle update so newest VINs are present
                # in self.vehicles when the parser merges back.
                #
                # #1434 — recomputed (not reusing the pre-merge `vins` from the
                # top of this cycle) so a VIN discovered for the first time this
                # very cycle is still covered, while a user-disabled VIN stays
                # excluded from all nine best-effort refreshes below, not just
                # the main get_status call.
                active_vins = self._active_vins(list(self.vehicles.keys()))
                try:
                    await asyncio.gather(
                        *[
                            self.refresh_trip_statistics(vin)
                            for vin in active_vins
                        ],
                        return_exceptions=True,
                    )
                except Exception:  # noqa: BLE001
                    pass  # never let trip-stats break the poll
                # v1.15.0 (#35) — Skoda Charging History, same best-effort
                # 1h-cache pattern. Brand-restriction inside helper means
                # this is no-op for non-Skoda accounts.
                try:
                    await asyncio.gather(
                        *[
                            self.refresh_charging_history(vin)
                            for vin in active_vins
                        ],
                        return_exceptions=True,
                    )
                except Exception:  # noqa: BLE001
                    pass
                # v2.31.0 — Škoda pay-at-pump last fill-up + pay-to-park session
                # (both READ-ONLY), 6h-cache. No-op for non-Škoda + accounts
                # without the respective pay-in-app enrolment.
                try:
                    await asyncio.gather(
                        *[self.refresh_fueling(vin) for vin in active_vins],
                        *[self.refresh_parking(vin) for vin in active_vins],
                        *[self.refresh_predictive_maintenance(vin) for vin in active_vins],
                        *[self.refresh_departure_timers(vin) for vin in active_vins],
                        *[self.refresh_consents(vin) for vin in active_vins],
                        return_exceptions=True,
                    )
                except Exception:  # noqa: BLE001
                    pass
                # v1.16.0 (#25, #31) — Skoda Charging Profiles 1h-cache.
                # Same brand-restricted best-effort pattern.
                try:
                    await asyncio.gather(
                        *[
                            self.refresh_charging_profiles(vin)
                            for vin in active_vins
                        ],
                        return_exceptions=True,
                    )
                except Exception:  # noqa: BLE001
                    pass
                # v1.17.1 (Bruno seq 10/11) — SEAT/CUPRA Battery Care
                # 1h-cache. Same defensive pattern.
                try:
                    await asyncio.gather(
                        *[
                            self.refresh_battery_care(vin)
                            for vin in active_vins
                        ],
                        return_exceptions=True,
                    )
                except Exception:  # noqa: BLE001
                    pass
                await self._async_push_update(fresh, success=any_success)
                # Spritmonitor.de charging log: off unless the user chose a
                # Spritmonitor vehicle for a car in the options. Never lets a
                # failure reach the poll.
                try:
                    await self._async_spritmonitor_after_poll()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Spritmonitor step failed: %s", type(err).__name__)

                # v2.4.1 (#281+#282) — OLA defense-in-depth Layer 4 + #1301
                # portal-mode auto-resolve. Cheap attr checks; no-op for non-OLA
                # brands. Extracted to a helper so the raise/clear/portal-guard
                # logic is unit-testable without driving a whole poll.
                self._reconcile_ola_repair()

                # v2.15.4 (#503) — VW NA read-path entitlement surfacing.
                # login + garage succeed but per-vehicle reads 403; the client
                # classifies the 403 (markers-only) and the privileges outcome
                # into vw_na_data_forbidden + a value-free reason. Raise/clear a
                # Repair issue so the user sees an honest entitlement state
                # instead of a silent-empty vehicle. Cheap attr check — no-op
                # for non-VW-NA brands. Mirrors the OLA block above.
                try:
                    na_forbidden = getattr(
                        self._cariad_client, "vw_na_data_forbidden", False
                    )
                    na_reason = getattr(
                        self._cariad_client, "vw_na_data_forbidden_reason", ""
                    )
                    if na_forbidden:
                        from .repairs import raise_issue_vw_na_data_forbidden  # noqa: PLC0415
                        raise_issue_vw_na_data_forbidden(
                            self.hass, self.entry.entry_id, na_reason,
                        )
                    else:
                        from .repairs import clear_vw_na_data_forbidden_issue  # noqa: PLC0415
                        clear_vw_na_data_forbidden_issue(
                            self.hass, self.entry.entry_id,
                        )
                except Exception:  # noqa: BLE001
                    pass
            except Exception as err:  # noqa: BLE001
                # Auth failure that survived the client's refresh-then-relogin
                # fallback means the credentials are stale. Trigger HA reauth.
                from .cariad.exceptions import (  # noqa: PLC0415
                    AuthenticationError,
                    PortalInteractionRequiredError,
                )
                # #1234 (@eddieari) — a non-credential portal interaction (a
                # transient IDP block such as browserFeaturesMissingError, or an
                # interstitial that needs a one-off browser action) is NOT stale
                # credentials. It subclasses AuthenticationError, so without this
                # guard it tore the whole entry into reauth and took every working
                # vehicle on the same account offline with it. Treat it as a
                # transient poll failure: keep the working vehicles up via the
                # failure-tolerance window and retry on the next poll, instead of
                # clobbering the shared account session for all VINs at once.
                if isinstance(err, PortalInteractionRequiredError):
                    _LOGGER.warning(
                        "VW Group Connect: portal needs interaction (not stale "
                        "credentials) — keeping working vehicles up, retrying: %s",
                        err,
                    )
                    if not hasattr(self, "vehicle_success"):
                        self.vehicle_success = {}
                    if not hasattr(self, "vehicle_failure_count"):
                        self.vehicle_failure_count = {}
                    for vin in list(self.vehicles.keys()):
                        self.vehicle_success[vin] = False
                        self.vehicle_failure_count[vin] = (
                            self.vehicle_failure_count.get(vin, 0) + 1
                        )
                    await self._async_push_update({}, success=False)
                    return
                if isinstance(err, AuthenticationError):
                    self._trigger_reauth(str(err) or type(err).__name__)
                    await self._async_push_update({}, success=False)
                    return
                # v2.12.4 (#438) — a transient VW-backend 5xx that escaped the
                # per-VIN handler (UpstreamUnavailableError, or a 5xx APIError)
                # is logged but NOT escalated to the Error Reporter: it's a
                # server-side outage symptom, not our bug, and escalating it
                # spammed #435-#439. Entities stay available via the
                # failure-tolerance window below.
                # v2.19.0 (#814) — de-escalate self-healing errors (5xx AND
                # status-0 transient network/DNS errors) from the public Error
                # Reporter; see _is_selfhealing_poll_error.
                is_transient_upstream = _is_selfhealing_poll_error(err)
                if is_transient_upstream:
                    # class + status only — a status-0 transient network error is
                    # a raw aiohttp exception whose str() carries the request URL.
                    _LOGGER.warning(
                        "VW Group Connect: VW backend temporarily unavailable —"
                        " %s (status=%s)",
                        type(err).__name__, getattr(err, "status", None),
                    )
                else:
                    # class + status only — raw err str() can carry a VIN-path URL.
                    _LOGGER.error(
                        "VW Group Connect poll error: %s (status=%s)",
                        type(err).__name__, getattr(err, "status", None),
                    )
                    # v1.9.0 — Error Reporter: outer poll-loop crash gets a
                    # buffer entry too. Critical because these are the kind of
                    # errors users hit and never know about (silent except).
                    try:
                        record_error(
                            self.error_buffer,
                            exception=err,
                            brand=self.entry.data.get(CONF_BRAND, ""),
                            endpoint="poll_loop",
                        )
                        self._refresh_reporter_issues()
                    except Exception:  # noqa: BLE001
                        pass
                if not hasattr(self, "vehicle_success"):
                    self.vehicle_success = {}
                if not hasattr(self, "vehicle_failure_count"):
                    self.vehicle_failure_count = {}
                # Mark all known VINs as failed — avoids stale-as-fresh.
                # ``is_vehicle_available`` still tolerates this for up to
                # ``_FAILURE_TOLERANCE`` consecutive failures and within
                # ``_STALE_CACHE_WINDOW`` so single-poll backend hiccups
                # don't ripple through every entity (we_connect_id #215).
                for vin in list(self.vehicles.keys()):
                    self.vehicle_success[vin] = False
                    self.vehicle_failure_count[vin] = (
                        self.vehicle_failure_count.get(vin, 0) + 1
                    )
                await self._async_push_update({}, success=False)

    async def async_shutdown(self) -> None:
        """Stop polling loop and release resources."""
        self._started = False
        self._shutting_down = True
        # Held push source first: stop listening and write the snapshot that
        # is still waiting for its delayed save, so a reload does not lose the
        # last event and does not leave a second listener behind. First, so a
        # failure further down cannot skip it. Never raises.
        await self._async_stop_drivepulse_hold()
        # v2.0.0 (Big-Bang) — stop push managers before dropping client.
        await self.async_stop_push_managers()
        # v2.15.0b1 (C1) — close the dedicated supplementary vw.de session so
        # we don't leak an aiohttp session on unload/reload.
        close_supp = getattr(self._cariad_client, "close_supplementary", None)
        if close_supp is not None:
            try:
                await close_supp()
            except Exception:  # noqa: BLE001
                pass
        # v3.0.0a1 — the companion (ADB) client holds a TCP/ADB socket and a
        # worker thread that must be released on unload/reload, or a reconfigure
        # orphans the connection and (since ADB allows one authed session) can
        # block the freshly-built client from reconnecting until the phone times
        # out. Network clients have no ``close`` and are skipped.
        close = getattr(self._cariad_client, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass
        # v4.4.0 (#968) — drop this entry's agent relay broker, so a reload does
        # not leave a stale one holding the token (two brokers on one token
        # resolve to neither, and the phone would stop binding).
        try:
            from .companion.relay import unregister_relay  # noqa: PLC0415

            unregister_relay(self.hass, self.entry.entry_id)
        except Exception:  # noqa: BLE001 - shutdown must not raise
            pass
        self._cariad_client = None
        _LOGGER.debug("VW Group Connect: shutdown complete")

    # ── v2.0.0 (Big-Bang) — Push-manager lifecycle ────────────────────────
    # Wired in __init__ to None; instantiated lazily after the first
    # successful poll once we know the user_id + VIN list. Three brand-
    # specific classes share the same ``PushManager`` interface so the
    # lifecycle hooks below stay brand-agnostic. Each manager carries the
    # ``state`` attribute consumed by system_health.py.

    async def async_start_push_managers(self) -> None:
        """Spawn the brand-appropriate push manager(s) if opted in.

        Called from the platform's ``async_setup_entry`` after the first
        coordinator refresh. Idempotent — subsequent calls return
        immediately if a manager is already running.

        Opt-in is per-brand via OptionsFlow toggles:
        - Skoda → ``CONF_ENABLE_PUSH_MQTT``
        - CUPRA/SEAT → ``CONF_ENABLE_PUSH_FCM``
        - Audi/VW EU → ``CONF_ENABLE_PUSH_AUDI_VW``

        All three push managers now have their real ``_connect_and_listen``
        wired (opt-in BETA, default-off toggles). Škoda MQTT + CUPRA/SEAT
        FCM are grounded against upstream (myskoda / pycupra); Audi/VW EU
        ships GATED (subscription host/path/body unverified off-device) with
        a runtime warning. Live activation is confirmed per-brand by a tester
        with a real car; the circuit-breaker keeps a wrong body inert.
        """
        # v2.18.0 — data THEN options, mirroring the merge the update-listener
        # itself performs. The listener folds options into entry.data and blanks
        # entry.options (__init__.py), so reading options alone meant all three
        # toggles were permanently False and no push manager could ever start:
        # the feature was unreachable from the UI for as long as it has shipped.
        options = {
            **dict(getattr(self.entry, "data", {}) or {}),
            **dict(getattr(self.entry, "options", {}) or {}),
        }
        brand = self.entry.data.get(CONF_BRAND, "")
        client = self._cariad_client
        if client is None:
            return
        # User-id is captured by the brand client after the first auth
        # cycle; bail if not yet available (next refresh re-tries).
        user_id = getattr(client, "user_id", None) or getattr(client, "_user_id", None)
        vins = list(getattr(self, "vehicles", {}).keys())
        if not user_id or not vins:
            # #602 (thiete) — this used to return in complete silence, which is
            # how Škoda push stayed dead without a single log line: SkodaClient
            # never defined user_id, so every setup bailed here and nothing said
            # so. Say it, at debug, so the next gap of this shape is findable.
            #
            # #1941 (@philf90) — and saying it at debug was not enough, because
            # the message reads TRANSIENT ("not captured *yet*, the next refresh
            # re-tries") while for some brands it is PERMANENT: neither
            # ``VWEUClient`` nor ``AudiClient`` assigns ``user_id`` or
            # ``_user_id`` anywhere, so the Audi/VW toggle this gate guards can
            # never start for either of the two brands it names. He enabled it,
            # confirmed ``enable_push_audi_vw: true`` in diagnostics, and was
            # left waiting for a refresh that cannot help.
            #
            # So distinguish the two. A client with no user-id attribute AT ALL
            # is a permanent condition and says so once, at WARNING, where
            # somebody who turned the toggle on will actually see it. A client
            # that has the attribute but has not filled it yet keeps the old
            # debug line, because that one really does resolve on its own.
            #
            # Deliberately NOT fixed here: the VW EU client does hold the value,
            # under another name — ``_mbb_user_id()`` decodes the ``sub`` claim
            # of the id_token (and the authproxy path carries ``mbb_user_id``).
            # Widening the gate to accept it would make the toggle reachable,
            # but the Audi/VW push manager ships with an unverified subscription
            # body by its own docstring, so that step belongs with a tester on a
            # real car rather than in a logging fix.
            _has_slot = any(
                hasattr(client, name) for name in ("user_id", "_user_id")
            )
            if not user_id and not _has_slot:
                if not self._push_user_id_unsupported_logged:
                    self._push_user_id_unsupported_logged = True
                    _LOGGER.warning(
                        "Push setup skipped for %s: this brand's client does "
                        "not capture a user id, which the push subscription "
                        "needs. This will not resolve on its own — the toggle "
                        "cannot start on this brand yet. Tracked in #1941; "
                        "nothing is wrong with your account or your settings.",
                        brand or "this entry",
                    )
                return
            _LOGGER.debug(
                "Push setup skipped: %s",
                "user id not captured yet by the brand client (a later "
                "refresh re-tries)" if not user_id
                else "no vehicles known yet",
            )
            return

        async def _on_push_event(event: Any) -> None:
            """Coordinator-side push callback.

            v2.8.0 Action #4: fires the event onto the HA bus as
            ``vag_connect_push_event`` so users can wire automations
            keyed on ``event_type`` + ``vin`` filters. Then requests
            a coordinator refresh so live entities update without
            waiting for the next poll cycle.
            """
            _LOGGER.debug(
                "VAG push: event vin=***%s type=%s; firing on bus + "
                "requesting refresh",
                (event.vin or "??????")[-6:],
                event.event_type,
            )
            # v2.8.0 Action #4: HA bus emission. Wrapped so a bus
            # failure cannot break the refresh path.
            try:
                self.hass.bus.async_fire(
                    EVENT_PUSH,
                    {
                        "vin": event.vin,
                        "event_type": event.event_type,
                        "topic": event.topic,
                        "timestamp": event.timestamp,
                        "brand": brand,
                        "raw_payload": event.raw_payload,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.error(
                    "VAG push: bus emission failed (%s)", type(exc).__name__
                )
            try:
                await self.async_request_refresh()
            except Exception as exc:  # noqa: BLE001
                # class-only, not .exception() — the refresh drives VIN-path reads;
                # a raw aiohttp error's str()/traceback carries the URL.
                _LOGGER.error(
                    "VAG push: refresh after event failed (%s)", type(exc).__name__
                )

        token_provider = getattr(client, "async_get_access_token", None)
        if token_provider is None:
            async def token_provider() -> str:  # type: ignore[no-redef]
                tokens = getattr(client, "_tokens", None)
                return getattr(tokens, "access_token", "") or ""

        if brand == "skoda" and options.get(CONF_ENABLE_PUSH_MQTT) and self._skoda_push is None:
            from .cariad.push.skoda_mqtt import SkodaPushManager  # noqa: PLC0415
            self._skoda_push = SkodaPushManager(
                _on_push_event,
                user_id=user_id,
                access_token_provider=token_provider,
                vins=vins,
            )
            await self._skoda_push.start()

        if brand in ("cupra", "seat") and options.get(CONF_ENABLE_PUSH_FCM) and self._cupra_seat_push is None:
            from .cariad.push.cupra_seat_fcm import CupraSeatPushManager  # noqa: PLC0415
            self._cupra_seat_push = CupraSeatPushManager(
                _on_push_event,
                user_id=user_id,
                access_token_provider=token_provider,
                vins=vins,
                brand=brand,
            )
            await self._cupra_seat_push.start()

        if brand in ("audi", "volkswagen") and options.get(CONF_ENABLE_PUSH_AUDI_VW) and self._audi_vw_push is None:
            from .cariad.push.audi_vw_fcm import AudiVWPushManager  # noqa: PLC0415
            self._audi_vw_push = AudiVWPushManager(
                _on_push_event,
                user_id=user_id,
                access_token_provider=token_provider,
                vins=vins,
                brand=brand,
            )
            await self._audi_vw_push.start()

    async def async_stop_push_managers(self) -> None:
        """Stop any running push managers. Idempotent.

        Called from ``async_shutdown`` so unload-or-reload is clean.
        """
        for attr in ("_skoda_push", "_cupra_seat_push", "_audi_vw_push"):
            mgr = getattr(self, attr, None)
            if mgr is None:
                continue
            try:
                await mgr.stop()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("VAG push: stop %s raised — ignoring", attr)
            setattr(self, attr, None)

    # ── Vehicle Data Scout + Error Reporter (v1.9.0) ───────────────────────

    def scan_cached_scout_data(self, vin: str) -> bool:
        """Scan after setup or manual refresh, before the next periodic poll.

        The client cache is shared across concurrent reads. Only use it when
        there is one possible owner. Otherwise rely on buffered VIN findings.
        """
        client = self._cariad_client
        if (
            len(self.vehicles) == 1
            and vin in self.vehicles
            and getattr(client, "last_raw_responses", None)
        ):
            previous = len(self.unexpected_findings.get(vin, {}))
            self._scan_for_unexpected_keys(vin, self.vehicles[vin])
            if len(self.unexpected_findings.get(vin, {})) != previous:
                self.async_update_listeners()
        return vin in self.unexpected_findings

    def _scan_for_unexpected_keys(
        self, vin: str, vehicle: dict | None = None
    ) -> None:
        """Run ``detect_unexpected`` over the brand client's stashed responses.

        Brand clients opt in by populating ``last_raw_responses`` in
        ``get_status`` with logical endpoint names matching the
        ``EXPECTED_KEYS`` table. Findings are de-duped per VIN — the same
        drift seen on every poll only takes one slot in the buffer and one
        line in the report.

        Caller wraps in try/except so a detector bug never breaks polling.
        """
        client = self._cariad_client
        if client is None or not hasattr(client, "last_raw_responses"):
            return
        brand = self.entry.data.get(CONF_BRAND, "")
        if not brand:
            return
        if not hasattr(self, "unexpected_findings"):
            self.unexpected_findings = {}
        per_vin = self.unexpected_findings.setdefault(vin, {})
        for endpoint, payload in (client.last_raw_responses or {}).items():
            for finding in detect_unexpected(brand, endpoint, payload):
                # De-dupe by path — keep the first observation timestamp.
                per_vin.setdefault(finding.path, finding)
        # b6 — feed the EU Data Act portal fields the curated parser did NOT map
        # (the A6 raw-discovery set) into the SAME Scout report, so the unmapped
        # long tail is visible/reportable and we learn what to map next. Endpoint
        # isn't in EXPECTED_KEYS so detect_unexpected skips it — surface directly.
        raw = (vehicle or {}).get("raw_unmapped_fields")
        if isinstance(raw, dict) and raw:
            from datetime import datetime, timezone  # noqa: PLC0415

            from .cariad._unexpected_keys import mask_value  # noqa: PLC0415
            now = datetime.now(tz=timezone.utc).isoformat()
            for name, value in raw.items():
                path = f"eu_data_act.{name}"
                per_vin.setdefault(path, UnexpectedField(
                    path=path,
                    # #1378 — this is the path the leak took: ``persLocation``
                    # arrives here as the string "[<lat>, <lon>]", so the pair
                    # rule in the masker is what has to hold. The hint covers
                    # the neighbouring case of a car that splits the position
                    # into separate ``latitude`` / ``longitude`` leaves.
                    sample_masked=mask_value(value, path_hint=path),
                    endpoint="eu_data_act",
                    first_seen_at=now,
                ))

    def _integration_version(self) -> str:
        """The manifest version for the two reports, or "" — never raises.

        #1736/#1738 — a Scout or error report is read by us days later, on a
        build we cannot see, so the report has to name it. The lookup (and the
        reason it must not be the awaitable one) lives in ``_version`` now that
        the Porsche login report needs the same line.
        """
        from ._version import integration_version  # noqa: PLC0415

        return integration_version(self.hass)

    def _refresh_reporter_issues(self) -> None:
        """Keep registry failures isolated from polling and the other reporter."""
        for refresh in (self._refresh_scout_issue, self._refresh_error_reporter_issue):
            try:
                refresh()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Could not update reporter repair")

    def _reporter_model(self) -> str | None:
        """Select the same vehicle model for both entry-wide reports."""
        # Vehicle model name (e.g. "ID.4") makes the GitHub issue recognizable
        # at a glance and doubles as the maintainer's private per-model stat.
        # This goes into a PUBLIC issue title, so it must stay a *generic*
        # designation. The owner-set nickname is person-typed and is kept out of
        # the model slot upstream for VW and Audi (api/vw_eu.py _pick_model).
        #
        # That is NOT yet true for every brand, and this loop is brand-agnostic:
        # api/skoda_official.py assigns ``d.model = v.get("name")``, and that
        # endpoint's own documented behaviour (docs/research/skoda-official-api.md)
        # is to return the user-defined vehicle name there and fall back to the
        # model only when the owner never named the car. The field is ambiguous
        # at source, so splitting it is a behaviour decision about device naming
        # rather than a filter, and it is deliberately not made here.
        # _safe_model remains the backstop and drops a VIN-shaped value.
        # VIN stays masked. Entries are typically one car; pick the
        # first vehicle that carries a model name.
        for vehicle in getattr(self, "vehicles", {}).values():
            model = vehicle.get("model") if isinstance(vehicle, dict) else None
            if isinstance(model, str) and model:
                return model
        return None

    def _refresh_scout_issue(self) -> bool:
        """Update the entry-wide repair and return whether it has visible findings."""
        findings = [
            finding
            for per_vin in getattr(self, "unexpected_findings", {}).values()
            for finding in per_vin.values()
        ]
        return ensure_unexpected_keys_issue(
            self.hass,
            entry_id=self.entry.entry_id,
            findings=findings,
            brand=self.entry.data.get(CONF_BRAND, ""),
            model=self._reporter_model(),
            integration_version=self._integration_version(),
        )

    def _refresh_error_reporter_issue(self) -> None:
        """Update the independent error repair from the error buffer."""
        buffer = getattr(self, "error_buffer", None)
        ensure_error_reporter_issue(
            self.hass,
            entry_id=self.entry.entry_id,
            records=list(buffer.records) if buffer is not None else [],
            brand=self.entry.data.get(CONF_BRAND, ""),
            model=self._reporter_model(),
            integration_version=self._integration_version(),
        )

    def reporter_findings_count(self) -> int:
        """Return the total number of distinct unexpected-key findings.

        Surfaced by the ``api_observer_findings`` sensor as its native
        value. Counting distinct paths (not raw observations) avoids
        misleadingly large numbers when the same drift hits every poll.
        """
        total = 0
        for per_vin in getattr(self, "unexpected_findings", {}).values():
            total += len(per_vin)
        return total

    def reporter_error_count(self) -> int:
        """Return the number of records in the error reporter ring buffer."""
        buffer = getattr(self, "error_buffer", None)
        return len(buffer) if buffer is not None else 0

    @property
    def is_active(self) -> bool:
        """Return True if the CARIAD polling loop is active."""
        return self._started

    def _push_managers(self) -> dict[str, Any]:
        """Return the live push managers, keyed by channel name."""
        return {
            name: mgr
            for name, mgr in (
                ("skoda_mqtt", getattr(self, "_skoda_push", None)),
                ("cupra_seat_fcm", getattr(self, "_cupra_seat_push", None)),
                ("audi_vw_fcm", getattr(self, "_audi_vw_push", None)),
            )
            if mgr is not None
        }

    @property
    def push_states(self) -> dict[str, str]:
        """Per-channel push lifecycle state, for diagnostics.

        v2.18.0 (#747) — the managers have carried a diagnostics-shaped
        ``state`` since v2.2.0, but nothing ever exported it.
        """
        return {name: str(mgr.state) for name, mgr in self._push_managers().items()}

    @property
    def push_last_errors(self) -> dict[str, str]:
        """Per-channel value-safe reason for the last push connect failure.

        v3.2.2 — pairs with ``push_states`` so a ``tripped`` / ``reconnecting``
        channel in the diagnostics dump says *why* (broker refused the TOTP,
        FCM registration failed, missing dependency, …) instead of leaving the
        reporter to dig the WARNING line out of the HA log. Only channels with a
        recorded failure appear; a healthy/connected channel is omitted.
        """
        return {
            name: mgr.last_failure_reason
            for name, mgr in self._push_managers().items()
            if getattr(mgr, "last_failure_reason", "")
        }

    @property
    def cloud_push_active(self) -> bool:
        """Return True when at least one push channel is actually connected.

        v2.18.0 (#747) — diagnostics used to report ``is_active`` under this
        name, which is the *polling loop* flag: it read true on every setup,
        including entries with all three push toggles off.
        """
        from .cariad.push.base import PushManagerState  # noqa: PLC0415

        return any(
            mgr.state is PushManagerState.CONNECTED
            for mgr in self._push_managers().values()
        )

    def is_vehicle_available(self, vin: str) -> bool:
        """Return True if *vin* should be reported available to entities.

        Two-stage tolerance (v1.8.7):

        1. Up to ``_FAILURE_TOLERANCE`` consecutive failed polls do not
           flip the vehicle to unavailable. Single-poll backend hiccups
           are common on the CARIAD BFF and would otherwise break
           automations watching binary sensors (we_connect_id #215).
        2. Even past the tolerance threshold, if we still have a recent
           successful poll within ``_STALE_CACHE_WINDOW``, keep the
           vehicle visible. The cached state is shown with its
           ``last_updated_at`` so the user can tell it is stale; this
           matches the UX preference documented in myskoda #731.

        Defaults to True for unknown VINs (covers initial setup).
        """
        failures: dict[str, int] = getattr(self, "vehicle_failure_count", {}) or {}
        count = failures.get(vin, 0)
        if count < _FAILURE_TOLERANCE:
            return True
        last_good_map: dict[str, datetime] = (
            getattr(self, "vehicle_last_good_at", {}) or {}
        )
        last_good = last_good_map.get(vin)
        if last_good is not None:
            age = datetime.now(tz=timezone.utc) - last_good
            if age < _STALE_CACHE_WINDOW:
                return True
        # Truly unavailable — past tolerance and stale-cache window.
        return False

    def _lookup_own_device(
        self, registry: dr.DeviceRegistry, vin: str
    ) -> dr.DeviceEntry | None:
        """Look up our own vehicle device by VIN, entry-scoped.

        b13 — ``device_registry.async_get_device(identifiers=...)`` is deprecated
        (HA 2026.9, breaks 2027.8) because identifiers are no longer unique across
        config entries. ``async_get_device_by_identifier((domain, vin), entry_id)``
        (HA 2026.8+) scopes to THIS entry — strictly correct for our own device.
        getattr-guarded so pre-2026.8 cores fall back to the old method.
        """
        getter = getattr(registry, "async_get_device_by_identifier", None)
        if getter is not None:
            found: dr.DeviceEntry | None = getter((DOMAIN, vin), self.entry.entry_id)
            return found
        return registry.async_get_device(identifiers={(DOMAIN, vin)})

    def _car_label(self, vin: str, data: dict) -> str:
        """What to call this car when telling the user about it.

        **The name the user gave it wins.** Renaming a device in Home Assistant
        is an explicit statement about what the car is called, and a card that
        then calls it something else reintroduces exactly the "which car does
        this mean" problem it was meant to solve. @starwarsfan reported the
        card reading ``Audi (myAudi)`` on a car he had named himself (#1896),
        after a first fix that routed the card through the device-name helper
        without ever consulting the registry — so the rename was invisible to
        it.

        The fallback is the derived device name, and the VIN is passed in
        explicitly rather than taken from the snapshot. ``_device_name`` reads
        ``vehicle["vin"]`` for its last-six fallback, and on a snapshot that
        has gone thin that key can be missing — which is the second half of
        what he saw: with neither a model nor a VIN to work with, the helper
        returns the bare brand label. The VIN is known here; it is what raised
        the card.
        """
        from .entity_base import _device_name  # noqa: PLC0415

        try:
            registry = dr.async_get(self.hass)
            device = self._lookup_own_device(registry, vin)
        except Exception:  # noqa: BLE001
            # Naming a car must never be the reason a repair card fails to
            # appear. A registry that cannot be read costs the nicer name,
            # not the warning.
            device = None
        if device is not None:
            chosen = (device.name_by_user or "").strip()
            if chosen:
                return chosen
        return _device_name({**data, "vin": vin}, self.entry.data.get("brand", "vag"))

    def _stale_threshold_s(self) -> int:
        """How old a capture may get before the feed counts as frozen.

        The same figure ``_enrich`` uses, lifted out so the verdict can be
        re-decided without re-running the enrichment.

        #2209 - the floor is the option ``stale_threshold_hours`` (default 24 since #1917,
        1 to 168); eight scan intervals still apply on top of it. The Repair
        does not use this figure alone, see ``_enrich``.
        """
        raw = self.entry.options.get(CONF_STALE_THRESHOLD_HOURS)
        if raw is None:
            raw = self.entry.data.get(CONF_STALE_THRESHOLD_HOURS)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raw = DEFAULT_STALE_THRESHOLD_HOURS
        hours = min(
            max(int(raw), MIN_STALE_THRESHOLD_HOURS), MAX_STALE_THRESHOLD_HOURS
        )
        interval_s = max(
            int(
                self.entry.options.get(CONF_SCAN_INTERVAL)
                or self.entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            )
            * 60,
            _CC_MIN_INTERVAL_S,
        )
        return max(hours * 3600, 8 * interval_s)

    def _redecide_stale(self, vehicle: dict[str, Any]) -> dict[str, Any]:
        """Re-decide ``data_stale`` on a snapshot that is being republished.

        The verdict is computed in exactly one place — ``_enrich`` — and
        ``_enrich`` only runs on a poll that parsed vehicle data. Every path
        that republishes the previous snapshot instead used to carry the old
        verdict with it, and ``strip_runtime`` keeps every key without a
        leading underscore, so it was written to disk and read back on load
        too. The result was the failure this guards against (#1920): a *not
        stale* verdict decided while the data was still fresh, saved,
        restored, and held through every empty read afterwards — so the one
        indicator whose job is to report a frozen feed could read "no"
        indefinitely. @Mex-ai11's entry served a nine-day-old snapshot while
        reporting itself fine (#1851).

        Deciding it needs no fresh poll. The capture stamp is carried forward
        and the age is measured against it, so a republished snapshot gets a
        verdict that is true *now* rather than true when it was last read.

        There is no "values moved" exemption here, deliberately. That
        exemption (#1688) exists because a stamp can read old while readings
        change underneath it — but on a republish nothing has changed by
        definition, so applying it would be a way of answering "is this
        stale" with "it was not, last time".
        """
        age = _capture_age_s(vehicle)
        vehicle["data_stale"] = None if age is None else age >= self._stale_threshold_s()
        return vehicle

    def _apply_portal_diagnostics(
        self,
        data: dict[str, Any],
        age_s: float | None,
        threshold_s: float,
    ) -> Any:
        """Write the EU Data Act portal's feed diagnostics onto *data*.

        Stage-0 — surface the portal feed's health + snapshot age as sensors, so
        a user can tell "the portal snapshot is stale/empty" from "the
        integration is broken". Only for a car actually read over the portal; a
        BFF/MBB/brand-native read has no portal connector and leaves them unset
        (the sensors stay unavailable → hidden). Returns the connector, or None.

        #2209 — this used to sit inline in ``_enrich``, and ``_enrich`` only runs
        on a poll that parsed vehicle data. A poll that brought no data
        republishes the previous snapshot instead, so on a car whose portal list
        held only ``_no_content_found`` placeholders "Portal feed health" kept
        the verdict of the last good poll (usually "Live") and the no-data
        counters stood still: the diagnostics meant to explain an empty feed
        described the poll before it. The no-data paths call this too, after the
        connector has recorded this poll's outcome. Not the restore from disk:
        a fresh connector there knows nothing yet and would blank what was
        restored.
        """
        client = getattr(self, "_cariad_client", None)
        _portal = (
            getattr(client, "_eu_portal", None)
            or getattr(client, "_supplementary_eu_portal", None)
        )
        if _portal is None:
            return None
        _reason = getattr(_portal, "last_no_data_reason", "") or ""
        data["portal_health"] = _portal_health(
            data, _reason, age_s, threshold_s
        )
        # #1688 — this is named for the SNAPSHOT and was computed from
        # the capture age, so a car whose stamp is frozen reported
        # "6317 minutes since the last snapshot" while last_snapshot_at
        # right beside it read minutes ago. That self-contradiction is
        # what put the reporter onto the real bug. Measure the snapshot.
        _snap_at = getattr(_portal, "last_snapshot_at", None)
        _snap_age = _age_s(_snap_at)
        data["minutes_since_last_snapshot"] = (
            int(_snap_age // 60) if _snap_age is not None
            else (int(age_s // 60) if age_s is not None else None)
        )
        # #465/#1273 observability — surface the portal connector's own
        # timestamps/counters so a user can see WHEN the data request was
        # created, WHEN a real snapshot last arrived, and WHEN / HOW OFTEN
        # the portal returned nothing. Set only in portal mode; None stays
        # None (the TIMESTAMP sensors then read unavailable).
        data["data_request_created_at"] = getattr(
            _portal, "data_request_started_at", None
        )
        data["last_snapshot_at"] = getattr(_portal, "last_snapshot_at", None)
        # #465 — when the PORTAL created the file we last read; unlike
        # last_snapshot_at (our poll) it only moves on a new delivery.
        data["last_dataset_created_at"] = getattr(
            _portal, "last_dataset_created_at", None
        )
        data["newer_empty_portal_files"] = getattr(
            _portal, "last_newer_empty_files", None
        )
        data["last_no_data_at"] = getattr(_portal, "last_no_data_at", None)
        data["no_data_count"] = getattr(_portal, "no_data_count", None)
        # #465 (BooM80) — field-delivery honesty. VW can ship a field's
        # name + capture time but no value (BooM80: 10 names, 3 valued);
        # surface how many of the delivered names actually carried a value
        # so a thin feed reads as "VW sent nothing", not "we dropped it".
        data["fields_with_values"] = getattr(
            _portal, "last_valued_count", None
        )
        data["fields_delivered_without_values"] = getattr(
            _portal, "last_valueless_count", None
        )
        _valueless = getattr(_portal, "last_valueless_fields", None)
        data["valueless_field_names"] = (
            list(_valueless) if _valueless else None
        )
        return _portal

    def _active_vins(self, vins: list[str]) -> list[str]:
        """Drop VINs whose HA device *the user* disabled, so a deactivated
        vehicle stops being polled and stops consuming the daily request budget.

        Reported by Marco Schmidt via the Home Assistant Tipps und Tricks
        Facebook group: he disabled his second car but it kept updating, because
        disabling a device removes its entities without stopping the coordinator
        from polling the VIN. A vehicle with no device yet (first run) is always
        polled; polling resumes automatically when the device is re-enabled.

        Only a *user*-disabled device is skipped (``DeviceEntryDisabler.USER``).
        A device HA disabled for its OWN reasons (``CONFIG_ENTRY`` / ``INTEGRATION``
        — e.g. a transient registry state during a reload) must keep polling, or
        a car could silently fall out of rotation without the owner ever touching
        it and never come back short of clearing the state by hand (#1234 — one
        VIN on a multi-car account going quiet while its sibling kept updating).
        """
        try:
            registry = dr.async_get(self.hass)
        except Exception:  # noqa: BLE001
            return vins
        active = [
            vin
            for vin in vins
            if (dev := self._lookup_own_device(registry, vin)) is None
            or dev.disabled_by != dr.DeviceEntryDisabler.USER
        ]
        if len(active) != len(vins):
            _LOGGER.debug(
                "Skipping %d disabled vehicle(s) this poll", len(vins) - len(active)
            )
        return active

    def _seed_last_good_from_snapshot(
        self, saved_at_raw: Any, vins: list[str]
    ) -> None:
        """Seed ``vehicle_last_good_at`` for restored VINs from the snapshot's
        own save time. Without it a restored vehicle carries no last-known-good
        timestamp, so the first failed poll after a restart drops every entity
        to unavailable even though a valid cached snapshot is loaded
        (``entity_base`` availability requires ``last_good``). ``setdefault`` so
        a live value already present this session is never overwritten; a
        missing or malformed ``saved_at`` is a no-op."""
        if not hasattr(self, "vehicle_last_good_at") or self.vehicle_last_good_at is None:
            self.vehicle_last_good_at = {}
        if not isinstance(saved_at_raw, str):
            return
        try:
            dt = datetime.fromisoformat(saved_at_raw)
        except ValueError:
            return
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        for vin in vins:
            self.vehicle_last_good_at.setdefault(vin, dt)

    # ── Capabilities & feature-state plumbing (Session 2A foundation) ──────

    def get_feature_state(self, vin: str, command: str) -> FeatureState:
        """Return (or lazily create) the FeatureState for *vin*+*command*.

        2A only sets the dict structure up; later sessions will read from it
        in entity platforms to gate creation/availability.
        """
        states = getattr(self, "feature_states", None)
        if states is None:
            self.feature_states = {}
            states = self.feature_states
        per_vin = states.setdefault(vin, {})
        if command not in per_vin:
            per_vin[command] = FeatureState()
        return per_vin[command]

    def record_command_failure(
        self, vin: str, command: str, reason: CommandFailureReason
    ) -> None:
        """Update the FeatureState after a command failed.

        Conservative — only flips ``supported_by_vehicle`` to False on an
        explicit ``MISSING_CAPABILITY`` response. Other reasons leave the
        flag untouched so a transient backend hiccup never permanently
        hides an entity.

        v2.5.10 (#325 roberttco) — when a definitive-no flag is flipped,
        schedule ``retry_after`` 24h from now so the entity can re-
        evaluate itself without requiring a HA restart. Auto-recovery
        for backend changes (subscription renewed, model-year firmware
        update, OTA-pushed feature unlock).
        """
        state = self.get_feature_state(vin, command)
        state.last_error = reason
        state.last_error_at = datetime.now(tz=timezone.utc)
        retry_at = state.last_error_at + timedelta(hours=24)
        if reason is CommandFailureReason.MISSING_CAPABILITY:
            state.supported_by_vehicle = False
            state.retry_after = retry_at
        elif reason in (
            CommandFailureReason.SUBSCRIPTION_EXPIRED,
            CommandFailureReason.NOT_ENTITLED,
            # b13 — attestation lock is a backend-access denial, not a vehicle
            # capability gap: keep the entity (reads continue) and re-probe in
            # 24h in case VW rolls it back, like an entitlement wall.
            CommandFailureReason.ATTESTATION_LOCKED,
        ):
            state.entitled_by_account = False
            state.retry_after = retry_at

    def record_command_success(self, vin: str, command: str) -> None:
        """Mark a command as known-good for *vin*."""
        state = self.get_feature_state(vin, command)
        state.supported_by_vehicle = True
        state.entitled_by_account = True
        state.available_now = True
        state.last_error = None
        state.last_error_at = None
        state.retry_after = None  # v2.5.10 — clear retry schedule on success

    def is_capabilities_cache_fresh(self, vin: str) -> bool:
        """Return True if cached capabilities for *vin* are within TTL."""
        fetched_at: datetime | None = getattr(
            self, "_capabilities_fetched_at", {}
        ).get(vin)
        if fetched_at is None:
            return False
        return bool(datetime.now(tz=timezone.utc) - fetched_at < _CAPABILITIES_TTL)

    def is_command_known_unsupported(self, vin: str, command: str) -> bool:
        """Return True only if a previous attempt established the command
        is *definitely* not available for *vin*.

        v1.9.1 (Capability-Filter Phase 2, #56) — entity platforms read
        this in their ``available`` property to gracefully hide commands
        that the backend has already rejected with a definitive reason
        (missing capability, expired subscription, not entitled).

        v2.5.10 (#325 roberttco) — respect the ``retry_after`` field.
        After 24h the entity becomes available again for one re-attempt
        cycle. If the backend still says no, the next failure resets the
        retry-after timestamp. If it now says yes (subscription renewed,
        feature unlocked via OTA), the entity stays available. This
        replaces the pre-v2.5.10 "permanent disable until HA restart"
        behaviour that frustrated users with intermittent backend
        permission grants.
        """
        states = getattr(self, "feature_states", None)
        if not states:
            return False
        state = states.get(vin, {}).get(command)
        if state is None:
            return False
        # v2.5.10 — auto-recovery window. After retry_after passes,
        # surface the entity as available again for one re-attempt.
        if state.retry_after is not None:
            try:
                if datetime.now(tz=timezone.utc) >= state.retry_after:
                    return False  # let the entity re-attempt
            except Exception:  # noqa: BLE001 — defensive
                pass
        if state.supported_by_vehicle is False:
            return True
        if state.entitled_by_account is False:
            return True
        return False

    def get_command_profile(self, vin: str) -> CommandProfile:
        """Return the cached command profile for *vin*, or ``UNKNOWN``.

        Brand clients consult this before dispatching a command so they
        can pick the right URL prefix without re-discovering it on every
        call. ``UNKNOWN`` means "use the brand client's current default"
        and lets the client auto-learn on the first 404.
        """
        profiles: dict[str, CommandProfile] = (
            getattr(self, "vehicle_command_profile", {}) or {}
        )
        return profiles.get(vin, CommandProfile.UNKNOWN)

    def set_command_profile(self, vin: str, profile: CommandProfile) -> None:
        """Cache the detected command profile for *vin*.

        Called by brand clients after a successful endpoint probe (e.g. a
        v1 404 followed by a v2 200 on Audi premium models). Persisted
        only in memory; cheap to re-learn on restart.
        """
        if not hasattr(self, "vehicle_command_profile"):
            self.vehicle_command_profile = {}
        previous = self.vehicle_command_profile.get(vin, CommandProfile.UNKNOWN)
        self.vehicle_command_profile[vin] = profile
        if previous is not profile:
            _LOGGER.info(
                "VW Group Connect: command profile for %s = %s (was %s)",
                mask_vin(vin),
                profile.value,
                previous.value,
            )

    def vehicle_supports_capability(
        self, vin: str, capability_id: str
    ) -> bool | None:
        """Return ``True`` / ``False`` / ``None`` for a capability lookup.

        - ``True``  — capability is present in the cached document and has
          no documented limitations (empty ``status`` array on OLA, or
          ``active=True`` AND ``user-enabled != False`` on Skoda mysmob).
        - ``False`` — capability is present but the backend lists explicit
          limitations, OR the cache is populated and the capability is not
          listed at all (callers can treat both as "do not show entity").
        - ``None``  — no cached document for this VIN yet (e.g. brand has
          no capabilities endpoint, or the prefetch failed). Callers must
          NOT hide entities in this case — the data simply isn't there.

        Conservative on purpose: returns ``None`` for unknown rather than
        guessing. Only an explicit cache hit warrants gating decisions.

        v1.13.0 (#56 Phase 3 prerequisite) — extended schema-tolerance:
        Skoda mysmob uses ``{active, editable, user-enabled, status,
        license-issue, parameters}`` instead of CARIAD-BFF's bare
        ``{id, status}``. This helper now treats:
        - ``status``: empty list / missing → True (CARIAD pattern)
        - ``active``: explicit False → False (Skoda pattern)
        - ``user-enabled``: explicit False → False (Skoda pattern)
        - ``license-issue``: present + truthy → False (Skoda paid feature)
        Mixed cases (e.g. CARIAD vehicle whose response has ``active``
        too) require ALL truthy signals to return True.

        v1.15.0 — additionally tolerates the new transient-state values
        documented in ``skodaconnect/myskoda/models/capability.py`` post
        PR #533: ``INSUFFICIENT_BATTERY_LEVEL``, ``LOCATION_DATA_DISABLED``,
        ``VEHICLE_DISABLED`` are status entries that mean "currently
        can't" (not "permanently can't"). They still count as "gated
        right now" — but logged so a future surface-feature can show
        the user "your battery is too low to start climate" instead of
        the entity just disappearing. Also tolerates the new top-level
        ``errors[]`` block on capabilities responses (introduced in
        myskoda PR #543) — explicit error means False without crashing.
        """
        caps = getattr(self, "vehicle_capabilities", {}).get(vin)
        if not isinstance(caps, dict):
            return None
        # v1.15.0 — top-level ``errors`` array on capabilities response
        # (myskoda PR #543). When the whole capabilities document failed
        # to load (MISSING_RENDER / UNAVAILABLE_SERVICE_PLATFORM_CAPABILITIES
        # / UNAVAILABLE_SOFTWARE_VERSION), bail to ``None`` so we don't
        # falsely gate every entity.
        if isinstance(caps.get("errors"), list) and caps["errors"]:
            return None
        # Both forms of the document are read: a list of entries, or an
        # object keyed by capability id (Volkswagen and Audi).
        items = _capability_entries(caps)
        if items is None:
            return None
        for entry in items:
            if entry.get("id") != capability_id:
                continue
            # Skoda extra signals — explicit False on active/user-enabled
            # OR a non-empty license-issue means the capability is gated.
            if entry.get("active") is False:
                return False
            if entry.get("user-enabled") is False:
                return False
            if entry.get("license-issue"):
                return False
            status = entry.get("status")
            # Empty list / missing → fully usable. Anything in status[] is
            # a limitation. v1.15.0 known status enum values:
            # ``DEACTIVATED``, ``LICENSE_REQUIRED``, ``UNSUPPORTED``,
            # ``INSUFFICIENT_BATTERY_LEVEL``, ``LOCATION_DATA_DISABLED``,
            # ``VEHICLE_DISABLED``, ``NOT_ACTIVATED``. All of them mean
            # "right now no" — we treat them uniformly as gated. Future
            # work could distinguish transient (battery, location) vs
            # permanent (license) for richer UX hints.
            return not bool(status)
        # Cache is populated but capability isn't listed — explicit absence.
        return False

    def read_capability_hidden(
        self, vin: str, capability: "str | tuple[str, ...]"
    ) -> bool:
        """Soft capability gate for READ entities (v4.0.0 grounding wave).

        Returns ``True`` only when a capability-tagged read entity should be
        HIDDEN — i.e. the capabilities document is loaded AND every advertised
        variant of ``capability`` is explicitly absent/limited (``False``).
        Unknown (``None`` — no cache / failed prefetch) or supported (``True``)
        never hides, so a missing or stale capabilities document can never
        remove a working sensor. A tuple is "supported if the car advertises
        ANY variant" (mirrors ``cap_id_for`` platform-variant semantics).

        Read platforms consult this ONLY for descriptions that set the optional
        ``capability`` field; descriptions without it keep the existing
        data-presence gate untouched (zero behaviour change for current
        entities).
        """
        caps = capability if isinstance(capability, tuple) else (capability,)
        results = [self.vehicle_supports_capability(vin, c) for c in caps]
        # Hide only when the doc is loaded and NO variant is supported/unknown.
        return bool(results) and all(r is False for r in results)

    def capability_gating_reason(
        self, vin: str, capability_id: str
    ) -> tuple[str, str] | None:
        """Return ``(category, human_reason)`` for WHY a capability is gated.

        Companion to ``vehicle_supports_capability`` — it does NOT change the
        gating decision, only explains it. Reads the same cached capabilities
        document and decodes the capability's ``status`` array (or, for Skoda,
        its ``license-issue`` / ``active`` / ``user-enabled`` flags) into a
        legible reason via ``_capability_status``. Returns ``None`` when there
        is nothing to explain (no cache, capability usable, or absent with no
        status detail). Never raises — pure read of cached data.
        """
        from .cariad._capability_status import (  # noqa: PLC0415
            capability_status_reason,
        )

        caps = getattr(self, "vehicle_capabilities", {}).get(vin)
        items = _capability_entries(caps)
        if items is None:
            return None
        for entry in items:
            if entry.get("id") != capability_id:
                continue
            reason = capability_status_reason(entry.get("status"))
            if reason is not None:
                return reason
            # Skoda mysmob expresses gating via flags, not a status array —
            # synthesise the equivalent status tokens and reuse the decoder.
            synth: list[str] = []
            if entry.get("license-issue"):
                synth.append("licenseRequired")
            if entry.get("active") is False:
                synth.append("deactivated")
            if entry.get("user-enabled") is False:
                synth.append("disabledByUser")
            return capability_status_reason(synth)
        return None

    def command_gating_reason(
        self, vin: str, command_id: str
    ) -> tuple[str, str] | None:
        """``capability_gating_reason`` keyed by integration command-id.

        Translates the command-id to the brand's capability-id (same lookup as
        ``command_capability_supported``) and returns the decoded gating reason,
        so a failed command can tell the user *why* instead of a bare 404.
        """
        from .cariad._capabilities import cap_id_for  # noqa: PLC0415

        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            return None
        cap_id = cap_id_for(brand, command_id) if brand else None
        if cap_id is None:
            return None
        if isinstance(cap_id, tuple):
            # First variant that carries a decoded gating reason wins.
            for c in cap_id:
                reason = self.capability_gating_reason(vin, c)
                if reason is not None:
                    return reason
            return None
        return self.capability_gating_reason(vin, cap_id)

    async def _refresh_mbb_command_capabilities(self) -> None:
        """v2.20.0 — warm the per-VIN MBB operationList so the command
        pre-test (``_mbb_command_capability``) has authoritative data.

        Reads the operationList through the armed MBB command connector, whose
        durable bearer reaches the rolesrights plane (data reads are ACL-closed
        but operationList/SecToken are open). The client caches it 12 h per VIN,
        so calling this every refresh is cheap (cache hit) yet retries a VIN
        whose earlier fetch failed. Fail-soft: a VIN we can't fetch simply keeps
        no proof, and under the strict policy its command entities stay hidden
        until a later refresh succeeds."""
        cmd = _mbb_command_channel_client(self)
        if cmd is None:
            return
        getter = getattr(cmd, "_get_mbb_operationlist", None)
        if getter is None:
            return
        vins = list(getattr(cmd, "_mbb_manual_vins", None) or [])
        if not vins:
            with self._vehicles_lock:
                vins = list(self.vehicles.keys())
            # #1434 — called every cycle from both _poll_loop() and
            # _async_update_data(); without this, a user-disabled vehicle's
            # MBB operationList kept getting warmed even though it's supposed
            # to stay fully quiet. _mbb_manual_vins (explicit opt-in list)
            # deliberately bypasses this filter.
            vins = self._active_vins(vins)
        for vin in vins:
            if not vin:
                continue
            # #584/#1150 — a VIN with the definitive no-legacy verdict can never use
            # the MBB command channel, so stop re-hitting the gateway warm-up for it
            # every poll. (The 12h per-VIN cache already suppresses the HTTP call
            # within a session; this makes the skip explicit and covers a cache reset.)
            if vin in getattr(cmd, "mbb_no_legacy_vins", ()):
                continue
            try:
                await getter(vin, for_command=True)
            except Exception:  # noqa: BLE001
                # fail-soft — strict gate keeps this VIN's commands hidden
                pass

    def command_method_available(self, command_id: str) -> bool:
        """v3.0.0a1 — does the active client implement this command?

        Separate from ``command_capability_supported`` on purpose: that answers
        a BACKEND capability question, this answers a CLIENT-method question.
        The dispatcher calls ``getattr(self._cariad_client, command_id)``, so a
        command whose method is absent could only ever raise AttributeError on
        press (the "Unexpected exception" traceback class). Command-entity spawn
        sites gate on this in addition to the capability check, mirroring the
        long-standing guard in ``switch.py``. Matters for the companion (ADB)
        client, which implements only climate + charge, and (#2122) for the
        network clients built on ``CariadBaseClient``: there ``supports_command``
        counts a command the client only inherits as the base-class placeholder
        (``raise NotImplementedError``) as missing.
        A missing/None client returns True so setup-time entity creation before
        the client is built is unaffected (capability check still applies).
        """
        client = getattr(self, "_cariad_client", None)
        if client is None:
            return True
        supports = getattr(client, "supports_command", None)
        if callable(supports):
            return bool(supports(command_id))
        return hasattr(client, command_id)

    def command_capability_supported(
        self, vin: str, command_id: str
    ) -> bool | None:
        """v1.13.0 (#56 Phase 3) — translate command-id → capability-id
        per brand and return capability support status.

        Used by platform ``async_setup_entry`` functions to filter
        command-bound entities BEFORE creation:

            if coordinator.command_capability_supported(vin, "command_flash") is False:
                continue  # don't register this entity
            entities.append(VagFlashButton(coordinator, vin))

        Tri-state semantics intentional:
        - ``True``  → backend confirms capability supported
        - ``False`` → backend confirms capability missing/limited (HIDE)
        - ``None``  → cache empty / brand without capability map / unknown
                      → DON'T hide (Phase 2 catches it post-failure)

        Pattern matches the existing ``vehicle_supports_capability`` API
        but adds the brand → cap-id lookup so platforms don't need to
        know brand-specific capability vocabulary themselves.

        v2.2.0 PR #5 — additionally consults the MY/Platform quirk
        table (``cariad/_my_quirks.py``) for known-broken firmware
        combinations the backend STILL advertises as supported (e.g.
        CUPRA Born MY24-MY25 unlock — pycupra #79). If quirks
        suppress the command, returns False BEFORE the backend-cap
        check so platforms hide the entity even on accounts where
        the backend lies about capability.
        """
        from .cariad._my_quirks import is_command_suppressed  # noqa: PLC0415

        brand = ""
        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            return None
        if not brand:
            return None

        # v2.2.0 — MY-quirk check FIRST. If a known-broken firmware
        # suppresses this command, no point asking the backend.
        # Defensive ``getattr`` because some unit-tests construct the
        # coordinator via ``__new__`` without populating ``vehicles``.
        vehicles_map = getattr(self, "vehicles", None) or {}
        vehicle = vehicles_map.get(vin) or {}
        if is_command_suppressed(
            brand,
            vehicle.get("model"),
            vehicle.get("model_year"),
            command_id,
        ):
            return False

        # v2.20.0 — durable-MBB command pre-test. When commands route through
        # the MBB channel the BFF capability cache is empty, so gate strictly on
        # the MBB operationList instead. Returns None for non-MBB cars so they
        # fall through to the CARIAD-BFF capability gate below unchanged.
        mbb_gate = _mbb_command_capability(self, vin, command_id)
        if mbb_gate is not None:
            # #2161 — on an Audi entry whose normal path can send commands, a
            # command is shown when EITHER path offers it: the Car-Net list may
            # hide a command the normal path offers (e.g. BFF-only ones).
            if (
                mbb_gate is False
                and _audi_normal_path_live(self)
                and _bff_command_capability(self, vin, brand, command_id) is True
            ):
                return True
            return mbb_gate
        # #2765 — Škoda official public-API channel: when it is this entry's only
        # command path (read-only portal + key), it decides which commands exist —
        # the six it implements are shown, the rest hidden. Returns None otherwise,
        # so a working-mysmob Škoda falls through to the BFF capability gate below
        # unchanged.
        official_gate = self._skoda_official_command_capability(vin, command_id)
        if official_gate is not None:
            return official_gate
        return _bff_command_capability(self, vin, brand, command_id)

    def window_heating_rests_on_climatisation(self, vin: str) -> bool:
        """#2268 — True when the only sign of window heating is climatisation.

        The Volkswagen and Audi capability list has no window heating id of
        its own; the switch is offered on ``climatisation``. This is True when
        that list confirms ``climatisation``, does not list ``windowHeating``,
        and the entry has no Car-Net command channel (its service list decides
        there, also while it is missing, and its cars may report no state at
        all). The switch then needs a reported window heating state as well.
        """
        from .cariad._capabilities import cap_id_for  # noqa: PLC0415

        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            return False
        cap_id = cap_id_for(brand, "command_start_window_heating")
        if not isinstance(cap_id, tuple) or "climatisation" not in cap_id:
            return False
        if _mbb_command_channel_client(self) is not None:
            return False
        if self.vehicle_supports_capability(vin, "windowHeating") is True:
            return False
        return self.vehicle_supports_capability(vin, "climatisation") is True

    # v2.8.0 quick win E — declared vs observed capability snapshot.
    #
    # When a user reports "my Audi doesn't have a charging sensor" the
    # diagnostics dump previously told us what the vehicle reported but
    # not what the integration *expected* the brand to support. Without
    # the expected-baseline we couldn't distinguish:
    #   (a) brand never supported it (declared=False)
    #   (b) vehicle does not have it on this trim (declared=True,
    #       observed=False, but no parser hit on ANY VIN)
    #   (c) parser broke (declared=True, observed=False, ran fine before)
    #
    # The snapshot returns the declared baseline (from
    # _capabilities.DECLARED_CAPABILITIES) alongside the observed signal
    # for each capability (whichever VehicleData field is the canonical
    # surface for that capability is non-None on at least one VIN). The
    # ``drift`` list is the diagnostics shortcut: any capability where
    # declared=True but observed=False on every known VIN.
    #
    # Mapping capability key -> VehicleData field name to check. The
    # field-name is the canonical "this capability has parsed at least
    # once" signal — when the parser populates it on a real poll, we
    # know the integration's pipeline understood the response. Push and
    # auth capabilities don't have a VehicleData field; they're checked
    # against the coordinator's push-manager slots / token strategy.
    _CAPABILITY_FIELD_MAP: dict[str, tuple[str, ...]] = {
        "auxiliary_heating": ("aux_heating_active",),
        "charging": ("battery_soc", "charging_state", "is_charging"),
        "climatisation": ("climatisation_state", "climatisation_active"),
        "trip_statistics": (
            "last_trip_avg_speed_kmh",
            "last_trip_distance_km",
            "lifetime_distance_km",
        ),
        "brake_service": ("service_due_in_days", "service_due_at"),
    }

    def _observe_capability(self, capability: str) -> bool:
        """Return True if the integration has observed this capability.

        For vehicle-data capabilities, scan every VIN's most-recent dict
        and return True if any mapped field is non-None.

        For push/auth capabilities, inspect coordinator-level state
        (push-manager slots, persisted token strategy).
        """
        # Push channels live on the coordinator instance directly.
        if capability == "ola_push":
            # OLA push is wired through the SEAT/CUPRA FCM manager today
            # — there's no separate slot. Treat the cupra_seat_push
            # manager being live as the observed signal.
            return getattr(self, "_cupra_seat_push", None) is not None
        if capability == "fcm_push":
            return (
                getattr(self, "_audi_vw_push", None) is not None
                or getattr(self, "_cupra_seat_push", None) is not None
            )
        if capability == "mqtt_push":
            return getattr(self, "_skoda_push", None) is not None
        if capability == "dag_login":
            client = getattr(self, "_cariad_client", None)
            if client is None:
                return False
            tokens = getattr(client, "_tokens", None)
            strategy = getattr(tokens, "strategy", "") if tokens else ""
            # data_act_portal / device_grant(_portal) all flow through the
            # browser-based DAG/IDP path (v2.6.0+).
            #
            # ``hybrid_full`` used to be listed here as a fourth. It was never
            # a strategy any sign-in writes: the hybrid flow takes it as a
            # keyword and stamps nothing, so its token set carries the empty
            # default. Comparing against it could only ever be False, and this
            # observation reported one capability short for those entries.
            # The same dead value also gated a recovery watchdog, which is why
            # tests/test_strategy_labels_are_paired.py now pins every consumed
            # label against the ones the code can actually produce.
            return strategy in (
                "data_act_portal", "device_grant", "device_grant_portal",
            )

        # Vehicle-data capabilities: scan VINs for a non-None field.
        fields = self._CAPABILITY_FIELD_MAP.get(capability)
        if not fields:
            # Unknown capability key — no observation possible. Returning
            # False is the safe default; drift detection will then flag
            # it only if declared=True (which is the caller's intent).
            return False
        vehicles_map = getattr(self, "vehicles", None) or {}
        for vdata in vehicles_map.values():
            if not isinstance(vdata, dict):
                continue
            for field_name in fields:
                if vdata.get(field_name) is not None:
                    return True
        return False

    def capabilities_snapshot(self) -> dict[str, dict[str, dict[str, Any] | list[str]]]:
        """Return declared + observed capabilities for this coordinator's brand.

        Shape (compatible with multi-entry diagnostics aggregation):

            {
                "<brand>": {
                    "declared": {"auxiliary_heating": True, ...},
                    "observed": {"auxiliary_heating": True, ...},
                    "drift": ["climatisation"],
                },
            }

        A brand without an entry in ``DECLARED_CAPABILITIES`` (e.g. a
        future brand that ships before the table is updated) still
        produces a well-formed snapshot: ``declared`` is an empty dict,
        ``observed`` runs as normal against whatever capability keys
        the runtime knows about, ``drift`` is always an empty list.

        ``drift`` lists capabilities the integration *expected* (declared=True)
        but did NOT observe on any known VIN this coordinator owns.
        Useful as a Repairs-flow trigger and a debug shortcut in the
        diagnostics dump.
        """
        from .cariad._capabilities import DECLARED_CAPABILITIES  # noqa: PLC0415

        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            brand = ""

        declared = DECLARED_CAPABILITIES.get(brand, {})

        # Observed runs over the union of declared keys plus everything
        # the field-map knows about — that way a parser populating a
        # field for a brand that hasn't declared it yet still surfaces.
        observed_keys = set(declared.keys()) | set(self._CAPABILITY_FIELD_MAP.keys())
        # Also include push/auth keys explicitly so an unknown-brand
        # snapshot still surfaces them when active.
        observed_keys |= {"ola_push", "fcm_push", "mqtt_push", "dag_login"}
        observed = {
            key: self._observe_capability(key) for key in sorted(observed_keys)
        }

        # Push/auth channels are opt-in RUNTIME state, not vehicle
        # capabilities — push is off by default and can be attestation-walled,
        # so "declared but not observed" is the NORMAL resting state for them
        # and would otherwise show a permanent false "capability drift" in
        # diagnostics. Vehicle-data capabilities stay in scope: a declared data
        # field that never shows up IS worth surfacing.
        _runtime_channel_keys = {"ola_push", "fcm_push", "mqtt_push", "dag_login"}
        drift = sorted(
            key
            for key, declared_value in declared.items()
            if declared_value is True
            and observed.get(key) is False
            and key not in _runtime_channel_keys
        )

        return {
            brand: {
                "declared": dict(declared),
                "observed": observed,
                "drift": drift,
            },
        }

    async def refresh_capabilities(self, vin: str, force: bool = False) -> None:
        """Best-effort fetch of the per-VIN capabilities document.

        Failure is logged at debug and never blocks setup or polling. The
        cache stays as-is on error so we don't lose previously known data.
        Only SEAT/CUPRA's OLA endpoint is implemented in this PR; other
        brands return silently from the client side.
        """
        # v2.12.7 — in EU Data Act portal mode the BFF capabilities endpoint
        # is unreachable (the portal sentinel token isn't a real BFF token),
        # so the call always 400s with "missing or invalid auth header".
        # Skip it to drop the debug-log noise; the portal serves its own
        # field set. Gated on the portal STRATEGY specifically (not the
        # broader read-only flag) so a user-toggled read-only native session
        # — which still has a real token — keeps fetching capabilities.
        portal_strategy = getattr(
            getattr(self._cariad_client, "_tokens", None), "strategy", ""
        )
        # v2.15.0 — the durable MBB strategy has no BFF capabilities endpoint
        # and its bearer must not be sent to the dead CARIAD BFF host; skip it
        # the same way the portal strategies are skipped.
        if portal_strategy in ("data_act_portal", "device_grant_portal", "mbb"):
            return
        if not force and self.is_capabilities_cache_fresh(vin):
            return
        client = self._cariad_client
        if client is None or not hasattr(client, "get_capabilities"):
            return
        try:
            data = await client.get_capabilities(vin)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Capabilities fetch failed for %s: %s",
                mask_vin(vin),
                type(err).__name__,
            )
            # Škoda retries this from the poll: without a timestamp a failing
            # fetch would run on EVERY poll. The cache keeps what it had; the next
            # try waits for the TTL like a successful one.
            if not hasattr(self, "_capabilities_fetched_at"):
                self._capabilities_fetched_at = {}
            self._capabilities_fetched_at[vin] = datetime.now(tz=timezone.utc)
            return
        if not isinstance(data, dict):
            return
        if not hasattr(self, "vehicle_capabilities"):
            self.vehicle_capabilities = {}
        if not hasattr(self, "_capabilities_fetched_at"):
            self._capabilities_fetched_at = {}
        # An empty answer (204, or a body that was not JSON) must not replace a
        # document we already hold: Škoda refreshes this daily from the poll, and
        # one such answer would blank workshop mode and the service rows for a
        # whole TTL. Keep the old one; the timestamp still moves, so the next try
        # waits for the TTL instead of running on every poll.
        if data or not self.vehicle_capabilities.get(vin):
            self.vehicle_capabilities[vin] = data
        self._capabilities_fetched_at[vin] = datetime.now(tz=timezone.utc)
        _LOGGER.debug(
            "Capabilities cached for %s (%d entries)",
            mask_vin(vin),
            len(data),
        )

    # ── v1.20.0 Bundle 2 Phase A — Skoda static info 24h cache ───────────
    _STATIC_INFO_REFRESH_INTERVAL = timedelta(hours=24)
    _STATIC_INFO_BRANDS = ("skoda",)  # mysmob only — CARIAD/OLA equivalents TBD

    def is_static_info_cache_fresh(self, vin: str) -> bool:
        """Return True if static-info was fetched within last 24h."""
        if not hasattr(self, "_static_info_fetched_at"):
            return False
        last = self._static_info_fetched_at.get(vin)
        if last is None:
            return False
        return (datetime.now(tz=timezone.utc) - last) < self._STATIC_INFO_REFRESH_INTERVAL

    async def refresh_static_info(self, vin: str, force: bool = False) -> None:
        """v1.20.0 Bundle 2 Phase A — fetch + cache vehicle-information +
        equipment endpoints for ``vin``.

        Same best-effort pattern as ``refresh_capabilities``: errors
        logged at debug, never blocks. Cache stays on error. Only
        Skoda's mysmob backend is wired in this release.
        """
        brand = (self.entry.data.get(CONF_BRAND) or "").lower()
        if brand not in self._STATIC_INFO_BRANDS:
            return
        if not force and self.is_static_info_cache_fresh(vin):
            return
        client = self._cariad_client
        if client is None or not hasattr(client, "get_vehicle_static_info"):
            return
        try:
            data = await client.get_vehicle_static_info(vin)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Static info fetch failed for %s: %s", mask_vin(vin), type(err).__name__,
            )
            return
        if not isinstance(data, dict):
            return
        if not hasattr(self, "vehicle_static_info"):
            self.vehicle_static_info: dict[str, dict[str, Any]] = {}
        if not hasattr(self, "_static_info_fetched_at"):
            self._static_info_fetched_at: dict[str, datetime] = {}
        self.vehicle_static_info[vin] = data
        self._static_info_fetched_at[vin] = datetime.now(tz=timezone.utc)
        info = data.get("info") or {}
        equip = data.get("equipment") or []
        _log_model, _log_year = _static_info_model_year(info)
        _LOGGER.debug(
            "Static info cached for %s — model=%r, year=%r, equipment=%d",
            mask_vin(vin),
            _log_model,
            _log_year,
            len(equip),
        )

    # ── v1.14.0 (#24) — Trip Statistics 1h cache + parser ────────────────
    _TRIP_STATS_REFRESH_INTERVAL = timedelta(hours=1)
    _TRIP_STATS_BRANDS = ("audi", "volkswagen")  # CARIAD-BFF only
    _RECENT_TRIPS_LIMIT = 5  # how many trips to keep in extra_state_attributes

    # ── v1.15.0 (#35) — Skoda Charging History 1h cache ────────────────
    _CHARGING_HISTORY_REFRESH_INTERVAL = timedelta(hours=1)
    _CHARGING_HISTORY_BRANDS = ("skoda",)  # mysmob only — CARIAD/OLA TBD
    _RECENT_SESSIONS_LIMIT = 5

    # ── v1.16.0 (#25, #31) — Skoda Charging Profiles 1h cache ────────
    _CHARGING_PROFILES_REFRESH_INTERVAL = timedelta(hours=1)
    # v2.10.0 Group B - SEAT + CUPRA OLA now expose the same shape via
    # /v1/vehicles/{vin}/charging/profiles. ``get_charging_profiles``
    # is wired on SeatCupraClient and returns the same dict that
    # ``_parse_charging_profiles`` expects, so the existing helper
    # works unchanged for both brands.
    _CHARGING_PROFILES_BRANDS = ("skoda", "seat", "cupra")

    async def refresh_trip_statistics(
        self, vin: str, force: bool = False
    ) -> None:
        """v1.14.0 (#24) — Best-effort fetch + parse of CARIAD-BFF trip
        statistics. Failure is logged at debug and never blocks polling.

        Brand-restricted to ``audi`` and ``volkswagen`` (the only brands
        whose backends we've verified to expose ``GET /vehicle/v1/vehicles/
        {vin}/tripstatistics``). Other brands return silently.

        Cache: ``self._trip_stats_fetched_at[vin]`` — refresh only if
        more than 1h has passed since last successful fetch (or
        ``force=True``). Trip data changes rarely (per-ignition-cycle for
        shortTerm, even rarer for longTerm) so polling at the standard
        coordinator interval would waste API calls + subscription quota.

        Capability gate: if Phase 3 (#56) reports
        ``command_trip_stats: False`` for this VIN we skip — saves a
        guaranteed 403 against subscription-less accounts.
        """
        brand = ""
        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            return
        if brand not in self._TRIP_STATS_BRANDS:
            return
        # v2.15.0 — the durable MBB strategy reads via the legacy VSR endpoint
        # and has no BFF trip-statistics equivalent; without this gate the
        # brand-only check would send the MBB bearer to the dead CARIAD BFF
        # host every poll. Skip entirely for MBB entries.
        if getattr(
            getattr(self._cariad_client, "_tokens", None), "strategy", ""
        ) == "mbb":
            return
        if not hasattr(self, "_trip_stats_fetched_at"):
            self._trip_stats_fetched_at: dict[str, datetime] = {}
        if not force:
            last = self._trip_stats_fetched_at.get(vin)
            if last is not None:
                if datetime.now(tz=timezone.utc) - last < self._TRIP_STATS_REFRESH_INTERVAL:
                    return
        # Phase 3 (#56) capability gate — saves a guaranteed 403.
        if self.command_capability_supported(vin, "command_trip_stats") is False:
            return
        client = self._cariad_client
        if client is None or not hasattr(client, "get_trip_statistics"):
            return
        # Fetch shortTerm (per-ignition trips, "Seit Start") and longTerm
        # (since-last-reset aggregates, "Seit Tanken / Gesamt") in parallel.
        try:
            results = await asyncio.gather(
                client.get_trip_statistics(vin, "shortTerm"),
                client.get_trip_statistics(vin, "longTerm"),
                return_exceptions=True,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Trip stats fetch failed for %s: %s", mask_vin(vin), type(err).__name__
            )
            return
        # ``return_exceptions=True`` — drop exceptions to None so the parser
        # treats them as empty responses (keeps stale cache).
        short_resp: Any = (
            results[0] if not isinstance(results[0], BaseException) else None
        )
        long_resp: Any = (
            results[1] if not isinstance(results[1], BaseException) else None
        )
        parsed = _parse_trip_statistics(short_resp, long_resp)
        if not parsed:
            return  # empty response — keep stale cache
        with self._vehicles_lock:
            v = self.vehicles.get(vin)
            if isinstance(v, dict):
                v.update(parsed)
        self._trip_stats_fetched_at[vin] = datetime.now(tz=timezone.utc)
        _LOGGER.debug(
            "Trip stats updated for %s: %d short / %d long term",
            mask_vin(vin),
            parsed.get("_shortterm_count", 0),
            parsed.get("_longterm_count", 0),
        )

    async def refresh_charging_history(
        self, vin: str, force: bool = False
    ) -> None:
        """v1.15.0 (#35) — Best-effort fetch + parse of Skoda mysmob
        charging-history. Brand-restricted to ``skoda``; CARIAD-BFF + OLA
        equivalent endpoints not yet verified (Research 2026-05-02).

        Cache: 1h via ``_charging_history_fetched_at[vin]`` — sessions
        change at most once per day for typical users.
        """
        brand = ""
        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            return
        if brand not in self._CHARGING_HISTORY_BRANDS:
            return
        if not hasattr(self, "_charging_history_fetched_at"):
            self._charging_history_fetched_at: dict[str, datetime] = {}
        if not force:
            last = self._charging_history_fetched_at.get(vin)
            if last is not None:
                if datetime.now(tz=timezone.utc) - last < self._CHARGING_HISTORY_REFRESH_INTERVAL:
                    return
        # Capability gate (#56 Phase 3) — saves a guaranteed 403 for
        # accounts without the charging entitlement.
        if (
            self.command_capability_supported(vin, "command_charging_history") is False
        ):
            return
        client = self._cariad_client
        if client is None or not hasattr(client, "get_charging_history"):
            return
        try:
            resp = await client.get_charging_history(vin)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Charging-history fetch failed for %s: %s", mask_vin(vin), type(err).__name__
            )
            return
        parsed = _parse_charging_history(resp)
        if not parsed:
            return  # empty → keep stale cache
        fields = _history_fields_for(client, parsed)
        with self._vehicles_lock:
            v = self.vehicles.get(vin)
            if isinstance(v, dict):
                v.update(fields)
        self._charging_history_fetched_at[vin] = datetime.now(tz=timezone.utc)
        _LOGGER.debug(
            "Charging-history updated for %s: total %.2f kWh, last session %s",
            mask_vin(vin),
            parsed.get("total_charged_energy_kwh", 0),
            parsed.get("last_charging_session_start", "n/a"),
        )

    # ── v2.31.0 — Škoda pay-at-pump last fill-up (READ-ONLY) 6h cache ──
    _FUELING_REFRESH_INTERVAL = timedelta(hours=6)
    _FUELING_BRANDS = ("skoda",)  # mysmob pay-at-pump product

    async def refresh_fueling(self, vin: str, force: bool = False) -> None:
        """v2.31.0 — best-effort READ of the latest MyŠkoda pay-at-pump fill-up
        (litres / cost / station / fuel type). Škoda-only, 6h cache — fill-ups
        happen at most a couple of times a week.

        READ-ONLY: this never starts or pays for a fueling session (that POST is
        a prohibited financial transaction and no client method for it exists).
        Empty for accounts without pay-at-pump enrolment (most) → the sensors
        never spawn.
        """
        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            return
        if brand not in self._FUELING_BRANDS:
            return
        if not hasattr(self, "_fueling_fetched_at"):
            self._fueling_fetched_at: dict[str, datetime] = {}
        if not force:
            last = self._fueling_fetched_at.get(vin)
            if last is not None and (
                datetime.now(tz=timezone.utc) - last < self._FUELING_REFRESH_INTERVAL
            ):
                return
        client = self._cariad_client
        if client is None or not hasattr(client, "get_latest_fueling"):
            return
        try:
            resp = await client.get_latest_fueling()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Fueling fetch failed for %s: %s", mask_vin(vin), type(err).__name__)
            return
        # Stamp even on empty so a non-enrolled account isn't re-hammered.
        self._fueling_fetched_at[vin] = datetime.now(tz=timezone.utc)
        parsed = _parse_fueling(resp)
        if not parsed:
            return
        with self._vehicles_lock:
            v = self.vehicles.get(vin)
            if isinstance(v, dict):
                v.update(parsed)

    async def refresh_parking(self, vin: str, force: bool = False) -> None:
        """v2.31.0 — best-effort READ of the current/last MyŠkoda pay-to-park
        session (location / cost / start-stop). Škoda-only, 6h cache. READ-ONLY:
        never starts or pays for a parking session (that POST is a prohibited
        financial transaction; no client method for it exists). Empty for
        accounts without pay-to-park enrolment → the sensors never spawn.
        """
        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            return
        if brand not in self._FUELING_BRANDS:  # same brand set (mysmob Škoda)
            return
        if not hasattr(self, "_parking_fetched_at"):
            self._parking_fetched_at: dict[str, datetime] = {}
        if not force:
            last = self._parking_fetched_at.get(vin)
            if last is not None and (
                datetime.now(tz=timezone.utc) - last < self._FUELING_REFRESH_INTERVAL
            ):
                return
        client = self._cariad_client
        if client is None or not hasattr(client, "get_my_parking"):
            return
        try:
            resp = await client.get_my_parking()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Parking fetch failed for %s: %s", mask_vin(vin), type(err).__name__)
            return
        self._parking_fetched_at[vin] = datetime.now(tz=timezone.utc)
        parsed = _parse_parking(resp)
        if not parsed:
            return
        with self._vehicles_lock:
            v = self.vehicles.get(vin)
            if isinstance(v, dict):
                v.update(parsed)

    async def _refresh_skoda_cached(
        self,
        vin: str,
        cache_attr: str,
        method: str,
        takes_vin: bool,
        parse: Any,
        force: bool = False,
    ) -> None:
        """v2.31.0 — shared best-effort Škoda read: brand-gate + 6h cache +
        fetch + parse + merge into ``vehicles[vin]``. Stamps even on empty so a
        non-supported account isn't re-hammered. Never breaks polling."""
        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            return
        if brand not in self._FUELING_BRANDS:
            return
        store = getattr(self, cache_attr, None)
        if store is None:
            store = {}
            setattr(self, cache_attr, store)
        if not force:
            last = store.get(vin)
            if last is not None and (
                datetime.now(tz=timezone.utc) - last < self._FUELING_REFRESH_INTERVAL
            ):
                return
        client = self._cariad_client
        fn = getattr(client, method, None) if client is not None else None
        if fn is None:
            return
        try:
            resp = await (fn(vin) if takes_vin else fn())
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s failed for %s: %s", method, mask_vin(vin), type(err).__name__)
            return
        store[vin] = datetime.now(tz=timezone.utc)
        parsed = parse(resp)
        if not parsed:
            return
        with self._vehicles_lock:
            v = self.vehicles.get(vin)
            if isinstance(v, dict):
                v.update(parsed)

    async def refresh_predictive_maintenance(self, vin: str, force: bool = False) -> None:
        """v2.31.0 — Škoda service reminders (READ-ONLY), 6h cache."""
        await self._refresh_skoda_cached(
            vin, "_pm_fetched_at", "get_predictive_maintenance", True,
            _parse_predictive_maintenance, force,
        )

    async def refresh_departure_timers(self, vin: str, force: bool = False) -> None:
        """v2.31.0 — Škoda configured departure timers (READ-ONLY), 6h cache."""
        await self._refresh_skoda_cached(
            vin, "_dt_fetched_at", "get_departure_timers", True,
            _parse_departure_timers, force,
        )

    async def refresh_consents(self, vin: str, force: bool = False) -> None:
        """v2.31.0 — Škoda mandatory + marketing consent state (READ-ONLY),
        6h cache. Consent CHANGES go through the PATCH/Repair flow, never here."""
        await self._refresh_skoda_cached(
            vin, "_consents_fetched_at", "get_consents", False,
            _parse_consents, force,
        )

    # ── v1.17.1 (Bruno-Collection) — SEAT/CUPRA Battery Care 1h cache ─
    _BATTERY_CARE_REFRESH_INTERVAL = timedelta(hours=1)
    _BATTERY_CARE_BRANDS = ("cupra", "seat")  # OLA only

    async def refresh_battery_care(
        self, vin: str, force: bool = False
    ) -> None:
        """v1.17.1 (Bruno seq 10/11) — Battery Care status + target SoC.

        SEAT/CUPRA-only. Reads two thin endpoints in parallel and merges
        into ``vehicle["battery_care_*"]`` fields. Best-effort: failure
        logged at debug, never blocks polling.

        Cache: 1h via ``_battery_care_fetched_at[vin]`` — battery care
        toggles change at most a few times per year for typical users.
        """
        brand = ""
        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            return
        if brand not in self._BATTERY_CARE_BRANDS:
            return
        if not hasattr(self, "_battery_care_fetched_at"):
            self._battery_care_fetched_at: dict[str, datetime] = {}
        if not force:
            last = self._battery_care_fetched_at.get(vin)
            if last is not None:
                if (
                    datetime.now(tz=timezone.utc) - last
                    < self._BATTERY_CARE_REFRESH_INTERVAL
                ):
                    return
        # Capability gate (#56 Phase 3) — saves a guaranteed 403 for
        # accounts without the charging entitlement.
        if (
            self.command_capability_supported(vin, "command_battery_care_read")
            is False
        ):
            return
        client = self._cariad_client
        if client is None or not hasattr(client, "get_battery_care"):
            return
        try:
            results = await asyncio.gather(
                client.get_battery_care(vin),
                client.get_battery_care_target(vin),
                return_exceptions=True,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Battery-care fetch failed for %s: %s", mask_vin(vin), type(err).__name__
            )
            return
        # ``return_exceptions=True`` — drop exceptions to None so we
        # treat them as empty responses (keeps stale cache). Same
        # pattern as v1.14.0 trip-stats parsing fix.
        status: Any = (
            results[0] if not isinstance(results[0], BaseException) else None
        )
        target: Any = (
            results[1] if not isinstance(results[1], BaseException) else None
        )
        update: dict[str, Any] = {}
        if isinstance(status, dict) and "enabled" in status:
            update["battery_care_enabled"] = bool(status["enabled"])
        if isinstance(target, dict):
            tgt = target.get("targetSocPercentage")
            if isinstance(tgt, (int, float)):
                update["battery_care_target_soc_pct"] = int(tgt)
        if not update:
            return  # both 404'd or empty — keep stale cache
        with self._vehicles_lock:
            v = self.vehicles.get(vin)
            if isinstance(v, dict):
                v.update(update)
        self._battery_care_fetched_at[vin] = datetime.now(tz=timezone.utc)

    async def refresh_charging_profiles(
        self, vin: str, force: bool = False
    ) -> None:
        """v1.16.0 (#25, #31) — Best-effort fetch + parse of Skoda mysmob
        charging-profiles. Brand-restricted to ``skoda``; CARIAD-BFF +
        OLA equivalent endpoints not yet verified (Research 2026-05-02).

        Cache: 1h via ``_charging_profiles_fetched_at[vin]`` — profiles
        change at most a few times per year for typical users (after
        installing a new home charger / configuring a workplace charger).
        """
        brand = ""
        try:
            brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            return
        if brand not in self._CHARGING_PROFILES_BRANDS:
            return
        if not hasattr(self, "_charging_profiles_fetched_at"):
            self._charging_profiles_fetched_at: dict[str, datetime] = {}
        if not force:
            last = self._charging_profiles_fetched_at.get(vin)
            if last is not None:
                if (
                    datetime.now(tz=timezone.utc) - last
                    < self._CHARGING_PROFILES_REFRESH_INTERVAL
                ):
                    return
        # Capability gate (#56 Phase 3) — v1.15.0 cap-id
        # ``command_charging_profiles`` → ``EXTENDED_CHARGING_SETTINGS``.
        if (
            self.command_capability_supported(vin, "command_charging_profiles")
            is False
        ):
            return
        client = self._cariad_client
        if client is None or not hasattr(client, "get_charging_profiles"):
            return
        try:
            resp = await client.get_charging_profiles(vin)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Charging-profiles fetch failed for %s: %s",
                mask_vin(vin),
                type(err).__name__,
            )
            return
        parsed = _parse_charging_profiles(resp)
        if not parsed:
            return  # empty → keep stale cache
        with self._vehicles_lock:
            v = self.vehicles.get(vin)
            if isinstance(v, dict):
                v.update(parsed)
        self._charging_profiles_fetched_at[vin] = datetime.now(tz=timezone.utc)
        _LOGGER.debug(
            "Charging-profiles updated for %s: %d profiles, active=%s",
            mask_vin(vin),
            parsed.get("charging_profiles_count", 0),
            parsed.get("active_charging_profile_name", "none"),
        )

    def async_set_updated_data(self, data: Any) -> None:
        """Fold every enum value onto its options before HA sees the data.

        **#2030 (@Kaputnixx) — the third path.** #1739 put the fold in two
        places, the enrichment step and the cache restore, and its test asserts
        the call is present in both. The docstring of that test claims "EVERY
        path that reaches the platforms", and the claim was wrong: it checks the
        two paths it knows rather than enumerating the paths that exist. There
        are **six** ``async_set_updated_data`` call sites in this module, and
        four of them push ``dict(self.vehicles)`` without enriching.

        One of those four runs on a timer. ``_poll_loop`` calls
        ``_advance_historical_exports`` on every iteration; that imports a
        pending EU-Data-Act export, writes the parsed snapshot straight into
        ``self.vehicles[vin]`` (or gap-fills the current one from it) and pushes.
        The export dialect carries ``plug_state`` and publishes the verbose
        upper-case token, so a Škoda on 5.2.3 got ``'DISCONNECTED'`` handed to a
        sensor whose options are lower-case — 112 ValueErrors in 22 hours at the
        reporter's 12-minute scan interval, the Charging Port entity dead, and a
        reload fixing it only until the next poll. He deduced the existence of
        this path from the symptom before anyone read the code.

        So the fold moves to the one place every path must pass instead of being
        repeated at each producer. That is the difference between a guard that
        covers the sites someone remembered and a guard that cannot be bypassed:
        a seventh call site added next year inherits it for free.

        ``normalize_enum_states`` mutates in place, and the pushes pass a
        *shallow* copy of ``self.vehicles``, so the stored snapshot is cleaned
        too rather than only the copy on its way out — which is what stops the
        raw token from being written back to disk and restored later. Folding an
        already-folded value is a no-op, so the paths that normalise earlier are
        unaffected.
        """
        if isinstance(data, dict):
            for vehicle in data.values():
                if isinstance(vehicle, dict):
                    normalize_enum_states(vehicle)
        super().async_set_updated_data(data)

    async def _async_push_update(self, data: dict, success: bool = True) -> None:
        """Push vehicle data to HA.

        Implements log_when_unavailable: logs once when going offline,
        once when coming back online — never fills logs with repeated errors.
        Also removes stale devices when vehicles disappear from the account.
        """
        if getattr(self, "_shutting_down", False):
            # A poll the unload let finish: HA removes this entry's listeners
            # only after the unload, so a push here would spawn entities on the
            # cleared platform, tied to this dead coordinator (stuck values, and
            # the reloaded entry's twins rejected as duplicate unique ids). The
            # read is already in the vehicle cache the reloaded entry restores.
            return
        if success:
            if not self._was_available:
                _LOGGER.info(
                    "VW Group Connect: vehicle reachable again (%s)",
                    mask_email(self.entry.data.get("username", "")),
                )
                self._was_available = True

            # Remove devices for VINs no longer present in the account
            await self._async_remove_stale_devices(set(data.keys()))

            # b14 (experimental) — feed the state-transition detector ONLY here,
            # on a real data push. The 5 optimistic-echo async_set_updated_data(
            # dict(self.vehicles)) calls must NOT feed it (they'd fire phantom
            # transitions on a command echo). No-op unless a trigger subscribed.
            # getattr-guarded: the hook is purely additive, so a coordinator built
            # without __init__ (test __new__ path) simply skips it.
            _detector = getattr(self, "_transition_detector", None)
            if _detector is not None:
                _detector.feed(data)

            self.async_set_updated_data(data)
            _LOGGER.debug("VW Group Connect: pushed %d vehicle(s) to HA", len(data))
        else:
            if self._was_available:
                _LOGGER.warning(
                    "VW Group Connect: vehicle unreachable — entities set to unavailable (%s)",
                    mask_email(self.entry.data.get("username", "")),
                )
                self._was_available = False
            self.last_update_success = False
            self.async_update_listeners()

    def _prune_absent_vehicles(self, account_vins: set[str], brand: str) -> None:
        """#1628 — drop cached vehicles no longer on the account.

        ``account_vins`` MUST come from a genuine, non-empty account enumeration
        (never a partial/fallback list), so this never removes a real car. Pruning
        stops the deleted car from being polled (the poll loop drives off
        ``self.vehicles``); the pruned VIN then leaves the pushed data and
        :meth:`_async_remove_stale_devices` removes its stale device on the next
        push. Per-VIN sidecar state is dropped too so nothing dangles.
        """
        gone = [
            v for v in list(self.vehicles)
            if not str(v).startswith("_") and str(v) not in account_vins
        ]
        if not gone:
            return
        with self._vehicles_lock:
            for v in gone:
                self.vehicles.pop(v, None)
                self.vehicle_failure_count.pop(v, None)
                self.vehicle_last_good_at.pop(v, None)
                self._optimistic_hold.pop(v, None)
                self._data_act_kickoff_error.pop(v, None)
                self._capabilities_fetched_at.pop(v, None)
        _LOGGER.info(
            "VW Group Connect: %d vehicle(s) no longer on the account pruned "
            "from the cache for %s", len(gone), brand,
        )

    async def _async_remove_stale_devices(self, current_vins: set) -> None:
        """Remove device registry entries for VINs no longer in the account.

        Implements the stale-devices Gold quality scale rule.
        Only removes devices that were previously seen (in coordinator.data)
        but are no longer returned by the API.

        v1.17.0 — when a vehicle disappears from the account (sold,
        ownership transferred, deactivated by manufacturer), raise a
        persistent_notification BEFORE removing the device so the user
        knows why their entities just vanished. Pattern adapted from
        ``upstream/homeassistant-pycupra`` v0.2.14 ("if a previously-
        configured vehicle is not found or is deactivated at startup,
        log a warning and raise a HA notification") — applied here on
        every poll, not just startup, so account changes mid-session
        also surface.
        """
        if not self.data:
            return  # First run — nothing to clean up

        device_reg = dr.async_get(self.hass)
        previous_vins = set(self.data.keys()) - {"_meta"}

        for stale_vin in previous_vins - current_vins:
            device_entry = self._lookup_own_device(device_reg, stale_vin)
            if device_entry is not None:
                _LOGGER.warning(
                    "VW Group Connect: vehicle %s removed from account — "
                    "device + entities will be deleted",
                    mask_vin(stale_vin),
                )
                # v1.17.0 — surface a persistent notification BEFORE
                # the device gets removed so the user knows why their
                # entities just vanished. Best-effort: notification
                # must never block device removal.
                try:
                    from homeassistant.components import persistent_notification  # noqa: PLC0415
                    persistent_notification.async_create(
                        self.hass,
                        message=(
                            f"Das Fahrzeug **{mask_vin(stale_vin)}** ist "
                            f"nicht mehr in deinem VAG-Konto verfügbar "
                            f"({mask_email(self.entry.data.get(CONF_USERNAME, 'unbekannt'))}). "
                            f"Mögliche Ursachen:\n\n"
                            f"- Verkauft / Eigentümerwechsel\n"
                            f"- Connect-Subscription ist abgelaufen\n"
                            f"- Vom Hersteller deaktiviert\n\n"
                            f"Alle Entities + Geräte für diese VIN werden "
                            f"jetzt entfernt. Long-term-Statistik-Historie "
                            f"bleibt erhalten und kann nach erneutem "
                            f"Hinzufügen weiterverwendet werden."
                        ),
                        title="VW Group Connect — Fahrzeug entfernt",
                        notification_id=f"vag_connect_vehicle_removed_{stale_vin}",
                    )
                except Exception:  # noqa: BLE001
                    pass  # Notification is informational only
                device_reg.async_remove_device(device_entry.id)



    async def _enrich(self, data: dict) -> dict:
        """Universal post-processing after every get_status() call.

        Sets fields that every brand should have but individual clients may omit:
        - last_updated_at: always UTC now
        - vehicle_state: derived from is_driving / charging_state / connection
        - is_driving: if not set by client, derive from vehicle_state
        - parking_address / parking_city: reverse geocode if lat/lon available (best-effort)
        """

        # Always stamp when we fetched
        data["last_updated_at"] = datetime.now(tz=timezone.utc)

        # #1055 (@ChristophCaina) — normalize the plug-connection text state so the
        # enum sensor can localize it. Brands emit different casings (Škoda
        # CONNECTED, VW/SEAT connected) and VW/CARIAD occasionally sends an
        # 'invalid'/'unsupported' sentinel. Lowercase it and keep only the two
        # real values; anything else → None (unavailable) rather than an
        # untranslatable raw string. plug_connected (the boolean) is unaffected.
        # #1739 (@awood-ops) — this was a plug_state-only block guarded by
        # ``isinstance(_plug_state, str)``, i.e. a barrier that only inspected the
        # type it already trusted, on only one of the two paths that reach the
        # entities, for only one of the five enum sensors. All three of those were
        # wrong in the same way. ``normalize_enum_states`` folds every enum
        # sensor's value onto its own declared options and is called from the cache
        # restore as well; see its docstring for why the restore path matters.
        normalize_enum_states(data)

        # #1739 (@awood-ops) — on EU Data Act portal entries the portal never
        # delivers the plug_state label, only the boolean plug_connected, so the
        # enum sensor could never hold a value while the cable was demonstrably
        # in (his charging_status read CHARGING_HV_BATTERY and the
        # charging_cable_connected binary sensor read on, from the same poll).
        #
        # Derived ONLY in the positive direction, and that asymmetry is the
        # point. plug_connected has three producers: the plug enum itself (in
        # which case plug_state is already set and this never runs), a
        # German-language negation heuristic on a different signal field, and an
        # inference from an active charging session. Charging proves the cable is
        # in; NOT charging proves nothing, and a missing or re-worded text makes
        # the heuristic False just as readily as a real disconnection does. A
        # "disconnected" out of such a False would be #1403 all over again, and
        # that comment still stands: a definite wrong answer is worse than an
        # absent one. So a False leaves the sensor without a value, which HA
        # renders as unknown — the honest state for "we cannot tell".
        #
        # ``is True`` rather than a truthiness test: the boolean is the contract,
        # and a stray "0"/"no" string must not read as connected.
        if data.get("plug_state") is None and data.get("plug_connected") is True:
            data["plug_state"] = "connected"
            # Provenance, so triage never mistakes the derived label for a
            # portal reading. field_sources is the established map (see
            # _PROVENANCE_MAPS); the "derived:" prefix is new and deliberate.
            _fs = data.get("field_sources")
            if isinstance(_fs, dict):
                _fs["plug_state"] = "derived:plug_connected"

        # Fuel-level % from a user-configured tank capacity + the litres reading.
        # acpp plug&play reports litres, not a %, and the tank size isn't in the
        # feed — so the user supplies it in Options (0 = off, litres only). Only
        # fills fuel_level when the source gave none; never overwrites a real %.
        _tank_cap = self.entry.data.get(CONF_FUEL_TANK_CAPACITY, 0)
        _fuel_l = data.get("fuel_level_liters")
        if (isinstance(_tank_cap, (int, float)) and not isinstance(_tank_cap, bool)
                and _tank_cap > 0 and isinstance(_fuel_l, (int, float))
                and not isinstance(_fuel_l, bool) and _fuel_l >= 0):
            data["fuel_tank_capacity_liters"] = int(round(_tank_cap))
            # A percentage on loan from a held push source is not "a real %"
            # of this car's own channel: the litres are this poll's reading,
            # the held value can be days old. The derived value replaces it,
            # and the held source's entries for the field go with it.
            _fuel_owners = data.get("field_sources")
            _fuel_is_held = (
                isinstance(_fuel_owners, dict)
                and is_held_source(_fuel_owners.get("fuel_level"))
            )
            if data.get("fuel_level") is None or _fuel_is_held:
                data["fuel_level"] = max(
                    0, min(100, int(round(_fuel_l / _tank_cap * 100))))
                if _fuel_is_held:
                    _release_held(data, ["fuel_level"])

        # Battery State of Health. Audi device-grant cars now carry a REAL SoH read
        # from the batteryHealthState BFF job (set upstream in the API layer), so we
        # only ever derive one here as a FALLBACK when the backend gave none — never
        # overwrite the measured value with the estimate. The derived path needs the
        # user's nameplate NET capacity (CONF_BATTERY_NOMINAL_KWH): VW passenger cars
        # ship no SoH field and the official app derives none, and one model name maps
        # to several battery options, so we never guess it. SoH% = current max
        # capacity / nominal. The plausibility band means a nominal only applies to the
        # car it actually fits, so on a multi-car account the others simply get no SoH
        # rather than a wrong one.
        if data.get("battery_soh_pct") is None:
            _soh = _battery_soh_pct(
                data.get("battery_cap_kwh"),
                self.entry.data.get(CONF_BATTERY_NOMINAL_KWH),
            )
            if _soh is not None:
                data["battery_soh_pct"] = _soh

        # v2.22.0 (evcc) — normalized IEC-61851 charge status for the evcc
        # connector (see docs/EVCC.md). Only set for cars that report charging
        # data (EVs); combustion cars leave it unset so no phantom sensor spawns.
        _evcc = evcc_charge_status(data)
        if _evcc is not None:
            data["evcc_charge_status"] = _evcc

        # v1.20.0 Bundle 2 Phase A — Skoda static-info enrichment.
        # If we have a cached vehicle-information + equipment block
        # for this VIN, surface the most-useful fields onto the data
        # dict for HA DeviceInfo + new sensors. Brand-restricted
        # (Skoda only currently). Lazy refresh: trigger a 24h-cache
        # check so the next poll picks up changes (model rename in
        # MyŠkoda app, software update, retrofit).
        vin = data.get("vin")
        if isinstance(vin, str) and vin:
            # #1229 — device model prefers the richest MEDIA name across ALL
            # brands. The marketing long name ("Audi Q4 50 e-tron quattro") is the
            # best label and arrives from two places depending on brand: the vgql
            # image fetch (``_image_data.long_name``, VW/Audi) OR ``media_long_name``
            # (SEAT/CUPRA set it from their own image fetch). Resolve one priority
            # chain — media long → media short → whatever brand-specific model the
            # client already set (Skoda spec title / SEAT factoryModel / Porsche
            # modelName / VW-NA garage / VW carModel). This makes every brand show
            # the long name consistently and stops Audi/VW falling back to the bare
            # brand ("Audi") or a garage nickname. (v2.19.0 was vgql-only.)
            _img_map = getattr(self._cariad_client, "_image_data", None)
            _vimg = _img_map.get(vin) if isinstance(_img_map, dict) else None
            _img_long = getattr(_vimg, "long_name", None) if _vimg else None
            _img_short = getattr(_vimg, "short_name", None) if _vimg else None
            _img_year = getattr(_vimg, "model_year", None) if _vimg else None

            def _first_str(*cands: Any) -> str | None:
                for _c in cands:
                    if isinstance(_c, str) and _c.strip():
                        return _c.strip()
                return None

            _best_model = _first_str(
                _img_long,                     # vgql media long name (VW/Audi)
                data.get("media_long_name"),   # media long name (SEAT/CUPRA)
                _img_short,                    # vgql media short name
                data.get("media_short_name"),  # media short name
                data.get("model"),             # brand-specific model already set
            )
            if _best_model:
                data["model"] = _best_model
            if _img_year and not data.get("model_year"):
                data["model_year"] = _img_year

            # #1229 — surface the render images from _image_data as entities.
            # _image_data carries image_urls for Audi (vgql renderPictures) and now
            # VW (the v2/vehicle-images BFF endpoint); merge them into
            # data["image_urls"], the dict image.py turns into one Image entity per
            # key. SEAT/CUPRA/Skoda feed image_urls their own way; this fills the
            # previously-missing vgql/BFF link (VW showed zero pictures before).
            _vimg_urls = getattr(_vimg, "image_urls", None) if _vimg else None
            if isinstance(_vimg_urls, dict) and _vimg_urls:
                _existing_iu = data.get("image_urls")
                _merged_iu = dict(_existing_iu) if isinstance(_existing_iu, dict) else {}
                for _ik, _iu in _vimg_urls.items():
                    if isinstance(_ik, str) and _ik and isinstance(_iu, str) and _iu:
                        _merged_iu.setdefault(_ik, _iu)
                if _merged_iu:
                    data["image_urls"] = _merged_iu
            static = getattr(self, "vehicle_static_info", {}).get(vin)
            if isinstance(static, dict):
                info = static.get("info") or {}
                equip = static.get("equipment") or []
                # Don't clobber widget-derived license_plate (which
                # is fresher) — only fill if not already set
                if not data.get("license_plate"):
                    plate = info.get("licensePlate")
                    if isinstance(plate, str) and plate:
                        data["license_plate"] = plate
                _static_model, _static_year = _static_info_model_year(info)
                if not data.get("model") and _static_model:
                    data["model"] = _static_model
                if not data.get("model_year") and _static_year:
                    data["model_year"] = _static_year
                if not data.get("software_version") and isinstance(
                    info.get("softwareVersion"), str
                ):
                    data["software_version"] = info["softwareVersion"]
                if isinstance(equip, list):
                    data["equipment"] = equip
                    data["equipment_count"] = len(equip)
                # v1.22.x foundation (myskoda PR #571) — multi-angle
                # composite renders. Parse compositeRenders[].layers[]
                # into a flat dict keyed by lowercased viewPoint, value
                # = highest-order REAL layer URL. Defensive against
                # empty list (older firmware), missing layers (corrupt
                # entries), missing viewPoint (forward-compat unknown
                # types), missing url (backend hiccup).
                renders = static.get("renders") or {}
                if isinstance(renders, dict):
                    composites = renders.get("compositeRenders")
                    if isinstance(composites, list) and composites:
                        flat: dict[str, str] = {}
                        for entry in composites:
                            if not isinstance(entry, dict):
                                continue
                            layers = entry.get("layers")
                            if not isinstance(layers, list) or not layers:
                                continue
                            # Pick the lowest-order REAL layer (order=0
                            # is the base render — additional layers
                            # are overlays we don't surface here).
                            real_layers = [
                                layer for layer in layers
                                if isinstance(layer, dict)
                                and layer.get("type") == "REAL"
                                and isinstance(layer.get("url"), str)
                                and isinstance(layer.get("viewPoint"), str)
                            ]
                            if not real_layers:
                                continue
                            base = min(
                                real_layers,
                                key=lambda layer: layer.get("order", 0)
                                if isinstance(layer.get("order"), int) else 0,
                            )
                            view = base["viewPoint"].lower()
                            flat[view] = base["url"]
                        if flat:
                            data["composite_render_urls"] = flat
                            # v1.24.0 — Merge composite renders into
                            # ``image_urls`` so the unified image-
                            # platform entity-creation path picks them
                            # up via the same "leftover key" branch
                            # that catches CUPRA/SEAT OLA viewPoints.
                            # ``setdefault`` keeps any pre-existing
                            # value (defensive — mysmob does not write
                            # ``image_urls`` directly, but if that
                            # changes upstream, the explicit set wins).
                            existing = data.get("image_urls")
                            merged: dict[str, str] = (
                                dict(existing)
                                if isinstance(existing, dict) else {}
                            )
                            for view, url in flat.items():
                                merged.setdefault(view, url)
                            data["image_urls"] = merged
            # MyŠkoda 8.18.0 — workshop mode, 2G/3G-sunset impact and the
            # per-capability statuses/expiry from the cached garage document.
            # Škoda only: SEAT/CUPRA cache a capability list too, but their own
            # parser owns these keys. A value a client already set wins.
            _is_skoda = str(self.entry.data.get(CONF_BRAND, "")).lower() == "skoda"
            if _is_skoda:
                _garage = _skoda_garage_extras(
                    getattr(self, "vehicle_capabilities", {}).get(vin)
                )
                for _gk, _gv in _garage.items():
                    if data.get(_gk) in (None, []):
                        data[_gk] = _gv
                # MyŠkoda 8.18.0 — factory figures from the 24h-cached static info
                # (no extra request). Same rule: a value a client already set wins.
                _static = getattr(self, "vehicle_static_info", {}).get(vin)
                _spec = _skoda_spec_extras(
                    _static.get("info") if isinstance(_static, dict) else None
                )
                for _sk, _sv in _spec.items():
                    if data.get(_sk) in (None, []):
                        data[_sk] = _sv
            # Trigger lazy 24h cache refresh — if fresh, no-op
            try:
                await self.refresh_static_info(vin)
            except Exception:  # noqa: BLE001
                pass  # Best-effort, never blocks _enrich
            # The garage document was fetched once at startup only; workshop mode
            # changes while HA runs. Same 24h TTL (_CAPABILITIES_TTL), Škoda only
            # so no other brand gains a request.
            if _is_skoda:
                try:
                    await self.refresh_capabilities(vin)
                except Exception:  # noqa: BLE001
                    pass  # Best-effort, never blocks _enrich

        # v1.19.1 — Pycupra-style API quota visibility. Copy the brand-
        # client's last-observed X-RateLimit-Remaining header onto each
        # vehicle's data dict so the coordinator-bound sensor mapping
        # works without a per-VIN lookup. Same value for all vehicles
        # of a given brand (auth cookie is brand-scoped, not VIN-scoped).
        # ``None`` means we've never seen the header (older backend or
        # endpoint) — sensor stays ``unknown`` instead of showing 0.
        client = self._cariad_client
        if client is not None:
            remaining = getattr(client, "last_rate_limit_remaining", None)
            limit = getattr(client, "last_rate_limit_limit", None)
            data["requests_remaining_today"] = remaining
            data["requests_limit_today"] = limit
            data["requests_reset_at"] = getattr(
                client, "last_rate_limit_reset_at", None,
            )

            # v1.19.4 Bundle 1 — Quota-Warning Repair-Issue trigger.
            # Pattern matches v1.13.0 stale-vehicle persistent_notification:
            # idempotent issue creation when threshold crossed, idempotent
            # delete when remaining recovers (e.g. midnight reset).
            #
            # Defensive: only fires when remaining is an actual int (not
            # None = backend doesn't send the header; not MagicMock =
            # existing TestEnrich tests stub the client). Same isinstance
            # check applies to limit so the safe-divide in repairs.py
            # never sees garbage.
            if isinstance(remaining, int):
                from .repairs import (  # noqa: PLC0415
                    raise_issue_quota_low,
                    clear_quota_issue,
                    QUOTA_WARN_THRESHOLD,
                    QUOTA_CRITICAL_THRESHOLD,
                )
                quota_limit = limit if isinstance(limit, int) else None
                if remaining < QUOTA_CRITICAL_THRESHOLD:
                    raise_issue_quota_low(
                        self.hass, self.entry.entry_id,
                        remaining=remaining, limit=quota_limit, critical=True,
                    )
                elif remaining < QUOTA_WARN_THRESHOLD:
                    raise_issue_quota_low(
                        self.hass, self.entry.entry_id,
                        remaining=remaining, limit=quota_limit, critical=False,
                    )
                else:
                    # Quota recovered — clear any stale warning
                    clear_quota_issue(self.hass, self.entry.entry_id)

        # v2.9.0 - VW account-lock detector. The brand client flips
        # ``account_lock_detected`` from inside _refresh_tokens once we
        # see 3 HTTP 423 or 403-with-throttle-marker responses in
        # 30 minutes. Surface as a Repair issue so the user knows why
        # their integration went silent and gets actionable next steps.
        client = getattr(self, "_cariad_client", None)
        if client is not None:
            from .repairs import (  # noqa: PLC0415
                raise_issue_account_locked,
                clear_account_locked_issue,
            )
            if getattr(client, "account_lock_detected", False):
                # Pull the last status from the lock_history if any
                history = getattr(client, "_lock_history", [])
                last_status = history[-1][1] if history else 423
                raise_issue_account_locked(
                    self.hass, self.entry.entry_id,
                    brand=self.entry.data.get("brand", "unknown"),
                    last_status=last_status,
                )
            else:
                clear_account_locked_issue(self.hass, self.entry.entry_id)

        # #1078 — token-refresh storm on the DATA plane. The brand client flips
        # ``refresh_storm_detected`` once the refresh budget trips at the
        # current poll cadence — for a short-token brand (Škoda) that is a
        # polling-frequency problem, not a credential one. Surface an
        # actionable "raise your update interval" Repair instead of the
        # misleading "reauthenticate", and auto-clear it on the next good
        # refresh (the client clears the flag), exactly like the lock above.
        if client is not None:
            from .repairs import (  # noqa: PLC0415
                raise_issue_refresh_interval_too_frequent,
                clear_refresh_interval_issue,
            )
            if getattr(client, "refresh_storm_detected", False):
                brand = self.entry.data.get(CONF_BRAND, "unknown")
                current_min = int(
                    self.entry.options.get(CONF_SCAN_INTERVAL)
                    or self.entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
                )
                # #1115 (starwarsfan / Reluca / christianmhz) — advise an
                # interval that actually beats the configured one AND is
                # selectable (advised_scan_interval clamps to MAX_SCAN_INTERVAL).
                # When the user is already at the ceiling there is no higher value
                # to advise, so suppress the repair rather than telling them to set
                # an interval the picker can't reach — the storm guard already
                # backs the polling off on its own.
                # #1078 — when VW's real per-account budget is visible (the
                # X-RateLimit-Remaining header, already captured on the client),
                # advise from that instead of the blunt guard; falls back to the
                # guard byte-for-byte when the header was never seen.
                import time  # noqa: PLC0415
                advised = advised_scan_interval_from_budget(
                    getattr(client, "last_rate_limit_remaining", None),
                    getattr(client, "last_rate_limit_reset_at", None),
                    time.time(),
                    current_min,
                    brand=brand,
                )
                if advised > current_min:
                    raise_issue_refresh_interval_too_frequent(
                        self.hass, self.entry.entry_id,
                        brand=brand,
                        current=current_min,
                        recommended=advised,
                    )
                else:
                    clear_refresh_interval_issue(self.hass, self.entry.entry_id)
            else:
                clear_refresh_interval_issue(self.hass, self.entry.entry_id)

        # #465 (@TomJonesGreggs) — CAPTURE-age staleness (complementary to the
        # poll-failure watchdog): the poll keeps succeeding and last_updated_at
        # stays fresh, but the car's own data-capture time (last_seen_at) has
        # frozen — a lapsed EU-DA feed presenting days-old data as live. Flag it
        # per VIN once the capture age passes a generous floor (72 h, well past a
        # parked car's sleep heartbeat), auto-clear when a fresher capture lands.
        _vin_sd = data.get("vin")
        if isinstance(_vin_sd, str) and _vin_sd:
            from .repairs import (  # noqa: PLC0415
                STALE_DATA_MIN_AGE_S,
                clear_stale_data_issue,
                raise_issue_stale_data,
            )
            # #2209 - the verdict and the portal health state follow the option;
            # the Repair keeps its own 72 h floor, so a low option never raises
            # it earlier, while a high option holds it back with the verdict.
            _threshold_s = self._stale_threshold_s()
            _repair_threshold_s = max(STALE_DATA_MIN_AGE_S, _threshold_s)
            # #5 (#1431 Lagaff86) — the EU-DA portal ships a fresh data block
            # next to a frozen one, so THIS poll's raw last_seen_at can be the
            # OLDER contested stamp while a newer capture is already recorded.
            # _enrich runs before reconcile in every flow, so self.vehicles still
            # holds the previous (advance-only-held) snapshot: measure the age
            # against the FRESHEST of this poll and that recorded value, so a
            # stale stamp next to a fresh one does not fire a false "N hours old"
            # repair. A genuinely fresher capture (smaller age) still wins and
            # clears the repair; a genuinely frozen feed (both old) still flags.
            # #1917 -- the same comparison also says WHICH field set the winning
            # age and which channel it came from, read from the winning snapshot,
            # so the repair can name them. The age itself is unchanged.
            _prev_snap = (getattr(self, "vehicles", None) or {}).get(_vin_sd)
            _age, _age_field, _age_source = _freshest_capture_age(data, _prev_snap)
            # #465 — automatable twin of the stale-data Repair: a
            # device_class=PROBLEM binary the user can drive automations off,
            # from the SAME capture-age + threshold so the binary and the Repair
            # can never disagree. Brand-agnostic; None (→ entity hidden) for a read
            # that carries no capture timestamp.
            # #1688 (@Datendieb) — a capture timestamp the car itself freezes
            # must not outvote values we can SEE moving. On his Multivan the
            # portal kept delivering (odometer 18987 → 19002, SoC 79 → 45 → 82
            # across one afternoon) while car_captured_* stayed on 28 September,
            # so the age came out at 105 h and the Repair fired on data that was
            # minutes old. We report VW's stamp faithfully; the verdict built on
            # it was the part that was wrong.
            #
            # The rule is deliberately ONE-DIRECTIONAL: changed values PROVE
            # freshness, unchanged values prove nothing. A car parked for days
            # legitimately repeats its readings, and that case must keep relying
            # on the capture age — otherwise a genuinely frozen feed would stop
            # being reported, which is what this Repair exists for.
            _moved = _values_moved(_prev_snap, data)
            if _moved and _age is not None and _age >= _threshold_s:
                _LOGGER.debug(
                    "VW Group Connect %s: capture stamp reads %dh old but %s "
                    "changed since the last poll — not treating as stale (#1688)",
                    mask_vin(_vin_sd), int(_age // 3600), _moved,
                )
            data["data_stale"] = (
                None if _age is None
                else (False if _moved else _age >= _threshold_s)
            )
            if _age is not None and _age >= _repair_threshold_s and not _moved:
                # #1896 — name the car the way the device page names it, from
                # the same helper, so the two cannot drift apart. A warning that
                # says only "***022149" is unactionable on a two-car account:
                # the reporter had an Audi and a Škoda and could not tell which
                # one it meant without looking the VIN up.
                # #2284 — a primary sign-in that failed while a fallback keeps
                # the poll alive is named on the card. ``is True`` and the int
                # check keep a mocked client from reading as a failure.
                _cl = getattr(self, "_cariad_client", None)
                _si_failed = (
                    getattr(_cl, "_primary_signin_failed", False) is True
                )
                _si_status = getattr(_cl, "_primary_signin_status", None)
                if not (
                    isinstance(_si_status, int) and not isinstance(_si_status, bool)
                ):
                    _si_status = None
                raise_issue_stale_data(
                    self.hass, self.entry.entry_id, _vin_sd,
                    masked_vin=mask_vin(_vin_sd), age_hours=int(_age // 3600),
                    car=self._car_label(_vin_sd, data),
                    signin_failed=_si_failed,
                    signin_status=_si_status if _si_failed else None,
                    basis_field=_age_field, basis_source=_age_source,
                )
            else:
                clear_stale_data_issue(self.hass, self.entry.entry_id, _vin_sd)

            # Stage-0 — surface the EU-DA portal feed's health + snapshot age as
            # sensors (see _apply_portal_diagnostics). #2209 — the same helper
            # runs on a poll that brought no data, which republishes the previous
            # snapshot without coming through here.
            if self._apply_portal_diagnostics(data, _age, _threshold_s) is not None:
                # Stage-1 — the one-time historical export lifecycle state, set
                # only while an export is actually in flight (or just finished) so
                # the sensor stays hidden for the majority who never use it.
                _hs = self.historical_export_state(_vin_sd)
                if _hs != "idle":
                    data["historical_export_state"] = _hs

        # Fix #32: Defensive is_charging reset.
        # When plug is disconnected, charging MUST be False regardless of API state.
        # Prevents is_charging staying stuck on "True" after charging ends.
        # On a companion entry only a KNOWN disconnect counts: the app screens
        # never show the plug, so it stays None there, and a None used to force
        # a live charging session to "not charging". Cloud channels keep the
        # original rule, so a poll without the plug block still clears a stuck
        # is_charging.
        _plug = data.get("plug_connected")
        _unplugged = _plug is False if self.is_companion() else not _plug
        if _unplugged and data.get("is_charging"):
            data["is_charging"] = False
            _LOGGER.debug(
                "is_charging reset to False — plug not connected (defensive fix #32)"
            )

        # Derive vehicle_state if not set by client. is_online is TRI-STATE:
        # True (online), False (explicitly offline), or None (unknown — the vw.de
        # authproxy and EU-Data-Act channels never report it; to_dict/asdict keeps
        # the key present as None). #923: the old `not is_online` test read None as
        # falsy and stamped OFFLINE on every VW EU authproxy car even while it was
        # answering reads. Only an explicit False is OFFLINE now; when is_online is
        # unknown and there is no driving/charging signal, leave vehicle_state
        # unset rather than fabricate a state (Hard Rule #8).
        if not data.get("vehicle_state"):
            online = data.get("is_online")
            if online is False:
                data["vehicle_state"] = "OFFLINE"
            elif data.get("is_driving"):
                data["vehicle_state"] = "DRIVING"
            elif data.get("is_charging"):
                data["vehicle_state"] = "CHARGING"
            elif online is True:
                data["vehicle_state"] = "PARKED"
            elif (
                data.get("is_driving") is False
                and data.get("is_charging") is False
            ):
                # Discussion #1415 (@theblarney1) — a portal-fed car never gets
                # here otherwise, and the sensor sat permanently unknown.
                #
                # Reaching this branch already means ``online`` is None: False
                # is taken by the OFFLINE branch at the top and True by the
                # PARKED branch directly above. An explicit ``online is None``
                # here read well and was removed after the mutation check
                # could not make its absence fail — a condition no test can
                # pin is documentation pretending to be logic, so the
                # reasoning is written here instead.
                #
                # The EU Data Act portal sends ``is_online`` ZERO times
                # (measured: no writer for it anywhere in _eu_data_act.py), so
                # ``online`` is always None on such a car, and none of the four
                # branches above could fire. It does send the other two
                # affirmatively — ``is_driving`` True/False from the standstill
                # signal, ``is_charging`` from the charging state — so "not
                # driving and not charging" is a statement the feed actually
                # makes, not an absence being read as a negative.
                #
                # That distinction is why this is ``is False`` and not ``not
                # data.get(...)``. A falsy test would also match None and
                # stamp PARKED on a car that told us nothing, which is exactly
                # the fabrication Hard Rule #8 forbids. With identity checks
                # the last row of the truth table — nothing known at all —
                # still yields unknown.
                #
                # Worth being clear about the scope, because the public
                # diagnosis of this was narrower and wrong: it is not a
                # CUPRA/SEAT problem and not the 403 wall. ``vehicle_state`` is
                # derived here, channel-agnostically, for every brand, so the
                # sensor was unknown on EVERY portal-fed car of every brand.
                data["vehicle_state"] = "PARKED"
            elif data.get("parking_brake_engaged") is True:
                # #2076 (@EcksteinU, ID.3 on the EU Data Act portal) — the
                # maintainer's decision of 2026-12-01, which relaxes the #1415
                # "only clear evidence" rule for exactly this one signal: with
                # no other evidence (online unknown, no driving/charging
                # reading above), an engaged parking brake reads as PARKED.
                # Every branch above keeps priority, and a released or unknown
                # brake still leaves the state unknown. This is an inference
                # from the brake, not a state the car sent, so it is recorded
                # in field_sources. is_driving is left alone.
                data["vehicle_state"] = "PARKED"
                _fs_vs = data.get("field_sources")
                if isinstance(_fs_vs, dict):
                    _fs_vs["vehicle_state"] = "derived:parking_brake_engaged"
            # else: nothing affirmative either way → leave unset (unknown)

        # Derive is_driving from vehicle_state if client didn't set it
        if not data.get("is_driving") and data.get("vehicle_state") == "DRIVING":
            data["is_driving"] = True

        # Reverse geocode parking position — opt-in, privacy-aware (#60).
        # Default OFF: vehicle GPS is sensitive and would otherwise be sent
        # to a third-party service (OpenStreetMap Nominatim) on every poll.
        if self._reverse_geocoding_enabled():
            lat = data.get("latitude")
            lon = data.get("longitude")
            if lat and lon and not data.get("parking_address"):
                try:
                    result = await self._reverse_geocode(float(lat), float(lon))
                    if result:
                        data["parking_address"] = result.get("address")
                        data["parking_city"] = result.get("city")
                except Exception:  # noqa: BLE001
                    pass  # geocoding is optional — never fail an update because of it

        return data

    def _reverse_geocoding_enabled(self) -> bool:
        """Return True if the user explicitly opted into reverse geocoding."""
        # Use direct comparison to True so MagicMock entries in tests don't
        # accidentally evaluate as truthy and trigger an HTTP call.
        options = dict(getattr(self.entry, "options", None) or {})
        data = dict(getattr(self.entry, "data", None) or {})
        return (
            options.get(CONF_ENABLE_REVERSE_GEOCODING, False) is True
            or data.get(CONF_ENABLE_REVERSE_GEOCODING, False) is True
        )

    async def _reverse_geocode(
        self, lat: float, lon: float
    ) -> dict[str, str | None] | None:
        """Reverse geocode lat/lon via Nominatim using HA's shared aiohttp session.

        The coordinate is rounded to 3 decimals (~110m) BEFORE it is used, both
        as the cache key and in the request, so we neither re-query the same
        parking spot every poll nor hand a third party more precision than a
        parking locality needs.
        """
        from homeassistant.helpers.aiohttp_client import (  # noqa: PLC0415
            async_get_clientsession,
        )

        # Lazy initialisation so tests bypassing __init__ still work.
        if not hasattr(self, "_geocode_cache"):
            self._geocode_cache = {}

        # Round ONCE, then use the rounded pair for everything below. Until
        # 5.2.3b1 the rounding reached only the cache key and the request still
        # carried `lat`/`lon` verbatim, so the full-precision parking position
        # of the car went to a third party while this docstring, and PRIVACY.md,
        # promised ~110m (#60 asked for the opt-in precisely because vehicle GPS
        # is sensitive). Blunting the request is the whole point; the cache is a
        # side benefit of using the same value twice.
        q_lat, q_lon = round(lat, 3), round(lon, 3)
        cache_key = (q_lat, q_lon)
        if cache_key in self._geocode_cache:
            return self._geocode_cache[cache_key]

        from aiohttp import ClientTimeout  # noqa: PLC0415

        session = async_get_clientsession(self.hass)
        url = (
            "https://nominatim.openstreetmap.org/reverse"
            f"?lat={q_lat}&lon={q_lon}&format=json&addressdetails=1"
        )
        headers = {"User-Agent": "VAGConnect/1.x (+https://github.com/its-me-prash/vwgroup-connect-ha)"}
        try:
            async with session.get(
                url, headers=headers, timeout=ClientTimeout(total=5)
            ) as resp:
                if resp.status != 200:
                    return None
                payload = await resp.json()
        except Exception:  # noqa: BLE001
            return None

        addr = payload.get("address", {}) if isinstance(payload, dict) else {}
        display = payload.get("display_name", "") if isinstance(payload, dict) else ""
        result = self._compose_parking_location(addr, display)
        self._geocode_cache[cache_key] = result
        return result

    @staticmethod
    def _compose_parking_location(
        addr: dict[str, Any], display: str = ""
    ) -> dict[str, str | None]:
        """Turn a Nominatim address block into ``{address, city}``.

        The parking locality prefers the ``suburb`` so it matches the brand app
        (#1219, @mhanline: the Audi app shows the suburb ``Summer Hill``, not the
        metro ``Sydney``), falling back through broader levels so locales without
        a suburb (e.g. large US metros) never regress to blank. House-number
        placement is locale-specific — en/AU/UK/US write ``12 Main St``, DACH
        writes ``Hauptstraße 12`` — so house-before-road is used only outside the
        German-order countries, leaving existing DE/AT/CH users unchanged.

        #2199 (@bzykcar, Poland): there Nominatim often returns a housing estate
        or a residential area as the suburb or neighbourhood, so the suburb-first
        rule hid the town and the address carried no town at all. For the
        countries in ``_TOWN_FIRST_COUNTRIES`` the locality is the town (city,
        town, village or municipality, the suburb only when none is given) and
        the address is ``<postcode> <town>, <street> <house>``. Every other
        country keeps the #1219 composition unchanged.
        """
        road = addr.get("road") or addr.get("pedestrian") or addr.get("path") or ""
        house = addr.get("house_number") or ""
        suburb = (
            addr.get("suburb")
            or addr.get("neighbourhood")
            or addr.get("borough")
            or addr.get("quarter")
            or addr.get("city_district")
            or ""
        )
        city = (
            addr.get("city")
            or addr.get("town")
            or addr.get("village")
            or addr.get("municipality")
            or ""
        )
        state = addr.get("state") or addr.get("province") or ""
        postcode = addr.get("postcode") or ""

        country_code = str(addr.get("country_code") or "").lower()
        town_first = country_code in _TOWN_FIRST_COUNTRIES
        locality = (city or suburb) if town_first else (suburb or city)
        road_house_order = country_code in _ROAD_HOUSE_COUNTRIES
        if house and road:
            street = f"{road} {house}" if road_house_order else f"{house} {road}"
        else:
            street = house or road

        if town_first:
            town_line = " ".join(p for p in (postcode, locality) if p)
            address = ", ".join(p for p in (town_line, street) if p)
        else:
            state_zip = " ".join(p for p in (state, postcode) if p)
            address = ", ".join(p for p in (street, suburb, state_zip) if p)
        if not address:
            address = locality or (display[:60] if display else "")

        return {"address": address or None, "city": locality or None}

    def _seed_companion_synced_at(self, vins: list[str]) -> None:
        """#968 — start the companion's car sync time from the snapshot.

        The time only moves forward within a run, so starting from the
        restored value keeps a restart or reload from putting it back.
        """
        restore = getattr(self._cariad_client, "restore_synced_at", None)
        if restore is None:
            return
        from homeassistant.util import dt as dt_util  # noqa: PLC0415
        for vin in vins:
            raw = self.vehicles.get(vin, {}).get("companion_app_synced_at")
            seen = raw if isinstance(raw, datetime) else (
                dt_util.parse_datetime(raw) if isinstance(raw, str) else None
            )
            if seen is not None:
                restore(seen)

    def _charge_ledger_for_cache(self) -> dict[str, Any]:
        """#2077 — the counts to save, or the last ones saved.

        The save runs 30 s after it is scheduled. If the client is gone by then
        (shutdown, reload), an empty export must not overwrite the stored count,
        or the next start would count the statistics window again.
        """
        out = _charge_ledger_snapshot(getattr(self, "_cariad_client", None))
        if out:
            self._charge_ledger_last = out
            return out
        last = getattr(self, "_charge_ledger_last", None)
        return last if isinstance(last, dict) else {}

    def _save_vehicle_cache(self) -> None:
        """Persist the last-known-good vehicle snapshot (debounced 30s).

        Portal-safety: strips runtime-only keys and writes the recorded values
        to ``.storage`` so they survive a Home Assistant restart. Scheduled via
        ``async_delay_save`` so it never blocks the poll.
        """
        store = getattr(self, "_vehicle_store", None)
        if store is None:
            return

        def _snapshot() -> dict[str, Any]:
            from .cariad.vehicle_cache import (  # noqa: PLC0415
                account_identity_hash,
                drop_state_to_cache,
                strip_runtime,
            )
            from .const import CONF_VIN  # noqa: PLC0415
            with self._vehicles_lock:
                vehicles = {
                    vin: strip_runtime(v)
                    for vin, v in self.vehicles.items()
                    if vin != "_meta" and isinstance(v, dict)
                }
            return {
                "saved_at": datetime.now(tz=timezone.utc).isoformat(),
                "vehicles": vehicles,
                # #1850 (second round) — the drop-retry budget. Two scalars, no
                # vehicle data; see ``drop_state_to_cache``.
                "drop_state": drop_state_to_cache(
                    getattr(self, "_drop_anchor_high_water", None),
                    getattr(self, "_drop_overdue_streak", 0),
                ),
                # #1973 — the 5xx retry memory (method + path per entry).
                "retry_5xx": _retry_5xx_snapshot(
                    getattr(self, "_cariad_client", None)
                ),
                # #2077 — the Škoda charged-energy count per car (a total and
                # the session keys already in it), so a restart does not count
                # the statistics window a second time.
                "charge_ledger": self._charge_ledger_for_cache(),
                # #1878 — fingerprint of the account this snapshot belongs to, so
                # a reauth onto a DIFFERENT account (same entry id) discards it
                # rather than resurrecting the old account's SoC / position.
                "identity_hash": account_identity_hash(
                    self.entry.data.get(CONF_USERNAME)
                    or self.entry.data.get(CONF_VIN)
                ),
            }

        store.async_delay_save(_snapshot, 30)

    async def _async_update_data(self) -> dict[str, Any]:
        """Manual refresh — fetches fresh status for all known VINs."""
        if not self._started or self._cariad_client is None:
            with self._vehicles_lock:
                return dict(self.vehicles)
        # #584 (2026-07-22, Mattheisen87) — capture the client into a local up
        # front. A Reconfigure runs an unload that sets ``self._cariad_client =
        # None`` mid-flight; without the local, the ``await`` below yields, the
        # attribute is nulled, and the next ``self._cariad_client.get_status``
        # raises ``'NoneType' object has no attribute 'get_status'`` (reported
        # right after Reconfigure). The captured object stays valid (or fails
        # cleanly as a closed session, handled by the except → cached data).
        client = self._cariad_client
        self._push_official_mode(client)  # #1286 — official_only routing (race-safe)
        # P1-5 — attach the opt-in raw-dataset archive hook (no-op when off).
        self._wire_dataset_archive()
        try:
            # v2.20.0 — keep the durable-MBB operationList warm so the command
            # pre-test stays authoritative and a VIN whose earlier fetch failed
            # gets retried (12 h client cache → cache-hit cheap). No-op for
            # non-MBB entries.
            await self._refresh_mbb_command_capabilities()
            # #1434 — this manual-refresh path (triggered by
            # async_request_refresh(), i.e. after every command against ANY
            # vehicle on the account) was completely unfiltered: sending a
            # command to one car re-polled every other car too, including
            # ones the user disabled in HA.
            vins = self._active_vins(list(self.vehicles.keys()))
            results = await asyncio.gather(
                *[client.get_status(vin) for vin in vins],
                return_exceptions=True,
            )
            # v2.18.0 (A1) — same shape as the setup fetch: merge + enrich
            # outside the lock, assign inside.
            #
            # This path runs on every async_request_refresh(), i.e. after every
            # command. It stored the raw primary, so locking the car made its
            # supplementary fields (vw.de odometer, portal SoC, …) blank out
            # until the next poll tick — data we already had, thrown away.
            refreshed: list[tuple[str, dict[str, Any]]] = []
            for vin, result in zip(vins, results):
                if isinstance(result, Exception):
                    # v4.0.0 — hard primary failure on the command-refresh path:
                    # revive from the read-only supplementary channels (EU Data
                    # Act / vw.de) so a two-way BFF outage resumes there
                    # immediately instead of keeping stale data. Fail-soft.
                    _revived = await self._revive_after_hard_failure(vin)
                    if _revived is not None:
                        result = _revived
                if isinstance(result, Exception):
                    _LOGGER.debug("Refresh failed for %s: %s", mask_vin(vin), type(result).__name__)
                    self._drop_stale_held_in_place(vin)
                    continue
                if isinstance(result, VehicleData):
                    # v2.29.x — portal-safety, mirroring the poll path
                    # (coordinator.py:2214/2298). This manual-refresh path runs
                    # after EVERY command (async_request_refresh), so a no-data
                    # result (empty/failed portal ZIP -> no_data=True, all
                    # telemetry None) landed here and clobbered good
                    # SoC/odometer/range with blanks — the residual third member
                    # of the #702 self.vehicles clobber family. Keep
                    # last-known-good VISIBLE when we already hold it; otherwise
                    # reconcile the fresh payload over last-good so a partial
                    # refresh never blanks a field (and a backwards odometer is
                    # rejected). A never-seen VIN still falls through.
                    if getattr(result, "no_data", False) and self.vehicles.get(vin):
                        # v4.7.10 (#465) — parity with the poll loop
                        # (coordinator.py:3999/4027): a no-data primary must
                        # still (a) re-provision the portal data request so
                        # "no data comes in" self-heals, and (b) attempt a
                        # supplementary-channel revive before dropping to
                        # stale-cache. Previously this path bailed straight to
                        # ``continue``, so an entry whose primary went no-data
                        # was revived on the timed poll but NOT on the manual /
                        # post-command refresh. Fail-soft: any error → keep the
                        # last-known-good visible exactly as before.
                        await self._maybe_runtime_data_act_kickoff()
                        revived = await self._revive_from_supplementary(
                            vin, result
                        ) or await self._revive_from_official(vin)  # #2284
                        if revived is None:
                            self._drop_stale_held_in_place(vin)
                            # #2209 — as in the poll loop: the portal's outcome
                            # of this refresh, not the last good poll's.
                            _kept = self.vehicles.get(vin)
                            if isinstance(_kept, dict):
                                self._apply_portal_diagnostics(
                                    _kept, _capture_age_s(_kept),
                                    self._stale_threshold_s(),
                                )
                            continue
                        # revive already ran the supplementary merge over the
                        # empty primary → use it directly (mirror the poll
                        # loop, which does NOT re-merge a revived snapshot).
                        merged = revived
                    else:
                        merged = await self._merge_supplementary(vin, result)
                    data = merged.to_dict()
                    data["_client"] = client
                    enriched = await self._enrich(data)
                    from .cariad.vehicle_cache import reconcile  # noqa: PLC0415
                    enriched, _disc = reconcile(self.vehicles.get(vin), enriched)
                    # v4.7.10 (#465, toglo) — recompute the per-source
                    # connectivity map the SAME fail-soft way the poll loop does
                    # (see ~4160). This command-refresh path had skipped it, so
                    # after every command the connectivity binary_sensors + the
                    # Datenquelle sensor snapped to the last poll's map (or blank
                    # for a never-polled VIN) and flipped back on the next tick.
                    try:
                        enriched["channel_status"] = self._compute_channel_status(
                            vin, enriched
                        )
                    except Exception as exc:  # noqa: BLE001
                        _LOGGER.debug(
                            "channel-status compute skipped (%s)",
                            type(exc).__name__,
                        )
                    refreshed.append((vin, enriched))

            with self._vehicles_lock:
                for vin, data in refreshed:
                    self.vehicles[vin] = self._apply_optimistic_hold(vin, data)
            # v2.14.3 — a mid-poll 401 may have silently re-logged the
            # website-authproxy session (rotating its cookie jar). Persist the
            # fresh cookies so the next restart keeps skipping the OTP prompt.
            # No-op (and cheap) for every non-website-authproxy entry.
            self._persist_website_cookies()
            # v2.25.0 (#966/#632) — same for the SUPPLEMENTARY vw.de channel,
            # whose jar the merge above may also have rotated. Idempotent.
            self._persist_supplementary_cookies()
            # v2.26.0 (ckomma #21) — persist a companion rate-limit backoff if a
            # write during this manual refresh tripped it. No-op otherwise.
            self._persist_companion_rate_limit()
            _LOGGER.debug("VW Group Connect: Manual refresh OK")
            return dict(self.vehicles)
        except Exception as err:  # noqa: BLE001
            # class + status only — raw err str() can carry a VIN-path URL.
            _LOGGER.error(
                "VW Group Connect: Manual refresh failed: %s (status=%s)",
                type(err).__name__, getattr(err, "status", None),
            )
            with self._vehicles_lock:
                return dict(self.vehicles)


    async def async_companion_doors(
        self, vin: str, *, lock: bool, code: str | None = None,
        confirmed: Callable[[], None] | None = None,
    ) -> None:
        """Lock or unlock through the companion app with the typed ``code``.

        The S-PIN is typed into the app each time and is never read from the stored
        config (#968): the API path's stored S-PIN must not be typed into the UI unasked.
        The new state is shown once the app shows it, never before: a car shown as locked
        while it is open is worse than a slow answer. ``confirmed`` runs at that moment.
        """
        spin = code
        if not spin:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="spin_required",
            )

        def shown() -> None:
            if confirmed is not None:
                confirmed()
            self._optimistic_set(vin, {"doors_locked": lock})

        await self._cariad_cmd(
            vin, "command_lock" if lock else "command_unlock", spin=spin, confirmed=shown,
        )

    async def async_lock(self, vin: str) -> None:
        if self.is_companion():
            await self.async_companion_doors(vin, lock=True)
            return
        # SEAT/CUPRA lock requires a SecToken obtained from S-PIN verify.
        # Surface the missing-PIN case before the API call so HA shows a
        # clean translation key rather than a low-level SpinError trace.
        #
        # v1.9.1 (#92): Audi/VW EU also need the S-PIN for lock on premium
        # models (CARIAD BFF returns ``403 spin_error`` otherwise). We pass
        # the configured S-PIN through to ``command_lock``; if it's empty
        # the call still goes through (older/non-premium models that don't
        # enforce S-PIN on lock keep working) but premium models will
        # hit the 403 with ``spinState=DEFINED`` — that's then a clear
        # signal to configure the S-PIN, not an integration bug.
        brand = self.entry.data.get(CONF_BRAND, "").lower()
        spin = self._spin_from_entry(vin)  # #759 — per-VIN override, else shared
        if brand in ("seat", "cupra") and not spin:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="spin_required",
            )
        # v1.11.1 (3B-Part-3) — optimistic UI: assume the lock will succeed
        # so the HA card flips to "locked" immediately. Reverts on failure.
        #
        # v2.18.0 (#759) — seat/cupra added: their command_lock now takes a spin
        # (mirroring their command_unlock, which always has). Before this, the
        # per-VIN S-PIN was resolved and presence-checked above, then dropped
        # here, so seat/cupra lock silently used the shared PIN.
        # v2.31.0 — skoda added: MyŠkoda 8.15.0 migrated lock to v2
        # (AccessRequestDto{spin}), so Škoda lock now accepts + wants the per-VIN
        # S-PIN too. porsche/vw_na still excluded (their command_lock takes no
        # spin — passing it would TypeError).
        cmd_kwargs = (
            {"spin": spin}
            if (brand in ("audi", "volkswagen", "seat", "cupra", "skoda") and spin)
            else {}
        )
        await self._cariad_cmd_optimistic(
            vin, "command_lock",
            optimistic={"doors_locked": True},
            **cmd_kwargs,
        )

    async def async_unlock(self, vin: str) -> None:
        if self.is_companion():
            await self.async_companion_doors(vin, lock=False)
            return
        # v2.17.5 (#759) — per-VIN S-PIN override, else the shared per-entry
        # S-PIN (Options over Data). Same result as before for single-S-PIN setups.
        spin = self._spin_from_entry(vin)
        if not spin:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="spin_required",
            )
        # v1.11.1 (3B-Part-3) — optimistic UI: assume unlock will succeed.
        await self._cariad_cmd_optimistic(
            vin, "command_unlock",
            optimistic={"doors_locked": False},
            spin=spin,
        )

    async def async_unlock_trunk(self, vin: str) -> None:
        """Porsche-only "unlock tailgate" (``TRUNK_UNLOCK``). EXPERIMENTAL.

        Grounding: My Porsche 20.26.37 ships ``TRUNK_UNLOCK`` as a real user
        action (its own action sheet with a security disclaimer, and its own
        ``TrunkCommandStatus`` Idle/Loading/CommandSuccess state machine — so
        the app treats it as an access command in its own right, not as a
        variant of UNLOCK). The command class has the same shape as
        ``UnlockCommand`` and its payload model is ``EmptyPayload{spin}``,
        which is why the client runs the identical S-PIN challenge/response
        protocol. That protocol choice is the grounded assumption, NOT a live
        capture — nobody has fired this at a real car yet.

        Brand gate before anything else: only ``PorscheClient`` implements
        ``command_unlock_trunk``. Dispatching on another brand would surface as
        an ``AttributeError`` deep inside the command pipeline, which reads
        like an integration bug; a ``feature_not_supported`` ServiceValidationError
        says the honest thing instead. Capability gate next (``access``, see
        ``cariad/_capabilities.py``) so a car whose account explicitly lacks
        remote access does not get a doomed command sent to it — tri-state, so
        only an explicit ``False`` blocks.
        """
        brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        if brand != "porsche":
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="feature_not_supported",
                translation_placeholders={"feature": "unlock_trunk"},
            )
        if self.command_capability_supported(vin, "command_unlock_trunk") is False:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="feature_not_supported",
                translation_placeholders={"feature": "unlock_trunk"},
            )
        spin = self._spin_from_entry(vin)  # #759 — per-VIN override, else shared
        if not spin:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="spin_required",
            )
        # No optimistic state: the integration has no trunk-open read field for
        # Porsche, so there is nothing to flip forward and nothing to revert.
        await self._cariad_cmd(vin, "command_unlock_trunk", spin=spin)

    def _ppe_climate_kwargs(self) -> dict[str, Any]:
        """v1.14.0 (#29) — PPE/PPC gate for climate commands.

        User option ``force_ppe_climate`` switches the climate start for Audi
        vehicles on PPC/PPE platforms (Q6 e-tron, A6 e-tron, RS e-tron GT
        Facelift, A3 2024+ PHEV): since #912/#1403 a start that carries no
        setting sends the car's own reported settings, or no body at all when
        the car reports none. VW EU and other brands ignore the option — only
        Audi's CARIAD backend differentiates.

        #912 (2026-07, Audi A6 e-tron PPE — Mirjam9) — this used to live inline
        in ``async_start_climatisation`` only, so the ``start_climate_control``
        service never applied it and kept sending ``targetTemperature`` to a PPE
        car that rejects it. Shared helper now, so every climate entry point
        reads the option the same way and cannot drift apart again.
        """
        brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        if brand not in ("audi", "volkswagen"):
            return {}
        options = dict(getattr(self.entry, "options", None) or {})
        data = dict(getattr(self.entry, "data", None) or {})
        ppe_mode = bool(options.get(CONF_FORCE_PPE_CLIMATE, False))
        if not ppe_mode:
            ppe_mode = bool(data.get(CONF_FORCE_PPE_CLIMATE, False))
        return {"ppe_mode": True} if ppe_mode else {}

    # #922 — per-seat climate pre-conditioning. The choice is a stored setting
    # (four CONFIG switches), not a command: it lives in the entry options,
    # keyed per VIN, and the climate start reads it so turning climate on from
    # the UI or an automation heats exactly the chosen seats. Audi + VW EU only
    # — the rich climate payload carries the zone flags there; other backends
    # drop them (see async_start_climate_control).
    _CLIMATE_SEATS: tuple[str, ...] = ("fl", "fr", "rl", "rr")

    def _climate_seat_option(self, vin: str, pos: str) -> str:
        return f"climate_seat_{pos}_{vin}"

    def _climate_seat_selection(self, vin: str) -> dict[str, bool]:
        # Options THEN data: the options update-listener folds options into data
        # (mirrors _spin_from_entry and the companion read switches).
        options = dict(getattr(self.entry, "options", None) or {})
        data = dict(getattr(self.entry, "data", None) or {})
        return {
            pos: bool(
                options.get(
                    self._climate_seat_option(vin, pos),
                    data.get(self._climate_seat_option(vin, pos), False),
                )
            )
            for pos in self._CLIMATE_SEATS
        }

    def is_climate_seat_on(self, vin: str, pos: str) -> bool:
        return self._climate_seat_selection(vin).get(pos, False)

    def set_climate_seat(self, vin: str, pos: str, enabled: bool) -> None:
        current = dict(self.entry.options or {})
        current[self._climate_seat_option(vin, pos)] = enabled
        self.hass.config_entries.async_update_entry(self.entry, options=current)

    def _is_aux_only(self, vin: str) -> bool:
        """#2394 — the car has an engine pre-heater but no climatisation.

        A petrol car that reports ``auxiliaryHeating`` and no ``climatisation``
        capability 404s on ``climatisation/start`` (seen on petrol A6/S6 cars).
        myAudi drives the pre-heater for it instead. Conservative and tri-state:
        only an *explicit* climatisation ``False`` together with an *explicit*
        aux ``True`` qualifies — unknown (``None``) capabilities never reroute,
        so the common case is untouched.
        """
        return (
            self.command_capability_supported(vin, "command_start_climate") is False
            and self.command_capability_supported(vin, "command_start_aux_heating")
            is True
        )

    async def async_start_climatisation(self, vin: str) -> None:
        # #2394 — aux-only car: route to the pre-heater instead of 404ing on
        # climatisation/start. Checked before the per-seat selection: an
        # aux-only car has no climatisation capability, so the rich per-seat
        # start would 404 the same way.
        if self._is_aux_only(vin):
            await self.async_start_aux_heating(vin)
            return
        # #922 — honour the per-seat selection. Only on Audi/VW EU (the rich
        # payload carries zone flags; the brand guard also keeps a stale option
        # on another backend from recursing through the climate-control
        # fallback). No seat chosen → the plain start, unchanged.
        seats = self._climate_seat_selection(vin)
        if any(seats.values()) and str(
            self.entry.data.get(CONF_BRAND, "")
        ).lower() in ("audi", "volkswagen"):
            await self.async_start_climate_control(
                vin,
                seat_fl=seats["fl"], seat_fr=seats["fr"],
                seat_rl=seats["rl"], seat_rr=seats["rr"],
            )
            return
        # v1.11.1 (3B-Part-3) — optimistic UI: climate flips to active
        # immediately. Backend value will overwrite on next poll if it
        # disagrees (which is rare — start succeeds for entitled VINs).
        cmd_kwargs: dict[str, Any] = self._ppe_climate_kwargs()
        await self._cariad_cmd_optimistic(
            vin, "command_start_climate",
            optimistic={
                "climatisation_state": "VENTILATION",
                "climatisation_active": True,
            },
            **cmd_kwargs,
        )

    async def async_stop_climatisation(self, vin: str) -> None:
        # #2394 — aux-only car: stop the pre-heater, not climatisation.
        if self._is_aux_only(vin):
            await self.async_stop_aux_heating(vin)
            return
        # v1.11.1 (3B-Part-3) — optimistic UI.
        await self._cariad_cmd_optimistic(
            vin, "command_stop_climate",
            optimistic={
                "climatisation_state": "OFF",
                "climatisation_active": False,
            },
        )

    async def async_start_climate_control(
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
    ) -> None:
        """v2.10.0 - rich climate-start with per-seat + mode payload.

        Only applicable for Audi + VW EU (CARIAD BFF accepts the full
        payload). Other brands fall through to the basic
        ``async_start_climatisation`` method - the extra payload fields are
        silently dropped because the OLA / mysmob / PPA backends reject
        them. Coordinator-level optimistic state matches the basic start
        path so the climate sensors flip immediately.
        """
        if self._cariad_client is None:
            _LOGGER.error(
                "VW Group Connect: no CARIAD client - cannot execute "
                "command_start_climate_control"
            )
            return
        brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        if brand in ("audi", "volkswagen"):
            # #912 — the rich-payload service must honour the same PPE gate as
            # the basic start; without it a PPE car (A6 e-tron) always got a
            # targetTemperature in the body and rejected the whole command.
            await self._cariad_cmd_optimistic(
                vin, "command_start_climate_control",
                optimistic={
                    "climatisation_state": "VENTILATION",
                    "climatisation_active": True,
                },
                **self._ppe_climate_kwargs(),
                temp_c=temp_c,
                glass_heating=glass_heating,
                seat_fl=seat_fl,
                seat_fr=seat_fr,
                seat_rl=seat_rl,
                seat_rr=seat_rr,
                climatisation_at_unlock=climatisation_at_unlock,
                climatisation_mode=climatisation_mode,
            )
        else:
            # Fall through to the basic climatisation start for other
            # brands. Extra payload fields are silently dropped because
            # the non-CARIAD backends reject them on the wire.
            await self.async_start_climatisation(vin)

    async def async_start_charging(self, vin: str) -> None:
        # v1.11.1 (3B-Part-3) — optimistic UI. Backend usually
        # transitions through READY_FOR_CHARGING → CHARGING within
        # 5–15 s; we set the final value optimistically.
        await self._cariad_cmd_optimistic(
            vin, "command_start_charging",
            optimistic={"charging_state": "CHARGING", "is_charging": True},
        )

    async def async_stop_charging(self, vin: str) -> None:
        # v1.11.1 (3B-Part-3) — optimistic UI.
        await self._cariad_cmd_optimistic(
            vin, "command_stop_charging",
            optimistic={"charging_state": "NOT_CHARGING", "is_charging": False},
        )

    async def async_flash_lights(
        self, vin: str, duration_s: int = 10, honk: bool = False
    ) -> None:
        # SEAT/CUPRA require the user position in the honk-and-flash payload
        # (HTTP 400 otherwise). Other brands accept and ignore it.
        #
        # ️ [Inference] We pass the **vehicle's** last-known position
        # (cached from the most recent status poll) into the OLA
        # ``userPosition`` field. This is verified to work on the OLA
        # endpoint and matches the pycupra/myskoda implementations.
        # It is NOT verified that the official My SEAT / My CUPRA mobile
        # apps populate this field the same way (they may use phone GPS
        # instead). See ``cariad/api/seat_cupra.py:command_flash`` for
        # the full caveat. Pragmatic fix that passes server validation
        # — semantic correctness against the official apps is unverified.
        vehicle = self.vehicles.get(vin, {})
        await self._cariad_cmd(
            vin,
            "command_flash",
            latitude=vehicle.get("latitude"),
            longitude=vehicle.get("longitude"),
            # #1009 — honoured where the brand's own signal enum grounds them
            # (Volkswagen/Audi carry both; Skoda carries the horn but no
            # duration); brands where the values are not grounded accept and
            # ignore them rather than guessing a wire value.
            duration_s=int(duration_s),
            honk=bool(honk),
        )

    async def async_set_target_soc(self, vin: str, target: int) -> None:
        await self._cariad_cmd(vin, "command_set_target_soc", target=target)

    async def async_set_profile_target_soc(
        self, vin: str, profile_id: int | str, target: int
    ) -> None:
        """v2.31.0 — Škoda per-location target SoC (#25).

        Sets the target SoC of ONE charging profile (e.g. the profile active at
        the car's current GPS, ``currentVehiclePositionProfile``), distinct from
        the global ``set_target_soc``. The client echoes the whole profile back.
        """
        await self._cariad_cmd(
            vin, "command_set_profile_target_soc",
            profile_id=profile_id, target=target,
        )

    async def async_set_seat_heating(
        self,
        vin: str,
        front_left: bool | None = None,
        front_right: bool | None = None,
        rear_left: bool | None = None,
        rear_right: bool | None = None,
    ) -> None:
        """v2.31.0 — Škoda per-seat heating. Only the seats given are changed."""
        await self._cariad_cmd(
            vin, "command_set_seat_heating",
            front_left=front_left, front_right=front_right,
            rear_left=rear_left, rear_right=rear_right,
        )

    async def async_set_battery_care(self, vin: str, enabled: bool) -> None:
        """v2.18.0 — toggle battery-care (preservation) mode.

        The read side has shipped since v2.10.0 (``refresh_battery_care``
        fills ``battery_care_enabled`` + ``battery_care_target_soc_pct``) and
        the brand client has had the command just as long — nothing was ever
        wired between them, so the state was visible but not settable.
        """
        await self._cariad_cmd_optimistic(
            vin, "command_set_battery_care",
            optimistic={"battery_care_enabled": enabled},
            enabled=enabled,
        )

    async def async_set_battery_care_target(self, vin: str, target_pct: int) -> None:
        """v2.18.0 — set the battery-care top-charge target in percent.

        Not clamped here: the backend enforces 50-100 and rejects anything
        else, and a silent clamp would hide that constraint from the user.
        """
        await self._cariad_cmd_optimistic(
            vin, "command_set_battery_care_target",
            optimistic={"battery_care_target_soc_pct": target_pct},
            target_pct=target_pct,
        )

    async def async_set_climatisation_temperature(self, vin: str, temp_c: float) -> None:
        # Companion (ADB): the app's sheet has no Save, Start applies the dial.
        # With the climate off the temperature is only stored for the next
        # Start, so it skips the command lock and the post-command refresh (a
        # refresh reads the phone). While it runs, the dial is moved now: a
        # command like any other, which costs one car request.
        store = getattr(self._cariad_client, "store_climate_target_temperature", None)
        if self.is_companion() and callable(store):
            store(temp_c)
            self.async_update_listeners()
            if not (self.data or {}).get(vin, {}).get("climatisation_active"):
                return
        await self._cariad_cmd(vin, "command_set_climate_temperature", temp_c=temp_c)

    async def async_update_charging_settings(
        self,
        vin: str,
        target_soc: int | None = None,
        max_charge_current: str | None = None,
        auto_unlock_charge: bool | None = None,
    ) -> None:
        """v2.10.0 Group B - SEAT/CUPRA settable charge plan.

        Dispatches to ``command_update_charging_settings`` on the brand
        client. Wired on SeatCupraClient against POST
        /v1/vehicles/{vin}/charging/actions/update-settings; other
        brands raise AttributeError which Phase 2's
        ``record_command_failure`` classifies as MISSING_CAPABILITY.
        """
        await self._cariad_cmd(
            vin,
            "command_update_charging_settings",
            target_soc=target_soc,
            max_charge_current=max_charge_current,
            auto_unlock_charge=auto_unlock_charge,
        )

    async def async_find_charging_stations(
        self,
        latitude: float,
        longitude: float,
        radius_m: int = 5000,
        max_results: int = 25,
    ) -> list[dict[str, Any]]:
        """v2.0.0 (Big-Bang) — POI lookup for nearby charging stations.

        Returns a list of station dicts (raw backend fields). Currently
        wired for CARIAD-BFF brands (VW EU + Audi); other brands raise
        ``AttributeError`` which Phase-2 bookkeeping classifies as
        ``MISSING_CAPABILITY`` so users get a clean error message in
        the service-call response.
        """
        client = self._cariad_client
        if not hasattr(client, "find_charging_stations"):
            raise AttributeError(
                "find_charging_stations not supported for this brand "
                "(CARIAD-BFF only — Audi + VW EU)"
            )
        # ``client`` is typed Any (brand-polymorphic), so cast through
        # an explicit local for mypy's --warn-return-any.
        result: list[dict[str, Any]] = await client.find_charging_stations(
            latitude=latitude,
            longitude=longitude,
            radius_m=radius_m,
            max_results=max_results,
        )
        return result

    async def async_ask_assistant(
        self,
        vin: str,
        prompt: str,
        *,
        timezone: str = "",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """v2.31.0 — ask the MyŠkoda AI assistant ("Laura"); returns its answer.

        Škoda-only (mysmob ``ai-assistant/ask``); other brands raise
        ``AttributeError`` → a clean service-response error. Read-only advisory
        (route planning + product Q&A), never a vehicle command.
        """
        client = self._cariad_client
        if not hasattr(client, "ask_assistant"):
            raise AttributeError(
                "ask_assistant is Škoda-only (MyŠkoda AI assistant)"
            )
        if not timezone:
            timezone = getattr(self.hass.config, "time_zone", "") or ""
        result: dict[str, Any] = await client.ask_assistant(
            vin, prompt, user_timezone=timezone, session_id=session_id,
        )
        return result

    async def async_set_departure_timer(
        self,
        vin: str,
        timer_id: int,
        enabled: bool | None,
        departure_time: str | None,
        recurring_on: list[str] | None = None,
        charging: bool | None = None,
        climatisation: bool | None = None,
        target_soc_pct: int | None = None,
        one_off_day: str | None = None,
    ) -> None:
        """Set a departure timer via CARIAD API.

        v2.0.0 (Big-Bang) — accepts optional ``recurring_on`` list of
        weekday strings (``MONDAY``, ``TUESDAY``, …) so users can wire
        weekly preheat schedules via the ``vag_connect.set_departure_timer``
        service. Forwarded as-is to the brand client; clients that don't
        support per-weekday schedules ignore the param.

        v4.7.11 (departure-timer-rich-setter, myskoda #631/#640) — also
        forwards optional ``charging`` / ``climatisation`` / ``target_soc_pct``
        / ``one_off_day``. Only the CARIAD (vw.de/BFF) client sends them, and
        only for opted-in test-cohort entries (the BFF write field names are
        inferred from the read DTO); the other brand clients accept and ignore
        them so the cross-brand signature stays uniform. The companion (ADB)
        client refuses the charging, climatisation and target SoC fields and
        honours ``one_off_day``. ``enabled`` is None only on the companion,
        to leave the switch alone.
        """
        await self._cariad_cmd(
            vin,
            "command_set_departure_timer",
            timer_id=timer_id,
            enabled=enabled,
            departure_time=departure_time,
            recurring_on=recurring_on,
            charging=charging,
            climatisation=climatisation,
            target_soc_pct=target_soc_pct,
            one_off_day=one_off_day,
        )

    def _require_engine_capability(
        self, vin: str, feature: str, command_id: str
    ) -> None:
        """#2394 — brand + tri-state capability gate for remote engine commands.

        Only ``AudiClient`` implements the engine commands, and a car that does
        not advertise ``engineControl``/``engineRemoteStart`` answers the CARIAD
        BFF ``/engine/{VIN}/start`` with a 400/502 that reads like an integration
        bug (a petrol A6/S6 with no remote-start capability).
        Decide it up front instead: an honest ``feature_not_supported`` for the
        wrong brand or an explicit capability ``False``. Tri-state, same as every
        other command gate (cf. ``async_unlock_trunk``) — only an explicit
        ``False`` blocks; ``None`` (empty capability cache) passes.
        """
        if str(self.entry.data.get(CONF_BRAND, "")).lower() != "audi":
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="feature_not_supported",
                translation_placeholders={"feature": feature},
            )
        if self.command_capability_supported(vin, command_id) is False:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="feature_not_supported",
                translation_placeholders={"feature": feature},
            )

    async def async_engine_start(self, vin: str) -> None:
        """v1.14.0 (#28) — Audi ICE Remote Engine Start.

        Audi-only — the underlying client method is implemented on
        ``AudiClient`` (CARIAD-BFF ``/vehicle/v1/engine/{VIN}/...``). The brand
        and capability gate (#2394) runs first so an unsupported car gets an
        honest ``feature_not_supported`` instead of a BFF 400/502 that reads
        like an integration bug.
        """
        self._require_engine_capability(vin, "engine_start", "command_engine_start")
        await self._cariad_cmd(vin, "command_engine_start")

    async def async_engine_stop(self, vin: str) -> None:
        """v1.14.0 (#28) — Audi ICE Remote Engine Stop. No S-PIN required.

        Same brand + capability gate as ``async_engine_start`` (#2394)."""
        self._require_engine_capability(vin, "engine_stop", "command_engine_stop")
        await self._cariad_cmd(vin, "command_engine_stop")

    # ── v1.17.1 (Bruno-Collection) — SEAT/CUPRA new commands ───────────

    async def async_start_ventilation(self, vin: str) -> None:
        """v1.17.1 — SEAT/CUPRA cabin ventilation (without aux-heating)."""
        await self._cariad_cmd(vin, "command_start_ventilation")

    async def async_stop_ventilation(self, vin: str) -> None:
        await self._cariad_cmd(vin, "command_stop_ventilation")

    async def async_start_active_ventilation(self, vin: str) -> None:
        """Škoda cabin active ventilation (airing without heating). Optimistic:
        the Škoda read never parses active_ventilation_state, so we set the
        running token here and _cariad_cmd_optimistic reverts it on a failed
        POST."""
        await self._cariad_cmd_optimistic(
            vin, "command_start_active_ventilation",
            optimistic={"active_ventilation_state": "ventilation"},
        )

    async def async_stop_active_ventilation(self, vin: str) -> None:
        await self._cariad_cmd_optimistic(
            vin, "command_stop_active_ventilation",
            optimistic={"active_ventilation_state": "off"},
        )

    async def async_start_camping(self, vin: str) -> None:
        """v2.31.0 — Škoda camping mode (climate comfort while parked)."""
        await self._cariad_cmd_optimistic(
            vin, "command_start_camping", optimistic={"camping_mode": True},
        )

    async def async_stop_camping(self, vin: str) -> None:
        await self._cariad_cmd_optimistic(
            vin, "command_stop_camping", optimistic={"camping_mode": False},
        )

    async def async_set_auto_unlock_plug(self, vin: str, enabled: bool) -> None:
        """v2.31.0 — Škoda: auto-unlock the charging plug once fully charged.

        The read side (``auto_unlock_when_charged``) has shipped a while; the
        client command maps the boolean to the mysmob ``PERMANENT``/``OFF`` enum.
        """
        await self._cariad_cmd_optimistic(
            vin, "command_set_auto_unlock_plug",
            optimistic={"auto_unlock_when_charged": enabled},
            mode="PERMANENT" if enabled else "OFF",
        )

    async def async_start_aux_heating(
        self,
        vin: str,
        duration_min: int | None = None,
        target_c: float | None = None,
    ) -> None:
        """Start engine pre-heater (Standheizung).

        v1.17.1: SEAT/CUPRA Webasto auxiliary heating start. Pre-flight
        S-PIN check (analog to ``async_unlock``) so HA shows a clean
        translation key rather than a low-level SpinError trace.

        v2.8.0: extended for Audi + VW EU. CARIAD-BFF accepts
        ``duration_in_min`` + ``target_temperature_in_kelvin`` in the
        body, no S-PIN required on this surface. SEAT/CUPRA's OLA
        endpoint silently drops these kwargs (see
        ``seat_cupra.command_start_aux_heating``).

        When the caller does not pass ``duration_min`` / ``target_c``
        the integration reads the per-config ``auxheat_duration`` /
        ``auxheat_target_temp`` numbers written by the v2.8.0
        ``VagConnectNumber`` sliders (options, folded into ``entry.data``
        by the update-listener — read options-then-data). If those are
        absent we fall back to the spec defaults (30 min, 21 C), matching
        the numbers the Audi + VW phone apps preselect.
        """
        brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        cariad_brand = brand in {"volkswagen", "audi"}

        # SEAT/CUPRA needs S-PIN, Audi + VW EU don't. Only enforce on
        # the SEAT/CUPRA path so VW/Audi users without S-PIN configured
        # can still use the engine pre-heater.
        if not cariad_brand:
            spin = self._spin_from_entry(vin)  # #759 per-VIN
            if not spin:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="spin_required",
                )
            await self._cariad_cmd(vin, "command_start_aux_heating", spin=spin)
            return

        # b7 (grounded audit P1-3) — read options THEN data. The options
        # update-listener folds options into entry.data and blanks entry.options
        # (__init__.py), so by read time the slider values live in entry.data;
        # reading options alone always fell through to the 30 min / 21 C spec
        # defaults right after the user moved the slider. Mirrors _spin_from_entry
        # (below) and number.native_value.
        options = dict(getattr(self.entry, "options", None) or {})
        data = dict(getattr(self.entry, "data", None) or {})
        if duration_min is None:
            opt_dur = options.get("auxheat_duration")
            if opt_dur is None:
                opt_dur = data.get("auxheat_duration")
            try:
                duration_min = int(opt_dur) if opt_dur is not None else 30
            except (TypeError, ValueError):
                duration_min = 30
        if target_c is None:
            opt_temp = options.get("auxheat_target_temp")
            if opt_temp is None:
                opt_temp = data.get("auxheat_target_temp")
            try:
                target_c = float(opt_temp) if opt_temp is not None else 21.0
            except (TypeError, ValueError):
                target_c = 21.0
        await self._cariad_cmd(
            vin,
            "command_start_aux_heating",
            duration_min=int(duration_min),
            target_c=float(target_c),
        )

    async def async_stop_aux_heating(self, vin: str) -> None:
        """v1.17.1 — Aux heating stop (no S-PIN per Bruno seq 30)."""
        await self._cariad_cmd(vin, "command_stop_aux_heating")

    async def async_send_destination(
        self,
        vin: str,
        latitude: float,
        longitude: float,
        name: str,
        **address_fields: str,
    ) -> None:
        """v1.17.1 (#36) — Send navigation destination to vehicle.

        SEAT/CUPRA only initially (Bruno-confirmed). Other brands raise
        AttributeError on the client, which Phase 2's
        ``classify_command_failure`` then records as
        ``MISSING_CAPABILITY`` and the user gets a clear notification.
        """
        await self._cariad_cmd(
            vin,
            "command_send_destination",
            latitude=latitude,
            longitude=longitude,
            name=name,
            **address_fields,
        )

    def _spin_from_entry(self, vin: str | None = None) -> str:
        """Return the configured S-PIN, preferring Options over Data.

        v2.17.5 (#759) — when *vin* is given and a per-VIN override exists in
        ``CONF_SPIN_BY_VIN``, that wins; otherwise the shared per-entry S-PIN is
        returned (so single-S-PIN setups behave exactly as before).

        v2.18.0 (#806, found by lucson) — the real reason every S-PIN command
        used to fail with ``spin_required``: ``entry.data`` and ``entry.options``
        are handed out by HA as ``MappingProxyType``, which is NOT a ``dict``
        subclass. The guards below gated every lookup on ``isinstance(..., dict)``,
        which is False for a real config entry, so this returned ``""`` on every
        live install — the S-PIN was stored fine, but never read back. The tests
        faked plain dicts, so it looked verified. Normalising to a real dict at
        the top (above) fixes it; the ``dict`` guards below now hold for the
        top-level maps, and ``by_vin`` is a genuine nested dict so its guard was
        always correct. This was NOT a 2.17.5 regression — the guard predates it.
        """
        options = dict(getattr(self.entry, "options", None) or {})
        data = dict(getattr(self.entry, "data", None) or {})
        if vin:
            # Read options THEN data: the options update-listener folds options
            # into entry.data and blanks entry.options (__init__.py), so the map
            # lives in data by read time. (Even with options preserved, the old
            # code could never have found it — see the MappingProxyType note.)
            by_vin: Any = None
            if isinstance(options, dict):
                by_vin = options.get(CONF_SPIN_BY_VIN)
            if not isinstance(by_vin, dict) and isinstance(data, dict):
                by_vin = data.get(CONF_SPIN_BY_VIN)
            if isinstance(by_vin, dict):
                per = str(by_vin.get(vin) or "")
                if per:
                    return per
        if isinstance(options, dict):
            spin = str(options.get(CONF_SPIN) or "")
            if spin:
                return spin
        if isinstance(data, dict):
            return str(data.get(CONF_SPIN) or "")
        return ""

    def _refresh_mbb_command_spin(self) -> None:
        """Push the current (options-first) S-PIN into an already-armed MBB
        command connector so an S-PIN added or changed via Options takes effect
        without a restart (#666). Fail-soft: no-op if nothing is armed.

        Without this, the connector captured its S-PIN once at arm time, so a
        later Options edit was invisible until a reload and the user got the
        'configure your S-PIN' error even though they had configured it.
        """
        client = getattr(self, "_cariad_client", None)
        target = getattr(client, "_mbb_command_target", None)
        cmd = target() if callable(target) else None
        if cmd is not None:
            cmd._spin = self._spin_from_entry()

    def _ensure_dispatcher(self) -> Any:  # CommandDispatcher (avoid TYPE_CHECKING import)
        """Return ``self._dispatcher``, lazily creating one if missing.

        v1.25.0 PR-D: tests that bypass __init__ via __new__() may not
        have a dispatcher set; this fallback ensures coord-level
        delegations still work. Production __init__ sets it eagerly.
        """
        from ._command_dispatcher import CommandDispatcher  # noqa: PLC0415
        d = getattr(self, "_dispatcher", None)
        if d is None:
            d = CommandDispatcher(self)
            self._dispatcher = d
        return d

    def _get_command_lock(self, vin: str, command_class: str) -> asyncio.Lock:
        """v1.13.0 (#63 Phase 2) — per-VIN per-command-class asyncio.Lock.

        v1.25.0 PR-D: state moved to ``self._dispatcher`` (CommandDispatcher).
        See ``_command_dispatcher.py`` module docstring for refactor plan.
        """
        return self._ensure_dispatcher().get_command_lock(vin, command_class)  # type: ignore[no-any-return]

    def is_command_in_flight(self, vin: str, command_class: str) -> bool:
        """v1.13.0 (#63 Phase 2) / v1.25.0 PR-D delegated — True if a
        command for this VIN+command-class is currently locked."""
        return self._ensure_dispatcher().is_command_in_flight(vin, command_class)  # type: ignore[no-any-return]

    def _persist_website_cookies(self) -> None:
        """v2.14.3 — write the live website-authproxy cookies back to the entry.

        The website-authproxy session cookie jar rotates on each successful
        login/refresh. After such a login we export the fresh cookies and store
        them on ``entry.data[CONF_WEBSITE_COOKIES]`` so the next setup/restart
        resumes the session and keeps skipping the email-OTP prompt.

        STRICTLY guarded: a no-op unless this is a website-authproxy entry and
        the client actually exported a non-empty cookie set, and it only writes
        when the cookies actually changed (avoids a pointless entry update +
        listener churn on every poll). Never raises — a persistence hiccup must
        not break polling; the in-memory session stays valid regardless.
        """
        from .const import (  # noqa: PLC0415
            CONF_WEBSITE_AUTHPROXY,
            CONF_WEBSITE_COOKIES,
        )

        if not self.entry.data.get(CONF_WEBSITE_AUTHPROXY):
            return
        client = getattr(self, "_cariad_client", None)
        if client is None or not hasattr(client, "get_website_proxy_cookies"):
            return
        # #632 parity — never overwrite a good persisted cookie set with a set
        # captured from a DEAD session. If the connector isn't logged in (e.g. a
        # mid-poll refresh failed), its jar can be missing the identity SSO cookie;
        # saving that would guarantee the next restart also lands on the login
        # page. Keep the last known-good set instead.
        _web = getattr(client, "_website_proxy", None)
        if _web is not None and getattr(_web, "logged_in", True) is False:
            _LOGGER.debug(
                "VW Group Connect: skipped website-authproxy cookie persist — session "
                "not logged in; keeping the last good set (#632)."
            )
            return
        try:
            fresh: list[dict[str, Any]] = client.get_website_proxy_cookies()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "VW Group Connect: website-authproxy cookie export failed (%s) "
                "— session still valid in-memory", type(err).__name__,
            )
            return
        if not fresh:
            return
        if fresh == (self.entry.data.get(CONF_WEBSITE_COOKIES) or []):
            return
        try:
            _self_update_entry(
                self,
                data={**self.entry.data, CONF_WEBSITE_COOKIES: fresh},
            )
            _LOGGER.debug(
                "VW Group Connect: persisted %d refreshed website-authproxy "
                "cookie(s) back to the entry.", len(fresh),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "VW Group Connect: could not persist website-authproxy cookies "
                "(%s) — will retry next login.", type(err).__name__,
            )

    def _persist_companion_rate_limit(self) -> None:
        """v2.26.0 (ckomma #21) — persist the companion (ADB) rate-limit backoff.

        So an account lockout survives an HA restart. No-op unless this is a
        companion entry and the value actually changed (avoids churn). The last
        command time goes with it, so a restart keeps the gap between commands.
        """
        from .const import (  # noqa: PLC0415
            CONF_COMPANION_LAST_WRITE_AT,
            CONF_COMPANION_RATE_LIMIT_UNTIL,
            CONF_STRATEGY,
            STRATEGY_COMPANION_ADB,
        )

        if self.entry.data.get(CONF_STRATEGY) != STRATEGY_COMPANION_ADB:
            return
        client = getattr(self, "_cariad_client", None)
        until = float(getattr(client, "companion_rate_limited_until", 0.0) or 0.0)
        current = float(self.entry.data.get(CONF_COMPANION_RATE_LIMIT_UNTIL) or 0.0)
        data = {**self.entry.data, CONF_COMPANION_RATE_LIMIT_UNTIL: until}
        last = getattr(client, "companion_last_write_at", 0.0)
        last = float(last) if isinstance(last, (int, float)) else 0.0
        # 0 means no command this run: keep what an earlier run stored.
        written = last and last != float(
            self.entry.data.get(CONF_COMPANION_LAST_WRITE_AT) or 0.0
        )
        if written:
            data[CONF_COMPANION_LAST_WRITE_AT] = last
        if until == current and not written:
            return
        try:
            _self_update_entry(self, data=data)
        except Exception:  # noqa: BLE001
            pass

    def set_companion_read(self, opt_in: str, enabled: bool) -> None:
        """Apply a companion nav-read switch to the running channel."""
        setter = getattr(self._cariad_client, "set_nav_opt_in", None)
        if callable(setter):
            setter(opt_in, enabled)

    async def _apply_companion_transport_flags(self) -> None:
        """Push the wake/sleep and close-app options to the live transport.

        Applied under the channel's screen lock, without rebuilding the channel,
        so the write min-interval and cooldown state are preserved.
        """
        setter = getattr(self._cariad_client, "set_transport_flags", None)
        if not self.is_companion() or not callable(setter):
            return
        from .const import (  # noqa: PLC0415
            CONF_COMPANION_CLOSE_APP,
            CONF_COMPANION_WAKE_SLEEP,
        )

        await setter(
            wake_sleep=bool(self.entry.data.get(CONF_COMPANION_WAKE_SLEEP, False)),
            close_app=bool(self.entry.data.get(CONF_COMPANION_CLOSE_APP, False)),
        )

    def is_companion(self) -> bool:
        """v2.26.0 — True if this entry reads via the companion (ADB) channel."""
        from .const import CONF_STRATEGY, STRATEGY_COMPANION_ADB  # noqa: PLC0415

        return bool(self.entry.data.get(CONF_STRATEGY) == STRATEGY_COMPANION_ADB)

    def companion_lock_allowed(self) -> bool:
        """Whether the options allow locking through the app; read anew for every command."""
        from .const import CONF_COMPANION_ALLOW_LOCK  # noqa: PLC0415

        options = dict(getattr(self.entry, "options", None) or {})
        return bool(options.get(
            CONF_COMPANION_ALLOW_LOCK, self.entry.data.get(CONF_COMPANION_ALLOW_LOCK, False)
        ))

    def _companion_adb_live(self) -> bool:
        """#2826 (donjo3) — True when the ADB Bridge add-on currently has a phone
        connected, read from the /health phase refreshed each poll into
        ``_companion_addon_status`` by ``_refresh_companion_addon_status``. Unknown
        (not probed yet) counts as live, so the connectivity sensor is never forced
        to standby before the first health read; a reachable add-on with no phone
        (``connected`` false / waiting) or an unreachable one counts as not live."""
        st = getattr(self, "_companion_addon_status", None)
        if not isinstance(st, dict):
            return True
        return st.get("connected") is True

    def _refresh_retained_companion_status(
        self, vin: str, retained: dict[str, Any]
    ) -> None:
        """#2826 (donjo3) — keep the companion connectivity verdict live on a poll
        that produced no vehicle data.

        A companion read returns ``no_data`` (or, rarely, raises) when the phone
        has dropped off the ADB bridge, so the poll keeps the last reading visible
        and never reaches the success-path ``_compute_channel_status``. The add-on
        ``/health`` is still refreshed each cycle into ``_companion_addon_status``,
        so recompute the channel map over the retained data here to fold that live
        verdict in. Without it the "Companion (ADB)" source connectivity sensor
        froze on its last ``connected`` and only updated on a successful read —
        which never happens while the phone is gone, so it never showed
        Disconnected until the integration was reloaded (donjo3's report on
        5.18.0). No-op for a non-companion entry; never raises — a diagnostic
        refresh must not sink the poll.
        """
        if not self.is_companion():
            return
        try:
            retained["channel_status"] = self._compute_channel_status(vin, retained)
        except Exception:  # noqa: BLE001
            pass

    def _companion_skips_nightly_reduction(self) -> bool:
        """#1552 — a companion (ADB) entry reads over local ADB, which has no
        cloud rate limit, so the overnight interval doubling only makes sense
        when its wake/sleep opt-in is on (there the slower cadence also halves
        overnight phone-screen wakes). A dedicated always-awake companion phone
        should keep its daytime cadence at night, so skip the reduction for it."""
        if not self.is_companion():
            return False
        from .const import CONF_COMPANION_WAKE_SLEEP  # noqa: PLC0415

        # Read the toggle exactly like the companion client does (options THEN
        # data — the Options flow writes to entry.options; see _companion_opt).
        wake_sleep = bool(
            self.entry.options.get(
                CONF_COMPANION_WAKE_SLEEP,
                self.entry.data.get(CONF_COMPANION_WAKE_SLEEP, False),
            )
        )
        return not wake_sleep

    def companion_app_sync_interval_s(self) -> float:
        """#968 — the "Synchronise now" interval in seconds, 0 when off.

        Options THEN data, as for the poll interval.
        """
        from .const import (  # noqa: PLC0415
            COMPANION_APP_SYNC_OFF,
            CONF_COMPANION_APP_SYNC_INTERVAL,
            DEFAULT_COMPANION_APP_SYNC_INTERVAL,
            MAX_COMPANION_APP_SYNC_INTERVAL,
            MIN_COMPANION_APP_SYNC_INTERVAL,
        )

        raw = self.entry.options.get(CONF_COMPANION_APP_SYNC_INTERVAL)
        if raw is None:
            raw = self.entry.data.get(
                CONF_COMPANION_APP_SYNC_INTERVAL, DEFAULT_COMPANION_APP_SYNC_INTERVAL
            )
        try:
            minutes = int(raw)
        except (TypeError, ValueError):
            minutes = DEFAULT_COMPANION_APP_SYNC_INTERVAL
        if minutes <= COMPANION_APP_SYNC_OFF:
            return 0.0
        minutes = max(
            MIN_COMPANION_APP_SYNC_INTERVAL,
            min(minutes, MAX_COMPANION_APP_SYNC_INTERVAL),
        )
        return float(minutes * 60)

    async def _companion_app_sync_loop(self) -> None:
        """#968 — tap the app's "Synchronise now" every sync interval.

        Independent of ``_poll_loop``: that one re-reads the app screen, this
        one makes the car send fresh data, then polls once the app has had time
        to receive it. Wakes at least once a minute so a slider change applies
        without a reload. The interval counts from the newest of: the last
        sync attempt (the Force vehicle refresh button's included, so the two
        never wake the car minutes apart), the car's last data (a car that
        sent data on its own, say while driven, needs no tap) and the last
        command tap. The last two survive a restart, so a restart neither
        delays an overdue sync by a full interval nor wakes the car when the
        last sync is recent. With neither known, the first sync waits a full
        interval. Turning the slider from 0 back on starts a fresh interval.

        Every attempt is followed by a screen read, so the App request status
        sensor shows its outcome: after an accepted sync once the car has had
        time to answer, otherwise straight away.
        """
        import time  # noqa: PLC0415

        # A restart counts as a sync only when nothing tells when the car
        # last sent data or was last asked.
        self._companion_last_sync_mono = (
            time.monotonic() if self._companion_sync_basis_age_s() is None else None
        )
        while self._started:
            interval = self.companion_app_sync_interval_s()
            if interval <= 0:
                self._companion_last_sync_mono = time.monotonic()
                await asyncio.sleep(60.0)
                continue
            since = [
                age for age in (
                    None if self._companion_last_sync_mono is None
                    else time.monotonic() - self._companion_last_sync_mono,
                    self._companion_sync_basis_age_s(),
                ) if age is not None
            ]
            remaining = interval - min(since, default=interval)
            if remaining > 0:
                await asyncio.sleep(min(remaining, 60.0))
                continue
            # Stamp here too: a skipped attempt (Read-only Mode, no sync
            # command) returns before the sync stamps the clock, and must
            # still wait a full interval instead of spinning the event loop.
            self._companion_last_sync_mono = time.monotonic()
            outcome = await self.async_companion_sync_vehicle()
            if outcome is None:
                continue
            if outcome:
                await asyncio.sleep(_APP_SYNC_READBACK_S)
            if self._started:
                await self.async_request_refresh()

    def _companion_sync_basis_age_s(self) -> float | None:
        """#968 — seconds since the car last sent data or was last tapped.

        From what survives a restart: the car's sync time in the snapshot (kept
        current by every read) and the persisted last command time, which every
        *Synchronise now* tap sets. None when neither is known. A time in the
        future (a clock step) counts as just now.
        """
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        from .const import CONF_COMPANION_LAST_WRITE_AT  # noqa: PLC0415

        newest: float | None = None
        for vehicle in self.vehicles.values():
            raw = vehicle.get("companion_app_synced_at") if isinstance(vehicle, dict) else None
            seen = raw if isinstance(raw, datetime) else (
                dt_util.parse_datetime(raw) if isinstance(raw, str) else None
            )
            if seen is not None and seen.tzinfo is not None:
                newest = max(newest or 0.0, seen.timestamp())
        client = getattr(self, "_cariad_client", None)
        written = getattr(client, "companion_last_write_at", 0.0)
        if not isinstance(written, (int, float)) or not written:
            written = self.entry.data.get(CONF_COMPANION_LAST_WRITE_AT) or 0.0
        if isinstance(written, (int, float)) and written:
            newest = max(newest or 0.0, float(written))
        if newest is None:
            return None
        import time  # noqa: PLC0415

        return max(0.0, time.time() - newest)

    async def async_companion_sync_vehicle(self) -> bool | None:
        """#968 — one "Synchronise now".

        True when the app is syncing, False when the attempt was refused (the
        car's request limit, version gate, button not found), None when no
        attempt was made (not a companion entry, Read-only Mode). Never raises:
        the loop tries again next interval, and while the car's power budget is
        used up each try is the probe that notices it is back.
        """
        if not self.is_companion() or self.is_read_only():
            return None
        client = getattr(self, "_cariad_client", None)
        sync = getattr(client, "command_sync_vehicle", None)
        supports = getattr(client, "supports_command", None)
        if sync is None or not callable(supports) or not supports("command_sync_vehicle"):
            return None
        import time  # noqa: PLC0415

        # One clock for the loop and the button: every attempt, tapped or
        # refused, restarts the sync interval.
        self._companion_last_sync_mono = time.monotonic()
        try:
            started = await sync(getattr(client, "_vin", ""))
        except Exception as err:  # noqa: BLE001 - a background sync must not die
            restricted = getattr(getattr(client, "_channel", None), "request_state", None)
            _LOGGER.log(
                logging.INFO if restricted == "restricted" else logging.WARNING,
                "VW Group Connect: companion vehicle sync skipped: %s", err,
            )
            return False
        finally:
            self._persist_companion_rate_limit()
        _LOGGER.debug(
            "VW Group Connect: companion vehicle sync %s",
            "requested" if started else "already running in the app",
        )
        return True

    async def async_companion_force_refresh(self) -> None:
        """#968 — Force vehicle refresh button: one "Synchronise now", then a read.

        Like one turn of ``_companion_app_sync_loop``: an accepted sync is read
        back once the car has had time to answer, in the background so the
        press returns after the tap. A refused sync is read at once, so the App
        request status sensor shows why, and the press fails with that reason.
        """
        from homeassistant.exceptions import HomeAssistantError  # noqa: PLC0415

        outcome = await self.async_companion_sync_vehicle()
        if outcome:
            self._companion_background_task(
                self._companion_sync_readback(), f"{DOMAIN}_app_sync_readback"
            )
            return
        await self.async_request_refresh()
        if outcome is False:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="companion_sync_refused",
            )

    async def _companion_sync_readback(self) -> None:
        """Re-read the app once the car has had time to answer a sync.

        The press asked for fresh data, so every detail screen is read, also
        those that otherwise wait for a trip or new car data.
        """
        await asyncio.sleep(_APP_SYNC_READBACK_S)
        if self._started:
            self.companion_walk_details_next()
            await self.async_request_refresh()

    @property
    def companion_addon_status(self) -> dict[str, Any] | None:
        """#968 — the ADB Bridge add-on's last /health phases, or None.

        Per entry (one add-on per companion entry), refreshed by
        ``_refresh_companion_addon_status`` on the poll cadence. The
        "Companion add-on status" sensor reads this. ``None`` before the first
        probe; ``{"unreachable": True}`` when the add-on could not be reached.
        Never carries an IP, serial or token — ``health`` sanitises its output.
        """
        return getattr(self, "_companion_addon_status", None)

    async def _refresh_companion_addon_status(self) -> None:
        """#968 — refresh the add-on's /health phases for the status sensor.

        Runs on the existing poll cadence (no tight loop of its own) and, unlike
        a vehicle read, needs no phone connected: a not-yet-paired add-on still
        answers /health, so the status sensor shows the pairing phase while the
        car read fails. A no-op for every entry that does not reach the phone
        through the add-on. Never raises — a poll must not die on a diagnostic
        probe — and records only the sanitised phases, never an IP/serial/token.
        """
        transport = getattr(getattr(self, "_cariad_client", None), "_transport", None)
        health = getattr(transport, "health", None)
        if not callable(health):
            return
        try:
            self._companion_addon_status = await health()
        except Exception:  # noqa: BLE001 — a status probe must never fail the poll
            # Distinct from "before first probe" (None): the add-on is down, the
            # token is wrong, or the host/port is off — the sensor says so.
            self._companion_addon_status = {"unreachable": True}

    def companion_walk_details_next(self) -> None:
        """#968 — have the next companion read walk every detail it reads.

        Driving data, the parking position and Vehicle Health are otherwise
        read only after a trip or new car data. No-op for a cloud client.
        """
        walk = getattr(self._cariad_client, "walk_details_next_read", None)
        if walk is not None:
            walk()

    def _companion_background_task(self, coro: Any, name: str) -> None:
        """Start a companion background task tied to this config entry, so HA
        cancels it on unload instead of leaving it to tap the phone under the
        reloaded entry."""
        self.entry.async_create_background_task(self.hass, coro, name)

    def _bind_companion_poll_to_entry(self) -> None:
        """Have HA cancel this companion entry's poll loop on unload.

        The loop is started from the hass-scoped setup finish, so it is tied to
        the entry from inside: the running task cancels with the entry's other
        background tasks. Other strategies keep their loop as it was.
        """
        if not self.is_companion():
            return
        task = asyncio.current_task()
        on_unload = getattr(self.entry, "async_on_unload", None)
        if task is None or not callable(on_unload):
            return

        def _cancel() -> None:
            task.cancel()

        on_unload(_cancel)

    async def async_reset_companion_cooldown(self) -> None:
        """v2.26.0 (ckomma #22) — user-initiated clear of a stuck companion
        failure/rate-limit backoff, then an immediate re-read.

        The channel backs off adaptively after failures and for hours after an
        app rate-limit banner. If the underlying cause is gone (phone rebooted,
        app reopened) the user should not have to wait out the backoff — this
        button clears it and polls now.
        """
        client = getattr(self, "_cariad_client", None)
        reset = getattr(client, "reset_cooldown", None)
        if callable(reset):
            reset()
            # The persisted backoff must go too, else the next restart restores
            # the lockout we just cleared.
            self._persist_companion_rate_limit()
        await self.async_request_refresh()

    def _persist_supplementary_cookies(self) -> None:
        """v2.25.0 (#966/#632) — write the SUPPLEMENTARY vw.de cookies back.

        The twin of ``_persist_website_cookies`` for the supplementary slot. It
        was missing entirely: the supplementary connector's ``refresh()`` rotates
        its cookie jar every poll, but nothing exported those back, so the entry
        kept the original OTP cookies from setup. On the next restart the arm
        replayed those stale cookies, ``refresh()`` bounced to the login page,
        and the channel reported "SSO session expired — full re-login required"
        even though a live session had existed moments before. Same guards as the
        sole-mode twin: no-op unless this is a supplementary-authproxy entry with
        a non-empty export, writes only when the cookies actually changed, and
        never raises (a persistence hiccup must not break the poll).
        """
        from .const import (  # noqa: PLC0415
            CONF_SUPPLEMENTARY_AUTHPROXY,
            CONF_SUPPLEMENTARY_AUTHPROXY_COOKIES,
        )

        if not self.entry.data.get(CONF_SUPPLEMENTARY_AUTHPROXY):
            return
        client = getattr(self, "_cariad_client", None)
        if client is None or not hasattr(client, "get_supplementary_proxy_cookies"):
            return
        try:
            fresh: list[dict[str, Any]] = client.get_supplementary_proxy_cookies()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "VW Group Connect: supplementary vw.de cookie export failed (%s) "
                "— session still valid in-memory", type(err).__name__,
            )
            return
        if not fresh:
            return
        if fresh == (self.entry.data.get(CONF_SUPPLEMENTARY_AUTHPROXY_COOKIES) or []):
            return
        try:
            _self_update_entry(
                self,
                data={**self.entry.data, CONF_SUPPLEMENTARY_AUTHPROXY_COOKIES: fresh},
            )
            _LOGGER.debug(
                "VW Group Connect: persisted %d refreshed supplementary vw.de "
                "cookie(s) back to the entry.", len(fresh),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "VW Group Connect: could not persist supplementary vw.de cookies "
                "(%s) — will retry next poll.", type(err).__name__,
            )

    def has_data_act_portal_channel(self) -> bool:
        """True when this entry reads the EU Data Act portal — as its primary
        (read-only) channel OR as a supplementary channel merged onto a command
        primary.

        Both can use the portal's one-time historical export and the continuous
        data-request button for cookie-authenticated entries; the scraper uses
        the entry's portal session where the primary or supplementary portal
        logged in. Bearer-only device-grant entries must create requests in the
        portal UI — see
        ``async_create_data_act_request`` and its b12 note. #923
        (@naked-head/@dazzzl): the export button was gated on read-only-portal
        mode only, so a merged ``eu_data_act+website_authproxy`` setup never got
        it even though the export works exactly the same there.

        b5 follow-up (@naked-head/@dazzzl A/B): the two clauses below still miss a
        portal feed brought up by the *auto-kickoff* path on a command-capable
        primary — there ``is_read_only()`` is False (the MBB-command carve-out
        keeps command entities alive) and ``CONF_SUPPLEMENTARY_EU_PORTAL`` is
        unset (the portal came from the kickoff, not the options toggle). So also
        recognise the portal from the same live signals the buttons' own action
        (``async_request_historical_export``) and ``portal_health`` use: an armed
        portal connector, or a persisted active Custom Data Request identifier.
        ``register_dynamic_spawner`` re-evaluates this gate on every coordinator
        update, so the buttons still spawn if the connector arms a poll later.
        """
        from .const import (  # noqa: PLC0415
            CONF_DATA_ACT_IDENTIFIERS,
            CONF_SUPPLEMENTARY_EU_PORTAL,
        )
        if self.is_read_only() or self.entry.data.get(CONF_SUPPLEMENTARY_EU_PORTAL):
            return True
        client = getattr(self, "_cariad_client", None)
        if (
            getattr(client, "_eu_portal", None) is not None
            or getattr(client, "_supplementary_eu_portal", None) is not None
        ):
            return True
        # options→data fold can lag a session; match the kickoff's own read order.
        identifiers = (
            self.entry.options.get(CONF_DATA_ACT_IDENTIFIERS)
            or self.entry.data.get(CONF_DATA_ACT_IDENTIFIERS)
            or {}
        )
        return bool(identifiers)

    def _reconcile_ola_repair(self, *, at_setup: bool = False) -> None:
        """Raise/clear the SEAT/CUPRA ``ola_headers_outdated`` Repair from the
        client's persistent-403 counter (#281/#282), with a portal-mode guard.

        ``at_setup`` runs ONLY the portal-mode clear below, and exists because
        the fix this docstring describes could not be reached from where it was
        needed. #1866 (@georghaberkorn68-ctrl): a CUPRA entry serving its data
        through the portal carried this repair at a count of 535 since August.
        The portal-mode auto-resolve was working — it simply lives in the poll
        loop, which is the one place his entry does not get to, and nothing else
        in the integration clears that repair. So it froze "on" exactly as
        #1301 describes, one level further out.

        Why the setup call is narrowed to the portal branch rather than running
        the whole reconcile: at setup the client is new, so its counters are
        zero, and the "no history, clear it" branch would fire for every entry
        on every restart — including one whose OLA access really is revoked,
        whose repair would then vanish at each restart and come back after the
        first poll. Flicker on a real problem is a worse trade than a stale
        repair on a moot one. The portal branch has no such ambiguity: #1301
        already decided that a portal-served entry's OLA history is moot.

        #1301 (@anju1337): SEAT/CUPRA OLA is server-side revoked. Once an entry
        reads via the EU Data Act portal, ``get_vehicles`` / ``get_status``
        short-circuit to the portal and never call OLA, so the counter/flag can
        only be cleared by a *successful* OLA response that can never happen
        again — the repair froze "on" and re-raised every poll (270+ firings).
        When a portal channel is serving the data, OLA-403 history is moot:
        clear the repair, reset the frozen counters (so a leftover best-effort
        OLA read can't re-trip it), and never re-raise. The honest OLA repair
        still fires for an entry NOT in portal mode. No-op for non-OLA brands
        (the counters default to False/0).
        """
        try:
            client = self._cariad_client
            ola_flag = getattr(client, "ola_headers_repair_needed", False)
            consecutive_403 = getattr(client, "_ola_consecutive_403", 0)
            portal_active = (
                getattr(client, "_eu_portal", None) is not None
                or getattr(client, "_supplementary_eu_portal", None) is not None
            )
            from .repairs import (  # noqa: PLC0415
                clear_ola_headers_issue,
                raise_issue_ola_headers_outdated,
            )
            if portal_active:
                # #1866 — at setup the counters are zero on a fresh client, so
                # the old `if ola_flag or consecutive_403` guard skipped the
                # clear on exactly the entry that needed it: the repair is in
                # HA's issue registry and outlives the client whose counters
                # raised it. Deleting an issue that is not there is a no-op, so
                # the guard was only ever saving a no-op call.
                clear_ola_headers_issue(self.hass, self.entry.entry_id)
                setattr(client, "ola_headers_repair_needed", False)
                setattr(client, "_ola_consecutive_403", 0)
            elif at_setup:
                # Nothing else is decided at setup — see the docstring.
                return
            elif ola_flag and consecutive_403 > 0:
                raise_issue_ola_headers_outdated(
                    self.hass, self.entry.entry_id,
                    self.entry.data.get(CONF_BRAND, "unknown"),
                    consecutive_403,
                )
            elif not ola_flag and consecutive_403 == 0:
                # a successful OLA response cleared the flag — clear the issue too.
                clear_ola_headers_issue(self.hass, self.entry.entry_id)
        except Exception:  # noqa: BLE001
            pass

    def _skoda_official_commands_armed(self) -> bool:
        """True when this Škoda entry has the official public-API command channel
        armed with at least one X-API-Key.

        Mirrors the MBB-command-channel exception in :meth:`is_read_only`: the six
        official commands (charge / climate / active-ventilation start+stop) then
        have a real path even on a read-only portal primary, so command entities
        should exist. Gated on the config key (never ``getattr`` on the client
        alone — a MagicMock test client auto-vivifies it truthy) AND the armed
        connector, and never in ``mysmob_only`` mode where the user turned the
        channel off."""
        from .const import (  # noqa: PLC0415
            CONF_BRAND,
            CONF_SKODA_OFFICIAL_API_KEY,
            CONF_SKODA_OFFICIAL_KEYS,
        )
        try:
            if str(self.entry.data.get(CONF_BRAND, "")).lower() != "skoda":
                return False
        except Exception:  # noqa: BLE001
            return False
        if self._skoda_official_mode() == "mysmob_only":
            return False
        client = getattr(self, "_cariad_client", None)
        if getattr(client, "_supplementary_official", None) is None:
            return False
        data = self.entry.data or {}
        if str(data.get(CONF_SKODA_OFFICIAL_API_KEY) or "").strip():
            return True
        keys = data.get(CONF_SKODA_OFFICIAL_KEYS) or {}
        return any(
            isinstance(rec, dict) and rec.get("key") for rec in keys.values()
        )

    def _skoda_official_command_capability(
        self, vin: str, command_id: str
    ) -> bool | None:
        """Tri-state command capability for the Škoda official public-API channel,
        shaped like :func:`_mbb_command_capability`.

        Returns ``None`` unless this entry's ONLY command path is that channel — a
        read-only portal primary (``data_act_portal`` / ``device_grant_portal``)
        with an official key armed. In that state the public API implements exactly
        the six commands in ``_SKODA_OFFICIAL_COMMANDS`` (charge / climate /
        active-ventilation start+stop), so this returns ``True`` for those and
        ``False`` for every other command. Without the gate the un-forced
        read-only (see :meth:`is_read_only`) would spawn lock / auxiliary-heating /
        window-heating / target-SoC entities that have no official route and could
        only ever fail on press."""
        client = getattr(self, "_cariad_client", None)
        tokens = getattr(client, "_tokens", None) if client else None
        strategy = getattr(tokens, "strategy", "") if tokens else ""
        if strategy not in ("data_act_portal", "device_grant_portal"):
            return None
        if not self._skoda_official_commands_armed():
            return None
        if command_id not in self._SKODA_OFFICIAL_COMMANDS:
            return False
        # The six exist only for a VIN that actually resolves to a key.
        off = getattr(client, "_supplementary_official", None)
        has_key = getattr(off, "has_key_for", None)
        if callable(has_key) and not has_key(vin):
            return False
        return True

    def is_read_only(self) -> bool:
        """v1.12.0 (#63) — return True if user enabled Read-only Mode.

        When True, command-bound entity platforms (lock, switch, button,
        climate, number) skip entity creation entirely. Sensor +
        binary_sensor + device_tracker platforms create normal status
        entities. Service calls that would send commands raise
        ServiceValidationError before reaching the API.

        Lookup order: portal strategy (structural) > options (Options Flow) >
        data (initial config) > False default. Pattern matches the existing
        reverse-geocoding opt-in (v1.8.0).

        v2.13.0 — the EU-Data-Act portal strategies (cookie ``data_act_portal``
        and device-code ``device_grant_portal``) are STRUCTURALLY read-only:
        their token is rejected by the command BFF (403 "clientId not
        whitelisted"), so command entities could only ever fail. Force
        read-only for them regardless of the user toggle, so lock/switch/
        button/climate/number/time platforms skip creation entirely.
        """
        client = getattr(self, "_cariad_client", None)
        tokens = getattr(client, "_tokens", None) if client else None
        strategy = getattr(tokens, "strategy", "") if tokens else ""
        # v2.20.0 — SEAT/CUPRA command plane is PERMANENTLY attestation-walled.
        # The single OLA command backend (ola.prod.code.seat.cloud.vwgroup.com)
        # enforces a Firebase App Check / Play Integrity token on EVERY request
        # (AppCheckInterceptor + generatePlayIntegrityChallenge), returning 403
        # "Forbidden device detected" off-device. No auth trick, header bump, or
        # device-grant opens it — verified on the fresh 2.19.1 APKs (#464/#779):
        # there is no MBB/fs-car fallback for these two brands, and emea.bff is a
        # charging/nav companion only. The one theoretical two-way path is an
        # on-device ADB companion (parked for 3.0.0). Force read-only so we don't
        # spawn lock/switch/button/climate/number command entities that could
        # only ever 403; reads keep flowing via the EU-Data-Act portal / Tibber.
        try:
            _brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            _brand = ""
        if _brand in ("seat", "cupra"):
            return True
        # v3.0.0a1 — a companion (ADB) entry whose brand preset is not verified
        # is structurally read-only: writes are refused at the channel anyway
        # (a wrong tap on an unconfirmed screen map could hit the wrong control
        # on the car), so spawning command entities that can only ever return a
        # clean "experimental, read-only" error is just noise. A verified brand
        # (currently only Volkswagen) is NOT forced read-only, so its climate +
        # charge controls appear.
        from .const import (  # noqa: PLC0415
            CONF_STRATEGY,
            STRATEGY_COMPANION_ADB,
        )
        if self.entry.data.get(CONF_STRATEGY) == STRATEGY_COMPANION_ADB:
            from .companion.presets import PRESETS  # noqa: PLC0415

            _preset = PRESETS.get(_brand)
            if _preset is None or not _preset.writable:
                return True
        # v2.14.0 — the volkswagen.de website authproxy (opt-in beta) is a
        # read-only channel too: the confidential web OAuth client has no
        # command surface, so command entities could only ever fail. Force
        # read-only structurally alongside the EU-Data-Act portal strategies.
        #
        # #1712 — the EU browser (Auth0/PKCE) sign-in reads the CARIAD vehicle
        # API, and for Audi its token ALSO reaches the command plane directly:
        # live-measured 2026-11-10 with a real myAudi sign-in, GET
        # .../pendingrequests answered 204 on every car on the account (the
        # token is accepted on the command namespace, not 401/403), and commands
        # route through ``_post_command`` on that same session — no MBB connector
        # needed. So an Audi Auth0 entry is NOT forced read-only; it gets
        # lock/climate/charge entities, and a server-side command refusal (if
        # any — the write was not force-tested on the car) surfaces honestly via
        # ``classify_command_failure``. Other auth0 brands stay force-read-only
        # until their command plane is verified too: SEAT/CUPRA are already
        # caught by the brand check above, and Volkswagen's exchange never
        # completes (``AUTH0_DENIED``). See ``_auth0.AUTH0_TWOWAY``.
        from .cariad.auth._auth0 import AUTH0_TWOWAY as _AUTH0_TWOWAY  # noqa: PLC0415
        if strategy == "auth0" and _brand in _AUTH0_TWOWAY:
            pass  # command plane verified for this brand -> user toggle decides
        elif strategy in (
            "data_act_portal", "device_grant_portal", "website_authproxy",
            "auth0",
        ):
            # b12 — UNLESS an MBB command channel is armed on this read-only
            # primary: then lock/climate/charge DO have a path (they route to
            # the MBB connector), so command entities should exist. Fall through
            # to the user toggle below instead of forcing read-only.
            _mbb_armed = bool(
                self.entry.data.get(CONF_MBB_COMMAND_CHANNEL)
                and getattr(client, "_mbb_command", None) is not None
            )
            # #2765 — OR the Škoda official public-API command channel is armed
            # with a key: its six commands (charge / climate / active-ventilation)
            # route to the official client when mysmob refuses, so a read-only
            # portal Škoda is command-capable for those. Same shape as MBB above;
            # ``_skoda_official_command_capability`` narrows the spawned entities
            # to exactly those six.
            if not (_mbb_armed or self._skoda_official_commands_armed()):
                return True
        options = dict(getattr(self.entry, "options", None) or {})
        data = dict(getattr(self.entry, "data", None) or {})
        # #543 — honour the documented precedence: an explicit Options-Flow
        # value (True OR False) wins over the initial config ``data``. The old
        # OR collapsed both to True, so disabling read-only in the Options Flow
        # was ignored whenever ``data`` had been force-set True at first setup.
        if isinstance(options, dict) and CONF_READ_ONLY in options:
            return options.get(CONF_READ_ONLY) is True
        if isinstance(data, dict) and CONF_READ_ONLY in data:
            return data.get(CONF_READ_ONLY) is True
        return False

    def is_structural_read_only(self) -> bool:
        """#543 — True when read-only is forced by the portal/website branch.

        Returns True exactly when ``is_read_only()`` is forced by the
        STRUCTURAL portal/website-authproxy branch above — i.e. the active
        strategy is one of ``data_act_portal`` / ``device_grant_portal`` /
        ``website_authproxy`` AND no MBB command channel is armed. In that
        case the read-only state is NOT a user toggle: the portal token is
        rejected by the command BFF, so there is no command path at all and
        the Options-Flow read-only switch can't change anything.

        Service-call handlers use this to pick an honest error message
        (``read_only_portal_active``) instead of the misleading
        "disable it in the options" message (``read_only_mode_active``).
        """
        # v2.20.0 — SEAT/CUPRA are structurally command-dead (attestation wall,
        # see is_read_only); this is NOT a user toggle either, so the service
        # handler shows the honest attestation message, not "disable it in the
        # options".
        try:
            _brand = str(self.entry.data.get(CONF_BRAND, "")).lower()
        except Exception:  # noqa: BLE001
            _brand = ""
        if _brand in ("seat", "cupra"):
            return True
        client = getattr(self, "_cariad_client", None)
        tokens = getattr(client, "_tokens", None) if client else None
        strategy = getattr(tokens, "strategy", "") if tokens else ""
        # #1712 — an Audi Auth0 token reaches the command plane directly
        # (live-measured, pendingrequests 204; see is_read_only), so it is NOT
        # structurally command-dead. Other auth0 brands stay structural
        # read-only until verified.
        from .cariad.auth._auth0 import AUTH0_TWOWAY as _AUTH0_TWOWAY  # noqa: PLC0415
        if strategy == "auth0" and _brand in _AUTH0_TWOWAY:
            return False
        if strategy in (
            "data_act_portal", "device_grant_portal", "website_authproxy",
            "auth0",  # other auth0 brands: no verified command session
        ):
            if not (
                self.entry.data.get(CONF_MBB_COMMAND_CHANNEL)
                and getattr(client, "_mbb_command", None) is not None
            ):
                return True
        return False

    # ── Spritmonitor.de charging log ────────────────────────────────────────

    async def _async_spritmonitor_after_poll(self) -> None:
        """Hand this poll's snapshots to the Spritmonitor sender, if it is on."""
        from .spritmonitor_push import (  # noqa: PLC0415
            SpritmonitorPush,
            settings_of,
        )

        data = dict(getattr(self.entry, "data", None) or {})
        token, targets = settings_of(data)
        if not token or not targets:
            return
        if self._spritmonitor is None:
            self._spritmonitor = SpritmonitorPush(self.hass, self.entry.entry_id)
        with self._vehicles_lock:
            snapshots = {
                vin: dict(self.vehicles[vin])
                for vin in targets
                if isinstance(self.vehicles.get(vin), dict)
            }
        await self._spritmonitor.async_after_poll(snapshots, data)

    # ── v2.15.5 — ABRP (A Better Routeplanner) telemetry push ───────────────

    def _abrp_credentials(
        self, vin: str, *, api_key: str | None = None, token: str | None = None
    ) -> tuple[str, str]:
        """Resolve the ABRP api_key + per-VIN token for *vin*.

        Inline service params win; otherwise fall back to the config-flow
        options. The token option may be a per-VIN dict ``{vin: token}`` or a
        bare single-VIN string. Returns ``("", "")`` when nothing is set.
        Never logs either value.
        """
        from .const import (  # noqa: PLC0415
            CONF_ABRP_API_KEY,
            CONF_ABRP_USER_TOKEN,
        )

        opts = getattr(self.entry, "options", None) or {}
        data = dict(getattr(self.entry, "data", None) or {})

        resolved_key = api_key or opts.get(CONF_ABRP_API_KEY) or data.get(
            CONF_ABRP_API_KEY
        ) or ""

        resolved_token = token or ""
        if not resolved_token:
            stored = opts.get(CONF_ABRP_USER_TOKEN)
            if stored is None:
                stored = data.get(CONF_ABRP_USER_TOKEN)
            if isinstance(stored, dict):
                resolved_token = str(stored.get(vin) or "")
            elif isinstance(stored, str):
                resolved_token = stored
        return str(resolved_key), str(resolved_token)

    async def async_abrp_send(
        self, vin: str, *, api_key: str | None = None, token: str | None = None
    ) -> None:
        """Build + POST the current telemetry for *vin* to ABRP.

        On a successful send the per-VIN fingerprint is recorded so the
        "ABRP data changed" binary sensor flips OFF (idempotent trigger).
        Raises ``HomeAssistantError`` on a missing credential / unknown VIN /
        missing core data / send failure so the service surfaces it; never
        logs the api_key or token.
        """
        from homeassistant.helpers.aiohttp_client import (  # noqa: PLC0415
            async_get_clientsession,
        )

        from . import abrp as _abrp  # noqa: PLC0415

        vehicle = self.vehicles.get(vin)
        if not isinstance(vehicle, dict):
            raise HomeAssistantError(f"Vehicle '…{vin[-6:]}' not found for ABRP send.")

        resolved_key, resolved_token = self._abrp_credentials(
            vin, api_key=api_key, token=token
        )
        if not resolved_key or not resolved_token:
            raise HomeAssistantError(
                "ABRP send needs both an api_key and a per-vehicle token. "
                "Set them in the integration options (ABRP section) or pass "
                "them to the service. "
                f"(api_key={_abrp.redact(resolved_key)}, "
                f"token={_abrp.redact(resolved_token)})"
            )

        # Core field gate: never POST without soc (ABRP rejects it). A state
        # of charge relayed by a held push source counts as absent here: it is
        # not sent to a third party, so there is nothing to upload.
        if not _abrp.has_sendable_soc(vehicle):
            raise HomeAssistantError(
                f"ABRP send skipped for ...{vin[-4:]}: no battery state-of-"
                "charge available yet."
            )

        now_epoch = int(datetime.now(tz=timezone.utc).timestamp())
        sample_utc = _abrp.resolve_sample_utc(vehicle, now_epoch=now_epoch)
        tlm = _abrp.build_tlm(vehicle, sample_utc)

        session = async_get_clientsession(self.hass)
        try:
            await _abrp.send_telemetry(
                session, resolved_key, resolved_token, tlm
            )
        except _abrp.AbrpError as exc:
            # exc text is already credential-free by construction.
            raise HomeAssistantError(str(exc)) from exc

        # Success — record the fingerprint so the data-changed sensor resets.
        self.abrp_last_sent_fingerprint[vin] = _abrp.telemetry_fingerprint(
            vehicle
        )
        # Nudge listeners so the binary sensor re-evaluates immediately.
        self.async_update_listeners()
        _LOGGER.debug("ABRP telemetry sent for ...%s", vin[-4:])

    def _optimistic_set(self, vin: str, fields: dict[str, Any]) -> dict[str, Any]:
        """v1.11.1 (3B-Part-3 — myskoda #832 pattern) — push expected
        post-command values into ``self.vehicles[vin]`` immediately so
        the HA UI reflects the user action without waiting 10–30 s for
        the API roundtrip. Returns a snapshot of the previous values
        so the caller can revert on failure.

        Notifies HA listeners (``async_set_updated_data``) right away —
        the entity ``is_locked`` / ``hvac_mode`` / etc. flips before
        the actual command reaches the backend. Pattern lifted from
        ``skodaconnect/myskoda`` PR #832 ("Optimistic state for lock
        and air-conditioning"), where users complained that the lock
        switch felt unresponsive without it.
        """
        previous: dict[str, Any] = {}
        with self._vehicles_lock:
            current = self.vehicles.get(vin)
            if not isinstance(current, dict):
                return previous
            for key, value in fields.items():
                previous[key] = current.get(key)
                current[key] = value
        # v2.17.2 (#666) — hold these values across the next few polls so a
        # slow backend reflecting the command doesn't snap the UI back.
        import time  # noqa: PLC0415
        expiry = time.monotonic() + _OPTIMISTIC_HOLD_SECONDS
        hold_root = getattr(self, "_optimistic_hold", None)
        if hold_root is None:
            hold_root = self._optimistic_hold = {}
        holds = hold_root.setdefault(vin, {})
        for key, value in fields.items():
            holds[key] = (value, expiry)
        # Push the optimistic snapshot to HA so entities update now.
        try:
            self.async_set_updated_data(dict(self.vehicles))
        except Exception:  # noqa: BLE001
            # async_set_updated_data may be a no-op in some test contexts —
            # the data dict mutation above is what really matters.
            pass
        return previous

    def _optimistic_revert(self, vin: str, previous: dict[str, Any]) -> None:
        """Restore the snapshot returned by ``_optimistic_set`` after a
        failed command. Same notify-after-mutate pattern."""
        if not previous:
            return
        with self._vehicles_lock:
            current = self.vehicles.get(vin)
            if not isinstance(current, dict):
                return
            for key, value in previous.items():
                current[key] = value
        # Command failed → drop the hold so the backend state takes over at once.
        hold_root = getattr(self, "_optimistic_hold", None)
        if hold_root:
            holds = hold_root.get(vin)
            if holds:
                for key in previous:
                    holds.pop(key, None)
                if not holds:
                    hold_root.pop(vin, None)
        try:
            self.async_set_updated_data(dict(self.vehicles))
        except Exception:  # noqa: BLE001
            pass

    def _apply_optimistic_hold(
        self, vin: str, fresh: dict[str, Any]
    ) -> dict[str, Any]:
        """Reconcile a freshly-polled vehicle dict with any optimistic holds.

        For each held key: drop the hold once the window elapses OR the backend
        value matches the optimistic one (confirmed); otherwise keep the
        optimistic value in ``fresh`` so a command's effect doesn't snap back
        while VW's backend catches up (#666). Mutates + returns ``fresh``."""
        hold_root = getattr(self, "_optimistic_hold", None)
        if not hold_root:
            return fresh
        holds = hold_root.get(vin)
        if not holds:
            return fresh
        import time  # noqa: PLC0415
        now = time.monotonic()
        for key in list(holds):
            value, expiry = holds[key]
            if now >= expiry:
                del holds[key]                     # window elapsed → trust backend
            elif key in fresh and fresh[key] == value:
                del holds[key]                     # backend caught up → confirmed
            else:
                # No optimistic key is in CARRY_FORWARD_FIELDS, so none carries a marker.
                fresh[key] = value                 # still pending → hold optimistic
        if not holds:
            hold_root.pop(vin, None)
        return fresh

    async def _cariad_cmd_optimistic(
        self,
        vin: str,
        method: str,
        optimistic: dict[str, Any],
        **kwargs: Any,
    ) -> None:
        """Optimistic-UI variant of ``_cariad_cmd``.

        Sets the expected post-command state immediately, dispatches the
        actual API command, and reverts the UI state on failure. Used by
        actuator wrappers (``async_lock``, ``async_start_climatisation``
        etc.) where the API takes 10–30 s and the UI would otherwise feel
        unresponsive.

        The downstream ``_cariad_cmd`` already records command outcome
        into ``FeatureState`` (Phase 2), so this layer adds nothing new
        beyond UI responsiveness.
        """
        previous = self._optimistic_set(vin, optimistic)
        try:
            await self._cariad_cmd(vin, method, **kwargs)
        except Exception:
            self._optimistic_revert(vin, previous)
            raise

    # Map command-method-name → command-class for per-VIN-per-class lock.
    # v1.13.0 (#63 Phase 2). Same class = mutually-exclusive (e.g. you
    # can't start_climate while stop_climate is mid-flight). Different
    # class = parallel (you CAN unlock while charging command runs).
    _COMMAND_CLASS = {
        "command_lock": "lock",
        "command_unlock": "lock",
        # Porsche tailgate unlock gets its OWN class, not "lock": My Porsche
        # 20.26.37 tracks it in a separate ``TrunkCommandStatus`` state machine
        # alongside the door-lock one, i.e. the backend runs the two in
        # parallel. Folding it into "lock" would make a trunk press sit behind
        # an in-flight lock/unlock for no backend reason.
        "command_unlock_trunk": "trunk",
        "command_start_climate": "climate",
        "command_stop_climate": "climate",
        "command_set_climate_temperature": "climate",
        # v2.10.0 - rich climate-start (Audi + VW EU). Same class as the
        # basic start so the per-VIN lock serializes start <-> rich-start
        # and prevents the user double-firing both in quick succession.
        "command_start_climate_control": "climate",
        "command_start_charging": "charging",
        "command_stop_charging": "charging",
        "command_set_target_soc": "charging",
        "command_set_charge_mode": "charging",
        "command_set_min_soc": "charging",
        "command_set_max_charge_current": "charging",
        # v2.18.0 — battery care caps the top of the charge, so it shares the
        # charging lock: firing it against an in-flight target-SoC change would
        # have the two settings racing on the same backend object.
        "command_set_battery_care": "charging",
        "command_set_battery_care_target": "charging",
        "command_start_window_heating": "window_heating",
        "command_stop_window_heating": "window_heating",
        "command_flash": "flash",
        "command_wake": "wake",
        "command_set_departure_timer": "departure_timer",
        # v1.14.0 (#28) — Audi ICE Remote Engine Start/Stop. Both share
        # the "engine" class so a stop request waits for an in-flight
        # start (and vice versa) instead of overlapping.
        "command_engine_start": "engine",
        "command_engine_stop": "engine",
        # v1.17.1 (Bruno-Collection) — cabin ventilation (SEAT/CUPRA).
        # Separate class from window_heating because the OLA backend
        # accepts both concurrently.
        "command_start_ventilation": "ventilation",
        "command_stop_ventilation": "ventilation",
        # Škoda active ventilation — own lock class (a Škoda car never also
        # carries the SEAT/CUPRA "ventilation" command).
        "command_start_active_ventilation": "active_ventilation",
        "command_stop_active_ventilation": "active_ventilation",
        # v1.17.1 (Bruno-Collection + pycupra) — Webasto aux heating.
        # SEAT/CUPRA only. Separate "aux_heating" class so it doesn't
        # block normal climatisation commands.
        "command_start_aux_heating": "aux_heating",
        "command_stop_aux_heating": "aux_heating",
        # v1.17.1 (#36) — Navigation send-destination. Own class so it
        # doesn't serialise with other commands (it's a fire-and-forget
        # PUT, no need to coordinate with locks/climate/etc.).
        "command_send_destination": "destination",
    }

    async def _cariad_cmd(self, vin: str, method: str, **kwargs: Any) -> None:
        """Dispatch a command to the CARIAD client then refresh state.

        v1.9.1 (Capability-Filter Phase 2, #56) — every command outcome
        flows into ``FeatureState`` automatically:

        - **Success** → ``record_command_success(vin, method)`` flips
          ``supported_by_vehicle`` and ``entitled_by_account`` to ``True``
          and clears ``last_error``. So a once-broken command that starts
          working again (e.g. after subscription renewal) re-appears
          without a HA restart.
        - **Failure** → ``classify_command_failure(err)`` derives a
          ``CommandFailureReason`` from the body content (spin_error,
          subscription, entitlement keywords) plus HTTP status, and
          ``record_command_failure(vin, method, reason)`` updates the
          ``FeatureState`` flags accordingly. The exception still
          propagates so HA shows the user a service-call error — auto-
          classification is purely additive bookkeeping.

        v1.13.0 (#63 Phase 2) — wraps every command in a per-VIN
        per-command-class asyncio.Lock with 60s timeout. Prevents
        double-click storms from generating overlapping API calls (which
        the CARIAD backend rate-limits and frequently rejects with 429
        once they pile up).
        """
        if self._cariad_client is None:
            _LOGGER.error("VW Group Connect: no CARIAD client — cannot execute %s", method)
            return
        # v1.13.0 (#63 Phase 2) — acquire per-VIN per-class lock.
        # Different classes (lock / climate / charging / etc.) can run
        # in parallel; same-class commands serialize. asyncio.timeout
        # (Python 3.11+) prevents deadlock if a hung command never
        # releases the lock — after 60s we proceed anyway.
        cmd_class = self._COMMAND_CLASS.get(method, method)
        lock = self._get_command_lock(vin, cmd_class)
        # b7 (grounded audit P1-1) — time only LOCK ACQUISITION, never command
        # execution. The old code wrapped the whole dispatch (which included a full
        # multi-VIN async_request_refresh) in a 60s timeout, so a slow / multi-VIN /
        # portal account blew the budget and then RE-DISPATCHED the physical command
        # UNLOCKED → a non-idempotent charge/unlock/aux-heat was sent to the car
        # TWICE. No competitor re-issues on timeout. On a contended lock we now
        # surface a soft "busy" error and never re-send; the refresh moved out of
        # the locked/timed section entirely (see below).
        try:
            await asyncio.wait_for(lock.acquire(), _COMMAND_LOCK_TIMEOUT)
        except TimeoutError:
            _LOGGER.warning(
                "VW Group Connect: %s(%s) skipped — another same-class command is "
                "still running after %ss",
                method, mask_vin(vin), _COMMAND_LOCK_TIMEOUT,
            )
            raise HomeAssistantError(
                f"{method} skipped: another command for this vehicle is still "
                "in progress"
            ) from None
        try:
            # Read-only Mode applies without a reload, so a control created
            # before it was switched on (or a command queued on this lock)
            # still lands here: refuse it at the last step before the car.
            if self.is_read_only():
                raise ServiceValidationError(
                    "Read-only mode is enabled. Disable it in the integration "
                    "options to send vehicle commands.",
                    translation_domain=DOMAIN,
                    translation_key="read_only_mode_active",
                )
            await self._dispatch_cmd_locked(vin, method, **kwargs)
        finally:
            lock.release()
            # A companion command can trip the request-limit pause and stamps
            # the command gap; persist both now, not on the next poll, so a
            # restart in between keeps them. No-op for other channels.
            self._persist_companion_rate_limit()
        # b7 — refresh AFTER the command completes, OUTSIDE the lock and the
        # command's own error scope. A refresh/portal error must never be recorded as
        # a command failure (P2-twin) nor surfaced as a failed button press, and the
        # heavy multi-VIN refresh must not count against the command-lock budget (that
        # coupling is what used to trip the 60 s timeout). Awaited so callers still see
        # fresh state on return, but in its own guard so it can't masquerade as a
        # command error. Only reached on success — a failed dispatch re-raises out of
        # the finally above, exactly as before.
        try:
            await self.async_request_refresh()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "VW Group Connect: post-command refresh failed for %s(%s) [%s]",
                method, mask_vin(vin), type(exc).__name__,
            )

    async def _dispatch_cmd_locked(self, vin: str, method: str, **kwargs: Any) -> None:
        """Inner dispatch — assumes per-VIN-per-class lock already held.

        Extracted so the lock-with-timeout wrapper in ``_cariad_cmd``
        stays readable. Same try/except as v1.9.1 + Phase 2 + v1.10.1
        parse-guard pipeline.
        """
        # #2161 — decided once per command, before it is sent.
        normal_first = _normal_path_first(self, vin, method)
        try:
            fn = getattr(self._cariad_client, method)
            if normal_first:
                from .cariad.api.vw_eu import (  # noqa: PLC0415
                    normal_command_path_first,
                )

                with normal_command_path_first():
                    await fn(vin, **kwargs)
            else:
                await fn(vin, **kwargs)
            # b7 (grounded audit P1-1 / P2-twin) — the post-command refresh moved to
            # the caller (_cariad_cmd), OUTSIDE this try and the command lock, so a
            # refresh/portal error is no longer misclassified as a command failure
            # and the multi-VIN refresh no longer eats the command-lock budget.
            try:
                self.record_command_success(vin, method)
            except Exception:  # noqa: BLE001
                pass  # bookkeeping must never affect command outcome
            _LOGGER.debug("VW Group Connect: %s(%s) OK", method, mask_vin(vin))
        except Exception as err:  # noqa: BLE001
            from .cariad.exceptions import (  # noqa: PLC0415
                VehicleCommandError,
                classify_command_failure,
            )

            try:
                reason = classify_command_failure(err)
                self.record_command_failure(vin, method, reason)
                _LOGGER.info(
                    "VW Group Connect: %s(%s) classified as %s",
                    method, mask_vin(vin), reason.value,
                )
            except Exception:  # noqa: BLE001
                pass
            # class + status only — raw err str() can carry the VIN-path command
            # URL; the classified reason is already logged one branch up.
            #
            # #584 (@Joassens) — EXCEPT for a VehicleCommandError that carries
            # its own reason. He read a refusal that explains itself in full in
            # the UI ("the car's gateway accepted your S-PIN and then refused
            # this integration's client identity…") and found the log file had
            # only "VehicleCommandError (status=None)" for the same event. Every
            # reason this class carries is prose written for the owner and
            # already shown to them, so withholding it from the log protects
            # nothing and costs the one reader who has only the log — which, on
            # a command, is usually the person being asked for it.
            # ``classify_command_failure``'s verdict goes out at INFO, a level
            # many installs never record.
            #
            # The blanket rule above still holds for everything else, but note
            # WHY: it is not about APIError, whose message has been redacted to
            # ``<vin>`` since #1355 (``_redact_url`` in exceptions.py). It is
            # about the arbitrary exceptions that also land in this handler —
            # an aiohttp, httpx or adb-shell error whose ``str()`` nobody here
            # has vetted and which can carry a full URL or response body.
            _reason = getattr(err, "reason", "") if isinstance(
                err, VehicleCommandError
            ) else ""
            if _reason:
                _LOGGER.error(
                    "VW Group Connect: %s(%s) failed: %s (status=%s) — %s",
                    method, mask_vin(vin), type(err).__name__,
                    getattr(err, "status", None), _reason,
                )
            else:
                _LOGGER.error(
                    "VW Group Connect: %s(%s) failed: %s (status=%s)",
                    method, mask_vin(vin), type(err).__name__,
                    getattr(err, "status", None),
                )
            # b15 — a two-way primary (Audi BFF) that refuses a command with an
            # auth 401/403 (the shape a revoked device-grant takes) → try the
            # durable MBB fallback ONCE before surfacing, iff the user opted in
            # and the car is MBB-eligible (both settled at arm time). MBB success
            # ends here; MBB failure falls through and surfaces the ORIGINAL BFF
            # error, never the fallback's.
            fb = (
                self._mbb_normal_first_fallback(method, err)
                if normal_first
                else self._mbb_command_fallback(method, err)
            )
            if fb is not None:
                try:
                    await getattr(fb, method)(vin, **kwargs)
                    # b7 — refresh moved to the caller (_cariad_cmd); keep it out of
                    # this try so a refresh error isn't misread as a fallback failure.
                    try:
                        self.record_command_success(vin, method)
                    except Exception:  # noqa: BLE001
                        pass
                    _LOGGER.info(
                        "VW Group Connect: %s(%s) recovered via the MBB fallback"
                        " after the BFF refused it (HTTP %s).",
                        method, mask_vin(vin), getattr(err, "status", "?"),
                    )
                    return
                except Exception as fb_err:  # noqa: BLE001
                    _LOGGER.info(
                        "VW Group Connect: MBB fallback for %s(%s) also failed"
                        " (%s) — surfacing the original BFF error.",
                        method, mask_vin(vin), type(fb_err).__name__,
                    )
            # Škoda: mysmob refused in a way that proves the car never saw the
            # command (and mysmob is the channel expected to be retired). Try the
            # official public API ONCE. Same contract as the MBB branch above:
            # success ends here, failure surfaces the ORIGINAL mysmob error. The
            # official client's own AuthenticationError is a CariadError rather
            # than an APIError, so letting it escape would show a traceback for a
            # button press — it is swallowed here by construction.
            sk = self._skoda_official_command_fallback(vin, method, err, kwargs)
            if sk is not None:
                try:
                    await getattr(sk, method)(vin)
                    try:
                        self.record_command_success(vin, method)
                    except Exception:  # noqa: BLE001
                        pass
                    _LOGGER.info(
                        "VW Group Connect: %s(%s) recovered via the official Škoda"
                        " API after mysmob refused it (HTTP %s).",
                        method, mask_vin(vin), getattr(err, "status", "?"),
                    )
                    return
                except Exception as sk_err:  # noqa: BLE001
                    _LOGGER.info(
                        "VW Group Connect: the official Škoda API also refused"
                        " %s(%s) (%s) — surfacing the original error.",
                        method, mask_vin(vin), type(sk_err).__name__,
                    )
            # v2.18.0 (#659) — surface the failure instead of letting the raw
            # APIError escape. HA doesn't know our exception types, so it logged
            # "Unexpected exception" and showed the user a Python traceback for
            # pressing a button; a reporter's log caught it verbatim. We already
            # classified the failure one line up — the least we can do is say so.
            #
            # Deliberately narrow. Only a backend REFUSAL becomes a user-facing
            # error:
            # - HomeAssistantError subclasses (our own pre-flight guards) already
            #   render cleanly and carry a translation key — pass them through.
            # - APIError is the car saying no. That belongs in front of the user.
            # - Anything else is OUR bug (a TypeError, a bad assumption). Those
            #   must keep bubbling as a traceback: wrapping them would disguise
            #   a programming error as a normal command failure and we'd never
            #   hear about it.
            from .cariad.exceptions import (  # noqa: PLC0415
                APIError,
                SpinError,
                VehicleCommandError,
            )

            # Our own S-PIN guard (missing / wrong / locked S-PIN) is an
            # actionable user error, not a bug — but SpinError is a CariadError,
            # not a HomeAssistantError, so without this it fell into the
            # "not APIError → re-raise raw" branch below and HA logged an
            # "Unexpected exception" traceback for pressing a button. Surface it
            # as a clean validation error instead.
            if isinstance(err, SpinError):
                raise ServiceValidationError(str(err)) from err
            # v2.24.2 — VehicleCommandError has exactly the same problem and was
            # simply never carried over when the above was fixed in v2.17.1: it
            # is a CariadError but not an APIError, so it also fell through to
            # the raw re-raise and produced an "Unexpected exception" traceback.
            # The usual way to hit it is a gateway-denied MBB operationList,
            # where the message is already a complete explanation ("<service>
            # not available on this vehicle"). A refusal we can explain in one
            # sentence should not look to the user like the integration crashed.
            if isinstance(err, VehicleCommandError):
                # Companion: a refusal that carries its own translation (rule 9,
                # an app build not verified for commands) keeps it.
                cause = err.__cause__
                key = getattr(cause, "translation_key", None)
                if isinstance(key, str) and self.is_companion():
                    raise ServiceValidationError(
                        str(err),
                        translation_domain=DOMAIN,
                        translation_key=key,
                        translation_placeholders=getattr(cause, "translation_placeholders", None),
                    ) from err
                raise ServiceValidationError(str(err)) from err
            if isinstance(err, HomeAssistantError) or not isinstance(err, APIError):
                raise
            # v2.20.0 (#752) — if the vehicle's own capabilities document
            # explains WHY this command is gated (subscription inactive, car
            # doesn't offer it, T&C pending, …), append that so the user gets an
            # actionable reason instead of a bare backend 404. Purely additive:
            # any failure in the lookup leaves the original message untouched.
            # Only enrich when the failure actually classifies as a
            # capability/entitlement gate — otherwise a stale cached limitation
            # could be misattributed to a transient failure (e.g. the car is
            # briefly offline while the cached caps still say licenseExpired).
            msg = str(err)
            try:
                from .cariad.exceptions import (  # noqa: PLC0415
                    CommandFailureReason,
                    classify_command_failure,
                    extract_safe_error_code,
                )

                # #1355 — str(APIError) no longer carries the body, so surface the
                # SAFE backend error CODE (enum-like, e.g. USER_NOT_AUTHORIZED) so
                # the user still learns what the car said without leaking the body.
                _code = extract_safe_error_code(getattr(err, "body", ""))
                if _code and _code not in msg:
                    msg = f"{msg} ({_code})"
                if classify_command_failure(err) in (
                    CommandFailureReason.MISSING_CAPABILITY,
                    CommandFailureReason.NOT_ENTITLED,
                    CommandFailureReason.SUBSCRIPTION_EXPIRED,
                ):
                    gate = self.command_gating_reason(vin, method)
                    if gate is not None:
                        msg = f"{msg} — {gate[1]}"
            except Exception:  # noqa: BLE001
                pass  # enrichment must never change the command outcome
            raise HomeAssistantError(msg) from err

    #: The Škoda commands the official public API actually implements with the
    #: SAME signature as the mysmob one — vin and nothing else. Aux heating is
    #: deliberately absent although an official method exists: the coordinator
    #: passes ``spin=`` for Škoda while the official method takes
    #: ``(vin, target_c=None)``, and the official client holds ONE entry-wide
    #: S-PIN where the coordinator resolves it per VIN (#759). On a multi-car
    #: entry that would send the wrong PIN, and repeated wrong PINs are how
    #: S-PINs get locked.
    _SKODA_OFFICIAL_COMMANDS: frozenset[str] = frozenset({
        "command_start_charging",
        "command_stop_charging",
        "command_start_climate",
        "command_stop_climate",
        "command_start_active_ventilation",
        "command_stop_active_ventilation",
    })

    #: mysmob failures that PROVE the car never saw the command. Everything else
    #: is treated as "may have executed" and must not be retried on a second
    #: channel — see the b7 note in ``_cariad_cmd`` about a non-idempotent
    #: command reaching the car twice. In particular NOT 5xx and NOT the
    #: transient ``APIError(0)``: neither shows whether the POST was delivered
    #: and only the response lost (which is also why ``base._request`` no longer
    #: sends a command again after one, #2241), and a 429 or 430 is the backend
    #: limiting this account, where a
    #: second channel is the last thing that should be touched.
    _SKODA_FALLBACK_STATUSES: frozenset[int] = frozenset({401, 403, 404})

    def _skoda_official_command_fallback(
        self, vin: str, method: str, err: Exception, kwargs: dict[str, Any],
    ) -> Any | None:
        """The official Škoda client to retry this command on, or None.

        mysmob carries every Škoda command today and is expected to be retired;
        the official public API implements six of them. This is the narrow bridge
        between the two, shaped exactly like ``_mbb_command_fallback``: one
        attempt, only on a refusal that proves nothing was actuated, and the
        ORIGINAL error surfaces if the second channel fails too.

        Returns None — i.e. no fallback — for anything outside that: a command
        the official API has no route for, any kwargs at all (the official
        signatures take ``vin`` only, and a blind splat would raise TypeError
        into the user's face), a non-Škoda entry, ``mysmob_only`` mode, a VIN
        without a key, or an exhausted official quota.
        """
        # Cheapest guards first, and read the ENTRY, never the client: a
        # MagicMock test client auto-vivifies any attribute to something truthy,
        # which is how a fallback gate silently stops gating (same hazard the MBB
        # selector documents below).
        try:
            if str(self.entry.data.get(CONF_BRAND, "")).lower() != "skoda":
                return None
        except Exception:  # noqa: BLE001
            return None
        if method not in self._SKODA_OFFICIAL_COMMANDS:
            return None
        if kwargs:
            # Both sides take vin only. A caller that passes anything else is
            # either a signature drift or a different command wearing the same
            # name — either way, not ours to translate.
            return None
        # Read the mode from the entry at command time. The client's cached
        # ``_official_mode`` is only refreshed on read cycles and can be stale
        # after an options change.
        if self._skoda_official_mode() == "mysmob_only":
            return None
        from .cariad.exceptions import APIError  # noqa: PLC0415
        if isinstance(err, HomeAssistantError) or not isinstance(err, APIError):
            return None
        if getattr(err, "status", None) not in self._SKODA_FALLBACK_STATUSES:
            return None
        client = getattr(self, "_cariad_client", None)
        getter = getattr(client, "official_command_connector", None)
        fb = getter(vin) if callable(getter) else None
        if fb is None:
            return None
        return fb if callable(getattr(fb, method, None)) else None

    def _mbb_command_fallback(self, method: str, err: Exception) -> Any | None:
        """b15 — the armed MBB fallback connector to retry a command on, or None.

        Non-None ONLY when: the two-way primary client has an MBB fallback armed
        (a device-grant Audi that opted in — already MBB-eligible, settled at arm
        time), the failure is a BFF AUTH REFUSAL (``APIError`` 401/403, the shape
        a revoked device-grant takes), and the command method exists on the MBB
        connector. Deliberately NARROW: our own ``HomeAssistantError`` guards, an
        ``SpinError`` / ``VehicleCommandError`` (both non-APIError), a capability
        / entitlement gate, and a transient 5xx / timeout / 404 all return None —
        MBB can't fix those, and a needless second call just doubles the failure."""
        # Gate on the explicit config flag via a REAL dict lookup first — never
        # ``getattr(client, "_mbb_fallback")`` alone, which a MagicMock test
        # client would auto-vivify to a truthy value (mirrors the MagicMock-safe
        # gating in ``_mbb_command_channel_client``). Also the cheapest guard.
        try:
            if not self.entry.data.get(CONF_MBB_COMMAND_FALLBACK):
                return None
        except Exception:  # noqa: BLE001
            return None
        from .cariad.exceptions import APIError  # noqa: PLC0415
        if isinstance(err, HomeAssistantError) or not isinstance(err, APIError):
            return None
        if getattr(err, "status", None) not in (401, 403):
            return None
        client = getattr(self, "_cariad_client", None)
        getter = getattr(client, "mbb_fallback_connector", None)
        fb = getter() if callable(getter) else None
        if fb is None:
            return None
        return fb if callable(getattr(fb, method, None)) else None

    def _mbb_normal_first_fallback(self, method: str, err: Exception) -> Any | None:
        """#2161 — the Car-Net connector to retry on, for a command that went
        through the normal path FIRST on an Audi entry (``_normal_path_first``).

        The channel connector itself is the fallback there. Same trigger as
        ``_mbb_command_fallback`` and nothing wider: an ``APIError`` 401/403 from
        the normal path. A timeout, a 5xx, a 404, a 429, a ``VehicleCommandError``
        or our own ``HomeAssistantError`` return None, because the outcome may be
        unknown and a second send could actuate twice.

        Two refinements over that trigger (second review, 2026-12-01): a 403
        that says the S-PIN was wrong is NOT retried, because a second wrong
        attempt counts toward the S-PIN lockout; and an ``AuthenticationError``
        (the normal path's 401 whose token refresh failed) IS retried, because
        the request was refused before it was processed and Car-Net, the old
        first path, can still send it."""
        from .cariad.exceptions import (  # noqa: PLC0415
            APIError,
            AuthenticationError,
            classify_command_failure,
        )
        if isinstance(err, HomeAssistantError):
            return None
        if isinstance(err, AuthenticationError):
            pass
        elif not isinstance(err, APIError):
            return None
        elif getattr(err, "status", None) not in (401, 403):
            return None
        elif classify_command_failure(err) in (
            CommandFailureReason.SPIN_REQUIRED,
            CommandFailureReason.MISSING_CAPABILITY,
        ):
            return None
        fb = getattr(getattr(self, "_cariad_client", None), "_mbb_command", None)
        if fb is None:
            return None
        return fb if callable(getattr(fb, method, None)) else None

    async def async_set_charge_mode(self, vin: str, mode: str) -> None:
        """Set charging mode (MANUAL / TIMER / PREFERRED_CHARGING_TIMES)."""
        await self._cariad_cmd(vin, "command_set_charge_mode", mode=mode)

    async def async_set_min_soc(self, vin: str, min_soc: int) -> None:
        """Set minimum SoC for PHEV departure timer."""
        await self._cariad_cmd(vin, "command_set_min_soc", min_soc=min_soc)

    async def async_set_max_charge_current(self, vin: str, ampere: int) -> None:
        """Set max AC charge current in Amperes.

        v1.12.0 (#91 follow-up) — actual API call now wired (was raise
        ServiceValidationError pre-1.12.0 because the CARIAD command
        didn't exist). Goes through ``_cariad_cmd`` so v1.10.1 parse-
        guard + v1.9.1 FeatureState auto-recording apply.
        """
        await self._cariad_cmd(vin, "command_set_max_charge_current", ampere=ampere)

    async def async_start_window_heating(self, vin: str) -> None:
        # v1.11.1 (3B-Part-3) — optimistic UI for window heating switch.
        await self._cariad_cmd_optimistic(
            vin, "command_start_window_heating",
            optimistic={"window_heating_front": True, "window_heating_back": True},
        )

    async def async_stop_window_heating(self, vin: str) -> None:
        # v1.11.1 (3B-Part-3) — optimistic UI.
        await self._cariad_cmd_optimistic(
            vin, "command_stop_window_heating",
            optimistic={"window_heating_front": False, "window_heating_back": False},
        )

    async def async_wake_vehicle(self, vin: str) -> None:
        # v1.12.0 (#55) — wake_count_today counter + soft cap.
        #
        # The vehicle limits remote wake-ups per day (typically 3-5,
        # depending on backend) to protect the 12V battery. Once
        # exceeded the car silently ignores wake requests until midnight.
        # Pre-1.12.0 we polled blindly; now:
        #
        # 1. Track per-VIN wake count today (UTC midnight reset)
        # 2. Soft-cap at ``_WAKE_BUDGET_PER_DAY`` (default 3) — raise
        #    ServiceValidationError before hitting the API to spare a
        #    pointless wake attempt that would just fail
        # 3. Sensor ``wake_count_today`` surfaces the count for users +
        #    automations to budget
        #
        # Hard cap is conservative — users who want 5 can override via
        # service call directly (this method only protects automations
        # from runaway loops). The "max 3/day" mirrors what upstream
        # CC-* maintainers documented for the underlying backend limits.
        from datetime import datetime, timezone  # noqa: PLC0415

        now = datetime.now(tz=timezone.utc)
        today = now.date()
        # v1.13.0 (#63 Phase 3) — 5-minute anti-double-click cooldown
        # per VIN. Catches "user pressed wake button twice quickly" or
        # automation-bug repeat triggers BEFORE incrementing the daily
        # budget. In-memory only (restart resets — that's fine, restart
        # is intentional).
        # v1.25.0 PR-D: state moved to ``self._dispatcher`` (CommandDispatcher).
        last_at = self._ensure_dispatcher()._wake_last_at.get(vin)
        if last_at is not None and (now - last_at) < _WAKE_COOLDOWN:
            remaining_s = int((_WAKE_COOLDOWN - (now - last_at)).total_seconds())
            _LOGGER.warning(
                "VW Group Connect: wake cooldown active for %s (%ds remaining). "
                "Last wake at %s. Refusing to spare 12V battery.",
                mask_vin(vin), remaining_s, last_at.isoformat(timespec="seconds"),
            )
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="wake_cooldown_active",
                translation_placeholders={
                    "remaining_s": str(remaining_s),
                    "cooldown_min": str(int(_WAKE_COOLDOWN.total_seconds() // 60)),
                },
            )

        if not hasattr(self, "_wake_counts"):
            self._wake_counts: dict[str, tuple[Any, int]] = {}
        last_date, count = self._wake_counts.get(vin, (today, 0))
        if last_date != today:
            count = 0
            last_date = today
        if count >= _WAKE_BUDGET_PER_DAY:
            _LOGGER.warning(
                "VW Group Connect: wake budget exhausted for %s (%d/%d today). "
                "Refusing further wake calls until midnight UTC to protect "
                "the 12V battery. See sensor.wake_count_today.",
                mask_vin(vin), count, _WAKE_BUDGET_PER_DAY,
            )
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="wake_budget_exhausted",
                translation_placeholders={
                    "count": str(count),
                    "budget": str(_WAKE_BUDGET_PER_DAY),
                },
            )
        # Increment optimistically — if the API call fails we DON'T
        # decrement (the wake-attempt itself counted from the backend's
        # perspective, e.g. it still got logged + may still have woken
        # the modem partially).
        count += 1
        self._wake_counts[vin] = (today, count)
        # v1.13.0 (#63 Phase 3) — record cooldown timestamp.
        # v1.25.0 PR-D: state moved to dispatcher.
        self._ensure_dispatcher()._wake_last_at[vin] = now
        # Push count into vehicle data so the sensor sees it on next read.
        with self._vehicles_lock:
            current = self.vehicles.get(vin)
            if isinstance(current, dict):
                current["wake_count_today"] = count
        try:
            self.async_set_updated_data(dict(self.vehicles))
        except Exception:  # noqa: BLE001
            pass
        await self._cariad_cmd(vin, "command_wake")
