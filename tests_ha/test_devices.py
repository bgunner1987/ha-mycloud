"""Devices and entities that appear, change and vanish, and upgrades from 1.4.0."""

from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.mycloud import async_remove_config_entry_device
from custom_components.mycloud.const import DOMAIN

from .conftest import (
    ENTRY_DATA,
    LEGACY_OPTIONS,
    NAS_SERIAL,
    FakeNAS,
    make_disk,
    make_volume,
    store_cache,
)

# Every unique id of version 1.4.0 for the test snapshot, and its successor.
UNIQUE_IDS = {
    **{
        f"{NAS_SERIAL}_{key}": f"{NAS_SERIAL}_{key}"
        for key in (
            "cpu_usage", "memory_usage", "total_storage", "used_storage", "unused_storage",
        )
    },
    **{
        f"DISK-{disk}_disk_{key}": f"DISK-{disk}_disk_{key}"
        for disk in ("sda", "sdc")
        for key in ("temp", "size", "healthy", "sleep", "failed", "over_temp")
    },
    "VOL-1_volume_size": f"{NAS_SERIAL}_volume_VOL-1_size",
    "Test NAS Volume 1_volume_mounted": f"{NAS_SERIAL}_volume_VOL-1_mounted",
    "Test NAS Volume 1_volume_unlocked": f"{NAS_SERIAL}_volume_VOL-1_unlocked",
    "Test NAS Volume 1_volume_encrypted": f"{NAS_SERIAL}_volume_VOL-1_encrypted",
}


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def _device(hass: HomeAssistant, entry: MockConfigEntry, device_id: str):
    return dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, device_id), entry.entry_id
    )


def _unique_ids(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, str]:
    """Return the entity ids of an entry by unique id."""
    return {
        entity.unique_id: entity.entity_id
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


def _old_volume_entities(
    hass: HomeAssistant, entry: MockConfigEntry, names: dict[str, str]
) -> None:
    """Register volume entities as versions before 1.5.0 left them."""
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "VOL-1")}
    )
    for unique_id, object_id in names.items():
        er.async_get(hass).async_get_or_create(
            "sensor", DOMAIN, unique_id, suggested_object_id=object_id,
            config_entry=entry, device_id=device.id,
        )


async def test_upgrade_keeps_every_entity_id(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    device_registry = dr.async_get(hass)
    before = {}
    for index, old_id in enumerate(UNIQUE_IDS):
        device_id = next(
            (part for part in (NAS_SERIAL, "DISK-sda", "DISK-sdc") if old_id.startswith(part)),
            "VOL-1",
        )
        device = device_registry.async_get_or_create(
            config_entry_id=legacy_entry.entry_id, identifiers={(DOMAIN, device_id)}
        )
        # Renamed by the user, so nothing can match by coincidence.
        before[old_id] = er.async_get(hass).async_get_or_create(
            "sensor", DOMAIN, old_id, suggested_object_id=f"my_own_name_{index}",
            config_entry=legacy_entry, device_id=device.id,
        ).entity_id

    await _setup(hass, legacy_entry)

    assert _unique_ids(hass, legacy_entry) == {
        new_id: before[old_id] for old_id, new_id in UNIQUE_IDS.items()
    }
    for entity_id in before.values():
        assert hass.states.get(entity_id).state not in (STATE_UNAVAILABLE, "unknown")


async def test_volume_entities_survive_renaming_the_nas_and_the_volume(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    await _setup(hass, legacy_entry)
    before = _unique_ids(hass, legacy_entry)

    nas.snapshot["device_info"]["name"] = "Renamed"
    nas.snapshot["system_info"]["volumes"][0]["label"] = "Archive"
    assert await hass.config_entries.async_reload(legacy_entry.entry_id)
    await hass.async_block_till_done()
    assert _unique_ids(hass, legacy_entry) == before
    assert hass.states.get("sensor.test_nas_volume_1_mounted").state == "on"
    assert _device(hass, legacy_entry, "VOL-1").name == "Renamed Archive"


async def test_upgrade_after_an_earlier_rename_keeps_the_entity_in_use(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    _old_volume_entities(hass, legacy_entry, {
        "Test NAS Volume 1_volume_mounted": "in_use",
        "Old name Volume 1_volume_mounted": "left_over",
        # Renamed while Home Assistant was not running: only the old name exists.
        "Old name Volume 1_volume_encrypted": "encrypted",
    })
    await _setup(hass, legacy_entry)
    entity_ids = _unique_ids(hass, legacy_entry)
    assert entity_ids[f"{NAS_SERIAL}_volume_VOL-1_mounted"] == "sensor.in_use"
    assert entity_ids[f"{NAS_SERIAL}_volume_VOL-1_encrypted"] == "sensor.encrypted"
    assert entity_ids["Old name Volume 1_volume_mounted"] == "sensor.left_over"


async def test_two_nas_with_the_same_volume_id(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry, caplog
) -> None:
    """Volume numbers repeat on every NAS; the second one used to lose its size."""
    await _setup(hass, legacy_entry)
    nas.snapshot["device_info"].update(serial_number="WD-SECOND", name="Second NAS")
    nas.snapshot["system_info"]["disks"] = [make_disk("sda", "DISK-other")]
    second = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="WD-SECOND",
        data={**ENTRY_DATA, "Host": "192.0.2.20"}, options=dict(LEGACY_OPTIONS),
    )
    second.add_to_hass(hass)
    await _setup(hass, second)
    assert hass.states.get("sensor.second_nas_volume_1_size") is not None
    assert len(_unique_ids(hass, second)) == 5 + 6 + 4
    assert len(_unique_ids(hass, legacy_entry)) == len(UNIQUE_IDS)
    assert "does not generate unique IDs" not in caplog.text


async def test_new_disk_and_volume_are_added_without_a_restart(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    await _setup(hass, legacy_entry)
    nas.snapshot["system_info"]["disks"].append(make_disk("sdd", "DISK-new", 41))
    nas.snapshot["system_info"]["volumes"].append(make_volume("VOL-2", "Volume 2"))
    calls = len(nas.calls)
    await _refresh(hass, legacy_entry)
    # Adding them costs no request beyond the regular poll.
    assert nas.calls[calls:] == ["system_info", "system_status"]
    assert hass.states.get("sensor.test_nas_disk_sdd_temperature").state == "41.0"
    assert hass.states.get("sensor.test_nas_volume_2_mounted").state == "on"

    count = len(hass.states.async_entity_ids("sensor"))
    await _refresh(hass, legacy_entry)
    assert len(hass.states.async_entity_ids("sensor")) == count == len(UNIQUE_IDS) + 6 + 4


async def test_replaced_disk_in_the_same_slot_gets_its_own_entities(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    await _setup(hass, legacy_entry)
    nas.snapshot["system_info"]["disks"][0] = make_disk("sda", "DISK-new", 55)
    await _refresh(hass, legacy_entry)

    entity_ids = _unique_ids(hass, legacy_entry)
    old, new = entity_ids["DISK-sda_disk_temp"], entity_ids["DISK-new_disk_temp"]
    # The values of the new disk do not end up in the history of the old one.
    assert hass.states.get(old).state == STATE_UNAVAILABLE
    assert hass.states.get(new).state == "55.0"


async def test_only_vanished_devices_can_be_deleted_and_may_return(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    await _setup(hass, legacy_entry)
    disks = nas.snapshot["system_info"]["disks"]
    volumes = nas.snapshot["system_info"]["volumes"]
    for device_id in (NAS_SERIAL, "DISK-sda", "DISK-sdc", "VOL-1"):
        assert not await async_remove_config_entry_device(
            hass, legacy_entry, _device(hass, legacy_entry, device_id)
        )

    nas.snapshot["system_info"]["disks"] = disks[1:]
    nas.snapshot["system_info"]["volumes"] = []
    await _refresh(hass, legacy_entry)
    for entity_id in (
        "sensor.test_nas_disk_sda_healthy", "sensor.test_nas_disk_sda_size",
        "sensor.test_nas_volume_1_size", "sensor.test_nas_volume_1_mounted",
    ):
        assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    for device_id, removable in ((NAS_SERIAL, False), ("DISK-sdc", False),
                                 ("DISK-sda", True), ("VOL-1", True)):
        device = _device(hass, legacy_entry, device_id)
        assert device is not None  # Never deleted automatically.
        assert await async_remove_config_entry_device(hass, legacy_entry, device) is removable

    # The user deletes the disk but keeps the volume; then both return.
    dr.async_get(hass).async_remove_device(_device(hass, legacy_entry, "DISK-sda").id)
    await _refresh(hass, legacy_entry)
    nas.snapshot["system_info"]["disks"] = disks
    nas.snapshot["system_info"]["volumes"] = volumes
    await _refresh(hass, legacy_entry)
    assert hass.states.get("sensor.test_nas_disk_sda_healthy").state == "on"
    assert hass.states.get("sensor.test_nas_volume_1_mounted").state == "on"
    assert len(_unique_ids(hass, legacy_entry)) == len(UNIQUE_IDS)


async def test_new_firmware_version_is_shown_after_a_restart(
    hass: HomeAssistant, hass_storage, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    store_cache(hass_storage, legacy_entry)
    nas.snapshot["system_version"]["firmware"] = "5.30.100"
    await _setup(hass, legacy_entry)
    device = _device(hass, legacy_entry, NAS_SERIAL)
    assert device.sw_version == "5.30.100"
    assert device.serial_number == NAS_SERIAL
    assert device.configuration_url == "http://192.0.2.10"


@pytest.mark.parametrize(("key", "value", "entity"), [
    ("temp", None, "temperature"),
    ("temp", "n/a", "temperature"),
])
async def test_unreadable_disk_temperature_is_unknown(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry, key, value, entity
) -> None:
    nas.snapshot["system_info"]["disks"][0][key] = value
    await _setup(hass, legacy_entry)
    assert legacy_entry.state is ConfigEntryState.LOADED
    assert hass.states.get(f"sensor.test_nas_disk_sda_{entity}").state == "unknown"


async def test_unreadable_volume_size_and_memory_are_unknown(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    nas.snapshot["system_info"]["volumes"][0]["size"] = None
    nas.snapshot["system_status"]["memory"]["total"] = 0
    await _setup(hass, legacy_entry)
    assert hass.states.get("sensor.test_nas_volume_1_size").state == "unknown"
    assert hass.states.get("sensor.test_nas_memory_usage").state == "unknown"


async def test_on_off_entities_keep_their_states(
    hass: HomeAssistant, nas: FakeNAS, legacy_entry: MockConfigEntry
) -> None:
    nas.snapshot["system_info"]["disks"][0].update(
        healthy=False, failed=True, over_temp=True, sleep=True
    )
    await _setup(hass, legacy_entry)
    states = {
        name: hass.states.get(f"sensor.test_nas_{name}").state
        for name in (
            "disk_sda_healthy", "disk_sda_failed", "disk_sda_over_temperature",
            "disk_sda_sleeping", "disk_sdc_healthy", "disk_sdc_failed",
            "volume_1_mounted", "volume_1_unlocked", "volume_1_encrypted",
        )
    }
    assert states == {
        "disk_sda_healthy": "off", "disk_sda_failed": "on",
        "disk_sda_over_temperature": "on", "disk_sda_sleeping": "on",
        "disk_sdc_healthy": "on", "disk_sdc_failed": "off",
        "volume_1_mounted": "on", "volume_1_unlocked": "on", "volume_1_encrypted": "off",
    }
