"""Why a poll failed (v1.3.1), under real Home Assistant: the real
coordinator's refreshes fail and answer again, through Home Assistant's own
DataUpdateCoordinator. One WARNING when the run of failures starts, none
while it goes on (whatever the reason becomes), one INFO when the agent
answers; Home Assistant's own "Error fetching" line stays once per run; the
panel's host object carries the reason. Skipped without Home Assistant."""

from __future__ import annotations

import asyncio
import errno
import importlib
import logging
import socket
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

import aiohttp  # noqa: E402

from homeassistant import config_entries  # noqa: E402
from homeassistant.helpers import issue_registry as ir  # noqa: E402

from tests.test_device_names_under_registry import _make_entry, _new_hass  # noqa: E402

coordinator_mod = importlib.import_module("custom_components.smart_sniffer.coordinator")
poll_failure = importlib.import_module("custom_components.smart_sniffer.poll_failure")
panel_data = importlib.import_module("custom_components.smart_sniffer.panel_data")

LAN = "10.0.0.7"
KEY = SimpleNamespace(host=LAN, port=9099, ssl=True, is_ssl=False)


def _refused():
    return aiohttp.ClientConnectorError(KEY, ConnectionRefusedError(errno.ECONNREFUSED, "Connect call failed"))


def _unreachable():
    return aiohttp.ClientConnectorError(
        KEY, OSError(errno.EHOSTUNREACH, f"Connect call failed ('{LAN}', 9099)"))


def _dns():
    gai = socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    dns_error = getattr(aiohttp, "ClientConnectorDNSError", None)
    return dns_error(KEY, gai) if dns_error else aiohttp.ClientConnectorError(KEY, gai)


def _auth():
    return aiohttp.ClientResponseError(SimpleNamespace(real_url=f"http://{LAN}/api/drives"), (), status=401)


class _Session:
    """The agent: raises the error set for it, or answers with no drives."""

    def __init__(self):
        self.error: BaseException | None = None

    def get(self, url, headers=None, timeout=None):
        session = self

        class _Resp:
            async def __aenter__(self):
                if session.error is not None:
                    raise session.error
                return self

            async def __aexit__(self, *exc):
                return False

            def raise_for_status(self):
                return None

            async def json(self):
                return {} if url.endswith("/api/health") else []

        return _Resp()


def _ours(caplog):
    return [(r.levelname, r.getMessage()) for r in caplog.records
            if "is not answering:" in r.getMessage() or "is answering again" in r.getMessage()
            or "will keep trying" in r.getMessage()]


def _ha(caplog):
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith(("Error fetching", "Timeout fetching", "Fetching"))]


async def _setup(tmp_path, monkeypatch):
    session = _Session()
    monkeypatch.setattr(coordinator_mod, "async_get_clientsession", lambda hass: session)
    hass = await _new_hass(tmp_path)
    await ir.async_load(hass)
    entry = _make_entry("E1", "SMART Sniffer (nas1)", {"host": LAN, "port": 9099, "scan_interval": 60})
    hass.config_entries._entries["E1"] = entry
    config_entries.current_entry.set(entry)
    coordinator = coordinator_mod.SmartSnifferCoordinator(hass, entry)
    return hass, entry, coordinator, session


@pytest.mark.parametrize(("error", "reason"), [(TimeoutError(), "timeout"),
                                               (asyncio.TimeoutError(), "timeout"),
                                               (_refused(), "refused"),
                                               (_unreachable(), "unreachable"),
                                               (_dns(), "dns"),
                                               (_auth(), "auth"),
                                               (aiohttp.ClientPayloadError("cut"), "other")])
def test_each_failure_of_the_real_coordinator_has_its_reason(tmp_path, monkeypatch, caplog, error, reason):
    caplog.set_level(logging.DEBUG)

    async def main():
        hass, entry, coordinator, session = await _setup(tmp_path, monkeypatch)
        try:
            session.error = error
            await coordinator.async_refresh()
            assert not coordinator.last_update_success
            record = poll_failure.failure(hass, "E1")
            assert record["reason"] == reason
            assert record["error"].startswith(type(error).__name__)
            if reason == "timeout":
                assert "did not answer /api/drives within" in record["error"]
            warn = [m for lvl, m in _ours(caplog) if lvl == "WARNING"]
            assert warn == [f"SMART Sniffer agent at {LAN}:9099 is not answering: {reason} "
                            f"({type(error).__name__})"]
        finally:
            await hass.async_stop(force=True)
    asyncio.run(main())


def test_a_run_of_failures_logs_once_and_the_answer_once(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    async def main():
        hass, entry, coordinator, session = await _setup(tmp_path, monkeypatch)
        try:
            await coordinator.async_refresh()
            assert coordinator.last_update_success and poll_failure.failure(hass, "E1") is None
            assert _ours(caplog) == []
            # Four failing polls, the reason changing on the way.
            session.error = TimeoutError()
            await coordinator.async_refresh()
            since = poll_failure.failure(hass, "E1")["since"]
            for err in (TimeoutError(), _refused(), _refused()):
                session.error = err
                await coordinator.async_refresh()
            record = poll_failure.failure(hass, "E1")
            assert record["reason"] == "refused" and record["since"] == since
            # The panel's host object carries it.
            host = panel_data.host_object(hass, entry)
            assert host["failure"]["reason"] == "refused" and host["failure"]["since"] == since
            assert host["failure"]["error"].startswith("ClientConnectorError: Cannot connect to host")
            assert _ours(caplog) == [("WARNING", f"SMART Sniffer agent at {LAN}:9099 is not answering: "
                                                 "timeout (TimeoutError)")]
            # Home Assistant's own line: once for the run, not once per poll.
            assert len([m for m in _ha(caplog) if not m.startswith("Fetching")]) == 1
            # It answers: one INFO, the record gone, then quiet.
            session.error = None
            await coordinator.async_refresh()
            await coordinator.async_refresh()
            assert coordinator.last_update_success
            assert _ours(caplog)[1:] == [("INFO", f"SMART Sniffer agent at {LAN}:9099 is answering again")]
            assert poll_failure.failure(hass, "E1") is None
            assert panel_data.host_object(hass, entry)["failure"] is None
            # A new run warns again.
            session.error = _dns()
            await coordinator.async_refresh()
            assert _ours(caplog)[-1] == ("WARNING", f"SMART Sniffer agent at {LAN}:9099 is not answering: "
                                                    f"dns ({type(_dns()).__name__})")
            assert len(_ours(caplog)) == 3
        finally:
            await hass.async_stop(force=True)
    asyncio.run(main())


def test_a_setup_that_keeps_failing_keeps_one_record(tmp_path, monkeypatch, caplog):
    """setup_retry makes a new coordinator for every try; the record (and
    the time the failures began) stays with the entry."""
    caplog.set_level(logging.DEBUG)

    async def main():
        hass, entry, coordinator, session = await _setup(tmp_path, monkeypatch)
        try:
            session.error = _refused()
            await coordinator.async_refresh()
            since = poll_failure.failure(hass, "E1")["since"]
            again = coordinator_mod.SmartSnifferCoordinator(hass, entry)
            session.error = TimeoutError()
            await again.async_refresh()
            assert poll_failure.failure(hass, "E1")["since"] == since
            assert poll_failure.failure(hass, "E1")["reason"] == "timeout"
            assert len([x for x in _ours(caplog) if x[0] == "WARNING"]) == 1
        finally:
            await hass.async_stop(force=True)
    asyncio.run(main())
