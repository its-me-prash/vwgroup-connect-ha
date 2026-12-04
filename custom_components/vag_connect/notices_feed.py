# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The signed notices feed: verify it, parse it, pick what applies.

#2303 — the project can publish a short list of notices (for example "5.9.1
fixes the broken sign-in, please update") that the integration shows as a
Repairs card. This module is the whole trust boundary for that list, and it is
deliberately free of Home Assistant imports: ``scripts/sign_notices.py`` runs
exactly this code on the maintainer's machine before it signs, so a payload the
integration would refuse can never be published by accident. The script adds
two rules of its own (characters assigned in Unicode 3.2, one form for
``expires``), so the result does not depend on the Python version an
installation runs.

What reaches Home Assistant has passed four gates, in this order:

1. ``verify_envelope``: an Ed25519 signature by a key listed in
   ``PUBLIC_KEYS``, over the exact payload bytes. Anything else is refused as a
   whole, so a tampered or truncated file changes nothing on any installation.
2. ``parse_payload``: strict JSON (no duplicate keys, no NaN), a fixed shape,
   at most ``MAX_NOTICES`` notices. One broken notice is dropped on its own;
   the others survive.
3. The text rules (``text_problem``): no links, images or HTML. Refused, in
   the text as written and in its NFKC form:

   - the characters ``[ ] < > { } & @ \\`` (markdown links and images, HTML
     and autolinks, placeholders, entities, mail autolinks, escapes);
   - ``://`` and ``www.`` in any letter case;
   - a line break, except in a description;
   - every character of the general categories Cc (control, except the line
     break), Cf (format), Co (private use), Cs (surrogate), Cn (unassigned),
     Zl (line separator) and Zp (paragraph separator);
   - every Default_Ignorable_Code_Point (``DEFAULT_IGNORABLE_RANGES``, from
     Unicode's DerivedCoreProperties), which covers the zero-width and
     direction marks, the variation selectors and the Hangul fillers;
   - U+2800 BRAILLE PATTERN BLANK, which looks like a space and is none.

   Combining marks (Mn, Mc) stay allowed: many scripts cannot be written
   without them. The Repairs dialog renders the description as markdown, so
   these rules are what keeps a notice from carrying a link. The one link a
   notice may carry is ``learn_more_url``, and only into this project's
   repository on github.com (``is_allowed_link``).
4. ``select``: only notices that have not expired and whose version and brand
   ranges contain this installation.

Error messages name the rule that failed and never quote the feed, so they can
be logged without logging what the feed said.
"""
from __future__ import annotations

import base64
import binascii
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import re
import unicodedata
from typing import Any
from urllib.parse import urlsplit

from awesomeversion import AwesomeVersion
from awesomeversion.exceptions import AwesomeVersionException
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

#: Key id -> base64 of the raw 32-byte Ed25519 public key. ``k1`` signs today;
#: ``k2`` is the standby whose private half is kept offline, so a lost or
#: revoked ``k1`` does not cut off installations that never update. Rotation
#: and revocation are described in docs/NOTICES.md.
PUBLIC_KEYS: dict[str, str] = {
    "k1": "KzSi3DYt7iJSEgHh3lVuk1lBPyMWF8e0eBcqos4NUiw=",
    "k2": "/EDIjWJTuyAWk0DHDV1JWMLCrdNP+NzJHjSn/oQK5ns=",
}

#: Upper bound for the raw envelope. The integration stops reading after one
#: byte more than this and refuses the file.
MAX_FEED_BYTES = 65536
ENVELOPE_FORMAT = 1
MAX_NOTICES = 20
MAX_LIFETIME = timedelta(days=60)
#: How far ``issued`` may lie ahead of the installation's clock.
MAX_CLOCK_AHEAD = timedelta(days=1)
MAX_LANGUAGES = 15
MAX_TITLE = 100
MAX_DESCRIPTION = 1500
MAX_LINK = 300
SEVERITIES = frozenset({"warning", "error"})

LINK_PREFIX = "https://github.com/its-me-prash/vwgroup-connect-ha/"
_LINK_HOST = "github.com"
_LINK_PATH = "/its-me-prash/vwgroup-connect-ha/"

#: The only support addresses a notice's ``support_email`` field may carry,
#: matched exactly (case included). The free-text ``@`` ban in title and
#: description (FORBIDDEN_CHARACTERS) stays, so a contact address can reach a
#: card only through this structured field and only if it is on this list: a
#: signed notice can therefore never place an arbitrary address -- a phishing
#: lure -- into a trusted Repairs card. Add an address here, in a release, to
#: allow it; never take one from the payload.
ALLOWED_SUPPORT_EMAILS = frozenset({"euda-support@cariad.technology"})

_ENVELOPE_KEYS = frozenset({"format", "key_id", "payload", "signature"})
_PAYLOAD_KEYS = frozenset({"issued", "notices"})
_NOTICE_REQUIRED = frozenset({"id", "severity", "expires", "title", "description"})
_NOTICE_KEYS = _NOTICE_REQUIRED | {
    "integration_versions",
    "ha_versions",
    "brands",
    "learn_more_url",
    "support_email",
}
_RANGE_KEYS = frozenset({"min", "max_exclusive"})

# fullmatch everywhere: "$" would also match in front of a trailing newline.
_ID_RE = re.compile(r"[a-z0-9-]{1,48}")
_BRAND_RE = re.compile(r"[a-z_]{1,32}")
_LANG_RE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?")
_FRAGMENT_RE = re.compile(r"[A-Za-z0-9_-]*")
#: Three numeric parts, optionally a pre-release or dev suffix: the shape of
#: both this integration's versions (5.9.0, 5.9.0b1) and Home Assistant's
#: (2026.11.0, 2026.11.0b3, 2026.12.0.dev0). A two-part bound such as "5.9" is
#: refused on purpose: AwesomeVersion finds "5.9.0" neither below, equal to nor
#: above "5.9", so such a bound would silently match nothing.
_VERSION_RE = re.compile(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}(?:(?:a|b|rc|\.dev)[0-9]{1,5})?")

#: Characters that would make a text more than plain text in the Repairs
#: dialog: markdown links and images ([ ]), HTML and autolinks (< >), Home
#: Assistant placeholders ({ }), HTML entities (&), mail autolinks (@) and
#: markdown escapes (\).
FORBIDDEN_CHARACTERS = frozenset("[]<>{}&@\\")
#: Substrings that a markdown renderer may turn into a link on its own.
FORBIDDEN_SUBSTRINGS = ("://", "www.")
#: Control, format (zero-width, direction overrides), private-use, surrogate,
#: unassigned and line/paragraph separator characters. "\n" is allowed in
#: descriptions.
FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"})
#: Default_Ignorable_Code_Point from Unicode's DerivedCoreProperties.txt,
#: inclusive ranges. Many are Cf or Cn and refused by category anyway; the
#: others are combining marks (U+034F, the variation selectors) or letters
#: (the Hangul fillers) that show as nothing.
DEFAULT_IGNORABLE_RANGES: tuple[tuple[int, int], ...] = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
#: Visible as a blank, but no space: U+2800 BRAILLE PATTERN BLANK.
BLANK_LOOKALIKES = frozenset("\u2800")


class NoticeFeedError(ValueError):
    """The feed was refused. The message names the rule, never the content."""


class EnvelopeError(NoticeFeedError):
    """The envelope or its signature was refused; nothing in it is used."""


class UnknownKeyError(EnvelopeError):
    """The envelope names a key id this version does not ship.

    Expected for a while after the project starts signing with a new key, on
    installations that have not updated yet; the caller may log it quieter
    than a signature that does not match a known key.
    """


class PayloadError(NoticeFeedError):
    """The signed payload as a whole was refused."""


class _NoticeRejected(NoticeFeedError):
    """One notice was refused; the other notices are unaffected."""


@dataclass(frozen=True, slots=True)
class VersionRange:
    """``min`` inclusive, ``max_exclusive`` exclusive; either may be absent."""

    min: str | None
    max_exclusive: str | None


@dataclass(frozen=True, slots=True)
class Notice:
    """One validated notice, as it stands in the feed."""

    id: str
    severity: str
    expires: datetime
    title: Mapping[str, str]
    description: Mapping[str, str]
    integration_versions: VersionRange | None = None
    ha_versions: VersionRange | None = None
    brands: frozenset[str] | None = None
    learn_more_url: str | None = None
    support_email: str | None = None


@dataclass(frozen=True, slots=True)
class Feed:
    """A validated payload: its time, the notices kept, why others were not."""

    issued: datetime
    notices: tuple[Notice, ...]
    rejected: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Shown:
    """A notice that applies to this installation, in one language."""

    id: str
    severity: str
    title: str
    description: str
    learn_more_url: str | None
    expires: datetime
    support_email: str | None = None


# ── envelope ────────────────────────────────────────────────────────────────


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _reject_constant(_name: str) -> Any:
    raise ValueError("NaN and Infinity are not JSON")


def strict_json(raw: bytes) -> Any:
    """UTF-8 JSON without duplicate keys and without NaN/Infinity.

    Raises ``ValueError`` (or ``RecursionError`` for absurd nesting).
    """
    text = raw.decode("utf-8")  # a UnicodeDecodeError is a ValueError
    return json.loads(
        text, object_pairs_hook=_reject_duplicates, parse_constant=_reject_constant
    )


def _b64decode(value: str) -> bytes:
    """Strict, canonical base64: no stray characters, correct padding, and the
    decoded bytes must encode back to exactly the same text."""
    if not value.isascii():
        raise ValueError("not ASCII")
    decoded = base64.b64decode(value, validate=True)
    if base64.b64encode(decoded).decode("ascii") != value:
        raise ValueError("not canonical base64")
    return decoded


def _b64encode(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _public_key(encoded: str) -> Ed25519PublicKey:
    raw = _b64decode(encoded)
    if len(raw) != 32:
        raise ValueError("an Ed25519 public key is 32 bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def verify_envelope(raw: bytes, public_keys: Mapping[str, str]) -> bytes:
    """Return the signed payload bytes, or raise ``EnvelopeError``.

    The envelope is ``{"format": 1, "key_id": str, "payload": base64,
    "signature": base64}`` with exactly these keys. The signature covers the
    decoded payload bytes as they are, so nothing is re-serialised before it is
    checked.
    """
    if not isinstance(raw, (bytes, bytearray)):
        raise EnvelopeError("the feed is not bytes")
    if len(raw) > MAX_FEED_BYTES:
        raise EnvelopeError("the feed is larger than allowed")
    try:
        envelope = strict_json(bytes(raw))
    except (ValueError, RecursionError):
        raise EnvelopeError("the feed is not valid JSON") from None
    if not isinstance(envelope, dict) or set(envelope) != _ENVELOPE_KEYS:
        raise EnvelopeError("the envelope does not have exactly the expected keys")
    fmt = envelope["format"]
    # type() and not isinstance(): True == 1 in Python, and true is no format.
    if type(fmt) is not int or fmt != ENVELOPE_FORMAT:
        raise EnvelopeError("the envelope format is not supported")
    key_id = envelope["key_id"]
    if not isinstance(key_id, str) or key_id not in public_keys:
        raise UnknownKeyError("the key id is not known")
    payload_b64 = envelope["payload"]
    signature_b64 = envelope["signature"]
    if not isinstance(payload_b64, str) or not isinstance(signature_b64, str):
        raise EnvelopeError("payload and signature must be strings")
    try:
        payload = _b64decode(payload_b64)
        signature = _b64decode(signature_b64)
    except (ValueError, binascii.Error):
        raise EnvelopeError("payload or signature is not strict base64") from None
    if len(signature) != 64:
        raise EnvelopeError("an Ed25519 signature is 64 bytes")
    try:
        public_key = _public_key(public_keys[key_id])
    except (ValueError, binascii.Error):
        raise EnvelopeError("the public key for this key id is not usable") from None
    try:
        public_key.verify(signature, payload)
    except InvalidSignature:
        raise EnvelopeError("the signature does not match") from None
    return payload


def build_envelope(
    payload: bytes, private_key: Ed25519PrivateKey, key_id: str
) -> bytes:
    """Sign ``payload`` as it is and wrap it in an envelope (JSON bytes)."""
    envelope = {
        "format": ENVELOPE_FORMAT,
        "key_id": key_id,
        "payload": _b64encode(payload),
        "signature": _b64encode(private_key.sign(payload)),
    }
    return (json.dumps(envelope, indent=2) + "\n").encode("ascii")


# ── payload ─────────────────────────────────────────────────────────────────


def parse_time(value: object) -> datetime | None:
    """ISO-8601 with a time zone, as UTC; ``None`` for anything else."""
    if not isinstance(value, str) or not value.isascii() or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    try:
        # An offset of up to a day can push 0001-01-01 or 9999-12-31 out of
        # the range a datetime can hold.
        return parsed.astimezone(UTC)
    except (OverflowError, ValueError):
        return None


def _is_default_ignorable(char: str) -> bool:
    code = ord(char)
    return any(low <= code <= high for low, high in DEFAULT_IGNORABLE_RANGES)


def text_problem(text: str, *, allow_newline: bool) -> str | None:
    """Why ``text`` is not allowed as notice text, or ``None`` if it is.

    Checked on the text as written and on its NFKC form, so a full-width
    bracket or colon cannot stand in for the ASCII one. The module docstring
    lists every rule.
    """
    normalized = unicodedata.normalize("NFKC", text)
    folded = normalized.casefold()
    for candidate in (text, folded):
        if any(char in FORBIDDEN_CHARACTERS for char in candidate):
            return "contains a character that is not allowed in notice text"
    lowered = text.casefold()
    for candidate in (lowered, folded):
        if any(part in candidate for part in FORBIDDEN_SUBSTRINGS):
            return "contains something that reads as a web address"
    for candidate in (text, normalized):
        for char in candidate:
            if char == "\n":
                if allow_newline:
                    continue
                return "contains a line break"
            if (
                unicodedata.category(char) in FORBIDDEN_CATEGORIES
                or _is_default_ignorable(char)
                or char in BLANK_LOOKALIKES
            ):
                return "contains a control or invisible character"
    return None


def is_allowed_link(url: object) -> bool:
    """True only for an https link into this project's repository on github.com.

    No user info, no port, no query, no percent-encoding, no backslash, no
    ``.``/``..`` segment, no empty segment except a trailing slash, a fragment
    of ``[A-Za-z0-9_-]`` only, printable ASCII only, at most ``MAX_LINK`` chars.
    """
    if not isinstance(url, str) or not 0 < len(url) <= MAX_LINK:
        return False
    # 0x21..0x7e: printable ASCII without the space. urlsplit would quietly
    # drop a tab or newline, so they are refused before it sees them.
    if not all(0x21 <= ord(char) <= 0x7E for char in url):
        return False
    if not url.startswith(LINK_PREFIX) or "?" in url or "\\" in url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "https" or parts.netloc != _LINK_HOST:
        return False
    path = parts.path
    if not path.startswith(_LINK_PATH) or "%" in path:
        return False
    segments = path.split("/")[1:]
    for index, segment in enumerate(segments):
        if segment == "" and index != len(segments) - 1:
            return False
        if segment in (".", ".."):
            return False
    if parts.query:
        return False
    return _FRAGMENT_RE.fullmatch(parts.fragment) is not None


def _valid_version(value: object) -> bool:
    if not isinstance(value, str) or _VERSION_RE.fullmatch(value) is None:
        return False
    return AwesomeVersion(value).valid


def _parse_range(value: object, name: str) -> VersionRange:
    if not isinstance(value, dict) or not value or not set(value) <= _RANGE_KEYS:
        raise _NoticeRejected(f"{name} must be an object with min and/or max_exclusive")
    for bound in value.values():
        if not _valid_version(bound):
            raise _NoticeRejected(f"{name} holds a version that does not parse")
    low, high = value.get("min"), value.get("max_exclusive")
    if low is not None and high is not None:
        try:
            ordered = AwesomeVersion(low) < AwesomeVersion(high)
        except AwesomeVersionException:
            ordered = False
        if not ordered:
            raise _NoticeRejected(f"{name} is empty (min is not below max_exclusive)")
    return VersionRange(min=low, max_exclusive=high)


def _parse_texts(value: object, name: str, limit: int, *, allow_newline: bool) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise _NoticeRejected(f"{name} must be an object of language to text")
    if "en" not in value:
        raise _NoticeRejected(f"{name} has no English text")
    if len(value) > MAX_LANGUAGES:
        raise _NoticeRejected(f"{name} has more than {MAX_LANGUAGES} languages")
    if len({lang.lower() for lang in value}) != len(value):
        raise _NoticeRejected(f"{name} names a language twice")
    for lang, text in value.items():
        if _LANG_RE.fullmatch(lang) is None:
            raise _NoticeRejected(f"{name} has a language code that is not allowed")
        if not isinstance(text, str) or not 1 <= len(text) <= limit or not text.strip():
            raise _NoticeRejected(f"{name} text must be 1 to {limit} characters")
        problem = text_problem(text, allow_newline=allow_newline)
        if problem is not None:
            raise _NoticeRejected(f"{name} {problem}")
    return dict(value)


def _parse_brands(value: object) -> frozenset[str]:
    if not isinstance(value, list) or not value:
        raise _NoticeRejected("brands must be a non-empty list")
    for brand in value:
        if not isinstance(brand, str) or _BRAND_RE.fullmatch(brand) is None:
            raise _NoticeRejected("brands holds a value that is not allowed")
    return frozenset(value)


def _parse_notice(item: object, issued: datetime) -> Notice:
    if not isinstance(item, dict):
        raise _NoticeRejected("is not an object")
    if not set(item) <= _NOTICE_KEYS:
        raise _NoticeRejected("has a key that is not part of the format")
    if not _NOTICE_REQUIRED <= set(item):
        raise _NoticeRejected("lacks a required key")
    notice_id = item["id"]
    if not isinstance(notice_id, str) or _ID_RE.fullmatch(notice_id) is None:
        raise _NoticeRejected("id is not allowed")
    severity = item["severity"]
    if not isinstance(severity, str) or severity not in SEVERITIES:
        raise _NoticeRejected("severity must be warning or error")
    expires = parse_time(item["expires"])
    if expires is None:
        raise _NoticeRejected("expires is not an ISO-8601 time with a time zone")
    if expires <= issued:
        raise _NoticeRejected("expires is not after issued")
    if expires > issued + MAX_LIFETIME:
        raise _NoticeRejected("expires is more than 60 days after issued")
    return Notice(
        id=notice_id,
        severity=severity,
        expires=expires,
        title=_parse_texts(item["title"], "title", MAX_TITLE, allow_newline=False),
        description=_parse_texts(
            item["description"], "description", MAX_DESCRIPTION, allow_newline=True
        ),
        integration_versions=(
            _parse_range(item["integration_versions"], "integration_versions")
            if "integration_versions" in item
            else None
        ),
        ha_versions=(
            _parse_range(item["ha_versions"], "ha_versions")
            if "ha_versions" in item
            else None
        ),
        brands=_parse_brands(item["brands"]) if "brands" in item else None,
        learn_more_url=_parse_link(item["learn_more_url"]) if "learn_more_url" in item else None,
        support_email=(
            _parse_support_email(item["support_email"]) if "support_email" in item else None
        ),
    )


def _parse_link(value: object) -> str:
    if not isinstance(value, str) or not is_allowed_link(value):
        raise _NoticeRejected("learn_more_url is not a link into the project repository")
    return value


def _parse_support_email(value: object) -> str:
    """One address from ``ALLOWED_SUPPORT_EMAILS``, matched exactly.

    The allow-list lives in shipped code, never in the payload, so a signed
    notice cannot name an address of its own.
    """
    if not isinstance(value, str) or value not in ALLOWED_SUPPORT_EMAILS:
        raise _NoticeRejected("support_email is not an allowed support address")
    return value


def parse_payload(payload: bytes, now: datetime) -> Feed:
    """Validate the signed payload; raise ``PayloadError`` if it is unusable.

    The payload as a whole is refused when it is not strict JSON, not exactly
    ``{"issued": str, "notices": list}``, has more than ``MAX_NOTICES`` notices,
    or was issued more than a day ahead of ``now``. A single notice that breaks
    a rule is dropped and named in ``Feed.rejected`` (by position, not by
    content); the others are kept. An id used twice drops every notice with it.
    """
    if now.tzinfo is None:
        raise TypeError("now must be timezone-aware")
    try:
        data = strict_json(payload)
    except (ValueError, RecursionError):
        raise PayloadError("the payload is not valid JSON") from None
    if not isinstance(data, dict) or set(data) != _PAYLOAD_KEYS:
        raise PayloadError("the payload does not have exactly the keys issued and notices")
    issued = parse_time(data["issued"])
    if issued is None:
        raise PayloadError("issued is not an ISO-8601 time with a time zone")
    if issued > now + MAX_CLOCK_AHEAD:
        raise PayloadError("issued lies more than a day in the future")
    items = data["notices"]
    if not isinstance(items, list):
        raise PayloadError("notices is not a list")
    if len(items) > MAX_NOTICES:
        raise PayloadError(f"there are more than {MAX_NOTICES} notices")

    def _id_of(item: object) -> str | None:
        value = item.get("id") if isinstance(item, dict) else None
        return value if isinstance(value, str) else None

    seen: dict[str, int] = {}
    for item in items:
        if (notice_id := _id_of(item)) is not None:
            seen[notice_id] = seen.get(notice_id, 0) + 1

    kept: list[Notice] = []
    rejected: list[str] = []
    for index, item in enumerate(items):
        notice_id = _id_of(item)
        if notice_id is not None and seen[notice_id] > 1:
            rejected.append(f"notice {index}: its id is used more than once")
            continue
        try:
            kept.append(_parse_notice(item, issued))
        except _NoticeRejected as err:
            rejected.append(f"notice {index}: {err}")
    return Feed(issued=issued, notices=tuple(kept), rejected=tuple(rejected))


# ── selection ───────────────────────────────────────────────────────────────


def _running(version: str) -> AwesomeVersion | None:
    if not isinstance(version, str) or not version:
        return None
    parsed = AwesomeVersion(version)
    return parsed if parsed.valid else None


def _in_range(bounds: VersionRange | None, running: AwesomeVersion | None) -> bool:
    if bounds is None:
        return True
    if running is None:
        # A notice for particular versions never reaches an installation whose
        # version could not be read: better silent than wrong.
        return False
    try:
        if bounds.min is not None and not running >= AwesomeVersion(bounds.min):
            return False
        if bounds.max_exclusive is not None and not running < AwesomeVersion(
            bounds.max_exclusive
        ):
            return False
    except AwesomeVersionException:
        return False
    return True


def _language(notice: Notice, language: str) -> str:
    """Exact match, else the base language, else English. Only languages that
    have both a title and a description count, so the two never mix."""
    both = {lang.lower(): lang for lang in notice.title if lang in notice.description}
    wanted = (language or "").lower()
    for candidate in (wanted, wanted.split("-", 1)[0]):
        if candidate and candidate in both:
            return both[candidate]
    return "en"


def select(
    feed: Feed,
    *,
    integration_version: str,
    ha_version: str,
    brands: Iterable[str],
    language: str,
    now: datetime,
) -> list[Shown]:
    """The notices that apply now, to these versions and brands, in one language."""
    integration = _running(integration_version)
    home_assistant = _running(ha_version)
    configured = {brand.lower() for brand in brands}
    shown: list[Shown] = []
    for notice in feed.notices:
        if notice.expires <= now:
            continue
        if not _in_range(notice.integration_versions, integration):
            continue
        if not _in_range(notice.ha_versions, home_assistant):
            continue
        if notice.brands is not None and not notice.brands & configured:
            continue
        lang = _language(notice, language)
        shown.append(
            Shown(
                id=notice.id,
                severity=notice.severity,
                title=notice.title[lang],
                description=notice.description[lang],
                learn_more_url=notice.learn_more_url,
                expires=notice.expires,
                support_email=notice.support_email,
            )
        )
    return shown
