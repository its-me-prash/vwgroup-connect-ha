# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2284 (@EosReborn) - a refused My Škoda token exchange says what it got back.

Since 24 November the Škoda token exchange answers HTTP 403, and the only trace
was ``Škoda token exchange failed HTTP 403 (body 13 chars)``: status and length,
nothing that tells a refusal with an error code apart from an answer that is not
JSON at all. The message now ends with the same label the Porsche exchange uses
(``oauth_error_label``): the error code when the answer carries one, ``no usable
error code`` for JSON without one, ``non-JSON body`` otherwise. Only a value
shaped like an error code is ever shown, so free text in the answer never
reaches the log.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.vag_connect.cariad.auth.idk import IDKAuth
from custom_components.vag_connect.cariad.exceptions import AuthenticationError
from custom_components.vag_connect.cariad.models import BRAND_SKODA

_PREFIX = "Škoda token exchange failed HTTP"


def _exchange(status: int, body: str) -> AuthenticationError:
    resp = AsyncMock()
    resp.status = status
    resp.text = AsyncMock(return_value=body)
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post = MagicMock(return_value=resp)
    auth = IDKAuth(session, BRAND_SKODA)
    with pytest.raises(AuthenticationError) as exc:
        asyncio.run(auth._exchange_code_skoda("CODE", "VERIFIER"))
    return exc.value


def test_a_body_that_is_not_json_is_labelled_as_such() -> None:
    err = _exchange(403, "Access Denied")
    assert str(err) == f"{_PREFIX} 403 (body 13 chars) — non-JSON body"
    assert err.status == 403


def test_the_error_code_of_a_json_answer_is_shown() -> None:
    err = _exchange(403, '{"error": "ACCESS_DENIED"}')
    assert str(err).endswith("— ACCESS_DENIED")
    assert str(err).startswith(f"{_PREFIX} 403 (body ")


def test_an_errorcode_field_is_read_as_well() -> None:
    err = _exchange(403, '{"errorCode": "RS.security.9007"}')
    assert str(err).endswith("— RS.security.9007")


def test_json_without_a_code_says_so() -> None:
    err = _exchange(403, '{"status": 403}')
    assert str(err).endswith("— no usable error code")


def test_a_nested_error_object_is_not_a_code() -> None:
    err = _exchange(403, '{"error": {"code": "X", "message": "nope"}}')
    assert str(err).endswith("— no usable error code")


@pytest.mark.parametrize(
    "value",
    [
        "user@example.com",
        "eyJhbGciOiJIUzI1NiJ9eyJzdWIiOiIxMjM0NTY3ODkwIn0",
        "The refresh token for this account was revoked by the server",
    ],
)
def test_free_text_in_the_answer_never_reaches_the_message(value: str) -> None:
    err = _exchange(403, '{"error": "%s"}' % value)
    assert value not in str(err)
    assert str(err).endswith("— no usable error code")


def test_the_status_and_length_stay_where_they_were() -> None:
    """The log line and the stale-data repair read the same message and status."""
    err = _exchange(401, "")
    assert str(err) == f"{_PREFIX} 401 (body 0 chars) — non-JSON body"
    assert err.status == 401


def test_the_error_description_is_never_read() -> None:
    err = _exchange(
        400,
        '{"error": "invalid_grant", "error_description": "code XYZ123 expired"}',
    )
    assert str(err).endswith("— invalid_grant")
    assert "XYZ123" not in str(err)
