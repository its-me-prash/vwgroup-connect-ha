# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A failed vw.de OTP step must not re-show a form that can no longer submit.

@JvtK8 (#2684, v5.13.2, ID. Buzz Cargo, NL) hit an HTTP 400 on the e-mail-code
step and was then stuck: the retry form answered "Volkswagen not reachable"
without even trying. The cause is structural, not network -- ``_ovw_submit_otp``
runs ``_ovw_close_session`` in a ``finally`` on *every* outcome, so the one-shot
login session is gone the moment the first code is submitted. Re-showing the
same code form then dead-ends on the next submit, where the ``connector is None``
guard raises before any request is sent.

The fix routes a failed OTP step back to the credential step, which begins a
fresh login and e-mails a new code, in both flows that have an OTP step (the
options dialog and the supplementary-reauth repair). The grounding is that no
upstream project keeps the closed session alive for a retry; the documented move
is to restart the auth flow. These tests pin the route-back and that the code
form is still shown once while the session is alive.
"""
from __future__ import annotations

import asyncio
import inspect
from unittest.mock import AsyncMock, MagicMock

from custom_components.vag_connect import config_flow, repairs


def _run(coro):
    return asyncio.run(coro)


# ── options flow: a failed OTP routes back to credentials, not the dead form ──


def _otp_stub(submit: AsyncMock) -> MagicMock:
    stub = MagicMock()
    stub._ovw_submit_otp = submit
    stub._ovw_username = "someone@example.com"
    stub.async_step_add_vwde = AsyncMock(return_value={"step_id": "add_vwde"})
    stub._ovw_finish = AsyncMock(return_value={"type": "create_entry"})
    stub.async_show_form = MagicMock(return_value={"step_id": "add_vwde_otp"})
    return stub


def _drive_otp(submit: AsyncMock, user_input):
    stub = _otp_stub(submit)
    bound = config_flow.VagConnectOptionsFlow.async_step_add_vwde_otp.__get__(stub)
    return stub, _run(bound(user_input))


def test_refused_code_routes_back_to_credentials() -> None:
    stub, _ = _drive_otp(
        AsyncMock(side_effect=ValueError("authproxy_refused")),
        {"mfa_code": "123456"},
    )
    assert stub.async_step_add_vwde.await_count == 1
    assert stub._ovw_otp_error == "authproxy_refused"
    assert stub.async_show_form.call_count == 0, "re-showed a form that cannot submit"


def test_login_not_completed_routes_back_too() -> None:
    """``ok is False`` is a login that did not complete after the code; the
    session is just as dead, so it must route back the same way."""
    stub, _ = _drive_otp(AsyncMock(return_value=False), {"mfa_code": "123456"})
    assert stub.async_step_add_vwde.await_count == 1
    assert stub._ovw_otp_error == "invalid_otp"
    assert stub.async_show_form.call_count == 0


def test_a_good_code_still_finishes() -> None:
    stub, _ = _drive_otp(AsyncMock(return_value=True), {"mfa_code": "123456"})
    assert stub._ovw_finish.await_count == 1
    assert stub.async_step_add_vwde.await_count == 0


def test_the_code_form_is_still_shown_once_while_the_session_is_alive() -> None:
    stub, _ = _drive_otp(AsyncMock(return_value=True), None)
    assert stub._ovw_submit_otp.await_count == 0, "nothing submitted on first display"
    assert stub.async_show_form.call_count == 1
    _args, kwargs = stub.async_show_form.call_args
    assert kwargs["step_id"] == "add_vwde_otp"


# ── the credential step surfaces the carried-over reason, then clears it ──


def test_credentials_step_shows_the_carried_error_and_clears_it() -> None:
    stub = MagicMock()
    stub._ovw_otp_error = "authproxy_refused"
    stub._config_entry.data.get.return_value = next(iter(config_flow._VWDE_BRANDS))
    stub.async_show_form = MagicMock(return_value={"step_id": "add_vwde"})
    bound = config_flow.VagConnectOptionsFlow.async_step_add_vwde.__get__(stub)
    _run(bound(None))
    assert stub.async_show_form.call_count == 1
    _args, kwargs = stub.async_show_form.call_args
    assert kwargs["step_id"] == "add_vwde"
    assert kwargs["errors"] == {"base": "authproxy_refused"}
    assert stub._ovw_otp_error is None, "the carried reason must be cleared once shown"


def test_credentials_step_is_clean_on_a_fresh_entry() -> None:
    """No carried error, no false message on the first credential prompt."""
    stub = MagicMock()
    stub._ovw_otp_error = None
    stub._config_entry.data.get.return_value = next(iter(config_flow._VWDE_BRANDS))
    stub.async_show_form = MagicMock(return_value={"step_id": "add_vwde"})
    bound = config_flow.VagConnectOptionsFlow.async_step_add_vwde.__get__(stub)
    _run(bound(None))
    _args, kwargs = stub.async_show_form.call_args
    assert kwargs["errors"] == {}


# ── repairs flow: the same route-back ──


def test_repairs_otp_routes_back_to_credentials() -> None:
    stub = MagicMock()
    stub._ovw_submit_otp = AsyncMock(side_effect=ValueError("authproxy_refused"))
    stub.async_step_credentials = AsyncMock(return_value={"step_id": "credentials"})
    stub._async_resolve = AsyncMock(return_value={"type": "create_entry"})
    stub.async_show_form = MagicMock(return_value={"step_id": "otp"})
    bound = repairs._SupplementaryReauthRepairFlow.async_step_otp.__get__(stub)
    _run(bound({"mfa_code": "123456"}))
    assert stub.async_step_credentials.await_count == 1
    assert stub._ovw_otp_error == "authproxy_refused"
    assert stub.async_show_form.call_count == 0


# ── the failure branches really route back (guards the shape at the source) ──


def test_options_otp_failure_branch_routes_back() -> None:
    src = inspect.getsource(
        config_flow.VagConnectOptionsFlow.async_step_add_vwde_otp
    )
    assert "self.async_step_add_vwde()" in src, "failure no longer routes back"


def test_repairs_otp_failure_branch_routes_back() -> None:
    src = inspect.getsource(repairs._SupplementaryReauthRepairFlow.async_step_otp)
    assert "self.async_step_credentials()" in src, "failure no longer routes back"
