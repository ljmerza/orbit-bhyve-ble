"""Test bootstrap.

The integration's package __init__ pulls in Home Assistant (voluptuous, etc.),
which we don't want to require just to exercise the pure protocol/dispatch
logic. Register a lightweight `orbit_bhyve` namespace package whose __path__
points at the real source dir, so relative imports inside the submodules resolve
without executing the HA-heavy __init__. connection.py's only HA import is
function-local, so importing the device/protocol modules needs just bleak +
cryptography, both available.
"""
from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path
import sys
import types

_CC = Path(__file__).resolve().parent.parent / "custom_components"

if "orbit_bhyve" not in sys.modules:
    pkg = types.ModuleType("orbit_bhyve")
    pkg.__path__ = [str(_CC / "orbit_bhyve")]
    sys.modules["orbit_bhyve"] = pkg


# ─── Home Assistant fixtures (HA-driven tests only) ──────────────────────────
# Defined only when an HA test plugin is installed (pytest-homeassistant from HA
# 2026.11, pytest-homeassistant-custom-component before that), so the HA-less
# job keeps collecting nothing but the shim above. HA-driven modules import the
# integration as custom_components.orbit_bhyve (pytest.ini puts the repo root
# on sys.path), the way Home Assistant loads it.
if find_spec("pytest_homeassistant") or find_spec(
    "pytest_homeassistant_custom_component"
):
    from collections.abc import Generator
    from unittest.mock import patch

    import pytest

    @pytest.fixture
    def ha_ready(
        enable_custom_integrations: None, enable_bluetooth: None
    ) -> Generator[None]:
        """Custom integrations on, bluetooth set up with one connectable
        scanner, and no real BLE: polls return the device's current state. The
        first poll counts as the first reach, so entities come up available
        the way they do once a real timer answers."""

        async def _no_ble_poll(self):  # type: ignore[no-untyped-def]
            if self.state.last_successful_poll is None:
                self._mark_reached()
            return self.state

        with (
            patch(
                "homeassistant.components.bluetooth.async_scanner_count",
                return_value=1,
            ),
            patch(
                "custom_components.orbit_bhyve.devices.ht25.BHyveHT25Device.refresh_state",
                _no_ble_poll,
            ),
            patch(
                "custom_components.orbit_bhyve.devices.protobuf.BHyveProtobufDevice.refresh_state",
                _no_ble_poll,
            ),
        ):
            yield
