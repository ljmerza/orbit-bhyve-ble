"""Valve platform — one entity per physical station.

Valves are the HA-correct semantic for irrigation: voice assistants,
Lovelace cards, and automations all behave better with valve.deck_sprinkler
than switch.deck_sprinkler_zone.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.valve import (
    ValveDeviceClass,
    ValveEntity,
    ValveEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_DEFAULT_DURATION, DEFAULT_DURATION, DOMAIN
from .coordinator import BHyveConfigEntry, BHyveDeviceCoordinator
from .devices import BHyveHubDevice
from .entity import BHyveEntity

_LOGGER = logging.getLogger(__name__)

# Every device keeps its own BLE session lock, so HA needn't serialize calls.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BHyveConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    default_duration = entry.options.get(CONF_DEFAULT_DURATION, DEFAULT_DURATION)

    @callback
    def _add(coordinators: list[BHyveDeviceCoordinator]) -> None:
        entities: list[BHyveZoneValve] = []
        for coord in coordinators:
            # Hubs are filtered upstream in cloud.discover(); guard is defensive.
            if isinstance(coord.device, BHyveHubDevice):
                continue
            for station in range(1, max(coord.device.stations, 1) + 1):
                entities.append(BHyveZoneValve(coord, station, default_duration))
        async_add_entities(entities)

    entry.runtime_data.async_add_platform(_add)


class BHyveZoneValve(BHyveEntity, ValveEntity):
    _attr_device_class = ValveDeviceClass.WATER
    _attr_supported_features = (
        ValveEntityFeature.OPEN | ValveEntityFeature.CLOSE
    )
    _attr_reports_position = False

    def __init__(
        self, coordinator: BHyveDeviceCoordinator, station: int, default_duration: int
    ) -> None:
        device = coordinator.device
        multi = device.stations > 1
        super().__init__(coordinator, f"zone_{station}" if multi else "zone")
        self._station = station
        self._default_duration = default_duration
        if multi:
            self._attr_translation_key = "zone_station"
            self._attr_translation_placeholders = {"station": str(station)}
        else:
            self._attr_translation_key = "zone"

    @property
    def is_closed(self) -> bool:
        state = self._state
        return not bool(state.is_watering and (state.active_zone in (None, self._station)))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state = self._state
        return {
            "station": self._station,
            "seconds_remaining": state.seconds_remaining,
            "rain_delay_minutes": state.rain_delay_minutes,
            "rain_delay_ends": state.rain_delay_ends,
            "last_command": state.last_command_label,
            "last_command_at": state.last_command_at,
            "notifications_last_cmd": state.notifications_last_cmd,
            # True while HA is timing the run because the device ignores the
            # requested duration (HT25A fw0098).
            "duration_enforced_by_host": state.duration_enforced_by_host,
        }

    async def async_open_valve(self, **kwargs: Any) -> None:
        duration = int(
            kwargs.get("duration")
            or self.coordinator.preferred_duration_sec
            or self._default_duration
        )
        device = self.coordinator.device
        if not await self._ble_action(
            "start", device.start_watering(self._station, duration)
        ):
            # Surface the failure to the caller (service / automation) instead of
            # silently leaving the entity in its old state.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="start_not_confirmed",
                translation_placeholders={
                    "name": device.name,
                    "mac": device.mac,
                    "model": str(getattr(device, "log_label", "")),
                },
            )
        await self.coordinator.async_request_refresh()

    async def async_close_valve(self, **kwargs: Any) -> None:
        device = self.coordinator.device
        if not await self._ble_action("stop", device.stop_watering(self._station)):
            reason = getattr(device, "last_stop_error", None)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="stop_not_confirmed",
                translation_placeholders={
                    "name": device.name,
                    "mac": device.mac,
                    "model": str(getattr(device, "log_label", "")),
                    "reason": reason or "STOP not confirmed by the device",
                },
            )
        await self.coordinator.async_request_refresh()
