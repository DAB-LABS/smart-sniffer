"""The 24 h Attention hold (v1.4.0) through the real coordinator, under real
Home Assistant: an NVMe temperature warning that comes and goes (#78), sustained
heat, and a Crucial MX500 whose 197 flips (#82). The record lives in the
devstat Store, so a restart or an entry reload inside the window keeps the
drive at Maybe. Skipped without Home Assistant.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")

from homeassistant import config_entries  # noqa: E402
from homeassistant.helpers import issue_registry as ir  # noqa: E402

from tests.test_device_names_under_registry import _make_entry, _new_hass  # noqa: E402

coordinator_mod = importlib.import_module("custom_components.smart_sniffer.coordinator")
binary = importlib.import_module("custom_components.smart_sniffer.binary_sensor")
attention = importlib.import_module("custom_components.smart_sniffer.attention")

V140 = Path(__file__).resolve().parents[0] / "fixtures" / "v140"
T0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def _smart(name: str) -> dict:
    return json.loads((V140 / f"{name}.json").read_text())


class _Agent:
    """One drive, whose smart_data the test changes between polls."""

    def __init__(self, smart: dict):
        self.smart = smart

    def get(self, url, headers=None, timeout=None):
        agent = self

        class _Resp:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def raise_for_status(self):
                return None

            async def json(self):
                if url.endswith("/api/health"):
                    return {"version": "1.0.0", "hostname": "fixturehost"}
                if url.endswith("/api/drives"):
                    return [{"id": "d1", "model": "fixture", "device_path": "/dev/fixture"}]
                return {"id": "d1", "model": agent.smart.get("model_name"),
                        "serial": agent.smart.get("serial_number"), "device_path": "/dev/fixture",
                        "smart_data": copy.deepcopy(agent.smart)}

        return _Resp()


class _Store:
    """Records what the coordinator saves; the next coordinator loads it."""

    def __init__(self):
        self.saved = None

    def async_delay_save(self, func, delay):
        self.saved = json.loads(json.dumps(func()))  # as the Store writes it: JSON


class _Box:
    def __init__(self, hass, entry, agent, store, notes):
        self.hass, self.entry, self.agent, self.store, self.notes = hass, entry, agent, store, notes
        self.now = T0
        self.coord = None
        self.start()

    def start(self):
        """A new coordinator, as a restart or an entry reload makes one: its
        Store payload is what the last one saved."""
        self.coord = coordinator_mod.SmartSnifferCoordinator(
            self.hass, self.entry, self.store, self.store.saved)
        self.coord._utcnow = lambda: self.now

    async def poll(self, after=MINUTE):
        self.now += after
        await self.coord.async_refresh()
        assert self.coord.last_update_success
        drive = self.coord.data["d1"]
        return attention.evaluate_attention(drive)[0], binary._evaluate_health(drive)


def _run(tmp_path, monkeypatch, smart, body):
    notes = []
    monkeypatch.setattr(coordinator_mod, "pn_create", lambda hass, **kw: notes.append(("create", kw)))
    monkeypatch.setattr(coordinator_mod, "pn_dismiss", lambda hass, nid: notes.append(("dismiss", nid)))
    agent = _Agent(smart)
    monkeypatch.setattr(coordinator_mod, "async_get_clientsession", lambda hass: agent)

    async def main():
        hass = await _new_hass(tmp_path)
        try:
            await ir.async_load(hass)
            entry = _make_entry("E1", "SMART Sniffer (fixturehost)",
                                {"host": "10.0.0.7", "port": 9099, "scan_interval": 60})
            hass.config_entries._entries["E1"] = entry
            config_entries.current_entry.set(entry)
            await body(_Box(hass, entry, agent, _Store(), notes))
        finally:
            await hass.async_stop(force=True)
    asyncio.run(main())


def _created(notes):
    return [n for n in notes if n[0] == "create"]


def _cw(box, value, comp=None):
    log = box.agent.smart["nvme_smart_health_information_log"]
    log["critical_warning"] = value
    box.agent.smart["smart_status"]["passed"] = value == 0
    if comp is not None:
        log["critical_comp_time"] = comp


def test_a_temperature_warning_that_comes_and_goes_notifies_once(tmp_path, monkeypatch):
    async def body(box):
        _cw(box, 0)
        assert await box.poll() == ("NO", True)  # the first poll: a baseline
        results = []
        for value in (0x02, 0, 0, 0x02, 0):
            _cw(box, value)
            results.append(await box.poll())
        assert results == [("MAYBE", True)] * 5  # Health never flips for 0x02 alone
        assert len(_created(box.notes)) == 1
        assert not [n for n in box.notes if n[0] == "dismiss"]
        message = _created(box.notes)[0][1]["message"]
        assert "temperature out of range" in message and "check cooling" in message and "FAILED" not in message
        # 24 h after the last warning (one poll ago): No, and the
        # notification goes.
        assert await box.poll(timedelta(hours=24) - 2 * MINUTE) == ("MAYBE", True)
        assert await box.poll(MINUTE) == ("NO", True)
        assert box.notes[-1] == ("dismiss", "smart_sniffer_attention_d1")
        assert len(_created(box.notes)) == 1
    _run(tmp_path, monkeypatch, _smart("nvme_samsung980_temp"), body)


def test_a_restart_and_a_reload_keep_the_hold(tmp_path, monkeypatch):
    async def body(box):
        _cw(box, 0)
        await box.poll()
        _cw(box, 0x02)
        assert (await box.poll())[0] == "MAYBE"
        assert box.store.saved["hold"]["d1"]["temp_seen"]
        _cw(box, 0)
        box.start()  # Home Assistant restarted
        assert await box.poll(timedelta(hours=3)) == ("MAYBE", True)
        box.start()  # the entry reloaded (an option changed)
        assert await box.poll(timedelta(hours=3)) == ("MAYBE", True)
        assert box.coord.data["d1"][attention.HOLD_KEY]["nvme_temperature"] is True
        # The first poll after a restart is a baseline: no second notification.
        assert len(_created(box.notes)) == 1
        assert await box.poll(timedelta(hours=18)) == ("NO", True)
    _run(tmp_path, monkeypatch, _smart("nvme_samsung980_temp"), body)


def test_time_past_the_critical_limit_makes_it_a_yes(tmp_path, monkeypatch):
    async def body(box):
        _cw(box, 0, comp=0)
        await box.poll()
        _cw(box, 0x02, comp=0)
        assert (await box.poll())[0] == "MAYBE"
        _cw(box, 0x02, comp=5)
        state, health = await box.poll()
        assert (state, health) == ("YES", True)
        reasons = attention.evaluate_attention(box.coord.data["d1"])[2]
        assert reasons == [attention.NVME_TEMP_CRITICAL]
        _cw(box, 0, comp=5)
        assert (await box.poll(timedelta(hours=23)))[0] == "YES"  # held
        assert (await box.poll(timedelta(hours=1)))[0] == "NO"
    _run(tmp_path, monkeypatch, _smart("nvme_samsung980_temp"), body)


def _ecc(box, value):
    for attr in box.agent.smart["ata_smart_attributes"]["table"]:
        if attr["id"] == 197:
            attr["raw"] = {"value": value, "string": str(value)}


def test_a_flipping_mx500_notifies_once_and_health_stays_ok(tmp_path, monkeypatch):
    async def body(box):
        _ecc(box, 0)
        assert await box.poll() == ("NO", True)
        results = []
        for value in (1, 0, 1, 0):
            _ecc(box, value)
            results.append(await box.poll())
        assert results == [("MAYBE", True)] * 4
        assert len(_created(box.notes)) == 1
        assert "Current Pending ECC Count: 1 (expected 0; held 24 h)" in _created(box.notes)[0][1]["message"]
        reasons = attention.evaluate_attention(box.coord.data["d1"])[2]
        assert reasons == ["Current Pending ECC Count: 1 (expected 0; held 24 h)"]
    _run(tmp_path, monkeypatch, _smart("ata_crucial_mx500_flip"), body)


def test_a_removed_drive_forgets_its_hold(tmp_path, monkeypatch):
    async def body(box):
        _cw(box, 0)
        await box.poll()
        _cw(box, 0x02)
        await box.poll()
        assert "d1" in box.coord._devstat["hold"]
        box.coord.forget_device("d1", None)
        assert "d1" not in box.coord._devstat["hold"]
        assert "d1" not in box.store.saved["hold"]
    _run(tmp_path, monkeypatch, _smart("nvme_samsung980_temp"), body)


# ── v1.4.0 fix round: a hold that starts is written at once ─────────────────
# The devstat Store waits STORE_SAVE_DELAY (10 minutes) before a routine
# write and writes what is pending only on a clean stop. A hold that starts,
# escalates or ends is written within a second, so a hard stop (power loss, a
# killed container) keeps it. Here with Home Assistant's own Store on disk.


class _RealBox(_Box):
    """A box whose coordinator uses Home Assistant's Store in tmp_path."""

    def start(self, stored=None):
        self.coord = coordinator_mod.SmartSnifferCoordinator(
            self.hass, self.entry, self.store, stored)
        self.coord._utcnow = lambda: self.now


def _run_real(tmp_path, monkeypatch, smart, body):
    from homeassistant.helpers.storage import Store

    from custom_components.smart_sniffer.const import STORE_VERSION

    notes = []
    monkeypatch.setattr(coordinator_mod, "pn_create", lambda hass, **kw: notes.append(("create", kw)))
    monkeypatch.setattr(coordinator_mod, "pn_dismiss", lambda hass, nid: notes.append(("dismiss", nid)))
    agent = _Agent(smart)
    monkeypatch.setattr(coordinator_mod, "async_get_clientsession", lambda hass: agent)

    async def main():
        hass = await _new_hass(tmp_path)
        try:
            await ir.async_load(hass)
            entry = _make_entry("E1", "SMART Sniffer (fixturehost)",
                                {"host": "10.0.0.7", "port": 9099, "scan_interval": 60})
            hass.config_entries._entries["E1"] = entry
            config_entries.current_entry.set(entry)
            store = Store(hass, STORE_VERSION, "smart_sniffer.devstat.E1")
            await body(_RealBox(hass, entry, agent, store, notes), tmp_path / ".storage" / "smart_sniffer.devstat.E1")
        finally:
            await hass.async_stop(force=True)
    asyncio.run(main())


async def _settle(box, seconds=1.5):
    """Past the prompt write's one second; far short of the long delay."""
    await asyncio.sleep(seconds)
    await box.hass.async_block_till_done()


def _on_disk(path):
    return json.loads(path.read_text())["data"] if path.exists() else None


def test_a_hold_that_starts_is_on_disk_before_any_flush(tmp_path, monkeypatch):
    async def body(box, path):
        _cw(box, 0, comp=0)
        await box.poll()
        await _settle(box)
        assert _on_disk(path) is None  # a baseline is routine: it waits
        _cw(box, 0x02)
        assert (await box.poll())[0] == "MAYBE"
        await _settle(box)
        first = _on_disk(path)["hold"]["d1"]["temp_seen"]
        assert first == box.now.isoformat()
        # The warning seen again only moves its time: that waits.
        await box.poll()
        await _settle(box)
        assert _on_disk(path)["hold"]["d1"]["temp_seen"] == first
        # Home Assistant killed now, with no final write: the next start
        # reads the file and the drive stays at Maybe.
        _cw(box, 0)
        box.start(_on_disk(path))
        assert await box.poll(timedelta(hours=1)) == ("MAYBE", True)
    _run_real(tmp_path, monkeypatch, _smart("nvme_samsung980_temp"), body)


def test_an_escalation_is_written_at_once(tmp_path, monkeypatch):
    async def body(box, path):
        _cw(box, 0x02, comp=0)
        await box.poll()
        await _settle(box)
        assert "crit_seen" not in _on_disk(path)["hold"]["d1"]
        _cw(box, 0x02, comp=4)
        assert (await box.poll())[0] == "YES"
        await _settle(box)
        assert _on_disk(path)["hold"]["d1"]["crit_seen"] == box.now.isoformat()
    _run_real(tmp_path, monkeypatch, _smart("nvme_samsung980_temp"), body)


def test_the_ecc_peak_rising_is_written_at_once(tmp_path, monkeypatch):
    async def body(box, path):
        _ecc(box, 1)
        await box.poll()
        await _settle(box)
        assert _on_disk(path)["hold"]["d1"]["ecc_peak"] == 1
        _ecc(box, 3)
        await box.poll()
        await _settle(box)
        assert _on_disk(path)["hold"]["d1"]["ecc_peak"] == 3
    _run_real(tmp_path, monkeypatch, _smart("ata_crucial_mx500_flip"), body)


def test_a_routine_save_does_not_put_off_a_prompt_one(tmp_path, monkeypatch):
    delays = []

    class _Recorder(_Store):
        def async_delay_save(self, func, delay):
            delays.append(delay)
            super().async_delay_save(func, delay)

    async def body(box):
        box.store = _Recorder()
        box.coord._store = box.store
        box.coord._save_devstat(delay=1)
        box.coord._save_devstat()
        assert delays[0] == 1 and delays[1] <= 1
        await asyncio.sleep(1.1)
        box.coord._save_devstat()
        assert delays[2] == coordinator_mod.STORE_SAVE_DELAY
    _run(tmp_path, monkeypatch, _smart("nvme_samsung980_temp"), body)
