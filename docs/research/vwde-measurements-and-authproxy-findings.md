# vw.de measurements & authproxy — investigation findings (2026-12-11)

_Research note. No secrets, no full VINs, no user IDs, no cookies and no GPS
coordinates. The reference car is a 2022 ID.3 Pro on the WCAR (MEB) backend,
read through the supplementary vw.de channel plus the EU Data Act portal._

## 1. Status / verdict

| Surface | Result |
|---|---|
| `details/de-DE` equipment list | **works**; full list exposed on `equipment_count` (unrecorded) and in device diagnostics |
| `vehicles/{vin}/measurements` | **works headless** — `200` for `range`, `fuelLevel` and `odometer`, also as one combined request |
| `charging/status`, `maintenance/status`, `fuel/status`, `usercapabilities`, `details`, `vehicleimages` | work headless (200) |
| `parkingposition` | **401 / BFF 4003 unauthorizedCall** in every tested variant |
| `vw-de-vwd` realm | **not needed**; it cannot be completed headless (`consent_required`) |

The earlier `403 / BFF 4004 missingUserConsent` on measurements was a **bug in
our own URL**, not an entitlement: the `gdc` was passed as the `ids` argument,
so the request carried `?id=myvw-wcar-prod` instead of the measurement ids.
With the correct `id`, the same session answers `200`.

## 2. Equipment list

`GET /app/authproxy/vw-de/proxy/vehicles/{vin}/details/de-DE?resourceHost=cwat-group-vehicle-file-service-prod`

The response carries a `specifications[]` array of `{codeText, origin}` entries.
On the reference car this is **148 entries / about 10.5 KB as JSON**. The parser
used to keep only `spec_count`; it now stores the list as
`[{name, origin}, ...]` and writes `equipment` + `equipment_count` into
`VehicleData`.

The existing `equipment_count` diagnostic sensor exposes the list under
`attributes.equipment`. Because the list is static and close to Home Assistant's
per-state attribute cap, the sensor is a dedicated
`VagEquipmentCountSensor` with `_unrecorded_attributes = frozenset({"equipment"})`:
the live state keeps the list, the recorder never stores it. The same full list
is already in the on-demand device diagnostics download
(`async_get_device_diagnostics` → `vehicles.<masked vin>.equipment`).

## 3. Measurements contract

The myVolkswagen WeConnect feature app reads:

```
GET /app/authproxy/vwag-weconnect/proxy/vehicles/{vin}/measurements
    ?gdc=myvw-wcar-prod&resourceHost=myvw-vcf-prod
    &id=range,fuelLevel,odometer
Accept: */*
Content-Type: application/json;version=1
User-Id: __userId__
X-CSRF-TOKEN: <session csrf token>
```

The browser HAR captured only `id=range` (the page shown was the health report);
the same endpoint served `fuelLevel` and `odometer` in the tests, singly and
combined.

Response shape:

```json
{
  "data": [
    {"id": "fuelLevel", "carCapturedTimestamp": "...",
     "properties": [{"name": "currentSOC_pct", "value": "..."},
                    {"name": "primaryEngineType", "value": "electric"}]},
    {"id": "odometer", "carCapturedTimestamp": "...",
     "properties": [{"name": "odometer_km", "value": "..."}]},
    {"id": "range", "carCapturedTimestamp": "...",
     "properties": [{"name": "electricRange_km", "value": "..."},
                    {"name": "primaryEngineType", "value": "electric"}]}
  ]
}
```

The mapper applies each value only when its `carCapturedTimestamp` is newer than
the per-field stamp already on `VehicleData`; an older `charging/status` or
`maintenance/status` answer can never overwrite a newer measurement. The read
creates no new entities.

### 3.1 Cadence

The read is issued at most once per 20 minutes (`_MEASUREMENTS_MIN_INTERVAL_S`);
with the default 10-minute poll that is every second poll. The first poll after
a connect/reload always fetches. The gate is time-based on purpose:

- a "field missing" bypass would fire every poll on a car that never serves one
  of the three ids, and on a pure combustion car (no SoC/electric range);
- a "stamp older than X" check would not reduce requests while the car is
  parked, because the captured stamps are old then anyway.

The 30-minute `4004/403/404` backoff still applies on top of the cadence.

The old `selectivestatus?jobs=measurements` probe is **404** through the proxy;
the dedicated endpoint above is the one the web app uses.

## 4. The 4004: a malformed `id`

`build_vcf_measurements_url()` has the signature

```python
build_vcf_measurements_url(vin, ids=_VCF_MEASUREMENT_IDS, gdc=None)
```

and the first integration call site passed the platform as a **positional**
second argument:

```python
build_vcf_measurements_url(vin, self._gdc(vin))   # ids = "myvw-wcar-prod"
```

The resulting URL was

```
…/measurements?gdc=myvw-wcar-prod&resourceHost=myvw-vcf-prod&id=myvw-wcar-prod
```

The BFF answered `403 / BFF 4004 missingUserConsent` — a misleading error for an
invalid measurement id. Two observations confirmed it:

- direct requests with the correct `id=range,fuelLevel,odometer` returned `200`
  with the **same persisted session and cookies**;
- the same client with the malformed `id=myvw-wcar-prod` returned `4004`.

The fix is one keyword:

```python
build_vcf_measurements_url(vin, gdc=self._gdc(vin))
```

A regression test in `tests/test_vwde_measurements_equipment.py` asserts that
the query carries `id=range,fuelLevel,odometer` and `gdc=myvw-wcar-prod`.

During the investigation, the same cookies/headers were compared across clients
and containers (including the HA container's bundled httpx and TLS context); all
of those were red herrings. The only variable that changed the answer was the
`id` query value.

## 5. Authproxy login findings

### 5.1 OTP redirect budget

The credential POST already used `_MAX_SSO_REDIRECTS` (30), but the **OTP POST
used the transport default of 10**. The multi-realm sign-in continues past ten
redirects; the 10-hop default raised `H2TooManyRedirects` and the flow was
misreported as a redirect loop. The OTP POST now uses the same 30-hop budget.

### 5.2 Cookie scope

The authproxy login sets `SESSION` and `salt` with `Path=/app/authproxy/`.
`export_cookies()` filtered only the site root (`https://www.volkswagen.de/`), so
`filter_cookies()` never returned the pair and the persisted cookie list lost
the website session on every resume. Export now also filters
`https://www.volkswagen.de/app/authproxy/`; the cookies keep their own path and
are restored by `import_cookies()`.

Observed browser cookie names (values never logged): `SESSION`, `salt`,
`vcap_journey`, `csrf_token`, `authproxy_session_timeout`, `auth0*`, `idkit_*`,
consent/marketing cookies.

### 5.3 Scopes and the vwd realm

The browser's `/app/authproxy/login` parameters are exactly what the integration
sends:

```
fag=vw-de,vwag-weconnect
scope-vw-de=profile,address,phone,carConfigurations,dealers,cars,vin,profession
scope-vwag-weconnect=openid,mbb
prompt-vwag-weconnect=none
redirectUrl=https://www.volkswagen.de/de/besitzer-und-nutzer/myvolkswagen.html
```

The per-realm `client_id` values in the IDP authorize calls are chosen
server-side by the authproxy (`…@apps_vw-dilab_com`); they are not client
parameters. `client=__aud__` in the consent call is likewise resolved by the
authproxy.

In the browser HAR where measurements returned `200`, the **`vw-de-vwd` code
exchange failed with `error=consent_required`** — so measurements works without
a successful vwd consent. A headless `refresh()` with the vwd realm aborts with
`AuthenticationError` for the same reason. The vwd realm is not needed and is
deliberately not part of the login.

## 6. Post-login session handshake

The browser calls this sequence after login (all 200):

```
GET  /app/authproxy/vwag-weconnect/authenticated?scope=openid&scope=mbb
GET  /app/authproxy/vwag-weconnect/proxy/v1/userIdent?resourceHost=myvw-vdqs-prod
POST /app/authproxy/vwag-weconnect/proxy/auth/users/__userId__/session?resourceHost=myvw-vas-prod
     {"success": "https://www.volkswagen.de/de/besitzer-und-nutzer/myvolkswagen.html",
      "vin": "{vin}", "requestedSteps": "VW_PE_VE_1"}
GET  /app/authproxy/vwag-weconnect/proxy/auth/v2/users/__userId__/status/ident?vin={vin}&resourceHost=myvw-vas-prod
GET  /app/authproxy/vwag-weconnect/proxy/consent/v2/users/__userId__/vehicles/{vin}
     ?gdc=myvw-wcar-prod&client=__aud__&scopes=openid&resourceHost=myvw-consent-prod
GET  /app/authproxy/vwag-weconnect/proxy/api/v2/consents/required
     ?gdc=myvw-wcar-prod&document-id={document}&user-id={user}&locale=de-DE&resourceHost=myvw-document-consent-prod
```

It was implemented and exercised during the investigation. It is **not
shipped**: the normal login already reaches measurements, so the extra requests
buy nothing.

## 7. Consents

- `api/v2/consents/vehicle`: three `InCarServicesCluster` documents,
  `consentDecisionRequired=false`.
- `api/v1/consents/vehicle/{user}/{vin}`: all consents granted (0 open).
- `vw-de-vwd` consent: was still reported as `consent_required` in the browser
  session that returned measurements `200`; the consent is not the blocker.

Consent documents are account-level and were fully granted in every failing
variant.

## 8. Parking position

`vehicles/{vin}/parkingposition` answers **401 / BFF 4003** with the body
`{"error":{"code":4003,"message":"The performed call is unauthorized"}}` in
every tested variant:

- both realms (`vw-de`, `vwag-weconnect`),
- all observed `resourceHost`/`gdc` combinations,
- `Accept` versions 1/2/3, real `User-Id`, `X-MbbUserId`, `X-Client-Id`,
- with/without `gdc`.

The wrong BFF path (`vehicle/v1/vehicles/{vin}/parkingposition`) answers `404`,
so the proxy path is correct and the refusal is a server-side authorization
decision for the position service, not a malformed parameter. `usercapabilities`
lists `parkingPosition` as enabled; the browser web app never calls the endpoint
either. It is not wired to an entity.

## 9. Why the bearer cannot be hardcoded

The authproxy is a confidential OAuth client. The browser sends **cookies**, not
an `Authorization` header; the authproxy attaches the bearer to the backend call
server-side. No bearer appears in any HAR.

Hardcoding is not an option:

- the bearer is not exposed to the client,
- it is per-login, session-bound and short-lived,
- it is a personal credential and must never be committed,
- session cookies expire and are not portable across users or cars.

This was never needed for measurements: a normal headless login reaches the
endpoint once the `id` is correct.

## 10. Reproduction / diagnostics

- `scripts/vwde_masterdata_probe.py` checks the authproxy endpoints, including
  `measurements`, and prints a pastable status block.
- Probe outcomes are exposed in diagnostics without cookies or values:
  `probe_outcomes.vwde_measurements`, `probe_outcomes.parkingposition`.
- The per-device diagnostics download carries the vehicle dict, including the
  full equipment list.
- The measurements URL is built by `build_vcf_measurements_url(vin, ids, gdc)`;
  pass `gdc` as a keyword, never as the second positional argument.

## 11. Future work

1. **Parking position**: re-check only if VW grants the website identity the
   live-position service.
2. **Equipment**: already complete; optionally split the large list into a
   separate diagnostics key if the attribute ever becomes unwieldy.
3. **Backoff**: keep the 30-minute backoff as a safety for a genuinely refused
   session; it should not trigger for the normal read.

## 12. References

- PR: #2382
- `custom_components/vag_connect/cariad/auth/_website_authproxy.py`
- `custom_components/vag_connect/cariad/_authproxy.py`
- `custom_components/vag_connect/sensor.py` (`VagEquipmentCountSensor`)
- `docs/research/attestation-and-eu-data-act.md`
