"""NVMe critical warning, one reason per bit (v1.4.0, #78, N1).

The temperature bit alone is a Maybe without "SMART overall status: FAILED";
every other bit is critical and keeps FAILED. Every reason starts "NVMe
critical warning" and ends with its bits in hex; three or more other bits
fold into one reason so the Attention Reasons state keeps under 255. HA-free.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.smart_sniffer import attention as att
from custom_components.smart_sniffer import panel_view

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "v140" / "nvme_samsung980_temp.json"
TEMP = "NVMe critical warning: temperature out of range in the last 24 hours, check cooling (0x02)"
TEMP_CRIT = "NVMe critical warning: temperature above critical in the last 24 hours, check cooling (0x02)"
FAILED = "SMART overall status: FAILED"


def _drive(cw: int, passed: bool | None = None, **log) -> dict:
    data = json.loads(FIXTURE.read_text())
    data["nvme_smart_health_information_log"]["critical_warning"] = cw
    data["nvme_smart_health_information_log"].update(log)
    data["smart_status"]["passed"] = (cw == 0) if passed is None else passed
    return {"smart_data": data}


def test_samsung_980_temperature_only_is_a_maybe_without_failed():
    drive = {"smart_data": json.loads(FIXTURE.read_text())}  # the #78 payload: cw 0x02, FAILED
    assert att.evaluate_attention(drive) == ("MAYBE", "warning", [TEMP], [])


def test_reliability_keeps_failed():
    assert att.evaluate_attention(_drive(0x04)) == (
        "YES", "critical", [FAILED, "NVMe critical warning: reliability degraded (0x04)"], [])


def test_temperature_with_another_bit():
    state, severity, reasons, _ = att.evaluate_attention(_drive(0x06))
    assert (state, severity) == ("YES", "critical")
    assert reasons == [FAILED, "NVMe critical warning: reliability degraded (0x04)", TEMP]


@pytest.mark.parametrize(("bit", "text"), [
    (0x01, "available spare below threshold"),
    (0x08, "read-only mode"),
    (0x10, "volatile memory backup failed"),
    (0x20, "persistent memory region read-only"),
    (0x40, "unknown bit"),
    (0x80, "unknown bit"),
])
def test_each_bit_has_its_reason(bit, text):
    state, _, reasons, _ = att.evaluate_attention(_drive(bit))
    assert state == "YES"
    assert reasons == [FAILED, f"NVMe critical warning: {text} (0x{bit:02x})"]


def test_three_bits_fold_into_one():
    reasons = att.evaluate_attention(_drive(0x8d))[2]
    assert reasons == [FAILED, "NVMe critical warning: spare, reliability, read-only, unknown 0x80 (0x8d)"]


def test_every_bit_fits_the_state():
    drive = _drive(0xFF, media_errors=1_234_567)
    state, _, reasons, accepted = att.evaluate_attention(drive)
    text = att.compose_reasons_text(state, reasons, accepted)
    assert len(text) <= att.MAX_STATE_LENGTH
    assert not text.endswith("...")  # nothing cut off
    assert reasons[0] == FAILED and TEMP in reasons
    assert any(r.startswith("NVMe media errors: 1234567") for r in reasons)


def test_every_bit_with_a_held_critical_temperature_fits_the_state():
    """The folded case with the longer temperature reason: every bit, the
    critical temperature held and media errors, with the hint."""
    drive = _drive(0xFF, media_errors=1_234_567)
    drive[att.HOLD_KEY] = {"nvme_temperature": True, "nvme_temp_critical": True, "pending_ecc": None}
    state, _, reasons, accepted = att.evaluate_attention(drive)
    text = att.compose_reasons_text(state, reasons, accepted)
    assert TEMP_CRIT in reasons
    assert len(text) <= att.MAX_STATE_LENGTH
    assert not text.endswith("...")


def test_both_temperature_reasons_say_to_check_cooling():
    for text in (att.NVME_TEMP_WARNING, att.NVME_TEMP_CRITICAL):
        assert text.startswith("NVMe critical warning: temperature")
        assert text.endswith(", check cooling (0x02)")


def test_every_reason_keeps_prefix_and_hex():
    for cw in range(1, 256):
        for reason in att.evaluate_attention(_drive(cw))[2]:
            if reason == FAILED:
                continue
            assert reason.startswith("NVMe critical warning")
            assert reason.endswith(")") and "(0x" in reason


def test_held_temperature_and_escalation():
    drive = _drive(0)
    drive[att.HOLD_KEY] = {"nvme_temperature": True, "nvme_temp_critical": False, "pending_ecc": None}
    assert att.evaluate_attention(drive) == ("MAYBE", "warning", [TEMP], [])
    drive[att.HOLD_KEY]["nvme_temp_critical"] = True
    assert att.evaluate_attention(drive) == ("YES", "critical", [TEMP_CRIT], [])
    # Escalated with the bit set now: still no FAILED for temperature alone.
    drive = _drive(0x02)
    drive[att.HOLD_KEY] = {"nvme_temp_critical": True}
    assert att.evaluate_attention(drive) == ("YES", "critical", [TEMP_CRIT], [])


def test_failed_without_any_bit_is_kept():
    assert att.evaluate_attention(_drive(0, passed=False))[2] == [FAILED]


def test_the_control_center_marks_the_critical_warning_row():
    for reason, mark, value in (
        (TEMP, "warn", "0x02"),
        (TEMP_CRIT, "crit", "0x02"),
        ("NVMe critical warning: reliability degraded (0x04)", "crit", "0x04"),
        ("NVMe critical warning: spare, reliability, read-only, unknown 0x80 (0x8d)", "crit", "0x8d"),
        ("NVMe critical warning: unknown bit (0x40)", "crit", "0x40"),
        ("NVMe critical warning flag set (0x02)", "crit", "0x02"),  # a stored 1.3.1 view
        # A view stored by a 1.4.0 draft build, before "check cooling".
        ("NVMe critical warning: temperature outside the drive's limits in the last 24 hours (0x02)",
         "warn", "0x02"),
        ("NVMe critical warning: temperature past the drive's critical limit in the last 24 hours (0x02)",
         "crit", "0x02"),
    ):
        found = panel_view.classify_reason(reason)
        assert found["key"] == "critical_warning" and found["mark"] == mark, reason
        assert found["value"] == value
    drive = _drive(0x02, passed=False)
    view = panel_view.drive_view(drive, panel_view.evaluate(dict(drive)))
    row = next(r for r in view["rows"] if r["key"] == "critical_warning")
    assert row["mark"] == "warn" and row["value"] == "0x02"
    drive = _drive(0x06, passed=False)
    view = panel_view.drive_view(drive, panel_view.evaluate(dict(drive)))
    row = next(r for r in view["rows"] if r["key"] == "critical_warning")
    assert row["mark"] == "crit"


# ── The Health FAILED badge follows the Health entity (v1.4.0 fix round) ───
# One rule, attention.smart_status_failed, for Attention's FAILED reason, the
# Health entity and the Control Center badge (panel_view.drive_view's
# health_failed): smartctl's FAILED with the temperature bit alone does not
# count; any other bit keeps it.


@pytest.mark.parametrize(("cw", "passed", "failed"), [
    (0x02, False, False),  # #78: the temperature warning alone
    (0x00, True, False),
    (0x04, False, True),   # reliability
    (0x06, False, True),   # temperature and reliability
    (0x01, False, True),   # spare
    (0x00, False, True),   # FAILED with no bit set still counts
])
def test_smart_status_failed_and_the_badge_agree(cw, passed, failed):
    drive = _drive(cw, passed)
    assert att.smart_status_failed(drive["smart_data"]) is failed
    verdict = {"state": "YES", "severity": "critical", "reasons": []}
    assert panel_view.drive_view(drive, verdict)["health_failed"] is failed


def test_a_held_critical_temperature_is_a_yes_without_the_badge():
    # The bench case on VM999: 0x02 with time past the critical limit held,
    # so the card is a Yes, yet the Health entity says OK and so does the card.
    drive = {"smart_data": json.loads(FIXTURE.read_text()),
             att.HOLD_KEY: {"nvme_temperature": True, "nvme_temp_critical": True, "pending_ecc": None}}
    state, severity, reasons, _ = att.evaluate_attention(drive)
    assert (state, reasons) == ("YES", [TEMP_CRIT])
    verdict = {"state": state, "severity": severity, "reasons": reasons}
    assert panel_view.drive_view(drive, verdict)["health_failed"] is False


def test_an_ata_failed_keeps_the_badge_and_a_passing_crucial_ecc_has_none():
    ata = {"smart_data": {"smart_status": {"passed": False},
                          "ata_smart_attributes": {"table": []}}}
    assert att.smart_status_failed(ata["smart_data"]) is True
    assert panel_view.drive_view(ata, {"state": "YES"})["health_failed"] is True
    mx500 = json.loads((FIXTURE.parent / "ata_crucial_mx500_flip.json").read_text())
    assert att.smart_status_failed(mx500) is False
    assert panel_view.drive_view({"smart_data": mx500}, {"state": "MAYBE"})["health_failed"] is False


def test_odd_payloads_are_not_failed():
    for smart in (None, [], {}, {"smart_status": "FAILED"}, {"smart_status": {}}):
        assert att.smart_status_failed(smart) is False
