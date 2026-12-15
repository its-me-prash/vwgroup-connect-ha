# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Base entity class for all VW Group Connect entities."""

from __future__ import annotations
import logging
import time
from datetime import datetime, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .cariad.api.graphql import VehicleImageFetcher
from .cariad.vehicle_cache import CARRIED_NEVER_TOO_LONG, carried_too_long
from .const import (
    COMPANION_NAME_TAG,
    COMPANION_NAV_MAX_AGE_S,
    DOMAIN,
    is_companion_entry_data,
    vehicle_unique_id,
)
from .coordinator import VagConnectCoordinator

_LOGGER = logging.getLogger(__name__)

# Added in Home Assistant 2025.x, so the hacs.json floor 2026.6.0 has it; on an
# older core the lookup gives None, and there no state can match it.
_UNLOAD_IN_PROGRESS = getattr(ConfigEntryState, "UNLOAD_IN_PROGRESS", None)


# #1316 — brands whose slug title-cases badly (underscores / mixed case). This
# display override keeps the device page + entity names clean; every other brand
# falls back to ``brand.title()`` unchanged, so no existing device is renamed.
_BRAND_DISPLAY: dict[str, str] = {
    "volkswagen_commercial": "Volkswagen Commercial Vehicles",
}


def _brand_display(brand: str) -> str:
    """Human-readable brand label for the HA device (manufacturer + name).

    HA registry ``manufacturer``/``name`` are plain strings (not translatable),
    so this is one canonical English label — consistent with ``const.BRANDS``."""
    return _BRAND_DISPLAY.get((brand or "").lower()) or brand.title()


def _device_name(vehicle: dict, brand: str) -> str:
    """Return "{Brand} {Model}" or "{Brand} {VIN[-6:]}" as device name."""
    label = _brand_display(brand)
    model = (vehicle.get("model") or "").strip()
    if model and model.lower() not in ("vag vehicle", "unknown", ""):
        # CARIAD often returns the model with a redundant leading brand
        # ("Audi A4 Avant …"); ``label`` is already the brand, so strip that
        # prefix to avoid a doubled "Audi Audi A4 Avant …". Mirrors the model
        # handling in ``device_info`` (checks the display label and the raw
        # brand key, since the long name carries the display form "Audi").
        for prefix in (label, brand):
            if prefix and model.lower().startswith(prefix.lower() + " "):
                model = model[len(prefix) + 1:].strip()
                break
        return f"{label} {model}" if model else label
    vin = vehicle.get("vin", "")
    return f"{label} {vin[-6:]}" if vin else label


# Connection-status diagnostics that must stay AVAILABLE even when the vehicle
# poll is failing — otherwise the user is blinded to WHY the car went
# unavailable exactly when they need to read it (the whole car went dark, so did
# the "last reported", "data source", error-reporter and connectivity entities).
# Keyed by entity_description.key; custom classes set ``_stay_available_on_poll_failure``.
#
# #2209 — the EU Data Act portal's own feed diagnostics belong here too. A poll
# whose file list holds only ``_no_content_found`` placeholders counts as a
# failed poll, so after the tolerance and the stale-cache window "Portal feed
# health" and the no-data counters went dark with everything else, at the one
# moment they explain why. Only the portal sets their values; on a car read over
# another channel they hold none, so there they read "unknown" during a failed
# poll exactly as they do on a good one.
_CONNECTION_STATUS_KEYS = frozenset({
    "last_updated_at",
    "last_seen_at",
    "data_source_channel",
    "error_reporter_count",
    "connection_active",
    "portal_health",
    "minutes_since_last_snapshot",
    "last_snapshot_at",
    "last_dataset_created_at",
    "newer_empty_portal_files",
    "last_no_data_at",
    "no_data_count",
})


class VagConnectEntity(CoordinatorEntity[VagConnectCoordinator]):
    """Base entity shared by all VW Group Connect platforms.

    Parallel updates: the coordinator's background poll loop owns all API
    calls, so entity updates need no throttling. HA reads that from a
    MODULE-level ``PARALLEL_UPDATES = 0`` in each platform file (an entity
    attribute is a no-op), so it is declared there, not here.

    available: per-VIN — entity is unavailable when its vehicle's last poll
    failed, even if other vehicles in the same account succeeded.

    v1.9.1 (Capability-Filter Phase 2, #56) — command-bound entities can
    set ``_command_id`` on subclass init. When set, the ``available``
    property additionally consults
    ``coordinator.is_command_known_unsupported(vin, command)`` and returns
    ``False`` once the backend has explicitly rejected the command (missing
    capability, subscription expired, not entitled). Entities without a
    command (sensors, binary sensors) leave ``_command_id`` as ``None``
    and behave exactly as before.
    """

    _attr_has_entity_name = True
    # v1.9.1 — set on subclasses that map 1:1 to a coordinator command.
    # ``None`` means "not a command-bound entity, never use Phase-2 gating".
    _command_id: str | None = None

    def __init__(
        self,
        coordinator: VagConnectCoordinator,
        vin: str,
        key: str,
    ) -> None:
        """Initialise entity."""
        super().__init__(coordinator)
        self._vin = vin
        self._key = key

        entry = getattr(coordinator, "entry", None)
        self._companion_entry = is_companion_entry_data(getattr(entry, "data", None))
        self._attr_unique_id = vehicle_unique_id(
            vin, key, companion=self._companion_entry
        )

    @property
    def suggested_object_id(self) -> str | None:
        # A companion entry and a cloud entry can read the same car, each on
        # its own device: tag the entity ids HA derives for the companion's new
        # entities (sensor.tiguan_adb_battery_level), not their names.
        object_id = super().suggested_object_id
        if getattr(self, "_companion_entry", False) and object_id:
            return f"{COMPANION_NAME_TAG} {object_id}"
        return object_id

    @property
    def _vehicle(self) -> dict[str, Any]:
        """Current vehicle data dict."""
        data: dict[str, Any] = self.coordinator.data or {}
        result: dict[str, Any] = data.get(self._vin, {})
        return result

    @property
    def available(self) -> bool:
        """Per-VIN availability — falls back to coordinator default if unknown.

        Reflects the success of the last per-vehicle poll, so that a single
        failing vehicle does not affect entities for other vehicles in the
        same account.

        v1.9.1 (Capability-Filter Phase 2): for command-bound entities,
        also returns False if the coordinator's ``FeatureState`` records a
        definitive "command not supported" outcome from a previous attempt.

        Connection-status diagnostics (``_CONNECTION_STATUS_KEYS`` / classes that
        set ``_stay_available_on_poll_failure``) stay available regardless of the
        poll outcome, so a car going unreachable doesn't also hide the very
        entities that explain why.
        """
        desc = getattr(self, "entity_description", None)
        if getattr(self, "_stay_available_on_poll_failure", False) or (
            desc is not None and getattr(desc, "key", "") in _CONNECTION_STATUS_KEYS
        ):
            return True
        if not super().available:
            # Connector-level failure (``last_update_success``). That is a
            # statement about the poll, not about this car: a single-vehicle
            # account hits it on any transient 5xx or timeout, and every
            # account hits it during a backend-wide outage. Returning here
            # made the coordinator's own two-stage tolerance unreachable for
            # exactly those cases, even though the poll-failure path promises
            # it (coordinator.py, "is_vehicle_available still tolerates this").
            # Fall through to that policy, but only when we actually hold a
            # last-known-good snapshot for this VIN, so a car that has never
            # polled successfully still reports unavailable as before.
            last_good = (
                getattr(self.coordinator, "vehicle_last_good_at", {}) or {}
            ).get(self._vin)
            if last_good is None:
                return False
        if not self.coordinator.is_vehicle_available(self._vin):
            return False
        read_at = self._companion_read_at
        if read_at is not None and time.time() - read_at >= COMPANION_NAV_MAX_AGE_S:
            return False
        if self._command_id is not None:
            try:
                if self.coordinator.is_command_known_unsupported(
                    self._vin, self._command_id
                ):
                    return False
            except Exception:  # noqa: BLE001
                # Bookkeeping must never affect availability negatively
                pass
        return True

    # v1.25.0 PR-F: brand-aware "Open in App" deep-links for the
    # ``configuration_url`` button on the device page.
    _BRAND_PORTAL: dict[str, str] = {
        # #1001 — three of these had gone 404 (brands reorganise their sites).
        # Every entry below was checked to answer 200 on 2026-08-01; prefer a
        # durable section landing page over a deep link that gets renamed.
        "audi":          "https://my.audi.com/",
        "volkswagen":    "https://www.volkswagen.de/de/besitzer-und-nutzer.html",
        "volkswagen_commercial": "https://www.volkswagen-nutzfahrzeuge.de/",  # #1316
        "skoda":         "https://www.skoda-auto.com/",
        "seat":          "https://www.seat.com/owners",
        "cupra":         "https://www.cupraofficial.com/services/mycupra.html",
        "porsche":       "https://my.porsche.com/",
        "volkswagen_na": "https://www.vw.com/myvw/",
    }

    @property
    def device_info(self) -> DeviceInfo:
        """Return HA DeviceInfo keyed by VIN.

        v1.25.0 PR-F changes:
        - Added ``configuration_url`` (brand-aware) → "Open in App" button
        - Added ``suggested_area="Garage"`` → auto-Area on first setup
        - Removed broken ``info["entity_picture"]`` no-op (Audit Agent E)
        - Vehicle-render is exposed via ``entity_picture`` property below,
          which is the actual mechanism HA reads for entity-detail pictures
          AND the source for device-default-picture when this entity becomes
          the device's "primary" entity (Lovelace heuristic).
        """
        vehicle = self._vehicle
        brand = self.coordinator.entry.data.get("brand", "vag")
        name = _device_name(vehicle, brand)

        # v2.0.0 (Big-Bang): Re-introduce ``configuration_url`` (brand-aware
        # "Open in App" button on device page) + ``suggested_area="Garage"``
        # (auto-Area on first setup). These were reverted in v1.26.1 along
        # with manifest ``quality_scale: platinum`` after a user reported
        # "Nicht geladen". v1.26.2 root-cause analysis confirmed the actual
        # culprit was ``hacs.json`` ``zip_release: true``, NOT these
        # DeviceInfo fields. Verified safe under HA 2026.x core via CI
        # Hassfest + HACS Validation since v1.27.0.
        # v2.18.2 — device model string. CARIAD often returns the model with a
        # redundant leading brand ("Audi S6 Avant …") while ``manufacturer`` is
        # already the brand, so strip that prefix, then append the model year →
        # "S6 Avant TDI quattro tiptronic (2021)". Year is null-guarded (a missing
        # year must NOT render "(None)"). ``serial_number`` stays the VIN.
        _model_raw = (vehicle.get("model") or "").strip()
        if _model_raw and _model_raw.lower().startswith(brand.lower() + " "):
            _model_raw = _model_raw[len(brand) + 1:].strip()
        _year = vehicle.get("model_year")
        if _model_raw:
            _model_str = f"{_model_raw} ({_year})" if _year else _model_raw
        else:
            # No model name available (e.g. a VW-EU portal-only car, whose feed
            # carries no model field at all) — fall back to a clean brand label
            # rather than the generic "VAG Vehicle".
            _brand_label = (
                brand.replace("_", " ").title() if brand and brand != "vag"
                else "VAG Vehicle"
            )
            # #1229 — never render the bare brand alone when we at least know the
            # model year; qualify it ("Audi (2024)") so the device page is more
            # specific than "Audi" even while the richer model name is missing.
            _model_str = f"{_brand_label} ({_year})" if _year else _brand_label

        return DeviceInfo(
            identifiers={(DOMAIN, self._vin)},
            name=name,
            model=_model_str,
            # Prefer an explicit manufacturer the reader resolved (e.g. acpp maps
            # brandCode "A" → "Audi"); else the display label for the config brand
            # (#1316: "Volkswagen Commercial Vehicles", not "Volkswagen_Commercial";
            # unmapped brands stay title-cased as before).
            manufacturer=vehicle.get("manufacturer") or _brand_display(brand),
            serial_number=self._vin,
            hw_version=(str(_year) if _year else None),
            sw_version=vehicle.get("firmware_version"),
            configuration_url=self._BRAND_PORTAL.get(brand.lower()),
            suggested_area="Garage",
        )

    # #1229 (Ra72xx) — the vehicle render is exposed as its own Image entity
    # (image.py) and, for the entities that opt in below, as the device/map
    # picture. Previously EVERY entity returned it, which replaced the icon of
    # all 100+ sensors in dashboards (mushroom/glance) with the car photo — noisy
    # and unwanted. Now only entities that set ``_show_vehicle_picture = True``
    # (the device tracker, so the device page + map marker keep the car photo)
    # carry it; every other entity falls back to its own icon.
    _show_vehicle_picture: bool = False

    @property
    def entity_picture(self) -> str | None:
        """Vehicle render as entity picture, only for opt-in entities.

        Returns None for regular entities so HA uses their icon; the dedicated
        Image entity (image.py) is the way to display the render on a dashboard.
        """
        if not self._show_vehicle_picture:
            return None
        vehicle = self._vehicle
        image_urls: dict = vehicle.get("image_urls") or {}
        return VehicleImageFetcher.best_url(image_urls) if image_urls else None

    @property
    def _companion_read_at(self) -> float | None:
        """Oldest nav read backing this entity, only on the companion channel."""
        if not getattr(self.coordinator, "is_companion", lambda: False)():
            return None
        desc = getattr(self, "entity_description", None)
        key = str(getattr(desc, "data_key", None) or getattr(self, "_field", None)
                  or getattr(self, "_key", "") or "")
        keys = {
            "position": ("latitude", "longitude"),
            "climate": ("climatisation_active",),
            "charging_switch": ("is_charging",),
            "climatisation_switch": ("climatisation_active",),
            "auto_unlock_plug_switch": ("auto_unlock_when_charged",),
            "window_heating_switch": ("window_heating_front",),
        }.get(key, (key.removesuffix("_set").replace("_switch", "_enabled"),))
        stamps = self._vehicle.get("companion_nav_read_at") or {}
        times = [stamps[k] for k in keys if k in stamps]
        return min(times) if times else None

    @property
    def _field_source(self) -> str | None:
        """Which read channel produced THIS entity's value.

        v2.18.0 (B1) — a car can be read over several channels at once and no
        channel is complete, so on a Golf GTE the fuel level and the SoC
        legitimately come from different places. ``source_channel`` only says
        which channels fed the car; the per-field map says which one produced
        this particular reading. ``None`` when the field carries no value or
        the entity isn't backed by a data_key.

        ``entity_description`` is read defensively because not every entity has
        one: HA's ``Entity`` does not define it at class level, and our image
        entities never assign it. This used to reach straight through it, which
        was survivable only while the platform overrides shadowed this property
        away — the moment the base actually ran for every entity, it became an
        AttributeError on the image platform. The existing widget-image test
        caught exactly that.
        """
        desc = getattr(self, "entity_description", None)
        key = getattr(desc, "data_key", None) if desc is not None else None
        if not key:
            return None
        sources = self._vehicle.get("field_sources")
        if not isinstance(sources, dict):
            return None
        source = sources.get(key)
        return source if isinstance(source, str) else None

    def _eu_da_freshness_attributes(self) -> dict[str, Any]:
        """v4.7.11 (#465/#529/#1218 parity ADOPT) — per-value freshness for an
        entity whose value THIS poll came from the EU Data Act portal or a held
        push source, or is a stamped volkswagen.de value.

        Portal readers expose per-value freshness; ours names it per entity. Only
        for EU-DA-sourced values (``field_sources[data_key] == "eu_data_act"``),
        for values of a held push source (``_HELD_PUSH_SOURCES``): that
        class is an event snapshot that can be days old and carries a real
        capture time in ``field_captured_ts``, so it is not a live read either;
        and for stamped volkswagen.de values (last paragraph). Every other
        channel is a live read and the poll time is already the capture time.
        Adds ``data_captured_at`` (ISO, only when a genuine
        per-point timestamp survived onto this field), ``freshness_source``
        ("point" when it did, else "dataset") and ``ambiguous_reading`` (True
        only when the source shipped disagreeing candidates under one capture
        time). Deliberately NO age_minutes or dataset filename: both change
        every poll and would bloat the recorder.

        What "dataset" actually says, because it is narrower than it sounds and
        this comment claimed something else until now: it is the else-branch
        below, so it means only that no per-point stamp was RECORDED for this
        attribute. Recording is opt-in per call site in the mapper
        (``record_as``), and few attributes ask for it — so a portal-fed value
        reports "dataset" even when its own leaf did carry a genuine timestamp,
        which is the case for the closure and lock sensors #1950 is about. It
        is NOT a statement that the value inherited a dataset-level floor, and
        it carries no age at all: no timestamp attribute is added on that
        branch, so it implies no duration either. The portal's 15-minute figure
        is its PUBLISH cadence, and even that holds only while the car keeps
        having wake events (see ``_data_act_scraper``) — a parked car's export
        repeats, and #1688 had the car's own capture field frozen five days
        behind the data points beside it.

        #1950 (@Adcad1970) — this lived on ``VagConnectSensor`` until now, so
        only numeric sensors carried it. His point: the closure and lock binary
        sensors (doors, locks, windows, boot, bonnet) carried no capture time at
        all, which is exactly where "as of when?" is worth asking — a door state
        from hours ago looks identical to a fresh one. It is the same question
        and the same answer for every platform, so it belongs here, once, rather
        than copied per platform. The gate does the limiting by itself: a
        description without a ``data_key``, a value from a channel not named
        above, or a volkswagen.de value without a stamp, gets nothing. That is why no platform had to be touched to gain it.

        The volkswagen.de channel is the exception to "every other channel is a
        live read". Its status bodies are the car's last upload: a parked car
        answers every poll with the same values and the same
        ``carCapturedTimestamp``, so a battery level read a minute ago can have
        been measured hours earlier. Its mappers record that stamp per value
        (``_stamp_captured``), and such a value shows ``data_captured_at`` and
        ``freshness_source: point`` like a portal value. A vw.de value without
        a stamp gets nothing, as before: it has no "dataset" to fall back to.
        """
        desc = getattr(self, "entity_description", None)
        data_key = (getattr(desc, "data_key", "") if desc is not None else "") or ""
        from .cariad._channel_merge import is_held_source  # noqa: PLC0415

        source = self._field_source
        stamped_live = source == "website_authproxy"
        if not data_key or (
            source != "eu_data_act" and not is_held_source(source)
            and not stamped_live
        ):
            return {}
        attrs: dict[str, Any] = {}
        captured = self._vehicle.get("field_captured_ts")
        iso = captured.get(data_key) if isinstance(captured, dict) else None
        if stamped_live and not (isinstance(iso, str) and iso):
            return {}
        # #2096 — a stamp borrowed from a neighbouring capture entry of the export
        # moves with the list order: it stays in the snapshot for the readers that
        # compare ages, but is not shown as THIS value's capture time.
        borrowed = self._vehicle.get("field_captured_inherited")
        if isinstance(borrowed, dict) and borrowed.get(data_key) is True:
            iso = None
        if isinstance(iso, str) and iso:
            attrs["data_captured_at"] = iso
            attrs["freshness_source"] = "point"
        else:
            attrs["freshness_source"] = "dataset"
        ambiguous = self._vehicle.get("ambiguous_fields")
        if isinstance(ambiguous, dict) and isinstance(ambiguous.get(data_key), str):
            attrs["ambiguous_reading"] = True
        return attrs

    def _carried_attributes(self) -> dict[str, Any]:
        """#1917 — mark a value the last poll did not deliver but we still show.

        ``carried_since`` is the time of the poll in which the value started
        being carried (``field_carried_since``, set by ``reconcile``); it stays
        the same until a fresh value arrives, so it does not bloat the recorder.
        ``freshness_source`` reads "carried" then. The value itself is untouched.
        """
        desc = getattr(self, "entity_description", None)
        data_key = (getattr(desc, "data_key", "") if desc is not None else "") or ""
        carried = self._vehicle.get("field_carried_since")
        if not data_key or not isinstance(carried, dict):
            return {}
        since = carried.get(data_key)
        if not isinstance(since, str) or not since:
            return {}
        attrs: dict[str, Any] = {"freshness_source": "carried", "carried_since": since}
        # #1917 — carried_stale: kept for at least as long as "Data stale
        # after (hours)", the same figure the Data stale sensor uses. The
        # value itself stays as it is. Not set for the fields that do not
        # change on their own, and not without a usable threshold.
        threshold = self._carried_threshold_s()
        if threshold is not None and data_key not in CARRIED_NEVER_TOO_LONG:
            attrs["carried_stale"] = data_key in carried_too_long(
                self._vehicle, threshold
            )
        return attrs

    def _carried_threshold_s(self) -> int | None:
        """#1917 — the coordinator's stale threshold in seconds, or None."""
        getter = getattr(self.coordinator, "_stale_threshold_s", None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception:  # noqa: BLE001
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    def _platform_attributes(self) -> dict[str, Any] | None:
        """Per-platform attributes, merged into ``extra_state_attributes``.

        Platforms override THIS, not ``extra_state_attributes``. That is the
        whole point of it existing — see the note there.
        """
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Surface ``image_url`` + the reading's ``source``, plus the
        platform's own attributes from ``_platform_attributes``.

        v1.25.0 PR-F (Audit Agent E #5 win): Cards like Ultra-Vehicle-Card,
        vehicle-info-card, mushroom-template-card consume an ``image_url``
        attribute to render the car photo next to the entity. By centrally
        adding it here, every entity (sensor, binary_sensor, switch, etc.)
        becomes a valid source for those cards.

        v2.18.0 (B1) — ``source`` names the read channel this value came from,
        so "where is this number from" is answerable per entity instead of only
        per car, and templates/automations can key on it.

        v2.18.0 — this used to say "subclasses can override + call
        ``super().extra_state_attributes`` to merge in their own attributes",
        and not one of the seven subclasses that override it ever did. Python
        does not warn about that: the subclass property simply wins the MRO and
        the base never runs. So sensors, binary_sensors, device_tracker and the
        image entities — which is to say nearly every entity we create — got
        neither ``image_url`` nor ``source``. ``image_url`` had been dead that
        way since v1.25.0, under a docstring claiming the opposite, and
        ``source`` was born dead in this very release.

        Hence the inversion: the base owns the property and calls a hook.
        A platform can no longer shadow the shared attributes by forgetting to
        call ``super()``, because there is nothing left to forget.
        """
        attrs: dict[str, Any] = {}

        image_urls: dict = self._vehicle.get("image_urls") or {}
        if image_urls:
            url = VehicleImageFetcher.best_url(image_urls)
            if url:
                attrs["image_url"] = url

        source = self._field_source
        if source:
            # friendly channel name ("Car-Net"), not the raw token ("mbb").
            # _field_source stays the raw token for internal keying.
            from ._channel_labels import channel_display_name  # noqa: PLC0415
            attrs["source"] = channel_display_name(source)

        read_at = self._companion_read_at
        if read_at is not None:
            attrs["companion_read_at"] = datetime.fromtimestamp(read_at, tz=timezone.utc).isoformat()

        fresh = self._eu_da_freshness_attributes()
        if fresh:
            attrs.update(fresh)

        carried = self._carried_attributes()
        if carried:
            attrs.update(carried)

        own = self._platform_attributes()
        if own:
            attrs.update(own)

        return attrs or None


# v1.25.0 PR-C — Listener-Pattern helper. Adopts the volkswagencarnet
# PR #943 pattern (open as of audit 2026-05-08): platforms register
# a coordinator listener so vehicles that wake LATER (was asleep at
# HA startup) get their entities spawned mid-session, instead of
# users having to restart HA after the car wakes.
#
# Usage in a platform's `async_setup_entry`:
#
#     from .entity_base import register_dynamic_spawner
#
#     def _build_for_vin(vin, vehicle):
#         entities = []
#         for desc in MY_DESCRIPTIONS:
#             if desc.condition(vehicle):
#                 entities.append(MyEntity(coordinator, vin, desc))
#         return entities
#
#     register_dynamic_spawner(entry, coordinator, async_add_entities,
#                              _build_for_vin)
#
# Idempotent: each VIN is spawned exactly once. Safe to call without
# any vehicles in coordinator.vehicles yet (initial setup before first
# poll).
def register_dynamic_spawner(
    entry: Any,
    coordinator: VagConnectCoordinator,
    async_add_entities: Any,
    build_for_vin: Any,
) -> None:
    """Register a coordinator listener that spawns entities for new VINs.

    ``build_for_vin(vin: str, vehicle: dict) -> list[Entity]``
        Called once per VIN that hasn't been spawned yet. Return the
        list of entities to add for that VIN. Return an empty list if
        the vehicle isn't yet ready (no data) — listener will retry on
        next coordinator update.

    The set of "already-spawned" ENTITIES is tracked by unique_id in a closure,
    and the build is re-evaluated on every coordinator update — so an entity
    whose data only appears on a later poll (e.g. a sensor gated on data-present)
    still spawns the moment its value arrives, while entities already added are
    never duplicated. Initial pass runs synchronously so already-present entities
    spawn immediately instead of waiting for the first refresh.

    v2.15.0b3 — switched from per-VIN to per-unique_id tracking to support the
    "hide entities without data" gating, where build_for_vin may legitimately
    return a growing set for a VIN across polls as fields populate.
    """
    added: set[str] = set()

    def _spawn() -> None:
        # The entry's listeners outlive its unload, so data pushed meanwhile
        # must not add entities to the platform HA has just cleared.
        if entry.state is _UNLOAD_IN_PROGRESS:
            return
        new_entities: list[Any] = []
        for vin, vehicle in coordinator.vehicles.items():
            for ent in build_for_vin(vin, vehicle):
                uid = getattr(ent, "unique_id", None) or getattr(
                    ent, "_attr_unique_id", None
                )
                if not uid or uid in added:
                    continue
                new_entities.append(ent)
                added.add(uid)
        if new_entities:
            async_add_entities(new_entities)

    # Initial pass — vehicles already in coordinator data spawn immediately
    _spawn()
    # Listener pass — new vehicles or wake-ups spawn on the next poll
    entry.async_on_unload(coordinator.async_add_listener(_spawn))


#: #2122 — per platform, the controls earlier versions created for a client that
#: only inherited the command's base-class placeholder, or had no such method at
#: all: (entity key, command the control sends).
UNSENDABLE_CONTROLS: dict[str, tuple[tuple[str, str], ...]] = {
    "select": (("charge_mode_select", "command_set_charge_mode"),),
    "number": (
        ("min_soc", "command_set_min_soc"),
        ("battery_care_target", "command_set_battery_care_target"),
    ),
    "switch": (("battery_care_switch", "command_set_battery_care"),),
}


def drop_unsendable_controls(
    hass: Any, coordinator: VagConnectCoordinator, platform: str, vin: str,
) -> None:
    """#2122 — remove this entry's registry entries for controls it cannot send.

    Spawning no longer creates these controls, but the spawner never removes an
    entity, so one an earlier version created would stay behind as "no longer
    provided". Only the client decides here (``command_method_available`` is
    False), never the capability document, which can arrive late or carry a
    transient status. Scoped to this config entry: a second entry for the same
    car (e.g. Škoda next to the official Škoda API) shares the unique ids.
    """
    missing = [
        key for key, command in UNSENDABLE_CONTROLS.get(platform, ())
        if coordinator.command_method_available(command) is False
    ]
    if not missing:
        return
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    entry = getattr(coordinator, "entry", None)
    entry_id = getattr(entry, "entry_id", None)
    companion = is_companion_entry_data(getattr(entry, "data", None))
    registry = er.async_get(hass)
    for key in missing:
        entity_id = registry.async_get_entity_id(
            platform, DOMAIN, vehicle_unique_id(vin, key, companion=companion)
        )
        if entity_id is None:
            continue
        reg_entry = registry.async_get(entity_id)
        if reg_entry is None or reg_entry.config_entry_id != entry_id:
            continue
        _LOGGER.info(
            "VW Group Connect: removing %s, this vehicle's client cannot send "
            "its command (%s)", entity_id, dict(UNSENDABLE_CONTROLS[platform])[key],
        )
        registry.async_remove(entity_id)
