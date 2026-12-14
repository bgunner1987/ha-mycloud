"""Sensors of a WD My Cloud NAS, its disks and volumes."""

from __future__ import annotations

import logging

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfInformation, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import MyCloudConfigEntry, MyCloudDataUpdateCoordinator
from .entity import MyCloudEntity
from .power_probe import POWER_ACTIVE, POWER_STANDBY

_LOGGER = logging.getLogger(__name__)

# All values come from the coordinator; entities never poll on their own.
PARALLEL_UPDATES = 0


def _entities_from_snapshot(
    hass: HomeAssistant,
    entry: MyCloudConfigEntry,
    coordinator: MyCloudDataUpdateCoordinator,
):
    """Build entities only after device identity is available in a snapshot."""
    device_info_data = coordinator.data["device_info"]
    system_version_data = coordinator.data["system_version"]
    serial_number = device_info_data["serial_number"]
    device_name = device_info_data["name"]

    device = DeviceInfo(
        identifiers={(DOMAIN, serial_number)},
        name=device_name,
        manufacturer="Western Digital",
        model=device_info_data["description"],
        sw_version=system_version_data["firmware"],
    )
    # Disks and volumes link to the NAS by its device registry id. Register the
    # NAS first, so the id exists before the child devices refer to it.
    nas_device_id = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, serial_number)},
        name=device_name,
        manufacturer="Western Digital",
        model=device_info_data["description"],
        sw_version=system_version_data["firmware"],
    ).id
    _set_unique_id_once(hass, entry, serial_number)

    sensors_to_add = [
        MyCloudCPUSensor(coordinator, device, serial_number, device_name),
        MyCloudMemorySensor(coordinator, device, serial_number, device_name),
        MyCloudTotalStorageSensor(coordinator, device, serial_number, device_name),
        MyCloudUsedStorageSensor(coordinator, device, serial_number, device_name),
        MyCloudUnusedStorageSensor(coordinator, device, serial_number, device_name),
    ]

    disks = coordinator.data["system_info"]["disks"]
    # Only validated configuration contributes command paths. API names are
    # untrusted identifiers and must match a configured basename exactly.
    configured_drives = {
        path.rsplit("/", 1)[-1]: path for path in coordinator.drive_devices
    }
    for disk in disks:
        api_name = disk.get("name")
        drive_device = (
            configured_drives.get(api_name) if isinstance(api_name, str) else None
        )
        if coordinator.power_client is not None and drive_device is None:
            _LOGGER.debug("Ignoring API disk not present in configured drive devices")
            continue
        disk_serial = disk["sn"]
        disk_name = f"{device_name} Disk {disk['name']}"
        disk_model = disk["model"]

        disk_device = DeviceInfo(
            identifiers={(DOMAIN, disk_serial)},
            name=disk_name,
            manufacturer="Western Digital",
            model=disk_model,
            sw_version=system_version_data["firmware"],
            hw_version=disk["rev"],
            via_device_id=nas_device_id,
        )

        sensors_to_add.extend(
            [
                MyCloudDiskTempSensor(
                    coordinator, disk_device, disk_serial, disk_name, disk
                ),
                MyCloudDiskHealthySensor(
                    coordinator, disk_device, disk_serial, disk_name, disk
                ),
                MyCloudDiskSleepSensor(
                    coordinator,
                    disk_device,
                    disk_serial,
                    disk_name,
                    disk,
                    drive_device,
                ),
                MyCloudDiskFailedSensor(
                    coordinator, disk_device, disk_serial, disk_name, disk
                ),
                MyCloudDiskOverTempSensor(
                    coordinator, disk_device, disk_serial, disk_name, disk
                ),
                MyCloudDiskSizeSensor(
                    coordinator, disk_device, disk_serial, disk_name, disk
                ),
            ]
        )

    volumes = coordinator.data["system_info"]["volumes"]
    for volume in volumes:
        volume_id = volume["id"]
        volume_name = f"{device_name} {volume['label']}"

        volume_device = DeviceInfo(
            identifiers={(DOMAIN, volume_id)},
            name=volume_name,
            manufacturer="Western Digital",
            model="Storage Volume",
            via_device_id=nas_device_id,
        )

        sensors_to_add.extend(
            [
                MyCloudVolumeSizeSensor(
                    coordinator, volume_device, volume_name, volume
                ),
                MyCloudVolumeMountedSensor(
                    coordinator, volume_device, volume_name, volume
                ),
                MyCloudVolumeUnlockedSensor(
                    coordinator, volume_device, volume_name, volume
                ),
                MyCloudVolumeEncryptedSensor(
                    coordinator, volume_device, volume_name, volume
                ),
            ]
        )

    return sensors_to_add


def _set_unique_id_once(
    hass: HomeAssistant, entry: MyCloudConfigEntry, serial_number: str
) -> None:
    """Give entries created before 1.4.0 the NAS serial number as unique id."""
    if entry.unique_id is not None or not isinstance(serial_number, str):
        return
    if any(
        other.unique_id == serial_number
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ):
        return
    hass.config_entries.async_update_entry(entry, unique_id=serial_number)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MyCloudConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the entities of one My Cloud entry from the coordinator's data."""
    coordinator = entry.runtime_data

    if coordinator.power_client is not None:
        # Entry-scoped identity is stable even before the NAS serial is known.
        async_add_entities([MyCloudProbeDiagnosticSensor(coordinator, entry.entry_id)])

    if coordinator.data is not None:
        async_add_entities(_entities_from_snapshot(hass, entry, coordinator))
        return

    # Sleep-aware mode without a cached snapshot: device identifiers come from
    # the first WD snapshot, which only happens once the disks are awake. Add
    # the entities then, instead of delaying setup or inventing identifiers.
    remove_listener = None

    @callback
    def add_entities_after_first_snapshot() -> None:
        nonlocal remove_listener
        if coordinator.data is None or remove_listener is None:
            return
        remove_listener()
        remove_listener = None
        async_add_entities(_entities_from_snapshot(hass, entry, coordinator))

    remove_listener = coordinator.async_add_listener(add_entities_after_first_snapshot)

    @callback
    def remove_pending_listener() -> None:
        nonlocal remove_listener
        if remove_listener is not None:
            remove_listener()
            remove_listener = None

    entry.async_on_unload(remove_pending_listener)


class MyCloudProbeDiagnosticSensor(MyCloudEntity, SensorEntity):
    """Always available, including blocked first setup with no NAS snapshot."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:harddisk"

    def __init__(self, coordinator, entry_id):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_power_probe_diagnostic"
        self._attr_name = "My Cloud Power Probe"

    @property
    def available(self):
        return True

    @property
    def native_value(self):
        return self.coordinator.runtime_diagnostics["api_poll_decision"]

    @property
    def extra_state_attributes(self):
        return {
            **self.coordinator.runtime_diagnostics,
            **self.coordinator.power_probe_diagnostics,
            **self.coordinator.api_diagnostics,
        }


class MyCloudCachedEntity(MyCloudEntity):
    """Expose cache freshness without changing entity identity or value."""

    @property
    def available(self) -> bool:
        """Unavailable while the NAS cannot be read; sleeping disks are fine."""
        return super().available and self.coordinator.nas_data_current

    @property
    def extra_state_attributes(self):
        return {
            "data_stale": bool(self.coordinator.data.get("data_stale", False)),
            "last_successful_update": self.coordinator.data.get("last_full_update"),
            **self.coordinator.power_probe_diagnostics,
            **self.coordinator.api_diagnostics,
            **self.coordinator.runtime_diagnostics,
        }


class MyCloudSensorBase(MyCloudCachedEntity, SensorEntity):
    def __init__(self, coordinator, device_info, serial_number, device_name, key, name, unit=None, device_class=None):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_{key}"
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = SensorStateClass.MEASUREMENT

# -- System --

class MyCloudCPUSensor(MyCloudSensorBase):
    def __init__(self, coordinator, device_info, serial_number, device_name):
        super().__init__(
            coordinator,
            device_info,
            serial_number,
            device_name,
            "cpu_usage",
            "CPU Usage",
            unit="%"
        )
        self._attr_icon = "mdi:cpu-64-bit"

    @property
    def native_value(self):
        return self.coordinator.data["system_status"]["cpu"]

class MyCloudMemorySensor(MyCloudSensorBase):
    def __init__(self, coordinator, device_info, serial_number, device_name):
        super().__init__(
            coordinator,
            device_info,
            serial_number,
            device_name,
            "memory_usage",
            "Memory Usage",
            unit="%"
        )
        self._attr_icon = "mdi:memory"

    @property
    def native_value(self):
        mem_data = self.coordinator.data["system_status"]["memory"]
        total = mem_data["total"]
        used = total - mem_data["unused"]
        if total > 0:
            return round((used / total) * 100, 2)
        return None
    
class MyCloudTotalStorageSensor(MyCloudCachedEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfInformation.BYTES

    _attr_suggested_unit_of_measurement = UnitOfInformation.TERABYTES
    _attr_icon = "mdi:database"
    

    def __init__(self, coordinator, device_info, serial_number, device_name):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_total_storage"
        self._attr_name = "Total Storage"

    @property
    def native_value(self):
        size_data = self.coordinator.data["system_info"]["size"]
        return int(size_data["total"])

class MyCloudUsedStorageSensor(MyCloudCachedEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfInformation.BYTES

    _attr_suggested_unit_of_measurement = UnitOfInformation.TERABYTES
    _attr_icon = "mdi:database-minus"

    def __init__(self, coordinator, device_info, serial_number, device_name):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_used_storage"
        self._attr_name = "Used Storage"

    @property
    def native_value(self):
        size_data = self.coordinator.data["system_info"]["size"]
        return int(size_data["used"])

class MyCloudUnusedStorageSensor(MyCloudCachedEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfInformation.BYTES

    _attr_suggested_unit_of_measurement = UnitOfInformation.TERABYTES
    _attr_icon = "mdi:database-plus"

    def __init__(self, coordinator, device_info, serial_number, device_name):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_unused_storage"
        self._attr_name = "Unused Storage"

    @property
    def native_value(self):
        size_data = self.coordinator.data["system_info"]["size"]
        return int(size_data["unused"])

# -- Disks --

class MyCloudDiskTempSensor(MyCloudCachedEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:thermometer"

    def __init__(self, coordinator, device_info, serial_number, disk_name, disk):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_disk_temp"
        self._attr_name = "Temperature"
        self._disk_name = disk['name']

    @property
    def native_value(self):
        disks = self.coordinator.data.get("system_info", {}).get("disks", [])
        for disk in disks:
            if disk["name"] == self._disk_name:
                try:
                    return float(disk["temp"])
                except (TypeError, ValueError):
                    return None
        return None

class MyCloudDiskSizeSensor(MyCloudCachedEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfInformation.BYTES

    _attr_suggested_unit_of_measurement = UnitOfInformation.TERABYTES
    _attr_icon = "mdi:harddisk"

    def __init__(self, coordinator, device_info, serial_number, disk_name, disk):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_disk_size"
        self._attr_name = "Size"
        self._disk_name = disk['name']

    @property
    def native_value(self):
        disks = self.coordinator.data["system_info"]["disks"]
        for disk in disks:
            if disk["name"] == self._disk_name:
                return int(disk["size"])
        return None
    
class MyCloudDiskHealthySensor(MyCloudCachedEntity, BinarySensorEntity):
    _attr_icon = "mdi:shield-check"
    def __init__(self, coordinator, device_info, serial_number, disk_name, disk):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_disk_healthy"
        self._attr_name = "Healthy"
        self._disk_name = disk['name']

    @property
    def is_on(self):
        disks = self.coordinator.data["system_info"]["disks"]
        for disk in disks:
            if disk["name"] == self._disk_name:
                return disk["healthy"]
        return False

class MyCloudDiskSleepSensor(MyCloudCachedEntity, BinarySensorEntity):
    _attr_icon = "mdi:sleep"
    def __init__(
        self,
        coordinator,
        device_info,
        serial_number,
        disk_name,
        disk,
        drive_device=None,
    ):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_disk_sleep"
        self._attr_name = "Sleeping"
        self._disk_name = disk['name']
        self._drive_device = drive_device

    @property
    def available(self):
        power_states = self.coordinator.visible_power_states
        if self.coordinator.data.get("sleep_aware_enabled"):
            return (
                self._drive_device is not None
                and self._drive_device in power_states
                and power_states.get(self._drive_device) in (
                    POWER_ACTIVE,
                    POWER_STANDBY,
                )
                and super().available
            )
        return super().available

    @property
    def is_on(self):
        power_state = self.coordinator.visible_power_states.get(self._drive_device)
        if power_state == POWER_STANDBY:
            return True
        if power_state == POWER_ACTIVE:
            return False
        if self.coordinator.data.get("sleep_aware_enabled"):
            return None
        disks = self.coordinator.data["system_info"]["disks"]
        for disk in disks:
            if disk["name"] == self._disk_name:
                return disk["sleep"]
        return False

class MyCloudDiskFailedSensor(MyCloudCachedEntity, BinarySensorEntity):
    _attr_icon = "mdi:alert"
    def __init__(self, coordinator, device_info, serial_number, disk_name, disk):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_disk_failed"
        self._attr_name = "Failed"
        self._disk_name = disk['name']

    @property
    def is_on(self):
        disks = self.coordinator.data["system_info"]["disks"]
        for disk in disks:
            if disk["name"] == self._disk_name:
                return disk["failed"]
        return False

class MyCloudDiskOverTempSensor(MyCloudCachedEntity, BinarySensorEntity):
    _attr_icon = "mdi:thermometer-alert"
    def __init__(self, coordinator, device_info, serial_number, disk_name, disk):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_disk_over_temp"
        self._attr_name = "Over Temperature"
        self._disk_name = disk['name']

    @property
    def is_on(self):
        disks = self.coordinator.data["system_info"]["disks"]
        for disk in disks:
            if disk["name"] == self._disk_name:
                return disk["over_temp"]
        return False

# -- Volumes --

class MyCloudVolumeSizeSensor(MyCloudCachedEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfInformation.BYTES

    _attr_suggested_unit_of_measurement = UnitOfInformation.TERABYTES
    _attr_icon = "mdi:harddisk"

    def __init__(self, coordinator, device_info, volume_name, volume):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{volume['id']}_volume_size"
        self._attr_name = "Size"
        self._volume_id = volume['id']

    @property
    def native_value(self):
        volumes = self.coordinator.data.get("system_info", {}).get("volumes", [])
        for volume in volumes:
            if volume["id"] == self._volume_id:
                try:
                    return int(volume["size"])
                except (TypeError, ValueError):
                    return None
        return None

class MyCloudVolumeMountedSensor(MyCloudCachedEntity, BinarySensorEntity):
    _attr_icon = "mdi:folder-pound"

    def __init__(self, coordinator, device_info, volume_name, volume):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{volume_name}_volume_mounted"
        self._attr_name = "Mounted"
        self._volume_name = volume['name']

    @property
    def is_on(self):
        volumes = self.coordinator.data["system_info"]["volumes"]
        for volume in volumes:
            if volume["name"] == self._volume_name:
                return volume["mounted"]
        return False

class MyCloudVolumeUnlockedSensor(MyCloudCachedEntity, BinarySensorEntity):
    _attr_icon = "mdi:lock-open"

    def __init__(self, coordinator, device_info, volume_name, volume):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{volume_name}_volume_unlocked"
        self._attr_name = "Unlocked"
        self._volume_name = volume['name']

    @property
    def is_on(self):
        volumes = self.coordinator.data["system_info"]["volumes"]
        for volume in volumes:
            if volume["name"] == self._volume_name:
                return volume["unlocked"]
        return False
        
class MyCloudVolumeEncryptedSensor(MyCloudCachedEntity, BinarySensorEntity):
    _attr_icon = "mdi:lock"

    def __init__(self, coordinator, device_info, volume_name, volume):
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{volume_name}_volume_encrypted"
        self._attr_name = "Encrypted"
        self._volume_name = volume['name']

    @property
    def is_on(self):
        volumes = self.coordinator.data["system_info"]["volumes"]
        for volume in volumes:
            if volume["name"] == self._volume_name:
                return volume["encrypted"]
        return False
