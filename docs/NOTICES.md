# Notices from the project

How the maintainer publishes a notice that appears as a card under
**Settings → System → Repairs** on installations it applies to, and what
those installations do with the file. Introduced in #2303. What a user sees
and how to turn it off is in [`PRIVACY.md`](../PRIVACY.md).

A separate one-time **welcome** notification (not part of this feed) is shown
locally in the notifications panel when the feature is first active, to say that
project notices are on and how to turn them off. It is built in the integration
code (`async_show_welcome` in `notices.py`), needs no key and no published file,
and is shown once per installation.

The design follows Home Assistant's own `homeassistant_alerts` integration:
one coordinator without a config entry, a first update once Home Assistant has
started, then a fixed interval (3 hours there, 12 hours here), and the result
written to the issue registry.
The difference is the source. Instead of a file on a Home Assistant server,
the integration reads one signed file from this repository.

## In short

1. Write a payload (JSON, format below).
2. Sign it: `python scripts/sign_notices.py --key <private.pem> --key-id k1 payload.json notices.json`
3. Commit `notices.json` to the `notices` branch and push.

Installations pick it up within 12 hours. Nothing else is needed: no release,
no workflow, no server.

## What an installation does with the file

It requests
`https://raw.githubusercontent.com/its-me-prash/vwgroup-connect-ha/notices/notices.json`
once after Home Assistant has started and then every 12 hours. It also asks
again when one of the things the notices depend on changes: the option "Show
notices from the project" (`show_maintainer_notices`), the brand of an entry,
or the set of entries (one is added, removed, enabled or disabled). An entry
that is not loaded when you disable it is picked up at the next regular check.
Home Assistant reports every change to an entry; the integration compares what
it reads from the entries and asks only when that changed, so other settings, a
reload and the integration's setting entities cause no request. Home
Assistant's update coordinator allows at most one immediate request and one
trailing request per 10 seconds.

Nothing is requested while no entry is enabled, or while any entry, enabled
or disabled, has the option switched off. Switching it off removes the notice
cards within seconds, at most about 10 seconds if another change was just
handled, without a request, also when that entry is not loaded. A check that
is already running when you switch it off reads the entries again once its
request is done, and then shows nothing.

Apart from the transport headers every HTTP client sends (`Host`,
`Accept-Encoding`), the request carries only the fixed address above, the User-Agent
`vag_connect-notices`, `Accept: application/json` and, once a file was
accepted, the ETag GitHub sent with it (`If-None-Match`), so GitHub can
answer `304 Not Modified`. GitHub sees the IP address, the time and that this
integration asked for the file.

| Answer | What happens |
|---|---|
| 200, valid signature, valid payload | The notices that apply become cards; cards of notices no longer in the file (or expired) are removed. |
| 304 Not Modified | The file accepted before in this Home Assistant run is used again. |
| 404 | There are no notices: every notice card is removed. This is the kill switch, see "To withdraw every notice" below. |
| Bad signature or broken envelope | Failed update, the cards stay as they are. One warning per Home Assistant run names the rule that failed, never the content. |
| Signed with a key id this version does not know | Failed update, the cards stay as they are. A debug line says that updating the integration fixes it. |
| Payload not valid as a whole (format, `issued` more than a day ahead, more than 20 notices) | Failed update, the cards stay as they are. |
| One notice not valid | Only that notice is dropped (logged at debug level); the others are shown. |
| `issued` older than the newest file this installation accepted | Ignored. While Home Assistant runs, the file accepted before stays in use. That file is kept in memory only, so after a restart this is a failed update until a newer file is published. The time stamp itself is kept in `.storage/vag_connect.notices`, so an older file is refused across restarts too. |
| Network error, timeout, 5xx, redirect, more than 64 KiB | Failed update, the cards stay as they are. The next attempt is the next regular one, or the next change listed above. |

Home Assistant's update coordinator logs a failed update once as an error when
updates start failing, and not again until one succeeds.

A card is created with `is_persistent=False`. Home Assistant keeps it across a
restart together with the user's dismissal, but hidden: it comes back with the
first successful update after the restart, if the notice is still in the file
and still applies. Until then (no network, a failed check, an older file) it
stays hidden. A dismissed notice stays dismissed for as long as its card
exists. Anything that removes the card (switching the option off, a 404, the
notice not applying for a while) also removes the dismissal, so the notice
shows again if it comes back. Home Assistant's issue registry keeps, for each
card, its id, when it appeared and whether it was dismissed, until the card is
removed. Repairs of the integration that are not notices (sign-in, quota, stale
data and so on) are never touched; only issue ids that start with `notice_`
are.

Between two updates a card disappears on its own when its notice expires,
without a request.

## The payload

```json
{
  "notices": [
    {
      "id": "update-for-sign-in",
      "severity": "warning",
      "expires": "2026-12-31T00:00:00+00:00",
      "integration_versions": {"min": "5.9.0", "max_exclusive": "5.9.1"},
      "brands": ["volkswagen", "volkswagen_commercial"],
      "title": {
        "en": "Update to 5.9.1 to sign in again",
        "de": "Update auf 5.9.1, damit die Anmeldung wieder geht"
      },
      "description": {
        "en": "Version 5.9.0 cannot sign in to Volkswagen since 2 December.\n\nUpdate to 5.9.1 through HACS and restart Home Assistant.",
        "de": "Version 5.9.0 kann sich seit dem 2. Dezember nicht mehr bei Volkswagen anmelden.\n\nAktualisiere über HACS auf 5.9.1 und starte Home Assistant neu."
      },
      "learn_more_url": "https://github.com/its-me-prash/vwgroup-connect-ha/releases/tag/5.9.1"
    }
  ]
}
```

The signing script adds `issued`. The payload it signs has exactly these two
keys at the top level:

| Key | Rule |
|---|---|
| `issued` | Set by the signing script to the current time in UTC, to the second (`2026-12-03T18:00:00+00:00`). Installations ignore a file older than the newest one they accepted, and refuse one more than a day ahead of their clock. |
| `notices` | A list of at most 20 notices. An empty list removes every notice card. |

The published `notices.json` wraps the payload:
`{"format": 1, "key_id": ..., "payload": <base64 of the payload bytes>, "signature": <base64>}`,
nothing else. The signature covers the payload bytes exactly as they are.

Each notice, nothing else allowed and no `null` values:

| Key | Required | Rule |
|---|---|---|
| `id` | yes | `a-z`, `0-9` and `-`, 1 to 48 characters, unique in the file (two notices with the same id are both dropped). The card's issue id is `notice_<id>`. Keep the id when you correct a notice, so a dismissal carries over; use a new id for a new message. |
| `severity` | yes | `warning` or `error`. |
| `expires` | yes | ISO 8601 with a time zone, after `issued` and at most 60 days after it. The signing script writes it in UTC to the second (`2026-12-31T00:00:00+00:00`). |
| `title` | yes | Language code to text. `en` is required, at most 15 languages, at most 100 characters, no line break. |
| `description` | yes | Same languages rule, at most 1500 characters; a line break is allowed as `\n` only (no `\r`, no tab). |
| `integration_versions` | no | `{"min": ..., "max_exclusive": ...}`, at least one of the two. `min` counts, `max_exclusive` does not. |
| `ha_versions` | no | The same for the Home Assistant version. |
| `brands` | no | Brand keys as in the integration's setup (`audi`, `volkswagen`, `volkswagen_commercial`, `skoda`, `seat`, `cupra`, `volkswagen_na`, `audi_na`, `porsche`, `audi_acpp`, `skoda_official`). The notice applies if any entry has one of them. Without `brands` it applies to every installation. |
| `learn_more_url` | no | Must start with `https://github.com/its-me-prash/vwgroup-connect-ha/`. Printable ASCII only, no query, no percent-encoding, no `.` or `..` segment, no empty path segment except a trailing slash, no user, no port, a fragment only of letters, digits, `_` and `-`, at most 300 characters. |
| `support_email` | no | One address from a fixed allow-list in the integration code (`ALLOWED_SUPPORT_EMAILS` in `notices_feed.py`, currently only `euda-support@cariad.technology`), matched exactly. The integration shows it on the card as a plain `Support: <address>` line. The free-text `@` ban in `title` and `description` stays, so a contact address can reach a card only through this field and only if it is on the list — a signed notice can never place an address of its own. Add an address to the allow-list, in a release, to allow it. |

**Versions always have three parts**: `5.9.0`, not `5.9`. The version
comparison Home Assistant uses treats `5.9` and `5.9.0` as neither smaller,
equal nor larger, so a two-part bound would match nothing reliably and is
rejected. Pre-release suffixes `a`, `b`, `rc` and `.dev` with a number are
allowed (`5.10.0b1`). An installation whose own version cannot be read shows
only notices without a version range.

**Language.** Whether a notice applies depends only on its expiry, the
versions and the brands. The language only picks the text: an installation
takes its Home Assistant language, then the base language (`de-CH` falls back
to `de`), then English. Only a language that has both a title and a
description counts, so title and text never mix languages.

## What a notice may say

- **Only something the user can act on**: update to a version, sign in again,
  change a setting, avoid a known broken version, or report a finding to a
  known support address through `support_email`. No thanks, no requests for
  donations or stars.
- **A support contact only through `support_email`**, never in the text. The
  field takes one address from a fixed allow-list in the integration code, so a
  notice cannot name an address of its own; the `@` character stays forbidden in
  `title` and `description`.
- **Short and dated in the text** where it matters ("since 2 December").
- **Expires within 60 days.** Publish a new file if it still applies.
- **Text without links, images or HTML.** The Repairs dialog renders the
  description as markdown. The rules below keep links, images, HTML and
  placeholders out; simple formatting such as bold or a list is not refused
  and can show in the description. A title or description is refused if it
  contains, as written or in its NFKC form (which folds full-width and other
  look-alike forms):
  - one of the characters `[ ] < > { } & @ \`;
  - `://` or `www.`, in any letter case;
  - a line break, except in a description;
  - a character of the Unicode general categories Cc (control), Cf (format),
    Co (private use), Cs (surrogate), Cn (unassigned), Zl (line separator) or
    Zp (paragraph separator);
  - a Default_Ignorable_Code_Point: U+00AD, U+034F, U+061C, U+115F–U+1160,
    U+17B4–U+17B5, U+180B–U+180F, U+200B–U+200F, U+202A–U+202E,
    U+2060–U+206F, U+3164, U+FE00–U+FE0F, U+FEFF, U+FFA0, U+FFF0–U+FFF8,
    U+1BCA0–U+1BCA3, U+1D173–U+1D17A, U+E0000–U+E0FFF;
  - U+2800, the blank braille pattern.

  Other combining marks (categories Mn and Mc) are allowed. The only link is
  `learn_more_url`, and it can only point into this repository.
- **Characters that Unicode 3.2 already had.** The signing script refuses any
  other character, see below. In practice this rules out most emoji and
  symbols added later, such as ₹.

A notice that breaks a rule is dropped on every installation. The signing
script refuses to sign a file with such a notice, so this is caught before
publishing.

## Signing

The script runs on the signing machine, not in Home Assistant. It needs the
`cryptography` and `awesomeversion` packages; install them in a virtual
environment there:

```
python -m venv ../notices-venv
../notices-venv/bin/pip install cryptography awesomeversion
../notices-venv/bin/python scripts/sign_notices.py --key <private.pem> --key-id k1 payload.json notices.json
```

(On Windows the programs are in `..\notices-venv\Scripts\`.) The script

1. sets `issued` to the current time in UTC, to the second; an `issued` in
   `payload.json` is replaced, and one line on stderr says so,
2. writes every `expires` in UTC, to the second, with `+00:00`
   (`2026-12-31T00:00:00+00:00`), the one form every Python version reads
   alike,
3. checks the result with the same code the integration runs
   (`custom_components/vag_connect/notices_feed.py`) and refuses if a single
   notice would be dropped,
4. refuses a title or description with a character that Unicode 3.2 does not
   assign, in one line naming the notice id and the code point. The
   integration refuses unassigned characters by the Unicode version of the
   Python that Home Assistant runs (Home Assistant 2026.6 to 2026.9 run
   Python 3.13), which can be older than the one signing; every Python also
   carries the Unicode 3.2 tables, so that is the version checked,
5. refuses a key id that is not in `PUBLIC_KEYS` of that file, and a key whose
   public half is not the one published under that id,
6. signs exactly the checked bytes,
7. writes `notices.json`, reads it back and verifies it against the published
   public keys. If that fails, the file is removed and the script exits with 1.

A key protected with a passphrase asks for it on the terminal. No key material
is printed.

## Publishing

The `notices` branch holds nothing but `notices.json`. Use a separate working
tree, so the branch never mixes with code, and remove it after pushing, so the
same commands work the next time.

The first time (`--orphan` needs Git 2.42 or later):

```
git worktree add --orphan -b notices ../vag-notices
cp notices.json ../vag-notices/notices.json
git -C ../vag-notices add notices.json
git -C ../vag-notices commit -m "Notices: <what changed>"
git -C ../vag-notices push -u origin notices
git worktree remove ../vag-notices
```

Every later time, also from another clone:

```
git fetch origin
git worktree add ../vag-notices notices
git -C ../vag-notices pull --ff-only origin notices
cp notices.json ../vag-notices/notices.json
git -C ../vag-notices add notices.json
git -C ../vag-notices commit -m "Notices: <what changed>"
git -C ../vag-notices push origin notices
git worktree remove ../vag-notices
```

GitHub serves raw files with a cache of a few minutes. Together with the
12-hour interval, a notice reaches every installation within about half a day.

**To withdraw every notice**, delete `notices.json` from the `notices` branch.
Every installation answers the 404 by removing all notice cards at its next
update, whatever key signed them. This is the kill switch, and it needs no
key: anyone who can delete the file can withdraw every notice this way. That
is the same reach as withholding a notice, which only needs the same push
access. A signed file with `"notices": []` withdraws every notice as well and
also moves `issued` forward.

## Keys

The public keys are in `PUBLIC_KEYS` in
`custom_components/vag_connect/notices_feed.py`, as base64 of the 32 raw
Ed25519 bytes: `k1`, which signs, and `k2`, the standby. The private keys
belong in encrypted PEM files, kept offline in two copies. They must never be
in the repository, in CI or on a machine that runs Home Assistant.

**Create a key** (with a passphrase):

```
openssl genpkey -algorithm ed25519 -aes-256-cbc -out notices-k3.pem
openssl pkey -in notices-k3.pem -pubout -outform DER | tail -c 32 | base64
```

The second line prints the value for `PUBLIC_KEYS`.

**Backup.** Keep two offline copies of each encrypted PEM file, for example
on two encrypted USB sticks kept in different places, and the passphrase
apart from both. Losing a key is not a disaster, it only means a rotation
(below) before the next notice.

**Rotation** (planned change of key). `k2` ships with every version that has
notices, so moving to it reaches every installation:

1. Sign with `k2` from now on. Installations that have `k2` verify the file
   as before; nothing changes for them.
2. In one release, add a new standby (`k3`) to `PUBLIC_KEYS` and remove `k1`,
   so the release again ships one signing key and one standby.
3. `tests/test_notices_feed.py::test_the_shipped_public_keys_are_at_least_two_real_ed25519_keys`
   expects at least two different keys; no other test names a shipped key id.

Signing with a key that installations do not have yet works only once they
have updated. Until then each of them fails the update, logs one error per
Home Assistant run and keeps its cards as they are.

**Revocation** (a private key may have leaked):

1. Delete `notices.json` from the `notices` branch. Every installation answers
   the 404 by removing all notice cards, also those from a file signed with the
   leaked key.
2. Release a version with the leaked key removed from `PUBLIC_KEYS` and a new
   standby (`k3`, created as above) added, so the release again ships one
   signing key and one standby.
3. Publish the next file signed with the other key. Its `issued` must be later
   than that of every file seen during the incident, or installations that
   accepted one of them ignore it. The signing script stamps the current time,
   and an installation accepts a file up to one day ahead of its clock, so a
   file signed with the leaked key may carry a time up to a day in the future:
   wait until that time has passed before signing.

Installations that have not updated still trust the leaked key until they do.
A leaked key alone is not enough to reach them, though: the file is only read
from the `notices` branch of this repository over HTTPS, so publishing also
needs push access to the repository. Check the branch history and the
repository's access list when a key is in doubt.
