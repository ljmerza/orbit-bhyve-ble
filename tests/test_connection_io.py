"""BHyveBleConnection's GATT side against a fake BleakClient: handshake,
write/drain, send variants, disconnect and the idle close."""
from __future__ import annotations

import asyncio

import pytest

from orbit_bhyve.connection import BHyveBleConnection, BleHandshakeError
from orbit_bhyve.const import AES_CHAR, READ_CHAR, WRITE_CHAR

KEY = "00112233445566778899aabbccddeeff"


class _Client:
    def __init__(self, *, rx: bytes = b"\x01\x02\x03\x04" + b"\x00" * 16, write_hangs=False):
        self.is_connected = True
        self.rx = rx
        self.write_hangs = write_hangs
        self.writes: list[tuple[str, bytes]] = []
        self.notify_cb = None
        self.calls: list[str] = []

    async def start_notify(self, char, cb):
        self.notify_cb = cb

    async def stop_notify(self, char):
        self.calls.append(f"stop_notify {char == READ_CHAR}")
        raise RuntimeError("already gone")  # must be swallowed

    async def write_gatt_char(self, char, data, response=False):
        self.writes.append((char, bytes(data)))
        if self.write_hangs:
            await asyncio.sleep(3600)

    async def read_gatt_char(self, char):
        return self.rx

    async def disconnect(self):
        self.is_connected = False
        self.calls.append("disconnect")
        raise RuntimeError("proxy hiccup")  # must be swallowed

    async def clear_cache(self):
        self.calls.append("clear_cache")


def _conn(client: _Client, idle: int = 0) -> BHyveBleConnection:
    conn = BHyveBleConnection(None, "AA:BB:CC:DD:EE:FF", KEY, idle_disconnect_sec=idle)
    conn._client = client  # type: ignore[assignment]
    return conn


def test_handshake_derives_iv_and_counters():
    client = _Client()
    conn = _conn(client)
    conn.in_bootloader = True
    asyncio.run(conn._handshake())
    assert conn._handshaken and not conn.in_bootloader
    char, init_tx = client.writes[0]
    assert char == AES_CHAR and len(init_tx) == 20 and init_tx[11] == 0
    assert conn._iv == b"\x01\x02\x03\x04" + init_tx[4:12]


@pytest.mark.parametrize("rx", [b"\x00" * 20, b"\x01\x02\x03\x04" + b"\x00" * 15 + b"\x01"])
def test_handshake_rejects_a_bad_reply(rx):
    conn = _conn(_Client(rx=rx))
    with pytest.raises(BleHandshakeError):
        asyncio.run(conn._handshake())


def test_send_variants_write_and_drain(monkeypatch):
    client = _Client()
    conn = _conn(client)
    asyncio.run(conn._handshake())

    async def connected():
        return None

    monkeypatch.setattr(conn, "ensure_connected", connected)

    async def scenario():
        assert await conn.send(b"\x01\x02", drain_ms=50) == []
        await conn.send_raw(b"\x03")
        # A reply frame that arrives during the drain is returned decrypted.
        conn._notif_pt.append(b"stale")  # cleared before the write

        async def reply():
            await asyncio.sleep(0.01)
            conn._notif_pt.append(b"pt")
            conn._notif_buf.append(b"raw")
            conn._notif_event.set()

        task = asyncio.create_task(reply())
        stream = await conn.send_stream(b"\x04", drain_ms=500)
        await task
        return stream

    assert asyncio.run(scenario()) == b"pt"
    assert [c for c, _ in client.writes[1:]] == [WRITE_CHAR] * 3


def test_write_response_timeout_is_tolerated(monkeypatch):
    import orbit_bhyve.connection as connection

    monkeypatch.setattr(connection, "WRITE_ACK_TIMEOUT_SEC", 0.01)
    client = _Client()
    conn = _conn(client)
    asyncio.run(conn._handshake())
    client.write_hangs = True
    asyncio.run(conn._write_locked(b"\x01"))  # returns despite no response


def test_disconnect_swallows_client_errors_and_clears_the_hold():
    client = _Client()
    conn = _conn(client, idle=60)

    async def scenario():
        conn.hold_open(30)
        conn._arm_idle_timer()  # held: no timer
        assert conn._idle_timer is None
        await conn.disconnect()

    asyncio.run(scenario())
    assert client.calls == ["stop_notify True", "disconnect"]
    assert conn._client is None and not conn.is_held and not conn._handshaken


def test_idle_close_only_when_connected():
    client = _Client()
    conn = _conn(client, idle=60)
    asyncio.run(conn._idle_close())
    assert conn._client is None
    asyncio.run(conn._idle_close())  # already closed: no-op


def test_clear_services_cache():
    client = _Client()
    conn = _conn(client)
    asyncio.run(conn._clear_services_cache())
    assert client.calls == ["clear_cache"]

    async def broken():
        raise RuntimeError("no")

    client.clear_cache = broken  # type: ignore[method-assign]
    asyncio.run(conn._clear_services_cache())  # logged, not raised
    conn._client = None
    asyncio.run(conn._clear_services_cache())
