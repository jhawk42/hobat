#!/usr/bin/env python3
"""Read, edit, import, and maintain the static Thread device label map."""

import os
import sys
import argparse
import fcntl
import hashlib
import json
import logging
import re
import shutil
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from td_const import (
    EXTADDR_DEVICE_LABEL_MAP_FILENAME,
    TD_DATA_DIR_ARG_HELP,
)
from util_data import (
    TDRequiredInputMissingError,
    data_file_path,
    require_existing_input_file,
    resolve_data_dir,
    save_json_atomic,
    save_text_atomic,
)
from extaddr_device_label_map import EXTADDR_FIELD_ALIASES, load_extaddr_device_label_map

EXTADDR_PATTERN = re.compile(r"^[0-9a-fA-F]{16}$")
DEVICE_LABEL_MAX_LENGTH = 128
MAP_LOCK_TIMEOUT = 5.0
DAILY_BACKUPS = 5


class ExtaddrNotFoundError(LookupError):
    """Raised when a requested extAddress is not present in the static map."""


class MapBusyError(TimeoutError):
    """Raised when another map writer holds the lock too long."""


def normalize_valid_eui(value):
    if not isinstance(value, str):
        raise ValueError("eui must be a string")
    normalized = value.strip().replace(":", "").replace("-", "").lower()
    if not EXTADDR_PATTERN.fullmatch(normalized) or normalized == "0" * 16:
        raise ValueError("eui must be a nonzero 16-digit hexadecimal value")
    return normalized


def validate_device_label_comment(value):
    if not isinstance(value, str) or len(value) > 512:
        raise ValueError("comment must be a string of at most 512 characters")
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise ValueError("comment must not contain control characters")


def _record_extaddr(record):
    return normalize_valid_extaddr(
        record.get("extAddress") or record.get("extaddr") or record.get("Extended MAC")
    )


def _record_eui(record):
    values = [normalize_valid_eui(record[key]) for key in ("eui", "eui64") if key in record]
    if len(set(values)) > 1:
        raise ValueError("conflicting eui and eui64 values")
    return values[0] if values else None


def _validate_records(records, *, final=False):
    if not isinstance(records, list):
        raise ValueError("static extAddress map must contain a JSON list")
    addresses = set()
    euis = set()
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise ValueError(f"static map entry {index} must be a JSON object")
        primary = _record_extaddr(record)
        normalize_valid_device_label(record.get("deviceLabel") or record.get("device_label"))
        eui = _record_eui(record)
        if "lastUpdated" in record:
            stamp = record["lastUpdated"]
            if not isinstance(stamp, str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", stamp
            ):
                raise ValueError("lastUpdated must be UTC ISO 8601 with second precision")
            try:
                datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
            except ValueError as exc:
                raise ValueError("invalid lastUpdated timestamp") from exc
        if "comment" in record:
            validate_device_label_comment(record["comment"])
        history = record.get("previousExtAddresses", [])
        if not isinstance(history, list):
            raise ValueError("previousExtAddresses must be a list")
        history = [normalize_valid_extaddr(value) for value in history]
        if final:
            if eui is not None and eui in euis:
                raise ValueError(f"duplicate eui {eui}")
            if eui is not None:
                euis.add(eui)
            for address in [primary, *history]:
                if address in addresses:
                    raise ValueError(f"duplicate extAddress ownership: {address}")
                addresses.add(address)


@contextmanager
def _map_lock(path, timeout=MAP_LOCK_TIMEOUT):
    path = Path(path).resolve()
    with path.with_name(path.name + ".lock").open("a") as lock_file:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise MapBusyError("map busy")
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _object_spans(content):
    """Return exact top-level array member bytes, without surrounding whitespace."""
    text = content.decode("utf-8")
    decoder = json.JSONDecoder()

    def whitespace(index):
        while index < len(text) and text[index] in " \r\n\t":
            index += 1
        return index

    pos = whitespace(0)
    if pos == len(text) or text[pos] != "[":
        raise ValueError("map is not a JSON array")
    pos = whitespace(pos + 1)
    spans = []
    while pos < len(text) and text[pos] != "]":
        start = pos
        _, pos = decoder.raw_decode(text, pos)
        spans.append(text[start:pos].encode("utf-8"))
        pos = whitespace(pos)
        if pos < len(text) and text[pos] == ",":
            pos = whitespace(pos + 1)
        else:
            break
    if pos >= len(text) or text[pos] != "]" or whitespace(pos + 1) != len(text):
        raise ValueError("invalid map array")
    return spans


def _serialize_preserving_rows(original, before, after):
    """Keep the original JSON object text of every untouched row."""
    old_spans = _object_spans(original)
    new_spans = _object_spans(json.dumps(after, indent=4).encode("utf-8"))
    if len(old_spans) != len(before) or len(new_spans) != len(after):
        raise ValueError("cannot locate original row bytes")
    old_rows = {_record_extaddr(row): (row, old_spans[index])
                for index, row in enumerate(before)}
    for index, row in enumerate(after):
        old_row, old_span = old_rows.get(_record_extaddr(row), (None, None))
        if row == old_row:
            new_spans[index] = old_span
    return "[\n    " + ",\n    ".join(span.decode("utf-8") for span in new_spans) + "\n]"


def _copy_atomic(source, target):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=target.name + ".", delete=False) as out:
            temp_path = Path(out.name)
            with source.open("rb") as stream:
                shutil.copyfileobj(stream, out)
        os.replace(temp_path, target)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _save_daily_backup(path):
    """Keep the map as it was before each UTC day's first write, for five days."""
    daily = path.with_name(f"{path.name}.bak-{datetime.now(timezone.utc):%Y-%m-%d}")
    if not daily.exists():
        _copy_atomic(path, daily)
    dated = re.compile(re.escape(path.name) + r"\.bak-\d{4}-\d{2}-\d{2}")
    backups = sorted(item for item in path.parent.iterdir() if dated.fullmatch(item.name))
    for old in backups[:-DAILY_BACKUPS]:
        old.unlink(missing_ok=True)


def _save_map(records, path, *, serialized=None):
    _validate_records(records, final=True)
    path = Path(path)
    if path.exists():
        _save_daily_backup(path)
        _copy_atomic(path, path.with_name(path.name + ".bak"))
    if serialized is None:
        save_json_atomic(records, path)
    else:
        save_text_atomic(serialized, path)


def _timestamp(clock):
    return (clock() if clock else datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def normalize_valid_extaddr(value):
    """Return a validated 16-digit Thread Extended Address in lowercase."""
    if not isinstance(value, str):
        raise ValueError("extAddress must be a string")
    normalized = value.strip().lower()
    if not EXTADDR_PATTERN.fullmatch(normalized):
        raise ValueError("extAddress must be exactly 16 hexadecimal characters")
    return normalized


def normalize_valid_device_label(value):
    """Return a trimmed label after applying the device-label contract."""
    if not isinstance(value, str):
        raise ValueError("deviceLabel must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError("deviceLabel must not be blank")
    if len(normalized) > DEVICE_LABEL_MAX_LENGTH:
        raise ValueError(
            f"deviceLabel must be at most {DEVICE_LABEL_MAX_LENGTH} characters"
        )
    if any(unicodedata.category(char) == "Cc" for char in normalized):
        raise ValueError("deviceLabel must not contain control characters")
    return normalized


def _load_static_records_strict(extaddr_json_path, *, allow_missing=False, fingerprints=None):
    """Load map records without dropping fields or accepting ambiguous keys."""
    path = Path(extaddr_json_path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if allow_missing:
            if fingerprints is not None:
                fingerprints["map"] = None
            return []
        raise

    if fingerprints is not None:
        fingerprints["map"] = hashlib.sha256(raw).hexdigest()
    records = json.loads(raw.decode("utf-8"))
    _validate_records(records)
    return records


def read_device_label(extaddr_json_path, extaddr, *, observed_eui=None, resolution=False):
    """Read one device label from the static map without mutating it."""
    normalized_extaddr = normalize_valid_extaddr(extaddr)
    records = _load_static_records_strict(extaddr_json_path)
    addresses = [_record_extaddr(record) for record in records]
    if len(addresses) != len(set(addresses)):
        raise ValueError("duplicate extAddress in static map")
    for record, address in zip(records, addresses):
        if address == normalized_extaddr:
            return _label_result(record, resolution="primary" if resolution else None)
    historical = [record for record in records if any(
        normalize_valid_extaddr(value) == normalized_extaddr
        for value in record.get("previousExtAddresses", [])
    )]
    if len(historical) == 1:
        return _label_result(historical[0], resolution="history" if resolution else None)
    if observed_eui is not None:
        eui = normalize_valid_eui(observed_eui)
        matches = [record for record in records if _record_eui(record) == eui]
        if len(matches) == 1:
            return _label_result(matches[0], resolution="eui" if resolution else None)
    raise ExtaddrNotFoundError(normalized_extaddr)


def _label_result(record, *, resolution=None):
    result = {
        "extAddress": _record_extaddr(record),
        "deviceLabel": normalize_valid_device_label(
            record.get("deviceLabel") or record.get("device_label")
        ),
    }
    if (eui := _record_eui(record)) is not None:
        result["eui"] = eui
    result.update({key: record[key] for key in ("comment", "lastUpdated") if key in record})
    if resolution is not None:
        result.update(
            resolution=resolution,
            previousExtAddresses=[normalize_valid_extaddr(value)
                                   for value in record.get("previousExtAddresses", [])],
        )
    return result


def upsert_device_label(
    extaddr_json_path, extaddr, device_label, *, eui=None, observed_eui=None,
    comment=None, yes=False, clock=None,
):
    """Insert or update one label and atomically persist the static map."""
    normalized_extaddr = normalize_valid_extaddr(extaddr)
    normalized_label = normalize_valid_device_label(device_label)
    normalized_eui = normalize_valid_eui(eui) if eui is not None else None
    observed_eui = normalize_valid_eui(observed_eui) if observed_eui is not None else None
    if normalized_eui is not None and observed_eui is not None:
        raise ValueError("--eui and --observed-eui are mutually exclusive")
    if comment is not None:
        validate_device_label_comment(comment)
    with _map_lock(extaddr_json_path):
        return _upsert_device_label_locked(
            extaddr_json_path, normalized_extaddr, normalized_label,
            normalized_eui, observed_eui, comment, yes, clock,
        )


def _upsert_device_label_locked(
    extaddr_json_path, normalized_extaddr, normalized_label, eui, observed_eui,
    comment, yes, clock,
):
    records = _load_static_records_strict(extaddr_json_path, allow_missing=True)
    observed_result = {}
    if observed_eui is not None:
        current = next((row for row in records if _record_extaddr(row) == normalized_extaddr), None)
        current_eui = _record_eui(current) if current is not None else None
        owners = [
            row for row in records
            if _record_extaddr(row) != normalized_extaddr and _record_eui(row) == observed_eui
        ]
        if current_eui is not None:
            observed_result["euiOutcome"] = (
                "unchanged" if current_eui == observed_eui else "skipped-different"
            )
        elif owners:
            if len(owners) != 1:
                raise ValueError(f"multiple map rows own observed EUI {observed_eui}")
            owner = _label_result(owners[0])
            observed_result.update(
                euiOutcome="skipped-owned-by",
                euiOwner={key: owner[key] for key in ("extAddress", "deviceLabel")},
            )
        else:
            eui = observed_eui
            observed_result["euiOutcome"] = "set"
    if eui is not None and any(
        _record_extaddr(record) != normalized_extaddr and _record_eui(record) == eui
        for record in records
    ):
        raise ValueError(f"duplicate eui {eui}")

    operation = "inserted"
    changed = False
    for record in records:
        record_extaddr = _record_extaddr(record)
        if record_extaddr != normalized_extaddr:
            continue
        current_eui = _record_eui(record)
        if eui is not None and current_eui is not None and eui != current_eui and not yes:
            raise ValueError("replacing an existing eui requires --yes")
        label_key = "deviceLabel" if record.get("deviceLabel") else "device_label"
        if normalize_valid_device_label(record[label_key]) != normalized_label:
            record[label_key] = normalized_label
            record.pop("labelSource", None)
            changed = True
        if eui is not None and eui != current_eui:
            record.pop("eui64", None)
            record["eui"] = eui
            changed = True
        if comment is not None:
            if comment == "":
                if "comment" in record:
                    del record["comment"]
                    changed = True
            elif record.get("comment") != comment:
                record["comment"] = comment
                changed = True
        operation = "updated"
        break
    else:
        record = {"extAddress": normalized_extaddr, "deviceLabel": normalized_label}
        if eui is not None:
            record["eui"] = eui
        if comment:
            record["comment"] = comment
        records.append(record)
        changed = True

    if not changed:
        if observed_eui is not None:
            _validate_records(records, final=True)
        return {**_label_result(record), "operation": operation, **observed_result}

    record["lastUpdated"] = _timestamp(clock)

    records.sort(
        key=lambda record: normalize_valid_extaddr(
            record.get("extAddress")
            or record.get("extaddr")
            or record.get("Extended MAC")
        )
    )
    _save_map(records, extaddr_json_path)
    return {**_label_result(record), "operation": operation, **observed_result}

def _is_valid_label(value):
    return isinstance(value, str) and bool(value.strip())


def strip_dns_sd_service_suffix(name, scope):
    """Strip only the DNS-SD suffix declared by the record."""
    if not isinstance(name, str):
        return ""
    name = name.strip()
    if not isinstance(scope, str):
        return name
    scope = scope.strip().removesuffix(".")
    if not re.fullmatch(r"_[A-Za-z0-9-]+\._(?:udp|tcp)\.local", scope, re.IGNORECASE):
        return name
    suffix = "." + scope
    bare = name.removesuffix(".")
    if bare.lower() == scope.lower():
        return ""
    return bare[:-len(suffix)].strip() if bare.lower().endswith(suffix.lower()) else name


def merge_extaddr_files(
    extaddr_json_path,
    merge_input_file_path,
    *,
    clock=None,
    dry_run=False,
    fingerprints=None,
):
    """
    Add addresses from an operator-selected file that the map does not have.
    
    Args:
        extaddr_json_path: Path to td-static-extaddr-device-label.json
        merge_input_file_path: Path to a JSON list with extended addresses and labels or names
    
    Returns:
        Tuple of (num_added, added_entries)
    """
    arguments = (extaddr_json_path, merge_input_file_path, clock)
    if dry_run:
        return _merge_extaddr_files(*arguments, dry_run=True, fingerprints=fingerprints)
    with _map_lock(extaddr_json_path):
        return _merge_extaddr_files(*arguments, dry_run=False)


def _merge_extaddr_files(
    extaddr_json_path, merge_input_file_path, clock, *, dry_run, fingerprints=None,
):
    static_data = _load_static_records_strict(
        extaddr_json_path, allow_missing=True, fingerprints=fingerprints
    )
    if static_data:
        logging.info(
            "Loaded %d entries from static extaddr file: %s",
            len(static_data),
            extaddr_json_path,
        )
    else:
        logging.warning(
            "No valid entries found in static extaddr file: %s", extaddr_json_path)

    static_extaddrs = {_record_extaddr(record) for record in static_data}
    static_extaddrs.update(
        normalize_valid_extaddr(address)
        for record in static_data
        for address in record.get("previousExtAddresses", [])
    )

    try:
        # Short circuit if merge input file does not exist
        if not os.path.exists(merge_input_file_path):
            logging.error(f"Merge input file does not exist: {merge_input_file_path}")
            return 0, []

        input_bytes = Path(merge_input_file_path).read_bytes()
        if fingerprints is not None:
            fingerprints["input"] = hashlib.sha256(input_bytes).hexdigest()
        merge_input_data = json.loads(input_bytes.decode("utf-8"))
        logging.info(f"Loaded {len(merge_input_data)} entries from merge input file: {merge_input_file_path}")
    except Exception as e:
        logging.error(f"Failed to load merge input file: {merge_input_file_path}: {e}")
        return 0, []
    
    # Build merge input entries dict, skipping items without required fields.
    # Prefer a source label, then name.
    merge_input_entries = {}
    for i, item in enumerate(merge_input_data):
        if item.get('scope') == '_trel._udp.local.':
            continue

        raw_extaddr = next(
            (item[field_name] for field_name in EXTADDR_FIELD_ALIASES if item.get(field_name)),
            None,
        )
        if raw_extaddr is None:
            logging.warning(
                "Merge input entry %s missing an extended-address field: %s",
                i,
                json.dumps(item, indent=4),
            )
            continue
        try:
            extaddr = normalize_valid_extaddr(raw_extaddr)
        except ValueError:
            logging.warning(
                "Merge input entry %s has invalid extended address: %r",
                i,
                raw_extaddr,
            )
            continue

        device_label = item.get('deviceLabel') or item.get('device_label')
        name = strip_dns_sd_service_suffix(item.get('name'), item.get('scope'))

        if _is_valid_label(device_label):
            merge_input_entries[extaddr] = device_label.strip()
            continue
        if _is_valid_label(name):
            merge_input_entries[extaddr] = name.strip()
            continue

        logging.warning(
            "Merge input entry %s (extaddr=%s) missing usable 'device_label' and 'name' fields",
            i,
            extaddr,
        )
    
    # Find missing extaddrs
    missing_extaddrs = set(merge_input_entries.keys()) - static_extaddrs
    
    if not missing_extaddrs:
        return 0, []
    
    # Create entries for missing extaddrs
    added_entries = []
    for extaddr in sorted(missing_extaddrs):
        new_entry = {
            "extaddr": extaddr,
            "device_label": merge_input_entries[extaddr]
        }
        added_entries.append(new_entry)
    
    static_data.extend(
        {
            "extAddress": entry["extaddr"],
            "deviceLabel": entry["device_label"],
            "lastUpdated": _timestamp(clock),
        }
        for entry in added_entries
    )
    static_data.sort(
        key=lambda item: normalize_valid_extaddr(
            item.get("extAddress")
            or item.get("extaddr")
            or item.get("Extended MAC")
        )
    )
    
    # Write updated data back to static file
    if dry_run:
        _validate_records(static_data, final=True)
    else:
        _save_map(static_data, extaddr_json_path)
        logging.debug("Saved extaddr data into %s as JSON:\n%s",
                      extaddr_json_path, json.dumps(static_data, indent=4))
    return len(added_entries), added_entries


def _build_parser():
    parser = argparse.ArgumentParser(
        prog='td_cli device-label',
        description='Maintain the static Thread device label map from cached files.',
    )
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument('--maintain', action='store_true',
                           help='Preview new, moved, and renamed devices found in cached files')
    operation.add_argument('--read-extaddr', metavar='EXTADDR', help='Read one label as JSON')
    operation.add_argument('--update-extaddr', metavar='EXTADDR', help='Add or change one label')
    operation.add_argument('--merge-input-file', metavar='FILE',
                           help='Import missing addresses and labels from a file you choose')
    operation.add_argument('--save-label', metavar='EXTADDR', help=argparse.SUPPRESS)
    parser.add_argument('--apply', action='store_true', help='Save the changes found by --maintain')
    parser.add_argument('--network', metavar='NETWORK_ID',
                        help='Network for --maintain (default: TD_EXT_PAN_ID, then cached network info)')
    parser.add_argument('--max-evidence-age', type=int, metavar='SECONDS',
                        help='Oldest device sighting --maintain uses (default: 86400)')
    parser.add_argument('--json', dest='json_output', action='store_true', help='Print --maintain results as JSON')
    parser.add_argument('--summary', action='store_true', help='Omit per-device rows from --maintain --json')
    parser.add_argument('--device-label', help='Label for --update-extaddr')
    eui = parser.add_mutually_exclusive_group()
    eui.add_argument('--eui', '--eui64', help='EUI-64 for --update-extaddr')
    eui.add_argument('--observed-eui', help='Record EUI-64 only if not already stored or owned')
    parser.add_argument('--comment', help='Comment for --update-extaddr; empty clears it')
    parser.add_argument('--yes', action='store_true', help='Allow --eui to replace a stored EUI')
    parser.add_argument('--dry-run', action='store_true', help='Preview --merge-input-file without writing')
    parser.add_argument('--datadir', default=None, help=TD_DATA_DIR_ARG_HELP)
    return parser


# Options each operation accepts, besides --datadir.
_OPERATION_OPTIONS = {
    'maintain': {'apply', 'network', 'max_evidence_age', 'json_output', 'summary'},
    'save_label': {'json_output'},
    'read_extaddr': set(),
    'update_extaddr': {'device_label', 'eui', 'observed_eui', 'comment', 'yes'},
    'merge_input_file': {'dry_run'},
}


def _check_options(parser, args, operation):
    allowed = _OPERATION_OPTIONS[operation]
    for name in sorted(set().union(*_OPERATION_OPTIONS.values()) - allowed):
        if getattr(args, name) not in (None, False):
            option = '--json' if name == 'json_output' else f"--{name.replace('_', '-')}"
            parser.error(f"{option} is not valid with --{operation.replace('_', '-')}")
    if operation == 'update_extaddr' and args.device_label is None:
        parser.error('--update-extaddr requires --device-label')
    if args.summary and not args.json_output:
        parser.error('--summary requires --json')


def main(argv=None):
    """Main entry point."""
    logging.basicConfig(
        level=logging.INFO,
        format='%(levelname)s: %(message)s'
    )
    parser = _build_parser()
    args = parser.parse_args(argv)
    operation = next((name for name in _OPERATION_OPTIONS if getattr(args, name) not in (None, False)), None)
    if operation is None:
        used = [name for name in set().union(*_OPERATION_OPTIONS.values()) if getattr(args, name) not in (None, False)]
        if used:
            parser.error('choose --maintain, --read-extaddr, --update-extaddr, or --merge-input-file')
        parser.print_help()
        return 0
    _check_options(parser, args, operation)

    if operation in ('maintain', 'save_label'):
        from td_device_label_maintenance import run_maintenance, run_save_label

        directory = resolve_data_dir(data_dir=args.datadir, create_default=False)
        return run_maintenance(args, directory) if args.maintain else run_save_label(args.save_label, directory)

    td_data_dir = resolve_data_dir(data_dir=args.datadir)
    extaddr_json_filename = data_file_path(EXTADDR_DEVICE_LABEL_MAP_FILENAME, td_data_dir)
    if operation == 'merge_input_file':
        return _run_import(args, td_data_dir, extaddr_json_filename)
    try:
        if operation == 'read_extaddr':
            result = read_device_label(extaddr_json_filename, args.read_extaddr)
        else:
            result = upsert_device_label(
                extaddr_json_filename,
                args.update_extaddr,
                args.device_label,
                eui=args.eui,
                observed_eui=args.observed_eui,
                comment=args.comment,
                yes=args.yes,
            )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except FileNotFoundError as exc:
        print(f"Static extAddress map not found: {exc}", file=sys.stderr)
        return 4
    except ExtaddrNotFoundError as exc:
        print(f"extAddress not found: {exc}", file=sys.stderr)
        return 6
    except MapBusyError as exc:
        print(str(exc), file=sys.stderr)
        return 7
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        print(f"Invalid static extAddress map or argument: {exc}", file=sys.stderr)
        return 5
    except OSError as exc:
        print(f"Failed to access static extAddress map: {exc}", file=sys.stderr)
        return 3


def _run_import(args, td_data_dir, extaddr_json_filename):
    merge_input_file = Path(args.merge_input_file)
    if not merge_input_file.is_file():
        merge_input_file = data_file_path(merge_input_file, td_data_dir)
    try:
        require_existing_input_file(
            Path(merge_input_file),
            command_path="device-label",
            data_dir=td_data_dir,
            classification="required",
            action="fail code=4",
        )
        fingerprints = {} if args.dry_run else None
        num_added, added_entries = merge_extaddr_files(
            extaddr_json_filename, merge_input_file, dry_run=args.dry_run, fingerprints=fingerprints,
        )
        if fingerprints is not None:
            print(f"Snapshot SHA-256: {json.dumps(fingerprints, sort_keys=True)}")
        if num_added == 0:
            print("No missing extaddr entries found. No changes made.")
            return 0
        print(f"{'Would add' if args.dry_run else 'Added'} {num_added} new extaddr entry/entries:")
        for entry in added_entries:
            print(f"  {entry['extaddr']}: {entry['device_label']}")
        return 0
    except TDRequiredInputMissingError as exc:
        print(str(exc), file=sys.stderr)
        return 4
    except MapBusyError as exc:
        print(str(exc), file=sys.stderr)
        return 7
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        print(f"Invalid payload while merging extaddr map: {exc}", file=sys.stderr)
        return 5
    except Exception as e:
        print(f"Error during merge: {e}", file=sys.stderr)
        return 3


if __name__ == '__main__':
    sys.exit(main())
