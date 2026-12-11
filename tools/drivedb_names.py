#!/usr/bin/env python3
"""Attribute names that smartmontools' drive database gives to the IDs the
Attention rules read by name (5, 187, 197 and 198), for the catalogue test.

Usage:
    python3 tools/drivedb_names.py drivedb.h tests/fixtures/drivedb/names-7.5.json

drivedb.h is taken from a smartmontools release (RELEASE_7_2 to RELEASE_7_5).
The output is a sorted JSON list of {"id", "name", "format", "family"}: one
row per distinct (id, name, format, family). The "DEFAULT" entry gives the
names smartctl prints when no family entry renames an attribute. The presets
"-v 197,increasing", "-v 198,increasing" and "-v 198,offlinescanuncsectorct"
carry no name in drivedb; smartctl names them as atacmds.cpp does (below).

Standard library only, no network: the test reads the JSON files, not
drivedb.h.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

IDS = (5, 187, 197, 198)

# atacmds.cpp (7.2 to 7.5): the named presets, as smartctl prints them.
PRESETS = {
    (197, "increasing"): ("raw48+", "Total_Pending_Sectors"),
    (198, "increasing"): ("raw48+", "Total_Offl_Uncorrectabl"),
    (198, "offlinescanuncsectorct"): ("raw48", "Offline_Scan_UNC_SectCt"),
}

_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|(//[^\n]*)|(/\*.*?\*/)|([{},])', re.S)
_PRESET = re.compile(r"-v\s+(\d+),(\S+)")


def entries(text: str) -> list[list[str]]:
    """The database's entries: each a list of its five string fields, the
    adjacent literals of a field joined, comments dropped."""
    out: list[list[str]] = []
    fields: list[str] | None = None
    current: str | None = None
    for m in _TOKEN.finditer(text):
        literal, _line_comment, _block_comment, punct = m.groups()
        if literal is not None:
            current = (current or "") + literal
        elif punct == "{":
            fields, current = [], None
        elif punct == "," and fields is not None:
            if current is not None:
                fields.append(current)
            current = None
        elif punct == "}" and fields is not None:
            if current is not None:
                fields.append(current)
            if len(fields) == 5:
                out.append(fields)
            fields, current = None, None
    return out


def names(text: str) -> list[dict[str, object]]:
    rows = set()
    for family, _model, _firmware, _warning, presets in entries(text):
        for attr_id, spec in _PRESET.findall(presets):
            attr_id = int(attr_id)
            if attr_id not in IDS:
                continue
            parts = spec.split(",")
            fmt = parts[0]
            name = parts[1] if len(parts) > 1 else ""
            if not name:
                if (attr_id, fmt) not in PRESETS:
                    continue  # a format-only override keeps the default name
                fmt, name = PRESETS[(attr_id, fmt)]
            rows.add((attr_id, name, fmt, family))
    return [{"id": i, "name": n, "format": f, "family": fam} for i, n, f, fam in sorted(rows)]


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[3].strip(), file=sys.stderr)
        return 2
    rows = names(Path(argv[1]).read_text(encoding="utf-8", errors="replace"))
    Path(argv[2]).parent.mkdir(parents=True, exist_ok=True)
    Path(argv[2]).write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
    print(f"{len(rows)} rows, {len({(r['id'], r['name']) for r in rows})} names -> {argv[2]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
