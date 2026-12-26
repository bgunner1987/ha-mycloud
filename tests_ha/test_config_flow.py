"""Config, reauth and options flows against real Home Assistant."""

from __future__ import annotations

from collections.abc import Generator
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from pytest_homeassistant.common import MockConfigEntry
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
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData

from .conftest import (
    ENTRY_DATA,
    LEGACY_OPTIONS,
    NAS_SERIAL,
    FakeNAS,
    FakeProbe,
    LoopClock,
)

USER_INPUT = {HOST: " 192.0.2.10 ", USERNAME: "admin", PASSWORD: "test-password", VERSION: 5}


@pytest.fixture
def mock_setup_entry() -> Generator[AsyncMock]:
    with patch("custom_components.mycloud.async_setup_entry", return_value=None) as mock:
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
    hass: HomeAssistant, nas: FakeNAS, probe: FakeProbe, clock: LoopClock,
    legacy_entry: MockConfigEntry,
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
            CONF_DRIVE_DEVICES: " /dev/sda, /dev/sdb ",
        },
    )
    await clock.wait_for_sleep()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert legacy_entry.options == {
        **LEGACY_OPTIONS,
        CONF_SLEEP_AWARE_ENABLED: True,
        CONF_SSH_PASSWORD: "ssh-secret",
        CONF_DRIVE_DEVICES: "/dev/sda,/dev/sdb",
    }


@pytest.mark.parametrize("interval", [CONF_POWER_PROBE_INTERVAL, CONF_UPDATE_INTERVAL])
async def test_intervals_cannot_be_configured(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry, interval: str
) -> None:
    result = await hass.config_entries.options.async_init(legacy_entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(result["flow_id"], {interval: 900})
    result = await _start(hass)
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {**USER_INPUT, interval: 900}
        )


async def test_options_flow_keeps_intervals_stored_by_older_versions(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        legacy_entry,
        options={**LEGACY_OPTIONS, CONF_UPDATE_INTERVAL: 900, CONF_POWER_PROBE_INTERVAL: 45},
    )
    assert await hass.config_entries.async_setup(legacy_entry.entry_id)
    before = legacy_entry.runtime_data
    assert before.update_interval == timedelta(seconds=900)

    result = await hass.config_entries.options.async_init(legacy_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SSH_PORT: 2222}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert legacy_entry.options == {
        **LEGACY_OPTIONS,
        CONF_UPDATE_INTERVAL: 900,
        CONF_POWER_PROBE_INTERVAL: 45,
        CONF_SSH_PORT: 2222,
    }
    # Reloaded, and the stored interval is still in effect.
    assert legacy_entry.runtime_data is not before
    assert legacy_entry.runtime_data.update_interval == timedelta(seconds=900)
    assert legacy_entry.runtime_data.runtime_diagnostics["power_probe_interval_seconds"] == 45


async def test_reconfigure_recovers_from_errors_and_reloads_once(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry, caplog
) -> None:
    assert await hass.config_entries.async_setup(legacy_entry.entry_id)
    result = await legacy_entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    new_data = {HOST: " 192.0.2.50 ", USERNAME: "admin2", PASSWORD: "new-password", VERSION: 2}

    nas.failure = TimeoutError()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], new_data)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "connection"}
    assert legacy_entry.data == ENTRY_DATA

    nas.failure = None
    nas.clients.clear()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], new_data)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert legacy_entry.data == {**new_data, HOST: "192.0.2.50"}
    assert legacy_entry.options == LEGACY_OPTIONS
    # One login by the flow and one by the reloaded entry, both with the new data.
    assert [client.credentials for client in nas.clients] == [
        ("admin2", "new-password", "192.0.2.50", 2)
    ] * 2
    assert "update listener" not in caplog.text


async def test_reconfigure_refuses_a_different_nas(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    nas.snapshot["device_info"]["serial_number"] = "WD-OTHER-NAS"
    result = await legacy_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**ENTRY_DATA, HOST: "192.0.2.50"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert legacy_entry.data == ENTRY_DATA


async def test_reconfigure_of_an_old_entry_without_unique_id(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    old_entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=None, data=dict(ENTRY_DATA),
        options=dict(LEGACY_OPTIONS),
    )
    old_entry.add_to_hass(hass)
    result = await old_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], dict(ENTRY_DATA))
    # The other entry already is this NAS.
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"

    nas.snapshot["device_info"]["serial_number"] = "WD-OTHER-NAS"
    result = await old_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], dict(ENTRY_DATA))
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert old_entry.unique_id == "WD-OTHER-NAS"
