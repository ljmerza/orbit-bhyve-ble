"""orbit_bhyve.* actions through a real Home Assistant, device I/O patched."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from bleak.exc import BleakError  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402
from homeassistant.setup import async_setup_component  # noqa: E402

from custom_components.orbit_bhyve.const import DOMAIN  # noqa: E402
from custom_components.orbit_bhyve.devices.base import ProgramSummary  # noqa: E402
from custom_components.orbit_bhyve.devices.ht25 import BHyveHT25Device  # noqa: E402
from custom_components.orbit_bhyve.devices.protobuf import BHyveProtobufDevice  # noqa: E402

from ha_common import G2, MESH, XD, make_entry, record, setup  # noqa: E402

pytestmark = pytest.mark.usefixtures("ha_ready")

PB = "custom_components.orbit_bhyve.devices.protobuf.BHyveProtobufDevice"
SERVICES = "custom_components.orbit_bhyve.services"


@pytest.fixture
async def entry(hass: HomeAssistant) -> Any:
    keyless = record("nokey", "44:67:55:00:00:0A", network_key="")
    e = make_entry([G2, XD, MESH, keyless])
    await setup(hass, e)
    return e


def device_id(hass: HomeAssistant, entry: Any, cloud_id: str) -> str:
    for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if (DOMAIN, cloud_id) in d.identifiers:
            return d.id
    raise AssertionError(cloud_id)


async def call(hass: HomeAssistant, service: str, data: dict[str, Any], **kw: Any) -> Any:
    return await hass.services.async_call(DOMAIN, service, data, blocking=True, **kw)


async def test_actions_registered_without_an_entry(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, DOMAIN, {})
    for service in (
        "refresh_devices", "start_watering", "stop_all", "probe_magic", "probe_status",
        "probe_send", "set_program", "delete_program", "get_program", "recover_firmware",
    ):
        assert hass.services.has_service(DOMAIN, service), service
    with pytest.raises(ServiceValidationError) as exc:
        await call(hass, "probe_status", {"mac": "44:67:55:00:00:01"})
    assert exc.value.translation_key == "device_not_found"


# --- refresh / start / stop ----------------------------------------------------

async def test_refresh_devices(hass: HomeAssistant, entry: Any) -> None:
    with patch(f"{SERVICES}.async_refresh_entry", AsyncMock()) as refresh:
        await call(hass, "refresh_devices", {})
        await call(hass, "refresh_devices", {"config_entry_id": entry.entry_id})
    assert refresh.await_count == 2
    with pytest.raises(ServiceValidationError) as exc:
        await call(hass, "refresh_devices", {"config_entry_id": "nope"})
    assert exc.value.translation_placeholders == {"entry_ids": "nope"}


async def test_start_watering(hass: HomeAssistant, entry: Any) -> None:
    with patch(f"{PB}.start_watering", AsyncMock(return_value=True)) as start:
        await call(hass, "start_watering", {"entity_id": "valve.valve_xd_zone_2", "duration": 90})
    start.assert_awaited_once_with(2, 90)
    with pytest.raises(ServiceValidationError) as exc:
        await call(hass, "start_watering", {"entity_id": ["sensor.valve_g2_battery"]})
    assert exc.value.translation_key == "not_a_valve"


async def test_start_watering_without_duration_uses_the_number(
    hass: HomeAssistant, entry: Any
) -> None:
    # Each timer's Watering duration number starts at the option's 600 s.
    with patch(f"{PB}.start_watering", AsyncMock(return_value=True)) as start:
        await call(hass, "start_watering", {"entity_id": "valve.valve_g2_zone"})
    start.assert_awaited_once_with(1, 600)
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.valve_g2_watering_duration", "value": 25}, blocking=True,
    )
    with patch(f"{PB}.start_watering", AsyncMock(return_value=True)) as start:
        await call(hass, "start_watering", {"entity_id": "valve.valve_g2_zone"})
    start.assert_awaited_once_with(1, 1500)


async def test_stop_all_tries_every_device(hass: HomeAssistant, entry: Any) -> None:
    with (
        patch(f"{PB}.stop_watering", AsyncMock(side_effect=[True, BleakError("gone")])) as pb,
        patch.object(BHyveHT25Device, "stop_watering", AsyncMock(return_value=False)) as mesh,
        pytest.raises(HomeAssistantError) as exc,
    ):
        await call(hass, "stop_all", {})
    assert pb.await_count == 2 and mesh.await_count == 1
    assert exc.value.translation_key == "stop_all_failed"
    assert exc.value.translation_placeholders == {"names": "Valve xd, Valve mesh"}

    with patch(f"{PB}.stop_watering", AsyncMock(return_value=True)), patch.object(
        BHyveHT25Device, "stop_watering", AsyncMock(return_value=True)
    ):
        await call(hass, "stop_all", {})


async def test_stop_all_survives_an_unexpected_error(
    hass: HomeAssistant, entry: Any
) -> None:
    # A non-BLE bug in one timer's stop path still lets the rest stop.
    with (
        patch(f"{PB}.stop_watering", AsyncMock(side_effect=[ValueError("bad frame"), True])) as pb,
        patch.object(BHyveHT25Device, "stop_watering", AsyncMock(return_value=True)) as mesh,
        pytest.raises(HomeAssistantError) as exc,
    ):
        await call(hass, "stop_all", {})
    assert pb.await_count == 2 and mesh.await_count == 1
    assert exc.value.translation_placeholders == {"names": "Valve g2"}


# --- debug probes -------------------------------------------------------------

async def test_probes(hass: HomeAssistant, entry: Any) -> None:
    conn = entry.runtime_data.coordinators["g2"].device.connection
    with (
        patch.object(conn, "disconnect", AsyncMock()) as disconnect,
        patch.object(conn, "ensure_connected", AsyncMock()) as connect,
        patch.object(conn, "send", AsyncMock(return_value=[b"\x01"])) as send,
    ):
        await call(hass, "probe_magic", {"mac": G2["mac"].lower(), "magic": 0x11})
        assert conn._frame_magic == conn._trailer_const == 0x11
        await call(hass, "probe_status", {"mac": G2["mac"]})
        connect.assert_awaited_once()
        await call(hass, "probe_send", {"mac": G2["mac"], "plaintext": "aa77", "magic": 16})
        assert conn._frame_magic == 0x10
        send.assert_awaited_once_with(b"\xaa\x77", drain_ms=2000)
        await call(hass, "probe_send", {"mac": G2["mac"], "plaintext": "aa77"})
        assert disconnect.await_count == 3
        with pytest.raises(ServiceValidationError) as exc:
            await call(hass, "probe_send", {"mac": G2["mac"], "plaintext": "zz"})
        assert exc.value.translation_key == "invalid_hex"

    with patch.object(conn, "disconnect", AsyncMock(side_effect=BleakError("x"))):
        with pytest.raises(HomeAssistantError) as exc:
            await call(hass, "probe_status", {"mac": G2["mac"]})
        assert exc.value.translation_key == "ble_action_failed"

    with pytest.raises(ServiceValidationError) as exc:
        await call(hass, "probe_status", {"mac": "44:67:55:00:00:0A"})
    assert exc.value.translation_key == "device_not_connectable"


# --- programs -----------------------------------------------------------------

PROGRAM = {
    "slot": "B",
    "day_mode": "weekdays",
    "weekdays": ["mon", "wed"],
    "start_times": ["06:30"],
    "zones": [{"zone": 2, "minutes": 10}],
    "name": "Beds",
}


async def test_set_program(hass: HomeAssistant, entry: Any) -> None:
    xd = device_id(hass, entry, "xd")
    with patch(f"{PB}.set_program", AsyncMock(return_value=True)) as setp:
        await call(hass, "set_program", {"device_id": xd, **PROGRAM})
    spec = setp.await_args.args[0]
    assert spec.slot == 2 and spec.weekday_mask == 0b1010
    assert spec.start_mins == (390,) and spec.zones == ((1, 600),)

    with (
        patch(f"{PB}.set_program", AsyncMock(return_value=False)),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await call(hass, "set_program", {"device_id": xd, **PROGRAM})
    assert exc.value.translation_placeholders == {"names": "Valve xd", "slot": "B"}


@pytest.mark.parametrize("override, key", [
    ({"weekdays": []}, "weekdays_required"),
    ({"day_mode": "interval"}, "interval_days_required"),
    ({"start_times": ["25:99"]}, "invalid_program"),
])
async def test_set_program_validation(
    hass: HomeAssistant, entry: Any, override: dict[str, Any], key: str
) -> None:
    xd = device_id(hass, entry, "xd")
    with pytest.raises(ServiceValidationError) as exc:
        await call(hass, "set_program", {"device_id": xd, **PROGRAM, **override})
    assert exc.value.translation_key == key


async def test_program_target_must_be_a_protobuf_device(
    hass: HomeAssistant, entry: Any
) -> None:
    mesh = device_id(hass, entry, "mesh")
    for target in (mesh, "not-a-device"):
        with pytest.raises(ServiceValidationError) as exc:
            await call(hass, "delete_program", {"device_id": target, "slot": "A"})
        assert exc.value.translation_key == "no_program_device"


async def test_delete_program(hass: HomeAssistant, entry: Any) -> None:
    targets = [device_id(hass, entry, "xd"), device_id(hass, entry, "g2")]
    with patch(f"{PB}.delete_program", AsyncMock(return_value=True)) as delete:
        await call(hass, "delete_program", {"device_id": targets, "slot": "C"})
    assert [c.args for c in delete.await_args_list] == [(3,), (3,)]


async def test_delete_program_unconfirmed_raises(hass: HomeAssistant, entry: Any) -> None:
    targets = [device_id(hass, entry, "xd"), device_id(hass, entry, "g2")]
    with (
        patch(f"{PB}.delete_program", AsyncMock(side_effect=[True, False])),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await call(hass, "delete_program", {"device_id": targets, "slot": "C"})
    assert exc.value.translation_key == "program_not_confirmed"
    assert exc.value.translation_placeholders is not None
    assert exc.value.translation_placeholders["slot"] == "C"


async def test_get_program(hass: HomeAssistant, entry: Any) -> None:
    xd = device_id(hass, entry, "xd")
    programs = {
        1: ProgramSummary(slot=1),
        2: ProgramSummary(
            slot=2, empty=False, enabled=True, name="Beds", day_mode="weekdays",
            weekday_mask=0b1010, start_mins=(390,), zones=((1, 600),), budget=100,
        ),
    }
    with patch(f"{PB}.get_programs", AsyncMock(return_value=programs)):
        everything = await call(hass, "get_program", {"device_id": xd}, return_response=True)
        only_b = await call(
            hass, "get_program", {"device_id": xd, "slot": "B"}, return_response=True
        )
        missing = await call(
            hass, "get_program", {"device_id": xd, "slot": "D"}, return_response=True
        )
    assert everything["devices"][XD["mac"]]["programs"][0] == {"slot": "A", "empty": True}
    assert only_b["devices"][XD["mac"]]["programs"] == [{
        "slot": "B", "empty": False, "enabled": True, "name": "Beds",
        "day_mode": "weekdays", "weekday_mask": 0b1010, "interval_days": None,
        "interval_anchor": None, "start_times": ["06:30"],
        "zones": [{"zone": 2, "minutes": 10.0}], "budget": 100,
    }]
    assert missing["devices"][XD["mac"]]["programs"] == []

    with (
        patch(f"{PB}.get_programs", AsyncMock(side_effect=TimeoutError())),
        pytest.raises(HomeAssistantError) as exc,
    ):
        await call(hass, "get_program", {"device_id": xd}, return_response=True)
    assert exc.value.translation_key == "program_read_failed"


# --- firmware recovery --------------------------------------------------------

async def test_recover_firmware(hass: HomeAssistant, entry: Any) -> None:
    with patch(f"{SERVICES}.async_start_recovery_by_address") as start:
        await call(hass, "recover_firmware", {"address": MESH["mac"]})
        await call(
            hass, "recover_firmware",
            {"address": MESH["mac"], "config_entry_id": entry.entry_id},
        )
    assert start.call_count == 2
    assert start.call_args.args[1] is entry
    with pytest.raises(ServiceValidationError) as exc:
        await call(hass, "recover_firmware", {"address": MESH["mac"], "config_entry_id": "x"})
    assert exc.value.translation_key == "no_firmware_account"


async def test_protobuf_class_is_what_programs_check() -> None:
    # Guard for the isinstance gate in _protobuf_coordinators_for_call.
    from custom_components.orbit_bhyve.devices import BHyveHT34ADevice

    assert issubclass(BHyveHT34ADevice, BHyveProtobufDevice)
