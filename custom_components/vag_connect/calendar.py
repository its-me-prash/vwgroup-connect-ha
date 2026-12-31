# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Calendar platform for VW Group Connect — charging/departure schedule + service dates.

Two read-only calendars per vehicle:
- ``charging_schedule`` — departure timers, the next charge window, and charge /
  climate ETAs (timed events, hours-to-days horizon).
- ``service`` — service / oil / brake due dates (all-day events, months horizon).

Dated departures use their trigger and optional weekday schedule. Timers
with only a wall-clock time retain the daily projection.
"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import VagConnectCoordinator
from .entity_base import VagConnectEntity, _device_name, register_dynamic_spawner

_BLOCK = timedelta(minutes=15)  # non-zero duration for instant/timer events

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_CHARGE_FIELDS = (
    "departure_timer_1_time", "departure_timer_2_time", "departure_timer_3_time",
    "charge_target_time", "next_charge_timer_start_at", "climate_ready_at",
)
_SERVICE_FIELDS = (
    "service_due_at", "oil_service_at", "brake_fluid_change_due_at",
    "brake_pads_front_inspection_due_at", "brake_pads_rear_inspection_due_at",
    # acpp plug&play — first registration + warranty. (#1925 — the main
    # inspection / HU-TÜV field was removed: no connector or parser ever wrote
    # it, so the calendar event could never fire.)
    "registration_date", "warranty_until",
    # connected-services (We Connect / Car-Net) licence expiry — cross-brand.
    "subscription_expiry_at",
)


def _parse_dt(val: Any) -> datetime | None:
    """Parse an ISO-8601 datetime string; assume UTC when naive. None on failure."""
    if not isinstance(val, str) or "T" not in val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=dt_util.UTC)


def _departure_end(instant: datetime) -> datetime:
    """Keep 15 elapsed minutes unless HA would reject a backwards wall clock."""
    tz = dt_util.DEFAULT_TIME_ZONE
    finish = instant + _BLOCK
    # HA validates the duration after converting both endpoints to local time.
    # Clip the display block just before a fold without moving the departure.
    if finish.astimezone(tz) < instant.astimezone(tz):
        offset = instant.astimezone(tz).utcoffset()
        while finish.astimezone(tz).utcoffset() != offset:
            finish = finish.replace(second=0, microsecond=0) - timedelta(microseconds=1)
    return finish


def _dated_departures(
    trigger: datetime, weekdays: set[str], start: datetime, end: datetime | None,
) -> Iterator[tuple[datetime, datetime]]:
    """Yield overlapping UTC intervals. An empty weekday set means one occurrence."""
    first = trigger.astimezone(dt_util.UTC)
    lower = start.astimezone(dt_util.UTC)
    if not weekdays:
        finish = _departure_end(first)
        if lower < finish and (end is None or first < end):
            yield first, finish
        return

    tz = dt_util.DEFAULT_TIME_ZONE
    anchor = first.astimezone(tz)
    day = max(anchor.date(), (lower - _BLOCK).astimezone(tz).date())
    # Without a range end we only need the next occurrence of this weekly timer.
    last = end.astimezone(tz).date() if end else day + timedelta(days=8)
    while day <= last:
        if _DAYS[day.weekday()] in weekdays:
            # Preserve the exact first instant, including the second fall-back hour.
            # Later dates use the first fold. A spring gap rolls forward by the gap.
            instant = first if day == anchor.date() else datetime.combine(
                day, anchor.time().replace(fold=0), tz,
            ).astimezone(dt_util.UTC)
            finish = _departure_end(instant)
            if lower < finish and (end is None or instant < end):
                yield instant, finish
                if end is None:
                    return
        day += timedelta(days=1)


def _parse_date(val: Any) -> date | None:
    """Parse a date from the shapes the writers actually produce.

    This used to accept only strings, and **no writer in the integration ever
    produces a string for the two service fields**: ``service_due_at`` and
    ``oil_service_at`` are stored as integer day counts by every one of them
    (``seat_cupra``, ``skoda``, ``vw_eu`` and the EU Data Act parser), which is
    what the backends send and what the day-counter sensors read. So *Service
    due* and *Oil service due* were dropped on every brand and both channels,
    for as long as the calendar has existed (#1923, reported and diagnosed by
    @nijaobscvra666).

    The symptom was an empty calendar rather than a missing one, because the
    setup gate only asks whether a service field is truthy and a day count is.

    ``dt_util.now().date()`` is the anchor, deliberately, because that is what
    this module already uses for "today" in ``_all_events``. Two notions of
    today inside one file would be worse than the few lines of duplication it
    costs: ``days_or_date_to_iso`` in ``cariad/_util.py`` does the same job but
    anchors on UTC midnight, and ``sensor.py`` anchors on the system zone
    rather than Home Assistant's configured one. Those three disagree by up to
    a day near midnight; aligning them is a separate change with its own blast
    radius, and the calendar agreeing with itself comes first.
    """
    # Bools are an int subclass, so True would otherwise read as "tomorrow".
    if isinstance(val, bool):
        return None
    # datetime before date: datetime is a subclass of date.
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, (int, float)):
        try:
            days = int(val)
        except (OverflowError, ValueError):
            return None
        # ~100 years either way. Backends ship sentinel integers such as
        # -2147483648 inside error envelopes, and a calendar event 5.8 million
        # years out is not a date, it is a parse failure wearing one.
        if not -36500 <= days <= 36500:
            return None
        return dt_util.now().date() + timedelta(days=days)
    if not isinstance(val, str) or len(val) < 10:
        return None
    try:
        return date.fromisoformat(val[:10])
    except ValueError:
        return None


# b13 — platinum parallel-updates rule: the coordinator's background poll
# loop owns every API request, so entity updates need no throttling. HA reads
# this MODULE-level constant (an entity attr is a no-op).
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the schedule + service calendars per vehicle.

    Deliberately NOT gated on read-only mode — calendars are pure read surfaces,
    and a portal/read-only car still has service dates + charge ETAs.
    """
    coordinator: VagConnectCoordinator = entry.runtime_data

    def _build_for_vin(vin: str, vehicle: dict) -> list[Any]:
        ents: list[Any] = []
        if vehicle.get("has_battery") or any(vehicle.get(k) for k in _CHARGE_FIELDS):
            ents.append(VagChargingScheduleCalendar(coordinator, vin))
        if any(vehicle.get(k) for k in _SERVICE_FIELDS):
            ents.append(VagServiceCalendar(coordinator, vin))
        return ents

    register_dynamic_spawner(entry, coordinator, async_add_entities, _build_for_vin)


class VagChargingScheduleCalendar(VagConnectEntity, CalendarEntity):
    """Departure timers + charge/climate ETAs for one vehicle (read-only)."""

    _attr_translation_key = "charging_schedule"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "charging_schedule")

    def _events_between(self, start: datetime, end: datetime | None) -> list[CalendarEvent]:
        """Collect overlapping events, or the next candidates when end is open."""
        v = self._vehicle
        events: list[CalendarEvent] = []

        # Next charge window (real duration when both ends are present).
        cstart = _parse_dt(v.get("next_charge_timer_start_at"))
        cfin = _parse_dt(v.get("next_charge_timer_finish_at"))
        if cstart is not None:
            cend = cfin if (cfin and cfin > cstart) else cstart + _BLOCK
            if (end is None or cstart < end) and cend > start:
                events.append(CalendarEvent(
                    start=cstart, end=cend, summary="Charging (scheduled)",
                    uid=f"{self._vin}-chargewindow"))

        # Instant ETAs.
        for field, summary, uid in (
            ("charge_target_time", "Charge target reached", "chargetarget"),
            ("climate_ready_at", "Cabin ready", "climateready"),
        ):
            t = _parse_dt(v.get(field))
            if t is not None and (end is None or t < end) and t + _BLOCK > start:
                events.append(CalendarEvent(
                    start=t, end=t + _BLOCK, summary=summary,
                    uid=f"{self._vin}-{uid}"))

        tz = dt_util.DEFAULT_TIME_ZONE
        for n in (1, 2, 3):
            if not v.get(f"departure_timer_{n}_enabled"):
                continue
            trigger = _parse_dt(v.get(f"departure_timer_{n}_at"))
            if trigger is not None:
                # Keep the VIN suffix out of calendar summaries.
                brand = self.coordinator.entry.data.get("brand", "vag")
                name = _device_name({"model": v.get("model")}, brand)
                weekdays = set()
                if v.get(f"departure_timer_{n}_repeat"):
                    weekdays = set((v.get(f"departure_timer_{n}_weekdays") or "").split(","))
                for instant, finish in _dated_departures(trigger, weekdays, start, end):
                    day = instant.astimezone(tz).date()
                    events.append(CalendarEvent(
                        start=instant, end=finish, summary=f"{name} planned departure",
                        uid=f"{self._vin}-departure{n}-{day.isoformat()}"))
                continue

            # Time-only timers retain the daily projection.
            raw = v.get(f"departure_timer_{n}_time")
            if not isinstance(raw, str) or ":" not in raw:
                continue
            try:
                hh, mm = (int(x) for x in raw[:5].split(":"))
            except ValueError:
                continue
            day = start.astimezone(tz).date()
            last = end.astimezone(tz).date() if end else day + timedelta(days=1)
            while day <= last:
                s = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
                e = s + _BLOCK
                if (end is None or s < end) and e > start:
                    events.append(CalendarEvent(
                        start=s, end=e, summary=f"Departure timer {n}",
                        uid=f"{self._vin}-departure{n}-{day.isoformat()}"))
                day += timedelta(days=1)

        return events

    @property
    def event(self) -> CalendarEvent | None:
        now = dt_util.now()
        # Dated departures can be weeks away. Compare them with all known
        # charge windows and ETAs, keeping the legacy horizon for time-only cars.
        v = self._vehicle
        dated = any(
            v.get(f"departure_timer_{n}_enabled") and v.get(f"departure_timer_{n}_at")
            for n in (1, 2, 3)
        )
        if dated:
            events = self._events_between(now, None)
        else:
            events = self._events_between(now - _BLOCK, now + timedelta(days=3))
        return min((e for e in events if e.end > now), key=lambda e: e.start, default=None)

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime,  # noqa: ARG002
    ) -> list[CalendarEvent]:
        return self._events_between(start_date, end_date)


class VagServiceCalendar(VagConnectEntity, CalendarEntity):
    """Service / oil / brake due dates for one vehicle (read-only, all-day)."""

    _attr_translation_key = "service"
    _attr_icon = "mdi:calendar-check"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "service")

    def _all_events(self) -> list[CalendarEvent]:
        v = self._vehicle
        out: list[CalendarEvent] = []
        for field, summary in (
            ("service_due_at", "Service due"),
            ("oil_service_at", "Oil service due"),
            ("brake_fluid_change_due_at", "Brake fluid change"),
            ("brake_pads_front_inspection_due_at", "Front brake pads inspection"),
            ("brake_pads_rear_inspection_due_at", "Rear brake pads inspection"),
            ("registration_date", "First registration"),
            ("warranty_until", "Warranty ends"),
            ("subscription_expiry_at", "Connected services subscription ends"),
        ):
            d = _parse_date(v.get(field))
            if d is not None:
                out.append(CalendarEvent(
                    start=d, end=d + timedelta(days=1),  # all-day: end exclusive
                    summary=summary, uid=f"{self._vin}-{field}"))
        return out

    @property
    def event(self) -> CalendarEvent | None:
        today = dt_util.now().date()
        upcoming = sorted(
            (e for e in self._all_events() if e.end > today),
            key=lambda e: e.start,
        )
        return upcoming[0] if upcoming else None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime,  # noqa: ARG002
    ) -> list[CalendarEvent]:
        s, e = start_date.date(), end_date.date()
        return [ev for ev in self._all_events() if ev.start < e and ev.end > s]
