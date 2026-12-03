"""Repair issues: device problems only the user can fix.

None of these are fixable from the Repairs dialog itself; each one says what
to do and goes away on its own once the cause is gone.

- `bootloader_<cloud_id>`: the timer is stuck in its bootloader after a failed
  firmware update. Raised and cleared from the coordinator after every update.
- `missing_network_key_<cloud_id>`: the cloud returned no BLE network key, so
  the device has no connection and no entities. Fixed by a refresh.
- `unsupported_model_<cloud_id>`: hardware this integration doesn't know how
  to talk to yet.

The last two are re-evaluated whenever the device list changes.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import BHyveConfigEntry
    from .devices import BHyveBleDeviceBase

ISSUES_URL = "https://github.com/ljmerza/orbit-bhyve-ble/issues"
RECOVERY_URL = "https://github.com/ljmerza/orbit-bhyve-ble/blob/main/docs/firmware-recovery.md"


def _bootloader_issue_id(cloud_id: str) -> str:
    return f"bootloader_{cloud_id}"


@callback
def async_sync_bootloader_issue(hass: HomeAssistant, device: BHyveBleDeviceBase) -> None:
    """Raise or clear the stuck-in-bootloader issue for one device."""
    issue_id = _bootloader_issue_id(device.cloud_id)
    if device.connection is not None and device.connection.in_bootloader:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="bootloader",
            translation_placeholders={"name": device.name, "mac": device.mac},
            learn_more_url=RECOVERY_URL,
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


@callback
def async_sync_device_issues(hass: HomeAssistant, entry: BHyveConfigEntry) -> None:
    """Raise or clear the per-record issues for every configured device."""
    runtime = entry.runtime_data
    for cloud_id, record in runtime.records.items():
        coord = runtime.coordinators.get(cloud_id)
        name = str(record.get("name") or cloud_id)
        placeholders = {
            "name": name,
            "hardware": str(record.get("hardware") or "?"),
            "firmware": str(record.get("firmware") or "?"),
        }
        unsupported_id = f"unsupported_model_{cloud_id}"
        key_id = f"missing_network_key_{cloud_id}"
        if coord is None:
            ir.async_create_issue(
                hass,
                DOMAIN,
                unsupported_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="unsupported_model",
                translation_placeholders=placeholders,
                learn_more_url=ISSUES_URL,
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, unsupported_id)
        if coord is not None and coord.device.connection is None:
            ir.async_create_issue(
                hass,
                DOMAIN,
                key_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="missing_network_key",
                translation_placeholders=placeholders,
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, key_id)


@callback
def async_clear_device_issues(hass: HomeAssistant, cloud_ids: set[str]) -> None:
    """Drop every issue of devices that are no longer configured."""
    for cloud_id in cloud_ids:
        for issue_id in (
            _bootloader_issue_id(cloud_id),
            f"unsupported_model_{cloud_id}",
            f"missing_network_key_{cloud_id}",
        ):
            ir.async_delete_issue(hass, DOMAIN, issue_id)
