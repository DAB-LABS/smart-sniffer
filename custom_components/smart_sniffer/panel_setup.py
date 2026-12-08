"""The SMART Sniffer panel in Home Assistant's sidebar (v0.9).

Registered once per Home Assistant run, from async_setup, and never removed:
an entry reload, the removal of the last entry or a remove then add can
never lose it (with every entry deleted the page shows the + card alone).
All of it sits in one guarded function: a failure is logged once and
monitoring goes on, because entry setup depends on nothing made here.

- Static files: /smart_sniffer_static/ is custom_components/smart_sniffer/
  panel/ and nothing else. Every URL carries ?v=<integration version>+<digest
  of the page's files>, so an update (or a changed file under the same
  version) is picked up after the restart without a stale cache.
- The panel: "SMART Sniffer" in the sidebar, admins only, a web component
  (panel.js) that frames the page (index.html) and hands it a small bridge
  to the user's own Home Assistant websocket.
- The websocket commands the page uses (panel_ws.py).

Show in sidebar (v1.3). Every frontend from 2024.4 to 2026.12 leaves a
panel with no title out of the sidebar (except a user's own default
panel), so a hidden panel is the same panel registered with no title and
no icon; it stays at /smart-sniffer. The setting is the panel Store's
show_in_sidebar, read here at startup through the one PanelState. Changing
it removes the panel and registers it again in one loop step
(async_set_sidebar): panel_custom.async_register_panel never awaits before
it registers, and the asset token is computed once, at startup, so there
is no moment without the panel, no "Overwriting panel" and no
interleaving of two changes. Any change to the registration makes Home
Assistant rebuild an open custom panel, so every open Control Center page
reloads; the page that made the change opens its Settings again.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant, callback

from .panel_data import VERSION

_LOGGER = logging.getLogger(__name__)

STATIC_URL = "/smart_sniffer_static"
PANEL_URL_PATH = "smart-sniffer"
PANEL_TITLE = "SMART Sniffer"
PANEL_ICON = "mdi:harddisk"
PANEL_ELEMENT = "smart-sniffer-panel"
PANEL_DIR = Path(__file__).parent / "panel"

# hass.data key: the panel was set up (or tried) in this run.
PANEL_SETUP = "smart_sniffer_panel_setup"
# hass.data keys (v1.3): the asset token, computed once per run; whether the
# panel is registered now; whether it is registered with its sidebar entry.
PANEL_TOKEN = "smart_sniffer_panel_token"
PANEL_REGISTERED = "smart_sniffer_panel_registered"
PANEL_VISIBLE = "smart_sniffer_panel_visible"


async def _register_static(hass: HomeAssistant) -> None:
    """The panel's files, on Home Assistant 2024.4 and on 2024.7 and later
    (async_register_static_paths, which replaced register_static_path)."""
    try:
        from homeassistant.components.http import StaticPathConfig  # noqa: PLC0415
    except ImportError:
        StaticPathConfig = None  # noqa: N806 - Home Assistant before 2024.7
    if StaticPathConfig is not None and hasattr(hass.http, "async_register_static_paths"):
        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(PANEL_DIR), False)]
        )
    else:
        hass.http.register_static_path(STATIC_URL, str(PANEL_DIR), False)


ASSET_FILES = ("panel.js", "index.html", "cc.js", "cc.css", "alpine.min.js")


def asset_token() -> str:
    """The integration version plus a short digest of the page's files
    ("0.9.0-dev+1a2b3c4d"): a changed file is never served from a cache,
    even when the version stays the same (development builds)."""
    digest = hashlib.sha1(usedforsecurity=False)
    for name in ASSET_FILES:
        try:
            digest.update((PANEL_DIR / name).read_bytes())
        except OSError:
            digest.update(name.encode())
    return f"{VERSION}+{digest.hexdigest()[:8]}"


async def _register_panel(hass: HomeAssistant, token: str, visible: bool = True) -> None:
    """The panel, with its sidebar entry or without one (no title, no icon).
    Never awaits anything that suspends: async_set_sidebar runs it to the
    end in the same loop step as the removal before it."""
    from homeassistant.components import panel_custom  # noqa: PLC0415

    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL_PATH,
        webcomponent_name=PANEL_ELEMENT,
        sidebar_title=PANEL_TITLE if visible else None,
        sidebar_icon=PANEL_ICON if visible else None,
        module_url=f"{STATIC_URL}/panel.js?v={token}",
        embed_iframe=False,
        require_admin=True,
        config={"version": token, "static": STATIC_URL},
    )
    hass.data[PANEL_REGISTERED] = True
    hass.data[PANEL_VISIBLE] = visible


async def _sidebar_wanted(hass: HomeAssistant) -> bool:
    """Show in sidebar, as the panel Store has it. True when the Store is
    read only (a newer SMART Sniffer wrote it) or on any error."""
    try:
        from .panel_data import panel_data  # noqa: PLC0415

        state = panel_data(hass).state
        data = await state.async_load()
        if state.read_only:
            return True
        return data.get("show_in_sidebar", True) is not False
    except Exception:  # noqa: BLE001 - the panel is shown then
        _LOGGER.exception("SMART Sniffer panel: Show in sidebar could not be read; shown")
        return True


def _run_now(coro: Any) -> None:
    """Run a coroutine that never suspends to its end, here and now."""
    try:
        coro.send(None)
    except StopIteration:
        return
    coro.close()
    raise RuntimeError("the panel registration waited")


@callback
def async_set_sidebar(hass: HomeAssistant, visible: bool) -> bool:
    """Show the panel in the sidebar, or not, for every user (v1.3). True
    when the panel is registered that way now. Removal and registration run
    in this one call, with no await between them. Nothing is removed when
    the panel was never registered (its setup failed)."""
    token = hass.data.get(PANEL_TOKEN)
    if not hass.data.get(PANEL_REGISTERED) or token is None:
        return False
    if hass.data.get(PANEL_VISIBLE) == visible:
        return True
    from homeassistant.components import frontend  # noqa: PLC0415

    frontend.async_remove_panel(hass, PANEL_URL_PATH)
    hass.data[PANEL_REGISTERED] = False
    try:
        _run_now(_register_panel(hass, token, visible))
    except Exception:  # noqa: BLE001 - logged; the page says it was not saved
        _LOGGER.exception("SMART Sniffer panel could not be registered again")
        return False
    return True


async def async_setup_panel(hass: HomeAssistant) -> bool:
    """Static files, panel and websocket commands, once per run. True when
    the panel was set up this run (now or before)."""
    if PANEL_SETUP in hass.data:
        return bool(hass.data[PANEL_SETUP])
    hass.data[PANEL_SETUP] = False
    try:
        from . import panel_ws  # noqa: PLC0415

        panel_ws.async_register_info(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("SMART Sniffer: smart_sniffer/info could not be registered")
    try:
        from . import panel_ws  # noqa: PLC0415

        panel_ws.async_register_commands(hass)
        await _register_static(hass)
        visible = await _sidebar_wanted(hass)
        token = await hass.async_add_executor_job(asset_token)
        hass.data[PANEL_TOKEN] = token
        await _register_panel(hass, token, visible)
    except Exception:  # noqa: BLE001 - the panel never stops monitoring
        _LOGGER.exception("SMART Sniffer panel could not be set up; monitoring continues")
        return False
    hass.data[PANEL_SETUP] = True
    return True
