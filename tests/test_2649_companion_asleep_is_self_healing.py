# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2649 — a companion (ADB phone) read failure must NOT be error-reported.

#2649 was an auto-filed Error Reporter issue on skoda whose single error was a
``CompanionTransportError`` from ``transport.dump_ui``: ``uiautomator`` returned
no screen dump twice (the phone asleep, the app backgrounded, the screen
secured, the UI never idle, or Android killing the dump process — "Killed").
The companion channel is opt-in, best-effort, and already backs off 30 min up to
six hours on such a failure, so it self-heals; escalating it to the public Error
Reporter is noise, not a bug. ``_is_selfhealing_poll_error`` now catches the
whole ``CompanionTransportError`` class — while a defect in our own code (its own
exception type) and a bare ``RuntimeError`` (its base) are still reported.
"""
from __future__ import annotations

from custom_components.vag_connect.companion.transport import CompanionTransportError
from custom_components.vag_connect.coordinator import _is_selfhealing_poll_error


def test_2649_uiautomator_no_dump_is_self_healing() -> None:
    # the exact #2649 message, verbatim shape from transport.dump_ui
    err = CompanionTransportError(
        "uiautomator returned no screen dump twice; the phone may be asleep, the "
        "app may not be in the foreground, the screen may be secured, or the UI "
        "never went idle — an animation or a toast is enough (uiautomator said: "
        "Killed)"
    )
    assert _is_selfhealing_poll_error(err) is True


def test_2649_the_whole_companion_class_self_heals() -> None:
    # not just the no-dump message: any companion transport failure is the user's
    # phone/ADB environment on an opt-in best-effort channel, not our defect.
    for msg in ("not connected", "adb: device offline", "shell command timed out"):
        assert _is_selfhealing_poll_error(CompanionTransportError(msg)) is True, msg


def test_2649_a_defect_in_our_code_is_still_reported() -> None:
    # the exclusion is by exception CLASS. A real bug in the companion parser
    # raises its own type and must still reach the reporter — otherwise this fix
    # would silence the whole channel, not just its expected phone states.
    assert _is_selfhealing_poll_error(ValueError("bad screen parse")) is False
    assert _is_selfhealing_poll_error(KeyError("missing node")) is False
    assert _is_selfhealing_poll_error(TypeError("nodes got a str")) is False
    assert _is_selfhealing_poll_error(AttributeError("no attribute 'text'")) is False


def test_2649_a_bare_runtimeerror_is_not_blanket_suppressed() -> None:
    # CompanionTransportError subclasses RuntimeError, but a bare RuntimeError
    # reaching the poll handler is not the same thing — it could be any other
    # failure that IS worth reporting. The guard tests the specific class, not
    # its base, so the base is NOT swallowed.
    assert _is_selfhealing_poll_error(RuntimeError("something else broke")) is False
