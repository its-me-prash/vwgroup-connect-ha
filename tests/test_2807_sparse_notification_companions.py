# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2807 (Vehicle Data Scout) — a sparse driver-notification array left the
present-flag companions of higher indices unconsumed, so the Scout re-filed
them on every poll of 5.16.0.

#1816 made the consumption loop read ``is_active_notification`` /
``is_filtered_notification`` for each counted notification. It walked indices
0..49 but broke at the first index whose ``notification_id`` / ``timestamp`` /
``is_history_notification`` were all absent. The continuous export is sparse: a
car carried a full notification at [0] and present-flag-only companions at [3]
and [6] (no id, no timestamp). The loop broke at [1] and never consumed the
companions at [3]/[6], which stayed in ``raw_unmapped_fields`` and the Scout
re-filed them (#2807, #2810, #2811, #2817, #2819, #2824 — all on 5.16.0).

Pinned here: the companions of a sparse higher index are consumed, and only an
index that carries a real notification (id / timestamp / history) is counted.
"""
from custom_components.vag_connect.cariad.auth._eu_data_act import (
    map_dataset_to_vehicle_data,
)
from custom_components.vag_connect.cariad.models import VehicleData


def _map(fields: dict[str, str]) -> VehicleData:
    return map_dataset_to_vehicle_data(dict(fields), VehicleData(vin="X"))


def test_sparse_notification_companions_are_consumed() -> None:
    d = _map(
        {
            "aggregated_driver_notifications.[0].notification_id": "42",
            "aggregated_driver_notifications.[0].timestamp": "2026-12-07T16:36:17Z",
            "aggregated_driver_notifications.[0].is_history_notification": "true",
            "aggregated_driver_notifications.[0].is_active_notification": "true",
            "aggregated_driver_notifications.[0].is_filtered_notification": "true",
            # a gap at [1] and [2], then companion-only entries at [3] and [6]
            "aggregated_driver_notifications.[3].is_active_notification": "true",
            "aggregated_driver_notifications.[3].is_filtered_notification": "false",
            "aggregated_driver_notifications.[6].is_active_notification": "true",
        }
    )
    for key in (
        "aggregated_driver_notifications.[3].is_active_notification",
        "aggregated_driver_notifications.[3].is_filtered_notification",
        "aggregated_driver_notifications.[6].is_active_notification",
    ):
        assert key not in d.raw_unmapped_fields
    # only [0] carries a real notification; companion-only entries are not counted
    assert d.notifications_count == 1


def test_a_contiguous_array_still_counts_every_notification() -> None:
    d = _map(
        {
            "aggregated_driver_notifications.[0].notification_id": "1",
            "aggregated_driver_notifications.[0].timestamp": "2026-12-07T16:36:17Z",
            "aggregated_driver_notifications.[1].notification_id": "2",
            "aggregated_driver_notifications.[1].timestamp": "2026-12-06T10:00:00Z",
            "aggregated_driver_notifications.[2].notification_id": "3",
            "aggregated_driver_notifications.[2].timestamp": "2026-12-05T09:00:00Z",
        }
    )
    assert d.notifications_count == 3
