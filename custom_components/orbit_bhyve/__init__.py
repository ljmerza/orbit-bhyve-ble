"""Orbit B-Hyve BLE integration — account-level setup.

Discovers all devices on an Orbit account, instantiates a per-device class
based on hardware/firmware, and creates entity platforms. Cloud is touched
at setup time, on a user-triggered refresh (the refresh_devices service, the
reconfigure flow or a confirmed Bluetooth discovery), and when Bluetooth
discovery hears a B-Hyve advertiser that isn't configured (lookups share one
cloud call per account for 5 minutes, see config_flow). Commands and state
polls are BLE-only.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_DEVICES,
    CONF_FLOW_COUNTS_PER_GALLON,
    CONF_HUB_MESH_OVERRIDES,
    CONF_IDLE_DISCONNECT,
    CONF_KNOWN_CLOUD_IDS,
    CONF_MESH_STATUS_POLL,
    CONF_POLL_IDLE,
    CONF_POLL_WATERING,
    DEFAULT_FLOW_COUNTS_PER_GALLON,
    DEFAULT_HUB_MESH_OVERRIDES,
    DEFAULT_IDLE_DISCONNECT,
    DEFAULT_MESH_STATUS_POLL,
    DEFAULT_POLL_IDLE,
    DEFAULT_POLL_WATERING,
    DOMAIN,
)
from .coordinator import BHyveConfigEntry, BHyveDeviceCoordinator, EntryRuntime
from .devices import BHyveHT25Device, UnsupportedModel, build_device
from .devices.ht25 import parse_hub_mesh_overrides
from .merge import next_known_ids
from .repairs import async_clear_device_issues, async_sync_device_issues
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.VALVE,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.BUTTON,
    Platform.SELECT,
    Platform.SWITCH,
]

# Record fields that only describe the cloud's last snapshot and are never read
# at runtime (battery is read live over BLE, see devices/base.py). A refresh
# that only moves these must not rebuild a device.
_VOLATILE_RECORD_FIELDS = frozenset({"battery_pct", "battery_mv"})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions once, independent of any entry."""
    async_setup_services(hass)
    return True


def _configured_records(entry: BHyveConfigEntry) -> dict[str, dict[str, Any]]:
    """CONF_DEVICES keyed by cloud_id, minus hubs.

    Hubs are skipped even if a stale entry from before the bridge filter still
    has them in CONF_DEVICES. Going forward they're filtered at
    cloud.discover() and never reach here.
    """
    return {
        record["cloud_id"]: record
        for record in entry.data.get(CONF_DEVICES, [])
        if record.get("cloud_id") and (record.get("type") or "").lower() != "bridge"
    }


def _build_coordinator(
    hass: HomeAssistant, entry: BHyveConfigEntry, record: dict[str, Any]
) -> BHyveDeviceCoordinator | None:
    """Build one device + coordinator from its record and the entry's options."""
    opts = entry.options
    try:
        device = build_device(
            hass, record,
            idle_disconnect_sec=opts.get(CONF_IDLE_DISCONNECT, DEFAULT_IDLE_DISCONNECT),
            flow_counts_per_gallon=opts.get(
                CONF_FLOW_COUNTS_PER_GALLON, DEFAULT_FLOW_COUNTS_PER_GALLON
            ),
        )
    except UnsupportedModel as err:
        _LOGGER.warning("%s: %s — skipping", record.get("name"), err)
        return None
    if isinstance(device, BHyveHT25Device):
        device.active_status_poll = opts.get(CONF_MESH_STATUS_POLL, DEFAULT_MESH_STATUS_POLL)
        device.hub_mesh_override = parse_hub_mesh_overrides(
            opts.get(CONF_HUB_MESH_OVERRIDES, DEFAULT_HUB_MESH_OVERRIDES)
        ).get(device.mac)
    return BHyveDeviceCoordinator(
        hass, entry, device,
        poll_idle_sec=opts.get(CONF_POLL_IDLE, DEFAULT_POLL_IDLE),
        poll_watering_sec=opts.get(CONF_POLL_WATERING, DEFAULT_POLL_WATERING),
    )


def _add_devices(
    hass: HomeAssistant, entry: BHyveConfigEntry, records: list[dict[str, Any]]
) -> list[BHyveDeviceCoordinator]:
    """Build coordinators for `records` into the entry's runtime."""
    runtime = entry.runtime_data
    added: list[BHyveDeviceCoordinator] = []
    for record in records:
        runtime.records[record["cloud_id"]] = record
        coord = _build_coordinator(hass, entry, record)
        if coord is None:
            continue
        # Don't await first refresh — many BHyve timers deep-sleep and would
        # block setup while we wait for them. Coordinators self-update, and
        # the entities stay unavailable until the first reach succeeds.
        runtime.coordinators[record["cloud_id"]] = coord
        coord.async_start_presence_tracking()
        added.append(coord)
    return added


@callback
def _start_first_polls(
    hass: HomeAssistant, entry: BHyveConfigEntry, coordinators: list[BHyveDeviceCoordinator]
) -> None:
    # Kick a prompt first poll so an in-progress run / live state is read
    # within one cycle instead of waiting a full idle interval. Matters after
    # an HA restart mid-run: without this the valve shows idle until the next
    # idle-cadence tick.
    #
    # NOTE: async_request_refresh() must NOT be awaited here. Its debouncer
    # fires IMMEDIATELY on the first call, so awaiting it runs a real BLE poll
    # inline during setup. If no Bluetooth backend is up yet (e.g. the adapter
    # hasn't enumerated at boot), that await can outlive bootstrap's timeout:
    # HA cancels the entry mid-setup, the forwarded platforms leak ('has
    # already been setup!' on every retry/reload), and the coordinators are
    # left shut down ('Debouncer call ignored as shutdown has been
    # requested.'). Fire the first polls as entry-scoped background tasks.
    for coord in coordinators:
        entry.async_create_background_task(
            hass,
            coord.async_request_refresh(),
            f"orbit_bhyve first poll {coord.name}",
        )


async def async_setup_entry(hass: HomeAssistant, entry: BHyveConfigEntry) -> bool:
    if not entry.data.get(CONF_DEVICES):
        raise ConfigEntryError(translation_domain=DOMAIN, translation_key="no_devices")

    # Every device is reached over BLE, so with no connectable adapter or proxy
    # there is nothing to talk to yet (typically an adapter or ESPHome proxy
    # still coming up at boot). Retry instead of starting coordinators that
    # can only fail. The timers themselves are NOT probed here: they
    # deep-sleep, and setup must not wait on one.
    # Function-local like connection._open: the bluetooth component drags in
    # usb/pyserial at import time.
    from homeassistant.components.bluetooth import async_scanner_count  # noqa: PLC0415

    if not async_scanner_count(hass, connectable=True):
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="no_bluetooth_scanner"
        )

    records = _configured_records(entry)
    entry.runtime_data = EntryRuntime()

    # Before the platforms recreate device entries: drop registry devices the
    # user removed via the reconfigure picker, so they don't linger forever as
    # unavailable. Must run here, not after the forward.
    _purge_unconfigured_devices(hass, entry, set(records))
    added = _add_devices(hass, entry, list(records.values()))
    async_sync_device_issues(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    _start_first_polls(hass, entry, added)
    return True


def _purge_unconfigured_devices(
    hass: HomeAssistant, entry: BHyveConfigEntry, keep: set[str]
) -> None:
    """Drop registry devices whose cloud_id is no longer in CONF_DEVICES.

    Keyed off CONF_DEVICES, NOT runtime.coordinators: build_device legitimately
    skips an UnsupportedModel while the record stays configured, and purging on
    that would delete a device the user still owns. CONF_DEVICES only shrinks
    from an explicit user action (the reconfigure picker or the device page's
    delete), so this is deterministic rather than driven by whatever the cloud
    happened to return.
    """
    reg = dr.async_get(hass)
    for dev in dr.async_entries_for_config_entry(reg, entry.entry_id):
        ids = {i[1] for i in dev.identifiers if i[0] == DOMAIN}
        if ids and not (ids & keep):
            _LOGGER.debug("%s: removing unconfigured device %s", entry.entry_id, ids)
            reg.async_update_device(dev.id, remove_config_entry_id=entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: BHyveConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Let the device page's delete button remove a timer.

    Integration-side this drops its record from CONF_DEVICES and records its
    cloud_id as known, so neither a refresh nor the reconfigure picker brings
    it back as "new"; the update listener then tears its coordinator down. The
    cloud keeps listing a timer after it is sold or broken, so this is the
    user's call, never automatic. The last device can't be removed this way:
    an entry with no devices can't set up, so delete the entry instead.
    """
    cloud_ids = {i[1] for i in device_entry.identifiers if i[0] == DOMAIN}
    stored: list[dict[str, Any]] = list(entry.data.get(CONF_DEVICES, []))
    remaining = [r for r in stored if r.get("cloud_id") not in cloud_ids]
    if len(remaining) == len(stored):
        return True  # already deconfigured; only the registry entry is left
    if not remaining:
        return False
    stored_ids = [r["cloud_id"] for r in stored if r.get("cloud_id")]
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_DEVICES: remaining,
            CONF_KNOWN_CLOUD_IDS: next_known_ids(
                entry.data.get(CONF_KNOWN_CLOUD_IDS), stored_ids, stored_ids
            ),
        },
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BHyveConfigEntry) -> bool:
    for coord in entry.runtime_data.coordinators.values():
        await coord.device.async_unload()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: BHyveConfigEntry) -> None:
    """Deleting the entry takes its devices' repair issues with it."""
    async_clear_device_issues(hass, set(_configured_records(entry)))


async def _async_update_listener(hass: HomeAssistant, entry: BHyveConfigEntry) -> None:
    """Apply changed options and device-list changes IN PLACE — no reload.

    A reload would rebuild every device with a fresh idle DeviceState (wiping an
    in-progress run's live state) and immediately disconnect+reconnect BLE. Orbit
    valves allow only ONE BLE session, so reconnecting that fast — before the
    device/proxy releases the old session — leaves comms broken until something
    (a full HA restart) clears the stale session. So for our tuning options (flow
    calibration, poll intervals, idle disconnect) we mutate the live coordinators
    instead, and devices added or removed by refresh_devices / reconfigure /
    discovery / the device page are added or torn down one by one. Only a
    changed record of an existing device (key rotation, new mesh id) still
    reloads, since the device object is built from it."""
    runtime = entry.runtime_data
    opts = entry.options
    idle_disconnect = opts.get(CONF_IDLE_DISCONNECT, DEFAULT_IDLE_DISCONNECT)
    poll_idle = opts.get(CONF_POLL_IDLE, DEFAULT_POLL_IDLE)
    poll_watering = opts.get(CONF_POLL_WATERING, DEFAULT_POLL_WATERING)
    flow_counts_per_gallon = opts.get(
        CONF_FLOW_COUNTS_PER_GALLON, DEFAULT_FLOW_COUNTS_PER_GALLON
    )
    mesh_status_poll = opts.get(CONF_MESH_STATUS_POLL, DEFAULT_MESH_STATUS_POLL)
    hub_mesh_overrides = parse_hub_mesh_overrides(
        opts.get(CONF_HUB_MESH_OVERRIDES, DEFAULT_HUB_MESH_OVERRIDES)
    )
    for coord in runtime.coordinators.values():
        coord.poll_idle = poll_idle
        coord.poll_watering = poll_watering
        coord.device.flow_counts_per_gallon = flow_counts_per_gallon
        if isinstance(coord.device, BHyveHT25Device):
            coord.device.active_status_poll = mesh_status_poll
            coord.device.hub_mesh_override = hub_mesh_overrides.get(coord.device.mac)
        if coord.device.connection is not None:
            coord.device.connection._idle_sec = idle_disconnect
        # Re-apply the interval for the current state so a changed cadence takes
        # effect now (the coordinator re-derives it each poll anyway).
        coord.update_interval = timedelta(
            seconds=poll_watering if coord.device.state.is_watering else poll_idle
        )
    _LOGGER.debug("%s: options applied in place (no reload)", entry.entry_id)
    await _async_sync_devices(hass, entry)


def _record_changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
    keys = (old.keys() | new.keys()) - _VOLATILE_RECORD_FIELDS
    return any(old.get(k) != new.get(k) for k in keys)


async def _async_sync_devices(hass: HomeAssistant, entry: BHyveConfigEntry) -> None:
    """Bring the running devices in line with CONF_DEVICES."""
    runtime = entry.runtime_data
    configured = _configured_records(entry)
    if any(
        _record_changed(runtime.records[cid], configured[cid])
        for cid in configured.keys() & runtime.records.keys()
    ):
        _LOGGER.debug("%s: a device record changed; reloading", entry.entry_id)
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return

    removed = runtime.records.keys() - configured.keys()
    for cid in removed:
        runtime.records.pop(cid)
        coord = runtime.coordinators.pop(cid, None)
        if coord is not None:
            _LOGGER.debug("%s: removing device %s", entry.entry_id, coord.device.name)
            await coord.device.async_unload()
            await coord.async_shutdown()
    _purge_unconfigured_devices(hass, entry, set(configured))
    async_clear_device_issues(hass, removed)

    new_records = [r for cid, r in configured.items() if cid not in runtime.records]
    added = _add_devices(hass, entry, new_records)
    async_sync_device_issues(hass, entry)
    if added:
        _LOGGER.debug(
            "%s: adding %s without a reload",
            entry.entry_id, ", ".join(c.device.name for c in added),
        )
        runtime.async_announce(added)
        _start_first_polls(hass, entry, added)
