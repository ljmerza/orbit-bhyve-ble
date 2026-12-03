"""Diagnostics dumps for a loaded entry and one that never set up.

Called directly rather than through the HTTP endpoint: the pinned
pytest-homeassistant-custom-component in CI has no diagnostics helpers.
"""
from __future__ import annotations

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402

from custom_components.orbit_bhyve.const import DOMAIN  # noqa: E402
from custom_components.orbit_bhyve.diagnostics import (  # noqa: E402
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)

from ha_common import G2, KEY, MESH, make_entry, setup  # noqa: E402

pytestmark = pytest.mark.usefixtures("ha_ready")

REDACTED = "**REDACTED**"


async def test_entry_and_device_diagnostics(hass: HomeAssistant) -> None:
    entry = make_entry([G2, MESH])
    await setup(hass, entry)

    result = await async_get_config_entry_diagnostics(hass, entry)
    dumped = str(result)
    for secret in ("a@b.c", "pw", KEY):
        assert secret not in dumped, secret
    assert result["entry"]["title"] == REDACTED
    assert {d["name"] for d in result["devices"]} == {"Valve g2", "Valve mesh"}

    device = next(
        d for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if (DOMAIN, "mesh") in d.identifiers
    )
    result = await async_get_device_diagnostics(hass, entry, device)
    assert result["record"][0]["network_key"] == REDACTED
    assert result["device"]["class"] == "BHyveHT25Fw0085Device"
    assert result["device"]["connection"]["is_connected"] is False


async def test_diagnostics_for_an_entry_that_failed_setup(hass: HomeAssistant) -> None:
    entry = make_entry([G2])
    entry.add_to_hass(hass)  # never set up, so no runtime_data
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["devices"] == []
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "g2")}
    )
    result = await async_get_device_diagnostics(hass, entry, device)
    assert result["device"] is None
    assert result["record"][0]["cloud_id"] == "g2"
