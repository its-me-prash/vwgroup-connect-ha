# Privacy / Datenschutz

> **Summary:** VW Group Connect runs entirely inside your Home Assistant instance.
> Your credentials and vehicle data never leave Home Assistant, except to the
> manufacturer's official API — or to one of the optional services listed below.
> Every third-party service is **off until you switch it on**, with one
> exception: about twice a day the integration downloads a short, signed list
> of notices from this project's GitHub repository. Nothing from your account
> or your car is sent; GitHub sees your IP address, the time and that this
> integration asked for the file. It can be switched off (see "Notices from the
> project" below). Two more things run by default, both acting on your own manufacturer account,
> and both are named below. We do not collect telemetry, we do not have a
> server, we do not have your data.

> **Kurzfassung:** VW Group Connect läuft komplett in deiner Home Assistant
> Instanz. Deine Zugangsdaten und Fahrzeugdaten verlassen Home Assistant nur
> direkt zu den offiziellen Hersteller-APIs — oder zu einem der unten
> aufgeführten optionalen Dienste. Jeder Dienst eines Dritten ist
> **ausgeschaltet, bis du ihn einschaltest**, mit einer Ausnahme: etwa zweimal
> am Tag lädt die Integration eine kurze, signierte Liste mit Hinweisen aus dem
> GitHub-Repository dieses Projekts. Von deinem Konto und deinem Auto wird
> nichts mitgeschickt; GitHub sieht deine IP-Adresse, die Uhrzeit und dass diese
> Integration die Datei abgerufen hat. Du kannst es ausschalten (siehe „Notices
> from the project“ unten). Zwei weitere Dinge laufen von sich aus, beide auf deinem eigenen
> Herstellerkonto, und beide stehen unten. Wir sammeln keine Telemetrie, wir
> haben keinen Server, wir haben deine Daten nicht.

---

## What data the integration handles

| Data | Where it goes | Stored where |
|---|---|---|
| Email + password | VW IDK / Auth0 / OLA / Škoda mysmob | HA config entry (encrypted by HA) |
| S-PIN | Brand API (only when you trigger lock/unlock/etc.) | HA config entry (encrypted by HA) |
| OAuth access + refresh tokens | Refreshed against VW IDK | Written to your disk in `.storage/vag_connect_tokens_<entry id>`, so a restart does not force a new login. Some brands also keep channel tokens in the HA config entry. |
| Vehicle data (SoC, range, doors, …) | CARIAD BFF / OLA / mysmob / PPA | HA recorder (your DB) |
| GPS position | CARIAD BFF / OLA / mysmob / PPA → HA | HA recorder + device tracker |
| VIN | Brand API + HA device registry | HA device registry, and in cached image filenames (see below) |
| EU Data Act datasets (raw ZIP) | Manufacturer's Data Act portal → HA | Parsed into HA; raw ZIPs only if you opt in (see below) |
| Phone screen content | Only between your phone and your HA, if you enable the companion | Not persisted |
| Push registration token | Brand push service (FCM / MQTT), if you enable push | In memory only — not written to disk |

**Nothing in this list goes to the maintainer.** There are no analytics. The
notices file described below is downloaded from GitHub on its own, and that
download sends nothing from this list.

---

## Optional third-party and extra data paths

Every row in this first table is **OFF by default**. None of it happens unless
you turn it on in HA → VW Group Connect → Configure. Two things that are **on**
by default and act on your manufacturer account follow in the second table; the
notices from the project, also **on** by default, follow after that.

| Feature | Goes to | Default | What is sent |
|---|---|---|---|
| Reverse geocoding (parking address) | `nominatim.openstreetmap.org` (OpenStreetMap) | **OFF** | The vehicle coordinate rounded to 3 decimals (~110 m), plus a `User-Agent` naming the integration. Results are cached per cell, so the same parking spot is not re-queried. **Up to and including 5.2.3b1 this was not true:** the rounding reached only the cache key and the request carried the full-precision coordinate. Fixed as of 5.2.3. |
| ABRP telemetry | `api.iternio.com` (A Better Route Planner) | **OFF** | Only when your own automation calls the `vag_connect.abrp_send` service — there is no automatic feed. Then: time, state of charge, charging and parked flags, position, heading, battery capacity and temperature, outside temperature, estimated range and odometer, under the ABRP token you supply. Speed is never sent. |
| Spritmonitor.de charging log | `api.spritmonitor.de` (Spritmonitor.de) | **OFF** | Only for the cars you choose a Spritmonitor vehicle for, once per finished charging session, under the API token you supply: date, odometer, energy in kWh, charge level at the end, charging duration and AC/DC. No location and no VIN; the entry's key is a salted hash. |
| Tibber as a supplementary source | `thewall.tibber.com` (Tibber) | **OFF** | An OAuth sign-in to your own Tibber account, to read vehicle data Tibber already holds. Tibber tokens are stored in the HA config entry. |
| Push notifications | Brand push infrastructure — Firebase Cloud Messaging (Audi/VW, CUPRA/SEAT) or MQTT (Škoda) | **OFF** | A push registration token, so the brand's service can wake the integration instead of it polling. Separate switches per brand. |
| Companion agent (phone) | Your phone ↔ your HA only | **OFF** | High-level verbs (dump the visible screen, tap, press BACK, report app version) and the screen content that comes back. Nothing leaves your network. See [`docs/COMPANION_AGENT.md`](docs/COMPANION_AGENT.md). |
| Raw EU Data Act dataset archive | Nowhere — stays on your disk | **OFF** | See the next section. |

### Two things that are ON by default

These are not third-party calls — they act on your own manufacturer account,
and they run unless you turn them off.

| Feature | Default | What it does |
|---|---|---|
| EU Data Act auto-kickoff | **ON** | In portal mode, the integration creates a standing "Custom Data Request" (a continuous 15-minute feed) on your manufacturer portal account, because portal mode returns empty entities without one. A one-time notification tells you when it has done so. Turn it off in Configure if you would rather create the request yourself. |
| Škoda official-API key | **ON** (source mode `auto`) | On a Škoda login the integration enrols an official API key for the car, sending the VIN and a key name. Set the Škoda source mode to `mysmob_only` to prevent it. |

Neither is revoked when you remove the integration — see below.

### Notices from the project (ON by default)

| Feature | Goes to | Default | What is sent |
|---|---|---|---|
| Notices from the project | `raw.githubusercontent.com` (GitHub) | **ON** | A plain download of one file, `https://raw.githubusercontent.com/its-me-prash/vwgroup-connect-ha/notices/notices.json`. Nothing from your account or your car is sent, and nothing else the integration knows: no VIN, no version, no brand. GitHub sees your IP address and the time, and from the fixed address and the User-Agent `vag_connect-notices` that this integration asked for the file. |

- **When.** Once after Home Assistant has started, then every 12 hours. Also
  when you switch this option on or change the brand of an entry, and when an
  entry of this integration is added, removed, enabled or disabled; several
  such changes in a row cause at most one request at once and one more 10
  seconds later. An entry that is not loaded when you disable it is picked up
  at the next regular check. Other settings, reloading the integration and its
  setting entities cause no request. After a failed attempt (no network, an
  error from GitHub, a file that fails its check) the next attempt is the next
  regular one, or the next change listed here. Nothing is requested while no
  entry is enabled.
- **What it is for.** The file is a short list of notices signed by the
  maintainer, for example "update to this version, it fixes the sign-in". A
  notice that applies to your installation appears as a card under Settings →
  System → Repairs. Whether it applies (integration version, Home Assistant
  version, the brands you have set up) is decided in your Home Assistant; none
  of it is sent. Your Home Assistant language only picks the language of the
  text. A notice is text without links, images or HTML (simple formatting such
  as bold or a list can still show in the description), and its only link
  points into this project's GitHub repository. A file without a valid
  signature is ignored and the cards stay as they are. Nothing in the file can
  change code, settings or entities.
- **Nothing goes to the maintainer.** The request goes to GitHub only.
- **On your disk** it keeps one value of its own: the time stamp of the newest
  file it accepted (`.storage/vag_connect.notices`), so an older file cannot
  replace a newer one. Home Assistant's issue registry also keeps, for each
  notice card, its id, when it appeared and whether you dismissed it, until the
  card is removed.
- **How to turn it off.** HA → VW Group Connect → Configure → "Show notices
  from the project" (`show_maintainer_notices`). Switching it off on **any**
  entry switches it off for all of them, also on an entry that is not loaded:
  the notice cards are removed within seconds, at most about 10 seconds if
  another change was just handled, without a request, and no request is made
  until it is on again on every entry.

How the maintainer writes and signs a notice is in
[`docs/NOTICES.md`](docs/NOTICES.md).

---

## What stays on your disk

### Raw EU Data Act dataset archive (opt-in)

If you enable it, the last few **raw** portal ZIPs are kept so a wrong or
missing field can be reproduced from the exact bytes the car sent, instead of
asking you to extract and share data by hand.

A raw dataset carries GPS, VIN and telemetry, so this is a privacy cost you
take on knowingly — which is why it is off by default. When it is on:

- the archive is bounded: at most **20 files and 10 MiB per vehicle**, oldest pruned first
- the **VIN never appears in a path** — it is hashed
- identical datasets are stored once (content-hash naming)
- a failure to write or prune never disturbs a poll

### Vehicle render images (Audi and others)

Vehicle render images are fetched from the manufacturer's public CDN (for Audi,
`mediaservice.audi.com` — the same CDN the myAudi web portal uses). The image
URL is discovered through an authenticated query; the PNG itself is public and
unauthenticated.

The car picture entities show the picture from that URL through Home
Assistant's own image proxy, which needs a Home Assistant login or the entity's
own short-lived access token. They do not need any file on disk.

**Local copies are off by default.** In the integration's options there is a
switch, "Save copies of the car pictures for dashboard cards" (`cache_render_images`).
Only when you turn it on are the pictures also saved under `/config/www/vehicles/`
and served by Home Assistant at `/local/vehicles/{hash}_{tag}.png`, so your own
dashboard cards can use them (the entity attribute `local_path` then holds that
URL). With the switch off, nothing is written there and the folder is not
created. Copies this integration saved earlier are removed the next time the
integration loads (only files that carry the hash of a car this entry has at
that moment, never other files or the folder itself). A change of the switch takes
effect after the integration reloads or Home Assistant restarts.

**If you turn it on, two things to know.** The file name does not contain your
VIN: since 5.3.0 it carries the first 16 hex characters of the SHA-256 of the VIN
(a digest, not the VIN itself; a VIN is structured, so it hides the VIN from a
casual reader of the URL but is not a secret against someone who already
suspects a particular vehicle), and earlier files named with the full VIN are
removed. But Home Assistant serves everything under
`/config/www/` at `/local/` **without authentication** — that is how HA's `www`
folder works, not something this integration chooses. So anyone who can reach
your Home Assistant over the network can fetch those pictures. If your HA is
exposed to the internet, treat them as public.

### What removing the integration does and does not delete

Removing the config entry deletes the stored OAuth tokens. That is all it
deletes. It does **not** remove:

- the last-known vehicle snapshot in `.storage/vag_connect_vehicles_<entry id>`,
  which holds the VIN, the last position, parking address, licence plate,
  nickname, odometer, recent trips and charging sessions
- cached vehicle images under `/config/www/vehicles/`
- the raw dataset archive, if you had enabled it
- the ADB key pair in `.storage/vag_connect_adbkey`, if you used the companion
- any `utility_meter` helpers the integration created for you
- repair notices it had raised (the notice cards from the project are the
  exception: they are removed when the last entry is removed)
- `.storage/vag_connect.notices`, which holds only the time stamp of the newest
  notices file

On the manufacturer's side it also does not withdraw the standing Data Act
request or the Škoda API key described above. If you want all of that gone,
remove the files by hand after removing the integration, delete the helpers in
HA, and cancel the data request in the manufacturer's portal.

---

## What you should do as a user

- **Use a unique password** for your manufacturer account that you do not reuse
  anywhere else. The integration stores it as plain config (HA encrypts the
  on-disk file, but anything inside HA can read it).
- **Use the S-PIN feature** if your manufacturer supports it. Locking commands
  without S-PIN are blocked since v1.8.0.
- **Restrict who can access your Home Assistant.** Anyone who can log in to
  your HA can see every entity from this integration, including GPS. Services
  this integration registers are not restricted to admin users.
- **Use the diagnostics export with care, and know what it does not hide.** It
  redacts credentials, S-PIN, tokens, email address, the VIN, licence plate,
  nickname, parking address, image URLs and GPS coordinates. It does **not**
  redact your odometer reading, recent trips, charging history including
  station names and addresses, your preferred workshop's name, address, phone
  and coordinates, the driver score, or the heading. None of those identify you
  directly, but together they describe where you drive. Always read an export
  before sharing it. A GPS-precision defect on two report surfaces
  ([#1378](https://github.com/its-me-prash/vwgroup-connect-ha/issues/1378)) is
  fixed **as of 5.2.3**, so an export made with **5.2.3b1 or earlier can still
  contain a precise coordinate** — including one you have already attached to
  an issue. Deleting the comment does not remove the attached file; ask for it
  to be removed if that matters to you.
- **Watch out for filenames when you share files.** A manufacturer portal export
  is named with your **full VIN**, so the filename carries it even when the
  file's contents are masked. The same is true of the cached image files above.

---

## EU / GDPR (DSGVO) considerations

VW Group Connect itself is **not a data processor under Article 28 GDPR**
because it does not run on a service we operate. It runs on your Home Assistant
instance, owned and controlled by you, the data subject.

The maintainer of this project does not collect, store, transmit or process any
personal data of users.

The **EU Data Act** (mandatory in-vehicle data access for third parties) applies
since September 2026. The integration can use a manufacturer's Data Act portal
as a data source where one exists; see issue
[#59](https://github.com/its-me-prash/vwgroup-connect-ha/issues/59). In that
mode the manufacturer hands out datasets as ZIP files, which the integration
downloads and parses in your HA.

---

## EU Cyber Resilience Act (CRA)

VW Group Connect is a community-maintained, non-commercial open-source
integration. It is not "commercial software" under the CRA, but the maintainer
voluntarily follows CRA-aligned practices:

- Coordinated vulnerability disclosure — see [`SECURITY.md`](SECURITY.md)
- No telemetry to the maintainer, no analytics, no remote update channel beyond
  HACS. (The optional ABRP feed above is telemetry you send to a service of your
  choosing, under your own token — it never reaches us.) The notices file from
  this project's repository is signed, text only and shown as a Repairs card; it
  cannot change code, settings or entities, and it can be switched off.
- Reproducible release ZIPs uploaded to GitHub Releases
- Source code under the GNU AGPL v3.0-or-later, fully auditable

---

## Changes to this policy

This policy may be updated when the integration adds features that change how
data is handled. The change log of this file is the git history of `PRIVACY.md`.

---

*Last updated: 2026-12-03 — adds the notices from the project (#2303).*
