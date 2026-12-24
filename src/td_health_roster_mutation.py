"""Validated, transactional writes for operator-managed health expectations."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Mapping

from device_label import normalize_valid_device_label
from td_health_manifest import load_health_manifest
from td_health_observation_model import device_id_from_ext_address
from td_health_roster import compatible_last_known_policy

if TYPE_CHECKING:
    from td_health_sqlite import SQLiteHealthStore


_NETWORK_ID = re.compile(r"^extpan:[0-9a-f]{16}$")
ROSTER_STATES = ("expected", "retired", "intentionally-offline", "intermittent")
CONSIDER_RETIRING_AFTER = timedelta(days=30)


class RosterMutationConflictError(RuntimeError):
    """Raised when a roster action conflicts with current state or revision."""


class RosterMutationNotFoundError(LookupError):
    """Raised when an action requires a missing network-scoped resource."""


@dataclass(frozen=True)
class RosterDeviceMutation:
    network_id: str
    device_id: str
    changed: bool
    roster_state: str
    label: str | None
    revision: int
    network_roster_revision: int
    updated_at: str
    expected_since: str | None
    event_id: str | None
    reassessment: tuple[dict, ...] = ()


def _validate_network_id(value: str) -> str:
    if not isinstance(value, str) or not _NETWORK_ID.fullmatch(value):
        raise ValueError("networkId must be a canonical extpan identifier")
    return value


def _validate_device_id(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("extaddr:"):
        raise ValueError("deviceId must be a canonical extaddr identifier")
    canonical = device_id_from_ext_address(value.removeprefix("extaddr:"))
    if canonical != value:
        raise ValueError("deviceId must be a canonical extaddr identifier")
    return canonical


def _normalize_state(value: str | None) -> str | None:
    if value is not None and value not in ROSTER_STATES:
        raise ValueError(f"Unsupported roster state: {value}")
    return value


def _normalize_label(value: str | None, *, supplied: bool) -> str | None:
    if not supplied:
        return None
    if value is None:
        raise ValueError("deviceLabel must be a string")
    return normalize_valid_device_label(value)


def set_cli_roster_device(
    store: SQLiteHealthStore,
    *,
    network_id: str,
    device_id: str,
    label: str | None,
    state: str | None,
    label_supplied: bool,
    reason: str | None = None,
) -> RosterDeviceMutation:
    network_id = _validate_network_id(network_id)
    device_id = _validate_device_id(device_id)
    state = _normalize_state(state)
    label = _normalize_label(label, supplied=label_supplied)
    connection = store._connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            """SELECT label, roster_state, revision, updated_at, expected_since, reason,
                      change_source
               FROM expected_devices WHERE network_id=? AND device_id=?""",
            (network_id, device_id),
        ).fetchone()
        next_state = state or (existing["roster_state"] if existing else "expected")
        next_label = label if label_supplied else existing["label"] if existing else None
        if reason is None and existing is not None and next_state == existing["roster_state"]:
            reason = existing["reason"]
        # Naming the state of an automatic entry makes it an operator choice.
        claimed = existing is not None and state is not None and existing["change_source"] == "sync"
        if existing is not None and not claimed and (next_state, next_label, reason) == (
            existing["roster_state"], existing["label"], existing["reason"],
        ):
            revision_row = connection.execute(
                "SELECT revision FROM network_roster_revisions WHERE network_id=?", (network_id,),
            ).fetchone()
            connection.rollback()
            return RosterDeviceMutation(
                network_id, device_id, False, next_state, next_label,
                existing["revision"], int(revision_row["revision"]) if revision_row else 0,
                existing["updated_at"], existing["expected_since"], None,
            )
        result = _write_change(
            connection, network_id=network_id, device_id=device_id, existing=existing,
            state=next_state, label=next_label, reason=reason,
            now=datetime.now(timezone.utc).isoformat(), origin="cli", actor="cli",
            evidence_basis="manual-cli",
        )
        result = replace(result, reassessment=tuple(store._reassess_network(connection, network_id)))
        connection.commit()
        return result
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def apply_browser_roster_action(
    store: SQLiteHealthStore,
    *,
    network_id: str,
    device_id: str,
    action: str,
    request_id: str,
    expected_revision: int,
    context_assessment_id: str | None,
    device_label: str | None,
    reason: str | None,
) -> tuple[dict, bool]:
    """Apply one idempotent, network-scoped browser action and reassess atomically."""
    network_id = _validate_network_id(network_id)
    device_id = _validate_device_id(device_id)
    digest_payload = {
        "action": action, "contextAssessmentId": context_assessment_id,
        "deviceLabel": device_label, "expectedRevision": expected_revision,
        "deviceId": device_id, "networkId": network_id, "reason": reason,
    }
    request_digest = hashlib.sha256(json.dumps(
        digest_payload, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    connection = store._connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        receipt = connection.execute(
            """SELECT request_digest, response_json FROM roster_mutation_receipts
               WHERE network_id=? AND request_id=?""",
            (network_id, request_id),
        ).fetchone()
        if receipt is not None:
            if receipt["request_digest"] != request_digest:
                raise RosterMutationConflictError("request-id-reused")
            response = json.loads(receipt["response_json"])
            connection.rollback()
            return response, False

        context_observation_id = None
        if context_assessment_id is not None:
            context = connection.execute(
                """SELECT o.observation_id, o.network_id FROM assessments a
                   JOIN observations o USING (observation_id)
                   WHERE a.assessment_id=?""",
                (context_assessment_id,),
            ).fetchone()
            if context is None:
                raise RosterMutationNotFoundError("context-assessment-not-found")
            if context["network_id"] != network_id:
                raise RosterMutationConflictError("context-network-mismatch")
            context_observation_id = context["observation_id"]
        if action == "enroll" and context_observation_id is None:
            raise RosterMutationConflictError("observation-context-required")

        existing = connection.execute(
            """SELECT label, roster_state, revision, updated_at, expected_since, reason
               FROM expected_devices WHERE network_id=? AND device_id=?""",
            (network_id, device_id),
        ).fetchone()
        if action == "enroll" and existing is None:
            candidate = connection.execute(
                """SELECT 1 FROM device_samples
                   WHERE observation_id=? AND device_id=? LIMIT 1""",
                (context_observation_id, device_id),
            ).fetchone()
            if candidate is None:
                raise RosterMutationNotFoundError("device-not-found-in-network-context")
        revision_row = connection.execute(
            "SELECT revision FROM network_roster_revisions WHERE network_id=?",
            (network_id,),
        ).fetchone()
        network_revision = int(revision_row["revision"]) if revision_row else 0
        current_revision = int(existing["revision"]) if existing else 0
        if current_revision != expected_revision:
            raise RosterMutationConflictError("stale-revision")

        targets = {
            "enroll": "expected",
            "mark-offline": "intentionally-offline",
            "clear-offline": "expected",
            "retire": "retired",
            "unretire": "expected",
        }
        if action not in targets:
            raise ValueError("Unsupported roster action")
        target = targets[action]
        already_target = existing is not None and existing["roster_state"] == target
        if action == "enroll":
            if existing and not already_target:
                raise RosterMutationConflictError("already-tracked")
            if existing and device_label is not None and device_label != existing["label"]:
                raise RosterMutationConflictError("enrollment-label-conflict")
        elif existing is None:
            raise RosterMutationNotFoundError("roster-device-not-found")
        elif not already_target and action == "mark-offline" and existing["roster_state"] != "expected":
            raise RosterMutationConflictError("invalid-transition")
        elif not already_target and action == "clear-offline" and existing["roster_state"] != "intentionally-offline":
            raise RosterMutationConflictError("invalid-transition")
        elif not already_target and action == "retire" and existing["roster_state"] not in (
            "expected", "intentionally-offline", "intermittent",
        ):
            raise RosterMutationConflictError("invalid-transition")
        elif not already_target and action == "unretire" and existing["roster_state"] != "retired":
            raise RosterMutationConflictError("invalid-transition")

        changed = existing is None or existing["roster_state"] != target
        now = datetime.now(timezone.utc).isoformat()
        event_id = None
        if changed:
            next_label = (
                device_label or f"found-{device_id.removeprefix('extaddr:')}"
                if action == "enroll" else existing["label"]
            )
            next_epoch = (
                now if target == "expected" and
                (existing is None or existing["roster_state"] != "expected")
                else existing["expected_since"] if existing else None
            )
            device_revision = current_revision + 1
            network_revision += 1
            connection.execute(
                """INSERT INTO network_roster_revisions(network_id, revision, updated_at)
                   VALUES (?, ?, ?) ON CONFLICT(network_id) DO UPDATE SET
                   revision=excluded.revision, updated_at=excluded.updated_at""",
                (network_id, network_revision, now),
            )
            connection.execute(
                """INSERT INTO expected_devices
                   (network_id, device_id, label, roster_state, updated_at, revision,
                    reason, expected_since, change_source)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'browser')
                   ON CONFLICT(network_id, device_id) DO UPDATE SET
                   label=excluded.label, roster_state=excluded.roster_state,
                   updated_at=excluded.updated_at, revision=excluded.revision,
                   reason=excluded.reason, expected_since=excluded.expected_since,
                   change_source=excluded.change_source""",
                (network_id, device_id, next_label, target, now, device_revision,
                 reason, next_epoch),
            )
            event_id = f"roster-event:{uuid.uuid4()}"
            connection.execute(
                """INSERT INTO roster_lifecycle_events
                   (event_id, request_id, network_id, device_id, action, from_state,
                    to_state, previous_label, new_label, previous_expected_since,
                    new_expected_since, reason, occurred_at, origin, actor,
                    context_assessment_id, context_observation_id, evidence_basis,
                    device_revision, network_revision)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'browser',
                           'dashboard', ?, ?, NULL, ?, ?)""",
                (event_id, request_id, network_id, device_id, action,
                 existing["roster_state"] if existing else None, target,
                 existing["label"] if existing else None, next_label,
                 existing["expected_since"] if existing else None, next_epoch,
                 reason, now, context_assessment_id, context_observation_id,
                 device_revision, network_revision),
            )
            reassessed = store._reassess_network(connection, network_id)
            reassessment = {"state": "complete", "assessments": reassessed}
        else:
            next_label = existing["label"]
            device_revision = current_revision
            now = existing["updated_at"]
            reassessment = {"state": "not-needed", "assessments": []}

        response = {
            "schemaVersion": 1, "networkId": network_id, "deviceId": device_id,
            "changed": changed, "eventId": event_id, "rosterState": target,
            "revision": device_revision, "networkRosterRevision": network_revision,
            "updatedAt": now, "reason": reason if changed else existing["reason"],
            "reassessment": reassessment,
        }
        connection.execute(
            """INSERT INTO roster_mutation_receipts
               (network_id, request_id, device_id, request_digest, event_id, result_revision,
                response_json, committed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (network_id, request_id, device_id, request_digest, event_id, device_revision,
             json.dumps(response, sort_keys=True, separators=(",", ":")), now),
        )
        connection.commit()
        return response, changed
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _write_change(
    connection, *, network_id: str, device_id: str, existing: Mapping | None,
    state: str, label: str | None, reason: str | None, now: str,
    origin: str, actor: str, evidence_basis: str | None,
) -> RosterDeviceMutation:
    """Write one changed entry, its revisions and its history event."""
    previous_state = existing["roster_state"] if existing else None
    previous_label = existing["label"] if existing else None
    previous_epoch = existing["expected_since"] if existing else None
    if state != "expected":
        epoch = None
    else:
        epoch = previous_epoch if previous_state == "expected" else now
    if existing is None:
        action = "enroll"
    elif state != previous_state and label == previous_label:
        action = "set-state"
    elif state == previous_state and label != previous_label:
        action = "set-label"
    else:
        action = "update"
    revision_row = connection.execute(
        "SELECT revision FROM network_roster_revisions WHERE network_id=?", (network_id,),
    ).fetchone()
    network_revision = (int(revision_row["revision"]) if revision_row else 0) + 1
    device_revision = (int(existing["revision"]) if existing else 0) + 1
    connection.execute(
        """INSERT INTO network_roster_revisions(network_id, revision, updated_at)
           VALUES (?, ?, ?)
           ON CONFLICT(network_id) DO UPDATE SET
               revision=excluded.revision, updated_at=excluded.updated_at""",
        (network_id, network_revision, now),
    )
    connection.execute(
        """INSERT INTO expected_devices
           (network_id, device_id, label, roster_state, updated_at, revision,
            reason, expected_since, change_source)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(network_id, device_id) DO UPDATE SET
               label=excluded.label, roster_state=excluded.roster_state,
               updated_at=excluded.updated_at, revision=excluded.revision,
               reason=excluded.reason, expected_since=excluded.expected_since,
               change_source=excluded.change_source""",
        (network_id, device_id, label, state, now, device_revision, reason, epoch, origin),
    )
    event_id = f"roster-event:{uuid.uuid4()}"
    connection.execute(
        """INSERT INTO roster_lifecycle_events
           (event_id, network_id, device_id, action, from_state, to_state,
            previous_label, new_label, previous_expected_since,
            new_expected_since, reason, occurred_at, origin, actor, evidence_basis,
            device_revision, network_revision)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (event_id, network_id, device_id, action, previous_state, state,
         previous_label, label, previous_epoch, epoch, reason, now, origin, actor,
         evidence_basis, device_revision, network_revision),
    )
    return RosterDeviceMutation(
        network_id, device_id, True, state, label,
        device_revision, network_revision, now, epoch, event_id,
    )


def _instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _last_seen(connection, network_id: str) -> dict[str, str]:
    """Return when each device was last seen, omitting devices with no reliable time."""
    policy = load_health_manifest().roster_policy
    seen = {
        row["device_id"]: row["observed_at"] for row in connection.execute(
            """SELECT device_id, MAX(observed_at) AS observed_at
               FROM device_samples JOIN observations USING (observation_id)
               WHERE network_id=? GROUP BY device_id""",
            (network_id,),
        )
    }
    for row in connection.execute(
        """SELECT * FROM device_last_known WHERE network_id=? AND field_key='extAddress'
             AND source_observed_at IS NOT NULL""",
        (network_id,),
    ):
        # Rows written under another roster policy are no longer updated.
        if not compatible_last_known_policy(
            policy, row["roster_policy_digest"], "extAddress", row["source_file"], row["source_rank"],
        ):
            continue
        times = [row["source_observed_at"], seen.get(row["device_id"])]
        seen[row["device_id"]] = max(filter(None, times), key=_instant)
    return seen


def sync_roster(
    store: SQLiteHealthStore,
    *,
    network_id: str,
    previous_addresses: Mapping[str, str],
    labels: Mapping[str, str],
    apply: bool,
) -> dict:
    """Follow address changes and enroll new devices without overriding operator choices.

    Both mappings are keyed by bare extended address and come from the label map.
    """
    network_id = _validate_network_id(network_id)
    previous = {
        _validate_device_id(f"extaddr:{old}"): _validate_device_id(f"extaddr:{new}")
        for old, new in previous_addresses.items()
    }
    connection = store._connect()
    try:
        connection.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        now = datetime.now(timezone.utc)
        stored = {
            row["device_id"]: dict(row) for row in connection.execute(
                """SELECT device_id, label, roster_state, revision, updated_at,
                          expected_since, reason, change_source
                   FROM expected_devices WHERE network_id=?""",
                (network_id,),
            )
        }
        roster = {device_id: dict(row) for device_id, row in stored.items()}
        actions: list[dict] = []
        changes: list[dict] = []

        def change(device_id, state, label, reason, basis):
            changes.append(dict(device_id=device_id, state=state, label=label,
                                reason=reason, evidence_basis=basis))
            roster[device_id] = dict(device_id=device_id, label=label, roster_state=state,
                                     change_source="sync", reason=reason)

        def name(device_id):
            entry = roster.get(device_id)
            return labels.get(device_id.removeprefix("extaddr:")) or (entry["label"] if entry else None)

        active = defaultdict(list)
        for old, new in previous.items():
            if old in stored and stored[old]["roster_state"] != "retired":
                active[new].append(stored[old])
        for new, entries in sorted(active.items()):
            source = max(entries, key=lambda row: (_instant(row["updated_at"]), row["device_id"]))
            target = stored.get(new)
            if target is None:
                result = "added"
            elif target["change_source"] != "sync":
                result = "operator-entry-kept"
            else:
                carried = [target[key] == source[key] for key in ("roster_state", "reason")]
                result = "unchanged" if all(carried) else "updated"
            if result in ("added", "updated"):
                change(new, source["roster_state"], target["label"] if target else source["label"],
                       source["reason"], "label-map-history")
            for entry in entries:
                change(entry["device_id"], "retired", entry["label"], f"Moved to {new}",
                       "label-map-history")
            actions.append({
                "action": "move", "deviceId": new, "result": result,
                "previousDeviceIds": sorted(entry["device_id"] for entry in entries),
                "label": name(new), "rosterState": roster[new]["roster_state"],
                "reason": roster[new]["reason"],
            })

        collections = store._complete_otbr_collections(connection, network_id)
        seen_twice = frozenset().union(*(
            newest[0] & newest[1] for newest in collections.values() if len(newest) > 1
        ))
        for device_id in sorted(seen_twice - roster.keys() - previous.keys()):
            try:
                _validate_device_id(device_id)
            except ValueError:
                continue
            change(device_id, "expected", labels.get(device_id.removeprefix("extaddr:")),
                   "Seen in two complete OTBR collections", "complete-otbr-collections")
            actions.append({
                "action": "enroll", "deviceId": device_id, "label": name(device_id),
                "rosterState": "expected", "reason": roster[device_id]["reason"],
            })

        last_seen = _last_seen(connection, network_id)
        newest_seen = frozenset().union(*(newest[0] for newest in collections.values() if newest))
        hints = []
        for device_id, entry in sorted(roster.items()):
            seen = last_seen.get(device_id)
            if entry["roster_state"] == "retired":
                followed = entry["change_source"] == "sync" and device_id in previous
                hint = "retired-but-online" if device_id in newest_seen and not followed else None
            elif entry["roster_state"] == "expected" and seen is not None:
                hint = "consider-retiring" if now - _instant(seen) > CONSIDER_RETIRING_AFTER else None
            else:
                hint = None
            if hint is not None:
                hints.append({"hint": hint, "deviceId": device_id, "label": name(device_id),
                              "lastSeenAt": seen})

        reassessment = []
        if apply and changes:
            for item in changes:
                _write_change(
                    connection, network_id=network_id, existing=stored.get(item["device_id"]),
                    now=now.isoformat(), origin="sync", actor="roster-sync", **item,
                )
            reassessment = store._reassess_network(connection, network_id)
            connection.commit()
        else:
            connection.rollback()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return {
        "networkId": network_id,
        "counts": {
            "moved": sum(item["action"] == "move" for item in actions),
            "enrolled": sum(item["action"] == "enroll" for item in actions),
            "hints": len(hints),
        },
        "actions": actions, "hints": hints, "reassessment": reassessment,
    }
