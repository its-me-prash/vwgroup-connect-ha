# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2688/#465 — a portal interaction step is not a wrong password.

When the EU Data Act portal stops on a one-time interactive step — consent,
onboarding/region, a changed sign-in, a temporary block — the sign-in raises
``PortalInteractionRequiredError``. The log classifies it correctly, and the
options-flow validator ``_oportal_test_login`` already maps it to its own
translated key ``portal_interaction_required``.

The setup/reauth validator ``_validate_credentials`` did not. As a subclass of
``AuthenticationError`` the error fell through to the generic catch, became
``invalid_credentials``, and a VW EU owner with a perfectly good password was
told on reauth that their e-mail or password was wrong. This pins the fix from
both sides and mirrors #1712 (EU attestation) and #1337 (Porsche wall): the
specific, non-credential stop is caught before the generic one.
"""
from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.vag_connect.cariad.exceptions import (
    AuthenticationError,
    PortalInteractionRequiredError,
)
from custom_components.vag_connect.config_flow import _map_error, _validate_credentials

_ROOT = Path(__file__).parents[1] / "custom_components" / "vag_connect"
_CREATE = "custom_components.vag_connect.cariad.CariadClientFactory.create"


def test_it_is_an_authentication_error_subclass() -> None:
    # The whole trap: as a subclass it lands on the generic catch unless caught
    # first. If this ever stops being true the ordering test below is moot.
    assert issubclass(PortalInteractionRequiredError, AuthenticationError)


@pytest.mark.asyncio
async def test_validate_credentials_maps_it_not_to_invalid_credentials() -> None:
    # The reported case: a non-Porsche client whose sign-in stops on a portal
    # interaction step. Before the fix this raised ValueError("invalid_credentials").
    client = MagicMock()
    client.authenticate = AsyncMock(
        side_effect=PortalInteractionRequiredError("consent / terms acceptance")
    )
    with patch(_CREATE, return_value=client):
        with pytest.raises(ValueError) as err:
            await _validate_credentials(MagicMock(), "volkswagen", "e@x.com", "pw")
    assert str(err.value) == "portal_interaction_required"


def test_caught_before_the_generic_authentication_error_in_validate() -> None:
    # Order decides whether the user hears the truth or "wrong password". The
    # first PortalInteractionRequiredError catch (in _validate_credentials) must
    # come before the first generic AuthenticationError catch, which is also in
    # _validate_credentials; same house pattern as #1712.
    src = (_ROOT / "config_flow.py").read_text(encoding="utf-8")
    specific = src.index("except PortalInteractionRequiredError")
    generic = src.index("except AuthenticationError")
    assert specific < generic


def test_map_error_keeps_the_key() -> None:
    # An unlisted key silently becomes "cannot_connect"; the reauth/setup UI
    # would then show a generic connection error instead of the portal action.
    assert _map_error("portal_interaction_required") == "portal_interaction_required"


def test_setup_and_options_validators_agree() -> None:
    # The options-flow twin _oportal_test_login already did this; the point of
    # the fix is that the setup/reauth validator now agrees. Both raise the same
    # ValueError string for this error.
    src = (_ROOT / "config_flow.py").read_text(encoding="utf-8")
    assert len(re.findall(r'raise ValueError\("portal_interaction_required"\)', src)) >= 2
