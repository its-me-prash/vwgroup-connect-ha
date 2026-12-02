# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#1917 (@InfObject) — the stale-data repair names the field behind the age.

A repair that said only "the data is about 82 hours old" left the reporter to
work out that this age was the capture time of ``target_soc`` and that the value
came from the EU Data Act portal. The repair now says both. The age itself and
the rule for when the repair appears are NOT changed; the oracle test below
holds the new code to the frozen behaviour of ``origin/main`` 752fc2e0.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.vag_connect import coordinator as C
from custom_components.vag_connect._channel_labels import channel_display_name
from custom_components.vag_connect.cariad._channel_merge import is_held_source
from custom_components.vag_connect.coordinator import (
    _capture_age_basis,
    _capture_age_s,
    _freshest_capture_age,
)
from custom_components.vag_connect.repairs import (
    _SIGNIN_STATUS_UNKNOWN,
    raise_issue_stale_data,
)

_REAL_DATETIME = datetime
NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
_VIN = "WVWZZZAUZFW000000"
_IR = "custom_components.vag_connect.repairs.ir"
_ROOT = Path(__file__).parents[1] / "custom_components" / "vag_connect"
_LANGS = ("cs", "da", "de", "en", "es", "fi", "fr", "it", "nb", "nl", "pl", "sv")
H = 3600.0
PORTAL = "eu_data_act"
LIVE = "website_authproxy"


class _Meta(type):
    def __instancecheck__(cls, obj: Any) -> bool:
        return isinstance(obj, _REAL_DATETIME)


class _FrozenDatetime(metaclass=_Meta):
    """``datetime`` as the coordinator sees it, with ``now()`` pinned to NOW."""

    fromisoformat = staticmethod(_REAL_DATETIME.fromisoformat)

    @staticmethod
    def now(tz: Any = None) -> datetime:
        return NOW if tz is None else NOW.astimezone(tz)


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(C, "datetime", _FrozenDatetime)


def ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


# ── the frozen oracle: _capture_age_s exactly as origin/main 752fc2e0 ───────


def _oracle(data: dict[str, Any]) -> float | None:
    stamps = data.get("field_captured_ts")
    if isinstance(stamps, dict):
        owners = data.get("field_sources")
        if isinstance(owners, dict):
            stamps = {
                k: v for k, v in stamps.items()
                if not is_held_source(owners.get(k))
            }
        stamps = {k: v for k, v in stamps.items() if k not in C._AGE_IGNORED_STAMPS}
        ages = [a for a in (C._age_s(v) for v in stamps.values()) if a is not None]
        if ages:
            sane = [a for a in ages if a >= 0]
            stamp_age = min(sane) if sane else min(ages)
            if C._last_seen_is_live_clock(data):
                live_age = C._age_s(data.get("last_seen_at"))
                if live_age is not None and live_age >= 0:
                    return min(stamp_age, live_age) if stamp_age >= 0 else stamp_age
            return stamp_age
    return C._age_s(data.get("last_seen_at"))


# ── (a)-(g) which field is named ────────────────────────────────────────────


def test_a_the_newest_sane_stamp_is_the_basis_and_its_owner_the_source() -> None:
    d = {
        "field_captured_ts": {"target_soc": ago(82.5), "odometer_km": ago(40)},
        "field_sources": {"target_soc": PORTAL, "odometer_km": LIVE},
        "source_channel": PORTAL,
    }
    age, basis = _capture_age_basis(d)
    assert (age, basis) == (40 * H, "odometer_km")
    assert _freshest_capture_age(d, None) == (40 * H, "odometer_km", LIVE)


def test_a_the_reporters_case_one_portal_stamp_names_target_soc() -> None:
    d = {
        "field_captured_ts": {"target_soc": ago(82.5)},
        "field_sources": {"target_soc": PORTAL, "last_seen_at": PORTAL},
        "last_seen_at": ago(16.3),
        "source_channel": PORTAL,
    }
    assert _freshest_capture_age(d, None) == (82.5 * H, "target_soc", PORTAL)


def test_b_a_live_clock_that_is_newer_wins_and_names_last_seen_at() -> None:
    d = {
        "field_captured_ts": {"target_soc": ago(82.5)},
        "field_sources": {"target_soc": PORTAL, "last_seen_at": LIVE},
        "last_seen_at": ago(16.3),
        "source_channel": f"{PORTAL}+{LIVE}",
    }
    assert _capture_age_basis(d) == (16.3 * H, "last_seen_at")
    assert _freshest_capture_age(d, None) == (16.3 * H, "last_seen_at", LIVE)


def test_b_a_live_clock_that_is_older_leaves_the_stamp_field() -> None:
    d = {
        "field_captured_ts": {"target_soc": ago(1)},
        "field_sources": {"target_soc": PORTAL, "last_seen_at": LIVE},
        "last_seen_at": ago(30),
    }
    assert _capture_age_basis(d) == (1 * H, "target_soc")


def test_c_a_batch_owner_of_last_seen_at_never_outranks_the_stamp() -> None:
    d = {
        "field_captured_ts": {"target_soc": ago(82.5)},
        "field_sources": {"target_soc": PORTAL, "last_seen_at": PORTAL},
        "last_seen_at": ago(2),
        "source_channel": f"{PORTAL}+{LIVE}",
    }
    assert _capture_age_basis(d) == (82.5 * H, "target_soc")


def test_d_without_stamps_the_basis_is_last_seen_at() -> None:
    d = {"last_seen_at": ago(5), "field_sources": {"last_seen_at": LIVE}}
    assert _capture_age_basis(d) == (5 * H, "last_seen_at")
    assert _freshest_capture_age(d, None) == (5 * H, "last_seen_at", LIVE)
    # a map whose every stamp is unusable falls through to the same answer
    d["field_captured_ts"] = {"battery_soc": "garbage", "x": None}
    assert _capture_age_basis(d) == (5 * H, "last_seen_at")


def test_d_nothing_to_measure_has_no_basis() -> None:
    assert _capture_age_basis({}) == (None, None)
    assert _capture_age_basis({"last_seen_at": "garbage"}) == (None, None)
    assert _capture_age_basis({"field_captured_ts": {}, "last_seen_at": None}) == (None, None)
    assert _freshest_capture_age({}, None) == (None, None, None)


def test_e_a_future_stamp_is_not_the_basis_while_a_sane_one_exists() -> None:
    d = {"field_captured_ts": {"a_future": ago(-6), "b_old": ago(90), "c_older": ago(95)}}
    assert _capture_age_basis(d) == (90 * H, "b_old")


def test_e_all_future_stamps_name_the_one_behind_the_negative_age() -> None:
    d = {"field_captured_ts": {"a": ago(-2), "b": ago(-9), "c": ago(-5)}}
    age, basis = _capture_age_basis(d)
    assert age == -9 * H
    assert basis == "b"
    assert age == _capture_age_s(d)


def test_f_a_stamp_on_a_held_source_field_is_never_the_basis() -> None:
    d = {
        "field_captured_ts": {"obd_speed": ago(0.1), "target_soc": ago(82)},
        "field_sources": {"obd_speed": "drivepulse", "target_soc": PORTAL},
    }
    assert _capture_age_basis(d) == (82 * H, "target_soc")


def test_f_the_climatisation_stamps_are_never_the_basis() -> None:
    d = {
        "field_captured_ts": {
            "climatisation_state": ago(0.1),
            "climatisation_reason": ago(0.2),
            "target_soc": ago(60),
        },
    }
    assert _capture_age_basis(d) == (60 * H, "target_soc")
    only = {"field_captured_ts": {"climatisation_state": ago(0.1)}, "last_seen_at": ago(20)}
    assert _capture_age_basis(only) == (20 * H, "last_seen_at")


def test_g_an_exact_tie_between_fields_takes_the_smallest_key() -> None:
    a = {"zeta": ago(10), "alpha": ago(10), "mid": ago(10)}
    b = dict(reversed(list(a.items())))
    assert _capture_age_basis({"field_captured_ts": a}) == (10 * H, "alpha")
    assert _capture_age_basis({"field_captured_ts": b}) == (10 * H, "alpha")
    c = {"zeta": ago(-3), "alpha": ago(-3)}
    assert _capture_age_basis({"field_captured_ts": c}) == (-3 * H, "alpha")


def test_g_a_tie_between_stamp_and_last_seen_at_keeps_the_stamp_field() -> None:
    d = {
        "field_captured_ts": {"target_soc": ago(12)},
        "field_sources": {"last_seen_at": LIVE},
        "last_seen_at": ago(12),
    }
    assert _capture_age_basis(d) == (12 * H, "target_soc")


# ── (h) behaviour preservation against the frozen original ──────────────────

_FIELDS = (
    "battery_soc", "target_soc", "odometer_km", "range_km", "plug_state",
    "climatisation_state", "climatisation_reason", "doors", "fuel_level",
    "obd_speed",
)
_OWNERS = (
    "eu_data_act", "website_authproxy", "drivepulse", "tibber", "", None,
    "  ", 5, "data_act_portal", "skoda_official", "DrivePulse",
)
_CHANNELS = (
    None, "", " ", "eu_data_act", "eu_data_act+website_authproxy", "drivepulse",
    "tibber", "website_authproxy+drivepulse", "skoda_official", 7,
    "eu_data_act+tibber",
)


def _stamp_value(rng: random.Random) -> Any:
    hours = rng.randint(-24, 400) / 2  # half-hour grid: ties and negatives
    kind = rng.random()
    if kind < 0.55:
        return ago(hours)
    if kind < 0.65:
        return ago(hours).replace("+00:00", "Z")
    if kind < 0.8:
        return NOW - timedelta(hours=hours)  # aware datetime
    if kind < 0.85:
        return (NOW - timedelta(hours=hours)).replace(tzinfo=None)  # naive
    return rng.choice(["garbage", "", None, 5, [], "2026-13-45T00:00:00"])


def _snapshot(rng: random.Random) -> dict[str, Any]:
    d: dict[str, Any] = {}
    shape = rng.random()
    if shape < 0.1:
        pass
    elif shape < 0.18:
        d["field_captured_ts"] = rng.choice([None, "x", [], 7, {}])
    else:
        keys = rng.sample(_FIELDS, rng.randint(1, 5))
        d["field_captured_ts"] = {k: _stamp_value(rng) for k in keys}
    owners_shape = rng.random()
    if owners_shape < 0.2:
        pass
    elif owners_shape < 0.28:
        d["field_sources"] = rng.choice([None, "x", [], 3])
    else:
        owners = {
            k: rng.choice(_OWNERS)
            for k in rng.sample(_FIELDS + ("last_seen_at",), rng.randint(0, 6))
        }
        d["field_sources"] = owners
    if rng.random() < 0.8:
        d["last_seen_at"] = _stamp_value(rng)
    ch = rng.choice(_CHANNELS)
    if ch is not None:
        d["source_channel"] = ch
    return d


def test_h_age_is_identical_to_the_frozen_original_over_random_snapshots() -> None:
    rng = random.Random(1917)
    seen_basis: set[str | None] = set()
    for _ in range(3000):
        d = _snapshot(rng)
        want = _oracle(d)
        assert _capture_age_s(d) == want, d
        age, basis = _capture_age_basis(d)
        assert age == want, d
        assert (basis is None) == (age is None), d
        seen_basis.add(basis)
    # the sample must really exercise both branches, or the oracle proves little
    assert "last_seen_at" in seen_basis
    assert len(seen_basis - {None, "last_seen_at"}) >= 4
    assert None in seen_basis


def test_h_the_basis_stamp_really_has_the_returned_age() -> None:
    """A named field must carry exactly the age that is reported for it."""
    rng = random.Random(7)
    for _ in range(2000):
        d = _snapshot(rng)
        age, basis = _capture_age_basis(d)
        if basis is None:
            continue
        if basis == "last_seen_at":
            raw = d.get("last_seen_at")
        else:
            raw = d["field_captured_ts"][basis]
        assert C._age_s(raw) == age, (basis, d)


# ── (i) the previous-snapshot helper ────────────────────────────────────────


def _snap(stamp_h: float, field: str, owner: Any) -> dict[str, Any]:
    return {
        "field_captured_ts": {field: ago(stamp_h)},
        "field_sources": {field: owner},
    }


def test_i_a_fresher_previous_snapshot_brings_its_own_field_and_source() -> None:
    cur = _snap(90, "target_soc", PORTAL)
    prev = _snap(10, "odometer_km", LIVE)
    assert _freshest_capture_age(cur, prev) == (10 * H, "odometer_km", LIVE)


def test_i_the_current_snapshot_wins_when_fresher_or_equal() -> None:
    cur = _snap(10, "target_soc", PORTAL)
    assert _freshest_capture_age(cur, _snap(90, "odometer_km", LIVE)) == (
        10 * H, "target_soc", PORTAL,
    )
    assert _freshest_capture_age(cur, _snap(10, "odometer_km", LIVE)) == (
        10 * H, "target_soc", PORTAL,
    )


def test_i_no_previous_or_an_unusable_one_leaves_the_current() -> None:
    cur = _snap(90, "target_soc", PORTAL)
    for prev in (None, "x", [], {}, {"last_seen_at": "garbage"}):
        assert _freshest_capture_age(cur, prev) == (90 * H, "target_soc", PORTAL)


def test_i_a_current_without_an_age_takes_the_previous() -> None:
    prev = _snap(30, "odometer_km", LIVE)
    assert _freshest_capture_age({}, prev) == (30 * H, "odometer_km", LIVE)


def test_i_both_without_an_age_have_no_basis() -> None:
    assert _freshest_capture_age({}, {}) == (None, None, None)
    assert _freshest_capture_age({}, None) == (None, None, None)


def test_i_the_source_is_read_from_the_winning_snapshot_only() -> None:
    cur = _snap(90, "target_soc", PORTAL)
    prev = {"field_captured_ts": {"target_soc": ago(10)}}  # no owner recorded
    # same field name in both, but the previous wins and has no source
    assert _freshest_capture_age(cur, prev) == (10 * H, "target_soc", None)


def test_i_a_blank_or_non_string_source_is_none() -> None:
    for owner in ("", "   ", None, 5, ["x"]):
        got = _freshest_capture_age(_snap(5, "target_soc", owner), None)
        assert got == (5 * H, "target_soc", None), repr(owner)
    assert _freshest_capture_age(
        {"field_captured_ts": {"a": ago(5)}, "field_sources": "oops"}, None
    ) == (5 * H, "a", None)


# ── (j) the repair ──────────────────────────────────────────────────────────


def _raise(lang: str = "en", **kw: Any) -> dict:
    hass = MagicMock()
    hass.config.language = lang
    with patch(_IR) as ir:
        raise_issue_stale_data(
            hass, "entry1", _VIN,
            masked_vin="***000000", age_hours=82, car="Audi Q6 e-tron", **kw,
        )
    return ir.async_create_issue.call_args.kwargs


@pytest.mark.parametrize("failed", [False, True])
def test_j_both_texts_get_field_and_source(failed: bool) -> None:
    got = _raise(
        basis_field="target_soc", basis_source="eu_data_act", signin_failed=failed,
    )
    assert got["translation_key"] == ("stale_data_signin" if failed else "stale_data")
    ph = got["translation_placeholders"]
    assert ph["field"] == "target_soc"
    assert ph["source"] == channel_display_name("eu_data_act") == "EU Data Act portal"
    assert ph["age"] == "82"


@pytest.mark.parametrize("failed", [False, True])
def test_j_a_missing_field_and_source_show_the_unknown_word(failed: bool) -> None:
    ph = _raise("de", signin_failed=failed)["translation_placeholders"]
    assert ph["field"] == "unbekannt"
    assert ph["source"] == "unbekannt"


# The noun in front of {source} in each translation, and the form of "unknown"
# that agrees with it. Written out here rather than read from repairs.py, so a
# wrong entry there cannot also be the expectation.
_SOURCE_AGREEMENT = {
    "cs": ("zdroj", "neznámý"), "da": ("kilde", "ukendt"),
    "de": ("Quelle", "unbekannt"), "en": ("source", "unknown"),
    "es": ("fuente", "desconocida"), "fi": ("lähde", "tuntematon"),
    "fr": ("source", "inconnue"), "it": ("fonte", "sconosciuta"),
    "nb": ("kilde", "ukjent"), "nl": ("bron", "onbekend"),
    "pl": ("źródło", "nieznane"), "sv": ("källa", "okänd"),
}


def test_j_the_agreement_table_covers_every_language() -> None:
    assert set(_SOURCE_AGREEMENT) == set(_LANGS)


@pytest.mark.parametrize("lang", _LANGS)
def test_j_the_unknown_word_follows_the_ui_language(lang: str) -> None:
    ph = _raise(lang)["translation_placeholders"]
    assert ph["field"] == _SIGNIN_STATUS_UNKNOWN[lang]
    assert ph["source"] == _SOURCE_AGREEMENT[lang][1]


@pytest.mark.parametrize("lang", _LANGS)
@pytest.mark.parametrize("key", ["stale_data", "stale_data_signin"])
def test_j_the_source_word_agrees_with_the_noun_in_front_of_it(lang: str, key: str) -> None:
    noun, word = _SOURCE_AGREEMENT[lang]
    text = _description(_ROOT / f"translations/{lang}.json", key)
    # "(fuente: {source})", French with its space before the colon
    assert re.search(r"\(" + re.escape(noun) + r" ?: \{source\}\)", text), (lang, key)
    assert _raise(lang)["translation_placeholders"]["source"] == word


@pytest.mark.parametrize("lang", ["es", "fr", "it", "pl", "sv"])
def test_j_the_sign_in_status_word_is_unchanged_where_the_forms_differ(lang: str) -> None:
    # #2284's "HTTP status: …" word agrees with "status", not with "source"
    ph = _raise(lang, signin_failed=True)["translation_placeholders"]
    assert ph["status"] == _SIGNIN_STATUS_UNKNOWN[lang] != ph["source"]


def test_j_a_regional_ui_language_uses_its_base_language() -> None:
    ph = _raise("fr-CH")["translation_placeholders"]
    assert ph["source"] == "inconnue"
    assert ph["field"] == "inconnu"
    assert _raise("xx")["translation_placeholders"]["source"] == "unknown"


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_j_a_blank_source_is_unknown_not_an_empty_label(blank: Any) -> None:
    ph = _raise("en", basis_field="odometer_km", basis_source=blank)["translation_placeholders"]
    assert ph["field"] == "odometer_km"
    assert ph["source"] == "unknown"


def test_j_an_unmapped_token_is_shown_as_is_never_hidden() -> None:
    ph = _raise(basis_field="x", basis_source="some_new_channel")["translation_placeholders"]
    assert ph["source"] == "some_new_channel"


def test_j_the_old_placeholders_are_untouched() -> None:
    ph = _raise(signin_failed=True, signin_status=403)["translation_placeholders"]
    assert ph["car"] == "Audi Q6 e-tron"
    assert ph["vin"] == "***000000"
    assert ph["age"] == "82"
    assert ph["status"] == "403"
    assert "status" not in _raise()["translation_placeholders"]


def _coord() -> Any:
    c = C.VagConnectCoordinator.__new__(C.VagConnectCoordinator)
    c.hass = MagicMock()
    c.hass.async_add_executor_job = AsyncMock(return_value=None)
    c.entry = MagicMock()
    c.entry.data = {"brand": "skoda", "username": "t@t.com", "password": "x", "spin": ""}
    c.entry.options = {"scan_interval": 10}
    c.entry.entry_id = "entryX"
    c._vehicles_lock = threading.Lock()
    cl = MagicMock()
    cl._image_data = {}
    cl._eu_portal = None
    cl._supplementary_eu_portal = None
    c._cariad_client = cl
    c.vehicle_static_info = {}
    c._was_available = True
    c.data = None
    c.vehicles = {}
    return c


def test_j_the_coordinator_hands_the_basis_to_the_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(C, "datetime", _REAL_DATETIME)  # _enrich uses the real clock
    now = datetime.now(tz=timezone.utc)
    data = {
        "vin": _VIN, "latitude": None, "longitude": None,
        "field_captured_ts": {"target_soc": (now - timedelta(hours=82.5)).isoformat()},
        "field_sources": {"target_soc": PORTAL},
    }
    with patch("custom_components.vag_connect.repairs.raise_issue_stale_data") as raise_m, \
            patch("custom_components.vag_connect.repairs.clear_stale_data_issue"):
        asyncio.run(_coord()._enrich(data))
    raise_m.assert_called_once()
    kw = raise_m.call_args.kwargs
    assert kw["basis_field"] == "target_soc"
    assert kw["basis_source"] == PORTAL
    assert kw["age_hours"] == 82


# ── (k) every language carries both placeholders, once, in both texts ───────


def _description(path: Path, key: str) -> str:
    return json.loads(path.read_text(encoding="utf-8"))["issues"][key]["description"]


@pytest.mark.parametrize("lang", _LANGS + ("strings",))
@pytest.mark.parametrize("key", ["stale_data", "stale_data_signin"])
def test_k_field_and_source_appear_exactly_once(lang: str, key: str) -> None:
    path = _ROOT / ("strings.json" if lang == "strings" else f"translations/{lang}.json")
    text = _description(path, key)
    assert text.count("{field}") == 1, (lang, key)
    assert text.count("{source}") == 1, (lang, key)
    assert "`{field}`" in text, (lang, key)
    # the new sentence sits in the first paragraph, right after the one with {age}
    first = text.split("\n\n")[0]
    assert "{age}" in first and "{field}" in first and "{source}" in first, (lang, key)
    assert text.count("{age}") == 1
