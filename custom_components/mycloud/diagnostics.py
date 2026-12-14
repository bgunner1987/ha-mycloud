"""Safe diagnostics, available without a successful WD API snapshot."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .coordinator import MyCloudConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MyCloudConfigEntry
) -> dict[str, Any]:
    """Export only runtime allowlists; never entry data/options or NAS output."""
    coordinator = entry.runtime_data
    return {
        **coordinator.runtime_diagnostics,
        **coordinator.power_probe_diagnostics,
        **coordinator.api_diagnostics,
    }
