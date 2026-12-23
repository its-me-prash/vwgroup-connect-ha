# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2802 (DirkUHofmann) — the "EU Data Act portal took over" repair must not
prompt to authorise a new standing request while one is already active.

The notice (#1879) fires when the portal is only a fallback for a native entry
and the owner has not confirmed a standing request. None of its conditions
looked at whether a Custom Data Request already exists. On a CUPRA the OLA API
is behind the attestation wall, so the portal legitimately takes over at
runtime and carries data from an existing request; after a primary-strategy
change the card then appeared with its premise already false — a request was
live and data was arriving.

Pinned here: when the entry already carries active Data Act identifiers (a live
request, persisted per VIN in options, falling back to data), the notice is
suppressed on both the kickoff and the poll path. A native fallback with no
request yet still raises it, so #1879 is unchanged.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

from custom_components.vag_connect.cariad.models import TokenSet
from custom_components.vag_connect.const import (
    CONF_DATA_ACT_IDENTIFIERS,
    CONF_PORTAL_FALLBACK_NOTICE,
)
from custom_components.vag_connect.coordinator import _note_portal_fallback

_CREATE = "custom_components.vag_connect.repairs.ir.async_create_issue"
_ENTRY_ID = "01ABCDEFGHIJKLMNOPQRSTUVWX"
_VIN = "WAUZZZ00000000000"
# A native (not portal-created) entry whose strategy chain ended on the portal.
_NATIVE = {"dag_initial_tokens": {"strategy": "device_grant"}}


class _Entry:
    def __init__(self, data: dict[str, Any], options: dict[str, Any] | None = None):
        self.entry_id = _ENTRY_ID
        self.data = dict(data)
        self.options = dict(options or {})


class _ConfigEntries:
    def __init__(self, entry: _Entry) -> None:
        self._entry = entry

    def async_update_entry(self, entry: _Entry, **kw: Any) -> None:
        if "data" in kw:
            entry.data = dict(kw["data"])
        if "options" in kw:
            entry.options = dict(kw["options"])

    def async_get_entry(self, entry_id: str) -> _Entry | None:
        return self._entry if entry_id == _ENTRY_ID else None


def _coordinator(
    data: dict[str, Any], options: dict[str, Any] | None = None
) -> Any:
    stub = type("S", (), {})()
    stub.entry = _Entry({"brand": "cupra", **data}, options)
    stub.hass = MagicMock()
    stub.hass.config_entries = _ConfigEntries(stub.entry)
    client = MagicMock()
    client._tokens = TokenSet(
        access_token="a", refresh_token="r", id_token="i",
        strategy="data_act_portal",
    )
    stub._cariad_client = client
    return stub


def test_an_active_request_in_options_suppresses_the_notice() -> None:
    stub = _coordinator(_NATIVE, {CONF_DATA_ACT_IDENTIFIERS: {_VIN: "REQ123"}})
    with patch(_CREATE) as create:
        _note_portal_fallback(stub)
    assert create.call_count == 0
    # The flag is NOT burned, so the notice can still appear later if the
    # request goes away and the portal becomes a true authless fallback.
    assert CONF_PORTAL_FALLBACK_NOTICE not in stub.entry.data


def test_an_active_request_in_data_also_suppresses_the_notice() -> None:
    # options→data fold can lag a session; the kickoff reads both, so does this.
    stub = _coordinator({**_NATIVE, CONF_DATA_ACT_IDENTIFIERS: {_VIN: "REQ123"}})
    with patch(_CREATE) as create:
        _note_portal_fallback(stub)
    assert create.call_count == 0


def test_a_native_fallback_without_a_request_still_raises() -> None:
    stub = _coordinator(_NATIVE)
    with patch(_CREATE) as create:
        _note_portal_fallback(stub)
    assert create.call_count == 1


def test_an_empty_identifier_map_does_not_suppress() -> None:
    # An empty map means no live request — the notice must still fire.
    stub = _coordinator(_NATIVE, {CONF_DATA_ACT_IDENTIFIERS: {}})
    with patch(_CREATE) as create:
        _note_portal_fallback(stub)
    assert create.call_count == 1
