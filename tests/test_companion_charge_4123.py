# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Charge sheet on We Connect 4.12.3 (#968, @donjo3, ID.3 2021, German).

Reads work from the captures. The Start/Stop view has no id: a clickable view
whose child carries the label as content-description. Start and Stop were tapped
live on an English ID.7 (2026-12-22); the German labels come from the captures.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from custom_components.vag_connect.companion.channel import (
    CompanionChannel,
    CompanionWriteBlocked,
)
from custom_components.vag_connect.companion.presets import PRESETS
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


def test_english_sheet_reads():
    running = read_selectors(nodes("vw_4123_en_charge_running"), DETAIL.values)
    assert running["battery_soc"] == 62
    assert running["is_charging"] is True
    stopped = read_selectors(nodes("vw_4123_en_charge_stopped"), DETAIL.values)
    assert stopped["battery_soc"] == 62
    assert stopped["is_charging"] is False


class SheetPhone:
    """A phone on 4.12.3 with the charge sheet already open; a tap changes nothing."""

    connected = True

    def __init__(self, sheet: str) -> None:
        self.xml = (FIXTURES / f"{sheet}.xml").read_text(encoding="utf-8")
        self.taps: list[tuple[int, int]] = []

    async def foreground_app(self, *_a) -> None: ...

    async def current_app_version(self, _package) -> str:
        return "4.12.3"

    async def dump_ui(self) -> str:
        return self.xml

    async def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))

    async def back(self) -> None: ...


def _channel(phone: SheetPhone, monkeypatch) -> CompanionChannel:
    ch = CompanionChannel(phone, VW, time_fn=lambda: 1000.0)

    async def stay(*_a, **_k) -> None: ...

    async def gate(action, **_k):
        spec = next(a for a in VW.actions if a.action == action)
        assert "4.12.3" in spec.app_versions
        return spec, parse_ui_dump(phone.xml)

    monkeypatch.setattr(ch, "_command_gate", gate)
    monkeypatch.setattr(ch, "_return_to_overview", stay)
    return ch


@pytest.mark.parametrize(("sheet", "action", "point"), [
    ("vw_4123_en_charge_running", "stop_charging", (540, 2190)),
    ("vw_4123_en_charge_stopped", "start_charging", (540, 2190)),
    ("vw_4123_charge_running", "stop_charging", (540, 2116)),
    ("vw_4123_charge_stopped", "start_charging", (540, 2116)),
])
def test_4123_command_taps_its_button_once(sheet, action, point, monkeypatch):
    phone = SheetPhone(sheet)
    asyncio.run(_channel(phone, monkeypatch).do_action(action))
    assert phone.taps == [point]


@pytest.mark.parametrize(("sheet", "action"), [
    ("vw_4123_en_charge_not_ready", "start_charging"),
    ("vw_4123_en_charge_not_ready", "stop_charging"),
    ("vw_4123_en_charge_running", "start_charging"),
    ("vw_4123_en_charge_stopped", "stop_charging"),
])
def test_4123_command_without_its_button_taps_nothing(sheet, action, monkeypatch):
    phone = SheetPhone(sheet)
    with pytest.raises(CompanionWriteBlocked, match="could not find"):
        asyncio.run(_channel(phone, monkeypatch).do_action(action))
    assert phone.taps == []
