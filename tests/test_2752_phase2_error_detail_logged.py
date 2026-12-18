# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2752 — the Phase-2 (browser-login poll) WARNING must carry the IDP's reason.

A CUPRA Tavascan device-code login failed with::

    Browser login Phase 2 failed for cupra: AuthenticationError (unknown)

and nothing more. The actual cause the IDP returned lived only in
``self._dag_error`` (``= str(err)``), which was never logged and is not shown in
the dialog (the brand-picker fallback notes it is "future: repair-issue /
notification"). So the reporter could not retrieve it: the WARNING carried only
the exception class, and the terminal-error branch of ``poll_for_tokens`` is not
logged at any level.

The fix appends ``self._dag_error`` to that WARNING. These tests drive the real
``_do_poll_tokens`` and read the captured log, rather than asserting on source
text — a mutation that drops the detail must make a test go red.

The redaction contract (#1355) is inherited for free: the MBB-mint error's
``str()`` is already redacted (the account UUID is an attribute, never in the
message), so appending ``str(err)`` cannot leak it. The second test guards that
at this log site, on the real success→mint-fail path.
"""
from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.cariad.auth._mbboauth import _refresh_error
from custom_components.vag_connect.cariad.exceptions import AuthenticationError
from custom_components.vag_connect.config_flow import VagConnectConfigFlow
from custom_components.vag_connect.const import DOMAIN

_LOGGER_NAME = "custom_components.vag_connect.config_flow"

# The live MBB rejection, account UUID replaced by a placeholder (as in #1809).
_UNKNOWN_USER_BODY = json.dumps(
    {
        "error": "invalid_grant",
        "error_description": "Unknown user 00000000-0000-0000-0000-000000000000",
    }
)


def _flow() -> VagConnectConfigFlow:
    flow = VagConnectConfigFlow()
    flow.hass = MagicMock()
    flow.context = {}
    flow.handler = DOMAIN
    flow.flow_id = "test"
    flow._dag_brand = "cupra"
    flow._dag_mbb = False
    flow._dag_device_code = "dev-code"
    flow._dag_poll_interval = 1
    flow._dag_expires_in = 300
    flow._dag_session = None
    return flow


def test_device_grant_idp_reason_reaches_the_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The #2752 path: the first poll comes back with a hard rejection, carrying
    # the IDP's error + error_description in the exception message.
    detail = (
        "Device grant: unexpected /token error 400 (invalid_client): "
        "client authentication failed"
    )
    flow = _flow()
    flow._dag_client = MagicMock()
    flow._dag_client.poll_for_tokens = AsyncMock(
        side_effect=AuthenticationError(detail)
    )

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        asyncio.run(flow._do_poll_tokens())

    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == _LOGGER_NAME and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1, warnings
    line = warnings[0]
    # The detail the reporter needs is now present...
    assert "invalid_client" in line
    assert "client authentication failed" in line
    # ...without dropping what the WARNING already carried (no regression).
    assert "cupra" in line
    assert "AuthenticationError" in line
    # And the error was swallowed into _dag_error, not propagated.
    assert flow._dag_error == detail


def test_mbb_mint_detail_stays_redacted_in_the_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # GUARD: on the real success→mint-fail path, the MBB error's str() is
    # redacted (#1355), so appending it to the WARNING must not leak the UUID.
    flow = _flow()
    flow._dag_mbb = True

    token_set = MagicMock()
    token_set.id_token = ""  # _extract_user_id_from_id_token falls back, never raises
    flow._dag_client = MagicMock()
    flow._dag_client.poll_for_tokens = AsyncMock(return_value=token_set)

    redacted = _refresh_error(400, _UNKNOWN_USER_BODY, False)
    # Precondition: the exception carries the UUID as an attribute, not in str().
    assert "Unknown user" in redacted.oauth_error_description
    assert "Unknown user" not in str(redacted)

    async def _boom_mint(*_a: object, **_k: object) -> None:
        raise redacted

    monkeypatch.setattr(
        "custom_components.vag_connect.cariad.auth._mbboauth.mint_mbb_bearer",
        _boom_mint,
    )

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        asyncio.run(flow._do_poll_tokens())

    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == _LOGGER_NAME and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1, warnings
    line = warnings[0]
    # The safe part of the reason is present...
    assert "invalid_grant" in line
    # ...but the account UUID and the raw "Unknown user" phrase never are.
    assert "Unknown user" not in line
    assert "0000" not in line
