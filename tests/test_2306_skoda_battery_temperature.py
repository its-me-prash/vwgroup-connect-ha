# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2306 — Škoda started shipping status.battery.temperature on charging.

The Vehicle Data Scout opened nineteen issues on 2026-12-03, #2305 through
#2324 (one is the PR, #2313), and every one of them reports the same single
field: ``status.battery.temperature`` on the ``charging`` endpoint, a three-key
object ``{valueInCelsius, state, carCapturedTimestamp}`` with ``state`` one of
COLD/WARM. #2306 carries the full raw payload and names the field in its title,
so it is the canonical of that wave.

The field had no reader on the charging-endpoint parser, so the parsed
``battery_temp_c`` stayed ``None`` and the battery-temperature sensor
(``device_class`` temperature, already defined in sensor.py) showed
``unavailable``. This adds the one reader: ``valueInCelsius`` feeds
``battery_temp_c``, mirroring vw_eu's HV battery cell temperature. The COLD/WARM
``state`` and the per-field ``carCapturedTimestamp`` are not wired to an entity
— no new sensor is added, and the general diagnostics keep the raw object.

The tests drive ``SkodaClient.get_status`` with a payload and assert on
``VehicleData`` rather than inspecting the source, because a source-level
assertion passes just as happily on code that reads the right key into the
wrong field.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from custom_components.vag_connect.cariad.api.skoda import SkodaClient
from custom_components.vag_connect.cariad.models import VehicleData

#: The project's documented synthetic placeholder — never a real VIN.
_VIN = "WVWZZZAUZFW000000"


def _run(charging_status: dict) -> VehicleData:
    c = SkodaClient(MagicMock(), "u@t.de", "pw")
    c._powertrain = {}
    c._official_mode = "mysmob_only"
    c._eu_portal = None

    async def fake_get(url: str, *a: object, **k: object) -> dict:
        if "/api/v1/charging/" in url:
            return {"status": charging_status}
        return {}

    c._get = AsyncMock(side_effect=fake_get)  # type: ignore[method-assign]
    return asyncio.run(c.get_status(_VIN))


def test_battery_temperature_reaches_the_model() -> None:
    d = _run({"battery": {"temperature": {"valueInCelsius": 12, "state": "COLD"}}})
    assert d.battery_temp_c == 12.0


def test_full_2306_raw_shape_coexists_with_soc() -> None:
    """The exact payload from #2306: temperature sits beside the SoC under
    ``battery``, and reading it must not disturb the SoC already parsed there."""
    d = _run(
        {
            "battery": {
                "remainingCruisingRangeInMeters": 357000,
                "stateOfChargeInPercent": 92,
                "temperature": {
                    "valueInCelsius": 12,
                    "state": "COLD",
                    "carCapturedTimestamp": "2026-12-03T10:13:38.633Z",
                },
            },
            "state": "CHARGING",
        }
    )
    assert d.battery_temp_c == 12.0
    assert d.battery_soc == 92


def test_absent_temperature_leaves_it_unset() -> None:
    """Positive control: without the temperature key the field stays None, and
    the payload we did send was understood (the harness exercises the parser)."""
    d = _run({"battery": {"stateOfChargeInPercent": 80}, "state": "CHARGING"})
    assert d.battery_temp_c is None
    assert d.battery_soc == 80
    assert d.charging_state == "CHARGING"


def test_negative_and_zero_celsius_are_kept() -> None:
    # A cold battery can read at or below zero; those are real readings.
    assert _run({"battery": {"temperature": {"valueInCelsius": 0}}}).battery_temp_c == 0.0
    assert _run({"battery": {"temperature": {"valueInCelsius": -7}}}).battery_temp_c == -7.0


def test_non_numeric_shapes_are_rejected() -> None:
    # temperature present but valueInCelsius missing, blank, or the wrong type.
    assert _run({"battery": {"temperature": {"state": "COLD"}}}).battery_temp_c is None
    assert _run({"battery": {"temperature": {"valueInCelsius": "  "}}}).battery_temp_c is None
    assert _run({"battery": {"temperature": {"valueInCelsius": {"x": 1}}}}).battery_temp_c is None
    # temperature itself not an object.
    assert _run({"battery": {"temperature": 12}}).battery_temp_c is None
