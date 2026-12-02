# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every field the credentials form renders carries a label in every language.

``_credentials_schema`` builds the form for two steps, ``email_password`` and
``reconfigure``. The box that switches on the older Car-Net command channel
(``enable_mbb_commands``) had a label in the first step and none in the second,
in all twelve languages and in ``strings.json``. Home Assistant shows such a
field by its raw key, so anyone sent to Reconfigure to tick that box (#584)
read ``enable_mbb_commands`` where the sentence should be.

The parity test does not catch it, because the gap was the same in every file.
This test reads the field list from the schema itself, so a field added later
needs its label in both steps before the suite passes.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "vag_connect"
_FILES = sorted((_ROOT / "translations").glob("*.json")) + [_ROOT / "strings.json"]
_STEPS = ("email_password", "reconfigure")


def _schema_fields() -> list[str]:
    from custom_components.vag_connect.config_flow import _credentials_schema

    # volkswagen_na renders the most fields, including the region picker.
    schema = _credentials_schema(brand="volkswagen_na")
    return sorted(str(marker) for marker in schema.schema)


def test_the_schema_still_renders_the_mbb_box() -> None:
    """Positive control: the field this test exists for is in the schema."""
    assert "enable_mbb_commands" in _schema_fields()


def test_twelve_languages_and_strings_json_are_checked() -> None:
    """Positive control: the glob finds every shipped file, not zero of them."""
    assert len(_FILES) == 13, [p.name for p in _FILES]


@pytest.mark.parametrize("path", _FILES, ids=lambda p: p.name)
@pytest.mark.parametrize("step", _STEPS)
def test_every_credentials_field_has_a_label(path: Path, step: str) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    labels = data["config"]["step"][step]["data"]
    missing = [f for f in _schema_fields() if not str(labels.get(f, "")).strip()]
    assert missing == [], f"{path.name} {step}: no label for {missing}"
