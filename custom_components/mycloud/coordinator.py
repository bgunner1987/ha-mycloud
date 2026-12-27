"""Update coordination and persistent caching for My Cloud."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import logging
from typing import Any, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util

from .api_diagnostics import (
    APIFailure,
    describe_api_error,
    http_status,
    log_api_failure,
)
from .const import (
    API_TIMEOUT,
    DEFAULT_POWER_PROBE_INTERVAL,
    DOMAIN,
    INTEGRATION_VERSION,
    MAX_POWER_PROBE_BACKOFF,
    PROBE_ISSUE_THRESHOLD,
    PROBE_METHOD_HDPARM,
    PROBE_METHOD_SMARTCTL_SAT,
)
from .power_probe import POWER_ACTIVE, POWER_STANDBY, POWER_UNKNOWN, SSHPowerStateClient
from .probe_diagnostics import (
    PowerProbeError,
    ProbeFailure,
    describe_probe_error,
    log_probe_failure,
)

_API_KEYS = ("system_info", "system_status", "device_info", "system_version")
_KNOWN_POWER_STATES = (POWER_ACTIVE, POWER_STANDBY)
# Probe failures only the user can fix, and the repair issue that explains how.
_PROBE_ISSUES = {
    "authentication_failed": "ssh_authentication_failed",
    "host_key_mismatch": "ssh_host_key_mismatch",
    "device_missing": "ssh_drive_device_missing",
    "program_missing": "ssh_probe_program_missing",
}
# Delays are relative: follow-ups occur about 2 and 5 seconds after the first.
_DEFAULT_PROBE_RETRY_DELAYS = (2.0, 3.0)


def _utc_now() -> str:
    return dt_util.utcnow().isoformat()


def _is_http_403(err: Exception) -> bool:
    return http_status(err) == 403


def _parse_timestamp(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


type MyCloudConfigEntry = ConfigEntry[MyCloudDataUpdateCoordinator]


def probe_issue_id(entry: MyCloudConfigEntry) -> str:
    """Return the id of the one repair issue an entry can have."""
    return f"ssh_power_probe_{entry.entry_id}"


class MyCloudDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Run lightweight power probes and gate complete WD API snapshots."""

    config_entry: MyCloudConfigEntry | None

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        api_client: Any,
        store: Store[dict[str, Any]],
        update_interval: timedelta,
        config_entry: MyCloudConfigEntry | None = None,
        cached_envelope: dict[str, Any] | None = None,
        power_client: SSHPowerStateClient | None = None,
        power_probe_interval: timedelta = timedelta(
            seconds=DEFAULT_POWER_PROBE_INTERVAL
        ),
        *,
        api_client_factory: Callable[[], Any] | None = None,
        probe_retry_delays: tuple[float, ...] = _DEFAULT_PROBE_RETRY_DELAYS,
        sleep_func: Callable[[float], Awaitable[None]] | None = None,
        configured_probe_method: str | None = None,
    ) -> None:
        """Take over the stored snapshot; no I/O happens here."""
        # Sleep-aware timing is owned by one lightweight background loop. Passing
        # None prevents DataUpdateCoordinator from independently scheduling a
        # second, overlapping probe/update cycle.
        super().__init__(
            hass,
            logger,
            config_entry=config_entry,
            name="mycloud_coordinator",
            update_interval=None if power_client is not None else update_interval,
            update_method=self._async_update_data,
        )
        envelope = cached_envelope or {}
        cached_data = envelope.get("data")
        self._cached_data = (
            deepcopy(cached_data)
            if isinstance(cached_data, dict)
            and all(key in cached_data for key in _API_KEYS)
            else None
        )
        self._last_full_update = envelope.get("last_full_update")
        self._persisted_fingerprint = envelope.get("ssh_host_key")
        self._api_client = api_client
        self._api_client_factory = api_client_factory
        self._active_api_client: Any = None
        self._integration_logger = logger
        self._api_started = False
        self._static_data_read = False
        self._store = store
        self._api_update_interval = update_interval
        self._power_probe_interval = power_probe_interval
        self._probe_retry_delays = probe_retry_delays
        self._sleep = sleep_func or self._async_sleep
        self.power_client = power_client
        self.drive_devices = power_client.drive_devices if power_client else ()
        self._last_probe_summary: tuple[str, ...] | None = None
        self.last_power_check: str | None = None
        self.last_successful_power_check: str | None = None
        self.last_conclusive_power_check: str | None = None
        self.power_states: dict[str, str] = {}
        self._last_confirmed_power_states: dict[str, str] = {}
        self.power_probe_status = "pending" if power_client else "disabled"
        self.power_probe_error_type: str | None = None
        self.power_probe_error_stage: str | None = None
        self.power_probe_error_duration_seconds: float | None = None
        self.power_probe_type: str | None = (
            getattr(power_client, "probe_type", "hdparm_power_state")
            if power_client
            else None
        )
        self.last_power_probe_error: str | None = None
        self.consecutive_probe_failures = 0
        self.consecutive_command_timeouts = 0
        self._last_logged_probe_failure: ProbeFailure | None = None
        self._wake_poll_pending = True
        self._last_api_attempt_at: str | None = None
        self._last_api_attempt_failed = False
        self.last_api_attempt_status = "never"
        self.last_api_error_type: str | None = None
        self.last_api_error: str | None = None
        self._last_logged_api_failure: APIFailure | None = None
        self._cycle_lock = asyncio.Lock()
        self._probe_task: asyncio.Task[None] | None = None
        self._closed = False
        self._configured_probe_method = configured_probe_method
        self._probe_loop_status = "not_started" if power_client else "disabled"
        self._api_stage = "not_started"
        self._api_poll_decision = "not_checked" if power_client else "legacy"

    @staticmethod
    async def _async_sleep(delay: float) -> None:
        """Wait between probe cycles (replaceable in tests)."""
        await asyncio.sleep(delay)

    @property
    def runtime_diagnostics(self) -> dict[str, Any]:
        """Describe each gate without exposing configuration credentials or I/O."""
        client = self.power_client
        methods = (PROBE_METHOD_HDPARM, PROBE_METHOD_SMARTCTL_SAT)
        effective = getattr(client, "probe_method", None)
        configured = self._configured_probe_method
        references = [
            parsed
            for value in (self._last_full_update, self._last_api_attempt_at)
            if (parsed := _parse_timestamp(value)) is not None
        ]
        next_api = max(references) + self._api_update_interval if references else None
        observed = _parse_timestamp(self.last_power_check)
        remaining = (
            max(0, round((next_api - observed).total_seconds(), 1))
            if next_api is not None and observed is not None
            else 0
        )
        block_reason = None
        if self._api_poll_decision == "probe_error":
            block_reason = self.power_probe_error_type
        elif self._api_poll_decision == "api_failed":
            block_reason = self.last_api_error_type
        elif self._api_poll_decision in {
            "not_checked",
            "unknown",
            "mixed",
            "standby",
            "interval_wait",
        }:
            block_reason = self._api_poll_decision
        return {
            "integration_version": INTEGRATION_VERSION,
            "configured_power_probe_method": configured
            if configured in methods
            else None,
            "effective_power_probe_method": effective if effective in methods else None,
            "checked_devices": list(self.drive_devices),
            "device_probe_results": deepcopy(getattr(client, "device_diagnostics", {})),
            "ssh_command_exit_status": getattr(
                client, "last_command_exit_status", None
            ),
            "probe_loop_status": self._probe_loop_status,
            "probe_loop_running": self._probe_task is not None
            and not self._probe_task.done(),
            "power_probe_interval_seconds": self._power_probe_interval.total_seconds(),
            "next_power_probe_delay_seconds": self.next_probe_delay,
            "api_update_interval_seconds": self._api_update_interval.total_seconds(),
            "api_poll_decision": self._api_poll_decision,
            "polling_block_reason": block_reason,
            "api_stage": self._api_stage,
            "wake_poll_pending": self._wake_poll_pending,
            "next_periodic_api_poll_at": next_api.isoformat() if next_api else None,
            "api_interval_remaining_seconds": remaining,
            "has_api_cache": self._cached_data is not None,
            "last_successful_update": self._last_full_update,
        }

    @property
    def power_probe_diagnostics(self) -> dict[str, Any]:
        """Expose safe runtime diagnostics, including when no snapshot exists."""
        return {
            "last_power_check": self.last_power_check,
            "last_successful_power_check": self.last_successful_power_check,
            "last_conclusive_power_check": self.last_conclusive_power_check,
            "consecutive_probe_failures": self.consecutive_probe_failures,
            "consecutive_command_timeouts": self.consecutive_command_timeouts,
            "power_states": dict(self.power_states),
            "raw_power_states": dict(self.power_states),
            "last_confirmed_power_states": dict(self._last_confirmed_power_states),
            "power_state_stale": self.power_state_stale,
            "power_probe_status": self.power_probe_status,
            "power_probe_error_type": self.power_probe_error_type,
            "power_probe_error_stage": self.power_probe_error_stage,
            "power_probe_error_duration_seconds": (
                self.power_probe_error_duration_seconds
            ),
            "power_probe_type": self.power_probe_type,
            "last_power_probe_error": self.last_power_probe_error,
            "api_poll_allowed": self.api_poll_allowed,
            "api_block_reason": self.api_block_reason,
        }

    @property
    def visible_power_states(self) -> dict[str, str]:
        """Return per-drive confirmed states for entity display only.

        The WD API gate never uses this mapping. It always reads the raw current,
        fail-closed ``power_states`` result directly. Confirmed states are
        deliberately runtime-only and start empty after every integration start.
        """
        return dict(self._last_confirmed_power_states)

    @property
    def power_state_stale(self) -> bool | None:
        """Report whether the current raw probe is not fully conclusive."""
        if self.power_client is None:
            return None
        return (
            self.power_probe_status in ("pending", "error", "unknown")
            or set(self.power_states) != set(self.drive_devices)
            or any(
                self.power_states.get(device) not in _KNOWN_POWER_STATES
                for device in self.drive_devices
            )
        )

    def _api_probe_gate(self) -> tuple[bool, str | None]:
        """Evaluate the WD API gate exclusively from the current raw probe."""
        if self.power_client is None:
            return True, None
        if self.power_probe_status == "error":
            return False, "probe_error"
        if not self.drive_devices or not self.power_states:
            return False, "not_checked"
        raw_states = tuple(
            self.power_states.get(device, POWER_UNKNOWN)
            for device in self.drive_devices
        )
        if POWER_UNKNOWN in raw_states:
            return False, "unknown"
        if all(state == POWER_ACTIVE for state in raw_states):
            return True, None
        if all(state == POWER_STANDBY for state in raw_states):
            return False, "standby"
        if POWER_STANDBY in raw_states:
            return False, "mixed"
        return False, "unknown"

    @property
    def api_poll_allowed(self) -> bool:
        """Return whether the current raw probe permits WD API access."""
        return self._api_probe_gate()[0]

    @property
    def api_block_reason(self) -> str | None:
        """Return an allowlisted reason when the current raw probe blocks access."""
        return self._api_probe_gate()[1]

    @property
    def api_diagnostics(self) -> dict[str, Any]:
        """Expose only sanitized runtime diagnostics for complete API attempts."""
        return {
            "last_api_attempt": self._last_api_attempt_at,
            "last_api_attempt_status": self.last_api_attempt_status,
            "last_api_error_type": self.last_api_error_type,
            "last_api_error": self.last_api_error,
        }

    @property
    def nas_data_current(self) -> bool:
        """Return False while the NAS cannot be read.

        That is the case after a failed SSH power probe, and after a failed WD
        API poll until the next one succeeds. Entities are unavailable then.
        Sleeping disks are not a failure: their last values stay visible.
        """
        if self.power_client is not None and self.power_probe_status == "error":
            return False
        return not self._last_api_attempt_failed

    @property
    def next_probe_delay(self) -> float:
        """Seconds until the next probe: the interval, longer after failures.

        Each failed probe doubles the pause, up to MAX_POWER_PROBE_BACKOFF, so an
        unreachable NAS or rejected SSH login is not retried every few seconds.
        The first successful probe restores the configured interval.
        """
        interval = self._power_probe_interval.total_seconds()
        failures = min(self.consecutive_probe_failures, 16)
        if not failures:
            return interval
        return min(
            interval * float(2**failures), max(interval, MAX_POWER_PROBE_BACKOFF)
        )

    @property
    def power_probe_task(self) -> asyncio.Task[None] | None:
        """Expose the owned task for lifecycle tests."""
        return self._probe_task

    @property
    def snapshot(self) -> dict[str, Any] | None:
        """Return the four WD API results as last read, without diagnostics."""
        return self._cached_data

    @property
    def disks(self) -> list[dict[str, Any]]:
        """Return the reported disks that get entities.

        In sleep-aware mode only disks with a configured device path count: the
        power state of any other row, such as an orphan "sdb", is never checked.
        """
        if self._cached_data is None:
            return []
        disks: list[dict[str, Any]] = self._cached_data["system_info"]["disks"]
        if self.power_client is None:
            return disks
        return [disk for disk in disks if self.drive_device_of(disk) is not None]

    @property
    def volumes(self) -> list[dict[str, Any]]:
        """Return the reported volumes."""
        if self._cached_data is None:
            return []
        volumes: list[dict[str, Any]] = self._cached_data["system_info"]["volumes"]
        return volumes

    @property
    def current_device_ids(self) -> set[str]:
        """Return the device identifiers of the NAS and its present parts."""
        if self._cached_data is None:
            return set()
        return {
            self._cached_data["device_info"]["serial_number"],
            *(disk["sn"] for disk in self.disks),
            *(volume["id"] for volume in self.volumes),
        }

    def drive_device_of(self, disk: dict[str, Any]) -> str | None:
        """Return the configured path of a reported disk.

        Only validated configuration contributes command paths. API names are
        untrusted identifiers and must match a configured basename exactly.
        """
        return next(
            (
                path
                for path in self.drive_devices
                if path.rsplit("/", 1)[-1] == disk.get("name")
            ),
            None,
        )

    def cached_setup_data(self) -> dict[str, Any] | None:
        """Return a stale initial snapshot without performing any I/O."""
        if self._cached_data is None:
            return None
        return self._cached_result(True)

    def async_start_power_probe_loop(self) -> None:
        """Start the single owned lightweight probe loop."""
        if self.power_client is None or self._closed or self._probe_task is not None:
            return
        if self.config_entry is None:
            raise RuntimeError("A config entry is required for the power probe loop")
        coroutine = self._async_power_probe_loop()
        try:
            self._probe_task = self.config_entry.async_create_background_task(
                self.hass,
                coroutine,
                name="mycloud power probe",
            )
        except BaseException:
            # Registration failed before ownership was transferred. Closing the
            # coroutine prevents an unawaited-coroutine leak on setup failure.
            coroutine.close()
            raise

    async def _async_save_cache(self) -> None:
        await self._store.async_save(
            {
                "data": deepcopy(self._cached_data),
                "last_full_update": self._last_full_update,
                "ssh_host_key": self._persisted_fingerprint,
            }
        )

    async def _async_persist_new_fingerprint(self) -> None:
        if self.power_client is None:
            return
        fingerprint = self.power_client.fingerprint
        if fingerprint and fingerprint != self._persisted_fingerprint:
            self._persisted_fingerprint = fingerprint
            await self._async_save_cache()

    async def _async_start_api(self) -> None:
        if self._api_started:
            return
        try:
            # The session stays open across polls, so no "async with" fits here.
            await self._api_client.__aenter__()  # pylint: disable=unnecessary-dunder-call
        except BaseException:
            session = getattr(self._api_client, "session", None)
            if session is not None and not getattr(session, "closed", False):
                await session.close()
            raise
        self._api_started = True

    def _set_api_stage(self, stage: str) -> None:
        """Publish fixed internal stage names even while an API call is pending."""
        self._api_stage = stage
        self.async_update_listeners()

    async def _async_fetch_once(self, api_client: Any) -> dict[str, Any]:
        # Wake-phase polls always refresh the complete snapshot. Legacy mode reads
        # the static data once per start: taken from the stored snapshot, a new
        # firmware version would never show up.
        include_static = (
            self.power_client is not None
            or not self._static_data_read
            or self._cached_data is None
        )
        self._set_api_stage("system_info")
        result = {"system_info": await api_client.system_info()}
        self._set_api_stage("system_status")
        result["system_status"] = await api_client.system_status()
        if include_static:
            self._set_api_stage("device_info")
            result["device_info"] = await api_client.device_info()
            self._set_api_stage("system_version")
            result["system_version"] = await api_client.system_version()
        else:
            assert self._cached_data is not None
            result["device_info"] = deepcopy(self._cached_data["device_info"])
            result["system_version"] = deepcopy(self._cached_data["system_version"])
        self._static_data_read = True
        return result

    async def _async_fetch_with_reauth(self, api_client: Any) -> dict[str, Any]:
        try:
            return await self._async_fetch_once(api_client)
        except Exception as err:
            if not _is_http_403(err):
                raise

        # The power gate is already satisfied. Re-authenticate once on this same
        # opened session, then repeat the complete snapshot exactly once.
        self._set_api_stage("reauthentication")
        await api_client.login()
        return await self._async_fetch_once(api_client)

    async def _async_fetch_short_lived(self) -> dict[str, Any]:
        """Open one fresh WD client for one complete sleep-aware snapshot."""
        factory = self._api_client_factory
        api_client = factory() if factory is not None else self._api_client
        if api_client is None:
            raise RuntimeError("WD API client factory returned no client")
        entered = False
        self._active_api_client = api_client
        try:
            # Closed below in a shielded task, which "async with" cannot do.
            await api_client.__aenter__()  # pylint: disable=unnecessary-dunder-call
            entered = True
            return await self._async_fetch_with_reauth(api_client)
        finally:
            try:
                close_task = asyncio.create_task(
                    self._async_close_short_api(api_client, entered)
                )
                try:
                    await asyncio.shield(close_task)
                except asyncio.CancelledError:
                    with suppress(asyncio.CancelledError, Exception):
                        await close_task
                    raise
            finally:
                self._active_api_client = None

    @staticmethod
    async def _async_close_short_api(api_client: Any, entered: bool) -> None:
        """Close an entered or partially opened short-lived API client."""
        if entered:
            await api_client.__aexit__(None, None, None)
            return
        session = getattr(api_client, "session", None)
        if session is not None and not getattr(session, "closed", False):
            await session.close()

    def _cached_result(self, data_stale: bool) -> dict[str, Any]:
        assert self._cached_data is not None
        result = deepcopy(self._cached_data)
        result.update(
            {
                "data_stale": data_stale,
                "last_full_update": self._last_full_update,
                "sleep_aware_enabled": self.power_client is not None,
            }
        )
        result.update(self.power_probe_diagnostics)
        result.update(self.api_diagnostics)
        result.update(self.runtime_diagnostics)
        return result

    def _diagnostic_signature(self) -> tuple[Any, ...]:
        return (
            tuple(
                (device, self.power_states.get(device)) for device in self.drive_devices
            ),
            tuple(
                (device, self._last_confirmed_power_states.get(device))
                for device in self.drive_devices
            ),
            self.power_probe_status,
            self.power_probe_error_type,
            self.power_probe_error_stage,
            min(self.consecutive_command_timeouts, 3),
            self.last_power_probe_error,
            self.last_api_attempt_status,
            self.last_api_error_type,
            self.last_api_error,
        )

    def _update_probe_issue(self) -> None:
        """Raise a repair issue for a lasting probe failure the user can fix.

        A single rejected login is not enough: the EX2 Ultra also refuses logins
        while all of its few SSH sessions are taken.
        """
        if self.config_entry is None:
            return
        if self.power_probe_status != "error":
            ir.async_delete_issue(self.hass, DOMAIN, probe_issue_id(self.config_entry))
            return
        issue = _PROBE_ISSUES.get(self.power_probe_error_type or "")
        if issue is None or self.consecutive_probe_failures < PROBE_ISSUE_THRESHOLD:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            probe_issue_id(self.config_entry),
            config_entry_id=self.config_entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue,
            translation_placeholders={
                "title": self.config_entry.title,
                "drive_devices": ", ".join(self.drive_devices),
            },
        )

    def _log_probe_transition(self) -> None:
        summary = tuple(
            self.power_states.get(device, POWER_UNKNOWN)
            for device in self.drive_devices
        )
        if summary == self._last_probe_summary:
            return
        self._last_probe_summary = summary
        if all(state == POWER_ACTIVE for state in summary):
            self._integration_logger.debug(
                "All configured drives are active; checking wake-phase and interval gates"
            )
        else:
            self._integration_logger.info(
                "WD API polling skipped by sleep-aware fail-closed policy; drive states: %s",
                ", ".join(summary),
            )

    def _record_probe_failure(self, err: PowerProbeError) -> None:
        failure = describe_probe_error(err)
        self.consecutive_probe_failures += 1
        is_command_timeout = (
            failure.error_type == "timeout" and failure.stage == "command"
        )
        self.consecutive_command_timeouts = (
            self.consecutive_command_timeouts + 1 if is_command_timeout else 0
        )
        self.power_states = dict.fromkeys(self.drive_devices, POWER_UNKNOWN)
        self.power_probe_status = "error"
        self.power_probe_error_type = failure.error_type
        self.power_probe_error_stage = failure.stage
        self.power_probe_error_duration_seconds = failure.duration_seconds
        self.power_probe_type = failure.probe_type
        self.last_power_probe_error = failure.summary
        should_log = failure != self._last_logged_probe_failure or (
            is_command_timeout and self.consecutive_command_timeouts <= 3
        )
        if should_log:
            log_probe_failure(
                self._integration_logger,
                failure,
                self.consecutive_command_timeouts,
            )
            self._last_logged_probe_failure = failure

    def _record_probe_success(self, states: dict[str, str], check_time: str) -> None:
        # Only configured paths and known states leave the power client.
        self.power_states = {
            device: state
            if (state := states.get(device)) in _KNOWN_POWER_STATES
            else POWER_UNKNOWN
            for device in self.drive_devices
        }
        previous_failures = self.consecutive_probe_failures
        self.last_successful_power_check = check_time
        self.consecutive_probe_failures = 0
        self.consecutive_command_timeouts = 0
        self.power_probe_status = (
            "unknown"
            if any(state == POWER_UNKNOWN for state in self.power_states.values())
            else "ok"
        )
        self.power_probe_error_type = None
        self.power_probe_error_stage = None
        self.power_probe_error_duration_seconds = None
        self.last_power_probe_error = None
        for device, state in self.power_states.items():
            if state in _KNOWN_POWER_STATES:
                self._last_confirmed_power_states[device] = state
        if all(
            self.power_states.get(device) in _KNOWN_POWER_STATES
            for device in self.drive_devices
        ):
            self.last_conclusive_power_check = check_time
        if previous_failures:
            self._integration_logger.info(
                "SSH power probe recovered after %d failed cycle(s)",
                previous_failures,
            )
        self._last_logged_probe_failure = None

    async def _async_probe_with_followups(self) -> None:
        assert self.power_client is not None
        try:
            states = await self.power_client.async_check()
            # Retry only the transient all-non-standby unknown case.
            for delay in self._probe_retry_delays:
                normalized = {
                    device: (
                        states.get(device)
                        if states.get(device) in _KNOWN_POWER_STATES
                        else POWER_UNKNOWN
                    )
                    for device in self.drive_devices
                }
                if POWER_STANDBY in normalized.values():
                    break
                if POWER_UNKNOWN not in normalized.values():
                    break
                await self._sleep(delay)
                states = await self.power_client.async_check()
        except PowerProbeError as err:
            self._record_probe_failure(err)
        else:
            check_time = _utc_now()
            self._record_probe_success(states, check_time)
        self.last_power_check = _utc_now()
        self._update_probe_issue()
        await self._async_persist_new_fingerprint()
        self._log_probe_transition()

    def _interval_due(self, now: str) -> bool:
        now_dt = _parse_timestamp(now)
        if now_dt is None:
            return True
        references = [
            parsed
            for parsed in (
                _parse_timestamp(self._last_full_update),
                _parse_timestamp(self._last_api_attempt_at),
            )
            if parsed is not None
        ]
        if not references:
            return True
        return now_dt - max(references) >= self._api_update_interval

    async def _async_full_poll(self, attempt_time: str) -> dict[str, Any]:
        self._last_api_attempt_at = attempt_time
        self.last_api_attempt_status = "in_progress"
        self._set_api_stage("opening_client")
        try:
            # The WD client sets no timeout of its own; never hold the cycle
            # lock (and with it the power probe) for minutes on a hung NAS.
            async with asyncio.timeout(API_TIMEOUT):
                if self.power_client is not None:
                    fresh_data = await self._async_fetch_short_lived()
                else:
                    await self._async_start_api()
                    fresh_data = await self._async_fetch_with_reauth(self._api_client)
        except Exception as err:  # noqa: BLE001 - third-party API errors are untyped
            failure = describe_api_error(err)
            self._last_api_attempt_failed = True
            self.last_api_attempt_status = "error"
            self.last_api_error_type = failure.error_type
            self.last_api_error = failure.summary
            self._api_poll_decision = "api_failed"
            # In legacy mode the coordinator itself logs the outage and the
            # recovery once; sleep-aware mode logs here, once per distinct cause.
            if (
                self.power_client is not None
                and failure != self._last_logged_api_failure
            ):
                log_api_failure(self._integration_logger, failure)
                self._last_logged_api_failure = failure
            if failure.error_type == "authentication_failed":
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN,
                    translation_key="api_credentials_rejected",
                    translation_placeholders={"reason": failure.summary},
                ) from None
            error_class = (
                UpdateFailedUnreachable if failure.unreachable else UpdateFailed
            )
            raise error_class(
                translation_domain=DOMAIN,
                translation_key="api_snapshot_failed",
                translation_placeholders={"reason": failure.summary},
            ) from None

        if self._last_logged_api_failure is not None:
            self._integration_logger.info("WD API snapshot recovered")
        self._last_api_attempt_failed = False
        self.last_api_attempt_status = "success"
        self.last_api_error_type = None
        self.last_api_error = None
        self._last_logged_api_failure = None
        self._cached_data = fresh_data
        self._last_full_update = _utc_now()
        self._api_stage = "complete"
        self._api_poll_decision = "snapshot_updated"
        await self._async_save_cache()
        return self._cached_result(False)

    async def _async_sleep_aware_cycle(self) -> tuple[dict[str, Any], bool]:
        before = self._diagnostic_signature()
        await self._async_probe_with_followups()
        changed = before != self._diagnostic_signature()
        all_active = self.api_poll_allowed
        any_standby = POWER_STANDBY in self.power_states.values()
        if any_standby:
            self._wake_poll_pending = True

        if not all_active:
            self._api_poll_decision = self.api_block_reason or "unknown"
            if self._cached_data is None:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="first_setup_pending"
                )
            return self._cached_result(True), changed

        now = self.last_power_check or _utc_now()
        interval_due = self._interval_due(now)
        immediate_wake_poll = self._wake_poll_pending and (
            self._last_api_attempt_at is None or not self._last_api_attempt_failed
        )
        if immediate_wake_poll or interval_due:
            self._api_poll_decision = (
                "wake_phase" if immediate_wake_poll else "interval_due"
            )
            # Consume before access. Failures cannot create a rapid retry loop.
            self._wake_poll_pending = False
            return await self._async_full_poll(now), True

        self._api_poll_decision = "interval_wait"
        if self._cached_data is None:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="api_interval_wait"
            )
        # An active, recent snapshot is not stale merely because this lightweight
        # probe intentionally skipped a full API poll.
        return self._cached_result(self._last_api_attempt_failed), changed

    @override
    async def _async_update_data(self) -> dict[str, Any]:
        async with self._cycle_lock:
            if self.power_client is not None:
                data, _ = await self._async_sleep_aware_cycle()
                return data
            return await self._async_full_poll(_utc_now())

    @callback
    def _async_publish_failure(self, err: Exception) -> None:
        """Make the entities unavailable.

        Unlike async_set_update_error this does not log: the probe and the API
        poll have already logged their failure once, without raw exception data.
        """
        self.last_exception = err
        self.last_update_success = False

    async def _async_loop_cycle(self) -> None:
        """Run one probe cycle and publish what changed."""
        try:
            async with self._cycle_lock:
                data, relevant = await self._async_sleep_aware_cycle()
        except ConfigEntryAuthFailed as err:
            # Rejected WD credentials: ask the user to sign in again. The
            # attempt timestamp still throttles retries to the API interval.
            self._async_publish_failure(err)
            if self.config_entry is not None:
                self.config_entry.async_start_reauth(self.hass)
        except UpdateFailed as err:
            if self._cached_data is None:
                self._async_publish_failure(err)
            else:
                # The diagnostics keep the last snapshot, marked stale, while
                # the entities report unavailable (see nas_data_current). The
                # attempt timestamp throttles any retry until the interval.
                self.async_set_updated_data(self._cached_result(True))
        else:
            if relevant:
                self.async_set_updated_data(data)

    async def _async_power_probe_loop(self) -> None:
        error_logged = False
        while True:
            try:
                self._probe_loop_status = "checking"
                self.async_update_listeners()
                await self._async_loop_cycle()
                self._probe_loop_status = "waiting"
                # Refresh diagnostics even without a first API snapshot or a change
                # in the NAS values. This performs no network I/O.
                self.async_update_listeners()
                error_logged = False
            except asyncio.CancelledError:
                self._probe_loop_status = "stopped"
                raise
            except Exception:
                # Nothing restarts this loop before the next reload, so an
                # unexpected error must not end it.
                if not error_logged:
                    self._integration_logger.exception(
                        "Unexpected error in the power probe loop"
                    )
                    error_logged = True
                self._probe_loop_status = "waiting"
            await self._sleep(self.next_probe_delay)

    @override
    async def async_shutdown(self) -> None:
        """Cancel the owned timer and close HTTP/SSH resources exactly once."""
        if self._closed:
            return
        self._closed = True
        self._probe_loop_status = "stopped"
        task, self._probe_task = self._probe_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await super().async_shutdown()
        try:
            if self.power_client is not None:
                await self.power_client.async_close()
        finally:
            if self._api_started:
                self._api_started = False
                await self._api_client.__aexit__(None, None, None)
