# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Image entities for VW Group Connect — 7 vehicle render images per vehicle.

Creates one ImageEntity per MediaType per vehicle:
  image.{vehicle}_render_icon       (MS_MYP3,   76 KB)
  image.{vehicle}_render_small      (MS_MYP4,  117 KB)
  image.{vehicle}_render_medium     (MS_MYP5,  196 KB)
  image.{vehicle}_render_side_sm    (MYAPN3NB, 158 KB)
  image.{vehicle}_render_side_lg    (MYAPN8NB, 309 KB) ← recommended
  image.{vehicle}_render_angle_hd   (MYAAN3NB, 1.7 MB)
  image.{vehicle}_render_angle_lg   (MYAAN8NB, 879 KB)

Opt-in only (option ``cache_render_images``, default OFF, #2293): the images
are then also copied to /config/www/vehicles/{hash}_{tag}.png for hand-written
Lovelace cards, where {hash} is a non-reversible digest of the VIN: that
directory is web-served WITHOUT authentication and the file's URL is published
as an entity attribute, so the VIN must not be in the filename. See hash_vin in
cariad/_util.py. The image entities themselves never read these copies; they
serve the remote URL through Home Assistant's authenticated image proxy. With
the option off nothing is written and this entry's own earlier copies are
removed.
"""

from __future__ import annotations

import logging

import os
from typing import Iterable
from datetime import datetime, timezone

from homeassistant.components.image import ImageEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .cariad._util import hash_vin, mask_vin
from .cariad.api.graphql import RENDER_IMAGE_TYPES, RENDER_TYPE_BY_MEDIA
from .const import CONF_CACHE_RENDER_IMAGES, DOMAIN
from .coordinator import VagConnectCoordinator
from .entity_base import VagConnectEntity

_LOGGER = logging.getLogger(__name__)

# Local cache directory under HA's /config/www/
_CACHE_SUBDIR = "vehicles"


def _local_path(hass: HomeAssistant, vin: str, tag: str) -> str:
    """Return absolute path to local cached PNG file."""
    www_dir = hass.config.path("www", _CACHE_SUBDIR)
    return os.path.join(www_dir, f"{hash_vin(vin)}_{tag}.png")


def _local_url(vin: str, tag: str) -> str:
    """Return HA /local/ URL for the cached image (for Lovelace use)."""
    return f"/local/{_CACHE_SUBDIR}/{hash_vin(vin)}_{tag}.png"


def _purge_legacy_vin_files(www_dir: str, vins: "Iterable[str | None]") -> int:
    """Remove cache files an earlier version named with the full VIN.

    This is the half of the change that reaches an install that already ran.
    Renaming future files does nothing about the one already sitting in
    ``/config/www/vehicles/`` and still served at ``/local/`` under its VIN.

    Deletes only ``{vin}_*.png`` for a VIN it was actually handed, so three
    things are left alone by construction rather than by luck: a file the user
    put in that directory themselves, a vehicle on somebody else's account
    whose VIN we were not given, and the hashed names this version writes. A
    blank or ``None`` VIN is skipped rather than becoming a prefix that matches
    every file in the directory.

    Returns the number removed. A missing directory is not an error — setup
    calls this before the first poll on a fresh install.
    """
    prefixes = tuple(f"{vin}_" for vin in vins if vin)
    if not prefixes:
        return 0
    try:
        names = os.listdir(www_dir)
    except OSError:
        return 0
    removed = 0
    for name in names:
        if not (name.endswith(".png") and name.startswith(prefixes)):
            continue
        try:
            os.remove(os.path.join(www_dir, name))
        except OSError:  # noqa: PERF203
            # A file we cannot remove is worth reporting, but it must not stop
            # the others from going.
            _LOGGER.warning(
                "vag_connect image cache: could not remove legacy file in %s",
                www_dir,
            )
            continue
        removed += 1
    return removed


def _purge_cache_files(www_dir: str, vins: "Iterable[str | None]") -> int:
    """Remove this entry's own hashed render copies (``{hash_vin(vin)}_*.png``).

    Used when the local copy is switched off. Deletes only names that start with
    the hash of a VIN it was handed and end with ``.png``, inside ``www_dir``:
    never the folder itself, a user's own file, a non-PNG, or the files of a VIN
    that belongs to another config entry. A blank or ``None`` VIN is skipped.
    Returns the number removed; a missing directory is not an error.
    """
    prefixes = tuple(f"{hash_vin(vin)}_" for vin in vins if vin)
    if not prefixes:
        return 0
    try:
        names = os.listdir(www_dir)
    except OSError:
        return 0
    removed = 0
    for name in names:
        if not (name.endswith(".png") and name.startswith(prefixes)):
            continue
        path = os.path.join(www_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            os.remove(path)
        except OSError:
            _LOGGER.warning(
                "vag_connect image cache: could not remove a render copy in %s",
                www_dir,
            )
            continue
        removed += 1
    return removed


def _safe_slug(s: str) -> str:
    """Lowercase + collapse non-identifier chars to underscore.

    Used to derive stable ``entity_suffix`` / cache filename from a
    raw viewPoint string returned by a brand backend. Examples:

      "side"           -> "side"
      "EXTERIOR_SIDE"  -> "exterior_side"
      "front-left"     -> "front_left"
      " 3/4 angle "    -> "3_4_angle"
    """
    out = []
    prev_under = False
    for ch in s.strip().lower():
        if ch.isalnum():
            out.append(ch)
            prev_under = False
        elif not prev_under:
            out.append("_")
            prev_under = True
    return "".join(out).strip("_") or "render"


def _humanize(s: str) -> str:
    """Render a viewPoint string as a human-readable label.

    "EXTERIOR_SIDE" -> "Exterior Side"
    "side"          -> "Side"
    """
    return s.replace("_", " ").replace("-", " ").strip().title() or s


def _synthesize_meta(view_key: str) -> dict[str, str]:
    """Build a ``RENDER_IMAGE_TYPES``-shaped meta dict for a viewPoint
    string that isn't in the Audi/VW GraphQL MediaService catalog.

    v1.24.0 — used for two brand-tracks that report renders via flat
    viewPoint dicts instead of named MediaTypes:

    - **CUPRA/SEAT** (OLA backend): ``GET /v2/vehicles/{vin}/renders``
      returns ``[{viewPoint, type, url}]``. ``_fetch_renders`` (in
      ``seat_cupra.py``) writes those into ``image_urls`` keyed by the
      raw viewPoint string. Pre-v1.24.0 this data was silently
      dropped because ``_add_entities_for_vin`` only iterated
      ``RENDER_IMAGE_TYPES`` (Audi/VW MediaType IDs like ``"MS_MYP3"``)
      and never matched.
    - **Skoda** (mysmob backend): ``GET /api/v1/vehicle-information/
      {vin}/renders`` returns ``compositeRenders[].layers[].url``
      keyed by ``viewPoint`` like ``"EXTERIOR_SIDE"``. The v1.22.x
      foundation parser flattens that into ``data["composite_render_
      urls"]`` and the coordinator merges into ``image_urls``.

    The synthesized meta uses the raw ``view_key`` as ``media_type``
    so ``VagRenderImageEntity.image_url`` looks it up in the same
    ``image_urls`` dict via the existing code path. Slug + label are
    derived defensively for arbitrary backend strings.
    """
    slug = _safe_slug(view_key)
    return {
        "media_type":       view_key,
        "entity_suffix":    f"render_{slug}",
        "tag":              slug,
        "view_description": _humanize(view_key),
        "recommended_use":  "Brand-native viewpoint (OLA / mysmob)",
        "file_size_approx": "n/a",
    }


def _has_image_data(vehicle: dict) -> bool:
    """Return True if the vehicle has *any* render-image source.

    v1.24.0 — broadened from the earlier ``vehicle.get("image_urls")``
    check so that vehicles which only have ``render_url`` (Skoda
    widget per-tick) or ``composite_render_urls`` (Skoda multi-angle,
    pre-coordinator-merge) also trigger entity creation.
    """
    return bool(
        vehicle.get("image_urls")
        or vehicle.get("render_url")
        or vehicle.get("composite_render_urls")
    )


# b13 — platinum parallel-updates rule: the coordinator's background poll
# loop owns every API request, so entity updates need no throttling. HA reads
# this MODULE-level constant (an entity attr is a no-op).
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up image entities — 7 per vehicle that has render images.

    If image_urls are not yet available at setup time (GraphQL fetch pending
    or failed), a coordinator listener will retry once data arrives.
    """
    coordinator: VagConnectCoordinator = entry.runtime_data
    added_vins: set[str] = set()

    # #2293 - local copies under www/ are opt-in (served at /local/ without
    # login). Read once at setup: a change takes effect when the entry reloads.
    cache_local = bool(entry.data.get(CONF_CACHE_RENDER_IMAGES, False))

    www_dir = hass.config.path("www", _CACHE_SUBDIR)
    if cache_local:
        await hass.async_add_executor_job(os.makedirs, www_dir, 0o755, True)

    # Files an earlier version named with the full VIN are still sitting in
    # that directory and still served at /local/ under that name. Removing
    # them is what makes this reach an install that already ran; renaming
    # future files alone would leave the exposed one in place. Once per setup,
    # before any entity publishes a URL.
    purged = await hass.async_add_executor_job(
        _purge_legacy_vin_files, www_dir, list(coordinator.vehicles)
    )
    if purged:
        _LOGGER.info(
            "image cache: removed %d file(s) written by an earlier version with "
            "an identifier in their name",
            purged,
        )

    if not cache_local:
        # Option off: this entry's own copies from an earlier version (or from
        # a time the option was on) must not stay in the web-served folder.
        removed = await hass.async_add_executor_job(
            _purge_cache_files, www_dir, list(coordinator.vehicles)
        )
        if removed:
            _LOGGER.info(
                "image cache: local copies are off, removed %d file(s) from "
                "/local/%s",
                removed,
                _CACHE_SUBDIR,
            )

    def _add_entities_for_vin(vin: str, vehicle: dict) -> list[ImageEntity]:
        image_urls: dict[str, str] = vehicle.get("image_urls") or {}
        entities: list[ImageEntity] = []
        # ── Branch 1: Audi/VW GraphQL MediaService catalog ──────────────
        # 7 named MediaTypes (MYAPN8NB, MS_MYP3, ...) populated by
        # ``cariad/api/graphql.py``. Order matters — RENDER_IMAGE_TYPES
        # lists best-for-Lovelace first.
        matched_keys: set[str] = set()
        for meta in RENDER_IMAGE_TYPES:
            url = image_urls.get(meta["media_type"])
            if url:
                entities.append(VagRenderImageEntity(
                    hass, coordinator, vin, meta, url, cache_local,
                ))
                matched_keys.add(meta["media_type"])
        # ── Branch 2 (v1.24.0): brand-native viewpoints not in the ──────
        # GraphQL catalog. Two backends report renders this way:
        #   • CUPRA/SEAT OLA: ``_fetch_renders`` writes viewPoint
        #     strings like ``"side"`` / ``"front"`` / ``"rear"``.
        #     Pre-v1.24.0 this dict was populated but no entities ever
        #     spawned because the loop above only matched MediaType IDs
        #     — silent latent bug since OLA support landed.
        #   • Skoda mysmob: ``compositeRenders[].layers[]`` parsed by
        #     coordinator into ``data["composite_render_urls"]`` then
        #     merged into ``image_urls`` (v1.22.x foundation +
        #     v1.24.0 wire-in). Keys look like ``"exterior_side"``,
        #     ``"interior_boot"``, etc.
        # Synthesize a meta on the fly so the existing
        # ``VagRenderImageEntity`` works without a parallel class.
        for key, url in image_urls.items():
            if key in matched_keys:
                continue
            if key in RENDER_TYPE_BY_MEDIA:
                # Defensive: skip catalog IDs even if Branch 1 missed
                # them (e.g. backend returned an empty URL string).
                continue
            if not isinstance(url, str) or not url.startswith("http"):
                continue
            entities.append(VagRenderImageEntity(
                hass, coordinator, vin, _synthesize_meta(key), url, cache_local,
            ))
        # ── Branch 3 (v1.22.0): Skoda widget single-render ──────────────
        # ``data["render_url"]`` is populated per-tick by the v1.20.0
        # widget endpoint (myskoda PR #557 — ``vehicle.renderUrl``).
        # Separate class because it has its own URL refresh path
        # (reads ``render_url`` not ``image_urls``) and a fixed
        # ``widget`` cache filename for backward-compat with the
        # entity ID introduced in v1.22.0.
        skoda_render = vehicle.get("render_url")
        if isinstance(skoda_render, str) and skoda_render.startswith("http"):
            entities.append(VagSkodaWidgetImageEntity(
                hass, coordinator, vin, skoda_render, cache_local,
            ))
        return entities

    # Initial setup — add entities for vehicles with any render-image data.
    # v1.24.0: trigger broadened from ``image_urls`` only to also catch
    # Skoda widget-only and Skoda pre-merge composite cases.
    entities = []
    for vin, vehicle in coordinator.vehicles.items():
        if _has_image_data(vehicle):
            new = _add_entities_for_vin(vin, vehicle)
            if new:
                entities.extend(new)
                added_vins.add(vin)
                _LOGGER.debug(
                    "Image entities created for %s (%d entities)",
                    mask_vin(vin), len(new),
                )
        else:
            _LOGGER.debug(
                "No render-image data for %s at setup — will retry on next coordinator update",
                mask_vin(vin),
            )

    if entities:
        async_add_entities(entities)
        if cache_local:
            _start_cache_download(hass, entry, coordinator)

    # Listener: create entities if any render-image data arrives on a
    # subsequent poll (v1.24.0 — same broadened trigger as setup).
    def _on_coordinator_update() -> None:
        new_entities = []
        for vin, vehicle in coordinator.vehicles.items():
            if vin in added_vins:
                continue
            if _has_image_data(vehicle):
                new = _add_entities_for_vin(vin, vehicle)
                if new:
                    new_entities.extend(new)
                    added_vins.add(vin)
                    _LOGGER.info(
                        "Image entities created for %s on coordinator update (%d entities)",
                        mask_vin(vin), len(new),
                    )
        if new_entities:
            async_add_entities(new_entities)
            if cache_local:
                _start_cache_download(hass, entry, coordinator)

    entry.async_on_unload(coordinator.async_add_listener(_on_coordinator_update))


def _start_cache_download(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: VagConnectCoordinator,
) -> None:
    """Download the local copies as a background task of this entry.

    #2304 - tied to the entry, so Home Assistant tracks the download and
    cancels it when the entry unloads, instead of leaving it running under a
    reloaded or removed entry.
    """
    entry.async_create_background_task(
        hass,
        _cache_all_images(hass, coordinator),
        f"{DOMAIN} render image cache {entry.entry_id}",
    )


async def _cache_all_images(
    hass: HomeAssistant,
    coordinator: VagConnectCoordinator,
) -> None:
    """Download and cache all render images locally (background task)."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession  # noqa: PLC0415
    session = async_get_clientsession(hass)

    for vin, vehicle in coordinator.vehicles.items():
        image_urls: dict[str, str] = vehicle.get("image_urls") or {}
        # Branch 1: Audi/VW catalog tags (best-known cache filenames).
        cached_keys: set[str] = set()
        for meta in RENDER_IMAGE_TYPES:
            url = image_urls.get(meta["media_type"])
            if not url:
                continue
            cached_keys.add(meta["media_type"])
            local = _local_path(hass, vin, meta["tag"])
            if await hass.async_add_executor_job(os.path.exists, local):
                continue  # Already cached
            try:
                async with session.get(url, timeout=None) as resp:
                    if resp.status == 200:
                        content = await resp.read()
                        await hass.async_add_executor_job(
                            _write_file, local, content
                        )
                        _LOGGER.debug(
                            "Cached %s → %s (%d KB)",
                            meta["tag"], local, len(content) // 1024,
                        )
            except Exception:  # noqa: BLE001
                pass  # Cache failure is non-critical
        # v1.24.0 — Branch 2: cache OLA viewPoints + Skoda mysmob
        # composites (anything in image_urls not covered by Branch 1).
        # Tag derived via the same _safe_slug used to build entity_suffix
        # so the local file aligns 1:1 with the entity attribute.
        for key, url in image_urls.items():
            if key in cached_keys or key in RENDER_TYPE_BY_MEDIA:
                continue
            if not isinstance(url, str) or not url.startswith("http"):
                continue
            tag = _safe_slug(key)
            local = _local_path(hass, vin, tag)
            if await hass.async_add_executor_job(os.path.exists, local):
                continue
            try:
                async with session.get(url, timeout=None) as resp:
                    if resp.status == 200:
                        content = await resp.read()
                        await hass.async_add_executor_job(
                            _write_file, local, content
                        )
                        _LOGGER.debug(
                            "Cached %s → %s (%d KB)",
                            tag, local, len(content) // 1024,
                        )
            except Exception:  # noqa: BLE001
                pass
        # v1.22.0 (Bundle 2 Phase B) — cache Skoda widget render too
        skoda_url = vehicle.get("render_url")
        if isinstance(skoda_url, str) and skoda_url.startswith("http"):
            local = _local_path(hass, vin, "widget")
            if not await hass.async_add_executor_job(os.path.exists, local):
                try:
                    async with session.get(skoda_url, timeout=None) as resp:
                        if resp.status == 200:
                            content = await resp.read()
                            await hass.async_add_executor_job(
                                _write_file, local, content
                            )
                            _LOGGER.debug(
                                "Cached Skoda widget render → %s (%d KB)",
                                local, len(content) // 1024,
                            )
                except Exception:  # noqa: BLE001
                    pass


def _write_file(path: str, content: bytes) -> None:
    """Write bytes to file (runs in executor)."""
    with open(path, "wb") as f:
        f.write(content)




# v2.23.3 — the fixed Audi/VW GraphQL render viewpoints ship a localised name
# under entity.image.<entity_suffix> in all 12 locales, so wire them to a
# translation_key. Without this they used view_description, a hardcoded GERMAN
# label ("Seitenprofil groß" …) that leaked German into every non-German HA.
# Dynamic OLA / mysmob viewpoints (open-ended, suffix derived at runtime) keep
# the label fallback.
_RENDER_TKEYS = frozenset({
    "render_side_lg", "render_angle_lg", "render_medium",
    "render_side_sm", "render_small", "render_icon", "render_angle_hd",
})

# The Audi/VW MediaService ships the SAME car render in 7 sizes/angles. Enabling
# all 7 buried the device page under seven near-identical car photos. Keep only
# the ⭐-recommended one (the large side profile, best for Lovelace) enabled by
# default; the other six are still created but disabled — a user who wants a
# specific size/angle for a dashboard enables it in one click. Existing setups
# keep whatever they already have (the registry enabled-state is sticky); this
# only tidies NEW vehicles. Brand-native viewpoints (CUPRA/SEAT OLA, Škoda) and
# the single Škoda widget render are the only render(s) those brands have, so
# they stay enabled.
_DEFAULT_ENABLED_RENDERS = frozenset({"render_side_lg"})


class VagRenderImageEntity(VagConnectEntity, ImageEntity):
    """One render image entity for a single MediaType + vehicle combination.

    Attributes expose all metadata for Lovelace use:
      - source_url: the original public URL from mediaservice
      - local_path: /local/vehicles/{hash}_{tag}.png (usable in picture-entity);
        only present when the opt-in local copy is on (#2293), else
        local_cached is False
      - tag, media_type, view_description, recommended_use, file_size_approx
      - vehicle_name, vin, media_short_name, media_long_name
    """

    _attr_content_type = "image/png"
    # #2293 - opt-in local copy; set from the option at setup, off otherwise.
    _cache_local: bool = False

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: VagConnectCoordinator,
        vin: str,
        meta: dict[str, str],
        initial_url: str,
        cache_local: bool = False,
    ) -> None:
        VagConnectEntity.__init__(self, coordinator, vin, meta["entity_suffix"])
        ImageEntity.__init__(self, hass, verify_ssl=True)
        self._meta = meta
        self._cache_local = cache_local
        _suffix = meta["entity_suffix"]
        if _suffix in _RENDER_TKEYS:
            self._attr_translation_key = _suffix
            # Only the ⭐-recommended catalog render is on by default; the other
            # six sizes/angles are created but disabled to keep the device page
            # clean (see _DEFAULT_ENABLED_RENDERS).
            self._attr_entity_registry_enabled_default = (
                _suffix in _DEFAULT_ENABLED_RENDERS
            )
        else:
            # Open-ended OLA/mysmob viewpoint — keep the backend label.
            self._attr_name = self._label_for(meta)
        self._attr_image_url = initial_url
        self._attr_image_last_updated = datetime.now(tz=timezone.utc)

    @staticmethod
    def _label_for(meta: dict[str, str]) -> str:
        """Human-readable name, e.g. 'Seitenprofil groß'."""
        return meta["view_description"]

    @property
    def image_url(self) -> str | None:
        """Return current URL — refreshes if vehicle config changed."""
        vehicle = self._vehicle
        image_urls: dict[str, str] = vehicle.get("image_urls") or {}
        fresh = image_urls.get(self._meta["media_type"])
        if fresh and fresh != self._attr_image_url:
            self._attr_image_url = fresh
            self._attr_image_last_updated = datetime.now(tz=timezone.utc)
            self._cached_image = None  # type: ignore[assignment]
            if self._cache_local:
                # Delete stale local cache so it gets re-downloaded
                local = _local_path(self.hass, self._vin, self._meta["tag"])
                try:
                    if os.path.exists(local):
                        os.remove(local)
                except OSError:
                    pass
        return self._attr_image_url if isinstance(self._attr_image_url, str) else None

    def _platform_attributes(self) -> dict:
        """Full metadata for Lovelace and automations."""
        vehicle = self._vehicle
        image_urls: dict[str, str] = vehicle.get("image_urls") or {}
        url = image_urls.get(self._meta["media_type"])

        attrs: dict = {
            "media_type":       self._meta["media_type"],
            "tag":              self._meta["tag"],
            "view_description": self._meta["view_description"],
            "recommended_use":  self._meta["recommended_use"],
            "file_size_approx": self._meta["file_size_approx"],
            "source_url":       url,
            "local_cached":     False,
            "vin":              self._vin,
        }
        if self._cache_local:
            # Only with the opt-in copy (#2293); otherwise no URL is published
            # for a file that is never written.
            local_abs = _local_path(self.hass, self._vin, self._meta["tag"])
            attrs["local_path"] = _local_url(self._vin, self._meta["tag"])
            attrs["local_cached"] = os.path.exists(local_abs)

        # Media names from GraphQL
        if vehicle.get("media_short_name"):
            attrs["vehicle_short_name"] = vehicle["media_short_name"]
        if vehicle.get("media_long_name"):
            attrs["vehicle_long_name"] = vehicle["media_long_name"]
        if vehicle.get("media_exterior_color"):
            attrs["exterior_color"] = vehicle["media_exterior_color"]

        return attrs


class VagSkodaWidgetImageEntity(VagConnectEntity, ImageEntity):
    """v1.22.0 (Bundle 2 Phase B) — Skoda widget render image.

    Single ImageEntity per Skoda VIN, populated from
    ``data["render_url"]`` (which v1.20.0 widget endpoint set from
    ``vehicle.renderUrl`` per myskoda PR #557).

    Differences vs ``VagRenderImageEntity``:
    - Skoda exposes ONE render URL (not 7 MediaType variants like
      Audi/VW GraphQL)
    - URL refresh check uses ``data["render_url"]`` instead of
      ``image_urls`` dict lookup
    - Cached locally as ``{hash_vin(vin)}_widget.png`` (single file per VIN)
    """

    _attr_content_type = "image/png"
    # #2293 - opt-in local copy; set from the option at setup, off otherwise.
    _cache_local: bool = False
    _SKODA_TAG = "widget"

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: VagConnectCoordinator,
        vin: str,
        initial_url: str,
        cache_local: bool = False,
    ) -> None:
        VagConnectEntity.__init__(self, coordinator, vin, "render_widget")
        ImageEntity.__init__(self, hass, verify_ssl=True)
        self._cache_local = cache_local
        # v2.23.2 — localise via translation_key instead of the hardcoded
        # English "Vehicle Render" (which leaked into every non-English HA).
        self._attr_translation_key = "vehicle_render"
        self._attr_image_url = initial_url
        self._attr_image_last_updated = datetime.now(tz=timezone.utc)

    @property
    def image_url(self) -> str | None:
        """Return current URL — refreshes if widget endpoint published
        a new renderUrl (e.g. user changed paint via app)."""
        vehicle = self._vehicle
        fresh = vehicle.get("render_url")
        if (
            isinstance(fresh, str)
            and fresh.startswith("http")
            and fresh != self._attr_image_url
        ):
            self._attr_image_url = fresh
            self._attr_image_last_updated = datetime.now(tz=timezone.utc)
            self._cached_image = None  # type: ignore[assignment]
            if self._cache_local:
                local = _local_path(self.hass, self._vin, self._SKODA_TAG)
                try:
                    if os.path.exists(local):
                        os.remove(local)
                except OSError:
                    pass
        return (
            self._attr_image_url
            if isinstance(self._attr_image_url, str)
            else None
        )

    def _platform_attributes(self) -> dict:
        """Skoda widget metadata for Lovelace use."""
        vehicle = self._vehicle
        url = vehicle.get("render_url")
        attrs: dict = {
            "tag":              self._SKODA_TAG,
            "view_description": "Skoda widget render",
            "source":           "myskoda widget endpoint (v1.20.0)",
            "source_url":       url,
            "local_cached":     False,
            "vin":              self._vin,
        }
        if self._cache_local:
            local_abs = _local_path(self.hass, self._vin, self._SKODA_TAG)
            attrs["local_path"] = _local_url(self._vin, self._SKODA_TAG)
            attrs["local_cached"] = os.path.exists(local_abs)
        if vehicle.get("license_plate"):
            attrs["license_plate"] = vehicle["license_plate"]
        if vehicle.get("model"):
            attrs["model"] = vehicle["model"]
        return attrs
