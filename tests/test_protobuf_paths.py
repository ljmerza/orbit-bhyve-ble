"""Protobuf-family error and edge paths: no connection, failed best-effort
reads, the host-side stop timer and an unconfirmed START. No hardware or Home
Assistant required."""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from orbit_bhyve.devices import BHyveHT25ADevice, BHyveHT25G2Device
from orbit_bhyve.devices import protobuf as pb
from orbit_bhyve.devices import status as rx
from orbit_bhyve.devices.base import DeviceState, ProgramSpec, ProgramSummary


def _gen2(connection: Any = None, **state: Any) -> BHyveHT25G2Device:
    dev = object.__new__(BHyveHT25G2Device)  # bypass HA-heavy __init__
    dev.mac = "AA:BB:CC:DD:EE:FF"
    dev.state = DeviceState(**state)
    dev.flow_counts_per_gallon = 433
    dev.connection = connection
    return dev


def _status(run_state: int) -> bytes:
    return pb._build_message(
        pb._pb_field_bytes(rx.RX_F_STATUS, pb._pb_field_varint(rx.RX_F_STATUS_MODE, run_state))
    )


class _Conn:
    """Feeds `reply` through the observer on every send; `fail` raises."""

    def __init__(self, device: Any, reply: bytes | None = None, fail: Exception | None = None):
        self.device = device
        self.reply = reply
        self.fail = fail
        self.sent: list[bytes] = []
        self.disconnects = 0
        self.connected = True

    async def send(self, frame: bytes, drain_ms: int = 1500) -> list[bytes]:
        self.sent.append(frame)
        if self.fail is not None:
            raise self.fail
        if self.reply is not None:
            self.device._observe_plaintext(self.reply)
        return [b"\x01"]

    async def send_stream(self, frame: bytes, drain_ms: int = 4000) -> bytes:
        if self.fail is not None:
            raise self.fail
        return b""

    async def disconnect(self) -> None:
        self.disconnects += 1

    @property
    def is_connected(self) -> bool:
        return self.connected


def _spec(day_mode: str) -> ProgramSpec:
    return ProgramSpec(
        slot=2, day_mode=day_mode, start_mins=(360,), zones=((0, 300),), enabled=True,
    )


@pytest.mark.parametrize("day_mode, marker", [
    ("odd", pb._pb_field_bytes(pb._DM_ODD, b"")),
    ("even", pb._pb_field_bytes(pb._DM_EVEN, b"")),
    ("once", pb._pb_field_bytes(pb._DM_RUNONCE, pb._pb_field_varint(1, 0b10))),
])
def test_program_day_modes(day_mode: str, marker: bytes) -> None:
    assert marker in pb._build_program_pb(_spec(day_mode))


@pytest.mark.parametrize("call", [
    lambda d: d.start_watering(1, 60),
    lambda d: d.stop_watering(),
    lambda d: d.set_rain_delay(60),
    lambda d: d.clear_rain_delay(),
    lambda d: d.set_program(_spec("odd")),
    lambda d: d.delete_program(1),
    lambda d: d.set_program_enabled(1, True),
    lambda d: d.run_program(1),
    lambda d: d.skip_current_station(),
    lambda d: d.set_controller_mode(True),
    lambda d: d.identify(),
])
def test_writes_without_a_connection_fail(call: Any) -> None:
    dev = _gen2(None, is_watering=True)
    dev.state.programs = {1: ProgramSummary(slot=1, empty=False, zones=((0, 60),))}
    assert asyncio.run(call(dev)) is False


def test_reads_without_a_connection() -> None:
    dev = _gen2(None)
    assert asyncio.run(dev.get_programs()) == {}
    asyncio.run(dev.refresh_status())
    asyncio.run(dev._recover_status(100))
    asyncio.run(dev.read_flow())
    asyncio.run(dev._read_flow_locked())
    assert dev.state.last_successful_poll is None


def test_status_recovery_survives_a_failing_link() -> None:
    dev = _gen2()
    dev.connection = _Conn(dev, fail=OSError("link down"))
    asyncio.run(dev._recover_status(100))  # never raises
    assert dev.connection.disconnects == 2


def test_poll_skips_a_failed_program_and_info_read() -> None:
    """Best-effort extras: a failed #10 or #22 read doesn't fail the poll."""
    dev = _gen2()
    dev.connection = _Conn(dev, reply=_status(1))

    async def boom(*_a: Any, **_k: Any) -> Any:
        raise OSError("no reply")

    with (
        patch.object(BHyveHT25G2Device, "_read_programs", boom),
        patch.object(BHyveHT25G2Device, "_read_device_info", boom),
    ):
        asyncio.run(dev.refresh_state())
    assert dev.state.last_successful_poll is not None
    assert dev.state.consecutive_timeouts == 0
    # The info read is retried later, not on every poll.
    assert dev._device_info_due > 0


def test_start_unconfirmed_twice_fails() -> None:
    dev = _gen2()
    dev.connection = _Conn(dev, reply=_status(1))  # always idle
    with patch.object(pb.asyncio, "sleep", return_value=None):
        assert asyncio.run(dev.start_watering(1, 60)) is False
    # One fresh session between the attempts, one at the end.
    assert dev.connection.disconnects == 2


def test_restore_auto_mode_failure_is_only_logged() -> None:
    dev = _gen2()
    dev.connection = _Conn(dev, fail=OSError("gone"))
    asyncio.run(dev._restore_auto_mode())


@pytest.mark.parametrize("exc", [OSError("gone"), asyncio.CancelledError()])
def test_flow_unsubscribe_loss_is_ignored(exc: BaseException) -> None:
    """The read failed; the unsubscribe on the way out mustn't raise as well."""
    dev = _gen2()
    conn = _Conn(dev)
    dev.connection = conn
    calls = 0

    async def send(frame: bytes, drain_ms: int = 1500) -> list[bytes]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("subscribe failed")
        raise exc

    conn.send = send  # type: ignore[method-assign]
    with pytest.raises(OSError, match="subscribe failed"):
        asyncio.run(dev._read_flow_locked())
    assert calls == 2


def test_host_stop_ignores_a_stale_token_and_logs_a_failed_stop() -> None:
    dev = object.__new__(BHyveHT25ADevice)
    dev.mac = "AA:BB:CC:DD:EE:01"
    dev.state = DeviceState()
    dev.connection = None
    called: list[int] = []
    dev._state_changed_cb = lambda: called.append(1)

    async def run() -> None:
        # Fired after a cancel: nothing happens.
        dev._host_stop_fire(dev._host_stop_token - 1)
        await dev._host_stop(dev._host_stop_token - 1)
        assert dev._host_stop_task is None
        # Current token: the stop goes out (and fails: no connection), and the
        # coordinator is still told.
        dev._host_stop_fire(dev._host_stop_token)
        assert dev._host_stop_task is not None
        await dev._host_stop_task

    asyncio.run(run())
    assert called == [1]
