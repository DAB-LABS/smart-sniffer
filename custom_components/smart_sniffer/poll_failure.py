"""Why an agent is not answering (v1.3.1).

A failed drive poll is sorted into one reason the Control Center can say in
plain words:

  timeout   the host did not reply in time
  refused   the host is up, but nothing answers on the agent's port
  unreachable  no route to the host (it is off, asleep or on another
            network)
  dns       the host name does not resolve
  auth      the agent refused the password (401 or 403)
  other     anything else

For each entry the panel keeps the latest reason, the exact error text and
the time of the first failure of the run, and shows them on the entry's
cards. The record lives with the panel's data for this Home Assistant run,
so a setup that keeps failing (each retry makes a new coordinator) still
has one record, and a poll that answers clears it.

Logging: the first failure of a run logs one WARNING naming the host, port,
reason and the exception's class; nothing more is logged until the agent
answers again, which logs one INFO line. Home Assistant's own coordinator
also logs once per run ("Error fetching smart_sniffer data", then
"Fetching smart_sniffer data recovered").
"""

from __future__ import annotations

import asyncio
import errno
import logging
import socket
from datetime import UTC, datetime
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

REASONS = ("timeout", "refused", "unreachable", "dns", "auth", "other")

# A failed connect is sorted by its errno, never by its text: asyncio says
# "Connect call failed (host, port)" for every one of them, and aiohttp
# shows only that text (ClientConnectorError keeps the errno, and the
# OSError as os_error, on aiohttp 3.9 and 3.14 alike).
REFUSED_ERRNOS = frozenset({errno.ECONNREFUSED})
UNREACHABLE_ERRNOS = frozenset(
    getattr(errno, name) for name in ("EHOSTUNREACH", "ENETUNREACH", "EHOSTDOWN", "EADDRNOTAVAIL")
    if hasattr(errno, name))
# The operating system gave up on the connect (no answer at all).
TIMEOUT_ERRNOS = frozenset({errno.ETIMEDOUT})


def _errno_reason(exc: BaseException) -> str | None:
    if isinstance(exc, socket.gaierror):
        return "dns"
    for err in (exc, getattr(exc, "os_error", None)):
        number = getattr(err, "errno", None) if isinstance(err, OSError) else None
        if number in REFUSED_ERRNOS:
            return "refused"
        if number in UNREACHABLE_ERRNOS:
            return "unreachable"
        if number in TIMEOUT_ERRNOS:
            return "timeout"
    # Python makes ECONNREFUSED this class; one built without an errno.
    if isinstance(exc, ConnectionRefusedError):
        return "refused"
    return None

# hass.data key: entry_id -> the current failure record.
FAILURES = "smart_sniffer_poll_failures"


def _chain(err: BaseException) -> list[BaseException]:
    out: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = err
    while cur is not None and id(cur) not in seen:
        out.append(cur)
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return out


def classify(err: BaseException) -> str:
    """The reason for one failed poll, from the exception and its causes."""
    for exc in _chain(err):
        if isinstance(exc, aiohttp.ClientResponseError) and exc.status in (401, 403):
            return "auth"
        if type(exc).__name__ == "ConfigEntryAuthFailed":
            return "auth"
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return "timeout"
        dns_error = getattr(aiohttp, "ClientConnectorDNSError", None)
        if dns_error is not None and isinstance(exc, dns_error):
            return "dns"
        if isinstance(exc, aiohttp.ClientConnectorError) and isinstance(
                getattr(exc, "os_error", None), socket.gaierror):
            return "dns"
        reason = _errno_reason(exc)
        if reason:
            return reason
    return "other"


def _utc_text(when: datetime | None = None) -> str:
    return (when or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _records(hass: Any) -> dict[str, dict[str, Any]]:
    return hass.data.setdefault(FAILURES, {})


def error_text(err: BaseException) -> str:
    """The exception as the pop-up shows it: its class and its message."""
    text = str(err).strip()
    return f"{type(err).__name__}: {text}" if text else type(err).__name__


def note_failure(hass: Any, entry_id: str, host: str, port: Any, err: BaseException,
                 logger: logging.Logger | None = None, text: str | None = None) -> dict[str, Any]:
    """A poll of this entry failed. Keeps the latest reason and error, and
    the time the run of failures started; logs the first one only. text
    stands in for an exception with no message of its own (a timeout)."""
    reason = classify(err)
    records = _records(hass)
    record = records.get(entry_id)
    if record is None:
        record = records[entry_id] = {"since": _utc_text()}
        (logger or _LOGGER).warning(
            "SMART Sniffer agent at %s:%s is not answering: %s (%s)",
            host, port, reason, type(err).__name__)
    record.update({"reason": reason, "error": f"{type(err).__name__}: {text}" if text else error_text(err), "at": _utc_text()})
    return record


def note_success(hass: Any, entry_id: str, host: str, port: Any,
                 logger: logging.Logger | None = None) -> None:
    """A poll of this entry answered: the failure record goes, and the
    recovery is logged once."""
    if _records(hass).pop(entry_id, None) is not None:
        (logger or _LOGGER).info("SMART Sniffer agent at %s:%s is answering again", host, port)


def failure(hass: Any, entry_id: str) -> dict[str, Any] | None:
    """The entry's current failure: reason, error, since and at; None when
    its last poll answered (or none failed this run)."""
    record = (hass.data.get(FAILURES) or {}).get(entry_id)
    return dict(record) if record else None


def forget(hass: Any, entry_id: str) -> None:
    (hass.data.get(FAILURES) or {}).pop(entry_id, None)
