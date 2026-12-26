# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Switches for VW Group Connect (lock/unlock, charging)."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .companion.entity_twins import drop_retired_climate
from .const import CONF_BRAND
from .coordinator import VagConnectCoordinator
from .entity_base import (
    VagConnectEntity,
    drop_unsendable_controls,
    register_dynamic_spawner,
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
    """Set up switch entities. v1.25.0 PR-C: dynamic listener spawn."""
    coordinator: VagConnectCoordinator = entry.runtime_data
    # The companion's nav reads only read the app, so they are offered in
    # Read-only Mode too.
    async_add_entities(_companion_read_switches(coordinator, entry))
    # v1.12.0 (#63) — Read-only Mode: switches send commands, skip all.
    if coordinator.is_read_only():
        return
    client = coordinator._cariad_client

    def _supported(vin: str, command_id: str) -> bool:
        cap_supported = coordinator.command_capability_supported(vin, command_id) is not False
        # Same guard as the other command platforms: a companion client maps
        # only the controls its brand preset confirms.
        client_has_method = (
            client is not None
            and hasattr(client, command_id)
            and coordinator.command_method_available(command_id)
        )
        return cap_supported and client_has_method

    def _build_for_vin(vin: str, vehicle: dict) -> list:
        entities: list = []
        drop_unsendable_controls(hass, coordinator, "switch", vin)
        # No toggle beside the companion's lock entity, which can ask for the S-PIN.
        if _supported(vin, "command_lock") and not coordinator.is_companion():
            entities.append(VagLockSwitch(coordinator, vin))
        if coordinator.is_companion():
            # The climate entity runs both (its presets); see entity_twins.
            drop_retired_climate(hass, coordinator, "switch", vin)
        else:
            if _supported(vin, "command_start_climate"):
                entities.append(VagClimatisationSwitch(coordinator, vin))
                # #922 — per-seat climate selection (stored setting). Only
                # Audi + VW EU carry the zone flags in the rich climate payload.
                if str(coordinator.entry.data.get(CONF_BRAND, "")).lower() in (
                    "audi", "volkswagen",
                ):
                    for pos, key, icon in CLIMATE_SEAT_SWITCHES:
                        entities.append(
                            VagClimateSeatSelectSwitch(
                                coordinator, vin, pos, key, icon,
                            )
                        )
            # #2268 — where only climatisation stands for window heating, the
            # switch also needs a reported window heating state (an A6 e-tron
            # with neither refused the command). The spawner re-checks on every
            # update, so it appears once a state arrives.
            if _supported(vin, "command_start_window_heating") and (
                vehicle.get("window_heating_front") is not None
                or vehicle.get("window_heating_back") is not None
                or not coordinator.window_heating_rests_on_climatisation(vin)
            ):
                entities.append(VagWindowHeatingSwitch(coordinator, vin))
        if _supported(vin, "command_start_ventilation"):
            entities.append(VagVentilationSwitch(coordinator, vin))
        # Aux heating (fuel-fired Standheizung). Gated like every other switch:
        # shown unless the per-VIN capability list explicitly lacks
        # AUXILIARY_HEATING. The old "positive-evidence" heuristic wrongly hid
        # it on aux-equipped Škodas whose AC subsystem reports INVALID during a
        # transient degraded/403 auth state (both the diesel reporter and a
        # gasoline Octavia owner presented byte-identical telemetry — there is
        # no groundable "no aux heater" signal in that state, so we never hide).
        if _supported(vin, "command_start_aux_heating"):
            entities.append(VagAuxHeatingSwitch(coordinator, vin))
        # v2.31.0 — Škoda camping mode. Gate on the READ having produced a value
        # (a car that reports camping state has the feature), not just the client
        # method — mirrors battery-care below.
        if (
            _supported(vin, "command_start_camping")
            and vehicle.get("camping_mode") is not None
        ):
            entities.append(VagCampingSwitch(coordinator, vin))
        # Škoda active ventilation (airing without heating). The backend command
        # command_start_active_ventilation lives ONLY on SkodaClient, so
        # _supported()'s hasattr() confines this to Škoda and it can never double
        # up with VagVentilationSwitch (command_start_ventilation is a SEAT/CUPRA
        # command). Top-level, not gated on has_battery: airing is a climate
        # feature on ICE/PHEV/EV. Optimistic state (Škoda never parses one).
        if _supported(vin, "command_start_active_ventilation"):
            entities.append(VagActiveVentilationSwitch(coordinator, vin))
        if vehicle.get("has_battery"):  # EV + PHEV
            if _supported(vin, "command_start_charging"):
                entities.append(VagChargingSwitch(coordinator, vin))
            if _supported(vin, "command_set_departure_timer"):
                for timer_id in (1, 2, 3):
                    entities.append(VagDepartureTimerSwitch(coordinator, vin, timer_id))
            # v2.18.0 — gate on the READ actually having produced a value: a
            # car that reports battery-care state is a car whose backend has
            # the feature. #2122 — and the client must be able to send it (the
            # official Škoda API reads battery care but has no command for it).
            # Method only, no capability gate: that would newly hide the switch
            # on VW/Audi cars whose capability list is late or limited.
            if (
                vehicle.get("battery_care_enabled") is not None
                and coordinator.command_method_available("command_set_battery_care")
            ):
                entities.append(VagBatteryCareSwitch(coordinator, vin))
            # v2.31.0 — Škoda auto-unlock the charging plug when charged. Read
            # (auto_unlock_when_charged) gates it; the command maps the boolean
            # to the PERMANENT/OFF enum.
            if (
                _supported(vin, "command_set_auto_unlock_plug")
                and vehicle.get("auto_unlock_when_charged") is not None
            ):
                entities.append(VagAutoUnlockPlugSwitch(coordinator, vin))
        # Companion: the Air Conditioning Settings page. Only the companion
        # client has these commands; each switch appears once the climate
        # settings read has shown the value, so a car without it gets none.
        for key, field, command_id, icon in COMPANION_CLIMATE_SETTINGS:
            if _supported(vin, command_id) and vehicle.get(field) is not None:
                entities.append(VagCompanionClimateSettingSwitch(
                    coordinator, vin, key, field, command_id, icon,
                ))
        return entities

    register_dynamic_spawner(entry, coordinator, async_add_entities, _build_for_vin)


class VagLockSwitch(VagConnectEntity, SwitchEntity):
    """Door lock toggle."""

    _attr_translation_key = "lock_switch"
    _attr_icon = "mdi:car-door-lock"
    # v1.9.1 — Phase 2 gating mirrors VagDoorLock (same backend command).
    _command_id = "command_lock"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "lock_switch")

    @property
    def is_on(self) -> bool | None:
        return self._vehicle.get("doors_locked")

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_lock(self._vin)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_unlock(self._vin)


class VagClimatisationSwitch(VagConnectEntity, SwitchEntity):
    """Pre-conditioning toggle."""

    _attr_translation_key = "climatisation_switch"
    _attr_icon = "mdi:thermometer"
    # v1.9.1 — Phase 2 gating.
    _command_id = "command_start_climate"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "climatisation_switch")

    @property
    def is_on(self) -> bool | None:
        # b9 regression fix — prefer the parser-computed ``climatisation_active``
        # boolean (correct for terminal/no-data states like COMPLETED / UNKNOWN /
        # unsupported, where a raw state deny-list wrongly read "on"); fall back to
        # the state deny-list only when a channel leaves the boolean unset. Keeps
        # the switch, the climate entity and the binary sensor in agreement.
        active = self._vehicle.get("climatisation_active")
        if active is not None:
            return bool(active)
        state = self._vehicle.get("climatisation_state")
        if state is None:
            return None
        return str(state).lower() not in ("off", "stopped", "")

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_start_climatisation(self._vin)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_stop_climatisation(self._vin)


# #922 — per-seat climate pre-conditioning selection. (position, entity key,
# icon). Audi + VW EU only; the rich climate payload carries the zone flags.
CLIMATE_SEAT_SWITCHES: tuple[tuple[str, str, str], ...] = (
    ("fl", "climate_seat_fl", "mdi:car-seat"),
    ("fr", "climate_seat_fr", "mdi:car-seat"),
    ("rl", "climate_seat_rl", "mdi:car-seat"),
    ("rr", "climate_seat_rr", "mdi:car-seat"),
)


class VagClimateSeatSelectSwitch(VagConnectEntity, SwitchEntity):
    """Which seat the next climate start heats (stored choice, not a command).

    #922 — the choice lives in the entry options (per VIN), so it survives a
    restart and an automation can set it. When the climate entity or the
    ``start_climatisation`` service turns climate on, the coordinator reads
    these and pre-heats exactly the chosen seats via the rich climate payload.
    A CONFIG entity: it sends nothing by itself.
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: VagConnectCoordinator, vin: str, pos: str,
        key: str, icon: str,
    ) -> None:
        super().__init__(coordinator, vin, key)
        self._attr_translation_key = key
        self._attr_icon = icon
        self._pos = pos

    @property
    def is_on(self) -> bool:
        return self.coordinator.is_climate_seat_on(self._vin, self._pos)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.set_climate_seat(self._vin, self._pos, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.set_climate_seat(self._vin, self._pos, False)
        self.async_write_ha_state()


class VagChargingSwitch(VagConnectEntity, SwitchEntity):
    """Charging toggle."""

    _attr_translation_key = "charging_switch"
    _attr_icon = "mdi:ev-plug-type2"
    # v1.9.1 — Phase 2 gating.
    _command_id = "command_start_charging"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "charging_switch")

    @property
    def is_on(self) -> bool | None:
        # Same rule as the climatisation switch: the parser-computed boolean is
        # the source of truth; the raw state list is only a fallback for a
        # channel that leaves it unset ("Currently charging" or "Target charge
        # level reached" on the companion would otherwise read wrongly).
        # Conservation charging is charging even where a cloud parser sets
        # is_charging False for it, as the power sensor and evcc export do.
        state = self._vehicle.get("charging_state")
        if str(state).lower() == "conservationcharging":
            return True
        active = self._vehicle.get("is_charging")
        if active is not None:
            return bool(active)
        if state is None:
            return None
        return str(state).lower() in ("charging", "conservationcharging")

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_start_charging(self._vin)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_stop_charging(self._vin)


class VagBatteryCareSwitch(VagConnectEntity, SwitchEntity):
    """Battery-care (preservation) mode on/off.

    v2.18.0 — caps the top of the charge to spare the HV battery. The state
    has been readable since v2.10.0; this makes it settable.
    """

    _attr_translation_key = "battery_care_switch"
    _attr_icon = "mdi:battery-heart-variant"
    _command_id = "command_set_battery_care"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "battery_care_switch")

    @property
    def is_on(self) -> bool | None:
        val = self._vehicle.get("battery_care_enabled")
        return bool(val) if val is not None else None

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_set_battery_care(self._vin, True)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_set_battery_care(self._vin, False)


class VagCampingSwitch(VagConnectEntity, SwitchEntity):
    """Škoda camping mode — cabin climate comfort while parked.

    v2.31.0 — the read (``camping_mode``) has shipped; this makes it settable.
    Start carries the car's default target temperature.
    """

    _attr_translation_key = "camping_switch"
    _attr_icon = "mdi:tent"
    _command_id = "command_start_camping"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "camping_switch")

    @property
    def is_on(self) -> bool | None:
        val = self._vehicle.get("camping_mode")
        return bool(val) if val is not None else None

    def _platform_attributes(self) -> dict[str, object] | None:
        # v2.31.0 — when camping mode will auto-stop (CampingModeDto.endsAt).
        # Use the _platform_attributes hook, NOT extra_state_attributes: the
        # base owns that property (merges image_url/source) and a subclass
        # override would shadow the shared attributes.
        ends = self._vehicle.get("camping_ends_at")
        return {"ends_at": ends} if ends is not None else None

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_start_camping(self._vin)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_stop_camping(self._vin)


class VagAutoUnlockPlugSwitch(VagConnectEntity, SwitchEntity):
    """Auto-unlock the charging plug once the car is fully charged (Škoda).

    v2.31.0 — the read (``auto_unlock_when_charged``) has shipped; the command
    maps the boolean to the mysmob ``PERMANENT``/``OFF`` enum.
    """

    _attr_translation_key = "auto_unlock_plug_switch"
    _attr_icon = "mdi:ev-plug-type2"
    _command_id = "command_set_auto_unlock_plug"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "auto_unlock_plug_switch")

    @property
    def is_on(self) -> bool | None:
        val = self._vehicle.get("auto_unlock_when_charged")
        return bool(val) if val is not None else None

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_set_auto_unlock_plug(self._vin, True)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_set_auto_unlock_plug(self._vin, False)


class VagWindowHeatingSwitch(VagConnectEntity, SwitchEntity):
    """Window heating on/off."""

    _attr_translation_key = "window_heating_switch"
    _attr_icon = "mdi:car-windshield"
    # v1.9.1 — Phase 2 gating.
    _command_id = "command_start_window_heating"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "window_heating_switch")

    @property
    def is_on(self) -> bool | None:
        val = self._vehicle.get("window_heating_front")
        return bool(val) if val is not None else None

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_start_window_heating(self._vin)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_stop_window_heating(self._vin)


class VagDepartureTimerSwitch(VagConnectEntity, SwitchEntity):
    """Enable or disable a departure timer (1–3)."""

    _attr_icon = "mdi:clock-time-eight-outline"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str, timer_id: int) -> None:
        super().__init__(coordinator, vin, f"departure_timer_{timer_id}_switch")
        self._timer_id = timer_id
        self._attr_translation_key = f"departure_timer_{timer_id}_switch"

    @property
    def is_on(self) -> bool | None:
        return self._vehicle.get(f"departure_timer_{self._timer_id}_enabled")

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_set_departure_timer(
            self._vin, self._timer_id, enabled=True, departure_time=None
        )

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_set_departure_timer(
            self._vin, self._timer_id, enabled=False, departure_time=None
        )


class VagVentilationSwitch(VagConnectEntity, SwitchEntity):
    """v1.17.1 (Bruno seq 31/32) — SEAT/CUPRA cabin ventilation toggle.

    Optimistic-UI free (the OLA backend has no live ventilation_state
    sensor we could revert from), so we just dispatch and let the next
    poll surface the actual state.
    """

    _attr_translation_key = "ventilation_switch"
    _attr_icon = "mdi:fan"
    _command_id = "command_start_ventilation"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "ventilation_switch")

    @property
    def is_on(self) -> bool | None:
        # No reliable ventilation_state field in OLA mycar — return None
        # so HA shows "unknown" rather than a fake state.
        return self._vehicle.get("ventilation_active")

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_start_ventilation(self._vin)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_stop_ventilation(self._vin)


class VagActiveVentilationSwitch(VagConnectEntity, SwitchEntity):
    """Cabin active ventilation — airing without heating (Škoda + VW/Audi).

    Distinct from the SEAT/CUPRA VagVentilationSwitch: the command is
    ``command_start_active_ventilation``. On Škoda (mysmob v2 air-conditioning
    route) the read path never parses ``active_ventilation_state`` so the state
    is optimistic; on VW/Audi (v4.0.0 grounding — CARIAD-BFF
    ``activeventilation/start|stop``) the selectivestatus parser DOES surface
    ``active_ventilation_state``, so ``is_on`` reflects the real reading there.
    Both are gated by cap ``activeVentilation`` / ``ACTIVE_VENTILATION`` + the
    client owning the method (hasattr), so they never double up.
    """

    _attr_translation_key = "active_ventilation_switch"
    _attr_icon = "mdi:fan"
    _command_id = "command_start_active_ventilation"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "active_ventilation_switch")

    @property
    def is_on(self) -> bool | None:
        state = self._vehicle.get("active_ventilation_state")
        if state is None:
            return None
        return str(state).lower() not in ("off", "stopped", "invalid", "")

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_start_active_ventilation(self._vin)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_stop_active_ventilation(self._vin)


class VagAuxHeatingSwitch(VagConnectEntity, SwitchEntity):
    """Engine pre-heater toggle (Standheizung).

    v1.17.1 (Bruno seq 29/30): SEAT/CUPRA Webasto aux heating toggle.
    Start requires SecToken (S-PIN-derived); stop does not. The
    coordinator helper raises ServiceValidationError("spin_required")
    at command time if S-PIN is missing on the SEAT/CUPRA path, same
    UX as VagDoorLock.

    v2.8.0: extended to Audi + VW EU. CARIAD-BFF endpoint takes a
    duration + target temperature payload, read at start time from the
    new ``auxheat_duration`` / ``auxheat_target_temp`` number sliders
    (stored under entry.options). No S-PIN required on the
    Audi + VW EU path.
    """

    _attr_translation_key = "aux_heating_switch"
    _attr_icon = "mdi:fire"
    _command_id = "command_start_aux_heating"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "aux_heating_switch")

    @property
    def is_on(self) -> bool | None:
        # v2.8.0 - prefer the derived ``aux_heating_active`` flag set by
        # the vw_eu parser. Fall back to ``auxiliary_heating_status``
        # so SEAT/CUPRA paths that haven't been wired yet still surface
        # a sensible state when their parser grows the field later.
        active = self._vehicle.get("aux_heating_active")
        if isinstance(active, bool):
            return active
        status = self._vehicle.get("auxiliary_heating_status")
        if isinstance(status, str) and status:
            return status.lower() in {"heating", "on", "heatingon", "active"}
        return None

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_start_aux_heating(self._vin)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_stop_aux_heating(self._vin)


# Companion Air Conditioning Settings switches: (entity key, VehicleData field
# the climate settings read fills, client command, icon). The fields are the
# ones the read-only binary sensors show; these keys keep the unique ids apart.
COMPANION_CLIMATE_SETTINGS: tuple[tuple[str, str, str, str], ...] = (
    ("climate_at_unlock_switch", "climate_at_unlock",
     "command_set_climate_at_unlock", "mdi:car-electric"),
    ("window_heating_auto_switch", "window_heating_enabled",
     "command_set_window_heating_auto", "mdi:car-defrost-front"),
    ("climate_zone_front_left_switch", "climate_zone_front_left",
     "command_set_climate_zone_front_left", "mdi:car-seat"),
    ("climate_zone_front_right_switch", "climate_zone_front_right",
     "command_set_climate_zone_front_right", "mdi:car-seat"),
)


_COMPANION_CLIMATE_CONTROL_KEYS = frozenset({
    "window_heating_auto_switch",
    "climate_at_unlock_switch",
    "climate_zone_front_left_switch",
    "climate_zone_front_right_switch",
})


class VagCompanionClimateSettingSwitch(VagConnectEntity, SwitchEntity):
    """One switch of the app's Air Conditioning Settings page (companion).

    The companion switches it in the app, taps the page's Save and opens the
    page again to read the saved value back; a value already in place sends
    nothing. The state is the climate settings read.
    """

    _attr_entity_category: EntityCategory | None = EntityCategory.CONFIG

    def __init__(
        self, coordinator: VagConnectCoordinator, vin: str,
        key: str, field: str, command_id: str, icon: str,
    ) -> None:
        super().__init__(coordinator, vin, key)
        if key in _COMPANION_CLIMATE_CONTROL_KEYS:
            self._attr_entity_category = None
        self._attr_translation_key = key
        self._attr_icon = icon
        self._field = field
        self._command_id = command_id
        self._command = command_id  # non-optional copy for the command call

    @property
    def is_on(self) -> bool | None:
        val = self._vehicle.get(self._field)
        return bool(val) if val is not None else None

    async def async_turn_on(self, **kwargs: object) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self._set(False)

    async def _set(self, enabled: bool) -> None:
        await self.coordinator._cariad_cmd_optimistic(
            self._vin, self._command,
            optimistic={self._field: enabled},
            enabled=enabled,
        )


# The companion's nav reads, each a CONFIG switch on the settings device next
# to the interval sliders: (nav opt-in, entry option it is stored under, icon).
COMPANION_READS: tuple[tuple[str, str, str], ...] = (
    ("charge_detail", "companion_read_charge_detail", "mdi:ev-station"),
    ("vehicle_health", "companion_read_vehicle_health", "mdi:car-wrench"),
    ("climate_detail", "companion_read_climate_detail", "mdi:thermometer"),
    ("climate_settings", "companion_read_climate_settings", "mdi:air-conditioner"),
    ("departure_times", "companion_read_departure_times", "mdi:timer-outline"),
    ("charging_locations", "companion_read_charging_locations", "mdi:ev-plug-type2"),
    ("driving_data", "companion_read_driving_data", "mdi:map-marker-distance"),
    ("parking_position", "companion_read_parking_position", "mdi:map-marker"),
)


def _companion_read_switches(
    coordinator: VagConnectCoordinator, entry: ConfigEntry,
) -> list[SwitchEntity]:
    """One switch per nav read the entry's brand preset has."""
    if not coordinator.is_companion():
        return []
    from .companion.presets import PRESETS  # noqa: PLC0415
    from .const import CONF_BRAND  # noqa: PLC0415

    preset = PRESETS.get(str(entry.data.get(CONF_BRAND, "")))
    available = {nav.opt_in for nav in preset.nav_reads} if preset else set()
    return [
        VagCompanionReadSwitch(coordinator, entry, opt_in, option, icon)
        for opt_in, option, icon in COMPANION_READS
        if opt_in in available
    ]


class VagCompanionReadSwitch(SwitchEntity):
    """Whether the companion walks the app to one detail screen.

    Each read taps through the app about every 15 minutes, so all are off by
    default. The setting is stored in the entry options as before and applied
    to the running channel at once: switching on reads the screen on the next
    poll, switching off drops the values that read supplied.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: VagConnectCoordinator, entry: ConfigEntry,
        opt_in: str, option: str, icon: str,
    ) -> None:
        from .number import _settings_device  # noqa: PLC0415

        self._coordinator = coordinator
        self._entry = entry
        self._opt_in = opt_in
        self._option = option
        self._attr_translation_key = option
        self._attr_icon = icon
        self._attr_unique_id = f"{entry.entry_id}_{option}"
        self._attr_device_info = _settings_device(entry)

    @property
    def is_on(self) -> bool:
        # Options THEN data: the update listener folds options into data.
        options = dict(getattr(self._entry, "options", None) or {})
        data = dict(getattr(self._entry, "data", None) or {})
        return bool(options.get(self._option, data.get(self._option, False)))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)

    async def _set(self, enabled: bool) -> None:
        self._coordinator.set_companion_read(self._opt_in, enabled)
        current = dict(self._entry.options or {})
        current[self._option] = enabled
        self._coordinator.hass.config_entries.async_update_entry(
            self._entry, options=current,
        )
        self.async_write_ha_state()
