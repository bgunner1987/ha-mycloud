"""Config, reauth and options flows against real Home Assistant."""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry
from wdnas_client.exceptions import InvalidLoginError, RequestFailedError

from custom_components.mycloud.const import (
    CONF_DRIVE_DEVICES,
    CONF_POWER_PROBE_INTERVAL,
    CONF_POWER_PROBE_METHOD,
    CONF_SLEEP_AWARE_ENABLED,
    CONF_SSH_PASSWORD,
    CONF_SSH_PORT,
    CONF_SSH_USERNAME,
    CONF_UPDATE_INTERVAL,
    DOMAIN,
    HOST,
    PASSWORD,
    USERNAME,
    VERSION,
)

from .conftest import ENTRY_DATA, LEGACY_OPTIONS, NAS_SERIAL, FakeNAS

USER_INPUT = {HOST: " 192.0.2.10 ", USERNAME: "admin", PASSWORD: "test-password", VERSION: 5}


@pytest.fixture
def mock_setup_entry() -> Generator[AsyncMock]:
    with patch("custom_components.mycloud.async_setup_entry", return_value=True) as mock:
        yield mock


async def _start(hass: HomeAssistant) -> dict:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    return result


async def test_user_flow_creates_entry_with_sleep_aware_off(
    hass: HomeAssistant, nas: FakeNAS, mock_setup_entry: AsyncMock
) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "WD My Cloud Integration"
    assert result["data"] == ENTRY_DATA
    assert result["options"] == {
        CONF_UPDATE_INTERVAL: 600,
        CONF_POWER_PROBE_INTERVAL: 10,
        CONF_POWER_PROBE_METHOD: "hdparm",
        CONF_SLEEP_AWARE_ENABLED: False,
        CONF_SSH_PORT: 22,
        CONF_SSH_USERNAME: "root",
        CONF_SSH_PASSWORD: "",
        CONF_DRIVE_DEVICES: "/dev/sda,/dev/sdc",
    }
    assert result["result"].unique_id == NAS_SERIAL
    # The connection test logged in once with the stripped host.
    assert nas.clients[0].credentials == ("admin", "test-password", "192.0.2.10", 5)
    assert mock_setup_entry.call_count == 1


async def test_invalid_drive_devices_are_rejected_before_connecting(
    hass: HomeAssistant, nas: FakeNAS, mock_setup_entry: AsyncMock
) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, CONF_DRIVE_DEVICES: "/dev/sda1; rm -rf /"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_DRIVE_DEVICES: "invalid_drive_devices"}
    assert nas.clients == []


@pytest.mark.parametrize(
    ("login_failure", "failure", "error"),
    [
        (InvalidLoginError("bad password"), None, "auth"),
        (RequestFailedError(401), None, "auth"),
        (RequestFailedError(403), None, "auth"),
        (None, aiohttp.ClientConnectorError(None, OSError("refused")), "connection"),
        (None, TimeoutError(), "connection"),
        (None, OSError("host unreachable"), "connection"),
        (None, RequestFailedError(500), "unknown"),
    ],
)
async def test_user_flow_errors_and_recovery(
    hass: HomeAssistant, nas: FakeNAS, mock_setup_entry: AsyncMock,
    login_failure, failure, error,
) -> None:
    result = await _start(hass)
    nas.login_failure = login_failure
    nas.failure = failure
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    nas.login_failure = None
    nas.failure = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_user_flow_without_serial_number_reports_unknown(
    hass: HomeAssistant, nas: FakeNAS, mock_setup_entry: AsyncMock
) -> None:
    nas.snapshot["device_info"]["serial_number"] = ""
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["errors"] == {"base": "unknown"}


async def test_user_flow_closes_an_open_client_session(
    hass: HomeAssistant, nas: FakeNAS, mock_setup_entry: AsyncMock
) -> None:
    session = AsyncMock(closed=False)
    original = nas.factory

    def factory(*args):
        client = original(*args)
        client.session = session
        return client

    nas.login_failure = InvalidLoginError("bad password")
    with patch("custom_components.mycloud.config_flow.nas_client", factory):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["errors"] == {"base": "auth"}
    session.close.assert_awaited_once()


async def test_same_nas_twice_aborts_and_updates_host(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry,
    mock_setup_entry: AsyncMock,
) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, HOST: "192.0.2.99"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert legacy_entry.data[HOST] == "192.0.2.99"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_reauth_stores_new_credentials_and_reloads(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    result = await legacy_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"]["host"] == "192.0.2.10"

    nas.login_failure = InvalidLoginError("still wrong")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {USERNAME: "admin", PASSWORD: "wrong"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "auth"}

    nas.login_failure = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {USERNAME: "admin2", PASSWORD: "new-password"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert legacy_entry.data == {**ENTRY_DATA, USERNAME: "admin2", PASSWORD: "new-password"}
    assert legacy_entry.options == LEGACY_OPTIONS
    # The reload logged in with the new credentials.
    assert nas.clients[-1].credentials[:2] == ("admin2", "new-password")


async def test_reauth_refuses_a_different_nas(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    nas.snapshot["device_info"]["serial_number"] = "WD-OTHER-NAS"
    result = await legacy_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {USERNAME: "admin", PASSWORD: "new-password"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert legacy_entry.data == ENTRY_DATA


async def test_options_flow_saves_and_normalizes_drive_devices(
    hass: HomeAssistant, legacy_entry: MockConfigEntry
) -> None:
    result = await hass.config_entries.options.async_init(legacy_entry.entry_id)
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DRIVE_DEVICES: "/dev/sda;reboot"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_DRIVE_DEVICES: "invalid_drive_devices"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_SLEEP_AWARE_ENABLED: True,
            CONF_SSH_PASSWORD: "ssh-secret",
            CONF_POWER_PROBE_INTERVAL: 30,
            CONF_DRIVE_DEVICES: " /dev/sda, /dev/sdb ",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert legacy_entry.options == {
        **LEGACY_OPTIONS,
        CONF_SLEEP_AWARE_ENABLED: True,
        CONF_SSH_PASSWORD: "ssh-secret",
        CONF_POWER_PROBE_INTERVAL: 30,
        CONF_DRIVE_DEVICES: "/dev/sda,/dev/sdb",
    }


async def test_options_flow_rejects_too_short_probe_interval(
    hass: HomeAssistant, legacy_entry: MockConfigEntry
) -> None:
    from homeassistant.data_entry_flow import InvalidData

    result = await hass.config_entries.options.async_init(legacy_entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_POWER_PROBE_INTERVAL: 5}
        )
