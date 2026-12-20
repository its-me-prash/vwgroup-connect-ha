# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#1972 and #2341 — two unmappable-for-now portal fields stop nagging but stay visible.

#1972 (@RWSF74): ``eu_data_act.capacity_measurement_data`` is the portal's
fuel-tank percentage; the only reporter is a battery-electric e-tron S where it
reads ``1``, meaningless on a car with no tank, and no combustion/PHEV report has
arrived to validate it as a fuel sensor. #2341 (@AustrixDev): the plain
``battery_level`` pair (value ``c1d683ea``, state ``e5576502`` / ``fd29e293``) on
an ID.7 is distinct from the mapped traction SoC ``battery_level_HV`` and from the
mapped 12V/aux battery, absent from the dictionary, and the reporter never sent
the app comparison that would identify it.

Both are REPAIR-skipped so they stop raising the user-facing Scout repair, but
NOT data-suppressed: they stay in ``raw_unmapped_fields`` and each issue stays
open as the mapping question. Same shape as ``jobStatus`` (test_1831).
"""
from __future__ import annotations

import pytest

from custom_components.vag_connect.cariad import _reporter_pipeline as rp
from custom_components.vag_connect.cariad._unexpected_keys import UnexpectedField


def _f(path: str, sample: str = "") -> UnexpectedField:
    return UnexpectedField(
        path=path,
        sample_masked=sample,
        endpoint="eu_data_act",
        first_seen_at="2026-10-20T12:00:00+00:00",
    )


# ── the fields stop nagging ────────────────────────────────────────────────
def test_1972_capacity_measurement_data_does_not_raise_the_repair() -> None:
    assert rp._is_scout_repair_skipped(_f("eu_data_act.capacity_measurement_data", "1")) is True


@pytest.mark.parametrize(("path", "sample"), [
    ("eu_data_act.battery_level.value", "43 (uuid c1d683ea)"),
    ("eu_data_act.battery_level.state", "VALID (uuid e5576502, fd29e293)"),
])
def test_2341_battery_level_pair_does_not_raise_the_repair(path: str, sample: str) -> None:
    # Keyed by UUID, because the leaf (``value`` / ``state``) is generic and
    # shared by many fields — a leaf match would silence them all.
    assert rp._is_scout_repair_skipped(_f(path, sample)) is True


# ── and is not data-suppressed (b14: never hide Scout/raw fields) ───────────
def test_1972_capacity_measurement_data_is_not_data_suppressed() -> None:
    # Repair-skip only: the field must NOT be in the envelope-noise set, which
    # would drop it from raw_unmapped_fields entirely (that is the data
    # suppression b14 forbids). The #2341 pair needs no such check — it is
    # repair-skipped by UUID, and the repair-skip path gates only the user-facing
    # card, never raw_unmapped_fields. (Its generic ``value`` / ``state`` leaves
    # ARE envelope-noise in their bare form, but the Scout keeps the
    # container-qualified ``battery_level.value`` path per #2204, which is why it
    # surfaced at all.)
    from custom_components.vag_connect.cariad.auth import _eu_data_act as eda

    noise = {leaf.lower() for leaf in eda._ENVELOPE_NOISE_LEAVES}
    assert "capacity_measurement_data" not in noise, (
        "capacity_measurement_data is in the envelope-noise set — that is data "
        "suppression, which the Scout policy (b14) forbids; repair-skip only"
    )


# ── and the skip does not over-reach ───────────────────────────────────────
def test_a_generic_value_leaf_on_an_unrelated_uuid_still_raises() -> None:
    # The battery_level skip is by its OWN UUIDs; a different field's value leaf
    # carrying an unrelated UUID must keep raising, or the skip would silence the
    # whole portal.
    assert rp._is_scout_repair_skipped(_f("eu_data_act.something.value", "9 (uuid deadbeef)")) is False


def test_a_normal_mapped_field_still_raises() -> None:
    assert rp._is_scout_repair_skipped(_f("eu_data_act.mileage", "12345")) is False
