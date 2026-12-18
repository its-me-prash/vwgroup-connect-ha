# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Test-suite root config.

v1.24.1 (2026-05-08 audit): adds the repo root to ``sys.path`` so that
``import custom_components.vag_connect.*`` works without an editable
install. Also marks tests that need Home Assistant infrastructure as
``ha_required`` — they get skipped automatically if the ``homeassistant``
package isn't importable, so contributors can run pure-Python tests
locally with just ``pip install -r requirements-test.txt``.

CI installs ``homeassistant`` ad-hoc and runs the full matrix; locally
we keep the entry barrier low.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from hypothesis import settings as _hyp_settings

# Ensure the repo root is on sys.path so `custom_components.vag_connect`
# resolves without an editable install.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# The Hypothesis property tests (test_v1242_*) assert NEVER-raise
# invariants over hundreds of arbitrary-input examples. Hypothesis'
# default 200ms per-example deadline is wall-clock and trips
# intermittently under full-suite CPU load (slow CI, parallel runs) even
# though the helpers are fast — a classic deadline flake. Disable the
# deadline globally: it measures environment speed, not correctness. The
# invariants themselves remain fully exercised.
_hyp_settings.register_profile("vag", deadline=None)
_hyp_settings.load_profile("vag")

# Detect HA availability ONCE — used by the auto-skip hook below.
_HA_AVAILABLE = importlib.util.find_spec("homeassistant") is not None

# Determinism: a few legacy tests (e.g. test_v1242_porsche_vw_na_parity) do a
# module-level skip keyed on whether ``homeassistant`` is ALREADY in
# ``sys.modules`` rather than on whether it's importable. That makes them
# collection-order dependent: they run in the full suite (something imported HA
# first) but skip when run alone. Prime the import here when HA is installed so
# the skip decision is deterministic regardless of collection order.
if _HA_AVAILABLE and "homeassistant" not in sys.modules:
    import homeassistant  # noqa: F401


# #465 — the EU Data Act login now starts at the portal's brand-login servlet
# (``_portal_authorize_url``). These modules' stubs model the HTTP sequence AFTER
# the authorize URL is obtained, so they opt into ``force_servlet_fallback``
# centrally here (returning None reproduces the pre-migration self-built entry
# they were written against). The servlet entry itself is covered by
# test_465_portal_servlet_login_entry.py.
_SERVLET_FALLBACK_MODULES = (
    "test_1465_portal_terms_auto_accept",
    "test_1848_refused_sign_in_keeps_vwde",
    "test_1947_single_page_portal_signin",
    "test_2135_portal_host_move",
    "test_consent_callback_host_pin",
    "test_eu_data_act_marketing_consent_v2",
    "test_marketing_consent_skip",
    "test_v2120_eu_data_act_connector",
    "test_v2154_portal_login_classify",
    "test_v2155_portal_consent_accept",
)


def pytest_collection_modifyitems(config, items):  # noqa: ARG001
    """Auto-skip tests that need Home Assistant when HA isn't installed.

    Tests can opt-in to this gate by:
      1. Importing anything from ``homeassistant.*`` at module top-level
         (we detect via the import error during collection — pytest will
         already mark those as collection errors; this hook downgrades
         them to skips with a helpful message).
      2. Adding the ``@pytest.mark.ha_required`` marker manually.
    """
    # #465 — apply the servlet-fallback fixture to the modules listed above.
    # Append to ``fixturenames`` rather than adding a ``usefixtures`` marker: the
    # fixture closure is computed at collection time, BEFORE this hook, so a
    # marker added here would never run. Appending the name makes it run at setup.
    for item in items:
        if any(f"{name}.py" in item.nodeid for name in _SERVLET_FALLBACK_MODULES):
            if "force_servlet_fallback" not in item.fixturenames:
                item.fixturenames.append("force_servlet_fallback")

    if _HA_AVAILABLE:
        return
    skip_reason = (
        "homeassistant not installed locally — run via CI or "
        "`pip install homeassistant` for full coverage"
    )
    skip_marker = pytest.mark.skip(reason=skip_reason)
    for item in items:
        if "ha_required" in [m.name for m in item.iter_markers()]:
            item.add_marker(skip_marker)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "ha_required: test needs the homeassistant package installed",
    )


@pytest.fixture(autouse=True)
def _no_porsche_settle_delay(monkeypatch):
    """v4.7.8 (#1337) — the Porsche login sleeps 2.5 s after the password POST
    (reference-client settle delay). Never pay that in unit tests."""
    try:
        from custom_components.vag_connect.cariad.auth import porsche as _p
        monkeypatch.setattr(_p, "_POST_PASSWORD_SETTLE_S", 0, raising=False)
    except Exception:  # noqa: BLE001 — module import problems surface elsewhere
        pass


@pytest.fixture
def force_servlet_fallback(monkeypatch):
    """#465 — make the EU Data Act portal login skip its brand-login servlet and
    use the self-built authorize URL. Opt in per module with
    ``pytestmark = pytest.mark.usefixtures("force_servlet_fallback")`` when the
    module's stubs model the HTTP sequence AFTER the authorize URL is obtained:
    returning None reproduces the exact pre-migration entry those stubs were
    written for, so the classification/flow assertions are unchanged. The real
    servlet entry has its own coverage in test_465_portal_servlet_login_entry.py.
    """
    from unittest.mock import AsyncMock

    from custom_components.vag_connect.cariad.auth import _eu_data_act
    monkeypatch.setattr(
        _eu_data_act.EUDataActConnector,
        "_portal_authorize_url",
        AsyncMock(return_value=None),
    )
