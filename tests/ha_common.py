"""Shared records and entry helpers for the HA-driven tests."""
from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

# The HA test plugin's helpers, re-exported for the test modules. Core's
# pytest-homeassistant covers HA 2026.11 and later;
# pytest-homeassistant-custom-component the older releases CI still tests. Same
# helpers, different package; only one is ever installed.
try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_time_changed,
        mock_restore_cache_with_extra_data,
    )
except ImportError:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,  # noqa: F401  # re-exported, see above
        mock_restore_cache_with_extra_data,  # noqa: F401  # re-exported, see above
    )

from custom_components.orbit_bhyve.const import (
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_PASSWORD,
    DOMAIN,
)

KEY = "0123456789abcdef0123456789abcdef"

def record(cloud_id: str, mac: str, hardware: str = "HT25G2-0001", **over: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "cloud_id": cloud_id,
        "name": f"Valve {cloud_id}",
        "mac": mac,
        "type": "sprinkler_timer",
        "hardware": hardware,
        "firmware": "0111",
        "stations": 1,
        "mesh_id": "mesh-1",
        "mesh_device_id": 0x47D7,
        "bridge_device_id": None,
        "hub_mesh_device_id": None,
        "network_key": KEY,
        "battery_pct": 80,
        "battery_mv": 3000,
    }
    rec.update(over)
    return rec


G2 = record("g2", "44:67:55:00:00:01")
MESH = record("mesh", "44:67:55:00:00:02", hardware="HT25-0000", firmware="0085")
XD = record("xd", "44:67:55:00:00:03", hardware="HT34A-0001", firmware="0107", stations=4)


def make_entry(devices: list[dict[str, Any]], **data: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="a@b.c",
        unique_id="a@b.c",
        data={CONF_EMAIL: "a@b.c", CONF_PASSWORD: "pw", CONF_DEVICES: devices, **data},
        options={},
    )


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
