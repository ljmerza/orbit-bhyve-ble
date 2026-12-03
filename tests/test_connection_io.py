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


class _Hass:
    """Records the jobs the connection schedules (the CTR self-heal)."""

    def __init__(self) -> None:
        self.jobs: list = []

    def add_job(self, job) -> None:
        self.jobs.append(job)


def test_ensure_connected_reuses_a_pooled_session(monkeypatch):
    conn = _conn(_Client())
    asyncio.run(conn._handshake())

    async def never():
        raise AssertionError("no reconnect for a pooled session")

    monkeypatch.setattr(conn, "_open", never)
    asyncio.run(conn.ensure_connected())


def test_decrypt_rejects_a_bad_magic():
    conn = _conn(_Client())
    with pytest.raises(ValueError):
        conn.decrypt(b"\x99\x01\x00\x00")


def _notify_ready(reply_header=b"\xaa\x77\x5a\x0f"):
    hass = _Hass()
    conn = BHyveBleConnection(
        hass, "AA:BB:CC:DD:EE:FF", KEY, reply_header=reply_header, idle_disconnect_sec=0
    )
    conn._client = _Client()  # type: ignore[assignment]
    asyncio.run(conn._handshake())
    return hass, conn


def _frame_for(conn: BHyveBleConnection, plaintext: bytes) -> bytes:
    """What the device would send: encrypted with the RX counter."""
    ct, _ = conn._aes_xor(conn._rx_ctr, plaintext)
    return bytes([conn._frame_magic, len(ct)]) + ct + b"\x00\x00"


def test_bad_reply_header_on_a_first_frame_self_heals():
    hass, conn = _notify_ready()
    conn._on_notify(None, bytearray(_frame_for(conn, b"\x00\x01\x02\x03\x04")))
    assert hass.jobs == [conn.disconnect]


def test_bad_header_on_a_continuation_frame_is_kept():
    hass, conn = _notify_ready()
    conn._notif_buf.append(b"first")
    conn._on_notify(None, bytearray(_frame_for(conn, b"\x00\x01\x02\x03\x04")))
    assert hass.jobs == []


def test_undecryptable_frame_self_heals(monkeypatch):
    hass, conn = _notify_ready()

    def broken(frame):
        raise ValueError("garbage")

    monkeypatch.setattr(conn, "decrypt", broken)
    conn._on_notify(None, bytearray(b"\x10\x01\x00\x00\x00"))
    assert hass.jobs == [conn.disconnect]


def test_observer_errors_are_swallowed():
    hass, conn = _notify_ready(reply_header=None)
    seen = []

    def observer(pt):
        seen.append(pt)
        raise RuntimeError("decode bug")

    conn.set_plaintext_observer(observer)
    conn._on_notify(None, bytearray(_frame_for(conn, b"\xaa\x77\x5a\x0f\x00")))
    assert seen and hass.jobs == []


def test_rearming_the_idle_timer_replaces_the_old_one():
    conn = _conn(_Client(), idle=60)

    async def scenario():
        conn._arm_idle_timer()
        first = conn._idle_timer
        conn._arm_idle_timer()
        assert first is not None and first.cancelled()
        assert conn._idle_timer is not first
        conn._idle_timer.cancel()

    asyncio.run(scenario())


def test_actuation_reopens_when_the_pooled_bind_refresh_fails(monkeypatch):
    from bleak.exc import BleakError

    conn = _conn(_Client())
    asyncio.run(conn._handshake())
    hooks: list[int] = []

    async def hook(c):
        hooks.append(1)
        if len(hooks) == 1:
            raise BleakError("Not connected")

    conn.set_post_handshake_hook(hook)
    reopened = []

    async def reopen():
        reopened.append(1)
        conn._client = _Client()  # type: ignore[assignment]
        await conn._handshake()

    monkeypatch.setattr(conn, "ensure_connected", reopen)
    asyncio.run(conn.send_actuation(b"\x01", drain_ms=10))
    assert hooks == [1] and reopened == [1]


def test_open_without_settle_or_init_hook(monkeypatch):
    import sys
    import types as _types

    from orbit_bhyve import connection as conn_mod

    for name in ("homeassistant", "homeassistant.components",
                 "homeassistant.components.bluetooth"):
        monkeypatch.setitem(sys.modules, name, _types.ModuleType(name))
    monkeypatch.setattr(sys.modules["homeassistant.components.bluetooth"],
                        "async_ble_device_from_address", lambda *a, **k: object(),
                        raising=False)
    monkeypatch.setattr(conn_mod, "heal_proxy_address_type", lambda *a: None)
    monkeypatch.setattr(conn_mod, "is_bootloader", lambda client: False)
    client = _Client()

    async def establish(*_a, **_k):
        return client

    monkeypatch.setattr(conn_mod, "establish_connection", establish)
    conn = BHyveBleConnection(None, "AA:BB:CC:DD:EE:FF", KEY, gatt_settle_ms=0)
    asyncio.run(conn._open())
    assert conn._handshaken


def test_bootloader_on_the_last_attempt_is_believed(monkeypatch):
    """The recheck only gets a retry while attempts remain."""
    import sys
    import types as _types

    from orbit_bhyve import connection as conn_mod
    from orbit_bhyve.connection import BleBootloaderMode

    for name in ("homeassistant", "homeassistant.components",
                 "homeassistant.components.bluetooth"):
        monkeypatch.setitem(sys.modules, name, _types.ModuleType(name))
    monkeypatch.setattr(sys.modules["homeassistant.components.bluetooth"],
                        "async_ble_device_from_address", lambda *a, **k: object(),
                        raising=False)
    monkeypatch.setattr(conn_mod, "heal_proxy_address_type", lambda *a: None)
    monkeypatch.setattr(conn_mod, "OPEN_MAX_ATTEMPTS", 1)
    monkeypatch.setattr(conn_mod, "is_bootloader", lambda client: True)

    async def establish(*_a, **_k):
        return _Client()

    monkeypatch.setattr(conn_mod, "establish_connection", establish)
    conn = BHyveBleConnection(None, "AA:BB:CC:DD:EE:FF", KEY, gatt_settle_ms=0)
    with pytest.raises(BleBootloaderMode):
        asyncio.run(conn._open())
    assert conn.in_bootloader
