"""Whether the SMART Sniffer App is still installed (v1.3).

When the App is uninstalled, its machine (the entry its Supervisor
discovery made) stops answering for good. This module notices that, and
only that: the Supervisor's own list of installed Apps no longer has the
App. A machine that merely stops answering is never flagged, and the
entry is never removed here (an uninstall and reinstall would lose its
entity ids and history). The user removes it from the Control Center or
from Repairs.

The one shared read is installed_apps(): Home Assistant's list of
installed Apps, through public hassio names only. get_addons_list from
2026.4; before, the "addons" of get_supervisor_info. Both are refreshed by
Home Assistant on its own schedule (every 5 minutes up to 2026.4, every 15
from 2026.5). The App info cache (get_addons_info) is never the signal: it
only drops an uninstalled App from 2026.5.

The flag rule. A check happens only after a failed poll or a failed setup
of an App entry, and at most once per CHECK_EVERY for each entry. A failed
setup is asked again by Home Assistant's own retry. A loaded entry's
coordinator tells its listeners only of the first failure of a run of
failures, so after a failed poll the entry is checked again every
CHECK_EVERY on a timer of its own (async_watch_failing), for as long as
its polls keep failing; a poll that answers, an unload, a removal, or the
App listed again after a flag ends it. A "gone" read counts toward the flag; a "present"
read resets it. The flag is raised once "gone" reads span APP_GONE_AFTER
with no "present" read between: longer than either refresh of the list,
so two reads of one snapshot are never enough. A Supervisor restart or a
failed refresh keeps the old list, which still has the App, so neither
can flag. The flag and the Repairs issue clear on a successful poll or
setup, on a "present" read, and when the entry is unloaded or disabled.
Kept in hass.data per entry: after a restart it is worked out again.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# The SMART Sniffer App's slug in the Supervisor's list: a repository
# prefix ("local", or the 8 characters of a store repository) and this.
APP_SLUG_SUFFIX = "_smart_sniffer_agent"
# What an App entry keeps as its slug when discovery sent none.
FALLBACK_SLUG = "app"

APP_GONE_AFTER = 20 * 60  # seconds of "gone" reads before the flag
CHECK_EVERY = 5 * 60  # seconds between two checks of one entry

ISSUE_PREFIX = "app_removed_"
ISSUE_KEY = "app_removed"

# hass.data keys.
PRESENCE = "smart_sniffer_app_presence"
PRESENCE_LISTENER = "smart_sniffer_app_presence_listener"

# The panel's signal (panel_data.SIGNAL_PANEL_UPDATE), named here so this
# module imports nothing of the panel at load.
SIGNAL_PANEL_UPDATE = "smart_sniffer_panel_update"


def _now() -> float:
    return time.monotonic()


@dataclass
class _Watch:
    checked: float | None = None  # when this entry was last checked
    gone_since: float | None = None  # first "gone" read since the last "present"
    flagged: bool = False
    # Cancels the next check of a loaded entry whose polls keep failing.
    timer: Callable[[], None] | None = None

    def stop(self) -> None:
        if self.timer is not None:
            self.timer()
            self.timer = None


def _watches(hass: HomeAssistant) -> dict[str, _Watch]:
    return hass.data.setdefault(PRESENCE, {})


def is_hassio(hass: HomeAssistant) -> bool:
    return "hassio" in hass.config.components


def is_app_slug(slug: Any) -> bool:
    """Whether a slug in the Supervisor's list is a SMART Sniffer App (the
    store one or a local build)."""
    if not isinstance(slug, str) or not slug.endswith(APP_SLUG_SUFFIX):
        return False
    prefix = slug.split("_", 1)[0]
    return prefix == "local" or len(prefix) == 8


def installed_apps(hass: HomeAssistant) -> list[dict[str, Any]] | None:
    """Every App the Supervisor lists as installed, as {slug, state}. None
    when there is no list: not HAOS or Supervised, the list not read yet,
    or any error."""
    if not is_hassio(hass):
        return None
    try:
        from homeassistant.components import hassio  # noqa: PLC0415
    except ImportError:
        return None
    try:
        get_list = getattr(hassio, "get_addons_list", None)
        if get_list is not None:
            addons = get_list(hass)
        else:
            info = hassio.get_supervisor_info(hass)
            addons = info.get("addons") if isinstance(info, dict) else None
    except Exception:  # noqa: BLE001 - HassioNotReadyError and the like
        return None
    if not isinstance(addons, list):
        return None
    out: list[dict[str, Any]] = []
    for addon in addons:
        if not isinstance(addon, dict) or not isinstance(addon.get("slug"), str):
            continue
        state = addon.get("state")
        out.append({"slug": addon["slug"], "state": getattr(state, "value", state)})
    return out


def _is_app_entry(entry: ConfigEntry) -> bool:
    from .config_flow import is_app_own_entry  # noqa: PLC0415

    return is_app_own_entry(entry)


def app_gone(hass: HomeAssistant, entry: ConfigEntry) -> bool | None:
    """Whether the App this entry was made for is no longer installed. None
    when it cannot be told: not an App entry (the Replica and field machines
    never are), or no list. An entry with its App's real slug: gone when
    that slug is not listed. One with the fallback slug, or none: gone only
    when no SMART Sniffer App is listed at all."""
    if not _is_app_entry(entry):
        return None
    apps = installed_apps(hass)
    if apps is None:
        return None
    slugs = {a["slug"] for a in apps}
    slug = entry.data.get("app_slug")
    if isinstance(slug, str) and slug and slug != FALLBACK_SLUG:
        return slug not in slugs
    return not any(is_app_slug(s) for s in slugs)


def is_flagged(hass: HomeAssistant, entry_id: str) -> bool:
    watch = (hass.data.get(PRESENCE) or {}).get(entry_id)
    return bool(watch and watch.flagged)


def issue_id(entry_id: str) -> str:
    return f"{ISSUE_PREFIX}{entry_id}"


def _machine_name(hass: HomeAssistant, entry: ConfigEntry) -> str:
    try:
        from .panel_data import host_object  # noqa: PLC0415

        return str(host_object(hass, entry).get("label") or entry.title)
    except Exception:  # noqa: BLE001 - the name only
        return entry.title


@callback
def async_check_after_failure(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """A poll or the setup of this entry failed: ask whether its App is
    still installed, at most once per CHECK_EVERY. Never raises."""
    try:
        _check(hass, entry)
    except Exception:  # noqa: BLE001 - monitoring never depends on this
        _LOGGER.exception("SMART Sniffer: could not tell whether the App of %s is installed",
                          entry.entry_id)


@callback
def async_watch_failing(hass: HomeAssistant, entry: ConfigEntry,
                        failing: Callable[[], bool]) -> None:
    """A poll of this loaded entry failed: check now, then every CHECK_EVERY
    while failing() stays true and the entry stays loaded. Never raises."""
    try:
        _check(hass, entry)
        _arm(hass, entry, failing)
    except Exception:  # noqa: BLE001 - monitoring never depends on this
        _LOGGER.exception("SMART Sniffer: could not tell whether the App of %s is installed",
                          entry.entry_id)


def _arm(hass: HomeAssistant, entry: ConfigEntry, failing: Callable[[], bool]) -> None:
    if not _is_app_entry(entry):
        return
    watch = _watches(hass).setdefault(entry.entry_id, _Watch())
    if watch.timer is not None:
        return
    entry_id = entry.entry_id

    @callback
    def again(_now: Any) -> None:
        current = (hass.data.get(PRESENCE) or {}).get(entry_id)
        if current is not watch:
            return  # cleared, unloaded or removed meanwhile
        watch.timer = None
        try:
            found = hass.config_entries.async_get_entry(entry_id)
            if found is None or found.state is not ConfigEntryState.LOADED or not failing():
                return
            if _check(hass, found, force=True) == "cleared":
                return  # the App is listed again: the flag is gone
            _arm(hass, found, failing)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("SMART Sniffer: could not tell whether the App of %s is installed",
                              entry_id)

    watch.timer = async_call_later(hass, CHECK_EVERY, again)


def _check(hass: HomeAssistant, entry: ConfigEntry, force: bool = False) -> str | None:
    """One check: "cleared" when a present read took a flag away, else None."""
    if not _is_app_entry(entry):
        return None
    watch = _watches(hass).setdefault(entry.entry_id, _Watch())
    now = _now()
    if not force and watch.checked is not None and now - watch.checked < CHECK_EVERY:
        return None
    watch.checked = now
    gone = app_gone(hass, entry)
    if gone is None:
        return None
    if not gone:
        watch.gone_since = None
        if watch.flagged:
            watch.flagged = False
            _drop_issue(hass, entry.entry_id)
            return "cleared"
        return None
    if watch.gone_since is None:
        watch.gone_since = now
    if watch.flagged or now - watch.gone_since < APP_GONE_AFTER:
        return None
    watch.flagged = True
    _LOGGER.warning("SMART Sniffer: the SMART Sniffer App of %s is no longer installed",
                    entry.title)
    ir.async_create_issue(
        hass, DOMAIN, issue_id(entry.entry_id),
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_KEY,
        translation_placeholders={"machine": _machine_name(hass, entry)},
        data={"entry_id": entry.entry_id},
    )
    async_dispatcher_send(hass, SIGNAL_PANEL_UPDATE, entry.entry_id)
    return None


def _drop_issue(hass: HomeAssistant, entry_id: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id))
    async_dispatcher_send(hass, SIGNAL_PANEL_UPDATE, entry_id)


@callback
def async_clear(hass: HomeAssistant, entry_id: str) -> None:
    """The entry answered, was unloaded, disabled or removed: no flag, no
    issue, nothing counted. Never raises."""
    try:
        watch = (hass.data.get(PRESENCE) or {}).pop(entry_id, None)
        if watch is not None:
            watch.stop()
        if watch is not None and watch.flagged:
            _drop_issue(hass, entry_id)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("SMART Sniffer: the removed App note of %s was not cleared", entry_id)


@callback
def async_forget(hass: HomeAssistant, entry_id: str) -> None:
    """The entry is deleted: its issue goes and its flag is dropped. No panel
    signal: the open pages already hear that the machine is gone."""
    try:
        watch = (hass.data.get(PRESENCE) or {}).pop(entry_id, None)
        if watch is not None:
            watch.stop()
        ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id))
    except Exception:  # noqa: BLE001
        _LOGGER.exception("SMART Sniffer: the removed App issue of %s was not deleted", entry_id)


@callback
def async_setup(hass: HomeAssistant) -> None:
    """Once per run: an entry that is unloaded or disabled while flagged
    (a disabled entry in setup retry is never passed to async_unload_entry)
    keeps neither its flag nor its issue."""
    if hass.data.get(PRESENCE_LISTENER):
        return

    @callback
    def on_entry(change: ConfigEntryChange, entry: ConfigEntry) -> None:
        if entry.domain != DOMAIN or change is not ConfigEntryChange.UPDATED:
            return
        if entry.entry_id not in (hass.data.get(PRESENCE) or {}):
            return
        if entry.disabled_by is not None or entry.state is ConfigEntryState.NOT_LOADED:
            async_clear(hass, entry.entry_id)

    hass.data[PRESENCE_LISTENER] = async_dispatcher_connect(
        hass, SIGNAL_CONFIG_ENTRY_CHANGED, on_entry)
