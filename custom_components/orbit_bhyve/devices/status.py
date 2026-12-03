"""Protobuf-family RX status decode (HT34A / HT25G2).

Ported from our standalone CLI's proven decoder (`scripts/bhyve.py`,
`extract_status`) — hardware-validated against fw0107 (XD) and fw0111
(Gen2). The device→host notification is an inner message
`AA 77 5A 0F | payload_len | 00 | protobuf | CRC16-CCITT`; we parse the
protobuf for battery mV and run-state.

The CRC check is load-bearing here: a notification decrypted with a
desynced RX counter yields garbage that fails CRC, so consuming only
CRC-valid frames keeps a momentary counter desync from poisoning state.
"""
from __future__ import annotations

import logging
import struct
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, NamedTuple

from .base import DeviceInfoReport, FaultStatus, ProgramSummary

if TYPE_CHECKING:
    from .protobuf import BHyveProtobufDevice

# A decoded protobuf message: (field number, wire type, value). The value is an
# int for varints and the raw bytes for length-delimited / fixed fields, so
# readers check what they got.
PbFields = list[tuple[int, int, Any]]

_LOGGER = logging.getLogger(__name__)

MSG_HEADER = bytes([0xAA, 0x77, 0x5A, 0x0F])

# RX message field numbers (see docs/ble_protocol.md).
RX_F_CLOCK = 7            # wrapper: device clock, Unix epoch seconds
RX_F_STATUS = 16          # device status submessage
RX_F_STATUS_MODE = 1      #   #16.#1: 1=idle, 3=rain-delay, 4=manual running
RX_F_STATUS_RUNECHO = 2   #   #16.#2: active-run echo { #1=mode, #2 { #3 { #1 stationId } } }
RX_F_RUNECHO_MODE = 1     #     #16.#2.#1: timerMode.mode (0=off, 1=auto, 2=manual)
RX_F_RUNECHO_PARAMS = 2   #     #16.#2.#2 manualParams
RX_F_RUNECHO_STATION = 3  #     #16.#2.#2.#3 stationInfo
RX_F_STATION_ID = 1       #     #16.#2.#2.#3.#1: stationId (0-indexed; zone = id + 1)
RX_F_STATUS_PROGRESS = 6  #   #16.#6: run progress (present only while watering)
# HW-verified 2026-07-05 on BOTH a Gen2 (fw0111) and the XD (fw0107): during a live 180s run
# #16.#6.#5 counted down 174->138->102 (once per second) while #16.#6.#7 stayed a constant 180.
# So #5 = remaining, #7 = total — matching knobunc's vendor names (currentTimeRemainingSec /
# totalRunTimeSec). Our earlier decode read #7 as "remaining" and thus reported a static total;
# that mislabel — not firmware — was the "static remaining" the auto-close drift-guard papered over.
RX_F_PROGRESS_REMAINING = 5  # #16.#6.#5: seconds remaining in the active run (counts down)
RX_F_PROGRESS_TOTAL = 7      # #16.#6.#7: total run-time seconds (constant during the run)
RX_F_PROGRESS_STATION = 4    # #16.#6.#4: currentStationId — the running station (HW-verified
                             #   2026-07-05: zone 3 -> 2). Shallow equivalent of #16.#2.#2.#3.#1.
RX_F_STATUS_RAINDELAY = 13  # #16.#13: rain-delay block { #1=min, #3=expiry, #4=on }
RX_F_RD_MINUTES = 1       #   #16.#13.#1: rain-delay minutes
RX_F_RD_EXPIRY = 3        #   #16.#13.#3: rain-delay expiry, Unix epoch seconds
RX_F_RD_ENABLED = 4       #   #16.#13.#4: rain-delay flag (knobunc: delayType enum, not a bool;
                          #     any nonzero value = a delay is set). Often absent on a bare clear.
RX_F_STATUS_BATT = 14     #   #16.#14: battery block { #3 = mV }
RX_F_BATT_MV = 3          #   battery millivolts (#16.#14.#3 or #46.#3)
RX_F_BATT_PCT = 2         #   #16.#14.#2 / #46.#2 batteryLevelPercent (device's own gauge; app schema,
                          #     not yet observed populated)
RX_F_BATT_EXTERNAL = 4    #   #16.#14.#4 / #46.#4 externallyPowered (bool; omitted when false)
RX_F_STATUS_SENSORS = 17  #   #16.#17: sensors { repeated #1 SensorInfo { #1 type, #2 rainSensor
                          #     { #1 status }, #3 sensorId } } (app schema; not yet observed)
_SI_RAIN = 2              #     SensorInfo.#2 rainSensor
RAIN_SENSOR_STATES = {0: "disabled", 1: "not_raining", 2: "raining"}  # RainSensor.Status
RX_F_BATTERY_REPORT = 46  # standalone battery report { #3 = mV }
RX_F_WATERING = 59        # flow sensor data (knobunc: FlowSensorData). Gen2 only; XD emits none.
RX_F_WATERING_ACTIVE = 1  #   #59.#1: knobunc currentFlowRateFrequency_Hz — ~0 when no water moving,
                          #     so we use it as a "water currently flowing" signal (not "valve open").
RX_F_FLOW_TOTAL = 3       #   #59.#3: knobunc currentCycleVolumeTicks — CUMULATIVE per-run counter (gpm
                          #     = its slope).
RX_F_FLOW_RATE_GPM = 4    #   #59.#4: knobunc currentFlowRateGpm — float32 (wire 5). Never yet observed
                          #     populated on fw0111. Like the app, read_flow prefers it over the
                          #     #59.#3 slope when present (protobuf._pick_flow_gpm); it also feeds
                          #     the disabled-by-default "Flow rate (device)" sensor.
RX_F_FLOW_VOLUME_GAL = 5  #   #59.#5: currentCycleVolumeGal — float32 (wire 5), app schema. Not yet
                          #     observed populated; preferred over #3 ticks when present.

# App flow math (B-hyve app `ht_hz->gpm` / `ht_ticks->gallons`, decompiled bundle
# L981000-981012; static analysis, not hardware-verified). The app prefers the
# device's own #59.#4 gpm and falls back to this line from the #59.#1 frequency.
APP_GPM_PER_HZ = 0.1310135205953254
APP_GPM_OFFSET = 0.3840268315690179
APP_GAL_PER_TICK = 0.00228498  # ~437.6 ticks/gal; our bucket calibration measured ~433
RX_F_WATERING_STATUS = 30  # WateringStatus notification { #1 = status enum } — the "stop ack"
RX_F_WSTATUS_CODE = 1      #   #30.#1: 1=complete, 2=inProgress, 3=pumpDelay, 4=stationComplete,
                           #   5=stationDelay, 6=programPreDelay, 7=programPostDelay
                           #   (enum per knobunc's PROTOCOL_SPEC; 1=complete corroborated by our
                           #   own stop reply #30{#1=1}). Terminal/absent => not watering.
RX_WSTATUS_ACTIVE = (2, 3, 5, 6, 7)  # in-progress + delay states = a run is still active
RX_F_STATUS_NEXTSTART_FLAGS = 9   # #16.#9: nextStartProgramFlags (slot bitmask, A=bit0)
RX_F_STATUS_NEXTSTART = 10        # #16.#10: nextStartTimeSecEpochUTC
RX_F_STATUS_FAULT = 7     # #16.#7: faultStatus block (OrbitPbApi_FaultStatus,
                          #   ble-messages.md "Nested: OrbitPbApi_FaultStatus"). A healthy
                          #   status carries it EMPTY (`3a 00`, per the captured idle
                          #   example) = "no faults"; protobuf omits false bools, so any
                          #   absent field inside the block is False. Fields:
_FLT_PUMP = 1             #   #16.#7.#1  pumpFault (bool)
_FLT_STATIONS_LO = 2      #   #16.#7.#2  stationFaultFlags_0_31
_FLT_STATIONS_HI = 3      #   #16.#7.#3  stationFaultFlags_32_63
_FLT_VBOOST = 4           #   #16.#7.#4  voltageBoostCircuitFail (bool)
_FLT_OFF_FLOW = 5         #   #16.#7.#5  valveOffFlowDetected (bool) — leak while closed
_FLT_NO_FLOW = 6          #   #16.#7.#6  valveOnNoFlowDetected (bool)
_FLT_LOW_FLOW = 7         #   #16.#7.#7  valveLowFlowDetected (bool)
_FLT_HIGH_FLOW = 8        #   #16.#7.#8  valveHighFlowDetected (bool)
_FLT_ACCESSORY = 9        #   #16.#7.#9  smartAccessoryFaultFlags
_FLT_BATTERY = 10         #   #16.#7.#10 batteryFault (bool)

# --- watering-program (#19 WateringProgram) decode ------------------------
# Field numbers inside a #19 body. Exactly one day-mode field is present.
RX_F_PROGRAM = 19          # #19 setProgramSchedule / connect-burst program body
_PRG_SLOT = 1              # #19.#1: slot (A=1 .. F=6)
_PRG_NOTSET = 2            # #19.#2: programTypeNotSet (present -> empty slot)
_DM_WEEKDAYS = 3          # #19.#3 weekdays { #1 dayFlags }  bit0=Sun .. bit6=Sat
_DM_INTERVAL = 4          # #19.#4 interval { #1 intervalDays, #2 anchorIso }
_DM_ODD = 5              # #19.#5 odd {} empty marker
_DM_EVEN = 6             # #19.#6 even {} empty marker
_DM_RUNONCE = 7          # #19.#7 runOnce { #1 programFlags }
_PRG_START = 8            # #19.#8 repeated start-times (mins-from-midnight; echoed PACKED)
_PRG_ZONES = 9           # #19.#9 repeated StationInfo { #1 stationId(0-idx), #2 runTimeSec }
_PRG_BUDGET = 10         # #19.#10 seasonal budget %
_PRG_NAME = 17           # #19.#17 name (UTF-8)
RX_F_ACTIVE_PROGRAMS = 20  # #20 setActivePrograms { #1 activeProgramFlags bitmask }
_AP_FLAGS = 1              # #20.#1 activeProgramFlags

# --- #23 DeviceInfo (reply to #22 getDeviceInfo; app schema, not HW-verified) ---
RX_F_DEVICE_INFO = 23
_DI_NUM_STATIONS = 1       # #23.#1 numStations (int32)
_DI_HW_VERSION = 2         # #23.#2 hwVersion (string)
_DI_FW_VERSION = 3         # #23.#3 fwVersion (string)
_DI_BOOTLOADER = 11        # #23.#11 bootloaderVersion
_DI_BLE_BOOTLOADER = 14    # #23.#14 bleBootloaderVersion
_DI_BLE_APP = 15           # #23.#15 bleAppVersion


def _crc16_ccitt(data: bytes | bytearray, init: int = 0) -> int:
    crc = init
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def _read_varint(data: bytes | bytearray, i: int) -> tuple[int | None, int]:
    shift = 0
    result = 0
    while i < len(data):
        b = data[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, i
        shift += 7
    return None, i


def pb_parse(data: bytes | bytearray) -> PbFields | None:
    """Parse protobuf to a list of (field, wire, value), or None if malformed."""
    fields: PbFields = []
    i = 0
    while i < len(data):
        tag, i = _read_varint(data, i)
        if tag is None:
            return None
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            val, i = _read_varint(data, i)
            if val is None:
                return None
            fields.append((field, wire, val))
        elif wire == 2:
            ln, i = _read_varint(data, i)
            if ln is None or i + ln > len(data):
                return None
            fields.append((field, wire, data[i:i + ln]))
            i += ln
        elif wire == 5:
            if i + 4 > len(data):
                return None
            fields.append((field, wire, data[i:i + 4]))
            i += 4
        elif wire == 1:
            if i + 8 > len(data):
                return None
            fields.append((field, wire, data[i:i + 8]))
            i += 8
        else:
            return None  # groups / unknown wire types
    return fields


def decode_inner(pt: bytes | bytearray) -> bytes | None:
    """Validate the inner message CRC and return its protobuf, or None."""
    if len(pt) < 6 or pt[:4] != MSG_HEADER:
        return None
    payload_len = pt[4]
    pb_end = 4 + payload_len
    if payload_len < 2 or pb_end + 2 > len(pt):
        return None
    protobuf = bytes(pt[6:pb_end])
    crc_rx = struct.unpack("<H", pt[pb_end:pb_end + 2])[0]
    if crc_rx != _crc16_ccitt(pt[:pb_end], 0):
        return None
    return protobuf


def _pb_field(fields: PbFields | None, num: int) -> Any:
    for field, _wire, val in fields or ():
        if field == num:
            return val
    return None


def _pb_path(fields: PbFields | None, *nums: int) -> Any:
    """Walk nested length-delimited submessages by field number, returning the
    final field's value (or None if any hop is missing / not a submessage)."""
    cur = fields
    for n in nums[:-1]:
        blob = _pb_field(cur, n)
        if not isinstance(blob, (bytes, bytearray)):
            return None
        cur = pb_parse(blob)
    return _pb_field(cur, nums[-1])


def _pb_subfield(fields: PbFields | None, outer: int, inner: int) -> Any:
    return _pb_path(fields, outer, inner)


class DeviceStatus(NamedTuple):
    run_state: int | None        # #16.#1: 1=idle, 3=rain-delay, 4=running
    is_watering: bool | None     # derived from #16.#1 / #59.#1
    battery_mv: int | None       # #16.#14.#3 or standalone #46.#3
    device_clock: int | None = None        # #7 device clock, Unix epoch seconds
    active_station: int | None = None      # #16.#6.#4 (fallback #16.#2.#2.#3.#1), 0-indexed (zone = +1)
    seconds_remaining: int | None = None   # #16.#6.#5 (counts down), present only while watering
    flow_total: int | None = None          # #59.#3 cumulative volume counter (Gen2)
    flow_rate_gpm: float | None = None     # #59.#4 device-reported gpm float32 (unconfirmed)
    rain_delay_minutes: int | None = None  # #16.#13.#1
    rain_delay_expiry: int | None = None   # #16.#13.#3, Unix epoch seconds
    rain_delay_active: bool | None = None  # #16.#13.#4
    controller_mode: int | None = None     # #16.#2.#1 timerMode.mode: 0=off, 1=auto, 2=manual
    next_start_flags: int | None = None    # #16.#9 nextStartProgramFlags (slot bitmask, A=bit0)
    next_start_epoch: int | None = None    # #16.#10 nextStartTimeSecEpochUTC
    faults: FaultStatus | None = None      # #16.#7 faultStatus; None = block absent
    flow_hz: int | None = None             # #59.#1 Hz; 0 when a #59 omits it, None = no #59
    flow_volume_gal: float | None = None   # #59.#5 device-reported cycle gallons (unconfirmed)
    rain_sensor: str | None = None         # #16.#17 rain sensor status (RAIN_SENSOR_STATES); None = not reported
    battery_pct_device: int | None = None  # #16.#14.#2 / #46.#2 device-reported battery percent
    externally_powered: bool | None = None  # #16.#14.#4 / #46.#4; None = no battery block


def _rain_sensor_status(sensors: bytes | bytearray) -> str | None:
    """The rain-sensor status from a #16.#17 sensors block, or None if it lists no
    rain sensor. A rainSensor block with its status omitted is 0 = disabled."""
    for num, _wire, entry in pb_parse(sensors) or ():
        if num != 1 or not isinstance(entry, (bytes, bytearray)):
            continue
        ef = pb_parse(entry)
        rain = _pb_field(ef, _SI_RAIN)
        if isinstance(rain, (bytes, bytearray)):
            return RAIN_SENSOR_STATES.get(_pb_field(pb_parse(rain), 1) or 0)
    return None


def app_flow_gpm(device_gpm: float | None, hz: int | None) -> float | None:
    """The app's flow rate: the device's #59.#4 gpm when populated, otherwise its
    linear fit from the #59.#1 frequency (0 Hz -> 0 gpm). None when neither is
    known (no #59 seen)."""
    if device_gpm is not None:
        return device_gpm
    if hz is None:
        return None
    if hz <= 0:
        return 0.0
    return round(APP_GPM_PER_HZ * hz + APP_GPM_OFFSET, 2)


def flow_gallons(
    volume_gal: float | None, ticks: int | None, counts_per_gallon: float | None = None
) -> float | None:
    """Cycle volume: the device's #59.#5 gallons when populated, otherwise #59.#3
    ticks converted with `counts_per_gallon` (the user's Flow calibration option,
    so the volume and the slope gauge agree); the app's fixed 0.00228498 gal/tick
    when no calibration is given."""
    if volume_gal is not None:
        return volume_gal
    if ticks is None:
        return None
    if counts_per_gallon and counts_per_gallon > 0:
        return round(ticks / counts_per_gallon, 3)
    return round(ticks * APP_GAL_PER_TICK, 3)


def extract_status(protobuf: bytes) -> DeviceStatus:
    top = pb_parse(protobuf)
    if top is None:
        return DeviceStatus(None, None, None)

    run_state = battery_mv = is_watering = seconds_remaining = None
    active_station = rd_minutes = rd_expiry = rd_active = None
    controller_mode = next_start_flags = next_start_epoch = faults = None
    rain_sensor = None

    device_clock = _pb_field(top, RX_F_CLOCK)     # #7 wrapper field
    status = _pb_field(top, RX_F_STATUS)          # #16 submessage
    if isinstance(status, (bytes, bytearray)):
        sfields = pb_parse(status)
        run_state = _pb_field(sfields, RX_F_STATUS_MODE)
        battery_mv = _pb_subfield(sfields, RX_F_STATUS_BATT, RX_F_BATT_MV)
        # Controller mode (#16.#2.#1) + the next scheduled program run (#16.#9/#10).
        controller_mode = _pb_path(sfields, RX_F_STATUS_RUNECHO, RX_F_RUNECHO_MODE)
        next_start_flags = _pb_field(sfields, RX_F_STATUS_NEXTSTART_FLAGS)
        next_start_epoch = _pb_field(sfields, RX_F_STATUS_NEXTSTART)
        # Which zone is running: prefer the shallow #16.#6.#4 (currentStationId,
        # HW-verified), fall back to the deep timerMode path #16.#2.#2.#3.#1.
        active_station = _pb_subfield(sfields, RX_F_STATUS_PROGRESS, RX_F_PROGRESS_STATION)
        if not isinstance(active_station, int):
            active_station = _pb_path(
                sfields, RX_F_STATUS_RUNECHO, RX_F_RUNECHO_PARAMS,
                RX_F_RUNECHO_STATION, RX_F_STATION_ID,
            )
        # Remaining is #16.#6.#5 on both Gen2 and XD (HW-verified 2026-07-05). #16.#6.#7
        # is the constant total, so it must NOT be used as a fallback here.
        seconds_remaining = _pb_subfield(
            sfields, RX_F_STATUS_PROGRESS, RX_F_PROGRESS_REMAINING
        )
        if not isinstance(seconds_remaining, int):
            seconds_remaining = None
        flt = _pb_field(sfields, RX_F_STATUS_FAULT)      # #16.#7
        if isinstance(flt, (bytes, bytearray)):
            # b"" (the healthy `3a 00` empty block) parses to [] → all-False.
            ff = pb_parse(flt)
            faults = FaultStatus(
                pump_fault=bool(_pb_field(ff, _FLT_PUMP)),
                voltage_boost_fail=bool(_pb_field(ff, _FLT_VBOOST)),
                valve_off_flow=bool(_pb_field(ff, _FLT_OFF_FLOW)),
                valve_on_no_flow=bool(_pb_field(ff, _FLT_NO_FLOW)),
                valve_low_flow=bool(_pb_field(ff, _FLT_LOW_FLOW)),
                valve_high_flow=bool(_pb_field(ff, _FLT_HIGH_FLOW)),
                battery_fault=bool(_pb_field(ff, _FLT_BATTERY)),
                station_fault_flags=(_pb_field(ff, _FLT_STATIONS_LO) or 0)
                | ((_pb_field(ff, _FLT_STATIONS_HI) or 0) << 32),
                accessory_fault_flags=_pb_field(ff, _FLT_ACCESSORY) or 0,
            )
        sens = _pb_field(sfields, RX_F_STATUS_SENSORS)   # #16.#17
        if isinstance(sens, (bytes, bytearray)):
            rain_sensor = _rain_sensor_status(sens)
        rd = _pb_field(sfields, RX_F_STATUS_RAINDELAY)   # #16.#13
        if isinstance(rd, (bytes, bytearray)):
            rdf = pb_parse(rd)
            rd_minutes = _pb_field(rdf, RX_F_RD_MINUTES)
            rd_expiry = _pb_field(rdf, RX_F_RD_EXPIRY)
            enabled = _pb_field(rdf, RX_F_RD_ENABLED)
            # A cleared delay echoes a bare #13{#1=0} (no #4), so don't leave
            # active=None there or the clear is dropped — derive it from minutes
            # when #4 is absent.
            if enabled is not None:
                rd_active = bool(enabled)
            elif rd_minutes is not None:
                rd_active = rd_minutes > 0
            else:
                rd_active = None
            # Run-state is authoritative. #16.#13 is NOT cleared when a delay expires —
            # it lingers stale as {#1:mins, #3:<past>, #4:1} (HW-verified 2026-07-05, both
            # families), so the block alone would report a phantom active delay. A
            # run-state other than 3 (rain-delay) means no delay is active, period.
            if run_state is not None and run_state != 3:
                rd_active = False

    if battery_mv is None:                         # standalone #46.#3
        battery_mv = _pb_subfield(top, RX_F_BATTERY_REPORT, RX_F_BATT_MV)

    # Device-reported percent + external power from the same BatteryStatus block
    # (#16.#14, else a standalone #46). Protobuf omits a false #4, so a present
    # block without it means battery-powered.
    battery_pct_device = externally_powered = None
    batt = _pb_path(top, RX_F_STATUS, RX_F_STATUS_BATT)
    if not isinstance(batt, (bytes, bytearray)):
        batt = _pb_field(top, RX_F_BATTERY_REPORT)
    if isinstance(batt, (bytes, bytearray)):
        bf = pb_parse(batt)
        pct = _pb_field(bf, RX_F_BATT_PCT)
        battery_pct_device = pct if isinstance(pct, int) and 0 <= pct <= 100 else None
        externally_powered = bool(_pb_field(bf, RX_F_BATT_EXTERNAL))

    # ONLY #16.#1 run_state drives is_watering — it is authoritative for whether
    # the valve is open. #59.#1 ("water currently flowing") deliberately does NOT
    # touch is_watering: letting a #59 assert "watering" latched HA on when the
    # #16 read was being starved by an active flow subscription, so the valve
    # stayed "open" long after the run ended (hardware, 2026-07-03). #59 now
    # contributes only the flow counter below.
    if run_state is not None:
        is_watering = run_state == 4
    elif _pb_field(top, RX_F_WATERING_STATUS) is not None:
        # A #30 WateringStatus notification (the "stop ack") arrives without a #16.
        # Decode its status enum instead of blindly idling on any #30: terminal
        # states (1=complete, 4=stationComplete) and a bare #30 mean not watering
        # — our observed stop reply is #30{#1=1}=complete — while in-progress/delay
        # states (2,3,5,6,7) mean a run is still active, so we must NOT idle the valve
        # on those. (Enum per knobunc's PROTOCOL_SPEC; the non-terminal codes aren't
        # yet observed here, so this only *refines* the old "any #30 => idle".)
        ws = _pb_subfield(top, RX_F_WATERING_STATUS, RX_F_WSTATUS_CODE)
        is_watering = ws in RX_WSTATUS_ACTIVE
    flow_total = _pb_subfield(top, RX_F_WATERING, RX_F_FLOW_TOTAL)   # #59.#3 cumulative
    # #59.#4 device-reported instantaneous gpm — a float32 (wire 5), which
    # pb_parse returns as the raw 4 bytes.
    flow_rate_gpm = None
    raw_gpm = _pb_subfield(top, RX_F_WATERING, RX_F_FLOW_RATE_GPM)
    if isinstance(raw_gpm, (bytes, bytearray)) and len(raw_gpm) == 4:
        flow_rate_gpm = round(struct.unpack("<f", bytes(raw_gpm))[0], 2)
    # #59.#1 frequency and #59.#5 cycle gallons, for the app's flow math. Protobuf
    # omits a zero #1, so a present #59 without it means 0 Hz.
    flow_hz = flow_volume_gal = None
    if isinstance(_pb_field(top, RX_F_WATERING), (bytes, bytearray)):
        hz = _pb_subfield(top, RX_F_WATERING, RX_F_WATERING_ACTIVE)
        flow_hz = hz if isinstance(hz, int) else 0
        raw_gal = _pb_subfield(top, RX_F_WATERING, RX_F_FLOW_VOLUME_GAL)
        if isinstance(raw_gal, (bytes, bytearray)) and len(raw_gal) == 4:
            flow_volume_gal = round(struct.unpack("<f", bytes(raw_gal))[0], 3)

    return DeviceStatus(
        run_state=run_state,
        is_watering=is_watering,
        battery_mv=battery_mv,
        device_clock=device_clock,
        active_station=active_station,
        seconds_remaining=seconds_remaining,
        flow_total=flow_total,
        flow_rate_gpm=flow_rate_gpm,
        rain_delay_minutes=rd_minutes,
        rain_delay_expiry=rd_expiry,
        rain_delay_active=rd_active,
        controller_mode=controller_mode,
        next_start_flags=next_start_flags,
        next_start_epoch=next_start_epoch,
        faults=faults,
        flow_hz=flow_hz,
        flow_volume_gal=flow_volume_gal,
        rain_sensor=rain_sensor,
        battery_pct_device=battery_pct_device,
        externally_powered=externally_powered,
    )


def extract_device_info(protobuf: bytes) -> DeviceInfoReport | None:
    """Decode a #23 DeviceInfo message, or None if `protobuf` doesn't carry one."""
    blob = _pb_field(pb_parse(protobuf), RX_F_DEVICE_INFO)
    if not isinstance(blob, (bytes, bytearray)):
        return None
    f = pb_parse(blob)
    if f is None:
        return None

    def _str(num: int) -> str | None:
        v = _pb_field(f, num)
        return v.decode(errors="replace") if isinstance(v, (bytes, bytearray)) else None

    def _int(num: int) -> int | None:
        v = _pb_field(f, num)
        return v if isinstance(v, int) else None

    return DeviceInfoReport(
        fw_version=_str(_DI_FW_VERSION),
        hw_version=_str(_DI_HW_VERSION),
        num_stations=_int(_DI_NUM_STATIONS),
        bootloader_version=_int(_DI_BOOTLOADER),
        ble_bootloader_version=_int(_DI_BLE_BOOTLOADER),
        ble_app_version=_int(_DI_BLE_APP),
    )


# --- watering-program decode (multi-frame reads) --------------------------

def _decode_packed_varints(data: bytes | bytearray) -> list[int]:
    """Decode a packed-repeated-varint byte run into a list of ints."""
    out: list[int] = []
    i = 0
    while i < len(data):
        v, i = _read_varint(data, i)
        if v is None:
            break
        out.append(v)
    return out


def parse_program_body(pb: bytes | bytearray) -> ProgramSummary | None:
    """Decode a #19 WateringProgram body -> ProgramSummary (or None if malformed).

    Mirrors the CLI reference (`scripts/bhyve.py::parse_program_body`) byte-for-byte,
    including the read-back quirk that #8 start-times come back as a PACKED repeated
    varint (wire 2) even though we WRITE them as individual varints (HW-confirmed on
    fw0111)."""
    f = pb_parse(pb)
    if f is None:
        return None
    slot = _pb_field(f, _PRG_SLOT)
    empty = isinstance(_pb_field(f, _PRG_NOTSET), (bytes, bytearray))  # #2 present

    day_mode = weekday_mask = interval_days = interval_anchor = None
    wk = _pb_field(f, _DM_WEEKDAYS)
    if isinstance(wk, (bytes, bytearray)):
        day_mode, weekday_mask = "weekdays", _pb_field(pb_parse(wk), 1)
    iv = _pb_field(f, _DM_INTERVAL)
    if isinstance(iv, (bytes, bytearray)):
        ivf = pb_parse(iv)
        day_mode, interval_days = "interval", _pb_field(ivf, 1)
        anchor = _pb_field(ivf, 2)
        if isinstance(anchor, (bytes, bytearray)):
            interval_anchor = anchor.decode(errors="replace")
    if _pb_field(f, _DM_ODD) is not None:
        day_mode = "odd"
    if _pb_field(f, _DM_EVEN) is not None:
        day_mode = "even"
    if _pb_field(f, _DM_RUNONCE) is not None:
        day_mode = "once"

    start_mins: list[int] = []
    for num, wire, v in f:
        if num != _PRG_START:
            continue
        if wire == 0:
            start_mins.append(v)
        elif isinstance(v, (bytes, bytearray)):
            start_mins.extend(_decode_packed_varints(v))

    zones: list[tuple[int, int]] = []
    for num, _wire, v in f:
        if num == _PRG_ZONES and isinstance(v, (bytes, bytearray)):
            zf = pb_parse(v)
            zones.append((_pb_field(zf, 1), _pb_field(zf, 2)))

    name = _pb_field(f, _PRG_NAME)
    if isinstance(name, (bytes, bytearray)):
        name = name.decode(errors="replace")
    return ProgramSummary(
        slot=slot, empty=empty, day_mode=day_mode, weekday_mask=weekday_mask,
        interval_days=interval_days, interval_anchor=interval_anchor,
        start_mins=tuple(start_mins), zones=tuple(zones), name=name,
        budget=_pb_field(f, _PRG_BUDGET),
    )


def split_inner_messages(stream: bytes) -> list[bytes]:
    """Scan a reassembled decrypted byte stream for every CRC-valid inner message,
    returning each one's protobuf. The device packs back-to-back messages
    contiguously (NOT block-padded), so one outer frame is not necessarily one
    message and a message may span frames — this rejoins them from the stream."""
    out: list[bytes] = []
    i = 0
    while i + 6 <= len(stream):
        hdr = stream.find(MSG_HEADER, i)
        if hdr < 0 or hdr + 6 > len(stream):
            break
        payload_len = stream[hdr + 4]
        total = payload_len + 6
        if payload_len < 2 or hdr + total > len(stream):
            break  # incomplete trailing message
        pb = decode_inner(stream[hdr:hdr + total])
        if pb is not None:
            out.append(pb)
        i = hdr + total
    return out


def parse_sync_dump(
    stream: bytes,
) -> tuple[dict[int, ProgramSummary], int | None, DeviceStatus | None]:
    """From a reassembled #10 sync dump (concatenated plaintext), return
    (programs {slot:ProgramSummary}, active_mask int|None, status DeviceStatus|None).
    `enabled` is filled on each program from the #20 bitmask (A=bit0)."""
    programs: dict[int, ProgramSummary] = {}
    active_mask: int | None = None
    status: DeviceStatus | None = None
    for pb in split_inner_messages(stream):
        top = pb_parse(pb)
        if top is None:
            continue
        p19 = _pb_field(top, RX_F_PROGRAM)
        if isinstance(p19, (bytes, bytearray)):
            sch = parse_program_body(p19)
            if sch and sch.slot is not None:
                programs[sch.slot] = sch
        p20 = _pb_field(top, RX_F_ACTIVE_PROGRAMS)
        if isinstance(p20, (bytes, bytearray)):
            active_mask = _pb_field(pb_parse(p20), _AP_FLAGS)
        if isinstance(_pb_field(top, RX_F_STATUS), (bytes, bytearray)):
            status = extract_status(pb)
    if active_mask is not None:
        for sid, sch in programs.items():
            sch.enabled = bool(active_mask & (1 << (sid - 1)))
    return programs, active_mask, status


def apply_status_plaintext(device: BHyveProtobufDevice, pt: bytes) -> None:
    """Plaintext observer for protobuf-family devices: decode a CRC-valid
    status notification and update the device's live battery + watering state.
    Non-status / desynced frames fail CRC and are ignored."""
    protobuf = decode_inner(pt)
    if protobuf is None:
        return
    st = extract_status(protobuf)

    if st.device_clock is not None:
        # Device's own Unix clock — used to anchor the rain-delay absolute expiry
        # (#3) to the device rather than the host, since the device honors #3
        # literally (a host/device skew would otherwise end the delay early/late).
        device.state.device_clock = st.device_clock

    if st.battery_mv is not None and 1500 <= st.battery_mv <= 4000:
        device.battery_mv = st.battery_mv  # battery_pct is a chemistry-aware property

    # Device's own battery gauge / external power (#16.#14.#2/#4) — shown beside,
    # not instead of, the chemistry-aware mV gauge above.
    if st.battery_pct_device is not None:
        device.state.battery_pct_device = st.battery_pct_device
    if st.externally_powered is not None:
        device.state.externally_powered = st.externally_powered

    # Rain sensor status (#16.#17). Kept when a status omits the block, like the
    # fault report below; the Rain sensor entity is created once this is set.
    if st.rain_sensor is not None:
        device.state.rain_sensor = st.rain_sensor

    # Raw cumulative flow counter (#59.#3) — record whenever a #59 carries it,
    # regardless of the flow-active flag, so read_flow can sample its slope even
    # across a momentary #59.#1=0. It's transient; the gauge value is flow_gpm.
    if st.flow_total is not None:
        device.state.flow_total = st.flow_total

    # Device-reported instantaneous gpm (#59.#4) — feeds the diagnostic
    # "Flow rate (device)" sensor; not yet observed populated on hardware.
    if st.flow_rate_gpm is not None:
        device.state.flow_gpm_device = st.flow_rate_gpm
    # #59.#1 Hz / #59.#5 gallons — inputs to the app-style flow math
    # (app_flow_gpm / flow_gallons).
    if st.flow_hz is not None:
        device.state.flow_hz = st.flow_hz
    if st.flow_volume_gal is not None:
        device.state.flow_volume_gal = st.flow_volume_gal

    if st.is_watering is not None:
        device.state.is_watering = st.is_watering
        if hasattr(device, "_status_parsed"):
            device._status_parsed = True
        if st.is_watering:
            # Which zone is running (#16.#2.#2.#3.#1). Without this a poll- or
            # app-discovered run leaves active_zone=None, and every zone entity
            # on a multi-station device (the XD) renders open — not just the one
            # actually watering.
            if st.active_station is not None:
                device.state.active_zone = st.active_station + 1
            if st.seconds_remaining is not None:
                device.state.seconds_remaining = st.seconds_remaining
                # Re-anchor the wall-clock auto-close to the device's own
                # remaining, so a poll-discovered run (program/app/button) gets
                # a live countdown and closes cleanly even between polls.
                # Guard: only ever move expected_off_at EARLIER, never later, so
                # a re-discovered / re-reported run can't keep postponing the
                # close — a wall-clock backstop if the device stops answering
                # mid-run. (#16.#6.#5 counts down correctly on both families, so
                # in steady state new_off_at holds ~constant; the guard just
                # bounds anomalies, not the old #6.#7 static-total mis-read.)
                new_off_at = datetime.now(timezone.utc) + timedelta(seconds=st.seconds_remaining)
                if (
                    device.state.expected_off_at is None
                    or new_off_at < device.state.expected_off_at - timedelta(seconds=15)
                ):
                    device.state.expected_off_at = new_off_at
        else:
            device.state.active_zone = None
            device.state.seconds_remaining = None
            device.state.flow_total = None
            device.state.flow_gpm = 0.0  # valve closed → no flow
            device.state.flow_gpm_device = None
            device.state.flow_hz = None
            device.state.flow_volume_gal = None
            device.state.started_at = None
            device.state.expected_off_at = None

    if st.rain_delay_active is not None:
        if st.rain_delay_active and st.rain_delay_minutes:
            device.state.rain_delay_minutes = st.rain_delay_minutes
            device.state.rain_delay_ends = (
                datetime.fromtimestamp(st.rain_delay_expiry, tz=timezone.utc)
                if st.rain_delay_expiry
                else None
            )
        else:
            device.state.rain_delay_minutes = 0
            device.state.rain_delay_ends = None
    elif st.run_state is not None and st.run_state != 3:
        # Run-state says not rain-delayed and this status carried no #16.#13 block.
        # (When a block IS present, extract_status already forces rain_delay_active
        # False for run-state != 3 — the device does NOT clear #16.#13 on expiry, it
        # lingers stale.) Clear any stale value so the number / "ends" don't linger
        # after expiry (the "7 hours ago" bug).
        device.state.rain_delay_minutes = 0
        device.state.rain_delay_ends = None

    # Fault report (#16.#7) — the Problem / Leak binary sensors read this.
    # Present-but-empty decodes to the all-False report (all-clear); a status
    # WITHOUT the block keeps the last-known report rather than clearing it —
    # absence means "no fault report in this frame", not "faults gone" (unlike
    # #16.#13, there is no evidence the device ever drops #7 to signal a clear;
    # the captured healthy idle status still carries the empty block).
    if st.faults is not None:
        device.state.faults = st.faults

    # Controller mode (#16.#2.#1: 0=off, 1=auto, 2=manual) — the "Automatic
    # watering" switch reads this. Present whenever a #16 status block is decoded.
    if st.controller_mode is not None:
        device.state.controller_mode = st.controller_mode

    # Raw device status (#16.#1) — the "Status" sensor reads this. Beyond driving
    # is_watering it carries lowBattery (2): a low unit keeps answering polls but
    # silently refuses START (HW-observed 2026-09-30, HT25A at ~2518 mV).
    if st.run_state is not None:
        device.state.device_status = st.run_state

    # Next scheduled program run (#16.#9/#10). The device reports it once a
    # program is stored+enabled while in autoMode; feeds the "Next run" sensor and
    # confirms the enable handshake. Absent (flags 0/None) => no next start armed.
    if st.next_start_flags is not None:
        device.state.next_start_flags = st.next_start_flags or None
        device.state.next_start_at = (
            datetime.fromtimestamp(st.next_start_epoch, tz=timezone.utc)
            if st.next_start_flags and st.next_start_epoch
            else None
        )
    elif st.run_state is not None:
        # A #16 status block was decoded but carried no #16.#9 nextStartProgramFlags.
        # Protobuf omits zero-valued scalars, so when the last enabled program is
        # disabled/deleted the device stops emitting #9 entirely (rather than #9=0),
        # which would otherwise freeze the "Next run" sensor at the old timestamp and
        # leave stale flags that let set_program falsely confirm. Clear it — symmetric
        # to the rain-delay clear above (the "7 hours ago" bug).
        device.state.next_start_flags = None
        device.state.next_start_at = None

    if (
        st.battery_mv is not None
        or st.is_watering is not None
        or st.rain_delay_active is not None
    ):
        _LOGGER.debug(
            "%s: live status battery=%smv watering=%s run_state=%s remaining=%ss rain_delay=%s",
            device.mac, st.battery_mv, st.is_watering, st.run_state,
            st.seconds_remaining, st.rain_delay_minutes,
        )
