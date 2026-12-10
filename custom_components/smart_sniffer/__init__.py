"""SMART Sniffer — Home Assistant integration for monitoring disk SMART health.

This integration polls one or more smartha-agent REST endpoints and exposes
each physical drive as a HA Device with sensors for SMART attributes, a
binary_sensor for official SMART health, and an enum sensor for the
proactive Attention Needed assessment.
"""

from __future__ import annotations

import copy
import logging
from functools import partial
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from . import app_presence, poll_failure
from .agent_identity import ENTRY_IDENTITY_KEYS
from .attention import evaluate_attention, get_thresholds
from .const import (
    AGENT_DEVICE_ID,
    DOMAIN,
    FILESYSTEMS_KEY,
    SERVICE_GET_DRIVE_DATA,
    STORE_KEY_PREFIX,
    STORE_VERSION,
)
from .device_naming import NAMED_HOST, agent_device_info, async_sync_names, display_host
from .device_removal import (
    our_identifier,
    refusal_placeholders,
    removable,
    reported_drive_ids,
    reported_filesystem_count,
    reported_pool_names,
)
from .coordinator import AgentHealthCoordinator, SmartSnifferCoordinator, \
    dismiss_entry_notifications
from .panel_data import SIGNAL_PANEL_UPDATE, keep_view, panel_data, utc_text
from .panel_view import THRESHOLD_MAX, clean_stored_thresholds
from .source import agent_address, is_replica_data

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.UPDATE]

# Set up only from config entries; no YAML.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Once per Home Assistant run: the get_drive_data service (v1.0: here,
    so it stays registered with no entry loaded) and the SMART Sniffer panel
    (v0.9). Guarded: whatever happens there, the entries are set up and
    monitored."""
    async_register_services(hass)
    try:
        # v1.3: a removed SMART Sniffer App (app_presence.py).
        app_presence.async_setup(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("SMART Sniffer: the removed App check could not be set up")
    try:
        from .panel_setup import async_setup_panel  # noqa: PLC0415

        await async_setup_panel(hass)
    except Exception:  # noqa: BLE001 - the panel never stops monitoring
        _LOGGER.exception("SMART Sniffer panel could not be set up; monitoring continues")
    # The SMART Sniffer App's old Replica machines go once Home Assistant
    # runs (replica.py); Replicas now live in the integration.
    try:
        from .replica import async_schedule_legacy_removal  # noqa: PLC0415

        async_schedule_legacy_removal(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("SMART Sniffer: old Replica machines not checked")
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Entry versions (v1.0, J8). Version 1 with any minor version loads as
    it is: a later 1.x minor only adds keys this release ignores, so a user
    who goes back to 1.0 keeps working entries. Version 2 and up come from a
    newer integration that changed the data in a way this one cannot read:
    refused, and Home Assistant shows the entry as a migration error until
    that integration is back."""
    if entry.version == 1:
        return True
    _LOGGER.error(
        "SMART Sniffer entry %s is version %s.%s, from a newer SMART Sniffer; this one "
        "reads version 1 only. Install the newer integration again",
        entry.title, entry.version, getattr(entry, "minor_version", 1),
    )
    return False


def async_register_services(hass: HomeAssistant) -> None:
    """smart_sniffer.get_drive_data, registered once per run (async_setup)
    and never removed: with no agent loaded it answers with a clear error."""
    if hass.services.has_service(DOMAIN, SERVICE_GET_DRIVE_DATA):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_DRIVE_DATA,
        partial(_handle_get_drive_data, hass),
        schema=vol.Schema({vol.Required("config_entry_id"): str}),
        supports_response=SupportsResponse.ONLY,
    )


async def _handle_get_drive_data(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """smart_sniffer.get_drive_data: one agent's cached data, for scripts and
    AI. The response is documented in docs/get-drive-data.md; keys are only
    added within 1.x. ``uptime`` is the deprecated name of ``uptime_seconds``
    (both through 1.x, docs/internal/process/deprecations.md)."""
    entry_id: str = call.data["config_entry_id"]
    domain_data = {k: v for k, v in hass.data.get(DOMAIN, {}).items()
                   if isinstance(v, dict) and "coordinator" in v}
    if entry_id not in domain_data:
        if not domain_data:
            raise ServiceValidationError(
                "No SMART Sniffer agent is loaded. Check Settings > Devices & services."
            )
        raise ServiceValidationError(
            f"No loaded SMART Sniffer entry with ID {entry_id}. Pick an agent that is set up."
        )
    coord = domain_data[entry_id]["coordinator"]
    health = domain_data[entry_id]["health_coordinator"]

    drives: dict[str, Any] = {}
    for drive_id, drive_data in (coord.data or {}).items():
        if drive_id.startswith("_"):
            continue
        state, severity, reasons, accepted = evaluate_attention(
            drive_data, get_thresholds(coord.config_entry, drive_id)
        )
        drives[drive_id] = {
            "model": drive_data.get("model"),
            "serial": drive_data.get("serial"),
            "protocol": drive_data.get("protocol"),
            "device_path": drive_data.get("device_path"),
            "attention": {
                # Lower case as the Attention sensor shows it (v1.0, J2).
                "state": state.lower() if isinstance(state, str) else state,
                "severity": severity,
                "reasons": list(reasons or []),
                "accepted": list(accepted or []),
            },
            "smart_data": drive_data.get("smart_data"),
            # v0.8.0 agents; absent from older ones. No identifiers.
            "device_statistics": drive_data.get("device_statistics"),
            "derived": drive_data.get("derived"),
        }

    raw_filesystems: list[dict[str, Any]] = (coord.data or {}).get(FILESYSTEMS_KEY, [])
    filesystems = [
        {
            "mountpoint": fs.get("mountpoint"),
            "total_bytes": fs.get("total_bytes"),
            "used_bytes": fs.get("used_bytes"),
            "use_percent": fs.get("use_percent"),
        }
        for fs in raw_filesystems
    ]

    health_data = health.data or {}
    uptime = health_data.get("uptime_seconds")
    return {
        "agent": {
            "name": health.config_entry.title,
            "host": health.host,
            "os": health_data.get("os"),
            "uptime_seconds": uptime,
            "uptime": uptime,  # deprecated in 1.0, removed in 2.0: use uptime_seconds
            "version": health_data.get("version"),
        },
        "drives": drives,
        "filesystems": filesystems,
    }


def _panel_hooks(hass: HomeAssistant, entry: ConfigEntry,
                 coordinator: SmartSnifferCoordinator,
                 health_coordinator: AgentHealthCoordinator) -> None:
    """Tell the panel about every poll of this entry (v0.9): the time of the
    last one that answered, and a signal its open pages listen to. Never
    raises; the panel only reads what entries publish.

    Every poll that answered also keeps the machine's view for the panel
    (v1.2), so after a restart with the machine down the page shows its
    last answer, and the time of it, even if no page was open before.
    "Not answering" is this drive poll failing; the separate health check
    of the agent never stands in for it.

    A failed poll of the SMART Sniffer App's machine also asks whether the
    App is still installed (v1.3, app_presence.py); a poll that answered
    clears that."""
    try:
        pd = panel_data(hass)
        if coordinator.last_update_success:
            pd.read_at[entry.entry_id] = utc_text()
            keep_view(hass, entry)

        def on_update() -> None:
            if coordinator.last_update_success:
                pd.read_at[entry.entry_id] = utc_text()
                keep_view(hass, entry)
                app_presence.async_clear(hass, entry.entry_id)
            else:
                # Its listeners hear only the first failure of a run, so
                # the check goes on by itself while the polls fail.
                app_presence.async_watch_failing(
                    hass, entry, lambda: not coordinator.last_update_success)
            async_dispatcher_send(hass, SIGNAL_PANEL_UPDATE, entry.entry_id)

        def on_health() -> None:
            async_dispatcher_send(hass, SIGNAL_PANEL_UPDATE, entry.entry_id)

        entry.async_on_unload(coordinator.async_add_listener(on_update))
        entry.async_on_unload(health_coordinator.async_add_listener(on_health))
        async_dispatcher_send(hass, SIGNAL_PANEL_UPDATE, entry.entry_id)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("SMART Sniffer panel: entry %s not linked", entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up SMART Sniffer from a config entry."""
    # The Device Statistics hold and announcement records (devstat.py), loaded
    # before the first refresh so that refresh already merges against them and
    # a drive announced before a restart is not announced again.
    from . import replica as replica_mod  # noqa: PLC0415

    if replica_mod.is_legacy_app_replica(entry):
        # The SMART Sniffer App's old Replica machine: never polled again,
        # removed (with a one-time note) instead.
        replica_mod.async_schedule_legacy_removal(hass)
        raise ConfigEntryNotReady("Replicas moved into the integration")
    _fix_stored_thresholds(hass, entry)
    # The Replica machine (v0.9) reads the replica engine in process.
    source = await replica_mod.async_source(hass, entry) if is_replica_data(entry.data) else None

    replica_kw = {"replica": source} if source is not None else {}

    store = Store(hass, STORE_VERSION, _store_key(entry.entry_id))
    coordinator = SmartSnifferCoordinator(hass, entry, store, await store.async_load(),
                                          **replica_kw)
    try:
        await coordinator.async_config_entry_first_refresh()
        health_coordinator = AgentHealthCoordinator(hass, entry, **replica_kw)
        await health_coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        # v1.3: is the SMART Sniffer App of this machine still installed?
        # Home Assistant's retry backoff paces the question.
        app_presence.async_check_after_failure(hass, entry)
        raise
    app_presence.async_clear(hass, entry.entry_id)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "health_coordinator": health_coordinator,
        "replica": source,
    }

    _panel_hooks(hass, entry, coordinator, health_coordinator)

    # Register the agent device up front, before any platform loads (#24).
    # Drive and filesystem devices point at it with via_device, and HA only
    # resolves that link if the parent already exists in the device registry.
    # Platforms are set up concurrently, so creating it here is the only way
    # to guarantee the parent is present whichever platform registers first.
    agent_device = device_registry.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **agent_device_info(entry)
    )
    # Its registry id, which is what via_device_id takes. Stored rather than
    # looked up again per entity, and refreshed on every setup so a reload
    # cannot leave a stale id behind.
    hass.data[DOMAIN][entry.entry_id][AGENT_DEVICE_ID] = agent_device.id

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Device names start with the host (GH #50). The entities' device info
    # names the devices they are added to; this also renames the ones whose
    # entities are all disabled. Never raises.
    async_sync_names(hass, entry)

    # Reload the integration when options are changed via the UI, but not
    # when the coordinator only stored what it learned about the agent, and
    # only refresh when the thresholds changed.
    hass.data[DOMAIN][entry.entry_id][_SETTINGS] = _settings(entry)
    hass.data[DOMAIN][entry.entry_id][_THRESHOLDS] = _thresholds(entry)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    device_entry: device_registry.DeviceEntry,
) -> bool:
    """Whether the user may delete this device from the integration.

    Defining this function is what puts a Delete button on the integration's
    devices at all, which is why the v0.6.2 note about deleting ghost devices
    could not be followed: without it Home Assistant offers no such button.

    Core shows the button on every device of the entry and asks here only once
    the user confirms. Returning False gets core's fixed "rejected by
    integration" message, so a refusal is raised instead, as a translated
    HomeAssistantError that core passes to the frontend unchanged. The reason is
    also logged, because not every page shows it: in frontend 20260826.7 the
    integration page's device row renders it, while the device page renders a
    plain error object as "[object Object]" whatever is raised.

    A drive deleted while it is still attached re-registers on the next poll.
    """
    coordinator = (hass.data.get(DOMAIN, {}).get(config_entry.entry_id) or {}).get(
        "coordinator"
    )
    data = getattr(coordinator, "data", None)
    agent_reporting = bool(coordinator is not None and coordinator.last_update_success)

    decision = removable(
        device_entry.identifiers,
        config_entry.entry_id,
        reported_drive_ids(data),
        reported_filesystem_count(data),
        agent_reporting,
        reported_pool_names(data),
    )
    # The log names a drive by its model: its device name carries the serial.
    name = (device_entry.model if device_entry.serial_number else None) or (
        device_entry.name or device_entry.id
    )

    if decision.allowed:
        _LOGGER.info("Removing device %s: %s", name, decision.reason)
        # A removed pool device is a pool gone on purpose: dismiss its
        # notification and never report it missing again.
        pool = refusal_placeholders(device_entry.identifiers, config_entry.entry_id).get("pool")
        if pool is not None and coordinator is not None:
            coordinator.forget_pool(pool)
        # Whatever it was, forget what was created for it, so it is built
        # again if it comes back; a drive also loses its held Device
        # Statistics readings and its announcement records.
        identifier = our_identifier(device_entry.identifiers)
        if identifier is not None and coordinator is not None:
            coordinator.forget_device(identifier, device_entry.serial_number)
        return True

    _LOGGER.warning("Refusing to remove device %s: %s", name, decision.reason)
    if decision.translation_key is None:
        return False
    # A pool refusal names the pool as well as the host.
    extra = refusal_placeholders(device_entry.identifiers, config_entry.entry_id)
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=decision.translation_key,
        translation_placeholders={"host": _display_host(config_entry, coordinator), **extra},
    )


def _display_host(config_entry: ConfigEntry, coordinator: Any) -> str:
    """The host as the integration already shows it to users.

    The coordinator derives it from the entry title, falling back to the
    address, and uses it in the agent-update repair notice: the user must
    find the entry by it, so it is not the device names' host label. Without
    a coordinator the address is the next best thing.
    """
    hostname = getattr(coordinator, "_hostname", None)
    if hostname:
        return str(hostname)
    return str(agent_address(config_entry.data) or config_entry.title)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a SMART Sniffer config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
        app_presence.async_clear(hass, entry.entry_id)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The entry is deleted: delete its Device Statistics Store with it,
    dismiss its drives' and pools' notifications, and forget what the panel
    kept of it (its last view, label, names and order). A removed App
    issue goes with it (v1.3)."""
    app_presence.async_forget(hass, entry.entry_id)
    poll_failure.forget(hass, entry.entry_id)
    await Store(hass, STORE_VERSION, _store_key(entry.entry_id)).async_remove()
    try:
        # Its drives' and pools' notifications go with it (v1.1: removing
        # the Replica's last card left its drive's notification behind).
        dismiss_entry_notifications(hass, entry.entry_id)
    except Exception:  # noqa: BLE001 - never stops the removal
        _LOGGER.exception("SMART Sniffer: the notifications of %s were not dismissed",
                          entry.entry_id)
    if is_replica_data(entry.data):
        try:
            from .replica import async_forget_entry  # noqa: PLC0415

            await async_forget_entry(hass, entry.entry_id)
        except Exception:  # noqa: BLE001 - never stops the removal
            _LOGGER.exception("SMART Sniffer: the Replica's picks were not removed")
    try:
        pd = panel_data(hass)
        pd.forget(entry.entry_id)
        await pd.views.async_remove(entry.entry_id)
        await pd.state.async_forget_entry(entry.entry_id)
    except Exception:  # noqa: BLE001 - never stops the removal
        _LOGGER.exception("SMART Sniffer panel: %s not forgotten", entry.entry_id)
    try:
        # A machine the SMART Sniffer App handed over is never made again.
        from .panel_import import async_forget_entry as forget_import  # noqa: PLC0415

        await forget_import(hass, entry.entry_id)
    except Exception:  # noqa: BLE001 - never stops the removal
        _LOGGER.exception("SMART Sniffer: the App handover record of %s not updated",
                          entry.entry_id)


def _store_key(entry_id: str) -> str:
    return f"{STORE_KEY_PREFIX}.{entry_id}"


# Key under hass.data[DOMAIN][entry_id]: the entry as set up, less the agent
# identity the coordinator keeps (agent_identity.ENTRY_IDENTITY_KEYS) and the
# thresholds.
_SETTINGS = "settings_at_setup"

# Key under hass.data[DOMAIN][entry_id]: the per-drive thresholds in force.
# Everything that uses them reads them from the entry when it runs
# (attention.get_thresholds), so a change needs a refresh, not a reload.
_THRESHOLDS = "thresholds_applied"

# No name sync has completed for the entry yet.
_UNNAMED = object()


def _settings(entry: ConfigEntry) -> tuple[Any, ...]:
    data = {
        k: v
        for k, v in entry.data.items()
        if k not in ENTRY_IDENTITY_KEYS and k != "thresholds"
    }
    return (entry.title, entry.unique_id, data, dict(entry.options))


def _fix_stored_thresholds(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Bring every stored threshold within 0 to THRESHOLD_MAX (#76).

    Before 1.1 nothing capped a threshold, and Home Assistant writes all
    config entries in one file with an encoder that refuses integers beyond
    64 bits: one huge value kept every integration's settings from being
    saved. A value stored that way (or by hand) is lowered to THRESHOLD_MAX
    here, before anything reads it; one below 0 is dropped.
    """
    fixed = clean_stored_thresholds(entry.data.get("thresholds"))
    if fixed is None:
        return
    _LOGGER.warning(
        "A stored threshold of %s was outside 0 to %s and has been corrected",
        entry.title, f"{THRESHOLD_MAX:,}",
    )
    hass.config_entries.async_update_entry(entry, data={**entry.data, "thresholds": fixed})


def _thresholds(entry: ConfigEntry) -> dict[str, Any]:
    return copy.deepcopy(entry.data.get("thresholds") or {})


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload integration when options change (token, port, interval).

    An update that only stored what the coordinator learned about the agent
    (coordinator._store_identity) changes nothing the entry was set up with,
    so it does not reload. When it changed the host label (the agent reported
    a new host name, or its first), the devices are renamed instead.

    A threshold save (the options flow's threshold form) does not reload
    either: the drives are polled again and judged by the new thresholds,
    and nothing is unloaded. Thresholds saved together with any other
    change reload, which applies both.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}
    at_setup = entry_data.get(_SETTINGS)
    if at_setup is not None and at_setup == _settings(entry):
        if entry_data.get(NAMED_HOST, _UNNAMED) != display_host(entry):
            async_sync_names(hass, entry)
        thresholds = _thresholds(entry)
        if entry_data.get(_THRESHOLDS, {}) != thresholds:
            entry_data[_THRESHOLDS] = thresholds
            await entry_data["coordinator"].async_request_refresh()
        return
    await hass.config_entries.async_reload(entry.entry_id)
