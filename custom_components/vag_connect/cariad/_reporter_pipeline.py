# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reporter Pipeline — shared 1-click bug-discovery workflow.

Companion to ``_unexpected_keys.py`` (Vehicle Data Scout) and
``_error_reporter.py`` (Error Reporter). Both feed into this module's
formatter so the user gets a uniform "Report or Copy" experience for
every kind of finding.

Why this lives here and not in ``repairs.py``:

- ``repairs.py`` is HA-glue and brand-agnostic — it raises auth issues.
  This module knows about *the content* of the repair issue (Markdown
  formatting, GitHub URL building, opt-in payload sizes).
- Pure functions here can be unit-tested without HA — only the
  ``ensure_repair_issue`` helper touches the HA registry.

UX contract (from v1.9.0 README announcement, all 8 languages):

1. HA Repair Notification appears under Settings → System → Repairs
   ("Bell" icon turns red).
2. User clicks "Learn more" → modal with summary + 2 buttons:
      "Report on GitHub" — opens browser at a pre-filled issue URL
      "Copy for Forum/Facebook" — copies a Markdown blurb to clipboard
        (handled in HA frontend via ``learn_more_url`` deep link;
        Markdown is also embedded in the description so users can
        copy-paste manually)
3. NEVER auto-pushes. GDPR / HACS rules / GitHub ToS forbid it.

Privacy guarantee: every value that lands in the report goes through
``mask_vin`` / ``_redact`` / ``mask_value`` in the upstream modules.
This module does NOT mask — it formats already-masked data. If you
ever change that, audit the call sites first.
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import datetime, timezone
from typing import Iterable

import homeassistant.helpers.issue_registry as ir
from homeassistant.core import HomeAssistant

from ..const import DOMAIN
from ._error_reporter import ErrorRecord
from ._unexpected_keys import UnexpectedField, _VIN_RE

# GitHub caps issue-URL query params at ~8KB total. v2.11.4 dropped
# this from 6500 to 4000 because urllib.parse.quote inflates markdown
# bodies ~1.5x (most chars stay literal, but newlines, brackets and
# backticks all expand). Some Chrome / Firefox builds silently drop the
# body param when the FINAL encoded URL crosses 8KB, producing the
# empty-body issues we saw in #409 and #412. 4000 raw → ~6000 encoded
# leaves comfortable headroom.
_GITHUB_BODY_MAX = 4000
# Hard ceiling on the FINAL encoded issue URL. GitHub's backend 414s past ~8 KB,
# but in practice a pre-filled link stopped being submittable well below that
# (a 20-error acpp 401 report at ~7.7 KB couldn't be sent — browser/UI limits
# bite lower than the server's). Cap conservatively: the full report is always
# in Diagnostics, so trimming the pre-filled URL harder costs nothing.
_GITHUB_URL_MAX = 6500

# Repo where users land for crowd-sourced bug reports. Keeping this
# constant means we can swap to a discussions URL later without touching
# the call sites.
_REPO_URL = "https://github.com/its-me-prash/vag-connect-ha"

# Issue IDs in the HA Repair registry. Stable IDs — registry deduplicates
# by (domain, issue_id), so re-raising with the same ID just updates the
# existing card instead of stacking duplicates.
ISSUE_ID_UNEXPECTED_KEYS = "vehicle_data_scout_findings"
ISSUE_ID_ERROR_REPORTER = "error_reporter_findings"


# ── Intentional-skip allowlist — REPAIR suppression, NOT data suppression ──
# Matching findings stay fully Scout-VISIBLE in diagnostics (they remain in
# VehicleData.raw_unmapped_fields → the raw_api_fields sensor, and in the
# coordinator's unexpected_findings count) but are kept OUT of the user-facing
# Scout repair, so they stop prompting every reporter to hand-file the same
# already-investigated issue. Distinct from EXPECTED_KEYS / EU-DA first()-reclaim,
# which remove the field from raw_unmapped_fields entirely — these must NOT be
# data-suppressed (scope_potential_total is intentionally-unmapped-but-visible per
# _eu_data_act.py; the ownerless openings are kept Scout-visible per #1100).
# Spam so far: scope_potential_total → #1151/#1156/#1164/#1166/#1167;
#              c0bb1348/d5dc7c87 → #1140/#1149/#1152/#1161/#1168;
#              *.is_set → #465/#1216 (and every EU-DA portal car).
# ``is_set`` is the EU-DA envelope "is this field populated" boolean that rides
# alongside many fields (mileage.is_set, hvbatterytemperature.is_set, trunk.is_set
# …). It carries no value we surface (absence is already ``None``), and the leaf
# match here catches every ``*.is_set`` in one entry, so no portal car keeps
# getting prompted to file it. Stays Scout-visible in diagnostics like the rest.
#
# Re-examined against the full official V6.0 dictionary (2026-07-24) — every skip
# is now GROUNDED as genuinely-unmappable, not merely "unknown", so none can be
# promoted to a mapped entity:
#   • scope_potential_total (3c691e30) — V6.0: "only interpreted by zFDI for
#     vehicles of PPE platform"; an internal engineering TSS-ID (unit/type "-"),
#     not a user-facing datum. Correctly stays unmapped.
#   • is_set — envelope populated-flag; V6.0 has no standalone entry, it's plumbing.
#   • c0bb1348 / d5dc7c87 — V6.0 gives EVERY nameable opening its own UUID (doors,
#     tailgate, bonnet, sunroof, windows, tank flap a0736cf5, charge-plug flaps
#     33bf521d/7e50ef29 …) yet still lists these two as bare "Opening status" with
#     no body part — so even the complete dictionary can't say which opening they
#     are. They remain Scout-visible on the generic ``open`` leaf; a reporter who
#     can identify the physical opening on their car still gets us there.
_SCOUT_REPAIR_SKIP_LEAVES: frozenset[str] = frozenset({
    "scope_potential_total",
    "is_set",
    # #1757 (and #1164, which carried all four in one payload) — the field
    # catalogue gives these three no meaning and no unit at all: they are
    # zFDI/PPE-only placeholders, and every sample so far is an empty string.
    # Skipping the REPAIR is not suppression — they stay in
    # raw_unmapped_fields and on the raw-fields sensor, so a PPE car that one
    # day delivers a real value is still discoverable. Same reasoning as
    # scope_potential_total above, which carries a byte-identical catalogue
    # entry.
    "first_active_consumer_",
    "second_active_consumer_",
    "third_active_consumer_",
    # #1831 (@Dirk-fs), #1838 and #1861 (@sssfamilientermine-wq) — the SAME
    # field raised the repair three times, on volkswagen, on an ID.7 Tourer GTX
    # and on a CUPRA Tavascan, and three people were asked to hand-file it.
    #
    # Grounded before suppressing anything: the catalogue has zero names
    # containing "jobstatus", "job_status" or "job status" (control: "mileage"
    # matches, so the search works), nothing in _eu_data_act.py maps or
    # allowlists it, and lookup("eu_data_act.jobStatus") is None under both the
    # shipped and the #1899 lookup. It is genuinely unmapped, not merely
    # unrecognised by a broken lookup.
    #
    # REPAIR-skipped and deliberately NOT added to _ENVELOPE_NOISE_LEAVES,
    # which would drop it from raw_unmapped_fields altogether. The samples are
    # ``JOBSTATUS_FLASHING`` and ``JOBSTATUS_DONE``, and those read two ways: a
    # portal export-job envelope status (plumbing, like auth_level) or a
    # software-flash job actually running on the car (a real signal worth an
    # entity). I cannot tell which from three samples, and the two readings
    # call for opposite actions — so stop the nagging and keep the data
    # visible, which leaves the question answerable instead of closing it by
    # deletion. #1831 stays open as the mapping question.
    "jobstatus",
    # #1979 (@mkevenaar) — UDS DID 0x3504 "Life Cycle Data 5 Generation 2", also
    # seen on CUPRA (#1873); dupes #1987/#1989, and #2041/#2043 re-file the
    # identical leaf every poll. The EU-DA dictionary lists it with no unit and a
    # description that only repeats the name. @mkevenaar decoded the value: a
    # base64-JSON envelope wrapping ten raw 40-byte hex records
    # (Param_LifeC0501..0510) with no field structure — a decoded meaning would be
    # a guess, which is exactly what this project does not do. So the raw value
    # stays on the raw_api_fields sensor (as an ATTRIBUTE, never a state: the
    # ~2.8k-char blob is far over HA's 255-char state limit), and only the
    # per-poll repair is skipped. Keyed to this exact DID leaf, not the
    # LL_GatewUDS family: the tyre-pressure DIDs 0x4E94–0x4E97 were MAPPED as
    # unitless diagnostics, so a different DID must still surface for mapping.
    "ll_gatewuds_readdatabyidentmeasuvalue_life cycle data 5 generation 2_0x3504",
    # #2078 (and #2081, #2088, #2095) — ``charging.chargingBidirectionalSettings``
    # on the brand API's ``selectivestatus`` read: four hand-filed copies of one
    # finding in two days, all on 5.3.0, where the browser sign-in put more Audi
    # entries on that read.
    #
    # Filing it again cannot move the mapping forward. The Scout does not
    # recurse into an unknown container and samples a dict by its shape, so
    # every copy says ``{1 keys}`` and none says WHICH key. The inner key is
    # in the diagnostics download of the integration ENTRY instead: its raw
    # ``selectivestatus`` section keeps field names, and that is the evidence
    # asked for on #2078. The download of a single car does not carry it — the
    # raw section is account-scoped and is dropped from a per-car file.
    #
    # What this skip does and does not do — it differs from the entries above:
    #   * only the per-poll REPAIR stops. The finding is still detected and
    #     stays in ``unexpected_findings``, so it is still in diagnostics and
    #     on the observer sensor;
    #   * it is NOT on the raw_api_fields sensor and never was — that sensor
    #     reads ``raw_unmapped_fields``, which only the EU-DA portal channel
    #     writes;
    #   * the meaning is not guessed. The name suggests bidirectional-charging
    #     settings; a name is not evidence, so nothing is mapped.
    #
    # Deliberately NOT listed in EXPECTED_KEYS to "reveal" the key: the Scout
    # would then descend and report the inner key as part of the PATH, and
    # paths are published unmasked — an identifier-shaped key would go out
    # verbatim. #2078 stays open as the mapping question.
    "chargingbidirectionalsettings",
    # #2544/#2545/#2556/#2560 — the per-timer ``timer_uuid`` of the 2026-12-15
    # array dialect (``profile_state_report.profiles.[*].timers.[*].timer_uuid``).
    # 5.13.1 deliberately kept it Scout-visible under the no-suppression policy,
    # but once 5.13.1 consumed its mappable siblings it was all that was left, so
    # each poll filed a "1-2 new field(s)" card (#2556 and #2545 were NOTHING but
    # this UUID). It differs from the ``open`` leaf above in the one way that
    # matters here: ``open`` is an unidentified real opening a reporter could
    # still place on their car, whereas a timer UUID is an opaque key that can
    # never become a sensor — so repair-skipping it loses no discoverability.
    # It stays in raw_unmapped_fields and diagnostics (test_1816), so a value
    # that ever turns addressable is still found. (``profile_uuid`` needs no
    # entry: 5.13.0's residual per-profile sweep already consumes it, so it never
    # reaches the Scout.)
    "timer_uuid",
    # #1972 (@RWSF74) — ``capacity_measurement_data``, the portal's fuel-tank
    # level in percent (dictionary-identified; the name is present in
    # eu_data_dictionary.json). The only car to send it so far is a
    # battery-electric e-tron S, where the sample is ``1`` — a tank percentage
    # has no meaning on a car with no tank, so it must NOT become a 1 % fuel
    # sensor there. Mapping it safely needs one combustion / PHEV report that can
    # be checked against the car's own gauge, and none has arrived (a tracker
    # search finds the field only on #1972). Repair-skipped so a BEV stops
    # nagging for an already-known-useless reading; it stays in
    # raw_unmapped_fields and #1972 stays open as the combustion-validation
    # question, so a combustion value is still captured in a user's diagnostics.
    "capacity_measurement_data",
})
# Substring match on the (masked) sample: #1100's UUID annotation rides in the
# value as ``... (uuid c0bb1348)``; keying on the UUID (not the eu_data_act.open
# PATH) preserves discovery — a genuinely-new opening UUID on the same leaf still
# raises the repair.
# #2204 — the annotation names only the keys of the points that sent the value a
# row shows, under any row name (the container-qualified spelling included). So
# the skip follows the shown value. A row is skipped only when every key it
# names is one of these two: when another opening point sent the same value, its
# key stands next to them and the row raises the repair, as the first paragraph
# above promises. The earlier rule, a plain substring test, skipped it. A row
# whose annotation cannot be read (cut off by the 80-character mask, or a
# brand-API finding without one) keeps that substring test. The Scout keeps the
# first sample of a row until the entry is reloaded or Home Assistant restarts
# (coordinator.py, per_vin.setdefault), so that sample decides.
_SCOUT_REPAIR_SKIP_UUIDS: frozenset[str] = frozenset({
    "c0bb1348", "d5dc7c87",
    # #2341 (@AustrixDev) — the plain ``battery_level`` pair on an ID.7 Tourer
    # Pro S: ``battery_level.value`` (c1d683ea) and ``battery_level.state``
    # (e5576502 / fd29e293). These are DISTINCT UUIDs from the mapped traction
    # SoC ``battery_level_HV`` (ac1108b1 / 2a9de7f7) and from the mapped 12V/aux
    # battery (bem_level, LvsocValue fa91cac5, voltage_12v), and the UUIDs are
    # absent from the shipped dictionary, so the name alone cannot say whether a
    # value of 43 is a charge level, a target or something separate. Keyed by
    # UUID, NOT the generic ``value`` / ``state`` leaf that many fields share.
    # The reporter was asked for an app charge-level / target / range comparison
    # that would settle it; until it arrives the field is genuinely unidentified.
    # Repair-skipped only — it stays in raw_unmapped_fields, #2341 stays open as
    # the mapping question, and it never aliases the UUID-grounded
    # state_of_charge.
    "c1d683ea", "e5576502", "fd29e293",
})
# The keys of the annotation at the end of a masked sample: ``"false (uuid
# c0bb1348, deadbeef)"`` (mask_value wraps a string in quotes).
_ANNOTATION_KEYS_RE = re.compile(r"\(uuid ([0-9a-f]{8}(?:, [0-9a-f]{8})*)\)\"?$")


def _is_scout_repair_skipped(f: UnexpectedField) -> bool:
    """True if a finding is known/intentionally-unmapped and must not spawn the
    user-facing Scout repair. The finding itself is untouched: an EU-DA leaf
    stays in raw_unmapped_fields, a brand-API one in unexpected_findings."""
    # #1831 — matched case-insensitively. The portal spells this one
    # ``jobStatus`` while every entry in the set above is lower case, so an
    # exact match would have skipped nothing and the nagging would have carried
    # on with a set that LOOKED like it covered the field. The envelope-noise
    # check in _eu_data_act.py already lowercases its leaf; this one did not.
    if f.path.rsplit(".", 1)[-1].lower() in _SCOUT_REPAIR_SKIP_LEAVES:
        return True
    sample = f.sample_masked or ""
    named = _ANNOTATION_KEYS_RE.search(sample)
    if named:
        return set(named.group(1).split(", ")) <= _SCOUT_REPAIR_SKIP_UUIDS
    return any(u in sample for u in _SCOUT_REPAIR_SKIP_UUIDS)


# ---------------------------------------------------------------------------
# Privacy guard — the model-name choke point
# ---------------------------------------------------------------------------


def _safe_model(model: str | None, *, vin: str | None = None) -> str | None:
    """Return a privacy-safe model name, or ``None`` to omit it entirely.

    The model is meant to be a *generic* label like ``"ID.4"`` — fine to put
    in a public GitHub issue title/body. But for some brands (notably Audi,
    whose CARIAD/myAudi vehicle list ships the VIN as the vehicle "name" when
    the owner never renamed the car) the value we receive is the raw 17-char
    VIN — a privacy-sensitive identifier that ties to registration and
    ownership records. The footer claims "VINs masked to last 6 chars", so a
    full VIN leaking through the title/model bypasses that guarantee.

    This is the single choke point every report flows through, and against a
    VIN the guard here is bulletproof regardless of how the upstream resolved
    the model. It is NOT a general guarantee that the value is generic, which
    the enumeration below makes plain: anything that is not VIN-shaped passes
    through unchanged, a freely chosen vehicle name included.

    That gap is live. api/vw_eu.py keeps the owner-set nickname out of the
    model slot for VW and Audi, but api/skoda_official.py assigns
    ``d.model = v.get("name")``, and that endpoint documents the field as the
    user-defined vehicle name. So a name an owner typed can still reach a
    public issue title by that path, and it will not be stopped here. Widening
    this function is the obvious move and the wrong one until somebody decides
    what to do about the ambiguity at source: the same field carries the model
    for every owner who never renamed the car, so filtering it blind costs them
    their model line.

    - empty / whitespace-only  → ``None`` (caller omits the line)
    - contains a VIN substring (17-char VIN charset, any case) → ``None``
    - equals this vehicle's VIN (case-insensitive) → ``None``
    - anything else → the trimmed model, passed through unchanged

    We *omit* rather than mask-to-6: a 6-char VIN tail is not a "model" and
    would only confuse triage. The brand alone is enough to scope the issue,
    and the per-record masked VIN (``r.vin_masked``) still gives a maintainer
    a disambiguator inside the body.
    """
    if not model:
        return None
    trimmed = model.strip()
    if not trimmed:
        return None
    if vin and trimmed.upper() == vin.strip().upper():
        return None
    # Catch an embedded VIN in ANY case — a suffixed "<VIN> Quattro" or a
    # lowercased VIN — via search()+upper(), not an all-or-nothing uppercase
    # fullmatch (a model containing a full 17-char VIN is never legitimate).
    if _VIN_RE.search(trimmed.upper()):
        return None
    return trimmed


# ---------------------------------------------------------------------------
# Markdown formatters — pure functions, easy to unit-test
# ---------------------------------------------------------------------------


_SCOUT_LABELS = ("auto-scout",)


def _scout_title(count: int, brand: str, model: str | None) -> str:
    safe_model = _safe_model(model)
    brand_model = f"{brand} {safe_model}" if safe_model else brand
    return f"[Vehicle Data Scout] {count} new field(s) on {brand_model}"


def _compact_findings(findings: list[UnexpectedField]) -> list[str]:
    """Group paths by endpoint and parent, keeping each already-masked sample."""
    def cell(text: str) -> str:
        # Keep arbitrary field names and samples inside the Markdown fence.
        return " ".join(text.splitlines()).replace("`", "'")

    groups: dict[str, dict[str, list[str]]] = {}
    for finding in findings:
        parent, _, name = finding.path.rpartition(".")
        fields = groups.setdefault(finding.endpoint, {}).setdefault(parent, [])
        fields.append(f"{cell(name)} {cell(finding.sample_masked or '')}".rstrip())

    lines = ["Fields and masked samples by endpoint", "", "```"]
    for endpoint, parents in groups.items():
        lines.append(f"[{cell(endpoint)}]")
        for parent, items in parents.items():
            prefix = f"{cell(parent)}: " if parent else ""
            lines.append(prefix + ", ".join(items))
    lines.append("```")
    return lines


def build_unexpected_keys_report(
    findings: Iterable[UnexpectedField],
    *,
    brand: str,
    model: str | None = None,
    model_year: int | None = None,
    firmware: str | None = None,
    integration_version: str = "",
) -> str:
    """Format Vehicle Data Scout findings as a copy-pasteable Markdown body.

    Layout matches the issue templates so a maintainer can triage in one
    glance:

    - context block (brand / model / model year / firmware / version)
    - one row per finding, grouped by endpoint and path if the link would be truncated
    - a privacy note at the bottom so the reporter knows what was stripped

    The output is intentionally short and table-friendly — Facebook /
    forum users paste it as-is. Markdown also renders cleanly on GitHub.
    """
    findings_list = list(findings)
    if not findings_list:
        return ""

    model = _safe_model(model)

    lines: list[str] = []
    lines.append(f"## Vehicle Data Scout — {len(findings_list)} new field(s)")
    lines.append("")
    lines.append(f"- **Brand:** `{brand}`")
    if model:
        lines.append(f"- **Model:** `{model}`")
    if model_year is not None:
        lines.append(f"- **Model year:** `{model_year}`")
    if firmware:
        lines.append(f"- **Firmware:** `{firmware}`")
    if integration_version:
        lines.append(f"- **Integration:** `vag_connect {integration_version}`")
    lines.append(
        f"- **Reported at:** `{datetime.now(tz=timezone.utc).isoformat(timespec='seconds')}`"
    )
    lines.append("")
    table_start = len(lines)
    # b1/A3 — annotate each finding with the official EU Data Act spec name
    # when the path identifies a known field UUID. Turns an opaque UUID into a
    # human field name in the bug report (and is the same dictionary the raw
    # field discovery uses). Enrichment only — never fails the report.
    from .auth import eu_data_dictionary as _dd  # noqa: PLC0415
    lines.append("| Path | Spec field (official) | Sample (masked) | Endpoint | First seen |")
    lines.append("|---|---|---|---|---|")
    for f in findings_list:
        # Pipe characters in any cell would break the Markdown table.
        # Replace defensively — the masking layer never produces them
        # but a future regex change might.
        path = f.path.replace("|", "\\|")
        spec = (_dd.describe(f.path) or "—").replace("|", "\\|")
        sample = (f.sample_masked or "").replace("|", "\\|")
        endpoint = (f.endpoint or "").replace("|", "\\|")
        first_seen = f.first_seen_at or ""
        lines.append(f"| `{path}` | {spec} | `{sample}` | `{endpoint}` | {first_seen} |")
    table_end = len(lines)
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(
        # The promise below is about what WE generate, and it holds: the
        # per-record VIN is masked and _safe_model refuses a model field
        # that contains one. But it prints directly above the box people
        # drag a file into, so it read as covering those too. Measured on
        # the live tracker: 6 of 58 open issues carried a full VIN, every
        # one inside the filename of a portal export someone attached.
        "_Privacy: VINs masked to last 6 chars, GPS rounded to 1 decimal, "
        "userIDs/JWTs/emails stripped. No raw API response is included. "
        "A file you attach yourself is not covered by this: a portal export is named with your full VIN, so rename it first if you would rather not publish it._"
    )
    body = "\n".join(lines)
    title = _scout_title(len(findings_list), brand, model)
    if (
        len(body) <= _GITHUB_BODY_MAX
        and len(_issue_url(title, body, _REPO_URL, _SCOUT_LABELS)) <= _GITHUB_URL_MAX
    ):
        return body

    # Keep the header and privacy note. The URL builder still enforces both
    # limits if even the compact representation is too large.
    lines[table_start:table_end] = _compact_findings(findings_list)
    return "\n".join(lines)


def build_error_report(
    records: Iterable[ErrorRecord],
    *,
    brand: str,
    model: str | None = None,
    integration_version: str = "",
) -> str:
    """Format Error Reporter records as a copy-pasteable Markdown body.

    One section per error — exception type as a heading, then a fenced
    code block with the message + truncated traceback. The maintainer
    needs the traceback to find the call site; the user has already had
    it scrubbed of tokens by ``_redact`` upstream.
    """
    records_list = list(records)
    if not records_list:
        return ""

    model = _safe_model(model)

    lines: list[str] = []
    lines.append(f"## Error Reporter — {len(records_list)} recent error(s)")
    lines.append("")
    lines.append(f"- **Brand:** `{brand}`")
    if model:
        lines.append(f"- **Model:** `{model}`")
    if integration_version:
        lines.append(f"- **Integration:** `vag_connect {integration_version}`")
    lines.append(
        f"- **Reported at:** `{datetime.now(tz=timezone.utc).isoformat(timespec='seconds')}`"
    )
    lines.append("")

    for idx, r in enumerate(records_list, start=1):
        lines.append(f"### {idx}. `{r.exception_type}` at {r.timestamp}")
        # #1808 — a persistent failure is now one record with a count,
        # so say how persistent it is instead of hiding it in the buffer.
        if getattr(r, "repeat_count", 1) > 1:
            lines.append(
                f"- **Seen:** {r.repeat_count} times in a row "
                "(the timestamp above is the first occurrence)"
            )
        if r.endpoint:
            lines.append(f"- **Endpoint:** `{r.endpoint}`")
        rec_model = _safe_model(r.model)
        if rec_model:
            lines.append(f"- **Model:** `{rec_model}`")
        if r.model_year is not None:
            lines.append(f"- **Model year:** `{r.model_year}`")
        if r.firmware:
            lines.append(f"- **Firmware:** `{r.firmware}`")
        if r.vin_masked:
            lines.append(f"- **VIN:** `{r.vin_masked}`")
        lines.append("")
        lines.append("```")
        lines.append(r.message_masked or "(no message)")
        if r.traceback_masked:
            lines.append("")
            lines.append(r.traceback_masked.rstrip())
        lines.append("```")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(
        "_Privacy: VINs masked, Bearer/JWT/UUID/email tokens stripped from "
        "messages and tracebacks. No credentials are included. "
        "A file you attach yourself is not covered by this: a portal export is named with your full VIN, so rename it first if you would rather not publish it._"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# GitHub URL builder — pure function
# ---------------------------------------------------------------------------


def _issue_url(title: str, body: str, repo_url: str, labels: tuple[str, ...]) -> str:
    """Encode the complete issue link before applying either size limit."""
    params = [("title", title), ("body", body)]
    if labels:
        params.append(("labels", ",".join(labels)))
    qs = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"{repo_url.rstrip('/')}/issues/new?{qs}"


def github_issue_url(
    title: str,
    body: str,
    *,
    repo_url: str = _REPO_URL,
    labels: tuple[str, ...] = (),
    body_max: int = _GITHUB_BODY_MAX,
) -> str:
    """Build a pre-filled GitHub issue URL.

    Truncates the body if it would push past the URL limit (browsers
    silently drop everything past ~8KB, and GitHub's own backend rejects
    longer query strings with a 414). When truncation kicks in we append
    a marker so reviewers know there's more locally.

    The URL is safe to feed straight into ``learn_more_url`` on a HA
    repair issue, or to print and copy to clipboard.

    The cap is on the FINAL ENCODED url, not the raw body: url-encoding a
    traceback-heavy body inflates it far more than the ~1.5x a prose body
    costs (paths, ``^^^^`` carets, newlines, brackets and spaces all become
    ``%XX``), so a raw-length cap alone could still produce an un-submittable
    URL — a 20-error acpp 401 report did exactly that. We truncate on the raw
    length first (cheap), then shrink until the encoded URL is safely under
    GitHub's ~8 KB ceiling.
    """
    marker = (
        "\n\n_… truncated — full report available via "
        "Settings → Devices → VW Group Connect → Diagnostics._"
    )

    def _build(text: str) -> str:
        return _issue_url(title, text, repo_url, labels)

    truncated = len(body) > body_max
    if truncated:
        body = body[: body_max - len(marker)]
    url = _build(body + (marker if truncated else ""))
    # Encoded-length backstop: shrink the body geometrically until the whole
    # URL fits under _GITHUB_URL_MAX. Converges in a few passes; the floor guard
    # stops it if even a minimal body + a long title would overflow.
    while len(url) > _GITHUB_URL_MAX and len(body) > 200:
        body = body[: int(len(body) * 0.85)]
        truncated = True
        url = _build(body + marker)
    return url


# ---------------------------------------------------------------------------
# HA Repair-issue glue — only function in this module that touches HA
# ---------------------------------------------------------------------------


def ensure_unexpected_keys_issue(
    hass: HomeAssistant,
    *,
    entry_id: str,
    findings: Iterable[UnexpectedField],
    brand: str,
    model: str | None = None,
    model_year: int | None = None,
    firmware: str | None = None,
    integration_version: str = "",
) -> None:
    """Create or refresh the Vehicle Data Scout repair issue for one entry.

    Called from the coordinator after each successful poll *only* when
    new findings have been added since the last call. The HA registry
    deduplicates by ``(DOMAIN, issue_id)`` — re-raising with the same ID
    just refreshes the card.

    If ``findings`` is empty we delete the existing issue (the user
    cleared the buffer, or the API surface stabilised).

    ``learn_more_url`` points to a pre-filled GitHub issue URL so
    "Learn more" in the HA UI sends the user straight into a 1-click
    report. The Markdown body is also embedded in the description so
    Facebook/forum users can copy-paste without leaving HA.
    """
    # Drop the intentional-skip set from the REPAIR only (they stay in
    # raw_unmapped_fields / diagnostics) — no more per-user spam for
    # scope_potential_total / c0bb1348 / jobStatus.
    #
    # Materialised, because the two cases below have to be told apart and
    # ``findings`` may be a one-pass iterable.
    all_findings = list(findings)
    findings_list = [f for f in all_findings if not _is_scout_repair_skipped(f)]
    issue_id = f"{entry_id}_{ISSUE_ID_UNEXPECTED_KEYS}"

    if not findings_list:
        # #1831 — these were one branch and they are not the same thing.
        #
        # Nothing found at all: the surface stabilised or the user cleared the
        # buffer, the card is stale, delete it.
        #
        # Findings exist but every one is repair-skipped: the card must not
        # appear, and it must not be DELETED either. HA's
        # ``async_delete_issue`` pops the whole registry entry, and the
        # dismissal lives on that entry as ``dismissed_version`` — so deleting
        # throws away the user's "ignore", and the next poll that turns up one
        # mappable field raises a fresh, un-ignored card. A field that keeps
        # reappearing therefore kept re-nagging someone who had already said
        # no. A refresh is safe (``async_get_or_create`` replaces the entry
        # without touching ``dismissed_version``); only the delete is not.
        if all_findings:
            return
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return

    body = build_unexpected_keys_report(
        findings_list,
        brand=brand,
        model=model,
        model_year=model_year,
        firmware=firmware,
        integration_version=integration_version,
    )
    url = github_issue_url(
        _scout_title(len(findings_list), brand, model),
        body,
        # auto-scout is the label that EXISTS (scout_report.yml declares it, and
        # it is applied server-side when the form is used); the old
        # "vehicle-data-scout" matched no repo label, and the "Learn more"
        # pre-fill bypasses the form so the label was never applied. GitHub also
        # drops ?labels= for reporters without triage rights, so the real
        # backstop is .github/workflows/scout-labeler.yml (title-based); this
        # pre-fill just gets it right for maintainers.
        labels=_SCOUT_LABELS,
    )

    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="vehicle_data_scout_findings",
        translation_placeholders={
            "brand": brand,
            "count": str(len(findings_list)),
        },
        learn_more_url=url,
    )


def ensure_error_reporter_issue(
    hass: HomeAssistant,
    *,
    entry_id: str,
    records: Iterable[ErrorRecord],
    brand: str,
    model: str | None = None,
    integration_version: str = "",
) -> None:
    """Create or refresh the Error Reporter repair issue for one entry.

    Mirrors ``ensure_unexpected_keys_issue`` but for runtime exceptions.
    Severity is ERROR (vs WARNING for unexpected keys) — runtime errors
    likely mean a feature is broken, not just unmapped.

    ``records`` is the *current* ring buffer contents — caller passes
    ``buffer.records`` directly. Empty buffer → issue is deleted.
    """
    records_list = list(records)
    issue_id = f"{entry_id}_{ISSUE_ID_ERROR_REPORTER}"

    if not records_list:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return

    body = build_error_report(
        records_list,
        brand=brand,
        model=model,
        integration_version=integration_version,
    )
    safe_model = _safe_model(model)
    brand_model = f"{brand} {safe_model}" if safe_model else brand
    url = github_issue_url(
        f"[Error Reporter] {len(records_list)} recent error(s) on {brand_model}",
        body,
        labels=("error-reporter", brand),
    )

    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="error_reporter_findings",
        translation_placeholders={
            "brand": brand,
            "count": str(len(records_list)),
        },
        learn_more_url=url,
    )
