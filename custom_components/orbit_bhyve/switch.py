"""Switch platform — automatic watering + per-program enable (protobuf family).

Two switch types, both protobuf-family (HT34A / HT25G2) capabilities:

- **Automatic watering** — the device-global controller mode (#14 timerMode):
  on = autoMode (scheduled programs run), off = offMode (all automatic watering
  disabled). Reads the live #16.#2.#1 mode from the status poll.
- **Program A–D enable** — each stored program's enable bit in the #20
  activeProgramFlags bitmask. On/off drives set_program_enabled; the switch is
  only available once a program is stored in that slot (an empty slot has nothing
  to enable). Program state comes from the idle-poll #10 sync read.

One mesh-family switch alongside them:

- **Flow measurement** (HT25, config category) — per-device opt-in for Gen1
  flow measurement, default off. Pure HA-side config: it sends nothing to the
  device, it only decides whether the next run subscribes to flow samples.

Mesh HT25s also get **Automatic watering**, driven by the mesh device-control
set-run-mode message instead of #14.
"""
from __future__ import annotations

import logging
from typing import Any, cast

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .coordinator import BHyveConfigEntry, BHyveDeviceCoordinator
from .devices import BHyveHT25Device
from .devices.base import PROGRAM_SLOTS, UI_SLOTS, ProgramSummary
from .devices.protobuf import BHyveProtobufDevice
from .entity import BHyveEntity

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
        entities: list[SwitchEntity] = []
        for coord in coordinators:
            # Gen1 (HT25) flow measurement opt-in. Gated on the capability flag
            # rather than an isinstance check, and on a live connection — a
            # key-less record has no BLE session to measure over.
            if coord.device.has_flow_gen1 and coord.device.connection is not None:
                entities.append(BHyveGen1FlowSwitch(coord))
            # Mesh (HT25) automatic watering: device-control set-run-mode over
            # the d7-47 mesh messages. Programs aren't exposed for mesh timers.
            if isinstance(coord.device, BHyveHT25Device) and coord.device.connection is not None:
                entities.append(BHyveAutomaticWateringSwitch(coord))
            if not isinstance(coord.device, BHyveProtobufDevice):
                continue
            entities.append(BHyveAutomaticWateringSwitch(coord))
            for letter in UI_SLOTS:
                entities.append(BHyveProgramEnableSwitch(coord, letter))
        async_add_entities(entities)

    entry.runtime_data.async_add_platform(_add)


class BHyveGen1FlowSwitch(BHyveEntity, SwitchEntity, RestoreEntity):
    """Opt-in for Gen1 (HT25) flow measurement.

    Off by default, deliberately. Measuring holds the timer's single BLE session
    open for the whole program and re-subscribes every 240 s, because the device
    stops sampling ~300 s after each subscribe regardless of the sample count
    asked for. That is more radio-on time than the mesh status poll this
    integration already defaults off, and while the session is held the B-hyve
    app and any status poll are locked out of the device.

    Pure HA-side config: flipping this sends nothing over BLE, it only decides
    whether the next run subscribes. Persisted via restore-state, since the
    device has no notion of it.
    """

    _attr_translation_key = "flow_measurement"
    _attr_entity_category = EntityCategory.CONFIG
    _tracks_reachability = False

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "flow_measurement")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            self.coordinator.device.flow_gen1_enabled = last.state == "on"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.device.flow_gen1_enabled)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.device.flow_gen1_enabled = True
        self.async_write_ha_state()
        # Re-evaluate the flow sensors' availability now rather than waiting for
        # the next poll.
        self.coordinator.async_update_listeners()

    async def async_turn_off(self, **kwargs: Any) -> None:
        device = self.coordinator.device
        device.flow_gen1_enabled = False
        # Off mid-run has to stop measuring now, not at the end of the program:
        # the user has withdrawn consent for the session cost, so the hold and
        # the renewal task go with it.
        device.on_watering_finished()
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()


class BHyveAutomaticWateringSwitch(BHyveEntity, SwitchEntity):
    """Device-global automatic watering (autoMode vs offMode)."""

    _attr_translation_key = "automatic_watering"

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "automatic_watering")

    @property
    def is_on(self) -> bool | None:
        mode = self._state.controller_mode
        if mode is None:
            return None
        return mode != 0  # 1=auto (on), 2=manual also counts as "not off"

    @property
    def _device(self) -> BHyveHT25Device | BHyveProtobufDevice:
        # Only set up for these two families.
        return cast(BHyveHT25Device | BHyveProtobufDevice, self.coordinator.device)

    async def async_turn_on(self, **kwargs: Any) -> None:
        ok = await self._ble_action(
            "automatic watering", self._device.set_controller_mode(True)
        )
        await self.coordinator.async_confirm_write(ok, "automatic watering")

    async def async_turn_off(self, **kwargs: Any) -> None:
        ok = await self._ble_action(
            "automatic watering", self._device.set_controller_mode(False)
        )
        await self.coordinator.async_confirm_write(ok, "automatic watering")


class BHyveProgramEnableSwitch(BHyveEntity, SwitchEntity):
    """Enable/disable a single stored program (A–D) via the #20 bitmask."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "program_enable"

    def __init__(self, coordinator: BHyveDeviceCoordinator, letter: str) -> None:
        super().__init__(coordinator, f"program_{letter.lower()}_enable")
        self._letter = letter
        self._slot = PROGRAM_SLOTS[letter]
        self._attr_translation_placeholders = {"letter": letter}

    @property
    def _summary(self) -> ProgramSummary | None:
        return self._state.programs.get(self._slot)

    @property
    def _device(self) -> BHyveProtobufDevice:
        # Programs are only set up for the protobuf family.
        return cast(BHyveProtobufDevice, self.coordinator.device)

    @property
    def available(self) -> bool:
        # Only meaningful once a program is stored in this slot; an empty slot has
        # nothing to enable. Programs populate from the idle-poll #10 sync read.
        summary = self._summary
        return super().available and summary is not None and not summary.empty

    @property
    def is_on(self) -> bool | None:
        summary = self._summary
        if summary is None or summary.empty:
            return None
        return bool(summary.enabled)

    async def async_turn_on(self, **kwargs: Any) -> None:
        ok = await self._ble_action(
            f"Program {self._letter}",
            self._device.set_program_enabled(self._slot, True),
        )
        await self.coordinator.async_confirm_write(ok, f"Program {self._letter}")

    async def async_turn_off(self, **kwargs: Any) -> None:
        ok = await self._ble_action(
            f"Program {self._letter}",
            self._device.set_program_enabled(self._slot, False),
        )
        await self.coordinator.async_confirm_write(ok, f"Program {self._letter}")
