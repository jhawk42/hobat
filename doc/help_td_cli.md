# td_cli — Command Reference

Thread Network Topology Dashboard CLI.

Run from the project root with:

```bash
PYTHONPATH=src python3 -m td_cli [global-options] <command> ...
```

---

## Global Options

| Option | Description |
|---|---|
| `-h`, `--help` | Show help message and exit |
| `--verbose`, `-v` | Select INFO logging, overriding `TD_DEBUG_LEVEL` |
| `--debug`, `-d` | Select DEBUG logging; takes precedence over `--verbose` and `TD_DEBUG_LEVEL` |
| `--log-thread-secrets` | Opt in to unredacted Thread Network Key and PSKc in OTBR REST DEBUG response-body logs only |
| `--output FILE`, `-o FILE` | Write command output to file |
| `--datadir DIR` | Data directory for JSON reads/writes (takes precedence over `TD_DATA_DIR`). If omitted and `TD_DATA_DIR` is unset: use `/data` when present; otherwise create/use `./data` under the current run directory. |

---

## Logging and Secret Redaction

`TD_DEBUG_LEVEL` accepts `DEBUG`, `INFO`, `WARNING`, or `ERROR`, ignoring case
and surrounding whitespace. The effective level is `--debug`/`-d`, then
`--verbose`/`-v`, then `TD_DEBUG_LEVEL`, then INFO. If both CLI switches are
present, `--debug` wins. An invalid environment value exits with usage status
2 only when neither CLI level switch overrides it; help-only invocations do
not validate it.

For example:

```bash
TD_DEBUG_LEVEL=' debug ' PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-restapi devices list
```

DEBUG can include HTTP traffic, response details, and `ot-ctl` diagnostics.
Thread Network Key and PSKc values are redacted by default, including REST
success/error bodies, captured child output, and active-dataset stdout. The
explicit `--log-thread-secrets` option disables redaction only for OTBR REST
DEBUG response-body logs; it never changes stdout or saved snapshots. Use it
only when the process log destination, access, and retention are controlled.

### Routine log file

The CLI also appends Python logging records to `td-cli.log` in the effective
data directory. Set `TD_LOG_TO_FILE=0` to disable this for the process and its
children; unset or `1` enables it. Any other value is a usage error during
normal execution. Help still works. A delegated `--datadir` can select the
directory if the top-level value is absent; `--output` does not select it.

JSON stdout, banners, direct stderr progress, and profiling output are not
copied. File records receive extra redaction, and REST response-body records
from runs with `--log-thread-secrets` are omitted. Logging never creates the
data directory itself; if the file is unavailable, the command continues and
stderr reports the problem. See the [data-directory model](codebase_datadirectory.md#routine-logs)
for retention, permissions, and backup behavior.

### Opt-in raw troubleshooting capture

When routine logs lack the evidence you need, wrap one short invocation:

```bash
TD_LOG_TO_FILE=0 python3 src/td_capture.py --max-bytes 8388608 -- \
  python3 src/td_cli.py --datadir ./data health purge --dry-run --json
```

The launcher announces a private local temporary directory on stderr. It
forwards stdout and stderr separately, inherits stdin, and preserves the
command's exit status, including signal exits. `stdout.capture` and
`stderr.capture` are capped separately (16 MiB per stream by default).
Truncation or capture failures are reported on stderr without suppressing the
original output. Pipes may change buffering or TTY-sensitive progress, and
the two files do not establish cross-stream ordering. File logging and raw
capture are independent; omit `TD_LOG_TO_FILE=0` to keep both.

**Raw copies can contain credentials, full JSON, and opt-in DEBUG bodies.**
Use a short troubleshooting window, then delete `stdout.capture`,
`stderr.capture`, and their announced directory. Share only reviewed,
redacted excerpts. The same launcher can wrap a
[direct server run](help_td_webserver.md#routine-logs-and-troubleshooting-capture).

### Collector observability

Collectors emit escaped `event`, `source`, `command`, and `stage` fields through
the existing INFO logger on stderr; JSON stdout and cached snapshot schemas
are unchanged. Values use JSON quoting, so embedded quotes and newlines cannot
create a second event. These lines are troubleshooting output, not a versioned
machine API. `TD_RUN_CMD`, when supplied by the local collection wrapper, adds
one `run_cmd` correlation ID per invocation; standalone commands omit it.
Finite numeric `elapsed_s` values use exactly three decimal places (for example,
`elapsed_s=0.250`) and remain JSON numbers, not quoted strings. This is log-only
formatting; unavailable values remain `null`, and cached timings are unchanged.
The existing REST CLI stdout-only mode appends `Output written to stdout`
after its JSON payload. That complete stream is not standalone JSON; the new
events do not change this legacy status line.

- `target_progress` uses a fixed stage population and monotonic elapsed seconds.
  CLI mesh tables deduplicate valid router RLOCs and report rejected inputs
  separately. Router diagnostics and child expansion are separate stages;
  repeated stages do not add up to a unique-device count.
- CLI mesh coverage distinguishes `answered`, `not_provided`, `unanswered`,
  and `legacy`. A fallback ping is not a table answer; a nonempty complete
  table run still needs at least one actual answer (`guard_passed`).
- Multicast attempt responses and cumulative unique devices are different
  counts. HA per-node timing measures normalization after controller receipt,
  not WebSocket collection latency or reachability. mDNS has a timed dynamic
  browse, not a fixed denominator. Eve enrichment skips do not mean its
  topology failed to save.
- Checkpoint events use `event="checkpoint"`, including HA and mDNS, and
  distinguish `written`, `skipped_unusable`, and
  `failed`. Final writes distinguish `saved`, `retained_previous`,
  `not_requested`, and `failed`. Each artifact is reported independently:
  an earlier save does not guarantee a later output or scope companion saved.
  Existing atomic-write, checkpoint and retained-cache rules are unchanged.
- Bulk topology/router-table, metadata/BBR, REST device discovery/download and
  single diagnostic/node/action commands also report their actual operations
  and artifact dispositions. `operation_end state="returned"` means the local
  operation returned, not that an enqueued action completed remotely.
  Composite `step_end` and `workflow_summary` report actual executed, skipped
  or not-run work, including raised aborts; command-specific fields identify
  their units. A failed publication can follow replacement of the primary JSON
  if its scope companion then fails. It does not imply rollback. A writer
  declining replacement (`retained_previous`) does not validate an older file.
- OTBR CLI prefix reads report `operation_end` with `output_state` set to
  `valid_prefix`, `empty`, `completion_only`, `invalid_prefix` or `unavailable`.
  The event does not include raw output. Multicast-neighbors also reports its
  metadata preflight's terminal `step_end` before propagating a failure.
  Empty output or `Done` alone remains an error, not a cached-prefix fallback.
- OTBR CLI subprocesses emit `transport_end` with process state/exit, monotonic
  elapsed seconds, captured stdout/stderr byte lengths (UTF-8 for decoded
  text), `stdout_empty`, `terminated`, `stderr_present` and redacted, escaped
  stderr. `terminated` is true when returned stdout ends with `Done` or
  `Error `; false means the CLI session closed early and output may be
  truncated. Arguments and stdout bodies are not included in this event.
  Unavailable captures and exit codes remain `null`, not invented zeros. Zero
  exit with stderr, blank stdout or `terminated=false` is logged at WARNING;
  ordinary returns use INFO and subprocess failures/timeouts use ERROR.
  `state="returned"` describes the local process, not valid diagnostic data.
  Existing return values are unchanged. In Docker mode, `docker exec -i` stdin
  is held open until the command exits, because socket proxies such as the
  devcontainer's socat bridge drop output after 0.5 s of silence once stdin
  reaches EOF.
- `target_outcome` uses logging-only vocabulary version 1. Request status,
  requested-data coverage, table class, response evidence and recovery are
  independent. Unknown source statuses become `other` with diagnostics; their
  original strings remain visible. An already qualified table exemption shows
  **Not provided**, but its failed request remains failed. A ping reply is not
  table recovery. Empty error placeholders do not establish absent coverage;
  unanswered or skipped targets retain unknown coverage. Recovery summaries
  include only verified existing attempts.
  Router diagnostics use `diagnostic-result-missing` when an executed attempt
  returned no matching parsed result, including a failed attempt before a
  successful fallback. This describes parser evidence, not device Offline
  status, an established timeout, or unsupported TLVs.
  A router stage with effective failures also emits one plain-English WARNING
  separating completed direct queries, missing parsed results, multicast skips
  and current topology record count. It does not claim the final snapshot was
  saved; separate write events report that. Recovered-only or fully skipped
  stages do not receive this incomplete-collection warning.
- `outcome_summary` reports per-stage `terminal_statuses` and bounded `reasons`.
  Each histogram sums to that event's `population`. Initial, expansion and
  uniquely correlated effective populations are separate; `status_phase`
  identifies which status was counted. Reasons retain source provenance, so a
  recovered device can retain its original skip reason. Never add these
  populations, or CLI child fast/detail stages, as unique devices.
  The child-level history retains attempts from every executed policy.
  REST effective correlation accounts for all base results as
  `devices + ambiguous + unmatched = base_results`; valid identities without
  matching detail remain unmatched, not silently omitted.
  `verified_attempts` and `verified_attempt_kinds` count proven attempt history,
  not extra devices or all reported requests. Incomplete history stays unknown.
  Unavailable evidence has `availability="unavailable"` without zero-filled
  counts; a known empty population legitimately has zero counts.

Existing `--no-progress` options suppress enabled per-target stderr progress,
not checkpoint publication or INFO summaries. A successful process exit or
saved snapshot does not establish complete coverage. If a command fails before
emitting a collector summary, its counts are unavailable, not zero. Correlate
any child summary with the wrapper's separate process result; the wrapper does
not inspect child output to reconstruct outcomes. The shared vocabulary does
not join identities across sources, persist new snapshot fields, alter health
authority, or change dashboard wording.

New event fields and sanitized argv never honor `--log-thread-secrets`.
Inline dataset bodies and sensitive option values are replaced, credential
URIs and labeled JSON/text secrets are redacted, and device/network identifiers
remain useful context. Sanitized argv retains argument boundaries, including
empty values; it is not a fully verbatim command. Redaction is not a guarantee
for arbitrary unlabeled secrets in unrelated third-party output.

## Command Summary

| Command | Description |
|---|---|
| `otbr-cli` | Scan OTBR CLI commands |
| `otbr-restapi` | Query OTBR REST API commands |
| `ha-matter-ws` | Collect commissioned-node and native Thread snapshots or run an explicit Matter-node diagnostic |
| `thread-watch` | Collect the passive Thread Watch devices inventory |
| `mdns` | Scan Thread-related mDNS scopes |
| `process-eve` | Parse and enhance an Eve Thread layout file |
| `health` | Process, inspect, or purge health history |
| `system` | Create or restore data-directory backups or run a bounded host ping |
| `source-probe` | Run a fresh live readiness probe for one supported collector source |
| `unify-dataset` | Materialize a declared source-primary product using cached inputs only |
| `merge-dataset` (`merge-data`) | Merge Thread (otbr-cli, otbr-restapi, eve, mdns) sources into one cache file; `merge-data` is a compatibility alias |
| `device-label` (alias `merge-extaddr`) | Read or upsert one device label, or bulk-merge missing extaddr entries into the static map |

---

## Commands Usage

### `source-probe`

```bash
PYTHONPATH=src python3 -m td_cli source-probe --source otbr-cli --json
```

Supported sources are `otbr-cli`, `otbr-restapi`, `ha-matter-ws`, and
`thread-watch`. This
explicit live-only command reuses the bounded source capability probes, but
does not inspect cached files, reuse earlier probe results, or read/write the
data directory. The dashboard capabilities endpoint remains cache-first:
its `cached` state does not establish live reachability.

| Exit status | Meaning | JSON state |
|---|---|---|
| 0 | Probe succeeded; attempt collection | `live` |
| 1 | Source unavailable or response unusable; skip collection | `probe-failed` |
| 2 | Invalid configuration, usage, or probe execution error | `probe-error` for completed error reports; usage errors print help to stderr |

`--json` writes one result to stdout without CLI banners; logging stays on
stderr. Usage errors and unexpected dispatcher failures may emit only stderr
and status 2. For example:

```json
{"source":"otbr-cli","state":"probe-failed","probe":{"state":"failed","reason":"docker-unavailable"}}
```

Branch on the exit status rather than grepping output. The scripts log the
JSON directly for diagnostics; consumers can extract a failed probe's reason
with `jq -er '.probe.reason'`. Stable failure reasons include `unreachable`,
`docker-unavailable`, `executable-unavailable`, `command-failed`,
`invalid-response`, `detached`, and `disabled`; errors use `invalid-configuration` or
`probe-execution-error`. Preflights reject invalid configured ports instead
of silently falling back to defaults. `TD_OTBR_CONTAINER_USE` must be `0` or
`1`, and a configured container name must not be blank when container use
is enabled. Configuration/probe error logs omit endpoint and exception values
that might contain credentials.

These are readiness checks, not mesh-health checks or guarantees that every
collection command will succeed. CLI checks `ot-ctl state`, accepting a single
role with an optional trailing `Done` line. Only `child`, `router`, and `leader`
pass. `detached` and `disabled` fail with exit status 1 and retain the detected
role in `probe.reason` for operator diagnostics, for example:

```json
{"source":"otbr-cli","state":"probe-failed","probe":{"state":"failed","reason":"detached"}}
```

The shared dashboard probe uses the same role checks and failure reasons;
cached evidence still bypasses live probing. REST reads node state; HA Matter
opens a WebSocket and validates its server-info handshake; Thread Watch makes
one bounded `/api/devices` request and validates its envelope without saving
the body. They do not run diagnostics or mDNS discovery. mDNS and system have
no equivalent endpoint preflight and are not accepted sources.

The local full and quick collection scripts probe each supported source once,
immediately before its collection block. Unavailable sources are skipped;
configuration/execution errors are reported separately. Both retain cached
snapshots, continue with later sources, and always attempt mDNS normally.
REST still verifies the active dataset's Extended PAN ID before collecting
other REST snapshots. A collector failure is logged and recorded even after
a successful preflight; a later successful command cannot erase it.
Final per-source summaries distinguish `collected`, `skipped`, and `failed`.

Skipped/failed collection does not prevent the existing cache-only Unified
and health stages from using retained evidence under their `--allow-partial`
policy. Their success does not mean skipped sources were refreshed. The final
script status is 1 for unavailable/skipped sources, collection failures, or
Unified/health failures, and 2 for preflight errors (which take precedence).
Final elapsed-time output and the full script's tabular exports are retained.

See [collection script modes](../script/TD-FETCH.md) for usage and logging.

### `unify-dataset`

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data unify-dataset \
  --dataset otbr_cli_unified --allow-partial --json
```

Implemented targets: `otbr_cli_unified`, `otbr_restapi_unified`,
`ha_matter_ws_unified`, `mdns_unified`, and `multi_source_unified`.
Use `--dataset all` to build all five, in the order listed above. The
Multi-source build reuses the already prepared source primaries when unchanged.
`--allow-partial` applies to every target. In `all` mode, `--network` applies
to the Thread source primaries and Multi-source, not the standalone mDNS service
inventory, matching Multi-source's dependency handling. `--json` returns an
array of normal per-dataset summaries for `all`, retaining the single-object
result for an individual target. Human-readable output has one line per target.
The first failure stops the command with exit status 1 and no summary output;
earlier successful builds remain committed rather than being rolled back.
All five are selectable source primaries; fast defaults remain unchanged.
Retirement of overlapping selectors is coverage-gated; see the
[current rollout limits](../README.md#cache-only-unified-materialization).
CLI, REST, HA Matter and Multi-source have dedicated qualified health profiles;
mDNS remains enrichment-only and health-ineligible. Building does not process
health: request `health process-dataset --dataset DATASET_ID` explicitly after building.
Health verifies the bound original cached inputs; stale/missing originals need
an explicit cache-only rebuild, not a live refresh. Partial/degraded originals
do not become fresh complete collections. See
[Unified qualification and retained evidence](thread_network_health.md#unified-health-qualification).
This does not change legacy collector or merge
commands, fast defaults, or existing health profiles.

The local full and quick collection scripts build the four source primaries,
then build Multi-source once only if all four commands succeed. Health runs
only after successful Unified materialization. A failed Unified or health
command makes the script exit nonzero, while final elapsed-time output and
the full script's tabular exports are still produced.

Multi-source prepares/reuses the four catalog-owned source-primary generations
once under the outer build lock. It verifies reports, companions and original
raw inputs, then replays only their admitted raw observations through the same
normalizers/merge policies so an aggregate filename never supplies a rank.
It preserves scoped Thread devices, distinct Matter fabrics, uncertain HA
members and uncorrelated services. Confirmed non-Thread HA contributions are
filtered by the same policy as HA Unified; other sources are unaffected.
Native links are rebound to final committed row IDs.
An operational Matter or HAP UDP (`_hap._udp.local.`) mDNS advertisement with
one matching Thread-device OMR address is embedded in the device's `mdnsRecords`
array. Without an explicit service OMR field, usable IPv6 addresses from
`serviceInfo.addressesParsed` and `serviceInfo.ipv6Addresses` are compared against
observed device OMRs. Exactly one device must match across all advertised
addresses; explicit OMR evidence takes precedence. The array preserves
individual fabric/node identities, capture data, original scope and lineage;
it never overwrites the device's identity or Matter fields. Invalid/unspecified,
multicast, link-local or loopback addresses cannot correlate services. Conflicting
addresses/scopes or multiple device candidates retain standalone service rows.
Genuine relationship-only placeholders cannot receive advertisements. Accepted
device observations clear that marker without modifying the original evidence.
Assembly-v8 applies these corrections on an explicit build, including when raw
inputs are unchanged; coherent v2-v7 generations remain readable.
Other source-primary recipes are unchanged; mDNS Unified has no Thread inventory
and groups services sharing a normalized usable OMR address within exactly the
same observed network scope. Every complete advertisement, fabric/node identity,
capture time and source lineage remains in `mdnsRecords`, without flattening
service-specific fields into the summary. Conflicting extended addresses,
unknown versus known scopes and invalid/unspecified/multicast/link-local/loopback
addresses remain separate. Multi-source still consumes the original services
independently. See the [merge contract](merge_thread_device_info.md).
Known mismatched sources are excluded with reasons; without four complete
sources, publication needs `--allow-partial`. No usable source is an error,
including when an older output remains on disk.

The opt-in catalog group can also be requested with
`merge-dataset --include-groups unified [--allow-partial]`. It dispatches the same
safe composer and fixed Unified artifacts, never the legacy merged output.
It cannot be combined with other groups, arbitrary files/output overrides or
legacy merge-policy options. Use `unify-dataset` for observed network selection.
The legacy default `full` group is unchanged.

HA requires its commissioned-device inventory, derived topology, native Border
Routers and native network topology. Optional diagnostics/dashboard projections
enrich these inputs; they never make a missing inventory complete. Original HA
outcomes are checked for status, counts, capture association and observed scope;
their gaps degrade evidence without hiding usable rows. A malformed present
outcome still aborts publication. Native graph collection/discovery time stays
distinct from wrapper read/build time, and raw-file mtime fallback is explicitly
degraded evidence. Safe identity is emitted only for one unambiguous observed
network (or an explicit observed selection). Unknown rows remain unscoped
unless they carry independently validated Thread identity.
Native link endpoints bind to committed row IDs; unresolved/ambiguous endpoints
remain explicit coverage/conflicts, never arbitrary connections.

Assembly-v14 admits HA observations only with positive cached Thread diagnostic,
validated Thread interface, native Thread topology or Border Router evidence,
including unambiguous Thread diagnostic topology relationships. Thread-capable
hybrids remain; Wi-Fi/Ethernet backhaul does not exclude a Thread Border Router.
Unknown and conflicting observations are excluded without being labeled
non-Thread. Missing or incomplete evidence can hide a real Thread device.
Raw inventory and legacy datasets are not filtered.
`coverage.haTransportFiltering` records per-input admitted/excluded observation
counts, unknown/conflicting subsets, decision dispositions, reasons and filtered-link
reasons; these are not unique final device counts or collection failures.
Explicit rebuilds upgrade unchanged caches; old-generation reads and stored
health reproduction retain their original semantics. Filtering is cache-only,
not proof of current connectivity or permission to remove expected-roster rows.

| Option | Meaning |
| --- | --- |
| `--dataset ID` | One canonical Unified target; no aliases or arbitrary recipes |
| `--network extpan:0123456789abcdef` | Select an observed, nonzero, lowercase Extended PAN ID; never assigns scope to unknown rows |
| `--allow-partial` | Permit usable inspection data with missing required source/network coverage |
| `--json` | Emit one summary object, including materialization/health state, generation, artifacts, row/relationship-entry counts, coverage, and no-op state |

No live, refresh, host, retry, arbitrary-input, output-override, or
Thread-secret flags are accepted. Logs go to stderr. Exit status is 0 for
published/unchanged complete or explicitly permitted partial results, 2 for
invalid arguments, and 1 for input/identity/publication failures. A successful
partial build is not a completeness or health-eligibility claim.
`healthState` describes evidence readiness, not a network-health assessment
or catalog health eligibility.

Rows remain arrays. Reports bind every row, network, identity and outcome
artifact; original source names/times and per-record/field lineage remain in
the report. Raw-file mtime fallback is explicit. Missing optional inputs are
reported; malformed present optional inputs fail. Unchanged evidence preserves
all output bytes and mtimes. A directory-wide advisory lock serializes separate
CLI/server builds. Report-last publication retains recovery copies; only an
explicit subsequent build recovers an interrupted generation. Cache Only and
normal reads never repair it.
`linkCount` counts canonical relationship entries (including Route64 and
child/neighbor tables), not deduplicated rendered canvas edges.

### `otbr-cli`

```text
td_cli otbr-cli {thread-network-info,router-table,bbr,meshdiag,networkdiag,device,topology} ...
```

`otbr-cli topology` runs seven steps in order: thread network info, router
table, meshdiag topology, networkdiag multicast-network, networkdiag fetch-all,
meshdiag router-neighbor tables, and meshdiag child tables. It attempts every
step and returns the first non-zero step result.

### `otbr-cli device`

```text
td_cli otbr-cli device ping IPV6 [--source IPV6] [--size BYTES] [--count COUNT]
                           [--interval SECONDS] [--hop-limit HOPS] [--timeout SECONDS]
                           [--allow-sed] [--json]
td_cli otbr-cli device reset-counters IPV6 --counters {mac,mle,both} --confirm [--json]
```

These are explicit active operations and never run during collection, Sync, or
`health process-dataset`. Both accept only unicast IPv6 addresses without zone
identifiers. Ping is blocking and bounded below the 30-second OTBR command
ceiling; omitted values use documented positional defaults. `--allow-sed`
acknowledges active traffic to a sleepy end device.

Counter reset is destructive. It maps `mac`, `mle`, and `both` exactly to TLVs
`9`, `34`, and `9 34`. Terminal `Done` means OTBR accepted the request for
transmission; it does not prove the remote device applied the reset. A response
that reports unsupported TLVs fails without fallback.

### `otbr-restapi`

```text
td_cli otbr-restapi [global-forwarded-options] {download,node,devices,diagnostics,actions,mesh-diagnostics,topology} ...
```

### `ha-matter-ws`

```text
td_cli ha-matter-ws [source-options] {server-info,device,devices,thread,network-topology,diagnostics,mesh-diagnostics,topology,dashboard,all} ...
```

Source options include `--host`, `--port`, `--uri`, `--connect-timeout`,
`--request-timeout`, `--settle-timeout`, `--output`, and `--no-progress`.
Host and port default to `TD_HA_MATTER_WS_HOST` and `TD_HA_MATTER_WS_PORT`, then
`localhost` and `5580`; `--host`/`--port` override those values, and `--uri`
overrides the complete endpoint. `devices`, `diagnostics`, and `mesh-diagnostics`
provide `get` and `fetch-all` commands; `devices` also provides `list`.
`topology` writes the canonical topology snapshot, while `all` performs one
inventory transaction and writes every fixed snapshot plus the collection
outcome. `dashboard` writes the dashboard data bundle. `--output` applies only
to leaf commands.

Commissioned-node records and dashboard envelopes retain one `sourceObservedAt`
and `sourceObservationKind: controller-snapshot` per successful inventory
transaction. This is the time Hobat received/reconciled the controller cache,
not the measurement time of every cached attribute. Normalization, checkpoints,
final saves, and cache-only processing do not refresh it. The `all` outcome's
`artifactObservations` binds each derived array/dashboard to its exact saved
SHA-256, record count (dashboard device count), and observation time. An empty
leaf array cannot carry its own time and remains time-unavailable without a
matching composite binding. Leaf collection never overwrites that composite
outcome; stale bindings remain explicit rather than blessing replacement data.
Native upstream times remain separate. Existing legacy caches stay usable but
retain their original timing limitations; reprocessing cannot invent provenance.

`device ping` is a separate active diagnostic against one commissioned Matter
node; it is not run as part of snapshot collection:

```text
td_cli ha-matter-ws device ping --node-id NODE_ID [--attempts N]
```

The node ID is required and attempts default to one. See the
[web-server data-flow guide](codebase_webpage_web_server_data_flow.md#device-diagnostics)
for the dashboard's separately gated device-action API.

Native Thread network products are explicit, schema-gated commands and are not
included in `all`:

```text
td_cli ha-matter-ws thread border-routers
td_cli ha-matter-ws thread diagnostics list
td_cli ha-matter-ws thread diagnostics get --ext-pan-id HEX [--force]
  [--collection-timeout SECONDS]
td_cli ha-matter-ws network-topology [--refresh]
  [--refresh-timeout SECONDS]
```

`thread border-routers` saves the passive mDNS-discovered Border Router
inventory to `td-ha-matter-ws-thread-border-routers.json`, with its outcome in
`td-ha-matter-ws-thread-border-routers.outcome.json`. `thread diagnostics list`
saves Matter Server's immediately returned diagnostic cache to
`td-ha-matter-ws-thread-diagnostics.json`, with its outcome in
`td-ha-matter-ws-thread-diagnostics.outcome.json`, and then closes the one-shot
connection. Issuing the list command also starts Matter Server's background
refresh; the saved wrapper and outcome therefore report
`backgroundRefreshStarted=true`, and batch freshness comes from each upstream
`collectedAt` value rather than the file write time. Use the saved JSON file for
a side-effect-free cache read.

`thread diagnostics get` collects one Extended PAN ID, normalized to lowercase,
and follows matching `thread_diagnostics_updated` events until the batch is
complete, terminal-partial, or the total deadline expires. The default
`--collection-timeout` is 45 seconds and includes the request, progressive
events, validation, and connection close. Transient and terminal partials are
saved to `td-ha-matter-ws-thread-diagnostics.partial.json`; only a complete
batch replaces `td-ha-matter-ws-thread-diagnostics.json`. A complete result
removes the partial checkpoint. `--force` asks Matter Server to replace its
current per-network collection and can create additional Thread network load;
avoid concurrent forced invocations for the same network.

`network-topology` saves Matter Server's native schema-13 graph to
`td-ha-matter-ws-network-topology.json`, with its outcome in
`td-ha-matter-ws-network-topology.outcome.json`. It is separate from Hobat's
canonical `topology` command and is not included in `all`. By default it sends
`refresh=false` and uses Matter Server's current attribute cache. `--refresh`
explicitly re-reads diagnostics from online Matter nodes before rebuilding the
graph and can create radio and device load; its default `--refresh-timeout` is
60 seconds. The one-shot command uses the correlated response and does not wait
for `network_topology_updated` events.

Normal output excludes Matter credentials. Collection is read-only and limited
to nodes commissioned to the connected controller. Missing diagnostics on an
unavailable or non-Thread Matter node are not treated as zero values.

### `thread-watch`

```text
td_cli thread-watch [source-options] devices fetch-all
```

Source options are `--host`, `--port`, `--uri`, `--connect-timeout`,
`--request-timeout`, `--datadir`, `--output`, `--no-progress`, `--debug`, and
`--no-stdout-json`. An explicit `--uri` is a root HTTP(S) URL and wins over
host/port. Otherwise explicit host/port values combine with
`TD_THREAD_WATCH_HOST`/`TD_THREAD_WATCH_PORT` and the `localhost`/`9180`
defaults. With no explicit host/port, `TD_THREAD_WATCH_URI` is used when set.
Blank configured values are errors rather than fallbacks.

`fetch-all` makes exactly one unfiltered `GET /api/devices`. It disables
redirects and retries, validates UTF-8 JSON and the complete `devices`
envelope, rejects credential-bearing field names, and bounds the decompressed
body at 16 MiB. It writes `td-thread-watch-devices.json` as a top-level array
after preserving every source object under `threadWatch`. Validated root
projections include `extAddress`, `rloc16`, `deviceLabel`, parent fields, and
positive router/Border Router/leader flags. Malformed raw values remain
inspectable and produce value-free projection warnings.
After projection, an explicit child row is attached to a unique parent router
when `parentExtAddress` matches and the child's RLOC16 encodes that router's
RLOC16. The parent gains an OTBR-style `children` record containing only child
ID, RLOC16, address, label, and role. No mode, timeout, availability, or link
quality is inferred.

The final and `td-thread-watch-devices.network.json` companion are published
under a process lock. The companion always declares unknown network scope and
binds the exact final bytes with SHA-256. Failures before publication retain
the previous pair. A companion-write failure returns `7`; a changed final is
not described as rolled back. If the output directory cannot be prepared,
the command also returns `7`, before making any request.

Normal stdout is the final JSON array. `--no-stdout-json` is for the web-server
job so it does not capture the household inventory in subprocess logs. Thread
Watch is passive recorder state, not fresh OTBR evidence: PAN, parent,
reception, quiet, HA, and key-history values gain no Unified, merge, roster, or
health authority.

### `mdns`

```text
td_cli mdns [--browse-timeout SECONDS] [--ext-pan-id ID] [--haptcp] [--write-scope-snapshots] [--mattertcpsupported] [SCOPE]
```

The owning mDNS parser uses a 3-second idle timeout unless
`TD_MDNS_BROWSE_TIMEOUT` or `--browse-timeout` overrides it. `--haptcp` adds
`_hap._tcp.local.` for `thread` or `hap`; `--mattertcpsupported` includes
`_matter._tcp` records whose `T=1` TXT value reports TCP support.
`--ext-pan-id` supplies an operator identity only when the selected scope has no
observed MeshCoP Extended PAN ID. It also works on
`td_cli otbr-cli thread-network-info --ext-pan-id ID`; an observed value wins
and a disagreement is logged. The `TD_EXT_PAN_ID` environment fallback applies
only when writing collector scopes; operator values never select the merge
output network. IDs accept 16 hex digits,
`0x`-prefixed or byte-separated hex, or exact decimal text. Use strings for
large IDs in JavaScript; unsafe numeric values lose precision.

`--write-scope-snapshots` writes the `br`, `hap`, and `matter` snapshots from
the same records collected by a `thread` browse.

A checkpoint or discovery-shutdown failure stops the browse, closes discovery,
and returns `3` without replacing final/split snapshots or their scope files.
Already saved usable checkpoints remain available. Ctrl+C still publishes
collected records when no failure occurred.

OMR address enrichment uses the full `prefix_omr`/`prefixOmr` IPv6 CIDR, not the
shortened legacy display prefix. Legacy-only or conflicting evidence produces
a warning and skips enrichment without discarding records or making an extra
live query. Cache field names and shortened display values are unchanged.

Final collector snapshots have sibling `.network.json` files containing
provenance and the snapshot SHA-256. Merge excludes known cross-instance and
digest-mismatched inputs, treats missing sidecars as unknown instance, and
reports exclusions in the merge report. The merged record file remains an array.

### `process-eve`

```text
td_cli process-eve ...
```

### `health`

```text
td_cli health process-dataset --dataset DATASET [--allow-partial] [--dry-run] [--json]
td_cli health process-dataset --dataset DATASET --reconcile-roster-from-label-map
                              [--dry-run | --yes | --apply] [--json]
                              [--export-latest [FILE]]
td_cli health compare --before-assessment ID --after-assessment ID [--dry-run] [--json]
td_cli health migrate (--check | --apply) [--json]
td_cli health migrate-history --dataset all|DATASET [--network NETWORK_ID]
                              [--policy-config-dir DIR] [--allow-policy-change]
                              [--dry-run] [--backup-output DIRECTORY] [--yes | --apply] [--json]
td_cli health purge [--keep-days DAYS] [--dry-run] [--yes | --apply] [--json]
td_cli health purge-all [--dry-run] [--yes | --apply] [--json]
td_cli health purge-by-device --device EXTADDR [--network NETWORK_ID]
                              [--dry-run] [--yes | --apply] [--json]
```

`process-dataset` assesses approved cached snapshots without starting
collection. `compare` compares two stored assessments. `migrate-history`
replays validated retained evidence after an operator-managed backup; run it
only in a health-writer maintenance window. The processing command also
supports roster administration and policy options; see
[Thread Network Health](thread_network_health.md) for its full contract and
examples.

`health migrate --check` reports the schema-only migration plan without
writing. `--apply` applies supported schema operations using a verified
SQLite-only recovery copy under `<datadir>/.migration-backups/`; writable store
startup can apply the same online migrations automatically. Schema migration
does not replay history. Recovery copies are excluded from directory backups
and preserved by restore.

`health backfill-roster-eui` previews missing EUIs for existing devices in one
network from a retained, producer-bound OTBR sweep. The output is always JSON.
Keep both the evidence and saved preview private.

```sh
td_cli health backfill-roster-eui --network "$NET" --evidence-dir "$CAPTURE" > "$PREVIEW"
td_cli health backfill-roster-eui --network "$NET" --evidence-dir "$CAPTURE" \
  --apply --from-preview "$PREVIEW" --all-eligible
```

Review the preview before applying. Use repeated `--select ID` instead of
`--all-eligible` to restrict the batch to reviewed `fill-eui` candidates.
For a nonempty apply, the command takes a verified SQLite backup and adds the
aliases in one transaction (including the v10-to-v11 upgrade if needed).
Changed evidence or roster identity facts require a fresh preview. A fresh
preview after a successful import reports matching aliases as no-ops.
Normal roster EUI facts take precedence; list/detail reads expose the alias
provenance and flag disagreement. The import does not change timestamps of
observations, roster membership, assessments, Unified, or device labels.

Roster writes are network-scoped. `--roster-label` without `--roster-state`
preserves the existing designation and monitoring epoch. Setting
`--roster-state expected` explicitly reactivates a non-Expected device and
starts a fresh absence-monitoring epoch; equal label/state updates are no-ops.
Importing the static label map is additive: it does not clear
Intentionally Offline or Retired designations. Retired remains retained until
explicitly returned to Expected. The dashboard exposes the same confirmed
per-device lifecycle transitions through `PATCH /api/health/roster/{device_id}`;
that mutation route is not authenticated, so protect it with the same trusted
network or authenticated reverse-proxy boundary as other API mutations.

Age purge defaults to 30 retained days and uses an exclusive UTC cutoff.
`purge-all` removes health-domain records and roster entries but preserves the
shared database, migrations, and non-health tables. Per-device purge preserves
shared observations but invalidates assessments derived from affected
observations. Purge does not remove identities from collector snapshots,
exports, or existing backups.

### `system scheduler`

```text
td_cli system scheduler status --server-url URL [--json]
td_cli system scheduler list --server-url URL [--json]
td_cli system scheduler run-now --server-url URL --apply [--quick] [--json]
td_cli system scheduler pause --server-url URL [--json]
td_cli system scheduler resume --server-url URL [--json]
td_cli system scheduler cancel JOB_ID --server-url URL [--json]
```

Use the running server's URL, including any deployment prefix. `--datadir`
is not accepted: the server owns that choice. `status` and `list` do not
start collection. Pause is runtime-only and does not cancel active work.
Run-now performs live collection and a gated purge (default 10 days, unless
overridden on the server); a timed run can still follow that day. `--quick`
skips the CLI mesh tables and two REST fetch-all commands and disables CLI
child expansion; scheduled runs always use the full workflow. Run-now never
does monthly repack. A printed job ID means accepted, not completed.

### `system database repack`

```text
td_cli [--datadir DIRECTORY] system database repack
```

Rebuilds `hobat_v1.db` in the effective data directory with SQLite `VACUUM;`,
reclaiming unused pages without changing stored records or the schema. The
database must already exist. Repacking requires exclusive database access; if
another process is using it, stop that process and retry.

Before opening the database, the command checks free space on the database's
filesystem. It requires at least the current database file size in free space;
otherwise it reports the required and available bytes and exits without
repacking. Failure to inspect disk space also stops the command. This is a
minimum check, not a guarantee: SQLite temporary/journal files and concurrent
disk use can require additional space.

### `system backups`

```text
td_cli system backups create --output DIRECTORY [--json]
td_cli system backups restore --input BACKUP [--yes | --apply] [--json]
```

Create writes a versioned, checksummed copy of the complete effective data
directory and snapshots `hobat_v1.db` through SQLite's backup API. Routine
entry-point logs and their `.1` generations are excluded; other `.log` files
are still copied. The output
must not already exist or be inside the active data directory. Restore requires
confirmation, validates checksums and database integrity, stages the complete
replacement, and refuses an active database writer. Stop the web server and all
writers before restore. Backups are unredacted and can contain credentials.

Mounted-directory restores stage and retain rollback copies on the target
filesystem without replacing the mount root. If rollback or cleanup cannot
finish, the error identifies a `.hobat-restore-<uuid>` recovery workspace.
Inspect and recover it before another backup or restore; do not delete recovery
copies blindly. Handled activation failures roll back; automatic recovery after
power loss or forced termination is not provided.

`otbr-cli thread-network-info` rejects error-shaped, empty, or malformed active
dataset responses with exit code `5`, retaining the previous final and scope
companion. Runtime failures still return `3`.

### `system device ping`

```text
td_cli system device ping --address IP [--family {auto,ipv4,ipv6}]
                           [--attempts N] [--timeout SECONDS]
                           [--deadline SECONDS]
```

This runs a bounded host ping to a literal IP address. It is separate from
OTBR or Matter device actions.

### `merge-dataset`

```text
td_cli {merge-dataset,merge-data} ...
```

### `device-label`

`--maintain --network extpan:<id>` previews EUI-aware changes from cached
diagnostics without writing the map or collecting data. The preview uses a
seven-day age limit by default; override it with `--max-evidence-age`.
It reports whether evidence used a capture timestamp or file mtime. New
identities get a `found-<extAddress>` label unless a different
`--fallback-device-label-prefix` is supplied.

```bash
python3 src/td_cli.py device-label --maintain --network extpan:0011223344556677 \
  --json --report label-maintenance.json
python3 src/td_cli.py device-label --maintain --network extpan:0011223344556677 \
  --json --apply-preview label-maintenance.json --select CANDIDATE_ID
```

Repeat `--select` for each reviewed change. Apply rejects stale reports and
unknown or blocked selections. Moves preserve the old primary in history;
an observed old primary can block a move even without an EUI. A successful
write backs up the previous map. This command does not change the existing
bulk import, `--sync-eui`, or health-roster workflows.

Use `--json --summary` for counts and source outcomes without per-row
details. Add `--auto-apply` to apply the eligible decisions in one locked
transaction (default evidence age: 24 hours). This mode can use retained
CLI fetch-all and multicast snapshots and direct REST fetch-all results,
including individually qualified results from partial collections. REST
items and list exports cannot authorize changes by themselves. A missing
or unknown network companion is reported as operator-assumed; a bad
companion or one for a different network blocks the operation.

The dashboard's ownership-aware save uses `device-label --save-label
<extAddress>` with a JSON request on stdin. The request carries `deviceLabel`
and optional `observedEui`, `comment`, and `confirmation`. A confirmation
uses the `action` and `revision` returned in a proposal for the same draft.
The map is not modified until any required confirmation has been revalidated
under the map lock. This is separate from the legacy `--update-extaddr`.

The new JSON operations report a version, mode, status, and commit state.
Exit codes are 0 for evaluation or success, 2 for invalid inputs or stale
reviewed maintenance, 3 for a busy map, 4 for I/O/transaction failure, and
5 for a rejected or pending ownership change.

```text
td_cli device-label [--read-extaddr EXTADDR | --update-extaddr EXTADDR]
                    [--device-label DEVICE_LABEL] [--eui EUI | --observed-eui EUI]
                    [--comment COMMENT] [--yes | --apply]
td_cli device-label --suggest-ha-matter --network NETWORK_ID
td_cli device-label --suggest-hap CAPTURE_DIR --network NETWORK_ID
td_cli device-label --compare-eve CAPTURE_DIR --network NETWORK_ID
td_cli device-label [bulk-merge-options] [--dry-run]
```

`merge-extaddr` is a compatibility alias for `device-label`.
Single-record operations use the configured data directory's
`td-static-extaddr-device-label.json`:

```bash
# Read one mapping without writing.
PYTHONPATH=src python3 -m td_cli --datadir ./data \
  device-label --read-extaddr 4e866ce96501b9ed

# Update an existing mapping or insert it when absent.
PYTHONPATH=src python3 -m td_cli --datadir ./data \
  device-label --update-extaddr 4e866ce96501b9ed \
  --device-label "Office Sensor"
```

Read success writes one JSON object to stdout, including stored `eui`,
`comment`, and `lastUpdated` when present:

```json
{"deviceLabel": "Office Sensor", "extAddress": "4e866ce96501b9ed"}
```

Upsert success adds an `operation` field:

```json
{"deviceLabel": "Office Sensor", "extAddress": "4e866ce96501b9ed", "operation": "updated"}
```

`--eui` accepts a nonzero 64-bit hexadecimal EUI (with optional colons or
hyphens). Replacing a different stored EUI requires `--apply` or `--yes`;
neither flag permits taking another row's EUI. `--comment ""` clears a
comment. `--observed-eui` is best effort; its `euiOutcome` reports whether
the observation was recorded, matched, or skipped.

Changed rows receive UTC `lastUpdated`. Real writes serialize under a
per-map lock (exit `7` if busy) and keep one previous `.bak` copy. No-op edits
leave the original map and backup untouched. Bulk merges still write by
default; `--dry-run` previews them without locking or writing. New
name-derived labels omit their declared DNS-SD service suffix.

EUI sync defaults to a cache-only JSON preview. Specify the network as
`extpan:<16-hex-digits>` and optionally select `--source health-roster`
instead of `cache`. The default maximum evidence age is seven days; use
`--max-evidence-age SECONDS` to change it. Without explicit capture
directories, sync only fills missing EUIs with qualified cache evidence.
Roster evidence is report-only.
Direct REST results must match their diagnostic item's creation time and fall
within the recorded collection interval.
Return, duplicate merge, and `--keep` are not enabled.

Each default cache preview candidate includes an `explanation` alongside its
`state` and `reason`. `already-matching` means qualified cache evidence
matches the stored EUI at that address; it needs no write. A stored EUI
without a qualifying observation is `ineligible` with reason
`no-qualified-observation`. `unproven-succession` means the same EUI is
associated with multiple addresses, not that an address move has been proven.
Conflicting values are reported separately. Roster projections are not
qualified cache observations.

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data device-label \
  --sync-eui --network extpan:0011223344556677 > label-sync-preview.json
# Inspect the preview before applying anything. Use --select ID (repeatable)
# instead of --all-eligible to apply only specific reviewed candidates.
PYTHONPATH=src python3 -m td_cli --datadir ./data device-label \
  --sync-eui --network extpan:0011223344556677 --apply \
  --from-preview label-sync-preview.json --all-eligible
```

Repeat the same source and evidence age options on apply. Changes
to the map, evidence, or candidate decisions invalidate the preview.
Previews generated before the status and explanation changes must be
regenerated before apply.

To preview a label move, supply retained `--before-capture` and
`--after-capture` directories. They must include `run.meta`, the diagnostic
snapshot and scope companion, and the bracketing network-info reads with
their companions. The two captures must be recent, ordered and verified
on the selected network. A move requires the same EUI in valid replies
from two different extended addresses, with no observed overlap or
ownership conflict.

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data device-label \
  --sync-eui --network "$NET" --before-capture "$BEFORE" \
  --after-capture "$AFTER" > rekey-preview.json
# Inspect the preview. Replace CANDIDATE_ID with the approved rekey ID.
PYTHONPATH=src python3 -m td_cli --datadir ./data device-label \
  --sync-eui --network "$NET" --before-capture "$BEFORE" \
  --after-capture "$AFTER" --apply --from-preview rekey-preview.json \
  --select CANDIDATE_ID
```

Capture-pair mode requires explicit selection and does not accept
`--all-eligible`. A rekey preserves the label and comment and saves the
displaced map address in `previousExtAddresses`. Incomplete child-table
coverage is shown in the preview; the move is not proof of absence and
does not authorize health-roster retirement.

For a read-only HA Matter name preview:

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data device-label \
  --suggest-ha-matter --network "$NET" > ha-matter-label-preview.json
```

The preview uses only the catalog's HA Matter Devices inventory, with an
observed network companion bound to that snapshot by SHA-256. A candidate
needs the same row's `thread.extAddress`, matching `thread.extendedPanId`,
and `matter.rawNodeLabel` (endpoint 0 Basic Information `NodeLabel`). Older
inventories without the raw attribute field do not offer names; the display
name cannot prove provenance. Equal valid names are grouped, different valid
names for one address conflict, and existing primary or previous map
addresses are ineligible. JSON includes candidate IDs, row evidence pointers,
and input fingerprints. Keep the output private. Preview mode does not
run a collector or write the label map.

`--suggest-hap CAPTURE_DIR` is a separate read-only preview. It requires a
fresh paired capture: `network-start/`, `otbr/`, `hap/`, and `network-end/`
each hold their source snapshot and network companion. `hap-capture.json`
binds both files per stage with SHA-256 digests, exit status, and UTC epoch
start/end times. The independent Thread checks must agree on the selected
Extended PAN ID and /64 OMR prefix. An operator-declared HAP network on its
own is not enough.

The preview matches a HAP `_hap._udp.local.` OMR address to a single
Thread extended address. The OTBR address and IPv6 list must come from the
same correlated raw diagnostic reply. Both observations must be at most
24 hours old and no more than one hour apart. Existing primary and
previous addresses are excluded. The result keeps the original service
name and decoded category separate and reports conflicts, ambiguous
matches, and ineligible evidence. No collector or apply runs in preview
mode.

`--compare-eve CAPTURE_DIR` reads the native Eve layout from the configured
data directory and reuses the verified OTBR side of the paired capture.
Pass `--network` only after confirming the export came from that network.
Only exact IPv6 matches within the verified OMR prefix are compared; multiple
Thread addresses are flagged as ambiguous. A unique match is still
`unverified` because the Eve observation time is unknown. The JSON
`comparisons` report flags addresses already saved in the map or its history.
It is not a suggestion preview and cannot be applied.

To save reviewed HA Matter or HAP suggestions, repeat the original preview
command with the same network and inputs, adding `--apply`, `--from-preview`,
and one or more `--select ID` flags. For example:

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data device-label \
  --suggest-ha-matter --network "$NET" --apply \
  --from-preview ha-matter-label-preview.json --select "$ID"
```

Only `resolved` IDs qualify; `--all-eligible` is not supported. The entire
saved preview is revalidated under the shared map lock. Changed inputs,
changed decisions, or expired HAP evidence reject the whole batch. The
command adds only absent addresses, preserves current labels and their
history, and updates the map in one atomic replacement after backing up
an existing map. A successful write invalidates the old preview; generate
a fresh preview rather than replaying it.

`operation` is `inserted` for a new mapping and `updated` for an existing one.
It is response metadata and is not persisted. ExtAddresses are normalized to
lowercase. Upsert preserves unrelated records and fields, sorts the map, and
atomically replaces the file. If the map is missing, upsert creates it;
single-record read returns exit code `4` instead.

Single-record exit codes:

| Code | Meaning |
|---|---|
| `0` | Read or upsert succeeded |
| `2` | Invalid option combination or missing required option |
| `3` | File access or atomic-write failure |
| `4` | Static map is missing during read |
| `5` | Invalid extAddress, label, JSON shape, map record, or duplicate normalized extAddress |
| `6` | Valid extAddress is not present during read |

Labels allow Unicode, are trimmed, must contain 1–128 characters, and cannot
contain control characters. ExtAddress must contain exactly 16 hexadecimal
characters. Blank labels do not delete mappings.

---

## `otbr-restapi` Summary

`td_cli otbr-restapi` forwards to OTBR REST API tooling:

- `download` routes to `otbr_restapi_download.py`
- `node`, `devices`, `diagnostics`, `actions`, `mesh-diagnostics`, `topology` route to `otbr_restapi_cli.py`

### Forwarded Global Options

These options must be placed after `otbr-restapi` and before its subcommand.

| Option | Description |
|---|---|
| `--host HOST` | OTBR REST API host |
| `--port PORT` | OTBR REST API port |
| `--base-url URL` / `--url URL` | Full base URL override |
| `--timeout SECS` | HTTP request timeout |
| `--accept MIME` | Default Accept header |
| `--raw` | Return raw API envelopes |
| `--poll-interval FLOAT` | Seconds between action polls |
| `--poll-timeout FLOAT` | Max seconds to wait for action completion |
| `--no-progress` | Suppress per-device progress output |
| `--no-auto-output` | Disable automatic output file naming |
| `--lab` | Allow experimental `otbr-restapi` mutating commands (`node state set`, `node dataset active set`, `actions enqueue add-thread-device`, `actions enqueue reset-network-diag-counter`) |

### Commands and Subcommands

| Command | Subcommands | Purpose |
|---|---|---|
| `download` | *(none)* | Download OTBR REST API endpoint snapshots to JSON files |
| `node` | `get`, `state get`, `state set`, `dataset active get`, `dataset active set` | Read/mutate local OTBR node and active dataset |
| `devices` | `list`, `get`, `fetch`, `clear (--yes or --apply)` | List, read, refresh, or explicitly clear the remote device collection |
| `diagnostics` | `list`, `get`, `fetch`, `fetch-all`, `multicast` | Read or fetch network diagnostics |
| `actions` | `list`, `get`, `enqueue add-thread-device`, `enqueue get-network-diagnostic`, `enqueue reset-network-diag-counter`, `enqueue get-energy-scan`, `enqueue update-device-collection` | Inspect and enqueue OTBR action tasks |
| `mesh-diagnostics` | `children`, `child-ipv6`, `router-neighbors`, `fetch`, `fetch-all` | Fetch mesh-diagnostic TLV datasets |
| `topology` | *(none)* | Run full sweep: devices fetch + diagnostics fetch-all + mesh-diagnostics fetch-all |

`otbr-restapi diagnostics fetch-all` queries children from current parent
`childTable` entries by RLOC16 by default. The existing
`--children-expand-by-rloc` flag remains accepted; use
`--no-children-expand-by-rloc` to disable the second phase or to use an alternate
destination mode. `topology` does not enable it. See the
[REST CLI help](help_td_restapi_cli.md#child-expansion-by-rloc---children-expand-by-rloc)
for scope, compatibility, and load limits.

`otbr-restapi diagnostics multicast --group ff03|ff33` is opt-in. The
`ff03` group targets realm-local FTDs and MEDs; `ff33` uses a verified current
mesh-local `/64` and also reaches sleepy end devices through parent buffering.
The three live queries take about 45 seconds plus overhead by default:
L1 requests EUI-64, L2 omits it for wider IPv6 coverage, and L3 requests
only identity, RLOC16, and mode. Missing responders are not offline. Only
usable L2 observations within verified scope can replace the per-group
snapshot; `--types` trials never replace it. See
[REST multicast usage, ladder, and outcomes](help_td_restapi_cli.md#diagnostics-multicast).

`otbr-restapi diagnostics fetch-all` runs `ff03` and `ff33` multicast first
by default (`--no-multicast-hybrid` opts out) and skips unicast for routers
and children whose replies satisfy the same coverage rules as OTBR CLI
`--multicast-nodes`. The scheduler's REST `fetch-all` step and the diagnostics
step in `otbr-restapi topology` use it by default. See
[Multicast hybrid](help_td_restapi_cli.md#multicast-hybrid---multicast-hybrid).

`otbr-restapi node dataset active get` saves JSON to `td-otbr-restapi-dataset-active.json`
in the data directory by default, along with its network identity sidecar. Use
`--no-auto-output` to print it without saving; `get --text` does not auto-save.

---

## Data Directory Behavior

Data directory resolution precedence:

1. `--datadir` CLI argument
2. `TD_DATA_DIR` environment variable
3. Defaults (`/data` when present, otherwise `./data` under the current run directory)

When `TD_DATA_DIR` points at an empty or partially populated directory, command families now behave consistently:

| Family | Required local inputs | Optional local inputs | Missing-file behavior |
|---|---|---|---|
| `otbr-cli` | none | `td-static-extaddr-device-label.json` | Continue with no enrichment and log a warning |
| `mdns` | none | none | Continue unless the runtime browse/discovery itself fails |
| `process-eve` | `Eve Thread Network Layout.evethreadlayout` | none | Return `4` when the file is missing |
| `device-label` (alias `merge-extaddr`) | Bulk merge: merge input. Single read and EUI sync: static map. Single upsert: none. | none | Missing required input returns `4`. Bulk merge and upsert can create a missing map atomically. |
| `merge-dataset` | `td-otbr-cli-thread-network-info.json` | `td-static-extaddr-device-label.json` and the merge source files listed in the plan | Return `4` when the seed is missing or no viable optional source loads |
| `otbr-restapi` | none, unless an explicit file argument is used by a mutating set command | command-dependent | Preserve OTBR REST API exit-code semantics |

Troubleshooting empty-data-dir runs:

- If `merge-dataset` returns `4`, confirm `td-otbr-cli-thread-network-info.json` exists and contains `prefix_omr_ipv6addr_prefix`.
- If an OTBR CLI command emits a warning about `td-static-extaddr-device-label.json`, the command still completed and wrote output without label enrichment.
- If `otbr-restapi` returns `4`, that still indicates an HTTP/action failure, not a local missing-file error.

### Final, checkpoint, and outcome files

Collectors atomically write mandatory final snapshots before reporting command
success. Long-running collectors may also replace a sibling `.partial.json`
checkpoint as records arrive. Checkpoints are transient progress data used by
the dashboard and never substitute for the final snapshot.
During an active job the dashboard uses a checkpoint only when it is newer
than the final. If REST retains a prior final, a newer checkpoint can still
appear during a subsequent job until the checkpoint is replaced.

REST topology writes compatibility array snapshots plus
`td-otbr-restapi-diagnostics-fetch-all.outcome.json` and
`td-otbr-restapi-mesh-diagnostics-fetch-all.outcome.json`. Outcome sidecars
retain per-device status and partial-completion metadata without changing the
array shape consumed by the dashboard.

---

## Command Group Help Behavior

If you invoke a command group without the required deeper subcommand, `td_cli` prints contextual help for that group and exits successfully.

Examples:

- `td_cli otbr-cli meshdiag` prints `otbr-cli meshdiag` subcommand help
- `td_cli otbr-cli networkdiag` prints `otbr-cli networkdiag` subcommand help
- `td_cli otbr-restapi actions` prints `otbr-restapi actions` subcommand help
- `td_cli ha-matter-ws devices` prints `ha-matter-ws devices` subcommand help

---

## Subcommand Help Snapshots

### `otbr-cli`

```
usage: td_cli otbr-cli [-h]
                       {thread-network-info,router-table,bbr,meshdiag,networkdiag,device,topology}
                       ...

positional arguments:
  {thread-network-info,router-table,bbr,meshdiag,networkdiag,device,topology}
    thread-network-info         Scan and save thread network info
    router-table                Scan and save router table
    bbr                         Explicitly collect Primary Backbone Router
                                state
    meshdiag                    Scan and save mesh diagnostic data
    networkdiag                 Scan and save network diagnostic data
    device                      Run explicit active Thread device commands
    topology                    Run full otbr-cli topology sweep: thread-
                                network-info, router-table, meshdiag topology,
                                networkdiag multicast-network, networkdiag
                                fetch-all, meshdiag routerneighbortable,
                                meshdiag childtable

options:
  -h, --help                    show this help message and exit
```

### `otbr-cli topology`

```
usage: td_cli otbr-cli topology [-h]

options:
  -h, --help  show this help message and exit
```

### `otbr-cli meshdiag`

```
usage: td_cli otbr-cli meshdiag [-h]
                                {topology,routerneighbortable,childtable,childip6}
                                ...

positional arguments:
  {topology,routerneighbortable,childtable,childip6}
    topology            Scan meshdiag topology
    routerneighbortable
                        Scan meshdiag router-neighbour table
    childtable          Scan meshdiag child table
    childip6            Scan meshdiag child IPv6 addresses
```

### `otbr-cli networkdiag`

```
usage: td_cli otbr-cli networkdiag [-h] {fetch-all,multicast-network,multicast-neighbors,multicast-nodes} ...

positional arguments:
  {fetch-all,multicast-network,multicast-neighbors,multicast-nodes}
    fetch-all       Scan and poll networkdiag topology (unicast, router-by-router)
    multicast-network
                        Scan networkdiag topology via multicast to all Thread devices (ff03::1)
    multicast-neighbors
                        Scan networkdiag topology via multicast to one-hop neighbors (ff02::1)
    multicast-nodes     Query the verified All Thread Nodes multicast group (ff33)
```

### `otbr-cli networkdiag multicast-nodes`

Run `td_cli otbr-cli networkdiag multicast-nodes [--datadir DIR]` to query
`ff33:40:<mesh-local-prefix>::1`. Hobat derives the group from the current
`prefix meshlocal` `/64` and verifies it against `dataset active`. If it
cannot verify both prefixes, it exits nonzero without sending a diagnostic
query or falling back to `ff03::1`.

The three requests use TLVs `0 1 2 8 23`, `0 1 2 8`, then `0 1 2`. The
collector saves `td-otbr-cli-networkdiag-multicast-nodes.json` atomically;
an empty result leaves any existing final snapshot in place. Each row carries
the group, prefix, TLV ladder, and `coverage: observed-responders-only`.
Parents can buffer queries for sleepy end devices, but multicast does not wake
them. A sleepy device may poll after the response window closes, so a missing
reply is not proof that the device is offline or that the snapshot is complete.

### `otbr-cli networkdiag fetch-all`

`fetch-all` attempts the verified `ff33` stage by default after `ff03::1`
multicast and before router detail. `--multicast-nodes` explicitly enables
that behavior; `--no-multicast-nodes` skips `ff33` and keeps the full
`ff03::1` ladder. The flags are mutually exclusive. The daily scheduler,
dashboard refresh, and composite `otbr-cli topology` command use the same
default for their `fetch-all` step.

When `ff33` is enabled and the group is verified, `ff03::1`
uses levels 500 and 470, followed by `ff33` levels 485, 480, and 460. If the
normal `fetch-all` network-info preflight succeeds but the `ff33` group
cannot be verified, the `ff33` stage is skipped and `ff03::1` keeps its full
500, 480, 470, and 460 ladder. An `ff33` reply alone
does not suppress router detail, but complete child replies can satisfy the
existing fast coverage rule. If all `ff33` levels return no parsed responders,
`ff03::1` retries levels 480 and 460 before continuing, and the saved `ff03`
snapshot contains results from both passes. Any parsed `ff33` responder skips
that fallback, even if other nodes did not reply.

The aggregate `td-otbr-cli-networkdiag-fetch-all.partial.json` keeps the
current topology and adds multicast replies between attempts, before direct
router or child queries. Checkpoint events use `multicast-network`,
`multicast-nodes`, or `multicast-fallback` for these writes and `multicast`
for the aggregate merge milestone. `unchanged` means no file rewrite;
`withdrawn` reports a previously shown identity displaced by the existing
RLOC16 merge. The separate multicast snapshots and query sequence are unchanged.

Default fast mode runs `175, 170, 155, 150`. Level 175 requests TLVs
`0 1 2 8 23` (including IPv6 addresses and EUI64); level 155 requests
`0 1 2 23`. Fast mode still stops at the first successful response, even
without EUI64, and skips children already covered by multicast.
Opt-in detail mode (`--children-fetch-detail`) runs
`150, 155, 160, 170, 170, 180, 190, 200` subject to its existing stop rules.
Each enabled mode can make one more request per child than before. Returned
EUIs are saved as `eui` in the diagnostics snapshot; this does not backfill
the health roster.

```
usage: td_cli otbr-cli networkdiag fetch-all [-h] [-c | -cno]
                                            [--multicast-nodes | --no-multicast-nodes]

options:
  -h, --help           show this help message and exit
  -c, --children       Expand and include child nodes in the topology map (default)
  -cno, --children-no  Do not expand child nodes in the topology map
  --multicast-nodes    Also query the verified All Thread Nodes multicast group (ff33; default)
  --no-multicast-nodes Skip the All Thread Nodes multicast stage
```

### `mdns`

```
usage: td_cli mdns [-h] [--browse-timeout BROWSE_TIMEOUT]
                   [--ext-pan-id EXT_PAN_ID] [--haptcp]
                   [--write-scope-snapshots] [--mattertcpsupported]
                   [{thread,br,hap,matter}]

positional arguments:
  {thread,br,hap,matter}
                        mDNS scope to query; provide one to run a scan

options:
  -h, --help            show this help message and exit
  --browse-timeout BROWSE_TIMEOUT
                        Browse timeout in seconds forwarded to
                        mdns_thread_scopes
  --ext-pan-id EXT_PAN_ID
                        Extended PAN ID to use when mDNS cannot observe it
  --haptcp              Include _hap._tcp service scope
  --write-scope-snapshots
                        Write br, hap, and matter snapshots from one thread
                        browse
  --mattertcpsupported  Include _matterc._udp scope
```

### `otbr-restapi`

```
usage: td_cli otbr-restapi [-h] [--host HOST] [--port PORT] [--base-url URL]
                           [--timeout SECS] [--accept MIME] [--raw]
                           [--poll-interval FLOAT] [--poll-timeout FLOAT]
                           [--no-progress] [--no-auto-output]
                           [--log-thread-secrets] [--lab]
                           {download,node,devices,diagnostics,actions,mesh-diagnostics,topology}
                           ...

positional arguments:
  {download,node,devices,diagnostics,actions,mesh-diagnostics,topology}
    download            Download OTBR REST API endpoints to JSON files
    node                Read or mutate local OTBR node data
    devices             Read OTBR devices
    diagnostics         Read OTBR network diagnostics
    actions             Read or enqueue OTBR task actions
    mesh-diagnostics    Fetch mesh-diagnostic TLVs (children, childIpv6,
                        routerNeighbors)
    topology            Full topology sweep: devices fetch + diagnostics
                        fetch-all + mesh-diagnostics fetch-all

options:
  -h, --help            show this help message and exit
  --host HOST           OTBR REST API host (forwarded to otbr_restapi_cli)
  --port PORT           OTBR REST API port (forwarded to otbr_restapi_cli)
  --base-url URL        Override host/port with a full base URL (forwarded)
  --timeout SECS        HTTP request timeout in seconds (forwarded)
  --accept MIME         Default Accept header (forwarded)
  --raw                 Return raw API envelopes instead of flattened output
                        (forwarded)
  --poll-interval FLOAT
                        Seconds between action status polls (forwarded)
  --poll-timeout FLOAT  Max seconds to wait for an action to complete
                        (forwarded)
  --no-progress         Suppress per-device progress output (forwarded)
  --no-auto-output      Disable automatic output file naming (forwarded)
  --log-thread-secrets  Show Thread Network Key and PSKc in REST DEBUG
                        response-body logs
  --lab                 Allow experimental otbr-restapi mutating commands
                        (node state set, node dataset active set, actions
                        enqueue add-thread-device, actions enqueue reset-
                        network-diag-counter)
```

### `otbr-restapi node`

```
usage: python3 -m td_cli node [-h] {get,state,dataset} ...

positional arguments:
  {get,state,dataset}
    get                Get the OTBR node record from /api/node
    state              Get or set Thread state
    dataset            Operate on node datasets

options:
  -h, --help           show this help message and exit
```

### `otbr-restapi devices`

```
usage: python3 -m td_cli devices [-h] {list,get,fetch} ...

positional arguments:
  {list,get,fetch}
    list            List devices
    get             Get a device by device ID
    fetch           Trigger updateDeviceCollectionTask, wait for it, and
                    return the populated device list

options:
  -h, --help        show this help message and exit
```

### `otbr-restapi diagnostics`

```
usage: python3 -m td_cli otbr-restapi diagnostics [-h] {list,get,fetch,fetch-all,multicast} ...

positional arguments:
  {list,get,fetch,fetch-all,multicast}
    list                List diagnostics
    get                 Get a diagnostic by diagnostics ID
    fetch               Enqueue getNetworkDiagnosticTask for a device, wait
                        for completion, and return the diagnostic result
    fetch-all           Fetch diagnostics for all known devices (or a given
                        list), one device at a time
    multicast           Collect observed responders with the three-level
                        multicast TLV ladder

options:
  -h, --help            show this help message and exit
```

### `otbr-restapi actions`

```
usage: python3 -m td_cli actions [-h] {list,get,enqueue} ...

positional arguments:
  {list,get,enqueue}
    list              List actions
    get               Get an action by action ID
    enqueue           Enqueue a new OTBR task

options:
  -h, --help          show this help message and exit
```

### `otbr-restapi mesh-diagnostics`

```
usage: python3 -m td_cli mesh-diagnostics [-h]
                                          {children,child-ipv6,router-neighbors,fetch,fetch-all} ...

positional arguments:
  {children,child-ipv6,router-neighbors,fetch,fetch-all}
    children            Fetch the child table for a device via otMeshDiag (TLV
                        29). Higher latency than standard diagnostic TLVs.
    child-ipv6          Fetch child IPv6 addresses for a device via otMeshDiag
                        (TLV 30). Higher latency than standard diagnostic
                        TLVs.
    router-neighbors    Fetch router neighbor table for a device via
                        otMeshDiag (TLV 31). Higher latency than standard
                        diagnostic TLVs.
    fetch               Fetch a caller-specified subset of mesh-diagnostic
                        TLVs for a single device. Allowed types: children,
                        childIpv6Addresses, routerNeighbors.
    fetch-all           Fetch mesh diagnostics for all known devices (or a
                        given list), one device at a time.

options:
  -h, --help            show this help message and exit
```

### `otbr-restapi topology`

```
usage: python3 -m td_cli topology [-h]
                                  [--preset {recommended,full,minimal,basic}]
                                  [--skip-devices] [--skip-diagnostics]
                                  [--skip-mesh-diagnostics]
                                  [--no-update-devices]
                                  [--no-enrich-mac-counters] [--no-fallback]
                                  [--fallback-preset {medium,minimal,basic}]

options:
  -h, --help            show this help message and exit
  --preset {recommended,full,minimal,basic}
                        TLV preset for the diagnostics step (default:
                        recommended)
  --skip-devices        Skip Step 1 (device refresh via
                        updateDeviceCollectionTask)
  --skip-diagnostics    Skip Step 2 (network diagnostics fetch-all)
  --skip-mesh-diagnostics
                        Skip Step 3 (mesh diagnostics fetch-all)
  --no-update-devices   Skip updateDeviceCollectionTask before
                        diagnostics/mesh steps
  --no-enrich-mac-counters
                        Disable MAC counter enrichment on the diagnostics
                        result
  --no-fallback         Disable per-device TLV fallback retry on failure
  --fallback-preset {medium,minimal,basic}
                        TLV preset to retry with on per-device failure
                        (default: minimal)
```

### `process-eve`

```
usage: td_cli process-eve [-h]
```

### `merge-dataset`

```
usage: td_cli merge-dataset [-h]
```

### `device-label` usage (alias `merge-extaddr`)

```
usage: td_cli device-label [-h] [--merge-mdns-br | --merge-topology-all]
                             [--read-extaddr EXTADDR | --update-extaddr EXTADDR]
                             [--device-label DEVICE_LABEL]
                             [--merge-input-file MERGE_INPUT_FILE]
                             [--merge_name_override] [--datadir DATADIR]

options:
  -h, --help            show this help message and exit
  --merge-mdns-br       Use td-mdns-scopes-br.json instead of the default
                        merge input file
  --merge-topology-all  Use td-merged-topology-all.json instead of the
                        default merge input file
  --read-extaddr EXTADDR
                        Read one deviceLabel by 16-digit extAddress as JSON
  --update-extaddr EXTADDR
                        Update or insert one deviceLabel by 16-digit
                        extAddress
  --device-label DEVICE_LABEL
                        Device label for --update-extaddr
  --merge-input-file MERGE_INPUT_FILE
                        Merge input file name (default:
                        td-otbr-cli-networkdiag-fetch-all.json)
  --merge_name_override
                        If set, replace static Unknown device_label values
                        with merge input name for matching extaddr entries
  --datadir DATADIR     Data directory for JSON reads/writes (takes precedence
                        over TD_DATA_DIR)
```
