# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2877 (@realResi) — clearing the S-PIN field removes the stored S-PIN.

A ``default=<stored>`` on the S-PIN selector made the value sticky: HA re-applies
a ``vol.Optional`` default whenever the field comes back empty, so the stored
S-PIN could never be cleared from Reconfigure or the Options — it reappeared on
the next save. ``description={"suggested_value": …}`` only pre-fills the field,
so a cleared field validates to empty and the save (plus the options->data fold)
then removes it. The per-VIN override was already fixed this way (test_v2222);
this covers the shared S-PIN.
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from custom_components.vag_connect.config_flow import (
    VagConnectOptionsFlow,
    _credentials_schema,
)
from custom_components.vag_connect.const import (
    CONF_BRAND,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_SPIN,
    CONF_USERNAME,
    DEFAULT_SCAN_INTERVAL,
)


def test_credentials_schema_does_not_reinsert_a_stored_spin() -> None:
    # Reconfigure builds its form with _credentials_schema(spin=<stored>). An
    # empty submit (the S-PIN field cleared, so the key is absent) must NOT come
    # back carrying the stored value.
    schema = _credentials_schema(brand="volkswagen", username="u@t.de", spin="1234")
    out = schema({CONF_BRAND: "volkswagen", CONF_USERNAME: "u@t.de", CONF_PASSWORD: "pw"})
    assert out.get(CONF_SPIN, "") == ""


def test_credentials_schema_keeps_an_explicitly_entered_spin() -> None:
    schema = _credentials_schema(brand="volkswagen", username="u@t.de", spin="1234")
    out = schema({
        CONF_BRAND: "volkswagen", CONF_USERNAME: "u@t.de",
        CONF_PASSWORD: "pw", CONF_SPIN: "5678",
    })
    assert out[CONF_SPIN] == "5678"


def _options_flow(entry_data: dict) -> VagConnectOptionsFlow:
    entry = MagicMock()
    entry.data = entry_data
    entry.options = {}
    entry.entry_id = "e1"
    flow = VagConnectOptionsFlow(entry)
    flow.hass = MagicMock()
    flow.init_data = {}
    return flow


def test_options_schema_does_not_reinsert_a_stored_spin() -> None:
    flow = _options_flow({CONF_BRAND: "volkswagen", CONF_SPIN: "1234"})
    result = asyncio.run(flow.async_step_init(None))
    schema = result["data_schema"]
    # Validate a submit that omits the (cleared) S-PIN field. The old default
    # re-inserted "1234"; suggested_value must leave it empty.
    out = schema({CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL})
    assert out.get(CONF_SPIN, "") == ""
