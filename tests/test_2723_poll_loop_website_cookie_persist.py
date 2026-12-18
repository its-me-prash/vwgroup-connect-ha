# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2723 — the poll loop must persist the rotated website-authproxy cookies.

On a volkswagen.de-only (sole-mode website-authproxy) entry the session cookie
jar rotates whenever ``maybe_roll()`` refreshes it mid-poll. ``_async_update_data``
(the manual refresh) has persisted that rotated jar since v2.14.3 via
``_persist_website_cookies``, but ``_poll_loop`` only ever called
``_persist_supplementary_cookies``. So an entry that polled for hours without a
manual refresh kept replaying the setup-time cookies on the next restart, and
setup then failed with "invalid_credentials" even though a live session had
existed moments earlier (reported by the #2723 filer; the fix is the twin of the
v2.25.0 supplementary-cookie-persist change #966/#632).

The persist method itself is strictly guarded and already covered elsewhere; the
gap this fix closes is that the poll loop now *calls* it, next to the
supplementary persist, exactly as the manual refresh does. These guard tests pin
that call in place.
"""
from __future__ import annotations

import inspect

from custom_components.vag_connect.coordinator import VagConnectCoordinator


def test_poll_loop_persists_the_website_cookies() -> None:
    src = inspect.getsource(VagConnectCoordinator._poll_loop)
    assert "_persist_website_cookies(" in src, (
        "#2723: _poll_loop must persist the rotated website-authproxy cookies, "
        "not only the supplementary ones — otherwise a vw.de-only entry replays "
        "the stale setup-time jar on restart"
    )
    # the supplementary persist must stay too — this fix adds, never replaces
    assert "_persist_supplementary_cookies(" in src


def test_manual_refresh_still_persists_both() -> None:
    # Positive control: the manual-refresh path is the known-good reference that
    # persists BOTH jars, so it proves the source search above actually detects
    # the calls (not a vacuous pass).
    src = inspect.getsource(VagConnectCoordinator._async_update_data)
    assert "_persist_website_cookies(" in src
    assert "_persist_supplementary_cookies(" in src
