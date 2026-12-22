"""Abstract base for all per-model device classes."""
from __future__ import annotations

import abc
import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from ..connection import BHyveBleConnection

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
from ..const import DEFAULT_FLOW_COUNTS_PER_GALLON

_LOGGER = logging.getLogger(__name__)


# Per-chemistry linear fuel-gauge endpoints: (mV at 0%, mV at 100%). AA cells
# in a 2x series (3 V nominal). See the "Battery Chemistry Options" plan for the
# electrochemical rationale; the conservative Ni-MH 0% floor (2350 mV, well above
# true-empty) exists to warn before solenoid-latch failure under water pressure.
# Regulated 1.5 V Li-Ion outputs a constant ~3000 mV until it dies, so no linear
# gauge can track it — it shares the alkaline endpoints and is documented as
# unmeasurable by percent.
BATTERY_CHEMISTRIES: dict[str, tuple[int, int]] = {
    "alkaline": (2400, 3000),
    "nimh": (2350, 2750),
    "lithium_primary": (2600, 3400),
    "lithium_regulated": (2400, 3000),
}
DEFAULT_BATTERY_CHEMISTRY = "alkaline"


def _mv_to_pct(mv: int, chemistry: str = DEFAULT_BATTERY_CHEMISTRY) -> int:
    """Linear voltage->percent fuel gauge for the selected battery chemistry.
    Endpoints live in BATTERY_CHEMISTRIES.

    Provenance / accuracy caveat: none of these curves are calibrated against a
    known state of charge (that needs a controlled discharge). The alkaline
    endpoints (2400/3000) are Orbit's stock assumption; they reproduce Orbit's
    OWN displayed gauge — HW cross-checked 2026-07-17 on our XD (BT4ValveXD01):
    2828 mV -> 71%, matching the 71% the B-Hyve app showed for the same device.
    (The inherited upstream/wxfield anchor points — Hill 33%/2602 mV,
    Corner 34%/2606 mV, Deck 65%/2771 mV — were CLOUD-reported percentages on
    devices that are not ours, so they are a weaker cross-reference to the same
    alkaline gauge, not measurements.) The Ni-MH / lithium endpoints are
    engineering estimates from the discharge-profile analysis (see the
    Battery-Chemistry-Options plan), with a deliberately conservative Ni-MH 0%
    floor for solenoid-latch safety; there is no cheap ground truth for them
    (Orbit's gauge assumes alkaline and mis-reports them too)."""
    lo, hi = BATTERY_CHEMISTRIES.get(chemistry, BATTERY_CHEMISTRIES[DEFAULT_BATTERY_CHEMISTRY])
    pct = round((mv - lo) * 100 / (hi - lo))
    return max(0, min(100, pct))


# Watering-program slots (A=1 .. F=6). The device carries six schedule slots;
# the app exposes A-D. A=bit0 in the #20 activeProgramFlags enable bitmask.
PROGRAM_SLOTS = {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6}
SLOT_LETTERS = {v: k for k, v in PROGRAM_SLOTS.items()}
# The slots surfaced as HA entities (the app-visible A-D), one per program switch
# and summary sensor.
UI_SLOTS = ("A", "B", "C", "D")

# The device stores the program name (#17 in setProgramSchedule) in a fixed
# 32-byte field. A longer name makes the device reject the WHOLE #19 store while
# the separate #20 enable still lands, so the slot reports "enabled" but keeps its
# OLD schedule (a silent write-and-lose). Verified on HT34A fw0107 and HT25G2
# fw0111 (32 bytes stored; 33 rejected on both). Reject early instead.
MAX_PROGRAM_NAME_BYTES = 32


def validate_program_name(name: str) -> str:
    """Return `name` unchanged, or raise ``ValueError`` if it overflows the
    device's 32-byte program-name field (see ``MAX_PROGRAM_NAME_BYTES``). The
    limit is UTF-8 *bytes*, not characters — the firmware buffer is byte-sized, so
    a 16-char accented name can already be 32 bytes. Kept HA-free so it is
    unit-testable standalone; the service layer maps ``ValueError`` to a
    ``ServiceValidationError`` (same contract as ``parse_start_minutes``)."""
    n = len(name.encode("utf-8"))
    if n > MAX_PROGRAM_NAME_BYTES:
        raise ValueError(
            f"program name is too long: {n} bytes (max {MAX_PROGRAM_NAME_BYTES}). "
            "The device silently rejects the whole program when the name overflows "
            "its 32-byte field — shorten the name."
        )
    return name


def parse_start_minutes(tok: object) -> int:
    """Parse one program start-time token to minutes-from-midnight (0..1439).

    Guards two YAML/service footguns instead of silently wrapping with `% 1440`:
    an *unquoted* HH:MM inside a YAML list is parsed as a sexagesimal INT
    (`18:00` -> `1080`, later coerced to the string ``"1080"``), and an
    ``HH:MM:SS`` string (what HA time selectors emit) is not something ``int()``
    accepts. Require an explicit ``HH:MM[:SS]`` string and reject out-of-range /
    non-time tokens — the old ``(int(h)*60+int(m)) % 1440`` turned ``18:00`` into
    midnight. Raises ``ValueError`` on bad input (the service layer maps that to a
    ``ServiceValidationError``); kept HA-free so it is unit-testable standalone."""
    s = str(tok).strip()
    parts = s.split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        raise ValueError(
            f"start_times entries must be HH:MM (or HH:MM:SS); got {tok!r}. "
            "Quote bare times in YAML so 18:00 isn't read as the integer 1080."
        )
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"start_times entry out of range: {tok!r}")
    return hour * 60 + minute


def accumulate_gallons(
    total: float, prev_gpm: float | None, dt_sec: float, cap_sec: float
) -> float:
    """One left-rectangle step of the "Water used" integral: book `prev_gpm` —
    the rate that was live at the START of the interval — over `dt_sec`,
    bounded by `cap_sec` so a restart/outage gap can't book a huge block of
    phantom gallons. The caller gates on "previous update was watering"; this
    handles only the math. Kept HA-free so it is unit-testable standalone
    (same rationale as parse_start_minutes)."""
    if not prev_gpm or prev_gpm <= 0 or dt_sec <= 0:
        return total
    return total + prev_gpm * (min(dt_sec, cap_sec) / 60.0)


def ha_local_now() -> datetime:
    """Aware 'now' in HA's configured time zone, for setting a device clock.

    HA's setting, not the container OS timezone, which can diverge from it and
    would skew the device's schedule math. Local import so the module still
    loads without Home Assistant (the standalone protocol tests)."""
    try:
        from homeassistant.util import dt as dt_util
        return dt_util.now()
    except ImportError:
        return datetime.now().astimezone()


@dataclass
class ProgramSpec:
    """A watering program to WRITE (#19 setProgramSchedule).

    Zones are 0-indexed station ids on the wire (the CLI/service layer maps its
    1-indexed zones down). Exactly one day-mode is expressed by which of the
    weekday/interval/odd/even/once fields is populated (per `day_mode`)."""
    slot: int                            # 1=A .. 6=F
    day_mode: str                        # "weekdays" | "interval" | "odd" | "even" | "once"
    weekday_mask: int | None = None      # weekdays: bit0=Sun .. bit6=Sat
    interval_days: int | None = None     # interval: N
    interval_anchor: str | None = None   # interval: ISO-8601 anchor
    start_mins: tuple[int, ...] = ()     # minutes-from-midnight (device-local)
    zones: tuple[tuple[int, int], ...] = ()   # (station_id_0idx, run_sec)
    name: str = ""
    budget: int = 100
    enabled: bool = False                # drive the enable handshake after storing


@dataclass
class ProgramSummary:
    """A #19 program body decoded from a device read (connect burst / sync dump)."""
    slot: int
    empty: bool = True                   # #2 programTypeNotSet present -> empty slot
    enabled: bool | None = None          # from the #20 bitmask, not the #19 body
    day_mode: str | None = None
    weekday_mask: int | None = None
    interval_days: int | None = None
    interval_anchor: str | None = None
    start_mins: tuple[int, ...] = ()
    zones: tuple[tuple[int, int], ...] = ()   # (station_id_0idx, run_sec)
    name: str | None = None
    budget: int | None = None


@dataclass(frozen=True)
class FaultStatus:
    """Decoded #16.#7 faultStatus block (OrbitPbApi_FaultStatus, see
    docs/ble-messages.md). Protobuf omits false bools, so a present-but-empty
    block (`3a 00` — what a healthy idle status carries) decodes to the
    all-False "no faults" report; a MISSING block means the frame carried no
    fault report at all and the consumer must keep its last-known value."""

    pump_fault: bool = False           # #7.#1
    voltage_boost_fail: bool = False   # #7.#4 voltageBoostCircuitFail
    valve_off_flow: bool = False       # #7.#5 flow with valve commanded closed = leak
    valve_on_no_flow: bool = False     # #7.#6 no flow during a run
    valve_low_flow: bool = False       # #7.#7
    valve_high_flow: bool = False      # #7.#8
    battery_fault: bool = False        # #7.#10
    station_fault_flags: int = 0       # #7.#2 | (#7.#3 << 32), bit = 0-indexed station
    accessory_fault_flags: int = 0     # #7.#9 smartAccessoryFaultFlags

    @property
    def any_fault(self) -> bool:
        return bool(
            self.pump_fault
            or self.voltage_boost_fail
            or self.valve_off_flow
            or self.valve_on_no_flow
            or self.valve_low_flow
            or self.valve_high_flow
            or self.battery_fault
            or self.station_fault_flags
            or self.accessory_fault_flags
        )

    @property
    def station_faults(self) -> tuple[int, ...]:
        """1-indexed stations whose fault bit is set (bit N = station N+1)."""
        return tuple(i + 1 for i in range(64) if self.station_fault_flags >> i & 1)

    @property
    def reasons(self) -> tuple[str, ...]:
        """Human-readable description of every fault that is set, in report order."""
        reasons = [
            label
            for flag, label in (
                (self.pump_fault, "Pump fault"),
                (self.voltage_boost_fail, "Voltage boost circuit failure"),
                (self.valve_off_flow, "Flow while valve closed (leak)"),
                (self.valve_on_no_flow, "No flow while valve open"),
                (self.valve_low_flow, "Low flow"),
                (self.valve_high_flow, "High flow"),
                (self.battery_fault, "Battery fault"),
            )
            if flag
        ]
        if stations := self.station_faults:
            reasons.append(f"Station fault ({', '.join(f'station {n}' for n in stations)})")
        if self.accessory_fault_flags:
            # The bit meanings aren't documented, so report the raw bitmask.
            reasons.append(f"Smart accessory fault (flags {self.accessory_fault_flags:#x})")
        return tuple(reasons)


@dataclass(frozen=True)
class DeviceInfoReport:
    """Decoded #23 DeviceInfo, the reply to a #22 getDeviceInfo (app schema
    OrbitPbApi_DeviceInfo). Protobuf omits empty and zero fields, so any of these
    can be None."""

    fw_version: str | None = None              # #3 fwVersion
    hw_version: str | None = None              # #2 hwVersion
    num_stations: int | None = None            # #1 numStations
    bootloader_version: int | None = None      # #11 bootloaderVersion
    ble_bootloader_version: int | None = None  # #14 bleBootloaderVersion
    ble_app_version: int | None = None         # #15 bleAppVersion


@dataclass
class DeviceState:
    is_watering: bool = False
    active_zone: int | None = None
    seconds_remaining: int | None = None
    flow_total: int | None = None  # #59.#3 raw cumulative counter (transient; feeds flow_gpm)
    flow_gpm: float | None = None  # instantaneous flow rate from read_flow's slope (Gen2)
    flow_gpm_device: float | None = None  # #59.#4 device-reported gpm float (unconfirmed on HW)
    flow_hz: int | None = None  # #59.#1 flow frequency (Hz) from the last #59
    flow_volume_gal: float | None = None  # #59.#5 device-reported cycle gallons (unconfirmed on HW)
    flow_lpm_gen1: float | None = None
    water_used_gen1_l: float | None = None
    started_at: datetime | None = None
    expected_off_at: datetime | None = None
    last_command_at: datetime | None = None
    last_command_label: str | None = None
    is_connected: bool = False
    notifications_last_cmd: int = 0
    device_clock: int | None = None  # #7 device clock, Unix epoch seconds
    rain_delay_minutes: int | None = None
    rain_delay_ends: datetime | None = None
    last_successful_poll: datetime | None = None
    consecutive_timeouts: int = 0
    # Controller / program state (protobuf family).
    controller_mode: int | None = None   # #16.#2.#1 timerMode.mode: 0=off, 1=auto, 2=manual
    device_status: int | None = None     # #16.#1 raw deviceStatus enum (2=lowBattery) — "Status" sensor
    next_start_flags: int | None = None  # #16.#9 nextStartProgramFlags (slot bitmask, A=bit0)
    next_start_at: datetime | None = None  # #16.#10 nextStartTimeSecEpochUTC as an aware datetime
    programs: dict[int, ProgramSummary] = field(default_factory=dict)  # slot(1-6) -> summary
    # Last fault report (#16.#7). None until a decoded status carries the block;
    # a frame WITHOUT the block keeps the last-known report (see FaultStatus).
    faults: FaultStatus | None = None
    # True while the host is timing the current run because the device ignores
    # the requested duration (HT25A fw0098): HA sends the stop at the requested
    # time instead of relying on the device's own timer.
    duration_enforced_by_host: bool = False
    # Last #23 DeviceInfo (protobuf family), read on an idle poll about daily.
    device_info: DeviceInfoReport | None = None
    device_info_at: datetime | None = None
    # #16.#17 rain sensor status ("disabled"/"not_raining"/"raining"); None until
    # the device reports a rain sensor (most never do).
    rain_sensor: str | None = None
    # #16.#14.#2 device-reported battery percent and #16.#14.#4 externallyPowered.
    # Beside, not instead of, the chemistry-aware battery_pct from mV.
    battery_pct_device: int | None = None
    externally_powered: bool | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class BHyveBleDeviceBase(abc.ABC):
    """One per physical device. Owns the BLE connection."""

    # Per-class overrides — defaults are HT25's values.
    frame_magic: int = 0x10
    trailer_const: int = 0x10
    # First-frame reply header for the connection's CTR-desync self-heal.
    # None (the mesh default) disables the header-based check: d7-47 mesh replies
    # use a [mesh:2][type][seq][routing] shape, not the protobuf inner-message
    # header, so the check would misfire on every mesh reply. The protobuf class
    # sets this to b"\xaa\x77\x5a\x0f".
    reply_header: bytes | None = None
    GATT_SETTLE_MS: int = 300
    # Split a write longer than the negotiated ATT limit into frames instead of
    # sending one long write. Off by default: the HT families take the long write.
    SPLIT_WRITES: bool = False
    # Whether the model exposes an inline flow sensor (#57/#59). Gen2 (HT25G2)
    # only per app captures; the XD has no flow screen. Verify on hardware
    # before trusting (the `flow` CLI probes both) — see docs/ble_protocol.md.
    has_flow: bool = False
    # Opt-in "Mesh live status poll" option: when True, the mesh (HT25)
    # refresh_state connects and runs the init's STATUS/INFO queries on each
    # idle poll instead of staying passive. Costs battery (a BLE connect per
    # idle tick); applied from the options flow by __init__.py. The protobuf
    # family ignores it — its poll already connects.
    active_status_poll: bool = False
    # Gen1 (d7-47 / HT25) inline flow meter, read via the undocumented 0x89
    # subscription. Distinct from has_flow above: different protocol, different
    # units, different frame family.
    has_flow_gen1: bool = False
    # Counts->litres for the Gen1 meter. Per-unit; overridden at runtime by the
    # per-device Flow calibration entity. Four fw0085 timers calibrated against
    # the vendor app measured 113-118; 112 is a conservative default that
    # over-reports slightly until calibrated.
    flow_counts_per_litre: int = 112
    # Per-device opt-in for Gen1 flow measurement, default OFF. Measuring holds
    # the timer's single BLE session open for the whole program and re-subscribes
    # every 240 s — more radio-on time than active_status_poll above, and it
    # locks the B-hyve app out for the duration. Set by the per-device switch.
    flow_gen1_enabled: bool = False

    def on_watering_finished(self) -> None:  # noqa: B027  # optional hook, no-op by default
        """Called when a run ends by any route, including the coordinator's
        wall-clock auto-close. Default no-op; classes holding run-scoped
        resources override it to let go of them."""

    def __init__(
        self,
        hass: HomeAssistant,
        record: dict[str, Any],
        *,
        idle_disconnect_sec: int = 60,
        flow_counts_per_gallon: int = DEFAULT_FLOW_COUNTS_PER_GALLON,
    ) -> None:
        self.hass = hass
        # Counts→gallons scale for the flow sensor (Gen2). Configurable per
        # install via the options flow; read_flow divides the counter slope by it.
        self.flow_counts_per_gallon = flow_counts_per_gallon
        self.cloud_id: str = record["cloud_id"]
        self.name: str = record["name"]
        self.mac: str = record["mac"]
        self.hardware: str = record["hardware"]
        self.firmware: str = record["firmware"]
        self.stations: int = record["stations"]
        self.mesh_id: str | None = record.get("mesh_id")
        self.mesh_device_id: int | None = record.get("mesh_device_id")
        self.bridge_device_id: str | None = record.get("bridge_device_id")
        self.hub_mesh_device_id: int | None = record.get("hub_mesh_device_id")
        # Battery is read LIVE over BLE (#16.#14.#3 / mesh info-ack) and is the
        # only source we trust. Deliberately NOT seeded from the cloud snapshot in
        # `record`: the cloud reports on a chemistry-aware discharge curve that
        # disagrees with our linear _mv_to_pct (esp. for NiMH), so seeding it
        # painted a wrong value — inconsistent with the voltage sensor — into the
        # battery sensor's long-term statistics at every startup, until the first
        # poll replaced it. Start unknown; apply_status_plaintext fills battery_mv
        # in from the device on the first successful poll.
        self.battery_mv: int | None = None
        # User-selected AA cell chemistry driving the voltage->percent gauge
        # (battery_pct). Restored/updated by the Battery-chemistry select entity;
        # defaults to alkaline (Orbit's stock assumption).
        self.battery_chemistry: str = DEFAULT_BATTERY_CHEMISTRY
        self.network_key: str = record["network_key"]
        self.state = DeviceState()
        # Optional callback a coordinator registers so an out-of-band state
        # change (e.g. a BLE notification ack) can refresh entities now instead
        # of waiting for the next poll. See _notify_state_changed.
        self._state_changed_cb: Callable[[], None] | None = None

        if self.network_key and self.mac:
            self.connection: BHyveBleConnection | None = BHyveBleConnection(
                hass,
                self.mac,
                self.network_key,
                frame_magic=self.frame_magic,
                trailer_const=self.trailer_const,
                reply_header=self.reply_header,
                idle_disconnect_sec=idle_disconnect_sec,
                gatt_settle_ms=self.GATT_SETTLE_MS,
                split_writes=self.SPLIT_WRITES,
            )
            self.connection.set_post_handshake_hook(self._post_handshake)
            self.connection.set_plaintext_observer(self._observe_plaintext)
        else:
            # Hubs and key-less records (skip BLE entirely).
            self.connection = None

    @property
    def fw_int(self) -> int:
        try:
            return int(self.firmware)
        except (TypeError, ValueError):
            return 0

    @property
    def battery_pct(self) -> int | None:
        """Voltage-derived battery percent for the selected chemistry. Computed
        (not stored) so changing the chemistry select recalculates it immediately,
        without waiting for the next BLE poll to re-stamp it."""
        if self.battery_mv is None:
            return None
        return _mv_to_pct(self.battery_mv, self.battery_chemistry)

    @property
    def unique_id(self) -> str:
        return f"orbit_bhyve_{self.mac.replace(':', '').lower()}"

    @property
    def _api_lock(self) -> asyncio.Lock:
        if not hasattr(self, "_api_lock_var"):
            self._api_lock_var = asyncio.Lock()
        return self._api_lock_var

    async def async_setup(self) -> None:  # noqa: B027  # optional hook, no-op by default
        """Hook for device classes that want pre-warming. Default: no-op."""

    async def async_manual_sync(self) -> None:  # noqa: B027  # optional hook, no-op by default
        """Extra work for an explicit Sync-button press, run before the
        coordinator refresh. Default no-op: classes whose refresh_state already
        connects (protobuf's #15 read) need nothing more. The mesh classes,
        whose refresh_state is passive (no BLE), override this to force a
        connect so the button actually pulls live state off the device."""

    async def async_unload(self) -> None:
        if self.connection is not None:
            await self.connection.disconnect()

    def set_state_changed_callback(self, cb: Callable[[], None] | None) -> None:
        """Register a callback fired when device state changes out of band
        (outside the coordinator poll), e.g. from a notification ack."""
        self._state_changed_cb = cb

    def _notify_state_changed(self) -> None:
        if self._state_changed_cb is not None:
            self._state_changed_cb()

    def _mark_reached(self) -> None:
        """Record a successful device reach for the connectivity diagnostics
        (Connected / Last successful poll / Consecutive timeouts). Connectivity
        is EVENT-DRIVEN under the ephemeral connect-on-demand model: the live
        socket is torn down between operations, so "reachable" means the last
        reach succeeded — not that a socket is open right now."""
        self.state.is_connected = True
        self.state.last_successful_poll = datetime.now(UTC)
        self.state.consecutive_timeouts = 0

    def _mark_unreachable(self) -> None:
        """Record a failed device reach (couldn't connect / talk to the device)."""
        self.state.is_connected = False
        self.state.consecutive_timeouts += 1

    async def _post_handshake(self, conn: BHyveBleConnection) -> None:  # noqa: B027  # optional hook, no-op by default
        """Override to send per-class init frames after the AES handshake."""

    def _observe_plaintext(self, pt: bytes) -> None:
        """Parse d7-47 mesh status replies: battery (seq 0x03) and watering
        state (seq 0x02).

        Frame layout: [mesh:2][type:1][seq:1][routing:1][payload:N]. Replies
        set the 0x40 reply bit in the type byte and carry routing=0x40 (TX
        echoes with the bit clear are skipped). Verified against fw0085 (Deck)
        and fw0041 (Hill, Corner) cross-checked with cloud snapshots."""
        if len(pt) < 6 or pt[4] != 0x40 or not (pt[2] & 0x40):
            return
        seq = pt[3]
        if seq == 0x03 and len(pt) >= 12:
            # Info-ack: payload bytes 4-5 (pt[9:11]) are battery mV, LE.
            mv = int.from_bytes(pt[9:11], "little")
            if 1500 <= mv <= 4000:  # out-of-band => malformed; don't poison state
                self.battery_mv = mv  # battery_pct is a chemistry-aware property
        elif seq == 0x02 and len(pt) >= 6:
            # Status reply/push: the low nibble of payload[0] (pt[5]) is the
            # device status — 0x4 = watering, 0x1 = idle. While watering, bits
            # 4-6 carry the program (0 manual, 1-7 = A-G; app mesh spec), so a
            # program run reads e.g. 0x14 and must be masked. Authoritative
            # device state, used to confirm an actuation actually took and —
            # via the active-run payload — to sync a run HA didn't start
            # (app/hub/schedule).
            mode = pt[5] & 0x0F
            was_watering = self.state.is_watering
            if mode == 0x04:
                self.state.is_watering = True
                self._apply_mesh_run_payload(pt)
                if not was_watering:
                    self._notify_state_changed()
            elif mode == 0x01:
                # Idle: clear any run bookkeeping (mirrors the STOP-ack clears
                # in ht25.py); idempotent when nothing was running.
                self.state.is_watering = False
                self.state.active_zone = None
                self.state.seconds_remaining = None
                self.state.started_at = None
                self.state.expected_off_at = None
                if was_watering:
                    self._notify_state_changed()

    # Mesh STATUS countdown tick rate — HYPOTHESIS pending live calibration.
    # Evidence (docs/findings/d7-47-protocol.md, captured 600 s run): active
    # payload `04 c0 95 40 58 02 00` = [state][countdown u16 LE][0x40][duration
    # u16 LE][00]. 0x95c0 = 38336 counts with the duration echoing 600 s →
    # 38336/64 = 599 s remaining (1 s into the run), and the adjacent capture
    # `80 95` is exactly -64 counts = -1 s. The 24-bit reading (counter
    # including the 0x40 byte) fails the same arithmetic. Byte 3's 0x40 needs a
    # >1023 s run to resolve (constant flag vs. counter bits 16-21 OR'd with
    # 0x40); until then its low 6 bits are treated as high counter bits and the
    # result is sanity-gated against the duration echo below.
    _MESH_COUNTDOWN_HZ = 64

    def _apply_mesh_run_payload(self, pt: bytes) -> None:
        """Decode the active-STATUS payload (mode 0x04) into the live countdown:
        payload[1:3]+bits of [3] = remaining counts, payload[4:6] = requested
        duration (seconds, u16 LE). Frame offsets: payload[k] = pt[5+k]."""
        if len(pt) < 12:
            return  # short frame: mode byte only, no countdown payload
        counts = int.from_bytes(pt[6:8], "little") | ((pt[8] & 0x3F) << 16)
        duration = int.from_bytes(pt[9:11], "little")
        # Raw bytes for the calibration/diagnostics loop (mode..payload end).
        self.state.extra["mesh_status_raw"] = pt[5:12].hex()
        remaining = counts // self._MESH_COUNTDOWN_HZ
        if not (0 < duration <= 0xFFFF and remaining <= duration):
            # Fails the duration cross-check — tick-rate hypothesis doesn't fit
            # this frame, so keep is_watering but don't trust the countdown.
            _LOGGER.debug(
                "%s: mesh STATUS countdown failed sanity (raw=%s counts=%d "
                "duration=%ds) — not applied",
                self.mac, pt[5:12].hex(), counts, duration,
            )
            return
        now = datetime.now(UTC)
        self.state.seconds_remaining = remaining
        if self.state.active_zone is None:
            self.state.active_zone = 1  # mesh HT25 is single-station
        if self.state.started_at is None:
            # Run discovered externally (app/hub/schedule) — synthesize the
            # start from the duration echo so attributes stay coherent.
            self.state.started_at = now - timedelta(seconds=duration - remaining)
        new_off = now + timedelta(seconds=remaining)
        if (
            self.state.expected_off_at is None
            or new_off < self.state.expected_off_at - timedelta(seconds=15)
        ):
            # Same guard as the protobuf path (status.py): only ever move the
            # wall-clock auto-close EARLIER, so a re-reported run can't keep
            # postponing the close.
            self.state.expected_off_at = new_off

    @abc.abstractmethod
    async def start_watering(self, station: int, duration_sec: int) -> bool:
        ...

    @abc.abstractmethod
    async def stop_watering(self, station: int | None = None) -> bool:
        ...

    async def refresh_state(self) -> DeviceState:
        """Default (mesh): passive — return the last-known state without opening
        BLE. Connectivity is event-driven (stamped on each real device reach via
        _mark_reached / _mark_unreachable), so a passive poll must NOT overwrite
        state.is_connected with the transient live socket: under the ephemeral
        model that socket is torn down between operations and would read False
        even right after a successful reach, pinning the Connected sensor off.
        Subclasses that connect every poll (protobuf's #15 read) override this
        and stamp connectivity themselves."""
        return self.state

    @property
    def rssi(self) -> int | None:
        """Latest RSSI from the bluetooth manager's most recent advertisement.
        Works even while disconnected, and unlike bleak's BLEDevice.rssi (now
        deprecated and always None) it actually returns a value."""
        from homeassistant.components.bluetooth import async_last_service_info

        if not self.mac:
            return None
        address = self.connection.ble_address if self.connection is not None else self.mac
        info = async_last_service_info(self.hass, address, connectable=True)
        return info.rssi if info is not None else None

    def _stamp_command(self, label: str, n_notifs: int) -> None:
        self.state.last_command_at = datetime.now(UTC)
        self.state.last_command_label = label
        self.state.notifications_last_cmd = n_notifs


class UnsupportedModel(Exception):
    def __init__(self, hardware: str, firmware: str):
        super().__init__(f"no device class for hardware={hardware!r} firmware={firmware!r}")
        self.hardware = hardware
        self.firmware = firmware
