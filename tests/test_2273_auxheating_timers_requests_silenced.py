# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2273 (neuweddemer, Audi A6 40 TDI) — the request-queue counter on the
auxiliary-heating TIMERS status, the sibling of #1154's entry."""
from __future__ import annotations

from custom_components.vag_connect.cariad._unexpected_keys import detect_unexpected


def test_timers_requests_is_not_flagged() -> None:
    payload = {"climatisationTimers": {"auxiliaryHeatingTimersStatus": {"requests": [{}]}}}
    assert [f.path for f in detect_unexpected("audi", "selectivestatus", payload)] == []


def test_a_genuinely_unknown_sibling_is_still_flagged() -> None:
    payload = {"climatisationTimers": {"auxiliaryHeatingTimersStatus": {"somethingBrandNew": 1}}}
    flagged = [f.path for f in detect_unexpected("audi", "selectivestatus", payload)]
    assert any("somethingBrandNew" in p for p in flagged)
