# SMART Sniffer Mock Agent

A fake `smartha-agent` for testing the Home Assistant integration without waiting for real drives to degrade. Serves the same REST API as the real Go agent at v0.8.0 (drives, Device Statistics, Data Written and Data Read, filesystems, ZFS pools) but with fully controllable fake data and a built-in web dashboard.

Every fake drive and pool is a **replica**: a JSON file in the shape the agent serves, with a name, a kind and a description. Add a replica, pick a scenario or edit any reading, and watch Home Assistant react.

**Location:** `tools/mock-agent.py`, replica files in `tools/replicas/`
**Requirements:** Python 3.9+ (stdlib only, no pip install needed)
**Optional:** `pip install zeroconf` for mDNS auto-discovery advertisement

The SMART Sniffer App 0.3.x ran this same file as its replica agent. From v0.9 the integration serves replicas itself, in Home Assistant (+ > Replica in the Control Center, see the [README](../README.md#replicas)), and App 0.4.0 no longer runs the mock. The integration reads the replica file format described below; any `scenarios` in a file are ignored there. Its seed set, `custom_components/smart_sniffer/replicas/`, is built from the files here by `tools/make-seed-replicas.py`.

---

## Quick Start

```bash
# Basic: dashboard at http://localhost:9099
python3 tools/mock-agent.py --preload sata_hdd,nvme,usb_blocked

# Start with replicas by file id
python3 tools/mock-agent.py --preload shipped.smart-failed,shipped.zfs-pool-degraded

# Your own folder for uploaded and saved replicas
python3 tools/mock-agent.py --port 9100 --user-replicas ./my-replicas

# Different port (run alongside the real agent on 9099)
python3 tools/mock-agent.py --port 9100 --preload sata_hdd,nvme

# With bearer token auth
python3 tools/mock-agent.py --port 9100 --token mysecrettoken123 --preload sata_ssd

# Every old preset key, the ZFS pool included
python3 tools/mock-agent.py --port 9100 --preload sata_hdd,sata_hdd_devstat,sata_ssd,nvme,nvme_usb,usb_blocked,virtual_disk,sas_enterprise,zfs_pool

# Keep drives, pools and your edits across restarts
python3 tools/mock-agent.py --port 9100 --data-dir ./mock-data --preload sata_hdd_devstat,zfs_pool

# Plus a filesystem on no drive (/mnt/nas), for the leftover filesystem card
python3 tools/mock-agent.py --port 9100 --preload sata_hdd,nvme,zfs_pool --extra-fs

# Disable mDNS (useful if the real agent is already advertising)
python3 tools/mock-agent.py --port 9100 --no-mdns --preload sata_hdd,nvme
```

Open the dashboard in your browser at `http://localhost:<port>/` to add, remove, and modify replicas in real time.

---

## Running Alongside the Real Agent

The mock agent can run side by side with the real `smartha-agent` on the same machine. Just use a different port: the real agent stays on 9099, the mock on 9100 (or whatever you choose).

In Home Assistant, add the mock as a separate device:

**Settings → Devices & Services → Add Integration → SMART Sniffer** → enter `<your-mac-ip>`, port `9100`, and the token if you set one.

Or if mDNS is enabled and you have the `zeroconf` Python package installed, HA will auto-discover the mock agent as a second instance. The mock advertises itself as `smartha-mock-<hostname>`, never `smartha-<hostname>`: that one is the real agent's name and the integration's discovery unique id, and taking it would hide one of the two.

Both agents appear independently in HA. Your real drives keep reporting normally while you manipulate the fake ones.

---

## CLI Options

| Flag | Default | Description |
|------|---------|-------------|
| `--port` | `9099` | Port to listen on |
| `--host` | `0.0.0.0` | Address to bind |
| `--token` | *(none)* | Bearer token. When set, every `GET /api/*` request except `/api/health` needs `Authorization: Bearer <token>`, as on the real agent |
| `--no-mdns` | *(off)* | Disable mDNS/Zeroconf advertisement |
| `--preload` | *(none)* | Comma-separated old preset keys or replica file ids (drives and pools) to load on startup |
| `--data-dir` | *(none)* | Directory for `mock-drives.json`, which keeps drives, pools and every edit across restarts, and `mock-agent-id.json`, which keeps this mock's `agent_id`. When the drives file has anything in it, `--preload` is skipped. Without the flag the mock keeps everything in memory and reports a new `agent_id` at every start |
| `--agent-id ID` | *(random)* | The `agent_id` to report in `/api/health` and the mDNS TXT record: 8 to 64 characters of a-z, 0-9 and `-` (lowercased). Nothing is written. Without it, each mock process has its own random ID, never derived from the host name or port |
| `--no-agent-id` | *(off)* | Report no `agent_id`, like an agent that cannot save one. The integration then tells a renamed host from another agent by its drives alone. Cannot be combined with `--agent-id` |
| `--hostname NAME` | *(this machine's)* | The host name to report in `/api/health` and the mDNS TXT record. Two mocks on one machine with different names look like two hosts to Home Assistant. `--hostname ""` leaves it out of `/api/health`, like an agent before v0.8.3 (the TXT record keeps the machine's name) |
| `--replicas DIR` | `tools/replicas` and `tools/replicas/extra` beside the script | A read-only folder of replica files. Repeat the flag for more than one. Giving it at all replaces the default |
| `--user-replicas DIR` | *(none)* | The read-write folder where uploaded and saved replicas go. Without it, uploads and saves are refused |
| `--extra-fs` | *(off)* | Also serve `/mnt/nas` on device `nas:/export` (`nfs`, 8 TB, about 64 % used), a filesystem on no drive or pool. Not saved with `--data-dir`: the flag adds it again, as the file has it, at every start |

---

## Replicas

A replica file is one JSON document, UTF-8, up to 1 MB. A drive replica carries the drive as the agent would serve it (`meta`, `smart`, `devstat`); a pool replica carries `pool` instead.

| Key | Required | Meaning |
|-----|----------|---------|
| `format` | yes | `"smart-sniffer-replica"` |
| `version` | yes | `1` |
| `name` | yes | The line shown in pickers, and the title when nothing else gives one |
| `kind` | yes | `ata`, `ata_devstat`, `nvme`, `scsi`, `unsupported` or `zfs_pool`. Picks the scenario list |
| `description` | yes | One sentence |
| `origin` | yes | `{"type": "shipped"}`, `{"type": "saved", "saved_at": "..."}` or `{"type": "uploaded"}`. Never a host name. Only the read-only folders hold shipped files: a file that comes in by upload is `uploaded` unless it is `saved`, and a card from a user-folder file that says `shipped` (an export dropped in over Samba) reads it as `uploaded` |
| `order` | no | Position in the list (shipped files) |
| `preset` | no | The old preset key this file stands for, so `--preload sata_hdd` and `{"preset": ...}` keep working |
| `meta` | drives | `model`, `serial`, `protocol`, `device_path` |
| `smart` | drives | The agent's `smart_data` |
| `devstat` | drives | The agent's `device_statistics` (`status`, and `pages` when present) |
| `pool` | pools | `name`, `state`, `status`, `action`, `data_errors`, the scan fields, `vdev` and `devices` (every disk, with `state`, `read`, `write`, `cksum`) |
| `filesystems` | no | The filesystems on this drive or pool, each in the agent's `/api/filesystems` item shape. See Filesystems below |
| `scenario` | no | `{"current": "<id>"}`, and optionally `"options": [...]`: extra scenarios for this file only, in the library's shape |
| `verdict` | no | The verdict when the file was written: `state`, `severity`, `reasons`, `rules_version`, `at` |

`derived` is never stored: the mock computes it from the data, the way the agent does. The full example is `tools/replicas/smart-failed.json`.

### Filesystems

A replica may carry `filesystems`, a list of the agent's `/api/filesystems` items: `id`, `uuid`, `mountpoint`, `device`, `fstype`, `total_bytes`, `used_bytes`, `available_bytes`, `use_percent` and `status` (`ok` or `unavailable`).

```json
"filesystems": [
  {"id": "fs-1d000005", "uuid": "1d000005-0000-4000-8000-000000000005", "mountpoint": "/",
   "device": "/dev/nvme9n1p2", "fstype": "ext4", "total_bytes": 200000000000, "used_bytes": 194000000000,
   "available_bytes": 6000000000, "use_percent": 97.0, "status": "ok"}
]
```

- `device` is on the replica's own device: on a drive it starts with `meta.device_path` (the drive's `/dev/sdx` has `/dev/sdx1`, `/dev/nvme9n1` has `/dev/nvme9n1p2`); on a pool it is the pool name or `<pool>/<dataset>`, with `fstype` `zfs`. A file with a filesystem on another device does not load.
- `mountpoint`, `device`, `fstype`, `total_bytes` and `used_bytes` are required, and `used_bytes` is at most `total_bytes`. `status` defaults to `ok`. A missing `uuid` is made up when the replica is added, and a missing `id` is `fs-` and the first 8 characters of the uuid, as the agent makes it.
- `available_bytes` and `use_percent` are not read: the mock computes them, available as total less used and the percent as used / (used + available) to one decimal, the agent's df rule.
- An `unavailable` filesystem is served the way the agent serves a mountpoint it cannot read: every byte count and the percent 0. The file keeps its `total_bytes` and `used_bytes` (an export writes them too), so setting it back to `ok` shows them again.
- A second copy of a replica gets new ids for any that are already live. A second pool from a file (`tank2`) has its datasets renamed with it (`tank2/media`). The datasets of a vanished pool read `unavailable` until it is restored.

The six shipped files carry these:

| File id | Filesystems |
|---------|-------------|
| `shipped.sata-hdd-healthy` | `/` on `/dev/sdz1` at 40 %, `/data` on `/dev/sdz2` at 82 % |
| `shipped.sata-hdd-reallocated` | `/srv/media` on `/dev/sdw1` at 91 % |
| `shipped.sata-hdd-devstat-uncorrectables` | `/mnt/archive` on `/dev/sdy1` (`xfs`), `unavailable` |
| `shipped.nvme-wear` | `/` on `/dev/nvme9n1p2` at 97 %, `/home` on `/dev/nvme9n1p3` at 30 % |
| `shipped.zfs-pool-degraded` | `tank` at 21 %, `tank/media` at 88 %, `tank/backups` at 55 % |
| `shipped.smart-failed` | `/mnt/backup` on `/dev/sdx1` at 47 % |

An old preset key gets its file's filesystems (`--preload sata_hdd` has `/` and `/data`). The extra replicas carry none. A drive saved as a replica from a real drive has none either: the agent does not say which filesystems are on which drive.

### The shipped replicas

These six are in `tools/replicas/`. App 0.3.x shipped them in its image; the integration's seed set is built from them.

| File id | Name | Kind | Serial | Reads as |
|---------|------|------|--------|----------|
| `shipped.sata-hdd-healthy` | SATA HDD, healthy | `ata` | `MOCK-SATA-0002` | **NO**. Seagate Barracuda 2TB, attributes 241 / 242 (12 TB / 24 TB) |
| `shipped.sata-hdd-reallocated` | SATA HDD, reallocated sectors growing | `ata` | `MOCK-SATA-0003` | **YES**: 8 reallocated sectors, 2 reallocation events |
| `shipped.sata-hdd-devstat-uncorrectables` | SATA HDD with Device Statistics, uncorrectables on page 4 | `ata_devstat` | `MOCK-DS-9JG0X1` | **YES** from Device Statistics. WDC Ultrastar 14TB with no attribute 187, page 4 count 18. Data Written 107.8 TB from page 1 |
| `shipped.nvme-wear` | NVMe, wear | `nvme` | `MOCK-NVME-0001` | **MAYBE**: available spare 15% (warns below 20%). Data units 4.67 TB / 9.34 TB |
| `shipped.zfs-pool-degraded` | ZFS pool, degraded | `zfs_pool` | disks `MOCK0001`, `MOCK0002` | Unhealthy: the mirror `tank` with `MOCK0002` FAULTED and 12 read errors |
| `shipped.smart-failed` | SMART failed | `ata` | `MOCK-SATA-0001` | **YES**: SMART health FAILED, 24 reallocated, 3 pending, 1 reported uncorrectable |

A shipped pool's `last_scrub_end` is read as an age: the time between it and the file's `verdict.at` is kept, counted back from the moment the replica is added, so the pool always reads "last scrub 2 days ago".

### The extra replicas

`tools/replicas/extra/` holds the other old presets. The repo checkout loads them by default; App 0.3.x did not ship them.

| File id | Kind | Old preset key | Notes |
|---------|------|----------------|-------|
| `shipped.sata-ssd` | `ata` | `sata_ssd` | Samsung 870 EVO 500GB. Wear Leveling Count, no Spin Retry. Data Read omitted, `no_source` |
| `shipped.nvme-usb` | `nvme` | `nvme_usb` | Sabrent Rocket in a USB-C enclosure where NVMe passthrough works |
| `shipped.usb-blocked` | `unsupported` | `usb_blocked` | WD Elements behind a bridge that blocks SMART: empty `smart`, Device Statistics `unavailable` / `failed`. **UNSUPPORTED** |
| `shipped.virtual-disk` | `unsupported` | `virtual_disk` | QEMU disk, no SMART data. **UNSUPPORTED** |
| `shipped.sas-enterprise` | `scsi` | `sas_enterprise` | Seagate Exos SAS: SCSI log pages, no ATA attributes. Data Written omitted, `no_source` |

### Old preset keys

`--preload` and `POST /api/drives {"preset": ...}` still take the old keys: `sata_hdd`, `sata_hdd_devstat`, `sata_ssd`, `nvme`, `nvme_usb`, `usb_blocked`, `virtual_disk`, `sas_enterprise` and `zfs_pool`. A key resolves to the first file (shipped files in their order) whose `preset` names it, with that kind's Healthy scenario applied. So `sata_hdd` is SATA HDD, healthy; `sata_hdd_devstat` is the Device Statistics HDD with its page 4 count at 0; `nvme` is the NVMe with a full spare; `zfs_pool` is `tank` with both disks ONLINE.

### Scenarios

`tools/replicas/scenarios.json` is the scenario library, by kind. A scenario is a list of steps applied in order, each one of the mock's own control calls: `{"patch": "smart" | "devstat" | "derived", "body": {...}}` on a drive, `{"patch": "pool", "body": {...}}` or `{"post": "vanish" | "restore"}` on a pool. In a pool body a disk may be named `"*"` (every disk) or `"#1"` (the second disk, counting from 0), so the scenarios fit any mirror. A pool scenario other than Pool vanished brings a vanished pool back first.

| Kind | Scenarios |
|------|-----------|
| `ata` | Healthy SATA HDD, Reallocated sectors growing (**YES**), Pending sectors (**YES**), Command timeouts (**MAYBE**), SMART failed (**YES**) |
| `ata_devstat` | Healthy, Device Statistics present; Uncorrectables in Device Statistics (**YES**) |
| `nvme` | Healthy NVMe, NVMe wear (**MAYBE**), Media errors (**YES**), Critical warning (**YES**) |
| `zfs_pool` | Healthy pool, ZFS pool degraded, Pool faulted, Pool vanished |
| `scsi`, `unsupported` | none |

Healthy sets every watched counter back to 0 (and SMART health to passed); every other scenario starts from Healthy, so the result never depends on the scenario before it. A step only changes the counters a drive has: Pending sectors on a drive with no attribute 197 changes nothing.

### Folders

- Files are read at start and again on every `GET /api/replicas`: a directory listing, and a parse of any file whose modification time changed. A file dropped into the user folder over Samba or SSH shows up without a restart.
- File ids are `shipped.<file name>` for the read-only folders and `user.<file name>` for the user folder, without `.json`. `scenarios.json` and files not ending in `.json` are not replicas.
- A file that does not load (not JSON, the wrong `format`, an unknown `kind`, over 1 MB) is listed with `"valid": false` and an `error`, and is never added.
- The user folder's status is `ok`, `missing` (no directory) or `read_only` (a test write fails).
- `legacy.<preset>` is not a file: it is the replica id of a drive or pool carried over from an older mock's store whose old preset has no file in the loaded folders (see Old drives after a restart).

### Save as replica

`POST /api/replicas {"from_drive": <the agent's /api/drives/{id} payload>, "verdict": {...}}` writes a user file from a real drive. The kind follows the data (an NVMe health log: `nvme`; an ATA table with Device Statistics present: `ata_devstat`; an ATA table: `ata`; SCSI: `scsi`; nothing usable: refused, 409). The name is "<model>, saved <date>" and the description "Saved from a real drive on <date>. Serial and WWN replaced."

What is replaced:

- The serial becomes `REPLICA-` plus 8 random hex digits, everywhere it appears in the document.
- `smart.wwn` becomes `naa` 5, `oui` 0 and a random `id`; the old WWN's text form is replaced wherever it appears.
- `nvme_ieee_oui_identifier`, each namespace's `eui64` and `nguid`, and a SCSI `logical_unit_id` become fixed fake values (zeros).
- `smartctl.argv` and `local_time` are dropped.

The model, firmware and every counter stay. The verdict keeps `state`, `severity`, `reasons`, `rules_version` and `at`. The file name is the name made into a slug; a clash gets `-2`, `-3`.

### Export

`GET /api/drives/{id}/replica` and `GET /api/pools/{name}/replica` hand back a live replica as a file, the way it reads now: every PATCH and scenario included, `origin` kept (`uploaded` for a card from the user folder, unless `saved`), `scenario.current` set, no verdict (POST to the same route with `{"verdict": {...}}` to include one). Uploading that file and adding it gives an identical drive.

### How drives and pools are served

`device_statistics` and `derived` are computed the way the agent computes them (`agent/devstat.go`): NVMe volumes are data units × 512,000; an ATA drive with Device Statistics present uses Logical Sectors Written / Read × the logical block size; an ATA drive without them falls back to an allowlisted vendor attribute (with the same 512-byte, drive database, 1 % agreement and rate checks) or is omitted with the agent's reason. Edit the underlying numbers and `derived` follows.

The real agent reports `off` with reason `os` on macOS and `off` with reason `config` when Device Statistics are turned off in its config. To see either, set it on any drive with `PATCH /api/drives/{id}/devstat {"status": "off", "reason": "os"}`; it is saved with the drive.

Filesystems are served on `/api/filesystems` as one bare list, the agent's shape: the drives' in drive order, then the pools', then the one `--extra-fs` adds. `/api/health` reports their count in `filesystems` and lists `/api/filesystems` in `endpoints` while there is at least one, as an agent with filesystems configured does; with none, the count is 0, the endpoint is not listed and `/api/filesystems` answers 404, as on an agent with none configured. The integration only asks for the list when the count is above 0. Removing a drive or pool removes its filesystems.

A pool is not a drive: it is kept in its own collection (saved with `--data-dir` too), and it only ever appears on `/api/pools`. Once a pool exists, `/api/health` lists `/api/pools` in `endpoints` and reports `pools` and `pools_status: "ok"`, as an agent with pool status on does. With no pools at all, the mock is an agent with pool status off: no endpoint, no keys, `/api/pools` answers 404. A second pool from the same file is named `tank2`, and so on.

**Vanish** takes a pool out of `/api/pools` but remembers it, so the endpoint stays advertised and the list is simply missing `tank`. That is what the integration reads as an exported pool: its State goes to MISSING, its Problem sensor turns on with "Not reported by zpool". **Restore** brings it back.

Adding a replica whose serial is already live appends `-` and 4 hex digits to the new one's serial, so two copies of one file are two drives in Home Assistant.

---

## Dashboard

The web dashboard is at `http://localhost:<port>/`. No login required: auth only applies to the `GET /api/*` endpoints that HA polls, and never to `/api/health`.

The picker at the top lists every valid replica file (reload the page to see new files); **+ Add** adds the chosen one.

Each drive appears as a card with:

- **Replica name, model, serial, protocol, device path**, as HA sees them.
- **Scenario** chooser for the drive's kind, and a **Download** link that exports the replica as it reads now.
- **Predicted attention state.** A rough client-side copy of the rules, for the badge only. Home Assistant is the final word.
- **Device Statistics, Data Written and Data Read** in one line: the status (and reason), and each volume in TB with its source, or the reason it was left out.
- **SMART Status dropdown** to toggle PASSED/FAILED.
- **Attribute input fields** for every SMART attribute in the drive's table, with threshold hints next to each field.
- **Devstat Reported Uncorrectable**, on drives with Device Statistics pages.
- **Data Written (TB)**, on drives that have a source for it.

Each pool appears as a card with its state, a Vanish / Restore button, the Scenario chooser and Download link, a State dropdown, and per-disk state and read, write and checksum error fields.

The status bar at the top shows the drive and pool counts, the HA poll count and the timestamp of the last poll, so you can confirm the integration is actively talking to the mock.

---

## Testing Workflows

### Test 1: Healthy → MAYBE → YES → NO (ATA drive)

1. Start with `--preload sata_hdd`. Drive shows **NO** in HA.
2. In the dashboard, set **Spin Retry Count** to `1`. Wait one poll.
3. HA sensor flips to **MAYBE**. Persistent notification fires (warning).
4. Set **Reallocated Sector Ct** to `5`. Wait one poll.
5. HA sensor escalates to **YES**. Notification updates to critical.
6. Set both values back to `0`. Wait one poll.
7. HA sensor returns to **NO**. Notification auto-dismisses.

### Test 2: NVMe spare depletion

1. Start with `--preload nvme`. Drive shows **NO**.
2. Set **Available Spare** to `15` (below the 20% warning level). Wait one poll.
3. HA shows **MAYBE**.
4. Set **Available Spare** to `8` (at or below the drive's 10% threshold). Wait one poll.
5. HA escalates to **YES**.
6. Set **Available Spare** back to `100`. Sensor returns to **NO**.

### Test 3: NVMe critical warning and media errors

1. Start with `--preload nvme`. Drive shows **NO**.
2. Set **Critical Warning** to `1`. Wait one poll.
3. HA shows **YES** with "NVMe critical warning: available spare below threshold (0x01)" (v1.4.0; before, "NVMe critical warning flag set (0x01)").
4. Set **Critical Warning** back to `0`, set **Media Errors** to `3`. Wait one poll.
5. Still **YES**, with "NVMe media errors: 3 (expected 0)".
6. Set **Media Errors** back to `0`. Returns to **NO**.

### Test 4: USB / Unsupported drives

1. Start with `--preload usb_blocked,virtual_disk`. Both show **UNSUPPORTED**.
2. Verify HA creates devices but shows "Unsupported" attention state.
3. Remove the USB drive from the dashboard. Verify HA marks entity as unavailable.

### Test 5: SMART status FAILED

1. Start with `--preload sata_ssd`. SMART Status shows "PASSED" in HA.
2. In the dashboard, change **SMART Status** dropdown to **FAILED**.
3. HA sensor updates to "FAILED". Attention state depends on attribute values.

### Test 6: Bearer token auth

1. Start with `--token testtoken123 --preload sata_hdd`.
2. Add to HA with the matching token. Data flows normally.
3. Change the token in HA to something wrong. HA shows "cannot connect" / unavailable.
4. Fix the token. Data resumes.

### Test 7: Multiple drives, mixed states

1. Start with `--preload sata_hdd,sata_ssd,nvme,usb_blocked`.
2. Leave HDD healthy (**NO**), degrade SSD (**MAYBE**), fail NVMe (**YES**), USB stays **UNSUPPORTED**.
3. Verify each drive shows the correct independent attention state in HA.
4. Verify notifications: one warning (SSD), one critical (NVMe), one informational (USB). No notification for the healthy HDD.

### Test 8: Auto-discovery (mDNS)

1. Install `zeroconf`: `pip install zeroconf`
2. Start the mock without `--no-mdns` on a port HA can reach.
3. HA should show a discovery notification for `smartha-mock-<hostname>`.
4. Click **Add**. If a token is set, you'll be prompted for it.

### Test 9: Gap-fill from Device Statistics

1. Start with `--preload sata_hdd_devstat`. Drive shows **NO**. Its Device Statistics read `present` and Data Written shows 107.83 TB from `ata_device_statistics`. (The replica `shipped.sata-hdd-devstat-uncorrectables` starts at step 3 instead.)
2. Set **Devstat Reported Uncorrectable** to `18` (or `PATCH /api/drives/{id}/devstat {"reported_uncorrectable": 18}`). Wait one poll.
3. HA goes to **YES** with "Reported Uncorrectable Errors: 18 (expected 0; from device statistics)", and the notification ends with the one-time line "First reading from this drive's Device Statistics."
4. Simulate a failed read with `PATCH /api/drives/{id}/devstat {"status": "unavailable", "reason": "timeout"}`. HA keeps the held count, so the drive stays **YES**, and Data Written and Data Read keep their last values.
5. `{"status": "default"}` puts the drive back to `present`. Set the count to `0` and the drive returns to **NO**.

### Test 10: ZFS pool

1. Start with `--preload zfs_pool`. HA creates a `tank` device: State ONLINE, Problem off.
2. Choose the scenario **ZFS pool degraded** (or `POST /api/pools/tank/scenario {"id": "degraded"}`, or set `MOCK0002` to **FAULTED** with `12` read errors by hand). Wait one poll.
3. HA shows State DEGRADED, Problem on, and a notification listing "State: DEGRADED", "Read errors: 12", "mirror-0: DEGRADED" and "MOCK0002: FAULTED, 12 read errors".
4. Press **Vanish** (or choose **Pool vanished**). HA shows State MISSING with "Not reported by zpool".
5. Choose **Healthy pool**. The pool comes back with every disk ONLINE and the notification dismisses.

### Test 11: Data Written

1. Start with `--preload nvme`. Data Written shows 4.67 TB, source `nvme`.
2. Set **Data Written (TB)** to `12.5` (or `PATCH /api/drives/{id}/derived {"host_writes_tb": 12.5}`). Wait one poll.
3. HA shows 12.5 TB. The source does not change.

### Test 12: Disk usage

1. Start with `--preload sata_hdd,nvme,zfs_pool,sata_hdd_devstat --extra-fs`. HA's Filesystems device shows eight usage sensors plus `/mnt/nas` at 64 %; `/mnt/archive` is unavailable.
2. Find an id in `GET /api/filesystems`, then `PATCH /api/filesystems/{id} {"use_percent": 99}`. Wait one poll. The sensor shows 99 %.
3. `{"status": "unavailable"}` makes it unavailable; `{"status": "ok"}` brings back the last reading.

---

## Attribute Reference

The default thresholds. Every one of them can be changed in the integration's options, and the integration (`attention.py`) is the authority; this table is a guide for driving the mock.

### ATA Attributes (SATA HDD / SSD)

| Attribute | Threshold | Attention State | Notes |
|-----------|-----------|-----------------|-------|
| Reallocated_Sector_Ct | ≥ 1 | **YES** (critical) | Bad sectors remapped to spares. Any count means physical damage. |
| Current_Pending_Sector | ≥ 1 | **YES** (critical) | Sectors waiting for reallocation. Active data integrity risk. |
| Offline_Uncorrectable | ≥ 1 | **YES** (critical) | Unrecoverable read/write errors found during offline testing. |
| Reported_Uncorrect (187) | ≥ 1 | **YES** (critical) | Errors the drive could not correct and reported to the host. |
| Reallocated_Event_Count | ≥ 1 | **MAYBE** (warning) | Number of reallocation events. Early warning of developing issues. |
| Spin_Retry_Count | ≥ 1 | **MAYBE** (warning) | Motor spin-up retries. HDD only, a sign of mechanical stress. |
| Command_Timeout | > 100 | **MAYBE** (warning) | Low counts are common on healthy drives (sleep and wake, link power management). |
| Wear_Leveling_Count | ≥ 90 % used | **MAYBE** (warning) | Read from the normalized VALUE (100 minus VALUE is percent used), not the raw count. The dashboard edits raw values, so use the Device Statistics endurance count below to try the wear rule. |
| Temperature_Celsius | n/a | Info only | Current drive temperature in °C. |
| Power_On_Hours | n/a | Info only | Total hours powered on. |
| Power_Cycle_Count | n/a | Info only | Total power on/off cycles. |

### Device Statistics (gap-fill, ATA with `present` pages)

A Device Statistics reading counts only when the attribute table has a gap for it. Reasons from it end in "from device statistics".

| `PATCH .../devstat` key | Page, offset | Counts when | Attention State |
|-------------------------|--------------|-------------|-----------------|
| `reported_uncorrectable` | 4, 0x008 | the table has no attribute 187 | **YES** at ≥ 1 |
| `reallocated_logical_sectors` | 3, 0x020 | the table has no attribute 5 | **YES** at ≥ 1 |
| `percentage_used_endurance` | 7, 0x008 | the table has no usable wear row | **MAYBE** at ≥ 90 |

On the Device Statistics HDD the first and third count; attribute 5 is in its table, so the second only shows as an attribute on the Reallocated sensor.

### NVMe Attributes

| Attribute | Threshold | Attention State | Notes |
|-----------|-----------|-----------------|-------|
| critical_warning | any bit but 0x02 | **YES** (critical) | Bitmask, one reason per bit (v1.4.0). Three or more bits fold into one reason. |
| critical_warning | 0x02 alone | **MAYBE** (warning) | Temperature outside the drive's limits. Held 24 h after the last poll that had it; **YES** when `critical_comp_time` rose. No "SMART overall status: FAILED" reason for it, and Health stays OK. |
| media_errors | ≥ 1 | **YES** (critical) | Unrecoverable media read/write errors. A value at or above 2^64 is unreadable, not a count: the sensor shows unknown and it never triggers Attention. |
| available_spare | ≤ threshold | **YES** (critical) | Spare block pool at or below the drive's own threshold: end of life. |
| available_spare | < 20 | **MAYBE** (warning) | Spare blocks running low. Plan a replacement. |
| percentage_used | ≥ 90 | **MAYBE** (warning) | Approaching rated write endurance limit. |
| available_spare_threshold | n/a | Info only | Manufacturer-set minimum spare (%). |
| temperature | n/a | Info only | Current drive temperature in °C. |
| power_on_hours | n/a | Info only | Total hours powered on. |
| power_cycles | n/a | Info only | Total power on/off cycles. |

---

## API Endpoints

The mock serves the same API as the real agent. Point the HA integration at it identically.

| Endpoint | Method | Auth | Description |
|----------|--------|------|-------------|
| `/api/health` | GET | No | The agent's health payload, see below. Public even with `--token`, as the real agent's auth middleware leaves it |
| `/api/drives` | GET | Yes | List all drives: `id`, `device_path`, `model`, `serial`, `protocol`, `readable` |
| `/api/drives/{id}` | GET | Yes | One drive: the list fields plus `last_updated`, `smart_data`, `device_statistics` and `derived` |
| `/api/filesystems` | GET | Yes | Every filesystem, in the agent's shape. 404 while the mock has none |
| `/api/pools` | GET | Yes | The pools that are not vanished, in the agent's shape. 404 while the mock has no pools |
| `/` | GET | No | Web dashboard |

The replica and control routes below are the mock's own.

### `/api/health`

```json
{
  "status": "ok", "version": "0.8.0-mock", "os": "mock", "uptime_seconds": 42,
  "endpoints": ["/api/health", "/api/drives", "/api/drives/{id}", "/api/filesystems", "/api/pools"],
  "drives": 4, "filesystems": 7, "pools": 1, "pools_status": "ok",
  "agent_id": "3f9c0e5a7b1d4c2e8a6f0b9d1e2c3a4b",
  "mock": true, "hostname": "labhost", "port": 9100, "auth_enabled": false, "drive_count": 4
}
```

The keys up to `agent_id` are the real agent's (`healthResponse` in `agent/main.go`); `agent_id` is also in the mock's mDNS TXT record when it advertises. `filesystems` counts every filesystem, unavailable ones included, and `/api/filesystems` is listed only while that is above 0. `/api/pools`, `pools` and `pools_status` are there only while the mock has at least one pool; `pools` counts the ones served. The last five keys are not in the real agent: they are for the app's Control Center and the dashboard.

### `device_statistics` and `derived`

```json
"device_statistics": {
  "status": "present", "complete": true, "exit_status": 0, "logical_block_size": 512,
  "pages": [{"number": 4, "name": "General Errors Statistics", "revision": 1, "table": [
    {"offset": 8, "name": "Number of Reported Uncorrectable Errors", "size": 4, "value": 0,
     "flags": {"value": 192, "string": "V--- ", "valid": true, "normalized": false,
               "supports_dsn": false, "monitored_condition_met": false}}]}]
},
"derived": {
  "host_writes": {"bytes": 107830377472000, "source": "ata_device_statistics"},
  "host_reads": {"bytes": 791804967834112, "source": "ata_device_statistics"}
}
```

`status` is `present`, `absent`, `unavailable` (with `reason` `failed`, `timeout`, `standby`, `mismatch` or `stopped`), `not_applicable` or `off` (with `reason` `config` or `os`). Only `present` carries `complete`, `exit_status`, `logical_block_size` and `pages` (smartctl's raw `ata_device_statistics.pages`).

Each of `host_writes` and `host_reads` is either `{"bytes", "source"}` (plus `attribute_id` and `attribute_name` when `source` is `ata_attribute`) or replaced by `host_writes_omitted` / `host_reads_omitted` with the agent's reason: `no_source`, `device_statistics_unavailable`, `entry_invalid`, `block_size`, `not_in_database`, `excluded_model`, `power_on_hours_unknown`, `rate_bound`, `candidates_disagree` or `overflow`.

### `/api/filesystems`

```json
[
  {"id": "fs-1d000005", "uuid": "1d000005-0000-4000-8000-000000000005", "mountpoint": "/",
   "device": "/dev/nvme9n1p2", "fstype": "ext4", "total_bytes": 200000000000, "used_bytes": 194000000000,
   "available_bytes": 6000000000, "use_percent": 97.0, "status": "ok"},
  {"id": "fs-1d000004", "uuid": "1d000004-0000-4000-8000-000000000004", "mountpoint": "/mnt/archive",
   "device": "/dev/sdy1", "fstype": "xfs", "total_bytes": 0, "used_bytes": 0,
   "available_bytes": 0, "use_percent": 0.0, "status": "unavailable"}
]
```

The agent's `FilesystemInfo` (`agent/filesystem.go`): a bare list, not wrapped in an object. The integration's coordinator stores it as is under `_filesystems`.

### `/api/pools`

```json
[{
  "name": "tank", "state": "ONLINE", "status": null, "action": null,
  "read_errors": 0, "write_errors": 0, "checksum_errors": 0, "data_errors": 0,
  "scan_function": "SCRUB", "scan_state": "FINISHED", "scrub_in_progress": false,
  "last_scrub_end": "2026-10-01T16:48:48Z", "last_scrub_repaired": 0, "last_scrub_errors": 0,
  "problem_vdevs": []
}]
```

The agent's `PoolInfo` (`agent/zpool_status.go`). The error totals are the sums over the pool's disks. `problem_vdevs` lists `mirror-0` (type `mirror`) when a disk is not ONLINE, and each disk that is not ONLINE or has errors, each as `{"name", "type", "state", "read_errors", "write_errors", "checksum_errors"}`. The mock does not serve the pool layout fields the agent added in v0.8.3 (`vdevs`, `logs`, `cache`, `spares`, `special`, `dedup`).

### Replica and control routes

Every control route answers under both `/api/...` and `/mock/...`. The dashboard uses `/mock/...`; the SMART Sniffer app's proxy rewrites `/mock/` to `/api/` on the way in, so the mock sees `/api/...`. POST, PATCH and DELETE never ask for the token; a GET under `/api/` does, like every `GET /api/*` but `/api/health`.

| Endpoint | Method | Body | Description |
|----------|--------|------|-------------|
| `/mock/state` (or `/api/state`, `/api/lab`) | GET | | Full state: `version`, `drives` and `pools` (each the served payload plus a `lab` block), `filesystems` (as `/api/filesystems` serves them), `presets` (the old keys), `poll_count`, `last_poll`, `port`, `auth`. Only `/mock/state` skips auth |
| `/api/replicas` | GET | | The replica files: `{"agent": "ok", "folder": {"path", "status"}, "files": [...]}`, see below |
| `/api/replicas/{file id}` | GET | | One file as stored. 404 unknown, 422 when the file does not load |
| `/api/replicas` | POST | `{"file": {...}}` | Upload: check the file and write it to the user folder. Its `origin` becomes `uploaded`, unless it is `saved` (kept, with `saved_at`). Answers 201 with its listing entry. 422 `invalid_replica`, 413 `too_large`, 503 `replica_folder_unavailable` |
| `/api/replicas` | POST | `{"from_drive": {...}, "verdict": {...}}` | Save a real drive as a replica (see Save as replica). Answers 201 with its listing entry. 409 `unsupported_drive`, 503 `replica_folder_unavailable` |
| `/api/scenarios` | GET | | The scenario library, by kind |
| `/api/drives` (or `/api/pools`) | POST | `{"replica": "shipped.nvme-wear"}` | Add a replica; the file's kind decides drive or pool, on either route. `"name"` names a new pool. Answers 201 `{"id", "kind", "replica"}` (and `"name"` for a pool). 404 unknown file, 422 a file that does not load |
| `/api/drives` (or `/api/pools`) | POST | `{"preset": "sata_hdd"}` | Add by old preset key (see Old preset keys). Same answer |
| `/api/drives/{id}/scenario` | POST | `{"id": "smart_failed"}` | Apply a scenario. Answers `{"ok", "scenario", "drive"}` (the drive with its `lab` block). 400 `unknown_scenario` with the `options` |
| `/api/drives/{id}/replica` | GET | | Export the live drive as a replica file, with `Content-Disposition: attachment` |
| `/api/drives/{id}/replica` | POST | `{"verdict": {...}}` | The same export with the given verdict in it |
| `/api/drives/{id}` | DELETE | | Remove a drive |
| `/api/drives/{id}/smart` (or `/api/drives/{id}`) | PATCH | `{"Reallocated_Sector_Ct": 5, "smart_passed": false}` | Set ATA raw values by attribute name, NVMe log fields by key, and `smart_passed`. Answers `{"ok": true}` |
| `/api/drives/{id}/devstat` | PATCH | `{"reported_uncorrectable": 18}` | Set the Device Statistics counts `reported_uncorrectable`, `reallocated_logical_sectors`, `percentage_used_endurance` (the entry is created if missing). Also `{"status": "unavailable", "reason": "timeout"}` to simulate a failed read, `{"status": "default"}` to go back to the replica's own status, and `"complete": false` for a partial read. Answers `{"ok", "device_statistics", "derived"}` |
| `/api/drives/{id}/derived` | PATCH | `{"host_writes_tb": 4.67}` | Set Data Written and/or Data Read (`host_reads_tb`) in decimal TB (or `host_writes_bytes` / `host_reads_bytes`). The value is written into whatever the volume comes from, so the source stays the same. 409 when the drive has no source. Answers `{"ok", "derived"}` |
| `/api/pools/{name}` | GET | | One pool, vanished or not, with its `lab` block |
| `/api/pools/{name}/scenario` | POST | `{"id": "degraded"}` | Apply a scenario. Answers `{"ok", "scenario", "pool"}` |
| `/api/pools/{name}/replica` | GET | | Export the live pool as a replica file |
| `/api/pools/{name}` | PATCH | `{"state": "DEGRADED", "devices": [{"name": "MOCK0002", "state": "FAULTED", "read": 12, "write": 0, "cksum": 0}], "errors": "No known data errors"}` | Change a pool. Any of `state`, `devices` (by disk name), `errors` (the zpool "errors:" text or a count), `data_errors`, `status`, `action` and the scrub fields. A device change without `state` recomputes it. Answers `{"ok", "pool"}` |
| `/api/pools/{name}/vanish` | POST | | Take the pool out of `/api/pools`, keeping it in the store |
| `/api/pools/{name}/restore` | POST | | Bring a vanished pool back |
| `/api/pools/{name}` | DELETE | | Remove the pool for good. With no pools left, pool status is off again |
| `/api/filesystems/{id}` | PATCH | `{"use_percent": 95}` | Change one filesystem, on a drive, a pool or from `--extra-fs`: `used_bytes`, or `use_percent` (0 to 100, turned into used bytes of its total; not both), and/or `status` (`ok` or `unavailable`). `available_bytes` and `use_percent` are computed again. Answers `{"ok", "filesystem"}` with the item as `/api/filesystems` serves it. 400 for a bad body (nothing is changed), 404 for an unknown id |

Bad bodies get a 400 with an `error` text; an unknown drive or pool gets a 404. The replica routes answer errors as `{"error": "<code>", "message": "..."}`.

### `/api/replicas`

```json
{
  "agent": "ok",
  "folder": {"path": "/share/smart-sniffer/replicas", "status": "ok"},
  "files": [
    {"id": "shipped.sata-hdd-healthy", "name": "SATA HDD, healthy", "kind": "ata",
     "description": "A healthy Seagate Barracuda 2TB.", "source": "shipped", "order": 1, "valid": true},
    {"id": "user.notes", "source": "user", "valid": false,
     "error": "not a replica file: format must be \"smart-sniffer-replica\""}
  ]
}
```

Shipped files come first in their `order` (files with no order after them, by name), then the user's files by name. `folder.path` is null without `--user-replicas`.

### The `lab` block

Each drive and pool in `/api/state` carries `lab`: for drives `preset`, `devstat_default`, `devstat_override` and `devstat_counts`; for pools `preset`, `vanished`, `vdev` and `devices` (every disk); for both `filesystems` (its own, as `/api/filesystems` serves them) and:

```json
"lab": {
  "replica": "shipped.nvme-wear", "name": "NVMe, wear", "kind": "nvme",
  "description": "A Samsung 980 PRO 1TB with its available spare down to 15%.",
  "scenario": {"current": "nvme_wear", "options": [
    {"id": "healthy", "label": "Healthy NVMe"}, {"id": "nvme_wear", "label": "NVMe wear"},
    {"id": "media_errors", "label": "Media errors"}, {"id": "critical_warning", "label": "Critical warning"}]}
}
```

`scenario.current` is the scenario last applied or the file's own `scenario.current` when it was added. For a drive or pool restored from an older mock's store it is `healthy` when its readings are that scenario's (applying Healthy would change nothing), and null otherwise; `options` still lists every scenario for its kind. `replica` for such a drive is the first loaded file naming its old preset key, or `legacy.<preset>` when none does (the app image ships only the six), with `kind`, `name` (the model) and `description` taken from the drive.

---

## Troubleshooting

**"Address already in use":** another process is on that port. Use a different `--port` or kill the previous mock instance.

**HA not seeing changes:** changes take effect on the next poll cycle. Check the dashboard status bar for "Last poll" to confirm HA is polling. Default poll interval is 60 seconds; you can lower it in the integration's options flow.

**mDNS not working:** make sure `pip install zeroconf` succeeded and you didn't pass `--no-mdns`. If discovery still does not show the mock, add it manually in HA.

**Auth mismatch:** if you started with `--token`, the same token must be entered in the HA integration config. The dashboard status bar shows whether auth is on or off.

**Old drives after a restart:** with `--data-dir`, the saved drives come back and `--preload` is skipped. Delete `mock-drives.json` in that directory to start fresh. A store written by an older mock (the mock-v080 branch, or app 0.2.12 and before) loads too: each drive and pool is matched to the first file naming its old preset key, and keeps every value it had. When no loaded file names the key (`sata_ssd`, `nvme_usb`, `usb_blocked`, `virtual_disk` and `sas_enterprise` live in `tools/replicas/extra`, which the app image does not ship), it gets a `legacy.<preset>` entry instead and is matched to the file the first time one is loaded. An old ATA drive with no top-level `temperature`, `power_on_time` or `power_cycle_count` gets them from its own attributes 194 (or 190), 9 and 12, so an edit made under the old mock shows.

**A replica file does not appear:** `GET /api/replicas` lists it with `"valid": false` and the reason. Check that the file ends in `.json`, that `format` is `"smart-sniffer-replica"` and `version` is `1`, and that it is under 1 MB.
