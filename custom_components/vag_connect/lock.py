# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Lock platform for VW Group Connect — proper HA LockEntity for door lock/unlock."""

from __future__ import annotations

from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_CODE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import VagConnectCoordinator
from .entity_base import VagConnectEntity, register_dynamic_spawner


# b13 — platinum parallel-updates rule: the coordinator's background poll
# loop owns every API request, so entity updates need no throttling. HA reads
# this MODULE-level constant (an entity attr is a no-op).
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up lock entities. v1.25.0 PR-C: dynamic listener spawn."""
    coordinator: VagConnectCoordinator = entry.runtime_data
    # v1.12.0 (#63) — Read-only Mode: lock entity sends commands, skip
    # entity creation entirely when the user enabled the option.
    if coordinator.is_read_only():
        return

    def _build_for_vin(vin: str, vehicle: dict) -> list:  # noqa: ARG001
        # v1.13.0 (#56 Phase 3) — capability-filter PRE entity creation.
        # ``False`` only when backend explicitly reports lock capability
        # missing/limited; ``None`` (unknown) keeps the entity (Phase 2
        # catches at runtime via classify_command_failure).
        if coordinator.command_capability_supported(vin, "command_lock") is False:
            return []
        # v3.0.0a1 — the client must actually implement the command, or the
        # entity would raise AttributeError on press (companion/ADB: only if allowed in the options).
        if not coordinator.command_method_available("command_lock"):
            return []
        return [VagDoorLock(coordinator, vin)]

    register_dynamic_spawner(entry, coordinator, async_add_entities, _build_for_vin)


class VagDoorLock(VagConnectEntity, LockEntity):
    """Vehicle door lock — uses HA's native LockEntity."""

    _attr_translation_key = "door_lock"
    # v1.9.1 — Phase 2 gating. If a previous lock/unlock attempt was
    # rejected as missing-capability or not-entitled, the entity goes
    # unavailable instead of throwing 403/400 on every press.
    _command_id = "command_lock"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "door_lock")

    @property
    def code_format(self) -> str | None:
        """Ask for the S-PIN on the companion channel if none is stored; its app always wants it."""
        if not self.coordinator.is_companion() or self.coordinator._spin_from_entry(self._vin):
            return None
        return r"^\d{4}$"

    @property
    def is_locked(self) -> bool | None:
        return self._vehicle.get("doors_locked")

    async def async_lock(self, **kwargs: object) -> None:
        if self.coordinator.is_companion():
            await self._through_the_app(True, kwargs.get(ATTR_CODE))
            return
        await self.coordinator.async_lock(self._vin)

    async def async_unlock(self, **kwargs: object) -> None:
        if self.coordinator.is_companion():
            await self._through_the_app(False, kwargs.get(ATTR_CODE))
            return
        await self.coordinator.async_unlock(self._vin)

    async def _through_the_app(self, lock: bool, code: object) -> None:
        """Run a command that takes up to minutes, showing that it is under way."""
        busy = "_attr_is_locking" if lock else "_attr_is_unlocking"
        setattr(self, busy, True)
        self.async_write_ha_state()
        try:
            await self.coordinator.async_companion_doors(
                self._vin, lock=lock, code=str(code) if code else None,
                confirmed=lambda: setattr(self, busy, False),
            )
        finally:
            setattr(self, busy, False)
            self.async_write_ha_state()
