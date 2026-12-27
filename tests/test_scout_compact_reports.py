# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exercise Scout report size limits independently of brand adapters."""
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from custom_components.vag_connect.cariad import _reporter_pipeline as rp
from custom_components.vag_connect.cariad._unexpected_keys import UnexpectedField


def _findings(count: int) -> list[UnexpectedField]:
    return [
        UnexpectedField(f"battery.pack.field{i}", "<float>", "status", "2026-01-01T10:00:00Z")
        for i in range(count)
    ]


def _repair(findings: list[UnexpectedField], brand: str) -> str:
    with patch.object(rp.ir, "async_create_issue") as create:
        rp.ensure_unexpected_keys_issue(
            MagicMock(), entry_id="test", findings=iter(findings), brand=brand, model="Example",
        )
    url = create.call_args.kwargs["learn_more_url"]
    assert len(url) <= rp._GITHUB_URL_MAX
    params = parse_qs(urlsplit(url).query)
    assert params["labels"] == ["auto-scout"]
    return params["body"][0]


@pytest.mark.parametrize("brand", ["audi", "skoda", "porsche", "volkswagen", "seat", "cupra", "other"])
def test_only_large_reports_are_grouped(brand: str) -> None:
    small = _repair(_findings(1), brand)
    assert "| Path |" in small and "2026-01-01T10:00:00Z" in small
    assert "battery.pack.field0" in small

    body = _repair(_findings(70), brand)
    assert "truncated" not in body and "VINs masked" in body
    assert "[status]" in body and body.count("battery.pack: ") == 1
    assert all(f"field{i} <float>" in body for i in range(70))


@pytest.mark.parametrize("limit", ["_GITHUB_BODY_MAX", "_GITHUB_URL_MAX"])
def test_exact_limit_keeps_table_and_one_over_compacts(monkeypatch, limit: str) -> None:
    findings = _findings(5)
    body = rp.build_unexpected_keys_report(findings, brand="audi", model="Example")
    url = rp.github_issue_url(
        "[Vehicle Data Scout] 5 new field(s) on audi Example", body, labels=("auto-scout",),
    )
    size = len(body) if limit == "_GITHUB_BODY_MAX" else len(url)
    monkeypatch.setattr(rp, limit, size)
    assert "| Path |" in _repair(findings, "audi")
    monkeypatch.setattr(rp, limit, size - 1)
    assert "battery.pack: " in _repair(findings, "audi")


def test_encoded_length_alone_can_trigger_compaction() -> None:
    findings = [UnexpectedField(f"charge.key{i}", "°" * 25, "status", "2026-01-01") for i in range(30)]
    with patch.object(rp, "_GITHUB_URL_MAX", 100000):
        table = rp.build_unexpected_keys_report(findings, brand="seat")
    assert len(table) < rp._GITHUB_BODY_MAX and "| Path |" in table
    body = _repair(findings, "seat")
    assert "charge: " in body and "truncated" not in body and "key29" in body


def test_compact_keeps_endpoints_distinct_and_fences_samples() -> None:
    findings = _findings(60) + [
        UnexpectedField("battery.pack.field0", "masked", "history", ""),
        UnexpectedField("root", "first\n```\nlast", "history", ""),
    ]
    body = _repair(findings, "audi")
    assert "[history]\nbattery.pack: field0 masked\nroot first" in body
    assert body.count("```") == 2


def test_huge_report_still_uses_normal_truncation_guard() -> None:
    body = _repair(_findings(1000), "skoda")
    assert "battery.pack: " in body and "truncated" in body
