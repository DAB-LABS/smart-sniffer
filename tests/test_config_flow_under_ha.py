"""The config flow's duplicate-agent checks, under real Home Assistant.

An agent added by hand or by the Control Center has a "{host}:{port}"
unique_id; one added through zeroconf has "smartha-{hostname}". When the
agent advertises another address than the one it was added with
(smart-sniffer-app#12: an OpenWrt router advertising its WAN address), the
integration kept offering it as discovered, and accepting made a second entry
whose entities were twins of the first (GH #64). These tests drive the flow
with a stand-in for hass.config_entries and for the agents on the network;
addresses, names and serials are invented.

A host name alone never merges two agents (two OpenWrt routers share the
default name): the existing entry's host must answer with the same host name
and the drives must match. And a rediscovery only moves an entry to a new
address when its own address no longer answers and the new one does.

Skipped without Home Assistant, like test_entities_under_ha.py.
"""

from __future__ import annotations

import asyncio
import importlib
from ipaddress import ip_address
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("homeassistant")

import aiohttp  # noqa: E402

from homeassistant.config_entries import SOURCE_USER, SOURCE_ZEROCONF  # noqa: E402
from homeassistant.data_entry_flow import AbortFlow  # noqa: E402

try:  # noqa: E402
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
except ImportError:  # HA < 2025.x
    from homeassistant.components.zeroconf import ZeroconfServiceInfo

config_flow = importlib.import_module("custom_components.smart_sniffer.config_flow")
identity = importlib.import_module("custom_components.smart_sniffer.agent_identity")

DOMAIN = "smart_sniffer"


class _Entries:
    def __init__(self, entries):
        self.entries = entries
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.flow = SimpleNamespace(async_progress_by_handler=lambda *a, **k: [])

    def async_entries(self, domain=None, include_ignore=True, include_disabled=True):
        return [e for e in self.entries if include_ignore or e.source != "ignore"]

    def async_entry_for_domain_unique_id(self, domain, unique_id):
        return next((e for e in self.entries if e.unique_id == unique_id), None)

    def async_update_entry(self, entry, **changes):
        self.updates.append((entry.entry_id, changes))
        if "data" in changes:
            entry.data = changes["data"]
        if "unique_id" in changes:
            entry.unique_id = changes["unique_id"]
        if "title" in changes:
            entry.title = changes["title"]
        return True


def _entry(entry_id, unique_id, host, port=9099, title=None, source="user", **data):
    return SimpleNamespace(
        entry_id=entry_id,
        unique_id=unique_id,
        domain=DOMAIN,
        source=source,
        state=None,
        title=title or f"SMART Sniffer ({host}:{port})",
        data={"host": host, "port": port, "token": "", "scan_interval": 60, **data},
    )


class _Net:
    """Agents on the network: "host:port" -> (hostname, serials, token), and
    optionally a dict of more /api/health fields (agent_id, mock)."""

    def __init__(self, agents):
        self.agents = agents
        self.calls: list[str] = []
        # (host, token) of every request, to check where a token went.
        self.sent: list[tuple[str, str]] = []

    def tokens_to(self, host):
        """Every token a request to ``host`` carried ("" for none)."""
        return {token for h, token in self.sent if h == host}

    def _agent(self, host, port, token):
        agent = self.agents.get(f"{host}:{port}")
        if agent is None:
            raise aiohttp.ClientError("unreachable")
        hostname, serials, needs, *more = agent
        if needs and token != needs:
            raise aiohttp.ClientError("401")
        self.more = more[0] if more else {}
        return hostname, serials

    async def get_json(self, host, port, token, path):
        self.calls.append(f"{host}:{port}{path}")
        self.sent.append((host, token))
        try:
            hostname, serials = self._agent(host, port, token)
        except aiohttp.ClientError:
            return None
        if path == "/api/health":
            body = {"status": "ok", "version": "0.8.3", **self.more}
            if hostname:
                body["hostname"] = hostname
            return body
        if serials is None:
            return None  # /api/drives cannot be read
        return [{"id": f"id-{s}", "serial": s} for s in serials]

    async def drives_status(self, host, port, token):
        """The password check (v0.9): an agent that wants a token refuses
        any other with 401."""
        self.calls.append(f"{host}:{port}/api/drives")
        self.sent.append((host, token))
        agent = self.agents.get(f"{host}:{port}")
        if agent is None:
            return "cannot_connect"
        needs = agent[2]
        return "invalid_auth" if needs and token != needs else "ok"

    async def test_connection(self, host, port, token):
        self.calls.append(f"{host}:{port}/api/health")
        self.sent.append((host, token))
        hostname, _ = self._agent(host, port, token)
        return {"status": "ok", **self.more, **({"hostname": hostname} if hostname else {})}


def _flow(entries, source, agents=None, dns=None):
    """``dns`` maps a host name to the addresses it resolves to; any other
    name does not resolve, and an address stands for itself."""
    hass = SimpleNamespace(data={}, config_entries=_Entries(entries))
    flow = config_flow.SmartSnifferConfigFlow()
    flow.hass = hass
    flow.handler = DOMAIN
    flow.flow_id = "flow0001"
    flow.context = {"source": source}
    flow.net = _Net(agents or {})
    flow._get_json = flow.net.get_json
    flow._test_connection = flow.net.test_connection
    flow._drives_status = flow.net.drives_status
    names = dns or {}

    async def resolve(host):
        try:
            return frozenset({str(ip_address(host))})
        except ValueError:
            return frozenset(names.get(host, ()))

    flow._resolve = resolve
    return flow


def _discovery(hostname, *addresses, port=9099, preferred=None, drives="2"):
    properties = {"hostname": hostname, "version": "0.8.3", "drives": drives, "auth": "0"}
    if preferred:
        properties["ip"] = preferred
    return ZeroconfServiceInfo(
        ip_address=ip_address(addresses[0]),
        ip_addresses=[ip_address(a) for a in addresses],
        port=port,
        hostname=f"{hostname}.local.",
        type="_smartha._tcp.local.",
        name=f"smartha-{hostname}._smartha._tcp.local.",
        properties=properties,
    )


def _run(coro):
    """Run a step; an AbortFlow becomes the abort result the manager makes."""
    try:
        return asyncio.run(coro)
    except AbortFlow as err:
        return {"type": "abort", "reason": err.reason}


# --- zeroconf: a hand-added entry for the same agent ---------------------------

LAN, WAN = "192.168.40.1", "203.0.113.7"
ROUTER = ("testrouter", ["SER-A1", "SER-A2"], "")


def test_same_hostname_and_drives_other_ip_aborts():
    """app#12: added at its LAN address, advertising its WAN address, both
    answering as the same agent. Already configured; host left alone."""
    entry = _entry("e1", f"{LAN}:9099", LAN)
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{LAN}:9099": ROUTER, f"{WAN}:9099": ROUTER})
    result = _run(flow.async_step_zeroconf(_discovery("testrouter", WAN, preferred=WAN)))
    assert result["type"] == "abort" and result["reason"] == "already_configured"
    assert entry.data["host"] == LAN
    assert entry.unique_id == f"{LAN}:9099"
    assert flow.hass.config_entries.updates == []


def test_advertised_address_unreachable_uses_the_drive_count():
    """The WAN address cannot be read: the TXT drive count (2) stands in."""
    entry = _entry("e1", f"{LAN}:9099", LAN)
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{LAN}:9099": ROUTER})
    result = _run(flow.async_step_zeroconf(_discovery("testrouter", WAN, preferred=WAN)))
    assert result["reason"] == "already_configured"
    assert entry.data["host"] == LAN


def test_same_hostname_different_drives_is_offered():
    """Two routers both called OpenWrt are two agents."""
    entry = _entry("e1", f"{LAN}:9099", LAN)
    other = "192.168.50.1"
    flow = _flow([entry], SOURCE_ZEROCONF, {
        f"{LAN}:9099": ("OpenWrt", ["SER-A1"], ""),
        f"{other}:9099": ("OpenWrt", ["SER-B1"], ""),
    })
    result = _run(flow.async_step_zeroconf(_discovery("OpenWrt", other, drives="1")))
    assert result["type"] == "form" and result["step_id"] == "zeroconf_confirm"


def test_same_hostname_unreadable_and_other_drive_count_is_offered():
    entry = _entry("e1", f"{LAN}:9099", LAN)
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{LAN}:9099": ("OpenWrt", ["SER-A1"], "")})
    result = _run(flow.async_step_zeroconf(_discovery("OpenWrt", WAN, preferred=WAN, drives="3")))
    assert result["type"] == "form"


def test_existing_host_unreachable_is_offered():
    """Nothing shows the two are one agent: offered, as before."""
    entry = _entry("e1", f"{LAN}:9099", LAN)
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{WAN}:9099": ROUTER})
    result = _run(flow.async_step_zeroconf(_discovery("testrouter", WAN, preferred=WAN)))
    assert result["type"] == "form"


def test_an_older_agent_without_a_hostname_is_offered():
    entry = _entry("e1", f"{LAN}:9099", LAN)
    old = ("", ["SER-A1", "SER-A2"], "")
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{LAN}:9099": old, f"{WAN}:9099": old})
    result = _run(flow.async_step_zeroconf(_discovery("testrouter", WAN, preferred=WAN)))
    assert result["type"] == "form"


def test_a_different_hostname_is_offered():
    entry = _entry("e1", f"{LAN}:9099", LAN)
    flow = _flow([entry], SOURCE_ZEROCONF, {
        f"{LAN}:9099": ROUTER, "192.168.40.20:9099": ("othernas", ["SER-C1"], ""),
    })
    result = _run(flow.async_step_zeroconf(_discovery("othernas", "192.168.40.20", drives="1")))
    assert result["type"] == "form" and flow.context["unique_id"] == "smartha-othernas"


def test_same_agent_on_another_port_is_offered():
    """The App runs a second agent on another port."""
    entry = _entry("e1", f"{LAN}:9100", LAN, port=9100)
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{LAN}:9100": ROUTER, f"{WAN}:9099": ROUTER})
    result = _run(flow.async_step_zeroconf(_discovery("testrouter", WAN, preferred=WAN)))
    assert result["type"] == "form"


def test_entry_with_a_token_is_read_with_it():
    """The entry's own address takes its token; the advertised address
    never gets it, and its drive count stands in (hacs/default#11245)."""
    entry = _entry("e1", f"{LAN}:9099", LAN, token="sekrit")
    secured = ("testrouter", ["SER-A1", "SER-A2"], "sekrit")
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{LAN}:9099": secured, f"{WAN}:9099": secured})
    result = _run(flow.async_step_zeroconf(_discovery("testrouter", WAN, preferred=WAN)))
    assert result["reason"] == "already_configured"
    assert flow.net.tokens_to(LAN) == {"sekrit"}
    assert flow.net.tokens_to(WAN) <= {""}


def test_a_discovered_address_never_gets_a_stored_token():
    """Any LAN device can advertise the service: discovery sends it no
    configured entry's token, whatever it answers."""
    entries = [_entry("e1", f"{LAN}:9099", LAN, token="sekrit"),
               _entry("e2", "192.168.40.2:9099", "192.168.40.2", token="other")]
    impostor = "192.168.40.66"
    flow = _flow(entries, SOURCE_ZEROCONF, {
        f"{LAN}:9099": ("testrouter", ["SER-A1"], "sekrit"),
        "192.168.40.2:9099": ("testrouter", ["SER-B1"], "other"),
        f"{impostor}:9099": ("testrouter", ["SER-Z9"], ""),
    })
    result = _run(flow.async_step_zeroconf(_discovery("testrouter", impostor, drives="5")))
    assert result["type"] == "form"
    assert flow.net.tokens_to(impostor) <= {""}
    assert flow.net.tokens_to(LAN) == {"sekrit"}
    assert flow.net.tokens_to("192.168.40.2") == {"other"}


def test_a_hand_added_entry_entered_by_name_keeps_its_host():
    """Entered by the agent's own name (the App's container name): no longer
    caught by the title substring test and repointed."""
    name = "abcd1234-smart-sniffer-agent"
    entry = _entry("e1", f"{name}:9099", name)
    agent = (name, ["SER-D1"], "")
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{name}:9099": agent, "172.30.33.9:9099": agent})
    result = _run(flow.async_step_zeroconf(_discovery(name, "172.30.33.9", drives="1")))
    assert result["reason"] == "already_configured"
    assert entry.data["host"] == name and entry.unique_id == f"{name}:9099"


# --- zeroconf: rediscovering an entry discovery made ---------------------------

NAS = ("nas", ["SER-N1"], "")
OLD, NEW = "192.168.40.5", "192.168.40.6"


def _known(serials):
    return identity.drive_digest([{"id": f"id-{s}", "serial": s} for s in serials])


def _discovered(host=OLD, hostname="nas", serials=("SER-N1",), port=9099, **data):
    """An entry discovery made, with what its coordinator stored about the
    agent (host name and drive digest), unless overridden."""
    stored = {"agent_hostname": hostname, "agent_drives": _known(serials), **data}
    stored = {k: v for k, v in stored.items() if v is not None}
    return _entry("e1", f"smartha-{hostname}", host, port=port, source="zeroconf",
                  title=f"SMART Sniffer ({hostname})", **stored)


def _rediscover(entry, agents, *others, dns=None, port=9099, address=NEW, hostname="nas"):
    flow = _flow([entry, *others], SOURCE_ZEROCONF, agents, dns)
    result = _run(flow.async_step_zeroconf(_discovery(hostname, address, port=port)))
    assert result["type"] == "abort" and result["reason"] == "already_configured"
    return flow


def test_a_working_host_is_not_rewritten():
    entry = _discovered()
    flow = _rediscover(entry, {f"{OLD}:9099": NAS, f"{NEW}:9099": NAS})
    assert entry.data["host"] == OLD
    assert flow.hass.config_entries.updates == []


def test_a_dead_host_moves_to_the_same_agent_at_the_advertised_address():
    """DHCP gave the agent a new address: the old one no longer answers, and
    the new one answers with the host name and drives the entry knew."""
    entry = _discovered()
    flow = _rediscover(entry, {f"{NEW}:9099": NAS})
    assert entry.data["host"] == NEW
    assert entry.unique_id == "smartha-nas" and entry.title == "SMART Sniffer (nas)"
    (change,) = [c for _, c in flow.hass.config_entries.updates]
    assert set(change) == {"data"}  # host and port only; no unique_id or title


def test_a_move_can_change_the_port():
    entry = _discovered()
    _rediscover(entry, {f"{NEW}:9100": NAS}, port=9100)
    assert (entry.data["host"], entry.data["port"]) == (NEW, 9100)


def test_a_failing_advertised_address_leaves_the_entry_alone():
    entry = _discovered()
    flow = _flow([entry], SOURCE_ZEROCONF, {})
    result = _run(flow.async_step_zeroconf(_discovery("nas", WAN, preferred=WAN)))
    assert result["reason"] == "already_configured"
    assert entry.data["host"] == OLD
    assert flow.hass.config_entries.updates == []


def test_no_stored_identity_no_move():
    """An entry whose coordinator has not stored the agent's host name and
    drives (an agent before v0.8.3, or not polled yet) is never moved."""
    for missing in ({"agent_hostname": None}, {"agent_drives": None}):
        entry = _discovered(**missing)
        flow = _rediscover(entry, {f"{NEW}:9099": NAS})
        assert entry.data["host"] == OLD and flow.hass.config_entries.updates == []
        # Decided before any request to either address.
        assert not [c for c in flow.net.calls if c.startswith((OLD, NEW))]


def test_another_host_name_at_the_new_address_is_not_moved_to():
    """A copied config on another machine announcing the same mDNS name."""
    entry = _discovered()
    _rediscover(entry, {f"{NEW}:9099": ("nas-copy", ["SER-N1"], "")})
    assert entry.data["host"] == OLD


def test_other_drives_at_the_new_address_are_not_moved_to():
    entry = _discovered()
    _rediscover(entry, {f"{NEW}:9099": ("nas", ["SER-X9"], "")})
    assert entry.data["host"] == OLD


def test_drives_without_serials_are_not_moved_to():
    entry = _discovered()
    _rediscover(entry, {f"{NEW}:9099": ("nas", [""], "")})
    assert entry.data["host"] == OLD


def test_not_moved_onto_an_address_another_entry_polls():
    """B3.2: the new address was added by hand as a second entry; moving the
    first there would make two entries poll one agent."""
    entry = _discovered()
    other = _entry("e2", f"{NEW}:9099", NEW)
    _rediscover(entry, {f"{NEW}:9099": NAS}, other)
    assert entry.data["host"] == OLD


def test_not_moved_onto_an_address_another_entry_resolves_to():
    entry = _discovered()
    other = _entry("e2", "nas-box:9099", "nas-box")
    _rediscover(entry, {f"{NEW}:9099": NAS}, other, dns={"nas-box": [NEW]})
    assert entry.data["host"] == OLD


def test_another_entry_on_another_port_does_not_block_a_move():
    entry = _discovered()
    other = _entry("e2", f"{NEW}:9100", NEW, port=9100)
    _rediscover(entry, {f"{NEW}:9099": NAS}, other)
    assert entry.data["host"] == NEW


def test_an_entry_with_a_token_is_not_moved_and_its_token_stays_home():
    """The advertised address is probed without a token, so an entry that
    has one is left where it is (hacs/default#11245)."""
    entry = _discovered(token="sekrit")
    flow = _rediscover(entry, {f"{NEW}:9099": ("nas", ["SER-N1"], "sekrit")})
    assert entry.data["host"] == OLD and flow.hass.config_entries.updates == []
    assert "sekrit" not in flow.net.tokens_to(NEW)


def test_a_move_probes_the_new_address_without_a_token():
    entry = _discovered()
    flow = _rediscover(entry, {f"{NEW}:9099": NAS})
    assert entry.data["host"] == NEW
    assert flow.net.tokens_to(NEW) == {""}


def test_a_hand_added_entry_is_never_moved():
    """B3.3: an entry added by hand and re-keyed to "smartha-" by an older
    release still has its address in its title; it stays where it is."""
    entry = _discovered()
    entry.source = "user"
    entry.title = f"SMART Sniffer ({OLD}:9099)"
    _rediscover(entry, {f"{NEW}:9099": NAS})
    assert entry.data["host"] == OLD


def test_a_legacy_discovered_entry_is_migrated_not_repointed():
    """A pre-v0.4.24 discovered entry ("{ip}:{port}", titled with the host
    name) still moves to the hostname unique_id; its working host stays."""
    entry = _entry("e1", f"{OLD}:9099", OLD, title="SMART Sniffer (nas)", source="zeroconf")
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{OLD}:9099": NAS, f"{NEW}:9099": NAS})
    result = _run(flow.async_step_zeroconf(_discovery("nas", NEW)))
    assert result["reason"] == "already_configured"
    assert entry.unique_id == "smartha-nas"
    assert entry.data["host"] == OLD


def test_a_hand_added_entry_at_the_advertised_address_keeps_its_unique_id():
    """Older releases re-keyed it to "smartha-{hostname}"; the address check
    now aborts the discovery without touching it."""
    entry = _entry("e1", f"{OLD}:9099", OLD)
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{OLD}:9099": NAS})
    result = _run(flow.async_step_zeroconf(_discovery("nas", OLD)))
    assert result["reason"] == "already_configured"
    assert entry.unique_id == f"{OLD}:9099"
    assert flow.hass.config_entries.updates == []


def test_migration_never_takes_a_unique_id_in_use():
    entry = _entry("e1", f"{OLD}:9099", OLD, title="SMART Sniffer (nas)", source="zeroconf")
    taken = _discovered(host="192.168.40.9")
    taken.entry_id = "e2"
    flow = _flow([entry, taken], SOURCE_ZEROCONF, {f"{OLD}:9099": NAS, "192.168.40.9:9099": NAS})
    _run(flow.async_step_zeroconf(_discovery("nas", NEW)))
    assert entry.unique_id == f"{OLD}:9099"


def test_an_entry_under_another_name_at_the_address_aborts():
    """The host was renamed: its entry keeps "smartha-oldname" and polls the
    address the new name is advertised at."""
    entry = _discovered(hostname="oldname")
    flow = _flow([entry], SOURCE_ZEROCONF, {f"{OLD}:9099": NAS})
    result = _run(flow.async_step_zeroconf(_discovery("nas", OLD)))
    assert result["reason"] == "already_configured"
    assert flow.hass.config_entries.updates == []


def test_unique_ids_are_never_changed_on_entries_discovery_did_not_make():
    hand = [
        _entry("e1", f"{OLD}:9099", OLD),
        _entry("e2", "nas-box:9099", "nas-box", title="SMART Sniffer (nas)"),
        _entry("e3", f"{NEW}:9100", NEW, port=9100),
    ]
    before = [e.unique_id for e in hand]
    for address in (OLD, NEW, WAN):
        flow = _flow(hand, SOURCE_ZEROCONF, {f"{OLD}:9099": NAS, f"{NEW}:9099": NAS},
                     dns={"nas-box": [OLD]})
        _run(flow.async_step_zeroconf(_discovery("nas", address)))
    assert [e.unique_id for e in hand] == before


# --- user step -----------------------------------------------------------------


def _user(flow, host, port=9099, token=""):
    return _run(flow.async_step_user(
        {"host": host, "port": port, "token": token, "scan_interval": 60}
    ))


def test_user_step_creates_an_entry():
    flow = _flow([], SOURCE_USER, {f"{LAN}:9099": ROUTER})
    result = _user(flow, LAN)
    assert result["type"] == "create_entry"
    assert flow.context["unique_id"] == f"{LAN}:9099"
    assert result["data"]["host"] == LAN


def test_user_step_aborts_on_a_discovered_entry_for_the_same_agent():
    """#64: discovered first, then added again by name from the Control
    Center. Same host name and drives at both addresses."""
    entry = _entry("e1", "smartha-testnas", "172.30.33.9", title="SMART Sniffer (testnas)")
    agent = ("testnas", ["SER-T1"], "")
    flow = _flow([entry], SOURCE_USER, {"172.30.33.9:9099": agent, "testnas-box:9099": agent})
    result = _user(flow, "testnas-box")
    assert result["type"] == "abort" and result["reason"] == "already_configured"


def test_user_step_same_hostname_other_drives_is_created():
    """A second OpenWrt router added by hand is a second agent."""
    entry = _entry("e1", "smartha-OpenWrt", LAN, title="SMART Sniffer (OpenWrt)")
    flow = _flow([entry], SOURCE_USER, {
        f"{LAN}:9099": ("OpenWrt", ["SER-A1"], ""),
        "192.168.50.1:9099": ("OpenWrt", ["SER-B1"], ""),
    })
    result = _user(flow, "192.168.50.1")
    assert result["type"] == "create_entry"


def test_user_step_existing_unreachable_is_created():
    entry = _entry("e1", "smartha-testnas", "172.30.33.9", title="SMART Sniffer (testnas)")
    flow = _flow([entry], SOURCE_USER, {"testnas-box:9099": ("testnas", ["SER-T1"], "")})
    result = _user(flow, "testnas-box")
    assert result["type"] == "create_entry"


def test_user_step_aborts_at_the_address_of_a_discovered_entry():
    """Discovered first, then added by the same address from the Control
    Center: _configured_elsewhere skips entries at the same address."""
    entry = _discovered()
    flow = _flow([entry], SOURCE_USER, {f"{OLD}:9099": NAS})
    assert _user(flow, OLD)["reason"] == "already_configured"


def test_user_step_aborts_on_a_name_that_resolves_to_an_entry():
    entry = _discovered()
    flow = _flow([entry], SOURCE_USER, {"nas-box:9099": NAS}, dns={"nas-box": [OLD]})
    assert _user(flow, "nas-box")["reason"] == "already_configured"


def test_user_step_without_a_token_sends_no_stored_token():
    """A blank password field reads the typed address with no token, never
    with an existing entry's."""
    entry = _discovered(token="sekrit")
    flow = _flow([entry], SOURCE_USER, {f"{OLD}:9099": ("nas", ["SER-N1"], "sekrit"),
                                        "nas-box:9099": ("nas", ["SER-N1"], "")})
    _user(flow, "nas-box")
    assert flow.net.tokens_to("nas-box") == {""}


def test_user_step_other_port_same_address_is_created():
    entry = _discovered()
    flow = _flow([entry], SOURCE_USER, {f"{OLD}:9100": NAS})
    assert _user(flow, OLD, port=9100)["type"] == "create_entry"


# --- zeroconf confirm: added another way while the card waited (S2) --------------


def _card(entries, agents, dns=None, address=LAN, hostname="testrouter"):
    flow = _flow(entries, SOURCE_ZEROCONF, agents, dns)
    result = _run(flow.async_step_zeroconf(_discovery(hostname, address, preferred=address)))
    assert result["type"] == "form" and result["step_id"] == "zeroconf_confirm"
    return flow


def _confirm(flow):
    return _run(flow.async_step_zeroconf_confirm({}))


def test_confirm_with_nothing_added_creates_the_entry():
    flow = _card([], {f"{LAN}:9099": ROUTER})
    result = _confirm(flow)
    assert result["type"] == "create_entry" and result["data"]["host"] == LAN


def test_confirm_after_the_same_address_was_added_aborts():
    flow = _card([], {f"{LAN}:9099": ROUTER})
    flow.hass.config_entries.entries.append(_entry("e1", f"{LAN}:9099", LAN))
    assert _confirm(flow)["reason"] == "already_configured"


def test_confirm_after_the_agent_was_added_by_another_address_aborts():
    """The Control Center added it by its WAN address; the agent at both
    addresses has the same host name and drives."""
    flow = _card([], {f"{LAN}:9099": ROUTER, f"{WAN}:9099": ROUTER})
    flow.hass.config_entries.entries.append(_entry("e1", f"{WAN}:9099", WAN))
    assert _confirm(flow)["reason"] == "already_configured"


def test_confirm_after_a_name_resolving_to_it_was_added_aborts():
    flow = _card([], {f"{LAN}:9099": ROUTER}, dns={"router-box": [LAN]})
    flow.hass.config_entries.entries.append(_entry("e1", "router-box:9099", "router-box"))
    assert _confirm(flow)["reason"] == "already_configured"


def test_confirm_after_the_same_unique_id_appeared_aborts():
    flow = _card([], {f"{LAN}:9099": ROUTER})
    flow.hass.config_entries.entries.append(
        _entry("e1", "smartha-testrouter", "192.168.40.99", source="zeroconf")
    )
    assert _confirm(flow)["reason"] == "already_configured"


def test_confirm_after_another_agent_with_the_name_was_added_creates():
    """Two routers called OpenWrt: the one added meanwhile has other drives."""
    flow = _card([], {f"{LAN}:9099": ("OpenWrt", ["SER-A1"], ""),
                      "192.168.50.1:9099": ("OpenWrt", ["SER-B1"], "")},
                 hostname="OpenWrt")
    flow.hass.config_entries.entries.append(_entry("e1", "192.168.50.1:9099", "192.168.50.1"))
    assert _confirm(flow)["type"] == "create_entry"


def test_confirm_with_a_blank_token_sends_no_stored_token():
    """The entry added while the card waited has a token; a blank field at
    confirm sends the discovered address none (hacs/default#11245)."""
    flow = _card([], {f"{LAN}:9099": ROUTER,
                      f"{WAN}:9099": ("testrouter", ROUTER[1], "sekrit")})
    flow.hass.config_entries.entries.append(_entry("e1", f"{WAN}:9099", WAN, token="sekrit"))
    # The drive count from the TXT record (2) stands in for the drives.
    assert _confirm(flow)["reason"] == "already_configured"
    assert flow.net.tokens_to(LAN) == {""}
    assert flow.net.tokens_to(WAN) == {"sekrit"}


def test_confirm_sends_only_the_typed_token():
    flow = _card([], {f"{LAN}:9099": ("testrouter", ROUTER[1], "typed"),
                      f"{WAN}:9099": ("testrouter", ROUTER[1], "sekrit")})
    flow.hass.config_entries.entries.append(_entry("e1", f"{WAN}:9099", WAN, token="sekrit"))
    assert _run(flow.async_step_zeroconf_confirm({"token": "typed"}))["reason"] == (
        "already_configured")
    assert "sekrit" not in flow.net.tokens_to(LAN)


def test_panel_add_of_a_discovered_agent_sends_no_stored_token():
    """The panel's Add of a discovered agent that wants a password (the
    import step, "hostname" given) reads its address with no token."""
    entry = _entry("e1", f"{LAN}:9099", LAN, token="sekrit")
    flow = _flow([entry], "import", {
        f"{LAN}:9099": ("testrouter", ROUTER[1], "sekrit"),
        f"{WAN}:9099": ("testrouter", ROUTER[1], ""),
    })
    _run(flow.async_step_import({"host": WAN, "port": 9099, "token": "",
                                 "hostname": "testrouter"}))
    assert "sekrit" not in flow.net.tokens_to(WAN)


def test_pick_best_ip_prefers_tailscale_over_link_local():
    info = _discovery("nas", "169.254.10.20", "100.101.102.103", "9.9.9.9")
    assert config_flow.SmartSnifferConfigFlow._pick_best_ip(info) == "100.101.102.103"
    info = _discovery("nas", "169.254.10.20", "100.101.102.103", "192.168.40.5")
    assert config_flow.SmartSnifferConfigFlow._pick_best_ip(info) == "192.168.40.5"


# --- identity stored when the entry is created (v0.8.4) ---------------------------

AGENT_ID = "3f9c0e5a7b1d4c2e8a6f0b9d1e2c3a4b"
APP = "0449a086-smart-sniffer-agent"


def test_user_step_stores_the_agents_identity():
    flow = _flow([], SOURCE_USER, {f"{LAN}:9099": (*ROUTER, {"agent_id": AGENT_ID})})
    data = _user(flow, LAN)["data"]
    assert data["agent_hostname"] == "testrouter"
    assert data["agent_drives"] == _known(ROUTER[1])
    assert data["agent_id"] == AGENT_ID
    assert "agent_mock" not in data


def test_user_step_without_drives_stores_no_digest():
    flow = _flow([], SOURCE_USER, {f"{LAN}:9099": ("testrouter", None, "", {"agent_id": AGENT_ID})})
    data = _user(flow, LAN)["data"]
    assert data["agent_hostname"] == "testrouter" and "agent_drives" not in data


def test_user_step_with_an_older_agent_stores_nothing():
    flow = _flow([], SOURCE_USER, {f"{LAN}:9099": ("", ["SER-A1"], "")})
    data = _user(flow, LAN)["data"]
    assert not {"agent_hostname", "agent_drives", "agent_id", "agent_mock"} & set(data)


def test_user_step_for_the_app_stores_its_kind():
    agents = {f"{APP}:9099": (APP, ["SER-H1"], ""),
              f"{APP}:9100": (APP, ["MOCK-R1"], "", {"mock": True})}
    flow = _flow([], SOURCE_USER, agents)
    assert _user(flow, APP)["data"]["agent_mock"] is False
    # The App's replica agent is refused (v0.9): Replicas live in the
    # integration now.
    flow = _flow([], SOURCE_USER, agents)
    result = _user(flow, APP, port=9100)
    assert result["type"] == "abort" and result["reason"] == "replicas_moved"


def test_confirm_stores_the_agents_identity():
    flow = _card([], {f"{LAN}:9099": (*ROUTER, {"agent_id": AGENT_ID})})
    data = _confirm(flow)["data"]
    assert data["agent_hostname"] == "testrouter"
    assert data["agent_drives"] == _known(ROUTER[1])
    assert data["agent_id"] == AGENT_ID


def test_confirm_with_an_older_agent_stores_nothing():
    flow = _card([], {f"{LAN}:9099": ("", ["SER-A1"], "")})
    data = _confirm(flow)["data"]
    assert not {"agent_hostname", "agent_drives", "agent_id"} & set(data)


def test_a_move_follows_a_rename_the_agent_id_confirmed():
    """The coordinator stored the new name after an agent_id-confirmed rename:
    a rediscovery under the new name moves the entry like any other."""
    entry = _discovered(hostname="nas", agent_id=AGENT_ID)
    health = {"status": "ok", "hostname": "nas-renamed", "agent_id": AGENT_ID}
    changes, other = identity.identity_changes(entry.data, health, [{"serial": "SER-N1"}])
    assert not other
    entry.data = {**entry.data, **changes}
    entry.unique_id = "smartha-nas-renamed"
    renamed = ("nas-renamed", ["SER-N1"], "")
    _rediscover(entry, {f"{NEW}:9099": renamed}, hostname="nas-renamed")
    assert entry.data["host"] == NEW


def test_another_agent_at_the_old_address_leaves_the_identity_alone():
    """A different agent_id at the entry's address stores nothing, so the
    entry's agent is still found, and moved to, at its new address."""
    entry = _discovered(hostname="nas", agent_id=AGENT_ID)
    other = {"status": "ok", "hostname": "intruder", "agent_id": "e" * 32}
    assert identity.identity_changes(entry.data, other, [{"serial": "SER-X9"}]) == ({}, True)
    flow = _rediscover(entry, {f"{NEW}:9099": ("intruder", ["SER-X9"], "")})
    assert entry.data["host"] == OLD and flow.hass.config_entries.updates == []


# --- no stored token reaches an address the entry does not own (hacs/default#11245)
# Through the flow's own HTTP helpers, with the Authorization header of every
# outgoing request recorded per host.

ROGUE = "192.168.40.66"


class _Response:
    def __init__(self, status, body):
        self.status, self._body = status, body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(None, (), status=self.status)

    async def json(self, **kwargs):
        return self._body


class _Session:
    """Agents by "host:port" -> (hostname, serials, password). Health needs
    no password; drives answer 401 to any other."""

    def __init__(self, agents):
        self.agents = agents
        self.auth: dict[str, set[str]] = {}

    def get(self, url, headers=None, timeout=None):
        hostport, _, path = url.removeprefix("http://").partition("/")
        host = hostport.rsplit(":", 1)[0]
        header = (headers or {}).get("Authorization", "")
        self.auth.setdefault(host, set()).add(header)
        agent = self.agents.get(hostport)
        if agent is None:
            raise aiohttp.ClientConnectionError("unreachable")
        hostname, serials, needs = agent
        if path == "api/health":
            return _Response(200, {"status": "ok", "version": "0.8.3", "hostname": hostname})
        if needs and header != f"Bearer {needs}":
            return _Response(401, None)
        return _Response(200, [{"id": f"id-{s}", "serial": s} for s in serials])


@pytest.fixture
def wire(monkeypatch):
    """A flow whose requests go through _Session."""

    def make(entries, source, agents):
        session = _Session(agents)
        monkeypatch.setattr(config_flow, "async_get_clientsession", lambda hass: session)
        flow = _flow(entries, source)
        for name in ("_get_json", "_test_connection", "_drives_status"):
            del flow.__dict__[name]
        return flow, session

    return make


def _stored(**data):
    return _entry("e1", f"{LAN}:9099", LAN, token="sekrit", **data)


SECURED = ("testrouter", ["SER-A1", "SER-A2"], "sekrit")


@pytest.mark.parametrize("typed", ["", "typed"])
def test_user_step_sends_a_new_address_only_the_typed_token(wire, typed):
    flow, session = wire([_stored()], SOURCE_USER, {
        f"{LAN}:9099": SECURED, f"{ROGUE}:9099": ("testrouter", ["SER-A1", "SER-A2"], typed),
    })
    result = _user(flow, ROGUE, token=typed)
    assert session.auth[LAN] == {"Bearer sekrit"}  # the entry's own address
    assert session.auth[ROGUE] == {f"Bearer {typed}" if typed else ""}
    # Read with the typed token (or none), the drives still show the same agent.
    assert result["reason"] == "already_configured"


def test_import_step_sends_a_new_address_no_stored_token(wire):
    """The panel's Add (scanned, typed or discovered row) passes no password."""
    for hostname in (None, "testrouter"):
        flow, session = wire([_stored()], "import", {
            f"{LAN}:9099": SECURED, f"{ROGUE}:9099": ("testrouter", ["SER-Z9"], ""),
        })
        data = {"host": ROGUE, "port": 9099, "token": ""}
        if hostname:
            data["hostname"] = hostname
        _run(flow.async_step_import(data))
        assert session.auth[ROGUE] == {""}, hostname
        assert session.auth[LAN] == {"Bearer sekrit"}


def test_zeroconf_and_confirm_send_a_discovered_address_no_stored_token(wire):
    flow, session = wire([_stored()], SOURCE_ZEROCONF, {
        f"{LAN}:9099": SECURED, f"{ROGUE}:9099": ("testrouter", ["SER-Z9"], ""),
    })
    result = _run(flow.async_step_zeroconf(_discovery("testrouter", ROGUE, preferred=ROGUE)))
    assert result["type"] == "form"
    assert _confirm(flow)["type"] == "create_entry"
    assert session.auth[ROGUE] == {""}
    assert session.auth[LAN] == {"Bearer sekrit"}


def test_a_rediscovery_sends_the_advertised_address_no_stored_token(wire):
    entry = _discovered(token="sekrit")
    flow, session = wire([entry], SOURCE_ZEROCONF, {f"{NEW}:9099": ("nas", ["SER-N1"], "")})
    result = _run(flow.async_step_zeroconf(_discovery("nas", NEW)))
    assert result["reason"] == "already_configured"
    assert entry.data["host"] == OLD
    assert "Bearer sekrit" not in session.auth.get(NEW, set())


def test_the_panel_row_of_a_discovery_carries_its_agent_id():
    """The + card groups a waiting discovery with the scan's answers from
    the same machine at its other address (v1.1), so the discovery keeps
    the agent_id its TXT record gave, as /api/health would spell it."""
    flow = _flow([], SOURCE_ZEROCONF)
    info = _discovery("mbair", "10.0.0.97")
    info.properties["agent_id"] = "Mbair-0123456789ab"
    result = _run(flow.async_step_zeroconf(info))
    assert result["type"] == "form"
    assert flow.context["smart_sniffer_agent"]["agent_id"] == "mbair-0123456789ab"
    # A malformed id, or none (agents before 0.8), is no id.
    for value in ("not an id!", None):
        flow = _flow([], SOURCE_ZEROCONF)
        info = _discovery("mbair", "10.0.0.97")
        if value is not None:
            info.properties["agent_id"] = value
        _run(flow.async_step_zeroconf(info))
        assert flow.context["smart_sniffer_agent"]["agent_id"] == ""
