"""Base entities for My Cloud."""

from typing import Any, override

from homeassistant.const import MATCH_ALL
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import MyCloudDataUpdateCoordinator


class MyCloudEntity(CoordinatorEntity[MyCloudDataUpdateCoordinator]):
    """Entity of a My Cloud device; its name is combined with the device name."""

    _attr_has_entity_name = True


class MyCloudCachedEntity(MyCloudEntity):
    """Expose cache freshness without changing entity identity or value."""

    # The probe timestamps change every few seconds in sleep-aware mode. They
    # stay visible, but recording them for every entity would fill the database.
    # The power probe sensor carries the same diagnostics and is recorded.
    _unrecorded_attributes = frozenset({MATCH_ALL})

    @property
    @override
    def available(self) -> bool:
        """Unavailable while the NAS cannot be read; sleeping disks are fine."""
        return super().available and self.coordinator.nas_data_current

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the age of the values and the state of the polling."""
        return {
            "data_stale": bool(self.coordinator.data.get("data_stale", False)),
            "last_successful_update": self.coordinator.data.get("last_full_update"),
            **self.coordinator.power_probe_diagnostics,
            **self.coordinator.api_diagnostics,
            **self.coordinator.runtime_diagnostics,
        }
