# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-brand screen presets for the companion (ADB) channel — v3.0.0-alpha.

A preset says how to find a value or a button in one brand's app: which node in
the accessibility tree, and how to turn its text into a number or a bool. The
selector is deliberately layered so it survives small app changes:

1. ``resource_id`` — the most stable handle when the app assigns one.
2. ``content_desc_re`` — the accessibility description, next most stable.
3. ``label_re`` + ``value_from`` — find a known localized label node, then read
   the value from that node's text or a sibling. This is the fallback the
   prior-art projects rely on, and it is why the app language must be German or
   English for now.

HONESTY: only ``volkswagen`` is verified against a real device (a Golf GTE).
The other four are ``verified=False``. Their selectors are seeded from what the
decoded apps and the VW shape suggest, but they are NOT confirmed. An unverified
preset is allowed to read (a wrong read is a wrong number, recoverable) but must
never write (a wrong tap is a physical action on the car). ``CompanionChannel``
enforces that; see ``BrandPreset.writable``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Literal

# The app's plural resources spell small counts out ("One hour and. 40 minutes
# of charging time left", "Zero hours and", VW 4.6.4 / 4.3.2). Words map to
# their value; anything else in a count slot must be digits.
_COUNT_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "null": 0, "eine": 1, "einer": 1, "ein": 1, "eins": 1, "zwei": 2, "drei": 3,
    "vier": 4, "fünf": 5, "sechs": 6, "sieben": 7, "acht": 8, "neun": 9,
    "zehn": 10, "elf": 11, "zwölf": 12,
}
_COUNT_RE = r"(?:\d{1,4}|\b(?:" + "|".join(sorted(_COUNT_WORDS, key=len, reverse=True)) + r")\b)"


@dataclass(frozen=True)
class FieldSelector:
    """How to locate one value in the accessibility tree and parse it.

    At least one of ``resource_id`` / ``content_desc_re`` / ``label_re`` must be
    set. They are tried in that order; the first that hits wins.
    """

    target: str  # the VehicleData field this fills, e.g. "battery_soc"
    resource_id: str | None = None
    content_desc_re: str | None = None
    label_re: str | None = None
    # v2.26.0 (#968) — split-node apps. Some apps (My CUPRA) render a value and
    # its unit as SEPARATE text nodes with NO label sentence: "51" then "%",
    # "182" then "KM". ``unit_re`` matches the UNIT node's text exactly; the
    # value taken is the nearest preceding bare-number node. This is the only
    # way to read those apps, which carry neither content-desc sentences nor a
    # localized label next to the number.
    unit_re: str | None = None
    # v4.4.0 — geometric fallback for a value the app renders with NO label of
    # any kind. The climate detail's target temperature is the case: it is a
    # bare number drawn in the middle of the temperature dial, with no
    # resource-id, no description and nothing next to it to anchor on. Names
    # the container's resource-id; the value taken is the numeric text node
    # inside it that sits nearest the container's horizontal centre.
    centre_of_rid: str | None = None
    # v4.4.0 (#968, live 4.3.2 dump) — a settings switch carries its state in
    # the node's ``checked`` attribute, not in any text: the row's text says
    # what the switch IS ("Window heating"), never whether it is on. Names the
    # switch's resource-id; the value resolves to the literal "true"/"false",
    # which ``bool_switch`` turns into a real boolean.
    checked_of_rid: str | None = None
    # A control whose resource-id IS its state. The climate sheet's call to
    # action is ``cta_start`` while idle and ``cta_stop`` while climatisation
    # runs (#968, @plainmad idle/active Mk8 dumps; @gszigethy Tiguan), so the
    # id's presence is the most language-independent state signal on the
    # screen. Resolves to ``present_value`` when a node with this id exists.
    present_rid: str | None = None
    present_value: str = "true"
    # #968 (We Connect 4.12.3) — the call to action has no id of its own any
    # more: a clickable Compose view with a bare "Start" label sits inside
    # ``cta_button_compose_view``. Names that container; the raw value is the
    # text of every node fully inside it, so the parse decides what the label
    # proves (see ``clima_cta_idle_off``).
    text_in_rid: str | None = None
    # When matched via ``label_re``, where the value text comes from:
    #   "self"    → the label node's own text (e.g. "Ladung 74 %")
    #   "sibling" → the next sibling node's text (label and value are separate)
    value_from: str = "self"
    # Turns the raw on-screen text into the typed value. Defaults to a plain
    # string; the channel applies the field's own coercion on top.
    parse: str = "str"  # str, percent, int_km, range_km, bool_charging, kw, bool_locked, bool_ignition, hm_minutes


def _version_key(version: str) -> tuple[int, ...] | None:
    """"4.6.4" -> (4, 6, 4); None for a version that is not dotted numbers."""
    try:
        return tuple(int(part) for part in version.strip().split("."))
    except ValueError:
        return None


def app_version_covered(
    live: str | None, verified: str | tuple[str, ...] | None
) -> bool:
    """True when the live app is a verified build or newer than all of them.

    2026-10-07 — an app update used to switch every tap off until someone
    listed the new version. Nav reads find each control on screen by resource
    id or the app's own label, and a missing one stops the walk instead of
    tapping blind, so a newer build is allowed for READS; an unknown OLDER
    build (or an unreadable version) stays blocked. Writes use
    ``app_version_listed`` instead (maintainer rule 9).
    """
    if live is None or not verified:
        return False
    want = (verified,) if isinstance(verified, str) else tuple(verified)
    if live in want:
        return True
    key = _version_key(live)
    known = [k for k in (_version_key(v) for v in want) if k is not None]
    return key is not None and bool(known) and key > max(known)


def app_version_listed(
    live: str | None, verified: str | tuple[str, ...] | None
) -> bool:
    """True only when the live app is one of the verified builds.

    Maintainer rule 9: commands, Save taps and the sync are pinned to the
    builds they were verified on. The charge slider and the climate dial are
    walked with geometry measured on those builds, so a newer layout could put
    the taps on the wrong step; a newer build keeps reads but not writes.
    """
    if live is None or not verified:
        return False
    return live in ((verified,) if isinstance(verified, str) else tuple(verified))


@dataclass(frozen=True)
class ActionSelector:
    """How to find a button to tap for a write action."""

    action: str  # logical action name, e.g. "start_climate"
    resource_id: str | None = None
    content_desc_re: str | None = None
    label_re: str | None = None
    # Some actions need to navigate to a screen first (tab labels, in order).
    nav_labels: tuple[str, ...] = ()
    # v4.4.0 — scroll the current screen up before looking for this control.
    # The MEB overview puts Vehicle Health and Settings below the fold, so
    # without this the walk correctly refuses to tap a control it cannot see,
    # and correctly never gets there either.
    scroll_first: bool = False
    # v4.4.0 — tap a point INSIDE the matched node rather than its centre,
    # given as (x, y) fractions of the node's own box. The map is the case
    # that needs it: the parked-car marker is not in the accessibility tree at
    # all, so the only way to open it is to tap where the app draws it inside
    # the map view. A fraction is device-independent; a pixel is not.
    tap_fraction: tuple[float, float] | None = None
    # A command may be behind a detail sheet. Reuse the nav-read group so
    # commands and reads share the confirmed path and return depth.
    nav_read: str | None = None
    # Read compatibility does not establish command compatibility.
    app_versions: tuple[str, ...] | None = None
    # #968 (We Connect 4.12.3) — the climate sheet's Settings row lost its id
    # and sits in ``clima_menu_card_compose_view`` next to a row that is not
    # clickable. Names that container; it matches only when EXACTLY ONE enabled
    # clickable node lies fully inside it, or two stacked rows of one width, of
    # which it takes the lower. Any other second control is never guessed at.
    clickable_in_rid: str | None = None


@dataclass(frozen=True)
class NavReadSelector:
    """v2.26.0 (C9, ckomma-grounded) — read values that live on a DETAIL screen.

    Some values are not on the overview at all: on the verified VW app the
    charge target, remaining time and live power are behind the range/charge
    tile (ckomma's ``set_charging`` reaches them by tapping ``range_tile`` and
    reading the charge-detail narration). This selector says how to open that
    detail (``tile``) and which values to read once there (``values``).

    A nav-READ still taps FORWARD, so it is gated exactly like a write on the
    verified preset + matching app version (``CompanionChannel.nav_reads_enabled``)
    — a wrong tile tap is as bad as a wrong command. It is NOT gated on
    ``writable``: reading the charge target is allowed even while command
    entities are quarantined. The channel always returns to the overview (BACK)
    afterwards so the next plain read sees the main screen.

    v4.4.0 — some values sit more than one tap deep (the MEB/ID app keeps the
    odometer on a Vehicle Health screen and the parking position behind
    navigation → share). ``steps`` generalises ``tile`` to an ordered PATH of
    taps; ``tile`` remains the one-step spelling and is used when ``steps`` is
    empty. ``back_presses`` says how many BACKs return to the overview, so a
    deep path does not leave the app parked on a sub-screen for the next poll.

    ``opt_in`` names the user opt-in that unlocks this path. Every group is OFF
    by default because each one taps the app; ``charge_detail`` is the original
    C9 option, deeper paths get their own so enabling a shallow read never
    silently starts a deep walk.
    """

    name: str
    values: tuple["FieldSelector", ...]  # values to read on the detail screen
    tile: ActionSelector | None = None   # single-tap spelling of ``steps``
    steps: tuple[ActionSelector, ...] = ()  # ordered taps, overview → detail
    back_presses: int = 1
    opt_in: str = "charge_detail"
    # Values a resource reader supplies from this screen besides ``values``;
    # counted when deciding whether the screen still has something to give.
    resource_targets: tuple[str, ...] = ()
    # When the walk runs: "poll" on every poll; "trip" when a trip has ended;
    # "car_data" when the car has sent new data. The last two also run every
    # 12 hours and after a manual refresh (``CompanionChannel._walk_reason``).
    cadence: Literal["poll", "trip", "car_data"] = "poll"

    @property
    def path(self) -> tuple[ActionSelector, ...]:
        """The taps to walk, overview → detail. Never empty for a valid preset."""
        if self.steps:
            return self.steps
        return (self.tile,) if self.tile is not None else ()


@dataclass(frozen=True)
class OverlaySelector:
    """A known interstitial / nag screen (power-saving prompt, delay notice, …).

    Detected before every read and every tap; dismissed with BACK only (which
    can never actuate the car), so overlay recovery is safe even on the
    unverified read-only brands. Matched on content-description or visible text.
    """

    name: str  # for logging / diagnostics
    content_desc_re: str | None = None
    text_re: str | None = None
    # 2026-10-07 — a screen BACK cannot clear (the Google Maps consent: BACK
    # only leaves the map, and the parking read needs it) names the button to
    # tap instead. BACK stays the fallback when that button is not on screen.
    # The tap is made only on the walk of the opt-in named in ``tap_opt_in``,
    # and only while the user has it on; every other read backs out instead.
    tap: ActionSelector | None = None
    tap_opt_in: str | None = None


@dataclass(frozen=True)
class BrandPreset:
    """Everything the channel needs to read and (maybe) write one brand's app."""

    brand: str
    package: str  # the Android package name of the app
    verified: bool  # True only when confirmed against a real device
    # The app version(s) this preset was built against. The channel refuses
    # writes/nav-taps when the live app version is not one of these (plain reads
    # still run); mirrors the app-version quarantine idea from the prior-art
    # projects. A TUPLE accepts several known-compatible versions at once, which
    # matters because We Connect reports its version inconsistently (a Play
    # marketing "4.3.2" vs an internal versionName like "3.63.2"/"3.64.0" that all
    # ship the SAME accessibility tree), so pinning a single string re-quarantines
    # users on every patch. A bare string still works for the read-only brands.
    verified_app_version: str | tuple[str, ...] | None
    fields: tuple[FieldSelector, ...]
    actions: tuple[ActionSelector, ...] = ()
    # v2.26.0 (C9) — values behind a detail screen, read by tapping a tile and
    # reading the detail, then BACK. Gated like writes (verified + version) but
    # not on ``writable``. Empty for the unverified brands (no confirmed nav).
    nav_reads: tuple[NavReadSelector, ...] = ()
    # v2.26.0 — nag/interstitial screens to dismiss before reading/tapping.
    overlays: tuple[OverlaySelector, ...] = ()
    # v2.26.0 (ckomma #21) — "too many requests" / account-lockout banners. On
    # match the channel trips a LONG, PERSISTED backoff and blocks writes, so we
    # never drive further into a real rate-limit. Distinct from a nag (which is
    # dismissed): a rate-limit banner means back off, not press BACK.
    rate_limit_banners: tuple[OverlaySelector, ...] = ()
    # v4.4.0 — the app's OWN up/close controls, in preference order. The nav
    # walk taps one of these to come back instead of pressing Android's global
    # BACK, which is not bounded by the app: from a shallow navigation stack it
    # can leave it entirely and the next poll then finds a launcher instead of
    # a car. Empty ⇒ BACK, as before.
    up_controls: tuple[ActionSelector, ...] = ()
    # v2.26.0 — a node that proves we are on the expected main/detail screen.
    # A read/tap only proceeds when this anchor is present, so a stray screen
    # (or a dismissed-overlay-left-us-elsewhere state) yields no_data rather than
    # a wrong value or a tap into the void. None = no anchor gate (VW best-effort
    # until a dump confirms one; see #10 where tiles can be absent entirely).
    screen_anchor: FieldSelector | None = None
    # v2.26.0 (ckomma #22/#16) — the app's own "synchronised N ago" line. Parsed
    # into a source-data age so we can tell "the car's data is old" (a VW-side
    # freshness issue) apart from "our connector is unhealthy". Captures a number
    # and a unit. None = not wired for this brand.
    sync_age_re: str | None = None

    @property
    def writable(self) -> bool:
        """Writes are only ever attempted on a verified preset with actions.

        An unverified preset must not tap: a wrong selector on a read is a wrong
        number, but a wrong selector on a tap is a physical command sent to the
        wrong control on the car.
        """
        return self.verified and bool(self.actions)


# v2.26.0 (ckomma #21) — a shared, multilingual "too many requests / temporarily
# blocked" banner. The CARIAD rate-limit backend is shared across all five
# brands, so the same seeded matcher is correct brand-agnostically; only the
# exact wording would be tightened per brand once a tester captures it.
_RATE_LIMIT_BANNER = OverlaySelector(
    name="rate_limited",
    content_desc_re=(
        r"(?:Zu\s*(?:viele|häufige)\s*Anfragen|Too\s*many\s*requests"
        r"|vorübergehend\s*(?:gesperrt|blockiert)"
        r"|temporarily\s*blocked|Demasiadas\s*solicitudes"
        # VW 4.3.2 (dialog_maxrequest_bff_error_headline): the HTTP 429 form.
        r"|Request\s*limit\s*reached)"
    ),
    text_re=(
        r"(?:Zu\s*(?:viele|häufige)\s*Anfragen|Too\s*many\s*requests"
        r"|vorübergehend\s*(?:gesperrt|blockiert)"
        r"|temporarily\s*blocked|Demasiadas\s*solicitudes"
        # VW 4.3.2 (dialog_maxrequest_bff_error_headline): the HTTP 429 form.
        r"|Request\s*limit\s*reached)"
    ),
)


# v2.26.0 (ckomma #22) — the app's freshness line, "Synchronised 5 minutes ago"
# / "Aktualisiert vor 5 Minuten". Captures the number and the unit; shared
# across brands (same wording family), tightened per brand with a tester dump.
_SYNC_AGE_RE = (
    r"(?:Synchronisiert|Aktualisiert|Synchronised|Synchronized|Updated|"
    r"Letzte\s*Aktualisierung)[^0-9]*?(\d+)\s*"
    r"(Sekunden?|Minuten?|Stunden?|Tage?n?|seconds?|minutes?|hours?|days?"
    r"|min|sek|std|h|d)"
)


# ── Volkswagen — the one brand verified in-house (Golf GTE, app 4.2.1) ───────

# Android may expose the preview link in text or the accessibility description.
_MAPS_SHARE_LINK = r"https?://\S*(?:google\.[a-z.]+/maps|goo\.gl/maps)\S*"


_VW = BrandPreset(
    brand="volkswagen",
    package="com.volkswagen.weconnect",
    verified=True,
    # #968 (Philip-Wiege) — We Connect updated 4.2.1 → 4.3.2 and the single-value
    # quarantine then disabled every nav-read ("app 4.3.2 > preset 4.2.1"). The
    # 4.3.2 accessibility tree keeps the SAME stable resource-ids this preset
    # already reads (rangeArcBatterySoc / rangeTile / rangeArcRangeAndUnit — the
    # prior-art connector reads exactly these on 4.3.2), so this is a version
    # widening, not a selector rewrite. Accept the Play "4.3.2" and the internal
    # versionName forms ("3.64.0" / "3.63.2") that report the same UI, so a patch
    # bump no longer re-quarantines readers.
    # 2026-10-07 — 4.6.4 regression-tested live on the Tiguan: the overview,
    # charge sheet, Vehicle Health, vehicle Settings (incl. Synchronise now),
    # climate sheet and settings, driving data and departure times all read the
    # same as on 4.3.2. The parking read needs the app's Google Maps consent,
    # which the update resets; only the opted-in parking walk accepts it.
    verified_app_version=("4.6.4", "4.3.2", "3.64.0", "3.63.2", "4.2.1"),
    # v2.26.0 — READ vocabulary re-grounded against ckomma/charge-app-connector-vw
    # (real-device VW app 4.2.x). The old words ("Ladezustand", "Reichweite",
    # "Zielladung") did NOT match what We Connect actually narrates in its
    # accessibility descriptions; ckomma's verified patterns do ("Battery charge
    # level", "Battery range", "Target charge level"). Overview-only values stay
    # here; charge-target / power / time live behind the range tile and moved to
    # ``nav_reads`` below (that is where ckomma reads them too).
    fields=(
        FieldSelector(
            target="battery_soc",
            content_desc_re=(
                r"(?:Batterie(?:ladung)?|Battery(?:\s*charge(?:\s*level)?|\s*level)?"
                r"|State of charge|Ladezustand|Ladung)\D*(\d{1,3})\s*"
                r"(?:%|Prozent|per\s*cent|percent)"
            ),
            label_re=r"^(?:Batterie(?:ladung)?|Battery(?:\s*charge)?|Ladung|Charge|State of charge)$",
            value_from="sibling",
            parse="percent",
        ),
        FieldSelector(
            target="electric_range_km",
            content_desc_re=(
                r"(?:Batteriereichweite|Battery range|Electric range|Reichweite|Range)"
                # The app narrates the unit in words, not as a symbol: a real
                # We Connect 4.2.1 tile reads "Batteriereichweite: 253
                # Kilometer". Matching only "km" read nothing at all here.
                # #968: a Mk8 on imperial units narrates "14 miles". Capture the
                # number AND the unit into one group so ``range_km`` can convert
                # miles -> km and never mislabel 14 miles as 14 km.
                r"\D*(\d{1,4}\s*(?:km\b|[Kk]ilomet\w*|miles?\b|mi\b|[Mm]eilen?))"
            ),
            label_re=r"^(?:Batteriereichweite|Battery range|Electric range|Reichweite|Range)$",
            value_from="sibling",
            parse="range_km",
        ),
        FieldSelector(
            # @gszigethy Tiguan and @plainmad Golf GTE, #968: the same
            # narration contains BOTH ranges. Bind petrol to its own label.
            target="combustion_range_km",
            content_desc_re=(
                r"(?:Fuel range|Kraftstoffreichweite)\D*"
                r"(\d{1,4}\s*(?:km\b|[Kk]ilomet\w*|miles?\b|mi\b|[Mm]eilen?))"
            ),
            parse="range_km",
        ),
        FieldSelector(
            target="charging_state",
            content_desc_re=(
                r"(?:Wird geladen|Lädt|Charging|Nicht verbunden|Not connected"
                r"|Ladekabel|Connect(?:ing)?\s*(?:the\s*)?charging cable"
                r"|Vollständig geladen|Fully charged|Bereit|Ready)"
            ),
            parse="str",
        ),
        FieldSelector(
            target="is_charging",
            content_desc_re=r"(?:Wird geladen|Lädt|Charging)",
            parse="bool_charging",
        ),
        # v2.26.0 (ckomma #7) — odometer. Grouped-thousands safe now (_first_int).
        # NOTE (#968, 4.3.2): the MEB/ID overview no longer carries a total
        # odometer at all — it shows a "Driving data" tile with the LAST trip.
        # That is why the odometer moved to the Vehicle Health nav-read below;
        # this overview selector stays for the layouts that still narrate it.
        FieldSelector(
            target="odometer_km",
            content_desc_re=(
                r"(?:Kilometerstand|Odometer|Mileage|km-Stand)"
                r"\D*([\d\s.]+)\s*(?:km\b|[Kk]ilomet)"
            ),
            label_re=r"^(?:Kilometerstand|Odometer|Mileage|km-Stand)$",
            value_from="sibling",
            parse="int_km",
        ),
        # ── v4.4.0 (#968) — We Connect 4.3.2 / MEB (ID.3, ID.4, ID.5) ────────
        #
        # NOT VERIFIED IN-HOUSE: our reference car is a Golf GTE. The overview
        # selectors below come from 4.3.2 accessibility trees reported by users
        # in #968; the deeper paths (Vehicle Health, Settings, climate detail,
        # parking position) are modelled on an MEB layout documented elsewhere
        # in the open-source ecosystem, not on a tree we captured. Either way
        # they are READS only — no write action is inferred from a tree we have
        # not confirmed, because a wrong read is a wrong number while a wrong
        # tap is a physical action on a real car. They are additive: each fires
        # only on a screen that carries the 4.3.2 wording, so a 4.2.1 / metric
        # setup keeps resolving through the selectors above.
        #
        # 4.3.2 merges state and value into ONE label per tile, e.g.
        #   "Charging status. Battery charge level: 79 per cent. Charging stopped"
        # The generic ``battery_soc`` / ``electric_range_km`` selectors above
        # already capture their numbers out of those sentences; what needs its
        # own selector is the trailing STATE phrase, which would otherwise be
        # stored as the whole sentence.
        #
        # NOTE on where that sentence actually lives: on the live 4.3.2 Mk8
        # overview it does NOT appear at all — the overview carries range,
        # climate, lock, horn, departure times and a last-trip tile, and the
        # charge sentence is on the charge-detail sheet behind the range tile
        # (read there by the ``charge_detail`` nav below). These two stay for
        # the layouts that do narrate it on the main screen.
        FieldSelector(
            target="charging_state",
            content_desc_re=(
                r"Charging\s*status\b.*?\.\s*"
                r"(Charging\s*(?:stopped|paused|complete[d]?|active)?"
                r"|Currently\s*charging|Target\s*charge\s*level\s*reached"
                r"|Not\s*(?:charging|connected)|Ready\s*to\s*charge)\s*\.?\s*$"
            ),
            parse="str",
        ),
        # @kgroshert ID.4/e-up! and @plainmad Golf GTE active overviews.
        FieldSelector(
            target="is_charging",
            content_desc_re=r"(?:Range overview|Übersicht Reichweite)\.\s*(Currently charging|Lädt gerade)\b",
            parse="bool_charging",
        ),
        # Lock state. #968 (plainmad, live 4.3.2 dump) — the tile narrates it as
        # "Vehicle. Locked. Open details", i.e. sentence fragments, NOT "Vehicle
        # is locked": the earlier pattern matched nothing at all on a real
        # screen. Accept both spellings and the German build. ``bool_locked``
        # checks the negative first, so "Unlocked" cannot match the "locked"
        # substring inside it.
        FieldSelector(
            target="doors_locked",
            content_desc_re=(
                r"(?:Vehicle|Fahrzeug)[.:]?\s*(?:is\s*|ist\s*)?"
                r"((?:un)?locked|(?:ver|ent)riegelt)\b"
            ),
            parse="bool_locked",
        ),
        # Climate tile narration. ``climateTile`` is the stable resource-id in
        # the reported trees; the narration fallback covers builds that do not
        # expose it.
        FieldSelector(
            target="climatisation_state",
            resource_id="climateTile",
            content_desc_re=(
                r"(?:Climate|Air\s*conditioning|Klima(?:tisierung)?)[^.]*?\.\s*"
                r"([^.]*(?:on|off|running|stopped|active|ein|aus|läuft|an\b)[^.]*)"
            ),
            parse="str",
        ),
        FieldSelector(
            target="climatisation_active",
            resource_id="climateTile",
            content_desc_re=(
                r"(?:Climate|Air\s*conditioning|Klima(?:tisierung)?)[^.]*?\.\s*"
                r"([^.]*(?:on|off|running|stopped|active|ein|aus|läuft|an\b)[^.]*)"
            ),
            parse="bool_climate",
        ),
    ),
    # #968: @plainmad's idle/active Mk8 dumps and @gszigethy's Tiguan
    # captures locate charge Start/Stop behind the range tile. The channel now
    # walks that two-step path. Vehicle execution remains pending validation.
    # Runtime APK resources supply localized labels; these are the legacy
    # English fallback. Climate commands remain unmapped. Read compatibility
    # with older builds does not arm their charge controls. 4.6.4 dumps show
    # the same selectors (phone-ui-capture-4.6.4/charging, settings-save).
    actions=(
        # 4.12.3: 2026-12-22, ID.7, English, live. German reads the same layout from
        # @donjo3's captures (test_companion_charge_4123.py).
        ActionSelector(
            action="start_charging",
            content_desc_re=r"^Start charging(?:\.|$)",
            nav_read="charge_detail",
            app_versions=("4.12.3", "4.8.1", "4.6.4", "4.3.2"),
        ),
        ActionSelector(
            action="stop_charging",
            content_desc_re=r"^Stop charging(?:\.|$)",
            nav_read="charge_detail",
            app_versions=("4.12.3", "4.8.1", "4.6.4", "4.3.2"),
        ),
        # @gszigethy Tiguan, 4.3.2: the "Charging up to" slider on vehicle
        # Settings. The slider has no node; companion/charge_target.py places
        # the tap from its neighbours and sends with the toolbar's Save.
        # 4.12.3 (2026-12-21, ID.7, English, live): 100 -> 90 -> 100 %.
        ActionSelector(
            action="set_charge_target",
            resource_id="vwd_save_button",
            nav_read="vehicle_settings",
            app_versions=("4.12.3", "4.8.1", "4.6.4", "4.3.2"),
        ),
        # @gszigethy Tiguan, 4.3.2: "Synchronise now" under Vehicle data, at the
        # bottom of vehicle Settings, asks the car for fresh data. Matched by id
        # only: "Delete vehicle" (delete_cta) sits just below it.
        # @gszigethy Tiguan, 4.6.4 captures: a timer's switch on the
        # Departure times list sends at once (same list on 4.3.2), and its
        # page sets time, days and Repeat, sent with the toolbar's Save.
        # companion/departure.py finds every control; matched by id there.
        # 4.8.1 (2026-10-17, live): the list switch as before; the Compose
        # editor through the a11y helper (departure.read_compose_clock).
        ActionSelector(
            action="toggle_departure_timer",
            nav_read="departure_times",
            app_versions=("4.12.3", "4.8.1", "4.6.4", "4.3.2"),
        ),
        ActionSelector(
            action="edit_departure_timer",
            resource_id="time_picker",
            nav_read="departure_times",
            app_versions=("4.8.1", "4.6.4"),
        ),
        ActionSelector(
            action="sync_vehicle",
            resource_id="subtitle_cta",
            nav_read="vehicle_settings",
            app_versions=("4.12.3", "4.8.1", "4.6.4", "4.3.2"),
        ),
    ),
    # v2.26.0 (C9) — charge target / power / remaining-time live behind the
    # range tile (ckomma's set_charging taps range_tile_center to reach the
    # charge detail, then reads exactly these). Gated like a write (verified +
    # matching app version), but allowed while command entities are quarantined.
    nav_reads=(
        NavReadSelector(
            name="charge_detail",
            tile=ActionSelector(
                action="open_charge_detail",
                # #968 — resource-id first (the most stable handle, unchanged on
                # 4.3.2 per the prior-art connector); the narration fallback keeps
                # older/localised builds working.
                resource_id="rangeTile",
                content_desc_re=r"(?:Batteriereichweite|Battery range|Electric range)",
            ),
            values=(
                # #968 (plainmad, Mk8 Golf GTE) — on the Mk8 the state-of-charge
                # and range live on THIS charge-detail sheet, not the overview
                # (overview shows only the range tile). ``rangeArcBatterySoc``
                # carries text "Battery 41 %"; the content-desc reads "Battery
                # charge level: 41 per cent". Range is captured number+unit so
                # range_km converts imperial. A nav-read reads only its own
                # values, so SoC/range must be listed here to be seen at all.
                FieldSelector(
                    target="battery_soc",
                    resource_id="rangeArcBatterySoc",
                    content_desc_re=(
                        r"(?:Battery charge level|Batterie(?:ladung)?|Ladezustand"
                        r"|State of charge)\D*(\d{1,3})\s*"
                        r"(?:%|Prozent|per\s*cent|percent)"
                    ),
                    parse="percent",
                ),
                # #968 (plainmad, live 4.3.2 dump) — on 4.3.2 the charge STATE
                # is not on the overview at all: the whole sentence, state and
                # level together, lives on this detail sheet, in the same
                # ``rangeArcBatterySoc`` node's description ("Charging status.
                # Battery charge level: 79 per cent. Charging stopped"). Read
                # here, or a car's charging flag never updates from a real
                # screen. The overview selectors stay for layouts that do
                # narrate it there.
                # Matched on the description only, deliberately: that node's
                # ``text`` is the short "Battery 79 %" and a resource-id match
                # would resolve to it first, so the state sentence would never
                # be reached.
                FieldSelector(
                    target="charging_state",
                    content_desc_re=(
                        r"(?:Charging\s*status|Ladestatus)\b.*?\.\s*"
                        r"(Charging\s*(?:stopped|paused|complete[d]?|active)?"
                        r"|Currently\s*charging|Target\s*charge\s*level\s*reached"
                        r"|Lädt\s*gerade|Laden\s*angehalten"
                        r"|Not\s*(?:charging|connected)|Ready\s*to\s*charge)\s*\.?\s*$"
                    ),
                    parse="str",
                ),
                FieldSelector(
                    target="is_charging",
                    content_desc_re=r"((?:Charging\s*status|Ladestatus)\b.*)",
                    parse="bool_charging",
                ),
                FieldSelector(
                    target="target_soc",
                    content_desc_re=(
                        r"(?:Zielladestand|Target charge(?:\s*level)?|Upper charge limit"
                        r"|Ladeobergrenze|Obere Ladegrenze)\D*(\d{1,3})\s*"
                        r"(?:%|Prozent|per\s*cent|percent)"
                    ),
                    parse="percent",
                ),
                FieldSelector(
                    target="charging_power_kw",
                    content_desc_re=(
                        r"(?:Ladeleistung|Charging power|Charging capacity|Charge power)"
                        r"\D*([\d.,]+)\s*(?:kW\b|kilowatts?\b)"
                    ),
                    parse="kw",
                ),
                FieldSelector(
                    target="remaining_charge_time_min",
                    # 4.6.4 spells the hour out: "One hour and. 40 minutes".
                    content_desc_re=(
                        r"(?:" + _COUNT_RE + r"\s*(?:Stunden?|hours?)\b|\d{1,2}:\d{2}\s*h"
                        r"|(?:noch|remaining)\s*\d|" + _COUNT_RE + r"\s*(?:minutes?|Minuten?)\b)"
                    ),
                    parse="hm_minutes",
                ),
                FieldSelector(
                    target="electric_range_km",
                    content_desc_re=(
                        r"(?:Batteriereichweite|Battery range|Electric range)\D*"
                        r"(\d{1,4}\s*(?:km\b|[Kk]ilomet\w*|miles?\b|mi\b|[Mm]eilen?))"
                    ),
                    parse="range_km",
                ),
            ),
        ),
        # ── v4.4.0 (#968) — deeper 4.3.2 paths, SEEDED like the fields above ──
        #
        # Each is opt-in under its OWN option, so enabling the charge-detail
        # read never silently starts a multi-tap walk, and every path states how
        # many BACKs return to the overview.
        NavReadSelector(
            name="vehicle_health",
            # 4.3.2 dropped the total odometer from the overview (it shows the
            # last trip instead), so the mileage and the service countdown are
            # only reachable on the Vehicle Health report — and on the MEB
            # layout that entry point sits BELOW the fold, hence the scroll.
            # The report labels its values and puts the number in the next node
            # ("Total distance" → "27,886 km"), with no id of its own.
            steps=(
                ActionSelector(
                    action="open_vehicle_health",
                    content_desc_re=(
                        r"^(?:Vehicle\s*Health\s*Report|Fahrzeug(?:zustands)?"
                        r"bericht)\b"
                    ),
                    scroll_first=True,
                ),
            ),
            values=(
                FieldSelector(
                    target="odometer_km",
                    label_re=r"^(?:Total\s*distance|Gesamt(?:strecke|kilometer))$",
                    value_from="sibling",
                    parse="range_km",
                ),
                FieldSelector(
                    target="service_due_in_days",
                    label_re=r"^(?:Next\s*service|Nächster\s*Service)$",
                    value_from="sibling",
                    parse="days",
                ),
                # The same report carries the oil interval one row down, in the
                # same label-then-value shape.
                FieldSelector(
                    target="oil_service_due_in_days",
                    label_re=r"^(?:Next\s*oil\s*service|Nächster\s*Ölwechsel)$",
                    value_from="sibling",
                    parse="days",
                ),
            ),
            back_presses=1,
            opt_in="vehicle_health",
            # Odometer and service move only with a trip, and a warning reaches
            # the app only with car data, so a parked car's report is not
            # re-read every poll.
            cadence="car_data",
        ),
        NavReadSelector(
            name="vehicle_settings",
            # The charge limit lives on the vehicle Settings screen, not behind
            # the range tile, on this layout. Same below-the-fold entry point as
            # Vehicle Health.
            steps=(
                ActionSelector(
                    action="open_vehicle_settings",
                    content_desc_re=r"^(?:Settings|Einstellungen)\b",
                    scroll_first=True,
                ),
            ),
            values=(
                FieldSelector(
                    target="target_soc",
                    label_re=(
                        r"^(?:Charg(?:e|ing)\s*(?:up\s*to|target|limit)"
                        r"|Ladeziel|Laden\s*bis)\b"
                    ),
                    value_from="sibling",
                    parse="percent",
                ),
            ),
            back_presses=1,
            opt_in="vehicle_health",
            resource_targets=("auto_unlock_when_charged", "max_charge_current_ac"),
        ),
        NavReadSelector(
            name="climate_detail",
            steps=(
                ActionSelector(
                    action="open_climate_detail",
                    resource_id="climateTile",
                    content_desc_re=(
                        r"(?:Climate|Air\s*conditioning|Klima(?:tisierung)?)"
                    ),
                ),
            ),
            values=(
                # The target temperature is drawn in the middle of the
                # temperature dial as a bare number: no id, no description, no
                # neighbouring label. Geometry is the only handle it has.
                FieldSelector(
                    target="target_temperature",
                    centre_of_rid="clima_compose_view",
                    parse="temp_c",
                ),
                # The outside temperature is the one °C reading on this screen
                # that carries its unit, so the unit is the anchor. It sits
                # inside ``outside_temperature_layout`` and reads as
                # "<place>: 22°C" on a live screen, so the number is taken from
                # the unit, never from the text around it.
                FieldSelector(
                    target="outside_temp",
                    label_re=r"(-?\d{1,2}(?:[.,]\d+)?\s*°\s*[CF]?)",
                    value_from="self",
                    parse="temp_c",
                ),
                # ── State. Every selector below reads what the sheet SHOWS, never
                # what a toggle would start. From the installed 4.3.2 APK:
                # ``air_conditioning_toggle`` / ``window_heating_toggle`` and the
                # mode picker are local "what Start will start" choices; they are
                # checked on an idle sheet (@plainmad's idle Mk8 dump: AC toggle
                # checked, CTA ``Start``, overview tile "Off"). Reading them as
                # state reported climate ON for a car that was off.
                # read_selectors keeps the LAST selector that resolves.
                #
                # 1. The CTA's id is the language-independent baseline:
                #    ``cta_start`` = nothing running, ``cta_stop`` = air
                #    conditioning or window heating running (@plainmad Mk8
                #    idle/active, @kgroshert ID.4/e-up!, @gszigethy Tiguan).
                FieldSelector(
                    target="climatisation_active",
                    present_rid="cta_start",
                    present_value="false",
                    parse="bool_switch",
                ),
                FieldSelector(
                    target="climatisation_active",
                    present_rid="cta_stop",
                    present_value="true",
                    parse="bool_switch",
                ),
                # 4.12.3 layout (#968, @donjo3 ID.3): no ``cta_start`` /
                # ``cta_stop`` any more. An idle sheet shows a bare "Start" in
                # ``cta_button_compose_view``. While it runs the label reads "Stopp",
                # but older layouts showed Stop for window heating alone too, so
                # the CTA only proves "idle" here; "running" comes from the
                # Klimatisieren row below. An unknown label resolves to no value.
                FieldSelector(
                    target="climatisation_active",
                    text_in_rid="cta_button_compose_view",
                    parse="clima_cta_idle_off",
                ),
                FieldSelector(
                    target="window_heating_front",
                    text_in_rid="cta_button_compose_view",
                    parse="clima_cta_idle_off",
                ),
                FieldSelector(
                    target="climate_remaining_time_min",
                    text_in_rid="cta_button_compose_view",
                    parse="clima_cta_idle_zero",
                ),
                # 4.12.3 running (#968, @donjo3): the "Klimatisieren" row of
                # ``clima_menu_card_compose_view`` reads "Aktiv • 26 min" (NBSP
                # around the bullet) while the air conditioning runs. Its other
                # texts ("Klimatisieren", "Einstellungen") resolve to nothing.
                FieldSelector(
                    target="climatisation_active",
                    text_in_rid="clima_menu_card_compose_view",
                    parse="clima_function_state",
                ),
                FieldSelector(
                    target="climate_remaining_time_min",
                    text_in_rid="clima_menu_card_compose_view",
                    parse="clima_remaining_min",
                ),
                # 2. ``cta_stop`` is also shown for window heating alone. The Mk8
                #    row says which: "Active" (+ " • N min") or "Off" (disabled
                #    while window heating runs alone). The picker layout names the
                #    running mode in the row title instead (@gszigethy Tiguan,
                #    "Select mode": Air Conditioning / Window heating).
                FieldSelector(
                    target="climatisation_active",
                    resource_id="air_conditioning_description",
                    parse="clima_function_state",
                ),
                FieldSelector(
                    target="climatisation_active",
                    resource_id="title",
                    parse="clima_ac_mode",
                ),
                # Window heating switched on directly (the existing
                # ``window_heating_front`` state the window heating switch shows).
                # Running in the air conditioning mode means it is not on by
                # itself; the window-heating mode title or the Mk8 row override.
                FieldSelector(
                    target="window_heating_front",
                    present_rid="cta_stop",
                    present_value="false",
                    parse="bool_switch",
                ),
                FieldSelector(
                    target="window_heating_front",
                    resource_id="title",
                    parse="clima_mode_window_heating",
                ),
                FieldSelector(
                    target="window_heating_front",
                    present_rid="cta_start",
                    present_value="false",
                    parse="bool_switch",
                ),
                FieldSelector(
                    target="window_heating_front",
                    resource_id="window_heating_description",
                    parse="clima_function_state",
                ),
                # The automatic window heating SETTING (what the model's
                # ``window_heating_enabled`` means): the row reads "Autom." when
                # it is on and window heating is not running directly (@gszigethy
                # Tiguan). The Settings sheet reads it definitively.
                FieldSelector(
                    target="window_heating_enabled",
                    resource_id="window_heating_description",
                    parse="clima_autom",
                ),
                # Remaining time: the APK appends " • N min" to the running
                # function's description ("Active • 10 min"); the fallback layout
                # uses ``clima_time_remaining``. Zero when nothing runs, so a
                # stopped car does not keep the last countdown.
                FieldSelector(
                    target="climate_remaining_time_min",
                    present_rid="cta_start",
                    present_value="0",
                    parse="clima_remaining_min",
                ),
                FieldSelector(
                    target="climate_remaining_time_min",
                    resource_id="air_conditioning_description",
                    parse="clima_remaining_min",
                ),
                FieldSelector(
                    target="climate_remaining_time_min",
                    resource_id="description",
                    parse="clima_remaining_min",
                ),
                FieldSelector(
                    target="climate_remaining_time_min",
                    resource_id="clima_time_remaining",
                    parse="clima_remaining_min",
                ),
            ),
            back_presses=1,
            opt_in="climate_detail",
        ),
        NavReadSelector(
            name="climate_settings",
            # One tap past the Air Conditioning sheet: its "Settings" row opens
            # a Compose sheet whose switches carry their setting as test tags
            # (@gszigethy Tiguan, live 4.3.2). The read never changes them;
            # the app applies a change only on its explicit Save, which only
            # ``set_climate_setting`` taps (CLIMATE_SETTING_ACTIONS below).
            steps=(
                ActionSelector(
                    action="open_climate_detail",
                    resource_id="climateTile",
                    content_desc_re=(
                        r"(?:Climate|Air\s*conditioning|Klima(?:tisierung)?)"
                    ),
                ),
                ActionSelector(
                    action="open_climate_settings",
                    resource_id="clima_settings_compose_view",
                    clickable_in_rid="clima_menu_card_compose_view",
                ),
            ),
            values=(
                FieldSelector(
                    target="climate_at_unlock",
                    checked_of_rid="ClimatisationAtUnlockEnabled",
                    parse="bool_switch",
                ),
                FieldSelector(
                    target="window_heating_enabled",
                    checked_of_rid="WindowHeatingEnabled",
                    parse="bool_switch",
                ),
                # Shown only on cars that have the setting (APK ToggleItemType).
                FieldSelector(
                    target="climate_without_external_power",
                    checked_of_rid="ClimatisationWithoutExternalPowerEnabled",
                    parse="bool_switch",
                ),
            ),
            back_presses=2,
            opt_in="climate_settings",
        ),
        NavReadSelector(
            name="driving_data",
            # Trip cards may start with long-haul, single or refuel/charging.
            # Read each family separately, swiping sideways within the carousel.
            steps=(
                ActionSelector(
                    action="open_driving_data",
                    content_desc_re=r"^(?:Driving\s*data|Fahrdaten)\b",
                    scroll_first=True,
                ),
            ),
            values=(),
            back_presses=1,
            opt_in="driving_data",
            cadence="trip",  # the trip cards change only when a trip ends
            resource_targets=(
                "last_trip_distance_km", "last_trip_duration_min", "last_trip_avg_speed_kmh",
                "refuel_trip_distance_km", "refuel_trip_duration_min", "refuel_trip_avg_speed_kmh",
                "companion_long_trip_distance_km", "companion_long_trip_duration_min",
                "companion_long_trip_avg_speed_kmh",
            ),
        ),
        NavReadSelector(
            name="departure_times",
            # The overview's Departure times tile. Each timer row shows its
            # time and a switch whose ``checked`` state is the timer's on/off;
            # this read never taps the switches (only the departure timer
            # command does). ``read_departure_timers`` does the reading, by
            # layout rather than words. Each row then opens its timer page for
            # the days and Repeat (4.6.4 ids), and BACK returns to the list
            # without saving anything.
            steps=(
                ActionSelector(
                    action="open_departure_times",
                    content_desc_re=r"^(?:Departure\s*times|Abfahrtszeiten)\b",
                    scroll_first=True,
                ),
            ),
            values=(),
            back_presses=1,
            opt_in="departure_times",
            resource_targets=tuple(
                f"departure_timer_{i}_{part}" for i in (1, 2, 3)
                for part in ("enabled", "time", "weekdays", "repeat")
            ),
        ),
        NavReadSelector(
            name="charging_locations",
            steps=(
                ActionSelector(
                    action="open_departure_times",
                    content_desc_re=r"^(?:Departure\s*times|Abfahrtszeiten)\b",
                    scroll_first=True,
                ),
            ),
            values=(),
            back_presses=1,
            opt_in="charging_locations",
            cadence="trip",
            resource_targets=(
                "charging_location_count", "charging_location_current",
                *(f"charging_location_{slot}_{part}" for slot in range(1, 6) for part in (
                    "name", "active", "active_timers", "reduced_ac_current", "auto_release_connector",
                    *(f"timer_{timer}_{part}" for timer in range(1, 4)
                      for part in ("enabled", "time", "weekdays")),
                )),
            ),
        ),
        NavReadSelector(
            name="parking_position",
            # #923 / #968 — a VW EU car read through the EU Data Act portal has
            # NO position data point, and the app draws the parked car as a map
            # with no coordinate text, so both of our other paths are structurally
            # blind here. The app's own share sheet is not: sharing the parking
            # spot renders a Google Maps link whose preview text carries the
            # coordinates. We only READ that preview — nothing is sent anywhere.
            #
            # The middle step is the awkward one: the parked-car marker is not
            # in the accessibility tree at all, so there is no node to match.
            # What IS in the tree is the map view itself, and "Find vehicle"
            # centres the marker in its upper half — so we tap a fraction of
            # the map's own box rather than a node.
            steps=(
                ActionSelector(
                    action="open_map_tab",
                    resource_id="cat_nav_map_tab_navigation",
                    content_desc_re=r"^(?:Map|Navigation|Karte)\b",
                ),
                ActionSelector(
                    action="find_vehicle",
                    content_desc_re=r"^(?:Vehicle\s*location|Fahrzeugstandort|Find\s*vehicle|Fahrzeug\s*finden)$",
                ),
                ActionSelector(
                    action="open_parking_marker",
                    # #1963 / #1981 / #968 — three real spellings of this one
                    # label, all on app 4.8.1, so neither the version nor the
                    # language explains it on its own:
                    #   "Google Map"   English dump (tests/fixtures)
                    #   "Google Maps"  German phone, #1981
                    #   "Google-Karte" German phone, #968 — with a HYPHEN
                    # Two German phones, same version, nine of ten labels
                    # identical and only this one different: whatever renders
                    # the Google attribution decides it, not the VW app's own
                    # translation. Hence the optional plural and [-\s]* rather
                    # than \s*. Both anchors stay, so the labels next to it on
                    # that screen (Map settings, Karteneinstellungen, Karte
                    # Tab) still cannot match, and tests/test_1963_* pins what
                    # each step added — it holds all three label sets.
                    content_desc_re=r"^Google[-\s]*(?:Maps?|Karte)$",
                    tap_fraction=(0.5, 0.43),
                ),
                ActionSelector(
                    action="share_parking_position",
                    label_re=r"^(?:Share|Teilen)$",
                ),
            ),
            values=(
                FieldSelector(
                    target="latitude",
                    label_re=_MAPS_SHARE_LINK,
                    content_desc_re=_MAPS_SHARE_LINK,
                    value_from="self",
                    parse="maps_lat",
                ),
                FieldSelector(
                    target="longitude",
                    label_re=_MAPS_SHARE_LINK,
                    content_desc_re=_MAPS_SHARE_LINK,
                    value_from="self",
                    parse="maps_lon",
                ),
            ),
            back_presses=4,
            opt_in="parking_position",
            cadence="trip",  # the car parks somewhere new only after a trip
        ),
    ),
    # v2.26.0 (ckomma #13, #8) — confirmed VW nag screens. BACK dismisses both.
    overlays=(
        OverlaySelector(
            name="power_saving",
            content_desc_re=r"(?:Intelligentes\s*Stromsparen|Intelligent\s*power\s*saving)",
            text_re=r"(?:Intelligentes\s*Stromsparen|Intelligent\s*power\s*saving)",
        ),
        OverlaySelector(
            name="vehicle_health_delay",
            content_desc_re=r"(?:verzögert\s*ausgeführt|executed\s*with\s*a\s*delay)",
            text_re=r"(?:verzögert\s*ausgeführt|executed\s*with\s*a\s*delay)",
        ),
        # 2026-10-07 — app 4.6.4 asks again for the Google Maps consent
        # (modal_google_maps_disclaimer_title) on the Map tab, which blocks the
        # parking read. Agreed only on the parking walk, with its opt-in on
        # (common_button_agree); any other screen backs out without agreeing.
        OverlaySelector(
            name="google_maps_consent",
            text_re=r"^(?:This\s*app\s*uses|Diese\s*App\s*(?:nutzt|verwendet))\s*Google\s*Maps",
            tap=ActionSelector(
                action="agree_google_maps",
                label_re=r"^(?:Agree|Zustimmen|Einverstanden|Akzeptieren)$",
            ),
            tap_opt_in="parking_position",
        ),
        # 2026-10-07 — the app's rating prompt (dialog_app_survey_prompt,
        # layout dialog_app_rating_alert): thumbs down / thumbs up and no close
        # button. BACK closes it without rating the app.
        OverlaySelector(
            name="app_rating",
            text_re=(
                r"How\s*do\s*you\s*like\s*the\s*(?:Volkswagen\s*)?app"
                r"|Wie\s*gefällt\s*(?:Ihnen|dir)\s*die\s*(?:Volkswagen[-\s]*)?App"
            ),
        ),
    ),
    # v2.26.0 (ckomma #21) — SEEDED (unverified even for VW: the ckomma report
    # was a backend request-limit, not a confirmed on-screen banner). The
    # mechanism is what matters; the exact string comes with a tester capture.
    rate_limit_banners=(_RATE_LIMIT_BANNER,),
    # v4.4.0 — We Connect's own close/up controls, so a nav walk never presses
    # Android BACK out of the app. Ordered from the general Compose up-button
    # to the two screens that name their own.
    up_controls=(
        ActionSelector(action="up", resource_id="vwd_navigation_button"),
        ActionSelector(action="up", resource_id="vehicleHealthBack"),
        ActionSelector(action="up", resource_id="climatisationSettingsLeading"),
        ActionSelector(action="up", resource_id="catRemoteTripStatisticsBack"),
        # #968 (plainmad, live 4.3.2 dump) — the charge detail is a bottom
        # sheet, and its way out is a described Close control rather than any
        # of the ids above.
        ActionSelector(action="up", content_desc_re=r"^Close(?:\s*sheet)?$"),
    ),
    # v4.4.0 — the overview is the screen that carries both tiles. Used to stop
    # the return walk as soon as we are actually home, rather than pressing a
    # fixed number of times and hoping.
    screen_anchor=FieldSelector(target="_overview", resource_id="rangeTile"),
    # v2.26.0 (ckomma #22) — VW shows a "Synchronised … ago" line (#22 confirms
    # the wording exists); seeded German + English, number + unit.
    sync_age_re=_SYNC_AGE_RE,
)

# Climate commands on the Air Conditioning sheet, grounded in the 4.3.2 APK and
# the #968 captures. Appended rather than written into the literal above so the
# climate and charging command maps stay independent of each other. They are
# executed by ``companion.climate.ClimateController``, which walks the sheet
# and reads every step back; ``CLIMATE_APP_VERSIONS`` arms both the controller
# and ``CompanionChannel.writes_enabled``.
#
# Commands are mapped against these builds only (4.6.4: the same sheet ids in
# the 4.6.4 dumps; not yet sent to a car on 4.6.4). Reads keep the preset's own
# version set; a tap on another build's sheet is not assumed to be safe.
# 4.8.1 (2026-10-17, Tiguan, live): Start/Stop, the dial on start and on a
# running air conditioning, and window heating alone through the mode picker.
# 4.12.3 (2026-12-18, ID.3, English, live): Start/Stop and dial on start.
CLIMATE_APP_VERSIONS: tuple[str, ...] = ("4.12.3", "4.8.1", "4.6.4", "4.3.2")
_VW_CLIMATE_ACTIONS = (
    ActionSelector(action="start_climate", resource_id="cta_start", app_versions=CLIMATE_APP_VERSIONS),
    ActionSelector(action="stop_climate", resource_id="cta_stop", app_versions=CLIMATE_APP_VERSIONS),
    ActionSelector(action="start_window_heating", resource_id="cta_start", app_versions=CLIMATE_APP_VERSIONS),
    ActionSelector(action="stop_window_heating", resource_id="cta_stop", app_versions=CLIMATE_APP_VERSIONS),
    ActionSelector(action="set_climate_temperature", resource_id="clima_compose_view", app_versions=CLIMATE_APP_VERSIONS),
)
_VW = replace(_VW, actions=_VW.actions + _VW_CLIMATE_ACTIONS)

# The Climate Settings page behind the sheet's Settings row: two switches and
# the Zones row. Changing any of them only stages it; the page's own Save
# (``climatisationSettingsTrailing``, shown while the page differs from what
# is saved) sends. ``CompanionChannel.set_climate_setting`` walks it and reads
# the saved state back. Mapped against the 4.6.4 captures; on 4.3.2 the page
# itself is identical, but its Zones page and Save were never captured there.
CLIMATE_SETTINGS_APP_VERSIONS: tuple[str, ...] = ("4.12.3", "4.8.1", "4.6.4")
# Setting (the VehicleData field the read fills) → its logical action.
CLIMATE_SETTING_ACTIONS: dict[str, str] = {
    "climate_at_unlock": "set_climate_at_unlock",
    "window_heating_enabled": "set_window_heating_auto",
    "climate_zone_front_left": "set_climate_zone_front_left",
    "climate_zone_front_right": "set_climate_zone_front_right",
}
_VW_CLIMATE_SETTING_ACTIONS = tuple(
    ActionSelector(
        action=action,
        resource_id="climatisationSettingsTrailing",
        nav_read="climate_settings",
        app_versions=CLIMATE_SETTINGS_APP_VERSIONS,
    )
    for action in CLIMATE_SETTING_ACTIONS.values()
)
_VW = replace(_VW, actions=_VW.actions + _VW_CLIMATE_SETTING_ACTIONS)

# The slider on the Vehicle sheet has no id and no label, so ``companion.doors`` finds it by
# its shape. 4.12.3: 2026-12-21 and 22, ID.7, English, both directions live.
DOOR_LOCK_APP_VERSIONS: tuple[str, ...] = ("4.12.3",)
_VW = replace(_VW, actions=_VW.actions + (
    ActionSelector(action="lock_doors", app_versions=DOOR_LOCK_APP_VERSIONS),
    ActionSelector(action="unlock_doors", app_versions=DOOR_LOCK_APP_VERSIONS),
))

# ── The four unverified brands — structure present, selectors best-effort ────
#
# These read what they can and refuse writes (``verified=False`` → not
# ``writable``). Each needs a tester's uiautomator dump to confirm the field
# selectors and to promote it to verified with real actions. The label
# alternations below are seeded from the German/English wording the apps use;
# they are a starting point for a tester, NOT a validated map.

def _readonly_soc_range_fields(soc_label: str, range_label: str) -> tuple[FieldSelector, ...]:
    return (
        FieldSelector(
            target="battery_soc",
            label_re=soc_label,
            value_from="sibling",
            parse="percent",
        ),
        FieldSelector(
            target="electric_range_km",
            label_re=range_label,
            value_from="sibling",
            parse="int_km",
        ),
        # v2.26.0 — odometer is brand-generic (every app shows it). Label is the
        # same German/English wording; promote to verified once a tester dump
        # confirms the exact string for this brand.
        FieldSelector(
            target="odometer_km",
            label_re=r"^(?:Kilometerstand|Odometer|Mileage|km-Stand)$",
            value_from="sibling",
            parse="int_km",
        ),
        FieldSelector(
            target="charging_state",
            content_desc_re=r"(?:Lädt|Charging|Wird geladen|Nicht verbunden|Not connected)",
            parse="str",
        ),
        FieldSelector(
            target="is_charging",
            content_desc_re=r"(?:Lädt|Wird geladen|Charging)",
            parse="bool_charging",
        ),
    )


# v2.26.0 — seeded (unverified) power-saving nag for the read-only brands.
# German / English / Spanish wording; promote per brand once a tester dump
# confirms the exact string. Dismissed with BACK, so it is safe on reads.
_SEEDED_POWERSAVE = OverlaySelector(
    name="power_saving",
    content_desc_re=(
        r"(?:Intelligentes\s*(?:Strom|Energie)sparen"
        r"|Intelligent\s*power\s*saving|Ahorro\s*inteligente)"
    ),
    text_re=(
        r"(?:Intelligentes\s*(?:Strom|Energie)sparen"
        r"|Intelligent\s*power\s*saving|Ahorro\s*inteligente)"
    ),
)


_AUDI = BrandPreset(
    brand="audi",
    package="de.myaudi.mobile.assistant",
    verified=False,
    verified_app_version=None,
    fields=_readonly_soc_range_fields(
        r"^(?:Ladezustand|State of charge)$", r"^(?:Reichweite|Range)$"
    ),
    overlays=(_SEEDED_POWERSAVE,),
    rate_limit_banners=(_RATE_LIMIT_BANNER,),
    sync_age_re=_SYNC_AGE_RE,
)

_SKODA = BrandPreset(
    brand="skoda",
    package="cz.skodaauto.connect",
    verified=False,
    verified_app_version=None,
    fields=_readonly_soc_range_fields(
        r"^(?:Ladestand|Ladezustand|State of charge)$", r"^(?:Reichweite|Range)$"
    ),
    overlays=(_SEEDED_POWERSAVE,),
    rate_limit_banners=(_RATE_LIMIT_BANNER,),
    sync_age_re=_SYNC_AGE_RE,
)

_SEAT = BrandPreset(
    brand="seat",
    package="com.seat.myseat.ola",
    verified=False,
    verified_app_version=None,
    fields=_readonly_soc_range_fields(
        r"^(?:Ladezustand|State of charge)$", r"^(?:Reichweite|Range)$"
    ),
    overlays=(_SEEDED_POWERSAVE,),
    rate_limit_banners=(_RATE_LIMIT_BANNER,),
    sync_age_re=_SYNC_AGE_RE,
)

# v2.26.0 (#968) — My CUPRA grounded from a real uiautomator dump. Unlike We
# Connect (rich content-desc sentences), this app renders values as SPLIT bare
# text nodes with no label sentence: "51" then "%", "182" then "KM", plus plain
# "Vehicle locked" / "Engine on" lines and a "Last updated: N ago" freshness
# line. The old German-label seed read NOTHING here. Still verified=False: only
# the overview is confirmed (no app version, no charge-detail dump yet), so it
# stays read-only and carries no nav_reads.
_CUPRA = BrandPreset(
    brand="cupra",
    package="com.cupra.mycupra",
    verified=False,
    verified_app_version=None,
    fields=(
        FieldSelector(target="battery_soc", unit_re=r"^%$", parse="percent"),
        FieldSelector(target="electric_range_km", unit_re=r"^(?:KM|km)$", parse="int_km"),
        FieldSelector(
            target="doors_locked",
            label_re=r"(?:Vehicle\s+(?:un)?locked|Fahrzeug\s+(?:ent|ver)riegelt)",
            value_from="self",
            parse="bool_locked",
        ),
        FieldSelector(
            target="ignition_on",
            label_re=r"(?:Engine\s+(?:on|off)|Motor\s+(?:an|aus))",
            value_from="self",
            parse="bool_ignition",
        ),
    ),
    overlays=(_SEEDED_POWERSAVE,),
    rate_limit_banners=(_RATE_LIMIT_BANNER,),
    # "Last updated: 1 Minute ago" — _SYNC_AGE_RE already covers "Updated … ago".
    sync_age_re=_SYNC_AGE_RE,
)


PRESETS: dict[str, BrandPreset] = {
    p.brand: p for p in (_VW, _AUDI, _SKODA, _SEAT, _CUPRA)
}


# ── value parsers ────────────────────────────────────────────────────────────

_FIRST_INT_RE = re.compile(r"-?\d+")
# v2.26.0 (ckomma #7) — a grouped-thousands number: 1-3 digits then one or more
# 3-digit groups: whitespace (\s covers space + nbsp) or dot as separator.
# A plain decimal ("12,5", "12.5") is NOT matched (comma, or a non-3-digit tail),
# so it is left untouched for the kw parser.
# v4.4.0 — the comma is a thousands separator too ("27,886 km" on an English
# build), and without it that odometer read back as 27. A group must be exactly
# three digits and not run on into a fourth, so a decimal comma ("12,5") still
# cannot match. Every consumer of this helper is an integer quantity
# (percent / int_km / range_km), so widening it here cannot reach a decimal.
_GROUPED_THOUSANDS_RE = re.compile(r"-?\d{1,3}(?:[\s.,]\d{3})+(?!\d)")


def _first_int(text: str) -> int | None:
    if not text:
        return None
    # Collapse a grouped-thousands number first, otherwise the first-digit-run
    # regex below truncates "27 886 km" to 27 (ckomma #7, an odometer read).
    gm = _GROUPED_THOUSANDS_RE.search(text)
    if gm:
        digits = re.sub(r"[\s.,]", "", gm.group())
        try:
            return int(digits)
        except ValueError:  # pragma: no cover - regex guarantees digits
            pass
    m = _FIRST_INT_RE.search(text)
    return int(m.group()) if m else None


# v4.4.0 — coordinate pairs as they appear in a shared Google Maps link. Tried
# in order; the first that hits wins. Latitude is bounded to ±90 and longitude
# to ±180 by ``_maps_latlon`` so a zoom level or a place id can never be read as
# a coordinate.
_MAPS_LATLON_RES = (
    re.compile(r"[!]3d(-?\d+\.\d+)[!]4d(-?\d+\.\d+)"),
    re.compile(r"/place/(-?\d+\.\d+)(?:,|%2[cC])(?:[ \t]|%20)*(-?\d+\.\d+)"),
    re.compile(r"[/@](-?\d+\.\d+)(?:,|%2[cC])(?:[ \t]|%20)*(-?\d+\.\d+)"),
    re.compile(r"[?&](?:q|ll|daddr|destination)=(-?\d+\.\d+)(?:,|%2[cC])(?:[ \t]|%20)*(-?\d+\.\d+)"),
)


def _maps_latlon(raw: str) -> tuple[float, float] | None:
    """Pull a (lat, lon) pair out of a Google Maps URL, or None."""
    for rx in _MAPS_LATLON_RES:
        m = rx.search(raw)
        if not m:
            continue
        lat = float(m.group(1))
        lon = float(m.group(2))
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return lat, lon
    return None


# ── is the car charging? ──────────────────────────────────────────────────
#
# #968 (@plainmad) — this used to end in a bare-verb search: if "Charging" (or
# "Lädt" / "Wird geladen") appeared ANYWHERE in the label, the answer was yes.
# In front of it sat a list of explicit not-charging phrasings, added in v4.4.0
# when app 4.3.2 began narrating "… Charging stopped".
#
# That list can never be completed, and the proof arrived from @plainmad's Golf
# GTE Mk8 on app 4.6.4, plugged in with his energy provider holding the session
# at zero power. His screen says:
#
#   "Charging status. Battery charge level: 86 per cent.
#    Charging station shows current status"
#   "Battery 86 % • Check charging station"
#   "Start charging. Check charging status"
#
# All three contain the verb and none of them is a charging claim; the third is
# a button offering to START. We reported charging for all three. 4.3.2 needed
# one blocklist entry, 4.6.4 needs another, and "Start charging" was never
# covered at all.
#
# So stop searching the blob and read the state where the state is. Across
# every dump in tests/fixtures/companion_battery the long label has one shape:
#
#   "Charging status. Battery charge level: N per cent. <STATE>"
#   "Ladestatus. Batterieladung: N Prozent. <STATE>"
#
# and the genuinely-charging ones spell the state "Currently charging" or
# "Lädt gerade" — never the bare verb. The compact tile ("40% • Charging",
# "Battery 86 % • Check charging station") puts its state after the separator,
# and THERE the bare verb really is the whole state. Judge the extracted
# clause, so the verb counts as an answer only where it is the answer.
#
# Measured over all 16 battery fixtures plus @plainmad's dump: 13 of 13 labels
# with a recorded expectation come out right, against 4 wrong on the old rule,
# and about twenty settings-screen labels ("Charging up to (50-100%)",
# "Reduced AC charging current") stop reading as charging.
_CHG_NOT = re.compile(
    r"(?:Charging\s*(?:stopped|paused|complete[d]?)|Ladevorgang\s*"
    r"(?:beendet|gestoppt|pausiert)|Nicht\s*(?:geladen|verbunden)"
    r"|Not\s*(?:charging|connected)|Target\s*charge\s*level\s*reached"
    r"|Zielladestand\s*erreicht|Fully\s*charged|Vollständig\s*geladen)",
    re.I,
)
#: The long status label, capturing its trailing state clause.
_CHG_LONG = re.compile(
    r"(?:Charging\s+status|Ladestatus)\b.*\.\s*([^.]+?)\s*\.?\s*$",
    re.I | re.S,
)
#: The compact tile, capturing whatever follows the percentage.
_CHG_COMPACT = re.compile(r"\d+\s*%\s*\W+\s*(.+?)\s*$", re.I)
#: An explicit charging state, in any position.
_CHG_YES = re.compile(
    r"(?:Currently\s+charging|Lädt\s+gerade|Wird\s+(?:gerade\s+)?geladen"
    r"|Charging\s+in\s+progress)",
    re.I,
)
#: The bare verb, accepted ONLY as a complete state clause.
_CHG_YES_BARE = re.compile(r"^(?:Charging|Laden|Lädt)\b\s*$", re.I)


def _charging_from_label(raw: str) -> bool | None:
    """True / False / None (unknown) for a charging-state label.

    ``None`` rather than ``False`` for wording we do not recognise: a wrong
    True is a confident lie about the car, and a wrong False is one too. An
    unknown leaves the previous reading alone and shows up in diagnostics as
    an unparsed label, which is what should happen when the app changes its
    phrasing again.
    """
    if _CHG_NOT.search(raw):
        return False
    for pattern in (_CHG_LONG, _CHG_COMPACT):
        match = pattern.search(raw)
        if not match:
            continue
        # Known grammar: the state clause decides, on its own. If the app meant
        # charging it says so there, so anything else is not charging.
        #
        # The bare verb counts here and only here. The ID.3 on app 4.3.2 writes
        # the state as the bare word -- "… 42 per cent. Charging" -- on a car
        # that really is charging, while the Golf on 4.6.4 writes "Currently
        # charging"; both are the whole clause. That is the entire distinction
        # this function exists to make: "Charging" as the complete state is an
        # answer, "Charging station shows current status" is not, and the old
        # rule could not tell them apart because it never looked at position.
        state = match.group(1)
        return bool(_CHG_YES_BARE.search(state) or _CHG_YES.search(state))
    if _CHG_YES.search(raw):
        return True
    return None


def coerce(parse: str, raw: str | None) -> object | None:
    """Turn a matched raw string into the typed value the field expects."""
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    if parse == "str":
        return raw
    if parse in ("percent", "int_km"):
        val = _first_int(raw)
        if val is None:
            return None
        if parse == "percent" and not (0 <= val <= 100):
            return None  # a "%" that is not a plausible SoC is a mis-match
        return val
    if parse == "range_km":
        # #968 — the app narrates the range unit in words, and a car on imperial
        # units reads "14 miles" while a metric one reads "253 Kilometer". The
        # selector captures the number AND the unit, so convert miles -> km here
        # instead of storing 14 and mislabelling it km. (kgroshert/plainmad Mk8.)
        val = _first_int(raw)
        if val is None:
            return None
        if re.search(r"mile|meile|\bmi\b", raw, re.I):
            return round(val * 1.60934)
        return val
    if parse == "bool_charging":
        return _charging_from_label(raw)
    if parse == "days":
        # #968 (plainmad, live 4.3.2 dump) — the Vehicle Health report writes
        # the service countdown as "71 days / 12,100 mi": a day count AND a
        # distance in one string. Taking the first number found reads 12,100
        # (the grouped-thousands mileage) and then fails the range check, so
        # the countdown never appeared. Bind to the unit instead.
        m = re.search(r"(\d{1,4})\s*(?:days?|Tage?n?)\b", raw, re.I)
        if m is None:
            return None
        val = int(m.group(1))
        return val if 0 <= val <= 3650 else None
    if parse == "bool_switch":
        # Straight from a node's ``checked`` attribute, so only the two literal
        # values are accepted; anything else is a mis-match, not a False.
        if raw == "true":
            return True
        if raw == "false":
            return False
        return None
    if parse == "bool_climate":
        # v4.4.0 (#968) — the climate tile narrates its own state; "off",
        # "stopped" and "aus" are the negatives, and they are checked first so
        # "Climate control off" cannot match the positive verb in front of it.
        # German "An" (4.12.3, "Vorklimatisierung. An.", #968) is the positive.
        if re.search(
            r"(?:\boff\b|stopped|not\s*running|\baus\b|beendet|gestoppt)", raw, re.I
        ):
            return False
        if re.search(r"(?:\bon\b|running|active|\bein\b|\ban\b|läuft|aktiv)", raw, re.I):
            return True
        return None
    if parse == "clima_function_state":
        # A function row on the climate sheet: "Active", "Active • 10 min",
        # "Activated" (request pending) are on; "Off" is off. "Autom." is the
        # automatic setting, not a state, so it stays unknown here.
        if re.match(r"\s*(?:Off|Aus)\b", raw, re.I):
            return False
        if re.match(r"\s*(?:Activ|Aktiv)", raw, re.I):
            return True
        return None
    if parse in ("clima_cta_idle_off", "clima_cta_idle_zero"):
        # 4.12.3 call to action: the bare label "Start" means nothing runs,
        # exactly like ``cta_start`` on the older sheets. Any other label is
        # unknown (the running one has not been captured), never "running".
        if raw.strip().casefold() != "start":
            return None
        return False if parse == "clima_cta_idle_off" else 0
    if parse == "clima_autom":
        return True if re.match(r"\s*Auto(?:m\b|m\.|matic|matisch)", raw, re.I) else None
    if parse in ("clima_mode_window_heating", "clima_ac_mode"):
        # The picker row's title names the selected mode. Only the window
        # heating mode is decisive: AC is then off and window heating on.
        if re.fullmatch(r"\s*(?:Window\s*heating|(?:Front)?[Ss]cheibenheizung)\s*", raw, re.I):
            return parse == "clima_mode_window_heating"
        return None
    if parse == "clima_remaining_min":
        if raw.strip() == "0":
            return 0
        m = re.search(r"(\d{1,3})\s*min", raw, re.I)
        return int(m.group(1)) if m else None
    if parse == "temp_c":
        # A temperature reading off a climate screen: "22°C", "21,5 °C", "70°F".
        m = re.search(r"(-?\d+(?:[.,]\d+)?)\s*°?\s*([CF])?", raw)
        if not m:
            return None
        degrees = float(m.group(1).replace(",", "."))
        if (m.group(2) or "").upper() == "F":
            degrees = (degrees - 32.0) * 5.0 / 9.0
        return round(degrees, 1)
    if parse in ("maps_lat", "maps_lon"):
        # v4.4.0 — parking position off a shared map link. The app draws the
        # parking spot as a map with no coordinate text, but its share sheet
        # renders a Google Maps URL that carries the coordinates, and the share
        # preview is readable in the accessibility tree. Accepted spellings:
        #   /place/48.208174,16.373819      /maps?q=48.208174,16.373819
        #   /@48.208174,16.373819,17z       !3d48.208174!4d16.373819
        pair = _maps_latlon(raw)
        if pair is None:
            return None
        return pair[0] if parse == "maps_lat" else pair[1]
    if parse == "kw":
        m = re.search(r"(\d+(?:[.,]\d+)?)", raw)
        return float(m.group(1).replace(",", ".")) if m else None
    if parse == "hm_minutes":
        # v2.26.0 (C9, ckomma-grounded) — the charge-detail remaining-time line:
        # "2 hours and 15 minutes" / "2 Stunden und 15 Minuten" / "1:45 h" /
        # "noch 90 min". Return whole minutes.
        # 4.6.4 spells a count of one out ("One hour and. 40 minutes of charging
        # time left"): reading only the digits gave 40 instead of 100. Hours and
        # minutes are found separately and summed, each optional.
        m = re.search(r"(\d{1,2}):(\d{2})\s*h", raw, re.I)
        if m:
            return int(m.group(1)) * 60 + int(m.group(2))
        hours = re.search(r"(" + _COUNT_RE + r")\s*(?:Stunden?|hours?)\b", raw, re.I)
        minutes = re.search(r"(" + _COUNT_RE + r")\s*min", raw, re.I)
        if hours is None and minutes is None:
            return None

        def _count(match: re.Match[str] | None) -> int:
            if match is None:
                return 0
            word = match.group(1)
            return int(word) if word.isdigit() else _COUNT_WORDS[word.casefold()]

        return _count(hours) * 60 + _count(minutes)
    if parse == "bool_locked":
        # v2.26.0 (#968) — "Vehicle unlocked" / "Fahrzeug entriegelt" is False;
        # "Vehicle locked" / "verriegelt" / "geschlossen" is True. Check the
        # negative first so "unlocked" never matches the "locked" substring.
        if re.search(r"(?:unlock|entriegel|entsperr|offen|geöffnet)", raw, re.I):
            return False
        if re.search(r"(?:lock|verriegel|gesperrt|geschlossen|secure)", raw, re.I):
            return True
        return None
    if parse == "bool_ignition":
        # v2.26.0 (#968) — "Engine on" / "Motor an" / "Zündung an" is True.
        if re.search(r"(?:Engine|Motor|Zündung|Ignition)\s+(?:on|an|ein)\b", raw, re.I):
            return True
        if re.search(r"(?:Engine|Motor|Zündung|Ignition)\s+(?:off|aus)\b", raw, re.I):
            return False
        return None
    return raw


# The logical write actions the channel understands, mapped to the coordinator
# command names. Only actions listed here can ever be dispatched.
ACTION_TO_COMMAND: dict[str, str] = {
    "set_charge_target": "command_set_target_soc",
    "lock_doors": "command_lock",
    "unlock_doors": "command_unlock",
    "start_climate": "command_start_climate",
    "stop_climate": "command_stop_climate",
    "start_charging": "command_start_charging",
    "stop_charging": "command_stop_charging",
    "start_window_heating": "command_start_window_heating",
    "stop_window_heating": "command_stop_window_heating",
    "set_climate_temperature": "command_set_climate_temperature",
    "sync_vehicle": "command_sync_vehicle",
    "set_climate_at_unlock": "command_set_climate_at_unlock",
    "set_window_heating_auto": "command_set_window_heating_auto",
    "set_climate_zone_front_left": "command_set_climate_zone_front_left",
    "set_climate_zone_front_right": "command_set_climate_zone_front_right",
    # Both halves of the one departure timer command: the list's switch and
    # the timer page (time, days, Repeat).
    "toggle_departure_timer": "command_set_departure_timer",
    "edit_departure_timer": "command_set_departure_timer",
}
