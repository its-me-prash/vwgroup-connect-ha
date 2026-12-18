# EU Data Act continuous export — the 2026-12-15 array dialect

_Research note. No VIN, user id, cookies or live telemetry values are included.
Source: a continuous export downloaded 2026-12-15 (single-car, WCAR/MEB)._

## What changed

The continuous export switched several datasets from flat field names to
array-shaped rows:

| Old flat dialect | 2026-12-15 array dialect |
|---|---|
| `open_state_front_left_door`, `locked_state_*` | `doors.[0..3].open/locked/safe/state/position` |
| `state_front_left_door_window_lifter`, `position_*` | `windows.[0..3].open/position/state` |
| `plugStatusItem.plugConnectionState`, `plug_lock_state` | `plug_states.[0].plug_connection_state/lock_state/flap_lock_state/infrastructure_state/plug_position` |
| `maintenance_interval__time_until_inspection` | `service_maintenances.[n].due_in_time.current_value` |
| `cruising_range_primary_engine` | `battery_state_report.cruising_ranges.[0].range/engine_type/unit` |
| `envelope[].report.timers` | `timers.[n].timer_id/activation_state` |
| — | `aggregated_driver_notifications.[n].notification_id/timestamp/is_history_notification` |
| — | `setup_speed_limits.[n].driving_mode_type/speed_limit.*` |
| — | `setup_speed_thresholds.[n].speed_threshold_index/speed_threshold.*` |
| — | top-level `open` |

The export carries 267 rows (vs 156 on 2026-12-11). The Scout reported 113 new
paths, which collapse to 29 unique field names; the rest are new array indices
(10 notifications, 10 speed thresholds, 4 doors/windows).

The V6.0 data dictionary (2026-07-24) does **not** document these fields. They
are recorded here as *observed 2026-12-15*, not as official specification.

**Update 2026-12-18:** VW Group Datahub has since published an official
machine-readable catalog for the continuous export — `catalogVersion` 2.0.0,
1569 UUID-keyed data points, source CSV
`Data_Dictionary_Continous_Data_Export_17thDec2026.csv` — in its public
`VWGroupDatahubOrg/EUDA` repository
(`vehicle-data-catalog/continuous/Continuous_Vehicle_Data_Catalog.json`,
verified at the raw URL on 2026-12-18). It is now the authoritative source for
these field UUIDs; 529 of the 1569 points carry
`availability: Single-User Vehicle Only`, the v2.0.0 class. Re-grounding the
observed-2026-12-15 fields and the existing `_MAPPED_UUIDS` aliases against this
catalog is tracked as follow-up work; the mapping shipped in 5.15.0 is unchanged.

## Mapping decisions

- **Doors/windows**: `[0]` is front-left (the reference car omits `position`
  there), then front-right, rear-left, rear-right. `position` is used for the
  slot when present. A missing `open` leaves the slot **unknown** — never
  `False`.
- **Plug**: `plug_connection_state` fills `plug_connected`/`plug_state`;
  `lock_state` fills `plug_lock_state`. The indexed flap-lock, infrastructure
  and position observations (#2435) are reported separately without guessing
  primary/secondary port numbering; invalid or contested values remain unmapped.
- **Service**: `due_in_time.current_value` fills `service_due_in_days` only when
  the old dialect did not. The two items are filled unevenly; `service_type` is
  consumed but not guessed onto a slot.
- **Range**: `cruising_ranges.[0]` is a fallback only: KM unit, electric engine
  → `electric_range_km`; a missing value → `range_km`. An existing value from
  the old dialect wins.
  The separate reported engine ranges diagnostic counts complete indexed slots
  with known engine tokens and KM units without changing any existing range.
  Unknown or conflicting additional slots remain visible to the Scout.
- **Notifications**: `notifications_count` is set from the item count. The
  export has no subject/severity, so `last_notification_*` stays unset.
- **Read-only, no target yet**: `setup_speed_limits`, `setup_speed_thresholds`
  and `timers` are consumed so the Scout stops re-reporting them. They remain
  visible in the raw diagnostics.
- **Top-level `open`**: left untouched. On the reference car it was `true` while
  `doors_open` and `windows_open` were both `false`, so its semantics are not
  safe to map; the existing Scout policy keeps an ambiguous bare `open` visible.

## Scout

Recognized leaves are consumed in `_eu_data_act.py`, so
`raw_unmapped_fields` no longer carries them and the Vehicle Data Scout stops
filing them (#2422). Invalid or contested indexed plug details remain visible. The regression test
`tests/test_euda_2026_12_array_dialect.py` pins the mapping and the full
consumption.

## Follow-up

- If VW publishes a newer data dictionary, compare it against this list.
- `timers` has only `timer_id`/`activation_state`; a later export with a timer
  type/time would allow mapping to departure/charging timers.
- `setup_speed_limits`/`setup_speed_thresholds` could become read-only
  diagnostic sensors if the maintainer wants them.
