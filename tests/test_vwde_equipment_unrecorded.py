# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The vw.de equipment list is live on the state but never recorded.

The list is ~10.5 KB on the ID.3 reference car and static; keeping it in the
recorder would ride every state write and approach Home Assistant's per-state
attribute cap. The full list stays available in the on-demand device
diagnostics download.
"""
from __future__ import annotations

import pytest


@pytest.mark.ha_required
def test_equipment_count_sensor_marks_equipment_unrecorded() -> None:
    from custom_components.vag_connect.sensor import VagEquipmentCountSensor

    assert VagEquipmentCountSensor._unrecorded_attributes == frozenset(
        {"equipment"}
    )
