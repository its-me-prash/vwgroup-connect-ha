# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""EU Data Act portal — accept the CLIENT-RENDERED terms-and-conditions page.

#2399 (@barclayadam, VW EU ID.3, UK) — on some portal clients the T&C
interstitial is rendered by the page's own script (``useClientRendering: true``)
with no ``<form>``/``<input>`` in the HTML. ``_consent_form_fields`` therefore
finds nothing and the auto-accept bails, so a new setup is stuck on the terms
page forever. The fields the page's script submits come from the
``templateModel`` + page csrf instead; ``_terms_fields_from_model`` rebuilds that
exact body so a client-rendered page is accepted like a server-rendered one.

The POST shape (verified in the field by the reporter on 5.11.0): for each legal
document except ``importerTermsOfUse``, the seven ordered ``legalDocuments[i].*``
fields with the three booleans as ``"yes"``/``"no"`` strings, then
``_csrf``/``relayState``/``hmac``, POSTed to
``/signin-service/v1/<clientId>/terms-and-conditions`` with no query.
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from custom_components.vag_connect.cariad.auth._eu_data_act import (
    EUDataActConnector,
    _terms_fields_from_model,
)


def _model_html(model: dict, csrf: str | None = None) -> str:
    """Wrap a templateModel dict in the page shape ``_extract_template_model`` reads."""
    script = "window._IDK = {templateModel: " + json.dumps(model)
    if csrf is not None:
        script += f', csrf_token: "{csrf}"'
    return f"<script>{script}}};</script><div id=\"app\"></div>"

# A client-rendered T&C page: NO <form>/<input>, state only in templateModel.
# Three documents; importerTermsOfUse must be dropped. Booleans are real JSON
# booleans in the model and must come out as "yes"/"no" strings in the body.
_CLIENT_RENDERED_HTML = (
    "<script>window._IDK = {templateModel: {"
    '"template":"termsAndConditions",'
    '"relayState":"rs_cr",'
    '"hmac":"hmac_cr",'
    '"clientLegalEntityModel":{"clientId":"CLIENTID123"},'
    '"legalDocuments":['
    '{"name":"dataPrivacy","language":"en","version":"2.3","updated":true,'
    '"countryCode":"gb","skippable":false,"declinable":false},'
    '{"name":"termsOfUse","language":"en","version":"12.9","updated":true,'
    '"countryCode":"gb","skippable":false,"declinable":true},'
    '{"name":"importerTermsOfUse","language":"en","version":"1.0",'
    '"updated":false,"countryCode":"gb","skippable":true,"declinable":true}'
    "]}, csrf_token: \"csrf_cr\"};</script>"
    '<div id="app"></div>'
)

# No <form> AND a templateModel with no legalDocuments → nothing to rebuild.
_EMPTY_CLIENT_HTML = (
    '<script>window._IDK = {templateModel: {"template":"termsAndConditions"}};'
    "</script><div id=\"app\"></div>"
)

_TERMS_URL = (
    "https://identity.vwgroup.io/signin-service/v1/CLIENTID123/"
    "terms-and-conditions?relayState=rs_cr&hmac=hmac_cr"
)
_CLEAN_TERMS_PATH = (
    "https://identity.vwgroup.io/signin-service/v1/CLIENTID123/"
    "terms-and-conditions"
)
_PORTAL_OK_LANDING = "https://eu-data-act.vwgroup-datahub.com/dashboard"
_PORTAL_OK_HTML = "<html>logged in</html>"

_EXPECTED_PAIRS = [
    ("legalDocuments[0].name", "dataPrivacy"),
    ("legalDocuments[0].language", "en"),
    ("legalDocuments[0].version", "2.3"),
    ("legalDocuments[0].updated", "yes"),
    ("legalDocuments[0].countryCode", "gb"),
    ("legalDocuments[0].skippable", "no"),
    ("legalDocuments[0].declinable", "no"),
    ("legalDocuments[1].name", "termsOfUse"),
    ("legalDocuments[1].language", "en"),
    ("legalDocuments[1].version", "12.9"),
    ("legalDocuments[1].updated", "yes"),
    ("legalDocuments[1].countryCode", "gb"),
    ("legalDocuments[1].skippable", "no"),
    ("legalDocuments[1].declinable", "yes"),
    ("_csrf", "csrf_cr"),
    ("relayState", "rs_cr"),
    ("hmac", "hmac_cr"),
]


class _FakeResp:
    def __init__(self, url: str, *, status: int = 200, text: str = "") -> None:
        self.url = url
        self.status = status
        self.headers: dict[str, str] = {}
        self._text = text

    async def __aenter__(self) -> "_FakeResp":
        return self

    async def __aexit__(self, *_a: Any) -> bool:
        return False

    async def text(self, errors: str | None = None) -> str:
        return self._text


class _CaptureSession:
    """Records the URL + data of the T&C accept POST (never reloops)."""

    def __init__(self) -> None:
        self.post_url: str | None = None
        self.post_data: Any = None

    def post(self, url: str, **kw: Any) -> _FakeResp:
        self.post_url = url
        self.post_data = kw.get("data")
        return _FakeResp(_PORTAL_OK_LANDING, status=200, text=_PORTAL_OK_HTML)


# ── (a) unit: rebuild the body from the templateModel ────────────────────────

def test_rebuild_orders_fields_skips_importer_and_stringifies_booleans() -> None:
    pairs, action = _terms_fields_from_model(_CLIENT_RENDERED_HTML)
    assert pairs == _EXPECTED_PAIRS
    assert action == "/signin-service/v1/CLIENTID123/terms-and-conditions"
    # importerTermsOfUse never appears.
    assert all("importerTermsOfUse" not in v for _n, v in pairs)


def test_rebuild_returns_empty_when_model_has_no_documents() -> None:
    assert _terms_fields_from_model(_EMPTY_CLIENT_HTML) == ([], None)


# ── (b) the accept POSTs the rebuilt body to the clean path, no query ────────

@pytest.mark.asyncio
async def test_client_rendered_terms_page_is_accepted() -> None:
    session = _CaptureSession()
    conn = EUDataActConnector(session)  # type: ignore[arg-type]

    result = await conn._accept_terms_page(_TERMS_URL, _CLIENT_RENDERED_HTML)

    assert result is not None  # previously bailed with None → stuck forever
    landing, _html, status = result
    assert landing == _PORTAL_OK_LANDING
    assert status == 200

    # Posted to the clientId path with NO query string (the reporter's shape).
    assert session.post_url == _CLEAN_TERMS_PATH
    assert "?" not in str(session.post_url)

    # Body is the rebuilt ordered pairs, verbatim.
    assert session.post_data == _EXPECTED_PAIRS


# ── (c) regression: a truly empty page still bails (no POST, no guess) ───────

@pytest.mark.asyncio
async def test_empty_client_page_still_bails_without_posting() -> None:
    session = _CaptureSession()
    conn = EUDataActConnector(session)  # type: ignore[arg-type]

    result = await conn._accept_terms_page(_TERMS_URL, _EMPTY_CLIENT_HTML)

    assert result is None
    assert session.post_url is None  # never POSTed on a page we cannot read


# ── (d) hardening (crosscheck): untrusted templateModel must not crash ───────

def test_non_list_legaldocuments_does_not_crash() -> None:
    # A wrong-typed legalDocuments (here an int) must yield ([], None), not a
    # TypeError from iterating a non-iterable.
    assert _terms_fields_from_model(_model_html({"legalDocuments": 123})) == ([], None)


def test_non_dict_client_legal_entity_yields_no_action_but_keeps_fields() -> None:
    html = _model_html(
        {
            "legalDocuments": [{"name": "termsOfUse", "version": "1"}],
            "clientLegalEntityModel": "not-a-dict",
            "relayState": "rs",
            "hmac": "h",
        },
        csrf="c",
    )
    pairs, action = _terms_fields_from_model(html)
    assert action is None  # no clientId → no injected path, no AttributeError
    assert ("legalDocuments[0].name", "termsOfUse") in pairs


def test_string_boolean_false_is_not_read_as_consent() -> None:
    html = _model_html(
        {
            "legalDocuments": [
                {"name": "t", "updated": "false", "skippable": "true", "declinable": True}
            ],
            "clientLegalEntityModel": {"clientId": "C"},
        }
    )
    pairs, _ = _terms_fields_from_model(html)
    d = dict(pairs)
    assert d["legalDocuments[0].updated"] == "no"      # "false" is NOT consent
    assert d["legalDocuments[0].skippable"] == "yes"   # "true" string → yes
    assert d["legalDocuments[0].declinable"] == "yes"  # real bool → yes


def test_json_null_field_serialises_as_empty_not_the_word_none() -> None:
    html = _model_html(
        {
            "legalDocuments": [{"name": "t", "countryCode": None}],
            "clientLegalEntityModel": {"clientId": "C"},
        }
    )
    d = dict(_terms_fields_from_model(html)[0])
    assert d["legalDocuments[0].countryCode"] == ""   # not "None"


@pytest.mark.parametrize("bad", ["a/b", "x?y=1", "x#f", "a\\b", "a b"])
def test_clientid_with_url_control_chars_is_rejected(bad: str) -> None:
    html = _model_html(
        {
            "legalDocuments": [{"name": "t"}],
            "clientLegalEntityModel": {"clientId": bad},
        }
    )
    assert _terms_fields_from_model(html)[1] is None  # no path built from it


def test_legitimate_clientid_with_at_sign_is_accepted() -> None:
    html = _model_html(
        {
            "legalDocuments": [{"name": "t"}],
            "clientLegalEntityModel": {"clientId": "9b58@apps_vw-dilab_com"},
        }
    )
    assert _terms_fields_from_model(html)[1] == (
        "/signin-service/v1/9b58@apps_vw-dilab_com/terms-and-conditions"
    )
