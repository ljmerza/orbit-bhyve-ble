"""Entity availability: first contact, failed reaches and Bluetooth presence.

test-before-setup: setup doesn't wait on a deep-sleeping timer, so its state
entities stay unavailable until it has been reached once. entity-unavailable:
they go unavailable again after 3 failed reaches in a row, or once Home
Assistant's Bluetooth stack stops hearing the timer (core's passive Bluetooth
coordinators work the same way), and come back on the next contact.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest

pytest.importorskip("homeassistant")

from custom_components.orbit_bhyve import coordinator as coord_mod
from custom_components.orbit_bhyve.devices.ht25 import BHyveHT25Device
from custom_components.orbit_bhyve.devices.protobuf import (
    BHyveProtobufDevice,
)
from ha_common import (
    G2,
    MESH,
    async_fire_time_changed,
    make_entry,
    mock_restore_cache_with_extra_data,
    setup,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

pytestmark = pytest.mark.usefixtures("ha_ready")


async def _silent_poll(self: Any) -> Any:
    """A poll that doesn't reach the timer (out of range, asleep)."""
    self._mark_unreachable()
    return self.state


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


class _Bluetooth:
    """Captures the advertisement and unavailable callbacks per address."""

    def __init__(self) -> None:
        self.seen: dict[str, Any] = {}
        self.gone: dict[str, Any] = {}
        self.unsubscribed = 0

    def register(self, hass: Any, cb: Any, matcher: Any, mode: Any) -> Any:
        self.seen[matcher["address"]] = cb
        # Like Home Assistant, replay the last advertisement it already has.
        cb(None, None)
        return self._unsub

    def track(self, hass: Any, cb: Any, address: str, connectable: bool) -> Any:
        self.gone[address] = cb
        return self._unsub

    def _unsub(self) -> None:
        self.unsubscribed += 1


@pytest.fixture
def bluetooth() -> Any:
    bt = _Bluetooth()
    with (
        patch(
            "homeassistant.components.bluetooth.async_register_callback", bt.register
        ),
        patch(
            "homeassistant.components.bluetooth.async_track_unavailable", bt.track
        ),
    ):
        yield bt


async def test_unavailable_until_first_reach(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    # A battery reading restored from before the restart isn't the device's
    # current state either.
    mock_restore_cache_with_extra_data(
        hass,
        [(
            State("sensor.valve_g2_battery", "77"),
            {"native_value": 77, "native_unit_of_measurement": "%"},
        )],
    )
    entry = make_entry([G2, MESH])
    with (
        patch.object(BHyveProtobufDevice, "refresh_state", _silent_poll),
        patch.object(BHyveHT25Device, "refresh_state", _silent_poll),
    ):
        await setup(hass, entry)
    for entity_id in (
        "valve.valve_g2_zone",
        "binary_sensor.valve_g2_watering",
        "sensor.valve_g2_battery",
        "valve.valve_mesh_zone",
        "binary_sensor.valve_mesh_problem",
    ):
        assert _state(hass, entity_id) == "unavailable", entity_id
    # HA-side settings, Sync and the reachability diagnostics still work.
    assert _state(hass, "number.valve_g2_watering_duration") != "unavailable"
    assert _state(hass, "button.valve_g2_sync") != "unavailable"
    assert _state(hass, "binary_sensor.valve_g2_connected") == "off"
    assert "Valve g2 (44:67:55:00:00:01) is unavailable: it hasn't answered" in caplog.text

    # The next poll reaches it (the ha_ready poll marks a first reach).
    coord = entry.runtime_data.coordinators["g2"]
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, "valve.valve_g2_zone") == "closed"
    assert _state(hass, "sensor.valve_g2_battery") == "77"
    assert "Valve g2 (44:67:55:00:00:01) is available again" in caplog.text


async def test_a_stuck_timer_reports_its_problem_before_any_reach(
    hass: HomeAssistant,
) -> None:
    entry = make_entry([MESH])
    with patch.object(BHyveHT25Device, "refresh_state", _silent_poll):
        await setup(hass, entry)
    coord = entry.runtime_data.coordinators["mesh"]
    assert coord.device.connection is not None
    coord.device.connection.in_bootloader = True
    coord.async_update_listeners()
    assert _state(hass, "binary_sensor.valve_mesh_problem") == "on"
    assert _state(hass, "valve.valve_mesh_zone") == "unavailable"
    # A failed update still takes it down with everything else.
    coord.last_update_success = False
    coord.async_update_listeners()
    assert _state(hass, "binary_sensor.valve_mesh_problem") == "unavailable"


async def test_reached_counts_as_heard(hass: HomeAssistant, bluetooth: Any) -> None:
    """A reach proves the timer is there even if no advertisement came through."""
    entry = make_entry([G2])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["g2"]
    bluetooth.gone[G2["mac"]](None)
    assert _state(hass, "valve.valve_g2_zone") == "unavailable"
    coord.device._mark_reached()
    await coord.async_refresh()
    assert coord.advertising is True
    assert _state(hass, "valve.valve_g2_zone") == "closed"


async def test_follows_bluetooth_presence(
    hass: HomeAssistant, bluetooth: Any, caplog: pytest.LogCaptureFixture
) -> None:
    entry = make_entry([G2])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["g2"]
    mac = G2["mac"]
    assert mac in bluetooth.seen and mac in bluetooth.gone
    assert coord.advertising is True
    assert _state(hass, "valve.valve_g2_zone") == "closed"
    # Heard before the first poll: nothing logged at startup.
    assert "is unavailable" not in caplog.text

    # The Bluetooth stack gave up on its advertisements: dead batteries, out
    # of range. Logged once.
    bluetooth.gone[mac](None)
    await hass.async_block_till_done()
    assert _state(hass, "valve.valve_g2_zone") == "unavailable"
    assert _state(hass, "sensor.valve_g2_battery") == "unavailable"
    assert _state(hass, "button.valve_g2_sync") != "unavailable"
    bluetooth.gone[mac](None)
    assert caplog.text.count("is unavailable: Home Assistant's Bluetooth no longer") == 1

    # Heard again: available on the next advertisement, logged once.
    bluetooth.seen[mac](None, None)
    bluetooth.seen[mac](None, None)
    await hass.async_block_till_done()
    assert _state(hass, "valve.valve_g2_zone") == "closed"
    assert caplog.text.count("is available again") == 1

    # Unload drops both subscriptions.
    await hass.config_entries.async_unload(entry.entry_id)
    assert bluetooth.unsubscribed == 2


class _Linked:
    is_connected = True


async def test_a_held_link_keeps_it_available(
    hass: HomeAssistant, bluetooth: Any
) -> None:
    """A connected timer stops advertising, so the stack drops it mid-session.

    A gen1 watering run holds the link open for the whole run to stream flow
    samples; a few minutes in, Home Assistant's Bluetooth no longer has a
    recent advertisement and reports the timer gone. The live link proves it
    isn't.
    """
    entry = make_entry([MESH])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["mesh"]
    connection = coord.device.connection
    assert connection is not None
    mac = MESH["mac"]
    assert _state(hass, "valve.valve_mesh_zone") == "closed"

    connection._client = _Linked()  # type: ignore[assignment]
    bluetooth.gone[mac](None)
    await hass.async_block_till_done()
    assert coord.advertising is True
    assert _state(hass, "valve.valve_mesh_zone") == "closed"

    # The run ends and the timer advertises again. The stack only reports a
    # timer gone once per disappearance, so it's tracking it afresh: a later
    # report with no link up counts.
    connection._client = None
    bluetooth.seen[mac](None, None)
    await hass.async_block_till_done()
    assert _state(hass, "valve.valve_mesh_zone") == "closed"
    bluetooth.gone[mac](None)
    await hass.async_block_till_done()
    assert _state(hass, "valve.valve_mesh_zone") == "unavailable"


async def test_a_timer_lost_during_a_held_link_goes_unavailable(
    hass: HomeAssistant, bluetooth: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The report ignored while linked is the only one the stack sends.

    If the timer really is gone (batteries died mid-run), no advertisement
    follows the link dropping, so the coordinator has to look again itself.
    It gives the timer a full grace period after the drop, even with polling
    disabled.
    """
    entry = make_entry([MESH])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["mesh"]
    connection = coord.device.connection
    assert connection is not None
    mac = MESH["mac"]
    grace = timedelta(seconds=coord_mod.LINK_DROP_GRACE_SEC)
    now = dt_util.utcnow()

    async def _tick() -> None:
        nonlocal now
        now += grace
        async_fire_time_changed(hass, now)
        await hass.async_block_till_done()

    connection._client = _Linked()  # type: ignore[assignment]
    bluetooth.gone[mac](None)
    await hass.async_block_till_done()

    # Still linked: still available, however long the run.
    await _tick()
    await _tick()
    assert _state(hass, "valve.valve_mesh_zone") == "closed"

    # The link drops. The first look gives it the grace period to advertise.
    connection._client = None
    await _tick()
    assert _state(hass, "valve.valve_mesh_zone") == "closed"
    await _tick()
    assert _state(hass, "valve.valve_mesh_zone") == "unavailable"
    assert "is unavailable: Home Assistant's Bluetooth no longer hears it" in caplog.text

    # Heard again: back, and nothing left scheduled.
    bluetooth.seen[mac](None, None)
    await hass.async_block_till_done()
    assert _state(hass, "valve.valve_mesh_zone") == "closed"
    assert coord._unsub_recheck is None


async def test_an_advertisement_after_the_link_drops_cancels_the_recheck(
    hass: HomeAssistant, bluetooth: Any
) -> None:
    entry = make_entry([MESH])
    await setup(hass, entry)
    coord = entry.runtime_data.coordinators["mesh"]
    connection = coord.device.connection
    assert connection is not None
    mac = MESH["mac"]

    connection._client = _Linked()  # type: ignore[assignment]
    bluetooth.gone[mac](None)
    await hass.async_block_till_done()
    assert coord._unsub_recheck is not None
    connection._client = None
    bluetooth.seen[mac](None, None)
    assert coord._unsub_recheck is None

    async_fire_time_changed(
        hass, dt_util.utcnow() + 3 * timedelta(seconds=coord_mod.LINK_DROP_GRACE_SEC)
    )
    await hass.async_block_till_done()
    assert _state(hass, "valve.valve_mesh_zone") == "closed"


async def test_advertisement_retries_a_failed_first_poll(
    hass: HomeAssistant, bluetooth: Any
) -> None:
    entry = make_entry([G2])
    with patch.object(BHyveProtobufDevice, "refresh_state", _silent_poll):
        await setup(hass, entry)
        coord = entry.runtime_data.coordinators["g2"]
        assert coord._failed_first_attempts == 1
        mac = G2["mac"]

        now = coord._last_attempt
        with patch.object(coord_mod.time, "monotonic", return_value=now + 30):
            bluetooth.seen[mac](None, None)  # too soon after the failed poll
            await hass.async_block_till_done()
        assert coord._failed_first_attempts == 1

        with patch.object(coord_mod.time, "monotonic", return_value=now + 61):
            bluetooth.seen[mac](None, None)
            await hass.async_block_till_done()
        assert coord._failed_first_attempts == 2

        # Backs off: twice as long after the second failure.
        now = coord._last_attempt
        with patch.object(coord_mod.time, "monotonic", return_value=now + 100):
            bluetooth.seen[mac](None, None)
            await hass.async_block_till_done()
        assert coord._failed_first_attempts == 2

    # Now it answers.
    with patch.object(coord_mod.time, "monotonic", return_value=now + 121):
        bluetooth.seen[mac](None, None)
        await hass.async_block_till_done()
    assert _state(hass, "valve.valve_g2_zone") == "closed"

    # Reached once: advertisements don't trigger polls any more.
    with patch.object(coord, "async_request_refresh") as refresh:
        bluetooth.seen[mac](None, None)
    refresh.assert_not_called()


async def test_first_poll_error_counts_as_a_failed_first_reach(
    hass: HomeAssistant,
) -> None:
    entry = make_entry([G2])
    with patch.object(
        BHyveProtobufDevice, "refresh_state", side_effect=OSError("adapter gone")
    ):
        await setup(hass, entry)
    coord = entry.runtime_data.coordinators["g2"]
    assert coord._failed_first_attempts == 1
    assert _state(hass, "valve.valve_g2_zone") == "unavailable"


async def test_device_without_a_mac_is_not_tracked(hass: HomeAssistant) -> None:
    from custom_components.orbit_bhyve.coordinator import BHyveDeviceCoordinator

    entry = make_entry([G2])
    await setup(hass, entry)
    coord: BHyveDeviceCoordinator = entry.runtime_data.coordinators["g2"]
    # Already tracking: a second start is a no-op.
    before = list(coord._unsub_presence)
    coord.async_start_presence_tracking()
    assert coord._unsub_presence == before

    coord._async_stop_presence_tracking()
    coord.device.mac = ""
    coord.async_start_presence_tracking()
    assert coord._unsub_presence == []
