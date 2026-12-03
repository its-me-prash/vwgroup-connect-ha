# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Device tracker (GPS) for VW Group Connect.

v1.25.0 PR-C upgrades (per Audit Agent F findings):
- Dynamic listener so trackers spawn for vehicles that wake later
  (was: static setup-time filter — sleeping vehicles got no tracker
  until next full HA restart)
- Defensive (0, 0) lat/lon guard — some backends ship literal zeros
  instead of None for "no fix yet", which placed the car off the
  African coast
- Richer ``extra_state_attributes`` for Map-tooltip — parking_address,
  parking_city, last_seen_at, vehicle_state surface in Lovelace
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .cariad._util import json_safe_dict, mask_vin
from .const import CONF_STRATEGY, CONF_SUPPLEMENTARY_AUTHPROXY
from .coordinator import VagConnectCoordinator
from .entity_base import VagConnectEntity


# b13 — platinum parallel-updates rule: the coordinator's background poll
# loop owns every API request, so entity updates need no throttling. HA reads
# this MODULE-level constant (an entity attr is a no-op).
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up GPS device-tracker entities — one per vehicle that has GPS data.

    v1.25.0 PR-C: dynamic listener pattern (mirrors image.py since v1.24.0).
    Vehicles asleep at HA startup (no GPS in coordinator data yet) get
    their tracker spawned the moment GPS data appears in a subsequent
    coordinator update.
    """
    coordinator: VagConnectCoordinator = entry.runtime_data
    added: set[str] = set()
    # #984 — GPS can come solely from the vw.de supplementary channel. When its
    # SSO expires the coordinator stops reporting coordinates, so a tracker gated
    # purely on live GPS would never spawn again (and an already-registered one
    # gets orphaned and eventually purged by HA, breaking maps/automations). If
    # that channel is configured we spawn the tracker regardless: it just reads
    # unavailable until a position returns after re-login, instead of vanishing.
    #
    # acpp (Audi plug&play OBD dongle, strategy "audi_acpp") has the SAME
    # intermittency: the dongle only uploads a GPS fix from its last PARKED
    # snapshot, so coordinates come and go between drives. Without an
    # unconditional spawn the tracker never appears when the car is mid-drive at
    # setup, and a registered one gets purged during a gap — so the car's location
    # was never reliably bound to a tracker entity. Spawn it unconditionally for
    # acpp too (reads unavailable between fixes rather than never binding).
    supplementary_gps = bool(entry.data.get(CONF_SUPPLEMENTARY_AUTHPROXY)) or (
        str(entry.data.get(CONF_STRATEGY, "")) == "audi_acpp"
    )

    def _has_gps(vehicle: dict) -> bool:
        lat = vehicle.get("latitude")
        lon = vehicle.get("longitude")
        # Defensive: explicit None check + (0, 0) guard. Some backends
        # ship literal zeros for "no fix yet" — without this guard, the
        # car appears off the African coast in HA's map.
        if lat is None or lon is None:
            return False
        if lat == 0 and lon == 0:
            return False
        return True

    def _spawn_for_new_vehicles() -> None:
        new_entities = []
        for vin, vehicle in coordinator.vehicles.items():
            if vin in added:
                continue
            if _has_gps(vehicle) or supplementary_gps:
                new_entities.append(VagConnectTracker(coordinator, vin))
                added.add(vin)
        if new_entities:
            async_add_entities(new_entities)

    # Initial pass — vehicles already with GPS get trackers immediately
    _spawn_for_new_vehicles()

    # Listener pass — anything that wakes up later (was asleep at HA
    # startup, or activated mid-session via service call) gets its
    # tracker spawned on the next coordinator update.
    entry.async_on_unload(coordinator.async_add_listener(_spawn_for_new_vehicles))


class VagConnectTracker(VagConnectEntity, TrackerEntity):
    """GPS tracker entity — shows car on HA Lovelace map."""

    _attr_icon = "mdi:car"
    _attr_translation_key = "position"
    # #1229 — the tracker is the one entity that keeps the vehicle render (map
    # marker + the device page's default picture); all other entities show icons.
    _show_vehicle_picture = True

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "position")

    @property
    def source_type(self) -> SourceType:
        return SourceType.GPS

    @property
    def latitude(self) -> float | None:
        """Current latitude. (0, 0) treated as missing per PR-C guard."""
        lat = self._vehicle.get("latitude")
        lon = self._vehicle.get("longitude")
        if lat is None or lon is None or (lat == 0 and lon == 0):
            return None
        return float(lat) if isinstance(lat, (int, float)) else None

    @property
    def longitude(self) -> float | None:
        """Current longitude. (0, 0) treated as missing per PR-C guard."""
        lat = self._vehicle.get("latitude")
        lon = self._vehicle.get("longitude")
        if lat is None or lon is None or (lat == 0 and lon == 0):
            return None
        return float(lon) if isinstance(lon, (int, float)) else None

    @property
    def location_accuracy(self) -> int:
        return 10  # metres — typical car-GPS accuracy spec

    def _platform_attributes(self) -> dict[str, Any]:
        """Surface address + state info for richer Map-tooltip.

        v1.25.0 PR-C: was empty pre-fix. Custom Lovelace cards
        (vehicle-info-card, mushroom-template-card) read these to
        display "Parked at <address>" labels next to the marker.
        """
        v = self._vehicle
        attrs: dict[str, Any] = {}
        for key in (
            "parking_address",
            "parking_city",
            "last_seen_at",
            # v2.24.1 — when the BACKEND captured this position, which is not
            # the same as when we last polled. A parked position is carried
            # through a backend outage on purpose (#923); this is what lets a
            # user tell a position from a minute ago from one from yesterday
            # instead of having to trust that the marker is current.
            "position_captured_at",
            # b9 — True only when the pin is a last-known position kept past the
            # 24h freshness window; lets the map/automations flag a day-old fix.
            "position_is_stale",
            "vehicle_state",
            "model",
            "model_year",
        ):
            val = v.get(key)
            if val is not None:
                attrs[key] = val
        # Mask VIN for privacy in any UI that displays attributes
        attrs["vin_masked"] = mask_vin(self._vin)
        # v2.2.0 PR #3 — ``last_seen_at`` is a ``datetime`` (set by
        # ``compute_connection_state``) which historically broke MQTT
        # statestream + REST API + recorder (Skoda PR #1090 bug-class).
        # ``json_safe`` recursively converts datetime → ISO 8601 string
        # so every consumer of the attribute gets a JSON-native value.
        return json_safe_dict(attrs)
