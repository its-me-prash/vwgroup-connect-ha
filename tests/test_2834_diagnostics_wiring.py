"""#2834 — the per-car MBB capability report is surfaced in diagnostics.

A module-level ``_mbb_capability(client)`` helper (same shape as the other
``_foo(client)`` diagnostics helpers, e.g. ``_portal_no_data_reason``) reads
the parsed operationList the command path already caches and returns it keyed
by the MASKED VIN. Read-only: no network call, no command, and the payload
carries neither the raw VIN nor any invocation URL.
"""

import json
import types

from custom_components.vag_connect.cariad._mbb import parse_mbb_operationlist
from custom_components.vag_connect.cariad._util import mask_vin
from custom_components.vag_connect.diagnostics import _mbb_capability

VIN = "WVWZZZ1KZAW000000"
_HOST = "mal-3a.prd.eu.dp.vwg-connect.com"


def _oplist():
    resp = {
        "operationList": {
            "vin": VIN,
            "serviceInfo": [
                {
                    "serviceId": "rheating_v1",
                    "serviceStatus": {"status": "Enabled"},
                    "cumulatedLicense": {"status": "ACTIVE"},
                    "invocationUrl": {"content": f"https://{_HOST}/api/.../vehicles/{VIN}/"},
                    "operation": [
                        {"id": "P_QSACT", "permission": "granted"},
                        {"id": "P_QSTOPACT", "permission": "granted"},
                    ],
                },
            ],
        },
    }
    return parse_mbb_operationlist(resp, vin=VIN)


def _client_with_cache():
    """A fake client whose MBB command sub-client holds the oplist cache as
    the real code stores it: ``{vin: (operationlist, expiry)}``."""
    cmd = types.SimpleNamespace(_mbb_oplist_cache={VIN: (_oplist(), None)})
    return types.SimpleNamespace(_mbb_command=cmd)


def test_reads_cached_oplist_keyed_by_masked_vin():
    result = _mbb_capability(_client_with_cache())
    key = mask_vin(VIN)
    assert key in result
    rh = [e for e in result[key] if e["service_id"] == "rheating_v1"]
    assert len(rh) == 1
    assert rh[0]["enabled"] is True
    assert "P_QSACT" in rh[0]["granted_operations"]
    assert "P_QSTOPACT" in rh[0]["granted_operations"]


def test_none_or_cacheless_client_is_empty():
    assert _mbb_capability(None) == {}
    assert _mbb_capability(types.SimpleNamespace()) == {}


def test_payload_leaks_neither_vin_nor_invocation_url():
    blob = json.dumps(_mbb_capability(_client_with_cache()))
    assert VIN not in blob
    assert _HOST not in blob
    assert "invocation" not in blob.lower()


def test_diagnostics_source_wires_mbb_capability():
    import inspect

    from custom_components.vag_connect import diagnostics

    src = inspect.getsource(diagnostics)
    assert '"mbb_capability": _mbb_capability(client)' in src
