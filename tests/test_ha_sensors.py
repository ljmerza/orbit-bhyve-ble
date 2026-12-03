"""Sensor values that need no running Home Assistant: program day summaries,
restored readings and the signal sensor."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("homeassistant")

from orbit_bhyve.devices.base import DeviceState, ProgramSummary  # noqa: E402
from orbit_bhyve.sensor import (  # noqa: E402
    BHyveBatteryVoltageSensor,
    BHyveGen1WaterUsedSensor,
    BHyveRssiSensor,
    BHyveWaterUsedSensor,
    _fmt_days,
)


@pytest.mark.parametrize("summary, text", [
    (ProgramSummary(slot=1, day_mode="weekdays", weekday_mask=0x7F), "Every day"),
    (ProgramSummary(slot=1, day_mode="weekdays", weekday_mask=0b0100010), "Mon, Fri"),
    (ProgramSummary(slot=1, day_mode="weekdays", weekday_mask=None), "(none)"),
    (ProgramSummary(slot=1, day_mode="interval", interval_days=3), "Every 3 days"),
    (
        ProgramSummary(
            slot=1, day_mode="interval", interval_days=2,
            interval_anchor="2026-05-01T00:00:00Z",
        ),
        "Every 2 days from 2026-05-01",
    ),
    (ProgramSummary(slot=1, day_mode="odd"), "Odd days"),
    (ProgramSummary(slot=1, day_mode="once"), "Once"),
    (ProgramSummary(slot=1, day_mode="custom"), "custom"),
    (ProgramSummary(slot=1, day_mode=None), "None"),
])
def test_program_days(summary: ProgramSummary, text: str) -> None:
    assert _fmt_days(summary) == text


def _coord(**device: Any) -> Any:
    dev = SimpleNamespace(
        name="Garden", unique_id="garden", cloud_id="c1", hardware="HT25G2-0001",
        firmware="0111", mac="44:67:55:00:00:01", state=DeviceState(), **device,
    )
    return SimpleNamespace(device=dev, data=None)


def _restored(sensor: Any, value: Any) -> None:
    """Run async_added_to_hass with `value` as the last stored reading."""
    sensor.hass = SimpleNamespace()
    last = SimpleNamespace(native_value=value) if value is not None else None
    with (
        patch(
            "homeassistant.helpers.update_coordinator.CoordinatorEntity.async_added_to_hass",
            AsyncMock(),
        ),
        patch.object(
            type(sensor), "async_get_last_sensor_data", AsyncMock(return_value=last)
        ),
    ):
        asyncio.run(sensor.async_added_to_hass())


def test_battery_voltage_falls_back_to_restored() -> None:
    sensor = BHyveBatteryVoltageSensor(_coord(battery_mv=None))
    _restored(sensor, 2900)
    assert sensor.native_value == 2900
    sensor.coordinator.device.battery_mv = 3010
    assert sensor.native_value == 3010


def test_rssi_reads_the_device() -> None:
    assert BHyveRssiSensor(_coord(rssi=-71)).native_value == -71


@pytest.mark.parametrize("restored, total", [(12.5, 12.5), ("garbage", 0.0), (None, 0.0)])
def test_water_used_restores_its_total(restored: Any, total: float) -> None:
    sensor = BHyveWaterUsedSensor(_coord(flow_counts_per_gallon=433))
    _restored(sensor, restored)
    assert sensor._total == total


@pytest.mark.parametrize("restored, value", [(4.25, 4.25), ("garbage", 0.0), (None, 0.0)])
def test_gen1_water_used_restored(restored: Any, value: float) -> None:
    sensor = BHyveGen1WaterUsedSensor(_coord())
    _restored(sensor, restored)
    assert sensor.native_value == value
    sensor.coordinator.device.state.water_used_gen1_l = 7.0
    assert sensor.native_value == 7.0
