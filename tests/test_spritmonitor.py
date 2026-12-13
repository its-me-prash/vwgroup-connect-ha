# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Spritmonitor.de charging log: plug-ins, sessions, the entry, the API, the push.

Pure parts (``spritmonitor.py``) run without Home Assistant. The push
(``spritmonitor_push.py``) and the options steps need it (``ha_required``).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.vag_connect import spritmonitor as sm

VIN_A = "TMBZZZNYTESTCAR01"
VIN_B = "TMBZZZNYTESTCAR02"
T0 = datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc)
BERLIN = ZoneInfo("Europe/Berlin")


def _poll(**values: Any) -> dict[str, Any]:
    vehicle: dict[str, Any] = {
        "plug_connected": False,
        "is_charging": False,
        "odometer_km": 24150,
        "battery_soc": 63,
    }
    vehicle.update(values)
    return vehicle


def _charge(state: dict[str, Any], *, start: datetime = T0, soc_end: int = 85) -> None:
    """One evening: unplugged, plugged + charging, plugged + done, unplugged."""
    sm.observe(state, _poll(), start - timedelta(minutes=10))
    sm.observe(state, _poll(plug_connected=True, is_charging=True), start + timedelta(minutes=5))
    sm.observe(
        state,
        _poll(plug_connected=True, is_charging=True, battery_soc=70),
        start + timedelta(minutes=60),
    )
    sm.observe(
        state,
        _poll(plug_connected=True, battery_soc=soc_end),
        start + timedelta(hours=3),
    )
    sm.observe(state, _poll(battery_soc=soc_end), start + timedelta(hours=10))


def _target(**values: Any) -> sm.Target:
    data: dict[str, Any] = {
        "vehicle": 1777971,
        "tank": 1,
        "label": "Skoda Enyaq",
        "since": (T0 - timedelta(days=1)).isoformat(),
    }
    data.update(values)
    target = sm.Target.from_dict(data)
    assert target is not None
    return target


def _session(
    start: datetime = T0 + timedelta(minutes=2),
    kwh: float | None = 18.76,
    minutes: int | None = 128,
    current: str | None = "AC",
    end_soc: float | None = None,
) -> sm.Session:
    return sm.Session(start=start, kwh=kwh, minutes=minutes, current=current, end_soc=end_soc)


# ───────────────────────────── plug-ins ────────────────────────────────────


def test_a_charge_becomes_one_closed_plugin() -> None:
    state: dict[str, Any] = {}
    _charge(state)
    assert state["open"] is None
    (plugin,) = state["plugins"]
    assert plugin["odometer"] == 24150
    # the level while charging is not the end level; the one after is
    assert plugin["soc_done"] == 85
    assert plugin["soc_settled"] == 85
    assert sm._time(plugin["after"]) == T0 - timedelta(minutes=10)


def test_level_while_charging_is_never_the_end_level() -> None:
    state: dict[str, Any] = {}
    sm.observe(state, _poll(plug_connected=True, is_charging=True, battery_soc=70), T0)
    assert state["open"]["soc_done"] is None


def test_driving_off_before_the_next_poll_keeps_no_settled_level() -> None:
    state: dict[str, Any] = {}
    sm.observe(state, _poll(plug_connected=True, battery_soc=85), T0)
    sm.observe(state, _poll(odometer_km=24170, battery_soc=80), T0 + timedelta(hours=1))
    (plugin,) = state["plugins"]
    assert "soc_settled" not in plugin
    assert plugin["soc_done"] == 85
    assert plugin["odometer"] == 24150


def test_unknown_plug_state_changes_nothing() -> None:
    state: dict[str, Any] = {}
    assert sm.observe(state, _poll(plug_connected=None, is_charging=None), T0) is False
    assert state == {}


def test_held_push_values_never_leave() -> None:
    state: dict[str, Any] = {}
    vehicle = _poll(plug_connected=True, field_sources={"battery_soc": "obd_link"})
    with patch.object(sm, "is_held_source", side_effect=lambda owner: owner == "obd_link"):
        sm.observe(state, vehicle, T0)
    assert state["open"]["soc_done"] is None
    assert state["open"]["odometer"] == 24150


def test_a_stale_plugged_report_ends_when_the_car_moves() -> None:
    state: dict[str, Any] = {}
    sm.observe(state, _poll(plug_connected=True, battery_soc=85), T0)
    # the backend still says "connected", but the car has driven 30 km
    sm.observe(
        state, _poll(plug_connected=True, odometer_km=24180, battery_soc=70),
        T0 + timedelta(hours=2),
    )
    assert state["open"] is None
    (plugin,) = state["plugins"]
    assert plugin["odometer"] == 24150 and plugin["soc_done"] == 85


def test_old_plugins_are_trimmed() -> None:
    state: dict[str, Any] = {}
    for day in range(sm.KEEP_PLUGINS + 5):
        _charge(state, start=T0 + timedelta(days=day))
    assert len(state["plugins"]) == sm.KEEP_PLUGINS


# ───────────────────────────── sessions ────────────────────────────────────


def test_sessions_read_every_brands_start_key() -> None:
    vehicle = {
        "recent_charging_sessions": [
            {"started_at": "2026-12-10T21:02:00Z", "kwh": 18.76, "duration_min": 128},
            {"start": "2026-12-08T18:00:00+00:00", "kwh": 10.0, "duration_min": 60},
            {"timestamp": "2026-12-06T18:00:00Z", "kwh": 5.5, "current_type": "dc"},
            {"kwh": 1.0},
        ]
    }
    sessions = sm.sessions_of(vehicle)
    assert [s.kwh for s in sessions] == [5.5, 10.0, 18.76]
    assert sessions[0].current == "DC"


def test_last_session_fields_fill_in_the_list_entry() -> None:
    vehicle = {
        "recent_charging_sessions": [
            {"started_at": "2026-12-10T21:02:00Z", "kwh": 18.76, "duration_min": 128,
             "end_soc": 85},
        ],
        "last_charging_session_start": "2026-12-10T21:02:00Z",
        "last_charging_session_kwh": 18.76,
        "last_charging_session_current_type": "AC",
    }
    (session,) = sm.sessions_of(vehicle)
    assert session.current == "AC"
    assert session.minutes == 128
    assert session.end_soc == 85


def test_a_session_belongs_to_the_plugin_it_started_in() -> None:
    state: dict[str, Any] = {}
    _charge(state, start=T0)
    _charge(state, start=T0 + timedelta(days=1))
    first, second = state["plugins"]
    sessions = [_session(T0 + timedelta(minutes=2)), _session(T0 + timedelta(days=1, minutes=3))]
    win1 = sm.plugin_window(first, None)
    win2 = sm.plugin_window(second, first)
    assert win1 is not None and win2 is not None
    assert sm.sessions_in(sessions, win1) == [sessions[0]]
    assert sm.sessions_in(sessions, win2) == [sessions[1]]


def test_report_lag_reaches_back_but_not_into_the_plugin_before() -> None:
    state: dict[str, Any] = {}
    _charge(state, start=T0)
    before = state["plugins"][0]
    plugin = {"first": (T0 + timedelta(hours=11)).isoformat(),
              "after": (T0 + timedelta(hours=10, minutes=30)).isoformat(),
              "until": (T0 + timedelta(hours=12)).isoformat()}
    window = sm.plugin_window(plugin, before)
    assert window is not None
    # the lag would reach to 09:30 after T0, the plug-in before ended at 10:00
    assert window[0] == T0 + timedelta(hours=10)


# ───────────────────────────── the entry ───────────────────────────────────


def _plugin() -> dict[str, Any]:
    state: dict[str, Any] = {}
    _charge(state)
    return state["plugins"][0]


def test_partial_charge_entry() -> None:
    entry = sm.charge_entry(
        _plugin(), [_session()], vin=VIN_A, target=_target(), tz=BERLIN, salt="s"
    )
    assert entry.skip is None and entry.form is not None
    form = entry.form
    assert form["date"] == "11.12.2026"  # ended after midnight in Berlin
    assert form["odometer"] == "24150"
    assert form["quantity"] == "18.76"
    assert form["quantityunitid"] == "5"
    assert form["fuelsortid"] == "19"
    assert form["type"] == "notfull"
    assert form["percent"] == "85"
    assert form["charge_info"] == "ac,source_vehicle"
    assert form["charging_duration"] == "128"
    assert len(form["clientid"]) == 32
    assert "note" not in form and "price" not in form


def test_full_and_first() -> None:
    plugin = _plugin()
    plugin["soc_settled"] = 100
    full = sm.charge_entry(plugin, [_session()], vin=VIN_A, target=_target(), tz=BERLIN, salt="s")
    assert full.form is not None and full.form["type"] == "full"
    assert "percent" not in full.form
    first = sm.charge_entry(
        plugin, [_session()], vin=VIN_A, target=_target(), tz=BERLIN, salt="s", first=True
    )
    assert first.form is not None
    assert first.form["type"] == "first" and first.form["percent"] == "100"


def test_porsche_end_level_comes_first() -> None:
    entry = sm.charge_entry(
        _plugin(), [_session(end_soc=80)], vin=VIN_A, target=_target(), tz=BERLIN, salt="s"
    )
    assert entry.form is not None and entry.form["percent"] == "80"


def test_two_sessions_of_one_plugin_make_one_entry() -> None:
    sessions = [
        _session(kwh=10, minutes=60, current="AC"),
        _session(T0 + timedelta(hours=2), kwh=2.5, minutes=10, current="DC"),
    ]
    entry = sm.charge_entry(_plugin(), sessions, vin=VIN_A, target=_target(), tz=BERLIN, salt="s")
    assert entry.form is not None
    assert entry.form["quantity"] == "12.5"
    assert entry.form["charging_duration"] == "70"
    assert entry.form["charge_info"] == "source_vehicle"


def test_miles_logbook_gets_miles() -> None:
    entry = sm.charge_entry(
        _plugin(), [_session()], vin=VIN_A, target=_target(trip_unit="mi"), tz=BERLIN, salt="s"
    )
    assert entry.form is not None and entry.form["odometer"] == "15006"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"kwh": None}, "no_energy"),
        ({"kwh": 0.001}, "no_energy"),
    ],
)
def test_incomplete_session_is_not_sent(change: dict[str, Any], reason: str) -> None:
    entry = sm.charge_entry(
        _plugin(), [_session(**change)], vin=VIN_A, target=_target(), tz=BERLIN, salt="s"
    )
    assert entry.form is None and entry.skip == reason


def test_plugin_without_odometer_is_not_sent() -> None:
    plugin = _plugin()
    plugin["odometer"] = None
    assert sm.charge_entry(
        plugin, [_session()], vin=VIN_A, target=_target(), tz=BERLIN, salt="s"
    ).skip == "no_odometer"


def test_plugin_without_end_level_goes_as_partial_without_one() -> None:
    plugin = _plugin()
    plugin["soc_done"] = None
    plugin.pop("soc_settled")
    entry = sm.charge_entry(
        plugin, [_session()], vin=VIN_A, target=_target(), tz=BERLIN, salt="s"
    )
    assert entry.form is not None
    assert entry.form["type"] == "notfull" and "percent" not in entry.form
    assert entry.form["quantity"] == "18.76"
    first = sm.charge_entry(
        plugin, [_session()], vin=VIN_A, target=_target(), tz=BERLIN, salt="s", first=True
    )
    assert first.form is not None
    assert first.form["type"] == "first" and "percent" not in first.form


def test_client_id_is_stable_and_salted() -> None:
    one = sm.client_id(VIN_A, "2026-12-10T21:05:00+00:00", "salt")
    assert one == sm.client_id(VIN_A, "2026-12-10T21:05:00+00:00", "salt")
    assert one != sm.client_id(VIN_A, "2026-12-10T21:05:00+00:00", "other")
    assert one != sm.client_id(VIN_B, "2026-12-10T21:05:00+00:00", "salt")
    assert VIN_A not in one


def test_target_round_trip_and_settings() -> None:
    target = _target(fuelsort=24)
    assert sm.Target.from_dict(target.as_dict()) == target
    assert sm.targets_from({VIN_A: target.as_dict(), VIN_B: {"vehicle": "x"}}) == {VIN_A: target}
    # a target without its start never sends (no backfill)
    assert sm.targets_from({VIN_A: {**target.as_dict(), "since": None}}) == {}
    assert sm.fuelsort(3) == sm.FUELSORT_ELECTRICITY


# ───────────────────────────── the API ─────────────────────────────────────


class _Resp:
    def __init__(self, status: int, body: Any = None) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def json(self, content_type: Any = None) -> Any:
        return self._body


class _Session:
    """A fake aiohttp session answering by path."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def request(self, method: str, url: str, **kw: Any) -> _Resp:
        path = url.removeprefix(sm.API_URL)
        self.calls.append((method, path, kw))
        answer = self.answers[path]
        if isinstance(answer, list) and answer and isinstance(answer[0], _Resp):
            return answer.pop(0)
        if isinstance(answer, _Resp):
            return answer
        return _Resp(200, answer)


def test_add_sends_the_form_with_app_id_and_token() -> None:
    session = _Session({"vehicle/1777971/tank/1/fueling.json": {"errors": 0, "id": 65914788}})
    added = asyncio.run(sm.async_add(session, token="tok", target=_target(), form={"a": "1"}))
    assert added == sm.AddResult(sm.Result.OK, entry_id=65914788)
    method, _, kw = session.calls[0]
    assert method == "POST" and kw["data"] == {"a": "1"}
    assert kw["headers"]["Application-Id"] == sm.APP_ID
    assert kw["headers"]["Authorization"] == "Bearer tok"
    assert kw["headers"]["User-Agent"].startswith("VWGroupConnect/HomeAssistant")


@pytest.mark.parametrize(
    ("answer", "result", "percent"),
    [
        ({"errors": 1, "errormessages": {"base": {"percent": ["capacity"]}}}, sm.Result.INVALID, True),
        ({"errors": 1, "errormessages": {"quantity": ["x"]}}, sm.Result.INVALID, False),
        ({"errors": 1, "errormessages": ["Invalid vehicle"]}, sm.Result.NO_TARGET, False),
        (_Resp(401), sm.Result.REJECTED, False),
        (_Resp(403), sm.Result.APP_REFUSED, False),
        (_Resp(500), sm.Result.UNREACHABLE, False),
    ],
)
def test_add_results(answer: Any, result: sm.Result, percent: bool) -> None:
    session = _Session({"vehicle/1777971/tank/1/fueling.json": answer})
    added = asyncio.run(sm.async_add(session, token="t", target=_target(), form={}))
    assert added.result is result
    assert added.percent_refused is percent


def test_targets_are_the_electricity_tanks() -> None:
    session = _Session({
        "vehicles.json": [
            {"id": 7, "make": "Skoda", "model": "Enyaq", "sign": "M AB 1", "tripunit": "km"},
            {"id": 8, "make": "VW", "model": "Golf"},
        ],
        "vehicle/7/tanks.json": [
            {"id": 1, "name": "Strom", "fuelsorttype": 5},
            {"id": 2, "name": "Benzin", "fuelsorttype": 1},
        ],
        "vehicle/8/tanks.json": [{"id": 1, "fuelsorttype": 1}],
        "vehicle/7/tank/1/fuelings.json": [{"id": 3, "fuelsortid": 24}],
    })
    result, targets = asyncio.run(sm.async_targets(session, token="t"))
    assert result is sm.Result.OK
    (target,) = targets
    assert (target.vehicle, target.tank, target.fuelsort) == (7, 1, 24)
    assert target.label == "Skoda Enyaq (M AB 1), Strom"


def test_tank_empty_and_gone() -> None:
    path = "vehicle/1777971/tank/1/fuelings.json"
    assert asyncio.run(
        sm.async_tank_empty(_Session({path: []}), token="t", target=_target())
    ) == (sm.Result.OK, True)
    assert asyncio.run(
        sm.async_tank_empty(_Session({path: _Resp(404)}), token="t", target=_target())
    ) == (sm.Result.NO_TARGET, None)


def test_transport_error_is_unreachable_without_the_token(caplog: Any) -> None:
    class _Broken:
        def request(self, *a: Any, **kw: Any) -> Any:
            raise OSError("down tok-secret")

    caplog.set_level(logging.DEBUG)
    added = asyncio.run(sm.async_add(_Broken(), token="tok-secret", target=_target(), form={}))
    assert added.result is sm.Result.UNREACHABLE
    assert "tok-secret" not in caplog.text


# ───────────────────────────── the push (needs HA) ─────────────────────────


def _settings(since: datetime = T0 - timedelta(days=1)) -> dict[str, Any]:
    return {
        "spritmonitor": {
            "token": "tok",
            "cars": {VIN_A: {**_target().as_dict(), "since": since.isoformat()}},
        }
    }


def _vehicle(**values: Any) -> dict[str, Any]:
    vehicle = _poll(**values)
    vehicle.update({
        "recent_charging_sessions": [
            {"started_at": (T0 + timedelta(minutes=2)).isoformat(), "kwh": 18.76,
             "duration_min": 128},
        ],
        "last_charging_session_start": (T0 + timedelta(minutes=2)).isoformat(),
        "last_charging_session_kwh": 18.76,
        "last_charging_session_duration_min": 128,
        "last_charging_session_current_type": "AC",
    })
    return vehicle


def _push(session: _Session) -> Any:
    from custom_components.vag_connect import spritmonitor_push as smp

    hass = MagicMock()
    hass.config.time_zone = "Europe/Berlin"
    store = MagicMock()
    store.async_load = AsyncMock(return_value=None)
    store.async_save = AsyncMock()
    store.async_delay_save = MagicMock()
    with patch.object(smp, "Store", return_value=store):
        push = smp.SpritmonitorPush(hass, "E1")
    push._test_store = store  # noqa: SLF001
    push._test_session = session  # noqa: SLF001
    return push


def _run_polls(push: Any, polls: list[tuple[dict[str, Any], datetime]], data: dict[str, Any]) -> None:
    from custom_components.vag_connect import spritmonitor_push as smp

    async def _go() -> None:
        for vehicle, now in polls:
            await push.async_after_poll({VIN_A: vehicle}, data, now=now)

    with patch.object(smp, "async_get_clientsession", return_value=push._test_session):  # noqa: SLF001
        asyncio.run(_go())


def _evening() -> list[tuple[dict[str, Any], datetime]]:
    return [
        (_poll(), T0 - timedelta(minutes=10)),
        (_poll(plug_connected=True, is_charging=True), T0 + timedelta(minutes=5)),
        (_poll(plug_connected=True, battery_soc=85), T0 + timedelta(hours=3)),
        (_vehicle(plug_connected=True, battery_soc=85), T0 + timedelta(hours=4)),
        (_vehicle(battery_soc=85), T0 + timedelta(hours=10)),
        # not yet: the session list is given time to hold the whole plug-in
        (_vehicle(battery_soc=85), T0 + timedelta(hours=10, minutes=10)),
        (_vehicle(battery_soc=85), T0 + timedelta(hours=11, minutes=20)),
        (_vehicle(battery_soc=85), T0 + timedelta(hours=11, minutes=30)),
    ]


FUELINGS = "vehicle/1777971/tank/1/fuelings.json"
FUELING = "vehicle/1777971/tank/1/fueling.json"


@pytest.mark.ha_required
def test_push_sends_once_after_the_unplug() -> None:
    session = _Session({FUELINGS: [{"id": 1}], FUELING: {"errors": 0, "id": 65914788}})
    push = _push(session)
    _run_polls(push, _evening(), _settings())
    posts = [call for call in session.calls if call[0] == "POST"]
    assert len(posts) == 1  # not while plugged in, not again on the next poll
    form = posts[0][2]["data"]
    assert form["type"] == "notfull" and form["percent"] == "85"
    assert form["odometer"] == "24150" and form["quantity"] == "18.76"
    state = push._test_store.async_save.call_args.args[0]  # noqa: SLF001
    assert state["cars"][VIN_A]["plugins"][0]["done"] == "sent"
    assert state["cars"][VIN_A]["plugins"][0]["entry"] == 65914788


@pytest.mark.ha_required
def test_empty_logbook_gets_a_first_entry() -> None:
    session = _Session({FUELINGS: [], FUELING: {"errors": 0, "id": 5}})
    push = _push(session)
    _run_polls(push, _evening(), _settings())
    (post,) = [call for call in session.calls if call[0] == "POST"]
    assert post[2]["data"]["type"] == "first"


@pytest.mark.ha_required
def test_charges_before_switching_on_are_not_sent() -> None:
    session = _Session({FUELINGS: [{"id": 1}], FUELING: {"errors": 0, "id": 5}})
    push = _push(session)
    _run_polls(push, _evening(), _settings(since=T0 + timedelta(hours=1)))
    assert session.calls == []


@pytest.mark.ha_required
def test_nothing_happens_without_settings() -> None:
    session = _Session({})
    push = _push(session)
    _run_polls(push, _evening(), {})
    assert session.calls == []
    push._test_store.async_load.assert_not_called()  # noqa: SLF001


@pytest.mark.ha_required
def test_refused_token_pauses_and_is_told_once(caplog: Any) -> None:
    session = _Session({FUELINGS: _Resp(401)})
    push = _push(session)
    caplog.set_level(logging.WARNING)
    _run_polls(push, _evening(), _settings())
    assert len(session.calls) == 1  # paused after the refusal
    assert caplog.text.count("refused the API token") == 1
    assert "tok" not in caplog.text.replace("token", "")


@pytest.mark.ha_required
def test_missing_capacity_resends_without_level() -> None:
    refused = _Resp(200, {"errors": 1, "errormessages": {"base": {"percent": ["capacity"]}}})
    session = _Session({
        FUELINGS: [{"id": 1}],
        FUELING: [refused, _Resp(200, {"errors": 0, "id": 9})],
    })
    push = _push(session)
    _run_polls(push, _evening(), _settings())
    posts = [call[2]["data"] for call in session.calls if call[0] == "POST"]
    assert "percent" in posts[0] and "percent" not in posts[1]
    assert posts[0]["clientid"] == posts[1]["clientid"]


@pytest.mark.ha_required
def test_server_errors_retry_with_the_same_key_then_give_up() -> None:
    session = _Session({FUELINGS: [{"id": 1}], FUELING: _Resp(500)})
    push = _push(session)
    polls = _evening() + [
        (_vehicle(battery_soc=85), T0 + timedelta(hours=12 + i)) for i in range(4)
    ]
    _run_polls(push, polls, _settings())
    posts = [call[2]["data"]["clientid"] for call in session.calls if call[0] == "POST"]
    assert len(posts) == 3 and len(set(posts)) == 1
    state = push._test_store.async_save.call_args.args[0]  # noqa: SLF001
    assert state["cars"][VIN_A]["plugins"][0]["done"] == "server_error_500"


@pytest.mark.ha_required
def test_unreachable_waits_without_giving_up() -> None:
    session = _Session({FUELINGS: [{"id": 1}], FUELING: _Resp(200, "not json")})
    push = _push(session)
    _run_polls(push, _evening(), _settings())
    state = push._test_store.async_save.call_args.args[0]  # noqa: SLF001
    assert "done" not in state["cars"][VIN_A]["plugins"][0]


# ───────────────────────────── the options steps (needs HA) ────────────────


def _flow(brand: str = "skoda", data: dict[str, Any] | None = None) -> Any:
    from custom_components.vag_connect.config_flow import VagConnectOptionsFlow

    entry = MagicMock()
    entry.entry_id = "E1"
    entry.data = {"brand": brand, **(data or {})}
    entry.options = {}
    entry.runtime_data = MagicMock(vehicles={VIN_A: {}, VIN_B: {}})
    flow = VagConnectOptionsFlow(entry)
    hass = MagicMock()

    def _update(target: Any, *, data: dict[str, Any]) -> None:
        target.data = data

    hass.config_entries.async_update_entry = MagicMock(side_effect=_update)
    hass.config_entries.async_reload = MagicMock(return_value="reload-task")
    hass.async_create_task = MagicMock()
    flow.hass = hass
    return flow


def _flow_run(flow: Any, coro: Any, answers: dict[str, Any] | None = None) -> Any:
    session = _Session(answers or {})
    with patch(
        "homeassistant.helpers.aiohttp_client.async_get_clientsession", return_value=session
    ), patch.object(flow, "async_create_entry", side_effect=lambda **kw: {"type": "create_entry", **kw}):
        return asyncio.run(coro)


ACCOUNT = {
    "vehicles.json": [{"id": 1777971, "make": "Skoda", "model": "Enyaq"}],
    "vehicle/1777971/tanks.json": [{"id": 1, "fuelsorttype": 5}],
    FUELINGS: [],
}


@pytest.mark.ha_required
def test_only_brands_with_session_records_offer_it() -> None:
    assert _flow("skoda")._spritmonitor_possible()  # noqa: SLF001
    assert _flow("porsche")._spritmonitor_possible()  # noqa: SLF001
    assert not _flow("audi")._spritmonitor_possible()  # noqa: SLF001
    assert not _flow("volkswagen")._spritmonitor_possible()  # noqa: SLF001


@pytest.mark.ha_required
def test_token_refused_shows_an_error_and_saves_nothing() -> None:
    flow = _flow()
    result = _flow_run(
        flow,
        flow.async_step_spritmonitor({"spritmonitor_token": "bad"}),
        {"vehicles.json": _Resp(401)},
    )
    assert result["errors"] == {"base": "spritmonitor_token_refused"}
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.ha_required
def test_account_without_electric_tank_is_told() -> None:
    flow = _flow()
    result = _flow_run(
        flow,
        flow.async_step_spritmonitor({"spritmonitor_token": "tok"}),
        {"vehicles.json": []},
    )
    assert result["errors"] == {"base": "spritmonitor_no_tank"}


@pytest.mark.ha_required
def test_choosing_a_vehicle_stores_it_with_its_start() -> None:
    flow = _flow()
    result = _flow_run(flow, flow.async_step_spritmonitor({"spritmonitor_token": "tok"}), ACCOUNT)
    assert result["step_id"] == "spritmonitor_vehicle"
    _flow_run(flow, flow.async_step_spritmonitor_vehicle({
        "vehicle": VIN_A, "spritmonitor_send": True, "spritmonitor_vehicle": "1777971:1",
    }))
    stored = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]["spritmonitor"]
    assert stored["token"] == "tok"
    car = stored["cars"][VIN_A]
    assert (car["vehicle"], car["tank"]) == (1777971, 1)
    since = car["since"]
    # choosing the same vehicle again keeps the start; switching off removes the car
    flow = _flow(data={"spritmonitor": stored})
    _flow_run(flow, flow.async_step_spritmonitor({"spritmonitor_token": "tok"}), ACCOUNT)
    _flow_run(flow, flow.async_step_spritmonitor_vehicle({
        "vehicle": VIN_A, "spritmonitor_send": True, "spritmonitor_vehicle": "1777971:1",
    }))
    again = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]["spritmonitor"]
    assert again["cars"][VIN_A]["since"] == since
    flow = _flow(data={"spritmonitor": again})
    _flow_run(flow, flow.async_step_spritmonitor({"spritmonitor_token": "tok"}), ACCOUNT)
    _flow_run(flow, flow.async_step_spritmonitor_vehicle({
        "vehicle": VIN_A, "spritmonitor_send": False, "spritmonitor_vehicle": "1777971:1",
    }))
    off = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]["spritmonitor"]
    assert off["cars"] == {}


@pytest.mark.ha_required
def test_empty_token_switches_the_log_off() -> None:
    flow = _flow(data={"spritmonitor": {"token": "tok", "cars": {}}})
    _flow_run(flow, flow.async_step_spritmonitor({"spritmonitor_token": ""}))
    new_data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert "spritmonitor" not in new_data


@pytest.mark.ha_required
def test_a_lost_first_entry_is_resent_as_first() -> None:
    # The first send gets no usable answer; meanwhile it was stored, so the
    # tank is no longer empty. The retry must still say "first".
    session = _Session({
        FUELINGS: [_Resp(200, []), _Resp(200, [{"id": 5}])],
        FUELING: [_Resp(200, "not json"), _Resp(200, {"errors": 0, "id": 5})],
    })
    push = _push(session)
    polls = _evening() + [(_vehicle(battery_soc=85), T0 + timedelta(hours=12))]
    _run_polls(push, polls, _settings())
    posts = [call[2]["data"] for call in session.calls if call[0] == "POST"]
    assert [form["type"] for form in posts] == ["first", "first"]
    assert posts[0]["clientid"] == posts[1]["clientid"]


@pytest.mark.ha_required
def test_a_refused_logbook_pauses_only_its_own_car() -> None:
    other = "vehicle/42/tank/1/fueling.json"
    session = _Session({
        FUELINGS: [{"id": 1}],
        "vehicle/42/tank/1/fuelings.json": [{"id": 1}],
        FUELING: _Resp(200, {"errors": 1, "errormessages": ["Invalid vehicle"]}),
        other: {"errors": 0, "id": 7},
    })
    push = _push(session)
    data = _settings()
    data["spritmonitor"]["cars"][VIN_B] = {
        **_target(vehicle=42).as_dict(), "since": (T0 - timedelta(days=1)).isoformat(),
    }
    from custom_components.vag_connect import spritmonitor_push as smp

    async def _go() -> None:
        for vehicle, now in _evening():
            await push.async_after_poll({VIN_A: vehicle, VIN_B: vehicle}, data, now=now)

    with patch.object(smp, "async_get_clientsession", return_value=session):
        asyncio.run(_go())
    assert [c[1] for c in session.calls if c[0] == "POST"].count(other) == 1


@pytest.mark.ha_required
def test_readings_are_saved_with_a_delay_and_sends_at_once() -> None:
    session = _Session({FUELINGS: [{"id": 1}], FUELING: {"errors": 0, "id": 5}})
    push = _push(session)
    _run_polls(push, _evening()[:3], _settings())
    push._test_store.async_save.assert_not_called()  # noqa: SLF001
    push._test_store.async_delay_save.assert_called()  # noqa: SLF001
    _run_polls(push, _evening()[3:], _settings())
    push._test_store.async_save.assert_called_once()  # noqa: SLF001


@pytest.mark.ha_required
def test_diagnostics_never_show_the_spritmonitor_settings() -> None:
    from custom_components.vag_connect import diagnostics

    scrubbed = diagnostics._scrub(  # noqa: SLF001
        {"spritmonitor": {"token": "secret", "cars": {VIN_A: {"label": "Skoda (M AB 1)"}}}}
    )
    assert scrubbed["spritmonitor"] == "**REDACTED**"
