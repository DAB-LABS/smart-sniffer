"""The SMART Sniffer panel's page in a browser (v0.9).

Ported from the HA App 0.3.1 page tests (smart_sniffer_agent/web/
test_page.py) where they still apply: the page is the same, its data now
comes from the integration's websocket commands. The page runs inside
panel.js, as Home Assistant runs it, against tests/panel_page/backend.py:
the integration's real command handlers over a real Home Assistant core,
with the network faked.

Needs Playwright with Chromium in this Python, and a Python with Home
Assistant for the backend:

    SS_HA_PYTHON=/path/to/ha-venv/bin/python python3 -m pytest tests/panel_page

Skipped otherwise. SS_PANEL_SHOTS=<dir> also saves the screenshots.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HA_PYTHON = os.environ.get("SS_HA_PYTHON")
SHOTS = os.environ.get("SS_PANEL_SHOTS")

pytestmark = pytest.mark.skipif(not HA_PYTHON, reason="SS_HA_PYTHON is not set")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def backend():
    port = _free_port()
    env = {**os.environ, "PYTHONPATH": str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    proc = subprocess.Popen([HA_PYTHON, "-m", "tests.panel_page.backend", "--port", str(port)],
                            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            urllib.request.urlopen(base + "/fake/state", timeout=1)
            break
        except OSError:
            time.sleep(0.3)
    else:
        proc.kill()
        pytest.fail("backend did not start: " + (proc.stdout.read() if proc.stdout else ""))
    yield base
    proc.kill()
    proc.wait()


def _post(base: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def _state(base: str) -> dict:
    with urllib.request.urlopen(base + "/fake/state", timeout=10) as resp:
        return json.loads(resp.read())


@pytest.fixture(scope="module")
def browser_():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        kwargs = {}
        if os.environ.get("PW_CHROMIUM"):
            kwargs["executable_path"] = os.environ["PW_CHROMIUM"]
        b = p.chromium.launch(**kwargs)
        yield b
        b.close()


# The layout the tests before v1.2 were written for: All devices. A test of
# the layouts passes storage={} (a browser the page has never seen).
STORAGE_ALL = {"smart_sniffer.v1.layout": "all"}


class Page:
    """The shell page and the panel's frame inside it."""

    def __init__(self, browser, base, scenario="board", width=1280, shell="", height=900, touch=False,
                 storage=STORAGE_ALL, no_storage=False, clock_ahead_ms=0, reset=True):
        # reset False (v1.3): a second page on the same board.
        if reset:
            _post(base, "/fake/reset", {"scenario": scenario})
        self.base = base
        self.errors: list[str] = []
        # touch: a phone (a touch screen that cannot hover).
        self.page = browser.new_page(viewport={"width": width, "height": height}, has_touch=touch,
                                     is_mobile=touch)
        # v1.2: the page's own storage in this browser before it loads, once
        # (a reload keeps what the page saved); no_storage: every access to
        # it throws, as in a browser that refuses it; clock_ahead_ms: this
        # browser's clock is off by that much.
        if no_storage:
            self.page.add_init_script(
                "Object.defineProperty(window, 'localStorage', { get() { throw new Error('denied'); } });")
        elif storage:
            self.page.add_init_script(
                "(() => { try { if (sessionStorage.getItem('pw-seeded')) return;"
                " sessionStorage.setItem('pw-seeded', '1');"
                f" const s = {json.dumps(storage)};"
                " Object.keys(s).forEach((k) => localStorage.setItem(k, s[k])); } catch (e) {} })();")
        if clock_ahead_ms:
            self.page.add_init_script(
                f"(() => {{ const real = Date.now; Date.now = () => real.call(Date) + {int(clock_ahead_ms)}; }})();")
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        # The test shell has no favicon; a full Chromium asks for one.
        self.page.on("console", lambda m: self.errors.append(m.text) if m.type == "error"
                     and not str((m.location or {}).get("url", "")).endswith("/favicon.ico") else None)
        self.page.goto(base + "/" + (f"?shell={shell}" if shell else ""))
        self.page.wait_for_selector("smart-sniffer-panel")
        self.frame = self.page.frame_locator("smart-sniffer-panel iframe")
        self.frame.locator("main.page").first.wait_for()
        # main.page is in the HTML before the first load answers; the version
        # in the header comes with that answer, in the same render as the
        # cards. Without this wait a test can read an empty board, or open
        # the + card before the page knows the Replica exists.
        self.frame.locator("header .versions b").wait_for()

    @property
    def doc(self):
        return next(f for f in self.page.frames if "index.html" in f.url)

    def card(self, text):
        """A card by its text, then by its id, so it stays found while its
        title is a rename field or its Details are open."""
        found = self.frame.locator("article.card", has_text=text).first
        found.wait_for()
        cid = found.get_attribute("data-card")
        return self.frame.locator(f'article.card[data-card="{cid}"]')

    def wait(self, fn, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if fn():
                return True
            time.sleep(0.1)
        return False

    def shot(self, name):
        if not SHOTS:
            return
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        height = self.doc.evaluate("document.documentElement.scrollHeight")
        width = self.page.viewport_size["width"]
        bar = 56 if width <= 870 else 0
        self.page.set_viewport_size({"width": width, "height": height + bar})
        self.page.wait_for_timeout(400)
        file = name if name.startswith("replica-") else f"panel-{name}"
        self.page.screenshot(path=str(Path(SHOTS) / f"{file}.png"))
        self.page.set_viewport_size({"width": width, "height": 900})

    def close(self):
        if not self.page.is_closed():
            self.page.close()


@pytest.fixture
def page(browser_, backend):
    pages = []

    def make(scenario="board", width=1280, **kwargs):
        p = Page(browser_, backend, scenario, width, **kwargs)
        pages.append(p)
        return p

    yield make
    for p in pages:
        p.close()


def _titles(p):
    return p.frame.locator("article.card h3.c-title").all_inner_texts()


# ── The board ────────────────────────────────────────────────────────────


def test_every_machine_in_any_state_shows(page):
    p = page()
    p.frame.locator("article.card").first.wait_for()
    pills = p.frame.locator("article.card .pill").all_inner_texts()
    assert {"HAOS", "NAS-01", "STUDIO-MAC", "BACKUP-PI"} <= set(pills)
    assert "Seagate Exos 10E2400 ST1200MM0129" in " ".join(_titles(p))
    mac = p.card("STUDIO-MAC")
    assert "3 h: Not answering" in mac.locator(".seen").inner_text()
    pi = p.card("BACKUP-PI")
    assert "This agent wants a password." in pi.inner_text()
    version = json.loads((ROOT / "custom_components/smart_sniffer/manifest.json").read_text())["version"]
    assert p.frame.locator("header .versions").inner_text().strip() == f"integration {version}"
    assert not p.errors, p.errors
    p.shot("board-1280")


def test_board_at_390_has_no_sideways_scroll_and_the_menu_bar(page):
    p = page(width=390)
    p.frame.locator("article.card").first.wait_for()
    scroll = p.doc.evaluate("document.documentElement.scrollWidth")
    assert scroll <= 390
    bar = p.page.locator("smart-sniffer-panel .bar")
    assert bar.is_visible()
    bar.locator("button.menu").click()
    assert p.page.evaluate("window.menuToggles") == 1
    p.shot("board-390")


@pytest.mark.parametrize("shell", ["", "ha"])
@pytest.mark.parametrize(("width", "height"), [(1280, 900), (390, 844)])
def test_the_panel_fills_the_window(page, shell, width, height):
    """VM999 bench on HA 2026.10.2: the page opened about 150 px tall, as
    the panel's parents give it no height there. The panel fills the window
    itself, with Home Assistant's height given (2024.4) or not (2026.10, the
    "ha" shell), wide and narrow, and the window itself never scrolls: only
    the page inside the frame does."""
    p = page(width=width, shell=shell, height=height)
    p.frame.locator("article.card").first.wait_for()
    box = p.page.evaluate("""() => {
        const el = document.querySelector('smart-sniffer-panel');
        const frame = el.shadowRoot.querySelector('iframe');
        const bar = el.shadowRoot.querySelector('.bar');
        const r = frame.getBoundingClientRect();
        return { inner: window.innerHeight, host: el.getBoundingClientRect().height,
                 frameTop: r.top, frameHeight: r.height, bar: bar.hidden ? 0 : bar.offsetHeight,
                 scroll: document.scrollingElement.scrollHeight };
    }""")
    assert abs(box["host"] - box["inner"]) <= 2, box
    assert box["frameHeight"] >= box["inner"] - box["bar"] - 2, box
    assert box["frameHeight"] >= 0.9 * box["inner"] - 56, box
    assert box["scroll"] <= box["inner"] + 1, box  # no second scrollbar
    if width <= 870:
        assert box["bar"] > 0 and abs(box["frameTop"] - box["bar"]) <= 1, box
    # The page inside scrolls on its own.
    assert p.doc.evaluate("document.documentElement.scrollHeight") > 0
    assert not p.errors, p.errors


def test_agent_line_only_with_the_app_on_haos(page):
    p = page()
    line = p.frame.locator("section.agent-line")
    line.wait_for()
    assert "a0d7b954-smart-sniffer-agent:9099" in line.inner_text()
    p.close()
    q = page("container")
    q.frame.locator("article.card").first.wait_for()
    assert q.frame.locator("section.agent-line").count() == 0


def test_haos_cards_are_hidden_never_removed_and_keep_their_label(page):
    p = page()
    haos = p.card("HAOS")
    haos.wait_for()
    assert haos.locator("button.trash").count() == 0
    assert haos.locator(".pill-ed").count() == 0
    where = haos.locator(".c-where").inner_text()
    assert where.startswith("/dev/") and "9099" not in where


def test_exit_icon_opens_the_device_in_home_assistant(page):
    p = page()
    nas = p.card("NAS-01")
    nas.wait_for()
    nas.locator("a.exit").first.click()
    assert p.wait(lambda: any(n.startswith("/config/devices/device/")
                              for n in p.page.evaluate("window.navigated")))


def test_details_and_thresholds_save_into_the_entry(page):
    p = page()
    card = p.card("Reallocated sectors")
    card.locator("button.chev").click()
    card.locator("table.attrs").first.wait_for()
    card.locator("button.tune").click()
    field = card.locator("input.thr-in").first
    field.wait_for()
    card.get_by_role("button", name="Accept current readings").click()
    card.get_by_role("button", name="Save", exact=True).click()
    assert p.wait(lambda: card.locator("button.tune[aria-pressed='false']").count() == 1)
    entries = _state(p.base)["entries"]
    thresholds = entries["01NAS00000000000000000000B"].get("thresholds") or {}
    assert any("Reallocated Sector Count" in v for v in thresholds.values())
    # The drive is judged again at once: no longer at Attention.
    assert p.wait(lambda: "Health OK" in card.inner_text() or "Maybe" in card.inner_text())
    assert not p.errors, p.errors


def test_a_threshold_above_a_billion_is_refused_with_a_message(page):
    """#76: a huge value is refused in the page, saves nothing, and Home
    Assistant's own answer (a value sent some other way) says why too."""
    p = page()
    card = p.card("Reallocated sectors")
    card.locator("button.chev").click()
    card.locator("table.attrs").first.wait_for()
    card.locator("button.tune").click()
    field = card.locator("input.thr-in").first
    field.wait_for()
    before = _state(p.base)["entries"]["01NAS00000000000000000000B"].get("thresholds")
    field.fill("10000000000000000000000")
    card.get_by_role("button", name="Save", exact=True).click()
    err = card.locator(".thr-err")
    assert p.wait(lambda: "a whole number from 0 to 1,000,000,000." in err.inner_text()), err.inner_text()
    assert card.locator("button.tune[aria-pressed='true']").count() == 1  # still editing
    assert _state(p.base)["entries"]["01NAS00000000000000000000B"].get("thresholds") == before
    # The command itself refuses it, with the same words.
    cards = _post(p.base, "/fake/ws", {"type": "smart_sniffer/panel/cards"})["result"]
    card_id = next(item["card_id"] for m in cards["machines"] for item in m["data"]["items"]
                   if item.get("verdict") and item["verdict"]["limits"]
                   and "Reallocated" in json.dumps(item["verdict"]["reasons"]))
    answer = _post(p.base, "/fake/ws", {"type": "smart_sniffer/panel/thresholds/set",
                                        "card_id": card_id,
                                        "values": {"Reallocated Sector Count": 1e22}})
    assert answer["error"]["code"] == "invalid_format"
    assert "a threshold is a whole number from 0 to 1,000,000,000" in answer["error"]["message"]
    # The largest saves.
    field.fill("1000000000")
    card.get_by_role("button", name="Save", exact=True).click()
    assert p.wait(lambda: card.locator("button.tune[aria-pressed='false']").count() == 1)
    stored = _state(p.base)["entries"]["01NAS00000000000000000000B"].get("thresholds") or {}
    assert 1000000000 in [v for values in stored.values() for v in values.values()]
    assert not p.errors, p.errors


def test_hide_and_show_again_through_the_eye(page):
    p = page()
    card = p.card("Samsung SSD 870 EVO")
    card.locator("button[aria-label='Hide this card']").click()
    assert p.wait(lambda: p.frame.locator("article.card", has_text="Samsung SSD 870 EVO").count() == 0)
    assert "hidden" in json.dumps(_state(p.base)["state"]["hidden"]) or _state(p.base)["state"]["hidden"]
    eye = p.frame.locator("button.eye-btn")
    assert eye.inner_text().strip() == "1"
    eye.click()
    p.card("Samsung SSD 870 EVO").locator("button[aria-label='Hidden. Show this card again']").click()
    assert p.wait(lambda: not any(_state(p.base)["state"]["hidden"].values()))


def test_rename_a_drive_writes_its_device_name(page):
    p = page()
    card = p.card("Samsung SSD 870 EVO")
    card.locator(".t-name").click()
    box = p.frame.locator("input.name-in")
    box.fill("Boot SSD")
    box.press("Enter")
    assert p.wait(lambda: p.frame.locator("article.card h3.c-title", has_text="Boot SSD").count() == 1)
    # Kept by Home Assistant (the device's name_by_user), not by the panel.
    assert not _state(p.base)["state"]["card_names"]
    p.page.reload()
    p.frame = p.page.frame_locator("smart-sniffer-panel iframe")
    p.frame.locator("article.card h3.c-title", has_text="Boot SSD").wait_for()


def test_rename_a_machine_is_a_panel_label(page):
    p = page()
    pill = p.card("NAS-01").locator(".pill-ed")
    pill.click()
    box = p.frame.locator(".pill-edit input.name-in")
    box.fill("Basement NAS")
    box.press("Enter")
    assert p.wait(lambda: p.frame.locator(".pill", has_text="BASEMENT NAS").count() >= 4)
    assert _state(p.base)["state"]["machine_names"] == {"01NAS00000000000000000000B": "Basement NAS"}


def test_rename_a_filesystem_card_is_kept_by_the_panel(page):
    p = page()
    card = p.card("/srv/backup")
    card.locator(".t-name").click()
    box = p.frame.locator("input.name-in")
    box.fill("Backups")
    box.press("Enter")
    assert p.wait(lambda: _state(p.base)["state"]["card_names"] == {
        "01NAS00000000000000000000B|fs:fs-md1": "Backups"})


def test_reorder_by_keyboard_is_kept(page):
    p = page()
    first = _titles(p)[0]
    grip = p.frame.locator("article.card").first.locator("button.grip")
    grip.focus()
    grip.press("ArrowRight")
    assert p.wait(lambda: _titles(p)[1] == first)
    assert p.wait(lambda: _state(p.base)["state"]["order_set"] is True)


def test_trash_removes_a_card_from_the_page_only(page):
    p = page()
    card = p.card("QEMU HARDDISK")
    trash = card.locator("button.trash")
    trash.click()
    # In Home Assistant: two buttons, Remove here and Remove here + disable.
    card.locator("button.rm-ha").wait_for()
    trash.click()
    assert p.wait(lambda: p.frame.locator("article.card", has_text="QEMU HARDDISK").count() == 0)
    removed = _state(p.base)["state"]["removed"]
    assert any(k.startswith("01NAS00000000000000000000B|") for k in removed)


def test_trash_last_card_with_entry_deletes_the_machine(page):
    p = page()
    card = p.card("STUDIO-MAC")
    card.locator("button.trash").click()
    ha = card.locator("button.rm-ha")
    assert "delete entities" in ha.inner_text()
    ha.click()
    assert p.wait(lambda: p.frame.locator("article.card", has_text="STUDIO-MAC").count() == 0)
    assert "01MAC00000000000000000000C" not in _state(p.base)["entries"]
    assert "Deleted from Home Assistant." in p.frame.locator("p.toast").inner_text()


def test_password_on_the_card_runs_reauth(page):
    p = page()
    card = p.card("BACKUP-PI")
    card.locator("input[type=password]").fill("wrong")
    card.get_by_role("button", name="Authenticate").click()
    assert p.wait(lambda: "That password was refused." in card.inner_text())
    card.locator("input[type=password]").fill("fieldpass")
    card.get_by_role("button", name="Authenticate").click()
    assert p.wait(lambda: p.frame.locator("article.card", has_text="BACKUP-PI")
                  .filter(has_text="Health OK").count() == 1)


def test_a_slowed_down_agent_says_wait_not_refused(page):
    """v1.0 agents answer 429 after repeated wrong passwords."""
    p = page()
    card = p.card("BACKUP-PI")
    card.locator("input[type=password]").fill("slow")
    card.get_by_role("button", name="Authenticate").click()
    assert p.wait(lambda: "try again in a minute" in card.inner_text())
    assert "That password was refused." not in card.inner_text()
    assert not p.errors, p.errors


def test_plus_card_lists_discovered_agents_and_adds_them(page):
    p = page()
    p.frame.locator("button.card.ghost").click()
    row = p.frame.locator(".pick-row", has_text="office-nuc")
    row.wait_for()
    assert row.locator("input.tick").is_checked()
    p.frame.get_by_role("button", name="Add 1").click()
    assert p.wait(lambda: p.frame.locator(".pill", has_text="OFFICE-NUC").count() >= 1)
    assert p.frame.locator("button.card.ghost").count() == 1


def test_add_by_hand_checks_then_adds(page):
    p = page()
    p.frame.locator("button.card.ghost").click()
    p.frame.locator(".pick-row").first.wait_for()
    host = p.frame.locator("input.host")
    host.fill("10.0.10.98")
    p.frame.get_by_role("button", name="Check").click()
    msg = p.frame.locator("p.check-msg")
    assert p.wait(lambda: "is not a SMART Sniffer agent" in msg.inner_text())
    host.fill("nowhere.lan")
    p.frame.get_by_role("button", name="Check").click()
    assert p.wait(lambda: "Nothing answered at nowhere.lan:9099." in msg.inner_text())
    host.fill("10.0.20.14")
    p.frame.get_by_role("button", name="Check").click()
    assert p.wait(lambda: "Added 10.0.20.14 to the list, ticked." in msg.inner_text())
    assert "wants a password" in p.frame.locator(".add-foot").inner_text()
    p.shot("plus-open-1280")
    p.frame.get_by_role("button", name="Add 2").click()
    # The one that wants a password asks for it on its card.
    assert p.wait(lambda: p.frame.locator("article.card", has_text="MEDIA-BOX")
                  .filter(has_text="This agent wants a password.").count() == 1)


def test_agentic_access_in_the_panel(page):
    p = page()
    p.frame.get_by_role("link", name="Agentic access").click()
    pre = p.frame.locator("pre.ax-json")
    assert p.wait(lambda: '"schema": "smart-sniffer-agentic-access"' in pre.inner_text())
    doc = json.loads(pre.inner_text())
    assert {a["name"] for a in doc["agents"]} >= {"HAOS", "nas-01", "studio-mac", "backup-pi"}
    assert "fieldpass" not in pre.inner_text()
    assert "4 agents" in p.frame.locator(".ax-meta").inner_text()
    with p.page.expect_download() as dl:
        p.frame.get_by_role("button", name="Download").click()
    assert dl.value.suggested_filename.startswith("smart-sniffer-")
    p.shot("agentic-1280")
    p.frame.get_by_role("link", name="Control Center").click()
    p.frame.locator("article.card").first.wait_for()


def test_card_download_is_a_replica_file(page):
    p = page()
    card = p.card("Samsung SSD 870 EVO")
    with p.page.expect_download() as dl:
        card.locator("button[aria-label='Download as a file']").click()
    path = dl.value.path()
    doc = json.loads(Path(path).read_text())
    assert doc["format"] == "smart-sniffer-replica"
    assert doc["meta"]["serial"].startswith("REPLICA-")


def test_app_note_on_haos_without_the_app_and_dismissed_for_everyone(page):
    p = page("empty")
    empty = p.frame.locator("p.empty-line")
    empty.wait_for()
    assert empty.inner_text() == "No machines yet. Add one with the + card."
    note = p.frame.locator("p.app-note").first
    assert "Install the SMART Sniffer App." in note.inner_text()
    p.shot("empty-1280")
    p.frame.locator("button.card.ghost").click()
    assert p.frame.locator(".add-note").count() == 1
    p.shot("plus-empty-1280")
    p.frame.locator("p.app-note").first.locator("button.notice-x").click()
    assert p.wait(lambda: p.frame.locator("p.app-note").count() == 0)
    assert _state(p.base)["state"]["notes"] == {"app_hint": True}


def test_live_update_when_a_machine_stops_answering(page):
    p = page()
    card = p.card("NAS-01")
    card.wait_for()
    _post(p.base, "/fake/control", {"action": "down", "entry_id": "01NAS00000000000000000000B"})
    assert p.wait(lambda: "not answering" in p.card("NAS-01").locator(".seen").inner_text().lower())
    _post(p.base, "/fake/control", {"action": "up", "entry_id": "01NAS00000000000000000000B"})
    assert p.wait(lambda: "Last seen" in p.card("NAS-01").locator(".seen").inner_text())


def test_page_xss_rules():
    """Same origin as Home Assistant: no x-html, no innerHTML, no data-built
    links (App rules, kept)."""
    panel = ROOT / "custom_components" / "smart_sniffer" / "panel"
    html = (panel / "index.html").read_text()
    js = (panel / "cc.js").read_text() + (panel / "panel.js").read_text()
    assert "x-html" not in html
    assert "innerHTML" not in js and "outerHTML" not in js and "insertAdjacentHTML" not in js
    assert "eval(" not in js and "new Function" not in js


@pytest.mark.skipif(not SHOTS, reason="SS_PANEL_SHOTS is not set")
@pytest.mark.parametrize("width", [1280, 390])
def test_screenshots(page, width):
    """The set for the owner: the board, Details and thresholds open, the +
    card open, the empty page with the App note, Agentic access."""
    p = page(width=width)
    p.frame.locator("article.card").first.wait_for()
    p.shot(f"board-{width}")
    card = p.card("Reallocated sectors")
    card.locator("button.chev").click()
    card.locator("table.attrs").first.wait_for()
    p.shot(f"details-{width}")
    card.locator("button.tune").click()
    card.locator("input.thr-in").first.wait_for()
    p.shot(f"thresholds-{width}")
    p.page.close()
    p = page(width=width)
    p.frame.locator("button.card.ghost").click()
    p.frame.locator(".pick-row").first.wait_for()
    p.shot(f"plus-open-{width}")
    p.page.close()
    p = page("empty", width=width)
    p.frame.locator("p.empty-line").wait_for()
    p.shot(f"empty-app-note-{width}")
    p.frame.locator("button.card.ghost").click()
    p.frame.locator(".add-note").wait_for()
    p.shot(f"plus-empty-app-note-{width}")
    p.page.close()
    p = page(width=width)
    p.frame.get_by_role("link", name="Agentic access").click()
    p.frame.locator("pre.ax-json", has_text="smart-sniffer-agentic-access").wait_for()
    p.shot(f"agentic-{width}")


# ── The Replica (v0.9) ───────────────────────────────────────────────────


def _open_plus(p):
    """The + card open, the Network row discovery ticked unticked."""
    p.frame.locator("button.card.ghost").click()
    p.frame.locator(".area-replica .replica-pick label").first.wait_for()
    rows = p.frame.locator(".pick-row input:checked")
    p.wait(lambda: rows.count() > 0, timeout=2)
    for i in range(rows.count()):
        rows.nth(0).uncheck()


def _rep_row(p, name):
    return p.frame.locator(".area-replica .replica-pick label", has_text=name).first


def test_plus_replica_picks_files_into_the_replica_machine(page):
    p = page()
    _open_plus(p)
    area = p.frame.locator(".area-replica")
    assert "Test drives for trying alerts and automations." in area.inner_text()
    assert "Shipped with SMART Sniffer" in area.inner_text()
    assert "SATA drive" in _rep_row(p, "SATA HDD, healthy").inner_text()
    assert "ZFS pool" in _rep_row(p, "ZFS pool, degraded").inner_text()
    _rep_row(p, "SATA HDD, reallocated sectors").locator("input").check()
    _rep_row(p, "ZFS pool, degraded").locator("input").check()
    p.frame.get_by_role("button", name="Add 2").click()
    assert p.wait(lambda: p.frame.locator(".pill-ghost", has_text="REPLICA").count() == 2)
    card = p.card("SATA HDD, reallocated sectors")
    assert "Attention" in card.inner_text()
    assert card.locator(".pill-ed").count() == 0  # the machine keeps its label
    pool = p.frame.locator("article.card", has_text="ZFS pool, degraded").first
    assert "DEGRADED" in pool.inner_text()
    entries = _state(p.base)["entries"]
    assert any(e.get("kind") == "replica" and e["host"] == "replica.invalid" for e in entries.values())
    assert not p.errors, p.errors


def _shots(p, width):
    tag = "1280" if width == 1280 else "390"
    p.frame.locator(".pill-ghost").first.wait_for()
    p.shot(f"replica-cards-{tag}")
    _open_plus(p)
    p.frame.locator(".ghost-open").scroll_into_view_if_needed()
    p.shot(f"replica-picker-{tag}")


def test_replica_board_and_picker_1280(page):
    p = page("replica")
    rows = p.frame.locator(".area-replica")
    p.frame.locator(".pill-ghost").first.wait_for()
    # The file gone: its card says so, and can be removed.
    gone = p.card("Old test drive")
    assert "This replica file is gone. Remove this drive and pick another." in gone.inner_text()
    # The replicas-moved note, once.
    assert "Replicas moved into the integration." in p.frame.locator("p.moved-note").inner_text()
    _shots(p, 1280)
    text = rows.inner_text()
    for group in ("Shipped with SMART Sniffer", "Your replicas", "From /share/smart-sniffer/replicas"):
        assert group in text
    assert "Not a replica file" in _rep_row(p, "broken").inner_text()
    assert _rep_row(p, "broken").locator("input").is_disabled()
    assert "Upload a replica" in rows.inner_text()
    assert scroll_ok(p, 1280)
    assert not p.errors, p.errors


def scroll_ok(p, width):
    return p.doc.evaluate("document.documentElement.scrollWidth") <= width


def test_replica_board_and_picker_390(page):
    p = page("replica", width=390)
    _shots(p, 390)
    assert scroll_ok(p, 390)
    assert not p.errors, p.errors


def test_agentic_header_uses_the_documents_counts(page):
    """The header line's numbers are the document's counts: real agents
    apart from the Replica's simulated drives and pools (VM999 bench)."""
    p = page("replica")
    p.frame.locator(".pill-ghost").first.wait_for()
    p.frame.get_by_role("link", name="Agentic access").click()
    pre = p.frame.locator("pre.ax-json")
    assert p.wait(lambda: '"schema": "smart-sniffer-agentic-access"' in pre.inner_text())
    counts = json.loads(pre.inner_text())["counts"]
    meta = p.frame.locator(".ax-meta").inner_text()
    word = lambda n, one, many: f"{n} {one if n == 1 else many}"  # noqa: E731
    assert word(counts["agents"], "agent", "agents") in meta
    assert word(counts["drives"], "drive", "drives") in meta
    assert counts["replica_drives"] > 0
    assert f"Replica: {word(counts['replica_drives'], 'drive', 'drives')}" in meta
    if counts["replica_pools"]:
        assert word(counts["replica_pools"], "pool", "pools") in meta.split("Replica:")[1]
    total = counts["agents"] + 1
    assert f"{total} agents" not in meta  # the Replica is not counted as an agent
    assert not p.errors, p.errors


def test_replica_trash_removes_the_pick_not_the_file(page):
    p = page("replica")
    card = p.card("Old test drive")
    card.locator("button.trash").click()
    assert card.locator("button.rm-ha").count() == 0  # one Remove? only
    assert "Its file stays in your replicas." in card.locator("button.trash").get_attribute("aria-label")
    card.locator("button.trash").click()
    assert p.wait(lambda: p.frame.locator("article.card", has_text="Old test drive").count() == 0)
    assert p.frame.locator(".pill-ghost").count() == 2
    p.frame.locator("p.moved-note button.notice-x").click()
    assert p.wait(lambda: p.frame.locator("p.moved-note").count() == 0)
    assert _state(p.base)["state"]["notes"]["replicas_moved"] is True


def test_save_as_replica_lands_in_the_library(page):
    p = page()
    card = p.card("Samsung SSD 870 EVO")
    card.locator("button[aria-label='Save as replica']").click()
    toast = p.frame.locator("p.toast")
    assert p.wait(lambda: "Saved to your replicas." in toast.inner_text())
    assert "Samsung SSD 870 EVO 500GB, saved" in toast.inner_text()
    _open_plus(p)
    row = _rep_row(p, "Samsung SSD 870 EVO 500GB, saved")
    assert "Your replicas" in p.frame.locator(".area-replica").inner_text()
    row.locator("input").check()
    p.frame.get_by_role("button", name="Add 1").click()
    assert p.wait(lambda: p.frame.locator(".pill-ghost", has_text="REPLICA").count() == 1)
    # Never on a Replica card.
    rep = p.frame.locator("article.card", has=p.frame.locator(".pill-ghost")).first
    assert rep.locator("button[aria-label='Save as replica']").count() == 0


def test_upload_a_replica_and_its_errors(page, tmp_path):
    p = page()
    _open_plus(p)
    seed = json.loads((ROOT / "custom_components" / "smart_sniffer" / "replicas" / "nvme-wear.json").read_text())
    good = tmp_path / "mine.json"
    good.write_text(json.dumps({**seed, "name": "My uploaded NVMe"}))
    p.frame.locator("input[type=file]").set_input_files(str(good))
    row = _rep_row(p, "My uploaded NVMe")
    row.wait_for()
    assert row.locator("input").is_checked()
    bad = tmp_path / "bad.json"
    bad.write_text('{"format": "nope"}')
    p.frame.locator("input[type=file]").set_input_files(str(bad))
    msg = p.frame.locator(".up-msg")
    assert p.wait(lambda: msg.inner_text() == "That file is not a replica file.")
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (1024 * 1024 + 1))
    p.frame.locator("input[type=file]").set_input_files(str(big))
    assert p.wait(lambda: msg.inner_text() == "That file is over 1 MB.")
    p.frame.get_by_role("button", name="Add 1").click()
    assert p.wait(lambda: p.frame.locator("article.card", has_text="My uploaded NVMe").count() == 1)


def test_the_caps_disable_further_ticks(page):
    p = page("replica")
    _post(p.base, "/fake/control", {"action": "fill"})
    p.page.reload()
    p.frame = p.page.frame_locator("smart-sniffer-panel iframe")
    p.frame.locator(".pill-ghost").first.wait_for()
    _open_plus(p)
    area = p.frame.locator(".area-replica")
    assert p.wait(lambda: "The Replica holds up to 12 drives and 4 pools." in area.inner_text())
    assert _rep_row(p, "NVMe, healthy").locator("input").is_disabled()
    assert _rep_row(p, "ZFS pool, healthy").locator("input").is_disabled()


# ── Round 3 (owner's VM999 review) ───────────────────────────────────────


def test_network_lists_seen_added_and_scans_like_the_app(page):
    """The + card's Network: every agent zeroconf sees (the added one shown
    as added, not selectable), the discovery waiting, and the HA App 0.3.1
    block scan around this Home Assistant, run at once."""
    p = page()
    p.frame.locator("button.card.ghost").click()
    area = p.frame.locator("section.area-net")
    nas = p.frame.locator(".pick-row", has_text="nas-01")
    nas.wait_for()
    assert "nas-01, already added" in nas.inner_text()
    assert nas.locator("input.tick").is_disabled()
    assert p.frame.locator(".pick-row", has_text="office-nuc").locator("input.tick").is_checked()
    block = area.locator("input[aria-label='Network block']")
    assert block.input_value() == "10.0.10.0/24"
    # The scan ran: the bar is full, the new and added counts are shown.
    assert p.wait(lambda: "already added" in area.locator(".scan-prog").inner_text())
    assert "Home Assistant has found no other agent" not in area.inner_text()
    assert area.get_by_role("button", name="Rescan").count() == 1
    # Another block: garage-pi, ticked, with its lock.
    block.fill("10.0.30.0/24")
    area.get_by_role("button", name="Scan").click()
    row = p.frame.locator(".pick-row", has_text="garage-pi")
    row.wait_for()
    assert row.locator("input.tick").is_checked() and row.locator("svg.lock").count() == 1
    # Too wide: the block around this Home Assistant is offered.
    block.fill("10.0.0.0/16")
    area.get_by_role("button", name="Scan").click()
    wide = area.locator(".scan-wide")
    assert p.wait(lambda: "That is 65,534 addresses." in wide.inner_text())
    wide.get_by_role("button", name="Use 10.0.10.0/24").click()
    assert p.wait(lambda: block.input_value() == "10.0.10.0/24")
    p.shot("r3-network-1280")
    assert not p.errors, p.errors


def test_network_says_nothing_found_only_when_nothing_is(page):
    p = page("empty")
    p.frame.locator("button.card.ghost").click()
    area = p.frame.locator("section.area-net")
    assert p.wait(lambda: "None answered on 10.0.10.0/24, port 9099." in area.inner_text())
    assert "Home Assistant has found no other agent on the network." in area.inner_text()
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_plus_opens_in_view_with_the_keyboard_in_it(page, width):
    p = page("replica", width=width)
    p.frame.locator(".pill-ghost").first.wait_for()
    p.frame.locator("button.card.ghost").scroll_into_view_if_needed()
    p.doc.evaluate("window.scrollTo(0, 0)")  # the ghost box below the window
    p.frame.locator("button.card.ghost").evaluate("el => el.click()")
    p.frame.locator(".ghost-open").wait_for()
    assert p.wait(lambda: p.doc.evaluate("""() => {
        const r = document.querySelector('.ghost-open').getBoundingClientRect();
        return r.top >= -1 && r.top < window.innerHeight - 40;
    }"""))
    assert p.doc.evaluate("document.activeElement.getAttribute('aria-label')") == "Network block"
    assert not p.errors, p.errors


def test_delete_your_own_replica_file_with_the_cards_trash(page):
    p = page("replica")
    _open_plus(p)
    area = p.frame.locator(".area-replica")
    office = area.locator(".rep-row", has_text="Office SSD, saved")
    # Only your own files have a trash: never a shipped or /share one.
    assert area.locator(".rep-row", has_text="SATA HDD, healthy").first.locator("button.rep-del").count() == 0
    assert area.locator(".rep-row", has_text="Lab NVMe, from the share").locator("button.rep-del").count() == 0
    trash = office.locator("button.rep-del")
    trash.click()
    assert "Delete?" in trash.inner_text() and "armed" in trash.get_attribute("class")
    p.shot("r3-replica-delete-armed-1280")
    if "armed" not in trash.get_attribute("class"):  # the shot's resize moved the pointer off it
        trash.click()
    trash.click()
    assert p.wait(lambda: area.locator(".rep-row", has_text="Office SSD, saved").count() == 0)
    # A file a Replica card shows: its drive first.
    _rep_row(p, "Lab NVMe").wait_for()
    broken = area.locator(".rep-row", has_text="broken")
    broken.locator("button.rep-del").click()
    broken.locator("button.rep-del").click()
    assert p.wait(lambda: area.locator(".rep-row", has_text="broken").count() == 0)
    assert not p.errors, p.errors


def test_a_picked_file_is_not_deleted(page, tmp_path):
    p = page()
    _open_plus(p)
    seed = json.loads((ROOT / "custom_components" / "smart_sniffer" / "replicas" / "nvme-wear.json").read_text())
    mine = tmp_path / "mine.json"
    mine.write_text(json.dumps({**seed, "name": "Picked NVMe"}))
    p.frame.locator("input[type=file]").set_input_files(str(mine))
    _rep_row(p, "Picked NVMe").wait_for()
    p.frame.get_by_role("button", name="Add 1").click()
    assert p.wait(lambda: p.frame.locator("article.card", has_text="Picked NVMe").count() == 1)
    _open_plus(p)
    row = p.frame.locator(".area-replica .rep-row", has_text="Picked NVMe")
    row.locator("button.rep-del").click()
    row.locator("button.rep-del").click()
    err = p.frame.locator(".area-replica .rep-ask-err")
    assert p.wait(lambda: err.count() == 1 and err.inner_text() == "Remove its replica drive first.")
    assert row.count() == 1
    assert not p.errors, p.errors


def test_big_numbers_read_cleanly_with_the_exact_one_behind(page):
    p = page()
    card = p.card("Reallocated sectors")
    powered = card.locator(".c-stats .st-t", has_text="Powered").locator(".st-v").inner_text()
    assert powered.endswith(" d"), powered  # power-on as days
    card.locator("button.chev").click()
    table = card.locator("table.attrs").first
    table.wait_for()
    lba = table.locator("tr", has_text="Total_LBAs_Written").locator("td.c-raw .bign")
    shown = lba.inner_text()
    assert shown.endswith(("TB", "GB", "MB")) and "LBAs" in lba.get_attribute("title")
    assert table.locator(".raw-sub").count() == 0  # no second line
    poh = table.locator("tr", has_text="Power_On_Hours").locator("td.c-raw .bign")
    assert poh.inner_text().endswith(" d") and "hours" in poh.get_attribute("title")
    lba.click()
    pop = p.frame.locator(".numpop")
    pop.wait_for()
    assert "LBAs" in pop.inner_text() and pop.get_by_role("button", name="Copy").count() == 1
    # The header's copy glyph, not a word.
    assert pop.locator("button.copy svg use").get_attribute("href") == "#copy"
    assert pop.locator("button.copy").inner_text().strip() == ""
    p.shot("r3-lba-popover-1280")
    p.page.keyboard.press("Escape")
    assert p.wait(lambda: pop.count() == 0)
    assert not p.errors, p.errors


def test_replica_cards_dashed_hidden_cards_dotted(page):
    p = page("replica")
    rep = p.frame.locator("article.card", has=p.frame.locator(".pill-ghost")).first
    rep.wait_for()
    style = lambda el: el.evaluate("e => getComputedStyle(e).borderTopStyle")  # noqa: E731
    assert style(rep) == "dashed" and "is-replica" in rep.get_attribute("class")
    nas = p.card("NAS-01")
    assert style(nas) == "solid"
    # The dashes are the plain card border's colour and width, never brighter.
    color = lambda el: el.evaluate(  # noqa: E731
        "e => [getComputedStyle(e).borderTopColor, getComputedStyle(e).borderTopWidth, getComputedStyle(e).opacity]")
    assert color(rep) == color(nas)
    nas.locator("button[aria-label='Hide this card']").click()
    p.frame.locator("header button.eye-btn").click()
    hidden = p.frame.locator("article.card.is-hidden").first
    hidden.wait_for()
    assert style(hidden) == "dotted"
    p.shot("r4-replica-dashed-hidden-dotted-1280")
    assert not p.errors, p.errors


def test_replica_readings_edited_in_the_tune_editor(page):
    p = page("replica")
    card = p.card("SATA HDD, reallocated sectors")
    assert "Attention" in card.inner_text()
    card.locator("button.chev").click()
    card.locator("button.tune").click()
    field = card.locator("input.rep-in[aria-label='Raw value of 5 Reallocated_Sector_Ct']")
    field.wait_for()
    p.shot("r3-replica-edit-1280")
    field.fill("0")
    assert "pending" in field.get_attribute("class")
    card.locator("input.rep-in[aria-label='Raw value of 196 Reallocated_Event_Count']").fill("0")
    card.get_by_role("button", name="Save").click()
    toast = p.frame.locator("p.toast")
    assert p.wait(lambda: "Saved as a copy in your replicas." in toast.inner_text()), \
        card.locator(".thr-err").inner_text()
    edited = p.card("SATA HDD, reallocated sectors, edited")
    assert p.wait(lambda: "Health OK" in edited.inner_text())
    # Only on Replica cards.
    real = p.card("NAS-01")
    real.locator("button.chev").first.click()
    if real.locator("button.tune").count():
        real.locator("button.tune").click()
        real.locator("input.thr-in").first.wait_for()
        assert real.locator("input.rep-in").count() == 0
    assert not p.errors, p.errors


def test_a_machine_added_elsewhere_is_announced_with_a_way_to_it(page):
    p = page()
    p.frame.locator("article.card").first.wait_for()
    _post(p.base, "/fake/ws", {"type": "smart_sniffer/panel/agent/add",
                               "hosts": [{"address": "10.0.10.61", "port": 9099}]})
    toast = p.frame.locator("p.toast")
    assert p.wait(lambda: "Added office-nuc." in toast.inner_text() or "Added 10.0.10.61" in toast.inner_text())
    toast.get_by_role("button", name="Show").click()
    assert p.wait(lambda: p.frame.locator("article.card.flash").count() == 1)
    assert not p.errors, p.errors


# ── The SMART Sniffer App's handover (v0.9) ──────────────────────────────


@pytest.mark.parametrize("width", [1280, 390])
def test_app_handover_report_line(page, width):
    p = page("imported", width=width)
    note = p.frame.locator(".import-note")
    note.wait_for()
    text = note.inner_text()
    assert "Moved 1 machine from the SMART Sniffer App." in text
    assert "With them: 1 already here, 1 name." in text
    assert "1 machine not moved." in text
    # The machine that does not answer is on the page anyway, offline.
    p.frame.locator("article.card", has_text="10.0.10.250").first.wait_for()
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    note.get_by_role("button", name="Show").click()
    assert p.wait(lambda: "printer room:9099: not a valid address" in note.inner_text())
    p.shot(f"import-report-{width}")
    note.get_by_role("button", name="Discard printer room:9099").click()
    assert p.wait(lambda: "not moved" not in note.inner_text())
    note.get_by_role("button", name="Dismiss").click()
    assert p.wait(lambda: p.frame.locator(".import-note").count() == 0)
    state = _state(p.base)
    assert state["state"]["machine_names"].get("01NAS00000000000000000000B") == "Basement NAS"
    assert not p.errors, p.errors


def test_app_handover_report_dismissed_stays_dismissed(page):
    p = page("imported")
    note = p.frame.locator(".import-note")
    note.wait_for()
    note.get_by_role("button", name="Dismiss").click()
    assert p.wait(lambda: p.frame.locator(".import-note").count() == 0)
    p.page.reload()
    p.page.wait_for_selector("smart-sniffer-panel")
    frame = p.page.frame_locator("smart-sniffer-panel iframe")
    frame.locator("article.card").first.wait_for()
    p.page.wait_for_timeout(500)
    assert frame.locator(".import-note").count() == 0
    assert "fieldpass" not in json.dumps(_state(p.base)["state"])


def test_agentic_raw_link_and_token_guide(page):
    p = page()
    p.frame.get_by_role("link", name="Agentic access").click()
    p.frame.locator("pre.ax-json", has_text="smart-sniffer-agentic-access").wait_for()
    guide = p.frame.locator(".ax-token").inner_text()
    assert 'curl -H "Authorization: Bearer <token>" http://<ha>/api/smart_sniffer/agentic.json' in guide
    assert "?fresh=1" in guide and "?download=1" in guide
    raw = p.frame.get_by_role("link", name="Raw JSON")
    raw.wait_for()
    assert raw.get_attribute("href").startswith("/api/smart_sniffer/agentic.json?authSig=")
    with p.page.expect_popup() as popup:
        raw.click()
    tab = popup.value
    tab.wait_for_load_state()
    doc = json.loads(tab.locator("body").inner_text())
    assert doc["schema"] == "smart-sniffer-agentic-access"
    assert "fieldpass" not in tab.content()
    tab.close()
    p.shot("agentic-raw-1280")
    assert not p.errors, p.errors


# ── Round 6: vitals line, Details top, Device Statistics, one number rule ─


def _open(card):
    card.locator("button.chev").first.click()
    card.locator(".details").first.wait_for()


def _stats(card):
    """A card's stat row as (label, value) pairs, labels as written in the
    page (the uppercase is CSS)."""
    return card.locator(".c-stats .st-t").evaluate_all(
        "els => els.map(e => [e.querySelector('dt').textContent, e.querySelector('dd').textContent])")


def test_vitals_stat_row_temperature_days_written_read_worn(page):
    p = page()
    # NVMe (the App's agent): worn from the log's percentage_used.
    nvme = p.card("Samsung SSD 980 PRO 1TB")
    tiles = _stats(nvme)
    assert [k for k, _ in tiles] == ["Temp", "Powered", "Written", "Read", "Worn"], tiles
    values = dict(tiles)
    assert re.fullmatch(r"\d+ C", values["Temp"]) and re.fullmatch(r"[\d,]+ d", values["Powered"]), tiles
    assert values["Written"] == "4.67 TB" and values["Read"] == "9.34 TB" and values["Worn"] == "3%", tiles
    # Shown in capitals, a hairline before every tile (the first one clipped).
    assert nvme.locator(".st-k").first.inner_text() == "TEMP"
    lines = nvme.locator(".st-t").evaluate_all("els => els.map(e => getComputedStyle(e).borderLeftStyle)")
    assert set(lines) == {"solid"}, lines
    clip = nvme.locator(".c-stats").evaluate(
        "e => [e.getBoundingClientRect().left, e.querySelector('.st-t').getBoundingClientRect().left,"
        " getComputedStyle(e).overflow]")
    assert clip[1] < clip[0] and clip[2] == "hidden", clip
    # No status colours, no chips; the units in the lighter grey.
    assert nvme.locator(".c-stats .pill, .c-stats .chip").count() == 0
    colors = nvme.locator(".st-v > span").evaluate_all("els => [...new Set(els.map(e => getComputedStyle(e).color))]")
    assert len(colors) == 1, colors
    # Full units, never a bare T, G or M.
    assert all(re.search(r"\d (TB|GB|MB|kB|B)$", values[k]) for k in ("Written", "Read")), tiles
    # A SATA SSD with no Device Statistics: its wear attribute is never made
    # into "worn". Read only when known (this one has no attribute 242).
    ssd = dict(_stats(p.card("Samsung SSD 870 EVO 500GB")))
    assert "Written" in ssd and "Worn" not in ssd and "Read" not in ssd, ssd
    # A hard disk with Device Statistics but no page 7: no worn either.
    hdd = dict(_stats(p.card("WDC  WUH721414ALE604")))
    assert "Written" in hdd and "Read" in hdd and "Worn" not in hdd, hdd
    # A virtual disk that reports nothing: no row at all, no stray hairline.
    vd = p.card("QEMU HARDDISK")
    assert vd.locator(".c-stats, .st-t, .c-vitals").count() == 0
    assert not p.errors, p.errors


def test_stat_row_leaves_out_what_is_not_reported_and_zero_degrees(page):
    p = page()
    p.card("Samsung SSD 980 PRO 1TB")
    got = p.doc.evaluate("""() => {
      const x = Alpine.$data(document.querySelector('main.page'));
      const card = (stats) => ({ kind: 'drive', it: { drive: { smart_data: {} }, view: { stats } } });
      const keys = (c) => x.stats(c).map((t) => t.k + '=' + t.n + t.u);
      return {
        zero: keys(card({ temp_c: 0, power_on_hours: 12000 })),
        missing: keys(card({ power_on_hours: 30 })),
        none: x.stats(card({ temp_c: 0 })).length,
        warm: keys(card({ temp_c: 41 })),
        pool: x.stats({ kind: 'pool', it: {} }).length,
      };
    }""")
    assert got["zero"] == ["Powered=500 d"], got
    assert got["missing"] == ["Powered=30 h"], got
    assert got["none"] == 0 and got["pool"] == 0, got
    assert got["warm"] == ["Temp=41 C"], got
    assert not p.errors, p.errors


@pytest.mark.parametrize(("width", "card_px"), [(1100, 340), (390, 358)])
def test_stat_row_is_one_row_with_all_five(page, width, card_px):
    p = page(width=width)
    nvme = p.card("Samsung SSD 980 PRO 1TB")
    assert abs(nvme.evaluate("e => e.getBoundingClientRect().width") - card_px) <= 2
    tops = lambda: nvme.locator(".st-t").evaluate_all(  # noqa: E731
        "els => els.map(e => Math.round(e.getBoundingClientRect().top))")
    assert len(tops()) == 5 and len(set(tops())) == 1, tops()
    p.shot(f"r7-stat-row-{width}")
    # Still one row with the widest values a drive gives.
    wide = nvme.evaluate("""card => {
      const row = card.querySelector('.c-stats .st-row');
      const vals = ['-12 C', '12,345 d', '999 TB', '999 TB', '100%'];
      row.querySelectorAll('.st-v').forEach((d, i) => { d.textContent = vals[i]; });
      return [...row.querySelectorAll('.st-t')].map(e => Math.round(e.getBoundingClientRect().top));
    }""")
    assert len(set(wide)) == 1, wide
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_details_top_names_the_drive(page, width):
    p = page("replica", width=width)
    card = p.card("SATA HDD, reallocated sectors")
    _open(card)
    ident = card.locator("dl.kv.ident")
    labels = ident.locator("dt").all_inner_texts()
    assert labels == ["Model", "Serial", "Firmware", "Capacity", "Interface"], labels
    values = ident.locator("dd").all_inner_texts()
    assert values[0] == "Seagate Barracuda ST2000DM008"
    assert values[2:] == ["0001", "2.00 TB", "SATA 6.0 Gb/s"], values
    # No copy glyph at rest: model, serial and firmware open the popover,
    # and every value lines up on the right.
    assert ident.locator("button.copy").count() == 0
    assert ident.locator(".bign.txt").all_inner_texts() == [values[0], values[1], values[2]]
    rights = ident.locator("dd").evaluate_all(
        "els => els.map(e => Math.round((e.querySelector('.v') || e).getBoundingClientRect().right))")
    assert len(set(rights)) == 1, rights
    # The old rows are gone.
    details = card.locator(".details").inner_text()
    assert "Data Read" not in details and "not applicable" not in details
    # Device Statistics follow the attribute table, inside the same Details.
    assert card.locator(".details .devstat h4").inner_text().lower() == "device statistics"
    assert card.locator(".details").count() == 1
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    p.shot(f"r6-replica-details-{width}")
    # A field machine: Connect by hand comes after the drive's own lines.
    nas = p.card("WDC  WUH721414ALE604")
    _open(nas)
    order = nas.locator(".details > *").evaluate_all("els => els.map(e => e.className)")
    assert order.index("kv ident") < order.index("conn"), order
    assert not p.errors, p.errors


def test_nvme_details_say_nvme_and_no_device_statistics(page):
    p = page()
    nvme = p.card("Samsung SSD 980 PRO 1TB")
    _open(nvme)
    ident = nvme.locator("dl.kv.ident")
    labels = ident.locator("dt").all_inner_texts()
    # The mock's NVMe drive gives no firmware or capacity: left out.
    assert labels == ["Model", "Serial", "Interface"], labels
    assert ident.locator("dd").all_inner_texts()[-1] == "NVMe"
    assert nvme.locator(".devstat").count() == 0
    assert not p.errors, p.errors


def test_device_statistics_table_takes_the_stand_in_rows(page):
    p = page()
    card = p.card("WDC  WUH721414ALE604")
    _open(card)
    attrs = card.locator("table.attrs").first
    attrs.wait_for()
    # The page 4 count no longer sits in the attribute table...
    assert "from device statistics" not in attrs.inner_text().lower()
    # ...but in Device Statistics, marked, with its note.
    ds = card.locator("table.devstat-t")
    row = ds.locator("tr", has_text="Reported uncorrectable")
    assert "crit" in row.get_attribute("class")
    assert row.locator("td.c-raw").inner_text() == "18"
    assert "expected 0" in row.inner_text()
    names = ds.locator("td.nm .lb").all_inner_texts()
    assert {"Power cycles", "Temperature, lifetime max", "Temperature, lifetime min",
            "Time above the operating maximum", "Reallocated sectors", "Reported uncorrectable"} <= set(names), names
    # What the stat row shows is left out here.
    assert not {"Temperature", "Power-on hours", "Data written", "Data read", "Endurance used"} & set(names), names
    assert ds.locator("td.c-raw").all_inner_texts()[names.index("Temperature, lifetime max")].endswith(" C")
    p.shot("r6-devstat-1280")
    assert not p.errors, p.errors


def test_one_number_rule_everywhere(page):
    p = page("replica")
    card = p.card("SATA HDD, reallocated sectors")
    written = dict(_stats(card))["Written"]
    _open(card)
    attr = card.locator("table.attrs").first.locator("tr", has_text="Total_LBAs_Written").locator(".bign").inner_text()
    assert attr == written, (attr, written)
    assert re.fullmatch(r"\d\.\d\d TB|\d\d\.\d TB|\d{3} [GT]B", attr), attr  # three figures
    # The rule itself.
    fmt = p.doc.evaluate("""() => {
      const x = Alpine.$data(document.querySelector('main.page'));
      return [x.bytes(5104198542848), x.bytes(19834000000000), x.bytes(898000000000), x.bytes(999.6e9),
              x.bytes(512), x.compact(344046933), x.compact(12345), x.bytes(2000398934016)];
    }""")
    assert fmt == ["5.10 TB", "19.8 TB", "898 GB", "1.00 TB", "512 B", "344 M", "12,345", "2.00 TB"], fmt
    assert not p.errors, p.errors


def test_formatted_numbers_underline_only_on_hover(page):
    p = page()
    card = p.card("Samsung SSD 980 PRO 1TB")
    big = card.locator(".c-stats .bign").first
    deco = lambda: big.evaluate("e => getComputedStyle(e).textDecorationLine")  # noqa: E731
    assert deco() == "none"
    assert p.doc.evaluate("matchMedia('(hover: hover)').matches")
    big.hover()
    assert p.wait(lambda: deco() == "underline")
    assert big.evaluate("e => getComputedStyle(e).cursor") == "pointer"
    assert big.get_attribute("title")
    big.click()
    p.frame.locator(".numpop").wait_for()
    assert not p.errors, p.errors


def test_a_phone_gets_no_underline_and_a_tap_opens_the_number(page):
    p = page(width=390, touch=True)
    assert not p.doc.evaluate("matchMedia('(hover: hover)').matches")
    card = p.card("Samsung SSD 980 PRO 1TB")
    big = card.locator(".c-stats .bign").first
    big.tap()
    pop = p.frame.locator(".numpop")
    pop.wait_for()
    assert "hours" in pop.inner_text() and pop.locator("button.copy").count() == 1
    assert big.evaluate("e => getComputedStyle(e).textDecorationLine") == "none"
    assert not p.errors, p.errors


# ── Details header: text values open the big numbers' popover ─────────
# Model, Serial, Firmware, Host and Port show no copy glyph at rest. A
# click, a tap, Enter or Space opens the same popover as a big number, with
# the full value and Copy; Escape closes it. The board's field machines
# report no firmware and a Replica has no Host or Port, so the five are
# covered by a field machine's drive and a Replica drive together.

TEXT_CARDS = {
    "field": ("board", 'article.card[data-card="01NAS00000000000000000000B|MOCK-SATA-0003"]',
              ["Model", "Serial", "Host", "Port"]),
    "replica": ("replica", "SATA HDD, reallocated sectors", ["Model", "Serial", "Firmware"]),
}


def _text_card(page, which, **kwargs):
    scenario, where, labels = TEXT_CARDS[which]
    p = page(scenario, **kwargs)
    card = p.frame.locator(where) if where.startswith("article") else p.card(where)
    _open(card)
    fields = _text_fields(card)
    assert [f[0] for f in fields] == labels, fields
    return p, card, fields


def _text_fields(card):
    """(label, value, trigger) for Model, Serial, Firmware, Host and Port,
    the value as written (a model can hold two spaces). The serial shows
    masked (v1.0); its whole value is the card key in the card's id."""
    out = []
    for row in card.locator("dl.kv.ident > div").all():
        label = row.locator("dt").inner_text()
        if label == "Serial":
            serial = card.get_attribute("data-card").split("|", 1)[1]
            assert row.locator("dd").text_content().strip() == _mask(serial)
            out.append((label, serial, row.locator(".bign.txt")))
        elif label in ("Model", "Firmware"):
            out.append((label, row.locator("dd").text_content().strip(), row.locator(".bign.txt")))
    for cp in card.locator(".conn .cp").all():
        out.append((cp.locator(".cp-k").inner_text(), cp.locator(".cp-v").text_content(), cp.locator(".bign.txt")))
    return out


def _clip(p):
    p.page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=p.base)


@pytest.mark.parametrize("which", ["field", "replica"])
@pytest.mark.parametrize("width", [1280, 390])
def test_details_text_values_open_the_popover_and_copy_the_value(page, which, width):
    p, card, fields = _text_card(page, which, width=width)
    _clip(p)
    pop = p.frame.locator(".numpop")
    for label, value, trigger in fields:
        assert value.strip(), label
        trigger.click()
        pop.wait_for()
        # The exact value, whole: letters, dots and spaces kept.
        assert pop.locator(".cp-v").text_content() == value, (label, value)
        assert pop.locator("button.copy svg use").get_attribute("href") == "#copy"
        box = pop.evaluate("e => e.getBoundingClientRect().toJSON()")
        assert box["left"] >= 0 and box["right"] <= width, (label, box)
        _assert_placed(pop, trigger, label)
        pop.locator("button.copy").click()
        assert p.wait(lambda: pop.locator(".copied").is_visible() and pop.locator(".copied").inner_text() == "copied")
        assert p.page.evaluate("navigator.clipboard.readText()") == value, label
        # A second click on the value closes it.
        trigger.click()
        assert p.wait(lambda: pop.count() == 0), label
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors


def test_a_big_number_still_copies_its_digits(page):
    p = page("replica")
    _clip(p)
    card = p.card("SATA HDD, reallocated sectors")
    _open(card)
    lba = card.locator("table.attrs").first.locator("tr", has_text="Total_LBAs_Written").locator(".bign")
    exact = lba.get_attribute("title")
    lba.click()
    pop = p.frame.locator(".numpop")
    pop.wait_for()
    assert pop.locator(".cp-v").inner_text() == exact
    pop.locator("button.copy").click()
    assert p.wait(lambda: pop.locator(".copied").is_visible())
    assert p.page.evaluate("navigator.clipboard.readText()") == re.sub(r"[^0-9]", "", exact)
    assert not p.errors, p.errors


@pytest.mark.parametrize("which", ["field", "replica"])
@pytest.mark.parametrize("touch", [False, True])
def test_no_copy_glyph_at_rest_in_details(page, which, touch):
    p, card, fields = _text_card(page, which, width=390 if touch else 1280, touch=touch)
    assert card.locator(".details button.copy").count() == 0
    assert card.locator(".details .copied").count() == 0
    assert p.frame.locator(".numpop").count() == 0
    # Each value is the popover's trigger and nothing else sits beside it.
    for label, _value, trigger in fields:
        assert trigger.evaluate("e => e.parentElement.querySelectorAll('button, svg').length") == 0, label
    assert not p.errors, p.errors


@pytest.mark.parametrize("which", ["field", "replica"])
def test_text_values_underline_only_on_hover(page, which):
    p, card, fields = _text_card(page, which)
    assert p.doc.evaluate("matchMedia('(hover: hover)').matches")
    for label, _value, trigger in fields:
        style = lambda t=trigger: t.evaluate(  # noqa: E731
            "e => { const s = getComputedStyle(e); return [s.textDecorationLine, s.textDecorationStyle, s.cursor]; }")
        p.page.mouse.move(0, 0)
        assert p.wait(lambda s=style: s()[0] == "none"), label
        # No tooltip: the value is already the whole text.
        assert trigger.get_attribute("title") is None, label
        trigger.hover()
        assert p.wait(lambda s=style: s()[0] == "underline"), label
        assert style()[1:] == ["dotted", "pointer"], (label, style())
    assert not p.errors, p.errors


@pytest.mark.parametrize("which", ["field", "replica"])
def test_a_phone_gets_no_underline_on_text_values_and_a_tap_opens_them(page, which):
    p, card, fields = _text_card(page, which, width=390, touch=True)
    assert not p.doc.evaluate("matchMedia('(hover: hover)').matches")
    pop = p.frame.locator(".numpop")
    for label, value, trigger in fields:
        trigger.tap()
        pop.wait_for()
        assert pop.locator(".cp-v").text_content() == value, label
        assert pop.locator("button.copy").count() == 1
        assert trigger.evaluate("e => getComputedStyle(e).textDecorationLine") == "none", label
        trigger.tap()
        assert p.wait(lambda: pop.count() == 0), label
    assert not p.errors, p.errors


@pytest.mark.parametrize("which", ["field", "replica"])
def test_text_values_open_and_close_from_the_keyboard(page, which):
    p, card, fields = _text_card(page, which)
    pop = p.frame.locator(".numpop")
    for label, value, trigger in fields:
        assert trigger.get_attribute("role") == "button" and trigger.get_attribute("tabindex") == "0", label
        # The serial is masked for screen readers too (v1.0): a screen
        # recording can carry the spoken label.
        assert trigger.get_attribute("aria-label") == (
            f"Serial, masked: {_mask(value)}. Show" if label == "Serial" else f"{label} {value}")
        trigger.focus()
        assert trigger.evaluate("e => e === document.activeElement"), label
        for key in ("Enter", " "):
            p.page.keyboard.press(key)
            assert p.wait(lambda: pop.count() == 1), (label, key)
            assert pop.locator(".cp-v").text_content() == value
            p.page.keyboard.press("Escape")
            assert p.wait(lambda: pop.count() == 0), (label, key)
    # Tab goes from one to the next.
    fields[0][2].focus()
    p.page.keyboard.press("Tab")
    assert fields[1][2].evaluate("e => e === document.activeElement")
    # The big numbers take Space the same way.
    big = card.locator(".c-stats .bign").first
    big.focus()
    p.page.keyboard.press(" ")
    assert p.wait(lambda: pop.count() == 1)
    p.page.keyboard.press("Escape")
    assert p.wait(lambda: pop.count() == 0)
    assert not p.errors, p.errors


def test_replica_cards_have_no_scenario_picker_and_edit_device_statistics(page):
    p = page("replica")
    assert p.frame.locator("select.scen, .scen-box").count() == 0
    card = p.card("SATA HDD, reallocated sectors")
    _open(card)
    card.locator("button.tune").click()
    field = card.locator("input.rep-in[aria-label='Raw value of Reported uncorrectable (Device Statistics)']")
    field.wait_for()
    assert card.locator("input.rep-in[aria-label='Raw value of Reallocated sectors (Device Statistics)']").count() == 1
    field.fill("5")
    card.get_by_role("button", name="Save").click()
    edited = p.card("SATA HDD, reallocated sectors, edited")
    row = edited.locator("table.devstat-t tr", has_text="Reported uncorrectable")
    assert p.wait(lambda: row.count() == 1 and row.locator("td.c-raw").inner_text() == "5")
    assert not p.errors, p.errors


# ── Round 7: attribute names wrap only at underscores; trim list ─────────


@pytest.mark.parametrize(("width", "card_px"), [(1100, 340), (390, 358)])
def test_attribute_names_never_break_inside_a_word(page, width, card_px):
    p = page(width=width)
    nvme = p.card("Samsung SSD 980 PRO 1TB")
    assert abs(nvme.evaluate("e => e.getBoundingClientRect().width") - card_px) <= 2
    _open(nvme)
    table = nvme.locator("table.attrs").first
    table.wait_for()
    names = table.locator("td.nm .lb").all_inner_texts()
    assert "available_spare_threshold" in names, names
    # Every piece between underscores sits on one line.
    split = table.locator("td.nm .lb > span > span").evaluate_all(
        "els => els.filter(e => e.getClientRects().length > 1).map(e => e.textContent)")
    assert split == [], split
    # The same with a longer name than any drive gives, and a wide value.
    split = table.evaluate("""t => {
      const row = t.querySelector('tbody tr');
      const parts = 'percentage_used_endurance_indicator_threshold_long_name'.split(/(?<=_)/);
      const lb = row.querySelector('td.nm .lb');
      lb.replaceChildren(...parts.map((w) => { const s = document.createElement('span');
        const t2 = document.createElement('span'); t2.textContent = w; s.append(t2, document.createElement('wbr'));
        return s; }));
      row.querySelector('td.c-raw').textContent = '123,456,789,012';
      return [...lb.querySelectorAll(':scope > span > span')].filter(e => e.getClientRects().length > 1).map(e => e.textContent);
    }""")
    assert split == [], split
    # A very long raw value (an NVMe 128-bit counter) wraps in its own box:
    # the table stays inside the card and the names keep their width.
    fit = table.evaluate("""t => {
      const cell = [...t.querySelectorAll('tbody tr')][1].querySelector('td.c-raw');
      const s = document.createElement('span');
      s.className = 'long';
      s.textContent = '1449400005035951791936293027446784';
      cell.replaceChildren(s);
      const name = t.querySelector('tbody tr td.nm');
      return [t.getBoundingClientRect().width <= t.parentElement.getBoundingClientRect().width + 1,
              name.getBoundingClientRect().width];
    }""")
    assert fit[0] and fit[1] > 150, fit
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors


def test_long_raw_values_get_their_own_box():
    html = (ROOT / "custom_components" / "smart_sniffer" / "panel" / "index.html").read_text()
    assert ':class="{ long: String(a.disp).length > 20 }"' in html


@pytest.mark.parametrize("width", [1270, 1100, 390])
def test_short_raw_values_stay_on_one_line(page, width):
    """A raw value of 20 characters or fewer never wraps, also in a narrow
    card (three columns or a phone); the table stays inside the card."""
    p = page(width=width)
    card = p.card("Samsung SSD 870 EVO 500GB")
    _open(card)
    table = card.locator("table.attrs").first
    table.wait_for()
    got = table.evaluate("""t => {
      const rows = [...t.querySelectorAll('tbody tr')];
      return ['38 (0 18 0 0 0)', '38 (Min/Max 19/48) C'].map((text, i) => {
        const span = rows[i].querySelector('td.c-raw span');
        span.textContent = text;
        const names = [...t.querySelectorAll('td.nm .lb > span > span')]
          .filter(e => e.getClientRects().length > 1).length;
        return [span.getClientRects().length, names,
                t.getBoundingClientRect().width <= t.parentElement.getBoundingClientRect().width + 1];
      });
    }""")
    assert got == [[1, 0, True], [1, 0, True]], got
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    p.shot(f"short-raw-{width}")
    assert not p.errors, p.errors


def test_name_parts_split_after_each_underscore(page):
    p = page()
    p.card("Samsung SSD 980 PRO 1TB")
    got = p.doc.evaluate("""() => {
      const x = Alpine.$data(document.querySelector('main.page'));
      return [x.nameParts('available_spare_threshold'), x.nameParts('Power cycles'), x.nameParts(null)];
    }""")
    assert got == [["available_", "spare_", "threshold"], ["Power cycles"], [""]], got
    assert not p.errors, p.errors


def test_device_statistics_trim_is_a_fixed_page_offset_list():
    js = (ROOT / "custom_components" / "smart_sniffer" / "panel" / "cc.js").read_text()
    m = re.search(r"const DEVSTAT_IN_STATS = new Set\(\[([^\]]*)\]\)", js)
    assert m, "DEVSTAT_IN_STATS not found"
    keys = re.findall(r"'(\d+:\d+)'", m.group(1))
    assert sorted(keys) == sorted(["5:8", "1:16", "1:24", "1:40", "7:8"]), keys


# ── v0.9.1 ──────────────────────────────────────────────────────────────────


def test_details_open_on_a_page_that_just_fits(browser_, backend):
    """Test box, 2026-10-23: on a page short enough to need no scrollbar,
    opening a card's Details froze the tab. The taller page brought a
    scrollbar, the cards narrowed, the row aligner measured again with the
    card closed (no scrollbar, wider), opened it (scrollbar, narrower), and
    went round without end. Every card's Details open and close here, in a
    Chromium with real scrollbars that take width (headless Chromium hides
    them by default, which hid the freeze)."""
    kwargs = {"ignore_default_args": ["--hide-scrollbars"]}
    if os.environ.get("PW_CHROMIUM"):
        kwargs["executable_path"] = os.environ["PW_CHROMIUM"]
    browser = browser_.browser_type.launch(**kwargs)
    p = Page(browser, backend, height=1600)
    try:
        p.frame.locator("article.card").first.wait_for()
        time.sleep(1)
        assert p.doc.evaluate("document.documentElement.scrollHeight") <= 1600
        cards = p.frame.locator("article.card")
        for i in range(cards.count()):
            chev = cards.nth(i).locator("button.chev")
            if not chev.count():
                continue
            chev.click(timeout=4000)
            # A frozen page answers nothing; this times out there.
            assert p.doc.evaluate("() => new Promise((r) => setTimeout(() => r(true), 200))")
            chev.click(timeout=4000)
        assert not p.errors, p.errors
    finally:
        p.close()
        browser.close()


def test_the_menu_bar_makes_room_for_a_top_inset(page):
    """iPhone app, 2026-10-22: the notch's inset was taken out of the bar's
    56 px, so the menu button and the title were cut off. The bar now grows
    by the inset."""
    p = page(width=390)
    p.frame.locator("article.card").first.wait_for()
    p.page.evaluate("document.querySelector('smart-sniffer-panel').style.setProperty("
                    "'--safe-area-inset-top', '47px')")
    bar = p.page.locator("smart-sniffer-panel .bar")
    box = bar.bounding_box()
    assert round(box["height"]) == 56 + 47
    for part in ("button.menu", ".title"):
        r = bar.locator(part).bounding_box()
        assert r["y"] >= box["y"] + 47 - 1
        assert r["y"] + r["height"] <= box["y"] + box["height"] + 1
    frame = p.page.locator("smart-sniffer-panel iframe").bounding_box()
    assert frame["y"] >= box["y"] + box["height"] - 1


# ── v1.0: impossible NVMe values (#12) ────────────────────────────────────
# The HP laptop's NVMe drive as its agent sent it (fixtures/v100): its
# media_errors is the 16-byte "_le" pattern at or above 2^64. The card is
# healthy, and Details list the health log without smartctl's "_s" and "_le"
# helper fields, the counter reading "not readable", never as a number.

HP_MODEL = "SAMSUNG MZVLQ512HBLU-00BH1"


def _hp_page(page, width=1280):
    p = page(width=width)
    _post(p.base, "/fake/control", {"action": "drive", "entry_id": "01NAS00000000000000000000B",
                                    "fixture": "v100/hp_laptop_nvme_drive.json"})
    return p


@pytest.mark.parametrize("width", [1280, 390])
def test_nvme_details_hide_the_helper_fields_and_say_not_readable(page, width):
    p = _hp_page(page, width)
    card = p.card(HP_MODEL)
    card.locator(".h-ok").wait_for()
    _open(card)
    table = card.locator("table.attrs.nvme")
    table.wait_for()
    names = table.locator("td.nm .lb").all_text_contents()
    assert "media_errors" in names and "num_err_log_entries" in names, names
    assert not [n for n in names if n.endswith("_s") or n.endswith("_le")], names
    row = table.locator("tr", has=p.frame.locator("td.nm[title='media_errors']"))
    assert row.locator("td.c-raw").inner_text().strip() == "not readable"
    assert "crit" not in (row.get_attribute("class") or "")
    text = table.inner_text()
    for digits in ("1449400005035951791936293027446784", "1.449", "e+33", "e33"):
        assert digits not in text, digits
    # The counters beside it read as before.
    hours = table.locator("tr", has=p.frame.locator("td.nm[title='power_on_hours']"))
    assert hours.locator("td.c-raw").inner_text().strip() == "450 d"
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors


def test_the_laptop_drive_reads_healthy_on_its_card(page):
    p = _hp_page(page)
    card = p.card(HP_MODEL)
    card.locator(".h-ok").wait_for()
    assert card.locator(".h-att, .h-maybe").count() == 0
    assert "1449400005035951791936293027446784" not in card.inner_text()
    assert not p.errors, p.errors


# ── v1.0: serial numbers masked on the cards ──────────────────────────────
# People share screenshots and videos of the Control Center. A card shows a
# serial masked to its last 4 characters (a mask, not a blur); a click or
# tap opens the popover with the whole value and Copy. No hover reveal.


def _mask(value):
    """As the App's page masks: 8 dots and the last 4, all dots at 4 or fewer."""
    if len(value) <= 4:
        return "\u2022" * len(value)
    return "\u2022" * 8 + value[-4:]


def _page_mask(p, value):
    return p.doc.evaluate("v => Alpine.$data(document.querySelector('main.page')).maskId(v)", value)


@pytest.mark.parametrize(("value", "shown"), [
    ("S12R00000000042A", "\u2022" * 8 + "042A"),
    ("S12R0000042A", "\u2022" * 8 + "042A"),
    ("12345", "\u2022" * 8 + "2345"),
    ("FIXTURE-HP-NVME-0001", "\u2022" * 8 + "0001"),
    ("ABCD", "\u2022" * 4),
    ("ABC", "\u2022" * 3),
    ("", ""),
])
def test_the_mask_function(page, value, shown):
    p = page()
    assert _page_mask(p, value) == shown == _mask(value)


@pytest.mark.parametrize("touch", [False, True])
def test_the_card_shows_the_serial_masked_and_the_popover_the_whole(page, touch):
    p = page(width=390 if touch else 1280, touch=touch)
    _post(p.base, "/fake/control", {"action": "drive", "entry_id": "01NAS00000000000000000000B",
                                    "fixture": "v100/hp_laptop_nvme_drive.json"})
    _clip(p)
    card = p.card(HP_MODEL)
    _open(card)
    row = card.locator("dl.kv.ident > div", has=p.frame.locator("dt", has_text="Serial"))
    trigger = row.locator(".bign.txt")
    assert trigger.inner_text() == "\u2022" * 8 + "0001"
    assert "FIXTURE" not in card.inner_text() and "FIXTURE" not in (trigger.get_attribute("aria-label") or "")
    # No hover reveal.
    if not touch:
        trigger.hover()
        assert trigger.inner_text() == "\u2022" * 8 + "0001"
        assert p.frame.locator(".numpop").count() == 0
    # A click or tap: the whole value, and Copy copies the whole value.
    if touch:
        trigger.tap()
    else:
        trigger.click()
    pop = p.frame.locator(".numpop")
    pop.wait_for()
    assert pop.locator(".cp-v").text_content() == "FIXTURE-HP-NVME-0001"
    pop.locator("button.copy").click()
    assert p.wait(lambda: pop.locator(".copied").is_visible())
    assert p.page.evaluate("navigator.clipboard.readText()") == "FIXTURE-HP-NVME-0001"
    # Closed again, the card still shows the mask.
    trigger.click()
    assert p.wait(lambda: pop.count() == 0)
    assert trigger.inner_text() == "\u2022" * 8 + "0001"
    assert not p.errors, p.errors


def test_no_serial_shows_whole_on_any_card(page):
    p = page()
    p.frame.locator("article.card").first.wait_for()
    cards = p.frame.locator("article.card")
    for i in range(cards.count()):
        card = cards.nth(i)
        if card.locator("button.chev").count():
            _open(card)
    text = p.frame.locator("main.page").first.inner_text()
    serials = re.findall(r'\|([A-Z0-9-]{6,})"', p.frame.locator("main.page").first.inner_html())
    assert len(serials) >= 5, serials
    for serial in serials:
        assert serial not in text, serial
        assert serial[-4:] in text, serial
    assert not p.errors, p.errors


# --- Leaving and coming back (v1.0, C3) ---------------------------------------------
#
# Home Assistant takes the panel element out of its page when another sidebar
# page opens, and after the window has been hidden a while, then puts the same
# element back. Out: the page's clock and timers stop and its subscription is
# closed. Back: the page loads again with one subscription. Hidden in place:
# the clock stops, the subscription stays.

_FRAME_DATA = "() => { const w = window.panelEl.shadowRoot.querySelector('iframe').contentWindow;" \
              " return w.Alpine.$data(w.document.querySelector('main.page')); }"


def _count_ticks(p):
    """Counts the page's clock ticks in the shell (a counter that outlives
    the frame's document), and keeps the page's data object."""
    p.page.evaluate(f"""() => {{
      const x = ({_FRAME_DATA})();
      window.ticks = 0;
      window.oldData = x;
      x.tick = () => {{ window.ticks += 1; }};
    }}""")


def _subs(p):
    return _state(p.base)["subs"]


def test_leaving_stops_the_clock_and_the_subscription(page):
    p = page()
    assert p.wait(lambda: _subs(p) == 1)
    _count_ticks(p)
    assert p.wait(lambda: p.page.evaluate("window.ticks") >= 2, timeout=5)

    # Out of the page, as Home Assistant does on another sidebar page.
    p.page.evaluate("() => { window.panelParent = window.panelEl.parentNode; window.panelEl.remove(); }")
    assert p.wait(lambda: _subs(p) == 0), "the subscription was left open"
    assert p.page.evaluate("window.oldData.stopped") is True
    assert p.page.evaluate("window.oldData.tickTimer") is None
    assert p.page.evaluate("window.panelEl._subs.size") == 0
    before = p.page.evaluate("window.ticks")
    p.page.wait_for_timeout(2500)
    assert p.page.evaluate("window.ticks") == before, "the clock kept ticking after the panel left"

    # Back: the page loads again, subscribes once, and its clock runs.
    p.page.evaluate("() => window.panelParent.appendChild(window.panelEl)")
    p.frame.locator("main.page").first.wait_for()
    assert p.wait(lambda: p.page.evaluate(f"() => {{ try {{ return ({_FRAME_DATA})().loaded; }}"
                                          " catch (e) { return false; } }"), timeout=10)
    assert p.wait(lambda: _subs(p) == 1)
    p.page.wait_for_timeout(500)
    assert _subs(p) == 1
    assert p.page.evaluate(f"() => ({_FRAME_DATA})().stopped") is False
    assert p.page.evaluate(f"() => ({_FRAME_DATA})().tickTimer") is not None
    p.card("STUDIO-MAC")
    assert p.errors == []


def test_leaving_twice_leaves_no_subscription_behind(page):
    p = page()
    assert p.wait(lambda: _subs(p) == 1)
    for _ in range(3):
        p.page.evaluate("() => { window.panelParent = window.panelEl.parentNode; window.panelEl.remove(); }")
        assert p.wait(lambda: _subs(p) == 0)
        p.page.evaluate("() => window.panelParent.appendChild(window.panelEl)")
        p.frame.locator("main.page").first.wait_for()
        assert p.wait(lambda: _subs(p) == 1)
    p.page.wait_for_timeout(500)
    assert _subs(p) == 1
    assert p.errors == []


def test_a_hidden_page_stops_its_clock_and_keeps_its_subscription(page):
    p = page()
    assert p.wait(lambda: _subs(p) == 1)
    _count_ticks(p)
    assert p.wait(lambda: p.page.evaluate("window.ticks") >= 1, timeout=5)

    def visibility(hidden):
        p.doc.evaluate(f"""() => {{
          Object.defineProperty(document, 'hidden', {{ configurable: true, get: () => {str(hidden).lower()} }});
          document.dispatchEvent(new Event('visibilitychange'));
        }}""")

    visibility(True)
    assert p.page.evaluate("window.oldData.tickTimer") is None
    before = p.page.evaluate("window.ticks")
    p.page.wait_for_timeout(2500)
    assert p.page.evaluate("window.ticks") == before
    assert _subs(p) == 1 and p.page.evaluate("window.oldData.stopped") is False

    visibility(False)
    assert p.page.evaluate("window.oldData.tickTimer") is not None
    assert p.wait(lambda: p.page.evaluate("window.ticks") >= before + 2, timeout=5)
    assert p.errors == []


def test_stop_and_start_in_place(page):
    """pagehide then pageshow from the back-forward cache: the same page
    stops and starts again, with one subscription and fresh data."""
    p = page()
    assert p.wait(lambda: _subs(p) == 1)
    p.doc.evaluate("() => window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }))")
    assert p.wait(lambda: _subs(p) == 0)
    p.doc.evaluate("() => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
    assert p.wait(lambda: _subs(p) == 1)
    x = f"({_FRAME_DATA})()"
    assert p.page.evaluate(f"() => {x}.stopped") is False
    assert p.page.evaluate(f"() => {x}.tickTimer") is not None
    # An ordinary pageshow (the first load) does not subscribe twice.
    p.doc.evaluate("() => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: false }))")
    p.page.wait_for_timeout(500)
    assert _subs(p) == 1
    assert p.errors == []


# ── The popover's size and place (v1.0) ───────────────────────────────
# Its right edge on the value's right edge, growing to the left, as wide as
# the value on one line; pulled in where it would pass either edge of the
# window (8 px margin). Only a value wider than the window wraps.

LONG_ID = "nvme-SAMSUNG_MZVLQ512HBLU-00BH1_S4ZNNX0R123456_1"


def _lines(pop):
    """The value's line count: the distinct tops of its text's line boxes."""
    return pop.locator(".cp-v").evaluate(
        "e => { const r = document.createRange(); r.selectNodeContents(e);"
        " return new Set([...r.getClientRects()].map(x => Math.round(x.top))).size; }")


def _assert_placed(pop, trigger, label=""):
    vw = pop.evaluate("() => document.documentElement.clientWidth")
    box = pop.evaluate("e => e.getBoundingClientRect().toJSON()")
    right = trigger.evaluate("e => e.getBoundingClientRect().right")
    assert box["left"] >= 8 - 0.5 and box["right"] <= vw - 8 + 0.5, (label, vw, box)
    if right - box["width"] >= 8 and right <= vw - 8:
        assert abs(box["right"] - right) <= 1, (label, right, box)
    elif right > vw - 8:
        assert abs(box["right"] - (vw - 8)) <= 1, (label, vw, box)
    else:
        assert abs(box["left"] - 8) <= 1, (label, box)
    return box


def _open_value(p, trigger, value):
    """Opens the popover on a trigger for any value, as its click does."""
    trigger.evaluate("(e, v) => Alpine.$data(e).showExact({ currentTarget: e }, v, v)", value)
    pop = p.frame.locator(".numpop")
    pop.wait_for()
    assert p.wait(lambda: pop.evaluate("e => getComputedStyle(e).visibility") == "visible")
    return pop


@pytest.mark.parametrize("width", [1280, 390])
def test_the_popover_holds_a_20_character_serial_on_one_line(page, width):
    p = page(width=width, touch=width == 390)
    _post(p.base, "/fake/control", {"action": "drive", "entry_id": "01NAS00000000000000000000B",
                                    "fixture": "v100/hp_laptop_nvme_drive.json"})
    _clip(p)
    card = p.card(HP_MODEL)
    _open(card)
    row = card.locator("dl.kv.ident > div", has=p.frame.locator("dt", has_text="Serial"))
    trigger = row.locator(".bign.txt")
    trigger.click()
    pop = p.frame.locator(".numpop")
    pop.wait_for()
    assert p.wait(lambda: pop.evaluate("e => getComputedStyle(e).visibility") == "visible")
    assert pop.locator(".cp-v").text_content() == "FIXTURE-HP-NVME-0001"
    assert len("FIXTURE-HP-NVME-0001") == 20
    assert _lines(pop) == 1
    _assert_placed(pop, trigger, "serial")
    p.shot(f"v100-popover-serial-{width}")
    pop.locator("button.copy").click()
    assert p.wait(lambda: pop.locator(".copied").is_visible())
    assert p.page.evaluate("navigator.clipboard.readText()") == "FIXTURE-HP-NVME-0001"
    # "copied" beside it: still inside the window.
    box = pop.evaluate("e => e.getBoundingClientRect().toJSON()")
    assert box["left"] >= 7.5 and box["right"] <= p.doc.evaluate("document.documentElement.clientWidth") - 7.5
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_the_popover_holds_a_long_drive_id_on_one_line_where_it_fits(page, width):
    p, card, fields = _text_card(page, "field", width=width)
    _clip(p)
    trigger = dict((f[0], f[2]) for f in fields)["Model"]
    pop = _open_value(p, trigger, LONG_ID)
    box = _assert_placed(pop, trigger, "long id")
    vw = p.doc.evaluate("document.documentElement.clientWidth")
    natural = pop.locator(".cp-v").evaluate(
        "e => { const r = document.createRange(); r.selectNodeContents(e); return r.getBoundingClientRect().width; }")
    p.shot(f"v100-popover-long-id-{width}")
    if width == 1280:
        assert _lines(pop) == 1, box
    elif box["width"] >= vw - 16 - 1:
        # Wider than the phone: the widest that fits, wrapped.
        assert _lines(pop) > 1 and natural <= box["width"]
    pop.locator("button.copy").click()
    assert p.wait(lambda: pop.locator(".copied").is_visible())
    assert p.page.evaluate("navigator.clipboard.readText()") == LONG_ID
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_a_value_wider_than_the_window_wraps_inside_it(page, width):
    p, card, fields = _text_card(page, "field", width=width)
    value = "X" * 400
    for label, _value, trigger in fields:
        trigger.focus()
        pop = _open_value(p, trigger, value)
        box = _assert_placed(pop, trigger, label)
        vw = p.doc.evaluate("document.documentElement.clientWidth")
        assert abs(box["left"] - 8) <= 1 and abs(box["right"] - (vw - 8)) <= 1, (label, box)
        assert _lines(pop) > 1
        assert pop.locator(".cp-v").text_content() == value
        p.page.keyboard.press("Escape")
        assert p.wait(lambda: pop.count() == 0)
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors


# ── + > Network: one machine on two networks (v1.1) ────────────────────────


def _multihome(page, width):
    p = page("multihome", width=width)
    p.frame.locator("button.card.ghost").click()
    area = p.frame.locator("section.area-net")
    assert p.wait(lambda: area.get_by_role("button", name="Rescan").count() == 1
                  and p.frame.locator(".pick-row", has_text="old-pi-2").count() == 1)
    return p, area


def _rows(p, text):
    name = re.compile(rf"^{re.escape(text)}(, already added)?$")
    return p.frame.locator(".pick-row").filter(has=p.frame.locator(".h > span", has_text=name))


@pytest.mark.parametrize("width", [1280, 390])
def test_one_machine_on_two_networks_is_one_row(page, width):
    """mbair's discovery waits on 10.0.0.97 (wired); the scan of the Wi-Fi
    block finds it again on 10.0.10.184 with the same agent_id and host
    name: one row, both addresses, ticked once. Home Assistant cannot reach
    the wired subnet (a segmented network): the address it reached comes
    first and the other is marked not reachable."""
    p, area = _multihome(page, width)
    mac = _rows(p, "mbair")
    assert mac.count() == 1
    assert p.wait(lambda: mac.locator(".nr").count() == 1)
    assert re.sub(r"\s+", " ", mac.locator(".a").inner_text()).strip() == (
        "10.0.10.184:9099, 10.0.0.97:9099 not reachable")
    assert mac.locator(".ad.down").inner_text().startswith("10.0.0.97:9099")
    assert mac.locator("input.tick").is_checked()
    # nas-01: its entry stored the id; seen and scanned on two addresses.
    nas = _rows(p, "nas-01")
    assert nas.count() == 1 and "nas-01, already added" in nas.inner_text()
    assert nas.locator("input.tick").is_disabled()
    assert set(nas.locator(".a").inner_text().split(", ")) == {"10.0.10.20:9099", "10.0.10.21:9099"}
    # The same id under two host names: two machines, each marked.
    for name in ("clone-a", "clone-b"):
        row = _rows(p, name)
        assert row.count() == 1 and row.locator(".sid").inner_text() == "same id"
        assert row.locator("input.tick").is_checked()
    # No agent_id (agents before 0.8): one row per address, as before.
    for name in ("old-pi", "old-pi-2", "office-nuc"):
        assert _rows(p, name).count() == 1 and _rows(p, name).locator(".sid").count() == 0
    assert p.frame.locator(".sid").count() == 2
    # The scan's count is of machines: nas-01 answered on two addresses.
    assert re.sub(r"\s+", " ", area.locator(".scan-prog").inner_text()).endswith("6 new, 1 already added")
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    p.shot(f"v110-network-grouped-{width}")
    assert not p.errors, p.errors


def _only_mbair(p):
    for row in p.frame.locator(".pick-row").all():
        tick = row.locator("input.tick")
        if tick.is_enabled() and tick.is_checked() and "mbair" not in row.inner_text():
            tick.uncheck()


def _mbair_entries(p):
    return [d for d in _state(p.base)["entries"].values() if d.get("agent_hostname") == "mbair"]


def test_a_grouped_machine_is_added_once_at_the_address_ha_reaches(page):
    """The owner's MacBook Air on VM999: the discovery waits at the wired
    address HA cannot reach. Add goes to the Wi-Fi address that answered,
    every address in order, with the discovery's flow so its card goes."""
    p, area = _multihome(page, 1280)
    mac = _rows(p, "mbair")
    assert p.wait(lambda: mac.locator(".nr").count() == 1)
    _only_mbair(p)
    p.frame.get_by_role("button", name="Add 1").click()
    assert p.wait(lambda: len(_state(p.base)["add_calls"]) == 1)
    sent = _state(p.base)["add_calls"][0]
    assert [(r["address"], r["port"], r["flow_id"], r["addresses"], r["hostname"]) for r in sent] == [
        ("10.0.10.184", 9099, "flow-mbair", ["10.0.10.184", "10.0.0.97"], "mbair")]
    assert p.wait(lambda: p.frame.locator(".ghost-open").count() == 0)
    made = _mbair_entries(p)
    assert len(made) == 1 and made[0]["host"] == "10.0.10.184"
    assert not p.errors, p.errors


def test_add_before_the_check_answers_still_uses_the_address_ha_reaches(page):
    """Ticked and added at once, before the wired address was checked: the
    integration tries the addresses in order and adds the one that works."""
    p, area = _multihome(page, 1280)
    _only_mbair(p)
    p.frame.get_by_role("button", name="Add 1").click()
    assert p.wait(lambda: len(_mbair_entries(p)) == 1)
    assert _mbair_entries(p)[0]["host"] == "10.0.10.184"
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_a_grouped_machine_ha_cannot_reach_says_so_on_its_row(page, width):
    """Neither address answers Home Assistant: nothing is made, and the row
    says why, in words, with the addresses tried. The card stays open."""
    p, area = _multihome(page, width)
    _post(p.base, "/fake/control", {"action": "reach", "unreachable": ["10.0.0.97", "10.0.10.184"]})
    _only_mbair(p)
    p.frame.get_by_role("button", name="Add 1").click()
    mac = _rows(p, "mbair")
    assert p.wait(lambda: mac.locator(".m").count() == 1)
    text = mac.locator(".m").inner_text()
    assert text.startswith("Could not reach mbair at ") and text.endswith(" from Home Assistant."), text
    assert "10.0.0.97:9099" in text and "10.0.10.184:9099" in text
    assert "1 machine was not added" in p.frame.locator(".add-err").inner_text()
    assert _mbair_entries(p) == []
    assert mac.locator("input.tick").is_checked()  # ticked still, to try again
    assert mac.locator(".nr").count() == 2  # both now marked
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    p.shot(f"v110-network-unreachable-{width}")
    assert not p.errors, p.errors


def test_a_grouped_machine_whose_reachable_address_wants_a_password(page):
    """The Wi-Fi address answers but wants a password: added there with the
    lock (the password is asked for on its card), never at the wired one."""
    p, area = _multihome(page, 1280)
    _post(p.base, "/fake/control", {"action": "reach", "unreachable": ["10.0.0.97"],
                                    "locked": ["10.0.10.184"]})
    _only_mbair(p)
    p.frame.get_by_role("button", name="Add 1").click()
    assert p.wait(lambda: len(_mbair_entries(p)) == 1)
    assert _mbair_entries(p)[0]["host"] == "10.0.10.184"
    assert not p.errors, p.errors


def test_a_tick_taken_off_a_grouped_row_stays_off_over_a_rescan(page):
    """The row's id is the machine's, not an address: a rescan that finds
    the second address again neither ticks it again nor adds a row."""
    p, area = _multihome(page, 1280)
    mac = _rows(p, "mbair")
    mac.locator("input.tick").uncheck()
    area.get_by_role("button", name="Rescan").click()
    assert p.wait(lambda: area.get_by_role("button", name="Rescan").count() == 1
                  and "already added" in area.locator(".scan-prog").inner_text())
    p.page.wait_for_timeout(300)
    assert _rows(p, "mbair").count() == 1
    assert not _rows(p, "mbair").locator("input.tick").is_checked()
    assert not p.errors, p.errors


def test_group_rows_rules(page):
    """cc.js groupRows directly: the address Add uses, the joined fields,
    and what never joins."""
    p = page()
    out = p.doc.evaluate("""() => {
      const r = (id, address, source, extra) => Object.assign(
        { id: `${address}:9099`, address, port: 9099, hostname: 'm1', version: null, drives: null,
          auth: 'none', added: false, flow_id: null, source, agent_id: id }, extra || {});
      const pick = (rows) => groupRows(rows).map((x) => [x.id, x.address, (x.addresses || [x.address]).join(' '),
        x.added, x.auth, x.drives, x.flow_id, !!x.sameId]);
      return {
        seenFirst: pick([r('a-00000001', '10.0.10.5', 'scan', { drives: 2 }), r('a-00000001', '10.0.0.5', 'seen')]),
        manualLast: pick([r('a-00000001', '10.0.9.9', 'manual'), r('a-00000001', '10.0.10.5', 'scan')]),
        addedLeads: pick([r('a-00000001', '10.0.0.5', 'seen'), r('a-00000001', '10.0.10.5', 'scan', { added: true })]),
        lockAny: pick([r('a-00000001', '10.0.0.5', 'seen'), r('a-00000001', '10.0.10.5', 'scan', { auth: 'password' })]),
        caseAndPort: pick([r('A-00000001', '10.0.0.5', 'seen', { hostname: 'M1' }), r('a-00000001', '10.0.10.5', 'scan'),
                           r('a-00000001', '10.0.10.6', 'scan', { port: 9100, id: '10.0.10.6:9100' })]),
        noId: pick([r('', '10.0.0.5', 'seen'), r('', '10.0.10.5', 'scan')]),
        // Reached first: a scan answer beats a discovery HA did not reach.
        flowDown: groupRows([r('a-00000001', '10.0.0.5', 'discovered', { flow_id: 'f1' }),
                             r('a-00000001', '10.0.10.5', 'scan')], { '10.0.0.5:9099': false })
          .map((x) => [x.address, x.addresses.join(' '), x.flow_id, x.unreachable.join(' '), x.unverified.length]),
        flowUp: groupRows([r('a-00000001', '10.0.0.5', 'discovered', { flow_id: 'f1' }),
                           r('a-00000001', '10.0.10.5', 'scan')], { '10.0.0.5:9099': true })
          .map((x) => [x.address, x.unreachable.length]),
        unknown: groupRows([r('a-00000001', '10.0.0.5', 'seen'), r('a-00000001', '10.0.10.5', 'scan')], {})
          .map((x) => [x.address, x.unverified.join(' ')]),
        msg: addMessage({ hostname: 'm1' }, { result: 'cannot_connect', address: '10.0.0.5', port: 9099,
          tried: [{ address: '10.0.0.5', reason: 'not_answering' }, { address: '10.0.10.5', reason: 'not_answering' }] }),
        msgOne: addMessage({ hostname: 'm1' }, { result: 'cannot_connect', address: '10.0.0.5', port: 9099 }),
      };
    }""")
    key = "agent:a-00000001|m1|9099"
    # v1.1: an address only advertised (mDNS) no longer leads one the scan reached.
    assert out["seenFirst"] == [[key, "10.0.10.5", "10.0.10.5 10.0.0.5", False, "none", 2, None, False]]
    assert out["manualLast"] == [[key, "10.0.10.5", "10.0.10.5 10.0.9.9", False, "none", None, None, False]]
    assert out["addedLeads"] == [[key, "10.0.10.5", "10.0.10.5 10.0.0.5", True, "none", None, None, False]]
    assert out["lockAny"][0][4] == "password"
    # Case does not matter; another port is another agent (and the same id: marked).
    assert [x[0] for x in out["caseAndPort"]] == [key, "agent:a-00000001|m1|9100"]
    assert all(x[7] for x in out["caseAndPort"])
    assert [x[0] for x in out["noId"]] == ["10.0.0.5:9099", "10.0.10.5:9099"]
    assert out["flowDown"] == [["10.0.10.5", "10.0.10.5 10.0.0.5", "f1", "10.0.0.5", 0]]
    # The discovery's address answered: it leads again, so its flow is used.
    assert out["flowUp"] == [["10.0.0.5", 0]]
    assert out["unknown"] == [["10.0.10.5", "10.0.0.5"]]
    assert out["msg"] == "Could not reach m1 at 10.0.0.5:9099 or 10.0.10.5:9099 from Home Assistant."
    assert out["msgOne"] == "Could not reach m1 at 10.0.0.5:9099 from Home Assistant."


def test_plus_opened_before_the_first_load_lists_the_replicas(browser_, backend):
    """The + card opened while the page's first load is still on its way
    showed an empty Replica list until it was opened again (v1.1)."""
    _post(backend, "/fake/reset", {"scenario": "replica"})
    _post(backend, "/fake/control", {"action": "hold_cards"})
    page = browser_.new_page(viewport={"width": 1280, "height": 900})
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(backend + "/")
        frame = page.frame_locator("smart-sniffer-panel iframe")
        frame.locator("button.card.ghost").click()
        frame.locator(".ghost-open").wait_for()
        assert frame.locator("section.area-replica").count() == 0  # not known yet
        _post(backend, "/fake/control", {"action": "release_cards"})
        area = frame.locator("section.area-replica")
        area.wait_for()
        area.locator("label", has_text="SATA HDD, healthy").first.wait_for(timeout=8000)
        assert frame.locator(".ghost-open").count() == 1  # never reopened
        assert not errors, errors
    finally:
        page.close()


# ── v1.2: a machine that stopped answering ──────────────────────────────

NAS_ID = "01NAS00000000000000000000B"
MAC_ID = "01MAC00000000000000000000C"
HAOS_ID = "01HAOS0000000000000000000A"
PI_ID = "01PI000000000000000000000D"


def _age(p, entry_id, seconds, **extra):
    _post(p.base, "/fake/control", {"action": "age", "entry_id": entry_id, "seconds": seconds, **extra})


def _cards_of(p, pill):
    return p.frame.locator("article.card", has=p.frame.locator(".pill", has_text=pill))


@pytest.mark.parametrize("width", [1280, 390])
def test_stage_two_on_every_card_of_the_machine(page, width):
    """A day without an answer: every card of the machine (drives, the pool,
    the filesystem) fades its readings, says "not answering" in amber with
    the icon, and a health box says what it last knew, as of when."""
    p = page(width=width)
    p.card("NAS-01").wait_for()
    _age(p, NAS_ID, 2 * 86400 + 600)
    cards = _cards_of(p, "NAS-01")
    assert p.wait(lambda: cards.count() > 0 and cards.count() == p.frame.locator(
        "article.card.stale-2", has=p.frame.locator(".pill", has_text="NAS-01")).count())
    kinds = set()
    for i in range(cards.count()):
        card = cards.nth(i)
        seen = card.locator(".seen")
        assert "late" in (seen.get_attribute("class") or "")
        assert seen.locator("svg.late-g").count() == 1
        # The "as of" line says since when; the footer says why (v1.3.1).
        assert seen.inner_text().strip() == "Not answering"
        box = card.locator(".hbox")
        if box.count():
            assert "known" in box.get_attribute("class")
            assert box.locator(".h-known").inner_text().startswith("Last known: ")
            assert re.match(r"as of \w{3} \d{1,2} \w{3}, \d{2}:\d{2}$", box.locator(".h-asof").inner_text())
            kinds.add("box")
        else:
            kinds.add("filesystem")
        opacity = card.evaluate("""(c) => { const e = c.querySelector('.c-stats, .c-vitals, .space');
                                            return e ? getComputedStyle(e).opacity : null; }""")
        assert opacity in (None, "0.6"), opacity
    assert kinds == {"box", "filesystem"}
    texts = [t.strip() for t in cards.locator(".h-known").all_inner_texts()]
    assert "Last known: Attention" in texts
    # The other machines are not touched.
    haos = _cards_of(p, "HAOS")
    assert haos.count() and p.frame.locator("article.card.stale-2", has=p.frame.locator(
        ".pill", has_text="HAOS")).count() == 0
    assert not p.errors, p.errors
    p.shot(f"stale-2-{width}")


def test_one_missed_poll_says_not_answering_and_stage_one_comes_by_the_clock(page):
    """1.1's words after one miss stay; amber and the icon wait for about
    three polls. The page moves on by its own clock, with no push, and on
    the server's clock: this browser's runs two hours ahead."""
    p = page(clock_ahead_ms=2 * 3600 * 1000)
    p.card("NAS-01").wait_for()
    # A 10 s poll: stage 1 at three minutes. Last answer 174 s ago.
    _age(p, NAS_ID, 174, scan_interval=10)
    nas = p.card("NAS-01").locator(".seen")
    assert p.wait(lambda: "not answering" in nas.inner_text().lower())
    assert "late" not in (nas.get_attribute("class") or "")
    assert "min: " in nas.inner_text() and "h: " not in nas.inner_text()
    # No push from here on: the clock alone moves it.
    assert p.wait(lambda: "late" in (nas.get_attribute("class") or ""), timeout=15)
    assert nas.locator("svg.late-g").count() == 1
    assert p.frame.locator("article.card.stale-2").count() == 0
    # studio-mac (3 h, a 60 s poll) is at stage 1 already, not 2.
    mac = p.card("STUDIO-MAC").locator(".seen")
    assert "late" in mac.get_attribute("class")
    assert not p.errors, p.errors


def test_a_long_poll_interval_waits_up_to_an_hour(page):
    p = page()
    p.card("NAS-01").wait_for()
    # Every two hours: stage 1 is capped at one hour.
    _age(p, NAS_ID, 40 * 60, scan_interval=7200)
    nas = p.card("NAS-01").locator(".seen")
    assert p.wait(lambda: "40 min: Not answering" in nas.inner_text())
    assert "late" not in (nas.get_attribute("class") or "")
    _age(p, NAS_ID, 61 * 60)
    assert p.wait(lambda: "late" in (nas.get_attribute("class") or ""))


# ── v1.2: All devices and By machine ────────────────────────────────────


def _sections(p):
    return p.frame.locator("section.hg")


def _names(p):
    return [t.strip() for t in p.frame.locator("section.hg .hh-name").all_inner_texts()]


def _section(p, name):
    return p.frame.locator("section.hg", has=p.frame.locator(".hh-name", has_text=re.compile(f"^{name}$")))


def _pressed(p):
    return p.frame.locator(".seg button[aria-pressed='true']").get_attribute("aria-label")


def _stored(p):
    return p.doc.evaluate("""() => { try { return [localStorage.getItem('smart_sniffer.v1.layout'),
        localStorage.getItem('smart_sniffer.v1.folded')]; } catch (e) { return 'refused'; } }""")


def _reload(p):
    p.page.reload()
    p.frame = p.page.frame_locator("smart-sniffer-panel iframe")
    p.frame.locator("header .versions b").wait_for()


@pytest.mark.parametrize("width", [1280, 390])
def test_two_machines_or_more_open_by_machine_every_section_folded(page, width):
    p = page(width=width, storage={})
    _sections(p).first.wait_for()
    assert _pressed(p) == "By machine"
    assert p.frame.locator(".mx-bar .sec-label").inner_text().strip() == "MACHINES:"
    assert p.frame.locator(".mx-sum").inner_text().strip() == "4 machines"
    assert _names(p) == ["HAOS", "NAS-01", "STUDIO-MAC", "BACKUP-PI"]
    assert _sections(p).count() == p.frame.locator("section.hg.folded").count() == 4
    assert p.frame.locator("article.card").count() == 0
    assert all(b == "false" for b in [p.frame.locator("section.hg button.hh").nth(i).get_attribute(
        "aria-expanded") for i in range(4)])
    # The ghost machine row stands for the + card, under the sections (v1.2 r3).
    assert p.frame.locator("section.plus-row button.mrow-ghost").count() == 1
    assert p.frame.locator("button.card.ghost").count() == 0
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors
    p.shot(f"by-machine-folded-{width}")
    # Open all, then each machine's cards under its own header.
    p.frame.locator("button.fold-all[aria-label='Open all']").click()
    assert p.frame.locator("section.hg.folded").count() == 0
    nas = _section(p, "NAS-01")
    assert nas.locator("article.card").count() >= 4
    # v1.4.0 (item 24): the header names the machine; no card repeats it.
    assert nas.locator("article.card .pill").count() == 0
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    p.shot(f"by-machine-open-{width}")
    p.frame.locator("button.fold-all[aria-label='Fold all']").click()
    assert p.frame.locator("section.hg.folded").count() == 4
    assert not p.errors, p.errors


def test_one_machine_and_the_replica_open_all_devices(page):
    """The Replica is not a machine for the first-load rule; it is its own
    section, labelled as the Replica, in By machine."""
    p = page("solo_replica", storage={})
    p.card("NAS-01").wait_for()
    assert _pressed(p) == "All devices"
    assert p.frame.locator(".mx-bar .sec-label").inner_text().strip() == "DRIVES:"
    assert _sections(p).count() == 0
    p.frame.locator(".seg button[aria-label='By machine']").click()
    assert p.wait(lambda: _sections(p).count() == 2)
    assert _names(p) == ["NAS-01", "REPLICAS"]
    replica = _section(p, "REPLICAS")
    assert "Test drives" in replica.locator(".hh-meta").inner_text()
    # The Replica's card whose file is gone: a grey square.
    assert replica.locator(".tk.unknown").count() >= 1
    assert not p.errors, p.errors


def test_the_choice_and_the_folds_are_remembered_in_this_browser(page):
    p = page(storage={})
    _sections(p).first.wait_for()
    _section(p, "NAS-01").locator("button.hh").click()
    assert _section(p, "NAS-01").locator("article.card").count() >= 4
    layout, folded = _stored(p)
    assert layout is None and json.loads(folded) == {NAS_ID: False}
    _reload(p)
    _sections(p).first.wait_for()
    assert _pressed(p) == "By machine"
    assert "folded" not in _section(p, "NAS-01").get_attribute("class")
    assert "folded" in _section(p, "HAOS").get_attribute("class")
    p.frame.locator(".seg button[aria-label='All devices']").click()
    assert _stored(p)[0] == "all"
    _reload(p)
    p.card("NAS-01").wait_for()
    assert _pressed(p) == "All devices" and _sections(p).count() == 0
    # Never switched by the page itself: a machine going away does not.
    assert not p.errors, p.errors


def test_without_storage_the_page_uses_its_defaults(page):
    p = page(no_storage=True)
    _sections(p).first.wait_for()
    assert _pressed(p) == "By machine"
    _section(p, "NAS-01").locator("button.hh").click()
    p.frame.locator(".seg button[aria-label='All devices']").click()
    p.card("NAS-01").wait_for()
    p.frame.locator(".seg button[aria-label='By machine']").click()
    # Kept for this page load, in memory.
    assert "folded" not in _section(p, "NAS-01").get_attribute("class")
    _reload(p)
    _sections(p).first.wait_for()
    assert _pressed(p) == "By machine"
    assert p.frame.locator("section.hg.folded").count() == 4
    assert not p.errors, p.errors


def test_the_first_load_rule_runs_once_and_skips_disabled_entries(page):
    p = page(storage={})
    _sections(p).first.wait_for()
    # A disabled entry has no section; the page does not switch layout.
    _post(p.base, "/fake/control", {"action": "disable", "entry_id": MAC_ID})
    assert p.wait(lambda: "STUDIO-MAC" not in _names(p))
    assert _pressed(p) == "By machine"
    for entry in (PI_ID, HAOS_ID):
        _post(p.base, "/fake/control", {"action": "disable", "entry_id": entry})
    assert p.wait(lambda: _names(p) == ["NAS-01"])
    assert _pressed(p) == "By machine"
    # A new page load with one machine left that counts: All devices.
    _reload(p)
    p.card("NAS-01").wait_for()
    assert _pressed(p) == "All devices"


def test_headers_say_what_each_machine_holds_folded(page):
    """Name, system, address and agent on the left; counts, the not
    answering icon and a square per card on the right; a red machine reads
    as red folded, in its squares and in its summary (counts only)."""
    p = page(storage={})
    _sections(p).first.wait_for()
    nas = _section(p, "NAS-01")
    meta = nas.locator(".hh-meta").inner_text()
    assert "Debian" in meta and "10.0.10.20:9099" in meta and "agent 0.8.5" in meta
    # v1.2 r4: no counts text; they are the shapes' tooltip (and the summary).
    assert nas.locator(".hh-count").count() == 0
    count = nas.locator(".hh-shapes").get_attribute("title")
    assert "drives" in count and "1 pool" in count and "filesystem" in count
    squares = nas.locator(".tk")
    assert nas.locator(".tk.attention").count() >= 1
    assert nas.locator(".tk.pool").count() == 1 and nas.locator(".hh-pies .pie").count() >= 1
    titles = [squares.nth(i).get_attribute("title") for i in range(squares.count())]
    assert any(t.endswith(": Attention") for t in titles)
    assert any("(ZFS pool)" in t for t in titles)
    assert any("(filesystem): " in nas.locator(".pie").nth(i).get_attribute("title") and "% used" in
               nas.locator(".pie").nth(i).get_attribute("title") for i in range(nas.locator(".pie").count()))
    summary = nas.locator(".sr").inner_text()
    assert summary.startswith("NAS-01: ") and "Attention" in summary
    assert "not answering" not in summary and ":" not in summary[len("NAS-01: "):]
    # The visible parts are hidden from a screen reader: nothing is read twice.
    for part in (".hh-meta", ".hh-shapes"):
        assert nas.locator(part).get_attribute("aria-hidden") == "true"
    # The name is the rename button (v1.2 r3); a fixed name is hidden.
    assert nas.locator(".hh-name").get_attribute("aria-label") == "NAS-01. Rename: Enter or F2"
    assert _section(p, "HAOS").locator(".hh-name").get_attribute("aria-hidden") == "true"
    # A square per drive and pool card on the page, a pie per filesystem
    # (its own card or a bar on a drive or pool card).
    p.frame.locator(".seg button[aria-label='All devices']").click()
    p.card("NAS-01").wait_for()
    cards = _cards_of(p, "NAS-01")
    fs_cards = [c for c in cards.all() if c.locator(".c-where").inner_text().startswith("Filesystem")]
    mounts = set()
    for c in cards.all():
        if c in fs_cards:
            mounts.add(c.locator(".c-title").inner_text().strip())
        else:
            mounts.update(m.strip() for m in c.locator(".sp-mount").all_inner_texts())
    squares_want = cards.count() - len(fs_cards)
    p.frame.locator(".seg button[aria-label='By machine']").click()
    assert _section(p, "NAS-01").locator(".tk").count() == squares_want
    assert _section(p, "NAS-01").locator(".pie").count() == len(mounts)
    # HAOS: no address; the App's agent.
    assert ":9099" not in _section(p, "HAOS").locator(".hh-meta").inner_text()
    # BACKUP-PI wants its password: one grey square, nothing read.
    pi = _section(p, "BACKUP-PI")
    assert pi.locator(".tk").count() == 1 and pi.locator(".tk.unknown").count() == 1
    assert pi.locator(".sr").inner_text() == "BACKUP-PI: nothing read yet"
    # STUDIO-MAC, 3 h without an answer: stage 1, the icon; squares as they were.
    mac = _section(p, "STUDIO-MAC")
    assert mac.locator(".hh-off").get_attribute("title") == "Not answering for 3 h"
    assert "was" not in mac.locator(".hh-shapes").get_attribute("class")
    assert mac.locator(".sr").inner_text().endswith("; not answering for 3 h")
    # A day: the squares dim to their last-known colours.
    # (A minute over: the page's clock ticks once a second.)
    _age(p, MAC_ID, 15 * 86400 + 60)
    assert p.wait(lambda: "was" in mac.locator(".hh-shapes").get_attribute("class"))
    assert mac.locator(".hh-off").get_attribute("title") == "Not answering for 15 days"
    assert "last known" in mac.locator(".tk").first.get_attribute("title")
    assert mac.locator(".sr").inner_text().endswith("; not answering for 15 days")
    opacity = mac.locator(".tk").first.evaluate("(e) => getComputedStyle(e).opacity")
    assert opacity == "0.55"
    assert not p.errors, p.errors
    p.shot("by-machine-headers")


def test_a_hidden_card_has_no_square(page):
    p = page(storage={"smart_sniffer.v1.layout": "all"})
    fs = p.card("/srv/backup")
    fs.locator("button[aria-label='Hide this card']").click()
    p.frame.locator(".seg button[aria-label='By machine']").click()
    nas = _section(p, "NAS-01")
    nas.wait_for()
    before = nas.locator(".tk, .pie").count()
    p.frame.locator("button.eye-btn").click()
    assert p.wait(lambda: nas.locator(".tk, .pie").count() == before + 1)


@pytest.mark.parametrize("width", [1280, 390])
def test_thirty_squares_wrap_without_sideways_scroll(page, width):
    p = page(width=width, storage={})
    _sections(p).first.wait_for()
    _post(p.base, "/fake/control", {"action": "clone", "entry_id": NAS_ID, "count": 30})
    nas = _section(p, "NAS-01")
    assert p.wait(lambda: nas.locator(".tk").count() >= 34)
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    box = nas.locator(".hh-ticks").bounding_box()
    assert box["x"] + box["width"] <= width
    name = nas.locator(".hh-name").bounding_box()
    assert name["width"] > 30
    # They wrap onto more lines rather than off the side.
    assert box["height"] > 20
    assert not p.errors, p.errors
    p.shot(f"by-machine-30-squares-{width}")


def _machine_order(p):
    return _state(p.base)["state"]["machine_order"]


def test_machines_follow_the_card_order_until_one_is_moved(page):
    p = page(storage={})
    _sections(p).first.wait_for()
    assert _names(p)[:2] == ["HAOS", "NAS-01"]
    # The card order moves STUDIO-MAC's card first: its section follows.
    order = _state(p.base)["state"]["order"]
    p.frame.locator(".seg button[aria-label='All devices']").click()
    first = p.card("STUDIO-MAC")
    cid = first.get_attribute("data-card")
    _post(p.base, "/fake/ws", {"type": "smart_sniffer/panel/cards/order", "order": [cid] + order})
    p.frame.locator(".seg button[aria-label='By machine']").click()
    assert p.wait(lambda: _names(p)[0] == "STUDIO-MAC")
    assert _machine_order(p) == []


def test_machines_move_by_drag_and_by_keys_and_stay_moved(page):
    p = page(storage={})
    _sections(p).first.wait_for()
    assert _names(p) == ["HAOS", "NAS-01", "STUDIO-MAC", "BACKUP-PI"]
    grip = _section(p, "BACKUP-PI").locator(".hh-grip")
    target = _section(p, "HAOS").locator(".hh-row").bounding_box()
    g = grip.bounding_box()
    p.page.mouse.move(g["x"] + g["width"] / 2, g["y"] + g["height"] / 2)
    p.page.mouse.down()
    for step in range(1, 11):
        y = g["y"] + (target["y"] + 4 - g["y"]) * step / 10
        p.page.mouse.move(g["x"] + 5, y)
        p.page.wait_for_timeout(30)
    p.page.mouse.up()
    assert p.wait(lambda: _names(p)[0] == "BACKUP-PI")
    assert p.wait(lambda: _machine_order(p)[:1] == [PI_ID])
    # Arrow keys: NAS-01 down one place.
    nas_grip = _section(p, "NAS-01").locator(".hh-grip")
    before = _names(p)
    nas_grip.focus()
    p.page.keyboard.press("ArrowDown")
    i = before.index("NAS-01")
    expected = before[:i] + [before[i + 1], "NAS-01"] + before[i + 2:]
    assert p.wait(lambda: _names(p) == expected)
    assert p.wait(lambda: len(_machine_order(p)) == 4)
    # The grip keeps the focus.
    assert p.doc.evaluate("document.activeElement.classList.contains('hh-grip')")
    # Kept by the integration: a new page load (or another browser) has it.
    _reload(p)
    _sections(p).first.wait_for()
    assert _names(p) == expected
    assert not p.errors, p.errors


def test_a_card_moves_only_within_its_machine(page):
    p = page(storage={})
    _sections(p).first.wait_for()
    p.frame.locator("button.fold-all[aria-label='Open all']").click()
    nas = _section(p, "NAS-01")
    cards = nas.locator("article.card")
    ids = [cards.nth(i).get_attribute("data-card") for i in range(cards.count())]
    # The last NAS-01 card, one place on: nowhere to go in its section.
    last = nas.locator(f"article.card[data-card='{ids[-1]}'] .grip")
    last.focus()
    p.page.keyboard.press("ArrowRight")
    p.page.wait_for_timeout(300)
    assert [cards.nth(i).get_attribute("data-card") for i in range(cards.count())] == ids
    # The first NAS-01 card, one place back: nowhere either (HAOS's cards
    # are before it in the card order, in another section).
    nas.locator(f"article.card[data-card='{ids[0]}'] .grip").focus()
    p.page.keyboard.press("ArrowLeft")
    p.page.wait_for_timeout(300)
    assert [cards.nth(i).get_attribute("data-card") for i in range(cards.count())] == ids
    # Within it, it moves.
    nas.locator(f"article.card[data-card='{ids[1]}'] .grip").focus()
    p.page.keyboard.press("ArrowLeft")
    want = [ids[1], ids[0]] + ids[2:]
    assert p.wait(lambda: [cards.nth(i).get_attribute("data-card") for i in range(cards.count())] == want)
    # A mouse drag over another machine's card does nothing.
    haos_card = _section(p, "HAOS").locator("article.card").first.bounding_box()
    g = nas.locator(f"article.card[data-card='{ids[2]}'] .grip").bounding_box()
    p.page.mouse.move(g["x"] + 3, g["y"] + 3)
    p.page.mouse.down()
    for step in range(1, 11):
        p.page.mouse.move(g["x"] + (haos_card["x"] + 20 - g["x"]) * step / 10,
                          g["y"] + (haos_card["y"] + 20 - g["y"]) * step / 10)
        p.page.wait_for_timeout(30)
    p.page.mouse.up()
    p.page.wait_for_timeout(300)
    assert [cards.nth(i).get_attribute("data-card") for i in range(cards.count())] == want
    assert not p.errors, p.errors


# ── v1.2 round 3: filesystems open their Disk Usage device ──────────────


def _disk_usage(p, entry_id):
    cards = _post(p.base, "/fake/ws", {"type": "smart_sniffer/panel/cards"})["result"]
    machine = next(m for m in cards["machines"] if m["host"]["id"] == entry_id)
    return machine["ha"]["target"]["disk_usage"]


def test_filesystem_cards_and_rows_open_the_disk_usage_device(page):
    p = page()
    want = f"/config/devices/device/{_disk_usage(p, NAS_ID)}"
    fs = p.card("/srv/backup")
    link = fs.locator(".c-tags a.exit")
    assert link.get_attribute("href") == want
    assert link.get_attribute("title") == "Open in Home Assistant"
    # A drive or pool card's filesystem rows end with the same icon, each
    # to its own machine's device.
    rows = p.frame.locator("article.card .space.linked .sp-row")
    assert rows.count() >= 1
    for i in range(rows.count()):
        pill = rows.nth(i).locator("xpath=ancestor::article").locator(".pill").inner_text().strip()
        mine = {"NAS-01": NAS_ID, "HAOS": HAOS_ID, "STUDIO-MAC": MAC_ID}[pill]
        assert rows.nth(i).locator("a.sp-exit").get_attribute("href") == \
            f"/config/devices/device/{_disk_usage(p, mine)}"
    # The filesystem card's own bar has none: its header has the icon.
    assert fs.locator("a.sp-exit").count() == 0
    link.click()
    assert p.wait(lambda: want in p.page.evaluate("window.navigated"))
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= 1280
    assert not p.errors, p.errors


# ── v1.2 round 3: the toolbar, aligned headers, rename, ghost rows ──────


def _fold_btn(p):
    return p.frame.locator(".mx-bar button.fold-all")


def _open_count(p):
    return _sections(p).count() - p.frame.locator("section.hg.folded").count()


def _box(loc):
    return loc.bounding_box()


@pytest.mark.parametrize("width", [1280, 390])
def test_toolbar_icon_switch_and_one_chevron(page, width):
    """MACHINES: and the count at the left; hard right two joined icon
    buttons, and left of them one chevron. Down while any machine is folded
    (a click opens all), up once every one is open (a click folds all); its
    label says the action. In All devices there is no chevron and the
    switch stays where it was. No Open all / Fold all buttons."""
    p = page(width=width, storage={})
    _sections(p).first.wait_for()
    bar = p.frame.locator(".mx-bar")
    assert bar.locator(".mx-tools").count() == 0
    assert bar.locator("button", has_text=re.compile("Open all|Fold all")).count() == 0
    grid_btn = bar.locator(".seg button[aria-label='All devices']")
    group_btn = bar.locator(".seg button[aria-label='By machine']")
    assert grid_btn.get_attribute("title") == "All devices" and group_btn.get_attribute("title") == "By machine"
    assert grid_btn.locator("use").get_attribute("href") == "#lay-grid"
    assert group_btn.locator("use").get_attribute("href") == "#lay-groups"
    assert group_btn.get_attribute("aria-pressed") == "true" and grid_btn.get_attribute("aria-pressed") == "false"
    # The chosen one is white.
    bg = group_btn.evaluate("(e) => getComputedStyle(e).backgroundColor")
    assert bg != grid_btn.evaluate("(e) => getComputedStyle(e).backgroundColor")
    assert bg in ("rgb(255, 255, 255)", "rgb(240, 240, 240)") or bg.startswith("rgb(2")
    # One line; the switch hard right, the chevron left of it.
    assert _box(bar)["height"] < 40
    chev = _fold_btn(p)
    assert abs((_box(group_btn)["x"] + _box(group_btn)["width"]) - (_box(bar)["x"] + _box(bar)["width"])) < 2
    assert _box(chev)["x"] + _box(chev)["width"] <= _box(grid_btn)["x"]
    # The icons, about a tenth smaller than the first round (15 px).
    assert round(_box(group_btn.locator("svg"))["width"], 1) == 13.5
    assert _box(p.frame.locator(".mx-bar .sec-label"))["x"] < _box(p.frame.locator(".mx-sum"))["x"]

    def rotated():
        return chev.locator("svg").evaluate("(e) => getComputedStyle(e).transform")

    # All folded: down, Open all.
    assert chev.get_attribute("aria-label") == chev.get_attribute("title") == "Open all"
    assert rotated() == "none"
    chev.click()
    assert p.wait(lambda: _open_count(p) == 4)
    # Every one open: up, Fold all.
    assert p.wait(lambda: chev.get_attribute("aria-label") == "Fold all")
    assert chev.get_attribute("title") == "Fold all"
    p.page.wait_for_timeout(300)
    assert rotated() != "none"
    # One folded by its header: not every one is open, so down again ...
    _section(p, "NAS-01").locator("button.hh").click()
    assert p.wait(lambda: chev.get_attribute("aria-label") == "Open all")
    # ... and a click opens them all, it does not fold.
    chev.click()
    assert p.wait(lambda: _open_count(p) == 4)
    chev.click()
    assert p.wait(lambda: _open_count(p) == 0)
    assert chev.get_attribute("aria-label") == "Open all"
    # All devices: the chevron's slot stays, empty; the switch does not move.
    x_by_machine = _box(group_btn)["x"]
    grid_btn.click()
    p.card("NAS-01").wait_for()
    assert _fold_btn(p).count() == 0
    assert abs(_box(group_btn)["x"] - x_by_machine) < 1
    assert grid_btn.get_attribute("aria-pressed") == "true"
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors
    p.shot(f"r3-toolbar-{width}")


@pytest.mark.parametrize("width", [1280, 390])
def test_header_columns_line_up_down_the_page(page, width):
    """One grid for the list: names, meta, counts, the icon and the squares
    line up on every row, with 1, 3, 5 and 14 squares; a big machine's
    squares wrap in their column and every one shows (no +N)."""
    p = page(width=width, storage={})
    _sections(p).first.wait_for()
    _post(p.base, "/fake/control", {"action": "clone", "entry_id": NAS_ID, "count": 9})
    nas = _section(p, "NAS-01")
    assert p.wait(lambda: nas.locator(".tk").count() == 13)
    counts = sorted(_sections(p).nth(i).locator(".tk").count() for i in range(4))
    assert counts == [1, 1, 3, 13]
    rows = [_sections(p).nth(i) for i in range(4)]

    def edges(sel, side):
        out = []
        for r in rows:
            b = _box(r.locator(sel))
            out.append(round(b["x"] + (b["width"] if side == "right" else 0), 1))
        return out

    # Shapes: one fixed column, right-aligned with the toolbar's switch.
    ticks_r, ticks_l = edges(".hh-shapes", "right"), edges(".hh-shapes", "left")
    assert len(set(ticks_r)) == 1 and len(set(ticks_l)) == 1
    switch = _box(p.frame.locator(".mx-bar .seg"))
    assert abs(ticks_r[0] - (switch["x"] + switch["width"])) < 2
    # The counts' right edge and the names line up; no icon column.
    assert p.frame.locator(".hh-offc").count() == 0
    assert len(set(edges(".hh-name", "left"))) == 1
    assert p.frame.locator(".hh-count").count() == 0
    if width == 1280:
        assert len(set(edges(".hh-meta", "left"))) == 1
    else:
        # A phone: counts at the right edge of line 2, the meta the system
        # only (and the agent's version for a machine not answering).
        for r in rows:
            assert ":9099" not in r.locator(".hh-meta").inner_text()
            late = "late" in r.get_attribute("class")
            assert ("agent " in r.locator(".hh-meta").inner_text()) is late
    # The silent machine's squares are where the others are.
    mac = _section(p, "STUDIO-MAC")
    assert mac.locator(".hh-off").count() == 1
    # Every square of the big machine shows, inside its column, on more lines.
    box = _box(nas.locator(".hh-ticks"))
    assert box["height"] > 20 or width == 1280
    for i in range(13):
        b = _box(nas.locator(".tk").nth(i))
        assert b["x"] >= box["x"] - 0.5 and b["x"] + b["width"] <= box["x"] + box["width"] + 0.5
    assert "+" not in nas.locator(".hh-ticks").inner_text()
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors
    p.shot(f"r3-columns-{width}")


def test_rename_a_machine_from_its_header(page):
    """The card title's pattern on the header's name: click, Enter or F2;
    Enter saves, Esc cancels, empty restores. It does not fold or open the
    section, and the rest of the row still does. Kept as the machine's
    panel name, which its cards' pills show. HAOS keeps its name."""
    p = page(storage={})
    _sections(p).first.wait_for()
    nas = _section(p, "NAS-01")
    name = nas.locator(".hh-name")
    assert name.get_attribute("title") == "Rename"
    assert name.evaluate("(e) => getComputedStyle(e).cursor") in ("text", "auto")
    name.click()
    field = p.frame.locator("section[data-machine='%s'] input.hh-name-in" % NAS_ID)
    field.wait_for()
    assert field.evaluate("(e) => document.activeElement === e")
    assert "folded" in (p.frame.locator(f"section[data-machine='{NAS_ID}']").get_attribute("class") or "")
    field.fill("Basement")
    field.press("Enter")
    sec = p.frame.locator(f"section[data-machine='{NAS_ID}']")
    assert p.wait(lambda: sec.locator(".hh-name").inner_text().strip() == "BASEMENT")
    assert p.wait(lambda: _state(p.base)["state"]["machine_names"] == {NAS_ID: "Basement"})
    assert "folded" in sec.get_attribute("class")
    # Esc cancels, from the keyboard (F2), and the focus goes back to the name.
    sec.locator(".hh-name").focus()
    p.page.keyboard.press("F2")
    field.wait_for()
    field.fill("Attic")
    field.press("Escape")
    assert p.wait(lambda: sec.locator(".hh-name").inner_text().strip() == "BASEMENT")
    assert p.wait(lambda: p.doc.evaluate("document.activeElement.classList.contains('hh-name')"))
    # Enter opens it too; empty restores the original.
    p.page.keyboard.press("Enter")
    field.wait_for()
    field.fill("")
    field.press("Enter")
    assert p.wait(lambda: sec.locator(".hh-name").inner_text().strip() == "NAS-01")
    assert p.wait(lambda: _state(p.base)["state"]["machine_names"] == {})
    # The rest of the row folds and opens; the grip moves, it does not rename.
    sec.locator(".hh-meta").click()
    assert p.wait(lambda: "folded" not in sec.get_attribute("class"))
    assert sec.locator("input.hh-name-in").count() == 0
    sec.locator(".hh-shapes").click()
    assert p.wait(lambda: "folded" in sec.get_attribute("class"))
    # Renamed here, the cards' pills follow.
    sec.locator(".hh-name").click()
    field.fill("Basement")
    field.press("Enter")
    p.frame.locator(".seg button[aria-label='All devices']").click()
    assert p.wait(lambda: p.frame.locator("article.card .pill", has_text="BASEMENT").count() >= 4)
    p.frame.locator(".seg button[aria-label='By machine']").click()
    # HAOS: a fixed name; a click on it folds and opens like the rest of the row.
    haos = _section(p, "HAOS")
    assert haos.locator(".hh-name.hh-fixed").count() == 1
    assert haos.locator(".hh-name").get_attribute("tabindex") is None
    haos.locator(".hh-name").click(force=True)  # the point under the name: the button below it
    assert p.wait(lambda: "folded" not in haos.get_attribute("class"))
    assert haos.locator("input").count() == 0
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_ghost_machine_row_spans_the_list_and_opens_plus(page, width):
    p = page(width=width, storage={})
    _sections(p).first.wait_for()
    ghost = p.frame.locator("section.plus-row button.mrow-ghost")
    assert ghost.locator(".g-txt").inner_text().strip() == "Add a machine, or a replica for testing"
    # The last row, the full width of the list, left to right.
    hosts = _box(p.frame.locator(".hosts"))
    g = _box(ghost)
    assert abs(g["x"] - hosts["x"]) < 1 and abs(g["width"] - hosts["width"]) < 1
    last = _box(_sections(p).last)
    assert g["y"] > last["y"] + last["height"] - 1
    rule = _box(p.frame.locator(".mx-bar"))
    assert abs((g["x"] + g["width"]) - (rule["x"] + rule["width"])) < 1
    ghost.click()
    open_ = p.frame.locator(".card.ghost-open")
    open_.wait_for()
    assert ghost.count() == 0
    assert p.frame.locator("section.plus-row .card.ghost-open").count() == 1
    p.frame.locator(".ghost-open .plus-close").click()
    assert p.wait(lambda: ghost.count() == 1)
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors


def test_replicas_section_starts_last_moves_like_a_machine_and_adds_a_replica(page):
    p = page("replica", storage={})
    _sections(p).first.wait_for()
    assert _names(p)[-1] == "REPLICAS"
    rep = _section(p, "REPLICAS")
    assert rep.locator(".hh-meta").inner_text().strip() == "Test drives"
    assert rep.locator(".hh-name.hh-fixed").count() == 1
    # Movable like any machine: a grip, arrow keys, kept.
    grip = rep.locator(".hh-grip")
    assert grip.count() == 1
    before = _names(p)
    grip.focus()
    p.page.keyboard.press("ArrowUp")
    want = before[:-2] + ["REPLICAS", before[-2]]
    assert p.wait(lambda: _names(p) == want)
    assert p.wait(lambda: len(_machine_order(p)) == len(before))
    _reload(p)
    _sections(p).first.wait_for()
    assert _names(p) == want
    # Open: its last card is Add a replica, which opens + on the Replica area.
    rep = _section(p, "REPLICAS")
    rep.locator("button.hh").click()
    ghost = rep.locator("button.card.ghost-rep")
    ghost.wait_for()
    cards = rep.locator(".grid > .card")
    assert cards.last.get_attribute("class").split() == ["card", "ghost", "ghost-rep"]
    assert ghost.inner_text().replace("\n", " ").strip() == "+ Add a replica"
    p.shot("r3-replicas-open")
    # v1.3: it opens the Replica pop-up, not the + card.
    ghost.click()
    dialog = p.frame.locator(".rep-dialog[role='dialog']")
    dialog.wait_for()
    assert p.wait(lambda: dialog.evaluate("(a) => a.contains(document.activeElement)"))
    assert p.frame.locator(".ghost-open").count() == 0
    assert rep.locator("button.card.ghost-rep").count() == 0
    assert not p.errors, p.errors


def _rgb(loc):
    return loc.evaluate("(e) => getComputedStyle(e).color")


def test_not_answering_glyph_in_header_and_footer(page):
    """The not-answering sign (v1.2 r3, second look): a plain warning
    triangle with an exclamation mark, drawn here, the same symbol in the
    header (14 px, right after the agent's version) and the card footer
    (both 11 px)."""
    p = page(storage={})
    _sections(p).first.wait_for()
    sym = p.frame.locator("symbol#warn")
    assert sym.count() == 1
    assert p.frame.locator("symbol#offline, symbol#unlinked").count() == 0
    assert sym.locator("path").count() == 2 and sym.locator("rect").count() == 0
    mac = _section(p, "STUDIO-MAC")
    head = mac.locator(".hh-meta .hh-off svg.late-g")
    assert head.locator("use").get_attribute("href") == "#warn"
    hb = _box(head)
    assert round(hb["width"]) == round(hb["height"]) == 11
    mac.locator("button.hh").click()
    foot = mac.locator("article.card .c-foot .seen.late svg.late-g").first
    foot.wait_for()
    assert foot.locator("use").get_attribute("href") == "#warn"
    fb = _box(foot)
    assert round(fb["width"]) == round(fb["height"]) == 11
    assert _rgb(foot) == _rgb(mac.locator(".hh-off"))
    assert p.frame.locator("use[href='#offline'], use[href='#unlinked']").count() == 0
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_a_silent_machine_header_has_its_agent_amber_and_the_sign_after_it(page, width):
    """Stage 1 and stage 2: only the agent's version turns amber, the sign
    right after it; the name, system and address keep their colours; the
    squares stay in their column (dimmed at stage 2); the summary still
    says it. On a phone the agent's version shows for such a machine."""
    p = page(width=width, storage={})
    _sections(p).first.wait_for()
    mac, nas = _section(p, "STUDIO-MAC"), _section(p, "NAS-01")
    amber = _rgb(mac.locator(".hh-off"))
    assert nas.locator(".hh-off").count() == 0 and "late" not in nas.get_attribute("class")
    assert mac.locator(".hh-nm .hh-off").count() == 0

    def check(stage):
        assert "late" in mac.get_attribute("class")
        assert _rgb(mac.locator(".hh-name")) == _rgb(nas.locator(".hh-name")) != amber
        assert _rgb(mac.locator(".hh-meta .m-sys")) == _rgb(nas.locator(".hh-meta .m-sys")) != amber
        if width == 1280:
            assert _rgb(mac.locator(".hh-meta .m-addr")) == _rgb(nas.locator(".hh-meta .m-addr")) != amber
        agent = mac.locator(".hh-meta .m-agent")
        assert agent.is_visible() and agent.inner_text().startswith("agent ")
        assert _rgb(agent) == amber
        a, sign = _box(agent), _box(mac.locator(".hh-off"))
        gap = sign["x"] - (a["x"] + a["width"])
        assert 0 <= gap <= 10, gap
        assert abs((sign["y"] + sign["height"] / 2) - (a["y"] + a["height"] / 2)) < 4
        t_mac, t_nas = _box(mac.locator(".hh-shapes")), _box(nas.locator(".hh-shapes"))
        assert abs((t_mac["x"] + t_mac["width"]) - (t_nas["x"] + t_nas["width"])) < 1
        assert abs(t_mac["x"] - t_nas["x"]) < 1
        assert "not answering" in mac.locator(".sr").inner_text()
        assert ("was" in mac.locator(".hh-shapes").get_attribute("class")) is (stage == 2)

    check(1)
    if width == 390:
        # An answering machine's phone header shows the system only.
        assert not nas.locator(".hh-meta .m-agent").is_visible()
    _age(p, MAC_ID, 2 * 86400)
    assert p.wait(lambda: "was" in mac.locator(".hh-shapes").get_attribute("class"))
    check(2)
    # A click on the sign folds and opens, like the rest of the row.
    mac.locator(".hh-off").click()
    assert p.wait(lambda: "folded" not in mac.get_attribute("class"))
    # The cards' footers keep the amber line with the sign.
    foot = mac.locator("article.card .c-foot .seen.late").first
    assert _rgb(foot) == amber and foot.locator("use").get_attribute("href") == "#warn"
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors
    p.shot(f"r3c-silent-{width}")


@pytest.mark.parametrize("width", [1280, 390])
def test_device_links_rest_in_a_quieter_blue(page, width):
    """The device links (card icons and filesystem-row icons) rest in the
    Home Assistant blue at 40% saturation, #4a8ead, at opacity 0.6; the
    full blue #03a9f4 at full opacity under the pointer and on keyboard
    focus."""
    quiet, full = "rgb(74, 142, 173)", "rgb(3, 169, 244)"
    p = page(width=width)
    nas = p.card("NAS-01")
    nas.wait_for()
    links = [nas.locator(".c-tags a.exit").first,
             p.frame.locator("article.card .space.linked a.sp-exit").first]
    for link in links:
        link.wait_for()

        def look():
            p.page.wait_for_timeout(250)
            return link.evaluate("(e) => [getComputedStyle(e).color, getComputedStyle(e).opacity]")

        p.page.mouse.move(1, 1)
        assert look() == [quiet, "0.6"]
        link.hover()
        assert look() == [full, "1"]
        p.page.mouse.move(1, 1)
        link.focus()
        p.page.keyboard.press("Shift+Tab")
        p.page.keyboard.press("Tab")
        assert link.evaluate("(e) => e === document.activeElement")
        assert look() == [full, "1"]
    assert not p.errors, p.errors


# The middle of the capitals and digits of an element's text, from its
# font's own measures: the text's content box starts the font's ascent
# above the baseline; a capital rises its own height above it.
_CAP_MIDDLE = """(el) => {
  const node = [...el.childNodes].find((n) => n.nodeType === 3 && n.textContent.trim());
  const range = document.createRange();
  range.selectNodeContents(node);
  const top = range.getClientRects()[0].top;
  const cs = getComputedStyle(el);
  const ctx = document.createElement('canvas').getContext('2d');
  ctx.font = cs.fontWeight + ' ' + cs.fontSize + ' ' + cs.fontFamily;
  const m = ctx.measureText('H0');
  return top + m.fontBoundingBoxAscent - m.actualBoundingBoxAscent / 2;
}"""


def _mid_y(loc):
    # In the frame's own coordinates, as _CAP_MIDDLE measures.
    return loc.evaluate("(e) => { const b = e.getBoundingClientRect(); return b.top + b.height / 2; }")


@pytest.mark.parametrize("width", [1280, 390])
def test_the_warning_sign_is_centred_on_its_text(page, width):
    """11 px, its middle on the middle of the capitals and digits beside it:
    after the agent's version in the header, before the footer's line."""
    p = page(width=width, storage={})
    _sections(p).first.wait_for()
    mac = _section(p, "STUDIO-MAC")
    agent = mac.locator(".hh-meta .m-agent")
    sign = mac.locator(".hh-off svg")
    p.shot(f"r3d-sign-{width}")
    d1 = _mid_y(sign) - agent.evaluate(_CAP_MIDDLE)
    mac.locator("button.hh").click()
    line = mac.locator(".c-foot .seen.late").first
    line.wait_for()
    text = line.locator("span").first
    d2 = _mid_y(line.locator("svg")) - text.evaluate(_CAP_MIDDLE)
    assert abs(d1) <= 0.75 and abs(d2) <= 0.75, (d1, d2)
    assert not p.errors, p.errors


@pytest.mark.parametrize(("width", "touch"), [(1280, False), (390, False), (390, True), (375, True)])
def test_the_ghost_row_text_runs_across_the_list(page, width, touch):
    """The ghost machine row: its + at the left, its text across the full
    width of the list (never in the header grid's name column), on at most
    two lines, inside the dashed box the width of the list."""
    p = page(width=width, storage={}, touch=touch, height=812 if width == 375 else 900)
    _sections(p).first.wait_for()
    ghost = p.frame.locator("button.mrow-ghost")
    plus, txt = ghost.locator(".g-plus"), ghost.locator(".g-txt")
    hosts, g = _box(p.frame.locator(".hosts")), _box(ghost)
    assert abs(g["x"] - hosts["x"]) < 1 and abs(g["width"] - hosts["width"]) < 1
    pb, tb = _box(plus), _box(txt)
    assert plus.is_visible() and pb["width"] >= 40 and pb["height"] >= 14
    # Drawn in CSS, two bars in its own slot: no font glyph or SVG that a
    # phone can lose, and the row is quiet by colour, never by opacity.
    bars = plus.evaluate("""(e) => ['::before', '::after'].map((w) => { const c = getComputedStyle(e, w);
        return [c.content, parseFloat(c.width), parseFloat(c.height), c.backgroundColor]; })""")
    assert all(b[0] != "none" for b in bars), bars
    assert sorted((min(b[1], b[2]), max(b[1], b[2])) for b in bars) == [(1.5, 14), (1.5, 14)], bars
    assert all(b[3] not in ("rgba(0, 0, 0, 0)", "transparent") for b in bars), bars
    assert float(ghost.evaluate("(e) => getComputedStyle(e).opacity")) == 1
    assert tb["x"] - g["x"] >= 40  # the slot is there: the text starts after it
    assert pb["x"] < tb["x"] and pb["x"] - g["x"] < 40
    # The text takes the rest of the row, right to the box's padding.
    assert tb["x"] + tb["width"] >= g["x"] + g["width"] - 20
    line = float(txt.evaluate("(e) => parseFloat(getComputedStyle(e).lineHeight)"))
    assert tb["height"] <= 2 * line + 1
    if width >= 390:
        assert tb["height"] <= line + 1  # one line where it fits
    assert g["height"] < 70
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors


@pytest.mark.parametrize(("width", "touch"), [(390, False), (375, True)])
def test_a_long_system_name_never_runs_into_the_counts_on_a_phone(page, width, touch):
    """Phone header, line 2: the meta under the name wraps there; the
    counts stay under the squares; the two never overlap, a silent
    machine's amber agent version and sign included."""
    p = page(width=width, storage={}, touch=touch)
    _sections(p).first.wait_for()
    p.doc.evaluate("""() => { const st = Alpine.$data(document.querySelector('[x-data]'));
        Object.values(st.hostData).forEach((d) => { if (d && d.agent) d.agent.os_name = 'Debian GNU/Linux 12 (bookworm)'; }); }""")
    p.page.wait_for_timeout(300)
    rows = _sections(p)
    for i in range(rows.count()):
        r = rows.nth(i)
        meta, count = _box(r.locator(".hh-meta")), _box(r.locator(".hh-shapes"))
        assert meta["x"] + meta["width"] <= count["x"] + 0.5, (i, meta, count)
        for part in (".m-sys", ".m-agent", ".hh-off"):
            loc = r.locator(part)
            if loc.count() and loc.is_visible():
                b = _box(loc)
                assert b["x"] + b["width"] <= count["x"] + 0.5, (i, part)
    mac = _section(p, "STUDIO-MAC")
    assert "Debian GNU/Linux 12 (bookworm)" in mac.locator(".hh-meta").inner_text()
    assert mac.locator(".hh-meta .m-agent").is_visible()
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors
    p.shot(f"r3d-long-system-{width}")


def test_closing_plus_while_its_scan_starts_leaves_no_error(page):
    """Opened from the ghost machine row and closed at once, the scan the +
    card starts may answer after it is closed: nothing is written then."""
    p = page(storage={})
    _sections(p).first.wait_for()
    for _ in range(6):
        p.frame.locator("button.mrow-ghost").click()
        p.frame.locator(".ghost-open .plus-close").click()
        p.frame.locator("button.mrow-ghost").wait_for()
    p.page.wait_for_timeout(800)
    assert not p.errors, p.errors


# ── v1.2 round 4: the header's two lines of shapes ──────────────────────

_SET_FS = """([id, list, items]) => {
  const st = Alpine.$data(document.querySelector('[x-data]'));
  const d = st.hostData[id];
  const base = (d.filesystem_cards || [])[0] || null;
  const cards = list.map((x, i) => {
    const f = Object.assign({}, base ? base.filesystem : {}, { id: 'fs-t' + i, mountpoint: '/t' + i,
      status: x === null ? 'unavailable' : 'ok', use_percent: x });
    return { card_id: id + '|fs:fs-t' + i, filesystem: f };
  });
  // Only these filesystems: none left merged on the drive and pool cards.
  const next = Object.assign({}, d, { filesystem_cards: cards,
    items: (items !== undefined ? items : d.items || []).map((i) => Object.assign({}, i, { filesystems: [] })) });
  st.hostData = Object.assign({}, st.hostData, { [id]: next });
}"""


def _set_fs(p, entry_id, percents, items=None):
    args = [entry_id, percents] + ([items] if items is not None else [])
    p.doc.evaluate(_SET_FS, args)
    p.page.wait_for_timeout(250)


def _bg(loc):
    return loc.evaluate("(e) => [getComputedStyle(e).backgroundImage, getComputedStyle(e).borderTopColor, "
                        "getComputedStyle(e).borderTopStyle]")


@pytest.mark.parametrize(("width", "touch"), [(1280, False), (390, False), (375, True)])
def test_header_shapes_two_lines_squares_then_pies(page, width, touch):
    """No counts text. Top line: a square per drive and pool (pools rounded).
    Bottom line: a pie per filesystem, filled by the share used in the card
    bars' brightness steps (40% dark grey, 85% s80, 97% s95), an empty grey
    ring for one not mounted. No bottom line without filesystems; only pies
    when a machine has only filesystems. Nothing overlaps on a phone."""
    p = page(width=width, storage={}, touch=touch)
    _sections(p).first.wait_for()
    _set_fs(p, NAS_ID, [40, 85, 97, None])
    nas, haos = _section(p, "NAS-01"), _section(p, "HAOS")
    assert p.frame.locator(".hh-count").count() == 0
    assert "drives" not in nas.locator("button.hh").inner_text().replace(nas.locator(".sr").inner_text(), "")
    # Top line: drives and the pool.
    top = nas.locator(".hh-ticks .tk")
    assert top.count() == 4 and nas.locator(".hh-ticks .tk.pool").count() == 1
    assert nas.locator(".hh-ticks .tk.pool").evaluate("(e) => getComputedStyle(e).borderRadius") == "2.5px"
    # Bottom line: the pies, under the squares.
    pies = nas.locator(".hh-pies .pie")
    assert pies.count() == 4
    assert _box(nas.locator(".hh-pies"))["y"] >= _box(nas.locator(".hh-ticks"))["y"] + 11
    classes = [pies.nth(i).get_attribute("class").split()[-1] for i in range(4)]
    assert classes == ["lo", "s80", "s95", "na"]
    looks = [_bg(pies.nth(i)) for i in range(4)]
    assert "rgb(85, 85, 85) 40%" in looks[0][0]
    assert "rgb(169, 169, 169) 85%" in looks[1][0]
    assert "rgb(228, 228, 228) 97%" in looks[2][0]
    # The same colours as the cards' bars at those steps.
    bars = {"s80": "rgb(169, 169, 169)", "s95": "rgb(228, 228, 228)"}
    for step, rgb in bars.items():
        assert p.doc.evaluate(f"""() => {{ const r = document.createElement('div'); r.className = 'sp-row {step}';
            r.innerHTML = '<span class="sp-bar"><i></i></span>'; document.body.appendChild(r);
            const c = getComputedStyle(r.querySelector('i')).backgroundColor; r.remove(); return c; }}""") == rgb
    assert looks[3][0] == "none" and looks[3][1] == "rgb(71, 71, 71)"
    assert all(t in pies.nth(i).get_attribute("title") for i, t in enumerate(["40% used", "85% used", "97% used",
                                                                            "not mounted"]))
    # No filesystems: no second line, no space for one.
    _set_fs(p, HAOS_ID, [])
    assert haos.locator(".hh-pies").count() == 0
    assert abs(_box(haos.locator(".hh-shapes"))["height"] - _box(haos.locator(".hh-ticks"))["height"]) < 0.5
    # Only filesystems: only pies.
    _set_fs(p, HAOS_ID, [50], items=[])
    assert haos.locator(".hh-ticks").count() == 0 and haos.locator(".hh-pies .pie").count() == 1
    # Aligned down the page: the shapes' right edges.
    rights = {round(_box(_sections(p).nth(i).locator(".hh-shapes"))["x"]
                    + _box(_sections(p).nth(i).locator(".hh-shapes"))["width"], 1) for i in range(_sections(p).count())}
    assert len(rights) == 1
    for i in range(_sections(p).count()):
        r = _sections(p).nth(i)
        meta, shapes = _box(r.locator(".hh-meta")), _box(r.locator(".hh-shapes"))
        assert meta["x"] + meta["width"] <= shapes["x"] + 0.5
        name = _box(r.locator(".hh-name"))
        assert name["x"] + name["width"] <= shapes["x"] + 0.5
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors
    p.shot(f"r4-shapes-{width}")


@pytest.mark.parametrize(("width", "touch"), [(1280, False), (390, False), (375, True)])
def test_not_answering_shapes_are_amber_outlines(page, width, touch):
    p = page(width=width, storage={}, touch=touch)
    _sections(p).first.wait_for()
    _set_fs(p, MAC_ID, [60, None])
    mac = _section(p, "STUDIO-MAC")
    amber = _rgb(mac.locator(".hh-off"))

    def check(opacity):
        for loc in (mac.locator(".tk").first, mac.locator(".pie").first, mac.locator(".pie").nth(1)):
            bg, border, style = _bg(loc)
            assert bg == "none" and border == amber and style == "solid"
            assert loc.evaluate("(e) => getComputedStyle(e).backgroundColor") == "rgba(0, 0, 0, 0)"
            assert loc.evaluate("(e) => getComputedStyle(e).opacity") == opacity
        assert mac.locator(".pie").first.evaluate("(e) => getComputedStyle(e).borderRadius") == "50%"

    check("1")
    _age(p, MAC_ID, 2 * 86400)
    assert p.wait(lambda: "was" in mac.locator(".hh-shapes").get_attribute("class"))
    _set_fs(p, MAC_ID, [60, None])
    check("0.55")
    assert "last known" in mac.locator(".pie").first.get_attribute("title")
    # An answering machine keeps its colours.
    nas = _section(p, "NAS-01")
    assert _bg(nas.locator(".pie").first)[0] != "none"
    assert nas.locator(".tk").first.evaluate("(e) => getComputedStyle(e).backgroundColor") != "rgba(0, 0, 0, 0)"
    assert not p.errors, p.errors
    p.shot(f"r4-silent-{width}")


def test_card_space_bars_keep_their_colours(page):
    """The cards' disk space bars are unchanged: grey steps only."""
    p = page()
    rows = p.frame.locator(".sp-row")
    rows.first.wait_for()
    for i in range(rows.count()):
        step = rows.nth(i).get_attribute("class").split()[-1]
        fill = rows.nth(i).locator(".sp-bar i").evaluate("(e) => getComputedStyle(e).backgroundColor")
        want = {"lo": "rgb(85, 85, 85)", "s80": "rgb(169, 169, 169)", "s90": "rgb(198, 198, 198)",
                "s95": "rgb(228, 228, 228)"}.get(step)
        if want:
            assert fill == want, (step, fill)


_FS_SOURCES = """(id) => {
  const st = Alpine.$data(document.querySelector('[x-data]'));
  const d = st.hostData[id] || {};
  const merged = (d.items || []).flatMap((i) => (i.filesystems || []).map((f) => f.id || f.mountpoint));
  const own = (d.filesystem_cards || []).map((c) => c.filesystem.id || c.filesystem.mountpoint);
  return { merged, own };
}"""


@pytest.mark.parametrize(("width", "touch"), [(1280, False), (390, False), (375, True)])
def test_every_filesystem_gets_a_pie_merged_or_on_its_own_card(page, width, touch):
    """A pie for each filesystem the machine reports, whether it has its own
    card or is a bar on a drive or pool card; once each, in the order the
    bars appear; the counts include them."""
    p = page(width=width, storage={}, touch=touch)
    _sections(p).first.wait_for()
    seen = {}
    for name, entry in (("HAOS", HAOS_ID), ("NAS-01", NAS_ID)):
        src = p.doc.evaluate(_FS_SOURCES, entry)
        seen[name] = src
        sec = _section(p, name)
        pies = sec.locator(".hh-pies .pie")
        want = list(dict.fromkeys(src["merged"] + src["own"]))
        assert pies.count() == len(want), (name, src)
        n = len(want)
        word = "filesystem" if n == 1 else "filesystems"
        assert f"{n} {word}" in sec.locator(".hh-shapes").get_attribute("title")
        assert f"{n} {word}" in sec.locator(".sr").inner_text()
    # HAOS: its filesystems are all bars on its drive cards, none its own.
    assert seen["HAOS"]["merged"] and not seen["HAOS"]["own"]
    # NAS-01: both kinds.
    assert seen["NAS-01"]["merged"] and seen["NAS-01"]["own"]
    # The order is the bars' order on the cards: in All devices, read the
    # mount points off NAS-01's cards and compare with the pies' titles.
    titles = [t.split(" (filesystem)")[0] for t in
              _section(p, "NAS-01").locator(".pie").evaluate_all("(ps) => ps.map((x) => x.title)")]
    p.frame.locator(".seg button[aria-label='All devices']").click()
    p.card("NAS-01").wait_for()
    mounts = []
    for card in _cards_of(p, "NAS-01").all():
        if card.locator(".c-where").inner_text().startswith("Filesystem"):
            mounts.append(card.locator(".c-title").inner_text().strip())
        else:
            # v1.3.1: the row shows the mount's own name; its title is the path.
            mounts += card.locator(".sp-mount").evaluate_all("(es) => es.map((e) => e.title)")
    assert titles == list(dict.fromkeys(mounts))
    assert not p.errors, p.errors


def test_a_filesystem_on_two_cards_has_one_pie(page):
    p = page(storage={})
    _sections(p).first.wait_for()
    # The same filesystem merged on a drive and also as its own card.
    p.doc.evaluate("""(id) => { const st = Alpine.$data(document.querySelector('[x-data]'));
      const d = st.hostData[id]; const f = (d.items || []).flatMap((i) => i.filesystems || [])[0];
      st.hostData = Object.assign({}, st.hostData, { [id]: Object.assign({}, d, {
        filesystem_cards: (d.filesystem_cards || []).concat([{ card_id: id + '|fs:dup', filesystem: f }]) }) }); }""",
                   HAOS_ID)
    p.page.wait_for_timeout(250)
    src = p.doc.evaluate(_FS_SOURCES, HAOS_ID)
    assert len(src["merged"] + src["own"]) == len(set(src["merged"] + src["own"])) + 1
    assert _section(p, "HAOS").locator(".pie").count() == len(set(src["merged"] + src["own"]))
    assert not p.errors, p.errors


def test_every_icon_has_its_own_size():
    """Each inline icon carries width and height attributes, so a browser
    that sizes SVG differently (Safari) still draws it."""
    html = (ROOT / "custom_components" / "smart_sniffer" / "panel" / "index.html").read_text(encoding="utf-8")
    svgs = re.findall(r"<svg\b[^>]*>", html)
    icons = [t for t in svgs if 'style="position:absolute' not in t and "width=\"0\"" not in t]
    missing = [t for t in icons if " width=" not in t or " height=" not in t]
    assert not missing, missing


@pytest.mark.parametrize(("width", "touch"), [(1280, False), (390, False), (375, True)])
def test_grip_and_chevron_are_centred_on_the_whole_header_row(page, width, touch):
    """The grip and the fold chevron, one group at the left, both centred on
    the whole header row (name line and meta line, and more lines when the
    meta wraps); the chevron still folds and the grip still moves."""
    p = page(width=width, storage={}, touch=touch)
    _sections(p).first.wait_for()
    p.doc.evaluate("""() => { const st = Alpine.$data(document.querySelector('[x-data]'));
        Object.values(st.hostData).forEach((d) => { if (d && d.agent) d.agent.os_name = 'Debian GNU/Linux 12 (bookworm)'; }); }""")
    _set_fs(p, NAS_ID, [40, 85, 97, None])
    rows = _sections(p)
    for i in range(rows.count()):
        r = rows.nth(i)
        row = _box(r.locator(".hh-row"))
        mid = row["y"] + row["height"] / 2
        grip, chev = _box(r.locator(".hh-grip svg")), _box(r.locator(".hh-chev svg"))
        assert abs(grip["y"] + grip["height"] / 2 - mid) <= 1, (i, "grip")
        assert abs(chev["y"] + chev["height"] / 2 - mid) <= 1, (i, "chevron")
        # Grip, then the chevron, a small gap between them.
        gap = chev["x"] - (grip["x"] + grip["width"])
        assert 0 < gap <= 16, gap
        # The name and meta to their right; on a phone the meta under the
        # name, never over it.
        name = _box(r.locator(".hh-name"))
        assert name["x"] > chev["x"] + chev["width"]
        if width < 760:
            meta = r.locator(".hh-meta")
            if meta.inner_text().strip():
                assert _box(meta)["y"] >= name["y"] + name["height"] - 3, (i, "meta under name")
    # A wrapped row is taller than one line: still centred (checked above).
    assert max(_box(rows.nth(i).locator(".hh-row"))["height"] for i in range(rows.count())) > 40
    nas = _section(p, "NAS-01")
    nas.locator(".hh-chev").click()
    assert p.wait(lambda: "folded" not in nas.get_attribute("class"))
    nas.locator(".hh-chev").click()
    assert p.wait(lambda: "folded" in nas.get_attribute("class"))
    assert not p.errors, p.errors
    p.shot(f"r4d-grip-chevron-{width}")


@pytest.mark.parametrize(("width", "touch"), [(1280, False), (390, False), (375, True)])
def test_name_and_meta_are_centred_on_a_tall_header_row(page, width, touch):
    """A row made tall by many shapes keeps its name and meta, as one
    block, centred on the whole row, like the grip and the chevron; a
    normal row looks as before; the shapes stay right-aligned at the top
    and nothing overlaps."""
    p = page(width=width, storage={}, touch=touch)
    _sections(p).first.wait_for()
    _post(p.base, "/fake/control", {"action": "clone", "entry_id": NAS_ID, "count": 30})
    nas, haos = _section(p, "NAS-01"), _section(p, "HAOS")
    assert p.wait(lambda: nas.locator(".tk").count() >= 33)

    def offsets(r):
        row = _box(r.locator(".hh-row"))
        name, meta = _box(r.locator(".hh-name")), _box(r.locator(".hh-meta"))
        top, bottom = min(name["y"], meta["y"]), max(name["y"] + name["height"], meta["y"] + meta["height"])
        return row, name, meta, (top + bottom) / 2 - (row["y"] + row["height"] / 2)

    row_t, name_t, meta_t, off_t = offsets(nas)
    row_n, name_n, meta_n, off_n = offsets(haos)
    assert row_t["height"] > row_n["height"] + 20
    # The block sits where the chevron is: the same offset as on a normal row.
    assert abs(off_t - off_n) <= 1, (off_t, off_n)
    chev = _box(nas.locator(".hh-chev svg"))
    assert abs((chev["y"] + chev["height"] / 2) - (row_t["y"] + row_t["height"] / 2)) <= 1
    if width < 760:
        # A normal phone row as before: the name 9 px and the meta 30 px down.
        assert abs((name_n["y"] - row_n["y"]) - 9) <= 0.5 and abs((meta_n["y"] - row_n["y"]) - 30) <= 0.5
        assert meta_t["y"] >= name_t["y"] + name_t["height"] - 3
    # The shapes at the right, from the top, clear of the name and meta.
    shapes = _box(nas.locator(".hh-shapes"))
    assert abs((shapes["y"] - row_t["y"]) - (13 if width < 760 else 11)) <= 0.5
    for b in (name_t, meta_t):
        assert b["x"] + b["width"] <= shapes["x"] + 0.5
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors
    p.shot(f"r4e-tall-row-{width}")


# ── v1.3: a machine whose SMART Sniffer App was removed ──────────────────

APP_GONE = "The SMART Sniffer App was removed. This machine is no longer updating. Remove it below."
HAOS_ID = "01HAOS0000000000000000000A"
NAS_ID = "01NAS00000000000000000000B"
MAC_ID_V13 = "01MAC00000000000000000000C"
AMBER = "rgb(204, 159, 82)"
LAYOUTS_V13 = {"all": STORAGE_ALL, "machine": {"smart_sniffer.v1.layout": "machine"}}


def _ws_log(p):
    """Every command the page sends on the bridge, by type."""
    log = []

    def on_request(req):
        if req.url.endswith("/fake/ws") and req.method == "POST":
            try:
                log.append(json.loads(req.post_data or "{}").get("type", ""))
            except ValueError:
                pass
    p.page.on("request", on_request)
    return log


def _control(p, action, entry_id, **extra):
    _post(p.base, "/fake/control", {"action": action, "entry_id": entry_id, **extra})


def _gone_board(page, width, layout):
    """HAOS (drives), NAS-01 (drive, pool and filesystem cards, one hidden)
    and STUDIO-MAC (nothing kept: its placeholder card) flagged, then the
    page loaded."""
    p = page(width=width, storage=LAYOUTS_V13[layout])
    if layout == "all":
        p.frame.locator("article.card").first.wait_for()
    else:
        _sections(p).first.wait_for()
    cards = _post(p.base, "/fake/ws", {"type": "smart_sniffer/panel/cards"})["result"]
    nas = next(m for m in cards["machines"] if m["host"]["id"] == NAS_ID)
    fs = next(c["card_id"] for c in nas["data"]["filesystem_cards"])
    _post(p.base, "/fake/ws", {"type": "smart_sniffer/panel/card/hidden", "card_id": fs, "hidden": True})
    _control(p, "no_view", MAC_ID_V13)
    for entry_id in (HAOS_ID, NAS_ID, MAC_ID_V13):
        _control(p, "app_gone", entry_id)
    _reload(p)
    p.frame.locator("article.card").first.wait_for()
    return p, fs


@pytest.mark.parametrize("layout", ["all", "machine"])
@pytest.mark.parametrize("width", [1280, 390])
def test_a_machine_whose_app_was_removed_says_so_on_every_card(page, width, layout):
    p, hidden_fs = _gone_board(page, width, layout)
    for entry_id, least in ((HAOS_ID, 3), (NAS_ID, 4), (MAC_ID_V13, 1)):
        cards = p.frame.locator(f"article.card[data-card^='{entry_id}']")
        assert p.wait(lambda cards=cards, least=least: cards.count() >= least), entry_id
        for i in range(cards.count()):
            card = cards.nth(i)
            foot = card.locator(".c-foot")
            assert "gone" in foot.get_attribute("class")
            seen = foot.locator(".seen")
            assert seen.inner_text().strip() == APP_GONE
            assert seen.locator("svg.late-g use").get_attribute("href") == "#warn"
            assert _rgb(seen) == AMBER
            trash = foot.locator("button.trash")
            assert trash.count() == 1
            sb, tb, fb = _box(seen), _box(trash), _box(foot)
            assert sb["width"] >= fb["width"] - 2  # a line of its own
            assert tb["y"] >= sb["y"] + sb["height"] - 1  # the icons under it
            assert "Not answering, and not seen yet." not in card.inner_text()
        if entry_id == NAS_ID:
            # The hidden filesystem card shows anyway, its message readable.
            hidden = p.frame.locator(f'article.card[data-card="{hidden_fs}"]')
            assert hidden.count() == 1 and "is-hidden" in hidden.get_attribute("class")
            assert hidden.locator(".c-foot .seen").evaluate("(e) => getComputedStyle(e).opacity") == "1"
    if layout == "machine":
        for name in ("HAOS", "NAS-01", "STUDIO-MAC"):
            sec = _section(p, name)
            assert "folded" not in sec.get_attribute("class")  # open on load
            line = sec.locator("p.hh-gone")
            assert line.inner_text().strip() == APP_GONE and _rgb(line) == AMBER
            assert APP_GONE in sec.locator("button.hh .sr").inner_text()
        assert "folded" in _section(p, "BACKUP-PI").get_attribute("class")
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors
    p.shot(f"v130-app-gone-{layout}-{width}")


@pytest.mark.parametrize("width", [1280, 390])
def test_the_removed_apps_machine_goes_whole_from_its_trash(page, width):
    p, _fs = _gone_board(page, width, "all")
    log = _ws_log(p)
    card = p.frame.locator(f"article.card[data-card^='{HAOS_ID}']").first
    trash = card.locator("button.trash")
    # A double click arms, never removes.
    trash.dblclick()
    p.page.wait_for_timeout(700)
    assert "armed" in trash.get_attribute("class")
    assert "smart_sniffer/panel/machine/remove" not in log
    assert trash.get_attribute("aria-label") == "Remove machine? Press again to remove."
    assert trash.locator(".rm-word").inner_text().strip() == "Remove machine?"
    assert card.locator("button.rm-ha").count() == 0  # no Remove here
    assert p.frame.locator("button.rm-ha").count() == 0
    trash.click()
    assert p.wait(lambda: p.frame.locator(f"article.card[data-card^='{HAOS_ID}']").count() == 0)
    assert HAOS_ID not in _state(p.base)["entries"]
    assert "smart_sniffer/panel/machine/remove" in log
    assert not [t for t in log if t.endswith("/card/remove")]
    assert not p.errors, p.errors


def test_no_remove_here_on_any_card_of_a_removed_apps_machine(page):
    p, _fs = _gone_board(page, 1280, "all")
    cards = p.frame.locator(f"article.card[data-card^='{NAS_ID}']")
    for i in range(cards.count()):
        trash = cards.nth(i).locator("button.trash")
        trash.click()
        assert cards.nth(i).locator("button.rm-ha").count() == 0
        assert trash.locator(".rm-word").inner_text().strip() == "Remove machine?"
        p.page.keyboard.press("Escape")
    assert not p.errors, p.errors


def test_fixed_in_repairs_with_the_page_open_the_machine_leaves(page):
    p, _fs = _gone_board(page, 1280, "machine")
    assert _section(p, "HAOS").count() == 1
    _control(p, "repairs_fix", HAOS_ID)
    assert p.wait(lambda: _section(p, "HAOS").count() == 0)
    assert p.frame.locator(f"article.card[data-card^='{HAOS_ID}']").count() == 0
    assert HAOS_ID not in _state(p.base)["entries"]
    assert not p.errors, p.errors


def test_a_cleared_flag_brings_the_usual_footer_back(page):
    p, _fs = _gone_board(page, 1280, "all")
    _control(p, "app_gone", HAOS_ID, gone=False)
    card = p.frame.locator(f"article.card[data-card^='{HAOS_ID}']").first
    assert p.wait(lambda: "gone" not in card.locator(".c-foot").get_attribute("class"))
    assert card.locator("button.trash").count() == 0  # HAOS cards are hidden, never removed
    assert not p.errors, p.errors


# ── v1.3: Settings, Show in sidebar ──────────────────────────────────────

SIDEBAR_HELP = ("Off hides SMART Sniffer from the sidebar for everyone. Monitoring and notifications "
                "keep running. Open it from a SMART Sniffer agent device (Visit) or at /smart-sniffer.")


def _panels(base):
    with urllib.request.urlopen(base + "/fake/panels", timeout=10) as resp:
        return json.loads(resp.read())


def _mark(p):
    """How many times the shell has rebuilt the panel so far."""
    p.v130_rebuilds = p.page.evaluate("window.panelRebuilds")


def _reloaded(p):
    """The shell rebuilt the panel since _mark, and the new page has drawn."""
    if p.page.evaluate("window.panelRebuilds") <= p.v130_rebuilds:
        return False
    try:
        return p.frame.locator("header .versions b").inner_text(timeout=500).strip() != ""
    except Exception:  # noqa: BLE001 - the frame is between two loads
        return False


@pytest.mark.parametrize("width", [1280, 390])
def test_settings_gear_beside_refresh_holds_one_switch(page, width):
    p = page(width=width)
    tools = p.frame.locator(".head-tools")
    gear = tools.locator("button.gear-btn")
    refresh = tools.get_by_role("button", name="Refresh")
    assert gear.get_attribute("aria-label") == "Settings"
    gb, rb = _box(gear), _box(refresh)
    assert abs(gb["y"] - rb["y"]) < 4 and 0 <= gb["x"] - (rb["x"] + rb["width"]) <= 12
    gear.click()
    pop = p.frame.locator(".set-pop[role='dialog']")
    pop.wait_for()
    sw = pop.locator("input[role='switch']")
    assert sw.is_checked() and not sw.is_disabled()
    assert pop.locator(".sw-label").inner_text().strip() == "Show in sidebar"
    assert pop.locator(".set-help").inner_text().strip() == SIDEBAR_HELP
    assert p.wait(lambda: sw.evaluate("(e) => document.activeElement === e"))
    box = _box(pop)
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    p.shot(f"v130-settings-{width}")
    p.page.keyboard.press("Escape")
    assert p.wait(lambda: pop.count() == 0)
    assert p.wait(lambda: gear.evaluate("(e) => document.activeElement === e"))
    assert gear.get_attribute("aria-expanded") == "false"
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_show_in_sidebar_off_reloads_and_comes_back_with_settings_open(page, width):
    p = page(width=width)
    q = page(width=width, reset=False)
    _mark(p)
    _mark(q)
    log = _ws_log(p)
    assert _panels(p.base)["title"] == "SMART Sniffer"
    p.frame.locator("button.gear-btn").click()
    p.frame.locator(".set-pop input[role='switch']").uncheck()
    # Every open page reloads; this one opens Settings again, saved.
    assert p.wait(lambda: _reloaded(p), timeout=12), (_panels(p.base), p.errors, log)
    pop = p.frame.locator(".set-pop[role='dialog']")
    pop.wait_for()
    assert pop.locator(".set-saved").inner_text().strip() == "Saved. The sidebar has changed."
    assert not pop.locator("input[role='switch']").is_checked()
    assert _panels(p.base)["title"] is None
    assert "smart_sniffer/panel/settings/set" in log
    p.shot(f"v130-settings-saved-{width}")
    # The other page just reloads.
    assert q.wait(lambda: _reloaded(q), timeout=12)
    q.frame.locator("article.card").first.wait_for()
    assert q.frame.locator(".set-pop").count() == 0
    # And on again from there.
    q.frame.locator("button.gear-btn").click()
    _mark(q)
    q.frame.locator(".set-pop input[role='switch']").check()
    assert q.wait(lambda: _reloaded(q), timeout=12)
    assert q.frame.locator(".set-pop .set-saved").inner_text().strip() == "Saved. The sidebar has changed."
    assert q.frame.locator(".set-pop input[role='switch']").is_checked()
    assert _panels(p.base)["title"] == "SMART Sniffer"
    # The mark is one-shot: a later reload does not open Settings.
    _reload(p)
    p.frame.locator("article.card").first.wait_for()
    assert p.frame.locator(".set-pop").count() == 0
    assert not p.errors, p.errors
    assert not q.errors, q.errors


def test_a_read_only_store_disables_the_switch(page):
    p = page()
    _post(p.base, "/fake/control", {"action": "read_only"})
    _reload(p)
    p.frame.locator("button.gear-btn").click()
    pop = p.frame.locator(".set-pop[role='dialog']")
    pop.wait_for()
    assert pop.locator("input[role='switch']").is_disabled()
    assert pop.locator("input[role='switch']").is_checked()
    assert "saved by a newer SMART Sniffer" in pop.locator(".set-note").inner_text()
    assert not p.errors, p.errors


# ── v1.3: Add a replica opens a Replica pop-up ───────────────────────────


def _replica_pop(page, width):
    p = page("replica", width=width, storage={"smart_sniffer.v1.layout": "machine"})
    _sections(p).first.wait_for()
    rep = _section(p, "REPLICAS")
    rep.locator("button.hh").click()
    ghost = rep.locator("button.card.ghost-rep")
    ghost.wait_for()
    return p, rep, ghost


@pytest.mark.parametrize("width", [1280, 390])
def test_add_a_replica_opens_a_replica_pop_up_with_no_scan(page, width):
    p, rep, ghost = _replica_pop(page, width)
    log = _ws_log(p)
    ghost.click()
    dialog = p.frame.locator(".rep-dialog[role='dialog']")
    dialog.wait_for()
    assert dialog.get_attribute("aria-modal") == "true"
    assert dialog.locator("#rep-dialog-title").inner_text().strip() == "Add a replica"
    assert p.frame.locator("#rep-dialog-title").count() == 1
    assert dialog.locator(".area-replica .replica-pick label").first.is_visible()
    assert "Shipped with SMART Sniffer" in dialog.inner_text()
    assert p.wait(lambda: dialog.evaluate("(d) => d.contains(document.activeElement)"))
    # The Replica area alone: no Network, no Add by hand, nothing listed
    # or scanned on the network.
    assert dialog.locator(".area-net").count() == 0
    assert p.frame.locator(".ghost-open").count() == 0
    p.page.wait_for_timeout(600)
    assert "smart_sniffer/panel/replica/library" in log
    assert not [t for t in log if "/net/" in t], log
    # Centred at 1280, near the full width at 390; the backdrop covers the page.
    box = _box(dialog)
    if width == 1280:
        assert abs(box["x"] + box["width"] / 2 - 640) <= 2 and box["width"] <= 562
    else:
        assert box["width"] >= width - 32 and box["x"] >= 0 and box["x"] + box["width"] <= width
    back = _box(p.frame.locator(".rep-backdrop"))
    assert back["width"] >= width - 1 and back["height"] >= 800
    # The full + flow's ghost stays in both layouts while it is open.
    assert p.frame.locator("section.plus-row button.mrow-ghost").count() == 1
    p.doc.evaluate("Alpine.$data(document.body).setLayout('all')")
    assert p.wait(lambda: p.frame.locator("button.card.ghost").count() == 1)
    assert dialog.is_visible()
    p.doc.evaluate("Alpine.$data(document.body).setLayout('machine')")
    p.shot(f"v130-replica-pop-{width}")
    # Tab stays inside.
    for _ in range(40):
        p.page.keyboard.press("Tab")
        assert dialog.evaluate("(d) => d.contains(document.activeElement)")
    # Esc closes it; the keyboard is back on Add a replica.
    p.page.keyboard.press("Escape")
    assert p.wait(lambda: dialog.count() == 0)
    assert p.wait(lambda: ghost.evaluate("(g) => document.activeElement === g"))
    assert not p.errors, p.errors


def test_the_backdrop_takes_clicks_and_the_close_button_closes(page):
    p, rep, ghost = _replica_pop(page, 1280)
    ghost.click()
    dialog = p.frame.locator(".rep-dialog")
    dialog.wait_for()
    # A click where the ghost machine row is: the backdrop takes it.
    row = _box(p.frame.locator("section.plus-row button.mrow-ghost"))
    p.page.mouse.click(row["x"] + 10, min(row["y"] + 10, 890))
    assert p.wait(lambda: dialog.count() == 0)
    assert p.frame.locator(".ghost-open").count() == 0
    rep.locator("button.card.ghost-rep").click()
    dialog.wait_for()
    dialog.get_by_role("button", name="Close").click()
    assert p.wait(lambda: dialog.count() == 0)
    assert p.wait(lambda: rep.locator("button.card.ghost-rep").evaluate("(g) => document.activeElement === g"))
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_add_a_file_from_the_replica_pop_up(page, width):
    p, rep, ghost = _replica_pop(page, width)
    # By machine has no machine chip on its cards (v1.4.0): count the cards
    # of the Replicas section.
    before = rep.locator("article.card:not(.ghost)").count()
    ghost.click()
    dialog = p.frame.locator(".rep-dialog")
    row = dialog.locator(".rep-row", has_text="SATA HDD, reallocated sectors").first
    row.wait_for()
    row.locator("input").check()
    dialog.get_by_role("button", name="Add 1").click()
    assert p.wait(lambda: dialog.count() == 0)
    assert p.wait(lambda: rep.locator("article.card:not(.ghost)").count() == before + 1)
    assert "Attention" in p.card("SATA HDD, reallocated sectors").inner_text()
    assert p.wait(lambda: rep.locator("button.card.ghost-rep").evaluate("(g) => document.activeElement === g"))
    assert not p.errors, p.errors


def test_the_replica_pop_up_says_when_the_replica_is_full(page):
    p, rep, ghost = _replica_pop(page, 1280)
    _post(p.base, "/fake/control", {"action": "fill"})
    ghost.click()
    dialog = p.frame.locator(".rep-dialog")
    cap = dialog.locator(".rep-cap")
    cap.wait_for()
    assert cap.inner_text().strip() == "The Replica holds up to 12 drives and 4 pools."
    row = dialog.locator(".rep-row", has_text="SATA HDD, healthy").first
    assert row.locator("input").is_disabled()
    assert not p.errors, p.errors


@pytest.mark.parametrize("layout", ["all", "machine"])
@pytest.mark.parametrize("width", [1280, 390])
def test_the_full_plus_flow_still_lists_and_scans(page, width, layout):
    p = page("replica", width=width, storage=LAYOUTS_V13[layout])
    log = _ws_log(p)
    if layout == "machine":
        _sections(p).first.wait_for()
        p.frame.locator("section.plus-row button.mrow-ghost").click()
    else:
        p.frame.locator("button.card.ghost").click()
    p.frame.locator(".ghost-open .area-net").wait_for()
    p.frame.locator(".ghost-open .area-replica .replica-pick label").first.wait_for()
    assert p.wait(lambda: "smart_sniffer/panel/net/list" in log)
    assert p.wait(lambda: "smart_sniffer/panel/net/scan" in log)
    assert p.frame.locator(".rep-dialog").count() == 0
    # The Replica pop-up cannot open meanwhile: its ghost is not there.
    assert p.frame.locator("button.card.ghost-rep").count() == 0
    assert not p.errors, p.errors


# ── v1.3.1: mount names that can be told apart ───────────────────────────

NAS_V131 = "01NAS00000000000000000000B"


def _mounts(p, mounts, layout):
    _post(p.base, "/fake/control", {"action": "mounts", "entry_id": NAS_V131, "mounts": mounts})
    if layout == "machine":
        sec = _section(p, "NAS-01")
        if "folded" in (sec.get_attribute("class") or ""):
            sec.locator("button.hh").click()
    want = {m["mountpoint"] for m in mounts}
    rows = p.frame.locator(f'article.card[data-card^="{NAS_V131}"] .sp-mount')
    assert p.wait(lambda: want <= set(_shown(rows))), _shown(rows)
    p.page.wait_for_timeout(300)
    return rows


def _shown(rows):
    """Full path -> the label the row shows, for every disk space row (read
    at once, so a redraw cannot fall between two reads)."""
    pairs = rows.evaluate_all("(es) => es.map((e) => [e.getAttribute('title'), e.textContent.trim()])")
    return dict(pairs)


def _no_overflow(p, rows, width):
    boxes = rows.evaluate_all("(es) => es.map((e) => [e.getAttribute('title'), e.scrollWidth, e.clientWidth])")
    for title, scroll, client in boxes:
        assert scroll <= client, (title, scroll, client)
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width


def _v131_page(page, width, layout):
    p = page(width=width, storage=LAYOUTS_V13[layout])
    if layout == "machine":
        _sections(p).first.wait_for()
    else:
        p.frame.locator("article.card").first.wait_for()
    return p


@pytest.mark.parametrize("layout", ["all", "machine"])
@pytest.mark.parametrize("width", [1280, 390])
def test_mac_volumes_show_their_own_names(page, width, layout):
    p = _v131_page(page, width, layout)
    rows = _mounts(p, [{"mountpoint": "/Volumes/Backup", "on_drive": True, "use_percent": 94},
                       {"mountpoint": "/Volumes/Media", "on_drive": True, "use_percent": 94},
                       {"mountpoint": "/Volumes/Archive", "use_percent": 40}], layout)
    shown = _shown(rows)
    assert shown["/Volumes/Backup"] == "Backup" and shown["/Volumes/Media"] == "Media"
    assert shown["/Volumes/Archive"] == "Archive"
    # The two rows on the drive card both keep their Disk Usage link.
    drive_rows = p.frame.locator(f'article.card[data-card^="{NAS_V131}"] .space.linked .sp-row')
    assert drive_rows.count() >= 2
    assert drive_rows.locator("a.sp-exit").count() == drive_rows.count()
    # The filesystem card's own title keeps the full path.
    fs_card = p.frame.locator(f'article.card[data-card="{NAS_V131}|fs:fs-m2"]')
    assert fs_card.locator("h3.c-title").inner_text().strip() == "/Volumes/Archive"
    _no_overflow(p, rows, width)
    assert not p.errors, p.errors
    p.shot(f"v131-volumes-{layout}-{width}")


@pytest.mark.parametrize("layout", ["all", "machine"])
@pytest.mark.parametrize("width", [1280, 390])
def test_same_last_names_take_parent_segments(page, width, layout):
    p = _v131_page(page, width, layout)
    rows = _mounts(p, [{"mountpoint": "/disk1/Data", "on_drive": True},
                       {"mountpoint": "/disk2/Data"},
                       {"mountpoint": "/mnt/data"},
                       {"mountpoint": "/"},
                       {"mountpoint": "/home", "on_drive": True}], layout)
    shown = _shown(rows)
    assert shown["/disk1/Data"] == "disk1/Data" and shown["/disk2/Data"] == "disk2/Data"
    assert shown["/mnt/data"] == "data" and shown["/"] == "/" and shown["/home"] == "home"
    _no_overflow(p, rows, width)
    assert not p.errors, p.errors


@pytest.mark.parametrize("layout", ["all", "machine"])
@pytest.mark.parametrize("width", [1280, 390])
def test_windows_drives_stay_and_long_names_are_cut_in_the_middle(page, width, layout):
    p = _v131_page(page, width, layout)
    long = "/Volumes/A very long volume name for testing"
    rows = _mounts(p, [{"mountpoint": "C:\\", "on_drive": True}, {"mountpoint": "D:\\"},
                       {"mountpoint": long, "on_drive": True}], layout)
    shown = _shown(rows)
    assert shown["C:\\"] == "C:\\" and shown["D:\\"] == "D:\\"
    cut = shown[long]
    assert "\u2026" in cut and not cut.endswith("\u2026") and not cut.startswith("\u2026")
    assert cut.startswith("A ver") and cut.endswith("ting") and len(cut) <= 10
    _no_overflow(p, rows, width)
    p.shot(f"v131-long-{layout}-{width}")
    assert not p.errors, p.errors


def test_a_tap_on_a_name_shows_the_full_path_on_a_phone(page):
    p = page(width=390, touch=True)
    p.frame.locator("article.card").first.wait_for()
    _mounts(p, [{"mountpoint": "/Volumes/A very long volume name for testing", "on_drive": True},
                {"mountpoint": "/Volumes/Backup", "on_drive": True}], "all")
    row = p.frame.locator(f'article.card[data-card^="{NAS_V131}"] '
                          '.sp-mount[title="/Volumes/A very long volume name for testing"]')
    row.tap()
    pop = p.frame.locator(".numpop")
    pop.wait_for()
    assert pop.locator(".cp-v").inner_text().strip() == "/Volumes/A very long volume name for testing"
    box = _box(pop)
    assert box["x"] >= 0 and box["x"] + box["width"] <= 390
    p.shot("v131-tap-390")
    # Details lists every path in full too.
    card = p.frame.locator(f'article.card[data-card^="{NAS_V131}"]').filter(has=p.frame.locator(".space.linked")).first
    p.frame.locator("body").tap(position={"x": 5, "y": 5})
    card.locator("button.chev").tap()
    lines = card.locator(".fs-line .mono").all_inner_texts()
    assert "/Volumes/A very long volume name for testing" in lines and "/Volumes/Backup" in lines
    assert not p.errors, p.errors


def test_the_full_path_is_the_hover_title_and_keyboard_opens_it(page):
    p = page()
    p.frame.locator("article.card").first.wait_for()
    _mounts(p, [{"mountpoint": "/Volumes/Backup", "on_drive": True},
                {"mountpoint": "/Volumes/Media", "on_drive": True}], "all")
    row = p.frame.locator(f'article.card[data-card^="{NAS_V131}"] .sp-mount[title="/Volumes/Backup"]')
    assert row.inner_text().strip() == "Backup"
    row.focus()
    p.page.keyboard.press("Enter")
    pop = p.frame.locator(".numpop")
    pop.wait_for()
    assert pop.locator(".cp-v").inner_text().strip() == row.get_attribute("title")
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_the_mac_volumes_replica_shows_names_that_differ(page, width):
    """tests/fixtures/replica/mac-volumes.json, uploaded and added: the case
    from the owner's screenshot (two /Volumes rows at 94%) as a Replica."""
    p = page(width=width)
    _open_plus(p)
    p.frame.locator(".ghost-open input[type=file]").set_input_files(
        str(ROOT / "tests" / "fixtures" / "replica" / "mac-volumes.json"))
    row = _rep_row(p, "Mac SSD, several volumes")
    row.wait_for()
    assert row.locator("input").is_checked()
    p.frame.get_by_role("button", name=re.compile(r"^Add \d")).click()
    card = p.frame.locator("article.card", has_text="APPLE SSD AP0512Q").first
    card.wait_for()
    rows = card.locator(".sp-mount")
    # v1.4.0: every volume has its row; nothing hides behind "and N more".
    assert p.wait(lambda: rows.count() == 5), card.inner_text()
    shown = _shown(rows)
    assert shown["/Volumes/Backup"] == "Backup" and shown["/Volumes/Media"] == "Media"
    cut = shown["/Volumes/Photo Library 2019 to 2026"]
    assert "…" in cut and cut.startswith("Photo") and cut.endswith("2026")
    assert " more" not in card.locator(".space").inner_text()
    _all_inside(card, card.locator(".sp-row"))
    _no_overflow(p, rows, width)
    card.locator("button.chev").click()
    lines = card.locator(".fs-line .mono").all_inner_texts()
    assert "/Volumes/disk1/Data" in lines and "/Volumes/disk2/Data" in lines
    assert not p.errors, p.errors
    p.shot(f"v131-mac-replica-{width}")


# ── v1.3.1: why a machine is not answering ───────────────────────────────

REASONS_V131 = {
    "timeout": "Host didn't reply in time",
    "refused": "Host up, agent not answering",
    "unreachable": "Host not reachable",
    "dns": "Host name not found",
    "auth": "Agent rejected the password",
    "other": "Couldn't read the agent",
}
ERROR_V131 = ("ClientConnectorError: Cannot connect to host 10.0.10.21:9099 ssl:default "
              "[Connect call failed ('10.0.10.21', 9099)]")
AMBER = "rgb(204, 159, 82)"


def _fail(p, entry_id, reason, since_seconds=0, error=ERROR_V131):
    _post(p.base, "/fake/control", {"action": "fail", "entry_id": entry_id, "reason": reason,
                                    "error": error, "since_seconds": since_seconds})


def _open_nas(p, layout):
    if layout == "machine":
        sec = _section(p, "NAS-01")
        if "folded" in (sec.get_attribute("class") or ""):
            sec.locator("button.hh").click()
    return p.frame.locator(f'article.card[data-card^="{NAS_V131}"]')


def _foot_fits(p, cards, width):
    """Every footer: the reason and the icons do not overlap, the reason
    takes at most two lines, and nothing runs off the card."""
    out = cards.evaluate_all("""(cs) => cs.map((c) => {
        const seen = c.querySelector('.c-foot .seen').getBoundingClientRect();
        const icons = c.querySelector('.c-foot .icons');
        const ib = icons ? icons.getBoundingClientRect() : null;
        const line = parseFloat(getComputedStyle(c.querySelector('.c-foot .seen')).lineHeight) || 13;
        return { right: seen.right, left: ib && ib.width ? ib.left : null, lines: Math.round(seen.height / line),
                 card: c.getBoundingClientRect().right, h: seen.height, line };
    })""")
    for box in out:
        if box["left"] is not None:
            assert box["right"] <= box["left"] - 4, box
        assert box["right"] <= box["card"], box
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    return out


@pytest.mark.parametrize("layout", ["all", "machine"])
@pytest.mark.parametrize("width", [1280, 390])
def test_under_a_day_the_footer_says_how_long_and_why(page, width, layout):
    """Under a day: the warning icon, how long, and the reason in plain
    words, for each reason; no "Last seen"."""
    p = _v131_page(page, width, layout)
    _age(p, NAS_ID, 12 * 60 + 5)
    cards = _open_nas(p, layout)
    cards.first.wait_for()
    for reason, text in REASONS_V131.items():
        _fail(p, NAS_ID, reason, since_seconds=12 * 60)
        seen = cards.first.locator(".c-foot .seen")
        assert p.wait(lambda: seen.inner_text().strip() == f"12 min: {text}"), (reason, seen.inner_text())
        assert seen.locator("svg.late-g").count() == 1
        assert "Last seen" not in seen.inner_text()
        assert _rgb(seen) == AMBER
        assert seen.get_attribute("title").startswith("Not answering since ")
        for t in cards.locator(".c-foot .seen").all_inner_texts():
            assert t.strip() == f"12 min: {text}", (reason, t)
        fits = _foot_fits(p, cards, width)
        assert max(f["lines"] for f in fits) <= 2, (reason, fits)
        p.shot(f"v131-foot-{reason}-{layout}-{width}")
    assert not p.errors, p.errors


@pytest.mark.parametrize("width", [1280, 390])
def test_hours_and_a_machine_never_read_this_run(page, width):
    p = page(width=width)
    p.card("NAS-01").wait_for()
    _age(p, NAS_ID, 3 * 3600 + 120)
    _fail(p, NAS_ID, "timeout", since_seconds=3 * 3600)
    seen = p.card("NAS-01").locator(".c-foot .seen")
    assert p.wait(lambda: seen.inner_text().strip() == "3 h: Host didn't reply in time"), seen.inner_text()
    # Home Assistant restarted since the last answer: the run of failures
    # began again, the time counts from the last answer (3 h, not 1 min).
    _fail(p, NAS_ID, "timeout", since_seconds=60)
    p.page.wait_for_timeout(300)
    assert seen.inner_text().strip() == "3 h: Host didn't reply in time"
    assert not p.errors, p.errors


@pytest.mark.parametrize("layout", ["all", "machine"])
@pytest.mark.parametrize("width", [1280, 390])
def test_over_a_day_the_as_of_date_is_amber_and_the_footer_says_why(page, width, layout):
    p = _v131_page(page, width, layout)
    _age(p, NAS_ID, 2 * 86400 + 600)
    _fail(p, NAS_ID, "refused", since_seconds=2 * 86400 + 500)
    cards = _open_nas(p, layout)
    assert p.wait(lambda: cards.count() > 0 and cards.count() == p.frame.locator(
        f'article.card.stale-2[data-card^="{NAS_V131}"]').count())
    boxes = 0
    for i in range(cards.count()):
        card = cards.nth(i)
        seen = card.locator(".c-foot .seen")
        assert seen.inner_text().strip() == REASONS_V131["refused"]
        assert seen.locator("svg.late-g").count() == 1 and _rgb(seen) == AMBER
        if card.locator(".hbox .h-asof").count():
            asof = card.locator(".hbox .h-asof")
            assert re.match(r"as of \w{3} \d{1,2} \w{3}, \d{2}:\d{2}$", asof.inner_text())
            assert _rgb(asof) == AMBER
            boxes += 1
    assert boxes
    fits = _foot_fits(p, cards, width)
    assert max(f["lines"] for f in fits) <= 2, fits
    assert not p.errors, p.errors
    p.shot(f"v131-over-day-{layout}-{width}")


@pytest.mark.parametrize("width", [1280, 390])
def test_the_footer_opens_since_when_the_error_and_the_address(page, width):
    touch = width == 390
    p = page(width=width, touch=touch)
    p.card("NAS-01").wait_for()
    _clip(p)
    _age(p, NAS_ID, 40 * 60)
    _fail(p, NAS_ID, "refused", since_seconds=39 * 60)
    seen = p.card("NAS-01").locator(".c-foot .seen")
    assert p.wait(lambda: "Host up" in seen.inner_text())
    title = seen.get_attribute("title")
    if touch:
        seen.tap()
    else:
        seen.hover()
        seen.click()
    pop = p.frame.locator(".numpop")
    pop.wait_for()
    lines = pop.locator(".cp-v").inner_text().strip().split("\n")
    assert len(lines) == 3, lines
    assert re.match(r"Not answering since \w{3} \d{1,2} \w{3}, \d{2}:\d{2}$", lines[0]), lines
    assert lines[1] == f"Last error: {ERROR_V131}"
    assert re.match(r"^[\w.-]+:\d+$", lines[2]), lines
    assert "\n".join(lines) == title
    box = pop.evaluate("e => e.getBoundingClientRect().toJSON()")
    assert box["left"] >= 0 and box["right"] <= width, box
    pop.locator("button.copy").click()
    assert p.wait(lambda: pop.locator(".copied").is_visible())
    assert p.page.evaluate("navigator.clipboard.readText()") == title
    p.shot(f"v131-foot-pop-{width}")
    # The keyboard opens it too.
    p.frame.locator("body").click(position={"x": 2, "y": 2}) if not touch else \
        p.frame.locator("body").tap(position={"x": 2, "y": 2})
    assert p.wait(lambda: pop.count() == 0)
    seen.focus()
    p.page.keyboard.press("Enter")
    pop.wait_for()
    assert not p.errors, p.errors


def test_answering_again_brings_back_last_seen(page):
    p = page()
    p.card("NAS-01").wait_for()
    _age(p, NAS_ID, 600)
    _fail(p, NAS_ID, "dns", since_seconds=605)
    seen = p.card("NAS-01").locator(".c-foot .seen")
    assert p.wait(lambda: seen.inner_text().strip() == "10 min: Host name not found")
    _post(p.base, "/fake/control", {"action": "fail", "entry_id": NAS_ID})
    _post(p.base, "/fake/control", {"action": "up", "entry_id": NAS_ID})
    assert p.wait(lambda: seen.inner_text().startswith("Last seen"))
    assert seen.get_attribute("title") is None and seen.get_attribute("role") is None
    assert not p.errors, p.errors


def test_a_disabled_machine_says_so(page):
    p = page()
    p.card("NAS-01").wait_for()
    _post(p.base, "/fake/control", {"action": "disable", "entry_id": NAS_ID})
    seen = p.card("NAS-01").locator(".c-foot .seen")
    assert p.wait(lambda: "Disabled in Home Assistant" in seen.inner_text()), seen.inner_text()
    assert not p.errors, p.errors


# ── v1.3.1: long device paths ─────────────────────────────────────────────

MAC_PATH = ("IOService:/AppleARMPE/arm-io@10F00000/AppleT810xIO/ans@8E00000/AppleASCWrapV4/"
            "iop-ans-nub/RTBuddy(ANS2)/RTBuddyService/AppleANS3NVMeController/NS_01@1")


@pytest.mark.parametrize("layout", ["all", "machine"])
@pytest.mark.parametrize("width", [1280, 390])
def test_a_long_device_path_is_cut_in_the_middle_on_one_line(page, width, layout):
    p = _v131_page(page, width, layout)
    _post(p.base, "/fake/control", {"action": "device_path", "entry_id": NAS_ID, "path": MAC_PATH})
    cards = _open_nas(p, layout)
    part = p.frame.locator(f'article.card[data-card^="{NAS_V131}"] .c-where .w-path')
    assert p.wait(lambda: part.count() == 1)
    text = part.inner_text().strip()
    assert "…" in text and text.startswith("IOService:/") and text.endswith("NS_01@1"), text
    assert len(text) <= 26
    assert part.get_attribute("title") == MAC_PATH
    assert part.get_attribute("role") == "button"
    m = part.evaluate("""(e) => ({ h: e.getBoundingClientRect().height, line: parseFloat(getComputedStyle(e).lineHeight)
                                   || parseFloat(getComputedStyle(e).fontSize) * 1.4,
                                   sw: e.scrollWidth, cw: e.clientWidth,
                                   right: e.getBoundingClientRect().right,
                                   card: e.closest('article.card').getBoundingClientRect().right })""")
    assert m["h"] < m["line"] * 1.6, m
    assert m["right"] <= m["card"], m
    # Short paths stay as they are.
    short = cards.locator(".c-where span:not(.w-path)").all_inner_texts()
    assert all("…" not in s for s in short)
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors
    p.shot(f"v131-path-{layout}-{width}")


@pytest.mark.parametrize("width", [1280, 390])
def test_a_tap_or_click_on_the_path_shows_it_whole_with_copy(page, width):
    touch = width == 390
    p = page(width=width, touch=touch)
    p.card("NAS-01").wait_for()
    _clip(p)
    _post(p.base, "/fake/control", {"action": "device_path", "entry_id": NAS_ID, "path": MAC_PATH})
    part = p.frame.locator(f'article.card[data-card^="{NAS_V131}"] .c-where .w-path')
    assert p.wait(lambda: part.count() == 1)
    part.tap() if touch else part.click()
    pop = p.frame.locator(".numpop")
    pop.wait_for()
    assert pop.locator(".cp-v").text_content() == MAC_PATH
    box = pop.evaluate("e => e.getBoundingClientRect().toJSON()")
    assert box["left"] >= 0 and box["right"] <= width, box
    pop.locator("button.copy").click()
    assert p.wait(lambda: pop.locator(".copied").is_visible())
    assert p.page.evaluate("navigator.clipboard.readText()") == MAC_PATH
    assert not p.errors, p.errors


# ── v1.4.0: By machine shows no machine chip on its cards (item 24, N3) ──────


def _open_all_sections(p):
    for i in range(_sections(p).count()):
        sec = _sections(p).nth(i)
        if "folded" in (sec.get_attribute("class") or ""):
            sec.locator("button.hh").click()


@pytest.mark.parametrize("width", [1280, 390])
def test_by_machine_cards_have_no_machine_chip(page, width):
    p = page(width=width, storage=LAYOUTS_V13["machine"])
    _sections(p).first.wait_for()
    _open_all_sections(p)
    cards = p.frame.locator("article.card:not(.ghost)")
    assert p.wait(lambda: cards.count() > 4)
    assert p.frame.locator("article.card .pill").count() == 0
    # The field agents' machine cards (not answering, waiting for a password)
    # have none either (N3).
    kinds = cards.evaluate_all("(cs) => cs.map((c) => c.className)")
    assert any("machine" in k for k in kinds), kinds
    # The device link stays, and at 390 px the title and the link icon keep
    # one line.
    links = p.frame.locator("article.card .exit-slot .exit")
    assert links.count() > 0
    for i in range(min(links.count(), 6)):
        card = links.nth(i).locator("xpath=ancestor::article[1]")
        title = card.locator("h3.c-title").bounding_box()
        icon = links.nth(i).bounding_box()
        line = card.locator("h3.c-title").evaluate("(e) => parseFloat(getComputedStyle(e).lineHeight) || 20")
        assert icon["y"] < title["y"] + line, (title, icon)
        assert icon["x"] + icon["width"] <= width
    # Each card still names its machine to a screen reader.
    labels = cards.evaluate_all("(cs) => cs.map((c) => c.getAttribute('aria-label'))")
    assert all(label and ", " in label for label in labels)
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    assert not p.errors, p.errors
    p.shot(f"v140-by-machine-{width}")


@pytest.mark.parametrize("width", [1280, 390])
def test_all_devices_keeps_one_chip_per_card(page, width):
    p = page(width=width, storage=LAYOUTS_V13["all"])
    cards = p.frame.locator("article.card:not(.ghost)")
    cards.first.wait_for()
    assert p.wait(lambda: cards.count() > 4)
    counts = cards.evaluate_all("(cs) => cs.map((c) => c.querySelectorAll('.pill').length)")
    assert counts and all(n == 1 for n in counts), counts
    assert not p.errors, p.errors


def test_the_section_header_renames_the_machine(page):
    p = page(storage=LAYOUTS_V13["machine"])
    _sections(p).first.wait_for()
    sec = _section(p, "NAS-01")
    sec.locator(".hh-name").click()
    field = p.frame.locator("section[data-machine='%s'] input.hh-name-in" % NAS_ID)
    field.wait_for()
    field.press("Escape")
    assert p.wait(lambda: field.count() == 0)
    sec.locator(".hh-name").focus()
    p.page.keyboard.press("Enter")
    field.wait_for()
    field.fill("GARAGE")
    field.press("Enter")
    assert p.wait(lambda: _section(p, "GARAGE").count() == 1)
    assert not p.errors, p.errors


def test_switching_to_by_machine_finishes_a_pill_rename(page):
    p = page(storage=LAYOUTS_V13["all"])
    card = p.card("NAS-01")
    pill = card.locator(".pill.pill-ed").first
    pill.click()
    box = card.locator(".pill-edit input")
    box.wait_for()
    box.fill("ATTIC")
    p.frame.get_by_role("button", name="By machine").click()
    assert p.wait(lambda: p.frame.locator(".pill-edit input").count() == 0)
    assert p.wait(lambda: _section(p, "ATTIC").count() == 1)
    assert not p.errors, p.errors


def test_a_stale_cards_footer_is_unchanged_by_machine(page):
    p = page(storage=LAYOUTS_V13["machine"])
    _sections(p).first.wait_for()
    sec = _section(p, "STUDIO-MAC")
    sec.locator("button.hh").click()
    seen = sec.locator("article.card .c-foot .seen").first
    seen.wait_for()
    assert "3 h: Not answering" in seen.inner_text()
    assert seen.locator("svg.late-g").count() == 1
    assert not p.errors, p.errors


# ── v1.4.0: an NVMe temperature warning (#78) ───────────────────────────────


def test_an_nvme_temperature_warning_is_a_maybe_with_a_warn_row(page):
    p = page()
    p.card("NAS-01").wait_for()
    _post(p.base, "/fake/control", {"action": "drive", "entry_id": NAS_ID,
                                    "fixture": "v140/agent_samsung980_temp.json"})
    card = p.card("Samsung SSD 980 1TB")
    card.locator(".hbox").wait_for()
    assert "maybe" in (card.locator(".hbox").get_attribute("class") or "")
    row = card.locator(".pw-row", has_text="Critical warning").first
    row.wait_for()
    assert "warn" in (row.get_attribute("class") or "")
    assert "crit" not in (row.get_attribute("class") or "")
    assert "FAILED" not in card.inner_text()
    assert not p.errors, p.errors


# ── v1.4.0 fix round: the Health FAILED badge follows the Health entity ─────


def test_a_held_critical_temperature_is_a_yes_without_the_failed_badge(page):
    # 0x02 with time past the critical limit, held: smartctl says FAILED,
    # the Health entity says OK, and so does the card.
    p = page()
    p.card("NAS-01").wait_for()
    _post(p.base, "/fake/control", {"action": "drive", "entry_id": NAS_ID,
                                    "fixture": "v140/agent_samsung980_temp_critical.json"})
    card = p.card("Samsung SSD 980 1TB")
    card.locator(".hbox").wait_for()
    assert "attention" in (card.locator(".hbox").get_attribute("class") or "")
    assert card.locator(".h-fail").count() == 0
    assert "FAILED" not in card.inner_text()
    assert not p.errors, p.errors


def test_a_reliability_warning_keeps_the_failed_badge(page):
    p = page()
    p.card("NAS-01").wait_for()
    _post(p.base, "/fake/control", {"action": "drive", "entry_id": NAS_ID,
                                    "fixture": "v140/agent_samsung980_reliability.json"})
    card = p.card("Samsung SSD 980 1TB")
    card.locator(".hbox").wait_for()
    assert "attention" in (card.locator(".hbox").get_attribute("class") or "")
    assert p.wait(lambda: card.locator(".h-fail").count() == 1)
    assert "FAILED" in card.locator(".h-fail").inner_text()
    assert not p.errors, p.errors



# ── v1.4.0: cards show every disk space row and every problem ───────────────


def _all_inside(card, items):
    """Every item is drawn (has a box), and sits inside its card."""
    c = card.bounding_box()
    boxes = items.evaluate_all("(es) => es.map((e) => e.getBoundingClientRect().toJSON())")
    assert boxes
    for b in boxes:
        assert b["width"] > 0 and b["height"] > 0, b
        assert b["left"] >= c["x"] - 0.5 and b["right"] <= c["x"] + c["width"] + 0.5, (b, c)
        assert b["top"] >= c["y"] - 0.5 and b["bottom"] <= c["y"] + c["height"] + 0.5, (b, c)


def _footer_and_icons_in_place(card):
    """The footer ends the card, and the title line keeps its link icon."""
    c = card.bounding_box()
    foot = card.locator(".c-foot").bounding_box()
    assert foot is not None and abs((foot["y"] + foot["height"]) - (c["y"] + c["height"])) < 16, (foot, c)
    icon = card.locator(".exit-slot .exit")
    if icon.count():
        title = card.locator("h3.c-title").bounding_box()
        b = icon.first.bounding_box()
        assert b["x"] + b["width"] <= c["x"] + c["width"]
        assert b["y"] < title["y"] + title["height"], (b, title)


MANY_MOUNTS = [
    {"mountpoint": "/", "on_drive": True, "use_percent": 41},
    {"mountpoint": "/home", "on_drive": True, "use_percent": 63},
    {"mountpoint": "/var/lib/docker", "on_drive": True, "use_percent": 82},
    {"mountpoint": "/Volumes/Backup", "on_drive": True, "use_percent": 94},
    {"mountpoint": "/Volumes/Media", "on_drive": True, "use_percent": 91},
    {"mountpoint": "/Volumes/Photo Library 2019 to 2026", "on_drive": True, "use_percent": 77},
    {"mountpoint": "/srv/archive/old-projects", "on_drive": True, "use_percent": 12},
    {"mountpoint": "/mnt/scratch", "on_drive": True, "use_percent": 99},
    {"mountpoint": "/boot/efi", "on_drive": True, "use_percent": 5},
]


@pytest.mark.parametrize("layout", ["all", "machine"])
@pytest.mark.parametrize("width", [1280, 390])
def test_a_drive_card_shows_every_disk_space_row(page, width, layout):
    p = _v131_page(page, width, layout)
    rows = _mounts(p, MANY_MOUNTS, layout)
    assert set(_shown(rows)) == {m["mountpoint"] for m in MANY_MOUNTS}
    card = p.frame.locator(f'article.card[data-card^="{NAS_V131}"]', has=p.frame.locator(".space .sp-row")).first
    assert card.locator(".sp-row").count() == len(MANY_MOUNTS)
    assert card.locator(".sp-more").count() == 0 and " more" not in card.locator(".space").inner_text()
    # Each row keeps its Disk Usage link.
    assert card.locator(".sp-row a.sp-exit").count() == len(MANY_MOUNTS)
    _all_inside(card, card.locator(".sp-row"))
    _all_inside(card, card.locator(".sp-row a.sp-exit"))
    _footer_and_icons_in_place(card)
    _no_overflow(p, rows, width)
    assert not p.errors, p.errors
    p.shot(f"v140-every-mount-{layout}-{width}")


MANY_PROBLEMS = ["Reallocated sectors", "Pending sectors", "Offline uncorrectable", "Reported uncorrectable",
                 "Command timeout", "Reallocated events", "Spin retries"]


@pytest.mark.parametrize("layout", ["all", "machine"])
@pytest.mark.parametrize("width", [1280, 390])
def test_a_card_needing_attention_shows_every_problem(page, width, layout):
    p = _v131_page(page, width, layout)
    _post(p.base, "/fake/control", {"action": "drive", "entry_id": NAS_ID,
                                    "fixture": "v140/agent_ata_many_problems.json"})
    if layout == "machine":
        sec = _section(p, "NAS-01")
        sec.wait_for()
        if "folded" in (sec.get_attribute("class") or ""):
            sec.locator("button.hh").click()
    card = p.frame.locator("article.card", has_text="FIXTURE MANY PROBLEMS HDD").first
    card.wait_for()
    rows = card.locator(".hbox .pw-row")
    assert p.wait(lambda: rows.count() == len(MANY_PROBLEMS))
    assert [t.strip() for t in rows.locator(".lb").all_inner_texts()] == MANY_PROBLEMS
    assert card.locator(".pw-more").count() == 0 and " more" not in card.locator(".hbox").inner_text()
    _all_inside(card, rows)
    widths = rows.evaluate_all("(es) => es.map((e) => [e.scrollWidth, e.clientWidth])")
    assert all(sw <= cw for sw, cw in widths), widths
    _footer_and_icons_in_place(card)
    assert p.doc.evaluate("document.documentElement.scrollWidth") <= width
    # Details still opens in place of the rows, and closes back to all of them.
    card.locator("button.chev").click()
    card.locator(".hbox .details").wait_for()
    assert rows.count() == 0
    card.locator("button.chev").click()
    assert p.wait(lambda: rows.count() == len(MANY_PROBLEMS))
    assert not p.errors, p.errors
    p.shot(f"v140-every-problem-{layout}-{width}")
