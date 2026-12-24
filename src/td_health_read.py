"""Read-only access to health checks, the device roster and last-known facts."""

from __future__ import annotations

import ipaddress
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import cmp_to_key
from pathlib import Path
from typing import Any

from extaddr_device_label_map import load_extaddr_device_label_map
from td_device_label_maintenance import read_address_owners, resolve_network
from td_health_checks import CHECK_DATASET_ID, CHECK_SCHEMA_VERSION, NEEDS_UPGRADE
from td_const import EXTADDR_DEVICE_LABEL_MAP_FILENAME
from td_health_manifest import (
    ROSTER_FIELDS, RosterPolicy, load_health_manifest,
)
from td_health_roster import compatible_last_known_policy
from td_health_observation_store import (
    HOBAT_DATABASE_FILENAME, HealthStoreMigrationError,
)
from td_health_observation_model import device_id_from_ext_address
from td_health_result import (
    HealthHistory, HealthResultError, device_health, network_changes, network_health,
)
from td_health_sqlite import SQLiteHealthStore
from td_network_identity import network_id_from_ext_pan_id


MAX_PAGE_SIZE = 100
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

    @contextmanager
    def _history(self, network_id: str) -> Iterator[HealthHistory]:
        version = self.store.store_capabilities()["schemaVersion"]
        if version < CHECK_SCHEMA_VERSION:
            raise HealthUnavailableError(NEEDS_UPGRADE)
        try:
            with closing(self.store._connect()) as connection:
                # One snapshot, so processing cannot change the facts halfway through a result.
                connection.execute("BEGIN")
                yield HealthHistory(
                    connection, network_id,
                    names={f"extaddr:{address}": label for address, label in self._labels().items()},
                    previous=self._previous_devices(),
                )
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise HealthBusyError("Health store is busy") from exc
            raise HealthCorruptStoreError("Stored health facts cannot be read") from exc
        except sqlite3.DatabaseError as exc:
            raise HealthCorruptStoreError("Stored health facts cannot be read") from exc
        except HealthResultError as exc:
            raise HealthEndpointUnavailableError(str(exc)) from exc

    def health_network(self, network_id: str | None = None) -> str:
        """Use the given or configured network, or else the only one that has checks."""
        try:
            return resolve_network(self.data_dir, network_id)
        except ValueError:
            if network_id is not None or self.store.store_capabilities()["schemaVersion"] < CHECK_SCHEMA_VERSION:
                raise
            with closing(self.store._connect()) as connection:
                networks = connection.execute(
                    "SELECT DISTINCT network_id FROM observations WHERE dataset_id=? LIMIT 2",
                    (CHECK_DATASET_ID,),
                ).fetchall()
            if len(networks) != 1:
                raise
            return networks[0][0]

    def health(self, *, network_id: str, check_id: str | None = None,
               now: datetime | None = None) -> dict[str, Any]:
        """Work out the network result for the newest check, or for one stored check."""
        with self._history(network_id) as history:
            return network_health(
                history, check_id=check_id, now=now or datetime.now(timezone.utc),
            )

    def health_changes(self, *, network_id: str, check_id: str | None = None) -> dict[str, Any]:
        """Work out what changed since the night before a check."""
        with self._history(network_id) as history:
            return network_changes(history, check_id=check_id)

    def health_checks(self, *, network_id: str) -> list[dict[str, Any]]:
        """List the stored checks, newest first."""
        with self._history(network_id) as history:
            return [check.document() for check in history.checks]

    def health_device(self, *, network_id: str, device_id: str,
                      check_id: str | None = None) -> dict[str, Any] | None:
        """Return the facts and items one check holds for a device."""
        with self._history(network_id) as history:
            return device_health(history, device_id=device_id, check_id=check_id)

    def _roster_presence(self, network_id: str, check_id: str) -> tuple[str, dict[str, str]]:
        """Return the check that answers for check_id, and each known device's presence in it."""
        with self._history(network_id) as history:
            check = history.find(check_id)
            offline, not_seen = history.absences(check)
            return check.check_id, {
                **dict.fromkeys(offline, "offline"), **dict.fromkeys(not_seen, "missing"),
                **dict.fromkeys(history.present_addresses(check), "observed"),
            }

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
               offset: int = 0, read_time: datetime | None = None, check_id: str | None = None,
               q: str = "", presence: str = "observed",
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
        now = read_time or datetime.now(timezone.utc)
        policy = load_health_manifest().roster_policy
        check_id, states = self._roster_presence(network_id, check_id)
        check, rows = self.store.roster_snapshot(network_id=network_id, check_id=check_id)
        if check is None:
            raise HealthEndpointUnavailableError("Check not found")
        labels, previous = self._labels(), self._previous_devices()
        devices = [self._roster_projection(row, now=now, labels=labels, detailed=False,
                                           policy=policy, previous=previous) for row in rows]
        by_id = {device["deviceId"]: device for device in devices}
        for row in rows:
            by_id[row["deviceId"]]["presenceState"] = states.get(row["deviceId"], "not-assessed")
        owners: dict[str, set[str]] = {}
        for device in devices:
            if device["labelOrigin"] != "fallback":
                owners.setdefault(device["displayLabel"], set()).add(
                    previous.get(device["deviceId"], device["deviceId"]))
        self._mark_duplicate_labels(devices, owners)
        hidden = {row["deviceId"] for row in rows
                  if states.get(row["deviceId"]) != "observed" and row["deviceId"] in previous}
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
                "checkId": check_id, "observedAt": check["observed_at"],
                "total": total, "filteredTotal": len(devices),
                "activeExpectedTotal": active_expected, "limit": limit, "offset": offset,
                "sort": {"column": sort, "direction": direction},
                "devices": devices[offset:offset + limit]}

    def roster_device(self, *, network_id: str, device_id: str,
                      check_id: str | None = None,
                      read_time: datetime | None = None) -> dict[str, Any] | None:
        if (not network_id.startswith("extpan:") or
            network_id_from_ext_pan_id(network_id.removeprefix("extpan:")) != network_id or
            not device_id.startswith("extaddr:") or
            device_id_from_ext_address(device_id.removeprefix("extaddr:")) != device_id):
            raise ValueError("Invalid roster network or device identity")
        row = self.store.roster_device_row(network_id=network_id, device_id=device_id)
        if not row:
            return None
        if check_id is not None:
            check_id, states = self._roster_presence(network_id, check_id)
            row["presenceState"] = states.get(device_id, "not-assessed")
        in_context = check_id is not None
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
        if in_context:
            device.update({"contextCheckId": check_id, "presenceState": row["presenceState"]})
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
                if action == "enroll" and state == "untracked" and not in_context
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
            if action != "enroll" or (in_context and row.get("presenceState") == "observed")
        ]
        device["disabledActionReasons"] = {
            action: code for action, code in disabled.items() if code is not None
        }
        self._disambiguate_roster_labels([device], network_id=network_id, now=now, labels=labels,
                                         previous=previous)
        return device

    def capabilities(self) -> dict[str, Any]:
        capabilities = self.store.store_capabilities()
        current = capabilities["schemaVersion"] >= CHECK_SCHEMA_VERSION
        return {
            "schemaVersion": 1, "readOnly": True,
            **({"rosterMutation": 1, "networkResult": 1} if current else {}),
            **capabilities,
        }
