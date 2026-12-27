"""Safe diagnostics, available without a successful WD API snapshot."""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_SSH_PASSWORD, CONF_SSH_USERNAME, HOST, PASSWORD, USERNAME
from .coordinator import MyCloudConfigEntry

TO_REDACT_ENTRY = {HOST, USERNAME, PASSWORD, CONF_SSH_USERNAME, CONF_SSH_PASSWORD}
# Serial numbers identify the hardware, the NAS name and labels are chosen by the
# user. Disk names such as sda stay: they have to match the configured devices.
TO_REDACT_SNAPSHOT = {"serial_number", "sn", "label"}
TO_REDACT_DEVICE_INFO = {"serial_number", "name"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MyCloudConfigEntry
) -> dict[str, Any]:
    """Export runtime state, settings and the last snapshot without secrets."""
    coordinator = entry.runtime_data
    snapshot = coordinator.snapshot
    return {
        **coordinator.runtime_diagnostics,
        **coordinator.power_probe_diagnostics,
        **coordinator.api_diagnostics,
        "entry_data": async_redact_data(entry.data, TO_REDACT_ENTRY),
        "entry_options": async_redact_data(entry.options, TO_REDACT_ENTRY),
        "snapshot": (
            None
            if snapshot is None
            else {
                **async_redact_data(snapshot, TO_REDACT_SNAPSHOT),
                "device_info": async_redact_data(
                    snapshot["device_info"], TO_REDACT_DEVICE_INFO
                ),
            }
        ),
    }
