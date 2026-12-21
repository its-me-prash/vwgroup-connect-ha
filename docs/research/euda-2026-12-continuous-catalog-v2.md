# EU Data Act — official Continuous Vehicle Data Catalog (v2.0.0)

_Recorded 2026-12-19 for the 5.16.0 release._

## What is new

The VW Group Data Hub published a machine-readable **Continuous Vehicle Data
Catalog** (announcement: `VWGroupDatahubOrg/EUDA` discussion #5, 2026-12-18).
It is the developer-facing form of the official EU Data Act Data Dictionary.

- Raw JSON: <https://raw.githubusercontent.com/VWGroupDatahubOrg/EUDA/main/vehicle-data-catalog/continuous/Continuous_Vehicle_Data_Catalog.json>
- Browser: <https://vwgroupdatahuborg.github.io/EUDA/vehicle-data-catalog/continuous/>
- `catalogVersion`: **2.0.0** — the same major we already handle (the 2.0.0
  array dialect and auth change shipped in 5.15.0, see #2740).
- Shape: `{ catalogVersion, dataCategory: "continuous", sourceFile, dataPoints[] }`.
  Each data point: `key` (UUID), `name`, `description`, `unit`, `datatype`,
  `cluster`, `clusters[]`, `availability`.
- Size: **1569 data points**, **822 distinct names** (one logical field can carry
  several UUIDs across clusters/configurations). `availability` splits into
  1040 "Independent of User Configuration" and 529 "Single-User Vehicle Only".

## 153e8c40 — catalog confirms "combined", openWB used it as "primary"

The UUID `153e8c40-4c6c-3c17-a11b-0ecc35d55b81` was carried as an open
attribution question (openWB names it the "primary range" UUID; our research
hand-off flagged a possible PHEV mismatch). The catalog resolves it:

| | Our dictionary (`eu_data_dictionary.json`) | Official catalog |
|---|---|---|
| name | `cruising_range_combined` | **Cruising range combined** |
| cluster | All Data, Breakdown | All Data, Breakdown |
| meaning | Combined range for primary + secondary engine (km) | same |

So the **dictionary label is correct**. The mapper, however, also wires
`153e8c40` — following openWB's "primary range" naming — as a **last-resort
primary-range fallback** (`first_src` for the primary engine range in
`_eu_data_act.py`), which the catalog's "combined" meaning contradicts on a
plug-in hybrid. This is partly guarded: a later block reclaims the phantom when
a combined value has landed in `electric_range_km` on a car that reports fuel
(`== _COMBINED_RANGE_LEAF`), so a BEV (combined == electric, no fuel) and an
electric-primary PHEV are handled. The residual case is a **combustion-primary
PHEV** placing the combined range in the combustion slot. The fallback is
last-resort and not yet confirmed to fire on a real portal-only capture.

Re-grounding the openWB-derived range aliases against the catalog — in
particular removing or relocating `153e8c40` from the primary-range fallback —
is tracked as follow-up. No field consumption is changed in this release.

> **Update 2026-12-21 (re-grounded against the live catalog).** The
> combustion-primary residual above was closed in #1970: a guard symmetric to the
> electric one clears the combined phantom from `combustion_range_km` on a PHEV
> (`tests/test_1970_combined_range_not_combustion.py`). **Removing** `153e8c40`
> from the primary-range `first_src` is ruled out — on a combined-only BEV the
> combined figure *is* the electric range, so that fallback is the BEV's only
> electric-range source (pinned by
> `test_1970_combined_range_not_electric::test_a_pure_bev_still_gets_its_electric_range`
> and the `vehicle_cache` cache-heal via `_COMBINED_RANGE_LEAF`). The accepted
> design is therefore route-then-guard; the only re-grounding applied was to the
> stale "primary per openWB" comments in `_eu_data_act.py` (≈ lines 1322, 3819),
> now labelled "combined". A full relocation (a BEV-only combined→electric
> assignment, retiring the combustion guard) stays an optional, deferred cleanup —
> lateral churn for a fallback not confirmed to fire on a real portal-only capture.

## Coverage — where we still lag

Measured against this catalog, the mapper
(`cariad/auth/_eu_data_act.py` + `eu_data_dictionary.json`) currently references
about **35 catalog UUIDs** and **~161 of 822 names (~19 %)**. The unmapped
remainder is exactly what the Vehicle Data Scout surfaces (the field-flood
issues such as #2749–#2768). The catalog now gives an authoritative
UUID → name → cluster list to close that gap systematically rather than one
issue at a time; that is tracked as a separate work item.
