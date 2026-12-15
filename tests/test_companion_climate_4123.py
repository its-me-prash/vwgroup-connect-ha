# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Air Conditioning sheet on We Connect 4.12.3 (#968, @donjo3, ID.3 2021).

The sheet was rebuilt: no ``cta_start`` / ``cta_stop``, no toggles card. These
tests pin what the captures prove and what they do not: an idle "Start" label,
a running "Stopp" label with the row "Aktiv • 26 min", the dial, one clickable
Settings row. Nothing was tapped on a device, so no command is allowed on this
build.
"""
from __future__ import annotations

from pathlib import Path

from custom_components.vag_connect.companion import climate as C
from custom_components.vag_connect.companion.presets import PRESETS, app_version_listed
from custom_components.vag_connect.companion.screen import (
    UiNode,
    find_node_for,
    parse_ui_dump,
    read_fields,
    read_selectors,
)

FIXTURES = Path(__file__).parent / "fixtures" / "companion_climate"
VW = PRESETS["volkswagen"]
DETAIL = next(n for n in VW.nav_reads if n.name == "climate_detail")
SETTINGS = next(n for n in VW.nav_reads if n.name == "climate_settings")


def nodes(name: str):
    return parse_ui_dump((FIXTURES / (name + ".xml")).read_text(encoding="utf-8"))


def test_idle_sheet_reads_off_and_the_dial():
    out = read_selectors(nodes("vw_4123_climate_idle"), DETAIL.values)
    assert out["climatisation_active"] is False
    assert out["window_heating_front"] is False
    assert out["climate_remaining_time_min"] == 0
    assert out["target_temperature"] == 21.0
    assert out["outside_temp"] == 0.0


def test_start_is_the_one_clickable_view_in_the_cta_container():
    sheet = C.read_sheet(nodes("vw_4123_climate_idle"))
    assert sheet.running is False
    assert sheet.start is not None and sheet.start.bounds == (110, 2028, 970, 2160)
    assert sheet.present  # dial + Start


def test_an_unknown_cta_label_is_neither_start_nor_stop():
    xml = (FIXTURES / "vw_4123_climate_idle.xml").read_text(encoding="utf-8")
    # Only "Start" (idle) and "Stopp" (running) were captured. Any other label
    # (a guessed English "Stop" included) must not be read as idle, and the
    # sheet must not offer a Start or a Stop.
    for label in ("Stop", "Beenden", "Weiter"):
        n = parse_ui_dump(xml.replace('text="Start"', f'text="{label}"'))
        assert C.read_sheet(n).start is None
        assert not C.read_sheet(n).present
        out = read_selectors(n, DETAIL.values)
        for key in ("climatisation_active", "window_heating_front", "climate_remaining_time_min"):
            assert key not in out


def test_a_second_clickable_in_the_cta_container_is_not_guessed():
    n = nodes("vw_4123_climate_idle")
    extra = UiNode("", "", "", "android.view.View", True, (120, 2030, 300, 2150))
    assert C.read_sheet(n).start is not None  # positive control
    assert C.read_sheet([*n, extra]).start is None


def test_a_second_clickable_beside_the_settings_row_is_not_guessed():
    n = nodes("vw_4123_climate_idle")
    extra = UiNode("", "", "", "android.view.View", True, (60, 1700, 300, 1760))
    assert find_node_for([*n, extra], SETTINGS.path[-1]) is None


def test_settings_row_is_found_without_its_old_id():
    spec = SETTINGS.path[-1]
    node = find_node_for(nodes("vw_4123_climate_idle"), spec)
    assert node is not None and node.bounds == (55, 1786, 1025, 1962)


def test_settings_sheet_reads_unchanged():
    out = read_selectors(nodes("vw_4123_climate_settings"), SETTINGS.values)
    assert out == {"climate_at_unlock": True, "window_heating_enabled": False}


def test_commands_stay_closed_on_4123():
    # Reads and nav taps are open to newer builds; commands only to listed ones.
    assert not app_version_listed("4.12.3", C.CLIMATE_APP_VERSIONS)


# --- running sheet (second capture) ---------------------------------------

def test_running_sheet_reads_active_and_remaining_time():
    out = read_selectors(nodes("vw_4123_climate_running"), DETAIL.values)
    assert out["climatisation_active"] is True
    assert out["climate_remaining_time_min"] == 26
    assert out["target_temperature"] == 21.0
    # Not evidenced on this build: whether window heating runs.
    assert "window_heating_front" not in out


def test_running_sheet_offers_stop_and_no_start():
    sheet = C.read_sheet(nodes("vw_4123_climate_running"))
    assert sheet.running is True and sheet.present
    assert sheet.start is None
    assert sheet.stop is not None and sheet.stop.bounds == (110, 2028, 970, 2160)


def test_running_row_without_a_minute_count_is_active_but_has_no_time():
    xml = (FIXTURES / "vw_4123_climate_running.xml").read_text(encoding="utf-8")
    n = parse_ui_dump(xml.replace("\u00a026 min", "").replace("\xa026 min", ""))
    out = read_selectors(n, DETAIL.values)
    assert out["climatisation_active"] is True
    assert "climate_remaining_time_min" not in out


def test_idle_sheet_row_has_no_active_text_so_nothing_is_read_as_running():
    out = read_selectors(nodes("vw_4123_climate_idle"), DETAIL.values)
    assert out["climatisation_active"] is False  # from "Start", not the row


def test_stop_climate_stays_closed_on_4123():
    assert not app_version_listed("4.12.3", C.CLIMATE_APP_VERSIONS)


def test_overview_climate_tile_reads_german_an_and_aus():
    # #968 (@donjo3): 4.12.3 narrates "Vorklimatisierung. An." while it runs.
    for name, active in (
        ("vw_4123_overview_charging_climate_on", True),
        ("vw_4123_overview_charging_climate_off", False),
    ):
        out = read_fields(nodes(name), VW)
        assert out["climatisation_active"] is active, name
        assert out["is_charging"] is True, name
