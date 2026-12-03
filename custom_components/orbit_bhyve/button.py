"""Button platform — per-device sync button.

One ButtonEntity per non-hub device. Pressing it forces a fresh BLE
connect + 7-step init, then requests a coordinator refresh — which for
protobuf devices issues a solicited #15 status read (real run-state,
battery, rain-delay, seconds-remaining), the reliable way to pull live
state on demand (e.g. to see a program run the poll hasn't caught yet).
Mesh devices fall back to the connect-time push (battery).

Equivalent to a manual, on-demand version of the periodic status poll,
attached to the device card so a non-technical user can refresh without
going through Developer Tools.
"""
from __future__ import annotations

import logging
from typing import cast

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import BHyveConfigEntry, BHyveDeviceCoordinator
from .devices import BHyveHubDevice
from .devices.base import PROGRAM_SLOTS, UI_SLOTS
from .devices.protobuf import BHyveProtobufDevice
from .entity import BHyveEntity
from .firmware import recovery_supported
from .recovery import async_start_recovery

_LOGGER = logging.getLogger(__name__)

# Every device keeps its own BLE session lock, so HA needn't serialize calls.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BHyveConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    @callback
    def _add(coordinators: list[BHyveDeviceCoordinator]) -> None:
        entities: list[ButtonEntity] = []
        for coord in coordinators:
            if isinstance(coord.device, BHyveHubDevice):
                continue
            if coord.device.connection is None:
                continue
            entities.append(BHyveSyncButton(coord))
            # On-demand flow spot-check for models with a flow sensor (Gen2, not
            # XD): sample flow NOW (automation hook, or a leak check while idle)
            # rather than waiting for the watering poll's passive update.
            if getattr(coord.device, "has_flow", False):
                entities.append(BHyveCheckFlowButton(coord))
            # LED-locate is a protobuf-family capability (#47). It's a no-op on
            # the XD but harmless, so expose it on the whole family for a
            # consistent card.
            if isinstance(coord.device, BHyveProtobufDevice):
                entities.append(BHyveIdentifyButton(coord))
                # Run a stored program now, one button per app-visible slot;
                # each is only available while its slot holds a program (like
                # the Program A-D switches).
                for letter in UI_SLOTS:
                    entities.append(BHyveRunProgramButton(coord, letter))
                # Skip only means something with a next zone to move to.
                if coord.device.stations > 1:
                    entities.append(BHyveSkipZoneButton(coord))
            # Bootloader recovery is only verified on HT25-0000 (see firmware.py).
            if recovery_supported(coord.device.hardware):
                entities.append(BHyveRecoverFirmwareButton(coord, entry))
        async_add_entities(entities)

    entry.runtime_data.async_add_platform(_add)


class BHyveSyncButton(BHyveEntity, ButtonEntity):
    _attr_translation_key = "sync"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # The way to reach a timer that stopped answering, so never unavailable.
    _tracks_reachability = False

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "sync")

    async def async_press(self) -> None:
        device = self.coordinator.device
        if device.connection is None:
            return
        _LOGGER.info("%s: sync requested via button", device.mac)
        # Force any device-class-specific on-demand refresh first (mesh forces a
        # BLE connect so the connect-time init pulls fresh battery/state; protobuf
        # is a no-op here since its refresh_state connects for a #15 read below).
        await self._ble_action("sync", device.async_manual_sync())
        await self.coordinator.async_request_refresh()


def _protobuf(coordinator: BHyveDeviceCoordinator) -> BHyveProtobufDevice:
    """The device of a button that's only set up for the protobuf family."""
    return cast(BHyveProtobufDevice, coordinator.device)


class BHyveCheckFlowButton(BHyveEntity, ButtonEntity):
    """On-demand flow spot-check (Gen2). Samples the flow sensor now and updates
    the Flow rate gauge — for automations ('is water actually moving?') and for a
    leak check while idle (nonzero flow with the valve closed = a stuck valve)."""

    _attr_translation_key = "check_flow"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "check_flow")

    async def async_press(self) -> None:
        device = _protobuf(self.coordinator)
        if device.connection is None:
            return
        _LOGGER.info("%s: flow check requested via button", device.mac)
        await self._ble_action("check flow", device.read_flow())
        # Push the freshly-sampled flow_gpm to entities without a full #15 poll.
        self.coordinator.async_set_updated_data(device.state)


class BHyveIdentifyButton(BHyveEntity, ButtonEntity):
    """Flash the device's LED to physically locate it (#47 identifyDevice).

    Gen2 (HT25G2) flashes red for a few seconds; a no-op on the XD (HT34A), which
    ignores #47 — harmless, so the button exists across the protobuf family for a
    uniform device card."""

    _attr_translation_key = "identify"
    _attr_device_class = ButtonDeviceClass.IDENTIFY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "identify")

    async def async_press(self) -> None:
        device = _protobuf(self.coordinator)
        if device.connection is None:
            return
        _LOGGER.info("%s: identify requested via button", device.mac)
        await self._ble_action("identify", device.identify())


class BHyveRecoverFirmwareButton(BHyveEntity, ButtonEntity):
    """Re-send the official firmware to a timer stuck in its bootloader.

    Runs in the background with progress in a persistent notification. Refuses
    any timer that isn't in its bootloader, so pressing it on a working one only
    costs a connect. See recovery.py and docs/firmware-recovery.md."""

    _attr_translation_key = "recover_firmware"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # A timer stuck in its bootloader never answers a poll; that's when this
    # button is needed.
    _tracks_reachability = False

    def __init__(self, coordinator: BHyveDeviceCoordinator, entry: BHyveConfigEntry) -> None:
        super().__init__(coordinator, "recover_firmware")
        self._entry = entry

    async def async_press(self) -> None:
        _LOGGER.info("%s: firmware recovery requested via button", self.coordinator.device.mac)
        async_start_recovery(self.hass, self._entry, self.coordinator)


class BHyveRunProgramButton(BHyveEntity, ButtonEntity):
    """Run one stored program (A-D) now: #14 manualMode with the program's
    activeProgramFlags bit, the app's "water program". Available only while the
    slot holds a program, which the idle-poll #10 sync read reports. The write
    is not hardware-verified (see protobuf._build_run_program_pb)."""

    _attr_translation_key = "run_program"

    def __init__(self, coordinator: BHyveDeviceCoordinator, letter: str) -> None:
        super().__init__(coordinator, f"run_program_{letter.lower()}")
        self._letter = letter
        self._slot = PROGRAM_SLOTS[letter]
        self._attr_translation_placeholders = {"letter": letter}

    @property
    def available(self) -> bool:
        summary = self._state.programs.get(self._slot)
        return super().available and summary is not None and not summary.empty

    async def async_press(self) -> None:
        _LOGGER.info("%s: run program %s requested via button", self.coordinator.device.mac, self._letter)
        ok = await self._ble_action(
            f"Run program {self._letter}", _protobuf(self.coordinator).run_program(self._slot)
        )
        await self.coordinator.async_confirm_write(ok, f"Run program {self._letter}")


class BHyveSkipZoneButton(BHyveEntity, ButtonEntity):
    """Skip the zone that is watering now and move on to the next (#21
    skipCurrentStation, the app's watering-screen skip). Multi-station units
    only; available while watering. The write is not hardware-verified."""

    _attr_translation_key = "skip_zone"

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "skip_zone")

    @property
    def available(self) -> bool:
        return super().available and bool(self._state.is_watering)

    async def async_press(self) -> None:
        _LOGGER.info("%s: skip zone requested via button", self.coordinator.device.mac)
        ok = await self._ble_action(
            "skip zone", _protobuf(self.coordinator).skip_current_station()
        )
        await self.coordinator.async_confirm_write(ok, "Skip zone")
