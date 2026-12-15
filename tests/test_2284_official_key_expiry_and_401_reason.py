# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2284 — the official Škoda read now says WHY a key is rejected.

With the mysmob key-listing (``validUntil``) gone, the official read's own
response is the only place left to learn a manual key's expiry
(``X-API-Key-Expires-At``) and the only place to read the 401 ``problem+json``
``type``. Before this, every 401 collapsed to the guess "key rejected (401) —
expired or wrong vehicle", so a user whose key had simply expired could not tell
that apart from a key bound to the wrong car.

Pinned here (A1) the expiry header is captured per key and exposed, and (A2) the
401 reason is taken from the documented problem ``type`` and surfaced — PII-free:
the label never carries the key or VIN. Only the HTTP layer is simulated.
"""
from __future__ import annotations

import asyncio
from typing import Any

from custom_components.vag_connect.cariad.api.skoda_official import (
    SkodaOfficialClient,
    SkodaOfficialKeyRejected,
)

_VIN = "TMBXXXXXXXXXXXXX9"
_KEY = "secret-key-value-must-never-leak"
_P = "https://public.api.connect.skoda-auto.cz/problems"


class _Resp:
    def __init__(
        self, status: int, headers: dict[str, str], body: Any = None
    ) -> None:
        self.status = status
        self.headers = headers
        if body is not None:
            self._body = body
        elif status == 200:
            self._body = {"vehicle": {"name": "Enyaq"}}
        else:
            self._body = {"title": "x"}

    async def json(self, **_kw: Any) -> Any:
        return self._body

    async def text(self, **_kw: Any) -> str:
        return "x"

    async def __aenter__(self) -> "_Resp":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


class _Session:
    """Scripts responses per API key. A list is consumed in order (the last one
    repeats); a single tuple answers every call."""

    def __init__(self, script: dict[str, Any]) -> None:
        self.script = {
            k: (v if isinstance(v, list) else [v]) for k, v in script.items()
        }
        self.keys: list[str] = []

    def request(self, method: str, url: str, **kw: Any) -> _Resp:
        key = (kw.get("headers") or {}).get("X-API-Key", "")
        self.keys.append(key)
        seq = self.script[key]
        status, headers, body = seq.pop(0) if len(seq) > 1 else seq[0]
        return _Resp(status, dict(headers), body)


def _off(script: dict[str, Any]) -> SkodaOfficialClient:
    return SkodaOfficialClient(_Session(script), email=_VIN, password=_KEY)  # type: ignore[arg-type]


def _run(coro: Any) -> Any:
    return asyncio.new_event_loop().run_until_complete(coro)


# -- A1: capture the expiry header ------------------------------------------

def test_a1_captures_expires_at_header() -> None:
    exp = "2026-12-31T23:59:59Z"
    c = _off({_KEY: (200, {"X-API-Key-Expires-At": exp, "RateLimit-Remaining": "19"}, None)})
    _run(c.get_status(_VIN))
    assert c.key_expires_at == exp
    assert c.key_expires_at_for(_VIN) == exp


def test_a1_no_header_leaves_expiry_none() -> None:
    c = _off({_KEY: (200, {"RateLimit-Remaining": "19"}, None)})
    _run(c.get_status(_VIN))
    assert c.key_expires_at is None
    assert c.key_expires_at_for(_VIN) is None


# -- A2: the 401 reason from the documented problem type --------------------

def _raise_401(body: Any, headers: dict[str, str] | None = None) -> SkodaOfficialKeyRejected:
    c = _off({_KEY: (401, headers or {}, body)})
    try:
        _run(c.get_status(_VIN))
    except SkodaOfficialKeyRejected as err:
        return err
    raise AssertionError("expected SkodaOfficialKeyRejected")


def test_a2_expired_key_names_expiry() -> None:
    err = _raise_401({"type": f"{_P}/api-key-expired", "title": "x"})
    assert "expired" in err.label
    assert "MyŠkoda app" in err.label


def test_a2_not_authorized_names_the_vehicle() -> None:
    err = _raise_401({"type": f"{_P}/api-key-not-authorized"})
    assert "not authorized" in err.label


def test_a2_unknown_type_falls_back_to_generic() -> None:
    err = _raise_401({"title": "x"})  # no type
    assert err.label == "key rejected (401) — expired or wrong vehicle"


def test_a2_non_dict_body_falls_back_to_generic() -> None:
    err = _raise_401("Access Denied")  # plain-text body
    assert err.label == "key rejected (401) — expired or wrong vehicle"


# -- A1 + A2 together: an expired 401 names the expiry the server reported ---

def test_expired_label_includes_seen_expiry() -> None:
    exp = "2026-12-01T00:00:00Z"
    c = _off({_KEY: [
        (200, {"X-API-Key-Expires-At": exp}, None),      # 1st read: learn expiry
        (401, {}, {"type": f"{_P}/api-key-expired"}),    # 2nd read: key now rejected
    ]})
    _run(c.get_status(_VIN))
    try:
        _run(c.get_status(_VIN))
    except SkodaOfficialKeyRejected as err:
        assert "expired" in err.label
        assert exp in err.label
    else:
        raise AssertionError("expected SkodaOfficialKeyRejected")


# -- redaction: the key never reaches the label / message -------------------

def test_label_and_message_never_carry_the_key() -> None:
    err = _raise_401(
        {"type": f"{_P}/api-key-expired"},
        {"X-API-Key-Expires-At": "2026-12-01T00:00:00Z"},
    )
    assert _KEY not in err.label
    assert _KEY not in str(err)
    assert _VIN not in err.label


# -- the failover caller surfaces the reason in probe_outcomes --------------

def test_failover_outcome_carries_the_reason() -> None:
    from custom_components.vag_connect.cariad.api.skoda import SkodaClient

    session = _Session({"key-a": (401, {}, {"type": f"{_P}/api-key-expired"})})
    c = SkodaClient(session, "u@t.invalid", "pw")  # type: ignore[arg-type]
    c._session = session  # type: ignore[assignment]
    c.probe_outcomes = {}  # type: ignore[attr-defined]
    c.arm_supplementary_official(keys_by_vin={_VIN: "key-a"})
    got = _run(c._official_read_rate_safe(_VIN))
    assert got is None
    outcome = c.probe_outcomes.get("skoda_official_read", "")  # type: ignore[attr-defined]
    assert "expired" in outcome
    assert "key-a" not in outcome  # the key never reaches diagnostics
