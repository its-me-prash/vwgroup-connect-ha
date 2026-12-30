# SPDX-License-Identifier: AGPL-3.0-or-later
"""The door lock on VW app 4.12.3: the Vehicle sheet's slider and the S-PIN page.

Mapped on an ID.7 with the app in English. The slider has neither a label nor an id, so it is
found by its shape. Another language or layout finds nothing, and nothing is dragged.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .screen import UiNode

_STATES = {"Locked": True, "Unlocked": False}
_VEHICLE_ROW_RE = re.compile(r"^Vehicle\. (Locked|Unlocked)\b")
SPIN_RE = re.compile(r"[0-9]{4}")


@dataclass(frozen=True)
class DoorSlider:
    """The Vehicle sheet's slider: what it shows, and the drag that changes it."""

    locked: bool
    start: tuple[int, int]
    end: tuple[int, int]


def find_vehicle_row(nodes: list[UiNode]) -> UiNode | None:
    """The overview's "Vehicle. Locked. Open details" row."""
    rows = [n for n in nodes if _VEHICLE_ROW_RE.match(n.content_desc)]
    return rows[0] if len(rows) == 1 and rows[0].tap_point is not None else None


def doors_locked_on(nodes: list[UiNode]) -> bool | None:
    """The door state on the overview or the Vehicle sheet; None on any other screen."""
    row = find_vehicle_row(nodes)
    if row is not None:
        match = _VEHICLE_ROW_RE.match(row.content_desc)
        return _STATES[match.group(1)] if match else None
    texts = [n.text for n in nodes if n.text]
    on_sheet = "Vehicle" in texts and any(
        n.resource_id.endswith("design_bottom_sheet") for n in nodes
    )
    states = [_STATES[t] for t in texts if t in _STATES]
    return states[0] if on_sheet and len(states) == 1 else None


def find_door_slider(nodes: list[UiNode]) -> DoorSlider | None:
    """The slider by its shape: one tall unlabelled box with one box inside it.

    The handle sits at the top when locked and at the bottom when unlocked. A position that
    contradicts the sheet's text means this is not the mapped layout, so nothing is dragged.
    """
    locked = doors_locked_on(nodes)
    if locked is None or find_vehicle_row(nodes) is not None:
        return None
    boxes = [
        n.bounds for n in nodes
        if n.bounds is not None and n.clazz == "android.view.View"
        and not (n.clickable or n.text or n.content_desc or n.resource_id)
    ]
    tracks = [b for b in boxes if b[3] - b[1] > 2 * (b[2] - b[0]) > 0]
    if len(tracks) != 1:
        return None
    left, top, right, bottom = tracks[0]
    handles = [
        b for b in boxes
        if b != tracks[0] and left <= b[0] < b[2] <= right and top <= b[1] < b[3] <= bottom
    ]
    if len(handles) != 1:
        return None
    x, y = (left + right) // 2, (handles[0][1] + handles[0][3]) // 2
    if (y < (top + bottom) / 2) is not locked:
        return None
    return DoorSlider(locked=locked, start=(x, y), end=(x, top + bottom - y))


def has_entry_field(nodes: list[UiNode]) -> bool:
    return any(n.clazz.endswith("EditText") for n in nodes)


def spin_page_locks(nodes: list[UiNode]) -> bool | None:
    """True on the S-PIN page for locking, False for unlocking, None elsewhere."""
    if not has_entry_field(nodes) or not any(n.text == "Enter S-PIN" for n in nodes):
        return None
    locks = any(n.text.startswith("Before locking") for n in nodes)
    unlocks = any(n.text.startswith("Before unlocking") for n in nodes)
    return locks if locks is not unlocks else None
