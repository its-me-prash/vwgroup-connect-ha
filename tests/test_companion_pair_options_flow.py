# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#968 companion pairing — options-flow step (task 2).

The add-on's own options only take effect on a restart, so pairing through the
Supervisor means a restart each time. This options step forwards the six-digit
code (and, when the add-on knows more than one phone, the pairing IPv4:port)
straight to the running add-on's /pair. The code and address are validated
locally, sent once, and NEVER written to the entry's options or logged.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.vag_connect import const
from custom_components.vag_connect.config_flow import (
    VagConnectOptionsFlow,
    _valid_ipv4_port,
)
from custom_components.vag_connect.companion.transport import CompanionTransportError


def _addon_entry(**overrides: Any) -> MagicMock:
    entry = MagicMock()
    entry.data = {
        const.CONF_STRATEGY: const.STRATEGY_COMPANION_ADB,
        const.CONF_COMPANION_USE_ADDON: True,
        const.CONF_ADB_HOST: "1.2.3.4",
        const.CONF_ADB_PORT: 8129,
        const.CONF_COMPANION_ADDON_TOKEN: "tok",
        **overrides,
    }
    entry.options = {}
    return entry


def _flow(entry: MagicMock) -> VagConnectOptionsFlow:
    flow = VagConnectOptionsFlow(entry)
    flow.hass = MagicMock()
    flow._forms: list[dict[str, Any]] = []
    flow._entries: list[dict[str, Any]] = []

    def _show_form(**kw: Any) -> dict[str, Any]:
        flow._forms.append(kw)
        return {"type": "form", **kw}

    def _create_entry(**kw: Any) -> dict[str, Any]:
        flow._entries.append(kw)
        return {"type": "create_entry", **kw}

    flow.async_show_form = _show_form  # type: ignore[method-assign]
    flow.async_create_entry = _create_entry  # type: ignore[method-assign]
    return flow


def _run(coro: Any) -> Any:
    return asyncio.new_event_loop().run_until_complete(coro)


def _patch_transport(
    monkeypatch: pytest.MonkeyPatch, *, raises: Exception | None = None
) -> dict[str, Any]:
    """Replace AddOnAdbTransport (lazily imported in the step) with a recorder."""
    rec: dict[str, Any] = {"closed": False}

    class _Fake:
        def __init__(self, host: str, port: int, token: str = "") -> None:
            rec["init"] = (host, port, token)

        async def pair(self, code: str, address: str = "") -> None:
            rec["pair"] = (code, address)
            if raises is not None:
                raise raises

        async def close(self) -> None:
            rec["closed"] = True

    monkeypatch.setattr(
        "custom_components.vag_connect.companion.addon_transport.AddOnAdbTransport",
        _Fake,
    )
    return rec


# ── the IPv4:port validator ───────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("192.168.1.9:37215", True),
        ("10.0.0.4:5555", True),
        ("1.2.3.4", False),            # no port
        ("1.2.3.4:", False),          # empty port
        (":5555", False),             # no host
        ("999.1.1.1:5", False),       # not an IPv4 address
        ("1.2.3.4:70000", False),     # port out of range
        ("1.2.3.4:0", False),         # port 0
        ("host.local:5555", False),   # not numeric IPv4
    ],
)
def test_valid_ipv4_port(value: str, ok: bool) -> None:
    assert _valid_ipv4_port(value) is ok


# ── the gate: only an add-on companion entry offers pairing ───────────────────

def test_gate_true_for_addon_companion_entry() -> None:
    assert _flow(_addon_entry())._companion_addon_entry() is True


def test_gate_false_for_companion_without_addon() -> None:
    assert _flow(_addon_entry(**{const.CONF_COMPANION_USE_ADDON: False}))._companion_addon_entry() is False


def test_gate_false_for_non_companion_entry() -> None:
    entry = MagicMock()
    entry.data = {}
    entry.options = {}
    assert _flow(entry)._companion_addon_entry() is False


# ── the step validates locally before it ever touches the add-on ─────────────

def test_step_rejects_non_six_digit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _patch_transport(monkeypatch)
    flow = _flow(_addon_entry())
    res = _run(flow.async_step_companion_pair({"pairing_code": "12ab", "pairing_address": ""}))
    assert res["type"] == "form"
    assert flow._forms[-1]["errors"] == {"pairing_code": "companion_pair_code_invalid"}
    assert "pair" not in rec  # the add-on was never contacted


def test_step_rejects_bad_address(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _patch_transport(monkeypatch)
    flow = _flow(_addon_entry())
    res = _run(
        flow.async_step_companion_pair(
            {"pairing_code": "123456", "pairing_address": "not-an-ip"}
        )
    )
    assert res["type"] == "form"
    assert flow._forms[-1]["errors"] == {"pairing_address": "companion_pair_address_invalid"}
    assert "pair" not in rec


def test_step_initial_form_has_no_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transport(monkeypatch)
    flow = _flow(_addon_entry())
    res = _run(flow.async_step_companion_pair(None))
    assert res["type"] == "form"
    assert flow._forms[-1]["step_id"] == "companion_pair"
    assert not flow._forms[-1].get("errors")


# ── success: the add-on is called, settings persist, the code never does ──────

def test_step_success_forwards_to_addon_and_persists_only_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = _patch_transport(monkeypatch)
    flow = _flow(_addon_entry())
    flow._ocp_pending_options = {"scan_interval": 10}
    res = _run(
        flow.async_step_companion_pair(
            {"pairing_code": "123456", "pairing_address": "192.168.1.9:37215"}
        )
    )
    # built from the entry's own add-on address/token
    assert rec["init"] == ("1.2.3.4", 8129, "tok")
    assert rec["pair"] == ("123456", "192.168.1.9:37215")
    assert rec["closed"] is True
    # the entry is saved with ONLY the settings that were in flight
    assert res["type"] == "create_entry"
    assert flow._entries[-1]["data"] == {"scan_interval": 10}
    # the pairing code and address are nowhere in what got stored
    stored = repr(flow._entries[-1]["data"])
    assert "123456" not in stored and "192.168.1.9" not in stored


def test_step_success_without_address_sends_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _patch_transport(monkeypatch)
    flow = _flow(_addon_entry())
    _run(flow.async_step_companion_pair({"pairing_code": "123456"}))
    assert rec["pair"] == ("123456", "")


# ── failure: a transport error becomes a form error, nothing is stored ────────

def test_step_pair_error_reshows_form_without_storing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = _patch_transport(
        monkeypatch, raises=CompanionTransportError("the add-on refused")
    )
    flow = _flow(_addon_entry())
    res = _run(flow.async_step_companion_pair({"pairing_code": "123456"}))
    assert res["type"] == "form"
    assert flow._forms[-1]["errors"] == {"base": "companion_pair_failed"}
    assert flow._entries == []          # nothing persisted
    assert rec["pair"] == ("123456", "")  # it WAS attempted
    assert rec["closed"] is True          # and the transport was closed


# ── the code and address never reach the log, success or failure ─────────────

def test_step_secrets_never_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _patch_transport(monkeypatch, raises=CompanionTransportError("boom 10.9.8.7:40125"))
    flow = _flow(_addon_entry())
    _run(
        flow.async_step_companion_pair(
            {"pairing_code": "654321", "pairing_address": "192.168.1.9:37215"}
        )
    )
    blob = caplog.text
    for secret in ("654321", "192.168.1.9", "37215", "10.9.8.7", "40125"):
        assert secret not in blob
