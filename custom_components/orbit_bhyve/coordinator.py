"""Per-device DataUpdateCoordinator.

Polls each device for state on an interval that varies with watering state
(faster while watering, slower when idle). All polling is BLE-only; the
cloud is never touched at runtime.
"""
from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DEFAULT_POLL_IDLE, DEFAULT_POLL_WATERING, DOMAIN
from .devices import BHyveBleDeviceBase, BHyveHT25Device, DeviceState
from .devices.protobuf import BHyveProtobufDevice
from .repairs import async_sync_bootloader_issue

_LOGGER = logging.getLogger(__name__)

# Device-state entities read `unavailable` once this many BLE reaches in a row
# have failed. One miss is normal for a deep-sleeping AA timer on a marginal
# proxy link, so a single failed poll still keeps the last-known state.
UNREACHABLE_AFTER_TIMEOUTS = 3

# UpdateFailed only takes translation kwargs from HA 2024.12 on; hacs.json still
# declares 2024.6, where it is a plain Exception.
_UPDATE_FAILED_TRANSLATABLE = issubclass(UpdateFailed, HomeAssistantError)

# DataUpdateCoordinator takes config_entry from HA 2024.11 on. Before that it
# only reads the current_entry ContextVar, which is unset when the update
# listener adds a device later.
_TAKES_CONFIG_ENTRY = "config_entry" in inspect.signature(
    DataUpdateCoordinator.__init__
).parameters


def _update_failed(name: str, err: Exception) -> UpdateFailed:
    if _UPDATE_FAILED_TRANSLATABLE:
        return UpdateFailed(
            translation_domain=DOMAIN,
            translation_key="update_failed",
            translation_placeholders={"name": name, "error": str(err)},
        )
    return UpdateFailed(f"{name}: {err}")  # pragma: no cover - HA < 2024.12


def device_reachable(state: DeviceState) -> bool:
    """False once the last UNREACHABLE_AFTER_TIMEOUTS reaches all failed."""
    return state.consecutive_timeouts < UNREACHABLE_AFTER_TIMEOUTS


NewDevicesCallback = Callable[[list["BHyveDeviceCoordinator"]], None]


@dataclass
class EntryRuntime:
    """Lives at entry.runtime_data.

    `records` holds every configured device record the runtime was built from,
    keyed by cloud_id, including ones build_device skipped (UnsupportedModel),
    so a later entry update can tell new devices from known ones.
    """

    coordinators: dict[str, BHyveDeviceCoordinator] = field(default_factory=dict)
    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    _platform_callbacks: list[NewDevicesCallback] = field(default_factory=list)

    @callback
    def async_add_platform(self, add_devices: NewDevicesCallback) -> None:
        """Let a platform create entities for every device, now and later.

        Called once from each platform's async_setup_entry: it gets the devices
        already set up straight away, then every device added while the entry
        is loaded (dynamic-devices).
        """
        add_devices(list(self.coordinators.values()))
        self._platform_callbacks.append(add_devices)

    @callback
    def async_announce(self, coordinators: list[BHyveDeviceCoordinator]) -> None:
        """Hand newly-added devices to every platform."""
        if not coordinators:
            return
        for add_devices in self._platform_callbacks:
            add_devices(coordinators)


type BHyveConfigEntry = ConfigEntry[EntryRuntime]

# Grace window past expected_off_at before we declare the cycle finished
# locally. Covers command-latency between our wall clock and the device's
# internal timer, plus coordinator-tick jitter.
EXPIRY_GRACE_SEC = 10


class BHyveDeviceCoordinator(DataUpdateCoordinator[DeviceState]):
    """One per BHyve device."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: BHyveConfigEntry,
        device: BHyveBleDeviceBase,
        *,
        poll_idle_sec: int = DEFAULT_POLL_IDLE,
        poll_watering_sec: int = DEFAULT_POLL_WATERING,
    ) -> None:
        self.device = device
        self.poll_idle = poll_idle_sec
        self.poll_watering = poll_watering_sec
        # Set by the per-device NumberEntity (number.py) on first add and on
        # every UI change. Valve.async_open_valve reads this to decide the
        # watering duration. None until the NumberEntity registers.
        self.preferred_duration_sec: int | None = None
        # Logged once on the way down and once on the way back
        # (log-when-unavailable); see _track_reachability.
        self._unreachable_logged = False
        # The entry is passed explicitly, not left to the current_entry
        # ContextVar: a device added later by the update listener (reconfigure,
        # refresh_devices, Bluetooth discovery) is built where that isn't set,
        # and its coordinator would then never shut down on unload and would
        # ignore the entry's "disable polling" option.
        kwargs: dict[str, Any] = {"config_entry": entry} if _TAKES_CONFIG_ENTRY else {}
        super().__init__(
            hass,
            _LOGGER,
            name=f"orbit_bhyve {device.name}",
            update_interval=timedelta(seconds=poll_idle_sec),
            **kwargs,
        )
        if not _TAKES_CONFIG_ENTRY:  # pragma: no cover - HA < 2024.11
            self.config_entry = entry
            entry.async_on_unload(self.async_shutdown)
        # A device that learns its state out of band (e.g. an HT25 START/STOP
        # ack notification) pokes us so the valve reflects it now and we switch
        # to the watering cadence — instead of waiting up to poll_idle (5 min).
        device.set_state_changed_callback(self._handle_device_state_change)

    async def async_apply_rain_delay(self, minutes: int) -> None:
        """Write a rain delay (0 clears), re-read the device, raise if it did not
        confirm. Shared by the hours number and the preset select so an unconfirmed
        write (issue #52) surfaces as a service error instead of a silent revert."""
        # Rain-delay entities are only set up for these two families.
        device = cast(BHyveHT25Device | BHyveProtobufDevice, self.device)
        if minutes <= 0:
            ok = await device.clear_rain_delay()
        else:
            ok = await device.set_rain_delay(minutes)
        await self.async_confirm_write(ok, "rain delay")

    async def async_confirm_write(self, ok: bool, action: str) -> None:
        """Re-read the device after a write, then raise if the write returned False.

        Shared by every entity write so an unconfirmed one surfaces as a service
        error instead of a silent revert on the next poll. The text stays neutral:
        False also covers a write that never went out (no connection, BLE error),
        and the log says which."""
        await self.async_request_refresh()
        if not ok:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_not_confirmed",
                translation_placeholders={"name": self.device.name, "action": action},
            )

    def _track_reachability(self) -> None:
        if not device_reachable(self.device.state):
            if not self._unreachable_logged:
                _LOGGER.info(
                    "%s (%s) is unreachable over Bluetooth after %d tries",
                    self.device.name,
                    self.device.mac,
                    self.device.state.consecutive_timeouts,
                )
                self._unreachable_logged = True
        elif self._unreachable_logged:
            _LOGGER.info("%s (%s) is reachable again", self.device.name, self.device.mac)
            self._unreachable_logged = False

    def _handle_device_state_change(self) -> None:
        """Called from a device notification callback (event loop). Trigger an
        immediate poll, which applies the tick/auto-close logic and resets the
        cadence based on the freshly-armed timer."""
        self.hass.add_job(self.async_request_refresh)

    async def _async_update_data(self) -> DeviceState:
        try:
            state = await self.device.refresh_state()
        except Exception as err:
            raise _update_failed(self.device.name, err) from err
        self._track_reachability()
        async_sync_bootloader_issue(self.hass, self.device)
        # The device's own timer auto-closes the valve after the duration we
        # commanded; mirror that on the wall clock so the entity doesn't sit
        # stuck-open forever once the BLE connection drops.
        if state.is_watering and state.expected_off_at is not None:
            now = datetime.now(timezone.utc)
            if now >= state.expected_off_at + timedelta(seconds=EXPIRY_GRACE_SEC):
                state.is_watering = False
                state.active_zone = None
                state.seconds_remaining = None
                state.started_at = None
                state.expected_off_at = None
                # Let the device drop anything scoped to the run. A run that
                # ends on the device's own timer never reaches
                # valve.async_close_valve, so this is the common path, not a
                # fallback.
                self.device.on_watering_finished()
            else:
                state.seconds_remaining = max(
                    0, int((state.expected_off_at - now).total_seconds())
                )
        # Rain-delay expiry (wall clock): once the stored end passes, clear the
        # display immediately rather than waiting for the next status poll — so
        # "Rain delay" and "Rain delay ends" don't linger past the delay's end.
        if state.rain_delay_ends is not None and datetime.now(timezone.utc) >= state.rain_delay_ends:
            state.rain_delay_minutes = 0
            state.rain_delay_ends = None
        # Adjust polling cadence based on observed state. While watering, if
        # we're inside the final stretch (expiry+grace lands sooner than the
        # next watering-cadence tick would), shorten just enough to land the
        # next tick on the expiry — so the entity flips closed promptly,
        # not on the next 30s boundary.
        if state.is_watering:
            target = self.poll_watering
            if state.expected_off_at is not None:
                secs_until_off = (
                    state.expected_off_at
                    + timedelta(seconds=EXPIRY_GRACE_SEC)
                    - datetime.now(timezone.utc)
                ).total_seconds()
                if 0 < secs_until_off < target:
                    target = max(1, int(secs_until_off))
        else:
            target = self.poll_idle
        new_interval = timedelta(seconds=target)
        if new_interval != self.update_interval:
            self.update_interval = new_interval
        return state


def loaded_entries(hass: HomeAssistant) -> list[BHyveConfigEntry]:
    """Every orbit_bhyve entry whose runtime_data is set up."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]


def loaded_coordinators(hass: HomeAssistant) -> list[BHyveDeviceCoordinator]:
    """Every device coordinator across the loaded entries."""
    return [
        coordinator
        for entry in loaded_entries(hass)
        for coordinator in entry.runtime_data.coordinators.values()
    ]
