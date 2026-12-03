# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2293 — the local copy of the car pictures is opt-in and off by default.

Home Assistant serves ``config/www/`` at ``/local/`` without authentication, and
the Spook integration raises a repair for it ("Files anyone can download:
/local/vehicles/"). The image entities never read those files (they serve the
remote URL through HA's authenticated image proxy); the copies only fed the
``local_path`` attribute for hand-written dashboard cards. So the copy is now an
option, ``cache_render_images``, default False:

* off: no folder, no download, no write, no ``local_path``; this entry's own
  hashed files are removed, and nothing else in that folder is touched;
* on: exactly the behaviour of before.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.vag_connect import image as mod
from custom_components.vag_connect.cariad._util import hash_vin
from custom_components.vag_connect.config_flow import VagConnectOptionsFlow
from custom_components.vag_connect.const import CONF_CACHE_RENDER_IMAGES

#: Synthetic VINs, per the repository's own rule.
VIN = "WVWZZZAUZFW000000"
OTHER = "WVWZZZAUZFW000001"
OPT = "cache_render_images"
INTEGRATION = Path(__file__).resolve().parent.parent / "custom_components" / "vag_connect"

SIDE_URL = "https://mediaservice.example/side.png"


def _hash_name(vin: str, tag: str) -> str:
    return f"{hash_vin(vin)}_{tag}.png"


def _hass(root: Path) -> MagicMock:
    hass = MagicMock()
    hass.config.path = MagicMock(side_effect=lambda *p: os.path.join(str(root), *p))

    async def _run(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = _run
    return hass


def _entry(coordinator: MagicMock, data: dict | None = None) -> MagicMock:
    entry = MagicMock()
    entry.runtime_data = coordinator
    entry.data = data if data is not None else {}
    entry.entry_id = "e1"
    # #2304 - the download runs as a background task of the entry. Like Home
    # Assistant's ConfigEntry: the entry keeps the task and cancels it on unload.
    entry.background_tasks = []

    def _background(_hass, coro, _name):
        task = asyncio.ensure_future(coro)
        entry.background_tasks.append(task)
        return task

    entry.async_create_background_task = MagicMock(side_effect=_background)
    return entry


async def _unload(entry: MagicMock) -> None:
    """What unloading the entry does to its background tasks."""
    for task in entry.background_tasks:
        task.cancel()
    await asyncio.gather(*entry.background_tasks, return_exceptions=True)


def _coordinator(vehicles: dict) -> MagicMock:
    c = MagicMock()
    c.vehicles = vehicles
    c.data = vehicles
    return c


def _seed(vehicles_dir: Path) -> dict[str, bytes]:
    """The folder as an upgrading user has it: ours, someone else's, theirs."""
    vehicles_dir.mkdir(parents=True)
    mine = {
        _hash_name(VIN, "side"): b"mine",
        _hash_name(VIN, "widget"): b"mine",
        _hash_name(VIN, "exterior_side"): b"mine",
    }
    keep = {
        # another config entry's vehicle: not handed to this entry
        _hash_name(OTHER, "side"): b"other entry",
        # the user's own files
        "my_car.png": b"user",
        "notes.txt": b"user",
        # a non-png that happens to carry our hash prefix
        f"{hash_vin(VIN)}_side.txt": b"not a png",
        f"{hash_vin(VIN)}_side.png.bak": b"not a png",
    }
    for name, data in {**mine, **keep}.items():
        (vehicles_dir / name).write_bytes(data)
    return {"mine": mine, "keep": keep}


# ── the option ─────────────────────────────────────────────────────────────


def test_the_constant_and_its_key() -> None:
    assert CONF_CACHE_RENDER_IMAGES == OPT


def _flow(data: dict | None = None, options: dict | None = None) -> VagConnectOptionsFlow:
    entry = MagicMock()
    entry.entry_id = "E1"
    entry.data = {"brand": "volkswagen", "scan_interval": 10, **(data or {})}
    entry.options = options or {}
    entry.runtime_data = MagicMock(vehicles={})
    flow = VagConnectOptionsFlow(entry)
    hass = MagicMock()
    hass.config_entries.async_entries = MagicMock(return_value=[entry])
    flow.hass = hass
    return flow


def _key(flow: VagConnectOptionsFlow):
    result = asyncio.run(flow.async_step_init(None))
    keys = {getattr(k, "schema", None): k for k in result["data_schema"].schema}
    assert OPT in keys, "the options form does not offer cache_render_images"
    return keys[OPT]


def test_the_option_defaults_to_off_in_the_form() -> None:
    assert _key(_flow()).default() is False


def test_the_form_shows_the_stored_value() -> None:
    assert _key(_flow(data={OPT: True})).default() is True
    assert _key(_flow(options={OPT: True})).default() is True


def test_the_flow_stores_the_value() -> None:
    flow = _flow()
    with patch.object(flow, "async_create_entry", return_value={"type": "create_entry"}) as create:
        asyncio.run(flow.async_step_init({"scan_interval": 10, OPT: True}))
    assert create.call_args.kwargs["data"][OPT] is True


# ── off: nothing is created, nothing is written ────────────────────────────


@pytest.mark.parametrize("data", [{}, {OPT: False}], ids=["key absent", "explicit off"])
async def test_off_creates_no_folder_and_starts_no_download(tmp_path, data) -> None:
    vehicles = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL}}}
    hass = _hass(tmp_path)
    with patch.object(mod, "_cache_all_images", new=AsyncMock()) as cache:
        await mod.async_setup_entry(hass, _entry(_coordinator(vehicles), data), MagicMock())
        await asyncio.sleep(0)
    assert not (tmp_path / "www" / "vehicles").exists()
    assert not (tmp_path / "www").exists()
    cache.assert_not_called()


async def test_off_does_not_start_the_download_for_a_later_vehicle_either(tmp_path) -> None:
    """The coordinator listener adds entities on a later poll; it must not cache."""
    coordinator = _coordinator({})
    hass = _hass(tmp_path)
    entry = _entry(coordinator, {})
    with patch.object(mod, "_cache_all_images", new=AsyncMock()) as cache:
        await mod.async_setup_entry(hass, entry, MagicMock())
        listener = coordinator.async_add_listener.call_args.args[0]
        coordinator.vehicles = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL}}}
        listener()
        await asyncio.sleep(0)
    cache.assert_not_called()
    assert not (tmp_path / "www").exists()


async def test_off_still_creates_the_image_entities(tmp_path) -> None:
    added: list = []
    vehicles = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL}}}
    await mod.async_setup_entry(
        _hass(tmp_path), _entry(_coordinator(vehicles), {}), added.extend
    )
    assert len(added) == 1
    assert added[0].image_url == SIDE_URL


# ── off: this entry's own files go, and only those ─────────────────────────


async def test_off_deletes_only_this_entrys_hashed_pngs(tmp_path) -> None:
    folder = tmp_path / "www" / "vehicles"
    seeded = _seed(folder)
    vehicles = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL}}}

    await mod.async_setup_entry(_hass(tmp_path), _entry(_coordinator(vehicles), {}), MagicMock())

    for name in seeded["mine"]:
        assert not (folder / name).exists(), f"{name} should have been removed"
    for name, data in seeded["keep"].items():
        assert (folder / name).read_bytes() == data, f"{name} must stay"
    assert folder.is_dir(), "the folder itself must stay"


async def test_off_with_no_folder_is_quiet(tmp_path) -> None:
    await mod.async_setup_entry(
        _hass(tmp_path), _entry(_coordinator({VIN: {}}), {}), MagicMock()
    )
    assert not (tmp_path / "www").exists()


async def test_off_still_removes_the_old_files_named_with_the_full_vin(tmp_path) -> None:
    folder = tmp_path / "www" / "vehicles"
    folder.mkdir(parents=True)
    legacy = folder / f"{VIN}_side.png"
    legacy.write_bytes(b"written by an earlier version")
    await mod.async_setup_entry(
        _hass(tmp_path), _entry(_coordinator({VIN: {}}), {}), MagicMock()
    )
    assert not legacy.exists()


def test_purge_matches_the_hash_not_the_vin_and_not_a_directory(tmp_path, caplog) -> None:
    (tmp_path / _hash_name(VIN, "side")).write_bytes(b"x")
    (tmp_path / f"{VIN}_side.png").write_bytes(b"legacy is the other purge's job")
    (tmp_path / _hash_name(VIN, "adir")).mkdir()
    assert mod._purge_cache_files(str(tmp_path), [VIN]) == 1
    # a directory is skipped on purpose, not by failing to delete it
    assert "could not remove" not in caplog.text
    assert (tmp_path / f"{VIN}_side.png").exists()
    assert (tmp_path / _hash_name(VIN, "adir")).is_dir()


def test_purge_with_no_or_blank_vins_deletes_nothing(tmp_path) -> None:
    (tmp_path / "anything.png").write_bytes(b"x")
    (tmp_path / "_side.png").write_bytes(b"x")
    assert mod._purge_cache_files(str(tmp_path), []) == 0
    assert mod._purge_cache_files(str(tmp_path), ["", None]) == 0
    assert mod._purge_cache_files("/nonexistent/vehicles", [VIN]) == 0
    # a blank VIN must not become the hash of the empty string and match files
    (tmp_path / f"{hash_vin('')}_side.png").write_bytes(b"x")
    assert mod._purge_cache_files(str(tmp_path), ["", None]) == 0
    assert (tmp_path / f"{hash_vin('')}_side.png").exists()
    assert (tmp_path / "anything.png").exists()
    assert (tmp_path / "_side.png").exists()


# ── on: as before ──────────────────────────────────────────────────────────


async def test_on_creates_the_folder_and_starts_the_download(tmp_path) -> None:
    vehicles = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL}}}
    with patch.object(mod, "_cache_all_images", new=AsyncMock()) as cache:
        await mod.async_setup_entry(
            _hass(tmp_path), _entry(_coordinator(vehicles), {OPT: True}), MagicMock()
        )
        await asyncio.sleep(0)
    assert (tmp_path / "www" / "vehicles").is_dir()
    cache.assert_called_once()


@pytest.mark.parametrize("later", [False, True], ids=["at setup", "on a later poll"])
async def test_the_download_belongs_to_the_entry_and_unload_cancels_it(
    tmp_path, later
) -> None:
    """#2304 - started as the entry's background task, not as a loose future,
    so unloading the entry stops a download that is still running."""
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _slow_download(_hass, _coordinator):
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    vehicles = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL}}}
    coordinator = _coordinator({} if later else vehicles)
    entry = _entry(coordinator, {OPT: True})
    with patch.object(mod, "_cache_all_images", new=_slow_download):
        await mod.async_setup_entry(_hass(tmp_path), entry, MagicMock())
        if later:
            coordinator.vehicles = vehicles
            coordinator.async_add_listener.call_args.args[0]()
        await asyncio.sleep(0)
    assert started.is_set()
    assert len(entry.background_tasks) == 1
    await _unload(entry)
    assert cancelled.is_set()
    assert entry.background_tasks[0].cancelled()


async def test_on_keeps_the_existing_copies(tmp_path) -> None:
    folder = tmp_path / "www" / "vehicles"
    seeded = _seed(folder)
    vehicles = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL}}}
    with patch.object(mod, "_cache_all_images", new=AsyncMock()):
        await mod.async_setup_entry(
            _hass(tmp_path), _entry(_coordinator(vehicles), {OPT: True}), MagicMock()
        )
    for name in {**seeded["mine"], **seeded["keep"]}:
        assert (folder / name).exists(), name


async def test_on_writes_the_file_under_the_hashed_name(tmp_path) -> None:
    (tmp_path / "www" / "vehicles").mkdir(parents=True)

    class _Resp:
        status = 200

        async def read(self):
            return b"PNGDATA"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    session = MagicMock()
    session.get = MagicMock(return_value=_Resp())
    vehicles = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL}}}
    meta = next(m for m in mod.RENDER_IMAGE_TYPES if m["media_type"] == "MYAPN8NB")

    with patch(
        "homeassistant.helpers.aiohttp_client.async_get_clientsession", return_value=session
    ):
        await mod._cache_all_images(_hass(tmp_path), _coordinator(vehicles))

    written = tmp_path / "www" / "vehicles" / _hash_name(VIN, meta["tag"])
    assert written.read_bytes() == b"PNGDATA"


# ── the attributes ─────────────────────────────────────────────────────────


def _render_entity(tmp_path, **kw):
    meta = next(m for m in mod.RENDER_IMAGE_TYPES if m["media_type"] == "MYAPN8NB")
    coordinator = _coordinator({VIN: {"image_urls": {"MYAPN8NB": SIDE_URL}}})
    hass = _hass(tmp_path)
    entity = mod.VagRenderImageEntity(hass, coordinator, VIN, meta, SIDE_URL, **kw)
    entity.hass = hass  # HA sets this when the entity is added
    return meta, entity


def _skoda_entity(tmp_path, **kw):
    coordinator = _coordinator({VIN: {"render_url": SIDE_URL}})
    hass = _hass(tmp_path)
    entity = mod.VagSkodaWidgetImageEntity(hass, coordinator, VIN, SIDE_URL, **kw)
    entity.hass = hass
    return entity


def test_the_entity_default_is_off(tmp_path) -> None:
    _meta, entity = _render_entity(tmp_path)
    assert "local_path" not in entity._platform_attributes()
    assert "local_path" not in _skoda_entity(tmp_path)._platform_attributes()


def test_off_publishes_no_local_path_and_says_not_cached(tmp_path) -> None:
    _meta, render = _render_entity(tmp_path, cache_local=False)
    skoda = _skoda_entity(tmp_path, cache_local=False)
    for entity in (render, skoda):
        attrs = entity._platform_attributes()
        assert "local_path" not in attrs
        assert attrs["local_cached"] is False
        assert attrs["source_url"] == SIDE_URL


def test_off_leaves_a_file_on_disk_alone_when_the_url_changes(tmp_path) -> None:
    meta, render = _render_entity(tmp_path, cache_local=False)
    stale = tmp_path / "www" / "vehicles" / _hash_name(VIN, meta["tag"])
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"x")
    render.coordinator.data = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL + "?v=2"}}}
    assert render.image_url == SIDE_URL + "?v=2"
    assert stale.exists()


def test_off_leaves_a_skoda_file_on_disk_alone_when_the_url_changes(tmp_path) -> None:
    skoda = _skoda_entity(tmp_path, cache_local=False)
    stale = tmp_path / "www" / "vehicles" / _hash_name(VIN, "widget")
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"x")
    skoda.coordinator.data = {VIN: {"render_url": SIDE_URL + "?v=2"}}
    assert skoda.image_url == SIDE_URL + "?v=2"
    assert stale.exists()


def test_an_entity_built_without_init_is_off(tmp_path) -> None:
    """A class-level default, so nothing that skips __init__ publishes a path."""
    hass = _hass(tmp_path)
    for cls in (mod.VagRenderImageEntity, mod.VagSkodaWidgetImageEntity):
        assert cls._cache_local is False
    skoda = mod.VagSkodaWidgetImageEntity.__new__(mod.VagSkodaWidgetImageEntity)
    skoda.coordinator = _coordinator({VIN: {"render_url": SIDE_URL}})
    skoda._vin = VIN
    skoda.hass = hass
    attrs = skoda._platform_attributes()
    assert "local_path" not in attrs
    assert attrs["local_cached"] is False


def test_on_publishes_the_local_path_and_the_cache_state(tmp_path) -> None:
    meta, render = _render_entity(tmp_path, cache_local=True)
    skoda = _skoda_entity(tmp_path, cache_local=True)
    folder = tmp_path / "www" / "vehicles"
    folder.mkdir(parents=True)

    attrs = render._platform_attributes()
    assert attrs["local_path"] == f"/local/vehicles/{_hash_name(VIN, meta['tag'])}"
    assert attrs["local_cached"] is False
    assert skoda._platform_attributes()["local_path"] == (
        f"/local/vehicles/{_hash_name(VIN, 'widget')}"
    )

    (folder / _hash_name(VIN, meta["tag"])).write_bytes(b"x")
    (folder / _hash_name(VIN, "widget")).write_bytes(b"x")
    assert render._platform_attributes()["local_cached"] is True
    assert skoda._platform_attributes()["local_cached"] is True


def test_on_still_drops_a_stale_copy_when_the_url_changes(tmp_path) -> None:
    meta, render = _render_entity(tmp_path, cache_local=True)
    stale = tmp_path / "www" / "vehicles" / _hash_name(VIN, meta["tag"])
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"x")
    render.coordinator.data = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL + "?v=2"}}}
    assert render.image_url == SIDE_URL + "?v=2"
    assert not stale.exists()


async def test_setup_hands_the_switch_to_the_entities(tmp_path) -> None:
    vehicles = {VIN: {"image_urls": {"MYAPN8NB": SIDE_URL}, "render_url": SIDE_URL}}
    for flag in (False, True):
        added: list = []
        with patch.object(mod, "_cache_all_images", new=AsyncMock()):
            await mod.async_setup_entry(
                _hass(tmp_path), _entry(_coordinator(vehicles), {OPT: flag}), added.extend
            )
        assert len(added) == 2
        assert {bool(e._cache_local) for e in added} == {flag}


async def test_setup_hands_the_switch_to_a_brand_native_viewpoint_entity(tmp_path) -> None:
    """CUPRA/SEAT/Skoda viewpoints are not in the catalog; they take the same switch."""
    vehicles = {VIN: {"image_urls": {"side": SIDE_URL}}}
    for flag in (False, True):
        added: list = []
        with patch.object(mod, "_cache_all_images", new=AsyncMock()):
            await mod.async_setup_entry(
                _hass(tmp_path), _entry(_coordinator(vehicles), {OPT: flag}), added.extend
            )
        assert len(added) == 1
        assert added[0]._cache_local is flag


# ── wording ────────────────────────────────────────────────────────────────


def _init(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["options"]["step"]["init"]


@pytest.mark.parametrize(
    "path",
    [INTEGRATION / "strings.json", *sorted((INTEGRATION / "translations").glob("*.json"))],
    ids=lambda p: p.name,
)
def test_label_and_description_exist_in_every_language(path: Path) -> None:
    init = _init(path)
    assert init["data"].get(OPT, "").strip()
    desc = init["data_description"].get(OPT, "")
    assert "/local/vehicles" in desc
    assert "www/vehicles" in desc


def test_all_twelve_translations_are_there() -> None:
    names = {p.stem for p in (INTEGRATION / "translations").glob("*.json")}
    assert {"cs", "da", "de", "en", "es", "fi", "fr", "it", "nb", "nl", "pl", "sv"} <= names
