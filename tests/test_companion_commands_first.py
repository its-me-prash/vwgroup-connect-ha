# SPDX-License-Identifier: AGPL-3.0-or-later
"""A companion command overtakes a running read, and says how long the 60 s gap still lasts."""
from __future__ import annotations

import asyncio
import time

import pytest

from custom_components.vag_connect.companion.channel import CompanionChannel, CompanionWriteBlocked
from custom_components.vag_connect.companion.client import CompanionClient
from custom_components.vag_connect.companion.presets import PRESETS
from tests.test_companion_battery_tile import Phone

VW = PRESETS["volkswagen"]
POLLED = {"charge_detail", "climate_detail", "climate_settings", "departure_times"}


class Walks:
    """Stands in for the page walks; ``during`` runs while the first page is open."""

    def __init__(self, channel, during=None):
        self.opened: list[str] = []
        self.during = during
        self.by_path = {nav.path: nav.name for nav in reversed(VW.nav_reads)}
        self.at: tuple = ()
        channel._walk_to_detail = self.walk
        channel._return_to_overview = self.back

    async def walk(self, path, here=None, agree_opt_in=None):
        self.at = (self.at if here is not None else ()) + tuple(path)
        self.opened.append(self.by_path[self.at])
        if self.during is not None:
            during, self.during = self.during, None
            await during()
        return [], len(path)

    async def back(self, presses=1, back_only=False):
        self.at = ()


def _channel(phone=None, opt_ins=POLLED):
    return CompanionChannel(phone or Phone(), VW, time_fn=time.monotonic, nav_opt_ins=opt_ins)


@pytest.mark.asyncio
async def test_a_read_stops_after_its_page_and_the_next_one_reads_the_rest():
    channel = _channel()
    channel._nav_cache = {"target_temperature": 21.0}
    channel._nav_read_at = {"target_temperature": channel._wall() - 600}
    stamp = channel.nav_read_at["target_temperature"]
    waiting = channel.command_first()

    async def command_arrives():
        waiting.__enter__()

    walks = Walks(channel, command_arrives)
    fields = await channel.read()
    assert walks.opened == ["charge_detail"]
    # The skipped page keeps its value and its old read time, so its age stays visible.
    assert fields["target_temperature"] == 21.0
    assert channel.nav_read_at["target_temperature"] == stamp
    waiting.__exit__(None, None, None)
    walks.opened.clear()
    await channel.read()
    assert set(walks.opened) == POLLED


@pytest.mark.asyncio
async def test_a_page_on_the_same_walk_is_skipped_too():
    channel = _channel(opt_ins={"climate_detail", "climate_settings"})
    channel._nav_only = {"climate_detail", "climate_settings"}
    waiting = channel.command_first()

    async def command_arrives():
        waiting.__enter__()

    walks = Walks(channel, command_arrives)
    await channel._augment_via_nav({})
    assert walks.opened == ["climate_detail"]
    # It was an earlier command's readback, so the read after the waiting command has it.
    assert channel._nav_only == {"climate_settings"}
    waiting.__exit__(None, None, None)


@pytest.mark.asyncio
async def test_a_requested_full_read_survives_a_command():
    channel = _channel()
    channel.walk_details_next_read()
    waiting = channel.command_first()
    walks = Walks(channel)
    with waiting:
        await channel._augment_via_nav({})
    assert walks.opened == [] and channel._walk_all_next
    channel._nav_only = {"charge_detail"}  # the command's readback comes first
    await channel._augment_via_nav({})
    assert walks.opened == ["charge_detail"] and channel._walk_all_next
    await channel._augment_via_nav({})
    assert not channel._walk_all_next


COMMANDS = {
    "do_action": lambda channel: channel.do_action("start_charging"),
    "set_charge_target": lambda channel: channel.set_charge_target(80),
    "set_climate_setting": lambda channel: channel.set_climate_setting("climate_at_unlock", True),
    "set_departure_timer": lambda channel: channel.set_departure_timer(1, enabled=True),
    "sync_vehicle": lambda channel: channel.sync_vehicle(),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(COMMANDS))
async def test_every_command_overtakes_a_running_read(name):
    channel = _channel()
    order, tasks = [], []

    async def serialized(*_args):
        order.append("command")

    setattr(channel, f"_{name}_serialized", serialized)

    async def command_arrives():
        tasks.append(asyncio.create_task(COMMANDS[name](channel)))
        await asyncio.sleep(0)

    walks = Walks(channel, command_arrives)
    await channel.read()
    order.append("read done")
    await tasks[0]
    assert walks.opened == ["charge_detail"]
    assert order == ["read done", "command"]  # never both on the screen
    assert channel._commands_waiting == 0


@pytest.mark.asyncio
async def test_a_climate_command_overtakes_a_running_read():
    client = CompanionClient(brand="volkswagen", vin="VIN", host="unused", port=5555,
                             adbkey_path="unused", time_fn=time.monotonic)
    client._channel = channel = _channel()
    ran, tasks = [], []

    async def run():
        ran.append(channel._screen_lock.locked())

    async def command_arrives():
        tasks.append(asyncio.create_task(client._climate_command("command_stop_climate", run)))
        await asyncio.sleep(0)

    walks = Walks(channel, command_arrives)
    await client.get_status("VIN")
    await tasks[0]
    assert walks.opened == ["charge_detail"] and ran == [True]
    assert channel._commands_waiting == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("ago", "left"), [(0.0, 60), (20.0, 40), (20.5, 40), (59.9, 1)])
async def test_a_command_too_soon_says_how_long_to_wait(ago, left):
    phone = Phone()
    channel = CompanionChannel(phone, VW, time_fn=lambda: 1000.0)
    channel._last_write_at = 1000.0 - ago
    with pytest.raises(CompanionWriteBlocked, match=f"wait {left} s and try again"):
        await channel.do_action("start_charging")
    assert phone.taps == [] and channel._commands_waiting == 0
