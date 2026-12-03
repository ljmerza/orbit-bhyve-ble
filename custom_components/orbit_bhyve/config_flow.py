"""Config flow for the Orbit B-Hyve BLE integration.

Two-step setup:
  1. Email + password → cloud login + device discovery.
  2. Device picker — uncheck any to exclude.

Reconfigure flow (⋮ → Reconfigure) re-runs discovery against the same account
and re-shows the picker, so a device bought after setup can be added without
deleting the entry — entry.data[CONF_DEVICES] is otherwise a frozen snapshot
that async_setup_entry never refreshes.

Reauth flow re-prompts only the password.
Options flow exposes polling intervals + idle disconnect.

Bluetooth discovery: a timer advertising the B-Hyve service starts a flow.
With no account set up yet it leads into the normal login; with one, confirming
looks the timer up on the saved account(s) and adds just that device in place.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Newer Home Assistant swaps voluptuous for probatio at import time
    # (homeassistant.install_as_voluptuous), so that's what these schemas
    # really are there. Older releases import plain voluptuous.
    import probatio as vol
else:
    import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .cloud import CloudAuthError, CloudConnectionError, CloudKeyNotFound, OrbitCloudClient
from .const import (
    CONF_DEFAULT_DURATION,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_FLOW_COUNTS_PER_GALLON,
    CONF_HUB_MESH_OVERRIDES,
    CONF_MESH_STATUS_POLL,
    CONF_IDLE_DISCONNECT,
    CONF_INCLUDE,
    CONF_KNOWN_CLOUD_IDS,
    CONF_PASSWORD,
    CONF_POLL_IDLE,
    CONF_POLL_WATERING,
    DEFAULT_DURATION,
    DEFAULT_FLOW_COUNTS_PER_GALLON,
    DEFAULT_HUB_MESH_OVERRIDES,
    DEFAULT_MESH_STATUS_POLL,
    DEFAULT_IDLE_DISCONNECT,
    DEFAULT_POLL_IDLE,
    DEFAULT_POLL_WATERING,
    DOMAIN,
)
from .coordinator import BHyveConfigEntry
from .merge import default_selection, merge_device_lists, next_known_ids

if TYPE_CHECKING:
    # Type-only: importing the bluetooth component pulls in usb/pyserial.
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak

_LOGGER = logging.getLogger(__name__)


class BHyveConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._email: str | None = None
        self._password: str | None = None
        self._discovered: list[dict[str, Any]] = []
        # Bluetooth-discovery-only state.
        self._discovery_address: str | None = None
        self._discovery_name: str | None = None
        # Reconfigure-only state.
        self._stored: list[dict[str, Any]] = []      # entry.data[CONF_DEVICES]
        self._catalogue: list[dict[str, Any]] = []   # discovered + stored-only survivors
        self._default_ids: list[str] = []            # picker pre-check set

    async def _async_discover(self) -> str | None:
        """Run cloud discovery into self._discovered.

        Returns a strings.json error key, or None on success. Shared by the
        setup, reconfigure and reconfigure-auth steps so all three classify
        cloud failures identically.
        """
        client = OrbitCloudClient(async_get_clientsession(self.hass))
        try:
            self._discovered = await client.discover(self._email or "", self._password or "")
        except CloudAuthError:
            return "invalid_auth"
        except CloudConnectionError:
            return "cannot_connect"
        except CloudKeyNotFound as err:
            _LOGGER.error("Network key fetch failed: %s", err)
            return "unknown"
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error during discovery")
            return "unknown"
        return None if self._discovered else "no_devices"

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            self._email = user_input[CONF_EMAIL].strip()
            self._password = user_input[CONF_PASSWORD]

            await self.async_set_unique_id(self._email.lower())
            self._abort_if_unique_id_configured()

            error = await self._async_discover()
            if error is None:
                return await self.async_step_pick_devices()
            errors["base"] = error

        schema = vol.Schema({
            vol.Required(CONF_EMAIL, default=self._email or ""): str,
            vol.Required(CONF_PASSWORD): str,
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    def _picker_form(
        self, step_id: str, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Shared device-picker form for the setup and reconfigure paths."""
        stored_ids = {r["cloud_id"] for r in self._stored}
        discovered_ids = {r["cloud_id"] for r in self._discovered}

        options_list = [
            SelectOptionDict(
                value=d["cloud_id"],
                label=f"{d['name']} ({d['hardware']} fw{d['firmware']})"
                + (
                    ""
                    if d["cloud_id"] in discovered_ids
                    else "  —  no longer on the Orbit account"
                ),
            )
            for d in self._catalogue
        ]
        schema = vol.Schema({
            vol.Required(CONF_INCLUDE, default=self._default_ids): SelectSelector(
                SelectSelectorConfig(
                    options=options_list,
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                )
            ),
        })
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "count": str(len(self._catalogue)),
                "new": str(len([c for c in self._default_ids if c not in stored_ids])),
                "missing": str(
                    len([r for r in self._catalogue if r["cloud_id"] not in discovered_ids])
                ),
            },
        )

    async def async_step_pick_devices(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._catalogue = list(self._discovered)
        self._default_ids = [d["cloud_id"] for d in self._discovered]

        if user_input is not None:
            included = set(user_input[CONF_INCLUDE] or [])
            if not included:
                # vol.Required accepts [] on a multi-select, and an empty device
                # list makes async_setup_entry return False — the entry would be
                # bricked with nothing but a log warning to explain it.
                return self._picker_form("pick_devices", {"base": "no_devices_selected"})
            kept = [d for d in self._discovered if d["cloud_id"] in included]
            return self.async_create_entry(
                title=self._email or "B-Hyve",
                data={
                    CONF_EMAIL: self._email,
                    CONF_PASSWORD: self._password,
                    CONF_DEVICES: kept,
                    CONF_KNOWN_CLOUD_IDS: next_known_ids(None, [], self._default_ids),
                },
                options={
                    CONF_DEFAULT_DURATION: DEFAULT_DURATION,
                    CONF_IDLE_DISCONNECT: DEFAULT_IDLE_DISCONNECT,
                    CONF_POLL_IDLE: DEFAULT_POLL_IDLE,
                    CONF_POLL_WATERING: DEFAULT_POLL_WATERING,
                    CONF_FLOW_COUNTS_PER_GALLON: DEFAULT_FLOW_COUNTS_PER_GALLON,
                    CONF_MESH_STATUS_POLL: DEFAULT_MESH_STATUS_POLL,
                },
            )

        return self._picker_form("pick_devices")

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """⋮ → Reconfigure: re-run cloud discovery and re-show the device picker.

        Saved credentials are reused silently; only a CloudAuthError drops the
        user to a password prompt.
        """
        entry = self._get_reconfigure_entry()
        self._email = entry.data.get(CONF_EMAIL)
        self._password = entry.data.get(CONF_PASSWORD)
        self._stored = list(entry.data.get(CONF_DEVICES, []))

        if not (self._email and self._password):
            return await self.async_step_reconfigure_auth()

        error = await self._async_discover()
        if error == "invalid_auth":
            return await self.async_step_reconfigure_auth()
        if error is not None:
            # No form is on screen yet, so there's nowhere to render an inline
            # error — abort with a reason the user can read, entry untouched.
            return self.async_abort(reason=error)
        return await self.async_step_reconfigure_devices()

    async def async_step_reconfigure_auth(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Password re-prompt when the saved credential no longer authenticates.

        The password captured here is written back to entry.data by the finish
        path, so a reconfigure doubles as a reauth.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            self._password = user_input[CONF_PASSWORD]
            error = await self._async_discover()
            if error is None:
                return await self.async_step_reconfigure_devices()
            errors["base"] = error

        return self.async_show_form(
            step_id="reconfigure_auth",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            errors=errors,
            description_placeholders={"email": self._email or ""},
        )

    async def async_step_reconfigure_devices(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        stored_ids = [r["cloud_id"] for r in self._stored]
        discovered_ids = {r["cloud_id"] for r in self._discovered}

        # Catalogue = fresh discovery, plus still-configured devices the cloud no
        # longer returns. Keeping the vanished ones visible and pre-checked is
        # deliberate: discover() silently skips bridges and anything without a
        # mesh_id, so a partial response must not delete a working BLE device.
        self._catalogue = list(self._discovered) + [
            r for r in self._stored if r["cloud_id"] not in discovered_ids
        ]
        known = entry.data.get(CONF_KNOWN_CLOUD_IDS)  # None => pre-reconfigure entry
        catalogue_ids = [r["cloud_id"] for r in self._catalogue]
        self._default_ids = default_selection(stored_ids, known, catalogue_ids)

        if user_input is not None:
            included = set(user_input[CONF_INCLUDE] or [])
            if not included:
                return self._picker_form(
                    "reconfigure_devices", {"base": "no_devices_selected"}
                )
            self.hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    CONF_PASSWORD: self._password,  # picked up if reconfigure_auth ran
                    CONF_DEVICES: merge_device_lists(
                        self._stored, self._discovered, included
                    ),
                    CONF_KNOWN_CLOUD_IDS: next_known_ids(
                        known, stored_ids, catalogue_ids
                    ),
                },
            )
            # A loaded entry adds/removes the picked devices in place through
            # its update listener; one that isn't loaded needs a reload to
            # pick the new list up at all.
            if entry.state is not ConfigEntryState.LOADED:
                await self.hass.config_entries.async_reload(entry.entry_id)
            return self.async_abort(reason="reconfigure_successful")

        return self._picker_form("reconfigure_devices")

    def _get_reconfigure_entry(self) -> ConfigEntry:
        # Deliberately shadows HA >= 2024.11's ConfigFlow._get_reconfigure_entry
        # so this flow still works on the 2024.6 floor declared in hacs.json —
        # same trick as _get_reauth_entry below.
        return self._entry_from_context()

    def _entry_from_context(self) -> ConfigEntry:
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None:  # pragma: no cover - HA only starts these flows for an entry
            raise config_entries.UnknownEntry(self.context["entry_id"])
        return entry

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        self._email = entry_data.get(CONF_EMAIL)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            entry = self._get_reauth_entry()
            password = user_input[CONF_PASSWORD]
            client = OrbitCloudClient(async_get_clientsession(self.hass))
            try:
                await client.login(self._email or entry.data[CONF_EMAIL], password)
            except CloudAuthError:
                errors["base"] = "invalid_auth"
            except CloudConnectionError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error during re-authentication")
                errors["base"] = "unknown"
            else:
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_PASSWORD: password},
                )
                # The password is only used for cloud calls, never at runtime, so
                # a loaded entry needs no reload (which would only bounce every
                # BLE session).
                if entry.state is not ConfigEntryState.LOADED:
                    await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            errors=errors,
            description_placeholders={"email": self._email or ""},
        )

    def _get_reauth_entry(self) -> ConfigEntry:
        return self._entry_from_context()

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """A timer advertising the B-Hyve service is in range."""
        address = discovery_info.address.upper()
        await self.async_set_unique_id(address)
        # Matches an earlier "Ignore" of this timer (an ignored entry keyed on
        # its address); account entries are keyed on the email instead.
        self._abort_if_unique_id_configured()
        for entry in self._async_current_entries(include_ignore=False):
            for record in entry.data.get(CONF_DEVICES, []):
                if (record.get("mac") or "").upper() == address:
                    return self.async_abort(reason="already_configured")
        self._discovery_address = address
        self._discovery_name = discovery_info.name or address
        self.context["title_placeholders"] = {"name": self._discovery_name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm, then sign in (no account yet) or add the timer to its account."""
        if user_input is None:
            self._set_confirm_only()
            return self.async_show_form(
                step_id="bluetooth_confirm",
                description_placeholders={
                    "name": self._discovery_name or "",
                    "address": self._discovery_address or "",
                },
            )

        accounts = [
            entry
            for entry in self._async_current_entries(include_ignore=False)
            if entry.data.get(CONF_EMAIL) and entry.data.get(CONF_PASSWORD)
        ]
        if not accounts:
            return await self.async_step_user()

        error: str | None = None
        for entry in accounts:
            self._email = entry.data[CONF_EMAIL]
            self._password = entry.data[CONF_PASSWORD]
            if (error := await self._async_discover()) is not None:
                continue
            record = next(
                (
                    r for r in self._discovered
                    if (r.get("mac") or "").upper() == self._discovery_address
                ),
                None,
            )
            if record is None:
                continue
            return await self._async_add_discovered_record(entry, record)
        return self.async_abort(reason=error or "not_on_account")

    async def _async_add_discovered_record(
        self, entry: ConfigEntry, record: dict[str, Any]
    ) -> ConfigFlowResult:
        """Append one record to an account entry without touching the others.

        Appended rather than merged: merging would also refresh every other
        record, and a changed record makes the entry reload. Only this
        device's cloud_id becomes "known", so other new hardware on the
        account still shows up pre-checked in the reconfigure picker.
        """
        stored: list[dict[str, Any]] = list(entry.data.get(CONF_DEVICES, []))
        stored_ids = [r["cloud_id"] for r in stored if r.get("cloud_id")]
        if record["cloud_id"] in stored_ids:
            return self.async_abort(reason="already_configured")
        self.hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_DEVICES: [*stored, record],
                CONF_KNOWN_CLOUD_IDS: next_known_ids(
                    entry.data.get(CONF_KNOWN_CLOUD_IDS), stored_ids, [record["cloud_id"]]
                ),
            },
        )
        if entry.state is not ConfigEntryState.LOADED:
            await self.hass.config_entries.async_reload(entry.entry_id)
        return self.async_abort(
            reason="device_added", description_placeholders={"name": record["name"]}
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: BHyveConfigEntry) -> BHyveOptionsFlow:
        return BHyveOptionsFlow(entry)


class BHyveOptionsFlow(config_entries.OptionsFlow):
    def __init__(self, entry: BHyveConfigEntry) -> None:
        self.entry = entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        opts = self.entry.options
        schema = vol.Schema({
            vol.Required(CONF_DEFAULT_DURATION,
                         default=opts.get(CONF_DEFAULT_DURATION, DEFAULT_DURATION)):
                vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Required(CONF_IDLE_DISCONNECT,
                         default=opts.get(CONF_IDLE_DISCONNECT, DEFAULT_IDLE_DISCONNECT)):
                vol.All(vol.Coerce(int), vol.Range(min=0, max=3600)),
            vol.Required(CONF_POLL_IDLE,
                         default=opts.get(CONF_POLL_IDLE, DEFAULT_POLL_IDLE)):
                vol.All(vol.Coerce(int), vol.Range(min=10, max=86400)),
            vol.Required(CONF_POLL_WATERING,
                         default=opts.get(CONF_POLL_WATERING, DEFAULT_POLL_WATERING)):
                vol.All(vol.Coerce(int), vol.Range(min=5, max=600)),
            vol.Required(CONF_FLOW_COUNTS_PER_GALLON,
                         default=opts.get(CONF_FLOW_COUNTS_PER_GALLON,
                                          DEFAULT_FLOW_COUNTS_PER_GALLON)):
                vol.All(vol.Coerce(int), vol.Range(min=1, max=100000)),
            vol.Required(CONF_MESH_STATUS_POLL,
                         default=opts.get(CONF_MESH_STATUS_POLL,
                                          DEFAULT_MESH_STATUS_POLL)):
                bool,
            vol.Optional(CONF_HUB_MESH_OVERRIDES,
                         default=opts.get(CONF_HUB_MESH_OVERRIDES,
                                          DEFAULT_HUB_MESH_OVERRIDES)):
                str,
        })
        return self.async_show_form(step_id="init", data_schema=schema)
