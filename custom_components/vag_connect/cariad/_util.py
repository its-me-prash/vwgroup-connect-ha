# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure helpers usable from both the API client layer and the HA layer."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import urlsplit

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# MyŠkoda Android app identity (#2284)
# ---------------------------------------------------------------------------
# RE'd from the MyŠkoda APK (8.19.0, versionCode 261106003; the same set is in
# 8.16.0 br0/b.smali and 8.18.0). The app's OkHttp clients — both the
# authenticated "[bff-api-auth]" one and the "[bff-api-no-auth]" one used for
# the token exchange — attach this identity on EVERY request via the ``ni0``
# interceptor. We send it on the two mysmob calls where looking like the app
# matters: the key-management route (create/list/delete) and the token exchange
# / refresh. Every value is client-generated (the installation id is a local
# UUID, not a server-registered one; traceparent is random per request), so we
# reproduce it exactly. Kept here, not in a client module, so the API layer
# (skoda.py) and the auth layer (idk.py) share ONE definition.
SKODA_APP_VERSION_NAME = "8.19.0"
SKODA_APP_VERSION_CODE = "261106003"
SKODA_APP_USER_AGENT = (
    f"MySkoda/Android/{SKODA_APP_VERSION_NAME}/{SKODA_APP_VERSION_CODE}"
)

# Namespace for deriving the MyŠkoda installation id from the account. Fixed, so
# the value is reproducible; derived from a DNS-style name rather than a
# hand-written literal.
_SKODA_INSTALL_NS = uuid.uuid5(uuid.NAMESPACE_DNS, "skoda-install.vagconnect.local")


def skoda_install_id(account: str | None) -> str:
    """A stable MyŠkoda ``X-APP-INSTALLATION-ID`` for one account.

    The real app persists ONE locally-generated id and sends it on authorize,
    exchange, refresh and key-management alike. We cannot persist one here
    cheaply (the login runs in a throw-away config-flow client, the polling in a
    separate coordinator client, and both are rebuilt on every restart), so we
    reproduce the *one-stable-id* property deterministically instead: a UUIDv5 of
    the account. Both clients derive the same value from the same account, and it
    survives a restart — unlike a per-process ``uuid4`` which would look like a
    new device install on every reload. The account is one-way hashed into the
    UUID (not recoverable) and the id only ever goes to the mysmob backend, which
    already knows the account. Falls back to a random id when no account is given
    (e.g. a test double)."""
    acct = str(account or "").strip().lower()
    if not acct:
        return str(uuid.uuid4())
    return str(uuid.uuid5(_SKODA_INSTALL_NS, acct))


def skoda_app_identity_headers(
    language: str | None = None,
    country: str | None = None,
    install_id: str | None = None,
) -> dict[str, str]:
    """The MyŠkoda app's app-identity header set (``ni0``), byte-for-byte.

    ``language``/``country`` mirror the app's ``Locale.getLanguage()`` /
    ``getCountry()``: language is normalised to the ISO-639-1 lower-case
    2-letter form (a region subtag is dropped, e.g. ``en-GB`` → ``en``),
    country to ISO-3166-1 alpha-2 upper-case; each falls back to a valid
    default (``en`` / ``DE``) when absent or malformed, exactly as the old
    key-route code did. ``install_id`` should be a stable id shared across the
    account's calls (see :func:`skoda_install_id`); when omitted a fresh random
    one is generated. ``traceparent`` is a fresh random W3C value per call, as
    the app's interceptor emits.
    """
    lang = str(language or "").replace("_", "-").split("-", 1)[0].strip().lower()
    if len(lang) != 2 or not lang.isalpha():
        lang = "en"
    ctry = str(country or "").strip().upper()
    if len(ctry) != 2 or not ctry.isalpha():
        ctry = "DE"
    iid = str(install_id or "").strip() or str(uuid.uuid4())
    return {
        "User-Agent": SKODA_APP_USER_AGENT,
        "X-APP-VERSION-NAME": SKODA_APP_VERSION_NAME,
        "X-APP-VERSION-CODE": SKODA_APP_VERSION_CODE,
        "X-APP-PLATFORM": "Android",
        "X-APP-INSTALLATION-ID": iid,
        "X-DEVICE-LANGUAGE": lang,
        "X-DEVICE-COUNTRY": ctry,
        "traceparent": f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-00",
    }

# #2096 — an own SoC capture time later than the poll by more than this is no
# evidence (a car clock that jumped ahead). Without the limit, one such time in
# the cache would refuse every later reading until the real time passed it.
# Shared by the EU Data Act parser and vehicle_cache.reconcile.
SOC_TS_FUTURE_MARGIN_S = 10 * 60


def host_in_domains(host: str | None, *domains: str) -> bool:
    """True iff ``host`` IS one of ``domains`` or a true subdomain of one.

    A boundary check, never a substring test. ``"vwgroup.io" in domain`` admits
    ``vwgroup.io.attacker.com``, which is the shape #632 was filed about, and
    it also admits ``evil-vwgroup.io`` — both are foreign hosts that read as
    ours. Only an exact match or a dot-separated suffix counts.

    A leading dot is stripped, because that is how a cookie domain is written.
    """
    h = (host or "").strip().lstrip(".").lower().rstrip(".")
    if not h:
        return False
    for raw in domains:
        d = (raw or "").strip().lstrip(".").lower().rstrip(".")
        if d and (h == d or h.endswith("." + d)):
            return True
    return False


def is_https_on_domains(url: str | None, *domains: str) -> bool:
    """True iff ``url`` is https AND its host passes :func:`host_in_domains`.

    For pinning a request target that was named by a remote party. Both halves
    matter: the scheme stops a downgrade to cleartext (or to ``file:``), and the
    host check stops the request going somewhere we never meant to talk to.
    """
    if not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and host_in_domains(parts.hostname, *domains)


# ─────────────────────────────────────────────────────────────────────────────
# v1.10.1 — Defensive coding helpers (Issue #58, Phase 2).
#
# Three pure conversion helpers that NEVER raise. They're consumed by the
# brand parsers in places where a single malformed API value used to take
# down the whole vehicle's poll. The pattern documented in
# `skodaconnect/myskoda` issues #503 (CHARGING_INTERRUPTED), #207
# (NOT_ACTIVATED) and PR #565 (NO_UPDATE_AVAILABLE) — VAG ships new enum
# values without warning and integrations that don't tolerate them break
# overnight.
# ─────────────────────────────────────────────────────────────────────────────


def first_not_none(*values: Any) -> Any:
    """The first value that is not ``None``.

    The brand parsers read the same reading under several spellings and used
    ``a or b or c`` to take whichever answered. That chain skips a legitimate
    zero, and zero is exactly the value that matters most: a service interval
    of 0 km means DUE NOW, an empty tank reports 0 km of range, a flat battery
    reports 0 %, and 0 degrees is an ordinary winter morning. Every one of
    those used to fall through to the next spelling and, finding nothing,
    arrive as "no reading at all" - so the sensor vanished at the precise
    moment it was worth looking at.

    Only ``None`` means absent here. ``0``, ``0.0``, ``""`` and ``False`` are
    answers and are returned as given.
    """
    for value in values:
        if value is not None:
            return value
    return None


def safe_int(value: Any, default: int | None = None) -> int | None:
    """Convert ``value`` to int or return ``default``.

    Accepts:
    - int, bool (Python bool is int subclass — preserved)
    - float (truncated)
    - str (numeric or numeric-with-whitespace)

    Returns ``default`` for None, empty strings, non-numeric strings,
    dicts, lists or any TypeError/ValueError. Never raises.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            return int(value)
        except (OverflowError, ValueError):
            return default
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return default
        try:
            return int(stripped)
        except ValueError:
            try:
                return int(float(stripped))
            except (ValueError, OverflowError):
                return default
    return default


def safe_float(value: Any, default: float | None = None) -> float | None:
    """Convert ``value`` to float or return ``default``. Never raises."""
    if value is None:
        return default
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (OverflowError, ValueError):
            return default
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return default
        try:
            return float(stripped)
        except ValueError:
            # v1.20.2 — locale-comma fallback. Skoda has shipped
            # ``"21,5"`` (comma decimal, EU locale formatting) on EU
            # accounts at least once historically. v1.10.1 #58 docs
            # claimed safe_float handles this but the original code
            # only accepted dot-decimal — locale-comma silently
            # returned default. Try once more with comma → dot.
            if "," in stripped:
                try:
                    return float(stripped.replace(",", ".", 1))
                except ValueError:
                    return default
            return default
    return default


def safe_enum(
    value: Any,
    known_values: Iterable[str],
    *,
    log_name: str = "enum",
    default: str | None = None,
    case_insensitive: bool = True,
) -> str | None:
    """Return ``value`` if it's in ``known_values``, else log + return default.

    Forward-compatibility shield against unannounced VAG backend changes.
    Every brand has shipped at least one new enum value mid-release
    (myskoda #503 CHARGING_INTERRUPTED, #207 NOT_ACTIVATED, PR #565
    NO_UPDATE_AVAILABLE). Without tolerance the integration crashes
    until we publish a hotfix; with tolerance the entity just shows
    ``unknown`` and the user keeps everything else.

    Args:
        value: The string the API returned. Non-strings are coerced
            via ``str()`` before comparison.
        known_values: Iterable of allowed strings. Performance-wise it's
            converted to a frozenset internally, so callers can pass any
            iterable shape (list, tuple, set, generator).
        log_name: Used in the warning log message — pass the field name
            (e.g. ``"charging_state"``) so the log line is actionable.
        default: Returned when ``value`` is None/empty or unknown.
        case_insensitive: When True (default), ``value`` is compared
            case-insensitively but the *original* string is returned on
            match. The CARIAD BFF mostly returns SCREAMING_SNAKE so
            mixed-case responses from a future firmware should still
            classify correctly.

    Returns:
        The original ``value`` if known, otherwise ``default``.
    """
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    if case_insensitive:
        upper = text.upper()
        known_upper = {k.upper() for k in known_values}
        if upper in known_upper:
            return text
    elif text in set(known_values):
        return text
    _LOGGER.warning(
        "vag_connect: unknown %s value %r — keeping vehicle reachable, "
        "Vehicle Data Scout will surface it on next poll. "
        "Please open a GitHub issue with the masked log line.",
        log_name, text,
    )
    return default


# Connection-state thresholds (v1.8.12 — Multi-Brand Connection-State).
# Derived from `homeassistant-myskoda` issues #751 and #731 + verified
# against `skodaconnect/myskoda` PR #536 (pattern bestätigt).
#   age < 30 min  → "online"   (live, just heard from the car)
#   age < 24 h    → "standby"  (asleep but reachable via /wakeup)
#   age >= 24 h   → "offline"  (12V flat / underground / service)
_CONNECTION_ONLINE_THRESHOLD_S = 1800
_CONNECTION_STANDBY_THRESHOLD_S = 86400


def safe_get(
    data: Any,
    path: str,
    default: Any = None,
) -> Any:
    """v2.2.0 — Defensive dot-path nested accessor with list-index support.

    Replaces unsafe ``resp['a']['b'][0]['c']`` patterns that crash on
    MY26 schema rotations (where the backend silently changes a dict to
    a list, drops a key, or returns an empty/None container).

    Path syntax::

        "a.b.c"          → data["a"]["b"]["c"]
        "a.b[0]"         → data["a"]["b"][0]
        "a.b[0].c"       → data["a"]["b"][0]["c"]
        "doors[2].lock"  → data["doors"][2]["lock"]

    Returns ``default`` for ANY of: missing key, wrong type, list-index
    out of range, None encountered mid-traversal, list-index applied to
    non-list. Never raises.

    Use cases (closes VW HA #922, pycupra #76, audi #686 bug-classes):
    - ``safe_get(access, "doors[0].status[0].value")``
    - ``safe_get(charging, "rates[0].chargeRate_kmph", default=0)``

    Args:
        data: Any JSON-shaped object (dict, list, or scalar). Strings
            and primitives short-circuit immediately to ``default``.
        path: Dot-separated path. Bracket-numbered indices are parsed
            inline (``a.b[0].c`` is parsed as ``a → b → [0] → c``).
        default: Returned on any failure. ``None`` is the sane default
            because all our consumers already test ``if x is not None``.

    Sheldon-pedantry note: this is intentionally NOT a full JSONPath
    implementation. We support exactly what our parsers need —
    dot-path + integer-list-index — and nothing else, so the audit
    surface stays one screen of code.
    """
    if not path:
        return data
    # Split "a.b[0].c" → ["a", "b[0]", "c"] then per-segment handle [N]
    node: Any = data
    for raw_segment in path.split("."):
        if node is None:
            return default
        # Detect optional list-index suffix: "b[0]" → key="b", idx=0
        idx: int | None = None
        key = raw_segment
        if "[" in raw_segment and raw_segment.endswith("]"):
            try:
                bracket_start = raw_segment.index("[")
                key = raw_segment[:bracket_start]
                idx_str = raw_segment[bracket_start + 1:-1]
                idx = int(idx_str)
            except (ValueError, IndexError):
                return default
        # Dict-key step (skip when segment is bare-index like "[0]")
        if key:
            if not isinstance(node, dict):
                return default
            node = node.get(key)
            if node is None:
                return default
        # List-index step
        if idx is not None:
            if not isinstance(node, list) or not (-len(node) <= idx < len(node)):
                return default
            node = node[idx]
    return node if node is not None else default


def json_safe_dict(obj: dict[str, Any]) -> dict[str, Any]:
    """v2.2.0 — Typed wrapper for ``json_safe`` when input + output are both dicts.

    Exists to satisfy mypy strict ``--warn-return-any`` at call sites
    that need ``dict[str, Any]`` rather than ``Any``. Most
    ``extra_state_attributes`` methods declare ``dict[str, Any] | None``
    return and need this typed shape.
    """
    result = json_safe(obj)
    assert isinstance(result, dict)
    return result


def json_safe(obj: Any) -> Any:
    """v2.2.0 — Recursively convert ``obj`` to a JSON-serialisable shape.

    Closes the bug-class that hit Skoda PR #1090: ``extra_state_attributes``
    silently broke MQTT statestream, recorder + REST API when an entity
    exposed a ``datetime``, ``dataclass`` instance, ``set`` or any other
    non-JSON-native Python type. HA's frontend renders the attribute as
    ``unknown`` and the recorder logs a TypeError every poll.

    Conversion rules:
    - ``datetime`` / ``date`` → ISO 8601 string (UTC-suffixed when tz-aware)
    - ``timedelta``           → total seconds (float)
    - ``set`` / ``frozenset`` → sorted ``list``
    - ``bytes`` / ``bytearray`` → ``utf-8`` string, or hex if decode fails
    - dataclass instance → recursive ``asdict`` then re-process
    - ``dict``            → keys coerced to str, values processed
    - ``list`` / ``tuple`` → recursively processed
    - Everything else (str/int/float/bool/None) → passed through

    Never raises. On any unexpected error, falls back to ``str(obj)`` so
    the entity still updates rather than going ``unknown``.

    Usage in entity classes::

        @property
        def extra_state_attributes(self) -> dict[str, Any] | None:
            attrs = {"last_seen_at": self._vehicle.get("last_seen_at"), ...}
            return json_safe_dict(attrs)  # use typed wrapper for mypy
    """
    import dataclasses  # noqa: PLC0415 — local to keep _util import-light
    from datetime import date, timedelta  # noqa: PLC0415

    try:
        if obj is None or isinstance(obj, (str, int, float, bool)):
            return obj
        if isinstance(obj, datetime):
            # datetime → ISO 8601 with tz-suffix preserved
            return obj.isoformat()
        if isinstance(obj, date):
            return obj.isoformat()
        if isinstance(obj, timedelta):
            return obj.total_seconds()
        if isinstance(obj, (set, frozenset)):
            return sorted(
                (json_safe(item) for item in obj),
                key=lambda x: str(x),
            )
        if isinstance(obj, (bytes, bytearray)):
            try:
                return bytes(obj).decode("utf-8")
            except UnicodeDecodeError:
                return bytes(obj).hex()
        if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
            return json_safe(dataclasses.asdict(obj))
        if isinstance(obj, dict):
            return {str(k): json_safe(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [json_safe(item) for item in obj]
        # Unknown type — fallback to repr-string so we never crash
        return str(obj)
    except Exception as exc:  # noqa: BLE001 — defensive guarantee
        # Class only, not exc_info — json_safe walks diagnostics objects that may
        # hold secrets; a serialization traceback must not surface their values.
        _LOGGER.debug(
            "json_safe: fallback for %s (%s)",
            type(obj).__name__, type(exc).__name__,
        )
        return str(obj)


def mask_vin(vin: str | None) -> str:
    """Return a privacy-safe VIN representation for logs and diagnostics.

    Keeps the last 6 characters (enough for support to disambiguate vehicles
    on a single account) and drops the rest. A VIN ties to registration,
    insurance and ownership records, so full VINs must never end up in
    GitHub issues, public diagnostics or third-party log forwarders.
    """
    if not vin:
        return "***"
    if len(vin) <= 6:
        return f"***{vin}"
    return f"***{vin[-6:]}"


def hash_vin(vin: str | None) -> str:
    """Stable, non-reversible name for a VIN, for use in a path or a URL.

    ``mask_vin`` above is for text a human reads. This is for a filename a
    machine builds, and that is a different job: the render-image cache
    directory is web-served and the file's URL is published as an entity
    attribute, so a filename is not a private place.

    Not a secret, and worth stating rather than implying: a VIN is structured,
    so a short digest of one could be brute-forced by somebody who already
    suspects a particular vehicle. What this defeats is reading the value
    straight off a path.

    ``cariad/dataset_archive.py`` made exactly this trade for its directory
    names, with the same reasoning, and the rule was never carried across to
    the image cache. This function is that rule in one place instead of two.
    """
    return hashlib.sha256((vin or "").encode("utf-8")).hexdigest()[:16]


def mask_email(value: str | None) -> str:
    """Return a privacy-safe account/email representation for logs.

    ``user@example.com`` → ``u***@***.com``; a value without an ``@`` is
    treated as an opaque username and reduced to ``u***``. The account
    identifier ties a log line to a real person, so it must never appear
    verbatim in logs or forwarded diagnostics (#709).
    """
    if not value:
        return "***"
    local, sep, domain = value.partition("@")
    if not sep or not local:
        return f"{value[:1]}***"
    tld = domain.rpartition(".")[2] if "." in domain else "***"
    return f"{local[:1]}***@***.{tld}"


# ─────────────────────────────────────────────────────────────────────────────
# OAuth / token-endpoint error codes — one guarded reader for every auth module.
#
# Two separate copies of this used to exist, with different safety properties.
# The older one read only ``error`` and returned its value unbounded, while
# three call sites interpolate the result straight into an AuthenticationError
# message — which Home Assistant shows and testers paste into public issues. A
# redaction helper that drops the body but passes one of its fields through
# verbatim only looks safe.
#
# Which key actually carries the code was counted across the archived captures
# rather than taken from RFC 6749: ``errorCode`` 90 occurrences
# (INVALID_REQUEST 50, USER_NOT_AUTHORIZED 20, METHOD_NOT_ALLOWED 15,
# RS.security.9007, …) against 18 for the spec's own ``error``. Reading only the
# spec key returns nothing on most real bodies.
_OAUTH_ERR_KEYS = ("error", "errorCode")

# The shapes these backends actually write: SCREAMING_SNAKE, dotted
# (``RS.security.9007``) and — once — spaced (``invalid assertion headers``).
# Space is allowed, bounded by the per-token cap below.
_OAUTH_ERR_RE = re.compile(r"^[A-Za-z0-9_.\- ]{1,40}$")

# No real error word is this long; a JWT segment, a hex blob or a base64 run
# always is. This is what stops a free-text field carrying a secret out.
_OAUTH_ERR_MAX_TOKEN = 24


def retry_after_seconds(headers: Any) -> int | None:
    """``Retry-After`` from ONE response, in seconds, or None.

    Lives here because two channels need it and only one had it: the app
    backend parsed it (#1850) while the EU Data Act portal path ignored it
    entirely, so a portal 429 cost a whole poll instead of a short wait. One
    implementation, two callers; ``CariadBaseClient._retry_after_seconds``
    stays a staticmethod delegating to this, because a test pins that shape on
    purpose — it must not be able to read remembered state.

    Only the delta-seconds form is honoured. RFC 9110 also allows an HTTP-date,
    and a half-parsed date is worse than no value: an unparsed header leaves
    whatever backoff the caller already has in charge.
    """
    raw = headers.get("Retry-After") if headers is not None else None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text.isdigit():
        return None
    return int(text)


def safe_error_token(value: object) -> str:
    """*value* if it is shaped like an error code, else ``""``.

    The single shape gate for every upstream-supplied error label that reaches a
    message a user can see and paste: a token-endpoint ``error``/``errorCode``,
    and an ``error`` query parameter on a login redirect. Those are
    upstream-controlled free text, so the gate is deliberately narrow — a JWT
    segment, a hex blob or a sentence carrying an identifier all fail it, while
    the shapes these backends really use (SCREAMING_SNAKE, dotted, and the one
    spaced value in the archive) pass.
    """
    if not isinstance(value, str) or not _OAUTH_ERR_RE.match(value):
        return ""
    if any(len(tok) > _OAUTH_ERR_MAX_TOKEN for tok in value.split()):
        return ""
    return value


def oauth_error_code(body: str) -> str:
    """The upstream error code from a token-endpoint error body, or ``""``.

    Returns only a value shaped like an error code, so the result is always safe
    to put in a message a user can see and copy. ``error_description`` is never
    read: it is free text and echoes request content back.
    """
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    for key in _OAUTH_ERR_KEYS:
        code = safe_error_token(parsed.get(key))
        if not code:
            continue
        # Observed as "0"/"1" on some bodies — a number carries no diagnosis.
        if code.strip(".-").isdigit():
            continue
        return code
    return ""


def oauth_error_label(body: str) -> str:
    """``oauth_error_code`` for message interpolation — always printable.

    Keeps the distinction the Porsche messages already drew: a body that is not
    JSON at all means the gateway answered instead of the backend (an HTML error
    page), which is a different diagnosis from JSON that simply carries no
    usable code.
    """
    code = oauth_error_code(body)
    if code:
        return code
    try:
        json.loads(body)
    except (ValueError, TypeError):
        return "non-JSON body"
    return "no usable error code"


def compute_connection_state(
    *sub_objects: Any,
    timestamp_keys: tuple[str, ...] = ("carCapturedTimestamp",),
) -> tuple[str | None, datetime | None]:
    """Derive ``(connection_state, last_seen_at)`` from sub-object timestamps.

    The mysmob (Škoda), OLA (SEAT/CUPRA) and CARIAD-BFF (VW/Audi) backends
    all decorate every status sub-object with a ``carCapturedTimestamp``
    that records *when the vehicle itself last reported the data* — not
    when we polled the backend. Different sub-objects update independently
    (charging publishes more frequently than door state), so the freshest
    timestamp across all sub-objects wins.

    Pattern source: `skodaconnect/myskoda` PR #536
    (`process_charging_event` compares an event timestamp against the API
    snapshot's `carCapturedTimestamp`; older events are ignored). Our
    semantics: the freshest timestamp determines the *vehicle's*
    connection state, regardless of which sub-system produced it.

    Defensive against:

    - sub-objects that are exceptions (asyncio.gather with
      ``return_exceptions=True``)
    - sub-objects that are not dicts
    - missing timestamp fields (myskoda PR #565 confirms this is allowed —
      ``SoftwareStatus.NO_UPDATE_AVAILABLE`` doesn't include
      ``carCapturedTimestamp``)
    - corrupt ISO strings (``ValueError`` swallowed, sub-object skipped)

    Returns ``(None, None)`` if no usable timestamp is found anywhere —
    callers must NOT fabricate a value (Hard Rule #8). The
    ``connection_state`` sensor will simply read ``None`` and HA renders
    it as "unknown".

    Args:
        *sub_objects: Any number of dict / Exception / None values from
            ``asyncio.gather(..., return_exceptions=True)``.
        timestamp_keys: Override the field names to look for. Default
            covers the common ``carCapturedTimestamp``. Add
            ``"capturedAt"`` etc. for backends that diverge.

    Returns:
        Tuple ``(connection_state, last_seen_at)``:

        - ``connection_state``: "online" / "standby" / "offline" / None
        - ``last_seen_at``: datetime (UTC) of the freshest timestamp, or None
    """
    def _extract_timestamps(node: Any) -> list[datetime]:
        """Recursively walk dicts and lists, collecting any datetime that
        sits under one of ``timestamp_keys``.

        VW EU CARIAD-BFF nests deeper than Škoda mysmob:
        ``selectivestatus`` returns
        ``{access: {accessStatus: {value: {carCapturedTimestamp: ...}}}}``
        verified live in `upstream/volkswagencarnet` issue #921.
        Škoda mysmob returns the timestamp at top-level
        ``{carCapturedTimestamp: ..., ...}``. SEAT/CUPRA OLA mostly
        top-level too. The recursive walk handles all three without
        per-brand path lists.

        Accepts both ISO strings (Škoda, OLA) and pre-parsed
        ``datetime`` objects (volkswagencarnet's lib does the conversion
        before storing).
        """
        out: list[datetime] = []
        if isinstance(node, dict):
            for k, val in node.items():
                if k in timestamp_keys:
                    if isinstance(val, datetime):
                        out.append(val if val.tzinfo else val.replace(tzinfo=timezone.utc))
                    elif isinstance(val, str):
                        try:
                            ts = datetime.fromisoformat(val.replace("Z", "+00:00"))
                            out.append(ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc))
                        except ValueError:
                            pass
                else:
                    out.extend(_extract_timestamps(val))
        elif isinstance(node, list):
            for item in node:
                out.extend(_extract_timestamps(item))
        return out

    # v2.12.0 (myskoda PR #581 / HA #1105) — guard against future-dated
    # timestamps from broken vehicle OCU clocks. Real-world cars have
    # been observed reporting carCapturedTimestamp years in the future
    # (e.g. 2079), which would otherwise become the "freshest" timestamp
    # and pin connection_state to "online" forever with a nonsense
    # last_seen_at. Discard anything beyond a 5-minute clock-skew window.
    now = datetime.now(tz=timezone.utc)
    max_acceptable = now.timestamp() + 300

    latest_ts: datetime | None = None
    for sub in sub_objects:
        if isinstance(sub, BaseException):
            continue
        for ts in _extract_timestamps(sub):
            if ts.timestamp() > max_acceptable:
                continue  # future-dated → broken OCU clock, ignore
            if latest_ts is None or ts > latest_ts:
                latest_ts = ts

    if latest_ts is None:
        return None, None

    age_s = (now - latest_ts).total_seconds()
    if age_s < _CONNECTION_ONLINE_THRESHOLD_S:
        return "online", latest_ts
    if age_s < _CONNECTION_STANDBY_THRESHOLD_S:
        return "standby", latest_ts
    return "offline", latest_ts


# v2.2.1 Phase 8 PR #5 — cross-brand `car_type` derivation helper.
#
# Skoda (Phase 8 PR #1) and VW EU/Audi (Phase 8 PR #2) read `car_type`
# directly from the backend (`driving-range.carType` / `measurements.
# fuelLevelStatus.value.carType`). CUPRA/SEAT, Porsche, VW NA don't
# expose a direct field — but we can DERIVE it from the existing
# parsed data (`has_battery`, `has_combustion`, `primary_engine_type`).
#
# Derivation rules (order matters):
#   1. has_battery + has_combustion → "hybrid"
#   2. has_battery only → "electric"
#   3. has_combustion only → derive from primary_engine_type:
#      "DIESEL" / "diesel" → "diesel"
#      "PETROL" / "GASOLINE" / "gasoline" → "gasoline"
#      anything else → leave None (don't guess)
#   4. neither flag set → leave None (insufficient signal)
#
# Defensive: NEVER overwrites a directly-read value. Only assigns
# when `d.car_type` is currently None. This way Skoda/VW EU/Audi
# users keep their authoritative backend value; CUPRA/SEAT/Porsche/
# VW NA users get the derived value.
def derive_car_type_if_missing(d: Any) -> None:
    """Cross-brand `car_type` derivation. Assigns ``d.car_type`` only
    when currently None; never overwrites a directly-read value.

    Safe to call at the end of any brand parser — pure-function on
    already-populated dataclass fields, never raises.
    """
    if getattr(d, "car_type", None) is not None:
        return  # already set by direct backend read — don't overwrite
    has_bat = bool(getattr(d, "has_battery", False))
    has_comb = bool(getattr(d, "has_combustion", False))
    if has_bat and has_comb:
        d.car_type = "hybrid"
        return
    if has_bat:
        d.car_type = "electric"
        return
    if has_comb:
        pet = (getattr(d, "primary_engine_type", None) or "").lower()
        if "diesel" in pet:
            d.car_type = "diesel"
        elif "petrol" in pet or "gasoline" in pet:
            d.car_type = "gasoline"
        # else: don't guess (could be CNG/LPG/H2 etc — wait for
        # explicit backend field or scout report)
    # neither flag set: insufficient signal, leave None


# ─────────────────────────────────────────────────────────────────────────────
# v2.8.0 — Brake service + preferred workshop helpers (Quick Win C).
#
# Two pure conversion helpers shared across brand parsers:
#
# 1. ``days_or_date_to_iso`` accepts the THREE shapes the CARIAD BFF + Skoda
#    mysmob + OLA backends ship for service due-dates:
#      - int / float "N" — N days from now (CARIAD BFF + Skoda)
#      - "2026-06-15" / "2026-06-15T08:30:00Z" — ISO 8601 (OLA + some Skoda)
#      - "15.06.2026" — EU dd.mm.yyyy (legacy SEAT/CUPRA OLA on some
#        firmwares + dealer-portal exports)
#    Returns a tz-aware ISO 8601 UTC string anchored at midnight when the
#    source was a day-offset, otherwise the source datetime passed through
#    normalised to UTC. None for any malformed input.
#
# 2. ``normalize_workshop_string`` trims + collapses whitespace + drops empty.
#    Backends ship workshop strings with stray double-spaces (city-zip
#    template glue) and trailing newlines (HTML scraper provenance). Pure
#    str.strip() leaves the internal mess; explicit collapsing keeps the
#    sensor state predictable.
# ─────────────────────────────────────────────────────────────────────────────


def days_or_date_to_iso(value: Any) -> str | None:
    """Convert backend service-due value to ISO 8601 UTC string.

    Accepts:
      - int / float / numeric str  → today + N days at 00:00 UTC
      - ISO 8601 date / datetime str → normalised to UTC ISO 8601
      - EU dd.mm.yyyy str → midnight UTC ISO 8601

    Returns None for None / empty / malformed inputs. Never raises.

    Used by the brake-service parsers (v2.8.0) so a HA TIMESTAMP sensor
    can render the value as a relative date regardless of which shape
    the brand backend happens to ship.
    """
    if value is None:
        return None
    # Numeric (int / float / bool) — treat as day offset from today.
    if isinstance(value, bool):
        # Booleans are int subclass — guard against True/False being
        # interpreted as 1/0 day offsets, which is meaningless here.
        return None
    if isinstance(value, (int, float)):
        try:
            days = int(value)
        except (OverflowError, ValueError):
            return None
        if days < -36500 or days > 36500:
            # ~100y sanity bound — backend ships nonsense ints during
            # error-envelope conditions (-2147483648 etc).
            return None
        anchor = datetime.now(tz=timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        from datetime import timedelta  # noqa: PLC0415
        return (anchor + timedelta(days=days)).isoformat()
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        # Numeric string — recurse into the int branch.
        try:
            as_int = int(stripped)
        except ValueError:
            pass
        else:
            return days_or_date_to_iso(as_int)
        # EU dd.mm.yyyy (legacy OLA + dealer-portal exports).
        if "." in stripped and "/" not in stripped and len(stripped) <= 10:
            parts = stripped.split(".")
            if len(parts) == 3 and all(p.isdigit() for p in parts):
                day_s, month_s, year_s = parts
                try:
                    dt = datetime(
                        int(year_s), int(month_s), int(day_s),
                        tzinfo=timezone.utc,
                    )
                except ValueError:
                    return None
                return dt.isoformat()
        # ISO 8601 — accept "YYYY-MM-DD" or full datetime, with
        # optional trailing Z. fromisoformat in Python 3.10 cannot
        # parse "Z" directly, so swap to "+00:00" defensively.
        candidate = stripped.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    return None


def normalize_workshop_string(value: Any) -> str | None:
    """Trim + collapse whitespace + drop empty strings.

    Backends ship workshop strings with stray double-spaces and
    trailing newlines depending on whether the upstream is a phone-
    number field (Skoda mysmob), a multi-line concatenated address
    (OLA dealer-card), or an HTML-scraped portal label. The HA state
    machine renders the value verbatim, so collapse here before the
    user ever sees it.

    Returns None when the input is None / not a string / empty after
    normalisation.
    """
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned or None


def compose_workshop_address(parts: Any) -> str | None:
    """Compose a single-line address from a dict of address parts.

    Accepts the typical Skoda / CARIAD-BFF / OLA shapes:
      {"street": "...", "houseNumber": "...", "postalCode": "...",
       "city": "...", "country": "..."}

    Returns a comma-joined string with whitespace normalised, or None
    when no string parts are present. Defensive: any non-dict input
    (incl. None) returns None.
    """
    if not isinstance(parts, dict):
        return None
    # Preferred field: a backend-provided full string overrides
    # composition (Skoda v3 ships ``formattedAddress`` on some
    # variants since 2026-Q2).
    full = parts.get("formattedAddress") or parts.get("formatted")
    if isinstance(full, str) and full.strip():
        return normalize_workshop_string(full)
    street = parts.get("street") or parts.get("streetName") or ""
    house = parts.get("houseNumber") or parts.get("number") or ""
    line1 = f"{street} {house}".strip() if street or house else ""
    zip_code = parts.get("postalCode") or parts.get("zip") or ""
    city = parts.get("city") or parts.get("town") or ""
    line2 = f"{zip_code} {city}".strip() if zip_code or city else ""
    country = parts.get("country") or parts.get("countryCode") or ""
    components = [c for c in (line1, line2, country) if isinstance(c, str) and c.strip()]
    if not components:
        return None
    return normalize_workshop_string(", ".join(components))


def workshop_phone_from_contact(contact: Any) -> str | None:
    """Extract a phone number from a contact dict.

    Accepts the typical shapes:
      {"phone": "..."}
      {"phoneNumber": "..."}
      {"telephone": "..."}
      {"phones": ["..."]}

    Returns the first non-empty string found, with whitespace
    normalised. None on miss.
    """
    if not isinstance(contact, dict):
        return None
    for key in ("phone", "phoneNumber", "telephone", "tel"):
        candidate = contact.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return normalize_workshop_string(candidate)
    phones = contact.get("phones")
    if isinstance(phones, list):
        for entry in phones:
            if isinstance(entry, str) and entry.strip():
                return normalize_workshop_string(entry)
            if isinstance(entry, dict):
                num = entry.get("number") or entry.get("value")
                if isinstance(num, str) and num.strip():
                    return normalize_workshop_string(num)
    return None


# ─────────────────────────────────────────────────────────────────────────────
# v3.0.2 (#1104) — no-reading sentinels on charge/plug STATE strings.
#
# Every brand backend has a token that means "no reading right now" rather than
# an actual state, and each channel spells it differently: the EU Data Act
# portal ships ``CHARGE_TYPE_INVALID``, the CARIAD BFF a bare ``invalid``, and
# the BFF additionally uses ``unsupported`` for a capability the car lacks.
# Surfacing any of them writes a phantom state into Recorder — @Lagaff86's
# e-tron GT logged 90 ``invalid`` episodes, most of them a clean
# ``off -> invalid -> off`` while parked and not charging.
#
# The parsers used to screen these ad hoc: ``vw_eu`` did it for plug and
# climatisation state but not for charge type, ``_eu_data_act`` had its own set
# that was missing ``unsupported``, and Škoda / SEAT / CUPRA screened nothing.
# This is the single shared definition all of them now use.
# ─────────────────────────────────────────────────────────────────────────────

CHARGE_STATE_SENTINELS: frozenset[str] = frozenset(
    {
        "invalid",
        "unavailable",
        "notavailable",
        "not_available",
        "unsupported",
        "error",
        "unknown",
    }
)


def drop_charge_sentinel(value: Any) -> Any:
    """``None`` when *value* is a backend no-reading sentinel, else *value*.

    Matches case-insensitively, and also matches a prefixed enum spelling by
    its trailing segment, so ``CHARGE_TYPE_INVALID`` is caught as well as a
    bare ``invalid``. ``CHARGE_TYPE_OFF`` is deliberately NOT a sentinel — "off"
    is a real charging type and is exactly what the reporter's car shows on
    either shoulder of an ``invalid`` episode.

    Non-string values pass through untouched, so a caller can wrap a lookup
    whose type it does not control.
    """
    if not isinstance(value, str):
        return value
    token = value.strip().lower()
    if token in CHARGE_STATE_SENTINELS:
        return None
    # Prefixed dialects (CHARGE_TYPE_INVALID, CHARGING_STATE_UNSUPPORTED, …).
    # Only the segment after the last underscore is tested, so a multi-word
    # sentinel that is itself underscored (``not_available``) still relies on
    # the whole-string test above rather than matching on ``available``.
    if "_" in token and token.rsplit("_", 1)[-1] in CHARGE_STATE_SENTINELS:
        return None
    return value


# ─────────────────────────────────────────────────────────────────────────────
# v3.0.2 (#1122) — implausible odometer sentinels.
#
# A Golf 8 mHeV surfaced 429_496_729 km — that is 0xFFFFFFFF / 10, the uint32
# "no value" sentinel scaled by the odometer field's 0.1 km unit. The EU Data Act
# path already drops the RAW 4294967295 (its ``_GLOBAL_SENTINELS`` set), but not
# the /10-scaled form, and none of the brand-backend odometer paths (vw_eu BFF,
# vw.de authproxy, Škoda, SEAT/CUPRA, Porsche, VW NA) screened it at all — the
# same write-path trap as the #1104 charge sentinel. One shared guard now wraps
# every odometer write so the path the reading arrives on no longer matters.
# ─────────────────────────────────────────────────────────────────────────────

# No connected passenger or commercial vehicle reaches this; anything at or above
# it is a backend sentinel, not a reading. The uint sentinels that surface here
# sit 200×+ above it (0xFFFFFFFF/10 = 429_496_729, 0xFFFFFFFF = 4_294_967_295,
# INT32_MAX = 2_147_483_647), so the ceiling catches them all with enormous
# headroom for a genuine high-mileage taxi or van. The 0xFFFF/10 = 6553.5 case is
# a plausible reading and is deliberately NOT screened.
_ODOMETER_CEILING_KM = 2_000_000.0


def drop_odometer_sentinel(value: Any) -> Any:
    """``None`` when *value* is an implausible odometer sentinel, else *value*.

    Screens a reading at or above a 2,000,000 km ceiling (and any negative),
    which catches the uint32 "no value" sentinel and its 0.1-km-scaled form
    (429_496_729) that #1122 surfaced, without touching a value any real vehicle
    could report. Non-numeric or unparseable values pass through untouched so a
    caller can wrap a lookup whose type it does not control, and the ORIGINAL
    object (not a coerced float) is returned on success so callers keep their
    own int/str type.
    """
    if value is None:
        return None
    num = safe_float(value)
    if num is None:
        return value  # not a number we can judge — leave it to the caller
    if num < 0 or num >= _ODOMETER_CEILING_KM:
        return None
    return value


# #2054 / #2072 — odometer plausibility ceiling, shared by the ingest guard in
# ``vehicle_cache`` and the live-over-batch odometer rule in ``_channel_merge``
# (kept here so neither imports the other). Rationale at the guard in
# ``vehicle_cache`` (_odometer_jump_note): BURST absorbs one short-interval
# drive, RATE bounds a sustained gap, ABS is the catastrophic ceiling used by
# the ingest guard only when no elapsed time can be established.
ODOMETER_BURST_KM = 800.0
ODOMETER_RATE_KM_PER_DAY = 1500.0
ODOMETER_ABS_JUMP_KM = 50_000.0


def odometer_jump_ceiling_km(elapsed_days: float) -> float:
    """Largest odometer rise (km) that is plausible after *elapsed_days*."""
    return ODOMETER_BURST_KM + ODOMETER_RATE_KM_PER_DAY * elapsed_days
