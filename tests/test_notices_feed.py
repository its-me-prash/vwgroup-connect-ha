# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2303 — the signed notices feed: verify, parse, select, sign.

``notices_feed.py`` is the whole trust boundary between a file on GitHub and a
Repairs card on every installation, so each rule it enforces is pinned here,
each with a positive control next to it: a rejection test proves nothing if
the valid case around it would have been rejected too.

The module is loaded from its file, not through the package. That is part of
what is tested: ``scripts/sign_notices.py`` has to run it on a machine without
Home Assistant, and importing ``custom_components.vag_connect`` would pull Home
Assistant in through the package ``__init__``.

Keys are generated per run, and no test depends on which key ids ship. The
real public keys are only checked for their shape; the private keys are never
anywhere near this file.
"""
from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta, timezone
import importlib
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_ROOT = Path(__file__).resolve().parents[1]
_FEED_FILE = _ROOT / "custom_components" / "vag_connect" / "notices_feed.py"
_SCRIPT_FILE = _ROOT / "scripts" / "sign_notices.py"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


nf = _load("_test_notices_feed_module", _FEED_FILE)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
KEY_ID = "t1"


def _raw_public(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.b64encode(raw).decode("ascii")


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def keys(key: Ed25519PrivateKey) -> dict[str, str]:
    return {KEY_ID: _raw_public(key)}


def _notice(**overrides: object) -> dict[str, object]:
    notice: dict[str, object] = {
        "id": "fix-sign-in",
        "severity": "warning",
        "expires": (NOW + timedelta(days=10)).isoformat(),
        "title": {"en": "Update to fix the sign-in", "de": "Update behebt die Anmeldung"},
        "description": {
            "en": "Version 5.9.1 fixes the sign-in.\n\nUpdate through HACS.",
            "de": "Version 5.9.1 behebt die Anmeldung.\n\nAktualisiere über HACS.",
        },
    }
    notice.update(overrides)
    return {k: v for k, v in notice.items() if v is not None}


def _payload(notices: list[object], issued: datetime = NOW) -> bytes:
    return json.dumps({"issued": issued.isoformat(), "notices": notices}).encode("utf-8")


def _envelope(payload: bytes, key: Ed25519PrivateKey, **overrides: object) -> bytes:
    data = json.loads(nf.build_envelope(payload, key, KEY_ID))
    data.update(overrides)
    return json.dumps(data).encode("ascii")


def _feed(notices: list[object], issued: datetime = NOW):
    return nf.parse_payload(_payload(notices, issued), NOW)


def _select(feed, **overrides: object) -> list[str]:
    kwargs: dict[str, object] = {
        "integration_version": "5.9.0",
        "ha_version": "2026.11.0",
        "brands": {"volkswagen"},
        "language": "en",
        "now": NOW,
    }
    kwargs.update(overrides)
    return [shown.id for shown in nf.select(feed, **kwargs)]


# ── the module stands alone ────────────────────────────────────────────────


def test_the_module_loads_and_works_without_home_assistant(monkeypatch: pytest.MonkeyPatch) -> None:
    """``scripts/sign_notices.py`` runs this file on a machine without Home
    Assistant. Here every ``homeassistant`` module is made unimportable, and
    the file must still load, sign and verify."""
    for name in [n for n in sys.modules if n == "homeassistant" or n.startswith("homeassistant.")]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setitem(sys.modules, "homeassistant", None)
    # Positive control: the block is in force.
    with pytest.raises(ImportError):
        importlib.import_module("homeassistant.const")
    try:
        module = _load("_test_notices_feed_without_ha", _FEED_FILE)
    except ImportError as err:
        pytest.fail(f"notices_feed.py needs Home Assistant to load: {err}")
    signer = Ed25519PrivateKey.generate()
    payload = _payload([_notice()])
    envelope = module.build_envelope(payload, signer, KEY_ID)
    assert module.verify_envelope(envelope, {KEY_ID: _raw_public(signer)}) == payload
    assert [n.id for n in module.parse_payload(payload, NOW).notices] == ["fix-sign-in"]


def test_the_shipped_public_keys_are_at_least_two_real_ed25519_keys() -> None:
    """Shape only: a release ships a key that signs plus at least one
    standby, all different values, each 32 raw bytes that load as an Ed25519
    public key. During a rotation or a revocation a release may ship more."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    assert len(set(nf.PUBLIC_KEYS.values())) >= 2
    assert len(set(nf.PUBLIC_KEYS.values())) == len(nf.PUBLIC_KEYS), "two ids, one key"
    for encoded in nf.PUBLIC_KEYS.values():
        raw = base64.b64decode(encoded, validate=True)
        assert len(raw) == 32
        Ed25519PublicKey.from_public_bytes(raw)


@pytest.mark.parametrize("slot", sorted(nf.PUBLIC_KEYS))
def test_a_throwaway_key_in_a_shipped_key_slot_is_accepted(key: Ed25519PrivateKey, slot: str) -> None:
    """Positive control for the whole path with the shipped key dict's shape:
    the same envelope verifies once its key sits under the id it names, and is
    refused by the real dict, whose key under that id is not this key. The
    refusal is a bad signature, not an unknown key id."""
    payload = _payload([_notice()])
    raw = nf.build_envelope(payload, key, slot)
    injected = dict(nf.PUBLIC_KEYS)
    injected[slot] = _raw_public(key)
    assert nf.verify_envelope(raw, injected) == payload
    with pytest.raises(nf.EnvelopeError) as err:
        nf.verify_envelope(raw, nf.PUBLIC_KEYS)
    assert not isinstance(err.value, nf.UnknownKeyError)


# ── envelope ───────────────────────────────────────────────────────────────


def test_round_trip(key: Ed25519PrivateKey, keys: dict[str, str]) -> None:
    payload = _payload([_notice()])
    envelope = nf.build_envelope(payload, key, KEY_ID)
    assert nf.verify_envelope(envelope, keys) == payload
    feed = nf.parse_payload(nf.verify_envelope(envelope, keys), NOW)
    assert [n.id for n in feed.notices] == ["fix-sign-in"]
    assert feed.rejected == ()
    assert feed.issued == NOW


def test_a_bad_signature_is_refused(key: Ed25519PrivateKey, keys: dict[str, str]) -> None:
    payload = _payload([_notice()])
    good = json.loads(nf.build_envelope(payload, key, KEY_ID))
    other = _payload([_notice(id="other")])
    forged = dict(good, payload=base64.b64encode(other).decode("ascii"))
    with pytest.raises(nf.EnvelopeError, match="signature"):
        nf.verify_envelope(json.dumps(forged).encode(), keys)
    # Positive control: the untouched envelope verifies with the same keys.
    assert nf.verify_envelope(json.dumps(good).encode(), keys) == payload


def test_a_signature_by_another_key_is_refused(keys: dict[str, str]) -> None:
    stranger = Ed25519PrivateKey.generate()
    envelope = nf.build_envelope(_payload([_notice()]), stranger, KEY_ID)
    with pytest.raises(nf.EnvelopeError) as err:
        nf.verify_envelope(envelope, keys)
    # A known key id with a wrong signature is not the expected rotation case.
    assert not isinstance(err.value, nf.UnknownKeyError)


def test_an_unknown_key_id_is_refused(key: Ed25519PrivateKey, keys: dict[str, str]) -> None:
    envelope = _envelope(_payload([_notice()]), key, key_id="k9")
    with pytest.raises(nf.UnknownKeyError, match="key id"):
        nf.verify_envelope(envelope, keys)
    assert issubclass(nf.UnknownKeyError, nf.EnvelopeError)


@pytest.mark.parametrize(
    "change",
    [{"extra": 1}, {"comment": "x"}],
    ids=["extra key", "comment key"],
)
def test_an_extra_envelope_key_is_refused(
    key: Ed25519PrivateKey, keys: dict[str, str], change: dict[str, object]
) -> None:
    with pytest.raises(nf.EnvelopeError, match="exactly"):
        nf.verify_envelope(_envelope(_payload([_notice()]), key, **change), keys)


def test_a_missing_envelope_key_is_refused(key: Ed25519PrivateKey, keys: dict[str, str]) -> None:
    data = json.loads(nf.build_envelope(_payload([_notice()]), key, KEY_ID))
    del data["format"]
    with pytest.raises(nf.EnvelopeError):
        nf.verify_envelope(json.dumps(data).encode(), keys)


@pytest.mark.parametrize("fmt", [2, 0, True, "1", 1.0], ids=repr)
def test_only_format_1_is_accepted(key: Ed25519PrivateKey, keys: dict[str, str], fmt: object) -> None:
    with pytest.raises(nf.EnvelopeError, match="format"):
        nf.verify_envelope(_envelope(_payload([_notice()]), key, format=fmt), keys)


@pytest.mark.parametrize(
    "mangle",
    [
        lambda s: s.rstrip("="),  # padding dropped
        lambda s: s[:4] + "*" + s[5:],  # a character outside the alphabet
        lambda s: s[:4] + "\n" + s[4:],  # a line break inside
        lambda s: " " + s,  # leading space
    ],
    ids=["no padding", "foreign character", "line break", "leading space"],
)
def test_non_strict_base64_is_refused(key: Ed25519PrivateKey, keys: dict[str, str], mangle) -> None:
    data = json.loads(nf.build_envelope(_payload([_notice()]), key, KEY_ID))
    sig = data["signature"]
    assert sig.endswith("="), "an Ed25519 signature is 64 bytes, so it is padded"
    data["signature"] = mangle(sig)
    with pytest.raises(nf.EnvelopeError, match="base64"):
        nf.verify_envelope(json.dumps(data).encode(), keys)


def test_non_canonical_base64_is_refused(key: Ed25519PrivateKey, keys: dict[str, str]) -> None:
    """'YR==' decodes to the same byte as 'YQ==': the unused bits are not zero."""
    data = json.loads(nf.build_envelope(b"a", key, KEY_ID))
    assert data["payload"] == "YQ=="
    data["payload"] = "YR=="
    with pytest.raises(nf.EnvelopeError, match="base64"):
        nf.verify_envelope(json.dumps(data).encode(), keys)


def test_duplicate_keys_in_the_envelope_are_refused(key: Ed25519PrivateKey, keys: dict[str, str]) -> None:
    text = nf.build_envelope(_payload([_notice()]), key, KEY_ID).decode("ascii")
    doubled = text.replace('"key_id": "t1"', '"key_id": "t1", "key_id": "t1"')
    assert doubled != text
    with pytest.raises(nf.EnvelopeError, match="JSON"):
        nf.verify_envelope(doubled.encode("ascii"), keys)


def test_oversized_raw_input_is_refused(keys: dict[str, str]) -> None:
    raw = b" " * (nf.MAX_FEED_BYTES + 1)
    with pytest.raises(nf.EnvelopeError, match="larger"):
        nf.verify_envelope(raw, keys)


def test_input_at_the_size_limit_is_read(key: Ed25519PrivateKey, keys: dict[str, str]) -> None:
    """Control for the test above: the limit itself is allowed."""
    envelope = nf.build_envelope(_payload([_notice()]), key, KEY_ID)
    padded = envelope + b" " * (nf.MAX_FEED_BYTES - len(envelope))
    assert len(padded) == nf.MAX_FEED_BYTES
    assert nf.verify_envelope(padded, keys)


def test_garbage_is_refused_as_an_envelope_error(keys: dict[str, str]) -> None:
    for raw in (b"", b"not json", b"[]", b"\xff\xfe", b"[" * 5000):
        with pytest.raises(nf.EnvelopeError):
            nf.verify_envelope(raw, keys)


def test_error_messages_never_quote_the_feed(key: Ed25519PrivateKey, keys: dict[str, str]) -> None:
    marker = "BODY-MARKER-7f3a"
    envelope = _envelope(_payload([_notice(title={"en": marker})]), key, key_id=marker)
    with pytest.raises(nf.EnvelopeError) as err:
        nf.verify_envelope(envelope, keys)
    assert marker not in str(err.value)


# ── payload ────────────────────────────────────────────────────────────────


def test_duplicate_keys_in_the_payload_are_refused() -> None:
    text = _payload([_notice()]).decode()
    doubled = text.replace('"severity": "warning"', '"severity": "warning", "severity": "error"')
    assert doubled != text
    with pytest.raises(nf.PayloadError, match="JSON"):
        nf.parse_payload(doubled.encode(), NOW)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_nan_and_infinity_are_refused(literal: str) -> None:
    raw = ('{"issued": "%s", "notices": [], "x": %s}' % (NOW.isoformat(), literal)).encode()
    with pytest.raises(nf.PayloadError, match="JSON"):
        nf.parse_payload(raw, NOW)


@pytest.mark.parametrize(
    "body",
    [
        {"notices": []},
        {"issued": NOW.isoformat()},
        {"issued": NOW.isoformat(), "notices": [], "extra": 1},
        [],
    ],
    ids=["no issued", "no notices", "extra key", "a list"],
)
def test_the_payload_shape_is_exact(body: object) -> None:
    with pytest.raises(nf.PayloadError):
        nf.parse_payload(json.dumps(body).encode(), NOW)


@pytest.mark.parametrize("issued", ["2026-12-03T12:00:00", "2026-12-03", "yesterday", 5])
def test_issued_needs_a_time_zone(issued: object) -> None:
    raw = json.dumps({"issued": issued, "notices": []}).encode()
    with pytest.raises(nf.PayloadError, match="issued"):
        nf.parse_payload(raw, NOW)


@pytest.mark.parametrize(
    "value",
    ["0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59"],
    ids=["below year 1 in UTC", "beyond year 9999 in UTC"],
)
def test_a_time_outside_the_representable_range_is_no_time(value: str) -> None:
    """Valid ISO 8601, but converting it to UTC leaves the calendar; that is
    an unusable time, not a crash."""
    assert datetime.fromisoformat(value).tzinfo is not None
    assert nf.parse_time(value) is None
    assert nf.parse_time("2026-12-03T12:00:00+23:59") is not None  # control


def test_issued_outside_the_representable_range_refuses_the_payload() -> None:
    raw = json.dumps({"issued": "9999-12-31T23:59:59-23:59", "notices": [_notice()]}).encode()
    with pytest.raises(nf.PayloadError, match="issued"):
        nf.parse_payload(raw, NOW)


def test_expires_outside_the_representable_range_drops_only_that_notice() -> None:
    feed = _feed(
        [_notice(id="far", expires="9999-12-31T23:59:59-23:59"), _notice(id="fine")]
    )
    assert [n.id for n in feed.notices] == ["fine"]
    assert len(feed.rejected) == 1 and "expires" in feed.rejected[0]


def test_issued_in_the_future_is_refused() -> None:
    with pytest.raises(nf.PayloadError, match="future"):
        _feed([_notice()], issued=NOW + timedelta(days=1, seconds=1))
    # Control: up to one day ahead is clock skew, and accepted.
    assert _feed([_notice()], issued=NOW + timedelta(days=1)).notices


def test_twenty_one_notices_are_refused_twenty_are_not() -> None:
    many = [_notice(id=f"n{i}") for i in range(21)]
    with pytest.raises(nf.PayloadError, match="20"):
        _feed(many)
    assert len(_feed(many[:20]).notices) == 20


def test_expires_beyond_60_days_rejects_the_notice() -> None:
    feed = _feed(
        [
            _notice(id="too-long", expires=(NOW + timedelta(days=60, seconds=1)).isoformat()),
            _notice(id="just-right", expires=(NOW + timedelta(days=60)).isoformat()),
        ]
    )
    assert [n.id for n in feed.notices] == ["just-right"]
    assert len(feed.rejected) == 1 and "60 days" in feed.rejected[0]


@pytest.mark.parametrize("delta", [timedelta(0), timedelta(seconds=-1), timedelta(days=-3)])
def test_expires_not_after_issued_rejects_the_notice(delta: timedelta) -> None:
    feed = _feed([_notice(expires=(NOW + delta).isoformat())])
    assert feed.notices == ()
    assert "after issued" in feed.rejected[0]


def test_one_invalid_notice_does_not_drop_a_valid_sibling() -> None:
    feed = _feed([_notice(id="bad", severity="info"), _notice(id="good")])
    assert [n.id for n in feed.notices] == ["good"]
    assert feed.rejected == ("notice 0: severity must be warning or error",)


def test_a_duplicate_id_rejects_both_notices() -> None:
    feed = _feed([_notice(id="same"), _notice(id="same"), _notice(id="other")])
    assert [n.id for n in feed.notices] == ["other"]
    assert len(feed.rejected) == 2


def test_a_duplicate_id_rejects_the_valid_twin_of_an_invalid_one() -> None:
    feed = _feed([_notice(id="same", severity="info"), _notice(id="same")])
    assert feed.notices == ()


@pytest.mark.parametrize(
    "change",
    [
        {"id": "Fix"},
        {"id": "fix_sign_in"},
        {"id": "a" * 49},
        {"id": "fix\n"},
        {"severity": "info"},
        {"severity": None, "extra": 1},
        {"unknown_key": "x"},
        {"brands": []},
        {"brands": ["Volkswagen"]},
        {"brands": "volkswagen"},
        {"integration_versions": {}},
        {"integration_versions": {"min": "5.9.0", "max": "6.0.0"}},
        {"integration_versions": {"min": "five"}},
        {"integration_versions": {"min": "5.9"}},
        {"integration_versions": {"min": "6.0.0", "max_exclusive": "5.9.0"}},
        {"ha_versions": {"max_exclusive": 2026}},
        {"title": {"de": "Nur Deutsch"}},
        {"title": {"en": ""}},
        {"title": {"en": "   "}},
        {"title": {"en": "x" * 101}},
        {"title": {"en": "ok", "EN": "ok"}},
        {"title": {"en": "ok", "english": "ok"}},
        {"title": {"en": "ok", **{f"l{c}": "ok" for c in "abcdefghijklmno"}}},
        {"description": {"en": "x" * 1501}},
        {"description": "plain string"},
        {"learn_more_url": "https://example.com/"},
        {"learn_more_url": None, "expires": "2026-12-10T00:00:00"},
    ],
    ids=repr,
)
def test_notice_rules(change: dict[str, object]) -> None:
    feed = _feed([_notice(**change)])
    assert feed.notices == (), change
    assert len(feed.rejected) == 1


@pytest.mark.parametrize("missing", ["id", "severity", "expires", "title", "description"])
def test_each_required_key_alone_is_required(missing: str) -> None:
    notice = _notice()
    del notice[missing]
    feed = _feed([notice, _notice(id="complete")])
    assert [n.id for n in feed.notices] == ["complete"]
    assert len(feed.rejected) == 1
    assert "lacks a required key" in feed.rejected[0]


def test_a_language_named_twice_in_different_case_rejects_the_notice() -> None:
    feed = _feed([_notice(title={"en": "x", "pt-BR": "y", "pt-br": "z"})])
    assert feed.notices == ()
    assert "twice" in feed.rejected[0]
    # Control: the two spellings alone are fine.
    assert _feed([_notice(title={"en": "x", "pt-BR": "y"})]).notices


def test_fifteen_languages_are_the_limit() -> None:
    fifteen = {"en": "x", **{f"l{c}": "y" for c in "abcdefghijklmn"}}
    assert len(fifteen) == 15
    assert _feed([_notice(title=fifteen)]).notices
    sixteen = {**fifteen, "lo": "y"}
    assert _feed([_notice(title=sixteen)]).notices == ()


def test_pre_release_suffixes_are_valid_bounds() -> None:
    feed = _feed(
        [
            _notice(
                integration_versions={"min": "5.9.0b1"},
                ha_versions={"max_exclusive": "2026.12.0.dev0"},
            )
        ]
    )
    assert feed.rejected == ()
    assert _select(feed, integration_version="5.9.0b1", ha_version="2026.11.0") == ["fix-sign-in"]
    assert _select(feed, integration_version="5.9.0a1", ha_version="2026.11.0") == []
    assert _select(feed, integration_version="5.9.0", ha_version="2026.12.0.dev0") == []


def test_min_equal_to_max_exclusive_is_refused() -> None:
    feed = _feed([_notice(integration_versions={"min": "5.9.0", "max_exclusive": "5.9.0"})])
    assert feed.notices == ()
    # Control: one patch apart is a valid, one-version range.
    assert _feed([_notice(integration_versions={"min": "5.9.0", "max_exclusive": "5.9.1"})]).notices


def test_a_link_of_300_characters_is_accepted() -> None:
    link = nf.LINK_PREFIX + "x" * (300 - len(nf.LINK_PREFIX))
    assert len(link) == 300
    assert _feed([_notice(learn_more_url=link)]).notices
    assert _feed([_notice(learn_more_url=link + "x")]).notices == ()


def test_notice_rules_positive_control() -> None:
    """Everything optional, at its limit, still passes."""
    feed = _feed(
        [
            _notice(
                id="a" * 48,
                severity="error",
                brands=["volkswagen", "volkswagen_na"],
                integration_versions={"min": "5.8.0", "max_exclusive": "5.9.1"},
                ha_versions={"min": "2026.6.0"},
                title={"en": "x" * 100, "pt-BR": "y", "zh-Hans": "z"},
                description={"en": "x" * 1500},
                learn_more_url=nf.LINK_PREFIX + "releases/tag/5.9.1",
                support_email=next(iter(nf.ALLOWED_SUPPORT_EMAILS)),
            )
        ]
    )
    assert feed.rejected == ()
    assert feed.notices[0].brands == frozenset({"volkswagen", "volkswagen_na"})
    assert feed.notices[0].support_email == next(iter(nf.ALLOWED_SUPPORT_EMAILS))


def test_support_email_must_be_on_the_allow_list() -> None:
    """A support address reaches a card only through this structured field, and
    only if it is on the hard-coded allow-list in shipped code."""
    allowed = next(iter(nf.ALLOWED_SUPPORT_EMAILS))
    feed = _feed([_notice(support_email=allowed)])
    assert feed.rejected == ()
    assert feed.notices[0].support_email == allowed
    # A different address, a near-miss, a case change and a wrong type are each
    # dropped: the match is exact and the list is not taken from the payload.
    for bad in ("support@attacker.example", allowed + ".evil.example", allowed.upper(), 123):
        dropped = _feed([_notice(support_email=bad)])
        assert dropped.notices == (), bad
        assert len(dropped.rejected) == 1


def test_an_address_in_the_free_text_is_still_refused() -> None:
    """The structured field is not a way around the @ ban: an address written
    into the description is refused as before (regression guard)."""
    assert _feed([_notice(description={"en": "Write to euda-support@cariad.technology."})]).notices == ()


def test_select_carries_support_email_to_the_shown_notice() -> None:
    allowed = next(iter(nf.ALLOWED_SUPPORT_EMAILS))
    kwargs = {
        "integration_version": "5.9.0",
        "ha_version": "2026.11.0",
        "brands": {"volkswagen"},
        "language": "en",
        "now": NOW,
    }
    with_email = nf.select(_feed([_notice(support_email=allowed)]), **kwargs)
    assert [s.support_email for s in with_email] == [allowed]
    without = nf.select(_feed([_notice(id="plain")]), **kwargs)
    assert without[0].support_email is None


# ── text rules ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "see [here]",
        "a <b>bold</b> claim",
        "a {placeholder}",
        "fish &amp; chips",
        "mail me@example",
        "go to https://evil",
        "visit WWW.evil.example",
        "javascript://x",
        "full［width bracket",
        "abc‮def",  # right-to-left override
        "abc​def",  # zero-width space
        "abc\x07def",  # control character
        "tab\there",
        "abc def",  # line separator
        "private  use",
        "back\\slash",
        "a]b",
        "a>b",
        "a}b",
        "\uff57\uff57\uff57\uff0eevil\uff0eexample",  # full-width www.
        "\uff48\uff54\uff54\uff50\uff53\uff1a\uff0f\uff0fevil",  # full-width https://
        "a\ud800b",  # lone surrogate
        "a\u2029b",  # paragraph separator
        "a\rb",  # carriage return, also where line breaks are allowed
    ],
    ids=ascii,
)
def test_text_rules_reject(text: str) -> None:
    assert nf.text_problem(text, allow_newline=True) is not None
    feed = _feed([_notice(description={"en": text})])
    assert feed.notices == ()


_INVISIBLE = {
    # Cn (unassigned); U+0378 has never been assigned.
    "Cn U+0378": "\u0378",
    # Default_Ignorable_Code_Point, first and last of each range.
    "U+00AD": "\u00ad",
    "U+034F": "\u034f",
    "U+061C": "\u061c",
    "U+115F": "\u115f",
    "U+1160": "\u1160",
    "U+17B4": "\u17b4",
    "U+17B5": "\u17b5",
    "U+180B": "\u180b",
    "U+180F": "\u180f",
    "U+200B": "\u200b",
    "U+200F": "\u200f",
    "U+202A": "\u202a",
    "U+202E": "\u202e",
    "U+2060": "\u2060",
    "U+206F": "\u206f",
    "U+3164": "\u3164",
    "U+FE00": "\ufe00",
    "U+FE0F": "\ufe0f",
    "U+FEFF": "\ufeff",
    "U+FFA0": "\uffa0",
    "U+FFF0": "\ufff0",
    "U+FFF8": "\ufff8",
    "U+1BCA0": "\U0001bca0",
    "U+1BCA3": "\U0001bca3",
    "U+1D173": "\U0001d173",
    "U+1D17A": "\U0001d17a",
    "U+E0000": "\U000e0000",
    "U+E0FFF": "\U000e0fff",
    # Both ends of the range above are unassigned and refused by category
    # anyway; the variation selectors VS17 to VS256 (Mn) inside it are
    # refused only by the range.
    "U+E0100": "\U000e0100",
    "U+E01EF": "\U000e01ef",
    # Looks like a space, is none.
    "U+2800": "\u2800",
}


@pytest.mark.parametrize("char", list(_INVISIBLE.values()), ids=list(_INVISIBLE))
def test_invisible_and_unassigned_characters_are_refused(char: str) -> None:
    text = f"Update{char}now"
    assert nf.text_problem(text, allow_newline=True) is not None
    feed = _feed([_notice(title={"en": text}), _notice(id="clean")])
    assert [n.id for n in feed.notices] == ["clean"]


def test_every_ignorable_range_is_sampled_where_only_the_range_refuses() -> None:
    """A range whose code points are all Cf or Cn would be refused by
    category without it, so a sample from it pins nothing. Wherever a range
    holds a character of another category, the cases above must include one."""
    from unicodedata import category

    sampled = {ord(char) for char in _INVISIBLE.values()}
    for low, high in nf.DEFAULT_IGNORABLE_RANGES:
        others = {code for code in range(low, high + 1) if category(chr(code)) not in ("Cf", "Cn")}
        assert not others or others & sampled, f"U+{low:04X}..U+{high:04X} has no case outside Cf/Cn"


@pytest.mark.parametrize(
    "text",
    [
        "Cafe\u0301",  # e with a combining acute (Mn)
        "\u0915\u094d\u0937\u093f",  # Devanagari with virama (Mn) and vowel sign (Mc)
        "a\u2010b",  # hyphen, next to the U+200B to U+200F range
        "a\u180ab",  # Mongolian nirugu, next to U+180B
        "a\u2801b",  # braille dot, next to U+2800
    ],
    ids=ascii,
)
def test_combining_marks_and_neighbours_of_refused_ranges_are_allowed(text: str) -> None:
    assert nf.text_problem(text, allow_newline=False) is None


def test_a_newline_is_allowed_in_the_description_only() -> None:
    assert nf.text_problem("line one\nline two", allow_newline=True) is None
    assert nf.text_problem("line one\nline two", allow_newline=False) is not None
    feed = _feed([_notice(title={"en": "two\nlines"})])
    assert feed.notices == ()
    assert "line break" in feed.rejected[0]


def test_text_rules_accept_plain_text_in_several_scripts() -> None:
    for text in (
        "Update to 5.9.1 now: it fixes the sign-in (Audi, VW).",
        "Aktualisiere über HACS – die Anmeldung geht danach wieder.",
        "Mise à jour : la connexion fonctionne à nouveau !",
        "Zaktualizuj integrację, a logowanie znów zadziała.",
        "*Important*: 50 % of cars, #1 issue.",
    ):
        assert nf.text_problem(text, allow_newline=False) is None, text


# ── links ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        nf.LINK_PREFIX,
        nf.LINK_PREFIX + "releases/tag/5.9.1",
        nf.LINK_PREFIX + "issues/2303",
        nf.LINK_PREFIX + "blob/main/docs/NOTICES.md#rotation",
        nf.LINK_PREFIX + "discussions/",
    ],
)
def test_allowed_links(url: str) -> None:
    assert nf.is_allowed_link(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/its-me-prash/vwgroup-connect-ha/issues/1",
        "https://gitlab.com/its-me-prash/vwgroup-connect-ha/issues/1",
        "https://github.com.evil.com/its-me-prash/vwgroup-connect-ha/issues/1",
        "https://github.com@evil.com/its-me-prash/vwgroup-connect-ha/issues/1",
        "https://user@github.com/its-me-prash/vwgroup-connect-ha/issues/1",
        "https://github.com:443/its-me-prash/vwgroup-connect-ha/issues/1",
        "https://github.com/its-me-prash/vwgroup-connect-ha/../other/x",
        "https://github.com/its-me-prash/vwgroup-connect-ha/./issues",
        "https://github.com/its-me-prash/vwgroup-connect-ha/%2e%2e/other",
        "https://github.com/its-me-prash/vwgroup-connect-ha/issues\\..\\x",
        "https://github.com/its-me-prash/other-repo/issues/1",
        "https://github.com/its-me-prash/vwgroup-connect-ha-fork/issues/1",
        "https://github.com/its-me-prash/vwgroup-connect-ha",
        "https://github.com/its-me-prash/vwgroup-connect-ha/issues?q=x",
        "https://github.com/its-me-prash/vwgroup-connect-ha/issues?",
        "https://github.com/its-me-prash/vwgroup-connect-ha//issues",
        "https://github.com/its-me-prash/vwgroup-connect-ha/issues#a.b",
        "https://github.com/its-me-prash/vwgroup-connect-ha/issues#a/b",
        "https://github.com/its-me-prash/vwgroup-connect-ha/is sues",
        "https://github.com/its-me-prash/vwgroup-connect-ha/is\tsues",
        "https://github.com/its-me-prash/vwgroup-connect-ha/é",
        "HTTPS://github.com/its-me-prash/vwgroup-connect-ha/issues",
        "https://GitHub.com/its-me-prash/vwgroup-connect-ha/issues",
        "javascript:alert(1)",
        "//github.com/its-me-prash/vwgroup-connect-ha/issues",
        nf.LINK_PREFIX + "x" * 300,
        "",
        None,
        42,
    ],
    ids=repr,
)
def test_refused_links(url: object) -> None:
    assert not nf.is_allowed_link(url)


# ── selection ──────────────────────────────────────────────────────────────


def test_version_filters_min_inclusive_max_exclusive() -> None:
    feed = _feed([_notice(integration_versions={"min": "5.9.0", "max_exclusive": "5.9.2"})])
    assert _select(feed, integration_version="5.8.9") == []
    assert _select(feed, integration_version="5.9.0") == ["fix-sign-in"]
    assert _select(feed, integration_version="5.9.1") == ["fix-sign-in"]
    assert _select(feed, integration_version="5.9.2") == []
    assert _select(feed, integration_version="5.9.0b1") == []


def test_ha_version_filter() -> None:
    feed = _feed([_notice(ha_versions={"min": "2026.11.0"})])
    assert _select(feed, ha_version="2026.10.3") == []
    assert _select(feed, ha_version="2026.11.0b2") == []
    assert _select(feed, ha_version="2026.11.0") == ["fix-sign-in"]
    assert _select(feed, ha_version="2026.12.0.dev0") == ["fix-sign-in"]


def test_an_unreadable_running_version_skips_ranged_notices_only() -> None:
    feed = _feed(
        [_notice(id="ranged", integration_versions={"min": "5.0.0"}), _notice(id="open")]
    )
    assert _select(feed, integration_version="") == ["open"]
    assert _select(feed, integration_version="not a version") == ["open"]


def test_an_invalid_version_in_the_feed_rejects_that_notice() -> None:
    feed = _feed(
        [_notice(id="broken", integration_versions={"max_exclusive": "5.x"}), _notice(id="fine")]
    )
    assert [n.id for n in feed.notices] == ["fine"]


def test_brand_filter() -> None:
    feed = _feed([_notice(id="vw", brands=["volkswagen"]), _notice(id="all")])
    assert _select(feed, brands={"volkswagen"}) == ["vw", "all"]
    assert _select(feed, brands={"Volkswagen", "audi"}) == ["vw", "all"]
    assert _select(feed, brands={"audi"}) == ["all"]
    assert _select(feed, brands=set()) == ["all"]


def test_language_fallback() -> None:
    feed = _feed([_notice()])
    (exact,) = nf.select(feed, integration_version="5.9.0", ha_version="2026.11.0",
                         brands=set(), language="de", now=NOW)
    assert exact.title == "Update behebt die Anmeldung"
    (base,) = nf.select(feed, integration_version="5.9.0", ha_version="2026.11.0",
                        brands=set(), language="de-CH", now=NOW)
    assert base.title == "Update behebt die Anmeldung"
    (english,) = nf.select(feed, integration_version="5.9.0", ha_version="2026.11.0",
                           brands=set(), language="pt-BR", now=NOW)
    assert english.title == "Update to fix the sign-in"


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("pt-BR", "Brasil"),  # exact regional match wins over the base language
        ("PT-br", "Brasil"),  # in any letter case
        ("pt", "Portugal"),
        ("pt-PT", "Portugal"),  # falls back to the base language
        ("", "English"),  # no language at all: English
    ],
)
def test_language_selection(language: str, expected: str) -> None:
    feed = _feed(
        [
            _notice(
                title={"en": "English", "pt": "Portugal", "pt-BR": "Brasil"},
                description={"en": "e", "pt": "p", "pt-BR": "b"},
            )
        ]
    )
    (shown,) = nf.select(feed, integration_version="5.9.0", ha_version="2026.11.0",
                         brands=set(), language=language, now=NOW)
    assert shown.title == expected


def test_language_needs_both_texts() -> None:
    """A language with a title but no description falls back as a whole, so a
    card never mixes two languages."""
    feed = _feed([_notice(title={"en": "English title", "fr": "Titre"},
                          description={"en": "English text"})])
    (shown,) = nf.select(feed, integration_version="5.9.0", ha_version="2026.11.0",
                         brands=set(), language="fr", now=NOW)
    assert (shown.title, shown.description) == ("English title", "English text")


def test_expired_notices_are_not_selected() -> None:
    feed = _feed([_notice(expires=(NOW + timedelta(hours=1)).isoformat())])
    assert _select(feed, now=NOW + timedelta(minutes=59)) == ["fix-sign-in"]
    assert _select(feed, now=NOW + timedelta(hours=1)) == []
    assert _select(feed, now=NOW + timedelta(days=2)) == []


def test_shown_carries_everything_the_card_needs() -> None:
    url = nf.LINK_PREFIX + "releases/tag/5.9.1"
    feed = _feed([_notice(severity="error", learn_more_url=url)])
    (shown,) = nf.select(feed, integration_version="5.9.0", ha_version="2026.11.0",
                         brands=set(), language="en", now=NOW)
    assert shown.severity == "error"
    assert shown.learn_more_url == url
    assert shown.expires == NOW + timedelta(days=10)
    assert shown.description.startswith("Version 5.9.1 fixes the sign-in.")


# ── scripts/sign_notices.py ────────────────────────────────────────────────


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch, key: Ed25519PrivateKey) -> ModuleType:
    module = _load("_test_sign_notices_script", _SCRIPT_FILE)
    # The script verifies against the keys the integration ships; for the test
    # the throwaway key stands in under the id it signs with.
    monkeypatch.setitem(module.notices_feed.PUBLIC_KEYS, KEY_ID, _raw_public(key))
    return module


def _write_key(path: Path, key: Ed25519PrivateKey) -> Path:
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return path


def _today_payload(notices: list[object], **top: object) -> bytes:
    """A payload as the maintainer writes it: without ``issued`` unless given."""
    now = datetime.now(UTC).replace(microsecond=0)
    for notice in notices:
        assert isinstance(notice, dict)
        notice["expires"] = (now + timedelta(days=5)).isoformat()
    return json.dumps({**top, "notices": notices}).encode()


def _sign(script: ModuleType, pem: Path, payload: Path, out: Path) -> tuple[int, datetime, datetime]:
    before = datetime.now(UTC).replace(microsecond=0)
    code = script.main(["--key", str(pem), "--key-id", KEY_ID, str(payload), str(out)])
    return code, before, datetime.now(UTC)


def test_the_script_signs_and_the_result_verifies(
    tmp_path: Path, script: ModuleType, key: Ed25519PrivateKey, capsys
) -> None:
    pem = _write_key(tmp_path / "key.pem", key)
    payload = tmp_path / "payload.json"
    payload.write_bytes(_today_payload([_notice()]))
    out = tmp_path / "notices.json"
    code, before, after = _sign(script, pem, payload, out)
    assert code == 0
    signed = json.loads(nf.verify_envelope(out.read_bytes(), {KEY_ID: _raw_public(key)}))
    assert list(signed) == ["issued", "notices"]
    assert signed["notices"] == json.loads(payload.read_bytes())["notices"]
    # Stamped by the script: UTC, whole seconds, written with +00:00.
    assert signed["issued"].endswith("+00:00")
    issued = datetime.fromisoformat(signed["issued"])
    assert issued.microsecond == 0
    assert before <= issued <= after
    printed = capsys.readouterr()
    assert printed.err == "", "nothing to replace, nothing to say"
    assert "PRIVATE" not in printed.out + printed.err
    assert pem.read_text().splitlines()[1] not in printed.out + printed.err


@pytest.mark.parametrize(
    "given",
    ["2099-01-01T00:00:00+00:00", "2020-01-01T00:00:00+00:00", "not a time"],
    ids=["future", "past", "not a time"],
)
def test_the_script_replaces_an_issued_in_the_input(
    tmp_path: Path, script: ModuleType, key: Ed25519PrivateKey, capsys, given: str
) -> None:
    pem = _write_key(tmp_path / "key.pem", key)
    payload = tmp_path / "payload.json"
    payload.write_bytes(_today_payload([_notice()], issued=given))
    out = tmp_path / "notices.json"
    code, before, after = _sign(script, pem, payload, out)
    assert code == 0
    signed = json.loads(nf.verify_envelope(out.read_bytes(), {KEY_ID: _raw_public(key)}))
    assert before <= datetime.fromisoformat(signed["issued"]) <= after
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1 and "issued" in err[0] and "replaced" in err[0]


@pytest.mark.parametrize("raw", [b"[]", b'"text"', b"{", b'{"notices": [], "notices": []}'])
def test_the_script_refuses_a_payload_that_is_not_one_json_object(
    tmp_path: Path, script: ModuleType, key: Ed25519PrivateKey, raw: bytes
) -> None:
    pem = _write_key(tmp_path / "key.pem", key)
    payload = tmp_path / "payload.json"
    payload.write_bytes(raw)
    out = tmp_path / "notices.json"
    assert _sign(script, pem, payload, out)[0] == 1
    assert not out.exists()


def test_the_script_refuses_a_payload_with_an_invalid_notice(
    tmp_path: Path, script: ModuleType, key: Ed25519PrivateKey
) -> None:
    pem = _write_key(tmp_path / "key.pem", key)
    payload = tmp_path / "payload.json"
    payload.write_bytes(_today_payload([_notice(), _notice(id="bad", title={"en": "see [x]"})]))
    out = tmp_path / "notices.json"
    assert script.main(["--key", str(pem), "--key-id", KEY_ID, str(payload), str(out)]) == 1
    assert not out.exists()


def test_the_script_refuses_a_key_that_is_not_the_published_one(
    tmp_path: Path, script: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    def must_not_sign(*args: object) -> bytes:
        raise AssertionError("signed with a key that is not the published one")

    # Refused before signing, not only by the check of the written file.
    monkeypatch.setattr(script.notices_feed, "build_envelope", must_not_sign)
    pem = _write_key(tmp_path / "key.pem", Ed25519PrivateKey.generate())
    payload = tmp_path / "payload.json"
    payload.write_bytes(_today_payload([_notice()]))
    out = tmp_path / "notices.json"
    assert script.main(["--key", str(pem), "--key-id", KEY_ID, str(payload), str(out)]) == 1
    assert not out.exists()


def test_the_script_refuses_an_unknown_key_id(
    tmp_path: Path, script: ModuleType, key: Ed25519PrivateKey
) -> None:
    pem = _write_key(tmp_path / "key.pem", key)
    payload = tmp_path / "payload.json"
    payload.write_bytes(_today_payload([_notice()]))
    out = tmp_path / "notices.json"
    assert script.main(["--key", str(pem), "--key-id", "k77", str(payload), str(out)]) == 1
    assert not out.exists()


def test_the_script_refuses_a_key_published_under_another_key_id(
    tmp_path: Path, script: ModuleType, key: Ed25519PrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both shipped keys are published; signing with the standby under the
    id of the other must stop before anything is signed."""
    original = script.notices_feed.build_envelope

    def must_not_sign(*args: object) -> bytes:
        raise AssertionError("signed with a key published under another id")

    monkeypatch.setattr(
        script.notices_feed,
        "PUBLIC_KEYS",
        {KEY_ID: _raw_public(Ed25519PrivateKey.generate()), "t2": _raw_public(key)},
    )
    monkeypatch.setattr(script.notices_feed, "build_envelope", must_not_sign)
    pem = _write_key(tmp_path / "key.pem", key)
    payload = tmp_path / "payload.json"
    payload.write_bytes(_today_payload([_notice()]))
    out = tmp_path / "notices.json"
    assert script.main(["--key", str(pem), "--key-id", KEY_ID, str(payload), str(out)]) == 1
    assert not out.exists()

    # Control: under its own id the same key signs.
    monkeypatch.setattr(script.notices_feed, "build_envelope", original)
    assert script.main(["--key", str(pem), "--key-id", "t2", str(payload), str(out)]) == 0
    assert out.exists()


@pytest.mark.parametrize("tamper", ["signature", "payload"])
def test_the_script_removes_a_written_file_that_does_not_verify(
    tmp_path: Path,
    script: ModuleType,
    key: Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    tamper: str,
) -> None:
    original = script.notices_feed.build_envelope

    def tampered(payload: bytes, private_key: Ed25519PrivateKey, key_id: str) -> bytes:
        if tamper == "signature":
            envelope = json.loads(original(payload, private_key, key_id))
            raw = bytearray(base64.b64decode(envelope["signature"]))
            raw[0] ^= 0x01
            envelope["signature"] = base64.b64encode(bytes(raw)).decode("ascii")
            return json.dumps(envelope).encode("ascii")
        # A valid signature, but over other bytes than the ones checked.
        assert b'"warning"' in payload
        return original(payload.replace(b'"warning"', b'"error"'), private_key, key_id)

    monkeypatch.setattr(script.notices_feed, "build_envelope", tampered)
    pem = _write_key(tmp_path / "key.pem", key)
    payload = tmp_path / "payload.json"
    payload.write_bytes(_today_payload([_notice()]))
    out = tmp_path / "notices.json"
    assert script.main(["--key", str(pem), "--key-id", KEY_ID, str(payload), str(out)]) == 1
    assert not out.exists()
    err = capsys.readouterr().err
    assert "does not verify" in err and "removed" in err


@pytest.mark.parametrize(
    "form",
    [
        lambda moment: moment.astimezone(timezone(timedelta(hours=2))).isoformat(),
        lambda moment: (moment + timedelta(microseconds=123456)).isoformat(),
        lambda moment: moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        lambda moment: moment.astimezone(timezone(-timedelta(hours=5, minutes=30))).isoformat(
            timespec="minutes"
        ),
    ],
    ids=["+02:00", "microseconds", "Z", "-05:30 without seconds"],
)
def test_the_script_writes_every_expires_in_one_form(
    tmp_path: Path, script: ModuleType, key: Ed25519PrivateKey, form
) -> None:
    """Whatever form the maintainer writes, the file carries UTC to the
    second with +00:00, so no form only a newer Python reads is published."""
    moment = (datetime.now(UTC) + timedelta(days=5)).replace(second=0, microsecond=0)
    pem = _write_key(tmp_path / "key.pem", key)
    payload = tmp_path / "payload.json"
    payload.write_bytes(json.dumps({"notices": [_notice(expires=form(moment))]}).encode())
    out = tmp_path / "notices.json"
    assert script.main(["--key", str(pem), "--key-id", KEY_ID, str(payload), str(out)]) == 0
    signed = json.loads(nf.verify_envelope(out.read_bytes(), {KEY_ID: _raw_public(key)}))
    assert signed["notices"][0]["expires"] == moment.isoformat()
    assert moment.isoformat().endswith(":00+00:00")


@pytest.mark.parametrize(
    ("field", "text", "code_point"),
    [
        ("title", "Pay in ₹ now", "U+20B9"),  # Unicode 6.0
        ("description", "Update now \U0001f600", "U+1F600"),  # Unicode 6.1
    ],
    ids=["title", "description"],
)
def test_the_script_refuses_a_character_unicode_3_2_does_not_assign(
    tmp_path: Path,
    script: ModuleType,
    key: Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    field: str,
    text: str,
    code_point: str,
) -> None:
    """Assigned for the Python running this test, so the integration's own
    rules take it here; an older Python in Home Assistant may not."""
    assert nf.text_problem(text, allow_newline=True) is None

    def must_not_sign(*args: object) -> bytes:
        raise AssertionError("signed a character Unicode 3.2 does not assign")

    monkeypatch.setattr(script.notices_feed, "build_envelope", must_not_sign)
    pem = _write_key(tmp_path / "key.pem", key)
    payload = tmp_path / "payload.json"
    payload.write_bytes(_today_payload([_notice(), _notice(id="newer-char", **{field: {"en": text}})]))
    out = tmp_path / "notices.json"
    assert script.main(["--key", str(pem), "--key-id", KEY_ID, str(payload), str(out)]) == 1
    assert not out.exists()
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1
    assert err[0].startswith("refused: ")
    assert "'newer-char'" in err[0] and code_point in err[0]


def test_the_script_signs_text_that_unicode_3_2_assigns(
    tmp_path: Path, script: ModuleType, key: Ed25519PrivateKey
) -> None:
    """Control for the rule above: non-ASCII text from old blocks signs."""
    text = "Größe 5 € – தமிழ் – Mise à jour"
    pem = _write_key(tmp_path / "key.pem", key)
    payload = tmp_path / "payload.json"
    payload.write_bytes(_today_payload([_notice(title={"en": text}, description={"en": text})]))
    out = tmp_path / "notices.json"
    assert script.main(["--key", str(pem), "--key-id", KEY_ID, str(payload), str(out)]) == 0
    signed = json.loads(nf.verify_envelope(out.read_bytes(), {KEY_ID: _raw_public(key)}))
    assert signed["notices"][0]["title"]["en"] == text
