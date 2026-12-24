"""Commands of td_cli health."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from td_const import EXTADDR_DEVICE_LABEL_MAP_FILENAME
from td_health_checks import CHECK_DATASET_ID, NEEDS_UPGRADE
from td_health_observation_model import device_id_from_ext_address
from td_health_observation_store import HOBAT_DATABASE_FILENAME, HealthStoreError
from td_health_processor import HealthProcessingError, process_check
from td_health_read import HealthReadError, TDHealthReadService
from td_health_result import SOURCE_NAMES
from td_health_roster_mutation import ROSTER_STATES, set_cli_roster_device, sync_roster
from td_health_schema import apply_health_schema_migrations, inspect_health_schema_migrations
from td_health_sqlite import SQLiteHealthStore
from util_data import resolve_data_dir


DEFAULT_HEALTH_PURGE_KEEP_DAYS = 10


def add_result_options(parser: argparse.ArgumentParser) -> None:
    """Add the options of `td_cli health` without a subcommand."""
    parser.add_argument(
        "--changes", action="store_true", help="Show what changed since last night.",
    )
    parser.add_argument(
        "--night", metavar="YYYY-MM-DD",
        help="Show the check from this date instead of the newest one.",
    )
    parser.add_argument(
        "--network", dest="result_network", metavar="NETWORK_ID",
        help="Defaults to TD_EXT_PAN_ID, then the cached network info.",
    )
    parser.add_argument("--json", action="store_true", dest="result_json")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="td_cli health",
        description="Show whether the Thread network is healthy, from stored facts. "
                    "Without a command, nothing is collected or written.",
    )
    parser.add_argument("--datadir", default=None)
    add_result_options(parser)
    commands = parser.add_subparsers(dest="health_command", required=False)
    process = commands.add_parser(
        "process",
        description="Store one health check from cached files. Rebuilds the combined dataset "
                    "when those files changed, and never collects.",
    )
    process.add_argument(
        "--network", dest="process_network", metavar="NETWORK_ID",
        help="Defaults to TD_EXT_PAN_ID, then the cached network info.",
    )
    process.add_argument("--json", action="store_true", dest="json_output")
    roster = commands.add_parser(
        "roster", description="List, sync, or change the roster of devices expected to be online.",
    )
    roster.add_argument("--network", help="Defaults to TD_EXT_PAN_ID, then the cached network info.")
    roster_action = roster.add_mutually_exclusive_group()
    roster_action.add_argument(
        "--sync", action="store_true",
        help="Preview following address changes and enrolling new devices.",
    )
    roster_action.add_argument("--device", metavar="EXTADDR", help="Set the state of one device.")
    roster.add_argument("--apply", action="store_true", help="Save the --sync changes.")
    roster.add_argument("--state", choices=ROSTER_STATES, help="New state for --device.")
    roster.add_argument("--reason", help="Optional reason stored with --state.")
    roster.add_argument("--json", action="store_true", dest="json_output")
    roster.add_argument("--summary", action="store_true", help="With --sync --json, omit device details.")
    schema_migrate = commands.add_parser(
        "migrate",
        description="Inspect or apply registered health database schema migrations.",
    )
    schema_action = schema_migrate.add_mutually_exclusive_group(required=True)
    schema_action.add_argument(
        "--check", action="store_true", help="Show a read-only schema migration plan."
    )
    schema_action.add_argument(
        "--apply", action="store_true", help="Apply supported schema migrations."
    )
    schema_migrate.add_argument("--json", action="store_true", dest="json_output")
    purge = commands.add_parser(
        "purge", description="Delete stored health data. The two newest checks are always kept "
                             "when deleting by age.",
    )
    what = purge.add_mutually_exclusive_group()
    what.add_argument(
        "--keep-days", type=int, default=DEFAULT_HEALTH_PURGE_KEEP_DAYS, metavar="DAYS",
        help="Delete checks older than this (default: %(default)s).",
    )
    what.add_argument("--device", metavar="EXTADDR", help="Delete everything about one device.")
    what.add_argument("--all", action="store_true", dest="purge_all",
                      help="Delete all checks, the roster and its history.")
    purge.add_argument("--network", dest="network_id", metavar="NETWORK_ID", help="Only with --device.")
    purge.add_argument("--dry-run", action="store_true")
    purge.add_argument("--yes", "--apply", action="store_true")
    purge.add_argument("--json", action="store_true", dest="json_output")
    return parser


def _confirm_purge(args: argparse.Namespace) -> bool:
    if args.dry_run or args.yes:
        return True
    return input("Permanently delete matching health records? [y/N] ").strip().lower() == "y"


def _run_purge(args: argparse.Namespace, parser: argparse.ArgumentParser, data_dir: Path) -> int:
    if args.keep_days < 0:
        parser.error("--keep-days must be zero or greater")
    if args.network_id is not None and not args.device:
        parser.error("--network requires --device")
    database_path = data_dir / HOBAT_DATABASE_FILENAME
    try:
        device_id = device_id_from_ext_address(args.device) if args.device else None
        # A preview must not upgrade the database, because an upgrade can delete data.
        if args.dry_run and inspect_health_schema_migrations(database_path)["outcome"] == "pending":
            raise HealthStoreError(NEEDS_UPGRADE)
        if not _confirm_purge(args):
            print("Purge cancelled.")
            return 0
        store = SQLiteHealthStore(database_path)
        if args.purge_all:
            result = store.purge_all(dry_run=args.dry_run)
        elif device_id:
            result = store.purge_device(device_id, network_id=args.network_id, dry_run=args.dry_run)
        else:
            cutoff = datetime.now(timezone.utc) - timedelta(days=args.keep_days)
            result = store.purge_before(cutoff, dry_run=args.dry_run)
    except (HealthStoreError, OSError, ValueError, sqlite3.DatabaseError) as exc:
        print(f"health purge: {exc}", file=sys.stderr)
        return 1
    document = {
        "command": "purge", "cutoff": result.cutoff, "dryRun": result.dry_run,
        "deleted": dict(result.deleted),
    }
    if args.json_output:
        print(json.dumps(document, sort_keys=True))
    else:
        print(f"{'Would delete' if result.dry_run else 'Deleted'} health records:")
        for table, count in result.deleted.items():
            print(f"- {table}: {count}")
        if result.cutoff:
            print(f"Cutoff (exclusive): {result.cutoff}")
    return 0


def _local(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone()


def _print_result_header(document: dict[str, Any], headline: str) -> None:
    print(headline)
    if document["check"]:
        line = f"Checked {_local(document['check']['collectedAt']):%Y-%m-%d %H:%M}"
        if document["comparedWith"]:
            line += f", compared with {_local(document['comparedWith']['collectedAt']):%Y-%m-%d %H:%M}"
        print(line + ".")
    for note in document["notes"]:
        print(f"Note: {note}")


def _print_health(document: dict[str, Any]) -> None:
    def names(devices: list[dict[str, str]], joiner: str = ", ") -> str:
        return joiner.join(device["name"] for device in devices)

    _print_result_header(document, document["headline"])
    for title, items, joiner in (
        ("Needs attention", document["items"], ", "), ("Weak links", document["weakLinks"], " → "),
    ):
        if items:
            print(f"\n{title}:")
            for item in items:
                print(f"- {item['title']}: {names(item['devices'], joiner)}"
                      f"{' (new)' if item['new'] else ''}\n  {item['summary']}")
    if document["notSeen"]:
        print("\nNot seen last night:")
        for device in document["notSeen"]:
            print(f"- {device['name']}")


def _print_health_changes(document: dict[str, Any]) -> None:
    changes = document["changes"]

    def addresses(values: list[str]) -> str:
        return ", ".join(value.removeprefix("extaddr:") for value in values)

    def link(item: dict[str, Any]) -> str:
        first, second = item["devices"]
        return f"{first['name']} and {second['name']}, {100 * item['messageLoss']:.0f}% lost"

    def moved(item: dict[str, Any]) -> str:
        return f"{item['name']}: {item['from']['name']} → {item['to']['name']}"

    sections = (
        ("Appeared", "appeared", lambda item: item["name"]),
        ("Disappeared", "disappeared", lambda item: item["name"]),
        ("Came back", "returned", lambda item: item["name"]),
        ("Changed address", "addressChanges",
         lambda item: f"{item['name']}: {addresses(item['from'])} → {addresses(item['to'])}"),
        ("Changed parent", "parentChanges", moved),
        ("Changed partition", "partitionChanges",
         lambda item: f"{len(item['devices'])} from {item['from']} to {item['to']}: "
                      + ", ".join(device["name"] for device in item["devices"])),
        ("Changed role", "roleChanges",
         lambda item: f"{item['name']}: {item['from']} → {item['to']}"),
        ("Links that became weak", "weakLinks", link),
        ("Links that recovered", "recoveredLinks", link),
    )
    total = sum(map(len, changes.values()))
    _print_result_header(document, "What changed since last night" if total else "No changes found")
    for title, key, describe in sections:
        if changes[key]:
            print(f"\n{title}:")
            for item in changes[key]:
                print(f"- {describe(item)}")


def _run_health(args: argparse.Namespace, parser: argparse.ArgumentParser, data_dir: Path) -> int:
    if args.result_network is not None and not re.fullmatch(
        r"extpan:[0-9a-f]{16}", args.result_network
    ):
        parser.error("--network must be a canonical extpan identifier")
    try:
        night = date.fromisoformat(args.night) if args.night is not None else None
    except ValueError:
        parser.error("--night must be a date such as 2026-12-21")
    if not (data_dir / HOBAT_DATABASE_FILENAME).is_file():
        print(json.dumps({"networkId": args.result_network, "check": None, "rating": "not-checked"})
              if args.result_json else "No health data yet.")
        return 0
    try:
        service = TDHealthReadService(data_dir)
        network_id = service.health_network(args.result_network)
        checks = service.health_checks(network_id=network_id)
        check_id = None
        if night is not None:
            nights = {_local(check["collectedAt"]).date(): check["checkId"]
                      for check in reversed(checks)}
            if night not in nights:
                raise ValueError(f"no check is stored for {night}; stored nights: "
                                 f"{', '.join(map(str, nights)) or 'none'}")
            check_id = nights[night]
        document = (
            service.health_changes(network_id=network_id, check_id=check_id) if args.changes
            else service.health(network_id=network_id, check_id=check_id)
        )
    except (HealthReadError, HealthStoreError, OSError, ValueError, sqlite3.DatabaseError) as exc:
        print(f"health: {exc}", file=sys.stderr)
        return 1
    if args.result_json:
        print(json.dumps(document, sort_keys=True))
    elif not checks:
        print("No health data yet.")
    elif args.changes:
        _print_health_changes(document)
    else:
        _print_health(document)
    return 0


def _run_process(args: argparse.Namespace, parser: argparse.ArgumentParser, data_dir: Path) -> int:
    from td_device_label_maintenance import resolve_network
    from td_unified_dataset import UNIFIED_FILENAMES, build_unified_dataset

    network = args.process_network
    if network is not None and not re.fullmatch(r"extpan:[0-9a-f]{16}", network):
        parser.error("--network must be a canonical extpan identifier")
    if network is None:
        # Without this, another network in the mDNS cache would make the combined build ambiguous.
        try:
            network = resolve_network(data_dir)
        except ValueError:
            pass
    skipped = {}
    for dataset_id in UNIFIED_FILENAMES:
        if dataset_id == CHECK_DATASET_ID:
            continue
        try:
            build_unified_dataset(
                data_dir, dataset_id, allow_partial=True,
                network=None if dataset_id == "mdns_unified" else network,
            )
        except (OSError, ValueError) as exc:
            # The combined dataset records a source it cannot use as missing or partial.
            skipped[dataset_id] = str(exc)
    try:
        build_unified_dataset(data_dir, CHECK_DATASET_ID, allow_partial=True, network=network)
        check, created = process_check(
            data_dir, SQLiteHealthStore(data_dir / HOBAT_DATABASE_FILENAME),
        )
    except (HealthProcessingError, HealthStoreError, OSError, ValueError, sqlite3.DatabaseError) as exc:
        details = "".join(f"\n- {dataset_id}: {reason}" for dataset_id, reason in skipped.items())
        print(f"health process: {exc}{details}", file=sys.stderr)
        return 1
    document = {
        "checkId": check.observation.observation_id, "networkId": check.observation.network_id,
        "observedAt": check.observation.observed_at, "created": created,
        "sources": dict(check.facts.sources), "skipped": sorted(skipped),
    }
    if args.json_output:
        print(json.dumps(document, sort_keys=True))
    else:
        print("Stored a new check." if document["created"]
              else "These files are already stored; no new check.")
        for source, state in document["sources"].items():
            print(f"- {SOURCE_NAMES[source]}: {state}")
    return 0


def _run_schema_migration(args, data_dir: Path) -> int:
    database_path = data_dir / HOBAT_DATABASE_FILENAME
    report = (
        inspect_health_schema_migrations(database_path)
        if args.check
        else apply_health_schema_migrations(database_path)
    )
    if args.json_output:
        print(json.dumps(report, sort_keys=True))
    elif report["outcome"] == "refused":
        print(
            f"Health schema migration refused [{report['errorCategory']}]: "
            f"{report.get('message', 'migration could not be completed')}",
            file=sys.stderr,
        )
    elif report["outcome"] == "pending":
        print(
            f"Health schema migration pending: "
            f"v{report['sourceSchemaVersion']} -> v{report['targetSchemaVersion']}."
        )
        for migration in report["migrations"]:
            print(
                f"- {migration['id']} "
                f"({migration['fromVersion']} -> {migration['toVersion']}, "
                f"{migration['mode']})"
            )
    elif report["outcome"] == "applied":
        print(
            f"Health schema migrated: v{report['sourceSchemaVersion']} -> "
            f"v{report['targetSchemaVersion']}; verified recovery copy: "
            f"{report.get('backupPath')}"
        )
        if report.get("repackRecommended"):
            print("Run 'td_cli system database repack' to shrink the file.")
    else:
        print(
            f"Health schema migration {report['outcome']}: "
            f"schema v{report['targetSchemaVersion']}."
        )
    return 1 if report["outcome"] == "refused" else 0


def _print_columns(rows: Sequence[Sequence[str]]) -> None:
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]) - 1)]
    for row in rows:
        print("  ".join([
            *(cell.ljust(width) for cell, width in zip(row, widths)), row[-1],
        ]).rstrip())


def _print_roster_sync(document: dict[str, Any], *, apply: bool) -> None:
    def address(device_id: str) -> str:
        return device_id.removeprefix("extaddr:")

    if document["actions"]:
        _print_columns([
            ("ACTION", "ADDRESS", "NAME", "STATE", "REASON"),
            *((item["action"],
               f"{', '.join(map(address, item['previousDeviceIds']))} → {address(item['deviceId'])}"
               if item["action"] == "move" else address(item["deviceId"]),
               item["label"] or "-", item["rosterState"], item["reason"] or "-")
              for item in document["actions"]),
        ])
        print()
    for hint in document["hints"]:
        device = f"{address(hint['deviceId'])}  {hint['label'] or '-'}"
        print(f"Hint: {device} is retired but online." if hint["hint"] == "retired-but-online"
              else f"Hint: {device} was last seen {hint['lastSeenAt'][:10]}; consider retiring it.")
    if document["hints"]:
        print()
    counts = document["counts"]
    print(f"{counts['moved']} moved, {counts['enrolled']} enrolled, {counts['hints']} hints")
    if not document["actions"]:
        print("No changes needed.")
    elif apply:
        print("Roster saved.")
    else:
        print("Preview only. Add --apply to save these changes.")


def _sync_roster(args: argparse.Namespace, data_dir: Path) -> int:
    from contextlib import nullcontext
    from device_label import _map_lock
    from td_device_label_maintenance import read_address_owners, resolve_network

    document = {"schemaVersion": 1, "operation": "roster-sync",
                "mode": "apply" if args.apply else "preview"}
    database_path = data_dir / HOBAT_DATABASE_FILENAME
    if not database_path.is_file():
        document.update(
            status="no-database", networkId=args.network,
            counts={"moved": 0, "enrolled": 0, "hints": 0}, actions=[], hints=[],
        )
        print(json.dumps(document, sort_keys=True) if args.json_output
              else "No health database yet, so there is nothing to sync.")
        return 0
    network_id = resolve_network(data_dir, args.network)
    store = SQLiteHealthStore(database_path, read_only=not args.apply)
    lock = _map_lock(data_dir / EXTADDR_DEVICE_LABEL_MAP_FILENAME) if args.apply else nullcontext()
    with lock:
        previous, labels = read_address_owners(data_dir)
        result = sync_roster(store, network_id=network_id, previous_addresses=previous,
                             labels=labels, apply=args.apply)
    document.update(result, status=(
        "evaluated" if not args.apply else "applied" if result["actions"] else "no-change"
    ))
    if args.json_output:
        if args.summary:
            document.update(actions=[], hints=[])
        print(json.dumps(document, sort_keys=True))
    else:
        _print_roster_sync(document, apply=args.apply)
    return 0


def _show_roster(args: argparse.Namespace, data_dir: Path) -> int:
    from extaddr_device_label_map import load_extaddr_device_label_map_flexible
    from td_device_label_maintenance import resolve_network

    database_path = data_dir / HOBAT_DATABASE_FILENAME
    if not database_path.is_file():
        if args.device:
            raise HealthStoreError("there is no health database yet; process health first")
        print(json.dumps({"networkId": args.network, "devices": []}) if args.json_output
              else "No health database yet.")
        return 0
    network_id = resolve_network(data_dir, args.network)
    store = SQLiteHealthStore(database_path, read_only=not args.device)
    document: dict[str, Any] = {"networkId": network_id}
    if args.device:
        mutation = set_cli_roster_device(
            store, network_id=network_id, device_id=device_id_from_ext_address(args.device),
            label=None, state=args.state, label_supplied=False, reason=args.reason,
        )
        document["mutation"] = asdict(mutation)
    label_map = data_dir / EXTADDR_DEVICE_LABEL_MAP_FILENAME
    labels = load_extaddr_device_label_map_flexible(str(label_map)) if label_map.is_file() else {}
    devices = [
        {**record, "display_label":
            labels.get(record["device_id"].removeprefix("extaddr:")) or record["label"]}
        for record in store.expected_device_records(network_id)
        if not args.device or record["device_id"] == mutation.device_id
    ]
    devices.sort(key=lambda item: ((item["display_label"] or "").casefold(), item["device_id"]))
    document["devices"] = devices
    if args.json_output:
        print(json.dumps(document, sort_keys=True))
        return 0
    if not devices:
        print("The roster is empty.")
        return 0
    _print_columns([
        ("ADDRESS", "NAME", "STATE", "REASON"),
        *((item["device_id"].removeprefix("extaddr:"), item["display_label"] or "-",
           item["roster_state"], item["reason"] or "-") for item in devices),
    ])
    if args.device:
        print("Roster saved." if mutation.changed else "No changes needed.")
    return 0


def _run_roster(args: argparse.Namespace, parser: argparse.ArgumentParser, data_dir: Path) -> int:
    if args.apply and not args.sync:
        parser.error("--apply requires --sync")
    if args.summary and not (args.sync and args.json_output):
        parser.error("--summary requires --sync --json")
    if bool(args.device) != (args.state is not None):
        parser.error("--device and --state must be used together")
    if args.reason is not None and not args.device:
        parser.error("--reason requires --device")
    if args.network is not None and not re.fullmatch(r"extpan:[0-9a-f]{16}", args.network):
        parser.error("--network must be a canonical extpan identifier")
    try:
        return (_sync_roster if args.sync else _show_roster)(args, data_dir)
    except (HealthStoreError, OSError, ValueError, RecursionError, sqlite3.DatabaseError) as exc:
        print(f"health roster: {exc}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.health_command is not None and (
        args.changes or args.night is not None or args.result_network or args.result_json
    ):
        parser.error(f"put options after '{args.health_command}'; --changes and --night "
                     "are for 'td_cli health' alone")
    data_dir = resolve_data_dir(
        args.datadir, create_default=args.health_command in {"process", "purge"},
    )
    if args.health_command == "migrate":
        return _run_schema_migration(args, data_dir)
    run = {
        None: _run_health, "process": _run_process, "roster": _run_roster, "purge": _run_purge,
    }[args.health_command]
    return run(args, parser, data_dir)


if __name__ == "__main__":
    raise SystemExit(main())