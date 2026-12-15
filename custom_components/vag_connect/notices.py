# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Signed notices from the project, shown as Repairs cards (#2303).

Built the way Home Assistant core builds its own ``homeassistant_alerts``
integration, so that it keeps working the way Home Assistant itself does as
Home Assistant changes: one ``DataUpdateCoordinator`` without a config entry,
its first refresh once Home Assistant has started, a listener that turns the
result into issues in a background task, and nothing hand-made around it. No
own polling timer, no own retry, no module-level state.

  coordinator update (after start, every 12 h, when the gate inputs change)
    -> gate: an entry is enabled and no entry has the option switched off
    -> GET the feed (neutral User-Agent, ETag, 10 s, 64 KiB cap)
    -> notices_feed.verify_envelope -> parse_payload -> rollback check
    -> gate read again: a change during the request decides
    -> notices_feed.select -> {"notice_<id>": Shown}
  listener (only after a successful update)
    -> create the selected cards, remove stale ``notice_*`` cards
    -> one point-in-time callback at the earliest expiry, without network

Settings changes reach the notices through Home Assistant's own config-entry
change signal (``SIGNAL_CONFIG_ENTRY_CHANGED``), not through hooks in the
integration's setup or update listener. The signal fires on every change to an
entry, including state changes during setup and unload; the notices only ask
for a refresh when one of the gate inputs actually changed (the set of entries,
enabled or disabled, the option, the brand). The refresh goes through the
coordinator's own debouncer: at most one immediate refresh and one trailing
refresh per 10 seconds.

A failed update (network, timeout, 5xx, bad signature, invalid file) raises
``UpdateFailed``: the coordinator logs it once and tries again at its next
regular interval, and the listener leaves the cards exactly as they are. The
one exception is a switch-off while the request ran: then the update returns
no notices, and the cards go.

The cards are created with ``is_persistent=False``. Home Assistant keeps such
an issue across a restart as inactive, together with the user's dismissal, and
this module only deletes a ``notice_*`` card that is no longer selected. A
dismissed notice therefore stays dismissed for as long as its card exists;
whatever removes the card removes the dismissal with it.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
import logging

import aiohttp

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from . import notices_feed
from .const import CONF_BRAND, CONF_SHOW_MAINTAINER_NOTICES, DOMAIN

_LOGGER = logging.getLogger(__name__)

FEED_URL = (
    "https://raw.githubusercontent.com/its-me-prash/vwgroup-connect-ha/"
    "notices/notices.json"
)
UPDATE_INTERVAL = timedelta(hours=12)
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)
#: Neutral on purpose: no version, no brand, nothing about the installation.
REQUEST_HEADERS: Mapping[str, str] = {
    "User-Agent": "vag_connect-notices",
    "Accept": "application/json",
}

ISSUE_PREFIX = "notice_"
#: ``async_refresh_issues`` matches from the start of the issue id, so this
#: scopes a refresh to the notice cards and leaves every other repair of this
#: integration (sign-in, quota, stale data, ...) alone.
ISSUE_ID_PATTERN = r"notice_"
TRANSLATION_KEY = "maintainer_notice"

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.notices"

_SEVERITY = {
    "warning": ir.IssueSeverity.WARNING,
    "error": ir.IssueSeverity.ERROR,
}

#: One row per config entry (ignored entries are not counted):
#: (entry id, enabled, shows notices, brand). Sorted, so it compares equal
#: whenever the inputs of the gate and of the brand filter are equal.
GateSignature = tuple[tuple[str, bool, bool, str], ...]


def _shows_notices(entry: ConfigEntry) -> bool:
    """The option as this entry has it. Options win over data: an entry whose
    setup failed never gets its options merged into data, and its switch must
    still count."""
    value = entry.options.get(
        CONF_SHOW_MAINTAINER_NOTICES,
        entry.data.get(CONF_SHOW_MAINTAINER_NOTICES, True),
    )
    return bool(value)


def _brand(entry: ConfigEntry) -> str:
    return str(entry.options.get(CONF_BRAND, entry.data.get(CONF_BRAND)) or "").lower()


def gate_signature(entries: Iterable[ConfigEntry]) -> GateSignature:
    """What the gate and the brand filter read from the config entries."""
    return tuple(
        sorted(
            (entry.entry_id, entry.disabled_by is None, _shows_notices(entry), _brand(entry))
            for entry in entries
        )
    )


def gate_open(signature: GateSignature) -> bool:
    """Open only if at least one entry is enabled and no entry, disabled or
    not, has the option switched off: a single "no" is enough."""
    return any(enabled for _, enabled, _, _ in signature) and all(
        shows for _, _, shows, _ in signature
    )


class NoticesCoordinator(DataUpdateCoordinator[dict[str, notices_feed.Shown]]):
    """Fetches the signed feed and selects what applies to this installation."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the coordinator; it belongs to no config entry."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=None,
            name=f"{DOMAIN} notices",
            update_interval=UPDATE_INTERVAL,
        )
        self._store: Store[dict[str, str]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._store_loaded = False
        self._last_issued: datetime | None = None
        #: Serialises the rollback check and the update of the newest accepted
        #: time stamp. The coordinator's own locking is not relied on: it is an
        #: implementation detail of Home Assistant and may change.
        self._accept_lock = asyncio.Lock()
        #: The last accepted feed and the ETag it came with (memory only).
        self._feed: notices_feed.Feed | None = None
        self._etag: str | None = None
        self._signature_warned = False
        self._unsub_expiry: CALLBACK_TYPE | None = None
        self._unsub_entries: CALLBACK_TYPE | None = None
        self._closed = False
        #: What the gate read last (at the start of an update and again after
        #: its request); ``None`` until the first update after start has run.
        self.gate_signature: GateSignature | None = None

    # ── update ──────────────────────────────────────────────────────────────

    @callback
    def _async_read_gate(self) -> GateSignature:
        """What the gate reads from the entries now; kept for the entry watch."""
        self.gate_signature = gate_signature(
            self.hass.config_entries.async_entries(DOMAIN, include_ignore=False)
        )
        return self.gate_signature

    async def _async_update_data(self) -> dict[str, notices_feed.Shown]:
        """Gate, fetch, verify, gate again, select.

        The gate is read again once the request is done, and that reading
        decides. An entry change while the request is in flight asks for a
        refresh, but the coordinator's debouncer drops that call when this
        update still runs at the end of its cooldown; a switch-off must still
        remove the cards, also when the request failed, and the selection must
        use the brands as they are now.
        """
        if not gate_open(self._async_read_gate()):
            _LOGGER.debug(
                "Notices are switched off or no entry is enabled; not fetched"
            )
            return {}
        try:
            feed = await self._async_fetch_feed()
        except UpdateFailed:
            if gate_open(self._async_read_gate()):
                raise
            _LOGGER.debug("Notices were switched off during a failed request")
            return {}
        signature = self._async_read_gate()
        if not gate_open(signature):
            _LOGGER.debug("Notices were switched off during the request; none shown")
            return {}
        if feed is None:
            return {}
        return await self._async_select(feed, {brand for *_, brand in signature} - {""})

    async def _async_fetch_feed(self) -> notices_feed.Feed | None:
        """The feed to select from; ``None`` when there is none (404)."""
        headers = dict(REQUEST_HEADERS)
        # The ETag only counts together with the feed it came with; after a
        # 404 or a restart there is no feed, so the request is unconditional.
        if self._etag and self._feed is not None:
            headers["If-None-Match"] = self._etag
        session = async_get_clientsession(self.hass)
        try:
            # No redirects: the only host this asks is the one named in
            # PRIVACY.md. A redirect is a failed update, not a second request.
            async with session.get(
                FEED_URL,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            ) as response:
                status = response.status
                if status == 304:
                    if self._feed is None:
                        raise UpdateFailed("Notices feed: not modified, but nothing cached")
                    _LOGGER.debug("Notices feed not modified")
                    return self._feed
                if status == 404:
                    # The documented kill switch: no file, no notices.
                    _LOGGER.debug("Notices feed not published")
                    self._feed = None
                    return None
                if status != 200:
                    raise UpdateFailed(f"Notices feed answered HTTP {status}")
                raw = await self._async_read_capped(response)
                etag = response.headers.get("ETag")
        except (aiohttp.ClientError, TimeoutError) as err:
            # Class only: the request URL is public, but the rest is noise.
            raise UpdateFailed(f"Notices feed not reachable ({type(err).__name__})") from err
        return await self._async_accept(raw, etag)

    @staticmethod
    async def _async_read_capped(response: aiohttp.ClientResponse) -> bytes:
        """Read at most ``MAX_FEED_BYTES + 1`` bytes; refuse anything larger.

        Content-Type is not looked at: raw.githubusercontent.com serves the
        file as text/plain.
        """
        limit = notices_feed.MAX_FEED_BYTES
        chunks: list[bytes] = []
        size = 0
        while size <= limit:
            chunk = await response.content.read(limit + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size > limit:
            raise UpdateFailed("Notices feed is larger than allowed")
        return b"".join(chunks)

    async def _async_accept(
        self, raw: bytes, etag: str | None
    ) -> notices_feed.Feed:
        """Verify and parse; keep the previous feed on a rollback."""
        try:
            payload = notices_feed.verify_envelope(raw, notices_feed.PUBLIC_KEYS)
        except notices_feed.UnknownKeyError:
            # Expected while the project moves to a key this version does not
            # ship yet; the coordinator still logs the failed update once.
            _LOGGER.debug(
                "The notices feed is signed with a key this version does not "
                "know; updating the integration fixes this"
            )
            raise UpdateFailed("Notices feed is signed with an unknown key") from None
        except notices_feed.NoticeFeedError as err:
            if not self._signature_warned:
                self._signature_warned = True
                # The reason names the rule that failed, never the content.
                _LOGGER.warning(
                    "The notices feed failed its signature check (%s); the "
                    "notices shown stay as they are",
                    err,
                )
            raise UpdateFailed("Notices feed failed its signature check") from None
        try:
            feed = notices_feed.parse_payload(payload, dt_util.utcnow())
        except notices_feed.NoticeFeedError as err:
            raise UpdateFailed(f"Notices feed is not valid ({err})") from None
        for reason in feed.rejected:
            _LOGGER.debug("Notice dropped: %s", reason)

        async with self._accept_lock:
            await self._async_load_last_issued()
            if self._last_issued is not None and feed.issued < self._last_issued:
                _LOGGER.debug("Notices feed is older than the last accepted one; ignored")
                if self._feed is None:
                    # Nothing accepted yet in this run (after a restart). The
                    # cards stay as they are until a newer file arrives.
                    raise UpdateFailed("Notices feed is older than the last accepted one")
                return self._feed
            # Memory first: whatever happens to the save below, a second
            # update in this run already compares against this feed.
            newer = self._last_issued is None or feed.issued > self._last_issued
            self._feed = feed
            self._etag = etag
            if newer:
                self._last_issued = feed.issued
                try:
                    await self._store.async_save({"last_issued": feed.issued.isoformat()})
                except Exception:  # noqa: BLE001 — only the protection across restarts is lost
                    _LOGGER.debug("Notices state not saved", exc_info=True)
            return feed

    async def _async_load_last_issued(self) -> None:
        """Load the stored ``last_issued`` once per Home Assistant run.

        Runs under ``_accept_lock``. A file that cannot be read only costs the
        protection against an older file after this restart.
        """
        if self._store_loaded:
            return
        try:
            stored = await self._store.async_load()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Stored notices state not readable", exc_info=True)
            stored = None
        self._store_loaded = True
        if isinstance(stored, dict):
            self._last_issued = notices_feed.parse_time(stored.get("last_issued"))

    async def _async_select(
        self, feed: notices_feed.Feed, brands: set[str]
    ) -> dict[str, notices_feed.Shown]:
        """The notices that apply to this installation, by issue id."""
        try:
            integration = await async_get_integration(self.hass, DOMAIN)
            version = str(integration.version or "")
        except Exception:  # noqa: BLE001 — unknown version: ranged notices stay out
            version = ""
        shown = notices_feed.select(
            feed,
            integration_version=version,
            ha_version=HA_VERSION,
            brands=brands,
            language=self.hass.config.language or "en",
            now=dt_util.utcnow(),
        )
        return {f"{ISSUE_PREFIX}{notice.id}": notice for notice in shown}

    # ── config entry changes ────────────────────────────────────────────────

    @callback
    def async_watch_entries(self) -> None:
        """Re-check the gate whenever Home Assistant reports an entry change.

        ``SIGNAL_CONFIG_ENTRY_CHANGED`` is sent when an entry is added or
        removed, on every update of its data or options and on every change
        of its state, for every integration. Unsubscribed in
        ``async_shutdown``, which also runs when Home Assistant stops.
        """
        if self._unsub_entries is not None or self._closed:
            return

        @callback
        def _async_entry_changed(change: ConfigEntryChange, entry: ConfigEntry) -> None:
            if entry.domain != DOMAIN:
                return
            self.async_recheck_gate()

        self._unsub_entries = async_dispatcher_connect(
            self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, _async_entry_changed
        )

    @callback
    def async_recheck_gate(self) -> None:
        """Ask for a refresh if what the gate reads has changed.

        Nothing happens before Home Assistant runs or before the first update
        after start (that update reads the entries anyway), and nothing
        happens when the entries changed in a way the gate does not read: a
        reload, a state change, another setting. Never raises: it runs inside
        Home Assistant's own config entry handling.
        """
        try:
            if self._closed or self.hass.state is not CoreState.running:
                return
            if self.gate_signature is None:
                return
            current = gate_signature(
                self.hass.config_entries.async_entries(DOMAIN, include_ignore=False)
            )
            if current == self.gate_signature:
                return
            self.hass.async_create_background_task(
                self.async_request_refresh(),
                f"{DOMAIN} notices entries changed",
                eager_start=True,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Notices re-check not started", exc_info=True)

    # ── expiry between updates ──────────────────────────────────────────────

    @callback
    def async_set_expiry_action(
        self, when: datetime | None, action: Callable[[datetime], None]
    ) -> None:
        """Run ``action`` once at ``when``, replacing the previous one."""
        self.async_cancel_expiry_action()
        if when is None or self._closed:
            return

        @callback
        def _fire(now: datetime) -> None:
            self._unsub_expiry = None
            action(now)

        self._unsub_expiry = async_track_point_in_utc_time(self.hass, _fire, when)

    @callback
    def async_cancel_expiry_action(self) -> None:
        """Cancel the pending expiry callback, if any."""
        if self._unsub_expiry is not None:
            self._unsub_expiry()
            self._unsub_expiry = None

    async def async_shutdown(self) -> None:
        """Stop polling, the entry watch and the expiry callback (also on
        Home Assistant stop)."""
        self._closed = True
        self.async_cancel_expiry_action()
        if self._unsub_entries is not None:
            self._unsub_entries()
            self._unsub_entries = None
        await super().async_shutdown()


NOTICES_KEY: HassKey[NoticesCoordinator] = HassKey(f"{DOMAIN}_notices")

#: One-time welcome that tells the user the notices feature is active and how to
#: turn it off. It goes in the notifications panel, not Repairs: a welcome is
#: information, not a repair, and keeping it out of Repairs leaves the warning
#: and error cards there meaning what they say. It is built locally, not
#: fetched, so it needs no key and no signed feed. A small store records that it
#: was shown once, so it does not return after a restart or after the user
#: dismisses it.
WELCOME_NOTIFICATION_ID = f"{DOMAIN}_welcome_notices"
_WELCOME_STORE_KEY = f"{DOMAIN}.welcome"
_WELCOME_PRIVACY_URL = (
    "https://github.com/its-me-prash/vwgroup-connect-ha/blob/main/PRIVACY.md"
)
#: Title and markdown message per base language; English is the fallback. The
#: text ships with the integration, so a link to the project's own privacy
#: document is fine here (unlike a signed feed notice, this is not untrusted).
_WELCOME_TEXT: dict[str, tuple[str, str]] = {
    "en": (
        "Project notices are on",
        "This integration can show short notices from the project under "
        "Settings > System > Repairs - for example when an update fixes a "
        "broken sign-in, or when the car-data portal changes. They are signed "
        "and fetched from the project's GitHub about twice a day; no data from "
        "your integration is sent.\n\n"
        "To turn them off, open the integration's **Configure** dialog and "
        "switch off **Show notices from the project**. More is in the "
        f"[privacy document]({_WELCOME_PRIVACY_URL}).\n\n"
        "_You can dismiss this message._"
    ),
    "de": (
        "Projekt-Hinweise sind aktiv",
        "Diese Integration kann unter Einstellungen > System > Reparaturen "
        "kurze Hinweise des Projekts anzeigen - zum Beispiel wenn ein Update "
        "ein Anmeldeproblem behebt oder sich am Fahrzeugdaten-Portal etwas "
        "ändert. Die Hinweise sind signiert und werden etwa zweimal täglich "
        "aus dem GitHub-Repository des Projekts geladen; aus deiner Integration "
        "werden keine Daten mitgeschickt.\n\n"
        "Zum Abschalten öffne den **Konfigurieren**-Dialog der Integration und "
        "schalte **Hinweise des Projekts anzeigen** aus. Mehr steht im "
        f"[Datenschutz-Dokument]({_WELCOME_PRIVACY_URL}).\n\n"
        "_Du kannst diese Meldung ausblenden._"
    ),
}


@callback
def _async_create_card(
    hass: HomeAssistant, issue_id: str, notice: notices_feed.Shown
) -> bool:
    """Create or update one card; ``False`` if that failed."""
    description = notice.description
    if notice.support_email:
        # The address is one of notices_feed.ALLOWED_SUPPORT_EMAILS, validated
        # at parse time; it reaches the card only through that structured field,
        # never through the description text (where "@" stays forbidden). Shown
        # as plain text: Python-Markdown does not autolink a bare address, so no
        # mailto link is rendered even here.
        description = f"{description}\n\nSupport: {notice.support_email}"
    try:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=_SEVERITY.get(notice.severity, ir.IssueSeverity.WARNING),
            translation_key=TRANSLATION_KEY,
            translation_placeholders={
                "title": notice.title,
                "description": description,
            },
            learn_more_url=notice.learn_more_url,
        )
    except Exception:  # noqa: BLE001 — one card never blocks another
        _LOGGER.debug("Notice card %s could not be created", issue_id, exc_info=True)
        return False
    return True


async def async_update_cards(
    hass: HomeAssistant,
    coordinator: NoticesCoordinator,
    now: datetime | None = None,
) -> None:
    """Make the ``notice_*`` cards match the coordinator's data.

    Notices that expired by ``now`` are left out, so the expiry callback can
    call this without any request. A notice that is still selected is created
    again (Home Assistant keeps its dismissal) and never deleted.
    """
    moment = now or dt_util.utcnow()
    shown = {
        issue_id: notice
        for issue_id, notice in (coordinator.data or {}).items()
        if notice.expires > moment
    }
    refresh_issues = getattr(ir, "async_refresh_issues", None)
    if refresh_issues is not None:
        # Home Assistant 2026.11 and later: the registry deletes what the
        # refresh neither created nor kept, exactly as homeassistant_alerts
        # does it, scoped to the notice cards.
        with refresh_issues(hass, DOMAIN, issue_id_pattern=ISSUE_ID_PATTERN) as refresh:
            for issue_id, notice in shown.items():
                if not _async_create_card(hass, issue_id, notice):
                    # Keep a card that exists already rather than lose it
                    # because this one update could not write it.
                    refresh.async_keep([issue_id])
    else:
        # Older cores: the same result by hand. Inactive cards from before a
        # restart are in the registry too, and are removed the same way.
        for issue_id, notice in shown.items():
            _async_create_card(hass, issue_id, notice)
        stale = [
            issue_id
            for domain, issue_id in list(ir.async_get(hass).issues)
            if domain == DOMAIN
            and issue_id.startswith(ISSUE_PREFIX)
            and issue_id not in shown
        ]
        for issue_id in stale:
            ir.async_delete_issue(hass, DOMAIN, issue_id)

    @callback
    def _expired(fired: datetime) -> None:
        hass.async_create_background_task(
            async_update_cards(hass, coordinator, fired),
            f"{DOMAIN} notices expiry",
            eager_start=True,
        )

    coordinator.async_set_expiry_action(
        min((notice.expires for notice in shown.values()), default=None), _expired
    )


async def async_show_welcome(hass: HomeAssistant) -> None:
    """Show the one-time welcome notification, only while the notices gate is open.

    The gate is open when at least one entry is enabled and no entry has the
    option switched off, the same condition the feed uses. The welcome is shown
    once ever: a small store records it, so it does not return after a restart
    or after the user dismisses it. A user who has the option off before the
    first start never sees it. Nothing here ever blocks setup.
    """
    entries = hass.config_entries.async_entries(DOMAIN, include_ignore=False)
    if not gate_open(gate_signature(entries)):
        return
    store: Store[dict[str, bool]] = Store(hass, 1, _WELCOME_STORE_KEY)
    try:
        state = await store.async_load()
    except Exception:  # noqa: BLE001 — unreadable store: worst case it shows once more
        state = None
    if isinstance(state, dict) and state.get("shown"):
        return
    language = (hass.config.language or "en").split("-")[0]
    title, message = _WELCOME_TEXT.get(language, _WELCOME_TEXT["en"])
    try:
        from homeassistant.components.persistent_notification import (  # noqa: PLC0415
            async_create as pn_create,
        )

        pn_create(hass, message, title=title, notification_id=WELCOME_NOTIFICATION_ID)
    except Exception:  # noqa: BLE001 — a failed welcome never blocks setup
        _LOGGER.debug("Welcome notification could not be shown", exc_info=True)
        return
    try:
        await store.async_save({"shown": True})
    except Exception:  # noqa: BLE001 — only the "shown once" guarantee is lost
        _LOGGER.debug("Welcome state not saved", exc_info=True)


#: One-time heads-up about Volkswagen's EU Data Act portal version 2.0.0,
#: scheduled for around 14 December 2026. That release changes the Identity Kit
#: (IDK) sign-in used by the read-only portal fallback, which can interrupt the
#: portal connection used here until the integration is updated. It goes in the
#: notifications panel, not Repairs: it is information and there is nothing to
#: act on yet, and keeping it out of Repairs leaves the warning and error cards
#: there meaning what they say. Shown under the same gate and the same once-ever
#: store mechanics as the welcome, with its own store key and id. The text is
#: self-scoping - it only matters to installations that use the portal fallback
#: - so it carries no brand or portal runtime check.
EUDA_V2_NOTIFICATION_ID = f"{DOMAIN}_euda_v2_heads_up"
_EUDA_V2_STORE_KEY = f"{DOMAIN}.euda_v2_heads_up"
#: Title and markdown message per base language; English is the fallback.
_EUDA_V2_TEXT: dict[str, tuple[str, str]] = {
    "en": (
        "EU Data Act portal: sign-in change around 14 Dec 2026",
        "If this integration reads your vehicle through Volkswagen's read-only "
        "EU Data Act portal (the email and password fallback used when the "
        "normal app login is not available), there is a change to be aware of.\n\n"
        "Volkswagen Group has scheduled version 2.0.0 of its EU Data Act service "
        "for around 14 December 2026. It changes the portal sign-in (the VW "
        "Identity Kit), which can interrupt the portal connection used here. If "
        "your portal vehicles stop reporting around that date, it is most likely "
        "this change and not your password - watch for an integration update.\n\n"
        "Single-user vehicles (one registered driver, no additional users) are "
        "also set to receive more continuous data. To get it you would end your "
        "current data request on the portal and create a new one after the "
        "change.\n\n"
        "There is nothing to do now. _You can dismiss this message._"
    ),
    "de": (
        "EU-Data-Act-Portal: Anmeldung ändert sich um den 14.12.2026",
        "Falls diese Integration dein Fahrzeug über das schreibgeschützte "
        "EU-Data-Act-Portal von Volkswagen ausliest (die Rückfallebene mit "
        "E-Mail und Passwort, wenn die normale App-Anmeldung nicht verfügbar "
        "ist), solltest du Folgendes wissen.\n\n"
        "Die Volkswagen Group hat für den 14. Dezember 2026 Version 2.0.0 ihres "
        "EU-Data-Act-Dienstes angekündigt. Sie ändert die Portal-Anmeldung "
        "(das VW Identity Kit) und kann die hier genutzte Portal-Verbindung "
        "unterbrechen. Wenn deine Portal-Fahrzeuge um dieses Datum herum keine "
        "Daten mehr melden, liegt das sehr wahrscheinlich an dieser Änderung und "
        "nicht an deinem Passwort - achte auf ein Update der Integration.\n\n"
        "Fahrzeuge mit nur einem Fahrer (ein registrierter Hauptnutzer, keine "
        "weiteren Nutzer) sollen zudem mehr fortlaufende Daten erhalten. Dafür "
        "würdest du deine bestehende Datenanfrage im Portal beenden und nach der "
        "Umstellung neu anlegen.\n\n"
        "Jetzt ist nichts zu tun. _Du kannst diese Meldung ausblenden._"
    ),
}


async def async_show_euda_v2_heads_up(hass: HomeAssistant) -> None:
    """Show the one-time EU Data Act portal 2.0.0 heads-up, only while the
    notices gate is open.

    Same gate and same once-ever store mechanics as ``async_show_welcome``: at
    least one entry enabled and no entry with the option switched off, shown
    once ever through a small store, and it never blocks setup. The text is
    self-scoping, so no brand or portal runtime check is made here.
    """
    entries = hass.config_entries.async_entries(DOMAIN, include_ignore=False)
    if not gate_open(gate_signature(entries)):
        return
    store: Store[dict[str, bool]] = Store(hass, 1, _EUDA_V2_STORE_KEY)
    try:
        state = await store.async_load()
    except Exception:  # noqa: BLE001 - unreadable store: worst case it shows once more
        state = None
    if isinstance(state, dict) and state.get("shown"):
        return
    language = (hass.config.language or "en").split("-")[0]
    title, message = _EUDA_V2_TEXT.get(language, _EUDA_V2_TEXT["en"])
    try:
        from homeassistant.components.persistent_notification import (  # noqa: PLC0415
            async_create as pn_create,
        )

        pn_create(hass, message, title=title, notification_id=EUDA_V2_NOTIFICATION_ID)
    except Exception:  # noqa: BLE001 - a failed heads-up never blocks setup
        _LOGGER.debug("EU Data Act 2.0.0 heads-up could not be shown", exc_info=True)
        return
    try:
        await store.async_save({"shown": True})
    except Exception:  # noqa: BLE001 - only the "shown once" guarantee is lost
        _LOGGER.debug("EU Data Act 2.0.0 heads-up state not saved", exc_info=True)


async def async_setup_notices(hass: HomeAssistant) -> None:
    """Start the notices once per Home Assistant run (from ``async_setup``)."""
    if NOTICES_KEY in hass.data:
        return
    coordinator = NoticesCoordinator(hass)
    hass.data[NOTICES_KEY] = coordinator

    @callback
    def _async_schedule_card_update() -> None:
        if not coordinator.last_update_success:
            return
        hass.async_create_background_task(
            async_update_cards(hass, coordinator),
            f"{DOMAIN} notices update",
            eager_start=True,
        )

    coordinator.async_add_listener(_async_schedule_card_update)
    await coordinator.async_register_shutdown()
    coordinator.async_watch_entries()

    async def _async_initial_refresh(hass: HomeAssistant) -> None:
        await async_show_welcome(hass)
        await async_show_euda_v2_heads_up(hass)
        await coordinator.async_refresh()

    async_at_started(hass, _async_initial_refresh)
