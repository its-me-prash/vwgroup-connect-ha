# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Air Conditioning sheet on We Connect 4.12.3 (#968, @donjo3, ID.3 2021; English live).

The sheet was rebuilt: no ``cta_start`` / ``cta_stop``, no toggles card. These
tests pin what the captures prove: an idle "Start" label, a German running
"Stopp" label with the row "Aktiv • 26 min", an English running "Stop" label
with "Activated", the dial, and one clickable Settings row. Start, Stop, and the
dial on start were verified live on an English ID.3 on 4.12.3.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from custom_components.vag_connect.companion import climate as C
from custom_components.vag_connect.companion.channel import (
    CompanionChannel,
    CompanionWriteBlocked,
)
from custom_components.vag_connect.companion.presets import PRESETS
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
    # Only "Start" (idle) and "Stopp"/"Stop" (running) are evidenced. Any other
    # label must not be read as idle, and the sheet must not offer Start or Stop.
    for label in ("Cancel", "Beenden", "Weiter"):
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


def test_settings_is_the_lower_of_two_rows():
    # ID.7 with the automatic window heating off: the mode row above is clickable too.
    node = find_node_for(nodes("vw_4123_en_climate_two_rows"), SETTINGS.path[-1])
    assert node is not None and node.bounds == (53, 1874, 1027, 2043)


def test_settings_row_is_found_without_its_old_id():
    spec = SETTINGS.path[-1]
    node = find_node_for(nodes("vw_4123_climate_idle"), spec)
    assert node is not None and node.bounds == (55, 1786, 1025, 1962)


def test_settings_sheet_reads_unchanged():
    out = read_selectors(nodes("vw_4123_climate_settings"), SETTINGS.values)
    assert out == {"climate_at_unlock": True, "window_heating_enabled": False}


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


def test_english_idle_sheet_reads_off_dial_start_and_settings():
    n = nodes("vw_4123_en_climate_idle")
    out = read_selectors(n, DETAIL.values)
    assert out["climatisation_active"] is False
    assert out["window_heating_front"] is False
    assert out["climate_remaining_time_min"] == 0
    assert out["target_temperature"] == 21.0
    assert out["outside_temp"] == 9.0

    sheet = C.read_sheet(n)
    assert sheet.running is False
    assert sheet.start is not None and sheet.start.bounds == (105, 2130, 975, 2256)
    assert sheet.stop is None
    assert sheet.present

    settings_node = find_node_for(n, SETTINGS.path[-1])
    assert settings_node is not None and settings_node.bounds == (53, 1898, 1027, 2067)


def test_english_running_sheet_reads_active_and_offers_stop():
    n = nodes("vw_4123_en_climate_running")
    out = read_selectors(n, DETAIL.values)
    assert out["climatisation_active"] is True
    assert out["target_temperature"] == 21.0
    assert out["outside_temp"] == 7.0
    assert "window_heating_front" not in out
    assert "climate_remaining_time_min" not in out

    sheet = C.read_sheet(n)
    assert sheet.running is True and sheet.present
    assert sheet.start is None
    assert sheet.stop is not None and sheet.stop.bounds == (105, 2130, 975, 2256)


def test_english_running_row_with_minutes_reads_active_and_time():
    xml = (FIXTURES / "vw_4123_en_climate_running.xml").read_text(encoding="utf-8")
    n = parse_ui_dump(xml.replace('text="Activated"', 'text="Active\u00a0•\u00a026 min"'))
    out = read_selectors(n, DETAIL.values)
    assert out["climatisation_active"] is True
    assert out["climate_remaining_time_min"] == 26


def test_overview_climate_tile_reads_german_an_and_aus():
    # #968 (@donjo3): 4.12.3 narrates "Vorklimatisierung. An." while it runs.
    for name, active in (
        ("vw_4123_overview_charging_climate_on", True),
        ("vw_4123_overview_charging_climate_off", False),
    ):
        out = read_fields(nodes(name), VW)
        assert out["climatisation_active"] is active, name
        assert out["is_charging"] is True, name


def _hit(bounds: tuple[int, int, int, int] | None, x: int, y: int) -> bool:
    return bounds is not None and bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]


class _ComposePhone:
    """Minimal fake phone serving real 4.12.3 XML fixtures for controller tests."""

    connected = True
    version = "4.12.3"

    def __init__(self, sheet_fixture: str, *, running: bool) -> None:
        self._sheet_fixture = sheet_fixture
        self._running = running
        self.screen = "overview"
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int, int]] = []
        self._temp_c = 21.0

    async def connect(self) -> None:
        self.connected = True

    async def foreground_app(self, _pkg: str) -> None:
        pass

    async def current_app_version(self, _pkg: str) -> str:
        return self.version

    async def dump_ui(self) -> str:
        if self.screen == "overview":
            name = (
                "vw_4123_overview_charging_climate_on"
                if self._running
                else "vw_4123_overview_charging_climate_off"
            )
            return (FIXTURES / (name + ".xml")).read_text(encoding="utf-8")
        xml = (FIXTURES / (self._sheet_fixture + ".xml")).read_text(encoding="utf-8")
        if self._temp_c != 21.0:
            xml = (
                xml.replace('text="20.5"', 'text="__L__"')
                .replace('text="21"', 'text="__C__"')
                .replace('text="21.5"', 'text="__R__"')
                .replace('text="__L__"', f'text="{self._temp_c - 0.5:g}"')
                .replace('text="__C__"', f'text="{self._temp_c:g}"')
                .replace('text="__R__"', f'text="{self._temp_c + 0.5:g}"')
            )
        return xml

    async def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))
        cur = parse_ui_dump(await self.dump_ui())
        if self.screen == "overview":
            tile = next((n for n in cur if n.resource_id == "climateTile"), None)
            assert tile is not None and _hit(tile.bounds, x, y), f"miss@{x},{y} on overview"
            self.screen = "sheet"
            return
        nav_btn = next((n for n in cur if n.resource_id.endswith("vwd_navigation_button")), None)
        if nav_btn is not None and _hit(nav_btn.bounds, x, y):
            self.screen = "overview"
            return
        sheet = C.read_sheet(cur)
        if sheet.start is not None and _hit(sheet.start.bounds, x, y):
            assert not self._running
            self._running = True
            self.screen = "overview"
            return
        if sheet.stop is not None and _hit(sheet.stop.bounds, x, y):
            assert self._running
            self._running = False
            self.screen = "overview"
            return
        _centre, lower, higher = C.read_dial(cur)
        if lower is not None and _hit(lower.bounds, x, y):
            self._temp_c -= 0.5
            return
        if higher is not None and _hit(higher.bounds, x, y):
            self._temp_c += 0.5
            return
        raise AssertionError(f"unexpected tap miss@{x},{y} on {self.screen}")

    async def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int) -> None:
        assert self.screen == "sheet" and ms >= 500
        cur = parse_ui_dump(await self.dump_ui())
        dial = next((n for n in cur if n.resource_id.endswith("clima_compose_view")), None)
        assert dial is not None and dial.bounds is not None
        assert dial.bounds[1] <= y1 <= dial.bounds[3] and dial.bounds[1] <= y2 <= dial.bounds[3]
        self.swipes.append((x1, y1, x2, y2, ms))
        self._temp_c += 1.0 if x2 < x1 else -1.0

    async def key_back(self) -> None:
        self.screen = "overview"


async def _no_sleep(_seconds: float) -> None:
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture", "start_running", "action", "expected_cta"),
    [
        ("vw_4123_en_climate_idle", False, "start", (540, 2193)),
        ("vw_4123_climate_idle", False, "start", (540, 2094)),
        ("vw_4123_en_climate_running", True, "stop", (540, 2193)),
        ("vw_4123_climate_running", True, "stop", (540, 2094)),
    ],
)
async def test_4123_start_and_stop_compose_cta(
    fixture: str, start_running: bool, action: str, expected_cta: tuple[int, int]
):
    phone = _ComposePhone(fixture, running=start_running)
    ch = CompanionChannel(phone, VW, time_fn=lambda: 10_000.0)
    ctrl = C.ClimateController(ch, sleep=_no_sleep)
    if action == "start":
        await ctrl.start()
    else:
        await ctrl.stop()
    assert phone.taps[-1] == expected_cta
    assert phone._running is (action == "start")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture", "running", "action", "expected_msg"),
    [
        ("vw_4123_en_climate_idle", False, "start", "window-heating-only"),
        ("vw_4123_en_climate_running", True, "start", "air conditioning is already running"),
        ("vw_4123_en_climate_running", True, "stop", "air conditioning is running"),
    ],
)
async def test_4123_window_heating_only_refuses_without_tapping_cta(
    fixture: str, running: bool, action: str, expected_msg: str
):
    phone = _ComposePhone(fixture, running=running)
    ch = CompanionChannel(phone, VW, time_fn=lambda: 10_000.0)
    ctrl = C.ClimateController(ch, sleep=_no_sleep)
    with pytest.raises(CompanionWriteBlocked, match=expected_msg):
        if action == "start":
            await ctrl.start(window_heating_only=True)
        else:
            await ctrl.stop(window_heating_only=True)
    # Only the nav tap to open the sheet may have happened; never the CTA.
    assert all(y < 2000 for _, y in phone.taps)


@pytest.mark.asyncio
async def test_4123_start_with_target_temperature_drags_dial():
    phone = _ComposePhone("vw_4123_en_climate_idle", running=False)
    ch = CompanionChannel(phone, VW, time_fn=lambda: 10_000.0)
    ch._app_strings = {
        "unit_degree_sign": {"°"},
        "clima_temperature_low": {"LO"},
        "clima_temperature_high": {"HI"},
    }
    ctrl = C.ClimateController(ch, sleep=_no_sleep)
    await ctrl.start(temp_c=22.0)
    assert len(phone.swipes) == 1
    assert phone.taps[-1] == (540, 2193)
    assert phone._running is True
    assert ch._nav_cache["target_temperature"] == 22.0


@pytest.mark.asyncio
async def test_4123_start_with_1_step_dial_tap():
    phone = _ComposePhone("vw_4123_en_climate_idle", running=False)
    ch = CompanionChannel(phone, VW, time_fn=lambda: 10_000.0)
    ch._app_strings = {
        "unit_degree_sign": {"°"},
        "clima_temperature_low": {"LO"},
        "clima_temperature_high": {"HI"},
    }
    ctrl = C.ClimateController(ch, sleep=_no_sleep)
    await ctrl.start(temp_c=21.5)
    assert phone.swipes == []
    assert phone.taps[-1] == (540, 2193)
    assert phone._running is True
    assert ch._nav_cache["target_temperature"] == 21.5


@pytest.mark.asyncio
async def test_4123_start_when_running_and_stop_when_idle_are_noops():
    phone_on = _ComposePhone("vw_4123_en_climate_running", running=True)
    ctrl_on = C.ClimateController(CompanionChannel(phone_on, VW, time_fn=lambda: 10_000.0), sleep=_no_sleep)
    await ctrl_on.start()
    assert phone_on._running is True
    assert (540, 2193) not in phone_on.taps

    phone_off = _ComposePhone("vw_4123_en_climate_idle", running=False)
    ctrl_off = C.ClimateController(CompanionChannel(phone_off, VW, time_fn=lambda: 10_000.0), sleep=_no_sleep)
    await ctrl_off.stop()
    assert phone_off._running is False
    assert (540, 2193) not in phone_off.taps


@pytest.mark.asyncio
async def test_4123_adjust_temperature_while_running():
    phone = _ComposePhone("vw_4123_en_climate_running", running=True)
    ch = CompanionChannel(phone, VW, time_fn=lambda: 10_000.0)
    ch._app_strings = {
        "unit_degree_sign": {"°"},
        "clima_temperature_low": {"LO"},
        "clima_temperature_high": {"HI"},
    }
    ctrl = C.ClimateController(ch, sleep=_no_sleep)
    assert await ctrl.adjust(22.0) is True
    assert len(phone.swipes) == 1
    assert phone._running is True
    assert (540, 2193) not in phone.taps
    assert ch._nav_cache["target_temperature"] == 22.0
