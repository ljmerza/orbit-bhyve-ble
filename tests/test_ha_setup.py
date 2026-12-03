"""Entry setup, unload and the device list changing under a loaded entry.

Runs a real Home Assistant (pytest-homeassistant-custom-component) with BLE
polls stubbed out by the `ha_ready` fixture in conftest.py.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.helpers import issue_registry as ir  # noqa: E402
from homeassistant.setup import async_setup_component  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.orbit_bhyve.const import (  # noqa: E402
    CONF_DEFAULT_DURATION,
    CONF_DEVICES,
    CONF_KNOWN_CLOUD_IDS,
    CONF_POLL_IDLE,
    DOMAIN,
)

from ha_common import G2, MESH, XD, make_entry, record, setup  # noqa: E402

pytestmark = pytest.mark.usefixtures("ha_ready")


def device_ids(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    reg = dr.async_get(hass)
    return {
        next(i[1] for i in d.identifiers if i[0] == DOMAIN)
        for d in dr.async_entries_for_config_entry(reg, entry.entry_id)
    }


async def test_setup_creates_devices_and_named_entities(hass: HomeAssistant) -> None:
    entry = make_entry([G2, MESH, XD])
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert device_ids(hass, entry) == {"g2", "mesh", "xd"}

    # Entity ids come from the translated names, identical to the old
    # hard-coded ones, so existing installs see no rename.
    for entity_id in (
        "valve.valve_g2_zone",
        "valve.valve_xd_zone_3",
        "sensor.valve_g2_battery",
        "binary_sensor.valve_g2_watering",
        "switch.valve_xd_program_a",
        "button.valve_xd_run_program_b",
        "number.valve_mesh_button_run_time",
        "select.valve_g2_rain_delay_preset",
    ):
        assert hass.states.get(entity_id) is not None, entity_id
    assert hass.states.get("valve.valve_xd_zone_3").attributes["friendly_name"] == (
        "Valve xd Zone 3"
    )
    assert hass.states.get("sensor.valve_xd_program_a").state == "empty"


async def test_unique_ids_unchanged(hass: HomeAssistant) -> None:
    await setup(hass, make_entry([G2, XD]))
    ids = {e.unique_id for e in er.async_get(hass).entities.values()}
    assert {
        "orbit_bhyve_446755000001_zone",
        "orbit_bhyve_446755000003_zone_4",
        "orbit_bhyve_446755000001_battery",
        "orbit_bhyve_446755000001_duration",
        "orbit_bhyve_446755000003_program_b_enable",
        "orbit_bhyve_446755000003_run_program_c",
        "orbit_bhyve_446755000001_connected",
    } <= ids


async def test_unload(hass: HomeAssistant) -> None:
    entry = make_entry([G2])
    await setup(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    # Actions stay registered: they live in async_setup, not the entry.
    assert hass.services.has_service(DOMAIN, "stop_all")


async def test_no_devices_is_a_setup_error(hass: HomeAssistant) -> None:
    entry = make_entry([])
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR


async def test_no_bluetooth_scanner_retries(hass: HomeAssistant) -> None:
    entry = make_entry([G2])
    with patch(
        "homeassistant.components.bluetooth.async_scanner_count", return_value=0
    ):
        await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_new_device_added_without_reload(hass: HomeAssistant) -> None:
    entry = make_entry([G2])
    await setup(hass, entry)
    runtime = entry.runtime_data
    g2_coord = runtime.coordinators["g2"]

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICES: [G2, XD]}
        )
        await hass.async_block_till_done()
    reload.assert_not_called()
    # Same runtime and coordinator: nothing was rebuilt.
    assert entry.runtime_data is runtime
    assert runtime.coordinators["g2"] is g2_coord
    assert device_ids(hass, entry) == {"g2", "xd"}
    assert hass.states.get("valve.valve_xd_zone_2") is not None


async def test_added_device_coordinator_shuts_down_on_unload(
    hass: HomeAssistant,
) -> None:
    entry = make_entry([G2])
    await setup(hass, entry)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_DEVICES: [G2, XD]}
    )
    await hass.async_block_till_done()
    g2_coord = entry.runtime_data.coordinators["g2"]
    xd_coord = entry.runtime_data.coordinators["xd"]
    # Built by the update listener, outside setup, and still tied to the entry.
    assert xd_coord.config_entry is entry

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert xd_coord._shutdown_requested
    assert g2_coord._shutdown_requested


async def test_removed_device_torn_down_without_reload(hass: HomeAssistant) -> None:
    entry = make_entry([G2, XD])
    await setup(hass, entry)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICES: [G2]}
        )
        await hass.async_block_till_done()
    reload.assert_not_called()
    assert set(entry.runtime_data.coordinators) == {"g2"}
    assert device_ids(hass, entry) == {"g2"}
    assert hass.states.get("valve.valve_xd_zone_2") is None


async def test_changed_record_reloads(hass: HomeAssistant) -> None:
    entry = make_entry([G2])
    await setup(hass, entry)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        # Battery fields are volatile: no reload for those.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICES: [{**G2, "battery_pct": 5}]}
        )
        await hass.async_block_till_done()
        reload.assert_not_called()
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICES: [{**G2, "network_key": "ff" * 16}]}
        )
        await hass.async_block_till_done()
    reload.assert_called_once_with(entry.entry_id)


async def test_options_applied_in_place(hass: HomeAssistant) -> None:
    entry = make_entry([G2, MESH])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["g2"]
    hass.config_entries.async_update_entry(entry, options={CONF_POLL_IDLE: 1234})
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinators["g2"] is coord
    assert coord.poll_idle == 1234
    assert coord.update_interval.total_seconds() == 1234


async def test_default_duration_seeds_only_timers_added_after(hass: HomeAssistant) -> None:
    entry = make_entry([G2], **{CONF_KNOWN_CLOUD_IDS: ["g2"]})
    await setup(hass, entry)
    assert hass.states.get("number.valve_g2_watering_duration").state == "10.0"
    hass.config_entries.async_update_entry(entry, options={CONF_DEFAULT_DURATION: 300})
    await hass.async_block_till_done()
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_DEVICES: [G2, XD], CONF_KNOWN_CLOUD_IDS: ["g2", "xd"]}
    )
    await hass.async_block_till_done()
    # The timer already set up keeps its number, the new one starts at 5 min.
    assert hass.states.get("number.valve_g2_watering_duration").state == "10.0"
    assert hass.states.get("number.valve_xd_watering_duration").state == "5.0"
    assert entry.runtime_data.coordinators["g2"].preferred_duration_sec == 600
    assert entry.runtime_data.coordinators["xd"].preferred_duration_sec == 300


async def test_delete_device_from_device_page(hass: HomeAssistant) -> None:
    entry = make_entry([G2, XD], **{CONF_KNOWN_CLOUD_IDS: ["g2", "xd"]})
    await setup(hass, entry)
    assert await async_setup_component(hass, "config", {})
    devices = {
        next(i[1] for i in d.identifiers if i[0] == DOMAIN): d
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    }
    xd, g2 = devices["xd"], devices["g2"]

    from custom_components.orbit_bhyve import async_remove_config_entry_device

    assert await async_remove_config_entry_device(hass, entry, xd)
    await hass.async_block_till_done()
    assert [r["cloud_id"] for r in entry.data[CONF_DEVICES]] == ["g2"]
    assert "xd" in entry.data[CONF_KNOWN_CLOUD_IDS]
    assert set(entry.runtime_data.coordinators) == {"g2"}
    # The last device can't go this way; delete the entry instead.
    assert not await async_remove_config_entry_device(hass, entry, g2)
    # A device that's already gone from the entry can always be deleted.
    assert await async_remove_config_entry_device(hass, entry, xd)


async def test_unconfigured_registry_device_purged_on_setup(hass: HomeAssistant) -> None:
    entry = make_entry([G2])
    entry.add_to_hass(hass)
    reg = dr.async_get(hass)
    reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, "gone")})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert device_ids(hass, entry) == {"g2"}


async def test_repair_issues_follow_the_device_list(hass: HomeAssistant) -> None:
    unsupported = record("odd", "44:67:55:00:00:09", hardware="ZZ99-0001")
    keyless = record("nokey", "44:67:55:00:00:0A", network_key="")
    bridge = record("hub", "44:67:55:00:00:0B", hardware="BH1-0001", type="bridge")
    entry = make_entry([G2, unsupported, keyless, bridge])
    await setup(hass, entry)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, "unsupported_model_odd") is not None
    assert issues.async_get_issue(DOMAIN, "missing_network_key_nokey") is not None
    assert issues.async_get_issue(DOMAIN, "unsupported_model_hub") is None

    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_DEVICES: [G2]})
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, "unsupported_model_odd") is None
    assert issues.async_get_issue(DOMAIN, "missing_network_key_nokey") is None


async def test_removing_entry_clears_issues(hass: HomeAssistant) -> None:
    unsupported = record("odd", "44:67:55:00:00:09", hardware="ZZ99-0001")
    entry = make_entry([G2, unsupported])
    await setup(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, "unsupported_model_odd") is not None
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, "unsupported_model_odd") is None


async def test_bootloader_issue_raised_and_cleared(hass: HomeAssistant) -> None:
    entry = make_entry([MESH])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["mesh"]
    issues = ir.async_get(hass)

    coord.device.connection.in_bootloader = True
    await coord.async_refresh()
    issue = issues.async_get_issue(DOMAIN, "bootloader_mesh")
    assert issue is not None and issue.translation_placeholders["mac"] == MESH["mac"]
    # The mesh Problem sensor stays available to report it.
    assert hass.states.get("binary_sensor.valve_mesh_problem").state == "on"

    coord.device.connection.in_bootloader = False
    await coord.async_refresh()
    assert issues.async_get_issue(DOMAIN, "bootloader_mesh") is None


async def test_unreachable_device_entities_go_unavailable(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    entry = make_entry([G2])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["g2"]

    coord.device.state.consecutive_timeouts = 3
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("valve.valve_g2_zone").state == "unavailable"
    # Device data follows too, battery included.
    assert hass.states.get("sensor.valve_g2_battery").state == "unavailable"
    assert hass.states.get("sensor.valve_g2_firmware_version").state == "unavailable"
    # HA-side settings and the reachability diagnostics stay readable.
    assert hass.states.get("binary_sensor.valve_g2_connected").state != "unavailable"
    assert hass.states.get("number.valve_g2_watering_duration").state != "unavailable"
    assert hass.states.get("button.valve_g2_sync").state != "unavailable"
    assert caplog.text.count("is unavailable: 3 tries in a row failed") == 1
    await coord.async_refresh()
    assert caplog.text.count("is unavailable") == 1

    coord.device.state.consecutive_timeouts = 0
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("valve.valve_g2_zone").state != "unavailable"
    assert hass.states.get("sensor.valve_g2_battery").state != "unavailable"
    assert caplog.text.count("is available again") == 1

async def test_poll_failure_marks_update_failed(hass: HomeAssistant) -> None:
    entry = make_entry([G2])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["g2"]
    with patch.object(type(coord.device), "refresh_state", side_effect=OSError("boom")):
        await coord.async_refresh()
    assert coord.last_update_success is False
    assert hass.states.get("valve.valve_g2_zone").state == "unavailable"


async def test_poll_closes_an_expired_run_and_rain_delay(hass: HomeAssistant) -> None:
    from datetime import UTC, datetime, timedelta

    entry = make_entry([G2])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["g2"]
    state = coord.device.state
    now = datetime.now(UTC)

    # Mid-run: seconds_remaining follows the wall clock, and the cadence
    # shortens to land the next poll on the expected end.
    state.is_watering, state.active_zone = True, 1
    state.expected_off_at = now + timedelta(seconds=10)
    await coord.async_refresh()
    assert 0 < state.seconds_remaining <= 10
    assert coord.update_interval < timedelta(seconds=coord.poll_watering)

    with patch.object(type(coord.device), "on_watering_finished") as finished:
        state.expected_off_at = now - timedelta(minutes=5)
        state.rain_delay_minutes = 60
        state.rain_delay_ends = now - timedelta(seconds=1)
        await coord.async_refresh()
    finished.assert_called_once()
    assert state.is_watering is False and state.expected_off_at is None
    assert state.rain_delay_minutes == 0 and state.rain_delay_ends is None
    assert coord.update_interval == timedelta(seconds=coord.poll_idle)


async def test_device_notification_triggers_a_poll(hass: HomeAssistant) -> None:
    entry = make_entry([G2])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["g2"]
    with patch.object(coord, "async_request_refresh") as refresh:
        coord._handle_device_state_change()
        await hass.async_block_till_done()
    refresh.assert_called_once()
