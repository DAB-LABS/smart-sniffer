"""The SMART Sniffer panel's page against a stand-in Home Assistant.

Serves a page that plays Home Assistant's shell (host.html: a hass object
whose websocket goes over HTTP to here), the integration's panel files at
/smart_sniffer_static/ as Home Assistant serves them, and answers the
page's websocket commands with the integration's real handlers
(panel_ws.py) over a real Home Assistant core: config entries, device
registry, Stores, dispatcher. The machines are the board of
tests/panel_harness.py, built by the repo's mock agent from its replica
files. Only the network is faked: Check, Add and the password.

    PYTHONPATH=. <ha venv>/bin/python -m tests.panel_page.backend --port 8765

POST /fake/reset {"scenario": ...} starts a board afresh:
    board       HAOS (the App's agent), nas-01, studio-mac (down), backup-pi
                (wants a password); on HAOS (hassio) with the App installed
    container   the same machines on a Container install (no hassio)
    no_app      HAOS without the App and without its agent; the App note
    empty       no machines (every entry deleted this run), HAOS, no App
    imported    the board after the SMART Sniffer App handed its machines
                over: one made (offline), nas-01 known, one not moved
    multihome   the board, nas-01 storing its agent_id, and machines on two
                networks (v1.1): mbair's discovery waits on 10.0.0.97 and the
                scan of 10.0.10.0/24 finds it again on 10.0.10.184; nas-01
                answers on a second address; two clones share an agent_id
                under different host names; old-pi gives no agent_id
    solo_replica  nas-01 alone plus the Replica machine (v1.2: the Replica
                does not count for the first-load layout rule)
    replica     the board plus the Replica machine with three picks (one
                whose user file is then deleted), a user file and a file
                in the /share drop folder; the replicas-moved note set
POST /fake/control {"action": ...}: down, up (a machine stops or starts
answering), hold_cards and release_cards (the page's first load waits),
poll (a machine's new read pushed), fill (the Replica up to
its caps), drive (a drive from a fixture file, {"fixture": "<path under
tests/fixtures>"}, added to a machine's read), age (v1.2: a machine
stops answering, its last answer {"seconds": n} ago, optionally with
its poll interval {"scan_interval": s}), clone (v1.2: {"count": n} more
copies of the machine's first drive), disable (the entry disabled in Home
Assistant), app_gone (v1.3: the machine's SMART Sniffer App removed, as
app_presence flags it; {"gone": false} clears it), repairs_fix (v1.3: the
removed App's Repairs fix confirmed, which removes the entry), no_view
(v1.3: the machine not loaded and never read this run, nothing kept),
read_only (v1.3: the panel Store read only, as a newer build leaves it),
mounts (v1.3.1: the machine's filesystems replaced by {"mounts": [{"mountpoint":
..., "on_drive": true to sit on its first drive card, "use_percent": n}]}),
fail (v1.3.1: why its polls fail, {"reason": "timeout", "error": "...",
"since_seconds": n}; no reason clears it), device_path (v1.3.1: its first
drive's device path set to {"path": ...}).
GET /fake/panels (v1.3): how many times Home Assistant's panel list changed
since the reset, and the panel's sidebar title. The shell (host.html) polls
it and rebuilds the panel, as Home Assistant's frontend does on every
panels_updated for an open custom panel whose registration changed.

+ > Replica is the integration's own: its library folders live in the
test core's config folder (the drop folder in a temporary one), and the
Replica entry's coordinators and source are the real ones
(panel_harness.setup_replica_entry).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from aiohttp import web

import tests.conftest  # noqa: F401 - registers the bare package
from homeassistant.helpers.dispatcher import async_dispatcher_send
from tests import panel_harness as H

ROOT = Path(__file__).resolve().parents[2]
PANEL = ROOT / "custom_components" / "smart_sniffer" / "panel"
HERE = Path(__file__).resolve().parent

CATALOG = {
    "10.0.10.61": {"hostname": "office-nuc", "files": ["shipped.sata-ssd"], "auth": "none"},
    "office-nuc.lan": {"hostname": "office-nuc", "files": ["shipped.sata-ssd"], "auth": "none"},
    "10.0.20.14": {"hostname": "media-box", "files": ["shipped.nvme-usb"], "auth": "password"},
}
NOT_AGENT = {"10.0.10.98"}
# What the + card's Scan finds (the probe is faked): office-nuc (also the
# waiting discovery), nas-01 (added already), and garage-pi on 10.0.30.0/24.
SCAN_FOUND = {
    "10.0.10.61": {"hostname": "office-nuc", "drives": 1, "auth": "none"},
    "10.0.10.20": {"hostname": "nas-01", "drives": 4, "auth": "none"},
    "10.0.30.5": {"hostname": "garage-pi", "drives": 2, "auth": "password"},
}
# The multihome scenario (v1.1): agent_ids, and what its scan finds besides.
MAC_ID = "mbair-0123456789ab"
NAS_ID = "nas01-aaaabbbbcccc"
CLONE_ID = "clone-111122223333"
MULTI_FOUND = {
    "10.0.10.184": {"hostname": "mbair", "drives": 1, "auth": "none", "agent_id": MAC_ID},
    "10.0.10.21": {"hostname": "nas-01", "drives": 4, "auth": "none", "agent_id": NAS_ID},
    "10.0.10.77": {"hostname": "clone-a", "drives": 1, "auth": "none", "agent_id": CLONE_ID},
    "10.0.10.78": {"hostname": "clone-b", "drives": 1, "auth": "none", "agent_id": CLONE_ID},
    "10.0.10.79": {"hostname": "old-pi", "drives": 1, "auth": "none"},
    "10.0.10.80": {"hostname": "old-pi-2", "drives": 1, "auth": "none"},
}
# What zeroconf sees besides the discovery: nas-01, added already.
SEEN = [{"id": "10.0.10.20:9099", "address": "10.0.10.20", "port": 9099, "hostname": "nas-01",
         "version": "0.8.5", "drives": 4, "auth": "none", "added": True, "flow_id": None,
         "source": "seen"}]


class Backend:
    def __init__(self) -> None:
        self.hass = None
        self.board = None
        self.tmp = None
        self.subs: dict[int, H.FakeConnection] = {}
        self.next_sub = 1
        self.scenario = "board"
        self.discovered: list[dict[str, Any]] = []
        self.added: list[str] = []
        # hold_cards: the page's first load waits until release_cards.
        self.cards_gate: asyncio.Event | None = None

    async def reset(self, scenario: str) -> None:
        if self.cards_gate is not None:
            self.cards_gate.set()
            self.cards_gate = None
        if self.hass is not None:
            for conn in self.subs.values():
                for unsub in conn.subscriptions.values():
                    unsub()
            await self.hass.async_stop(force=True)
        self.subs = {}
        self.tmp = tempfile.TemporaryDirectory()
        self.scenario = scenario
        hass = await H._new_hass(self.tmp.name)
        self.hass = hass
        specs = [] if scenario == "empty" else [
            s for s in H.BOARD if not (scenario == "no_app" and s["host"].endswith("smart-sniffer-agent"))
        ]
        if scenario == "solo_replica":
            specs = [s for s in H.BOARD if s["id"] == "01NAS00000000000000000000B"]
        H.patch_replica(hass)
        rt = H.replica.runtime(hass)
        self.share = Path(self.tmp.name) / "share-replicas"
        rt.library.folders["share"] = str(self.share)
        self.board = await H.board(hass, specs)
        # The panel, registered as async_setup_panel does (v1.3: with or
        # without its sidebar entry), and every change to the panel list.
        from custom_components.smart_sniffer import panel_setup  # noqa: PLC0415

        self.panel_rev = 0

        def on_panels(_event: Any) -> None:
            self.panel_rev += 1

        hass.data[panel_setup.PANEL_TOKEN] = "test"
        await panel_setup._register_panel(hass, "test", await panel_setup._sidebar_wanted(hass))
        hass.bus.async_listen("panels_updated", on_panels)
        if scenario != "container":
            hass.config.components.add("hassio")
        app = {} if scenario in ("no_app", "empty") else {
            "slug": "a0d7b954_smart_sniffer_agent", "state": "started"}
        H.panel_data.app_info = lambda _hass: app if _hass.config.components and \
            "hassio" in _hass.config.components else None
        self.discovered = [{
            "id": "10.0.10.61:9099", "address": "10.0.10.61", "port": 9099,
            "hostname": "office-nuc", "version": "0.8.5", "drives": 1, "auth": "none",
            "added": False, "flow_id": "flow-office-nuc", "source": "discovered",
        }]
        self.added = []
        self.add_calls: list[dict[str, Any]] = []
        # Addresses Home Assistant cannot reach (multihome: a segmented
        # network, the Mac's wired address on another subnet) and the
        # addresses whose agent wants a password.
        self.unreachable: set[str] = {"10.0.0.97"} if scenario == "multihome" else set()
        self.locked: set[str] = set()
        if scenario == "multihome":
            self.discovered.append({
                "id": "10.0.0.97:9099", "address": "10.0.0.97", "port": 9099,
                "hostname": "mbair", "version": "1.0.0", "drives": 1, "auth": "none",
                "added": False, "flow_id": "flow-mbair", "source": "discovered", "agent_id": MAC_ID,
            })
            nas = self.board.entries["01NAS00000000000000000000B"]
            hass.config_entries.async_update_entry(nas, data={**nas.data, "agent_id": NAS_ID})
        self._patch()
        if scenario in ("replica", "solo_replica"):
            await self._replica_board()
        if scenario == "imported":
            await self._imported()

    async def _replica_board(self) -> None:
        hass = self.hass
        seed = ROOT / "custom_components" / "smart_sniffer" / "replicas"
        user = Path(H.replica.user_dir(hass))
        user.mkdir(parents=True, exist_ok=True)
        self.share.mkdir(parents=True, exist_ok=True)
        doc = json.loads((seed / "sata-ssd-healthy.json").read_text())
        doc.update(name="Office SSD, saved 2026-10-12", origin={"type": "saved"}, order=None)
        (user / "office-ssd.json").write_text(json.dumps(doc))
        (user / "gone-soon.json").write_text(json.dumps({**doc, "name": "Old test drive"}))
        (user / "broken.json").write_text("{not json")
        doc = json.loads((seed / "nvme-wear.json").read_text())
        doc.update(name="Lab NVMe, from the share", order=None)
        (self.share / "lab-nvme.json").write_text(json.dumps(doc))
        await H.replica.async_add(hass, ["seed.sata-hdd-reallocated", "seed.zfs-pool-degraded",
                                         "user.gone-soon"])
        (user / "gone-soon.json").unlink()
        await H.replica.async_refresh(hass, H.REPLICA_ID)
        pd = H.panel_data.panel_data(hass)
        await pd.state.async_change(lambda st: st["notes"].update(replicas_moved=False))

    def _patch(self) -> None:
        backend = self
        hass = self.hass

        async def network_rows(_hass):
            if backend.scenario == "empty":
                return []
            seen = [dict(r) for r in SEEN]
            if backend.scenario == "multihome":
                seen = [{**r, "agent_id": NAS_ID} for r in seen]
            return [r for r in backend.discovered if r["address"] not in backend.added] + seen

        async def network_info(_hass):
            return {"address": "10.0.10.5", "block": "10.0.10.0/24"}

        async def probe(_hass, address, port):
            found = dict(SCAN_FOUND)
            if backend.scenario == "multihome":
                found["10.0.10.20"] = {**found["10.0.10.20"], "agent_id": NAS_ID}
                found.update(MULTI_FOUND)
            agent = found.get(address)
            if agent is None or port != 9099 or backend.scenario == "empty":
                return "not_answering", None
            # The real scan marks the added ones, by address or stored agent_id.
            return "ok", {"id": f"{address}:{port}", "address": address, "port": port,
                          "hostname": agent["hostname"], "version": "0.8.5",
                          "drives": agent["drives"], "auth": agent["auth"], "added": False,
                          "flow_id": None, "source": "scan", "agent_id": agent.get("agent_id", "")}

        async def check(_hass, host, port):
            if host in NOT_AGENT:
                return {"error": "not_an_agent"}
            if host in backend.unreachable:
                return {"error": "not_answering"}
            if backend.scenario == "multihome" and host in MULTI_FOUND:
                agent = MULTI_FOUND[host]
                return {"id": f"{host}:{port}", "address": host, "port": port,
                        "hostname": agent["hostname"], "version": "1.0.0", "drives": agent["drives"],
                        "auth": "password" if host in backend.locked else agent["auth"],
                        "added": False, "flow_id": None, "source": "manual",
                        "agent_id": agent.get("agent_id", "")}
            agent = CATALOG.get(host)
            if agent is None:
                return {"error": "not_answering"}
            added = any(e.data.get("host") == host for e in backend.board.entries.values())
            return {"id": f"{host}:{port}", "address": host, "port": port,
                    "hostname": agent["hostname"], "version": "0.8.5", "drives": len(agent["files"]),
                    "auth": agent["auth"], "added": added, "flow_id": None, "source": "manual"}

        async def add(_hass, rows):
            out = []
            backend.add_calls.append([dict(r) for r in rows])
            for row in rows:
                # As panel_net._add_one: the first of the row's addresses
                # Home Assistant reaches; none, and nothing is made.
                order = [row["address"], *[a for a in row.get("addresses") or [] if a != row["address"]]]
                tried = [a for a in order if a in backend.unreachable]
                usable = [a for a in order if a not in backend.unreachable]
                if not usable:
                    out.append({"id": f"{row['address']}:{row['port']}", "address": row["address"],
                                "port": row["port"], "result": "cannot_connect",
                                "tried": [{"address": a, "reason": "not_answering"} for a in tried]})
                    continue
                flow_at = next((d["address"] for d in backend.discovered
                                if d.get("flow_id") and d["flow_id"] == row.get("flow_id")), None)
                row = {**row, "address": usable[0]}
                if flow_at and flow_at != usable[0]:
                    # The waiting discovery is closed: its card goes.
                    backend.discovered = [d for d in backend.discovered if d["address"] != flow_at]
                agent = CATALOG.get(row["address"]) or CATALOG.get("10.0.10.61")
                if row["address"] in MULTI_FOUND:
                    agent = {"hostname": MULTI_FOUND[row["address"]]["hostname"],
                             "files": ["shipped.sata-ssd"],
                             "auth": "password" if row["address"] in backend.locked else "none"}
                entry_id = f"01ADD{len(backend.board.entries):021d}"
                spec = {"id": entry_id, "host": row["address"], "port": row["port"],
                        "title": f"SMART Sniffer ({row['address']}:{row['port']})",
                        "data": {"agent_hostname": agent["hostname"]},
                        "files": agent["files"], "reauth": agent["auth"] == "password"}
                backend.board.add(spec)
                backend.added.append(row["address"])
                async_dispatcher_send(hass, H.panel_data.SIGNAL_PANEL_UPDATE, entry_id)
                out.append({"id": f"{row['address']}:{row['port']}", "address": row["address"],
                            "port": row["port"], "result": "created", "entry_id": entry_id,
                            "tried": [{"address": a, "reason": "not_answering"} for a in tried]})
            return out

        async def reauth(_hass, entry, password):
            if password == "slow":  # a v1.0 agent slowing this address down
                return "too_many_attempts"
            if password != "fieldpass":
                return "invalid_auth"
            backend.board.reauth.discard(entry.entry_id)
            spec = {"id": entry.entry_id, "files": ["shipped.sata-hdd-healthy"]}
            data = H.agent_data(spec["files"])
            from types import SimpleNamespace  # noqa: PLC0415

            hass.data.setdefault("smart_sniffer", {})[entry.entry_id] = {
                "coordinator": H.FakeCoordinator(data),
                "health_coordinator": SimpleNamespace(data=H.health(entry.data.get("agent_hostname"))),
            }
            H.panel_data.panel_data(hass).read_at[entry.entry_id] = H.panel_data.utc_text()
            return "ok"

        async def remove_entry(entry_id):
            if entry_id == H.REPLICA_ID:
                await H.replica.async_forget_entry(hass, entry_id)
            backend.board.entries.pop(entry_id, None)
            entry = hass.config_entries._entries.pop(entry_id, None)
            hass.data.get("smart_sniffer", {}).pop(entry_id, None)
            from homeassistant.config_entries import (  # noqa: PLC0415
                SIGNAL_CONFIG_ENTRY_CHANGED,
                ConfigEntryChange,
            )
            async_dispatcher_send(hass, SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.REMOVED, entry)
            return {"require_restart": False}

        H.panel_ws.network_rows = network_rows
        H.panel_net.async_network_info = network_info
        H.panel_net.async_probe = probe
        H.panel_ws.async_check = check
        H.panel_ws.async_add = add
        H.panel_ws._reauth = reauth
        hass.config_entries.async_remove = remove_entry

    # ── HTTP ──

    async def ws(self, request: web.Request) -> web.Response:
        msg = await request.json()
        kind = str(msg.get("type", ""))
        if kind == "auth/sign_path":
            # Home Assistant signs a path for the user; here any signature
            # is the test's.
            return web.json_response({"result": {"path": f"{msg['path']}?authSig=test-signature"}})
        if kind.startswith("smart_sniffer/panel/app_import/"):
            return await self._import_command(msg)
        name = str(msg.pop("type", "")).removeprefix("smart_sniffer/panel/")
        if name == "cards" and self.cards_gate is not None:
            await self.cards_gate.wait()
        conn = H.FakeConnection(self.hass)
        try:
            result = await H.call(self.hass, conn, name, **msg)
        except H.WsError as err:
            return web.json_response({"error": {"code": err.code, "message": err.message}})
        except KeyError:
            return web.json_response({"error": {"code": "unknown_command", "message": name}})
        return web.json_response({"result": result})

    async def _import_command(self, msg: dict[str, Any]) -> web.Response:
        from custom_components.smart_sniffer import panel_import  # noqa: PLC0415

        handler = {"dismiss": panel_import.ws_import_dismiss,
                   "discard": panel_import.ws_import_discard}.get(msg["type"].rsplit("/", 1)[1])
        if handler is None:
            return web.json_response({"error": {"code": "unknown_command", "message": msg["type"]}})
        conn = H.FakeConnection(self.hass)
        msg = {**msg, "id": next(H._ids)}
        try:
            if handler._ws_schema is not False:
                msg = handler._ws_schema(msg)
            fut = conn._future(msg["id"])
            handler(self.hass, conn, msg)
            result = await asyncio.wait_for(fut, 10)
        except H.WsError as err:
            return web.json_response({"error": {"code": err.code, "message": err.message}})
        except Exception as err:  # noqa: BLE001 - voluptuous Invalid
            return web.json_response({"error": {"code": "invalid_format", "message": str(err)}})
        async_dispatcher_send(self.hass, H.panel_data.SIGNAL_PANEL_STATE)
        return web.json_response({"result": result})

    async def agentic(self, request: web.Request) -> web.Response:
        """The raw Agentic access JSON: Home Assistant's signed link (any
        authSig here) for the page's admin; else 401."""
        from types import SimpleNamespace  # noqa: PLC0415

        if not request.query.get("authSig"):
            return web.json_response({"message": "401: Unauthorized"}, status=401)
        status, body, headers = await H.panel_ws.async_agentic_http(
            self.hass, SimpleNamespace(is_admin=True), request.query)
        return web.Response(text=body, status=status, headers=headers,
                            content_type="application/json")

    async def _imported(self) -> None:
        """The SMART Sniffer App handed its machines over: nas-01 known, an
        old box made offline, one address the App kept that is no address."""
        from custom_components.smart_sniffer import panel_import  # noqa: PLC0415
        from tests.test_device_names_under_registry import _make_entry  # noqa: PLC0415

        hass = self.hass

        async def health(_hass, address, port):
            return None

        async def create(_hass, address, port, password):
            entry = _make_entry("01OLDBOX00000000000000000E", f"SMART Sniffer ({address}:{port})",
                                {"host": address, "port": port, "token": password,
                                 "scan_interval": 60}, "import")
            hass.config_entries._entries[entry.entry_id] = entry
            return "created", entry.entry_id

        panel_import.async_health = health
        panel_import.async_create = create
        await panel_import.async_run(hass, [
            {"item_id": "nas", "kind": "field", "address": "10.0.10.20", "port": 9099,
             "password": "", "hidden": False, "removed": [], "name": "Basement NAS", "cards": {}},
            {"item_id": "old", "kind": "field", "address": "10.0.10.250", "port": 9099,
             "password": "fieldpass", "hidden": False, "removed": [], "cards": {}},
            {"item_id": "bad", "kind": "field", "address": "printer room", "port": 9099,
             "password": "", "hidden": False, "removed": [], "cards": {}},
        ])

    async def subscribe(self, request: web.Request) -> web.Response:
        conn = H.FakeConnection(self.hass)
        handler = H.command_handler("subscribe")
        msg = {"id": 1, "type": "smart_sniffer/panel/subscribe"}
        msg = handler._ws_schema(msg) if handler._ws_schema else msg
        handler(self.hass, conn, msg)
        sub = self.next_sub
        self.next_sub += 1
        self.subs[sub] = conn
        return web.json_response({"sub": sub})

    async def events(self, request: web.Request) -> web.Response:
        sub = int(request.query.get("sub", "0"))
        after = int(request.query.get("after", "0"))
        conn = self.subs.get(sub)
        if conn is None:
            return web.json_response({"events": [], "next": after, "gone": True})
        for _ in range(100):
            if len(conn.events) > after:
                break
            await asyncio.sleep(0.05)
        return web.json_response({"events": conn.events[after:], "next": len(conn.events)})

    async def unsubscribe(self, request: web.Request) -> web.Response:
        body = await request.json()
        conn = self.subs.pop(int(body.get("sub", 0)), None)
        if conn is not None:
            for unsub in conn.subscriptions.values():
                unsub()
        return web.json_response({"ok": True})

    async def reset_route(self, request: web.Request) -> web.Response:
        body = await request.json()
        await self.reset(body.get("scenario", "board"))
        return web.json_response({"ok": True, "scenario": self.scenario})

    async def control(self, request: web.Request) -> web.Response:
        body = await request.json()
        action = body.get("action")
        entry_id = body.get("entry_id")
        coord = self.board.coordinator(entry_id) if entry_id in (
            self.hass.data.get("smart_sniffer") or {}) else None
        if action == "reach":
            # Which addresses Home Assistant cannot reach, and which want a
            # password (multihome).
            self.unreachable = set(body.get("unreachable", []))
            self.locked = set(body.get("locked", []))
        elif action == "hold_cards":
            self.cards_gate = asyncio.Event()
        elif action == "release_cards" and self.cards_gate is not None:
            self.cards_gate.set()
            self.cards_gate = None
        elif action == "down" and coord is not None:
            coord.last_update_success = False
        elif action == "fill":
            entry = H.replica.replica_entry(self.hass)
            picks = H.replica.runtime(self.hass).picks_of(entry.entry_id).items if entry else []
            drives, pools = H.replica.pick_counts(picks)
            files = ["seed.sata-hdd-healthy"] * (12 - drives) + ["seed.zfs-pool-healthy"] * (4 - pools)
            if files:
                await H.replica.async_add(self.hass, files)
        elif action == "drive" and coord is not None:
            # A drive as an agent sent it, from a fixture file (v1.0: the HP
            # laptop's NVMe drive, #12), added to the machine's last read.
            from homeassistant.helpers import device_registry as dr  # noqa: PLC0415

            drive = json.loads((ROOT / "tests" / "fixtures" / body["fixture"]).read_text())
            drive[H.devstat.DEVSTAT_KEY], _ = H.devstat.merge_devstat(drive, None)
            coord.data = {**coord.data, drive["id"]: drive}
            dr.async_get(self.hass).async_get_or_create(
                config_entry_id=entry_id, identifiers={(H.DOMAIN, drive["id"])},
                name=drive["model"], model=drive["model"], serial_number=drive["serial"])
        elif action == "age" and coord is not None:
            from datetime import UTC, datetime, timedelta  # noqa: PLC0415

            pd = H.panel_data.panel_data(self.hass)
            coord.last_update_success = False
            pd.read_at[entry_id] = H.panel_data.utc_text(
                datetime.now(UTC) - timedelta(seconds=float(body.get("seconds", 0))))
            pd._built.pop(entry_id, None)
            if "scan_interval" in body:
                entry = self.hass.config_entries.async_get_entry(entry_id)
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "scan_interval": int(body["scan_interval"])})
        elif action == "clone" and coord is not None:
            first = next(v for k, v in coord.data.items() if not k.startswith("_"))
            extra = {}
            for i in range(int(body.get("count", 1))):
                drive = json.loads(json.dumps(first))
                drive["id"] = f"{first['id']}-c{i}"
                drive["serial"] = f"CLONE{i:04d}"
                extra[drive["id"]] = drive
            coord.data = {**coord.data, **extra}
        elif action == "disable" and entry_id:
            from homeassistant.config_entries import ConfigEntryDisabler  # noqa: PLC0415

            entry = self.hass.config_entries.async_get_entry(entry_id)
            object.__setattr__(entry, "disabled_by", ConfigEntryDisabler.USER)
        elif action == "app_gone" and entry_id:
            from custom_components.smart_sniffer import app_presence  # noqa: PLC0415

            if body.get("gone", True):
                app_presence._watches(self.hass)[entry_id] = app_presence._Watch(flagged=True)
            else:
                app_presence._watches(self.hass).pop(entry_id, None)
        elif action == "no_view" and entry_id:
            pd = H.panel_data.panel_data(self.hass)
            self.hass.data.get("smart_sniffer", {}).pop(entry_id, None)
            pd._built.pop(entry_id, None)
            await pd.views.async_remove(entry_id)
            pd.read_at[entry_id] = H.panel_data.utc_text()
        elif action == "mounts" and coord is not None:
            drives = [k for k in coord.data if not k.startswith("_")]
            fss = []
            for i, m in enumerate(body.get("mounts") or []):
                pct = float(m.get("use_percent", 50))
                fs = {"id": f"fs-m{i}", "uuid": f"0000000{i}-0000-4000-8000-00000000000{i}",
                      "mountpoint": m["mountpoint"], "device": m.get("device", f"/dev/disk9s{i + 1}"),
                      "fstype": m.get("fstype", "apfs"), "total_bytes": 1000000000000,
                      "used_bytes": int(10000000000 * pct), "available_bytes": int(10000000000 * (100 - pct)),
                      "use_percent": pct, "status": "ok"}
                if m.get("on_drive") and drives:
                    fs["drive_id"] = drives[0]
                fss.append(fs)
            coord.data = {**coord.data, "_filesystems": fss}
            H.panel_data.panel_data(self.hass)._built.pop(entry_id, None)
        elif action == "device_path" and coord is not None:
            first = next(k for k in coord.data if not k.startswith("_"))
            coord.data = {**coord.data, first: {**coord.data[first], "device_path": body["path"]}}
            H.panel_data.panel_data(self.hass)._built.pop(entry_id, None)
        elif action == "read_only":
            # v1.3: the panel Store as a newer SMART Sniffer left it.
            pd = H.panel_data.panel_data(self.hass)
            await pd.state.async_load()
            pd.state.read_only = True
        elif action == "repairs_fix" and entry_id:
            from custom_components.smart_sniffer import repairs  # noqa: PLC0415

            flow = await repairs.async_create_fix_flow(
                self.hass, f"app_removed_{entry_id}", {"entry_id": entry_id})
            flow.hass = self.hass
            flow.handler = "smart_sniffer"
            flow.flow_id = "fix"
            flow.context = {"issue_id": f"app_removed_{entry_id}"}
            await flow.async_step_confirm({})
            return web.json_response({"ok": True})
        elif action == "fail":
            # v1.3.1: why the machine's polls fail, as poll_failure keeps it.
            from datetime import UTC, datetime, timedelta  # noqa: PLC0415

            from custom_components.smart_sniffer import poll_failure  # noqa: PLC0415

            records = self.hass.data.setdefault(poll_failure.FAILURES, {})
            if body.get("reason") is None:
                records.pop(entry_id, None)
            else:
                since = datetime.now(UTC) - timedelta(seconds=float(body.get("since_seconds", 0)))
                records[entry_id] = {"since": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                     "reason": body["reason"], "error": body.get("error", ""),
                                     "at": H.panel_data.utc_text()}
        elif action == "up" and coord is not None:
            coord.last_update_success = True
            H.panel_data.panel_data(self.hass).read_at[entry_id] = H.panel_data.utc_text()
        if entry_id:
            async_dispatcher_send(self.hass, H.panel_data.SIGNAL_PANEL_UPDATE, entry_id)
        return web.json_response({"ok": True})

    async def upload(self, request: web.Request) -> web.Response:
        from types import SimpleNamespace  # noqa: PLC0415

        from custom_components.smart_sniffer import panel_replica  # noqa: PLC0415

        status, body = await panel_replica.async_handle_upload(
            self.hass, SimpleNamespace(is_admin=True), request.content, request.content_length)
        return web.json_response(body, status=status)

    async def panels(self, request: web.Request) -> web.Response:
        from homeassistant.components import frontend  # noqa: PLC0415

        panel = self.hass.data.get(frontend.DATA_PANELS, {}).get("smart-sniffer")
        return web.json_response({"rev": self.panel_rev,
                                  "title": getattr(panel, "sidebar_title", None)})

    async def host_page(self, request: web.Request) -> web.Response:
        return web.FileResponse(HERE / "host.html")

    async def state(self, request: web.Request) -> web.Response:
        pd = H.panel_data.panel_data(self.hass)
        await pd.state.async_load()
        return web.json_response({"state": pd.state.data, "subs": len(self.subs),
                                  "add_calls": self.add_calls,
                                  "entries": {e.entry_id: dict(e.data) for e in
                                              self.hass.config_entries.async_entries("smart_sniffer")}})


async def serve(port: int) -> None:
    backend = Backend()
    await backend.reset("board")
    app = web.Application()
    app.router.add_get("/", backend.host_page)
    app.router.add_post("/fake/ws", backend.ws)
    app.router.add_post("/fake/subscribe", backend.subscribe)
    app.router.add_get("/fake/events", backend.events)
    app.router.add_post("/fake/unsubscribe", backend.unsubscribe)
    app.router.add_post("/fake/reset", backend.reset_route)
    app.router.add_post("/fake/control", backend.control)
    app.router.add_get("/fake/state", backend.state)
    app.router.add_get("/fake/panels", backend.panels)
    app.router.add_post("/api/smart_sniffer/replica/upload", backend.upload)
    app.router.add_get("/api/smart_sniffer/agentic.json", backend.agentic)
    app.router.add_static("/smart_sniffer_static", PANEL)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    print(f"ready on {port}", flush=True)
    await asyncio.Event().wait()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    try:
        asyncio.run(serve(args.port))
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
