# SPDX-License-Identifier: AGPL-3.0-or-later
"""Lock and unlock through the VW app, against the 4.12.3 captures (see sources.json)."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.vag_connect.cariad.exceptions import VehicleCommandError
from custom_components.vag_connect.companion import channel as ch
from custom_components.vag_connect.companion.client import CompanionClient
from custom_components.vag_connect.companion.doors import DoorSlider, find_door_slider
from custom_components.vag_connect.companion.presets import PRESETS
from custom_components.vag_connect.companion.relay_transport import AgentRelayTransport
from custom_components.vag_connect.companion.screen import parse_ui_dump
from custom_components.vag_connect.companion.transport import CompanionTransportError
from custom_components.vag_connect.config_flow import VagConnectOptionsFlow
from custom_components.vag_connect.const import (
    CONF_COMPANION_ALLOW_LOCK,
    CONF_SPIN,
    CONF_STRATEGY,
    STRATEGY_COMPANION_ADB,
)
from custom_components.vag_connect.coordinator import VagConnectCoordinator
from custom_components.vag_connect.lock import VagDoorLock
from tests.test_companion_battery_tile import STRINGS

FIXTURES = Path(__file__).parent / "fixtures" / "companion_doors"
INTEGRATION = Path(__file__).parents[1] / "custom_components" / "vag_connect"
SPIN = "4711"
HANDLE = "[425,1581][656,1907]"
HANDLE_DOWN = "[425,1906][656,2232]"
BLANK = ('<hierarchy><node text="" resource-id="" class="android.view.View" content-desc="" '
         'clickable="false" bounds="[0,0][1080,2400]" /></hierarchy>')


def page(name):
    return (FIXTURES / f"vw_4123_en_{name}.xml").read_text(encoding="utf-8")


class DoorPhone:
    """The app: overview, Vehicle sheet, S-PIN page, a blank wait, and the new state."""

    connected = True
    version = "4.12.3"

    def __init__(self, locked=True, right_spin=SPIN, blank=3, confirms=True, wrong_page=False):
        self.locked, self.right_spin, self.blank = locked, right_spin, blank
        self.confirms, self.wrong_page = confirms, wrong_page
        self.where, self.wait, self.log = "overview", 0, []

    async def foreground_app(self, package):
        pass

    async def current_app_version(self, package):
        return self.version

    async def battery_strings(self, package):
        return STRINGS

    async def dump_ui(self):
        if self.where == "busy":
            self.wait -= 1
            if self.wait > 0 and self.wait % 2:
                raise CompanionTransportError("no dump, the screen moves")
            if self.wait > 0 or not self.confirms:
                return BLANK
            self.locked, self.where = not self.locked, "overview"
        word = "Locked" if self.locked else "Unlocked"
        if self.where == "overview":
            return page("overview").replace("Vehicle. Locked.", f"Vehicle. {word}.")
        if self.where == "sheet":
            text = page("vehicle_sheet").replace('text="Locked"', f'text="{word}"')
            return text if self.locked else text.replace(HANDLE, HANDLE_DOWN)
        text = page("spin_unlock")
        locking = (not self.locked) is not self.wrong_page
        return text.replace("Before unlocking", "Before locking") if locking else text

    async def tap(self, x, y):
        self.log.append(("tap", self.where))
        if self.where == "overview" and 1338 <= y <= 1507:
            self.where = "sheet"

    async def swipe(self, x1, y1, x2, y2, dur_ms=300):
        self.log.append(("swipe", y1, y2))
        if self.where == "sheet" and x1 == x2 and ((y2 > y1) is self.locked):
            self.where = "spin"

    async def shell(self, cmd, timeout_s=10.0):
        self.log.append(("shell", cmd))
        assert self.where == "spin"
        if cmd == f"input text {self.right_spin}":
            self.where, self.wait = "busy", self.blank

    async def key_back(self):
        self.log.append(("back", self.where))
        self.where = {"spin": "sheet"}.get(self.where, "overview")

    def typed(self):
        return [entry for entry in self.log if entry[0] == "shell"]


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(ch, "_DOORS_POLL_S", 0)
    monkeypatch.setattr(ch, "_DOORS_WAIT_S", 0.5)


def channel_for(phone):
    return ch.CompanionChannel(phone, PRESETS["volkswagen"], time_fn=time.monotonic)


def client_for(phone, allowed):
    client = CompanionClient(brand="volkswagen", vin="VIN", host="unused", port=5555,
                             adbkey_path="unused", time_fn=time.monotonic, lock_allowed=allowed)
    client._channel = channel_for(phone)
    return client


def test_fixture_sources_cover_every_fixture():
    sources = json.loads((FIXTURES / "sources.json").read_text(encoding="utf-8"))
    assert {s["fixture"] for s in sources} == {p.name for p in FIXTURES.glob("*.xml")}


def test_the_slider_is_found_by_its_shape_only_on_its_sheet():
    slider = find_door_slider(parse_ui_dump(page("vehicle_sheet")))
    assert slider == DoorSlider(locked=True, start=(540, 1744), end=(540, 2069))
    for other in ("overview", "spin_unlock"):
        assert find_door_slider(parse_ui_dump(page(other))) is None


def test_a_handle_that_contradicts_the_text_is_refused():
    text = page("vehicle_sheet").replace(HANDLE, HANDLE_DOWN)
    assert find_door_slider(parse_ui_dump(text)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [True, False])
async def test_a_command_changes_the_state_and_never_logs_the_spin(target, caplog):
    caplog.set_level(logging.DEBUG)
    phone = DoorPhone(locked=not target)
    shown = []
    channel = channel_for(phone)
    await channel.set_doors_locked(target, SPIN, lambda: shown.append(phone.locked))
    assert shown == [target] and phone.where == "overview"
    assert phone.typed() == [("shell", f"input text {SPIN}")]
    (swipe,) = [entry for entry in phone.log if entry[0] == "swipe"]
    assert (swipe[2] < swipe[1]) is target
    assert SPIN not in caplog.text
    assert channel._nav_only == {"overview"}  # the next read opens no page


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [True, False])
async def test_a_state_already_right_touches_nothing(target):
    phone = DoorPhone(locked=target)
    await channel_for(phone).set_doors_locked(target, SPIN)
    assert phone.log == []


@pytest.mark.asyncio
async def test_a_refused_spin_is_typed_once():
    phone, shown = DoorPhone(right_spin="0000"), []
    with pytest.raises(ch.CompanionWriteBlocked, match="not typed again") as err:
        await channel_for(phone).set_doors_locked(False, SPIN, lambda: shown.append(1))
    assert len(phone.typed()) == 1 and phone.locked and phone.where == "overview"
    assert SPIN not in str(err.value) and shown == []


@pytest.mark.asyncio
async def test_the_page_for_the_other_direction_gets_no_spin():
    phone = DoorPhone(wrong_page=True)
    with pytest.raises(ch.CompanionWriteBlocked, match="nothing was sent"):
        await channel_for(phone).set_doors_locked(False, SPIN)
    assert phone.typed() == [] and phone.where == "overview"


@pytest.mark.asyncio
async def test_an_unconfirmed_command_fails():
    phone = DoorPhone(confirms=False)
    with pytest.raises(ch.CompanionWriteBlocked, match="check the car"):
        await channel_for(phone).set_doors_locked(False, SPIN)
    assert len(phone.typed()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("spin", ["", None, "123", "12345", "12a4", "1; r", "١٢٣٤"])
async def test_a_malformed_spin_never_reaches_the_phone(spin):
    phone = DoorPhone()
    with pytest.raises(ch.CompanionWriteBlocked, match="four digits"):
        await channel_for(phone).set_doors_locked(False, spin)
    assert phone.log == []


@pytest.mark.asyncio
async def test_another_app_version_language_or_connection_touches_nothing(monkeypatch):
    newer = DoorPhone()
    newer.version = "4.13.0"
    with pytest.raises(ch.CompanionWriteBlocked):
        await channel_for(newer).set_doors_locked(False, SPIN)

    german = DoorPhone()

    async def german_overview():
        return page("overview").replace("Vehicle. Locked.", "Fahrzeug. Verriegelt.")

    german.dump_ui = german_overview
    with pytest.raises(ch.CompanionWriteBlocked, match="English"):
        await channel_for(german).set_doors_locked(False, SPIN)

    relay = DoorPhone()
    relay.can_type = AgentRelayTransport.can_type
    with pytest.raises(ch.CompanionWriteBlocked, match="cannot type"):
        await channel_for(relay).set_doors_locked(False, SPIN)
    assert newer.log == german.log == relay.log == []


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["command_lock", "command_unlock"])
async def test_the_option_is_off_by_default_and_asked_for_every_command(command):
    phone, allowed = DoorPhone(locked=command == "command_unlock"), []
    default = CompanionClient(brand="volkswagen", vin="VIN", host="unused", port=5555,
                              adbkey_path="unused", time_fn=time.monotonic)
    assert not default.supports_command(command)
    client = client_for(phone, lambda: bool(allowed))
    with pytest.raises(VehicleCommandError, match="switched off"):
        await getattr(client, command)("VIN", spin=SPIN)
    assert phone.log == []
    allowed.append(True)
    assert client.supports_command(command)
    await getattr(client, command)("VIN", spin=SPIN)
    assert len(phone.typed()) == 1


def _coordinator(options=None, **data):
    coordinator = object.__new__(VagConnectCoordinator)
    coordinator.entry = SimpleNamespace(
        data={CONF_STRATEGY: STRATEGY_COMPANION_ADB, "brand": "volkswagen", **data},
        options=options or {})
    return coordinator


@pytest.mark.parametrize(("data", "options", "allowed"), [
    ({}, {}, False),
    ({CONF_SPIN: SPIN}, {}, False),  # a stored S-PIN alone allows nothing
    ({CONF_COMPANION_ALLOW_LOCK: True}, {}, True),
    ({CONF_COMPANION_ALLOW_LOCK: True}, {CONF_COMPANION_ALLOW_LOCK: False}, False),
])
def test_the_option_is_read_from_options_then_data(data, options, allowed):
    assert _coordinator(options, **data).companion_lock_allowed() is allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["lock", "unlock"])
@pytest.mark.parametrize(("stored", "typed", "used"), [
    ("", SPIN, SPIN), ("1111", SPIN, SPIN),  # typed is used; a stored S-PIN is ignored (#968)
])
async def test_the_entity_asks_for_a_code_and_shows_only_what_the_app_shows(
    service, stored, typed, used,
):
    locks = service == "lock"
    coordinator = _coordinator(**{CONF_SPIN: stored})
    coordinator.vehicles = {"VIN": {}}
    calls, pushed = [], []
    entity = object.__new__(VagDoorLock)
    entity.coordinator, entity._vin = coordinator, "VIN"
    entity.async_write_ha_state = lambda: None

    async def command(vin, method, spin, confirmed):
        calls.append((method, spin))
        assert bool(entity.is_locking) is locks and bool(entity.is_unlocking) is not locks
        assert pushed == []
        confirmed()
        assert not entity.is_locking and not entity.is_unlocking

    coordinator._cariad_cmd = command
    coordinator._optimistic_set = lambda vin, fields: pushed.append((vin, fields))
    assert entity.code_format == r"^\d{4}$"  # companion prompts every time, stored or not (#968)
    await getattr(entity, f"async_{service}")(**({"code": typed} if typed else {}))
    assert calls == [(f"command_{service}", used)]
    assert pushed == [("VIN", {"doors_locked": locks})]


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["lock", "unlock"])
async def test_the_companion_never_uses_a_stored_spin(service):
    """#968 — a stored S-PIN (e.g. configured for the API path) is never typed by the
    companion: with no code entered the entity refuses rather than falling back to it."""
    coordinator = _coordinator(**{CONF_SPIN: SPIN})
    coordinator.vehicles = {"VIN": {}}
    calls: list = []

    async def command(vin, method, spin, confirmed):
        calls.append((method, spin))

    coordinator._cariad_cmd = command
    coordinator._optimistic_set = lambda vin, fields: None
    entity = object.__new__(VagDoorLock)
    entity.coordinator, entity._vin = coordinator, "VIN"
    entity.async_write_ha_state = lambda: None
    assert entity.code_format == r"^\d{4}$"  # prompts even though a S-PIN is stored
    with pytest.raises(ServiceValidationError):
        await getattr(entity, f"async_{service}")()  # no code → refuse, never the stored one
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["async_lock", "async_unlock"])
async def test_the_companion_service_path_refuses_without_a_typed_code(service):
    """#968 — the lock/unlock service and the lock switch cannot prompt, so companion
    lock/unlock refuses rather than silently using a stored S-PIN, with or without one set."""
    calls = []

    async def command(vin, method, **kwargs):
        calls.append(kwargs.get("spin"))

    coordinator = _coordinator()
    coordinator._cariad_cmd = command
    with pytest.raises(ServiceValidationError):
        await getattr(coordinator, service)("VIN")        # no stored S-PIN → refuse
    coordinator.entry.data[CONF_SPIN] = SPIN
    with pytest.raises(ServiceValidationError):
        await getattr(coordinator, service)("VIN")        # stored S-PIN → still refuse (never used)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("data", "offered"), [
    ({CONF_STRATEGY: STRATEGY_COMPANION_ADB, "brand": "volkswagen"}, True),
    ({CONF_STRATEGY: STRATEGY_COMPANION_ADB, "brand": "audi"}, False),  # no lock mapped
    ({"brand": "volkswagen"}, False),
])
async def test_the_options_offer_it_switched_off(data, offered):
    entry = MagicMock(entry_id="E1", data=data, options={}, runtime_data=None)
    flow = VagConnectOptionsFlow(entry)
    flow.hass = MagicMock()
    flow.hass.config_entries.async_entries = MagicMock(return_value=[entry])
    form = await flow.async_step_init(None)
    keys = {str(key.schema): key for key in form["data_schema"].schema}
    assert (CONF_COMPANION_ALLOW_LOCK in keys) is offered
    if offered:
        assert keys[CONF_COMPANION_ALLOW_LOCK].default() is False


@pytest.mark.parametrize("path", [
    INTEGRATION / "strings.json", *sorted((INTEGRATION / "translations").glob("*.json")),
], ids=lambda p: p.name)
def test_every_language_warns_about_a_stored_spin(path):
    texts = json.loads(path.read_text(encoding="utf-8"))
    init = texts["options"]["step"]["init"]
    assert init["data"][CONF_COMPANION_ALLOW_LOCK]
    setup = texts["config"]["step"]["companion_adb"]["data_description"]["spin"]
    assert "⚠️" in init["data_description"][CONF_COMPANION_ALLOW_LOCK] and "⚠️" in setup
