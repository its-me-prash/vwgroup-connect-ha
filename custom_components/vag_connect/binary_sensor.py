# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Binary sensors for VW Group Connect — correct data keys from coordinator."""

from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .cariad.vehicle_cache import carried_too_long
from .coordinator import VagConnectCoordinator
from .entity_base import VagConnectEntity, register_dynamic_spawner


@dataclass(frozen=True)
class VagBinarySensorDescription(BinarySensorEntityDescription):
    data_key: str = ""
    condition: str | None = None
    # v4.0.0 grounding wave — optional capability-id (or tuple of variants);
    # None = ungated. See coordinator.read_capability_hidden.
    capability: "str | tuple[str, ...] | None" = None


BINARY_DESCRIPTIONS: tuple[VagBinarySensorDescription, ...] = (
    VagBinarySensorDescription(
        key="doors_locked",
        translation_key="doors_locked",
        data_key="doors_locked",
        device_class=BinarySensorDeviceClass.LOCK,
        icon="mdi:car-door-lock",
    ),
    VagBinarySensorDescription(
        key="doors_open",
        translation_key="doors_open",
        data_key="doors_open",
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:car-door",
    ),
    # b1/B2 — "MBB two-way available" symbol (durable Car-Net remote commands
    # licensed + granted for this car). Diagnostic; mdi icon only (no VW logo).
    VagBinarySensorDescription(
        key="mbb_two_way_available",
        translation_key="mbb_two_way_available",
        data_key="mbb_two_way_available",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:car-key",
    ),
    # v4.7.8 (#1337) — Porsche Connect contract state. A lapsed contract leaves
    # the car enumerated but every reading blank (@mps222, 3 cars) with nothing
    # telling the user why; this names it. None (not reported) → no entity.
    VagBinarySensorDescription(
        key="connect_contract_active",
        translation_key="connect_contract_active",
        data_key="connect_contract_active",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:file-certificate-outline",
    ),
    VagBinarySensorDescription(
        key="windows_open",
        translation_key="windows_open",
        data_key="windows_open",
        device_class=BinarySensorDeviceClass.WINDOW,
        icon="mdi:car-windshield-outline",
    ),
    # #901 (Mezzo1973, volkswagen) — best-effort LOW-confidence "driver is
    # braking" indication from the EU-Data-Act feed (sample "0" → off). No
    # device_class (semantic unconfirmed). Disabled-by-default; phantom-
    # protected via _DATA_PRESENT_REQUIRED below.
    VagBinarySensorDescription(
        key="driver_braking_active",
        translation_key="driver_braking_active",
        data_key="driver_braking_active",
        icon="mdi:car-brake-hold",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # v2.4.1 — Scout Policy Compliance Audit T1 binary entities.
    # All disabled-by-default per the policy doc (opt-in for users
    # who actually need them). Climatisation zone-control, climate-
    # without-external-power flag, readiness deep-diagnostics.
    VagBinarySensorDescription(
        key="climate_without_external_power",
        translation_key="climate_without_external_power",
        data_key="climate_without_external_power",
        icon="mdi:car-battery",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="climate_zone_front_left",
        translation_key="climate_zone_front_left",
        data_key="climate_zone_front_left",
        icon="mdi:car-seat",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="climate_zone_front_right",
        translation_key="climate_zone_front_right",
        data_key="climate_zone_front_right",
        icon="mdi:car-seat",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # v2.15.9 (#597 audi Scout) — selectivestatus rear-zone enable flags.
    VagBinarySensorDescription(
        key="climate_zone_rear_left",
        translation_key="climate_zone_rear_left",
        data_key="climate_zone_rear_left",
        icon="mdi:car-seat",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="climate_zone_rear_right",
        translation_key="climate_zone_rear_right",
        data_key="climate_zone_rear_right",
        icon="mdi:car-seat",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="connection_active",
        translation_key="connection_active",
        data_key="connection_active",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        icon="mdi:wifi-check",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="daily_power_budget_warning",
        translation_key="daily_power_budget_warning",
        data_key="daily_power_budget_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:battery-alert",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="insufficient_battery_level_warning",
        translation_key="insufficient_battery_level_warning",
        data_key="insufficient_battery_level_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:car-battery",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="plug_connected",
        translation_key="plug_connected",
        data_key="plug_connected",
        device_class=BinarySensorDeviceClass.PLUG,
        icon="mdi:power-plug",
        condition="electric",
    ),
    VagBinarySensorDescription(
        key="is_charging",
        translation_key="is_charging",
        data_key="is_charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        icon="mdi:battery-charging",
        condition="electric",
    ),
    # v1.27.2 — External power availability from plugStatus.externalPower.
    # True when the wallbox/EVSE is actively delivering power to the
    # connector. False = plug connected but power source unavailable
    # (RCD trip / phase loss / smart-charging pause). Diagnostic-only.
    VagBinarySensorDescription(
        key="external_power_available",
        translation_key="external_power_available",
        data_key="external_power_available",
        device_class=BinarySensorDeviceClass.POWER,
        icon="mdi:transmission-tower-export",
        condition="electric",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="climatisation_active",
        translation_key="climatisation_active",
        data_key="climatisation_active",
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:thermometer",
    ),
    VagBinarySensorDescription(
        key="warning_active",
        translation_key="warning_active",
        data_key="warning_active",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:alert-circle",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="warning_engine",
        translation_key="warning_engine",
        data_key="warning_engine",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:engine",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="warning_oil",
        translation_key="warning_oil",
        data_key="warning_oil",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:oil",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(  # b10 — EU Data Act portal inspection warning
        key="warning_inspection",
        translation_key="warning_inspection",
        data_key="warning_inspection",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:car-wrench",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="warning_tyre",
        translation_key="warning_tyre",
        data_key="warning_tyre",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:tire",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="warning_brakes",
        translation_key="warning_brakes",
        data_key="warning_brakes",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:car-brake-alert",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.7.0b10 — oilLevel job, parity with upstream.
    # State is inverted vs. the warning_* family above: oil_level_ok
    # True means everything's fine, False means oil needs attention.
    # Use device_class PROBLEM with the value flipped so HA renders it
    # consistently (red = problem) without a separate template.
    VagBinarySensorDescription(
        key="oil_level_warning",
        translation_key="oil_level_warning",
        data_key="oil_level_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:oil-level",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # #1592 — EU-DA portal brake-fluid warning lamp (Audi Q6 PPE, FlexRay/ESC).
    # PROBLEM class: True = red. Gated by _DATA_PRESENT_REQUIRED so cars that
    # don't report the signal get no phantom entity.
    VagBinarySensorDescription(
        key="brake_fluid_warning",
        translation_key="brake_fluid_warning",
        data_key="brake_fluid_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:car-brake-fluid-level",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Porsche HIBERNATION_MODE (My Porsche 21.26.46). On while the car is in
    # its hibernation mode. Read only; gated by _DATA_PRESENT_REQUIRED.
    VagBinarySensorDescription(
        key="hibernation_mode",
        translation_key="hibernation_mode",
        data_key="hibernation_mode",
        icon="mdi:sleep",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v4.10.0 (#1661) — the BMS energy counters' wrap flags ("mindestens 1x
    # übergelaufen", per the official V6.0 catalogue). True means the kWh total
    # beside it has wrapped at least once and is no longer a clean cumulative
    # figure, so these are the trust indicator for those two sensors rather than
    # a fault — hence no PROBLEM class. Gated by _DATA_PRESENT_REQUIRED.
    # We Connect app 4.8.1 — AccessStatus.safelockActive (Boolean; exact
    # meaning not documented in the app). Diagnostic, no device_class, gated
    # by _DATA_PRESENT_REQUIRED.
    VagBinarySensorDescription(
        key="safelock_active",
        translation_key="safelock_active",
        data_key="safelock_active",
        icon="mdi:lock-check",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="hv_battery_consumption_overflow",
        translation_key="hv_battery_consumption_overflow",
        data_key="hv_battery_consumption_overflow",
        icon="mdi:counter",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="hv_battery_recuperation_overflow",
        translation_key="hv_battery_recuperation_overflow",
        data_key="hv_battery_recuperation_overflow",
        icon="mdi:counter",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
)

_NEW_BINARY: tuple[VagBinarySensorDescription, ...] = (
    VagBinarySensorDescription(
        key="is_driving",
        translation_key="is_driving",
        data_key="is_driving",
        device_class=BinarySensorDeviceClass.MOTION,
        icon="mdi:car-speed-limiter",
    ),
    VagBinarySensorDescription(
        key="is_online",
        translation_key="is_online",
        data_key="is_online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        icon="mdi:car-wireless",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="connector_locked",
        translation_key="connector_locked",
        data_key="connector_locked",
        device_class=BinarySensorDeviceClass.LOCK,
        icon="mdi:ev-plug-ccs2",
        entity_category=EntityCategory.DIAGNOSTIC,
        condition="electric",
    ),
    VagBinarySensorDescription(
        key="window_heating_front",
        translation_key="window_heating_front",
        data_key="window_heating_front",
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:car-windshield",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="window_heating_back",
        translation_key="window_heating_back",
        data_key="window_heating_back",
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:car-windshield",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.8.1 #306 — 6 P1 boolean OLA-field gaps surfaced via pycupra
    # side-by-side. All brand-restricted at parser level (mostly OLA
    # SEAT/CUPRA today); brands without the underlying field leave
    # the entry None so the _DATA_PRESENT_REQUIRED gate hides it.
    VagBinarySensorDescription(
        key="seat_heating",
        translation_key="seat_heating",
        data_key="seat_heating",
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:car-seat-heater",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.31.0 (8.15.0 APK) — Škoda account consent state (read-only). ON =
    # consented. Mandatory-not-consented also raises an actionable Repair.
    VagBinarySensorDescription(
        key="mandatory_consent_given",
        translation_key="mandatory_consent_given",
        data_key="mandatory_consent_given",
        icon="mdi:file-sign",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="marketing_consent_given",
        translation_key="marketing_consent_given",
        data_key="marketing_consent_given",
        icon="mdi:email-check-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # MyŠkoda 8.18.0 — garage document ``workshopModeEnabled``. ON = the car is
    # in workshop mode (the app then holds back remote services). Škoda only,
    # data-present gated.
    VagBinarySensorDescription(
        key="workshop_mode",
        translation_key="workshop_mode",
        data_key="workshop_mode",
        icon="mdi:car-wrench",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="parking_light",
        translation_key="parking_light",
        data_key="parking_light",
        device_class=BinarySensorDeviceClass.LIGHT,
        icon="mdi:car-parking-lights",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="external_power",
        translation_key="external_power",
        data_key="external_power",
        device_class=BinarySensorDeviceClass.POWER,
        icon="mdi:power-plug",
    ),
    # My Porsche overview (#2865).
    VagBinarySensorDescription(
        key="global_privacy_mode",
        translation_key="global_privacy_mode",
        data_key="global_privacy_mode",
        icon="mdi:shield-lock",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="ota_consent_given",
        translation_key="ota_consent_given",
        data_key="ota_consent_given",
        icon="mdi:update",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="battery_care",
        translation_key="battery_care",
        data_key="battery_care",
        icon="mdi:battery-heart-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="energy_flow",
        translation_key="energy_flow",
        data_key="energy_flow",
        device_class=BinarySensorDeviceClass.POWER,
        icon="mdi:flash",
    ),
    VagBinarySensorDescription(
        key="area_alarm",
        translation_key="area_alarm",
        data_key="area_alarm",
        device_class=BinarySensorDeviceClass.SAFETY,
        icon="mdi:map-marker-alert",
    ),
    # v1.11.0 (#91 closure) — vehicle lights aggregate "any light on?".
    VagBinarySensorDescription(
        key="lights_on",
        translation_key="lights_on",
        data_key="lights_on",
        device_class=BinarySensorDeviceClass.LIGHT,
        icon="mdi:lightbulb-on-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v1.12.0 (#23) — 12V starter battery low-voltage warning. Threshold
    # 11.5 V applied in vw_eu parser. Surface as PROBLEM device class
    # so HA's binary_sensor card shows a red alert when triggered.
    VagBinarySensorDescription(
        key="warning_12v_low",
        translation_key="warning_12v_low",
        data_key="warning_12v_low",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:car-battery",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v1.15.0 — Skoda OTA update available (mysmob, app v8.10.0+,
    # endpoint ``/v1/vehicle-information/{vin}/software-version/update-status``).
    # ``releaseNotesUrl`` exposed via ``extra_state_attributes`` so users
    # can click through to read what changed.
    VagBinarySensorDescription(
        key="ota_update_available",
        translation_key="ota_update_available",
        data_key="ota_update_available",
        device_class=BinarySensorDeviceClass.UPDATE,
        icon="mdi:cellphone-arrow-down",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v1.17.1 (Bruno seq 10) — SEAT/CUPRA Battery Care mode active.
    # Battery care = OEM mode that limits charging to preserve
    # battery longevity (typically caps at the target_soc_pct from
    # /charging/battery-care/target). Read-only via two thin OLA GETs.
    VagBinarySensorDescription(
        key="battery_care_enabled",
        translation_key="battery_care_enabled",
        data_key="battery_care_enabled",
        icon="mdi:battery-heart-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v1.26.0 Welle-6 Feature Backlog (#173) — new binary sensors.
    VagBinarySensorDescription(
        key="auto_unlock_when_charged",
        translation_key="auto_unlock_when_charged",
        data_key="auto_unlock_when_charged",
        icon="mdi:lock-open-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="climate_at_unlock",
        translation_key="climate_at_unlock",
        data_key="climate_at_unlock",
        icon="mdi:car-electric",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="window_heating_enabled",
        translation_key="window_heating_enabled",
        data_key="window_heating_enabled",
        icon="mdi:car-defrost-front",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.2.0 (Skoda Scout #220 — Daniel Walter 2026-05-16) — Skoda mysmob
    # `airConditioningWithoutExternalPower` on the air-conditioning endpoint.
    # Tells you whether climatisation can run from the HV battery alone
    # (without being plugged in). Skoda-only today; gated below for phantom
    # protection so other brands don't see a meaningless OFF entity.
    VagBinarySensorDescription(
        key="air_conditioning_without_external_power",
        translation_key="air_conditioning_without_external_power",
        data_key="air_conditioning_without_external_power",
        icon="mdi:battery-charging",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.5.9 (#315/#316/#321/#327/#328/#329/#330/#333 — EIGHT Skoda
    # Scout-Reports converging 2026-05-28/29). Skoda's new Enyaq/iV
    # "Camping Mode" — climatisation runs continuously when parked.
    # Skoda-only today; phantom-protected below. When CUPRA/SEAT
    # firmware ships an equivalent (which the OLA backend is likely to
    # mirror given shared codebase), they'll auto-light up.
    VagBinarySensorDescription(
        key="camping_mode",
        translation_key="camping_mode",
        data_key="camping_mode",
        icon="mdi:tent",
    ),
    # v2.2.0 Phase 2 PR #9/20 — Companion to subscription_expiry_at
    # (PR #8/20). Simple True/False "is your Connect subscription
    # currently valid?" — perfect for HA automations like
    # ``if binary_sensor.subscription_active == off → notify``.
    # SEAT/CUPRA-only today; tri-state semantics (None preserved for
    # perpetual entitlements) prevent false-alarms.
    VagBinarySensorDescription(
        key="subscription_active",
        translation_key="subscription_active",
        data_key="subscription_active",
        icon="mdi:check-decagram",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.2.0 Phase 7 PR #1 — Skoda-only ignition state (`readiness.
    # ignitionOn`). Useful for "lock when ignition off" automations.
    VagBinarySensorDescription(
        key="ignition_on",
        translation_key="ignition_on",
        data_key="ignition_on",
        icon="mdi:key-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.2.0 Phase 7 PR #2 — VW EU + Audi telematics modem daily
    # power budget. When OFF the modem is rationing wake-ups to
    # preserve 12V → user sees long poll intervals. Diagnostic
    # category — power-users monitor this to plan a 12V check.
    VagBinarySensorDescription(
        key="daily_power_budget_available",
        translation_key="daily_power_budget_available",
        data_key="daily_power_budget_available",
        icon="mdi:battery-clock",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.2.0 Phase 7 PR #4 — Skoda mysmob isVehicleInSavedLocation.
    # Whether the car's GPS matches a user-saved home/work location.
    # Enables "auto-charge only at home" automations without a zone
    # helper. Skoda-only today; other brands stay None.
    VagBinarySensorDescription(
        key="vehicle_at_saved_location",
        translation_key="vehicle_at_saved_location",
        data_key="vehicle_at_saved_location",
        icon="mdi:home-map-marker",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.2.1 Phase 8 PR #1 — Skoda 12V battery protection threshold.
    # Companion to VW EU/Audi `daily_power_budget_available`
    # (Phase 7 PR #2) — both signal modem rationing wake-ups.
    VagBinarySensorDescription(
        key="battery_protection_limit_on",
        translation_key="battery_protection_limit_on",
        data_key="battery_protection_limit_on",
        icon="mdi:battery-alert",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.0.0 (Big-Bang) — Porsche TPMS warning aggregate (any corner
    # raising ``warning: true`` in the TIRE_PRESSURE measurement).
    # Brand-restricted via _DATA_PRESENT_REQUIRED below — non-Porsche
    # vehicles leave the field None → no phantom entity is created.
    VagBinarySensorDescription(
        key="tire_pressure_warning",
        translation_key="tire_pressure_warning",
        data_key="tire_pressure_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:car-tire-alert",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.0.0 (Big-Bang) — Vehicle alarm (issue #33).
    # Two PROBLEM-class binary_sensors:
    # - ``alarm_active``: car-level alarm state (ALARM vs NO_ALARM)
    # - ``siren_active``: siren currently sounding
    # Brand-restricted via _DATA_PRESENT_REQUIRED — only populated when
    # the Cariad-BFF actually publishes the fields.
    VagBinarySensorDescription(
        key="alarm_active",
        translation_key="alarm_active",
        data_key="alarm_active",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:shield-alert",
    ),
    VagBinarySensorDescription(
        key="siren_active",
        translation_key="siren_active",
        data_key="siren_active",
        device_class=BinarySensorDeviceClass.SOUND,
        icon="mdi:bullhorn-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.0.0 (Big-Bang) — read-only ``enabled`` binary_sensors for the
    # Companion only — charging locations, in the app's list order.
    VagBinarySensorDescription(
        key="charging_location_1_active",
        translation_key="charging_location_1_active",
        data_key="charging_location_1_active",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_1_reduced_ac_current",
        translation_key="charging_location_1_reduced_ac_current",
        data_key="charging_location_1_reduced_ac_current",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_1_auto_release_connector",
        translation_key="charging_location_1_auto_release_connector",
        data_key="charging_location_1_auto_release_connector",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_1_timer_1_enabled",
        translation_key="charging_location_1_timer_1_enabled",
        data_key="charging_location_1_timer_1_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_1_timer_2_enabled",
        translation_key="charging_location_1_timer_2_enabled",
        data_key="charging_location_1_timer_2_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_1_timer_3_enabled",
        translation_key="charging_location_1_timer_3_enabled",
        data_key="charging_location_1_timer_3_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_2_active",
        translation_key="charging_location_2_active",
        data_key="charging_location_2_active",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_2_reduced_ac_current",
        translation_key="charging_location_2_reduced_ac_current",
        data_key="charging_location_2_reduced_ac_current",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_2_auto_release_connector",
        translation_key="charging_location_2_auto_release_connector",
        data_key="charging_location_2_auto_release_connector",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_2_timer_1_enabled",
        translation_key="charging_location_2_timer_1_enabled",
        data_key="charging_location_2_timer_1_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_2_timer_2_enabled",
        translation_key="charging_location_2_timer_2_enabled",
        data_key="charging_location_2_timer_2_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_2_timer_3_enabled",
        translation_key="charging_location_2_timer_3_enabled",
        data_key="charging_location_2_timer_3_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_3_active",
        translation_key="charging_location_3_active",
        data_key="charging_location_3_active",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_3_reduced_ac_current",
        translation_key="charging_location_3_reduced_ac_current",
        data_key="charging_location_3_reduced_ac_current",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_3_auto_release_connector",
        translation_key="charging_location_3_auto_release_connector",
        data_key="charging_location_3_auto_release_connector",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_3_timer_1_enabled",
        translation_key="charging_location_3_timer_1_enabled",
        data_key="charging_location_3_timer_1_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_3_timer_2_enabled",
        translation_key="charging_location_3_timer_2_enabled",
        data_key="charging_location_3_timer_2_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_3_timer_3_enabled",
        translation_key="charging_location_3_timer_3_enabled",
        data_key="charging_location_3_timer_3_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_4_active",
        translation_key="charging_location_4_active",
        data_key="charging_location_4_active",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_4_reduced_ac_current",
        translation_key="charging_location_4_reduced_ac_current",
        data_key="charging_location_4_reduced_ac_current",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_4_auto_release_connector",
        translation_key="charging_location_4_auto_release_connector",
        data_key="charging_location_4_auto_release_connector",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_4_timer_1_enabled",
        translation_key="charging_location_4_timer_1_enabled",
        data_key="charging_location_4_timer_1_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_4_timer_2_enabled",
        translation_key="charging_location_4_timer_2_enabled",
        data_key="charging_location_4_timer_2_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_4_timer_3_enabled",
        translation_key="charging_location_4_timer_3_enabled",
        data_key="charging_location_4_timer_3_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_5_active",
        translation_key="charging_location_5_active",
        data_key="charging_location_5_active",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_5_reduced_ac_current",
        translation_key="charging_location_5_reduced_ac_current",
        data_key="charging_location_5_reduced_ac_current",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_5_auto_release_connector",
        translation_key="charging_location_5_auto_release_connector",
        data_key="charging_location_5_auto_release_connector",
        condition="electric",
        icon="mdi:ev-plug-type2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_5_timer_1_enabled",
        translation_key="charging_location_5_timer_1_enabled",
        data_key="charging_location_5_timer_1_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_5_timer_2_enabled",
        translation_key="charging_location_5_timer_2_enabled",
        data_key="charging_location_5_timer_2_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="charging_location_5_timer_3_enabled",
        translation_key="charging_location_5_timer_3_enabled",
        data_key="charging_location_5_timer_3_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # 3 departure timers. The existing ``departure_timer_X_switch``
    # entities are write-able and conflate read+write, which makes them
    # awkward as conditions in template automations. These pure-read
    # binary_sensors expose the same field with PRESENCE semantics so
    # automations can ``binary_sensor.<vin>_departure_timer_1_enabled``
    # without accidentally toggling the timer in a template loop.
    VagBinarySensorDescription(
        key="departure_timer_1_enabled",
        translation_key="departure_timer_1_enabled",
        data_key="departure_timer_1_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="departure_timer_2_enabled",
        translation_key="departure_timer_2_enabled",
        data_key="departure_timer_2_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="departure_timer_3_enabled",
        translation_key="departure_timer_3_enabled",
        data_key="departure_timer_3_enabled",
        condition="electric",
        icon="mdi:clock-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Companion (ADB) only — the timer page's Repeat switch: off means the
    # timer runs once, on its one weekday.
    VagBinarySensorDescription(
        key="departure_timer_1_repeat",
        translation_key="departure_timer_1_repeat",
        data_key="departure_timer_1_repeat",
        condition="electric",
        icon="mdi:repeat",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="departure_timer_2_repeat",
        translation_key="departure_timer_2_repeat",
        data_key="departure_timer_2_repeat",
        condition="electric",
        icon="mdi:repeat",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="departure_timer_3_repeat",
        translation_key="departure_timer_3_repeat",
        data_key="departure_timer_3_repeat",
        condition="electric",
        icon="mdi:repeat",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.5.0 (#306 goncal Mii electric, parity with PyCupra) — three
    # boolean fields that were parsed into VehicleData since v1.x but
    # never surfaced as HA entities. PyCupra ships them as binary_sensors
    # for the same VIN; we already had the data, just no entity wrapper.
    # All three are top-level booleans (no nested-dict-lookup needed).
    VagBinarySensorDescription(
        key="hood_open",
        translation_key="hood_open",
        data_key="hood_open",
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:car-cog",
    ),
    # #1798/#1802 — the trailer-hitch module's verdict. Gated by
    # _DATA_PRESENT_REQUIRED: only cars that actually report it get the entity,
    # and an unrecognised enum value leaves it None rather than claiming False.
    VagBinarySensorDescription(
        key="trailer_connected",
        translation_key="trailer_connected",
        data_key="trailer_connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        icon="mdi:truck-trailer",
    ),
    VagBinarySensorDescription(
        key="trunk_open",
        translation_key="trunk_open",
        data_key="trunk_open",
        device_class=BinarySensorDeviceClass.DOOR,
        icon="mdi:car-back",
    ),
    VagBinarySensorDescription(
        key="trunk_locked",
        translation_key="trunk_locked",
        data_key="trunk_locked",
        device_class=BinarySensorDeviceClass.LOCK,
        icon="mdi:lock",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.5.0 — sunroof state for vehicles that have one. Phantom-protected
    # below (None data → no entity), so most cars without sunroof don't
    # show a meaningless OFF entity. Mirrors PyCupra parity for #306.
    VagBinarySensorDescription(
        key="sunroof_open",
        translation_key="sunroof_open",
        data_key="sunroof_open",
        device_class=BinarySensorDeviceClass.WINDOW,
        icon="mdi:car-select",
    ),
    # v2.10.0 Group A - VW EU field parity boolean additions.
    # Phantom-protected below. The connector / preservation entries
    # use no device class because they are state flags, not sensors
    # in the traditional sense. The two roof/sunroof entries use
    # WINDOW device class with invert semantics: the underlying
    # field is ``*_closed`` (True = closed), the HA WINDOW class
    # convention is ``on = open``, so VagConnectBinarySensor inverts
    # via _CLOSED_INVERT_KEYS below.
    VagBinarySensorDescription(
        key="auto_release_ac_connector",
        translation_key="auto_release_ac_connector",
        data_key="auto_release_ac_connector",
        icon="mdi:ev-plug-ccs2",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="optimised_battery_use",
        translation_key="optimised_battery_use",
        data_key="optimised_battery_use",
        icon="mdi:battery-heart",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="sunroof_rear_closed",
        translation_key="sunroof_rear_closed",
        data_key="sunroof_rear_closed",
        device_class=BinarySensorDeviceClass.WINDOW,
        icon="mdi:car-select",
    ),
    VagBinarySensorDescription(
        key="roof_cover_closed",
        translation_key="roof_cover_closed",
        data_key="roof_cover_closed",
        device_class=BinarySensorDeviceClass.WINDOW,
        icon="mdi:car-convertible",
    ),
    # v2.10.0 Group B — SEAT/CUPRA OLA permissions endpoint. Two
    # diagnostic binary sensors expose whether the bound account is
    # the primary owner and whether it is allowed to send remote
    # commands. Phantom-protected below so other brands stay clean.
    VagBinarySensorDescription(
        key="permission_is_owner",
        translation_key="permission_is_owner",
        data_key="permission_is_owner",
        icon="mdi:account-key",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="permission_can_command",
        translation_key="permission_can_command",
        data_key="permission_can_command",
        icon="mdi:remote",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # ── v2.15.1 — EU Data Act + BFF wire-key mapping (2.15.0 plan) ──────────
    # parking_brake_engaged is shared: written by the EU Data Act portal
    # (parking_brake.is_set) and the BFF selectivestatus (parkingBrakeStatus).
    VagBinarySensorDescription(
        key="parking_brake_engaged",
        translation_key="parking_brake_engaged",
        data_key="parking_brake_engaged",
        icon="mdi:car-brake-parking",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Parking lights left/right (aggregate feeds the existing parking_light).
    VagBinarySensorDescription(
        key="parking_light_left",
        translation_key="parking_light_left",
        data_key="parking_light_left",
        device_class=BinarySensorDeviceClass.LIGHT,
        icon="mdi:car-parking-lights",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VagBinarySensorDescription(
        key="parking_light_right",
        translation_key="parking_light_right",
        data_key="parking_light_right",
        device_class=BinarySensorDeviceClass.LIGHT,
        icon="mdi:car-parking-lights",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # v2.15.2 — EU Data Act portal "charger detail" (#513 Scout). Distinct
    # from the cross-brand ``energy_flow`` above: this is the EU portal's own
    # ``energy_flow`` on/off signal. DIAGNOSTIC.
    VagBinarySensorDescription(
        key="energy_flow_active",
        translation_key="energy_flow_active",
        data_key="energy_flow_active",
        device_class=BinarySensorDeviceClass.POWER,
        icon="mdi:flash",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # ── v2.15.3 — EU Data Act portal new fields (#465/#514/#515/#516) ────────
    # Battery-care mode on/off (setting.bcam_activation). DIAGNOSTIC.
    VagBinarySensorDescription(
        key="battery_care_mode_active",
        translation_key="battery_care_mode_active",
        data_key="battery_care_mode_active",
        icon="mdi:battery-heart-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # Front bonnet lock (safe-state family, 2=locked). DIAGNOSTIC.
    VagBinarySensorDescription(
        key="bonnet_locked",
        translation_key="bonnet_locked",
        data_key="bonnet_locked",
        device_class=BinarySensorDeviceClass.LOCK,
        icon="mdi:car-door-lock",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # All present closures secured (safe_state_* rollup). DIAGNOSTIC. No
    # device_class: the field is True==secured, the natural reading; a SAFETY
    # class would invert it (on=problem) and mislabel a secured car "unsafe".
    VagBinarySensorDescription(
        key="closures_secured",
        translation_key="closures_secured",
        data_key="closures_secured",
        icon="mdi:shield-car",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Service hatch / spoiler — LOW, disabled-by-default.
    VagBinarySensorDescription(
        key="service_hatch_open",
        translation_key="service_hatch_open",
        data_key="service_hatch_open",
        device_class=BinarySensorDeviceClass.OPENING,
        icon="mdi:car-back",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="spoiler_open",
        translation_key="spoiler_open",
        data_key="spoiler_open",
        device_class=BinarySensorDeviceClass.OPENING,
        icon="mdi:car-sports",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # Oil dipstick electronic-function active — LOW, disabled-by-default.
    VagBinarySensorDescription(
        key="oil_dipstick_active",
        translation_key="oil_dipstick_active",
        data_key="oil_dipstick_active",
        icon="mdi:oil",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # Fuel reading is calculated rather than measured — LOW, disabled-by-default.
    VagBinarySensorDescription(
        key="fuel_level_estimated",
        translation_key="fuel_level_estimated",
        data_key="fuel_level_estimated",
        icon="mdi:gas-station-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # ── v2.15.4 (#523) — EU Data Act portal climatisation settings ──────────
    # All DIAGNOSTIC, LOW — disabled-by-default.
    VagBinarySensorDescription(
        key="climatisation_at_unlock",
        translation_key="climatisation_at_unlock",
        data_key="climatisation_at_unlock",
        icon="mdi:air-conditioner",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # v2.18.0 (Phase C) — one-time historical export config flag: may the car
    # pre-climate off its own drive battery (no external power needed)?
    VagBinarySensorDescription(
        key="climatisation_without_hv_power",
        translation_key="climatisation_without_hv_power",
        data_key="climatisation_without_hv_power",
        icon="mdi:car-battery",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="mirror_heating_enabled",
        translation_key="mirror_heating_enabled",
        data_key="mirror_heating_enabled",
        icon="mdi:car-side",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="climate_zone_front_left_enabled",
        translation_key="climate_zone_front_left_enabled",
        data_key="climate_zone_front_left_enabled",
        icon="mdi:thermostat",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="climate_zone_front_right_enabled",
        translation_key="climate_zone_front_right_enabled",
        data_key="climate_zone_front_right_enabled",
        icon="mdi:thermostat",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # v2.17.5 — LIVE 'active' status twins (state_*_active) of the enabled
    # settings above. Diagnostic, disabled-by-default.
    VagBinarySensorDescription(
        key="mirror_heating_active",
        translation_key="mirror_heating_active",
        data_key="mirror_heating_active",
        icon="mdi:mirror",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="climate_zone_active_front_left",
        translation_key="climate_zone_active_front_left",
        data_key="climate_zone_active_front_left",
        icon="mdi:thermostat",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="climate_zone_active_front_right",
        translation_key="climate_zone_active_front_right",
        data_key="climate_zone_active_front_right",
        icon="mdi:thermostat",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="climate_zone_active_rear_left",
        translation_key="climate_zone_active_rear_left",
        data_key="climate_zone_active_rear_left",
        icon="mdi:thermostat",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    VagBinarySensorDescription(
        key="climate_zone_active_rear_right",
        translation_key="climate_zone_active_rear_right",
        data_key="climate_zone_active_rear_right",
        icon="mdi:thermostat",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
)
BINARY_DESCRIPTIONS = BINARY_DESCRIPTIONS + _NEW_BINARY

# v2.10.0 Group A — keys whose underlying VehicleData field stores
# ``True = closed`` semantics but whose HA device class (WINDOW)
# expects ``on = open``. Listed here so ``VagConnectBinarySensor.is_on``
# inverts the value at render time. Same pattern as the LOCK-class
# invert in ``is_on`` for ``doors_locked``.
_CLOSED_INVERT_KEYS: frozenset[str] = frozenset({
    "sunroof_rear_closed",
    "roof_cover_closed",
})

# Keys the default-on hide-empty gate must NOT skip on an electric car, so the
# entity exists as "unknown" instead of vanishing after a restart. Since 5.3.0
# (#1739) the mapper no longer infers plug_connected from a scheduled charging
# plan, so a portal car that ships no plug field keeps None here, and the gate
# then dropped the entity (#2135). The value logic is unchanged: None stays None.
_SPAWN_WITHOUT_DATA: frozenset[str] = frozenset({"plug_connected"})

# v1.11.0 — same phantom-entity-prevention pattern as sensor.py.
_DATA_PRESENT_REQUIRED: frozenset[str] = frozenset({
    "global_privacy_mode",
    "ota_consent_given",
    # Companion (ADB) only: the timer page's Repeat switch. No cloud parser fills it.
    "departure_timer_1_repeat",
    "departure_timer_2_repeat",
    "departure_timer_3_repeat",
    # Companion only: unread location slots must not create entities.
    "charging_location_1_active",
    "charging_location_1_reduced_ac_current",
    "charging_location_1_auto_release_connector",
    "charging_location_1_timer_1_enabled",
    "charging_location_1_timer_2_enabled",
    "charging_location_1_timer_3_enabled",
    "charging_location_2_active",
    "charging_location_2_reduced_ac_current",
    "charging_location_2_auto_release_connector",
    "charging_location_2_timer_1_enabled",
    "charging_location_2_timer_2_enabled",
    "charging_location_2_timer_3_enabled",
    "charging_location_3_active",
    "charging_location_3_reduced_ac_current",
    "charging_location_3_auto_release_connector",
    "charging_location_3_timer_1_enabled",
    "charging_location_3_timer_2_enabled",
    "charging_location_3_timer_3_enabled",
    "charging_location_4_active",
    "charging_location_4_reduced_ac_current",
    "charging_location_4_auto_release_connector",
    "charging_location_4_timer_1_enabled",
    "charging_location_4_timer_2_enabled",
    "charging_location_4_timer_3_enabled",
    "charging_location_5_active",
    "charging_location_5_reduced_ac_current",
    "charging_location_5_auto_release_connector",
    "charging_location_5_timer_1_enabled",
    "charging_location_5_timer_2_enabled",
    "charging_location_5_timer_3_enabled",

    "trailer_connected",             # #1798 — Audi trailer hitch only
    # v2.8.1 #306 — 6 P1 boolean OLA-field gap entries. SEAT/CUPRA OLA
    # primarily; vehicles without the underlying field stay None so
    # no phantom binary sensor surfaces.
    "seat_heating",
    "mandatory_consent_given",       # Skoda-only (consents) — v2.31.0
    "marketing_consent_given",       # Skoda-only (consents) — v2.31.0
    "workshop_mode",                 # Skoda-only (garage document) — 8.18.0
    "parking_light",
    "external_power",
    "battery_care",
    "energy_flow",
    "area_alarm",
    "lights_on",
    # #901 — best-effort "driver is braking" indication. VW-only / firmware-
    # restricted at the parser; other vehicles stay None → no phantom entity.
    "driver_braking_active",
    # v4.10.0 (#1661) — BMS counter wrap flags; only portal cars shipping the
    # BMS_05 Ueberlauf signals get these.
    "hv_battery_consumption_overflow",
    "hv_battery_recuperation_overflow",
    # App 4.8.1 AccessStatus.safelockActive; only cars that report it.
    "safelock_active",
    # #1592 — Audi Q6 PPE portal brake-fluid warning lamp; cars that don't
    # report the FlexRay/ESC signal stay None → no phantom entity.
    "brake_fluid_warning",
    # Porsche HIBERNATION_MODE; other brands leave it None.
    "hibernation_mode",
    # v2.5.0 (#306 goncal Mii) — sunroof is option-dependent. Many cars
    # don't have a sunroof; parser leaves field None → no phantom entity.
    "sunroof_open",
    # v1.12.0 (#23) — vehicles without lvBattery job don't get the warning.
    "warning_12v_low",
    # v1.15.0 — Skoda-only OTA. Cross-brand support deferred (Research
    # 2026-05-02) — CARIAD-BFF + OLA don't yet expose a software-version
    # update-status endpoint.
    "ota_update_available",
    # v1.17.1 — SEAT/CUPRA-only battery care endpoint. Stays None on
    # other brands and on accounts where the feature isn't available.
    "battery_care_enabled",
    # v1.26.0 Welle-6 Feature Backlog (#173) — phantom protection.
    # Brand-restricted at parser level (only populated when backend
    # ships the field). Other vehicles → field stays None → no phantom.
    "auto_unlock_when_charged",
    "climate_at_unlock",
    "window_heating_enabled",
    # v2.2.0 (scout #220) — Skoda-only AC-without-external-power.
    # Other brands leave field None → no phantom entity.
    "air_conditioning_without_external_power",
    # v2.5.9 (8 converging Skoda scouts) — Skoda-only Camping Mode today.
    # Cross-brand auto-light-up when other OLA brands ship the feature.
    "camping_mode",
    # v2.2.0 PR #9/20 + PR #10/20 — subscription_active companion to
    # subscription_expiry_at. SEAT/CUPRA from ``mycar.services``;
    # VW EU + Audi (PR #10) from CARIAD-BFF ``userCapabilities``.
    # Field stays None on Skoda/Porsche/VW NA AND on perpetual
    # entitlements → tri-state semantics prevent false-positives.
    "subscription_active",
    # v2.2.0 Phase 7 PR #1 — Skoda-only `readiness.ignitionOn`.
    # Other brands leave field None → no phantom entity.
    "ignition_on",
    # v2.2.0 Phase 7 PR #2 — VW EU + Audi only telematics power-
    # budget. Other brands' readiness blocks don't ship this leaf →
    # field stays None → no phantom entity.
    "daily_power_budget_available",
    # v2.2.0 Phase 7 PR #4 — Skoda-only isVehicleInSavedLocation.
    # Other brands' charging endpoints don't ship this leaf →
    # field stays None → no phantom entity.
    "vehicle_at_saved_location",
    # v2.2.1 Phase 8 PR #1 — Skoda-only 12V protection threshold.
    # Other brands' readiness blocks don't ship this leaf →
    # field stays None → no phantom entity.
    "battery_protection_limit_on",
    # v2.0.0 (Big-Bang) — Porsche-only TPMS warning (PPA TIRE_PRESSURE
    # measurement). Non-Porsche vehicles leave the field None → no phantom.
    "tire_pressure_warning",
    # v2.0.0 (Big-Bang) — Vehicle alarm (issue #33). Cariad-BFF only
    # publishes alarm fields on enrolled vehicles with anti-theft
    # configured. Cars without it leave both fields None → no phantom.
    "alarm_active",
    "siren_active",
    # v2.10.0 Group A — VW EU field parity additions. Brand-restricted
    # at the parser level (CARIAD-BFF VW EU + Audi via subclass).
    # Vehicles without the underlying field stay None → no phantom.
    "auto_release_ac_connector",
    "optimised_battery_use",
    "sunroof_rear_closed",
    "roof_cover_closed",
    # v2.10.0 Group B - SEAT/CUPRA OLA permissions endpoint. Brand-
    # restricted at parser level; other brands leave the fields None
    # so no phantom binary sensor surfaces.
    "permission_is_owner",
    "permission_can_command",
    # v2.15.1 — EU Data Act + BFF wire-key mapping (2.15.0 plan). Brand/
    # firmware-restricted at the parser level; vehicles/channels without the
    # underlying field stay None so no phantom binary sensor surfaces.
    "parking_brake_engaged",
    "parking_light_left",
    "parking_light_right",
    # v2.15.2 — EU Data Act portal "charger detail" (#513 Scout).
    "energy_flow_active",
    # v2.15.3 — EU Data Act portal new fields (#465/#514/#515/#516).
    "battery_care_mode_active",
    "bonnet_locked",
    "closures_secured",
    "service_hatch_open",
    "spoiler_open",
    "oil_dipstick_active",
    "fuel_level_estimated",
    # v2.15.4 (#523) — EU Data Act portal climatisation settings. EU-Data-Act
    # dialect only; vehicles/channels without the field stay None → no phantom.
    "climatisation_at_unlock",
    "mirror_heating_enabled",
    "climate_zone_front_left_enabled",
    "climate_zone_front_right_enabled",
    # v2.15.9 (#597 audi Scout) — selectivestatus rear-zone enable flags.
    # Rear-zone climate is option-dependent; cars without it leave the
    # field None → no phantom binary sensor surfaces.
    "climate_zone_rear_left",
    "climate_zone_rear_right",
})


# b13 — platinum parallel-updates rule: the coordinator's background poll
# loop owns every API request, so entity updates need no throttling. HA reads
# this MODULE-level constant (an entity attr is a no-op).
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up binary sensors. v1.25.0 PR-C: dynamic listener spawn —
    all 4 sub-loops (descriptions / doors / windows / lights) run
    per-VIN once, idempotently re-run when new vehicles wake up."""
    coordinator: VagConnectCoordinator = entry.runtime_data
    # b3 — "hide entities without data" (default on): skip binary sensors whose
    # value hasn't arrived (None) so the device isn't flooded with "unknown".
    # Only None is treated as "no data" — False is a real "off" reading. The
    # per-id spawner re-spawns the sensor when its value first appears.
    from .const import CONF_HIDE_EMPTY_ENTITIES  # noqa: PLC0415
    from .companion.entity_twins import has_control_twin, remove_twin  # noqa: PLC0415
    hide_empty = bool(entry.options.get(
        CONF_HIDE_EMPTY_ENTITIES,
        entry.data.get(CONF_HIDE_EMPTY_ENTITIES, True),
    ))

    # v2.15.5 — surface the "ABRP data changed" diagnostic sensor only when
    # the user opted into ABRP (master switch). Default off = no extra entity.
    from .const import CONF_ABRP_ENABLE  # noqa: PLC0415
    abrp_enabled = bool(entry.options.get(
        CONF_ABRP_ENABLE,
        entry.data.get(CONF_ABRP_ENABLE, False),
    ))

    def _build_for_vin(vin: str, vehicle: dict) -> list:
        entities: list = []
        has_battery = vehicle.get("has_battery", False)
        # v2.15.5 — ABRP data-changed trigger sensor (diagnostic). Only for
        # EV/battery vehicles (ABRP is an EV route planner) and only when the
        # ABRP feature is enabled.
        if abrp_enabled and has_battery:
            entities.append(VagAbrpDataChangedSensor(coordinator, vin))
        # 1) Description-driven binary sensors
        for desc in BINARY_DESCRIPTIONS:
            if desc.condition == "electric" and not has_battery:
                continue
            if has_control_twin(coordinator, vin, vehicle, "binary_sensor", desc.key):
                remove_twin(hass, "binary_sensor", vin, desc.key)
                continue
            # v4.0.0 grounding wave — soft capability gate (opt-in via
            # desc.capability; hidden only on an explicitly-absent cap).
            if desc.capability is not None and coordinator.read_capability_hidden(
                vin, desc.capability
            ):
                continue
            # v1.11.0 (#91) — phantom-entity prevention.
            if (
                desc.key in _DATA_PRESENT_REQUIRED
                and vehicle.get(desc.data_key) is None
            ):
                continue
            # b3 — broad hide-empty (None only, so a real False still shows).
            # Keys in _SPAWN_WITHOUT_DATA are exempt (#2135); they are all
            # condition="electric", so a combustion car never reaches this point.
            if (
                hide_empty
                and desc.data_key
                and vehicle.get(desc.data_key) is None
                and desc.key not in _SPAWN_WITHOUT_DATA
            ):
                continue
            entities.append(VagConnectBinarySensor(coordinator, vin, desc))

        # 2) Per-door sensors
        for door_id in vehicle.get("doors_individual", {}):
            entities.append(VagDoorSensor(coordinator, vin, door_id))
        # 3) Per-window sensors (SEAT/CUPRA OLA today)
        for window_id in vehicle.get("windows_individual", {}):
            entities.append(VagWindowSensor(coordinator, vin, window_id))
        # 4) Per-light sensors (v1.12.0 #91 leftover)
        for light_id in vehicle.get("lights_individual", {}):
            entities.append(VagLightSensor(coordinator, vin, light_id))
        # 5) Per-source connectivity sensors — one per armed read channel, so a
        # user can see which sources this car is connected to (active vs standby),
        # incl. the Škoda official API (active live source + failover) (#1286).
        # Cross-brand.
        for token in (vehicle.get("channel_status") or {}):
            entities.append(VagSourceConnectivitySensor(coordinator, vin, token))
        # 6) #465 — automatable "data stale" binary (device_class=PROBLEM) for a
        # car whose capture time can freeze while polls keep succeeding. Gated on a
        # populated capture timestamp so brands that never carry one don't get a
        # permanent "unknown" entity. Cross-brand (portal + Škoda-native).
        if vehicle.get("last_seen_at") is not None:
            entities.append(VagDataStaleSensor(coordinator, vin))
        return entities

    register_dynamic_spawner(entry, coordinator, async_add_entities, _build_for_vin)


class VagConnectBinarySensor(VagConnectEntity, BinarySensorEntity):
    entity_description: VagBinarySensorDescription

    def __init__(self, coordinator: VagConnectCoordinator, vin: str, description: VagBinarySensorDescription) -> None:
        super().__init__(coordinator, vin, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        val = self._vehicle.get(self.entity_description.data_key)
        if val is None:
            return None
        # v1.20.1 (#131 Chr1sDub Skoda Octavia iV bug-report) — fix
        # inverted UI for HA's LOCK device class. HA convention:
        # ``BinarySensorDeviceClass.LOCK`` → ``is_on=True`` means
        # "open" / "unsafe" / "unlocked"; ``is_on=False`` means
        # "locked" / "safe". Our internal model field convention
        # (``data["doors_locked"] = True`` when locked) matches the
        # natural-language reading but is the opposite of the LOCK
        # class semantic. Without this invert, HA showed "Unlocked"
        # in the UI for actually-locked vehicles — confusing for
        # every Skoda user since the binary_sensor was added.
        # The lock entity (lock.py:is_locked) reads the same field
        # but uses the LockEntity convention which is non-inverted,
        # so it was always correct.
        if (
            self.entity_description.device_class
            == BinarySensorDeviceClass.LOCK
        ):
            return not bool(val)
        # v2.10.0 Group A — keys stored as ``True = closed`` need the
        # same invert for the HA WINDOW device class (``on = open``).
        if self.entity_description.key in _CLOSED_INVERT_KEYS:
            return not bool(val)
        return bool(val)

    def _platform_attributes(self) -> dict[str, Any] | None:
        """v1.15.0 — surface OTA release-notes URL on the update sensor.

        Pattern from the Trip-Stats `recent_trips` attrs in v1.14.0:
        list-shaped or freely-formed metadata lives here, not in the
        state string (which has a 255 char limit and is recorder-noisy).
        """
        # #2865: keep settings with their own slot, even for an inactive
        # timer. A configured timer is not necessarily an enabled timer.
        if self.entity_description.key in (
            "departure_timer_1_enabled", "departure_timer_2_enabled", "departure_timer_3_enabled",
        ):
            options = self._vehicle.get("departure_options")
            if isinstance(options, dict):
                details = options.get(self.entity_description.key.split("_")[2])
                if isinstance(details, dict) and details:
                    return dict(details)
        if self.entity_description.key == "ota_update_available":
            url = self._vehicle.get("ota_release_notes_url")
            status = self._vehicle.get("software_update_status")
            attrs: dict[str, Any] = {}
            if isinstance(url, str) and url:
                attrs["release_notes_url"] = url
            if isinstance(status, str) and status:
                attrs["raw_status"] = status
            return attrs or None
        return None


# v2.15.5 — ABRP "data changed" trigger sensor.


class VagAbrpDataChangedSensor(VagConnectEntity, BinarySensorEntity):
    """Diagnostic: ON when telemetry differs from the last ABRP upload.

    The idempotent automation trigger for the shipped ABRP blueprint. ON
    means "there is a NEW telemetry snapshot worth uploading"; the
    ``vag_connect.abrp_send`` service records the fingerprint on a successful
    send, which flips this back OFF — so the blueprint never uploads the same
    snapshot twice. Carries NO data itself (no soc / gps), so it's safe to
    enable regardless of the privacy posture; the actual GPS only leaves the
    house when ``abrp_send`` runs (gated behind the user's own automation).
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:map-marker-path"
    _attr_translation_key = "abrp_data_changed"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "abrp_data_changed")

    @property
    def is_on(self) -> bool | None:
        from .abrp import has_sendable_soc, telemetry_fingerprint  # noqa: PLC0415

        vehicle = self._vehicle
        if not vehicle:
            return None
        # Need at least soc before anything is uploadable. The same question
        # the send gate asks: a state of charge on loan from a linked dongle is
        # never sent, so it must not announce an upload that would then fail.
        if not has_sendable_soc(vehicle):
            return False
        current = telemetry_fingerprint(vehicle)
        last = self.coordinator.abrp_last_sent_fingerprint.get(self._vin)
        # Never uploaded yet → there IS something new to upload.
        if last is None:
            return True
        return current != last

    def _platform_attributes(self) -> dict[str, Any] | None:
        last = self.coordinator.abrp_last_sent_fingerprint.get(self._vin)
        attrs: dict[str, Any] = {
            "last_upload_recorded": last is not None,
        }
        return attrs


class VagSourceConnectivitySensor(VagConnectEntity, BinarySensorEntity):
    """Connectivity indicator for ONE read channel (data source).

    ON = the car is connected to that source, whether it is actively feeding values
    or sitting on standby (e.g. the Škoda official API contributes as an active live
    source on healthy cycles and also serves as the hard-failure failover). Answers
    "which sources am I connected to",
    per source, across every brand (#1286). The live detail — active vs standby, how
    many of the car's readings this source provides, when it last contributed, and
    for the EU Data Act portal its feed health — is exposed as attributes.
    """

    # Stay visible when the car's poll fails — a connectivity indicator that
    # disappears exactly when connectivity drops is worse than useless.
    _stay_available_on_poll_failure = True

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_icon = "mdi:transit-connection-variant"
    _attr_translation_key = "data_source"

    def __init__(
        self, coordinator: VagConnectCoordinator, vin: str, token: str
    ) -> None:
        super().__init__(coordinator, vin, f"connectivity_{token}")
        self._token = token
        from ._channel_labels import channel_display_name  # noqa: PLC0415
        self._attr_translation_placeholders = {"source": channel_display_name(token)}

    def _status(self) -> dict[str, Any]:
        cs = self._vehicle.get("channel_status")
        if isinstance(cs, dict):
            s = cs.get(self._token)
            if isinstance(s, dict):
                return s
        return {}

    @property
    def is_on(self) -> bool | None:
        s = self._status()
        # No status entry (channel no longer armed) → None, which HA renders as
        # state "unknown" (not "unavailable", which would need `available=False`,
        # and not a misleading "off"/disconnected).
        if not s:
            return None
        # #2826 (donjo3) — the companion (ADB) channel carries a real phone-link
        # verdict (``connected``). For it the sensor must track the phone actually
        # being connected, not merely that the channel is armed: ``armed`` stays
        # True while the add-on is configured, which froze the sensor on
        # "connected" while the phone was asleep. Cloud channels have no
        # ``connected`` key and keep the armed semantics unchanged.
        if "connected" in s:
            return bool(s["connected"])
        return bool(s.get("armed"))

    def _platform_attributes(self) -> dict[str, Any] | None:
        s = self._status()
        if not s:
            return None
        if s.get("active"):
            status = "active"
        elif s.get("failover"):
            status = "standby (failover)"
        else:
            status = "standby"
        attrs: dict[str, Any] = {"status": status}
        if s.get("active_values") is not None:
            attrs["active_entities"] = s.get("active_values")
            attrs["total_entities"] = s.get("total_values")
        if s.get("last_active"):
            attrs["last_active"] = s.get("last_active")
        # #465 (BooM80) — the value/value-less split rides on the eu_data_act
        # status entry alongside portal_health; surface it so a user can see the
        # feed is thin because VW delivered names without values, not a bug.
        for k in (
            "portal_health",
            "minutes_since_last_snapshot",
            "fields_with_values",
            "fields_delivered_without_values",
            "valueless_field_names",
        ):
            if s.get(k) is not None:
                attrs[k] = s.get(k)
        return attrs


class VagDataStaleSensor(VagConnectEntity, BinarySensorEntity):
    """#465 — True once the car's own data-capture time has frozen past the
    stale-data threshold (the automatable twin of the stale-data Repair).

    A poll can keep succeeding while the car's ``last_seen_at`` stops advancing — a
    lapsed EU-DA feed presenting days-old data as live (cyrano330's ID.Buzz froze
    ~44 h). ``portal_health``/``minutes_since_last_snapshot`` already expose this as
    an enum/number; this adds a ``device_class=PROBLEM`` boolean a user can trigger
    an automation on directly, brand-agnostic (also covers Škoda-native / BFF reads
    that carry ``last_seen_at`` but no ``portal_health``)."""

    # Stay visible when a poll fails — a staleness indicator that vanishes exactly
    # when data goes stale would be worse than useless (mirrors the connectivity
    # sensor).
    _stay_available_on_poll_failure = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "data_stale"

    def __init__(self, coordinator: VagConnectCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "data_stale")

    @property
    def is_on(self) -> bool | None:
        val = self._vehicle.get("data_stale")
        return bool(val) if val is not None else None

    def _platform_attributes(self) -> dict[str, Any] | None:
        v = self._vehicle
        attrs: dict[str, Any] = {}
        for k in ("minutes_since_last_snapshot", "portal_health", "last_snapshot_at"):
            if v.get(k) is not None:
                attrs[k] = v.get(k)
        # #1917 — the state judges the newest capture of the whole vehicle,
        # so a feed that keeps delivering some values stays "not stale" while
        # others have not arrived for days. Those are listed here: the values
        # kept from earlier polls for at least the same threshold.
        threshold = self._carried_threshold_s()
        if threshold is not None:
            old = carried_too_long(v, threshold)
            if old:
                attrs["stale_carried_fields"] = old
        return attrs or None


# Per-door binary sensors.
# v2.23.1 — map the camelCase part-id to a snake_case translation_key so the
# friendly name is localised (all 12 locales) instead of the old hardcoded
# English _attr_name (which leaked "Door Front Left"/"Trunk" into non-English
# HA). Entity keys / unique_ids are unchanged (still door_<camelCaseId>).
_DOOR_TKEYS = {
    "frontLeft":  "door_front_left",
    "frontRight": "door_front_right",
    "rearLeft":   "door_rear_left",
    "rearRight":  "door_rear_right",
    "trunk":      "door_trunk",
    "bonnet":     "door_bonnet",
}


class VagDoorSensor(VagConnectEntity, BinarySensorEntity):
    """Binary Sensor für eine einzelne Tür/Kofferraum/Motorhaube."""

    _attr_device_class = BinarySensorDeviceClass.DOOR

    def __init__(
        self,
        coordinator: VagConnectCoordinator,
        vin: str,
        door_id: str,
    ) -> None:
        super().__init__(coordinator, vin, f"door_{door_id}")
        self._door_id = door_id
        _tkey = _DOOR_TKEYS.get(door_id)
        if _tkey:
            self._attr_translation_key = _tkey
        else:
            self._attr_name = door_id
        self._attr_icon = "mdi:car-door" if "door" in door_id.lower() or "rear" in door_id.lower() or "front" in door_id.lower() else "mdi:car-door-lock"

    @property
    def is_on(self) -> bool | None:
        doors = self._vehicle.get("doors_individual", {})
        val = doors.get(self._door_id)
        return bool(val) if val is not None else None


# v1.8.9 (Session 3C) — per-window binary sensors.
# Layout mirrors ``_DOOR_NAMES``; populated by SEAT/CUPRA OLA paths
# (``status.windows.{position}``). State convention: ``True`` means
# *open* (BinarySensorDeviceClass.WINDOW reports True for "the
# detected event", i.e. open). Internally we store ``True`` for
# *closed* in ``windows_individual`` (consistent with
# ``doors_individual``), so ``is_on`` inverts that.

_WINDOW_TKEYS = {
    "frontLeft":  "window_front_left",
    "frontRight": "window_front_right",
    "rearLeft":   "window_rear_left",
    "rearRight":  "window_rear_right",
}


class VagWindowSensor(VagConnectEntity, BinarySensorEntity):
    """Binary Sensor für ein einzelnes Fenster (CUPRA/SEAT initial)."""

    _attr_device_class = BinarySensorDeviceClass.WINDOW

    def __init__(
        self,
        coordinator: VagConnectCoordinator,
        vin: str,
        window_id: str,
    ) -> None:
        super().__init__(coordinator, vin, f"window_{window_id}")
        self._window_id = window_id
        # v2.23.1 — localise via translation_key instead of hardcoded English.
        _tkey = _WINDOW_TKEYS.get(window_id)
        if _tkey:
            self._attr_translation_key = _tkey
        else:
            self._attr_name = window_id
        self._attr_icon = "mdi:car-door"

    @property
    def is_on(self) -> bool | None:
        windows = self._vehicle.get("windows_individual", {})
        val = windows.get(self._window_id)
        # Stored value: True == closed. is_on for WINDOW device_class
        # means "open detected" — invert.
        return (not val) if val is not None else None


# v1.12.0 (#91 leftover) — per-light binary sensors. Mirror the
# door/window pattern: dynamically created at setup time based on
# whatever names the v1.11.0 vw_eu light parser put into
# ``lights_individual``. Vehicles whose firmware ships an unknown
# light element shape leave that dict empty → no per-light entities,
# only the aggregate ``lights_on`` + ``lights_count`` from v1.11.0.
class VagLightSensor(VagConnectEntity, BinarySensorEntity):
    """Binary Sensor für ein einzelnes Fahrzeuglicht (frontLeft etc.).

    state: True == "this light is on" (BinarySensorDeviceClass.LIGHT
    convention matches the parser's bool semantics directly).
    """

    _attr_device_class = BinarySensorDeviceClass.LIGHT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:lightbulb-on-outline"

    # v2.23.1 — localise the common light positions instead of the old
    # hardcoded English "Light <id>". CARIAD light names are open-ended, so
    # unknown ids keep the English fallback.
    # Only the positions we ship verified 12-locale names for. Any other
    # CARIAD light name keeps the English fallback rather than pointing at a
    # missing translation_key (which would render an empty friendly name).
    _LIGHT_TKEYS = {
        "left":  "light_left",
        "right": "light_right",
    }

    def __init__(
        self,
        coordinator: VagConnectCoordinator,
        vin: str,
        light_id: str,
    ) -> None:
        super().__init__(coordinator, vin, f"light_{light_id}")
        self._light_id = light_id
        _tkey = self._LIGHT_TKEYS.get(light_id)
        if _tkey:
            self._attr_translation_key = _tkey
        else:
            # Unknown light name — keep a readable fallback.
            self._attr_name = f"Light {light_id}"

    @property
    def is_on(self) -> bool | None:
        lights = self._vehicle.get("lights_individual", {})
        val = lights.get(self._light_id)
        return bool(val) if val is not None else None


async def _async_setup_light_sensors(
    coordinator: VagConnectCoordinator,
    vin: str,
    vehicle: dict,
    entities: list,
) -> None:
    """Create per-light binary sensors based on ``lights_individual`` dict.

    Empty dict → no entities, so a car that never reports individual
    lights doesn't grow phantom ones.
    """
    lights = vehicle.get("lights_individual", {})
    for light_id in lights:
        entities.append(VagLightSensor(coordinator, vin, light_id))
