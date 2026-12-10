"""Why a poll failed (v1.3.1): each failure sorted into one reason, the
record the panel shows, and the log lines (one when the run of failures
starts, one when the agent answers again). HA-free."""

from __future__ import annotations

import asyncio
import errno
import importlib
import logging
import socket
from types import SimpleNamespace

import aiohttp
import pytest

poll_failure = importlib.import_module("custom_components.smart_sniffer.poll_failure")

LOGGER = "smart_sniffer_test_poll_failure"
KEY = SimpleNamespace(host="10.0.0.7", port=9099, ssl=True, is_ssl=False)


def _connector(os_error):
    return aiohttp.ClientConnectorError(KEY, os_error)


def _response(status):
    return aiohttp.ClientResponseError(SimpleNamespace(real_url="http://10.0.0.7:9099/api/drives"), (),
                                       status=status, message="x")


def _dns():
    gai = socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    dns_error = getattr(aiohttp, "ClientConnectorDNSError", None)
    return dns_error(KEY, gai) if dns_error else _connector(gai)


CASES = [
    ("timeout", asyncio.TimeoutError()),
    ("timeout", TimeoutError()),
    ("timeout", aiohttp.ServerTimeoutError("read")),
    ("refused", _connector(ConnectionRefusedError(errno.ECONNREFUSED, "Connect call failed"))),
    ("refused", _connector(OSError(errno.ECONNREFUSED, "Connection refused"))),
    ("refused", ConnectionRefusedError()),
    ("dns", _dns()),
    ("dns", _connector(socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided"))),
    ("dns", socket.gaierror(-2, "Name or service not known")),
    ("auth", _response(401)),
    ("auth", _response(403)),
    ("other", _response(500)),
    ("other", _response(429)),
    ("other", _connector(OSError(errno.EHOSTUNREACH, "No route to host"))),
    ("other", aiohttp.ClientPayloadError("bad body")),
    ("other", ValueError("not JSON")),
]


@pytest.mark.parametrize(("reason", "err"), CASES, ids=[f"{r}-{type(e).__name__}" for r, e in CASES])
def test_each_failure_has_its_reason(reason, err):
    assert poll_failure.classify(err) == reason


def test_the_cause_counts_when_the_error_wraps_it():
    try:
        try:
            raise _connector(ConnectionRefusedError(errno.ECONNREFUSED, "refused"))
        except aiohttp.ClientError as inner:
            raise RuntimeError("Error communicating with SMART Sniffer agent") from inner
    except RuntimeError as outer:
        assert poll_failure.classify(outer) == "refused"


def test_dns_on_the_aiohttp_of_this_home_assistant():
    """aiohttp 3.10+ has ClientConnectorDNSError; HA 2024.4's 3.9 gives a
    ClientConnectorError whose os_error is a gaierror. Both read dns."""
    assert poll_failure.classify(_dns()) == "dns"


def _hass():
    return SimpleNamespace(data={})


def _lines(caplog):
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name == LOGGER]


def test_one_warning_per_run_then_one_info(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    log = logging.getLogger(LOGGER)
    hass = _hass()
    first = poll_failure.note_failure(hass, "E1", "10.0.0.7", 9099, asyncio.TimeoutError(), log,
                                      "SMART Sniffer agent at 10.0.0.7:9099 did not answer /api/drives within 30 seconds")
    since = first["since"]
    for _ in range(3):
        poll_failure.note_failure(hass, "E1", "10.0.0.7", 9099,
                                  _connector(ConnectionRefusedError(errno.ECONNREFUSED, "refused")), log)
    record = poll_failure.failure(hass, "E1")
    assert record["reason"] == "refused" and record["since"] == since
    assert record["error"].startswith("ClientConnectorError: Cannot connect to host 10.0.0.7:9099")
    assert _lines(caplog) == [("WARNING", "SMART Sniffer agent at 10.0.0.7:9099 is not answering: "
                                          "timeout (TimeoutError)")]
    poll_failure.note_success(hass, "E1", "10.0.0.7", 9099, log)
    poll_failure.note_success(hass, "E1", "10.0.0.7", 9099, log)
    assert _lines(caplog)[1:] == [("INFO", "SMART Sniffer agent at 10.0.0.7:9099 is answering again")]
    assert poll_failure.failure(hass, "E1") is None


def test_timeout_text_is_the_message_home_assistant_logs():
    hass = _hass()
    poll_failure.note_failure(hass, "E1", "h", 1, TimeoutError(), logging.getLogger(LOGGER), "did not answer")
    assert poll_failure.failure(hass, "E1")["error"] == "TimeoutError: did not answer"
    poll_failure.note_failure(hass, "E2", "h", 1, TimeoutError(), logging.getLogger(LOGGER))
    assert poll_failure.failure(hass, "E2")["error"] == "TimeoutError"


def test_entries_are_kept_apart_and_forgotten(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    log = logging.getLogger(LOGGER)
    hass = _hass()
    poll_failure.note_failure(hass, "E1", "a", 1, _response(401), log)
    poll_failure.note_failure(hass, "E2", "b", 2, _dns(), log)
    assert poll_failure.failure(hass, "E1")["reason"] == "auth"
    assert poll_failure.failure(hass, "E2")["reason"] == "dns"
    assert len(_lines(caplog)) == 2
    poll_failure.forget(hass, "E1")
    assert poll_failure.failure(hass, "E1") is None and poll_failure.failure(hass, "E2")
    # The record handed out is a copy.
    poll_failure.failure(hass, "E2")["reason"] = "x"
    assert poll_failure.failure(hass, "E2")["reason"] == "dns"
