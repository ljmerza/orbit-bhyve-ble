"""Binary sensor platform — BLE connectivity, watering state and fault report.

One Connected (diagnostic) and one Watering binary sensor per non-hub device.
Both read DeviceState, which the coordinator refreshes on each poll and which
the device also updates out of band from its notification acks. Protobuf-family
devices additionally expose the #16.#7 faultStatus block as a Problem sensor
(plus Leak / No-flow sensors on flow-capable Gen2 hardware).
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import BHyveConfigEntry, BHyveDeviceCoordinator
from .devices.base import FaultStatus
from .devices.protobuf import BHyveProtobufDevice
from .entity import BHyveEntity
from .firmware import recovery_supported

# Read-only platform fed by the coordinator.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BHyveConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    @callback
    def _add(coordinators: list[BHyveDeviceCoordinator]) -> None:
        entities: list[BinarySensorEntity] = []
        for coord in coordinators:
            if coord.device.connection is None:
                continue
            entities.append(BHyveConnectedBinarySensor(coord))
            entities.append(BHyveWateringBinarySensor(coord))
            if isinstance(coord.device, BHyveProtobufDevice):
                entities.append(BHyveProblemBinarySensor(coord))
                # The flow faults (#7.#5-#8) need the inline flow sensor, which
                # only the Gen2 (has_flow) hardware carries — the XD never
                # populates them. The Problem sensor above still surfaces the
                # XD's pump/battery/voltage-boost faults.
                if getattr(coord.device, "has_flow", False):
                    entities.append(BHyveLeakBinarySensor(coord))
                    entities.append(BHyveNoFlowBinarySensor(coord))
            elif recovery_supported(coord.device.hardware):
                # Mesh HT25s don't report the #16.#7 fault block; their Problem
                # sensor covers a timer stuck in the bootloader plus the
                # device-health fault bits.
                entities.append(BHyveBootloaderProblemBinarySensor(coord))
        async_add_entities(entities)

    entry.runtime_data.async_add_platform(_add)


class _BHyveBinarySensorBase(BHyveEntity, BinarySensorEntity):
    """Binary sensor keyed by its unique_id suffix, which doubles as its
    translation key."""

    def __init__(self, coordinator: BHyveDeviceCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._attr_translation_key = key


class BHyveConnectedBinarySensor(_BHyveBinarySensorBase):
    """Connectivity: True when the last status poll REACHED the device. Under the
    ephemeral connect-on-demand model the BLE link is torn down between polls, so
    this reflects poll-reachability (coherent with the Consecutive timeouts sensor)
    rather than a live socket."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # Reports reachability itself, so it has to stay available to say "off".
    _tracks_reachability = False

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "connected")

    @property
    def is_on(self) -> bool:
        return self.coordinator.device.state.is_connected


class BHyveWateringBinarySensor(_BHyveBinarySensorBase):
    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "watering")

    @property
    def is_on(self) -> bool:
        return self.coordinator.device.state.is_watering


class _BHyveFaultSensorBase(_BHyveBinarySensorBase):
    """Base for sensors reading the #16.#7 fault report. Unknown (None) until
    the first decoded status carries the block; a status without the block
    keeps the last-known report (see FaultStatus in devices/base.py)."""

    @property
    def _faults(self) -> FaultStatus | None:
        return self.coordinator.device.state.faults


class BHyveProblemBinarySensor(_BHyveFaultSensorBase):
    """Aggregate device fault: on when the device reports ANY fault — pump,
    battery, voltage-boost, flow anomalies or a per-station fault. The
    `reason` attribute says which; the individual flags ride along as
    attributes for automations; the
    leak-specific flag also gets its own alerting entity on Gen2."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "problem")

    @property
    def is_on(self) -> bool | None:
        faults = self._faults
        return None if faults is None else faults.any_fault

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        faults = self._faults
        if faults is None:
            return None
        return {
            "reason": ", ".join(faults.reasons) or "No faults",
            "pump_fault": faults.pump_fault,
            "battery_fault": faults.battery_fault,
            "voltage_boost_fail": faults.voltage_boost_fail,
            "valve_off_flow_detected": faults.valve_off_flow,
            "valve_on_no_flow_detected": faults.valve_on_no_flow,
            "valve_low_flow_detected": faults.valve_low_flow,
            "valve_high_flow_detected": faults.valve_high_flow,
            "station_faults": list(faults.station_faults),
            "accessory_fault_flags": faults.accessory_fault_flags,
        }


class BHyveBootloaderProblemBinarySensor(_BHyveBinarySensorBase):
    """Problem sensor for mesh HT25s: on when the last connect found the timer
    stuck in its bootloader after a failed firmware update, or when the
    device-health reply (read on every connect) flags a fault: boost circuit,
    no flow while open, or flow while closed. Mesh polls are passive by
    default, so this only updates when something actually connects (Sync,
    watering, or the live status poll option)."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # A timer stuck in its bootloader fails every handshake, which is exactly
    # when this sensor has to read "on" rather than unavailable.
    _tracks_reachability = False

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "problem")

    @property
    def available(self) -> bool:
        # Not tied to device_available, so a stuck timer can read "on". But
        # before anything has been heard from it there's nothing to report.
        if not super().available:
            return False
        return self._in_bootloader or (
            self.coordinator.device.state.last_successful_poll is not None
        )

    @property
    def _faults(self) -> FaultStatus | None:
        return self.coordinator.device.state.faults

    @property
    def is_on(self) -> bool:
        faults = self._faults
        return bool(
            self._in_bootloader or (faults is not None and faults.any_fault)
        )

    @property
    def _in_bootloader(self) -> bool:
        conn = self.coordinator.device.connection
        return conn is not None and conn.in_bootloader

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        reasons: list[str] = []
        if self._in_bootloader:
            reasons.append(
                "Stuck in bootloader after a failed firmware update - press Recover firmware"
            )
        faults = self._faults
        if faults is not None:
            reasons.extend(faults.reasons)
        attrs: dict[str, Any] = {"reason": ", ".join(reasons) or "No faults"}
        if faults is not None:
            attrs.update({
                "voltage_boost_fail": faults.voltage_boost_fail,
                "valve_off_flow_detected": faults.valve_off_flow,
                "valve_on_no_flow_detected": faults.valve_on_no_flow,
            })
        return attrs


class BHyveLeakBinarySensor(_BHyveFaultSensorBase):
    """Leak: valveOffFlowDetected (#7.#5) — the inline flow sensor saw water
    moving while the valve was commanded CLOSED (seeping/stuck valve or a
    downstream break). MOISTURE class so HA dashboards/alerts treat it as a
    leak detector. Primary alerting entity, so not diagnostic-category."""

    _attr_device_class = BinarySensorDeviceClass.MOISTURE

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "leak_detected")

    @property
    def is_on(self) -> bool | None:
        faults = self._faults
        return None if faults is None else faults.valve_off_flow


class BHyveNoFlowBinarySensor(_BHyveFaultSensorBase):
    """No flow during a run: valveOnNoFlowDetected (#7.#6) — valve open but the
    flow sensor sees nothing (supply tap closed, blocked line, broken head).
    Disabled by default until the signal is field-confirmed — deliberately
    inducible by starting a run with the upstream faucet closed."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: BHyveDeviceCoordinator) -> None:
        super().__init__(coordinator, "no_flow")

    @property
    def is_on(self) -> bool | None:
        faults = self._faults
        return None if faults is None else faults.valve_on_no_flow
