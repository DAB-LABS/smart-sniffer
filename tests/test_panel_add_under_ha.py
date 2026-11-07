"""The + card's Add of one machine on several networks (v1.1).

A grouped Network row carries every address its machine answered on. Home
Assistant may reach only some of them (a segmented network: HA on one
subnet, the machine's wired address on another). Add tries them in the
order the page sends and adds the first where the same agent answers; a
discovery waiting at an address HA does not reach is not used, and is
closed once the machine is added at the other. Nothing is ever dropped
silently: a row that makes no entry logs one warning with the addresses
and why. Stand-ins for the flow manager and the agents; addresses and ids
are invented. Skipped without Home Assistant.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

panel_net = importlib.import_module("custom_components.smart_sniffer.panel_net")

WIRED, WIFI, OTHER = "10.0.0.97", "10.0.10.184", "10.0.10.55"
MAC_ID = "02b87e8c52eb056ec113ff4b18670da7"
ROW = {"address": WIRED, "port": 9099, "flow_id": "flow-mac", "drives": 1,
       "addresses": [WIFI, WIRED], "hostname": "MacBook-Air", "agent_id": MAC_ID}


class _Flows:
    def __init__(self, locked=()):
        self.inits: list[tuple[str, dict | None]] = []
        self.configured: list[tuple[str, dict]] = []
        self.aborted: list[str] = []
        self.locked = set(locked)

    async def async_init(self, domain, context=None, data=None):
        self.inits.append((context["source"], data))
        if context["source"] == "user":
            return {"type": "form", "flow_id": "user1"}
        return {"type": "create_entry", "result": SimpleNamespace(entry_id=f"E-{data['host']}")}

    async def async_configure(self, flow_id, user_input):
        self.configured.append((flow_id, user_input))
        host = (user_input or {}).get("host", WIRED)
        if host in self.locked:
            return {"type": "form", "flow_id": flow_id, "errors": {"base": "invalid_auth"}}
        return {"type": "create_entry", "result": SimpleNamespace(entry_id=f"E-{host}")}

    def async_abort(self, flow_id):
        self.aborted.append(flow_id)

    def async_progress_by_handler(self, *a, **kw):
        return []


def _hass(flows):
    return SimpleNamespace(data={}, config_entries=SimpleNamespace(
        flow=flows, async_entries=lambda *a, **kw: []))


def _agents(monkeypatch, answers, flow_at=WIRED):
    """answers: address -> (hostname, agent_id, auth) or an error code."""
    asked: list[str] = []

    async def check(hass, host, port):
        asked.append(host)
        found = answers.get(host, "not_answering")
        if isinstance(found, str):
            return {"error": found}
        hostname, agent_id, auth = found
        return {"id": f"{host}:{port}", "address": host, "port": port, "hostname": hostname,
                "agent_id": agent_id, "auth": auth, "added": False, "source": "manual"}

    monkeypatch.setattr(panel_net, "async_check", check)
    monkeypatch.setattr(panel_net, "discovered_rows", lambda hass: [
        {"flow_id": "flow-mac", "address": flow_at, "port": 9099}] if flow_at else [])
    return asked


def _add(flows, rows):
    return asyncio.run(panel_net.async_add(_hass(flows), rows))


def test_added_at_the_address_ha_reaches_and_the_stale_discovery_closes(monkeypatch):
    asked = _agents(monkeypatch, {WIFI: ("MacBook-Air", MAC_ID, "none")})
    flows = _Flows()
    [out] = _add(flows, [ROW])
    assert out["result"] == "created" and out["address"] == WIFI
    assert out["tried"] == [{"address": WIRED, "reason": "not_answering"}]
    # The page's order: its address first, then the others.
    assert asked == [WIRED, WIFI]
    # The discovery at the wired address is never configured, only closed.
    assert ("user", None) in flows.inits
    assert flows.configured == [("user1", {"host": WIFI, "port": 9099, "token": "",
                                           "scan_interval": 60})]
    assert flows.aborted == ["flow-mac"]


def test_nothing_reachable_makes_nothing_and_says_so_once(monkeypatch, caplog):
    _agents(monkeypatch, {})
    flows = _Flows()
    caplog.set_level(logging.WARNING)
    [out] = _add(flows, [ROW])
    assert out["result"] == "cannot_connect"
    assert out["tried"] == [{"address": WIRED, "reason": "not_answering"},
                            {"address": WIFI, "reason": "not_answering"}]
    assert flows.inits == [] and flows.configured == [] and flows.aborted == []
    lines = [r for r in caplog.records if r.name == panel_net.__name__]
    assert len(lines) == 1 and lines[0].levelno == logging.WARNING
    text = lines[0].getMessage()
    assert "MacBook-Air" in text and f"{WIRED}:9099 not_answering" in text
    assert f"{WIFI}:9099 not_answering" in text


def test_the_discovery_is_used_when_its_address_answers(monkeypatch):
    _agents(monkeypatch, {WIRED: ("MacBook-Air", MAC_ID, "none"), WIFI: ("MacBook-Air", MAC_ID, "none")})
    flows = _Flows()
    [out] = _add(flows, [ROW])
    assert out["result"] == "created" and out["address"] == WIRED
    assert flows.configured == [("flow-mac", {})] and flows.inits == []
    assert flows.aborted == []


def test_a_reachable_address_that_wants_a_password_is_added_through_import(monkeypatch):
    _agents(monkeypatch, {WIFI: ("MacBook-Air", MAC_ID, "password")})
    flows = _Flows(locked={WIFI})
    [out] = _add(flows, [ROW])
    assert out["result"] == "created" and out["address"] == WIFI
    assert flows.inits[-1] == ("import", {"host": WIFI, "port": 9099, "token": "", "drives": 1})
    assert flows.aborted == ["user1", "flow-mac"]


def test_another_agent_at_one_of_the_addresses_is_never_added_instead(monkeypatch):
    row = {**ROW, "addresses": [OTHER, WIFI]}
    _agents(monkeypatch, {OTHER: ("printer-pi", "f" * 32, "none"), WIFI: ("MacBook-Air", MAC_ID, "none")})
    flows = _Flows()
    [out] = _add(flows, [row])
    assert out["address"] == WIFI
    assert out["tried"] == [{"address": WIRED, "reason": "not_answering"},
                            {"address": OTHER, "reason": "another_agent"}]


def test_a_single_address_that_fails_is_logged(monkeypatch, caplog):
    _agents(monkeypatch, {}, flow_at=None)

    class _Down(_Flows):
        async def async_configure(self, flow_id, user_input):
            return {"type": "form", "flow_id": flow_id, "errors": {"base": "cannot_connect"}}

    flows = _Down()
    caplog.set_level(logging.WARNING)
    [out] = _add(flows, [{"address": WIRED, "port": 9099, "flow_id": None}])
    assert out["result"] == "cannot_connect"
    lines = [r.getMessage() for r in caplog.records if r.name == panel_net.__name__]
    assert lines == [f"SMART Sniffer panel: {WIRED}:9099 was not added: cannot_connect at {WIRED}:9099"]


def test_the_command_takes_the_rows_addresses():
    panel_ws = importlib.import_module("custom_components.smart_sniffer.panel_ws")
    row = panel_ws.ROW({**ROW, "unknown": 1})
    assert row["addresses"] == [WIFI, WIRED] and row["hostname"] == "MacBook-Air"
    assert "unknown" not in row
    assert panel_ws.ROW({"address": WIRED, "port": 9099}) == {"address": WIRED, "port": 9099}
