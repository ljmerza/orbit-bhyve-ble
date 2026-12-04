"""HT25 (mesh) START / STOP and the Gen1 flow renewal loop against a fake link.

The fake answers each command the way the device does: an ack notification
with the 0x40 reply bit set, fed through _observe_plaintext.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import orbit_bhyve.devices.ht25 as ht25
from orbit_bhyve.devices.ht25 import D747_ROUTING, SEQ_WATER_CTRL, BHyveHT25Device

MESH_ID = 0x47D7
MESH = MESH_ID.to_bytes(2, "little")


class _Link:
    """Answers START/STOP with the device's ack, or times out."""

    def __init__(self, dev: BHyveHT25Device, *, ack: bool = True, timeout: bool = False):
        self.dev = dev
        self.ack = ack
        self.timeout = timeout
        self.sent: list[bytes] = []
        self.disconnects = 0
        self.held = False
        self.releases = 0
        self.fail_send = False

    @property
    def is_held(self) -> bool:
        return self.held

    def hold_open(self, max_sec: float) -> None:
        self.held = True

    def release(self) -> None:
        self.held = False
        self.releases += 1

    async def send_actuation(self, plaintext: bytes, drain_ms: int) -> list[bytes]:
        self.sent.append(plaintext)
        if self.ack:
            reply = bytearray(plaintext)
            reply[2] |= 0x40
            self.dev._observe_plaintext(bytes(reply))
        if self.timeout:
            raise TimeoutError
        return [b"ack"] if self.ack else []

    async def send(self, frame: bytes, drain_ms: int) -> list[bytes]:
        self.sent.append(frame)
        if self.fail_send:
            raise OSError("link down")
        return []

    async def disconnect(self) -> None:
        self.disconnects += 1


class _FastAsyncio:
    """ht25's asyncio with sleep() made instant, so the renewal loop's
    wall-clock schedule runs in no time."""

    def __getattr__(self, name: str):
        return getattr(asyncio, name)

    @staticmethod
    async def sleep(_secs: float) -> None:
        await asyncio.sleep(0)


def _dev(*, gen1: bool = False, flow_enabled: bool = False) -> BHyveHT25Device:
    dev = BHyveHT25Device(None, {
        "cloud_id": "abc", "name": "Deck", "mac": "AA:BB:CC:DD:EE:FF",
        "hardware": "HT25-0000", "firmware": "0085", "stations": 1,
        "network_key": "", "mesh_device_id": MESH_ID,
    })
    dev.flow_gen1_enabled = flow_enabled
    if not gen1:
        dev.has_flow_gen1 = False  # type: ignore[misc]
    return dev


def test_start_then_stop_follow_the_device_acks():
    dev = _dev()
    link = _Link(dev)
    dev.connection = link  # type: ignore[assignment]

    assert asyncio.run(dev.start_watering(1, 120)) is True
    assert dev.state.is_watering and dev.state.seconds_remaining == 120
    assert link.sent[0][:5] == MESH + bytes([0xB6, SEQ_WATER_CTRL, D747_ROUTING])
    assert dev.state.last_command_label.startswith("start")
    assert asyncio.run(dev.stop_watering()) is True
    assert not dev.state.is_watering and dev.state.expected_off_at is None
    assert link.disconnects == 2


def test_start_without_ack_reports_failure():
    dev = _dev()
    dev.connection = _Link(dev, ack=False)  # type: ignore[assignment]
    assert asyncio.run(dev.start_watering(1, 60)) is False


def test_write_timeout_still_trusts_the_ack():
    dev = _dev()
    dev.connection = _Link(dev, timeout=True)  # type: ignore[assignment]
    assert asyncio.run(dev.start_watering(1, 60)) is True


def test_keyless_device_does_nothing():
    dev = _dev()
    dev.connection = None
    assert asyncio.run(dev.start_watering(1, 60)) is False
    assert asyncio.run(dev.stop_watering()) is False


def test_tx_echo_and_unrelated_frames_are_ignored():
    dev = _dev()
    dev._observe_plaintext(MESH + bytes([0xB6, SEQ_WATER_CTRL, D747_ROUTING, 4, 60, 0]))
    dev._observe_plaintext(MESH + bytes([0xF5, SEQ_WATER_CTRL, D747_ROUTING, 0, 0, 0]))
    # START ack with no echoed duration and nothing pending: no run to arm.
    dev._observe_plaintext(MESH + bytes([0xF6, SEQ_WATER_CTRL, D747_ROUTING, 0, 0, 0]))
    assert dev.state.is_watering is False


def test_gen1_start_holds_the_session_for_flow(monkeypatch):
    dev = _dev(gen1=True, flow_enabled=True)
    link = _Link(dev)
    dev.connection = link  # type: ignore[assignment]
    created: list = []
    dev.hass = SimpleNamespace(  # type: ignore[assignment]
        async_create_task=lambda coro: created.append(coro) or coro.close()
    )
    assert asyncio.run(dev.start_watering(1, 600)) is True
    # Held, so start_watering left the session open for the subscription.
    assert link.held and link.disconnects == 0 and len(created) == 1
    assert asyncio.run(dev.stop_watering()) is True
    assert not link.held and link.disconnects == 1
    assert dev.state.flow_lpm_gen1 == 0.0


def test_gen1_subscribe_failure_costs_only_the_flow_data():
    dev = _dev(gen1=True, flow_enabled=True)
    link = _Link(dev)
    link.fail_send = True
    dev.connection = link  # type: ignore[assignment]
    assert asyncio.run(dev.start_watering(1, 600)) is True
    assert not link.held and link.disconnects == 1


def test_gen1_renewal_loop(monkeypatch):
    monkeypatch.setattr(ht25, "asyncio", _FastAsyncio())
    monkeypatch.setattr(ht25, "GEN1_RENEW_SEC", 1)
    monkeypatch.setattr(ht25, "GEN1_HOLD_GRACE_SEC", 0)
    dev = _dev(gen1=True, flow_enabled=True)
    link = _Link(dev)
    dev.connection = link  # type: ignore[assignment]
    dev.state.is_watering = True

    # Renews until the run's time is up, then releases the hold.
    link.held = True
    asyncio.run(dev._gen1_renewal_loop(3))
    assert len(link.sent) == 3 and not link.held

    # A renewal that fails is logged and the loop carries on.
    link.sent.clear()
    link.fail_send = True
    asyncio.run(dev._gen1_renewal_loop(2))
    assert len(link.sent) == 2

    # The run ended: stop renewing.
    link.sent.clear()
    dev.state.is_watering = False
    asyncio.run(dev._gen1_renewal_loop(5))
    assert link.sent == []


def test_gen1_renewal_skips_while_the_device_is_busy(monkeypatch):
    monkeypatch.setattr(ht25, "asyncio", _FastAsyncio())
    monkeypatch.setattr(ht25, "GEN1_RENEW_SEC", 1)
    monkeypatch.setattr(ht25, "GEN1_HOLD_GRACE_SEC", 0)
    monkeypatch.setattr(ht25, "GEN1_RENEW_LOCK_TIMEOUT", 0.01)
    dev = _dev(gen1=True, flow_enabled=True)
    link = _Link(dev)
    dev.connection = link  # type: ignore[assignment]
    dev.state.is_watering = True

    async def scenario() -> None:
        async with dev._api_lock:
            await dev._gen1_renewal_loop(2)

    asyncio.run(scenario())
    assert link.sent == [] and link.releases == 1


@pytest.mark.parametrize("hub_id, expected", [(0xEB42, b"\x42\xeb"), (None, b"\x00\x00")])
def test_hub_mesh_address(hub_id, expected):
    dev = _dev()
    dev.hub_mesh_device_id = hub_id
    dev.hub_mesh_override = None
    assert dev.hub_mesh_address == expected


def test_mesh_address_needs_a_mesh_id():
    dev = _dev()
    dev.mesh_device_id = None
    with pytest.raises(RuntimeError, match="mesh_device_id missing"):
        _ = dev.mesh_address
