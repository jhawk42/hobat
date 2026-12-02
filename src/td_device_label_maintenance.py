"""Ownership-aware maintenance of the single-network device label map."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sys
from time import monotonic

from device_label import (
    EXTADDR_FIELD_ALIASES, MAP_LOCK_TIMEOUT, MapBusyError, _label_result, _map_lock, _record_eui,
    _record_extaddr, _save_map, _timestamp, _validate_records,
    normalize_valid_device_label, normalize_valid_eui, normalize_valid_extaddr,
    validate_device_label_comment,
)
from td_const import (
    EXTADDR_DEVICE_LABEL_MAP_FILENAME, OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME, OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_OUTCOME_FILENAME, OTBR_RESTAPI_DIAGNOSTICS_LIST_FILENAME,
)
from td_device_label_sync import _digest, _rest_direct_results, _serialize_preserving_rows, _time
from td_network_identity import network_id_from_ext_pan_id
from util_data import network_scope_path, save_text_atomic


_REVIEW_LIMIT = 4 * 1024 * 1024
_MUTATIONS = {"insert", "fill", "move", "return"}
_ACTIONS = (*sorted(_MUTATIONS), "unchanged", "skipped", "conflict")
_CLI_FILES = (OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME, OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME)
_REST_OUTCOME = OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_OUTCOME_FILENAME
_REST_EXPORTS = (OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME, OTBR_RESTAPI_DIAGNOSTICS_LIST_FILENAME)
_EVIDENCE_FILES = (*_CLI_FILES, _REST_OUTCOME, *_REST_EXPORTS)
_IDENTITY_FIELDS = {*EXTADDR_FIELD_ALIASES, "eui", "eui64"}
LOCK_DEADLINE_ENV = "TD_DEVICE_LABEL_INTERNAL_LOCK_DEADLINE"
COMMIT_INTENT_ENV = "TD_DEVICE_LABEL_INTERNAL_COMMIT_INTENT"
LOCK_ACQUIRED = "device-label-maintenance: map lock acquired"
SAVE_LABEL_LIMIT = 4096
SAVE_LABEL_RESULT_LIMIT = _REVIEW_LIMIT
_RESOLUTIONS = ("move", "return", "update-owner", "label-only")


class OwnershipError(ValueError):
    """The map cannot satisfy the ownership invariants."""


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key}")
        obj[key] = value
    return obj


def _json(raw):
    def reject_constant(value):
        raise ValueError(f"invalid JSON constant {value}")

    return json.loads(raw, object_pairs_hook=_unique_object, parse_constant=reject_constant)


def _identifier(value, normalize):
    normalized = normalize(value)
    if normalized in ("0" * 16, "f" * 16):
        raise ValueError("placeholder identifier")
    return normalized


def _address(value):
    return _identifier(value, normalize_valid_extaddr)


def _eui(value):
    return _identifier(value, normalize_valid_eui)


def _snapshot(path):
    def identity(stat):
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    try:
        before = path.stat()
    except FileNotFoundError:
        return None, None
    try:
        raw = path.read_bytes()
        after = path.stat()
    except FileNotFoundError as exc:
        raise ValueError(f"{path.name} changed while reading") from exc
    if identity(before) != identity(after):
        raise ValueError(f"{path.name} changed while reading")
    return raw, before.st_mtime_ns


def _scope(name, raw, companion, network):
    if companion is None:
        return "operator-assumed"
    scope = _json(companion)
    if not isinstance(scope, dict) or raw is None or scope.get("snapshotSha256") != _digest(raw):
        raise ValueError(f"{name}: invalid network companion or snapshot digest")
    provenance = scope.get("provenance")
    pan = scope.get("extPanId")
    if provenance == "unknown" and pan is None:
        return "operator-assumed"
    if provenance not in ("observed", "operator") or not isinstance(pan, str):
        raise ValueError(f"{name}: invalid network companion")
    if network_id_from_ext_pan_id(pan) != f"extpan:{pan}":
        raise ValueError(f"{name}: noncanonical network companion")
    if f"extpan:{pan}" != network:
        raise ValueError(f"{name}: network companion contradicts selected network")
    return provenance


def _row_identities(row):
    addresses = {_address(row[key]) for key in EXTADDR_FIELD_ALIASES if key in row}
    euis = {_eui(row[key]) for key in ("eui", "eui64") if row.get(key) is not None}
    if len(addresses) != 1 or len(euis) > 1:
        raise ValueError("missing or conflicting record identity")
    return next(iter(addresses)), next(iter(euis), None)


def _merge_identity_conflict(row):
    conflicts = row.get("_merge_conflicts", [])
    return not isinstance(conflicts, list) or any(
        isinstance(entry, dict) and isinstance(entry.get("path"), str)
        and entry["path"] in _IDENTITY_FIELDS for entry in conflicts
    )


def _observe(records, source, mtime, now, max_age, direct=None, *, contradict=False):
    name = source["file"]
    if not isinstance(records, list):
        raise ValueError(f"{name}: expected an array of diagnostic rows")
    fallback = datetime.fromtimestamp(mtime / 1e9, timezone.utc) if mtime is not None else None
    observations = []
    excluded = Counter()
    for index, row in enumerate(records):
        if not isinstance(row, dict):
            excluded["invalid-record"] += 1
            continue
        try:
            address, eui = _row_identities(row)
        except ValueError:
            excluded["invalid-identity"] += 1
            continue
        identity_conflict = _merge_identity_conflict(row)
        if identity_conflict:
            excluded["identity-merge-conflict"] += 1
        has_time = direct is not None or "capturedAtIso" in row
        try:
            time_key = "created" if direct is not None else "capturedAtIso"
            observed = _time(row[time_key]) if has_time else fallback
        except (KeyError, ValueError, OverflowError):
            excluded["invalid-observation-time"] += 1
            continue
        age = (now - observed).total_seconds()
        if not 0 <= age <= max_age:
            excluded["future-observation" if age < 0 else "stale-observation"] += 1
            continue
        if direct is not None and (not isinstance(row.get("id"), str)
                                   or (address, row["id"], observed) not in direct or eui is None):
            excluded["no-direct-result-association"] += 1
            continue
        observation_id = row.get("observationId", row.get("observation_id"))
        if direct is not None:
            observation_id = row["id"]
        observations.append((address, observation_id, {
            "file": name, "row": index, "eui": eui, "scope": source["scope"],
            "observedAt": observed.isoformat(),
            "basis": "observation-timestamp" if has_time else "file-mtime",
            "contradictionOnly": contradict or identity_conflict,
            **({"identityMergeConflict": True} if identity_conflict else {}),
        }))
    qualified = sum(not ref["contradictionOnly"] for _, _, ref in observations)
    source.update(status="qualified" if qualified else "comparable" if observations else "no-qualified-observations",
                  qualified=qualified, excluded=dict(excluded))
    if contradict:
        source["comparable"] = len(observations)
    return observations


def _rest_outcome(raw, source, now):
    try:
        outcome = _json(raw)
        items = outcome["items"]
        started = _time(outcome["startedAt"])
        completed = _time(outcome["completedAt"])
        if not isinstance(items, list) or started > completed:
            raise ValueError("invalid collection interval or items")
        partial = outcome.get("partial")
        source["coverage"] = "partial" if partial is True else "complete" if partial is False else "not-reported"
        if completed > now:
            source["status"] = "future-collection"
            return [], set()
        if outcome.get("clearedDiagnostics") is not True:
            source.update(status="uncleared-diagnostics")
            return [], set()
        return items, _rest_direct_results(outcome, started, completed)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{source['file']}: invalid REST outcome: {exc}") from exc


def _collect(directory, network, now, max_age):
    inputs, sources, observations, duplicates = {}, [], defaultdict(list), defaultdict(list)
    direct = set()
    for name in _EVIDENCE_FILES:
        path = directory / name
        companion = network_scope_path(path)
        raw, mtime = _snapshot(path)
        sidecar, _ = _snapshot(companion)
        scope = _scope(name, raw, sidecar, network)
        inputs[name] = None if raw is None else {"sha256": _digest(raw)}
        inputs[companion.name] = None if sidecar is None else {"sha256": _digest(sidecar)}
        source = {"file": name, "scope": scope, "status": "missing", "qualified": 0}
        sources.append(source)
        if raw is None:
            continue
        if name in _CLI_FILES:
            rows = _observe(_json(raw), source, mtime, now, max_age)
            if any(ref["basis"] == "file-mtime" for _, _, ref in rows):
                inputs[name]["mtimeNs"] = mtime
        elif name == _REST_OUTCOME:
            records, direct = _rest_outcome(raw, source, now)
            if source["status"] != "missing":
                continue
            rows = _observe(records, source, None, now, max_age, direct)
        else:
            rows = _observe(_json(raw), source, None, now, max_age, direct, contradict=True)
        for address, identity, ref in rows:
            observations[address].append(ref)
            if isinstance(identity, str) and identity:
                duplicates[("cli" if name in _CLI_FILES else "rest", identity)].append((address, ref))
    for entries in duplicates.values():
        if len({(address, ref["eui"]) for address, ref in entries}) > 1:
            for _, ref in entries:
                ref["conflictingObservationId"] = True
    return inputs, sources, observations


def _index(records):
    _validate_records(records)
    try:
        _validate_records(records, final=True)
    except ValueError as exc:
        raise OwnershipError(str(exc)) from exc
    addresses, history, euis = {}, {}, {}
    for index, row in enumerate(records):
        primary = _address(_record_extaddr(row))
        if any(_address(row[key]) != primary for key in EXTADDR_FIELD_ALIASES if key in row):
            raise OwnershipError(f"conflicting primary aliases for {primary}")
        addresses[primary] = index
        for value in row.get("previousExtAddresses", []):
            history[_address(value)] = index
        if (eui := _record_eui(row)) is not None:
            euis[_eui(eui)] = index
    return addresses, history, euis


def _decide(records, observations):
    primary, history, owners = _index(records)
    seen = defaultdict(set)
    for address, refs in observations.items():
        for ref in refs:
            if ref["eui"] is not None:
                seen[ref["eui"]].add(address)
    decisions = []
    for address, refs in sorted(observations.items()):
        euis = {ref["eui"] for ref in refs} - {None}
        qualifying = {ref["eui"] for ref in refs if not ref["contradictionOnly"]} - {None}
        eui = next(iter(qualifying)) if len(qualifying) == 1 else None
        owner = owners.get(eui)
        current = primary.get(address)
        historical = history.get(address)
        old = _record_extaddr(records[owner]) if owner is not None else None
        release = None
        if (len(euis) > 1 or any(len(seen[value]) > 1 for value in euis)
                or any(ref.get("conflictingObservationId") or ref.get("identityMergeConflict") for ref in refs)):
            action, reason = "conflict", "inconsistent-address-eui-observations"
        elif eui is None:
            action, reason = ("unchanged", "primary-observed-without-eui") if current is not None else (
                "skipped", "no-qualified-eui; use a manual label-only save if needed")
        elif current is not None:
            if current == owner:
                action, reason = "unchanged", "already-matching"
            elif owner is None and _record_eui(records[current]) is None:
                action, reason = "fill", "unowned-eui-at-existing-primary"
            else:
                action, reason = "conflict", "primary-owned-by-different-identity"
        elif old in observations:
            action, reason = "conflict", "displaced-primary-still-observed"
        elif historical is not None and historical != owner and (
            _record_eui(records[historical]) in (None, eui)
        ):
            action, reason = "conflict", "historical-owner-eui-not-distinct"
        else:
            if owner is None:
                action, reason = "insert", "unowned-observed-identity"
            elif historical == owner:
                action, reason = "return", "observed-at-own-history"
            else:
                action, reason = "move", "observed-at-new-primary"
            if historical is not None and historical != owner:
                release = _record_extaddr(records[historical])
        decisions.append({
            "id": _digest(f"{address}:{eui}".encode())[:24],
            "action": action, "reason": reason, "newExtAddress": address,
            "oldExtAddress": old if old is not None else address if current is not None else None,
            "releasedFrom": release, "eui": eui, "evidence": refs, "applied": False,
        })
    return decisions


def _move(row, target):
    old = _record_extaddr(row)
    history = [value for value in row.get("previousExtAddresses", []) if _address(value) != target]
    row["previousExtAddresses"] = [old, *history]
    for key in ("extAddress", *(alias for alias in EXTADDR_FIELD_ALIASES if alias in row)):
        row[key] = target


def _apply(records, decisions, prefix, now):
    rows = {_record_extaddr(row): dict(row) for row in records}
    updated = _timestamp(lambda: now)
    for decision in decisions:
        if (release := decision["releasedFrom"]) is not None:
            row = rows[release]
            row["previousExtAddresses"] = [
                value for value in row["previousExtAddresses"]
                if _address(value) != decision["newExtAddress"]
            ]
            row["lastUpdated"] = updated
    for decision in decisions:
        action, target = decision["action"], decision["newExtAddress"]
        if action == "insert":
            row = rows[target] = {"extAddress": target, "deviceLabel": f"{prefix}-{target}"}
        else:
            row = rows[decision["oldExtAddress"]]
            if action in ("move", "return"):
                _move(row, target)
        if action in ("insert", "fill"):
            row["eui"] = decision["eui"]
        row["lastUpdated"] = updated
    result = list(rows.values())
    _index(result)
    return result


def _result(network, mode, *, status="no-change", decisions=(), sources=(),
            commit_state="not-committed", **extra):
    counts = Counter(item["action"] for item in decisions)
    return {
        "schemaVersion": 1, "operation": "maintain", "mode": mode, "status": status,
        "network": network, "commitState": commit_state,
        "counts": {action: counts[action] for action in _ACTIONS},
        "sources": sources, "decisions": decisions, **extra,
    }


def _review_data(path, network, now, max_age, prefix):
    raw, _ = _snapshot(path)
    records = [] if raw is None else _json(raw)
    inputs, sources, observations = _collect(path.parent, network, now, max_age)
    decisions = _decide(records, observations)
    return raw, records, _result(
        network, "preview", status="evaluated", sources=sources, decisions=decisions,
        evaluatedAt=now.isoformat(), mapSha256=None if raw is None else _digest(raw),
        options={"maxEvidenceAge": max_age, "fallbackLabelPrefix": prefix}, inputs=inputs,
    )


def _comparable(result):
    return {key: value for key, value in result.items() if key != "evaluatedAt"}


def _with_ages(result):
    now = _time(result["evaluatedAt"])
    return {**result, "decisions": [
        {**decision, "evidence": [
            {**reference, "ageSeconds": (now - _time(reference["observedAt"])).total_seconds()}
            for reference in decision["evidence"]
        ]}
        for decision in result["decisions"]
    ]}


def _encoded_review(result):
    value = json.dumps(result, sort_keys=True)
    if len(value.encode()) > _REVIEW_LIMIT:
        raise ValueError("detailed maintenance report exceeds the review size limit")
    return value


def _guard_report_path(report, path):
    if report is None:
        return
    evidence = tuple(path.parent / name for name in _EVIDENCE_FILES)
    for reserved in (path, path.with_suffix(path.suffix + ".bak"),
                     path.with_suffix(path.suffix + ".lock"), *evidence,
                     *(network_scope_path(source) for source in evidence)):
        if report.resolve() == reserved.resolve() or (
            report.exists() and reserved.exists() and report.samefile(reserved)
        ):
            raise ValueError(f"report path aliases {reserved.name}")


def _summary(result):
    now = _time(result["evaluatedAt"])
    freshness = defaultdict(dict)
    for decision in result["decisions"]:
        for ref in decision["evidence"]:
            age = round((now - _time(ref["observedAt"])).total_seconds(), 3)
            by_basis = freshness[ref["file"]]
            basis = ref["basis"]
            if basis not in by_basis:
                by_basis[basis] = {"count": 0, "minAgeSeconds": age, "maxAgeSeconds": age}
            metric = by_basis[basis]
            metric["count"] += 1
            metric["minAgeSeconds"] = min(metric["minAgeSeconds"], age)
            metric["maxAgeSeconds"] = max(metric["maxAgeSeconds"], age)
    return {
        **{key: value for key, value in result.items() if key not in ("inputs", "options", "decisions", "sources")},
        "decisions": [],
        "sources": [{**source, "freshness": freshness[source["file"]]} for source in result["sources"]],
    }


def maintain(directory, *, network, max_age=604800, prefix="found",
             report=None, reviewed_path=None, select=(), auto_apply=False, summary=False, clock=None,
             lock_deadline=None, commit_intent=None):
    if not network.startswith("extpan:") or network_id_from_ext_pan_id(network[7:]) != network:
        raise ValueError("network must be canonical extpan:<16-hex>")
    if max_age <= 0:
        raise ValueError("max evidence age must be positive")
    if not prefix or prefix.strip() != prefix:
        raise ValueError("fallback label prefix must not be blank or padded")
    normalize_valid_device_label(f"{prefix}-1111111111111111")
    if bool(reviewed_path) != bool(select) or len(select) != len(set(select)):
        raise ValueError("reviewed apply requires unique explicit selections")
    path = Path(directory) / EXTADDR_DEVICE_LABEL_MAP_FILENAME
    _guard_report_path(report, path)
    _guard_report_path(reviewed_path, path)
    clock = clock or (lambda: datetime.now(timezone.utc))
    options = (max_age, prefix)
    if (auto_apply and (reviewed_path or report)) or (summary and (reviewed_path or report)):
        raise ValueError("automatic apply and summary cannot use review artifacts")
    if reviewed_path is None and not auto_apply:
        _, _, result = _review_data(path, network, clock(), *options)
        if summary:
            return _summary(result)
        result = _with_ages(result)
        encoded = _encoded_review(result)
        if report is not None:
            _guard_report_path(report, path)
            save_text_atomic(encoded + "\n", report)
        return result
    if reviewed_path is not None:
        with reviewed_path.open("rb") as stream:
            raw_review = stream.read(_REVIEW_LIMIT + 2)
        if len(raw_review) > _REVIEW_LIMIT and not (
            len(raw_review) == _REVIEW_LIMIT + 1 and raw_review.endswith(b"\n")
        ):
            raise ValueError("saved preview exceeds the review size limit")
        reviewed = _json(raw_review)
        if not isinstance(reviewed, dict):
            raise ValueError("saved preview must be an object")
        reviewed_at = _time(reviewed.get("evaluatedAt"))
    remaining = MAP_LOCK_TIMEOUT if lock_deadline is None else lock_deadline - monotonic()
    if remaining <= 0:
        raise MapBusyError("map lock budget expired")
    lock = _map_lock(path) if lock_deadline is None else _map_lock(path, timeout=remaining)
    with lock:
        if lock_deadline is not None:
            if monotonic() >= lock_deadline:
                raise MapBusyError("map lock budget expired")
            print(LOCK_ACQUIRED, file=sys.stderr, flush=True)
        now = clock()
        raw, records, current = _review_data(path, network, now, *options)
        eligible = {entry["id"]: entry for entry in current["decisions"] if entry["action"] in _MUTATIONS}
        if auto_apply:
            selected = list(eligible.values())
        else:
            if reviewed_at > now:
                raise ValueError("saved preview is dated in the future")
            _, _, at_review = _review_data(path, network, reviewed_at, *options)
            if (_comparable(current) != _comparable(at_review)
                    or _encoded_review(reviewed) != _encoded_review(_with_ages(at_review))):
                raise ValueError("saved preview no longer matches current inputs or decisions")
            if not set(select) <= eligible.keys():
                raise ValueError("selection contains an unknown or ineligible candidate")
            selected = [eligible[key] for key in select]
        selected_ids = {entry["id"] for entry in selected}
        result = _result(
            network, "automatic-apply" if auto_apply else "reviewed-apply",
            decisions=[{**entry, "applied": entry["id"] in selected_ids} for entry in current["decisions"]],
            sources=current["sources"], evaluatedAt=current["evaluatedAt"],
            appliedCount=len(selected),
        )
        if selected:
            result.update(status="applied", commitState="committed")
        if summary:
            result = _summary(result)
        else:
            result = _with_ages(result)
            _encoded_review(result)
        if selected:
            after = _apply(records, selected, prefix, now)
            serialized = _serialize_preserving_rows(raw or b"[]", records, after)
            _, _, rechecked = _review_data(path, network, clock(), *options)
            if _comparable(rechecked) != _comparable(current):
                raise ValueError("inputs or decisions changed during apply")
            if commit_intent is not None:
                save_text_atomic(json.dumps({
                    "base": current["mapSha256"], "target": _digest(serialized.encode("utf-8")),
                }), commit_intent)
            _save_map(after, path, serialized=serialized)
        return result


def run_maintenance(args, directory):
    mode = "automatic-apply" if args.auto_apply else "reviewed-apply" if args.apply_preview else "preview"
    try:
        intent = os.environ.get(COMMIT_INTENT_ENV) if args.auto_apply else None
        raw_deadline = os.environ.get(LOCK_DEADLINE_ENV) if args.auto_apply else None
        lock_deadline = float(raw_deadline) if raw_deadline is not None else None
        if lock_deadline is not None and not math.isfinite(lock_deadline):
            raise ValueError("invalid scheduler lock deadline")
        result = maintain(
            directory, network=args.network,
            max_age=((86400 if args.auto_apply else 604800) if args.max_evidence_age is None
                     else args.max_evidence_age),
            prefix=("found" if args.fallback_device_label_prefix is None
                    else args.fallback_device_label_prefix),
            report=args.report, reviewed_path=args.apply_preview, select=args.select or (),
            auto_apply=args.auto_apply, summary=args.summary,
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
        for action, count in result["counts"].items():
            print(f"{action}: {count}")
        for decision in result["decisions"]:
            print(f"{decision['id']}  {decision['newExtAddress']}  "
                  f"{decision['action']}: {decision['reason']}")
    return code


def validate_save_request(payload):
    if (not isinstance(payload, dict) or "deviceLabel" not in payload
            or set(payload) - {"deviceLabel", "observedEui", "comment", "confirmation"}):
        raise ValueError("save request must include deviceLabel and may include observedEui, comment and confirmation")
    request = dict(payload)
    request["deviceLabel"] = normalize_valid_device_label(payload["deviceLabel"])
    if "observedEui" in payload:
        request["observedEui"] = _eui(payload["observedEui"])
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
    target = _address(target)
    request = validate_save_request(payload)
    confirmation = request.pop("confirmation", None)
    observed = request.get("observedEui")
    path = Path(directory) / EXTADDR_DEVICE_LABEL_MAP_FILENAME
    with _map_lock(path):
        raw, _ = _snapshot(path)
        try:
            before = [] if raw is None else _json(raw)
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
        map_revision = None if raw is None else _digest(raw)
        proposals = {}
        for action, owner in options.items():
            saved = _record_extaddr(before[owner])
            revision = _digest(json.dumps([map_revision, target, action, saved, request],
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
        result = save_label(directory, target, _json(raw))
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
