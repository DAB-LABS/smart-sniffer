"""The platforms and coordinator under real Home Assistant, when installed.

CI's Python job has no Home Assistant, so this module skips there; the plain
tests cover the decisions (entity_plan, devstat, attention). Run it in a venv
with the declared floor (homeassistant==2024.4.0) to check the entities
themselves: the v0.7.0 golden rebuilt by the v0.8.0 platforms, the Data
Written and Data Read sensors, the listener, and the D11 announcement.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from datetime import datetime
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")

from tests.devstat_payloads import HGST_WRITES, agent_drive  # noqa: E402
from tests.golden_payloads import (  # noqa: E402
    ENTRY_ID,
    GOLDEN,
    REGISTERED_POOLS,
    V100_ADDED_SUFFIX,
    V120_ADDED_SUFFIX,
    golden_payload,
    v100_golden,
)

DOMAIN = "smart_sniffer"
sensor = importlib.import_module("custom_components.smart_sniffer.sensor")
binary = importlib.import_module("custom_components.smart_sniffer.binary_sensor")
coordinator_mod = importlib.import_module("custom_components.smart_sniffer.coordinator")
devstat = importlib.import_module("custom_components.smart_sniffer.devstat")
smart_presence = importlib.import_module("custom_components.smart_sniffer.smart_presence")
host_name = importlib.import_module("custom_components.smart_sniffer.host_name")


class _Entry:
    def __init__(self, force=False):
        self.entry_id = ENTRY_ID
        self.data = {"host": "10.0.0.5", "port": 9099, "scan_interval": 60, "force_update": force}
        self.title = "SMART Sniffer (fixturehost)"
        self.source = "user"
        self.options = {}
        self.unload = []

    def async_on_unload(self, func):
        self.unload.append(func)


class _Hass:
    def __init__(self):
        self.data = {}


class _Coord:
    def __init__(self, hass, entry, data):
        self.hass = hass
        self.config_entry = entry
        self.data = data
        self.last_update_success = True
        self._hostname = "fixturehost"
        self.host = "10.0.0.5"
        self.created = {}
        self.drive_classes = {}
        self.smart_presence = smart_presence.SmartPresence()
        self.listeners = []

    @property
    def display_host(self):
        return host_name.entry_host(self.config_entry.data, self.config_entry.title)

    def registered_pool_names(self):
        return list(REGISTERED_POOLS)

    def async_add_listener(self, func, *args):
        self.listeners.append(func)
        return lambda: None


def _jsonable(v):
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_jsonable(x) for x in v]
    if hasattr(v, "value") and not isinstance(v, (int, float, str)):
        return v.value
    return v


def _describe(e, platform):
    desc = getattr(e, "entity_description", None)
    rec = {
        "platform": platform,
        "unique_id": e.unique_id,
        "class": type(e).__name__,
        "name": (desc.name if desc is not None and isinstance(desc.name, str)
                 else getattr(e, "_attr_name", None)),
        "translation_key": e.translation_key,
        "device_class": _jsonable(e.device_class),
        "entity_category": _jsonable(e.entity_category),
        "enabled_default": e.entity_registry_enabled_default,
        "force_update": e.force_update,
        "device_identifiers": sorted(list(x) for x in (e.device_info or {}).get("identifiers", [])),
    }
    if platform == "sensor":
        rec["state_class"] = _jsonable(e.state_class)
        rec["unit"] = e.native_unit_of_measurement
        rec["value"] = _jsonable(e.native_value)
    else:
        rec["value"] = e.is_on
    rec["attributes"] = _jsonable(e.extra_state_attributes)
    rec["icon"] = e.icon
    rec["available"] = e.available
    return rec


def _setup(data, force=False):
    hass, entry = _Hass(), _Entry(force)
    coord = _Coord(hass, entry, data)
    health = _Coord(hass, entry, {"connected": True, "version": "0.7.0", "os": "linux",
                                  "uptime_seconds": 100,
                                  "last_seen": "2026-10-01T12:00:00+00:00"})
    hass.data[DOMAIN] = {entry.entry_id: {"coordinator": coord, "health_coordinator": health,
                                          "agent_device_id": "agentdevice0001"}}
    added = {"sensor": [], "binary_sensor": []}

    async def run():
        for platform, mod in (("sensor", sensor), ("binary_sensor", binary)):
            await mod.async_setup_entry(
                hass, entry,
                lambda ents, update_before_add=False, p=platform: added[p].extend(ents),
            )

    asyncio.run(run())
    return coord, added


# v0.8.3 (GH #64): a drive reporting one attribute name at two ids now names
# those diagnostic entities with the id. Names only; unique_ids are as v0.7.0.
V083_RENAMED = {
    "fx-ata-sandforce-force-gt_smart_attr_171": "Program Fail Count (ID 171)",
    "fx-ata-sandforce-force-gt_smart_attr_172": "Erase Fail Count (ID 172)",
    "fx-ata-sandforce-force-gt_smart_attr_181": "Program Fail Count (ID 181)",
    "fx-ata-sandforce-force-gt_smart_attr_182": "Erase Fail Count (ID 182)",
    "fx-ata-sandforce-force-gt_smart_attr_233": "SandForce Internal (ID 233)",
    "fx-ata-sandforce-force-gt_smart_attr_234": "SandForce Internal (ID 234)",
    "fx-ata-skhynix_smart_attr_175": "Program Fail Count (ID 175)",
    "fx-ata-skhynix_smart_attr_181": "Program Fail Count (ID 181)",
}


@pytest.mark.parametrize("force", [False, True])
def test_the_v070_golden_rebuilt(force):
    with (GOLDEN / "v070-entities.json").open(encoding="utf-8") as handle:
        golden = json.load(handle)["force_update_on" if force else "force_update_off"]
    renamed = 0
    for row in golden:
        new_name = V083_RENAMED.get(row["unique_id"].removeprefix(f"{ENTRY_ID}_"))
        if new_name is not None:
            row["name"] = new_name
            renamed += 1
    assert renamed == len(V083_RENAMED)
    # v1.0: the Health sensor's in_standby and data_as_of are gone (the
    # standby drive's Health row had them).
    # v1.0 (J16): and the standby drive's SMART sensors lost them too.
    golden, removed = v100_golden(golden)
    assert removed["SmartSnifferHealthSensor"] == 1
    assert removed["SmartSnifferSensor"] >= 5
    assert removed["reasons"] >= 10  # J3: the healthy drives and pools
    assert removed["gib_added"] == 6  # J4: two filesystems, three sizes each
    data = golden_payload()
    _, added = _setup(data, force)
    rows = [_describe(e, "sensor") for e in added["sensor"]] + [
        _describe(e, "binary_sensor") for e in added["binary_sensor"]
    ]
    # v1.0 (#71): the Unsafe Shutdowns sensors are new; checked on their own.
    new = [r for r in rows if r["unique_id"].endswith(V100_ADDED_SUFFIX)]
    assert len(new) >= 3
    for row in new:
        drive = data[row["device_identifiers"][0][1]]
        log = drive["smart_data"]["nvme_smart_health_information_log"]
        assert row["class"] == "SmartSnifferSensor" and row["name"] == "Unsafe Shutdowns"
        assert row["entity_category"] == "diagnostic" and row["enabled_default"] is True
        assert row["state_class"] == "total_increasing" and row["unit"] is None
        assert row["value"] == log["unsafe_shutdowns"] and row["icon"] == "mdi:power-plug-off-outline"
        assert row["force_update"] is force
    # v1.2: the Free space sensors are new too (test_filesystem_free_space).
    free = [r for r in rows if r["unique_id"].endswith(V120_ADDED_SUFFIX)]
    assert len(free) == len(data["_filesystems"])
    assert all(r["class"] == "SmartSnifferFilesystemFreeSensor" and r["force_update"] is force
               for r in free)
    assert [r for r in rows if r not in new and r not in free] == golden


def _devstat_drive(name, **kwargs):
    drive = agent_drive(name, **kwargs)
    drive[devstat.DEVSTAT_KEY], _ = devstat.merge_devstat(drive, None)
    return drive


def test_data_written_and_read_entities():
    drive = _devstat_drive("ata_devstat_hgst")
    _, added = _setup({drive["id"]: drive})
    by_key = {e.entity_description.key: e for e in added["sensor"] if hasattr(e, "entity_description")}
    written, read = by_key["data_written"], by_key["data_read"]
    assert written.unique_id == f"{ENTRY_ID}_{drive['id']}_data_written"
    assert written.translation_key == "data_written"
    assert written.device_class == "data_size" and written.state_class == "total"
    assert written.native_unit_of_measurement == "B"
    assert written.entity_description.suggested_unit_of_measurement == "TB"
    assert written.entity_description.suggested_display_precision == 2
    assert written.entity_registry_enabled_default is True
    assert written.entity_category is None
    assert written.last_reset is None
    assert written.native_value == HGST_WRITES
    assert written.extra_state_attributes == {"source": "ata_device_statistics"}
    assert read.entity_registry_enabled_default is False
    assert read.entity_category == "diagnostic"
    temp = by_key["temperature"]
    assert temp.extra_state_attributes == {
        "lifetime_max": 46, "lifetime_min": 17, "time_over_limit_minutes": 0,
    }


def test_the_listener_adds_new_entities_once():
    data = golden_payload()
    coord, added = _setup(data)
    before = len(added["sensor"]), len(added["binary_sensor"])
    data["_pools"].append({"name": "newpool", "state": "ONLINE"})
    upgraded = _devstat_drive("ata_devstat_wdc_unc")
    data[upgraded["id"]] = upgraded
    for listener in coord.listeners:
        listener()
    for listener in coord.listeners:
        listener()
    new_sensors = [e.unique_id for e in added["sensor"][before[0]:]]
    new_binary = [e.unique_id for e in added["binary_sensor"][before[1]:]]
    assert new_sensors == [
        f"{ENTRY_ID}_fx-ata-devstat-wdc-unc_data_written",
        f"{ENTRY_ID}_fx-ata-devstat-wdc-unc_data_read",
        f"{ENTRY_ID}_zpool_newpool_pool_state",
        f"{ENTRY_ID}_zpool_newpool_pool_read_errors",
        f"{ENTRY_ID}_zpool_newpool_pool_write_errors",
        f"{ENTRY_ID}_zpool_newpool_pool_checksum_errors",
        f"{ENTRY_ID}_zpool_newpool_pool_last_scrub",
    ]
    assert new_binary == [
        f"{ENTRY_ID}_zpool_newpool_pool_data_errors",
        f"{ENTRY_ID}_zpool_newpool_pool_problem",
    ]


def _device_names(added, prefix):
    return {e.device_info["name"] for e in added["sensor"] + added["binary_sensor"]
            if e.unique_id.startswith(prefix)}


def test_pool_devices_are_named_for_their_host():
    """Two hosts with an rpool must not collide (GH #50): the pool device
    starts with the host the way every device does (v0.8.4). The fixture
    entry has no stored host name (an agent before v0.8.3), so the host is
    the address it was added with; the title's text is not used."""
    names = _device_names(_setup(golden_payload())[1], f"{ENTRY_ID}_zpool_")
    assert names and all(name.startswith("10.0.0.5 ZFS pool ") for name in names), names
    assert "10.0.0.5 ZFS pool oldpool" in names


def test_pool_devices_use_the_stored_host_name(monkeypatch):
    monkeypatch.setattr(_Entry, "__init__", _entry_with({"agent_hostname": "fixturehost"}))
    names = _device_names(_setup(golden_payload())[1], f"{ENTRY_ID}_zpool_")
    assert "fixturehost ZFS pool oldpool" in names
    assert all(name.startswith("fixturehost ZFS pool ") for name in names), names


def _entry_with(extra, title=None):
    """An _Entry.__init__ that adds ``extra`` to the entry data (and sets the
    title), for monkeypatching."""
    original = _Entry.__init__

    def init(self, force=False):
        original(self, force)
        self.data = {**self.data, **extra}
        if title is not None:
            self.title = title
    return init


def _all_device_names(added):
    names = {}
    for e in added["sensor"] + added["binary_sensor"]:
        ident = sorted(e.device_info["identifiers"])[0][1]
        names.setdefault(ident, set()).add(e.device_info["name"])
    assert all(len(v) == 1 for v in names.values()), names
    return {k: v.pop() for k, v in names.items()}


DRIVE = "fx-ata-devstat-hgst"


def _drive_and_fs():
    drive = _devstat_drive("ata_devstat_hgst")
    assert drive["id"] == DRIVE
    data = golden_payload()
    data[DRIVE] = drive
    return data, f"{drive['model']} ({drive['serial']})"


def test_device_names_with_the_agents_host_name(monkeypatch):
    """The first DNS label, in the case the agent reports it."""
    monkeypatch.setattr(_Entry, "__init__", _entry_with({"agent_hostname": "NAS1.lan"}))
    data, label = _drive_and_fs()
    names = _all_device_names(_setup(data)[1])
    assert names[DRIVE] == f"NAS1 {label}"
    assert names[f"{ENTRY_ID}_filesystems"] == "NAS1 Disk Usage"
    assert names[f"{ENTRY_ID}_zpool_tank"] == "NAS1 ZFS pool tank"
    assert names[f"{ENTRY_ID}_agent"] == "SMART Sniffer (NAS1)"


def test_device_names_fall_back_to_the_address(monkeypatch):
    """An agent before v0.8.3 reports no host name: the configured address,
    without a port, stands in."""
    monkeypatch.setattr(_Entry, "__init__", _entry_with({}, "SMART Sniffer (10.0.0.5:9099)"))
    data, label = _drive_and_fs()
    names = _all_device_names(_setup(data)[1])
    assert names[DRIVE] == f"10.0.0.5 {label}"
    assert names[f"{ENTRY_ID}_filesystems"] == "10.0.0.5 Disk Usage"
    assert names[f"{ENTRY_ID}_agent"] == "SMART Sniffer (10.0.0.5)"


def test_a_custom_entry_title_stays_the_agent_name(monkeypatch):
    monkeypatch.setattr(_Entry, "__init__", _entry_with({"agent_hostname": "nas1"}, "Basement NAS"))
    data, label = _drive_and_fs()
    names = _all_device_names(_setup(data)[1])
    assert names[f"{ENTRY_ID}_agent"] == "Basement NAS"
    assert names[DRIVE] == f"nas1 {label}"


def test_app_entries_are_named_haos_and_replica(monkeypatch):
    app = {"host": "0449a086-smart-sniffer-agent", "agent_hostname": "0449a086-smart-sniffer-agent"}
    for mock, label in ((False, "HAOS"), (True, "Replica")):
        monkeypatch.setattr(_Entry, "__init__", _entry_with({**app, "agent_mock": mock}))
        names = _all_device_names(_setup(golden_payload())[1])
        assert names[f"{ENTRY_ID}_agent"] == f"SMART Sniffer ({label})"
        assert names[f"{ENTRY_ID}_filesystems"] == f"{label} Disk Usage"


def test_the_builders_need_no_domain_data():
    """The device info builders read the entry, not hass.data[DOMAIN]."""
    naming = importlib.import_module("custom_components.smart_sniffer.device_naming")
    hass, entry = _Hass(), _Entry()
    entry.data = {**entry.data, "agent_hostname": "nas1"}
    coord = _Coord(hass, entry, {})
    assert hass.data == {}
    info = naming.drive_device_info(coord, "d1", {"model": "M", "serial": "S1"}, "Maker")
    assert info["name"] == "nas1 M (S1)" and info["identifiers"] == {(DOMAIN, "d1")}
    assert info["via_device"] == (DOMAIN, f"{ENTRY_ID}_agent")
    assert naming.agent_device_info(entry)["name"] == "SMART Sniffer (nas1)"


def test_a_failing_listener_does_not_raise(caplog):
    data = golden_payload()
    coord, _ = _setup(data)
    data["_filesystems"].append({"mountpoint": "/no-id"})  # KeyError on "id"
    for listener in coord.listeners:
        listener()
    assert "adding new entities failed" in caplog.text


# --- the coordinator: merge, D11, forget ------------------------------------------------


class _Store:
    def __init__(self):
        self.saves = []

    def async_delay_save(self, func, delay):
        self.saves.append((func(), delay))


def _coordinator(stored=None):
    coord = object.__new__(coordinator_mod.SmartSnifferCoordinator)
    coord.hass = _Hass()
    coord._prev_state, coord._prev_reasons, coord._prev_pool_reasons = {}, {}, {}
    coord._store = _Store()
    coord._devstat = devstat.normalize_store(stored)
    coord.created, coord.drive_classes = {}, {}
    coord.smart_presence = smart_presence.SmartPresence()

    class _E:
        entry_id = ENTRY_ID
        title = "SMART Sniffer (fixturehost)"
        data = {"host": "10.0.0.5"}
    coord.config_entry = _E()
    coord.host, coord._hostname = "10.0.0.5", "fixturehost"
    return coord


def _poll(coord, drive, notes):
    result = {drive["id"]: drive}
    coord._merge_devstat(result)
    asyncio.run(coord._handle_attention_notifications(result))


def test_d11_announces_once_across_a_restart(monkeypatch):
    notes = []
    monkeypatch.setattr(coordinator_mod, "pn_create", lambda hass, **kw: notes.append(kw))
    monkeypatch.setattr(coordinator_mod, "pn_dismiss", lambda hass, nid: notes.append(("dismiss", nid)))
    coord = _coordinator()
    _poll(coord, agent_drive("ata_devstat_wdc_unc"), notes)
    assert len(notes) == 1
    assert notes[0]["notification_id"] == "smart_sniffer_attention_fx-ata-devstat-wdc-unc"
    assert notes[0]["message"] == (
        "**CRITICAL — Back up your data immediately.**\n\n"
        "• Reported Uncorrectable Errors: 18 (expected 0; from device statistics)\n\n"
        "First reading from this drive's Device Statistics."
    )
    assert notes[0]["title"] == "🔴 10.0.0.5: WDC  WUH721414ALE604 (FIXTURE-m01-sdl) needs attention"
    stored, delay = coord._store.saves[-1]
    # An announcement record is written straight away, not on the 600 s
    # delayed save, so an unclean stop cannot lose it and re-announce.
    assert delay == 1
    assert stored["announced"] == ["FIXTURE-m01-sdl|unc"]
    assert stored["held"]["fx-ata-devstat-wdc-unc"]["unc"] == 18
    # Next poll, same reasons: nothing.
    _poll(coord, agent_drive("ata_devstat_wdc_unc"), notes)
    assert len(notes) == 1
    # Home Assistant restarts with the Store: baseline again, no announcement,
    # and a failed devstat read keeps YES from the hold.
    restarted = _coordinator(json.loads(json.dumps(stored)))
    _poll(restarted, agent_drive("ata_devstat_wdc_unc", status="unavailable", reason="stopped"), notes)
    assert len(notes) == 1
    assert restarted._prev_state["fx-ata-devstat-wdc-unc"] == "YES"


def test_a_transition_with_the_suffix_records(monkeypatch):
    notes = []
    monkeypatch.setattr(coordinator_mod, "pn_create", lambda hass, **kw: notes.append(kw))
    monkeypatch.setattr(coordinator_mod, "pn_dismiss", lambda hass, nid: None)
    coord = _coordinator()
    _poll(coord, agent_drive("ata_devstat_wdc_unc", status=None), notes)  # old agent: NO
    assert notes == []
    _poll(coord, agent_drive("ata_devstat_wdc_unc"), notes)  # agent upgraded: NO -> YES
    assert len(notes) == 1 and "First reading" not in notes[0]["message"]
    assert coord._devstat["announced"] == ["FIXTURE-m01-sdl|unc"]


def test_no_announcement_without_a_serial(monkeypatch):
    notes = []
    monkeypatch.setattr(coordinator_mod, "pn_create", lambda hass, **kw: notes.append(kw))
    coord = _coordinator()
    drive = agent_drive("ata_devstat_wdc_unc")
    drive["serial"] = ""
    _poll(coord, drive, notes)
    assert notes == [] and coord._devstat == {"announced": [], "held": {}, "hold": {}}


def test_forget_device_drops_hold_records_and_created(monkeypatch):
    monkeypatch.setattr(coordinator_mod, "pn_create", lambda hass, **kw: None)
    coord = _coordinator()
    _poll(coord, agent_drive("ata_devstat_wdc_unc"), [])
    coord.created = {"sensor": {}}
    from custom_components.smart_sniffer.entity_plan import EntitySpec
    coord.created["sensor"]["u"] = EntitySpec("sensor", "attention", "u", "fx-ata-devstat-wdc-unc")
    coord.forget_device("fx-ata-devstat-wdc-unc", "FIXTURE-m01-sdl")
    assert coord._devstat == {"announced": [], "held": {}, "hold": {}}
    assert coord.created == {"sensor": {}}


# --- GH #61: SMART data that was there and is not now --------------------

def _smart_gone(drive):
    """The drive as the agent reports it once the macOS SAT driver stops
    passing SMART through: identity kept, SMART data gone."""
    gone = json.loads(json.dumps(drive))
    keep = ("json_format_version", "smartctl", "device", "model_name", "serial_number",
            "user_capacity", "logical_block_size")
    gone["smart_data"] = {k: v for k, v in gone["smart_data"].items() if k in keep}
    gone["smart_data"]["smart_support"] = {"available": True, "enabled": False}
    gone["smart_available"] = False
    gone["smart_unavailable_reason"] = "disabled"
    gone["smart_lost"] = True
    gone.pop("device_statistics", None)
    gone.pop("derived", None)
    return gone


def _notes(monkeypatch):
    notes = []
    monkeypatch.setattr(coordinator_mod, "pn_create", lambda hass, **kw: notes.append(kw))
    monkeypatch.setattr(coordinator_mod, "pn_dismiss", lambda hass, nid: notes.append(("dismiss", nid)))
    return notes


def test_lost_smart_raises_no_notification_and_recovers(monkeypatch, caplog):
    notes = _notes(monkeypatch)
    coord = _coordinator()
    healthy = agent_drive("ata_devstat_hgst")
    drive_id = healthy["id"]
    _poll(coord, healthy, notes)
    assert coord._prev_state[drive_id] == "NO"
    gone = _smart_gone(healthy)
    gone["smart_lost"] = False  # the integration's own memory is enough
    with caplog.at_level("INFO", logger=coordinator_mod.__name__):
        for _ in range(3):
            _poll(coord, gone, notes)
        assert notes == []
        assert coord.smart_presence.is_lost(drive_id)
        assert coord._prev_state[drive_id] == "NO"  # the baseline is kept
        _poll(coord, healthy, notes)
        _poll(coord, healthy, notes)
    assert notes == []
    assert not coord.smart_presence.is_lost(drive_id)
    lost_lines = [r for r in caplog.records if "stopped giving SMART data" in r.getMessage()]
    back_lines = [r for r in caplog.records if "giving SMART data again" in r.getMessage()]
    assert len(lost_lines) == 1 and len(back_lines) == 1
    assert "agent says: no reason given" not in lost_lines[0].getMessage()
    # Named by device path: the drive id is a slug of the serial.
    assert "/dev/fixture" in lost_lines[0].getMessage() and drive_id not in caplog.text
    assert healthy["serial"] not in caplog.text


def test_lost_smart_keeps_an_open_attention_notification_quiet(monkeypatch):
    notes = _notes(monkeypatch)
    coord = _coordinator()
    _poll(coord, agent_drive("ata_devstat_wdc_unc", status=None), notes)  # NO
    _poll(coord, agent_drive("ata_devstat_wdc_unc"), notes)  # YES: one notification
    assert len(notes) == 1
    yes = agent_drive("ata_devstat_wdc_unc")
    _poll(coord, _smart_gone(yes), notes)
    _poll(coord, yes, notes)  # back with the same reasons: not news
    assert len(notes) == 1


def test_lost_after_a_home_assistant_restart(monkeypatch):
    # Only the agent remembers the drive had SMART data.
    notes = _notes(monkeypatch)
    coord = _coordinator()
    healthy = agent_drive("ata_devstat_hgst")
    _poll(coord, _smart_gone(healthy), notes)
    assert notes == [] and coord.smart_presence.is_lost(healthy["id"])
    assert healthy["id"] not in coord._prev_state
    _poll(coord, healthy, notes)
    assert notes == [] and coord._prev_state[healthy["id"]] == "NO"


def test_never_had_smart_is_unchanged(monkeypatch):
    notes = _notes(monkeypatch)
    coord = _coordinator()
    never = _smart_gone(agent_drive("ata_devstat_hgst"))
    never["smart_lost"] = False
    never["smart_unavailable_reason"] = "no_data"
    for _ in range(3):
        _poll(coord, never, notes)
    assert notes == []
    assert coord._prev_state[never["id"]] == "UNSUPPORTED"
    assert not coord.smart_presence.is_lost(never["id"])
    coord_data = {never["id"]: never}
    stub, added = _setup(coord_data)
    stub.smart_presence.update(never["id"], never)
    by_uid = {e.unique_id: e for e in added["sensor"]}
    prefix = f"{ENTRY_ID}_{never['id']}"
    assert by_uid[f"{prefix}_attention"].native_value == "unsupported"
    assert by_uid[f"{prefix}_attention_reasons"].native_value == "No usable SMART data"


def test_lost_smart_entities(monkeypatch):
    healthy = _devstat_drive("ata_devstat_hgst")
    data = {healthy["id"]: healthy}
    coord, added = _setup(data)
    coord.smart_presence.update(healthy["id"], healthy)
    by_uid = {e.unique_id: e for e in added["sensor"] + added["binary_sensor"]}
    prefix = f"{ENTRY_ID}_{healthy['id']}"
    attention_entity = by_uid[f"{prefix}_attention"]
    reasons_entity = by_uid[f"{prefix}_attention_reasons"]
    health_entity = by_uid[f"{prefix}_health"]
    assert attention_entity.native_value == "no"
    assert health_entity.is_on is False

    gone = _smart_gone(healthy)
    data[healthy["id"]] = gone
    coord.smart_presence.update(healthy["id"], gone)
    assert attention_entity.native_value is None
    assert attention_entity.icon == "mdi:help-circle-outline"
    assert attention_entity.extra_state_attributes == {
        "severity": "none",
        "reasons": [],  # v1.0 (J3): only real reasons; the Reasons sensor says why
        "issue_count": 0,
        "accepted": [],
    }
    assert reasons_entity.native_value == "SMART data not available right now"
    assert health_entity.is_on is None
    assert by_uid[f"{prefix}_temperature"].native_value is None

    data[healthy["id"]] = healthy
    coord.smart_presence.update(healthy["id"], healthy)
    assert attention_entity.native_value == "no"
    assert reasons_entity.native_value == "No issues detected"
    assert health_entity.is_on is False


class _TimeoutSession:
    """aiohttp session stand-in: /api/drives answers, a drive times out."""

    def __init__(self):
        self.calls = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)

        class _Resp:
            async def __aenter__(self):
                if url.endswith("/api/drives"):
                    return self
                raise TimeoutError

            async def __aexit__(self, *exc):
                return False

            def raise_for_status(self):
                return None

            async def json(self):
                return [{"id": "fake-serial-01", "device_path": "/dev/sdb"}]

        return _Resp()


def test_a_poll_timeout_names_the_host_and_request(monkeypatch, caplog):
    from homeassistant.helpers.update_coordinator import UpdateFailed

    session = _TimeoutSession()
    monkeypatch.setattr(coordinator_mod, "async_get_clientsession", lambda hass: session)
    coord = _coordinator()
    coord.host, coord.port, coord.token = "10.0.0.5", 9099, "secret-token"
    coord._timeouts = coordinator_mod.PollTimeouts(
        coordinator_mod._LOGGER, coord.host, coord.port, coordinator_mod.AGENT_POLL_TIMEOUT
    )
    for _ in range(3):
        with pytest.raises(UpdateFailed) as err:
            asyncio.run(coord._async_update_data())
        assert str(err.value) == (
            "SMART Sniffer agent at 10.0.0.5:9099 did not answer "
            "/api/drives/{id} for /dev/sdb within 30 seconds"
        )
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "did not answer" in r.getMessage()]
    assert len(warnings) == 1
    assert "secret-token" not in caplog.text
    assert "fake-serial-01" not in caplog.text  # the id is a slug of the serial


class _HealthSession:
    """Session stand-in for the health coordinator: one body, or a timeout."""

    def __init__(self, body):
        self.body = body

    def get(self, url, headers=None, timeout=None):
        body = self.body

        class _Resp:
            async def __aenter__(self):
                if body is None:
                    raise TimeoutError
                return self

            async def __aexit__(self, *exc):
                return False

            def raise_for_status(self):
                return None

            async def json(self):
                return body

        return _Resp()


def test_health_keeps_the_agent_host_and_os_name(monkeypatch):
    session = _HealthSession({
        "status": "ok", "version": "0.8.3", "os": "darwin", "uptime_seconds": 5,
        "hostname": "fake-mac", "os_name": "macOS 15.1", "os_version": "15.1",
    })
    monkeypatch.setattr(coordinator_mod, "async_get_clientsession", lambda hass: session)
    health = object.__new__(coordinator_mod.AgentHealthCoordinator)
    health.hass, health.host, health.port, health.token = _Hass(), "10.0.0.5", 9099, ""
    health._last_version, health._last_seen, health._last_os, health._last_uptime = "", None, "", None
    health._last_hostname = health._last_os_name = health._last_os_version = ""

    data = asyncio.run(health._async_update_data())
    assert data["connected"] and data["os"] == "darwin"
    assert (data["hostname"], data["os_name"], data["os_version"]) == ("fake-mac", "macOS 15.1", "15.1")

    session.body = None  # agent down: last known values stay
    data = asyncio.run(health._async_update_data())
    assert not data["connected"] and data["hostname"] == "fake-mac" and data["os_name"] == "macOS 15.1"

    session.body = {"status": "ok", "version": "0.8.2", "os": "linux"}  # older agent
    data = asyncio.run(health._async_update_data())
    assert (data["hostname"], data["os_name"], data["os_version"]) == ("", "", "")


class _AgentSession:
    """Session stand-in for a whole poll: drives, one drive, health."""

    def __init__(self, health):
        self.health = health

    def get(self, url, headers=None, timeout=None):
        health = self.health
        path = url.split("9099", 1)[1]

        class _Resp:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def raise_for_status(self):
                return None

            async def json(self):
                if path == "/api/drives":
                    return [{"id": "fake-sda", "serial": "FAKE-SER-1"}]
                if path == "/api/health":
                    return health
                return {"id": "fake-sda", "serial": "FAKE-SER-1", "model": "Fake",
                        "protocol": "ATA", "smart_data": {}}

        return _Resp()


class _ConfigEntries:
    def __init__(self):
        self.updates = []
        self.reloads = []

    def async_update_entry(self, entry, data):
        self.updates.append(data)
        entry.data = data

    async def async_reload(self, entry_id):
        self.reloads.append(entry_id)


def _identity_coordinator(monkeypatch, health, data=None):
    monkeypatch.setattr(coordinator_mod, "async_get_clientsession",
                        lambda hass: _AgentSession(health))
    monkeypatch.setattr(coordinator_mod, "pn_create", lambda hass, **kw: None)
    monkeypatch.setattr(coordinator_mod, "pn_dismiss", lambda hass, nid: None)
    coord = _coordinator()
    coord.hass.config_entries = _ConfigEntries()
    coord.config_entry.data = {"host": "10.0.0.5", "port": 9099, **(data or {})}
    coord.host, coord.port, coord.token = "10.0.0.5", 9099, ""
    coord._timeouts = coordinator_mod.PollTimeouts(
        coordinator_mod._LOGGER, coord.host, coord.port, coordinator_mod.AGENT_POLL_TIMEOUT
    )
    coord._other_agent_logged = False
    coord.registered_pool_names = lambda: []
    coord._check_agent_version = lambda version, health=None: None
    return coord


AGENT_ID = "3f9c0e5a7b1d4c2e8a6f0b9d1e2c3a4b"


def test_a_poll_stores_the_agents_identity_on_the_entry(monkeypatch):
    identity = importlib.import_module("custom_components.smart_sniffer.agent_identity")
    health = {"status": "ok", "version": "0.8.3", "hostname": "Fake-NAS", "agent_id": AGENT_ID}
    coord = _identity_coordinator(monkeypatch, health)
    asyncio.run(coord._async_update_data())
    assert coord.config_entry.data == {
        "host": "10.0.0.5", "port": 9099,
        "agent_hostname": "Fake-NAS",  # the case the agent reports
        "agent_drives": identity.drive_digest([{"serial": "FAKE-SER-1"}]),
        "agent_id": AGENT_ID,
    }
    asyncio.run(coord._async_update_data())  # unchanged: no second write
    assert len(coord.hass.config_entries.updates) == 1


def test_a_poll_of_another_agent_at_the_address_keeps_the_identity(monkeypatch, caplog):
    stored = {"agent_hostname": "fake-nas", "agent_drives": "d" * 32, "agent_id": AGENT_ID}
    other = {"status": "ok", "version": "0.8.3", "hostname": "other-box", "agent_id": "e" * 32}
    coord = _identity_coordinator(monkeypatch, other, stored)
    for _ in range(2):
        asyncio.run(coord._async_update_data())
    assert coord.hass.config_entries.updates == []
    warnings = [r for r in caplog.records if "now answers as host other-box" in r.getMessage()]
    assert len(warnings) == 1


def test_an_older_agent_stores_nothing(monkeypatch):
    coord = _identity_coordinator(monkeypatch, {"status": "ok", "version": "0.8.2"})
    asyncio.run(coord._async_update_data())
    assert coord.hass.config_entries.updates == []


def test_a_renamed_host_with_the_same_agent_id_stores_the_new_name(monkeypatch, caplog):
    """Owner rule (v0.8.4): agent_id decides a rename when both sides have one.
    The new name is stored with an info line, and no "now answers as" warning."""
    stored = {"agent_hostname": "fake-nas", "agent_drives": "d" * 32, "agent_id": AGENT_ID}
    health = {"status": "ok", "version": "0.8.3", "hostname": "fake-nas2", "agent_id": AGENT_ID}
    coord = _identity_coordinator(monkeypatch, health, stored)
    caplog.set_level("INFO", logger=coordinator_mod._LOGGER.name)
    asyncio.run(coord._async_update_data())
    assert coord.config_entry.data["agent_hostname"] == "fake-nas2"
    assert coord.config_entry.data["agent_id"] == AGENT_ID
    assert coord.display_host == "fake-nas2"
    assert any("host renamed from fake-nas to fake-nas2" in r.getMessage() for r in caplog.records)
    assert not [r for r in caplog.records if "now answers as host" in r.getMessage()]


def test_a_poll_stores_whether_an_app_entry_is_the_replica(monkeypatch):
    app = "0449a086-smart-sniffer-agent"
    health = {"status": "ok", "version": "0.8.0-mock", "hostname": app, "mock": True}
    coord = _identity_coordinator(monkeypatch, health, {"host": app})
    coord.config_entry.title = f"SMART Sniffer ({app}:9100)"
    coord._hostname = f"{app}:9100"  # as the coordinator derives it from that title
    assert coord.display_host is None and coord.notice_host == f"{app}:9100"
    asyncio.run(coord._async_update_data())
    assert coord.config_entry.data["agent_mock"] is True
    assert coord.display_host == "Replica"
    # The real agent of an older App reports no host name: still an App entry.
    coord = _identity_coordinator(monkeypatch, {"status": "ok", "version": "0.8.2"}, {"host": app})
    asyncio.run(coord._async_update_data())
    assert coord.config_entry.data["agent_mock"] is False
    assert coord.display_host == "HAOS"


def test_a_poll_never_touches_the_device_registry(monkeypatch):
    """B1: no naming code runs in the coordinator update, so a name problem
    can never fail the first refresh."""
    naming = importlib.import_module("custom_components.smart_sniffer.device_naming")
    calls = []
    monkeypatch.setattr(naming, "async_sync_names", lambda *a: calls.append(a))
    monkeypatch.setattr(coordinator_mod.dr, "async_get", lambda hass: calls.append("registry"))
    health = {"status": "ok", "version": "0.8.3", "hostname": "Fake-NAS", "agent_id": AGENT_ID}
    coord = _identity_coordinator(monkeypatch, health)
    asyncio.run(coord._async_update_data())
    assert calls == []
    assert "device_naming" not in (Path(coordinator_mod.__file__).read_text())


def test_drive_notification_titles_name_the_host():
    build = coordinator_mod._build_notification
    drive = {"model": "Samsung 870 EVO", "serial": "TEST-SER-1"}
    assert build(drive, "YES", "critical", ["x"], "nas1")[0] == (
        "🔴 nas1: Samsung 870 EVO (TEST-SER-1) needs attention"
    )
    assert build(drive, "MAYBE", "warning", ["x"], "192.168.1.20")[0] == (
        "⚠️ 192.168.1.20: Samsung 870 EVO (TEST-SER-1) needs attention"
    )
    assert build(drive, "UNSUPPORTED", "", [], "nas1")[0] == (
        "ℹ️ nas1: SMART monitoring unavailable for Samsung 870 EVO (TEST-SER-1)"
    )
    # The message is unchanged.
    assert build(drive, "YES", "critical", ["x"], "nas1")[1].startswith("**CRITICAL")


def test_notifications_use_the_stored_host_name(monkeypatch):
    notes = []
    monkeypatch.setattr(coordinator_mod, "pn_create", lambda hass, **kw: notes.append(kw))
    coord = _coordinator()
    coord.config_entry.data = {"host": "10.0.0.5", "agent_hostname": "nas1"}
    _poll(coord, agent_drive("ata_devstat_wdc_unc"), notes)
    assert notes[0]["title"].startswith("🔴 nas1: WDC ")
    coord._handle_pool_notifications([], ["tank"])
    assert notes[-1]["title"] == "ZFS pool tank on nas1 is missing"


def _package_init():
    """The package's __init__.py as a module (conftest registers a bare
    package so that the plain tests never run it). Executed under the
    package's own name for its relative imports, but not put in sys.modules,
    which keeps the bare package."""
    import importlib.util
    from pathlib import Path

    path = Path(coordinator_mod.__file__).with_name("__init__.py")
    spec = importlib.util.spec_from_file_location(
        "custom_components.smart_sniffer", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_storing_the_identity_does_not_reload_the_entry():
    init = _package_init()
    hass, entry = _Hass(), _Entry()
    entry.unique_id = "smartha-fixturehost"
    hass.config_entries = _ConfigEntries()
    hass.data[DOMAIN] = {entry.entry_id: {init._SETTINGS: init._settings(entry)}}

    entry.data = {**entry.data, "agent_hostname": "fixturehost", "agent_drives": "d" * 32,
                  "agent_id": AGENT_ID}
    asyncio.run(init._async_update_listener(hass, entry))
    assert hass.config_entries.reloads == []

    for change in ({"port": 9100}, {"token": "new"}, {"port": 9101, "thresholds": {"x": {"a": 1}}}):
        hass.config_entries.reloads.clear()
        entry.data = {**entry.data, **change}
        asyncio.run(init._async_update_listener(hass, entry))
        assert hass.config_entries.reloads == [entry.entry_id], change
        hass.data[DOMAIN][entry.entry_id][init._SETTINGS] = init._settings(entry)
        hass.data[DOMAIN][entry.entry_id][init._THRESHOLDS] = init._thresholds(entry)


def test_a_threshold_change_refreshes_instead_of_reloading():
    init = _package_init()
    hass, entry = _Hass(), _Entry()
    entry.unique_id = "smartha-fixturehost"
    hass.config_entries = _ConfigEntries()
    refreshes = []

    class _Refreshing:
        async def async_request_refresh(self):
            refreshes.append(dict(entry.data.get("thresholds") or {}))

    hass.data[DOMAIN] = {entry.entry_id: {
        init._SETTINGS: init._settings(entry),
        init._THRESHOLDS: init._thresholds(entry),
        "coordinator": _Refreshing(),
    }}
    for thresholds in ({"x": {"a": 1}}, {"x": {"a": 2}}, {}, None):
        entry.data = {**entry.data, "thresholds": thresholds}
        asyncio.run(init._async_update_listener(hass, entry))
    assert refreshes == [{"x": {"a": 1}}, {"x": {"a": 2}}, {}]  # None is {} again
    # An identity update after it neither refreshes nor reloads.
    entry.data = {**entry.data, "agent_hostname": "fixturehost"}
    asyncio.run(init._async_update_listener(hass, entry))
    assert len(refreshes) == 3 and hass.config_entries.reloads == []


def test_diagnostics_redact_the_drive_digest():
    diagnostics = importlib.import_module("custom_components.smart_sniffer.diagnostics")
    assert "agent_drives" in diagnostics.CONFIG_REDACT_KEYS
    assert "agent_hostname" not in diagnostics.CONFIG_REDACT_KEYS


def test_diagnostics_carry_no_drive_serial_wwn_or_id():
    from types import SimpleNamespace

    from tests.golden_payloads import FIXTURES, drive_payload

    diagnostics = importlib.import_module("custom_components.smart_sniffer.diagnostics")
    with (FIXTURES / "v083" / "ata_wd_red_sa500.json").open(encoding="utf-8") as handle:
        ata = drive_payload("wd_red", json.load(handle))
    ata["id"] = "wd0000test63"  # the agent's slug of the serial
    ata["device_path"] = "/dev/sdb"
    ata["smart_data"]["device"]["info_name"] = "/dev/disk/by-id/wwn-0x5001b440499602d2"
    ata["smart_data"]["smartctl"] = {"argv": ["-a", "/dev/disk/by-id/ata-WDC_WD0000TEST63"]}
    with (FIXTURES / "nvme_healthy.json").open(encoding="utf-8") as handle:
        nvme = drive_payload("nvme", json.load(handle))
    nvme["id"] = "s5gxnf0r000001"
    smart = nvme["smart_data"]
    smart["nvme_ieee_oui_identifier"] = 0x002538
    smart["nvme_namespaces"] = [{"id": 1, "eui64": {"oui": 0x002538, "ext_id": 0x51A1B2C3D4},
                                 "nguid": "00253851a1b2c3d4002538a1b2c3d4e5"}]
    entry = SimpleNamespace(entry_id="E1", data={
        "host": "10.0.0.5", "port": 9099, "token": "secret-token",
        "thresholds": {nvme["id"]: {"Available Spare": 20}, "gone-serial-9": {"SSD Wear": 70}},
    })
    coord = SimpleNamespace(
        data={ata["id"]: ata, nvme["id"]: nvme, "_filesystems": []},
        update_interval=None, last_update_success=True,
    )
    hass = SimpleNamespace(data={DOMAIN: {"E1": {"coordinator": coord}}})
    out = asyncio.run(diagnostics.async_get_config_entry_diagnostics(hass, entry))

    assert list(out["drives"]) == ["drive_1", "drive_2"]
    assert out["drives"]["drive_1"]["summary"]["device_path"] == "/dev/sdb"
    assert out["config_entry"]["thresholds"] == {
        "drive_2": {"Available Spare": 20}, "other_1": {"SSD Wear": 70},
    }
    assert out["drives"]["drive_2"]["attention"]["thresholds"] == {"Available Spare": 20}
    ata_smart = out["drives"]["drive_1"]["smart_data"]
    assert ata_smart["wwn"] == "**REDACTED**"
    assert ata_smart["model_name"] == ata["model"]  # model and counters stay
    nvme_smart = out["drives"]["drive_2"]["smart_data"]
    assert nvme_smart["nvme_ieee_oui_identifier"] == "**REDACTED**"
    assert nvme_smart["nvme_namespaces"] == [{"id": 1, "eui64": "**REDACTED**", "nguid": "**REDACTED**"}]
    text = json.dumps(out).lower()
    for secret in ("wd0000test63", "s5gxnf0r000001", "gone-serial-9", "5001b440499602d2",
                   "secret-token", "002538a1b2c3d4e5"):
        assert secret not in text, secret


def _wd_red_sa500(wear_value):
    from tests.golden_payloads import FIXTURES, drive_payload

    with (FIXTURES / "v083" / "ata_wd_red_sa500.json").open(encoding="utf-8") as handle:
        smart_data = json.load(handle)
    for attr in smart_data["ata_smart_attributes"]["table"]:
        if attr["id"] == 230:
            attr["value"] = wear_value
    return drive_payload("wd_red_sa500", smart_data)


def _attention(added):
    (entity,) = [e for e in added["sensor"] if type(e).__name__ == "SmartSnifferAttentionSensor"]
    return entity.native_value


def test_wd_wear_level_and_its_note():
    """GH #63: 230 read as percent used; a cross-check disagreement leaves the
    Wear Level unknown and says why in a wear_note attribute."""
    drive = _wd_red_sa500(1)
    _, added = _setup({drive["id"]: drive})
    by_key = {e.entity_description.key: e for e in added["sensor"] if hasattr(e, "entity_description")}
    wear = by_key["wear_leveling_count"]
    assert wear.native_value == 1
    assert "wear_note" not in wear.extra_state_attributes
    assert _attention(added) == "no"

    drive = _wd_red_sa500(99)
    _, added = _setup({drive["id"]: drive})
    by_key = {e.entity_description.key: e for e in added["sensor"] if hasattr(e, "entity_description")}
    wear = by_key["wear_leveling_count"]
    assert wear.native_value is None
    assert wear.extra_state_attributes["wear_note"].startswith("wear unknown: attribute 230")
    assert _attention(added) == "no"


_TRANSLATIONS = None


def _entity_name(e, platform):
    """The name Home Assistant shows after the device name."""
    global _TRANSLATIONS
    name = getattr(e, "_attr_name", None)
    desc = getattr(e, "entity_description", None)
    if name is None and desc is not None and isinstance(desc.name, str):
        name = desc.name
    if name is None and e.translation_key:
        if _TRANSLATIONS is None:
            path = sensor.__file__.rsplit("/", 1)[0] + "/translations/en.json"
            with open(path, encoding="utf-8") as handle:
                _TRANSLATIONS = json.load(handle)["entity"]
        name = _TRANSLATIONS[platform][e.translation_key]["name"]
        name = name.format(**(getattr(e, "_attr_translation_placeholders", None) or {}))
    return name


def _names_by_device(added):
    by_device = {}
    for platform in ("sensor", "binary_sensor"):
        for e in added[platform]:
            device = sorted((e.device_info or {}).get("identifiers"))[0][1]
            by_device.setdefault(device, []).append(_entity_name(e, platform))
    return by_device


def test_entity_names_are_unique_per_device():
    """GH #64: two entities with one name on one device get an entity_id
    ending _2 and confuse voice assistants. Every fixture (ATA, NVMe, SCSI,
    devstat, standby, pools, filesystems, the agent) is checked."""
    drive = _wd_red_sa500(1)
    data = golden_payload()
    data[drive["id"]] = drive
    _, added = _setup(data)
    by_device = _names_by_device(added)
    protocols = {d.get("protocol") for d in data.values() if isinstance(d, dict)}
    assert {"ATA", "NVMe", "SCSI"} <= protocols
    for device, names in by_device.items():
        assert None not in names, device
        dupes = sorted({n for n in names if names.count(n) > 1})
        assert dupes == [], (device, dupes)


def test_duplicate_filesystem_ids_from_an_old_agent_warn_once(caplog):
    """v1.0 (J10): an agent before 1.0 can list two filesystems under one id;
    the integration says so once per run, naming the id, never the paths."""
    coord = coordinator_mod.SmartSnifferCoordinator.__new__(coordinator_mod.SmartSnifferCoordinator)
    coord.host = "10.0.0.5"
    fss = [{"id": "fs-1d000004", "mountpoint": "/"}, {"id": "fs-1d000004", "mountpoint": "/home"},
           {"id": "fs-2e000005", "mountpoint": "/data"}]
    with caplog.at_level("WARNING"):
        coord._warn_duplicate_filesystem_ids(fss)
        coord._warn_duplicate_filesystem_ids(fss)
        coord._warn_duplicate_filesystem_ids([{"id": "a"}, {"id": "a"}])
    lines = [r.getMessage() for r in caplog.records if "several filesystems" in r.getMessage()]
    assert len(lines) == 1 and "fs-1d000004" in lines[0] and "fs-2e000005" not in lines[0]
    assert "/home" not in lines[0]
    fresh = coordinator_mod.SmartSnifferCoordinator.__new__(coordinator_mod.SmartSnifferCoordinator)
    fresh.host = "x"
    with caplog.at_level("WARNING"):
        caplog.clear()
        fresh._warn_duplicate_filesystem_ids([{"id": "a"}, {"id": "b"}, "junk"])
    assert not [r for r in caplog.records if "several filesystems" in r.getMessage()]


def test_filesystem_sizes_in_gib_and_null(monkeypatch):
    """v1.0 (J4, J11): *_gib beside *_gb with the same GiB values; a size the
    agent sends as null (an unavailable mountpoint) is None, not an error."""
    assert sensor._bytes_to_gb(5 * 1024**3) == 5.0
    assert sensor._bytes_to_gb(None) is None and sensor._bytes_to_gb(True) is None
    data = golden_payload()
    data["_filesystems"][1].update(total_bytes=None, used_bytes=None, available_bytes=None,
                                   use_percent=None, status="unavailable")
    _, added = _setup(data)
    fs = {e.unique_id: e for e in added["sensor"] if e.unique_id.endswith("_usage")}
    root = fs[f"{ENTRY_ID}_fs-root_usage"].extra_state_attributes
    assert root["total_gib"] == root["total_gb"] == 100.0 and root["used_gib"] == 41.0
    down = fs[f"{ENTRY_ID}_fs-data_usage"]
    assert down.available is False and down.native_value is None
    assert down.extra_state_attributes["total_gib"] is None


def test_filesystem_free_space():
    """v1.2: a Free space sensor per filesystem, in bytes shown as GiB, on
    the machine's Disk Usage device with the usage sensor; no value and
    unavailable while the filesystem is not mounted."""
    data = golden_payload()
    data["_filesystems"][1].update(total_bytes=None, used_bytes=None, available_bytes=None,
                                   use_percent=None, status="unavailable")
    _, added = _setup(data)
    sensors = {e.unique_id: e for e in added["sensor"]}
    root_fs = data["_filesystems"][0]
    free = sensors[f"{ENTRY_ID}_{root_fs['id']}_free"]
    usage = sensors[f"{ENTRY_ID}_{root_fs['id']}_usage"]
    assert type(free).__name__ == "SmartSnifferFilesystemFreeSensor"
    assert free.device_class == "data_size" and free.state_class == "measurement"
    assert free.native_unit_of_measurement == "B"
    assert free._attr_suggested_unit_of_measurement == "GiB"
    assert free.translation_key == "filesystem_free"
    assert free.translation_placeholders == {"mountpoint": "Root (/)"}
    assert free.device_info == usage.device_info
    assert free.device_info["identifiers"] == {(DOMAIN, f"{ENTRY_ID}_filesystems")}
    assert free.available is True and free.native_value == root_fs["available_bytes"]
    assert free.entity_category is None and free.entity_registry_enabled_default is True
    down = sensors[f"{ENTRY_ID}_{data['_filesystems'][1]['id']}_free"]
    assert down.available is False and down.native_value is None
    # Gone from the agent's list: unavailable too.
    data["_filesystems"].pop(0)
    assert free.available is False and free.native_value is None
    strings = json.loads((Path(sensor.__file__).with_name("strings.json")).read_text())
    assert strings["entity"]["sensor"]["filesystem_free"]["name"] == "Free space {mountpoint}"
    for lang in ("en", "fr"):
        tr = json.loads((Path(sensor.__file__).parent / "translations" / f"{lang}.json").read_text())
        name = tr["entity"]["sensor"]["filesystem_free"]["name"]
        assert "{mountpoint}" in name and "\u2014" not in name


def test_fixed_states_are_lower_case_and_translated():
    """v1.0 (J2): Attention, pool State and SMART Status show lower-case
    states with a translation for every option; the constants inside stay
    upper case (the App and the panel compare against them)."""
    strings = json.loads((Path(sensor.__file__).with_name("strings.json")).read_text())
    en = json.loads((Path(sensor.__file__).parent / "translations" / "en.json").read_text())
    att = importlib.import_module("custom_components.smart_sniffer.attention")
    ph = importlib.import_module("custom_components.smart_sniffer.pool_health")
    assert att.ATTENTION_STATES == ["NO", "MAYBE", "YES", "UNSUPPORTED"]
    assert "ONLINE" in ph.POOL_STATES and "MISSING" in ph.POOL_STATES
    _, added = _setup(golden_payload())
    one = {type(e).__name__: e for e in added["sensor"]}
    smart = next(e for e in added["sensor"] if getattr(e, "entity_description", None) is not None
                 and e.entity_description.key == "smart_status")
    cases = {
        "attention": (one["SmartSnifferAttentionSensor"].options, ["no", "maybe", "yes", "unsupported"]),
        "pool_state": (one["ZfsPoolStateSensor"].options, [s.lower() for s in ph.POOL_STATES]),
        "smart_status": (smart.options, ["passed", "failed"]),
    }
    assert one["SmartSnifferAttentionSensor"].translation_key == "attention"
    assert one["ZfsPoolStateSensor"].translation_key == "pool_state"
    assert smart.translation_key == "smart_status"
    for key, (options, want) in cases.items():
        assert options == want, key
        assert all(o == o.lower() for o in options), key
        for source in (strings, en):
            states = source["entity"]["sensor"][key]["state"]
            assert set(states) == set(options), key
    assert smart.device_class == "enum"
    # No name translations (test_pool_health STATE_ONLY): the names stay.
    assert "name" not in strings["entity"]["sensor"]["attention"]
    assert "name" not in strings["entity"]["sensor"]["smart_status"]


def test_pool_state_and_smart_status_values():
    data = golden_payload()
    _, added = _setup(data)
    pools = {e.unique_id: e for e in added["sensor"] if type(e).__name__ == "ZfsPoolStateSensor"}
    values = {uid.split("zpool_")[1]: e.native_value for uid, e in pools.items()}
    assert values["oldpool_pool_state"] == "missing"
    assert all(v is None or v == v.lower() for v in values.values()), values
    assert "online" in values.values() and "degraded" in values.values()
    statuses = {e.native_value for e in added["sensor"]
                if getattr(e, "entity_description", None) is not None
                and e.entity_description.key == "smart_status"}
    assert statuses <= {"passed", "failed", None} and "passed" in statuses


# --- v1.4.0: Crucial BX500 (#82) ------------------------------------------------------


def _bx500(r5, r197):
    from tests.golden_payloads import FIXTURES, drive_payload

    with (FIXTURES / "v140" / "ata_crucial_bx500.json").open(encoding="utf-8") as handle:
        smart_data = json.load(handle)
    for attr in smart_data["ata_smart_attributes"]["table"]:
        if attr["id"] in (5, 197):
            raw = r5 if attr["id"] == 5 else r197
            attr["raw"] = {"value": raw, "string": str(raw)}
    return drive_payload("crucial_bx500", smart_data)


def test_bx500_entities_states_and_the_ecc_warning_icon():
    drive = _bx500(0, 1)
    _, added = _setup({drive["id"]: drive})
    by_key = {e.entity_description.key: e for e in added["sensor"] if hasattr(e, "entity_description")}
    pending = by_key["current_pending_sector_count"]
    assert pending.native_value == 1
    assert pending.icon == sensor._ALERT_ICON_WARNING  # the ECC count is a warning
    assert by_key["reallocated_sector_count"].native_value == 0
    assert _attention(added) == "maybe"
    (health,) = [e for e in added["binary_sensor"] if type(e).__name__ == "SmartSnifferHealthSensor"]
    assert health.is_on is False  # device_class problem: off is OK
    # The family's names keep their disabled diagnostic rows too.
    ids = {getattr(e, "_attr_unique_id", "") for e in added["sensor"]}
    assert any(i.endswith("_smart_attr_5") for i in ids) and any(i.endswith("_smart_attr_197") for i in ids)

    drive = _bx500(3, 0)
    _, added = _setup({drive["id"]: drive})
    by_key = {e.entity_description.key: e for e in added["sensor"] if hasattr(e, "entity_description")}
    assert by_key["reallocated_sector_count"].native_value == 3
    assert by_key["reallocated_sector_count"].icon == sensor._ALERT_ICON_CRITICAL
    assert _attention(added) == "yes"
    (health,) = [e for e in added["binary_sensor"] if type(e).__name__ == "SmartSnifferHealthSensor"]
    assert health.is_on is True


def test_a_standard_pending_sector_keeps_the_critical_icon():
    from tests.golden_payloads import FIXTURES, drive_payload

    with (FIXTURES / "ata_healthy.json").open(encoding="utf-8") as handle:
        smart_data = json.load(handle)
    for attr in smart_data["ata_smart_attributes"]["table"]:
        if attr["name"] == "Current_Pending_Sector":
            attr["raw"] = {"value": 2, "string": "2"}
    payload = drive_payload("healthy_pending", smart_data)
    _, added = _setup({payload["id"]: payload})
    by_key = {e.entity_description.key: e for e in added["sensor"] if hasattr(e, "entity_description")}
    assert by_key["current_pending_sector_count"].icon == sensor._ALERT_ICON_CRITICAL
