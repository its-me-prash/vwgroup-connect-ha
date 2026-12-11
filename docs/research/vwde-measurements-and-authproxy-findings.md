# vw.de measurements & authproxy — investigation findings (2026-12-11)

_Research note. No secrets, no full VINs, no user IDs, no cookies and no GPS
coordinates. The reference car is a 2022 ID.3 Pro on the WCAR (MEB) backend,
read through the supplementary vw.de channel plus the EU Data Act portal._

## 1. Status / verdict

| Surface | Result |
|---|---|
| `details/de-DE` equipment list | **works**; full list exposed on `equipment_count` (unrecorded) and in device diagnostics |
| `vehicles/{vin}/measurements` | **works only with a real browser session**; headless authproxy answers `403 / BFF 4004 missingUserConsent` |
| `charging/status`, `maintenance/status`, `fuel/status`, `usercapabilities`, `details`, `vehicleimages` | **work headless** (200) |
| `parkingposition` | **401 / BFF 4003 unauthorizedCall** in every tested variant |
| OTP login with the browser's three-realm flow | completes with `max_redirects=30`; measurements still 4004 |

The integration ships the **safe subset**: equipment, the measurements read with
a permanent-refusal latch, cookie persistence fixes and login-robustness fixes.
The browser-only measurements context and the parking-position service are not
reproducible headless and are deliberately not emulated.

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
    ?gdc=myvw-wcar-prod&resourceHost=myvw-vcf-prod&id=range,fuelLevel,odometer
Accept: */*
Content-Type: application/json;version=1
User-Id: __userId__
X-CSRF-TOKEN: <session csrf token>
```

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

The old `selectivestatus?jobs=measurements` probe is **404** through the proxy;
the dedicated endpoint above is the one the web app uses.

## 4. Browser vs. headless — what was tested

All tests used the same car and the same authproxy realm. A browser session
(Firefox HAR plus a Playwright Chromium session) returned **200** for
`measurements`; the headless `WebsiteAuthProxyConnector` returned
**403 / BFF 4004 missingUserConsent**.

| Variant | Headless result |
|---|---|
| Full browser cookie set replayed (`SESSION`, `salt`, `vcap_journey`, consent cookies) | 200 |
| Headless login cookies (same names) | 4004 |
| `Accept: */*` vs `application/json;version=1` | no change |
| Integration UA, Firefox UA, `Origin`, `X-Requested-With` | no change |
| `fag=vw-de,vwag-weconnect` + `redirectUrl=myvolkswagen.html` | login works, measurements 4004 |
| `fag=...vw-de-vwd`, `scope-vw-de-vwd=profile`, `prompt-vw-de-vwd=none`, `redirectUrl=de.html`, `ui_locales` | login completes with `max_redirects=30`, measurements 4004 |
| v1 consent list fully granted (0 open), vwd consent granted | no change |
| Removing the second registered user, re-authenticating | no change |
| Complete post-login session handshake (below) | all calls 200, measurements 4004 |

## 5. Authproxy login findings

### 5.1 OTP redirect budget

The credential POST already used `_MAX_SSO_REDIRECTS` (30), but the **OTP POST
used the transport default of 10**. The three-realm sign-in
(`vw-de` → `vwag-weconnect` → `vw-de-vwd`) continues past ten redirects; the
10-hop default raised `H2TooManyRedirects` and the flow was misreported as a
redirect loop. The OTP POST now uses the same 30-hop budget. This is a real bug
fix, independent of the measurements entitlement.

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

### 5.3 Redirect chain and the vwd realm

The browser's sign-in chain, recorded with host+path only:

```
identity.vwgroup.io/u/mfa-email-challenge
→ identity.vwgroup.io/authorize/resume
→ identity.vwgroup.io/v2/api/flow-state/post-login
→ identity.vwgroup.io/continue
→ www.volkswagen.de/app/authproxy/login/oauth2/code/vw-de
→ www.volkswagen.de/app/authproxy/login/vwag-weconnect
→ identity.vwgroup.io/oidc/v1/authorize
→ www.volkswagen.de/app/authproxy/login/oauth2/code/vwag-weconnect
→ www.volkswagen.de/app/authproxy/login/vw-de-vwd
→ identity.vwgroup.io/oidc/v1/authorize
→ identity.vwgroup.io/oidc/v1/oauth/sso          (sets vcap_journey)
→ www.volkswagen.de/app/authproxy/login/oauth2/code/vw-de-vwd
```

The first two realm code exchanges succeed. The `vw-de-vwd` step needs the
browser's consent/JS journey; with `max_redirects=30` the headless flow reaches
`oauth/sso` and completes, but the resulting session still does not get the
measurements entitlement.

## 6. Post-login session handshake (browser parity)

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

This sequence was implemented and exercised headless during the investigation:
**every call answered 200**, and `measurements` still answered 4004. It was then
removed again because it adds requests without unlocking the read.

## 7. Consents

- `api/v2/consents/vehicle`: three `InCarServicesCluster` documents,
  `consentDecisionRequired=false`.
- `api/v1/consents/vehicle/{user}/{vin}`: all consents granted at the end
  (0 open). Earlier states included optional `P-IOT-*` and product-improvement
  documents; granting them changed nothing for measurements.
- `vw-de-vwd` consent: granted; the vwd callback no longer returns
  `consent_required`, but measurements still 4004.
- Consent docs are account-level and not the remaining blocker.

## 8. Parking position

`vehicles/{vin}/parkingposition` answers **401 / BFF 4003 unauthorizedCall** in
every tested variant:

- both realms (`vw-de`, `vwag-weconnect`),
- all observed `resourceHost`/`gdc` combinations,
- `Accept` versions 1/2/3, real `User-Id`, `X-MbbUserId`,
- with/without `gdc`.

`usercapabilities` lists `parkingPosition` as enabled, so this is not a missing
capability and no client parameter fixes it. The browser web app never calls the
endpoint either. It is not wired to an entity.

## 9. Why the browser context cannot be rebuilt

The authproxy is a confidential OAuth client. The browser sends **cookies**, not
an `Authorization` header; the authproxy attaches the real bearer to the backend
call server-side. All client-visible requests, cookies, FAGs, redirects,
consents and the session handshake were replicated; the headless session still
gets 4004. The remaining difference is the **server-side bearer/session context**
of the real website login.

Hardcoding is not an option:

- the bearer is not exposed to the client (never in a HAR),
- it is per-login, session-bound and short-lived,
- it is a personal credential and must never be committed,
- session cookies expire and are not portable across users or cars.

The same applies to the `SESSION`/`salt`/`vcap_journey` cookies: replaying a
browser cookie jar gives 200 once, but it is a credential with a short lifetime.

## 10. Reproduction / diagnostics

- `scripts/vwde_masterdata_probe.py` checks the authproxy endpoints, including
  `measurements`, and prints a pastable status block.
- Probe outcomes are exposed in diagnostics without cookies or values:
  `probe_outcomes.vwde_measurements`, `probe_outcomes.parkingposition`.
- The per-device diagnostics download carries the vehicle dict, including the
  full equipment list.
- A browser HAR/Playwright session is the reference for a working 200; do not
  paste cookies, tokens, VINs or full telemetry into an issue.

## 11. Future work

1. **Opt-in browser cookie import** (manual, per user, expires): the only
   pragmatic way to make measurements work without shipping a browser.
2. **External Playwright helper** (outside the integration): mint a browser
   session/cookie jar out-of-process; keep the integration itself dependency-free.
3. **Re-check the official first-party cardata endpoint** when
   `cardata.apps.emea.vwapps.io` becomes reachable; the EU Data Act route is the
   long-term attestation-free path.
4. **Parking position**: re-check only if the website gains a position page or
   the BFF grants the website identity the live-position service.
5. Remove the latch only when a normal headless deployment is observed returning
   200; the current evidence says it does not.

## 12. References

- PR: #2382
- `custom_components/vag_connect/cariad/auth/_website_authproxy.py`
- `custom_components/vag_connect/cariad/_authproxy.py`
- `custom_components/vag_connect/sensor.py` (`VagEquipmentCountSensor`)
- `docs/research/attestation-and-eu-data-act.md`
