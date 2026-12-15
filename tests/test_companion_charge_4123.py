# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Charge sheet on We Connect 4.12.3 (#968, @donjo3, ID.3 2021, German).

Reads work from the captures. The Start/Stop view has no id: a clickable view
whose child carries the label as content-description. The finder is wired
behind the per-action version gate, which does NOT list 4.12.3, so nothing taps
on this build until a live test has run.
"""
from __future__ import annotations

from pathlib import Path

from custom_components.vag_connect.companion.presets import PRESETS, app_version_listed
from custom_components.vag_connect.companion.screen import (
    UiNode,
    find_compose_charge_cta,
    parse_ui_dump,
    read_selectors,
)

FIXTURES = Path(__file__).parent / "fixtures" / "companion_battery"
VW = PRESETS["volkswagen"]
DETAIL = next(n for n in VW.nav_reads if n.name == "charge_detail")


def nodes(name: str):
    return parse_ui_dump((FIXTURES / (name + ".xml")).read_text(encoding="utf-8"))


def test_running_sheet_reads():
    out = read_selectors(nodes("vw_4123_charge_running"), DETAIL.values)
    assert out["battery_soc"] == 44
    assert out["is_charging"] is True
    assert out["charging_power_kw"] == 10.0
    assert out["remaining_charge_time_min"] == 115


def test_stopped_sheet_reads():
    out = read_selectors(nodes("vw_4123_charge_stopped"), DETAIL.values)
    assert out["battery_soc"] == 45
    assert out["is_charging"] is False
    assert out["charging_state"].startswith("Laden angehalten")


def test_stop_is_the_clickable_twin_of_the_labelled_child():
    n = nodes("vw_4123_charge_running")
    stop = find_compose_charge_cta(n, "stop_charging")
    assert stop is not None and stop.bounds == (110, 2050, 970, 2182) and stop.clickable
    assert find_compose_charge_cta(n, "start_charging") is None


def test_start_is_the_clickable_twin_of_the_labelled_child():
    n = nodes("vw_4123_charge_stopped")
    start = find_compose_charge_cta(n, "start_charging")
    assert start is not None and start.bounds == (110, 2050, 970, 2182)
    assert find_compose_charge_cta(n, "stop_charging") is None


def test_both_labels_on_screen_is_not_a_known_sheet():
    n = nodes("vw_4123_charge_running")
    other = UiNode("", "Laden starten", "", "android.view.View", False, (0, 0, 10, 10))
    assert find_compose_charge_cta([*n, other], "stop_charging") is None


def test_a_second_clickable_with_the_same_box_is_not_guessed():
    n = nodes("vw_4123_charge_running")
    twin = UiNode("", "", "", "android.view.View", True, (110, 2050, 970, 2182))
    assert find_compose_charge_cta(n, "stop_charging") is not None  # control
    assert find_compose_charge_cta([*n, twin], "stop_charging") is None


def test_unknown_language_label_is_not_guessed():
    xml = (FIXTURES / "vw_4123_charge_running.xml").read_text(encoding="utf-8")
    n = parse_ui_dump(xml.replace('content-desc="Laden stoppen"', 'content-desc="Stop charging"'))
    assert find_compose_charge_cta(n, "stop_charging") is None


def test_charge_commands_stay_closed_on_4123():
    for sel in VW.actions:
        if sel.action in ("start_charging", "stop_charging"):
            assert not app_version_listed("4.12.3", sel.app_versions)
