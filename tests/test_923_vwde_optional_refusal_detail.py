# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#923 — an optional volkswagen.de read records what its 401/403 says.

The parking position read answers 401 on every Volkswagen car in the test
cohort, and the diagnostics file showed only "401": the body was never read,
so nobody could tell what VW's refusal actually says. An optional read now
records a known BFF code with its name, or the short token values of the usual
error fields, or the body's key names, or its type and length. Free text,
values with spaces and anything that could be a VIN, UUID or user id are never
kept. An empty body still reads as the bare status.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from custom_components.vag_connect.cariad.auth._website_authproxy import (
    WebsiteAuthProxyConnector,
    _refusal_detail,
)

_VIN = "WVWZZZE1ZMP000001"
_UUID = "3f2504e0-4f89-11d3-9a0c-0305e82c3301"


def test_a_known_bff_code_gives_number_and_name() -> None:
    body = json.dumps({"error": {"code": 0xFA4, "message": "user Max did not consent"}})
    assert _refusal_detail(body, "application/json") == " (BFF 4004 missingUserConsent)"


def test_short_tokens_of_the_error_fields_are_kept() -> None:
    body = json.dumps({"error": "invalid_token",
                       "error_description": "Token of max@example.com expired"})
    out = _refusal_detail(body, "application/json")
    assert out == " (error=invalid_token)"
    assert "max" not in out and "expired" not in out


def test_an_unknown_numeric_code_is_kept_as_a_number() -> None:
    assert _refusal_detail(json.dumps({"code": 9123}), "application/json") == " (code=9123)"


def test_identifiers_never_pass_as_tokens() -> None:
    for value in (_VIN, _UUID, "user 1234", "a" * 41, "1234567"):
        out = _refusal_detail(json.dumps({"code": value}), "application/json")
        assert value not in out, (value, out)
        assert out == " (json keys: code)", (value, out)


def test_key_names_only_when_no_field_qualifies() -> None:
    body = json.dumps({"message": "Unauthorized for VIN " + _VIN, "path": "/x"})
    out = _refusal_detail(body, "application/json")
    assert out == " (json keys: message, path)"
    assert _VIN not in out


def test_a_non_json_body_gives_type_and_length_only() -> None:
    body = "<html><body>401 for " + _VIN + "</body></html>"
    out = _refusal_detail(body, "text/html; charset=utf-8")
    assert out == f" (text/html, {len(body)} chars)"
    assert _VIN not in out


def test_an_empty_body_keeps_the_bare_status() -> None:
    assert _refusal_detail("", "application/json") == ""
    assert _refusal_detail("   ", "") == ""


# ── the read itself ──────────────────────────────────────────────────────────


class _Resp:
    def __init__(self, status: int, body: str, ctype: str) -> None:
        self.status = status
        self._body = body
        self.headers = {"Content-Type": ctype}

    async def __aenter__(self) -> "_Resp":
        return self

    async def __aexit__(self, *_a: Any) -> bool:
        return False

    async def text(self, errors: str | None = None) -> str:
        return self._body


class _Session:
    def __init__(self, resp: _Resp) -> None:
        self.resp = resp

    def get(self, url: str, **_kw: Any) -> _Resp:
        return self.resp


def _conn(resp: _Resp) -> WebsiteAuthProxyConnector:
    c = WebsiteAuthProxyConnector.__new__(WebsiteAuthProxyConnector)
    c._session = _Session(resp)  # type: ignore[assignment]
    c._headers = lambda extra=None: dict(extra or {})  # type: ignore[method-assign]
    c.probe_outcomes = {}
    return c


def _read(resp: _Resp) -> tuple[Any, dict[str, str]]:
    c = _conn(resp)
    out = asyncio.run(c._get_json(
        "https://www.volkswagen.de/app/authproxy/x/parkingposition",
        optional=True, record_as="parkingposition",
    ))
    return out, c.probe_outcomes


def test_an_optional_401_records_the_refusal_and_returns_none() -> None:
    out, outcomes = _read(_Resp(401, json.dumps({"error": "invalid_token"}), "application/json"))
    assert out is None
    assert outcomes["parkingposition"] == "401 (error=invalid_token)"


def test_an_optional_401_with_an_empty_body_stays_401() -> None:
    _, outcomes = _read(_Resp(401, "", "application/json"))
    assert outcomes["parkingposition"] == "401"


def test_a_body_that_cannot_be_read_stays_401() -> None:
    resp = _Resp(403, "", "application/json")

    async def _broken(errors: str | None = None) -> str:
        raise RuntimeError("connection reset")

    resp.text = _broken  # type: ignore[method-assign]
    _, outcomes = _read(resp)
    assert outcomes["parkingposition"] == "403"


def test_a_trailing_newline_does_not_sneak_a_value_through() -> None:
    out = _refusal_detail(json.dumps({"error": "invalid\n"}), "application/json")
    assert "invalid" not in out and "\n" not in out
    assert out == " (json keys: error)"


def test_an_odd_content_type_is_not_echoed() -> None:
    out = _refusal_detail("<x>", "text/html; name=" + "A" * 200)
    assert out == " (text/html, 3 chars)"
    out = _refusal_detail("<x>", "Mueller Hans " + _VIN)
    assert out == " (unknown type, 3 chars)"
