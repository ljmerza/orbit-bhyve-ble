"""Config, reauth, reconfigure, Bluetooth discovery and options flows through
a real Home Assistant (through the HA pytest plugin).

The cloud is a stub: OrbitCloudClient is patched in config_flow.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

pytest.importorskip("homeassistant")

from custom_components.orbit_bhyve.cloud import (
    CloudAuthError,
    CloudConnectionError,
    CloudKeyNotFound,
)
from custom_components.orbit_bhyve.const import (
    CONF_DEFAULT_DURATION,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_FLOW_COUNTS_PER_GALLON,
    CONF_HUB_MESH_OVERRIDES,
    CONF_IDLE_DISCONNECT,
    CONF_INCLUDE,
    CONF_KNOWN_CLOUD_IDS,
    CONF_MESH_STATUS_POLL,
    CONF_PASSWORD,
    CONF_POLL_IDLE,
    CONF_POLL_WATERING,
    DOMAIN,
)
from ha_common import G2, XD, MockConfigEntry, make_entry, record, setup
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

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
    """bleak before 1.0 (0.22.1 at the HA 2024.6.0 floor) requires rssi; 1.0
    dropped it, and later releases only warn about extra arguments."""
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
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE: ["g2"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "a@b.c"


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

    with patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "new"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new"
    # A loaded entry isn't bounced: the password is only used for cloud calls.
    assert reload.called is not loaded


@pytest.mark.parametrize("exc, error", [
    (CloudAuthError(), "invalid_auth"),
    (CloudConnectionError(), "cannot_connect"),
    (RuntimeError(), "unknown"),
])
async def test_reauth_errors_recover(
    hass: HomeAssistant, cloud: Any, exc: Exception, error: str
) -> None:
    entry = await _loaded_entry(hass, [G2])
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    cloud.login_outcome = exc
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "bad"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    cloud.login_outcome = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new"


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


@pytest.mark.parametrize("outcome, error", [
    (CloudConnectionError(), "cannot_connect"),
    (CloudKeyNotFound(), "unknown"),
    (RuntimeError(), "unknown"),
    ([], "no_devices"),
])
async def test_reconfigure_cloud_errors_recover(
    hass: HomeAssistant, cloud: Any, outcome: Any, error: str
) -> None:
    entry = await _loaded_entry(hass, [G2])
    cloud.outcome = outcome
    result = await _start_reconfigure(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": error}
    assert entry.data[CONF_DEVICES] == [G2]

    # Still failing: the form stays up with the error.
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": error}

    cloud.outcome = [G2, XD]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "reconfigure_devices"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE: ["g2", "xd"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] == "pw"
    assert set(entry.runtime_data.coordinators) == {"g2", "xd"}


async def test_reconfigure_retry_hits_bad_password(hass: HomeAssistant, cloud: Any) -> None:
    entry = await _loaded_entry(hass, [G2])
    cloud.outcome = CloudConnectionError()
    result = await _start_reconfigure(hass, entry)
    assert result["errors"] == {"base": "cannot_connect"}

    # The password changed while the cloud was down: the retry asks for it.
    cloud.outcome = CloudAuthError()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "reconfigure_auth"
    cloud.outcome = [G2]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE: ["g2"]}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] == "new"


@pytest.mark.parametrize("outcome, error", [
    (CloudAuthError(), "invalid_auth"),
    (CloudConnectionError(), "cannot_connect"),
    (CloudKeyNotFound(), "unknown"),
    (RuntimeError(), "unknown"),
    ([], "no_devices"),
])
async def test_reconfigure_password_prompt_errors_recover(
    hass: HomeAssistant, cloud: Any, outcome: Any, error: str
) -> None:
    entry = await _loaded_entry(hass, [G2])
    cloud.outcome = CloudAuthError()
    result = await _start_reconfigure(hass, entry)
    assert result["step_id"] == "reconfigure_auth"

    cloud.outcome = outcome
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "still-wrong"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure_auth"
    assert result["errors"] == {"base": error}

    cloud.outcome = [G2, XD]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new"}
    )
    assert result["step_id"] == "reconfigure_devices"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE: ["g2", "xd"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] == "new"
    assert set(entry.runtime_data.coordinators) == {"g2", "xd"}


async def test_reconfigure_empty_selection_recovers(hass: HomeAssistant) -> None:
    entry = await _loaded_entry(hass, [G2])
    result = await _start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE: []}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure_devices"
    assert result["errors"] == {"base": "no_devices_selected"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE: ["xd"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert [r["cloud_id"] for r in entry.data[CONF_DEVICES]] == ["xd"]


# --- Bluetooth discovery ------------------------------------------------------

def _account(devices: list[dict[str, Any]]) -> MockConfigEntry:
    """An account entry that has recorded which timers it offered."""
    return make_entry(devices, **{CONF_KNOWN_CLOUD_IDS: [d["cloud_id"] for d in devices]})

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
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE: ["g2", "xd"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "a@b.c"
    assert [r["cloud_id"] for r in result["result"].data[CONF_DEVICES]] == ["g2", "xd"]


async def test_bluetooth_already_configured_device(hass: HomeAssistant) -> None:
    _account([G2]).add_to_hass(hass)
    result = await _discover(hass, G2["mac"])
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_bluetooth_ignored_address(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN, unique_id=XD["mac"], source=config_entries.SOURCE_IGNORE
    ).add_to_hass(hass)
    result = await _discover(hass, XD["mac"])
    assert result["reason"] == "already_configured"


async def test_bluetooth_adds_timer_on_the_account_without_asking(
    hass: HomeAssistant,
) -> None:
    """dynamic-devices: a timer on a saved account is added straight away."""
    entry = _account([G2])
    await setup(hass, entry)
    with patch.object(hass.config_entries, "async_reload") as reload:
        result = await _discover(hass, XD["mac"], name=None)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "device_added"
    assert result["description_placeholders"] == {"name": XD["name"]}
    reload.assert_not_called()
    assert [r["cloud_id"] for r in entry.data[CONF_DEVICES]] == ["g2", "xd"]
    assert "xd" in entry.data[CONF_KNOWN_CLOUD_IDS]
    assert set(entry.runtime_data.coordinators) == {"g2", "xd"}
    assert hass.states.get("valve.valve_xd_zone_1") is not None


async def test_bluetooth_reloads_unloaded_account(hass: HomeAssistant) -> None:
    entry = _account([G2])
    entry.add_to_hass(hass)
    with patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        result = await _discover(hass, XD["mac"])
    assert result["reason"] == "device_added"
    reload.assert_called_once_with(entry.entry_id)


async def test_bluetooth_leaves_an_excluded_timer_alone(hass: HomeAssistant) -> None:
    """Unchecked in Reconfigure or deleted from its device page: not re-added."""
    entry = make_entry([G2], **{CONF_KNOWN_CLOUD_IDS: ["g2", "xd"]})
    entry.add_to_hass(hass)
    result = await _discover(hass, XD["mac"])
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "device_excluded"
    assert result["description_placeholders"] == {"name": XD["name"]}
    assert [r["cloud_id"] for r in entry.data[CONF_DEVICES]] == ["g2"]


async def test_bluetooth_asks_on_an_entry_without_known_ids(hass: HomeAssistant) -> None:
    """A legacy entry never recorded what the user left out at setup."""
    entry = _account([G2])
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if k != CONF_KNOWN_CLOUD_IDS}
    )
    result = await _discover(hass, XD["mac"])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "device_added"
    assert sorted(entry.data[CONF_KNOWN_CLOUD_IDS]) == ["g2", "xd"]


async def test_bluetooth_timer_stored_under_another_address(hass: HomeAssistant) -> None:
    """Its cloud_id is already configured, just with a stale MAC."""
    entry = make_entry([G2, {**XD, "mac": None}], **{CONF_KNOWN_CLOUD_IDS: ["g2", "xd"]})
    entry.add_to_hass(hass)
    result = await _discover(hass, XD["mac"])
    assert result["reason"] == "already_configured"


# A WT25's record carries its Wi-Fi MAC; it advertises over BLE from another
# address, under a name built from the Wi-Fi MAC.
WT = record("wt", "44:67:55:0A:1B:2C", hardware="WT25G2-0001", firmware="0096", stations=12)
WT_BLE, WT_NAME = "44:67:55:1A:1B:2C", "bhyve_0A1B2C"


async def test_bluetooth_configured_wifi_controller_is_not_offered_again(
    hass: HomeAssistant, cloud: Any
) -> None:
    _account([WT]).add_to_hass(hass)
    cloud.outcome = [WT]
    result = await _discover(hass, WT_BLE, WT_NAME)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert cloud.seen == []


async def test_bluetooth_adds_wifi_controller_on_the_account(
    hass: HomeAssistant, cloud: Any
) -> None:
    entry = _account([G2])
    entry.add_to_hass(hass)
    cloud.outcome = [G2, WT]
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await _discover(hass, WT_BLE, WT_NAME)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "device_added"
    assert [r["cloud_id"] for r in entry.data[CONF_DEVICES]] == ["g2", "wt"]


async def test_bluetooth_lookups_share_one_cloud_call(
    hass: HomeAssistant, cloud: Any
) -> None:
    """Hubs and a neighbour's timers all start flows at once at startup."""
    _account([G2]).add_to_hass(hass)
    first = await _discover(hass, "44:67:55:00:00:77")
    second = await _discover(hass, "44:67:55:00:00:78")
    assert first["step_id"] == second["step_id"] == "bluetooth_confirm"
    assert len(cloud.seen) == 1

    # A lookup that failed isn't kept.
    cloud.outcome = CloudConnectionError()
    with patch(
        "custom_components.orbit_bhyve.config_flow.ACCOUNT_LOOKUP_TTL_SEC", 0
    ):
        await _discover(hass, "44:67:55:00:00:79")
        await _discover(hass, "44:67:55:00:00:7A")
    assert len(cloud.seen) == 3


async def test_bluetooth_timer_added_to_account_after_discovery(
    hass: HomeAssistant, cloud: Any
) -> None:
    """Not on the account when it was first heard; confirming looks again."""
    entry = _account([G2])
    entry.add_to_hass(hass)
    cloud.outcome = [G2]
    result = await _discover(hass, XD["mac"])
    assert result["step_id"] == "bluetooth_confirm"
    cloud.outcome = [G2, XD]
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "device_added"
    assert [r["cloud_id"] for r in entry.data[CONF_DEVICES]] == ["g2", "xd"]


async def test_bluetooth_device_on_no_account(hass: HomeAssistant, cloud: Any) -> None:
    _account([G2]).add_to_hass(hass)
    result = await _discover(hass, "44:67:55:00:00:77")
    assert result["step_id"] == "bluetooth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "not_on_account"


@pytest.mark.parametrize("outcome, error", [
    (CloudConnectionError(), "cannot_connect"),
    (CloudKeyNotFound(), "unknown"),
    (RuntimeError(), "unknown"),
])
async def test_bluetooth_cloud_down_can_be_retried(
    hass: HomeAssistant, cloud: Any, outcome: Exception, error: str
) -> None:
    entry = _account([G2])
    entry.add_to_hass(hass)
    cloud.outcome = outcome
    # The automatic lookup failed, so the card shows instead.
    result = await _discover(hass, XD["mac"])
    assert result["step_id"] == "bluetooth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    cloud.outcome = [G2, XD]
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "device_added"
    assert [r["cloud_id"] for r in entry.data[CONF_DEVICES]] == ["g2", "xd"]


@pytest.mark.parametrize("outcome, reason", [
    (CloudAuthError(), "invalid_auth"),
    ([], "no_devices"),
])
async def test_bluetooth_cloud_failure_a_retry_wont_fix(
    hass: HomeAssistant, cloud: Any, outcome: Any, reason: str
) -> None:
    _account([G2]).add_to_hass(hass)
    cloud.outcome = outcome
    result = await _discover(hass, XD["mac"])
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


async def test_bluetooth_race_with_record_already_stored(
    hass: HomeAssistant, cloud: Any
) -> None:
    """The record landed (e.g. by reconfigure) while the card was up."""
    entry = _account([G2])
    entry.add_to_hass(hass)
    cloud.outcome = [G2]
    result = await _discover(hass, XD["mac"])
    # Same cloud_id already stored, but under a different (stale) address.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_DEVICES: [G2, {**XD, "mac": None}]}
    )
    cloud.outcome = [G2, XD]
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


@pytest.mark.parametrize(
    "bad",
    [
        "AA:BB:CC:DD:EE:FF",
        "AA:BB:CC:DD:EE:FF=notanumber",
        "AA:BB:CC:DD:EE:FF=65536",
        "nonsense=0xEB42",
        "AA:BB:CC:DD:EE:FF=0xEB42, 11:22:33:44:55:66",
    ],
)
async def test_options_flow_rejects_bad_hub_mesh_overrides(
    hass: HomeAssistant, bad: str
) -> None:
    entry = await _loaded_entry(hass, [G2])
    result = await hass.config_entries.options.async_init(entry.entry_id)
    new = {
        CONF_DEFAULT_DURATION: 300,
        CONF_IDLE_DISCONNECT: 30,
        CONF_POLL_IDLE: 900,
        CONF_POLL_WATERING: 20,
        CONF_FLOW_COUNTS_PER_GALLON: 1000,
        CONF_MESH_STATUS_POLL: False,
        CONF_HUB_MESH_OVERRIDES: bad,
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], new)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"
    assert result["errors"] == {CONF_HUB_MESH_OVERRIDES: "invalid_hub_mesh_overrides"}
    assert entry.options == {}
    # The form keeps what was typed, so only the bad pair needs fixing.
    defaults = {
        str(key): key.default() for key in result["data_schema"].schema
    }
    assert defaults[CONF_HUB_MESH_OVERRIDES] == bad
    assert defaults[CONF_POLL_IDLE] == 900

    fixed = {**new, CONF_HUB_MESH_OVERRIDES: "aa:bb:cc:dd:ee:ff=0xEB42, 11:22:33:44:55:66=9021"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], fixed)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == fixed
