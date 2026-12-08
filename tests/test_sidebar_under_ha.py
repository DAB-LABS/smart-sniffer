"""Show in sidebar and the way in to the Control Center (v1.3).

A real Home Assistant core with the panel set up as async_setup sets it up,
through Home Assistant's own panel_custom and frontend registration (only
the HTTP server and the websocket registry are stood in for). Skipped
without Home Assistant, like the other *_under_ha tests.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")

from homeassistant.helpers import device_registry as dr  # noqa: E402

from tests import panel_harness as H  # noqa: E402
from tests.test_device_names_under_registry import _make_entry, _package_init  # noqa: E402
from tests.test_panel_under_ha import _Http, run  # noqa: E402

setup = importlib.import_module("custom_components.smart_sniffer.panel_setup")
state_mod = importlib.import_module("custom_components.smart_sniffer.panel_state")
naming = importlib.import_module("custom_components.smart_sniffer.device_naming")

NAS = "01NAS00000000000000000000B"


@pytest.fixture
def no_ws_registry(monkeypatch):
    from homeassistant.components import websocket_api  # noqa: PLC0415

    monkeypatch.setattr(websocket_api, "async_register_command", lambda hass, handler, *a: None)


def _panel(hass):
    from homeassistant.components import frontend  # noqa: PLC0415

    return hass.data.get(frontend.DATA_PANELS, {}).get("smart-sniffer")


def _title(hass):
    panel = _panel(hass)
    return None if panel is None else panel.sidebar_title


def _http():
    import homeassistant.components.http as http_mod  # noqa: PLC0415

    return _Http(hasattr(http_mod, "StaticPathConfig"))


async def _start(hass):
    hass.http = _http()
    assert await _package_init().async_setup(hass, {}) is True
    assert hass.data[setup.PANEL_SETUP] is True


async def _settle():
    for _ in range(10):
        await asyncio.sleep(0.01)


def _write_store(tmp_path, data, minor=3, version=1):
    storage = Path(tmp_path, ".storage")
    storage.mkdir(parents=True, exist_ok=True)
    (storage / "smart_sniffer.panel").write_text(json.dumps(
        {"version": version, "minor_version": minor, "key": "smart_sniffer.panel", "data": data}))
    return storage / "smart_sniffer.panel"


def test_the_panel_store_is_minor_3_with_show_in_sidebar_on():
    assert state_mod.PANEL_STORE_MINOR == 3
    assert state_mod.empty_panel_state()["show_in_sidebar"] is True


def test_startup_reads_the_setting_and_registers_without_a_title(tmp_path, monkeypatch, no_ws_registry):
    _write_store(tmp_path, {"show_in_sidebar": False})

    async def body(hass, board, conn):
        await _start(hass)
        panel = _panel(hass)
        assert panel is not None and panel.sidebar_title is None and panel.sidebar_icon is None
        assert panel.require_admin is True
        assert panel.config["_panel_custom"]["module_url"].startswith("/smart_sniffer_static/panel.js?v=")
        info = await H.call(hass, conn, "info")
        assert info["show_in_sidebar"] is False
    run(tmp_path, body, monkeypatch, specs=[H.BOARD[1]])


def test_hidden_then_shown_again(tmp_path, monkeypatch, no_ws_registry, caplog):
    async def body(hass, board, conn):
        await _start(hass)
        assert _title(hass) == "SMART Sniffer"
        token = hass.data[setup.PANEL_TOKEN]
        events = []
        hass.bus.async_listen("panels_updated", events.append)
        answer = await H.call(hass, conn, "settings/set", show_in_sidebar=False)
        assert answer == {"show_in_sidebar": False, "applied": True}
        assert _title(hass) is None and _panel(hass).sidebar_icon is None
        assert (await H.call(hass, conn, "info"))["show_in_sidebar"] is False
        assert H.panel_data.panel_data(hass).state.data["show_in_sidebar"] is False
        await H.call(hass, conn, "settings/set", show_in_sidebar=True)
        assert _title(hass) == "SMART Sniffer" and _panel(hass).sidebar_icon == "mdi:harddisk"
        # The same token as at startup: the page's files are not read again.
        assert hass.data[setup.PANEL_TOKEN] == token
        assert token in _panel(hass).config["_panel_custom"]["module_url"]
        await _settle()
        assert len(events) == 4  # removed and registered, twice
        # The same value again: nothing re-registered, no page reloaded.
        await H.call(hass, conn, "settings/set", show_in_sidebar=True)
        await _settle()
        assert len(events) == 4
    with caplog.at_level(logging.WARNING):
        run(tmp_path, body, monkeypatch, specs=[H.BOARD[1]])
    assert not [r for r in caplog.records if "panel" in r.getMessage().lower()]


def test_two_changes_in_one_loop_step_never_collide(tmp_path, monkeypatch, no_ws_registry, caplog):
    async def body(hass, board, conn):
        await _start(hass)
        other = H.FakeConnection(hass)
        results = await asyncio.gather(
            H.call(hass, conn, "settings/set", show_in_sidebar=False),
            H.call(hass, other, "settings/set", show_in_sidebar=True),
            H.call(hass, conn, "settings/set", show_in_sidebar=False),
            return_exceptions=True)
        assert not [r for r in results if isinstance(r, BaseException)], results
        assert _panel(hass) is not None
        assert _title(hass) is None  # the last one applied
        assert H.panel_data.panel_data(hass).state.data["show_in_sidebar"] is False
    with caplog.at_level(logging.WARNING):
        run(tmp_path, body, monkeypatch, specs=[H.BOARD[1]])
    messages = [r.getMessage() for r in caplog.records]
    assert not [m for m in messages if "Overwriting panel" in m or "unknown panel" in m], messages


def test_a_panel_that_never_registered_is_never_removed(tmp_path, monkeypatch, no_ws_registry):
    from homeassistant.components import frontend, panel_custom  # noqa: PLC0415

    async def broken(hass, **kwargs):
        raise RuntimeError("frontend gone")

    removed = []
    monkeypatch.setattr(panel_custom, "async_register_panel", broken)
    monkeypatch.setattr(frontend, "async_remove_panel", lambda hass, path: removed.append(path))

    async def body(hass, board, conn):
        hass.http = _http()
        assert await _package_init().async_setup(hass, {}) is True
        assert hass.data[setup.PANEL_SETUP] is False
        assert not hass.data.get(setup.PANEL_REGISTERED)
        assert setup.async_set_sidebar(hass, False) is False
        assert removed == []
    run(tmp_path, body, monkeypatch, specs=[H.BOARD[1]])


def test_a_read_only_store_shows_the_panel_and_refuses_the_change(tmp_path, monkeypatch, no_ws_registry):
    _write_store(tmp_path, {"show_in_sidebar": False}, version=9)

    async def body(hass, board, conn):
        await _start(hass)
        assert _title(hass) == "SMART Sniffer"
        info = await H.call(hass, conn, "info")
        assert info["read_only"] is True and info["show_in_sidebar"] is True
        with pytest.raises(H.WsError) as err:
            await H.call(hass, conn, "settings/set", show_in_sidebar=False)
        assert err.value.code == "panel_state_newer"
        assert _title(hass) == "SMART Sniffer"
    run(tmp_path, body, monkeypatch, specs=[H.BOARD[1]])


def test_a_round_trip_through_1_2_keeps_the_setting(tmp_path, monkeypatch, no_ws_registry):
    """1.3 hides the panel; 1.2 (minor 2, no show_in_sidebar) reads the
    file, keeps the key it does not know and writes it back at minor 2,
    showing the panel; 1.3 again hides it."""
    store = Path(tmp_path, ".storage", "smart_sniffer.panel")

    async def on_13(hass, board, conn):
        await _start(hass)
        await H.call(hass, conn, "settings/set", show_in_sidebar=False)
        pd = H.panel_data.panel_data(hass)
        await pd.state._store.async_save(pd.state.data)
    run(tmp_path, on_13, monkeypatch, specs=[H.BOARD[1]])
    assert json.loads(store.read_text())["minor_version"] == 3

    newer = state_mod.empty_panel_state

    def as_1_2():
        out = newer()
        out.pop("show_in_sidebar")
        return out

    with monkeypatch.context() as m:
        m.setattr(state_mod, "PANEL_STORE_MINOR", 2)
        m.setattr(state_mod, "empty_panel_state", as_1_2)

        async def on_12(hass, board, conn):
            await H.call(hass, conn, "note/dismiss", note="app_hint")
            pd = H.panel_data.panel_data(hass)
            await pd.state._store.async_save(pd.state.data)
        run(tmp_path, on_12, monkeypatch, specs=[H.BOARD[1]])
    saved = json.loads(store.read_text())
    assert saved["minor_version"] == 2
    assert saved["data"]["show_in_sidebar"] is False and saved["data"]["notes"] == {"app_hint": True}

    async def again(hass, board, conn):
        await _start(hass)
        assert _title(hass) is None
        assert (await H.call(hass, conn, "info"))["show_in_sidebar"] is False
    run(tmp_path, again, monkeypatch, specs=[H.BOARD[1]])


def test_the_agent_device_has_a_visit_link_to_the_control_center(tmp_path, monkeypatch):
    async def body(hass, board, conn):
        entry = _make_entry("E1", "SMART Sniffer (nas1)", {"host": "10.0.0.5", "port": 9099})
        hass.config_entries._entries["E1"] = entry
        info = naming.agent_device_info(entry)
        assert info["configuration_url"] == "homeassistant://smart-sniffer"
        device = dr.async_get(hass).async_get_or_create(config_entry_id="E1", **info)
        assert device.configuration_url == "homeassistant://smart-sniffer"
    run(tmp_path, body, monkeypatch, specs=[])


def test_the_options_menu_links_the_control_center():
    root = Path(setup.__file__).parent
    for name, text in (("strings.json", "[Open the Control Center](/smart-sniffer)"),
                       ("translations/en.json", "[Open the Control Center](/smart-sniffer)"),
                       ("translations/fr.json", "[Ouvrir le Control Center](/smart-sniffer)")):
        init = json.loads((root / name).read_text(encoding="utf-8"))["options"]["step"]["init"]
        assert init["description"] == text, name
        assert "///" not in init["description"]
