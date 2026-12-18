# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2387 — MyŠkoda active ventilation must not read "unknown" after a cycle.

A MyŠkoda Octavia owner reported that remote active ventilation starts fine, but
once the cycle ends the status sensor and the switch report ``unknown`` instead
of a definite off. Cause: ``_parse_vehicle`` set ``active_ventilation_state``
only from the dedicated ``activeVentilation`` block, which drops out when nothing
is airing — so the field fell back to ``None`` (switch ``is_on`` → None → HA
"unknown").

The always-present ``airConditioning.state`` still reports the airing phase, so
the parser now derives the state from it when the dedicated block is silent. A
genuinely UNKNOWN or absent climate state is left ``None`` on purpose — the report
explicitly asks to keep the unknown-vs-confirmed-off distinction, not to fake an
off. The remaining-time countdown is never fabricated: it rides only
``durationInSeconds``, whose presence on this channel is unconfirmed.
"""
from __future__ import annotations

import logging

from custom_components.vag_connect.cariad.api.skoda_official import SkodaOfficialClient

_LOG = "custom_components.vag_connect.cariad.api.skoda_official"

VIN = "TMBJJ7NX1M0000002"


def _parse(v: dict) -> object:
    return SkodaOfficialClient._parse_vehicle(VIN, v)


def test_dedicated_block_still_wins() -> None:
    d = _parse({
        "activeVentilation": {"state": "ventilation", "durationInSeconds": 180},
        "airConditioning": {"state": "OFF"},
    })
    assert d.active_ventilation_state == "ventilation"
    assert d.active_ventilation_remaining_time_min == 3


def test_off_is_confirmed_from_ac_state_when_block_drops() -> None:
    # After the cycle the activeVentilation block is gone; AC state reports OFF.
    d = _parse({"airConditioning": {"state": "OFF"}})
    assert d.active_ventilation_state == "off"


def test_ventilation_derived_from_ac_state() -> None:
    d = _parse({"airConditioning": {"state": "VENTILATION"}})
    assert d.active_ventilation_state == "ventilation"


def test_climate_active_means_ventilation_off() -> None:
    for st in ("COOLING", "HEATING", "HEATING_AUXILIARY", "COMPLETED"):
        d = _parse({"airConditioning": {"state": st}})
        assert d.active_ventilation_state == "off", st


def test_unknown_ac_state_stays_unknown() -> None:
    # The report asks NOT to assume off when the data is genuinely missing.
    d = _parse({"airConditioning": {"state": "UNKNOWN"}})
    assert d.active_ventilation_state is None


def test_no_climate_block_stays_unknown() -> None:
    d = _parse({"charging": {"status": {"state": "READY_FOR_CHARGING"}}})
    assert d.active_ventilation_state is None


def test_remaining_time_is_not_fabricated() -> None:
    # No durationInSeconds anywhere → remaining stays None, even when we can
    # still derive that ventilation is running from the AC state.
    d = _parse({"airConditioning": {"state": "VENTILATION"}})
    assert d.active_ventilation_state == "ventilation"
    assert d.active_ventilation_remaining_time_min is None


def test_fallthrough_logs_the_raw_ac_state(caplog) -> None:
    # #2387 follow-up — when neither the dedicated block nor a mapped AC state
    # resolves, the state is deliberately left None; log the raw AC state so a
    # debug capture shows WHAT the backend sent at the moment the entity goes
    # unknown (OFF, COMPLETED, an off-grid value, or nothing).
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        d = _parse({"airConditioning": {"state": "SOMETHING_ODD"}})
    assert d.active_ventilation_state is None
    assert "#2387" in caplog.text
    assert "SOMETHING_ODD" in caplog.text


def test_no_fallthrough_log_when_state_resolves(caplog) -> None:
    # A cleanly mapped state must NOT emit the diagnostic (it only fires on the
    # unknown fall-through), so the log stays signal, not noise.
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        d = _parse({"airConditioning": {"state": "OFF"}})
    assert d.active_ventilation_state == "off"
    assert "#2387" not in caplog.text
