"""The link that nests a drive device under its agent (#53).

Home Assistant 2026.8 added via_device_id and 2026.9 deprecates via_device,
removing it in 2027.8.0. The declared floor, 2024.4.0, has via_device only and
treats an unknown device info key as invalid, so the integration has to send
whichever one the installed core understands.

These tests cover the choice itself. They cannot cover the registry doing the
right thing with the result, which is what the bench is for.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType
from dataclasses import KW_ONLY, dataclass
from typing import TypedDict

import pytest

_COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "smart_sniffer"


def _load(filename: str):
    """Import one module of the integration by path, under a stand-in package so
    its relative imports resolve. The real package __init__ imports Home
    Assistant, which this suite does not have; device_link.py and const.py do
    not."""
    package = "smart_sniffer_standalone"
    if package not in sys.modules:
        parent = ModuleType(package)
        parent.__path__ = [str(_COMPONENT)]
        sys.modules[package] = parent
    name = f"{package}.{Path(filename).stem}"
    spec = importlib.util.spec_from_file_location(name, _COMPONENT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


device_link = _load("device_link.py")


class DeviceInfoOld(TypedDict, total=False):
    """DeviceInfo as it is at the declared floor, 2024.4.0, and up to 2026.7:
    a TypedDict without via_device_id."""

    identifiers: set
    name: str
    via_device: tuple


class DeviceInfoNew(TypedDict, total=False):
    """DeviceInfo from 2026.8.0 to 2026.10, a TypedDict carrying both."""

    identifiers: set
    name: str
    via_device: tuple
    via_device_id: str


class _DeprecatedKeys:
    """Home Assistant 2026.12's shim for the TypedDict key attributes of the
    DeviceInfo dataclass: a class attribute whose every read logs a
    deprecation warning. This one records the read."""

    reads: list[str] = []

    def __init__(self, name):
        self.name = name

    def __get__(self, instance, owner):
        _DeprecatedKeys.reads.append(self.name)
        return frozenset({"identifiers", "name", "via_device_id"})


@dataclass(eq=False, repr=False, slots=True)
class DeviceInfoDataclass:
    """DeviceInfo from 2026.11, a slotted keyword-only dataclass, with the
    deprecated key attributes 2026.12 gives it."""

    _: KW_ONLY
    identifiers: set | None = None
    name: str | None = None
    via_device_id: str | None = None
    via_device: tuple | None = None


DeviceInfoDataclass.__required_keys__ = _DeprecatedKeys("__required_keys__")
DeviceInfoDataclass.__optional_keys__ = _DeprecatedKeys("__optional_keys__")


# --- Which key the installed core understands --------------------------------


def test_new_device_info_supports_via_device_id():
    assert device_link.supports_via_device_id(DeviceInfoNew) is True


def test_floor_device_info_does_not():
    assert device_link.supports_via_device_id(DeviceInfoOld) is False


def test_the_dataclass_device_info_supports_via_device_id():
    assert device_link.supports_via_device_id(DeviceInfoDataclass) is True


def test_no_deprecated_key_attribute_is_read():
    """From 2026.12 reading __required_keys__ or __optional_keys__ of
    DeviceInfo logs a deprecation warning, once per entity setup (#80)."""
    _DeprecatedKeys.reads.clear()
    for cls in (DeviceInfoDataclass, DeviceInfoNew, DeviceInfoOld):
        device_link.supports_via_device_id(cls)
    assert _DeprecatedKeys.reads == []
    # The recorder works: a read is seen.
    assert "via_device_id" in DeviceInfoDataclass.__required_keys__
    assert _DeprecatedKeys.reads == ["__required_keys__"]
    source = (_COMPONENT / "device_link.py").read_text()
    code = "\n".join(line for line in source.splitlines()
                     if not line.lstrip().startswith(("#", '"""')))
    assert not re.search(r"""getattr\([^)]*["']__(required|optional)_keys__""", code)
    assert not re.search(r"\.__(required|optional)_keys__", code)


def test_an_unreadable_device_info_is_treated_as_old():
    """Detection must never raise: a shape this code cannot read falls back to
    the form every supported release accepts."""

    class Awkward:
        @property
        def __annotations__(self):
            raise RuntimeError("annotations are not readable here")

    class Raising(type):
        def __getattribute__(cls, name):
            if name == "__annotations__":
                raise NameError("an annotation names something undefined")
            return super().__getattribute__(name)

    class Lazy(metaclass=Raising):
        pass

    assert device_link.supports_via_device_id(Awkward) is False
    assert device_link.supports_via_device_id(object()) is False
    assert device_link.supports_via_device_id(Lazy) is False
    assert device_link.supports_via_device_id(None) is False


# --- The link itself ---------------------------------------------------------


def test_link_uses_the_registry_id_when_supported():
    assert device_link.link_for(True, "abc123", "dev-42") == {"via_device_id": "dev-42"}


def test_link_falls_back_to_the_identifier_tuple():
    assert device_link.link_for(False, "abc123", "dev-42") == {
        "via_device": (device_link.DOMAIN, "abc123_agent")
    }


def test_a_missing_agent_device_id_falls_back():
    """Core raises on a via_device_id it cannot resolve, so no id means the old
    form, which core resolves by lookup."""
    for agent_device_id in (None, ""):
        assert device_link.link_for(True, "abc123", agent_device_id) == {
            "via_device": (device_link.DOMAIN, "abc123_agent")
        }


def test_the_link_is_never_both_at_once():
    """Core rejects device info carrying via_device and via_device_id together."""
    for supported in (True, False):
        for agent_device_id in (None, "dev-42"):
            link = device_link.link_for(supported, "abc123", agent_device_id)
            assert len(link) == 1
            assert {"via_device", "via_device_id"} & set(link) != set()


# --- Every site goes through the helper --------------------------------------

_VIA_DEVICE_LITERAL = re.compile(r"""["']via_device["']|via_device\s*=""")


def test_no_module_writes_a_via_device_link_of_its_own():
    """Six sites used to carry their own copy of the link. A seventh added
    later must go through the helper, or it will keep the deprecated form after
    the rest have moved on."""
    offenders = sorted(
        path.name
        for path in _COMPONENT.rglob("*.py")
        if path.name != "device_link.py" and _VIA_DEVICE_LITERAL.search(path.read_text())
    )
    assert offenders == []


def test_the_platforms_use_the_helper():
    """The counterpart to the test above: the link is still applied, six times,
    rather than having been dropped. Since v0.8.4 the five drive sites build
    their device info with device_naming.drive_device_info, which applies it."""
    def count(pattern, *names):
        return sum(
            len(re.findall(pattern, (_COMPONENT / name).read_text())) for name in names
        )

    assert count(r"\*\*agent_link\(", "sensor.py", "binary_sensor.py") == 1  # Disk Usage
    assert count(r"\*\*agent_link\(", "device_naming.py") == 1
    assert count(r"= drive_device_info\(", "sensor.py", "binary_sensor.py") == 5


# --- The entries a device belongs to ------------------------------------------


class _OldDevice:
    """A device before 2026.8: several entries, no config_entry_id."""

    def __init__(self, entries):
        self.config_entries = set(entries)


class _NewDevice:
    """A device from 2026.8: one entry. From 2026.10 config_entries warns."""

    def __init__(self, entry_id, composite=None):
        self.config_entry_id = entry_id
        self._composite = composite

    @property
    def is_composite_device(self):
        return self._composite is not None

    @property
    def config_entries(self):
        if self._composite is None:
            raise AssertionError("config_entries read on a plain new device")
        return set(self._composite)


def test_an_old_device_answers_every_entry():
    assert device_link.device_entry_ids(_OldDevice({"a", "b"})) == {"a", "b"}
    assert device_link.device_entry_ids(_OldDevice(())) == set()


def test_a_new_device_answers_its_one_entry_without_config_entries():
    assert device_link.device_entry_ids(_NewDevice("a")) == {"a"}
    assert device_link.device_entry_ids(_NewDevice(None)) == set()


def test_a_restored_composite_device_answers_the_union():
    assert device_link.device_entry_ids(_NewDevice("a", composite={"a", "b"})) == {"a", "b"}


def test_the_panel_reads_device_entries_through_the_helper():
    """panel_ws runs on every core from 2024.4: it must not read
    DeviceEntry.config_entries itself."""
    text = (_COMPONENT / "panel_ws.py").read_text()
    assert ".config_entries)" not in text and "device.config_entries" not in text
    assert "device_entry_ids(device)" in text


# --- Taking a device from an entry, and finding one by identifier (v1.1) -----


class _Registry:
    """What the code calls on a device registry, recorded. ``new`` is a core
    from 2026.8 (async_remove_device, async_get_devices,
    async_get_device_by_identifier); otherwise 2024.4 to 2026.7."""

    def __init__(self, new, devices=()):
        self.calls = []
        self.devices = list(devices)
        if new:
            self.async_remove_device = lambda device_id: self.calls.append(("remove", device_id))
            self.async_get_devices = self._get_devices
            self.async_get_device_by_identifier = self._by_identifier

    def async_update_device(self, device_id, **changes):
        self.calls.append(("update", device_id, changes))

    def async_get_device(self, identifiers=None, connections=None):
        self.calls.append(("get_device", identifiers))
        return next((d for d in self.devices if identifiers & d.identifiers), None)

    def _get_devices(self, *, identifiers=None, connections=None, config_entry_id=None):
        return [d for d in self.devices if identifiers & d.identifiers]

    def _by_identifier(self, identifier, config_entry_id):
        return next((d for d in self.devices if identifier in d.identifiers
                     and getattr(d, "config_entry_id", None) == config_entry_id), None)


def _with(device, device_id, identifiers):
    device.id = device_id
    device.identifiers = set(identifiers)
    return device


def test_before_2026_8_a_device_is_taken_from_the_entry_only():
    """A drive device shared by two entries keeps the other one."""
    reg = _Registry(new=False)
    device_link.remove_entry_device(reg, _with(_OldDevice({"a", "b"}), "d1", {("smart_sniffer", "x")}), "a")
    assert reg.calls == [("update", "d1", {"remove_config_entry_id": "a"})]


def test_from_2026_8_the_device_is_removed_without_the_deprecated_keyword():
    reg = _Registry(new=True)
    device_link.remove_entry_device(reg, _with(_NewDevice("a"), "d1", {("smart_sniffer", "x")}), "a")
    assert reg.calls == [("remove", "d1")]
    # Never another entry's device.
    reg = _Registry(new=True)
    device_link.remove_entry_device(reg, _with(_NewDevice("b"), "d2", {("smart_sniffer", "x")}), "a")
    assert reg.calls == []


def test_a_composite_device_removes_only_this_entrys_own_device():
    mine = _with(_NewDevice("a"), "split-a", {("smart_sniffer", "x")})
    theirs = _with(_NewDevice("b"), "split-b", {("smart_sniffer", "x")})
    reg = _Registry(new=True, devices=[theirs, mine])
    composite = _with(_NewDevice(None, composite={"a", "b"}), "old-id", {("smart_sniffer", "x")})
    device_link.remove_entry_device(reg, composite, "a")
    assert reg.calls == [("remove", "split-a")]


def test_devices_by_identifier_use_what_the_core_has():
    ident = ("smart_sniffer", "x")
    a = _with(_NewDevice("a"), "d-a", {ident})
    b = _with(_NewDevice("b"), "d-b", {ident})
    reg = _Registry(new=True, devices=[a, b])
    assert device_link.devices_with_identifier(reg, ident) == [a, b]
    assert reg.calls == []  # no async_get_device (deprecated from 2026.10)
    old = _with(_OldDevice({"a", "b"}), "d1", {ident})
    reg = _Registry(new=False, devices=[old])
    assert device_link.devices_with_identifier(reg, ident) == [old]
    assert device_link.devices_with_identifier(reg, ("smart_sniffer", "y")) == []


def test_no_deprecated_registry_call_outside_the_helpers():
    """The calls core removes in 2027.8 and 2027.10 are made in
    device_link.py only, each behind its capability check."""
    for path in sorted(_COMPONENT.glob("*.py")):
        if path.name == "device_link.py":
            continue
        text = path.read_text()
        assert "remove_config_entry_id" not in text, path.name
        assert "async_get_device(" not in text, path.name
        assert "device.config_entries" not in text, path.name


def test_the_installed_home_assistant_is_read_right(caplog):
    """Against the DeviceInfo of the Home Assistant installed here, when there
    is one: via_device_id from 2026.8, and no deprecation logged."""
    pytest.importorskip("homeassistant")
    from homeassistant.const import MAJOR_VERSION, MINOR_VERSION  # noqa: PLC0415
    from homeassistant.helpers.device_registry import DeviceInfo  # noqa: PLC0415

    with caplog.at_level("WARNING"):
        supported = device_link.supports_via_device_id(DeviceInfo)
    assert supported is ((MAJOR_VERSION, MINOR_VERSION) >= (2026, 8))
    assert "deprecated" not in caplog.text
