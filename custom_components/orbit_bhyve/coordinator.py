"""Per-device DataUpdateCoordinator.

Polls each device for state on an interval that varies with watering state
(faster while watering, slower when idle). All polling is BLE-only; the
cloud is never touched at runtime.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import inspect
import logging
import time
from typing import TYPE_CHECKING, Any, cast

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DEFAULT_POLL_IDLE, DEFAULT_POLL_WATERING, DOMAIN
from .devices import BHyveBleDeviceBase, BHyveHT25Device, DeviceState
from .devices.protobuf import BHyveProtobufDevice
from .repairs import async_sync_bootloader_issue

if TYPE_CHECKING:
    # Type-only: importing the bluetooth component pulls in usb/pyserial.
    from homeassistant.components.bluetooth import (
        BluetoothChange,
        BluetoothServiceInfoBleak,
    )

_LOGGER = logging.getLogger(__name__)

# Device-state entities read `unavailable` once this many BLE reaches in a row
# have failed. One miss is normal for a deep-sleeping AA timer on a marginal
# proxy link, so a single failed poll still keeps the last-known state.
UNREACHABLE_AFTER_TIMEOUTS = 3

# Until a timer has been reached once since setup, an advertisement from it
# retries the poll that failed, waiting at least this long after the first
# failure and twice as long after each one after that, up to the idle poll
# interval. At boot the first poll often runs before any adapter or proxy has
# heard the timer, and without this it would sit unavailable for a whole idle
# interval (15 min by default).
FIRST_CONTACT_RETRY_SEC = 60

# After Bluetooth reports a timer gone while we held a link to it, how often we
# look at the link again, and how long the timer gets to advertise once the
# link is down before it goes unavailable. Matches how long the scanners keep a
# connectable address they no longer hear (habluetooth's
# CONNECTABLE_FALLBACK_MAXIMUM_STALE_ADVERTISEMENT_SECONDS), so this is never
# stricter than the stack itself.
LINK_DROP_GRACE_SEC = 195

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
    """False until the device has been reached once since setup, and once the
    last UNREACHABLE_AFTER_TIMEOUTS reaches all failed."""
    return (
        state.last_successful_poll is not None
        and state.consecutive_timeouts < UNREACHABLE_AFTER_TIMEOUTS
    )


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
        # Whether Home Assistant's Bluetooth stack currently hears the timer.
        # Set by its advertisements (or a successful reach) and cleared when
        # the stack declares it gone, exactly like core's passive Bluetooth
        # coordinators. See async_start_presence_tracking. While we hold a
        # link the timer doesn't advertise, so the link counts as hearing it
        # (see _async_on_unavailable).
        self.advertising = False
        self._last_reach: datetime | None = None
        self._unsub_presence: list[CALLBACK_TYPE] = []
        # The recheck after an unavailable callback ignored while the link
        # was up; see _async_recheck_presence.
        self._unsub_recheck: CALLBACK_TYPE | None = None
        self._link_seen_down = False
        # First-contact retries, see FIRST_CONTACT_RETRY_SEC.
        self._last_attempt: float | None = None
        self._failed_first_attempts = 0
        # No availability logging before the first poll has had its go, or
        # every timer would log "unavailable" at each startup.
        self._polled = False
        self._entry = entry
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

    @property
    def device_available(self) -> bool:
        """Whether entities mirroring device state are available.

        The timer has to have been reached since setup (a restored or default
        state isn't the device's), its last UNREACHABLE_AFTER_TIMEOUTS reaches
        mustn't all have failed, and Home Assistant's Bluetooth stack has to
        still hear it. That last part is what core's passive Bluetooth
        integrations go by: a deep-sleeping timer keeps advertising, so a
        quiet poll interval doesn't make it flap, but one that's gone (dead
        batteries, out of range) goes unavailable once the stack gives up on
        its advertisements. A link we hold open counts as hearing it, since a
        connected timer doesn't advertise.
        """
        return self.advertising and device_reachable(self.device.state)

    @callback
    def async_start_presence_tracking(self) -> None:
        """Follow the timer's advertisements (see device_available)."""
        if self._unsub_presence or not self.device.mac:
            return
        # Function-local like connection._open: the bluetooth component drags
        # in usb/pyserial at import time.
        from homeassistant.components import bluetooth  # noqa: PLC0415

        self._unsub_presence = [
            bluetooth.async_register_callback(
                self.hass,
                self._async_on_advertisement,
                {"address": self.device.mac, "connectable": True},
                bluetooth.BluetoothScanningMode.PASSIVE,
            ),
            bluetooth.async_track_unavailable(
                self.hass, self._async_on_unavailable, self.device.mac, connectable=True
            ),
        ]

    @callback
    def _async_stop_presence_tracking(self) -> None:
        for unsub in self._unsub_presence:
            unsub()
        self._unsub_presence = []
        self._async_cancel_presence_recheck()

    async def async_shutdown(self) -> None:
        self._async_stop_presence_tracking()
        await super().async_shutdown()

    @callback
    def _async_on_advertisement(
        self, service_info: BluetoothServiceInfoBleak, change: BluetoothChange
    ) -> None:
        self._async_cancel_presence_recheck()
        if not self.advertising:
            self.advertising = True
            self._async_presence_changed()
        self._async_maybe_retry_first_contact()

    @callback
    def _async_on_unavailable(self, service_info: BluetoothServiceInfoBleak) -> None:
        # A BLE peripheral doesn't advertise while it's connected, so a link we
        # hold open (a gen1 watering run's flow session lasts the whole run)
        # ages the timer out of the scanners after a few minutes and the stack
        # calls this. The live link proves the timer is there: ignore it. The
        # stack only calls this once per disappearance, so look again after
        # the link drops (see _async_recheck_presence).
        if self._link_up():
            _LOGGER.debug(
                "%s: Bluetooth stopped hearing advertisements while connected; "
                "still available",
                self.device.mac,
            )
            self._link_seen_down = False
            self._async_schedule_presence_recheck()
            return
        self._async_gone()

    def _link_up(self) -> bool:
        connection = self.device.connection
        return connection is not None and connection.is_connected

    @callback
    def _async_gone(self) -> None:
        self.advertising = False
        self._async_presence_changed()

    @callback
    def _async_schedule_presence_recheck(self) -> None:
        self._async_cancel_presence_recheck()
        self._unsub_recheck = async_call_later(
            self.hass, LINK_DROP_GRACE_SEC, self._async_recheck_presence
        )

    @callback
    def _async_cancel_presence_recheck(self) -> None:
        if self._unsub_recheck is not None:
            self._unsub_recheck()
            self._unsub_recheck = None

    @callback
    def _async_recheck_presence(self, _now: datetime) -> None:
        """Finish an unavailable callback ignored while the link was up.

        An advertisement cancels this: the stack hears the timer again and
        will call _async_on_unavailable itself if it goes. Without one, the
        timer gets a full LINK_DROP_GRACE_SEC after the link drops to
        advertise before it goes unavailable, even with polling disabled.
        """
        self._unsub_recheck = None
        if self._link_up():
            self._link_seen_down = False
        elif not self._link_seen_down:
            self._link_seen_down = True
        else:
            self._async_gone()
            return
        self._async_schedule_presence_recheck()

    @callback
    def _async_presence_changed(self) -> None:
        self._track_reachability()
        self.async_update_listeners()

    @callback
    def _async_maybe_retry_first_contact(self) -> None:
        """Retry a failed first poll now that the timer is heard again."""
        if (
            self.device.state.last_successful_poll is not None
            or self._last_attempt is None
            or not self._failed_first_attempts
        ):
            return
        backoff = min(
            FIRST_CONTACT_RETRY_SEC * 2 ** (self._failed_first_attempts - 1),
            max(self.poll_idle, FIRST_CONTACT_RETRY_SEC),
        )
        if time.monotonic() - self._last_attempt < backoff:
            return
        # Stamped here too, so the advertisements that arrive before the
        # poll starts don't queue more of them.
        self._last_attempt = time.monotonic()
        self._entry.async_create_background_task(
            self.hass,
            self.async_request_refresh(),
            f"orbit_bhyve first contact {self.device.name}",
        )

    def _track_reachability(self) -> None:
        if not self._polled:
            return
        if not self.device_available:
            if not self._unreachable_logged:
                state = self.device.state
                if state.last_successful_poll is None:
                    reason = "it hasn't answered since Home Assistant started"
                elif not self.advertising:
                    reason = "Home Assistant's Bluetooth no longer hears it"
                else:
                    reason = f"{state.consecutive_timeouts} tries in a row failed"
                _LOGGER.info(
                    "%s (%s) is unavailable: %s",
                    self.device.name,
                    self.device.mac,
                    reason,
                )
                self._unreachable_logged = True
        elif self._unreachable_logged:
            _LOGGER.info("%s (%s) is available again", self.device.name, self.device.mac)
            self._unreachable_logged = False

    def _handle_device_state_change(self) -> None:
        """Called from a device notification callback (event loop). Trigger an
        immediate poll, which applies the tick/auto-close logic and resets the
        cadence based on the freshly-armed timer."""
        self.hass.add_job(self.async_request_refresh)

    async def _async_update_data(self) -> DeviceState:
        self._last_attempt = time.monotonic()
        self._polled = True
        try:
            state = await self.device.refresh_state()
        except Exception as err:
            if self.device.state.last_successful_poll is None:
                self._failed_first_attempts += 1
            raise _update_failed(self.device.name, err) from err
        if state.last_successful_poll is None:
            self._failed_first_attempts += 1
        elif state.last_successful_poll != self._last_reach:
            # Reached (by this poll, an actuation or Sync): it's there, whether
            # or not an advertisement has come through yet.
            self._last_reach = state.last_successful_poll
            self.advertising = True
        self._track_reachability()
        async_sync_bootloader_issue(self.hass, self.device)
        # The device's own timer auto-closes the valve after the duration we
        # commanded; mirror that on the wall clock so the entity doesn't sit
        # stuck-open forever once the BLE connection drops.
        if state.is_watering and state.expected_off_at is not None:
            now = datetime.now(UTC)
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
        if state.rain_delay_ends is not None and datetime.now(UTC) >= state.rain_delay_ends:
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
                    - datetime.now(UTC)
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
        cast(BHyveConfigEntry, entry)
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
