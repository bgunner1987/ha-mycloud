"""Sleep-aware polling (SSH power probe) against real Home Assistant."""

from __future__ import annotations

import logging

import asyncssh
import pytest
from pytest_homeassistant.common import MockConfigEntry
from wdnas_client.exceptions import InvalidLoginError

from custom_components.mycloud.const import (
    CONF_POWER_PROBE_METHOD,
    CONF_SLEEP_AWARE_ENABLED,
    CONF_SSH_PORT,
    DOMAIN,
    MAX_POWER_PROBE_BACKOFF,
    PROBE_METHOD_SMARTCTL_SAT,
)
from custom_components.mycloud.diagnostics import async_get_config_entry_diagnostics
from custom_components.mycloud.power_probe import PowerProbeError
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import MATCH_ALL, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.translation import async_get_translations

from .conftest import (
    ALL_ACTIVE,
    ALL_STANDBY,
    NAS_SERIAL,
    SLEEP_AWARE_OPTIONS,
    FakeNAS,
    FakeProbe,
    LoopClock,
    make_disk,
    store_cache,
)

CPU = "sensor.test_nas_cpu_usage"
PROBE_SENSOR = "sensor.my_cloud_power_probe"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry, clock: LoopClock) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await clock.wait_for_sleep()
    await hass.async_block_till_done()


def _connect_error() -> PowerProbeError:
    error = PowerProbeError("connect failed", stage="connect", detail="connect_failed")
    error.__cause__ = asyncssh.KeyExchangeFailed("no matching key exchange")
    return error


async def test_cached_snapshot_is_shown_without_waking_the_disks(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)

    assert sleep_aware_entry.state is ConfigEntryState.LOADED
    state = hass.states.get(CPU)
    assert state.state == "7"
    assert state.attributes["data_stale"] is True
    assert hass.states.get("sensor.test_nas_disk_sda_sleeping").state == "on"
    assert hass.states.get(PROBE_SENSOR).state == "standby"
    # Sleeping disks: the WD API was not touched.
    assert nas.calls == []

    # The disks wake up: one full snapshot is read in the wake phase.
    probe.states = dict(ALL_ACTIVE)
    nas.snapshot["system_status"]["cpu"] = 23
    await clock.next_cycle(hass)
    assert hass.states.get(CPU).state == "23"
    assert hass.states.get(CPU).attributes["data_stale"] is False
    assert nas.calls.count("system_info") == 1
    assert clock.delays == [10.0, 10.0]


async def test_failed_probe_makes_entities_unavailable_and_backs_off(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry, caplog,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    caplog.clear()

    probe.error = _connect_error()
    for _ in range(9):
        await clock.next_cycle(hass)

    assert hass.states.get(CPU).state == STATE_UNAVAILABLE
    assert hass.states.get("sensor.test_nas_disk_sda_sleeping").state == STATE_UNAVAILABLE
    diagnostic = hass.states.get(PROBE_SENSOR)
    assert diagnostic.state == "probe_error"
    assert diagnostic.attributes["power_probe_error_type"] == "algorithm_negotiation_failed"
    # Doubling pauses after each failure, capped at 15 minutes.
    assert clock.delays == [10.0, 20.0, 40.0, 80.0, 160.0, 320.0, 640.0, 900.0, 900.0, 900.0]
    assert MAX_POWER_PROBE_BACKOFF == 900
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "password" not in caplog.text.lower()

    probe.error = None
    await clock.next_cycle(hass)
    assert hass.states.get(CPU).state == "7"
    assert clock.delays[-1] == 10.0
    assert "SSH power probe recovered after 9 failed cycle(s)" in caplog.text


async def test_without_cache_entities_appear_after_first_wake_snapshot(
    hass: HomeAssistant, nas: FakeNAS, probe: FakeProbe, clock: LoopClock,
    sleep_aware_entry: MockConfigEntry,
) -> None:
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    assert hass.states.get(PROBE_SENSOR) is not None
    assert hass.states.get(CPU) is None
    assert nas.calls == []

    probe.states = dict(ALL_ACTIVE)
    await clock.next_cycle(hass)
    assert hass.states.get(CPU).state == "7"
    assert hass.states.get("sensor.test_nas_disk_sdc_temperature").state == "36.0"

    # Later snapshots do not add the entities a second time.
    await clock.next_cycle(hass)
    assert len(hass.states.async_entity_ids("sensor")) == 1 + 5 + 2 * 6 + 4


async def test_unload_before_first_snapshot_removes_pending_listener(
    hass: HomeAssistant, nas: FakeNAS, probe: FakeProbe, clock: LoopClock,
    sleep_aware_entry: MockConfigEntry,
) -> None:
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    coordinator = sleep_aware_entry.runtime_data

    assert await hass.config_entries.async_unload(sleep_aware_entry.entry_id)
    await hass.async_block_till_done()
    assert sleep_aware_entry.state is ConfigEntryState.NOT_LOADED
    assert coordinator.power_probe_task is None
    assert probe.closed >= 1
    checks = probe.checks
    # No further probes run after unloading.
    for _ in range(5):
        await hass.async_block_till_done()
    assert probe.checks == checks


async def test_rejected_api_credentials_in_background_start_reauth(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)

    nas.login_failure = InvalidLoginError("rejected")
    probe.states = dict(ALL_ACTIVE)
    await clock.next_cycle(hass)

    assert hass.states.get(CPU).state == STATE_UNAVAILABLE
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_failed_api_poll_keeps_entities_unavailable_until_next_success(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry, caplog,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    await _setup(hass, sleep_aware_entry, clock)
    assert hass.states.get(CPU).state == "7"
    coordinator = sleep_aware_entry.runtime_data

    nas.failure = TimeoutError()
    coordinator._wake_poll_pending = True
    await clock.next_cycle(hass)
    assert hass.states.get(CPU).state == STATE_UNAVAILABLE
    await clock.next_cycle(hass)
    assert hass.states.get(CPU).state == STATE_UNAVAILABLE
    assert nas.calls.count("system_info") == 2  # setup wake poll + failed poll

    # No rapid retry: the next poll waits for the configured API interval.
    nas.failure = None
    coordinator._last_api_attempt_at = "2020-01-01T00:00:00+00:00"
    coordinator._last_full_update = "2020-01-01T00:00:00+00:00"
    await clock.next_cycle(hass)
    assert hass.states.get(CPU).state == "7"
    assert "WD API snapshot recovered" in caplog.text


async def test_diagnostics_without_cache_export_no_secrets(
    hass: HomeAssistant, nas: FakeNAS, probe: FakeProbe, clock: LoopClock,
    sleep_aware_entry: MockConfigEntry,
) -> None:
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    result = await async_get_config_entry_diagnostics(hass, sleep_aware_entry)
    assert result["has_api_cache"] is False
    assert result["probe_loop_running"] is True
    assert result["next_power_probe_delay_seconds"] == 10.0
    text = repr(result)
    assert SLEEP_AWARE_OPTIONS["ssh_password"] not in text
    assert "test-password" not in text


async def test_options_change_reloads_with_new_probe_method(
    hass: HomeAssistant, nas: FakeNAS, probe: FakeProbe, clock: LoopClock,
    sleep_aware_entry: MockConfigEntry,
) -> None:
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    old = sleep_aware_entry.runtime_data
    result = await hass.config_entries.options.async_init(sleep_aware_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_POWER_PROBE_METHOD: PROBE_METHOD_SMARTCTL_SAT}
    )
    await hass.async_block_till_done()
    await clock.wait_for_sleep()
    new = sleep_aware_entry.runtime_data
    assert new is not old
    assert old.power_probe_task is None
    assert new.power_client.probe_method == PROBE_METHOD_SMARTCTL_SAT
    assert new.runtime_diagnostics["configured_power_probe_method"] == PROBE_METHOD_SMARTCTL_SAT


async def test_removing_the_entry_deletes_snapshot_and_host_key_pin(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    key = f"mycloud.sleep_aware.{sleep_aware_entry.entry_id}"
    await _setup(hass, sleep_aware_entry, clock)
    assert key in hass_storage

    assert await hass.config_entries.async_remove(sleep_aware_entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage
    assert probe.closed >= 1


# One complete WD API snapshot: everything the integration may ever ask the NAS for.
FULL_SNAPSHOT = [
    "enter", "system_info", "system_status", "device_info", "system_version", "exit",
]


async def test_exactly_one_snapshot_per_wake_phase_and_nothing_else(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    """Setup, listeners, device updates and diagnostics must not cost a request."""
    store_cache(hass_storage, sleep_aware_entry)
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    for states in (
        ALL_STANDBY,
        {**ALL_ACTIVE, "/dev/sda": "standby"},
        {**ALL_ACTIVE, "/dev/sdc": "unknown"},
        ALL_STANDBY,
    ):
        probe.states = dict(states)
        await clock.next_cycle(hass)
        # An unknown state is checked again after about 2 and 5 seconds.
        while clock.delays[-1] != 10.0:
            await clock.next_cycle(hass)
    await async_get_config_entry_diagnostics(hass, sleep_aware_entry)
    await sleep_aware_entry.runtime_data.async_request_refresh()
    await hass.async_block_till_done()
    assert nas.clients == []

    probe.states = dict(ALL_ACTIVE)
    for _ in range(5):
        await clock.next_cycle(hass)
    assert nas.calls == FULL_SNAPSHOT

    probe.states = dict(ALL_STANDBY)
    for _ in range(3):
        await clock.next_cycle(hass)
    assert nas.calls == FULL_SNAPSHOT


async def test_one_ssh_check_per_cycle(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    assert probe.checks == 1
    for _ in range(4):
        await clock.next_cycle(hass)
    assert probe.checks == 5


async def test_reload_and_options_change_do_not_wake_the_disks(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    assert await hass.config_entries.async_reload(sleep_aware_entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(sleep_aware_entry.entry_id)
    await hass.config_entries.options.async_configure(result["flow_id"], {CONF_SSH_PORT: 2222})
    await hass.async_block_till_done()
    assert sleep_aware_entry.state is ConfigEntryState.LOADED
    assert hass.states.get(CPU).state == "7"
    assert nas.clients == []


async def test_new_disk_appears_with_the_wake_snapshot_only_if_configured(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    nas.snapshot["system_info"]["disks"] = [
        make_disk("sda", "DISK-new"), make_disk("sdb", "DISK-unconfigured"),
        make_disk("sdc", "DISK-sdc"),
    ]
    probe.states = dict(ALL_ACTIVE)
    await clock.next_cycle(hass)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, "DISK-new_disk_sleep")
    assert not registry.async_get_entity_id("sensor", DOMAIN, "DISK-unconfigured_disk_sleep")
    # The replaced disk no longer follows the power state of its old slot.
    assert hass.states.get("sensor.test_nas_disk_sda_sleeping").state == STATE_UNAVAILABLE
    assert nas.calls == FULL_SNAPSHOT


async def test_sleeping_follows_the_disk_when_the_nas_swaps_the_paths(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    # The NAS restarts and gives each disk the path of the other one.
    nas.snapshot["system_info"]["disks"] = [
        make_disk("sda", "DISK-sdc"), make_disk("sdc", "DISK-sda"),
    ]
    probe.states = dict(ALL_ACTIVE)
    await clock.next_cycle(hass)
    probe.states = {**ALL_ACTIVE, "/dev/sda": "standby"}
    await clock.next_cycle(hass)
    registry = er.async_get(hass)
    states = {
        serial: hass.states.get(
            registry.async_get_entity_id("sensor", DOMAIN, f"{serial}_disk_sleep")
        ).state
        for serial in ("DISK-sda", "DISK-sdc")
    }
    assert states == {"DISK-sda": "off", "DISK-sdc": "on"}

    # A disk at a path that is not configured has no known power state.
    nas.snapshot["system_info"]["disks"][1]["name"] = "sdd"
    probe.states = dict(ALL_STANDBY)
    await clock.next_cycle(hass)
    probe.states = dict(ALL_ACTIVE)
    await clock.next_cycle(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, "DISK-sda_disk_sleep")
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE


async def test_only_the_probe_sensor_records_its_attributes(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    """The attributes change every few seconds and would fill the database."""
    store_cache(hass_storage, sleep_aware_entry)
    await _setup(hass, sleep_aware_entry, clock)
    recorded = [
        state.entity_id
        for state in hass.states.async_all("sensor")
        if MATCH_ALL not in state.state_info["unrecorded_attributes"]
    ]
    assert recorded == [PROBE_SENSOR]


async def test_probe_sensor_joins_the_nas_device(
    hass: HomeAssistant, nas: FakeNAS, probe: FakeProbe, clock: LoopClock,
    sleep_aware_entry: MockConfigEntry,
) -> None:
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)
    device_id = er.async_get(hass).async_get(PROBE_SENSOR).device_id
    device_registry = dr.async_get(hass)
    assert device_registry.async_get(device_id).name == "WD My Cloud"

    probe.states = dict(ALL_ACTIVE)
    await clock.next_cycle(hass)
    device = device_registry.async_get(device_id)
    assert device.name == "Test NAS"
    assert device.identifiers == {(DOMAIN, NAS_SERIAL)}
    assert er.async_get(hass).async_get(CPU).device_id == device_id


async def test_probe_sensor_reports_unknown_states_as_unknown(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.states = {**ALL_ACTIVE, "/dev/sda": "unknown"}
    await _setup(hass, sleep_aware_entry, clock)
    while clock.delays[-1] != 10.0:
        await clock.next_cycle(hass)
    assert hass.states.get(PROBE_SENSOR).state == "unknown"
    # Not confirmed since the start, so not guessed either.
    assert hass.states.get("sensor.test_nas_disk_sda_sleeping").state == STATE_UNAVAILABLE
    assert nas.clients == []


async def test_unexpected_error_does_not_end_the_probe_loop(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry, caplog,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.states = dict(ALL_STANDBY)
    await _setup(hass, sleep_aware_entry, clock)

    probe.error = KeyError("unexpected")
    for _ in range(3):
        await clock.next_cycle(hass)
    assert caplog.text.count("Unexpected error in the power probe loop") == 1
    assert nas.clients == []

    probe.error = None
    probe.states = dict(ALL_ACTIVE)
    await clock.next_cycle(hass)
    assert nas.calls == FULL_SNAPSHOT


@pytest.mark.parametrize(("error_type", "issue"), [
    ("authentication_failed", "ssh_authentication_failed"),
    ("host_key_mismatch", "ssh_host_key_mismatch"),
    ("device_missing", "ssh_drive_device_missing"),
    ("program_missing", "ssh_probe_program_missing"),
])
async def test_lasting_fixable_probe_failure_raises_a_repair_issue(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry, error_type: str, issue: str,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.error = PowerProbeError("failed", stage="connect", error_type=error_type)
    await _setup(hass, sleep_aware_entry, clock)
    await clock.next_cycle(hass)
    registry = ir.async_get(hass)
    issue_id = f"ssh_power_probe_{sleep_aware_entry.entry_id}"
    # Two failures may be the SSH session limit of the NAS.
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    await clock.next_cycle(hass)
    raised = registry.async_get_issue(DOMAIN, issue_id)
    assert raised.translation_key == issue
    assert not raised.is_fixable
    texts = (await async_get_translations(hass, "en", "issues", [DOMAIN]))
    description = texts[f"component.{DOMAIN}.issues.{issue}.description"]
    assert sleep_aware_entry.title in description.format(**raised.translation_placeholders)

    probe.error = None
    probe.states = dict(ALL_STANDBY)
    await clock.next_cycle(hass)
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    assert nas.clients == []


async def test_unreachable_nas_raises_no_repair_issue_and_switching_off_clears_it(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, probe: FakeProbe,
    clock: LoopClock, sleep_aware_entry: MockConfigEntry,
) -> None:
    store_cache(hass_storage, sleep_aware_entry)
    probe.error = PowerProbeError("failed", stage="connect", error_type="connection_failed")
    await _setup(hass, sleep_aware_entry, clock)
    for _ in range(4):
        await clock.next_cycle(hass)
    registry = ir.async_get(hass)
    issue_id = f"ssh_power_probe_{sleep_aware_entry.entry_id}"
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    probe.error = PowerProbeError("failed", stage="connect", error_type="host_key_mismatch")
    await clock.next_cycle(hass)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None
    result = await hass.config_entries.options.async_init(sleep_aware_entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SLEEP_AWARE_ENABLED: False}
    )
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, issue_id) is None
