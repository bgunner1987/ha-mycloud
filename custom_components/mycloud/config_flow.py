"""Config and options flows for My Cloud."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from wdnas_client import client as nas_client

from .api_diagnostics import describe_api_error
from .const import (
    API_TIMEOUT,
    CONF_DRIVE_DEVICES,
    CONF_POWER_PROBE_INTERVAL,
    CONF_POWER_PROBE_METHOD,
    CONF_SLEEP_AWARE_ENABLED,
    CONF_SSH_PASSWORD,
    CONF_SSH_PORT,
    CONF_SSH_USERNAME,
    CONF_UPDATE_INTERVAL,
    DEFAULT_DRIVE_DEVICES,
    DEFAULT_POWER_PROBE_INTERVAL,
    DEFAULT_POWER_PROBE_METHOD,
    DEFAULT_SSH_PORT,
    DEFAULT_SSH_USERNAME,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    HOST,
    MIN_POWER_PROBE_INTERVAL,
    PASSWORD,
    PROBE_METHOD_HDPARM,
    PROBE_METHOD_SMARTCTL_SAT,
    USERNAME,
    VERSION,
)
from .power_probe import parse_drive_devices

_LOGGER = logging.getLogger(__name__)

_PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)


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


async def _async_try_connect(data: Mapping[str, Any]) -> tuple[str | None, dict[str, str]]:
    """Return the serial number, or the form error for a failed login."""
    try:
        serial_number = await _async_read_serial_number(data)
    except (TimeoutError, aiohttp.ClientError, OSError):
        return None, {"base": "connection"}
    except Exception as err:
        if describe_api_error(err).error_type == "authentication_failed":
            return None, {"base": "auth"}
        _LOGGER.exception("Unexpected error while connecting to the My Cloud NAS")
        return None, {"base": "unknown"}
    return serial_number, {}


def _validate_drive_devices(value: str) -> str:
    """Validate submitted text, never use this function in a frontend schema."""
    if not isinstance(value, str):
        raise TypeError("Drive devices must be comma-separated text")
    return ",".join(parse_drive_devices(value))


class MyCloudOptionsFlowHandler(config_entries.OptionsFlow):
    """Manage polling and optional SSH sleep-awareness."""

    async def async_step_init(self, user_input=None):
        errors = {}
        current = dict(self.config_entry.options)
        if user_input is not None:
            current.update(user_input)
            current.setdefault(CONF_POWER_PROBE_INTERVAL, DEFAULT_POWER_PROBE_INTERVAL)
            current.setdefault(CONF_POWER_PROBE_METHOD, DEFAULT_POWER_PROBE_METHOD)
            try:
                current[CONF_DRIVE_DEVICES] = _validate_drive_devices(
                    current.get(CONF_DRIVE_DEVICES, DEFAULT_DRIVE_DEVICES)
                )
            except (TypeError, ValueError):
                errors[CONF_DRIVE_DEVICES] = "invalid_drive_devices"
                if not isinstance(current.get(CONF_DRIVE_DEVICES), str):
                    current[CONF_DRIVE_DEVICES] = ""
            else:
                return self.async_create_entry(title="", data=current)

        options_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_POWER_PROBE_METHOD,
                    default=current.get(
                        CONF_POWER_PROBE_METHOD, DEFAULT_POWER_PROBE_METHOD
                    ),
                ): vol.In({
                    PROBE_METHOD_HDPARM: "hdparm",
                    PROBE_METHOD_SMARTCTL_SAT: "smartctl (SAT)",
                }),
                vol.Optional(
                    CONF_POWER_PROBE_INTERVAL,
                    default=current.get(
                        CONF_POWER_PROBE_INTERVAL, DEFAULT_POWER_PROBE_INTERVAL
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=MIN_POWER_PROBE_INTERVAL)),
                vol.Optional(
                    CONF_UPDATE_INTERVAL,
                    default=current.get(
                        CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=30)),
                vol.Optional(
                    CONF_SLEEP_AWARE_ENABLED,
                    default=current.get(CONF_SLEEP_AWARE_ENABLED, False),
                ): bool,
                vol.Optional(
                    CONF_SSH_PORT,
                    default=current.get(CONF_SSH_PORT, DEFAULT_SSH_PORT),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                vol.Optional(
                    CONF_SSH_USERNAME,
                    default=current.get(CONF_SSH_USERNAME, DEFAULT_SSH_USERNAME),
                ): vol.All(str, vol.Length(min=1)),
                vol.Optional(
                    CONF_SSH_PASSWORD,
                    default=current.get(CONF_SSH_PASSWORD, ""),
                ): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.PASSWORD,
                        autocomplete="current-password",
                    )
                ),
                vol.Optional(
                    CONF_DRIVE_DEVICES,
                    default=current.get(CONF_DRIVE_DEVICES, DEFAULT_DRIVE_DEVICES),
                ): str,
            }
        )

        return self.async_show_form(
            step_id="init",
            data_schema=options_schema,
            errors=errors,
            description_placeholders={"minimum_interval": "30"},
        )


class MyCloudConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure the WD API connection."""

    VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return MyCloudOptionsFlowHandler()

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        errors = {}
        current = dict(user_input or {})
        current.setdefault(CONF_POWER_PROBE_INTERVAL, DEFAULT_POWER_PROBE_INTERVAL)
        current.setdefault(CONF_POWER_PROBE_METHOD, DEFAULT_POWER_PROBE_METHOD)
        if user_input is not None:
            try:
                current[CONF_DRIVE_DEVICES] = _validate_drive_devices(
                    current.get(CONF_DRIVE_DEVICES, DEFAULT_DRIVE_DEVICES)
                )
            except (TypeError, ValueError):
                errors[CONF_DRIVE_DEVICES] = "invalid_drive_devices"
                if not isinstance(current.get(CONF_DRIVE_DEVICES), str):
                    current[CONF_DRIVE_DEVICES] = ""
            else:
                current[HOST] = current[HOST].strip()
                serial_number, errors = await _async_try_connect(current)
            if not errors:
                await self.async_set_unique_id(serial_number)
                self._abort_if_unique_id_configured(updates={HOST: current[HOST]})
                data = {
                    key: current[key]
                    for key in (HOST, USERNAME, PASSWORD, VERSION)
                }
                options = {
                    key: current[key]
                    for key in (
                        CONF_UPDATE_INTERVAL,
                        CONF_POWER_PROBE_INTERVAL,
                        CONF_POWER_PROBE_METHOD,
                        CONF_SLEEP_AWARE_ENABLED,
                        CONF_SSH_PORT,
                        CONF_SSH_USERNAME,
                        CONF_SSH_PASSWORD,
                        CONF_DRIVE_DEVICES,
                    )
                }
                return self.async_create_entry(
                    title="WD My Cloud Integration", data=data, options=options
                )

        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_POWER_PROBE_METHOD,
                    default=current.get(
                        CONF_POWER_PROBE_METHOD, DEFAULT_POWER_PROBE_METHOD
                    ),
                ): vol.In({
                    PROBE_METHOD_HDPARM: "hdparm",
                    PROBE_METHOD_SMARTCTL_SAT: "smartctl (SAT)",
                }),
                vol.Optional(
                    CONF_POWER_PROBE_INTERVAL,
                    default=current.get(
                        CONF_POWER_PROBE_INTERVAL, DEFAULT_POWER_PROBE_INTERVAL
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=MIN_POWER_PROBE_INTERVAL)),
                vol.Required(HOST, default=current.get(HOST, vol.UNDEFINED)): str,
                vol.Required(USERNAME, default=current.get(USERNAME, vol.UNDEFINED)): str,
                vol.Required(
                    PASSWORD, default=current.get(PASSWORD, vol.UNDEFINED)
                ): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.PASSWORD,
                        autocomplete="current-password",
                    )
                ),
                vol.Required(
                    VERSION, default=current.get(VERSION, vol.UNDEFINED)
                ): vol.All(vol.Coerce(int), vol.In([2, 5])),
                vol.Optional(
                    CONF_UPDATE_INTERVAL,
                    default=current.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=30)),
                vol.Optional(
                    CONF_SLEEP_AWARE_ENABLED,
                    default=current.get(CONF_SLEEP_AWARE_ENABLED, False),
                ): bool,
                vol.Optional(
                    CONF_SSH_PORT, default=current.get(CONF_SSH_PORT, DEFAULT_SSH_PORT)
                ): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=65535)
                ),
                vol.Optional(
                    CONF_SSH_USERNAME,
                    default=current.get(CONF_SSH_USERNAME, DEFAULT_SSH_USERNAME),
                ): vol.All(str, vol.Length(min=1)),
                vol.Optional(
                    CONF_SSH_PASSWORD, default=current.get(CONF_SSH_PASSWORD, "")
                ): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.PASSWORD,
                        autocomplete="current-password",
                    )
                ),
                vol.Optional(
                    CONF_DRIVE_DEVICES,
                    default=current.get(CONF_DRIVE_DEVICES, DEFAULT_DRIVE_DEVICES),
                ): str,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={"minimum_interval": "30"},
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
            data_schema=vol.Schema(
                {
                    vol.Required(
                        USERNAME,
                        default=(user_input or entry.data).get(USERNAME, vol.UNDEFINED),
                    ): str,
                    vol.Required(PASSWORD): _PASSWORD_SELECTOR,
                }
            ),
            errors=errors,
            description_placeholders={"host": entry.data[HOST]},
        )
