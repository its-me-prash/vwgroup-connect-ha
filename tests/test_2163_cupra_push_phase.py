# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Push failures expose a fixed phase without leaking exception details."""
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.cariad.push.cupra_seat_fcm import (
    CupraSeatPushManager,
)


@pytest.mark.parametrize(
    "phase",
    ["no-access-token", "access-token", "fcm-registration", "ola-subscription", "fcm-listen"],
)
async def test_failed_push_phase_is_safe_and_does_not_change_strikes(
    monkeypatch, caplog, phase,
):
    secret = "synthetic-secret: endpoint and bearer"
    fake_client = MagicMock()
    manager = CupraSeatPushManager(
        AsyncMock(),
        user_id="fixture",
        access_token_provider=AsyncMock(return_value="fake-token"),
        vins=["WVWZZZTEST0000000"],
        brand="cupra",
    )

    async def failure(*args, **kwargs):
        manager._stop_event.set()
        raise RuntimeError(secret)

    async def missing():
        manager._stop_event.set()
        return None

    fake_client.checkin_or_register = AsyncMock(return_value="fake-fcm-token")
    fake_client.start = AsyncMock()
    fake_client.stop = AsyncMock()
    manager._post_ola_subscription = AsyncMock()
    monkeypatch.setitem(
        sys.modules,
        "firebase_messaging",
        SimpleNamespace(FcmPushClient=MagicMock(return_value=fake_client),
                        FcmRegisterConfig=MagicMock()),
    )

    if phase == "no-access-token":
        manager._access_token_provider = missing
    elif phase == "access-token":
        manager._access_token_provider = failure
    elif phase == "fcm-registration":
        fake_client.checkin_or_register = failure
    elif phase == "ola-subscription":
        manager._post_ola_subscription = failure
    else:
        fake_client.start = failure

    await manager._run_loop()
    assert manager.last_failure_reason == f"connect-loop: {phase}: RuntimeError"
    assert manager.strike_count == 1
    assert secret not in caplog.text
    assert "fake-token" not in caplog.text
    assert "WVWZZZTEST0000000" not in caplog.text
    if phase in {"no-access-token", "access-token"}:
        fake_client.checkin_or_register.assert_not_called()
