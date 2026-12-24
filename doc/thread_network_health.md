# Thread Network Health

Hobat judges your Thread network from cached snapshots. Health processing stores
facts about each collection in `hobat_v1.db`. The result is worked out from those
facts each time you look, so nothing has to be recalculated when a rule or the
roster changes. Health never starts a collection, probes a device, or changes a
collector file.

## Is My Network OK?

`td_cli health` and **Insights** in the dashboard answer that from facts already
stored by health processing. Looking collects nothing and writes nothing.

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data health                      # Rating, reasons and list
PYTHONPATH=src python3 -m td_cli --datadir ./data health --changes            # What changed since last night
PYTHONPATH=src python3 -m td_cli --datadir ./data health --night 2026-12-21   # An earlier check
PYTHONPATH=src python3 -m td_cli --datadir ./data health process              # Store a check from the cached files
```

Add `--json` for the full result, including each device's radio counters.

A **check** is one processed collection of the combined dataset. It is complete
when OTBR CLI or OTBR REST data is complete. Checks that rest on the same OTBR
diagnostics count as one. "Last night" is the newest check at least 12 hours older.

| Rating | When |
| --- | --- |
| Good | Nothing below applies |
| Needs attention | At least one item needs attention |
| Problem | At least one item is a problem |
| Not checked | There is no OTBR data, it is older than 36 hours, or it is incomplete and nothing was found |

| Item | When | Result |
| --- | --- | --- |
| Offline | An expected device is absent from two complete checks in a row | Needs attention; Problem if more than 15% of expected devices are |
| Not attached | A device reports that it is detached, disabled or orphaned | Needs attention |
| Keeps changing parent | Two or more parent changes since last night | Needs attention |
| The network was disrupted | At least 3 devices, and 25% of those compared, changed partition since last night | Problem |
| The network is split | Devices report more than one partition | Needs attention; Problem if the largest holds under 75% |
| Only one, or a single point of failure | One border router, one router, or a router or link whose loss would split the network | Needs attention |
| Busy or noisy channel | Busy 10 times per 100 frames sent since last night; or 3 times and double the usual level | Needs attention |
| Frames given up | At least 10 frames, and 1% of those sent, since last night | Needs attention |
| More receive errors than usual | At least 1,000 since last night, and double the usual share | Needs attention |
| Weak link | Lost 5% or more of its messages two nights running | Listed only |
| Not seen last night | Absent from the newest complete check only | Listed only |

- A device is absent when no OTBR source saw it and Home Assistant does not report
  it available. Home Assistant alone never makes a device Offline.
- Files more than 12 hours older than the OTBR diagnostics are ignored, so an old
  snapshot cannot vouch for a device.
- "Usual" is the middle value of the device's last 7 nights, and needs at least 3.
  Hobat's own collection also makes the channel busy.
- Results use today's rules and today's roster, for past nights too.
- For nights stored before schema version 12, Home Assistant availability and raw
  radio counters are unknown. More devices can be listed as Offline on those nights.

The limits are named constants in
[`td_health_result.py`](../src/td_health_result.py).

## Insights: Attention, Changes and Devices

Insights shows the [network result](#is-my-network-ok) of one check. It is the
same whatever dataset is loaded, and needs no Sync.

| Tab | Shows |
| --- | --- |
| **Attention** | The rating and its reason, the items to look at, weak links, and devices not seen last night. Items that were not there the night before are marked **New** |
| **Changes** | What changed since the night before: devices that disappeared, came back or appeared, and changes of address, partition, parent, role and weak links |
| **Devices** | The device roster: presence in this check, what you expect of each device, and its last-known facts |

- **Night** opens an earlier check. It applies to all three tabs, the status bar,
  and table and topology health. Past checks are judged with today's rules and
  today's roster, and drawn over the currently loaded topology and table.
- **Process** stores a new check from the cached files and then shows it. It
  collects nothing. When the files were already stored it says so.
- Choosing a device opens its health in the details panel: its items, when it was
  last seen, radio counters next to its usual level, and link readings. A device
  that is not in the loaded dataset, such as one that is offline, opens its
  stored details in **Devices** instead. **Back to list** returns to where
  you were.
- **Show in topology** selects the devices of an item; **Return to Insights**
  restores the view, filters and search you had. In Topology, **Health** colors
  only listed devices. In Table, it adds `Health Status`, `Health Reason` and
  `Health Checked` columns.
- Roster presence is **Seen**, **Not seen last night**, **Offline**, or **Not
  assessed** when the check could not tell.

Without a stored check, Insights says that there is no health data yet. If
reading fails, the last result stays on screen and the status line says so.

## Health REST API

| Route | Returns |
| --- | --- |
| `GET /api/health` | Rating, headline, notes, items, weak links, devices not seen, and radio counters |
| `GET /api/health/changes` | What changed since the night before |
| `GET /api/health/checks` | The stored checks, newest first |
| `GET /api/health/devices/{device_id}` | One device's items, presence, radio counters and links |
| `GET /api/health/roster` and `GET /api/health/roster/{device_id}` | The device list, and one device with its allowed actions |
| `PATCH /api/health/roster/{device_id}` | [One roster action](#keep-the-roster-current) |
| `POST /api/health/process` | Starts the job behind **Process**; the JSON body must be `{}` |

`check=observation:...` selects a stored check; without it the newest is used. An
unknown check returns 404. `network=extpan:...` is optional except for the roster
routes: the default is the configured network, or the only one with checks. GET
routes never write, and send `Cache-Control: no-store`. A store that is busy,
missing, or waiting for an [upgrade](#database-upgrades) returns 503.

`POST /api/health/process` returns a job to poll at `/api/job/{job_id}`. A second
request joins the running job. It returns 409 while the nightly run is active.

## Processing

`health process` rebuilds the Unified files if their cached inputs changed, and
stores one check. The nightly run and **Process** in Insights do the same.

- The same files give the same check, so processing twice stores nothing new.
- A source without usable files is skipped and named. Only a check with complete
  OTBR data counts towards Offline.
- One database can hold several networks. Use `--network` to choose one.
- Only the network ID and name are read from the identity files. Network keys and
  PSKc values are never stored.

Each source in a check is one of:

| State | When |
| --- | --- |
| Complete | All its required files are valid and its collection finished |
| Degraded | Its files are valid, but some part of the network may not be covered |
| Partial | A required file is missing or invalid, or its collection did not finish |

## Keep the roster current

The label map says who a device is. The roster says what you expect of it. Sync
keeps the roster in step with the network:

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data health roster --sync          # Preview
PYTHONPATH=src python3 -m td_cli --datadir ./data health roster --sync --apply  # Save
```

It uses stored data and starts no collection. Unless
[`TD_SCHEDULER_DEVICE_LABEL_MODE`](help_env_vars.md) is `off`, the nightly run
does this just after health processing.

**Address changes.** The label map lists a device's old addresses under
`previousExtAddresses`. If an old address is on the roster and not Retired, its
state and reason move to the new address. The old address is then Retired with
the reason `Moved to extaddr:<new>`. If you already set a state for the new
address, that state is kept.

**New devices.** A device is enrolled as Expected when the same OTBR source, CLI
or REST, saw it in its two newest complete collections. Sync reads these from the
stored checks of the combined dataset. Previous addresses, and addresses already
on the roster in any state, are skipped. Devices seen only by HA Matter, MeshCoP,
Thread Watch or Eve are not enrolled, and neither are label-map rows by
themselves.

**Your choices.** Sync never changes a state you set, except to move it to the
device's new address. It never retires a device just because it is absent. To
stop watching a guest or test device, retire it once; sync will not enroll that
address again.

**Hints.** Sync reports, but does not act on:

- a device you retired that is in the newest complete collection; and
- an Expected device last seen more than 30 days ago. There is no hint when
  Hobat has no reliable last-seen time.

All changes are saved together, or not at all.

A device that never reports an EUI cannot be followed when its address changes.
Its old address becomes Offline until you retire it.

### Change one device

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data health roster
PYTHONPATH=src python3 -m td_cli --datadir ./data health roster \
  --device 0011223344556677 --state retired --reason "Replaced"
```

| State | Meaning |
| --- | --- |
| `expected` | Should be online. The only state that can become Offline |
| `intentionally-offline` | Switched off on purpose |
| `intermittent` | Comes and goes. Can only be set with the CLI |
| `retired` | No longer used. Kept for its history |

Changing a device back to `expected` starts a fresh count of missed checks. Change
names with [`device-label`](help_td_cli.md#device-label).

In **Devices**, the actions are Enroll, Mark Offline, Clear Offline, Retire and
Unretire. Each changes one device after you confirm. If the answer is lost, **Retry
same request** cannot apply the change twice. If someone else changed the device
first, Hobat shows the new state and asks again.

`PATCH /api/health/roster/{device_id}?network=extpan:...` takes a JSON object:

| Field | Value |
| --- | --- |
| `action` | `enroll`, `mark-offline`, `clear-offline`, `retire` or `unretire` |
| `requestId` | A new UUID for each change. Repeating it returns the first answer |
| `expectedRevision` | The device's `revision`, or 0. An old value returns 409 |
| `contextCheckId` | Required for `enroll`: a stored check that saw the device |
| `deviceLabel` | Only for `enroll`, optional. The default is `found-<address>` |
| `reason` | Optional, at most 500 characters |

This route is not authenticated. Keep the dashboard on a trusted network or behind
an authenticated reverse proxy.

### Device facts

The device list and details also show the last known value of fields such as
address, EUI, role, partition, vendor and version, with their source and age. A
fact is updated when the source that reported it was complete in that check. These
are the latest values, also when you open an earlier night. They can be out of
date; the **Data quality** column and the details say how old they are.

Names come from the label map first, then the roster, then the device. A name used
by two devices gets a part of its address added.

## Database Upgrades

The current version is 13. An older database is upgraded by the first command that
writes health data, and the nightly run does it as a step of its own. Nothing has to
be done by hand. Commands that only read never upgrade; they tell you when an
upgrade is needed.

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data health migrate --check   # Show what would happen
PYTHONPATH=src python3 -m td_cli --datadir ./data health migrate --apply   # Upgrade now
```

1. Hobat checks that the disk has room for a copy and the upgrade.
2. It makes a verified copy of the database in `<data directory>/.migration-backups/`.
   Without that copy it does not delete anything.
3. It upgrades in one transaction. If anything fails, the database stays as it was
   and the unneeded copy is deleted. The nightly run reports an error, skips the
   steps that need health data, and tries again the next night.
4. Copies older than 30 days are deleted. The newest one is always kept.

**Version 13 deletes the older health system's saved results**: assessments,
findings, comparisons, and checks of single sources. It keeps all checks of the
combined dataset, the roster with its history, and the device facts. The rating,
changes and devices of every kept night stay the same. The nightly run then
repacks the database, which makes the file much smaller.

**To go back**, stop Hobat, replace `hobat_v1.db` with the copy, remove
`hobat_v1.db-wal` and `hobat_v1.db-shm`, and start the older version. Older versions
cannot open a version 13 database. Checks stored after the upgrade are lost.

## Purge and Backup

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data health purge --dry-run          # Preview
PYTHONPATH=src python3 -m td_cli --datadir ./data health purge --keep-days 30     # Delete older checks
PYTHONPATH=src python3 -m td_cli --datadir ./data health purge --device EXTADDR   # Forget one device
PYTHONPATH=src python3 -m td_cli --datadir ./data health purge --all              # Delete all health data
```

- By age, checks older than 10 days are deleted unless you choose another number.
  The two newest checks and the two newest complete checks are always kept, so that
  Offline still works after a break. The roster is kept.
- `--device` deletes everything about one address, including its roster entry. Add
  `--network` to limit it to one network.
- `--all` also deletes the roster and its history.
- Deleting asks for confirmation. Use `--yes` (or `--apply`) in scripts.
- Collector files, exports and backups are not changed.

The [nightly scheduler](../README.md#nightly-optional-scheduler)
purges after successful health processing. It repacks on the second Sunday of the
month, and after an upgrade that deleted data. **System → Health Purge** starts
the same cleanup by hand.

Purge does not make the database file smaller; `system database repack` does. It
needs free disk space of at least the size of the database, and no other program
using it.

Create and restore a complete data-directory backup:

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data system backups create \
  --output ./hobat-backup
PYTHONPATH=src python3 -m td_cli --datadir ./data system backups restore \
  --input ./hobat-backup --yes
```

Creation uses SQLite's backup API, excludes SQLite sidecars and transient lock
files, and writes a versioned manifest with checksums and schema version. The
output must be outside the active data directory. Restore validates all paths,
checksums, schema compatibility, and SQLite integrity before staging and
activating the replacement. Stop the web server and all writers first; restore
also refuses a database with an active writer. If validation or activation
fails, the original data directory is retained or restored.

Mounted restores keep staging and rollback copies in a temporary
`.hobat-restore-<uuid>` directory inside the mount so renames do not cross
filesystems. The mount root remains intact. An incomplete rollback or cleanup
reports the retained recovery directory and blocks further backup/restore until
it is resolved. Preserve these files for operator recovery. This handles
operation failures, not automatic recovery after power loss or `SIGKILL`;
real Home Assistant local-storage acceptance remains a separate requirement.

Backups are unredacted and may contain device identifiers, topology, labels,
network credentials from collector snapshots, and configuration. Restrict
filesystem access and treat Home Assistant backup inclusion as sensitive.

## Evidence Rules

These rules decide which cached files health may trust.

### Unified health qualification

Checks are built from the original source files that a Unified dataset names, not from
its combined rows. The Unified report records each file's digest, network and
observation time, and health verifies them again before reading. If a file was changed
or removed, the dataset must be rebuilt first; `health process` does that. mDNS adds
service details, but never decides whether a device is present.

- A router that answers ping but does not return its mesh tables counts as covered
  when exactly one network-diagnostic or topology row lists its children. Otherwise
  the CLI source is Degraded.
- In the combined dataset, a REST child table can cover such a router. The network,
  address and RLOC16 must match, and the two observations must be at most two hours
  apart.
- A child that is known only by its child ID does not prove that a named device is
  present or absent.
- Missing values stay missing. They never become zero.
- Only devices with evidence of using Thread are included. Matter devices on Wi-Fi are
  left out.

### REST Mesh Diagnostic Responsiveness

`otbr-restapi mesh-diagnostics fetch-all --diagnostic-response-fallback` is
default off and router-only. After existing mesh attempts finish, each eligible
typed failed/stopped/timed-out action with no mesh tables may receive one new
`getNetworkDiagnosticTask` through the same OTBR REST source and the exact same
extended-address destination. No RLOC16, derived IPv6 address, host route, or
ICMP ping is required. The requested basic TLVs are `extAddress`, `rloc16`,
`mode`, and `ipv6Addresses`; only the returned extended address is required for
identity matching. The task timeout is 15 seconds, polling interval 2 seconds,
and polling budget 20 seconds, plus the client's finite HTTP timeout/retry
overhead. No alternate destination, TLV retry, or indeterminate enqueue replay
is added. The full REST-only collection script explicitly enables this option;
normal dashboard Sync and quick collection do not.

The raw mesh outcome keeps its failed status, `partial` flag, original attempts,
and collected items. Separate `meshResponsiveness` evidence retains sanitized
request/action/result identity, original response time, and observed Extended
PAN ID before and after the batch. A cached row, HTTP success, or completed
action without a linked fresh matching response does not establish device
responsiveness. The original diagnostic creation time must be within the check
interval, with at most one second for timestamp precision. Missing or different
returned RLOC16 values do not invalidate extended-address responsiveness. A
failed check never proves the device offline or a firmware limitation.

The Unified build derives `coverage.restMeshDiagnostics` from bound original mesh
files/scopes and the recorded action/result, not a saved classification label.
It admits `not-provided` only with qualified same-network parent/child coverage
from bound network diagnostics no more than 7,200 seconds old at check start.
An explicit valid empty child table can establish zero children; unresolved
children cannot be repaired by a parent response. At least one router must
actually answer mesh tables and every other target must answer or qualify.
Only that mesh-completeness blocker can be removed; no table rows, counters,
neighbor links, or healthy telemetry are fabricated.

### HA controller observation times

Home Assistant files record when Hobat received the controller's cached state
(`sourceObservationKind: controller-snapshot`), not when each device was measured. A
file without a trustworthy time stays unusable for health, and rebuilding does not
repair it. Home Assistant can show that a device is available, but its silence never
makes a device Offline.
