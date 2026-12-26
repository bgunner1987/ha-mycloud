"""Config and options flows for My Cloud."""

import asyncio
from collections.abc import Mapping
import logging
from typing import Any, override

import aiohttp
import probatio
from wdnas_client import client as nas_client

from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api_diagnostics import describe_api_error
from .const import (
    API_TIMEOUT,
    CONF_DRIVE_DEVICES,
    CONF_POWER_PROBE_METHOD,
    CONF_SLEEP_AWARE_ENABLED,
    CONF_SSH_PASSWORD,
    CONF_SSH_PORT,
    CONF_SSH_USERNAME,
    DEFAULT_DRIVE_DEVICES,
    DEFAULT_POWER_PROBE_METHOD,
    DEFAULT_SSH_PORT,
    DEFAULT_SSH_USERNAME,
    DOMAIN,
    HOST,
    PASSWORD,
    PROBE_METHOD_HDPARM,
    PROBE_METHOD_SMARTCTL_SAT,
    USERNAME,
    VERSION,
)
from .coordinator import MyCloudConfigEntry
from .power_probe import parse_drive_devices

_LOGGER = logging.getLogger(__name__)

_PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)
_CONNECTION_KEYS = (HOST, USERNAME, PASSWORD, VERSION)


async def _async_read_serial_number(data: Mapping[str, Any]) -> str:
    """Log in to the WD API once and return the NAS serial number."""
    api = nas_client(data[USERNAME], data[PASSWORD], data[HOST], data[VERSION])
    try:
        async with asyncio.timeout(API_TIMEOUT), api:
            device_info = await api.device_info()
    finally:
        # wdnas-client leaves its session open when the login fails.
        session = api.session
        if session is not None and not session.closed:
            await session.close()
    serial_number = device_info.get("serial_number")
    if not isinstance(serial_number, str) or not serial_number:
        raise ValueError("The NAS reported no serial number")
    return serial_number


async def _async_try_connect(
    data: Mapping[str, Any],
) -> tuple[str | None, dict[str, str]]:
    """Return the serial number, or the form error for a failed login."""
    try:
        serial_number = await _async_read_serial_number(data)
    except TimeoutError, aiohttp.ClientError, OSError:
        return None, {"base": "connection"}
    except Exception as err:
        if describe_api_error(err).error_type == "authentication_failed":
            return None, {"base": "auth"}
        _LOGGER.exception("Unexpected error while connecting to the My Cloud NAS")
        return None, {"base": "unknown"}
    return serial_number, {}


def _connection_schema(current: Mapping[str, Any]) -> probatio.Schema:
    """Return the fields of the WD API access; the password is never prefilled."""
    return probatio.Schema(
        {
            probatio.Required(HOST, default=current.get(HOST, probatio.UNDEFINED)): str,
            probatio.Required(
                USERNAME, default=current.get(USERNAME, probatio.UNDEFINED)
            ): str,
            probatio.Required(probatio.Secret(PASSWORD)): _PASSWORD_SELECTOR,
            probatio.Required(
                VERSION, default=current.get(VERSION, probatio.UNDEFINED)
            ): probatio.All(probatio.Coerce(int), probatio.In([2, 5])),
        }
    )


def _sleep_aware_schema(current: Mapping[str, Any]) -> probatio.Schema:
    """Return the fields of the optional SSH power probe."""
    return probatio.Schema(
        {
            probatio.Optional(
                CONF_SLEEP_AWARE_ENABLED,
                default=current.get(CONF_SLEEP_AWARE_ENABLED, False),
            ): bool,
            probatio.Optional(
                CONF_POWER_PROBE_METHOD,
                default=current.get(
                    CONF_POWER_PROBE_METHOD, DEFAULT_POWER_PROBE_METHOD
                ),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[PROBE_METHOD_HDPARM, PROBE_METHOD_SMARTCTL_SAT],
                    translation_key="power_probe_method",
                )
            ),
            probatio.Optional(
                CONF_DRIVE_DEVICES,
                default=current.get(CONF_DRIVE_DEVICES, DEFAULT_DRIVE_DEVICES),
            ): str,
            probatio.Optional(
                CONF_SSH_PORT,
                default=current.get(CONF_SSH_PORT, DEFAULT_SSH_PORT),
            ): probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=65535)),
            probatio.Optional(
                CONF_SSH_USERNAME,
                default=current.get(CONF_SSH_USERNAME, DEFAULT_SSH_USERNAME),
            ): probatio.All(str, probatio.Length(min=1)),
            probatio.Optional(
                probatio.Secret(CONF_SSH_PASSWORD),
                default=current.get(CONF_SSH_PASSWORD, ""),
            ): _PASSWORD_SELECTOR,
        }
    )


def _normalize_drive_devices(user_input: dict[str, Any]) -> dict[str, str]:
    """Normalize the submitted device paths, or return the form error."""
    try:
        devices = parse_drive_devices(user_input[CONF_DRIVE_DEVICES])
    except ValueError:
        return {CONF_DRIVE_DEVICES: "invalid_drive_devices"}
    user_input[CONF_DRIVE_DEVICES] = ",".join(devices)
    return {}


class MyCloudOptionsFlowHandler(OptionsFlowWithReload):
    """Manage the optional SSH sleep-awareness."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the sleep-aware settings; this contacts nothing."""
        errors: dict[str, str] = {}
        # Keeps the intervals that versions before 1.5.0 offered here.
        current = {**self.config_entry.options, **(user_input or {})}
        if user_input is not None:
            errors = _normalize_drive_devices(current)
            if not errors:
                return self.async_create_entry(data=current)
        return self.async_show_form(
            step_id="init", data_schema=_sleep_aware_schema(current), errors=errors
        )


class MyCloudConfigFlow(ConfigFlow, domain=DOMAIN):
    """Configure the WD API connection."""

    VERSION = 2

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: MyCloudConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return MyCloudOptionsFlowHandler()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a NAS after one successful login."""
        errors: dict[str, str] = {}
        current = dict(user_input or {})
        if user_input is not None:
            current[HOST] = current[HOST].strip()
            serial_number = None
            errors = _normalize_drive_devices(current)
            if not errors:
                serial_number, errors = await _async_try_connect(current)
            if not errors:
                await self.async_set_unique_id(serial_number)
                self._abort_if_unique_id_configured(updates={HOST: current[HOST]})
                data = {key: current.pop(key) for key in _CONNECTION_KEYS}
                return self.async_create_entry(
                    title="WD My Cloud Integration", data=data, options=current
                )
        return self.async_show_form(
            step_id="user",
            data_schema=_connection_schema(current).extend(
                _sleep_aware_schema(current).schema
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change address, credentials or firmware version of the same NAS."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        current = {**entry.data, **(user_input or {})}
        if user_input is not None:
            current[HOST] = current[HOST].strip()
            serial_number, errors = await _async_try_connect(current)
            if not errors:
                await self.async_set_unique_id(serial_number)
                if entry.unique_id is None:
                    self._abort_if_unique_id_configured()
                else:
                    self._abort_if_unique_id_mismatch(reason="wrong_device")
                return self.async_update_reload_and_abort(entry, data=current)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_connection_schema(current),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Ask for new WD credentials after the NAS rejected the stored ones."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Check the new credentials against the same NAS and reload."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            serial_number, errors = await _async_try_connect(
                {**entry.data, **user_input}
            )
            if not errors:
                if entry.unique_id is not None:
                    await self.async_set_unique_id(serial_number)
                    self._abort_if_unique_id_mismatch(reason="wrong_device")
                return self.async_update_reload_and_abort(
                    entry, data_updates=user_input
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        USERNAME, default=(user_input or entry.data)[USERNAME]
                    ): str,
                    probatio.Required(probatio.Secret(PASSWORD)): _PASSWORD_SELECTOR,
                }
            ),
            errors=errors,
            description_placeholders={"host": entry.data[HOST]},
        )
