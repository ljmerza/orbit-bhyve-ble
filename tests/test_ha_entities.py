"""Entity actions and restore-state through a real Home Assistant."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant, State  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    mock_restore_cache_with_extra_data,
)

from custom_components.orbit_bhyve.devices.base import ProgramSummary  # noqa: E402

from ha_common import G2, MESH, XD, make_entry, setup  # noqa: E402

pytestmark = pytest.mark.usefixtures("ha_ready")

PB = "custom_components.orbit_bhyve.devices.protobuf.BHyveProtobufDevice"
HT25 = "custom_components.orbit_bhyve.devices.ht25.BHyveHT25Device"


@pytest.fixture
async def entry(hass: HomeAssistant) -> Any:
    e = make_entry([G2, MESH, XD])
    await setup(hass, e)
    return e


def coord(entry: Any, cloud_id: str) -> Any:
    return entry.runtime_data.coordinators[cloud_id]


async def press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )


async def service(hass: HomeAssistant, domain: str, name: str, entity_id: str, **data: Any) -> None:
    await hass.services.async_call(
        domain, name, {"entity_id": entity_id, **data}, blocking=True
    )


async def test_buttons(hass: HomeAssistant, entry: Any) -> None:
    with (
        patch(f"{HT25}.async_manual_sync", AsyncMock()) as sync,
        patch(f"{PB}.read_flow", AsyncMock()) as read_flow,
        patch(f"{PB}.identify", AsyncMock(return_value=True)) as identify,
        patch(
            "custom_components.orbit_bhyve.button.async_start_recovery"
        ) as recover,
    ):
        await press(hass, "button.valve_mesh_sync")
        await press(hass, "button.valve_g2_check_flow")
        await press(hass, "button.valve_g2_identify")
        await press(hass, "button.valve_mesh_recover_firmware")
    sync.assert_awaited_once()
    read_flow.assert_awaited_once()
    identify.assert_awaited_once()
    assert recover.call_args.args[1] is entry
    assert recover.call_args.args[2] is coord(entry, "mesh")


async def test_buttons_skip_keyless_devices(hass: HomeAssistant, entry: Any) -> None:
    g2 = coord(entry, "g2")
    g2.device.connection = None
    with (
        patch(f"{PB}.async_manual_sync", AsyncMock()) as sync,
        patch(f"{PB}.read_flow", AsyncMock()) as read_flow,
        patch(f"{PB}.identify", AsyncMock()) as identify,
    ):
        await press(hass, "button.valve_g2_sync")
        await press(hass, "button.valve_g2_check_flow")
        await press(hass, "button.valve_g2_identify")
    assert not (sync.called or read_flow.called or identify.called)


async def test_program_buttons_need_a_program_and_a_run(
    hass: HomeAssistant, entry: Any
) -> None:
    xd = coord(entry, "xd")
    xd.device.state.programs = {2: ProgramSummary(slot=2, empty=False, enabled=True)}
    xd.device.state.is_watering = True
    xd.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get("button.valve_xd_run_program_b").state != "unavailable"
    assert hass.states.get("button.valve_xd_run_program_a").state == "unavailable"
    assert hass.states.get("button.valve_xd_skip_zone").state != "unavailable"
    assert hass.states.get("switch.valve_xd_program_b").state == "on"

    with (
        patch(f"{PB}.run_program", AsyncMock(return_value=True)) as run,
        patch(f"{PB}.skip_current_station", AsyncMock(return_value=False)),
    ):
        await press(hass, "button.valve_xd_run_program_b")
        with pytest.raises(HomeAssistantError) as exc:
            await press(hass, "button.valve_xd_skip_zone")
    run.assert_awaited_once_with(2)
    assert exc.value.translation_key == "write_not_confirmed"


async def test_ble_failure_is_a_translated_error(hass: HomeAssistant, entry: Any) -> None:
    with (
        patch(f"{PB}.identify", AsyncMock(side_effect=TimeoutError())),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await press(hass, "button.valve_g2_identify")
    assert exc.value.translation_key == "ble_action_failed"
    assert exc.value.translation_placeholders["action"] == "identify"


async def test_switches(hass: HomeAssistant, entry: Any) -> None:
    mesh = coord(entry, "mesh")
    await service(hass, "switch", "turn_on", "switch.valve_mesh_flow_measurement")
    assert mesh.device.flow_gen1_enabled is True
    assert hass.states.get("switch.valve_mesh_flow_measurement").state == "on"
    with patch(f"{HT25}.on_watering_finished") as finished:
        await service(hass, "switch", "turn_off", "switch.valve_mesh_flow_measurement")
    finished.assert_called_once()
    assert mesh.device.flow_gen1_enabled is False

    xd = coord(entry, "xd")
    xd.device.state.controller_mode = 1
    xd.device.state.programs = {1: ProgramSummary(slot=1, empty=False, enabled=False)}
    xd.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get("switch.valve_xd_automatic_watering").state == "on"
    assert hass.states.get("switch.valve_xd_program_a").state == "off"
    with (
        patch(f"{PB}.set_controller_mode", AsyncMock(return_value=True)) as mode,
        patch(f"{PB}.set_program_enabled", AsyncMock(return_value=True)) as enable,
    ):
        await service(hass, "switch", "turn_off", "switch.valve_xd_automatic_watering")
        await service(hass, "switch", "turn_on", "switch.valve_xd_program_a")
        await service(hass, "switch", "turn_off", "switch.valve_xd_program_a")
    mode.assert_awaited_once_with(False)
    assert [c.args for c in enable.await_args_list] == [(1, True), (1, False)]


async def test_numbers_and_selects(hass: HomeAssistant, entry: Any) -> None:
    g2, mesh = coord(entry, "g2"), coord(entry, "mesh")
    await service(hass, "number", "set_value", "number.valve_g2_watering_duration", value=25)
    assert g2.preferred_duration_sec == 1500
    await service(hass, "number", "set_value", "number.valve_mesh_flow_calibration", value=200)
    assert mesh.device.flow_counts_per_litre == 200

    with patch(f"{PB}.set_rain_delay", AsyncMock(return_value=True)) as delay:
        await service(hass, "number", "set_value", "number.valve_g2_rain_delay", value=2)
        await service(hass, "select", "select_option", "select.valve_g2_rain_delay_preset",
                      option="1 day")
    assert [c.args for c in delay.await_args_list] == [(120,), (1440,)]

    with patch(f"{HT25}.set_manual_preset_runtime", AsyncMock(return_value=True)) as preset:
        await service(hass, "number", "set_value", "number.valve_mesh_button_run_time", value=3)
    preset.assert_awaited_once_with(180)

    await service(hass, "select", "select_option", "select.valve_g2_battery_chemistry",
                  option="Ni-MH rechargeable")
    assert g2.device.battery_chemistry == "nimh"

    g2.device.state.rain_delay_minutes = 90
    g2.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get("number.valve_g2_rain_delay").state == "1.5"
    # No preset matches 90 minutes: nothing selected rather than a wrong label.
    assert hass.states.get("select.valve_g2_rain_delay_preset").state == "unknown"


def _number(value: float) -> dict[str, Any]:
    """RestoreNumber's extra data; every field is required to restore."""
    return {
        "native_value": value, "native_min_value": 0, "native_max_value": 10000,
        "native_step": 1, "native_unit_of_measurement": None,
    }


async def test_restored_settings(hass: HomeAssistant) -> None:
    # One call: each mock_restore_cache* replaces the whole cache.
    mock_restore_cache_with_extra_data(hass, [
        (State("switch.valve_mesh_flow_measurement", "on"), {}),
        (State("select.valve_mesh_battery_chemistry", "Lithium (primary)"), {}),
        (
            State("number.valve_mesh_watering_duration", "15"),
            _number(15),
        ),
        (
            State("number.valve_mesh_flow_calibration", "90"),
            _number(90),
        ),
    ])
    e = make_entry([MESH])
    await setup(hass, e)
    mesh = coord(e, "mesh")
    assert mesh.device.flow_gen1_enabled is True
    assert mesh.device.battery_chemistry == "lithium_primary"
    assert mesh.preferred_duration_sec == 900
    assert mesh.device.flow_counts_per_litre == 90
