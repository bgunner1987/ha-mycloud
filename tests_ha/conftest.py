"""Fixtures for tests against a real Home Assistant instance.

The WD API client and the SSH power probe are replaced by fakes; everything
else (config entries, coordinator, entity and device registries) is real.
"""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from copy import deepcopy
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.mycloud.const import (
    CACHE_STORE_KEY,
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
from custom_components.mycloud.coordinator import MyCloudDataUpdateCoordinator
from custom_components.mycloud.power_probe import (
    POWER_ACTIVE,
    POWER_STANDBY,
    SSHPowerStateClient,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

NAS_SERIAL = "WD-TEST-NAS"
ENTRY_DATA = {HOST: "192.0.2.10", USERNAME: "admin", PASSWORD: "test-password", VERSION: 5}
LEGACY_OPTIONS = {
    CONF_UPDATE_INTERVAL: 600,
    CONF_POWER_PROBE_INTERVAL: 10,
    CONF_POWER_PROBE_METHOD: "hdparm",
    CONF_SLEEP_AWARE_ENABLED: False,
    CONF_SSH_PORT: 22,
    CONF_SSH_USERNAME: "root",
    CONF_SSH_PASSWORD: "",
    CONF_DRIVE_DEVICES: "/dev/sda,/dev/sdc",
}
SLEEP_AWARE_OPTIONS = {
    **LEGACY_OPTIONS,
    CONF_SLEEP_AWARE_ENABLED: True,
    CONF_SSH_PASSWORD: "ssh-test-password",
}
ALL_ACTIVE = {"/dev/sda": POWER_ACTIVE, "/dev/sdc": POWER_ACTIVE}
ALL_STANDBY = {"/dev/sda": POWER_STANDBY, "/dev/sdc": POWER_STANDBY}


def make_snapshot() -> dict[str, Any]:
    """Return one complete WD API snapshot with two disks and one volume."""
    disks = [
        {
            "name": name, "sn": f"DISK-{name}", "model": "WD Red", "rev": "01",
            "temp": temp, "size": 4_000_000_000_000, "healthy": True,
            "failed": False, "over_temp": False, "sleep": False,
        }
        for name, temp in (("sda", 31), ("sdc", 36))
    ]
    return {
        "system_info": {
            "disks": disks,
            "volumes": [{
                "id": "VOL-1", "name": "Volume_1", "label": "Volume 1",
                "size": 8_000_000_000_000, "mounted": True, "unlocked": True,
                "encrypted": False,
            }],
            "size": {"total": 8_000_000_000_000, "used": 2_000_000_000_000,
                     "unused": 6_000_000_000_000},
        },
        "system_status": {"cpu": 7, "memory": {"total": 1000, "unused": 600}},
        "device_info": {
            "serial_number": NAS_SERIAL, "name": "Test NAS", "description": "EX2 Ultra",
        },
        "system_version": {"firmware": "5.29.102"},
    }


class FakeNAS:
    """Controls every WD API client the integration creates."""

    def __init__(self) -> None:
        self.snapshot = make_snapshot()
        self.failure: BaseException | None = None
        self.login_failure: BaseException | None = None
        self.calls: list[str] = []
        self.clients: list[FakeClient] = []

    def factory(self, username, password, host, version) -> FakeClient:
        client = FakeClient(self, (username, password, host, version))
        self.clients.append(client)
        return client


class FakeClient:
    def __init__(self, nas: FakeNAS, credentials: tuple) -> None:
        self._nas = nas
        self.credentials = credentials
        self.session = None

    async def __aenter__(self):
        self._nas.calls.append("enter")
        if self._nas.login_failure is not None:
            raise self._nas.login_failure
        return self

    async def __aexit__(self, *exc_info) -> None:
        self._nas.calls.append("exit")

    async def login(self) -> None:
        self._nas.calls.append("login")
        if self._nas.login_failure is not None:
            raise self._nas.login_failure

    async def _read(self, key: str):
        self._nas.calls.append(key)
        if self._nas.failure is not None:
            raise self._nas.failure
        return deepcopy(self._nas.snapshot[key])

    async def system_info(self):
        return await self._read("system_info")

    async def system_status(self):
        return await self._read("system_status")

    async def device_info(self):
        return await self._read("device_info")

    async def system_version(self):
        return await self._read("system_version")


class FakeProbe:
    """Replaces the SSH power probe: returns states or raises an error."""

    def __init__(self) -> None:
        self.states: dict[str, str] = dict(ALL_ACTIVE)
        self.error: BaseException | None = None
        self.checks = 0
        self.closed = 0

    async def check(self) -> dict[str, str]:
        self.checks += 1
        if self.error is not None:
            raise self.error
        return dict(self.states)

    async def close(self) -> None:
        self.closed += 1


class LoopClock:
    """Stands in for the waits of the probe loop, so tests decide when it runs."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self._waiters: list[asyncio.Future] = []

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)
        future = asyncio.get_running_loop().create_future()
        self._waiters.append(future)
        await future

    async def wait_for_sleep(self, count: int = 1) -> None:
        """Let the loop run until it waits again."""
        for _ in range(200):
            if len(self._waiters) >= count:
                return
            await asyncio.sleep(0)
        raise AssertionError("the probe loop did not reach its next wait")

    async def next_cycle(self, hass: HomeAssistant) -> None:
        """End the current wait and run one more probe cycle."""
        await self.wait_for_sleep()
        self._waiters.pop(0).set_result(None)
        await self.wait_for_sleep()
        await hass.async_block_till_done()


@pytest.fixture
def nas() -> Generator[FakeNAS]:
    fake = FakeNAS()
    with (
        patch("custom_components.mycloud.nas_client", fake.factory),
        patch("custom_components.mycloud.config_flow.nas_client", fake.factory),
    ):
        yield fake


@pytest.fixture
def probe() -> Generator[FakeProbe]:
    fake = FakeProbe()
    with (
        patch.object(SSHPowerStateClient, "async_check", fake.check),
        patch.object(SSHPowerStateClient, "async_close", fake.close),
    ):
        yield fake


@pytest.fixture
def clock() -> Generator[LoopClock]:
    fake = LoopClock()
    with patch.object(MyCloudDataUpdateCoordinator, "_async_sleep", fake.sleep):
        yield fake


@pytest.fixture
def legacy_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=NAS_SERIAL, title="WD My Cloud Integration",
        data=dict(ENTRY_DATA), options=dict(LEGACY_OPTIONS),
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def sleep_aware_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=NAS_SERIAL, title="WD My Cloud Integration",
        data=dict(ENTRY_DATA), options=dict(SLEEP_AWARE_OPTIONS),
    )
    entry.add_to_hass(hass)
    # As left by versions before 1.5.0, which gave the sensor no device.
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_power_probe_diagnostic",
        suggested_object_id="my_cloud_power_probe", config_entry=entry,
    )
    return entry


def make_disk(name: str, serial: str, temp: int = 30) -> dict[str, Any]:
    """Return one disk row as system_info reports it."""
    return {**make_snapshot()["system_info"]["disks"][0],
            "name": name, "sn": serial, "temp": temp}


def make_volume(volume_id: str, label: str) -> dict[str, Any]:
    """Return one volume row as system_info reports it."""
    return {**make_snapshot()["system_info"]["volumes"][0], "id": volume_id, "label": label}


def store_cache(hass_storage: dict, entry: MockConfigEntry) -> None:
    """Put a stored snapshot in place, as left by an earlier run."""
    key = f"{CACHE_STORE_KEY}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1, "minor_version": 1, "key": key,
        "data": {
            "data": make_snapshot(),
            "last_full_update": "2026-12-01T08:00:00+00:00",
            "ssh_host_key": "SHA256:test-pin",
        },
    }
