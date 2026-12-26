# Operator Guide

## Troubleshooting Logs

Set `TD_DEBUG_LEVEL` to `DEBUG`, `INFO`, `WARNING`, or `ERROR` (case-insensitive;
surrounding whitespace is ignored) for either entry point. CLI precedence is
`--debug`/`-d` > `--verbose`/`-v` > `TD_DEBUG_LEVEL` > INFO; `--debug` wins if
both switches are supplied. Invalid values exit with status 2 only when no
CLI level switch overrides them.

```bash
TD_DEBUG_LEVEL=' debug ' PYTHONPATH=src python3 -m td_cli --datadir ./data otbr-restapi devices list
```

DEBUG can show HTTP traffic and `ot-ctl` diagnostics, but Thread Network Key
and PSKc values are redacted from REST success/error response-body logs,
captured child output, and active-dataset stdout by default. The explicit
`--log-thread-secrets` switch opts into those values only in OTBR REST DEBUG
response-body logs. It does not change stdout, snapshots, or non-REST logs.
On the webserver it is forwarded only to REST data jobs. Use this opt-in only
with controlled process-log access and retention.

The status bar shows the network health rating and its age on every view, whatever
dataset is loaded. In Topology, **Health** colors the listed devices; in Table, it
adds health columns.

Table View sorting is available from keyboard-operable column buttons. Values
sort by their underlying type, empty/unknown values stay last in either
direction, and selecting a device from its identity cell opens the same details
as selecting its row. Sorting keeps the selected device.

**Insights** answers whether the network is OK. It has three tabs:

- **Attention** shows the rating, why, and the devices to look at. Items marked
  **New** were not there the night before. Weak links are listed for information.
- **Changes** shows what changed since the night before.
- **Devices** lists the device roster. Search, sort and filter it by presence or
  roster designation, or open a device to see its stored facts.

**Night** opens an earlier check for all three tabs. **Process** stores a new
check from the cached files without collecting anything. Choose a device to see
its health in the details panel, and **Back to list** to return. **Show in
topology** selects an item's devices, and **Return to Insights** restores your
earlier view and filters.

**Devices** opens on devices seen in the selected check. Its other columns are the
last-known facts and can be older than the check; the details panel shows how
fresh each one is. Missing values display as **Absent**. **Reset filters** clears
only the search, filters, sorting and selection.

From a device's stored details, confirmed actions can add it to the roster, mark
it intentionally offline, clear that, retire it, or return it to Expected. An
action changes only what you expect of the device: it collects nothing and
changes no snapshot or label. The same changes are available through the
[health CLI](help_td_cli.md#health).

At 720px and below, the Insights controls open in a drawer behind **Filters** or
the menu button. Close it with its close button, Escape, or a tap outside.

See [Thread Network Health](thread_network_health.md#is-my-network-ok) for the
rules and limits behind each item.

The **Logs** workspace contains local **Logs** and **Jobs** tabs. Logs retains
the newest 200 sanitized browser activity entries in memory only. Jobs lists
active dataset, health, and device-action work and supports individual or
confirmed bulk cancellation. Neither browser activity nor transient job state
is persisted in the data directory.

Dashboard API calls are same-origin and do not receive CORS authorization
headers. When using a reverse proxy, serve the dashboard and `/api/*` through
the same browser origin (and the same path prefix when one is used). Changing
the bind host does not create an origin allowlist. This browser restriction is
not authentication: direct clients such as `curl` or `wget` can call any API
route they can reach, so use firewall or authenticated proxy controls when the
API must be restricted. This is especially important for roster lifecycle and
device diagnostic mutations.

The unified pending-job listing and bulk cancellation API are server-wide
administrative operations. Browser confirmation prevents accidental bulk
cancellation but does not authorize it; deployments outside a trusted network
must protect these routes with an authenticated reverse proxy or equivalent
access control.

Device Diagnostics are enabled by default: Ping and OTBR Reset Counters create
active network traffic. Use `--disable-device-actions` or
`TD_DEVICE_ACTIONS_ENABLED=false` to disable all diagnostic actions. Use
`--disable-device-reset` or `TD_DEVICE_RESET_ENABLED=false` to disable only
Reset Counters while retaining Ping. Environment values accept `1`, `true`,
`yes`, or `on` to enable and `0`, `false`, `no`, or `off` to disable; CLI
disable switches take precedence. Same-origin routing is not authentication,
so deployments beyond a trusted network require an authenticated reverse proxy
or equivalent firewall controls before exposing the server. Diagnostic results
are transient and are never written to the data directory.

Device Diagnostics are explicit, transient actions, not Sync or health collection.
Each submission, poll, and cancellation request has a 15-second local limit,
including response-body decoding. Polling waits 500 ms between requests and stops
after the submitted action deadline plus 30 seconds, measured from validated
acceptance. This includes server queue/lock wait, so a local timeout can precede
server completion. “Result unavailable; server state uncertain” does not mean the
action failed or was cancelled: use the retained job's Cancel control or Pending
Jobs to inspect/cancel outstanding work. Cancel while queueing records intent;
accepted jobs from an old selection receive one cancellation attempt. Failed
cancellation can be retried explicitly. Diagnostic submissions, especially counter
resets, are never automatically replayed.

## Scheduler Lock and Restore

The enabled scheduler holds a lock for the life of the web server, even when
idle or paused. For a regular `data/` directory, Hobat creates
`.data.td-scheduler.lock` next to it (in the repo root if `data/` is there).
The lock stays put when a restore replaces the entire data directory.

If a Docker named volume or bind mount is mounted directly at `/data` and
Hobat uses `/data` as its data directory, the lock is `/data/.td-scheduler.lock`.
Restore updates that mount in place without moving the lock or scheduler state.

**Stop the scheduler-enabled server before restoring; pausing is not enough.**
With a bind mount such as `./data:/data`, a host-side restore may use the
sibling lock while the container uses the lock inside `/data`. Stop the
scheduler container before restoring from the host; the two lock paths do not
coordinate. The file can remain after shutdown without the lock being held.
Do not delete or move it while the server or restore is running.

## Collection and Diagnostic Policies

Detailed
`networkdiag fetch-all` and REST diagnostic sweeps are the highest-impact
commands; use cached snapshots for repeated analysis.

Dataset recipes, merge input groups, and source authority defaults are declared
in `src/td-dataset-manifest.json` (schema 2). The server loads it at startup and
serves it at `GET /api/catalog` with `Cache-Control: no-store`; the dashboard
uses a bundled snapshot if the catalog request fails. After editing the manifest,
regenerate the bundled fallback with `python3 script/build_dataset_catalog.py`
and restart the server. Health field ranks remain derived from the unchanged
`rosterPolicy`, so existing health observation policy digests remain valid.
A dataset's `optionalFiles` are fetched with its required files under the same
cache rules, but they never merge into rows and a missing one does not make the
dataset incomplete.

Under **OTBR CLI → Fast**, **Network Diagnostics (multicast nodes)** shows
responders to the verified `ff33` All Thread Nodes query. A missing response
does not mean that a device is offline. **Network Diagnostics (multicast
FTD)** shows the `ff03` snapshot, which can include the route and Child Table
evidence reported by routers. **Network Diagnostics (multicast FTD and
nodes)** reads both snapshots and combines matching devices. FTD child and
route entries identify peers only by RLOC16, so they attach to a device seen
only in the nodes snapshot only when both files were captured within 30
minutes of each other. Otherwise they stay as separate relationship-only
nodes. Refresh both snapshots back to back to get one node per device. A child
without a reported parent is linked to the router encoded in its own RLOC16
when that router is in the same nodes snapshot; these links have no link
quality. When `td-otbr-cli-meshdiag-topology.json` is cached within 30
minutes of both multicast snapshots, the combined view also applies it to
routers that match by extended address and RLOC16. Meshdiag's border router
and leader flags replace the multicast values, and its LQ3/LQ2/LQ1 link counts
are added. A disagreement is kept as an `isBorderRouter` merge conflict.
Meshdiag adds no devices or links. The Table and Thread Network views keep the
multicast row values. Use **Cache Only** to inspect existing snapshots without collection.
The combined view expects caches from the same Thread network.

The per-router OTBR CLI meshdiag table collectors automatically send one
bounded two-attempt ICMPv6 probe to the queried router only after a table
timeout or explicit OTBR error. The resulting snapshot records table and ping
evidence separately; a ping reply does not make a failed table collection
successful. The probe is skipped when a unique, valid mesh-local router target
cannot be derived.

Default OTBR REST `diagnostics fetch-all` and `topology` sweeps preserve the
roster's `mode.fullThreadDevice` / `mode.device` evidence. Known MTD children
receive the fast request (TLVs 0, 1, 2, 8); the optional detail pass adds MAC
counters (0, 1, 2, 8, 9) and is disabled by default. Known FTD children receive
one medium request (0, 1, 2, 8, 9), independent of the MTD pass controls.
Each enabled known-child pass may repeat its identical TLV set once after a
terminal/no-result response. A same-set retry is not a smaller-TLV fallback;
the first usable result completes that pass. If detail fails after fast
succeeds, the fast record is retained; a verified same-run identity can make
the effective device status complete while retaining the original partial
status and failed-pass evidence.
Successful fast results are checkpointed before detail is enqueued.

The reduced child profile intentionally differs from the old 7-TLV detailed
request: MTD fast does not request MAC counters, while neither new child profile
requests `threadStackVersion` or `mleCounters`. Missing fields are distinguished
as not provided, unavailable, or not requested, not zero or fresh inherited
evidence. Enabling both MTD passes can issue up to four actions per MTD child;
detail therefore remains
opt-in. Unknown or contradictory child mode is warned and uses the legacy
detailed-to-medium progression.

`--no-fallback` prevents additional actions but preserves known-child initial
sets (and still permits separately enabled MTD detail, with one attempt per
pass). `--no-basic-fallback` only suppresses the final basic tier for routers
and unknown-mode children; it does not disable MTD fast or its same-set retry.
Use `--children-fetch-fast-no --children-fetch-detail` for detail-only MTD
collection, or disable both paired passes to explicitly skip MTD diagnostics
while leaving FTD medium collection enabled.
The child task timeout remains 30 seconds by default, with a derived poll
budget; neither timeout is shortened by this policy change. Custom `--types`,
non-recommended presets, and `--fallback-preset` retain the legacy/custom
request policy and cannot be combined with explicit MTD pass controls.

Mesh sweeps retain their separate split-TLV and basic responsiveness fallback.
Polling timeouts are never retried because the original action may still be
active. Shorter timeout experiments and live collection trials require separate
authorization; the new TLV policy alone does not promise a runtime reduction.

`networkdiag fetch-all --children-ping-fallback` is disabled by default. When
enabled, it sends one bounded ping to the derived RLOC address of each child
that did not answer any enabled Network Diagnostic policy. The child probe waits
up to 10 seconds to accommodate sleepy-device polling. An Echo Reply records
positive reachability, while no reply remains unknown and does not mark a sleepy
child offline. The same option is available on `otbr-cli topology` and applies
only to its `networkdiag fetch-all` step.

Network Diagnostic snapshots record `tlvRequestValues` as the largest
applicable request actually sent and `tlvResponseValues` as the cumulative
application-TLV coverage observed in complete response envelopes. Both are
numeric-sorted, distinct ID lists that exclude control IDs 32 and 33; `null`
means the evidence is unavailable, while an empty string means coverage is
known to be empty. Legacy cached `tlvValues` remains readable as request
metadata only. Router records without sufficient received coverage continue
through the existing bounded direct-diagnostic retry sequence.

## OTBR REST Zero-IID Diagnostic Guard

For standard batch diagnostics using extended-address destinations,
`diagnostics fetch-all` and the diagnostic step of `topology` skip any selected
device whose roster explicitly contains `mlEidIid: "0000000000000000"`,
regardless of role or mode, including legacy/custom TLV policies. Its outcome
uses `skipReasonCode: "unresolved_mesh_local_iid"` and counts the target in
`queriedCount` but not `attemptedCount`; it is not evidence that the device is
offline, and the roster record is not repaired or removed. Missing or
noncanonical IID evidence, ID-only inputs, and alternate destination types
retain their existing behavior. An all-guarded sweep does not clear diagnostics
or replace an existing diagnostic snapshot/checkpoint with an empty result.
Guard-affected `diagnostics fetch-all` writes its outcome beside the resolved
output as `.outcome.json` (the default file is
`td-otbr-restapi-diagnostics-fetch-all.outcome.json`); `topology` updates that
standard outcome file while retaining the prior diagnostic items. Refreshing
the roster with a nonzero IID makes the device eligible for a later sweep. The
standalone `diagnostics fetch-all --children-expand-by-rloc` option is off by
default; a uniquely matched same-run RLOC response can recover a skipped
child's effective status while retaining the original skip and counters.
Topology does not enable this option.

Multi-source Unified health can use a verified REST child table for an
otherwise uncovered CLI router only when observed networks and router
identities match and the original CLI/REST times differ by at most two hours.
Unmatched child IDs do not prove a named child's absence, and unrelated CLI,
REST, or HA coverage failures remain in force. See
the [health guide](thread_network_health.md#unified-health-qualification) and
the [zero-IID investigation](../plan/hobat-plan/datasource-otbr-restapi/2026_10_otbr_restapi_child_tlv_response_experiment.md)
for the discovery evidence and repair context.

## Notes: Run Summary 
Keep complete INFO-level service/container logs and an export path that retains
at least five distinct selected run dates. Use correlated run, command and
collector evidence for an offline Run Summary; terminal Job metadata is not
a full capture, and the legacy updater cannot ingest structured scheduler
records without separate parser work. Verify collection budgets against
retained timings before migration. Stop the enabled server before restoring
its directory; pause is insufficient. Backups exclude scheduler runtime state
and restore preserves the target's local slot claims.