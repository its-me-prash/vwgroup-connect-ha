# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The connected-services breakdown says how many entries its cap left out.

The breakdown lists at most 40 services, and nothing said so: a diagnostics file
with 40 of 65 services read as complete, and a service missing from it was taken
as "not listed" (#2268). ``connected_services_omitted`` now carries how many
listable entries the cap left out (None when none), in the vehicle data the
diagnostics file shows and as an attribute next to the list.
"""
from __future__ import annotations

from unittest.mock import MagicMock

from custom_components.vag_connect.cariad.api.seat_cupra import _named_service_count
from custom_components.vag_connect.cariad.api.vw_eu import _listable_cap_count
from custom_components.vag_connect.sensor import VagConnectSensor, VagSensorDescription


def _bff(caps: object) -> object:
    from custom_components.vag_connect.cariad.api.vw_eu import VWEUClient

    client = VWEUClient.__new__(VWEUClient)
    client._vehicle_metadata = {}
    raw = {"userCapabilities": {"capabilitiesStatus": {"value": caps}}}
    return client._parse_status("VINX", raw, parking={})


def test_vw_audi_65_capabilities_say_25_were_left_out() -> None:
    d = _bff([{"id": f"svc{i}", "status": []} for i in range(65)])
    assert len(d.connected_services) == 40
    assert d.connected_services_omitted == 25
    assert d.capabilities_count == 65


def test_vw_audi_nothing_left_out_stays_none() -> None:
    d = _bff([{"id": f"svc{i}", "status": []} for i in range(40)])
    assert len(d.connected_services) == 40
    assert d.connected_services_omitted is None


def test_entries_without_an_id_are_not_counted_as_left_out() -> None:
    caps = [{"id": f"svc{i}"} for i in range(3)] + [{"status": []}, "junk", {"id": ""}]
    d = _bff(caps)
    assert d.connected_services_omitted is None
    assert _listable_cap_count(caps) == 3


def test_seat_cupra_counts_named_services_only() -> None:
    services = {f"svc{i}": {"status": "ACTIVATED"} for i in range(45)}
    services.update({"": {"status": "x"}, "nodict": "x"})
    assert _named_service_count(services) == 45


def _sensor(vehicle: dict) -> VagConnectSensor:
    coord = MagicMock()
    coord.data = {"X": {"vin": "X", **vehicle}}
    coord.vehicles = coord.data
    coord.is_read_only = MagicMock(return_value=False)
    coord.last_update_success = True
    desc = VagSensorDescription(key="capabilities_count", data_key="capabilities_count")
    return VagConnectSensor(coord, "X", desc)


def test_the_attribute_says_how_many_were_left_out() -> None:
    services = [{"id": "access", "expires_at": None, "status": []}]
    s = _sensor({"capabilities_count": 65, "connected_services": services,
                 "connected_services_omitted": 25})
    assert s.extra_state_attributes == {
        "connected_services": services, "connected_services_omitted": 25,
    }


def test_no_omitted_attribute_when_none_was_left_out() -> None:
    services = [{"id": "access", "expires_at": None, "status": []}]
    s = _sensor({"capabilities_count": 1, "connected_services": services,
                 "connected_services_omitted": None})
    assert s.extra_state_attributes == {"connected_services": services}
