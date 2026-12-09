"""The removed SMART Sniffer App (v1.3): app_presence.py, repairs.py and the
panel's side of it.

A real Home Assistant core (config entries, device and issue registries,
dispatcher) with the machines of tests/panel_harness.py. The Supervisor is
faked at the public hassio names the integration reads: get_addons_list
(2026.4 and later) and get_supervisor_info (before). Skipped without Home
Assistant, like the other *_under_ha tests.
"""

from __future__ import annotations

import asyncio
import enum
import importlib
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState  # noqa: E402
from homeassistant.exceptions import ConfigEntryNotReady  # noqa: E402
from homeassistant.helpers import issue_registry as ir  # noqa: E402
from homeassistant.helpers.dispatcher import async_dispatcher_connect  # noqa: E402

from tests import panel_harness as H  # noqa: E402
from tests.test_device_names_under_registry import _make_entry, _package_init  # noqa: E402

presence = importlib.import_module("custom_components.smart_sniffer.app_presence")
repairs = importlib.import_module("custom_components.smart_sniffer.repairs")
source = importlib.import_module("custom_components.smart_sniffer.source")

hassio = pytest.importorskip("homeassistant.components.hassio")

APP = "01APP00000000000000000000A"
NAS = "01NAS00000000000000000000B"
STORE_SLUG = "a0d7b954_smart_sniffer_agent"
DEV_SLUG = "local_smart_sniffer_agent"
APP_SPEC = {"id": APP, "host": "a0d7b954-smart-sniffer-agent", "port": 9099,
            "title": "SMART Sniffer (HAOS)", "source": "hassio",
            "data": {"agent_hostname": "a0d7b954-smart-sniffer-agent", "app_slug": STORE_SLUG},
            "files": ["shipped.sata-hdd-healthy"]}
NAS_SPEC = H.BOARD[1]


class NotReady(Exception):
    """Stands in for HassioNotReadyError (2026.12) on any version."""


class State(enum.Enum):
    STARTED = "started"


class Supervisor:
    """What the Supervisor's list says, at the public names, in either shape."""

    def __init__(self, monkeypatch, shape="2026"):
        self.apps: list | None = [{"slug": STORE_SLUG, "state": "started"},
                                  {"slug": "core_ssh", "state": "started"}]
        self.reads = 0
        self.not_ready = False
        if shape == "2026":
            monkeypatch.setattr(hassio, "get_addons_list", self._list, raising=False)
        else:
            monkeypatch.delattr(hassio, "get_addons_list", raising=False)
            monkeypatch.setattr(hassio, "get_supervisor_info", self._info, raising=False)
        # The info cache never drops an uninstalled App before 2026.5: it
        # must never be what decides.
        monkeypatch.setattr(hassio, "get_addons_info",
                            lambda hass: {STORE_SLUG: {"state": "started"}}, raising=False)

    def _list(self, hass):
        self.reads += 1
        if self.not_ready:
            raise NotReady
        return None if self.apps is None else [dict(a) if isinstance(a, dict) else a for a in self.apps]

    def _info(self, hass):
        self.reads += 1
        if self.not_ready:
            return None
        return {"version": "2024.04.0", "addons": self.apps}

    def remove(self, slug=STORE_SLUG):
        self.apps = [a for a in (self.apps or []) if a["slug"] != slug]

    def install(self, slug=STORE_SLUG):
        self.apps = [*(self.apps or []), {"slug": slug, "state": "started"}]


class Clock:
    def __init__(self, monkeypatch):
        self.t = 1000.0
        monkeypatch.setattr(presence, "_now", lambda: self.t)

    def advance(self, minutes):
        self.t += minutes * 60


def run(tmp_path, body, monkeypatch, specs=None, hassio_on=True):
    async def main():
        hass = await H._new_hass(tmp_path)
        try:
            await ir.async_load(hass)
            if hassio_on:
                hass.config.components.add("hassio")
            board = await H.board(hass, [APP_SPEC, NAS_SPEC] if specs is None else specs,
                                  monkeypatch)
            presence.async_setup(hass)
            await body(hass, board)
        finally:
            await hass.async_stop(force=True)
    asyncio.run(main())


def _issue(hass, entry_id=APP):
    return ir.async_get(hass).async_get_issue("smart_sniffer", presence.issue_id(entry_id))


def _signals(hass):
    got = []
    async_dispatcher_connect(hass, H.panel_data.SIGNAL_PANEL_UPDATE, got.append)
    return got


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0.01)


def _fail(hass, entry, clock, minutes=5):
    """A failed poll, then time passes."""
    presence.async_check_after_failure(hass, entry)
    clock.advance(minutes)


def test_the_panel_signal_is_the_panels():
    assert presence.SIGNAL_PANEL_UPDATE == H.panel_data.SIGNAL_PANEL_UPDATE
    assert H.panel_data.APP_SLUG_SUFFIX == presence.APP_SLUG_SUFFIX


# ── The installed list ────────────────────────────────────────────────────


@pytest.mark.parametrize("shape", ["2024", "2026"])
def test_installed_apps_reads_the_installed_list_not_the_info_cache(tmp_path, monkeypatch, shape):
    sup = Supervisor(monkeypatch, shape)

    async def body(hass, board):
        apps = presence.installed_apps(hass)
        assert [a["slug"] for a in apps] == [STORE_SLUG, "core_ssh"]
        assert presence.app_gone(hass, board.entries[APP]) is False
        sup.remove()
        # The info cache still has it (2024.4 to 2026.4 never prune it).
        assert presence.app_gone(hass, board.entries[APP]) is True
        assert H.panel_data.app_info(hass) == {}
        sup.install()
        assert H.panel_data.app_info(hass) == {"slug": STORE_SLUG, "state": "started"}
    run(tmp_path, body, monkeypatch)


def test_installed_apps_2026_shape_not_ready_and_odd_values(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch, "2026")

    async def body(hass, board):
        sup.not_ready = True
        assert presence.installed_apps(hass) is None
        assert presence.app_gone(hass, board.entries[APP]) is None
        sup.not_ready = False
        sup.apps = [None, {"slug": None}, {"slug": STORE_SLUG, "state": State.STARTED}]
        assert presence.installed_apps(hass) == [{"slug": STORE_SLUG, "state": "started"}]
        sup.apps = None
        assert presence.installed_apps(hass) is None
    run(tmp_path, body, monkeypatch)


def test_installed_apps_2024_shape_not_ready(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch, "2024")

    async def body(hass, board):
        sup.not_ready = True
        assert presence.installed_apps(hass) is None
        sup.not_ready = False
        sup.apps = None
        assert presence.installed_apps(hass) is None
    run(tmp_path, body, monkeypatch)


def test_no_supervisor_no_list(tmp_path, monkeypatch):
    Supervisor(monkeypatch)

    async def body(hass, board):
        assert presence.installed_apps(hass) is None
        assert presence.app_gone(hass, board.entries[APP]) is None
        assert H.panel_data.app_info(hass) is None
    run(tmp_path, body, monkeypatch, hassio_on=False)


# ── Which entries, and which App ──────────────────────────────────────────


def test_a_real_slug_is_gone_when_that_slug_is_not_listed(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)

    async def body(hass, board):
        entry = board.entries[APP]
        sup.install(DEV_SLUG)
        sup.remove(STORE_SLUG)
        # Another SMART Sniffer App does not stand in for this one.
        assert presence.app_gone(hass, entry) is True
    run(tmp_path, body, monkeypatch)


@pytest.mark.parametrize("slug", ["app", None])
def test_fallback_or_no_slug_is_gone_only_when_no_app_is_left(tmp_path, monkeypatch, slug):
    sup = Supervisor(monkeypatch)
    data = {k: v for k, v in APP_SPEC["data"].items() if k != "app_slug"}
    if slug:
        data["app_slug"] = slug
    spec = {**APP_SPEC, "data": data}

    async def body(hass, board):
        entry = board.entries[APP]
        sup.install(DEV_SLUG)  # the dev and the store App
        assert presence.app_gone(hass, entry) is False
        sup.remove(STORE_SLUG)
        assert presence.app_gone(hass, entry) is False  # cannot tell which went
        sup.remove(DEV_SLUG)
        assert presence.app_gone(hass, entry) is True
        sup.install(DEV_SLUG)
        assert presence.app_gone(hass, entry) is False
    run(tmp_path, body, monkeypatch, specs=[spec])


def test_replica_and_field_entries_are_never_asked(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)
    sup.apps = []

    async def body(hass, board):
        assert presence.app_gone(hass, board.entries[NAS]) is None
        replica = _make_entry("01REP0000000000000000000RR", "SMART Sniffer (Replica)",
                              {source.ENTRY_KIND: source.KIND_REPLICA, "app_slug": STORE_SLUG},
                              source="hassio")
        hass.config_entries._entries[replica.entry_id] = replica
        assert presence.app_gone(hass, replica) is None
        mock = _make_entry("01MOCK000000000000000000MM", "SMART Sniffer (old replica)",
                           {"host": "x", "port": 9100, "agent_mock": True, "app_slug": STORE_SLUG},
                           source="hassio")
        assert presence.app_gone(hass, mock) is None
        clock = Clock(monkeypatch)
        for _ in range(6):
            _fail(hass, board.entries[NAS], clock)
        assert not presence.is_flagged(hass, NAS)
        assert sup.reads == 0
    run(tmp_path, body, monkeypatch)


# ── The flag rule ─────────────────────────────────────────────────────────


def test_one_gone_read_is_no_flag(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        sup.remove()
        _fail(hass, board.entries[APP], clock)
        assert not presence.is_flagged(hass, APP) and _issue(hass) is None
    run(tmp_path, body, monkeypatch)


def test_gone_reads_under_twenty_minutes_are_no_flag(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        sup.remove()
        for _ in range(4):  # 0, 5, 10, 15 minutes
            _fail(hass, board.entries[APP], clock)
        clock.advance(-1)  # 19 minutes after the first
        presence.async_check_after_failure(hass, board.entries[APP])
        assert not presence.is_flagged(hass, APP)
    run(tmp_path, body, monkeypatch)


def test_the_same_snapshot_twice_is_no_flag(tmp_path, monkeypatch):
    """Two reads a refresh apart can be one snapshot of the list: never
    enough on their own."""
    sup = Supervisor(monkeypatch)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        sup.remove()
        _fail(hass, board.entries[APP], clock, minutes=15)
        presence.async_check_after_failure(hass, board.entries[APP])
        assert not presence.is_flagged(hass, APP)
    run(tmp_path, body, monkeypatch)


def test_a_failed_refresh_between_reads_is_no_flag(tmp_path, monkeypatch):
    """A Supervisor restart or a failed refresh keeps the old list, which
    still has the App: a present read, which starts the count again."""
    sup = Supervisor(monkeypatch)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        entry = board.entries[APP]
        sup.remove()
        _fail(hass, entry, clock, minutes=10)
        sup.install()  # the old list again
        _fail(hass, entry, clock, minutes=5)
        sup.remove()
        for _ in range(4):
            _fail(hass, entry, clock)
        assert not presence.is_flagged(hass, APP)  # 15 minutes since the reset
        presence.async_check_after_failure(hass, entry)
        assert presence.is_flagged(hass, APP)
    run(tmp_path, body, monkeypatch)


def test_gone_across_twenty_minutes_after_failed_polls_flags(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        signals = _signals(hass)
        entry = board.entries[APP]
        sup.remove()
        for _ in range(4):
            _fail(hass, entry, clock)
        presence.async_check_after_failure(hass, entry)  # 20 minutes
        assert presence.is_flagged(hass, APP)
        await _settle()
        assert APP in signals
        issue = _issue(hass)
        assert issue is not None and issue.is_fixable and not issue.is_persistent
        assert issue.severity == ir.IssueSeverity.WARNING
        assert issue.translation_key == "app_removed"
        assert issue.translation_placeholders == {"machine": "HAOS"}
        assert issue.data == {"entry_id": APP}
        # The panel: removable, the removal its own, no card trash mode.
        machine = (await H.call(hass, H.FakeConnection(hass), "machine", entry_id=APP))["machine"]
        assert machine["host"]["app_gone"] is True and machine["host"]["removable"] is True
        assert machine["ha"]["removal"] == {}
        # A present read clears the flag and the issue.
        sup.install()
        clock.advance(5)
        presence.async_check_after_failure(hass, entry)
        assert not presence.is_flagged(hass, APP) and _issue(hass) is None
        machine = (await H.call(hass, H.FakeConnection(hass), "machine", entry_id=APP))["machine"]
        assert machine["host"]["app_gone"] is False and machine["host"]["removable"] is False
    run(tmp_path, body, monkeypatch)


def test_checks_at_most_once_per_five_minutes(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        entry = board.entries[APP]
        for _ in range(10):  # a failing poll every 30 s
            presence.async_check_after_failure(hass, entry)
            clock.advance(0.5)
        assert sup.reads == 1
        clock.advance(0.1)
        presence.async_check_after_failure(hass, entry)
        assert sup.reads == 2
    run(tmp_path, body, monkeypatch)


# ── Setup retry, polls, unload, disable ───────────────────────────────────


class _Failing:
    """A coordinator whose agent does not answer."""

    def __init__(self, hass, entry, *args, **kwargs):
        self.hass, self.config_entry, self.data = hass, entry, None

    async def async_config_entry_first_refresh(self):
        raise ConfigEntryNotReady("no answer")


def test_setup_retry_asks_at_most_once_per_five_minutes_and_leaves_no_timer(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)
    init = _package_init()
    monkeypatch.setattr(init, "SmartSnifferCoordinator", _Failing)
    monkeypatch.setattr(init, "AgentHealthCoordinator", _Failing)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        entry = board.entries[APP]
        hass.data["smart_sniffer"].pop(APP)
        sup.remove()
        # Home Assistant's backoff: 5, 10, 20, 40, 80, 80... seconds.
        for wait in [5, 10, 20, 40] + [80] * 16:
            with pytest.raises(ConfigEntryNotReady):
                await init.async_setup_entry(hass, entry)
            clock.advance(wait / 60)
        assert sup.reads == 5  # 0, 5:15, 10:35, 15:55, 21:15
        assert presence.is_flagged(hass, APP) and _issue(hass) is not None
        # No timer of its own: only Home Assistant's backoff paces it.
        assert not [h for h in hass.loop._scheduled if "app_presence" in repr(h)]
        # Disabled while in setup retry: no unload is called, the flag and
        # the issue still go.
        object.__setattr__(entry, "disabled_by", ConfigEntryDisabler.USER)
        entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)
        assert not presence.is_flagged(hass, APP) and _issue(hass) is None
    run(tmp_path, body, monkeypatch)


def test_a_successful_poll_and_an_unload_clear(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)
    init = _package_init()

    async def body(hass, board):
        clock = Clock(monkeypatch)
        entry = board.entries[APP]
        coordinator = board.coordinator(APP)
        init._panel_hooks(hass, entry, coordinator, coordinator)
        sup.remove()
        coordinator.last_update_success = False
        for _ in range(5):
            for listener in list(coordinator._listeners):
                listener()
            clock.advance(5)
        assert presence.is_flagged(hass, APP) and _issue(hass) is not None
        # The App back (reinstalled): its first answer clears everything.
        coordinator.last_update_success = True
        for listener in list(coordinator._listeners):
            listener()
        assert not presence.is_flagged(hass, APP) and _issue(hass) is None
        # Flagged again, then unloaded.
        coordinator.last_update_success = False
        for _ in range(5):
            for listener in list(coordinator._listeners):
                listener()
            clock.advance(5)
        assert presence.is_flagged(hass, APP)

        async def unload(entry_, platforms):
            return True
        hass.config_entries.async_unload_platforms = unload
        assert await init.async_unload_entry(hass, entry)
        assert not presence.is_flagged(hass, APP) and _issue(hass) is None
    run(tmp_path, body, monkeypatch)


def test_reinstalled_before_removal_keeps_the_entry_and_its_entities(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)

    async def body(hass, board):
        from homeassistant.helpers import device_registry as dr  # noqa: PLC0415

        clock = Clock(monkeypatch)
        entry = board.entries[APP]
        devices = {d.id for d in dr.async_entries_for_config_entry(dr.async_get(hass), APP)}
        sup.remove()
        for _ in range(5):
            _fail(hass, entry, clock)
        assert presence.is_flagged(hass, APP)
        sup.install()
        _fail(hass, entry, clock)
        assert not presence.is_flagged(hass, APP)
        assert hass.config_entries.async_get_entry(APP) is entry
        assert {d.id for d in dr.async_entries_for_config_entry(dr.async_get(hass), APP)} == devices
    run(tmp_path, body, monkeypatch)


# ── Repairs ───────────────────────────────────────────────────────────────


def _real_remove(hass, monkeypatch):
    """Home Assistant's own async_remove, with this integration's module as
    the component it calls (async_remove_entry)."""
    from homeassistant import loader  # noqa: PLC0415

    package = _package_init()

    async def get_integration(hass_, domain):
        if domain != "smart_sniffer":
            raise loader.IntegrationNotFound(domain)

        async def component():
            return package
        return SimpleNamespace(domain=domain, async_get_component=component,
                               async_get_platform=None, name="SMART Sniffer")

    monkeypatch.setattr(loader, "async_get_integration", get_integration)


async def _flag(hass, board, sup, clock):
    sup.remove()
    for _ in range(5):
        _fail(hass, board.entries[APP], clock)
    assert presence.is_flagged(hass, APP)


def _flow(hass, flow):
    flow.hass = hass
    flow.handler = "smart_sniffer"
    flow.flow_id = "f1"
    flow.context = {"issue_id": presence.issue_id(APP)}
    # A plain attribute up to 2025, read from the context after.
    if not isinstance(getattr(type(flow), "issue_id", None), property):
        flow.issue_id = presence.issue_id(APP)
    return flow


def test_the_fix_flow_asks_then_removes_the_machine(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)
    _real_remove(None, monkeypatch)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        await _flag(hass, board, sup, clock)
        conn = H.FakeConnection(hass)
        await H.call(hass, conn, "subscribe")
        issue = _issue(hass)
        flow = _flow(hass, await repairs.async_create_fix_flow(hass, issue.issue_id, issue.data))
        form = await flow.async_step_init()
        assert form["type"] == "form" and form["step_id"] == "confirm"
        assert form["description_placeholders"] == {"machine": "HAOS"}
        assert hass.config_entries.async_get_entry(APP) is not None
        done = await flow.async_step_confirm({})
        assert done["type"] == "create_entry"
        assert hass.config_entries.async_get_entry(APP) is None
        assert _issue(hass) is None and not presence.is_flagged(hass, APP)
        for _ in range(100):
            await asyncio.sleep(0.02)
            if any(e["type"] == "machine_removed" for e in conn.events):
                break
        assert {"type": "machine_removed", "entry_id": APP} in conn.events
        # No ghost: nothing pushed the machine after it went.
        at = conn.events.index({"type": "machine_removed", "entry_id": APP})
        assert not [e for e in conn.events[at:] if e["type"] == "machine"
                    and e["machine"]["host"]["id"] == APP]
        assert APP not in {m["host"]["id"] for m in (await H.call(hass, conn, "cards"))["machines"]}
    run(tmp_path, body, monkeypatch)


def test_the_fix_on_a_machine_already_removed_aborts(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)
    _real_remove(None, monkeypatch)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        await _flag(hass, board, sup, clock)
        issue = _issue(hass)
        flow = _flow(hass, await repairs.async_create_fix_flow(hass, issue.issue_id, issue.data))
        await flow.async_step_init()
        await hass.config_entries.async_remove(APP)
        result = await flow.async_step_confirm({})
        assert result["type"] == "abort" and result["reason"] == "already_removed"
    run(tmp_path, body, monkeypatch)


def test_removal_from_the_panel_deletes_the_issue(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)
    _real_remove(None, monkeypatch)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        conn = H.FakeConnection(hass)
        # Not flagged: refused, for the App's machine and any other.
        for entry_id in (APP, NAS):
            with pytest.raises(H.WsError) as err:
                await H.call(hass, conn, "machine/remove", entry_id=entry_id)
            assert err.value.code == "cannot_remove"
        await _flag(hass, board, sup, clock)
        with pytest.raises(H.WsError) as err:
            await H.call(hass, H.FakeConnection(hass, admin=False), "machine/remove", entry_id=APP)
        assert err.value.code == "unauthorized"
        assert await H.call(hass, conn, "machine/remove", entry_id=APP) == {"removed": APP}
        assert hass.config_entries.async_get_entry(APP) is None
        assert _issue(hass) is None
        # card/remove still never removes an App machine's card.
        assert hass.config_entries.async_get_entry(NAS) is not None
    run(tmp_path, body, monkeypatch)


def test_an_ignored_issue_stays_ignored_when_created_again(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)

    async def body(hass, board):
        clock = Clock(monkeypatch)
        await _flag(hass, board, sup, clock)
        ir.async_ignore_issue(hass, "smart_sniffer", presence.issue_id(APP), True)
        assert _issue(hass).dismissed_version is not None
        # Raised again while it is still there (a reload worked it out again).
        presence._watches(hass).pop(APP)
        for _ in range(5):
            _fail(hass, board.entries[APP], clock)
        assert presence.is_flagged(hass, APP)
        assert _issue(hass).dismissed_version is not None
    run(tmp_path, body, monkeypatch)


def test_the_strings_have_a_title_and_a_fix_flow_only():
    import json  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    root = Path(presence.__file__).parent
    for name in ("strings.json", "translations/en.json", "translations/fr.json"):
        issue = json.loads((root / name).read_text(encoding="utf-8"))["issues"]["app_removed"]
        assert set(issue) == {"title", "fix_flow"}, name
        assert "{machine}" in issue["title"]
        assert "{machine}" in issue["fix_flow"]["step"]["confirm"]["description"]
        assert "already_removed" in issue["fix_flow"]["abort"]
    english = json.loads((root / "strings.json").read_text())["issues"]["app_removed"]
    assert english["fix_flow"]["step"]["confirm"]["description"] == (
        "The SMART Sniffer App was removed. {machine} is no longer updating. "
        "Remove it from SMART Sniffer.")


# ── A loaded entry whose polls keep failing (v1.3 fix round) ─────────────
#
# Home Assistant's DataUpdateCoordinator tells its listeners only of the
# first failure of a run of failures (update_coordinator.py, 2024.4 to
# 2026.12: "if not self.last_update_success and not previous_update_success:
# return"). These tests drive a real coordinator through the integration's
# own hook and call no listener themselves; the check must go on by itself.


class _Coordinator:
    """A real DataUpdateCoordinator whose agent answers until told not to."""

    def __new__(cls, hass, entry):
        import inspect  # noqa: PLC0415
        import logging  # noqa: PLC0415

        from homeassistant.helpers.update_coordinator import (  # noqa: PLC0415
            DataUpdateCoordinator,
            UpdateFailed,
        )

        state = {"up": True, "polls": 0}

        async def update():
            state["polls"] += 1
            if not state["up"]:
                raise UpdateFailed("no answer")
            return {"_filesystems": [], "_pools": []}

        kwargs = {"name": "test agent", "update_interval": None, "update_method": update}
        if "config_entry" in inspect.signature(DataUpdateCoordinator.__init__).parameters:
            kwargs["config_entry"] = entry
        coordinator = DataUpdateCoordinator(hass, logging.getLogger("test"), **kwargs)
        coordinator.state = state
        return coordinator


def _timers(hass):
    """The removed App checks waiting to run (each a pending loop timer)."""
    return [w for w in (hass.data.get(presence.PRESENCE) or {}).values() if w.timer is not None]


def _fast(monkeypatch):
    monkeypatch.setattr(presence, "CHECK_EVERY", 0.05)
    monkeypatch.setattr(presence, "APP_GONE_AFTER", 0.3)


async def _until(predicate, seconds=3.0):
    for _ in range(int(seconds / 0.02)):
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


def _loaded_app_entry(hass, board):
    entry = board.entries[APP]
    entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    return entry


def test_failing_polls_of_a_loaded_entry_flag_with_no_further_listener_call(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)
    _fast(monkeypatch)
    init = _package_init()

    async def body(hass, board):
        entry = _loaded_app_entry(hass, board)
        coordinator = _Coordinator(hass, entry)
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        init._panel_hooks(hass, entry, coordinator, coordinator)
        sup.remove()  # the App is uninstalled
        coordinator.state["up"] = False
        for _ in range(4):  # a run of real failed polls
            await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert await _until(lambda: presence.is_flagged(hass, APP), seconds=5)
        issue = _issue(hass)
        assert issue is not None and issue.data == {"entry_id": APP}
        assert sup.reads >= 3  # checked again and again, by itself
        # It keeps checking while flagged: the App listed again clears it
        # and the checks stop.
        sup.install()
        assert await _until(lambda: not presence.is_flagged(hass, APP))
        assert _issue(hass) is None
        await asyncio.sleep(0.2)
        assert _timers(hass) == []
    run(tmp_path, body, monkeypatch)


def test_a_poll_that_answers_after_failures_stops_the_checks_and_clears(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)
    _fast(monkeypatch)
    init = _package_init()

    async def body(hass, board):
        entry = _loaded_app_entry(hass, board)
        coordinator = _Coordinator(hass, entry)
        await coordinator.async_refresh()
        init._panel_hooks(hass, entry, coordinator, coordinator)
        sup.remove()
        coordinator.state["up"] = False
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        assert await _until(lambda: presence.is_flagged(hass, APP), seconds=5)
        assert _timers(hass)
        # The App reinstalled and its agent answers again.
        sup.install()
        coordinator.state["up"] = True
        await coordinator.async_refresh()
        assert not presence.is_flagged(hass, APP) and _issue(hass) is None
        assert _timers(hass) == []
        reads = sup.reads
        await asyncio.sleep(0.3)
        assert sup.reads == reads  # no check after the answer
    run(tmp_path, body, monkeypatch)


def test_unload_and_removal_stop_the_checks(tmp_path, monkeypatch):
    sup = Supervisor(monkeypatch)
    _fast(monkeypatch)
    monkeypatch.setattr(presence, "CHECK_EVERY", 60)  # one check, then a pending timer
    init = _package_init()

    async def body(hass, board):
        entry = _loaded_app_entry(hass, board)
        coordinator = _Coordinator(hass, entry)
        await coordinator.async_refresh()
        init._panel_hooks(hass, entry, coordinator, coordinator)
        sup.remove()
        coordinator.state["up"] = False
        await coordinator.async_refresh()
        assert len(_timers(hass)) == 1

        async def unload(entry_, platforms):
            return True
        hass.config_entries.async_unload_platforms = unload
        assert await init.async_unload_entry(hass, entry)
        assert _timers(hass) == []
        # Polling again (a reload): an answer, then failures; then the
        # entry is removed.
        coordinator.state["up"] = True
        await coordinator.async_refresh()
        coordinator.state["up"] = False
        await coordinator.async_refresh()
        assert len(_timers(hass)) == 1
        presence.async_forget(hass, APP)
        assert _timers(hass) == []
    run(tmp_path, body, monkeypatch)


def test_a_non_app_entry_never_gets_a_timer(tmp_path, monkeypatch):
    Supervisor(monkeypatch)
    _fast(monkeypatch)
    init = _package_init()

    async def body(hass, board):
        entry = board.entries[NAS]
        entry._async_set_state(hass, ConfigEntryState.LOADED, None)
        coordinator = _Coordinator(hass, entry)
        await coordinator.async_refresh()
        init._panel_hooks(hass, entry, coordinator, coordinator)
        coordinator.state["up"] = False
        await coordinator.async_refresh()
        assert _timers(hass) == []
        assert not presence.is_flagged(hass, NAS)
    run(tmp_path, body, monkeypatch)
