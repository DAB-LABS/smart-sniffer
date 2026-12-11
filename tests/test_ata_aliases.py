"""ATA attributes under a family's own name (v1.4.0, #82).

The (ID, name) alias table in attention.py, the catalogue test against
smartmontools' drivedb.h 7.2 to 7.5 (tools/drivedb_names.py writes the name
lists in tests/fixtures/drivedb), and what the aliases change: Attention, the
readings, the threshold form, the curated sensors, the entity plan and the
Control Center rows. HA-free.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from custom_components.smart_sniffer import attention as att
from custom_components.smart_sniffer import extract, panel_view

FIXTURES = Path(__file__).resolve().parent / "fixtures"
DRIVEDB = FIXTURES / "drivedb"
VERSIONS = ("7.2", "7.3", "7.4", "7.5")
IDS = (5, 187, 197, 198)


def _load(name: str) -> dict:
    return {"smart_data": json.loads((FIXTURES / "v140" / f"{name}.json").read_text())}


def _set(drive: dict, attr_id: int, raw: int, string: str | None = None) -> None:
    for attr in drive["smart_data"]["ata_smart_attributes"]["table"]:
        if attr["id"] == attr_id:
            attr["raw"] = {"value": raw, "string": str(raw) if string is None else string}
            return
    raise KeyError(attr_id)


def _names(version: str) -> set[tuple[int, str]]:
    rows = json.loads((DRIVEDB / f"names-{version}.json").read_text())
    return {(r["id"], r["name"]) for r in rows}


# --- the catalogue --------------------------------------------------------------


@pytest.mark.parametrize("version", VERSIONS)
def test_every_drivedb_name_at_the_four_ids_is_classified(version):
    """Every name smartctl can print at 5, 187, 197 and 198 is in the name
    maps (matched as in 1.3.1), an alias, or excluded on purpose."""
    names = _names(version)
    assert {i for i, _ in names} == set(IDS)
    unclassified = sorted(
        (i, n) for i, n in names
        if n not in att._CRITICAL_ATA and n not in att._WARNING_ATA
        and (i, n) not in att.ATA_ALIASES and (i, n) not in att.ATA_ALIAS_EXCLUDED
    )
    assert unclassified == []


def test_the_catalogue_covers_each_alias_and_exclusion():
    """Nothing in the tables that no drivedb version names (a typo would
    never match)."""
    every = set().union(*(_names(v) for v in VERSIONS))
    assert set(att.ATA_ALIASES) <= every
    assert att.ATA_ALIAS_EXCLUDED <= every
    assert not set(att.ATA_ALIASES) & att.ATA_ALIAS_EXCLUDED


def test_the_name_lists_are_the_releases_named():
    """names-7.5 has the 7.5-only names the plan lists; 7.2 has Not_In_Use at 5."""
    assert (5, "Realloc_Flash_Blocks_Ct") in _names("7.5")
    assert (5, "Realloc_Flash_Blocks_Ct") not in _names("7.4")
    assert (187, "Reported_Uncorr_Errors") in _names("7.5")
    assert (198, "Offline_UErr_Media_Scan") in _names("7.5")
    assert (5, "New_Bad_Blk_Cnt") in _names("7.3") and (5, "New_Bad_Blk_Cnt") not in _names("7.2")
    assert (5, "Not_In_Use") in _names("7.2")
    assert (198, "Offline_Scan_UNC_SectCt") in _names("7.2")


def test_existing_labels_are_kept():
    """Thresholds are stored by label: an alias brings no new label except the
    ECC count."""
    alias_labels = {label for label, _sev, _packed in att.ATA_ALIASES.values()}
    known = set(att._CRITICAL_ATA.values()) | set(att._WARNING_ATA.values())
    assert alias_labels - known == {att.LABEL_PENDING_ECC}
    assert att.ATA_ALIASES[(197, "Current_Pending_ECC_Cnt")][1] == att.SEVERITY_WARNING
    assert all(sev == att.SEVERITY_CRITICAL for (key, (_l, sev, _p)) in att.ATA_ALIASES.items()
               if key != (197, "Current_Pending_ECC_Cnt"))


# --- Crucial BX500 (#82) ---------------------------------------------------------


def test_bx500_at_zero_is_no():
    drive = _load("ata_crucial_bx500")
    assert att.evaluate_attention(drive) == ("NO", "none", [], [])


def test_bx500_reallocated_nand_blocks_is_yes():
    drive = _load("ata_crucial_bx500")
    _set(drive, 5, 3)
    state, severity, reasons, _ = att.evaluate_attention(drive)
    assert (state, severity) == ("YES", "critical")
    assert reasons == ["Reallocated Sector Count: 3 (expected 0)"]


def test_bx500_pending_ecc_is_a_maybe():
    drive = _load("ata_crucial_bx500")
    _set(drive, 197, 1)
    assert att.evaluate_attention(drive) == (
        "MAYBE", "warning", ["Current Pending ECC Count: 1 (expected 0)"], [])
    # With the hold the coordinator keeps, the text says so and stays the
    # same when the counter reads 0 again.
    drive[att.HOLD_KEY] = {"pending_ecc": 1}
    held = att.evaluate_attention(drive)
    assert held[:3] == ("MAYBE", "warning", ["Current Pending ECC Count: 1 (expected 0; held 24 h)"])
    _set(drive, 197, 0)
    assert att.evaluate_attention(drive) == held


def test_bx500_both_counters():
    drive = _load("ata_crucial_bx500")
    _set(drive, 5, 3)
    _set(drive, 197, 2)
    state, _, reasons, _ = att.evaluate_attention(drive)
    assert state == "YES"
    assert reasons == ["Reallocated Sector Count: 3 (expected 0)",
                       "Current Pending ECC Count: 2 (expected 0)"]


def test_a_threshold_of_1_accepts_a_flipping_mx500():
    drive = _load("ata_crucial_mx500_flip")
    limits = {att.LABEL_PENDING_ECC: 1}
    assert att.evaluate_attention(drive, limits) == (
        "NO", "none", [], ["Current Pending ECC Count: 1 (accepted 1)"])
    drive[att.HOLD_KEY] = {"pending_ecc": 1}
    _set(drive, 197, 0)
    assert att.evaluate_attention(drive, limits)[0] == "NO"
    _set(drive, 197, 2)
    state, _, reasons, _ = att.evaluate_attention(drive, limits)
    assert state == "MAYBE" and reasons == ["Current Pending ECC Count: 2 (your limit 1; held 24 h)"]


def test_bx500_readings_and_form():
    drive = _load("ata_crucial_bx500")
    _set(drive, 5, 3)
    _set(drive, 197, 1)
    readings = att.current_readings(drive)
    assert readings["Reallocated Sector Count"] == 3
    assert readings[att.LABEL_PENDING_ECC] == 1
    assert "Current Pending Sector Count" not in readings
    assert att.LABEL_PENDING_ECC in att.labels_for_drive(drive)
    # A drive without that counter keeps the form it had.
    assert att.LABEL_PENDING_ECC not in att.labels_for_drive(_load("ata_samsung_183"))
    assert att.LABEL_PENDING_ECC in att.threshold_labels()


def test_bx500_curated_sensors_read_the_aliases():
    drive = _load("ata_crucial_bx500")
    _set(drive, 5, 3)
    _set(drive, 197, 1)
    assert extract._extract_attribute(drive, "reallocated_sector_count") == 3
    assert extract._extract_attribute(drive, "current_pending_sector_count") == 1
    # 187 keeps its names only (review Low 9).
    assert extract._extract_attribute(drive, "reported_uncorrectable_errors") == 0
    assert att.pending_is_ecc(drive)
    assert not att.pending_is_ecc(_load("ata_samsung_183"))


def test_bx500_rows_in_the_control_center():
    drive = _load("ata_crucial_bx500")
    _set(drive, 5, 3)
    _set(drive, 197, 1)
    verdict = panel_view.evaluate(copy.deepcopy(drive))
    view = panel_view.drive_view(drive, verdict)
    rows = {r["key"]: r for r in view["rows"]}
    assert rows["reallocated"]["value"] == "3" and rows["reallocated"]["mark"] == "crit"
    assert rows["pending"]["value"] == "1" and rows["pending"]["mark"] == "warn"
    held = panel_view.classify_reason("Current Pending ECC Count: 1 (expected 0; held 24 h)")
    assert held == {"key": "pending", "mark": "warn", "expect": "expected 0, held 24 h", "value": "1"}


# --- names that must never alert -----------------------------------------------


def test_ocz_runtime_bad_block_alerts_but_its_other_counters_do_not():
    drive = _load("ata_ocz_barefoot3")
    # 197 Total_Unc_Read_Failures 7, 198 Host_Reads_GiB 4321, 187 Total_Unc_NAND_Reads 3
    assert att.evaluate_attention(drive)[0] == "NO"
    _set(drive, 5, 2)
    assert att.evaluate_attention(drive)[2] == ["Reallocated Sector Count: 2 (expected 0)"]


def test_samsung_183_runtime_bad_block_is_not_attribute_5():
    assert att.evaluate_attention(_load("ata_samsung_183"))[0] == "NO"


def test_sandisk_retried_blocks_are_not_reallocations():
    drive = _load("ata_sandisk_cs1k")
    assert att.evaluate_attention(drive)[0] == "NO"
    assert extract._extract_attribute(drive, "reallocated_sector_count") is None


@pytest.mark.parametrize(("attr_id", "name"), sorted(att.ATA_ALIAS_EXCLUDED))
def test_no_excluded_name_alerts(attr_id, name, drive, add_ata_attr):
    payload = drive("ata_healthy")
    payload["smart_data"]["ata_smart_attributes"]["table"] = [
        a for a in payload["smart_data"]["ata_smart_attributes"]["table"] if a["id"] != attr_id
    ]
    add_ata_attr(payload, attr_id, name, 9)
    assert att.evaluate_attention(payload)[0] == "NO", name


def test_seagate_187_uncorrectable_ecc_is_not_counted(drive, add_ata_attr):
    payload = drive("ata_healthy")
    payload["smart_data"]["ata_smart_attributes"]["table"] = [
        a for a in payload["smart_data"]["ata_smart_attributes"]["table"] if a["id"] != 187
    ]
    add_ata_attr(payload, 187, "Uncorrectable_ECC_Ct", 4)
    assert att.evaluate_attention(payload)[0] == "NO"


# --- packed values -------------------------------------------------------------


def test_sandforce_198_reads_the_leading_figure():
    drive = _load("ata_sandforce_198_packed")
    # raw.value is 5 << 24 (two counters packed); raw.string "0/5" leads with 0.
    assert att.evaluate_attention(drive)[0] == "NO"
    _set(drive, 198, (3 << 24) | 7, "3/7")
    assert att.evaluate_attention(drive)[2] == ["Offline Uncorrectable Errors: 3 (expected 0)"]
    assert att.current_readings(drive)["Offline Uncorrectable Errors"] == 3


def test_an_unpacked_alias_reads_raw_value(drive, add_ata_attr):
    payload = drive("ata_healthy")
    payload["smart_data"]["ata_smart_attributes"]["table"] = [
        a for a in payload["smart_data"]["ata_smart_attributes"]["table"] if a["id"] != 198
    ]
    add_ata_attr(payload, 198, "Uncor_Read_Error_Ct", 70000)
    assert att.current_readings(payload)["Offline Uncorrectable Errors"] == 70000


def test_an_alias_on_another_id_is_not_matched(drive, add_ata_attr):
    payload = drive("ata_healthy")
    add_ata_attr(payload, 183, "Reallocate_NAND_Blk_Cnt", 9)
    add_ata_attr(payload, 199, "Pending_Sector_Count", 9)
    assert att.evaluate_attention(payload)[0] == "NO"


@pytest.mark.parametrize("name", [
    "ata_healthy", "ata_reallocated", "ata_sandforce_force_gt", "ata_skhynix",
])
def test_name_map_rows_read_exactly_as_before(name, drive):
    """Every existing ATA fixture: the resolver gives what 1.3.1 gave (the
    golden tests cover the full set; this one names the shapes)."""
    payload = drive(name)
    for attr in payload["smart_data"]["ata_smart_attributes"]["table"]:
        match = att.ata_match(attr)
        if match:
            assert not match[2], attr["name"]  # never an alias on these drives


def test_bx500_entity_plan_keeps_its_diagnostic_rows_and_gains_two_sensors():
    """_covered_rows stays name-based: smart_attr_5 and smart_attr_197 stay
    (disabled diagnostics), and the two curated sensors appear."""
    from custom_components.smart_sniffer import entity_plan as ep

    drive = _load("ata_crucial_bx500")
    data = {"d1": drive}
    keys = {s.unique_id.split("d1_", 1)[1] for s in ep.sensor_specs(data, "E", [], {})
            if s.device == "d1"}
    assert {"reallocated_sector_count", "current_pending_sector_count"} <= keys
    assert {"smart_attr_5", "smart_attr_197"} <= keys
    # ...and they read the family's counters (unknown before 1.4.0).
    assert extract._extract_attribute(drive, "reallocated_sector_count") == 0
    assert extract._extract_attribute(drive, "current_pending_sector_count") == 0
