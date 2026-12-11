"""SMART attention evaluation — shared module.

Contains all severity classification logic so it can be imported by both
sensor.py / binary_sensor.py (to expose state as entity attributes) and
coordinator.py (to fire persistent notifications on state transitions)
without creating a circular dependency.

Attention states
----------------
  STATE_YES          Critical — data integrity at risk. Back up immediately.
  STATE_MAYBE        Warning — early degradation signal. Plan replacement.
  STATE_NO           All monitored indicators clear.
  STATE_UNSUPPORTED  Drive returned no usable SMART data (e.g., USB bridge
                     blocking SMART passthrough). Monitoring is not possible.

Severity constants (used in attributes and notification formatting)
-------------------------------------------------------------------
  SEVERITY_CRITICAL   Maps to STATE_YES.
  SEVERITY_WARNING    Maps to STATE_MAYBE.
  SEVERITY_NONE       Maps to STATE_NO.

Vendor-specific attribute handling
-----------------------------------
Seagate and some other vendors pack compound data into the raw 48-bit value
for certain ATA attributes.  The most common case is attribute 188
(Command_Timeout) where the full raw value can appear as hundreds of
billions when the actual timeout count is only in the lower bytes.

References:
  - Backblaze Hard Drive Stats methodology
  - smartmontools wiki on vendor-specific raw values
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any

from .devstat import devstat_gap_readings, effective_devstat, with_devstat_suffix

_LOGGER = logging.getLogger(__name__)

# --- Attention states (the sensor's primary state value) ---
STATE_YES         = "YES"
STATE_MAYBE       = "MAYBE"
STATE_NO          = "NO"
STATE_UNSUPPORTED = "UNSUPPORTED"

# All valid states for HA enum device_class registration.
ATTENTION_STATES: list[str] = [STATE_NO, STATE_MAYBE, STATE_YES, STATE_UNSUPPORTED]

# --- Severity constants (used in attributes and notifications) ---
SEVERITY_CRITICAL = "critical"
SEVERITY_WARNING  = "warning"
SEVERITY_NONE     = "none"


# ---------------------------------------------------------------------------
# ATA attribute classification tables
# ---------------------------------------------------------------------------
# Key → human-readable label for the reasons list.
# Multiple name variants for the same logical attribute are deduplicated.

# CRITICAL: any non-zero value = data integrity at risk.
_CRITICAL_ATA: dict[str, str] = {
    "Reallocated_Sector_Ct":     "Reallocated Sector Count",
    # SK Hynix SATA SSDs name attribute 5 Retired_Block_Count. Same meaning,
    # same severity. Without this the most predictive attribute we track was
    # invisible on those drives. Found in a dump from @jackeichen (#27).
    "Retired_Block_Count":       "Reallocated Sector Count",
    "Current_Pending_Sector":    "Current Pending Sector Count",
    "Current_Pending_Sector_Ct": "Current Pending Sector Count",
    "Total_Pending_Sectors":     "Current Pending Sector Count",
    "Offline_Uncorrectable":     "Offline Uncorrectable Errors",
    "Reported_Uncorrect":        "Reported Uncorrectable Errors",
    "Uncorrectable_Error_Cnt":   "Uncorrectable Error Count",
    "Total_Offl_Uncorrectabl":   "Total Offline Uncorrectable",
}

# WARNING: non-zero = monitor and plan replacement.
_WARNING_ATA: dict[str, str] = {
    "Reallocated_Event_Count": "Reallocated Event Count",
    "Spin_Retry_Count":        "Spin Retry Count",
    "Command_Timeout":         "Command Timeout",
}

# ---------------------------------------------------------------------------
# (ID, name) aliases (v1.4.0, #82)
# ---------------------------------------------------------------------------
# Some families name the attributes above their own way: Crucial/Micron call
# ID 5 Reallocate_NAND_Blk_Cnt and ID 197 Current_Pending_ECC_Cnt. The names
# in _CRITICAL_ATA / _WARNING_ATA match anywhere, exactly as in 1.3.1. These
# match only on their own ID, so a name another family uses elsewhere (Samsung
# 183 Runtime_Bad_Block) stays out.
#
# Built from smartmontools' drivedb.h 7.2 to 7.5 (tools/drivedb_names.py; the
# catalogue test, tests/test_ata_aliases.py, fails on any name at these IDs
# that is neither here, in the name maps, nor in ATA_ALIAS_EXCLUDED).
#
# (id, name) -> (label, severity, packed). A packed value is read as its
# leading figure in raw.string when raw.value is above 0xFFFF, as the panel
# reads it. The name maps keep reading raw.value, as in 1.3.1.

# Crucial/Micron and ATP 197: drivedb notes "MX500: May flip 0 <> 1" (ticket
# #1227). A warning, held 24 h (hold_update), never a Health problem, with a
# label of its own so a threshold of 1 can accept a drive that flips.
LABEL_PENDING_ECC = "Current Pending ECC Count"

ATA_ALIASES: dict[tuple[int, str], tuple[str, str, bool]] = {
    (5, "Reallocate_NAND_Blk_Cnt"): ("Reallocated Sector Count", SEVERITY_CRITICAL, False),
    (5, "Reallocated_Block_Count"): ("Reallocated Sector Count", SEVERITY_CRITICAL, False),
    (5, "Runtime_Bad_Block"):       ("Reallocated Sector Count", SEVERITY_CRITICAL, False),
    (5, "Later_Bad_Block"):         ("Reallocated Sector Count", SEVERITY_CRITICAL, False),
    (5, "New_Bad_Blk_Cnt"):         ("Reallocated Sector Count", SEVERITY_CRITICAL, False),
    (5, "Realloc_Flash_Blocks_Ct"): ("Reallocated Sector Count", SEVERITY_CRITICAL, True),
    (197, "Pending_Sector_Count"):    ("Current Pending Sector Count", SEVERITY_CRITICAL, False),
    (197, "Current_Pending_ECC_Cnt"): (LABEL_PENDING_ECC, SEVERITY_WARNING, False),
    (198, "Uncor_Read_Error_Ct"):     ("Offline Uncorrectable Errors", SEVERITY_CRITICAL, False),
    (198, "Offline_UErr_Media_Scan"): ("Offline Uncorrectable Errors", SEVERITY_CRITICAL, False),
    (198, "Uncorrectable_Sector_Ct"): ("Offline Uncorrectable Errors", SEVERITY_CRITICAL, True),
    (198, "Offline_Scan_UNC_SectCt"): ("Offline Uncorrectable Errors", SEVERITY_CRITICAL, False),
    (187, "Reported_Uncorr_Errors"):  ("Reported Uncorrectable Errors", SEVERITY_CRITICAL, False),
    (187, "Reported_UE_Counts"):      ("Reported Uncorrectable Errors", SEVERITY_CRITICAL, False),
}

# drivedb names at those IDs that count something else, or nothing.
ATA_ALIAS_EXCLUDED: frozenset[tuple[int, str]] = frozenset({
    (5, "Retried_Blk_Ct"),            # SanDisk CS1K: retries, not reallocations
    (5, "Not_In_Use"),
    (197, "ECC_Error_Count"),         # ECC events, not pending sectors
    (197, "Total_Unc_Read_Failures"),  # OCZ/Indilinx: cumulative read failures
    (197, "Read_Failure_Blk_Ct"),
    (197, "Not_In_Use"),
    (198, "Host_Reads_GiB"),          # OCZ/Indilinx: volume counters
    (198, "Read_Sectors_Tot_Ct"),
    (198, "Not_In_Use"),
    (187, "Uncorrectable_ECC_Ct"),    # Seagate SSD: unclear what it counts
    (187, "Total_Unc_NAND_Reads"),
    (187, "Unknown_JMF_Attribute"),
})


def ata_match(attr: dict[str, Any]) -> tuple[str, str, bool] | None:
    """(label, severity, alias) for an ATA attribute row, or None.

    The name maps first, name anywhere, exactly as in 1.3.1; then the
    (ID, name) aliases.
    """
    name = attr.get("name", "")
    label = _CRITICAL_ATA.get(name)
    if label:
        return label, SEVERITY_CRITICAL, False
    label = _WARNING_ATA.get(name)
    if label:
        return label, SEVERITY_WARNING, False
    attr_id = attr.get("id")
    if isinstance(attr_id, int) and not isinstance(attr_id, bool):
        alias = ATA_ALIASES.get((attr_id, name))
        if alias:
            return alias[0], alias[1], True
    return None


def decode_packed(raw: Any) -> int | None:
    """A raw value as a count: the leading figure of raw.string when
    raw.value is above 0xFFFF (two counters packed in one), else raw.value."""
    if not isinstance(raw, dict):
        return None
    value = raw.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = int(value)
    if value > 0xFFFF:
        match = re.match(r"\s*(\d+)", str(raw.get("string") or ""))
        if match:
            return int(match.group(1))
    return value


def ata_count(attr: dict[str, Any], alias: bool) -> int | None:
    """The count an attribute row holds, as Attention reads it: an alias
    marked packed through decode_packed, a name-map row as in 1.3.1."""
    raw = attr.get("raw", {})
    raw_value = raw.get("value", 0) if isinstance(raw, dict) else 0
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        return None
    if alias:
        packed = ATA_ALIASES.get((attr.get("id"), attr.get("name", "")), ("", "", False))[2]
        if packed:
            return decode_packed(raw)
        return int(raw_value)
    return _decode_ata_raw(attr.get("name", ""), int(raw_value))


def pending_is_ecc(drive_data: dict[str, Any]) -> bool:
    """Whether the drive's 197 is the Crucial/ATP ECC count (a warning), so
    its Current Pending Sector Count sensor shows the warning icon."""
    table = (coerce_smart_data(drive_data).get("ata_smart_attributes") or {}).get("table") or []
    found = None
    for attr in table:
        if not isinstance(attr, dict):
            continue
        match = ata_match(attr)
        if match and match[0] in (_CRITICAL_ATA["Current_Pending_Sector"], LABEL_PENDING_ECC):
            found = match[0]
            break
    return found == LABEL_PENDING_ECC


# Command_Timeout uses a threshold instead of zero-tolerance.  Low counts
# (1-100) are common on healthy drives from USB sleep/wake cycles, SATA
# power management (ALPM), and NCQ reordering.  Backblaze data shows 84%
# of drives accumulate non-zero Command_Timeout over their lifetime.
# Counts above this threshold suggest real controller or interconnect issues.
_COMMAND_TIMEOUT_WARN_THRESHOLD = 100

# WARNING: SSD wear leveling -- percentage of rated life consumed.
# ATA normalized VALUE is "life remaining" (100 = new, 0 = worn); we
# invert to "percentage used" and warn at >= 90%.  Matches the NVMe
# percentage_used threshold.
_ATA_WEAR_NAMES: set[str] = {
    "Wear_Leveling_Count",
    # Not Wear_Range_Delta: block wear spread, not life remaining (GH #55).
    # Keep in step with ATA_NAME_MAP["wear_leveling_count"] in sensor.py.
    "Media_Wearout_Indicator",
    "SSD_Life_Left",
    "Remaining_Lifetime_Perc",
    "Percent_Lifetime_Remain",
    "Perc_Rated_Life_Remain",
    "Percent_Life_Remaining",
}
_ATA_WEAR_WARN_THRESHOLD = 90  # percentage used


def is_dead_wear_attr(attr: dict[str, Any]) -> bool:
    """True when a wear-named ATA row is not a gauge and must be skipped.

    A drive smartctl does not recognise gets the default attribute names, so a
    row that is not a life gauge can arrive called Wear_Leveling_Count or
    Media_Wearout_Indicator. The SandForce Corsair Force GT SSD in GH #55 does
    this: 177 and 233 read value 0, worst 0, thresh 0 and flags 0, and taking
    them as "0 % life left" showed a new drive as 100 % used. A real gauge
    carries flags even when worn out (Samsung 177 is 0x0013 at value 1), so
    all four at zero means no reading. Every field must be present and an
    integer 0; a missing key is not zero and keeps today's behaviour.
    """
    flags = attr.get("flags")
    flags_value = flags.get("value") if isinstance(flags, dict) else None
    fields = (attr.get("value"), attr.get("worst"), attr.get("thresh"), flags_value)
    return all(
        isinstance(f, int) and not isinstance(f, bool) and f == 0 for f in fields
    )


# WD's Marvell-based SATA SSDs (WD Blue 3D, WD Red SA500, WD Blue SA510, WD
# Green; drivedb family "WD Blue / Red / Green SSDs") count attribute 230
# Media_Wearout_Indicator UP: its normalized value is percent of life used,
# not life remaining. Inverting it showed a near-new WD Red SA500 as 99 % used
# and raised an SSD wear warning (GH #63). Matched on smartctl's drivedb
# family string, so a drive smartctl does not recognise keeps the usual rule.
WD_COUNT_UP_WEAR_FAMILY = "WD Blue / Red / Green SSDs"
_WD_WEAR_ATTR_ID = 230
_WD_AVG_PE_NAME = "Average_PE_Cycles_TLC"  # attribute 173 on this family
# Cross-check rating: a conservative TLC endurance in program/erase cycles.
# Only used to tell "about new" from "heavily worn", never shown as a value.
_WD_ASSUMED_PE_RATING = 1000


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _wd_average_pe(table: list[dict[str, Any]]) -> int | None:
    """Average_PE_Cycles_TLC's raw count, or None when absent or not a count."""
    for attr in table:
        if isinstance(attr, dict) and attr.get("name") == _WD_AVG_PE_NAME:
            raw = attr.get("raw")
            value = raw.get("value") if isinstance(raw, dict) else None
            if _is_int(value) and 0 <= value <= 0xFFFFFFFF:
                return value
            return None
    return None


def ata_wear_used(
    attr: dict[str, Any],
    smart_data: dict[str, Any],
    devstat: dict[str, Any] | None = None,
) -> tuple[int | None, str | None]:
    """Percent of rated life used from one usable wear-named ATA row.

    Returns ``(percent_used, note)``. ``percent_used`` is None when the drive
    gives no trustworthy reading; ``note`` says why, or where a value came
    from when it is not the row itself.

    Every family but one: the normalized value is life remaining, inverted.

    WD Blue / Red / Green SSDs, attribute 230 (GH #63):
      1. Device Statistics "Percentage Used Endurance Indicator" when the
         merged readings hold it: the standard, vendor-neutral source.
      2. Else 230's normalized value, as percent used (no inversion),
         cross-checked against Average_PE_Cycles_TLC (173) at an assumed
         1000-cycle rating. If they disagree badly (230 under 10 % while the
         cycles imply 50 % or more, or 230 over 90 % while they imply under
         10 %) neither is trusted: the reading is unknown, so no wear warning.
    """
    normalized = attr.get("value")
    if not _is_int(normalized):
        return None, None

    if not (
        smart_data.get("model_family") == WD_COUNT_UP_WEAR_FAMILY
        and attr.get("id") == _WD_WEAR_ATTR_ID
    ):
        return max(0, 100 - normalized), None

    wear_from_devstat = (devstat or {}).get("wear_used")
    if _is_int(wear_from_devstat) and wear_from_devstat >= 0:
        return wear_from_devstat, "from device statistics"

    used = max(0, normalized)
    table = (smart_data.get("ata_smart_attributes") or {}).get("table") or []
    avg_pe = _wd_average_pe(table)
    if avg_pe is None:
        return used, None
    implied = avg_pe * 100 // _WD_ASSUMED_PE_RATING
    if (used < 10 and implied >= 50) or (used > 90 and implied < 10):
        return None, (
            f"wear unknown: attribute 230 reads {used}% used but average P/E "
            f"cycles ({avg_pe}) suggest about {implied}%"
        )
    return used, None


def ata_wear_note(drive_data: dict[str, Any]) -> str | None:
    """The note for the wear reading the Wear Level sensor shows, or None."""
    smart_data = coerce_smart_data(drive_data)
    table = (smart_data.get("ata_smart_attributes") or {}).get("table") or []
    for attr in table:
        if isinstance(attr, dict) and attr.get("name", "") in _ATA_WEAR_NAMES:
            if is_dead_wear_attr(attr):
                continue
            return ata_wear_used(attr, smart_data, effective_devstat(drive_data))[1]
    return None

# NVMe available_spare warning tier. The drive's own available_spare_threshold
# is a separate, non-configurable critical check; this is the earlier heads-up.
_NVME_SPARE_WARN_BELOW = 20  # percent remaining


# ---------------------------------------------------------------------------
# Configurable thresholds (#36)
# ---------------------------------------------------------------------------
# Thresholds are keyed by the human-readable LABEL, not the raw smartctl
# attribute name, because one logical attribute arrives under several vendor
# names: Reallocated_Sector_Ct and SK Hynix's Retired_Block_Count both map to
# "Reallocated Sector Count" (#27). Keying on the label means one stored value
# covers every alias and reads the same as the UI shows it.
#
# The ATA labels are derived from _CRITICAL_ATA and _WARNING_ATA at runtime, so
# there is no second copy to drift. Only the three labels that have no entry in
# those dicts are named here.
LABEL_SSD_WEAR = "SSD Wear Percent Used"
LABEL_NVME_MEDIA_ERRORS = "NVMe Media Errors"
LABEL_NVME_SPARE_WARN = "NVMe Spare Warn Below"

# NVMe health counters are 128-bit little-endian. When one exceeds 64 bits
# smartctl emits the number as a float plus "<key>_s" (the digits) and
# "<key>_le" (the bytes). No drive reaches 2^64 of anything, so such a value is
# not a count: it is the log decoded wrongly on the way in (seen from a Windows
# NVMe passthrough, where the next field's bytes landed inside media_errors).
# It is unreadable: the sensor shows unknown and it is never a reason for
# Attention. One rule for every drive, no per-model exceptions.
NVME_COUNTER_LIMIT = 1 << 64

# The NVMe health log's 128-bit counters (NVMe base spec, SMART / Health
# Information log): smartctl adds "<key>_s" (the digits) and, at or above
# 2^64, "<key>_le" (the 16 bytes) to any of them. One rule for all of them
# (nvme_counter), no per-model lists.
NVME_COUNTERS = frozenset({
    "data_units_read", "data_units_written", "host_reads", "host_writes",
    "controller_busy_time", "power_cycles", "power_on_hours", "unsafe_shutdowns",
    "media_errors", "num_err_log_entries",
})

# Drives already logged as unreadable (by id), so the debug line is written
# once per drive per Home Assistant run rather than every poll.
_UNREADABLE_LOGGED: set[str] = set()


def nvme_counter(nvme_log: dict[str, Any], key: str) -> int | None:
    """``key`` from the NVMe health log as an int, or None when it is absent or
    unreadable (not a number, negative, or at or above 2^64)."""
    if f"{key}_le" in nvme_log:
        return None
    raw = nvme_log.get(f"{key}_s")
    if raw is None:
        raw = nvme_log.get(key)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if value < 0 or value >= NVME_COUNTER_LIMIT:
        return None
    return value


def drive_log_name(drive_data: Any) -> str:
    """How a log line names a drive: its device path, else its model.

    Never its id or serial (the id is a slug of the serial), so a log pasted
    into a bug report does not carry them. Device names and notifications
    still show the serial.
    """
    if isinstance(drive_data, dict):
        for key in ("device_path", "model"):
            value = drive_data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return "a drive"


def _note_unreadable(drive_data: dict[str, Any], key: str) -> None:
    drive_id = str(drive_data.get("id", "unknown"))
    if drive_id in _UNREADABLE_LOGGED:
        return
    _UNREADABLE_LOGGED.add(drive_id)
    nvme_log = coerce_smart_data(drive_data).get("nvme_smart_health_information_log") or {}
    _LOGGER.debug(
        "Drive %s: NVMe %s is not readable (%s), shown as unknown and not counted",
        drive_log_name(drive_data),
        key,
        nvme_log.get(f"{key}_s", nvme_log.get(key)),
    )

# Every label defaults to 0 (zero tolerance) unless listed here.
_THRESHOLD_DEFAULTS: dict[str, int] = {
    "Command Timeout":      _COMMAND_TIMEOUT_WARN_THRESHOLD,
    LABEL_SSD_WEAR:         _ATA_WEAR_WARN_THRESHOLD,
    LABEL_NVME_SPARE_WARN:  _NVME_SPARE_WARN_BELOW,
}

# Comparison direction per label. Anything absent alerts when the value is
# strictly above its threshold.
#
# NVMe available spare counts DOWN, so it is the one key that alerts when the
# value falls BELOW its threshold. Wear is inclusive because 90% used has
# always alerted at exactly 90.
_COMPARE_GT = "gt"
_COMPARE_GE = "ge"
_COMPARE_LT = "lt"

_THRESHOLD_COMPARE: dict[str, str] = {
    LABEL_SSD_WEAR:        _COMPARE_GE,
    LABEL_NVME_SPARE_WARN: _COMPARE_LT,
}

# Labels that no threshold may silence. A drive declaring its own failure is
# not a preference. Listed for the options flow, which must not offer them.
NEVER_CONFIGURABLE: frozenset[str] = frozenset({
    "SMART overall status",
    "NVMe critical warning",
    "NVMe available spare below drive threshold",
})


def threshold_labels() -> list[str]:
    """Every configurable label, derived from the attribute maps at runtime."""
    return sorted(_ata_labels() | _nvme_labels())


def _ata_labels() -> set[str]:
    return (set(_CRITICAL_ATA.values()) | set(_WARNING_ATA.values())
            | {label for label, _sev, _packed in ATA_ALIASES.values()} | {LABEL_SSD_WEAR})


def _nvme_labels() -> set[str]:
    return {LABEL_NVME_MEDIA_ERRORS, LABEL_NVME_SPARE_WARN, LABEL_SSD_WEAR}


def labels_for_drive(drive_data: dict[str, Any]) -> list[str]:
    """Configurable labels that apply to this drive's protocol.

    An NVMe drive has no Spin Retry Count and an ATA drive has no available
    spare, so offering either in the form would invite a setting that can never
    do anything. Wear applies to both.
    """
    smart_data = coerce_smart_data(drive_data)
    if smart_data.get("nvme_smart_health_information_log"):
        return sorted(_nvme_labels())
    labels = _ata_labels()
    # The Crucial/ATP ECC count only where the drive reports it (v1.4.0), so
    # every other drive's form keeps the rows it had.
    table = (smart_data.get("ata_smart_attributes") or {}).get("table") or []
    if not any(isinstance(a, dict) and (ata_match(a) or ("",))[0] == LABEL_PENDING_ECC
               for a in table):
        labels.discard(LABEL_PENDING_ECC)
    return sorted(labels)


def current_readings(drive_data: dict[str, Any]) -> dict[str, int]:
    """Current value per configurable label, for display and for snapshotting.

    Unlike evaluation this keeps zero readings, because the form should show a
    current value of 0 rather than omitting the row.
    """
    smart_data = coerce_smart_data(drive_data)
    readings: dict[str, int] = {}

    nvme_log = smart_data.get("nvme_smart_health_information_log") or {}
    if nvme_log:
        media_errors = nvme_counter(nvme_log, "media_errors")
        if media_errors is not None:
            readings[LABEL_NVME_MEDIA_ERRORS] = media_errors
        spare = nvme_log.get("available_spare")
        if spare is not None:
            readings[LABEL_NVME_SPARE_WARN] = int(spare)
        readings[LABEL_SSD_WEAR] = int(nvme_log.get("percentage_used", 0) or 0)
        return readings

    ata_attrs = (smart_data.get("ata_smart_attributes") or {}).get("table", [])
    seen: set[str] = set()
    for attr in ata_attrs:
        match = ata_match(attr)
        if match is None or match[0] in seen:
            continue
        value = ata_count(attr, match[2])
        if value is None:
            continue
        readings[match[0]] = value
        seen.add(match[0])

    for attr in ata_attrs:
        if attr.get("name", "") in _ATA_WEAR_NAMES:
            if is_dead_wear_attr(attr):
                continue  # not a gauge; try the next candidate (GH #55)
            pct_used, _ = ata_wear_used(attr, smart_data, effective_devstat(drive_data))
            if pct_used is not None:
                readings[LABEL_SSD_WEAR] = pct_used
            break

    # Device Statistics fill the labels the attribute table cannot (D4).
    for reading, value in devstat_gap_readings(smart_data, effective_devstat(drive_data)):
        readings.setdefault(_GAP_LABELS[reading], value)

    return readings


# The label each Device Statistics gap reading fills (devstat.py).
_GAP_LABELS: dict[str, str] = {
    "unc": _CRITICAL_ATA["Reported_Uncorrect"],
    "realloc": _CRITICAL_ATA["Reallocated_Sector_Ct"],
    "wear_used": LABEL_SSD_WEAR,
}


# The two gauges measure how much life the drive has left and are meant to
# move, where the ten counters record damage that has already happened. The
# form lists them last and shows their values as percentages.
GAUGE_LABELS: frozenset[str] = frozenset({LABEL_SSD_WEAR, LABEL_NVME_SPARE_WARN})


def form_order(labels: list[str], readings: dict[str, int]) -> list[str]:
    """The order the threshold form lists a drive's labels in.

    Counters with a non-zero reading first, so damage is the first thing seen;
    then counters reading zero or not reported; then the two gauges. Each group
    keeps the order it was given in.
    """
    gauges = [label for label in labels if label in GAUGE_LABELS]
    counters = [label for label in labels if label not in GAUGE_LABELS]
    damaged = [label for label in counters if readings.get(label, 0) > 0]
    rest = [label for label in counters if label not in damaged]
    return damaged + rest + gauges


def reading_placeholders(
    readings: dict[str, int],
    drive_label: str,
) -> dict[str, str]:
    """Placeholders behind each field's "Currently: N" and "Default: M" lines.

    Home Assistant sources data_description from translations, so a per-drive
    value cannot be passed directly and has to arrive as a placeholder. Each
    label gets two: {slug} for the reading and {slug_default} for the built-in
    default. Both carry their own unit, and an absent reading is
    "not reported".

    Every label gets both, including ones absent from this drive's protocol, so
    no translation is left with an unfilled slot.
    """
    placeholders = {"drive": drive_label}
    for label in threshold_labels():
        unit = "%" if label in GAUGE_LABELS else ""
        slug = threshold_slug(label)
        placeholders[slug] = (
            f"{readings[label]}{unit}" if label in readings else "not reported"
        )
        placeholders[f"{slug}_default"] = f"{default_threshold(label)}{unit}"
    return placeholders


def prefill_thresholds(
    drive_data: dict[str, Any],
    stored: dict[str, int],
) -> dict[str, int]:
    """Values to prefill the threshold form with: the stored override, else the
    default, for every label the drive can report.

    A stored value that cannot be read as a number falls back to the default
    rather than raising, since stored config survives downgrades and hand edits.
    """
    values: dict[str, int] = {}
    for label in labels_for_drive(drive_data):
        default = default_threshold(label)
        values[label] = (
            _coerce_threshold(stored.get(label), default)
            if label in stored
            else default
        )
    return values


def overrides_from_form(labels: list[str], user_input: dict[str, Any]) -> dict[str, int]:
    """What to store from a submitted threshold form: only genuine overrides.

    A value equal to the built-in default is dropped, which is how typing the
    default clears an override. Keeping it would also freeze today's default in
    place, so a future change to it would silently not reach this user. A field
    left empty or holding junk is dropped too, leaving that label at its default.
    """
    chosen: dict[str, int] = {}
    for label in labels:
        if label not in user_input:
            continue
        try:
            value = int(user_input[label])
        except (TypeError, ValueError):
            continue
        if value != default_threshold(label):
            chosen[label] = value
    return chosen


def default_threshold(label: str) -> int:
    """The built-in threshold for a label, used when the user sets none."""
    return _THRESHOLD_DEFAULTS.get(label, 0)


def threshold_slug(label: str) -> str:
    """Translation-placeholder key for a label.

    The options form shows each field's current reading through
    data_description, which Home Assistant sources from translations, so the
    per-drive value has to arrive as a placeholder keyed by this slug.
    """
    return label.lower().replace(" ", "_")


def get_thresholds(entry: Any, drive_id: str) -> dict[str, int]:
    """Threshold overrides for one drive.

    Reads ``entry.data``, NOT ``entry.options``. This integration's options flow
    merges into data and calls async_create_entry(data={}), so options is
    permanently empty; reading it would return {} forever and the feature would
    silently do nothing. There is a warning comment to the same effect in
    sensor.py, added after that trap caught issue #40.

    Module level rather than a method because three of the seven callers
    (__init__.py, coordinator.py, diagnostics.py) have no drive-scoped self to
    hang one off.
    """
    all_thresholds = entry.data.get("thresholds") or {}
    drive = all_thresholds.get(drive_id) or {}
    return drive if isinstance(drive, dict) else {}


def _coerce_threshold(raw: Any, default: int) -> int:
    """Best effort int from a stored threshold, falling back to the default.

    Stored config is user-writable and survives downgrades, so a string or a
    None must never raise here; it degrades to the built-in default instead.
    """
    if isinstance(raw, bool):  # bool is an int subclass; not a threshold
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _trips(value: float, threshold: int, compare: str) -> bool:
    if compare == _COMPARE_GE:
        return value >= threshold
    if compare == _COMPARE_LT:
        return value < threshold
    return value > threshold


def _breach_text(label: str, value: int, limit: int) -> str:
    """Reason text for a label that tripped its threshold.

    With no override in force the wording is exactly what it was before #36, so
    a drive with no thresholds set produces byte-identical output. Only when the
    user has moved the threshold does the text say so.
    """
    default = default_threshold(label)
    if limit != default:
        return f"{label}: {value} (your limit {limit})"
    if default:
        return f"{label}: {value} (threshold {default})"
    return f"{label}: {value} (expected 0)"


def _evaluate_label(
    label: str,
    value: float,
    thresholds: dict[str, int],
) -> tuple[bool, bool, int]:
    """Judge one reading against its threshold.

    Returns (breached, accepted, threshold_in_force).

    ``accepted`` is true only when the user set an override, the value does not
    trip it, and the value WOULD have tripped the built-in default. That is what
    an accepted baseline means: something that would otherwise be alerting. A
    value that was never going to alert is not "accepted", it is just fine, and
    emitting it would fill the list with noise on healthy drives.
    """
    default = default_threshold(label)
    compare = _THRESHOLD_COMPARE.get(label, _COMPARE_GT)

    overridden = label in thresholds
    threshold = (
        _coerce_threshold(thresholds.get(label), default) if overridden else default
    )

    breached = _trips(value, threshold, compare)
    accepted = overridden and not breached and _trips(value, default, compare)
    return breached, accepted, threshold

# ---------------------------------------------------------------------------
# Vendor-specific raw value decoding
# ---------------------------------------------------------------------------
# Several drive vendors — most notably Seagate, but also OEM/rebadged drives
# (e.g., OOS-prefixed models) — pack compound data into the 48-bit raw value
# for certain ATA attributes.  Command_Timeout (attribute 188) is the most
# common case: the full raw value can be hundreds of billions when the actual
# timeout count is only in the lower 16 bits.
#
# Example: a raw value of 940,612,190,430 (0x00DB00DB00DE) on a Seagate
# ST12000NM0558 breaks down as three 16-bit counters packed together.  The
# meaningful error count is in the lowest 16 bits: 0x00DE = 222.
#
# Detection: rather than relying solely on vendor identification (which fails
# for OEM/rebadged drives), we detect compound encoding by the value itself.
# No drive should have more than 65,535 actual command timeouts and still be
# responding to smartctl.  A raw value >0xFFFF for Command_Timeout is almost
# certainly compound-encoded.
#
# References:
#   - Backblaze Hard Drive Stats methodology (uses lower 16 bits)
#   - smartmontools wiki on vendor-specific raw values

# Seagate model prefixes and identifiers for vendor detection.
_SEAGATE_PREFIXES: tuple[str, ...] = ("st", "seagate")


def _is_seagate(model: str) -> bool:
    """Return True if the drive model string indicates a Seagate drive."""
    lower = model.lower()
    return any(lower.startswith(p) for p in _SEAGATE_PREFIXES) or "seagate" in lower


def _decode_command_timeout(raw_value: int) -> int:
    """Extract the actual timeout count from a Command_Timeout raw value.

    Seagate and OEM drives pack three 16-bit counters into the 48-bit raw
    value.  The lowest 16 bits hold the meaningful error count.  Values
    above 0xFFFF are always compound-encoded — a drive with 65K+ real
    timeouts would be unresponsive.
    """
    if raw_value > 0xFFFF:
        return raw_value & 0xFFFF
    return raw_value


def _decode_ata_raw(attr_name: str, raw_value: int) -> int:
    """Decode the actual error count from a raw ATA attribute value.

    For most attributes, the raw value IS the count.  For attributes with
    known compound encoding (e.g., Command_Timeout), we extract the real
    counter from the appropriate byte position.
    """
    if attr_name == "Command_Timeout":
        return _decode_command_timeout(raw_value)
    return raw_value


def _has_usable_smart_data(smart_data: dict[str, Any]) -> bool:
    """Return True if the SMART data dict contains anything we can evaluate.

    A drive is considered to have usable data if ANY of:
      - smart_status.passed is present (even if False)
      - ata_smart_attributes.table has at least one entry
      - nvme_smart_health_information_log has any keys
    """
    # Check SMART status
    status = smart_data.get("smart_status", {})
    if isinstance(status, dict) and "passed" in status:
        return True

    # Check ATA attributes
    ata_table = (smart_data.get("ata_smart_attributes") or {}).get("table", [])
    if ata_table:
        return True

    # Check NVMe health log
    nvme_log = smart_data.get("nvme_smart_health_information_log", {})
    if nvme_log:
        return True

    return False


def coerce_smart_data(drive_data: dict[str, Any]) -> dict[str, Any]:
    """Return the drive's smart_data as a dict, or {} if unusable.

    The agent sends smart_data as raw JSON. It can arrive as a dict, as a
    JSON string, or as null when the agent could not read the drive (fixed
    agent-side in v0.6.2, but older agents are still in the field). Anything
    that is not a usable dict becomes {}, which every caller already handles
    as "no data".

    This replaces four hand-maintained copies of the same coercion, each of
    which dereferenced the result without a type check and raised
    AttributeError on a null payload.
    """
    raw = drive_data.get("smart_data")

    if isinstance(raw, dict):
        return raw

    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed

    # Only the unusable branch logs. Debug level, so it is off unless someone
    # has turned on debug for this integration, at which point per-poll detail
    # is the point. The type name is the diagnostic: NoneType means an old
    # agent or a drive it could not read, str means JSON that would not parse,
    # anything else means something unexpected upstream.
    _LOGGER.debug(
        "Drive %s: unusable smart_data (%s), treating as no data",
        drive_log_name(drive_data),
        type(raw).__name__,
    )
    return {}


# ---------------------------------------------------------------------------
# NVMe critical warning, one reason per bit (v1.4.0, #78)
# ---------------------------------------------------------------------------
# NVMe base spec, SMART / Health Information log byte 0. Every reason starts
# "NVMe critical warning" and ends with the bits it names in hex, so a
# "contains" match on either keeps working. Bit 1 is set for a temperature
# over an over-temperature threshold or under an under-temperature one, so
# its reason says "outside".
NVME_CW_TEMPERATURE = 0x02

_NVME_CW_PREFIX = "NVMe critical warning"
_NVME_CW_BITS: dict[int, tuple[str, str]] = {
    # bit -> (reason, short name for the folded reason)
    0x01: ("available spare below threshold", "spare"),
    0x04: ("reliability degraded", "reliability"),
    0x08: ("read-only mode", "read-only"),
    0x10: ("volatile memory backup failed", "backup"),
    0x20: ("persistent memory region read-only", "PMR"),
}
NVME_TEMP_WARNING = (
    f"{_NVME_CW_PREFIX}: temperature outside the drive's limits in the last 24 hours (0x02)"
)
NVME_TEMP_CRITICAL = (
    f"{_NVME_CW_PREFIX}: temperature past the drive's critical limit in the last 24 hours (0x02)"
)
# Three or more other bits fold into one reason, so the Attention Reasons
# state (255 characters) holds them with FAILED and a media errors reason.
_NVME_CW_FOLD = 3


def nvme_critical_warning(nvme_log: dict[str, Any]) -> int:
    """The critical_warning byte as an int; 0 when absent or not a number."""
    value = nvme_log.get("critical_warning", 0) if isinstance(nvme_log, dict) else 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def smart_status_failed(smart_data: dict[str, Any]) -> bool:
    """Whether the drive's own SMART self-assessment counts as FAILED: the
    one rule for Attention's FAILED reason, the Health entity and the
    Control Center's Health FAILED badge. smartctl says FAILED for any NVMe
    critical warning bit; the temperature bit alone (0x02) is a warning of
    its own (v1.4.0, #78), so its FAILED does not count. Any other bit
    keeps it."""
    if not isinstance(smart_data, dict):
        return False
    status = smart_data.get("smart_status", {})
    if not isinstance(status, dict) or status.get("passed", True):
        return False
    nvme_log = smart_data.get("nvme_smart_health_information_log", {})
    return not (nvme_log and nvme_critical_warning(nvme_log) == NVME_CW_TEMPERATURE)


def _nvme_bit_name(bit: int) -> tuple[str, str]:
    return _NVME_CW_BITS.get(bit) or ("unknown bit", f"unknown 0x{bit:02x}")


def nvme_warning_reasons(cw: int, hold: dict[str, Any] | None = None) -> tuple[list[str], list[str]]:
    """(critical, warning) reasons for a critical_warning byte and the hold
    flags (hold_flags). The temperature bit, set now or within the last 24
    hours, is a warning; critical once the drive spent time past its critical
    limit within them. Every other bit is critical."""
    hold = hold or {}
    critical: list[str] = []
    warning: list[str] = []
    other = [bit for bit in (1 << n for n in range(8))
             if cw & bit and bit != NVME_CW_TEMPERATURE]
    if len(other) >= _NVME_CW_FOLD:
        names = [_NVME_CW_BITS[bit][1] for bit in other if bit in _NVME_CW_BITS]
        unknown = sum(bit for bit in other if bit not in _NVME_CW_BITS)
        if unknown:
            names.append(f"unknown 0x{unknown:02x}")
        critical.append(f"{_NVME_CW_PREFIX}: {', '.join(names)} (0x{sum(other):02x})")
    else:
        critical.extend(f"{_NVME_CW_PREFIX}: {_nvme_bit_name(bit)[0]} (0x{bit:02x})"
                        for bit in other)
    if hold.get("nvme_temp_critical"):
        critical.append(NVME_TEMP_CRITICAL)
    elif cw & NVME_CW_TEMPERATURE or hold.get("nvme_temperature"):
        warning.append(NVME_TEMP_WARNING)
    return critical, warning


# ---------------------------------------------------------------------------
# The 24 h hold (v1.4.0)
# ---------------------------------------------------------------------------
# A short NVMe temperature warning (#78) and the Crucial/ATP ECC count that
# flips 0 and 1 (#82) stay on for 24 hours after they were last seen, so
# they raise one notification, not one per flip. The record is kept per
# drive by whoever polls (the coordinator in its devstat Store, the App's
# proxy in /data), so a restart keeps it:
#
#   temp_seen       last poll with the temperature bit set (UTC ISO)
#   crit_seen       last poll whose critical_comp_time had risen
#   crit_comp_time  critical_comp_time at the last poll that had one
#   ecc_seen        last poll with the ECC count above 0
#   ecc_peak        the highest ECC count since the hold began
#
# hold_flags gives evaluate_attention what is active; the coordinator puts it
# on the drive as HOLD_KEY.
HOLD_KEY = "_attention_hold"
HOLD_WINDOW = timedelta(hours=24)
_HOLD_SUFFIX = "held 24 h"


def _held_text(text: str) -> str:
    """A breach text with the hold said in its parenthesis."""
    if text.endswith(")"):
        return f"{text[:-1]}; {_HOLD_SUFFIX})"
    return f"{text} ({_HOLD_SUFFIX})"


def _hold_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def _hold_active(value: Any, now: datetime) -> bool:
    when = _hold_time(value)
    return when is not None and now - when < HOLD_WINDOW


def _plain_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def hold_update(record: dict[str, Any] | None, drive_data: dict[str, Any],
                now: datetime) -> dict[str, Any]:
    """The drive's hold record after this poll (see above). ``now`` is an
    aware datetime. A pure function: ``record`` is not changed. Expired
    times are dropped; the critical_comp_time baseline is kept."""
    out = dict(record) if isinstance(record, dict) else {}
    stamp = now.isoformat()
    smart_data = coerce_smart_data(drive_data)

    nvme_log = smart_data.get("nvme_smart_health_information_log") or {}
    if isinstance(nvme_log, dict) and nvme_log:
        if nvme_critical_warning(nvme_log) & NVME_CW_TEMPERATURE:
            out["temp_seen"] = stamp
        # Sustained heat: minutes past the critical limit went up since the
        # last poll. The first reading is the baseline; a missing, non-integer
        # or negative value escalates nothing.
        comp = _plain_int(nvme_log.get("critical_comp_time"))
        if comp is not None and comp >= 0:
            previous = _plain_int(out.get("crit_comp_time"))
            if previous is not None and comp > previous:
                out["crit_seen"] = stamp
            out["crit_comp_time"] = comp

    table = (smart_data.get("ata_smart_attributes") or {}).get("table") or []
    for attr in table:
        if isinstance(attr, dict) and (ata_match(attr) or ("",))[0] == LABEL_PENDING_ECC:
            current = ata_count(attr, True)
            if current is not None and current > 0:
                peak = _plain_int(out.get("ecc_peak"))
                if not (_hold_active(out.get("ecc_seen"), now) and peak is not None):
                    peak = 0
                out["ecc_peak"] = max(peak, current)
                out["ecc_seen"] = stamp
            break

    for key in ("temp_seen", "crit_seen"):
        if key in out and not _hold_active(out[key], now):
            del out[key]
    if "ecc_seen" in out and not _hold_active(out["ecc_seen"], now):
        del out["ecc_seen"]
    if "ecc_seen" not in out:
        out.pop("ecc_peak", None)
    return out


def hold_flags(record: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    """What is held now: {"nvme_temperature", "nvme_temp_critical",
    "pending_ecc" (the peak, or None)}. Each lasts exactly 24 hours from the
    poll that set it (active while less than 24 h have passed)."""
    record = record if isinstance(record, dict) else {}
    peak = _plain_int(record.get("ecc_peak"))
    return {
        "nvme_temperature": _hold_active(record.get("temp_seen"), now),
        "nvme_temp_critical": _hold_active(record.get("crit_seen"), now),
        "pending_ecc": peak if peak and _hold_active(record.get("ecc_seen"), now) else None,
    }


def evaluate_attention(
    drive_data: dict[str, Any],
    thresholds: dict[str, int] | None = None,
) -> tuple[str, str, list[str], list[str]]:
    """Evaluate early-warning SMART indicators for a single drive.

    Args:
        drive_data: Full drive payload from the coordinator (as returned by
                    the agent's /api/drives/{id} endpoint).
        thresholds: Per-label overrides for this drive, from
                    get_thresholds(entry, drive_id). None or {} means every
                    label uses its built-in default, which behaves exactly as
                    the integration did before #36.

    Returns:
        (state, severity, reasons, accepted)

        - state:    one of STATE_YES, STATE_MAYBE, STATE_NO, STATE_UNSUPPORTED
        - severity: one of SEVERITY_CRITICAL, SEVERITY_WARNING, SEVERITY_NONE
        - reasons:  human-readable list of what triggered the alert. Actionable
                    items only. Empty when state is STATE_NO or UNSUPPORTED.
        - accepted: readings the user has accepted as a known baseline. Kept
                    SEPARATE from reasons on purpose: coordinator.py compares
                    sorted(reasons) to decide whether anything changed, so an
                    accepted value drifting 147 -> 148 under a threshold of 150
                    would otherwise look like a change, dismiss a notification
                    that does not exist, and log a line on every poll. That is
                    the recurring log noise v0.6.0 removed.
    """
    thresholds = thresholds or {}
    smart_data = coerce_smart_data(drive_data)

    # --- Data-quality gate ---
    if not _has_usable_smart_data(smart_data):
        return STATE_UNSUPPORTED, SEVERITY_NONE, [], []

    critical_reasons: list[str] = []
    warning_reasons:  list[str] = []
    accepted:         list[str] = []
    hold = drive_data.get(HOLD_KEY) if isinstance(drive_data.get(HOLD_KEY), dict) else {}

    nvme_log = smart_data.get("nvme_smart_health_information_log", {})
    cw = nvme_critical_warning(nvme_log) if nvme_log else 0

    # ------------------------------------------------------------------
    # SMART overall status (applies to all protocols)
    # ------------------------------------------------------------------
    # smartctl says FAILED for any NVMe critical warning bit. A temperature
    # warning alone is a Maybe of its own (v1.4.0, #78), so its FAILED is
    # left out; any other bit keeps it.
    if smart_status_failed(smart_data):
        critical_reasons.append("SMART overall status: FAILED")

    # ------------------------------------------------------------------
    # NVMe evaluation
    # ------------------------------------------------------------------
    if nvme_log:
        # The critical_warning bits, one reason each (v1.4.0); the
        # temperature bit is a warning held 24 h, critical when the drive
        # spent time past its critical limit (hold_update).
        crit, warn = nvme_warning_reasons(cw, hold)
        critical_reasons.extend(crit)
        warning_reasons.extend(warn)

        # CRITICAL — unrecoverable media errors. An unreadable counter (see
        # nvme_counter) is not evidence of anything and is skipped.
        media_errors = nvme_counter(nvme_log, "media_errors")
        if media_errors is None and "media_errors" in nvme_log:
            _note_unreadable(drive_data, "media_errors")
        breached, was_accepted, limit = (
            (False, False, 0)
            if media_errors is None
            else _evaluate_label(LABEL_NVME_MEDIA_ERRORS, media_errors, thresholds)
        )
        if breached:
            critical_reasons.append(
                f"NVMe media errors: {media_errors} (your limit {limit})"
                if limit != default_threshold(LABEL_NVME_MEDIA_ERRORS)
                else f"NVMe media errors: {media_errors} (expected 0)"
            )
        elif was_accepted:
            accepted.append(
                f"NVMe media errors: {media_errors} (accepted {limit})"
            )

        # CRITICAL: spare below the drive's OWN threshold. Never configurable:
        # this is the device declaring it has reached its manufacturer limit,
        # the same category as SMART FAILED, and no user setting may silence it.
        spare     = nvme_log.get("available_spare")
        threshold = nvme_log.get("available_spare_threshold")
        if spare is not None and threshold is not None:
            if spare <= threshold:
                critical_reasons.append(
                    f"NVMe available spare ({spare}%) at or below "
                    f"drive threshold ({threshold}%)"
                )
            else:
                # WARNING: early heads-up before the drive's own limit. This
                # tier IS configurable. Note the direction: spare counts DOWN,
                # so it alerts BELOW the threshold, unlike every other label.
                breached, was_accepted, limit = _evaluate_label(
                    LABEL_NVME_SPARE_WARN, spare, thresholds
                )
                if breached:
                    warning_reasons.append(
                        f"NVMe available spare low: {spare}% remaining"
                        if limit == default_threshold(LABEL_NVME_SPARE_WARN)
                        else f"NVMe available spare low: {spare}% remaining "
                             f"(your limit {limit}%)"
                    )
                elif was_accepted:
                    accepted.append(
                        f"NVMe available spare: {spare}% "
                        f"(accepted down to {limit}%)"
                    )

        # WARNING: approaching end of rated write endurance. Shares the
        # SSD Wear Percent Used label with the ATA wear path, which is the
        # inconsistency called out in the plan: this used to hardcode 90 while
        # the ATA side used the constant.
        pct_used = nvme_log.get("percentage_used", 0) or 0
        breached, was_accepted, limit = _evaluate_label(
            LABEL_SSD_WEAR, pct_used, thresholds
        )
        if breached:
            warning_reasons.append(
                f"NVMe drive wear at {pct_used}% of rated life — "
                "consider scheduling replacement"
                if limit == default_threshold(LABEL_SSD_WEAR)
                else f"NVMe drive wear at {pct_used}% of rated life "
                     f"(your limit {limit}%)"
            )
        elif was_accepted:
            accepted.append(
                f"NVMe drive wear at {pct_used}% of rated life "
                f"(accepted {limit}%)"
            )

        return _assemble(critical_reasons, warning_reasons, accepted)

    # ------------------------------------------------------------------
    # ATA evaluation
    # ------------------------------------------------------------------
    ata_attrs = (smart_data.get("ata_smart_attributes") or {}).get("table", [])
    seen_labels: set[str] = set()
    ecc_attr: dict[str, Any] | None = None

    for attr in ata_attrs:
        # The name maps, then the (ID, name) aliases (ata_match).
        match = ata_match(attr)
        if match is None:
            continue
        label, severity, alias = match
        if label == LABEL_PENDING_ECC:
            ecc_attr = attr  # judged below, with its hold
            continue

        raw  = attr.get("raw", {})
        raw_value = raw.get("value", 0) if isinstance(raw, dict) else 0
        if not isinstance(raw_value, (int, float)) or raw_value <= 0:
            continue

        # Decode compound-encoded attributes (e.g., Seagate Command_Timeout),
        # and an alias's packed value.
        decoded = ata_count(attr, alias)
        if decoded is None or decoded <= 0 or label in seen_labels:
            continue

        reasons = critical_reasons if severity == SEVERITY_CRITICAL else warning_reasons
        breached, was_accepted, limit = _evaluate_label(label, decoded, thresholds)
        if breached:
            reasons.append(_breach_text(label, decoded, limit))
            seen_labels.add(label)
        elif was_accepted:
            accepted.append(f"{label}: {decoded} (accepted {limit})")
            # Marking the label here too is what stops a second vendor name
            # for the same attribute emitting a duplicate accepted entry.
            # Before #36 the dedup only had to cover reasons.
            seen_labels.add(label)

    # WARNING -- the Crucial/ATP ECC count (v1.4.0). Read now, or the peak of
    # the last 24 hours when it reads 0 now, so a counter that flips 0 and 1
    # keeps one stable reason instead of a notification per flip.
    if ecc_attr is not None:
        current = ata_count(ecc_attr, True) or 0
        peak = hold.get("pending_ecc")
        held = isinstance(peak, int) and not isinstance(peak, bool)
        value = current if current > 0 else (peak if held else 0)
        if value > 0:
            breached, was_accepted, limit = _evaluate_label(
                LABEL_PENDING_ECC, value, thresholds
            )
            if breached:
                text = _breach_text(LABEL_PENDING_ECC, value, limit)
                warning_reasons.append(_held_text(text) if held else text)
                seen_labels.add(LABEL_PENDING_ECC)
            elif was_accepted:
                accepted.append(f"{LABEL_PENDING_ECC}: {value} (accepted {limit})")
                seen_labels.add(LABEL_PENDING_ECC)

    # WARNING -- ATA SSD wear leveling.
    # Normalized VALUE is "life remaining"; invert to "percentage used"
    # (ata_wear_used, which also reads WD's count-up 230 the right way, #63).
    # An unknown reading (WD cross-check disagreement) raises nothing.
    if "SSD wear" not in seen_labels:
        for attr in ata_attrs:
            if attr.get("name", "") in _ATA_WEAR_NAMES:
                if is_dead_wear_attr(attr):
                    continue  # not a gauge; try the next candidate (GH #55)
                pct_used, _ = ata_wear_used(
                    attr, smart_data, effective_devstat(drive_data)
                )
                if pct_used is not None:
                    breached, was_accepted, limit = _evaluate_label(
                        LABEL_SSD_WEAR, pct_used, thresholds
                    )
                    if breached:
                        warning_reasons.append(
                            f"SSD wear at {pct_used}% of rated life -- "
                            "consider scheduling replacement"
                            if limit == default_threshold(LABEL_SSD_WEAR)
                            else f"SSD wear at {pct_used}% of rated life "
                                 f"(your limit {limit}%)"
                        )
                        seen_labels.add("SSD wear")
                    elif was_accepted:
                        accepted.append(
                            f"SSD wear at {pct_used}% of rated life "
                            f"(accepted {limit}%)"
                        )
                        # The wear path keys the dedup on a literal sentinel
                        # rather than the label, so mark it here too.
                        seen_labels.add("SSD wear")
                break  # one wear attribute per drive

    # Device Statistics, only where the attribute table has a gap (D4). After
    # the attribute pass, so a drive without devstat gets exactly the reasons
    # it always did; only these reasons carry the suffix.
    for reading, value in devstat_gap_readings(smart_data, effective_devstat(drive_data)):
        label = _GAP_LABELS[reading]
        if reading == "wear_used":
            if "SSD wear" in seen_labels:
                continue
            breached, was_accepted, limit = _evaluate_label(label, value, thresholds)
            if breached:
                warning_reasons.append(with_devstat_suffix(
                    f"SSD wear at {value}% of rated life -- "
                    "consider scheduling replacement"
                    if limit == default_threshold(label)
                    else f"SSD wear at {value}% of rated life (your limit {limit}%)"
                ))
                seen_labels.add("SSD wear")
            elif was_accepted:
                accepted.append(with_devstat_suffix(
                    f"SSD wear at {value}% of rated life (accepted {limit}%)"
                ))
                seen_labels.add("SSD wear")
            continue
        if label in seen_labels:
            continue
        breached, was_accepted, limit = _evaluate_label(label, value, thresholds)
        if breached:
            critical_reasons.append(with_devstat_suffix(_breach_text(label, value, limit)))
            seen_labels.add(label)
        elif was_accepted:
            accepted.append(with_devstat_suffix(f"{label}: {value} (accepted {limit})"))
            seen_labels.add(label)

    return _assemble(critical_reasons, warning_reasons, accepted)


def _assemble(
    critical: list[str],
    warning: list[str],
    accepted: list[str],
) -> tuple[str, str, list[str], list[str]]:
    """Combine the reason lists into a final result tuple.

    `accepted` rides along on all three paths, including STATE_NO. That path is
    the one that matters most: a drive whose only findings are accepted reads NO
    and must still be able to show what was accepted.
    """
    if critical:
        return STATE_YES, SEVERITY_CRITICAL, critical + warning, accepted
    if warning:
        return STATE_MAYBE, SEVERITY_WARNING, warning, accepted
    return STATE_NO, SEVERITY_NONE, [], accepted


# ---------------------------------------------------------------------------
# Attention Reasons entity state
# ---------------------------------------------------------------------------
# Home Assistant truncates any entity state longer than 255 characters and logs
# an error when it does. Reasons text could already approach that on a bad drive
# before #36; appending accepted entries makes overflow likelier, so the cap is
# applied here rather than left to chance.
#
# This lives in attention.py, not sensor.py, so the tier-1 suite can test it.
# sensor.py imports Home Assistant, which means anything composed there is
# unreachable from plain pytest and would ship on inspection alone.

MAX_STATE_LENGTH = 255
_ELLIPSIS = "..."


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(_ELLIPSIS))] + _ELLIPSIS


def compose_reasons_text(
    state: str,
    reasons: list[str],
    accepted: list[str],
    limit: int = MAX_STATE_LENGTH,
) -> str:
    """Build the Attention Reasons entity state from a result tuple.

    Accepted entries are appended in a parenthetical so a drive whose only
    findings are accepted still shows them, which is the whole point of the
    feature: before #36 a STATE_NO drive discarded its reasons entirely.

    When the composed string overflows, the accepted section is trimmed first.
    Actionable reasons are what the user has to act on; the full untruncated
    detail stays available in the entity attributes either way.
    """
    if state == STATE_UNSUPPORTED:
        return "No usable SMART data"

    head = "No issues detected" if state == STATE_NO else "; ".join(reasons)

    if not accepted:
        return _truncate(head, limit)

    opener, closer = " (accepted: ", ")"
    body = "; ".join(accepted)
    full = f"{head}{opener}{body}{closer}"
    if len(full) <= limit:
        return full

    room = limit - len(head) - len(opener) - len(_ELLIPSIS) - len(closer)
    if room > 0:
        return f"{head}{opener}{body[:room]}{_ELLIPSIS}{closer}"

    # Even the opener does not fit, so the reasons alone are over budget.
    return _truncate(head, limit)
