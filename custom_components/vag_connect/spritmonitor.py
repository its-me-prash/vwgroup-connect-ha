# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Spritmonitor.de — file each finished charging session in the owner's logbook.

Spritmonitor is a fuel and charging logbook: one entry per fill-up or charge,
with its odometer, its energy and its charge level, from which it works out
consumption. Its users type every charge in by hand. This module turns a
charging session the car's backend already reports (``recent_charging_sessions``
and ``last_charging_session_*``) into that entry, once, after the cable came out.

Home Assistant-free, like ``abrp.py``: the plug-in tracking, the matching, the
entry and the HTTP calls are plain functions, unit-tested without an HA
install. ``spritmonitor_push.py`` keeps the state and decides when to send.

**What a session lacks, the plug-in supplies.** A session record has its start,
its energy, its duration and AC/DC, but no odometer and (except Porsche) no
charge level at the end. Both come from the car's own readings while it stood
on the cable: :func:`observe` keeps one plug-in per cable-in, with the odometer
read while plugged in and the charge level once charging had stopped. A session
belongs to the plug-in during which it started.

**Only complete, measured sessions.** A plug-in is sent once it is over and a
session of it has arrived, with the session's own kWh. A session without its
energy, or a plug-in without an odometer, is not sent (and the reason is
logged): no estimates, no partial records. A plug-in without a reliable end
level goes as a partial charge without one, so its energy is not lost.

**One plug-in, one entry, once.** Each entry carries a ``clientid`` derived
from the plug-in, and Spritmonitor stores a repeat of it as the same entry: a
reply lost on the way never makes a duplicate.

**The kWh is the car's figure.** The brands' session energy comes from the car
or the brand's backend, not from a meter on the wall, so the entry says so
(``charge_info`` ``source_vehicle``).
"""

from __future__ import annotations

import enum
import hashlib
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

from .cariad._channel_merge import is_held_source

_LOGGER = logging.getLogger(__name__)

API_URL = "https://api.spritmonitor.de/v1/"
# Spritmonitor's application id for VW Group Connect, issued by Spritmonitor
# for this integration. It names the client and grants nothing on its own
# (every call also needs the user's own token), so it lives in the repo.
APP_ID = "3d6316252640f58ead255159b53c2504"
# So Spritmonitor's logs can tell this integration from other Home Assistant
# setups, which share aiohttp's default agent.
USER_AGENT = (
    "VWGroupConnect/HomeAssistant "
    "(https://github.com/its-me-prash/vwgroup-connect-ha)"
)
TIMEOUT_S = 20

# Spritmonitor's own ids (its API's fuelsorts.json, tanks.json, quantityunits.json).
TANKTYPE_ELECTRICITY = 5
FUELSORT_ELECTRICITY = 19
FUELSORT_GREEN_ELECTRICITY = 24
ELECTRIC_FUELSORTS = frozenset({FUELSORT_ELECTRICITY, FUELSORT_GREEN_ELECTRICITY})
QUANTITY_UNIT_KWH = 5
KM_PER_MILE = 1.609344

# A charge that ended at this level or above is a full one. Anything less goes
# as a partial charge with its level, which gets a consumption of its own.
FULL_AT_PERCENT = 99.5
# Spritmonitor's limit on the charging duration (its fueling form).
DURATION_MAX_MIN = 60000

# How much earlier than the last "unplugged" reading a session may start and
# still belong to the next plug-in: the plug state is the car's last report,
# so a cable can go in before a poll that still reads "unplugged".
REPORT_LAG = timedelta(hours=1)
# A plug-in whose session never arrives is given up after this long.
WAIT_FOR_SESSION = timedelta(hours=48)
# How long after the unplug a plug-in waits before it is sent. Škoda's
# charging history is re-read at most hourly, so a plug-in that the backend
# records as two sessions (an interrupted charge) would otherwise go out with
# only the first one, and the second would be lost.
SETTLE = timedelta(minutes=70)
# Closed plug-ins kept per car. A car is plugged in a few times a day at most,
# and a plug-in is only ever due shortly after it ended.
KEEP_PLUGINS = 20


class Result(enum.Enum):
    """How a call to Spritmonitor went."""

    OK = "ok"
    # The user's token was refused (HTTP 401): a setting to fix.
    REJECTED = "rejected"
    # The application id was refused (HTTP 403): only a release fixes that.
    APP_REFUSED = "app_refused"
    # Spritmonitor refused the entry's values (``errors`` > 0, per field).
    INVALID = "invalid"
    # The Spritmonitor vehicle or tank takes no entries (deleted, someone
    # else's): a setting to fix, not a charge.
    NO_TARGET = "no_target"
    # Nothing usable came back: no network, a timeout, a server error.
    UNREACHABLE = "unreachable"


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """A Spritmonitor vehicle's electricity tank one car's charges go to."""

    vehicle: int
    tank: int
    label: str = ""
    trip_unit: str = "km"
    fuelsort: int = FUELSORT_ELECTRICITY
    # Sessions that started before this are never sent: no backfill.
    since: datetime | None = None

    @property
    def key(self) -> str:
        return f"{self.vehicle}:{self.tank}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "vehicle": self.vehicle,
            "tank": self.tank,
            "label": self.label,
            "trip_unit": self.trip_unit,
            "fuelsort": self.fuelsort,
            "since": self.since.isoformat() if self.since else None,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Target | None:
        if not isinstance(data, Mapping):
            return None
        vehicle, tank = _int(data.get("vehicle")), _int(data.get("tank"))
        if vehicle is None or tank is None:
            return None
        return cls(
            vehicle=vehicle,
            tank=tank,
            label=_text(data.get("label")),
            trip_unit=_text(data.get("trip_unit")) or "km",
            fuelsort=fuelsort(data.get("fuelsort")),
            since=_time(data.get("since")),
        )


def targets_from(settings: Any) -> dict[str, Target]:
    """The cars that send, by VIN, from the stored ``{vin: target}`` map."""

    if not isinstance(settings, Mapping):
        return {}
    found: dict[str, Target] = {}
    for vin, data in settings.items():
        target = Target.from_dict(data)
        if target is not None and target.since is not None:
            found[str(vin)] = target
    return found


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(str(value).strip())
    except ValueError:
        return None
    return number if number > 0 else None


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number


def _time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def fuelsort(value: Any) -> int:
    """An electricity fuel sort; anything else falls back to plain Electricity."""

    number = _int(value)
    return number if number in ELECTRIC_FUELSORTS else FUELSORT_ELECTRICITY


# --------------------------------------------------------------------------
# Plug-ins: what the car read while it stood on the cable
# --------------------------------------------------------------------------


def _reading(vehicle: Mapping[str, Any], key: str) -> float | None:
    """A value that may leave Home Assistant; one a held push source owns may not."""

    sources = vehicle.get("field_sources")
    if isinstance(sources, Mapping) and is_held_source(sources.get(key)):
        return None
    return _float(vehicle.get(key))


def plugged(vehicle: Mapping[str, Any]) -> bool | None:
    """Whether the cable is in; ``None`` when the car doesn't say."""

    if vehicle.get("is_charging") is True:
        return True
    connected = vehicle.get("plug_connected")
    if isinstance(connected, bool):
        return connected
    return None


def observe(state: dict[str, Any], vehicle: Mapping[str, Any], now: datetime) -> bool:
    """Fold one poll's readings into the car's plug-in state; ``True`` if it changed.

    ``state`` is the car's part of the stored state: ``open`` (the plug-in in
    progress, or ``None``), ``plugins`` (closed ones, oldest first) and
    ``free`` (the last poll that read the cable out).
    """

    cable = plugged(vehicle)
    if cable is None:
        return False
    odometer = _reading(vehicle, "odometer_km")
    soc = _reading(vehicle, "battery_soc")
    stamp = now.isoformat()
    current = state.get("open")
    if (
        cable
        and isinstance(current, dict)
        and odometer is not None
        and current.get("odometer") is not None
        and abs(odometer - float(current["odometer"])) >= 1
    ):
        # A car on the cable does not move. A plug state that still reads
        # "connected" while the odometer runs is a stale report: the plug-in
        # ended before this drive, and nothing read now belongs to it.
        _close(state, current, stamp)
        return True
    if cable:
        if not isinstance(current, dict):
            current = {
                "id": stamp,
                "after": state.get("free"),
                "first": stamp,
                "odometer": None,
                "soc_done": None,
            }
            state["open"] = current
        current["last"] = stamp
        if odometer is not None:
            current["odometer"] = odometer
        if soc is not None and vehicle.get("is_charging") is not True:
            # Charging has stopped (or the car doesn't say it is): this level
            # is the one the charge ended at, unless a later reading says
            # otherwise.
            current["soc_done"] = soc
        return True
    state["free"] = stamp
    if isinstance(current, dict):
        stood = (
            odometer is not None
            and current.get("odometer") is not None
            and abs(odometer - float(current["odometer"])) < 1
        )
        if stood and soc is not None:
            # The cable is out and the car hasn't moved: its level now is the
            # level the charge left it at.
            current["soc_settled"] = soc
        _close(state, current, stamp)
    return True


def _close(state: dict[str, Any], plugin: dict[str, Any], stamp: str) -> None:
    plugin["until"] = stamp
    plugins = state.setdefault("plugins", [])
    plugins.append(plugin)
    del plugins[:-KEEP_PLUGINS]
    state["open"] = None


# --------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Session:
    """One charging session, as the integration's coordinator fields carry it."""

    start: datetime
    kwh: float | None
    minutes: int | None
    current: str | None = None
    end_soc: float | None = None

    @property
    def end(self) -> datetime:
        return self.start + timedelta(minutes=self.minutes or 0)


# The session list's start key is not the same for every brand.
_START_KEYS = ("started_at", "start", "timestamp")


def sessions_of(vehicle: Mapping[str, Any]) -> list[Session]:
    """The car's recent sessions, oldest first, from the normalised fields."""

    found: dict[datetime, Session] = {}
    recent = vehicle.get("recent_charging_sessions")
    for item in recent if isinstance(recent, list) else []:
        if not isinstance(item, Mapping):
            continue
        start = next(
            (_time(item.get(key)) for key in _START_KEYS if _time(item.get(key))), None
        )
        if start is None:
            continue
        minutes = _float(item.get("duration_min"))
        current = _text(item.get("current_type")).upper() or None
        found[start] = Session(
            start=start,
            kwh=_float(item.get("kwh")),
            minutes=int(minutes) if minutes is not None else None,
            current=current,
            end_soc=_float(item.get("end_soc")),
        )
    start = _time(vehicle.get("last_charging_session_start"))
    if start is not None:
        known = found.get(start)
        minutes = _float(vehicle.get("last_charging_session_duration_min"))
        kwh = _float(vehicle.get("last_charging_session_kwh"))
        current = _text(vehicle.get("last_charging_session_current_type")).upper() or None
        found[start] = Session(
            start=start,
            kwh=kwh if kwh is not None else (known.kwh if known else None),
            minutes=(
                int(minutes) if minutes is not None else (known.minutes if known else None)
            ),
            current=current or (known.current if known else None),
            end_soc=known.end_soc if known else None,
        )
    return sorted(found.values(), key=lambda session: session.start)


def plugin_window(plugin: Mapping[str, Any], before: Mapping[str, Any] | None) -> tuple[datetime, datetime] | None:
    """When a session of this plug-in can have started: ``(after, until]``.

    ``before`` is the plug-in ahead of it, whose sessions must not be taken.
    """

    until = _time(plugin.get("until"))
    first = _time(plugin.get("first"))
    if until is None or first is None:
        return None
    after = _time(plugin.get("after"))
    lower = (after - REPORT_LAG) if after is not None else (first - REPORT_LAG)
    previous = _time(before.get("until")) if before else None
    if previous is not None and previous > lower:
        lower = previous
    return lower, until


def sessions_in(
    sessions: Iterable[Session], window: tuple[datetime, datetime]
) -> list[Session]:
    lower, upper = window
    return [session for session in sessions if lower < session.start <= upper]


# --------------------------------------------------------------------------
# The entry
# --------------------------------------------------------------------------


def client_id(vin: str, plugin_id: str, salt: str) -> str:
    """The entry's idempotency key: 32 hex digits, the same on every resend.

    ``salt`` is random and kept with the stored state, so the key, which holds
    the VIN, can't be traced back to it from the entry.
    """

    digest = hashlib.sha256(f"vag_connect|{salt}|{vin}|{plugin_id}".encode()).hexdigest()
    return digest[:32]


def _number(value: float, digits: int) -> str:
    text = f"{round(value, digits):.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


@dataclass(frozen=True)
class Entry:
    """What Spritmonitor's ``fueling.json`` gets, or why nothing is sent."""

    form: dict[str, str] | None = None
    skip: str | None = None


def charge_entry(
    plugin: Mapping[str, Any],
    sessions: Sequence[Session],
    *,
    vin: str,
    target: Target,
    tz: tzinfo,
    salt: str,
    first: bool = False,
) -> Entry:
    """The entry for one finished plug-in and the sessions that belong to it."""

    if not sessions:
        return Entry(skip="no_session")
    if any(session.kwh is None for session in sessions):
        return Entry(skip="no_energy")
    energy = sum(session.kwh or 0.0 for session in sessions)
    if round(energy, 2) <= 0:
        return Entry(skip="no_energy")
    odometer = _float(plugin.get("odometer"))
    if odometer is None:
        return Entry(skip="no_odometer")
    newest = max(sessions, key=lambda session: session.start)
    soc = newest.end_soc
    if soc is None:
        soc = _float(plugin.get("soc_settled"))
    if soc is None:
        soc = _float(plugin.get("soc_done"))
    # No reliable end level (a short stop the integration saw no settled
    # reading of): the charge still goes, as a partial one without a level.
    # Spritmonitor then carries its energy on to the next charge that has a
    # level, so the consumption stays right; leaving the charge out would
    # make that next consumption too low.

    if target.trip_unit == "mi":
        odometer /= KM_PER_MILE
    end = max(session.end for session in sessions)
    form: dict[str, str] = {
        "date": end.astimezone(tz).strftime("%d.%m.%Y"),
        "odometer": str(int(round(odometer))),
        "quantity": _number(energy, 2),
        "quantityunitid": str(QUANTITY_UNIT_KWH),
        "fuelsortid": str(target.fuelsort),
        "clientid": client_id(vin, _text(plugin.get("id")), salt),
    }
    if first:
        form["type"] = "first"
    elif soc is not None and soc >= FULL_AT_PERCENT:
        form["type"] = "full"
    else:
        form["type"] = "notfull"
    if form["type"] != "full" and soc is not None and soc >= 1:
        form["percent"] = _number(soc, 0)

    info = []
    currents = {session.current for session in sessions}
    if currents == {"AC"}:
        info.append("ac")
    elif currents == {"DC"}:
        info.append("dc")
    info.append("source_vehicle")
    form["charge_info"] = ",".join(info)

    if all(session.minutes for session in sessions):
        minutes = sum(session.minutes or 0 for session in sessions)
        form["charging_duration"] = str(min(DURATION_MAX_MIN, max(1, minutes)))
    return Entry(form=form)


def without_percent(form: Mapping[str, str]) -> dict[str, str]:
    """The entry again without its charge level (see :attr:`AddResult.percent_refused`)."""

    return {key: value for key, value in form.items() if key != "percent"}


# --------------------------------------------------------------------------
# The API
# --------------------------------------------------------------------------


def _headers(token: str) -> dict[str, str]:
    return {
        "Application-Id": APP_ID,
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
    }


async def _call(
    session: Any,
    path: str,
    *,
    token: str,
    data: Mapping[str, str] | None = None,
    params: Mapping[str, str] | None = None,
) -> tuple[Result, Any]:
    """One request; never raises, never logs the token.

    A non-200 answer other than 401/403 is ``UNREACHABLE`` with the HTTP
    status as its body, so a caller can tell a server error from silence.
    """

    import aiohttp  # noqa: PLC0415

    method = "POST" if data is not None else "GET"
    try:
        async with session.request(
            method,
            API_URL + path,
            headers=_headers(token),
            data=dict(data) if data is not None else None,
            params=dict(params) if params is not None else None,
            timeout=aiohttp.ClientTimeout(total=TIMEOUT_S),
        ) as response:
            if response.status == 401:
                return Result.REJECTED, None
            if response.status == 403:
                return Result.APP_REFUSED, None
            if response.status != 200:
                return Result.UNREACHABLE, response.status
            body = await response.json(content_type=None)
    except Exception as err:  # noqa: BLE001 — transport/timeout/bad JSON
        _LOGGER.debug("Spritmonitor %s failed: %s", path.split("/")[0], type(err).__name__)
        return Result.UNREACHABLE, None
    return Result.OK, body


def _label(vehicle: Mapping[str, Any], tank: Mapping[str, Any], *, tanks: int) -> str:
    name = " ".join(
        part for part in (_text(vehicle.get("make")), _text(vehicle.get("model"))) if part
    )
    sign = _text(vehicle.get("sign"))
    label = f"{name} ({sign})" if sign else name
    if tanks > 1:
        label = f"{label}, {_text(tank.get('name')) or tank.get('id')}"
    return label or f"#{vehicle.get('id')}"


async def async_targets(session: Any, *, token: str) -> tuple[Result, list[Target]]:
    """The user's Spritmonitor vehicles' electricity tanks, to choose from."""

    result, vehicles = await _call(session, "vehicles.json", token=token)
    if result is not Result.OK:
        return result, []
    if not isinstance(vehicles, list):
        return Result.UNREACHABLE, []
    targets: list[Target] = []
    for vehicle in vehicles:
        vehicle_id = _int(vehicle.get("id")) if isinstance(vehicle, Mapping) else None
        if vehicle_id is None:
            continue
        result, tanks = await _call(session, f"vehicle/{vehicle_id}/tanks.json", token=token)
        if result is not Result.OK:
            return result, []
        if not isinstance(tanks, list):
            continue
        known = [t for t in tanks if isinstance(t, Mapping) and _int(t.get("id")) is not None]
        for tank in known:
            if _int(tank.get("fuelsorttype")) != TANKTYPE_ELECTRICITY:
                continue
            tank_id = _int(tank.get("id"))
            assert tank_id is not None
            targets.append(
                Target(
                    vehicle=vehicle_id,
                    tank=tank_id,
                    label=_label(vehicle, tank, tanks=len(known)),
                    trip_unit=_text(vehicle.get("tripunit")) or "km",
                    fuelsort=await _last_fuelsort(
                        session, token=token, vehicle=vehicle_id, tank=tank_id
                    ),
                )
            )
    return Result.OK, targets


async def _last_fuelsort(session: Any, *, token: str, vehicle: int, tank: int) -> int:
    """The electricity sort the tank's newest entry used: an owner on green
    electricity keeps it. Plain Electricity when the tank is empty."""

    result, entries = await _call(
        session,
        f"vehicle/{vehicle}/tank/{tank}/fuelings.json",
        token=token,
        params={"limit": "1"},
    )
    if result is not Result.OK or not isinstance(entries, list) or not entries:
        return FUELSORT_ELECTRICITY
    newest = entries[0] if isinstance(entries[0], Mapping) else {}
    return fuelsort(newest.get("fuelsortid"))


async def async_tank_empty(
    session: Any, *, token: str, target: Target
) -> tuple[Result, bool | None]:
    """Whether the logbook tank has no entry yet; ``None`` when that can't be told."""

    result, entries = await _call(
        session,
        f"vehicle/{target.vehicle}/tank/{target.tank}/fuelings.json",
        token=token,
        params={"limit": "1"},
    )
    if result is Result.UNREACHABLE and entries == 404:
        return Result.NO_TARGET, None
    if result is not Result.OK:
        return result, None
    if not isinstance(entries, list):
        return Result.UNREACHABLE, None
    return Result.OK, not entries


@dataclass(frozen=True)
class AddResult:
    result: Result
    entry_id: int | None = None
    messages: tuple[str, ...] = ()
    # The HTTP status of an error answer (``UNREACHABLE`` only).
    status: int | None = None
    # The form refused the charge level: a battery-electric Spritmonitor
    # vehicle without its battery capacity refuses any entry that has one.
    percent_refused: bool = False


def _names_field(errors: Any, name: str) -> bool:
    if isinstance(errors, Mapping):
        return any(key == name or _names_field(value, name) for key, value in errors.items())
    return False


def _messages(errors: Any) -> list[str]:
    if isinstance(errors, Mapping):
        return [f"{key}: {text}" for key, value in errors.items() for text in _messages(value)]
    if isinstance(errors, list):
        return [text for item in errors for text in _messages(item)]
    return [str(errors)]


async def async_add(
    session: Any, *, token: str, target: Target, form: Mapping[str, str]
) -> AddResult:
    """File one entry. A repeat of the same ``clientid`` answers with the stored entry."""

    result, body = await _call(
        session,
        f"vehicle/{target.vehicle}/tank/{target.tank}/fueling.json",
        token=token,
        data=form,
    )
    if result is not Result.OK:
        status = body if isinstance(body, int) and not isinstance(body, bool) else None
        return AddResult(result, status=status)
    if isinstance(body, Mapping) and _int(body.get("errors")):
        errors = body.get("errormessages")
        if not isinstance(errors, Mapping):
            # The form's messages come per field; a plain list is the
            # controller's own refusal of the vehicle or tank.
            return AddResult(Result.NO_TARGET, messages=tuple(_messages(errors)))
        return AddResult(
            Result.INVALID,
            messages=tuple(_messages(errors)),
            percent_refused=_names_field(errors, "percent"),
        )
    if isinstance(body, Mapping):
        return AddResult(Result.OK, entry_id=_int(body.get("id")))
    return AddResult(Result.UNREACHABLE)
