# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#1879 — the EU Data Act portal must not take over an entry in silence.

@ratclma's entry was created on a native sign-in. When that sign-in failed, the
strategy chain ended on the EU Data Act portal and, with auto-kickoff on by
default, filed a standing Custom Data Request on a service he never chose. The
only trace was a DEBUG line.

Decided on the issue as "(b) plus (c)":

* (c) the first time an entry that was NOT created as a portal entry is served
  by the portal, ONE repair says so, and it does not come back on later polls
  or restarts (the record lives in ``entry.data``);
* (b) on such an entry the portal may read, but the standing request is only
  filed after the owner confirms in the repair's fix flow.

A genuine portal entry (created on the email + password "Portal" step, or any
entry from before this change) keeps auto-kickoff exactly as it was, and the
options dialog — which renders the auto-kickoff toggle default-ON — cannot stand
in for the confirmation.
"""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.vag_connect.cariad.models import TokenSet
from custom_components.vag_connect.const import (
    CONF_EU_DATA_ACT_AUTO_KICKOFF,
    CONF_PORTAL_FALLBACK_NOTICE,
    CONF_SUPPLEMENTARY_EU_PORTAL,
    PORTAL_FALLBACK_CONFIRMED,
    PORTAL_FALLBACK_RAISED,
    entry_created_as_portal,
)
from custom_components.vag_connect.coordinator import (
    VagConnectCoordinator,
    _note_portal_fallback,
)

_SCRAPER = "custom_components.vag_connect.cariad.auth._data_act_scraper.DataActScraper"
_SESS = "homeassistant.helpers.aiohttp_client.async_get_clientsession"
_CREATE = "custom_components.vag_connect.repairs.ir.async_create_issue"
_DELETE = "custom_components.vag_connect.repairs.ir.async_delete_issue"
_VIN = "WAUZZZ00000000000"
_ENTRY_ID = "01ABCDEFGHIJKLMNOPQRSTUVWX"

_NATIVE = {"dag_initial_tokens": {"strategy": "device_grant"}}


class _Entry:
    """A config entry whose ``data`` really changes when it is updated."""

    def __init__(self, data: dict[str, Any], options: dict[str, Any] | None = None):
        self.entry_id = _ENTRY_ID
        self.data = dict(data)
        self.options = dict(options or {})
        self.runtime_data = None


class _ConfigEntries:
    def __init__(self, entry: _Entry) -> None:
        self._entry = entry
        self.writes = 0

    def async_update_entry(self, entry: _Entry, **kw: Any) -> None:
        self.writes += 1
        if "data" in kw:
            entry.data = dict(kw["data"])
        if "options" in kw:
            entry.options = dict(kw["options"])

    def async_get_entry(self, entry_id: str) -> _Entry | None:
        return self._entry if entry_id == _ENTRY_ID else None


def _coordinator(
    data: dict[str, Any],
    *,
    strategy: str = "data_act_portal",
    options: dict[str, Any] | None = None,
) -> Any:
    """A coordinator stand-in carrying only what the portal paths read."""
    stub = type("S", (), {})()
    stub.entry = _Entry({"brand": "audi", **data}, options)
    stub.hass = MagicMock()
    stub.hass.config_entries = _ConfigEntries(stub.entry)
    stub._active_vins = lambda v: v
    stub._data_act_kickoff_error = {}
    stub.vehicles = {_VIN: {}}
    stub._raise_data_act_session_expired_repair = lambda: None
    client = MagicMock()
    client._tokens = TokenSet(
        access_token="a", refresh_token="r", id_token="i", strategy=strategy,
    )
    stub._cariad_client = client
    return stub


def _run_kickoff(stub: Any, *, force: bool = False) -> Any:
    scraper = MagicMock()
    scraper.get_active_custom_request_identifier = AsyncMock(return_value=None)
    scraper.kickoff_custom_data_request = AsyncMock(return_value="NEWID")
    with patch(_SCRAPER, return_value=scraper), patch(_SESS, return_value=MagicMock()), \
            patch(_CREATE):
        asyncio.run(
            VagConnectCoordinator._ensure_data_act_custom_request_kickoff(
                stub, force=force,
            )
        )
    return scraper


# ── how "created as a portal entry" is read ────────────────────────────────


@pytest.mark.parametrize("strategy", ["device_grant", "auth0", "mbb"])
def test_a_native_sign_in_is_not_a_portal_entry(strategy: str) -> None:
    assert entry_created_as_portal({"dag_initial_tokens": {"strategy": strategy}}) is False


@pytest.mark.parametrize(
    "data",
    [
        {},  # email + password "Portal" step, and every entry from before this
        {"dag_initial_tokens": {}},
        {"dag_initial_tokens": {"strategy": "device_grant_portal"}},
        {"dag_initial_tokens": {"strategy": "data_act_portal"}},
        {"dag_initial_tokens": None},
    ],
)
def test_everything_else_counts_as_a_portal_entry(data: dict[str, Any]) -> None:
    assert entry_created_as_portal(data) is True


# ── (c) the notice: once, not on every poll, not on every restart ──────────


def test_a_native_entry_that_falls_back_raises_the_repair_once() -> None:
    stub = _coordinator(_NATIVE)
    with patch(_CREATE) as create:
        _note_portal_fallback(stub)
        _note_portal_fallback(stub)  # the next poll
        _note_portal_fallback(stub)  # and the one after
    assert create.call_count == 1
    kwargs = create.call_args.kwargs
    assert create.call_args.args[2] == f"{_ENTRY_ID}_portal_fallback"
    assert kwargs["is_fixable"] is True
    assert kwargs["translation_key"] == "portal_fallback"
    assert kwargs["data"] == {
        "entry_id": _ENTRY_ID, "reason": "portal_fallback", "brand": "audi",
    }
    assert "description" not in kwargs
    assert stub.entry.data[CONF_PORTAL_FALLBACK_NOTICE] == PORTAL_FALLBACK_RAISED


def test_a_restart_does_not_raise_it_again() -> None:
    """The record is in entry.data, which survives a restart; a fresh coordinator
    built on the same entry finds it and stays quiet."""
    first = _coordinator(_NATIVE)
    with patch(_CREATE) as create:
        _note_portal_fallback(first)
        assert create.call_count == 1
        restarted = _coordinator(first.entry.data)
        _note_portal_fallback(restarted)
    assert create.call_count == 1


def test_the_repair_survives_a_restart() -> None:
    """Persistent, so the owner can still confirm after a restart."""
    stub = _coordinator(_NATIVE)
    with patch(_CREATE) as create:
        _note_portal_fallback(stub)
    assert create.call_args.kwargs["is_persistent"] is True


def test_no_notice_while_the_native_sign_in_works() -> None:
    stub = _coordinator(_NATIVE, strategy="idk")
    with patch(_CREATE) as create:
        _note_portal_fallback(stub)
    create.assert_not_called()
    assert CONF_PORTAL_FALLBACK_NOTICE not in stub.entry.data


def test_a_genuine_portal_entry_gets_no_notice() -> None:
    stub = _coordinator({})
    with patch(_CREATE) as create:
        _note_portal_fallback(stub)
    create.assert_not_called()
    assert CONF_PORTAL_FALLBACK_NOTICE not in stub.entry.data


def test_an_owner_added_portal_channel_is_not_a_surprise() -> None:
    stub = _coordinator({**_NATIVE, CONF_SUPPLEMENTARY_EU_PORTAL: True})
    with patch(_CREATE) as create:
        _note_portal_fallback(stub)
    create.assert_not_called()


def test_a_failing_notice_never_breaks_the_caller() -> None:
    stub = _coordinator(_NATIVE)
    with patch(_CREATE, side_effect=RuntimeError("registry gone")):
        _note_portal_fallback(stub)  # must not raise


# ── (b) the standing request waits for the owner ───────────────────────────


def test_kickoff_does_not_run_on_an_unconfirmed_native_entry() -> None:
    stub = _coordinator(_NATIVE)
    scraper = _run_kickoff(stub)
    scraper.kickoff_custom_data_request.assert_not_awaited()
    scraper.get_active_custom_request_identifier.assert_not_awaited()


def test_the_options_dialog_cannot_stand_in_for_the_confirmation() -> None:
    """The options form renders auto-kickoff default-ON, so a plain save writes
    True. That must not file anything on a native entry."""
    stub = _coordinator(
        {**_NATIVE, CONF_EU_DATA_ACT_AUTO_KICKOFF: True},
        options={CONF_EU_DATA_ACT_AUTO_KICKOFF: True},
    )
    scraper = _run_kickoff(stub)
    scraper.kickoff_custom_data_request.assert_not_awaited()


def test_the_manual_button_is_explicit_intent_and_still_works() -> None:
    stub = _coordinator(_NATIVE)
    scraper = _run_kickoff(stub, force=True)
    scraper.kickoff_custom_data_request.assert_awaited_once_with(_VIN)


def test_kickoff_runs_once_the_owner_has_confirmed() -> None:
    stub = _coordinator({**_NATIVE, CONF_PORTAL_FALLBACK_NOTICE: PORTAL_FALLBACK_CONFIRMED})
    scraper = _run_kickoff(stub)
    scraper.kickoff_custom_data_request.assert_awaited_once_with(_VIN)


def test_a_raised_but_unconfirmed_notice_still_holds_the_kickoff() -> None:
    stub = _coordinator({**_NATIVE, CONF_PORTAL_FALLBACK_NOTICE: PORTAL_FALLBACK_RAISED})
    scraper = _run_kickoff(stub)
    scraper.kickoff_custom_data_request.assert_not_awaited()


def test_a_genuine_portal_entry_still_auto_kicks_off_and_gets_no_notice() -> None:
    stub = _coordinator({})
    scraper = _run_kickoff(stub)
    scraper.kickoff_custom_data_request.assert_awaited_once_with(_VIN)
    assert CONF_PORTAL_FALLBACK_NOTICE not in stub.entry.data
    scraper.issue_created.assert_not_called()


def test_a_genuine_portal_entry_with_the_toggle_off_is_still_respected() -> None:
    """Unchanged behaviour: the user's own "off" on a portal entry holds."""
    stub = _coordinator({}, options={CONF_EU_DATA_ACT_AUTO_KICKOFF: False})
    scraper = _run_kickoff(stub)
    scraper.kickoff_custom_data_request.assert_not_awaited()


def test_the_owner_added_portal_channel_keeps_its_kickoff() -> None:
    """A supplementary portal the owner added on a native entry is their own
    choice; its kickoff is not held (primary is not the portal here)."""
    stub = _coordinator(
        {**_NATIVE, CONF_SUPPLEMENTARY_EU_PORTAL: True}, strategy="idk",
    )
    scraper = _run_kickoff(stub)
    scraper.kickoff_custom_data_request.assert_awaited_once_with(_VIN)


def test_the_kickoff_path_raises_the_notice_for_a_native_entry() -> None:
    """Startup runs the kickoff helper, which is where the notice is raised."""
    stub = _coordinator(_NATIVE)
    scraper = MagicMock()
    with patch(_SCRAPER, return_value=scraper), patch(_SESS, return_value=MagicMock()), \
            patch(_CREATE) as create:
        asyncio.run(
            VagConnectCoordinator._ensure_data_act_custom_request_kickoff(stub)
        )
    assert create.call_count == 1


# ── the fix flow carries the confirmation ──────────────────────────────────


def _flow(stub: Any) -> Any:
    from custom_components.vag_connect.repairs import _PortalFallbackRepairFlow

    flow = _PortalFallbackRepairFlow(_ENTRY_ID)
    flow.hass = stub.hass
    return flow


def test_the_factory_routes_the_click_to_the_confirmation_flow() -> None:
    from custom_components.vag_connect.repairs import (
        _AuthRepairFlow,
        _PortalFallbackRepairFlow,
        async_create_fix_flow,
    )

    flow = asyncio.run(
        async_create_fix_flow(
            MagicMock(),
            f"{_ENTRY_ID}_portal_fallback",
            {"entry_id": _ENTRY_ID, "reason": "portal_fallback"},
        )
    )
    assert isinstance(flow, _PortalFallbackRepairFlow)
    assert not isinstance(flow, _AuthRepairFlow)


def test_the_fix_flow_asks_in_one_step() -> None:
    stub = _coordinator(_NATIVE)
    form = asyncio.run(_flow(stub).async_step_init())
    assert form["type"] == "form"
    assert form["step_id"] == "confirm"
    assert stub.hass.config_entries.writes == 0  # looking decides nothing
    assert CONF_PORTAL_FALLBACK_NOTICE not in stub.entry.data


def test_confirming_enables_kickoff_and_removes_the_repair() -> None:
    stub = _coordinator({**_NATIVE, CONF_PORTAL_FALLBACK_NOTICE: PORTAL_FALLBACK_RAISED})
    coordinator = MagicMock()
    coordinator._ensure_data_act_custom_request_kickoff = AsyncMock()
    stub.entry.runtime_data = coordinator
    flow = _flow(stub)
    with patch(_DELETE) as delete:
        result = asyncio.run(flow.async_step_confirm({}))
    assert result["type"] == "create_entry"
    assert stub.entry.data[CONF_PORTAL_FALLBACK_NOTICE] == PORTAL_FALLBACK_CONFIRMED
    assert stub.entry.data[CONF_EU_DATA_ACT_AUTO_KICKOFF] is True
    delete.assert_called_once()
    assert delete.call_args.args[2] == f"{_ENTRY_ID}_portal_fallback"
    coordinator._ensure_data_act_custom_request_kickoff.assert_awaited_once()


def test_confirming_overrides_an_earlier_off_in_the_options() -> None:
    """The update listener folds options over data; a stale False there would
    undo the confirmation the owner just gave."""
    stub = _coordinator(_NATIVE, options={CONF_EU_DATA_ACT_AUTO_KICKOFF: False})
    flow = _flow(stub)
    with patch(_DELETE):
        asyncio.run(flow.async_step_confirm({}))
    assert stub.entry.options[CONF_EU_DATA_ACT_AUTO_KICKOFF] is True


def test_after_confirming_the_kickoff_runs_and_the_notice_stays_gone() -> None:
    stub = _coordinator({**_NATIVE, CONF_PORTAL_FALLBACK_NOTICE: PORTAL_FALLBACK_RAISED})
    flow = _flow(stub)
    with patch(_DELETE):
        asyncio.run(flow.async_step_confirm({}))
    with patch(_CREATE) as create:
        _note_portal_fallback(stub)
    create.assert_not_called()
    scraper = _run_kickoff(stub)
    scraper.kickoff_custom_data_request.assert_awaited_once_with(_VIN)


def test_a_failing_kickoff_does_not_undo_the_confirmation() -> None:
    stub = _coordinator(_NATIVE)
    coordinator = MagicMock()
    coordinator._ensure_data_act_custom_request_kickoff = AsyncMock(
        side_effect=RuntimeError("portal down")
    )
    stub.entry.runtime_data = coordinator
    with patch(_DELETE):
        result = asyncio.run(_flow(stub).async_step_confirm({}))
    assert result["type"] == "create_entry"
    assert stub.entry.data[CONF_PORTAL_FALLBACK_NOTICE] == PORTAL_FALLBACK_CONFIRMED


def test_the_flow_aborts_when_the_entry_is_gone() -> None:
    stub = _coordinator(_NATIVE)
    stub.hass.config_entries = _ConfigEntries(_Entry({}))
    stub.hass.config_entries._entry = None  # type: ignore[assignment]
    result = asyncio.run(_flow(stub).async_step_confirm({}))
    assert result["type"] == "abort"
    assert result["reason"] == "entry_gone"


def test_the_notice_is_removed_with_its_entry() -> None:
    import asyncio as _a

    from custom_components.vag_connect import async_remove_entry

    entry = _Entry({})
    with patch(_DELETE) as delete, patch(
        "custom_components.vag_connect.cariad.auth._token_storage.TokenStorage.clear",
        new=AsyncMock(),
    ), patch("homeassistant.helpers.storage.Store"), patch(
        "custom_components.vag_connect.held_push.async_remove_held_store",
        new=AsyncMock(),
    ):
        _a.run(async_remove_entry(MagicMock(), entry))  # type: ignore[arg-type]
    assert delete.call_args.args[2] == f"{_ENTRY_ID}_portal_fallback"


# ── the text: fixable means it lives in the flow step ──────────────────────


def test_the_flow_step_gets_the_brand_for_its_text() -> None:
    from custom_components.vag_connect.repairs import _PortalFallbackRepairFlow

    flow = _PortalFallbackRepairFlow(_ENTRY_ID, "audi")
    flow.hass = MagicMock()
    form = asyncio.run(flow.async_step_init())
    assert form["description_placeholders"] == {"brand": "audi"}


def test_every_language_carries_the_notice_in_the_flow_step() -> None:
    import json
    import pathlib

    root = pathlib.Path("custom_components/vag_connect")
    files = [root / "strings.json", *sorted((root / "translations").glob("*.json"))]
    assert len(files) >= 13, "locale files missing - the check would be vacuous"
    for f in files:
        issue = json.loads(f.read_text(encoding="utf-8"))["issues"]["portal_fallback"]
        assert "description" not in issue, f.name  # hassfest: fixable has none
        step = issue["fix_flow"]["step"]["confirm"]
        assert "{brand}" in issue["title"], f.name
        assert "{brand}" in step["description"], f.name
        assert step["title"], f.name
        assert issue["fix_flow"]["abort"]["entry_gone"], f.name
