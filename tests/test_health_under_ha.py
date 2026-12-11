"""The Health binary sensor's rule (binary_sensor._evaluate_health), v1.4.0:
an NVMe temperature warning alone is not a problem (#78, owner Q1); every
other critical warning bit is. ATA counters go through Attention's resolver,
critical labels only, so SK hynix Retired_Block_Count (#27) and the Crucial
names (#82) count and the Crucial/ATP ECC count never does. Skipped without
Home Assistant (the module imports it)."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")

binary = importlib.import_module("custom_components.smart_sniffer.binary_sensor")

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _smart(path: str) -> dict:
    return json.loads((FIXTURES / path).read_text())


def _set(smart: dict, attr_id: int, raw: int) -> dict:
    for attr in smart["ata_smart_attributes"]["table"]:
        if attr["id"] == attr_id:
            attr["raw"] = {"value": raw, "string": str(raw)}
    return {"smart_data": smart}


def _nvme(cw: int, passed: bool) -> dict:
    smart = _smart("v140/nvme_samsung980_temp.json")
    smart["nvme_smart_health_information_log"]["critical_warning"] = cw
    smart["smart_status"]["passed"] = passed
    return {"smart_data": smart}


def test_sk_hynix_retired_blocks_are_a_problem():
    assert binary._evaluate_health(_set(_smart("ata_skhynix.json"), 5, 0)) is True
    assert binary._evaluate_health(_set(_smart("ata_skhynix.json"), 5, 2)) is False


def test_temperature_alone_is_not_a_problem():
    assert binary._evaluate_health(_nvme(0x02, passed=False)) is True
    assert binary._evaluate_health(_nvme(0x00, passed=True)) is True


@pytest.mark.parametrize("cw", [0x01, 0x04, 0x06, 0x08, 0x10, 0x20, 0x40, 0x80, 0xFF])
def test_every_other_bit_is_a_problem(cw):
    assert binary._evaluate_health(_nvme(cw, passed=False)) is False
    assert binary._evaluate_health(_nvme(cw, passed=True)) is False


def test_failed_without_a_bit_is_still_a_problem():
    assert binary._evaluate_health(_nvme(0, passed=False)) is False


def test_crucial_names():
    bx = lambda r5, r197: _set(_set(_smart("v140/ata_crucial_bx500.json"), 5, r5)["smart_data"], 197, r197)  # noqa: E731
    assert binary._evaluate_health(bx(0, 0)) is True
    assert binary._evaluate_health(bx(3, 0)) is False
    assert binary._evaluate_health(bx(0, 1)) is True  # the ECC count is a warning
    assert binary._evaluate_health(bx(0, 9)) is True


def test_excluded_names_and_events():
    assert binary._evaluate_health({"smart_data": _smart("v140/ata_ocz_barefoot3.json")}) is True
    assert binary._evaluate_health({"smart_data": _smart("v140/ata_sandisk_cs1k.json")}) is True
    assert binary._evaluate_health({"smart_data": _smart("v140/ata_samsung_183.json")}) is True
    healthy = _smart("ata_healthy.json")
    names = {a["name"] for a in healthy["ata_smart_attributes"]["table"]}
    if "Reallocated_Event_Count" in names:
        for attr in healthy["ata_smart_attributes"]["table"]:
            if attr["name"] == "Reallocated_Event_Count":
                attr["raw"] = {"value": 1, "string": "1"}
        assert binary._evaluate_health({"smart_data": healthy}) is False


def test_the_packed_sandforce_198():
    smart = _smart("v140/ata_sandforce_198_packed.json")
    assert binary._evaluate_health({"smart_data": smart}) is True  # "0/5": no sectors
