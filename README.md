# Hobat - Thread mesh dashboard and tools

Hobat is a Thread network dashboard and command-line toolkit for collecting, visualizing, monitoring, and troubleshooting network data using a cache-first approach. It collects data from OTBR `ot-ctl`, the OTBR REST API, Home Assistant Matter Server, mDNS, Eve exports, and Thread Tools exports. The Topology view displays the network in compact, ring, tree, and hub-and-spoke layouts, while the Table view supports sorting and filtering. The Health view summarizes Thread network health and highlights issues.

[![OTBR CLI topology with a selected device and its details panel alongside the network graph.](https://raw.githubusercontent.com/jhawk42/smarthome/main/hobat/images/hobat-topology-selected-device-2026-12-01-optimized-thumbnail.png)](https://github.com/jhawk42/smarthome/blob/main/hobat/screenshots.md)

## Capabilities

- Data sources: OTBR CLI, OTBR REST API, Home Assistant Matter Server, mDNS,
  Thread Watch, Eve exports, and Thread Tools exports, with support for merged
  datasets.
- Interactive Topology and sortable, filterable Table views.
- System, Light, and Dark appearance preferences shared by dashboard and topology.
- Topology layouts: compact mesh, ring mesh, horizontal tree, vertical tree,
  and hub-and-spoke.
- Search and dataset-dependent filters for nodes, links, and diagnostics.
- Health view that summarizes network health and highlights issues for
  supported datasets.
- Editable device labels saved in the configured data directory.
- Cache-first operation that keeps routine analysis off the live mesh.
  Long diagnostic collections can take time and consume device battery,
  especially on sleepy end devices; run them deliberately or schedule them
  with cron during quiet periods.
- Cache-only, Direct-Refresh, and Auto browser modes.
- Cancellable background collection jobs with a unified pending-jobs view.
- Progressive rendering from `.partial.json` checkpoints during long jobs.
- Bounded in-memory browser activity logs.
- Consistent device identity (`rloc16`, `extAddress`) and normalized fields
  across source formats.
- Atomic snapshot writes and serialized collection jobs per source.

See [Codebase Overview](doc/codebase_overview.md), [Webpage and Server Data
Flow](doc/codebase_webpage_web_server_data_flow.md), [CLI Reference](doc/help_td_cli.md) and [Screenshots](https://github.com/jhawk42/smarthome/blob/main/hobat/screenshots.md)

## Requirements

- Python 3.11 or newer. Also tested on Python 3.14. Tested on Debian.
- Dependencies from `requirements.txt`.
- An OTBR instance for live OTBR collection for `otbr-cli` and `otbr-restapi` collection.
- Optional Home Assistant Matter Server for `ha-matter-ws` collection.
- Docker access when using the default container-based `ot-ctl` path.

Optional operator-managed inputs in data directory include:

- `Eve Thread Network Layout.evethreadlayout` from Eve app
- `diagnostics.json` from Thread Tools
- `td-static-extaddr-device-label.json` (Hobat can fill it in; see [Device Labels](#device-labels))


Install development and test dependencies from the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt -r requirements_test.txt
```

## Data Directory

All tools use one effective data directory, resolved in this order:

1. `--datadir DIR`
2. `TD_DATA_DIR`
3. `/data` when that directory exists
4. `./data` under the current working directory

The local default is created when needed. See [Data Directory Model](doc/codebase_datadirectory.md).

```bash
mkdir -p "$PWD/data"
export TD_DATA_DIR="$PWD/data"
```

## Start the Dashboard

From the repository root:

```bash
PYTHONPATH=src python3 -m td_webserver --host 0.0.0.0 --port 9165 --datadir ./data
```

Open `http://127.0.0.1:9165/`. The root redirects to `/tdash.html`.

If the port is already in use, the server logs a clear error and exits with
status 1 without a traceback. Stop the process using that port, or rerun with
another port, such as `--port 9166`, and open `http://127.0.0.1:9166/` instead.
The server does not automatically try another port.

On startup the dashboard does not fetch a dataset until **Sync** is selected. Default is **Auto**. Enable **Cache Only** before Sync to not trigger live collection. **Force Refresh** requests regeneration. Long actions return a background job that the browser polls and can cancel.

Click the **Theme** toggle in the header or **Settings > Appearance** to cycle
**System (◑) -> Light (☼) -> Dark (☾) -> System**. The icon shows the current
policy; its tooltip and accessible name include the current and next mode.
**System** is the
default and follows device appearance; **Light** and **Dark** override it.
The choice applies to this browser for this Hobat address and survives reload
when browser storage is available. Cycle back to **System** to reset the preference.
Other same-origin tabs follow changes automatically. If storage is unavailable,
an appearance-specific notice explains that the choice applies only to the
current page. Appearance changes do not Sync, refresh health, run diagnostics,
or reset topology position, selection, camera, or paused physics.

The active workspace and device-details tab use a blue icon, a subtle
background, and an inset bar; expanded workspace navigation also highlights
the active label. This is a navigation cue, not a link-quality or health
indicator. Keyboard focus remains separately outlined.

The topology physics pause/resume toggle uses compact, theme-aware button
styling; its icon and tooltip show the available action.

Select a topology device to emphasize its immediate links while keeping the
rest of the mesh visible. Clearing selection restores the current base styles,
without moving the camera or restarting physics. Active search and health-target
navigation retain their own highlighting. See [topology styling and selection](doc/dashboard_vis_node_colors.md#search-and-selection).

**Thread Network** is a primary workspace view, beside Topology, Table,
Insights, System, and Settings. Its network-dossier icon opens network
facts, Leader/Primary BBR details, device/link summaries, and partition evidence
for the loaded dataset; System retains Logs, Jobs, and Database. Topology/Table
filters do not apply to this summary and are hidden while it is active.

The **Thread Network** view includes source-backed partition identifiers
and counts of uniquely identified devices in the currently loaded observation.
Partial or conflicting membership is called out, and the counts are not a
complete mesh census. Focus or hover over a source information icon to see its
filename; viewing the panel does not collect additional data.

For a health-eligible dataset, the **Refresh Health** control in Network
Insights processes the currently loaded cached snapshot with partial input
allowed. It writes health history in `hobat_v1.db`, but does not collect source
data, update snapshots, or probe devices.

In Table view, **Health** inserts Health Status, Health Reason, and Health
Observed immediately after `deviceLabel`, before `eui`, with **More Info**
either on or off and for each column category. If `deviceLabel` is absent,
they appear before `eui`, or at the end if neither field is available.
Turning Health off restores the dataset column order.

See the [Operator Guide](doc/help_operator.md#troubleshooting-logs) for
troubleshooting logs, detailed dashboard workflows, and operational controls.

## CLI Quick Start

Run commands from the repository root with `PYTHONPATH=src`:

```bash
PYTHONPATH=src python3 -m td_cli --help

# Fast OTBR CLI snapshots
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli router-table
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli meshdiag topology
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli networkdiag multicast-network
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli networkdiag multicast-nodes

# Detailed OTBR CLI collection; includes verified ff33 multicast by default
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli networkdiag fetch-all
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli networkdiag fetch-all \
  --no-multicast-nodes
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli networkdiag fetch-all \
  --children-ping-fallback
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli meshdiag routerneighbortable
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli meshdiag childtable
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli meshdiag childip6
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-cli topology

# Explicit active device operations; neither runs as part of collection or health processing
PYTHONPATH=src python3 -m td_cli otbr-cli device ping <thread device ipv6address> --json
PYTHONPATH=src python3 -m td_cli otbr-cli device reset-counters <thread device ipv6address> \
  --counters mac --confirm --json
# Host ICMP probe of one literal address; this does not determine Thread or Matter reachability
PYTHONPATH=src python3 -m td_cli system device ping --address 2001:db8::1 --attempts 2

# OTBR REST snapshots
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-restapi devices list
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-restapi devices fetch
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-restapi diagnostics fetch-all
# Opt-in: also query parent childTable entries by RLOC16 (adds mesh load)
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-restapi diagnostics fetch-all \
  --children-expand-by-rloc
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-restapi topology

# Explicitly clear remote REST inventory; local caches and Thread membership are unchanged
PYTHONPATH=src python3 -m td_cli otbr-restapi devices clear --yes
# Then explicitly rediscover devices
PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-restapi devices fetch

# Home Assistant Matter Server snapshots
PYTHONPATH=src python3 -m td_cli --datadir ./data ha-matter-ws server-info
PYTHONPATH=src python3 -m td_cli --datadir ./data ha-matter-ws topology
PYTHONPATH=src python3 -m td_cli --datadir ./data ha-matter-ws all

# Other sources and processing
PYTHONPATH=src python3 -m td_cli --datadir ./data mdns thread
PYTHONPATH=src python3 -m td_cli --datadir ./data process-eve
PYTHONPATH=src python3 -m td_cli --datadir ./data health process-dataset \
  --dataset otbr_cli_unified --dry-run
PYTHONPATH=src python3 -m td_cli --datadir ./data health migrate-history \
  --dataset all --policy-config-dir /absolute/path/to/server/config --dry-run --json
PYTHONPATH=src python3 -m td_cli --datadir ./data merge-dataset

# Health maintenance and complete data-directory backups
PYTHONPATH=src python3 -m td_cli --datadir ./data health purge --dry-run
PYTHONPATH=src python3 -m td_cli --datadir ./data system backups create --output ./hobat-backup
```

Age-based health purge defaults to 10 days.


`system device ping` accepts only literal unicast IPv4 or IPv6 addresses. IPv6
link-local targets and zone identifiers require a later interface-aware design;
this command does not resolve names or change cached snapshots.

`otbr-cli topology` runs the complete CLI collection sequence.
[`networkdiag multicast-nodes`](doc/help_td_cli.md#otbr-cli-networkdiag-multicast-nodes)
uses the current mesh-local prefix to query `ff33`. Sleepy devices may miss
the response window, so the snapshot shows observed responders only.
See [Collection and Diagnostic Policies](doc/help_operator.md#collection-and-diagnostic-policies)
for collection costs, dataset configuration, diagnostic profiles, and fallback
behavior.

`otbr-cli device ping` sends bounded active Thread traffic and returns one
complete result. Its default timeout is 3 seconds, or 10 seconds with
`--allow-sed`; an explicit `--timeout` overrides either default.
`otbr-cli device reset-counters` is destructive, requires an explicit counter
selection and `--confirm`, and only reports `Done` as local acceptance for
transmission, not remote confirmation. Health processing does not run these
active operations.

`health process-dataset` is cache-only: it never invokes a collector or modifies source
snapshots. Remove `--dry-run` to atomically store the observation and assessment
in the Hobat-wide `hobat_v1.db`; add `--json` for machine-readable output. Use `--dataset all`
to process every active browser dataset marked `healthEligible: true`; the shared
manifest is kept in lockstep with that registry contract. Offline assessment
requires a roster of expected devices and two distinct complete observations.
Hobat can [keep the roster current](doc/thread_network_health.md#keep-the-roster-current)
for you. See [Thread Network Health](doc/thread_network_health.md).
`health migrate-history` is an explicit, backup-first maintenance operation for
replaying supported retained history; it does not collect data or infer missing
historical context from current snapshots. It resolves source contracts from a
bundled, reviewed manifest archive without Git or network access. Archive
membership does not enable old evaluators, legacy sample formats, renamed
datasets, or capability upgrades. Stop health writers and consult
[Thread Network Health](doc/thread_network_health.md) before using it.
For health-eligible datasets, the dashboard reads the current stored assessment
through bounded, read-only `/api/health/*` routes. Run `health process-dataset`
after a successful cache collection to refresh the assessment shown by the browser.
In Health Insights, Latest follows the newest assessment; choosing or stepping
through retained runs pins the shared Findings/Device Roster assessment and its
health coloring. History navigation is read-only. Same-context Refresh Health
processes the current cached files without starting a collector: a pin remains
selected, while Latest follows the resulting assessment. Comparison endpoints
remain independent. Historical roster presence and health coloring are shown
with current/last-known roster facts and the currently loaded topology/table,
not reconstructed historical layouts. See
[Thread Network Health](doc/thread_network_health.md).

Health purge commands support dry-run previews and require confirmation unless
`--yes` (or its alias `--apply`) is supplied. The alias also works for other
commands that already accept `--yes`. Age-based purge also deletes comparisons with either
endpoint older than the cutoff and all associated comparison items, including
expired pairs whose observations were already deleted. Preview counts include
both comparison tables; physical compaction remains a separate
`system database repack` command. See the
[purge and backup workflow](doc/thread_network_health.md#purge-and-backup).
Health is eligible only for CLI, REST, HA Matter and Multi-source Unified.
Focused datasets keep their selectors and cached diagnostics but no independent
health result. The backup-first `health purge-retired-results` command removes
only the seven retired datasets' findings/comparisons and current pointers;
Unified history, observations and the network roster remain intact. See the
[four-Unified cutover](doc/thread_network_health.md#four-unified-health-cutover-2026-11-04).
`system backups create` uses SQLite's backup API and writes
a checksummed full-data-directory backup outside the active data directory.
Stop the web server and all writers before `system backups restore`; restore
validates and stages the backup before replacing the data directory. Backups
are unredacted and must be protected like the source data.

`ha-matter-ws` connects to `ws://localhost:5580/ws` by default. Set
`TD_HA_MATTER_WS_HOST` and `TD_HA_MATTER_WS_PORT`, or use `--host` and `--port`,
when Matter Server is reachable elsewhere. `--uri` overrides both host and port
with a complete WebSocket URI. It is read-only and
controller-scoped: only commissioned Matter nodes are visible, sleeping or
unavailable nodes may omit diagnostics, and Wi-Fi Matter nodes do not provide
Thread telemetry. This source complements OTBR network-wide collection rather
than replacing it. The dashboard serializes Matter refreshes and serves cached
snapshots until they are stale or explicitly refreshed.

New commissioned-node snapshots record `sourceObservedAt` with
`sourceObservationKind: controller-snapshot`: when Hobat received and
reconciled HA's cached state, not when each device attribute was measured.
Native topology and Border Router data retain their upstream collection/last-seen
times. Cache-only rebuilding cannot repair old HA files that lack trustworthy
times. The `all` outcome binds empty derived arrays to the exact saved bytes;
an empty leaf result without that binding remains time-unavailable.
These observations do not establish fresh counter intervals or whole-mesh
device absence. See [HA observation times](doc/thread_network_health.md#ha-controller-observation-times).

Matter device details show reported reboot count, uptime, operational hours,
boot reason, active fault lists, endpoint-scoped bridged identity, and cached
Power Source values when available. Battery percentage is derived from the
reported half-percent units; voltage is shown in millivolts and estimated times
in seconds. Empty `EndpointList` means a node-wide power source; an absent list
has unknown scope. These values describe the saved snapshot, not a live timer or
freshness guarantee, and opening the dashboard details does not issue extra
Matter reads. Firmware is not exposed as a separate field beyond reported
software-version attributes.

### Nightly optional scheduler

The web server is the scheduler host. Don't overlap scheduled work with 
manual collection, backup, or migration. No new network or Docker-socket 
privileges are needed.

Set these variables for `td_webserver` directly or in the Compose service's
`environment`; for Home Assistant use the [add-on options](addon_hobat/DOCS.md).

| Variable | Meaning |
|---|---|
| `TD_SCHEDULER_ENABLED` | Off by default; set `1` to enable. |
| `TD_SCHEDULER_START_TIME` | Local 24-hour `HH:MM`; defaults to `04:25`. |
| `TD_SCHEDULER_KEEP_DAYS` | Optional positive override for nightly and System purge; otherwise 10. |
| `TD_SCHEDULER_DEVICE_LABEL_MODE` | `apply` (default) saves label updates, `report` only previews them, and `off` skips them. Uses cached files only. The nightly run also uses this mode for the [device roster](doc/thread_network_health.md#keep-the-roster-current). Also controls whether loading the dashboard can update labels, even when the timer is off. |
| `TD_SCHEDULER_DEVICE_LABEL_MAX_AGE_SECONDS` | Oldest device sighting that label updates use; 86400 (24 hours) by default. |
| `TD_EXT_PAN_ID` | Required when enabled; the target network's Extended PAN ID. |
| `TZ` | Normal process timezone, e.g. `America/New_York`; verify the status zone, offset and next local/UTC slot before relying on the schedule. Restart after changing it. |

**Upgrading:** label updates used to be off by default, and the roster was
changed only by hand. If the scheduler is enabled and you have not set a mode,
nightly runs now save label changes, move roster entries to a device's new
address, and enroll new devices. Set `TD_SCHEDULER_DEVICE_LABEL_MODE` to
`report` or `off` to prevent that.

Nightly and quick runs update [device labels](#device-labels) just before
`merge-dataset`, which uses the saved map to fill missing labels but keeps
labels that collectors already supplied. Unified does not overlay the map onto
raw collector labels. Unless the mode is `off`, the run also probes and
collects Thread Watch; if that service is absent, the run skips it and does
not fail.

Check the label and roster counts, conflicts, and skipped sources in
**System → Jobs**. A failed label update does not stop the later steps. If the job reports
`commit-unknown`, inspect the map before retrying; an updated backup does not
prove that the map was saved.

The timer runs the full source workflow, then cache-only Unified and health
processing, then the roster sync. It then permanently purges expired health
records if health processing succeeded, even if the roster sync failed.
On the second Sunday of the month it repacks only after successful purge.
It skips missed or busy slots, does not retry failures, runs a repeated DST
wall time once, and skips nonexistent wall times. Pause is runtime-only and
does not cancel active work. System → Jobs can monitor or cancel the job.
While the chain is active the dashboard serves cached files, rejects explicit
refreshes, and does not queue them. Cache Only does not stop the timer.

Use [`system scheduler`](doc/help_td_cli.md) to inspect the running server or
request an extra run. `run-now --apply` performs live collection and purge,
even if another timed run will follow that day. `--quick` is manual-only; it
skips some CLI and REST diagnostics and never changes the timed workflow.
Run-now does not do monthly repack. Recover explicitly after inspecting Jobs
and logs; cancellation cannot undo committed writes or establish that a
started repack did not complete.
On POSIX, collector subprocesses run in separate process groups so timeout and
cancellation can signal descendants. Cleanup is bounded; a cleanup-unconfirmed
log means pipe closure or child termination could not be established.

See [CLI Reference](doc/help_td_cli.md), [OTBR REST CLI Reference](doc/help_td_restapi_cli.md), [Thread Network Health](doc/thread_network_health.md), and [Environment Variables](doc/help_env_vars.md).

## Device Labels

Device labels are saved in `td-static-extaddr-device-label.json`, the label
map. Each record gives an `extAddress` (16 hex digits) a `deviceLabel`:

```json
[
  {
    "extAddress": "eeeaffeaffeaffe1",
    "deviceLabel": "Office Sensor"
  }
]
```

### Let Hobat fill in labels

Hobat can find devices and names in files it has already cached. It does not
contact the network. Preview the changes, then save them:

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data device-label --maintain
PYTHONPATH=src python3 -m td_cli --datadir ./data device-label --maintain --apply
```

This step:

- adds new devices and gives them the best name it can find;
- keeps a label with its device when a known EUI appears at a new address; and
- fills in missing EUIs.

**Hobat never changes a name you wrote.** It marks its own names with
`labelSource` and refreshes only those. When you edit a label, the mark is
removed and the name is yours. A device with no usable name is called
`found-<extAddress>` until you or a later update names it.

By default, nightly runs save these updates. So does an ordinary dashboard load
when the saved map is missing or stale. Set
[`TD_SCHEDULER_DEVICE_LABEL_MODE`](#nightly-optional-scheduler) to `report` or
`off` to stop both. **Cache Only** loads never change labels.

See the [CLI reference](doc/help_td_cli.md#device-label) for the sources, name
order, and exit codes.

### Edit a label

Select a device in the topology or table, open **Device Settings**, edit the
label, and apply the change. Labels are trimmed, may contain Unicode display
text, must be 1-128 characters, and cannot contain control characters. The
server atomically inserts or updates the record. When the selected record
supplies an EUI, the server records it only if the row has no EUI and no other
row owns it. A skipped EUI does not prevent saving the label. Malformed EUIs
are rejected.

With **Enhance** enabled, the static label takes precedence over collected
labels in tables, topology node labels and hover popups, and the **Keys**
section of Device details, including all Home Assistant Matter datasets.
Records without a matching static label retain their collected label or
source-specific display fallback.

Topology node hover popups show the device label and RLOC16 (or extended
address when RLOC16 is unavailable), followed by **Role**, **Vendor**, and
**Model** when present in the device record. Vendor and model accept
`vendorName`/`vendorModel` or `vendor`/`model`; absent values are omitted.
Link popups summarize LQI and, when available, Last RSSI above the link details.
Popups include supplementary metadata merged into Device details, such as
mDNS vendor and model information for OTBR topology nodes.
Use the close button in a node or edge popup to dismiss it without changing
the selected device, including on touch screens.

You can also edit a label from the command line:

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data \
  device-label --update-extaddr eeeaffeaffeaffe1 \
  --device-label "Office Sensor"
```

You can also set `--eui` or `--comment`. Replacing a different stored EUI
requires `--yes`. To import labels from a JSON file you choose, use
`--merge-input-file FILE`; add `--dry-run` to preview.

Before each save, Hobat copies the previous map to a `.bak` file. It also keeps
the map as it was before the first save of each UTC day, as
`td-static-extaddr-device-label.json.bak-YYYY-MM-DD`, for the newest five such
days. If nothing changes, no file is written.

Label updates never change the health roster. A separate nightly step uses the
map to [keep the roster current](doc/thread_network_health.md#keep-the-roster-current).

When looking up a label, current addresses take precedence over previous
addresses.

## Docker

The published container starts the dashboard on port 9165. Mount a data
directory and, only when OTBR CLI collection is required, the Docker socket:

```bash
docker run --name hobat -d \
  --network host \
  --volume "$PWD/data:/data" \
  --volume /var/run/docker.sock:/var/run/docker.sock \
  --restart unless-stopped \
  ghcr.io/jhawk42/hobat:latest
```

Set `TD_OTBR_CONTAINER_USE=0` to run `ot-ctl` locally instead of through
`docker exec`. 

For the Compose configuration, use the included environment example:

```bash
docker compose \
  --env-file examples/.env.docker.example \
  --file examples/docker-compose.yaml \
  up -d --build
```

## Home Assistant OS App

To install Hobat on Home Assistant OS (HAOS):

1. In Home Assistant, go to **Settings > Apps > Install app**.
2. Open the three-dot menu, select **Repositories**, and add
  `https://github.com/jhawk42/hobat`.
3. Select **Hobat** from the added repository and select **Install**.
4. Follow the [Home Assistant app documentation](addon_hobat/DOCS.md) to
  configure Protection mode and optional OpenThread Border Router and Matter
  Server access, then start the app and select **Open Web UI**.

Home Assistant labels add-ons as "apps" in current UI releases. The app is
supported on `amd64` and `aarch64` HAOS installations.

The Matter WebSocket default requires the container to share the host network;
otherwise run the CLI with a reachable `--uri`.

## Cache-only Unified Materialization

CLI, REST, HA Matter, and mDNS source-primary products, plus their four-source
composition, can be built from declared cached inputs without contacting collectors:

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data unify-dataset \
  --dataset otbr_cli_unified --allow-partial --json
```

Use `--dataset all` to build all five Unified products from the cache, with
the four source primaries first and Multi-source last. With `--json`, this
returns an array of the five normal per-dataset summaries; a single dataset
still returns one object. Without `--json`, each dataset has one summary line.
The command stops on the first failure with a nonzero exit status; earlier
successful builds remain committed. `--allow-partial` applies to every selected
dataset. As in Multi-source composition, `--network` selects the Thread
network without constraining the standalone mDNS service inventory.

Missing required inputs need explicit `--allow-partial`; malformed present
inputs or stale scope bindings fail without replacing the committed product.
Outputs have digest-bound reports, outcomes where applicable, and network
context. Unchanged evidence is a byte/mtime-preserving no-op. Interrupted
publication is recovered only by the next explicit build, not a read.

All five Unified products are selectable and designated source primaries.
Multi-source defaults to Unified; the other source defaults remain unchanged.
CLI and REST topology, the HA seven-file composite, and the Multi-source dynamic
merge are hidden from menus but retain explicit recipe lookup. The legacy
precomputed Multi-source option remains selectable. The catalog currently
contains 44 definitions / 40 selectable options.

## Thread Watch Devices

Hobat can cache the read-only Thread Watch `/api/devices` inventory without
contacting OTBR:

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data thread-watch \
  --host 192.168.4.77 --port 9180 devices fetch-all
```

The command makes one unfiltered request and writes
`td-thread-watch-devices.json` as a top-level array. Every original row remains
under `threadWatch`; validated identity and role projections are additional
root fields. Duplicate and identity-less rows remain independent. Hobat's
Table and Topology views hide addresses that Thread Watch marks as retired
(`threadWatch.rotated_to`); the snapshot still retains them. Devices defaults
to Topology when switching to the dataset's default view is enabled. Its
digest-bound `.network.json` companion records unknown network scope, so this
inventory is not admitted to merge authority, health, or the device roster.
[Label maintenance](#device-labels) can use its names and recently seen addresses.
Explicit child rows enrich a uniquely matching router's `children` inventory
using the child's RLOC16 router prefix and `parentExtAddress`; this derived
relationship does not add fresh OTBR mode, timeout, reachability, or link
quality evidence.

Use `TD_THREAD_WATCH_URI` for a trusted HTTP(S) review-server root, or
`TD_THREAD_WATCH_HOST` and `TD_THREAD_WATCH_PORT` (defaults `localhost:9180`).
HTTPS uses normal certificate verification. Redirects, retries, credential
URLs, and per-device requests are not used. Cache Only never starts
collection, although capability discovery can independently probe when no
valid cache exists.
Availability checks validate outcomes using each source's own format, including
HA Matter. Standalone REST diagnostic and mesh-diagnostic sweeps publish full
digest-bound outcome metadata even with `--items-only`; the flag still returns
the compatibility item array. Guarded empty sweeps retain old diagnostics.
Cache-only builds do not repair old outcomes or their scope bindings.
See the [REST collection reference](doc/help_td_restapi_cli.md#diagnostics-fetch-all).
REST `diagnostics fetch-all` expands children from current parent child tables
by RLOC by default. `--children-expand-by-rloc` remains accepted;
`--no-children-expand-by-rloc` restores the earlier no-expansion behavior.
Alternate destination modes require that opt-out. Shared REST client calls,
topology, mesh diagnostics and single-device commands retain their defaults.
REST `mesh-diagnostics fetch-all --diagnostic-response-fallback` opts into one
bounded Network Diagnostics check for each eligible failed router, using the
same extended-address destination. It records a fresh matching response
separately from failed mesh tables; no ping, RLOC target, or host mesh route is
required. The REST-only collection script enables it for full runs, not `--quick`.
Normal dashboard Sync remains unchanged. See the
[REST mesh coverage rules](doc/thread_network_health.md#rest-mesh-diagnostic-responsiveness).
CLI, REST, HA Matter and Multi-source now have dedicated health profiles;
mDNS remains enrichment-only and health-ineligible. Explicit
`health process-dataset --dataset ID` verifies original cached evidence without
collecting or rewriting the generation. Partial/degraded originals never become
fresh complete collections. See
[Unified health qualification](doc/thread_network_health.md#unified-health-qualification).
`--dataset multi_source_unified` prepares/reuses each source primary once under
one directory lock, verifies their original evidence, and writes
`td-merged-unified.json`. At least one usable source can produce an explicitly
allowed partial result; four complete sources are needed for completion.
Original raw authority, times, network/fabric boundaries and service membership
survive composition; aggregate filenames never acquire evidence authority.
Operational Matter and HAP UDP (`_hap._udp.local.`) mDNS advertisements with one
unambiguous matching Thread-device OMR
address are retained in that device's `mdnsRecords` array instead of separate
top-level rows. When the optional top-level OMR field is absent, the builder
also checks advertised IPv6 addresses against observed device OMRs, requiring
exactly one matching device without guessing the service's network identity.
Device details expose the full array under **MDNS**, including
each advertisement's fabric/node identity, properties and capture metadata.
Normal search also finds the device through its embedded service records.
Unmatched or ambiguous advertisements and other service types stay separate.
mDNS Unified remains a standalone service inventory. Advertisements sharing a
normalized usable OMR address and the same observed network scope are grouped
into one row, with all complete service records retained in `mdnsRecords`.
Distinct fabric identities are not overwritten; conflicting extended addresses
and unknown versus known network scopes remain separate. This enrichment does not
give an advertisement the device's network scope or health authority.
An accepted device observation clears a merged `relationshipOnly` marker;
relationship-only evidence or mDNS enrichment alone does not. Explicit builds
upgrade older generations to assembly-v8; coherent v2-v7 generations remain
readable without an automatic rebuild.
HA uses its [cached converters](src/ha_matter_ws_unified.py) and the commissioned
inventory plus three required topology/native inputs. A missing inventory is
explicitly partial, never repaired by a dashboard projection. Native graph time
is not refreshed by reading its cache; outcome/coverage gaps are reported
separately from materialization. HA Unified and its Multi-source contributions
admit devices with positive cached Thread diagnostic, Thread interface, Thread
topology or Border Router evidence, including Thread/Wi-Fi and Thread/Ethernet
hybrids. Validated Thread diagnostic relationships can also identify topology-only
devices. Unknown and conflicting observations are excluded, not declared
non-Thread; missing evidence can therefore hide a real Thread device. Decisions
and filtered links are recorded in `coverage.haTransportFiltering`.
Raw commissioned inventory, legacy recipes and other sources' membership are
unchanged. Unknown rows do not acquire a Thread network merely from a file
sidecar or requested network. Explicit builds upgrade to assembly-v14;
coherent older generations remain readable without automatic rebuilding.
Explicit recipe lookup, source defaults and all three same-source OTBR + mDNS
alternatives are unchanged.
See the [Unified command reference](doc/help_td_cli.md#unify-dataset).

## Tests

The authoritative default suite is offline and treats checked-in data as
immutable fixtures:

```bash
python3 -m pytest -q
```

Benchmark and live checks are explicit opt-ins:

```bash
python3 -m pytest -q -m benchmark
TD_LIVE_TESTS=1 python3 -m pytest -q -m live
python3 -m pytest -q --cov=src --cov-branch --cov-report=term:skip-covered
```

The live suite requires a configured OTBR environment. The default suite does
not require OTBR, mDNS network access, Docker, or internet access.

If `data/` is empty (for example, a fresh clone before any collection has run),
skip the small subset of tests that read checked-in snapshots from that
directory with the `requires_data_dir` marker:

```bash
python3 -m pytest -q -m "not requires_data_dir and not browser and not live and not benchmark" \
  --cov=src --cov-branch --cov-report=term:skip-covered
```

Everything else builds its own isolated data directory with `tmp_path` and
`--datadir`/`TD_DATA_DIR`, so it does not depend on the contents of `data/`.
This is also the ordinary CI selection. Coverage retains the existing 64%
combined line/branch floor in [.coveragerc](.coveragerc); Python child processes
are not instrumented, so CLI subprocess behavior is asserted directly.
Synthetic field-model and Matter merge tests remain CI-eligible; only their
three actual operator-cache readers require `requires_data_dir`. Do not run
live collection to prepare fixtures or repair an offline test.

The [cached adaptor contract test](tests/test_js_adaptor_contracts.py) checks
output shape, node styling pairs, and graph integrity without pinning network
identities or counts to an older capture. Exact role-to-style behavior is
covered by deterministic cases in the
[adaptor contract runner](tests/js/run-adaptor-contracts.mjs).

The optional Chromium smoke suite exercises the actual dashboard at desktop
and mobile sizes. It owns port 9178 and a temporary synthetic cache; it refuses
an occupied port and blocks unmatched APIs and external requests. Ordinary
pytest runs do not import Playwright or launch a browser.

```bash
python3 -m pip install -r requirements_browser_test.txt
python3 -m playwright install --with-deps chromium
python3 -m pytest -q tests/browser -m "browser and not live and not benchmark"
```

Failures retain screenshots, browser events, and traces under
`.pytest-browser-artifacts/`. CI runs this suite in a separate browser job.

## Documentation

- [Codebase Overview](doc/codebase_overview.md)
- [Webpage, Web Server, and Data Flow](doc/codebase_webpage_web_server_data_flow.md)
- [Data Directory Model](doc/codebase_datadirectory.md)
- [Dashboard Fields](doc/dashboard_ui_fields.md)
- [Topology Node Colors](doc/dashboard_vis_node_colors.md)
- [Merge Model](doc/merge_thread_device_info.md)
- [Merge Troubleshooting](doc/merge_troubleshooting.md)
- [CLI Reference](doc/help_td_cli.md)
- [OTBR REST CLI Reference](doc/help_td_restapi_cli.md)
- [Web Server Reference](doc/help_td_webserver.md)
- [Environment Variables](doc/help_env_vars.md)
- [Operator Guide](doc/help_operator.md#troubleshooting-logs)