"""Bounded public read projections for stored health assessments."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from functools import cmp_to_key
from pathlib import Path
from typing import Any, Sequence

from extaddr_device_label_map import load_extaddr_device_label_map
from td_device_label_maintenance import read_address_owners
from td_health_comparison import (
    COMPARISON_VERSION, ComparisonPolicy, ComparisonItem, comparison_id, ordered_reasons,
)
from td_const import EXTADDR_DEVICE_LABEL_MAP_FILENAME
from td_health_manifest import (
    ROSTER_FIELDS, RETIRED_HEALTH_RESULT_DATASET_IDS, RosterPolicy, load_health_manifest,
)
from td_health_roster import compatible_last_known_policy
from td_dataset_catalog import RETIRED_HEALTH_DATASET_IDS
from td_health_observation_store import (
    HOBAT_DATABASE_FILENAME, HealthStoreMigrationError,
)
from td_health_observation_model import device_id_from_ext_address, network_id_from_ext_pan_id
from td_health_sqlite import SQLiteHealthStore
from td_health_rules import HEALTH_RULE_CATALOG, HealthRuleCatalogError


MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 25
DEFAULT_TABLE_PAGE_SIZE = 100
ROSTER_PRESENCE = ("observed", "missing", "offline", "not-assessed")
ROSTER_STATES = ("expected", "intentionally-offline", "intermittent", "retired", "untracked")
ROSTER_TABLE_FIELDS = (
    "extAddress", "rloc16", "eui", "omrIpv6Address", "isBorderRouter",
    "isRouter", "isLeader", "leaderData.partitionId", "threadVersion",
    "threadStackVersion", "vendorName", "vendorModel", "vendorSwVersion",
)
ROSTER_SORTS = (
    "label", "presence", "rosterState", "lastObserved", "quality",
    *ROSTER_TABLE_FIELDS,
)
COMPARISON_SCOPES = ("network", "device", "relationship")
COMPARISON_RESULTS = ("changed", "unchanged", "unknown")
COMPARISON_SORTS = ("subject", "evidence", "result")
CONFIDENCE_ORDER = {"low": 0, "medium": 1, "high": 2}
# Scope-namespaced order bases leave room to insert new rule_ids without renumbering neighbors.
NETWORK_ORDER_BASE = 1000
DEVICE_ORDER_BASE = 2000
RELATIONSHIP_ORDER_BASE = 3000
UNKNOWN_ORDER_BASE = 9000
_SCOPE_ORDER_BASE = {
    "network": NETWORK_ORDER_BASE,
    "observation": NETWORK_ORDER_BASE,
    "device": DEVICE_ORDER_BASE,
    "relationship": RELATIONSHIP_ORDER_BASE,
}

_NORMALIZED_EVIDENCE_KINDS = frozenset(
    {"snapshot", "since-reset", "historical", "expected-state", "active-probe"}
)
_LEGACY_EVIDENCE_KIND_MAP = {
    "current": "snapshot",
    "cumulative": "since-reset",
    "lifetime": "since-reset",
}


def _validate_read_dataset(dataset_id: str) -> None:
    if (dataset_id in RETIRED_HEALTH_RESULT_DATASET_IDS
            and dataset_id not in load_health_manifest().datasets):
        raise HealthEndpointUnavailableError(
            f"Health results retired; purged history is unavailable: {dataset_id}"
        )
    if dataset_id in RETIRED_HEALTH_DATASET_IDS:
        from td_health_manifest_history import load_manifest_history

        if dataset_id in load_manifest_history().declared_dataset_ids:
            return
    load_health_manifest().dataset(dataset_id)


def _uses_catalog_contract(evaluator_version: object) -> bool:
    if not isinstance(evaluator_version, str) or not evaluator_version.startswith("snapshot-v"):
        return False
    try:
        return int(evaluator_version.removeprefix("snapshot-v")) >= 10
    except ValueError:
        return False


def _uses_snapshot_count_contract(evaluator_version: object) -> bool:
    if not isinstance(evaluator_version, str) or not evaluator_version.startswith("snapshot-v"):
        return False
    try:
        return int(evaluator_version.removeprefix("snapshot-v")) >= 11
    except ValueError:
        return False


def _finding_group_presentation(
    rule_id: str, title: str, variant: str | None = None
) -> tuple[int, str]:
    try:
        rule = HEALTH_RULE_CATALOG.rule(rule_id)
        return (rule.order, rule.title_for(variant))
    except HealthRuleCatalogError:
        pass
    base = _SCOPE_ORDER_BASE.get(rule_id.split(".", 1)[0], UNKNOWN_ORDER_BASE)
    return (base + 950, title)


class HealthReadError(RuntimeError):
    pass


class HealthUnavailableError(HealthReadError):
    pass


class HealthBusyError(HealthReadError):
    pass


class HealthCorruptStoreError(HealthReadError):
    pass


class HealthEndpointUnavailableError(HealthReadError):
    pass


def _decode_json(value: object, *, field: str) -> Any:
    if not isinstance(value, str):
        raise HealthCorruptStoreError(f"Invalid stored {field}")
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise HealthCorruptStoreError(f"Invalid stored {field}") from exc


def _validate_stored_timestamp(value: object, *, field: str, required: bool = False) -> None:
    if value is None and not required:
        return
    if not isinstance(value, str):
        raise HealthCorruptStoreError(f"Invalid stored {field}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise HealthCorruptStoreError(f"Invalid stored {field}") from exc
    if parsed.utcoffset() is None:
        raise HealthCorruptStoreError(f"Invalid stored {field}")


class TDHealthReadService:
    def __init__(self, data_dir: Path):
        database_path = data_dir / HOBAT_DATABASE_FILENAME
        if not database_path.is_file():
            raise HealthUnavailableError("Health store is not available")
        self.data_dir = data_dir
        try:
            self.store = SQLiteHealthStore(database_path, read_only=True)
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise HealthBusyError("Health store is busy") from exc
            raise HealthCorruptStoreError("Health store cannot be opened") from exc
        except (sqlite3.DatabaseError, ValueError) as exc:
            raise HealthCorruptStoreError("Health store cannot be opened") from exc
        except HealthStoreMigrationError as exc:
            raise HealthCorruptStoreError("Health store schema is corrupt") from exc

    def _labels(self) -> dict[str, str]:
        path = self.data_dir / EXTADDR_DEVICE_LABEL_MAP_FILENAME
        try:
            labels = load_extaddr_device_label_map(path)
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            return {}
        return {
            str(ext_address).lower(): str(label)
            for ext_address, label in labels.items()
            if isinstance(ext_address, str) and isinstance(label, str)
        }

    def _previous_devices(self) -> dict[str, str]:
        """Map each previous address of a device to its current one, as device IDs."""
        try:
            previous, _ = read_address_owners(self.data_dir)
        except (OSError, ValueError, TypeError, RecursionError):
            return {}
        return {f"extaddr:{old}": f"extaddr:{new}" for old, new in previous.items()}

    @staticmethod
    def _display_name(device_id: str, labels: dict[str, str]) -> str:
        ext_address = device_id.removeprefix("extaddr:").lower()
        return labels.get(ext_address) or f"…{ext_address[-8:]}"

    @staticmethod
    def _canonical_comparison_extaddr(value: object) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 24
            and value.startswith("extaddr:")
            and all(character in "0123456789abcdef" for character in value[8:])
        )

    @staticmethod
    def _comparison_relationship_device_ids(subject_id: object) -> list[str]:
        if not isinstance(subject_id, str) or not subject_id.startswith("link:"):
            return []
        device_ids = re.findall(r"extaddr:[0-9a-f]{16}", subject_id)
        return device_ids if len(device_ids) == 2 else []

    @classmethod
    def _comparison_subject_device_ids(
        cls, subject_rows: list[dict[str, str]],
    ) -> list[str]:
        device_ids = []
        for row in subject_rows:
            if row["scope"] == "device" and cls._canonical_comparison_extaddr(
                row["subject_id"]
            ):
                device_ids.append(row["subject_id"])
            elif row["scope"] == "relationship":
                device_ids.extend(
                    cls._comparison_relationship_device_ids(row["subject_id"])
                )
        return list(dict.fromkeys(device_ids))

    def _resolve_comparison_device_labels(
        self, *, network_id: str, device_ids: list[str],
    ) -> dict[str, str]:
        requested = list(dict.fromkeys(
            device_id for device_id in device_ids
            if self._canonical_comparison_extaddr(device_id)
        ))
        if not requested:
            return {}
        labels, previous = self._labels(), self._previous_devices()
        roster_rows = self.store.roster_device_rows(
            network_id=network_id, device_ids=requested,
        )
        now = datetime.now(timezone.utc)
        policy = load_health_manifest().roster_policy
        devices = []
        for device_id in requested:
            row = roster_rows.get(device_id, {
                "deviceId": device_id, "fields": [], "conflicts": [],
                "expectedLabel": None,
            })
            devices.append(self._roster_projection(
                row, now=now, labels=labels, detailed=False, policy=policy,
            ))
        self._disambiguate_roster_labels(
            devices, network_id=network_id, now=now, labels=labels, previous=previous,
        )
        return {
            device["deviceId"]: device["displayLabel"]
            for device in devices if device["labelOrigin"] != "fallback"
        }

    def _annotate_comparison_items(
        self, items: list[dict[str, Any]], *, network_id: str,
        labels: dict[str, str] | None = None,
    ) -> None:
        device_ids = []
        for item in items:
            if item["scope"] == "relationship":
                device_ids.extend(
                    self._comparison_relationship_device_ids(item["subjectId"])
                )
                continue
            if item["scope"] != "device":
                continue
            subject_id = item["subjectId"]
            if self._canonical_comparison_extaddr(subject_id):
                device_ids.append(subject_id)
            if item["metric"] == "parent":
                for value in (item["beforeValue"], item["afterValue"]):
                    if self._canonical_comparison_extaddr(value):
                        device_ids.append(value)
        resolved_labels = dict(labels or {})
        missing_device_ids = [
            device_id for device_id in dict.fromkeys(device_ids)
            if device_id not in resolved_labels
        ]
        if missing_device_ids:
            resolved_labels.update(self._resolve_comparison_device_labels(
                network_id=network_id, device_ids=missing_device_ids,
            ))
        for item in items:
            if item["scope"] == "relationship":
                endpoints = self._comparison_relationship_device_ids(item["subjectId"])
                endpoint_labels = {
                    device_id: resolved_labels[device_id]
                    for device_id in endpoints if device_id in resolved_labels
                }
                if endpoint_labels:
                    item["subjectDeviceDisplayLabels"] = endpoint_labels
                continue
            if item["scope"] != "device":
                continue
            subject_id = item["subjectId"]
            label = (
                resolved_labels.get(subject_id)
                if self._canonical_comparison_extaddr(subject_id) else None
            )
            if label:
                item["subjectDisplayLabel"] = label
            if item["metric"] != "parent":
                continue
            for side in ("before", "after"):
                value = item[f"{side}Value"]
                label = (
                    resolved_labels.get(value)
                    if self._canonical_comparison_extaddr(value) else None
                )
                if label:
                    item[f"{side}DeviceDisplayLabel"] = label

    @staticmethod
    def _comparison_matching_device_ids(
        q: str, device_ids: list[str], labels: dict[str, str],
    ) -> list[str]:
        needle = q.casefold()
        return [
            device_id for device_id in device_ids
            if needle in device_id.casefold()
            or needle in labels.get(device_id, "").casefold()
        ]

    @classmethod
    def _comparison_item_matches_search(
        cls, item: dict[str, Any], q: str, labels: dict[str, str],
    ) -> bool:
        needle = q.casefold()
        subject_id = item["subjectId"]
        if needle in subject_id.casefold():
            return True
        if item["scope"] == "device":
            return needle in labels.get(subject_id, "").casefold()
        if item["scope"] == "relationship":
            return any(
                needle in labels.get(device_id, "").casefold()
                for device_id in cls._comparison_relationship_device_ids(subject_id)
            )
        return False

    @staticmethod
    def _sort_derived_comparison_items(
        items: list[dict[str, Any]], *, sort: str, direction: str,
    ) -> None:
        def key(item: dict[str, Any]) -> tuple[Any, ...]:
            subject_id = item["subjectId"]
            subject_order = subject_id.casefold()
            ties = (
                item["scope"], subject_id, item["itemKind"],
                item["metric"] or "", item["itemId"],
            )
            if sort == "subject":
                return (subject_order, *ties)
            if sort == "evidence":
                return (
                    item["itemKind"], item["relationshipType"] or "",
                    item["metric"] or "", item["sampleCount"], *ties,
                )
            return (item["change"], *ties)

        items.sort(key=key, reverse=direction == "descending")

    def _roster_projection(self, data: dict, *, now: datetime, labels: dict[str, str],
                           detailed: bool, policy: RosterPolicy,
                           previous: dict[str, str] | None = None) -> dict[str, Any]:
        device_id = data["deviceId"]
        previous = previous or {}
        owner = previous.get(device_id, device_id)
        fields: dict[str, dict] = {}
        for row in data["fields"]:
            field = row["field_key"]
            if field not in ROSTER_FIELDS:
                continue
            time = row["source_observed_at"]
            age = (now - datetime.fromisoformat(time)).total_seconds() if time else None
            if age is not None and age < 0:
                raise HealthCorruptStoreError("Invalid future roster source time")
            compatible = compatible_last_known_policy(
                policy, row["roster_policy_digest"], field, row["source_file"], row["source_rank"],
            )
            expiry = policy.freshness_seconds[field]
            freshness = ("unknown" if age is None or not compatible
                         else "stale" if expiry is not None and age > expiry else "fresh")
            fields[field] = {
                "value": _decode_json(row["value_json"], field="roster value"),
                "valueClass": row["value_class"], "sourceObservedAt": time,
                "ageSeconds": int(age) if age is not None else None,
                "freshness": freshness, "confidence": row["confidence"],
                "sourceFile": row["source_file"] if row["source_file"] != "legacy-unknown" else None,
                "observationId": row["observation_id"], "conflictState": row["conflict_state"],
            }
        for conflict in data["conflicts"]:
            other_id = conflict["other_device_id"]
            if previous.get(other_id, other_id) == owner:
                continue
            field = conflict["field_key"]
            item = fields.get(field)
            if not item or item["freshness"] != "fresh" or item["value"] != _decode_json(conflict["value_json"], field="alias value"):
                continue
            other_age = (now - datetime.fromisoformat(conflict["other_source_observed_at"])).total_seconds()
            own_age = item["ageSeconds"]
            if (other_age < 0 or other_age > policy.alias_collision_window_seconds or
                    (own_age is not None and own_age > policy.alias_collision_window_seconds)):
                continue
            expiry = policy.freshness_seconds[field]
            if expiry is not None and other_age > expiry:
                continue
            item["conflictState"] = "alias-collision"
            item["otherDeviceId"] = other_id
        ext_address = device_id.removeprefix("extaddr:")
        static_label = labels.get(ext_address)
        observed = fields.get("deviceLabel")
        if static_label:
            label, origin = static_label, "static"
        elif data["expectedLabel"]:
            label, origin = data["expectedLabel"], "expected"
        elif observed and observed["freshness"] == "fresh" and observed["conflictState"] == "none":
            label, origin = observed["value"], "observed"
        else:
            suffix = " (stale label)" if observed and observed["freshness"] == "stale" else ""
            label, origin = f"…{ext_address[-8:]}{suffix}", "fallback"
        counts = {state: sum(item["freshness"] == state for item in fields.values())
                  for state in ("fresh", "stale")}
        counts["conflicted"] = sum(item["conflictState"] != "none" for item in fields.values())
        times = [item["sourceObservedAt"] for item in fields.values() if item["sourceObservedAt"]]
        result = {"deviceId": device_id, "displayLabel": label, "labelOrigin": origin,
                  "rosterState": data.get("rosterState", "untracked"),
                  "labelAmbiguity": "stale label" if origin == "fallback" and observed and observed["freshness"] == "stale" else "none",
                  "lastObservedAt": max(times, default=None),
                  "lastEndpointPresenceAt": data["lastEndpointPresenceAt"],
                  "confidence": fields.get("extAddress", {}).get("confidence", "unknown"),
                  "ageSeconds": min((item["ageSeconds"] for item in fields.values()
                                     if item["ageSeconds"] is not None), default=None),
                  "fieldCounts": counts}
        alias = data.get("euiAlias")
        if alias:
            normal = fields.get("eui")
            alias_state = ("different-admitted-eui" if normal and normal["value"] != alias["value"]
                           else "matches-admitted-eui" if normal else "imported")
            result["euiAlias"] = {**alias, "state": alias_state}
            if normal is None:
                fields["eui"] = {
                    "value": alias["value"], "valueClass": "alias", "freshness": "unknown",
                    "sourceObservedAt": None, "ageSeconds": None, "confidence": "unknown",
                    "sourceFile": None, "observationId": None, "conflictState": "none",
                    "provenance": alias["provenance"],
                }
        if detailed:
            result["fields"] = {field: fields.get(field, {"value": None, "freshness": "absent",
                                                  "conflictState": "none"}) for field in ROSTER_FIELDS}
        else:
            result["fields"] = {
                field: fields.get(field, {"value": None, "freshness": "absent",
                                          "conflictState": "none"})
                for field in ROSTER_TABLE_FIELDS
            }
        return result

    def _disambiguate_roster_labels(self, devices: list[dict], *, network_id: str,
                                    now: datetime, labels: dict[str, str],
                                    previous: dict[str, str]) -> None:
        policy = load_health_manifest().roster_policy
        # Addresses of one device share its name without being duplicates.
        users: dict[str, set[str]] = {}

        def add(device: dict) -> None:
            if device["labelOrigin"] != "fallback":
                device_id = device["deviceId"]
                users.setdefault(device["displayLabel"], set()).add(previous.get(device_id, device_id))

        for device in devices:
            add(device)
        shown = {device["deviceId"] for device in devices}
        others = {f"extaddr:{address}" for address, label in labels.items() if label in users}
        others |= self.store.roster_label_device_ids(network_id=network_id, labels=set(users))
        others -= shown
        rows = self.store.roster_device_rows(
            network_id=network_id, device_ids=sorted(others),
        ) if others else {}
        for row in rows.values():
            if row["fields"] or row["rosterState"] != "untracked" or row["lastEndpointPresenceAt"]:
                add(self._roster_projection(row, now=now, labels=labels, detailed=False, policy=policy))
        self._mark_duplicate_labels(devices, users)

    @staticmethod
    def _mark_duplicate_labels(devices: list[dict], users: dict[str, set[str]]) -> None:
        for device in devices:
            label = device["displayLabel"]
            if len(users.get(label, ())) > 1:
                device["displayLabel"] = f"{label} · {device['deviceId'][-8:]} (duplicate label)"
                device["labelAmbiguity"] = "duplicate label"

    def roster(self, *, network_id: str, limit: int = DEFAULT_TABLE_PAGE_SIZE,
               offset: int = 0, read_time: datetime | None = None,
               assessment_id: str | None = None, q: str = "", presence: str = "observed",
               roster_state: str = "all", sort: str = "label",
               direction: str = "ascending") -> dict[str, Any]:
        if (not network_id.startswith("extpan:") or
            network_id_from_ext_pan_id(network_id.removeprefix("extpan:")) != network_id or
            not 1 <= limit <= MAX_PAGE_SIZE or offset < 0):
            raise ValueError("Invalid roster page or network")
        if (presence not in (*ROSTER_PRESENCE, "all") or
            roster_state not in (*ROSTER_STATES, "all") or
            sort not in ROSTER_SORTS or direction not in ("ascending", "descending") or
            not isinstance(q, str) or len(q) > 120):
            raise ValueError("Invalid roster filter or sort")
        self._require_roster_schema()
        now = read_time or datetime.now(timezone.utc)
        policy = load_health_manifest().roster_policy
        if assessment_id is not None:
            assessment, rows, findings = self.store.roster_snapshot(
                network_id=network_id, assessment_id=assessment_id,
            )
            if assessment is None:
                raise ValueError("Assessment not found")
            labels, previous = self._labels(), self._previous_devices()
            devices = [self._roster_projection(row, now=now, labels=labels, detailed=False,
                                               policy=policy, previous=previous) for row in rows]
            by_id = {device["deviceId"]: device for device in devices}
            for row in rows:
                by_id[row["deviceId"]]["presenceState"] = (
                    "observed" if row["observed"] else "not-assessed"
                )
            for finding in findings:
                state = finding["rule_id"].removeprefix("device.")
                for device_id in _decode_json(finding["device_ids_json"], field="presence IDs"):
                    if device_id in by_id and by_id[device_id]["presenceState"] != "observed":
                        by_id[device_id]["presenceState"] = state
            owners: dict[str, set[str]] = {}
            for device in devices:
                if device["labelOrigin"] != "fallback":
                    owners.setdefault(device["displayLabel"], set()).add(
                        previous.get(device["deviceId"], device["deviceId"]))
            self._mark_duplicate_labels(devices, owners)
            hidden = {row["deviceId"] for row in rows
                      if not row["observed"] and row["deviceId"] in previous}
            devices = [device for device in devices if device["deviceId"] not in hidden]
            total = len(devices)
            active_expected = sum(device["rosterState"] == "expected" for device in devices)
            search = q.strip().casefold()
            devices = [device for device in devices if
                       (presence == "all" or device["presenceState"] == presence) and
                       (roster_state == "all" or device["rosterState"] == roster_state) and
                       (not search or search in device["displayLabel"].casefold() or
                        search in device["deviceId"].casefold())]

            def sort_value(device: dict) -> Any:
                if sort == "label":
                    return device["displayLabel"].casefold()
                if sort == "presence":
                    return ROSTER_PRESENCE.index(device["presenceState"])
                if sort == "rosterState":
                    return ROSTER_STATES.index(device["rosterState"])
                if sort == "lastObserved":
                    timestamp = device["lastEndpointPresenceAt"]
                    return datetime.fromisoformat(timestamp) if timestamp else None
                if sort == "quality":
                    counts = device["fieldCounts"]
                    return ((counts["fresh"], counts["stale"], counts["conflicted"])
                            if any(counts.values()) else None)
                value = device["fields"][sort]["value"]
                if value is None:
                    return None
                if sort == "omrIpv6Address":
                    if not isinstance(value, str):
                        raise HealthCorruptStoreError("Invalid stored roster IPv6 address")
                    try:
                        return int(ipaddress.IPv6Address(value))
                    except ipaddress.AddressValueError as exc:
                        raise HealthCorruptStoreError(
                            "Invalid stored roster IPv6 address"
                        ) from exc
                if sort in {"isBorderRouter", "isRouter", "isLeader"}:
                    if type(value) is not bool:
                        raise HealthCorruptStoreError("Invalid stored roster boolean")
                    return value
                if sort == "leaderData.partitionId":
                    if type(value) is not int:
                        raise HealthCorruptStoreError("Invalid stored roster partition ID")
                    return value
                if not isinstance(value, str):
                    raise HealthCorruptStoreError("Invalid stored roster string")
                return value.casefold() if sort in {
                    "threadVersion", "threadStackVersion", "vendorName",
                    "vendorModel", "vendorSwVersion",
                } else value

            def compare(left: dict, right: dict) -> int:
                first, second = sort_value(left), sort_value(right)
                if first is None or second is None:
                    result = (first is None) - (second is None)
                else:
                    result = (first > second) - (first < second)
                    if direction == "descending":
                        result = -result
                return result or ((left["deviceId"] > right["deviceId"]) -
                                  (left["deviceId"] < right["deviceId"]))

            devices.sort(key=cmp_to_key(compare))
            return {"schemaVersion": 2, "networkId": network_id,
                    "assessmentId": assessment_id, "observedAt": assessment["observed_at"],
                    "total": total, "filteredTotal": len(devices),
                    "activeExpectedTotal": active_expected, "limit": limit, "offset": offset,
                    "sort": {"column": sort, "direction": direction},
                    "devices": devices[offset:offset + limit]}
        rows, total = self.store.roster_rows(network_id=network_id, limit=limit, offset=offset)
        labels, previous = self._labels(), self._previous_devices()
        devices = [self._roster_projection(row, now=now, labels=labels, detailed=False,
                                           policy=policy, previous=previous) for row in rows]
        self._disambiguate_roster_labels(devices, network_id=network_id, now=now, labels=labels,
                                         previous=previous)
        return {"schemaVersion": 1, "total": total, "limit": limit, "offset": offset,
            "devices": devices}

    def roster_device(self, *, network_id: str, device_id: str,
                      assessment_id: str | None = None,
                      read_time: datetime | None = None) -> dict[str, Any] | None:
        if (not network_id.startswith("extpan:") or
            network_id_from_ext_pan_id(network_id.removeprefix("extpan:")) != network_id or
            not device_id.startswith("extaddr:") or
            device_id_from_ext_address(device_id.removeprefix("extaddr:")) != device_id):
            raise ValueError("Invalid roster network or device identity")
        self._require_roster_schema()
        row = self.store.roster_device_row(
            network_id=network_id, device_id=device_id, assessment_id=assessment_id,
        )
        if not row:
            return None
        now = read_time or datetime.now(timezone.utc)
        labels, previous = self._labels(), self._previous_devices()
        device = self._roster_projection(row, now=now, labels=labels, detailed=True, previous=previous,
                                         policy=load_health_manifest().roster_policy)
        proposed_label = (
            device["displayLabel"]
            if device["labelOrigin"] in ("expected", "observed", "static")
            else f"found-{device_id.removeprefix('extaddr:')}"
        )
        device.update({
            "currentDeviceId": previous.get(device_id, device_id),
            "previousDeviceIds": sorted(old for old, current in previous.items() if current == device_id),
            "currentDesignation": row["designated"],
            "revision": row["revision"],
            "networkRosterRevision": row["networkRosterRevision"],
            "updatedAt": row["updatedAt"],
            "reason": row["reason"],
            "expectedSince": row["expectedSince"],
            "changeSource": row["changeSource"],
            "proposedEnrollmentLabel": proposed_label,
            "proposedEnrollmentLabelOrigin": device["labelOrigin"],
        })
        if assessment_id is not None:
            device.update({
                "contextAssessmentId": row["contextAssessmentId"],
                "contextObservationId": row["contextObservationId"],
                "presenceState": row["presenceState"],
            })
        actions = ("enroll", "mark-offline", "clear-offline", "retire", "unretire")
        state = row["rosterState"]
        allowed = {
            "untracked": ("enroll",),
            "expected": ("mark-offline", "retire"),
            "intentionally-offline": ("clear-offline", "retire"),
            "intermittent": ("retire",),
            "retired": ("unretire",),
        }.get(state, ())
        disabled = {
            action: (
                "observation-context-required"
                if action == "enroll" and state == "untracked" and assessment_id is None
                else "device-not-present-in-context"
                if action == "enroll" and state == "untracked"
                and row.get("presenceState") != "observed"
                else "invalid-transition" if action not in allowed
                else None
            )
            for action in actions
        }
        device["allowedActions"] = [
            action for action in allowed
            if action != "enroll" or (
                assessment_id is not None and row.get("presenceState") == "observed"
            )
        ]
        device["disabledActionReasons"] = {
            action: code for action, code in disabled.items() if code is not None
        }
        self._disambiguate_roster_labels([device], network_id=network_id, now=now, labels=labels,
                                         previous=previous)
        return device

    def _require_roster_schema(self) -> None:
        with closing(self.store._connect()) as connection, connection:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='device_last_known'"
            ).fetchone() is None:
                raise HealthUnavailableError("Roster requires a processed schema-v4 health store")

    @staticmethod
    def _finding_router_ids(rule_id: str, evidence: dict) -> tuple[str, ...]:
        if rule_id != "network.current-path-redundancy":
            return ()
        return tuple(sorted({
            *evidence.get("bridgeDeviceIds", ()),
            *evidence.get("articulationDeviceIds", ()),
            *evidence.get("solePathRouterIds", ()),
            *evidence.get("alternatePathRouterIds", ()),
        }))

    def _finding_labels(self, rows: list[dict], *, network_id: str,
                        device_ids: Sequence[str] = ()) -> dict[str, str]:
        """Name finding devices exactly as the roster and comparisons do."""
        labels = self._labels()
        try:
            self._require_roster_schema()
        except HealthUnavailableError:
            return labels
        device_ids = list(device_ids)
        for row in rows:
            device_ids.extend(_decode_json(row["device_ids_json"], field="device IDs"))
            evidence = _decode_json(row["evidence_json"], field="evidence")
            if isinstance(evidence, dict):
                device_ids.extend(self._finding_router_ids(row["rule_id"], evidence))
        resolved = self._resolve_comparison_device_labels(
            network_id=network_id, device_ids=device_ids,
        )
        return labels | {
            device_id.removeprefix("extaddr:"): label for device_id, label in resolved.items()
        }

    def _finding(
        self, row: dict, labels: dict[str, str], *, evaluator_version: str
    ) -> dict[str, Any]:
        device_ids = _decode_json(row["device_ids_json"], field="device IDs")
        relationship_ids = _decode_json(
            row["relationship_ids_json"], field="relationship IDs"
        )
        evidence = _decode_json(row["evidence_json"], field="evidence")
        if not isinstance(evidence, dict):
            raise HealthCorruptStoreError("Invalid stored evidence")
        evidence = dict(evidence)
        legacy = not _uses_catalog_contract(evaluator_version)
        try:
            rule = HEALTH_RULE_CATALOG.rule(row["rule_id"])
        except HealthRuleCatalogError:
            rule = None

        variant = evidence.get("presentationVariant")
        if variant is not None and not isinstance(variant, str):
            if not legacy:
                raise HealthCorruptStoreError("Invalid stored presentation variant")
            variant = None
        if rule is not None and variant is None and legacy:
            variant = next(
                (
                    name
                    for name, title in rule.variants.items()
                    if title == row["title"]
                ),
                None,
            )
        if rule is not None:
            try:
                title = rule.title_for(variant)
            except HealthRuleCatalogError as exc:
                if not legacy:
                    raise HealthCorruptStoreError(
                        "Invalid stored presentation variant"
                    ) from exc
                variant = None
                title = rule.title
            why_it_matters = rule.description
            action = rule.action
            verify = rule.verify
            evidence_kind = rule.evidence_kind
            stored_materiality = evidence.get("materiality")
            materiality = (
                rule.materiality
                if _uses_snapshot_count_contract(evaluator_version)
                or stored_materiality not in {
                    "informational", "device", "relationship", "network"
                }
                else stored_materiality
            )
            action_key = rule.action_key
            verification_key = rule.verification_key
        else:
            title = row["title"]
            why_it_matters = row["why_it_matters"]
            action = row["action"]
            verify = row["verify"]
            stored_kind = evidence.get("evidenceKind")
            evidence_kind = _LEGACY_EVIDENCE_KIND_MAP.get(stored_kind, stored_kind)
            if evidence_kind not in _NORMALIZED_EVIDENCE_KINDS:
                evidence_kind = "historical"
            stored_materiality = evidence.get("materiality")
            materiality = (
                stored_materiality
                if stored_materiality in {"informational", "device", "relationship", "network"}
                else "informational"
            )
            action_key = f"health.{row['rule_id']}.action"
            verification_key = f"health.{row['rule_id']}.verify"

        evidence["evidenceKind"] = evidence_kind
        evidence["materiality"] = materiality
        if variant is not None:
            evidence["presentationVariant"] = variant
        router_ids = self._finding_router_ids(row["rule_id"], evidence)
        return {
            "findingId": row["finding_id"],
            "ruleId": row["rule_id"],
            "status": row["status"],
            "scope": row["scope"],
            "rank": row["rank"],
            "title": title,
            "summary": row["summary"],
            "whyItMatters": why_it_matters,
            "evidence": evidence,
            "presentationVariant": variant,
            "evidenceKind": evidence_kind,
            "materiality": materiality,
            "confidence": row["confidence"],
            "action": action,
            "verify": verify,
            "actionKey": action_key,
            "verificationKey": verification_key,
            "sourceFiles": _decode_json(row["source_files_json"], field="source files"),
            "deviceIds": device_ids,
            "relationshipIds": relationship_ids,
            "endpoints": [
                {"deviceId": device_id, "displayName": self._display_name(device_id, labels)}
                for device_id in device_ids
            ],
            "routerEndpoints": [
                {"deviceId": device_id, "displayName": self._display_name(device_id, labels)}
                for device_id in router_ids
            ],
        }

    @staticmethod
    def _group_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
        for finding in findings:
            key = (
                finding["ruleId"],
                finding["status"],
                finding["scope"],
                finding.get("presentationVariant") or "",
            )
            grouped.setdefault(key, []).append(finding)
        result: list[dict[str, Any]] = []
        for key, children in grouped.items():
            device_ids = sorted({item for child in children for item in child["deviceIds"]})
            relationship_ids = sorted(
                {item for child in children for item in child["relationshipIds"]}
            )
            endpoints_by_id = {
                endpoint["deviceId"]: endpoint
                for child in children
                for endpoint in child["endpoints"]
            }
            digest = hashlib.sha256("\0".join(key).encode("utf-8")).hexdigest()[:20]
            variant = key[3] or None
            _, title = _finding_group_presentation(
                key[0], children[0]["title"], variant
            )
            result.append(
                {
                    "groupId": f"finding-group:{digest}",
                    "ruleId": key[0],
                    "status": key[1],
                    "scope": key[2],
                    "presentationVariant": variant,
                    "title": title,
                    "summary": children[0]["summary"],
                    "confidence": min(
                        (child["confidence"] for child in children),
                        key=lambda value: CONFIDENCE_ORDER.get(value, -1),
                    ),
                    "count": len(children),
                    "deviceIds": device_ids,
                    "relationshipIds": relationship_ids,
                    "endpoints": [endpoints_by_id[device_id] for device_id in device_ids],
                    "findings": children,
                }
            )
        return sorted(
            result,
            key=lambda group: (
                _finding_group_presentation(
                    group["ruleId"],
                    group["title"],
                    group.get("presentationVariant"),
                )[0],
                -max(child["rank"] for child in group["findings"]),
                group["groupId"],
            ),
        )

    def assessment(
        self,
        *,
        dataset_id: str | None = None,
        network_id: str | None = None,
        assessment_id: str | None = None,
        grouped: bool = True,
        status: str | None = None,
        scope: str | None = None,
        device_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any] | None:
        if dataset_id is not None:
            _validate_read_dataset(dataset_id)
        row = self.store.assessment_record(
            dataset_id=dataset_id,
            network_id=network_id,
            assessment_id=assessment_id,
        )
        if row is None:
            return None
        _validate_read_dataset(row["dataset_id"])
        records = self.store.finding_records(
            row["assessment_id"],
            status=status,
            scope=scope,
            device_id=device_id,
            limit=limit,
            offset=offset,
        )
        labels = self._finding_labels(records, network_id=row["network_id"])
        findings = [
            self._finding(
                item, labels, evaluator_version=row["evaluator_version"]
            )
            for item in records
        ]
        finding_count = self.store.finding_count(
            row["assessment_id"], status=status, scope=scope, device_id=device_id
        )
        return {
            "schemaVersion": 2,
            "assessmentId": row["assessment_id"],
            "observationId": row["observation_id"],
            "datasourceId": row["datasource_id"],
            "datasetId": row["dataset_id"],
            "networkId": row["network_id"],
            "networkName": row["network_name"],
            "status": row["status"],
            "confidence": row["confidence"],
            "completeness": row["completeness"],
            "observedAt": row["observed_at"],
            "assessedAt": row["assessed_at"],
            "policyVersion": row["policy_version"],
            "policyDigest": row["policy_digest"],
            "evaluatorVersion": row["evaluator_version"],
            "profileId": row["profile_id"],
            "networkRosterRevision": row["network_roster_revision"],
            "historicalRosterRevision": row["historical_roster_revision"],
            "evaluationContextComplete": row["evaluation_context_complete"],
            "verdictContextComplete": row["verdict_context_complete"],
            "unavailableEvaluationDomains": row[
                "unavailable_evaluation_domains"
            ],
            "migration": (
                {
                    "sourceAssessmentId": row[
                        "migration_source_assessment_id"
                    ],
                    "targetEvaluatorVersion": row["evaluator_version"],
                    "committedAt": row["migration_committed_at"],
                }
                if row["migration_source_assessment_id"] is not None
                else None
            ),
            "coverage": _decode_json(row["coverage_json"], field="coverage"),
            "findingCount": finding_count,
            "limit": limit,
            "offset": offset,
            "findingGroups": self._group_findings(findings) if grouped else [],
            "findings": findings if not grouped else [],
        }

    def observations(
        self, *, network_id: str | None, limit: int, offset: int
    ) -> dict[str, Any]:
        return {
            "schemaVersion": 1,
            "items": self.store.observation_records(
                network_id=network_id, limit=limit, offset=offset
            ),
            "limit": limit,
            "offset": offset,
        }

    @staticmethod
    def _comparison_header(row: dict[str, Any]) -> dict[str, Any]:
        _validate_stored_timestamp(
            row["before_observed_at"], field="comparison before timestamp", required=True,
        )
        _validate_stored_timestamp(
            row["after_observed_at"], field="comparison after timestamp", required=True,
        )
        _validate_stored_timestamp(row["created_at"], field="comparison creation timestamp")
        pruned = not row["before_retained"] or not row["after_retained"]
        persisted_reasons = _decode_json(row["reasons_json"], field="comparison reasons")
        if not isinstance(persisted_reasons, list) or any(
            not isinstance(reason, str) for reason in persisted_reasons
        ):
            raise HealthCorruptStoreError("Invalid comparison reasons")
        try:
            reasons = list(ordered_reasons(set(persisted_reasons) | ({"baseline-pruned"} if pruned else set())))
        except ValueError as exc:
            raise HealthCorruptStoreError("Invalid comparison reasons") from exc
        return {
            "schemaVersion": 1, "comparisonId": row["comparison_id"],
            "comparisonVersion": row["comparison_version"],
            "beforeAssessmentId": row["before_assessment_id"],
            "afterAssessmentId": row["after_assessment_id"],
            "beforeEndpointRevisionState": row["before_revision_state"],
            "afterEndpointRevisionState": row["after_revision_state"],
            "beforeEndpointEvaluationContext": row[
                "before_context_metadata"
            ],
            "afterEndpointEvaluationContext": row[
                "after_context_metadata"
            ],
            "beforeObservationId": row["before_observation_id"],
            "afterObservationId": row["after_observation_id"],
            "baselineAssessmentId": row["before_assessment_id"],
            "baselineObservationId": row["before_observation_id"],
            "beforeObservedAt": row["before_observed_at"], "afterObservedAt": row["after_observed_at"],
            "observationCount": 2, "elapsedSeconds": row["elapsed_seconds"],
            "networkId": row["network_id"], "datasourceId": row["datasource_id"],
            "datasetId": row["dataset_id"], "profileId": row["profile_id"],
            "sourceSignature": row["source_signature"],
            "sampleContractVersion": row["sample_contract_version"],
            "evaluatorVersion": row["evaluator_version"],
            "beforeAssessmentDigest": row["before_assessment_digest"],
            "afterAssessmentDigest": row["after_assessment_digest"],
            "endpointPolicyDigest": row["endpoint_policy_digest"],
            "comparisonPolicyDigest": row["comparison_policy_digest"],
            "gapState": row["gap_state"], "resetState": row["reset_state"],
            "resetWitness": _decode_json(row["reset_witness_json"], field="reset witness"),
            "baselineState": "pruned" if pruned else row["baseline_state"],
            "persistedComparable": bool(row["comparable"]),
            "persistedReasons": persisted_reasons,
            "comparable": bool(row["comparable"]) and not pruned,
            "primaryReason": reasons[0] if reasons else None,
            "reasons": reasons, "itemCount": row["item_count"],
            "createdAt": row["created_at"],
        }

    def comparisons(self, *, network_id: str, dataset_id: str, limit: int,
                    offset: int) -> dict[str, Any]:
        if not network_id.startswith("extpan:"):
            raise ValueError("network must be a canonical network ID")
        _validate_read_dataset(dataset_id)
        rows, total = self.store.comparison_rows(
            network_id=network_id, dataset_id=dataset_id, limit=limit, offset=offset,
        )
        return {"schemaVersion": 1, "total": total, "limit": limit, "offset": offset,
                "items": [self._comparison_header(row) for row in rows]}

    def comparison_endpoints(
        self, *, network_id: str, dataset_id: str, side: str, limit: int, offset: int,
        after_assessment_id: str | None = None, selected_assessment_id: str | None = None,
    ) -> dict[str, Any]:
        if not network_id.startswith("extpan:") or len(network_id) != 23 or any(
            character not in "0123456789abcdef" for character in network_id[7:]
        ):
            raise ValueError("network must be a canonical network ID")
        _validate_read_dataset(dataset_id)
        if side not in ("before", "after"):
            raise ValueError("side must be before or after")
        try:
            result = self.store.assessment_endpoint_page(
                network_id=network_id, dataset_id=dataset_id, side=side,
                limit=limit, offset=offset, after_assessment_id=after_assessment_id,
                selected_assessment_id=selected_assessment_id,
            )
        except KeyError as exc:
            raise HealthEndpointUnavailableError(str(exc)) from exc
        policy = ComparisonPolicy()
        return {
            **result,
            "comparisonVersion": COMPARISON_VERSION,
            "comparisonPolicyDigest": policy.digest,
        }

    @staticmethod
    def _derived_item_row(item: ComparisonItem) -> dict[str, Any]:
        reset = item.reset_evidence
        before_present = item.before_value is not None and (
            item.kind not in {"presence-transition", "relationship-change"}
            or item.before_value is True
        )
        after_present = item.after_value is not None and (
            item.kind not in {"presence-transition", "relationship-change"}
            or item.after_value is True
        )
        return {
            "item_id": item.item_id,
            "scope": item.scope,
            "subject_id": item.subject_id,
            "item_kind": item.kind,
            "metric": item.metric,
            "relationship_type": item.relationship_type,
            "unit": item.unit,
            "denominator_kind": item.denominator_kind,
            "before_value": item.before_value,
            "after_value": item.after_value,
            "delta": item.delta,
            "direction": item.direction,
            "change": item.change,
            "transition_state": item.transition,
            "sample_count": item.sample_count,
            "comparable": int(item.compatibility.comparable),
            "reasons_json": json.dumps(item.compatibility.reasons),
            "source_files_json": json.dumps(item.source_files),
            "before_source_time": item.before_source_time,
            "after_source_time": item.after_source_time,
            "reset_state": reset.state if reset else "not-applicable",
            "reset_witness_json": json.dumps({
                "witness": reset.witness,
                "before": reset.before_value,
                "after": reset.after_value,
            } if reset else {}),
            "before_device_id": item.subject_id if item.scope == "device" and before_present else None,
            "after_device_id": item.subject_id if item.scope == "device" and after_present else None,
            "before_relationship_id": item.subject_id if item.scope == "relationship" and before_present else None,
            "after_relationship_id": item.subject_id if item.scope == "relationship" and after_present else None,
        }

    @staticmethod
    def _comparison_relationship_type(item: dict[str, Any]) -> str | None:
        relationship_type = item.get("relationship_type")
        if relationship_type is not None and (
            not isinstance(relationship_type, str) or not relationship_type
        ):
            raise HealthCorruptStoreError(
                "Invalid stored comparison relationship type"
            )
        return (
            relationship_type
            if item.get("item_kind") == "relationship-change"
            else None
        )

    def _comparison_detail_projection(
        self, *, origin: str, row: dict[str, Any], item_rows: list[dict[str, Any]],
        limit: int, offset: int, scope: str, result: str, q: str,
        sort: str, direction: str, subject_labels: dict[str, str] | None = None,
        matching_device_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        header = self._comparison_header(row)
        pruned = header["baselineState"] == "pruned"
        derived = origin == "derived"
        projected_items = []
        filtered_count = 0 if derived else row["filtered_item_count"]
        for item in item_rows:
            item = self._derived_item_row(item) if isinstance(item, ComparisonItem) else item
            relationship_type = self._comparison_relationship_type(item)
            _validate_stored_timestamp(
                item["before_source_time"], field="comparison Before source timestamp",
            )
            _validate_stored_timestamp(
                item["after_source_time"], field="comparison After source timestamp",
            )
            if scope != "all" and item["scope"] != scope:
                continue
            persisted_reasons = _decode_json(item["reasons_json"], field="item reasons")
            if not isinstance(persisted_reasons, list) or any(
                not isinstance(reason, str) for reason in persisted_reasons
            ):
                raise HealthCorruptStoreError("Invalid item reasons")
            try:
                reasons = list(ordered_reasons(set(persisted_reasons) | (
                    {"baseline-pruned"} if pruned else set()
                )))
            except ValueError as exc:
                raise HealthCorruptStoreError("Invalid item reasons") from exc
            comparable = bool(item["comparable"]) and not pruned
            effective_change = item["change"] if comparable else "unknown"
            if result != "all" and effective_change != result:
                continue
            if derived:
                filtered_count += 1
            projected_items.append({
                    "itemId": item["item_id"], "scope": item["scope"],
                    "subjectId": item["subject_id"], "itemKind": item["item_kind"],
                    "metric": item["metric"], "unit": item["unit"],
                    "relationshipType": relationship_type,
                    "denominatorKind": item["denominator_kind"],
                    "beforeValue": _decode_json(item["before_json"], field="before value")
                    if "before_json" in item else item["before_value"],
                    "afterValue": _decode_json(item["after_json"], field="after value")
                    if "after_json" in item else item["after_value"],
                    "delta": None if pruned else (
                        _decode_json(item["delta_json"], field="delta")
                        if "delta_json" in item else item["delta"]
                    ),
                    "direction": None if pruned else item["direction"],
                    "change": effective_change,
                    "transition": None if pruned else (
                        item["transition_state"] if "transition_state" in item
                        else item["transition"]
                    ),
                    "sampleCount": item["sample_count"],
                    "sourceFiles": _decode_json(item["source_files_json"], field="source files")
                    if "source_files_json" in item else item["source_files"],
                    "beforeSourceObservedAt": item["before_source_time"],
                    "afterSourceObservedAt": item["after_source_time"],
                    "resetState": item["reset_state"],
                    "resetWitness": _decode_json(item["reset_witness_json"], field="item reset witness")
                    if "reset_witness_json" in item else item["reset_witness"],
                    "beforeDeviceId": item["before_device_id"],
                    "afterDeviceId": item["after_device_id"],
                    "beforeRelationshipId": item["before_relationship_id"],
                    "afterRelationshipId": item["after_relationship_id"],
                    "persistedComparable": bool(item["comparable"]),
                    "persistedReasons": persisted_reasons,
                    "comparable": comparable,
                    "primaryReason": reasons[0] if reasons else None,
                    "reasons": reasons,
                })
        if origin == "derived":
            row["created_at"] = None
        labels = dict(subject_labels or {})
        if derived:
            candidate_ids = self._comparison_subject_device_ids([
                {"scope": item["scope"], "subject_id": item["subjectId"]}
                for item in projected_items
            ])
            labels.update(self._resolve_comparison_device_labels(
                network_id=header["networkId"], device_ids=candidate_ids,
            ))
            if q:
                projected_items = [
                    item for item in projected_items
                    if self._comparison_item_matches_search(item, q, labels)
                ]
                filtered_count = len(projected_items)
            self._sort_derived_comparison_items(
                projected_items, sort=sort, direction=direction,
            )
            projected_items = projected_items[offset:offset + limit]
        else:
            filtered_count = row["filtered_item_count"]
        self._annotate_comparison_items(
            projected_items, network_id=header["networkId"], labels=labels,
        )
        return {
            **header, "filteredItemCount": filtered_count,
            "limit": limit, "offset": offset, "items": projected_items,
            "origin": origin, "search": q, "sort": sort, "direction": direction,
        }

    def comparison_pair(
        self, *, network_id: str, dataset_id: str, before_assessment_id: str,
        after_assessment_id: str, limit: int, offset: int,
        scope: str = "all", result: str = "all",
        q: str = "", sort: str = "subject", direction: str = "ascending",
    ) -> dict[str, Any] | None:
        if not network_id.startswith("extpan:") or len(network_id) != 23 or any(
            character not in "0123456789abcdef" for character in network_id[7:]
        ):
            raise ValueError("network must be a canonical network ID")
        _validate_read_dataset(dataset_id)
        if not before_assessment_id or not after_assessment_id:
            raise ValueError("before and after assessment IDs are required")
        if scope not in ("all", *COMPARISON_SCOPES):
            raise ValueError("scope must be all, network, device, or relationship")
        if result not in ("all", *COMPARISON_RESULTS):
            raise ValueError("result must be all, changed, unchanged, or unknown")
        if not isinstance(q, str) or len(q) > 120:
            raise ValueError("comparison search must be at most 120 characters")
        q = q.strip()
        if sort not in COMPARISON_SORTS:
            raise ValueError("Invalid comparison sort")
        if direction not in ("ascending", "descending"):
            raise ValueError("Invalid comparison sort direction")
        deterministic_id = comparison_id(
            before_assessment_id, after_assessment_id, ComparisonPolicy(),
        )
        subject_rows = self.store.comparison_subject_rows(deterministic_id)
        device_ids = self._comparison_subject_device_ids(subject_rows)
        labels = self._resolve_comparison_device_labels(
            network_id=network_id, device_ids=device_ids,
        ) if device_ids else {}
        matching_device_ids = self._comparison_matching_device_ids(
            q, device_ids, labels,
        ) if q else []
        record = self.store.compare_endpoint_pair(
            network_id=network_id, dataset_id=dataset_id,
            before_assessment_id=before_assessment_id,
            after_assessment_id=after_assessment_id, limit=limit, offset=offset,
            scope=scope, result=result, q=q,
            matching_device_ids=matching_device_ids,
            sort=sort, direction=direction,
        )
        if record is None:
            return None
        origin, row, item_rows = record
        if origin == "derived":
            item_rows = row.pop("derived_items")
        return self._comparison_detail_projection(
            origin=origin, row=row, item_rows=item_rows, limit=limit, offset=offset,
            scope=scope, result=result, q=q, sort=sort, direction=direction,
            subject_labels=labels, matching_device_ids=matching_device_ids,
        )

    def comparison(
        self, *, comparison_id: str, limit: int, offset: int,
        scope: str = "all", result: str = "all",
        q: str = "", sort: str = "subject", direction: str = "ascending",
    ) -> dict[str, Any] | None:
        if scope not in ("all", *COMPARISON_SCOPES):
            raise ValueError("scope must be all, network, device, or relationship")
        if result not in ("all", *COMPARISON_RESULTS):
            raise ValueError("result must be all, changed, unchanged, or unknown")
        if not isinstance(q, str) or len(q) > 120:
            raise ValueError("comparison search must be at most 120 characters")
        q = q.strip()
        if sort not in COMPARISON_SORTS:
            raise ValueError("Invalid comparison sort")
        if direction not in ("ascending", "descending"):
            raise ValueError("Invalid comparison sort direction")
        subject_rows = self.store.comparison_subject_rows(comparison_id)
        device_ids = self._comparison_subject_device_ids(subject_rows)
        network_id = subject_rows[0]["network_id"] if subject_rows else ""
        labels = self._resolve_comparison_device_labels(
            network_id=network_id, device_ids=device_ids,
        ) if device_ids else {}
        matching_device_ids = self._comparison_matching_device_ids(
            q, device_ids, labels,
        ) if q else []
        record = self.store.comparison_row(
            comparison_id, limit=limit, offset=offset, scope=scope, result=result,
            q=q, matching_device_ids=matching_device_ids,
            sort=sort, direction=direction,
        )
        if record is None:
            return None
        row, item_rows = record
        _validate_read_dataset(row["dataset_id"])
        return self._comparison_detail_projection(
            origin="stored", row=row, item_rows=item_rows, limit=limit,
            offset=offset, scope=scope, result=result, q=q, sort=sort,
            direction=direction, subject_labels=labels,
            matching_device_ids=matching_device_ids,
        )

    def device(self, *, assessment_id: str, device_id: str) -> dict | None:
        row = self.store.device_record(
            assessment_id=assessment_id, device_id=device_id
        )
        if row is None:
            return None
        assessment = self.assessment(assessment_id=assessment_id, grouped=False)
        labels = self._finding_labels(
            [], network_id=assessment["networkId"], device_ids=[device_id],
        ) if assessment is not None else self._labels()
        result = {
            "deviceId": row["device_id"],
            "role": row["role"],
            "isBorderRouter": bool(row["is_border_router"]),
            "sourceFiles": _decode_json(
            row.pop("source_files_json"), field="source files"
            ),
            "displayName": self._display_name(device_id, labels),
        }
        result["findings"] = [
            finding
            for finding in (assessment or {}).get("findings", [])
            if device_id in finding["deviceIds"]
        ]
        return result

    def capabilities(self) -> dict[str, Any]:
        capabilities = self.store.store_capabilities()
        policy = ComparisonPolicy()
        return {
            "schemaVersion": 1,
            "readOnly": True,
            "history": True,
            **({"comparisonReadModel": 1} if capabilities["schemaVersion"] >= 4 else {}),
            **({
                "comparisonEndpointSelection": 1,
                "comparisonVersion": COMPARISON_VERSION,
                "comparisonPolicyDigest": policy.digest,
            } if capabilities["schemaVersion"] >= 4 else {}),
            **({"rosterMutation": 1} if capabilities["schemaVersion"] >= 6 else {}),
            "datasets": sorted(load_health_manifest().datasets),
            **capabilities,
        }