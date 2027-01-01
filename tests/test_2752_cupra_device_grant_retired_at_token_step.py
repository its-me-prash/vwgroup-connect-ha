# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2752 (CUPRA Tavascan, @stevens-l / @skjkan) — the device-code grant is
retired at the TOKEN step, not at ``/device_authorization``.

For Audi and Porsche the retirement shows in Phase 1: ``/device_authorization``
answers 403 ``unauthorized_client`` and ``_is_grant_retired`` flips
``_dag_grant_disabled`` so the brand picker shows the honest
``device_grant_retired`` banner (pinned by ``test_1364_device_grant_retired``).

CUPRA is different. Phase 1 succeeds — a ``user_code`` is issued — and the
refusal lands one step later, at ``/token``:

    Browser login Phase 2 failed for cupra: AuthenticationError (unknown) —
    Device grant: unexpected /token error 403 (unauthorized_client): Grant type
    'urn:ietf:params:oauth:grant-type:device_code' not allowed for the client.

Phase 2 never consulted ``_is_grant_retired``, so the flag stayed False and the
flow dropped back to the brand picker with a bare "AuthenticationError
(unknown)". This pins that a retired-grant rejection at the token step now sets
the same flag — but only for the plain device-code path, so the MBB mint keeps
its own classification.
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from custom_components.vag_connect.config_flow import VagConnectConfigFlow
from custom_components.vag_connect.const import DOMAIN

# The exact Phase-2 rejection @skjkan captured on v5.16.0.
_CUPRA_TOKEN_REFUSAL = (
    "Device grant: unexpected /token error 403 (unauthorized_client): "
    "Grant type 'urn:ietf:params:oauth:grant-type:device_code' not allowed "
    "for the client."
)


class _PollRaises:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def poll_for_tokens(self, *a: object, **k: object) -> object:
        raise self._exc


def _flow(*, mbb: bool, poll_exc: Exception) -> VagConnectConfigFlow:
    flow = VagConnectConfigFlow()
    flow.hass = MagicMock()
    flow.context = {}
    flow.handler = DOMAIN
    flow.flow_id = "test"
    flow._dag_brand = "cupra"
    flow._dag_mbb = mbb
    flow._dag_device_code = "dc"
    flow._dag_poll_interval = 5
    flow._dag_expires_in = 300
    flow._dag_session = None  # the finally uses getattr(..., None) → no close
    flow._dag_client = _PollRaises(poll_exc)
    return flow


def test_cupra_token_step_unauthorized_client_flips_the_retired_flag() -> None:
    """The headline: the Phase-2 403 unauthorized_client now sets
    ``_dag_grant_disabled`` so the brand picker shows ``device_grant_retired``
    instead of a silent drop."""
    from custom_components.vag_connect.cariad.exceptions import AuthenticationError

    flow = _flow(mbb=False, poll_exc=AuthenticationError(_CUPRA_TOKEN_REFUSAL))
    assert flow._dag_grant_disabled is False

    asyncio.run(flow._do_poll_tokens())

    assert flow._dag_grant_disabled is True


def test_the_retired_flag_then_shows_the_honest_banner() -> None:
    """End to end: with the flag set, the brand picker renders the honest
    banner — the same one Audi and Škoda reach, now reachable for CUPRA."""
    from custom_components.vag_connect.cariad.exceptions import AuthenticationError

    flow = _flow(mbb=False, poll_exc=AuthenticationError(_CUPRA_TOKEN_REFUSAL))
    asyncio.run(flow._do_poll_tokens())

    res = asyncio.run(flow.async_step_browser_login(None))
    assert res["type"] == "form"
    assert res["errors"]["base"] == "device_grant_retired"


def test_an_expired_code_is_not_mistaken_for_a_retirement() -> None:
    """Only a retired-grant rejection flips the flag. A user who simply took too
    long (expired_token) must not be told the grant is retired."""
    from custom_components.vag_connect.cariad.exceptions import AuthenticationError

    flow = _flow(
        mbb=False,
        poll_exc=AuthenticationError(
            "Device grant: the user_code expired before the user completed "
            "the browser approval"
        ),
    )
    asyncio.run(flow._do_poll_tokens())
    assert flow._dag_grant_disabled is False


def test_the_mbb_mint_path_keeps_its_own_classification() -> None:
    """The guard is deliberate: on the MBB flow an unauthorized_client at the
    mint is "undetermined", not a device-grant retirement, so the flag must stay
    False there and let ``classify_mbb_mint_failure`` speak."""
    from custom_components.vag_connect.cariad.exceptions import AuthenticationError

    flow = _flow(
        mbb=True,
        poll_exc=AuthenticationError(
            "MBB register/token failed: HTTP 403 (unauthorized_client)"
        ),
    )
    asyncio.run(flow._do_poll_tokens())
    assert flow._dag_grant_disabled is False
