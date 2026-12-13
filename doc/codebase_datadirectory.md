# Data Directory Model

Hobat uses one effective data directory for collector output, cached snapshots,
operator-managed inputs, merge output, and device labels.

## Resolution Order

1. `--datadir DIR`
2. `TD_DATA_DIR`
3. `/data` when that directory exists
4. `./data` under the current working directory

`util_data.resolve_data_dir_with_source()` owns this policy. User-supplied paths
are expanded and resolved to absolute paths. The local default is created when
selected; an explicit path or environment path must be usable by the caller.

```bash
# CLI option overrides the environment
TD_DATA_DIR=/tmp/env-data PYTHONPATH=src python3 -m td_cli \
  --datadir /tmp/cli-data otbr-cli router-table

# Environment-selected directory
TD_DATA_DIR=/tmp/td-data PYTHONPATH=src python3 -m td_cli mdns thread

# Standalone web server
PYTHONPATH=src python3 -m td_webserver --datadir ./data
```

`--datadir` is a top-level `td_cli` option and must precede its command. The
OTBR REST wrapper also accepts a forwarded `--datadir` after `otbr-restapi` and
before the REST subcommand.

## File Ownership

- Collectors atomically write final snapshots before returning success.
- Long collectors may update sibling `.partial.json` checkpoints.
- REST topology also writes `.outcome.json` per-device completion summaries.
- Final Thread-source snapshots have sibling `.network.json` instance scopes.
- `merge-dataset` reads selected snapshots and atomically writes its merged
  output and optional report.
- The web server reads the effective directory and invokes `td_cli --datadir`
  with the same path when regeneration is needed.
- Eve layout, Thread Tools diagnostics, and the static label map can be supplied
  by the operator.
- Health schema migration recovery copies live under
  `.migration-backups/`. Full directory backups exclude that recovery
  directory, and restore preserves copies already present at the destination.
  Review and clean up recovery copies explicitly after a schema upgrade is
  verified.

JSON and text writers use invocation-unique, exclusively created staging files
in the destination directory, with normal create/umask permissions. Each writer
closes its staging file before atomic replacement and cleans up only its own
staging on handled failure. Readers see a complete old or new file; concurrent
writers follow last-successful-replace-wins semantics, without serializing
independent processes. This isolates individual writes, not a snapshot/sidecar
transaction, crash-durable fsync, or cross-host locking.

For `td-<source>-<name>.json`, the sidecar is
`td-<source>-<name>.network.json`. `util_data.save_final_json()` writes it
after the final snapshot, with `extPanId` (16 lowercase hex digits or null),
`networkName`, `provenance` (`observed`, `operator`, or `unknown`), `reason`,
`observedAt`, `sources`, and `snapshotSha256`. The digest binds the scope to
the exact final snapshot bytes. `merge_dataset.py` reads and validates the
sidecar: a mismatch or invalid sidecar excludes that input and reports why;
missing sidecars remain unknown and can still participate. Checkpoints
(`.partial.json`) and REST completion summaries (`.outcome.json`) are separate
files and never establish network identity.

## Routine logs

`td-cli.log` and `td-web-server.log` are local diagnostics, not datasets.
Neither is served over HTTP. Hobat refuses to write them under its web static
root and never creates a data directory for logging alone. New log files are
owner-only; existing permissions are not changed. Use local POSIX storage,
not a network filesystem. Each file rolls at 20 MiB with one `.1` generation;
each file record is capped at 64 KiB, so the two generations for a destination
are bounded to about 40 MiB plus two records. Use rename, not `copytruncate`,
for external rotation. The next record follows rotation or directory replacement.

Hobat system backups exclude these four names, but other `.log` files still
back up as before. Home Assistant's own `/data` backups include them.
Restore may remove the routine logs from active data; subsequent records
open the active file again. Use [raw troubleshooting capture](help_td_cli.md#opt-in-raw-troubleshooting-capture)
only for explicitly selected runs. Its private transcripts are stored outside
the data directory, backup inputs, and web root.

See [Codebase Overview](codebase_overview.md) and [Webpage, Web Server, and Data Flow](codebase_webpage_web_server_data_flow.md).