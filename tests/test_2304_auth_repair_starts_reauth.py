# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2304 - the Repair button of a sign-in notice starts reauth the native way.

``ConfigEntry.async_start_reauth`` is how Home Assistant starts a reauth: it
starts none while a reauth or reconfigure flow of the entry is already open, so
a second click on the notice does not stack a second sign-in form. A step other
than reauth still goes through ``flow.async_init``. When the entry is gone, the
repair starts nothing and finishes, so Home Assistant deletes the notice; an
abort would have left the notice in place.
"""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.vag_connect import repairs
from custom_components.vag_connect.const import DOMAIN

ENTRY = "entry-2304"


def _flow(entry: Any, reason: str = "invalid_credentials", hass: Any = None) -> Any:
    hass = hass if hass is not None else MagicMock()
    hass.config_entries.async_get_entry = MagicMock(
        side_effect=lambda eid: entry if eid == ENTRY else None
    )
    hass.config_entries.flow.async_init = AsyncMock(return_value={"type": "form"})
    flow = repairs._AuthRepairFlow(ENTRY, reason)  # noqa: SLF001
    flow.hass = hass
    return flow


def test_a_sign_in_notice_starts_reauth_through_the_entry() -> None:
    entry = MagicMock()
    flow = _flow(entry)
    result = asyncio.run(flow.async_step_confirm({}))
    assert result["type"] == "create_entry"
    entry.async_start_reauth.assert_called_once_with(flow.hass)
    flow.hass.config_entries.flow.async_init.assert_not_called()


def test_every_reauth_reason_takes_the_native_start() -> None:
    reasons = [r for r, step in repairs._FIXABLE_REASONS.items() if step == "reauth"]  # noqa: SLF001
    assert reasons
    for reason in reasons:
        entry = MagicMock()
        flow = _flow(entry, reason)
        asyncio.run(flow.async_step_confirm({}))
        entry.async_start_reauth.assert_called_once_with(flow.hass)
        flow.hass.config_entries.flow.async_init.assert_not_called()


def test_a_step_other_than_reauth_still_starts_its_flow() -> None:
    entry = MagicMock()
    flow = _flow(entry, "needs_reconfigure")
    with patch.dict(repairs._FIXABLE_REASONS, {"needs_reconfigure": "reconfigure"}):  # noqa: SLF001
        result = asyncio.run(flow.async_step_confirm({}))
    assert result["type"] == "create_entry"
    flow.hass.config_entries.flow.async_init.assert_awaited_once_with(
        DOMAIN, context={"source": "reconfigure", "entry_id": ENTRY}
    )
    entry.async_start_reauth.assert_not_called()


def _hass_with_a_sign_in_notice(issue_id: str) -> tuple[Any, Any]:
    """A real ``IssueRegistry`` holding one fixable sign-in notice.

    It sits where ``ir.async_get`` looks it up, so Home Assistant's own repairs
    code deletes from it. Persistence is not what this is about.
    """
    from homeassistant.helpers import issue_registry as ha_ir

    hass = MagicMock()
    registry = ha_ir.IssueRegistry(hass)
    registry.async_schedule_save = MagicMock()  # type: ignore[method-assign]
    hass.data = {ha_ir.DATA_REGISTRY: registry}
    registry.async_get_or_create(
        DOMAIN,
        issue_id,
        is_fixable=True,
        is_persistent=False,
        severity=ha_ir.IssueSeverity.ERROR,
        translation_key="invalid_credentials",
        data={"entry_id": ENTRY, "reason": "invalid_credentials"},
    )
    return hass, registry


def _finish(hass: Any, flow: Any, issue_id: str, result: Any) -> None:
    """Hand a result to Home Assistant's repairs flow manager, as it does when
    a step finishes. The manager reads the issue id from ``init_data`` on
    2026.6 and from ``context`` on later versions; both are set the way
    ``FlowManager.async_init`` sets them."""
    from homeassistant.components.repairs.issue_handler import RepairsFlowManager

    flow.handler = DOMAIN
    flow.context = {"issue_id": issue_id}
    flow.init_data = {"issue_id": issue_id}
    asyncio.run(RepairsFlowManager(hass).async_finish_flow(flow, result))


def test_the_notice_is_deleted_when_the_entry_is_gone() -> None:
    issue_id = f"{ENTRY}_invalid_credentials"
    hass, registry = _hass_with_a_sign_in_notice(issue_id)
    key = (DOMAIN, issue_id)
    flow = _flow(None, hass=hass)

    # Control: an abort leaves the notice, so the assertion below measures a
    # difference and not something that would happen to any result.
    _finish(hass, flow, issue_id, flow.async_abort(reason="entry_gone"))
    assert key in registry.issues

    result = asyncio.run(flow.async_step_confirm({}))
    assert result["type"] == "create_entry"
    _finish(hass, flow, issue_id, result)
    assert key not in registry.issues

    # Nothing was started for the entry that no longer exists.
    hass.config_entries.async_get_entry.assert_called_with(ENTRY)
    hass.config_entries.flow.async_init.assert_not_called()


def test_the_form_comes_first_and_starts_nothing() -> None:
    entry = MagicMock()
    flow = _flow(entry)
    result = asyncio.run(flow.async_step_confirm(None))
    assert result["type"] == "form"
    assert result["step_id"] == "confirm"
    entry.async_start_reauth.assert_not_called()
    flow.hass.config_entries.flow.async_init.assert_not_called()
