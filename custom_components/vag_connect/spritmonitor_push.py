# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Spritmonitor.de — when to send, and what is remembered between polls.

The coordinator calls :meth:`SpritmonitorPush.async_after_poll` once per poll
with its vehicle snapshots. Nothing happens for a car its owner did not switch
on in the options (``CONF_SPRITMONITOR``): no state is kept for it and no call
is made. For a car that is on, each poll:

1. folds the car's plug state, odometer and charge level into its plug-ins
   (:func:`spritmonitor.observe`);
2. sends every plug-in that is over and has its session record, oldest first.

The state lives in its own ``Store`` per config entry, so a restart neither
forgets a plug-in in progress nor sends a plug-in twice. A refused token or
application id pauses the sending and says so once in the log; a charge that
could not be sent waits for the next poll, and only a charge Spritmonitor
itself refuses (or one that keeps failing on its server) is given up.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import spritmonitor as sm
from .cariad._util import mask_vin
from .const import CONF_SPRITMONITOR

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = "vag_connect_spritmonitor_{entry_id}"

# How long sending rests after Spritmonitor refused the token, the
# application id or the logbook tank: a setting or a release has to change.
PAUSE_REFUSED = timedelta(hours=6)
# A charge whose send failed on Spritmonitor's server this often is given up.
MAX_SERVER_FAILURES = 3
# The readings of a poll are written to disk with this delay (and at Home
# Assistant's shutdown), so a poll every few minutes does not write each time.
# What a send changed is written at once.
SAVE_DELAY_S = 300


def settings_of(data: Mapping[str, Any]) -> tuple[str, dict[str, sm.Target]]:
    """The token and the cars that send, from the config entry's data."""

    stored = data.get(CONF_SPRITMONITOR)
    if not isinstance(stored, Mapping):
        return "", {}
    token = stored.get("token")
    return (token.strip() if isinstance(token, str) else ""), sm.targets_from(
        stored.get("cars")
    )


async def async_remove_store(hass: HomeAssistant, entry_id: str) -> None:
    """Delete an entry's stored state when the entry itself is removed."""

    await Store(hass, STORAGE_VERSION, STORAGE_KEY.format(entry_id=entry_id)).async_remove()


class SpritmonitorPush:
    """Sends one config entry's finished charges to Spritmonitor."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY.format(entry_id=entry_id)
        )
        self._state: dict[str, Any] | None = None
        # Per Spritmonitor logbook (``Target.key``), or ``"*"`` for the whole
        # account (a refused token or application id).
        self._paused_until: dict[str, datetime] = {}
        # Problems already reported, so a poll every few minutes does not
        # repeat the same warning.
        self._told: set[str] = set()

    async def _async_state(self) -> dict[str, Any]:
        if self._state is None:
            loaded = await self._store.async_load()
            state = loaded if isinstance(loaded, dict) else {}
            if not isinstance(state.get("salt"), str) or not state["salt"]:
                state["salt"] = secrets.token_hex(16)
            if not isinstance(state.get("cars"), dict):
                state["cars"] = {}
            self._state = state
        return self._state

    def _tell_once(self, key: str, level: int, message: str, *args: Any) -> None:
        if key not in self._told:
            self._told.add(key)
            _LOGGER.log(level, message, *args)

    async def async_after_poll(
        self,
        vehicles: Mapping[str, Any],
        data: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> None:
        """Observe this poll's readings and send what is due."""

        token, targets = settings_of(data)
        if not token or not targets:
            return
        now = now or datetime.now(tz=timezone.utc)
        state = await self._async_state()
        changed = False
        sent = False
        for vin, target in targets.items():
            vehicle = vehicles.get(vin)
            if not isinstance(vehicle, Mapping):
                continue
            car = state["cars"].setdefault(vin, {})
            if car.get("target") != target.key:
                # Another logbook tank is another logbook: whether it is
                # empty has to be asked again.
                car["target"] = target.key
                car.pop("tank_has_entries", None)
                changed = True
            changed |= sm.observe(car, vehicle, now)
            if self._paused(target, now):
                continue
            sent |= await self._async_send_due(vin, car, vehicle, target, token, now)
        if sent:
            await self._store.async_save(state)
        elif changed:
            self._store.async_delay_save(lambda: state, SAVE_DELAY_S)

    def _paused(self, target: sm.Target, now: datetime) -> bool:
        return any(
            until is not None and now < until
            for until in (self._paused_until.get("*"), self._paused_until.get(target.key))
        )

    async def _async_send_due(
        self,
        vin: str,
        car: dict[str, Any],
        vehicle: Mapping[str, Any],
        target: sm.Target,
        token: str,
        now: datetime,
    ) -> bool:
        plugins = car.get("plugins")
        if not isinstance(plugins, list):
            return False
        sessions = sm.sessions_of(vehicle)
        changed = False
        for index, plugin in enumerate(plugins):
            if not isinstance(plugin, dict) or plugin.get("done"):
                continue
            before = plugins[index - 1] if index > 0 else None
            window = sm.plugin_window(plugin, before if isinstance(before, dict) else None)
            if window is None:
                plugin["done"] = "no_window"
                changed = True
                continue
            until = window[1]
            if now - until < sm.SETTLE:
                # Give the backend's session list time to hold all of it.
                continue
            found = sm.sessions_in(sessions, window)
            if not found:
                if now - until > sm.WAIT_FOR_SESSION:
                    self._skip(vin, plugin, "no_session")
                    changed = True
                continue
            if target.since is not None and any(s.start < target.since for s in found):
                # Charged before sending was switched on: no backfill.
                plugin["done"] = "before_switched_on"
                changed = True
                continue
            outcome = await self._async_send(vin, car, plugin, found, target, token, now)
            changed = True
            if outcome is False:
                # Sending is paused or the server is away: try again later.
                break
        return changed

    def _skip(self, vin: str, plugin: dict[str, Any], reason: str) -> None:
        plugin["done"] = reason
        _LOGGER.info(
            "Spritmonitor: charge of %s plugged in at %s not sent (%s)",
            mask_vin(vin),
            plugin.get("first"),
            reason,
        )

    async def _async_send(
        self,
        vin: str,
        car: dict[str, Any],
        plugin: dict[str, Any],
        sessions: list[sm.Session],
        target: sm.Target,
        token: str,
        now: datetime,
    ) -> bool:
        """Send one plug-in; ``False`` when nothing more should be tried this poll."""

        session = async_get_clientsession(self._hass)
        first = plugin.get("first_entry") is True
        if not first and car.get("tank_has_entries") is not True:
            result, empty = await sm.async_tank_empty(session, token=token, target=target)
            if result is not sm.Result.OK or empty is None:
                return self._refused(vin, target, result, now)
            first = empty
            car["tank_has_entries"] = not empty
        if first:
            # Kept, so a retry after a lost reply sends the same first entry:
            # if the first send was stored after all, the tank is no longer
            # empty, and an ordinary entry under the same key would replace it.
            plugin["first_entry"] = True
        tz = dt_util.get_time_zone(self._hass.config.time_zone) or timezone.utc
        salt = str((self._state or {}).get("salt", ""))
        entry = sm.charge_entry(
            plugin, sessions, vin=vin, target=target, tz=tz, salt=salt, first=first
        )
        if entry.form is None:
            self._skip(vin, plugin, entry.skip or "incomplete")
            return True
        added = await sm.async_add(session, token=token, target=target, form=entry.form)
        if added.result is sm.Result.INVALID and added.percent_refused and "percent" in entry.form:
            # A battery-electric Spritmonitor vehicle without its battery
            # capacity takes no charge level. The charge still counts.
            self._tell_once(
                f"percent:{target.key}",
                logging.WARNING,
                "Spritmonitor: vehicle %s has no battery capacity set, so charges "
                "go without their charge level. Set it under My account → Edit "
                "vehicle → Battery capacity.",
                target.label or target.vehicle,
            )
            added = await sm.async_add(
                session, token=token, target=target, form=sm.without_percent(entry.form)
            )
        if added.result is sm.Result.OK:
            plugin["done"] = "sent"
            plugin["entry"] = added.entry_id
            car["tank_has_entries"] = True
            _LOGGER.info(
                "Spritmonitor: charge of %s sent (%s kWh, %s)",
                mask_vin(vin),
                entry.form.get("quantity"),
                entry.form.get("type"),
            )
            return True
        if added.result is sm.Result.INVALID:
            _LOGGER.warning(
                "Spritmonitor refused the charge of %s plugged in at %s: %s",
                mask_vin(vin),
                plugin.get("first"),
                "; ".join(added.messages) or "no reason given",
            )
            plugin["done"] = "refused"
            return True
        if added.result is sm.Result.UNREACHABLE and added.status is not None:
            failures = int(plugin.get("failures") or 0) + 1
            plugin["failures"] = failures
            if failures >= MAX_SERVER_FAILURES:
                self._skip(vin, plugin, f"server_error_{added.status}")
                return True
        return self._refused(vin, target, added.result, now)

    def _refused(
        self, vin: str, target: sm.Target, result: sm.Result, now: datetime
    ) -> bool:
        """Report a refusal that needs the user, pause if it does; always ``False``."""

        if result is sm.Result.REJECTED:
            self._paused_until["*"] = now + PAUSE_REFUSED
            self._tell_once(
                "token",
                logging.WARNING,
                "Spritmonitor refused the API token. Create a new one on "
                "Spritmonitor.de (Change password → API Access Tokens) and enter it "
                "in the integration options; charges wait until then.",
            )
        elif result is sm.Result.APP_REFUSED:
            self._paused_until["*"] = now + PAUSE_REFUSED
            self._tell_once(
                "app",
                logging.ERROR,
                "Spritmonitor refused this integration's application id; an "
                "update of VW Group Connect is needed. Charges wait until then.",
            )
        elif result is sm.Result.NO_TARGET:
            self._paused_until[target.key] = now + PAUSE_REFUSED
            self._tell_once(
                f"target:{vin}",
                logging.WARNING,
                "Spritmonitor: the vehicle chosen for %s takes no entries (deleted, "
                "or not yours). Choose it again in the integration options.",
                mask_vin(vin),
            )
        else:
            _LOGGER.debug("Spritmonitor unreachable; charges of %s wait", mask_vin(vin))
        return False
