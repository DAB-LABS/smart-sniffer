"""Checks on the translation files behind the options flow.

These strings are rendered by the Home Assistant frontend, which the test suite
cannot run. The frontend fills {placeholders} in some render slots and not in
others, and which slots it fills depends on the release. A placeholder in a slot
that is not filled does not show its braces: formatjs throws, the heading renders
as "Translation [formatjs Error: MISSING_VALUE] ...", and an error is written to
the Home Assistant log on every render.

So the property is: for the minimum version this integration declares in
hacs.json, no string sits in a slot that version does not fill. Lower the floor
and these tests start failing on their own.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
from pathlib import Path

import pytest

_COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "smart_sniffer"
_PLACEHOLDER = re.compile(r"\{([a-z0-9_]+)\}")

# hassfest's own URL rule, from script/hassfest/translations.py.
_URL = re.compile(
    r"(((ftp|ftps|scp|http|https|mqtt|mqtts|socket|socks5):\/\/|www\.)"
    r"[a-z0-9]+([\-\.]{1}[a-z0-9]+)*\.[a-z]{2,5}(:[0-9]{1,5})?(\/.*)?)",
    re.IGNORECASE,
)

# First Home Assistant release whose frontend passes description_placeholders
# into each slot. Read from src/dialogs/config-flow/show-dialog-options-flow.ts
# and show-dialog-config-flow.ts in home-assistant/frontend.
#
#   menu_title   renderMenuHeader. Never filled, 20241002.0 through current dev.
#   section_*    renderShowFormStepFieldLabel / FieldHelper, "expandable" branch.
#   field_label  renderShowFormStepFieldLabel, data.<field> and
#                sections.<id>.data.<field>.
#                All three were first filled in frontend 20250430.0, the 2025.5
#                beta. HA 2025.5.0 ships 20250507.0; 2025.4.x ships 20250401.0.
#   always       Step title and description, menu description and options,
#                data_description (nested or not), errors, aborts. Filled at
#                20240103.3, which is what HA 2024.1.0 ships, and every release
#                since.
_NEVER = None
_ALWAYS = (0, 0, 0)
_FILLED_FROM = {
    "menu_title": _NEVER,
    "section_name": (2025, 5, 0),
    "section_description": (2025, 5, 0),
    "field_label": (2025, 5, 0),
    "always": _ALWAYS,
}

# Below this release a field with no data.<field> translation renders with a
# blank label. The "|| field.name" fallback in renderShowFormStepFieldLabel
# arrived in frontend 20240828.0; HA 2024.9.0 ships 20240904.0 and 2024.8.3
# ships 20240809.0. At 20240103.3 a missing key localizes to "".
_LABEL_FALLBACK_FROM = (2024, 9, 0)

# section() options forms first render in frontend 20240904.0 (HA 2024.9).
_SECTIONS_FROM = (2024, 9, 0)


def _load_module(name: str, path: Path):
    """Import a module of the integration by path. The package __init__ imports
    Home Assistant, which the tier 1 suite does not have."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load(relative: str) -> dict:
    with (_COMPONENT / relative).open(encoding="utf-8") as handle:
        return json.load(handle)


def _floor() -> tuple[int, ...]:
    declared = json.loads((_COMPONENT.parents[1] / "hacs.json").read_text())
    return tuple(int(part) for part in declared["homeassistant"].split("."))


def _walk(node, path=()):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _walk(value, (*path, key))
    elif isinstance(node, str):
        yield path, node


def _slot(step: dict, rest: tuple[str, ...]) -> str:
    if rest == ("title",) and "menu_options" in step:
        return "menu_title"
    if len(rest) == 3 and rest[0] == "sections" and rest[2] == "name":
        return "section_name"
    if len(rest) == 3 and rest[0] == "sections" and rest[2] == "description":
        return "section_description"
    if rest[0] == "data" or (rest[0] == "sections" and rest[2] == "data"):
        return "field_label"
    return "always"


def _unfilled(strings: dict, floor: tuple[int, ...]) -> list[str]:
    """Every string carrying a placeholder in a slot `floor` does not fill."""
    found = []
    for flow in ("config", "options"):
        for step_id, step in strings.get(flow, {}).get("step", {}).items():
            for rest, text in _walk(step):
                since = _FILLED_FROM[_slot(step, rest)]
                if _PLACEHOLDER.search(text) and (since is _NEVER or since > floor):
                    found.append(".".join((flow, "step", step_id, *rest)))
    return found


def test_strings_and_english_translation_are_identical():
    """Home Assistant reads translations/en.json at runtime, not strings.json.
    A change made to one and not the other ships silently."""
    assert _load("strings.json") == _load("translations/en.json")


def test_no_placeholder_in_a_slot_the_declared_floor_does_not_fill():
    assert _unfilled(_load("strings.json"), _floor()) == []


def test_the_guard_bites_on_a_field_label():
    """The guard has to bite, not just pass. Field labels are not filled at the
    declared floor, so a placeholder put into one of the real labels must be
    caught. Menu titles are covered by the next test."""
    strings = copy.deepcopy(_load("strings.json"))
    form = strings["options"]["step"]["threshold_form"]
    form["data"]["Command Timeout"] = "Command Timeout ({command_timeout})"
    assert _unfilled(strings, _floor()) == [
        "options.step.threshold_form.data.Command Timeout"
    ]
    assert _unfilled(strings, (2025, 5, 0)) == []


def test_a_menu_title_placeholder_fails_at_any_floor():
    menu = {
        "options": {
            "step": {
                "m": {"title": "For {drive}", "menu_options": {"a": "A"}},
                "f": {"title": "For {drive}", "data": {}},
            }
        }
    }
    assert _unfilled(menu, (2099, 1, 0)) == ["options.step.m.title"]


def test_every_threshold_form_placeholder_is_supplied(att, drive):
    """Every {slot} in the form's strings must be filled at runtime, or it
    renders as a translation error. This catches a label renamed in
    attention.py whose translation slug was not renamed with it."""
    form = _load("strings.json")["options"]["step"]["threshold_form"]
    wanted = {slot for _, text in _walk(form) for slot in _PLACEHOLDER.findall(text)}
    supplied = set(
        att.reading_placeholders(att.current_readings(drive("ata_healthy")), "d")
    )
    assert wanted - supplied == set()


def test_every_threshold_field_has_a_label_below_the_fallback(att):
    """Below 2024.9 a field without a data.<field> translation has no label at
    all. The threshold form's fields are built at runtime from the labels, so
    each one needs an entry."""
    if _floor() >= _LABEL_FALLBACK_FROM:
        return
    form = _load("strings.json")["options"]["step"]["threshold_form"]
    assert set(att.threshold_labels()) <= set(form.get("data", {}))


def test_every_threshold_field_has_a_description(att):
    form = _load("strings.json")["options"]["step"]["threshold_form"]
    assert set(att.threshold_labels()) <= set(form.get("data_description", {}))


def test_no_sections_below_the_release_that_renders_them():
    strings = _load("strings.json")
    with_sections = [
        f"{flow}.step.{step_id}"
        for flow in ("config", "options")
        for step_id, step in strings.get(flow, {}).get("step", {}).items()
        if "sections" in step
    ]
    if _floor() < _SECTIONS_FROM:
        assert with_sections == []


# The agent_outdated repair notice
# -------------------------------------------------------------------------
# Home Assistant's validator rejects a URL written into a translation string,
# so the install link moved out of the text and into a placeholder the
# coordinator fills from const.py. What the user reads must not change.

_CONST = _load_module("smart_sniffer_const", _COMPONENT / "const.py")

# Byte for byte what the notice rendered before the placeholder was
# introduced, taken from the string as it shipped in v0.6.3.
_AGENT_OUTDATED_AS_SHIPPED = (
    "The agent on **brookdale** is running version **0.4.20**, but this "
    "integration requires at least **0.4.28**.\n\nTo update, SSH into the host "
    "and run:\n```\ncurl -sSL "
    "https://raw.githubusercontent.com/DAB-LABS/smart-sniffer/main/install.sh "
    "| sudo bash\n```\nThe installer will detect the existing installation and "
    "upgrade in place. This repair will clear automatically once the agent "
    "reports a compatible version."
)


def test_agent_outdated_renders_exactly_what_it_did_before():
    description = _load("strings.json")["issues"]["agent_outdated"]["description"]
    rendered = description.format(
        hostname="brookdale",
        current_version="0.4.20",
        min_version="0.4.28",
        install_url=_CONST.AGENT_INSTALL_URL,
    )
    assert rendered == _AGENT_OUTDATED_AS_SHIPPED


def test_no_translation_string_contains_a_url():
    """hassfest rejects URLs in translation strings, allowing them only under
    preview_features, which this integration does not use. This is its rule,
    with the regex taken from script/hassfest/translations.py, so a URL added
    to a string fails here rather than in CI."""
    offenders = [
        path
        for path, text in _walk(_load("strings.json"))
        if _URL.search(text)
    ]
    assert offenders == []


# v0.8.0
# -------------------------------------------------------------------------


def test_threshold_descriptions_are_two_lines(att):
    """"Currently" in bold on one line, the default on the next, rendered by
    <ha-markdown breaks> at the declared floor's frontend and on dev."""
    form = _load("strings.json")["options"]["step"]["threshold_form"]["data_description"]
    assert len(form) == 13
    for label, text in form.items():
        slug = att.threshold_slug(label)
        assert text == f"Currently: **{{{slug}}}**\nDefault: {{{slug}_default}}", label


def test_the_data_volume_sensors_have_names():
    names = _load("strings.json")["entity"]["sensor"]
    assert names["data_written"] == {"name": "Data Written"}
    assert names["data_read"] == {"name": "Data Read"}


# v1.1: every translation file, not only English (#74)
# -------------------------------------------------------------------------
# Home Assistant fills a translation's {placeholders} by name. One that is
# renamed or translated ("{nom d'hôte}") is not filled: the frontend shows a
# formatjs error instead of the text and logs it on every render. So each
# string must carry exactly the placeholders its English one does.

_ANY_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
_TRANSLATIONS = sorted((_COMPONENT / "translations").glob("*.json"))


def _placeholders(text: str) -> list[str]:
    return sorted(_ANY_PLACEHOLDER.findall(text))


def _flat(node: dict) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in node.items():
        if isinstance(value, dict):
            out.update({f"{key}.{k}": v for k, v in _flat(value).items()})
        else:
            out[key] = value
    return out


def _placeholder_mismatches(english: dict, other: dict) -> list[str]:
    en, tr = _flat(english), _flat(other)
    return [
        f"{key}: {_placeholders(tr[key])} != {_placeholders(en[key])}"
        for key in sorted(set(en) & set(tr))
        if isinstance(tr[key], str) and _placeholders(tr[key]) != _placeholders(en[key])
    ]


def test_there_are_french_and_arabic_translations():
    assert [path.name for path in _TRANSLATIONS] == ["ar.json", "en.json", "fr.json"]


@pytest.mark.parametrize("path", _TRANSLATIONS, ids=lambda p: p.name)
def test_every_translation_is_utf8_json(path):
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "no byte order mark"
    assert b"\r" not in raw, "Unix line endings"
    assert raw.endswith(b"\n")
    assert isinstance(json.loads(raw.decode("utf-8")), dict)


@pytest.mark.parametrize("path", _TRANSLATIONS, ids=lambda p: p.name)
def test_every_translation_has_exactly_the_english_keys(path):
    english = _flat(_load("translations/en.json"))
    other = _flat(_load(f"translations/{path.name}"))
    assert sorted(set(english) - set(other)) == []
    assert sorted(set(other) - set(english)) == []
    assert [k for k, v in other.items() if not (isinstance(v, str) and v.strip())] == []


@pytest.mark.parametrize("path", _TRANSLATIONS, ids=lambda p: p.name)
def test_every_translation_keeps_the_english_placeholders(path):
    english = _load("translations/en.json")
    assert _placeholder_mismatches(english, _load(f"translations/{path.name}")) == []


@pytest.mark.parametrize("path", _TRANSLATIONS, ids=lambda p: p.name)
def test_every_translation_passes_the_english_slot_and_url_rules(path):
    strings = _load(f"translations/{path.name}")
    assert _unfilled(strings, _floor()) == []
    assert [p for p, text in _walk(strings) if _URL.search(text)] == []


def test_the_placeholder_guard_bites_on_what_the_french_file_first_had():
    """The four mistakes in the file attached to #74, put back into a copy."""
    english = _load("translations/en.json")
    french = copy.deepcopy(_load("translations/fr.json"))
    french["config"]["flow_title"] = "Renifleur SMART ({nom d'hôte})"
    form = french["options"]["step"]["threshold_form"]["data_description"]
    form["Current Pending Sector Count"] = form["Current Pending Sector Count"].replace(
        "current_pending", "current_ending")
    issue = french["issues"]["agent_outdated"]
    issue["description"] = issue["description"].replace("{install_url}", "{url_installation}")
    remove = french["exceptions"]["remove_agent_device"]
    remove["message"] = remove["message"].replace("{host}", "{hôte}", 1)
    found = _placeholder_mismatches(english, french)
    assert [line.split(":")[0] for line in found] == [
        "config.flow_title",
        "exceptions.remove_agent_device.message",
        "issues.agent_outdated.description",
        "options.step.threshold_form.data_description.Current Pending Sector Count",
    ]


# The product name and the agent's config keys are never translated: a user
# types the keys into config.yaml exactly as the message names them.
_LITERALS = ("SMART Sniffer", "exclude_devices", "filesystems", "token:",
             "device_overrides", "scan_interval")


@pytest.mark.parametrize("path", _TRANSLATIONS, ids=lambda p: p.name)
def test_every_translation_keeps_the_product_name_and_config_keys(path):
    english = _flat(_load("translations/en.json"))
    other = _flat(_load(f"translations/{path.name}"))
    missing = [
        f"{key}: {literal}"
        for key, text in english.items()
        for literal in _LITERALS
        if isinstance(text, str) and literal in text and literal not in str(other.get(key, ""))
    ]
    assert missing == []
    assert [k for k, v in other.items() if "renifleur" in str(v).lower()] == []
