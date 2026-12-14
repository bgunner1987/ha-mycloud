"""Sleep-aware polling (SSH power probe) against real Home Assistant."""

from __future__ import annotations

import logging

import asyncssh
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from wdnas_client.exceptions import InvalidLoginError

from custom_components.mycloud.const import (
    CONF_POWER_PROBE_METHOD,
    DOMAIN,
    MAX_POWER_PROBE_BACKOFF,
    PROBE_METHOD_SMARTCTL_SAT,
)
from custom_components.mycloud.diagnostics import async_get_config_entry_diagnostics
from custom_components.mycloud.power_probe import PowerProbeError

from .conftest import (
    ALL_ACTIVE,
    ALL_STANDBY,
    SLEEP_AWARE_OPTIONS,
    FakeNAS,
    FakeProbe,
    LoopClock,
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
    hass.config_entries.async_update_entry(
        sleep_aware_entry,
        options={**sleep_aware_entry.options, CONF_POWER_PROBE_METHOD: PROBE_METHOD_SMARTCTL_SAT},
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
