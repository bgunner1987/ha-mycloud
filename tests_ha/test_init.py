"""Setup, devices, entities, unloading and migration against real Home Assistant."""

from __future__ import annotations

import logging

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry
from wdnas_client.exceptions import InvalidLoginError, RequestFailedError

from custom_components.mycloud.const import (
    CONF_POWER_PROBE_INTERVAL,
    CONF_SSH_USERNAME,
    DOMAIN,
    INTEGRATION_VERSION,
)
from custom_components.mycloud.diagnostics import async_get_config_entry_diagnostics

from .conftest import ENTRY_DATA, LEGACY_OPTIONS, NAS_SERIAL, FakeNAS


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_legacy_setup_creates_devices_linked_by_device_id(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry, caplog
) -> None:
    caplog.set_level(logging.WARNING)
    await _setup(hass, legacy_entry)
    assert legacy_entry.state is ConfigEntryState.LOADED

    dev_reg = dr.async_get(hass)
    nas_device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, NAS_SERIAL), legacy_entry.entry_id
    )
    assert nas_device is not None
    assert nas_device.name == "Test NAS"
    assert nas_device.via_device_id is None
    for child in ("DISK-sda", "DISK-sdc", "VOL-1"):
        device = dev_reg.async_get_device_by_identifier(
            (DOMAIN, child), legacy_entry.entry_id
        )
        assert device is not None, child
        assert device.via_device_id == nas_device.id
    # No deprecated device registry usage is reported for this integration.
    assert "via_device" not in caplog.text
    assert "deprecated" not in caplog.text


async def test_entity_names_combine_device_and_entity_name(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    await _setup(hass, legacy_entry)

    expectations = {
        "sensor.test_nas_cpu_usage": ("Test NAS CPU Usage", "7"),
        "sensor.test_nas_memory_usage": ("Test NAS Memory Usage", "40.0"),
        "sensor.test_nas_disk_sda_temperature": ("Test NAS Disk sda Temperature", "31.0"),
        "sensor.test_nas_disk_sdc_healthy": ("Test NAS Disk sdc Healthy", "on"),
        "sensor.test_nas_volume_1_mounted": ("Test NAS Volume 1 Mounted", "on"),
    }
    for entity_id, (name, value) in expectations.items():
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        assert state.attributes["friendly_name"] == name
        assert state.state == value

    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, legacy_entry.entry_id)
    assert len(entries) == 5 + 2 * 6 + 4
    assert all(entry.unique_id and entry.device_id for entry in entries)
    assert len({entry.unique_id for entry in entries}) == len(entries)


async def test_entry_without_unique_id_gets_the_serial_number(
    hass: HomeAssistant, nas: FakeNAS
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data=dict(ENTRY_DATA), options=dict(LEGACY_OPTIONS)
    )
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    assert entry.unique_id == NAS_SERIAL


async def test_existing_unique_id_of_other_entry_is_not_duplicated(
    hass: HomeAssistant, nas: FakeNAS
) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=NAS_SERIAL, data={}).add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data=dict(ENTRY_DATA), options=dict(LEGACY_OPTIONS)
    )
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None


@pytest.mark.parametrize(
    "failure", [TimeoutError(), OSError("unreachable"), RequestFailedError(500)]
)
async def test_unreachable_nas_retries_setup(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry, failure
) -> None:
    nas.failure = failure
    await _setup(hass, legacy_entry)
    assert legacy_entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize(
    "failure", [InvalidLoginError("rejected"), RequestFailedError(401)]
)
async def test_rejected_credentials_start_reauthentication(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry, failure
) -> None:
    nas.login_failure = failure
    await _setup(hass, legacy_entry)
    assert legacy_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_second_403_after_relogin_starts_reauthentication(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    nas.failure = RequestFailedError(403)
    await _setup(hass, legacy_entry)
    assert legacy_entry.state is ConfigEntryState.SETUP_ERROR
    # The coordinator signed in once more before giving up.
    assert nas.calls.count("login") == 1
    assert any(
        flow["context"]["source"] == SOURCE_REAUTH
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    )


async def test_outage_makes_entities_unavailable_and_logs_once(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry, caplog
) -> None:
    await _setup(hass, legacy_entry)
    coordinator = legacy_entry.runtime_data
    caplog.clear()
    caplog.set_level(logging.INFO)

    nas.failure = TimeoutError()
    for _ in range(3):
        await coordinator.async_refresh()
    assert hass.states.get("sensor.test_nas_cpu_usage").state == STATE_UNAVAILABLE
    # Logged once, as info: a NAS that is switched off is no fault.
    messages = [r for r in caplog.records if r.name == "custom_components.mycloud"]
    assert [r.levelno for r in messages] == [logging.INFO]
    assert "unavailable" in messages[0].getMessage()

    nas.failure = None
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.test_nas_cpu_usage").state == "7"
    assert "recovered" in caplog.text


async def test_unload_and_options_reload(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    await _setup(hass, legacy_entry)
    first = legacy_entry.runtime_data
    result = await hass.config_entries.options.async_init(legacy_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SSH_USERNAME: "probe"}
    )
    await hass.async_block_till_done()
    assert legacy_entry.state is ConfigEntryState.LOADED
    assert legacy_entry.runtime_data is not first
    # Reloaded once: the old client was closed, one new one was opened.
    assert nas.calls.count("enter") == 2
    assert nas.calls.count("exit") == 1

    assert await hass.config_entries.async_unload(legacy_entry.entry_id)
    await hass.async_block_till_done()
    assert legacy_entry.state is ConfigEntryState.NOT_LOADED
    assert hass.states.get("sensor.test_nas_cpu_usage").state == STATE_UNAVAILABLE
    # The long-lived legacy client was closed.
    assert nas.calls[-1] == "exit"


async def test_diagnostics_export_no_credentials(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    await _setup(hass, legacy_entry)
    result = await async_get_config_entry_diagnostics(hass, legacy_entry)
    assert result["integration_version"] == INTEGRATION_VERSION
    assert result["last_api_attempt_status"] == "success"
    assert result["entry_data"]["Version"] == 5
    assert result["entry_options"] == {**LEGACY_OPTIONS, "ssh_username": "**REDACTED**"}
    # Disk names have to stay readable: they must match the configured devices.
    assert [disk["name"] for disk in result["snapshot"]["system_info"]["disks"]] == ["sda", "sdc"]
    assert result["snapshot"]["system_version"] == {"firmware": "5.29.102"}
    text = repr(result)
    assert ENTRY_DATA["Password"] not in text
    assert ENTRY_DATA["Username"] not in text
    assert ENTRY_DATA["Host"] not in text
    for private in (NAS_SERIAL, "Test NAS", "DISK-sda", "'Volume 1'"):
        assert private not in text


@pytest.mark.parametrize(("stored", "expected"), [(60, 10), (30, 30)])
async def test_version_1_entry_is_migrated(
    hass: HomeAssistant, nas: FakeNAS, stored: int, expected: int
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, unique_id=NAS_SERIAL, data=dict(ENTRY_DATA),
        options={**LEGACY_OPTIONS, CONF_POWER_PROBE_INTERVAL: stored},
    )
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    assert entry.version == 2
    assert entry.options[CONF_POWER_PROBE_INTERVAL] == expected
    assert entry.state is ConfigEntryState.LOADED
