# SPDX-License-Identifier: AGPL-3.0-or-later
"""Calendar regressions for offset-aware departures and mixed event types."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

from custom_components.vag_connect.calendar import VagChargingScheduleCalendar

BERLIN = ZoneInfo("Europe/Berlin")


@pytest.fixture
def schedule(monkeypatch):
    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", BERLIN)

    def build(at, **fields):
        data = {
            "departure_timer_1_enabled": True,
            "departure_timer_1_at": at,
            "departure_timer_1_time": at[11:16],
            **fields,
        }
        cal = VagChargingScheduleCalendar.__new__(VagChargingScheduleCalendar)
        cal._vin = "test"
        cal.coordinator = SimpleNamespace(
            data={"test": data}, entry=SimpleNamespace(data={"brand": "porsche"})
        )
        return cal

    return build


@pytest.mark.parametrize(
    "field",
    [
        "next_charge_timer_start_at",
        "charge_target_time",
        "climate_ready_at",
    ],
)
def test_earlier_event_beyond_three_days_wins(schedule, monkeypatch, field):
    now = datetime(2027, 1, 1, tzinfo=BERLIN)
    monkeypatch.setattr(dt_util, "now", lambda: now)
    cal = schedule("2027-01-11T09:30:00+01:00", **{field: "2027-01-06T08:00:00+01:00"})
    assert cal.event.start == datetime(2027, 1, 6, 8, tzinfo=BERLIN)
    assert not cal._events_between(now, now + timedelta(days=3))


def test_distant_single_and_expiry(schedule, monkeypatch):
    cal = schedule("2027-04-04T09:30:00+02:00")
    now = datetime(2027, 1, 1, tzinfo=BERLIN)
    monkeypatch.setattr(dt_util, "now", lambda: now)
    assert cal.event.start == datetime(2027, 4, 4, 9, 30, tzinfo=BERLIN)
    now = datetime(2027, 4, 4, 9, 45, tzinfo=BERLIN)
    assert cal.event is None


@pytest.mark.parametrize(
    ("trigger", "day", "expected"),
    [
        ("2027-03-21T07:30:00Z", "2027-03-21", "2027-03-21T08:30:00+01:00"),
        ("2027-03-21T07:30:00Z", "2027-03-28", "2027-03-28T08:30:00+02:00"),
        ("2027-03-20T23:15:00Z", "2027-03-21", "2027-03-21T00:15:00+01:00"),
        ("2027-03-21T02:55:00+01:00", "2027-03-28", "2027-03-28T03:55:00+02:00"),
        ("2027-10-31T02:55:00+01:00", "2027-10-31", "2027-10-31T02:55:00+01:00"),
    ],
)
def test_local_start_and_elapsed_duration(schedule, trigger, day, expected):
    cal = schedule(
        trigger, departure_timer_1_repeat=True, departure_timer_1_weekdays="sun"
    )
    start = datetime.fromisoformat(day).replace(tzinfo=BERLIN)
    (event,) = cal._events_between(start, start + timedelta(days=1))
    assert event.start.astimezone(BERLIN).isoformat() == expected
    assert event.end.timestamp() - event.start.timestamp() == 900


@pytest.mark.parametrize("repeat", [False, True])
def test_first_fold_clips_only_the_display_block(schedule, repeat):
    trigger = "2027-10-24T02:55:00+02:00" if repeat else "2027-10-31T02:55:00+02:00"
    cal = schedule(
        trigger, departure_timer_1_repeat=repeat, departure_timer_1_weekdays="sun"
    )
    start = datetime(2027, 10, 31, tzinfo=BERLIN)
    end = start + timedelta(days=1)
    (event,) = cal._events_between(start, end)
    assert event.start.isoformat() == "2027-10-31T00:55:00+00:00"
    assert event.end.isoformat() == "2027-10-31T00:59:59.999999+00:00"
    assert not cal._events_between(event.end, end)


def test_second_fold_does_not_repeat_the_first(schedule, monkeypatch):
    cal = schedule(
        "2027-10-24T02:55:00+02:00",
        departure_timer_1_repeat=True,
        departure_timer_1_weekdays="sun",
    )
    now = datetime(2027, 10, 31, 1, 11, tzinfo=timezone.utc)
    monkeypatch.setattr(dt_util, "now", lambda: now.astimezone(BERLIN))
    assert cal.event.start == datetime(2027, 11, 7, 2, 55, tzinfo=BERLIN)


def test_no_daily_projection_before_local_trigger_date(schedule):
    cal = schedule(
        "2027-03-20T23:15:00Z",
        departure_timer_1_repeat=True,
        departure_timer_1_weekdays="sat,sun",
    )
    start = datetime(2027, 3, 20, tzinfo=BERLIN)
    assert not cal._events_between(start, start + timedelta(days=1))


def test_time_only_vehicle_keeps_daily_projection_and_horizon(schedule, monkeypatch):
    now = datetime(2027, 1, 1, tzinfo=BERLIN)
    monkeypatch.setattr(dt_util, "now", lambda: now)
    cal = schedule(
        "2027-01-11T09:30:00+01:00", climate_ready_at="2027-01-06T08:00:00+01:00"
    )
    vehicle = cal.coordinator.data["test"]
    del vehicle["departure_timer_1_at"]
    events = cal._events_between(now, now + timedelta(days=2))
    assert [event.start for event in events] == [
        datetime(2027, 1, 1, 9, 30, tzinfo=BERLIN),
        datetime(2027, 1, 2, 9, 30, tzinfo=BERLIN),
    ]
    assert cal.event == events[0]
    vehicle["departure_timer_1_enabled"] = False
    assert cal.event is None


def test_recurrence_overlapping_midnight_and_half_open_range(schedule):
    cal = schedule(
        "2027-01-03T23:55:00+01:00",
        departure_timer_1_repeat=True,
        departure_timer_1_weekdays="sun",
    )
    midnight = datetime(2027, 1, 11, tzinfo=BERLIN)
    (event,) = cal._events_between(midnight, midnight + timedelta(hours=1))
    assert event.uid == "test-departure1-2027-01-10"
    assert not cal._events_between(event.end, midnight + timedelta(hours=1))
    assert not cal._events_between(event.start - timedelta(hours=1), event.start)
