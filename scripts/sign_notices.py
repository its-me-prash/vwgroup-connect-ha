#!/usr/bin/env python3
# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sign a notices payload for the ``notices`` branch (#2303).

Usage:
    python scripts/sign_notices.py --key <private.pem> --key-id k1 payload.json notices.json

The script stamps ``issued`` itself with the current time in UTC, to the
second. Every installation ignores a file whose ``issued`` is older than the
newest one it accepted, so a copied or hand-written time stamp could hide a
correction or block the next file; an ``issued`` in the input is replaced, and
one line on stderr says so. Every ``expires`` is written in the same form
(UTC, to the second, ``+00:00``), which every Python version reads alike.

The stamped payload is checked with the very code the integration runs
(``custom_components/vag_connect/notices_feed.py``, loaded without Home
Assistant), and nothing is signed unless every notice in it passes. On top of
that, every character of every title and description must be assigned in
Unicode 3.2: the integration refuses unassigned characters by the Unicode
version of the Python it runs on, which may be older than the one signing, and
the database of Unicode 3.2 ships with every Python. The key
must be the one published under ``--key-id`` in ``PUBLIC_KEYS``. The envelope
is written, and the written file is then verified again against those PUBLIC
keys. Only when that succeeds does the script exit 0; on any failure the
output file is removed again, so a file that the integration would refuse is
never left lying around to be published.

No key material is ever printed. A passphrase-protected key asks for the
passphrase on the terminal. The script needs the ``cryptography`` and
``awesomeversion`` packages. See docs/NOTICES.md for the whole procedure.
"""
from __future__ import annotations

import argparse
import base64
from datetime import UTC, datetime
import getpass
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType
from typing import Any
import unicodedata

_FEED_MODULE = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "vag_connect"
    / "notices_feed.py"
)


def load_feed_module() -> ModuleType:
    """``notices_feed`` straight from its file.

    Importing it as ``custom_components.vag_connect.notices_feed`` would run the
    package ``__init__``, which needs Home Assistant. The module itself has no
    relative imports, so it loads on its own.
    """
    spec = importlib.util.spec_from_file_location("vag_connect_notices_feed", _FEED_MODULE)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {_FEED_MODULE}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves the module through sys.modules while the class body runs.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


notices_feed = load_feed_module()


def _fail(message: str) -> int:
    print(f"refused: {message}", file=sys.stderr)
    return 1


def _canonical_time(moment: datetime) -> str:
    """UTC, to the second, with ``+00:00``: read alike by every Python."""
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def stamp_issued(raw: bytes, now: datetime) -> tuple[bytes, bool]:
    """The payload with ``issued`` set to ``now`` and every ``expires`` in
    canonical form (both UTC, whole seconds, ``+00:00``).

    Returns the bytes to sign and whether the input carried an ``issued`` of
    its own. Raises ``ValueError`` when the input is not a JSON object; every
    other rule is left to ``parse_payload``, which sees the stamped bytes. An
    ``expires`` that is not a time is left as it is, so that check names it.
    """
    try:
        data: Any = notices_feed.strict_json(raw)
    except RecursionError:
        raise ValueError("the payload is not valid JSON") from None
    if not isinstance(data, dict):
        raise ValueError("the payload is not a JSON object")
    had_issued = "issued" in data
    items = data.get("notices")
    for item in items if isinstance(items, list) else ():
        if isinstance(item, dict) and "expires" in item:
            expires = notices_feed.parse_time(item["expires"])
            if expires is not None:
                item["expires"] = _canonical_time(expires)
    stamp = _canonical_time(now)
    stamped = {"issued": stamp, **{k: v for k, v in data.items() if k != "issued"}}
    text = json.dumps(stamped, ensure_ascii=False, indent=2) + "\n"
    return text.encode("utf-8"), had_issued


def unassigned_in_unicode_3_2(feed: Any) -> str | None:
    """Why a title or description is refused for older Pythons, or ``None``.

    Names the notice id, the text and the code point of the first character
    that Unicode 3.2 does not assign.
    """
    for notice in feed.notices:
        for field, texts in (("title", notice.title), ("description", notice.description)):
            for lang, text in texts.items():
                for char in text:
                    if unicodedata.ucd_3_2_0.category(char) == "Cn":
                        return (
                            f"notice {notice.id!r}: the {field} ({lang}) contains "
                            f"U+{ord(char):04X}, which Unicode 3.2 does not assign; "
                            "an installation on an older Python could drop the "
                            "notice, so use another character"
                        )
    return None


def _load_private_key(path: Path) -> object:
    from cryptography.hazmat.primitives import serialization

    data = path.read_bytes()
    try:
        return serialization.load_pem_private_key(data, password=None)
    except TypeError:
        # The key is encrypted; ask without echo. The passphrase is not kept.
        passphrase = getpass.getpass("Passphrase for the signing key: ").encode("utf-8")
        return serialization.load_pem_private_key(data, password=passphrase)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sign a notices payload.")
    ap.add_argument("--key", required=True, help="PEM file of the Ed25519 private key")
    ap.add_argument("--key-id", required=True, help="key id, e.g. k1")
    ap.add_argument("payload", help="the payload JSON; this script sets issued")
    ap.add_argument("out", help="where to write the signed envelope")
    args = ap.parse_args(argv)

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    public_keys = notices_feed.PUBLIC_KEYS
    if args.key_id not in public_keys:
        return _fail(
            f"key id {args.key_id!r} is not in PUBLIC_KEYS of notices_feed.py; "
            "installations could not verify it"
        )

    now = datetime.now(UTC)
    try:
        payload, had_issued = stamp_issued(Path(args.payload).read_bytes(), now)
    except ValueError as err:
        return _fail(f"the payload is not valid: {err}")
    if had_issued:
        print(
            "note: the issued time in the payload was replaced with the current time",
            file=sys.stderr,
        )
    try:
        feed = notices_feed.parse_payload(payload, now)
    except notices_feed.NoticeFeedError as err:
        return _fail(f"the payload is not valid: {err}")
    if feed.rejected:
        for reason in feed.rejected:
            print(f"  {reason}", file=sys.stderr)
        return _fail(f"{len(feed.rejected)} notice(s) would be dropped by the integration")
    unassigned = unassigned_in_unicode_3_2(feed)
    if unassigned is not None:
        return _fail(unassigned)

    try:
        private_key = _load_private_key(Path(args.key))
    except (ValueError, TypeError):
        return _fail("the key file could not be read as a private key")
    if not isinstance(private_key, Ed25519PrivateKey):
        return _fail("the key is not an Ed25519 private key")
    own_public = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    if base64.b64encode(own_public).decode("ascii") != public_keys[args.key_id]:
        return _fail(f"this key does not belong to key id {args.key_id!r}")

    envelope = notices_feed.build_envelope(payload, private_key, args.key_id)
    if len(envelope) > notices_feed.MAX_FEED_BYTES:
        return _fail(
            f"the signed file would be {len(envelope)} bytes, the integration reads "
            f"at most {notices_feed.MAX_FEED_BYTES}"
        )

    out = Path(args.out)
    out.write_bytes(envelope)
    try:
        written = out.read_bytes()
        verified = notices_feed.verify_envelope(written, public_keys)
        notices_feed.parse_payload(verified, datetime.now(UTC))
        if verified != payload:
            raise notices_feed.NoticeFeedError("the signed payload differs from the checked one")
    except notices_feed.NoticeFeedError as err:
        out.unlink(missing_ok=True)
        return _fail(f"the written file does not verify ({err}); it was removed")

    print(f"signed with {args.key_id}: {out}")
    print(f"  issued  {feed.issued.isoformat()}")
    for notice in feed.notices:
        print(f"  {notice.id}  {notice.severity}  expires {notice.expires.isoformat()}")
    if not feed.notices:
        print("  (no notices: installations remove every notice card)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
