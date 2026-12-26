"""Sensors of a WD My Cloud NAS, its disks and volumes."""

from typing import Any, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    STATE_OFF,
    STATE_ON,
    EntityCategory,
    UnitOfInformation,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, HOST
from .coordinator import MyCloudConfigEntry, MyCloudDataUpdateCoordinator
from .entity import MyCloudCachedEntity, MyCloudEntity
from .power_probe import POWER_ACTIVE, POWER_STANDBY

# All values come from the coordinator; entities never poll on their own.
PARALLEL_UPDATES = 0

MANUFACTURER = "Western Digital"


def _nas_device_info(entry: MyCloudConfigEntry, snapshot: dict[str, Any]) -> DeviceInfo:
    """Describe the NAS itself."""
    device_info = snapshot["device_info"]
    return DeviceInfo(
        identifiers={(DOMAIN, device_info["serial_number"])},
        name=device_info["name"],
        manufacturer=MANUFACTURER,
        model=device_info["description"],
        serial_number=device_info["serial_number"],
        sw_version=snapshot["system_version"]["firmware"],
        configuration_url=f"http://{entry.data[HOST]}",
    )


def _nas_entities(
    coordinator: MyCloudDataUpdateCoordinator,
    device: DeviceInfo,
    snapshot: dict[str, Any],
) -> list[SensorEntity]:
    """Return the sensors of the NAS itself."""
    serial_number = snapshot["device_info"]["serial_number"]
    device_name = snapshot["device_info"]["name"]
    return [
        entity_class(coordinator, device, serial_number, device_name)
        for entity_class in (
            MyCloudCPUSensor,
            MyCloudMemorySensor,
            MyCloudTotalStorageSensor,
            MyCloudUsedStorageSensor,
            MyCloudUnusedStorageSensor,
        )
    ]


def _disk_entities(
    coordinator: MyCloudDataUpdateCoordinator,
    nas_device: dr.DeviceEntry,
    nas_name: str,
    disk: dict[str, Any],
) -> list[SensorEntity]:
    """Return the sensors of one disk, on a device linked to the NAS."""
    disk_serial = disk["sn"]
    disk_name = f"{nas_name} Disk {disk['name']}"
    device = DeviceInfo(
        identifiers={(DOMAIN, disk_serial)},
        name=disk_name,
        manufacturer=MANUFACTURER,
        model=disk["model"],
        serial_number=disk_serial,
        # Versions before 1.5.0 showed the NAS firmware here.
        sw_version=None,
        hw_version=disk["rev"],
        via_device_id=nas_device.id,
    )
    return [
        *(
            entity_class(coordinator, device, disk_serial, disk_name, disk)
            for entity_class in (
                MyCloudDiskTempSensor,
                MyCloudDiskHealthySensor,
                MyCloudDiskFailedSensor,
                MyCloudDiskOverTempSensor,
                MyCloudDiskSizeSensor,
            )
        ),
        MyCloudDiskSleepSensor(
            coordinator,
            device,
            disk_serial,
            disk_name,
            disk,
            coordinator.drive_device_of(disk),
        ),
    ]


def _volume_entities(
    coordinator: MyCloudDataUpdateCoordinator,
    nas_device: dr.DeviceEntry,
    nas_name: str,
    nas_serial: str,
    volume: dict[str, Any],
) -> list[SensorEntity]:
    """Return the sensors of one volume, on a device linked to the NAS."""
    device = DeviceInfo(
        identifiers={(DOMAIN, volume["id"])},
        name=f"{nas_name} {volume['label']}",
        manufacturer=MANUFACTURER,
        model="Storage Volume",
        via_device_id=nas_device.id,
    )
    return [
        entity_class(coordinator, device, nas_serial, volume["id"])
        for entity_class in (
            MyCloudVolumeSizeSensor,
            MyCloudVolumeMountedSensor,
            MyCloudVolumeUnlockedSensor,
            MyCloudVolumeEncryptedSensor,
        )
    ]


def _volume_unique_id(nas_serial: str, volume_id: str, key: str) -> str:
    """Return the unique id of a volume entity."""
    return f"{nas_serial}_volume_{volume_id}_{key}"


@callback
def _migrate_volume_unique_ids(
    hass: HomeAssistant,
    entry: MyCloudConfigEntry,
    nas_name: str,
    nas_serial: str,
    volume: dict[str, Any],
) -> None:
    """Give volume entities of versions before 1.5.0 a stable unique id.

    The old ids were built from the names of the NAS and the volume, so renaming
    either replaced the entities, and from the bare volume number, which every
    NAS uses. The entity registry keeps entity ids, names and history.
    """
    volume_id = volume["id"]
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, volume_id), entry.entry_id
    )
    if device is None:
        return
    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_device(
        entity_registry, device.id, include_disabled_entities=True
    )
    for key, current_old_id in (
        ("size", f"{volume_id}_volume_size"),
        ("mounted", f"{nas_name} {volume['label']}_volume_mounted"),
        ("unlocked", f"{nas_name} {volume['label']}_volume_unlocked"),
        ("encrypted", f"{nas_name} {volume['label']}_volume_encrypted"),
    ):
        new_id = _volume_unique_id(nas_serial, volume_id, key)
        if entity_registry.async_get_entity_id("sensor", DOMAIN, new_id):
            continue
        old_entities = [
            entity
            for entity in entities
            if entity.platform == DOMAIN
            and entity.config_entry_id == entry.entry_id
            and entity.unique_id.endswith(f"_volume_{key}")
        ]
        if not old_entities:
            continue
        # Earlier renames may have left more than one; the entity in use wins.
        in_use = next(
            (entity for entity in old_entities if entity.unique_id == current_old_id),
            old_entities[-1],
        )
        entity_registry.async_update_entity(in_use.entity_id, new_unique_id=new_id)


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
    """Add the entities of the NAS, and of its disks and volumes as they appear.

    Sleep-aware mode without a stored snapshot starts empty: the device
    identifiers come from the first WD snapshot, which is only read once the
    disks are awake. The listener then adds the entities, instead of delaying
    the setup or inventing identifiers. It never causes a request itself.
    """
    coordinator = entry.runtime_data
    device_registry = dr.async_get(hass)
    known_devices: set[str] = set()
    last_snapshot: dict[str, Any] | None = None

    @callback
    def async_add_new_devices() -> None:
        nonlocal last_snapshot
        snapshot = coordinator.snapshot
        if coordinator.data is None or snapshot is None or snapshot is last_snapshot:
            return
        last_snapshot = snapshot

        nas_info = _nas_device_info(entry, snapshot)
        nas_serial = snapshot["device_info"]["serial_number"]
        nas_name = snapshot["device_info"]["name"]
        # Disks and volumes link to the NAS by its device registry id, so it has
        # to be registered first. This also updates a changed firmware version.
        nas_device = device_registry.async_get_or_create_from_info(
            config_entry_id=entry.entry_id, device_info=nas_info
        )
        _set_unique_id_once(hass, entry, nas_serial)

        # A device the user deleted while it was missing is new when it returns.
        current_devices = coordinator.current_device_ids
        for device_id in known_devices - current_devices:
            if not device_registry.async_get_device_by_identifier(
                (DOMAIN, device_id), entry.entry_id
            ):
                known_devices.discard(device_id)

        entities: list[SensorEntity] = []
        if nas_serial not in known_devices:
            entities += _nas_entities(coordinator, nas_info, snapshot)
        for disk in coordinator.disks:
            if disk["sn"] not in known_devices:
                entities += _disk_entities(coordinator, nas_device, nas_name, disk)
        for volume in coordinator.volumes:
            if volume["id"] not in known_devices:
                _migrate_volume_unique_ids(hass, entry, nas_name, nas_serial, volume)
                entities += _volume_entities(
                    coordinator, nas_device, nas_name, nas_serial, volume
                )
        known_devices.update(current_devices)
        if entities:
            async_add_entities(entities)

    async_add_new_devices()
    entry.async_on_unload(coordinator.async_add_listener(async_add_new_devices))

    if coordinator.power_client is None:
        return
    device_info = None
    if entry.unique_id is not None:
        nas_identifier = (DOMAIN, entry.unique_id)
        if not device_registry.async_get_device_by_identifier(
            nas_identifier, entry.entry_id
        ):
            # The name follows with the first snapshot.
            device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={nas_identifier},
                manufacturer=MANUFACTURER,
                name="WD My Cloud",
            )
        device_info = DeviceInfo(identifiers={nas_identifier})
    async_add_entities(
        [MyCloudProbeDiagnosticSensor(coordinator, entry.entry_id, device_info)]
    )


class MyCloudProbeDiagnosticSensor(MyCloudEntity, SensorEntity):
    """Always available, including blocked first setup with no NAS snapshot."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "power_probe"
    _attr_device_class = SensorDeviceClass.ENUM
    # The decision "unknown" is reported as the unknown state of the entity.
    _attr_options = [
        "api_failed",
        "interval_due",
        "interval_wait",
        "mixed",
        "not_checked",
        "probe_error",
        "snapshot_updated",
        "standby",
        "wake_phase",
    ]

    def __init__(
        self,
        coordinator: MyCloudDataUpdateCoordinator,
        entry_id: str,
        device_info: DeviceInfo | None,
    ) -> None:
        """Identify by entry: the NAS serial may not be known yet."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_power_probe_diagnostic"
        self._attr_device_info = device_info

    @property
    @override
    def available(self) -> bool:
        """Stay available, to explain why the other entities are not."""
        return True

    @property
    @override
    def native_value(self) -> str | None:
        """Return why the WD API was or was not read in the last cycle."""
        decision = self.coordinator.runtime_diagnostics["api_poll_decision"]
        return decision if decision in self._attr_options else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return every diagnostic of the probe and the WD API poll."""
        return {
            **self.coordinator.runtime_diagnostics,
            **self.coordinator.power_probe_diagnostics,
            **self.coordinator.api_diagnostics,
        }


class MyCloudOnOffSensor(MyCloudCachedEntity, SensorEntity):
    """An on/off value.

    These entities have been in the sensor domain from the start. As binary
    sensors they would get new entity IDs and lose their history, so they stay
    sensors with the two states on and off.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [STATE_ON, STATE_OFF]

    @property
    def is_on(self) -> bool | None:
        """Return the value, None while it is not known."""
        raise NotImplementedError

    @property
    @override
    def native_value(self) -> str | None:
        """Return the value as on or off."""
        if (is_on := self.is_on) is None:
            return None
        return STATE_ON if is_on else STATE_OFF


class MyCloudStorageSensor(MyCloudCachedEntity, SensorEntity):
    """A storage size, reported in bytes and shown in terabytes."""

    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfInformation.BYTES
    _attr_suggested_unit_of_measurement = UnitOfInformation.TERABYTES


# -- System --


class MyCloudNasEntity(MyCloudCachedEntity):
    """Entity of the NAS itself."""

    _attr_translation_key: str

    def __init__(
        self,
        coordinator: MyCloudDataUpdateCoordinator,
        device_info: DeviceInfo,
        serial_number: str,
        device_name: str,
    ) -> None:
        """Identify the value by the NAS serial number."""
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_{self._attr_translation_key}"


class MyCloudCPUSensor(MyCloudNasEntity, SensorEntity):
    """CPU load."""

    _attr_translation_key = "cpu_usage"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    @override
    def native_value(self) -> int:
        """Return the CPU load in percent."""
        cpu: int = self.coordinator.data["system_status"]["cpu"]
        return cpu


class MyCloudMemorySensor(MyCloudNasEntity, SensorEntity):
    """Share of the memory in use."""

    _attr_translation_key = "memory_usage"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    @override
    def native_value(self) -> float | None:
        """Return the used memory in percent."""
        memory = self.coordinator.data["system_status"]["memory"]
        total: int = memory["total"]
        used: int = total - memory["unused"]
        return round((used / total) * 100, 2) if total > 0 else None


class MyCloudNasStorageSensor(MyCloudNasEntity, MyCloudStorageSensor):
    """A storage size over all volumes."""

    _size_key: str

    @property
    @override
    def native_value(self) -> int:
        """Return the size in bytes."""
        return int(self.coordinator.data["system_info"]["size"][self._size_key])


class MyCloudTotalStorageSensor(MyCloudNasStorageSensor):
    """Total storage."""

    _attr_translation_key = "total_storage"
    _size_key = "total"


class MyCloudUsedStorageSensor(MyCloudNasStorageSensor):
    """Used storage."""

    _attr_translation_key = "used_storage"
    _size_key = "used"


class MyCloudUnusedStorageSensor(MyCloudNasStorageSensor):
    """Unused storage."""

    _attr_translation_key = "unused_storage"
    _size_key = "unused"


# -- Disks --


class MyCloudDiskEntity(MyCloudCachedEntity):
    """Entity of one disk, recognized by its serial number.

    The name (sda) belongs to the slot: after a disk was replaced it stands for
    another disk, whose values must not appear in the history of the old one.
    """

    _unique_id_key: str

    def __init__(
        self,
        coordinator: MyCloudDataUpdateCoordinator,
        device_info: DeviceInfo,
        serial_number: str,
        disk_name: str,
        disk: dict[str, Any],
    ) -> None:
        """Identify the value by the disk serial number."""
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = f"{serial_number}_{self._unique_id_key}"
        self._serial_number = serial_number

    @property
    def _disk(self) -> dict[str, Any] | None:
        """Return the values of this disk, None once the NAS stopped reporting it."""
        disk: dict[str, Any]
        for disk in self.coordinator.data["system_info"]["disks"]:
            if disk["sn"] == self._serial_number:
                return disk
        return None

    @property
    @override
    def available(self) -> bool:
        """Unavailable also when the disk is gone."""
        return super().available and self._disk is not None


class MyCloudDiskTempSensor(MyCloudDiskEntity, SensorEntity):
    """Disk temperature."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unique_id_key = "disk_temp"

    @property
    @override
    def native_value(self) -> float | None:
        """Return the temperature in degrees Celsius."""
        if (disk := self._disk) is None:
            return None
        try:
            return float(disk["temp"])
        except TypeError, ValueError:
            return None


class MyCloudDiskSizeSensor(MyCloudDiskEntity, MyCloudStorageSensor):
    """Disk size."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "disk_size"
    _unique_id_key = "disk_size"

    @property
    @override
    def native_value(self) -> int | None:
        """Return the size in bytes."""
        return None if (disk := self._disk) is None else int(disk["size"])


class MyCloudDiskOnOffSensor(MyCloudDiskEntity, MyCloudOnOffSensor):
    """A yes/no value of a disk, as reported by the WD API."""

    _value_key: str

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the reported value."""
        return None if (disk := self._disk) is None else bool(disk[self._value_key])


class MyCloudDiskHealthySensor(MyCloudDiskOnOffSensor):
    """Whether the NAS considers the disk healthy."""

    _attr_translation_key = "disk_healthy"
    _unique_id_key = "disk_healthy"
    _value_key = "healthy"


class MyCloudDiskFailedSensor(MyCloudDiskOnOffSensor):
    """Whether the disk has failed."""

    _attr_translation_key = "disk_failed"
    _unique_id_key = "disk_failed"
    _value_key = "failed"


class MyCloudDiskOverTempSensor(MyCloudDiskOnOffSensor):
    """Whether the disk is too hot."""

    _attr_translation_key = "disk_over_temp"
    _unique_id_key = "disk_over_temp"
    _value_key = "over_temp"


class MyCloudDiskSleepSensor(MyCloudDiskOnOffSensor):
    """Whether the disk sleeps, from the SSH probe or else from the WD API."""

    _attr_translation_key = "disk_sleep"
    _unique_id_key = "disk_sleep"
    _value_key = "sleep"

    def __init__(
        self,
        coordinator: MyCloudDataUpdateCoordinator,
        device_info: DeviceInfo,
        serial_number: str,
        disk_name: str,
        disk: dict[str, Any],
        drive_device: str | None = None,
    ) -> None:
        """Remember the device path the power probe reports the state for."""
        super().__init__(coordinator, device_info, serial_number, disk_name, disk)
        self._drive_device = drive_device

    @property
    def _power_state(self) -> str | None:
        """Return the last confirmed state of the SSH power probe."""
        if self._drive_device is None:
            return None
        return self.coordinator.visible_power_states.get(self._drive_device)

    @property
    @override
    def available(self) -> bool:
        """In sleep-aware mode, available from the first conclusive probe on."""
        if self.coordinator.data.get("sleep_aware_enabled") and (
            self._power_state not in (POWER_ACTIVE, POWER_STANDBY)
        ):
            return False
        return super().available

    @property
    @override
    def is_on(self) -> bool | None:
        """Return whether the disk sleeps."""
        if (power_state := self._power_state) == POWER_STANDBY:
            return True
        if power_state == POWER_ACTIVE:
            return False
        if self.coordinator.data.get("sleep_aware_enabled"):
            return None
        return super().is_on


# -- Volumes --


class MyCloudVolumeEntity(MyCloudCachedEntity):
    """Entity of one volume."""

    _value_key: str

    def __init__(
        self,
        coordinator: MyCloudDataUpdateCoordinator,
        device_info: DeviceInfo,
        nas_serial: str,
        volume_id: str,
    ) -> None:
        """Identify the value by the NAS and the volume number."""
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = _volume_unique_id(nas_serial, volume_id, self._value_key)
        self._volume_id = volume_id

    @property
    def _volume(self) -> dict[str, Any] | None:
        """Return the values of this volume, None once it is not reported."""
        volume: dict[str, Any]
        for volume in self.coordinator.data["system_info"]["volumes"]:
            if volume["id"] == self._volume_id:
                return volume
        return None

    @property
    @override
    def available(self) -> bool:
        """Unavailable also when the volume is gone."""
        return super().available and self._volume is not None


class MyCloudVolumeSizeSensor(MyCloudVolumeEntity, MyCloudStorageSensor):
    """Volume size."""

    _attr_translation_key = "volume_size"
    _value_key = "size"

    @property
    @override
    def native_value(self) -> int | None:
        """Return the size in bytes."""
        if (volume := self._volume) is None:
            return None
        try:
            return int(volume["size"])
        except TypeError, ValueError:
            return None


class MyCloudVolumeOnOffSensor(MyCloudVolumeEntity, MyCloudOnOffSensor):
    """A yes/no value of a volume."""

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the reported value."""
        return (
            None if (volume := self._volume) is None else bool(volume[self._value_key])
        )


class MyCloudVolumeMountedSensor(MyCloudVolumeOnOffSensor):
    """Whether the volume is mounted."""

    _attr_translation_key = "volume_mounted"
    _value_key = "mounted"


class MyCloudVolumeUnlockedSensor(MyCloudVolumeOnOffSensor):
    """Whether an encrypted volume is unlocked."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "volume_unlocked"
    _value_key = "unlocked"


class MyCloudVolumeEncryptedSensor(MyCloudVolumeOnOffSensor):
    """Whether the volume is encrypted."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "volume_encrypted"
    _value_key = "encrypted"
