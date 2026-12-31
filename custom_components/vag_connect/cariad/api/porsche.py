# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Porsche Connect API client — api.ppa.porsche.com.

Endpoints from CJNE/pyporscheconnectapi (Apache-2.0).
Clean-room reimplementation using aiohttp.
Source: https://github.com/CJNE/pyporscheconnectapi
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import time
import uuid
from datetime import date, datetime, timezone
from typing import Any

from aiohttp import ClientSession, ClientTimeout

from .._normalize import k_to_c
from .._util import drop_odometer_sentinel, safe_float
from .._util import mask_vin as _mask_vin
from ..auth.porsche import PorscheAuth
from ..exceptions import APIError, AuthenticationError, SpinError, TokenExpiredError, VehicleCommandError
from ..models import VehicleData, TokenSet

_LOGGER = logging.getLogger(__name__)

_API_BASE   = "https://api.ppa.porsche.com"
_X_CLIENT   = "41843fb4-691d-4970-85c7-2673e8ecef40"
# #1337 (v4.7.8) — same plain library User-Agent the auth layer now sends (the
# reference client uses ONE lib UA for both login and API reads); keep them
# identical so Porsche sees a single consistent client.
_USER_AGENT = "vag-connect-ha/4.7.13 (+https://github.com/its-me-prash/vwgroup-connect-ha)"
# #2097 — say which content codings this client wants instead of inheriting
# aiohttp's default. That default is not fixed: it is "gzip, deflate", plus
# "br" when brotli is importable, plus "zstd" on Python 3.14, where the decoder
# is in the standard library — so Home Assistant 2026.11 began offering codings
# this client had never offered before, with no change on our side (this file
# is byte-identical between the release that worked and the one that did not).
# @Gaut666 measured the effect on a real account: with the offer narrowed back
# to gzip and deflate the garage read works again; without it setup stops at
# "No vehicles found". What the backend does with the wider offer is NOT
# established — an unauthenticated probe answers gzip either way — so this pins
# the two codings every aiohttp build decodes by itself and claims no more.
_ACCEPT_ENCODING = "gzip, deflate"
# The body ``_request`` gives an APIError when a read dies on the transient path
# (status 0, three retries deep). ``get_status`` reads the class name back out
# of it for diagnostics (#2099), so both sites share the one spelling.
_TRANSIENT_PREFIX = "transient: "

# v1.25.0 PR-B: storm-protection constants (mirror of base.py)
_REFRESH_MAX_PER_HOUR = 3
_REFRESH_WINDOW_S = 3600

# b19 (CJNE-comparison #3) — bounded command-status poll. CJNE polls up to
# 240s for a terminal PERFORMED/ERROR state; that is too long to block a HA
# service call on. We poll for a much shorter window: an ERROR within it is
# still caught (the whole point — a rejected command no longer looks
# identical to a successful one), but a command still pending when the
# window closes is left for the next coordinator poll instead of blocking.
_COMMAND_POLL_INTERVAL_S = 2
_COMMAND_POLL_TIMEOUT_S = 20

# b19 (CJNE-comparison #13) — widened from a 17-key subset to CJNE's fuller
# set (const.py::MEASUREMENTS, Apache-2.0), so windows/parking-brake/alarm/
# convertible-top/charging-profile fields become available to parse. Not
# every key maps to a VehicleData field yet (see get_status) — requesting
# them is cheap and unblocks adding entities later without another
# request-shape change. NOT LIVE-VERIFIED beyond the fields already parsed
# before b19 — a vehicle owner's report is what confirms the rest actually
# come back populated.
#
# b20 (2026-09-08, full androguard enum dump of the real
# `de.porsche.app.api.connect.vehicledata.model.MeasurementType` class —
# vag-connect-porsche-full-endpoint-inventory-2026-09-08.md) — TWO
# corrections against that ground truth:
#   1. "CHARGING_STATE" was never a real measurement key (not in the 86/87
#      -member real enum, not in CJNE's own list either, and this project
#      never actually parsed it into anything — `charging_state` below has
#      always come from `CHARGING_SUMMARY.status`). Dropped — it was inert.
#   2. "TIRE_PRESSURE" (a single aggregate key) does not exist. The real
#      enum has four separate keys instead — see the TIRE_PRESSURE_* entries
#      below and the rewritten TPMS parsing in get_status. This is very
#      likely why TPMS sensors have been reporting nothing: the previous key
#      was requesting a measurement that doesn't exist.
# b20 follow-up (2026-09-08) — the 29 other genuinely-new keys that dump
# surfaced ARE requested below even though most of them are still not parsed
# into a VehicleData field. Requesting
# an unparsed key is zero-risk (this project's parser only ever reads keys
# it explicitly knows about; anything else just sits unused in the raw
# response) and it populates ``last_raw_responses`` (the Vehicle Data
# Scout capture) with the real payload shape — the fastest path to
# eventually building a sensor for any of these is a real user's
# diagnostics export showing what actually comes back, not guessing.
# CORRECTION (v4.7.12) — that b20 note called CHARGING_SESSION_HISTORY
# "ROW-only". Wrong, and it was the only reason the key looked unparseable
# for a chunk of the fleet: the measurement enum of My Porsche 20.26.37
# carries it in the PCNA flavour of the build as well as the ROW one, with
# an identical DTO. It is now parsed — see
# ``_parse_charging_session_history`` and ``get_status``.
# Deliberately still NOT requested:
#   - MDK_ACTIVATION_STATE/MDK_CARD_STATE/MDK_PAIRING_PASSWORD/
#     MDK_PAIRING_STATE (Mobile Digital Key pairing) — MDK_PAIRING_PASSWORD
#     in particular plausibly carries a live pairing credential; pulling
#     that into diagnostics exports for zero HA benefit is a privacy risk
#     this project's own redaction discipline argues against, not just
#     "low relevance."
#   - VTS_CERTIFICATE_LIST/VTS_CONFIGURATION (theft-tracking-system
#     certs/config) and GUIDANCE_SETTINGS (in-car nav UI settings) — pure
#     provisioning/app-UI data, genuinely nothing for a wider request to
#     set up here even at the raw-capture level.
# See the inventory doc for the full triage.
_MEASUREMENTS = (
    "BATTERY_LEVEL", "E_RANGE", "FUEL_LEVEL", "FUEL_RESERVE", "MILEAGE",
    "CHARGING_SUMMARY", "CHARGING_RATE", "CHARGING_SETTINGS",
    "CHARGING_PROFILES", "CLIMATIZER_STATE", "HVAC_STATE", "HEATING_STATE",
    "GPS_LOCATION", "LOCK_STATE_VEHICLE", "ALARM_STATE", "THEFT_STATE",
    "PARKING_BRAKE", "PARKING_LIGHT", "GLOBAL_PRIVACY_MODE",
    "REMOTE_ACCESS_AUTHORIZATION", "DEPARTURES", "TIMERS",
    "OPEN_STATE_DOOR_FRONT_LEFT", "OPEN_STATE_DOOR_FRONT_RIGHT",
    "OPEN_STATE_DOOR_REAR_LEFT", "OPEN_STATE_DOOR_REAR_RIGHT",
    "OPEN_STATE_LID_FRONT", "OPEN_STATE_LID_REAR", "OPEN_STATE_SUNROOF",
    "OPEN_STATE_SUNROOF_REAR", "OPEN_STATE_SPOILER", "OPEN_STATE_TOP",
    "OPEN_STATE_SERVICE_FLAP", "OPEN_STATE_CHARGE_FLAP_LEFT",
    "OPEN_STATE_CHARGE_FLAP_RIGHT",
    "OPEN_STATE_WINDOW_FRONT_LEFT", "OPEN_STATE_WINDOW_FRONT_RIGHT",
    "OPEN_STATE_WINDOW_REAR_LEFT", "OPEN_STATE_WINDOW_REAR_RIGHT",
    "MAIN_SERVICE_RANGE", "MAIN_SERVICE_TIME", "OIL_SERVICE_RANGE",
    "OIL_SERVICE_TIME", "INTERMEDIATE_SERVICE_RANGE",
    "INTERMEDIATE_SERVICE_TIME", "SERVICE_PREDICTIONS",
    "OIL_LEVEL_CURRENT", "OIL_LEVEL_MAX", "OIL_LEVEL_MIN_WARNING",
    "TIRE_PRESSURE_FRONT_LEFT", "TIRE_PRESSURE_FRONT_RIGHT",
    "TIRE_PRESSURE_REAR_LEFT", "TIRE_PRESSURE_REAR_RIGHT",
    # b20 follow-up — requested for Scout raw-capture only, not parsed yet.
    "BATTERY_CONDITION", "BEM_LEVEL", "BIDIRECTIONAL_CHARGING",
    "CAR_ALARMS_HISTORY", "CHARGING_SESSION", "CHARGING_SESSION_HISTORY",
    "CONNECT_CONTRACT", "DESTINATIONS", "DIRECT_CHARGING",
    "GLOBAL_TIMESTAMP", "HVAC_SUMMARY", "INSTRUMENT_CLUSTER_ALERTS",
    "LOCATION_ALARMS", "LOCATION_ALARMS_HISTORY", "OTA_CONSENT_STATUS",
    "OTA_UPDATE_DETAILS", "SPEED_ALARMS", "SPEED_ALARMS_HISTORY",
    "TIMEZONE", "TRIP_STATISTICS_MONTHLY_REPORT", "VALET_ALARM",
    "VALET_ALARM_HISTORY",
    # #2865: parse the current cyclic memory only. Short/long-term and
    # historical records remain available for Scout discovery.
    "TRIP_STATISTICS_SHORT_TERM", "TRIP_STATISTICS_SHORT_TERM_HISTORY",
    "TRIP_STATISTICS_LONG_TERM", "TRIP_STATISTICS_LONG_TERM_HISTORY",
    "TRIP_STATISTICS_CYCLIC", "TRIP_STATISTICS_CYCLIC_HISTORY",
    # My Porsche 21.26.46 added HIBERNATION_MODE ({isEnabled}) to its
    # measurement enum; the backend that serves that app knows the key.
    "HIBERNATION_MODE",
)

# HVAC_SUMMARY.status in My Porsche 21.26.46. ERROR means the run failed, so
# it counts as not running; anything outside both sets leaves the decision to
# the older CLIMATIZER_STATE.
_HVAC_RUNNING = frozenset({
    "ON", "HEATING", "COOLING", "VENTILATING", "HOLDING",
    "HEATING_HOLD", "COOLING_HOLD", "VENTILATING_HOLD",
})
_HVAC_STOPPED = frozenset({"OFF", "ERROR"})

_HH_MM = re.compile(r"^(\d{1,2}):(\d{2})$")
_TRIGGER = re.compile(
    r"^(\d{4}-\d{2}-\d{2})T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:?\d{2})$"
)


_DEPARTURE_DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")


def _read_departures(data: VehicleData, value: object) -> None:
    """Read the DEPARTURES list by the same IDs used by command_set_departure_timer.

    [Inference] Weekdays follow the My Porsche 21.26.46 test fixture.
    Only a one-off departure has been verified on a Cayenne Electric.
    """
    entries = value.get("list") if isinstance(value, dict) else None
    if not isinstance(entries, list):
        return
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        slot = str(entry.get("id"))
        if slot not in ("1", "2", "3"):
            continue
        # #2865: keep local wall time separate from the offset-aware schedule.
        details: dict[str, Any] = {}
        option = entry.get("chargingOption")
        if isinstance(option, str) and 0 < len(option.strip()) <= 64:
            details["charging_option"] = option.strip()
        climate = entry.get("isClimatizationEnabled")
        if isinstance(climate, bool):
            details["climate_enabled"] = climate
        local = entry.get("triggerDateTime")
        if isinstance(local, str) and "T" in local:
            try:
                stamp = datetime.fromisoformat(local)
            except ValueError:
                pass
            else:
                details["trigger_time"] = stamp.isoformat()
        if details:
            if data.departure_options is None:
                data.departure_options = {}
            data.departure_options[slot] = details
        enabled = entry.get("isEnabled")
        if isinstance(enabled, bool):
            setattr(data, f"departure_timer_{slot}_enabled", enabled)
        raw = entry.get("triggerDateTimeWithOffset")
        if not isinstance(raw, str):
            continue
        try:
            trigger = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        # Keep the vehicle's wall clock, including across midnight in UTC.
        if trigger.tzinfo is not None:
            setattr(data, f"departure_timer_{slot}_time", trigger.strftime("%H:%M"))
            setattr(data, f"departure_timer_{slot}_at", trigger.isoformat())
            # [Inference] The fixture uses full English weekday names.
            repeat = entry.get("repeatOn")
            names = (
                {day.upper() for day in repeat if isinstance(day, str)}
                if isinstance(repeat, list) else set()
            )
            days = [day[:3].lower() for day in _DEPARTURE_DAYS if day in names]
            setattr(data, f"departure_timer_{slot}_repeat", bool(days))
            setattr(data, f"departure_timer_{slot}_weekdays", ",".join(days) or None)


def _read_departure_climate(
    data: VehicleData, charging_at: Any, hvac_at: Any, temperature: Any,
) -> None:
    """[Inference] A Cayenne reported both targets at departure with HVAC off.

    This is a scheduled target, not a running climate ETA. Keep it on the
    matching timer so the calendar does not create another event.
    """
    if not data.departure_options:
        return
    targets: set[datetime] = set()
    for raw in (charging_at, hvac_at):
        if raw is None:
            continue
        if not isinstance(raw, str):
            return
        try:
            target = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return
        if target.tzinfo is None or target.year <= 1970:
            return
        targets.add(target)
    if len(targets) != 1:
        return

    # Compare instants across offsets, but preserve the departure's local time.
    matches = []
    for slot, details in data.departure_options.items():
        when = getattr(data, f"departure_timer_{slot}_at")
        if (
            details.get("climate_enabled") is True
            and getattr(data, f"departure_timer_{slot}_enabled")
            and when and datetime.fromisoformat(when) in targets
        ):
            matches.append((details, when))
    if len(matches) != 1:
        return
    details, when = matches[0]
    details["climate_target_at"] = when

    # [Inference] The scheduled value matched HVAC_SUMMARY in Kelvin.
    # Only use it as a fallback within the climate control's 16–30 °C range.
    kelvin = _reading(temperature)
    if data.target_temperature is None and kelvin is not None and 289.15 <= kelvin <= 303.15:
        data.target_temperature = k_to_c(kelvin)


def _read_vehicle_status(data: VehicleData, measurements: dict[str, Any]) -> None:
    """Read #2865 status fields without inferring commands or update availability.

    [Inference] The EU data catalogue associates BEM with the auxiliary
    battery. Porsche supplies an enum, so keep the raw management status
    independent of charge percentages, voltage and low-battery warnings.
    """
    def value(key: str, member: str) -> Any:
        item = measurements.get(key)
        return item.get(member) if isinstance(item, dict) else None

    for source, member, target in (
        ("GLOBAL_PRIVACY_MODE", "isEnabled", "global_privacy_mode"),
        ("OTA_CONSENT_STATUS", "isConsentGiven", "ota_consent_given"),
        ("E_RANGE", "isRouteBasedRange", "route_based_range"),
    ):
        flag = value(source, member)
        if isinstance(flag, bool):
            setattr(data, target, flag)
    offset = value("TIMEZONE", "offset")
    if isinstance(offset, str) and re.fullmatch(r"[+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00", offset):
        data.vehicle_utc_offset = offset
    stamp = value("GLOBAL_TIMESTAMP", "timestamp")
    if isinstance(stamp, str):
        try:
            parsed = datetime.fromisoformat(stamp)
        except ValueError:
            pass
        else:
            if parsed.tzinfo is not None:
                # [Inference] #2865: timestamp of the overview snapshot.
                # Individual fields may be newer. Do not advance last_seen_at
                # (vehicle contact) or last_updated_at (local poll).
                data.data_captured_at = parsed.isoformat()
    for source, member, target in (
        ("BEM_LEVEL", "status", "bem_status"),
        ("HVAC_SUMMARY", "type", "climate_system_type"),
    ):
        code = value(source, member)
        if isinstance(code, str) and 0 < len(code.strip()) <= 64:
            setattr(data, target, code.strip())
    supported = value("BEM_LEVEL", "supportedStatuses")
    if isinstance(supported, list):
        data.bem_supported_statuses = [
            s.strip() for s in supported[:32] if isinstance(s, str) and 0 < len(s.strip()) <= 64
        ]


def _departure_trigger(current: object, wanted: str) -> str:
    """Return the ``triggerDateTimeWithOffset`` for a requested departure time.

    My Porsche 21.26.46 serialises the trigger as an ISO 8601 string with an
    offset. A full ISO time with an offset is taken as given. ``HH:MM`` keeps
    the date and offset of the current trigger and replaces the time of day.
    Anything else raises, so nothing is sent.
    """
    wanted = wanted.strip()
    hh_mm = _HH_MM.match(wanted)
    if hh_mm:
        hour, minute = int(hh_mm.group(1)), int(hh_mm.group(2))
        cur = _TRIGGER.match(current) if isinstance(current, str) else None
        if hour > 23 or minute > 59 or cur is None:
            raise VehicleCommandError(
                "DEPARTURES_EDIT",
                f"cannot place {wanted!r} on the current departure time {current!r}",
            )
        return f"{cur.group(1)}T{hour:02d}:{minute:02d}:00{cur.group(2)}"
    try:
        parsed = datetime.fromisoformat(wanted.replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise VehicleCommandError(
            "DEPARTURES_EDIT",
            f"departure time {wanted!r} is neither HH:MM nor an ISO time with an offset",
        )
    return wanted


# ── b23 (competitor-triage ADOPT #1) — wire already-fetched `mf` fields ──────
# porsche.py already REQUESTS the full mf set above but ``get_status`` dropped
# the windows / spoiler / charge-flap / service-flap / parking-brake / parking-
# light / oil-level / service-time measurements. The helpers below wire them
# onto VehicleData fields that already drive entities for other brands.
#
# INNER-VALUE SHAPES — GROUNDED against a REAL Taycan mf capture (a public CJNE
# ha-porscheconnect issue paste, corroborated across every measurement in it and
# matching CJNE's own parsing). The open-state family is ``{"isOpen": bool}``
# (an earlier revision guessed an ``openState`` STRING from the androguard enum
# names — wrong; the enum dump gives the KEYS, not the value field names), and
# parking brake/light are ``{"isOn": bool}``. Service-time is ``{"days": int}``.
# Only OIL_LEVEL_CURRENT was disabled on that capture, so its inner shape stays
# unverified behind the defensive numeric reader. Every helper fail-softs to
# ``None`` so a not-yet-seen shape degrades to "unknown", never a crash or a
# wrong reading.


def _battery_temperature_c(value: Any) -> float | None:
    """Convert a My Porsche BATTERY_CONDITION reading, excluding placeholders."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Reject implausible Kelvin readings (including zero, NaN and infinity).
    if not 173.15 <= value <= 473.15:
        return None
    return k_to_c(value)


def _mf_is_open(value: Any) -> bool | None:
    """OPEN_STATE_* → bool (True == open). Real shape ``{"isOpen": bool}``."""
    if isinstance(value, dict):
        is_open = value.get("isOpen")
        if isinstance(is_open, bool):
            return is_open
    return None


def _read_trip_memories(data: VehicleData, measurements: dict[str, Any]) -> None:
    """Read #2865 in final units, following the VW and EU Data Act windows."""
    from math import isfinite

    # [Inference] The current short-term record matches the newest history
    # entry on the Cayenne. Follow the portal's last-trip convention. Keep
    # trip memory distance separate from lifetime_distance_km (odometer).
    for period, end_field in (
        ("SHORT_TERM", "last_trip_timestamp"),
        ("LONG_TERM", "long_term_trip_ended_at"),
        ("CYCLIC", "cyclic_trip_ended_at"),
    ):
        trip = measurements.get(f"TRIP_STATISTICS_{period}")
        if not isinstance(trip, dict):
            continue
        end = trip.get("tripEndTime")
        if isinstance(end, str):
            try:
                stamp = datetime.fromisoformat(end)
            except ValueError:
                pass
            else:
                if stamp.tzinfo is not None:
                    setattr(data, end_field, stamp.isoformat())
        if period == "CYCLIC":
            continue
        for key, short, long in (
            ("distanceKm", "last_trip_distance_km", "lifetime_trip_distance_km"),
            ("avgSpeedKmh", "last_trip_avg_speed_kmh", "lifetime_avg_speed_kmh"),
            ("drivingTimeMinutes", "last_trip_duration_min", "lifetime_travel_time_min"),
            ("avgKwhPerHundredKm", "short_term_avg_electric_consumption_kwh_100km",
             "lifetime_avg_electric_consumption_kwh_100km"),
        ):
            value = trip.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            if isinstance(value, float) and not isfinite(value):
                continue
            if key != "avgKwhPerHundredKm" and value < 0:
                continue
            if key == "drivingTimeMinutes":
                if value != int(value):
                    continue
                value = int(value)
            setattr(data, short if period == "SHORT_TERM" else long, value)


def _mf_is_on(value: Any) -> bool | None:
    """PARKING_BRAKE / PARKING_LIGHT → bool. Real shape ``{"isOn": bool}``."""
    if isinstance(value, dict):
        is_on = value.get("isOn")
        if isinstance(is_on, bool):
            return is_on
    return None


# Porsche maintenance response with component descriptions and criticality text:
# https://github.com/wisq/porsche_conn_ex/blob/0981a698de6d33bf70b6f5e147b083719da7584e/test/support/server_responses.ex#L617-L804
_SERVICE_COMPONENTS = {
    "0003": "inspection",
    "0005": "brake_pads",
    "0007": "brake_fluid",
    "0008": "tpms_battery_front_left",
    "0009": "tpms_battery_front_right",
    "0010": "tpms_battery_rear_left",
    "0011": "tpms_battery_rear_right",
    "0012": "cabin_air_filter",
    # [Inference] The only unmatched item in the Cayenne My Porsche service view.
    "0016": "first_aid_kit",
}


def _read_service_predictions(data: VehicleData, value: Any) -> None:
    """Read #2865 component data independently of the inspection distance.

    [Inference] Match the Cayenne overview to the named maintenance records
    and the owner's app display. Preserve raw codes and criticality values.
    """
    rows = value.get("list") if isinstance(value, dict) else None
    if not isinstance(rows, list):
        return
    items: list[dict[str, Any]] = []
    count = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = row.get("id")
        # Only the four-digit service codes observed on the Cayenne Electric.
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{4}", code):
            continue
        count += 1
        if count > 50:
            continue
        item: dict[str, Any] = {"code": code}
        if code in _SERVICE_COMPONENTS:
            item["component"] = _SERVICE_COMPONENTS[code]
        for source, target in (("isVisible", "visible"), ("isActive", "active")):
            if isinstance(row.get(source), bool):
                item[target] = row[source]
        # Preserve the reset reading verbatim. Its unit is unverified.
        for source, target in (("criticality", "criticality"), ("odometerLastReset", "odometer_last_reset_raw")):
            if type(row.get(source)) is int:
                item[target] = row[source]
        # My Porsche showed no service needed for the four displayed items.
        # Only interpret the verified integer value, never True or an unknown level.
        if item.get("criticality") == 1:
            item["status"] = "no_service_required"
        raw = row.get("timestampLastReset")
        if isinstance(raw, str):
            try:
                stamp = datetime.fromisoformat(raw)
            except ValueError:
                pass
            else:
                if stamp.tzinfo is not None:
                    item["last_reset"] = stamp.isoformat()
        items.append(item)
    if items or not rows:
        data.service_predictions = items
        data.service_item_count = count


def _charge_reading(value: Any) -> float | None:
    """Accept only finite, non-negative JSON numbers from CHARGING_RATE."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = safe_float(value)
    return number if number is not None and math.isfinite(number) and number >= 0 else None


def _mf_number(value: Any, candidate_keys: tuple[str, ...]) -> float | None:
    """Fail-soft numeric from a measurement value dict (or a bare number).

    ``bool`` is rejected (it's an ``int`` subclass but never a real reading);
    numeric-as-string ("80", "5.5") is accepted. ``None`` when nothing usable.
    """
    src: Any = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        src = value
    elif isinstance(value, dict):
        for key in candidate_keys:
            raw = value.get(key)
            if isinstance(raw, bool):
                continue
            if isinstance(raw, (int, float)):
                src = raw
                break
            if isinstance(raw, str):
                try:
                    src = float(raw)
                    break
                except ValueError:
                    continue
    if isinstance(src, (int, float)) and not isinstance(src, bool):
        return float(src)
    return None


def _reading(value: Any) -> float | None:
    """Accept finite JSON numbers, including zero and signed deltas."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _read_cyclic_trip(data: VehicleData, trip: Any) -> None:
    """Read the current cycle in Porsche's published units, without rescaling."""
    if not isinstance(trip, dict):
        return
    distance = _reading(trip.get("distanceKm"))
    speed = _reading(trip.get("avgSpeedKmh"))
    minutes = _reading(trip.get("drivingTimeMinutes"))
    if distance is not None and distance >= 0:
        data.cyclic_trip_distance_km = distance
    if speed is not None and speed >= 0:
        data.cyclic_trip_avg_speed_kmh = speed
    if minutes is not None and minutes >= 0 and minutes.is_integer():
        data.cyclic_trip_duration_min = int(minutes)
    data.cyclic_trip_avg_electric_consumption_kwh_100km = _reading(trip.get("avgKwhPerHundredKm"))


# ── v4.7.12 — CHARGING_SESSION_HISTORY → charging-session fields ─────────────
# GROUNDING: the ``CHARGING_SESSION_HISTORY`` measurement of My Porsche
# 20.26.37 (verified in both flavours of that build; its DTO is unchanged from
# 20.26.31). Value shape:
#   {"lastModified": "<ISO-8601>",
#    "list": [{"id", "startChargingDateTimeWithOffset",
#              "endChargingDateTimeWithOffset", "plugInDateTimeWithOffset",
#              "plugOutDateTimeWithOffset", "netDurationS": int,
#              "chargeType": "AC"|"DC"|"AWC"|"UNKNOWN",
#              "averageChargingPowerkW": float, "peakChargingPowerkW": float,
#              "totalChargedEnergykWh": float, "startSoC": int,
#              "endSoC": int}, ...]}
#
# WHY sort instead of taking ``list[0]``: the DTO documents no ordering and
# the app itself sorts before rendering, so "newest" has to be derived from
# the start stamp — trusting payload order would silently publish a
# three-week-old session as "last charge" whenever the backend reorders.
#
# WHY no ``total_charged_energy_kwh``: the list is a rolling 28-day window, so
# summing it is NOT a lifetime counter. Feeding that into the
# TOTAL_INCREASING energy sensor would make its long-term statistics jump
# backwards every time an old session ages out of the window — worse than
# having no cumulative sensor for Porsche at all.


def _session_start_ts(session: dict[str, Any]) -> float:
    """Sortable epoch seconds from a session's start stamp.

    A missing/unparseable stamp sorts oldest so a malformed entry can never
    displace the genuinely newest session.
    """
    raw = session.get("startChargingDateTimeWithOffset")
    if not isinstance(raw, str) or not raw:
        return float("-inf")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _read_histories(data: VehicleData, measurements: dict[str, Any]) -> None:
    """Keep all dated rows returned per memory (#2865), newest first."""
    from math import isfinite

    for term in ("short_term", "long_term", "cyclic", "alarm"):
        alarm = term == "alarm"
        key = "CAR_ALARMS_HISTORY" if alarm else f"TRIP_STATISTICS_{term.upper()}_HISTORY"
        history = measurements.get(key)
        rows = history.get("list") if isinstance(history, dict) else None
        if not isinstance(rows, list):
            continue
        dated: list[tuple[datetime, dict[str, Any]]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw = row.get("triggeredDateTime" if alarm else "tripEndTime")
            if not isinstance(raw, str):
                continue
            try:
                stamp = datetime.fromisoformat(raw)
            except ValueError:
                continue
            if stamp.tzinfo is None:
                continue
            item: dict[str, Any] = {"triggered_at" if alarm else "timestamp": stamp.isoformat()}
            if alarm:
                reason = row.get("type")
                if isinstance(reason, str) and 0 < len(reason.strip()) <= 64:
                    item["type"] = reason.strip()
            else:
                for source, target in (
                    ("distanceKm", "distance_km"), ("avgSpeedKmh", "avg_speed_kmh"),
                    ("drivingTimeMinutes", "duration_min"), ("avgKwhPerHundredKm", "avg_electric_kwh_100km"),
                ):
                    value = row.get(source)
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        continue
                    if isinstance(value, float) and not isfinite(value):
                        continue
                    if source != "avgKwhPerHundredKm" and value < 0:
                        continue
                    if source == "drivingTimeMinutes" and value != int(value):
                        continue
                    item[target] = value
            dated.append((stamp, item))
        dated.sort(key=lambda pair: pair[0], reverse=True)
        recent = [item for _, item in dated]
        if alarm:
            if recent:
                data.recent_alarms = recent
                data.last_alarm_at = recent[0]["triggered_at"]
                data.alarm_reason = recent[0].get("type")
        elif recent or not rows:
            # [Inference] Cyclic entries appear to span charging stops on
            # the Cayenne. Keep Porsche's boundaries even when charging
            # sessions overlap, are missing or delivered no energy.
            if term == "short_term":
                data.recent_trips = recent
            else:
                setattr(data, f"{term}_trip_history", recent)


def _session_soc(value: Any) -> int | None:
    """startSoC / endSoC → 0..100 int, or ``None`` for anything implausible."""
    pct = _mf_number(value, ())
    if pct is None or not 0.0 <= pct <= 100.0:
        return None
    return int(round(pct))


def _compact_charging_session(session: dict[str, Any]) -> dict[str, Any] | None:
    """One history entry → the cross-brand compact session dict.

    ``started_at``/``kwh``/``duration_min`` are exactly the keys Skoda's
    ``recent_charging_sessions`` uses, so the existing sensor attributes read
    a Porsche list unchanged; the three Porsche-only extras ride along because
    the field is a plain ``list[dict[str, Any]]``. ``None`` when the entry
    carries nothing usable at all (the caller drops it).
    """
    started_at = session.get("startChargingDateTimeWithOffset")
    if not isinstance(started_at, str) or not started_at:
        started_at = None
    kwh = _mf_number(session.get("totalChargedEnergykWh"), ())
    peak_kw = _mf_number(session.get("peakChargingPowerkW"), ())
    # netDurationS is the charging time net of interruptions; HA's
    # last_charging_session_duration_min sensor is in minutes.
    seconds = _mf_number(session.get("netDurationS"), ())
    duration_min = (
        int(round(seconds / 60.0))
        if seconds is not None and seconds >= 0.0
        else None
    )
    entry: dict[str, Any] = {
        "started_at": started_at,
        "kwh": round(kwh, 2) if kwh is not None else None,
        "duration_min": duration_min,
        "start_soc": _session_soc(session.get("startSoC")),
        "end_soc": _session_soc(session.get("endSoC")),
        "peak_kw": round(peak_kw, 2) if peak_kw is not None else None,
    }
    from math import isfinite

    average = session.get("averageChargingPowerkW")
    if (isinstance(average, (float, int)) and not isinstance(average, bool) and average >= 0
            and (isinstance(average, int) or isfinite(average))):
        entry["average_kw"] = average
    for source, target in (
        ("endChargingDateTimeWithOffset", "ended_at"),
        ("plugInDateTimeWithOffset", "plugged_in_at"),
        ("plugOutDateTimeWithOffset", "unplugged_at"),
    ):
        raw = session.get(source)
        if isinstance(raw, str):
            try:
                stamp = datetime.fromisoformat(raw)
            except ValueError:
                continue
            if stamp.tzinfo is not None:
                entry[target] = stamp.isoformat()
    if all(value is None for value in entry.values()):
        return None
    return entry


def _parse_charging_session_history(
    value: Any,
) -> tuple[list[dict[str, Any]], str | None]:
    """CHARGING_SESSION_HISTORY value → (compact sessions, newest charge type).

    Sessions come back newest-first and capped at 10 (attribute payload, not
    state — the HA recorder stores it on every poll). The charge type is
    returned separately because the compact dict deliberately mirrors Skoda's
    key set. ``"UNKNOWN"`` is reported as ``None``: publishing it as a sensor
    state would look like a real current type.
    """
    if not isinstance(value, dict):
        return [], None
    raw_list = value.get("list")
    if not isinstance(raw_list, list):
        return [], None

    ordered = sorted(
        (item for item in raw_list if isinstance(item, dict)),
        key=_session_start_ts,
        reverse=True,
    )
    sessions: list[dict[str, Any]] = []
    charge_type: str | None = None
    seen: set[tuple[str, str]] = set()
    for item in ordered:
        compact = _compact_charging_session(item)
        if compact is None:
            continue
        # Use the session ID only for deduplication. Never publish it in HA.
        identifier, start = item.get("id"), compact["started_at"]
        if isinstance(identifier, str) and identifier and isinstance(start, str):
            if (identifier, start) in seen:
                continue
            seen.add((identifier, start))
        if not sessions:
            raw_type = item.get("chargeType")
            if isinstance(raw_type, str) and raw_type.upper() not in ("", "UNKNOWN"):
                charge_type = raw_type.upper()
        sessions.append(compact)
        if len(sessions) == 10:
            break
    return sessions, charge_type


# S-PIN hash, as My Porsche 21.26.46 builds it
# (de.porsche.mobile.paf.service.vehicle.core, static method on the command
# executor). Without a userChallenge: SHA-512 over the hex-decoded PIN and
# challenge. With one: PBKDF2-HMAC-SHA512 over the PIN characters, salt = the
# hex-decoded userChallenge, 100 000 rounds, 64 bytes, then SHA-512 over that
# key followed by the hex-decoded challenge. Upper-case hex either way. The
# userChallenge field has been in the answer model since at least 20.26.31.
_SPIN_PBKDF2_ROUNDS = 100_000
_SPIN_PBKDF2_BYTES = 64


def _spin_hash(pin: str, challenge: str, user_challenge: str | None) -> str:
    """Return the ``spin.hash`` value for a SPIN_CHALLENGE answer."""
    if user_challenge:
        key = hashlib.pbkdf2_hmac(
            "sha512", pin.encode("utf-8"), bytes.fromhex(user_challenge),
            _SPIN_PBKDF2_ROUNDS, _SPIN_PBKDF2_BYTES,
        )
        return hashlib.sha512(key + bytes.fromhex(challenge)).hexdigest().upper()
    return hashlib.sha512(bytes.fromhex(pin + challenge)).hexdigest().upper()


class PorscheClient:
    """Porsche Connect API client.

    Uses Auth0 PKCE (identity.porsche.com) — completely separate from IDK/CARIAD.
    Not a subclass of CariadBaseClient because the auth system is different.
    """

    # Home Assistant instance locale, pushed in by the coordinator (fail-soft
    # setattr) after construction, same as every other brand client. The login
    # forwards it to /authorize — see auth.porsche._locale_params.
    _ha_country: str = ""
    _ha_language: str = ""

    def __init__(
        self,
        session: ClientSession,
        email: str,
        password: str,
        spin: str = "",
    ) -> None:
        self._session = session
        self._email   = email
        self._password = password
        self._spin    = spin
        self._tokens: TokenSet | None = None
        # v4.7.8 (#1337) — diagnostics-visible outcome of the last vehicle
        # status read + once-per-VIN WARNING latch (see ``get_status``).
        self.probe_outcomes: dict[str, str] = {}
        self._status_warned: set[str] = set()
        # v4.7.7 (#1337) — token persistence hook. The coordinator assigns
        # ``_token_storage.save`` here (same contract as CariadBase) and calls
        # ``set_persisted_tokens`` on startup, so a solved-captcha login is
        # reused across restarts via the never-captcha-gated /oauth/token
        # refresh instead of re-running the interactive login every time.
        # Signature: ``async def on_tokens_changed(tokens: TokenSet) -> None``.
        self.on_tokens_changed: Any | None = None
        self._auth = PorscheAuth(session)
        # v1.25.0 PR-B: refresh-storm protection state
        self._refresh_lock: asyncio.Lock | None = None
        self._refresh_history: list[float] = []
        # #1866 — whether the budget has already reported itself as spent.
        # Same reason as ``CariadBaseClient._refresh_budget_reported``: the
        # refusal used to log at ERROR on every attempt, so a walled sign-in
        # produced an identical error line every poll cycle for hours.
        self._refresh_budget_reported: bool = False
        # v1.25.0 PR-B: rate-limit header capture (read by coordinator
        # for the requests_remaining_today sensor — matches CariadBase
        # surface so coordinator code stays brand-agnostic).
        self.last_rate_limit_remaining: int | None = None
        self.last_rate_limit_limit: int | None = None
        self.last_rate_limit_reset_at: int | None = None
        # v3.0.0 — raw responses for the Vehicle Data Scout + diagnostics export,
        # so a Porsche reporter's "Download diagnostics" surfaces its API shape
        # for grounding once the read path is unblocked. Redacted at export time.
        self.last_raw_responses: dict[str, Any] = {}

    async def authenticate(
        self,
        mfa_code: str | None = None,  # noqa: ARG002 — Porsche has no MFA on this path
        *,
        captcha_code: str | None = None,
        resume_state: str | None = None,
        resume_verifier: str | None = None,
        captcha_resume: dict | None = None,
    ) -> None:
        """Auth0 PKCE login.

        ``captcha_code``/``resume_state``/``resume_verifier`` resume a login
        that was interrupted by :class:`PorscheCaptchaRequiredError` — see
        ``PorscheAuth.authenticate`` for why the state/verifier must be the
        ones captured when the captcha was first raised, not fresh ones.
        ``captcha_resume`` (G5, #1337) carries the replay descriptor for a
        post-password captcha; it is forwarded verbatim.
        """
        # Hand the login the HA instance locale. The coordinator assigns
        # ``_ha_country``/``_ha_language`` AFTER this client is constructed, so
        # they are copied per call rather than snapshotted in __init__ (same
        # pattern as the vw_eu command helper). See auth.porsche._locale_params.
        self._auth._ha_country = str(getattr(self, "_ha_country", "") or "")
        self._auth._ha_language = str(getattr(self, "_ha_language", "") or "")
        self._tokens = await self._auth.authenticate(
            self._email, self._password,
            captcha_code=captcha_code,
            resume_state=resume_state,
            resume_verifier=resume_verifier,
            captcha_resume=captcha_resume,
        )
        _LOGGER.debug("Porsche Connect auth complete")
        await self._emit_tokens()

    def set_persisted_tokens(self, tokens: "TokenSet | None") -> None:
        """Restore a stored token set so startup can skip the interactive login.

        v4.7.7 (#1337). Mirrors ``CariadBase.set_persisted_tokens``: the
        coordinator calls this before deciding whether to ``authenticate()``.
        Only a token set carrying a usable ``refresh_token`` is restored — the
        Porsche captcha lives on the interactive login, never on the
        ``/oauth/token`` refresh, so a restored refresh token lets reads renew
        silently. A refresh that has died (401/403) falls back to a full login
        via the coordinator's existing not-a-portal retry path.
        """
        if tokens is not None and tokens.refresh_token:
            self._tokens = tokens

    async def _emit_tokens(self) -> None:
        """Persist the current tokens via the coordinator's save hook (fail-soft)."""
        if self.on_tokens_changed is None or self._tokens is None:
            return
        if not self._tokens.strategy:
            self._tokens.strategy = "porsche"
        try:
            await self.on_tokens_changed(self._tokens)
        except Exception:  # noqa: BLE001 — persistence is best-effort, never break auth
            _LOGGER.debug("Porsche: token persistence hook failed", exc_info=True)

    async def get_vehicles(self) -> list[str]:
        """Return list of VINs from Porsche Connect garage."""
        data = await self._get(f"{_API_BASE}/app/connect/v1/vehicles")
        vins = []
        for v in data if isinstance(data, list) else []:
            vin = v.get("vin") or v.get("VIN")
            if vin:
                vins.append(vin)
                _LOGGER.debug("Porsche: found VIN %s model=%s", _mask_vin(vin), v.get("modelName"))
        return vins

    async def get_status(self, vin: str) -> VehicleData:
        """Fetch full vehicle status from Porsche API.

        [Inference] Scout report #2865 identifies outdoorTemperature as a
        float without a unit. The Kelvin conversion follows targetTemperature
        and has not been verified against the My Porsche app.

        [Inference] The automatic plug setting is interpreted from observed
        Cayenne Electric behaviour after charging, pending app verification.

        b19 (CJNE-comparison #1/#2, corrected 2026-09-07): switched from two
        separate calls (a bare ``/vehicles/{vin}`` for meta + a
        ``/vehicles/{vin}/measurements?fields=...`` for measurements) to
        CJNE's live-proven single-call shape: one GET on ``/vehicles/{vin}``
        with repeated ``mf=`` query params (one per requested measurement
        key). It also sent a ``wakeUpJob`` UUID until the 21.26.46 comparison
        showed the app sends that only on refresh. The response carries both the base vehicle fields (vin,
        modelName, modelType, ...) and a top-level ``measurements`` array in
        the SAME payload — the previous two-call shape was never live-
        verified and may well have been hitting a non-existent sub-path.
        NOT LIVE-VERIFIED beyond the 2026-09-07 login test (which did not
        reach a vehicle) — this needs a real account with a car to confirm.
        """
        v = self._val
        d = VehicleData(vin=vin)

        # My Porsche 21.26.46 sends ``wakeUpJob`` only from its refresh
        # service (``command_wake`` here); its plain reads leave it out and
        # get the backend's stored state. A poll is a plain read.
        params = [("mf", key) for key in _MEASUREMENTS]
        try:
            overview = await self._get(
                f"{_API_BASE}/app/connect/v1/vehicles/{vin}", params=params,
            )
        except Exception as err:  # noqa: BLE001 — never crash a poll on one bad read
            # v4.7.8 (#1337) — a silently empty VehicleData looked exactly like
            # "this car has no data" (@mps222: 3 Porsches, every sensor blank,
            # no clue why). Record the outcome for diagnostics and say it ONCE
            # per VIN at WARNING; later polls stay at DEBUG.
            _kind = type(err).__name__
            _status = getattr(err, "status", None)
            # #2099 — a read that dies on the transient path carries status 0,
            # so the outcome used to be a bare "APIError": a payload that could
            # not be decoded, a timeout and a refused connection were
            # indistinguishable in a diagnostics file, and the class name only
            # ever reached a DEBUG line. Read it back out of the body
            # ``_request`` set. It is our own class name, never response text —
            # and the identifier check keeps it that way if that ever changes.
            _body = getattr(err, "body", "") or ""
            _transient = ""
            if not _status and _body.startswith(_TRANSIENT_PREFIX):
                _name = _body[len(_TRANSIENT_PREFIX):]
                if _name.isidentifier():
                    _transient = _name
            # Lazy-init: tests (and the raw-response capture below) build the
            # client via __new__ without __init__.
            if not hasattr(self, "probe_outcomes"):
                self.probe_outcomes = {}
            if not hasattr(self, "_status_warned"):
                self._status_warned = set()
            if _status:
                _outcome = f"{_kind}:{_status}"
            elif _transient:
                _outcome = f"{_kind}:transient:{_transient}"
            else:
                _outcome = _kind
            self.probe_outcomes["porsche_status"] = _outcome
            # An auth failure is NOT "one bad read": ``_request`` has already
            # refreshed + retried (and fallen back to a full login) before it
            # raises this, so the token is dead. Let it reach the coordinator,
            # which escalates to re-authentication when every car says so —
            # swallowing it here left users with silently empty entities and an
            # interactive login re-run up to 3x/hour with no prompt (#1337).
            if isinstance(err, AuthenticationError):
                _LOGGER.debug("Porsche get_status: authentication failed (%s)", _kind)
                raise
            if vin not in self._status_warned:
                self._status_warned.add(vin)
                _LOGGER.warning(
                    "Porsche ***%s: vehicle status read failed (%s%s) — its "
                    "entities stay empty until a read succeeds. If this persists "
                    "check the car's Porsche Connect contract and attach "
                    "diagnostics to an issue.",
                    vin[-6:], _kind,
                    f" HTTP {_status}" if _status
                    else (f" transient {_transient}" if _transient else ""),
                )
            else:
                _LOGGER.debug("Porsche get_status failed: %s", _kind)
            return d

        # v3.0.0 — capture the raw Porsche response for the Scout + diagnostics.
        if not hasattr(self, "last_raw_responses"):
            self.last_raw_responses = {}
        if isinstance(overview, dict):
            self.last_raw_responses["overview"] = overview

        if not isinstance(overview, dict):
            return d

        # ── Vehicle meta ─────────────────────────────────────────────────────
        d.model        = overview.get("modelName")
        d.model_year   = v(overview, "modelType", "year")
        d.manufacturer = "Porsche"
        engine = v(overview, "modelType", "engine", default="")
        d.is_electric    = engine == "BEV"
        d.is_hybrid      = engine == "PHEV"
        d.has_battery    = engine in ("BEV", "PHEV")
        d.has_combustion = engine in ("PHEV", "COMBUSTION")

        # ── Measurements ──────────────────────────────────────────────────────
        # CJNE only trusts entries whose own status says isEnabled (a disabled/
        # unsupported measurement can still appear in the array with a stale
        # or meaningless value) — mirror that filter.
        raw_measurements = overview.get("measurements")
        if isinstance(raw_measurements, list):
            m = {
                item["key"]: item.get("value", {})
                for item in raw_measurements
                if isinstance(item, dict)
                and item.get("key")
                and v(item, "status", "isEnabled", default=True)
            }

            _read_departures(d, m.get("DEPARTURES"))

            # v4.7.8 (#1337) — Porsche Connect contract state. Requested all along
            # but never parsed: a car whose contract lapsed reports its identity
            # and NO enabled measurements (@mps222, 3 cars, every sensor blank,
            # no clue why). An ENABLED CONNECT_CONTRACT measurement = active;
            # present-but-disabled = inactive; absent = unknown. Its value shape
            # is unverified on a live car, so only the enabled flag is read.
            _cc_raw = next(
                (it for it in raw_measurements
                 if isinstance(it, dict) and it.get("key") == "CONNECT_CONTRACT"),
                None,
            )
            d.connect_contract_active = (
                bool(v(_cc_raw, "status", "isEnabled", default=True))
                if _cc_raw is not None else None
            )
            # My Porsche 21.26.46: CONNECT_CONTRACT.value is
            # ``{lastModified?, isEnabled, until?}``. On an enabled
            # measurement the value's own flag decides, and ``until`` (a
            # timestamp) feeds the cross-brand subscription-end fields. A
            # disabled measurement keeps meaning "inactive", as above.
            _cc_val = _cc_raw.get("value") if isinstance(_cc_raw, dict) else None
            if d.connect_contract_active and isinstance(_cc_val, dict):
                _cc_flag = _cc_val.get("isEnabled")
                if isinstance(_cc_flag, bool):
                    d.connect_contract_active = _cc_flag
                _cc_until = _cc_val.get("until")
                if isinstance(_cc_until, str) and _cc_until:
                    try:
                        _cc_end = datetime.fromisoformat(_cc_until.replace("Z", "+00:00"))
                    except ValueError:
                        _cc_end = None
                    if _cc_end is not None:
                        if _cc_end.tzinfo is None:
                            _cc_end = _cc_end.replace(tzinfo=timezone.utc)
                        d.subscription_expiry_at = _cc_until
                        d.subscription_days_remaining = (
                            _cc_end - datetime.now(tz=timezone.utc)
                        ).days

            _read_trip_memories(d, m)

            d.battery_soc   = v(m, "BATTERY_LEVEL", "percent")
            # Cayenne Electric Scout and cached overview (follow-up to #2910).
            battery = m.get("BATTERY_CONDITION", {})
            d.battery_temp_c = _battery_temperature_c(v(battery, "batteryTemperatureK"))
            # [Inference] The reported endpoints stayed fixed as the temperature
            # changed. Keep them separate from measured cell extrema and ABRP.
            if d.battery_temp_c is not None:
                d.battery_reported_min_temperature_c = _battery_temperature_c(
                    v(battery, "minBatteryTemperatureK")
                )
                d.battery_reported_max_temperature_c = _battery_temperature_c(
                    v(battery, "maxBatteryTemperatureK")
                )
            # v2.2.1 Phase 8 PR #3 — split electric / combustion range
            # for Porsche cross-brand parity. Before this PR Porsche
            # only populated the aggregate `range_km` (or-fallback);
            # Skoda, VW EU, Audi, CUPRA, SEAT all expose per-source
            # split since v1.10.0+. Now Porsche EV (Taycan, Macan EV,
            # 911 Cayenne EV) + PHEV (Cayenne E-Hybrid, Panamera
            # E-Hybrid) join the parity.
            #
            # PPA measurement keys — CORRECTED against a real Taycan mf capture
            # (a public CJNE ha-porscheconnect paste, corroborated across every
            # measurement and matching CJNE's own parsing). The value member is
            # ``kilometers``, not ``distance``/``mileage``, which those reads
            # guessed from the androguard enum NAMES — so electric range and the
            # odometer were never actually populated on a real Porsche.
            #   - E_RANGE.kilometers → battery-only range in km
            #   - MILEAGE.kilometers → odometer
            # FUEL_LEVEL was absent on that BEV capture, so its combustion-range
            # / percent members stay as-is (still unverified) rather than being
            # changed on a guess.
            electric_range = v(m, "E_RANGE", "kilometers")
            combustion_range = v(m, "FUEL_LEVEL", "distanceToEmpty")
            if isinstance(electric_range, (int, float)):
                d.electric_range_km = int(electric_range)
            if isinstance(combustion_range, (int, float)):
                d.combustion_range_km = int(combustion_range)
            _read_vehicle_status(d, m)

            d.range_km      = electric_range or combustion_range
            d.fuel_level    = v(m, "FUEL_LEVEL", "percent")
            d.odometer_km   = drop_odometer_sentinel(v(m, "MILEAGE", "kilometers"))

            # Charging
            ch = m.get("CHARGING_SUMMARY", {})
            d.charging_state    = v(ch, "status")
            # DIRECT_CHARGING.status can be HIDDEN during active DIRECT AC charging.
            # The charging mode is independent of both status and AC/DC type.
            mode = v(ch, "mode")
            # [Inference] SINGLE_DEPARTURE was reported even after charging
            # finished. It describes the mode and does not identify a timer.
            if mode in ("DIRECT", "PROFILE", "SINGLE_DEPARTURE"):
                d.charge_mode = mode
            # v2.0.1 (#131 follow-up) — defensive parsing.
            if isinstance(d.charging_state, str):
                d.is_charging = d.charging_state.upper() in (
                    "CHARGING", "CHARGING_AC", "CHARGING_DC"
                )
            # [Inference] Ignore hidden forecasts and timestamps outside active charging.
            # Keep the vehicle's UTC offset for the timestamp sensor and calendar.
            eta = v(ch, "targetDateTimeWithOffset")
            if d.is_charging and v(ch, "showTimestamp") is not False and isinstance(eta, str):
                try:
                    target_at = datetime.fromisoformat(eta)
                except ValueError:
                    pass
                else:
                    if target_at.tzinfo is not None and target_at.year > 1970:
                        d.charge_target_time = eta
            # My Porsche 21.26.46: CHARGING_SUMMARY.reason is
            # {error?, warning?, pause?}. The most severe one present wins.
            _reason = v(ch, "reason")
            if isinstance(_reason, dict):
                for _part in ("error", "warning", "pause"):
                    _why = _reason.get(_part)
                    if isinstance(_why, str) and _why:
                        d.charging_reason = _why
                        break
            # [Inference] Cayenne Electric Scout and cached overview: this
            # optional maximum can differ from maxChargingPowerkW. The
            # limiting device is unknown. Never substitute one for the other.
            current_max = v(m, "CHARGING_RATE", "currentMaxChargingPowerkW")
            if d.is_charging and isinstance(current_max, (int, float)) and not isinstance(current_max, bool):
                kw = safe_float(current_max)
                if kw is not None and math.isfinite(kw) and kw >= 0:
                    d.current_max_charging_power_kw = kw
            # chargingPower lives on CHARGING_RATE, not CHARGING_SUMMARY (real
            # capture: CHARGING_RATE={"chargingPower","chargingRate"}) — the old
            # read from CHARGING_SUMMARY never returned a value.
            #
            # v4.7.11 (CJNE ha-porscheconnect #397) — Porsche moved the value to
            # a new member: newer cars (Macan Electric MY2026, Taycan facelift)
            # ship CHARGING_RATE.chargingPowerkW while chargingPower stays 0
            # (real capture: {"chargingPower":0,"chargingPowerkW":8.7}), so our
            # sensor read 0 kW while charging. Prefer chargingPowerkW when it is
            # present; fall back to the legacy chargingPower for older payloads
            # that carry only that member.
            _charge_kw = v(m, "CHARGING_RATE", "chargingPowerkW")
            if _charge_kw is None:
                _charge_kw = v(m, "CHARGING_RATE", "chargingPower")
            d.charging_power_kw = _charge_kw
            # Cayenne Electric Scout and cached overview. The charging type
            # (AC/DC) is independent of the selected mode. [Inference] A
            # completed charge can still report its type until unplugged.
            if d.is_charging or (
                isinstance(d.charging_state, str)
                and d.charging_state.upper() == "CHARGING_COMPLETED"
            ):
                current_type = v(ch, "type")
                if isinstance(current_type, str) and current_type.upper() in ("AC", "DC"):
                    d.charging_type = current_type.upper()
            if d.is_charging:
                # Legacy chargingRate has no confirmed unit. Never guess its scale.
                per_min = _charge_reading(v(m, "CHARGING_RATE", "chargingRatekmPerMin"))
                if per_min is not None and math.isfinite(per_min * 60):
                    d.charging_rate_kmh = round(per_min * 60, 6)
                # [Inference] The reported maximum accompanies the live reading.
                # It does not identify which device limits power or a measured peak.
                d.session_max_charging_power_kw = _charge_reading(
                    v(m, "CHARGING_RATE", "maxChargingPowerkW")
                )
            # Plug — CHARGING_SUMMARY.plugState does not exist. The real capture
            # carries a combined status enum ("CHARGING"/"NOT_PLUGGED"/…) on
            # CHARGING_SUMMARY.status; derive plug-connected from it (a BEV only
            # reports non-"NOT_PLUGGED" states while the cable is connected).
            if isinstance(d.charging_state, str):
                d.plug_connected = d.charging_state.upper() != "NOT_PLUGGED"
                d.plug_state = d.charging_state

            # b19 (CJNE-comparison #3.3) — target-SoC precedence chain ported
            # from CJNE's ``_update_vehicle_data`` (Apache-2.0): which field
            # actually carries the active target has been changing across
            # Porsche's live payloads within the last 8 days of CJNE's own
            # commit history (newer vehicles expose it directly on
            # CHARGING_SUMMARY; others need CHARGING_SETTINGS or the active
            # CHARGING_PROFILES entry). Checked defensively in both castings
            # CJNE's and this repo's code have each used (targetSoC/targetSoc)
            # since neither has been live-verified against a current payload.
            # NOT LIVE-VERIFIED.
            target_soc = v(ch, "targetSoC")
            if target_soc is None:
                target_soc = v(ch, "targetSoc")
            if target_soc is None and mode == "PROFILE":
                target_soc = v(ch, "chargingProfile", "minSoC")
            settings = m.get("CHARGING_SETTINGS", {})
            battery_care = v(settings, "batteryCareMode")
            if isinstance(battery_care, bool):
                d.battery_care = battery_care
            # My Porsche 21.26.46: CHARGING_SETTINGS.acChargingCurrentLimitA,
            # set with CHARGING_SETTINGS_AC_CURRENT_LIMIT_EDIT.
            _ac_limit = v(settings, "acChargingCurrentLimitA")
            if isinstance(_ac_limit, (int, float)) and not isinstance(_ac_limit, bool):
                d.max_charge_current = _ac_limit
            if (
                target_soc is None
                and "DEPARTURES" in m
                and v(settings, "targetSoc") is not None
            ):
                target_soc = v(settings, "targetSoc")
            if (
                target_soc is None
                and "DEPARTURES" not in m
                and mode == "DIRECT"
            ):
                target_soc = 100
            # [Inference] #2865: with LOCK the owner must release the plug
            # manually after charging. Other settings have not been verified.
            if v(settings, "automaticPlugState") == "LOCK":
                d.auto_unlock_when_charged = False
            warning = v(m, "CHARGING_SETTINGS", "warningThreshold")
            # Cayenne Electric owner verified 80 as 80% in My Porsche.
            if type(warning) is int and 0 <= warning <= 100:
                d.charging_warning_threshold = warning
            d.target_soc = target_soc

            # Lock — real capture: LOCK_STATE_VEHICLE={"isLocked": bool}, not a
            # ``lockState`` string. Only assign when the bool is actually
            # present so the entity stays "unknown" rather than "unlocked".
            lock = v(m, "LOCK_STATE_VEHICLE", "isLocked")
            if isinstance(lock, bool):
                d.doors_locked = lock

            # Doors / lids / sunroof — real capture: {"isOpen": bool} (not the
            # ``openState`` string these guessed). Only assign when at least one
            # door publishes its state; PPA can return LOCK_STATE_VEHICLE but
            # skip the per-door blocks for a few minutes after wake (Taycan).
            door_states = [
                v(m, f"OPEN_STATE_DOOR_{pos}", "isOpen")
                for pos in ("FRONT_LEFT", "FRONT_RIGHT", "REAR_LEFT", "REAR_RIGHT")
            ]
            if any(isinstance(s, bool) for s in door_states):
                d.doors_open = any(s is True for s in door_states)
            hood = v(m, "OPEN_STATE_LID_FRONT", "isOpen")
            if isinstance(hood, bool):
                d.hood_open = hood
            trunk = v(m, "OPEN_STATE_LID_REAR", "isOpen")
            if isinstance(trunk, bool):
                d.trunk_open = trunk
            sunroof = v(m, "OPEN_STATE_SUNROOF", "isOpen")
            if isinstance(sunroof, bool):
                d.sunroof_open = sunroof
            rear_open = _mf_is_open(m.get("OPEN_STATE_SUNROOF_REAR"))
            if rear_open is not None:
                d.sunroof_rear_closed = not rear_open

            # Climate — real capture: CLIMATIZER_STATE={"isOn": bool,
            # "targetTemperature": <Kelvin>, "climateZonesEnabled": {...}}, not a
            # ``climatisationState`` string.
            #
            # My Porsche 21.26.46 reads HVAC_SUMMARY ({type, status,
            # targetTemperature (Kelvin), ...}); CLIMATIZER_STATE is not in its
            # measurement enum, though the backend still serves it. HVAC_SUMMARY
            # decides when its status is one of the app's values, otherwise
            # CLIMATIZER_STATE does as before.
            clim = m.get("CLIMATIZER_STATE", {})
            hvac = m.get("HVAC_SUMMARY", {})
            # [Inference] #2865: outdoorTemperature follows the Kelvin scale
            # used by targetTemperature. Reject placeholders and wrong units.
            outdoor_k = _reading(v(hvac, "outdoorTemperature"))
            if outdoor_k is not None and 173.15 <= outdoor_k <= 373.15:
                d.outside_temp = round(outdoor_k - 273.15, 1)
            trigger = v(hvac, "triggerType")
            if isinstance(trigger, str) and trigger.strip():
                d.climatisation_reason = trigger.strip()
            for zone, field in (
                ("frontLeft", "climate_zone_front_left"),
                ("frontRight", "climate_zone_front_right"),
                ("rearLeft", "climate_zone_rear_left"),
                ("rearRight", "climate_zone_rear_right"),
            ):
                enabled = v(hvac, "climateZonesEnabled", zone)
                if isinstance(enabled, bool):
                    setattr(d, field, enabled)
            _hvac_status = v(hvac, "status")
            _hvac_status = _hvac_status.upper() if isinstance(_hvac_status, str) else None
            clim_on = v(clim, "isOn")
            if _hvac_status in _HVAC_RUNNING:
                clim_on = True
            elif _hvac_status in _HVAC_STOPPED:
                clim_on = False
            if isinstance(clim_on, bool):
                d.climatisation_active = clim_on
                d.climatisation_state = "ON" if clim_on else "OFF"
            # v4.7.11 (pyporscheconnectapi PR #98) — targetTemperature is Kelvin
            # (real capture: CLIMATIZER_STATE.targetTemperature=293.15 → 20.0 °C).
            # Was left unparsed before ("available for a future sensor"); wire it
            # to the shared target_temperature field. Guard non-numeric (bool is
            # an int subclass, so exclude it explicitly).
            _target_k = v(hvac, "targetTemperature")
            if not isinstance(_target_k, (int, float)) or isinstance(_target_k, bool):
                _target_k = v(clim, "targetTemperature")
            if isinstance(_target_k, (int, float)) and not isinstance(_target_k, bool):
                d.target_temperature = round(_target_k - 273.15, 1)
            _read_departure_climate(
                d,
                v(ch, "climatization", "targetDateTimeWithOffset"),
                v(hvac, "targetDateTimeWithOffset"),
                v(ch, "climatization", "temperature"),
            )
            _read_cyclic_trip(d, m.get("TRIP_STATISTICS_CYCLIC"))
            # Keep the raw state. Update availability requires a separate enum mapping.
            update = v(m, "OTA_UPDATE_DETAILS", "updateState")
            if isinstance(update, str) and update.strip():
                d.software_update_status = update.strip()

            # Seat heating — NOT wired: no seat-heating levels exist in the real
            # capture. HEATING_STATE comes back {"isEnabled": false, "cause":
            # "NOT_SUPPORTED"} on both captured cars, HVAC_SUMMARY/HVAC_STATE
            # carry no value, and CLIMATIZER_STATE.climateZonesEnabled is a set
            # of climate-zone booleans, not per-seat heat levels:
            #   "climateZonesEnabled": {"frontLeft": true, "frontRight": true,
            #                           "rearLeft": true, "rearRight": true}
            # Mapping those into seat_heating would invent data. Leave None until
            # a capture surfaces real per-seat heating keys.

            # My Porsche 21.26.46: HIBERNATION_MODE={isEnabled}. Read only; the
            # app's start and stop commands are not offered here.
            _hibernation = v(m, "HIBERNATION_MODE", "isEnabled")
            if isinstance(_hibernation, bool):
                d.hibernation_mode = _hibernation

            # GPS — real capture: GPS_LOCATION={"location":"<lat>,<lng>",
            # "direction":int}, one comma-separated string, not separate
            # latitude/longitude members.
            gps = m.get("GPS_LOCATION", {})
            loc = v(gps, "location")
            if isinstance(loc, str) and "," in loc:
                lat_str, _, lng_str = loc.partition(",")
                try:
                    d.latitude = float(lat_str.strip())
                    d.longitude = float(lng_str.strip())
                except ValueError:
                    pass
            direction = v(gps, "direction")
            if isinstance(direction, (int, float)) and not isinstance(direction, bool):
                d.heading = int(direction)

            # Service — real capture: *_SERVICE_RANGE={"kilometers": int}, not
            # ``distance``.
            _read_service_predictions(d, m.get("SERVICE_PREDICTIONS"))

            d.service_km    = v(m, "MAIN_SERVICE_RANGE", "kilometers")
            d.oil_service_km = v(m, "OIL_SERVICE_RANGE", "kilometers")

            # ── TPMS ───────────────────────────────────────────────────────
            # b20 (2026-09-08, androguard enum dump of the real
            # MeasurementType class) — CORRECTED. There is no aggregate
            # ``TIRE_PRESSURE`` key; the real app requests four separate
            # top-level measurement keys, one per corner
            # (``TIRE_PRESSURE_FRONT_LEFT`` etc., each with its own
            # ``TirePressureFrontLeftMeasurement`` model class). The v2.0.0
            # parsing below assumed a single aggregate dict keyed by corner
            # name, which was requesting a measurement key that doesn't
            # exist — very likely why TPMS has been silently empty.
            # Inner shape, as My Porsche 21.26.46 models it
            # (``TirePressureMeasurementValue{lastModified?, differenceBar,
            # actualPressureBar?}``, both in bar). The earlier guess
            # ``currentPressure`` is no member of that model, so the sensors
            # stayed empty; it is kept below only as a fallback read.
            def _corner_bar(key: str) -> float | None:
                raw = v(m, key, "actualPressureBar")
                if raw is None:
                    raw = v(m, key, "currentPressure")
                if raw is None or isinstance(raw, bool):
                    return None
                try:
                    n = float(raw)
                except (TypeError, ValueError):
                    return None
                # kPa heuristic, applied to both members: anything > 10 is
                # kPa. A bar reading never gets that high.
                return round(n / 100.0, 2) if n > 10 else round(n, 2)
            _tyre_keys = (
                "TIRE_PRESSURE_FRONT_LEFT", "TIRE_PRESSURE_FRONT_RIGHT",
                "TIRE_PRESSURE_REAR_LEFT", "TIRE_PRESSURE_REAR_RIGHT",
            )
            d.tire_pressure_front_left_bar  = _corner_bar(_tyre_keys[0])
            d.tire_pressure_front_right_bar = _corner_bar(_tyre_keys[1])
            d.tire_pressure_rear_left_bar   = _corner_bar(_tyre_keys[2])
            d.tire_pressure_rear_right_bar  = _corner_bar(_tyre_keys[3])
            # differenceBar is signed and already in bar, even without an
            # absolute reading. Keep zero and do not infer a warning from it.
            for key, corner in zip(_tyre_keys, ("fl", "fr", "rl", "rr"), strict=True):
                setattr(d, f"tyre_pressure_diff_{corner}", _reading(v(m, key, "differenceBar")))
            # The per-corner value has no warning flag. The car's own tyre
            # warning is an INSTRUMENT_CLUSTER_ALERTS entry: lists ``infos`` /
            # ``warnings`` / ``criticals`` of alert names, among them
            # TIRE_PRESSURE_WARNING and TIRE_PRESSURE_CRITICAL. Without that
            # measurement the warning stays unknown rather than "no warning";
            # a per-corner ``warning`` bool is read only as a fallback.
            _alerts = m.get("INSTRUMENT_CLUSTER_ALERTS")
            _alert_lists = (
                [_alerts.get(k) for k in ("infos", "warnings", "criticals")]
                if isinstance(_alerts, dict) else []
            )
            if any(isinstance(lst, list) for lst in _alert_lists):
                d.tire_pressure_warning = any(
                    name in ("TIRE_PRESSURE_WARNING", "TIRE_PRESSURE_CRITICAL")
                    for lst in _alert_lists[1:] if isinstance(lst, list)
                    for name in lst
                )
            else:
                _legacy = [v(m, key, "warning") for key in _tyre_keys]
                _legacy_flags = [w for w in _legacy if isinstance(w, bool)]
                if _legacy_flags:
                    d.tire_pressure_warning = any(_legacy_flags)

            # ── b23 (competitor-triage ADOPT #1) — already-fetched mf fields ──
            # These keys were requested all along (see ``_MEASUREMENTS``) but
            # the parser mapped none of them. Pure wiring onto VehicleData
            # fields that already drive entities for other brands; no new
            # request/auth. Inner shapes grounded on a real Taycan capture
            # (see the module helpers); OIL_LEVEL stays defensive (unverified).

            # Windows — individual + aggregate. Real shape {"isOpen": bool};
            # stored True == CLOSED (mirrors doors_individual / SEAT-CUPRA
            # windows_individual) so a WINDOW-device_class binary_sensor reads
            # open correctly.
            window_individual: dict[str, bool] = {}
            for key, pos in (
                ("OPEN_STATE_WINDOW_FRONT_LEFT", "frontLeft"),
                ("OPEN_STATE_WINDOW_FRONT_RIGHT", "frontRight"),
                ("OPEN_STATE_WINDOW_REAR_LEFT", "rearLeft"),
                ("OPEN_STATE_WINDOW_REAR_RIGHT", "rearRight"),
            ):
                is_open = _mf_is_open(m.get(key))
                if is_open is not None:
                    window_individual[pos] = not is_open
            if window_individual:
                d.windows_individual = window_individual
                d.windows_open = any(not closed for closed in window_individual.values())

            # Spoiler + service hatch (opening binary_sensors).
            spoiler = _mf_is_open(m.get("OPEN_STATE_SPOILER"))
            if spoiler is not None:
                d.spoiler_open = spoiler
            service_flap = _mf_is_open(m.get("OPEN_STATE_SERVICE_FLAP"))
            if service_flap is not None:
                d.service_hatch_open = service_flap

            # Charge-port flaps → the existing (string) plug-flap state fields.
            # Porsche dual-port cars (Taycan) have a LEFT and a RIGHT flap →
            # map LEFT→plug1, RIGHT→plug2 so both surface; a single-port car
            # leaves plug2 None (never a phantom). The measurement is a bool
            # ({"isOpen": ...}); render it as the "OPEN"/"CLOSED" string the
            # plug-flap sensors expect.
            for flap_key, flap_attr in (
                ("OPEN_STATE_CHARGE_FLAP_LEFT", "charging_plug1_flap_state"),
                ("OPEN_STATE_CHARGE_FLAP_RIGHT", "charging_plug2_flap_state"),
            ):
                flap_open = _mf_is_open(m.get(flap_key))
                if flap_open is not None:
                    setattr(d, flap_attr, "OPEN" if flap_open else "CLOSED")

            # Parking brake + parking light — real shape {"isOn": bool}.
            parking_brake = _mf_is_on(m.get("PARKING_BRAKE"))
            if parking_brake is not None:
                d.parking_brake_engaged = parking_brake
            parking_light = _mf_is_on(m.get("PARKING_LIGHT"))
            if parking_light is not None:
                d.parking_light = parking_light

            # Engine oil level → percent. OIL_LEVEL_CURRENT was DISABLED on the
            # grounding capture, so its inner shape is still unverified — keep a
            # defensive reader. OIL_LEVEL_CURRENT/_MAX/_MIN_WARNING is a triad,
            # so CURRENT may be an absolute value on a 0..MAX scale rather than a
            # bare percent — normalise against MAX when available and it isn't
            # itself a 0..100 percent. Only ever yields 0..100 or None.
            #
            # My Porsche 21.26.46 models OIL_LEVEL_CURRENT as
            # ``{lastModified?, percent}`` (and OIL_LEVEL_MAX as ``{liters}``).
            # A ``percent`` member is taken as it stands; the ratio and
            # 0..max readings below stay only for a value without one, so a
            # real 1 % no longer reads as 100 %.
            _oil_keys = ("percent", "percentage", "currentValue", "value",
                         "level", "current")
            _oil_raw = m.get("OIL_LEVEL_CURRENT")
            oil_percent = (
                _mf_number(_oil_raw, ("percent",)) if isinstance(_oil_raw, dict) else None
            )
            oil_cur = None if oil_percent is not None else _mf_number(_oil_raw, _oil_keys)
            oil_max = _mf_number(m.get("OIL_LEVEL_MAX"), _oil_keys + ("max", "maximum"))
            oil_pct: float | None = oil_percent
            if oil_cur is not None:
                if 0.0 < oil_cur <= 1.0:                       # ratio 0..1
                    oil_pct = oil_cur * 100.0
                elif oil_max is not None and 0 < oil_max != 100 and oil_cur <= oil_max:
                    oil_pct = oil_cur / oil_max * 100.0        # absolute on 0..max
                elif 0.0 <= oil_cur <= 100.0:                  # already a percent
                    oil_pct = oil_cur
            if oil_pct is not None and 0.0 <= oil_pct <= 100.0:
                d.oil_level_pct = int(round(oil_pct))

            # Service-time intervals → days-remaining ints. Mirrors the
            # *_SERVICE_RANGE→*_km mapping above: MAIN→service_due_in_days,
            # OIL→oil_service_due_in_days. Negative = overdue (allowed);
            # implausible magnitudes (a timestamp slipping into a day field)
            # are rejected rather than shipped as a nonsense sensor.
            for key, attr in (
                ("MAIN_SERVICE_TIME", "service_due_in_days"),
                ("OIL_SERVICE_TIME", "oil_service_due_in_days"),
            ):
                days = _mf_number(
                    m.get(key),
                    ("days", "remainingDays", "daysRemaining", "value", "time"),
                )
                if days is not None and -3650 <= days <= 3650:
                    setattr(d, attr, int(round(days)))

            _read_histories(d, m)

            # ── Charging-session history (v4.7.12) ────────────────────────
            # Requested since b20 but raw-capture only until now. The
            # measurement's 28-day window feeds the last-session sensors that
            # Skoda/SEAT/CUPRA already drive, plus the recent-sessions
            # attribute list. See ``_parse_charging_session_history`` for the
            # DTO grounding and for why no cumulative kWh total is derived.
            sessions, session_type = _parse_charging_session_history(
                m.get("CHARGING_SESSION_HISTORY"),
            )
            if sessions:
                d.recent_charging_sessions = sessions
                newest = sessions[0]
                d.last_charging_session_avg_kw = newest.get("average_kw")
                if newest["kwh"] is not None:
                    d.last_charging_session_kwh = newest["kwh"]
                if newest["duration_min"] is not None:
                    d.last_charging_session_duration_min = newest["duration_min"]
                if newest["started_at"] is not None:
                    d.last_charging_session_start = newest["started_at"]
                if session_type is not None:
                    d.last_charging_session_current_type = session_type

        # v2.2.1 Phase 8 PR #5 — cross-brand car_type derivation.
        # Porsche PPA doesn't ship a direct `carType` enum — derive
        # from has_battery + has_combustion (already set above from
        # `VEHICLE.engine` BEV/PHEV/COMBUSTION). Never overwrites.
        from .._util import derive_car_type_if_missing  # noqa: PLC0415

        derive_car_type_if_missing(d)

        return d

    async def get_capabilities(self, vin: str) -> dict[str, Any]:  # noqa: ARG002
        """Still returns ``{}`` — but NOT because no endpoint exists.

        CORRECTION (b20, 2026-09-08, androguard disassembly of the real
        vehicle-connect service class,
        ``vag-connect-porsche-full-endpoint-inventory-2026-09-08.md`` §3.1/
        §3.2): this docstring used to claim "Porsche PPA does not expose a
        discrete capabilities endpoint" — that is WRONG. Two real
        capability-related surfaces exist: (1) the same
        ``GET /vehicles/{vin}`` overview call ``get_status`` already makes
        can also carry a ``cf=`` (command-flags) query param alongside
        ``mf=``/``wakeUpJob`` — the real app sends all three in one request;
        this project sends ``mf=``, and ``wakeUpJob`` only from
        ``command_wake``. (2) A separate
        ``GET /v1/config/capabilities/defaults`` +
        ``/v1/config/capabilities/suggestions`` cluster exists too.

        Neither is wired up here yet: the response envelope for ``cf=``
        results and the exact shape of the capabilities-defaults/suggestions
        response were NOT captured in that pass (only that the endpoints
        exist) — implementing against a guessed response shape risks
        silently-wrong parsing, which is worse than the honest ``{}`` this
        already returns. Wiring either one up needs a live capture from a
        real account first. Buttons stay capability-ungated for Porsche
        until then.
        """
        return {}

    async def command_lock(self, vin: str) -> None:
        # b19 (CJNE-comparison): CJNE's LOCK payload always carries a
        # (null) "spin" field — no real PIN needed, but the key is present.
        await self._command(vin, "LOCK", {"spin": None})

    async def command_unlock(self, vin: str, spin: str = "") -> None:
        """Unlock — requires the SPIN-challenge/response protocol.

        b19 (#1337, CJNE-comparison #1 — the highest-priority finding of that
        pass): the ``spin`` parameter existed in this signature but was never
        read or forwarded anywhere; no challenge was ever requested and no
        ``payload.spin`` object was ever attached to the UNLOCK command. This
        very likely made every unlock attempt silently fail or be rejected,
        independent of the login-layer issues tracked under #1337/#13.
        Protocol ported from CJNE's ``unlock_vehicle``/``_get_challenge``
        (Apache-2.0): request a ``SPIN_CHALLENGE``, then
        ``sha512(pin + challenge).hexdigest().upper()`` as the response hash.
        NOT LIVE-VERIFIED — needs a real account with a car and an S-PIN set.
        """
        await self._spin_command(vin, "UNLOCK", spin)

    async def command_unlock_trunk(self, vin: str, spin: str = "") -> None:
        """Unlock the trunk/frunk only — separate from the full-vehicle
        ``UNLOCK``.

        b20 (2026-09-08, androguard enum dump) — ``TRUNK_UNLOCK`` is a real
        command in the app (dedicated ``TrunkUnlock``/``$$serializer`` model
        class), not requested by CJNE or previously implemented here.
        Assumed to need the same SPIN-challenge/response protocol as
        ``UNLOCK`` since it's also an unlock-class action under Porsche's
        security model — that assumption is NOT confirmed (the payload
        class's exact fields weren't captured, only that it exists).
        NOT LIVE-VERIFIED at all.
        """
        await self._spin_command(vin, "TRUNK_UNLOCK", spin)

    async def _spin_command(self, vin: str, key: str, spin: str) -> None:
        """Shared SPIN-challenge/response protocol for unlock-class commands."""
        if not spin:
            raise SpinError(f"Porsche {key} requires an S-PIN")
        challenge, user_challenge = await self._spin_challenge(vin)
        if not challenge:
            raise VehicleCommandError(key, "no SPIN challenge returned")
        if user_challenge:
            # 100 000 PBKDF2 rounds take tens of milliseconds; keep them off
            # the event loop.
            pinhash = await asyncio.to_thread(
                _spin_hash, spin, challenge, user_challenge,
            )
        else:
            pinhash = _spin_hash(spin, challenge, None)
        await self._command(
            vin, key, {"spin": {"challenge": challenge, "hash": pinhash}},
        )

    async def _spin_challenge(self, vin: str) -> tuple[str | None, str | None]:
        """Request a SPIN_CHALLENGE; return ``(challenge, user_challenge)``.

        ``user_challenge`` is the optional second value of the answer
        (``SpinCommandResultDataDto{challenge, userChallenge?}`` in My Porsche
        21.26.46). Either is ``None`` when the response does not carry it.
        """
        response = await self._post(
            f"{_API_BASE}/app/connect/v1/vehicles/{vin}/commands",
            json={"key": "SPIN_CHALLENGE", "payload": {"spin": None}},
        )
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            return None, None
        challenge = data.get("challenge")
        user_challenge = data.get("userChallenge")
        return (
            challenge if isinstance(challenge, str) and challenge else None,
            user_challenge if isinstance(user_challenge, str) and user_challenge else None,
        )

    async def command_open_windows(self, vin: str) -> None:
        """b20 (2026-09-08, androguard enum dump) — WINDOWS_SUNROOF_OPEN is a
        real command (dedicated ``WindowsSunroofOpen`` model class), not
        requested by CJNE or previously implemented here. This project
        already tracks window/sunroof OPEN-state measurements but had no
        command to actually move them — this closes that gap. NOT
        LIVE-VERIFIED — the payload shape (e.g. whether it takes a
        which-window selector) wasn't captured, so this sends no extra
        payload fields, matching the "no per-command payload beyond the
        common spin field" pattern most other simple commands use."""
        await self._command(vin, "WINDOWS_SUNROOF_OPEN")

    async def command_close_windows(self, vin: str) -> None:
        """See ``command_open_windows``. NOT LIVE-VERIFIED."""
        await self._command(vin, "WINDOWS_SUNROOF_CLOSE")

    async def command_vent_windows(self, vin: str) -> None:
        """See ``command_open_windows``. NOT LIVE-VERIFIED."""
        await self._command(vin, "WINDOWS_SUNROOF_VENT")

    async def command_charging_start(self, vin: str) -> None:
        """b20 (2026-09-08, androguard enum dump) — a SEPARATE, plain
        ``CHARGING_START`` command exists alongside the already-implemented
        ``DIRECT_CHARGING_START``/``DIRECT_CHARGING_STOP`` pair (deliberately
        NOT named ``command_start_charging`` — that name is already taken by
        the existing ``DIRECT_CHARGING_START`` method below). How the two
        differ (scheduled vs. immediate charging, maybe) is not confirmed.
        Payload assumed to match its charging-family siblings
        (``{"spin": None}``) since nothing else is evidenced. NOT
        LIVE-VERIFIED, and the semantic difference from DIRECT_CHARGING_*
        is genuinely unknown, not just untested."""
        await self._command(vin, "CHARGING_START", {"spin": None})

    async def _read_measurement_value(self, vin: str, key: str) -> dict | None:
        """Plain read of one measurement; its ``value`` when enabled, else None."""
        overview = await self._get(
            f"{_API_BASE}/app/connect/v1/vehicles/{vin}", params=[("mf", key)],
        )
        items = overview.get("measurements") if isinstance(overview, dict) else None
        for item in items if isinstance(items, list) else []:
            if (
                isinstance(item, dict)
                and item.get("key") == key
                and self._val(item, "status", "isEnabled", default=True)
            ):
                value = item.get("value")
                return value if isinstance(value, dict) else None
        return None

    async def command_start_ota_update(self, vin: str, update_id: str | None = None) -> None:
        """Start a pending software update (``OTA_UPDATE_REMOTE_START``).

        My Porsche 21.26.46 models the payload as ``{spin?, updateId,
        campaignCode?}``; ``updateId`` is required, so the earlier empty
        payload could not be accepted. Without an explicit ``update_id`` the
        id is taken from ``OTA_UPDATE_DETAILS.updateId``. That source is an
        inference: the app's own call site was not found, only the payload
        model and the update-details model carrying an ``updateId``. Not
        wired to an entity. NOT LIVE-VERIFIED.
        """
        if not update_id:
            details = await self._read_measurement_value(vin, "OTA_UPDATE_DETAILS")
            found = details.get("updateId") if details else None
            update_id = found if isinstance(found, str) else None
        if not update_id:
            raise VehicleCommandError(
                "OTA_UPDATE_REMOTE_START", "no pending software update reported",
            )
        await self._command(
            vin, "OTA_UPDATE_REMOTE_START", {"spin": None, "updateId": update_id},
        )

    async def command_give_ota_consent(self, vin: str) -> None:
        """b20 (2026-09-08) — ``OTA_CONSENT_GIVE``. NOT LIVE-VERIFIED."""
        await self._command(vin, "OTA_CONSENT_GIVE")

    async def command_revoke_ota_consent(self, vin: str) -> None:
        """b20 (2026-09-08) — ``OTA_CONSENT_REVOKE``. NOT LIVE-VERIFIED."""
        await self._command(vin, "OTA_CONSENT_REVOKE")

    async def command_reset_service_predictions(
        self, vin: str, component_id: str, expiration_date: date | None = None,
    ) -> None:
        """Reset one service-prediction component (``SERVICE_PREDICTIONS_RESET``).

        My Porsche 21.26.46 sends ``{spin?, id, expirationDate,
        odometerLastReset}`` per component
        (``de.porsche.mobile.paf.service.vehicle.core.servicepredictions``):
        ``id`` is the component, ``expirationDate`` the start of an optional
        date as an instant, or the text "null" when no date is given (Kotlin
        ``toString()`` on a null), and ``odometerLastReset`` the current
        mileage. The app takes the start of day in the phone's time zone;
        this takes it in UTC. Not wired to an entity. NOT LIVE-VERIFIED.
        """
        mileage = await self._read_measurement_value(vin, "MILEAGE")
        km = _mf_number(mileage, ("kilometers",)) if mileage else None
        await self._command(vin, "SERVICE_PREDICTIONS_RESET", {
            "spin": None,
            "id": component_id,
            "expirationDate": (
                f"{expiration_date.isoformat()}T00:00:00Z" if expiration_date else "null"
            ),
            "odometerLastReset": int(km) if km is not None else None,
        })

    async def command_disable_valet_alarm(self, vin: str) -> None:
        """b21 (2026-09-08) — ``VALET_ALARM_DISABLE``. NOT LIVE-VERIFIED."""
        await self._command(vin, "VALET_ALARM_DISABLE")

    async def command_edit_valet_alarm(
        self, vin: str, speed_limit: int, latitude: float, longitude: float, radius: int,
    ) -> None:
        """Configure/enable valet mode: a geofence + speed limit.

        b21 (2026-09-08, disassembly of ``EditValetAlarmCommandPayload``'s
        ``$$serializer`` — vag-connect-porsche-edit-commands-payload-
        2026-09-08.md §3) — GROUNDED field names and structure:
        ``{spin, speedLimit: Int, area: {circle: {location: Location, radius: Int}}}``.
        The nested ``Location`` class's own fields were not independently
        disassembled this pass; ``{"latitude": ..., "longitude": ...}`` is
        inferred by analogy to the sibling ``Point`` class in the same app
        (confirmed ``{latitude: Double, longitude: Double}``), NOT
        independently confirmed for ``Location`` specifically — flagged so
        a live test knows exactly what to check if this fails.
        ``speedLimit`` living on this payload (not just a geofence) is
        real and confirmed, not a guess — valet mode apparently combines
        both. NOT LIVE-VERIFIED overall.
        """
        await self._command(vin, "VALET_ALARM_EDIT", {
            "spin": None,
            "speedLimit": speed_limit,
            "area": {"circle": {
                "location": {"latitude": latitude, "longitude": longitude},
                "radius": radius,
            }},
        })

    async def command_edit_speed_alarms(
        self, vin: str, alarms: list[dict[str, Any]],
    ) -> None:
        """Replace the vehicle's speed-alarm list.

        b21 (2026-09-08, disassembly of ``EditSpeedAlarmsCommandPayload``'s
        ``$$serializer``) — GROUNDED, flat, no polymorphism:
        ``{spin, list: [{id: String, isEnabled: Boolean, speedLimit: Int}]}``.
        The cleanest of the new edit commands — every field independently
        confirmed on both the write side and the matching read-side
        ``SpeedAlarmsMeasurementValue``. ``alarms`` takes the list of
        ``{"id": ..., "isEnabled": ..., "speedLimit": ...}`` dicts verbatim.
        NOT LIVE-VERIFIED (the shape is grounded; sending it to a real
        vehicle has not been).
        """
        await self._command(
            vin, "SPEED_ALARMS_EDIT", {"spin": None, "list": alarms},
        )

    async def command_edit_location_alarms(
        self, vin: str, alarms: list[dict[str, Any]],
    ) -> None:
        """Replace the vehicle's location-alarm (geofence) list.

        b21 (2026-09-08, disassembly of ``EditLocationAlarmsCommandPayload``'s
        ``$$serializer`` and its ``Circle``/``Rectangle`` variant classes) —
        GROUNDED field names, with two specific unconfirmed details flagged
        below. Each entry in ``alarms`` must be a dict shaped as either::

            {"id": ..., "isEnabled": ..., "name": ...,
             "circle": {"location": "<lat>,<lng>", "radius": <int>}}
            {"id": ..., "isEnabled": ..., "name": ...,
             "rectangle": {"topLeft": "<lat>,<lng>", "bottomRight": "<lat>,<lng>"}}

        Confirmed: ``id``/``isEnabled``/``name`` on every entry;
        ``circle.radius`` is Int; ``circle.location``/``rectangle.topLeft``/
        ``rectangle.bottomRight`` are confirmed String fields (not nested
        objects) on both the write side and the matching read-side
        ``LocationAlarmsMeasurementValue``. The ``"<lat>,<lng>"`` STRING
        FORMAT itself is inferred by analogy to this same API's
        ``GPS_LOCATION.location`` field (a confirmed comma-separated
        "lat,lng" string, per this project's own ``get_status`` parsing and
        CJNE's ``vehicle.py::location``), not independently disassembled for
        this field. Also unconfirmed: whether the wire format needs a
        polymorphic class-discriminator key (conventionally ``"type"``) to
        distinguish circle vs. rectangle entries, since kotlinx.serialization
        sealed classes normally add one at the outer level rather than in
        either variant's own ``addElement`` calls — this payload is sent
        WITHOUT one (the presence of ``circle`` vs. ``rectangle`` may be
        sufficient on its own); if the real backend rejects it, adding a
        discriminator is the first thing to try. NOT LIVE-VERIFIED.
        """
        await self._command(
            vin, "LOCATION_ALARMS_EDIT", {"spin": None, "list": alarms},
        )

    async def command_delete_destination(self, vin: str, uuid: str, snapshot_id: str) -> None:
        """Delete a saved destination.

        b21 (2026-09-08, disassembly of ``DestinationDeleteCommandPayload``'s
        ``$$serializer``) — GROUNDED, flat, no gaps:
        ``{spin, uuid: String, snapshotId: String}``. ``uuid`` is the
        destination entry's own id (not the vehicle's VIN); ``snapshotId``
        is a sync/concurrency token for the destinations list — the
        existing (already-requested, unparsed) ``DESTINATIONS`` measurement
        is where a caller would read the current ``snapshotId`` from once
        this project parses that field (not done yet). NOT LIVE-VERIFIED.

        See ``command_edit_destination`` for the sibling add/update command
        (was a gap here, now grounded and implemented).
        """
        await self._command(
            vin, "DESTINATIONS_DELETE",
            {"spin": None, "uuid": uuid, "snapshotId": snapshot_id},
        )

    async def command_edit_destination(
        self, vin: str, destination_entry: dict[str, Any], snapshot_id: str,
    ) -> None:
        """Add or update a saved destination.

        b22 (2026-09-08, disassembly of ``DestinationEntry``'s
        ``$$serializer`` and its 4 direct nested classes — the one gap left
        open in b21 above) — GROUNDED:
        ``{spin, destinationEntry: DestinationEntry, snapshotId: String}``.

        ``DestinationEntry`` itself is fully field-named:
        ``{uuid?, destination: Destination?, attributes: Attributes,
        createTime, lastModifiedTime, lastUsedTime, googleReference?,
        vwPoiReference?}`` (the three timestamp fields are REQUIRED, not
        optional — an edit send must include all three). 3 of its 4 nested
        object types are also fully grounded (``Attributes``:
        ``{attributes, phoneNumbers, aliases}``; ``GoogleReference``:
        ``{placeId, language, expirationTime?}``; ``VwPoiReference``:
        ``{vwGroupId}``). The 4th, ``Destination`` itself, is grounded at
        its own top level (7 named fields: ``entryType``, ``tokens``,
        ``metaTokens``, ``locationTokens``, ``entryFlags``,
        ``isFromOnlineSearch: Boolean``, ``chargingStationInformation``) but
        its own sub-objects were not expanded — genuinely richer than the
        ``Waypoint``/``Point`` shape once guessed by analogy for this, which
        turned out to be wrong; do not reconstruct ``Destination`` from
        those.

        Given that remaining depth, ``destination_entry`` is deliberately
        NOT modelled as separate keyword arguments here — the realistic and
        only safe use of this command is reading an existing entry from the
        (already-requested, unparsed) ``DESTINATIONS`` measurement, mutating
        only the field(s) actually being changed, and sending the whole
        object back verbatim with a fresh ``snapshot_id``. Hand-constructing
        a ``destination_entry`` from scratch is NOT recommended until a live
        ``DESTINATIONS`` capture shows a real example. NOT LIVE-VERIFIED.
        """
        await self._command(vin, "DESTINATIONS_EDIT", {
            "spin": None,
            "destinationEntry": destination_entry,
            "snapshotId": snapshot_id,
        })

    async def command_start_climate(self, vin: str) -> None:
        await self._command(vin, "REMOTE_CLIMATIZER_START")

    async def command_stop_climate(self, vin: str) -> None:
        await self._command(vin, "REMOTE_CLIMATIZER_STOP")

    async def command_start_charging(self, vin: str) -> None:
        await self._command(vin, "DIRECT_CHARGING_START", {"spin": None})

    async def command_stop_charging(self, vin: str) -> None:
        await self._command(vin, "DIRECT_CHARGING_STOP", {"spin": None})

    async def command_flash(
        self,
        vin: str,
        latitude: float | None = None,  # noqa: ARG002
        longitude: float | None = None,  # noqa: ARG002
        duration_s: int = 10,  # noqa: ARG002 - value not grounded for this brand
        honk: bool = False,
    ) -> None:
        # b19 (CJNE-comparison): CJNE's flash_indicators/honk_and_flash_indicators
        # are the SAME "HONK_FLASH" key, distinguished only by payload.mode —
        # "FLASH" vs "HONK_AND_FLASH". ``honk`` already existed on this
        # signature but was previously dropped on the floor.
        mode = "HONK_AND_FLASH" if honk else "FLASH"
        await self._command(vin, "HONK_FLASH", {"mode": mode, "spin": None})

    async def command_wake(self, vin: str) -> None:
        """Ask the car for a fresh status, the way My Porsche does it.

        The app has no wake command. Its refresh service reads
        ``GET /v1/vehicles/{vin}`` with a fresh ``wakeUpJob`` UUID (21.26.46,
        ``de.porsche.app.domain.connect.vehicledata.refresh``), while its plain
        reads leave ``wakeUpJob`` out. This used to send ``HONK_FLASH`` without
        the ``mode`` the payload requires, which the backend cannot accept and
        which would flash the lights if it did.

        The refresh service sends the ``wakeUpJob`` together with its full set
        of measurements (``refresh/e.java``), not with a single one, so this
        read asks for the same measurements a poll asks for. Whether the
        backend then wakes the car is not tried on a car.
        """
        params = [("mf", key) for key in _MEASUREMENTS]
        params.append(("wakeUpJob", str(uuid.uuid4())))
        await self._get(
            f"{_API_BASE}/app/connect/v1/vehicles/{vin}", params=params,
        )

    async def command_set_target_soc(self, vin: str, target: int) -> None:
        """Set the charging target SoC.

        b19 (CJNE-comparison #14): clamp to Porsche's accepted 25-100 range
        (CJNE's ``update_charging_setting``/``update_charging_profile``), and
        branch on which model the vehicle actually uses — some vehicles
        expose the target via ``CHARGING_PROFILES`` (edit the whole list,
        keyed on the active/isEnabled profile) rather than
        ``CHARGING_SETTINGS``/``DEPARTURES``. Needs one extra read to know
        which applies; that's cheap next to getting silently ignored on the
        wrong model. NOT LIVE-VERIFIED on either branch.
        """
        target = min(max(int(target), 25), 100)
        probe = await self._get(
            f"{_API_BASE}/app/connect/v1/vehicles/{vin}",
            params=[("mf", "DEPARTURES"), ("mf", "CHARGING_PROFILES")],
        )
        measurements = probe.get("measurements") if isinstance(probe, dict) else None
        m = {
            item["key"]: item.get("value", {})
            for item in (measurements or [])
            if isinstance(item, dict) and item.get("key")
        }
        if "CHARGING_PROFILES" in m and "DEPARTURES" not in m:
            profiles = m["CHARGING_PROFILES"].get("list", [])
            active = next((p for p in profiles if p.get("isEnabled")), None)
            if active is None:
                raise VehicleCommandError(
                    "CHARGING_PROFILES_EDIT", "no active charging profile found"
                )
            active["minSoc"] = target
            await self._command(vin, "CHARGING_PROFILES_EDIT", {"list": profiles})
            return
        await self._command(
            vin, "CHARGING_SETTINGS_EDIT", {"targetSoc": target, "spin": None},
        )

    async def command_set_max_charge_current(self, vin: str, ampere: int) -> None:
        """Set the AC charging current limit.

        My Porsche 21.26.46: ``CHARGING_SETTINGS_AC_CURRENT_LIMIT_EDIT`` with
        ``{spin?, acChargingCurrentLimitA}``. The values a car accepts come
        with the command's capability metadata, which this client does not
        request; a value the car does not accept is refused by the backend.
        """
        await self._command(
            vin, "CHARGING_SETTINGS_AC_CURRENT_LIMIT_EDIT",
            {"spin": None, "acChargingCurrentLimitA": int(ampere)},
        )

    async def command_set_climate_temperature(self, vin: str, temp_c: float) -> None:
        """Start climatisation at a target temperature.

        ``REMOTE_CLIMATIZER_START`` takes ``targetTemperature`` in Kelvin
        (My Porsche 21.26.46: ``StartClimatizerCommandPayload{spin?,
        targetTemperature: Kelvin, climateZonesEnabled?}``; the app converts
        with +273.15). The read side, ``CLIMATIZER_STATE.targetTemperature``,
        is already parsed as Kelvin in ``get_status``. The earlier
        ``{"temperature": <°C>}`` named a field the payload does not have.
        The value is rounded to two decimals.
        """
        await self._command(
            vin, "REMOTE_CLIMATIZER_START",
            {"spin": None, "targetTemperature": round(float(temp_c) + 273.15, 2)},
        )

    async def command_start_window_heating(self, vin: str) -> None:
        await self._command(vin, "REMOTE_HEATING_START")

    async def command_stop_window_heating(self, vin: str) -> None:
        await self._command(vin, "REMOTE_HEATING_STOP")

    async def command_set_departure_timer(
        self,
        vin: str,
        timer_id: int,
        enabled: bool,
        departure_time: str | None,
        recurring_on: list[str] | None = None,  # noqa: ARG002
        charging: bool | None = None,  # noqa: ARG002
        climatisation: bool | None = None,  # noqa: ARG002
        target_soc_pct: int | None = None,  # noqa: ARG002
        one_off_day: str | None = None,  # noqa: ARG002
    ) -> None:
        """Switch or move one departure the way My Porsche edits them.

        My Porsche 21.26.46: ``DEPARTURES_EDIT`` takes ``{spin?, list}`` with
        entries ``{id, isEnabled, triggerDateTimeWithOffset, repeatOn?,
        chargingOption, preferredChargingTimes?, circle?,
        isClimatizationEnabled}``, the same model ``DEPARTURES`` reports.
        This reads the list, changes the entry whose ``id`` is ``timer_id``
        and sends the whole list back. The earlier flat
        ``{timerId, enabled, departureTime}`` matched no payload, and
        ``TIMERS_DISABLE`` carries the ``TIMERS`` list, not departures.
        ``recurring_on``, ``charging``, ``climatisation``, ``target_soc_pct``
        and ``one_off_day`` are accepted for the shared interface and not
        mapped; the entry keeps what the car reported for them.
        """
        probe = await self._get(
            f"{_API_BASE}/app/connect/v1/vehicles/{vin}",
            params=[("mf", "DEPARTURES")],
        )
        entries: list[dict] = []
        for item in (probe.get("measurements") or []) if isinstance(probe, dict) else []:
            if not isinstance(item, dict) or item.get("key") != "DEPARTURES":
                continue
            status = item.get("status")
            if isinstance(status, dict) and status.get("isEnabled") is False:
                continue
            value = item.get("value")
            listed = value.get("list") if isinstance(value, dict) else None
            if isinstance(listed, list):
                entries = [e for e in listed if isinstance(e, dict)]
        if not entries:
            raise VehicleCommandError(
                "DEPARTURES_EDIT", "the car reported no departure timers",
            )
        target = next(
            (e for e in entries if str(e.get("id")) == str(timer_id)), None,
        )
        if target is None:
            ids = ", ".join(str(e.get("id")) for e in entries)
            raise VehicleCommandError(
                "DEPARTURES_EDIT",
                f"no departure timer with id {timer_id}; the car reports ids {ids}",
            )
        if departure_time:
            target["triggerDateTimeWithOffset"] = _departure_trigger(
                target.get("triggerDateTimeWithOffset"), departure_time,
            )
        if enabled is not None:
            target["isEnabled"] = bool(enabled)
        await self._command(vin, "DEPARTURES_EDIT", {"spin": None, "list": entries})

    # ── HTTP helpers ─────────────────────────────────────────────────────────

    async def _command(self, vin: str, key: str, payload: dict | None = None) -> None:
        """POST a remote-service command and best-effort verify it wasn't
        rejected outright or by a terminal error within a bounded poll.

        b19 (found while porting SPIN support, #1337) — TWO bugs fixed here:
        1. The wire field is ``key``, confirmed against CJNE's
           ``remote_services.py`` (every payload there uses it) — this
           method previously sent ``commandName`` instead. Since Porsche's
           login was blocked until #1337's fix today, no command had ever
           been live-tested, so this was never caught: it likely made every
           single Porsche command (lock, unlock, climate, charging, honk,
           timers) silently fail or get ignored, not just the missing-SPIN
           unlock case this was originally found while fixing.
        2. If the response carries a ``status.id`` with ``status.result ==
           "ACCEPTED"``, poll ``/commands/{id}`` for a terminal state (see
           ``_poll_command``) so a rejected command is no longer silently
           indistinguishable from a successful one (CJNE-comparison #3).
        """
        response = await self._post(
            f"{_API_BASE}/app/connect/v1/vehicles/{vin}/commands",
            json={"key": key, "payload": payload or {}},
        )
        status = response.get("status", {}) if isinstance(response, dict) else {}
        status_id = status.get("id")
        result = status.get("result")
        if status_id and result == "ACCEPTED":
            await self._poll_command(vin, key, status_id)
        elif result == "ERROR":
            raise VehicleCommandError(key, "rejected immediately by Porsche")

    async def _poll_command(self, vin: str, key: str, status_id: str) -> None:
        """Poll a command's status until PERFORMED/ERROR or the (short,
        deliberately bounded) timeout — see ``_COMMAND_POLL_TIMEOUT_S``."""
        deadline = time.monotonic() + _COMMAND_POLL_TIMEOUT_S
        while time.monotonic() < deadline:
            await asyncio.sleep(_COMMAND_POLL_INTERVAL_S)
            try:
                msg = await self._get(
                    f"{_API_BASE}/app/connect/v1/vehicles/{vin}/commands/{status_id}",
                )
            except APIError:
                # A status-poll hiccup shouldn't fail a command that was
                # already accepted — best-effort verification only.
                return
            result = (
                msg.get("status", {}).get("result") if isinstance(msg, dict) else None
            )
            if result == "ERROR":
                raise VehicleCommandError(key, "rejected by Porsche")
            if result == "PERFORMED":
                return
        _LOGGER.debug(
            "Porsche command %s (%s) still pending after %ds — leaving it "
            "to the next coordinator poll instead of blocking further",
            key, status_id, _COMMAND_POLL_TIMEOUT_S,
        )

    # v1.25.0 PR-B: HTTP machinery hardening — port retry / storm-protection
    # / quota-tracking patterns from CariadBaseClient.
    #
    # Pre-v1.25.0 PorscheClient duplicated a much simpler `_request` (no
    # 5xx retry, no 429 backoff, no quota header capture, no refresh-storm
    # protection). Audit Agent A flagged this as the highest-impact gap
    # for PorscheClient. Big-bang abstract-class extract was deemed too
    # risky for v1.25.0; this PR applies the same battle-tested patterns
    # in-line so Porsche users get parity.

    async def _get(self, url: str, **kwargs: Any) -> Any:
        return await self._request("GET", url, **kwargs)

    async def _post(self, url: str, **kwargs: Any) -> Any:
        return await self._request("POST", url, **kwargs)

    async def _request(
        self, method: str, url: str,
        retry: bool = True, _attempt: int = 0, **kwargs: Any,
    ) -> Any:
        """Execute authenticated request with retry for transient errors.

        v1.25.0 PR-B parity with CariadBaseClient._request:

        - HTTP 401 → token refresh + 1 retry. Refresh itself throttled to
          ``_REFRESH_MAX_PER_HOUR`` per rolling hour (storm protection).
        - HTTP 429 → exponential backoff up to 3 attempts (5s/10s/20s).
        - HTTP 500/502/503/504 → exponential backoff up to 3 attempts
          (3s/6s/12s).
        - Transient network errors (DNS / connection refused / mid-stream
          disconnects / asyncio timeouts) → same backoff as server errors.
        - X-RateLimit-Remaining / Limit / Reset headers captured on 2xx
          responses → exposed via ``last_rate_limit_*`` properties for
          the coordinator's quota sensor.
        """
        from aiohttp import (  # noqa: PLC0415
            ClientConnectorError, ClientPayloadError, ServerDisconnectedError,
        )
        _TRANSIENT = (
            ClientConnectorError, ServerDisconnectedError,
            ClientPayloadError, asyncio.TimeoutError,
        )
        if not self._tokens:
            raise AuthenticationError("Not authenticated")
        # b19 (CJNE-comparison #11) — proactive refresh: TokenSet.needs_refresh()
        # was already available (used by other brands) but never called here,
        # so Porsche only ever refreshed reactively off an observed 401,
        # eating one wasted round trip every natural expiry cycle. Only on
        # the first attempt, so a mid-retry-chain call doesn't re-trigger it.
        if _attempt == 0 and retry and self._tokens.needs_refresh():
            await self._refresh(stale_access_token=self._tokens.access_token)
        _used_token = self._tokens.access_token
        headers = kwargs.pop("headers", {})
        headers.update({
            "Authorization": f"Bearer {_used_token}",
            "X-Client-ID":   _X_CLIENT,
            "User-Agent":    _USER_AGENT,
            "Accept":        "application/json",
            # #2097 — set last and unconditionally: aiohttp's
            # interpreter-dependent default never applies, and a caller's
            # ``Accept-Encoding`` is overwritten. (Exact key only — this is a
            # plain dict. No caller passes headers today.)
            "Accept-Encoding": _ACCEPT_ENCODING,
        })
        try:
            async with self._session.request(
                method, url, headers=headers,
                timeout=ClientTimeout(total=30), **kwargs,
            ) as resp:
                if resp.status == 401 and retry:
                    await self._refresh(stale_access_token=_used_token)
                    return await self._request(method, url, retry=False, **kwargs)
                if resp.status == 429 and _attempt < 3:
                    # b19 (CJNE-comparison #5) — honor a server-sent
                    # Retry-After if present; a CJNE maintainer's commit
                    # message states Porsche's backend does send one in
                    # practice. Falls back to the existing fixed schedule.
                    retry_after = resp.headers.get("Retry-After", "")
                    wait = (
                        int(retry_after) if retry_after.isdigit()
                        else (2 ** _attempt) * 5
                    )
                    _LOGGER.debug("Porsche 429 — retrying in %ds", wait)
                    await asyncio.sleep(wait)
                    return await self._request(
                        method, url, retry=retry, _attempt=_attempt + 1, **kwargs,
                    )
                if resp.status in (500, 502, 503, 504) and _attempt < 3:
                    wait = (2 ** _attempt) * 3
                    _LOGGER.debug("Porsche %d — retrying in %ds", resp.status, wait)
                    await asyncio.sleep(wait)
                    return await self._request(
                        method, url, retry=retry, _attempt=_attempt + 1, **kwargs,
                    )
                if resp.status == 204:
                    self._capture_rate_limit_headers(resp.headers)
                    return {}
                # 201 belongs here: POST /vehicles/{vin}/commands answers
                # "201 Created" for an accepted command, and this client was
                # the only one in the package that did not accept it — base.py
                # takes (200, 201, 207) and (200, 201, 202, 207), and
                # skoda_official takes (200, 201, 202, 204). Leaving it out
                # cost more than an error message: raising here returns before
                # resp.json(), so the body carrying `status.id` and "ACCEPTED"
                # was never parsed, and _command() could not reach
                # _poll_command() to find out whether the car had actually
                # taken the command. Every remote command therefore reported
                # "API error 201" while working (#1853).
                if resp.status not in (200, 201, 202):
                    body = await resp.text()
                    raise APIError(resp.status, url, body)
                self._capture_rate_limit_headers(resp.headers)
                return await resp.json()
        except _TRANSIENT as err:
            if _attempt < 3:
                wait = (2 ** _attempt) * 3
                _LOGGER.debug(
                    "Porsche transient (%s) — retrying in %ds",
                    type(err).__name__, wait,
                )
                await asyncio.sleep(wait)
                return await self._request(
                    method, url, retry=retry, _attempt=_attempt + 1, **kwargs,
                )
            # drop the raw {err} — it would sit in self.body; class name suffices.
            raise APIError(0, url, f"{_TRANSIENT_PREFIX}{type(err).__name__}") from err

    # v1.25.0 PR-B: rate-limit header capture (mirror of base.py:_capture_rate_limit_headers)
    def _capture_rate_limit_headers(self, headers: Any) -> None:
        """Store latest X-RateLimit-* headers if present.

        Porsche PPA backend may or may not send these — defensive parsing
        accepts ints, floats-as-strings ("1499.5"), garbage ("unlimited")
        without raising. Coordinator reads ``last_rate_limit_remaining``
        as the ``requests_remaining_today`` sensor source.
        """
        for header_name, attr in (
            ("X-RateLimit-Remaining", "last_rate_limit_remaining"),
            ("X-RateLimit-Limit",     "last_rate_limit_limit"),
            ("X-RateLimit-Reset",     "last_rate_limit_reset_at"),
        ):
            raw = headers.get(header_name) if hasattr(headers, "get") else None
            if raw is None:
                continue
            try:
                # int first (most common), then float, then leave as string
                # for "Reset" which is sometimes a Unix timestamp string.
                value: Any = int(float(str(raw)))
            except (ValueError, TypeError):
                continue
            setattr(self, attr, value)

    async def _refresh(self, stale_access_token: str | None = None) -> None:
        """Refresh tokens with storm protection (v1.25.0 PR-B parity).

        Pre-v1.25.0 there was no throttle — repeated 401s would spam refresh
        attempts and could trigger Porsche-side IP rate-limiting. Now mirrors
        CariadBaseClient: ``_REFRESH_MAX_PER_HOUR`` (3) attempts per
        ``_REFRESH_WINDOW_S`` (3600) sliding window, then raises
        AuthenticationError so coordinator triggers HA reauth flow.
        """
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        async with self._refresh_lock:
            # v4.7.8 — coalesce: N per-VIN reads that all saw the same expiring
            # or rejected token queue here; the first one refreshes, the rest
            # find a NEWER token when they get the lock and must not refresh
            # again. Without this a 3-car account burned the whole 3/h budget
            # in one poll and, with a dead refresh token, ran N interactive
            # logins per poll (#1337).
            if (
                stale_access_token is not None
                and self._tokens is not None
                and self._tokens.access_token != stale_access_token
            ):
                return
            now = time.monotonic()
            cutoff = now - _REFRESH_WINDOW_S
            self._refresh_history = [t for t in self._refresh_history if t > cutoff]
            if len(self._refresh_history) >= _REFRESH_MAX_PER_HOUR:
                # #1866 — nothing pauses here; this refuses ONE attempt and the
                # next slot frees when the oldest booked one ages out of the
                # window. ERROR once per episode, DEBUG while it stays spent.
                # Rounded UP, same reason as in base.py.
                _frees_s = max(
                    0.0, self._refresh_history[0] + _REFRESH_WINDOW_S - now
                )
                _frees_in = max(1, -(-int(_frees_s) // 60))
                _args = (
                    len(self._refresh_history), _REFRESH_WINDOW_S, _frees_in,
                )
                if not self._refresh_budget_reported:
                    self._refresh_budget_reported = True
                    _LOGGER.error(
                        "Porsche token refresh budget spent: %d attempts in the "
                        "last %ds — refusing further refreshes to avoid an "
                        "account lock; the next one is allowed in about %d min. "
                        "If the sign-in itself is being refused (see the errors "
                        "above this line), re-entering credentials will not "
                        "change that.",
                        *_args,
                    )
                else:
                    _LOGGER.debug(
                        "Porsche token refresh budget still spent: %d in %ds; "
                        "next slot in about %d min",
                        *_args,
                    )
                raise AuthenticationError(
                    "Porsche token refresh storm — refusing further refreshes "
                    "until the budget frees; see the log for what is refusing "
                    "the sign-in",
                )
            self._refresh_history.append(now)
            self._refresh_budget_reported = False

            if self._tokens and self._tokens.refresh_token:
                try:
                    self._tokens = (
                        await self._auth.refresh(self._tokens.refresh_token)
                    ).keep_id_token_from(self._tokens)
                    await self._emit_tokens()  # v4.7.7 — persist the rotated token
                    return
                except TokenExpiredError:
                    pass
            await self.authenticate()

    @staticmethod
    def _val(data: dict, *path: str, default: Any = None) -> Any:
        node: Any = data
        for key in path:
            if not isinstance(node, dict):
                return default
            node = node.get(key, default)
            if node is None:
                return default
        return node
