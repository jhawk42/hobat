"""SQLite storage of health checks, the device roster and last-known device facts."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path

from td_health_checks import CheckFacts, insert_check_facts
from td_health_manifest import load_health_manifest
from td_health_observation_model import Observation
from td_health_observation_store import MAX_OBSERVATIONS, PurgeResult
from td_health_result import HealthHistory
from td_health_roster import RosterFact, compatible_last_known_policy
from td_health_schema import initialize_health_store, validate_health_schema_connection

# Always kept by an age purge, so that Offline and "since last night" keep working.
KEPT_CHECKS = 2
_PURGE_TABLES = (
    "observations", "observation_sources", "device_samples", "relationship_samples",
    "metric_samples", "check_sources", "check_devices", "devices", "relationships",
    "device_last_known", "device_identity_conflicts", "roster_eui_aliases", "expected_devices",
    "network_roster_revisions", "roster_lifecycle_events", "roster_mutation_receipts",
)


class SQLiteHealthStore:
    def __init__(
        self,
        path: Path,
        max_observations: int = MAX_OBSERVATIONS,
        *,
        read_only: bool = False,
    ):
        self.path = path
        self.max_observations = max_observations
        self.read_only = read_only
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            initialize_health_store(self.path)
        elif self.path.is_file():
            with closing(self._connect()) as connection:
                validate_health_schema_connection(connection)

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            connection = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro", timeout=5.0, uri=True
            )
        else:
            connection = sqlite3.connect(self.path, timeout=5.0)
        with ExitStack() as cleanup:
            cleanup.callback(connection.close)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            if self.read_only:
                connection.execute("PRAGMA query_only=ON")
            else:
                connection.execute("PRAGMA journal_mode=WAL")
            cleanup.pop_all()
        return connection

    def save_check(
        self, observation: Observation, check_facts: CheckFacts, *,
        roster_facts: tuple[RosterFact, ...] = (),
    ) -> bool:
        """Store one check. Return False when the same evidence is already stored."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            created = self._insert_observation(connection, observation)
            if created:
                insert_check_facts(connection, observation.observation_id, check_facts)
                # Sources can disagree with each other, so each complete one also counts alone.
                for source in check_facts.complete_sources:
                    self._update_last_known(connection, observation, [
                        fact for fact in roster_facts if fact.source_file.startswith(f"td-{source}-")
                    ])
                if check_facts.otbr_complete:
                    self._update_last_known(connection, observation, roster_facts)
                if check_facts.complete_sources:
                    self._refresh_alias_conflicts(connection, observation.network_id)
                self._prune_observations(connection)
            connection.commit()
            return created
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _update_last_known(
        connection: sqlite3.Connection, observation: Observation, facts: Iterable[RosterFact],
    ) -> None:
        policy = load_health_manifest().roster_policy
        source_times = {source.filename: source.source_observed_at
                        for source in observation.sources if source.kind == "final" and source.state == "valid"}
        grouped: dict[tuple[str, str, str], set[str]] = {}
        observed_devices = {device.device_id for device in observation.devices}
        for fact in facts:
            if fact.device_id not in observed_devices:
                continue
            if policy.sources.get(fact.field_key, {}).get(fact.source_file) != fact.source_rank:
                continue
            grouped.setdefault((fact.device_id, fact.field_key, fact.source_file), set()).add(fact.value_json)
        candidates: dict[tuple[str, str], list[tuple[RosterFact, str, str]]] = {}
        disagreements: set[tuple[str, str]] = set()
        by_key = {(fact.device_id, fact.field_key, fact.source_file): fact for fact in facts}
        for (device_id, field, filename), values in sorted(grouped.items()):
            fact = by_key[device_id, field, filename]
            value_json = next(iter(values))
            source_time = source_times.get(filename)
            if len(values) > 1:
                disagreements.add((device_id, field))
            elif source_time:
                candidates.setdefault((device_id, field), []).append((fact, value_json, source_time))
        for key, options in candidates.items():
            if len({item[1] for item in options}) > 1:
                disagreements.add(key)
        for (device_id, field), options in sorted(candidates.items()):
            if (device_id, field) in disagreements:
                continue
            highest = max(item[0].source_rank for item in options)
            top = [item for item in options if item[0].source_rank == highest]
            fact, value_json, source_time = max(top, key=lambda item: (item[2], item[0].source_file))
            current = connection.execute(
                """SELECT * FROM device_last_known WHERE network_id=? AND device_id=? AND field_key=?""",
                (observation.network_id, device_id, field),
            ).fetchone()
            if current:
                old_digest = current["roster_policy_digest"]
                if (old_digest is not None and not compatible_last_known_policy(
                    policy, old_digest, field, current["source_file"], current["source_rank"],
                )) or (current["source_rank"] or 0) > highest:
                    continue
                if current["source_observed_at"]:
                    newer = datetime.fromisoformat(source_time) > datetime.fromisoformat(current["source_observed_at"])
                    if not newer and (fact.source_file == current["source_file"] or
                                      datetime.fromisoformat(source_time) < datetime.fromisoformat(current["source_observed_at"])):
                        continue
                    if not newer and (observation.observation_id, fact.source_file) <= (current["observation_id"], current["source_file"]):
                        continue
            connection.execute(
                """INSERT INTO device_last_known
                   (network_id, device_id, field_key, value_json, value_class, source_file,
                    observation_id, source_observed_at, roster_policy_digest, source_rank,
                    confidence, conflict_state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'none')
                   ON CONFLICT(network_id, device_id, field_key) DO UPDATE SET
                   value_json=excluded.value_json, value_class=excluded.value_class,
                   source_file=excluded.source_file, observation_id=excluded.observation_id,
                   source_observed_at=excluded.source_observed_at,
                   roster_policy_digest=excluded.roster_policy_digest,
                   source_rank=excluded.source_rank, confidence=excluded.confidence,
                   conflict_state=excluded.conflict_state""",
                (observation.network_id, device_id, field, value_json, fact.value_class,
                 fact.source_file, observation.observation_id, source_time, policy.digest,
                 fact.source_rank, fact.confidence),
            )

    @staticmethod
    def _refresh_alias_conflicts(connection: sqlite3.Connection, network_id: str) -> None:
        policy = load_health_manifest().roster_policy
        connection.execute("DELETE FROM device_identity_conflicts WHERE network_id=?", (network_id,))
        rows = [row for row in connection.execute(
            """SELECT * FROM device_last_known WHERE network_id=?
               AND field_key IN ('eui', 'rloc16', 'routerId')
               AND source_observed_at IS NOT NULL
               ORDER BY field_key, value_json, device_id""",
            (network_id,),
        ) if compatible_last_known_policy(
            policy, row["roster_policy_digest"], row["field_key"], row["source_file"], row["source_rank"],
        )]
        now = datetime.now(timezone.utc)
        for index, first in enumerate(rows):
            age = (now - datetime.fromisoformat(first["source_observed_at"])).total_seconds()
            expiry = policy.freshness_seconds[first["field_key"]]
            if age < 0 or (expiry is not None and age > expiry) or age > policy.alias_collision_window_seconds:
                continue
            for second in rows[index + 1:]:
                if (first["field_key"], first["value_json"]) != (second["field_key"], second["value_json"]):
                    continue
                if first["device_id"] == second["device_id"]:
                    continue
                second_age = (now - datetime.fromisoformat(second["source_observed_at"])).total_seconds()
                if second_age < 0 or (expiry is not None and second_age > expiry):
                    continue
                if abs((datetime.fromisoformat(first["source_observed_at"]) -
                        datetime.fromisoformat(second["source_observed_at"])).total_seconds()) > policy.alias_collision_window_seconds:
                    continue
                for row, other in ((first, second), (second, first)):
                    connection.execute(
                        """INSERT OR IGNORE INTO device_identity_conflicts
                           (network_id, device_id, field_key, value_json, other_device_id,
                            observation_id, source_observed_at, roster_policy_digest, confidence)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (network_id, row["device_id"], row["field_key"], row["value_json"],
                         other["device_id"], row["observation_id"], row["source_observed_at"],
                         row["roster_policy_digest"], row["confidence"]),
                    )

    def roster_snapshot(
        self, *, network_id: str, check_id: str,
    ) -> tuple[dict | None, list[dict]]:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            check = connection.execute(
                """SELECT observation_id, observed_at FROM observations
                   WHERE observation_id=? AND network_id=?""", (check_id, network_id),
            ).fetchone()
            if check is None:
                return None, []
            candidates = {row["device_id"]: {
                "deviceId": row["device_id"], "fields": [], "conflicts": [],
                "expectedLabel": None, "rosterState": "untracked",
                "lastEndpointPresenceAt": None, "observed": False,
            } for row in connection.execute(
                """SELECT device_id FROM device_last_known WHERE network_id=?
                   UNION SELECT device_id FROM expected_devices WHERE network_id=?
                   UNION SELECT device_id FROM device_samples WHERE observation_id=?""",
                (network_id, network_id, check_id),
            )}
            for row in connection.execute(
                "SELECT device_id, label, roster_state FROM expected_devices WHERE network_id=?", (network_id,),
            ):
                candidates[row["device_id"]]["expectedLabel"] = row["label"]
                candidates[row["device_id"]]["rosterState"] = row["roster_state"]
            for row in connection.execute(
                "SELECT * FROM device_last_known WHERE network_id=? ORDER BY device_id, field_key", (network_id,),
            ):
                candidates[row["device_id"]]["fields"].append(dict(row))
            for row in connection.execute(
                """SELECT c.device_id, c.field_key, c.value_json, c.other_device_id,
                          c.source_observed_at, other.source_observed_at AS other_source_observed_at
                   FROM device_identity_conflicts c JOIN device_last_known other
                   ON other.network_id=c.network_id AND other.device_id=c.other_device_id
                   AND other.field_key=c.field_key AND other.value_json=c.value_json
                   WHERE c.network_id=?""", (network_id,),
            ):
                if row["device_id"] in candidates:
                    candidates[row["device_id"]]["conflicts"].append(dict(row))
            for row in connection.execute(
                """SELECT ds.device_id, MAX(o.observed_at) AS last_seen,
                          MAX(CASE WHEN ds.observation_id=? THEN 1 ELSE 0 END) AS observed
                   FROM device_samples ds JOIN observations o USING (observation_id)
                   WHERE o.network_id=? GROUP BY ds.device_id""",
                (check_id, network_id),
            ):
                if row["device_id"] in candidates:
                    candidates[row["device_id"]]["lastEndpointPresenceAt"] = row["last_seen"]
                    candidates[row["device_id"]]["observed"] = bool(row["observed"])
            self._attach_roster_eui_aliases(connection, network_id, candidates)
            return dict(check), list(candidates.values())

    @staticmethod
    def _attach_roster_eui_aliases(connection: sqlite3.Connection, network_id: str,
                                   records: dict[str, dict]) -> None:
        if not records:
            return
        for row in connection.execute(
            "SELECT device_id, eui, provenance_json FROM roster_eui_aliases WHERE network_id=?",
            (network_id,),
        ):
            if row["device_id"] in records:
                records[row["device_id"]]["euiAlias"] = {
                    "value": row["eui"], "provenance": json.loads(row["provenance_json"]),
                }

    @staticmethod
    def _roster_device_rows(connection: sqlite3.Connection, network_id: str,
                            device_id: str) -> dict:
        rows = connection.execute(
            """SELECT * FROM device_last_known WHERE network_id=? AND device_id=? ORDER BY field_key""",
            (network_id, device_id),
        ).fetchall()
        expected = connection.execute(
            """SELECT label, roster_state, updated_at, revision, reason, expected_since,
                      change_source FROM expected_devices
               WHERE network_id=? AND device_id=?""",
            (network_id, device_id),
        ).fetchone()
        network_revision_row = connection.execute(
            "SELECT revision FROM network_roster_revisions WHERE network_id=?", (network_id,),
        ).fetchone()
        last_event = connection.execute(
            """SELECT event_id, action, reason, occurred_at, origin, actor
               FROM roster_lifecycle_events WHERE network_id=? AND device_id=?
               ORDER BY occurred_at DESC, event_id DESC LIMIT 1""",
            (network_id, device_id),
        ).fetchone()
        conflicts = connection.execute(
                """SELECT c.field_key, c.value_json, c.other_device_id, c.source_observed_at,
                    other.source_observed_at AS other_source_observed_at
                    FROM device_identity_conflicts c JOIN device_last_known other
                    ON other.network_id=c.network_id AND other.device_id=c.other_device_id
                    AND other.field_key=c.field_key AND other.value_json=c.value_json
                    WHERE c.network_id=? AND c.device_id=?""",
            (network_id, device_id),
        ).fetchall()
        presence = connection.execute(
            """SELECT MAX(o.observed_at) FROM device_samples ds JOIN observations o
               USING (observation_id) WHERE o.network_id=? AND ds.device_id=?""",
            (network_id, device_id),
        ).fetchone()[0]
        result = {"deviceId": device_id, "fields": [dict(row) for row in rows],
                "expectedLabel": expected["label"] if expected else None,
            "rosterState": expected["roster_state"] if expected else "untracked",
            "designated": expected is not None,
                "revision": int(expected["revision"]) if expected else 0,
                "networkRosterRevision": (
                    int(network_revision_row["revision"]) if network_revision_row else 0
                ),
                "updatedAt": expected["updated_at"] if expected else None,
                "reason": expected["reason"] if expected else None,
                "expectedSince": expected["expected_since"] if expected else None,
                "changeSource": expected["change_source"] if expected else None,
                "lastLifecycleEvent": dict(last_event) if last_event else None,
                "conflicts": [dict(row) for row in conflicts], "lastEndpointPresenceAt": presence}
        SQLiteHealthStore._attach_roster_eui_aliases(connection, network_id, {device_id: result})
        return result

    def roster_device_row(self, *, network_id: str, device_id: str) -> dict | None:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            data = self._roster_device_rows(connection, network_id, device_id)
            known = data["fields"] or data["designated"] or data["lastEndpointPresenceAt"]
            return data if known else None

    def roster_label_device_ids(self, *, network_id: str, labels: set[str]) -> set[str]:
        """Return devices whose stored or last observed label is one of the given labels."""
        observed = [json.dumps(label, sort_keys=True, separators=(",", ":")) for label in labels]
        with closing(self._connect()) as connection:
            return {row["device_id"] for row in connection.execute(
                """SELECT device_id FROM expected_devices
                   WHERE network_id=? AND label IN (SELECT value FROM json_each(?))
                   UNION
                   SELECT device_id FROM device_last_known
                   WHERE network_id=? AND field_key='deviceLabel'
                     AND value_json IN (SELECT value FROM json_each(?))""",
                (network_id, json.dumps(sorted(labels)), network_id, json.dumps(observed)),
            )}

    def roster_device_rows(
        self, *, network_id: str, device_ids: list[str]
    ) -> dict[str, dict]:
        requested = list(dict.fromkeys(device_ids))
        if not requested:
            return {}
        placeholders = ",".join("?" for _ in requested)
        parameters = (network_id, *requested)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            records = {
                device_id: {
                    "deviceId": device_id, "fields": [], "conflicts": [],
                    "expectedLabel": None, "rosterState": "untracked",
                    "lastEndpointPresenceAt": None,
                }
                for device_id in requested
            }
            for row in connection.execute(
                f"""SELECT * FROM device_last_known
                    WHERE network_id=? AND device_id IN ({placeholders})
                    ORDER BY device_id, field_key""",
                parameters,
            ):
                records[row["device_id"]]["fields"].append(dict(row))
            for row in connection.execute(
                f"""SELECT device_id, label, roster_state FROM expected_devices
                    WHERE network_id=? AND device_id IN ({placeholders})""",
                parameters,
            ):
                records[row["device_id"]]["expectedLabel"] = row["label"]
                records[row["device_id"]]["rosterState"] = row["roster_state"]
            for row in connection.execute(
                f"""SELECT c.device_id, c.field_key, c.value_json, c.other_device_id,
                           c.source_observed_at,
                           other.source_observed_at AS other_source_observed_at
                    FROM device_identity_conflicts c JOIN device_last_known other
                    ON other.network_id=c.network_id AND other.device_id=c.other_device_id
                    AND other.field_key=c.field_key AND other.value_json=c.value_json
                    WHERE c.network_id=? AND c.device_id IN ({placeholders})""",
                parameters,
            ):
                records[row["device_id"]]["conflicts"].append(dict(row))
            for row in connection.execute(
                f"""SELECT ds.device_id, MAX(o.observed_at) AS last_seen
                    FROM device_samples ds JOIN observations o USING (observation_id)
                    WHERE o.network_id=? AND ds.device_id IN ({placeholders})
                    GROUP BY ds.device_id""",
                parameters,
            ):
                records[row["device_id"]]["lastEndpointPresenceAt"] = row["last_seen"]
            self._attach_roster_eui_aliases(connection, network_id, records)
            return records

    def _insert_observation(
        self, connection: sqlite3.Connection, observation: Observation
    ) -> bool:
        cursor = connection.execute(
            """INSERT OR IGNORE INTO observations
               (observation_id, datasource_id, dataset_id, network_id, network_name,
                observed_at, ingested_at, completeness, source_set_digest)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                observation.observation_id,
                observation.datasource_id,
                observation.dataset_id,
                observation.network_id,
                observation.network_name,
                observation.observed_at,
                observation.ingested_at,
                observation.completeness.value,
                observation.source_set_digest,
            ),
        )
        if cursor.rowcount == 0:
            return False
        connection.executemany(
            """INSERT INTO observation_sources
               (observation_id, filename, digest, kind, state, source_observed_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                (
                    observation.observation_id,
                    source.filename,
                    source.digest,
                    source.kind,
                    source.state,
                    source.source_observed_at,
                )
                for source in observation.sources
            ),
        )
        for device in observation.devices:
            connection.execute(
                "INSERT OR IGNORE INTO devices(device_id, ext_address) VALUES (?, ?)",
                (device.device_id, device.ext_address),
            )
            connection.execute(
                """INSERT INTO device_samples
                   (observation_id, device_id, role, state, is_border_router, source_files_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    observation.observation_id,
                    device.device_id,
                    device.role,
                    device.state,
                    int(device.is_border_router),
                    json.dumps(device.source_files),
                ),
            )
        for relationship in observation.relationships:
            connection.execute(
                """INSERT OR IGNORE INTO relationships
                   (relationship_id, from_device_id, to_device_id) VALUES (?, ?, ?)""",
                (
                    relationship.relationship_id,
                    relationship.from_device_id,
                    relationship.to_device_id,
                ),
            )
            connection.execute(
                     """INSERT INTO relationship_samples
                         (observation_id, relationship_id, relationship_type, link_quality_in,
                          link_quality_out, average_rssi, last_rssi, link_margin,
                          frame_error_rate, message_error_rate, reporter_device_id,
                          source_files_json, queued_message_count)
                         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    observation.observation_id,
                    relationship.relationship_id,
                    relationship.relationship_type,
                    relationship.link_quality_in,
                    relationship.link_quality_out,
                    relationship.average_rssi,
                    relationship.last_rssi,
                    relationship.link_margin,
                    relationship.frame_error_rate,
                    relationship.message_error_rate,
                    relationship.reporter_device_id,
                    json.dumps(relationship.source_files),
                    relationship.queued_message_count,
                ),
            )
        connection.executemany(
            """INSERT INTO metric_samples
               (observation_id, device_id, metric, value, unit, denominator,
                source_file)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                (
                    observation.observation_id,
                    metric.device_id,
                    metric.metric,
                    metric.value,
                    metric.unit,
                    metric.denominator,
                    metric.source_file,
                )
                for metric in observation.metrics
            ),
        )
        return True

    def _prune_observations(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """DELETE FROM observations WHERE observation_id IN (
                   SELECT observation_id FROM observations
                   ORDER BY ingested_at DESC, observation_id DESC LIMIT -1 OFFSET ?
               )""",
            (self.max_observations,),
        )
        self._delete_orphans(connection)

    @staticmethod
    def _table_counts(connection: sqlite3.Connection) -> dict[str, int]:
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in _PURGE_TABLES
        }

    @staticmethod
    @staticmethod
    def _delete_orphans(connection: sqlite3.Connection) -> None:
        connection.execute(
            """DELETE FROM device_last_known WHERE NOT EXISTS (
               SELECT 1 FROM device_samples ds JOIN observations o USING (observation_id)
               WHERE o.network_id=device_last_known.network_id
               AND ds.device_id=device_last_known.device_id)
               AND NOT EXISTS (SELECT 1 FROM expected_devices e
               WHERE e.network_id=device_last_known.network_id
               AND e.device_id=device_last_known.device_id)"""
        )
        connection.execute(
            """DELETE FROM roster_eui_aliases AS a WHERE NOT EXISTS (
               SELECT 1 FROM device_last_known AS d
               WHERE d.network_id=a.network_id AND d.device_id=a.device_id
               AND d.field_key='extAddress')"""
        )
        connection.execute(
            """DELETE FROM device_identity_conflicts WHERE NOT EXISTS (
               SELECT 1 FROM device_last_known d WHERE d.network_id=device_identity_conflicts.network_id
               AND d.device_id=device_identity_conflicts.device_id
               AND d.field_key=device_identity_conflicts.field_key
               AND d.value_json=device_identity_conflicts.value_json)"""
        )
        connection.execute(
            """DELETE FROM relationships
               WHERE NOT EXISTS (
                   SELECT 1 FROM relationship_samples rs
                   WHERE rs.relationship_id=relationships.relationship_id
               )"""
        )
        connection.execute(
            """DELETE FROM devices
               WHERE NOT EXISTS (
                   SELECT 1 FROM device_samples ds WHERE ds.device_id=devices.device_id
               ) AND NOT EXISTS (
                   SELECT 1 FROM metric_samples ms WHERE ms.device_id=devices.device_id
               ) AND NOT EXISTS (
                   SELECT 1 FROM relationships r
                   WHERE r.from_device_id=devices.device_id
                      OR r.to_device_id=devices.device_id
               ) AND NOT EXISTS (
                   SELECT 1 FROM expected_devices e WHERE e.device_id=devices.device_id
               )"""
        )

    def _purge(
        self, delete: Callable[[sqlite3.Connection], None], *, dry_run: bool, cutoff: str | None = None,
    ) -> PurgeResult:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            before = self._table_counts(connection)
            delete(connection)
            self._delete_orphans(connection)
            after = self._table_counts(connection)
            if dry_run:
                connection.rollback()
            else:
                connection.commit()
            return PurgeResult(
                cutoff=cutoff, dry_run=dry_run,
                deleted={table: before[table] - after[table] for table in _PURGE_TABLES},
            )
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _needed_checks(connection: sqlite3.Connection) -> set[str]:
        needed = set()
        for (network_id,) in connection.execute("SELECT DISTINCT network_id FROM observations").fetchall():
            checks = HealthHistory(connection, network_id).checks
            complete = [check for check in checks if check.complete]
            needed.update(
                check.check_id for check in (*checks[:KEPT_CHECKS], *complete[:KEPT_CHECKS])
            )
        return needed

    def purge_before(self, cutoff: datetime, *, dry_run: bool = False) -> PurgeResult:
        if cutoff.tzinfo is None:
            raise ValueError("Purge cutoff must include a timezone")
        cutoff_text = cutoff.astimezone(timezone.utc).isoformat()

        def delete(connection: sqlite3.Connection) -> None:
            needed = json.dumps(sorted(self._needed_checks(connection)))
            connection.execute(
                """DELETE FROM observations WHERE julianday(observed_at) < julianday(?)
                   AND observation_id NOT IN (SELECT value FROM json_each(?))""",
                (cutoff_text, needed),
            )

        return self._purge(delete, dry_run=dry_run, cutoff=cutoff_text)

    def purge_all(self, *, dry_run: bool = False) -> PurgeResult:
        def delete(connection: sqlite3.Connection) -> None:
            for table in ("observations", "expected_devices", "roster_mutation_receipts",
                          "roster_lifecycle_events", "network_roster_revisions"):
                connection.execute(f"DELETE FROM {table}")

        return self._purge(delete, dry_run=dry_run)

    def purge_device(
        self, device_id: str, *, network_id: str | None = None, dry_run: bool = False,
    ) -> PurgeResult:
        """Delete everything stored about one device in one network."""
        def delete(connection: sqlite3.Connection) -> None:
            networks = {row[0] for row in connection.execute(
                """SELECT network_id FROM observations JOIN device_samples USING (observation_id)
                   WHERE device_id=:device
                   UNION SELECT network_id FROM expected_devices WHERE device_id=:device
                   UNION SELECT network_id FROM roster_lifecycle_events WHERE device_id=:device
                   UNION SELECT network_id FROM device_last_known WHERE device_id=:device""",
                {"device": device_id},
            )}
            if network_id is None and len(networks) > 1:
                raise ValueError("Device exists in multiple networks; specify --network")
            for network in [network_id] if network_id else networks:
                self._delete_device(connection, network, device_id)

        return self._purge(delete, dry_run=dry_run)

    @staticmethod
    def _delete_device(connection: sqlite3.Connection, network_id: str, device_id: str) -> None:
        scope = {"network": network_id, "device": device_id}
        checks = "observation_id IN (SELECT observation_id FROM observations WHERE network_id=:network)"
        connection.execute(
            f"""DELETE FROM relationship_samples WHERE {checks} AND (
                    reporter_device_id=:device OR relationship_id IN (
                        SELECT relationship_id FROM relationships
                        WHERE from_device_id=:device OR to_device_id=:device))""", scope,
        )
        for table in ("metric_samples", "device_samples", "check_devices"):
            connection.execute(f"DELETE FROM {table} WHERE device_id=:device AND {checks}", scope)
        expected = connection.execute(
            "DELETE FROM expected_devices WHERE network_id=:network AND device_id=:device", scope,
        ).rowcount
        for table in ("roster_mutation_receipts", "roster_lifecycle_events", "device_last_known",
                      "roster_eui_aliases"):
            connection.execute(
                f"DELETE FROM {table} WHERE network_id=:network AND device_id=:device", scope,
            )
        connection.execute(
            """DELETE FROM device_identity_conflicts
               WHERE network_id=:network AND (device_id=:device OR other_device_id=:device)""", scope,
        )
        if expected:
            connection.execute(
                """INSERT INTO network_roster_revisions(network_id, revision, updated_at)
                   VALUES (?, 1, ?) ON CONFLICT(network_id) DO UPDATE SET
                   revision=revision+1, updated_at=excluded.updated_at""",
                (network_id, datetime.now(timezone.utc).isoformat()),
            )

    def expected_device_records(self, network_id: str) -> list[dict]:
        with closing(self._connect()) as connection, connection:
            return [
                dict(row)
                for row in connection.execute(
                    """SELECT network_id, device_id, label, roster_state, updated_at,
                              revision, reason, expected_since, change_source
                       FROM expected_devices WHERE network_id=?
                       ORDER BY device_id""",
                    (network_id,),
                )
            ]

    def store_capabilities(self) -> dict:
        with closing(self._connect()) as connection, connection:
            version, observations, expected = connection.execute(
                """SELECT (SELECT MAX(version) FROM schema_migrations),
                          (SELECT COUNT(*) FROM observations),
                          (SELECT COUNT(*) FROM expected_devices WHERE roster_state='expected')"""
            ).fetchone()
        return {
            "schemaVersion": version, "observationCount": observations,
            "expectedRosterCount": expected,
        }
