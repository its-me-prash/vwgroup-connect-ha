# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2077 — the last Škoda charging session's start time and duration.

In the live answer the duration is display text ("9h 55min") and the start is
display text without a time zone ("05/11/2024, 19:33"), so both stayed empty.
The duration is now read from its text; the start only from the answer's
``csvFile`` (base64 CSV, ``Session ID`` / ``Started on`` / ``Ended on`` in ISO
8601 UTC, myskoda PR #586), matched by ``details.sessionId``. The display text
is never turned into a time.
"""
from __future__ import annotations

import asyncio
import base64
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.vag_connect.cariad.api.skoda import (
    SkodaClient,
    _charging_csv_starts,
    _charging_duration_min,
)

VIN = "TMBJTEST0000000002"
SID_NEW = "a354fad4-d52d-44a6-badd-76ac76c9926a"
SID_OLD = "e3d6b8a4-a2f7-409d-a972-f1a9457a0b0f"


def _csv(rows: list[tuple[str, str, str]]) -> str:
    text = '"Session ID","Started on","Ended on"\n' + "".join(
        f'"{s}","{a}","{b}"\n' for s, a, b in rows
    )
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _entry(sid: str, duration: Any, start_text: str = "10/06/2026, 05:14") -> dict[str, Any]:
    return {
        "primaryValue": "~ 24 kWh",
        "secondaryValue": duration,
        "details": {
            "sessionId": sid,
            "formattedChargingStartTime": start_text,
            "chargingPowerType": "AC",
            "isActiveSession": False,
        },
    }


def _status(stats: dict[str, Any]) -> Any:
    c = SkodaClient(MagicMock(), "u@t.de", "pw")

    async def _get(_url: str, **_kw: Any) -> Any:
        return {}

    async def _stats(_vin: str, *_a: Any, **_k: Any) -> dict[str, Any]:
        return stats

    c._get = _get  # type: ignore[method-assign]
    c.get_charging_statistics = _stats  # type: ignore[method-assign]
    return asyncio.run(c.get_status(VIN))


@pytest.mark.parametrize(("text", "minutes"), [
    ("9h 55min", 595), ("8h 16min", 496), ("45min", 45), ("2h", 120),
    ("9h55min", 595), (" 1h  5min ", 65), ({"value": 45, "unit": "MINUTES"}, 45),
])
def test_durations_the_app_shows_are_read(text: Any, minutes: int) -> None:
    assert _charging_duration_min(text) == minutes


@pytest.mark.parametrize("text", [
    "", "1,5h", "90s", "2d 3h", "~ 3h", "h min", {"value": True}, {"value": float("nan")}, None,
])
def test_other_durations_are_not_guessed(text: Any) -> None:
    assert _charging_duration_min(text) is None


def test_the_csv_gives_utc_start_times_by_session_id() -> None:
    starts = _charging_csv_starts({"csvFile": _csv([
        (SID_NEW, "2026-06-10T05:14:55Z", "2026-06-10T13:31:51Z"),
        (SID_OLD, "2026-05-29T04:57:35+02:00", "2026-05-29T10:42:05Z"),
        ("no-zone", "2026-05-01T08:00:00", "2026-05-01T09:00:00"),
        ("bad", "10/06/2026, 05:14", ""),
    ])})
    assert starts == {
        SID_NEW: "2026-06-10T05:14:55+00:00",
        SID_OLD: "2026-05-29T02:57:35+00:00",
    }


@pytest.mark.parametrize("stats", [
    {}, {"csvFile": None}, {"csvFile": "not base64 !!"}, {"csvFile": ""},
    {"csvFile": base64.b64encode(b"\xff\xfe junk").decode()}, "junk",
    {"csvFile": "A" * 2_000_004},
])
def test_a_missing_or_broken_csv_gives_no_start(stats: Any) -> None:
    assert _charging_csv_starts(stats) == {}


def test_last_session_start_and_duration_through_get_status() -> None:
    d = _status({
        "monthSections": [{"title": "x", "entries": [
            _entry(SID_NEW, "8h 16min"), _entry(SID_OLD, "5h 44min"),
        ]}],
        "csvFile": _csv([
            (SID_NEW, "2026-06-10T05:14:55Z", "2026-06-10T13:31:51Z"),
            (SID_OLD, "2026-05-29T04:57:35Z", "2026-05-29T10:42:05Z"),
        ]),
    })
    assert d.last_charging_session_duration_min == 496
    assert d.last_charging_session_start == "2026-06-10T05:14:55+00:00"
    assert [s["duration_min"] for s in d.recent_charging_sessions] == [496, 344]
    assert [s["started_at"] for s in d.recent_charging_sessions] == [
        "2026-06-10T05:14:55+00:00", "2026-05-29T04:57:35+00:00",
    ]


def test_without_a_csv_row_the_start_stays_empty() -> None:
    """The display text has no time zone, so it is never turned into a time."""
    d = _status({
        "monthSections": [{"title": "x", "entries": [_entry(SID_NEW, "8h 16min")]}],
        "csvFile": _csv([(SID_OLD, "2026-05-29T04:57:35Z", "2026-05-29T10:42:05Z")]),
    })
    assert d.last_charging_session_start is None
    assert d.last_charging_session_duration_min == 496


# ── review findings ─────────────────────────────────────────────────────────


def test_an_out_of_range_time_does_not_break_the_status() -> None:
    starts = _charging_csv_starts({"csvFile": _csv([
        ("lo", "0001-01-01T00:00:00+01:00", ""),
        ("hi", "9999-12-31T23:59:59-05:00", ""),
        (SID_NEW, "2026-06-10T05:14:55Z", "2026-06-10T13:31:51Z"),
    ])})
    assert starts == {SID_NEW: "2026-06-10T05:14:55+00:00"}


def test_wrapped_base64_is_read() -> None:
    raw = _csv([(SID_NEW, "2026-06-10T05:14:55Z", "2026-06-10T13:31:51Z")])
    wrapped = "\n".join(raw[i:i + 20] for i in range(0, len(raw), 20))
    assert _charging_csv_starts({"csvFile": wrapped}) == {SID_NEW: "2026-06-10T05:14:55+00:00"}


def test_minutes_past_59_with_hours_are_not_read() -> None:
    assert _charging_duration_min("9h 75min") is None
    assert _charging_duration_min("75min") == 75


def test_rows_before_a_malformed_row_are_kept() -> None:
    text = ('"Session ID","Started on","Ended on"\n'
            f'"{SID_NEW}","2026-06-10T05:14:55Z","2026-06-10T13:31:51Z"\n'
            '"x","' + "y" * 200_000 + '","z"\n')
    raw = base64.b64encode(text.encode()).decode()
    assert _charging_csv_starts({"csvFile": raw}) == {SID_NEW: "2026-06-10T05:14:55+00:00"}
