"""DataUpdateCoordinator for SMART Sniffer.

Polls the smartha-agent REST API at the configured interval and caches the
result so that all entities read from a single, consistent snapshot.

Persistent notifications
------------------------
After each successful poll the coordinator evaluates attention state for
every drive (using the shared attention.py module) and compares it to the
previous state. When a drive's state changes it fires or dismisses a HA
persistent_notification automatically — no user automation required.

Transition rules:
  first poll         Record baseline, no notification (the Replica: notify
                     a MAYBE or YES drive or an unhealthy pool at once).
  NO  → MAYBE       Fire ⚠️ WARNING notification.
  NO  → YES         Fire 🔴 CRITICAL notification.
  MAYBE → YES       Update notification to escalate.
  YES → MAYBE       Update notification to de-escalate.
  YES/MAYBE → NO    Dismiss notification (resolved).
  * → UNSUPPORTED   Fire ℹ️ informational notification (once).
  UNSUPPORTED → *   Dismiss informational notification.

A drive that gave SMART data before and has stopped (GH #61, see
smart_presence.py) is not UNSUPPORTED: no notification, a log line when it
stops and when it is back, and the state before the loss kept as the
baseline, so returning to it raises nothing. Since a drive that never gave
SMART data is UNSUPPORTED from its first poll, which is a silent baseline,
this means the informational notification is no longer raised at all.

Notification IDs are stable: smart_sniffer_attention_{drive_id}

One exception to the first-poll rule (D11, v0.8.0): a reason that only the
drive's Device Statistics could give (it ends "from device statistics") and
that was never announced for that drive raises the notification on the first
poll too, with a line saying so. Announcements are kept in the entry's Store,
so a restart does not repeat them.

ZFS pools (GH #50) follow the same rules through pool_health.py: a pool that
goes from healthy to unhealthy raises a notification, a change in its reasons
updates it, and recovery dismisses it. A registered pool the agent stops
listing (exported, or failed to import) is missing, and raises a notification
under the same id, even on the first poll. IDs are
smart_sniffer_pool_{entry_id}_{pool name}.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

import aiohttp

from homeassistant.components.persistent_notification import (
    async_create as pn_create,
    async_dismiss as pn_dismiss,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .agent_identity import ENTRY_AGENT_HOSTNAME, identity_changes, norm_host
from .agent_update import agent_behind
from .agent_version import agent_is_outdated, display_version
from .attention import (
    HOLD_KEY,
    SEVERITY_CRITICAL,
    STATE_MAYBE,
    STATE_NO,
    STATE_UNSUPPORTED,
    STATE_YES,
    drive_log_name,
    evaluate_attention,
    get_thresholds,
    hold_flags,
    hold_update,
)
from .const import (
    AGENT_INSTALL_URL,
    AGENT_RELEASES_URL,
    CONF_TOKEN,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LATEST_AGENT_VERSION,
    MIN_AGENT_VERSION,
    POOLS_KEY,
    POOLS_MISSING_KEY,
    STORE_SAVE_DELAY,
)
from .devstat import (
    ANNOUNCEMENT_LINE,
    DEVSTAT_KEY,
    announcement_records,
    baseline_announcement,
    forget_serial,
    merge_devstat,
    normalize_store,
)
from .device_link import device_entry_ids, devices_with_identifier
from .device_removal import our_identifier
from .host_name import app_kind_change, entry_host, is_app_entry, legacy_host
from .entity_plan import DriveClass, EntitySpec, forget_device as forget_created
from .smart_presence import EVENT_BACK, EVENT_LOST, SmartPresence
from .source import REPLICA_LABEL, agent_address, agent_port, is_replica_data
from . import poll_failure
from .replica_engine import ReplicaError as ReplicaUnavailable
from .poll_timeout import AGENT_POLL_TIMEOUT, PollTimeouts
from .pool_health import (
    advertises_pools,
    build_missing_notification as build_pool_missing_notification,
    build_notification as build_pool_notification,
    fetch_pools,
    missing_pools,
    notification_actions as pool_notification_actions,
    notification_id as pool_notification_id,
    pool_name_from_identifier,
    registered_pool_names as pool_names_in_registry,
)

_LOGGER = logging.getLogger(__name__)

_NOTIF_PREFIX = "smart_sniffer_attention_"


def _notif_id(drive_id: str) -> str:
    return f"{_NOTIF_PREFIX}{drive_id}"


def _drive_elsewhere(hass: HomeAssistant, entry_id: str, drive_id: str) -> bool:
    """Whether another SMART Sniffer entry has a device for this drive.

    A drive's notification id is the drive's own, not the entry's: the same
    drive read by two machines (shared storage) has one notification, and
    it is not this entry's to dismiss while another one still reads it.
    """
    others: set[str] = set()
    try:
        registry = dr.async_get(hass)
        for device in devices_with_identifier(registry, (DOMAIN, drive_id)):
            others |= device_entry_ids(device)
    except Exception:  # noqa: BLE001 - no registry: nothing else reads it
        return False
    others.discard(entry_id)
    for other in others:
        entry = hass.config_entries.async_get_entry(other)
        if entry is not None and entry.domain == DOMAIN:
            return True
    return False


def dismiss_drive_notification(hass: HomeAssistant, entry_id: str, drive_id: str) -> None:
    """Dismiss a drive's attention notification, unless another entry
    still reads the drive."""
    if not _drive_elsewhere(hass, entry_id, drive_id):
        pn_dismiss(hass, _notif_id(drive_id))


def dismiss_entry_notifications(hass: HomeAssistant, entry_id: str) -> None:
    """The entry is deleted: dismiss the notifications of its drives and
    pools (a Replica's last card takes the whole entry with it). Read from
    the device registry, which still holds the entry's devices while the
    integration's async_remove_entry runs; the coordinator is gone by then.
    """
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry_id):
        identifier = our_identifier(device.identifiers)
        if identifier is None or identifier in (f"{entry_id}_agent", f"{entry_id}_filesystems"):
            continue
        pool = pool_name_from_identifier(identifier, entry_id)
        if pool is not None:
            pn_dismiss(hass, pool_notification_id(entry_id, pool))
            continue
        dismiss_drive_notification(hass, entry_id, identifier)


def _build_notification(
    drive_data: dict[str, Any],
    state: str,
    severity: str,
    reasons: list[str],
    host: str | None = None,
) -> tuple[str, str]:
    """Return (title, message) for a persistent notification.

    The title starts with the host (coordinator.notice_host), so a drive
    model two machines share is told apart: "nas1: <drive> needs attention".
    """
    model  = drive_data.get("model", "Unknown Drive")
    serial = drive_data.get("serial", "")
    label  = f"{model} ({serial})" if serial else model
    prefix = f"{host}: " if host else ""

    if state == STATE_UNSUPPORTED:
        title   = f"ℹ️ {prefix}SMART monitoring unavailable for {label}"
        message = (
            "SMART Sniffer cannot read health data from this drive. "
            "This commonly happens with USB enclosures that block SMART "
            "passthrough. Health monitoring is not available for this drive."
        )
        return title, message

    if severity == SEVERITY_CRITICAL:
        icon    = "🔴"
        urgency = "**CRITICAL — Back up your data immediately.**"
    else:
        icon    = "⚠️"
        urgency = "**WARNING — Monitor closely and plan for replacement.**"

    bullet_list = "\n".join(f"• {r}" for r in reasons)
    title   = f"{icon} {prefix}{label} needs attention"
    message = f"{urgency}\n\n{bullet_list}"
    return title, message


class SmartSnifferCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch SMART drive data from the agent and make it available to entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        store: Store | None = None,
        stored: Any = None,
        replica: Any = None,
    ) -> None:
        # The Replica machine (v0.9) has no address: its source is the
        # replica engine in this process (replica.ReplicaSource).
        self._replica = replica
        self.host:  str = agent_address(entry.data) or REPLICA_LABEL
        self.port:  int = agent_port(entry.data) or 0
        self.token: str = entry.data.get(CONF_TOKEN, "")
        interval = entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)

        # The host as the entry title shows it, for the agent update repair
        # and the device removal refusal, where the user must find the entry:
        # the title's text if it looks like "SMART Sniffer (hostname)",
        # otherwise the address. Device names and notifications use
        # display_host instead.
        self._hostname: str = legacy_host(entry.title, self.host)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
        )

        # Track the last known attention state and reasons per drive for
        # transition detection. None = drive not yet seen (first poll baseline).
        self._prev_state: dict[str, str | None] = {}
        self._prev_reasons: dict[str, list[str]] = {}

        # The same for ZFS pools: pool name -> its problem reasons at the last
        # poll that could read them ([] = healthy). A name absent = not seen.
        self._prev_pool_reasons: dict[str, list[str]] = {}

        # Device Statistics (devstat.py): the held readings per drive and the
        # D11 announcement records, loaded from the entry's Store before the
        # first refresh and written back, delayed, when they change.
        self._store = store
        self._devstat = normalize_store(stored)
        # When a prompt save (delay=1) is due, as time.monotonic(): a routine
        # save asked for before then must not push it back by the long delay.
        self._prompt_save_due = 0.0

        # Entity plan (entity_plan.py): what each platform has created, by
        # unique id, and each drive's class from its first plan.
        self.created: dict[str, dict[str, EntitySpec]] = {}
        self.drive_classes: dict[str, DriveClass] = {}

        # Which drives gave SMART data this run, and which have lost it
        # (smart_presence.py, GH #61). The attention sensors read it.
        self.smart_presence = SmartPresence()

        # A poll that times out names the agent and the request, once
        # (poll_timeout.py).
        # The timeout message only: the failure and its recovery are logged
        # once per run by poll_failure (v1.3.1), for every kind of failure.
        self._timeouts = PollTimeouts(None, self.host, self.port, AGENT_POLL_TIMEOUT)

        # Whether "this address now answers as another agent" was logged.
        self._other_agent_logged = False

    @property
    def _notifies_first_poll(self) -> bool:
        """Whether a drive or pool raises its notification when first seen:
        only on the Replica, whose drives are picked to be looked at. Real
        agents keep the first-poll baseline."""
        return getattr(self, "_replica", None) is not None

    @property
    def display_host(self) -> str | None:
        """The host label in device names (host_name.entry_host)."""
        entry = self.config_entry
        return entry_host(
            entry.data, getattr(entry, "title", None), getattr(entry, "source", None)
        )

    @property
    def notice_host(self) -> str:
        """The host named in notifications. The title's host stands in only
        while an HA App entry's kind is not known yet."""
        return self.display_host or self._hostname

    @property
    def _base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def _headers(self) -> dict[str, str]:
        if self.token:
            return {"Authorization": f"Bearer {self.token}"}
        return {}

    def _warn_duplicate_filesystem_ids(self, filesystems: Any) -> None:
        """One warning per run when an agent lists two filesystems under one
        id (agents before 1.0: btrfs subvolumes and bind mounts share their
        UUID's id). Only the first of them gets a sensor; agent 1.0 gives
        the others ids of their own."""
        if getattr(self, "_fs_dup_warned", False) or not isinstance(filesystems, list):
            return
        ids = [fs.get("id") for fs in filesystems if isinstance(fs, dict)]
        dupes = sorted({i for i in ids if isinstance(i, str) and ids.count(i) > 1})
        if dupes:
            self._fs_dup_warned = True
            _LOGGER.warning(
                "SMART Sniffer %s: the agent lists several filesystems under one id (%s); "
                "only the first of each has a Disk Usage sensor. Agent 1.0 gives each its own id",
                self.host, ", ".join(dupes),
            )

    def _check_agent_version(self, agent_version: str,
                             health: dict[str, Any] | None = None) -> None:
        """Create or clear the repair issues about the agent's version. Never
        for the Replica, which is no agent to update.

        - agent_outdated (an error): below MIN_AGENT_VERSION, or no version
          read; the integration may not work with it.
        - agent_update_available (a warning, v1.0, #68): at or above the
          minimum but behind LATEST_AGENT_VERSION. Not for the SMART Sniffer
          App's agent, which the Supervisor updates with the App. The
          agent's update entity (update.py) gives that machine's command.
        Only one of the two at a time.
        """
        if getattr(self, "_replica", None) is not None:
            return
        issue_id = f"agent_outdated_{self.host}"
        update_id = f"agent_update_available_{self.host}"

        if not agent_version or agent_is_outdated(agent_version, MIN_AGENT_VERSION):
            async_delete_issue(self.hass, DOMAIN, update_id)
            async_create_issue(
                self.hass,
                domain=DOMAIN,
                issue_id=issue_id,
                is_fixable=False,
                severity=IssueSeverity.ERROR,
                translation_key="agent_outdated",
                translation_placeholders={
                    "hostname": self._hostname,
                    "current_version": display_version(agent_version) or "unknown",
                    "min_version": MIN_AGENT_VERSION,
                    "install_url": AGENT_INSTALL_URL,
                },
                learn_more_url=AGENT_RELEASES_URL,
            )
            return
        async_delete_issue(self.hass, DOMAIN, issue_id)
        entry = self.config_entry
        app_agent = is_app_entry(entry.data, entry.title, (health or {}).get("hostname"),
                                 source=getattr(entry, "source", None))
        if agent_behind(agent_version) and not app_agent:
            async_create_issue(
                self.hass,
                domain=DOMAIN,
                issue_id=update_id,
                is_fixable=False,
                severity=IssueSeverity.WARNING,
                translation_key="agent_update_available",
                translation_placeholders={
                    "hostname": self.notice_host,
                    "current_version": display_version(agent_version),
                    "latest_version": LATEST_AGENT_VERSION,
                },
                learn_more_url=AGENT_RELEASES_URL,
            )
        else:
            async_delete_issue(self.hass, DOMAIN, update_id)

    def _note_failure(self, err: BaseException, text: str | None = None) -> None:
        """Why this poll failed, for the Control Center (v1.3.1). Never raises."""
        try:
            poll_failure.note_failure(self.hass, self.config_entry.entry_id, self.host, self.port,
                                      err, _LOGGER, text)
        except Exception:  # noqa: BLE001 - the poll's own error is what matters
            _LOGGER.debug("SMART Sniffer: the failure of %s was not noted", self.host)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch drive list, then full details per drive.

        Returns a dict keyed by drive ID, plus a ``_filesystems`` key
        containing a list of filesystem info dicts (empty list when the
        agent is older or has no filesystems configured), a ``_pools`` key
        with the agent's ZFS pools (empty list when the agent does not
        advertise them, None when it does and the fetch failed), and a
        ``_pools_missing`` key naming the registered pools that list left out
        (None when it could not be read).

        After fetching, evaluates attention states and fires/dismisses
        notifications as needed.
        """
        replica = getattr(self, "_replica", None)
        session = async_get_clientsession(self.hass) if replica is None else None
        timeout = aiohttp.ClientTimeout(total=AGENT_POLL_TIMEOUT)

        async def _fetch(path: str) -> Any:
            """One agent request: over HTTP, or from the Replica in process."""
            if replica is not None:
                return await replica.get_json(path)
            async with session.get(
                f"{self._base_url}{path}",
                headers=self._headers,
                timeout=timeout,
            ) as resp:
                resp.raise_for_status()
                return await resp.json()

        # The request in flight, for the error messages. Requests whose
        # failure does not fail the poll (health, filesystems, pools) catch
        # their own timeouts below.
        path = "/api/drives"
        try:
            drives_list: list[dict[str, Any]] = await _fetch("/api/drives")

            result: dict[str, Any] = {}
            for drive_summary in drives_list:
                drive_id = drive_summary["id"]
                # Named in messages by its device path, not by its id (a
                # slug of the serial).
                path = f"/api/drives/{{id}} for {drive_log_name(drive_summary)}"
                result[drive_id] = await _fetch(f"/api/drives/{drive_id}")

            # Check agent version via /api/health (tiny payload, negligible overhead).
            fs_count = 0
            health: dict[str, Any] | None = None
            try:
                health = await _fetch("/api/health")
                agent_version = health.get("version", "")
                fs_count = health.get("filesystems", 0)
            except (aiohttp.ClientError, asyncio.TimeoutError, ReplicaUnavailable):
                # Health check failed — don't block the poll, but treat as
                # unknown version so the repair fires.
                agent_version = ""
                health = None

            self._check_agent_version(agent_version, health)

            # Fetch filesystem usage data when the agent supports it.
            # Older agents (pre-0.5.0) won't advertise filesystems in
            # /api/health and won't expose the endpoint — skip gracefully.
            filesystems: list[dict[str, Any]] = []
            if fs_count > 0:
                try:
                    filesystems = await _fetch("/api/filesystems")
                except (aiohttp.ClientError, asyncio.TimeoutError, ReplicaUnavailable):
                    _LOGGER.debug(
                        "SMART Sniffer: /api/filesystems fetch failed, skipping"
                    )

            self._warn_duplicate_filesystem_ids(filesystems)
            result["_filesystems"] = filesystems

            # ZFS pool status, when the agent advertises it (GH #50). Agents
            # without it, or with it off, do not list /api/pools in health
            # and are never asked. A failed fetch, or a failed health check,
            # stores None: pools unknown, not pools gone.
            async def _get_json(path: str) -> Any:
                try:
                    return await _fetch(path)
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, ReplicaUnavailable):
                    _LOGGER.debug("SMART Sniffer: %s fetch failed, skipping", path)
                    return None

            pools = await fetch_pools(health, _get_json) if health is not None else None
            result[POOLS_KEY] = pools
            result[POOLS_MISSING_KEY] = missing_pools(
                advertises_pools(health), pools, self.registered_pool_names()
            )

        except (asyncio.TimeoutError, TimeoutError) as err:
            # Caught before ClientError: aiohttp's own timeout errors are
            # both. Without this HA logs only "Timeout fetching
            # smart_sniffer data", with no host.
            message = self._timeouts.timed_out(path)
            self._note_failure(err, message)
            raise UpdateFailed(message) from err
        except aiohttp.ClientResponseError as err:
            self._note_failure(err)
            # The agent refused the password (or wants one) for its drives
            # (v0.9): Home Assistant asks the user for it (reauth) instead
            # of retrying forever. Health needs no password, so only the
            # drive requests get here with 401.
            if err.status in (401, 403):
                raise ConfigEntryAuthFailed(
                    f"The SMART Sniffer agent at {self.host}:{self.port} refused "
                    "the password" if self.token else
                    f"The SMART Sniffer agent at {self.host}:{self.port} wants a password"
                ) from err
            # Not {err}: its text carries the URL, and so the drive id.
            raise UpdateFailed(
                f"Error communicating with SMART Sniffer agent: {err.status}, "
                f"{err.message} on {path}"
            ) from err
        except aiohttp.ClientError as err:
            self._note_failure(err)
            raise UpdateFailed(
                f"Error communicating with SMART Sniffer agent: {err}"
            ) from err
        except ReplicaUnavailable as err:
            self._note_failure(err)
            raise UpdateFailed(f"The SMART Sniffer Replica could not be read: {err}") from err

        self._timeouts.succeeded()
        poll_failure.note_success(self.hass, self.config_entry.entry_id, self.host, self.port, _LOGGER)
        self._store_identity(health, drives_list)
        self._merge_devstat(result)
        self._apply_hold(result)
        await self._handle_attention_notifications(result)
        self._handle_pool_notifications(
            result.get(POOLS_KEY), result.get(POOLS_MISSING_KEY)
        )
        return result

    def _store_identity(self, health: Any, drives: Any) -> None:
        """Keep the agent's host name, drive digest and agent_id on the entry.

        Read from this entry's own host in this poll (agent_identity.
        identity_changes), and for an HA App entry whether it is the replica
        (host_name.app_kind_change). A rediscovery moves the entry to a new
        address only when the agent there matches what is kept here. The
        update listener does not reload the entry for these keys; it renames
        the devices when the host label changed.
        """
        entry = self.config_entry
        if is_replica_data(entry.data):
            return  # the Replica's identity is its own; nothing to learn
        changes, other_agent = identity_changes(entry.data, health, drives)
        if not other_agent:
            changes.update(
                app_kind_change({**entry.data, **changes}, entry.title, health)
            )
        if other_agent and not self._other_agent_logged:
            self._other_agent_logged = True
            _LOGGER.warning(
                "SMART Sniffer: %s:%s now answers as host %s, not %s as before. "
                "If the agent moved, delete this entry and add it again",
                self.host, self.port,
                (health or {}).get("hostname"), entry.data.get(ENTRY_AGENT_HOSTNAME),
            )
        if changes:
            old_name = norm_host(entry.data.get(ENTRY_AGENT_HOSTNAME))
            new_name = changes.get(ENTRY_AGENT_HOSTNAME)
            if old_name and new_name and old_name != norm_host(new_name):
                _LOGGER.info(
                    "SMART Sniffer: %s:%s host renamed from %s to %s",
                    self.host, self.port, old_name, new_name,
                )
            _LOGGER.debug("SMART Sniffer: %s:%s identity stored: %s",
                          self.host, self.port, sorted(changes))
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, **changes}
            )

    def _merge_devstat(self, result: dict[str, Any]) -> None:
        """Merge each drive's Device Statistics with the held copy (6.3).

        Stores the effective readings on the drive as ``_devstat``, which
        attention, the threshold form and the Data Written / Read sensors all
        read, and schedules a delayed save when a held value changed.
        """
        held = self._devstat["held"]
        changed = False
        for drive_id, drive_data in result.items():
            if drive_id.startswith("_") or not isinstance(drive_data, dict):
                continue
            effective, new_held = merge_devstat(drive_data, held.get(drive_id))
            drive_data[DEVSTAT_KEY] = effective
            if new_held and new_held != held.get(drive_id):
                held[drive_id] = new_held
                changed = True
        if changed:
            self._save_devstat()

    def _utcnow(self) -> Any:
        """Now, for the Attention hold (a hook the tests move)."""
        return dt_util.utcnow()

    def _apply_hold(self, result: dict[str, Any]) -> None:
        """The 24 h Attention hold (v1.4.0, #78 and #82): update each drive's
        record from this poll, keep it in the devstat Store (a restart or a
        reload keeps it), and put what is held now on the drive as HOLD_KEY,
        which every evaluate_attention caller reads. Only after a poll that
        answered: a failed poll raises before this."""
        hold = self._devstat.setdefault("hold", {})
        now = self._utcnow()
        changed = False
        prompt = False
        for drive_id, drive_data in result.items():
            if drive_id.startswith("_") or not isinstance(drive_data, dict):
                continue
            old = hold.get(drive_id)
            new = hold_update(old, drive_data, now)
            if new:
                if new != old:
                    hold[drive_id] = new
                    changed = True
            elif old is not None:
                del hold[drive_id]
                changed = True
            flags = hold_flags(new, now)
            # A hold that starts, escalates, rises or ends is written at once,
            # so a hard stop (power loss, a killed container) keeps it; a poll
            # that only moves a last-seen time waits for the long delay.
            if flags != hold_flags(old, now):
                prompt = True
            drive_data[HOLD_KEY] = flags
        if changed:
            self._save_devstat(delay=1 if prompt else STORE_SAVE_DELAY)

    def _save_devstat(self, delay: float = STORE_SAVE_DELAY) -> None:
        if self._store is None:
            return
        # The Store keeps one pending write, and each call sets its delay
        # anew: a routine save asked for while a prompt one is due keeps the
        # prompt one's time.
        now = time.monotonic()
        if self._prompt_save_due > now:
            delay = min(delay, self._prompt_save_due - now)
        if delay < STORE_SAVE_DELAY:
            self._prompt_save_due = now + delay
        self._store.async_delay_save(lambda: self._devstat, delay)

    def _record_announced(self, records: list[str]) -> None:
        announced = self._devstat["announced"]
        new = [r for r in records if r not in announced]
        if new:
            announced.extend(new)
            # An announcement is rare and must survive an unclean stop, or the
            # drive is announced again on the next start. Held readings can
            # wait for the long delay; this record is written straight away.
            self._save_devstat(delay=1)

    def forget_device(self, identifier: str, serial: str | None = None) -> None:
        """A device the user removed: forget what was created for it, its
        class, and, for a drive, its held readings and announcement records,
        so it starts afresh if it comes back."""
        forget_created(self.created, identifier)
        self.drive_classes.pop(identifier, None)
        self.smart_presence.forget(identifier)
        # Its attention notification goes with it; if the drive comes back
        # it is a first sighting again.
        if pool_name_from_identifier(identifier, self.config_entry.entry_id) is None:
            dismiss_drive_notification(self.hass, self.config_entry.entry_id, identifier)
            self._prev_state.pop(identifier, None)
            self._prev_reasons.pop(identifier, None)
        changed = self._devstat["held"].pop(identifier, None) is not None
        if self._devstat.setdefault("hold", {}).pop(identifier, None) is not None:
            changed = True
        announced = forget_serial(self._devstat["announced"], serial)
        if announced != self._devstat["announced"]:
            self._devstat["announced"] = announced
            changed = True
        if changed:
            self._save_devstat()

    def registered_pool_names(self) -> list[str]:
        """Pools with a device in the registry for this config entry.

        This is what "seen before" means for a pool: its device was created
        when its entities were. Removing the device is how a user tells the
        integration a pool is gone on purpose, so it is read fresh each poll.
        """
        entry_id = self.config_entry.entry_id
        devices = dr.async_entries_for_config_entry(dr.async_get(self.hass), entry_id)
        return pool_names_in_registry((device.identifiers for device in devices), entry_id)

    def forget_pool(self, name: str) -> None:
        """Drop a pool whose device the user removed: dismiss its notification
        and forget its state, so it is never reported missing again."""
        pn_dismiss(self.hass, pool_notification_id(self.config_entry.entry_id, name))
        self._prev_pool_reasons.pop(name, None)

    def _handle_pool_notifications(
        self,
        pools: list[dict[str, Any]] | None,
        missing: list[str] | None,
    ) -> None:
        """Raise, update or dismiss ZFS pool notifications after a poll."""
        actions, self._prev_pool_reasons = pool_notification_actions(
            self._prev_pool_reasons, pools, missing,
            first_sighting=self._notifies_first_poll,
        )
        entry_id = self.config_entry.entry_id
        for action in actions:
            notif_id = pool_notification_id(entry_id, action.name)
            if action.kind == "dismiss":
                _LOGGER.info("SMART Sniffer: ZFS pool %s attention cleared", action.name)
                pn_dismiss(self.hass, notif_id)
                continue
            if action.kind == "missing":
                _LOGGER.warning(
                    "SMART Sniffer: ZFS pool %s is no longer reported by the agent",
                    action.name,
                )
                title, message = build_pool_missing_notification(action.name, self.notice_host)
            else:
                _LOGGER.warning(
                    "SMART Sniffer: ZFS pool %s needs attention: %s",
                    action.name, "; ".join(action.reasons),
                )
                title, message = build_pool_notification(
                    action.name, self.notice_host, action.pool_lines, action.device_lines
                )
            pn_create(self.hass, message=message, title=title, notification_id=notif_id)

    async def _handle_attention_notifications(
        self, new_data: dict[str, Any]
    ) -> None:
        """Compare attention state to previous, fire/dismiss notifications."""
        current_drive_ids = {k for k in new_data if not k.startswith("_")}

        for drive_id, drive_data in new_data.items():
            if drive_id.startswith("_"):
                continue  # skip internal keys like _filesystems
            event = self.smart_presence.update(drive_id, drive_data)
            if event == EVENT_LOST:
                _LOGGER.warning(
                    "SMART Sniffer: %s still answers but stopped giving SMART "
                    "data (agent says: %s); its attention state is unknown until "
                    "it does again. A USB bridge or the driver that passes SMART "
                    "through it may have stopped working",
                    drive_log_name(drive_data),
                    drive_data.get("smart_unavailable_reason") or "no reason given",
                )
            elif event == EVENT_BACK:
                _LOGGER.info(
                    "SMART Sniffer: %s is giving SMART data again", drive_log_name(drive_data)
                )
            if self.smart_presence.is_lost(drive_id):
                # Not the "SMART Monitoring Unavailable" notification, which
                # blames the enclosure, and no change of baseline: the state
                # and reasons from before the loss stay, so SMART data
                # returning to them is not news.
                continue
            # The fourth value is deliberately ignored here. Accepted entries
            # must not reach the reasons comparison below, or an accepted value
            # drifting under its threshold would read as a change on every poll.
            state, severity, reasons, _ = evaluate_attention(
                drive_data, get_thresholds(self.config_entry, drive_id)
            )
            prev = self._prev_state.get(drive_id)

            if prev is None:
                # First observation — record baseline, no notification.
                _LOGGER.debug(
                    "SMART Sniffer: first observation of %s, state=%s",
                    drive_log_name(drive_data), state,
                )
                self._prev_state[drive_id] = state
                self._prev_reasons[drive_id] = reasons
                # Except for the Replica (v0.9): a drive is picked to see what
                # it raises, so a failing pick (and one added later) tells at
                # once. Its baseline is the pick itself, not a real drive's
                # history.
                if self._notifies_first_poll and state in (STATE_MAYBE, STATE_YES):
                    _LOGGER.info(
                        "SMART Sniffer: Replica drive %s requires attention: %s",
                        drive_log_name(drive_data), "; ".join(reasons),
                    )
                    title, message = _build_notification(
                        drive_data, state, severity, reasons, self.notice_host,
                    )
                    pn_create(self.hass, message=message, title=title,
                              notification_id=_notif_id(drive_id))
                    continue
                # Except (D11): a reason only Device Statistics could give,
                # never announced for this drive, is news even on the first
                # poll; otherwise a combined agent and integration upgrade
                # would turn a drive YES with nobody told. Announced once per
                # drive and reading, across restarts.
                announce, records = baseline_announcement(
                    reasons, drive_data.get("serial"), self._devstat["announced"]
                )
                if announce:
                    _LOGGER.warning(
                        "SMART Sniffer: %s now requires attention: %s",
                        drive_log_name(drive_data), "; ".join(reasons),
                    )
                    title, message = _build_notification(
                        drive_data, state, severity, reasons, self.notice_host,
                    )
                    pn_create(self.hass, message=f"{message}\n\n{ANNOUNCEMENT_LINE}",
                              title=title, notification_id=_notif_id(drive_id))
                    self._record_announced(records)
                continue

            prev_reasons = self._prev_reasons.get(drive_id, [])
            reasons_changed = sorted(reasons) != sorted(prev_reasons)

            if state == prev and not reasons_changed:
                continue  # No change in state or reasons.

            notif_id = _notif_id(drive_id)

            if state == STATE_NO:
                # Resolved — dismiss.
                _LOGGER.info(
                    "SMART Sniffer: %s attention cleared (was %s)",
                    drive_log_name(drive_data), prev,
                )
                pn_dismiss(self.hass, notif_id)

            elif state == STATE_UNSUPPORTED:
                # Unsupported: informational notification (once). Not
                # reached since GH #61: a drive only gets here from NO, MAYBE
                # or YES, so it gave SMART data, and losing it is handled
                # above as lost.
                _LOGGER.info(
                    "SMART Sniffer: %s has no usable SMART data", drive_log_name(drive_data),
                )
                title, message = _build_notification(
                    drive_data, state, severity, reasons, self.notice_host,
                )
                pn_create(self.hass, message=message, title=title,
                          notification_id=notif_id)

            elif state in (STATE_MAYBE, STATE_YES):
                # Attention needed — fire, escalate/de-escalate, or refresh reasons.
                if state == prev and reasons_changed:
                    action = "reasons updated"
                elif prev == STATE_NO:
                    action = "now requires attention"
                elif prev == STATE_MAYBE and state == STATE_YES:
                    action = "ESCALATED to critical"
                elif prev == STATE_YES and state == STATE_MAYBE:
                    action = "de-escalated to warning"
                else:
                    action = f"changed from {prev} to {state}"

                _LOGGER.warning(
                    "SMART Sniffer: %s %s: %s",
                    drive_log_name(drive_data), action, "; ".join(reasons),
                )
                title, message = _build_notification(
                    drive_data, state, severity, reasons, self.notice_host,
                )
                pn_create(self.hass, message=message, title=title,
                          notification_id=notif_id)
                # A gap-filled reason told this way counts as announced.
                self._record_announced(
                    announcement_records(reasons, drive_data.get("serial"))
                )

            self._prev_state[drive_id] = state
            self._prev_reasons[drive_id] = reasons

        # Clean up state for drives that disappeared (e.g., USB unplugged).
        removed = set(self._prev_state.keys()) - current_drive_ids
        if removed:
            _LOGGER.debug(
                "SMART Sniffer: %d drive(s) no longer present, cleaning up", len(removed)
            )
        hold_changed = False
        for drive_id in removed:
            del self._prev_state[drive_id]
            self._prev_reasons.pop(drive_id, None)
            pn_dismiss(self.hass, _notif_id(drive_id))
            # Its Attention hold goes too (v1.4.0).
            if self._devstat.setdefault("hold", {}).pop(drive_id, None) is not None:
                hold_changed = True
        if hold_changed:
            self._save_devstat()


class AgentHealthCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Lightweight coordinator that pings /api/health.

    Never raises UpdateFailed -- always returns a result dict with
    connected=True/False so the binary sensor stays available even
    when the agent is offline.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, replica: Any = None) -> None:
        self._replica = replica
        self.host: str = agent_address(entry.data) or REPLICA_LABEL
        self.port: int = agent_port(entry.data) or 0
        self.token: str = entry.data.get(CONF_TOKEN, "")
        self.entry = entry
        interval = entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_health",
            update_interval=timedelta(seconds=interval),
        )

        # Track last known values so we can serve them when the agent is down.
        self._last_version: str = ""
        self._last_seen: str | None = None
        self._last_os: str = ""
        self._last_uptime: int | None = None
        # The agent's own host name and OS name (v0.8.3 agents; "" from older
        # ones). Kept for later use in naming; nothing reads them yet.
        self._last_hostname: str = ""
        self._last_os_name: str = ""
        self._last_os_version: str = ""
        # Whether the agent runs in a container (v1.0 agents; False from
        # older ones): its update notice points to the docs, not a command.
        self._last_container: bool = False

    async def _async_update_data(self) -> dict[str, Any]:
        """Ping the agent health endpoint. Never raises UpdateFailed."""
        from homeassistant.util import dt as dt_util

        replica = getattr(self, "_replica", None)
        try:
            if replica is not None:
                data = await replica.get_json("/api/health")
            else:
                session = async_get_clientsession(self.hass)
                url = f"http://{self.host}:{self.port}/api/health"
                headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
                async with session.get(
                    url,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    resp.raise_for_status()
                    data = await resp.json()
            now = dt_util.utcnow()
            self._last_version = data.get("version", "")
            self._last_seen = now.isoformat()
            self._last_os = data.get("os", "")
            self._last_uptime = data.get("uptime_seconds")
            self._last_hostname = _text(data.get("hostname"))
            self._last_os_name = _text(data.get("os_name"))
            self._last_os_version = _text(data.get("os_version"))
            self._last_container = data.get("container") is True
            return {
                "connected": True,
                "version": self._last_version,
                "os": self._last_os,
                "uptime_seconds": self._last_uptime,
                "last_seen": self._last_seen,
                **self._identity(),
            }
        except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, ReplicaUnavailable):
            return {
                "connected": False,
                "version": self._last_version,
                "os": self._last_os,
                "uptime_seconds": None,
                "last_seen": self._last_seen,
                **self._identity(),
            }

    def _identity(self) -> dict[str, Any]:
        """The agent's host name and OS name, last known."""
        return {
            "hostname": self._last_hostname,
            "os_name": self._last_os_name,
            "os_version": self._last_os_version,
            "container": self._last_container,
        }


def _text(value: Any) -> str:
    """A health field as text: "" when missing or not a string."""
    return value if isinstance(value, str) else ""
