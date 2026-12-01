# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2271 (z3powillspielen, ID. Buzz on the EU Data Act portal) — ABRP's
``batt_temp`` falls back to the pack minimum when ``battery_temp`` is empty."""
from __future__ import annotations

from custom_components.vag_connect import abrp

BASE = {"vin": "V", "battery_soc": 60}


def test_pack_minimum_fills_batt_temp_when_battery_temp_is_missing() -> None:
    tlm = abrp.build_tlm({**BASE, "battery_temp": None,
                          "hv_battery_min_temperature_c": 3.5,
                          "hv_battery_max_temperature_c": 4.0}, 1)
    assert tlm["batt_temp"] == 3.5


def test_battery_temp_still_wins_when_present() -> None:
    tlm = abrp.build_tlm({**BASE, "battery_temp": 21.0, "hv_battery_min_temperature_c": 3.5}, 1)
    assert tlm["batt_temp"] == 21.0


def test_no_temperature_at_all_still_omits_batt_temp() -> None:
    assert "batt_temp" not in abrp.build_tlm({**BASE, "hv_battery_max_temperature_c": 4.0}, 1)
