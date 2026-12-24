"""Historical SQLite schema fixtures for health-store migration coverage."""

from __future__ import annotations

import sqlite3
import os
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import td_health_schema
from td_health_observation_store import HealthStoreMigrationError
from td_health_schema import SCHEMA_VERSION, _V4_TABLES
from td_health_sqlite import SQLiteHealthStore

LAST_OLD_VERSION = 12
NETWORK = "extpan:78b9775b001c1cbe"

# The tables as versions 2 and 7 created them.
_SCHEMA_V2 = """
CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
CREATE TABLE observations (
    observation_id TEXT PRIMARY KEY, datasource_id TEXT NOT NULL,
    dataset_id TEXT NOT NULL, network_id TEXT NOT NULL, network_name TEXT,
    observed_at TEXT NOT NULL, ingested_at TEXT NOT NULL,
    completeness TEXT NOT NULL CHECK (completeness IN ('complete','degraded','partial')),
    source_set_digest TEXT NOT NULL
);
CREATE INDEX idx_observations_network_time
    ON observations(network_id, observed_at DESC);
CREATE TABLE observation_sources (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    filename TEXT NOT NULL, digest TEXT NOT NULL, kind TEXT NOT NULL,
    state TEXT NOT NULL, PRIMARY KEY (observation_id, filename)
);
CREATE TABLE devices (device_id TEXT PRIMARY KEY, ext_address TEXT NOT NULL UNIQUE);
CREATE TABLE device_samples (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    role TEXT, state TEXT, is_border_router INTEGER NOT NULL,
    source_files_json TEXT NOT NULL, PRIMARY KEY (observation_id, device_id)
);
CREATE TABLE relationships (
    relationship_id TEXT PRIMARY KEY,
    from_device_id TEXT NOT NULL REFERENCES devices(device_id),
    to_device_id TEXT NOT NULL REFERENCES devices(device_id)
);
CREATE TABLE relationship_samples (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    relationship_id TEXT NOT NULL REFERENCES relationships(relationship_id),
    relationship_type TEXT NOT NULL, link_quality_in INTEGER, link_quality_out INTEGER,
    average_rssi REAL, last_rssi REAL, link_margin REAL, frame_error_rate REAL,
    message_error_rate REAL, reporter_device_id TEXT REFERENCES devices(device_id),
    source_files_json TEXT NOT NULL, PRIMARY KEY (observation_id, relationship_id)
);
CREATE TABLE metric_samples (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    metric TEXT NOT NULL, value REAL NOT NULL, unit TEXT NOT NULL,
    denominator REAL, source_file TEXT NOT NULL,
    PRIMARY KEY (observation_id, device_id, metric, source_file)
);
CREATE TABLE assessments (
    assessment_id TEXT PRIMARY KEY,
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    policy_version TEXT NOT NULL, policy_digest TEXT NOT NULL, status TEXT NOT NULL,
    confidence TEXT NOT NULL, coverage_json TEXT NOT NULL, assessed_at TEXT NOT NULL,
    UNIQUE (observation_id, policy_digest)
);
CREATE TABLE findings (
    assessment_id TEXT NOT NULL REFERENCES assessments(assessment_id) ON DELETE CASCADE,
    finding_id TEXT NOT NULL, rule_id TEXT NOT NULL, status TEXT NOT NULL,
    scope TEXT NOT NULL, rank INTEGER NOT NULL, title TEXT NOT NULL,
    summary TEXT NOT NULL, why_it_matters TEXT NOT NULL, evidence_json TEXT NOT NULL,
    confidence TEXT NOT NULL, action TEXT NOT NULL, verify TEXT NOT NULL,
    source_files_json TEXT NOT NULL, device_ids_json TEXT NOT NULL,
    relationship_ids_json TEXT NOT NULL, PRIMARY KEY (assessment_id, finding_id)
);
CREATE TABLE current_assessments (
    network_id TEXT NOT NULL, dataset_id TEXT NOT NULL,
    assessment_id TEXT NOT NULL REFERENCES assessments(assessment_id) ON DELETE CASCADE,
    PRIMARY KEY (network_id, dataset_id)
);
CREATE TABLE expected_devices (
    network_id TEXT NOT NULL, device_id TEXT NOT NULL, label TEXT,
    roster_state TEXT NOT NULL DEFAULT 'expected',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (network_id, device_id)
);
"""


_SCHEMA_V7 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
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
CREATE INDEX IF NOT EXISTS idx_observations_network_time
    ON observations(network_id, observed_at DESC);
CREATE TABLE IF NOT EXISTS observation_sources (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    digest TEXT NOT NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY (observation_id, filename)
);
CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    ext_address TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS device_samples (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    role TEXT,
    state TEXT,
    is_border_router INTEGER NOT NULL,
    source_files_json TEXT NOT NULL,
    PRIMARY KEY (observation_id, device_id)
);
CREATE TABLE IF NOT EXISTS relationships (
    relationship_id TEXT PRIMARY KEY,
    from_device_id TEXT NOT NULL REFERENCES devices(device_id),
    to_device_id TEXT NOT NULL REFERENCES devices(device_id)
);
CREATE TABLE IF NOT EXISTS relationship_samples (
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
    PRIMARY KEY (observation_id, relationship_id)
);
CREATE TABLE IF NOT EXISTS metric_samples (
    observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
    device_id TEXT NOT NULL REFERENCES devices(device_id),
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT NOT NULL,
    denominator REAL,
    source_file TEXT NOT NULL,
    PRIMARY KEY (observation_id, device_id, metric, source_file)
);
CREATE TABLE IF NOT EXISTS assessments (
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
    roster_context_digest TEXT NOT NULL DEFAULT 'legacy-unknown',
    network_roster_revision INTEGER NOT NULL DEFAULT 0,
    presence_input_digest TEXT NOT NULL DEFAULT 'legacy-unknown',
    reproduction_context_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (observation_id, policy_digest, roster_context_digest)
);
CREATE TABLE IF NOT EXISTS findings (
    assessment_id TEXT NOT NULL REFERENCES assessments(assessment_id) ON DELETE CASCADE,
    finding_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    status TEXT NOT NULL,
    scope TEXT NOT NULL,
    rank INTEGER NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    why_it_matters TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    confidence TEXT NOT NULL,
    action TEXT NOT NULL,
    verify TEXT NOT NULL,
    source_files_json TEXT NOT NULL,
    device_ids_json TEXT NOT NULL,
    relationship_ids_json TEXT NOT NULL,
    PRIMARY KEY (assessment_id, finding_id)
);
CREATE TABLE IF NOT EXISTS current_assessments (
    network_id TEXT NOT NULL,
    dataset_id TEXT NOT NULL,
    assessment_id TEXT NOT NULL REFERENCES assessments(assessment_id) ON DELETE CASCADE,
    PRIMARY KEY (network_id, dataset_id)
);
CREATE TABLE IF NOT EXISTS expected_devices (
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
CREATE TABLE IF NOT EXISTS network_roster_revisions (
    network_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS roster_lifecycle_events (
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
CREATE INDEX IF NOT EXISTS idx_roster_lifecycle_network_device
    ON roster_lifecycle_events(network_id, device_id, occurred_at);
CREATE TABLE IF NOT EXISTS roster_mutation_receipts (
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
"""


def test_migration_backup_closes_verification_connections(tmp_path, monkeypatch):
    path = tmp_path / "source.db"
    _create_schema_fixture(path, 3)
    connect = sqlite3.connect
    connections = []

    def track(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", track)
    try:
        backup = td_health_schema._create_migration_backup(path, 3, SCHEMA_VERSION)
        assert backup.is_file()
        assert len(connections) == 4
        for connection in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connection.execute("SELECT 1")
    finally:
        for connection in connections:
            connection.close()


def _create_schema_fixture(path, version: int) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.executescript(_SCHEMA_V2 if version <= 2 else _SCHEMA_V7)

        if version < 3:
            assessment_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(assessments)")
            }
            for column in ("evaluator_version", "profile_id"):
                if column in assessment_columns:
                    connection.execute(f"ALTER TABLE assessments DROP COLUMN {column}")

        if version >= 4:
            for table, column, definition in (
                ("assessments", "sample_contract_version", "TEXT NOT NULL DEFAULT 'legacy-unknown'"),
                ("assessments", "health_policy_digest", "TEXT"),
                ("metric_samples", "metric_kind", "TEXT NOT NULL DEFAULT 'legacy-unknown'"),
                ("metric_samples", "denominator_kind", "TEXT NOT NULL DEFAULT 'legacy-unknown'"),
                ("observation_sources", "source_observed_at", "TEXT"),
                ("relationship_samples", "queued_message_count", "REAL"),
            ):
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            for statement in _V4_TABLES:
                connection.execute(statement)

        if version < 5:
            expected_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(expected_devices)")
            }
            for column in ("revision", "reason", "expected_since", "change_source"):
                if column in expected_columns:
                    connection.execute(f"ALTER TABLE expected_devices DROP COLUMN {column}")
            for table in (
                "network_roster_revisions",
                "roster_lifecycle_events",
                "roster_mutation_receipts",
            ):
                if connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone():
                    connection.execute(f"DROP TABLE {table}")

        if version < 6:
            assessment_columns = [
                (row[1], row[2], row[3], row[4], row[5])
                for row in connection.execute("PRAGMA table_info(assessments)")
                if row[1] not in {
                    "roster_context_digest",
                    "network_roster_revision",
                    "presence_input_digest",
                    "reproduction_context_json",
                }
            ]
            declarations = []
            for name, kind, not_null, default, primary_key in assessment_columns:
                parts = [name, kind]
                if not_null:
                    parts.append("NOT NULL")
                if default is not None:
                    parts.extend(("DEFAULT", str(default)))
                if primary_key:
                    parts.append("PRIMARY KEY")
                declarations.append(" ".join(parts))
            declarations.append(
                "UNIQUE (observation_id, policy_digest)"
            )
            connection.execute(
                "CREATE TABLE assessments_legacy ("
                + ", ".join(declarations)
                + ", FOREIGN KEY(observation_id) REFERENCES observations(observation_id) ON DELETE CASCADE)"
            )
            connection.execute("DROP TABLE assessments")
            connection.execute("ALTER TABLE assessments_legacy RENAME TO assessments")

        if 5 <= version < 7 and connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='roster_mutation_receipts'"
        ).fetchone():
            connection.execute("ALTER TABLE roster_mutation_receipts DROP COLUMN device_id")

        if version >= 7:
            connection.execute(
                "CREATE INDEX idx_roster_receipts_network_device "
                "ON roster_mutation_receipts(network_id, device_id)"
            )

        if version >= 8:
            connection.row_factory = sqlite3.Row
            td_health_schema._migration_v8(connection)
            connection.row_factory = None

        if version >= 9:
            td_health_schema._migration_v9(connection)
        if version >= 10:
            td_health_schema._migration_v10(connection)
        if version >= 11:
            td_health_schema._migration_v11(connection)
        if version >= 12:
            td_health_schema._migration_v12(connection)

        connection.execute("DELETE FROM schema_migrations")
        if version == 1:
            connection.execute(
                "INSERT INTO schema_migrations VALUES (1, CURRENT_TIMESTAMP)"
            )
        else:
            connection.executemany(
                "INSERT INTO schema_migrations VALUES (?, CURRENT_TIMESTAMP)",
                ((item,) for item in range(2, version + 1)),
            )

        assessment_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(assessments)")
        }
        values = {
            "assessment_id": "'assessment-fixture'",
            "observation_id": "'observation-fixture'",
            "policy_version": "'legacy'",
            "policy_digest": "'fixture-policy'",
            "status": "'healthy'" if version == 1 else "'strong'",
            "confidence": "'high'",
            "coverage_json": "'{}'",
            "assessed_at": "'2026-10-01T00:00:00+00:00'",
        }
        for column in (
            "evaluator_version",
            "profile_id",
            "sample_contract_version",
            "health_policy_digest",
            "roster_context_digest",
            "network_roster_revision",
            "presence_input_digest",
            "reproduction_context_json",
        ):
            if column in assessment_columns:
                values[column] = (
                    "0" if column == "network_roster_revision" else
                    "NULL" if column == "health_policy_digest" else
                    "'{}'" if column == "reproduction_context_json" else
                    "'legacy-unknown'"
                )
        names = ", ".join(values)
        literals = ", ".join(values.values())
        connection.execute(
            f"INSERT INTO assessments ({names}) VALUES ({literals})"
        )
        connection.execute(
            """INSERT INTO observations VALUES
               ('observation-fixture', 'multi-source', 'multi_source_unified',
                'extpan:78b9775b001c1cbe', NULL, '2026-10-01T00:00:00+00:00',
                '2026-10-01T00:00:00+00:00', 'complete', 'fixture-digest')"""
        )
        if version >= 8:
            connection.execute(
                """INSERT INTO health_assessment_preferences
                   (observation_id, assessment_id, selection_basis_assessment_id,
                    origin, migration_id)
                   VALUES ('observation-fixture', 'assessment-fixture',
                           'assessment-fixture', 'native', NULL)"""
            )


def _schema_layout(connection: sqlite3.Connection) -> dict[str, tuple]:
    tables = [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    layout = {}
    for table in tables:
        escaped_table = table.replace('"', '""')
        columns = tuple(
            sorted(
                tuple(row[index] for index in (1, 2, 3, 4, 5))
                for row in connection.execute(
                    f'PRAGMA table_info("{escaped_table}")'
                )
            )
        )
        foreign_keys = tuple(
            sorted(
                tuple(row[index] for index in (2, 3, 4, 5, 6, 7))
                for row in connection.execute(
                    f'PRAGMA foreign_key_list("{escaped_table}")'
                )
            )
        )
        indexes = []
        for index in connection.execute(f'PRAGMA index_list("{escaped_table}")'):
            escaped_index = index[1].replace('"', '""')
            index_columns = tuple(
                row[2]
                for row in connection.execute(
                    f'PRAGMA index_info("{escaped_index}")'
                )
            )
            indexes.append((index[1], bool(index[2]), index_columns))
        layout[table] = columns, foreign_keys, tuple(sorted(indexes))
    return layout


@pytest.mark.parametrize("version", range(1, LAST_OLD_VERSION + 1))
def test_historical_schema_fixture_has_version_specific_layout(tmp_path, version) -> None:
    path = tmp_path / f"schema-v{version}.db"
    _create_schema_fixture(path, version)

    with closing(sqlite3.connect(path)) as connection, connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(assessments)")
        }
        ledger = [
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        ]
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert connection.execute(
            "SELECT assessment_id, status FROM assessments"
        ).fetchone() == (
            "assessment-fixture",
            "healthy" if version == 1 else "strong",
        )
        assert ("evaluator_version" in columns) is (version >= 3)
        assert ("sample_contract_version" in columns) is (version >= 4)
        assert ("roster_context_digest" in columns) is (version >= 6)
        assert {
            "device_fact_samples",
            "device_last_known",
            "device_identity_conflicts",
            "comparisons",
            "comparison_items",
        } <= tables if version >= 4 else not (
            tables & {
                "device_fact_samples",
                "device_last_known",
                "device_identity_conflicts",
                "comparisons",
                "comparison_items",
            }
        )
        expected_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(expected_devices)")
        }
        assert {
            "revision", "reason", "expected_since", "change_source"
        } <= expected_columns if version >= 5 else not (
            expected_columns & {"revision", "reason", "expected_since", "change_source"}
        )
        assert ("network_roster_revisions" in tables) is (version >= 5)
        assert ("health_assessment_preferences" in tables) is (version >= 8)
        comparison_columns = {
            row[1] for row in connection.execute(
                "PRAGMA table_info(comparison_items)"
            )
        } if version >= 4 else set()
        assert ("relationship_type" in comparison_columns) is (version >= 9)
        assessment_unique_shapes = {
            tuple(
                row[2]
                for row in connection.execute(f"PRAGMA index_info('{index[1]}')")
            )
            for index in connection.execute("PRAGMA index_list(assessments)")
            if index[2]
        }
        assert (
            ("observation_id", "policy_digest", "roster_context_digest")
            in assessment_unique_shapes
        ) is (version >= 6)
        assert (
            ("observation_id", "policy_digest") in assessment_unique_shapes
        ) is (version < 6)
        receipt_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(roster_mutation_receipts)")
        } if version >= 5 else set()
        assert ("device_id" in receipt_columns) is (version >= 7)
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' "
                "AND name='idx_roster_receipts_network_device'"
            ).fetchone() is not None
        ) is (version >= 7)
        assert ledger == (
            [1] if version == 1 else list(range(2, version + 1))
        )


@pytest.mark.parametrize("version", range(1, LAST_OLD_VERSION + 1))
def test_historical_schema_upgrades_to_current_with_rows_preserved(tmp_path, version) -> None:
    path = tmp_path / f"upgrade-v{version}.db"
    _create_schema_fixture(path, version)

    SQLiteHealthStore(path)

    with closing(sqlite3.connect(path)) as connection, connection:
        expected_ledger = (
            list(range(1, SCHEMA_VERSION + 1))
            if version == 1
            else list(range(2, SCHEMA_VERSION + 1))
        )
        assert connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall() == [(item,) for item in expected_ledger]
        assert not td_health_schema._table_exists(connection, "assessments")
        assert connection.execute(
            "SELECT observation_id, network_id FROM observations"
        ).fetchone() == (
            "observation-fixture",
            "extpan:78b9775b001c1cbe",
        )
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        fresh_path = tmp_path / "fresh.db"
        SQLiteHealthStore(fresh_path)
        with closing(sqlite3.connect(fresh_path)) as fresh:
            upgraded, created = _schema_layout(connection), _schema_layout(fresh)
        # Two unused columns stay in upgraded databases, because older SQLite cannot drop them.
        columns, *rest = upgraded["metric_samples"]
        upgraded["metric_samples"] = (
            tuple(column for column in columns if column[0] not in {"metric_kind", "denominator_kind"}),
            *rest,
        )
        assert upgraded == created


def test_schema_validation_quotes_database_index_names(tmp_path) -> None:
    path = tmp_path / "quoted-index.db"
    SQLiteHealthStore(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            'CREATE UNIQUE INDEX "odd; DROP TABLE observations; --" '
            "ON observations(completeness, source_set_digest)"
        )
        assert ("completeness", "source_set_digest") in td_health_schema._index_columns(
            connection, "observations"
        )
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='observations'"
        ).fetchone() is not None


def test_migration_failure_rolls_back_schema_data_and_ledger_then_retry_succeeds(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "retry.db"
    _create_schema_fixture(path, 3)
    with closing(sqlite3.connect(path)) as connection, connection:
        before_objects = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        before_ledger = connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()
        before_assessments = connection.execute(
            "SELECT * FROM assessments"
        ).fetchall()

    original_registry = td_health_schema.SCHEMA_MIGRATIONS
    original_v4 = next(
        migration for migration in original_registry
        if migration.to_version == 4
    )

    def fail_after_v4(connection):
        original_v4.apply(connection)
        raise RuntimeError("injected after schema v4 DDL")

    monkeypatch.setattr(
        td_health_schema,
        "SCHEMA_MIGRATIONS",
        tuple(
            replace(migration, apply=fail_after_v4)
            if migration.to_version == 4
            else migration
            for migration in original_registry
        ),
    )
    with pytest.raises(HealthStoreMigrationError) as error:
        SQLiteHealthStore(path)
    assert error.value.category == "migration-failed"

    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall() == before_objects
        assert connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall() == before_ledger
        assert connection.execute("SELECT * FROM assessments").fetchall() == before_assessments
    # Nothing changed, so a retry every night must not leave a copy each time.
    assert not list((tmp_path / ".migration-backups").iterdir())

    monkeypatch.setattr(
        td_health_schema, "SCHEMA_MIGRATIONS", original_registry
    )
    SQLiteHealthStore(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone() == (SCHEMA_VERSION,)


@pytest.mark.parametrize("target", [9, 10, 13])
def test_schema_failure_rolls_back_ddl_and_ledger_then_retry_succeeds(
    tmp_path, monkeypatch, target,
) -> None:
    path = tmp_path / f"retry-v{target}.db"
    _create_schema_fixture(path, target - 1)
    with closing(sqlite3.connect(path)) as connection, connection:
        before_objects = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        before_ledger = connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()

    original_registry = td_health_schema.SCHEMA_MIGRATIONS
    original_v9 = next(
        migration for migration in original_registry
        if migration.to_version == target
    )

    def fail_after_v9(connection):
        original_v9.apply(connection)
        raise RuntimeError("injected after schema v9 DDL")

    monkeypatch.setattr(
        td_health_schema,
        "SCHEMA_MIGRATIONS",
        tuple(
            replace(migration, apply=fail_after_v9)
            if migration.to_version == target
            else migration
            for migration in original_registry
        ),
    )
    with pytest.raises(HealthStoreMigrationError) as error:
        SQLiteHealthStore(path)
    assert error.value.category == "migration-failed"
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall() == before_objects
        assert connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall() == before_ledger
        assert ("relationship_type" in {
            row[1] for row in connection.execute(
                "PRAGMA table_info(comparison_items)"
            )
        }) is (target >= 10)
    monkeypatch.setattr(
        td_health_schema, "SCHEMA_MIGRATIONS", original_registry
    )
    SQLiteHealthStore(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone() == (SCHEMA_VERSION,)


def test_backup_publication_failure_leaves_database_unchanged(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "backup-failure.db"
    _create_schema_fixture(path, 3)
    with closing(sqlite3.connect(path)) as connection, connection:
        before_objects = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        before_ledger = connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()
    def fail_link(*_args):
        raise OSError("injected publication failure")

    monkeypatch.setattr(td_health_schema.os, "link", fail_link)

    with pytest.raises(HealthStoreMigrationError) as error:
        SQLiteHealthStore(path)

    assert error.value.category == "backup-failed"
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall() == before_objects
        assert connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall() == before_ledger
    recovery_dir = tmp_path / ".migration-backups"
    assert not list(recovery_dir.glob("*.sqlite"))
    assert not list(recovery_dir.glob("*.partial"))


@pytest.mark.parametrize("versions", [(2, 4), (0,), (SCHEMA_VERSION + 1,)])
def test_invalid_ledgers_fail_closed(versions, tmp_path) -> None:
    path = tmp_path / "invalid-ledger.db"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO schema_migrations VALUES (?, CURRENT_TIMESTAMP)",
            ((version,) for version in versions),
        )

    if versions == (SCHEMA_VERSION + 1,):
        error = td_health_schema.HealthStoreFutureSchemaError
    else:
        error = HealthStoreMigrationError
    with pytest.raises(error):
        SQLiteHealthStore(path)


def _paused_migration_process(path, marker, release):
    script = """
import sys
import time
from dataclasses import replace
from pathlib import Path
import td_health_schema as health
registry = health.SCHEMA_MIGRATIONS
def delayed(connection):
    original.apply(connection)
    Path(sys.argv[2]).write_text("ready")
    release = Path(sys.argv[3])
    deadline = time.monotonic() + 30
    while not release.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("migration release was not signaled")
        time.sleep(0.01)
original = next(item for item in registry if item.to_version == 4)
health.SCHEMA_MIGRATIONS = tuple(
    replace(item, apply=delayed) if item.to_version == 4 else item
    for item in registry
)
health.initialize_health_store(Path(sys.argv[1]))
print("migrated", flush=True)
"""
    environment = os.environ.copy()
    source_path = str(Path(__file__).resolve().parents[1] / "src")
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(None, (source_path, environment.get("PYTHONPATH")))
    )
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            str(path),
            str(marker),
            str(release),
        ],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_for_marker(process, marker: Path) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if marker.exists():
            return
        if process.poll() is not None:
            stdout, stderr = process.communicate(timeout=5)
            pytest.fail(f"migration subprocess exited early: {stdout}\n{stderr}")
        time.sleep(0.05)
    pytest.fail("migration subprocess did not reach its DDL marker")


def _stop_migration_process(process) -> None:
    if process.poll() is None:
        process.terminate()
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=5)


def test_wal_reader_stays_available_during_locked_migration(tmp_path) -> None:
    path = tmp_path / "wal-reader.db"
    _create_schema_fixture(path, 3)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA journal_mode=WAL")
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (3,)
        marker = tmp_path / "migration-ready"
        release = tmp_path / "migration-release"
        process = _paused_migration_process(path, marker, release)
        try:
            _wait_for_marker(process, marker)
            assert reader.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone() == (3,)
            release.touch()
            stdout, stderr = process.communicate(timeout=10)
            assert process.returncode == 0, stderr
            assert stdout.strip() == "migrated"
        finally:
            _stop_migration_process(process)
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone() == (SCHEMA_VERSION,)


def test_competing_writer_gets_bounded_migration_busy_error(tmp_path) -> None:
    path = tmp_path / "busy.db"
    _create_schema_fixture(path, 3)
    writer = sqlite3.connect(path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        script = (
            "from pathlib import Path; "
            "from td_health_sqlite import SQLiteHealthStore; "
            "from td_health_observation_store import HealthStoreMigrationError; "
            "import sys; "
            "\ntry: SQLiteHealthStore(Path(sys.argv[1]))"
            "\nexcept HealthStoreMigrationError as error: print(error.category)"
        )
        environment = os.environ.copy()
        source_path = str(Path(__file__).resolve().parents[1] / "src")
        environment["PYTHONPATH"] = os.pathsep.join(
            filter(None, (source_path, environment.get("PYTHONPATH")))
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(path)],
            capture_output=True,
            text=True,
            timeout=10,
            env=environment,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "migration-busy"
    finally:
        writer.rollback()
        writer.close()


def test_upgrade_finished_by_another_process_is_not_a_failure(tmp_path, monkeypatch) -> None:
    path = tmp_path / "shared.db"
    _create_schema_fixture(path, LAST_OLD_VERSION)
    plan, calls = td_health_schema._migration_plan, []

    def upgraded_after_planning(connection):
        result = plan(connection)
        calls.append(result)
        if len(calls) == 2:  # The plan made just before waiting for the write lock.
            td_health_schema.initialize_health_store(path)
        return result

    monkeypatch.setattr(td_health_schema, "_migration_plan", upgraded_after_planning)
    report = td_health_schema.apply_health_schema_migrations(path)
    assert (report["outcome"], report["errorCategory"]) == ("current", None)
    assert len(list((tmp_path / ".migration-backups").glob("*.sqlite"))) == 1


def test_terminated_migration_rolls_back_and_retry_succeeds(tmp_path) -> None:
    path = tmp_path / "interrupted.db"
    _create_schema_fixture(path, 3)
    marker = tmp_path / "migration-ready"
    process = _paused_migration_process(path, marker, tmp_path / "migration-release")
    try:
        _wait_for_marker(process, marker)
        process.terminate()
        stdout, stderr = process.communicate(timeout=10)
    finally:
        _stop_migration_process(process)
    assert "Traceback" not in stderr
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall() == [(2,), (3,)]
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='device_fact_samples'"
        ).fetchone() is None
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert len(list((tmp_path / ".migration-backups").glob("*.sqlite"))) == 1

    SQLiteHealthStore(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone() == (SCHEMA_VERSION,)
    assert len(list((tmp_path / ".migration-backups").glob("*.sqlite"))) == 2


def test_upgrade_fills_in_stored_checks_and_deletes_only_old_results(tmp_path) -> None:
    path = tmp_path / "checks.db"
    _create_schema_fixture(path, 11)
    network, combined = "extpan:78b9775b001c1cbe", "multi_source_unified"
    cli, rest, ha = (
        "td-otbr-cli-networkdiag-fetch-all.json", "td-otbr-restapi-diagnostics-fetch-all.json",
        "td-ha-matter-ws-devices-fetch-all.json",
    )
    time, stale = "2026-10-01T12:00:00+00:00", "2026-09-30T23:00:00+00:00"
    observations = [
        ("both", combined, "degraded"), ("alone", combined, "partial"),
        ("cli", "otbr_cli_unified", "complete"), ("rest", "otbr_restapi_unified", "degraded"),
        ("rest-again", "otbr_restapi_unified", "partial"),
    ]
    sources = [
        ("both", cli, "c1", "valid"), ("both", rest, "r1", "valid"), ("both", ha, "", "missing"),
        ("alone", cli, "c2", "provisional"), ("alone", rest, "", "missing"), ("alone", ha, "h2", "valid"),
        ("cli", cli, "c1", "valid"), ("rest", rest, "r1", "valid"), ("rest-again", rest, "r1", "valid"),
        # A missing file must not match another missing file.
        ("cli", ha, "", "missing"),
    ]
    facts = [
        # device, file, value, rank, source time
        ("a", cli, "7", 3, time), ("a", rest, "8", 3, time),
        ("b", cli, "[7,9]", 3, time), ("b", rest, "8", 3, time),
        ("c", rest, "8", 2, time), ("d", ha, "5", 3, stale), ("e", cli, "[7,9]", 3, time),
    ]
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "INSERT INTO observations VALUES (?, 'source', ?, ?, NULL, ?, ?, ?, 'digest')",
            [(name, dataset, network, time, time, state) for name, dataset, state in observations],
        )
        connection.executemany(
            """INSERT INTO observation_sources(observation_id, filename, digest, kind, state)
               VALUES (?, ?, ?, 'final', ?)""", sources,
        )
        connection.executemany("INSERT INTO devices VALUES (?, ?)", [(name, name) for name in "abcde"])
        connection.executemany(
            """INSERT INTO device_fact_samples(observation_id, device_id, field_key, source_file,
               value_json, value_class, source_rank, source_observed_at)
               VALUES ('both', ?, 'leaderData.partitionId', ?, ?, 'transient', ?, ?)""", facts,
        )
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name<>'schema_migrations'"
        )]
        rows = lambda source, table: source.execute(f"SELECT * FROM {table}").fetchall()
        before = {table: rows(connection, table) for table in tables}

    store = SQLiteHealthStore(path)

    [copy] = (tmp_path / ".migration-backups").glob("*.sqlite")
    with closing(sqlite3.connect(copy)) as connection:
        assert before == {table: rows(connection, table) for table in tables}

    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        checks = {"observation-fixture", "both", "alone"}
        for table in ("observations", "observation_sources"):
            assert rows(connection, table) == [row for row in before[table] if row[0] in checks]
        # Devices "a" to "c" belong to a check. The others were only in deleted rows.
        assert [row[0] for row in rows(connection, "devices")] == ["a", "b", "c"]
        assert not set(td_health_schema._RETIRED_TABLES) & {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        assert connection.execute(
            "SELECT * FROM check_sources WHERE observation_id<>'observation-fixture' "
            "ORDER BY observation_id, source"
        ).fetchall() == [
            ("alone", "ha-matter-ws", "unknown", 1), ("alone", "otbr-cli", "partial", 1),
            ("alone", "otbr-restapi", "missing", 1), ("both", "ha-matter-ws", "missing", 1),
            ("both", "otbr-cli", "complete", 1), ("both", "otbr-restapi", "degraded", 1),
        ]
        # Prefer the first source, skip one that contradicts itself, and ignore an earlier night.
        assert connection.execute("SELECT * FROM check_devices ORDER BY device_id").fetchall() == [
            ("both", "a", 7, None), ("both", "b", 8, None), ("both", "c", 8, None),
        ]
        connection.execute("DELETE FROM observations WHERE observation_id='both'")
        assert connection.execute("SELECT COUNT(*) FROM check_devices").fetchone() == (0,)
    SQLiteHealthStore(path)
    assert store.store_capabilities()["schemaVersion"] == SCHEMA_VERSION


def _add_roster(path) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT INTO devices VALUES ('extaddr:1', '1')")
        for sql in (
            "INSERT INTO expected_devices(network_id, device_id, label) VALUES (?, 'extaddr:1', 'Lamp')",
            "INSERT INTO network_roster_revisions VALUES (?, 4, '2026-10-01')",
            """INSERT INTO roster_lifecycle_events(event_id, network_id, device_id, action, to_state,
               occurred_at, origin, actor, context_assessment_id, device_revision, network_revision)
               VALUES ('event', ?, 'extaddr:1', 'enroll', 'expected', '2026-10-01', 'browser',
               'dashboard', 'assessment-fixture', 1, 4)""",
            """INSERT INTO roster_mutation_receipts(network_id, request_id, request_digest,
               result_revision, response_json, committed_at)
               VALUES (?, 'request', 'digest', 1, '{}', '2026-10-01')""",
            "INSERT INTO roster_eui_aliases VALUES (?, 'extaddr:1', '00', '{}')",
            """INSERT INTO device_last_known VALUES (?, 'extaddr:1', 'eui', '"00"', 'alias', 'file',
               'deleted-observation', '2026-10-01', 'policy', 3, 'high', 'none')""",
        ):
            connection.execute(sql, (NETWORK,))


def _everything(path):
    with closing(sqlite3.connect(path)) as connection:
        return tuple(connection.iterdump())


def test_upgrade_that_would_change_the_roster_is_undone(tmp_path, monkeypatch) -> None:
    path = tmp_path / "roster.db"
    _create_schema_fixture(path, LAST_OLD_VERSION)
    _add_roster(path)
    before = _everything(path)
    original = next(item for item in td_health_schema.SCHEMA_MIGRATIONS if item.to_version == 13)
    with closing(sqlite3.connect(path)) as connection:
        roster = {table: connection.execute(f"SELECT * FROM {table}").fetchall()
                  for table in td_health_schema._ROSTER_TABLES}

    kept_rows, calls = td_health_schema._kept_rows, []

    def lose_a_device(connection):
        if calls:
            connection.execute("DELETE FROM expected_devices")
        calls.append(1)
        return kept_rows(connection)

    monkeypatch.setattr(td_health_schema, "_kept_rows", lose_a_device)
    report = td_health_schema.apply_health_schema_migrations(path)
    assert (report["outcome"], report["errorCategory"]) == ("refused", "postcheck-failed")
    assert (report["backupVerified"], report["backupPath"]) == (False, None)
    assert _everything(path) == before
    monkeypatch.undo()

    assert original.mode == td_health_schema.DELETES_DATA
    assert td_health_schema.apply_health_schema_migrations(path)["outcome"] == "applied"
    with closing(sqlite3.connect(path)) as connection:
        assert roster == {table: connection.execute(f"SELECT * FROM {table}").fetchall()
                          for table in td_health_schema._ROSTER_TABLES}
        assert connection.execute("SELECT device_id FROM devices").fetchall() == [("extaddr:1",)]
    again = td_health_schema.apply_health_schema_migrations(path)
    assert (again["outcome"], again["repackRecommended"]) == ("current", False)


def test_data_is_never_deleted_without_a_recovery_copy_or_enough_space(tmp_path, monkeypatch) -> None:
    path = tmp_path / "guarded.db"
    _create_schema_fixture(path, LAST_OLD_VERSION)
    before = _everything(path)
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        with pytest.raises(HealthStoreMigrationError) as error:
            td_health_schema.apply_registered_schema_migrations(connection)
        assert error.value.category == "backup-failed"
    disk = td_health_schema.shutil.disk_usage(tmp_path)
    monkeypatch.setattr(td_health_schema.shutil, "disk_usage", lambda _path: disk._replace(free=1000))
    report = td_health_schema.apply_health_schema_migrations(path)
    assert (report["outcome"], report["errorCategory"]) == ("refused", "insufficient-space")
    assert not list((tmp_path / ".migration-backups").glob("*"))
    assert _everything(path) == before


def test_old_recovery_copies_are_deleted_but_never_the_newest(tmp_path) -> None:
    now = datetime(2026, 12, 24, tzinfo=timezone.utc)
    directory = tmp_path / ".migration-backups"
    directory.mkdir()

    def add(days, *suffixes):
        stem = (f"hobat_v1-schema-v8-to-v9-{(now - timedelta(days=days)):%Y%m%dT%H%M%S%f}Z-"
                f"{days:08x}")
        for suffix in suffixes:
            (directory / suffix.format(stem)).write_text("x")
        return {suffix.format(stem) for suffix in suffixes}

    copy = ("{}.sqlite", "{}.json", "{}.sqlite-wal", ".{}.sqlite.partial-shm")
    add(90, *copy)
    # What an interrupted upgrade leaves behind is not a usable copy.
    add(40, ".{}.sqlite.partial")
    newest = add(50, *copy)
    (directory / "my-own-notes.sqlite").write_text("x")
    names = lambda: {path.name for path in directory.iterdir()}
    assert td_health_schema.prune_recovery_copies(tmp_path / "hobat_v1.db", now=now) == 1
    assert names() == newest | {"my-own-notes.sqlite"}
    recent = add(29, *copy)
    assert td_health_schema.prune_recovery_copies(tmp_path / "hobat_v1.db", now=now) == 1
    assert names() == recent | {"my-own-notes.sqlite"}
