"""Base entity for My Cloud."""

from __future__ import annotations

from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import MyCloudDataUpdateCoordinator


class MyCloudEntity(CoordinatorEntity[MyCloudDataUpdateCoordinator]):
    """Entity of a My Cloud device; its name is combined with the device name."""

    _attr_has_entity_name = True
