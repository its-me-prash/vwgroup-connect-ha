# SPDX-License-Identifier: AGPL-3.0-or-later
"""Manual and periodic Scout reports share one repair per entry."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote_plus

import pytest
from homeassistant.const import EntityCategory

from custom_components.vag_connect.coordinator import VagConnectCoordinator
from custom_components.vag_connect.button import VagScoutReportButton, async_setup_entry
from custom_components.vag_connect.cariad._unexpected_keys import UnexpectedField


TRANSLATIONS = Path(__file__).parents[1] / "custom_components/vag_connect/translations"


def _translations(hass, language, category, integrations):
    assert integrations == ["vag_connect"]
    data = json.loads((TRANSLATIONS / f"{language}.json").read_text())
    return {f"component.vag_connect.{category}.{k}": v for k, v in data[category].items()}


@pytest.mark.asyncio
@pytest.mark.parametrize("language", sorted(p.stem for p in TRANSLATIONS.glob("*.json")))
async def test_scout_notification_language(language):
    coord = MagicMock()
    coord.entry.data = {"brand": "porsche"}
    coord.vehicles = {"A": {"model": None, "vin": "private"}}
    coord.reporter_findings_count.return_value = 0
    button = VagScoutReportButton(coord, "A")
    button.hass = MagicMock()
    button.hass.config.language = language
    button.entity_id = "button.internal"
    with (
        patch("custom_components.vag_connect.button.async_get_translations",
              side_effect=_translations),
        patch("homeassistant.components.persistent_notification.async_create") as notify,
    ):
        for scanned, key in [(False, "scout_pending"), (True, "scout_empty")]:
            coord.scan_cached_scout_data.return_value = scanned
            await button.async_press()
            expected = json.loads((TRANSLATIONS / f"{language}.json").read_text())["common"][key]
            assert expected and notify.call_args.args[1] == expected
            assert notify.call_args.kwargs["title"] == "Vehicle Data Scout · Porsche"


@pytest.mark.asyncio
async def test_manual_scout_report_per_vehicle():
    hass = MagicMock()
    hass.config.language = "de"
    entry = MagicMock()
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    entry.runtime_data = coord
    coord.entry = entry
    coord.scan_cached_scout_data = MagicMock(return_value=True)
    coord.is_read_only = MagicMock()
    coord.is_companion = MagicMock()
    coord.has_data_act_portal_channel = MagicMock()
    coord.async_add_listener = MagicMock()
    coord.entry.data = {"brand": "porsche"}
    coord.is_read_only.return_value = True
    coord.is_companion.return_value = False
    coord.has_data_act_portal_channel.return_value = False
    coord.async_request_refresh = AsyncMock()
    coord._integration_version = MagicMock(return_value="5.17.0")
    coord.vehicles = {"A": {"model": "Taycan"}, "B": {"model": "Porsche Cayenne Electric"}}
    coord.unexpected_findings = {
        vin: {key: UnexpectedField(key, "number", "measurements", "2026-01-01")}
        for vin, key in (("A", "battery.extra"), ("B", "portal.jobStatus"))
    }
    added = []
    await async_setup_entry(hass, entry, added.extend)
    buttons = [b for b in added if isinstance(b, VagScoutReportButton)]
    assert len(buttons) == 2
    assert len({b.unique_id for b in buttons}) == 2
    for i, button in enumerate(buttons):
        assert button.entity_category == EntityCategory.DIAGNOSTIC
        button.hass = hass
        button.entity_id = f"button.car_{i}_scout"

    coord.hass = hass
    coord.entry.entry_id = "account"
    with (
        patch("custom_components.vag_connect.button.async_get_translations",
              side_effect=_translations),
        patch("homeassistant.components.persistent_notification.async_create") as notify,
        patch("homeassistant.components.persistent_notification.async_dismiss") as dismiss,
        patch("custom_components.vag_connect.cariad._reporter_pipeline.ir") as registry,
        patch("custom_components.vag_connect.coordinator.ensure_error_reporter_issue") as errors,
    ):
        coord._refresh_reporter_issues()
        errors.assert_called_once()
        registry.async_ignore_issue.assert_not_called()
        automatic = registry.async_create_issue.call_args
        registry.reset_mock()
        errors.reset_mock()
        await buttons[0].async_press()
        coord.scan_cached_scout_data.assert_called_once_with("A")
        assert registry.async_create_issue.call_args == automatic
        assert automatic.args[2] == "account_vehicle_data_scout_findings"
        url = unquote_plus(automatic.kwargs["learn_more_url"])
        assert "battery.extra" in url and "jobStatus" not in url
        registry.async_ignore_issue.assert_called_once_with(*automatic.args, False)
        errors.assert_not_called()
        notify.assert_not_called()
        dismiss.assert_called_once_with(hass, "vag_connect_scout_button.car_0_scout")
        coord.unexpected_findings.clear()
        await buttons[1].async_press()
        notify.assert_called_once_with(
            hass, "Keine neuen Fahrzeugdaten gefunden.",
            title="Vehicle Data Scout · Porsche Cayenne Electric",
            notification_id="vag_connect_scout_button.car_1_scout",
        )
        registry.async_delete_issue.assert_not_called()
    coord.async_request_refresh.assert_not_awaited()


def test_scan_on_press_before_first_poll():
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord.entry = MagicMock()
    coord.entry.data = {"brand": "volkswagen"}
    coord.vehicles = {"A": {"raw_unmapped_fields": {"other": 1}}}
    coord.unexpected_findings = {}
    coord.async_update_listeners = MagicMock()
    coord._cariad_client = MagicMock()
    coord._cariad_client.last_raw_responses = {}
    assert not coord.scan_cached_scout_data("A")
    coord._cariad_client.last_raw_responses = {"overview": {"status": "ok"}}
    assert coord.scan_cached_scout_data("A")
    assert "eu_data_act.other" in coord.unexpected_findings["A"]
    assert coord.scan_cached_scout_data("A")
    coord.async_update_listeners.assert_called_once()
    coord.vehicles["B"] = {}
    assert not coord.scan_cached_scout_data("B")
    assert "B" not in coord.unexpected_findings


def test_polling_isolates_reporter_failures():
    coord = VagConnectCoordinator.__new__(VagConnectCoordinator)
    coord._refresh_scout_issue = MagicMock(side_effect=RuntimeError)
    coord._refresh_error_reporter_issue = MagicMock(side_effect=RuntimeError)
    assert coord._refresh_reporter_issues() is None
    coord._refresh_scout_issue.assert_called_once_with()
    coord._refresh_error_reporter_issue.assert_called_once_with()
