"""Command-line interface for cache-only health processing."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Sequence

from td_const import EXTADDR_DEVICE_LABEL_MAP_FILENAME
from td_health_manifest import load_health_manifest
from td_health_manifest_history import load_manifest_history
from td_health_observation_model import device_id_from_ext_address
from td_health_observation_store import HOBAT_DATABASE_FILENAME, HealthStoreError
from td_health_policy import load_health_policy
from td_health_processor import ProcessingResult, build_processing_result, process_health
from td_health_roster_mutation import (
    ROSTER_STATES,
    set_cli_roster_device,
    sync_roster,
)
from td_health_sqlite import (
    ReassessmentBaselineUnavailable,
    SQLiteHealthStore,
    apply_health_schema_migrations,
    inspect_health_schema_migrations,
)
from td_health_migration import (
    HealthMigrationError,
    history_migration_report,
    inventory_health_history,
    migrate_health_history,
)
from util_data import resolve_data_dir, save_json_atomic


LATEST_REPORT_FILENAME = "td-health-latest.json"
DEFAULT_HEALTH_PURGE_KEEP_DAYS = 10


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="td_cli health",
        description="Thread network health commands.",
    )
    parser.add_argument("--datadir", default=None)
    commands = parser.add_subparsers(dest="health_command", required=True)
    process_dataset = commands.add_parser(
        "process-dataset",
        description="Assess approved cached Thread datasets without live collection.",
    )
    process_dataset.add_argument(
        "--dataset",
        required=True,
        choices=["all", *sorted(load_health_manifest().datasets)],
        help="Approved health-eligible dataset ID, or 'all'.",
    )
    process_dataset.add_argument("--allow-partial", action="store_true")
    process_dataset.add_argument("--dry-run", action="store_true")
    process_dataset.add_argument("--json", action="store_true", dest="json_output")
    process_dataset.add_argument(
        "--export-latest",
        nargs="?",
        const=LATEST_REPORT_FILENAME,
        metavar="FILE",
        help="Write a non-authoritative latest report under the data directory.",
    )
    process_dataset.add_argument(
        "--policy-config-dir",
        type=Path,
        default=None,
        help="Directory containing td-health-policy.json.",
    )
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
    compare = commands.add_parser("compare", description="Compare two stored health assessments.")
    compare.add_argument("--before-assessment", required=True)
    compare.add_argument("--after-assessment", required=True)
    compare.add_argument("--dry-run", action="store_true")
    compare.add_argument("--json", action="store_true", dest="json_output")
    prepare = commands.add_parser(
        "prepare-history", description="Prepare bounded retained health evidence without collection.",
    )
    prepare.add_argument("--network", required=True, dest="network_id")
    prepare.add_argument("--limit", type=int, default=25)
    prepare.add_argument("--max-pairs", type=int, default=100)
    prepare.add_argument("--cursor")
    prepare.add_argument("--dry-run", action="store_true")
    prepare.add_argument("--json", action="store_true", dest="json_output")
    migrate = commands.add_parser(
        "migrate-history",
        description="Replay retained health assessments without collecting data.",
    )
    migrate.add_argument(
        "--dataset",
        required=True,
        help="Current, archived, or retained dataset ID, or 'all'.",
    )
    migrate.add_argument("--network", dest="network_id")
    migrate.add_argument("--policy-config-dir", type=Path, default=None)
    migrate.add_argument("--allow-policy-change", action="store_true")
    migrate.add_argument("--dry-run", action="store_true")
    migrate.add_argument("--json", action="store_true", dest="json_output")
    migrate.add_argument("--yes", "--apply", action="store_true")
    migrate.add_argument("--backup-output", type=Path, default=None)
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
    retired = commands.add_parser(
        "purge-retired-results",
        description="Purge findings and comparisons for the seven retired health datasets only.",
    )
    retired.add_argument("--dry-run", action="store_true")
    retired.add_argument("--yes", "--apply", action="store_true")
    retired.add_argument("--json", action="store_true", dest="json_output")
    retired.add_argument("--backup-output", type=Path)
    for name, help_text in (
        (
            "purge",
            "Delete health observations older than a UTC cutoff and comparisons "
            "with either endpoint older than that cutoff.",
        ),
        ("purge-all", "Delete all health-domain records"),
        ("purge-by-device", "Delete health records for one device"),
    ):
        purge = commands.add_parser(name, description=help_text)
        purge.add_argument("--dry-run", action="store_true")
        purge.add_argument("--yes", "--apply", action="store_true")
        purge.add_argument("--json", action="store_true", dest="json_output")
        if name == "purge":
            purge.add_argument("--keep-days", type=int, default=DEFAULT_HEALTH_PURGE_KEEP_DAYS)
        if name == "purge-by-device":
            purge.add_argument("--device", required=True, metavar="EXTADDR")
            purge.add_argument("--network", dest="network_id")
    return parser


def _jsonable(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def result_document(result: ProcessingResult) -> dict[str, Any]:
    observation = result.observation
    assessment = result.assessment
    return {
        "schemaVersion": 2,
        "manifestVersion": load_health_manifest().schema_version,
        "datasourceId": observation.datasource_id,
        "datasetId": observation.dataset_id,
        "networkId": observation.network_id,
        "networkName": observation.network_name,
        "observationId": observation.observation_id,
        "assessmentId": assessment.assessment_id,
        "observedAt": observation.observed_at,
        "completeness": observation.completeness.value,
        "status": assessment.status.value,
        "confidence": assessment.confidence.value,
        "policyVersion": assessment.policy_version,
        "policyDigest": assessment.policy_digest,
        "evaluatorVersion": assessment.evaluator_version,
        "profileId": assessment.profile_id,
        "coverage": _jsonable(assessment.coverage),
        "findings": [_jsonable(asdict(finding)) for finding in assessment.findings],
        "observationCreated": result.observation_created,
        "assessmentCreated": result.assessment_created,
    }


def _print_human(document: dict[str, Any], *, dry_run: bool) -> None:
    mode = "dry run" if dry_run else (
        "stored" if document["assessmentCreated"] else "already current"
    )
    print(
        f"{document['status'].title()} ({document['confidence']} confidence), "
        f"{document['completeness']} observation, {mode}"
    )
    print(f"Network: {document['networkName'] or document['networkId']} [{document['networkId']}]")
    print(f"Dataset: {document['datasourceId']} / {document['datasetId']}")
    for finding in document["findings"]:
        if finding["status"] != "strong":
            print(f"- {finding['status'].title()}: {finding['title']} - {finding['summary']}")


def _confirm_purge(args: argparse.Namespace) -> bool:
    if args.dry_run or args.yes:
        return True
    return input("Permanently delete matching health records? [y/N] ").strip().lower() == "y"


def _run_purge(args: argparse.Namespace, data_dir: Path) -> int:
    if not _confirm_purge(args):
        print("Purge cancelled.")
        return 0
    store = SQLiteHealthStore(data_dir / HOBAT_DATABASE_FILENAME)
    if args.health_command == "purge":
        if args.keep_days < 0:
            raise ValueError("--keep-days must be zero or greater")
        cutoff = datetime.now(timezone.utc) - timedelta(days=args.keep_days)
        result = store.purge_before(cutoff, dry_run=args.dry_run)
    elif args.health_command == "purge-all":
        result = store.purge_all(dry_run=args.dry_run)
    else:
        device_id = device_id_from_ext_address(args.device)
        result = store.purge_device(
            device_id, network_id=args.network_id, dry_run=args.dry_run
        )
    document = {
        "command": args.health_command,
        "cutoff": result.cutoff,
        "dryRun": result.dry_run,
        "deleted": dict(result.deleted),
    }
    if args.json_output:
        print(json.dumps(document, sort_keys=True))
    else:
        mode = "Would delete" if result.dry_run else "Deleted"
        print(f"{mode} health records:")
        for table, count in result.deleted.items():
            print(f"- {table}: {count}")
        if result.cutoff:
            print(f"Cutoff (exclusive): {result.cutoff}")
    return 0


def _run_history_migration(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    data_dir: Path,
) -> int:
    if args.dry_run and args.backup_output is not None:
        parser.error("--dry-run cannot be combined with --backup-output")
    if args.backup_output is not None and not args.backup_output.is_absolute():
        parser.error("--backup-output must be an absolute directory path")
    if args.allow_policy_change and args.policy_config_dir is None:
        parser.error("--allow-policy-change requires --policy-config-dir")
    if args.network_id is not None and not re.fullmatch(
        r"extpan:[0-9a-f]{16}", args.network_id
    ):
        parser.error("--network must be a canonical extpan identifier")
    database_path = data_dir / HOBAT_DATABASE_FILENAME
    if not data_dir.is_dir() or not database_path.is_file():
        print(
            f"Health store is not available: {database_path}",
            file=sys.stderr,
        )
        return 4
    dataset_ids = (
        None
        if args.dataset == "all"
        else (args.dataset,)
    )
    config_dir = args.policy_config_dir or Path.cwd() / "config"
    try:
        resolver = load_manifest_history()
        policy = load_health_policy(config_dir)
        store = SQLiteHealthStore(database_path, read_only=True)
        inventory = inventory_health_history(
            store,
            target_policy=policy,
            dataset_ids=dataset_ids,
            network_id=args.network_id,
            resolver=resolver,
        )
    except (OSError, ValueError, HealthStoreError) as exc:
        print(f"Health history preflight failed: {exc}", file=__import__("sys").stderr)
        return 2

    native_digests = {item.policy_digest for item in inventory.items}
    policy_change = any(digest != policy.digest for digest in native_digests)
    if policy_change and (
        not args.allow_policy_change or args.policy_config_dir is None
    ):
        parser.error(
            "Target policy differs from or cannot be verified against native history; "
            "pass --policy-config-dir and --allow-policy-change to acknowledge it"
        )

    report = history_migration_report(
        inventory,
        dry_run=args.dry_run,
        target_policy=policy,
    )
    report["target"]["policyConfigDir"] = str(config_dir.resolve())
    report["target"]["nativePolicyDigests"] = sorted(
        digest for digest in native_digests if digest is not None
    )
    report["target"]["nativePolicyMatches"] = not policy_change
    report["target"]["policyChangeAcknowledged"] = args.allow_policy_change

    actionable = (
        report["totals"]["replayable"]
        + report["totals"]["replayableWithGaps"]
        + report["totals"]["preferencesChanged"]
    )
    if args.dry_run or actionable == 0:
        return_code = (
            1
            if report["totals"]["unsupported"] or report["totals"]["failed"]
            else 0
        )
    else:
        if args.backup_output is None:
            parser.error(
                "--backup-output is required when migration will create revisions "
                "or change preferences"
            )
        if not args.yes:
            if not sys.stdin.isatty():
                parser.error("Noninteractive history migration requires --yes")
            print(
                f"Schema {inventory.schema_version}; {len(inventory.items)} observations; "
                f"{report['totals']['replayableWithGaps']} with context gaps; "
                f"{report['totals']['unsupported']} unsupported. Backup: "
                f"{args.backup_output.resolve()}"
            )
            if input("Commit health-history migration? [y/N] ").strip().lower() != "y":
                report["outcome"] = "cancelled"
                return_code = 0
                if args.json_output:
                    print(json.dumps(report, sort_keys=True))
                else:
                    print("Health-history migration cancelled.")
                return return_code
        writable_store = SQLiteHealthStore(database_path, read_only=True)
        try:
            report = migrate_health_history(
                writable_store,
                data_dir=data_dir,
                target_policy=policy,
                inventory=inventory,
                backup_output=args.backup_output,
                resolver=resolver,
            )
        except (OSError, ValueError, HealthMigrationError) as exc:
            print(f"Health-history migration failed: {exc}", file=sys.stderr)
            return 1
        report["target"]["policyConfigDir"] = str(config_dir.resolve())
        report["target"]["nativePolicyDigests"] = sorted(
            digest for digest in native_digests if digest is not None
        )
        report["target"]["nativePolicyMatches"] = not policy_change
        report["target"]["policyChangeAcknowledged"] = args.allow_policy_change
        return_code = (
            1
            if report["totals"]["unsupported"] or report["totals"]["failed"]
            else 0
        )

    if args.json_output:
        print(json.dumps(report, sort_keys=True))
    else:
        print(
            f"Health history {report['outcome']}: "
            f"{report['totals']['observationsScanned']} observations scanned, "
            f"{report['totals']['alreadyCurrent']} already current, "
            f"{report['totals']['replayable']} replayable, "
            f"{report['totals']['replayableWithGaps']} replayable with gaps, "
            f"{report['totals']['unsupported']} unsupported, "
            f"{report['totals']['failed']} failed."
        )
        for item in report["items"]:
            if item["reasons"]:
                print(
                    f"- {item['networkId']} / {item['datasetId']} / "
                    f"{item['observationId']}: {item['eligibility']} "
                    f"({', '.join(item['reasons'])})"
                )
    return return_code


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
            counts={"moved": 0, "enrolled": 0, "hints": 0}, actions=[], hints=[], reassessment=[],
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
            document.update(actions=[], hints=[], reassessment=[])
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
    except ReassessmentBaselineUnavailable as exc:
        message = (f"{exc}. No changes were saved. Run "
                   "'td_cli health process-dataset --dataset all --allow-partial' and try again.")
    except (HealthStoreError, OSError, ValueError, RecursionError, sqlite3.DatabaseError) as exc:
        message = str(exc)
    print(f"health roster: {message}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    data_dir = resolve_data_dir(
        args.datadir,
        create_default=(
            args.health_command not in {"migrate-history", "migrate", "prepare-history", "roster"}
        ),
    )
    if args.health_command == "roster":
        return _run_roster(args, parser, data_dir)
    if args.health_command == "migrate":
        return _run_schema_migration(args, data_dir)
    if args.health_command == "prepare-history":
        if not 1 <= args.limit <= 25 or not 1 <= args.max_pairs <= 100:
            parser.error("Preparation requires limit 1-25 and max-pairs 1-100")
        database_path = data_dir / HOBAT_DATABASE_FILENAME
        if not database_path.is_file():
            parser.error("Health store is not available")
        try:
            store = SQLiteHealthStore(database_path, read_only=args.dry_run)
            report = store.prepare_history(
                network_id=args.network_id, limit=args.limit, max_pairs=args.max_pairs,
                cursor=args.cursor, dry_run=args.dry_run,
            )
        except (ValueError, sqlite3.DatabaseError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, sort_keys=True) if args.json_output else (
            f"Health preparation: {report['remainingObservations']} observations and "
            f"{report['remainingPairs']} pairs remain; cursor: {report['nextCursor']}"
        ))
        return 0
    if args.health_command == "migrate-history":
        return _run_history_migration(args, parser, data_dir)
    if args.health_command == "purge-retired-results":
        from td_system_backups import BackupError, create_backup

        database_path = data_dir / HOBAT_DATABASE_FILENAME
        if not database_path.is_file():
            parser.error("Health store is not available")
        if args.dry_run and args.backup_output is not None:
            parser.error("--dry-run cannot be combined with --backup-output")
        if not args.dry_run and args.backup_output is None:
            parser.error("--backup-output is required before destructive purging")
        if not _confirm_purge(args):
            print("Purge cancelled.")
            return 0
        try:
            store = SQLiteHealthStore(database_path, read_only=True)
            if not args.dry_run:
                create_backup(data_dir, args.backup_output)
            report = store.purge_retired_results(dry_run=args.dry_run)
        except (BackupError, OSError, ValueError, sqlite3.DatabaseError) as exc:
            parser.error(str(exc))
        report["backupOutput"] = str(args.backup_output) if args.backup_output else None
        print(json.dumps(report, sort_keys=True) if args.json_output else (
            f"Retired health results: {report['deleted']}"
        ))
        return 0
    if args.health_command in {"purge", "purge-all", "purge-by-device"}:
        return _run_purge(args, data_dir)
    if args.health_command == "compare":
        database_path = data_dir / HOBAT_DATABASE_FILENAME
        if not database_path.is_file():
            parser.error("Health store is not available")
        store = SQLiteHealthStore(database_path, read_only=args.dry_run)
        try:
            interval, items, created = store.compare_assessments(
                args.before_assessment, args.after_assessment, dry_run=args.dry_run,
            )
        except (KeyError, ValueError) as exc:
            parser.error(str(exc))
        document = {
            "schemaVersion": 1, "comparisonId": interval.comparison_id,
            "beforeAssessmentId": interval.before_assessment_id,
            "afterAssessmentId": interval.after_assessment_id,
            "comparable": interval.compatibility.comparable,
            "reasons": list(interval.compatibility.reasons),
            "itemCount": len(items), "created": created, "dryRun": args.dry_run,
        }
        print(json.dumps(document, sort_keys=True) if args.json_output else (
            f"Comparison {interval.comparison_id}: {len(items)} items, "
            f"{'comparable' if interval.compatibility.comparable else 'not comparable'}"
            f"{' (dry run)' if args.dry_run else ''}"
        ))
        return 0
    if args.dry_run and args.export_latest:
        parser.error("--dry-run cannot be combined with --export-latest")
    if args.dataset == "all" and args.export_latest:
        parser.error("--dataset all cannot be combined with --export-latest")

    policy = load_health_policy(args.policy_config_dir or Path.cwd() / "config")
    dataset_ids = (
        sorted(load_health_manifest().datasets)
        if args.dataset == "all"
        else [args.dataset]
    )
    documents = []
    database_path = data_dir / HOBAT_DATABASE_FILENAME
    store = (
        SQLiteHealthStore(database_path, read_only=True)
        if args.dry_run and database_path.is_file()
        else None
        if args.dry_run
        else SQLiteHealthStore(database_path)
    )
    for dataset_id in dataset_ids:
        kwargs = {
            "data_dir": data_dir,
            "dataset_id": dataset_id,
            "policy": policy,
            "allow_partial": args.allow_partial,
        }
        if args.dry_run:
            result = build_processing_result(**kwargs, store=store)
        else:
            result = process_health(**kwargs, store=store)
        documents.append(result_document(result))
    if args.dataset == "all" and not args.dry_run:
        store.reconcile_current_assessments(tuple(dataset_ids))
    document = documents[0]
    if args.export_latest:
        export_path = Path(args.export_latest)
        if export_path.is_absolute() or export_path.parent != Path("."):
            parser.error("--export-latest must be a leaf filename under --datadir")
        save_json_atomic(document, data_dir / export_path, add_trailing_newline=True)
    if args.json_output:
        print(json.dumps(documents if args.dataset == "all" else document, sort_keys=True))
    else:
        for index, item in enumerate(documents):
            if index:
                print()
            _print_human(item, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())