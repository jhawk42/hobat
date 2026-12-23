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
| `device-label` | Fill in and maintain device labels from cached files, read or edit one label, or import labels from a file |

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
Importing the static label map with `--init-roster-from-label-map` enrolls
every map row as an expected device. Review the map first, because
[automatic label rows](#device-label) make it larger. The import is additive:
it does not clear Intentionally Offline or Retired designations. Retired remains retained until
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

Full and quick runs also maintain [device labels](#device-label), unless
`TD_SCHEDULER_DEVICE_LABEL_MODE` is `off` on the server. The default, `apply`,
saves changes; `report` only previews them. The `--apply` option of `run-now`
starts the job and does not change this mode. When labels are maintained, the
run also probes and collects Thread Watch. An absent Thread Watch service is
skipped and does not fail the run.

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

```text
td_cli device-label --maintain [--apply] [--network NETWORK_ID]
                    [--max-evidence-age SECONDS] [--json [--summary]]
td_cli device-label --read-extaddr EXTADDR
td_cli device-label --update-extaddr EXTADDR --device-label LABEL
                    [--eui EUI [--yes] | --observed-eui EUI] [--comment COMMENT]
td_cli device-label --merge-input-file FILE [--dry-run]
```

All of these work on the label map, `td-static-extaddr-device-label.json`, in
the data directory. None of them contacts the network or changes the health
roster. `device-label` with no options prints help.

#### Maintain labels automatically

Preview the changes, then save them:

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data device-label --maintain
PYTHONPATH=src python3 -m td_cli --datadir ./data device-label --maintain --apply
```

The preview is a table and writes nothing:

```text
ACTION  ADDRESS                               LABEL                   NAME SOURCE  REASON
move    02aabbccddeeff01 -> 02aabbccddeeff02  Dining Room HomePod     -            known-eui-at-new-address
insert  02aabbccddeeff03                      Office Sensor           eve          new-device
insert  02aabbccddeeff06                      found-02aabbccddeeff06  found        new-address-without-eui

Source not used: td-thread-watch-devices.json (missing)

2 insert, 1 move, 1 unchanged
Preview only. Add --apply to save these changes.
```

`--apply` checks the cached files again and saves in one step, so it can differ
from an earlier preview if those files changed.

| Action | Meaning |
|---|---|
| `insert` | Add a new device, with or without an EUI. |
| `fill` | Add a missing EUI. A stored EUI is never replaced. |
| `move` | A known EUI is at a new address. Move its row there and keep the old address in `previousExtAddresses`. |
| `return` | A known EUI is back at one of its previous addresses. |
| `relabel` | Give an automatically named device a better or updated name. |
| `unchanged` | Nothing to do. Counted, but not listed in the table. |
| `skipped` | Not enough evidence yet. The reason says why. |
| `conflict` | The files or the map disagree. Nothing changes for that address. |

Options:

- `--network extpan:<16-hex>` is rarely needed. Without it, Hobat uses
  `TD_EXT_PAN_ID`, then `extPanId` in the cached
  `td-otbr-cli-thread-network-info.json`.
- `--max-evidence-age SECONDS` sets the oldest device sighting to use, for both
  preview and apply. The default is `86400` (24 hours). Names have no age limit.
- `--json` prints the full result. Add `--summary` for counts and sources only.

#### Where devices and names come from

| Cached file | Finds devices | Gives names |
|---|---|---|
| OTBR CLI: `td-otbr-cli-networkdiag-fetch-all.json`, `td-otbr-cli-networkdiag-multicast-network.json` | Yes | No |
| OTBR REST: `td-otbr-restapi-diagnostics-fetch-all.json`, `td-otbr-restapi-diagnostics-list.json` | Yes | No |
| Thread Tools: `diagnostics.json` | Yes | No |
| Border routers (MeshCoP): `td-mdns-scopes-br.json` | Only with a unique name | Yes |
| HA Matter: `td-ha-matter-ws-devices-fetch-all.json` | Only with a unique name | Yes |
| Thread Watch: `td-thread-watch-devices.json` | Only with a unique name | Yes |
| HomeKit (HAP): `td-mdns-scopes-hap.json` | No | Yes |
| Eve: `Eve Thread Network Layout.evethreadlayout` | No | Yes |

- **Only with a unique name:** these three files alone add a device only if it
  has a name that no other device uses. Otherwise it waits until a diagnostics
  file (OTBR or Thread Tools) shows it.
- **Bad files do not stop the run.** A file that is missing, malformed, or from
  another network is listed as `Source not used` and skipped. A file with no
  network information is assumed to belong to the selected network.
- **One EUI at several addresses:** the newest diagnostics sighting wins. If the
  newest sightings tie, nothing changes until a later run.
- **An EUI learned late:** a device can be added again at a new address before
  its EUI is known. When the EUI shows that it is an existing device, the older
  row moves to the new address and the automatic row is removed. If you have
  changed that automatic row, Hobat reports a conflict and keeps both.
- **A changed address without an EUI:** Hobat cannot tell that it is the same
  device. It adds a new row and the old one stays. The leftover row is harmless.

#### How names are chosen

The first usable name wins. `labelSource` records where it came from:

| Order | `labelSource` | Name |
|---|---|---|
| 1 | `mdns-br` | Border router name |
| 2 | `ha-matter` | Home Assistant Matter node label |
| 3 | `eve` | Eve name, matched by IPv6 address |
| 4 | `mdns-hap` | HomeKit name, matched by IPv6 address |
| 5 | `thread-watch` | Thread Watch name |
| 6 | `generated` | Product label, or vendor and model, from HA Matter |
| 7 | `found` | `found-<extAddress>`, when no source has a name |

If several devices would get the same name, Hobat adds the last four digits of
the address, such as `Office Sensor #ff03`.

**You own every name without `labelSource`.** Hobat never changes it. The one
exception is a label that is still exactly `found-` plus the device's current or
a previous address. For your names that start with `found-` or contain
`unknown`, the preview can show a `Name hint`; it does not apply it.

Hobat refreshes a name with `labelSource` when a better source has one or the
same source reports a new one. It never switches to a lower-ranked source.
Changing the label text, here or in the dashboard, removes `labelSource`.

#### Exit codes for `--maintain`

| Code | Meaning |
|---|---|
| `0` | Success, including when there is nothing to change |
| `2` | Invalid option or label map, or unknown network |
| `3` | Another process is using the label map; try again |
| `4` | File read or write failure |
| `5` | The label map gives one address or EUI to more than one device |

#### Automatic updates

The web server uses `TD_SCHEDULER_DEVICE_LABEL_MODE` for nightly runs and for
ordinary dashboard loads:

| Mode | Nightly run | Dashboard load |
|---|---|---|
| `apply` (default) | Saves changes | Saves changes if the map is missing or stale |
| `report` | Previews changes | Serves the saved map |
| `off` | Skips labels | Serves the saved map |

See [Device Labels in the data-flow guide](codebase_webpage_web_server_data_flow.md#device-labels)
for refresh failures and requests during a nightly run.

#### Read or edit one label

```bash
# Read one label without writing.
PYTHONPATH=src python3 -m td_cli --datadir ./data \
  device-label --read-extaddr 4e866ce96501b9ed

# Change a label, or add it if the address is new.
PYTHONPATH=src python3 -m td_cli --datadir ./data \
  device-label --update-extaddr 4e866ce96501b9ed \
  --device-label "Office Sensor"
```

A read prints one JSON object, including `eui`, `comment`, and `lastUpdated`
when stored. It also finds a device by a previous address:

```json
{"deviceLabel": "Office Sensor", "extAddress": "4e866ce96501b9ed"}
```

An update adds `operation`, which is `inserted` or `updated`. This field is not
saved:

```json
{"deviceLabel": "Office Sensor", "extAddress": "4e866ce96501b9ed", "operation": "updated"}
```

- `--eui` (or `--eui64`) accepts 16 hexadecimal digits, with optional colons or
  hyphens. Replacing a different stored EUI requires `--yes`. An EUI that
  belongs to another row is always rejected.
- `--observed-eui` records the EUI only if the row has none and no other row
  owns it. `euiOutcome` in the result says what happened.
- `--comment ""` clears a comment. Omit `--comment` to keep it.
- Labels allow Unicode, are trimmed, must contain 1–128 characters, and cannot
  contain control characters. A blank label does not delete a record.
- Use the current address for updates. A previous address is rejected.

#### Import labels from a file

```bash
PYTHONPATH=src python3 -m td_cli --datadir ./data \
  device-label --merge-input-file my-labels.json --dry-run
```

The file must be a JSON list of records with an extended address and a
`deviceLabel` or `name`. The path can be relative to the current directory or
the data directory. Import adds only addresses that the map does not have.
Imported names have no `labelSource`, so Hobat treats them as yours. Remove
`--dry-run` to save.

#### Exit codes for read, update, and import

| Code | Meaning |
|---|---|
| `0` | Success |
| `2` | Invalid option combination or missing required option |
| `3` | File access or write failure |
| `4` | Label map missing (read) or import file missing |
| `5` | Invalid address, label, EUI, or map record, or an address or EUI that another row owns |
| `6` | Address not found (read) |
| `7` | Another process is using the label map; try again |

#### Backups

Writes are atomic, and only one process can write at a time. Changed rows get a
new UTC `lastUpdated`. If nothing changes, no file is written.

- `td-static-extaddr-device-label.json.bak` is the map before the latest write.
- `td-static-extaddr-device-label.json.bak-YYYY-MM-DD` is the map before the
  first write of that UTC day. Hobat keeps the newest five.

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
| `device-label` | `--read-extaddr`: label map. `--merge-input-file`: the named file. `--maintain` and `--update-extaddr`: none. | `--maintain`: label map and [cached sources](#where-devices-and-names-come-from) | Missing required input returns `4`. `--maintain` reports and skips a missing source. Saving creates a missing map. |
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

### `device-label` usage

```
usage: td_cli device-label [-h] [--maintain | --read-extaddr EXTADDR |
                           --update-extaddr EXTADDR | --merge-input-file FILE]
                           [--apply] [--network NETWORK_ID]
                           [--max-evidence-age SECONDS] [--json] [--summary]
                           [--device-label DEVICE_LABEL] [--eui EUI |
                           --observed-eui OBSERVED_EUI] [--comment COMMENT]
                           [--yes] [--dry-run] [--datadir DATADIR]

Maintain the static Thread device label map from cached files.

options:
  -h, --help            show this help message and exit
  --maintain            Preview new, moved, and renamed devices found in
                        cached files
  --read-extaddr EXTADDR
                        Read one label as JSON
  --update-extaddr EXTADDR
                        Add or change one label
  --merge-input-file FILE
                        Import missing addresses and labels from a file you
                        choose
  --apply               Save the changes found by --maintain
  --network NETWORK_ID  Network for --maintain (default: TD_EXT_PAN_ID, then
                        cached network info)
  --max-evidence-age SECONDS
                        Oldest device sighting --maintain uses (default:
                        86400)
  --json                Print --maintain results as JSON
  --summary             Omit per-device rows from --maintain --json
  --device-label DEVICE_LABEL
                        Label for --update-extaddr
  --eui, --eui64 EUI    EUI-64 for --update-extaddr
  --observed-eui OBSERVED_EUI
                        Record EUI-64 only if not already stored or owned
  --comment COMMENT     Comment for --update-extaddr; empty clears it
  --yes                 Allow --eui to replace a stored EUI
  --dry-run             Preview --merge-input-file without writing
  --datadir DATADIR     Data directory for JSON reads/writes (takes precedence
                        over TD_DATA_DIR). If omitted and TD_DATA_DIR is
                        unset: use /data when present; otherwise create/use
                        ./data under the current run directory.
```
