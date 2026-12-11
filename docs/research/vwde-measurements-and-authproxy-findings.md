# vw.de measurements & authproxy — investigation findings (2026-12-11)

_Research note. No secrets, no full VINs, no user IDs, no cookies and no GPS
coordinates. The reference car is a 2022 ID.3 Pro on the WCAR (MEB) backend,
read through the supplementary vw.de channel plus the EU Data Act portal._

## 1. Status / verdict

| Surface | Result |
|---|---|
| `details/de-DE` equipment list | **works**; full list exposed on `equipment_count` (unrecorded) and in device diagnostics |
| `vehicles/{vin}/measurements` with a standard HTTP/2 client | **works** — `200` for `range`, `fuelLevel` and `odometer`, also as one combined request |
| same cookies in the HA container (bundled httpx 2.14.0) | **403 / BFF 4004 missingUserConsent** |
| `charging/status`, `maintenance/status`, `fuel/status`, `usercapabilities`, `details`, `vehicleimages` | work in the HA container (200) |
| `parkingposition` | **401 / BFF 4003 unauthorizedCall** in every tested variant |
| `vw-de-vwd` realm | **not needed**; it cannot be completed headless (`consent_required`) |

The refusal is **not** a browser-only entitlement and **not** a missing scope or
cookie. The same persisted session answers `200` from a plain HTTP/2 client and
`403 / 4004` from the client bundled with Home Assistant. The remaining
difference is the HTTP/2/TLS client fingerprint, not the request content.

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

The old `selectivestatus?jobs=measurements` probe is **404** through the proxy;
the dedicated endpoint above is the one the web app uses.

## 4. The client-fingerprint finding

A clean interactive e-mail-OTP sign-in was performed; the resulting cookies
were then used by two clients against the same endpoint:

| Client | Result |
|---|---|
| plain `aiohttp` + `httpx 0.29.0` (HTTP/2), same cookie jar | **200** for `range`, `fuelLevel`, `odometer` and every combination |
| Home Assistant container, bundled `httpx 2.14.0`, same cookie file | **403 / BFF 4004** |

The request content was verified to be identical:

- the **Cookie header** names, values and order hashed byte-for-byte identical on
  both sides (14 cookies, including `SESSION`, `salt`, `csrf_token`);
- the connector headers are the same (`User-Agent`, `Accept`,
  `Accept-Language`, `Referer`, `Content-Type: application/json;version=1`,
  `traceId`, `X-CSRF-TOKEN`);
- the URL and `gdc` are the same (`myvw-wcar-prod`);
- the response is `x-proxy-request: true` in both cases, i.e. the authproxy
  attached a bearer.

What was ruled out as the cause:

| Variant | Result |
|---|---|
| `id=range` only vs the full triple | both 200 outside HA |
| browser header set (`DNT`, `Sec-Fetch-*`, `Origin`, `TE: trailers`, `en-US`) | still 4004 in HA |
| plain default TLS context instead of HA's cipher list | still 4004 in HA |
| all v1/v2 consents granted (`consentDecisionRequired=false`) | no change |
| vwd realm and post-login handshake | removed; not needed |
| silent refresh vs interactive login | same cookies, same outcome |

The only remaining variable is the **HTTP/2/TLS client fingerprint of the
bundled httpx (`2.14.0`)**. The authproxy apparently treats that client as a
non-web-app client and withholds the consent-linked scope, which the BFF reports
as `4004 missingUserConsent`. This is an environment limitation: the
integration cannot replace Home Assistant's bundled HTTP client, and spoofing a
browser TLS fingerprint is out of scope.

The integration therefore keeps the read **fail-soft with a 30-minute backoff**
instead of a permanent latch: a future HA/httpx change or a VW-side change gets
a fresh attempt, without polling a refused endpoint on every cycle.

## 5. Authproxy login findings

### 5.1 OTP redirect budget

The credential POST already used `_MAX_SSO_REDIRECTS` (30), but the **OTP POST
used the transport default of 10**. The multi-realm sign-in continues past ten
redirects; the 10-hop default raised `H2TooManyRedirects` and the flow was
misreported as a redirect loop. The OTP POST now uses the same 30-hop budget.
This is a real bug fix, independent of the measurements entitlement.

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
shipped**: the request content is not what stands between the client and a 200.

## 7. Consents

- `api/v2/consents/vehicle`: three `InCarServicesCluster` documents,
  `consentDecisionRequired=false`.
- `api/v1/consents/vehicle/{user}/{vin}`: all consents granted (0 open).
- `vw-de-vwd` consent: was still reported as `consent_required` in the browser
  session that returned measurements `200`; the consent is not the blocker.

Consent documents are account-level and were fully granted in every failing
variant.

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

## 9. Why the bearer cannot be hardcoded

The authproxy is a confidential OAuth client. The browser sends **cookies**, not
an `Authorization` header; the authproxy attaches the bearer to the backend call
server-side. No bearer appears in any HAR.

Hardcoding is not an option:

- the bearer is not exposed to the client,
- it is per-login, session-bound and short-lived,
- it is a personal credential and must never be committed,
- session cookies expire and are not portable across users or cars.

## 10. Reproduction / diagnostics

- `scripts/vwde_masterdata_probe.py` checks the authproxy endpoints, including
  `measurements`, and prints a pastable status block.
- Probe outcomes are exposed in diagnostics without cookies or values:
  `probe_outcomes.vwde_measurements`, `probe_outcomes.parkingposition`.
- The per-device diagnostics download carries the vehicle dict, including the
  full equipment list.
- To compare clients: sign in once, save `export_cookies()`, then run the same
  GET from another HTTP/2 client with the same cookie header. A 200/4004 split
  with an identical Cookie header isolates the transport, not the session.

## 11. Future work

1. **Re-test the endpoint when Home Assistant's bundled httpx changes.** The
   same session works with a standards-compliant HTTP/2 client; the refusal is
   client-specific today.
2. **Alternative HTTP/2 transport.** A client whose fingerprint matches the
   working one (or a plain browser) would likely get `200`. Shipping a browser
   TLS stack inside the integration is not justified for one optional read.
3. **Parking position**: re-check only if VW grants the website identity the
   live-position service.
4. **Equipment**: already complete; optionally split the large list into a
   separate diagnostics key if the attribute ever becomes unwieldy.

## 12. References

- PR: #2382
- `custom_components/vag_connect/cariad/auth/_website_authproxy.py`
- `custom_components/vag_connect/cariad/_authproxy.py`
- `custom_components/vag_connect/sensor.py` (`VagEquipmentCountSensor`)
- `docs/research/attestation-and-eu-data-act.md`
