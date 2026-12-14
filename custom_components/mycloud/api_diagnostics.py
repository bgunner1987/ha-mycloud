"""Allowlisted WD API diagnostics without raw exception data."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

from wdnas_client.exceptions import InvalidLoginError, RequestFailedError

_STATUS_IN_MESSAGE = re.compile(r"\b([1-5][0-9]{2})\s*$")


def http_status(error: BaseException) -> int | None:
    """Return the HTTP status of a WD client error, if it carries one.

    wdnas-client reports a failed request as RequestFailedError("Request
    failed: 403") without a status attribute, so the code is read from the end
    of its message. Only the three-digit number leaves this function.
    """
    status = getattr(error, "status", None)
    if type(status) is int:
        return status
    for value in getattr(error, "args", ()):
        if type(value) is int and 100 <= value <= 599:
            return value
    if isinstance(error, RequestFailedError):
        match = _STATUS_IN_MESSAGE.search(str(error))
        if match is not None:
            return int(match.group(1))
    return None


@dataclass(frozen=True)
class APIFailure:
    """A safe API failure containing only fixed vocabulary."""

    error_type: str
    detail: str

    @property
    def summary(self) -> str:
        """Return a safe value for entity attributes and logs."""
        return f"{self.error_type}; stage=snapshot; {self.detail}"


def describe_api_error(error: BaseException) -> APIFailure:
    """Classify an error without copying messages, headers, or response bodies."""
    if isinstance(error, InvalidLoginError):
        return APIFailure("authentication_failed", "invalid_login")
    status = http_status(error)
    if status in (401, 403):
        return APIFailure("authentication_failed", f"http_status={status}")
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return APIFailure("timeout", "request_timeout")
    if isinstance(error, (ConnectionError, OSError)):
        return APIFailure("connection_failed", "transport_error")
    if isinstance(error, (TypeError, ValueError, KeyError)):
        return APIFailure("invalid_response", "response_validation_failed")
    return APIFailure("api_error", "details_withheld")


class SafeAPILogError(Exception):
    """Sanitized exception used instead of a raw API traceback."""


def log_api_failure(logger: logging.Logger, failure: APIFailure) -> None:
    """Log a sanitized exception and traceback exactly when requested by caller."""
    safe = SafeAPILogError(failure.summary)
    safe.__suppress_context__ = True
    try:
        raise safe
    except SafeAPILogError as sanitized:
        sanitized.__context__ = None
        logger.warning(
            "WD API snapshot failed: %s; cached values retained",
            failure.summary,
            exc_info=True,
        )
