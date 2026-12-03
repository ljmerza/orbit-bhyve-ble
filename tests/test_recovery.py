"""Firmware-recovery orchestration (recovery.py).

Same HA-guard and direct-drive style as test_refresh_service.py: fake entry,
fake hass, the cloud and BLE stubbed out. The protocol itself is covered by
test_firmware.py.
"""
from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402

from orbit_bhyve import firmware as fw  # noqa: E402
from orbit_bhyve import recovery as rc  # noqa: E402
from orbit_bhyve.const import CONF_EMAIL, CONF_PASSWORD, DOMAIN  # noqa: E402

IMAGE = b"known-good-image"


@pytest.fixture(autouse=True)
def _known_image(monkeypatch):
    monkeypatch.setitem(fw.KNOWN_IMAGES, 85, (len(IMAGE), hashlib.sha256(IMAGE).hexdigest()))
    rc._running.clear()


def _entry(email="a@b.c", password="pw"):
    return SimpleNamespace(
        entry_id="entry-1",
        data={CONF_EMAIL: email, CONF_PASSWORD: password},
        tasks=[],
        async_create_background_task=lambda hass, coro, name: _entry_task(coro),
    )


_started: list = []


def _entry_task(coro):
    _started.append(coro)
    coro.close()  # don't run the job; these tests cover dispatch only


def _cloud(monkeypatch, meta, image):
    monkeypatch.setattr(rc, "async_get_clientsession", lambda hass: None)

    class _Cloud:
        async def login(self, email, password):
            pass

        async def get_firmware_update(self, hardware):
            assert hardware == "ht25-0001"
            return meta

        async def download(self, url):
            return image

    monkeypatch.setattr(rc, "OrbitCloudClient", lambda session: _Cloud())


def test_fetch_image_identifies_known_image(monkeypatch):
    _cloud(monkeypatch, {"url": "https://x/fw?sig=1"}, IMAGE)
    assert asyncio.run(rc._fetch_image(None, _entry(), "HT25-0000")) == (IMAGE, 85)


def test_fetch_image_refuses_unknown_image(monkeypatch):
    _cloud(monkeypatch, {"url": "https://x/fw?sig=1"}, b"something else")
    with pytest.raises(fw.FirmwareImageError, match="not a known-good image"):
        asyncio.run(rc._fetch_image(None, _entry(), "HT25-0000"))


def test_fetch_image_needs_exactly_one_url(monkeypatch):
    _cloud(monkeypatch, {"a": "https://x/1", "b": "https://x/2"}, IMAGE)
    with pytest.raises(rc.RecoveryError, match="found 2"):
        asyncio.run(rc._fetch_image(None, _entry(), "HT25-0000"))


def test_fetch_image_needs_credentials():
    with pytest.raises(rc.RecoveryError, match="credentials"):
        asyncio.run(rc._fetch_image(None, _entry(password=None), "HT25-0000"))


def _hass_with(*devices):
    coords = {
        d.mac: SimpleNamespace(device=d, async_update_listeners=lambda: None)
        for d in devices
    }
    entry = SimpleNamespace(
        state=ConfigEntryState.LOADED, runtime_data=SimpleNamespace(coordinators=coords)
    )
    return SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda domain: [entry] if domain == DOMAIN else []
        )
    )


def _device(mac, hardware):
    return SimpleNamespace(mac=mac, name=f"dev {mac}", hardware=hardware, connection=object())


def test_by_address_uses_configured_device_path(monkeypatch):
    dev = _device("AA:BB:CC:DD:EE:FF", "HT25-0000")
    hass = _hass_with(dev)
    picked = []
    monkeypatch.setattr(rc, "async_start_recovery", lambda h, e, c: picked.append(c.device))
    rc.async_start_recovery_by_address(hass, _entry(), "aa:bb:cc:dd:ee:ff")
    assert picked == [dev]


def test_by_address_refuses_configured_unsupported_hardware():
    hass = _hass_with(_device("AA:BB:CC:DD:EE:FF", "HT25A-0001"))
    with pytest.raises(HomeAssistantError) as exc:
        rc.async_start_recovery_by_address(hass, _entry(), "AA:BB:CC:DD:EE:FF")
    assert exc.value.translation_key == "recovery_unsupported"
    assert exc.value.translation_placeholders["hardware"] == "HT25A-0001"


def test_by_address_unconfigured_starts_background_job():
    _started.clear()
    hass = _hass_with()
    rc.async_start_recovery_by_address(hass, _entry(), "11:22:33:44:55:66")
    assert len(_started) == 1
    assert "11:22:33:44:55:66" in rc._running


def test_second_start_for_same_mac_is_refused():
    hass = _hass_with()
    rc.async_start_recovery_by_address(hass, _entry(), "11:22:33:44:55:66")
    with pytest.raises(HomeAssistantError) as exc:
        rc.async_start_recovery_by_address(hass, _entry(), "11:22:33:44:55:66")
    assert exc.value.translation_key == "recovery_running"


def test_connect_heals_proxy_address_type_first(monkeypatch):
    # An address-only timer never goes through BHyveBleConnection._open, so
    # recovery must run the #60 heal itself before resolving the device.
    import sys
    import types as _types

    order = []
    monkeypatch.setattr(rc, "heal_proxy_address_type", lambda hass, mac: order.append(("heal", mac)))
    bt = _types.ModuleType("homeassistant.components.bluetooth")

    def _resolve(hass, mac, connectable):
        order.append(("resolve", mac))
        return None
    bt.async_ble_device_from_address = _resolve
    monkeypatch.setitem(sys.modules, "homeassistant.components.bluetooth", bt)

    with pytest.raises(rc.RecoveryError, match="not in range"):
        asyncio.run(rc._connect(None, "AA:BB:CC:DD:EE:FF"))
    assert order == [("heal", "AA:BB:CC:DD:EE:FF"), ("resolve", "AA:BB:CC:DD:EE:FF")]


# --- the background job -------------------------------------------------------

class _Client:
    """Fake BleakClient: `services` is the GATT table _verify_by_gatt reads."""

    def __init__(self, chars=()):
        self.is_connected = True
        self.services = [SimpleNamespace(characteristics=[SimpleNamespace(uuid=c) for c in chars])]
        self.disconnects = 0

    async def disconnect(self):
        self.is_connected = False
        self.disconnects += 1


@pytest.fixture
def notes(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(
        rc.persistent_notification, "async_create", lambda hass, msg, **kw: sent.append(msg)
    )
    monkeypatch.setattr(rc, "REBOOT_WAIT_SEC", 0)
    return sent


@pytest.mark.parametrize("stage, expected", [
    (None, "Recovered: fw0085"),
    ("connect", "Recovery did not start: nope"),
    ("transfer", "Recovery failed: nope"),
    ("installed", "validated and installed, but: nope"),
])
def test_run_reports_by_stage(notes, stage, expected):
    done: list[bool] = []
    rc._running.add("AA:BB")

    async def job(notify, st):
        if stage is None:
            return 85
        st[0] = stage
        raise rc.RecoveryError("nope")

    asyncio.run(rc._run(None, "AA:BB", "Deck", job, lambda: done.append(True)))
    assert expected in notes[-1]
    assert notes[0] == "Connecting…"
    assert done == [True] and "AA:BB" not in rc._running


class _Session:
    def __init__(self, client):
        self.calls: list[str] = []

    async def start_notify(self):
        pass

    async def detect_write_response(self):
        return False

    async def upload(self, image, version, on_progress):
        for offset in (0, 10, 55, 100):
            on_progress(offset, 100)

    async def install(self):
        pass


def _flash_env(monkeypatch, *, bootloader=True):
    client = _Client()

    async def connect(hass, mac):
        return client

    async def fetch(hass, entry, hardware):
        return IMAGE, 85

    monkeypatch.setattr(rc, "_connect", connect)
    monkeypatch.setattr(rc.fw, "is_bootloader", lambda c: bootloader)
    monkeypatch.setattr(rc, "_fetch_image", fetch)
    monkeypatch.setattr(rc.fw, "BootloaderSession", _Session)
    return client


def test_flash_refuses_a_working_timer(monkeypatch):
    client = _flash_env(monkeypatch, bootloader=False)
    stage = ["connect"]
    with pytest.raises(rc.RecoveryError, match="not in its bootloader"):
        asyncio.run(rc._flash(None, _entry(), "AA", "HT25-0000", print, stage, None))
    assert stage == ["connect"] and client.disconnects == 1


def test_flash_uploads_and_installs(monkeypatch):
    client = _flash_env(monkeypatch)
    sent: list[str] = []
    conn = SimpleNamespace(in_bootloader=False)
    stage = ["connect"]
    version = asyncio.run(rc._flash(None, _entry(), "AA", "HT25-0000", sent.append, stage, conn))
    assert version == 85 and stage == ["installed"] and conn.in_bootloader
    progress = [m for m in sent if m.startswith("Sending")]
    # One message per decile: 0, 10, 50, 100 percent.
    assert len(progress) == 4 and "unacknowledged" in progress[0]
    assert client.disconnects == 1


class _Conn:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.disconnects = 0

    async def ensure_connected(self):
        outcome = self.outcomes.pop(0)
        if outcome is not None:
            raise outcome

    async def disconnect(self):
        self.disconnects += 1


def _dev():
    reached: list[bool] = []
    return SimpleNamespace(
        mac="AA", _mark_reached=lambda: reached.append(True), reached=reached
    )


def test_verify_by_handshake(notes):
    from orbit_bhyve.connection import BleBootloaderMode, BleHandshakeError

    dev = _dev()
    conn = _Conn([BleHandshakeError("x"), None])
    assert asyncio.run(rc._verify_by_handshake(conn, dev, 85, notes.append)) == 85
    assert dev.reached == [True] and conn.disconnects == 2

    conn = _Conn([BleBootloaderMode("b")] * 3)
    with pytest.raises(rc.RecoveryError, match="still in its bootloader"):
        asyncio.run(rc._verify_by_handshake(conn, _dev(), 85, notes.append))
    conn = _Conn([TimeoutError()] * 3)
    with pytest.raises(rc.RecoveryError, match="did not reconnect"):
        asyncio.run(rc._verify_by_handshake(conn, _dev(), 85, notes.append))


def test_verify_by_gatt(monkeypatch, notes):
    from orbit_bhyve.const import AES_CHAR

    def run(outcomes, bootloader_flags):
        clients = iter(outcomes)
        flags = iter(bootloader_flags)

        async def connect(hass, mac):
            c = next(clients)
            if isinstance(c, Exception):
                raise c
            return c

        monkeypatch.setattr(rc, "_connect", connect)
        monkeypatch.setattr(rc.fw, "is_bootloader", lambda c: next(flags))
        return asyncio.run(rc._verify_by_gatt(None, "AA", 85, notes.append))

    assert run([rc.RecoveryError("x"), _Client(), _Client([AES_CHAR])], [True, False]) == 85
    with pytest.raises(rc.RecoveryError, match="still in its bootloader"):
        run([_Client(), _Client(), _Client()], [True, True, True])
    with pytest.raises(rc.RecoveryError, match="did not come back"):
        run([_Client(), _Client(), _Client()], [False, False, False])


def test_recover_device_and_address(monkeypatch):
    order: list[str] = []

    async def flash(hass, entry, mac, hardware, notify, stage, conn):
        order.append(f"flash {hardware} {conn is not None}")
        return 85

    async def by_handshake(conn, device, version, notify):
        order.append("handshake")
        return version

    async def by_gatt(hass, mac, version, notify):
        order.append("gatt")
        return version

    monkeypatch.setattr(rc, "_flash", flash)
    monkeypatch.setattr(rc, "_verify_by_handshake", by_handshake)
    monkeypatch.setattr(rc, "_verify_by_gatt", by_gatt)
    conn = _Conn([])
    device = SimpleNamespace(
        connection=conn, _api_lock=asyncio.Lock(), mac="AA", hardware="HT25-0000"
    )
    assert asyncio.run(rc._recover_device(None, _entry(), device, print, ["connect"])) == 85
    assert asyncio.run(rc._recover_address(None, _entry(), "BB", print, ["connect"])) == 85
    assert conn.disconnects == 1
    assert order == ["flash HT25-0000 True", "handshake", "flash HT25-0000 False", "gatt"]


@pytest.mark.parametrize("error, match", [
    ("auth", "rejected the saved credentials"),
    ("down", "unreachable"),
])
def test_fetch_image_cloud_errors(monkeypatch, error, match):
    from orbit_bhyve.cloud import CloudAuthError, CloudConnectionError

    monkeypatch.setattr(rc, "async_get_clientsession", lambda hass: None)

    class _Cloud:
        async def login(self, email, password):
            raise CloudAuthError() if error == "auth" else CloudConnectionError("down")

    monkeypatch.setattr(rc, "OrbitCloudClient", lambda session: _Cloud())
    with pytest.raises(rc.RecoveryError, match=match):
        asyncio.run(rc._fetch_image(None, _entry(), "HT25-0000"))


def test_button_path_starts_a_device_job():
    _started.clear()
    dev = _device("AA:BB:CC:DD:EE:01", "HT25-0000")
    coord = SimpleNamespace(device=dev, async_update_listeners=lambda: None)
    rc.async_start_recovery(None, _entry(), coord)
    assert len(_started) == 1 and "AA:BB:CC:DD:EE:01" in rc._running
