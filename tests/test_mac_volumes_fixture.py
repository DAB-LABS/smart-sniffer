"""The Mac volumes replica (v1.3.1): a valid replica file whose drive
carries several /Volumes mounts, two of them with the same last name, for
the Control Center's mount names (tests/panel_page) and for VM999."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

replica_file = importlib.import_module("custom_components.smart_sniffer.replica_file")

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "replica" / "mac-volumes.json"


def test_the_mac_volumes_replica_is_a_valid_replica_file():
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert replica_file.validate_replica(doc) is doc
    mounts = [f["mountpoint"] for f in doc["filesystems"]]
    assert mounts[:2] == ["/Volumes/Backup", "/Volumes/Media"]
    assert len(set(mounts)) == len(mounts) == 5
    assert sorted(m.rsplit("/", 1)[1] for m in mounts).count("Data") == 2
    assert all(f["device"].startswith(doc["meta"]["device_path"]) for f in doc["filesystems"])
