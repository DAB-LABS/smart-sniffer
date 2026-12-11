"""The 24 h Attention hold (v1.4.0): attention.hold_update and hold_flags,
pure and HA-free. The NVMe temperature bit (#78), sustained heat through
critical_comp_time, and the Crucial/ATP ECC count that flips 0 and 1 (#82).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from custom_components.smart_sniffer import attention as att

V140 = Path(__file__).resolve().parent / "fixtures" / "v140"
T0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
DAY = timedelta(hours=24)
SECOND = timedelta(seconds=1)


def _nvme(cw: int = 0, comp: object = 0) -> dict:
    data = json.loads((V140 / "nvme_samsung980_temp.json").read_text())
    log = data["nvme_smart_health_information_log"]
    log["critical_warning"] = cw
    if comp is None:
        log.pop("critical_comp_time")
    else:
        log["critical_comp_time"] = comp
    return {"smart_data": data}


def _mx500(ecc: int) -> dict:
    data = json.loads((V140 / "ata_crucial_mx500_flip.json").read_text())
    for attr in data["ata_smart_attributes"]["table"]:
        if attr["id"] == 197:
            attr["raw"] = {"value": ecc, "string": str(ecc)}
    return {"smart_data": data}


def test_temperature_is_held_exactly_24_hours():
    record = att.hold_update(None, _nvme(0x02), T0)
    assert record["temp_seen"] == T0.isoformat()
    assert att.hold_flags(record, T0 + DAY - SECOND)["nvme_temperature"] is True
    assert att.hold_flags(record, T0 + DAY)["nvme_temperature"] is False
    # A poll without the bit keeps the time; one after 24 h drops it.
    record = att.hold_update(record, _nvme(0), T0 + DAY - SECOND)
    assert record["temp_seen"] == T0.isoformat()
    assert "temp_seen" not in att.hold_update(record, _nvme(0), T0 + DAY)


def test_each_new_warning_restarts_the_window():
    record = att.hold_update(None, _nvme(0x02), T0)
    record = att.hold_update(record, _nvme(0x02), T0 + timedelta(hours=20))
    assert att.hold_flags(record, T0 + timedelta(hours=43))["nvme_temperature"] is True


def test_critical_comp_time_escalates_on_the_third_reading():
    record = att.hold_update(None, _nvme(0, comp=0), T0)
    assert att.hold_flags(record, T0)["nvme_temp_critical"] is False
    record = att.hold_update(record, _nvme(0, comp=0), T0 + timedelta(minutes=1))
    assert att.hold_flags(record, T0)["nvme_temp_critical"] is False
    record = att.hold_update(record, _nvme(0x02, comp=5), T0 + timedelta(minutes=2))
    later = T0 + timedelta(minutes=2)
    assert att.hold_flags(record, later)["nvme_temp_critical"] is True
    assert att.hold_flags(record, later + DAY - SECOND)["nvme_temp_critical"] is True
    assert att.hold_flags(record, later + DAY)["nvme_temp_critical"] is False


def test_the_first_reading_is_a_baseline():
    record = att.hold_update(None, _nvme(0, comp=50), T0)
    assert record == {"crit_comp_time": 50}
    assert att.hold_flags(record, T0)["nvme_temp_critical"] is False


def test_a_missing_or_bad_value_does_not_escalate():
    record = att.hold_update(None, _nvme(0, comp=5), T0)
    for bad in (None, "9", -1, 7.5, True):
        after = att.hold_update(record, _nvme(0, comp=bad), T0 + timedelta(minutes=1))
        assert "crit_seen" not in after, bad
        assert after["crit_comp_time"] == 5
    # A drive that always reports 0 never escalates.
    record = None
    for minute in range(5):
        record = att.hold_update(record, _nvme(0x02, comp=0), T0 + timedelta(minutes=minute))
    assert att.hold_flags(record, T0 + timedelta(minutes=5))["nvme_temp_critical"] is False


def test_the_ecc_peak_is_kept_and_the_text_stays_the_same():
    record = None
    texts = []
    for minute, ecc in enumerate((1, 0, 1, 0, 0)):
        now = T0 + timedelta(minutes=minute)
        drive = _mx500(ecc)
        record = att.hold_update(record, drive, now)
        drive[att.HOLD_KEY] = att.hold_flags(record, now)
        state, _, reasons, _ = att.evaluate_attention(drive)
        texts.append((state, tuple(reasons)))
    assert set(texts) == {("MAYBE", ("Current Pending ECC Count: 1 (expected 0; held 24 h)",))}
    record = att.hold_update(record, _mx500(3), T0 + timedelta(hours=1))
    assert record["ecc_peak"] == 3
    record = att.hold_update(record, _mx500(1), T0 + timedelta(hours=2))
    assert record["ecc_peak"] == 3  # the peak of the window, not the last reading
    flags = att.hold_flags(record, T0 + timedelta(hours=2) + DAY)
    assert flags["pending_ecc"] is None
    assert att.hold_update(record, _mx500(0), T0 + timedelta(hours=2) + DAY) == {}


def test_a_new_window_starts_from_the_new_reading():
    record = att.hold_update(None, _mx500(5), T0)
    record = att.hold_update(record, _mx500(1), T0 + DAY)
    assert record["ecc_peak"] == 1


def test_the_record_is_not_changed_in_place():
    record = {"temp_seen": T0.isoformat()}
    att.hold_update(record, _nvme(0x02), T0 + timedelta(hours=1))
    assert record == {"temp_seen": T0.isoformat()}


def test_unreadable_records_are_harmless():
    for record in (None, {}, {"temp_seen": "yesterday"}, {"temp_seen": "2026-12-10T12:00:00"},
                   {"ecc_peak": "3", "ecc_seen": T0.isoformat()}, "junk"):
        flags = att.hold_flags(record, T0)
        assert flags == {"nvme_temperature": False, "nvme_temp_critical": False, "pending_ecc": None}
    assert att.hold_update({"temp_seen": "yesterday"}, _mx500(0), T0) == {}


def test_a_drive_with_nothing_to_hold_has_an_empty_record():
    assert att.hold_update(None, _mx500(0), T0) == {}
    assert att.hold_flags({}, T0)["pending_ecc"] is None
