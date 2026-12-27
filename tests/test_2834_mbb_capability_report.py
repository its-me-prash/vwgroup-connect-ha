"""#2834 — per-car MBB capability report, read-only.

The report is a pure function of a cached, parsed operationList: for each
service it lists the service id, whether it is enabled, its licence
status/expiry, and the operations that are actually grantable (enabled
service AND permission granted, i.e. the same signal the command path uses).

Read-only: no command is sent, no network call is made, and the payload must
carry neither the VIN nor the per-service invocation URL (both are PII /
host-leaking and have no place in a capability summary).
"""

import json

import pytest

from custom_components.vag_connect.cariad._mbb import (
    build_mbb_capability_report,
    parse_mbb_operationlist,
)

VIN = "WVWZZZ1KZAW000000"
_RHEATING_HOST = "mal-3a.prd.eu.dp.vwg-connect.com"


def _oplist():
    """A realistic operationList: one enabled service with two granted ops
    and one ungranted op, and one disabled service whose op claims granted.
    The invocation URL carries the VIN, so the report must not echo it."""
    resp = {
        "operationList": {
            "vin": VIN,
            "role": "PRIMARY_USER",
            "status": "ENABLED",
            "serviceInfo": [
                {
                    "serviceId": "rheating_v1",
                    "serviceStatus": {"status": "Enabled"},
                    "licenseRequired": True,
                    "cumulatedLicense": {
                        "status": "ACTIVE",
                        "expirationDate": {"content": "2027-01-01T00:00:00Z"},
                    },
                    "invocationUrl": {
                        "content": f"https://{_RHEATING_HOST}/api/bs/rheating/v1/"
                        f"vehicles/{VIN}/"
                    },
                    "operation": [
                        {"id": "P_QSACT", "permission": "granted"},
                        {"id": "P_QSTOPACT", "permission": "granted"},
                        {"id": "P_RHEATING_QUICK_SETTINGS", "permission": "notGranted"},
                    ],
                },
                {
                    "serviceId": "rclima_v1",
                    "serviceStatus": {"status": "Disabled"},
                    "operation": [
                        {"id": "P_START_CLIMA_NOSET", "permission": "granted"},
                    ],
                },
            ],
        },
    }
    return parse_mbb_operationlist(resp, vin=VIN)


def _entry(report, service_id):
    hits = [e for e in report if e["service_id"] == service_id]
    assert len(hits) == 1, f"expected exactly one {service_id} entry, got {hits}"
    return hits[0]


def test_enabled_service_lists_its_granted_operations_and_licence():
    report = build_mbb_capability_report(_oplist())
    rh = _entry(report, "rheating_v1")
    assert rh["enabled"] is True
    assert rh["license_status"] == "ACTIVE"
    assert rh["license_expiry"] == "2027-01-01T00:00:00Z"
    assert "P_QSACT" in rh["granted_operations"]
    assert "P_QSTOPACT" in rh["granted_operations"]


def test_ungranted_op_is_absent_and_disabled_service_grants_nothing():
    report = build_mbb_capability_report(_oplist())
    rh = _entry(report, "rheating_v1")
    # negative control: an op marked notGranted must not appear as grantable
    assert "P_RHEATING_QUICK_SETTINGS" not in rh["granted_operations"]
    # a disabled service grants nothing, even if an op claims "granted"
    rc = _entry(report, "rclima_v1")
    assert rc["enabled"] is False
    assert rc["granted_operations"] == []


def test_none_and_empty_operationlist_yield_an_empty_report():
    assert build_mbb_capability_report(None) == []
    empty = parse_mbb_operationlist({"operationList": {}}, vin=VIN)
    assert build_mbb_capability_report(empty) == []


def test_report_leaks_neither_the_vin_nor_the_invocation_url():
    report = build_mbb_capability_report(_oplist())
    blob = json.dumps(report)
    assert VIN not in blob
    assert _RHEATING_HOST not in blob
    assert "invocation" not in blob.lower()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
