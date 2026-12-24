"""Versions, upgrades and recovery copies of the health database.

Versions 2 to 12 also hold saved assessments, findings and comparisons. They are kept here
only so that an older database can be upgraded; version 13 removes them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from td_health_checks import CHECK_DATASET_ID, migrate as _migration_v12
from td_health_observation_store import HealthStoreFutureSchemaError, HealthStoreMigrationError

SCHEMA_VERSION = 13
ADDITIVE = "online-additive"
# Deletes stored data, so it runs only after a verified recovery copy.
DELETES_DATA = "deletes-old-results"
RECOVERY_COPY_DAYS = 30
# Long enough for an upgrade that the dashboard has just started.
UPGRADE_WAIT_SECONDS = 120
MIN_REPACK_BYTES = 32 * 1024 * 1024

_SCHEMA = """
CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
CREATE TABLE observations (
    observation_id TEXT PRIMARY KEY,
    datasource_id TEXT NOT NULL,
    dataset_id TEXT NOT NULL,
    network_id TEXT NOT NULL,
    network_name TEXT,
    observed_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    completeness TEXT NOT NULL CHECK (completeness IN ('complete','degraded','partial')),
    source_set_digest TEXT NOT NULL
);
CREATE INDEX idx_observations_network_time ON observations(network_id, observed_at DESC);
CREATE TABLE observation_sources (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    digest TEXT NOT NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    source_observed_at TEXT,
    PRIMARY KEY (observation_id, filename)
);
CREATE TABLE devices (
    device_id TEXT PRIMARY KEY,
    ext_address TEXT NOT NULL UNIQUE
);
CREATE TABLE device_samples (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    role TEXT,
    state TEXT,
    is_border_router INTEGER NOT NULL,
    source_files_json TEXT NOT NULL,
    PRIMARY KEY (observation_id, device_id)
);
CREATE TABLE relationships (
    relationship_id TEXT PRIMARY KEY,
    from_device_id TEXT NOT NULL REFERENCES devices(device_id),
    to_device_id TEXT NOT NULL REFERENCES devices(device_id)
);
CREATE TABLE relationship_samples (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    relationship_id TEXT NOT NULL REFERENCES relationships(relationship_id),
    relationship_type TEXT NOT NULL,
    link_quality_in INTEGER,
    link_quality_out INTEGER,
    average_rssi REAL,
    last_rssi REAL,
    link_margin REAL,
    frame_error_rate REAL,
    message_error_rate REAL,
    reporter_device_id TEXT REFERENCES devices(device_id),
    source_files_json TEXT NOT NULL,
    queued_message_count REAL,
    PRIMARY KEY (observation_id, relationship_id)
);
CREATE TABLE metric_samples (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT NOT NULL,
    denominator REAL,
    source_file TEXT NOT NULL,
    PRIMARY KEY (observation_id, device_id, metric, source_file)
);
CREATE TABLE check_sources (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    state TEXT NOT NULL
        CHECK (state IN ('complete','degraded','partial','missing','unknown')),
    backfilled INTEGER NOT NULL DEFAULT 0 CHECK (backfilled IN (0, 1)),
    PRIMARY KEY (observation_id, source)
);
CREATE TABLE check_devices (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    device_id TEXT NOT NULL REFERENCES devices(device_id) ON DELETE CASCADE,
    partition_id INTEGER,
    ha_available INTEGER CHECK (ha_available IN (0, 1)),
    PRIMARY KEY (observation_id, device_id)
);
CREATE TABLE device_last_known (
    network_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    field_key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    value_class TEXT NOT NULL,
    source_file TEXT,
    observation_id TEXT NOT NULL,
    source_observed_at TEXT,
    roster_policy_digest TEXT,
    source_rank INTEGER,
    confidence TEXT NOT NULL,
    conflict_state TEXT NOT NULL,
    PRIMARY KEY (network_id, device_id, field_key)
);
CREATE TABLE device_identity_conflicts (
    network_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    field_key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    other_device_id TEXT NOT NULL,
    observation_id TEXT NOT NULL,
    source_observed_at TEXT,
    roster_policy_digest TEXT,
    confidence TEXT NOT NULL,
    PRIMARY KEY (network_id, device_id, field_key, value_json)
);
CREATE TABLE expected_devices (
    network_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    label TEXT,
    roster_state TEXT NOT NULL DEFAULT 'expected',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revision INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    expected_since TEXT,
    change_source TEXT NOT NULL DEFAULT 'legacy',
    PRIMARY KEY (network_id, device_id)
);
CREATE TABLE network_roster_revisions (
    network_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    updated_at TEXT NOT NULL
);
CREATE TABLE roster_lifecycle_events (
    event_id TEXT PRIMARY KEY,
    request_id TEXT,
    network_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    action TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    previous_label TEXT,
    new_label TEXT,
    previous_expected_since TEXT,
    new_expected_since TEXT,
    reason TEXT,
    occurred_at TEXT NOT NULL,
    origin TEXT NOT NULL,
    actor TEXT NOT NULL,
    context_assessment_id TEXT,
    context_observation_id TEXT,
    evidence_basis TEXT,
    device_revision INTEGER NOT NULL,
    network_revision INTEGER NOT NULL
);
CREATE INDEX idx_roster_lifecycle_network_device
    ON roster_lifecycle_events(network_id, device_id, occurred_at);
CREATE TABLE roster_mutation_receipts (
    network_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    device_id TEXT,
    request_digest TEXT NOT NULL,
    event_id TEXT,
    result_revision INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    PRIMARY KEY (network_id, request_id)
);
CREATE INDEX idx_roster_receipts_network_device
    ON roster_mutation_receipts(network_id, device_id);
CREATE TABLE roster_eui_aliases (
    network_id TEXT NOT NULL,
    device_id TEXT NOT NULL REFERENCES devices(device_id) ON DELETE CASCADE,
    eui TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    PRIMARY KEY (network_id, device_id),
    UNIQUE (network_id, eui)
);
"""

# Child tables first, so that no step leaves a dangling reference.
_RETIRED_TABLES = (
    "comparison_items", "comparisons", "findings", "current_assessments",
    "health_assessment_preferences", "health_assessment_upgrades", "health_history_migrations",
    "assessments", "health_observation_preparation", "health_pair_preparation",
    "device_fact_samples",
)
_CHECK_TABLES = (
    "observation_sources", "device_samples", "relationship_samples", "metric_samples",
    "check_sources", "check_devices",
)
# Everything the operator decided, and what is known about each device.
_ROSTER_TABLES = (
    "expected_devices", "network_roster_revisions", "roster_lifecycle_events",
    "roster_mutation_receipts", "roster_eui_aliases", "device_last_known",
    "device_identity_conflicts",
)

_V4_TABLES = (
    """CREATE TABLE device_fact_samples (
        observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
        device_id TEXT NOT NULL REFERENCES devices(device_id),
        field_key TEXT NOT NULL, source_file TEXT NOT NULL,
        value_json TEXT NOT NULL, value_class TEXT NOT NULL,
        source_observed_at TEXT, roster_policy_digest TEXT, source_rank INTEGER,
        confidence TEXT NOT NULL DEFAULT 'unknown', conflict_state TEXT NOT NULL DEFAULT 'none',
        PRIMARY KEY (observation_id, device_id, field_key, source_file))""",
    """CREATE TABLE device_last_known (
        network_id TEXT NOT NULL, device_id TEXT NOT NULL, field_key TEXT NOT NULL,
        value_json TEXT NOT NULL, value_class TEXT NOT NULL, source_file TEXT,
        observation_id TEXT NOT NULL, source_observed_at TEXT, roster_policy_digest TEXT,
        source_rank INTEGER, confidence TEXT NOT NULL, conflict_state TEXT NOT NULL,
        PRIMARY KEY (network_id, device_id, field_key))""",
    """CREATE TABLE device_identity_conflicts (
        network_id TEXT NOT NULL, device_id TEXT NOT NULL, field_key TEXT NOT NULL,
        value_json TEXT NOT NULL, other_device_id TEXT NOT NULL,
        observation_id TEXT NOT NULL, source_observed_at TEXT,
        roster_policy_digest TEXT, confidence TEXT NOT NULL,
        PRIMARY KEY (network_id, device_id, field_key, value_json))""",
    """CREATE TABLE comparisons (
        comparison_id TEXT PRIMARY KEY, comparison_version TEXT NOT NULL,
        before_assessment_id TEXT NOT NULL, after_assessment_id TEXT NOT NULL,
        before_observation_id TEXT NOT NULL, after_observation_id TEXT NOT NULL,
        before_assessment_digest TEXT NOT NULL, after_assessment_digest TEXT NOT NULL,
        before_observed_at TEXT NOT NULL, after_observed_at TEXT NOT NULL,
        network_id TEXT NOT NULL, datasource_id TEXT NOT NULL, dataset_id TEXT NOT NULL,
        profile_id TEXT NOT NULL, source_signature TEXT,
        sample_contract_version TEXT NOT NULL, evaluator_version TEXT NOT NULL,
        endpoint_policy_digest TEXT, comparison_policy_digest TEXT NOT NULL,
        comparable INTEGER NOT NULL, primary_reason TEXT, reasons_json TEXT NOT NULL,
        elapsed_seconds INTEGER, gap_state TEXT, reset_state TEXT NOT NULL,
        baseline_state TEXT NOT NULL, reset_witness_json TEXT NOT NULL,
        item_count INTEGER NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE INDEX idx_comparisons_page ON comparisons
        (network_id, dataset_id, after_observed_at DESC, comparison_id DESC)""",
    """CREATE TABLE comparison_items (
        comparison_id TEXT NOT NULL REFERENCES comparisons(comparison_id) ON DELETE CASCADE,
        item_id TEXT NOT NULL, scope TEXT NOT NULL, subject_id TEXT NOT NULL,
        item_kind TEXT NOT NULL, metric TEXT, unit TEXT, denominator_kind TEXT,
        before_json TEXT, after_json TEXT, delta_json TEXT,
        direction TEXT, change TEXT NOT NULL, transition_state TEXT,
        sample_count INTEGER NOT NULL, comparable INTEGER NOT NULL,
        primary_reason TEXT, reasons_json TEXT NOT NULL, source_files_json TEXT NOT NULL,
        before_source_time TEXT, after_source_time TEXT,
        reset_state TEXT NOT NULL, reset_witness_json TEXT NOT NULL,
        before_device_id TEXT, after_device_id TEXT,
        before_relationship_id TEXT, after_relationship_id TEXT,
        PRIMARY KEY (comparison_id, item_id))""",
)


OBSERVATION_COLUMNS = {
    "observation_id", "network_id", "sample_version", "contract_digest",
    "preparation_version", "input_digest", "codec", "payload_digest", "payload",
}
PAIR_COLUMNS = {
    "preparation_key", "network_id", "before_observation_id", "after_observation_id",
    "before_contract", "after_contract", "before_sample", "after_sample",
    "before_input", "after_input", "policy_digest", "preparation_version",
    "codec", "payload_digest", "payload",
}


@dataclass(frozen=True)
class SchemaMigration:
    migration_id: str
    from_version: int
    to_version: int
    mode: str
    apply: Callable[[sqlite3.Connection], None]


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _index_columns(connection: sqlite3.Connection, table: str) -> set[tuple[str, ...]]:
    unique_indexes: set[tuple[str, ...]] = set()
    for index in connection.execute(f"PRAGMA index_list({table})"):
        if not index[2]:
            continue
        escaped_name = index[1].replace('"', '""')
        unique_indexes.add(
            tuple(
                row[2]
                for row in connection.execute(
                    f'PRAGMA index_info("{escaped_name}")'
                )
            )
        )
    return unique_indexes


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(connection, table):
        return set()
    return {
        row[1] for row in connection.execute(f"PRAGMA table_info({table})")
    }


def _require_columns(
    connection: sqlite3.Connection, table: str, required: set[str], version: int
) -> None:
    if not required <= _columns(connection, table):
        raise HealthStoreMigrationError(
            "schema-invalid",
            f"Schema ledger v{version} does not match the {table} table layout",
        )


def _validate_schema_structure(connection: sqlite3.Connection, version: int) -> None:
    if version < 13:
        _validate_old_structure(connection, version)
        return
    reference = sqlite3.connect(":memory:")
    with closing(reference):
        reference.executescript(_SCHEMA)
        for (table,) in reference.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            _require_columns(connection, table, _columns(reference, table), version)
            if not _index_columns(reference, table) <= _index_columns(connection, table):
                raise HealthStoreMigrationError("schema-invalid", f"Invalid {table} keys")
    left = [table for table in _RETIRED_TABLES if _table_exists(connection, table)]
    if left:
        raise HealthStoreMigrationError(
            "schema-invalid", f"Schema v{version} still has removed tables: {', '.join(left)}",
        )


def _validate_old_structure(connection: sqlite3.Connection, version: int) -> None:
    if version >= 10:
        for table, columns in (
            ("health_observation_preparation", OBSERVATION_COLUMNS),
            ("health_pair_preparation", PAIR_COLUMNS),
        ):
            _require_columns(connection, table, columns, version)
            layout = {row[1]: row for row in connection.execute(f"PRAGMA table_info({table})")}
            if any(layout[column][2] != ("BLOB" if column == "payload" else "TEXT")
                   or layout[column][3] != 1 for column in columns):
                raise HealthStoreMigrationError("schema-invalid", "Invalid preparation column layout")
            primary_key = (
                ("observation_id", "sample_version", "contract_digest", "preparation_version")
                if table == "health_observation_preparation" else ("preparation_key",)
            )
            if primary_key not in _index_columns(connection, table):
                raise HealthStoreMigrationError("schema-invalid", "Invalid preparation primary key")
            network_index = (
                "idx_health_prepared_observation_network" if table == "health_observation_preparation"
                else "idx_health_prepared_pair_network"
            )
            if tuple(row[2] for row in connection.execute(
                f"PRAGMA index_info({network_index})"
            )) != ("network_id",):
                raise HealthStoreMigrationError("schema-invalid", "Missing preparation network index")
            foreign_keys = {
                (row[3], row[2], row[4], row[6])
                for row in connection.execute(f"PRAGMA foreign_key_list({table})")
            }
            required = (
                {"observation_id"} if table == "health_observation_preparation"
                else {"before_observation_id", "after_observation_id"}
            )
            if any((column, "observations", "observation_id", "CASCADE") not in foreign_keys
                   for column in required):
                raise HealthStoreMigrationError("schema-invalid", "Invalid preparation foreign keys")
    base_table_columns = {
        "observations": {
            "observation_id", "datasource_id", "dataset_id", "network_id",
            "observed_at", "ingested_at", "completeness", "source_set_digest",
        },
        "observation_sources": {"observation_id", "filename", "digest", "kind", "state"},
        "devices": {"device_id", "ext_address"},
        "device_samples": {
            "observation_id", "device_id", "role", "state", "is_border_router",
            "source_files_json",
        },
        "relationships": {"relationship_id", "from_device_id", "to_device_id"},
        "relationship_samples": {
            "observation_id", "relationship_id", "relationship_type", "source_files_json",
        },
        "metric_samples": {
            "observation_id", "device_id", "metric", "value", "unit", "source_file",
        },
        "findings": {
            "assessment_id", "finding_id", "rule_id", "status", "scope", "rank",
            "title", "summary", "why_it_matters", "evidence_json", "confidence",
            "action", "verify", "source_files_json", "device_ids_json",
            "relationship_ids_json",
        },
        "current_assessments": {"network_id", "dataset_id", "assessment_id"},
        "expected_devices": {"network_id", "device_id", "label", "roster_state", "updated_at"},
    }
    missing = sorted(
        table for table in base_table_columns if not _table_exists(connection, table)
    )
    if missing:
        raise HealthStoreMigrationError(
            "schema-invalid",
            f"Schema ledger v{version} is missing required tables: {', '.join(missing)}",
        )
    for table, required in base_table_columns.items():
        _require_columns(connection, table, required, version)
    required_assessment_columns = {
        "assessment_id",
        "observation_id",
        "policy_digest",
        "status",
        "confidence",
        "coverage_json",
        "assessed_at",
    }
    _require_columns(connection, "assessments", required_assessment_columns, version)
    if version >= 3:
        _require_columns(
            connection, "assessments", {"evaluator_version", "profile_id"}, version
        )
    if version >= 4:
        _require_columns(
            connection,
            "assessments",
            {"sample_contract_version", "health_policy_digest"},
            version,
        )
        _require_columns(
            connection, "metric_samples", {"metric_kind", "denominator_kind"}, version
        )
        _require_columns(connection, "observation_sources", {"source_observed_at"}, version)
        _require_columns(
            connection, "relationship_samples", {"queued_message_count"}, version
        )
        required_v4_tables = {
            "device_fact_samples",
            "device_last_known",
            "device_identity_conflicts",
            "comparisons",
            "comparison_items",
        }
        missing_v4 = sorted(
            table for table in required_v4_tables if not _table_exists(connection, table)
        )
        if missing_v4:
            raise HealthStoreMigrationError(
                "schema-invalid",
                f"Schema ledger v{version} is missing v4 tables: {', '.join(missing_v4)}",
            )
    if version >= 5:
        _require_columns(
            connection,
            "expected_devices",
            {"revision", "reason", "expected_since", "change_source"},
            version,
        )
        if not _table_exists(connection, "network_roster_revisions"):
            raise HealthStoreMigrationError(
                "schema-invalid", f"Schema ledger v{version} is missing roster revisions"
            )
        for table in ("roster_lifecycle_events", "roster_mutation_receipts"):
            if not _table_exists(connection, table):
                raise HealthStoreMigrationError(
                    "schema-invalid", f"Schema ledger v{version} is missing {table}"
                )
        _require_columns(
            connection,
            "network_roster_revisions",
            {"network_id", "revision", "updated_at"},
            version,
        )
        _require_columns(
            connection,
            "roster_lifecycle_events",
            {
                "event_id", "network_id", "device_id", "action", "to_state",
                "occurred_at", "device_revision", "network_revision",
            },
            version,
        )
        _require_columns(
            connection,
            "roster_mutation_receipts",
            {
                "network_id", "request_id", "request_digest", "result_revision",
                "response_json", "committed_at",
            },
            version,
        )
    if version >= 6:
        _require_columns(
            connection,
            "assessments",
            {
                "roster_context_digest",
                "network_roster_revision",
                "presence_input_digest",
                "reproduction_context_json",
            },
            version,
        )
        if (
            "observation_id",
            "policy_digest",
            "roster_context_digest",
        ) not in _index_columns(connection, "assessments"):
            raise HealthStoreMigrationError(
                "schema-invalid", f"Schema ledger v{version} has an invalid assessment key"
            )
    if version >= 7:
        _require_columns(connection, "roster_mutation_receipts", {"device_id"}, version)
        if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' "
                "AND name='idx_roster_receipts_network_device'"
            ).fetchone() is None:
            raise HealthStoreMigrationError(
                "schema-invalid", f"Schema ledger v{version} is missing the receipt index"
            )
    if version >= 8:
        required_v8_tables = {
            "health_history_migrations",
            "health_assessment_upgrades",
            "health_assessment_preferences",
        }
        missing_v8 = sorted(
            table for table in required_v8_tables if not _table_exists(connection, table)
        )
        if missing_v8:
            raise HealthStoreMigrationError(
                "schema-invalid",
                f"Schema ledger v{version} is missing v8 tables: {', '.join(missing_v8)}",
            )
    if version >= 9:
        _require_columns(
            connection, "comparison_items", {"relationship_type"}, version
        )
        relationship_type = next(
            (
                row for row in connection.execute(
                    "PRAGMA table_info(comparison_items)"
                )
                if row[1] == "relationship_type"
            ),
            None,
        )
        if (
            relationship_type is None
            or relationship_type[2].upper() != "TEXT"
            or relationship_type[3] != 0
            or relationship_type[4] is not None
        ):
            raise HealthStoreMigrationError(
                "schema-invalid",
                "Schema ledger v9 does not match the comparison_items relationship_type layout",
            )


    if version >= 11:
        _require_columns(connection, "roster_eui_aliases",
                         {"network_id", "device_id", "eui", "provenance_json"}, version)
        if ("network_id", "eui") not in _index_columns(connection, "roster_eui_aliases"):
            raise HealthStoreMigrationError("schema-invalid", "Roster EUI alias ownership key is missing")
    if version >= 12:
        for table, columns, key in (
            ("check_sources", {"observation_id", "source", "state", "backfilled"},
             ("observation_id", "source")),
            ("check_devices", {"observation_id", "device_id", "partition_id", "ha_available"},
             ("observation_id", "device_id")),
        ):
            _require_columns(connection, table, columns, version)
            if key not in _index_columns(connection, table):
                raise HealthStoreMigrationError("schema-invalid", f"Invalid {table} primary key")


def _migration_v2(connection: sqlite3.Connection) -> None:
    connection.execute(
        "UPDATE assessments SET status=CASE status "
        "WHEN 'healthy' THEN 'strong' WHEN 'unstable' THEN 'moderate' "
        "WHEN 'unhealthy' THEN 'poor' ELSE status END"
    )
    connection.execute(
        "UPDATE findings SET status=CASE status "
        "WHEN 'healthy' THEN 'strong' WHEN 'unstable' THEN 'moderate' "
        "WHEN 'unhealthy' THEN 'poor' ELSE status END"
    )


def _migration_v3(connection: sqlite3.Connection) -> None:
    for column in ("evaluator_version", "profile_id"):
        if column not in _columns(connection, "assessments"):
            connection.execute(
                f"ALTER TABLE assessments ADD COLUMN {column} "
                "TEXT NOT NULL DEFAULT 'legacy-unknown'"
            )


def _migration_v4(connection: sqlite3.Connection) -> None:
    for table, column, definition in (
        ("assessments", "sample_contract_version", "TEXT NOT NULL DEFAULT 'legacy-unknown'"),
        ("assessments", "health_policy_digest", "TEXT"),
        ("metric_samples", "metric_kind", "TEXT NOT NULL DEFAULT 'legacy-unknown'"),
        ("metric_samples", "denominator_kind", "TEXT NOT NULL DEFAULT 'legacy-unknown'"),
        ("observation_sources", "source_observed_at", "TEXT"),
        ("relationship_samples", "queued_message_count", "REAL"),
    ):
        if column not in _columns(connection, table):
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    for statement in _V4_TABLES:
        tokens = statement.split()
        object_type = "table" if tokens[1] == "TABLE" else "index"
        object_name = tokens[2]
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type=? AND name=?",
            (object_type, object_name),
        ).fetchone() is None:
            connection.execute(statement)
    for item in connection.execute(
        """SELECT ds.observation_id, ds.device_id, ds.role, ds.state
           FROM device_samples ds ORDER BY ds.observation_id, ds.device_id"""
    ):
        for field, value, value_class in (
            ("extAddress", item["device_id"].removeprefix("extaddr:"), "identity"),
            ("role", item["role"], "transient"),
            ("state", item["state"], "transient"),
        ):
            if value is not None:
                connection.execute(
                    """INSERT OR IGNORE INTO device_fact_samples
                       (observation_id, device_id, field_key, source_file,
                        value_json, value_class) VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        item["observation_id"],
                        item["device_id"],
                        field,
                        "legacy-unknown",
                        json.dumps(value),
                        value_class,
                    ),
                )


_ROSTER_TABLES_V5 = (
    """CREATE TABLE IF NOT EXISTS network_roster_revisions (
        network_id TEXT PRIMARY KEY,
        revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS roster_lifecycle_events (
        event_id TEXT PRIMARY KEY, request_id TEXT, network_id TEXT NOT NULL,
        device_id TEXT NOT NULL, action TEXT NOT NULL, from_state TEXT,
        to_state TEXT NOT NULL, previous_label TEXT, new_label TEXT,
        previous_expected_since TEXT, new_expected_since TEXT, reason TEXT,
        occurred_at TEXT NOT NULL, origin TEXT NOT NULL, actor TEXT NOT NULL,
        context_assessment_id TEXT, context_observation_id TEXT, evidence_basis TEXT,
        device_revision INTEGER NOT NULL, network_revision INTEGER NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_roster_lifecycle_network_device
       ON roster_lifecycle_events(network_id, device_id, occurred_at)""",
    """CREATE TABLE IF NOT EXISTS roster_mutation_receipts (
        network_id TEXT NOT NULL, request_id TEXT NOT NULL, request_digest TEXT NOT NULL,
        event_id TEXT, result_revision INTEGER NOT NULL, response_json TEXT NOT NULL,
        committed_at TEXT NOT NULL, PRIMARY KEY (network_id, request_id)
    )""",
)


def _migration_v5(connection: sqlite3.Connection) -> None:
    expected_columns = _columns(connection, "expected_devices")
    for column, definition in (
        ("revision", "INTEGER NOT NULL DEFAULT 0"),
        ("reason", "TEXT"),
        ("expected_since", "TEXT"),
        ("change_source", "TEXT NOT NULL DEFAULT 'legacy'"),
    ):
        if column not in expected_columns:
            connection.execute(
                f"ALTER TABLE expected_devices ADD COLUMN {column} {definition}"
            )
    for statement in _ROSTER_TABLES_V5:
        connection.execute(statement)
    connection.execute(
        """INSERT OR IGNORE INTO network_roster_revisions
           (network_id, revision, updated_at)
           SELECT DISTINCT network_id, 0, CURRENT_TIMESTAMP FROM expected_devices"""
    )


def _migration_v6(connection: sqlite3.Connection) -> None:
    unique_shapes = _index_columns(connection, "assessments")
    old_key = ("observation_id", "policy_digest")
    new_key = ("observation_id", "policy_digest", "roster_context_digest")
    if new_key in unique_shapes:
        return
    if old_key not in unique_shapes:
        raise HealthStoreMigrationError(
            "schema-invalid", "Schema v5 assessment uniqueness is inconsistent"
        )
    connection.execute(
        """CREATE TABLE assessments_v6 (
            assessment_id TEXT PRIMARY KEY,
            observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
            policy_version TEXT NOT NULL,
            policy_digest TEXT NOT NULL,
            evaluator_version TEXT NOT NULL,
            profile_id TEXT NOT NULL,
            status TEXT NOT NULL,
            confidence TEXT NOT NULL,
            coverage_json TEXT NOT NULL,
            assessed_at TEXT NOT NULL,
            sample_contract_version TEXT NOT NULL DEFAULT 'legacy-unknown',
            health_policy_digest TEXT,
            roster_context_digest TEXT NOT NULL DEFAULT 'legacy-unknown',
            network_roster_revision INTEGER NOT NULL DEFAULT 0,
            presence_input_digest TEXT NOT NULL DEFAULT 'legacy-unknown',
            reproduction_context_json TEXT NOT NULL DEFAULT '{}',
            UNIQUE(observation_id, policy_digest, roster_context_digest)
        )"""
    )
    connection.execute(
        """INSERT INTO assessments_v6
           (assessment_id, observation_id, policy_version, policy_digest,
            evaluator_version, profile_id, status, confidence, coverage_json,
            assessed_at, sample_contract_version, health_policy_digest,
            roster_context_digest, network_roster_revision,
            presence_input_digest, reproduction_context_json)
           SELECT assessment_id, observation_id, policy_version, policy_digest,
                  evaluator_version, profile_id, status, confidence, coverage_json,
                  assessed_at, sample_contract_version, health_policy_digest,
                  'legacy-unknown', 0, 'legacy-unknown', '{}'
           FROM assessments"""
    )
    connection.execute("DROP TABLE assessments")
    connection.execute("ALTER TABLE assessments_v6 RENAME TO assessments")


def _migration_v7(connection: sqlite3.Connection) -> None:
    receipt_columns = _columns(connection, "roster_mutation_receipts")
    if "device_id" not in receipt_columns:
        connection.execute(
            "ALTER TABLE roster_mutation_receipts ADD COLUMN device_id TEXT"
        )
    for receipt in connection.execute(
        """SELECT network_id, request_id, response_json
           FROM roster_mutation_receipts WHERE device_id IS NULL"""
    ).fetchall():
        try:
            response = json.loads(receipt["response_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        device_id = response.get("deviceId") if isinstance(response, dict) else None
        if isinstance(device_id, str):
            connection.execute(
                """UPDATE roster_mutation_receipts SET device_id=?
                   WHERE network_id=? AND request_id=?""",
                (device_id, receipt["network_id"], receipt["request_id"]),
            )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_roster_receipts_network_device "
        "ON roster_mutation_receipts(network_id, device_id)"
    )


def _utc_instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return (parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed).astimezone(timezone.utc)


def _migration_v8(connection: sqlite3.Connection) -> None:
    """Create preference/lineage tables and backfill legacy selections."""
    for statement in (
        """CREATE TABLE IF NOT EXISTS health_history_migrations (
            migration_id TEXT PRIMARY KEY,
            network_id TEXT NOT NULL,
            dataset_id TEXT NOT NULL,
            target_contract_digest TEXT NOT NULL,
            source_inventory_digest TEXT NOT NULL,
            input_schema_version INTEGER NOT NULL,
            output_schema_version INTEGER NOT NULL,
            started_at TEXT NOT NULL,
            committed_at TEXT NOT NULL,
            backup_path TEXT NOT NULL,
            backup_manifest_digest TEXT NOT NULL,
            counts_json TEXT NOT NULL,
            reasons_json TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS health_assessment_upgrades (
            source_assessment_id TEXT NOT NULL
                REFERENCES assessments(assessment_id) ON DELETE CASCADE,
            target_contract_digest TEXT NOT NULL,
            target_assessment_id TEXT NOT NULL
                REFERENCES assessments(assessment_id) ON DELETE CASCADE,
            migration_id TEXT NOT NULL
                REFERENCES health_history_migrations(migration_id) ON DELETE RESTRICT,
            replay_input_digest TEXT NOT NULL,
            unavailable_domains_json TEXT NOT NULL,
            PRIMARY KEY (source_assessment_id, target_contract_digest),
            UNIQUE (target_assessment_id)
        )""",
        """CREATE TABLE IF NOT EXISTS health_assessment_preferences (
            observation_id TEXT PRIMARY KEY
                REFERENCES observations(observation_id) ON DELETE CASCADE,
            assessment_id TEXT NOT NULL
                REFERENCES assessments(assessment_id) ON DELETE CASCADE,
            selection_basis_assessment_id TEXT NOT NULL
                REFERENCES assessments(assessment_id) ON DELETE CASCADE,
            origin TEXT NOT NULL CHECK (origin IN ('native', 'migration')),
            migration_id TEXT
                REFERENCES health_history_migrations(migration_id) ON DELETE RESTRICT,
            CHECK ((origin = 'native' AND migration_id IS NULL)
                OR (origin = 'migration' AND migration_id IS NOT NULL))
        )""",
        "CREATE INDEX IF NOT EXISTS idx_health_upgrades_target "
        "ON health_assessment_upgrades(target_assessment_id)",
        "CREATE INDEX IF NOT EXISTS idx_health_upgrades_migration "
        "ON health_assessment_upgrades(migration_id)",
        "CREATE INDEX IF NOT EXISTS idx_health_preferences_assessment "
        "ON health_assessment_preferences(assessment_id)",
        "CREATE INDEX IF NOT EXISTS idx_health_preferences_basis "
        "ON health_assessment_preferences(selection_basis_assessment_id)",
    ):
        connection.execute(statement)

    observations = connection.execute(
        """SELECT o.observation_id, a.assessment_id, a.assessed_at,
                  a.network_roster_revision
           FROM observations o JOIN assessments a USING (observation_id)
           ORDER BY o.observation_id"""
    ).fetchall()
    by_observation: dict[str, list[sqlite3.Row]] = {}
    for row in observations:
        by_observation.setdefault(row["observation_id"], []).append(row)
    for observation_id, candidates in by_observation.items():
        selected = max(
            candidates,
            key=lambda row: (
                int(row["network_roster_revision"]),
                _utc_instant(row["assessed_at"]),
                row["assessment_id"],
            ),
        )
        connection.execute(
            """INSERT OR IGNORE INTO health_assessment_preferences
               (observation_id, assessment_id, selection_basis_assessment_id,
                origin, migration_id)
               VALUES (?, ?, ?, 'native', NULL)""",
            (
                observation_id,
                selected["assessment_id"],
                selected["assessment_id"],
            ),
        )


def _migration_v9(connection: sqlite3.Connection) -> None:
    if "relationship_type" not in _columns(connection, "comparison_items"):
        connection.execute(
            "ALTER TABLE comparison_items ADD COLUMN relationship_type TEXT"
        )


def _migration_v11(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE roster_eui_aliases (
            network_id TEXT NOT NULL,
            device_id TEXT NOT NULL REFERENCES devices(device_id) ON DELETE CASCADE,
            eui TEXT NOT NULL,
            provenance_json TEXT NOT NULL,
            PRIMARY KEY (network_id, device_id),
            UNIQUE (network_id, eui)
        )"""
    )


def _migration_v10(connection: sqlite3.Connection) -> None:
    connection.execute("""CREATE TABLE IF NOT EXISTS health_observation_preparation (
        observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
        network_id TEXT NOT NULL, sample_version TEXT NOT NULL,
        contract_digest TEXT NOT NULL, preparation_version TEXT NOT NULL,
        input_digest TEXT NOT NULL, codec TEXT NOT NULL,
        payload_digest TEXT NOT NULL, payload BLOB NOT NULL,
        PRIMARY KEY(observation_id, sample_version, contract_digest, preparation_version))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS health_pair_preparation (
        preparation_key TEXT PRIMARY KEY NOT NULL, network_id TEXT NOT NULL,
        before_observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
        after_observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
        before_contract TEXT NOT NULL, after_contract TEXT NOT NULL,
        before_sample TEXT NOT NULL, after_sample TEXT NOT NULL,
        before_input TEXT NOT NULL, after_input TEXT NOT NULL,
        policy_digest TEXT NOT NULL, preparation_version TEXT NOT NULL,
        codec TEXT NOT NULL, payload_digest TEXT NOT NULL, payload BLOB NOT NULL)""")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_health_prepared_observation_network "
                       "ON health_observation_preparation(network_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_health_prepared_pair_network "
                       "ON health_pair_preparation(network_id)")


def _kept_rows(connection: sqlite3.Connection) -> dict[str, str]:
    """Fingerprint every row that version 13 must not change."""
    selections = {
        **{table: (f"SELECT * FROM {table} ORDER BY rowid", ()) for table in _ROSTER_TABLES},
        **{
            table: (
                f"""SELECT kept.* FROM {table} kept JOIN observations o USING (observation_id)
                    WHERE o.dataset_id=? ORDER BY kept.rowid""", (CHECK_DATASET_ID,),
            ) for table in _CHECK_TABLES
        },
        "observations": (
            "SELECT * FROM observations WHERE dataset_id=? ORDER BY rowid", (CHECK_DATASET_ID,),
        ),
    }
    result = {}
    for table, (query, parameters) in selections.items():
        rows = hashlib.sha256()
        for row in connection.execute(query, parameters):
            rows.update(repr(tuple(row)).encode("utf-8"))
        result[table] = rows.hexdigest()
    return result


def _migration_v13(connection: sqlite3.Connection) -> None:
    """Delete saved results and single-source collections. Keep the checks and the roster."""
    kept = _kept_rows(connection)
    # Foreign keys are off during an upgrade, so nothing cascades.
    for table in _CHECK_TABLES:
        connection.execute(
            f"""DELETE FROM {table} WHERE observation_id NOT IN
                (SELECT observation_id FROM observations WHERE dataset_id=?)""",
            (CHECK_DATASET_ID,),
        )
    connection.execute("DELETE FROM observations WHERE dataset_id<>?", (CHECK_DATASET_ID,))
    for table in _RETIRED_TABLES:
        connection.execute(f"DROP TABLE IF EXISTS {table}")
    connection.execute(
        """DELETE FROM relationships WHERE relationship_id NOT IN
           (SELECT relationship_id FROM relationship_samples)"""
    )
    connection.execute(
        """DELETE FROM devices WHERE device_id NOT IN (
               SELECT device_id FROM device_samples UNION SELECT device_id FROM metric_samples
               UNION SELECT device_id FROM check_devices UNION SELECT device_id FROM expected_devices
               UNION SELECT device_id FROM roster_eui_aliases
               UNION SELECT from_device_id FROM relationships
               UNION SELECT to_device_id FROM relationships
               UNION SELECT reporter_device_id FROM relationship_samples
               WHERE reporter_device_id IS NOT NULL)"""
    )
    if _kept_rows(connection) != kept:
        raise HealthStoreMigrationError(
            "postcheck-failed", "The upgrade would have changed the roster or the stored checks",
        )


SCHEMA_MIGRATIONS = (
    SchemaMigration("health-schema-v2-status-vocabulary", 1, 2, ADDITIVE, _migration_v2),
    SchemaMigration("health-schema-v3-assessment-provenance", 2, 3, ADDITIVE, _migration_v3),
    SchemaMigration("health-schema-v4-retained-device-facts", 3, 4, ADDITIVE, _migration_v4),
    SchemaMigration("health-schema-v5-roster-lifecycle", 4, 5, ADDITIVE, _migration_v5),
    SchemaMigration("health-schema-v6-roster-context-assessments", 5, 6, ADDITIVE, _migration_v6),
    SchemaMigration("health-schema-v7-receipt-device-identity", 6, 7, ADDITIVE, _migration_v7),
    SchemaMigration("health-schema-v8-assessment-preferences", 7, 8, ADDITIVE, _migration_v8),
    SchemaMigration("health-schema-v9-comparison-relationship-type", 8, 9, ADDITIVE, _migration_v9),
    SchemaMigration("health-schema-v10-derived-preparation", 9, 10, ADDITIVE, _migration_v10),
    SchemaMigration("health-schema-v11-roster-eui-aliases", 10, 11, ADDITIVE, _migration_v11),
    SchemaMigration("health-schema-v12-check-facts", 11, 12, ADDITIVE, _migration_v12),
    SchemaMigration("health-schema-v13-remove-saved-results", 12, 13, DELETES_DATA, _migration_v13),
)


def _schema_version_from_ledger(connection: sqlite3.Connection) -> int:
    if not _table_exists(connection, "schema_migrations"):
        raise HealthStoreMigrationError(
            "schema-invalid", "Health store has no schema_migrations ledger"
        )
    ledger_columns = _columns(connection, "schema_migrations")
    if not {"version", "applied_at"} <= ledger_columns:
        raise HealthStoreMigrationError(
            "schema-invalid", "Health schema_migrations ledger has an invalid layout"
        )
    try:
        versions = [
            int(row[0])
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        ]
    except (TypeError, ValueError, sqlite3.DatabaseError) as exc:
        raise HealthStoreMigrationError(
            "schema-invalid", "Health schema_migrations ledger is unreadable"
        ) from exc
    if not versions:
        raise HealthStoreMigrationError(
            "schema-invalid", "Health schema_migrations ledger is empty"
        )
    version = versions[-1]
    if version > SCHEMA_VERSION:
        raise HealthStoreFutureSchemaError(
            f"Database schema {version} is newer than supported {SCHEMA_VERSION}"
        )
    expected = list(range(versions[0], version + 1))
    if versions[0] not in {1, 2} or versions != expected:
        raise HealthStoreMigrationError(
            "schema-invalid", "Health schema_migrations ledger is missing or gapped"
        )
    _validate_schema_structure(connection, version)
    return version


def validate_health_schema_connection(connection: sqlite3.Connection) -> int:
    """Validate a read-only or caller-owned connection's schema ledger and layout."""
    return _schema_version_from_ledger(connection)


def _migration_plan(connection: sqlite3.Connection) -> dict:
    source_version = _schema_version_from_ledger(connection)
    pending = [
        migration
        for migration in SCHEMA_MIGRATIONS
        if source_version < migration.to_version <= SCHEMA_VERSION
    ]
    return {
        "sourceSchemaVersion": source_version,
        "targetSchemaVersion": SCHEMA_VERSION,
        "migrations": [
            {
                "id": migration.migration_id,
                "fromVersion": migration.from_version,
                "toVersion": migration.to_version,
                "mode": migration.mode,
            }
            for migration in pending
        ],
        "backupRequired": bool(pending),
    }


def apply_registered_schema_migrations(
    connection: sqlite3.Connection,
    *,
    expected_source_version: int | None = None,
    target_version: int = SCHEMA_VERSION,
    recovery_copy: Path | None = None,
) -> int:
    """Apply registered operations on the caller's transaction and connection."""
    source_version = _schema_version_from_ledger(connection)
    if (
        expected_source_version is not None
        and source_version != expected_source_version
    ):
        raise HealthStoreMigrationError(
            "schema-invalid", "Health schema changed after migration planning"
        )
    if target_version > SCHEMA_VERSION or target_version < source_version:
        raise HealthStoreMigrationError(
            "schema-invalid", "Requested health schema target is unsupported"
        )
    pending = [
        migration
        for migration in SCHEMA_MIGRATIONS
        if source_version < migration.to_version <= target_version
    ]
    if recovery_copy is None and any(migration.mode != ADDITIVE for migration in pending):
        raise HealthStoreMigrationError(
            "backup-failed", "This upgrade deletes data and needs a verified recovery copy first",
        )
    for migration in pending:
        migration.apply(connection)
        try:
            _validate_schema_structure(connection, migration.to_version)
        except HealthStoreMigrationError as exc:
            raise HealthStoreMigrationError(
                "postcheck-failed",
                f"Health migration {migration.migration_id} failed its postcheck",
            ) from exc
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) "
            "VALUES (?, CURRENT_TIMESTAMP)",
            (migration.to_version,),
        )
        source_version = migration.to_version
    if connection.execute("PRAGMA foreign_key_check").fetchall():
        raise HealthStoreMigrationError(
            "postcheck-failed",
            "Health schema migration left invalid foreign keys",
        )
    return source_version


def _file_bytes(connection: sqlite3.Connection, pragma: str = "page_count") -> int:
    return (connection.execute(f"PRAGMA {pragma}").fetchone()[0]
            * connection.execute("PRAGMA page_size").fetchone()[0])


def _require_free_space(connection: sqlite3.Connection, database_path: Path) -> None:
    """Leave room for the recovery copy and for the changes of the upgrade itself."""
    needed = 2 * _file_bytes(connection)
    free = shutil.disk_usage(database_path.parent).free
    if free < needed:
        raise HealthStoreMigrationError(
            "insufficient-space",
            f"The upgrade needs {needed // 1024 ** 2} MB of free disk space, and only "
            f"{free // 1024 ** 2} MB is left. Nothing was changed",
        )


_RECOVERY_FILE = re.compile(
    r"\.?(?P<copy>hobat_v1-schema-v\d+-to-v\d+-(?P<time>\d{8}T\d{6})\d{6}Z-[0-9a-f]{8})"
    r"\.(?P<kind>sqlite|json)(?P<rest>\.partial)?(?:-wal|-shm|-journal)?"
)


def prune_recovery_copies(database_path: Path, *, now: datetime | None = None) -> int:
    """Delete old recovery copies, always keeping the newest. Return how many were deleted."""
    limit = (now or datetime.now(timezone.utc)) - timedelta(days=RECOVERY_COPY_DAYS)
    directory = database_path.parent / ".migration-backups"
    copies: dict[tuple[str, str], list[Path]] = {}
    usable = set()
    for path in directory.iterdir() if directory.is_dir() else ():
        match = _RECOVERY_FILE.fullmatch(path.name)
        if match is None:
            continue
        key = (match["time"], match["copy"])
        copies.setdefault(key, []).append(path)
        if path.name == f"{match['copy']}.sqlite":
            usable.add(key)
    newest = max(usable, default=None)
    deleted = 0
    for key, paths in copies.items():
        created = datetime.strptime(key[0], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
        if key == newest or created >= limit:
            continue
        for path in paths:
            path.unlink(missing_ok=True)
        deleted += key in usable
    return deleted


def _create_migration_backup(
    database_path: Path,
    source_version: int,
    target_version: int,
) -> Path:
    backup_dir = database_path.parent / ".migration-backups"
    temporary_path: Path | None = None
    backup_path: Path | None = None
    metadata_path: Path | None = None
    backup_published = False
    metadata_published = False
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        created_at = datetime.now(timezone.utc)
        stamp = created_at.strftime("%Y%m%dT%H%M%S%fZ")
        backup_path = backup_dir / (
            f"hobat_v1-schema-v{source_version}-to-v{target_version}-{stamp}-{uuid.uuid4().hex[:8]}.sqlite"
        )
        metadata_path = backup_path.with_suffix(".json")
        temporary_path = backup_dir / f".{backup_path.name}.partial"
        source = sqlite3.connect(
            f"{database_path.resolve().as_uri()}?mode=ro", timeout=5.0, uri=True
        )
        destination = sqlite3.connect(temporary_path)
        try:
            source.execute("PRAGMA busy_timeout=5000")
            source.backup(destination)
            destination.commit()
        finally:
            destination.close()
            source.close()
        with closing(sqlite3.connect(temporary_path)) as verify, verify:
            integrity = verify.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise sqlite3.DatabaseError("Migration backup integrity check failed")
            if verify.execute("PRAGMA foreign_key_check").fetchall():
                raise sqlite3.DatabaseError(
                    "Migration backup failed foreign-key verification"
                )
            copied_version = _schema_version_from_ledger(verify)
            if copied_version != source_version:
                raise sqlite3.DatabaseError("Migration backup schema metadata changed")
        os.link(temporary_path, backup_path)
        backup_published = True
        temporary_path.unlink()
        if not backup_path.is_file() or backup_path.stat().st_size == 0:
            raise sqlite3.DatabaseError("Published migration backup is missing")
        metadata_temporary = backup_dir / f".{metadata_path.name}.partial"
        metadata = {
            "formatVersion": 1,
            "createdAt": created_at.isoformat(),
            "sourceSchemaVersion": source_version,
            "targetSchemaVersion": target_version,
            "databaseFile": backup_path.name,
            "integrityCheck": "ok",
            "foreignKeyCheck": "ok",
        }
        try:
            metadata_temporary.write_text(
                json.dumps(metadata, sort_keys=True) + "\n", encoding="utf-8"
            )
            os.link(metadata_temporary, metadata_path)
            metadata_published = True
        finally:
            metadata_temporary.unlink(missing_ok=True)
        with closing(sqlite3.connect(
            f"{backup_path.resolve().as_uri()}?mode=ro&immutable=1",
            uri=True,
        )) as published, published:
            integrity = published.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise sqlite3.DatabaseError(
                    "Published migration backup failed integrity verification"
                )
            if published.execute("PRAGMA foreign_key_check").fetchall():
                raise sqlite3.DatabaseError(
                    "Published migration backup failed foreign-key verification"
                )
            if _schema_version_from_ledger(published) != source_version:
                raise sqlite3.DatabaseError(
                    "Published migration backup schema metadata changed"
                )
        published_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if published_metadata != metadata:
            raise sqlite3.DatabaseError(
                "Published migration backup metadata failed verification"
            )
        return backup_path
    except Exception as exc:
        if metadata_published and metadata_path is not None:
            metadata_path.unlink(missing_ok=True)
        if backup_published and backup_path is not None:
            backup_path.unlink(missing_ok=True)
        if temporary_path is not None:
            for suffix in ("", "-wal", "-shm", "-journal"):
                candidate = Path(f"{temporary_path}{suffix}")
                if candidate.exists():
                    candidate.unlink()
        if isinstance(exc, HealthStoreMigrationError):
            message = str(exc)
        else:
            message = f"Could not create verified health migration backup: {exc}"
        raise HealthStoreMigrationError("backup-failed", message) from exc


def _run_schema_migrations(
    connection: sqlite3.Connection, database_path: Path,
) -> Path | None:
    before = _migration_plan(connection)
    if not before["migrations"]:
        return None
    connection.execute("PRAGMA foreign_keys=OFF")
    backup_path: Path | None = None
    try:
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise HealthStoreMigrationError(
                "migration-busy",
                "Health store is busy; wait for writers to finish and retry",
            ) from exc
        locked = _migration_plan(connection)
        if not locked["migrations"]:
            # Another process upgraded the database while this one waited.
            return None
        if locked["sourceSchemaVersion"] != before["sourceSchemaVersion"]:
            raise HealthStoreMigrationError(
                "schema-invalid", "Health schema changed while waiting for its writer lock"
            )
        if locked["backupRequired"]:
            _require_free_space(connection, database_path)
            backup_path = _create_migration_backup(
                database_path,
                locked["sourceSchemaVersion"],
                locked["targetSchemaVersion"],
            )
        apply_registered_schema_migrations(
            connection,
            expected_source_version=locked["sourceSchemaVersion"],
            recovery_copy=backup_path,
        )
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise HealthStoreMigrationError(
                "postcheck-failed",
                "Health schema migration left invalid foreign keys",
            )
        connection.commit()
        return backup_path
    except Exception as exc:
        if connection.in_transaction:
            connection.rollback()
            if backup_path is not None:
                # The database is unchanged, and nightly retries must not fill the disk.
                backup_path.with_suffix(".json").unlink(missing_ok=True)
                backup_path.unlink(missing_ok=True)
                backup_path = None
        if isinstance(exc, HealthStoreMigrationError):
            if backup_path is not None and exc.recovery_backup_path is None:
                exc.recovery_backup_path = str(backup_path)
            raise
        if isinstance(exc, sqlite3.OperationalError) and (
            "locked" in str(exc).lower() or "busy" in str(exc).lower()
        ):
            raise HealthStoreMigrationError(
                "migration-busy",
                "Health store is busy; wait for writers to finish and retry",
                recovery_backup_path=str(backup_path) if backup_path else None,
            ) from exc
        raise HealthStoreMigrationError(
            "migration-failed",
            "Health schema migration failed",
            recovery_backup_path=str(backup_path) if backup_path else None,
        ) from exc
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.execute("PRAGMA foreign_keys=ON")


def _database_has_user_tables(connection: sqlite3.Connection) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' LIMIT 1"
    ).fetchone() is not None


def _connect_for_upgrade(database_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        f"{database_path.resolve().as_uri()}?mode=rwc", timeout=5.0, uri=True,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


def initialize_health_store(database_path: Path) -> None:
    """Create the health tables, or upgrade an older database."""
    with closing(_connect_for_upgrade(database_path)) as connection:
        if _database_has_user_tables(connection):
            _run_schema_migrations(connection, database_path)
        else:
            connection.execute("BEGIN IMMEDIATE")
            try:
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.executemany(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, CURRENT_TIMESTAMP)",
                    ((version,) for version in range(2, SCHEMA_VERSION + 1)),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        connection.execute("PRAGMA journal_mode=WAL")


def inspect_health_schema_migrations(database_path: Path) -> dict:
    report = {
        "schemaVersion": 1,
        "operation": "check",
        "outcome": "no-store",
        "sourceSchemaVersion": None,
        "targetSchemaVersion": SCHEMA_VERSION,
        "migrations": [],
        "backupRequired": False,
        "backupVerified": False,
        "errorCategory": None,
    }

    def record_readable_source_version() -> None:
        try:
            connection = sqlite3.connect(
                f"{database_path.resolve().as_uri()}?mode=ro",
                timeout=5.0,
                uri=True,
            )
            try:
                if _table_exists(connection, "schema_migrations"):
                    row = connection.execute(
                        "SELECT MAX(version) FROM schema_migrations"
                    ).fetchone()
                    report["sourceSchemaVersion"] = int(row[0]) if row[0] is not None else None
            finally:
                connection.close()
        except (sqlite3.DatabaseError, OSError, TypeError, ValueError):
            return

    if not database_path.is_file():
        return report
    try:
        connection = sqlite3.connect(
            f"{database_path.resolve().as_uri()}?mode=ro",
            timeout=5.0,
            uri=True,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        try:
            if not _database_has_user_tables(connection):
                return report
            plan = _migration_plan(connection)
        finally:
            connection.close()
        report.update(plan)
        report["outcome"] = "pending" if plan["migrations"] else "current"
    except HealthStoreFutureSchemaError as exc:
        report.update(outcome="refused", errorCategory="future-schema", message=str(exc))
        record_readable_source_version()
    except HealthStoreMigrationError as exc:
        report.update(outcome="refused", errorCategory=exc.category, message=str(exc))
        record_readable_source_version()
    except (sqlite3.DatabaseError, OSError) as exc:
        report.update(
            outcome="refused",
            errorCategory="schema-invalid",
            message=f"Health schema cannot be read: {exc}",
        )
        record_readable_source_version()
    return report


def apply_health_schema_migrations(database_path: Path) -> dict:
    """Upgrade the database if needed, then tidy up old recovery copies."""
    report = inspect_health_schema_migrations(database_path)
    report["operation"] = "apply"
    if report["outcome"] == "no-store":
        report["outcome"] = "no-op"
        return report
    if report["outcome"] == "refused":
        return report
    try:
        with closing(_connect_for_upgrade(database_path)) as connection:
            if report["outcome"] == "pending":
                connection.execute(f"PRAGMA busy_timeout={UPGRADE_WAIT_SECONDS * 1000}")
                backup_path = _run_schema_migrations(connection, database_path)
                connection.execute("PRAGMA journal_mode=WAL")
                report["outcome"] = "applied" if backup_path else "current"
                report["backupVerified"] = backup_path is not None
                report["backupPath"] = str(backup_path) if backup_path else None
            free = _file_bytes(connection, "freelist_count")
            report["repackRecommended"] = (
                free >= MIN_REPACK_BYTES and 2 * free > _file_bytes(connection)
            )
    except HealthStoreFutureSchemaError as exc:
        report.update(outcome="refused", errorCategory="future-schema", message=str(exc))
    except HealthStoreMigrationError as exc:
        report.update(outcome="refused", errorCategory=exc.category, message=str(exc))
        report["backupVerified"] = exc.recovery_backup_path is not None
        report["backupPath"] = exc.recovery_backup_path
    except (sqlite3.DatabaseError, OSError) as exc:
        report.update(
            outcome="refused", errorCategory="migration-failed",
            message=f"Health schema migration failed: {exc}",
        )
    else:
        try:
            report["recoveryCopiesDeleted"] = prune_recovery_copies(database_path)
        except OSError as exc:
            # The upgrade itself is done, so an undeletable old copy is not a failure.
            report["message"] = f"Old recovery copies could not be deleted: {exc}"
    return report
