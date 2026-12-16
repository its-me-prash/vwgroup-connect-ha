# SPDX-License-Identifier: AGPL-3.0-or-later
"""#1816 — consume the residual present-flags and unit companion of the
already-mapped 2026-12-15 array families so the Vehicle Data Scout stops
re-filing them after the dialect switch.

#2434 and the #2435 sensors mapped the bulk of the array dialect, but a
measured residual stayed Scout-visible on every poll: the per-slot ``is_set``
present-flag on ``doors``/``windows``, the two ``is_active``/``is_filtered``
companions of each counted driver notification, and the ``due_in_time.unit``
companion of a service item. All are metadata on containers already mapped, so
they feed no entity — they are consumed here purely to quiet the Scout.

Grounding the whole 2026-12-15 scout flood (60+ reports, their full diagnostics
exports, not the truncated issue bodies) turned up three more residual metadata
companions of already-mapped containers: ``due_in_time.restriction_reason``
(#2464/#2470/#2484), ``windows.[*].percent_open`` (#2487) and the primary
cruising-range estimate's ``is_set`` present-flag (#2457/#2486/#2512). They are
consumed here too, by the same metadata rule.

NOT consumed (deliberately): the ownerless ``open`` leaf (no-suppression policy
for an unidentified real field, see test_4712), the per-timer ``timer_uuid``
(a real field name still tracked under #1816), and an off-grid ``minimum_soc``
value such as #2515's ``25`` — a named-family value off the documented 10-step
grid stays in raw_unmapped as a genuine discovery (see
test_2435_indexed_profile_soc).
"""
from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData


def _map(fields: dict[str, str]) -> VehicleData:
    return map_dataset_to_vehicle_data(dict(fields), VehicleData(vin="X"))


def test_door_and_window_present_flags_are_consumed() -> None:
    d = _map(
        {
            "doors.[0].open": "false",
            "doors.[0].is_set": "true",
            "windows.[0].open": "false",
            "windows.[0].is_set": "true",
        }
    )
    assert "doors.[0].is_set" not in d.raw_unmapped_fields
    assert "windows.[0].is_set" not in d.raw_unmapped_fields
    # the real observation still lands — consuming the flag changed nothing else
    assert d.doors_individual


def test_notification_present_flags_are_consumed() -> None:
    d = _map(
        {
            "aggregated_driver_notifications.[0].notification_id": "42",
            "aggregated_driver_notifications.[0].timestamp": "2026-12-07T16:36:17Z",
            "aggregated_driver_notifications.[0].is_history_notification": "true",
            "aggregated_driver_notifications.[0].is_active_notification": "true",
            "aggregated_driver_notifications.[0].is_filtered_notification": "true",
        }
    )
    for leaf in (
        "is_active_notification",
        "is_filtered_notification",
        "notification_id",
        "timestamp",
        "is_history_notification",
    ):
        assert f"aggregated_driver_notifications.[0].{leaf}" not in d.raw_unmapped_fields
    assert d.notifications_count == 1


def test_service_due_in_time_unit_companion_is_consumed() -> None:
    d = _map(
        {
            "service_maintenances.[0].due_in_time.current_value": "675",
            "service_maintenances.[0].due_in_time.unit": "UNIT_DISTANCE_KM",
        }
    )
    assert "service_maintenances.[0].due_in_time.unit" not in d.raw_unmapped_fields
    assert d.service_due_in_days == 675


def test_service_restriction_reason_companion_is_consumed() -> None:
    # #2464/#2470/#2484: the restriction-reason companion of due_in_time, beside
    # the already-mapped service item, same metadata treatment as .unit.
    d = _map(
        {
            "service_maintenances.[0].due_in_time.current_value": "675",
            "service_maintenances.[0].due_in_time.restriction_reason": "RESTRICTION_REASON_NOT_CALCULATED",
        }
    )
    assert (
        "service_maintenances.[0].due_in_time.restriction_reason"
        not in d.raw_unmapped_fields
    )
    assert d.service_due_in_days == 675


def test_window_percent_open_companion_is_consumed() -> None:
    # #2487: the open-percentage companion of an already-mapped window slot.
    d = _map(
        {
            "windows.[0].open": "false",
            "windows.[0].percent_open": "3",
        }
    )
    assert "windows.[0].percent_open" not in d.raw_unmapped_fields


def test_primary_range_is_set_companion_is_consumed() -> None:
    # #2457/#2486/#2512: the primary cruising-range estimate is an already-mapped
    # range source with a .state companion; its .is_set present-flag is metadata.
    d = _map({"estimatedcruisingrangeprimary.is_set": "true"})
    assert "estimatedcruisingrangeprimary.is_set" not in d.raw_unmapped_fields


def test_off_grid_minimum_soc_stays_visible() -> None:
    # #2515: a minimum_soc off the documented 10-step grid (25) is a named-family
    # value kept in raw_unmapped as a discovery, not consumed by the catch-all.
    key = "profile_state_report.profiles.[0].minimum_soc"
    d = _map({key: "25", "some_new_field": "keeps the discovery surface non-empty"})
    assert key in d.raw_unmapped_fields


def test_open_and_timer_uuid_stay_visible() -> None:
    # open: no-suppression policy (unidentified real field). timer_uuid: a named
    # field still tracked under #1816, deliberately not swept by the catch-all.
    timer_uuid = "profile_state_report.profiles.[0].timers.[0].timer_uuid"
    d = _map(
        {
            "open": "true",
            timer_uuid: "eb3e0939-557a-5461-8372-88a39e335f2e",
            "some_new_field": "keeps the discovery surface non-empty",
        }
    )
    assert "open" in d.raw_unmapped_fields
    assert timer_uuid in d.raw_unmapped_fields
