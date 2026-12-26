"""Allowlisted SSH diagnostics: never pass raw exceptions to a log handler."""

import asyncio
from dataclasses import dataclass, field
import errno
import logging
import socket
from typing import Any

import asyncssh

_ERROR_TYPES = {
    "authentication_failed",
    "host_key_mismatch",
    "algorithm_negotiation_failed",
    "connection_failed",
    "command_failed",
    "timeout",
    "parse_failed",
    "device_missing",
    "program_missing",
}
_DETAILS = {
    "probe_failed",
    "connect_failed",
    "command_failed",
    "nonzero_exit",
    "command_timeout",
    "unrecognized_hdparm_output",
    "cleanup_timeout",
    "process_cleanup_timeout",
    "cleanup_failed",
    "unrecognized_smartctl_output",
    "device_missing",
    "program_missing",
}
_PROBE_TYPES = {"hdparm_power_state", "smartctl_sat_power_state"}


class PowerProbeError(Exception):
    """Carry structured operation context; the message is never logged directly."""

    def __init__(
        self,
        message: str,
        *,
        stage: str = "probe",
        error_type: str | None = None,
        detail: str | None = None,
        exit_status: Any = None,
        duration_seconds: float | None = None,
        probe_type: str = "hdparm_power_state",
    ) -> None:
        """Reduce every field to its fixed vocabulary."""
        super().__init__(message)
        self.stage = (
            stage if stage in {"probe", "connect", "command", "cleanup"} else "probe"
        )
        self.error_type = error_type if error_type in _ERROR_TYPES else None
        self.detail = detail if detail in _DETAILS else "probe_failed"
        self.exit_status = (
            exit_status
            if type(exit_status) is int and 0 <= exit_status <= 255
            else None
        )
        self.duration_seconds = (
            round(duration_seconds, 3)
            if type(duration_seconds) in (int, float) and duration_seconds >= 0
            else None
        )
        self.probe_type = (
            probe_type if probe_type in _PROBE_TYPES else "hdparm_power_state"
        )


@dataclass(frozen=True)
class ProbeFailure:
    """Only fixed vocabulary, safe to store or pass to logging handlers."""

    error_type: str
    stage: str
    chain: tuple[str, ...]
    probe_type: str = "hdparm_power_state"
    # Timings are useful diagnostics but must not defeat identical-error deduplication.
    duration_seconds: float | None = field(default=None, compare=False)

    @property
    def summary(self) -> str:
        """Return a safe value for entity attributes and logs."""
        return (
            f"{self.error_type}; stage={self.stage}; probe={self.probe_type}; "
            + " <- ".join(self.chain)
        )


_KNOWN_ERRORS: tuple[tuple[type[BaseException], str, str], ...] = (
    (TimeoutError, "timeout", "TimeoutError"),
    (asyncssh.PermissionDenied, "authentication_failed", "PermissionDenied"),
    (asyncssh.IllegalUserName, "authentication_failed", "IllegalUserName"),
    (asyncssh.HostKeyNotVerifiable, "host_key_mismatch", "HostKeyNotVerifiable"),
    (asyncssh.KeyExchangeFailed, "algorithm_negotiation_failed", "KeyExchangeFailed"),
    (asyncssh.ChannelOpenError, "command_failed", "ChannelOpenError"),
    (asyncssh.ProcessError, "command_failed", "ProcessError"),
    (asyncssh.ConnectionLost, "connection_failed", "ConnectionLost"),
    (asyncssh.ProtocolError, "connection_failed", "ProtocolError"),
    (asyncssh.DisconnectError, "connection_failed", "DisconnectError"),
    (socket.gaierror, "connection_failed", "AddressResolutionError"),
    (ConnectionRefusedError, "connection_failed", "ConnectionRefusedError"),
    (ConnectionResetError, "connection_failed", "ConnectionResetError"),
    (OSError, "connection_failed", "OSError"),
)
_UNCLASSIFIED_ERRORS: tuple[tuple[type[BaseException], str], ...] = (
    (asyncio.CancelledError, "CancelledError"),
    (ValueError, "ValueError"),
    (TypeError, "TypeError"),
    (RuntimeError, "RuntimeError"),
)


def _safe_suffix(error: BaseException) -> str:
    """Return numeric codes and fixed names of an error, never its free text."""
    if isinstance(error, socket.gaierror):
        names = {
            value: name
            for name, value in vars(socket).items()
            if name.startswith("EAI_") and type(value) is int
        }
        return ": " + names.get(error.errno, "unspecified")
    if isinstance(error, OSError):
        # Export a symbolic, known errno only, never strerror/filename.
        return ": " + errno.errorcode.get(error.errno or 0, "unspecified")
    if isinstance(error, asyncssh.ChannelOpenError):
        if type(error.code) is int and 1 <= error.code <= 4:
            return f": ssh_channel_code={error.code}"
        return ""
    suffix = ""
    if (
        isinstance(error, asyncssh.DisconnectError)
        and type(error.code) is int
        and 1 <= error.code <= 15
    ):
        suffix = f": ssh_disconnect_code={error.code}"
    if isinstance(error, asyncssh.KeyExchangeFailed) and isinstance(error.reason, str):
        # Do not export server-supplied algorithm lists or free text.
        for kind in ("key exchange", "encryption", "MAC", "compression"):
            if error.reason.startswith(f"No matching {kind} algorithm"):
                return f"{suffix}: no_matching_{kind.replace(' ', '_').lower()}"
        if error.reason.startswith("Unable to find compatible server host key"):
            return f"{suffix}: no_compatible_host_key_algorithm"
    return suffix


def _describe(error: BaseException) -> tuple[str | None, str]:
    """Classify by exception type; never copy reason/args/output/host/key values."""
    if isinstance(error, PowerProbeError):
        label = f"PowerProbeError: {error.detail}"
        if error.exit_status is not None:
            label += f" (exit_status={error.exit_status})"
        return error.error_type, label
    if (
        isinstance(error, asyncssh.ConnectionLost)
        and error.reason == "Login timeout expired"
    ):
        return "timeout", "ConnectionLost: login_timeout"
    for cls, category, label in _KNOWN_ERRORS:
        if isinstance(error, cls):
            return category, label + _safe_suffix(error)
    for cls, label in _UNCLASSIFIED_ERRORS:
        if isinstance(error, cls):
            return None, label
    # Even custom class names can contain sensitive data. Never interpolate them.
    return None, "Exception: details withheld"


def describe_probe_error(error: PowerProbeError) -> ProbeFailure:
    """Preserve every node in the causal chain, without retaining raw exceptions."""
    chain = []
    categories = []
    seen = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        category, description = _describe(current)
        chain.append(description)
        if category is not None:
            categories.append(category)
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    fallback = "command_failed" if error.stage == "command" else "connection_failed"
    return ProbeFailure(
        categories[-1] if categories else fallback,
        error.stage,
        tuple(chain),
        error.probe_type,
        error.duration_seconds,
    )


def log_probe_failure(
    logger: logging.Logger,
    failure: ProbeFailure,
    consecutive_command_timeouts: int = 0,
) -> None:
    """Log safe diagnostics.

    Repeated command timeouts escalate to a warning. A NAS that cannot be reached,
    for example because it is switched off, is no fault and logged as info.
    """
    is_command_timeout = failure.error_type == "timeout" and failure.stage == "command"
    if is_command_timeout:
        log = logger.debug if consecutive_command_timeouts < 3 else logger.warning
    elif failure.error_type in ("connection_failed", "timeout"):
        log = logger.info
    else:
        log = logger.warning
    log(
        "SSH power probe failed (%s, stage=%s, probe=%s, duration_seconds=%s, "
        "consecutive_command_timeouts=%d); WD API blocked for this cycle",
        failure.error_type,
        failure.stage,
        failure.probe_type,
        failure.duration_seconds,
        consecutive_command_timeouts,
    )
