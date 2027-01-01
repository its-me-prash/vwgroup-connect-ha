# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Config flow for VW Group Connect — setup, reconfigure, and re-authentication."""

from __future__ import annotations

import logging
import secrets
from typing import Any


from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    DeviceSelector,
    DeviceSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    QrCodeSelector,
    QrCodeSelectorConfig,
    QrErrorCorrectionLevel,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from ._version import integration_version
from ._vol import vol

from ._vwde_reauth import VwDeReauthMixin
from .const import (
    BRANDS,
    CONF_ABRP_API_KEY,
    CONF_ABRP_ENABLE,
    CONF_ABRP_USER_TOKEN,
    CONF_BATTERY_NOMINAL_KWH,
    CONF_FUEL_TANK_CAPACITY,
    CONF_STALE_THRESHOLD_HOURS,
    CONF_KEEP_RAW_DATASETS,
    CONF_CACHE_RENDER_IMAGES,
    CONF_SHOW_MAINTAINER_NOTICES,
    CONF_BRAND,
    CONF_CLIENT_ID_OVERRIDE,
    CONF_CONFIRM_TIMEOUT_S,
    CONF_COUNTRY,
    CONF_DRIVEPULSE_LINKS,
    CONF_EU_DATA_ACT_AUTO_KICKOFF,
    CONF_ENABLE_PUSH_AUDI_VW,
    CONF_ENABLE_PUSH_FCM,
    CONF_ENABLE_PUSH_MQTT,
    CONF_ENABLE_REVERSE_GEOCODING,
    CONF_FORCE_PPE_CLIMATE,
    CONF_MBB_COMMAND_CHANNEL,
    CONF_CAPTCHA_CODE,
    CONF_MBB_COMMAND_FALLBACK,
    CONF_MBB_COMMANDS_BLOCKED_REASON,
    CONF_MEB_COMMANDS_UNAVAILABLE,
    CONF_MBB_COMMAND_CLIENT_ID,
    CONF_MBB_COMMAND_TOKENS,
    CONF_MBB_EUDP_COMMAND_OPTIN_VINS,
    CONF_MBB_VINS,
    CONF_READ_ONLY,
    CONF_SCAN_INTERVAL,
    CONF_SPIN,
    CONF_SPIN_BY_VIN,
    CONF_HIDE_EMPTY_ENTITIES,
    CONF_SUPPLEMENTARY_AUTHPROXY,
    CONF_SUPPLEMENTARY_AUTHPROXY_COOKIES,
    CONF_TEST_COHORT,
    CONF_VWDE_CRED_RELOGIN,
    CONF_SUPPLEMENTARY_EU_PORTAL,
    CONF_SUPPLEMENTARY_EU_PORTAL_PASSWORD,
    CONF_SUPPLEMENTARY_EU_PORTAL_USERNAME,
    CONF_VWEU_TWOWAY_ADDED_EU_PORTAL,
    CONF_SUPPLEMENTARY_TIBBER,
    CONF_SUPPLEMENTARY_TIBBER_TOKENS,
    CONF_WEBSITE_AUTHPROXY,
    CONF_WEBSITE_COOKIES,
    DEFAULT_CONFIRM_TIMEOUT_S,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STALE_THRESHOLD_HOURS,
    MAX_CONFIRM_TIMEOUT_S,
    MAX_STALE_THRESHOLD_HOURS,
    MIN_CONFIRM_TIMEOUT_S,
    MIN_STALE_THRESHOLD_HOURS,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


def _brand_label(brand: str) -> str:
    """Display label for a brand, safe for brands offered in the picker but
    absent from the ``BRANDS`` map — e.g. Bentley, which rides the Audi IDK
    tenant and is deliberately kept out of ``BRANDS`` (which is parity-locked
    to DEEPLINK_SCHEMES + capabilities). Falls back to a title-cased name so
    entry-title formatting never KeyErrors."""
    return BRANDS.get(brand, brand.replace("_", " ").title())


#: #1801 (@benbrummer) — brands allowed to add the supplementary
#: volkswagen.de read channel.
#:
#: This was a bare ``!= "volkswagen"`` and refused Commercial Vehicles for no
#: measured reason: nothing downstream of the gate is brand-specific, the
#: connector is volkswagen.de for every caller (it used to take a ``brand``
#: argument that was never read — removed in #1805), and the two
#: brands are already treated as one thing where it matters most — Commercial
#: Vehicles uses the same We Connect app, and its EU Data Act configuration is
#: the Volkswagen one with a different state name (#1316). The reporter's own
#: T6.1 returns an identical entity count and identical values whether the
#: entry is set up as Volkswagen EU or as Commercial Vehicles.
#:
#: What is NOT established is whether volkswagen.de serves a Commercial VIN
#: once the sign-in is allowed to start. That is a question about VW's site,
#: and the gate was the thing preventing anyone from asking it. The channel is
#: read-only, so the cost of being wrong is a failed sign-in the owner sees
#: immediately — not a silent one. If it turns out Commercial VINs are not
#: served, the gate comes back WITH a reason attached to it.
#:
#: The abort string ("This channel is only available for Volkswagen") stays
#: correct in all twelve languages: both members are Volkswagen.
_VWDE_BRANDS = frozenset({"volkswagen", "volkswagen_commercial"})

#: #2138 — options-form switch (never stored) that starts the one-way change of
#: an existing entry to the volkswagen.de-only mode.
CONF_SWITCH_VWDE_ONLY = "switch_vwde_only"

# ── Brand selector options with icons ────────────────────────────────────────
# HA renders these as a visual select list (not a plain dropdown)
_BRAND_OPTIONS: list[SelectOptionDict] = [
    SelectOptionDict(value="audi",          label="Audi (myAudi)"),
    SelectOptionDict(value="volkswagen",    label="Volkswagen EU (WeConnect ID)"),
    # #1316 — VW Commercial Vehicles (Nutzfahrzeuge): separate EU-Data-Act realm.
    SelectOptionDict(value="volkswagen_commercial", label="Volkswagen Commercial Vehicles"),
    SelectOptionDict(value="skoda",         label="Škoda (MyŠkoda)"),
    SelectOptionDict(value="seat",          label="SEAT"),
    SelectOptionDict(value="cupra",         label="CUPRA"),
    SelectOptionDict(value="volkswagen_na", label="Volkswagen US / CA"),
    SelectOptionDict(value="audi_na",       label="Audi US / CA (experimental)"),
    SelectOptionDict(value="porsche",       label="Porsche (My Porsche) — experimental, login may fail"),
    # v2.14.11 — Bentley (login+read; Audi IDK tenant). Two-way live-test gated.
    SelectOptionDict(value="bentley",       label="Bentley (My Bentley)"),
    # plug&play OBD-dongle cloud reader for pre-connectivity Audi cars (read-only).
    SelectOptionDict(value="audi_acpp",     label="Audi plug&play — OBD dongle (older cars)"),
]

_BRAND_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=_BRAND_OPTIONS,
        mode=SelectSelectorMode.LIST,   # visual radio-button list, not dropdown
        translation_key="brand",
    )
)

_USERNAME_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="email")
)

_PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)

# v2.15.1 (#503) — Volkswagen US/Canada region picker. Only relevant for the
# volkswagen_na brand (US vs CA pick different MYVW client_id + API host); all
# other brands ignore the stored value. Inline English option labels (no
# translation_key) so we don't add per-option i18n keys to all 9 string files.
_COUNTRY_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[
            SelectOptionDict(value="us", label="United States"),
            SelectOptionDict(value="ca", label="Canada"),
        ],
        mode=SelectSelectorMode.DROPDOWN,
    )
)

_SPIN_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
)

_MFA_SELECTOR = TextSelector(
    TextSelectorConfig(
        type=TextSelectorType.NUMBER,
        autocomplete="one-time-code",
    )
)

_INTERVAL_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=MIN_SCAN_INTERVAL,
        max=60,
        step=1,
        mode=NumberSelectorMode.SLIDER,
        unit_of_measurement="min",
    )
)

# Nameplate NET battery capacity for the optional State-of-Health sensor. 0 = off.
_KWH_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=0,
        max=250,
        step=0.1,
        mode=NumberSelectorMode.BOX,
        unit_of_measurement="kWh",
    )
)

# #2209 - capture age in hours before "Data stale" switches on.
_STALE_HOURS_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=MIN_STALE_THRESHOLD_HOURS,
        max=MAX_STALE_THRESHOLD_HOURS,
        step=1,
        mode=NumberSelectorMode.BOX,
        unit_of_measurement="h",
    )
)

_LITERS_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=0,
        max=200,
        step=1,
        mode=NumberSelectorMode.BOX,
        unit_of_measurement="L",
    )
)

# #2756 — seconds to poll a just-accepted command for confirmation before
# reporting it unconfirmed. 30 s is the old fixed window; raise it for a car
# that wakes slowly.
_CONFIRM_TIMEOUT_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=MIN_CONFIRM_TIMEOUT_S,
        max=MAX_CONFIRM_TIMEOUT_S,
        step=5,
        mode=NumberSelectorMode.BOX,
        unit_of_measurement="s",
    )
)

_BOOL_SELECTOR = BooleanSelector()


def _valid_ipv4_port(value: str) -> bool:
    """True for an ``IPv4:port`` pairing address (local validation, #968)."""
    import ipaddress  # noqa: PLC0415

    host, sep, port = value.rpartition(":")
    if not sep or not host or not port.isdigit():
        return False
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return 1 <= int(port) <= 65535


# ── Credential validation ─────────────────────────────────────────────────────

async def _validate_credentials(
    hass: HomeAssistant, brand: str, username: str, password: str,
    mfa_code: str | None = None,
    country: str = "us",
    *,
    captcha_code: str | None = None,
    captcha_state: str | None = None,
    captcha_verifier: str | None = None,
    captcha_resume: dict | None = None,
    cookie_jar: Any | None = None,
) -> dict[str, Any] | None:
    """Validate credentials by authenticating with the CARIAD API.

    ``captcha_code``/``captcha_state``/``captcha_verifier`` (b19, #1337,
    CJNE-comparison #12) only apply to Porsche's Auth0 flow — resuming a
    login that :class:`PorscheCaptchaRequiredError` interrupted. Other
    brands' ``authenticate()`` signatures don't accept these kwargs, so they
    are forwarded only when ``brand == "porsche"``.
    """
    import aiohttp  # noqa: PLC0415
    from .cariad import CariadClientFactory  # noqa: PLC0415
    from .cariad.api.porsche import PorscheClient  # noqa: PLC0415
    from .cariad.exceptions import (  # noqa: PLC0415
        AuthenticationError,
        EuropeAttestationError,
        MarketingConsentError,
        NorthAmericaAttestationError,
        PorscheCaptchaRequiredError,
        PorscheLoginWallError,
        PortalInteractionRequiredError,
        RateLimitError,
        TermsAndConditionsError,
        TwoFactorRequiredError,
        UpstreamUnavailableError,
    )

    connector = aiohttp.TCPConnector(ssl=True)
    # #1752 — on a captcha resume the caller hands back the jar the attempt
    # that RAISED the captcha was using. Auth0 binds the login transaction to
    # a session cookie as well as to ``state``, so replaying a solved captcha
    # from a fresh empty jar presents itself as a different session: the
    # transaction the user just solved for is not the one we come back on.
    # Every working third-party Porsche client keeps one jar alive across
    # that pause; we were the only one rebuilding it empty.
    #
    # The JAR travels, not the session. It is plain memory with no socket
    # attached, and closing a ClientSession does not empty the jar it was
    # given — so nothing stays open while the user reads the image.
    async with aiohttp.ClientSession(
        connector=connector,
        cookie_jar=cookie_jar or aiohttp.CookieJar(unsafe=True),
    ) as auth_session:
        client = CariadClientFactory.create(
            brand, auth_session, username, password, country=country
        )
        # Hand the client the HA instance locale, exactly as the coordinator does
        # after it builds its own. Without this the INTERACTIVE login — the one a
        # user actually performs, and the one that produces the wall captures the
        # Porsche locale hints exist for — went out with no locale at all: the
        # coordinator deliberately avoids a second interactive login (it bridges
        # the token from here and refreshes instead), so its own locale-carrying
        # login only runs once the refresh token has died. Fail-soft: a missing
        # hass.config value must never break a login.
        # setattr, not attribute assignment: the factory's return type is a union
        # and only some members declare these, so a direct assignment fails mypy
        # strict. Same call shape the coordinator uses.
        try:
            setattr(client, "_ha_language", hass.config.language or "")
            setattr(client, "_ha_country", hass.config.country or "")
        except Exception:  # noqa: BLE001
            pass
        try:
            # isinstance (not brand == "porsche") so mypy narrows client to
            # PorscheClient here — its authenticate() is the only one with
            # these kwargs; every other brand client's signature would
            # reject them.
            if isinstance(client, PorscheClient) and captcha_code:
                await client.authenticate(
                    mfa_code=mfa_code,
                    captcha_code=captcha_code,
                    resume_state=captcha_state,
                    resume_verifier=captcha_verifier,
                    captcha_resume=captcha_resume,
                )
            else:
                await client.authenticate(mfa_code=mfa_code)
        except PorscheCaptchaRequiredError as err:
            # Let the config flow catch this directly — it carries the
            # captcha image/state/verifier the caller needs to show the
            # solving form, which a plain ValueError string can't carry
            # cleanly. Must precede the generic AuthenticationError catch
            # below (it is a subclass).
            #
            # #1752 — hand the jar out with it. This is the only place that
            # knows which jar the raising attempt used, and the ``async with``
            # below is about to close the session around it.
            err.cookie_jar = auth_session.cookie_jar
            raise
        except TermsAndConditionsError as err:
            raise ValueError("terms_and_conditions") from err
        except MarketingConsentError as err:
            raise ValueError("marketing_consent") from err
        except TwoFactorRequiredError as err:
            raise ValueError(f"two_factor_required:{err}") from err
        except RateLimitError as err:
            raise ValueError("too_many_requests") from err
        except UpstreamUnavailableError as err:
            # v2.5.7 — 5xx from CARIAD-BFF token endpoint = VW server-side
            # incident, NOT bad credentials. Surface as a distinct error
            # so users do not reconfigure their integration in a panic.
            _LOGGER.warning(
                "VW Group Connect (%s): upstream VW backend unavailable: %s",
                brand, err,
            )
            raise ValueError("upstream_unavailable") from err
        except NorthAmericaAttestationError as err:
            # #1165/#659 — NA sign-in blocked by VW Play-Integrity, NOT a wrong
            # password. Surface the real reason so NA owners stop looping on the
            # credentials step. Must precede the generic AuthenticationError catch
            # (it is a subclass).
            _LOGGER.warning(
                "VW Group Connect (%s): North America sign-in blocked by VW "
                "device attestation (not a credentials problem): %s", brand, err,
            )
            raise ValueError("na_signin_attestation") from err
        except EuropeAttestationError as err:
            # #1712 — the EU twin. The login worked and an authorization code
            # came back; the token exchange refused the assertion headers. Also
            # a subclass of AuthenticationError, so it must precede that catch,
            # or VW EU and Audi owners are told their password is wrong.
            _LOGGER.warning(
                "VW Group Connect (%s): sign-in blocked by VW device "
                "attestation (not a credentials problem): %s", brand, err,
            )
            raise ValueError("eu_signin_attestation") from err
        except PorscheLoginWallError as err:
            # b23 (#1337) — login got past credentials but hit a captcha/consent
            # wall in the redirect chain. NOT a wrong password (both reporters
            # verified theirs at my.porsche.com). Must precede the generic
            # AuthenticationError catch (it is a subclass) so these users stop
            # being told "email/password incorrect".
            _LOGGER.warning(
                "VW Group Connect (%s): login reached a Porsche captcha/consent "
                "wall past the password step (not a credentials problem): %s",
                brand, err,
            )
            # v4.7.8 — carry the wall's screen/marker through the ValueError so
            # the step handlers can put it into the one-click report.
            raise ValueError(
                f"porsche_login_wall:{err.screen}|{err.marker}"
            ) from err
        except PortalInteractionRequiredError as err:
            # #2688/#465 — the EU Data Act portal stopped on a one-time
            # interactive step (consent / onboarding / region / a changed
            # sign-in / a temporary block), NOT a wrong password. As a subclass
            # of AuthenticationError this must precede the generic catch, or a
            # valid-credential VW EU owner is told their password is wrong on
            # reauth. Mirrors _oportal_test_login (the options-flow validator).
            _LOGGER.warning(
                "VW Group Connect (%s): the portal needs a one-time interactive "
                "step, not a credentials change: %s",
                brand, err,
            )
            raise ValueError("portal_interaction_required") from err
        except AuthenticationError as err:
            _LOGGER.warning("VW Group Connect auth failed (%s): %s", brand, err)
            raise ValueError("invalid_credentials") from err
        except Exception as err:  # noqa: BLE001
            # v1.24.1 (2026-05-08 audit): one-line ERROR with type only,
            # full traceback at DEBUG. aiohttp can chain InvalidURL with
            # form-encoded request URLs that may carry username; keeping
            # the traceback off the default ERROR-level avoids that PII
            # vector while DEBUG remains available for triage.
            import traceback  # noqa: PLC0415
            _LOGGER.error(
                "VW Group Connect unexpected error during %s auth: %s",
                brand, type(err).__name__,
            )
            # class name only, never str(err): the comment above is the reason —
            # a chained aiohttp InvalidURL carries the form-encoded request URL
            # (username/redirect). format_tb renders frame/file/line/source only,
            # never the exception message, so the traceback itself stays safe.
            _LOGGER.debug(
                "VW Group Connect %s auth traceback (%s):\n%s",
                brand, type(err).__name__,
                "".join(traceback.format_tb(err.__traceback__)),
            )
            raise ValueError("cannot_connect") from err

        # v4.7.7 (#1337) — on a successful Porsche login, return the token set so
        # the config flow can bridge it into the entry (porsche_initial_tokens).
        # The coordinator then reuses it via the never-captcha-gated /oauth/token
        # refresh instead of running a SECOND interactive login (another captcha)
        # at first setup. Other brands / no token → None (unchanged behaviour).
        _t = getattr(client, "_tokens", None)
        # v4.7.8 — bridge only a token that can actually be refreshed; a
        # refresh-less one must fall back to the normal authenticate() path.
        if isinstance(client, PorscheClient) and _t is not None and _t.refresh_token:
            return {
                "access_token":  _t.access_token,
                "refresh_token": _t.refresh_token,
                "id_token":      _t.id_token,
                "expires_at":    _t.expires_at,
                "strategy":      _t.strategy or "porsche",
            }
    return None


def _wall_screen(err_str: str) -> str:
    """v4.7.8 (#1337) — the ``<screen>`` carried on a ``porsche_login_wall:<screen>|<marker>``
    ValueError (empty for any other error)."""
    if not err_str.startswith("porsche_login_wall:"):
        return ""
    return err_str.partition(":")[2].partition("|")[0]


# v4.7.10 — hassfest forbids literal URLs in translated strings; the
# porsche_portal_step abort text refers to the portal via this placeholder.
_PORSCHE_PORTAL_URL = "https://my.porsche.com"


def _porsche_wall_reason(screen: str) -> str:
    """v4.7.10 (#1400, #1337, #1414) — pick the abort reason from a wall's
    ``<screen>`` string (``"<host>/<path-or-acul-screen>"``).

    A NON-identity ``porsche.com`` host means Auth0 handed the login off to
    Porsche's WEB portal (my.porsche.com) for a one-time interactive step the
    integration cannot complete headless — distinct from the captcha/consent
    ACUL screens on ``identity.porsche.com`` — so it gets its own abort text
    (``porsche_portal_step``) telling the user to complete that step in a
    browser rather than to just "try once more". identity screens (and the
    ``?`` unknown-host fallback) keep the generic ``porsche_login_wall``."""
    host = screen.partition("/")[0]
    if host and host != "identity.porsche.com" and (
        host == "porsche.com" or host.endswith(".porsche.com")
    ):
        return "porsche_portal_step"
    return "porsche_login_wall"


def _map_error(err_code: str) -> str:
    """Map ValueError string to strings.json error key."""
    # v4.7.8 — a ":detail" suffix (porsche_login_wall:<screen>|<marker>) rides
    # along for the report link; the error KEY is the part before it.
    err_code = err_code.split(":", 1)[0]
    return err_code if err_code in _MAPPED_ERROR_KEYS else "cannot_connect"


# #2158 — a module constant so a test can require a text for every key in BOTH
# dialogs that map errors through ``_map_error``: the setup dialog
# (``config.error``) and the options dialog (``options.error``). A key without
# a text in the dialog it lands in shows no explanation there.
_MAPPED_ERROR_KEYS: frozenset[str] = frozenset({
        "terms_and_conditions", "marketing_consent", "two_factor_required",
        # "missing_library" stood here: nothing raises it and no dialog has a
        # text for it, so it was removed with #2158.
        "too_many_requests", "invalid_credentials",
        "upstream_unavailable",  # v2.5.7 — 5xx from VW backend
        "brand_not_dag_eligible",  # v2.7.0 — user picked non-DAG brand for browser login
        "portal_interaction_required",  # v2.15.4 (#527) — non-credential portal stop
        "na_signin_attestation",  # #1165/#659 — VW NA Play-Integrity sign-in wall
        "eu_signin_attestation",  # #1712 — the same wall on the CARIAD BFF (EU)
        "porsche_login_wall",  # b23 #1337 — Porsche captcha/consent wall past password
        "website_login_failed",  # #1679/#1313 — vw.de login failed, but NOT on the password
        "website_consent_required",  # #2200 — vw.de sign-in stopped on a consent page
        "invalid_otp",  # #1843 — the e-mail CODE was refused, never the password
        # #1969 — the site REFUSED the code step with a 4xx. Sibling of
        # upstream_unavailable above and deliberately not the same key: both say
        # it is neither the code nor the password, but only the 5xx one may
        # promise that waiting fixes it. Registering it here is not optional —
        # this set is an allowlist, and a key missing from it is silently
        # replaced by "cannot_connect", which is how a careful new message
        # becomes "Failed to connect" in front of the user.
        "authproxy_refused",
})


def _is_grant_retired(err: object) -> bool:
    """Is this Phase-1 failure the manufacturer having retired the grant?

    #1364 (Audi) / #1337 (Porsche): VW moved those brands' app login to Auth0
    with on-device Play-Integrity attestation, and ``/device_authorization`` now
    answers ``403 unauthorized_client — client is not allowed to use the
    device_code grant``. Recognising it is what lets the brand picker show an
    honest, actionable message instead of a raw exception.

    Lives out here, rather than inline in the Phase-1 ``except``, so a test can
    call the real classifier. It used to be inline, and the test for it
    reimplemented these two substring checks in its own body and asserted on the
    copy — so the production rule could have changed underneath it and the test
    would have stayed green. Both substrings are needed: the brands differ in
    which half of the message they send.
    """
    text = str(err).lower()
    return "unauthorized_client" in text or "not allowed" in text


# #1809 — the ONLY positive proof that a car/account has no legacy Car-Net
# enrolment. Live-measured against the MBB token endpoint (Audi e-tron 50
# quattro MY2022, an MLB-evo car): ``error=invalid_grant`` plus
# ``error_description="Unknown user <account-uuid>"``. The marker lives in the
# description, which is why #1355's redaction had to start carrying it as an
# attribute (see ``CariadError.oauth_error_description``).
_MBB_NOT_ENROLLED_MARKERS: tuple[str, ...] = ("unknown user",)


def classify_mbb_mint_failure(err: object) -> str:
    """Why did the durable-MBB mint fail?

    Returns ``"not_enrolled"`` or ``"unknown"``.

    #1809 fixed the repair text so it no longer calls a backend refusal an
    MEB/ID car. What it now says instead is narrower and checkable: "the durable
    Car-Net login answered ``Unknown user`` for this car". The rule that decides
    when to say it was left as it was — ``"unknown user" in low or
    "invalid_grant" in low`` — and on that rule the sentence reaches users whose
    login never answered it. ``invalid_grant`` is the generic OAuth2 rejection:
    the register/exchange chain returns it for an account with no MBB enrolment,
    for an audience mismatch (#464) and for a failed register alike, and the
    second write site fires on ANY mint failure, a 5xx or a timeout included.

    So: only a POSITIVE marker may claim "no MBB enrolment" — and the marker
    lives in ``error_description``, which the #1355 redaction dropped before the
    flow could read it, so the claim could not be substantiated even when true.
    Measured on an MLB-evo Audi e-tron 50 quattro (MY2022): the live rejection
    is ``error=invalid_grant`` with ``error_description="Unknown user <uuid>"``.
    Everything else stays ``"unknown"``, so the notice says what we actually
    know. That includes ``unauthorized_client`` / "not allowed": in Phase 1
    ``_is_grant_retired`` reads those as the manufacturer withdrawing the
    device-code grant (#1364), but on the MBB register/exchange they far more
    plausibly mean a client-id / audience mismatch (#464). Telling the user
    "the manufacturer switched this off" on that evidence would be the same
    kind of unbacked claim this classifier exists to stop.

    Reads the description via the ``CariadError`` attribute and ``APIError.body``
    — never echoes either, because the live description embeds an account UUID.
    """
    description = str(getattr(err, "oauth_error_description", "") or "")
    haystack = " ".join(
        (str(err), description, str(getattr(err, "body", "") or ""))
    ).lower()
    if any(marker in haystack for marker in _MBB_NOT_ENROLLED_MARKERS):
        return "not_enrolled"
    return "unknown"


def _extract_user_id_from_id_token(id_token: str, fallback: str) -> str:
    """v2.7.0 — Decode the ``sub`` claim from an OIDC id_token.

    Used by the browser-login (DAG) flow to derive a stable per-user
    identifier without ever asking the user for their email. The
    id_token is signed by VW's IDP — we do NOT verify the signature
    here (the IDP verified it when minting it; tampering doesn't
    affect us because we only consume our own freshly-acquired token).

    Returns the ``sub`` claim if extractable, else ``fallback``.
    Never raises — id_token formats vary across brands and we never
    want a parse failure to block setup.
    """
    import base64  # noqa: PLC0415
    import json  # noqa: PLC0415

    try:
        parts = id_token.split(".")
        if len(parts) < 2:
            return fallback
        payload_b64 = parts[1]
        # Base64-url padding: JWT strips '=', so add it back.
        padding = (-len(payload_b64)) % 4
        payload_bytes = base64.urlsafe_b64decode(payload_b64 + ("=" * padding))
        payload = json.loads(payload_bytes.decode("utf-8"))
        sub = payload.get("sub")
        if isinstance(sub, str) and sub:
            return sub
    except Exception:  # noqa: BLE001 — defensive, never block setup
        pass
    return fallback


# ── Schema builders ───────────────────────────────────────────────────────────

def _credentials_schema(
    brand: str = "",
    username: str = "",
    scan_interval: int = DEFAULT_SCAN_INTERVAL,
    spin: str = "",
    enable_mbb_commands: bool = False,
    country: str = "us",
) -> vol.Schema:
    """Credentials + advanced settings schema with proper selectors."""
    schema: dict[vol.Marker, Any] = {
        vol.Required(CONF_BRAND, default=brand or vol.UNDEFINED): _BRAND_SELECTOR,
        vol.Required(CONF_USERNAME, default=username or vol.UNDEFINED): _USERNAME_SELECTOR,
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
        # #2877 (@realResi) — a `default` makes the value sticky: HA re-applies it
        # when the field is submitted empty, so a stored S-PIN could never be
        # cleared on reconfigure. `suggested_value` only pre-fills the field, so
        # clearing it persists an empty S-PIN (save reads a missing key as empty).
        vol.Optional(
            CONF_SPIN, description={"suggested_value": spin},
        ): _SPIN_SELECTOR,
    }
    # v2.15.6 (gr6803/#465) — the US/Canada region picker is ONLY meaningful for
    # the volkswagen_na brand (US vs CA pick different MYVW client_id + API
    # host). Previously it was added unconditionally, so EU users (who select
    # the form's brand in this same step) saw a stray "country" dropdown that
    # only offered USA/Canada. Now we render it solely for volkswagen_na — on
    # the first render (brand unknown) it stays hidden; if a VW-NA login fails,
    # the form re-renders with brand=volkswagen_na and the picker appears so the
    # user can switch us↔ca. Every other brand never sees it.
    if brand.lower() in ("volkswagen_na", "audi_na"):
        schema[vol.Optional(CONF_COUNTRY, default=country)] = _COUNTRY_SELECTOR
    schema.update({
        vol.Optional(CONF_SCAN_INTERVAL, default=scan_interval): _INTERVAL_SELECTOR,
        # b12 — VW + Audi: after the portal login, add a durable-MBB command
        # channel (extra QR confirm) so this read-only portal entry also gets
        # remote lock/climate/charge. Ignored for other brands. Audi is
        # EXPERIMENTAL (legacy Car-Net only, unverified end-to-end — #666).
        vol.Optional("enable_mbb_commands", default=enable_mbb_commands): _BOOL_SELECTOR,
    })
    return vol.Schema(schema)


# ── Config Flow ───────────────────────────────────────────────────────────────

class VagConnectConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Handle a config flow for VW Group Connect."""

    VERSION = 1

    def __init__(self) -> None:
        self._pending_brand: str = ""
        self._pending_username: str = ""
        self._pending_password: str = ""
        self._pending_entry_data: dict[str, Any] = {}
        # v2.22.2 — the raw user_input captured when a login needs 2FA, so the
        # MFA-success finish can honour the "enable MBB commands" tick (VW/Audi)
        # exactly like the non-2FA path. Without it, a 2FA account silently got a
        # read-only portal entry and the command channel was dropped.
        self._pending_user_input: dict[str, Any] = {}
        # b19 (#1337, CJNE-comparison #12) — Porsche Auth0 captcha resume state.
        # PorscheCaptchaRequiredError carries the image + the state/verifier
        # that are bound to the ORIGINAL /authorize transaction (cannot be
        # regenerated — see auth/porsche.py's authenticate() docstring), plus
        # which step to resume into on success.
        self._porsche_captcha_image: str = ""
        self._porsche_captcha_state: str = ""
        self._porsche_captcha_verifier: str = ""
        # G5 (#1337) — replay descriptor for a post-password captcha (None for a
        # classic identifier-step captcha, which resumes via the identifier POST).
        self._porsche_captcha_resume: dict | None = None
        # #1752 — the cookie jar of the attempt that raised the captcha, so
        # the resume replays into the SAME Auth0 login transaction.
        self._porsche_captcha_jar: Any | None = None
        self._porsche_captcha_return: str = ""  # "email_password"|"reauth"|"reconfigure"
        # #1337 — bound the captcha loop: Auth0 can chain challenge after
        # challenge, and repeated failed attempts have LOCKED Porsche accounts
        # (ha-porscheconnect#199). After this many submits we stop and hand the
        # user a one-click GitHub report instead of letting them hammer on.
        self._porsche_captcha_attempts: int = 0
        self._porsche_reconfigure_entry_id: str = ""
        self._porsche_reauth_entry_id: str = ""
        self._porsche_reauth_spin: str = ""
        self._porsche_reauth_country: str = "us"
        # #1712 — Audi EU browser sign-in (Auth0 authorization code + PKCE).
        # One sign-in attempt = one verifier/state pair; the URL is built once
        # and re-shown until the pasted callback is accepted.
        self._auth0_verifier: str = ""
        self._auth0_state: str = ""
        self._auth0_url: str = ""
        self._auth0_tokens: Any = None
        self._auth0_user_input: dict[str, Any] = {}
        self._auth0_reauth_entry_id: str = ""
        self._auth0_brand: str = ""
        self._auth0_route: Any = None
        self._reauth_skip_auth0_menu: bool = False

        # v2.7.0 — Device Authorization Grant (browser-login) state.
        # Two-phase flow so HA's show_progress can re-render with the
        # populated URL + user_code BEFORE the long polling wait begins.
        self._dag_brand: str = ""
        self._dag_user_input: dict[str, Any] = {}
        # Phase 1: request_device_code() — fast (~1 s HTTP round-trip).
        self._dag_request_task: Any = None
        # Phase 2: poll_for_tokens() — slow (waits up to 5 min for the
        # user to approve in their browser).
        self._dag_poll_task: Any = None
        # Populated by Phase 1, displayed during Phase 2.
        self._dag_user_code: str = ""
        self._dag_verification_uri: str = ""
        # b10 (#835) — the plain verification_uri (no ``?user_code=`` prefill).
        # VW's prefilled ``verification_uri_complete`` intermittently 500s /
        # returns INVALID_REQUEST; the plain page keeps working, so we surface it
        # as a manual-entry fallback in the login notification.
        self._dag_verification_uri_plain: str = ""
        # b10 (#845/#835) — passwordless (device_grant / durable-MBB) reauth:
        # when set, the shared QR finish updates the EXISTING entry's tokens
        # in place instead of creating a new entry.
        self._reauth_qr: bool = False
        self._reauth_qr_entry_id: str = ""
        self._dag_device_code: str = ""
        self._dag_poll_interval: int = 5
        self._dag_expires_in: int = 300
        # Populated by Phase 2, consumed by the finish step.
        self._dag_tokens: Any = None
        self._dag_user_id: str = ""
        # Captured if either phase fails.
        self._dag_error: str = ""
        # #1364 (Audi) / #1337 (Porsche) — set when Phase 1 is rejected with
        # ``unauthorized_client`` (the manufacturer disabled the app device-code
        # grant). Drives an honest brand-picker message instead of a raw error.
        self._dag_grant_disabled: bool = False
        # v2.15.0 — durable MBB strategy flag. When True the DAG flow uses the
        # e-Remote client + ``mbb`` scope and, after the browser confirm, mints
        # a durable MBB bearer via register/v1 + token-exchange. Default False
        # → the standard browser-login flow is completely unaffected.
        self._dag_mbb: bool = False
        self._dag_mbb_tokens: Any = None
        self._dag_mbb_client_id: str = ""
        # v2.15.0a8 — set when the MBB exchange says "Unknown user" (account/car
        # has no legacy Car-Net/MBB enrolment). Aborts the flow with a clear
        # "not eligible, use EU Data Act" message.
        # #1809 — this no longer implies an MEB/ID car: an MLB car whose account
        # was never Car-Net-enrolled answers exactly the same way.
        self._dag_mbb_ineligible: bool = False
        # #1809 — ``classify_mbb_mint_failure`` verdict of the last MBB mint
        # attempt, so the entry records WHY commands are unavailable instead of
        # asserting a platform nobody checked.
        self._dag_mbb_failure_reason: str = ""
        # b12 — MBB COMMAND-CHANNEL setup: the Portal (email/pw) login can tick
        # "enable MBB commands" → after the portal validates, chain to the MBB
        # QR; the finish then creates a PORTAL-primary entry (reads) WITH the
        # MBB command channel (commands). These hold the portal entry across
        # the QR detour.
        self._dag_mbb_command: bool = False
        self._pending_portal_data: dict[str, Any] = {}
        self._pending_portal_title: str = ""
        # v2.17.2 (#666) — set when the MBB command channel is being added to an
        # EXISTING entry via Reconfigure. The QR finish/approve steps then UPDATE
        # this entry in place instead of creating a new one.
        self._mbb_reconfigure_entry_id: str | None = None
        # The unique id Reconfigure worked out for that entry. The entry is
        # updated only after the code sign-in, and that update needs it twice:
        # to see that the account changed, and to store it on the entry.
        self._mbb_reconfigure_unique_id: str | None = None
        # b15 — device-grant Audi MBB command-fallback opt-in
        # (async_step_audi_mbb_fallback). ``_dag_mbb_fallback`` tags the QR run so
        # browser_login_finish ATTACHES the durable bearer to an existing Audi
        # (``_mbb_fallback_entry_id``) instead of creating a new entry.
        self._dag_mbb_fallback: bool = False
        self._mbb_fallback_entry_id: str | None = None
        # v2.14.0 — website-authproxy (opt-in beta) pending state between the
        # credentials step and the email-OTP step. The connector + its session
        # are held open across the two-step OTP exchange so the cookie jar
        # survives; closed in either terminal path.
        self._wap_username: str = ""
        self._wap_user_input: dict[str, Any] = {}
        self._wap_connector: Any = None
        self._wap_session: Any = None
        # v2.14.3 — session cookies captured after a successful website-authproxy
        # login (no-OTP path in _wap_begin_login OR after _wap_submit_otp). Saved
        # into entry.data under CONF_WEBSITE_COOKIES so the runtime coordinator
        # can hydrate the jar and skip re-prompting the email-OTP on setup.
        self._wap_cookies: list[dict[str, Any]] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Step 1 (v2.7.0): menu — browser login vs email + password.

        Browser login (Device Authorization Grant) is recommended for
        Audi/Skoda/SEAT/CUPRA — no password storage in HA, real
        refresh_token, password-less. VW EU and Porsche stay on the
        email + password path because VW has not whitelisted those
        client_ids for the device grant flow.

        v2.7.0b4 — menu_options pass as ``dict`` with raw labels embedded
        rather than a ``list`` that relies on translation lookup. The
        translation-lookup path turned out brittle in practice: when a
        user upgrades from a pre-menu version (e.g. v2.6.0) without a
        full HA restart, HA caches the old strings and renders the new
        menu with empty chevrons because the menu_options keys don't
        exist in the cached strings. Embedding the labels makes the
        menu render correctly regardless of cache state.
        """
        # b12 — TWO login paths only. QR/browser-login (passwordless, two-way
        # native) for Audi/SEAT/CUPRA; Portal (email/pw) for Volkswagen EU /
        # Škoda / Porsche (v3.0.1: VW revoked Škoda's device_code grant, so
        # Škoda moved from QR to email+password), which can opt into a
        # durable-MBB command channel right
        # in that step (the old standalone "mbb_login" + "website_authproxy"
        # menu entries are gone — MBB is now the Portal's command toggle, and
        # vw.de is an options-only supplementary read channel).
        return self.async_show_menu(
            step_id="user",
            menu_options={
                "browser_login": (
                    "Browser-Login (QR) — Audi / SEAT / CUPRA "
                    "(empfohlen, kein Passwort in HA)"
                ),
                "email_password": (
                    "Portal (E-Mail + Passwort) — Volkswagen EU / Škoda / Porsche "
                    "· VW: dauerhafte Zwei-Wege-Befehle (MBB) gleich mit aktivierbar"
                ),
                # v3.0.0-alpha — experimental fourth source. Drives the official
                # app on a spare phone over ADB; last-resort two-way where the
                # network side is read-only. Clearly flagged EXPERIMENTAL.
                "companion_adb": (
                    "Companion-Handy (ADB) — EXPERIMENTELL, alle Marken "
                    "(zweites Handy mit eingeloggter App nötig)"
                ),
                # b15 — arm the durable MBB command fallback on an EXISTING
                # device-grant Audi (Car-Net cars). One-time browser confirm; the
                # BFF stays primary, MBB only steps in if VW ever revokes the
                # device grant. Aborts gracefully if no eligible Audi entry exists.
                "audi_mbb_fallback": (
                    "Fernbefehle für einen bestehenden Audi absichern — "
                    "Reserve-Verbindung, damit Ver-/Entriegeln, Klima & Laden "
                    "weiterlaufen, falls sich die Audi-Anbindung ändert"
                ),
            },
        )

    async def async_step_companion_adb(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """v3.0.0-alpha — set up the companion (ADB) channel.

        Collects the phone's network-ADB address, the brand, the VIN the app
        shows, and an optional S-PIN, then validates the connection by opening
        ADB and reading the app's version. No credentials are stored: the phone
        is already signed in, and the only secret at rest is the ADB RSA key.
        """
        from .const import (  # noqa: PLC0415
            COMPANION_MIN_TOKEN_LEN,
            CONF_ADB_HOST,
            CONF_ADB_PORT,
            CONF_COMPANION_ADDON_TOKEN,
            CONF_COMPANION_AGENT_TOKEN,
            CONF_COMPANION_USE_ADDON,
            CONF_COMPANION_USE_RELAY,
            CONF_STRATEGY,
            CONF_VIN,
            DEFAULT_ADB_PORT,
            DEFAULT_COMPANION_ADDON_PORT,
            STRATEGY_COMPANION_ADB,
        )
        from .companion.presets import PRESETS  # noqa: PLC0415

        errors: dict[str, str] = {}

        if user_input is not None:
            brand = user_input[CONF_BRAND]
            host = (user_input.get(CONF_ADB_HOST) or "").strip()
            use_addon = bool(user_input.get(CONF_COMPANION_USE_ADDON))
            addon_token = (user_input.get(CONF_COMPANION_ADDON_TOKEN) or "").strip()
            # v4.4.0 (#968) — relay mode. The phone's agent app calls Home
            # Assistant, so there is nothing here to dial and nothing to probe:
            # the token IS the binding, so new entries require a long, diverse
            # token. The entry then waits for the agent to check in.
            use_relay = bool(user_input.get(CONF_COMPANION_USE_RELAY))
            agent_token = (user_input.get(CONF_COMPANION_AGENT_TOKEN) or "").strip()
            # The add-on serves its API on its own port, so a user who ticked
            # the box and left the ADB default in place gets the right one.
            _default_port = (
                DEFAULT_COMPANION_ADDON_PORT if use_addon else DEFAULT_ADB_PORT
            )
            port = int(user_input.get(CONF_ADB_PORT) or _default_port)
            if use_addon and port == DEFAULT_ADB_PORT:
                port = DEFAULT_COMPANION_ADDON_PORT
            vin = user_input[CONF_VIN].strip().upper()
            spin = (user_input.get(CONF_SPIN) or "").strip()

            if use_relay:
                valid = len(agent_token) >= COMPANION_MIN_TOKEN_LEN
                reason = "companion_agent_token_too_short"
                if valid and (
                    len(set(agent_token)) < 16
                    or max(agent_token.count(char) for char in set(agent_token))
                    > len(agent_token) // 2
                ):
                    valid, reason = False, "companion_agent_token_weak"
            elif not host:
                valid, reason = False, "companion_host_required"
            elif use_addon and not addon_token:
                # The bridge permits tokenless access, but new setups must
                # authenticate its phone-shell endpoint. Existing entries keep
                # the transport's optional-token contract on reload.
                valid, reason = False, "companion_addon_token_required"
            else:
                valid, reason = await self._companion_probe(
                    brand, host, port, use_addon=use_addon, addon_token=addon_token
                )
            if not valid:
                errors["base"] = reason
            else:
                await self.async_set_unique_id(f"companion_{brand}_{vin}")
                self._abort_if_unique_id_configured()
                preset = PRESETS[brand]
                _how = "Companion/Agent" if use_relay else "Companion/ADB"
                title = f"{brand.title()} ({_how}) {vin[-6:]}"
                if not preset.verified:
                    title += " [alpha, read-only]"
                return self.async_create_entry(
                    title=title,
                    data={
                        CONF_STRATEGY: STRATEGY_COMPANION_ADB,
                        CONF_BRAND: brand,
                        CONF_ADB_HOST: host,
                        CONF_ADB_PORT: port,
                        CONF_VIN: vin,
                        CONF_SPIN: spin,
                        CONF_COMPANION_USE_ADDON: use_addon,
                        CONF_COMPANION_ADDON_TOKEN: addon_token,
                        CONF_COMPANION_USE_RELAY: use_relay,
                        CONF_COMPANION_AGENT_TOKEN: agent_token,
                    },
                )

        if not hasattr(self, "_companion_agent_token_default"):
            self._companion_agent_token_default = secrets.token_urlsafe(32)
        agent_token_default = (
            user_input.get(CONF_COMPANION_AGENT_TOKEN, self._companion_agent_token_default)
            if user_input is not None else self._companion_agent_token_default
        )
        brands = {b: b.title() for b in PRESETS}
        schema = vol.Schema(
            {
                vol.Required(CONF_BRAND, default="volkswagen"): vol.In(brands),
                # Optional since v4.4.0: relay mode never dials the phone, so
                # there is no address to give. Still required for both ADB
                # paths, enforced below with its own error rather than by the
                # schema, so the message can say why.
                vol.Optional(CONF_ADB_HOST, default=""): str,
                vol.Optional(CONF_ADB_PORT, default=DEFAULT_ADB_PORT): int,
                vol.Required(CONF_VIN): str,
                vol.Optional(CONF_SPIN, default=""): str,
                # #968 — on Android 11+ the phone only speaks wireless debugging
                # (TLS + pairing), which the built-in transport cannot do. Tick
                # this and give the ADD-ON's address above instead of the
                # phone's; the add-on holds the phone connection.
                vol.Optional(CONF_COMPANION_USE_ADDON, default=False): bool,
                vol.Optional(CONF_COMPANION_ADDON_TOKEN, default=""): str,
                # v4.4.0 (#968) — the third way to reach the phone, and the only
                # one that needs nothing FROM Home Assistant's side of the
                # network: an agent app on the phone long-polls HA. Tick this,
                # copy the generated token into the agent, and leave the host field
                # as anything (it is unused on this path).
                vol.Optional(CONF_COMPANION_USE_RELAY, default=False): bool,
                vol.Optional(
                    CONF_COMPANION_AGENT_TOKEN, default=agent_token_default,
                ): str,
            }
        )
        return self.async_show_form(
            step_id="companion_adb", data_schema=schema, errors=errors,
        )

    async def _companion_probe(
        self,
        brand: str,
        host: str,
        port: int,
        *,
        use_addon: bool = False,
        addon_token: str = "",
    ) -> tuple[bool, str]:
        """Open ADB and read the app version; returns (ok, error_key)."""
        from .companion.presets import PRESETS  # noqa: PLC0415
        from .companion.transport import (  # noqa: PLC0415
            CompanionTransportError,
            NetworkAdbTransport,
        )

        preset = PRESETS.get(brand)
        if preset is None:
            return False, "companion_unknown_brand"
        transport: NetworkAdbTransport
        if use_addon:
            # host/port address the add-on; it owns the phone connection, so
            # there is no local RSA key involved.
            from .companion.addon_transport import AddOnAdbTransport  # noqa: PLC0415

            transport = AddOnAdbTransport(host, port, token=addon_token)
        else:
            adbkey = self.hass.config.path(".storage", "vag_connect_adbkey")
            transport = NetworkAdbTransport(host, port, adbkey)
        try:
            await transport.connect()
            version = await transport.current_app_version(preset.package)
        except CompanionTransportError as err:
            _LOGGER.warning("Companion ADB probe failed: %s", type(err).__name__)
            # v2.26.0 — a bare "InvalidCommandError" is the fingerprint of
            # Android 11+ "wireless debugging": the pure-python transport reaches
            # the port but it speaks TLS + pairing, which adb-shell cannot. Point
            # the user at the companion add-on rather than a generic "no connect".
            if "InvalidCommandError" in str(err):
                return False, "companion_needs_addon"
            return False, "companion_cannot_connect"
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Companion ADB probe error: %s", type(err).__name__)
            if type(err).__name__ == "InvalidCommandError":
                return False, "companion_needs_addon"
            return False, "companion_cannot_connect"
        finally:
            await transport.close()
        if version is None:
            return False, "companion_app_not_found"
        return True, ""

    async def async_step_email_password(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """v2.7.0 — original credentials flow (was async_step_user).

        Browser-login users skip this step entirely. Legacy email +
        password path stays for backwards compatibility and for brands
        without device-grant whitelisting (VW EU, Porsche).
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            brand    = user_input[CONF_BRAND]
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            country  = user_input.get(CONF_COUNTRY, "us")

            await self.async_set_unique_id(f"{brand}_{username}")
            self._abort_if_unique_id_configured()

            from .cariad.exceptions import PorscheCaptchaRequiredError  # noqa: PLC0415

            try:
                _tok = await _validate_credentials(
                    self.hass, brand, username, password, country=country
                )
            except PorscheCaptchaRequiredError as err:
                self._pending_brand    = brand
                self._pending_username = username
                self._pending_password = password
                self._pending_entry_data = self._build_entry_data(brand, username, password, user_input)
                self._pending_user_input = dict(user_input)
                self._porsche_captcha_return = "email_password"
                self._porsche_captcha_image    = err.captcha_image
                self._porsche_captcha_state    = err.state
                self._porsche_captcha_verifier = err.code_verifier
                self._porsche_captcha_resume   = err.resume
                self._porsche_captcha_jar   = err.cookie_jar
                return await self.async_step_porsche_captcha()
            except ValueError as err:
                err_str = str(err)
                if err_str.startswith("two_factor_required"):
                    self._pending_brand    = brand
                    self._pending_username = username
                    self._pending_password = password
                    self._pending_entry_data = self._build_entry_data(brand, username, password, user_input)
                    self._pending_user_input = dict(user_input)
                    return await self.async_step_mfa()
                if err_str.startswith("porsche_login_wall"):
                    # #1337 — the login got past the password but hit a Porsche
                    # wall we can't clear headless. Stop cleanly and offer a
                    # one-click report that names which screen it was.
                    # v4.7.10 (#1400) — a non-identity porsche.com host is the web
                    # portal step, which needs different guidance than the ACUL
                    # captcha/consent wall.
                    screen = _wall_screen(err_str)
                    reason = _porsche_wall_reason(screen)
                    return self.async_abort(
                        reason=reason,
                        description_placeholders={
                            "portal_url": _PORSCHE_PORTAL_URL,
                            "report_url": self._porsche_report_url(
                                "email_password", reason, screen,
                                version=integration_version(self.hass),
                            ),
                        },
                    )
                errors["base"] = _map_error(err_str)
            else:
                portal_data = self._build_entry_data(
                    brand, username, password, user_input,
                )
                # b12 — VW/Audi + "enable MBB commands": the portal validated
                # above (reads); now chain to the MBB QR so the finish creates a
                # portal-primary entry WITH a durable-MBB command channel on top.
                # Other brands or unticked → plain portal entry, exactly as before.
                # v2.17.1 (#666) — Audi Car-Net added: the legacy bs/* command
                # catalog was extracted from the Audi DEX and the brand segment
                # maps ('audi'→'Audi'), so Audi is wire-viable. EXPERIMENTAL —
                # only legacy Car-Net Audis (pre-MEB) and unverified end-to-end.
                if (
                    user_input.get("enable_mbb_commands")
                    and brand in ("volkswagen", "audi")
                ):
                    self._pending_portal_data = portal_data
                    self._pending_portal_title = f"{_brand_label(brand)} — {username}"
                    self._dag_mbb = True
                    self._dag_mbb_command = True
                    self._dag_brand = brand
                    self._dag_user_input = dict(user_input)
                    self._dag_request_task = None
                    self._dag_poll_task = None
                    self._dag_user_code = ""
                    self._dag_verification_uri = ""
                    self._dag_device_code = ""
                    self._dag_tokens = None
                    self._dag_mbb_tokens = None
                    self._dag_mbb_client_id = ""
                    self._dag_mbb_ineligible = False
                    self._dag_mbb_failure_reason = ""
                    self._dag_user_id = ""
                    self._dag_error = ""
                    return await self.async_step_browser_login_pending()
                if _tok:  # v4.7.7 (#1337) — bridge a Porsche login token (no-captcha path)
                    portal_data = {**portal_data, "porsche_initial_tokens": _tok}
                return self.async_create_entry(
                    title=f"{_brand_label(brand)} — {username}",
                    data=portal_data,
                )

        # v2.2.3 (#270 roberttco VW NA, 2026-05-21) — when validation
        # fails, re-render the form with the user's previous selections
        # preserved. Previously ``_credentials_schema()`` was called with
        # NO arguments → brand/username/spin/scan_interval/force-access
        # all reset to defaults, surprising the user (they thought the
        # rejection was about their brand pick rather than credentials).
        # Now we thread the last user_input back into the schema so only
        # the password field requires re-entry. Password is intentionally
        # NOT preserved (HA convention — never echo passwords to the
        # client even via schema-default).
        suggested = user_input or {}
        return self.async_show_form(
            step_id="email_password",
            data_schema=_credentials_schema(
                brand=suggested.get(CONF_BRAND, ""),
                username=suggested.get(CONF_USERNAME, ""),
                scan_interval=int(
                    suggested.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
                ),
                spin=suggested.get(CONF_SPIN, ""),
                enable_mbb_commands=bool(
                    suggested.get("enable_mbb_commands", False)
                ),
                country=suggested.get(CONF_COUNTRY, "us"),
            ),
            errors=errors,
        )

    async def async_step_website_authproxy(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """v2.14.0 — OPT-IN, BETA: volkswagen.de website-authproxy login.

        Volkswagen-only, read-only channel. Collects email + password, drives
        the authproxy → Auth0 login, and either creates the entry (with the
        ``website_authproxy`` flag) or advances to the email-OTP step. The
        existing email_password / browser_login paths are untouched.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]

            await self.async_set_unique_id(f"volkswagen_web_{username}")
            self._abort_if_unique_id_configured()

            self._wap_username = username
            self._wap_user_input = dict(user_input)
            try:
                needs_otp = await self._wap_begin_login(username, password)
            except ValueError as err:
                errors["base"] = _map_error(str(err))
            else:
                if needs_otp:
                    return await self.async_step_website_authproxy_otp()
                return self.async_create_entry(
                    title=f"Volkswagen.de (beta) — {username}",
                    data=self._build_website_entry_data(
                        username, user_input, self._wap_cookies,
                    ),
                )

        suggested = user_input or {}
        return self.async_show_form(
            step_id="website_authproxy",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_USERNAME,
                    default=suggested.get(CONF_USERNAME, vol.UNDEFINED),
                ): _USERNAME_SELECTOR,
                vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
                vol.Optional(
                    CONF_SCAN_INTERVAL,
                    default=int(
                        suggested.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
                    ),
                ): _INTERVAL_SELECTOR,
            }),
            errors=errors,
        )

    async def async_step_website_authproxy_otp(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """v2.14.0 — email-OTP step for the website-authproxy login."""
        errors: dict[str, str] = {}

        if user_input is not None:
            code = str(user_input.get("mfa_code", "")).strip()
            try:
                ok = await self._wap_submit_otp(code)
            except ValueError as err:
                errors["base"] = _map_error(str(err))
            else:
                if ok:
                    return self.async_create_entry(
                        title=f"Volkswagen.de (beta) — {self._wap_username}",
                        data=self._build_website_entry_data(
                            self._wap_username, self._wap_user_input,
                            self._wap_cookies,
                        ),
                    )
                # #1843 — the second route to the same verdict. A False here
                # means the login did not complete after the code; it is not
                # the password, which was checked before the code was sent.
                errors["base"] = "invalid_otp"

        return self.async_show_form(
            step_id="website_authproxy_otp",
            data_schema=vol.Schema({
                vol.Required("mfa_code"): _MFA_SELECTOR,
            }),
            description_placeholders={"username": self._wap_username},
            errors=errors,
        )

    async def _wap_begin_login(self, username: str, password: str) -> bool:
        """Drive the authproxy login; return True if an OTP step is needed.

        Keeps the connector + its aiohttp session open across an OTP exchange
        (the cookie jar must survive). Maps connector errors to the same
        ValueError codes the email_password path uses, so the shared
        ``_map_error`` produces a localised message.
        """
        import aiohttp  # noqa: PLC0415

        from .cariad.auth._website_authproxy import (  # noqa: PLC0415
            WebsiteAuthProxyConnector,
        )
        from .cariad.exceptions import (  # noqa: PLC0415
            AuthenticationError,
            EmailTwoFactorRequiredError,
            InvalidCredentialsError,
            WebsiteConsentRequiredError,
        )

        # Close any half-open connector from a prior attempt in this flow.
        await self._wap_close_session()
        connector_ssl = aiohttp.TCPConnector(ssl=True)
        self._wap_session = aiohttp.ClientSession(
            connector=connector_ssl,
            cookie_jar=aiohttp.CookieJar(unsafe=True),
        )
        self._wap_connector = WebsiteAuthProxyConnector(
            self._wap_session, username, password,
        )
        try:
            result = await self._wap_connector.begin_login()
        except EmailTwoFactorRequiredError:
            return True
        except InvalidCredentialsError as err:
            await self._wap_close_session()
            _LOGGER.warning("Website authproxy rejected the credentials: %s", err)
            raise ValueError("invalid_credentials") from err
        except WebsiteConsentRequiredError as err:
            # #2200 — stopped on a consent question of the account; only the
            # user can answer it, in a browser. Before the general branch below.
            await self._wap_close_session()
            _LOGGER.warning("Website authproxy login failed: %s", err)
            raise ValueError("website_consent_required") from err
        except AuthenticationError as err:
            # NOT a credential problem — see InvalidCredentialsError. #957 added
            # the log line below but still told the user their password was
            # wrong; #1679 and #1313 are both people whose credentials work on
            # volkswagen.de being sent to change them.
            await self._wap_close_session()
            _LOGGER.warning("Website authproxy login failed: %s", err)
            raise ValueError("website_login_failed") from err
        except Exception as err:  # noqa: BLE001
            await self._wap_close_session()
            _LOGGER.error(
                "Website authproxy unexpected error: %s", type(err).__name__,
            )
            raise ValueError("cannot_connect") from err
        if result == "otp_required":
            return True
        # Logged in without OTP — the validation succeeded. Capture the fresh
        # session cookies BEFORE closing the throwaway session so the runtime
        # coordinator can hydrate them and skip a fresh login + OTP prompt.
        self._wap_cookies = self._wap_capture_cookies()
        await self._wap_close_session()
        return False

    async def _wap_submit_otp(self, code: str) -> bool:
        """Submit the OTP against the open connector. Returns login success."""
        from .cariad.exceptions import (  # noqa: PLC0415
            AuthenticationError,
            AuthProxyUnavailableError,
            WebsiteConsentRequiredError,
            WebsiteLoginIncompleteError,
        )

        if self._wap_connector is None:
            raise ValueError("cannot_connect")
        try:
            ok = bool(await self._wap_connector.submit_otp(code))
            # Capture the post-OTP session cookies BEFORE the finally-block
            # closes the session, so they can be persisted into entry.data.
            if ok:
                self._wap_cookies = self._wap_capture_cookies()
        except AuthProxyUnavailableError as err:
            # #1843 — the site failed while checking the code. A new code
            # cannot get past a server that is down.
            _LOGGER.warning("Website authproxy OTP step: %s", err)
            # #1969 (@Ra72xx) — but a 4xx is not "down". He got the
            # upstream_unavailable text, which says "temporarily unavailable,
            # wait 5-15 minutes, do NOT reconfigure", for a 400 that repeated
            # on every attempt. Right about the cause, wrong about the remedy:
            # waiting clears a 5xx, it does not clear a refusal. Both keep
            # saying it is not his code or password — that part of #1843 is
            # untouched — but the 4xx case stops promising that it will pass
            # on its own, and carries the status and the site's own reason.
            _status = getattr(err, "status", None)
            if isinstance(_status, int) and 400 <= _status < 500:
                raise ValueError("authproxy_refused") from err
            raise ValueError("upstream_unavailable") from err
        except WebsiteConsentRequiredError as err:
            # #2200 (5.6.1) — the stop was a consent question of the account.
            # Same log line as the general branch below, its own text for the
            # user: answer it once in a browser, then try again.
            _LOGGER.warning(
                "Website authproxy OTP step: the sign-in did not complete "
                "after the code: %s", err,
            )
            raise ValueError("website_consent_required") from err
        except WebsiteLoginIncompleteError as err:
            # #2200 — the code step did not come back to the challenge page,
            # which is the only outcome read as a refused code, and the sign-in
            # then stopped short of volkswagen.de. "Code not accepted" would
            # send the user round for a new code that lands on the same page.
            # The message names where it stopped (host and path only).
            _LOGGER.warning(
                "Website authproxy OTP step: the sign-in did not complete "
                "after the code: %s", err,
            )
            raise ValueError("website_login_failed") from err
        except AuthenticationError as err:
            # #1843 — @kalwados hit this same verdict on the OPTIONS flow; this
            # is its setup-time twin, on the path a first-time user takes. The
            # e-mail code is sent only after the password has been accepted, so
            # the password is the one thing that cannot be wrong here.
            _LOGGER.warning("Website authproxy OTP step rejected the code: %s", err)
            raise ValueError("invalid_otp") from err
        except Exception as err:  # noqa: BLE001
            _LOGGER.error(
                "Website authproxy OTP unexpected error: %s",
                type(err).__name__,
            )
            raise ValueError("cannot_connect") from err
        finally:
            await self._wap_close_session()
        return ok

    def _wap_capture_cookies(self) -> list[dict[str, Any]]:
        """Export the connector's volkswagen.de / vwgroup.io session cookies.

        Returns an empty list (never raises) when no connector is held or the
        export fails, so a capture hiccup can never block entry creation — the
        worst case is the runtime path falling back to a fresh login.
        """
        connector = self._wap_connector
        if connector is None:
            return []
        try:
            cookies = connector.export_cookies()
        except Exception:  # noqa: BLE001
            return []
        return cookies if isinstance(cookies, list) else []

    async def _wap_close_session(self) -> None:
        """Close the throwaway validation session + drop the connector."""
        sess = self._wap_session
        self._wap_session = None
        self._wap_connector = None
        if sess is not None:
            try:
                await sess.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _build_website_entry_data(
        username: str,
        user_input: dict[str, Any],
        cookies: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Entry data for the website-authproxy (opt-in beta) mode.

        Carries the ``CONF_WEBSITE_AUTHPROXY`` flag the coordinator keys on,
        plus the standard credentials/interval. ``CONF_READ_ONLY`` is forced
        True (the channel cannot send commands), and ``CONF_BRAND`` is pinned
        to volkswagen.

        v2.14.3 — ``cookies`` are the volkswagen.de / vwgroup.io session cookies
        captured by the config flow after the login (incl. email-OTP) succeeded.
        Persisting them under ``CONF_WEBSITE_COOKIES`` lets the coordinator
        hydrate the jar at runtime so ``_arm_website_proxy`` resumes the session
        instead of re-prompting the email-OTP on every setup/restart.
        """
        return {
            CONF_BRAND:            "volkswagen",
            CONF_USERNAME:         username,
            CONF_PASSWORD:         user_input.get(CONF_PASSWORD, ""),
            CONF_WEBSITE_AUTHPROXY: True,
            CONF_WEBSITE_COOKIES:  cookies or [],
            CONF_READ_ONLY:        True,
            CONF_SCAN_INTERVAL: max(
                int(user_input.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
                MIN_SCAN_INTERVAL,
            ),
        }

    async def async_step_mbb_login(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """v2.15.0 — Volkswagen EU durable MBB login (alpha) step 1.

        VW-pinned variant of the browser-login flow: no brand picker (the
        MBB recipe is VW-only), but it surfaces the S-PIN field so two-way
        lock/unlock works. Submits → reuse the exact same DAG QR/poll
        machinery (with the MBB client + scope, set via ``self._dag_mbb``).
        """
        if user_input is not None:
            # Reset DAG state for this MBB attempt.
            self._dag_mbb = True
            self._dag_mbb_fallback = False  # b15 — this is the VW MBB flow, not the Audi fallback
            self._dag_brand = "volkswagen"
            self._dag_user_input = dict(user_input)
            self._dag_request_task = None
            self._dag_poll_task = None
            self._dag_user_code = ""
            self._dag_verification_uri = ""
            self._dag_device_code = ""
            self._dag_tokens = None
            self._dag_mbb_tokens = None
            self._dag_mbb_client_id = ""
            self._dag_mbb_ineligible = False
            self._dag_mbb_failure_reason = ""
            self._dag_user_id = ""
            self._dag_error = ""
            return await self.async_step_browser_login_pending()

        suggested: dict[str, Any] = user_input or {}
        return self.async_show_form(
            step_id="mbb_login",
            data_schema=vol.Schema({
                vol.Optional(
                    CONF_MBB_VINS, default=suggested.get(CONF_MBB_VINS, ""),
                ): TextSelector(TextSelectorConfig()),
                vol.Optional(
                    CONF_SPIN, default=suggested.get(CONF_SPIN, ""),
                ): _SPIN_SELECTOR,
                vol.Optional(
                    CONF_SCAN_INTERVAL,
                    default=int(suggested.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
                ): _INTERVAL_SELECTOR,
            }),
        )

    async def async_step_audi_mbb_fallback(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """b15 — arm the durable MBB command FALLBACK on an existing device-grant
        Audi. A device-grant Audi stores no password, so Reconfigure / Re-auth
        (both password-gated) can't reach it — this menu step runs a one-time MBB
        browser confirm and attaches the durable Car-Net bearer to the chosen Audi
        as a BFF-refusal fallback (``CONF_MBB_COMMAND_FALLBACK``), so lock / climate
        / charge survive a future device-grant revocation. Only Car-Net (pre-MEB)
        Audis are eligible; MEB / ID cars are rejected at the MBB exchange and the
        flow aborts with ``mbb_not_eligible``."""
        candidates = [
            e for e in self.hass.config_entries.async_entries(DOMAIN)
            if e.data.get(CONF_BRAND) == "audi"
            and (e.data.get("dag_initial_tokens") or {}).get("strategy")
            == "device_grant"
            and not e.data.get(CONF_MBB_COMMAND_FALLBACK)
        ]
        if not candidates:
            return self.async_abort(reason="no_devicegrant_audi")

        if user_input is not None:
            self._mbb_fallback_entry_id = (
                user_input.get("entry_id") or candidates[0].entry_id
            )
            # Reset DAG state for the MBB attempt (mirrors async_step_mbb_login),
            # tagged as a fallback so browser_login_finish attaches rather than
            # creating a new entry.
            self._dag_mbb = True
            self._dag_mbb_fallback = True
            self._dag_brand = "audi"
            self._dag_request_task = None
            self._dag_poll_task = None
            self._dag_user_code = ""
            self._dag_verification_uri = ""
            self._dag_device_code = ""
            self._dag_tokens = None
            self._dag_mbb_tokens = None
            self._dag_mbb_client_id = ""
            self._dag_mbb_ineligible = False
            self._dag_mbb_failure_reason = ""
            self._dag_user_id = ""
            self._dag_error = ""
            self._dag_user_input = dict(user_input)
            return await self.async_step_browser_login_pending()

        schema_dict: dict[Any, Any] = {}
        if len(candidates) > 1:
            schema_dict[vol.Required("entry_id")] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=e.entry_id, label=e.title)
                        for e in candidates
                    ],
                    mode=SelectSelectorMode.LIST,
                )
            )
        schema_dict[vol.Optional(CONF_MBB_VINS, default="")] = TextSelector(
            TextSelectorConfig()
        )
        schema_dict[vol.Optional(CONF_SPIN, default="")] = _SPIN_SELECTOR
        return self.async_show_form(
            step_id="audi_mbb_fallback",
            data_schema=vol.Schema(schema_dict),
        )

    async def async_step_browser_login(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """v2.7.0 — Browser-login (Device Authorization Grant) step 1.

        User picks a DAG-eligible brand and optional advanced settings.
        Submits → we start the background DAG task and transition to the
        pending step (which shows progress + verification URL).
        """
        from .cariad.auth._device_grant import DAG_ENABLED_BRANDS  # noqa: PLC0415

        errors: dict[str, str] = {}
        # #1364/#1337 — a previous attempt was rejected because the brand's app
        # device-code grant is disabled. Re-show the picker with an honest, actionable
        # message (see the device_grant_retired string) rather than looping silently.
        if self._dag_grant_disabled:
            errors["base"] = "device_grant_retired"

        if user_input is not None:
            brand = user_input[CONF_BRAND]
            from .cariad.auth._auth0 import (  # noqa: PLC0415
                is_headless_offered,
                is_offered,
            )

            # #1712 — the browser (Auth0/PKCE) sign-in. Audi's device-code grant
            # is retired (#1364), so Audi takes the browser sign-in straight
            # away. SEAT and CUPRA keep their working device-code grant by
            # default; a tester opts into the (still unverified) Auth0 route with
            # the checkbox. Volkswagen is NOT offered: its exchange never
            # completes (AUTH0_DENIED), so is_offered() returns False and a
            # crafted VW payload falls through to an honest not-eligible error
            # rather than a guaranteed-failing Auth0 attempt.
            _want_auth0 = bool(user_input.get("use_browser_auth0"))
            _dag_works = brand in DAG_ENABLED_BRANDS and brand != "audi"
            if is_offered(brand, include_unproven=True) and (_want_auth0 or not _dag_works):
                self._auth0_brand = brand
                self._auth0_user_input = dict(user_input)
                self._auth0_reauth_entry_id = ""
                self._auth0_url = ""
                self._auth0_route = None
                # #2373 — Audi's exchange is proven AND its headless credential
                # login is proven (AUTH0_PROVEN), so offer e-mail + password
                # without a browser first; the browser paste stays the automatic
                # fallback on a captcha or any wall the headless flow can't clear.
                if is_headless_offered(brand):
                    return await self.async_step_audi_headless()
                return await self.async_step_auth0()
            if brand == "skoda":
                # v3.0.1 — VW revoked Škoda's device_code grant (403
                # unauthorized_client on identity.vwgroup.io). QR is dead for
                # Škoda only; the form no longer offers it, but a stale/crafted
                # payload lands here — send the user to email + password with a
                # clear reason instead of a silent form reload.
                errors["base"] = "skoda_qr_retired"
            elif brand not in DAG_ENABLED_BRANDS:
                # Defence in depth — the form should have filtered these
                # out already, but the user could send a crafted payload.
                errors["base"] = "brand_not_dag_eligible"
            elif brand in ("audi_na", "volkswagen_na") and CONF_COUNTRY not in user_input:
                # #1433 — the NA brands route US vs CA to different garage bases
                # (CA -> the EMEA CARIAD BFF, see audi_na._market_bff_base); without
                # the country a Canadian Audi is sent to the US garage and
                # discovers 0 vehicles. The device-code form has no country field
                # by default, so re-render once with the picker before starting
                # the grant, mirroring the email+password form. The next submit
                # carries CONF_COUNTRY into _dag_user_input, which _build_entry_data
                # persists and the coordinator hands to the client.
                self._dag_brand = brand
            else:
                # Reset state for this attempt.
                self._dag_mbb = False
                self._dag_mbb_fallback = False  # b15 — normal device grant, not the Audi MBB fallback
                self._dag_brand = brand
                self._dag_user_input = dict(user_input)
                self._dag_request_task = None
                self._dag_poll_task = None
                self._dag_user_code = ""
                self._dag_verification_uri = ""
                self._dag_device_code = ""
                self._dag_tokens = None
                self._dag_user_id = ""
                self._dag_error = ""
                self._dag_grant_disabled = False  # fresh attempt
                return await self.async_step_browser_login_pending()

        # DAG-eligible brand options only (subset of the standard list).
        from .cariad.auth._auth0 import AUTH0_BRANDS, is_offered  # noqa: PLC0415

        # #1712 — the picker offers DAG-eligible brands plus every brand with an
        # OFFERED browser (Auth0) sign-in. Volkswagen is reachable but its
        # exchange never completes (AUTH0_DENIED), so is_offered() drops it and it
        # never appears. The submit handler routes each brand to the right login.
        _auth0_offered = {
            b for b in AUTH0_BRANDS if is_offered(b, include_unproven=True)
        }
        _login_brands = set(DAG_ENABLED_BRANDS) | _auth0_offered
        dag_brand_options: list[SelectOptionDict] = [
            opt for opt in _BRAND_OPTIONS
            if opt["value"] in _login_brands
        ]
        dag_brand_selector = SelectSelector(
            SelectSelectorConfig(
                options=dag_brand_options,
                mode=SelectSelectorMode.LIST,
                translation_key="brand",
            )
        )

        suggested = user_input or {}
        _schema: dict[Any, Any] = {
            vol.Required(
                CONF_BRAND, default=suggested.get(CONF_BRAND, vol.UNDEFINED),
            ): dag_brand_selector,
            vol.Optional(
                CONF_SPIN, default=suggested.get(CONF_SPIN, ""),
            ): _SPIN_SELECTOR,
            vol.Optional(
                CONF_SCAN_INTERVAL,
                default=int(suggested.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
            ): _INTERVAL_SELECTOR,
            vol.Optional(
                "use_browser_auth0",
                default=bool(suggested.get("use_browser_auth0", False)),
            ): _BOOL_SELECTOR,
        }
        # #1433 — show the US/CA picker only once a NA brand is chosen (the submit
        # handler re-renders with the brand set), so EU users never see a stray
        # country dropdown. CA -> the EMEA garage base; without it a Canadian Audi
        # lands on the US garage and finds 0 vehicles.
        if str(suggested.get(CONF_BRAND, "")).lower() in ("audi_na", "volkswagen_na"):
            _schema[
                vol.Optional(CONF_COUNTRY, default=suggested.get(CONF_COUNTRY, "us"))
            ] = _COUNTRY_SELECTOR
        return self.async_show_form(
            step_id="browser_login",
            data_schema=vol.Schema(_schema),
            errors=errors,
        )

    async def async_step_browser_login_pending(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """v2.7.0b6 — Browser-login Phase 1: request the device_code.

        This step ONLY drives the fast /device_authorization HTTP call.
        It shows a 'requesting login code…' progress dialog while in
        flight, then hands off to ``browser_login_approve`` (a separate
        step_id) for the slow polling phase.

        Why split into two step_ids instead of re-using one step with two
        progress_action values:

        HA's frontend caches the progress description by step_id, not by
        progress_action. When you change progress_action within the same
        step the dialog often keeps showing the FIRST description (with
        empty placeholders). The b4 attempt at single-step two-phase
        flow hit exactly this — the URL + user_code never appeared and
        the spinner spun forever on the user's HA install.

        Two distinct step_ids = HA tears down the first progress dialog
        and renders a fresh one for the second, picking up the new
        placeholders cleanly.
        """
        # Kick off request_device_code() on first entry
        if self._dag_request_task is None:
            self._dag_request_task = self.hass.async_create_task(
                self._do_request_device_code()
            )

        if not self._dag_request_task.done():
            return self.async_show_progress(
                step_id="browser_login_pending",
                progress_action="requesting_device_code",
                progress_task=self._dag_request_task,
            )

        if self._dag_error or not self._dag_device_code:
            # Phase 1 failed — drop back to the brand picker so user
            # can retry. The error message lives in self._dag_error
            # (surfaced via debug log; future: repair-issue / notification).
            return self.async_show_progress_done(
                next_step_id=(
                    "audi_mbb_fallback"
                    if self._dag_mbb_fallback
                    else "mbb_login" if self._dag_mbb else "browser_login"
                )
            )

        # Phase 1 done — hand off to Phase 2 (separate step_id so HA
        # re-renders the progress dialog with the populated placeholders).
        return self.async_show_progress_done(
            next_step_id="browser_login_approve"
        )

    async def async_step_browser_login_approve(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """v2.7.0b7 — Browser-login Phase 2: form-based URL display.

        Why a form instead of show_progress:

        Earlier betas (b4, b6) tried two-phase show_progress with
        description_placeholders to surface the verification URL +
        user_code. In practice the HA frontend kept showing a spinner
        without the placeholder text on multiple installs — even
        after a full HA restart. Root cause traced to HA's
        progress-dialog rendering pipeline caching the description by
        flow id and not always picking up placeholders from a
        show_progress call that wasn't the first one in the flow.

        Forms render the step description via the standard config_flow
        text pipeline which substitutes ``description_placeholders``
        reliably. Trading the auto-advance UX of show_progress for
        bulletproof URL/code visibility is the right trade-off — the
        user can see exactly what to do and gets immediate feedback
        when they click submit.

        Behaviour:
          - First entry: kick off background poll task, show form with
            URL + code as plain text, submit button visible.
          - User opens URL in their browser, signs in, approves.
          - User clicks submit:
            - poll task done + tokens → advance to finish step
            - poll task done + error → drop to brand picker (retry)
            - poll task still running → re-show form with
              ``still_waiting_browser`` error (user clicked too early).
        """
        # Defensive — should only be reached with Phase 1 state populated.
        if not self._dag_device_code:
            if self._dag_mbb_fallback:
                return await self.async_step_audi_mbb_fallback()
            return await self.async_step_browser_login()

        # Kick off poll_for_tokens() on first entry (idempotent)
        if self._dag_poll_task is None:
            self._dag_poll_task = self.hass.async_create_task(
                self._do_poll_tokens()
            )
            # v2.7.0b8 — Belt and suspenders: also fire a persistent
            # notification with URL + code so the user can copy it from
            # the HA sidebar even if the form description renders empty
            # (HA frontend cache / translation-loader edge cases have
            # bitten us multiple times). Notification dismisses itself
            # automatically when this step finishes.
            self._fire_dag_persistent_notification()
            # And log at WARNING so the URL surfaces in Settings → Logs
            # too. Third independent path to the same info.
            _LOGGER.warning(
                "VW Group Connect browser login: open %s on any device "
                "and confirm code %s. (Also shown in the dialog and in "
                "the HA notifications sidebar.)",
                self._dag_verification_uri,
                self._dag_user_code,
            )

        errors: dict[str, str] = {}

        if user_input is not None:
            # User clicked "I've approved" — check poll state
            if self._dag_poll_task.done():
                self._dismiss_dag_persistent_notification()
                # v2.15.0 — for the MBB flow, success also requires the
                # durable bearer to have been minted (register + exchange);
                # a poll-OK but mint-failed attempt must route back to retry.
                minted_ok = self._dag_tokens and (
                    not self._dag_mbb or self._dag_mbb_tokens is not None
                )
                if minted_ok:
                    return await self.async_step_browser_login_finish()
                # #1809 follow-up — on the portal + MBB-command path EVERY mint
                # failure keeps the read-only portal entry, not just the
                # confirmed "Unknown user" one: the portal reads were validated
                # before the QR, and a 5xx or a bare invalid_grant on the
                # command channel is no reason to lose them. The finish step
                # records WHY (CONF_MBB_COMMANDS_BLOCKED_REASON) so the
                # coordinator picks the matching notice. A Phase-1 failure (no
                # app tokens) still routes back to retry below.
                if (
                    self._dag_mbb_command
                    and self._pending_portal_data
                    and self._dag_tokens is not None
                    and not self._reauth_qr
                    and not self._dag_mbb_fallback
                ):
                    return await self.async_step_browser_login_finish()
                # v2.15.0a8 — MBB exchange said "Unknown user": no legacy
                # Car-Net/MBB enrolment, so MBB will never work for this
                # account. Abort with a clear pointer to the EU Data Act /
                # email-password channels rather than looping.
                if self._dag_mbb and self._dag_mbb_ineligible:
                    # b12/b13 — the portal + command case is handled above
                    # (read-only portal entry, reason recorded). A pure MBB
                    # entry has nothing to fall back to.
                    #
                    # #1809 (jocke-w, Audi e-tron 55 MY2019) — reaching here
                    # REQUIRES the positive "Unknown user" marker
                    # (``classify_mbb_mint_failure`` → not_enrolled). It says
                    # the car is not enrolled in Car-Net, NOT that it is an
                    # MEB/ID car: an older car answers the same once the brand
                    # has migrated it off that system.
                    return self.async_abort(reason="mbb_not_eligible")
                # Poll/mint completed with error — reset state and route
                # back to the right brand/MBB picker so user can retry.
                self._dag_poll_task = None
                self._dag_device_code = ""
                if self._dag_mbb_fallback:
                    return await self.async_step_audi_mbb_fallback()
                if self._dag_mbb:
                    return await self.async_step_mbb_login()
                return await self.async_step_browser_login()
            # Clicked submit before poll completed — re-render with hint
            errors["base"] = "still_waiting_browser"

        # v2.7.0b9 — URL and user_code live INSIDE the form schema as
        # pre-filled selector fields, not just in the description
        # placeholders. Reason: on at least one real install the form
        # description rendered empty (translation-loader miss or HA
        # frontend quirk we still don't fully understand), but the
        # schema fields rendered fine. Pushing the critical content
        # into fields makes the URL and code visible no matter what
        # happens to the description.
        #
        # Field shape:
        #   - qr_code: QrCodeSelector renders the verification URL as
        #     a scannable QR code. User points their phone camera at
        #     the screen and gets to the login page in one tap.
        #   - verification_url: TextSelector pre-filled with the URL.
        #     User can copy-paste if they don't want to scan.
        #   - user_code: TextSelector pre-filled with the 8-char code.
        #     Copy-paste friendly.
        #   - approved_in_browser: BooleanSelector. The actual submit
        #     trigger. Defaults to True so the user just clicks Submit.
        #
        # Field NAMES are deliberately self-descriptive so the raw-key
        # fallback ("verification_url", "user_code") is still readable
        # if the translation lookup misses for any reason.
        confirm_schema = vol.Schema({
            vol.Required(
                "qr_code",
                default=self._dag_verification_uri,
            ): QrCodeSelector(
                QrCodeSelectorConfig(
                    data=self._dag_verification_uri,
                    scale=6,
                    error_correction_level=QrErrorCorrectionLevel.QUARTILE,
                )
            ),
            vol.Optional(
                "verification_url",
                default=self._dag_verification_uri,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
            vol.Optional(
                "user_code",
                default=self._dag_user_code,
            ): TextSelector(TextSelectorConfig()),
            vol.Required(
                "approved_in_browser",
                default=True,
            ): BooleanSelector(),
        })

        return self.async_show_form(
            step_id="browser_login_approve",
            data_schema=confirm_schema,
            description_placeholders={
                "verification_uri": self._dag_verification_uri,
                "user_code": self._dag_user_code,
            },
            errors=errors,
            last_step=False,
        )

    def _fire_dag_persistent_notification(self) -> None:
        """v2.7.0b8 — Side-channel display of the DAG URL + user_code.

        Fires a HA persistent_notification with the same content the
        form description shows. Independent rendering pipeline, so a
        translation-loader miss in the form does not also hide the
        notification. Notification id is fixed so it overwrites any
        prior one and gets dismissed cleanly when the flow advances.
        """
        from homeassistant.components.persistent_notification import (  # noqa: PLC0415
            async_create as pn_create,
        )

        message = (
            f"**1. Open this URL** on any device:\n\n"
            f"{self._dag_verification_uri}\n\n"
            f"**2. Sign in** to your Brand ID account.\n\n"
            f"**3. Confirm the code:** `{self._dag_user_code}`\n\n"
            f"**4. Go back to Settings > Devices & Services** and "
            f"click Submit / Weiter in the VW Group Connect dialog."
        )
        # b10 (#835) — manual-entry fallback: VW's prefilled link above
        # intermittently returns an error page ("Provided request is invalid" /
        # HTTP 500). The plain sign-in page keeps working, so offer it with the
        # code to type by hand.
        if (
            self._dag_verification_uri_plain
            and self._dag_verification_uri_plain != self._dag_verification_uri
        ):
            message += (
                f"\n\n_If the link above shows an error page, open_ "
                f"{self._dag_verification_uri_plain} _and enter the code_ "
                f"`{self._dag_user_code}` _by hand._"
            )
        pn_create(
            self.hass,
            message,
            title="VW Group Connect - Browser Login",
            notification_id="vag_connect_browser_login",
        )

    def _dismiss_dag_persistent_notification(self) -> None:
        """Dismiss the URL + user_code notification.

        Called once the user clicks Submit (regardless of whether
        polling actually completed) so the notification does not
        linger after the flow advances.
        """
        from homeassistant.components.persistent_notification import (  # noqa: PLC0415
            async_dismiss as pn_dismiss,
        )

        pn_dismiss(self.hass, notification_id="vag_connect_browser_login")

    async def _do_request_device_code(self) -> None:
        """v2.7.0b4 — Phase 1 of the DAG flow: get device_code.

        Fast HTTP call to /oidc/v1/device_authorization. Populates
        self._dag_device_code / _user_code / _verification_uri /
        _poll_interval / _expires_in. Errors stash on _dag_error.

        Critically runs to completion FAST so the show_progress can
        re-render Phase 2 with the URL + code fully populated in the
        description placeholders.
        """
        import aiohttp  # noqa: PLC0415
        from .cariad.auth._device_grant import DeviceAuthorizationGrant  # noqa: PLC0415

        try:
            connector = aiohttp.TCPConnector(ssl=True)
            self._dag_session = aiohttp.ClientSession(
                connector=connector,
                cookie_jar=aiohttp.CookieJar(unsafe=True),
            )
            # v2.15.0 — durable MBB login uses the e-Remote client + ``mbb``
            # scope (NOT the DAG-dead VW app client), tagged strategy="mbb".
            if self._dag_mbb:
                from .cariad.auth._device_grant import (  # noqa: PLC0415
                    mbb_dag_config,
                )

                mbb_cfg = mbb_dag_config(self._dag_brand)
                if mbb_cfg is None:
                    raise ValueError(
                        "MBB durable login needs a Car-Net brand (Volkswagen or "
                        f"Audi); got {self._dag_brand}"
                    )
                mbb_client_id, mbb_scope = mbb_cfg
                self._dag_client = DeviceAuthorizationGrant(
                    self._dag_session,
                    mbb_client_id,
                    scope=mbb_scope,
                    strategy="mbb",
                )
            else:
                from .cariad.models import BRANDS as BRAND_CONFIGS  # noqa: PLC0415
                from .cariad.auth._device_grant import dag_idp_urls  # noqa: PLC0415

                brand_cfg = BRAND_CONFIGS[self._dag_brand]
                # v2.19.0 — Audi US/CA drives the flow against the NA IDP; every
                # other DAG brand keeps the EU IDP (defaults).
                _dev_auth_url, _tok_url = dag_idp_urls(self._dag_brand)
                self._dag_client = DeviceAuthorizationGrant(
                    self._dag_session,
                    brand_cfg.client_id,
                    scope=brand_cfg.scope,
                    device_auth_url=_dev_auth_url,
                    token_url=_tok_url,
                )
            try:
                code = await self._dag_client.request_device_code()
            except Exception as _dc_err:  # noqa: BLE001 — MBB failover only
                # MBB failover — if VW disabled the primary MBB client's device
                # grant (the way they killed 650d46ca on 2026-08-18), fall back to
                # the backup MBB client, which mints the same mbb-scoped token.
                # ONLY for the MBB flow and ONLY on an unauthorized_client-class
                # rejection; anything else re-raises unchanged.
                if not (self._dag_mbb and "unauthorized" in str(_dc_err).lower()):
                    raise
                from .cariad.auth._device_grant import (  # noqa: PLC0415
                    mbb_dag_backup_config,
                )
                _bk = mbb_dag_backup_config(self._dag_brand)
                if _bk is None:
                    raise
                _LOGGER.warning(
                    "MBB primary device-grant client rejected (%s) — failing over "
                    "to the backup MBB client",
                    type(_dc_err).__name__,
                )
                self._dag_client = DeviceAuthorizationGrant(
                    self._dag_session, _bk[0], scope=_bk[1], strategy="mbb",
                )
                code = await self._dag_client.request_device_code()
            self._dag_device_code = code.device_code
            self._dag_user_code = code.user_code
            self._dag_verification_uri = code.verification_uri_complete
            self._dag_verification_uri_plain = code.verification_uri
            self._dag_poll_interval = code.interval
            self._dag_expires_in = code.expires_in
            _LOGGER.debug(
                "Browser login Phase 1 OK — user_code=%s, expires_in=%ds",
                self._dag_user_code, self._dag_expires_in,
            )
        except Exception as err:  # noqa: BLE001 — flow-level catch
            self._dag_error = str(err)
            # #1364 (Audi Q4 e-tron) / #1337 (Porsche) — the manufacturer disabled
            # the app device-code grant (Auth0 migration; the token exchange is now
            # gated behind on-device Play-Integrity attestation we can't satisfy
            # headless). Flag the unauthorized_client rejection so the brand picker
            # shows an honest, actionable message instead of a raw exception.
            if _is_grant_retired(err):
                self._dag_grant_disabled = True
            _LOGGER.warning(
                "Browser login Phase 1 failed for %s: %s",
                self._dag_brand, type(err).__name__,
            )
            if hasattr(self, "_dag_session") and self._dag_session is not None:
                await self._dag_session.close()

    async def _do_poll_tokens(self) -> None:
        """v2.7.0b4 — Phase 2 of the DAG flow: poll for token approval.

        Reuses the DeviceAuthorizationGrant + aiohttp session created
        during Phase 1 so the poll respects the same cookie jar.
        Closes the session in either success or failure path.
        """
        from .const import BRANDS as _CONST_BRANDS  # noqa: PLC0415

        try:
            self._dag_tokens = await self._dag_client.poll_for_tokens(
                self._dag_device_code,
                interval=self._dag_poll_interval,
                expires_in=self._dag_expires_in,
            )
            self._dag_user_id = _extract_user_id_from_id_token(
                self._dag_tokens.id_token,
                fallback=f"{self._dag_brand}_dag",
            )
            _LOGGER.info(
                "Browser login succeeded for %s — sub=%s",
                _CONST_BRANDS.get(self._dag_brand, self._dag_brand),
                self._dag_user_id[:8] if self._dag_user_id else "(none)",
            )
            # v2.15.0 — durable MBB: exchange the freshly-minted ``mbb``-scoped
            # id_token for the durable MBB bearer via register/v1 + token
            # exchange. Runs HERE (Phase 2) so it reuses the still-open DAG
            # session before the finally-block closes it.
            if self._dag_mbb:
                from .cariad.auth import _mbboauth  # noqa: PLC0415

                mbb_tokens, mbb_client_id = await _mbboauth.mint_mbb_bearer(
                    self._dag_session, self._dag_tokens.id_token,
                )
                self._dag_mbb_tokens = mbb_tokens
                self._dag_mbb_client_id = mbb_client_id
                _LOGGER.info(
                    "MBB durable bearer minted (refresh_token present: %s)",
                    bool(mbb_tokens.refresh_token),
                )
        except Exception as err:  # noqa: BLE001 — flow-level catch
            self._dag_error = str(err)
            # v2.15.0a8 — the MBB token exchange returns
            # ``invalid_grant: "Unknown user"`` when the account/vehicle has no
            # legacy Car-Net/MBB enrolment. That's not a transient failure, so
            # flag it and abort with a clear "use EU Data Act instead" message
            # rather than looping the VIN form.
            # #1809 — it also flagged that on a BARE ``invalid_grant``, so the
            # notice's "the durable Car-Net login answered Unknown user" reached
            # users whose login never answered it. Measured on an MLB-evo Audi
            # e-tron 50 quattro (MY2022): the real rejection is
            # ``invalid_grant`` + ``error_description="Unknown user <uuid>"``.
            # Classify on that marker and record WHY, so an audience mismatch
            # (#464), unauthorized_client, a failed register and a 5xx get an
            # honest "undetermined" instead of borrowing this one.
            reason = classify_mbb_mint_failure(err)
            self._dag_mbb_failure_reason = reason
            if self._dag_mbb:
                # The flag is derived from the reason, never set on its own.
                self._dag_mbb_ineligible = reason == "not_enrolled"
            # #2752 (CUPRA Tavascan) — CUPRA's device-code grant is retired at the
            # TOKEN step, not at /device_authorization: Phase 1 still issues a
            # user_code, then /token answers 403 unauthorized_client ("grant type
            # device_code not allowed for the client"). Phase 1's retirement flag
            # (_do_request_device_code) never fires for it, so the brand picker
            # dropped back with a bare "AuthenticationError (unknown)" instead of
            # the honest device_grant_retired banner the other retired brands get.
            # Mirror Phase 1 here, but only for the plain device-code path: the MBB
            # mint keeps its own classification (``reason`` above), where an
            # unauthorized_client is deliberately "undetermined", not a retirement.
            if not self._dag_mbb and _is_grant_retired(err):
                self._dag_grant_disabled = True
            _LOGGER.warning(
                # #2752 — carry the error detail (``self._dag_error`` =
                # ``str(err)``) so a reporter who pastes this WARNING gets the
                # IDP's actual reason, not just the exception class. Until now
                # the reason lived only in ``_dag_error`` and was never logged
                # or shown, so a device-grant rejection read as a bare
                # "AuthenticationError (unknown)". The MBB-mint error's
                # ``str()`` is already redacted (#1355: the account UUID is an
                # attribute, never in the message), so no PII leaks here.
                "Browser login Phase 2 failed for %s: %s (%s) — %s",
                self._dag_brand, type(err).__name__, reason, self._dag_error,
            )
        finally:
            sess = getattr(self, "_dag_session", None)
            if sess is not None:
                await sess.close()
                # Use setattr so mypy doesn't complain about None being
                # assigned to a ClientSession-typed attribute.
                setattr(self, "_dag_session", None)

    async def _create_or_update_portal_entry(
        self, *, title: str, data: dict[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Finalize a portal(+MBB) entry. When the MBB command channel was
        added to an EXISTING entry via Reconfigure (``_mbb_reconfigure_entry_id``),
        update that entry in place + reload; otherwise create a new entry."""
        if self._mbb_reconfigure_entry_id:
            entry = self.hass.config_entries.async_get_entry(
                self._mbb_reconfigure_entry_id
            )
            if entry is not None:
                update: dict[str, Any] = {"title": title, "data": data}
                unique_id = self._mbb_reconfigure_unique_id
                if unique_id is not None:
                    # #118: this exit of Reconfigure has to end like the plain
                    # one. The token file is keyed by the entry, not by the
                    # account, and a start that finds a stored set does not
                    # sign in. After a switch to another account the entry
                    # therefore went on reading the previous one. Emptied
                    # here and not before the code sign-in: a sign-in that is
                    # left or expires never gets here, and must not cost the
                    # previous account its stored set. Emptied before the
                    # update, because the reload that follows starts the
                    # entry on whatever the file holds. The command tokens
                    # are not in the file; they are in ``data``.
                    if unique_id != entry.unique_id:
                        await self._clear_token_store(entry.entry_id)
                    # Named only when Reconfigure handed one over: Home
                    # Assistant reads ``unique_id=None`` as "remove it".
                    # Without it the entry kept the previous account's id,
                    # and the next Reconfigure for the same account was taken
                    # for another switch and rebuilt the data without the
                    # command channel.
                    update["unique_id"] = unique_id
                self.hass.config_entries.async_update_entry(entry, **update)
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")
        return self.async_create_entry(title=title, data=data)

    async def async_step_browser_login_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """v2.7.0 — Browser-login step 3: create the config entry.

        Reached only after _run_dag_flow set _dag_tokens. Stores the
        tokens in the entry's data dict; the coordinator's existing
        token-persistence machinery picks them up on first run.
        """
        if self._dag_tokens is None:
            # Shouldn't happen if step routing is correct, but defensive.
            return self.async_abort(reason="dag_no_tokens")

        # b10 (#845/#835) — passwordless reauth: the QR was re-run to refresh an
        # EXISTING entry's tokens. Update it in place and stop here, BEFORE any of
        # the create/dedup branches below (which stay untouched for fresh setup).
        if self._reauth_qr:
            return await self._finish_reauth_qr()

        # b15 — device-grant Audi command FALLBACK: the MBB QR just minted the
        # durable Car-Net bearer; attach it to an EXISTING device-grant Audi entry
        # as a BFF-refusal fallback (CONF_MBB_COMMAND_FALLBACK). Reached from
        # ``async_step_audi_mbb_fallback`` (menu) or the setup checkbox, both of
        # which set ``_dag_mbb_fallback`` + ``_mbb_fallback_entry_id``. The BFF
        # stays the command primary; MBB only steps in when the BFF refuses (401/
        # 403) — see coordinator ``_cariad_cmd``. If the MBB bearer never minted
        # (MEB/ID car), abort with the eligibility reason.
        if self._dag_mbb_fallback:
            if self._dag_mbb_tokens is None:
                return self.async_abort(reason="mbb_not_eligible")
            entry = self.hass.config_entries.async_get_entry(
                self._mbb_fallback_entry_id or ""
            )
            if entry is None:
                return self.async_abort(reason="reconfigure_failed")
            new_data = {
                **entry.data,
                CONF_MBB_COMMAND_FALLBACK: True,
                CONF_MBB_COMMAND_TOKENS: {
                    "access_token": self._dag_mbb_tokens.access_token,
                    "refresh_token": self._dag_mbb_tokens.refresh_token,
                    "id_token": self._dag_tokens.id_token,
                    "expires_at": self._dag_mbb_tokens.expires_at,
                    "strategy": "mbb",
                },
                CONF_MBB_COMMAND_CLIENT_ID: self._dag_mbb_client_id,
            }
            raw_vins = str(self._dag_user_input.get(CONF_MBB_VINS, "") or "")
            vins = [
                v.strip().upper()
                for v in raw_vins.replace(",", " ").split()
                if 11 <= len(v.strip()) <= 17
            ]
            if vins:
                new_data[CONF_MBB_VINS] = vins
            _spin = str(self._dag_user_input.get(CONF_SPIN, "") or "").strip()
            if _spin:
                new_data[CONF_SPIN] = _spin
            self.hass.config_entries.async_update_entry(entry, data=new_data)
            await self.hass.config_entries.async_reload(entry.entry_id)
            return self.async_abort(reason="mbb_fallback_armed")

        # b12 — Portal-primary entry WITH an MBB command channel: the QR just
        # minted the durable-MBB bearer; attach it to the pending portal entry
        # (reads) as a command channel. The portal's unique_id was already set +
        # de-duped in async_step_email_password, so don't touch it here.
        if self._dag_mbb_command:
            # #1809 follow-up — Reconfigure seeds _pending_portal_data from the
            # existing entry.data, so a verdict from an EARLIER attempt would
            # survive this one: a later 5xx would still show "Unknown user", and
            # a successful re-approval would keep "commands unavailable". Each
            # attempt states its own outcome.
            entry_data = {
                k: v for k, v in self._pending_portal_data.items()
                if k not in (CONF_MEB_COMMANDS_UNAVAILABLE,
                             CONF_MBB_COMMANDS_BLOCKED_REASON)
            }
            if self._dag_mbb_tokens is not None:
                entry_data[CONF_MBB_COMMAND_CHANNEL] = True
                entry_data[CONF_MBB_COMMAND_TOKENS] = {
                    "access_token": self._dag_mbb_tokens.access_token,
                    "refresh_token": self._dag_mbb_tokens.refresh_token,
                    "id_token": self._dag_tokens.id_token,
                    "expires_at": self._dag_mbb_tokens.expires_at,
                    "strategy": "mbb",
                }
                entry_data[CONF_MBB_COMMAND_CLIENT_ID] = self._dag_mbb_client_id
            else:
                # b13 — commands requested but the MBB bearer never minted:
                # keep the read-only portal entry and flag it so the coordinator
                # surfaces a clear "commands unavailable" repair. #1809 — this
                # says the mint failed, NOT that the car is MEB/ID; see the
                # other call site for the e-tron that was told it was an ID.
                #
                # #1809 follow-up — but it must not borrow the "Unknown user"
                # explanation either. This branch is reached by EVERY mint
                # failure: a 5xx, a timeout, a ClientError, an audience mismatch
                # (#464), a refused register. Record which one it was, and only
                # claim the Car-Net verdict when the backend actually gave it.
                reason = self._dag_mbb_failure_reason or "unknown"
                entry_data[CONF_MBB_COMMANDS_BLOCKED_REASON] = reason
                if reason == "not_enrolled":
                    entry_data[CONF_MEB_COMMANDS_UNAVAILABLE] = True
            return await self._create_or_update_portal_entry(
                title=self._pending_portal_title, data=entry_data,
            )

        unique = f"{self._dag_brand}_{self._dag_user_id}"
        await self.async_set_unique_id(unique)
        self._abort_if_unique_id_configured()

        # Reuse _build_entry_data but with synthetic email-substitute
        # (BrandID `sub`). Password is empty — the refresh-token path
        # handles renewal without it.
        entry_data = self._build_entry_data(
            self._dag_brand,
            self._dag_user_id,
            "",  # no password stored
            self._dag_user_input,
        )
        # v2.15.0 — durable MBB entry: persist the MBB bearer + refresh
        # (strategy="mbb") plus the registered X-Client-Id that minted it
        # (needed by every MBB refresh + read + command). Keep the OIDC
        # id_token too — its ``sub`` becomes the X-MbbUserId header.
        if self._dag_mbb:
            if self._dag_mbb_tokens is None:
                return self.async_abort(reason="dag_no_tokens")
            entry_data["dag_initial_tokens"] = {
                "access_token": self._dag_mbb_tokens.access_token,
                "refresh_token": self._dag_mbb_tokens.refresh_token,
                "id_token": self._dag_tokens.id_token,
                "expires_at": self._dag_mbb_tokens.expires_at,
                "strategy": "mbb",
            }
            entry_data["mbb_client_id"] = self._dag_mbb_client_id
            # v2.15.0a4 — the fal-scoped MBB bearer can't list the garage
            # (usermanagement 403s with XID_APP_VW), so persist the VIN(s)
            # the user supplied. Normalise to an uppercased list, splitting
            # on commas/whitespace and keeping plausible 11–17-char VINs.
            raw_vins = str(self._dag_user_input.get(CONF_MBB_VINS, "") or "")
            vins = [
                v.strip().upper()
                for v in raw_vins.replace(",", " ").split()
                if 11 <= len(v.strip()) <= 17
            ]
            entry_data[CONF_MBB_VINS] = vins
            return self.async_create_entry(
                title=f"Volkswagen EU (MBB) — {self._dag_user_id[:8]}…",
                data=entry_data,
            )

        # Stash the DAG-acquired tokens so the coordinator's token
        # persistence loader picks them up before the first poll cycle.
        entry_data["dag_initial_tokens"] = {
            "access_token": self._dag_tokens.access_token,
            "refresh_token": self._dag_tokens.refresh_token,
            "id_token": self._dag_tokens.id_token,
            "expires_at": self._dag_tokens.expires_at,
            "strategy": "device_grant",
        }
        return self.async_create_entry(
            title=f"{_brand_label(self._dag_brand)} — {self._dag_user_id[:8]}…",
            data=entry_data,
        )

    # ── #1712 — Audi EU browser sign-in (myAudi Auth0 authorization code + PKCE) ──
    #
    # Ported from audiconnect/audi_connect_ha#905. The IDK token exchange is
    # walled by Play-Integrity attestation (``invalid assertion headers``) and the
    # device-code grant is retired for Audi (#1364). The myAudi app's own Auth0
    # tenant still issues tokens to a public PKCE client whose registered callback
    # is ``http://localhost:8080/myaudi-callback``: the user signs in in any
    # browser, the redirect to localhost fails to load (expected), and they paste
    # that URL here. We check the OAuth ``state`` and trade the code for tokens.

    async def async_step_auth0(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Initial setup: show the brand's sign-in URL, take the pasted callback."""
        return await self._auth0_form("auth0", user_input)

    async def async_step_audi_headless(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """#2373 — Audi sign-in with e-mail + password, no browser.

        Drives the Auth0 Universal Login headless and exchanges the code on the
        same route the browser step uses, so the resulting entry is identical to
        a browser sign-in: a refresh token, no stored password. A captcha or any
        wall the headless flow cannot clear hands over to the browser paste step
        (:meth:`async_step_auth0`), which has neither; a wrong e-mail/password
        stays on this form.
        """
        import aiohttp  # noqa: PLC0415

        from .cariad.auth import _auth0  # noqa: PLC0415
        from .cariad.exceptions import (  # noqa: PLC0415
            AuthenticationError,
            TokenRefreshRetryError,
        )

        errors: dict[str, str] = {}
        if not self._auth0_url or self._auth0_route is None:
            self._auth0_new_attempt()

        if user_input is not None:
            email = str(user_input.get(CONF_USERNAME, "") or "").strip()
            password = str(user_input.get(CONF_PASSWORD, "") or "")
            try:
                async with aiohttp.ClientSession() as session:
                    code = await _auth0.Auth0HeadlessLogin(
                        session, brand=self._auth0_brand
                    ).login(
                        self._auth0_url, self._auth0_route,
                        email=email, password=password,
                    )
                    self._auth0_tokens = await _auth0.Auth0Grant(
                        session, brand=self._auth0_brand
                    ).exchange_code(
                        self._auth0_route, code, self._auth0_verifier
                    )
            except _auth0.Auth0HeadlessUnavailable:
                # A captcha or a screen the headless flow can't clear. The browser
                # paste step has neither — hand over rather than fail.
                # (Auth0CaptchaRequired is a subtype and is caught here too.)
                _LOGGER.info(
                    "Audi headless sign-in hit a wall; falling back to the "
                    "browser sign-in"
                )
                return await self.async_step_auth0()
            except AuthenticationError:
                # Wrong e-mail/password. The code/state is spent, so arm a fresh
                # attempt before the user retries.
                errors["base"] = "invalid_credentials"
                self._auth0_new_attempt()
            except TokenRefreshRetryError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001 — flow-level backstop
                _LOGGER.exception("Audi headless sign-in failed")
                errors["base"] = "unknown"
            else:
                self._auth0_user_input = dict(user_input)
                return await self._finish_auth0()

        return self.async_show_form(
            step_id="audi_headless",
            data_schema=vol.Schema({
                vol.Required(CONF_USERNAME): _USERNAME_SELECTOR,
                vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
            }),
            description_placeholders={"brand": _brand_label(self._auth0_brand)},
            errors=errors,
        )

    async def async_step_reauth_auth0(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Reauth: same form, but the tokens land on the existing entry."""
        reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        if reauth_entry is None:
            return self.async_abort(reason="reconfigure_failed")
        self._auth0_reauth_entry_id = reauth_entry.entry_id
        if not self._auth0_brand:
            self._auth0_brand = str(reauth_entry.data.get(CONF_BRAND, "") or "")
        return await self._auth0_form("reauth_auth0", user_input)

    async def async_step_reauth_auth0_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Reauth for an entry that was not set up through the browser sign-in:
        let the user pick the browser sign-in or the credentials form."""
        return self.async_show_menu(
            step_id="reauth_auth0_menu",
            menu_options=["reauth_auth0", "reauth_credentials"],
        )

    async def async_step_reauth_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Menu target: the classic email + password reauth form."""
        self._reauth_skip_auth0_menu = True
        return await self.async_step_reauth_confirm(user_input)

    def _auth0_new_attempt(self) -> None:
        """Arm a fresh Auth0 attempt: new PKCE pair, state, route and URL.

        Shared by the browser paste step (:meth:`_auth0_form`) and the headless
        credential step (:meth:`async_step_audi_headless`), so both drive the same
        route and exchange. The verifier stays on the flow for the exchange; only
        the challenge travels in the authorize URL.
        """
        from .cariad.auth import _auth0  # noqa: PLC0415

        verifier, challenge = _auth0.new_pkce_pair()
        self._auth0_verifier = verifier
        self._auth0_state = _auth0.new_state()
        # Audi has a catchable localhost callback (copy the address bar); the
        # others only an app-scheme one (a tester reads the code from the
        # browser's dev tools). Pick the catchable route when there is one, so
        # the UX is the friendliest the brand allows.
        routes = _auth0.routes_for(self._auth0_brand)
        self._auth0_route = next((r for r in routes if r.catchable), routes[0])
        hass_cfg = getattr(self.hass, "config", None)
        lang = str(getattr(hass_cfg, "language", "") or "en")
        country = str(getattr(hass_cfg, "country", "") or "")
        ui_locales = f"{lang}-{country.upper()}" if country else lang
        self._auth0_url = _auth0.authorization_url_for(
            self._auth0_route,
            code_challenge=challenge,
            state=self._auth0_state,
            nonce=_auth0.new_state(),
            ui_locales=ui_locales,
        )

    async def _auth0_form(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> config_entries.ConfigFlowResult:
        import aiohttp  # noqa: PLC0415

        from .cariad.auth import _auth0  # noqa: PLC0415
        from .cariad.exceptions import (  # noqa: PLC0415
            AuthenticationError,
            TokenRefreshRetryError,
        )

        errors: dict[str, str] = {}

        if not self._auth0_url or self._auth0_route is None:
            self._auth0_new_attempt()

        if user_input is not None:
            pasted = str(user_input.get("callback_url", "") or "")
            try:
                code = _auth0.parse_redirect(
                    pasted,
                    expected_redirect_uri=self._auth0_route.redirect_uri,
                    expected_state=self._auth0_state,
                )
            except _auth0.Auth0Denied:
                errors["base"] = "auth0_denied"
            except _auth0.Auth0RedirectInvalid:
                errors["base"] = "invalid_auth0_callback"
            else:
                try:
                    async with aiohttp.ClientSession() as session:
                        self._auth0_tokens = await _auth0.Auth0Grant(
                            session, brand=self._auth0_brand
                        ).exchange_code(
                            self._auth0_route, code, self._auth0_verifier
                        )
                except AuthenticationError:
                    # The code is single-use and bound to this verifier: once
                    # the provider refused it, the attempt is spent — start a
                    # fresh one.
                    errors["base"] = "auth0_auth_failed"
                    self._auth0_new_attempt()
                except TokenRefreshRetryError:
                    errors["base"] = "cannot_connect"
                except Exception:  # noqa: BLE001 — flow-level catch
                    _LOGGER.exception("Auth0 token exchange failed")
                    errors["base"] = "unknown"
                else:
                    return await self._finish_auth0()

        # An unverified brand (anything but Audi) carries a tester notice, so a
        # sign-in that may not complete reads as an experiment, not a defect.
        note = ""
        if not _auth0.is_offered(self._auth0_brand):
            note = (
                "⚠ This brand's browser sign-in has not been verified yet — you "
                "are helping test it. After you sign in, your browser is sent to "
                "an app link that will not open; open your browser's developer "
                "tools, find the redirect, and paste the whole address (or just "
                "its code= value) below. Please report the result and your logs "
                "on the project issue.\n\n"
            )
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({
                vol.Required("callback_url", default=""): TextSelector(
                    TextSelectorConfig()
                ),
            }),
            description_placeholders={
                "authorization_url": self._auth0_url,
                "brand": _brand_label(self._auth0_brand),
                "note": note,
            },
            errors=errors,
        )

    async def _finish_auth0(self) -> config_entries.ConfigFlowResult:
        """Persist the Auth0 token set: onto the reauth entry, onto an existing
        entry for the same account, or into a new entry.

        Like ``_finish_reauth_qr``, an existing entry needs BOTH the token store
        and ``dag_initial_tokens`` overwritten — the coordinator prefers the store
        and only reads ``dag_initial_tokens`` when it is empty. The stored
        password (if any) is kept: the EU Data Act portal channel signs in with
        it, and nothing about the Auth0 session replaces that.
        """
        from homeassistant.helpers.storage import Store  # noqa: PLC0415

        from .cariad.auth._auth0 import id_token_claims  # noqa: PLC0415
        from .cariad.auth._token_storage import (  # noqa: PLC0415
            _STORAGE_VERSION,
            TokenStorage,
            storage_key_for_entry,
        )

        tokens = self._auth0_tokens
        if tokens is None:
            return self.async_abort(reason="dag_no_tokens")

        brand = self._auth0_brand
        claims = id_token_claims(tokens.id_token)
        email = claims.get("email")
        sub = claims.get("sub")
        if isinstance(email, str) and "@" in email:
            ident = email.strip()
        elif isinstance(sub, str) and sub:
            ident = sub
        else:
            ident = f"{brand}_auth0"

        dag_block = {
            "access_token": tokens.access_token,
            "refresh_token": tokens.refresh_token,
            "id_token": tokens.id_token,
            "expires_at": tokens.expires_at,
            "strategy": tokens.strategy,
        }

        async def _attach(entry: config_entries.ConfigEntry, reason: str) -> config_entries.ConfigFlowResult:
            store: Store[dict[str, Any]] = Store(
                self.hass, _STORAGE_VERSION, storage_key_for_entry(entry.entry_id)
            )
            await TokenStorage(store).save(tokens)
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, "dag_initial_tokens": dag_block},
            )
            await self.hass.config_entries.async_reload(entry.entry_id)
            return self.async_abort(reason=reason)

        if self._auth0_reauth_entry_id:
            entry = self.hass.config_entries.async_get_entry(self._auth0_reauth_entry_id)
            if entry is None:
                return self.async_abort(reason="reconfigure_failed")
            return await _attach(entry, "reauth_successful")

        # A fresh sign-in for an account that already has an entry for this brand
        # (set up with email + password, now walled) attaches to that entry
        # instead of creating a second one — the migration path for #1712.
        for existing in self._async_current_entries(include_ignore=False):
            if existing.data.get(CONF_BRAND) != brand:
                continue
            if str(existing.data.get(CONF_USERNAME, "")).strip().lower() == ident.lower():
                return await _attach(existing, "reconfigure_successful")

        await self.async_set_unique_id(f"{brand}_{ident}")
        self._abort_if_unique_id_configured()

        entry_data = self._build_entry_data(brand, ident, "", self._auth0_user_input)
        entry_data["dag_initial_tokens"] = dag_block
        return self.async_create_entry(
            title=f"{_brand_label(brand)} — {ident}",
            data=entry_data,
        )

    async def async_step_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Step 2 (optional): MFA code."""
        errors: dict[str, str] = {}

        if user_input is not None:
            mfa_code = str(user_input.get("mfa_code", "")).strip()
            try:
                await _validate_credentials(
                    self.hass,
                    self._pending_brand,
                    self._pending_username,
                    self._pending_password,
                    mfa_code=mfa_code,
                    country=self._pending_entry_data.get(CONF_COUNTRY, "us"),
                )
            except ValueError as err:
                errors["base"] = _map_error(str(err))
            else:
                # v2.22.2 — honour "enable MBB commands" on a 2FA account too.
                # The non-2FA path (async_step_email_password) chains VW/Audi +
                # ticked-box logins into the durable-MBB QR before creating the
                # entry; here that decision used to be dropped, so a 2FA VW/Audi
                # user who asked for commands got a read-only portal entry.
                ui = self._pending_user_input
                if (
                    ui.get("enable_mbb_commands")
                    and self._pending_brand in ("volkswagen", "audi")
                ):
                    self._pending_portal_data = self._pending_entry_data
                    self._pending_portal_title = (
                        f"{_brand_label(self._pending_brand)} — "
                        f"{self._pending_username}"
                    )
                    self._dag_mbb = True
                    self._dag_mbb_command = True
                    self._dag_brand = self._pending_brand
                    self._dag_user_input = dict(ui)
                    self._dag_request_task = None
                    self._dag_poll_task = None
                    self._dag_user_code = ""
                    self._dag_verification_uri = ""
                    self._dag_device_code = ""
                    self._dag_tokens = None
                    self._dag_mbb_tokens = None
                    self._dag_mbb_client_id = ""
                    self._dag_mbb_ineligible = False
                    self._dag_mbb_failure_reason = ""
                    self._dag_user_id = ""
                    self._dag_error = ""
                    return await self.async_step_browser_login_pending()
                return self.async_create_entry(
                    title=f"{_brand_label(self._pending_brand)} — {self._pending_username}",
                    data=self._pending_entry_data,
                )

        return self.async_show_form(
            step_id="mfa",
            data_schema=vol.Schema({
                vol.Required("mfa_code"): _MFA_SELECTOR,
            }),
            description_placeholders={"username": self._pending_username},
            errors=errors,
        )

    # Steps that can only run against a configured entry — so diagnostics and
    # the three-dots debug toggle exist. Everything else reaches the report
    # link from a setup that never produced an entry.
    _PORSCHE_STEPS_WITH_ENTRY: frozenset[str] = frozenset({"reauth", "reconfigure"})
    # Walls name their screen in the WARNING log; captchas do not.
    _PORSCHE_WALL_REASONS: frozenset[str] = frozenset(
        {"porsche_login_wall", "porsche_portal_step"}
    )

    @staticmethod
    def _porsche_report_url(
        step: str, reason: str, screen: str = "", version: str = ""
    ) -> str:
        """Build a PII-FREE pre-filled GitHub issue URL for a Porsche login wall.

        #1337 — when the headless login hits a screen we can't clear (captcha /
        consent / an unknown Auth0 ACUL screen), we don't yet know WHICH screen
        it is for that account. Rather than wait for a reporter to volunteer a
        capture, the setup dialog hands the user a one-click "report this" link
        so we get the decisive datapoint cleanly.

        #1737 — the capture instructions used to be the same paragraph for every
        caller, and wrong for most of them. Two corrections:

        * The three-dots debug toggle needs a configured entry. A failed initial
          setup leaves none, so sending those reporters there is a dead end they
          then have to tell us about (#1337 2026-09-22: "i cannot enable debug on
          the integration, because i never had [set up] the integration").
        * For a WALL the decisive datapoint is already in the default log: the
          screen and page markers ride in ``PorscheLoginWallError``'s own message
          and are logged at WARNING. Asking for debug logging plus "reproduce
          once" costs an extra login attempt on an account where repeated
          failures cause lockouts — for nothing. #1633 shows a reporter supplying
          exactly that line with no debug logging involved.

        Privacy: the query string carries ONLY non-identifying context — which
        step failed, the error key, the Auth0 screen name if known, and our own
        version. It must NEVER contain a VIN, e-mail, password, token, captcha
        text, or any full auth URL (those carry ``state``/``code``). Everything
        sensitive stays in the auto-redacted diagnostics the body asks the user
        to attach — never in the URL. (Redaction-gate: no secrets/PII in query
        strings.)
        """
        from urllib.parse import urlencode  # noqa: PLC0415

        has_entry = step in VagConnectConfigFlow._PORSCHE_STEPS_WITH_ENTRY

        if reason in VagConnectConfigFlow._PORSCHE_WALL_REASONS:
            capture = (
                "Most useful, and it costs no further login attempt: Home Assistant "
                "has already written the decisive line. Open Settings -> System -> "
                "Logs (or home-assistant.log) and copy the one WARNING line from VW "
                "Group Connect that contains 'markers=' -- it names the screen and "
                "the page flags this stopped on. Please do NOT retry the login to "
                "reproduce it: repeated failed attempts have locked Porsche accounts."
            )
        else:
            capture = (
                "Most useful: did the captcha image actually appear in the dialog, "
                "or was the space where it should be empty or broken? And if you got "
                "a code typed in, what came back -- a rejection, a fresh image, or a "
                "connection error? Please do NOT retry the login just to check: "
                "repeated failed attempts have locked Porsche accounts."
            )

        if has_entry:
            where = (
                "The integration is already set up, so please also attach Download "
                "diagnostics (automatically redacted). If you are willing to make one "
                "more attempt, the 'Porsche auth:' lines name the exact screen: "
                "three-dots menu -> Enable debug logging."
            )
        else:
            where = (
                "The setup did not complete, so there is no entry yet: no diagnostics "
                "file to download, and the three-dots debug toggle has nothing to hang "
                "off. If deeper logs are needed, put this in configuration.yaml and "
                "restart -- the 'Porsche auth:' lines then name the exact screen:\n\n"
                "    logger:\n"
                "      logs:\n"
                "        custom_components.vag_connect.cariad.auth.porsche: debug"
            )

        title = f"[Porsche login] {reason}"
        body = (
            "Auto-filled by the VW Group Connect setup dialog.\n\n"
            f"- Step: {step}\n"
            f"- Error: {reason}\n"
            f"- Auth0 screen: {screen or 'unknown'}\n"
            + (f"- Integration: vag_connect {version}\n" if version else "")
            + "\nWhat happened (optional):\n\n\n"
            + capture
            + "\n\n"
            + where
            + "\n"
        )
        query = urlencode({"labels": "porsche,auth", "title": title, "body": body})
        return (
            "https://github.com/its-me-prash/vwgroup-connect-ha/issues/new?"
            + query
        )

    @staticmethod
    def _porsche_captcha_img_html(data_uri: str) -> str:
        """Resize a tiny inline captcha SVG for visibility.

        b19 (#1337, CJNE-comparison #12) — mirrors ha-porscheconnect's
        ``_async_form_captcha``: Porsche's native captcha SVG is 150x50,
        too small to read comfortably; blown up to 300x100 with a white
        background. Non-SVG images (a raster fallback) pass through as-is.
        """
        import base64  # noqa: PLC0415

        try:
            header, payload = data_uri.split(",", 1)
            if "svg" in header:
                svg = base64.b64decode(payload)
                svg = svg.replace(
                    b'width="150" height="50"',
                    b'width="300" height="100" style="background-color:white"',
                )
                payload = base64.b64encode(svg).decode("ascii")
                data_uri = f"{header},{payload}"
        except Exception:  # noqa: BLE001 — cosmetic only, never break the form
            pass
        return f'<img src="{data_uri}" />'

    async def _persist_porsche_token_store(
        self, entry_id: str, tok: dict[str, Any] | None
    ) -> None:
        """v4.7.7 (#1337) — on Porsche reauth/reconfigure, OVERWRITE the per-entry
        token store with the freshly solved-captcha token.

        The coordinator prefers the persisted token store; the entry.data bridge
        (``porsche_initial_tokens``) is only promoted when that store is EMPTY. On
        a reauth the store still holds the old, now-dead token, so without this
        overwrite the reload would restore the dead token and loop straight back
        to reauth. Mirrors the DAG QR reauth's store overwrite. Fail-soft: a
        storage error must not block the (otherwise successful) reauth.
        """
        if not tok:
            return
        try:
            from homeassistant.helpers.storage import Store  # noqa: PLC0415

            from .cariad.auth._token_storage import (  # noqa: PLC0415
                _STORAGE_VERSION,
                TokenStorage,
                storage_key_for_entry,
            )
            from .cariad.models import TokenSet  # noqa: PLC0415
            fresh = TokenSet(
                access_token=str(tok.get("access_token", "")),
                refresh_token=str(tok.get("refresh_token", "")),
                id_token=str(tok.get("id_token", "")),
                expires_at=float(tok.get("expires_at", 0.0) or 0.0),
                strategy=str(tok.get("strategy", "") or "porsche"),
            )
            store: Store[dict[str, Any]] = Store(
                self.hass, _STORAGE_VERSION, storage_key_for_entry(entry_id)
            )
            await TokenStorage(store).save(fresh)
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "Porsche: could not overwrite token store on reauth", exc_info=True
            )

    async def async_step_porsche_captcha(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """b19 (#1337, CJNE-comparison #12) — solve Porsche's Auth0 captcha.

        Reached only from Porsche email+password login (initial setup or
        reauth) when Auth0 rendered a captcha instead of continuing the
        redirect chain (``PorscheCaptchaRequiredError``). This is NOT a
        generic "try again" retry: the Auth0 ``state`` and PKCE
        ``code_verifier`` captured when the captcha was first raised must be
        reused (see ``auth/porsche.py::PorscheAuth.authenticate`` — they are
        bound to the original ``/authorize`` transaction and cannot be
        regenerated), so this calls ``_validate_credentials`` with the
        captcha resume kwargs rather than looping back to
        ``async_step_email_password``.

        NOT LIVE-VERIFIED — grounded against CJNE/pyporscheconnectapi's
        extraction (Apache-2.0) and ``ha-porscheconnect``'s config-flow step
        (same author, same license), but this project has no live account
        that has actually hit a Porsche captcha yet.
        """
        errors: dict[str, str] = {}
        from .cariad.exceptions import PorscheCaptchaRequiredError  # noqa: PLC0415

        # #1337 — one report link for every give-up path in this step, so a user
        # who hits a wall we can't clear can hand us the decisive datapoint.
        def _abort_report(
            reason: str, screen: str = ""
        ) -> config_entries.ConfigFlowResult:
            return self.async_abort(
                reason=reason,
                description_placeholders={
                    "portal_url": _PORSCHE_PORTAL_URL,
                    "report_url": self._porsche_report_url(
                        self._porsche_captcha_return or "porsche_captcha", reason,
                        screen, version=integration_version(self.hass),
                    ),
                },
            )

        if user_input is not None:
            code = str(user_input.get(CONF_CAPTCHA_CODE, "")).strip()
            if not code:
                # Blank submit — nothing was consumed, so re-show the SAME image
                # (no fresh challenge fetched → no extra hit on Porsche's Auth0).
                errors["base"] = "missing_captcha"
            else:
                if self._porsche_captcha_return == "reauth":
                    country = self._porsche_reauth_country
                elif self._porsche_captcha_return == "reconfigure":
                    country = self._pending_user_input.get(CONF_COUNTRY, "us")
                else:
                    country = self._pending_entry_data.get(CONF_COUNTRY, "us")
                try:
                    _tok = await _validate_credentials(
                        self.hass, "porsche",
                        self._pending_username, self._pending_password,
                        country=country,
                        captcha_code=code,
                        captcha_state=self._porsche_captcha_state,
                        captcha_verifier=self._porsche_captcha_verifier,
                        captcha_resume=self._porsche_captcha_resume,
                        # #1752 — the jar from the attempt that showed this
                        # image, so the solved captcha goes back into the
                        # same Auth0 transaction rather than a fresh one.
                        cookie_jar=self._porsche_captcha_jar,
                    )
                except PorscheCaptchaRequiredError as err:
                    # Chained captcha (CJNE-comparison #12 — ha-porscheconnect
                    # handles this the same way): Auth0 rendered ANOTHER one
                    # rather than accepting or cleanly rejecting the solution.
                    # Bound the loop — repeated failed attempts have LOCKED
                    # Porsche accounts (ha-porscheconnect#199), so after a few
                    # tries we stop and offer a report instead of hammering.
                    self._porsche_captcha_attempts += 1
                    if self._porsche_captcha_attempts >= 3:
                        return _abort_report("porsche_captcha_cooldown")
                    # Fresh image/state/verifier — never re-show a consumed one.
                    self._porsche_captcha_image    = err.captcha_image
                    self._porsche_captcha_state    = err.state
                    self._porsche_captcha_verifier = err.code_verifier
                    self._porsche_captcha_resume   = err.resume
                    self._porsche_captcha_jar   = err.cookie_jar
                    errors["base"] = "captcha_retry"
                except ValueError as err:
                    mapped = _map_error(str(err))
                    if mapped == "porsche_login_wall":
                        # b23 (#1337) — the captcha was accepted but the login
                        # then hit the post-password captcha/consent wall.
                        # Re-showing the now-consumed captcha would just invite a
                        # lockout-risking retry, so stop cleanly + offer a report.
                        # v4.7.10 (#1400) — a non-identity porsche.com host means
                        # the web-portal step, which aborts with its own reason.
                        screen = _wall_screen(str(err))
                        return _abort_report(_porsche_wall_reason(screen), screen)
                    if mapped == "cannot_connect":
                        # Transient — the challenge may still be valid, so let the
                        # user retry rather than forcing a full restart.
                        errors["base"] = "cannot_connect"
                    elif mapped == "invalid_credentials":
                        # #1752 — Porsche refused the SIGN-IN here, not the
                        # captcha: PorscheAuth raises AuthenticationError on a
                        # rejected password and _map_error passes
                        # invalid_credentials straight through, so it fell into
                        # the branch below and was reported as "that captcha
                        # could not be verified and it is now used up" — sending
                        # people to re-check a challenge that was fine, and
                        # inviting the retry this whole step exists to avoid.
                        # The captcha is consumed either way, so still stop; the
                        # reason just has to be the true one.
                        return _abort_report("porsche_captcha_credentials")
                    else:
                        # Auth0 rejected without re-challenging: the captcha is
                        # consumed and dead. Don't loop on a stale image — stop
                        # cleanly; a fresh login gets a fresh transaction.
                        return _abort_report("porsche_captcha_failed")
                else:
                    self._porsche_captcha_attempts = 0
                    if self._porsche_captcha_return == "reauth":
                        reauth_entry = self.hass.config_entries.async_get_entry(
                            self._porsche_reauth_entry_id
                        )
                        if reauth_entry is None:
                            return self.async_abort(reason="reauth_failed")
                        self.hass.config_entries.async_update_entry(
                            reauth_entry,
                            data={
                                **reauth_entry.data,
                                CONF_PASSWORD: self._pending_password,
                                CONF_SPIN: self._porsche_reauth_spin,
                                # v4.7.7 (#1337) — bridge the freshly solved-captcha
                                # token so the reload reuses it (refresh) instead of
                                # a fresh interactive login (another captcha).
                                **({"porsche_initial_tokens": _tok} if _tok else {}),
                            },
                        )
                        # v4.7.7 — overwrite the token store so the reload reuses
                        # the fresh token, not the dead one it still holds.
                        await self._persist_porsche_token_store(
                            reauth_entry.entry_id, _tok
                        )
                        await self.hass.config_entries.async_reload(
                            reauth_entry.entry_id
                        )
                        return self.async_abort(reason="reauth_successful")
                    if self._porsche_captcha_return == "reconfigure":
                        # G1 (#1337) — a captcha hit during Reconfigure. Mirror
                        # async_step_reconfigure's in-place update (Porsche is
                        # never MBB-eligible, so no command-channel chain here).
                        entry = self.hass.config_entries.async_get_entry(
                            self._porsche_reconfigure_entry_id
                        )
                        if entry is None:
                            return self.async_abort(reason="reconfigure_failed")
                        brand = self._pending_brand
                        username = self._pending_username
                        password = self._pending_password
                        new_unique_id = f"{brand}_{username}"
                        await self.async_set_unique_id(new_unique_id)
                        if new_unique_id != entry.unique_id:
                            self._abort_if_unique_id_configured()
                        base = self._build_entry_data(
                            brand, username, password, self._pending_user_input
                        )
                        merged = (
                            base if new_unique_id != entry.unique_id
                            else {**entry.data, **base}
                        )
                        if _tok:  # v4.7.7 — bridge the solved-captcha token
                            merged["porsche_initial_tokens"] = _tok
                        self.hass.config_entries.async_update_entry(
                            entry,
                            title=f"{_brand_label(brand)} — {username}",
                            unique_id=new_unique_id,
                            data=merged,
                        )
                        await self._persist_porsche_token_store(entry.entry_id, _tok)
                        await self.hass.config_entries.async_reload(entry.entry_id)
                        return self.async_abort(reason="reconfigure_successful")
                    # "email_password" — Porsche is never MBB-eligible (VW/Audi
                    # only), so the non-captcha path's plain create-entry branch
                    # is the only outcome here.
                    if _tok:  # v4.7.7 — bridge the solved-captcha token
                        self._pending_entry_data = {
                            **self._pending_entry_data,
                            "porsche_initial_tokens": _tok,
                        }
                    return self.async_create_entry(
                        title=f"{_brand_label(self._pending_brand)} — {self._pending_username}",
                        data=self._pending_entry_data,
                    )

        return self.async_show_form(
            step_id="porsche_captcha",
            data_schema=vol.Schema({vol.Required(CONF_CAPTCHA_CODE): str}),
            errors=errors,
            description_placeholders={
                "captcha_img": self._porsche_captcha_img_html(
                    self._porsche_captcha_image
                ),
                "portal_url": _PORSCHE_PORTAL_URL,
                "report_url": self._porsche_report_url(
                    self._porsche_captcha_return or "porsche_captcha",
                    "porsche_captcha", version=integration_version(self.hass),
                ),
            },
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Re-auth when credentials expire."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Re-enter credentials."""
        errors: dict[str, str] = {}
        reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )

        # b10 (#845/#835) — passwordless (device_grant / durable-MBB) entries have
        # no stored password (username is the BrandID `sub`), so the credential
        # form below can never succeed for them and leaves the user stuck. Route
        # them to re-run the QR sign-in, which updates the entry's tokens in place.
        #
        # #1813 — but only where that sign-in can still START. For a brand whose
        # app device-code client the manufacturer retired, this hand-off lands on
        # the device_grant_retired banner, and Home Assistant opens this flow by
        # itself on every setup attempt (ConfigEntryAuthFailed →
        # async_start_reauth_if_available), so the user is put there without
        # clicking anything. @ratclma hit that wall six times and then once more
        # on advice of mine that assumed the hand-off was enough.
        #
        # Where the code sign-in is gone, fall through to the credential form
        # instead — but ASK FOR THE USERNAME TOO. The stored one is the BrandID
        # `sub`, not an email address, so a password-only form cannot succeed
        # either. ``_needs_username`` carries that one bit to the form and to the
        # update below.
        # #1712 — EU browser sign-in. An entry that signed in through the
        # browser login renews the same way. Every other entry for an
        # Auth0-capable brand gets a choice first: the browser sign-in (which
        # gets past the attestation wall) or the old email + password form — the
        # latter is what the reauth would have shown before, and the EU Data Act
        # portal still needs it. A brand without an OFFERED browser sign-in falls
        # straight through to the credential form — this uses is_offered(), not a
        # raw AUTH0_BRANDS membership, so a denied brand (Volkswagen, whose
        # exchange never completes) is never steered into the always-failing
        # Auth0 menu on reauth, exactly as it is kept out of the setup picker.
        from .cariad.auth._auth0 import is_offered  # noqa: PLC0415
        from .cariad.auth._device_grant import qr_signin_live  # noqa: PLC0415

        if (
            reauth_entry is not None
            and is_offered(
                reauth_entry.data.get(CONF_BRAND) or "", include_unproven=True
            )
        ):
            self._auth0_brand = str(reauth_entry.data.get(CONF_BRAND, "") or "")
            _auth0_strategy = (reauth_entry.data.get("dag_initial_tokens") or {}).get(
                "strategy", ""
            )
            if _auth0_strategy == "auth0":
                return await self.async_step_reauth_auth0()
            # A live device-code / durable-MBB entry keeps its own QR reauth
            # (routed below); the Auth0 menu is only for an entry with no working
            # browser login — Audi (device grant retired) and classic password
            # entries. SEAT and CUPRA, whose device-code grant still works, fall
            # through to that QR reauth here.
            if not qr_signin_live(self._auth0_brand, _auth0_strategy) and (
                user_input is None and not self._reauth_skip_auth0_menu
            ):
                return await self.async_step_reauth_auth0_menu()

        _needs_username = False
        if (
            reauth_entry is not None
            and reauth_entry.data.get("dag_initial_tokens")
            and not reauth_entry.data.get(CONF_PASSWORD)
        ):
            from .cariad.auth._device_grant import qr_signin_live  # noqa: PLC0415
            _strategy = (reauth_entry.data.get("dag_initial_tokens") or {}).get(
                "strategy", ""
            )
            if qr_signin_live(reauth_entry.data.get(CONF_BRAND, ""), _strategy):
                return await self.async_step_reauth_qr()
            _needs_username = True

        if user_input is not None and reauth_entry is not None:
            brand    = reauth_entry.data[CONF_BRAND]
            # #1813 — on a retired-grant entry the form supplies the real email;
            # the stored value is the BrandID `sub` and would fail validation.
            username = (
                user_input.get(CONF_USERNAME) or reauth_entry.data[CONF_USERNAME]
            )
            password = user_input[CONF_PASSWORD]
            spin     = user_input.get(CONF_SPIN, reauth_entry.data.get(CONF_SPIN, ""))
            country  = reauth_entry.data.get(CONF_COUNTRY, "us")

            from .cariad.exceptions import PorscheCaptchaRequiredError  # noqa: PLC0415

            try:
                _tok = await _validate_credentials(
                    self.hass, brand, username, password, country=country
                )
            except PorscheCaptchaRequiredError as err:
                self._pending_brand    = brand
                self._pending_username = username
                self._pending_password = password
                self._porsche_captcha_return = "reauth"
                self._porsche_reauth_entry_id = reauth_entry.entry_id
                self._porsche_reauth_spin     = spin
                self._porsche_reauth_country  = country
                self._porsche_captcha_image    = err.captcha_image
                self._porsche_captcha_state    = err.state
                self._porsche_captcha_verifier = err.code_verifier
                self._porsche_captcha_resume   = err.resume
                self._porsche_captcha_jar   = err.cookie_jar
                return await self.async_step_porsche_captcha()
            except ValueError as err:
                if str(err).startswith("porsche_login_wall"):
                    # v4.7.10 (#1400) — non-identity porsche.com host = web-portal
                    # step with its own guidance; identity screens stay generic.
                    screen = _wall_screen(str(err))
                    reason = _porsche_wall_reason(screen)
                    return self.async_abort(
                        reason=reason,
                        description_placeholders={
                            "portal_url": _PORSCHE_PORTAL_URL,
                            "report_url": self._porsche_report_url(
                                "reauth", reason, screen,
                                version=integration_version(self.hass),
                            ),
                        },
                    )
                errors["base"] = _map_error(str(err))
            else:
                _new_data = {
                    **reauth_entry.data,
                    CONF_USERNAME: username,
                    CONF_PASSWORD: password,
                    CONF_SPIN: spin,
                    # v4.7.7 (#1337) — bridge a Porsche login token so the
                    # reload reuses it (refresh) instead of re-logging in.
                    **({"porsche_initial_tokens": _tok} if _tok else {}),
                }
                # #1813 — the credentials just changed UNDER the stored token,
                # and neither copy of that token was being replaced. The QR
                # branch below states the rule in its own docstring: the
                # coordinator prefers the persisted store over
                # ``dag_initial_tokens``, so a reauth that leaves the store
                # alone re-loads the very token set it was meant to replace. The
                # QR branch overwrites both; this branch overwrote neither.
                #
                # What that cost @ratclma: a converted entry loaded its expired
                # device-grant token, spent a doomed refresh against a client the
                # manufacturer has retired, and only then logged in with the new
                # password — with the wasted refresh counted by the storm guard
                # that then pauses the entry. The leftover ``dag_initial_tokens``
                # is harmless at runtime (it is read only when the store is
                # empty) but it sits in the diagnostics looking exactly like a
                # cause, which is how it misled the reporter.
                #
                # Scoped to ``_needs_username`` on purpose. That is the entry
                # which had NO password at all, so there is no password-based
                # channel here whose tokens could be discarded. An ordinary
                # Audi, Škoda, SEAT or CUPRA device-login entry never reaches
                # this branch — it is routed to the code sign-in above — and the
                # durable MBB channels attach their tokens to entries that
                # already have a password. Widening this to every entry with a
                # stored token set would repeat #118 in a new place: throwing
                # away a refreshable token on every reauth.
                if _needs_username:
                    _new_data.pop("dag_initial_tokens", None)
                    await self._clear_token_store(reauth_entry.entry_id)
                self.hass.config_entries.async_update_entry(
                    reauth_entry, data=_new_data,
                )
                await self._persist_porsche_token_store(reauth_entry.entry_id, _tok)
                await self.hass.config_entries.async_reload(reauth_entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        # #1813 — a retired-grant entry needs the email as well, and deliberately
        # with NO default: the stored value is an account UUID, and pre-filling it
        # would invite the user to leave it and type only a password, which is the
        # one thing that cannot work. An empty required field asks the question.
        _schema: dict[Any, Any] = {}
        if _needs_username:
            _schema[vol.Required(CONF_USERNAME)] = _USERNAME_SELECTOR
        _schema[vol.Required(CONF_PASSWORD)] = _PASSWORD_SELECTOR
        _schema[vol.Optional(
            CONF_SPIN,
            default=reauth_entry.data.get(CONF_SPIN, "") if reauth_entry else "",
        )] = _SPIN_SELECTOR

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(_schema),
            errors=errors,
            description_placeholders={
                "brand":    BRANDS.get(reauth_entry.data.get(CONF_BRAND, ""), "") if reauth_entry else "",
                # On a retired-grant entry the stored username is the account
                # UUID; showing it as "your account" would be a lie and pasting it
                # into the prompt would be worse. Blank it for that case.
                "username": (
                    "" if _needs_username
                    else (reauth_entry.data.get(CONF_USERNAME, "") if reauth_entry else "")
                ),
            },
        )

    async def _clear_token_store(self, entry_id: str) -> None:
        """Drop an entry's persisted TokenSet so the next load logs in cleanly.

        Used when a reauth replaces the credentials that minted the stored
        token, which makes that token not merely stale but unusable. Clearing
        rather than overwriting because ``_validate_credentials`` only hands
        back a token set for Porsche; for every other brand there is nothing
        fresh to save, and an empty store is exactly what makes the coordinator
        do a clean login on the reload.

        Failures are swallowed by ``TokenStorage.clear`` itself, which is the
        behaviour we want here: a store that cannot be removed leaves the old
        bad-token path in place, and that is strictly better than aborting a
        reauth that has already succeeded against the identity service.
        """
        from homeassistant.helpers.storage import Store  # noqa: PLC0415

        from .cariad.auth._token_storage import (  # noqa: PLC0415
            _STORAGE_VERSION,
            TokenStorage,
            storage_key_for_entry,
        )
        store: Store[dict[str, Any]] = Store(
            self.hass, _STORAGE_VERSION, storage_key_for_entry(entry_id)
        )
        await TokenStorage(store).clear()

    async def async_step_reauth_qr(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """b10 (#845/#835) — passwordless reauth via the QR device grant.

        A device_grant / durable-MBB entry has no stored password, so reauth
        re-runs the same QR sign-in machinery as setup. ``_reauth_qr`` makes the
        shared finish step update THIS entry's tokens in place (see
        ``_finish_reauth_qr``) instead of creating a second entry.
        """
        reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        if reauth_entry is None:
            return self.async_abort(reason="reconfigure_failed")
        strategy = (reauth_entry.data.get("dag_initial_tokens") or {}).get(
            "strategy", "device_grant"
        )
        # Mirror the state async_step_browser_login / async_step_mbb_login set
        # before handing off to the shared pending → approve → finish steps.
        self._reauth_qr = True
        self._reauth_qr_entry_id = reauth_entry.entry_id
        self._dag_mbb = strategy == "mbb"
        self._dag_mbb_fallback = False
        self._dag_mbb_command = False
        self._dag_brand = reauth_entry.data.get(CONF_BRAND, "")
        self._dag_user_input = dict(reauth_entry.data)
        self._dag_request_task = None
        self._dag_poll_task = None
        self._dag_user_code = ""
        self._dag_verification_uri = ""
        self._dag_device_code = ""
        self._dag_tokens = None
        self._dag_mbb_tokens = None
        self._dag_mbb_client_id = ""
        self._dag_mbb_ineligible = False
        self._dag_mbb_failure_reason = ""
        self._dag_user_id = ""
        self._dag_error = ""
        return await self.async_step_browser_login_pending()

    async def _finish_reauth_qr(self) -> config_entries.ConfigFlowResult:
        """b10 — write the freshly-minted QR tokens onto the existing entry.

        The coordinator prefers the persisted token store over
        ``dag_initial_tokens`` (it only reads dag_initial_tokens when the store is
        empty), so a reauth MUST overwrite the persisted store — otherwise the
        reload would re-load the dead tokens and the reauth would no-op. Overwrite
        both the store and dag_initial_tokens, then reload the entry.
        """
        from homeassistant.helpers.storage import Store  # noqa: PLC0415

        from .cariad.auth._token_storage import (  # noqa: PLC0415
            _STORAGE_VERSION,
            TokenStorage,
            storage_key_for_entry,
        )
        from .cariad.models import TokenSet  # noqa: PLC0415

        entry = self.hass.config_entries.async_get_entry(
            self._reauth_qr_entry_id or ""
        )
        if entry is None:
            return self.async_abort(reason="reconfigure_failed")
        if self._dag_tokens is None:
            return self.async_abort(reason="dag_no_tokens")
        if self._dag_mbb:
            if self._dag_mbb_tokens is None:
                return self.async_abort(reason="mbb_not_eligible")
            fresh = TokenSet(
                access_token=self._dag_mbb_tokens.access_token,
                refresh_token=self._dag_mbb_tokens.refresh_token,
                id_token=self._dag_tokens.id_token,
                expires_at=self._dag_mbb_tokens.expires_at,
                strategy="mbb",
            )
        else:
            fresh = TokenSet(
                access_token=self._dag_tokens.access_token,
                refresh_token=self._dag_tokens.refresh_token,
                id_token=self._dag_tokens.id_token,
                expires_at=self._dag_tokens.expires_at,
                strategy="device_grant",
            )
        store: Store[dict[str, Any]] = Store(
            self.hass, _STORAGE_VERSION, storage_key_for_entry(entry.entry_id)
        )
        await TokenStorage(store).save(fresh)
        new_data = {
            **entry.data,
            "dag_initial_tokens": {
                "access_token": fresh.access_token,
                "refresh_token": fresh.refresh_token,
                "id_token": fresh.id_token,
                "expires_at": fresh.expires_at,
                "strategy": fresh.strategy,
            },
        }
        if self._dag_mbb and self._dag_mbb_client_id:
            new_data["mbb_client_id"] = self._dag_mbb_client_id
        self.hass.config_entries.async_update_entry(entry, data=new_data)
        await self.hass.config_entries.async_reload(entry.entry_id)
        return self.async_abort(reason="reauth_successful")

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Reconfigure without removing the integration."""
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])

        if user_input is not None and entry is not None:
            brand    = user_input[CONF_BRAND]
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            country  = user_input.get(CONF_COUNTRY, "us")

            from .cariad.exceptions import PorscheCaptchaRequiredError  # noqa: PLC0415

            try:
                _tok = await _validate_credentials(
                    self.hass, brand, username, password, country=country
                )
            except PorscheCaptchaRequiredError as err:
                # G1 (#1337) — a Porsche captcha during Reconfigure used to
                # propagate uncaught here (only ValueError was handled) and crash
                # the flow. Route it through the shared captcha step; the success
                # branch there updates THIS entry in place.
                self._pending_brand    = brand
                self._pending_username = username
                self._pending_password = password
                self._pending_user_input = dict(user_input)
                self._porsche_captcha_return = "reconfigure"
                self._porsche_reconfigure_entry_id = entry.entry_id
                self._porsche_captcha_attempts = 0
                self._porsche_captcha_image    = err.captcha_image
                self._porsche_captcha_state    = err.state
                self._porsche_captcha_verifier = err.code_verifier
                self._porsche_captcha_resume   = err.resume
                self._porsche_captcha_jar   = err.cookie_jar
                return await self.async_step_porsche_captcha()
            except ValueError as err:
                if str(err).startswith("porsche_login_wall"):
                    # v4.7.10 (#1400) — non-identity porsche.com host = web-portal
                    # step with its own guidance; identity screens stay generic.
                    screen = _wall_screen(str(err))
                    reason = _porsche_wall_reason(screen)
                    return self.async_abort(
                        reason=reason,
                        description_placeholders={
                            "portal_url": _PORSCHE_PORTAL_URL,
                            "report_url": self._porsche_report_url(
                                "reconfigure", reason, screen,
                                version=integration_version(self.hass),
                            ),
                        },
                    )
                errors["base"] = _map_error(str(err))
            else:
                new_unique_id = f"{brand}_{username}"
                await self.async_set_unique_id(new_unique_id)
                # v2.17.1 (#584) — abort ONLY if the account was changed to one
                # that already has its own entry. Reconfiguring the SAME account
                # must update in place; the old `_abort_if_unique_id_configured(
                # updates=...)` matched the very entry being reconfigured and
                # aborted with "already configured", making Reconfigure (and the
                # MBB toggle it surfaces) unreachable for existing users.
                account_changed = new_unique_id != entry.unique_id
                if account_changed:
                    self._abort_if_unique_id_configured()

                base = self._build_entry_data(brand, username, password, user_input)
                # v2.17.2 — for the SAME account, MERGE so a credential update
                # keeps everything the base builder doesn't own: the durable-MBB
                # command channel, supplementary-portal creds, DAG tokens (the
                # old code passed only base fields, silently wiping an existing
                # two-way channel on every Reconfigure). For a DIFFERENT account
                # (unique_id changed) do a clean rebuild — carrying the previous
                # account's brand-specific tokens forward would be wrong.
                merged = base if account_changed else {**entry.data, **base}
                if _tok:  # v4.7.7 (#1337) — bridge a Porsche login token
                    merged["porsche_initial_tokens"] = _tok

                # #2202 — the box UNticked. The merge above keeps every key the
                # base builder does not own, and only the ticked box had a
                # branch, so an armed command channel stayed armed and the
                # entry kept calling MBB after the user switched it off.
                # Only an explicit False counts: the form always sends the box,
                # and a submit without it keeps the channel (v2.17.2 merge).
                # The tokens and client id stay when the entry also carries the
                # Audi BFF fallback, which runs on the same bearer and has its
                # own menu. The VIN list is never written by this channel and
                # is left alone: an MBB-primary entry reads its cars from it.
                if (
                    not account_changed
                    and brand in ("volkswagen", "audi")
                    and "enable_mbb_commands" in user_input
                    and not user_input["enable_mbb_commands"]
                ):
                    _drop = [
                        CONF_MBB_COMMAND_CHANNEL,
                        CONF_MEB_COMMANDS_UNAVAILABLE,
                        CONF_MBB_COMMANDS_BLOCKED_REASON,
                    ]
                    if not merged.get(CONF_MBB_COMMAND_FALLBACK):
                        _drop += [CONF_MBB_COMMAND_TOKENS, CONF_MBB_COMMAND_CLIENT_ID]
                    for _key in _drop:
                        merged.pop(_key, None)

                # v2.17.2 (#666) — arm the durable-MBB command channel on an
                # EXISTING portal entry via Reconfigure (VW/Audi). Mirrors the
                # initial email_password MBB chain; the QR finish/approve steps
                # update THIS entry in place (see _mbb_reconfigure_entry_id +
                # _create_or_update_portal_entry).
                #
                # v2.18.0 (#584) — this used to also require the channel NOT to
                # be on already, which turned re-approval into a dead end: the
                # one moment you need to re-run the QR flow is when the channel
                # is armed but its tokens are gone, and that was the exact case
                # the guard excluded. Ticking the box did nothing, and the only
                # escape was delete + re-add — which renames every entity and
                # takes the user's dashboards and automations with it.
                #
                # So a ticked box now always offers the approval, and submitting
                # Reconfigure with MBB on means "re-approve". Reconfigure already
                # demands the password, so this is not a surprise step.
                if (
                    user_input.get("enable_mbb_commands")
                    and brand in ("volkswagen", "audi")
                ):
                    self._mbb_reconfigure_entry_id = entry.entry_id
                    self._mbb_reconfigure_unique_id = new_unique_id
                    self._pending_portal_data = merged
                    self._pending_portal_title = f"{_brand_label(brand)} — {username}"
                    self._dag_mbb = True
                    self._dag_mbb_command = True
                    self._dag_brand = brand
                    self._dag_user_input = dict(user_input)
                    self._dag_request_task = None
                    self._dag_poll_task = None
                    self._dag_user_code = ""
                    self._dag_verification_uri = ""
                    self._dag_device_code = ""
                    self._dag_tokens = None
                    self._dag_mbb_tokens = None
                    self._dag_mbb_client_id = ""
                    self._dag_mbb_ineligible = False
                    self._dag_mbb_failure_reason = ""
                    self._dag_user_id = ""
                    self._dag_error = ""
                    return await self.async_step_browser_login_pending()

                # #118. A changed account gets a clean rebuild of the entry's
                # data above, because carrying the previous account's tokens
                # forward would be wrong. The token file was not part of that:
                # it is keyed by the entry, not by the account, so the reload
                # found it, started no sign-in and went on reading the
                # previous account until that account's refresh was refused.
                # A changed brand is the same case with a set minted by
                # another brand's client.
                #
                # Before the entry is updated, not after: the entry has an
                # update listener, so the change itself can bring a reload.
                # And before the Porsche save below, which writes the NEW
                # account's set into the same file.
                #
                # Only for a changed account. New credentials for the same
                # account keep the file; dropping a refreshable set on every
                # credential update is what #118 was about.
                if account_changed:
                    await self._clear_token_store(entry.entry_id)
                self.hass.config_entries.async_update_entry(
                    entry,
                    title=f"{_brand_label(brand)} — {username}",
                    unique_id=new_unique_id,
                    data=merged,
                )
                await self._persist_porsche_token_store(entry.entry_id, _tok)
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")

        current = entry.data if entry else {}
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_credentials_schema(
                brand=current.get(CONF_BRAND, ""),
                username=current.get(CONF_USERNAME, ""),
                scan_interval=current.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                spin=current.get(CONF_SPIN, ""),
                # v2.18.0 (#584) — this argument was simply not passed, so the
                # box fell back to its `False` default and rendered unticked for
                # everyone, including users whose MBB channel was on. It read as
                # "MBB is off" while the code believed it was on, and the two
                # disagreeing is what made the dead end above inescapable: the
                # form told you to tick a box that was already effectively set.
                # Note the schema field is named enable_mbb_commands but the
                # stored key is CONF_MBB_COMMAND_CHANNEL — they are not the same
                # string, which is how this stayed invisible.
                enable_mbb_commands=bool(current.get(CONF_MBB_COMMAND_CHANNEL, False)),
                country=current.get(CONF_COUNTRY, "us"),
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> VagConnectOptionsFlow:
        """Return options flow handler."""
        return VagConnectOptionsFlow(config_entry)

    @staticmethod
    def _build_entry_data(
        brand: str, username: str, password: str, user_input: dict[str, Any]
    ) -> dict[str, Any]:
        """Build the config entry data dict from validated user input."""
        data: dict[str, Any] = {
            CONF_BRAND:         brand,
            CONF_USERNAME:      username,
            CONF_PASSWORD:      password,
            CONF_SPIN:          user_input.get(CONF_SPIN, ""),
            CONF_SCAN_INTERVAL: max(
                int(user_input.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
                MIN_SCAN_INTERVAL,
            ),
        }
        # v2.15.5 — the US/Canada region picker is ONLY meaningful for the
        # volkswagen_na brand (it selects the MYVW client_id + API host).
        # Previously we stamped CONF_COUNTRY="us" onto EVERY brand's entry,
        # which polluted Swiss/EU entries with a bogus country="us" (the
        # field is shown to all email/password brands via the shared schema).
        # It is harmless downstream — the EU Data Act portal builds its OIDC
        # state from its own country/language defaults ("de__de__BRAND"), not
        # from CONF_COUNTRY — but it is misleading in diagnostics and a latent
        # trap. So we only persist it for the NA brands; every other brand
        # leaves it unset (the coordinator/factory already default to "us").
        #
        # #1433 — audi_na now ALSO routes on country: CA selects the EMEA CARIAD
        # BFF garage base (audi_na._market_bff_base), so a Canadian Audi whose
        # country was dropped landed on the US garage and found 0 vehicles. Both
        # NA brands therefore persist it.
        if brand.lower() in ("volkswagen_na", "audi_na"):
            data[CONF_COUNTRY] = user_input.get(CONF_COUNTRY, "us")
        return data


# ── Options Flow ──────────────────────────────────────────────────────────────

# ── v2.19.0: Tibber Data-API OAuth2 (auth-code + PKCE) config-flow constants ─
_TIBBER_REDIRECT_URI = "https://my.home-assistant.io/redirect/oauth"


def _tibber_pkce_challenge(verifier: str) -> str:
    """S256 PKCE challenge (base64url, no padding) for a code verifier."""
    import base64  # noqa: PLC0415
    import hashlib  # noqa: PLC0415
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class VagConnectOptionsFlow(VwDeReauthMixin, config_entries.OptionsFlow):
    """Scan interval + S-PIN without full reconfigure."""

    def _single_skoda_bound_key(self, key_map: Any) -> tuple[str, str] | None:
        """Return the known single vehicle's effective key, if VIN-bound."""
        if self._config_entry.data.get(CONF_BRAND) != "skoda":
            return None
        coord = getattr(self._config_entry, "runtime_data", None)
        vehicles = getattr(coord, "vehicles", None)
        if not isinstance(vehicles, dict) or len(vehicles) != 1:
            return None
        if not isinstance(key_map, dict):
            return None
        vin = str(next(iter(vehicles))).strip().upper()
        record = key_map.get(vin)
        key = record.get("key") if isinstance(record, dict) else None
        if isinstance(key, str) and key.strip():
            return vin, key.strip()
        return None

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry
        # b1/C1 — state for the optional "add vw.de read channel" sub-flow.
        # One initialiser, shared with the repair flow: two copies of the same
        # four attributes is how they drift apart.
        self.ovw_reset()
        self._ovw_pending_options: dict[str, Any] = {}
        # VW EU Two-Way (650d46ca) opt-in: options stashed while the login sub-flow runs
        self._vweu_pending_options: dict[str, Any] = {}
        # b8/C1 — state for the "add EU Data Act portal read channel" sub-flow.
        self._oportal_pending_options: dict[str, Any] = {}
        # v2.19.0 — state for the "add Tibber read channel" OAuth2 sub-flow.
        self._otib_pending_options: dict[str, Any] = {}
        self._otib_client_id: str = ""
        self._otib_client_secret: str = ""
        self._otib_verifier: str = ""
        self._otib_state: str = ""
        # Options stashed while the "link a local OBD source" sub-step runs.
        self._oobd_pending_options: dict[str, Any] = {}
        # Options stashed while the "switch to volkswagen.de only" confirm step runs.
        self._ovo_pending_options: dict[str, Any] = {}
        # #968 — options stashed while the companion pairing step runs.
        self._ocp_pending_options: dict[str, Any] = {}
        # Spritmonitor.de charging log: options stashed while its two steps
        # run, plus the token and the logbook tanks the first step read.
        self._osm_pending_options: dict[str, Any] = {}
        self._osm_token: str = ""
        self._osm_targets: list[Any] = []

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Options: scan interval, S-PIN, reverse geocoding opt-in."""
        # #1717 (@Ra72xx) — when the "needs re-login" repair starts this flow it
        # passes a marker, and we open the volkswagen.de login step directly
        # instead of the full settings form. Without this the Fix button would
        # only save the Settings navigation and still leave the user hunting for
        # the tick box. Guarded on BOTH no user_input (so an in-progress form
        # submit is never hijacked) and the exact marker value (so an unrelated
        # payload cannot reroute the flow); a normal options open has no
        # init_data at all and is completely unaffected.
        if user_input is None and (self.init_data or {}).get("goto") == "add_vwde":
            return await self.async_step_add_vwde()
        from .const import (  # noqa: PLC0415
            CONF_VWEU_DEVICE_GRANT,
            CONF_VWEU_TWOWAY_COOKIES,
            CONF_VWEU_TWOWAY_EMAIL,
            CONF_VWEU_TWOWAY_PASSWORD,
            CONF_VWEU_TWOWAY_TOKENS,
        )

        errors: dict[str, str] = {}
        if user_input is not None:
            # v2.15.5 — ABRP: if the user flipped the master switch on, both
            # the developer api_key and the per-vehicle token must be set,
            # else the sender can't authenticate. Re-show the form with an
            # error instead of saving a half-configured (silently dormant)
            # state. The values themselves never get logged.
            if user_input.get(CONF_ABRP_ENABLE):
                if not (user_input.get(CONF_ABRP_API_KEY) or "").strip() or not (
                    user_input.get(CONF_ABRP_USER_TOKEN) or ""
                ).strip():
                    errors["base"] = "abrp_credentials_required"

        # Only persist / branch when the submit validated cleanly. On an
        # error we fall through to re-show the form (with ``errors``) below.
        if user_input is not None and not errors:
            # #2877 (@realResi) — the frontend leaves a CLEARED S-PIN field OUT of
            # the submit, it does not send "". With suggested_value (not default)
            # nothing re-fills it, so a cleared field is simply missing here and
            # the options→data fold ({**entry.data, **options}) then keeps the old
            # value. Make the clear explicit: the shared field (always shown) and
            # every per-VIN field the form ACTUALLY showed turn a missing key into
            # "". Only the shown VINs, so a car not yet loaded when the form opened
            # is never wiped. Must run before the fold below so it sees the "".
            user_input.setdefault(CONF_SPIN, "")
            for _shown_vin in getattr(self, "_spin_by_vin_shown", []):
                user_input.setdefault(f"{CONF_SPIN_BY_VIN}_{_shown_vin}", "")
            # v2.17.5 (#759) — fold the per-VIN S-PIN fields into one
            # CONF_SPIN_BY_VIN dict and drop the transient per-field keys so they
            # never persist as standalone options. Empty fields = shared S-PIN.
            _by_vin: dict[str, str] = {}
            _had_per_vin_fields = False
            for _k in list(user_input.keys()):
                if _k.startswith(f"{CONF_SPIN_BY_VIN}_"):
                    _had_per_vin_fields = True
                    _val = str(user_input.pop(_k) or "").strip()
                    if _val:
                        _by_vin[_k[len(CONF_SPIN_BY_VIN) + 1:]] = _val
            if _had_per_vin_fields:
                # Write the resolved dict UNCONDITIONALLY (even when empty) so
                # blanking a field actually clears that VIN's override. Before,
                # an empty result left the key absent, and the options→data fold
                # (see the entry.options trap) then kept the stale value — so a
                # per-VIN S-PIN could never be removed once set (#759 follow-up).
                user_input[CONF_SPIN_BY_VIN] = _by_vin
            # Škoda: "clear stored official API key" wipes the manual key AND the
            # per-VIN auto-enrolled map here, so a rotated or exposed key can be
            # removed from the integration (#1286, n3roGit) — until now there was no
            # way to remove an auto-enrolled key. A native login then auto-creates a
            # fresh one on the next update. Takes precedence over the key fields on
            # the same submit, so a re-save with the key still pre-filled clears.
            from .const import (  # noqa: PLC0415
                CONF_READ_PRIORITY,
                CONF_SKODA_OFFICIAL_API_KEY,
                CONF_SKODA_OFFICIAL_KEYS,
            )
            _clear_official = bool(user_input.pop("clear_skoda_official_key", False))
            if _clear_official:
                user_input[CONF_SKODA_OFFICIAL_API_KEY] = ""
                user_input[CONF_SKODA_OFFICIAL_KEYS] = {}
                for _kk in [
                    k for k in list(user_input.keys())
                    if k.startswith(f"{CONF_SKODA_OFFICIAL_KEYS}_")
                ]:
                    user_input.pop(_kk, None)
            # Škoda per-VIN official API keys — fold the transient
            # skoda_official_keys_<VIN> fields into the CONF_SKODA_OFFICIAL_KEYS
            # map {VIN: {"key": ...}}. Keys are VIN-bound, so this lets a multi-car
            # account enter one per car. A typed key overrides that VIN's entry; a
            # BLANK field keeps the existing entry (NOT a wipe) — unlike the S-PIN
            # above, because an official key can be auto-enrolled and expensive to
            # recreate, and a password field may render blank on reopen, so
            # blanking must never silently delete a saved key. Start from the stored
            # map so untouched VINs (incl. auto-enrolled ones) are preserved.
            # Skipped entirely when the clear switch above fired.
            _off_fields = [] if _clear_official else [
                _k for _k in list(user_input.keys())
                if _k.startswith(f"{CONF_SKODA_OFFICIAL_KEYS}_")
            ]
            if _off_fields:
                _stored = (
                    self._config_entry.options.get(CONF_SKODA_OFFICIAL_KEYS)
                    or self._config_entry.data.get(CONF_SKODA_OFFICIAL_KEYS)
                )
                _off_map = dict(_stored) if isinstance(_stored, dict) else {}
                for _k in _off_fields:
                    _vin = _k[len(CONF_SKODA_OFFICIAL_KEYS) + 1:].strip().upper()
                    _val = str(user_input.pop(_k) or "").strip()
                    if not _val:
                        continue  # keep existing entry; never wipe on a blank field
                    _prev = _off_map.get(_vin)
                    if isinstance(_prev, dict) and _prev.get("key") == _val:
                        continue  # unchanged
                    _off_map[_vin] = {"key": _val, "source": "manual"}
                user_input[CONF_SKODA_OFFICIAL_KEYS] = _off_map
            elif not _clear_official and CONF_SKODA_OFFICIAL_API_KEY in user_input:
                # On a single-car entry the displayed field edits the key
                # the transport uses, rather than saving a shadowed fallback.
                data = self._config_entry.data
                options = self._config_entry.options
                stored = options.get(CONF_SKODA_OFFICIAL_KEYS, data.get(CONF_SKODA_OFFICIAL_KEYS))
                bound = self._single_skoda_bound_key(stored)
                if bound is not None:
                    vin, old_key = bound
                    new_key = str(user_input.pop(CONF_SKODA_OFFICIAL_API_KEY) or "").strip()
                    fallback = options.get(
                        CONF_SKODA_OFFICIAL_API_KEY, data.get(CONF_SKODA_OFFICIAL_API_KEY)
                    )
                    if fallback is not None:
                        user_input[CONF_SKODA_OFFICIAL_API_KEY] = fallback
                    if new_key and new_key != old_key:
                        user_input[CONF_SKODA_OFFICIAL_KEYS] = {
                            **stored, vin: {"key": new_key, "source": "manual"}
                        }
            # #1357 — fold the transient read_priority_<VIN> fields into the
            # CONF_READ_PRIORITY map {VIN: mode}. The value is a plain enum that
            # always renders, so a field set (back) to "auto" DROPS that VIN's entry
            # (returns it to the default) — unlike the official keys, blanking here
            # is a deliberate reset, not a lost secret.
            _rp_fields = [
                _k for _k in list(user_input.keys())
                if _k.startswith(f"{CONF_READ_PRIORITY}_")
            ]
            if _rp_fields:
                from .const import (  # noqa: PLC0415
                    READ_PRIORITY_DEFAULT,
                    READ_PRIORITY_MODES,
                )
                _stored_rp = (
                    self._config_entry.options.get(CONF_READ_PRIORITY)
                    or self._config_entry.data.get(CONF_READ_PRIORITY)
                )
                _rp_map = dict(_stored_rp) if isinstance(_stored_rp, dict) else {}
                for _k in _rp_fields:
                    _vin = _k[len(CONF_READ_PRIORITY) + 1:].strip().upper()
                    _val = str(user_input.pop(_k) or "").strip()
                    if (
                        _val
                        and _val != READ_PRIORITY_DEFAULT
                        and _val in READ_PRIORITY_MODES
                    ):
                        _rp_map[_vin] = _val
                    else:
                        _rp_map.pop(_vin, None)  # auto/blank → back to the default
                user_input[CONF_READ_PRIORITY] = _rp_map
            # Local OBD source (DrivePulse). Both switches are popped before any
            # branch below can return, so neither is ever stored as an option,
            # whatever else was ticked in the same submit. Removing the links
            # is applied right here for the same reason: a sub-flow further
            # down returns early, and the request must not be lost with it.
            _link_obd = bool(user_input.pop("link_obd_source", False))
            # #968 — companion pairing action switch: popped here so it is never
            # stored as an option, whatever else the same submit carried.
            _do_companion_pair = bool(user_input.pop("companion_pair", False))
            # Spritmonitor.de setup switch: popped here, before any branch can
            # return, so it is never stored as an option.
            _setup_spritmonitor = bool(user_input.pop("spritmonitor_setup", False))
            if user_input.pop("remove_obd_source", False) and (
                CONF_DRIVEPULSE_LINKS in self._config_entry.data
            ):
                _obd_data = {**self._config_entry.data}
                _obd_data.pop(CONF_DRIVEPULSE_LINKS, None)
                self.hass.config_entries.async_update_entry(
                    self._config_entry, data=_obd_data,
                )
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(
                        self._config_entry.entry_id
                    )
                )
            # #2138 — switch this entry in place to the volkswagen.de-only mode.
            # Popped unconditionally so the switch is never stored as an option;
            # only honoured while the entry still qualifies (the form shows it
            # on that condition alone, this guards a stale submit).
            if user_input.pop(CONF_SWITCH_VWDE_ONLY, False) and (
                self._vwde_only_switch_cookies()
            ):
                self._ovo_pending_options = dict(user_input)
                return await self.async_step_switch_vwde_only()
            # b1/C1 — if the user ticked "add vw.de read channel", branch into
            # the login sub-flow; the remaining options are saved when it
            # completes. Default-False so untouched submits behave exactly as
            # before (the flag is popped so it's never stored as an option).
            if user_input.pop(CONF_SUPPLEMENTARY_AUTHPROXY, False):
                self._ovw_pending_options = dict(user_input)
                return await self.async_step_add_vwde()
            # VW EU Two-Way (650d46ca): opt-in two-way commands + modern BFF reads
            # via a headless device-grant login. Ticking it routes to the login
            # sub-flow; the remaining options are saved when it completes.
            # Volkswagen-gated on submit; default False = no change.
            if user_input.pop(CONF_VWEU_DEVICE_GRANT, False):
                self._vweu_pending_options = dict(user_input)
                return await self.async_step_add_vweu_twoway()
            # b8/C1 — add the EU Data Act portal as a supplementary read channel
            # (email/pw, no OTP) to fill the reads a command primary (MBB) lacks.
            if user_input.pop(CONF_SUPPLEMENTARY_EU_PORTAL, False):
                self._oportal_pending_options = dict(user_input)
                return await self.async_step_add_portal()
            # v2.19.0 — add Tibber as a supplementary read channel (OAuth2 auth-
            # code+PKCE). Branches into the two-step client-id → authorize sub-
            # flow; the remaining options are saved when it completes.
            if user_input.pop(CONF_SUPPLEMENTARY_TIBBER, False):
                self._otib_pending_options = dict(user_input)
                return await self.async_step_add_tibber()
            # Spritmonitor.de charging log: token, then which car files its
            # charges in which Spritmonitor vehicle. Saved when the steps finish.
            if _setup_spritmonitor and self._spritmonitor_possible():
                self._osm_pending_options = dict(user_input)
                return await self.async_step_spritmonitor()
            # #968 — pair the companion phone with the add-on from HA. The pairing
            # code/address are collected in the sub-step and never stored.
            if _do_companion_pair and self._companion_addon_entry():
                self._ocp_pending_options = dict(user_input)
                return await self.async_step_companion_pair()
            # b11 — OFF-switch for the supplementary channels. Without this a
            # channel could only ever be ADDED (the toggles above route on True),
            # so a stuck/dead/redundant supplementary kept failing every restart
            # with no way to remove it. Ticking a remove-toggle clears it from
            # entry.data + reloads. Shown in the schema only when it's active.
            # VW EU Two-Way rollback: clear the flag + all stored creds/tokens
            # and reload; the coordinator then reverts to the normal auth chain.
            if user_input.pop("remove_vweu_twoway", False):
                new_data = {**self._config_entry.data}
                for _vk in (
                    CONF_VWEU_DEVICE_GRANT, CONF_VWEU_TWOWAY_TOKENS,
                    CONF_VWEU_TWOWAY_EMAIL, CONF_VWEU_TWOWAY_PASSWORD,
                    CONF_VWEU_TWOWAY_COOKIES,
                ):
                    new_data.pop(_vk, None)
                # v4.0.0 — if enabling two-way auto-carried the EU Data Act
                # portal over as a supplementary gap-filler, remove THAT here so
                # reverting to EU-DA-primary doesn't leave EU-DA armed twice
                # (primary + redundant supplementary). Only the auto-carried one
                # (marker) is touched — a user's own supplementary stays.
                if new_data.pop(CONF_VWEU_TWOWAY_ADDED_EU_PORTAL, False):
                    new_data.pop(CONF_SUPPLEMENTARY_EU_PORTAL, None)
                    new_data.pop(CONF_SUPPLEMENTARY_EU_PORTAL_USERNAME, None)
                    new_data.pop(CONF_SUPPLEMENTARY_EU_PORTAL_PASSWORD, None)
                self.hass.config_entries.async_update_entry(
                    self._config_entry, data=new_data,
                )
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(self._config_entry.entry_id)
                )
                return self.async_create_entry(title="", data=dict(user_input))
            remove_web = user_input.pop("remove_supplementary_authproxy", False)
            remove_portal = user_input.pop("remove_supplementary_eu_portal", False)
            remove_tibber = user_input.pop("remove_supplementary_tibber", False)
            if remove_web or remove_portal or remove_tibber:
                new_data = {**self._config_entry.data}
                if remove_web:
                    new_data.pop(CONF_SUPPLEMENTARY_AUTHPROXY, None)
                    new_data.pop(CONF_SUPPLEMENTARY_AUTHPROXY_COOKIES, None)
                if remove_portal:
                    new_data.pop(CONF_SUPPLEMENTARY_EU_PORTAL, None)
                    new_data.pop(CONF_SUPPLEMENTARY_EU_PORTAL_USERNAME, None)
                    new_data.pop(CONF_SUPPLEMENTARY_EU_PORTAL_PASSWORD, None)
                if remove_tibber:
                    new_data.pop(CONF_SUPPLEMENTARY_TIBBER, None)
                    new_data.pop(CONF_SUPPLEMENTARY_TIBBER_TOKENS, None)
                self.hass.config_entries.async_update_entry(
                    self._config_entry, data=new_data,
                )
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(
                        self._config_entry.entry_id
                    )
                )
                if not _link_obd:
                    return self.async_create_entry(title="", data=user_input)
            # Local OBD source: link a car to a device. Last, after every
            # remove switch above has been popped and applied, so the options
            # that wait for this step to finish carry no switch along.
            if _link_obd:
                self._oobd_pending_options = dict(user_input)
                return await self.async_step_link_obd_source()
            return self.async_create_entry(title="", data=user_input)

        current_data = self._config_entry.data
        current_options = self._config_entry.options
        schema: dict[Any, Any] = {
                vol.Optional(
                    CONF_SCAN_INTERVAL,
                    default=current_options.get(
                        CONF_SCAN_INTERVAL,
                        current_data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                    ),
                ): _INTERVAL_SELECTOR,
                # #2877 (@realResi) — suggested_value, not default: a default is
                # re-applied on an empty submit, so a stored S-PIN could never be
                # cleared from the options. suggested_value only pre-fills; a
                # cleared field then persists as "" and the options->data fold
                # overrides the stored value (same trap as the per-VIN field).
                vol.Optional(
                    CONF_SPIN,
                    description={"suggested_value": current_options.get(
                        CONF_SPIN, current_data.get(CONF_SPIN, "")
                    )},
                ): _SPIN_SELECTOR,
                # Optional nameplate NET battery capacity (kWh) for the
                # State-of-Health sensor. 0 = off (no SoH). VW ships no SoH field,
                # so the user supplies the nameplate and we compute
                # current-max / nominal.
                vol.Optional(
                    CONF_BATTERY_NOMINAL_KWH,
                    default=current_options.get(
                        CONF_BATTERY_NOMINAL_KWH,
                        current_data.get(CONF_BATTERY_NOMINAL_KWH, 0),
                    ),
                ): _KWH_SELECTOR,
                # Optional fuel-tank capacity (litres) so a litres-only source
                # (acpp plug&play) can show a fuel-level %. 0 = off (litres only).
                vol.Optional(
                    CONF_FUEL_TANK_CAPACITY,
                    default=current_options.get(
                        CONF_FUEL_TANK_CAPACITY,
                        current_data.get(CONF_FUEL_TANK_CAPACITY, 0),
                    ),
                ): _LITERS_SELECTOR,
                # #2209 - hours of capture age before "Data stale" and the portal
                # health state "Stale" switch on (default 24 since #1917; 8 x interval on top).
                vol.Optional(
                    CONF_STALE_THRESHOLD_HOURS,
                    default=current_options.get(
                        CONF_STALE_THRESHOLD_HOURS,
                        current_data.get(
                            CONF_STALE_THRESHOLD_HOURS, DEFAULT_STALE_THRESHOLD_HOURS
                        ),
                    ),
                ): _STALE_HOURS_SELECTOR,
                # #2756 (@TheCableGuy99) - seconds to poll a just-accepted
                # lock/unlock/climate/charge command for confirmation before it is
                # reported unconfirmed (default 30 s; a slow-waking Audi S6 needed
                # 70-80 s). The command still returns the instant it confirms or is
                # rejected - raising this only lengthens the wait for a silent car.
                vol.Optional(
                    CONF_CONFIRM_TIMEOUT_S,
                    default=current_options.get(
                        CONF_CONFIRM_TIMEOUT_S,
                        current_data.get(
                            CONF_CONFIRM_TIMEOUT_S, DEFAULT_CONFIRM_TIMEOUT_S
                        ),
                    ),
                ): _CONFIRM_TIMEOUT_SELECTOR,
                vol.Optional(
                    CONF_ENABLE_REVERSE_GEOCODING,
                    default=current_options.get(
                        CONF_ENABLE_REVERSE_GEOCODING,
                        current_data.get(CONF_ENABLE_REVERSE_GEOCODING, False),
                    ),
                ): _BOOL_SELECTOR,
                # v1.12.0 (#63) — Read-only Mode toggle. When True, the
                # next reload will skip lock/switch/button(non-refresh)/
                # climate/number entities. Sensors + binary_sensors stay.
                vol.Optional(
                    CONF_READ_ONLY,
                    default=current_options.get(
                        CONF_READ_ONLY,
                        current_data.get(CONF_READ_ONLY, False),
                    ),
                ): _BOOL_SELECTOR,
                # #923 — opt-in test cohort. When ticked, the integration may run
                # experimental reads/probes (e.g. the vw.de parkingposition GPS
                # lever) and surface a dismissible Repair asking the user to share
                # aggressively-redacted diagnostics so a capability can be
                # confirmed for their model. Persistent bool, default OFF; read
                # via entry.data (options are folded into data by the listener).
                vol.Optional(
                    CONF_TEST_COHORT,
                    default=current_options.get(
                        CONF_TEST_COHORT,
                        current_data.get(CONF_TEST_COHORT, False),
                    ),
                ): _BOOL_SELECTOR,
                # v4.7.11 (#465/#632/#966) — opt-in: when the Volkswagen.de read
                # channel's silent session resume dies, re-login once with the
                # stored password instead of asking the user to re-add the channel.
                # Cooldown-bounded so it can trigger at most one VW email code
                # every ~15 min; an actual code still needs the interactive re-add
                # (OTP is never auto-answered). Default OFF; only meaningful on a
                # vw.de channel, harmless elsewhere.
                vol.Optional(
                    CONF_VWDE_CRED_RELOGIN,
                    default=current_options.get(
                        CONF_VWDE_CRED_RELOGIN,
                        current_data.get(CONF_VWDE_CRED_RELOGIN, False),
                    ),
                ): _BOOL_SELECTOR,
                # P1-5 — opt-in diagnostic archive of raw EU Data Act dataset
                # ZIPs. Default OFF: raw datasets carry GPS + VIN + telemetry, so
                # keeping the last few on disk is a privacy trade the user makes
                # knowingly. Only meaningful on the EU Data Act portal channel;
                # harmless toggle on other channels (nothing writes it).
                vol.Optional(
                    CONF_KEEP_RAW_DATASETS,
                    default=current_options.get(
                        CONF_KEEP_RAW_DATASETS,
                        current_data.get(CONF_KEEP_RAW_DATASETS, False),
                    ),
                ): _BOOL_SELECTOR,
                # #2293 - opt-in local copies of the car pictures under
                # /config/www/vehicles (served at /local/ without login).
                # Default OFF; read via entry.data at setup, so a change takes
                # effect when the entry reloads.
                vol.Optional(
                    CONF_CACHE_RENDER_IMAGES,
                    default=current_options.get(
                        CONF_CACHE_RENDER_IMAGES,
                        current_data.get(CONF_CACHE_RENDER_IMAGES, False),
                    ),
                ): _BOOL_SELECTOR,
                # #2303 - signed notices from the project as Repairs cards.
                # Default ON; off on any entry switches them off for all
                # entries (one feed per Home Assistant). Applied at once, no
                # reload needed: notices.py follows Home Assistant's config
                # entry change signal.
                vol.Optional(
                    CONF_SHOW_MAINTAINER_NOTICES,
                    default=current_options.get(
                        CONF_SHOW_MAINTAINER_NOTICES,
                        current_data.get(CONF_SHOW_MAINTAINER_NOTICES, True),
                    ),
                ): _BOOL_SELECTOR,
                # v1.14.0 (#29 + #51 Facelift) — PPE/PPC Climate body.
                # Audi-only effect; harmless toggle on other brands.
                # Forces ``climatisationMode: comfort`` body shape and
                # omits ``targetTemperature*`` for Audi Q6/A6 e-tron,
                # RS e-tron GT Facelift, A3 2024+ PHEV. Auto-detection
                # is too unreliable to default-on; user opts in.
                vol.Optional(
                    CONF_FORCE_PPE_CLIMATE,
                    default=current_options.get(
                        CONF_FORCE_PPE_CLIMATE,
                        current_data.get(CONF_FORCE_PPE_CLIMATE, False),
                    ),
                ): _BOOL_SELECTOR,
                # v1.18.0 (#57 Push Bundle, foundation phase) — opt-in
                # toggle for Skoda mysmob MQTT push updates. Default
                # False because deps (aiomqtt + firebase-messaging) are
                # lazy-imported (not in manifest yet) and live activation
                # is pending community-tester validation. Other brands
                # ignore this option for now (CUPRA/SEAT FCM will land
                # in v1.19.0).
                vol.Optional(
                    CONF_ENABLE_PUSH_MQTT,
                    default=current_options.get(
                        CONF_ENABLE_PUSH_MQTT,
                        current_data.get(CONF_ENABLE_PUSH_MQTT, False),
                    ),
                ): _BOOL_SELECTOR,
                # v1.19.0 (#57 Push Bundle, foundation phase) — opt-in
                # toggle for CUPRA/SEAT OLA Firebase Cloud Messaging
                # push updates. Default False; same lazy-import +
                # foundation pattern as v1.18.0 Skoda MQTT toggle. Only
                # meaningful for brand in {cupra, seat}.
                vol.Optional(
                    CONF_ENABLE_PUSH_FCM,
                    default=current_options.get(
                        CONF_ENABLE_PUSH_FCM,
                        current_data.get(CONF_ENABLE_PUSH_FCM, False),
                    ),
                ): _BOOL_SELECTOR,
                # v1.23.0 (#57 Push Bundle, foundation phase, Audi/VW
                # track) — opt-in toggle for Audi/VW Cariad-BFF FCM
                # push updates. Default False; same lazy-import +
                # foundation pattern as v1.18.0 + v1.19.0. Only
                # meaningful for brand in {audi, volkswagen}.
                # User-suggested 2026-05-07 (myAudi App push → HA).
                vol.Optional(
                    CONF_ENABLE_PUSH_AUDI_VW,
                    default=current_options.get(
                        CONF_ENABLE_PUSH_AUDI_VW,
                        current_data.get(CONF_ENABLE_PUSH_AUDI_VW, False),
                    ),
                ): _BOOL_SELECTOR,
                # v2.10.4 - OAuth client_id override. Power-user escape
                # hatch for when the community spots a fresh client_id
                # in a new APK before our daily atlas builder catches
                # it. Pasted value is prepended to the resolver chain
                # so it gets tried first; the existing fallbacks stay
                # in place. Empty string = no override. Format must
                # match "UUID@apps_vw-dilab_com" or the resolver
                # silently drops it.
                vol.Optional(
                    CONF_CLIENT_ID_OVERRIDE,
                    default=current_options.get(
                        CONF_CLIENT_ID_OVERRIDE,
                        current_data.get(CONF_CLIENT_ID_OVERRIDE, ""),
                    ),
                ): str,
                # v2.10.5 - EU Data Act portal Custom Data Request
                # auto-kickoff. Only meaningful when the integration
                # is operating in read-only data_act_portal mode (live
                # BFF strategies exhausted). When True, the coordinator
                # checks at startup whether an active 15-min Custom
                # Request exists for each VIN and creates one when
                # none does — without it a VW EU car shows NO data.
                # DEFAULT ON, matching the runtime default in
                # coordinator._ensure_data_act_custom_request_kickoff
                # (v2.17.1). It MUST stay True here: rendering the toggle
                # default-False meant a user who merely opened + saved
                # Configure (e.g. to set the S-PIN) silently persisted
                # auto_kickoff=False and killed their own portal feed.
                vol.Optional(
                    CONF_EU_DATA_ACT_AUTO_KICKOFF,
                    default=current_options.get(
                        CONF_EU_DATA_ACT_AUTO_KICKOFF,
                        current_data.get(
                            CONF_EU_DATA_ACT_AUTO_KICKOFF, True,
                        ),
                    ),
                ): _BOOL_SELECTOR,
                # b3 — hide entities without data (default on) so the device
                # isn't flooded with "unknown" sensors; an entity still appears
                # the moment its value arrives. Off = show every entity.
                vol.Optional(
                    CONF_HIDE_EMPTY_ENTITIES,
                    default=current_options.get(
                        CONF_HIDE_EMPTY_ENTITIES,
                        current_data.get(CONF_HIDE_EMPTY_ENTITIES, True),
                    ),
                ): _BOOL_SELECTOR,
                # v2.15.5 — ABRP (A Better Routeplanner) live telemetry push.
                # Three opt-in fields, all default-dormant. The api_key is a
                # DEVELOPER key you register with iternio (we don't ship one —
                # hardcoding a key we don't own would be impersonation). The
                # token is the per-vehicle "Generic" token from the ABRP app
                # (Settings → car → Live Data). With the enable switch off, or
                # either field blank, the sender makes zero outbound calls.
                vol.Optional(
                    CONF_ABRP_ENABLE,
                    default=current_options.get(
                        CONF_ABRP_ENABLE,
                        current_data.get(CONF_ABRP_ENABLE, False),
                    ),
                ): _BOOL_SELECTOR,
                vol.Optional(
                    CONF_ABRP_API_KEY,
                    default=current_options.get(
                        CONF_ABRP_API_KEY,
                        current_data.get(CONF_ABRP_API_KEY, ""),
                    ),
                ): _PASSWORD_SELECTOR,
                vol.Optional(
                    CONF_ABRP_USER_TOKEN,
                    default=current_options.get(
                        CONF_ABRP_USER_TOKEN,
                        current_data.get(CONF_ABRP_USER_TOKEN, ""),
                    ) if isinstance(
                        current_options.get(
                            CONF_ABRP_USER_TOKEN,
                            current_data.get(CONF_ABRP_USER_TOKEN, ""),
                        ),
                        str,
                    ) else "",
                ): _PASSWORD_SELECTOR,
                # b1/C1 — opt-in: add (or refresh) a supplementary read-only
                # volkswagen.de channel that the coordinator merges onto this
                # entry's primary data (VIN/odometer/service/master). Ticking it
                # routes to the vw.de login; default False = no change. Brand-
                # gated to volkswagen on submit.
                vol.Optional(
                    CONF_SUPPLEMENTARY_AUTHPROXY,
                    default=False,
                ): _BOOL_SELECTOR,
                # b8/C1 — opt-in: add the EU Data Act portal as a supplementary
                # read channel (email/pw, no OTP) to fill the reads a command
                # primary (MBB) can't. Default False = no change.
                vol.Optional(
                    CONF_SUPPLEMENTARY_EU_PORTAL,
                    default=False,
                ): _BOOL_SELECTOR,
                # v2.19.0 — opt-in: add Tibber (OAuth2) as a supplementary
                # read-only EV source, merged onto the primary as the LOWEST-
                # trust gap-fill. Ticking it routes to the Tibber OAuth sub-flow;
                # default False = no change.
                vol.Optional(
                    CONF_SUPPLEMENTARY_TIBBER,
                    default=False,
                ): _BOOL_SELECTOR,
        }
        # b11 — only surface a remove-toggle for a channel that's actually
        # active, so a stuck/redundant supplementary can be turned off (and the
        # form stays uncluttered for everyone else).
        if current_data.get(CONF_SUPPLEMENTARY_AUTHPROXY):
            schema[vol.Optional(
                "remove_supplementary_authproxy", default=False,
            )] = _BOOL_SELECTOR
        if current_data.get(CONF_SUPPLEMENTARY_EU_PORTAL):
            schema[vol.Optional(
                "remove_supplementary_eu_portal", default=False,
            )] = _BOOL_SELECTOR
        if current_data.get(CONF_SUPPLEMENTARY_TIBBER):
            schema[vol.Optional(
                "remove_supplementary_tibber", default=False,
            )] = _BOOL_SELECTOR
        # #2138 — one-way switch to the volkswagen.de-only mode, offered only
        # when this Volkswagen entry already reads volkswagen.de as an extra
        # channel with saved session cookies.
        if self._vwde_only_switch_cookies():
            schema[vol.Optional(CONF_SWITCH_VWDE_ONLY, default=False)] = _BOOL_SELECTOR
        # Local OBD source: the link switch is offered once there is something
        # to link (a DrivePulse device and a car of this entry), because the
        # step behind it could not be completed otherwise. The remove switch
        # shows only while a link map exists.
        if self._obd_link_possible():
            schema[vol.Optional("link_obd_source", default=False)] = _BOOL_SELECTOR
        # Spritmonitor.de charging log: only for the brands whose backend
        # reports finished charging sessions with their energy.
        if self._spritmonitor_possible():
            schema[vol.Optional("spritmonitor_setup", default=False)] = _BOOL_SELECTOR
        # #968 — pairing action, only for an add-on companion entry.
        if self._companion_addon_entry():
            schema[vol.Optional("companion_pair", default=False)] = _BOOL_SELECTOR
        if current_data.get(CONF_DRIVEPULSE_LINKS):
            schema[vol.Optional(
                "remove_obd_source", default=False,
            )] = _BOOL_SELECTOR
        # VW EU Two-Way (650d46ca): Volkswagen-only. Show the add-toggle for a VW
        # entry that has not armed it, and a remove-toggle once armed (so it can
        # be rolled back without deleting the integration). The add-toggle is
        # hidden while VWEU_TWOWAY_DISABLED — VW disabled the 650d46ca device_code
        # grant on 2026-08-18 (device_authorization → 403 unauthorized_client), so
        # a fresh channel can't mint. All the flow code is preserved; flipping
        # VWEU_TWOWAY_DISABLED back to False re-offers the toggle unchanged.
        if current_data.get(CONF_BRAND) == "volkswagen":
            from .cariad.auth._device_grant import (  # noqa: PLC0415
                VWEU_TWOWAY_DISABLED,
            )
            if current_data.get(CONF_VWEU_DEVICE_GRANT):
                schema[vol.Optional(
                    "remove_vweu_twoway", default=False,
                )] = _BOOL_SELECTOR
            elif not VWEU_TWOWAY_DISABLED:
                schema[vol.Optional(
                    CONF_VWEU_DEVICE_GRANT, default=False,
                )] = _BOOL_SELECTOR
        # Škoda official public API — opt-in key. A Škoda entry may add an API key
        # it minted in the MyŠkoda app (Settings → Smart Home → API Keys, v8.16+);
        # the official API is then read live on every cycle and merged into the
        # existing sensors as a live source (and also serves as the hard-failure
        # failover). This single field is the FALLBACK applied to any car without
        # its own per-VIN key below. Pre-filled so re-opening options never blanks it.
        if current_data.get(CONF_BRAND) == "skoda":
            from .const import (  # noqa: PLC0415
                CONF_SKODA_OFFICIAL_API_KEY,
                CONF_SKODA_OFFICIAL_KEYS,
                CONF_SKODA_OFFICIAL_MODE,
                SKODA_OFFICIAL_MODE_DEFAULT,
                SKODA_OFFICIAL_MODES,
            )
            # #1286 (n3roGit) — pick how the official manufacturer API interacts
            # with the primary "mysmob" channel (auto-merge / prefer-official /
            # failover / official-only / mysmob-only). Options-then-data default so
            # the options-trap (listener folds options into data) can't blank it.
            schema[vol.Optional(
                CONF_SKODA_OFFICIAL_MODE,
                default=str(current_options.get(
                    CONF_SKODA_OFFICIAL_MODE,
                    current_data.get(
                        CONF_SKODA_OFFICIAL_MODE, SKODA_OFFICIAL_MODE_DEFAULT
                    ),
                )),
            )] = SelectSelector(SelectSelectorConfig(
                options=list(SKODA_OFFICIAL_MODES),
                mode=SelectSelectorMode.DROPDOWN,
                translation_key=CONF_SKODA_OFFICIAL_MODE,
            ))
            _bound_key = self._single_skoda_bound_key(current_options.get(
                CONF_SKODA_OFFICIAL_KEYS, current_data.get(CONF_SKODA_OFFICIAL_KEYS)
            ))
            _displayed_key = _bound_key[1] if _bound_key else current_options.get(
                CONF_SKODA_OFFICIAL_API_KEY, current_data.get(CONF_SKODA_OFFICIAL_API_KEY, "")
            )
            schema[vol.Optional(
                CONF_SKODA_OFFICIAL_API_KEY, default=str(_displayed_key),
            )] = _PASSWORD_SELECTOR
            # #1286 (n3roGit) — a switch to clear the stored official API key(s): the
            # manual key AND the auto-enrolled per-VIN map. Until now an auto-enrolled
            # key could not be removed from the UI. Shown only when a key is actually
            # stored. Ticking it + submitting wipes them here (a native login then
            # auto-mints a fresh one on the next update). Default off.
            _has_official = bool(
                current_options.get(
                    CONF_SKODA_OFFICIAL_API_KEY,
                    current_data.get(CONF_SKODA_OFFICIAL_API_KEY, ""),
                )
            ) or bool(
                current_options.get(
                    CONF_SKODA_OFFICIAL_KEYS,
                    current_data.get(CONF_SKODA_OFFICIAL_KEYS),
                )
            )
            if _has_official:
                schema[vol.Optional(
                    "clear_skoda_official_key", default=False,
                )] = _BOOL_SELECTOR
        # #2837 (#1766/#2835) — opt-in for the EU-DP MBB S-PIN command path.
        # Shown only when the MBB command channel is armed (the EU-DP-portal-
        # primary case the #1766 gate holds back). A car on the EU-DP host
        # (``mal-3a``) keeps its S-PIN commands refused until the owner lists its
        # VIN here — a wrong S-PIN on that host can lock the vehicle PIN, so this
        # is experimental and strictly per-car and opt-in. No-S-PIN commands
        # (e.g. aux-heating stop) are never gated and ignore this. Options-then-
        # data so a saved value survives the options→data fold; persists as a
        # plain field (no transient fold), the coordinator normalizes it.
        if bool(
            current_options.get(
                CONF_MBB_COMMAND_CHANNEL,
                current_data.get(CONF_MBB_COMMAND_CHANNEL, False),
            )
        ):
            _cur_optin = current_options.get(
                CONF_MBB_EUDP_COMMAND_OPTIN_VINS,
                current_data.get(CONF_MBB_EUDP_COMMAND_OPTIN_VINS, ""),
            )
            if isinstance(_cur_optin, (list, tuple, set)):
                _cur_optin = " ".join(str(v) for v in _cur_optin)
            schema[vol.Optional(
                CONF_MBB_EUDP_COMMAND_OPTIN_VINS,
                default=str(_cur_optin or ""),
            )] = TextSelector(TextSelectorConfig())
        # v2.17.5 (#759) — one optional S-PIN field per known VIN, shown only
        # when the account has more than one vehicle (each may carry its own
        # S-PIN). Empty leaves that vehicle on the shared CONF_SPIN above; values
        # are folded into CONF_SPIN_BY_VIN on submit.
        _coord = getattr(self._config_entry, "runtime_data", None)
        _vehicles = getattr(_coord, "vehicles", None)
        # v2.18.0 — options THEN data, like every other field above. The update
        # listener folds options into entry.data and blanks entry.options, so an
        # options-only read showed these fields blank even after they were set,
        # and submitting the form then wrote the blanks back over the saved map.
        _cur_by_vin = current_options.get(
            CONF_SPIN_BY_VIN, current_data.get(CONF_SPIN_BY_VIN)
        )
        if not isinstance(_cur_by_vin, dict):
            _cur_by_vin = {}
        self._spin_by_vin_shown: list[str] = []
        if isinstance(_vehicles, dict) and len(_vehicles) > 1:
            self._spin_by_vin_shown = [str(_v) for _v in _vehicles]
            for _vin in _vehicles:
                schema[vol.Optional(
                    # #2877 — suggested_value, not default, so a cleared per-VIN
                    # field stays cleared; the submit turns the resulting missing
                    # key into "" for these shown VINs (see _spin_by_vin_shown).
                    f"{CONF_SPIN_BY_VIN}_{_vin}",
                    description={"suggested_value": str(_cur_by_vin.get(_vin, ""))},
                )] = _SPIN_SELECTOR
        # Škoda official public-API keys are VIN-bound (one key per car, minted in
        # the MyŠkoda app, max 5/VIN). A multi-car Škoda account therefore gets one
        # optional key field PER VIN, in addition to the single fallback field
        # above. Pre-filled from the stored map so a re-save never wipes a saved or
        # auto-enrolled key (options-trap safe); folded into CONF_SKODA_OFFICIAL_KEYS
        # on submit. Only shown when the account has more than one vehicle — a
        # single-car user just uses the one field above.
        if (
            current_data.get(CONF_BRAND) == "skoda"
            and isinstance(_vehicles, dict)
            and len(_vehicles) > 1
        ):
            from .const import CONF_SKODA_OFFICIAL_KEYS  # noqa: PLC0415
            _off_map = current_options.get(
                CONF_SKODA_OFFICIAL_KEYS,
                current_data.get(CONF_SKODA_OFFICIAL_KEYS),
            )
            if not isinstance(_off_map, dict):
                _off_map = {}
            for _vin in _vehicles:
                _rec = _off_map.get(_vin) or _off_map.get(str(_vin).upper()) or {}
                _cur_key = _rec.get("key", "") if isinstance(_rec, dict) else ""
                schema[vol.Optional(
                    f"{CONF_SKODA_OFFICIAL_KEYS}_{_vin}",
                    default=str(_cur_key),
                )] = _PASSWORD_SELECTOR
        # #1357 (Ra72xx) — per-VIN read-source priority. When a car reads over BOTH
        # the EU Data Act portal and the live vw.de channel, the portal (batch) feed
        # wins every shared field by default; this lets the user flip that PER car so
        # the live vw.de channel wins the fields it carries and EU-DA fills the rest.
        # Shown only when a vw.de channel is configured (else the reorder is a no-op).
        # Options-then-data default (options-trap safe); folded into CONF_READ_PRIORITY
        # on submit. "auto" for a VIN removes its entry (back to the default).
        _has_vwde = bool(
            current_data.get(CONF_SUPPLEMENTARY_AUTHPROXY)
            or current_data.get(CONF_WEBSITE_AUTHPROXY)
        )
        if _has_vwde and isinstance(_vehicles, dict) and _vehicles:
            from .const import (  # noqa: PLC0415
                CONF_READ_PRIORITY,
                READ_PRIORITY_DEFAULT,
                READ_PRIORITY_MODES,
            )
            _rp_map = current_options.get(
                CONF_READ_PRIORITY, current_data.get(CONF_READ_PRIORITY)
            )
            if not isinstance(_rp_map, dict):
                _rp_map = {}
            for _vin in _vehicles:
                _cur_rp = str(
                    _rp_map.get(_vin) or _rp_map.get(str(_vin).upper())
                    or READ_PRIORITY_DEFAULT
                )
                if _cur_rp not in READ_PRIORITY_MODES:
                    _cur_rp = READ_PRIORITY_DEFAULT
                schema[vol.Optional(
                    f"{CONF_READ_PRIORITY}_{_vin}", default=_cur_rp,
                )] = SelectSelector(SelectSelectorConfig(
                    options=list(READ_PRIORITY_MODES),
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_READ_PRIORITY,
                ))
        # v2.26.0 — companion (ADB) advanced opt-ins, surfaced only for a
        # companion entry (both default OFF: each TAPS the phone, so a user opts
        # in only after confirming the flow on their own device).
        from .const import (  # noqa: PLC0415
            CONF_COMPANION_ALLOW_LOCK,
            CONF_COMPANION_CLOSE_APP,
            CONF_COMPANION_WAKE_SLEEP,
            CONF_STRATEGY,
            STRATEGY_COMPANION_ADB,
        )
        if current_data.get(CONF_STRATEGY) == STRATEGY_COMPANION_ADB:
            schema[vol.Optional(
                CONF_COMPANION_WAKE_SLEEP,
                default=current_options.get(
                    CONF_COMPANION_WAKE_SLEEP,
                    current_data.get(CONF_COMPANION_WAKE_SLEEP, False),
                ),
            )] = _BOOL_SELECTOR
            # v4.9.0 (#1552) — force-stop the car app after each read so the next
            # poll relaunches it fresh. OFF by default (a cold relaunch is slower).
            schema[vol.Optional(
                CONF_COMPANION_CLOSE_APP,
                default=current_options.get(
                    CONF_COMPANION_CLOSE_APP,
                    current_data.get(CONF_COMPANION_CLOSE_APP, False),
                ),
            )] = _BOOL_SELECTOR
            if current_data.get(CONF_BRAND) == "volkswagen":
                schema[vol.Optional(
                    CONF_COMPANION_ALLOW_LOCK,
                    default=current_options.get(
                        CONF_COMPANION_ALLOW_LOCK,
                        current_data.get(CONF_COMPANION_ALLOW_LOCK, False),
                    ),
                )] = _BOOL_SELECTOR
            # The companion nav reads (charge detail, Vehicle Health, climate,
            # parking position, ...) are switches on the settings device, so
            # they apply without a reload.
        # b17 — opt-in: auto-create monthly ``utility_meter`` helpers wired to
        # our TOTAL_INCREASING sensors (charged energy kWh, odometer km), so a
        # user gets monthly counters without hand-building them. Surfaced ONLY
        # when at least one such source sensor is actually registered for this
        # account's cars — a non-EV with no odometer sensor yet has nothing to
        # wrap, so it never sees the toggle (keeps the form uncluttered and the
        # option honest). These are persistent config-entry helpers the user
        # must remove themselves, so it stays OFF by default; the coordinator
        # provisions once, post-first-poll, only while the flag is on. Options-
        # then-data default so the options-trap (listener folds options into
        # data) can't silently blank it.
        from .const import CONF_AUTO_UTILITY_METERS  # noqa: PLC0415
        from .utility_meter import any_source_sensor_present  # noqa: PLC0415
        _um_vins = list(_vehicles) if isinstance(_vehicles, dict) else []
        from .const import is_companion_entry_data  # noqa: PLC0415
        if _um_vins and any_source_sensor_present(
            self.hass, _um_vins,
            companion=is_companion_entry_data(self._config_entry.data),
        ):
            schema[vol.Optional(
                CONF_AUTO_UTILITY_METERS,
                default=current_options.get(
                    CONF_AUTO_UTILITY_METERS,
                    current_data.get(CONF_AUTO_UTILITY_METERS, False),
                ),
            )] = _BOOL_SELECTOR
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema),
            errors=errors,
        )

    # ── #2138: switch an existing entry to the volkswagen.de-only mode ─────

    def _vwde_only_switch_cookies(self) -> list[dict[str, Any]]:
        """Saved vw.de session cookies when this entry may switch, else ``[]``.

        Eligible: a Volkswagen entry that is not already volkswagen.de-only, is
        not a companion entry, has the supplementary vw.de channel on, and holds
        its saved cookies. Options first, then data (the options-trap: the update
        listener folds options into data and blanks them).
        """
        from .const import is_companion_entry_data  # noqa: PLC0415

        data = self._config_entry.data
        options = self._config_entry.options or {}

        def _get(key: str) -> Any:
            return options.get(key, data.get(key))

        if (
            _get(CONF_BRAND) != "volkswagen"
            or _get(CONF_WEBSITE_AUTHPROXY)
            or is_companion_entry_data(data)
            or not _get(CONF_SUPPLEMENTARY_AUTHPROXY)
        ):
            return []
        cookies = _get(CONF_SUPPLEMENTARY_AUTHPROXY_COOKIES)
        return list(cookies) if isinstance(cookies, list) and cookies else []

    async def async_step_switch_vwde_only(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Confirm, then rewrite the entry into the volkswagen.de-only shape."""
        from .const import (  # noqa: PLC0415
            CONF_VWEU_DEVICE_GRANT,
            CONF_VWEU_TWOWAY_ADDED_EU_PORTAL,
            CONF_VWEU_TWOWAY_COOKIES,
            CONF_VWEU_TWOWAY_EMAIL,
            CONF_VWEU_TWOWAY_PASSWORD,
            CONF_VWEU_TWOWAY_STORE_PASSWORD,
            CONF_VWEU_TWOWAY_TOKENS,
        )

        cookies = self._vwde_only_switch_cookies()
        if not cookies:
            return self.async_abort(reason="vwde_only_switch_unavailable")
        if user_input is None:
            return self.async_show_form(
                step_id="switch_vwde_only", data_schema=vol.Schema({}),
            )
        data = self._config_entry.data
        options = self._config_entry.options or {}
        # Settings picked in the same submit (never the switches), over the
        # stored values, so scan interval and the other options carry over.
        pending = {
            k: v for k, v in self._ovo_pending_options.items()
            if not k.startswith("remove_")
        }
        merged = {**data, **options, **pending}
        new_data = {
            **merged,
            **VagConnectConfigFlow._build_website_entry_data(
                str(merged.get(CONF_USERNAME, "")), merged, cookies,
            ),
        }
        for _k in (
            CONF_SUPPLEMENTARY_AUTHPROXY,
            CONF_SUPPLEMENTARY_AUTHPROXY_COOKIES,
            CONF_SUPPLEMENTARY_EU_PORTAL,
            CONF_SUPPLEMENTARY_EU_PORTAL_USERNAME,
            CONF_SUPPLEMENTARY_EU_PORTAL_PASSWORD,
            CONF_VWEU_DEVICE_GRANT,
            CONF_VWEU_TWOWAY_ADDED_EU_PORTAL,
            CONF_VWEU_TWOWAY_COOKIES,
            CONF_VWEU_TWOWAY_EMAIL,
            CONF_VWEU_TWOWAY_PASSWORD,
            CONF_VWEU_TWOWAY_STORE_PASSWORD,
            CONF_VWEU_TWOWAY_TOKENS,
            "dag_initial_tokens",
        ):
            new_data.pop(_k, None)
        self.hass.config_entries.async_update_entry(
            self._config_entry, data=new_data,
        )
        self.hass.async_create_task(
            self.hass.config_entries.async_reload(self._config_entry.entry_id)
        )
        return self.async_create_entry(title="", data={})

    # ── b8/C1: supplementary EU Data Act portal read-channel sub-flow ───────

    async def async_step_add_portal(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Collect EU Data Act portal credentials (email/pw, no OTP), validate
        with a test login, and store them as a supplementary read channel that
        the coordinator merges onto the primary (e.g. MBB) — filling SoC /
        charging / odometer / service that the primary can't read."""
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            try:
                await self._oportal_test_login(email, password)
            except ValueError as err:
                errors["base"] = _map_error(str(err))
            else:
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    data={
                        **self._config_entry.data,
                        CONF_SUPPLEMENTARY_EU_PORTAL: True,
                        CONF_SUPPLEMENTARY_EU_PORTAL_USERNAME: email,
                        CONF_SUPPLEMENTARY_EU_PORTAL_PASSWORD: password,
                    },
                )
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(
                        self._config_entry.entry_id
                    )
                )
                return self.async_create_entry(
                    title="", data=self._oportal_pending_options
                )

        return self.async_show_form(
            step_id="add_portal",
            data_schema=vol.Schema({
                vol.Required(CONF_USERNAME): _USERNAME_SELECTOR,
                vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
            }),
            errors=errors,
        )

    async def _oportal_test_login(self, email: str, password: str) -> None:
        """Validate the portal credentials with a throwaway login. Raises
        ValueError(code) on failure so _map_error renders a localised message."""
        import aiohttp  # noqa: PLC0415

        from .cariad.auth._eu_data_act import EUDataActConnector  # noqa: PLC0415
        from .cariad.exceptions import (  # noqa: PLC0415
            AuthenticationError,
            EmailTwoFactorRequiredError,
            MarketingConsentError,
            PortalInteractionRequiredError,
            RateLimitError,
            TermsAndConditionsError,
            TwoFactorRequiredError,
        )

        brand = str(self._config_entry.data.get(CONF_BRAND, "")) or "volkswagen"
        session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=True),
            cookie_jar=aiohttp.CookieJar(unsafe=True),
        )
        try:
            connector = EUDataActConnector(session, brand=brand)
            await connector.login(email, password)
        # v2.15.4 (#527) — the portal login can stop on a non-credential
        # step (T&C / consent / 2FA / onboarding / soft block). Map each to
        # its existing distinct code so valid-credential users are NOT told
        # to fix their password. Subclass order: Email-2FA before its 2FA
        # parent; the generic AuthenticationError catch-all stays LAST.
        except TermsAndConditionsError as err:
            raise ValueError("terms_and_conditions") from err
        except MarketingConsentError as err:
            raise ValueError("marketing_consent") from err
        except EmailTwoFactorRequiredError as err:
            raise ValueError("two_factor_required") from err
        except TwoFactorRequiredError as err:
            raise ValueError("two_factor_required") from err
        except RateLimitError as err:
            raise ValueError("too_many_requests") from err
        except PortalInteractionRequiredError as err:
            raise ValueError("portal_interaction_required") from err
        except AuthenticationError as err:
            raise ValueError("invalid_credentials") from err
        except Exception as err:  # noqa: BLE001
            raise ValueError("cannot_connect") from err
        finally:
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                pass

    # ── v2.19.0: supplementary Tibber Data-API read-channel sub-flow ────────

    async def async_step_add_tibber(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Step 1 of the Tibber OAuth2 (auth-code+PKCE) sub-flow: collect the
        user's own Data-API client (id + secret, created at
        data-api.tibber.com/clients/manage). We then build the authorize URL and
        move to the code-paste step. Read-only — Tibber has no vehicle commands.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            client_id = str(user_input.get("tibber_client_id", "")).strip()
            client_secret = str(
                user_input.get("tibber_client_secret", "")
            ).strip()
            if not client_id or not client_secret:
                errors["base"] = "invalid_credentials"
            else:
                import secrets  # noqa: PLC0415
                self._otib_client_id = client_id
                self._otib_client_secret = client_secret
                # RFC 7636: verifier is 43-128 unreserved chars (token_urlsafe
                # yields A-Za-z0-9-_, all valid); state guards against CSRF.
                self._otib_verifier = secrets.token_urlsafe(48)
                self._otib_state = secrets.token_urlsafe(16)
                return await self.async_step_tibber_authorize()
        return self.async_show_form(
            step_id="add_tibber",
            data_schema=vol.Schema({
                vol.Required("tibber_client_id"): _USERNAME_SELECTOR,
                vol.Required("tibber_client_secret"): _PASSWORD_SELECTOR,
            }),
            errors=errors,
            description_placeholders={
                "manage_url": "https://data-api.tibber.com/clients/manage",
                "redirect_uri": _TIBBER_REDIRECT_URI,
            },
        )

    async def async_step_tibber_authorize(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Step 2: the user opens the authorize URL, grants access, and pastes
        back the redirected URL (or the bare code). We exchange it for tokens
        (PKCE) and store them as the supplementary Tibber channel in entry.data.
        """
        errors: dict[str, str] = {}
        authorize_url = self._otib_authorize_url()
        if user_input is not None:
            try:
                code = self._otib_extract_code(
                    str(user_input.get("tibber_auth_response", "")).strip()
                )
                tokens = await self._otib_exchange_code(code)
            except ValueError as err:
                errors["base"] = _map_error(str(err))
            else:
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    data={
                        **self._config_entry.data,
                        CONF_SUPPLEMENTARY_TIBBER: True,
                        CONF_SUPPLEMENTARY_TIBBER_TOKENS: tokens,
                    },
                )
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(
                        self._config_entry.entry_id
                    )
                )
                return self.async_create_entry(
                    title="", data=self._otib_pending_options
                )
        return self.async_show_form(
            step_id="tibber_authorize",
            data_schema=vol.Schema({
                vol.Required("tibber_auth_response"): _USERNAME_SELECTOR,
            }),
            errors=errors,
            description_placeholders={"authorize_url": authorize_url},
        )

    def _otib_authorize_url(self) -> str:
        """Build the Tibber authorize URL with PKCE (S256) + CSRF state."""
        from urllib.parse import urlencode  # noqa: PLC0415
        from .cariad._tibber_source import (  # noqa: PLC0415
            TIBBER_AUTHORIZE_URL,
            TIBBER_SCOPES,
        )
        params = {
            "response_type": "code",
            "client_id": self._otib_client_id,
            "redirect_uri": _TIBBER_REDIRECT_URI,
            "scope": TIBBER_SCOPES,
            "state": self._otib_state,
            "code_challenge": _tibber_pkce_challenge(self._otib_verifier),
            "code_challenge_method": "S256",
        }
        return f"{TIBBER_AUTHORIZE_URL}?{urlencode(params)}"

    def _otib_extract_code(self, raw: str) -> str:
        """Pull the auth code out of a pasted redirect URL (or accept a bare
        code), verifying the CSRF state when present. Raises ValueError on a
        missing code or a state mismatch."""
        if not raw:
            raise ValueError("invalid_credentials")
        code = raw
        if "code=" in raw or raw.lower().startswith("http"):
            from urllib.parse import parse_qs, urlparse  # noqa: PLC0415
            q = parse_qs(urlparse(raw).query)
            code = (q.get("code") or [""])[0].strip()
            st = (q.get("state") or [""])[0].strip()
            if self._otib_state and st and st != self._otib_state:
                raise ValueError("invalid_credentials")
        if not code:
            raise ValueError("invalid_credentials")
        return code

    async def _otib_exchange_code(self, code: str) -> dict[str, str]:
        """Exchange the auth code for the OAuth2 token bundle (PKCE). Raises
        ValueError(code) on failure so _map_error renders a localised message.
        The tokens are never logged."""
        import aiohttp  # noqa: PLC0415

        from .cariad._tibber_source import TIBBER_TOKEN_URL  # noqa: PLC0415
        session = aiohttp.ClientSession()
        try:
            payload = {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _TIBBER_REDIRECT_URI,
                "client_id": self._otib_client_id,
                "client_secret": self._otib_client_secret,
                "code_verifier": self._otib_verifier,
            }
            async with session.post(
                TIBBER_TOKEN_URL, data=payload,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status == 429:
                    raise ValueError("too_many_requests")
                body = await resp.json(content_type=None)
                if resp.status != 200:
                    raise ValueError("invalid_credentials")
        except ValueError:
            raise
        except Exception as err:  # noqa: BLE001
            raise ValueError("cannot_connect") from err
        finally:
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                pass
        at = body.get("access_token") if isinstance(body, dict) else None
        rt = body.get("refresh_token") if isinstance(body, dict) else None
        if not at:
            raise ValueError("invalid_credentials")
        return {
            "access_token": str(at),
            "refresh_token": str(rt or ""),
            "client_id": self._otib_client_id,
            "client_secret": self._otib_client_secret,
        }

    # ── local OBD source (DrivePulse): link a car to a device ───────────────

    def _obd_source_device_ids(self) -> set[str]:
        """Device ids of the DrivePulse integration in the device registry."""
        from homeassistant.helpers import device_registry as dr  # noqa: PLC0415

        registry = dr.async_get(self.hass)
        ids: set[str] = set()
        # The devices of every DrivePulse entry. Asked per entry, because newer
        # Home Assistant deprecates both older ways: reading
        # ``DeviceEntry.config_entries`` (breaks 2027.10.0) and using
        # ``registry.devices`` as a mapping, ``.values()`` included (breaks
        # 2027.9.0). async_entries_for_config_entry exists unchanged from our
        # minimum 2026.6.0 on.
        for ent in self.hass.config_entries.async_entries("drivepulse"):
            for dev in dr.async_entries_for_config_entry(registry, ent.entry_id):
                ids.add(dev.id)
        # Plus any device that carries a DrivePulse identifier. Iterating
        # ``registry.devices`` is supported on every version, but it yields
        # device ids on 2026.6 (a mapping) and devices on newer versions (a
        # view), hence the untyped local and the lookup for an id.
        registry_devices: Any = registry.devices
        for item in registry_devices:
            device = registry.async_get(item) if isinstance(item, str) else item
            if device is not None and any(
                i[0] == "drivepulse" for i in (device.identifiers or ())
            ):
                ids.add(device.id)
        return ids

    def _obd_link_possible(self) -> bool:
        """True when a DrivePulse device and a car of this entry both exist."""
        try:
            if not self._obd_source_device_ids():
                return False
        except Exception:  # noqa: BLE001 - an unreadable registry hides the switch
            return False
        coord = getattr(self._config_entry, "runtime_data", None)
        vehicles = getattr(coord, "vehicles", None)
        return isinstance(vehicles, dict) and bool(vehicles)

    def _obd_device_linked_elsewhere(self, dev_id: str) -> bool:
        """True when another entry of this integration already links *dev_id*.

        Two entries (two accounts or brands) would otherwise both take the
        same dongle's readings, and one of the two cars would show the other's.
        """
        for other in self.hass.config_entries.async_entries(DOMAIN):
            if other.entry_id == self._config_entry.entry_id:
                continue
            other_links = other.data.get(CONF_DRIVEPULSE_LINKS)
            if isinstance(other_links, dict) and dev_id in other_links.values():
                return True
        return False

    # ── Spritmonitor.de charging log ────────────────────────────────────────

    def _spritmonitor_possible(self) -> bool:
        """The entry's brand reports finished sessions, and it has a car."""
        from .const import SPRITMONITOR_BRANDS  # noqa: PLC0415

        if self._config_entry.data.get(CONF_BRAND) not in SPRITMONITOR_BRANDS:
            return False
        _coord = getattr(self._config_entry, "runtime_data", None)
        _vehicles = getattr(_coord, "vehicles", None)
        return isinstance(_vehicles, dict) and bool(_vehicles)

    def _spritmonitor_save(self, stored: dict[str, Any] | None) -> None:
        new_data = {**self._config_entry.data}
        from .const import CONF_SPRITMONITOR  # noqa: PLC0415

        if stored is None:
            new_data.pop(CONF_SPRITMONITOR, None)
        else:
            new_data[CONF_SPRITMONITOR] = stored
        self.hass.config_entries.async_update_entry(self._config_entry, data=new_data)
        self.hass.async_create_task(
            self.hass.config_entries.async_reload(self._config_entry.entry_id)
        )

    async def async_step_spritmonitor(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """The user's Spritmonitor API token. Empty switches the log off."""
        from homeassistant.helpers.aiohttp_client import (  # noqa: PLC0415
            async_get_clientsession,
        )

        from . import spritmonitor as sm  # noqa: PLC0415
        from .const import CONF_SPRITMONITOR  # noqa: PLC0415

        stored = self._config_entry.data.get(CONF_SPRITMONITOR)
        stored = stored if isinstance(stored, dict) else {}
        errors: dict[str, str] = {}
        if user_input is not None:
            token = str(user_input.get("spritmonitor_token") or "").strip()
            if not token:
                # No token: nothing is sent for any car of this entry.
                self._spritmonitor_save(None)
                return self.async_create_entry(
                    title="", data=self._osm_pending_options
                )
            result, targets = await sm.async_targets(
                async_get_clientsession(self.hass), token=token
            )
            if result is sm.Result.REJECTED:
                errors["base"] = "spritmonitor_token_refused"
            elif result is sm.Result.APP_REFUSED:
                errors["base"] = "spritmonitor_app_refused"
            elif result is not sm.Result.OK:
                errors["base"] = "spritmonitor_unreachable"
            elif not targets:
                errors["base"] = "spritmonitor_no_tank"
            else:
                self._osm_token = token
                self._osm_targets = targets
                return await self.async_step_spritmonitor_vehicle()
        return self.async_show_form(
            step_id="spritmonitor",
            data_schema=vol.Schema({
                vol.Optional(
                    "spritmonitor_token",
                    default=str(stored.get("token") or ""),
                ): _SPIN_SELECTOR,
            }),
            errors=errors,
        )

    async def async_step_spritmonitor_vehicle(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """One car: whether it sends, and to which Spritmonitor vehicle.

        Like the OBD link, one car per pass. Switching a car on, or moving it
        to another Spritmonitor vehicle, starts from now: charges before that
        are never sent.
        """
        from datetime import datetime, timezone  # noqa: PLC0415

        from .const import CONF_SPRITMONITOR  # noqa: PLC0415

        stored = self._config_entry.data.get(CONF_SPRITMONITOR)
        stored = stored if isinstance(stored, dict) else {}
        cars_raw = stored.get("cars")
        cars: dict[str, Any] = dict(cars_raw) if isinstance(cars_raw, dict) else {}
        targets = {target.key: target for target in self._osm_targets}
        _coord = getattr(self._config_entry, "runtime_data", None)
        _vehicles = getattr(_coord, "vehicles", None)
        vins = [str(v) for v in _vehicles] if isinstance(_vehicles, dict) else []
        if user_input is not None:
            vin = str(user_input.get("vehicle", "")).strip().upper()
            send = bool(user_input.get("spritmonitor_send", False))
            target = targets.get(str(user_input.get("spritmonitor_vehicle", "")))
            if vin in vins:
                if send and target is not None:
                    before = cars.get(vin)
                    same = isinstance(before, dict) and (
                        f"{before.get('vehicle')}:{before.get('tank')}" == target.key
                    )
                    since = (
                        before.get("since")
                        if same and isinstance(before, dict) and before.get("since")
                        else datetime.now(tz=timezone.utc).isoformat()
                    )
                    cars[vin] = {**target.as_dict(), "since": since}
                else:
                    cars.pop(vin, None)
            self._spritmonitor_save({"token": self._osm_token, "cars": cars})
            return self.async_create_entry(title="", data=self._osm_pending_options)
        first_vin = vins[0] if vins else ""
        current = cars.get(first_vin) if isinstance(cars.get(first_vin), dict) else None
        current_key = (
            f"{current.get('vehicle')}:{current.get('tank')}" if current else ""
        )
        default_target = current_key if current_key in targets else next(iter(targets))
        return self.async_show_form(
            step_id="spritmonitor_vehicle",
            data_schema=vol.Schema({
                vol.Required("vehicle", default=first_vin): SelectSelector(
                    SelectSelectorConfig(options=vins, mode=SelectSelectorMode.DROPDOWN)
                ),
                vol.Optional(
                    "spritmonitor_send", default=current is not None or not cars
                ): _BOOL_SELECTOR,
                vol.Required(
                    "spritmonitor_vehicle", default=default_target
                ): SelectSelector(SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=key, label=target.label)
                        for key, target in targets.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )),
            }),
        )

    async def async_step_link_obd_source(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Pick one of this entry's cars and the OBD device that belongs to it.

        The source knows no VIN, so the pairing is by hand. A device may serve
        only one car; a car has at most one device (a new pick replaces it).
        """
        errors: dict[str, str] = {}
        devices = self._obd_source_device_ids()
        links_raw = self._config_entry.data.get(CONF_DRIVEPULSE_LINKS)
        links: dict[str, str] = dict(links_raw) if isinstance(links_raw, dict) else {}
        if user_input is not None:
            vin = str(user_input.get("vehicle", "")).strip().upper()
            dev_id = str(user_input.get("obd_device", "")).strip()
            if not devices or dev_id not in devices:
                errors["base"] = "no_obd_source"
            elif any(
                v == dev_id and k != vin for k, v in links.items()
            ) or self._obd_device_linked_elsewhere(dev_id):
                errors["base"] = "obd_device_in_use"
            else:
                links[vin] = dev_id
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    data={**self._config_entry.data, CONF_DRIVEPULSE_LINKS: links},
                )
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(
                        self._config_entry.entry_id
                    )
                )
                return self.async_create_entry(
                    title="", data=self._oobd_pending_options
                )
        elif not devices:
            errors["base"] = "no_obd_source"
        _coord = getattr(self._config_entry, "runtime_data", None)
        _vehicles = getattr(_coord, "vehicles", None)
        _vins = [str(v) for v in _vehicles] if isinstance(_vehicles, dict) else []
        return self.async_show_form(
            step_id="link_obd_source",
            data_schema=vol.Schema({
                vol.Required("vehicle"): SelectSelector(SelectSelectorConfig(
                    options=_vins,
                    mode=SelectSelectorMode.DROPDOWN,
                )),
                vol.Required("obd_device"): DeviceSelector(
                    DeviceSelectorConfig(integration="drivepulse")
                ),
            }),
            errors=errors,
        )

    # ── #968: companion add-on pairing from Home Assistant ──────────────────

    def _companion_addon_entry(self) -> bool:
        """True for a companion entry that reaches the phone via the add-on."""
        from .const import (  # noqa: PLC0415
            CONF_COMPANION_USE_ADDON,
            is_companion_entry_data,
        )

        data = self._config_entry.data
        return bool(
            is_companion_entry_data(data) and data.get(CONF_COMPANION_USE_ADDON)
        )

    async def async_step_companion_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Hand a wireless-debugging pairing code to the ADB Bridge add-on.

        #968 — the HA Supervisor writes the add-on's options only at start, so
        pairing through the add-on's options needs a restart. This forwards the
        six-digit code (and the pairing IPv4:port when the add-on knows more than
        one endpoint) straight to the running add-on's /pair, so no restart is
        needed. The code and address are validated locally, sent once, and NEVER
        stored in the entry or logged; on accept the user watches the companion
        status sensor for the outcome.
        """
        import asyncio  # noqa: PLC0415

        from .companion.addon_transport import AddOnAdbTransport  # noqa: PLC0415
        from .companion.transport import CompanionTransportError  # noqa: PLC0415
        from .const import (  # noqa: PLC0415
            CONF_ADB_HOST,
            CONF_ADB_PORT,
            CONF_COMPANION_ADDON_TOKEN,
            DEFAULT_COMPANION_ADDON_PORT,
        )

        errors: dict[str, str] = {}
        if user_input is not None:
            code = (user_input.get("pairing_code") or "").strip()
            address = (user_input.get("pairing_address") or "").strip()
            if not (code.isdigit() and len(code) == 6):
                errors["pairing_code"] = "companion_pair_code_invalid"
            elif address and not _valid_ipv4_port(address):
                errors["pairing_address"] = "companion_pair_address_invalid"
            else:
                data = self._config_entry.data
                host = (data.get(CONF_ADB_HOST) or "").strip()
                port = int(data.get(CONF_ADB_PORT) or DEFAULT_COMPANION_ADDON_PORT)
                token = data.get(CONF_COMPANION_ADDON_TOKEN) or ""
                transport = AddOnAdbTransport(host, port, token=token)
                try:
                    await transport.pair(code, address)
                except CompanionTransportError as err:
                    # Only the exception TYPE is logged — its text can carry an
                    # IP or serial, and the code/address never go near the log.
                    _LOGGER.debug(
                        "Companion pairing request failed (%s)", type(err).__name__
                    )
                    errors["base"] = "companion_pair_failed"
                else:
                    # Accepted; the add-on pairs in the background. Persist only
                    # the settings that were in flight — never the code/address.
                    return self.async_create_entry(
                        title="", data=self._ocp_pending_options
                    )
                finally:
                    try:
                        await asyncio.wait_for(transport.close(), timeout=5)
                    except Exception:  # noqa: BLE001
                        pass

        return self.async_show_form(
            step_id="companion_pair",
            data_schema=vol.Schema(
                {
                    vol.Required("pairing_code"): str,
                    vol.Optional("pairing_address", default=""): str,
                }
            ),
            errors=errors,
        )

    # ── b1/C1: supplementary vw.de read-channel sub-flow ────────────────────

    async def async_step_add_vwde(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Collect vw.de credentials + drive the read-only login. Volkswagen
        only; on success stores the session cookies as a supplementary channel
        and reloads so the coordinator merges it onto the primary."""
        errors: dict[str, str] = {}
        if self._config_entry.data.get(CONF_BRAND) not in _VWDE_BRANDS:
            return self.async_abort(reason="not_volkswagen")

        # #2684 (@JvtK8) — a failed OTP step routes back here. Its one-shot login
        # session is already closed, so re-showing the code form would dead-end on
        # the next submit (the connector is gone). Carry the reason onto this form
        # and begin a fresh login, which e-mails a new code.
        pending = getattr(self, "_ovw_otp_error", None)
        self._ovw_otp_error = None
        if pending and user_input is None:
            errors["base"] = pending

        if user_input is not None:
            self._ovw_username = user_input[CONF_USERNAME]
            try:
                needs_otp = await self._ovw_begin_login(
                    self._ovw_username, user_input[CONF_PASSWORD],
                )
            except ValueError as err:
                errors["base"] = _map_error(str(err))
            else:
                if needs_otp:
                    return await self.async_step_add_vwde_otp()
                return await self._ovw_finish()

        return self.async_show_form(
            step_id="add_vwde",
            data_schema=vol.Schema({
                vol.Required(CONF_USERNAME): _USERNAME_SELECTOR,
                vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
            }),
            errors=errors,
        )

    async def async_step_add_vwde_otp(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Email-OTP step for the supplementary vw.de channel login."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                ok = await self._ovw_submit_otp(str(user_input.get("mfa_code", "")).strip())
            except ValueError as err:
                # #2684 (@JvtK8) — the submit closed the one-shot session on every
                # outcome, so this form can no longer be retried. Route the reason
                # back to the credential step, which starts a fresh login and
                # e-mails a new code, instead of dead-ending on a dead session.
                self._ovw_otp_error = _map_error(str(err))
                return await self.async_step_add_vwde()
            if ok:
                return await self._ovw_finish()
            # #1843 — a False here is a login that did not complete after the
            # code was accepted; it is not the password. Same closed session, so
            # route back rather than re-show a form that can no longer submit.
            self._ovw_otp_error = "invalid_otp"
            return await self.async_step_add_vwde()

        return self.async_show_form(
            step_id="add_vwde_otp",
            data_schema=vol.Schema({vol.Required("mfa_code"): _MFA_SELECTOR}),
            description_placeholders={"username": self._ovw_username},
            errors=errors,
        )

    async def _ovw_finish(self) -> config_entries.ConfigFlowResult:
        """Persist the supplementary cookies onto the entry + reload so the
        coordinator arms the merged channel. Saves any pending options too."""
        await self._ovw_persist()
        return self.async_create_entry(title="", data=self._ovw_pending_options)

    # ── VW EU Two-Way (650d46ca) opt-in sub-flow ────────────────────────────

    async def async_step_add_vweu_twoway(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Collect VW ID credentials and mint a VW EU Two-Way (650d46ca) token via
        a headless device-grant login (Volkswagen only). The 1h token is
        non-refreshable, so the login password is stored to re-mint it unattended:
        an explicit opt-in feature, the password is only ever sent to VW's own
        identity server and is masked in diagnostics. Persists the token + creds
        and reloads so the coordinator activates the two-way channel."""
        from .const import (  # noqa: PLC0415
            CONF_VWEU_DEVICE_GRANT,
            CONF_VWEU_TWOWAY_EMAIL,
            CONF_VWEU_TWOWAY_PASSWORD,
            CONF_VWEU_TWOWAY_TOKENS,
        )

        errors: dict[str, str] = {}
        if self._config_entry.data.get(CONF_BRAND) != "volkswagen":
            return self.async_abort(reason="not_volkswagen")
        # Kill-switch guard (2026-08-18): VW disabled the 650d46ca device_code
        # grant, so a mint here is guaranteed to 403. While disabled the
        # add-toggle is hidden so this step is unreachable from the UI — this is
        # defence-in-depth for a stale in-flight flow. Flipping
        # VWEU_TWOWAY_DISABLED to False re-enables the whole path unchanged.
        from .cariad.auth._device_grant import (  # noqa: PLC0415
            VWEU_TWOWAY_DISABLED,
        )
        if VWEU_TWOWAY_DISABLED:
            return self.async_abort(reason="vweu_twoway_vw_disabled")

        if user_input is not None:
            email = str(user_input[CONF_USERNAME]).strip()
            password = str(user_input[CONF_PASSWORD])
            import aiohttp  # noqa: PLC0415

            from .cariad.auth._vweu_twoway_login import (  # noqa: PLC0415
                VwEuTwoWayLogin,
            )
            from .cariad.exceptions import AuthenticationError  # noqa: PLC0415

            tokens = None
            serves = False
            try:
                async with aiohttp.ClientSession() as session:
                    tokens = await VwEuTwoWayLogin(session).login(email, password)
                    # Verify the car actually SERVES data on the modern CARIAD BFF
                    # before committing — the login can succeed while the car's
                    # live data still 4103s (not yet provisioned on the modern
                    # plane). Activating then would swap a working primary for an
                    # empty one. Per-car, empirical: no assumption about MQB vs MEB.
                    serves = await self._vweu_bff_serves_data(
                        session, tokens.access_token
                    )
            except AuthenticationError as err:
                msg = str(err)
                errors["base"] = (
                    "vweu_mfa_unsupported" if msg.startswith("MFA_UNSUPPORTED")
                    else "invalid_auth"
                )
            except Exception:  # noqa: BLE001 — surface any transport hiccup as a retry
                errors["base"] = "cannot_connect"
            if tokens is not None and not errors:
                if not serves:
                    # Login worked but the BFF returns no live data for this car
                    # yet. Keep the current channel untouched and tell the user.
                    errors["base"] = "vweu_no_bff_data"
                else:
                    _new_data = {
                        **self._config_entry.data,
                        CONF_VWEU_DEVICE_GRANT: True,
                        CONF_VWEU_TWOWAY_TOKENS: {
                            "access_token": tokens.access_token,
                            "refresh_token": tokens.refresh_token,
                            "id_token": tokens.id_token,
                            "expires_at": tokens.expires_at,
                            "strategy": "device_grant",
                        },
                        CONF_VWEU_TWOWAY_EMAIL: email,
                        CONF_VWEU_TWOWAY_PASSWORD: password,
                    }
                    # v4.0.0 — if this entry's PRIMARY read was the EU Data Act
                    # portal, activating two-way makes device_grant the primary
                    # and would otherwise silently DROP EU-DA (authenticate() is
                    # skipped for device_grant, so _eu_portal is never armed).
                    # Carry EU-DA over as a read-only SUPPLEMENTARY gap-filler
                    # (same Volkswagen ID the user just authenticated), so it
                    # keeps filling fields the BFF doesn't provide and the
                    # hard-failure revive can fall back to it when two-way drops.
                    # Only when EU-DA was primary and no supplementary portal is
                    # already configured (never override the user's own choice).
                    _strategy = (
                        self._config_entry.data.get("dag_initial_tokens") or {}
                    ).get("strategy")
                    if (
                        _strategy in ("data_act_portal", "device_grant_portal")
                        and not self._config_entry.data.get(
                            CONF_SUPPLEMENTARY_EU_PORTAL
                        )
                    ):
                        _new_data[CONF_SUPPLEMENTARY_EU_PORTAL] = True
                        _new_data[CONF_SUPPLEMENTARY_EU_PORTAL_USERNAME] = email
                        _new_data[CONF_SUPPLEMENTARY_EU_PORTAL_PASSWORD] = password
                        # marker so removing two-way later also removes THIS
                        # auto-carried supplementary (not a user's own).
                        _new_data[CONF_VWEU_TWOWAY_ADDED_EU_PORTAL] = True
                    self.hass.config_entries.async_update_entry(
                        self._config_entry, data=_new_data,
                    )
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(
                            self._config_entry.entry_id
                        )
                    )
                    return self.async_create_entry(
                        title="", data=self._vweu_pending_options
                    )

        return self.async_show_form(
            step_id="add_vweu_twoway",
            data_schema=vol.Schema({
                vol.Required(CONF_USERNAME): _USERNAME_SELECTOR,
                vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
            }),
            errors=errors,
        )

    async def _vweu_bff_serves_data(self, session: Any, access_token: str) -> bool:
        """True if the CARIAD BFF returns real live data (not an all-error 4103)
        for the first vehicle on this token — i.e. the car is actually usable on
        the modern plane. Per-car empirical check; makes NO assumption about MQB
        vs MEB (a properly-provisioned MQB serves data here and passes)."""
        import aiohttp  # noqa: PLC0415

        base = "https://emea.bff.cariad.digital"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "User-Agent": "Volkswagen/3.61.0-android/14",
            "Accept": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=20)
        try:
            async with session.get(
                f"{base}/vehicle/v2/vehicles", headers=headers, timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    return False
                garage = await resp.json(content_type=None)
            rows = garage.get("data") if isinstance(garage, dict) else None
            vin = next(
                (r.get("vin") for r in (rows or [])
                 if isinstance(r, dict) and r.get("vin")),
                None,
            )
            if not vin:
                return False
            async with session.get(
                f"{base}/vehicle/v1/vehicles/{vin}/selectivestatus",
                params={"jobs": "access,charging,fuelStatus,measurements"},
                headers=headers, timeout=timeout,
            ) as resp2:
                if resp2.status not in (200, 207):
                    return False
                status = await resp2.json(content_type=None)
        except Exception:  # noqa: BLE001
            return False
        from .cariad.auth._vweu_twoway_login import (  # noqa: PLC0415
            bff_selectivestatus_has_data,
        )

        return bff_selectivestatus_has_data(status)
