# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Base async API client — injected aiohttp session, token management."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable
from contextlib import contextmanager
from typing import Any, Iterator

from aiohttp import (
    ClientConnectorError,
    ClientPayloadError,
    ClientSession,
    ClientTimeout,
    ServerDisconnectedError,
)

from ..auth.idk import IDKAuth
from .._util import retry_after_seconds
from .graphql import VehicleImageFetcher, VehicleImageData
from ..exceptions import (
    APIError,
    AuthenticationError,
    AuthProxyUnavailableError,
    EuropeAttestationError,
    RateLimitError,
    TokenExpiredError,
    UpstreamUnavailableError,
    _redact_url,
)
from ..models import BrandConfig, TokenSet, VehicleData

_LOGGER = logging.getLogger(__name__)

_REQUEST_TIMEOUT = 60

#: #1855 — error classes ``authenticate`` lets through unchanged instead of
#: flattening into ``AuthenticationError`` on the last strategy.
#:
#: The bar for being in here is narrow and should stay narrow: the message must
#: be one WE wrote, built from a status code and a brand name, and must never
#: be able to carry a URL, a token or an account identifier. That is the whole
#: reason the surrounding handler redacts foreign exceptions, and it is why
#: ``APIError`` is absent despite also being ours — its message is derived from
#: a request URL (redacted, but derived), so it stays on the safe side of the
#: line. Each of the three below is constructed from literals plus an int.
_SELF_DESCRIBING_ERRORS = (
    UpstreamUnavailableError,
    RateLimitError,
    AuthProxyUnavailableError,
)

# Token-refresh storm protection (v1.8.7).
# Capped at 3 successful-or-attempted refreshes per rolling hour. If the
# CARIAD identity backend hands out short-lived tokens or returns transient
# 401s, this prevents us from looping login → 401 → login until the IP gets
# rate-limited or the account temporarily locked. Patterns from
# `skodaconnect/myskoda` #976 and `upstream/homeassistant-volkswagencarnet`
# #683 — both repos shipped fixes after users reported account suspensions
# triggered by integrations refreshing tokens every poll cycle.
_REFRESH_MAX_PER_HOUR = 3
_REFRESH_WINDOW_S = 3600

# #1918 — the two read-only fallback channels do not hold a bearer at all. Each
# installs a SENTINEL TokenSet: a literal placeholder as the ``access_token``
# and an EMPTY ``refresh_token`` (``_arm_eu_portal`` and the website-authproxy
# arming below), so ``TokenSet.is_valid()`` — which only tests both strings for
# non-emptiness — reports the client as authenticated while there is nothing to
# authenticate with. Refreshing one of these cannot produce a token: the refresh
# branch is skipped for want of a refresh_token, the full re-login lands on the
# same fallback, and the same sentinel is reinstalled.
#
# Deliberately NOT ``device_grant_portal`` or ``mbb``. Both read as portal-ish
# by name and both carry a REAL bearer with its own working refresh recipe, so
# refusing them would break a channel that works.
#
# The same pair is already the discriminator at two other sites — the
# coordinator forces a fresh login rather than reusing a persisted sentinel, and
# ``refresh_capabilities`` refuses to send one to the BFF at all ("the portal
# sentinel token isn't a real BFF token") — so this is that existing idea stated
# once more, not a new one.
_COOKIE_SESSION_STRATEGIES = ("data_act_portal", "website_authproxy")

# v2.19.0 (C1) — the supplementary Tibber source sweeps ALL paired cars in one
# fetch, but the coordinator asks per-VIN; cache the sweep for a poll so a
# multi-car account triggers one fetch, not one per VIN. A little below the
# default ~60s poll so it still refreshes every scheduled poll.
_TIBBER_CACHE_TTL_S = 45.0

# v2.9.0 - VW account-lock detection. After the 2026-05-31 ecosystem-
# wide VW Auth chaos, oliverrahner (volkswagencarnet#332) and others
# reported their underlying brand account getting locked for ~24h
# after too many failed token-refresh attempts. The lock manifests as
# HTTP 423 (Locked) or HTTP 403 with a throttling body marker on
# ``/auth/v1/idk/oidc/token``. Coordinator surfaces a Repair issue
# once we see ``_LOCK_THRESHOLD`` such responses inside
# ``_LOCK_WINDOW_S`` so the user understands why polling went silent.
_LOCK_THRESHOLD = 3
_LOCK_WINDOW_S = 1800
_LOCK_BODY_MARKERS: tuple[str, ...] = (
    "throttle",
    "rate limit",
    "too many",
    "account locked",
    "temporarily locked",
)

# v2.5.2 — Silent scout-channel expansion guardrails.
#   _PROBE_INTERVAL_S    — minimum seconds between probe passes per VIN
#   _PROBE_TIMEOUT_S     — per-probe HTTP timeout (kept short — probes are best-effort)
#   _PROBE_BUDGET_S      — total time budget for one pass before we bail
#   _PROBE_TOKEN_GUARD   — skip pass when last_rate_limit_remaining is at or below this
#   _PROBE_CB_THRESHOLD  — disable probes after this many consecutive auth-storm hits
_PROBE_INTERVAL_S    = 3600          # 1 hour
_PROBE_TIMEOUT_S     = 5
_PROBE_BUDGET_S      = 30
_PROBE_TOKEN_GUARD   = 50
_PROBE_CB_THRESHOLD  = 3

# v2.15.0b1 (B4) — account-scoped rate-limit lockout. When a backend hard-limits
# us (HTTP 430, or 429 still firing after the retry budget is spent), pause ALL
# requests on this client for a cool-down window instead of hammering. A hammered
# account can get locked for hours (myskoda #1053 precedent), so the cure must not
# be more polling. The hold is per-client = per-account (one client per entry).
#: Floor and ceiling for a server-supplied ``Retry-After`` on a 429.
#:
#: The floor keeps a ``Retry-After: 1`` from turning into a thrash loop.
#:
#: The ceiling is ``_LOCKOUT_429_S``, i.e. what an exhausted 429 already held
#: for, and NOT the 430 hold. Clamping to the 430 value was the first attempt
#: and it was wrong: the bound worth keeping is what a soft 429 could do
#: BEFORE, not what an explicit hard lockout does. With 7200 a single header
#: value could have taken the whole account dark for two hours, four times
#: longer than any number of 429s had ever managed.
#:
#: A backend asking for longer than 30 minutes is therefore not honoured in
#: full. That is deliberate: resuming at 30 minutes sends ONE request, because
#: the retries are gone, and if it is refused again that refusal is honoured in
#: turn. One request per half hour is a smaller risk than an account-wide
#: two-hour stall arming on a value we cannot audit.
_RETRY_AFTER_MIN_S = 30
_LOCKOUT_429_S = 1800   # 30 min once 429 retries are exhausted
_LOCKOUT_430_S = 7200   # 2 h on a hard 430 (explicit lockout signal)
#: #1850 (@indigomejor, Škoda Octavia) — after this long inside a Škoda 430 hold
#: exactly ONE request is let through (the next poll); the 2 h hold stays the
#: ceiling. The maintainer's decision of 2026-12-01, which reverses the earlier
#: flat 2 h. The only evidence for the number is one block that lasted less than
#: 36 min, on 10 Nov (comment 6762481659 on #1850); nothing is known about what
#: Škoda's limit does with a request made inside the window, so this is one test
#: request, not a measured safe interval.
_SKODA_430_PROBE_S = 1800
#: #2241 — methods that change something at the backend. A request with one of
#: these is sent once: not again after a 429 without ``Retry-After``, a server
#: error (5xx) or a broken connection. On this shared path such a call is a
#: remote command (lock, flash, climate, charging, a setting) or another write,
#: one press has to reach the backend once, and after a 5xx or a broken
#: connection nobody can tell whether the first one already reached the car.
#: A call can override this with ``send_once`` (see ``_request``). Keyed on the
#: method, not on a marker at each command, so a command added later cannot
#: keep the repeats by being missed; a read that is missed loses its repeats,
#: which is the cheaper mistake.
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# #1973 — a URL that spent its ENTIRE 5xx retry budget without once succeeding
# does not get that budget again on the next poll. Measured by @indigomejor on a
# Škoda Octavia: two endpoints answer 500 on all four attempts of every poll
# (``connection-status/{vin}/readiness`` and
# ``vehicle-information/{vin}/software-version/update-status``), so each poll
# spent 8 requests to learn what the first one already said. A retry exists to
# survive a TRANSIENT failure; 500-on-every-attempt-of-every-poll is not
# transient, and the portal is known to be load-sensitive.
#
# Deliberately one single attempt still goes out every poll, so this needs no
# answer to "is that endpoint merely unprovisioned for this car?" — the question
# #1973 could not settle. Transient recovers on the next poll and clears the
# mark; permanent costs one request instead of four. The next rung, skipping the
# call outright on a long streak, is NOT taken: it would need a re-probe
# schedule and it can only save one more request per poll.
_5XX_SUPPRESS_RETRIES_AFTER = 1  # consecutive polls with the budget fully spent


def _5xx_budget_key(method: str, url: str) -> str:
    """Key for the 5xx retry-budget memory: method plus path, query stripped.

    The query is dropped on purpose. ``trip-statistics/{vin}?offsetType=week``
    is stable, but a caller that puts a timestamp or a cursor in the query would
    otherwise mint a new key on every poll and the memory would grow without
    bound while never matching. The VIN stays in the path, so the memory is
    per-vehicle; the key is never logged.
    """
    return f"{method} {url.split('?', 1)[0]}"
# VW EU Two-Way (650d46ca): the ~1 h device-grant Bearer is NON-refreshable, and
# an EXPIRED bearer can come back 403 (not 401) from the CARIAD BFF, so the
# reactive 401-retry re-mint can miss it and the entry freezes after ~1 h
# (leMineGaming, #1217). Re-mint PROACTIVELY once the token is within this skew
# of expiry so a request never rides an expired bearer.
_DEVICE_GRANT_REMINT_SKEW_S = 300   # 5 min before expiry


class _AuthStormSignal(Exception):
    """Internal sentinel — a probe got HTTP 401.

    Distinct from ``AuthenticationError`` so the probe pass can abort
    cleanly without poisoning the production ``_request`` retry path.
    Never escapes the probe runner.
    """

# Transient network exceptions that should be retried with the same
# exponential backoff as 5xx server errors. Verified against:
#   - `mitch-dc/volkswagen_we_connect_id` #166 (`socket.gaierror` /
#     `ClientConnectorError` was being misclassified as auth failure)
#   - `skodaconnect/homeassistant-myskoda` #731 ("server unavailable" UX)
# DNS, connection refused, and mid-stream disconnects from the CARIAD BFF
# happen routinely on weekends and during VAG maintenance windows. They are
# not auth failures and must not trigger reauth.
_TRANSIENT_NET_ERRORS: tuple[type[BaseException], ...] = (
    ClientConnectorError,
    ServerDisconnectedError,
    ClientPayloadError,
    asyncio.TimeoutError,
)


def _format_duration(seconds: int) -> str:
    """A pause the reader can act on: seconds under a minute, minutes above.

    Introduced with #1850, where the lockout gained holds shorter than a minute
    and the previous ``%d min`` rendered all of them as "0 min".
    """
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes = int(seconds) // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h" if rest == 0 else f"{hours}h {rest} min"


class CariadBaseClient:
    """Base class for all CARIAD brand API clients.

    Subclasses implement get_vehicles() and get_status(vin).
    Token refresh is handled transparently.
    """

    # #2284 — set by authenticate() when the PRIMARY sign-in (strategy #0)
    # failed and a later strategy took over. Only a flag and the integer HTTP
    # status (None when unknown) are kept, never an error text, URL or body, so
    # nothing secret can reach the stale-data repair that reads them.
    _primary_signin_failed: bool = False
    _primary_signin_status: int | None = None

    def __init__(
        self,
        session: ClientSession,
        brand: BrandConfig,
        email: str,
        password: str,
        spin: str = "",
        portal_session: "ClientSession | None" = None,
    ) -> None:
        self._session = session
        # #1774 (@kalwados) — the EU Data Act portal authenticates with COOKIES,
        # not a bearer token, so its session's cookie jar IS the identity. Home
        # Assistant hands every integration the same shared client session, so
        # two config entries for two different accounts were writing their
        # portal cookies into one jar: the second login overwrote the first and
        # both entries then read whichever car authenticated last. That is why
        # he saw both of his cars on both hubs, and why NEITHER worked rather
        # than one of them.
        #
        # Only the portal connector needs isolating. ``self._session`` is used
        # in a dozen other places for bearer-token APIs, where a shared jar is
        # harmless, and swapping all of them would touch every brand's auth
        # path for no gain. So the coordinator creates one jar-isolated session
        # per entry and passes it here; everything else is unchanged.
        #
        # Optional on purpose: a caller that passes nothing keeps the previous
        # behaviour, which is what keeps this constructor usable from tests and
        # from the offline tooling that has no Home Assistant to ask.
        self._portal_session = portal_session
        self._brand = brand
        self._email = email
        self._password = password
        self._spin = spin
        self._tokens: TokenSet | None = None
        # v2.12.0 — when the VW EU strategy chain falls through to the EU
        # Data Act portal (cookie-based, read-only), the connector is
        # retained here so the brand client's get_status routes through
        # it instead of the (dead) token-based BFF. None = token mode.
        self._eu_portal: Any = None
        # v2.14.0 — OPT-IN, BETA. When the user explicitly chooses the
        # volkswagen.de website-authproxy mode, the coordinator flips this
        # flag (set_website_authproxy_mode) BEFORE authenticate(). It makes
        # authenticate() use the cookie-based WebsiteAuthProxyConnector
        # (retained on _website_proxy) as the sole strategy and routes
        # get_vehicles/get_status through it — exactly the way _eu_portal is
        # wired. Default False → every existing strategy path is untouched.
        self._use_website_proxy: bool = False
        self._website_proxy: Any = None
        # v2.15.0b1 (C1) — a SUPPLEMENTARY read-only connector armed ALONGSIDE
        # the primary channel (not via the dispatch above). get_status never
        # looks at it; only the coordinator's multi-channel merge reads it, so
        # the primary read + command routing are completely unaffected. None =
        # the default single-channel behaviour.
        self._supplementary_authproxy: Any = None
        # v2.15.0b1 (C1) — DEDICATED aiohttp session for the supplementary
        # connector. It must NOT share the brand client's session: vw.de and a
        # cookie-based primary (EU Data Act portal) share the IDP host
        # (identity.vwgroup.io) AND cookie names (auth0/did/idkit), so a shared
        # jar would clobber the primary's cookies and fail the resume probe.
        self._supplementary_session: Any = None
        # v2.15.0b5 (C1) — set True when the supplementary vw.de session can't
        # silently resume (login=otp_required) so the coordinator raises a
        # "re-login" Repair issue. Stays False for transient/other failures.
        self._supplementary_needs_reauth: bool = False
        # v2.15.0b8 (C1) — supplementary EU Data Act PORTAL read channel armed
        # alongside a command-capable primary (e.g. MBB): it fills the reads MBB
        # can't (SoC/charging/odometer/service). email/pw login → auto-relogin,
        # no OTP, reliable unattended. Safe on the shared client session because
        # a non-portal primary (MBB = bearer) holds no IDP cookies to clobber.
        self._supplementary_eu_portal: Any = None
        self._supplementary_eu_portal_creds: Any = None
        # v2.19.0 (C1) — supplementary TIBBER read channel (OAuth2, read-only).
        # Shares this client's session (Bearer on a different host, no IDP
        # cookies to clobber), like the portal supplementary. fetch_vehicles()
        # returns ALL paired cars at once, so a per-poll TTL cache + lock
        # collapses the per-VIN fan-out into ONE sweep. None until armed.
        self._supplementary_tibber: Any = None
        self._tibber_cache: dict[str, VehicleData] = {}
        self._tibber_cache_at: float = 0.0
        self._tibber_lock: asyncio.Lock | None = None
        # b12 — MBB COMMAND CHANNEL: a second, MBB-primary-configured client held
        # alongside a read-only primary (portal) so commands route through MBB
        # while reads stay on the portal. None unless armed. Shares this client's
        # session (MBB = bearer, no IDP cookies to clobber).
        self._mbb_command: Any = None
        # When the website-authproxy login surfaces an email-OTP challenge,
        # the code the user enters in the config flow is handed to the
        # connector via this field before authenticate() runs.
        self._website_proxy_otp: str | None = None
        # v2.14.3 — persisted website-authproxy session cookies. The config
        # flow exports the volkswagen.de / vwgroup.io cookies after a
        # successful login (incl. email-OTP) and the coordinator threads them
        # in via set_website_authproxy_mode(..., cookies=...). _arm_website_proxy
        # hydrates them into the connector BEFORE begin_login() so an
        # already-authenticated session resumes WITHOUT re-prompting the OTP.
        # None / empty = no persisted session → normal (OTP-prompting) login.
        self._website_cookies: list[dict[str, Any]] | None = None
        # v2.15.0 — durable MBB strategy. When the entry was created via the
        # MBB device-grant login, the registered ``X-Client-Id`` that minted
        # the durable bearer is threaded here by the coordinator. The MBB
        # bearer IS ``self._tokens.access_token``; this client id must ride on
        # every MBB token refresh + VSR read + RLU command (a mismatch 403s).
        # Empty for every non-MBB entry → no behaviour change.
        self._mbb_client_id: str = ""
        # 2026-08 — VW EU Two-Way (650d46ca): stored credentials for the headless
        # RE-MINT of the 1h non-refreshable device-grant token. Populated by the
        # coordinator from entry.data on a VW EU Two-Way entry; empty otherwise
        # (no behaviour change for any other entry).
        self._vweu_email: str = ""
        self._vweu_password: str = ""
        # v2.15.0 — user-supplied VIN(s) for the MBB strategy. The fal-scoped
        # MBB bearer can't list the account garage (usermanagement 403s), so
        # the config flow lets the user enter their VIN(s) directly; these are
        # returned by get_vehicles instead of the dead enumeration call.
        self._mbb_manual_vins: list[str] = []
        self._image_data: dict[str, VehicleImageData] = {}
        self._refresh_lock: asyncio.Lock | None = None
        # Sliding window of token refresh attempt timestamps (monotonic seconds).
        # Pruned to the last `_REFRESH_WINDOW_S` on every refresh attempt.
        # Prevents the spiral documented in myskoda #976 / volkswagencarnet #683.
        self._refresh_history: list[float] = []
        # #1973 — per (method, path) count of consecutive polls in which this URL
        # spent its whole 5xx retry budget without once succeeding. Keyed on the
        # PATH with the query stripped, so a changing query parameter cannot grow
        # this without bound; the VIN in the path keeps it per-vehicle, and the
        # key is never logged. Any non-5xx answer clears the entry.
        self._5xx_spent: dict[str, int] = {}
        # #1973 — wall-clock time each entry above was last confirmed, so the
        # memory can be saved with the vehicle cache and aged out (24 h).
        self._5xx_spent_at: dict[str, float] = {}
        # v2.15.12 (#584) — SEPARATE storm budget for refreshes triggered by a
        # remote COMMAND (MBB lock/unlock/climate/charge). A failing command
        # (e.g. the MBB token exchange 500 or a data-plane 401) used to spend
        # slots of the shared ``_refresh_history`` above, so three failed button
        # presses could exhaust the budget and make the DATA-READ poll trip the
        # storm guard → every entity went unavailable. Commands now bill their
        # refreshes here, so a command failure can never knock the reads (and
        # thus the whole integration) offline. Reads keep ``_refresh_history``.
        self._cmd_refresh_history: list[float] = []
        # #1866 (@georghaberkorn68-ctrl) — whether the budget below has already
        # reported itself as spent, per plane. The refusal used to log at ERROR
        # on EVERY attempt: his CUPRA logged it three times per poll cycle for
        # hours on 17 and 18 October, which reads as a runaway loop rather than
        # as a limit doing its job. The first refusal is news; the hundredth is
        # the same news. Cleared whenever an attempt is actually booked, so a
        # later episode reports itself again.
        self._refresh_budget_reported: dict[bool, bool] = {False: False, True: False}
        # #1918 (@georghaberkorn68-ctrl) — same treatment, one cause earlier:
        # whether the cookie-session refusal below has already said so. Reported
        # at INFO the first time and DEBUG afterwards, because the refusal
        # repeats on every native read of every poll for as long as the fallback
        # is live. Cleared the moment a refresh runs on a real token, so a later
        # episode is news again.
        self._cookie_session_refusal_reported: bool = False
        # #2928 (@tgRCA) — whether the transient token-refresh refusal has
        # already been logged this episode. The Audi EU browser sign-in refreshes
        # at the Auth0 endpoint; a non-invalid_grant refusal is classified
        # transient, so it retries every poll with no reauth prompt until the data
        # budget trips — and the refusal itself logged nothing, so the budget's
        # "see the errors above this line" pointed at an empty log. Same
        # once-per-episode discipline as _refresh_budget_reported above: the first
        # refusal is news, the rest is the same news every poll. Cleared in
        # _notify_tokens_changed the moment a refresh or re-auth succeeds.
        self._refresh_reason_reported: bool = False
        # v2.9.0 - VW account-lock detection sliding window. Tuples of
        # (monotonic_seconds, http_status). Coordinator drains via
        # ``self.account_lock_signal`` to decide whether to raise the
        # Repair issue. Pruned to ``_LOCK_WINDOW_S`` on every append.
        self._lock_history: list[tuple[float, int]] = []
        # Bool the coordinator polls each cycle: True once the lock
        # threshold has been crossed inside the window. Cleared after
        # the first successful auth lands.
        self.account_lock_detected: bool = False
        # #1078 — True once the DATA-plane refresh-storm guard has tripped.
        # The coordinator polls it each cycle to surface an actionable Repair
        # ("raise your update interval"), because for a short-token brand the
        # storm is a polling-frequency problem, not a credential problem —
        # "reauthenticate" does not fix it. Cleared on the next good refresh.
        self.refresh_storm_detected: bool = False
        self._auth = IDKAuth(session, brand)
        # v1.9.0 — Vehicle Data Scout opt-in stash. Brand clients populate
        # this in ``get_status`` so the coordinator can run
        # ``detect_unexpected`` over the raw responses without each brand
        # client having to import the detector. Keys are logical endpoint
        # names matching ``EXPECTED_KEYS[brand][endpoint]`` (e.g.
        # ``"vehicle-status"``); values are the unparsed dict from the
        # backend. Re-populated per poll — never accumulates across polls.
        self.last_raw_responses: dict[str, dict[str, Any]] = {}
        # #923/#1157 — last outcome of each experimental vw.de probe
        # (parkingposition / SoH), merged up from the supplementary connector so
        # the test cohort's diagnostics show WHY a probe yielded nothing. Bare
        # status labels only ("404"/"412"/"200 no-value") — no PII.
        self.probe_outcomes: dict[str, str] = {}
        # #912 — opt-in test-cohort capture of a command's async result body (the
        # BFF pendingrequests poll), so a PPE reporter can hand us the exact
        # rejection shape (e.g. Audi E:CV.PA.31) we can't otherwise sample. Held
        # in its OWN dict, NOT last_raw_responses, because get_status wipes the
        # latter each poll and would clobber a one-shot command capture before the
        # user pulls diagnostics. Single overwriting key → bounded. Redacted at
        # export. Gated on ``_test_cohort`` (default off → never captures).
        self.command_captures: dict[str, Any] = {}
        self._test_cohort: bool = False
        # v1.19.1 — Pycupra-style API quota visibility. Most VAG backends
        # send X-RateLimit-Remaining (and sometimes X-RateLimit-Limit /
        # X-RateLimit-Reset) on successful responses. We capture the
        # latest value so the coordinator can surface it as a
        # ``requests_remaining_today`` sensor — users see how close they
        # are to the daily quota cap (community research: MyCupra/MySeat
        # ~1500/day, OLA + mysmob behave similarly). None means we have
        # never observed the header (older backends don't send it on
        # every endpoint).
        self.last_rate_limit_remaining: int | None = None
        self.last_rate_limit_limit: int | None = None
        self.last_rate_limit_reset_at: str | None = None
        # v2.15.0b1 (B4) — account-scoped rate-limit lockout deadline
        # (monotonic). Set on HTTP 430 / 429-exhaustion; checked at the top of
        # _request so we stop sending until the backend has cooled down.
        self._rate_limit_locked_until: float | None = None
        # #1850 — monotonic time from which ONE probe may leave a Škoda 430
        # hold (None = no probe pending). ``_rate_probe_task`` is the task that
        # holds the probe right now, so only its own retries pass the lock.
        # In memory only, like the hold itself: a restart drops both.
        self._rate_probe_at: float | None = None
        self._rate_probe_task: asyncio.Task[Any] | None = None
        # v1.19.2 (#118 eismarkt) — token persistence callback hook.
        # Coordinator wires this to ``TokenStorage.save`` so every
        # successful authenticate() / _refresh_tokens() result is
        # persisted across HA restarts + HACS updates. Optional —
        # if None (e.g. tests without storage), tokens stay in-memory.
        # Signature: ``async def on_tokens_changed(tokens: TokenSet) -> None``
        self.on_tokens_changed: Any | None = None

        # v2.5.2 — Silent scout-channel expansion (see ``_v3_probes.py``).
        # The probe pass runs at most once per ``_PROBE_INTERVAL_S`` per VIN
        # and feeds GET responses into ``last_raw_responses`` so the
        # coordinator's scout walk picks them up like any other response.
        # All state is fail-safe: probe errors NEVER affect production
        # polling, and the circuit-breaker auto-disables probes for the
        # session if too many consecutive failures (auth-storm risk).
        self._probe_last_pass_at: dict[str, float] = {}  # vin -> monotonic
        self._probe_consecutive_fails: int = 0
        self._probe_disabled: bool = False

        # v2.8.0 quick win D — per-job parser-health counters. Each brand
        # client's get_status() wraps each job-extraction block in a
        # self._parser_job("job_name") context manager that increments
        # successes/failures. Coordinator exposes the snapshot in diagnostics.
        self.parser_stats: dict[str, dict[str, int | str]] = {}

    @property
    def brand(self) -> BrandConfig:
        """Brand configuration."""
        return self._brand

    # v2.9.0 - provenance canary, see ``_canaries.py``. Referenced as
    # a class attribute so any port of the multi-strategy resolver in
    # this class carries the marker along into the destination repo.
    _PROVENANCE_AUTH_RESOLVER = "cariad_resolver_provenance_kw7zq3p1_2026"

    async def authenticate(self, mfa_code: str | None = None) -> None:
        """Perform full login and store tokens.

        v2.6.0 multi-strategy resolver. The 2026-05-27 Cariad WAF migration
        gated the BFF token endpoint behind Google Play Integrity, which
        Python clients cannot satisfy. The OIDC hybrid_full flow
        (response_type=code id_token token) bypasses that wall entirely by
        having Auth0 deliver tokens directly in the callback URL fragment.

        Per-brand strategy (in priority order, fallback on AuthenticationError):
          - volkswagen  : hybrid_full → classic auth-code → data_act_portal
          - audi        : classic auth-code → hybrid_full → data_act_portal
                          (Audi still issues usable refresh_tokens through
                          the qmauth assertion path; prefer that to avoid
                          the ~2h re-login penalty of hybrid_full)
          - skoda/seat  : classic auth-code → data_act_portal
            /cupra
          - others      : classic auth-code only (unchanged)

        The data_act_portal strategy is a last-resort read-only fallback.
        When it succeeds the TokenSet carries strategy="data_act_portal"
        and the coordinator switches into read-only mode (command entities
        disabled, polling throttled to 15 min).

        Trade-off for hybrid_full success: no usable refresh_token is
        returned, so re-login fires every ~2 h. ``_refresh_tokens()``
        detects the empty refresh_token and calls ``authenticate()`` again
        transparently. The 5-strategy storm-guard in _refresh_tokens
        prevents runaway loops.
        """
        # #1964: while the client holds a browser (Auth0/PKCE) session, none of
        # the strategies below may run, with or without a stored password.
        # Attaching that sign-in to an entry keeps the entry's password on
        # purpose (the portal channel signs in with it), so "has a password"
        # says nothing about how the session in hand was made. Every strategy
        # below would put a different session in its place and hand it to the
        # token store, and none of them can renew a browser session. That
        # session renews in ``_refresh_tokens`` and is replaced only by a new
        # browser sign-in in the config flow. A fresh client, as the config
        # flow builds for a credential sign-in, holds no session and is not
        # affected. Kept apart from the passwordless guard further down: that
        # one asks about the entry, this one about the session.
        if getattr(self._tokens, "strategy", "") == "auth0":
            from ..exceptions import DeviceLoginExpiredError  # noqa: PLC0415

            raise DeviceLoginExpiredError("strategy=auth0")
        # Strategy descriptor: (kind, kwargs) where kind is "idk" for the
        # standard IDKAuth.authenticate path and "data_act_portal" for the
        # last-resort read-only fallback.
        strategies: list[tuple[str, dict[str, bool]]] = []
        # #1813 (ratclma) — an entry created by scanning the sign-in code stores
        # no password: its username is the BrandID ``sub`` UUID. Every strategy
        # below is an email+password login, so once such an entry's tokens stop
        # renewing, all of them are doomed, and the LAST one put that UUID into
        # the identity service's email field. The answer came back
        # ``validator.email.invalid``, which the portal classifier reads as a
        # portal-interaction problem, so a UK owner whose car cannot use the EU
        # Data Act portal at all was told to go and act in it, once an hour.
        #
        # The gate is the missing password and nothing else. It used to ask the
        # token set as well: ``strategy`` had to name a device login. That half
        # is the one that failed. The ordinary refresh builds its new token set
        # from the token response alone, so the tag is gone after the first
        # renewal and is saved that way. From then on this guard saw an untagged
        # set, stayed quiet, and the doomed logins ran after all. Asking the
        # token set also said nothing where there is no token set to ask: a
        # stored set that does not load, and the Volkswagen rollback in the
        # coordinator, which discards one on purpose.
        #
        # Nothing that could succeed is stopped here. An entry with a password
        # is not touched. The website sign-in is exempt, because its first step
        # resumes the stored cookie session and needs no password. Every other
        # entry that reaches this method without a password was created by a
        # code or browser sign-in. Those renew their tokens in
        # ``_refresh_tokens`` and get new ones only from the config flow, never
        # from a strategy below, and the credential forms all require a password.
        if not self._password and not self._use_website_proxy:
            from ..exceptions import DeviceLoginExpiredError  # noqa: PLC0415

            _tag = getattr(self._tokens, "strategy", "") or "untagged"
            raise DeviceLoginExpiredError(
                "no token set" if self._tokens is None else f"strategy={_tag}"
            )
        # v2.14.0 — when authenticate() is re-driven with an OTP code (e.g. a
        # coordinator reauth for the website-authproxy channel), feed it to the
        # connector so the email-challenge step can complete.
        if self._use_website_proxy and mfa_code:
            self._website_proxy_otp = mfa_code
        # v2.14.0 — OPT-IN website-authproxy mode short-circuits the whole
        # resolver: it is the ONLY strategy when the user selected it, so we
        # never touch the BFF/hybrid/Data-Act chain. Gated on the explicit
        # opt-in flag, so this branch is dead for every other entry.
        if self._use_website_proxy:
            strategies = [("website_authproxy", {})]
        elif self._brand.name == "volkswagen":
            strategies = [
                ("idk", {"hybrid_full": True}),
                ("idk", {"hybrid_full": False}),
                ("data_act_portal", {}),
            ]
        elif self._brand.name == "volkswagen_commercial":
            # #1316 — VW Commercial Vehicles (Nutzfahrzeuge). Native BFF/IDK is
            # attestation-walled exactly like passenger VW, so go straight to the
            # read-only EU-Data-Act portal (its state_brand routes to the
            # commercial realm). Must NOT fall through to the ``else`` below —
            # that arms IDK only, never the portal, and the car silently gets no
            # data.
            strategies = [("data_act_portal", {})]
        elif self._brand.name == "audi":
            strategies = [
                ("idk", {"hybrid_full": False}),
                ("idk", {"hybrid_full": True}),
                ("data_act_portal", {}),
            ]
        elif self._brand.name in ("skoda", "seat", "cupra", "bentley"):
            strategies = [
                ("idk", {"hybrid_full": False}),
                ("data_act_portal", {}),
            ]
        else:
            strategies = [("idk", {"hybrid_full": False})]

        last_err: Exception | None = None
        self._primary_signin_failed = False
        self._primary_signin_status = None
        # #1712 — an earlier IDK strategy that hit the EU attestation wall.
        # The strategies after it still run (the portal is the read path these
        # owners rely on), but if they fail too, a GENERIC failure from them
        # must not be what the user sees: it maps to "invalid credentials", and
        # the attestation answer is the proof that the password is fine.
        attestation_err: EuropeAttestationError | None = None
        for idx, (kind, opts) in enumerate(strategies):
            try:
                if kind == "idk":
                    self._tokens = await self._auth.authenticate(
                        self._email, self._password,
                        mfa_code=mfa_code,
                        **opts,
                    )
                elif kind == "data_act_portal":
                    # v2.12.0 — cookie-based EU Data Act portal connector
                    # (read-only). v2.12.7 — the build+login+sentinel logic
                    # moved to ``_arm_eu_portal`` so the SAME arming can fire
                    # as a runtime fallback when a brand's native data backend
                    # is blocked mid-flight (e.g. CUPRA/SEAT OLA 403) even
                    # though the IDP login still succeeds.
                    await self._arm_eu_portal()
                elif kind == "website_authproxy":
                    # v2.14.0 — OPT-IN, read-only volkswagen.de website
                    # authproxy connector. Only reached when the user opted in
                    # (see the strategy list above), so dormant otherwise.
                    await self._arm_website_proxy()
                else:
                    raise AuthenticationError(f"Unknown strategy kind: {kind}")

                if idx > 0:
                    _LOGGER.info(
                        "Authenticated for brand %s via fallback strategy "
                        "#%d (kind=%s opts=%s) after primary strategy failed: %s",
                        self._brand.name, idx, kind, opts,
                        type(last_err).__name__ if last_err else "?",
                    )
                else:
                    _LOGGER.debug(
                        "Authenticated for brand %s (kind=%s opts=%s)",
                        self._brand.name, kind, opts,
                    )
                # v2.8.0 — capture session cookies into the token set
                # so the next session can hydrate the IDP device-bound
                # cookie and skip the OTP prompt. Only the idk path
                # owns vwgroup.io cookies; the data_act_portal path
                # leaves its session jar alone.
                if (
                    self._tokens is not None
                    and kind == "idk"
                    and hasattr(self._auth, "capture_session_cookies")
                ):
                    captured = self._auth.capture_session_cookies()
                    if captured:
                        self._tokens.auth_cookies = captured
                        _LOGGER.debug(
                            "Captured %d IDP cookies for brand %s on "
                            "successful auth",
                            len(captured), self._brand.name,
                        )
                await self._notify_tokens_changed()
                return
            except AuthenticationError as err:
                last_err = err
                if isinstance(err, EuropeAttestationError):
                    attestation_err = err
                elif idx == 0:
                    # #2284 — the primary sign-in failed (not the by-design
                    # VW/Audi attestation wall): remember that, and the status.
                    self._primary_signin_failed = True
                    _st = getattr(err, "status", None)
                    self._primary_signin_status = (
                        _st if isinstance(_st, int) and not isinstance(_st, bool)
                        else None
                    )
                if idx == len(strategies) - 1:
                    # Specific subclasses (terms, consent, portal stop, …) name
                    # an action the user can take and keep precedence.
                    if attestation_err is not None and type(err) is AuthenticationError:
                        raise attestation_err from err
                    raise
                _LOGGER.info(
                    "Auth strategy #%d (kind=%s opts=%s) failed for %s: %s — "
                    "trying next strategy",
                    idx, kind, opts, self._brand.name, err,
                )
            except Exception as err:  # noqa: BLE001
                # v2.7.2 — aiohttp.InvalidURL and similar low-level
                # errors can carry tokens or full OAuth callback URLs
                # in their __str__. Catch any non-AuthenticationError
                # here, log the exception TYPE only (no PII), and
                # convert to an AuthenticationError so downstream
                # handlers see a clean error without the raw URL.
                # Re-raise on the last strategy; otherwise fall through
                # to the next one like AuthenticationError above.
                last_err = err
                # #1915 (@scoma24) — the class name survived the redaction but
                # the HTTP status did not, and the status is the one thing that
                # separates "VW's backend is 5xx-ing" from "something failed on
                # our side". The reporter had to ask for it by hand after a
                # portal strategy logged nothing but
                # "raised UpstreamUnavailableError (message redacted)".
                # A status code is not a secret; it is appended on its own
                # rather than by un-redacting the message, which can still
                # carry a callback URL or a token.
                _status = getattr(err, "status", None)
                if idx == 0:
                    # #2284 — same note as the AuthenticationError branch.
                    self._primary_signin_failed = True
                    self._primary_signin_status = (
                        _status
                        if isinstance(_status, int) and not isinstance(_status, bool)
                        else None
                    )
                _LOGGER.warning(
                    "Auth strategy #%d (kind=%s opts=%s) raised %s%s for %s "
                    "(message redacted to protect tokens)",
                    idx, kind, opts, type(err).__name__,
                    f" (HTTP {_status})" if isinstance(_status, int) else "",
                    self._brand.name,
                )
                if idx == len(strategies) - 1:
                    # #1855 — but NOT for our own error classes. The redaction
                    # above exists because a foreign exception's __str__ can
                    # carry a callback URL or a token; it was never a reason to
                    # throw the CLASS away as well, and doing so told the user
                    # their password was wrong whenever VW's backend was 5xx-ing
                    # or had rate-limited the account.
                    #
                    # It is not only the wording: an AuthenticationError on the
                    # poll path becomes "invalid_credentials" and starts a
                    # reauth flow, so a server outage asked people to re-enter
                    # working credentials. The coordinator already classifies
                    # UpstreamUnavailableError as a self-healing poll error, and
                    # the config flow already has distinct translated messages
                    # for both — all of that was simply unreachable from here.
                    #
                    # #1848: checked BEFORE the #1712 attestation hand-on. A 5xx
                    # or timeout of the portal, or a rate limit, is not the
                    # generic failure #1712 covers; behind the attestation
                    # answer it turned a portal outage on VW and Audi EU into a
                    # sign-in refusal that is never retried.
                    if isinstance(err, _SELF_DESCRIBING_ERRORS):
                        raise
                    if attestation_err is not None:
                        raise attestation_err from err
                    raise AuthenticationError(
                        f"Auth failed with {type(err).__name__} "
                        f"(no usable strategy left)"
                    ) from err

    async def _arm_eu_portal(self) -> None:
        """Build + log in the read-only EU Data Act portal connector and
        retain it on ``self._eu_portal`` with a sentinel TokenSet.

        v2.12.7 — used both by the ``data_act_portal`` login strategy AND as
        a runtime fallback when a brand's native data backend is blocked
        (e.g. the CUPRA/SEAT OLA ``403`` device-attestation wall) while the
        IDP login still succeeds. In that case the login-time fallback never
        fires, so the brand's read methods arm the portal here on a persistent
        native block — reads then degrade to the portal instead of going dark.
        """
        import time as _time  # noqa: PLC0415

        from ..auth._eu_data_act import EUDataActConnector  # noqa: PLC0415

        connector = EUDataActConnector(
            self._portal_session or self._session, brand=self._brand.name)
        await connector.login(self._email, self._password)
        self._eu_portal = connector
        # Sentinel TokenSet: no real token (cookie session), but valid()
        # needs access_token + id_token non-empty so downstream treats us as
        # authenticated. Long expiry so the coordinator doesn't churn
        # re-logins; the connector re-logins on 401/403 via the read methods.
        self._tokens = TokenSet(
            access_token="eu-data-act-portal-cookie-session",
            refresh_token="",
            id_token="eu-data-act-portal-cookie-session",
            expires_at=_time.time() + 3300,
            strategy="data_act_portal",
        )
        # #1942 — arming this fallback is the moment a refresh storm becomes
        # impossible, so it is the moment to drop the flag that claims one.
        # Clearing it in ``_refresh_tokens`` alone was not enough: the data
        # path only calls that on a 401, and the native block that sends us
        # here is a 403. So on the very car this fallback exists for, nothing
        # re-entered the refresh path and the "raise your update interval"
        # Repair stayed raised until a restart. Belt and braces, both places.
        self.refresh_storm_detected = False

    def supplementary_readers(
        self, vin: str
    ) -> list[tuple[str, Awaitable[VehicleData | None]]]:
        """v2.15.0b1 (C1) — read coroutines for every armed SUPPLEMENTARY
        read-only channel, for the coordinator's multi-channel merge.

        Returns ``[(channel_name, awaitable→VehicleData|None), …]``. Empty when
        no supplementary channel is armed (the default) — so the coordinator's
        merge is a no-op and single-channel polling is byte-for-byte unchanged.
        Isolated from ``get_status``: never affects the primary read or commands.
        """
        readers: list[tuple[str, Awaitable[VehicleData | None]]] = []
        web = getattr(self, "_supplementary_authproxy", None)
        if web is not None:
            readers.append(("website_authproxy", self._read_authproxy(web, vin)))
        portal = getattr(self, "_supplementary_eu_portal", None)
        if portal is not None:
            readers.append(("eu_data_act", self._read_eu_portal(portal, vin)))
        # v2.19.0 — Tibber LAST = lowest trust: it only fills a field that the
        # primary AND every higher supplementary left at its default.
        tib = getattr(self, "_supplementary_tibber", None)
        if tib is not None:
            readers.append(("tibber", self._read_tibber(vin)))
        return readers

    async def _read_authproxy(
        self, connector: Any, vin: str
    ) -> VehicleData | None:
        """Read one VIN from a website-authproxy connector with a single
        re-login retry. Fail-soft: any error returns None so a read-only
        supplementary channel can never sink the poll (the primary stands)."""
        # #923/#875/#966 — keep the SSO session fresh instead of only reacting
        # once a read has already failed. ``maybe_roll`` is debounced (10 min)
        # and was wired only to the sole-mode channel, so on the supplementary
        # slot the session aged untouched against the portal's own 30-minute
        # timeout and its rotated cookies were never written back. Best-effort:
        # a failure here must not stop the read below from trying.
        try:
            roll = getattr(connector, "maybe_roll", None)
            if roll is not None:
                await roll()
        except Exception:  # noqa: BLE001
            pass
        try:
            try:
                return await connector.get_vehicle_data(vin)  # type: ignore[no-any-return]
            except AuthenticationError:
                try:
                    await connector.refresh()
                    return await connector.get_vehicle_data(vin)  # type: ignore[no-any-return]
                except Exception:  # noqa: BLE001
                    return None
            except Exception:  # noqa: BLE001
                return None
        finally:
            # #923/#1157 — surface the connector's probe outcomes even when the
            # read itself fail-softed to None, so the cohort's diagnostics show
            # WHY a probe yielded nothing (403/404/412 vs 200-no-value vs never).
            _outc = getattr(connector, "probe_outcomes", None)
            if _outc:
                if not isinstance(getattr(self, "probe_outcomes", None), dict):
                    self.probe_outcomes = {}
                self.probe_outcomes.update(_outc)
            # Pre-flight durable-MBB eligibility from the relations read — surfaced
            # in diagnostics next to the post-hoc mbb_no_legacy verdict. Copied up
            # off the connector the same way; observability only, never gates.
            _elig = getattr(connector, "mbb_eligibility", None)
            if _elig:
                if not isinstance(getattr(self, "mbb_eligibility", None), dict):
                    self.mbb_eligibility = {}
                self.mbb_eligibility.update(_elig)
            # #1357 — surface the connector's captured RAW vw.de bodies (charging,
            # the measurements-range probe, the SoH probe, …) in diagnostics.
            # ``_capture_raw`` stores them VIN-stripped on the CONNECTOR, but the
            # diagnostics export reads ``client.last_raw_responses`` — so without this
            # merge the supplementary channel's raw bodies never reached the export
            # and the probes' "raw body captured for the maintainer" promise silently
            # didn't hold (a portal-primary reporter's diagnostics carried only the
            # BFF probe). Keys are already namespaced (``vwde:…``) so they can't
            # collide with the client's own scout captures; bodies are redacted by
            # ``_scrub_raw`` at export time.
            _raw = getattr(connector, "last_raw_responses", None)
            if _raw:
                if not isinstance(getattr(self, "last_raw_responses", None), dict):
                    self.last_raw_responses = {}
                self.last_raw_responses.update(_raw)

    async def _read_eu_portal(
        self, connector: Any, vin: str
    ) -> VehicleData | None:
        """Read one VIN from the supplementary EU Data Act portal connector,
        re-logging in (email/pw, no OTP) on a stale session. Fail-soft → None,
        so a read-only fallback can never sink the poll (the primary stands)."""
        try:
            return await connector.get_vehicle_data(vin)  # type: ignore[no-any-return]
        except AuthenticationError:
            creds = getattr(self, "_supplementary_eu_portal_creds", None)
            if not creds:
                return None
            try:
                await connector.login(creds[0], creds[1])
                return await connector.get_vehicle_data(vin)  # type: ignore[no-any-return]
            except Exception:  # noqa: BLE001
                return None
        except Exception:  # noqa: BLE001
            return None

    async def arm_supplementary_authproxy(
        self, cookies: list[dict[str, Any]] | None
    ) -> bool:
        """v2.15.0b1 (C1) — arm the SUPPLEMENTARY vw.de read connector from
        persisted session cookies, ALONGSIDE the primary channel.

        Unlike ``set_website_authproxy_mode`` (which makes vw.de the SOLE
        channel via the get_status dispatch), this only fills the
        ``_supplementary_authproxy`` slot that the coordinator merges from — so
        get_status, the primary read and command routing are never affected.
        Fail-soft: no/stale cookies or any error leaves the slot None and the
        primary channel runs unchanged (a fresh OTP login is the OptionsFlow's
        job, never a mid-setup prompt). Returns True if the channel is live.
        """
        if not cookies:
            return False
        import aiohttp  # noqa: PLC0415

        from ..auth._website_authproxy import (  # noqa: PLC0415
            WebsiteAuthProxyConnector,
        )
        # Dedicated, isolated session + cookie jar — never the shared brand
        # session (see the field comment: a shared jar clobbers a cookie-based
        # primary's IDP cookies and fails the resume probe).
        await self.close_supplementary()
        self._supplementary_needs_reauth = False
        # Match the config-flow login session (TCPConnector ssl=True) so the
        # resume probe behaves identically to the proven login path.
        session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=True),
            cookie_jar=aiohttp.CookieJar(unsafe=True),
        )
        try:
            connector = WebsiteAuthProxyConnector(
                session, self._email, self._password,
            )
            connector.import_cookies(cookies)
            # Use a persisted session as-is when it still answers: re-running
            # the login trigger mints a NEW portal session, and on a freshly
            # re-added channel that second mint can be refused by the live VCF
            # read even though the persisted session was fine. The read-only
            # probe is one cheap GET; only a dead session falls through to the
            # prompt=none SILENT re-authorize (which re-mints from the Auth0 SSO
            # cookie without touching the OTP path). refresh() raises if the SSO
            # is dead — then it's a genuine re-add, surfaced as a Repair. It
            # NEVER calls begin_login, so no OTP-email storm on reload.
            try:
                if (await connector.session_alive()) is not True:
                    await connector.refresh()
            except AuthProxyUnavailableError as err:
                # v4.10.0 (#1679/#1313) — the SITE failed, not the session. Do
                # NOT arm _supplementary_needs_reauth and do not tell anyone to
                # re-add the channel: the stored cookies are untouched and the
                # next poll simply retries. People spent days re-entering
                # credentials and OTP codes because a 502 was reported as an
                # expired session.
                _LOGGER.warning(
                    "VW Group Connect: supplementary vw.de channel is"
                    " temporarily unavailable: %s", err,
                )
                await session.close()
                return False
            except AuthenticationError as err:
                # v2.24.2 — say WHY. This used to log the exception class only,
                # so an expired SSO, a redirect loop and a portal outage were
                # indistinguishable in the log, and reports arrived with nothing
                # to go on. AuthenticationError carries a purpose-built message
                # and never a URL, so it is safe to show in full.
                self._supplementary_needs_reauth = True
                _LOGGER.warning(
                    "VW Group Connect: supplementary vw.de channel could not silently"
                    " resume: %s — re-add it from the integration options; the"
                    " primary channel is unaffected.", err,
                )
                await session.close()
                return False
            except Exception as err:  # noqa: BLE001
                # Everything else keeps the class-only form on purpose. Per the
                # v2.7.2 rule, a raw message must never reach WARNING here:
                # aiohttp.InvalidURL and friends put the whole request URL in
                # __str__, which on the OAuth callback path is
                # weconnect://authenticated#access_token=<JWT>… — those decode to
                # the user's email and a working token. Message goes to DEBUG.
                self._supplementary_needs_reauth = True
                _LOGGER.warning(
                    "VW Group Connect: supplementary vw.de channel could not silently"
                    " resume (%s, message redacted, see DEBUG) — re-add it from"
                    " the integration options; the primary channel is"
                    " unaffected.", type(err).__name__,
                )
                # NB: neither the raw ``err`` nor ``exc_info`` may appear here.
                # The comment above is the reason — aiohttp.InvalidURL.__str__ puts
                # the whole OAuth callback URL (``…#access_token=<JWT>`` → the user's
                # email + a live token) in the message, and a traceback's final line
                # renders that same __str__. DEBUG is exactly what a reporter pastes
                # into an issue (cf. #1355), so class-name only — no secret, not even
                # in beta.
                _LOGGER.debug(
                    "vw.de silent resume failure details: %s"
                    " (message + traceback withheld — the exception string can"
                    " carry the OAuth callback token/email)",
                    type(err).__name__,
                )
                await session.close()
                return False
            self._supplementary_authproxy = connector
            self._supplementary_session = session
            _LOGGER.info(
                "VW Group Connect: supplementary vw.de read channel armed"
                " (read-only, merged onto the primary)."
            )
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "VW Group Connect: could not arm supplementary vw.de channel (%s)"
                " — primary channel unaffected.", type(err).__name__,
            )
            self._supplementary_authproxy = None
            await session.close()
            return False

    async def arm_supplementary_eu_portal(
        self, email: str | None, password: str | None
    ) -> bool:
        """v2.15.0b8 (C1) — arm the supplementary EU Data Act portal read
        channel (email/pw login, no OTP → reliable auto-relogin). Skipped when
        the portal is ALREADY the primary channel (would self-collide on the
        shared session). Fail-soft: any error leaves the slot None and the
        primary channel runs unchanged. Returns True if armed."""
        if not email:
            return False
        if getattr(self, "_eu_portal", None) is not None:
            # portal is already the primary — nothing to supplement
            return False
        from ..auth._eu_data_act import EUDataActConnector  # noqa: PLC0415
        try:
            connector = EUDataActConnector(
            self._portal_session or self._session, brand=self._brand.name)
            await connector.login(email, password or "")
            self._supplementary_eu_portal = connector
            self._supplementary_eu_portal_creds = (email, password or "")
            _LOGGER.info(
                "VW Group Connect: supplementary EU Data Act portal read channel"
                " armed (read-only, merged onto the primary)."
            )
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "VW Group Connect: could not arm supplementary EU Data Act portal"
                " (%s) — primary channel unaffected.", type(err).__name__,
            )
            self._supplementary_eu_portal = None
            return False

    async def arm_supplementary_tibber(self, tokens: Any) -> bool:
        """v2.19.0 (C1) — arm the supplementary Tibber Data-API read channel
        (OAuth2, read-only). Fills EV SoC / target-SoC / range / plug / charging
        that the first-party channels leave empty, as the LOWEST-trust gap-fill.
        Shares this client's session (Bearer on a different host). Fail-soft: any
        error leaves the slot None and the primary channel runs unchanged.
        Returns True if armed. The token bundle is never logged."""
        if not isinstance(tokens, dict):
            return False
        access = str(tokens.get("access_token") or "")
        refresh = str(tokens.get("refresh_token") or "")
        if not access and not refresh:
            return False
        from .._tibber_source import TibberDataSource  # noqa: PLC0415
        try:
            source = TibberDataSource(
                self._session,
                access_token=access,
                refresh_token=refresh,
                client_id=str(tokens.get("client_id") or ""),
                client_secret=str(tokens.get("client_secret") or ""),
            )
            self._supplementary_tibber = source
            self._tibber_cache = {}
            self._tibber_cache_at = 0.0
            _LOGGER.info(
                "VW Group Connect: supplementary Tibber read channel armed"
                " (read-only, lowest-trust gap-fill onto the primary)."
            )
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "VW Group Connect: could not arm supplementary Tibber channel (%s)"
                " — primary channel unaffected.", type(err).__name__,
            )
            self._supplementary_tibber = None
            return False

    async def _read_tibber(self, vin: str) -> VehicleData | None:
        """v2.19.0 (C1) — serve ONE VIN's sparse Tibber data. fetch_vehicles()
        sweeps every paired car, so cache the whole sweep for the poll and serve
        per-VIN from it (the coordinator loops VINs serially within a poll). The
        lock coalesces the rare poll/command-refresh overlap into a single sweep.
        Fail-soft → None; a read-only fallback must never sink the poll."""
        source = getattr(self, "_supplementary_tibber", None)
        if source is None:
            return None
        if self._tibber_lock is None:
            self._tibber_lock = asyncio.Lock()
        try:
            async with self._tibber_lock:
                now = time.monotonic()
                if (
                    not self._tibber_cache
                    or (now - self._tibber_cache_at) > _TIBBER_CACHE_TTL_S
                ):
                    self._tibber_cache = await source.fetch_vehicles()
                    self._tibber_cache_at = now
            return self._tibber_cache.get(vin.upper())
        except Exception:  # noqa: BLE001
            return None

    async def close_supplementary(self) -> None:
        """Close the dedicated supplementary session (on unload / re-arm).
        Idempotent + fail-soft."""
        sess = getattr(self, "_supplementary_session", None)
        self._supplementary_session = None
        self._supplementary_authproxy = None
        # the portal supplementary shares the client session (no own session to
        # close) — just drop the connector reference.
        self._supplementary_eu_portal = None
        # b12 — the MBB command channel shares this client's session too; drop it.
        self._mbb_command = None
        # v2.19.0 — Tibber shares this client's session too; drop it + its cache.
        self._supplementary_tibber = None
        self._tibber_cache = {}
        self._tibber_cache_at = 0.0
        if sess is not None:
            try:
                await sess.close()
            except Exception:  # noqa: BLE001
                pass

    def set_website_authproxy_mode(
        self,
        enabled: bool,
        *,
        otp: str | None = None,
        cookies: list[dict[str, Any]] | None = None,
    ) -> None:
        """v2.14.0 — OPT-IN: route this client through the website authproxy.

        Called by the coordinator (and the config-flow validator) when the
        user explicitly selected the "Volkswagen.de website (beta)" mode.
        Strictly additive: when ``enabled`` is False (the default), nothing
        changes and every existing strategy path runs unmodified. ``otp`` is
        the email-OTP code collected by the config flow, consumed once on the
        next ``authenticate()``.

        v2.14.3 — ``cookies`` are the persisted volkswagen.de / vwgroup.io
        session cookies (as exported by the config flow). When supplied, they
        are hydrated into the connector BEFORE ``begin_login()`` in
        ``_arm_website_proxy``, so an already-authenticated session resumes
        without re-prompting the email-OTP. Defaults to None → unchanged
        behaviour (a fresh, OTP-prompting login) for callers that don't pass it.
        """
        self._use_website_proxy = bool(enabled)
        self._website_proxy_otp = otp
        self._website_cookies = cookies

    async def _arm_website_proxy(self) -> None:
        """Build + log in the read-only website-authproxy connector.

        v2.14.0 — mirrors ``_arm_eu_portal``: it logs the connector in,
        retains it on ``self._website_proxy`` so the brand client's
        get_vehicles/get_status route through it, and stores a sentinel
        TokenSet (``strategy="website_authproxy"``) so downstream treats the
        client as authenticated and the coordinator forces read-only mode.

        A pending email-OTP challenge raises ``EmailTwoFactorRequiredError``
        unless an OTP code was supplied via ``set_website_authproxy_mode`` —
        the config flow catches that to add the OTP step, and the coordinator
        surfaces the matching Repair issue.
        """
        import time as _time  # noqa: PLC0415

        from ..auth._website_authproxy import (  # noqa: PLC0415
            WebsiteAuthProxyConnector,
        )
        from ..exceptions import EmailTwoFactorRequiredError  # noqa: PLC0415

        connector = WebsiteAuthProxyConnector(
            self._session, self._email, self._password,
        )
        # v2.14.3 — hydrate persisted session cookies BEFORE begin_login(). When
        # the cookies are still valid, the authproxy redirects the already-
        # authenticated session straight back to volkswagen.de and begin_login()
        # returns "ok" WITHOUT an OTP challenge — fixing the re-prompt-on-every-
        # restart bug. If the cookies are stale the IDP re-prompts and
        # begin_login() surfaces "otp_required" → the normal reauth path below.
        if self._website_cookies:
            connector.import_cookies(self._website_cookies)
            # b9 — resume via the prompt=none SILENT refresh: it re-mints the
            # portal session from the Auth0 SSO cookie WITHOUT ever touching the
            # OTP path. (The old data-endpoint probe was the wrong test — the
            # portal session token expires ~30 min after login even while the SSO
            # is still alive, so probing /relations failed and forced a needless
            # OTP re-login on restart.) Only a genuinely DEAD SSO makes refresh()
            # raise → then begin_login() does a real, one-time (OTP) re-auth.
            try:
                await connector.refresh()
                result = "ok"
            except Exception:  # noqa: BLE001
                result = await connector.begin_login()
        else:
            result = await connector.begin_login()
        if result == "otp_required":
            if not self._website_proxy_otp:
                raise EmailTwoFactorRequiredError()
            ok = await connector.submit_otp(self._website_proxy_otp)
            # OTP is single-use — drop it so a later re-login doesn't reuse it.
            self._website_proxy_otp = None
            if not ok:
                raise AuthenticationError(
                    "Website authproxy: OTP submission did not complete login"
                )
        self._website_proxy = connector
        # Sentinel TokenSet: no usable bearer (cookie session), but valid()
        # needs access_token + id_token non-empty so the client counts as
        # authenticated. Long expiry so the coordinator doesn't churn relogins;
        # the connector re-establishes the session on 401/403 via refresh().
        self._tokens = TokenSet(
            access_token="vw-website-authproxy-cookie-session",
            refresh_token="",
            id_token="vw-website-authproxy-cookie-session",
            expires_at=_time.time() + 3300,
            strategy="website_authproxy",
        )
        # #1942 — same reasoning as the portal fallback above: this channel
        # spends no refresh budget, so a storm flag set before the switch can
        # no longer be true, and nothing is guaranteed to re-enter the refresh
        # path to clear it.
        self.refresh_storm_detected = False

    def get_website_proxy_cookies(self) -> list[dict[str, Any]]:
        """v2.14.3 — export the live website-authproxy session cookies.

        The coordinator calls this after a successful website-authproxy login/
        refresh to persist the (rotated) cookies back into the config entry, so
        the next setup/restart resumes the session without an OTP prompt.
        Returns an empty list (never raises) when the connector is unarmed or
        the export fails, so a capture hiccup never breaks the poll.
        """
        connector = self._website_proxy
        if connector is None:
            return []
        try:
            cookies = connector.export_cookies()
        except Exception:  # noqa: BLE001
            return []
        # Typed intermediate so mypy doesn't flag a Returning-Any on the
        # connector's loosely-typed export.
        result: list[dict[str, Any]] = cookies if isinstance(cookies, list) else []
        return result

    def get_supplementary_proxy_cookies(self) -> list[dict[str, Any]]:
        """v2.25.0 — export the live SUPPLEMENTARY vw.de session cookies.

        The twin of ``get_website_proxy_cookies`` for the supplementary slot
        (``_supplementary_authproxy``), which had no export path at all. Without
        it the coordinator could never write the rotated cookies back, so every
        restart replayed the original OTP cookies from the entry until they went
        stale and ``refresh()`` reported "SSO session expired" (#966/#632).
        Same fail-soft contract: empty list, never raises.
        """
        connector = self._supplementary_authproxy
        if connector is None:
            return []
        try:
            cookies = connector.export_cookies()
        except Exception:  # noqa: BLE001
            return []
        result: list[dict[str, Any]] = cookies if isinstance(cookies, list) else []
        return result

    def set_persisted_tokens(self, tokens: TokenSet | None) -> None:
        """v1.19.2 (#118) — inject tokens loaded from HA storage at
        coordinator setup, before the first API call. If valid, the
        client will skip the initial authenticate() and rely on the
        existing 401-refresh path for any expired access_token.

        No-op for None / invalid tokens — coordinator falls through to
        a normal authenticate() flow.

        v2.8.0 — also hydrates any persisted IDP cookies (e.g. the
        ~30-day device-bound cookie issued after a successful email
        OTP challenge) into the auth session. Without this, every
        fresh authenticate() ran the OTP challenge from scratch on
        VW EU even though the IDP would have remembered the device.
        """
        if tokens is not None and tokens.is_valid():
            self._tokens = tokens
            _LOGGER.debug(
                "Loaded persisted tokens for brand %s "
                "(expires_at=%.0f, strategy=%s)",
                self._brand.name,
                tokens.expires_at,
                tokens.strategy or "(legacy)",
            )
            # v2.13.0 — device-code/QR portal entries carry a REAL bearer for
            # the EU-Data-Act proxy_api (not the BFF). Build the portal
            # connector in Bearer mode now so the first poll — at setup AND
            # after a restart (this is the single central token-load point for
            # both) — routes to the portal, not the dead BFF. _refresh_tokens
            # re-injects a fresh bearer on expiry.
            if tokens.strategy == "device_grant_portal":
                from ..auth._eu_data_act import (  # noqa: PLC0415
                    EUDataActConnector,
                )

                self._eu_portal = EUDataActConnector(
                    self._session, brand=self._brand.name,
                    access_token=tokens.access_token,
                )
            if tokens.auth_cookies and hasattr(
                self._auth, "hydrate_session_cookies"
            ):
                self._auth.hydrate_session_cookies(tokens.auth_cookies)
                _LOGGER.debug(
                    "Hydrated %d persisted IDP cookies into auth "
                    "session for brand %s",
                    len(tokens.auth_cookies),
                    self._brand.name,
                )

    async def _notify_tokens_changed(self) -> None:
        """v1.19.2 — fire the persistence hook if registered.

        Called from authenticate() and _refresh_tokens() success
        paths. Defensive: callback errors are logged but never
        propagate, so a broken storage path can't break runtime
        polling.
        """
        # #2928 — a token set just changed, so a refresh or re-auth just
        # succeeded; the transient-refusal episode, if any, is over and the next
        # refusal is news again. Set before the early return so it clears even
        # when no persistence callback is registered.
        self._refresh_reason_reported = False
        if self.on_tokens_changed is None or self._tokens is None:
            return
        try:
            await self.on_tokens_changed(self._tokens)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Token persistence callback failed (%s) — runtime "
                "tokens still valid in-memory, will retry on next "
                "refresh",
                err,
            )

    async def get_vehicles(self) -> list[str]:
        """Return list of VINs in the account garage."""
        raise NotImplementedError

    async def get_status(self, vin: str) -> VehicleData:
        """Return current vehicle data for the given VIN."""
        raise NotImplementedError

    # ── v2.8.0 EU Data Act scraper bridge (Action #3) ──────────────────────────

    async def fetch_images(self) -> None:
        """Fetch render image URLs via GraphQL — Audi only.

        Called once during get_vehicles(). Populates self._image_data.
        SEAT/CUPRA use OLA renders endpoint instead (in SeatCupraClient).
        Škoda, Porsche, VW NA do not have a GraphQL image endpoint.
        """
        if self._brand.name not in ("audi",):
            return
        try:
            fetcher = VehicleImageFetcher(self._session)
            # Pass the account country (when the client can derive it) so the vgql
            # returns the localised ``media`` model name — see graphql._locale_headers.
            _country_getter = getattr(self, "_mbb_country_from_id_token", None)
            _country = _country_getter() if callable(_country_getter) else None
            data = await fetcher.fetch_image_data(
                self._access_token, self._brand.name, country=_country,
            )
            self._image_data = data
            if data:
                _LOGGER.info(
                    "VAG images (%s): render URLs for %d vehicle(s)",
                    self._brand.name, len(data),
                )
        except Exception:  # noqa: BLE001
            self._image_data = {}

    def supports_command(self, command_name: str) -> bool:
        """#2122 — does this client really carry out ``command_name``?

        The ``command_*`` methods below are placeholders that raise
        NotImplementedError. A brand client that does not override one only
        inherits it, so ``hasattr`` is true for a command it cannot send. The
        coordinator asks this before it creates a control for a command
        (``command_method_available``), the same question it asks the
        companion client. It resolves the name the way the dispatcher does
        (``getattr`` on the instance), so it judges the method that would run.
        """
        runs = getattr(self, command_name, None)
        if runs is None:
            return False
        return getattr(runs, "__func__", runs) is not CariadBaseClient.__dict__.get(command_name)

    async def command_lock(self, vin: str) -> None:
        """Remote lock."""
        raise NotImplementedError

    async def command_unlock(self, vin: str, spin: str = "") -> None:
        """Remote unlock — may require S-PIN."""
        raise NotImplementedError

    async def get_capabilities(self, vin: str) -> dict[str, Any]:
        """Return the per-VIN capabilities document.

        Default implementation returns ``{}`` (i.e. "no data") so callers
        can rely on the helper existing without checking ``hasattr``.
        Brand-specific clients that have a real capabilities endpoint
        override this — currently SEAT/CUPRA (OLA) and the CARIAD BFF
        family (VW EU + Audi). Škoda mysmob and Porsche PPA do not expose
        a discrete capabilities endpoint and keep the default.
        """
        return {}

    async def command_start_climate(self, vin: str) -> None:
        """Start pre-conditioning."""
        raise NotImplementedError

    async def command_start_climate_control(
        self,
        vin: str,
        *,
        temp_c: float | None = None,
        glass_heating: bool | None = None,
        seat_fl: bool | None = None,
        seat_fr: bool | None = None,
        seat_rl: bool | None = None,
        seat_rr: bool | None = None,
        climatisation_at_unlock: bool | None = None,
        climatisation_mode: str | None = None,
        ppe_mode: bool = False,
    ) -> None:
        """v2.10.0 - rich climate-start. Override in CARIAD-BFF brand clients.

        Accepts per-seat heating toggles (seat_fl/fr/rl/rr), glass_heating,
        climatisation_at_unlock, climatisation_mode and temp_c. Each field
        is optional, with omitted fields keeping the brand backend default.

        #912 - ``ppe_mode`` carries the coordinator's ``force_ppe_climate``
        gate through to the CARIAD-BFF clients, which drop the temperature
        fields PPE/PPC vehicles reject. Declared here so the signature matches
        the override and the coordinator can pass it unconditionally.

        Default implementation raises NotImplementedError so the coordinator
        can fall back to the basic ``command_start_climate`` flow for brands
        that do not accept the rich payload (SEAT/CUPRA OLA, Skoda mysmob,
        Porsche PPA, VW NA).
        """
        raise NotImplementedError

    async def command_stop_climate(self, vin: str) -> None:
        """Stop pre-conditioning."""
        raise NotImplementedError

    async def command_start_charging(self, vin: str) -> None:
        """Start charging."""
        raise NotImplementedError

    async def command_stop_charging(self, vin: str) -> None:
        """Stop charging."""
        raise NotImplementedError

    async def command_flash(
        self,
        vin: str,
        latitude: float | None = None,
        longitude: float | None = None,
        duration_s: int = 10,
        honk: bool = False,
    ) -> None:
        """Honk and flash. SEAT/CUPRA require the user position; others ignore it.

        ``duration_s`` and ``honk`` (#1009) default to the previous behaviour —
        a 10-second lights-only signal — so a brand client that ignores them
        behaves exactly as it did before.
        """
        raise NotImplementedError

    async def command_wake(self, vin: str) -> None:
        """Wake vehicle from sleep."""
        raise NotImplementedError

    async def command_set_target_soc(self, vin: str, target: int) -> None:
        """Set charge target SoC (20–100%)."""
        raise NotImplementedError

    async def command_set_battery_care(self, vin: str, enabled: bool) -> None:
        """v2.10.0 - toggle battery preservation mode (SEAT/CUPRA primary).

        When enabled, the brand backend caps the high end of the
        charge at the battery-care target SOC (default 80%, configurable
        via command_set_battery_care_target). Reduces calendar-aging
        damage to the HV battery for users that mostly do short trips.
        """
        raise NotImplementedError

    async def command_set_battery_care_target(self, vin: str, target_pct: int) -> None:
        """v2.10.0 - set the battery-care top-charge target (50-100%)."""
        raise NotImplementedError

    async def command_set_climate_temperature(self, vin: str, temp_c: float) -> None:
        """Set pre-conditioning target temperature."""
        raise NotImplementedError

    async def command_set_charge_mode(self, vin: str, mode: str) -> None:
        """Set charging mode (MANUAL | TIMER | PREFERRED_CHARGING_TIMES)."""
        raise NotImplementedError

    async def command_set_min_soc(self, vin: str, min_soc: int) -> None:
        """Set minimum SoC for PHEV departure timer (0–100%)."""
        raise NotImplementedError

    async def command_start_window_heating(self, vin: str) -> None:
        """Start window (windscreen + rear) heating."""
        raise NotImplementedError

    async def command_stop_window_heating(self, vin: str) -> None:
        """Stop window heating."""
        raise NotImplementedError

    # ── v2.5.2 silent scout-channel probe pass ─────────────────────────────────

    async def run_v3_probe_pass(self, vin: str) -> int:
        """Issue probe GETs for the given VIN, feed responses to the scout.

        Probe behaviour (silent + fail-safe):
        - Runs at most once per ``_PROBE_INTERVAL_S`` per VIN (default 1h).
        - Skipped entirely when ``last_rate_limit_remaining`` is at or
          below ``_PROBE_TOKEN_GUARD`` — protects the user's daily quota.
        - Skipped entirely after ``_PROBE_CB_THRESHOLD`` consecutive
          pass-level failures (auth-storm circuit-breaker).
        - Per-probe HTTP timeout ``_PROBE_TIMEOUT_S`` (short, best-effort).
        - Total per-pass time budget ``_PROBE_BUDGET_S`` (bail if exceeded).
        - 401/403/404/5xx/network errors are swallowed silently per-probe;
          a 401 NEVER triggers ``_refresh_tokens`` here (would be a storm
          risk). On 401 the entire pass aborts and increments the
          circuit-breaker.
        - 2xx-with-JSON responses are stored into ``last_raw_responses``
          under a ``v3_probe:<probe_name>`` key. The coordinator runs the
          same ``detect_unexpected`` walk it always does and emits scout
          telemetry for any new field paths.

        Returns:
            The number of probes that completed with a 2xx JSON body
            (zero on skip / failure / circuit-breaker tripped).
        """
        from ._v3_probes import probes_for_brand, base_url_for_brand  # noqa: PLC0415

        if self._probe_disabled:
            return 0
        probes = probes_for_brand(self._brand.name)
        if not probes:
            return 0
        if self._tokens is None:
            return 0
        # v2.15.0 — the durable MBB bearer must NEVER be sent to the dead/
        # attestation-gated CARIAD BFF host. The probe pass has no per-strategy
        # host routing (it resolves base_url_for_brand → the BFF), so skip it
        # entirely for MBB entries. The dedicated MBB getters in the brand
        # client carry the bearer only to the legacy MBB hosts.
        if self._tokens.strategy == "mbb":
            return 0

        # #1850: Optional discovery must not consume requests or its own
        # interval while the account is cooling down.
        if self._rate_lockout_remaining() > 0:
            return 0

        # Rate-limit per VIN — never re-run within _PROBE_INTERVAL_S.
        now = time.monotonic()
        last = self._probe_last_pass_at.get(vin, 0.0)
        if last and (now - last) < _PROBE_INTERVAL_S:
            return 0

        # Token-budget guard — don't burn the user's daily quota on probes.
        if (
            self.last_rate_limit_remaining is not None
            and self.last_rate_limit_remaining <= _PROBE_TOKEN_GUARD
        ):
            _LOGGER.debug(
                "v3 probe pass skipped (%s vin=%s): rate-limit remaining %d <= guard %d",
                self._brand.name, vin[-6:],
                self.last_rate_limit_remaining, _PROBE_TOKEN_GUARD,
            )
            self._probe_last_pass_at[vin] = now  # honour interval even on skip
            return 0

        base_url = base_url_for_brand(self._brand.name) or getattr(self, "_BASE", None)
        if not base_url:
            # No documented backend host for this brand — silently skip.
            return 0

        self._probe_last_pass_at[vin] = now
        pass_started = time.monotonic()
        success_count = 0
        # Capture user_id once (set by IDKAuth during login, SEAT/CUPRA path).
        user_id = getattr(self._auth, "user_id", "") or ""

        for probe in probes:
            # Pass-level time budget.
            if (time.monotonic() - pass_started) > _PROBE_BUDGET_S:
                _LOGGER.debug(
                    "v3 probe pass aborted (%s vin=%s): time budget %ds exceeded",
                    self._brand.name, vin[-6:], _PROBE_BUDGET_S,
                )
                break

            host = probe.host_override or base_url
            try:
                path = probe.path.format(vin=vin, user_id=user_id)
            except KeyError:
                # Unknown placeholder — skip probe, never crash.
                continue
            url = f"{host}{path}"

            try:
                body = await self._probe_request(url)
            except _AuthStormSignal:
                # 401 from a probe — abort entire pass and trip the breaker.
                self._probe_consecutive_fails += 1
                if self._probe_consecutive_fails >= _PROBE_CB_THRESHOLD:
                    self._probe_disabled = True
                    _LOGGER.info(
                        "v3 probe channel auto-disabled for %s (%d consecutive 401s)",
                        self._brand.name, self._probe_consecutive_fails,
                    )
                return success_count
            except Exception:  # noqa: BLE001 — probes never raise
                continue

            if not isinstance(body, dict):
                continue
            scout_key = f"v3_probe:{probe.name}"
            self.last_raw_responses[scout_key] = body
            success_count += 1

        # Successful pass resets the auth-storm breaker.
        if success_count > 0:
            self._probe_consecutive_fails = 0
        _LOGGER.debug(
            "v3 probe pass complete (%s vin=%s): %d/%d probes returned JSON",
            self._brand.name, vin[-6:], success_count, len(probes),
        )
        return success_count

    async def _probe_request(self, url: str) -> Any:
        """Minimal GET for v2.5.2 probe pass.

        Distinct from ``_request`` in three ways:
        1. Short timeout (``_PROBE_TIMEOUT_S``).
        2. No retry loop — best-effort one-shot.
        3. 401 raises ``_AuthStormSignal`` so the caller aborts the pass
           rather than triggering ``_refresh_tokens`` (storm risk).

        Returns the parsed JSON body for 2xx responses, ``None`` otherwise.
        Caller is expected to treat all non-dict returns as no-op.
        """
        # A hold can begin after the pass started. Discovery does not use
        # the dedicated recovery request reserved by _request.
        if self._rate_lockout_remaining() > 0:
            return None
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
            "User-Agent": self._brand.user_agent,
        }
        try:
            async with self._session.request(
                "GET", url, headers=headers,
                timeout=ClientTimeout(total=_PROBE_TIMEOUT_S),
            ) as resp:
                if resp.status == 401:
                    raise _AuthStormSignal()
                self._capture_rate_limit_headers(resp.headers)
                if resp.status not in (200, 201, 207):
                    return None
                ct = resp.headers.get("Content-Type", "")
                if "json" not in ct:
                    return None
                return await resp.json()
        except _TRANSIENT_NET_ERRORS:
            return None

    # ── HTTP helpers ───────────────────────────────────────────────────────────

    async def _get(self, url: str, **kwargs: Any) -> Any:
        """Authenticated GET — auto-refreshes token on 401."""
        return await self._request("GET", url, **kwargs)

    async def _post(self, url: str, **kwargs: Any) -> Any:
        """Authenticated POST."""
        return await self._request("POST", url, **kwargs)

    async def _put(self, url: str, **kwargs: Any) -> Any:
        """Authenticated PUT — auto-refreshes token on 401 like _post."""
        return await self._request("PUT", url, **kwargs)

    def _rate_lockout_remaining(self) -> int:
        """Seconds left on the account-scoped rate-limit lockout (0 = none).

        Self-clearing: once the deadline passes, the lock is dropped so the
        next request goes through normally."""
        if self._rate_limit_locked_until is None:
            return 0
        remaining = self._rate_limit_locked_until - time.monotonic()
        if remaining <= 0:
            self._rate_limit_locked_until = None
            return 0
        return int(remaining)

    @staticmethod
    def _retry_after_seconds(headers: Any) -> int | None:  # noqa: D401
        """``Retry-After`` from THIS response, in seconds, or None.

        A staticmethod on purpose: it is handed the headers and has no instance
        to consult, so it cannot decide from remembered state even by accident.

        That is not a stylistic choice. The official Škoda channel keeps a
        ``retry_after_s`` attribute and had to learn the hard way that reading
        it here is wrong — it is set on a 429 and never cleared, so any later
        4xx inherited the old window and parked a healthy read channel. This
        class holds no such attribute, and the signature is what keeps it that
        way.

        Only the delta-seconds form is honoured. RFC 9110 also allows an
        HTTP-date, and a half-parsed date is worse than no value: an unparsed
        header simply leaves the existing backoff in charge.

        #1969 — the parsing now lives in ``cariad/_util.retry_after_seconds``,
        because the EU Data Act portal path needed the same thing and had none.
        This stays a staticmethod delegating to it: the signature and the
        absence of ``self`` are what a test pins, for the stale-value reason
        above, and that property is worth keeping separate from where the three
        lines of parsing happen to live.
        """
        return retry_after_seconds(headers)

    def _enter_rate_lockout(
        self, seconds: int, status: int, endpoint: str,
        *, probe_after: int | None = None,
    ) -> None:
        """Pause all requests on this client for ``seconds`` (B4).

        The duration is formatted rather than divided. ``seconds // 60`` read
        "0 min" for every hold under a minute, which since #1850 is a whole
        band of real holds — a short server-supplied ``Retry-After`` lands
        there — and the sentence went on to say "to avoid a multi-hour account
        lock", so the one line a reporter pastes claimed both no wait and a
        multi-hour threat.

        ``endpoint`` is the host+path that returned the limit, with the query,
        the VIN and any UUID already stripped by ``_redact_url``. #1850
        (@indigomejor): the hold pauses the WHOLE account, so the one warning a
        reporter can paste after a 430 has to say which call tripped it — the
        next question, which endpoint is being rate-limited, otherwise has
        nowhere to start. Masked, because that path can carry the VIN.

        A shorter hold never cuts a longer one short (#2241): a request that
        was already in flight when a 430 set a long pause can still come back
        with a 429 and its short hold. The later deadline stands.

        ``probe_after`` (#1850) arms the one probe request that many seconds
        from now, with the new hold only: when the older, longer hold stands,
        its probe time stands too.
        """
        until = time.monotonic() + seconds
        held = self._rate_limit_locked_until
        if held is not None and held >= until:
            _LOGGER.warning(
                "Account rate-limit (HTTP %d) on %s from %s while a longer pause"
                " is active — keeping it, %s left",
                status, self._brand.name, endpoint,
                _format_duration(int(held - time.monotonic())),
            )
            return
        self._rate_limit_locked_until = until
        self._rate_probe_at = (
            time.monotonic() + probe_after if probe_after is not None else None
        )
        _LOGGER.warning(
            "Account rate-limit lockout (HTTP %d) on %s from %s — pausing all"
            " requests for %s",
            status, self._brand.name, endpoint, _format_duration(seconds),
        )

    def _claim_rate_probe(self) -> bool:
        """Take the one probe of a Škoda 430 hold, if it is due (#1850).

        Synchronous on purpose: the claim and the clearing of ``_rate_probe_at``
        happen with no ``await`` between them, so of fifteen parallel calls in a
        poll exactly one gets True and the rest meet the lock as before."""
        # getattr: clients built through ``__new__`` (tests, see #1973) skip
        # ``__init__`` and carry no probe attributes.
        _at = getattr(self, "_rate_probe_at", None)
        if (
            _at is None
            or self._rate_lockout_remaining() <= 0
            or time.monotonic() < _at
        ):
            return False
        self._rate_probe_at = None
        return True

    async def _request(
        self, method: str, url: str, retry: bool = True, _attempt: int = 0,
        *, send_once: bool | None = None, **kwargs: Any,
    ) -> Any:
        """Authenticated request; see ``_request_locked`` for the retry rules.

        #1850 — this wrapper only adds the single probe out of a Škoda 430 hold.
        The probe runs under the lock exemption of its own task, and it is ONE
        request: ``_request_locked`` sends no retry for a 5xx or a network error
        while ``_probing``. Outcomes:

        * success: the hold is lifted and the next poll runs normally;
        * 429 / 430: ``_request_locked`` has already started the full 2 h hold
          again from now, with no new probe;
        * anything else (404 / 403, 5xx, network error, a failed token
          refresh): the probe says nothing about the limit, so the hold stays
          and a new probe is armed ``_SKODA_430_PROBE_S`` from now. Without
          this the account would stay shut for the rest of the 2 h, because
          the probe was already used.

        Which call is the probe: whichever call reaches this point first after
        the delay, which can be an optional read or a user command, not
        necessarily the main status call. That is acceptable because the probe
        only has to show whether Škoda still answers 430 / 429; any answer
        other than those ends the question or re-arms it, and a command that
        fails here raises as it would anywhere else. The other calls of the
        same poll still meet the local hold until the probe has succeeded;
        polling resumes on the next poll.
        """
        if _attempt != 0 or not self._claim_rate_probe():
            return await self._request_locked(
                method, url, retry, _attempt, send_once=send_once, **kwargs
            )
        _LOGGER.warning(
            "%s account rate-limit hold: sending one probe request after %s",
            self._brand.name, _format_duration(_SKODA_430_PROBE_S),
        )
        self._rate_probe_task = asyncio.current_task()
        try:
            result = await self._request_locked(
                method, url, retry, _attempt, send_once=send_once, **kwargs
            )
        except BaseException as err:
            if not (isinstance(err, APIError) and err.status in (429, 430)):
                # Not a verdict on the limit: keep the hold, try once more later.
                # Only while the hold still runs; it never gets longer here.
                self._rate_probe_at = time.monotonic() + _SKODA_430_PROBE_S
            raise
        finally:
            self._rate_probe_task = None
        self._rate_limit_locked_until = None
        _LOGGER.info(
            "%s account rate-limit hold cleared after successful probe",
            self._brand.name,
        )
        return result

    async def _request_locked(
        self, method: str, url: str, retry: bool = True, _attempt: int = 0,
        *, send_once: bool | None = None, **kwargs: Any,
    ) -> Any:
        """Execute an authenticated request with retry for transient errors.

        ``send_once`` decides whether a failed call is sent again (#2241).
        ``None`` (the default) decides by method: a read is repeated, a
        ``_WRITE_METHODS`` call, i.e. a command, is sent once. ``True`` sends a
        read once as well (an optional read that is asked rarely, the Škoda
        warning lights); ``False`` repeats a write-method call that only reads
        (the Škoda charging statistics POST). A call that is sent once raises a
        429 without ``Retry-After``, a 5xx or a transient network error at once,
        and the 429 starts no account lockout. The 401 refresh and its one
        retry apply to every call: a 401 means the request was not processed.

        Retry behaviour (v1.8.7 hardening):

        - HTTP 401 → token refresh + 1 retry. Refresh itself is throttled
          to ``_REFRESH_MAX_PER_HOUR`` per rolling hour (storm protection).
        - HTTP 429 with ``Retry-After`` → NO retry; the client holds for the
          stated time (clamped to ``_RETRY_AFTER_MIN_S``..``_LOCKOUT_429_S``).
          Spending retries against an explicit instruction is how a 429
          becomes a 430 (#1850).
        - HTTP 429 without it → exponential backoff up to 3 attempts
          (5s/10s/20s), then the account lockout. A call that is sent once
          (see ``send_once``) raises it at once instead, with no account
          lockout (#2241).
        - HTTP 500/502/503/504 → exponential backoff up to 3 attempts
          (3s/6s/12s). 504 added in v1.8.7 — Gateway Timeouts from the
          CARIAD BFF are routine on weekends and were previously surfaced
          as fatal API errors. A call that is sent once raises it at once.
        - Transient network errors (DNS / connection refused / mid-stream
          disconnects / asyncio timeouts) → same backoff as server errors.
          Verified pattern from we_connect_id #166 and myskoda #731. A call
          that is sent once raises ``APIError(0)`` at once.
        - HTTP 430 / repeated 429 → account-scoped lockout (B4): stop sending
          on this client for a cool-down window so a rate-limited account does
          not get hammered into a multi-hour lock.
        """
        locked = self._rate_lockout_remaining()
        _probe_task = getattr(self, "_rate_probe_task", None)
        _probing = _probe_task is not None and _probe_task is asyncio.current_task()
        if locked > 0 and not _probing:
            raise APIError(
                429, url,
                f"rate-limit lockout active — {locked}s remaining (account cooldown)",
            )
        _send_once = (
            method.upper() in _WRITE_METHODS if send_once is None else send_once
        )
        # VW EU Two-Way (#1217) — re-mint the ~1 h device-grant Bearer BEFORE it
        # expires so no request rides an expired token. The reactive 401-retry
        # below cannot be relied on alone: an expired bearer can come back 403
        # (not 401) from the CARIAD BFF, which would silently freeze the entry
        # after ~1 h. Only on the first attempt, VW device-grant with a stored
        # password; coalesced via stale_access_token so concurrent requests
        # re-mint once; fail-soft so a re-mint hiccup falls through to the
        # reactive path rather than sinking the request.
        _tok = self._tokens
        if (
            _attempt == 0
            and _tok is not None
            and getattr(_tok, "strategy", "") == "device_grant"
            and self._brand.name == "volkswagen"
            and self._vweu_password
            and (getattr(_tok, "expires_at", 0.0) or 0.0) - time.time()
            < _DEVICE_GRANT_REMINT_SKEW_S
        ):
            try:
                await self._refresh_tokens(stale_access_token=self._access_token)
            except Exception as _e:  # noqa: BLE001 — reactive 401 path still backs us up
                # class only — a raw aiohttp error's str() carries the request URL.
                _LOGGER.debug(
                    "proactive device_grant re-mint failed: %s", type(_e).__name__
                )
        # #2159 (@matroeh) — the caller's headers are kept apart from the dict
        # each attempt sends, and every retry below passes them on again. Before,
        # the retries forwarded ``**kwargs`` only, after ``headers`` and
        # ``timeout`` had been popped out of it: the retry after a 401 went out
        # without Škoda's X-Brand / X-Device-Timezone / X-Api-Version and with
        # the 60 s default, and answered 404. A copy, so the caller's dict is not
        # written into; Authorization is still rebuilt from the current token.
        _caller_headers = dict(kwargs.pop("headers", None) or {})
        headers = dict(_caller_headers)
        token_used = self._access_token
        headers["Authorization"] = f"Bearer {token_used}"
        headers["Accept"] = "application/json"
        headers["Content-Type"] = headers.get("Content-Type", "application/json")
        # v2.14.11 — setdefault, not unconditional assignment. The OLA brands
        # (SEAT/CUPRA) thread a power-user ``user_agent_override`` through
        # ``seat_cupra.py`` into ``headers`` BEFORE this call; an unconditional
        # ``=`` here clobbered it, making the OptionsFlow override dead. Now the
        # caller-supplied UA wins and BrandConfig.user_agent is only the default.
        headers.setdefault("User-Agent", self._brand.user_agent)

        # #2077 (@matroeh) — a caller may pass its own ``timeout`` (e.g.
        # get_charging_statistics wants a shorter one). Pop it from kwargs like
        # ``headers`` above so it OVERRIDES the default instead of colliding with
        # the explicit ``timeout=`` and raising TypeError before any request goes
        # out — a collision the caller's broad ``except`` swallowed into an empty
        # result, which dropped every charging-statistics sensor.
        _timeout = kwargs.pop("timeout", None)
        if _timeout is None:
            _timeout = ClientTimeout(total=_REQUEST_TIMEOUT)

        try:
            async with self._session.request(
                method, url, headers=headers, timeout=_timeout, **kwargs
            ) as resp:
                if resp.status == 401 and retry:
                    await self._refresh_tokens(stale_access_token=token_used)
                    return await self._request(
                        method, url, retry=False, send_once=send_once,
                        headers=_caller_headers, timeout=_timeout, **kwargs,
                    )
                if resp.status in (429, 430):
                    # #1850 — these two are the responses whose headers are ABOUT
                    # the rate limit, so this is exactly when the quota is worth
                    # recording. The 2xx-only rule below exists because an
                    # arbitrary 4xx may omit or staleify them; a 429 reporting
                    # ``remaining: 0`` is neither omitted nor stale, and a
                    # reporter attaching diagnostics after a lockout could not
                    # previously show us their budget at all.
                    self._capture_rate_limit_headers(resp.headers)
                if resp.status == 429 and _probing:
                    # #1850 — the one probe out of a Škoda 430 hold was refused:
                    # the full 2 h hold again from now, with no retries (one
                    # request) and no Retry-After shortening it.
                    self._enter_rate_lockout(
                        _LOCKOUT_430_S, 429, _redact_url(url)
                    )
                elif resp.status == 429:
                    # #1850 — when the backend says HOW LONG, stop asking.
                    #
                    # @indigomejor measured an account lockout and then a hard
                    # 430 at a LOWER request rate with no second client. Part of
                    # the reason is here: a 429 was retried three times at
                    # 5/10/20 s before the account lockout engaged, so a
                    # throttled call spent three more requests at the precise
                    # moment the backend had said "too many" — and
                    # ``Retry-After`` was never read on this shared path, so the
                    # wait that followed was our 30 minutes rather than the
                    # server's number, in either direction.
                    #
                    # With the header present there is nothing to probe for: the
                    # answer is in hand, so the retries are skipped entirely and
                    # the client holds for what was asked. Clamped at both ends
                    # so neither a 1-second nor a day-long value is taken
                    # literally.
                    _retry_after = self._retry_after_seconds(resp.headers)
                    if _retry_after is not None:
                        _hold = max(
                            _RETRY_AFTER_MIN_S, min(_retry_after, _LOCKOUT_429_S)
                        )
                        _LOGGER.debug(
                            "Rate limited (429) from %s with Retry-After %ds —"
                            " honouring it instead of retrying (holding %ds)",
                            _redact_url(url), _retry_after, _hold,
                        )
                        self._enter_rate_lockout(_hold, 429, _redact_url(url))
                    elif _send_once:
                        # #2241 (@driemeier) — sent once (see ``send_once``). A refused command
                        # went out up to four times (5/10/20 s), and four
                        # refusals paused every request of the account for 30
                        # minutes, the reads included. In that report the same
                        # pause came from the Škoda warning-lights read, an
                        # optional one, and a flash a minute later was refused
                        # locally. Now such a call is one request: the 429 is
                        # raised below and the caller decides, with no account
                        # lockout. A 430, a Retry-After, or a regular read that
                        # keeps getting 429 still start one as before.
                        _LOGGER.debug(
                            "Rate limited (429) from %s on a %s — not sending"
                            " it again and not pausing the account",
                            _redact_url(url), method.upper(),
                        )
                    elif _attempt < 3:
                        # No instruction from the server: unchanged behaviour,
                        # because a bare 429 can still be a momentary burst and
                        # giving up on it would lose reads that work today.
                        wait = (2 ** _attempt) * 5
                        # #1850 (@indigomejor) — name the call, masked like the
                        # lockout warning: two 429s 0.14 s apart in one poll
                        # could not be told apart from this line alone.
                        _LOGGER.debug(
                            "Rate limited (429) from %s — retrying in %ds",
                            _redact_url(url), wait,
                        )
                        await asyncio.sleep(wait)
                        return await self._request(
                            method, url, retry=retry, _attempt=_attempt + 1,
                            send_once=send_once,
                            headers=_caller_headers, timeout=_timeout, **kwargs,
                        )
                    else:
                        # retries exhausted — back off the whole account (B4)
                        self._enter_rate_lockout(_LOCKOUT_429_S, 429, _redact_url(url))
                if resp.status == 430:
                    # explicit hard lockout signal — long account-scoped hold (B4)
                    # #1850 — Škoda only: one probe request is allowed after
                    # _SKODA_430_PROBE_S; a probe that fails starts the plain
                    # 2 h hold again, without a new probe.
                    self._enter_rate_lockout(
                        _LOCKOUT_430_S, 430, _redact_url(url),
                        probe_after=(
                            _SKODA_430_PROBE_S
                            if self._brand.name == "skoda" and not _probing
                            else None
                        ),
                    )
                if resp.status in (500, 502, 503, 504) and _probing:
                    # #1850 — the probe is exactly one request: no repeat 3, 6
                    # and 12 s later while the account is held. The error is
                    # raised below and the probe is re-armed by ``_request``.
                    _LOGGER.debug(
                        "Server error %d from %s on the 430 probe — not retrying",
                        resp.status, _redact_url(url),
                    )
                elif resp.status in (500, 502, 503, 504) and _send_once:
                    # #2241 — a command is not sent again after a server error.
                    # The backend accepts a command and runs it on the car
                    # later, so a 5xx does not show whether this one already
                    # reached the car; a repeat 3, 6 and 12 s later could flash,
                    # honk or wake it a second time. The error is raised below
                    # and the caller decides.
                    _LOGGER.debug(
                        "Server error %d from %s on a %s — not sending it again",
                        resp.status, _redact_url(url), method.upper(),
                    )
                elif resp.status in (500, 502, 503, 504):
                    # #1973 — see ``_5XX_SUPPRESS_RETRIES_AFTER``. One attempt
                    # always goes out; only the RETRIES are withheld, and only
                    # from a URL that already spent the whole budget for nothing.
                    _budget_key = _5xx_budget_key(method, url)
                    _budget_memory = self._5xx_memory()
                    _spent = _budget_memory.get(_budget_key, 0)
                    if _attempt >= 3:
                        # Budget fully spent on 5xx — remember it for next poll.
                        _budget_memory[_budget_key] = _spent + 1
                        self._5xx_stamps()[_budget_key] = time.time()
                    elif _spent >= _5XX_SUPPRESS_RETRIES_AFTER:
                        if _attempt == 0:
                            # Still failing: the entry is current, not old.
                            self._5xx_stamps()[_budget_key] = time.time()
                            _LOGGER.debug(
                                "Server error %d from %s — not retrying: this"
                                " endpoint spent its whole retry budget on each"
                                " of the last %d poll(s) without succeeding",
                                resp.status, _redact_url(url), _spent,
                            )
                    else:
                        wait = (2 ** _attempt) * 3
                        _LOGGER.debug(
                            "Server error %d from %s — retrying in %ds",
                            resp.status, _redact_url(url), wait,
                        )
                        await asyncio.sleep(wait)
                        return await self._request(
                            method, url, retry=retry, _attempt=_attempt + 1,
                            send_once=send_once,
                            headers=_caller_headers, timeout=_timeout, **kwargs,
                        )
                elif resp.status in (200, 201, 202, 204, 207):
                    # #1973 — a real answer withdraws the mark, so a transient
                    # outage costs the suppression only until the next good poll.
                    _ok_key = _5xx_budget_key(method, url)
                    self._5xx_memory().pop(_ok_key, None)
                    self._5xx_stamps().pop(_ok_key, None)
                if resp.status == 204:
                    self._capture_rate_limit_headers(resp.headers)
                    return None
                if resp.status not in (200, 201, 202, 207):
                    body = await resp.text()
                    raise APIError(resp.status, url, body)
                # v1.19.1 — capture quota headers on successful response
                # only (4xx/5xx may omit them or send stale values).
                self._capture_rate_limit_headers(resp.headers)
                ct = resp.headers.get("Content-Type", "")
                if "json" in ct:
                    return await resp.json()
                return await resp.text()
        except _TRANSIENT_NET_ERRORS as err:
            if _probing:
                # #1850 — one request only; ``_request`` re-arms the probe.
                _LOGGER.debug(
                    "Transient network error (%s) on the 430 probe — not retrying",
                    type(err).__name__,
                )
            elif _send_once:
                # #2241 — the same for a broken connection: a timeout, a
                # dropped connection or a broken answer can come after the
                # command was delivered. A failed connect could not have, but
                # its repeat would run the command up to 21 s after the press,
                # possibly next to a second press, so it is not repeated either.
                _LOGGER.debug(
                    "Transient network error (%s) on a %s — not sending it again",
                    type(err).__name__, method.upper(),
                )
            elif _attempt < 3:
                wait = (2 ** _attempt) * 3
                _LOGGER.debug(
                    "Transient network error (%s) — retrying in %ds",
                    type(err).__name__,
                    wait,
                )
                await asyncio.sleep(wait)
                return await self._request(
                    method, url, retry=retry, _attempt=_attempt + 1,
                    send_once=send_once,
                    headers=_caller_headers, timeout=_timeout, **kwargs,
                )
            # drop the raw {err} — it would sit in self.body; class name suffices.
            raise APIError(0, url, f"transient: {type(err).__name__}") from err

    async def _refresh_tokens(
        self, *, for_command: bool = False, stale_access_token: str | None = None
    ) -> None:
        """Attempt token refresh; fall back to full re-login.

        Uses a lock to prevent concurrent refresh attempts from racing.

        Storm protection (v1.8.7): if more than ``_REFRESH_MAX_PER_HOUR``
        refresh attempts occur within ``_REFRESH_WINDOW_S`` seconds, raise
        ``AuthenticationError`` to surface the problem instead of silently
        looping. The coordinator catches this in its poll loop and triggers
        the HA reauth flow — the user gets a UI prompt instead of a slowly
        rate-limited account. Patterns from myskoda #976 and
        volkswagencarnet #683.

        v2.15.12 (#584): ``for_command=True`` bills the attempt against the
        SEPARATE ``_cmd_refresh_history`` budget. A failing remote command must
        never spend the data-plane's refresh budget, otherwise a few failed
        button presses trip the storm guard for the READ poll and take every
        entity offline. Command storms still raise (bounded, own budget) but
        stay contained to the service call.
        """
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        async with self._refresh_lock:
            # #1078 single-flight: one Škoda poll fires ~14 concurrent GETs
            # (get_status asyncio.gather); on a just-expired bearer they all 401
            # at once and each lands here. They serialise on this lock, but
            # without this guard each still books a refresh, so a SINGLE expiry
            # event spends the whole _REFRESH_MAX_PER_HOUR budget in seconds and
            # self-trips the storm guard at a perfectly healthy interval. If a
            # concurrent waiter already rotated the bearer while we queued, our
            # 401 is already resolved: return so the caller retries with the fresh
            # token, without counting an attempt. A genuine storm (refresh fails,
            # or the new bearer is itself rejected) leaves the token unchanged, so
            # this never suppresses a real one. Only the reactive _request 401
            # path passes stale_access_token; the command/pre-flight callers keep
            # stale_access_token=None and are unchanged.
            if (
                stale_access_token is not None
                and self._tokens is not None
                and self._tokens.access_token != stale_access_token
            ):
                return
            # #1918 (@georghaberkorn68-ctrl) — a cookie-session fallback has no
            # bearer, so refreshing it cannot do anything except cost. The
            # refresh branch below is skipped for want of a refresh_token, the
            # full re-login lands on the same fallback, the same sentinel is
            # reinstalled, and the caller's retry 401s exactly as before. One
            # budget slot, nothing gained.
            #
            # Measured from his capture: a portal-mode CUPRA poll makes three
            # native reads — one charging-profiles plus two battery-care in a
            # single gather — and each 401 booked a slot, so the whole 3-per-hour
            # budget was gone inside ONE poll. The drop-retries fourteen minutes
            # later were then refused for lack of budget, which is the part he
            # actually noticed. Neither read arms its one-hour cache on the
            # failure path, so it repeated on every poll, indefinitely.
            #
            # Note why the #1078 guard above did not contain it: that guard
            # returns only when the token CHANGED while we queued, and these
            # sentinels are constant literals. After a "successful" re-login the
            # access_token is byte-identical to the stale one the waiter
            # captured, so the single-flight guard never fires and the two
            # concurrent battery-care 401s both booked. The sentinel disables
            # the very guard that exists to stop one event eating the budget.
            #
            # The principle is already in the tree, for this brand, one issue
            # earlier: ``tests/test_584_oplist_401_no_refresh.py`` pins that a
            # 401 "which no token refresh can fix" must not feed the refresh
            # budget, because the storm guard then raised a misleading "please
            # reauthenticate". Same instinct, different endpoint.
            #
            # Recovery is not lost, but it does move: the coordinator forces a
            # full ``authenticate()`` whenever the PERSISTED strategy is one of
            # these two, so every restart and every entry reload re-attempts the
            # native backend from the top of the strategy ladder. What is gone is
            # the accidental in-session retry — and that is the point, because
            # the alternative is a full password login every hour, forever,
            # against an account whose native plane may be permanently walled.
            # That is the exact risk _REFRESH_MAX_PER_HOUR exists to contain.
            if (
                self._tokens is not None
                and not self._tokens.refresh_token
                and self._tokens.strategy in _COOKIE_SESSION_STRATEGIES
            ):
                _cs_args = (self._brand.name, self._tokens.strategy)
                # #1942 (@clipse2004) — this return sits BEFORE the budget check
                # and before all five paths that clear the storm flag, so a
                # client that tripped the budget while it still held a real
                # bearer and only then fell back to a cookie session — which
                # happens in-session, seat_cupra arms the portal on a 403 —
                # could never clear the flag again. The "raise your update
                # interval" Repair then stayed raised for the rest of the
                # client's life, recommending a higher number each time, with no
                # storm behind it at all. That is the self-escalating card
                # #1942 reports.
                #
                # Clearing it here is a measurement, not an assumption: this
                # branch spends no slot of the budget, so there is no refresh
                # storm by definition. ``account_lock_detected`` is deliberately
                # NOT cleared alongside it — nothing on this path measured
                # whether the account is locked, and a full re-authentication
                # after a restart clears that one honestly.
                if not for_command:
                    self.refresh_storm_detected = False
                if not self._cookie_session_refusal_reported:
                    self._cookie_session_refusal_reported = True
                    _LOGGER.info(
                        "No token to refresh for %s: this entry is on the "
                        "read-only %s fallback, which is a cookie session with "
                        "no bearer. Skipping the refresh instead of spending a "
                        "slot of the hourly budget on a login that would land "
                        "on the same fallback. Reads are unaffected; a restart "
                        "or a reload of the entry re-attempts the native "
                        "backend.",
                        *_cs_args,
                    )
                else:
                    _LOGGER.debug(
                        "Refresh skipped for %s: still on the read-only %s "
                        "fallback (no bearer to refresh, no budget spent)",
                        *_cs_args,
                    )
                return
            # A refresh is going ahead on a real token, so a later cookie-session
            # episode is news again.
            self._cookie_session_refusal_reported = False
            now = time.monotonic()
            cutoff = now - _REFRESH_WINDOW_S
            history = (
                self._cmd_refresh_history if for_command else self._refresh_history
            )
            history[:] = [t for t in history if t > cutoff]
            if len(history) >= _REFRESH_MAX_PER_HOUR:
                # #1866 — the message used to say "pausing to prevent IP ban",
                # and nothing pauses. This refuses ONE attempt; the budget is a
                # rolling window, so the next slot frees when the oldest booked
                # attempt ages out of it. Saying "pausing" while refusing, once
                # every poll, described an action the code does not take — and
                # a reader who checks the claim and finds it false stops
                # believing the next message too.
                # Rounded UP: this is a "wait at least" figure, and
                # flooring it would advertise a slot that is not free yet.
                _frees_s = max(0.0, history[0] + _REFRESH_WINDOW_S - now)
                _frees_in = max(1, -(-int(_frees_s) // 60))
                _plane = "command" if for_command else "data"
                _args = (
                    len(history), _REFRESH_WINDOW_S, self._brand.name, _plane,
                    _frees_in,
                )
                # ERROR once per episode, DEBUG while it stays spent. The limit
                # is doing its job on every one of those calls; only the first
                # is information.
                if not self._refresh_budget_reported.get(for_command, False):
                    self._refresh_budget_reported[for_command] = True
                    _LOGGER.error(
                        "Token refresh budget spent: %d attempts in the last "
                        "%ds for %s (%s) — refusing further refreshes to avoid "
                        "an account lock; the next one is allowed in about "
                        "%d min. If the sign-in itself is being refused (see "
                        "the errors above this line), re-entering credentials "
                        "will not change that.",
                        *_args,
                    )
                else:
                    _LOGGER.debug(
                        "Token refresh budget still spent: %d in %ds for %s "
                        "(%s); next slot in about %d min",
                        *_args,
                    )
                # #1078 — flag the DATA-plane storm so the coordinator can raise
                # a "raise your update interval" Repair. Commands have their own
                # bounded budget and a separate remedy, so don't flag those.
                if not for_command:
                    self.refresh_storm_detected = True
                # The word "storm" stays: it is the condition, and the
                # reporter asked for it to stay. What is gone is the claim
                # that re-entering credentials is the remedy.
                raise AuthenticationError(
                    "Token refresh storm — refusing further refreshes until "
                    "the budget frees; see the log for what is refusing the "
                    "sign-in"
                )
            history.append(now)
            # An attempt was booked, so the budget is not spent; the next
            # refusal is a new episode and says so at ERROR again.
            self._refresh_budget_reported[for_command] = False

            # v2.15.0 — durable MBB bearer refresh. The MBB OAuth backend
            # (mbboauth-1d) refreshes via grant_type=refresh_token with the
            # registered ``X-Client-Id`` — NOT via self._auth.refresh() (which
            # routes VW to the dead/attestation-gated CARIAD BFF). This is the
            # whole point of the MBB recipe: a long-lived, password-free
            # refresh that survives restarts. On failure the error propagates →
            # the coordinator surfaces a reauth (the user re-runs the MBB QR).
            if (
                self._tokens
                and self._tokens.strategy == "mbb"
                and self._tokens.refresh_token
            ):
                from ..auth import _mbboauth  # noqa: PLC0415

                mbb_tokens = await _mbboauth.refresh(
                    self._session,
                    self._tokens.refresh_token,
                    client_id=self._mbb_client_id or _mbboauth.MBB_SHARED_CLIENT_ID,
                )
                from ..models import TokenSet  # noqa: PLC0415

                self._tokens = TokenSet(
                    access_token=mbb_tokens.access_token,
                    refresh_token=mbb_tokens.refresh_token
                    or self._tokens.refresh_token,
                    id_token=self._tokens.id_token,
                    expires_at=mbb_tokens.expires_at,
                    strategy="mbb",
                )
                await self._notify_tokens_changed()
                self.account_lock_detected = False
                self.refresh_storm_detected = False
                self._lock_history.clear()
                return

            # v2.13.0 — device-code/QR portal tokens refresh at the IDP token
            # endpoint as a PUBLIC client, NOT via self._auth.refresh() (which
            # routes VW to the dead CARIAD BFF). Re-inject the fresh bearer into
            # the live portal connector so it never 401s mid-poll. If the IDP
            # rejects the refresh (the one unverified runtime assumption), the
            # error propagates → the coordinator triggers a QR reauth prompt.
            if (
                self._tokens
                and self._tokens.strategy == "device_grant_portal"
                and self._tokens.refresh_token
            ):
                from ..auth._device_grant import (  # noqa: PLC0415
                    DeviceAuthorizationGrant,
                    portal_dag_config,
                )

                pc = portal_dag_config(self._brand.name)
                if pc is not None:
                    client_id, scope = pc
                    grant = DeviceAuthorizationGrant(
                        self._session, client_id, scope=scope,
                        strategy="device_grant_portal",
                    )
                    self._tokens = (
                        await grant.refresh(self._tokens.refresh_token)
                    ).keep_id_token_from(self._tokens)
                    if getattr(self, "_eu_portal", None) is not None:
                        self._eu_portal.set_bearer(self._tokens.access_token)
                    await self._notify_tokens_changed()
                    self.refresh_storm_detected = False
                    return

            # 2026-08 — VW EU Two-Way (650d46ca): the 1h Bearer is NON-refreshable
            # (public client → refresh 401 invalid_client), so RE-MINT via a fresh
            # headless device-grant login rather than self._auth.refresh (which
            # would 401 and route VW to the dead CARIAD BFF). The stored password
            # drives the login; the shared session's cookie jar carries the 24h
            # re-auth cookie, so most re-mints take the password-free QUICK route
            # (silent confirm). On failure the error propagates → coordinator reauth.
            # #1712 — EU browser sign-in (Auth0/PKCE), any brand. The token set
            # was minted at group.identity.vwgroup.io, so it refreshes there
            # too: the IDK endpoint the generic branch below talks to would
            # answer ``invalid assertion headers`` for it. A dead refresh token
            # raises ``AuthenticationError`` out of here so the coordinator
            # starts a reauth instead of re-running the attestation-walled
            # password login; a transient rejection raises
            # ``TokenRefreshRetryError``.
            if (
                self._tokens
                and self._tokens.strategy == "auth0"
                and self._tokens.refresh_token
            ):
                from ..auth._auth0 import Auth0Grant  # noqa: PLC0415
                from ..exceptions import TokenRefreshRetryError  # noqa: PLC0415

                auth0_grant = Auth0Grant(self._session, brand=self._brand.name)
                try:
                    self._tokens = await auth0_grant.refresh(
                        self._tokens.refresh_token, id_token=self._tokens.id_token
                    )
                except TokenRefreshRetryError as err:
                    # #2928 (@tgRCA) — a dead refresh token already logs a WARNING
                    # and raises AuthenticationError (→ reauth) inside refresh().
                    # A non-invalid_grant refusal is classed transient and retried
                    # with no reauth prompt, and used to log nothing at all. On the
                    # Audi EU browser sign-in that loops every poll until the data
                    # budget trips, and the owner never sees why. Surface the cause
                    # once per episode at WARNING — HA shows WARNING without debug
                    # logging, so the reason is visible by default, and the budget
                    # message's "see the errors above this line" now has this line
                    # to point at. The error's text carries only the HTTP status
                    # and OAuth error code (the description body is withheld by
                    # refresh()); the token is never logged.
                    if not self._refresh_reason_reported:
                        self._refresh_reason_reported = True
                        _LOGGER.warning(
                            "Token refresh was refused for %s and will be retried "
                            "on the next poll; the vehicle's token-backed entities "
                            "hold their last values until it clears or a new "
                            "sign-in is needed: %s",
                            self._brand.name,
                            err,
                        )
                    raise
                await self._notify_tokens_changed()
                self.account_lock_detected = False
                self.refresh_storm_detected = False
                self._lock_history.clear()
                return

            if (
                self._tokens
                and self._tokens.strategy == "device_grant"
                and self._brand.name == "volkswagen"
                and self._vweu_password
            ):
                from ..auth._vweu_twoway_login import VwEuTwoWayLogin  # noqa: PLC0415

                self._tokens = await VwEuTwoWayLogin(self._session).login(
                    self._vweu_email, self._vweu_password
                )
                await self._notify_tokens_changed()
                self.account_lock_detected = False
                self.refresh_storm_detected = False
                self._lock_history.clear()
                return

            if self._tokens and self._tokens.refresh_token:
                try:
                    # The sign-in cookies ride on the token set: authenticate()
                    # puts them there so they are saved with the tokens and
                    # loaded back into the session on the next start. The
                    # refresh answers with a token set built from the token
                    # response alone, so taking it as it comes saved an empty
                    # cookie list at the first refresh after every sign-in. A
                    # running entry showed nothing, because the live session
                    # still had the cookies; a restart after that refresh came
                    # up without them. Review finding, measured in
                    # tests/test_sign_in_cookies_survive_a_token_refresh.py.
                    #
                    # Only the cookies are carried, and only until a full
                    # sign-in captures newer ones. What else a refreshed set
                    # should keep is a separate question (#1813); the id token
                    # is kept when the answer has none (keep_id_token_from).
                    _sign_in_cookies = list(self._tokens.auth_cookies)
                    self._tokens = (
                        await self._auth.refresh(self._tokens.refresh_token)
                    ).keep_id_token_from(self._tokens)
                    if _sign_in_cookies and not self._tokens.auth_cookies:
                        self._tokens.auth_cookies = _sign_in_cookies
                    # v1.19.2 (#118) — persist refreshed tokens so the
                    # next HACS update / HA restart picks up the
                    # already-valid session instead of re-running the
                    # full OAuth login (which counts against quota +
                    # can trigger reauth-storm on transient failures).
                    await self._notify_tokens_changed()
                    # v2.9.0 - successful refresh clears any prior
                    # lock signal so the coordinator's Repair issue
                    # gets dismissed on the next cycle.
                    self.account_lock_detected = False
                    self.refresh_storm_detected = False
                    self._lock_history.clear()
                    return
                except TokenExpiredError:
                    pass
                except APIError as err:
                    # v2.9.0 - account-lock detection. Record HTTP 423
                    # or HTTP 403 with throttle-marker bodies; if 3 such
                    # responses arrive inside the 30-min sliding window,
                    # flip ``account_lock_detected`` so the coordinator
                    # surfaces a Repair issue on the next poll.
                    self._record_lock_signal(err.status, err.body)
                    raise
            _LOGGER.info("Token refresh failed — re-authenticating for %s", self._brand.name)
            await self.authenticate()
            # v2.9.0 - a successful full re-auth also clears the lock.
            self.account_lock_detected = False
            self.refresh_storm_detected = False
            self._lock_history.clear()

    def _record_lock_signal(self, status: int, body: str) -> None:
        """v2.9.0 - feed the VW account-lock sliding-window detector.

        Called from ``_refresh_tokens`` whenever an ``APIError`` lands
        with a status that matches the lock signature (423 unambiguously,
        or 403 with one of ``_LOCK_BODY_MARKERS`` in the body). After
        ``_LOCK_THRESHOLD`` such signals inside ``_LOCK_WINDOW_S``,
        flips ``self.account_lock_detected`` so the coordinator can
        raise the Repair issue on its next iteration.
        """
        is_lock = False
        if status == 423:
            is_lock = True
        elif status == 403 and body:
            body_l = body.lower()
            if any(marker in body_l for marker in _LOCK_BODY_MARKERS):
                is_lock = True
        if not is_lock:
            return
        now = time.monotonic()
        cutoff = now - _LOCK_WINDOW_S
        self._lock_history = [(t, s) for (t, s) in self._lock_history if t > cutoff]
        self._lock_history.append((now, status))
        if len(self._lock_history) >= _LOCK_THRESHOLD:
            if not self.account_lock_detected:
                _LOGGER.warning(
                    "Brand account appears to be temporarily locked for %s "
                    "(%d lock-class auth responses in last %ds, last status=%d). "
                    "Surfacing Repair issue.",
                    self._brand.name,
                    len(self._lock_history),
                    _LOCK_WINDOW_S,
                    status,
                )
            self.account_lock_detected = True

    @property
    def _access_token(self) -> str:
        if not self._tokens:
            raise AuthenticationError("Not authenticated — call authenticate() first.")
        return self._tokens.access_token

    def _5xx_memory(self) -> dict[str, int]:
        """#1973 — per-URL count of polls that spent the whole 5xx budget.

        Same defensive-getattr as ``_parser_job``: tolerate clients
        instantiated via ``__new__`` in unit tests, where ``__init__``
        never ran and the dict does not exist. Creating it on first use
        keeps the suppression identical for those clients instead of
        raising AttributeError inside ``_request``.
        """
        store = getattr(self, "_5xx_spent", None)
        if store is None:
            store = {}
            self._5xx_spent = store  # type: ignore[attr-defined]
        return store

    def _5xx_stamps(self) -> dict[str, float]:
        """#1973 — last-confirmed time per entry of ``_5xx_memory``."""
        store = getattr(self, "_5xx_spent_at", None)
        if store is None:
            store = {}
            self._5xx_spent_at = store  # type: ignore[attr-defined]
        return store

    def export_5xx_memory(self) -> dict[str, dict[str, Any]]:
        """#1973 — the 5xx retry memory in the form the vehicle cache stores.

        Entries older than 24 h are left out.
        """
        from ..vehicle_cache import RETRY_5XX_MAX_AGE_S, retry_memory_to_cache

        return retry_memory_to_cache(
            self._5xx_memory(), self._5xx_stamps(), time.time(),
            RETRY_5XX_MAX_AGE_S,
        )

    def restore_5xx_memory(self, raw: Any) -> int:
        """#1973 — load a saved retry memory. Never raises; returns the number
        of entries taken over. An entry the live client already holds wins, and
        the keys are never logged (they contain the VIN)."""
        from ..vehicle_cache import RETRY_5XX_MAX_AGE_S, retry_memory_from_cache

        try:
            restored = retry_memory_from_cache(raw, time.time(), RETRY_5XX_MAX_AGE_S)
            memory = self._5xx_memory()
            stamps = self._5xx_stamps()
            taken = 0
            for key, (spent, at) in restored.items():
                if key in memory:
                    continue
                memory[key] = spent
                stamps[key] = at
                taken += 1
            return taken
        except Exception:  # noqa: BLE001
            return 0

    def _capture_rate_limit_headers(self, headers: Any) -> None:
        """v1.19.1 — Read X-RateLimit-* headers from a response.

        Most VAG backends send these on successful 2xx responses:

        - ``X-RateLimit-Remaining``: int, requests left in the current
          window. Most useful field — surfaced as
          ``requests_remaining_today`` sensor by the coordinator.
        - ``X-RateLimit-Limit``: int, total budget in the current
          window. Useful for percentage calculations in HA templates.
        - ``X-RateLimit-Reset``: ISO-8601 timestamp or epoch seconds —
          when the budget refreshes. Stored as opaque string; the
          coordinator can parse if needed.

        Older backends omit these headers — we leave the attributes
        at their previous value rather than reset to None, so a
        single header-less endpoint doesn't blank an otherwise valid
        observation. ``None`` means we've never seen the header at all.

        Headers are case-insensitive per RFC 9110; aiohttp's
        ``CIMultiDict`` handles that already.
        """
        remaining = headers.get("X-RateLimit-Remaining")
        if remaining is None:
            # The Audi BFF reports its daily budget as ``Vcf-Remaining-Calls``
            # instead (read by the long-standing Audi integration for its
            # remaining-requests sensor); without it the sensor and the probe
            # guard stayed empty on Audi accounts.
            remaining = headers.get("Vcf-Remaining-Calls")
        if remaining is not None:
            try:
                self.last_rate_limit_remaining = int(remaining)
            except (TypeError, ValueError):
                # Some backends ship a float ("1499.5") or "unlimited"
                # — try float fallback; otherwise leave previous value.
                try:
                    self.last_rate_limit_remaining = int(float(remaining))
                except (TypeError, ValueError):
                    pass
        limit = headers.get("X-RateLimit-Limit")
        if limit is not None:
            try:
                self.last_rate_limit_limit = int(limit)
            except (TypeError, ValueError):
                try:
                    self.last_rate_limit_limit = int(float(limit))
                except (TypeError, ValueError):
                    pass
        reset = headers.get("X-RateLimit-Reset")
        if reset is not None:
            self.last_rate_limit_reset_at = str(reset)

    @contextmanager
    def _parser_job(self, job_name: str) -> Iterator[None]:
        """v2.8.0 quick win D — wrap a parser block; count success/failure.

        Each brand client's ``get_status()`` wraps each named parser job
        (vehicle_status, charging, climatisation, oil_level, etc.) with
        ``with self._parser_job("name"):``. Successful exit increments
        the ``success`` counter; any exception inside the block increments
        ``fail``, stores the truncated error text in ``last_error``, then
        re-raises so the existing except clauses in ``get_status()`` decide
        whether to swallow or propagate (we do not change behavior here).

        Counters are exposed via ``self.parser_stats`` and surfaced in
        diagnostics export for users debugging silent "Unbekannt" sensors.

        Defensive: when the client was instantiated via ``__new__``
        (the existing parser-unit tests do this to skip the HA setup
        chain), ``parser_stats`` is not initialised. Fall back to a
        local stats dict so the counters become no-ops instead of
        raising AttributeError mid-parse.
        """
        stats_store = getattr(self, "parser_stats", None)
        if stats_store is None:
            stats_store = {}
            self.parser_stats = stats_store  # type: ignore[attr-defined]
        stats = stats_store.setdefault(
            job_name, {"success": 0, "fail": 0, "last_error": ""}
        )
        try:
            yield
            stats["success"] = int(stats.get("success", 0)) + 1
        except Exception as err:  # noqa: BLE001
            stats["fail"] = int(stats.get("fail", 0)) + 1
            # class + status only — this dict is surfaced in diagnostics, and a raw
            # str(err) can carry a VIN-path URL / response body.
            _st = getattr(err, "status", None)
            stats["last_error"] = (
                f"{type(err).__name__}" + (f" (HTTP {_st})" if _st else "")
            )
            raise

    def _note_parser_job(self, job_name: str, *, present: bool) -> None:
        """v2.8.0 quick win D — record sub-job presence in ``parser_stats``.

        Companion to ``_parser_job``. Used for the selectivestatus family
        of jobs where one HTTP call returns many sub-blocks (charging,
        climatisation, oilLevel, tyrePressure, auxiliaryHeating,
        door_lock, service_care). Each brand parser calls this once
        per logical sub-job after probing the expected top-level key:
        ``present=True`` when the backend shipped the block,
        ``present=False`` when the block is missing or the wrong shape.
        Lets the diagnostics export show "which sub-job stopped flowing"
        without forcing huge with-block indentation diffs in the existing
        defensively-parsed ``_parse_status`` methods.

        Same defensive-getattr as ``_parser_job``: tolerate clients
        instantiated via ``__new__`` in unit tests.
        """
        stats_store = getattr(self, "parser_stats", None)
        if stats_store is None:
            stats_store = {}
            self.parser_stats = stats_store  # type: ignore[attr-defined]
        stats = stats_store.setdefault(
            job_name, {"success": 0, "fail": 0, "last_error": ""}
        )
        if present:
            stats["success"] = int(stats.get("success", 0)) + 1
        else:
            stats["fail"] = int(stats.get("fail", 0)) + 1
            if not stats.get("last_error"):
                stats["last_error"] = "sub-job absent in selectivestatus response"

    def _val(self, data: dict[str, Any], *path: str, default: Any = None) -> Any:
        """Safe nested dict access. _val(d, 'a', 'b', 'c') → d['a']['b']['c']."""
        node: Any = data
        for key in path:
            if not isinstance(node, dict):
                return default
            node = node.get(key, default)
            if node is None:
                return default
        return node
