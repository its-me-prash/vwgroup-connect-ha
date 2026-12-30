# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
VW Group Connect Repair-Flows für Auth-Probleme + Quota-Warnings.

Wenn Login fehlschlägt (2FA, T&C, gesperrter Account) ODER die API-Quota
zur Neige geht, erscheint eine persistente Warnung im HA UI unter
Einstellungen → System → Reparaturen. Der Nutzer kann direkt reagieren
ohne in die Logs schauen zu müssen.

v1.19.4 (Bundle 1):
- Brand-aware deeplinks für T&C-Repair (Skoda → skodaid.vwgroup.io,
  VW EU → vwid.vwgroup.io, Audi → my.audi.com, SEAT/CUPRA → seat-cupra.cloud)
- Quota-Warning Repair-Issue (extension von v1.19.1 quota sensor)
v2.0.0 (Big-Bang):
- Reasons that the user can ACT on (invalid_credentials, two_factor_required,
  terms_and_conditions, marketing_consent) now ship as ``is_fixable=True``.
  Clicking "Repair" in HA UI triggers the matching config-flow step so the
  user fixes the credentials in one click instead of removing + re-adding
  the integration.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import logging


from homeassistant.components.repairs import RepairsFlow

if TYPE_CHECKING:
    # RepairsFlowResult, not the bare FlowResult: HA 2026.10 parameterised
    # RepairsFlow as FlowHandler[RepairsFlowContext, RepairsFlowResult, str],
    # so a step annotated with the unparameterised result no longer matches
    # what async_show_form returns here.
    #
    # TYPE_CHECKING-only, because the name is exported only from HA 2026.6.0
    # (@thomascombe measured it absent in 2026.4.3 and 2026.5.0) while every
    # use of it in this file is a ``-> RepairsFlowResult`` return annotation.
    # Imported at runtime it took the whole integration down on every older
    # core (#1858): HA loads this module as soon as the integration sets up,
    # so the ImportError surfaced as "failed to set up" with a traceback that
    # named repairs instead of the version gap — and hacs.json was advertising
    # 2024.4.0, so HACS offered the update to exactly the installations it
    # would break.
    #
    # Needs ``from __future__ import annotations`` above to be enough: cores
    # before 2026.10 run Python 3.13, which evaluates return annotations at
    # function definition, so the guard alone would trade the ImportError for
    # a NameError. 3.14 defers them (PEP 649) and would not need it.
    from homeassistant.components.repairs import RepairsFlowResult
from homeassistant.core import HomeAssistant
import homeassistant.helpers.issue_registry as ir
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from ._vol import vol

from ._channel_labels import channel_display_name
from ._vwde_reauth import VwDeReauthMixin
from .cariad._util import mask_email, mask_vin
from .const import DOMAIN
from .notices import ISSUE_PREFIX as _NOTICE_ISSUE_PREFIX

_LOGGER = logging.getLogger(__name__)

# v2.0.0 — reasons whose remediation maps to a config-flow step. When one
# of these issues is created, HA shows a "Repair" button; clicking it kicks
# off the linked flow ("reauth" for credentials, "reconfigure" for setting
# changes). Everything else stays informational (is_fixable=False).
_FIXABLE_REASONS: dict[str, str] = {
    "invalid_credentials":   "reauth",
    "two_factor_required":   "reauth",
    # v2.2.0 PR #7/20 (#183 follow-on) — Email-OTP discriminated reason.
    "email_two_factor_required": "reauth",
    "terms_and_conditions":  "reauth",
    "marketing_consent":     "reauth",
    # #1813 — both notices told the user to go and do something, while the
    # notice itself offered nothing to click, because neither reason was in
    # here. Both now open reauth, and both end up in the right place, because
    # the routing inside reauth consults qr_signin_live: where the code sign-in
    # is alive it hands off to it, and where it is retired it shows the
    # credential form with the email field added.
    #
    # Reconfigure was the first choice here and was wrong. On these entries the
    # unique id is f"{brand}_{dag_user_id}", so a reconfigure that takes an email
    # always computes a different unique id, takes the account_changed branch and
    # does a CLEAN REBUILD of entry.data — dropping the MBB command channel, the
    # supplementary portal credentials and the cohort flag — and can abort
    # already_configured for anyone who already made a second entry. Reauth
    # updates with {**reauth_entry.data, ...} and leaves the unique id alone.
    "device_login_expired":  "reauth",
    "device_login_grant_retired": "reauth",
    # #1712 — the reauth flow now offers the myAudi browser (Auth0/PKCE)
    # sign-in for Audi, which gets past the attestation wall.
    "eu_signin_attestation": "reauth",
}

# v1.19.4 Bundle 1 — Brand-aware deeplinks für T&C-Repair-Issue.
# Wenn IDK-Backend "terms-and-conditions" / "terms_of_use" body sendet,
# zeigt das Repair-Issue einen "Learn more" Link direkt zum Account-
# Portal des passenden Brands (statt generisch zum README). Pattern aus
# skodaconnect/myskoda issues.py — saubere brand-spezifische URLs.
_BRAND_TNC_URLS: dict[str, str] = {
    "skoda":          "https://skodaid.vwgroup.io/landing-page",
    "volkswagen":     "https://vwid.vwgroup.io/account",
    "audi":           "https://my.audi.com",
    "seat":           "https://seat-cupra.cloud.vwgroup.com",
    "cupra":          "https://seat-cupra.cloud.vwgroup.com",
    "porsche":        "https://my.porsche.com",
    "volkswagen_na":  "https://www.vw.com/myvw",
}

# Default fallback URL when brand is unknown (e.g. legacy entries).
_DEFAULT_LEARN_URL = "https://github.com/its-me-prash/vag-connect-ha/blob/main/README.md"


def _learn_url_for_reason(brand: str | None, reason: str) -> str:
    """Return the most actionable learn-more URL for a repair reason.

    For T&C / marketing-consent reasons: brand-specific account-portal
    deeplink so user can accept the new terms in one click. For other
    reasons: integration README.
    """
    if reason in ("terms_and_conditions", "marketing_consent") and brand:
        return _BRAND_TNC_URLS.get(brand.lower(), _DEFAULT_LEARN_URL)
    return _DEFAULT_LEARN_URL


def raise_issue_auth_required(
    hass: HomeAssistant, entry_id: str, reason: str, *, brand: str | None = None,
) -> None:
    """
    Erstellt ein HA-Repair-Issue wenn die Authentifizierung fehlschlägt.
    Erscheint unter Einstellungen → System → Reparaturen.
    Surfaces actionable guidance in the HA Repairs dashboard.

    v1.19.4 — accepts optional ``brand`` for brand-aware learn-more
    deeplinks. Backwards-compatible: callers without brand still work.
    """
    issue_map = {
        "two_factor_required": (
            ir.IssueSeverity.WARNING,
            "two_factor_required",
        ),
        # v2.2.0 PR #7/20 (#183 follow-on) — distinct copy from generic
        # 2FA so Email-OTP users know to check inbox (not app).
        "email_two_factor_required": (
            ir.IssueSeverity.WARNING,
            "email_two_factor_required",
        ),
        # #1813 — a passwordless device-login entry: the only fix is a new
        # sign-in, which the reauth flow already routes to the QR step.
        "device_login_expired": (
            ir.IssueSeverity.ERROR,
            "device_login_expired",
        ),
        # #1712 — the sign-in worked, the token exchange is refused. Not a
        # password problem, so it must not borrow the invalid_credentials copy.
        "eu_signin_attestation": (
            ir.IssueSeverity.ERROR,
            "eu_signin_attestation",
        ),
        # #1813 follow-up — same entry shape, but on a brand whose app
        # device-code client was retired, so the QR step above is a dead end
        # and the way back in is reconfigure with email + password.
        "device_login_grant_retired": (
            ir.IssueSeverity.ERROR,
            "device_login_grant_retired",
        ),
        "terms_and_conditions": (
            ir.IssueSeverity.ERROR,
            "terms_and_conditions",
        ),
        "marketing_consent": (
            ir.IssueSeverity.WARNING,
            "marketing_consent",
        ),
        "too_many_requests": (
            ir.IssueSeverity.WARNING,
            "too_many_requests",
        ),
        "invalid_credentials": (
            ir.IssueSeverity.ERROR,
            "invalid_credentials",
        ),
    }

    severity, translation_key = issue_map.get(
        reason, (ir.IssueSeverity.ERROR, "auth_failed")
    )

    # v2.0.0 — fixable reasons get is_fixable=True so HA UI shows a
    # "Repair" button that delegates to async_create_fix_flow below.
    is_fixable = reason in _FIXABLE_REASONS

    # #923 (@kalwados) — the account slot used to be supplied as an empty
    # string. That satisfied the frontend, which only needs the key to exist,
    # and left every one of these cards reading "Your Volkswagen account ()":
    # the one field that could tell a two-entry owner WHICH account the card
    # belongs to said nothing. Four of the texts interpolate it, and the
    # fixable ones — the cards that show a Repair button — are among them.
    #
    # Filled with the masked account id rather than the address itself, using
    # the same helper the diagnostics download uses (#709): these cards get
    # screenshotted into public issues, so "p***@***.de" is as much as may
    # appear. Two entries on different accounts stay distinguishable by the
    # initial and the TLD. Falls back to the entry title, then to the same
    # "this entry" wording supplementary_reauth already uses below.
    _entry = hass.config_entries.async_get_entry(entry_id)
    _username = str((_entry.data.get(CONF_USERNAME) if _entry else None) or "")
    _account = (
        mask_email(_username)
        if _username
        else ((_entry.title if _entry else None) or "this entry")
    )

    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_{reason}",
        is_fixable=is_fixable,
        is_persistent=False,
        severity=severity,
        translation_key=translation_key,
        # v2.14.3/.4 — several of these titles/descriptions embed {brand} and
        # {username}; without the placeholders the frontend fails to render and
        # spams "MISSING_VALUE" errors. Supply both for every auth repair (the
        # email_two_factor_required TITLE also had {brand} dropped in v2.14.4 so
        # even pre-2.14.3 issues lingering in the registry render cleanly).
        translation_placeholders={
            "brand": (brand or "").title() or "VW Group",
            "username": _account,
        },
        learn_more_url=_learn_url_for_reason(brand, reason),
        data={"entry_id": entry_id, "reason": reason},
    )
    _LOGGER.warning(
        "VW Group Connect repair issue created: %s (brand=%s, fixable=%s)",
        reason, brand, is_fixable,
    )


def clear_auth_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Alle Auth-Issues für diesen Entry löschen (nach erfolgreichem Login)."""
    # The issue id is f"{entry_id}_{reason}" (see raise_issue_auth_required), so a
    # reason missing from this list leaves its repair standing after the login
    # that fixed it. #1813 added device_login_expired and found
    # portal_interaction_required had the same gap since it was introduced: both
    # are raised by raise_issue_auth_required and so both must be cleared here.
    for reason in ["two_factor_required", "email_two_factor_required",
                   "terms_and_conditions",
                   "marketing_consent", "too_many_requests",
                   "invalid_credentials", "auth_failed",
                   "device_login_expired", "device_login_grant_retired",
                   "portal_interaction_required",
                   "eu_signin_attestation"]:
        ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_{reason}")


def raise_issue_supplementary_reauth(
    hass: HomeAssistant, entry_id: str, car: str = ""
) -> None:
    """v2.15.0b5 (C1) — the supplementary vw.de read channel can't silently
    resume (login=otp_required); prompt the user to re-add it. WARNING severity:
    the primary channel keeps working regardless. Idempotent.

    #1717 (@Ra72xx, split out of #1679) — now FIXABLE. It was not, and the
    reason recorded here was that "re-login needs the email-OTP via the
    OptionsFlow". The one-time code was never the obstacle: ``_AuthRepairFlow``
    does not perform a login, it hands the user into a flow step, and the code
    is then collected by that step exactly as before. The real obstacle was
    narrower — that launcher starts a CONFIG flow, while the vw.de login step
    lives on the OPTIONS flow, so wiring this reason into ``_FIXABLE_REASONS``
    would have pointed at a step it could never reach. Hence its own flow below,
    which starts the options flow instead. What the button saves is the six
    steps between seeing this notice and reaching the login form, including
    having to guess WHICH entry it refers to when several are configured.
    """
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_supplementary_reauth",
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="supplementary_reauth",
        # #1843 (@kalwados) — two cars on two accounts get two of these
        # notices, and until now neither said which car it meant. The
        # docstring above already admitted the gap ("having to guess WHICH
        # entry it refers to when several are configured"); the Fix button
        # removed the walk to Settings but not the guess. The VIN tail is
        # what he asked for and what this project already uses to tell
        # vehicles apart in logs and diagnostics (mask_vin keeps six
        # characters, never the whole identifier). Callers pass a non-empty
        # string; Home Assistant raises if a declared placeholder is absent.
        translation_placeholders={"car": car or "this entry"},
        learn_more_url="https://github.com/its-me-prash/vag-connect-ha/blob/main/docs/FAQ.md",
        # The factory routes on these; without them the click cannot find its
        # entry, which is the whole point of the button.
        data={"entry_id": entry_id, "reason": "supplementary_reauth"},
    )
    _LOGGER.info(
        "VW Group Connect: supplementary vw.de channel needs re-login — Repair issue"
        " raised for entry %s", entry_id,
    )


def clear_supplementary_reauth_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Clear the supplementary re-login Repair issue (armed / disabled)."""
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_supplementary_reauth")


def raise_issue_test_cohort_share(hass: HomeAssistant, entry_id: str) -> None:
    """#923 — the user opted INTO the test cohort; ask them once (dismissibly) to
    share aggressively-redacted diagnostics so an experimental capability (right
    now the vw.de GPS lever) can be confirmed across models/platforms. Not
    auto-fixable (the user shares the file); WARNING is the lowest HA severity;
    idempotent (HA de-dupes by issue id). Only ever raised when the cohort flag is
    on — cleared the moment it's turned off."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_test_cohort_share",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="test_cohort_share_request",
        learn_more_url="https://github.com/its-me-prash/vwgroup-connect-ha/issues/923",
    )


def clear_issue_test_cohort_share(hass: HomeAssistant, entry_id: str) -> None:
    """Clear the test-cohort share request (cohort opted out)."""
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_test_cohort_share")


def raise_issue_skoda_official_enrolled(hass: HomeAssistant, entry_id: str) -> None:
    """Škoda official-API auto-enrollment — inform the user (once, dismissibly) that
    we minted an official API key from their existing login and now have Škoda's
    durable, official channel available as an automatic failover. Purely
    informational: not auto-fixable, lowest severity, idempotent (HA de-dupes)."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_skoda_official_enrolled",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="skoda_official_enrolled",
        learn_more_url="https://github.com/its-me-prash/vwgroup-connect-ha/issues/1286",
    )


def raise_issue_skoda_official_quota(hass: HomeAssistant, entry_id: str) -> None:
    """Škoda official-API auto-enrollment blocked — the account already holds the
    maximum 5 API keys for this vehicle, so we couldn't mint one. Tell the user
    (once, dismissibly) how to free a slot in the MyŠkoda app. Not auto-fixable;
    lowest severity; idempotent."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_skoda_official_quota",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="skoda_official_quota_full",
        learn_more_url="https://github.com/its-me-prash/vwgroup-connect-ha/issues/1286",
    )


def raise_issue_skoda_official_multi_integration(
    hass: HomeAssistant, entry_id: str
) -> None:
    """Another client holds official-API keys for this car (more keys are in use
    than we minted), so a second integration/app is likely reading the same official
    Škoda API. Warn the user (once, dismissibly): the shared per-car request budget
    then depletes faster, which can trip a temporary — or eventually a permanent —
    account rate-limit. Not auto-fixable; WARNING; idempotent."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_skoda_official_multi_integration",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="skoda_official_multi_integration",
        learn_more_url="https://github.com/its-me-prash/vwgroup-connect-ha/issues/1286",
    )


def raise_issue_requirements_conflict(hass: HomeAssistant) -> None:
    """Raise a repair issue for configuration problems."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        "requirements_conflict",
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key="requirements_conflict",
        learn_more_url="https://github.com/its-me-prash/vag-connect-ha/issues",
    )


# v1.19.4 Bundle 1 — Quota Warning Repair-Issue.
# Extension von v1.19.1 (X-RateLimit-Remaining sensor): jetzt auch
# proactive UI-Warning wenn der user kurz vor dem täglichen Quota-Cap
# steht. Pycupra-Pattern als persistent_notification (older HA), wir
# nutzen Repair-Issue (more discoverable + auto-clears wenn quota
# sich wieder erholt).

# Threshold-Konstanten — community research (pycupra README) zeigt
# MyCupra/MySeat ~1500/day quota; warning bei 100 ist ~6.7%, critical
# bei 25 ist ~1.7%. User hat dann genug Zeit Polling-Interval zu
# erhöhen via OptionsFlow bevor der Cap erreicht wird.
QUOTA_WARN_THRESHOLD = 100
QUOTA_CRITICAL_THRESHOLD = 25


def raise_issue_quota_low(
    hass: HomeAssistant,
    entry_id: str,
    *,
    remaining: int,
    limit: int | None = None,
    critical: bool = False,
) -> None:
    """v1.19.4 Bundle 1 — Repair-Issue wenn API-Quota zur Neige geht.

    Wird vom Coordinator gerufen wenn ``requests_remaining_today``
    unter ``QUOTA_WARN_THRESHOLD`` (oder ``QUOTA_CRITICAL_THRESHOLD``)
    fällt. Idempotent — wiederholtes Rufen mit gleicher issue_id
    überschreibt nur den state, kein neuer notification spam.

    Args:
        hass: HomeAssistant instance
        entry_id: Config entry ID for per-entry isolation
        remaining: Current X-RateLimit-Remaining value
        limit: Total X-RateLimit-Limit (for percentage display)
        critical: True if remaining < CRITICAL_THRESHOLD (more
            urgent, ERROR severity); False = WARNING.
    """
    severity = ir.IssueSeverity.ERROR if critical else ir.IssueSeverity.WARNING
    translation_key = "quota_critical" if critical else "quota_low"
    # The quota_low / quota_critical descriptions always reference {limit} and
    # {pct}. When the backend sends X-RateLimit-Remaining without a limit (limit
    # None), leaving those placeholders out made Home Assistant render a
    # translation error instead of the Repair text. Always provide all three,
    # with "?" when the limit is unknown (None) or zero.
    placeholders = {
        "remaining": str(remaining),
        "limit": str(limit) if limit is not None else "?",
        "pct": f"{(remaining / limit * 100):.1f}" if limit else "?",
    }
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_quota_low",
        is_fixable=False,
        is_persistent=False,
        severity=severity,
        translation_key=translation_key,
        translation_placeholders=placeholders,
        learn_more_url="https://github.com/its-me-prash/vag-connect-ha/blob/main/docs/FAQ.md#api-quota",
    )
    _LOGGER.info(
        "VW Group Connect quota-warning repair issue created: %d remaining "
        "(critical=%s)",
        remaining, critical,
    )


def clear_quota_issue(hass: HomeAssistant, entry_id: str) -> None:
    """v1.19.4 — Quota-Warning Repair-Issue auflösen wenn remaining
    sich erholt hat (z.B. midnight reset).
    """
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_quota_low")


def raise_issue_ola_headers_outdated(
    hass: HomeAssistant,
    entry_id: str,
    brand: str,
    consecutive_403_count: int,
) -> None:
    """v2.4.1 (#281+#282) — OLA defense-in-depth Layer 4.

    Raise an HA Repair issue when the OLA backend has returned 403
    consecutively despite our header-injection + fallback chain
    exhaustion. As of 2026-06 the cause is a VW server-side access
    revocation for SEAT/CUPRA — NOT a header/app-version problem the
    user can fix. The notice text is worded accordingly (no header-bump
    or OptionsFlow-override advice; data falls back to the read-only EU
    Data Act portal where available).

    Args:
        hass: Home Assistant runtime instance.
        entry_id: ConfigEntry ID owning this client.
        brand: ``"seat"`` or ``"cupra"`` — included in the message
            so the user knows which brand is affected.
        consecutive_403_count: how many in a row we've seen — included
            in the message to give the user a sense of certainty
            (10+ = high confidence, 5-9 = possible).
    """
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_ola_headers_outdated",
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="ola_headers_outdated",
        translation_placeholders={
            "brand": brand.upper(),
            "count": str(consecutive_403_count),
        },
    )
    _LOGGER.warning(
        "VW Group Connect OLA Repair-Issue created: brand=%s "
        "consecutive_403=%d. Cause: VW server-side online-services "
        "access revocation for SEAT/CUPRA (not a fixable header/app-"
        "version problem); data falls back to the read-only EU Data "
        "Act portal where available.",
        brand, consecutive_403_count,
    )


def clear_ola_headers_issue(hass: HomeAssistant, entry_id: str) -> None:
    """v2.4.1 — Clear the OLA headers repair issue when 403s stop."""
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_ola_headers_outdated")


def raise_issue_vw_na_data_forbidden(
    hass: HomeAssistant,
    entry_id: str,
    reason: str,
) -> None:
    """v2.15.4 (#503) — surface a VW NA read-path 403 to the user.

    Login + garage succeed but the per-vehicle reads (rvs / charge / climate)
    return HTTP 403. Without this, the integration showed a silent-empty
    vehicle. The coordinator raises this issue when the VW NA client flags
    ``vw_na_data_forbidden`` and clears it the moment a read succeeds.

    ``reason`` is one of the value-free labels the client computed:
    ``"entitlement"`` (subscription inactive / privileges 403 — same channel
    would work if renewed) or ``"attestation"`` (VW put the data plane behind
    device attestation an open-source client can't satisfy — NOT a renewal
    problem). The label drives a distinct translation so we never send an
    attestation-locked user chasing a phantom renewal.

    Mirrors the OLA / data_act_no_data repair plumbing: not auto-fixable
    (there is no integration-side action), WARNING severity, idempotent.
    """
    translation_key = (
        "vw_na_data_forbidden_attestation"
        if reason == "attestation"
        else "vw_na_data_forbidden"
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_vw_na_data_forbidden",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=translation_key,
        learn_more_url="https://github.com/its-me-prash/vag-connect-ha/blob/main/docs/FAQ.md",
    )
    _LOGGER.warning(
        "VW NA Repair-Issue: vehicle data forbidden (reason=%s) — login + "
        "garage succeed but the per-vehicle reads return 403. Showing "
        "last-known data where cached.",
        reason,
    )


def clear_vw_na_data_forbidden_issue(hass: HomeAssistant, entry_id: str) -> None:
    """v2.15.4 (#503) — clear the VW NA data-403 issue when a read succeeds."""
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_vw_na_data_forbidden")


# v2.9.0 — VW account-lock detection.
# The 2026-05-31 ecosystem-wide VW Auth chaos surfaced a new failure
# mode: when an integration retries auth too aggressively after a
# failed token exchange, VW (and Audi via the same IDP) temporarily
# lock the underlying brand account for ~24h. The lock manifests as
# repeated HTTP 423 (Locked) responses on /auth/v1/idk/oidc/token,
# sometimes 403 with a body indicating throttling. Multiple competitor
# integrations had users hit this between 2026-05-31 and 2026-06-02
# (oliverrahner on volkswagencarnet#332 explicitly reported the lock-
# and-unlock cycle).
#
# Our v1.8.7 token-refresh-storm protection caps refreshes at 3/hour
# but cannot prevent the lock once VW's threshold is crossed. The
# detection here closes the loop: when we see 3 lock-class responses
# in 30 minutes, surface a Repair issue telling the user to (a) wait
# for the lock to expire, (b) raise scan_interval to reduce future
# pressure, (c) optionally switch to read-only Data Act portal mode
# while the lock is active.
_ACCOUNT_LOCK_THRESHOLD = 3
_ACCOUNT_LOCK_WINDOW_S = 1800


def raise_issue_account_locked(
    hass: HomeAssistant,
    entry_id: str,
    brand: str,
    last_status: int,
) -> None:
    """Surface a VW account-lock detection in HA Repairs.

    Called by the coordinator after ``_ACCOUNT_LOCK_THRESHOLD`` token-
    refresh attempts inside ``_ACCOUNT_LOCK_WINDOW_S`` have returned
    HTTP 423 or 403-with-throttle-marker. Idempotent: repeated calls
    with the same ``issue_id`` refresh in place.

    Args:
        hass: Home Assistant instance.
        entry_id: Config entry id (per-entry isolation, two accounts
            on different entries get two issues).
        brand: Brand name for the placeholder text. Lower-case.
        last_status: HTTP status of the most recent locked response,
            included in the placeholder so the user sees the exact
            backend signal.
    """
    issue_id = f"{entry_id}_account_locked"
    # is_fixable=False on purpose: there is no integration-side action
    # that unlocks the account. The user just reads the description,
    # waits, and the issue auto-clears on the next successful auth.
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="account_locked",
        translation_placeholders={
            "brand": brand,
            "last_status": str(last_status),
        },
    )


def clear_account_locked_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Clear the account-lock repair issue once a successful auth lands."""
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_account_locked")


# #1078 — a short-token brand (Škoda) polled too often refreshes its token on
# almost every cycle and trips the storm guard. The old signal was the generic
# "reauthenticate" message, which does nothing for a frequency problem. This
# Repair names the actual remedy: raise the update interval.
def raise_issue_refresh_interval_too_frequent(
    hass: HomeAssistant,
    entry_id: str,
    brand: str,
    current: int,
    recommended: int,
) -> None:
    """Surface a token-refresh-storm as an actionable "raise your interval".

    Called by the coordinator once the brand client has flagged
    ``refresh_storm_detected`` (the DATA-plane refresh budget tripped).
    Idempotent — repeated calls with the same ``issue_id`` refresh in place.

    Args:
        hass: Home Assistant instance.
        entry_id: Config entry id (per-entry isolation).
        brand: Brand name for the placeholder text.
        current: The currently configured update interval, in minutes.
        recommended: The interval we suggest for this brand, in minutes.
    """
    issue_id = f"{entry_id}_refresh_interval_too_frequent"
    # is_fixable=False: the fix is a one-line change the user makes in the
    # OptionsFlow. The issue auto-clears on the next successful token refresh.
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="refresh_interval_too_frequent",
        translation_placeholders={
            "brand": brand,
            "current": str(current),
            "recommended": str(recommended),
        },
    )


def clear_refresh_interval_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Clear the refresh-interval repair issue once a refresh succeeds again."""
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_refresh_interval_too_frequent")


# #465 (@TomJonesGreggs) — how old the car's own data-capture time may get before
# we flag it. 72 h = 3× the 24 h "offline" threshold in compute_connection_state:
# a healthy PARKED car with a sleeping OCU legitimately goes ~a day between
# captures, so a shorter floor false-positives on normal parking. 3 days without a
# single fresh capture is well past that heartbeat and points to a frozen EU-DA
# feed, not the car. The poll keeps succeeding (last_updated_at stays fresh) — this
# is the only signal that the DATA under it has stopped moving.
STALE_DATA_MIN_AGE_S = 72 * 3600


# #2284 — the word shown for "HTTP status: …" when the primary sign-in failed
# without an HTTP status (a timeout, a redirect loop). Placeholders are not
# translated by Home Assistant, so the word is picked here by UI language.
_SIGNIN_STATUS_UNKNOWN: dict[str, str] = {
    "cs": "neznámý", "da": "ukendt", "de": "unbekannt", "en": "unknown",
    "es": "desconocido", "fi": "tuntematon", "fr": "inconnu",
    "it": "sconosciuto", "nb": "ukjent", "nl": "onbekend", "pl": "nieznany",
    "sv": "okänt",
}


# #1917 — the same word after "source" in the stale-data card. It agrees with
# the noun in front of it, which is feminine in es/fr/it/sv ("fuente", "source",
# "fonte", "källa") and neuter in pl ("źródło"), so the status word above
# ("desconocido", "inconnu", …) would read as a grammar slip there.
_SOURCE_UNKNOWN: dict[str, str] = {
    "cs": "neznámý", "da": "ukendt", "de": "unbekannt", "en": "unknown",
    "es": "desconocida", "fi": "tuntematon", "fr": "inconnue",
    "it": "sconosciuta", "nb": "ukjent", "nl": "onbekend", "pl": "nieznane",
    "sv": "okänd",
}


def _ui_lang(hass: HomeAssistant) -> str:
    """The UI language code without region ("de-CH" -> "de"), "en" when unset."""
    return str(getattr(hass.config, "language", "") or "en").lower().split("-")[0]


def _unknown_word(hass: HomeAssistant) -> str:
    """The word for "unknown" in the UI language (English when unsupported)."""
    return _SIGNIN_STATUS_UNKNOWN.get(_ui_lang(hass), "unknown")


def _signin_status_text(hass: HomeAssistant, status: int | None) -> str:
    """The HTTP status as text, or the word for "unknown" in the UI language."""
    if isinstance(status, int) and not isinstance(status, bool):
        return str(status)
    return _unknown_word(hass)


def raise_issue_stale_data(
    hass: HomeAssistant,
    entry_id: str,
    vin: str,
    *,
    masked_vin: str,
    age_hours: int,
    car: str | None = None,
    signin_failed: bool = False,
    signin_status: int | None = None,
    basis_field: str | None = None,
    basis_source: str | None = None,
) -> None:
    """Surface a car whose data has not refreshed in a long time (per-VIN).

    WARNING, not error: last-known values still show, it is not a hard failure —
    the car may simply be parked and asleep, or its data source may have lapsed.
    Dismissible; auto-clears the moment a fresher capture arrives. Keyed per VIN
    so a multi-car account isolates the stale one.

    #1896 (@starwarsfan) — ``car`` is how the card names the vehicle, and it is
    the same label the device page uses ("Audi Q4 e-tron"). The title used to
    carry the masked VIN alone, which on his two-car setup meant the warning
    told him something was wrong without telling him *what*: ``***022149`` is
    only recognisable to someone who has gone and looked it up. Falls back to
    the masked VIN when no label is available, which is strictly what it did
    before.

    #2284 (@EosReborn) — ``signin_failed`` says the primary sign-in failed and a
    fallback is running, which the default text (parked car, lapsed portal feed)
    does not cover. The card then names that failure and, where one is known,
    the HTTP status. Only the integer status goes in, never an error text.

    #1917 (@InfObject, who diagnosed the 82 h ``target_soc`` case) — the card
    also says WHICH field's capture time set the age (``basis_field``) and which
    channel supplied it (``basis_source``, a channel token shown by its friendly
    name). Either one missing shows as the word for "unknown". The age and the
    rule for when the repair appears are unchanged.
    """
    # #1626 — the issue id must NOT embed the raw VIN: it is dumped verbatim in
    # config-entry diagnostics (bypassing the VIN redaction) and has leaked a full
    # VIN in a public Scout upload. Key on the masked VIN instead, and clear any
    # legacy raw-VIN issue first so a pre-fix one does not linger after the upgrade.
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_stale_data_{vin}")
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_stale_data_{mask_vin(vin)}",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="stale_data_signin" if signin_failed else "stale_data",
        translation_placeholders={
            "car": car or masked_vin,
            "vin": masked_vin,
            "age": str(age_hours),
            "field": basis_field or _unknown_word(hass),
            "source": (
                channel_display_name(basis_source.strip())
                if isinstance(basis_source, str) and basis_source.strip()
                else _SOURCE_UNKNOWN.get(_ui_lang(hass), "unknown")
            ),
            **(
                {"status": _signin_status_text(hass, signin_status)}
                if signin_failed else {}
            ),
        },
        # learn_more_url belongs on the issue, NOT in the translations schema
        # (Hassfest rejects it there).
        learn_more_url="https://github.com/its-me-prash/vwgroup-connect-ha/issues/465",
    )


def clear_stale_data_issue(hass: HomeAssistant, entry_id: str, vin: str) -> None:
    """Clear the per-VIN stale-data repair once a fresher capture arrives.

    Deletes both the masked-VIN id (#1626) and the legacy raw-VIN id, so a repair
    raised before the upgrade is cleared too (delete is idempotent).
    """
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_stale_data_{mask_vin(vin)}")
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_stale_data_{vin}")


def raise_issue_historical_timeout(
    hass: HomeAssistant, entry_id: str, vin: str, *, masked_vin: str,
) -> None:
    """A one-time historical export never completed within the client deadline.

    The portal gives the one-time request no terminal state — it can silently
    produce nothing 24-36h after submission — so we impose our own deadline and
    surface this rather than leaving the request pending forever. WARNING,
    dismissible; the pending state is cleared so a new export can be requested.
    """
    # #1768 — the repair id lands verbatim in Home Assistant’s own config-entry
    # diagnostics, which our VIN redaction never sees, and a user uploaded two
    # of those to a public issue with a full VIN in them. The identical fix was
    # applied to the stale_data sibling under #1626 and missed here. Delete the
    # legacy raw-VIN id first so a card raised before this upgrade disappears.
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_historical_timeout_{vin}")
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_historical_timeout_{mask_vin(vin)}",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="historical_timeout",
        translation_placeholders={"vin": masked_vin},
    )


def clear_issue_historical_timeout(hass: HomeAssistant, entry_id: str, vin: str) -> None:
    """Clear the per-VIN historical-export timeout repair.

    Deletes both the masked-VIN id (#1768) and the legacy raw-VIN one, so a
    card raised before the upgrade is cleared too (delete is idempotent).
    """
    ir.async_delete_issue(
        hass, DOMAIN, f"{entry_id}_historical_timeout_{mask_vin(vin)}"
    )
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_historical_timeout_{vin}")


# ISO 3779 excludes I, O and Q so a VIN can never be misread as 1, 0 or 2.
# Matching the alphabet rather than ``[A-Z0-9]`` keeps the test honest: a
# 17-character tail containing an O is not a VIN and must not be deleted.
_VIN_ALPHABET = frozenset("ABCDEFGHJKLMNPRSTUVWXYZ0123456789")


def _looks_like_raw_vin(value: str) -> bool:
    """True for an unmasked 17-character VIN body.

    ``mask_vin`` produces ``***`` plus the last six characters, which is nine
    characters and starts with a marker, so a masked id can never match this.
    """
    return len(value) == 17 and all(c in _VIN_ALPHABET for c in value)


def sweep_legacy_raw_vin_issues(
    hass: HomeAssistant, entry_id: str, vins: Iterable[str]
) -> None:
    """Delete repair cards whose id still carries a raw VIN.

    A repair's ``issue_id`` lands verbatim in Home Assistant's own
    config-entry diagnostics, which this integration's VIN redaction never
    sees. #1768 stopped new ``historical_timeout`` cards being created with a
    raw VIN, and the changelog for v4.12.0 said "any card created before this
    update is cleared on upgrade so nothing lingers".

    **It did not.** The legacy delete lives inside
    ``raise_issue_historical_timeout`` and ``clear_issue_historical_timeout``,
    so it only runs when that same repair is next raised or cleared — and for
    an export sitting in ``timed_out`` neither ever happens. The raise path
    builds its work list from ``state == "pending"`` only, and the clear path
    has one caller: a manual user off-switch. So a card raised before the
    upgrade survives it, indefinitely.

    Measured rather than assumed: a user running v5.1.1 — two releases past
    the "fix" — uploaded a diagnostics file to a public issue that still
    carried the full VIN in that id.

    This is the sweep the changelog promised. One shot at setup;
    ``async_delete_issue`` is idempotent, so an id that was never there costs
    nothing.

    #923 (@skornehl) — this used to be scoped to ``historical_timeout``, and
    said so with a reason: the ``stale_data`` sibling (#1626) has the same id
    shape "but not the same gap: its clear runs inside ``_enrich`` on every
    poll, so its legacy id is swept on the first poll after an upgrade. A sweep
    for it would be dead code."

    **That reason holds only while the car still polls.** He runs two vehicles,
    one of them sold and disabled. Its ``stale_data`` card was raised on
    2026-09-14 with the raw VIN; the vehicle never polls again, so ``_enrich``
    never runs for it, so the legacy delete never fires. Two upgrades later the
    full VIN was still sitting in that id, and he had to strip it out by hand
    before attaching his diagnostics to a public issue. The "dead code"
    judgement was sound for a live car and wrong for a dead one — which is the
    only kind of car that can keep such a card.

    So the sweep no longer trusts a list of families or a list of VINs. It
    walks this integration's own issue registry and deletes anything whose id
    ends in something VIN-shaped. That covers:

    - every id family, including ones added later that forget to mask;
    - a VIN this entry no longer knows at all — sold, disabled, or removed from
      the account — which the per-VIN loop could never reach, because the list
      it is given comes from the vehicles that still exist.

    The per-VIN deletes below stay as a cheap belt: they cost two idempotent
    calls per car, and they also cover a VIN the alphabet check below rejects
    (lower case, or a stray I/O/Q), because they match on the real VIN string
    instead of testing its shape — for the cars this entry still knows.

    What they do NOT cover, contrary to what this sentence claimed until #923:
    an id whose VIN is not the last underscore-separated segment. They only
    rebuild the two canonical forms, both of which end in the VIN. The registry
    scan below has the same blind spot (it tests ``rpartition("_")[2]``), so a
    hypothetical middle-of-the-id VIN is caught by neither. Measured: no
    producer in this tree, now or anywhere in its history, has ever put a raw
    VIN in any position but last, so this is a hardening gap and not a live
    leak — stated here so the next reader does not have to re-measure it.
    """
    for vin in vins:
        if not isinstance(vin, str) or not vin:
            continue
        ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_historical_timeout_{vin}")
        ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_stale_data_{vin}")

    # The registry scan. Deliberately NOT scoped to this entry_id: an id left
    # behind by an entry that was removed and re-added carries the old
    # entry_id, so nothing would ever sweep it. A raw VIN in one of our issue
    # ids is a leak no matter which entry wrote it, and no current code path
    # creates one — both families mask — so a VIN-shaped tail here is by
    # definition legacy.
    try:
        registry = ir.async_get(hass)
        keys = list(getattr(registry, "issues", None) or {})
    except Exception:  # noqa: BLE001
        # No registry to walk (or a shape we do not recognise). The per-VIN
        # deletes above have already run, so this degrades to the old
        # behaviour rather than failing setup.
        return
    for key in keys:
        if not isinstance(key, tuple) or len(key) != 2:
            continue
        domain, issue_id = key
        if domain != DOMAIN or not isinstance(issue_id, str):
            continue
        # #2303 — a notice id may be 17 digits (a time stamp, say), which the
        # alphabet check takes for a VIN. Deleting that card at every setup
        # would forget the user's dismissal; notices.py owns those cards.
        if issue_id.startswith(_NOTICE_ISSUE_PREFIX):
            continue
        if _looks_like_raw_vin(issue_id.rpartition("_")[2]):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


# ─── v2.0.0 Repair-Flow Handler ──────────────────────────────────────────
class _AuthRepairFlow(RepairsFlow):
    """v2.0.0 — Generic repair flow for auth-related issues.

    Delegates to the matching config-flow step (reauth or reconfigure) so
    the user fixes credentials without removing the integration.
    """

    def __init__(self, entry_id: str, reason: str) -> None:
        self._entry_id = entry_id
        self._reason = reason

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                description_placeholders={"reason": self._reason},
            )
        # User confirmed — kick off the matching config_flow step
        flow_step = _FIXABLE_REASONS.get(self._reason, "reauth")
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            # #2304 - the entry was removed and its sign-in notice outlived it.
            # Finishing the repair, not aborting it, is what makes Home
            # Assistant delete the notice; an abort would leave it in place,
            # with a reason that no string of these notices translates.
            return self.async_create_entry(data={})
        if flow_step == "reauth":
            # #2304 - Home Assistant's own way to start a reauth: it starts none
            # while a reauth or reconfigure of this entry is already open, so a
            # second click does not stack a second sign-in form.
            entry.async_start_reauth(self.hass)
        else:
            await self.hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": flow_step, "entry_id": self._entry_id},
            )
        return self.async_create_entry(title="", data={})


class _SupplementaryReauthRepairFlow(VwDeReauthMixin, RepairsFlow):
    """#1717 — carry the volkswagen.de login inside the repair itself.

    The sibling ``_AuthRepairFlow`` cannot be reused: it starts a CONFIG flow,
    and this login lives on the OPTIONS flow. Starting a config flow here would
    land on reauth for the PRIMARY account, which is not what is broken — the
    primary channel keeps working while this notice is up, so that would ask the
    user to fix something that is fine.

    The first attempt instead called ``options.async_init`` from here and then
    resolved the issue. That was wrong twice over, reported by @fschulte2812 on
    #1313: Home Assistant presents CONFIG flows, so an options flow started from
    the backend is never shown to anyone, and ``async_create_entry`` marked the
    notice fixed regardless — the repair vanished, the login never happened and
    the channel stayed down. The test that was supposed to cover it asserted
    that ``options.async_init`` had been awaited, i.e. it checked the call and
    not the outcome.

    So the login happens here: credentials, then the e-mail code if Volkswagen
    asks for one, and the issue resolves ONLY once cookies have been captured
    and written. Every step reuses the options flow's own machinery through
    :class:`VwDeReauthMixin`, so there is one implementation of the login.

    The one-time code is unavoidable and untouched; Volkswagen wants it and only
    the user has it. What this removes is the navigation in front of it.
    """

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id
        self._config_entry: Any = None
        self.ovw_reset()

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="confirm")
        return await self.async_step_credentials()

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Volkswagen ID e-mail + password, driven straight from the repair."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_gone")
        self._config_entry = entry

        errors: dict[str, str] = {}
        # #2684 (@JvtK8) — a failed OTP step routes back here; its one-shot session
        # is closed, so re-showing the code form would dead-end. Carry the reason
        # and begin a fresh login, which e-mails a new code.
        pending = getattr(self, "_ovw_otp_error", None)
        self._ovw_otp_error = None
        if pending and user_input is None:
            errors["base"] = pending
        if user_input is not None:
            self._ovw_username = str(user_input.get(CONF_USERNAME, ""))
            try:
                needs_code = await self._ovw_begin_login(
                    self._ovw_username, str(user_input.get(CONF_PASSWORD, "")),
                )
            except ValueError as err:
                # The mixin raises the strings.json error key verbatim.
                errors["base"] = str(err) or "cannot_connect"
            else:
                if needs_code:
                    return await self.async_step_otp()
                return await self._async_resolve()

        return self.async_show_form(
            step_id="credentials",
            data_schema=vol.Schema({
                vol.Required(CONF_USERNAME): TextSelector(),
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }),
            errors=errors,
        )

    async def async_step_otp(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """The e-mail one-time code, when Volkswagen asks for it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                ok = await self._ovw_submit_otp(
                    str(user_input.get("mfa_code", "")).strip()
                )
            except ValueError as err:
                # #2684 (@JvtK8) — the submit closed the one-shot session, so this
                # form cannot be retried. Route the reason back to the credential
                # step, which starts a fresh login and e-mails a new code.
                self._ovw_otp_error = str(err) or "cannot_connect"
                return await self.async_step_credentials()
            if ok:
                return await self._async_resolve()
            # #2158 — a False here is a login that did not complete after the
            # code step; not the password. Same closed session, so route back.
            self._ovw_otp_error = "invalid_otp"
            return await self.async_step_credentials()

        return self.async_show_form(
            step_id="otp",
            data_schema=vol.Schema({vol.Required("mfa_code"): TextSelector()}),
            errors=errors,
            description_placeholders={"username": self._ovw_username},
        )

    async def _async_resolve(self) -> RepairsFlowResult:
        """Write the cookies, reload, and only THEN mark the issue fixed."""
        await self._ovw_persist()
        return self.async_create_entry(title="", data={})


def raise_issue_skoda_official_manual_key(
    hass: HomeAssistant, entry_id: str, vins: list[str]
) -> None:
    """Auto-mint could not create an official API key (a non-native login, or the
    keygen rejected the request) — so instead of silently doing nothing, ask the
    user to create a key in the MyŠkoda app and paste it here, per vehicle, via an
    interactive repair. Auto-mint still runs whenever it CAN; this is the fallback
    for when it can't. #1286."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_skoda_official_manual_key",
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="skoda_official_manual_key",
        data={
            "entry_id": entry_id,
            "reason": "skoda_official_manual_key",
            # issue-registry data values must be scalars → join VINs to a string.
            "vins": ",".join(str(v).upper() for v in vins if v),
        },
    )


def clear_issue_skoda_official_manual_key(hass: HomeAssistant, entry_id: str) -> None:
    """Clear the manual-key repair once a key has been supplied / minted."""
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_skoda_official_manual_key")


class _SkodaOfficialKeyRepairFlow(RepairsFlow):
    """Manual fallback for the Škoda official API when auto-minting can't create a
    key. The user makes an API key in the MyŠkoda app and pastes it together with
    the vehicle it belongs to; we store it exactly like a minted one and reload.
    """

    def __init__(self, entry_id: str, vins: list[str]) -> None:
        self._entry_id = entry_id
        self._vins = [str(v).upper() for v in vins if v]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        return await self.async_step_enter_key(user_input)

    async def async_step_enter_key(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        from .const import CONF_SKODA_OFFICIAL_KEYS  # noqa: PLC0415

        errors: dict[str, str] = {}
        if user_input is not None:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry is None:
                return self.async_abort(reason="entry_gone")
            key = str(user_input.get("api_key", "")).strip()
            vin = str(user_input.get("vin", "")).strip().upper()
            if not key:
                errors["api_key"] = "key_required"
            else:
                stored = dict(entry.data.get(CONF_SKODA_OFFICIAL_KEYS) or {})
                stored[vin] = {"key": key, "id": "manual", "validUntil": ""}
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_SKODA_OFFICIAL_KEYS: stored}
                )
                await self.hass.config_entries.async_reload(self._entry_id)
                return self.async_create_entry(title="", data={})

        if self._vins:
            vin_key: Any = vol.Required("vin", default=self._vins[0])
            vin_field: Any = SelectSelector(
                SelectSelectorConfig(
                    options=self._vins, mode=SelectSelectorMode.DROPDOWN
                )
            )
        else:
            vin_key = vol.Required("vin")
            vin_field = TextSelector()
        schema = vol.Schema({vin_key: vin_field, vol.Required("api_key"): TextSelector()})
        return self.async_show_form(
            step_id="enter_key", data_schema=schema, errors=errors
        )


def raise_issue_portal_fallback(
    hass: HomeAssistant, entry_id: str, brand: str = ""
) -> None:
    """#1879 - an entry that was NOT created as an EU Data Act portal entry has
    been taken over by the portal (the last step of the strategy chain). Say so
    once, and carry the one-step confirmation for the standing data request.

    Fixable: the fix flow is the confirmation. Persistent, so it survives a
    restart until the owner acts; ``is_persistent`` also keeps the "raised once"
    record in ``entry.data`` honest (the coordinator never raises it twice).
    """
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry_id}_portal_fallback",
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="portal_fallback",
        translation_placeholders={"brand": brand or "VW Group"},
        # A fixable issue has no description of its own (hassfest); its text
        # lives in the fix-flow step, which needs the brand again.
        data={"entry_id": entry_id, "reason": "portal_fallback", "brand": brand},
    )


def clear_issue_portal_fallback(hass: HomeAssistant, entry_id: str) -> None:
    """Remove the portal-fallback notice (confirmed, or the entry is removed)."""
    ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_portal_fallback")


class _PortalFallbackRepairFlow(RepairsFlow):
    """#1879 - the owner's one-step confirmation that the portal may file its
    standing Custom Data Request for an entry that was not created for it."""

    def __init__(self, entry_id: str, brand: str = "") -> None:
        self._entry_id = entry_id
        self._brand = brand or "VW Group"

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        from .const import (  # noqa: PLC0415
            CONF_EU_DATA_ACT_AUTO_KICKOFF,
            CONF_PORTAL_FALLBACK_NOTICE,
            PORTAL_FALLBACK_CONFIRMED,
        )

        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                description_placeholders={"brand": self._brand},
            )
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_gone")
        update: dict[str, Any] = {
            "data": {
                **entry.data,
                CONF_PORTAL_FALLBACK_NOTICE: PORTAL_FALLBACK_CONFIRMED,
                CONF_EU_DATA_ACT_AUTO_KICKOFF: True,
            },
        }
        # The update listener folds options over data; an old "off" there would
        # win over the confirmation the owner just gave.
        if CONF_EU_DATA_ACT_AUTO_KICKOFF in (entry.options or {}):
            update["options"] = {
                **entry.options, CONF_EU_DATA_ACT_AUTO_KICKOFF: True,
            }
        self.hass.config_entries.async_update_entry(entry, **update)
        clear_issue_portal_fallback(self.hass, self._entry_id)
        # Run the kickoff now instead of waiting for the next 6 h window.
        coordinator = getattr(entry, "runtime_data", None)
        ensure = getattr(coordinator, "_ensure_data_act_custom_request_kickoff", None)
        if callable(ensure):
            try:
                await ensure()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "Portal fallback confirm: kickoff skipped (%s)",
                    type(exc).__name__,
                )
        return self.async_create_entry(title="", data={})


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, Any] | None,
) -> RepairsFlow:
    """v2.0.0 — HA RepairsFlow factory. Called when user clicks 'Repair'."""
    entry_id = (data or {}).get("entry_id", "")
    reason = (data or {}).get("reason", "auth_failed")
    if reason == "skoda_official_manual_key":
        vins = [v for v in str((data or {}).get("vins") or "").split(",") if v]
        return _SkodaOfficialKeyRepairFlow(entry_id, vins)
    # #1717 — needs the OPTIONS flow, which _AuthRepairFlow cannot start.
    if reason == "supplementary_reauth":
        return _SupplementaryReauthRepairFlow(entry_id)
    # #1879 - one-step confirmation of the portal's standing data request.
    if reason == "portal_fallback":
        return _PortalFallbackRepairFlow(
            entry_id, str((data or {}).get("brand") or "")
        )
    return _AuthRepairFlow(entry_id, reason)
