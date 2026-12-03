"""Orbit cloud client against a fake aiohttp session (no network, no HA)."""
from __future__ import annotations

import asyncio
import base64
from typing import Any

import pytest

aiohttp = pytest.importorskip("aiohttp")

from orbit_bhyve.cloud import (  # noqa: E402
    CloudAuthError,
    CloudConnectionError,
    CloudKeyNotFound,
    OrbitCloudClient,
    _b64_to_hex,
    _ble_device_id_from_mesh,
    _ble_device_id_from_reference,
    _format_mac,
    _normalize_fw,
)
from orbit_bhyve.const import CLOUD_API_BASE  # noqa: E402

KEY = bytes(range(16))


class _Resp:
    def __init__(self, status: int, body: Any = None, raw: bytes = b"") -> None:
        self.status = status
        self._body = body
        self._raw = raw

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientPayloadError(f"HTTP {self.status}")

    async def json(self) -> Any:
        return self._body

    async def read(self) -> bytes:
        return self._raw


class _Session:
    """Answers by path; a value of an Exception is raised instead."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    def _answer(self, method: str, url: str, headers: dict[str, str]) -> _Resp:
        self.calls.append((method, url, headers))
        answer = self.routes[url.removeprefix(CLOUD_API_BASE)]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def post(self, url: str, *, json: Any, headers: dict[str, str], timeout: Any) -> _Resp:
        return self._answer("POST", url, headers)

    def get(self, url: str, *, headers: dict[str, str], timeout: Any) -> _Resp:
        return self._answer("GET", url, headers)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


LOGIN_OK = _Resp(200, {"orbit_api_key": "tok", "user_id": "u1"})


def test_login_stores_token_and_sends_browser_user_agent() -> None:
    session = _Session({"/session": LOGIN_OK})
    client = OrbitCloudClient(session)  # type: ignore[arg-type]
    _run(client.login("a@b.c", "pw"))
    assert client.token == "tok" and client.user_id == "u1"
    headers = session.calls[0][2]
    assert "HomeAssistant" not in headers["User-Agent"]
    assert "orbit-api-key" not in headers


@pytest.mark.parametrize("status", [400, 401, 403])
def test_login_rejected(status: int) -> None:
    client = OrbitCloudClient(_Session({"/session": _Resp(status)}))  # type: ignore[arg-type]
    with pytest.raises(CloudAuthError):
        _run(client.login("a@b.c", "pw"))


def test_login_without_key_is_auth_error() -> None:
    client = OrbitCloudClient(_Session({"/session": _Resp(200, {})}))  # type: ignore[arg-type]
    with pytest.raises(CloudAuthError):
        _run(client.login("a@b.c", "pw"))


def test_login_network_failure() -> None:
    session = _Session({"/session": aiohttp.ClientConnectionError("down")})
    with pytest.raises(CloudConnectionError):
        _run(OrbitCloudClient(session).login("a@b.c", "pw"))  # type: ignore[arg-type]
    session = _Session({"/session": _Resp(500)})
    with pytest.raises(CloudConnectionError):
        _run(OrbitCloudClient(session).login("a@b.c", "pw"))  # type: ignore[arg-type]


def test_total_timeout_is_a_connection_error() -> None:
    # aiohttp's ClientTimeout(total=...) raises a bare TimeoutError, which
    # isn't an aiohttp.ClientError.
    for routes, call in (
        ({"/session": TimeoutError()}, lambda c: c.login("a@b.c", "pw")),
        ({"/devices": TimeoutError()}, lambda c: c.list_devices()),
        ({"/meshes/m1": TimeoutError()}, lambda c: c.get_mesh("m1")),
    ):
        client = OrbitCloudClient(_Session(routes))  # type: ignore[arg-type]
        with pytest.raises(CloudConnectionError, match="TimeoutError"):
            _run(call(client))


@pytest.mark.parametrize("method, path, arg", [
    ("list_devices", "/devices", ()),
    ("get_firmware_update", "/device_updates/hardware_version/ht25-0001", ("ht25-0001",)),
])
def test_authed_get_errors(method: str, path: str, arg: tuple[str, ...]) -> None:
    client = OrbitCloudClient(_Session({path: _Resp(401)}))  # type: ignore[arg-type]
    with pytest.raises(CloudAuthError):
        _run(getattr(client, method)(*arg))
    client = OrbitCloudClient(_Session({path: aiohttp.ClientConnectionError()}))  # type: ignore[arg-type]
    with pytest.raises(CloudConnectionError):
        _run(getattr(client, method)(*arg))
    client = OrbitCloudClient(_Session({path: _Resp(200, {"ok": 1})}))  # type: ignore[arg-type]
    assert _run(getattr(client, method)(*arg)) == {"ok": 1}


def test_get_mesh_falls_through_auth_style_rejections() -> None:
    session = _Session({
        "/meshes/m1": _Resp(401),
        "/network_topologies/m1": _Resp(200, {"id": "m1"}),
    })
    assert _run(OrbitCloudClient(session).get_mesh("m1")) == {"id": "m1"}  # type: ignore[arg-type]


def test_get_mesh_no_path_works() -> None:
    session = _Session({
        "/meshes/m1": _Resp(404),
        "/network_topologies/m1": _Resp(403),
        "/networks/m1": _Resp(404),
    })
    with pytest.raises(CloudKeyNotFound, match="last status: 404"):
        _run(OrbitCloudClient(session).get_mesh("m1"))  # type: ignore[arg-type]
    session = _Session({"/meshes/m1": aiohttp.ClientConnectionError()})
    with pytest.raises(CloudConnectionError):
        _run(OrbitCloudClient(session).get_mesh("m1"))  # type: ignore[arg-type]


def test_download_skips_orbit_key() -> None:
    url = "https://signed.example/fw"
    session = _Session({url: _Resp(200, raw=b"img")})
    client = OrbitCloudClient(session)  # type: ignore[arg-type]
    client._token = "tok"
    assert _run(client.download(url)) == b"img"
    assert "orbit-api-key" not in session.calls[0][2]
    session = _Session({url: _Resp(500)})
    with pytest.raises(CloudConnectionError):
        _run(OrbitCloudClient(session).download(url))  # type: ignore[arg-type]


def test_discover_joins_devices_with_mesh_keys() -> None:
    devices = [
        {
            "id": "dev1", "name": "Deck", "type": "sprinkler_timer",
            "mac_address": "446755529901", "hardware_version": "HT25-0000",
            "firmware_version": "85", "num_stations": 1, "mesh_id": "m1",
            "battery": {"percent": 90, "mv": 3100},
        },
        {
            "id": "dev2", "type": "sprinkler_timer", "network_topology_id": "m1",
            "reference": "x-18391", "mac_address": "bad",
        },
        {"id": "hub", "type": "bridge", "mesh_id": "m1"},
        {"id": "lost", "name": "Lost", "type": "sprinkler_timer"},
    ]
    mesh = {
        "id": "m1",
        "ble_network_key": base64.b64encode(KEY).decode(),
        "bridge_device_id": "hub",
        "devices": [
            {"device_id": "dev1", "ble_device_id": "18391"},
            {"device_id": "hub", "ble_device_id": 60226},
        ],
    }
    session = _Session({
        "/session": LOGIN_OK,
        "/devices": _Resp(200, devices),
        "/meshes/m1": _Resp(200, mesh),
    })
    records = _run(OrbitCloudClient(session).discover("a@b.c", "pw"))  # type: ignore[arg-type]
    assert [r["cloud_id"] for r in records] == ["dev1", "dev2"]
    deck, other = records
    assert deck["mac"] == "44:67:55:52:99:01"
    assert deck["firmware"] == "0085"
    assert deck["mesh_device_id"] == 18391
    assert deck["hub_mesh_device_id"] == 60226
    assert deck["network_key"] == KEY.hex()
    assert deck["battery_pct"] == 90 and deck["battery_mv"] == 3100
    # Not in the mesh member list: id comes from the reference suffix.
    assert other["mesh_device_id"] == 18391
    assert other["name"] == "B-Hyve" and other["mac"] is None
    assert other["hardware"] == "unknown" and other["firmware"] == "?"
    # One mesh fetch for both devices.
    assert sum(1 for c in session.calls if c[1].endswith("/meshes/m1")) == 1


def test_helpers() -> None:
    assert _normalize_fw(None) == "?"
    assert _normalize_fw("0041") == "0041"
    assert _normalize_fw("beta") == "beta"
    assert _format_mac("4467") is None
    assert _b64_to_hex(None) is None
    assert _b64_to_hex("not base64!") is None
    mesh = {"devices": [{"device_id": "a"}, {"device_id": "b", "ble_device_id": "x"}]}
    assert _ble_device_id_from_mesh(mesh, "a") is None
    assert _ble_device_id_from_mesh(mesh, "b") is None
    assert _ble_device_id_from_mesh(mesh, "c") is None
    assert _ble_device_id_from_reference(None) is None
    assert _ble_device_id_from_reference("x-y") is None
