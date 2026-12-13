# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""VW Group Connect — Home Assistant integration for Audi, VW, Škoda, SEAT and CUPRA.

Architecture:
  The CARIAD API client polls the VAG API at a
  configurable interval.  When data changes, it fires an observer callback
  which bridges to the HA event loop via asyncio.run_coroutine_threadsafe and
  calls async_set_updated_data.  HA never polls itself (update_interval=None).
"""

from __future__ import annotations

import logging
from typing import Any, TypeAlias


from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType

from ._vol import vol

from .const import (
    COMPANION_UNIQUE_ID_INFIX,
    CONF_COMPANION_UID_NAMESPACE,
    CONF_BRAND,
    CONF_PASSWORD,
    CONF_USERNAME,
    DOMAIN,
    is_companion_entry_data,
    vehicle_unique_id,
)
from .coordinator import (
    VagConnectCoordinator,
    _self_update_entry,
    entry_settings_fingerprint,
)
from .notices import async_setup_notices

_LOGGER = logging.getLogger(__name__)

# #2303 — async_setup below exists for the notices, which serve every entry at
# once. Home Assistant requires a CONFIG_SCHEMA next to an async_setup; this one
# says the integration has no YAML configuration.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.CALENDAR,
    Platform.DEVICE_TRACKER,
    Platform.EVENT,
    Platform.UPDATE,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.LOCK,
    Platform.IMAGE,
    Platform.SELECT,
    # v1.16.0 (#26) — Klima-Timer / Departure-Timer editing UI.
    # Adds time entities ``time.{auto}_departure_timer_X`` for each of
    # the three timers per VIN. Reuses existing
    # ``vag_connect.set_departure_timer`` service in async_set_value.
    Platform.TIME,
]

SERVICE_VIN_SCHEMA = vol.Schema({vol.Required("vin"): cv.string})
SERVICE_IMPORT_FILE_SCHEMA = vol.Schema(
    {vol.Required("vin"): cv.string, vol.Required("file"): cv.string}
)
# #1009 — the signal screen's two settings. Both optional: omitting them keeps
# the previous fixed 10-second lights-only signal.
SERVICE_FLASH_SCHEMA = vol.Schema(
    {
        vol.Required("vin"): cv.string,
        vol.Optional("duration_seconds", default=10): vol.In([10, 20, 30]),
        vol.Optional("signal_type", default="lights_only"): vol.In(
            ["lights_only", "horn_and_lights"]
        ),
    }
)

# v2.10.0 unified action dispatcher (``execute_vehicle_action``).
# Maps the user-facing action key (from the services.yaml select
# dropdown) to the coordinator method name. Exposed at module level so
# the v2.10.0 test suite can iterate the keys and confirm every action
# has a matching ``async_*`` method on ``VagConnectCoordinator``.
# Pattern observed in arjenvrh/audi_connect_ha v2.1.0. All existing
# per-action services keep working unchanged for backwards-compat.
EXECUTE_VEHICLE_ACTION_MAP: dict[str, str] = {
    "lock":                 "async_lock",
    "unlock":               "async_unlock",
    "start_climatisation":  "async_start_climatisation",
    "stop_climatisation":   "async_stop_climatisation",
    "start_charging":       "async_start_charging",
    "stop_charging":        "async_stop_charging",
    "flash_lights":         "async_flash_lights",
    "start_window_heating": "async_start_window_heating",
    "stop_window_heating":  "async_stop_window_heating",
    "wake_vehicle":         "async_wake_vehicle",
    "start_aux_heating":    "async_start_aux_heating",
    "stop_aux_heating":     "async_stop_aux_heating",
    "start_ventilation":    "async_start_ventilation",
    "stop_ventilation":     "async_stop_ventilation",
}

VagConnectConfigEntry: TypeAlias = ConfigEntry[VagConnectCoordinator]

_SETUP_ERRORS: dict[str, str] = {
    "terms_and_conditions": (
        # #465/#1027 — both reporters had already accepted everything in the
        # brand app and still hit this, because the DATA PORTAL sign-in has its
        # own separate terms page. Naming only the app sent them looking in the
        # wrong place (one concluded the integration used the wrong identity
        # service). Name both.
        "Terms and conditions must be accepted. This can be the brand app OR "
        "the data portal, which asks separately: open the portal sign-in in a "
        "browser, sign in with the same account, accept what it shows, then "
        "reload the integration."
    ),
    "marketing_consent": (
        "New privacy consent required. App → Profile → Consents."
    ),
    # #1813 (ratclma) — an entry created by scanning the sign-in code has no
    # stored credentials, so the credential catch-all could never fix it. Name
    # the sign-in, and nothing about a portal: the reporter was in the UK, where
    # the EU Data Act portal is not available for his car at all.
    "device_login_expired": (
        "The sign-in session for this entry has expired and could not be "
        "renewed. This entry was set up by scanning the sign-in code, so there "
        "is nothing stored to retry with: choose Reauthenticate and scan the "
        "code again. Your vehicle data returns once the new session is in."
    ),
    # #1712 — the sign-in works and only the token exchange is refused (device
    # attestation). Say so; the password is not the problem.
    #
    # #1932/#1933 — the portal half used to assert "did not work for this
    # ACCOUNT" and send the user to check their consent. The code never
    # established that. On 2026-10-22 VW let the portal's TLS certificate
    # expire and this text told two reporters to go through settings that were
    # already correct; one filed the wording itself as the bug. What is known
    # is only that the fallback delivered nothing, so that is what it says now,
    # with the one check that separates the two causes.
    "eu_signin_attestation": (
        "Volkswagen refuses the final sign-in step (it wants a device "
        "attestation only the official app can produce). Your email and "
        "password are fine and retrying will not help. The read-only EU Data "
        "Act portal, which normally takes over, did not deliver either — and "
        "this message cannot tell you why. Open the portal in a browser: if "
        "it loads, check that data sharing is enabled for your car, then "
        "reauthenticate. If it does not load, the portal itself is down and "
        "nothing on your side needs changing. Audi: reauthenticate and pick "
        "the browser sign-in with myAudi — it gets past this wall."
    ),
    # #1813 follow-up — the same expiry on a brand whose app device-code client
    # the manufacturer retired. The sentence above would send that user into the
    # device_grant_retired banner, which is where @ratclma already was. The way
    # back in is reconfigure with email and password, which merges onto the
    # existing entry and keeps its history.
    "device_login_grant_retired": (
        "The sign-in session for this entry has expired and cannot be renewed: "
        "the manufacturer switched off the app sign-in this brand used, so a "
        "new code cannot be requested. Open the repair notice and sign in with "
        "your email and password; the entry keeps its history and settings."
    ),
    "too_many_requests": (
        "Account temporarily blocked (rate limit). Wait 15 minutes, then restart HA."
    ),
    "two_factor_required": (
        "2FA required. Sign in manually in the app once and confirm the code."
    ),
    # v2.2.0 PR #7/20 (#183 follow-on) — Email-OTP discriminated copy.
    "email_two_factor_required": (
        "Email 2FA required. Check your inbox (and spam) for a 6-digit code "
        "from VAG IDP, then sign in manually in the brand app once."
    ),
    "invalid_credentials": (
        "Invalid credentials. Check email and password in the app."
    ),
}

# #909 (2026-07, Audi e-tron GT — Lagaff86) — setup reasons that CANNOT clear on
# their own. Each one comes from an ``AuthenticationError`` subclass and needs a
# one-time human action (accept terms, give consent, pass 2FA, finish a portal
# step, fix the password). Retrying them as ``ConfigEntryNotReady`` re-ran the
# whole blocking login on every HA backoff tick — minutes of stalled setup that
# could never succeed — instead of showing the reauth prompt that actually
# resolves it. ``too_many_requests`` is deliberately NOT here: a rate limit does
# clear by itself, so it stays a retry.
_HARD_AUTH_SETUP_ERRORS: frozenset[str] = frozenset({
    "device_login_expired",   # #1813 — only a new sign-in can fix it
    "device_login_grant_retired",  # #1813 — same, but the code route is gone
    # #1712 — a server-side wall: a soft retry would re-run the whole login on
    # every backoff tick against a rate-limited endpoint, for nothing.
    "eu_signin_attestation",
    "terms_and_conditions",
    "marketing_consent",
    "two_factor_required",
    "email_two_factor_required",
    "portal_interaction_required",
    "invalid_credentials",
})


def _get_coordinator(hass: HomeAssistant, vin: str) -> VagConnectCoordinator | None:
    """Return the coordinator that owns *vin*, or None if not found.

    v2.2.0 — historically wrapped in ``hasattr(entry, "runtime_data")``
    as defensive fallback when we still partially used ``hass.data[DOMAIN]``.
    Since every code-path now writes ``entry.runtime_data`` in
    ``async_setup_entry`` we can rely on it being present whenever the
    entry is loaded — HA guarantees this attribute exists for any entry
    that has reached ``LOADED`` state. ``getattr(entry, "runtime_data", None)``
    keeps the check defensive against not-yet-loaded entries (e.g.
    `_get_coordinator` called during a startup race) without the older
    `hasattr` overhead.
    """
    found = _get_coordinators(hass, vin)
    return found[0] if found else None


def _get_coordinators(hass: HomeAssistant, vin: str) -> list[VagConnectCoordinator]:
    """Every loaded coordinator that owns *vin*, in config-entry order.

    One car can sit in several entries, e.g. a read-only EU Data Act entry and a
    companion (ADB) entry; a command must go to the one that can send it.
    """
    found: list[VagConnectCoordinator] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        coordinator: VagConnectCoordinator | None = getattr(
            entry, "runtime_data", None
        )
        if coordinator is not None and vin in coordinator.vehicles:
            found.append(coordinator)
    return found


_LLM_API_KEY = f"{DOMAIN}_llm_api"


def _register_llm_api(hass: HomeAssistant) -> None:
    """v3.0.0 — register the "VW Group Connect" LLM API once (Path B).

    Exposes Škoda's in-car AI "Laura" + the key commands to every HA
    conversation agent. The API is global (not per-entry), so this is
    idempotent across multiple brand entries; the unregister callback lives in
    ``hass.data`` and is dropped only when the last entry unloads. Fully guarded
    so an older HA without the ``llm`` helper simply skips the AI surface.
    """
    if hass.data.get(_LLM_API_KEY) is not None:
        return
    try:
        from homeassistant.helpers import llm  # noqa: PLC0415

        from .llm import VagConnectLLMAPI  # noqa: PLC0415
    except ImportError:
        _LOGGER.debug("VW Group Connect: llm helper unavailable — AI tools skipped")
        return
    try:
        hass.data[_LLM_API_KEY] = llm.async_register_api(
            hass,
            VagConnectLLMAPI(hass=hass, id=DOMAIN, name="VW Group Connect"),
        )
    except Exception:  # noqa: BLE001  — HomeAssistantError if id already taken
        _LOGGER.debug("VW Group Connect: LLM API already registered")


def _unregister_llm_api(hass: HomeAssistant) -> None:
    """Drop the LLM API registration (called when the last entry unloads)."""
    unregister = hass.data.pop(_LLM_API_KEY, None)
    if unregister is not None:
        unregister()


def _pin_companion_app_sync_off(hass: HomeAssistant, entry: VagConnectConfigEntry) -> None:
    """#968 — the companion's "Synchronise now" wakes the car, so it is opt-in.

    A companion entry with no stored sync interval (in data or options) gets an
    explicit 0 (off), once: after that the key is there, and a value the user
    set is never touched. Other channels have no such setting.
    """
    from .const import (  # noqa: PLC0415
        COMPANION_APP_SYNC_OFF,
        CONF_COMPANION_APP_SYNC_INTERVAL,
        CONF_STRATEGY,
        STRATEGY_COMPANION_ADB,
    )

    if entry.data.get(CONF_STRATEGY) != STRATEGY_COMPANION_ADB:
        return
    if CONF_COMPANION_APP_SYNC_INTERVAL in entry.data or CONF_COMPANION_APP_SYNC_INTERVAL in (
        entry.options or {}
    ):
        return
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_COMPANION_APP_SYNC_INTERVAL: COMPANION_APP_SYNC_OFF},
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up what serves all entries at once: the notices from the project.

    #2303 — started the way Home Assistant starts its own alerts integration
    (see notices.py). It must never keep the integration from loading, so any
    error here is logged at debug level and setup goes on. Added, removed,
    disabled or changed entries reach the notices through Home Assistant's own
    config entry change signal, so no entry hook below calls into them.
    """
    try:
        await async_setup_notices(hass)
    except Exception:  # noqa: BLE001 — notices are never worth a failed setup
        _LOGGER.debug("Notices from the project were not started", exc_info=True)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: VagConnectConfigEntry) -> bool:
    """Set up a VW Group Connect config entry."""
    # Before the update listener is attached, so this write never reloads.
    _pin_companion_app_sync_off(hass, entry)
    coordinator = VagConnectCoordinator(hass, entry)

    try:
        ok = await coordinator.async_setup()
    except ValueError as err:
        reason = str(err)
        _brand = entry.data.get(CONF_BRAND) or ""
        # #1813 follow-up — the expired-sign-in notice tells the user to scan
        # the code again, which is a dead end for the one brand whose app
        # device-code client VW retired: the reauth flow routes it straight back
        # to that client and shows the device_grant_retired banner. Same brand is
        # live on the durable strategy, so brand alone cannot decide it — the
        # stored strategy has to be read too. Reported by @ratclma, who hit the
        # banner once more following our own advice.
        if reason == "device_login_expired":
            from .cariad.auth._device_grant import qr_signin_live  # noqa: PLC0415
            _strategy = (entry.data.get("dag_initial_tokens") or {}).get(
                "strategy", ""
            )
            if not qr_signin_live(_brand, _strategy):
                reason = "device_login_grant_retired"
        from .repairs import raise_issue_auth_required  # noqa: PLC0415
        # brand= was omitted here, so every auth repair raised on the setup path
        # rendered its title as "VW Group" instead of naming the brand; the
        # coordinator-path call has always passed it.
        raise_issue_auth_required(hass, entry.entry_id, reason, brand=_brand)
        message = _SETUP_ERRORS.get(reason, str(err))
        # #909 — a hard auth failure gets the reauth prompt instead of looping
        # ConfigEntryNotReady retries forever (see _HARD_AUTH_SETUP_ERRORS).
        if reason in _HARD_AUTH_SETUP_ERRORS:
            raise ConfigEntryAuthFailed(message) from err
        raise ConfigEntryNotReady(message) from err
    except Exception as err:  # noqa: BLE001
        if "RequirementsNotFound" in type(err).__name__ or "requirements" in str(err).lower():
            from .repairs import raise_issue_requirements_conflict  # noqa: PLC0415
            raise_issue_requirements_conflict(hass)
            raise ConfigEntryNotReady(
                "VW Group Connect setup failed. Check logs for details."
            ) from err
        # class only — str(err) can carry an aiohttp request URL; keep the raw
        # detail on the chained cause, not in the user-facing not-ready message.
        _LOGGER.debug("VW Group Connect setup not ready (%s)", type(err).__name__)
        raise ConfigEntryNotReady(
            "VW Group Connect setup failed. Check logs for details."
        ) from err

    if not ok:
        # #1848 — a server outage (a 5xx, a timeout, also of the portal
        # sign-in, or the portal's 429) is retried like before, but "the login
        # itself worked" would be false for it. Its message is fixed wording
        # plus the HTTP status and the brand, never a URL or a token, so it is
        # safe to show. The same class also stands for a 404 or 410 on the
        # portal's vehicle list (#1964); that is not an outage and keeps the
        # text below.
        from .cariad.exceptions import UpstreamUnavailableError  # noqa: PLC0415
        _failure = getattr(coordinator, "setup_failure", None)
        _status = getattr(_failure, "status", None)
        if (
            isinstance(_failure, UpstreamUnavailableError)
            and isinstance(_status, int)
            and (_status >= 500 or _status == 429)
        ):
            raise ConfigEntryNotReady(str(_failure)) from _failure
        raise ConfigEntryNotReady(
            "No vehicles found for this account. The login itself worked, so "
            "this is usually not a credentials problem — check the log for the "
            "exact reason (e.g. a VW data-sharing request still propagating, or "
            "a primary-user / Hauptnutzer re-confirmation needed in the brand "
            "app after a recent S-PIN or account change)."
        )

    from .repairs import clear_auth_issues  # noqa: PLC0415
    clear_auth_issues(hass, entry.entry_id)
    # #1848 — setup went on via volkswagen.de after the main sign-in was
    # refused. The refusal still needs the user, so it gets the notice and
    # the reauth prompt a failed setup would have given, here after the
    # clean-up above, which would otherwise remove the notice again. The
    # entry stays loaded meanwhile; a completed reauth reloads it.
    _refusal = getattr(coordinator, "primary_refusal_reason", None)
    if isinstance(_refusal, str) and _refusal:
        from .repairs import raise_issue_auth_required  # noqa: PLC0415
        raise_issue_auth_required(
            hass, entry.entry_id, _refusal, brand=entry.data.get(CONF_BRAND) or ""
        )
        entry.async_start_reauth(hass)

    coordinator.async_set_updated_data(dict(coordinator.vehicles))
    entry.runtime_data = coordinator

    if _companion_uid_migration_due(entry.data):
        _migrate_companion_unique_ids(hass, entry, list(coordinator.vehicles))
        _self_update_entry(
            coordinator,
            data={**entry.data, CONF_COMPANION_UID_NAMESPACE: COMPANION_UID_NAMESPACE_VERSION},
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # v2.0.0 (Big-Bang) — wire brand-specific push managers (opt-in
    # via OptionsFlow toggles). Idempotent: managers are scaffolding
    # today, so this stands up the lifecycle without making real
    # broker / FCM connections. Activation flips on at the moment a
    # tester confirms FCM keys / MQTT broker auth — coordinator
    # changes already in place, so it's a single inner-method swap.
    try:
        await coordinator.async_start_push_managers()
    except Exception as exc:  # noqa: BLE001
        # class-only, not .exception() — a push-connect error's str() can carry the
        # broker URL / auth token, and a traceback re-renders it. Level kept ERROR.
        _LOGGER.error(
            "VW Group Connect: push manager startup failed (%s) — falling back to"
            " polling", type(exc).__name__,
        )

    if not hass.services.has_service(DOMAIN, "lock"):
        _register_services(hass)

    # v3.0.0 — expose Laura + key commands to any HA conversation agent (Path B).
    _register_llm_api(hass)

    _LOGGER.info("VW Group Connect ready: %d vehicle(s)", len(coordinator.vehicles))
    return True


# 1: bare "{vin}_{key}" ids moved to "{vin}_companion_{key}".
# 2: also undoes the doubled "{vin}_companion_companion_{key}" that version 1
#    gave keys which themselves started with "companion_" (earlier fork builds).
COMPANION_UID_NAMESPACE_VERSION = 2


def _companion_uid_migration_due(data: Any) -> bool:
    """True for a companion entry whose ids are not at the current namespace version."""
    if not is_companion_entry_data(data):
        return False
    return (data.get(CONF_COMPANION_UID_NAMESPACE) or 0) < COMPANION_UID_NAMESPACE_VERSION


def _migrate_companion_unique_ids(
    hass: HomeAssistant, entry: VagConnectConfigEntry, vins: list[str]
) -> None:
    """Move this companion entry's ``{vin}_{key}`` entities to ``{vin}_companion_{key}``.

    Keeps each entity's entity_id, name and history; only the registry's
    unique id changes, so the platforms find them again under the new id.
    An id already in the namespace stays (upstream's reset button was
    ``{vin}_companion_reset_button`` from the start), and a doubled
    ``{vin}_companion_companion_{key}`` loses one infix. Entry-scoped ids
    (``{entry_id}_…``) stay.
    """
    infix = f"{COMPANION_UNIQUE_ID_INFIX}_"
    registry = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        uid = reg_entry.unique_id or ""
        vin = next((v for v in vins if uid.startswith(f"{v}_")), None)
        if vin is None:
            continue
        key = uid[len(vin) + 1:]
        if key.startswith(infix * 2):
            key = key[len(infix) * 2:]
        elif key.startswith(infix):
            continue
        new_uid = vehicle_unique_id(vin, key, companion=True)
        if registry.async_get_entity_id(reg_entry.domain, DOMAIN, new_uid):
            continue
        registry.async_update_entity(reg_entry.entity_id, new_unique_id=new_uid)


async def async_migrate_entry(
    hass: HomeAssistant, entry: VagConnectConfigEntry  # noqa: ARG001
) -> bool:
    """v2.2.0 — ConfigEntry migration handler stub for future-proofing.

    Why this exists even though ``VERSION = 1`` has never bumped:

    Multiple competitor projects (upstream #728 + mitch-dc #303)
    silently broke when a future HA Core release changed how
    ``ConfigEntry.data`` is serialised on disk. Without
    ``async_migrate_entry``, HA falls back to "invalid credentials" or
    "config entry not loaded" with NO actionable hint for the user.

    We declare this stub NOW so the moment we genuinely need a v1 → v2
    migration (e.g. when v3.0.0 restructures ``entry.data`` into
    ``{auth, options, profiles}`` shape), the code-path is already
    wired and tested. v1 entries unchanged → ``return True`` no-op.

    Sheldon-precision: HA's migration contract requires the handler to:
    1. Read ``entry.version`` (default 1) + ``entry.minor_version`` (HA 2024.10+)
    2. Mutate ``hass.config_entries.async_update_entry(entry, data=...)`` if needed
    3. ``return True`` on success, ``False`` to mark entry as failed-migration

    Today: stub returns True for every entry version (cap at the current
    ``VERSION = 1`` declared in ``config_flow.py``). When v2 ships, this
    function gets the actual migration logic — config entries on disk
    carry their version number so old + new can coexist during HACS
    update install.

    Marketing note: "Suit up!" — Barney Stinson, before every HA Core
    deprecation cliff. v2.2.0 ships the suit so v3.0.0 is fully dressed.
    """
    _LOGGER.debug(
        "vag_connect: async_migrate_entry called for entry version=%s "
        "(no migration needed at v2.2.0 — stub ready for future v1→v2)",
        getattr(entry, "version", 1),
    )
    # Future: when VERSION bumps to 2, add the data-shape conversion
    # here. Pattern reference: upstream PR #703 (v1.x → v2.0
    # runtime_data migration), Skoda PR #1078 (same).
    return True


def _register_services(hass: HomeAssistant) -> None:
    """Register all VW Group Connect action services."""

    def _coord(vin: str) -> VagConnectCoordinator:
        c = _get_coordinator(hass, vin)
        if c is None:
            raise ServiceValidationError(
                f"Vehicle '…{vin[-6:]}' not found.",
                translation_domain=DOMAIN,
                translation_key="vehicle_not_found",
            )
        return c

    def _coord_writeable(vin: str) -> VagConnectCoordinator:
        """v1.13.0 (#63 Phase 2) — like _coord but blocks if read-only.

        Service-call-side enforcement so YAML automations can't bypass
        the entity-side read-only filter (Phase 1 only blocked entity
        creation; raw service calls still went through).
        """
        c = _coord(vin)
        # The same car in a read-only entry and a writable one: use the
        # writable one instead of failing on whichever entry was set up first.
        c = next(
            (o for o in _get_coordinators(hass, vin) if not o.is_read_only()), c
        )
        if c.is_read_only():
            # #543 — a portal/website car is STRUCTURALLY read-only: the
            # token has no command path, so "disable the option" is wrong
            # advice. Use an honest message that says it isn't toggleable.
            if c.is_structural_read_only():
                # v2.20.0 — SEAT/CUPRA are attestation-walled, not portal-gated;
                # give the honest device-attestation message rather than the
                # EU-Data-Act-portal one.
                if str(c.entry.data.get(CONF_BRAND, "")).lower() in ("seat", "cupra"):
                    raise ServiceValidationError(
                        "VW blocks remote commands for SEAT/CUPRA behind a "
                        "Google device-attestation check that only the official "
                        "app on a real phone can pass, so lock/climate/charging "
                        "can't be sent from here. This is a permanent VW-side "
                        "lockdown, not a setting — vehicle data still updates.",
                        translation_domain=DOMAIN,
                        translation_key="read_only_attestation_blocked",
                    )
                raise ServiceValidationError(
                    "This vehicle connects through VW's read-only EU Data "
                    "Act portal, so remote commands aren't available for it.",
                    translation_domain=DOMAIN,
                    translation_key="read_only_portal_active",
                )
            raise ServiceValidationError(
                "Read-only mode is enabled. Disable it in the integration "
                "options to send vehicle commands.",
                translation_domain=DOMAIN,
                translation_key="read_only_mode_active",
            )
        return c

    async def _handle_lock(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_lock(call.data["vin"])

    async def _handle_unlock(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_unlock(call.data["vin"])

    async def _handle_unlock_trunk(call: ServiceCall) -> None:
        """Porsche-only tailgate unlock (My Porsche 20.26.37 ``TRUNK_UNLOCK``).

        Same shape as ``_handle_unlock`` — VIN in, read-only/portal gate via
        ``_coord_writeable`` — because it is the same class of action. The
        brand + capability gate and the S-PIN requirement live in the
        coordinator method, next to the command dispatch they protect.
        """
        await _coord_writeable(call.data["vin"]).async_unlock_trunk(call.data["vin"])

    async def _handle_start_clim(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_start_climatisation(call.data["vin"])

    def _resolve_device_to_vin(device_id: str) -> str:
        """v2.10.0 - map an HA device_id to the VIN it represents.

        The integration registers each vehicle with identifier
        ``(DOMAIN, vin)`` (see ``entity_base.VagBaseEntity.device_info``).
        Service handlers that use the ``device`` selector take a
        device_id and must resolve back to the VIN before dispatching
        to the coordinator.

        Raises ``ServiceValidationError`` with the standard
        ``vehicle_not_found`` translation key when the device is
        unknown or does not carry a VAG identifier.
        """
        registry = dr.async_get(hass)
        device = registry.async_get(device_id)
        if device is None:
            raise ServiceValidationError(
                f"Device '{device_id}' not found.",
                translation_domain=DOMAIN,
                translation_key="vehicle_not_found",
            )
        for ident_domain, ident_value in device.identifiers:
            if ident_domain == DOMAIN:
                return str(ident_value)
        raise ServiceValidationError(
            f"Device '{device_id}' is not a VW Group Connect vehicle.",
            translation_domain=DOMAIN,
            translation_key="vehicle_not_found",
        )

    async def _handle_start_climate_control(call: ServiceCall) -> None:
        """v2.10.0 - rich climate-start with per-seat + mode payload.

        Resolves the device_id to a VIN and forwards every optional
        payload field to the coordinator. Coordinator routes the call
        to Audi / VW EU CARIAD-BFF clients; other brands fall through
        to the basic climatisation start.
        """
        vin = _resolve_device_to_vin(str(call.data["device_id"]))
        coord = _coord_writeable(vin)
        temp_c = call.data.get("temp_c")
        await coord.async_start_climate_control(
            vin,
            temp_c=float(temp_c) if temp_c is not None else None,
            glass_heating=call.data.get("glass_heating"),
            seat_fl=call.data.get("seat_fl"),
            seat_fr=call.data.get("seat_fr"),
            seat_rl=call.data.get("seat_rl"),
            seat_rr=call.data.get("seat_rr"),
            climatisation_at_unlock=call.data.get("climatisation_at_unlock"),
            climatisation_mode=call.data.get("climatisation_mode"),
        )

    async def _handle_stop_clim(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_stop_climatisation(call.data["vin"])

    async def _handle_start_charge(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_start_charging(call.data["vin"])

    async def _handle_stop_charge(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_stop_charging(call.data["vin"])

    async def _handle_start_window(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_start_window_heating(call.data["vin"])

    async def _handle_stop_window(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_stop_window_heating(call.data["vin"])

    async def _handle_wake(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_wake_vehicle(call.data["vin"])

    async def _handle_flash(call: ServiceCall) -> None:
        # #1009 — both optional; omitting them reproduces the previous fixed
        # 10-second lights-only signal.
        await _coord_writeable(call.data["vin"]).async_flash_lights(
            call.data["vin"],
            duration_s=int(call.data.get("duration_seconds", 10)),
            honk=call.data.get("signal_type") == "horn_and_lights",
        )

    async def _handle_set_target_soc(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_set_target_soc(
            call.data["vin"], int(call.data["target"])
        )

    async def _handle_set_location_target_soc(call: ServiceCall) -> None:
        """v2.31.0 (#25) — Škoda per-location target SoC (charging profile)."""
        await _coord_writeable(call.data["vin"]).async_set_profile_target_soc(
            call.data["vin"], call.data["profile_id"], int(call.data["target"])
        )

    async def _handle_set_seat_heating(call: ServiceCall) -> None:
        """v2.31.0 — Škoda per-seat heating; only the seats given change."""
        await _coord_writeable(call.data["vin"]).async_set_seat_heating(
            call.data["vin"],
            front_left=call.data.get("front_left"),
            front_right=call.data.get("front_right"),
            rear_left=call.data.get("rear_left"),
            rear_right=call.data.get("rear_right"),
        )

    async def _handle_set_clim_temp(call: ServiceCall) -> None:
        await _coord_writeable(call.data["vin"]).async_set_climatisation_temperature(
            call.data["vin"], float(call.data["temperature"])
        )

    async def _handle_request_historical_export(call: ServiceCall) -> None:
        # Phase C — portal read op, so _coord (not _coord_writeable): the cars
        # that have this export are exactly the read-only portal ones.
        await _coord(call.data["vin"]).async_request_historical_export(
            call.data["vin"]
        )

    async def _handle_import_historical_export(call: ServiceCall) -> None:
        await _coord(call.data["vin"]).async_import_historical_export(
            call.data["vin"]
        )

    async def _handle_import_export_file(call: ServiceCall) -> None:
        # Offline import of a EU Data Act export ZIP the user downloaded from the
        # portal by hand (no portal session needed), for cars whose data cannot
        # be fetched through the connector's own portal channel.
        await _coord(call.data["vin"]).async_import_export_file(
            call.data["vin"], call.data["file"]
        )

    async def _handle_cancel_historical_export(call: ServiceCall) -> None:
        # #1273 — off-switch for an accidentally-triggered one-time export.
        await _coord(call.data["vin"]).async_cancel_historical_export(
            call.data["vin"]
        )

    async def _handle_set_departure_timer(call: ServiceCall) -> None:
        # v2.0.0 (Big-Bang) — accept optional ``recurring_on`` weekday
        # list (e.g. ``["MONDAY","TUESDAY","FRIDAY"]``). Forwarded to
        # the brand client; ignored by clients that don't support
        # weekly preheat (e.g. Porsche).
        # v4.7.11 (departure-timer-rich-setter) — forward the optional rich
        # fields (charging / climatisation / target SoC / one-off day). The
        # CARIAD client sends them only for test-cohort entries; the companion
        # (ADB) client refuses the first three and honours ``one_off_day``.
        coord = _coord_writeable(call.data["vin"])
        # ``enabled`` may be left out on the companion (ADB) channel, to edit
        # only the time or days; the cloud clients still need it.
        if "enabled" not in call.data and not coord.is_companion():
            raise ServiceValidationError(
                "Set 'enabled' for this vehicle's departure timer: its "
                "connection needs it. Only the companion (ADB) channel can "
                "leave it out.",
                translation_domain=DOMAIN,
                translation_key="departure_timer_enabled_required",
            )
        await coord.async_set_departure_timer(
            call.data["vin"],
            int(call.data["timer_id"]),
            call.data["enabled"] if "enabled" in call.data else None,
            call.data.get("departure_time"),
            call.data.get("recurring_on"),
            charging=call.data.get("charging"),
            climatisation=call.data.get("climatisation"),
            target_soc_pct=call.data.get("target_soc_pct"),
            one_off_day=call.data.get("one_off_day"),
        )

    async def _handle_engine_start(call: ServiceCall) -> None:
        """v1.14.0 (#28) — Audi ICE Remote Engine Start.

        S-PIN is taken from the saved config entry, NOT from the service
        call (so it never lands in HA service-call logs). Returns
        ``ServiceValidationError`` if the brand isn't audi or no S-PIN
        is configured.
        """
        await _coord_writeable(call.data["vin"]).async_engine_start(call.data["vin"])

    async def _handle_engine_stop(call: ServiceCall) -> None:
        """v1.14.0 (#28) — Audi ICE Remote Engine Stop. No S-PIN required."""
        await _coord_writeable(call.data["vin"]).async_engine_stop(call.data["vin"])

    # ── v1.17.1 (Bruno-Collection) — SEAT/CUPRA new commands ────────

    async def _handle_start_ventilation(call: ServiceCall) -> None:
        """v1.17.1 — SEAT/CUPRA cabin ventilation start (Bruno seq 31)."""
        await _coord_writeable(call.data["vin"]).async_start_ventilation(
            call.data["vin"]
        )

    async def _handle_stop_ventilation(call: ServiceCall) -> None:
        """v1.17.1 — Ventilation stop (Bruno seq 32)."""
        await _coord_writeable(call.data["vin"]).async_stop_ventilation(
            call.data["vin"]
        )

    async def _handle_start_aux_heating(call: ServiceCall) -> None:
        """v1.17.1 — Webasto auxiliary heating start (SecToken required).

        S-PIN taken from saved config entry — never lands in service-call log.
        """
        await _coord_writeable(call.data["vin"]).async_start_aux_heating(
            call.data["vin"]
        )

    async def _handle_stop_aux_heating(call: ServiceCall) -> None:
        """v1.17.1 — Webasto stop (no S-PIN per Bruno seq 30)."""
        await _coord_writeable(call.data["vin"]).async_stop_aux_heating(
            call.data["vin"]
        )

    async def _handle_send_destination(call: ServiceCall) -> None:
        """v1.17.1 (#36) — Send navigation destination to vehicle."""
        await _coord_writeable(call.data["vin"]).async_send_destination(
            call.data["vin"],
            float(call.data["latitude"]),
            float(call.data["longitude"]),
            str(call.data["name"]),
            city=str(call.data.get("city", "")),
            country=str(call.data.get("country", "")),
            state=str(call.data.get("state", "")),
            street=str(call.data.get("street", "")),
            house_number=str(call.data.get("house_number", "")),
            zip_code=str(call.data.get("zip_code", "")),
        )

    async def _handle_update_charging_settings(call: ServiceCall) -> None:
        """v2.10.0 Group B - SEAT/CUPRA settable charge plan.

        At least one of ``target_soc`` / ``max_charge_current`` /
        ``auto_unlock_charge`` must be present. The brand client raises
        ValueError when every payload field is None, which surfaces as
        a ServiceValidationError after we re-cast it.
        """
        vin = str(call.data["vin"])
        try:
            await _coord_writeable(vin).async_update_charging_settings(
                vin,
                target_soc=call.data.get("target_soc"),
                max_charge_current=call.data.get("max_charge_current"),
                auto_unlock_charge=call.data.get("auto_unlock_charge"),
            )
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc

    async def _handle_refresh(_call: ServiceCall) -> None:
        """Pull latest cloud-cached state — does NOT wake the vehicle.

        v1.13.0 (#63 Phase 3) — explicit semantic separation. This
        service triggers ``async_request_refresh`` which polls the
        manufacturer backend for the cached vehicle state. The vehicle
        stays asleep. Use ``wake_vehicle`` instead if you need a fresh
        live reading from the car (counts against daily wake budget).
        """
        for entry in hass.config_entries.async_entries(DOMAIN):
            if hasattr(entry, "runtime_data"):
                await entry.runtime_data.async_request_refresh()

    async def _handle_refresh_cloud_cache(_call: ServiceCall) -> None:
        """v1.13.0 (#63 Phase 3) — semantic alias for ``refresh_vehicle``.

        Same behaviour: pulls cloud-cached state, does NOT wake the car.
        New name makes the contract explicit; old name kept for
        backwards-compat (existing automations don't break).
        """
        await _handle_refresh(_call)

    async def _handle_show_vag(_call: ServiceCall) -> None:
        """v2.2.3 — Community easter-egg ``show_vag()``.

        Background (Great VAG Renaming of 2026): multiple humorous
        comments in the Home Assistant UK + "HA Ideas, Projects and
        Solutions" Facebook groups pointed out that "VAG" — the official
        DACH abbreviation for Volkswagen AG — reads quite differently
        in English. Si Gregory suggested the project rename, Ben Johnson
        seconded it, Evets David asked "Is it a dating integration?",
        Stuart McBride added his support, and Jordan Waeles topped it
        with a brilliant Pandas-style ``show_vag()`` joke.

        We're keeping the spirit alive: this service is the officially
        supported easter egg honouring that thread. Creates a
        persistent_notification with the credits + a list of currently
        connected vehicles per config entry.

        Always-works contract: with zero vehicles configured (fresh
        install) we still render — placeholder line instead of error.
        """
        from homeassistant.components import persistent_notification  # noqa: PLC0415

        _LOGGER.info(
            "show_vag() called — community easter egg triggered"
        )

        # Collect display lines per vehicle across ALL config entries.
        # Order: entry-added order → VIN-sorted within entry (stable
        # for screenshots).
        vehicle_lines: list[str] = []
        for entry in hass.config_entries.async_entries(DOMAIN):
            coordinator: VagConnectCoordinator | None = getattr(
                entry, "runtime_data", None
            )
            if coordinator is None:
                continue
            brand = str(entry.data.get(CONF_BRAND, "")).strip() or "(unknown brand)"
            vehicles_map = getattr(coordinator, "vehicles", None) or {}
            for vin in sorted(vehicles_map.keys()):
                v = vehicles_map.get(vin) or {}
                # Prefer human-friendly name; fallback chain mirrors
                # device-info name resolution in entity_base.
                display = (
                    v.get("media_short_name")
                    or v.get("model")
                    or v.get("media_long_name")
                    or "(unnamed vehicle)"
                )
                vehicle_lines.append(f"• {display} — {brand}")

        if not vehicle_lines:
            vehicle_lines = ["• (no vehicles configured yet)"]

        vehicles_block = "\n".join(vehicle_lines)
        message = (
            "In honour of the Great VAG Renaming of 2026.\n"
            "\n"
            "Originally inspired by Jordan Waeles' immortal Pandas-style "
            "comment. With gratitude to: Si Gregory, Ben Johnson, "
            "Evets David, Stuart McBride, and the HA UK + HA Ideas "
            "communities.\n"
            "\n"
            "Currently connected vehicles:\n"
            f"{vehicles_block}\n"
            "\n"
            "Keep the wheels turning. "
        )
        persistent_notification.async_create(
            hass,
            message,
            title=" Easter Egg unlocked: show_vag()",
            notification_id=f"{DOMAIN}_show_vag",
        )

    for name, handler, schema in [
        ("lock",                           _handle_lock,                SERVICE_VIN_SCHEMA),
        ("unlock",                         _handle_unlock,              SERVICE_VIN_SCHEMA),
        # Porsche tailgate unlock — VIN only, exactly like ``unlock``: the
        # S-PIN comes from the config entry, never from the service call, so
        # automations never carry the PIN in plain YAML.
        ("unlock_trunk",                   _handle_unlock_trunk,        SERVICE_VIN_SCHEMA),
        ("start_climatisation",            _handle_start_clim,          SERVICE_VIN_SCHEMA),
        ("stop_climatisation",             _handle_stop_clim,           SERVICE_VIN_SCHEMA),
        ("start_charging",                 _handle_start_charge,        SERVICE_VIN_SCHEMA),
        ("stop_charging",                  _handle_stop_charge,         SERVICE_VIN_SCHEMA),
        ("start_window_heating",           _handle_start_window,        SERVICE_VIN_SCHEMA),
        ("stop_window_heating",            _handle_stop_window,         SERVICE_VIN_SCHEMA),
        ("wake_vehicle",                   _handle_wake,                SERVICE_VIN_SCHEMA),
        ("flash_lights",                   _handle_flash,               SERVICE_FLASH_SCHEMA),
        ("request_historical_export",      _handle_request_historical_export, SERVICE_VIN_SCHEMA),
        ("import_historical_export",       _handle_import_historical_export,  SERVICE_VIN_SCHEMA),
        ("import_export_file",             _handle_import_export_file,        SERVICE_IMPORT_FILE_SCHEMA),
        ("cancel_historical_export",       _handle_cancel_historical_export,  SERVICE_VIN_SCHEMA),
        ("refresh_vehicle",                _handle_refresh,             vol.Schema({})),
        # v1.13.0 (#63 Phase 3) — explicit semantic-clear alias.
        ("refresh_cloud_cache",            _handle_refresh_cloud_cache, vol.Schema({})),
        # v2.2.3 — Community easter-egg ``show_vag()``. No params.
        # In honour of Jordan Waeles + the FB-thread renaming-suggestion.
        ("show_vag",                       _handle_show_vag,            vol.Schema({})),
        ("set_target_soc",                 _handle_set_target_soc,
            vol.Schema({
                vol.Required("vin"):    str,
                vol.Required("target"): vol.All(vol.Coerce(int), vol.Range(20, 100)),
            })),
        # v2.31.0 (#25) — Škoda per-location target SoC (a charging profile),
        # distinct from the global set_target_soc above.
        ("set_location_target_soc",        _handle_set_location_target_soc,
            vol.Schema({
                vol.Required("vin"):        cv.string,
                vol.Required("profile_id"): vol.Coerce(int),
                vol.Required("target"):     vol.All(vol.Coerce(int), vol.Range(20, 100)),
            })),
        # v2.31.0 — Škoda per-seat heating; at least one seat must be given.
        ("set_seat_heating",               _handle_set_seat_heating,
            vol.Schema(vol.All(
                {
                    vol.Required("vin"):         cv.string,
                    vol.Optional("front_left"):  cv.boolean,
                    vol.Optional("front_right"): cv.boolean,
                    vol.Optional("rear_left"):   cv.boolean,
                    vol.Optional("rear_right"):  cv.boolean,
                },
                cv.has_at_least_one_key(
                    "front_left", "front_right", "rear_left", "rear_right"
                ),
            ))),
        ("set_climatisation_temperature",  _handle_set_clim_temp,
            vol.Schema({
                vol.Required("vin"):         str,
                vol.Required("temperature"): vol.All(vol.Coerce(float), vol.Range(16, 30)),
            })),
        # v2.10.0 Group B - SEAT/CUPRA settable charge plan
        # (POST /v1/vehicles/{vin}/charging/actions/update-settings).
        # At least one of the three optional payload fields must be
        # provided; the coordinator rejects an empty body with a clear
        # ServiceValidationError.
        ("update_charging_settings",       _handle_update_charging_settings,
            vol.Schema({
                vol.Required("vin"):       cv.string,
                vol.Optional("target_soc"):
                    vol.All(vol.Coerce(int), vol.Range(20, 100)),
                vol.Optional("max_charge_current"): vol.In(
                    ["maximum", "reduced"]
                ),
                vol.Optional("auto_unlock_charge"): cv.boolean,
            })),
        ("set_departure_timer",            _handle_set_departure_timer,
            vol.Schema({
                vol.Required("vin"):            cv.string,
                vol.Required("timer_id"):       vol.All(vol.Coerce(int), vol.In([1, 2, 3])),
                vol.Optional("enabled"):        cv.boolean,
                vol.Optional("departure_time"): cv.string,
                # v2.0.0 (Big-Bang) — weekly preheat schedule. Each
                # element must be one of the ISO weekday names
                # (UPPER-case canonical, the client also accepts
                # mixed-case inputs).
                vol.Optional("recurring_on"):   vol.All(
                    cv.ensure_list, [cv.string]
                ),
                # v4.7.11 (departure-timer-rich-setter, myskoda #631/#640) —
                # optional rich fields; the CARIAD test-cohort path sends them,
                # the companion (ADB) refuses charging/climatisation/target SoC
                # and honours one_off_day, the other brands ignore them.
                vol.Optional("charging"):       cv.boolean,
                vol.Optional("climatisation"):  cv.boolean,
                vol.Optional("target_soc_pct"): vol.All(
                    vol.Coerce(int), vol.Range(min=10, max=100)
                ),
                vol.Optional("one_off_day"):    cv.string,
            })),
        # v1.14.0 (#28) — Audi-only ICE Remote Engine Start/Stop.
        ("engine_start",                   _handle_engine_start,        SERVICE_VIN_SCHEMA),
        ("engine_stop",                    _handle_engine_stop,         SERVICE_VIN_SCHEMA),
        # v1.17.1 (Bruno-Collection) — SEAT/CUPRA new commands.
        ("start_ventilation",              _handle_start_ventilation,   SERVICE_VIN_SCHEMA),
        ("stop_ventilation",               _handle_stop_ventilation,    SERVICE_VIN_SCHEMA),
        ("start_aux_heating",              _handle_start_aux_heating,   SERVICE_VIN_SCHEMA),
        ("stop_aux_heating",               _handle_stop_aux_heating,    SERVICE_VIN_SCHEMA),
        ("send_destination",               _handle_send_destination,
            vol.Schema({
                vol.Required("vin"):       cv.string,
                vol.Required("latitude"):  vol.All(vol.Coerce(float), vol.Range(-90, 90)),
                vol.Required("longitude"): vol.All(vol.Coerce(float), vol.Range(-180, 180)),
                vol.Required("name"):      cv.string,
                vol.Optional("city"):         cv.string,
                vol.Optional("country"):      cv.string,
                vol.Optional("state"):        cv.string,
                vol.Optional("street"):       cv.string,
                vol.Optional("house_number"): cv.string,
                vol.Optional("zip_code"):     cv.string,
            })),
        # v2.10.0 - Rich climate-start (Audi + VW EU CARIAD-BFF).
        # Uses device_id selector instead of VIN; other brands fall
        # through to the basic ``start_climatisation`` service in
        # the coordinator dispatch.
        ("start_climate_control",          _handle_start_climate_control,
            vol.Schema({
                vol.Required("device_id"):                cv.string,
                vol.Optional("temp_c"):
                    vol.All(vol.Coerce(float), vol.Range(15, 30)),
                vol.Optional("glass_heating"):            cv.boolean,
                vol.Optional("seat_fl"):                  cv.boolean,
                vol.Optional("seat_fr"):                  cv.boolean,
                vol.Optional("seat_rl"):                  cv.boolean,
                vol.Optional("seat_rr"):                  cv.boolean,
                vol.Optional("climatisation_at_unlock"):  cv.boolean,
                vol.Optional("climatisation_mode"):
                    vol.In(["comfort", "economy"]),
            })),
    ]:
        hass.services.async_register(DOMAIN, name, handler, schema)

    # ── v2.0.0 (Big-Bang) — find_charging_stations (response-capable) ──
    # Returns a list of POI station dicts to the caller via HA's
    # ``response_variable:`` field. Cariad-BFF only (Audi + VW EU).
    async def _handle_find_charging_stations(call: ServiceCall) -> ServiceResponse:
        coord = _coord_writeable(call.data["vin"])
        try:
            stations = await coord.async_find_charging_stations(
                latitude=float(call.data["latitude"]),
                longitude=float(call.data["longitude"]),
                radius_m=int(call.data.get("radius_m", 5000)),
                max_results=int(call.data.get("max_results", 25)),
            )
        except AttributeError as exc:
            raise ServiceValidationError(str(exc)) from exc
        # mypy: ServiceResponse is JSON-serialisable. Cast the list of
        # dicts so the ``ServiceResponse`` Mapping type-check passes —
        # the runtime value is unchanged.
        response: ServiceResponse = {
            "stations": list(stations),
            "count": len(stations),
        }
        return response

    hass.services.async_register(
        DOMAIN,
        "find_charging_stations",
        _handle_find_charging_stations,
        vol.Schema({
            vol.Required("vin"):       cv.string,
            vol.Required("latitude"):  vol.All(vol.Coerce(float), vol.Range(-90, 90)),
            vol.Required("longitude"): vol.All(vol.Coerce(float), vol.Range(-180, 180)),
            vol.Optional("radius_m"):  vol.All(vol.Coerce(int), vol.Range(100, 100_000)),
            vol.Optional("max_results"): vol.All(vol.Coerce(int), vol.Range(1, 100)),
        }),
        # OPTIONAL (not ONLY) — Hassfest requires services with
        # ``response: only`` to declare a target entity, but our
        # service is account-level (VIN in data, not a target). With
        # OPTIONAL the response variable still works for callers but
        # Hassfest is happy.
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def _handle_ask_assistant(call: ServiceCall) -> ServiceResponse:
        """v2.31.0 — MyŠkoda AI assistant ("Laura"): prompt in, answer out."""
        coord = _coord_writeable(call.data["vin"])
        try:
            result = await coord.async_ask_assistant(
                call.data["vin"],
                str(call.data["prompt"]),
                timezone=str(call.data.get("timezone", "")),
                session_id=call.data.get("session_id"),
            )
        except AttributeError as exc:
            raise ServiceValidationError(str(exc)) from exc
        response: ServiceResponse = {
            "summary": result.get("summary"),
            "type": result.get("type"),
            # keep the session id so a follow-up call can continue the thread
            "session_id": result.get("sessionId"),
            # v3.0.0 — surface the structured route details (waypoints / charging
            # stops) instead of dropping them, so a route→nav-to-car automation
            # can read coordinates directly rather than parsing Laura's prose.
            "route_details": result.get("routeDetails"),
        }
        return response

    hass.services.async_register(
        DOMAIN,
        "ask_assistant",
        _handle_ask_assistant,
        vol.Schema({
            vol.Required("vin"):        cv.string,
            vol.Required("prompt"):     cv.string,
            vol.Optional("timezone"):   cv.string,
            vol.Optional("session_id"): cv.string,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )

    # v2.10.0 unified execute_vehicle_action dispatcher.
    # Pattern observed in arjenvrh/audi_connect_ha v2.1.0: instead of
    # the user scrolling through 10+ separate per-action services in
    # the Lovelace service picker, expose ONE service with an action
    # dropdown. The per-action services above stay registered for
    # backwards-compat, so existing automations that already call
    # ``vag_connect.lock``, etc. keep working unchanged.
    #
    # The service is device-targeted (uses ``device_id``, not ``vin``)
    # to fit the HA Lovelace UX. We resolve device_id to VIN via the
    # device registry. Every VW Group Connect device is keyed by
    # ``identifiers={(DOMAIN, vin)}`` (see ``entity_base.device_info``)
    # so the resolution is a single registry lookup.
    async def _handle_execute_vehicle_action(call: ServiceCall) -> None:
        device_id: str = call.data["device_id"]
        action: str = call.data["action"]

        method_name = EXECUTE_VEHICLE_ACTION_MAP.get(action)
        if method_name is None:
            # vol.In(...) on the schema would already reject this, but
            # guard defensively in case the schema is loosened later.
            raise HomeAssistantError(f"Unknown action: {action}")

        device_reg = dr.async_get(hass)
        device = device_reg.async_get(device_id)
        if device is None:
            raise ServiceValidationError(
                f"Device '{device_id}' not found.",
                translation_domain=DOMAIN,
                translation_key="vehicle_not_found",
            )

        vin: str | None = None
        for domain, ident in device.identifiers:
            if domain == DOMAIN:
                vin = ident
                break
        if vin is None:
            raise ServiceValidationError(
                f"Device '{device_id}' is not a VW Group Connect vehicle.",
                translation_domain=DOMAIN,
                translation_key="vehicle_not_found",
            )

        # _coord_writeable enforces both vehicle-known + read-only-mode
        # gates, identical to the per-action services so behaviour is
        # bit-for-bit equivalent.
        coordinator = _coord_writeable(vin)
        method = getattr(coordinator, method_name)
        await method(vin)

    hass.services.async_register(
        DOMAIN,
        "execute_vehicle_action",
        _handle_execute_vehicle_action,
        schema=vol.Schema({
            vol.Required("device_id"): cv.string,
            vol.Required("action"):    vol.In(list(EXECUTE_VEHICLE_ACTION_MAP.keys())),
        }),
    )

    # v2.8.0 quick-win B — vag_connect.open_app event-emitter service.
    # Lives in services.py to keep the deeplink-scheme + payload logic
    # isolated from the action-dispatch services above.
    from .services import async_register_open_app_service  # noqa: PLC0415
    async_register_open_app_service(hass)

    # v2.15.5 — vag_connect.abrp_send. Builds + POSTs the targeted vehicle's
    # current telemetry to A Better Routeplanner. Accepts EITHER a device_id
    # (Lovelace UX) or a bare vin, plus optional inline api_key + token that
    # override the stored options. This is an OUTBOUND push, NOT a command to
    # the car, so it deliberately uses ``_coord`` (not ``_coord_writeable``):
    # read-only entries can still push telemetry. On success the coordinator
    # records the fingerprint so the "ABRP data changed" sensor resets.
    async def _handle_abrp_send(call: ServiceCall) -> None:
        device_id = call.data.get("device_id")
        vin = call.data.get("vin")
        if not vin and device_id:
            vin = _resolve_device_to_vin(str(device_id))
        if not vin:
            raise ServiceValidationError(
                "abrp_send needs either a device_id or a vin.",
                translation_domain=DOMAIN,
                translation_key="vehicle_not_found",
            )
        await _coord(str(vin)).async_abrp_send(
            str(vin),
            api_key=call.data.get("api_key"),
            token=call.data.get("token"),
        )

    hass.services.async_register(
        DOMAIN,
        "abrp_send",
        _handle_abrp_send,
        schema=vol.Schema({
            vol.Optional("device_id"): cv.string,
            vol.Optional("vin"):       cv.string,
            vol.Optional("api_key"):   cv.string,
            vol.Optional("token"):     cv.string,
        }),
    )


async def async_remove_entry(hass: HomeAssistant, entry: VagConnectConfigEntry) -> None:
    """Clean up persisted IDK tokens when the user removes the integration.

    v1.19.2 (#118 follow-up) — coordinator's TokenStorage writes
    tokens to ``.storage/vag_connect_tokens_<entry_id>``; on
    full-remove (not reload!) we delete that file so the next
    setup of this same brand+account doesn't accidentally pick up
    stale tokens that were issued for a now-removed config-entry.
    """
    from homeassistant.helpers.storage import Store  # noqa: PLC0415
    from .cariad.auth._token_storage import (  # noqa: PLC0415
        TokenStorage,
        storage_key_for_entry,
        _STORAGE_VERSION,
    )
    store: Store[dict[str, Any]] = Store(
        hass, _STORAGE_VERSION, storage_key_for_entry(entry.entry_id),
    )
    storage = TokenStorage(store)
    await storage.clear()
    # #1879 - the portal-fallback notice is persistent; it goes with its entry.
    try:
        from .repairs import clear_issue_portal_fallback  # noqa: PLC0415

        clear_issue_portal_fallback(hass, entry.entry_id)
    except Exception:  # noqa: BLE001
        pass
    # The opt-in held push source keeps its own small store (a linked dongle's
    # last reading). It is keyed by the entry id, so a removed entry would
    # leave it behind for good. Fail-soft: a leftover file must not block the
    # removal the user asked for.
    try:
        from .held_push import async_remove_held_store  # noqa: PLC0415

        await async_remove_held_store(hass, entry.entry_id)
    except Exception:  # noqa: BLE001
        pass
    # The Spritmonitor.de charging log's state (plug-ins, what was sent, the
    # salt of its entry keys) is keyed by the entry id as well.
    try:
        from .spritmonitor_push import async_remove_store  # noqa: PLC0415

        await async_remove_store(hass, entry.entry_id)
    except Exception:  # noqa: BLE001
        pass


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: VagConnectConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """#1429 — let the user delete a device Home Assistant shows as "Delete".

    Without this hook HA hides the "Delete" button for every device of the
    integration. A device may go only when it cannot come back on the next
    poll: its VIN is neither in this entry's pushed data nor in its vehicle
    cache.

    A car that still delivers data is kept (``False``) even when switched off:
    a car without a device is polled again at once (``_active_vins``), so
    deleting it would bring it back with all entities and lose the
    deactivation. The account-level settings device, any device without an
    identifier of this domain and everything while the entry is not loaded
    (and so cannot be judged) are kept as well.
    """
    own = {str(i) for d, i in device_entry.identifiers if d == DOMAIN}
    if not own or f"{entry.entry_id}_settings" in own:
        return False
    coordinator: VagConnectCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return False
    live = {str(v) for v in (coordinator.data or {})} | {
        str(v) for v in coordinator.vehicles
    }
    return not (own & live)


async def async_unload_entry(hass: HomeAssistant, entry: VagConnectConfigEntry) -> bool:
    """Unload a config entry."""
    coordinator: VagConnectCoordinator | None = getattr(entry, "runtime_data", None)
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok and coordinator is not None:
        await coordinator.async_shutdown()

    if not hass.config_entries.async_entries(DOMAIN):
        for svc in [
            "lock", "unlock", "start_climatisation", "stop_climatisation",
            "start_charging", "stop_charging", "start_window_heating",
            "stop_window_heating", "wake_vehicle", "flash_lights",
            "refresh_vehicle", "refresh_cloud_cache", "set_target_soc",
            "set_climatisation_temperature", "set_departure_timer",
            "engine_start", "engine_stop",
            # v1.17.1 (Bruno-Collection)
            "start_ventilation", "stop_ventilation",
            "start_aux_heating", "stop_aux_heating",
            "send_destination",
            # v2.0.0 (Big-Bang)
            "find_charging_stations",
            # v2.2.3 — Community easter-egg
            "show_vag",
            # v2.8.0 quick-win B — native-app deeplink emitter
            "open_app",
            # v2.10.0 unified action dispatcher
            "execute_vehicle_action",
            # v2.10.0 rich climate-start (Audi + VW EU CARIAD-BFF)
            "start_climate_control",
            # v2.10.0 Group B - SEAT/CUPRA settable charge plan
            "update_charging_settings",
            # v2.15.5 — ABRP (A Better Routeplanner) telemetry push
            "abrp_send",
            # v3.0.0 (Škoda Wave) — new Škoda services
            "set_location_target_soc",
            "set_seat_heating",
            "ask_assistant",
            # Porsche tailgate unlock (experimental)
            "unlock_trunk",
        ]:
            if hass.services.has_service(DOMAIN, svc):
                hass.services.async_remove(DOMAIN, svc)
        # v3.0.0 — last entry gone: drop the LLM API registration too.
        _unregister_llm_api(hass)

    return bool(unload_ok)


async def _async_update_listener(
    hass: HomeAssistant, entry: VagConnectConfigEntry
) -> None:
    """Handle options changes — reload only when credentials change.

    scan_interval and spin are applied live without a full reload:
    - scan_interval: _poll_loop re-reads it on every iteration
    - spin: coordinator reads it directly from entry.data at command time

    A full reload is only triggered when brand, username or password changes
    (those require a new authenticated API client). Companion wake/sleep and
    close-app flags are pushed to the live transport instead: a reload would
    build a new channel with no write-interval memory.
    """
    coordinator: VagConnectCoordinator | None = getattr(entry, "runtime_data", None)

    # v4.7.10 (#465, toglo) — ignore our OWN entry writes. The coordinator
    # persists rotated vw.de/MBB cookies+tokens (and other bookkeeping) back into
    # the entry on nearly every poll via ``_self_update_entry``; treating each of
    # those as a user settings change fired ``async_request_refresh``, which drove
    # the next persist -> a self-sustaining ~10-16 s refresh loop that pounded
    # identity.vwgroup.io and flip-flopped the per-source sensors. When the live
    # entry still matches the fingerprint the coordinator recorded for its last
    # write, this update carried no user change: skip the refresh (and the
    # soft-update) entirely. A genuine options save (scan interval, S-PIN, cohort
    # toggle) yields a different fingerprint and falls through to reload/soft-apply
    # exactly as before.
    self_fp = getattr(coordinator, "_self_entry_write_fp", None)
    if self_fp is not None and self_fp == entry_settings_fingerprint(
        entry.data, entry.options
    ):
        _LOGGER.debug(
            "VW Group Connect: entry update was our own persistence write "
            "(no settings change) — skipping refresh"
        )
        return

    # Fields that require a full reload (new auth client needed)
    _RELOAD_KEYS = {CONF_BRAND, CONF_USERNAME, CONF_PASSWORD}
    options: dict = dict(entry.options) if entry.options else {}

    changed = {
        k for k in _RELOAD_KEYS
        if entry.data.get(k) != options.get(k, entry.data.get(k))
    }

    if changed:
        _LOGGER.info("VW Group Connect: config changed (%s) — reloading", changed)
        await hass.config_entries.async_reload(entry.entry_id)
    else:
        # Soft update: merge options into entry data so coordinator picks them up
        new_data: dict = {**dict(entry.data), **options}
        hass.config_entries.async_update_entry(entry, data=new_data, options={})
        if coordinator:
            _LOGGER.debug(
                "VW Group Connect: settings applied live (no restart needed)"
            )
            # v2.17.x (#666) — push a later-edited S-PIN into an already-armed
            # MBB command connector so it takes effect without a restart.
            refresh_spin = getattr(coordinator, "_refresh_mbb_command_spin", None)
            if callable(refresh_spin):
                refresh_spin()
            # v4.7.9 (#584/#923) — the test-cohort opt-in was applied at setup
            # only, so toggling it here silently needed a restart. Re-apply live.
            apply_cohort = getattr(coordinator, "_apply_test_cohort", None)
            if callable(apply_cohort):
                try:
                    await apply_cohort()
                except Exception:  # noqa: BLE001 — never break a settings save
                    _LOGGER.debug("test-cohort re-apply skipped", exc_info=True)
            # v4.7.11 (#465/#632/#966) — the vw.de credential-relogin opt-in was
            # applied at setup only, so toggling it here silently needed a restart.
            # Re-apply live, same fail-soft contract as the cohort flag.
            apply_relogin = getattr(coordinator, "_apply_cred_relogin", None)
            if callable(apply_relogin):
                try:
                    await apply_relogin()
                except Exception:  # noqa: BLE001 — never break a settings save
                    _LOGGER.debug("vw.de cred-relogin re-apply skipped", exc_info=True)
            apply_flags = getattr(coordinator, "_apply_companion_transport_flags", None)
            if callable(apply_flags):
                try:
                    await apply_flags()
                except Exception:  # noqa: BLE001 — never break a settings save
                    _LOGGER.debug("companion transport flags re-apply skipped", exc_info=True)
            # Trigger one immediate refresh so users see the effect
            await coordinator.async_request_refresh()
