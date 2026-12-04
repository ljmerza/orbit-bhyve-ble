"""Base entity shared by every platform.

Owns the per-device DeviceInfo and the unique_id scheme
(`<device.unique_id>_<suffix>`), which each platform used to repeat inline.
The ids are unchanged, so existing entities keep their registry entries.
"""
from __future__ import annotations

from collections.abc import Awaitable
from typing import TypeVar

from bleak.exc import BleakError

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .connection import BleHandshakeError, BleNotConnectable
from .const import DOMAIN
from .coordinator import BHyveDeviceCoordinator
from .devices import DeviceState

_T = TypeVar("_T")

# What a BLE round-trip raises on a marginal link. Entity actions turn these
# into a HomeAssistantError so the caller gets a readable failure, not a
# traceback.
BLE_ERRORS: tuple[type[Exception], ...] = (
    BleakError,
    BleHandshakeError,
    BleNotConnectable,
    TimeoutError,
    OSError,
)


async def async_ble_action(name: str, action: str, call: Awaitable[_T]) -> _T:
    """Await a device call, re-raising a BLE failure as a HomeAssistantError."""
    try:
        return await call
    except BLE_ERRORS as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="ble_action_failed",
            translation_placeholders={"name": name, "action": action, "error": str(err)},
        ) from err


class BHyveEntity(CoordinatorEntity[BHyveDeviceCoordinator]):
    """One entity of one B-Hyve device."""

    _attr_has_entity_name = True
    # Entities mirroring device state are unavailable until the timer has been
    # reached since setup and go unavailable again while it can't be reached
    # (see BHyveDeviceCoordinator.device_available). HA-side settings and the
    # reachability diagnostics themselves turn this off: they stay meaningful
    # exactly when the device isn't answering.
    _tracks_reachability = True

    def __init__(self, coordinator: BHyveDeviceCoordinator, unique_id_suffix: str) -> None:
        super().__init__(coordinator)
        device = coordinator.device
        self._attr_unique_id = f"{device.unique_id}_{unique_id_suffix}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.cloud_id)},
            name=device.name,
            manufacturer="Orbit Irrigation",
            model=device.hardware,
            sw_version=device.firmware,
            # Kept as the "mac" connection the platforms always registered, so
            # existing device entries match unchanged.
            connections={(CONNECTION_NETWORK_MAC, device.mac)} if device.mac else set(),
        )

    @property
    def _state(self) -> DeviceState:
        """The coordinator's latest state, or the device's live one before the
        first poll lands."""
        return self.coordinator.data or self.coordinator.device.state

    async def _ble_action(self, action: str, call: Awaitable[_T]) -> _T:
        return await async_ble_action(self.coordinator.device.name, action, call)

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if not self._tracks_reachability:
            return True
        return self.coordinator.device_available
