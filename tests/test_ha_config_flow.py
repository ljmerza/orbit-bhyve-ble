"""Config, reauth, reconfigure, Bluetooth discovery and options flows through
a real Home Assistant (pytest-homeassistant-custom-component).

The cloud is a stub: OrbitCloudClient is patched in config_flow.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant import config_entries  # noqa: E402
from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.orbit_bhyve.cloud import (  # noqa: E402
    CloudAuthError,
    CloudConnectionError,
    CloudKeyNotFound,
)
from custom_components.orbit_bhyve.const import (  # noqa: E402
    CONF_DEFAULT_DURATION,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_HUB_MESH_OVERRIDES,
    CONF_IDLE_DISCONNECT,
    CONF_INCLUDE,
    CONF_KNOWN_CLOUD_IDS,
    CONF_MESH_STATUS_POLL,
    CONF_PASSWORD,
    CONF_POLL_IDLE,
    CONF_POLL_WATERING,
    CONF_FLOW_COUNTS_PER_GALLON,
    DOMAIN,
)

from ha_common import G2, XD, make_entry  # noqa: E402

pytestmark = pytest.mark.usefixtures("ha_ready")

FLOW = "custom_components.orbit_bhyve.config_flow.OrbitCloudClient"


class _Cloud:
    """Stub OrbitCloudClient. `outcome` is a record list or an exception."""

    outcome: Any = [G2, XD]
    login_outcome: Any = None
    seen: list[tuple[str, str]] = []

    def __init__(self, session: Any) -> None:
        pass

    async def discover(self, email: str, password: str) -> list[dict[str, Any]]:
        _Cloud.seen.append((email, password))
        if isinstance(_Cloud.outcome, Exception):
            raise _Cloud.outcome
        return list(_Cloud.outcome)

    async def login(self, email: str, password: str) -> None:
        if isinstance(_Cloud.login_outcome, Exception):
            raise _Cloud.login_outcome


@pytest.fixture(autouse=True)
def cloud() -> Any:
    _Cloud.outcome = [G2, XD]
    _Cloud.login_outcome = None
    _Cloud.seen = []
    # No real aiohttp session either: building HA's shared one starts a pycares
    # resolver thread that older HA test plugins flag as lingering.
    with (
        patch(FLOW, _Cloud),
        patch(
            "custom_components.orbit_bhyve.config_flow.async_get_clientsession",
            return_value=None,
        ),
    ):
        yield _Cloud


def _ble_device(address: str, name: str | None) -> Any:
    """Older bleak (HA 2025.1) requires rssi; newer deprecates passing it."""
    import inspect

    from bleak.backends.device import BLEDevice

    if "rssi" in inspect.signature(BLEDevice.__init__).parameters:
        return BLEDevice(address, name, None, -60)  # type: ignore[call-arg]
    return BLEDevice(address, name, None)


def service_info(address: str, name: str | None = "BH-Valve") -> Any:
    from bleak.backends.scanner import AdvertisementData
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak

    uuids = ["0000fe32-0000-1000-8000-00805f9b34fb"]
    return BluetoothServiceInfoBleak(
        name=name or address,
        address=address,
        rssi=-60,
        manufacturer_data={0x047F: b"\x00"},
        service_data={},
        service_uuids=uuids,
        source="local",
        device=_ble_device(address, name),
        advertisement=AdvertisementData(name, {0x047F: b"\x00"}, {}, uuids, None, -60, ()),
        connectable=True,
        time=0,
        tx_power=None,
    )


# --- user setup ---------------------------------------------------------------

async def test_user_flow_creates_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: " A@B.c ", CONF_PASSWORD: "pw"}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "pick_devices"
    assert result["description_placeholders"]["count"] == "2"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE: []}
    )
    assert result["errors"] == {"base": "no_devices_selected"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE: ["xd"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == "a@b.c" and entry.title == "A@B.c"
    assert [r["cloud_id"] for r in entry.data[CONF_DEVICES]] == ["xd"]
    assert sorted(entry.data[CONF_KNOWN_CLOUD_IDS]) == ["g2", "xd"]
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("outcome, error", [
    (CloudAuthError(), "invalid_auth"),
    (CloudConnectionError(), "cannot_connect"),
    (CloudKeyNotFound(), "unknown"),
    (RuntimeError(), "unknown"),
    ([], "no_devices"),
])
async def test_user_flow_errors_recover(
    hass: HomeAssistant, cloud: Any, outcome: Any, error: str
) -> None:
    cloud.outcome = outcome
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "a@b.c", CONF_PASSWORD: "pw"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    cloud.outcome = [G2]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "a@b.c", CONF_PASSWORD: "pw"}
    )
    assert result["step_id"] == "pick_devices"


async def test_user_flow_aborts_for_configured_account(hass: HomeAssistant) -> None:
    make_entry([G2]).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "A@B.C", CONF_PASSWORD: "pw"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# --- reauth -------------------------------------------------------------------

async def _loaded_entry(hass: HomeAssistant, devices: list[dict[str, Any]]) -> MockConfigEntry:
    entry = make_entry(devices)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.parametrize("loaded", [True, False])
async def test_reauth(hass: HomeAssistant, cloud: Any, loaded: bool) -> None:
    if loaded:
        entry = await _loaded_entry(hass, [G2])
    else:
        entry = make_entry([G2])
        entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"]["email"] == "a@b.c"

    for exc, error in (
        (CloudAuthError(), "invalid_auth"),
        (CloudConnectionError(), "cannot_connect"),
        (RuntimeError(), "unknown"),
    ):
        cloud.login_outcome = exc
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "bad"}
        )
        assert result["errors"] == {"base": error}

    cloud.login_outcome = None
    with patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "new"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new"
    # A loaded entry isn't bounced: the password is only used for cloud calls.
    assert reload.called is not loaded


# --- reconfigure --------------------------------------------------------------

async def _start_reconfigure(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )


async def test_reconfigure_adds_device_in_place(hass: HomeAssistant) -> None:
    entry = await _loaded_entry(hass, [G2])
    runtime = entry.runtime_data
    result = await _start_reconfigure(hass, entry)
    assert result["step_id"] == "reconfigure_devices"
    with patch.object(hass.config_entries, "async_reload") as reload:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_INCLUDE: ["g2", "xd"]}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    reload.assert_not_called()
    assert entry.runtime_data is runtime
    assert set(runtime.coordinators) == {"g2", "xd"}


async def test_reconfigure_bad_password_prompts(hass: HomeAssistant, cloud: Any) -> None:
    entry = await _loaded_entry(hass, [G2])
    cloud.outcome = CloudAuthError()
    result = await _start_reconfigure(hass, entry)
    assert result["step_id"] == "reconfigure_auth"
    cloud.outcome = [G2]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new"}
    )
    assert result["step_id"] == "reconfigure_devices"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE: ["g2"]}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] == "new"


async def test_reconfigure_cloud_down_aborts(hass: HomeAssistant, cloud: Any) -> None:
    entry = await _loaded_entry(hass, [G2])
    cloud.outcome = CloudConnectionError()
    result = await _start_reconfigure(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


# --- Bluetooth discovery ------------------------------------------------------

async def _discover(hass: HomeAssistant, address: str, name: str | None = "BH-Valve") -> Any:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_BLUETOOTH},
        data=service_info(address, name),
    )


async def test_bluetooth_without_account_leads_to_login(hass: HomeAssistant) -> None:
    result = await _discover(hass, G2["mac"].lower())
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"
    assert result["description_placeholders"] == {
        "name": "BH-Valve", "address": G2["mac"],
    }
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "a@b.c", CONF_PASSWORD: "pw"}
    )
    assert result["step_id"] == "pick_devices"


async def test_bluetooth_already_configured_device(hass: HomeAssistant) -> None:
    make_entry([G2]).add_to_hass(hass)
    result = await _discover(hass, G2["mac"])
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_bluetooth_ignored_address(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN, unique_id=XD["mac"], source=config_entries.SOURCE_IGNORE
    ).add_to_hass(hass)
    result = await _discover(hass, XD["mac"])
    assert result["reason"] == "already_configured"


async def test_bluetooth_adds_device_to_loaded_account(hass: HomeAssistant) -> None:
    entry = await _loaded_entry(hass, [G2])
    result = await _discover(hass, XD["mac"], name=None)
    assert result["description_placeholders"]["name"] == XD["mac"]
    with patch.object(hass.config_entries, "async_reload") as reload:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "device_added"
    assert result["description_placeholders"] == {"name": XD["name"]}
    reload.assert_not_called()
    assert [r["cloud_id"] for r in entry.data[CONF_DEVICES]] == ["g2", "xd"]
    assert "xd" in entry.data[CONF_KNOWN_CLOUD_IDS]
    assert set(entry.runtime_data.coordinators) == {"g2", "xd"}


async def test_bluetooth_reloads_unloaded_account(hass: HomeAssistant) -> None:
    entry = make_entry([G2])
    entry.add_to_hass(hass)
    result = await _discover(hass, XD["mac"])
    with patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "device_added"
    reload.assert_called_once_with(entry.entry_id)


async def test_bluetooth_device_on_no_account(hass: HomeAssistant, cloud: Any) -> None:
    make_entry([G2]).add_to_hass(hass)
    result = await _discover(hass, "44:67:55:00:00:77")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "not_on_account"


async def test_bluetooth_cloud_failure_reported(hass: HomeAssistant, cloud: Any) -> None:
    make_entry([G2]).add_to_hass(hass)
    result = await _discover(hass, XD["mac"])
    cloud.outcome = CloudAuthError()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "invalid_auth"


async def test_bluetooth_race_with_record_already_stored(hass: HomeAssistant) -> None:
    """The record landed (e.g. by reconfigure) after the flow started."""
    entry = make_entry([G2])
    entry.add_to_hass(hass)
    result = await _discover(hass, XD["mac"])
    # Same cloud_id already stored, but under a different (stale) address.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_DEVICES: [G2, {**XD, "mac": None}]}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "already_configured"


# --- options ------------------------------------------------------------------

async def test_options_flow(hass: HomeAssistant) -> None:
    entry = await _loaded_entry(hass, [G2])
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"
    new = {
        CONF_DEFAULT_DURATION: 300,
        CONF_IDLE_DISCONNECT: 30,
        CONF_POLL_IDLE: 900,
        CONF_POLL_WATERING: 20,
        CONF_FLOW_COUNTS_PER_GALLON: 1000,
        CONF_MESH_STATUS_POLL: True,
        CONF_HUB_MESH_OVERRIDES: "",
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], new)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == new
    assert entry.runtime_data.coordinators["g2"].poll_idle == 900
