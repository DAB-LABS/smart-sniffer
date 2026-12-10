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

import pytest

aiohttp = pytest.importorskip("aiohttp")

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
    ("other", _connector(OSError(errno.ECONNRESET, "Connect call failed ('10.0.0.7', 9099)"))),
    ("other", _connector(OSError("Multiple exceptions: [Errno 113] ..., [Errno 111] ..."))),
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


# ── v1.3.1 round 3: connect failures by errno ───────────────────────────
# asyncio's text is the same for every failed connect; only the errno says
# which it was. Both shapes: the ClientConnectorError aiohttp raises (its
# errno and its os_error), and the bare OSError it wraps (the cause).

ERRNO_CASES = [
    ("refused", errno.ECONNREFUSED),
    ("unreachable", errno.EHOSTUNREACH),
    ("unreachable", errno.ENETUNREACH),
    ("unreachable", errno.EHOSTDOWN),
    ("unreachable", errno.EADDRNOTAVAIL),
    ("timeout", errno.ETIMEDOUT),
    ("other", errno.ECONNRESET),
    ("other", errno.EPIPE),
]


def _connect_failed(number):
    # As asyncio's sock_connect raises it (selector_events.py).
    return OSError(number, "Connect call failed ('10.0.10.184', 9099)")


@pytest.mark.parametrize(("reason", "number"), ERRNO_CASES, ids=[errno.errorcode[n] for _, n in ERRNO_CASES])
def test_connect_failures_by_errno_in_both_shapes(reason, number):
    os_error = _connect_failed(number)
    wrapped = _connector(os_error)
    # The text gives nothing away: the same for every errno.
    assert "Connect call failed ('10.0.10.184', 9099)" in str(wrapped)
    assert poll_failure.classify(wrapped) == reason
    assert poll_failure.classify(os_error) == reason
    try:
        try:
            raise wrapped from os_error
        except aiohttp.ClientError as inner:
            raise RuntimeError("Error communicating with SMART Sniffer agent") from inner
    except RuntimeError as outer:
        assert poll_failure.classify(outer) == reason


def _real_poll(failure, connect_timeout=5.0):
    """A real aiohttp ClientSession poll of 10.0.10.184:9099 whose socket
    connect fails as the operating system would make it fail: aiohttp of
    this Home Assistant wraps it its own way (3.9: loop.create_connection;
    3.10+: aiohappyeyeballs)."""
    async def main():
        loop = asyncio.get_running_loop()

        async def sock_connect(sock, address):
            if failure is None:
                await asyncio.sleep(60)
            raise OSError(failure, f"Connect call failed {address}")

        loop.sock_connect = sock_connect
        timeout = aiohttp.ClientTimeout(total=30, connect=connect_timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                async with session.get("http://10.0.10.184:9099/api/drives") as resp:
                    await resp.json()
            except Exception as err:  # noqa: BLE001
                return err
        return None
    return asyncio.run(main())


@pytest.mark.parametrize(("reason", "number"), ERRNO_CASES[:6], ids=[errno.errorcode[n] for _, n in ERRNO_CASES[:6]])
def test_real_aiohttp_connect_failures(reason, number):
    err = _real_poll(number)
    assert isinstance(err, aiohttp.ClientConnectorError), repr(err)
    assert err.os_error.errno == number and err.errno == number
    assert "Connect call failed ('10.0.10.184', 9099)" in str(err)
    assert poll_failure.classify(err) == reason


def test_real_aiohttp_connect_timeout_is_a_timeout():
    err = _real_poll(None, connect_timeout=0.2)
    assert isinstance(err, (asyncio.TimeoutError, TimeoutError)), repr(err)
    assert poll_failure.classify(err) == "timeout"


def test_real_refused_on_a_closed_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    async def main():
        async with aiohttp.ClientSession() as session:
            try:
                async with session.get(f"http://127.0.0.1:{port}/api/drives"):
                    pass
            except aiohttp.ClientError as err:
                return err
    err = asyncio.run(main())
    assert poll_failure.classify(err) == "refused", repr(err)
