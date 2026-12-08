"""What the SMART Sniffer panel keeps between runs (v0.9).

Two kinds of Home Assistant Store, both loaded lazily, the first time the
panel needs them. The one exception: the panel's own setup reads the
panel Store once (v1.3), through this one PanelState, for Show in sidebar
(panel_setup.py). Entry setup never loads either.

- The panel Store (``smart_sniffer.panel``), one for the whole integration
  and shared by every admin: machine labels, filesystem card names, hidden
  cards, the card order, cards removed from the page with the trash, the
  notes a user dismissed, (minor 2, v1.2) the order of the machine
  sections in the By machine layout and (minor 3, v1.3) whether the panel
  shows in the sidebar. A 1.2 build keeps show_in_sidebar as an unknown
  key and shows the panel; back on 1.3 the setting applies again. Drive
  and pool names are not here: they are the devices' own ``name_by_user``
  in Home Assistant.
- One view Store per config entry (``smart_sniffer.view.<entry_id>``): the
  machine's last good read as the panel drew it, so a machine that does not
  answer (or wants its password) still shows its cards, marked stale, with
  the time they were read. It holds no token. Removed with the entry.

Both have a version and a minor version and a migrate function from the
first release. A file written by a newer major version, or one that cannot
be read, puts the panel Store in read-only mode: the panel runs with empty
state, refuses writes and never overwrites the file. Monitoring is never
affected by either Store.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

PANEL_STORE_KEY = "smart_sniffer.panel"
PANEL_STORE_VERSION = 1
PANEL_STORE_MINOR = 3  # 2 (v1.2): machine_order; 3 (v1.3): show_in_sidebar
PANEL_SAVE_DELAY = 5  # seconds

VIEW_STORE_PREFIX = "smart_sniffer.view"
VIEW_STORE_VERSION = 1
VIEW_STORE_MINOR = 1
VIEW_SAVE_DELAY = 120  # seconds; Home Assistant writes delayed saves at stop

MAX_NAME = 100  # the longest card or machine name kept, as the App kept them


def _now() -> float:
    return time.monotonic()


def empty_panel_state() -> dict[str, Any]:
    """The panel Store's content before anything was saved."""
    return {
        "machine_names": {},  # entry_id -> label
        "card_names": {},  # card_id -> name (filesystem cards)
        "hidden": {},  # card_id -> True (hidden) or False (shown again)
        "order": [],  # card ids
        "order_set": False,  # the page was ever ordered by hand
        "removed": {},  # card_id -> ISO time it left the page
        "notes": {},  # note key -> True when dismissed
        # Entry ids, in the order the By machine layout shows them; empty
        # until someone moves a machine (the page then orders machines by
        # where their first card sits in the card order).
        "machine_order": [],
        # v1.3: the panel in the sidebar, for every user.
        "show_in_sidebar": True,
    }


def clean_name(raw: Any) -> str:
    """A name as stored: spaces collapsed, at most MAX_NAME characters."""
    return " ".join(str(raw or "").split())[:MAX_NAME]


def _migrate_panel(old_major: int, old_minor: int, data: Any) -> dict[str, Any]:
    """Bring an older panel Store file to this version. Minor steps only add
    keys, so a newer minor file is read as it is: a key this version does not
    know is kept untouched and written back on save, so a newer build finds
    it again. A known key of the wrong type starts empty. A newer major file
    is refused (read-only mode)."""
    if old_major > PANEL_STORE_VERSION:
        raise ValueError(f"panel Store version {old_major} is newer than {PANEL_STORE_VERSION}")
    out = empty_panel_state()
    if isinstance(data, dict):
        for key, value in data.items():
            if key not in out:
                out[key] = value
            elif isinstance(value, type(out[key])):
                out[key] = value
    return out


class _PanelStore(Store):
    async def _async_migrate_func(self, old_major_version, old_minor_version, old_data):
        return _migrate_panel(old_major_version, old_minor_version, old_data)


class _ViewStore(Store):
    async def _async_migrate_func(self, old_major_version, old_minor_version, old_data):
        if old_major_version > VIEW_STORE_VERSION:
            raise ValueError("view Store is newer")
        return old_data


class PanelStateNewer(Exception):
    """A write while the panel Store is read only."""


class PanelState:
    """The panel Store, loaded once on first use."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store = _PanelStore(
            hass, PANEL_STORE_VERSION, PANEL_STORE_KEY, minor_version=PANEL_STORE_MINOR
        )
        self._data: dict[str, Any] | None = None
        self._lock = asyncio.Lock()
        self.read_only = False
        self._listeners: list[Callable[[], None]] = []

    async def async_load(self) -> dict[str, Any]:
        if self._data is not None:
            return self._data
        async with self._lock:
            if self._data is not None:
                return self._data
            try:
                stored = await self._store.async_load()
            except Exception as err:  # noqa: BLE001 - any unreadable file
                _LOGGER.warning(
                    "SMART Sniffer panel settings could not be read (%s); the panel "
                    "shows them empty and does not change the file", err,
                )
                self.read_only = True
                stored = None
            self._data = _migrate_panel(PANEL_STORE_VERSION, PANEL_STORE_MINOR, stored) \
                if stored is not None else empty_panel_state()
            return self._data

    @property
    def data(self) -> dict[str, Any]:
        """The loaded state; empty before the first load."""
        return self._data if self._data is not None else empty_panel_state()

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)
        return remove

    async def async_change(self, change: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
        """Apply change(state) to the state and save it, delayed. change may
        return False to mean nothing changed (no save)."""
        data = await self.async_load()
        if self.read_only:
            raise PanelStateNewer
        before = copy.deepcopy(data)
        if change(data) is False or data == before:
            return data
        self._store.async_delay_save(lambda: self._data, PANEL_SAVE_DELAY)
        for listener in list(self._listeners):
            listener()
        return data

    async def async_forget_entry(self, entry_id: str) -> None:
        """An entry is deleted: its label, names, hidden marks, order and
        removed marks go with it."""
        prefix = f"{entry_id}|"

        def change(state: dict[str, Any]) -> None:
            state["machine_names"].pop(entry_id, None)
            for key in ("card_names", "hidden", "removed"):
                state[key] = {k: v for k, v in state[key].items() if not k.startswith(prefix)}
            state["order"] = [i for i in state["order"] if not i.startswith(prefix)]
            state["machine_order"] = [i for i in state["machine_order"] if i != entry_id]

        try:
            await self.async_change(change)
        except PanelStateNewer:
            pass


class ViewStores:
    """The per-entry last good views, each read on first use."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._stores: dict[str, Store] = {}
        self._views: dict[str, dict[str, Any] | None] = {}
        self._loading: dict[str, asyncio.Future] = {}
        # entry_id -> when its delayed write was asked for (monotonic).
        self._asked: dict[str, float] = {}

    def _store(self, entry_id: str) -> Store:
        store = self._stores.get(entry_id)
        if store is None:
            store = _ViewStore(
                self.hass, VIEW_STORE_VERSION, f"{VIEW_STORE_PREFIX}.{entry_id}",
                minor_version=VIEW_STORE_MINOR,
            )
            self._stores[entry_id] = store
        return store

    def loaded(self, entry_id: str) -> bool:
        return entry_id in self._views

    def get(self, entry_id: str) -> dict[str, Any] | None:
        """The view in memory; None when there is none or it is not read yet."""
        return self._views.get(entry_id)

    async def async_get(self, entry_id: str) -> dict[str, Any] | None:
        if entry_id in self._views:
            return self._views[entry_id]
        try:
            data = await self._store(entry_id).async_load()
        except Exception as err:  # noqa: BLE001 - an unreadable view is no view
            _LOGGER.debug("SMART Sniffer: last view of %s not read: %s", entry_id, err)
            data = None
        if entry_id not in self._views:
            self._views[entry_id] = data if isinstance(data, dict) else None
        return self._views[entry_id]

    def put(self, entry_id: str, view: dict[str, Any]) -> None:
        """Keep a good view, written later (and at stop).

        Every answered poll puts one (v1.2). A delayed write asked again
        starts its wait again, so with a poll shorter than the delay it
        would only be written at stop: it is asked once per delay instead,
        and writes the newest view when it runs."""
        if self._views.get(entry_id) == view:
            return
        self._views[entry_id] = view
        now = _now()
        if now - self._asked.get(entry_id, -VIEW_SAVE_DELAY - 1) <= VIEW_SAVE_DELAY:
            return
        self._asked[entry_id] = now
        self._store(entry_id).async_delay_save(lambda: self._views.get(entry_id), VIEW_SAVE_DELAY)

    async def async_remove(self, entry_id: str) -> None:
        self._views.pop(entry_id, None)
        self._asked.pop(entry_id, None)
        store = self._stores.pop(entry_id, None) or _ViewStore(
            self.hass, VIEW_STORE_VERSION, f"{VIEW_STORE_PREFIX}.{entry_id}",
            minor_version=VIEW_STORE_MINOR,
        )
        await store.async_remove()
