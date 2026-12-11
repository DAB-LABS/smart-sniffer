"""Binary sensors for SMART Sniffer — drive health and standby.

Per-drive binary sensors:

  health  — SMART's official pass/fail verdict + NVMe critical_warning.
            This is the lagging indicator: drives can report PASSED right up
            until catastrophic failure.

            device_class PROBLEM: on = SMART FAILED, off = SMART PASSED.
            Returns None (HA renders "Unknown") when the drive provides no
            usable SMART data (e.g., USB enclosures blocking passthrough).

  standby — Whether the drive is currently spun down. When on, the SMART
            readings for this drive are being served from cache; the
            sensor exposes a data_as_of attribute so consumers can see
            how stale those readings are. Introduced in v0.5.4.

The early-warning "Attention Needed" sensor lives in sensor.py as an enum
sensor (NO / MAYBE / YES / UNSUPPORTED). See attention.py for the logic.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .attention import (
    NVME_CW_TEMPERATURE,
    SEVERITY_CRITICAL,
    _has_usable_smart_data,
    ata_count,
    ata_match,
    coerce_smart_data,
    nvme_critical_warning,
)
from .const import CONF_FORCE_UPDATE, CONF_TOKEN, DEFAULT_FORCE_UPDATE, DOMAIN
from .device_naming import agent_device_info, drive_device_info
from .entity_plan import (
    BINARY_SENSOR,
    KIND_AGENT_STATUS,
    KIND_AUTH_ACTIVE,
    KIND_HEALTH,
    KIND_POOL_DATA_ERRORS,
    KIND_POOL_PROBLEM,
    KIND_STANDBY,
    EntitySpec,
    binary_sensor_specs,
    guarded_listener,
    take_new,
    wants_force_update,
)
from .coordinator import AgentHealthCoordinator, SmartSnifferCoordinator
from .pool_entity import ZfsPoolEntity, ZfsPoolMissingAwareEntity
from .source import is_replica_data
from .pool_health import (
    MISSING_REASON,
    data_errors,
    pool_problems,
    problem_devices,
)

_LOGGER = logging.getLogger(__name__)


def _evaluate_health(drive_data: dict[str, Any]) -> bool | None:
    """Return True if healthy, False if problem, None if data insufficient.

    Checks the drive's own SMART pass/fail verdict plus the NVMe
    critical_warning bitmask. Returns None when no usable SMART data is
    present — HA renders this as "Unknown" rather than a misleading "OK".

    v1.4.0: an NVMe temperature warning alone (bit 0x02, and smartctl's
    FAILED that comes with it) is not a problem; Attention carries it (#78).
    Every other bit is. ATA counters go through Attention's resolver, so a
    family's own names count (#82, and SK hynix Retired_Block_Count, #27);
    only critical labels count, so the Crucial/ATP ECC count never does.
    """
    # Unusable payload yields {}, which the gate below turns into None
    # (unknown), exactly as the inline coercion did.
    smart_data = coerce_smart_data(drive_data)

    # No usable data at all → unknown.
    if not _has_usable_smart_data(smart_data):
        return None

    nvme_log = smart_data.get("nvme_smart_health_information_log", {})
    cw = nvme_critical_warning(nvme_log) if nvme_log else 0

    # Official SMART pass/fail.
    smart_status = smart_data.get("smart_status", {})
    if (isinstance(smart_status, dict) and not smart_status.get("passed", True)
            and not (nvme_log and cw == NVME_CW_TEMPERATURE)):
        return False

    # NVMe critical_warning bitmask.
    if nvme_log:
        return not cw & ~NVME_CW_TEMPERATURE

    # Belt-and-suspenders: check ATA critical counters even if SMART passed.
    ata_attrs = (smart_data.get("ata_smart_attributes") or {}).get("table", [])
    for attr in ata_attrs:
        if not isinstance(attr, dict):
            continue
        if attr.get("name") == "Reallocated_Event_Count":
            raw = attr.get("raw", {})
            raw_value = raw.get("value", 0) if isinstance(raw, dict) else 0
            if isinstance(raw_value, (int, float)) and raw_value >= 1:
                return False
            continue
        match = ata_match(attr)
        if match is None or match[1] != SEVERITY_CRITICAL:
            continue
        value = ata_count(attr, match[2]) if match[2] else _raw(attr)
        if value is not None and value >= 1:
            return False

    return True


def _raw(attr: dict[str, Any]) -> float | None:
    """raw.value of a name-map row, as Health always read it."""
    raw = attr.get("raw", {})
    raw_value = raw.get("value", 0) if isinstance(raw, dict) else 0
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        return None
    return raw_value


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up SMART Sniffer binary sensor entities from a config entry.

    As in sensor.py: the entity plan decides, at setup and after every poll,
    and each entity is added once.
    """
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: SmartSnifferCoordinator = data["coordinator"]
    health_coordinator: AgentHealthCoordinator = data["health_coordinator"]
    created = coordinator.created.setdefault(BINARY_SENSOR, {})
    force = bool(entry.data.get(CONF_FORCE_UPDATE, DEFAULT_FORCE_UPDATE))

    def build(specs: list[EntitySpec]) -> list[BinarySensorEntity]:
        entities = []
        for spec in specs:
            entity = _build_binary_sensor(spec, coordinator, health_coordinator, entry)
            if entity is None:
                continue
            if wants_force_update(spec, force):
                entity._attr_force_update = True
            entities.append(entity)
        return entities

    plan = binary_sensor_specs(
        coordinator.data, entry.entry_id, coordinator.registered_pool_names(),
        replica=is_replica_data(entry.data),
    )
    async_add_entities(build(take_new(plan, created)), update_before_add=False)

    def _add_new() -> None:
        later = binary_sensor_specs(coordinator.data, entry.entry_id, (),
                                    replica=is_replica_data(entry.data))
        new = take_new(later, created)
        if new:
            async_add_entities(build(new), update_before_add=False)

    entry.async_on_unload(
        coordinator.async_add_listener(guarded_listener(_add_new, _LOGGER))
    )


def _build_binary_sensor(
    spec: EntitySpec,
    coordinator: SmartSnifferCoordinator,
    health: AgentHealthCoordinator,
    entry: ConfigEntry,
) -> BinarySensorEntity | None:
    """The entity for one spec. The one place binary sensors are constructed."""
    kind = spec.kind
    if kind == KIND_AGENT_STATUS:
        return AgentStatusBinarySensor(health, entry)
    if kind == KIND_AUTH_ACTIVE:
        return AuthActiveBinarySensor(health, entry)
    if kind == KIND_POOL_DATA_ERRORS:
        return ZfsPoolDataErrorsSensor(coordinator, spec.subject)
    if kind == KIND_POOL_PROBLEM:
        return ZfsPoolProblemSensor(coordinator, spec.subject)
    drive_data = coordinator.data.get(spec.subject)
    if drive_data is None:
        return None
    if kind == KIND_HEALTH:
        return SmartSnifferHealthSensor(coordinator, spec.subject, drive_data)
    if kind == KIND_STANDBY:
        return DriveStandbySensor(coordinator, spec.subject, drive_data)
    return None


class SmartSnifferHealthSensor(
    CoordinatorEntity[SmartSnifferCoordinator], BinarySensorEntity
):
    """Binary sensor for the official SMART health status.

    on   = SMART FAILED or NVMe critical_warning set (problem detected)
    off  = SMART PASSED, all clear
    None = no usable SMART data (HA renders as "Unknown")
    """

    _attr_has_entity_name = True
    _attr_name = "Health"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_icon = "mdi:harddisk"

    def __init__(
        self,
        coordinator: SmartSnifferCoordinator,
        drive_id: str,
        drive_data: dict[str, Any],
    ) -> None:
        super().__init__(coordinator)
        self._drive_id = drive_id
        model  = drive_data.get("model", "Unknown Drive")
        self._attr_unique_id = (
            f"{coordinator.config_entry.entry_id}_{drive_id}_health"
        )
        self._attr_device_info = drive_device_info(
            coordinator, drive_id, drive_data,
            model.split()[0] if model else "Unknown",
        )

    @property
    def is_on(self) -> bool | None:
        """Return True = problem, False = healthy, None = unknown."""
        drive_data = self.coordinator.data.get(self._drive_id)
        if drive_data is None:
            return None
        health = _evaluate_health(drive_data)
        if health is None:
            return None  # No usable data → HA shows "Unknown"
        return not health  # Invert: healthy=True → is_on=False (no problem)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        drive_data = self.coordinator.data.get(self._drive_id)
        if not drive_data:
            return {}
        attrs: dict[str, Any] = {}
        smart_data = drive_data.get("smart_data", {})
        if isinstance(smart_data, dict):
            status = smart_data.get("smart_status", {})
            if isinstance(status, dict):
                attrs["smart_passed"] = status.get("passed")
        # The in_standby and data_as_of attributes, deprecated in v0.5.4, were
        # removed in v1.0: the Standby binary sensor (binary_sensor.*_standby)
        # has the state and its own data_as_of attribute.
        return attrs


class DriveStandbySensor(
    CoordinatorEntity[SmartSnifferCoordinator], BinarySensorEntity
):
    """Binary sensor showing whether the drive is currently in standby.

    on  = drive is spun down / sleeping; SMART data served from cache
    off = drive is active; SMART data is fresh

    When on, exposes `data_as_of` as an attribute so consumers can see how
    stale the cached readings are. Introduced in v0.5.4 as the replacement
    for the in_standby/data_as_of attributes on the Health sensor, which
    were removed in v1.0.
    """

    _attr_has_entity_name = True
    _attr_name = "Standby"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True

    def __init__(
        self,
        coordinator: SmartSnifferCoordinator,
        drive_id: str,
        drive_data: dict[str, Any],
    ) -> None:
        super().__init__(coordinator)
        self._drive_id = drive_id
        model  = drive_data.get("model", "Unknown Drive")
        self._attr_unique_id = (
            f"{coordinator.config_entry.entry_id}_{drive_id}_standby"
        )
        self._attr_device_info = drive_device_info(
            coordinator, drive_id, drive_data,
            model.split()[0] if model else "Unknown",
        )

    @property
    def is_on(self) -> bool:
        """Return True when the drive is in standby."""
        drive_data = self.coordinator.data.get(self._drive_id) or {}
        return bool(drive_data.get("in_standby", False))

    @property
    def icon(self) -> str:
        return "mdi:sleep" if self.is_on else "mdi:power"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self.is_on:
            return {}
        drive_data = self.coordinator.data.get(self._drive_id) or {}
        return {"data_as_of": drive_data.get("last_updated", "unknown")}


# ---------------------------------------------------------------------------
# ZFS pool binary sensors (GH #50)
# ---------------------------------------------------------------------------

class ZfsPoolDataErrorsSensor(ZfsPoolEntity, BinarySensorEntity):
    """On when zpool reports permanent data errors in the pool.

    Off for "errors: No known data errors". Unknown when zpool printed no
    errors line, which happens when the pool's configuration cannot be read.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: SmartSnifferCoordinator, pool_name: str) -> None:
        super().__init__(coordinator, pool_name, "pool_data_errors")

    @property
    def is_on(self) -> bool | None:
        pool = self._pool
        count = data_errors(pool) if pool is not None else None
        return None if count is None else count > 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        pool = self._pool
        return {"data_errors": data_errors(pool)} if pool is not None else {}


class ZfsPoolProblemSensor(ZfsPoolMissingAwareEntity, BinarySensorEntity):
    """On when the pool is unhealthy, with the reasons as an attribute.

    Unhealthy means a state other than ONLINE, any read, write or checksum
    error, data errors, or a problem vdev; the problem vdevs are named in the
    reasons and listed in full under problem_devices. The status text ("Some
    supported and requested features are not enabled") never counts. Also on
    when the pool is missing. See pool_health.py.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: SmartSnifferCoordinator, pool_name: str) -> None:
        super().__init__(coordinator, pool_name, "pool_problem")

    @property
    def is_on(self) -> bool | None:
        pool = self._pool
        if pool is not None:
            return bool(pool_problems(pool))
        return True if self._missing else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        pool = self._pool
        if pool is None:
            if self._missing:
                return {"reasons": [MISSING_REASON], "issue_count": 1, "problem_devices": []}
            return {}
        reasons = pool_problems(pool)
        return {
            "reasons": list(reasons),  # [] when healthy (v1.0)
            "issue_count": len(reasons),
            "problem_devices": problem_devices(pool),
        }


# ---------------------------------------------------------------------------
# Agent connectivity binary sensor
# ---------------------------------------------------------------------------

class AgentStatusBinarySensor(
    CoordinatorEntity[AgentHealthCoordinator], BinarySensorEntity
):
    """Binary sensor showing whether the agent is reachable.

    device_class CONNECTIVITY: on = connected, off = disconnected.
    Because this entity uses AgentHealthCoordinator (which never raises
    UpdateFailed), it stays available even when the agent is offline --
    it just flips to "off".
    """

    _attr_has_entity_name = True
    _attr_name = "Agent Status"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_registry_enabled_default = True
    _attr_icon = "mdi:lan-connect"

    def __init__(
        self,
        coordinator: AgentHealthCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_agent_status"
        self._attr_device_info = agent_device_info(entry)

    @property
    def is_on(self) -> bool:
        """Return True when the agent is reachable."""
        return self.coordinator.data.get("connected", False)

    @property
    def icon(self) -> str:
        if self.is_on:
            return "mdi:lan-connect"
        return "mdi:lan-disconnect"


class AuthActiveBinarySensor(
    CoordinatorEntity[AgentHealthCoordinator], BinarySensorEntity
):
    """Binary sensor showing whether token auth is configured for this agent.

    Reads from the config entry data, not from the agent. Diagnostic only.
    """

    _attr_has_entity_name = True
    _attr_name = "Auth Active"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: AgentHealthCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_auth_active"
        self._attr_device_info = agent_device_info(entry)

    @property
    def is_on(self) -> bool:
        """Return True when a token is configured."""
        return bool(self._entry.data.get(CONF_TOKEN, ""))

    @property
    def icon(self) -> str:
        return "mdi:lock" if self.is_on else "mdi:lock-open-variant"
