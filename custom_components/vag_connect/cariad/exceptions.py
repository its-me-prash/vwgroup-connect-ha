# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exceptions for the VW Group Connect CARIAD API client."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

# ── redaction (self-contained; this is a leaf module, no cross-imports) ──────
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")


def _redact_url(url: str) -> str:
    """Host+path of *url*, query + fragment dropped, UUID/VIN path segments masked.

    An APIError message is logged and re-raised in many places via ``str(err)``;
    the raw request URL carries the VIN (``…/vehicles/<VIN>/…``) and sometimes a
    UUID data-request id, and the query can carry tokens. Keeping only host+path
    with those masked lets the error stay diagnosable without leaking PII/secrets
    into a debug log a reporter pastes into an issue. (#1355)
    """
    try:
        from urllib.parse import urlparse  # noqa: PLC0415

        p = urlparse(url)
        safe = _UUID_RE.sub("<uuid>", f"{p.netloc}{p.path}")
        return _VIN_RE.sub("<vin>", safe) or "<empty-url>"
    except Exception:  # noqa: BLE001
        return "<unparseable-url>"


def extract_safe_error_code(body: str) -> str:
    """Pull the bounded backend error CODE from a raw error *body*, for surfacing.

    Since ``str(APIError)`` no longer carries the body (#1355 redaction), a command
    that fails with a backend reason (e.g. ``USER_NOT_AUTHORIZED`` /
    ``missingCapability``) would otherwise reach the user as a bare "API error 403".
    This returns ONLY the enum-like code field (``errorCode`` / ``error`` /
    ``code``, incl. one nested ``error`` object) — never free-text fields like
    ``error_description`` / ``message`` / ``info`` which can carry PII — capped to
    60 chars. Returns "" when no code is present. Never raises.
    """
    if not body or not isinstance(body, str):
        return ""
    try:
        import json  # noqa: PLC0415

        data = json.loads(body)
    except Exception:  # noqa: BLE001
        return ""

    def _dig(d: object, depth: int = 0) -> str:
        if depth > 2 or not isinstance(d, dict):
            return ""
        for key in ("errorCode", "error", "code"):
            val = d.get(key)
            if isinstance(val, str) and val:
                return val
            if isinstance(val, int):
                return str(val)
            if isinstance(val, dict):
                nested = _dig(val, depth + 1)
                if nested:
                    return nested
        return ""

    code = _dig(data)
    return code[:60] if code else ""


class CommandProfile(StrEnum):
    """Per-VIN command-routing profile.

    Different VAG vehicles speak the same authentication backend (CARIAD)
    but expose commands at different URL prefixes. The most common split:
    pre-2024 Audis use ``/vehicle/v1/`` for everything, while newer
    premium models (RS e-tron GT, Q6 e-tron, A3 2024+ on PPC/PPE) use
    ``/vehicle/v2/`` paths and reject ``/v1/`` with HTTP 404.

    Currently used by ``AudiClient`` to remember which prefix worked for
    a given VIN, so a 404-induced fallback only happens once per VIN per
    integration lifetime. Other brand clients ignore the profile until
    they grow analogous needs.

    The full enum is defined upfront so future sessions (PPE, MBB
    legacy, mysmob v3, …) can extend the same dispatch table without
    breaking existing serialised state.
    """

    UNKNOWN = "unknown"
    CARIAD_BFF_V1 = "cariad_bff_v1"
    CARIAD_BFF_V2 = "cariad_bff_v2"
    AUDI_PPE = "audi_ppe"
    AUDI_PREMIUM = "audi_premium"
    LEGACY_MBB = "legacy_mbb"
    MEB_ID = "meb_id"
    SEAT_CUPRA_OLA = "seat_cupra_ola"
    SKODA_MYSMOB = "skoda_mysmob"
    SKODA_MYSMOB_V3 = "skoda_mysmob_v3"
    PORSCHE_PPA = "porsche_ppa"
    VW_NA = "vw_na"


class CommandFailureReason(StrEnum):
    """Why a vehicle command failed.

    Used by the coordinator to decide whether an entity should be hidden,
    flagged as not-entitled, or just shown as temporarily unavailable.
    Three failures that look similar at the HTTP layer can have very
    different correct responses:

    - ``MISSING_CAPABILITY`` — the vehicle's VIN is not registered for the
      feature in the manufacturer backend (e.g. CUPRA Born without
      honk-and-flash). Hide the entity at next reload.
    - ``SUBSCRIPTION_EXPIRED`` — paid online-services subscription expired.
      Same vehicle would support the command if the user renewed.
      **Marks the control unavailable for 24 h** (see the warning below).
    - ``NOT_ENTITLED`` — free tier (e.g. We Connect Go) that never
      included remote commands. Same handling as expired but with
      different user messaging.
    - ``WRONG_API_PROFILE`` — newer model uses a different endpoint
      version. Needs the per-VIN command profile from #61.
    - ``VEHICLE_UNREACHABLE`` — car offline / asleep / out of coverage.
      Transient — entity stays available.
    - ``SPIN_REQUIRED`` — already raised as ``ServiceValidationError``
      before reaching the API; included here for completeness.
    - ``INVALID_PAYLOAD`` — our bug. Fix and ship.
    - ``BACKEND_ERROR`` — manufacturer 5xx or unexpected 4xx body.
      Transient; do not derive long-term decisions.
    - ``ATTESTATION_LOCKED`` — VW put this plane behind device attestation
      (Firebase App Check / Play Integrity), which an open-source client
      can't satisfy. Distinct from NOT_ENTITLED: it's NOT a subscription
      problem, so messaging must not send users chasing a phantom renewal.
      Commands are gone on this channel; reads continue via the portal.
      **Marks the control unavailable for 24 h** (see the warning below).
    - ``CLIENT_IDENTITY_REFUSED`` — the vehicle's gateway accepted the S-PIN
      and then refused THIS client's identity for commands: the licence is
      active, the operation is granted, the PIN handshake completed, and the
      command is still refused because some cars only accept commands from
      the manufacturer's own app. Deliberately NOT folded into
      ``ATTESTATION_LOCKED``: that member names a Google/AWS device-attestation
      challenge, this is a legacy grant gap, and — the operative difference —
      ``ATTESTATION_LOCKED`` marks the control unavailable while this one does
      not. Recorded so the log stops saying "unknown" about a cause that was
      measured; changing availability on the strength of it is a separate
      decision that nobody has taken.
    - ``UNKNOWN`` — default. Don't make assumptions.

    **Which of these change what the user sees.** Three of them do, and the
    bullets above said the opposite until this was checked against the code.
    ``record_command_failure`` has exactly two flag-flipping branches:
    ``MISSING_CAPABILITY`` sets ``supported_by_vehicle = False``, and
    ``SUBSCRIPTION_EXPIRED`` / ``NOT_ENTITLED`` / ``ATTESTATION_LOCKED``
    together set ``entitled_by_account = False``. Either flag makes
    ``is_command_known_unsupported`` return True, which an entity turns into
    ``available = False``. The entity is not deleted and a ``retry_after``
    re-probes in 24 hours, which is what "do NOT hide the entity" was reaching
    for — but for a day the control reads as Unavailable, with nothing logged
    to say why.

    Every other member only records ``last_error`` and ``last_error_at``, and
    nothing in the integration reads ``last_error`` at all. So picking a member
    is a choice about AVAILABILITY first and about the log second: reuse one of
    those three and a working control goes dark for a day.
    """

    MISSING_CAPABILITY = "missing_capability"
    SUBSCRIPTION_EXPIRED = "subscription_expired"
    NOT_ENTITLED = "not_entitled"
    WRONG_API_PROFILE = "wrong_api_profile"
    VEHICLE_UNREACHABLE = "vehicle_unreachable"
    SPIN_REQUIRED = "spin_required"
    INVALID_PAYLOAD = "invalid_payload"
    BACKEND_ERROR = "backend_error"
    ATTESTATION_LOCKED = "attestation_locked"
    CLIENT_IDENTITY_REFUSED = "client_identity_refused"
    UNKNOWN = "unknown"


def classify_command_failure(exc: BaseException) -> CommandFailureReason:
    """Map a CARIAD ``APIError`` (or any exception) to a failure reason.

    Conservative on purpose — when in doubt return ``UNKNOWN`` or
    ``BACKEND_ERROR`` rather than ``MISSING_CAPABILITY``. The latter
    leads to entities being permanently hidden, so we only return it for
    backend responses that explicitly say so.

    v1.9.1 (Capability-Filter Phase 2, #56) — body-content sniffing for
    common subscription / spin-error markers so the coordinator can
    auto-update ``FeatureState`` instead of treating every 4xx as
    ``BACKEND_ERROR``. Verified marker strings:

    - ``spin_error`` / ``spinState`` — confirmed live on Audi S6 C8 2021
      (#92): CARIAD BFF returns ``403`` with body
      ``{"error":{"message":"spin_error", "spinState":"DEFINED",
      "remainingTries":3}}`` when S-PIN is required but absent.
    - ``subscription`` / ``expired`` / ``license_required`` — the
      vocabulary used by upstream #47 and migendi's #42 reports
      for paid online-services lapses.
    - ``not_entitled`` / ``entitlement`` — the OLA vocabulary used by
      gleeballs's free-tier We Connect Go report (#51).

    If the body has none of these markers we fall back to the
    HTTP-status-only classification.
    """
    # v2.17.1 (#666) — a locally-raised SpinError (our own guard, e.g. an MBB
    # lock/climate/charge command issued with no S-PIN configured) is a clean
    # "S-PIN required", not an UNKNOWN crash that bubbles as a raw traceback.
    if isinstance(exc, SpinError):
        return CommandFailureReason.SPIN_REQUIRED
    # #584 (@panther7) — an error that already carries the verdict its raiser
    # measured is believed, and believed ABOVE the APIError gate below for the
    # same reason SpinError is: the gate exists to stop us guessing from a body
    # we have not got, and a carried verdict is not a guess.
    #
    # His log had the two halves disagreeing — "classified as unknown" directly
    # above a sentence naming the cause — because the gateway refusal is wrapped
    # in a VehicleCommandError, which is not an APIError and carries no body, so
    # this function returned UNKNOWN before looking at anything the exception
    # held. The raiser had computed the cause and then kept only the prose.
    #
    # Checked by type and not by ``getattr``: an arbitrary exception could carry
    # an unrelated ``failure_reason`` attribute, and the isinstance on the value
    # keeps a stray string from being returned where callers expect a member.
    if isinstance(exc, VehicleCommandError):
        _carried = exc.failure_reason
        if isinstance(_carried, CommandFailureReason):
            return _carried
    if not isinstance(exc, APIError):
        return CommandFailureReason.UNKNOWN

    status = getattr(exc, "status", 0) or 0
    # Read markers from the RAW body attribute, not str(exc): the APIError message
    # is now redacted (no body), and the raw body is the full 4 KB the backend
    # sent, not the old 200-char message slice. (redaction #1355)
    body = (getattr(exc, "body", "") or "").lower()

    # Body-content first — these are unambiguous markers regardless of
    # which 4xx the backend used.
    if "missing-capability" in body or "missing_capability" in body:
        return CommandFailureReason.MISSING_CAPABILITY
    if "spin_error" in body or "spinstate" in body:
        return CommandFailureReason.SPIN_REQUIRED
    # v2.17.3 — the classic Car-Net MBB rolesrights reply for a wrong S-PIN
    # (``mbbc.rolesandrights.invalidSecurityPin``). Without this marker it fell
    # through to the bare ``status == 403`` → NOT_ENTITLED branch, which wrongly
    # flags the account as unentitled and sends the user chasing a phantom
    # subscription renewal. It's just a wrong PIN — actionable, non-hiding.
    if "invalidsecuritypin" in body or "invalid security pin" in body:
        return CommandFailureReason.SPIN_REQUIRED
    # A LOCKED S-PIN (``mbbc.rolesandrights.securityPinLocked``, after too many
    # wrong tries) is ALSO a spin problem, not an entitlement one. Without this
    # marker it fell through to the bare ``status == 403`` → NOT_ENTITLED
    # branch, which HID the command entities for ~24h and told the user to chase
    # a phantom subscription renewal — seen live on a Golf GTE once the S-PIN
    # locked. It's the S-PIN: unlock it in the brand app, then retry. Actionable,
    # non-hiding.
    if (
        "securitypinlocked" in body
        or "security pin locked" in body
        or "pinlocked" in body
    ):
        return CommandFailureReason.SPIN_REQUIRED
    if "subscription" in body and ("expired" in body or "lapsed" in body):
        return CommandFailureReason.SUBSCRIPTION_EXPIRED
    if (
        "not_entitled" in body
        or "not-entitled" in body
        or "license_required" in body
        or "license-required" in body
        or "entitlement" in body
    ):
        return CommandFailureReason.NOT_ENTITLED
    # b13 — device-attestation lock (Firebase App Check / Play Integrity).
    # VW is rolling attestation across its planes in 2026 (it already killed
    # OLA reads with ``missing-device-token``). An open-source client cannot
    # produce these Google-signed tokens, so it's a hard wall — but it is NOT
    # a subscription/entitlement problem, and must not be mislabeled as one
    # (that sends users chasing a phantom renewal). Keyed on the body marker,
    # never on a bare 403, so genuine entitlement 403s still classify below.
    if (
        "missing-device-token" in body
        or "missing_device_token" in body
        or "forbidden device detected" in body
        or "x-firebase-appcheck" in body
        or "firebase-appcheck" in body
        or "appcheck" in body
        or "play integrity" in body
        or "play_integrity" in body
        # v2.17.1 (#666 sweep) — SEAT/CUPRA's wall is AWS WAF, a different
        # SDK challenge but the same "device-attestation, not a subscription
        # problem" class. Classify it here so a WAF block gets the right
        # message instead of a phantom-renewal one.
        or "x-amzn-waf-action" in body
        or "aws-waf-token" in body
        or "aws-waf" in body
        or "waftokenunavailable" in body
    ):
        return CommandFailureReason.ATTESTATION_LOCKED

    # v1.20.3 — Cariad-BFF wraps real upstream backend issues in
    # fake-404 responses with a specific body marker. User-report
    # 2026-05-07 (Audi A4 B9 + Q5 2021 + VW Golf 7) showed all 3
    # vehicles WITH active Audi Connect Plus subscriptions hit the
    # same 404 for write commands. Body sample:
    #   {"error":{"message":"Not Found",
    #     "info":"Upstream service responded with an unexpected status",
    #     "code":4112,"group":2,"retry":true}}
    # The ``retry:true`` + "Upstream service" marker = transient
    # backend issue, NOT missing capability. Classify as
    # BACKEND_ERROR so the entity stays visible (user can retry)
    # instead of being hidden by Capability-Filter Phase 3.
    if (
        "upstream service responded" in body
        or "\"retry\":true" in body
        or "'retry': true" in body
    ):
        return CommandFailureReason.BACKEND_ERROR

    # v2.20.0 — authoritative CARIAD numeric error code. The BFF error envelope
    # carries a numeric ``code`` (the official app's ``BFFError$Code`` enum,
    # e.g. 4112=missingCapability, 4007=connectivityLicenseInactive,
    # 4297=vehicleIsInDeepSleep) that decodes into a named reason. Read it from
    # the RAW body (not the lowercased str(exc), whose keys/casing are lossy).
    # Placed AFTER the retry:true guard above so a transient upstream wrap —
    # which reuses e.g. code 4112 with retry:true — stays BACKEND_ERROR rather
    # than being mis-read as a permanent missing capability that hides the
    # entity. Only the unambiguous codes are mapped; the rest fall through.
    from ._bff_error_codes import (  # noqa: PLC0415
        bff_error_retryable,
        decode_bff_error,
        reason_for_bff_code,
    )

    body_raw = getattr(exc, "body", "") or ""
    decoded = decode_bff_error(body_raw)
    if decoded is not None:
        mapped = reason_for_bff_code(decoded[0])
        if mapped is not None:
            # A retryable upstream wrap must stay transient (entity visible),
            # never a permanent verdict — even when it reuses a "permanent"
            # code. Robust to JSON whitespace (the substring guard above is not).
            if bff_error_retryable(body_raw):
                return CommandFailureReason.BACKEND_ERROR
            return mapped

    # Fall back to status-code-only classification.
    if status == 403:
        return CommandFailureReason.NOT_ENTITLED
    if status == 404:
        # 404 without a body marker is ambiguous: could mean we have
        # the wrong URL (integration bug) OR backend route doesn't
        # exist for this model (missing capability). Keep as
        # WRONG_API_PROFILE — Capability-Filter Phase 2 records the
        # failure for entity-availability tracking but doesn't
        # permanently hide. Phase 3 only hides on confirmed missing-
        # capability body markers.
        return CommandFailureReason.WRONG_API_PROFILE
    if status >= 500:
        return CommandFailureReason.BACKEND_ERROR
    if status == 400:
        # 400 with `internal-error` is ambiguous — could be expired
        # subscription, could be a transient backend error, could be
        # our payload. We can't tell from the HTTP layer alone, so we
        # return BACKEND_ERROR (the safe default) and let the
        # coordinator decide based on entitlement state if known.
        return CommandFailureReason.BACKEND_ERROR
    return CommandFailureReason.UNKNOWN


class CariadError(Exception):
    """Base exception for all CARIAD client errors.

    #1809 — ``oauth_error``/``oauth_error_description`` carry the OAuth2 error
    fields of a token-endpoint rejection when the raiser could parse them.
    Same contract as ``APIError.body`` below: the MESSAGE stays redacted and
    these are ATTRIBUTES for classification only (#1355). They matter because
    ``error`` alone is ambiguous — a bare ``invalid_grant`` is produced by an
    account with no MBB enrolment, by an audience mismatch (#464), by a failed
    register and by a 5xx alike, and only ``error_description`` separates them.
    Never interpolate the description into a message, a log line or a
    user-facing string: it can embed an account UUID.
    """

    oauth_error: str = ""
    oauth_error_description: str = ""


class AuthenticationError(CariadError):
    """Login failed — wrong credentials or account issue."""

    # #2284 — the HTTP status the identity or token endpoint answered with, where
    # the raiser knows it. Kept off the message text on purpose: only this
    # integer may travel on to the stale-data repair, never the text.
    status: int | None = None


class InvalidCredentialsError(AuthenticationError):
    """The identity provider REJECTED the email/password pair itself.

    Raised only where the upstream genuinely said "these credentials are wrong"
    (the vw.de authproxy's HTTP 401 on the credential POST). Everything else a
    login can fail with — a redirect loop, a dead SSO session, an unrecognised
    challenge page, a portal outage, a 4xx carrying its own reason — stays a
    plain ``AuthenticationError`` so the UI can say something true instead of
    blaming the user's password.

    #1679 (@Fishermanjb) and #1313 (@realynot) both reported "invalid
    credentials" while the same credentials signed in fine on volkswagen.de, and
    both config-flow sites mapped EVERY ``AuthenticationError`` to the same
    "email or password incorrect". #957 had already noticed that and added a log
    line, but left the user-facing verdict unchanged — this is the other half.
    """


class WebsiteLoginIncompleteError(AuthenticationError):
    """The volkswagen.de sign-in did not end back on volkswagen.de.

    Raised by the website authproxy's ``_finalise_login`` when the chain stops
    on another host or on a page whose address carries an ``error`` parameter.
    The message names that landing point (host and path only, or the error
    token), never the query.

    After the e-mail code this is NOT a refused code: the code check treats only
    an HTTP error or a return to the challenge page as a refusal. #2200
    (@zdravac) was told "that e-mail code was not accepted" for exactly this
    case, with nothing in the log to say where the sign-in had ended. Kept a
    subclass of ``AuthenticationError`` so every caller that handles the parent
    behaves as before.
    """


class WebsiteConsentRequiredError(WebsiteLoginIncompleteError):
    """The volkswagen.de sign-in stopped on a consent page of the account.

    Two pages are known: ``identity.vwgroup.io/.../consent`` (#2200, @zdravac,
    on 5.6.1: a consent question on the account, after the e-mail code) and an
    optional hook on ``consent.vwgroup.io/hooks/...`` that the connector could
    not decline, because the page offered no skip link or the decline request
    failed (#1827). Both got past it only by answering it once in a normal browser
    sign-in at volkswagen.de, which is what the dialog now says instead of
    "failed at a later step, see the log". The integration does not answer the
    question for the user.

    A subclass of ``WebsiteLoginIncompleteError``, so every handler of the
    parent keeps working.
    """


class TokenRefreshRetryError(CariadError):
    """A token refresh was rejected TRANSIENTLY — not a dead refresh token.

    A refresh exchange can fail for reasons a fresh login does NOT fix: a
    transient ``invalid_client`` / ``server_error`` / 5xx / network blip. Only a
    genuinely dead grant (``invalid_grant``) needs a new login. Classifying the
    rest as this error — deliberately a sibling of ``AuthenticationError``, NOT a
    subclass — keeps a temporary hiccup from bouncing the user to a fresh QR /
    credential reauth prompt: the poll loop reauths ONLY on ``AuthenticationError``
    (``isinstance`` check), so this falls through to the transient-retry path and
    the entry stays live until the next poll. Do NOT make it a subclass of
    ``AuthenticationError`` — a test pins that, because it would silently undo the
    whole point."""


class NorthAmericaAttestationError(AuthenticationError):
    """#1165/#659 — VW North America blocks the sign-in token exchange behind
    Play-Integrity device attestation (~2026-07-30). The con-veh host 401s with a
    CarnetSP INVALID_REQUEST body BEFORE any vehicle read, so it looks identical to
    a wrong password and NA owners loop re-entering credentials. Raised so the
    config flow can surface the real reason instead of ``invalid_credentials``."""


class EuropeAttestationError(AuthenticationError):
    """#1712 — the EU twin of the above, on the CARIAD BFF token endpoint.

    The login itself works: the right page, the right POST, ``authenticated``,
    and an authorization code comes back. Trading that code for a token is what
    fails, with ``400`` and the OAuth error ``invalid assertion headers`` — a
    statement about the headers we sign the request with, not about the account.

    Grounded in the shipping app rather than inferred: myAudi 5.8.1 carries no
    ``qmauth`` symbol in any of its six DEX files or its native libraries, nor
    the HMAC secret this integration signs ``x-qmauth`` with, while it does
    carry the Play Integrity client (``StandardIntegrityManager``,
    ``requestIntegrityToken``) and still sends ``x-assertion``. The app has
    moved from the HMAC scheme to a Google-signed attestation token bound to
    VW's package and signing certificate, which very likely no open-source
    client can mint.

    Raised once every qmauth secret in the chain has drawn that answer (one
    stale secret alone is not proof: the chain keeps the prior pair for VW
    re-rotations). The remaining client_id candidates cannot change an answer
    about the headers, and walking them costs six rejected sign-ins per login
    on Audi and eight on VW EU against an endpoint this project elsewhere warns about rate-limiting
    (``RateLimitError``). ``authenticate()`` hands it on when the portal
    fallback then fails generically, so the user hears this instead of
    "invalid credentials"."""


class TermsAndConditionsError(AuthenticationError):
    """Terms and conditions must be accepted in the app before API access."""

    def __init__(self) -> None:
        super().__init__(
            "Terms and conditions pending. Open the brand app, sign in, and accept."
        )


class MarketingConsentError(AuthenticationError):
    """New privacy/marketing consent required."""

    def __init__(self) -> None:
        super().__init__(
            "Privacy consent required. App → Profile → Consents."
        )


class TwoFactorRequiredError(AuthenticationError):
    """2FA challenge — must be resolved once in the app."""

    def __init__(self) -> None:
        super().__init__(
            "2FA required. Sign in manually in the brand app once to confirm."
        )


class EmailTwoFactorRequiredError(TwoFactorRequiredError):
    """v2.2.0 (#183 follow-on) — Email-OTP 2FA challenge.

    Discriminated subclass of ``TwoFactorRequiredError`` for the case
    where the IDP issued an **email OTP** rather than an authenticator-
    app TOTP code. Detected via the ``/u/email-challenge`` URL fragment
    (Auth0 path) or ``email-otp`` / ``email-code`` body markers (Legacy
    path).

    UX matters: Email-2FA users need to check their **inbox** (and
    potentially spam) for a 6-digit code from VAG IDP, while TOTP users
    need their authenticator-app rolling code. Different messages →
    different mental models.

    Both flows ultimately need a one-time human ack in the brand app
    before headless API access works, so the Repair-issue surfacing is
    identical except for the actionable text. ``isinstance(err,
    TwoFactorRequiredError)`` keeps the existing handler chain working.
    """

    def __init__(self) -> None:
        # Skip parent's __init__ — we want the more specific message
        AuthenticationError.__init__(
            self,
            "Email 2FA required. Check your inbox (and spam) for a 6-digit "
            "code from VAG IDP, then sign in manually in the brand app once.",
        )


class PorscheCaptchaRequiredError(AuthenticationError):
    """b19 (#1337, CJNE-comparison #12a) — Porsche's Auth0 tenant rendered a
    captcha challenge instead of continuing the login redirect chain.

    Carries what the interactive config-flow step needs to resume the SAME PKCE
    transaction after the user solves it (the verifier cannot be regenerated —
    it is bound to the original ``/authorize`` request), the same way
    CJNE/pyporscheconnectapi's ``PorscheCaptchaRequiredError`` does.

    ``resume`` (G5, #1337) is present only for a captcha that appears LATER in
    the flow than the identifier step — i.e. in the post-password redirect chain
    (which CJNE never sees, because their login completes). It is an opaque
    descriptor ``{"url": <screen POST url>, "form": <ACUL submittedFormData +
    state>}`` that lets the resume replay the solved captcha back to the exact
    ACUL screen that presented it, instead of re-driving identifier + password.
    ``None`` means the classic identifier-step captcha, which resumes by
    re-POSTing the identifier with the ``captcha`` field (unchanged).

    ``cookie_jar`` (#1752) is the jar the attempt that raised this was using.
    Auth0 binds a login transaction to a session cookie as well as to the
    ``state`` parameter, so a resume that replays the solved captcha from an
    empty jar is a different session as far as the tenant is concerned. The
    jar is a plain in-memory object, independent of the connection that
    collected the cookies, so handing it over costs nothing and keeps no
    socket open across the pause while the user reads the image.
    """

    def __init__(
        self,
        captcha_image: str,
        state: str,
        code_verifier: str,
        resume: dict | None = None,
        cookie_jar: Any | None = None,
    ) -> None:
        super().__init__(
            "Porsche requires a captcha to be solved — the interactive setup "
            "step will show it. If it cannot be cleared, sign in once in the "
            "Porsche app from the same network."
        )
        self.captcha_image = captcha_image
        self.state = state
        self.code_verifier = code_verifier
        self.resume = resume
        self.cookie_jar = cookie_jar


class PorscheLoginWallError(AuthenticationError):
    """b23 (#1337, @Hollywoodchaos + @mps222 on v4.7.2) — the Porsche login got
    *past* credentials (identifier + password were accepted) but the Auth0
    redirect chain ended on a rendered page instead of an authorization code:
    a captcha/consent wall the headless flow can't clear (observed at
    ``my.porsche.com`` after the passkey-enrollment screen was already
    declined).

    Distinct from the plain ``AuthenticationError`` raised for an actual 401/400
    on the identifier/password step, so the config flow stops telling these
    users "email or password incorrect" (their credentials are verified-good)
    and instead names the real wall — mirroring how ``NorthAmericaAttestation
    Error`` rescued the VW-NA case. Carries no secret; the message is static."""

    def __init__(self, screen: str = "", marker: str = "") -> None:
        # v4.7.8 (#1337) — name WHAT was hit. ``screen`` is "host/acul-screen-
        # name" (e.g. "my.porsche.com/unknown"), ``marker`` the secret-free page
        # marker (title + keyword flags). Both are already-redacted by
        # construction (no URL/query/body/token), so they may travel into the
        # WARNING log line, the abort dialog and the one-click GitHub report —
        # the datapoint every wall report so far was missing.
        where = f" (screen: {screen}; {marker})" if screen or marker else ""
        super().__init__(
            "Porsche login reached a captcha/consent screen after the password "
            f"step that a headless login cannot complete — credentials are fine{where}."
        )
        self.screen = screen
        self.marker = marker


class PortalInteractionRequiredError(AuthenticationError):
    """v2.15.4 (#527) — the EU Data Act portal login stopped on a step that
    needs a one-time human action in the browser/app, but is NOT a wrong-
    credentials case.

    Examples: a portal onboarding / region-selection wall, a soft block, or
    any signin-service interstitial we recognise as non-credential but that
    doesn't fit the existing T&C / marketing-consent / 2FA buckets.

    Distinct from ``AuthenticationError`` so the config-flow + coordinator
    surface a non-credential message — #527 reporters with valid passwords
    were being told to "check email and password" because the portal
    connector flattened every non-redirect landing to the credential
    catch-all. Carrying a specific (secret-free) reason lets the UI explain
    what actually happened.
    """

    def __init__(self, reason: str = "") -> None:
        msg = (
            "EU Data Act portal login needs a one-time action in the browser "
            "or brand app before headless access works"
        )
        if reason:
            msg += f" ({reason})"
        msg += ". This is NOT a wrong-password problem."
        super().__init__(msg)
        self.reason = reason


class PortalSessionExpiredError(AuthenticationError):
    """b12 (#1340 @cyrano330) — the IDK login AND the EU Data Act portal login
    both succeeded, but the portal then returned 401 on the vehicle enumeration
    even after a fresh re-login/refresh — i.e. the portal won't authorise an
    otherwise-valid session.

    Distinct from ``AuthenticationError`` so the coordinator surfaces the
    ``data_act_session_expired`` repair (re-login via the OptionsFlow) instead of
    the credential catch-all — the password is provably fine (the login returned
    an auth code), so telling the user to re-type it is wrong. Only raised on the
    SECOND enumeration 401, which is reachable only after a successful login.
    """

    def __init__(self, reason: str = "") -> None:
        msg = (
            "EU Data Act portal returned 401 on vehicle enumeration after a "
            "successful login"
        )
        if reason:
            msg += f" ({reason})"
        msg += ". This is NOT a wrong-password problem — the portal session "
        msg += "needs re-establishing."
        super().__init__(msg)
        self.reason = reason


class DeviceLoginExpiredError(AuthenticationError):
    """#1813 (ratclma, Audi Q4 e-tron UK) — the entry was created through the
    app device-login and stores no password, its tokens can no longer be
    renewed, and so no login strategy in the chain can possibly succeed.

    Distinct from ``AuthenticationError`` for the same reason
    ``PortalSessionExpiredError`` is: the credential catch-all would tell the
    user to fix a password. Here that is not merely unhelpful but impossible,
    because the entry has no password to fix (its username is the BrandID
    ``sub`` UUID). The recovery is to re-run the sign-in, which
    ``config_flow`` already routes these entries to (#845/#835).

    Raised BEFORE any request goes out. Previously such an entry ran all three
    email+password strategies on every attempt, which put the account UUID into
    the identity service's email field, earned a ``validator.email.invalid``
    that the classifier read as a portal-interaction problem, and told a UK
    owner to go and act in a portal his car cannot use.
    """

    def __init__(self, reason: str = "") -> None:
        msg = (
            "The device-login session for this entry has expired and cannot be "
            "renewed on its own"
        )
        if reason:
            msg += f" ({reason})"
        msg += (
            ". This entry was created by scanning the sign-in code, so there "
            "are no stored credentials to retry with: open the integration and "
            "sign in again to restore it."
        )
        super().__init__(msg)
        self.reason = reason


class RateLimitError(CariadError):
    """Account temporarily blocked by VAG rate limiter."""

    def __init__(self) -> None:
        super().__init__(
            "Account temporarily rate-limited. Wait 15 minutes, then retry."
        )


class UpstreamUnavailableError(CariadError):
    """v2.5.7 (#313 follow-on) — VAG backend (CARIAD-BFF / Azure WAF)
    is returning HTTP 5xx on requests that would normally succeed.

    Distinct from ``AuthenticationError`` so the config-flow + Repair
    surface can show a non-credentials message: it's NOT the user's
    password, it's VW's server side. Users were re-configuring their
    integration during the 2026-05-28 + 2026-05-29 502-storms because
    the failure looked like "wrong credentials" — this exception class
    + dedicated strings.json key prevents that misdiagnosis.

    Cross-references for the 502-storm class of failure:
    - evcc #30280 + #30324 (2026-05-29)
    - ioBroker.vw-connect #425 + #426 (2026-05-28 14:00 UTC onward)
    - our #309 moltke69 + 9mrcookie9 fresh dumps (2026-05-29)
    """

    def __init__(self, status: int, brand: str = "") -> None:
        msg = (
            f"VAG backend temporarily unavailable (HTTP {status})"
        )
        if brand:
            msg += f" for brand {brand}"
        msg += (
            ". This is a server-side issue at VW, not a credentials problem. "
            "Please wait 5–15 minutes and try again. Do NOT reconfigure the "
            "integration."
        )
        super().__init__(msg)
        self.status = status
        self.brand = brand


class TokenExpiredError(CariadError):
    """Access token expired and could not be refreshed."""


class SpinError(CariadError):
    """S-PIN required or incorrect — needed for lock/unlock commands."""


class VehicleNotFoundError(CariadError):
    """VIN not found in the account garage."""

    def __init__(self, vin: str) -> None:
        # Mask the VIN in the message — VehicleNotFoundError is logged/re-raised
        # via str() on the poll + command paths; keep the raw VIN as an attribute.
        masked = f"…{vin[-6:]}" if isinstance(vin, str) and len(vin) >= 6 else "?"
        super().__init__(f"Vehicle {masked} not found in account garage.")
        self.vin = vin


class VehicleCommandError(CariadError):
    """Remote command rejected or timed out."""

    def __init__(
        self,
        command: str,
        reason: str = "",
        *,
        failure_reason: CommandFailureReason | None = None,
    ) -> None:
        msg = f"Command '{command}' failed"
        if reason:
            msg += f": {reason}"
        super().__init__(msg)
        self.command = command
        #: #584 (@panther7) — the machine-readable twin of the prose below.
        #: ``classify_command_failure`` used to bail out to ``UNKNOWN`` for any
        #: exception that is not an ``APIError``, and this class is not one, so
        #: a refusal whose cause had ALREADY been measured was filed as "cause
        #: unknown" — and his log showed the two statements side by side:
        #: "command_unlock(***) classified as unknown" directly above a sentence
        #: naming the cause exactly. The prose was right; the enum was wrong.
        #: Left as None by every raiser that genuinely does not know. Setting it
        #: to a member that marks the control unavailable is a decision about
        #: AVAILABILITY, not about logging — see ``CommandFailureReason``.
        self.failure_reason = failure_reason
        #: #584 (@Joassens) — the reason, kept separately so the coordinator can
        #: put it in the LOG as well as in the error Home Assistant surfaces.
        #: It used to log the exception's class and HTTP status only, with a
        #: comment explaining why: a raw ``str(err)`` can carry the VIN-bearing
        #: command URL for other exception types that land in the same handler.
        #: That reasoning is sound and stays — but it does not apply here. Every
        #: reason in this class is prose written for the owner to read and is
        #: already shown to them in the UI, so the one failure that bothered to
        #: explain itself was the one the log file could not describe.
        self.reason = reason


class AuthProxyUnavailableError(CariadError):
    """The volkswagen.de authproxy answered with a server error, so nothing can
    be concluded about the session.

    #1679 / #1313 — when www.volkswagen.de began serving ``/app/authproxy/*``
    over HTTP/2 only, every HTTP/1.1 request got a **502**. The silent-resume
    path read that as "the SSO session is dead", because a 502 is returned FOR
    the login path and therefore looks like a landing back on it. Two things
    followed, both wrong and both reported by users:

    * it then ran a credential re-login — POSTing the stored password and, for
      accounts on the e-mail challenge, triggering an OTP mail — to recover from
      a server outage it could not recover from;
    * and it told people their session had expired and they had to re-add the
      channel, while @fschulte2812's cookies from three days earlier were still
      perfectly valid.

    A 5xx says nothing about credentials or cookies, so it gets its own error:
    the caller treats it as "this channel is unavailable right now", leaves the
    stored session alone, and does not arm a re-authentication.

    #1969 (@Ra72xx) — the class is named for an *unavailable* site and its
    docstring is about 5xx, but the OTP step raised it for **every** status
    from 400 upwards. The config flow therefore told him "VW backend
    temporarily unavailable, wait 5-15 minutes" for a 400 that repeated every
    time. The verdict was right about the cause (his code and password are not
    the problem; the code is only sent AFTER the password is accepted, #1843)
    and wrong about what to do, because a 4xx that repeats is not an outage.

    So the raise site now records what it knew and threw away: the status, and
    the reason the site's own error page gave. A caller that can show a better
    message reads ``status`` to tell a transient 5xx from a refusal; nothing is
    forced to, since both default to None and ``str(err)`` is unchanged in
    shape.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        #: The site's own error text, parsed from the page it landed on.
        #: Discarding this is what left #1969 with a bare number.
        self.reason = reason


class APIError(CariadError):
    """Unexpected API response."""

    def __init__(self, status: int, url: str, body: str = "") -> None:
        # Message is REDACTED: many call sites log or re-raise ``str(APIError)``,
        # and the raw url (VIN/UUID path, token query) + response body would leak
        # there. The raw url/body are kept as ATTRIBUTES below for classification
        # and retry; only the human-facing message is masked. (#1355)
        super().__init__(f"API error {status} for {_redact_url(url)}")
        self.status = status
        self.url = url
        # v2.9.0 - keep the raw body around so callers can inspect for
        # backend-specific markers (e.g. account-lock detection in
        # base.py reads 403 bodies for throttling-marker substrings).
        # Truncated to 4 KB so a hostile redirect to an HTML error page
        # cannot blow up memory when we keep the exception in a
        # sliding-window history.
        self.body = body[:4096] if isinstance(body, str) else ""
