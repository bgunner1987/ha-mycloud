"""WD My Cloud integration."""

from datetime import timedelta
import logging
from typing import Any

from wdnas_client import client as nas_client

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import AnyDeviceEntry
from homeassistant.helpers.storage import Store

from .const import (
    CACHE_STORE_KEY,
    CACHE_STORE_VERSION,
    CONF_DRIVE_DEVICES,
    CONF_POWER_PROBE_INTERVAL,
    CONF_POWER_PROBE_METHOD,
    CONF_SLEEP_AWARE_ENABLED,
    CONF_SSH_PASSWORD,
    CONF_SSH_PORT,
    CONF_SSH_USERNAME,
    CONF_UPDATE_INTERVAL,
    DEFAULT_DRIVE_DEVICES,
    DEFAULT_POWER_PROBE_INTERVAL,
    DEFAULT_POWER_PROBE_METHOD,
    DEFAULT_SSH_PORT,
    DEFAULT_SSH_USERNAME,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    HOST,
    INTEGRATION_VERSION,
    LEGACY_DEFAULT_POWER_PROBE_INTERVAL,
    PASSWORD,
    USERNAME,
    VERSION,
)
from .coordinator import (
    MyCloudConfigEntry,
    MyCloudDataUpdateCoordinator,
    probe_issue_id,
)
from .power_probe import SSHPowerStateClient, parse_drive_devices

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.SENSOR]


async def async_migrate_entry(hass: HomeAssistant, entry: MyCloudConfigEntry) -> None:
    """Move the formerly stored 60-second default to the v2 default once."""
    if entry.version >= 2:
        return
    options = dict(entry.options)
    if options.get(CONF_POWER_PROBE_INTERVAL) == LEGACY_DEFAULT_POWER_PROBE_INTERVAL:
        options[CONF_POWER_PROBE_INTERVAL] = DEFAULT_POWER_PROBE_INTERVAL
    hass.config_entries.async_update_entry(entry, options=options, version=2)


def _build_coordinator(
    hass: HomeAssistant,
    entry: MyCloudConfigEntry,
    store: Store[dict[str, Any]],
    cached_envelope: dict[str, Any] | None,
) -> MyCloudDataUpdateCoordinator:
    """Create the coordinator, with an SSH power probe only when enabled."""
    host = entry.data[HOST]
    username = entry.data[USERNAME]
    password = entry.data[PASSWORD]
    version = entry.data[VERSION]
    options = entry.options

    # Sleep-aware polling (the SSH power probe) is off unless the user turns it on.
    sleep_aware_enabled = options.get(CONF_SLEEP_AWARE_ENABLED, False)
    power_client = None
    if sleep_aware_enabled:
        cached_fingerprint = (
            cached_envelope.get("ssh_host_key")
            if isinstance(cached_envelope, dict)
            else None
        )
        power_client = SSHPowerStateClient(
            host=host,
            port=options.get(CONF_SSH_PORT, DEFAULT_SSH_PORT),
            username=options.get(CONF_SSH_USERNAME, DEFAULT_SSH_USERNAME),
            password=options.get(CONF_SSH_PASSWORD, ""),
            drive_devices=parse_drive_devices(
                options.get(CONF_DRIVE_DEVICES, DEFAULT_DRIVE_DEVICES)
            ),
            expected_fingerprint=cached_fingerprint,
            probe_method=options.get(
                CONF_POWER_PROBE_METHOD, DEFAULT_POWER_PROBE_METHOD
            ),
        )

    # Sleep-aware snapshots use a new HTTP client per permitted full poll. Legacy
    # mode retains the established long-lived client behavior for compatibility.
    return MyCloudDataUpdateCoordinator(
        hass,
        _LOGGER,
        api_client=None
        if sleep_aware_enabled
        else nas_client(username, password, host, version),
        store=store,
        # Neither interval can be changed in the UI any more; values stored by
        # versions before 1.5.0 stay in effect.
        update_interval=timedelta(
            seconds=options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        ),
        config_entry=entry,
        cached_envelope=cached_envelope,
        power_client=power_client,
        power_probe_interval=timedelta(
            seconds=options.get(CONF_POWER_PROBE_INTERVAL, DEFAULT_POWER_PROBE_INTERVAL)
        ),
        api_client_factory=(
            (lambda: nas_client(username, password, host, version))
            if sleep_aware_enabled
            else None
        ),
        configured_probe_method=options.get(
            CONF_POWER_PROBE_METHOD, DEFAULT_POWER_PROBE_METHOD
        ),
    )


def _cache_store(
    hass: HomeAssistant, entry: MyCloudConfigEntry
) -> Store[dict[str, Any]]:
    """Return the store with the last snapshot and the SSH host-key pin."""
    return Store(hass, CACHE_STORE_VERSION, f"{CACHE_STORE_KEY}.{entry.entry_id}")


async def async_setup_entry(hass: HomeAssistant, entry: MyCloudConfigEntry) -> None:
    """Set up one My Cloud config entry."""
    _LOGGER.debug("Setting up My Cloud integration version %s", INTEGRATION_VERSION)
    store = _cache_store(hass, entry)
    cached_envelope = await store.async_load()
    coordinator = _build_coordinator(hass, entry, store, cached_envelope)

    try:
        if coordinator.power_client is None:
            # Without the SSH probe there is nothing left to repair.
            ir.async_delete_issue(hass, DOMAIN, probe_issue_id(entry))
            # Raises ConfigEntryNotReady (or ConfigEntryAuthFailed) when the NAS
            # cannot be read, so Home Assistant retries the setup later.
            await coordinator.async_config_entry_first_refresh()
        elif (cached_data := coordinator.cached_setup_data()) is not None:
            # Sleep-aware mode never wakes the disks during setup: start from
            # the stored snapshot and let the power probe decide when to poll.
            coordinator.async_set_updated_data(cached_data)
    except BaseException:
        await coordinator.async_shutdown()
        raise

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The coordinator's own shutdown, registered for unload, stops this loop.
    coordinator.async_start_power_probe_loop()


async def async_unload_entry(hass: HomeAssistant, entry: MyCloudConfigEntry) -> None:
    """Unload a config entry; the coordinator closes its HTTP and SSH clients."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    await entry.runtime_data.async_shutdown()


async def async_remove_entry(hass: HomeAssistant, entry: MyCloudConfigEntry) -> None:
    """Delete the stored snapshot and SSH host-key pin with the entry."""
    await _cache_store(hass, entry).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: MyCloudConfigEntry, device_entry: AnyDeviceEntry
) -> bool:
    """Let the user delete a disk or volume the NAS no longer reports.

    It is never deleted automatically: a disk that vanishes from the list may
    just have failed, and its history is worth keeping then.
    """
    current = entry.runtime_data.current_device_ids
    return bool(current) and not any(
        domain == DOMAIN and device_id in current
        for domain, device_id in device_entry.identifiers
    )
