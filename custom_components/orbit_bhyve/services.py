"""Integration actions (services).

Registered once from async_setup, not per entry, so they exist (and validate
their targets) even while no entry is loaded. Every handler resolves its
target against the LOADED entries and raises a translated
ServiceValidationError / HomeAssistantError instead of logging and returning.

Handlers take `hass` through functools.partial rather than ServiceCall.hass,
which only exists from HA 2025.1 (hacs.json declares 2024.6).
"""
from __future__ import annotations

import logging
from functools import partial
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    # Newer Home Assistant swaps voluptuous for probatio at import time
    # (homeassistant.install_as_voluptuous), so that's what these schemas
    # really are there. Older releases import plain voluptuous.
    import probatio as vol
else:
    import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import async_get_platforms

from .connection import BHyveBleConnection
from .const import CONF_EMAIL, CONF_PASSWORD, DOMAIN
from .coordinator import (
    BHyveConfigEntry,
    BHyveDeviceCoordinator,
    loaded_coordinators,
    loaded_entries,
)
from .devices.base import (
    PROGRAM_SLOTS,
    SLOT_LETTERS,
    ProgramSpec,
    ProgramSummary,
    parse_start_minutes,
    validate_program_name,
)
from .devices.protobuf import BHyveProtobufDevice
from .entity import BLE_ERRORS, async_ble_action
from .recovery import async_start_recovery_by_address
from .refresh import async_refresh_entry
from .valve import BHyveZoneValve

_LOGGER = logging.getLogger(__name__)

_WEEKDAY_BITS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}

SERVICE_REFRESH_DEVICES = "refresh_devices"
SERVICE_START_WATERING = "start_watering"
SERVICE_STOP_ALL = "stop_all"
SERVICE_PROBE_MAGIC = "probe_magic"
SERVICE_PROBE_STATUS = "probe_status"
SERVICE_PROBE_SEND = "probe_send"
SERVICE_SET_PROGRAM = "set_program"
SERVICE_DELETE_PROGRAM = "delete_program"
SERVICE_GET_PROGRAM = "get_program"
SERVICE_RECOVER_FIRMWARE = "recover_firmware"

_MAC_SCHEMA = vol.All(cv.string, vol.Match(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$"))


def _protobuf_coordinators_for_call(
    hass: HomeAssistant, call: ServiceCall
) -> list[BHyveDeviceCoordinator]:
    """Resolve the targeted device_id(s) to protobuf-family coordinators.

    Program services target a device; map its registry id -> our cloud_id (the
    device_info identifier) -> coordinator. Non-protobuf targets (hub/mesh) are
    skipped — programs are a protobuf-family capability. Raises when nothing
    matches, so a typo'd or mesh-only target fails loudly."""
    device_ids = call.data.get("device_id", [])
    if isinstance(device_ids, str):
        device_ids = [device_ids]
    reg = dr.async_get(hass)
    wanted_cloud_ids: set[str] = set()
    for did in device_ids:
        entry = reg.async_get(did)
        if entry is None:
            continue
        wanted_cloud_ids |= {ident[1] for ident in entry.identifiers if ident[0] == DOMAIN}
    coords = [
        coord
        for coord in loaded_coordinators(hass)
        if coord.device.cloud_id in wanted_cloud_ids
        and isinstance(coord.device, BHyveProtobufDevice)
    ]
    if not coords:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="no_program_device"
        )
    return coords


def _spec_from_call(call: ServiceCall) -> ProgramSpec:
    """Build a ProgramSpec from the set_program service data. Zones are given in
    MINUTES (user-friendly) and start times as HH:MM, both mapped to the wire's
    0-indexed stations / seconds / minutes-from-midnight."""
    slot = PROGRAM_SLOTS[call.data["slot"].upper()]
    day_mode = call.data["day_mode"]
    weekday_mask = None
    if day_mode == "weekdays":
        days = call.data.get("weekdays") or []
        weekday_mask = 0
        for d in days:
            weekday_mask |= 1 << _WEEKDAY_BITS[d[:3].lower()]
        if not weekday_mask:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="weekdays_required"
            )
    elif day_mode == "interval" and not call.data.get("interval_days"):
        # Symmetric with the weekdays check: don't let a missing interval_days
        # silently fall back to every-1-day in _build_program_pb.
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="interval_days_required"
        )
    try:
        start_mins = [parse_start_minutes(tok) for tok in call.data["start_times"]]
        name = validate_program_name(call.data.get("name", ""))
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_program",
            translation_placeholders={"error": str(err)},
        ) from err
    zones: list[tuple[int, int]] = []
    for z in call.data["zones"]:
        zones.append((int(z["zone"]) - 1, int(z["minutes"]) * 60))
    return ProgramSpec(
        slot=slot,
        day_mode=day_mode,
        weekday_mask=weekday_mask,
        interval_days=call.data.get("interval_days"),
        interval_anchor=call.data.get("interval_anchor"),
        start_mins=tuple(start_mins),
        zones=tuple(zones),
        name=name,
        budget=int(call.data.get("budget", 100)),
        enabled=bool(call.data.get("enabled", False)),
    )


def _summary_to_dict(summary: ProgramSummary) -> dict[str, Any]:
    """A JSON-serializable view of a decoded program slot for the get_program
    service response (zones back to 1-indexed, run time in minutes)."""
    if summary.empty:
        return {"slot": SLOT_LETTERS.get(summary.slot, summary.slot), "empty": True}
    return {
        "slot": SLOT_LETTERS.get(summary.slot, summary.slot),
        "empty": False,
        "enabled": summary.enabled,
        "name": summary.name,
        "day_mode": summary.day_mode,
        "weekday_mask": summary.weekday_mask,
        "interval_days": summary.interval_days,
        "interval_anchor": summary.interval_anchor,
        "start_times": [f"{m // 60:02d}:{m % 60:02d}" for m in summary.start_mins],
        "zones": [{"zone": sid + 1, "minutes": round(sec / 60, 2)} for sid, sec in summary.zones],
        "budget": summary.budget,
    }


def _connection_for_mac(hass: HomeAssistant, mac: str) -> BHyveBleConnection:
    """The BLE connection of the configured device at `mac`, for the debug probes."""
    for coord in loaded_coordinators(hass):
        if (coord.device.mac or "").upper() != mac:
            continue
        if coord.device.connection is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="device_not_connectable",
                translation_placeholders={"mac": mac},
            )
        return coord.device.connection
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="device_not_found",
        translation_placeholders={"mac": mac},
    )


async def _async_refresh_devices(hass: HomeAssistant, call: ServiceCall) -> None:
    wanted = call.data.get("config_entry_id")
    entries = [
        cast(BHyveConfigEntry, entry)
        for entry in hass.config_entries.async_entries(DOMAIN)
    ]
    if wanted:
        wanted_ids = set(wanted)
        entries = [e for e in entries if e.entry_id in wanted_ids]
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_entry_match",
                translation_placeholders={"entry_ids": ", ".join(sorted(wanted_ids))},
            )
    for entry in entries:
        await async_refresh_entry(hass, entry)


async def _async_start_watering(hass: HomeAssistant, call: ServiceCall) -> None:
    # No duration falls through to the valve's own default: the timer's
    # Watering duration number, which starts at the Default watering duration
    # option.
    duration: int | None = call.data.get("duration")
    wanted: list[str] = call.data.get("entity_id", [])
    found: set[str] = set()
    for platform in async_get_platforms(hass, DOMAIN):
        if platform.domain != "valve":
            continue
        for entity in list(platform.entities.values()):
            if isinstance(entity, BHyveZoneValve) and entity.entity_id in wanted:
                found.add(entity.entity_id)
                await entity.async_open_valve(duration=duration)
    if missing := [eid for eid in wanted if eid not in found]:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_a_valve",
            translation_placeholders={"entity_ids": ", ".join(missing)},
        )


async def _async_stop_all(hass: HomeAssistant, call: ServiceCall) -> None:
    """Stop every device, then report the ones that failed. One unreachable
    timer must not stop the rest from being told to stop."""
    failed: list[str] = []
    for coord in loaded_coordinators(hass):
        if coord.device.connection is None:
            continue
        try:
            ok = await coord.device.stop_watering()
        except BLE_ERRORS as err:
            _LOGGER.warning("stop_all on %s: %s", coord.device.name, err)
            ok = False
        except Exception:
            # Anything else (a decode bug in one model's stop path) still
            # mustn't leave the timers after it running.
            _LOGGER.exception("stop_all on %s failed", coord.device.name)
            ok = False
        if not ok:
            failed.append(coord.device.name)
    if failed:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="stop_all_failed",
            translation_placeholders={"names": ", ".join(failed)},
        )


async def _async_probe_magic(hass: HomeAssistant, call: ServiceCall) -> None:
    """Debug-only: override frame_magic + trailer_const on a device's
    BLE connection and force-disconnect so the next command goes through
    a fresh handshake using the new values. Used to test whether fw0041
    devices use a different inner-protocol magic byte (e.g. 0x11) than
    fw0085's 0x10. Persists only until HA restart."""
    mac = call.data["mac"].upper()
    magic = int(call.data["magic"]) & 0xFF
    conn = _connection_for_mac(hass, mac)
    _LOGGER.warning(
        "probe_magic: %s magic 0x%02x→0x%02x, trailer 0x%02x→0x%02x; forcing reconnect",
        mac, conn._frame_magic, magic, conn._trailer_const, magic,
    )
    conn._frame_magic = magic
    conn._trailer_const = magic
    await async_ble_action(mac, "probe_magic", conn.disconnect())


async def _async_probe_status(hass: HomeAssistant, call: ServiceCall) -> None:
    """Force a fresh BLE connect + 7-step init on the named device, no
    actuation. connection._on_notify already decrypts and logs every
    plaintext at INFO, so the captured init responses land in
    `docker logs hass`. Used to gather data for offline byte-by-byte
    battery decoding."""
    mac = call.data["mac"].upper()
    conn = _connection_for_mac(hass, mac)
    _LOGGER.warning("probe_status: %s — forcing reconnect", mac)
    await async_ble_action(mac, "probe_status", conn.disconnect())
    await async_ble_action(mac, "probe_status", conn.ensure_connected())


async def _async_probe_send(hass: HomeAssistant, call: ServiceCall) -> None:
    """Debug-only: send an arbitrary inner-plaintext frame to a device and
    let _on_notify decrypt+log the replies. For reverse-engineering — e.g.
    a protobuf getDeviceInfo query to the quad. The `plaintext` hex is the
    inner frame (for HT34A: AA775A0F + len + 00 + protobuf + CRC16);
    connection.encrypt() adds the [magic][len]..[trailer] wrapper. Optional
    `magic` overrides frame_magic/trailer_const (forces a reconnect). A
    reply that decodes is logged as 'notif pt=...'; one with a mismatched
    magic logs 'notif decrypt failed: bad frame magic raw=...', which
    reveals the device's actual magic byte."""
    mac = call.data["mac"].upper()
    try:
        plaintext = bytes.fromhex(call.data["plaintext"])
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="invalid_hex"
        ) from err
    magic = call.data.get("magic")
    drain = int(call.data.get("drain_ms", 2000))
    conn = _connection_for_mac(hass, mac)
    if magic is not None:
        m = int(magic) & 0xFF
        _LOGGER.warning("probe_send: %s magic->0x%02x; reconnecting", mac, m)
        conn._frame_magic = m
        conn._trailer_const = m
        await async_ble_action(mac, "probe_send", conn.disconnect())
    _LOGGER.warning("probe_send: %s -> %s", mac, plaintext.hex())
    notifs = await async_ble_action(mac, "probe_send", conn.send(plaintext, drain_ms=drain))
    _LOGGER.warning("probe_send: %s got %d notification(s)", mac, len(notifs))


async def _async_set_program(hass: HomeAssistant, call: ServiceCall) -> None:
    coords = _protobuf_coordinators_for_call(hass, call)
    spec = _spec_from_call(call)
    unconfirmed: list[str] = []
    for coord in coords:
        device = coord.device
        assert isinstance(device, BHyveProtobufDevice)
        ok = await async_ble_action(device.name, "set_program", device.set_program(spec))
        await coord.async_request_refresh()
        if not ok:
            unconfirmed.append(device.name)
    if unconfirmed:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="program_not_confirmed",
            translation_placeholders={
                "names": ", ".join(unconfirmed),
                "slot": str(call.data["slot"]).upper(),
            },
        )


async def _async_delete_program(hass: HomeAssistant, call: ServiceCall) -> None:
    coords = _protobuf_coordinators_for_call(hass, call)
    slot = PROGRAM_SLOTS[call.data["slot"].upper()]
    unconfirmed: list[str] = []
    for coord in coords:
        device = coord.device
        assert isinstance(device, BHyveProtobufDevice)
        ok = await async_ble_action(device.name, "delete_program", device.delete_program(slot))
        await coord.async_request_refresh()
        if not ok:
            unconfirmed.append(device.name)
    if unconfirmed:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="program_not_confirmed",
            translation_placeholders={
                "names": ", ".join(unconfirmed),
                "slot": str(call.data["slot"]).upper(),
            },
        )


async def _async_get_program(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coords = _protobuf_coordinators_for_call(hass, call)
    slot_filter = call.data.get("slot")
    result: dict[str, Any] = {}
    for coord in coords:
        device = coord.device
        assert isinstance(device, BHyveProtobufDevice)
        try:
            programs = await device.get_programs()
        except BLE_ERRORS as err:
            # On-demand read over a marginal BLE link: surface a clean HA error
            # instead of a raw BleakError to the service caller (mirrors the write
            # path's _ble_write_guard).
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="program_read_failed",
                translation_placeholders={"name": device.name, "error": str(err)},
            ) from err
        # get_programs() already refreshed state.programs over its own ephemeral
        # session; push that to the entities without a second BLE connect (a
        # full async_request_refresh would re-poll the device for a read-only call).
        coord.async_set_updated_data(device.state)
        slots = programs
        if slot_filter:
            sid = PROGRAM_SLOTS[slot_filter.upper()]
            slots = {sid: programs[sid]} if sid in programs else {}
        # Key by the device MAC (unique) with a name field, so two same-named
        # devices can't clobber each other in the response.
        result[device.mac] = {
            "name": device.name,
            "programs": [_summary_to_dict(programs[sid]) for sid in sorted(slots)],
        }
    return {"devices": result}


async def _async_recover_firmware(hass: HomeAssistant, call: ServiceCall) -> None:
    entries = [
        e for e in loaded_entries(hass)
        if e.data.get(CONF_EMAIL) and e.data.get(CONF_PASSWORD)
    ]
    wanted = call.data.get("config_entry_id")
    if wanted:
        entries = [e for e in entries if e.entry_id == wanted]
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="no_firmware_account"
        )
    # The firmware endpoint is per hardware model, so any account works.
    async_start_recovery_by_address(hass, entries[0], call.data["address"])


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register every orbit_bhyve action."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_DEVICES,
        partial(_async_refresh_devices, hass),
        # Optional target; omitting it keeps the historical all-entries
        # behaviour so existing automations don't change meaning.
        schema=vol.Schema({
            vol.Optional("config_entry_id"): vol.All(cv.ensure_list, [cv.string]),
        }),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_START_WATERING,
        partial(_async_start_watering, hass),
        schema=vol.Schema({
            vol.Required("entity_id"): cv.entity_ids,
            vol.Optional("duration"):
                vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
        }),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_STOP_ALL, partial(_async_stop_all, hass), schema=vol.Schema({}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PROBE_MAGIC,
        partial(_async_probe_magic, hass),
        schema=vol.Schema({
            vol.Required("mac"): str,
            vol.Required("magic"): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
        }),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PROBE_STATUS,
        partial(_async_probe_status, hass),
        schema=vol.Schema({vol.Required("mac"): str}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PROBE_SEND,
        partial(_async_probe_send, hass),
        schema=vol.Schema({
            vol.Required("mac"): str,
            vol.Required("plaintext"): str,
            vol.Optional("magic"): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
            vol.Optional("drain_ms", default=2000):
                vol.All(vol.Coerce(int), vol.Range(min=100, max=10000)),
        }),
    )

    # ─── Watering programs (protobuf family: HT34A / HT25G2) ──────────────────

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_PROGRAM,
        partial(_async_set_program, hass),
        schema=vol.Schema({
            vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
            vol.Required("slot"): vol.In(list(PROGRAM_SLOTS)),
            vol.Required("day_mode"): vol.In(["weekdays", "interval", "odd", "even", "once"]),
            vol.Optional("weekdays"): vol.All(cv.ensure_list, [vol.In(list(_WEEKDAY_BITS))]),
            vol.Optional("interval_days"): vol.All(vol.Coerce(int), vol.Range(min=1, max=31)),
            vol.Optional("interval_anchor"): cv.string,
            vol.Required("start_times"): vol.All(cv.ensure_list, [cv.string]),
            vol.Required("zones"): vol.All(cv.ensure_list, [vol.Schema({
                vol.Required("zone"): vol.All(vol.Coerce(int), vol.Range(min=1, max=16)),
                vol.Required("minutes"): vol.All(vol.Coerce(int), vol.Range(min=1, max=1440)),
            })]),
            vol.Optional("name", default=""): cv.string,
            vol.Optional("budget", default=100): vol.All(vol.Coerce(int), vol.Range(min=0, max=300)),
            vol.Optional("enabled", default=False): cv.boolean,
        }),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DELETE_PROGRAM,
        partial(_async_delete_program, hass),
        schema=vol.Schema({
            vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
            vol.Required("slot"): vol.In(list(PROGRAM_SLOTS)),
        }),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_PROGRAM,
        partial(_async_get_program, hass),
        schema=vol.Schema({
            vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("slot"): vol.In(list(PROGRAM_SLOTS)),
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RECOVER_FIRMWARE,
        partial(_async_recover_firmware, hass),
        schema=vol.Schema({
            vol.Required("address"): _MAC_SCHEMA,
            vol.Optional("config_entry_id"): cv.string,
        }),
    )
