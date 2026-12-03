# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""#2304 - the sensor and number pairs fit Home Assistant's own tables.

When it adds a sensor, Home Assistant checks two pairs and logs a warning for an
impossible one: the state class against the device class
(``DEVICE_CLASS_STATE_CLASSES``) and the native unit against the device class
(``DEVICE_CLASS_UNITS``). The number platform has its own unit table. The fuel
amount of the last trip had the volume device class with the measurement state
class, which no Home Assistant version allows, so every start logged a warning.

The tables are imported from the installed Home Assistant, not copied, so CI
applies the newest table as soon as it installs a new release.

What the gate covers:

- every description in ``SENSOR_DESCRIPTIONS`` and ``NUMBER_DESCRIPTIONS``;
- the class attributes ``_attr_device_class``, ``_attr_state_class`` and
  ``_attr_native_unit_of_measurement`` of every ``SensorEntity`` and
  ``NumberEntity`` subclass that ``sensor.py`` and ``number.py`` define at
  module level, found by walking the imported modules, not their source text.
  Each value is what an instance sees before its ``__init__`` runs, resolved
  by Home Assistant's own attribute properties along the whole MRO.

What it does not cover: values assigned on the instance (in ``__init__`` or
later), entity classes defined in other modules or inside a function, and the
mix of a class attribute with a description's values on one entity:
descriptions and class attributes are each judged on their own.
"""
from __future__ import annotations

import inspect
from collections.abc import Iterable
from types import ModuleType
from typing import Any

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
)
from homeassistant.components.number.const import (
    DEVICE_CLASS_UNITS as NUMBER_DEVICE_CLASS_UNITS,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.components.sensor.const import (
    DEVICE_CLASS_STATE_CLASSES,
    DEVICE_CLASS_UNITS,
)

from custom_components.vag_connect import number as number_platform
from custom_components.vag_connect import sensor as sensor_platform
from custom_components.vag_connect.number import NUMBER_DESCRIPTIONS
from custom_components.vag_connect.sensor import SENSOR_DESCRIPTIONS

_PACKAGE = "custom_components.vag_connect"


def _sensor_problems(
    descriptions: Iterable[SensorEntityDescription],
) -> tuple[list[str], int]:
    """The pairs Home Assistant warns about, and how many pairs were checked.

    Same conditions as the sensor platform's own checks: a state class is
    judged only together with a device class that has an entry in the table,
    and so is the unit.
    """
    problems: list[str] = []
    checked = 0
    for desc in descriptions:
        device_class = desc.device_class
        if device_class is None:
            continue
        classes = DEVICE_CLASS_STATE_CLASSES.get(device_class)
        if desc.state_class is not None and classes is not None:
            checked += 1
            if desc.state_class not in classes:
                problems.append(
                    f"{desc.key}: state class {desc.state_class!s} with device "
                    f"class {device_class!s}, allowed {sorted(map(str, classes))}"
                )
        units = DEVICE_CLASS_UNITS.get(device_class)
        if units is not None:
            checked += 1
            if desc.native_unit_of_measurement not in units:
                problems.append(
                    f"{desc.key}: unit {desc.native_unit_of_measurement!r} with "
                    f"device class {device_class!s}"
                )
    return problems, checked


def _number_problems(
    descriptions: Iterable[NumberEntityDescription],
) -> tuple[list[str], int]:
    problems: list[str] = []
    checked = 0
    for desc in descriptions:
        device_class = desc.device_class
        if device_class is None:
            continue
        units = NUMBER_DEVICE_CLASS_UNITS.get(device_class)
        if units is not None:
            checked += 1
            if desc.native_unit_of_measurement not in units:
                problems.append(
                    f"{desc.key}: unit {desc.native_unit_of_measurement!r} with "
                    f"device class {device_class!s}"
                )
    return problems, checked


def _class_attr(cls: type, name: str) -> Any:
    """The class-level value of ``_attr_<name>`` that an instance of ``cls`` sees.

    Read from an instance made without running ``__init__``, so Home
    Assistant's own entity metaclass resolves it (it moves a class attribute
    ``_attr_<name>`` to ``__attr_<name>`` behind a property) along the whole
    MRO, Home Assistant's own classes included. Unset counts as ``None``.
    """
    instance = object.__new__(cls)
    return getattr(instance, f"_attr_{name}", None)


def _entity_classes(module: ModuleType, base: type) -> list[type]:
    """Every subclass of ``base`` that ``module`` defines at module level."""
    return [
        obj
        for obj in vars(module).values()
        if inspect.isclass(obj)
        and issubclass(obj, base)
        and obj.__module__ == module.__name__
    ]


def _sensor_classes_as_descriptions(module: ModuleType) -> list[SensorEntityDescription]:
    """The class attributes of each sensor class, as a description to judge."""
    return [
        SensorEntityDescription(
            key=f"class {cls.__name__}",
            device_class=_class_attr(cls, "device_class"),
            state_class=_class_attr(cls, "state_class"),
            native_unit_of_measurement=_class_attr(cls, "native_unit_of_measurement"),
        )
        for cls in _entity_classes(module, SensorEntity)
    ]


def _number_classes_as_descriptions(module: ModuleType) -> list[NumberEntityDescription]:
    """The class attributes of each number class, as a description to judge."""
    return [
        NumberEntityDescription(
            key=f"class {cls.__name__}",
            device_class=_class_attr(cls, "device_class"),
            native_unit_of_measurement=_class_attr(cls, "native_unit_of_measurement"),
        )
        for cls in _entity_classes(module, NumberEntity)
    ]


def test_every_sensor_pair_is_one_home_assistant_allows() -> None:
    problems, checked = _sensor_problems(SENSOR_DESCRIPTIONS)
    assert problems == []
    # A gate that checked nothing would pass as well
    assert checked >= 50


def test_every_number_unit_is_one_home_assistant_allows() -> None:
    problems, checked = _number_problems(NUMBER_DESCRIPTIONS)
    assert problems == []
    assert checked >= 5


def test_the_fuel_amount_of_the_last_trip_keeps_its_unit_and_statistics() -> None:
    desc = next(
        d for d in SENSOR_DESCRIPTIONS if d.key == "last_trip_total_fuel_consumption_l"
    )
    assert desc.device_class is None
    assert desc.native_unit_of_measurement == "L"
    assert desc.state_class is SensorStateClass.MEASUREMENT


def test_the_gate_catches_a_deliberately_bad_description() -> None:
    """Positive control: one bad pair of each kind, and one good description."""
    bad_state = SensorEntityDescription(
        key="bad_state",
        device_class=SensorDeviceClass.VOLUME,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="L",
    )
    bad_unit = SensorEntityDescription(
        key="bad_unit",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="L",
    )
    good = SensorEntityDescription(
        key="good",
        device_class=SensorDeviceClass.VOLUME,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="L",
    )
    problems, _ = _sensor_problems([bad_state, bad_unit, good])
    assert [p.split(":")[0] for p in problems] == ["bad_state", "bad_unit"]

    bad_number = NumberEntityDescription(
        key="bad_number",
        device_class=NumberDeviceClass.BATTERY,
        native_unit_of_measurement="L",
    )
    problems, _ = _number_problems([bad_number])
    assert [p.split(":")[0] for p in problems] == ["bad_number"]


def test_every_class_level_pair_is_one_home_assistant_allows() -> None:
    sensors = _sensor_classes_as_descriptions(sensor_platform)
    numbers = _number_classes_as_descriptions(number_platform)
    assert _sensor_problems(sensors)[0] == []
    assert _number_problems(numbers)[0] == []
    # Today no class pairs a device class from the tables with a state class or
    # unit of its own, so nothing is counted as checked. These floors keep a
    # scan that finds no class, or reads no value, from passing as clean.
    assert len(sensors) >= 5
    assert len(numbers) >= 3
    assert sum(d.device_class is not None for d in sensors) >= 3
    assert sum(d.native_unit_of_measurement is not None for d in sensors) >= 1
    assert sum(d.native_unit_of_measurement is not None for d in numbers) >= 2


def test_the_gate_catches_a_bad_pair_set_on_a_class() -> None:
    """Positive control for the class scan.

    The classes go through Home Assistant's real entity metaclass, sit in a
    module named as part of this integration, and are found by the same scan.
    One takes its device class from a plain mixin, so the MRO walk and the
    attribute the metaclass leaves alone are both exercised.
    """
    probe = ModuleType(f"{_PACKAGE}._gate_probe")

    class BadStateSensor(SensorEntity):
        __module__ = probe.__name__
        _attr_device_class = SensorDeviceClass.VOLUME
        _attr_state_class = SensorStateClass.MEASUREMENT
        _attr_native_unit_of_measurement = "L"

    class TemperatureMixin:
        __module__ = probe.__name__
        _attr_device_class = SensorDeviceClass.TEMPERATURE

    class BadUnitSensor(TemperatureMixin, SensorEntity):
        __module__ = probe.__name__
        _attr_native_unit_of_measurement = "L"

    class GoodSensor(SensorEntity):
        __module__ = probe.__name__
        _attr_device_class = SensorDeviceClass.VOLUME
        _attr_state_class = SensorStateClass.TOTAL
        _attr_native_unit_of_measurement = "L"

    class BadNumber(NumberEntity):
        __module__ = probe.__name__
        _attr_device_class = NumberDeviceClass.BATTERY
        _attr_native_unit_of_measurement = "L"

    for cls in (BadStateSensor, TemperatureMixin, BadUnitSensor, GoodSensor, BadNumber):
        setattr(probe, cls.__name__, cls)

    problems, _ = _sensor_problems(_sensor_classes_as_descriptions(probe))
    assert [p.split(":")[0] for p in problems] == [
        "class BadStateSensor",
        "class BadUnitSensor",
    ]
    problems, _ = _number_problems(_number_classes_as_descriptions(probe))
    assert [p.split(":")[0] for p in problems] == ["class BadNumber"]
