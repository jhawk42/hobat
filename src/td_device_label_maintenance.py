"""Automatic, ownership-aware maintenance of the single-network device label map."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
from time import monotonic

from device_label import (
    DEVICE_LABEL_MAX_LENGTH, EXTADDR_FIELD_ALIASES, MAP_LOCK_TIMEOUT, MapBusyError, _label_result, _map_lock,
    _record_eui, _record_extaddr, _save_map, _serialize_preserving_rows, _timestamp, _validate_records,
    normalize_valid_device_label, validate_device_label_comment,
)
from td_const import EXTADDR_DEVICE_LABEL_MAP_FILENAME, OTBR_CLI_THREAD_NETWORK_INFO_FILENAME
from td_device_label_sources import (
    NAME_SOURCES, PLACEHOLDER_PREFIX, SOURCE_FILES, SourceSkipped, collect_evidence, digest, names_by_source,
    read_stable, strict_json, valid_address, valid_eui,
)
from td_network_identity import network_id_from_ext_pan_id
from util_data import TD_EXT_PAN_ID_ENV_VAR, save_text_atomic


DEFAULT_MAX_AGE = 86400
MUTATIONS = ("fill", "insert", "move", "relabel", "return")
ACTIONS = (*MUTATIONS, "unchanged", "skipped", "conflict")
LOCK_DEADLINE_ENV = "TD_DEVICE_LABEL_INTERNAL_LOCK_DEADLINE"
COMMIT_INTENT_ENV = "TD_DEVICE_LABEL_INTERNAL_COMMIT_INTENT"
LOCK_ACQUIRED = "device-label-maintenance: map lock acquired"
SAVE_LABEL_LIMIT = 4096
SAVE_LABEL_RESULT_LIMIT = 4 * 1024 * 1024
_RESOLUTIONS = ("move", "return", "update-owner", "label-only")
_PLACEHOLDER_RANK = NAME_SOURCES.index("found")
_SUFFIX = re.compile(r" #[0-9a-f]{4}$")
_AUTOMATIC_FIELDS = {"extAddress", "deviceLabel", "labelSource", "lastUpdated"}
_HINTED = re.compile(r"found-|.*unknown", re.IGNORECASE)


class OwnershipError(ValueError):
    """The map cannot satisfy the ownership invariants."""


def _read_map(path):
    try:
        return read_stable(path)
    except SourceSkipped as exc:
        raise ValueError(f"{path.name} changed while reading") from exc


def resolve_network(directory, network=None):
    """Use the given network, then TD_EXT_PAN_ID, then the cached OTBR network info."""
    if network is not None:
        if not network.startswith("extpan:") or network_id_from_ext_pan_id(network[7:]) != network:
            raise ValueError("network must be canonical extpan:<16-hex>")
        return network
    if configured := os.environ.get(TD_EXT_PAN_ID_ENV_VAR):
        return network_id_from_ext_pan_id(configured)
    try:
        info = json.loads((Path(directory) / OTBR_CLI_THREAD_NETWORK_INFO_FILENAME).read_bytes())
        return network_id_from_ext_pan_id(info["extPanId"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(
            f"Thread network is unknown; pass --network extpan:<16-hex>, set {TD_EXT_PAN_ID_ENV_VAR}, "
            "or run td_cli otbr-cli thread-network-info"
        ) from exc


def _index(records):
    _validate_records(records)
    try:
        _validate_records(records, final=True)
    except ValueError as exc:
        raise OwnershipError(str(exc)) from exc
    addresses, history, euis = {}, {}, {}
    for index, row in enumerate(records):
        primary = valid_address(_record_extaddr(row))
        if any(valid_address(row[key]) != primary for key in EXTADDR_FIELD_ALIASES if key in row):
            raise OwnershipError(f"conflicting primary aliases for {primary}")
        addresses[primary] = index
        for value in row.get("previousExtAddresses", []):
            history[valid_address(value)] = index
        if (eui := _record_eui(row)) is not None:
            euis[valid_eui(eui)] = index
    return addresses, history, euis


def read_address_owners(directory):
    """Return validated old-to-current addresses, and the label of every address."""
    raw, _ = _read_map(Path(directory) / EXTADDR_DEVICE_LABEL_MAP_FILENAME)
    records = [] if raw is None else strict_json(raw)
    addresses, history, _ = _index(records)
    current = {index: address for address, index in addresses.items()}
    return (
        {old: current[index] for old, index in history.items()},
        {address: _label(records[index]) for address, index in (addresses | history).items()},
    )


def _label(row):
    return normalize_valid_device_label(row.get("deviceLabel") or row.get("device_label"))


def _name_rank(row):
    """Rank an automatic name in NAME_SOURCES; None means the operator owns the name."""
    source = row.get("labelSource")
    if isinstance(source, str) and source in NAME_SOURCES:
        return NAME_SOURCES.index(source)
    if source is None and _label(row).lower() in {
        f"{PLACEHOLDER_PREFIX}{str(value).strip().lower()}"
        for value in (_record_extaddr(row), *row.get("previousExtAddresses", []))
    }:
        return _PLACEHOLDER_RANK
    return None


def _is_untouched_automatic(row):
    """True when a row holds only what maintenance wrote before it learned the EUI."""
    return row.get("labelSource") in NAME_SOURCES and set(row) <= _AUTOMATIC_FIELDS


def _current_addresses(by_address, primary_of):
    """Pick the address each EUI uses now, or None when the newest sightings tie."""
    seen = defaultdict(set)
    for address, sightings in by_address.items():
        for item in sightings:
            if item.diagnostic and item.eui is not None:
                seen[item.eui].add(address)
    current = {}
    for eui, addresses in seen.items():
        # A sighting that reports another EUI shows this device has left that address.
        times = {
            address: [item.observed for item in by_address.get(address, ())
                      if item.diagnostic and item.eui in (None, eui)]
            for address in addresses | {primary_of.get(eui)}
        }
        newest = {address: max(observed) for address, observed in times.items() if observed}
        latest = max(newest.values())
        winners = [address for address, observed in newest.items() if observed == latest]
        current[eui] = winners[0] if len(winners) == 1 else None
    return current


def _best_name(names, address):
    for source in NAME_SOURCES[:_PLACEHOLDER_RANK]:
        if (name := names.get(source, {}).get(address)) is not None:
            return source, name
    return None, None


def _decide(records, sightings, names):
    """Decide what each recently seen address means for the map."""
    primary, history, owners = _index(records)
    by_address = defaultdict(list)
    for item in sightings:
        by_address[item.address].append(item)
    primary_of = {eui: _record_extaddr(records[index]) for eui, index in owners.items()}
    current = _current_addresses(by_address, primary_of)
    diagnosed = {item.address for item in sightings if item.diagnostic}
    known_names = {_SUFFIX.sub("", _label(row)).casefold() for row in records}
    known_names |= {_label(row).casefold() for row in records}
    name_users = Counter(
        name.casefold() for address in by_address.keys() | primary.keys()
        if (name := _best_name(names, address)[1])
    )

    decisions = []
    for address, seen in sorted(by_address.items()):
        euis = {item.eui for item in seen if item.eui is not None}
        eui = next(iter(euis)) if len(euis) == 1 else None
        row = primary.get(address)
        past = history.get(address)
        owner = owners.get(eui)
        old = primary_of.get(eui)
        released, replaces = None, False
        if len(euis) > 1 or any(item.conflict for item in seen):
            action, reason = "conflict", "inconsistent-address-eui-observations"
        elif eui is None and row is not None:
            action, reason = "unchanged", "known-address"
        elif eui is None and past is not None:
            action, reason = "unchanged", "previous-address"
        elif eui is None and address in diagnosed:
            action, reason = "insert", "new-address-without-eui"
        elif eui is None:
            # Name and presence sources can show a known device at an address diagnostics has not reached.
            name = _best_name(names, address)[1]
            if name is None:
                action, reason = "skipped", "no-name-or-diagnostics-yet"
            elif name.casefold() in known_names or name_users[name.casefold()] > 1:
                action, reason = "skipped", "name-belongs-to-another-device"
            else:
                action, reason = "insert", "named-new-address"
        elif row is not None and row == owner and current[eui] == address:
            action, reason = "unchanged", "already-matching"
        elif current[eui] is None:
            action, reason = "skipped", "equally-recent-addresses-for-eui"
        elif current[eui] != address:
            action, reason = "unchanged" if row is not None else "skipped", "older-address-for-eui"
        elif row is not None and owner is None:
            if _record_eui(records[row]) is None:
                action, reason = "fill", "eui-learned"
            else:
                action, reason = "conflict", "address-has-different-eui"
        elif row is not None and not _is_untouched_automatic(records[row]):
            action, reason = "conflict", "address-has-different-owner"
        elif past is not None and past != owner and _record_eui(records[past]) in (None, eui):
            action, reason = "conflict", "previous-owner-not-distinct"
        else:
            if owner is None:
                action, reason = "insert", "new-device"
            elif past == owner:
                action, reason = "return", "known-eui-at-previous-address"
            else:
                action, reason = "move", "known-eui-at-new-address"
            if past is not None and past != owner:
                released = _record_extaddr(records[past])
            replaces = row is not None
        decisions.append({
            "action": action, "reason": reason, "newExtAddress": address,
            "oldExtAddress": old if old is not None else address if row is not None else None,
            "releasedFrom": released, "replacesAutomaticRow": replaces, "eui": eui,
            "evidence": [{"file": item.file, "row": item.row, "observedAt": item.observed.isoformat(),
                          "basis": item.basis, "eui": item.eui} for item in seen],
        })
    return decisions


def _move(row, target):
    old = _record_extaddr(row)
    history = [value for value in row.get("previousExtAddresses", []) if valid_address(value) != target]
    row["previousExtAddresses"] = [old, *history]
    for key in ("extAddress", *(alias for alias in EXTADDR_FIELD_ALIASES if alias in row)):
        row[key] = target


def _apply(records, decisions, updated):
    """Apply address and EUI decisions. New rows get the placeholder name."""
    rows = [dict(row) for row in records]
    by_address = {_record_extaddr(row): row for row in rows}
    for decision in decisions:
        if decision["action"] in MUTATIONS and (release := decision["releasedFrom"]) is not None:
            row = by_address[release]
            row["previousExtAddresses"] = [
                value for value in row["previousExtAddresses"]
                if valid_address(value) != decision["newExtAddress"]
            ]
            row["lastUpdated"] = updated
    for decision in decisions:
        action, target = decision["action"], decision["newExtAddress"]
        if action not in MUTATIONS:
            continue
        if action == "insert":
            row = {"extAddress": target, "deviceLabel": f"{PLACEHOLDER_PREFIX}{target}", "labelSource": "found"}
            rows.append(row)
        else:
            row = by_address[decision["oldExtAddress"]]
            if decision["replacesAutomaticRow"]:
                duplicate = by_address[target]
                rows = [item for item in rows if item is not duplicate]
            if action in ("move", "return"):
                _move(row, target)
        if action in ("insert", "fill") and decision["eui"] is not None:
            row["eui"] = decision["eui"]
        row["lastUpdated"] = updated
    return rows


def _name_rows(rows, names, new_addresses, updated):
    """Name new rows and refresh automatic names. Operator names are never changed."""
    wanted, hints, settled = {}, [], Counter()
    for row in rows:
        address, label = _record_extaddr(row), _label(row)
        source, name = _best_name(names, address)
        rank = _name_rank(row)
        better = (
            rank is not None and name is not None
            and (NAME_SOURCES.index(source) < rank
                 or NAME_SOURCES.index(source) == rank and name not in (label, _SUFFIX.sub("", label)))
        )
        if better:
            wanted[address] = (row, source, name)
            continue
        settled[label.casefold()] += 1
        if (rank is None and name is not None and name != label and source != "generated"
                and _HINTED.match(label)):
            hints.append({"extAddress": address, "deviceLabel": label,
                          "suggestedLabel": name, "labelSource": source})
    requested = Counter(name.casefold() for _, _, name in wanted.values())
    decisions = []
    for address, (row, source, name) in sorted(wanted.items()):
        if requested[name.casefold()] > 1 or settled[name.casefold()]:
            suffix = f" #{address[-4:]}"
            name = name[:DEVICE_LABEL_MAX_LENGTH - len(suffix)].rstrip() + suffix
        previous = _label(row)
        if name == previous and row.get("labelSource") == source:
            continue
        row["deviceLabel"] = name
        if "device_label" in row:
            row["device_label"] = name
        row["labelSource"] = source
        row["lastUpdated"] = updated
        if address not in new_addresses:
            decisions.append({
                "action": "relabel", "reason": "better-name", "newExtAddress": address,
                "oldExtAddress": address, "releasedFrom": None, "replacesAutomaticRow": False,
                "eui": _record_eui(row), "previousLabel": previous, "evidence": [],
            })
    return decisions, hints


def _result(network, mode, *, status="no-change", decisions=(), sources=(),
            commit_state="not-committed", **extra):
    counts = Counter(item["action"] for item in decisions)
    return {
        "schemaVersion": 1, "operation": "maintain", "mode": mode, "status": status,
        "network": network, "commitState": commit_state,
        "counts": {action: counts[action] for action in ACTIONS},
        "sources": sources, "decisions": decisions, **extra,
    }


def _evaluate(path, network, now, max_age):
    """Return the map bytes, its rows, the maintained rows, and the explained result."""
    raw, _ = _read_map(path)
    records = [] if raw is None else strict_json(raw)
    _index(records)
    evidence = collect_evidence(path.parent, network, now, max_age)
    updated = _timestamp(lambda: now)
    names = names_by_source(evidence)
    decisions = _decide(records, evidence.sightings, names)
    rows = _apply(records, decisions, updated)
    inserted = {item["newExtAddress"] for item in decisions if item["action"] == "insert"}
    relabels, hints = _name_rows(rows, names, inserted, updated)
    decisions = [*decisions, *relabels]
    _index(rows)
    by_address = {_record_extaddr(row): row for row in rows}
    for decision in decisions:
        decision["id"] = digest(
            f"{decision['action']}:{decision['newExtAddress']}:{decision['eui']}".encode()
        )[:24]
        if (row := by_address.get(decision["newExtAddress"])) is not None:
            decision["deviceLabel"] = _label(row)
            decision["labelSource"] = row.get("labelSource")
    return raw, records, rows, _result(
        network, "preview", status="evaluated", sources=evidence.sources, decisions=decisions,
        hints=hints, evaluatedAt=now.isoformat(),
    )


def _summary(result):
    return {**{key: value for key, value in result.items() if key != "hints"}, "decisions": []}


def maintain(directory, *, network=None, max_age=DEFAULT_MAX_AGE, apply=False, summary=False,
             clock=None, lock_deadline=None, commit_intent=None):
    """Preview, or apply under the map lock, every change the cached files support."""
    network = resolve_network(directory, network)
    if max_age <= 0:
        raise ValueError("max evidence age must be positive")
    path = Path(directory) / EXTADDR_DEVICE_LABEL_MAP_FILENAME
    clock = clock or (lambda: datetime.now(timezone.utc))
    if not apply:
        *_, result = _evaluate(path, network, clock(), max_age)
        return _summary(result) if summary else result
    remaining = MAP_LOCK_TIMEOUT if lock_deadline is None else lock_deadline - monotonic()
    if remaining <= 0:
        raise MapBusyError("map lock budget expired")
    with _map_lock(path, timeout=remaining):
        if lock_deadline is not None:
            if monotonic() >= lock_deadline:
                raise MapBusyError("map lock budget expired")
            print(LOCK_ACQUIRED, file=sys.stderr, flush=True)
        raw, records, rows, result = _evaluate(path, network, clock(), max_age)
        applied = sum(result["counts"][action] for action in MUTATIONS)
        result.update(mode="automatic-apply", status="no-change", appliedCount=applied)
        if applied:
            serialized = _serialize_preserving_rows(raw or b"[]", records, rows)
            if _read_map(path)[0] != raw:
                raise ValueError("the label map changed during maintenance; run it again")
            if commit_intent is not None:
                save_text_atomic(json.dumps({
                    "base": None if raw is None else digest(raw), "target": digest(serialized.encode("utf-8")),
                }), commit_intent)
            _save_map(rows, path, serialized=serialized)
            result.update(status="applied", commitState="committed")
        return _summary(result) if summary else result


def _print_table(result):
    decisions = result["decisions"]
    shown = [item for item in decisions if item["action"] != "unchanged"]
    applied = result["mode"] == "automatic-apply"
    table = [("ACTION", "ADDRESS", "LABEL", "NAME SOURCE", "REASON")]
    for item in shown:
        old, new = item["oldExtAddress"], item["newExtAddress"]
        label = item.get("deviceLabel") or "-"
        if "previousLabel" in item:
            label = f"{item['previousLabel']} -> {label}"
        table.append((
            item["action"], f"{old} -> {new}" if old not in (None, new) else new, label,
            item.get("labelSource") or "-", item["reason"],
        ))
    if shown:
        widths = [max(len(line[column]) for line in table) for column in range(4)]
        for line in table:
            print("  ".join([*(cell.ljust(width) for cell, width in zip(line, widths)), line[4]]).rstrip())
        print()
    for hint in result["hints"]:
        print(f"Name hint: {hint['extAddress']}  {hint['deviceLabel']} -> "
              f"{hint['suggestedLabel']} ({hint['labelSource']})")
    unused = [source for source in result["sources"]
              if source["status"] not in ("qualified", "no-qualified-observations")]
    for source in unused:
        print(f"Source not used: {source['file']} ({source['status']})")
    if result["hints"] or unused:
        print()
    print(", ".join(f"{count} {action}" for action, count in result["counts"].items() if count) or "No devices seen")
    if applied:
        print("Label map saved." if result["commitState"] == "committed" else "No changes needed.")
    elif any(item["action"] in MUTATIONS for item in decisions):
        print("Preview only. Add --apply to save these changes.")


def run_maintenance(args, directory):
    mode = "automatic-apply" if args.apply else "preview"
    try:
        intent = os.environ.get(COMMIT_INTENT_ENV) if args.apply else None
        raw_deadline = os.environ.get(LOCK_DEADLINE_ENV) if args.apply else None
        lock_deadline = float(raw_deadline) if raw_deadline is not None else None
        if lock_deadline is not None and not math.isfinite(lock_deadline):
            raise ValueError("invalid scheduler lock deadline")
        result = maintain(
            directory, network=args.network,
            max_age=DEFAULT_MAX_AGE if args.max_evidence_age is None else args.max_evidence_age,
            apply=args.apply, summary=args.summary,
            lock_deadline=lock_deadline, commit_intent=Path(intent) if intent else None,
        )
        code = 0
    except (ValueError, OSError, RecursionError) as exc:
        code = 3 if isinstance(exc, MapBusyError) else 5 if isinstance(exc, OwnershipError) else (
            4 if isinstance(exc, OSError) else 2
        )
        print(f"device-label maintenance: {exc}", file=sys.stderr)
        result = _result(args.network, mode, status="error", error=str(exc)[:512])
    if args.json_output:
        print(json.dumps(result, sort_keys=True))
    elif not code:
        _print_table(result)
    return code


def validate_save_request(payload):
    if (not isinstance(payload, dict) or "deviceLabel" not in payload
            or set(payload) - {"deviceLabel", "observedEui", "comment", "confirmation"}):
        raise ValueError("save request must include deviceLabel and may include observedEui, comment and confirmation")
    request = dict(payload)
    request["deviceLabel"] = normalize_valid_device_label(payload["deviceLabel"])
    if "observedEui" in payload:
        request["observedEui"] = valid_eui(payload["observedEui"])
    if "comment" in payload:
        validate_device_label_comment(payload["comment"])
    if "confirmation" in payload:
        confirmation = payload["confirmation"]
        if (not isinstance(confirmation, dict) or set(confirmation) != {"action", "revision"}
                or confirmation["action"] not in _RESOLUTIONS
                or not isinstance(confirmation["revision"], str)
                or len(confirmation["revision"]) != 64
                or any(char not in "0123456789abcdef" for char in confirmation["revision"])):
            raise ValueError("invalid label-save confirmation")
    return request


def _save_result(status, *, committed=False, **fields):
    return {
        **_result(None, "manual", status=status,
                  commit_state="committed" if committed else "not-committed"),
        "operation": "save-label", **fields,
    }


def _save_label_result_text(result):
    encoded = json.dumps(result, sort_keys=True)
    if len(encoded) > SAVE_LABEL_RESULT_LIMIT:
        raise ValueError("label save result exceeds the size limit")
    return encoded


def save_label(directory, target, payload, *, clock=None):
    target = valid_address(target)
    request = validate_save_request(payload)
    confirmation = request.pop("confirmation", None)
    observed = request.get("observedEui")
    path = Path(directory) / EXTADDR_DEVICE_LABEL_MAP_FILENAME
    with _map_lock(path):
        raw, _ = _read_map(path)
        try:
            before = [] if raw is None else strict_json(raw)
            primary, history, owners = _index(before)
        except OwnershipError:
            raise
        except (ValueError, RecursionError) as exc:
            raise OSError("invalid static device-label map") from exc
        current = primary.get(target)
        historical = history.get(target)
        address_owner = current if current is not None else historical
        eui_owner = owners.get(observed)
        stored = _record_eui(before[address_owner]) if address_owner is not None else None
        options = {}
        reason = None
        if address_owner is not None and observed is not None and (
            stored not in (None, observed) or (eui_owner is not None and eui_owner != address_owner)
        ):
            reason = "different-identity-at-selected-address"
            options["label-only"] = address_owner
        elif eui_owner is not None and current != eui_owner:
            reason = "observed-eui-owned-by-another-primary"
            options["return" if historical == eui_owner else "move"] = eui_owner
            options["update-owner"] = eui_owner
        elif historical is not None:
            reason = "historical-address-requires-owner-confirmation"
            options["update-owner"] = historical
        map_revision = None if raw is None else digest(raw)
        proposals = {}
        for action, owner in options.items():
            saved = _record_extaddr(before[owner])
            revision = digest(json.dumps([map_revision, target, action, saved, request],
                                          sort_keys=True).encode())
            proposals[action] = {"action": action, "revision": revision, "ownerExtAddress": saved,
                                 "ownerLabel": _label_result(before[owner])["deviceLabel"]}
        if confirmation is not None:
            action = confirmation["action"]
            if action not in proposals or proposals[action]["revision"] != confirmation["revision"]:
                return _save_result("conflict", reason="stale-confirmation", extAddress=target, proposals=[])
            current = options[action]
            save_eui = None
        elif proposals:
            return _save_result("confirmation-required", reason=reason, extAddress=target,
                                proposals=list(proposals.values()))
        else:
            action = None
            save_eui = observed
        after = [dict(row) for row in before]
        if current is None:
            row = {"extAddress": target}
            after.append(row)
        else:
            row = after[current]
        if action in ("move", "return"):
            _move(row, target)
        if current is None or request["deviceLabel"] != _label_result(row)["deviceLabel"]:
            row["deviceLabel"] = request["deviceLabel"]
            row.pop("labelSource", None)
            if "device_label" in row:
                row["device_label"] = request["deviceLabel"]
        if save_eui is not None and _record_eui(row) is None:
            row["eui"] = save_eui
        if "comment" in request:
            if request["comment"]:
                row["comment"] = request["comment"]
            else:
                row.pop("comment", None)
        kind = "primary" if _record_extaddr(row) == target else "eui" if eui_owner == current else "history"
        if after == before:
            return _save_result("unchanged", extAddress=target, record={**row, **_label_result(row, resolution=kind)})
        _index(after)
        row["lastUpdated"] = _timestamp(clock)
        result = _save_result("inserted" if current is None else "applied", committed=True,
                              extAddress=target, record={**row, **_label_result(row, resolution=kind)})
        _save_label_result_text(result)
        _save_map(after, path, serialized=_serialize_preserving_rows(raw or b"[]", before, after))
        return result


def run_save_label(target, directory):
    try:
        raw = sys.stdin.buffer.read(SAVE_LABEL_LIMIT + 1)
        if len(raw) > SAVE_LABEL_LIMIT:
            raise ValueError("label save request exceeds the size limit")
        result = save_label(directory, target, strict_json(raw))
        code = 5 if result["status"] in ("confirmation-required", "conflict") else 0
    except (ValueError, OSError, RecursionError) as exc:
        code = 3 if isinstance(exc, MapBusyError) else 5 if isinstance(exc, OwnershipError) else (
            4 if isinstance(exc, OSError) else 2
        )
        print(f"device-label save: {exc}", file=sys.stderr)
        result = _save_result("conflict" if code == 5 else "error",
                              reason="invalid-map-ownership" if code == 5 else str(exc),
                              extAddress=target)
    print(_save_label_result_text(result))
    return code
