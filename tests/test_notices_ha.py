# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2303 — the notices as Home Assistant runs them.

These tests run against a real ``HomeAssistant`` instance with a real issue
registry, so the coordinator, its debouncer, ``async_at_started`` and the
listener behave exactly as they do in Home Assistant. Only the edges are
replaced: the HTTP session (a scripted fake that records every request), the
integration's version lookup, the running Home Assistant version and the
signing key (generated per run and put under its own key id).

Most tests read the config entries through a small stand-in. The tests of how
entry changes reach the notices use Home Assistant's own ``ConfigEntries`` with
real ``ConfigEntry`` objects instead, so adding, removing, disabling, enabling,
reloading and updating an entry sends Home Assistant's own change signal; there
only the integration's per-entry setup, unload and removal are replaced.

``async_refresh_issues`` arrived in Home Assistant 2026.11. The module uses it
when it exists and does the same by hand when it does not, so the card tests
force each path in turn: the refresh path through a fake with core's contract,
the fallback by removing the attribute.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import dataclasses
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import re
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")
pytestmark = pytest.mark.ha_required

import aiohttp  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from homeassistant import loader  # noqa: E402
from homeassistant.config_entries import (  # noqa: E402
    ConfigEntries,
    ConfigEntry,
    ConfigEntryDisabler,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED  # noqa: E402
from homeassistant.core import CoreState, HomeAssistant  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.helpers import frame  # noqa: E402
from homeassistant.helpers import issue_registry as ir  # noqa: E402
from homeassistant.helpers.storage import Store  # noqa: E402
from homeassistant.helpers.update_coordinator import UpdateFailed  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402

import custom_components.vag_connect as vag_init  # noqa: E402
from custom_components.vag_connect import notices, repairs  # noqa: E402
from custom_components.vag_connect import notices_feed as nf  # noqa: E402
from custom_components.vag_connect.const import (  # noqa: E402
    CONF_BRAND,
    CONF_SHOW_MAINTAINER_NOTICES,
    DOMAIN,
)

KEY_ID = "t1"
LOGGER_NAME = "custom_components.vag_connect.notices"


# ── fakes at the edges ─────────────────────────────────────────────────────


class _Content:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self._pos = 0

    async def read(self, n: int = -1) -> bytes:
        # Small chunks, so the capped read loop runs more than once.
        size = 4096 if n < 0 else min(n, 4096)
        chunk = self._body[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk


class _EndlessContent:
    """A body that never ends; it counts what was read and stops a reader
    that ignores the cap long before it would run out of memory."""

    def __init__(self) -> None:
        self.read_bytes = 0

    async def read(self, n: int = -1) -> bytes:
        size = 4096 if n < 0 else min(n, 4096)
        self.read_bytes += size
        if self.read_bytes > 4 * nf.MAX_FEED_BYTES:
            raise AssertionError("read far past the cap")
        return b" " * size


class _Response:
    def __init__(
        self,
        status: int,
        body: bytes = b"",
        etag: str | None = None,
        content: Any = None,
    ) -> None:
        self.status = status
        self.content = content if content is not None else _Content(body)
        self.headers = {"ETag": etag} if etag else {}

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Raises:
    def __init__(self, err: BaseException) -> None:
        self._err = err

    async def __aenter__(self) -> None:
        raise self._err

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Held:
    """Holds a scripted answer back until the test releases it, so the
    request stays in flight for as long as the test needs."""

    def __init__(self, answer: Any, release: asyncio.Event) -> None:
        self._answer = _Raises(answer) if isinstance(answer, BaseException) else answer
        self._release = release

    async def __aenter__(self) -> Any:
        await self._release.wait()
        return await self._answer.__aenter__()

    async def __aexit__(self, *exc: object) -> bool:
        return await self._answer.__aexit__(*exc)


class _Session:
    """Answers each request with the next scripted response."""

    def __init__(self) -> None:
        self.queue: list[Any] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> Any:
        self.calls.append((url, kwargs))
        if not self.queue:
            raise AssertionError("unexpected request")
        item = self.queue.pop(0)
        return _Raises(item) if isinstance(item, BaseException) else item


class _Entries:
    """The part of ``hass.config_entries`` the notices read."""

    def __init__(self) -> None:
        self.entries: list[SimpleNamespace] = []
        self.kwargs: list[dict[str, Any]] = []

    def async_entries(self, domain: str | None = None, **kwargs: Any) -> list[Any]:
        assert domain == DOMAIN
        self.kwargs.append(kwargs)
        return list(self.entries)


def _entry(entry_id: str, brand: str, *, data: dict | None = None, options: dict | None = None):
    return SimpleNamespace(
        entry_id=entry_id,
        domain=DOMAIN,
        disabled_by=None,
        data={CONF_BRAND: brand, **(data or {})},
        options=dict(options or {}),
    )


# ── feed helpers ───────────────────────────────────────────────────────────


def _raw_public(key: Ed25519PrivateKey) -> str:
    import base64

    raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.b64encode(raw).decode("ascii")


def _notice(nid: str, **overrides: Any) -> dict[str, Any]:
    notice: dict[str, Any] = {
        "id": nid,
        "severity": "warning",
        "expires": (dt_util.utcnow() + timedelta(days=5)).isoformat(),
        "title": {"en": f"Title {nid}", "de": f"Titel {nid}"},
        "description": {"en": f"Text {nid}", "de": f"Text auf Deutsch {nid}"},
    }
    notice.update(overrides)
    return notice


def _issued(age: timedelta = timedelta(minutes=1)) -> datetime:
    return (dt_util.utcnow() - age).replace(microsecond=0)


def _signed(
    key: Ed25519PrivateKey,
    notices_: list[dict[str, Any]],
    *,
    age: timedelta = timedelta(minutes=1),
    issued: datetime | None = None,
    key_id: str = KEY_ID,
) -> bytes:
    when = issued if issued is not None else _issued(age)
    payload = json.dumps({"issued": when.isoformat(), "notices": notices_}).encode()
    return nf.build_envelope(payload, key, key_id)


def _ok(body: bytes, etag: str | None = None) -> _Response:
    return _Response(200, body, etag)


# ── fixtures ───────────────────────────────────────────────────────────────


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> Ed25519PrivateKey:
    private = Ed25519PrivateKey.generate()
    monkeypatch.setitem(nf.PUBLIC_KEYS, KEY_ID, _raw_public(private))
    return private


@pytest.fixture
def session() -> _Session:
    return _Session()


@pytest.fixture
def entries() -> _Entries:
    found = _Entries()
    found.entries.append(_entry("e1", "volkswagen"))
    return found


def _patch_edges(monkeypatch: pytest.MonkeyPatch, session: _Session) -> None:
    monkeypatch.setattr(notices, "async_get_clientsession", lambda _hass: session)
    monkeypatch.setattr(
        notices,
        "async_get_integration",
        AsyncMock(return_value=SimpleNamespace(version="5.9.0")),
    )
    monkeypatch.setattr(notices, "HA_VERSION", "2026.11.0")


@pytest.fixture
async def hass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: _Session, entries: _Entries, key):
    instance = HomeAssistant(str(tmp_path))
    await ir.async_load(instance)
    instance.config.language = "en"
    instance.config_entries = entries  # type: ignore[assignment]
    instance.set_state(CoreState.running)
    _patch_edges(monkeypatch, session)
    yield instance
    await instance.async_stop(force=True)


@pytest.fixture
async def real_hass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: _Session, key):
    """Home Assistant with its own config entries; the integration is loaded
    through Home Assistant's loader, its per-entry setup is replaced."""
    instance = HomeAssistant(str(tmp_path))
    instance.config.skip_pip = True
    instance.config.language = "en"
    # Bootstrap sets up the frame helper first. From 2026.11 a config entry
    # reports a boolean from async_setup_entry through it.
    frame.async_setup(instance)
    loader.async_setup(instance)
    if hasattr(dr, "async_setup"):
        dr.async_setup(instance)
    # Home Assistant's bootstrap order: the config entries object exists before
    # the registries load, and they load together with it. From 2026.12 the
    # entity registry waits for the config entries while it loads.
    instance.config_entries = ConfigEntries(instance, {})
    await asyncio.gather(
        dr.async_load(instance),
        er.async_load(instance),
        ir.async_load(instance),
        instance.config_entries.async_initialize(),
    )
    monkeypatch.setattr(vag_init, "async_setup_entry", AsyncMock(return_value=True))
    monkeypatch.setattr(vag_init, "async_unload_entry", AsyncMock(return_value=True))
    monkeypatch.setattr(vag_init, "async_remove_entry", AsyncMock(return_value=None))
    _patch_edges(monkeypatch, session)
    yield instance
    await instance.async_stop(force=True)


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def _setup(hass: HomeAssistant) -> notices.NoticesCoordinator:
    await notices.async_setup_notices(hass)
    await _settle(hass)
    return hass.data[notices.NOTICES_KEY]


async def _refresh(hass: HomeAssistant, coordinator: notices.NoticesCoordinator) -> None:
    await coordinator.async_refresh()
    await _settle(hass)


def _ids(hass: HomeAssistant, domain: str = DOMAIN) -> set[str]:
    return {issue_id for (dom, issue_id) in ir.async_get(hass).issues if dom == domain}


def _card(hass: HomeAssistant, domain: str, issue_id: str, **kwargs: Any) -> None:
    ir.async_create_issue(
        hass,
        domain,
        issue_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=kwargs.pop("translation_key", "maintainer_notice"),
        translation_placeholders={"title": "earlier", "description": "earlier"},
        **kwargs,
    )


def _assert_failed(coordinator: notices.NoticesCoordinator, caplog: pytest.LogCaptureFixture) -> None:
    """A failed update the way the coordinator expects one: ``UpdateFailed``,
    not an exception it would log as unexpected."""
    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed), coordinator.last_exception
    assert "Unexpected error" not in caplog.text


def _record_deletes(monkeypatch: pytest.MonkeyPatch, hass: HomeAssistant) -> list[tuple[str, str]]:
    registry = ir.async_get(hass)
    deleted: list[tuple[str, str]] = []
    original = registry.async_delete

    def async_delete(domain: str, issue_id: str, **kwargs: Any) -> None:
        # 2026.11 added the keyword ``defer_to_refresh``; pass on whatever
        # the running release sends.
        deleted.append((domain, issue_id))
        original(domain, issue_id, **kwargs)

    monkeypatch.setattr(registry, "async_delete", async_delete)
    return deleted


def _use_path(monkeypatch: pytest.MonkeyPatch, hass: HomeAssistant, path: str) -> list[tuple[str, Any]]:
    """Force the refresh path (fake with core's contract) or the fallback."""
    calls: list[tuple[str, Any]] = []
    if path == "fallback":
        monkeypatch.delattr(ir, "async_refresh_issues", raising=False)
        return calls

    registry = ir.async_get(hass)
    active: list[set[tuple[str, str]]] = []
    original = registry.async_get_or_create

    def async_get_or_create(domain: str, issue_id: str, *args: Any, **kwargs: Any) -> Any:
        for touched in active:
            touched.add((domain, issue_id))
        return original(domain, issue_id, *args, **kwargs)

    monkeypatch.setattr(registry, "async_get_or_create", async_get_or_create)

    @contextmanager
    def async_refresh_issues(_hass: HomeAssistant, domain: str, *, issue_id_pattern: Any = None, **kwargs: Any):
        # Core: issues of the domain matching the pattern from the start of the
        # id, neither created nor kept inside the block, go when it ends cleanly.
        calls.append((domain, issue_id_pattern))
        pattern = re.compile(issue_id_pattern)
        candidates = {k for k in registry.issues if k[0] == domain and pattern.match(k[1])}
        touched: set[tuple[str, str]] = set()
        active.append(touched)
        refresh = SimpleNamespace(
            async_keep=lambda ids: touched.update((domain, i) for i in ids)
        )
        try:
            yield refresh
        finally:
            active.remove(touched)
        for key_ in candidates - touched:
            if key_ in registry.issues:
                registry.async_delete(*key_)

    monkeypatch.setattr(ir, "async_refresh_issues", async_refresh_issues, raising=False)
    return calls


@pytest.fixture
def timers(monkeypatch: pytest.MonkeyPatch) -> list[SimpleNamespace]:
    """Every point-in-time callback the notices arm, with its state."""
    armed: list[SimpleNamespace] = []

    def track(_hass: HomeAssistant, action: Any, when: Any) -> Any:
        timer = SimpleNamespace(action=action, when=when, cancelled=False, fired=False)
        armed.append(timer)

        def unsub() -> None:
            timer.cancelled = True

        return unsub

    monkeypatch.setattr(notices, "async_track_point_in_utc_time", track)
    return armed


def _pending(timers: list[SimpleNamespace]) -> list[SimpleNamespace]:
    return [t for t in timers if not (t.cancelled or t.fired)]


# ── wiring: built the way core builds homeassistant_alerts ─────────────────


async def test_the_coordinator_has_no_config_entry_and_a_12_hour_interval(hass, session, key) -> None:
    session.queue.append(_ok(_signed(key, [])))
    coordinator = await _setup(hass)
    assert isinstance(coordinator, notices.NoticesCoordinator)
    assert coordinator.config_entry is None
    assert coordinator.update_interval == timedelta(hours=12)
    await coordinator.async_shutdown()


async def test_setting_up_twice_keeps_one_coordinator(hass, session, key) -> None:
    session.queue.append(_ok(_signed(key, [])))
    first = await _setup(hass)
    await notices.async_setup_notices(hass)
    assert hass.data[notices.NOTICES_KEY] is first
    assert len(session.calls) == 1
    await first.async_shutdown()


async def test_the_first_refresh_waits_until_home_assistant_has_started(hass, session, key) -> None:
    hass.set_state(CoreState.starting)
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)
    assert session.calls == []
    assert coordinator.data is None

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await _settle(hass)
    assert len(session.calls) == 1
    assert _ids(hass) == {"notice_a"}
    await coordinator.async_shutdown()


async def test_the_request_is_neutral(hass, session, key, entries) -> None:
    entries.entries[0].data["vin"] = "WVWZZZAUZFW000000"
    session.queue.append(_ok(_signed(key, [])))
    coordinator = await _setup(hass)
    ((url, kwargs),) = session.calls
    assert url == notices.FEED_URL
    assert url.startswith("https://raw.githubusercontent.com/its-me-prash/vwgroup-connect-ha/")
    assert kwargs["headers"] == {"User-Agent": "vag_connect-notices", "Accept": "application/json"}
    assert kwargs["allow_redirects"] is False
    assert kwargs["timeout"].total == 10
    sent = repr(kwargs)
    for private in ("5.9.0", "2026.11", "volkswagen", "WVWZZZ", "e1"):
        assert private not in sent
    await coordinator.async_shutdown()


async def test_async_setup_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vag_init, "async_setup_notices", AsyncMock(side_effect=RuntimeError("boom")))
    assert await vag_init.async_setup(MagicMock(), {}) is True


async def test_async_setup_starts_the_notices(hass, session, key) -> None:
    session.queue.append(_ok(_signed(key, [])))
    assert await vag_init.async_setup(hass, {}) is True
    await _settle(hass)
    assert isinstance(hass.data[notices.NOTICES_KEY], notices.NoticesCoordinator)
    await hass.data[notices.NOTICES_KEY].async_shutdown()


# ── the card ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("severity", "expected"),
    [("warning", ir.IssueSeverity.WARNING), ("error", ir.IssueSeverity.ERROR)],
)
async def test_a_selected_notice_becomes_a_repairs_card(hass, session, key, severity, expected) -> None:
    link = nf.LINK_PREFIX + "releases/tag/5.9.1"
    session.queue.append(_ok(_signed(key, [_notice("a", severity=severity, learn_more_url=link)])))
    coordinator = await _setup(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "notice_a")
    assert issue is not None
    assert issue.active is True
    assert issue.is_fixable is False
    assert issue.is_persistent is False
    assert issue.severity == expected
    assert issue.translation_key == "maintainer_notice"
    assert issue.translation_placeholders == {"title": "Title a", "description": "Text a"}
    assert issue.learn_more_url == link
    await coordinator.async_shutdown()


async def test_the_card_is_in_the_language_of_home_assistant(hass, session, key) -> None:
    hass.config.language = "de-CH"
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "notice_a")
    assert issue.translation_placeholders == {"title": "Titel a", "description": "Text auf Deutsch a"}
    await coordinator.async_shutdown()


async def test_support_email_adds_a_plain_support_line_to_the_card(hass, session, key) -> None:
    allowed = next(iter(nf.ALLOWED_SUPPORT_EMAILS))
    session.queue.append(_ok(_signed(key, [_notice("a", support_email=allowed)])))
    coordinator = await _setup(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "notice_a")
    assert issue.translation_placeholders == {
        "title": "Title a",
        "description": f"Text a\n\nSupport: {allowed}",
    }
    await coordinator.async_shutdown()


async def test_a_card_without_support_email_keeps_the_plain_description(hass, session, key) -> None:
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "notice_a")
    assert issue.translation_placeholders == {"title": "Title a", "description": "Text a"}
    await coordinator.async_shutdown()


async def test_the_welcome_notification_is_shown_once(hass, session, key, monkeypatch) -> None:
    created: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr(
        "homeassistant.components.persistent_notification.async_create",
        lambda hass_, message, title=None, notification_id=None: created.append(
            (notification_id, title, message)
        ),
    )
    session.queue.append(_ok(_signed(key, [])))
    coordinator = await _setup(hass)
    welcome = [c for c in created if c[0] == notices.WELCOME_NOTIFICATION_ID]
    assert len(welcome) == 1
    _nid, _title, message = welcome[0]
    # The message tells the user where to turn the feature off.
    assert "Show notices from the project" in message
    # Shown once ever: a second start finds the store flag and shows nothing.
    await notices.async_show_welcome(hass)
    assert len([c for c in created if c[0] == notices.WELCOME_NOTIFICATION_ID]) == 1
    await coordinator.async_shutdown()


async def test_no_welcome_notification_when_the_gate_is_closed(
    hass, session, key, entries, monkeypatch
) -> None:
    created: list[Any] = []
    monkeypatch.setattr(
        "homeassistant.components.persistent_notification.async_create",
        lambda *a, **k: created.append((a, k)),
    )
    entries.entries[0].options[CONF_SHOW_MAINTAINER_NOTICES] = False
    session.queue.append(_ok(_signed(key, [])))
    coordinator = await _setup(hass)
    assert created == []
    await coordinator.async_shutdown()


async def test_the_euda_v2_heads_up_is_shown_once(hass, session, key, monkeypatch) -> None:
    created: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr(
        "homeassistant.components.persistent_notification.async_create",
        lambda hass_, message, title=None, notification_id=None: created.append(
            (notification_id, title, message)
        ),
    )
    session.queue.append(_ok(_signed(key, [])))
    coordinator = await _setup(hass)
    heads_up = [c for c in created if c[0] == notices.EUDA_V2_NOTIFICATION_ID]
    assert len(heads_up) == 1
    _nid, _title, message = heads_up[0]
    # The message names the release and the date, not the user's password.
    assert "2.0.0" in message
    assert "14" in message
    # Shown once ever: a second start finds the store flag and shows nothing.
    await notices.async_show_euda_v2_heads_up(hass)
    assert len([c for c in created if c[0] == notices.EUDA_V2_NOTIFICATION_ID]) == 1
    await coordinator.async_shutdown()


async def test_no_euda_v2_heads_up_when_the_gate_is_closed(
    hass, session, key, entries, monkeypatch
) -> None:
    created: list[Any] = []
    monkeypatch.setattr(
        "homeassistant.components.persistent_notification.async_create",
        lambda *a, **k: created.append((a, k)),
    )
    entries.entries[0].options[CONF_SHOW_MAINTAINER_NOTICES] = False
    session.queue.append(_ok(_signed(key, [])))
    coordinator = await _setup(hass)
    assert created == []
    await coordinator.async_shutdown()


async def test_brands_and_versions_come_from_this_installation(hass, session, key, entries) -> None:
    feed = _signed(
        key,
        [
            _notice("audi-only", brands=["audi"]),
            _notice("vw-only", brands=["volkswagen"]),
            _notice("old-versions", integration_versions={"max_exclusive": "5.9.0"}),
            _notice("new-ha", ha_versions={"min": "2026.11.0"}),
        ],
    )
    session.queue.append(_ok(feed))
    coordinator = await _setup(hass)
    assert _ids(hass) == {"notice_vw-only", "notice_new-ha"}

    entries.entries.append(_entry("e2", "unused", options={CONF_BRAND: "Audi"}))
    session.queue.append(_ok(feed))
    await _refresh(hass, coordinator)
    assert _ids(hass) == {"notice_vw-only", "notice_new-ha", "notice_audi-only"}
    await coordinator.async_shutdown()


async def test_a_notice_from_the_running_version_on_shows(hass, session, key) -> None:
    session.queue.append(
        _ok(
            _signed(
                key,
                [
                    _notice("from-running", integration_versions={"min": "5.9.0"}),
                    _notice("from-next", integration_versions={"min": "5.9.1"}),
                ],
            )
        )
    )
    coordinator = await _setup(hass)
    assert _ids(hass) == {"notice_from-running"}
    await coordinator.async_shutdown()


async def test_an_unknown_integration_version_hides_ranged_notices_only(hass, session, key, monkeypatch, caplog) -> None:
    monkeypatch.setattr(notices, "async_get_integration", AsyncMock(side_effect=RuntimeError("no manifest")))
    session.queue.append(
        _ok(_signed(key, [_notice("ranged", integration_versions={"min": "5.0.0"}), _notice("open")]))
    )
    coordinator = await _setup(hass)
    assert coordinator.last_update_success is True
    assert _ids(hass) == {"notice_open"}
    assert "Unexpected error" not in caplog.text
    await coordinator.async_shutdown()


# ── the gate (stand-in entries) ────────────────────────────────────────────


async def test_no_entry_means_no_request(hass, session, entries) -> None:
    entries.entries.clear()
    _card(hass, DOMAIN, "notice_a")
    coordinator = await _setup(hass)
    assert session.calls == []
    assert coordinator.data == {}
    assert coordinator.last_update_success is True
    assert _ids(hass) == set()
    assert entries.kwargs and all(kw == {"include_ignore": False} for kw in entries.kwargs)
    await coordinator.async_shutdown()


async def test_options_win_over_data_for_the_switch(hass, session, key, entries) -> None:
    entries.entries[0].data[CONF_SHOW_MAINTAINER_NOTICES] = False
    entries.entries[0].options[CONF_SHOW_MAINTAINER_NOTICES] = True
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)
    assert len(session.calls) == 1
    assert _ids(hass) == {"notice_a"}
    await coordinator.async_shutdown()


@pytest.mark.parametrize("path", ["refresh", "fallback"])
async def test_closing_the_gate_removes_the_cards_on_both_paths(hass, session, key, entries, monkeypatch, path) -> None:
    _use_path(monkeypatch, hass, path)
    _card(hass, DOMAIN, "entry1_auth_failed", translation_key="auth_failed")
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)
    assert _ids(hass) == {"notice_a", "entry1_auth_failed"}

    entries.entries[0].options[CONF_SHOW_MAINTAINER_NOTICES] = False
    coordinator.async_recheck_gate()
    await _settle(hass)
    assert len(session.calls) == 1, "no request while the gate is closed"
    assert coordinator.data == {}
    assert _ids(hass) == {"entry1_auth_failed"}
    await coordinator.async_shutdown()


# ── responses ──────────────────────────────────────────────────────────────


async def test_304_reuses_the_last_feed(hass, session, key) -> None:
    session.queue.append(_ok(_signed(key, [_notice("a")]), etag='"abc"'))
    coordinator = await _setup(hass)
    session.queue.append(_Response(304))
    await _refresh(hass, coordinator)

    assert "If-None-Match" not in session.calls[0][1]["headers"]
    assert session.calls[1][1]["headers"]["If-None-Match"] == '"abc"'
    assert coordinator.last_update_success is True
    assert set(coordinator.data) == {"notice_a"}
    assert _ids(hass) == {"notice_a"}
    await coordinator.async_shutdown()


async def test_304_without_a_cached_feed_is_a_failed_update(hass, session, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    session.queue.append(_Response(304))
    coordinator = await _setup(hass)
    _assert_failed(coordinator, caplog)
    assert _ids(hass) == set()
    await coordinator.async_shutdown()


async def test_404_means_no_notices(hass, session, key) -> None:
    session.queue.append(_ok(_signed(key, [_notice("a")]), etag='"abc"'))
    coordinator = await _setup(hass)
    session.queue.append(_Response(404))
    await _refresh(hass, coordinator)
    assert coordinator.last_update_success is True
    assert coordinator.data == {}
    assert _ids(hass) == set()

    session.queue.append(_ok(_signed(key, [])))
    await _refresh(hass, coordinator)
    assert "If-None-Match" not in session.calls[2][1]["headers"], "a 404 forgets the ETag"
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (lambda body: aiohttp.ClientConnectionError("refused"), "not reachable"),
        (lambda body: TimeoutError(), "not reachable"),
        (lambda body: _Response(500, body), "HTTP 500"),
        (lambda body: _Response(503, body), "HTTP 503"),
        (lambda body: _Response(302, body), "HTTP 302"),
        (lambda body: _Response(200, b" " * (nf.MAX_FEED_BYTES + 1)), "larger than allowed"),
    ],
    ids=["connection", "timeout", "500 with a valid body", "503 with a valid body", "redirect with a valid body", "oversized"],
)
async def test_a_failed_update_leaves_the_cards_alone(hass, session, key, monkeypatch, caplog, failure, reason) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    updates: list[object] = []
    original = notices.async_update_cards

    async def counting(*args: Any) -> None:
        updates.append(args)
        await original(*args)

    monkeypatch.setattr(notices, "async_update_cards", counting)
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)
    assert len(updates) == 1

    # A correctly signed, newer file with another notice: only the status
    # code may keep it out.
    session.queue.append(failure(_signed(key, [_notice("b")], age=timedelta(0))))
    caplog.clear()
    await _refresh(hass, coordinator)
    _assert_failed(coordinator, caplog)
    # Refused for its own reason, not by a later check: only the
    # coordinator's error line, no signature warning.
    assert reason in str(coordinator.last_exception)
    assert _levels(caplog, logging.WARNING) == [logging.ERROR]
    assert len(updates) == 1, "the listener returns early after a failed update"
    assert _ids(hass) == {"notice_a"}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "notice_a")
    assert issue is not None and issue.active
    await coordinator.async_shutdown()


async def test_an_endless_body_is_read_no_further_than_the_cap(hass, session, key, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    endless = _EndlessContent()
    session.queue.append(_Response(200, content=endless))
    coordinator = await _setup(hass)
    assert endless.read_bytes <= nf.MAX_FEED_BYTES + 1
    _assert_failed(coordinator, caplog)
    assert "larger than allowed" in str(coordinator.last_exception)
    assert _levels(caplog, logging.WARNING) == [logging.ERROR]
    await coordinator.async_shutdown()


async def test_a_body_at_the_size_limit_is_read(hass, session, key) -> None:
    envelope = _signed(key, [_notice("a")])
    padded = envelope + b" " * (nf.MAX_FEED_BYTES - len(envelope))
    session.queue.append(_ok(padded))
    coordinator = await _setup(hass)
    assert coordinator.last_update_success is True
    assert _ids(hass) == {"notice_a"}
    await coordinator.async_shutdown()


def _levels(caplog: pytest.LogCaptureFixture, minimum: int) -> list[int]:
    return sorted(r.levelno for r in caplog.records if r.name == LOGGER_NAME and r.levelno >= minimum)


@pytest.mark.parametrize("kind", ["forged", "not json"])
async def test_a_bad_signature_warns_once_and_keeps_the_cards(hass, session, key, caplog, kind) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    marker = "BODY-MARKER-9c1e"
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)

    if kind == "forged":
        bad = _signed(Ed25519PrivateKey.generate(), [_notice("evil", title={"en": marker})])
    else:
        bad = f"<html>{marker}</html>".encode()
    session.queue.extend([_ok(bad), _ok(bad)])
    caplog.clear()
    await _refresh(hass, coordinator)
    await _refresh(hass, coordinator)

    # Two failed updates: one own warning per run, and the coordinator's own
    # error line once per failure streak, both on this module's logger.
    assert _levels(caplog, logging.WARNING) == [logging.WARNING, logging.ERROR]
    assert marker not in caplog.text
    _assert_failed(coordinator, caplog)
    assert _ids(hass) == {"notice_a"}
    await coordinator.async_shutdown()


async def test_an_unknown_key_id_is_logged_at_debug_and_fails(hass, session, key, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)

    # Signed correctly, by a key this version does not ship yet.
    newer = Ed25519PrivateKey.generate()
    assert "zz-next" not in nf.PUBLIC_KEYS
    unknown = _signed(newer, [_notice("b")], key_id="zz-next")
    session.queue.extend([_ok(unknown), _ok(unknown)])
    caplog.clear()
    await _refresh(hass, coordinator)
    await _refresh(hass, coordinator)

    # No warning of its own; the coordinator's error line once per streak.
    assert _levels(caplog, logging.WARNING) == [logging.ERROR]
    debug = [
        r for r in caplog.records
        if r.name == LOGGER_NAME and r.levelno == logging.DEBUG and "does not know" in r.getMessage()
    ]
    assert len(debug) == 2
    _assert_failed(coordinator, caplog)
    assert _ids(hass) == {"notice_a"}
    await coordinator.async_shutdown()


async def test_a_signed_but_invalid_payload_fails_without_the_signature_warning(hass, session, key, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)

    too_many = _signed(key, [_notice(f"n{i}") for i in range(21)], age=timedelta(0))
    session.queue.append(_ok(too_many))
    caplog.clear()
    await _refresh(hass, coordinator)
    assert _levels(caplog, logging.WARNING) == [logging.ERROR]
    assert "signature" not in caplog.text
    _assert_failed(coordinator, caplog)
    assert _ids(hass) == {"notice_a"}
    await coordinator.async_shutdown()


# ── rollback protection ────────────────────────────────────────────────────


async def _stored_issued(hass: HomeAssistant) -> datetime | None:
    stored = await Store(hass, notices.STORAGE_VERSION, notices.STORAGE_KEY).async_load()
    return nf.parse_time(stored["last_issued"]) if stored else None


async def test_an_older_feed_keeps_the_previous_one(hass, session, key) -> None:
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)
    session.queue.append(_ok(_signed(key, [_notice("b")], age=timedelta(hours=2))))
    await _refresh(hass, coordinator)

    assert coordinator.last_update_success is True
    assert set(coordinator.data) == {"notice_a"}
    assert _ids(hass) == {"notice_a"}
    assert await _stored_issued(hass) == coordinator._last_issued
    await coordinator.async_shutdown()


async def test_an_older_feed_after_a_restart_changes_nothing(hass, session, key, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    store: Store[dict[str, str]] = Store(hass, notices.STORAGE_VERSION, notices.STORAGE_KEY)
    await store.async_save({"last_issued": dt_util.utcnow().isoformat()})
    _card(hass, DOMAIN, "notice_a")
    session.queue.append(_ok(_signed(key, [_notice("b")], age=timedelta(hours=2))))
    coordinator = await _setup(hass)
    _assert_failed(coordinator, caplog)
    assert _ids(hass) == {"notice_a"}
    await coordinator.async_shutdown()


async def test_the_same_file_is_accepted_again_after_a_restart(hass, session, key) -> None:
    """Equal is not older: the file this installation accepted before the
    restart must bring its cards back."""
    issued = _issued()
    store: Store[dict[str, str]] = Store(hass, notices.STORAGE_VERSION, notices.STORAGE_KEY)
    await store.async_save({"last_issued": issued.isoformat()})
    session.queue.append(_ok(_signed(key, [_notice("a")], issued=issued)))
    coordinator = await _setup(hass)
    assert coordinator.last_update_success is True
    assert _ids(hass) == {"notice_a"}
    await coordinator.async_shutdown()


async def test_a_stored_time_outside_the_calendar_is_ignored(hass, session, key, caplog) -> None:
    store: Store[dict[str, str]] = Store(hass, notices.STORAGE_VERSION, notices.STORAGE_KEY)
    await store.async_save({"last_issued": "9999-12-31T23:59:59-23:59"})
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)
    assert coordinator.last_update_success is True
    assert _ids(hass) == {"notice_a"}
    assert "Unexpected error" not in caplog.text
    await coordinator.async_shutdown()


async def test_a_failing_save_keeps_the_accepted_file(hass, session, key, monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)

    class _ReadOnlyStore(Store):
        async def async_save(self, data: Any) -> None:
            raise OSError("read-only file system")

    monkeypatch.setattr(notices, "Store", _ReadOnlyStore)
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)
    assert coordinator.last_update_success is True
    assert _ids(hass) == {"notice_a"}
    assert "not saved" in caplog.text

    # The time stamp is kept in memory anyway: an older file stays refused.
    session.queue.append(_ok(_signed(key, [_notice("b")], age=timedelta(hours=2))))
    await _refresh(hass, coordinator)
    assert _ids(hass) == {"notice_a"}
    await coordinator.async_shutdown()


async def test_an_unreadable_store_still_accepts(hass, session, key, monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)

    class _BrokenStore(Store):
        async def async_load(self) -> Any:
            raise ValueError("not JSON")

    monkeypatch.setattr(notices, "Store", _BrokenStore)
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _setup(hass)
    assert coordinator.last_update_success is True
    assert _ids(hass) == {"notice_a"}
    assert "not readable" in caplog.text
    await coordinator.async_shutdown()


class _SlowStore(Store):
    """A store whose load yields to the event loop a few times, so two
    acceptances interleave the way they would on a slow disk."""

    stored: dict[str, str] | None = None

    async def async_load(self) -> Any:
        for _ in range(3):
            await asyncio.sleep(0)
        return dict(self.stored) if self.stored else None


async def test_concurrent_accepts_with_a_newer_stored_issued_refuse_both(hass, key) -> None:
    coordinator = notices.NoticesCoordinator(hass)
    store = _SlowStore(hass, notices.STORAGE_VERSION, notices.STORAGE_KEY)
    store.stored = {"last_issued": _issued(timedelta(0)).isoformat()}
    coordinator._store = store
    replay = _signed(key, [_notice("old")], age=timedelta(hours=3))

    results = await asyncio.gather(
        coordinator._async_accept(replay, None),
        coordinator._async_accept(replay, None),
        return_exceptions=True,
    )
    assert all(isinstance(result, UpdateFailed) for result in results), results
    await coordinator.async_shutdown()


async def test_concurrent_accepts_keep_the_newest_file(hass, key) -> None:
    coordinator = notices.NoticesCoordinator(hass)
    store = _SlowStore(hass, notices.STORAGE_VERSION, notices.STORAGE_KEY)
    t0 = _issued(timedelta(hours=3))
    t1 = _issued(timedelta(hours=2))
    t2 = _issued(timedelta(hours=1))
    store.stored = {"last_issued": t0.isoformat()}
    coordinator._store = store

    results = await asyncio.gather(
        coordinator._async_accept(_signed(key, [_notice("newest")], issued=t2), None),
        coordinator._async_accept(_signed(key, [_notice("middle")], issued=t1), None),
    )
    assert [feed.issued for feed in results] == [t2, t2]
    assert coordinator._feed is not None and coordinator._feed.issued == t2
    await hass.async_block_till_done()
    assert await _stored_issued(hass) == t2
    await coordinator.async_shutdown()


# ── which cards go and which stay, on both registry paths ──────────────────


@pytest.mark.parametrize("path", ["refresh", "fallback"])
async def test_stale_cards_go_and_selected_ones_are_never_deleted(hass, session, key, monkeypatch, path) -> None:
    refresh_calls = _use_path(monkeypatch, hass, path)
    _card(hass, DOMAIN, "notice_keep")
    ir.async_ignore_issue(hass, DOMAIN, "notice_keep", True)
    _card(hass, DOMAIN, "notice_old")
    _card(hass, DOMAIN, "notice_from_before_restart")
    registry = ir.async_get(hass)
    restart_key = (DOMAIN, "notice_from_before_restart")
    registry.issues[restart_key] = dataclasses.replace(registry.issues[restart_key], active=False)
    _card(hass, DOMAIN, "entry1_auth_failed", translation_key="auth_failed")
    _card(hass, DOMAIN, "vin_notice_x", translation_key="stale_data")
    _card(hass, "other_domain", "notice_old")
    deleted = _record_deletes(monkeypatch, hass)

    session.queue.append(_ok(_signed(key, [_notice("keep"), _notice("new")])))
    coordinator = await _setup(hass)

    assert _ids(hass) == {"notice_keep", "notice_new", "entry1_auth_failed", "vin_notice_x"}
    assert sorted(deleted) == [(DOMAIN, "notice_from_before_restart"), (DOMAIN, "notice_old")]
    assert registry.async_get_issue(DOMAIN, "notice_keep").dismissed_version is not None
    assert _ids(hass, "other_domain") == {"notice_old"}
    if path == "refresh":
        assert refresh_calls == [(DOMAIN, notices.ISSUE_ID_PATTERN)]
    await coordinator.async_shutdown()


@pytest.mark.parametrize("path", ["refresh", "fallback"])
async def test_a_failing_create_does_not_block_another(hass, session, key, monkeypatch, path) -> None:
    _use_path(monkeypatch, hass, path)
    _card(hass, DOMAIN, "notice_bad")
    original = ir.async_create_issue

    def flaky(hass_: HomeAssistant, domain: str, issue_id: str, **kwargs: Any) -> None:
        if issue_id == "notice_bad":
            raise ValueError("registry refused")
        original(hass_, domain, issue_id, **kwargs)

    monkeypatch.setattr(ir, "async_create_issue", flaky)
    session.queue.append(_ok(_signed(key, [_notice("bad"), _notice("good")])))
    coordinator = await _setup(hass)
    assert coordinator.last_update_success is True
    assert _ids(hass) == {"notice_bad", "notice_good"}, "the existing card is kept, the other created"
    await coordinator.async_shutdown()


async def test_a_notice_id_of_17_digits_survives_the_raw_vin_sweep(hass) -> None:
    """The sweep deletes ids that end in something VIN-shaped; seventeen
    digits are VIN-shaped. A notice card is not the sweep's to delete."""
    digits = "20261203101500123"
    assert repairs._looks_like_raw_vin(digits)  # control: the shape does match
    _card(hass, DOMAIN, f"notice_{digits}")
    _card(hass, DOMAIN, "entry1_stale_data_WVWZZZAUZFW000000", translation_key="stale_data")
    repairs.sweep_legacy_raw_vin_issues(hass, "entry1", [])
    assert _ids(hass) == {f"notice_{digits}"}


# ── expiry between updates ─────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["refresh", "fallback"])
async def test_the_expiry_callback_removes_a_card_without_a_request(hass, session, key, monkeypatch, timers, path) -> None:
    _use_path(monkeypatch, hass, path)
    soon = dt_util.utcnow().replace(microsecond=0) + timedelta(hours=1)
    later = soon + timedelta(days=3)
    session.queue.append(
        _ok(_signed(key, [_notice("soon", expires=soon.isoformat()), _notice("later", expires=later.isoformat())]))
    )
    coordinator = await _setup(hass)
    assert _ids(hass) == {"notice_soon", "notice_later"}
    pending = _pending(timers)
    assert [t.when for t in pending] == [soon]

    pending[0].fired = True
    pending[0].action(soon)
    await _settle(hass)
    assert _ids(hass) == {"notice_later"}
    assert len(session.calls) == 1, "expiry is handled without a request"
    assert [t.when for t in _pending(timers)] == [later]

    await coordinator.async_shutdown()
    assert _pending(timers) == [], "shutdown cancels the expiry callback"


async def test_two_updates_leave_one_timer_at_the_earliest_expiry(hass, session, key, timers) -> None:
    soon = dt_util.utcnow().replace(microsecond=0) + timedelta(hours=1)
    later = soon + timedelta(days=3)
    feed = _signed(key, [_notice("later", expires=later.isoformat()), _notice("soon", expires=soon.isoformat())])
    session.queue.extend([_ok(feed), _ok(feed)])
    coordinator = await _setup(hass)
    await _refresh(hass, coordinator)
    assert len(session.calls) == 2
    assert [t.when for t in _pending(timers)] == [soon]
    await coordinator.async_shutdown()


async def test_after_shutdown_an_update_arms_no_timer(hass, session, key, timers) -> None:
    soon = dt_util.utcnow().replace(microsecond=0) + timedelta(hours=1)
    session.queue.append(_ok(_signed(key, [_notice("soon", expires=soon.isoformat())])))
    coordinator = await _setup(hass)
    assert len(_pending(timers)) == 1
    await coordinator.async_shutdown()
    assert _pending(timers) == []

    # A card update that was already on its way when Home Assistant stopped.
    await notices.async_update_cards(hass, coordinator)
    assert _pending(timers) == []


# ── entry changes, through Home Assistant's own config entries ─────────────


def _config_entry(
    name: str,
    *,
    brand: str = "volkswagen",
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    disabled_by: ConfigEntryDisabler | None = None,
) -> ConfigEntry:
    return ConfigEntry(
        domain=DOMAIN,
        title=name,
        data={CONF_BRAND: brand, **(data or {})},
        options=dict(options or {}),
        source="user",
        version=1,
        minor_version=1,
        unique_id=name,
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
        disabled_by=disabled_by,
    )


async def _start(hass: HomeAssistant, *config_entries: ConfigEntry) -> notices.NoticesCoordinator:
    """Add the entries while Home Assistant starts, then let it run: the
    order of a real start, with one first update once it has started."""
    hass.set_state(CoreState.starting)
    for entry in config_entries:
        await hass.config_entries.async_add(entry)
    await _settle(hass)
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await _settle(hass)
    return hass.data[notices.NOTICES_KEY]


def _count_refresh_requests(monkeypatch: pytest.MonkeyPatch, coordinator: notices.NoticesCoordinator) -> list[int]:
    """Every refresh the entry watch asks for, passed on unchanged."""
    asked: list[int] = []
    original = coordinator.async_request_refresh

    async def counting() -> None:
        asked.append(1)
        await original()

    monkeypatch.setattr(coordinator, "async_request_refresh", counting)
    return asked


async def test_the_first_entry_added_while_running_sends_one_request(real_hass, session, key) -> None:
    """Setting the integration up from the UI: the entry is added, the
    integration loads, the entry goes through its setup states, and the
    notices ask once."""
    real_hass.set_state(CoreState.running)
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    await real_hass.config_entries.async_add(_config_entry("one"))
    await _settle(real_hass)
    assert len(session.calls) == 1
    assert _ids(real_hass) == {"notice_a"}


async def test_an_unrelated_setting_change_sends_no_request(real_hass, session, key, monkeypatch) -> None:
    entry = _config_entry("one")
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _start(real_hass, entry)
    assert len(session.calls) == 1 and _ids(real_hass) == {"notice_a"}
    asked = _count_refresh_requests(monkeypatch, coordinator)

    # What a setting entity or the options form writes for another setting.
    real_hass.config_entries.async_update_entry(entry, options={**entry.options, "scan_interval": 600})
    real_hass.config_entries.async_update_entry(entry, data={**entry.data, "token_hint": "x"})
    await _settle(real_hass)
    assert asked == []
    assert len(session.calls) == 1
    assert _ids(real_hass) == {"notice_a"}


@pytest.mark.parametrize("where", ["options", "data"])
async def test_switching_the_option_off_removes_the_cards_without_a_request(real_hass, session, key, monkeypatch, where) -> None:
    entry = _config_entry("one")
    _card(real_hass, DOMAIN, "entry1_auth_failed", translation_key="auth_failed")
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _start(real_hass, entry)
    assert _ids(real_hass) == {"notice_a", "entry1_auth_failed"}
    asked = _count_refresh_requests(monkeypatch, coordinator)

    changed = {**getattr(entry, where), CONF_SHOW_MAINTAINER_NOTICES: False}
    real_hass.config_entries.async_update_entry(entry, **{where: changed})
    await _settle(real_hass)
    assert asked == [1]
    assert len(session.calls) == 1, "no request while the gate is closed"
    assert _ids(real_hass) == {"entry1_auth_failed"}


async def test_switching_the_option_on_again_sends_one_request(real_hass, session, key, monkeypatch) -> None:
    entry = _config_entry("one", options={CONF_SHOW_MAINTAINER_NOTICES: False})
    coordinator = await _start(real_hass, entry)
    assert session.calls == []
    asked = _count_refresh_requests(monkeypatch, coordinator)

    session.queue.append(_ok(_signed(key, [_notice("a")])))
    real_hass.config_entries.async_update_entry(entry, options={CONF_SHOW_MAINTAINER_NOTICES: True})
    await _settle(real_hass)
    assert asked == [1]
    assert len(session.calls) == 1
    assert _ids(real_hass) == {"notice_a"}


async def test_changing_the_brand_sends_one_request(real_hass, session, key, monkeypatch) -> None:
    entry = _config_entry("one", brand="volkswagen")
    feed = _signed(key, [_notice("audi-only", brands=["audi"])])
    session.queue.append(_ok(feed))
    coordinator = await _start(real_hass, entry)
    assert _ids(real_hass) == set()
    asked = _count_refresh_requests(monkeypatch, coordinator)

    session.queue.append(_ok(feed))
    real_hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_BRAND: "audi"})
    await _settle(real_hass)
    assert asked == [1]
    assert len(session.calls) == 2
    assert _ids(real_hass) == {"notice_audi-only"}


async def test_adding_an_entry_sends_one_request(real_hass, session, key, monkeypatch) -> None:
    feed = _signed(key, [_notice("audi-only", brands=["audi"])])
    session.queue.append(_ok(feed))
    coordinator = await _start(real_hass, _config_entry("one"))
    asked = _count_refresh_requests(monkeypatch, coordinator)

    session.queue.append(_ok(feed))
    await real_hass.config_entries.async_add(_config_entry("two", brand="audi"))
    await _settle(real_hass)
    assert asked == [1], "added, then set up: one request, not one per state"
    assert len(session.calls) == 2
    assert _ids(real_hass) == {"notice_audi-only"}


async def test_removing_one_of_two_entries_sends_one_request(real_hass, session, key, monkeypatch) -> None:
    second = _config_entry("two", brand="audi")
    feed = _signed(key, [_notice("audi-only", brands=["audi"])])
    session.queue.append(_ok(feed))
    coordinator = await _start(real_hass, _config_entry("one"), second)
    assert _ids(real_hass) == {"notice_audi-only"}
    asked = _count_refresh_requests(monkeypatch, coordinator)

    session.queue.append(_ok(feed))
    await real_hass.config_entries.async_remove(second.entry_id)
    await _settle(real_hass)
    assert asked == [1]
    assert len(session.calls) == 2
    assert _ids(real_hass) == set()


async def test_removing_the_last_entry_removes_the_cards_without_a_request(real_hass, session, key, monkeypatch) -> None:
    entry = _config_entry("one")
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _start(real_hass, entry)
    assert _ids(real_hass) == {"notice_a"}
    asked = _count_refresh_requests(monkeypatch, coordinator)

    await real_hass.config_entries.async_remove(entry.entry_id)
    await _settle(real_hass)
    assert asked == [1]
    assert len(session.calls) == 1
    assert _ids(real_hass) == set()


async def test_disabling_the_only_entry_removes_the_cards_without_a_request(real_hass, session, key, monkeypatch) -> None:
    entry = _config_entry("one")
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _start(real_hass, entry)
    assert _ids(real_hass) == {"notice_a"}
    asked = _count_refresh_requests(monkeypatch, coordinator)

    await real_hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await _settle(real_hass)
    assert asked == [1]
    assert len(session.calls) == 1
    assert _ids(real_hass) == set()


async def test_enabling_an_entry_sends_one_request(real_hass, session, key, monkeypatch) -> None:
    second = _config_entry("two", brand="audi", disabled_by=ConfigEntryDisabler.USER)
    feed = _signed(key, [_notice("audi-only", brands=["audi"])])
    session.queue.append(_ok(feed))
    coordinator = await _start(real_hass, _config_entry("one"), second)
    # The brand of a disabled entry counts too: the notice is there already.
    assert _ids(real_hass) == {"notice_audi-only"}
    asked = _count_refresh_requests(monkeypatch, coordinator)

    session.queue.append(_ok(feed))
    await real_hass.config_entries.async_set_disabled_by(second.entry_id, None)
    await _settle(real_hass)
    assert asked == [1]
    assert len(session.calls) == 2
    assert _ids(real_hass) == {"notice_audi-only"}


async def test_a_disabled_entry_with_the_option_off_vetoes_an_enabled_one(real_hass, session, key) -> None:
    _card(real_hass, DOMAIN, "notice_a")
    vetoing = _config_entry(
        "two",
        options={CONF_SHOW_MAINTAINER_NOTICES: False},
        disabled_by=ConfigEntryDisabler.USER,
    )
    coordinator = await _start(real_hass, _config_entry("one"), vetoing)
    assert session.calls == []
    assert coordinator.data == {}
    assert _ids(real_hass) == set()


async def test_reloading_an_entry_sends_no_request(real_hass, session, key, monkeypatch) -> None:
    entry = _config_entry("one")
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _start(real_hass, entry)
    asked = _count_refresh_requests(monkeypatch, coordinator)

    # Unload and setup again: every state change is signalled, none matters.
    assert await real_hass.config_entries.async_reload(entry.entry_id)
    await _settle(real_hass)
    assert asked == []
    assert len(session.calls) == 1
    assert _ids(real_hass) == {"notice_a"}


async def test_nothing_happens_unless_home_assistant_is_running(real_hass, session, key, monkeypatch) -> None:
    entry = _config_entry("one")
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _start(real_hass, entry)
    asked = _count_refresh_requests(monkeypatch, coordinator)

    real_hass.set_state(CoreState.stopping)
    real_hass.config_entries.async_update_entry(entry, options={CONF_SHOW_MAINTAINER_NOTICES: False})
    await _settle(real_hass)
    assert asked == []
    assert _ids(real_hass) == {"notice_a"}
    real_hass.set_state(CoreState.running)


async def test_changes_during_start_wait_for_the_first_update(real_hass, session, key) -> None:
    """Entries added and changed while Home Assistant starts cause no request
    of their own; the first update after start reads them all."""
    entry = _config_entry("one")
    real_hass.set_state(CoreState.starting)
    await real_hass.config_entries.async_add(entry)
    real_hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_BRAND: "audi"})
    await real_hass.config_entries.async_add(_config_entry("two"))
    await _settle(real_hass)
    assert session.calls == []

    session.queue.append(_ok(_signed(key, [_notice("audi-only", brands=["audi"])])))
    real_hass.set_state(CoreState.running)
    real_hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await _settle(real_hass)
    assert len(session.calls) == 1
    assert _ids(real_hass) == {"notice_audi-only"}


async def test_a_change_before_the_first_update_sends_no_request_of_its_own(real_hass, session, key) -> None:
    """Running, but the first update has not run yet: the gate has read
    nothing to compare with, and that update reads the entries anyway."""
    entry = _config_entry("one")
    real_hass.set_state(CoreState.starting)
    await real_hass.config_entries.async_add(entry)
    await _settle(real_hass)
    real_hass.set_state(CoreState.running)
    real_hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_BRAND: "audi"})
    await _settle(real_hass)
    assert session.calls == []

    session.queue.append(_ok(_signed(key, [_notice("audi-only", brands=["audi"])])))
    real_hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await _settle(real_hass)
    assert len(session.calls) == 1
    assert _ids(real_hass) == {"notice_audi-only"}


async def test_the_entry_watch_ends_with_the_coordinator(real_hass, session, key, monkeypatch) -> None:
    entry = _config_entry("one")
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _start(real_hass, entry)
    asked = _count_refresh_requests(monkeypatch, coordinator)
    await coordinator.async_shutdown()

    real_hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_BRAND: "audi"})
    await _settle(real_hass)
    assert asked == []
    assert len(session.calls) == 1


async def test_two_quick_changes_send_one_request_at_once(real_hass, session, key, monkeypatch) -> None:
    """The coordinator's debouncer: one request at once, a second change within
    10 seconds waits for the end of the cooldown."""
    entry = _config_entry("one")
    feed = _signed(key, [_notice("a")])
    session.queue.append(_ok(feed))
    coordinator = await _start(real_hass, entry)
    asked = _count_refresh_requests(monkeypatch, coordinator)

    session.queue.append(_ok(feed))
    real_hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_BRAND: "audi"})
    await _settle(real_hass)
    real_hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_BRAND: "skoda"})
    await _settle(real_hass)
    assert asked == [1, 1]
    assert len(session.calls) == 2, "the second change waits for the cooldown"


# ── entry changes while a request is in flight ─────────────────────────────


def _count_updates(monkeypatch: pytest.MonkeyPatch, coordinator: notices.NoticesCoordinator) -> list[int]:
    """Every update the coordinator runs, passed on unchanged."""
    runs: list[int] = []
    original = coordinator._async_update_data

    async def counting() -> dict[str, nf.Shown]:
        runs.append(1)
        return await original()

    monkeypatch.setattr(coordinator, "_async_update_data", counting)
    return runs


async def _hold_an_update(
    hass: HomeAssistant,
    coordinator: notices.NoticesCoordinator,
    session: _Session,
    answer: Any,
) -> tuple[asyncio.Task[None], asyncio.Event]:
    """Start a regular update whose request stays in flight until released.

    ``async_refresh`` holds the coordinator's debouncer for as long as the
    update runs, as every refresh does since Home Assistant 2026.6."""
    release = asyncio.Event()
    before = len(session.calls)
    session.queue.append(_Held(answer, release))
    task = hass.async_create_task(coordinator.async_refresh())
    for _ in range(50):
        if len(session.calls) > before:
            break
        await asyncio.sleep(0)
    assert len(session.calls) == before + 1, "the request is in flight"
    return task, release


@pytest.mark.parametrize("cooldown", [None, 0.05], ids=["cooldown 10 s", "trailing call dropped"])
@pytest.mark.parametrize("answer", ["valid file", "failed request"])
async def test_a_switch_off_during_a_request_removes_the_cards_without_another(
    real_hass, session, key, monkeypatch, cooldown, answer
) -> None:
    """The update that read "on" reads the gate again once its request is
    done. The refresh the switch-off asks for waits for the debouncer; with a
    short cooldown it comes due while that update still holds the debouncer,
    and Home Assistant drops it. Either way that update has to decide."""
    entry = _config_entry("one")
    session.queue.append(_ok(_signed(key, [_notice("a")])))
    coordinator = await _start(real_hass, entry)
    assert _ids(real_hass) == {"notice_a"}
    if cooldown is not None:
        coordinator._debounced_refresh.cooldown = cooldown
    runs = _count_updates(monkeypatch, coordinator)
    held = (
        _ok(_signed(key, [_notice("a"), _notice("b")], age=timedelta(0)))
        if answer == "valid file"
        else _Response(503)
    )
    task, release = await _hold_an_update(real_hass, coordinator, session, held)

    real_hass.config_entries.async_update_entry(entry, options={CONF_SHOW_MAINTAINER_NOTICES: False})
    if cooldown is not None:
        await asyncio.sleep(cooldown * 4)
    release.set()
    await task
    await _settle(real_hass)

    assert runs == [1], "only the update that was in flight ran"
    assert len(session.calls) == 2, "no request after the switch-off"
    assert coordinator.last_update_success is True
    assert coordinator.data == {}
    assert _ids(real_hass) == set()


async def test_a_brand_change_during_a_request_is_what_that_update_selects_with(
    real_hass, session, key, monkeypatch
) -> None:
    entry = _config_entry("one", brand="volkswagen")
    feed = _signed(key, [_notice("audi-only", brands=["audi"])])
    session.queue.append(_ok(feed))
    coordinator = await _start(real_hass, entry)
    assert _ids(real_hass) == set()
    coordinator._debounced_refresh.cooldown = 0.05
    runs = _count_updates(monkeypatch, coordinator)
    task, release = await _hold_an_update(real_hass, coordinator, session, _ok(feed))

    real_hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_BRAND: "audi"})
    await asyncio.sleep(0.2)
    release.set()
    await task
    await _settle(real_hass)
    assert runs == [1]
    assert len(session.calls) == 2
    assert _ids(real_hass) == {"notice_audi-only"}

    # That update kept what it read last, so the entry watch does not take
    # the brand change for a new one.
    asked = _count_refresh_requests(monkeypatch, coordinator)
    real_hass.config_entries.async_update_entry(entry, options={**entry.options, "scan_interval": 600})
    await _settle(real_hass)
    assert asked == []
    assert len(session.calls) == 2
