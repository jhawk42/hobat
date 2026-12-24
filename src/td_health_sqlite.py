"""Atomic SQLite backend for Thread health observations."""

from __future__ import annotations

import json
import base64
import hashlib
import math
import os
import sqlite3
import uuid
from contextlib import ExitStack, closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Iterator, Mapping

from td_const import (
    OTBR_CLI_MESHDIAG_ROUTER_CHILDTABLES_FILENAME,
    OTBR_CLI_MESHDIAG_ROUTER_NEIGHBORTABLES_FILENAME,
    OTBR_CLI_MESHDIAG_TOPOLOGY_FILENAME,
    OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
    OTBR_CLI_THREAD_NETWORK_INFO_FILENAME,
    OTBR_RESTAPI_DATASET_ACTIVE_FILENAME,
    OTBR_RESTAPI_DEVICES_FETCH_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_OUTCOME_FILENAME,
    OTBR_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL_FILENAME,
    OTBR_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL_OUTCOME_FILENAME,
)
from td_health_comparison import (
    COMPARISON_INTERVALS, COMPARISON_VERSION, METRIC_CATALOG, ROUTE64_SAMPLE_CONTRACT_VERSION,
    ComparisonItem, ComparisonInterval, ComparisonPolicy, UnsupportedSourceContractError,
    comparison_id, compare_interval, derive_comparison, resolve_interval_candidate, source_roles_for_dataset,
    source_signature,
)
from td_health_manifest import (
    HealthDataset, HealthManifest, RETIRED_HEALTH_RESULT_DATASET_IDS, load_health_manifest,
)
from td_dataset_catalog import RETIRED_HEALTH_DATASET_IDS
from td_health_observation_model import (
    Assessment, Completeness, Confidence, DeviceSample, HealthStatus, MetricSample,
    EvaluationInputDomain, EvaluationInputState, EvaluationInputs, Finding,
    FindingRank, FindingScope, Observation, RelationshipSample, SourceEvidence,
    device_id_from_ext_address,
)
from td_health_observation_store import (
    MAX_OBSERVATIONS,
    HealthStoreFutureSchemaError,
    HealthStoreMigrationError,
    PurgeResult,
    StoreResult,
)
from td_health_roster import RosterFact, compatible_last_known_policy
from td_health_preparation import (
    Preparation, PreparationCorruptionError, VERSION as PREPARATION_VERSION,
    OBSERVATION_COLUMNS, PAIR_COLUMNS, canonical as preparation_canonical,
    STATIC_ITEM_KINDS, digest as preparation_digest, migrate as _migration_v10,
)

if TYPE_CHECKING:
    from td_health_manifest_history import ContractCandidate, ManifestHistoryResolver
    from td_health_unified import _PreparedContract


SCHEMA_VERSION = 11
_PURGE_TABLES = (
    "health_observation_preparation",
    "health_pair_preparation",
    "observations",
    "observation_sources",
    "device_samples",
    "relationship_samples",
    "metric_samples",
    "assessments",
    "findings",
    "current_assessments",
    "devices",
    "relationships",
    "expected_devices",
    "network_roster_revisions",
    "roster_lifecycle_events",
    "roster_mutation_receipts",
    "comparisons",
    "comparison_items",
    "health_assessment_preferences",
    "health_assessment_upgrades",
    "health_history_migrations",
    "device_fact_samples",
    "device_last_known",
    "device_identity_conflicts",
)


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


_SCHEMA = """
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


class StaleRosterContextError(RuntimeError):
    """Raised when an assessment was evaluated against an obsolete roster revision."""


class ReassessmentBaselineUnavailable(ValueError):
    """Raised when retained evidence cannot reproduce a stored assessment."""


def _context_device_references(context_json: str) -> frozenset[str]:
    try:
        context = json.loads(context_json)
    except (TypeError, json.JSONDecodeError) as exc:
        raise sqlite3.DatabaseError(
            "Stored assessment context is invalid during device purge"
        ) from exc
    if not isinstance(context, dict):
        raise sqlite3.DatabaseError(
            "Stored assessment context is invalid during device purge"
        )
    references: set[str] = set()

    def add_id_list(value: object, description: str) -> None:
        if not isinstance(value, list) or not all(
            isinstance(device_id, str) and device_id
            for device_id in value
        ):
            raise sqlite3.DatabaseError(
                f"Stored {description} is invalid during device purge"
            )
        references.update(value)

    def add_absence_map(value: object, description: str) -> None:
        if not isinstance(value, dict) or not all(
            isinstance(device_id, str)
            and device_id
            and type(count) is int
            and count >= 0
            for device_id, count in value.items()
        ):
            raise sqlite3.DatabaseError(
                f"Stored {description} is invalid during device purge"
            )
        references.update(value)

    def add_roster_context(value: object, description: str) -> None:
        if not isinstance(value, dict):
            raise sqlite3.DatabaseError(
                f"Stored {description} is invalid during device purge"
            )
        records = value.get("records", [])
        if not isinstance(records, list):
            raise sqlite3.DatabaseError(
                f"Stored {description} is invalid during device purge"
            )
        for record in records:
            if not isinstance(record, dict):
                raise sqlite3.DatabaseError(
                    f"Stored {description} is invalid during device purge"
                )
            device_id = record.get("deviceId")
            if not isinstance(device_id, str) or not device_id:
                raise sqlite3.DatabaseError(
                    f"Stored {description} is invalid during device purge"
                )
            references.add(device_id)

    def add_address_map(value: object, description: str) -> None:
        if not isinstance(value, dict) or not all(
            isinstance(device_id, str)
            and device_id
            and isinstance(addresses, list)
            and all(isinstance(address, str) for address in addresses)
            for device_id, addresses in value.items()
        ):
            raise sqlite3.DatabaseError(
                f"Stored {description} is invalid during device purge"
            )
        references.update(value)

    for key in ("expectedDeviceIds",):
        if key in context:
            add_id_list(context[key], "expected-device context")
    if "priorCompleteAbsences" in context:
        add_absence_map(
            context["priorCompleteAbsences"], "absence-history context"
        )
    if "rosterContext" in context:
        add_roster_context(context["rosterContext"], "roster context")
    presence = context.get("presenceInputs")
    if presence is not None:
        if not isinstance(presence, dict):
            raise sqlite3.DatabaseError(
                "Stored presence context is invalid during device purge"
            )
        for key in ("observedDeviceIds", "expectedDeviceIds"):
            if key in presence:
                add_id_list(presence[key], "presence-device context")
    evaluation_inputs = context.get("evaluationInputs")
    if evaluation_inputs is not None:
        if not isinstance(evaluation_inputs, dict):
            raise sqlite3.DatabaseError(
                "Stored evaluation inputs are invalid during device purge"
            )
        roster = evaluation_inputs.get("roster")
        if roster is not None:
            if not isinstance(roster, dict):
                raise sqlite3.DatabaseError(
                    "Stored roster inputs are invalid during device purge"
                )
            if "expectedDeviceIds" in roster:
                add_id_list(
                    roster["expectedDeviceIds"], "expected-device context"
                )
            if "context" in roster:
                add_roster_context(roster["context"], "roster context")
        absence = evaluation_inputs.get("absenceHistory")
        if absence is not None:
            if not isinstance(absence, dict):
                raise sqlite3.DatabaseError(
                    "Stored absence inputs are invalid during device purge"
                )
            if "priorCompleteAbsences" in absence:
                add_absence_map(
                    absence["priorCompleteAbsences"],
                    "absence-history context",
                )
        addresses = evaluation_inputs.get("deviceIpv6Addresses")
        if addresses is not None:
            if not isinstance(addresses, dict):
                raise sqlite3.DatabaseError(
                    "Stored address inputs are invalid during device purge"
                )
            for key in ("complete", "observed"):
                if key in addresses:
                    add_address_map(
                        addresses[key], "device-address context"
                    )
        duplicate_ids = evaluation_inputs.get("duplicateRelationshipIds")
        if duplicate_ids is not None:
            add_id_list(duplicate_ids, "duplicate-relationship context")
            for relationship_id in duplicate_ids:
                if not relationship_id.startswith("link:"):
                    raise sqlite3.DatabaseError(
                        "Stored duplicate-relationship identity is invalid during device purge"
                    )
                endpoints = relationship_id.removeprefix("link:").split("->")
                if len(endpoints) != 2 or not all(endpoints):
                    raise sqlite3.DatabaseError(
                        "Stored duplicate-relationship identity is invalid during device purge"
                    )
                references.update(endpoints)
    return frozenset(references)


def _finding_device_references(device_ids_json: str) -> frozenset[str]:
    try:
        device_ids = json.loads(device_ids_json)
    except (TypeError, json.JSONDecodeError) as exc:
        raise sqlite3.DatabaseError(
            "Stored finding device identities are invalid during device purge"
        ) from exc
    if not isinstance(device_ids, list) or not all(
        isinstance(device_id, str) and device_id for device_id in device_ids
    ):
        raise sqlite3.DatabaseError(
            "Stored finding device identities are invalid during device purge"
        )
    return frozenset(device_ids)


_AbsenceGroups = dict[str, tuple[str, set[str]]]
_SAMPLE_ORDER = {
    "observation_sources": "filename",
    "device_samples": "device_id",
    "relationship_samples": "relationship_id",
    "metric_samples": "device_id, metric, source_file",
    "device_fact_samples": "device_id, field_key, source_file",
}


@dataclass
class _QualifiedAbsenceGroup:
    groups: _AbsenceGroups = field(default_factory=dict)
    offset: int = 0


@dataclass(frozen=True)
class _RetainedAdmission:
    selected_dataset: HealthDataset | None
    effective_dataset: HealthDataset
    context: dict | None


class _RetainedHistory:
    """Read-only evidence reuse for one network and one reassessment invocation."""

    def __init__(self, connection: sqlite3.Connection, network_id: str, *,
                 publish: bool = False, scan_network: bool = True,
                 publish_observation_ids: frozenset[str] | None = None):
        self.connection = connection
        self.network_id = network_id
        self.publish = publish
        self.publish_observation_ids = publish_observation_ids
        self.scan_network = scan_network
        self.preparation = Preparation(connection, network_id)
        self.input_digests: dict[str, str] = {}
        self._rows: list[sqlite3.Row] | None = None
        self._assessment_ids: set[str] = set()
        self._samples: dict[str, dict[str, tuple[sqlite3.Row, ...]]] = {}
        self._released_samples: dict[str, set[str]] = {}
        self._manifest: HealthManifest | None = None
        self._resolver: ManifestHistoryResolver | None = None
        self._candidates: dict[tuple[str, str, str, str], tuple[ContractCandidate, ...]] = {}
        self.contracts: list[HealthDataset] = []
        self.bodies: dict[tuple[str, str, int], Observation] = {}
        self.validated_rows: set[tuple[str, int, bool]] = set()
        self.admissions: dict[str, list[_RetainedAdmission]] = {}
        self.prepared_contracts: dict[int, _PreparedContract] = {}
        self.groups: dict[tuple[str, bool], _QualifiedAbsenceGroup] = {}

    @property
    def manifest(self) -> HealthManifest:
        if self._manifest is None:
            self._manifest = load_health_manifest()
        return self._manifest

    @property
    def resolver(self) -> ManifestHistoryResolver:
        if self._resolver is None:
            from td_health_manifest_history import load_manifest_history
            self._resolver = load_manifest_history()
        return self._resolver

    def matching_candidates(
        self, dataset_id: str, datasource_id: str, profile_id: str, sample_contract: str,
    ) -> tuple[ContractCandidate, ...]:
        key = (dataset_id, datasource_id, profile_id, sample_contract)
        if key not in self._candidates:
            self._candidates[key] = self.resolver.matching_candidates(*key)
        return self._candidates[key]

    def contract_slot(self, dataset: HealthDataset) -> int:
        for slot, admitted in enumerate(self.contracts):
            if admitted == dataset:
                return slot
        self.contracts.append(dataset)
        return len(self.contracts) - 1

    def prepared_contract(self, dataset: HealthDataset) -> _PreparedContract:
        from td_health_unified import _prepare_contract
        for slot, admitted in enumerate(self.contracts):
            if admitted == dataset and slot in self.prepared_contracts:
                return self.prepared_contracts[slot]
        return _prepare_contract(dataset)

    @property
    def rows(self) -> list[sqlite3.Row]:
        if self._rows is None:
            self._rows = self.connection.execute(
                """SELECT o.*, a.*
                   FROM observations o JOIN assessments a USING(observation_id)
                   WHERE o.network_id=?""", (self.network_id,),
            ).fetchall()
            self._assessment_ids.update(row["assessment_id"] for row in self._rows)
        return self._rows

    def register(self, assessment_id: str) -> None:
        if self._rows is None or assessment_id in self._assessment_ids:
            return
        row = self.connection.execute(
            """SELECT o.*, a.* FROM observations o JOIN assessments a USING(observation_id)
               WHERE o.network_id=? AND a.assessment_id=?""",
            (self.network_id, assessment_id),
        ).fetchone()
        if row is None:
            raise sqlite3.DatabaseError("New retained assessment is missing")
        self._rows.append(row)
        self._assessment_ids.add(assessment_id)

    def samples(self, table: str, observation_id: str) -> tuple[sqlite3.Row, ...]:
        if observation_id in self._released_samples.get(table, ()):
            self._samples[table][observation_id] = _retained_samples(self.connection, table, observation_id)
            self._released_samples[table].remove(observation_id)
        if not self.scan_network:
            rows = self._samples.setdefault(table, {})
            if observation_id not in rows:
                rows[observation_id] = _retained_samples(self.connection, table, observation_id)
            return rows[observation_id]
        if table not in self._samples:
            order = _SAMPLE_ORDER[table]
            if table == "relationship_samples":
                query = """SELECT s.*, r.from_device_id, r.to_device_id
                    FROM relationship_samples s JOIN relationships r USING(relationship_id)
                    JOIN observations o USING(observation_id)
                    WHERE o.network_id=? ORDER BY s.observation_id, s.relationship_id"""
            else:
                fact_filter = (
                    " AND s.field_key IN ('leaderData.partitionId','rloc16')"
                    if table == "device_fact_samples" else ""
                )
                query = f"""SELECT s.* FROM {table} s JOIN observations o USING(observation_id)
                    WHERE o.network_id=?{fact_filter} ORDER BY s.observation_id, {order}"""
            rows: dict[str, list[sqlite3.Row]] = {}
            for row in self.connection.execute(query, (self.network_id,)):
                rows.setdefault(row["observation_id"], []).append(row)
            self._samples[table] = {key: tuple(value) for key, value in rows.items()}
        return self._samples[table].get(observation_id, ())

    def release_prepared_samples(self, observation_id: str) -> None:
        for table in _SAMPLE_ORDER:
            if table != "observation_sources" and observation_id in self._samples.get(table, {}):
                del self._samples[table][observation_id]
                self._released_samples.setdefault(table, set()).add(observation_id)

    def input_digest(self, row) -> str:
        observation_id = row["observation_id"]
        if observation_id not in self.input_digests:
            metadata = [row[name] for name in (
                "observation_id", "datasource_id", "dataset_id", "network_id",
                "network_name", "observed_at", "ingested_at", "completeness",
                "source_set_digest",
            )]
            inputs = [metadata, *[
                [tuple(sample) for sample in self.samples(table, observation_id)]
                for table in _SAMPLE_ORDER
            ]]
            try:
                self.input_digests[observation_id] = hashlib.sha256(
                    preparation_canonical(inputs)
                ).hexdigest()
            except (TypeError, ValueError) as exc:
                raise PreparationCorruptionError("Invalid native preparation inputs") from exc
        return self.input_digests[observation_id]


def _retained_samples(
    connection: sqlite3.Connection, table: str, observation_id: str,
    *, history: _RetainedHistory | None = None,
) -> tuple[sqlite3.Row, ...]:
    if history is not None:
        return history.samples(table, observation_id)
    if table == "relationship_samples":
        query = """SELECT s.*, r.from_device_id, r.to_device_id
            FROM relationship_samples s JOIN relationships r USING(relationship_id)
            WHERE s.observation_id=? ORDER BY s.relationship_id"""
    else:
        fact_filter = (
            " AND field_key IN ('leaderData.partitionId','rloc16')"
            if table == "device_fact_samples" else ""
        )
        query = f"SELECT * FROM {table} WHERE observation_id=?{fact_filter} ORDER BY {_SAMPLE_ORDER[table]}"
    return tuple(connection.execute(query, (observation_id,)))


def _encode_comparison_items(
    comparison_id: str, items: tuple[ComparisonItem, ...],
) -> Iterator[tuple]:
    reasons: dict[tuple[str, ...], str] = {}
    sources: dict[tuple[str, ...], str] = {}
    for item in items:
        if item.compatibility.reasons not in reasons:
            reasons[item.compatibility.reasons] = json.dumps(item.compatibility.reasons)
        if item.source_files not in sources:
            sources[item.source_files] = json.dumps(item.source_files)
        has_before = item.before_value is not None and (
            item.kind not in {"presence-transition", "relationship-change"} or item.before_value is True
        )
        has_after = item.after_value is not None and (
            item.kind not in {"presence-transition", "relationship-change"} or item.after_value is True
        )
        yield (
            comparison_id, item.item_id, item.scope, item.subject_id,
            item.kind, item.metric, item.unit, item.denominator_kind,
            json.dumps(item.before_value, allow_nan=False), json.dumps(item.after_value, allow_nan=False),
            json.dumps(item.delta, allow_nan=False), item.direction, item.change, item.transition,
            item.sample_count, int(item.compatibility.comparable), item.compatibility.primary_reason,
            reasons[item.compatibility.reasons], sources[item.source_files],
            item.before_source_time, item.after_source_time,
            item.reset_evidence.state if item.reset_evidence else "not-applicable",
            json.dumps({"witness": item.reset_evidence.witness,
                        "before": item.reset_evidence.before_value,
                        "after": item.reset_evidence.after_value}) if item.reset_evidence else "{}",
            item.subject_id if item.scope == "device" and has_before else None,
            item.subject_id if item.scope == "device" and has_after else None,
            item.subject_id if item.scope == "relationship" and has_before else None,
            item.subject_id if item.scope == "relationship" and has_after else None,
            item.relationship_type if item.kind == "relationship-change" else None,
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
        self.preparation_stats: dict[str, int] = {}
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize()
        elif self.path.is_file():
            with closing(self._connect()) as connection:
                _schema_version_from_ledger(connection)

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

    def _connect_existing_write(self) -> sqlite3.Connection:
        """Open an existing store for a locked migration without initialization."""
        if not self.path.is_file():
            raise FileNotFoundError(f"Health store is not available: {self.path}")
        connection = sqlite3.connect(
            f"{self.path.resolve().as_uri()}?mode=rw", timeout=5.0, uri=True
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self) -> None:
        initialize_health_store(self)

    @staticmethod
    def _ensure_schema_v8(connection: sqlite3.Connection) -> None:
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
                    SQLiteHealthStore._utc_instant(row["assessed_at"]),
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
    def save_processing_result(
        self, observation: Observation, assessment: Assessment,
        *, roster_facts: tuple[RosterFact, ...] = (),
        prepare: bool = False,
    ) -> StoreResult:
        if assessment.observation_id != observation.observation_id:
            raise ValueError("Assessment and observation IDs do not match")
        if (observation.dataset_id in RETIRED_HEALTH_RESULT_DATASET_IDS
                and observation.dataset_id not in load_health_manifest().datasets):
            raise ValueError(f"Health results retired: {observation.dataset_id}")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if assessment.roster_context_digest != "legacy-unknown":
                current_revision = connection.execute(
                    "SELECT revision FROM network_roster_revisions WHERE network_id=?",
                    (observation.network_id,),
                ).fetchone()
                current_revision_value = int(current_revision["revision"]) if current_revision else 0
                if current_revision_value != assessment.network_roster_revision:
                    raise StaleRosterContextError(
                        "Roster changed during health processing; retry with the current roster."
                    )
            observation_created = self._insert_observation(connection, observation)
            had_assessment_before = connection.execute(
                "SELECT 1 FROM assessments WHERE observation_id=? LIMIT 1",
                (observation.observation_id,),
            ).fetchone() is not None
            if not observation_created and assessment.sample_contract_version == ROUTE64_SAMPLE_CONTRACT_VERSION:
                versions = {row[0] for row in connection.execute(
                    "SELECT DISTINCT sample_contract_version FROM assessments WHERE observation_id=?",
                    (observation.observation_id,),
                )}
                if versions and versions != {ROUTE64_SAMPLE_CONTRACT_VERSION}:
                    raise ValueError("Cannot upgrade immutable observation samples to a new sample contract")
            if observation_created and roster_facts:
                self._insert_roster_facts(connection, observation, roster_facts)
            assessment_created = self._insert_assessment(connection, assessment)
            self.consider_native_preference(
                connection,
                assessment.assessment_id,
                new_observation=observation_created or not had_assessment_before,
            )
            history = None
            if prepare:
                history = _RetainedHistory(
                    connection, observation.network_id, publish=True, scan_network=False,
                    publish_observation_ids=frozenset({observation.observation_id}),
                )
                self.preparation_stats = history.preparation.stats
                row = connection.execute(
                    """SELECT o.*, a.* FROM observations o JOIN assessments a USING(observation_id)
                       WHERE a.assessment_id=?""", (assessment.assessment_id,),
                ).fetchone()
                self._retained_observation(connection, row, history=history)
            self._auto_compare(connection, observation, assessment, history=history)
            self._set_current_assessment(
                connection, observation.network_id, observation.dataset_id
            )
            self._prune_observations(connection)
            connection.commit()
            return StoreResult(observation_created, assessment_created)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _insert_roster_facts(connection: sqlite3.Connection, observation: Observation,
                             facts: tuple[RosterFact, ...]) -> None:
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
            conflict = "same-source" if len(values) > 1 else "none"
            value_json = (json.dumps([json.loads(value) for value in sorted(values)],
                                     sort_keys=True, separators=(",", ":"))
                          if conflict != "none" else next(iter(values)))
            source_time = source_times.get(filename)
            connection.execute(
                """INSERT INTO device_fact_samples
                   (observation_id, device_id, field_key, source_file, value_json,
                    value_class, source_observed_at, roster_policy_digest, source_rank,
                    confidence, conflict_state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (observation.observation_id, device_id, field, filename, value_json,
                 fact.value_class, source_time, policy.digest, fact.source_rank,
                 fact.confidence, conflict),
            )
            if conflict != "none":
                disagreements.add((device_id, field))
            if source_time and conflict == "none":
                candidates.setdefault((device_id, field), []).append((fact, value_json, source_time))
        for key, options in candidates.items():
            if len({item[1] for item in options}) > 1:
                disagreements.add(key)
        for device_id, field in sorted(disagreements):
            connection.execute(
                """UPDATE device_fact_samples SET conflict_state='cross-source'
                   WHERE observation_id=? AND device_id=? AND field_key=?
                   AND conflict_state='none'""",
                (observation.observation_id, device_id, field),
            )
        if observation.completeness is not Completeness.COMPLETE:
            return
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
        SQLiteHealthStore._refresh_alias_conflicts(connection, observation.network_id)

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

    @staticmethod
    def _endpoint(
        connection: sqlite3.Connection, assessment_id: str, *,
        history: _RetainedHistory | None = None,
    ) -> tuple[Observation, Assessment] | None:
        row = connection.execute(
            """SELECT a.*, o.* FROM assessments a JOIN observations o USING (observation_id)
               WHERE a.assessment_id=?""", (assessment_id,)
        ).fetchone()
        if row is None:
            return None
        unified = row["sample_contract_version"] == "comparison-v1-unified"
        from td_health_evaluator import ROUTING_ROLE_EVALUATOR_VERSIONS, evaluator_version_for_dataset
        current_contract = row["evaluator_version"] in (
            *ROUTING_ROLE_EVALUATOR_VERSIONS,
            evaluator_version_for_dataset(row["dataset_id"], row["sample_contract_version"]),
        )
        observation = (
            SQLiteHealthStore._retained_observation(connection, row, history=history)
            if unified or (history is not None and current_contract)
            else SQLiteHealthStore._file_endpoint_observation(connection, row)
        )
        assessment = Assessment(row["assessment_id"], row["observation_id"], row["policy_version"],
                                row["policy_digest"], row["evaluator_version"], row["profile_id"],
                                HealthStatus(row["status"]), Confidence(row["confidence"]), {}, (),
                                row["assessed_at"], row["sample_contract_version"], row["health_policy_digest"])
        if unified:
            assessment = replace(
                assessment, coverage=json.loads(row["coverage_json"]),
                reproduction_context=json.loads(row["reproduction_context_json"]),
                roster_context_digest=row["roster_context_digest"],
                presence_input_digest=row["presence_input_digest"],
                network_roster_revision=row["network_roster_revision"],
            )
        return observation, assessment

    @staticmethod
    def _file_endpoint_observation(connection: sqlite3.Connection, row: sqlite3.Row) -> Observation:
        observation_id = row["observation_id"]
        sources = tuple(SourceEvidence(item["filename"], item["digest"], item["kind"],
                                       item["state"], item["source_observed_at"])
                        for item in connection.execute(
                            "SELECT * FROM observation_sources WHERE observation_id=? ORDER BY filename", (observation_id,)))
        devices = tuple(DeviceSample(item["device_id"], item["device_id"].removeprefix("extaddr:"),
                                     item["role"], item["state"], bool(item["is_border_router"]),
                                     tuple(json.loads(item["source_files_json"])))
                        for item in connection.execute(
                            "SELECT * FROM device_samples WHERE observation_id=? ORDER BY device_id", (observation_id,)))
        relationships = tuple(RelationshipSample(
            item["relationship_id"], item["relationship_type"], item["from_device_id"],
            item["to_device_id"], item["link_quality_in"], item["link_quality_out"],
            item["average_rssi"], item["last_rssi"], item["link_margin"],
            item["frame_error_rate"], item["message_error_rate"], item["reporter_device_id"],
            tuple(json.loads(item["source_files_json"])), item["queued_message_count"])
            for item in connection.execute(
                """SELECT rs.*, r.from_device_id, r.to_device_id FROM relationship_samples rs
                   JOIN relationships r USING (relationship_id)
                   WHERE rs.observation_id=? ORDER BY rs.relationship_id""", (observation_id,)))
        metrics = tuple(MetricSample(item["device_id"], item["metric"], item["value"],
                                     item["unit"], item["denominator"], item["source_file"])
                        for item in connection.execute(
                            "SELECT * FROM metric_samples WHERE observation_id=? ORDER BY device_id, metric, source_file", (observation_id,)))
        observation = Observation(observation_id, row["datasource_id"], row["dataset_id"],
                                  row["network_id"], row["network_name"], row["observed_at"],
                                  row["ingested_at"], Completeness(row["completeness"]),
                                  row["source_set_digest"], sources, devices, relationships, metrics)
        return observation

    @staticmethod
    def _store_comparison(connection: sqlite3.Connection, before: tuple[Observation, Assessment],
                          after: tuple[Observation, Assessment], interval: ComparisonInterval,
                          items: tuple[ComparisonItem, ...], *,
                          enforce_retention: bool = True) -> str:
        old_obs, old_assessment = before
        new_obs, new_assessment = after
        reset_states = {item.reset_evidence.state for item in items if item.reset_evidence}
        reset_summary = "reset-detected" if "reset-detected" in reset_states else "unknown" if "unknown" in reset_states else "same-epoch" if "same-epoch" in reset_states else "not-applicable"
        witness = {item.item_id: {"witness": item.reset_evidence.witness,
                      "before": item.reset_evidence.before_value,
                      "after": item.reset_evidence.after_value}
               for item in items if item.reset_evidence}
        connection.execute(
            """INSERT INTO comparisons VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (interval.comparison_id, COMPARISON_VERSION, old_assessment.assessment_id,
             new_assessment.assessment_id, old_obs.observation_id, new_obs.observation_id,
             old_assessment.policy_digest, new_assessment.policy_digest,
             old_obs.observed_at, new_obs.observed_at, new_obs.network_id,
             new_obs.datasource_id, new_obs.dataset_id, new_assessment.profile_id,
             interval.source_signature, new_assessment.sample_contract_version,
             new_assessment.evaluator_version, interval.endpoint_policy_digest,
             interval.comparison_policy_digest, int(interval.compatibility.comparable),
             interval.compatibility.primary_reason, json.dumps(interval.compatibility.reasons),
             interval.elapsed_seconds, interval.gap_state, reset_summary, interval.baseline_state,
             json.dumps(witness, sort_keys=True), len(items), datetime.now(timezone.utc).isoformat()),
        )
        connection.executemany(
            """INSERT INTO comparison_items (
                    comparison_id, item_id, scope, subject_id, item_kind, metric,
                    unit, denominator_kind, before_json, after_json, delta_json,
                    direction, change, transition_state, sample_count, comparable,
                    primary_reason, reasons_json, source_files_json,
                    before_source_time, after_source_time, reset_state,
                    reset_witness_json, before_device_id, after_device_id,
                    before_relationship_id, after_relationship_id, relationship_type
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?)""",
            _encode_comparison_items(interval.comparison_id, items),
        )
        if enforce_retention:
            connection.execute(
                """DELETE FROM comparisons WHERE comparison_id IN (
                   SELECT comparison_id FROM comparisons ORDER BY after_observed_at DESC,
                   comparison_id DESC LIMIT -1 OFFSET 2000)"""
            )
        return interval.comparison_id

    @staticmethod
    def _derive_pair(connection: sqlite3.Connection,
                     before: tuple[Observation, Assessment], after: tuple[Observation, Assessment],
                     *, history: _RetainedHistory | None = None,
                     prepare_only: bool = False,
                     ) -> tuple[ComparisonInterval, tuple[ComparisonItem, ...]]:
        dataset = (
            history.manifest.dataset(after[0].dataset_id)
            if history is not None and after[0].dataset_id in history.manifest.datasets
            else SQLiteHealthStore._retained_dataset(
                after[0].dataset_id, after[0].datasource_id,
                after[1].profile_id, after[1].sample_contract_version,
            )
        )
        endpoints = []
        for observation, assessment in (before, after):
            if assessment.sample_contract_version == "comparison-v1-unified" and not prepare_only:
                context = dict(assessment.reproduction_context)
                unified_health = context["unifiedHealth"]
                _, available, positives = SQLiteHealthStore._unified_absences(
                    connection, network_id=observation.network_id,
                    witness=unified_health["absenceWitness"], expected_records=(),
                    history=history,
                )
                context["unifiedHealth"] = {
                    **unified_health, "absenceOrderingAvailable": available,
                    "positiveDeviceIds": sorted(positives - {device.device_id for device in observation.devices}),
                }
                assessment = replace(assessment, reproduction_context=context)
            endpoints.append((observation, assessment))
        before, after = endpoints
        endpoint_facts = {}
        for observation in (before[0], after[0]):
            rows = connection.execute(
                """SELECT device_id, field_key, source_file, source_observed_at,
                          roster_policy_digest, conflict_state, value_json
                   FROM device_fact_samples WHERE observation_id=?
                   AND field_key IN ('leaderData.partitionId', 'rloc16')""",
                (observation.observation_id,),
            ).fetchall()
            endpoint_facts[observation.observation_id] = tuple(
                {**dict(row), "value": json.loads(row["value_json"])} for row in rows
            )
        roles = source_roles_for_dataset(dataset)
        static_items = None
        identity = None
        rows = []
        if history is not None and history.preparation.available:
            contracts = []
            for observation, assessment in (before, after):
                row = connection.execute(
                    """SELECT o.*, a.* FROM observations o JOIN assessments a USING(observation_id)
                       WHERE a.assessment_id=?""", (assessment.assessment_id,),
                ).fetchone()
                if row is None:
                    raise sqlite3.DatabaseError("Preparation endpoint assessment is missing")
                contract, _ = SQLiteHealthStore._resolve_retained_contract(row, history=history)
                contracts.append(history.preparation.contract_digest(contract))
                rows.append(row)
            interval = compare_interval(
                before, after, before_assessment_id=before[1].assessment_id,
                after_assessment_id=after[1].assessment_id, source_roles=roles,
            )
            metadata = [
                (assessment.profile_id, assessment.evaluator_version, assessment.health_policy_digest,
                 {key: assessment.reproduction_context.get("unifiedHealth", {}).get(key)
                  for key in ("version", "recipeContractDigest", "reportContractDigest")})
                for _, assessment in (before, after)
            ]
            identity = {
                "before_observation_id": before[0].observation_id,
                "after_observation_id": after[0].observation_id,
                "before_contract": contracts[0], "after_contract": contracts[1],
                "before_sample": before[1].sample_contract_version,
                "after_sample": after[1].sample_contract_version,
                "policy_digest": preparation_digest([
                    ComparisonPolicy().digest, interval.compatibility, interval.elapsed_seconds,
                    interval.gap_state, interval.source_signature, metadata,
                ]),
                "preparation_version": PREPARATION_VERSION,
            }
            static_items = history.preparation.load_pair(
                identity, lambda: (history.input_digest(rows[0]), history.input_digest(rows[1])),
            )
        if static_items is None:
            result = derive_comparison(before, after, source_roles=roles, endpoint_facts=endpoint_facts)
        else:
            result = derive_comparison(
                before, after, source_roles=roles, endpoint_facts=endpoint_facts, static_items=static_items,
            )
        if identity is not None and history is not None and history.publish and static_items is None:
            history.preparation.publish_pair(
                identity, (history.input_digest(rows[0]), history.input_digest(rows[1])),
                tuple(item for item in result[1] if item.kind in STATIC_ITEM_KINDS),
            )
        return result

    def compare_assessments(self, before_assessment_id: str, after_assessment_id: str,
                            *, dry_run: bool = False) -> tuple[ComparisonInterval, tuple[ComparisonItem, ...], bool]:
        connection = self._connect()
        try:
            connection.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
            before = self._endpoint(connection, before_assessment_id)
            after = self._endpoint(connection, after_assessment_id)
            if before is None or after is None:
                raise KeyError("Assessment endpoint not found")
            for observation, _ in (before, after):
                if (observation.dataset_id in RETIRED_HEALTH_RESULT_DATASET_IDS
                        and observation.dataset_id not in load_health_manifest().datasets):
                    raise ValueError(f"Health results retired: {observation.dataset_id}")
            interval, items = self._derive_pair(connection, before, after)
            if "endpoint-order-invalid" in interval.compatibility.reasons:
                raise ValueError("Before assessment must precede after assessment")
            inserted = False
            if not dry_run:
                present = connection.execute("SELECT 1 FROM comparisons WHERE comparison_id=?",
                                             (interval.comparison_id,)).fetchone()
                if not present:
                    self._store_comparison(connection, before, after, interval, items)
                    inserted = True
            if dry_run:
                connection.rollback()
            else:
                connection.commit()
            return interval, items, inserted
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def prepare_history(
        self, *, network_id: str, limit: int = 25, max_pairs: int = 100,
        cursor: str | None = None, dry_run: bool = False,
    ) -> dict:
        if not network_id or not 1 <= limit <= 25 or not 1 <= max_pairs <= 100:
            raise ValueError("Preparation requires a network, limit 1-25 and max-pairs 1-100")
        connection = self._connect()
        try:
            connection.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
            history = _RetainedHistory(
                connection, network_id, publish=not dry_run, scan_network=False,
            )
            self.preparation_stats = history.preparation.stats
            rows = sorted(history.rows, key=lambda row: row["assessment_id"])
            if not rows:
                raise ValueError("No retained health history for the selected network")
            retained_pairs = connection.execute(
                """SELECT c.comparison_id, c.before_assessment_id, c.after_assessment_id,
                          c.comparison_policy_digest
                   FROM comparisons c
                   JOIN assessments ba ON ba.assessment_id=c.before_assessment_id
                   JOIN assessments aa ON aa.assessment_id=c.after_assessment_id
                   JOIN observations bo ON bo.observation_id=ba.observation_id
                   JOIN observations ao ON ao.observation_id=aa.observation_id
                   WHERE c.network_id=? AND bo.network_id=? AND ao.network_id=?
                   ORDER BY c.comparison_id""", (network_id, network_id, network_id),
            ).fetchall()
            pairs = [(row["before_assessment_id"], row["after_assessment_id"])
                     for row in retained_pairs]
            inventory = preparation_digest({
                "assessments": [dict(row) for row in rows],
                "comparisons": [tuple(row) for row in retained_pairs],
            })
            identities = {
                "version": PREPARATION_VERSION, "network": network_id, "inventory": inventory,
            }
            position = {"observation": 0, "pair": 0}
            if cursor is not None:
                try:
                    decoded = json.loads(base64.urlsafe_b64decode(cursor))
                    if (not isinstance(decoded, dict)
                            or set(decoded) != {*identities, *position}
                            or any(decoded[key] != value for key, value in identities.items())
                            or any(type(decoded[key]) is not int or decoded[key] < 0 for key in position)):
                        raise ValueError("Cursor identity or source history changed")
                    position = {key: decoded[key] for key in position}
                except (ValueError, TypeError, KeyError) as exc:
                    raise ValueError("Invalid/stale preparation cursor; restart without --cursor") from exc
            bodies = {}
            for row in rows:
                dataset, _ = self._resolve_retained_contract(row, history=history)
                key = (row["observation_id"], row["sample_contract_version"], preparation_digest(dataset))
                bodies.setdefault(key, (row, dataset))
            candidates = list(bodies.values())
            if position["observation"] > len(candidates) or position["pair"] > len(pairs):
                raise ValueError("Preparation cursor is outside retained history")
            selected = candidates[position["observation"]:position["observation"] + limit]
            history.publish_observation_ids = frozenset(row["observation_id"] for row, _ in selected)
            examined_pairs = 0
            if not dry_run:
                for row, dataset in selected:
                    self._retained_observation(
                        connection, row, source_dataset=dataset, history=history,
                    )
                position["observation"] += len(selected)
                if position["observation"] == len(candidates):
                    by_assessment = {row["assessment_id"]: row for row in rows}
                    for pair in pairs[position["pair"]:position["pair"] + max_pairs]:
                        endpoints = [by_assessment[assessment_id] for assessment_id in pair]
                        required = set(history.bodies)
                        for row in endpoints:
                            dataset, _ = self._resolve_retained_contract(row, history=history)
                            required.add((row["observation_id"], row["sample_contract_version"],
                                          history.contract_slot(dataset)))
                            if history.preparation.observation_record(row, dataset) is None:
                                raise ValueError(
                                    "Preparation budget evicted required history; restart with a smaller history set"
                                )
                        if len(required) > limit:
                            if not history.bodies:
                                raise ValueError(
                                    "The next pair needs --limit at least 2; retry with a larger limit and this cursor"
                                )
                            break
                        before = self._endpoint(connection, pair[0], history=history)
                        after = self._endpoint(connection, pair[1], history=history)
                        if before is None or after is None:
                            raise sqlite3.DatabaseError("Preparation comparison endpoint is missing")
                        self._derive_pair(connection, before, after, history=history, prepare_only=True)
                        position["pair"] += 1
                        examined_pairs += 1
            more = position["observation"] < len(candidates) or position["pair"] < len(pairs)
            continuation = base64.urlsafe_b64encode(
                preparation_canonical({**identities, **position})
            ).decode("ascii") if more else None
            report = {
                "schemaVersion": 1, "networkId": network_id, "dryRun": dry_run,
                "observationCandidates": len(selected), "pairCandidates": examined_pairs,
                "remainingObservations": len(candidates) - position["observation"],
                "remainingPairs": len(pairs) - position["pair"],
                "ineligiblePairs": connection.execute(
                    "SELECT COUNT(*) FROM comparisons WHERE network_id=?", (network_id,),
                ).fetchone()[0] - len(pairs),
                "nextCursor": continuation, "counters": dict(history.preparation.stats),
            }
            if dry_run:
                connection.rollback()
            else:
                connection.commit()
            return report
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def comparison_rows(self, *, network_id: str, dataset_id: str,
                        limit: int, offset: int) -> tuple[list[dict], int]:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            total = connection.execute(
                "SELECT COUNT(*) FROM comparisons WHERE network_id=? AND dataset_id=?",
                (network_id, dataset_id),
            ).fetchone()[0]
            rows = connection.execute(
                """SELECT c.*, EXISTS(SELECT 1 FROM observations o
                   WHERE o.observation_id=c.before_observation_id) AS before_retained,
                   EXISTS(SELECT 1 FROM observations o
                   WHERE o.observation_id=c.after_observation_id) AS after_retained
                   FROM comparisons c WHERE network_id=? AND dataset_id=?
                   ORDER BY after_observed_at DESC, comparison_id DESC LIMIT ? OFFSET ?""",
                (network_id, dataset_id, limit, offset),
            ).fetchall()
            result = []
            for value in rows:
                row = dict(value)
                for side in ("before", "after"):
                    assessment_id = row[f"{side}_assessment_id"]
                    observation_id = row[f"{side}_observation_id"]
                    row[f"{side}_context_metadata"] = (
                        self.assessment_context_metadata(
                            connection, assessment_id
                        )
                        if row[f"{side}_retained"]
                        else None
                    )
                    schema_version = int(
                        connection.execute(
                            "SELECT MAX(version) FROM schema_migrations"
                        ).fetchone()[0]
                        or 0
                    )
                    if not row[f"{side}_retained"]:
                        revision_state = "pruned"
                    elif schema_version < 8:
                        revision_state = "preferred"
                    else:
                        preference = self.preferred_assessment_for_observation_on_connection(
                            connection, observation_id
                        )
                        revision_state = (
                            "preferred"
                            if preference["assessment_id"] == assessment_id
                            else "superseded"
                        )
                    row[f"{side}_revision_state"] = revision_state
                result.append(row)
            return result, total

    @staticmethod
    def assessment_context_metadata(
        connection: sqlite3.Connection, assessment_id: str
    ) -> dict:
        schema_version = int(
            connection.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone()[0]
            or 0
        )
        assessment_columns = {
            item["name"]
            for item in connection.execute("PRAGMA table_info(assessments)")
        }
        roster_revision = (
            "a.network_roster_revision"
            if "network_roster_revision" in assessment_columns
            else "0 AS network_roster_revision"
        )
        if schema_version >= 8:
            row = connection.execute(
                f"""SELECT a.coverage_json, a.reproduction_context_json,
                          a.evaluator_version, {roster_revision},
                          u.source_assessment_id, m.committed_at
                   FROM assessments a
                   LEFT JOIN health_assessment_upgrades u
                     ON u.target_assessment_id=a.assessment_id
                   LEFT JOIN health_history_migrations m USING (migration_id)
                   WHERE a.assessment_id=?""",
                (assessment_id,),
            ).fetchone()
        else:
            row = connection.execute(
                f"""SELECT coverage_json, reproduction_context_json,
                          evaluator_version,
                          {"network_roster_revision" if "network_roster_revision" in assessment_columns else "0 AS network_roster_revision"},
                          NULL AS source_assessment_id, NULL AS committed_at
                   FROM assessments WHERE assessment_id=?""",
                (assessment_id,),
            ).fetchone()
        if row is None:
            raise sqlite3.DatabaseError("Assessment context metadata is missing")
        try:
            coverage = json.loads(row["coverage_json"])
            context = json.loads(row["reproduction_context_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise sqlite3.DatabaseError(
                "Stored assessment context metadata is invalid"
            ) from exc
        if not isinstance(coverage, dict) or not isinstance(context, dict):
            raise sqlite3.DatabaseError("Stored assessment context metadata is invalid")
        inputs = context.get("evaluationInputs")
        domains = inputs.get("domains") if isinstance(inputs, dict) else None
        roster_domain = domains.get("roster") if isinstance(domains, dict) else None
        historical_revision = (
            context.get("networkRosterRevision")
            if isinstance(roster_domain, dict)
            and roster_domain.get("state") == "available"
            else None
        )
        return {
            "evaluationContextComplete": coverage.get(
                "evaluationContextComplete"
            ),
            "verdictContextComplete": coverage.get(
                "verdictContextComplete"
            ),
            "unavailableEvaluationDomains": coverage.get(
                "unavailableEvaluationDomains"
            ),
            "networkRosterRevision": row["network_roster_revision"],
            "historicalRosterRevision": historical_revision,
            "migration": (
                {
                    "sourceAssessmentId": row["source_assessment_id"],
                    "targetEvaluatorVersion": row["evaluator_version"],
                    "committedAt": row["committed_at"],
                }
                if row["source_assessment_id"] is not None
                else None
            ),
        }

    @staticmethod
    def _utc_instant(value: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError) as exc:
            raise sqlite3.DatabaseError("Invalid stored health timestamp") from exc
        if parsed.utcoffset() is None:
            raise sqlite3.DatabaseError("Stored health timestamp has no timezone")
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _assessment_order_key(row: Mapping) -> tuple[datetime, int, datetime, str]:
        return (
            SQLiteHealthStore._utc_instant(row["observed_at"]),
            int(row.get("network_roster_revision", 0)),
            SQLiteHealthStore._utc_instant(row["assessed_at"]),
            row["assessment_id"],
        )

    def assessment_endpoint_page(
        self, *, network_id: str, dataset_id: str, side: str, limit: int, offset: int,
        after_assessment_id: str | None = None, selected_assessment_id: str | None = None,
    ) -> dict:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            assessment_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(assessments)")
            }
            roster_revision = (
                "a.network_roster_revision" if "network_roster_revision" in assessment_columns
                else "0 AS network_roster_revision"
            )
            records = [
                dict(row) for row in connection.execute(
                    f"""SELECT a.assessment_id, a.assessed_at,
                              {roster_revision}, o.observation_id,
                              o.network_id, o.network_name, o.datasource_id, o.dataset_id,
                              o.observed_at, o.completeness
                       FROM assessments a JOIN observations o USING (observation_id)
                       WHERE o.network_id=? AND o.dataset_id=?""",
                    (network_id, dataset_id),
                )
            ]
            instants = {
                row["assessment_id"]: (
                    self._utc_instant(row["observed_at"]),
                    self._utc_instant(row["assessed_at"]),
                )
                for row in records
            }
            records.sort(key=self._assessment_order_key, reverse=True)
            by_id = {row["assessment_id"]: row for row in records}
            candidate_records = self.preferred_assessments_on_connection(
                connection, records
            )
            preferred_assessment_ids = {
                row["assessment_id"] for row in candidate_records
            }
            if selected_assessment_id and selected_assessment_id not in by_id:
                raise KeyError("Selected assessment endpoint not found")
            if side == "before":
                if not after_assessment_id or after_assessment_id not in by_id:
                    raise KeyError("After assessment endpoint not found")
                after_instant = instants[after_assessment_id][0]
                candidates = [
                    row for row in candidate_records
                    if instants[row["assessment_id"]][0] < after_instant
                ]
                if selected_assessment_id and selected_assessment_id not in {
                    row["assessment_id"] for row in candidates
                }:
                    selected = by_id[selected_assessment_id]
                    if (
                        instants[selected_assessment_id][0] < after_instant
                        or selected["observation_id"] == by_id[after_assessment_id]["observation_id"]
                    ):
                        candidates.append(selected)
                    else:
                        raise ValueError("Selected Before assessment must precede After")
            else:
                if after_assessment_id is not None:
                    raise ValueError("after assessment is only valid for the before side")
                candidates = list(candidate_records)
                if selected_assessment_id and selected_assessment_id not in {
                    row["assessment_id"] for row in candidates
                }:
                    candidates.append(by_id[selected_assessment_id])
            candidates.sort(key=self._assessment_order_key, reverse=True)
            latest_after = candidate_records[0] if candidate_records else None
            default_before = None
            if latest_after:
                after_instant = instants[latest_after["assessment_id"]][0]
                default_before = next(
                    (row for row in candidate_records
                     if instants[row["assessment_id"]][0] < after_instant),
                    None,
                )
            predecessor = None
            if side == "before" and after_assessment_id:
                after_instant = instants[after_assessment_id][0]
                predecessor = next(
                    (row for row in candidate_records
                     if instants[row["assessment_id"]][0] < after_instant),
                    None,
                )

            def public(row: dict | None) -> dict | None:
                if row is None:
                    return None
                metadata = self.assessment_context_metadata(
                    connection, row["assessment_id"]
                )
                return {
                    "assessmentId": row["assessment_id"],
                    "networkRosterRevision": row["network_roster_revision"],
                    "observationId": row["observation_id"],
                    "networkId": row["network_id"],
                    "networkName": row["network_name"],
                    "datasourceId": row["datasource_id"],
                    "datasetId": row["dataset_id"],
                    "observedAt": row["observed_at"],
                    "assessedAt": row["assessed_at"],
                    "completeness": row["completeness"],
                    **metadata,
                }

            selected_after = (
                by_id.get(after_assessment_id) if side == "before" else
                by_id.get(selected_assessment_id) if selected_assessment_id else latest_after
            )
            navigation_candidates = sorted(
                candidate_records, key=self._assessment_order_key, reverse=True,
            )
            navigation_selected_id = (
                selected_after["assessment_id"] if selected_after else None
            )
            navigation_index = next(
                (
                    index for index, row in enumerate(navigation_candidates)
                    if selected_after
                    and row["observation_id"] == selected_after["observation_id"]
                ),
                None,
            )
            shortcuts = []
            if selected_after:
                for interval, duration_seconds in COMPARISON_INTERVALS.items():
                    try:
                        candidate = resolve_interval_candidate(
                            candidate_records, after_observed_at=selected_after["observed_at"],
                            interval=interval,
                        )
                    except ValueError as exc:
                        raise sqlite3.DatabaseError(
                            "Invalid stored health interval metadata"
                        ) from exc
                    shortcuts.append({
                        "interval": interval,
                        "durationSeconds": duration_seconds,
                        "candidate": public(candidate),
                    })

            result = {
                "schemaVersion": 1,
                "networkId": network_id,
                "datasetId": dataset_id,
                "side": side,
                "afterAssessmentId": after_assessment_id,
                "total": len(candidates),
                "limit": limit,
                "offset": offset,
                "items": [public(row) for row in candidates[offset:offset + limit]],
                "selected": public(by_id.get(selected_assessment_id)),
                "defaultAfter": public(latest_after),
                "defaultBefore": public(default_before),
                "predecessor": public(predecessor),
                "selectedAfter": public(selected_after),
                "shortcuts": shortcuts,
            }
            if side == "after":
                result["navigation"] = {
                    "selectedAssessmentId": navigation_selected_id,
                    "older": (
                        public(navigation_candidates[navigation_index + 1])
                        if navigation_index is not None
                        and navigation_index + 1 < len(navigation_candidates)
                        else None
                    ),
                    "newer": (
                        public(navigation_candidates[navigation_index - 1])
                        if navigation_index is not None and navigation_index > 0
                        else None
                    ),
                }
                result["selectedAfterIsPreferred"] = (
                    navigation_selected_id in preferred_assessment_ids
                    if navigation_selected_id is not None
                    else None
                )
            return result

    @staticmethod
    def _comparison_page_on_connection(
        connection: sqlite3.Connection, *, comparison_id_value: str, limit: int,
        offset: int, scope: str, result: str, q: str = "",
        matching_device_ids: list[str] | None = None,
        sort: str = "subject", direction: str = "ascending",
    ) -> tuple[dict, list[dict]] | None:
        schema_version = _schema_version_from_ledger(connection)
        has_relationship_type = "relationship_type" in _columns(
            connection, "comparison_items"
        )
        if schema_version >= 9 and not has_relationship_type:
            raise sqlite3.DatabaseError(
                "Schema ledger v9 is missing comparison_items.relationship_type"
            )
        row = connection.execute(
            """SELECT c.*, EXISTS(SELECT 1 FROM observations o
               WHERE o.observation_id=c.before_observation_id) AS before_retained,
               EXISTS(SELECT 1 FROM observations o
               WHERE o.observation_id=c.after_observation_id) AS after_retained
               FROM comparisons c WHERE comparison_id=?""", (comparison_id_value,),
        ).fetchone()
        if row is None:
            return None
        header = dict(row)
        for side in ("before", "after"):
            header[f"{side}_context_metadata"] = (
                SQLiteHealthStore.assessment_context_metadata(
                    connection, row[f"{side}_assessment_id"]
                )
                if row[f"{side}_retained"]
                else None
            )
            if not row[f"{side}_retained"]:
                state = "pruned"
            else:
                schema_version = int(
                    connection.execute(
                        "SELECT MAX(version) FROM schema_migrations"
                    ).fetchone()[0]
                    or 0
                )
                if schema_version < 8:
                    state = "preferred"
                else:
                    preference = (
                        SQLiteHealthStore.preferred_assessment_for_observation_on_connection(
                            connection, row[f"{side}_observation_id"]
                        )
                    )
                    state = (
                        "preferred"
                        if preference["assessment_id"]
                        == row[f"{side}_assessment_id"]
                        else "superseded"
                    )
            header[f"{side}_revision_state"] = state
        pruned = not row["before_retained"] or not row["after_retained"]
        effective_result = "CASE WHEN ? OR comparable=0 THEN 'unknown' ELSE change END"
        filters = []
        parameters: list[object] = []
        if scope != "all":
            filters.append("scope=?")
            parameters.append(scope)
        if result != "all":
            filters.append(f"{effective_result}=?")
            parameters.extend((pruned, result))
        if q:
            filters.append(
                """(instr(lower(subject_id), ?) > 0
                   OR EXISTS (
                       SELECT 1 FROM json_each(?) AS matching_device
                       WHERE instr(subject_id, matching_device.value) > 0
                   ))"""
            )
            parameters.extend((
                q.casefold(),
                json.dumps(matching_device_ids or [], separators=(",", ":")),
            ))
        where = " AND ".join(filters) or "1"
        count = connection.execute(
            f"SELECT COUNT(*) FROM comparison_items WHERE comparison_id=? AND {where}",
            (comparison_id_value, *parameters),
        ).fetchone()[0]
        if sort not in {"subject", "evidence", "result"}:
            raise ValueError("Invalid comparison sort")
        if direction not in {"ascending", "descending"}:
            raise ValueError("Invalid comparison sort direction")
        relationship_type_expression = (
            "item.relationship_type" if has_relationship_type else "NULL"
        )
        sort_direction = "ASC" if direction == "ascending" else "DESC"
        sort_orders = {
            "subject": (
                "lower(subject_id), scope, subject_id, item_kind, "
                "COALESCE(metric, ''), item_id"
            ),
            "evidence": (
                "item_kind, COALESCE(relationship_type_sort, ''), COALESCE(metric, ''), sample_count, "
                "scope, subject_id, item_id"
            ),
            "result": (
                "effective_change, scope, subject_id, item_kind, COALESCE(metric, ''), item_id"
            ),
        }
        items = connection.execute(
            f"""WITH effective_items AS (
                SELECT item.*, {relationship_type_expression} AS relationship_type_sort,
                        CASE WHEN ? OR item.comparable=0
                            THEN 'unknown' ELSE item.change END AS effective_change
                    FROM comparison_items item
                )
                SELECT * FROM effective_items WHERE comparison_id=? AND {where}
                ORDER BY {sort_orders[sort]} {sort_direction}
                LIMIT ? OFFSET ?""",
            (pruned, comparison_id_value, *parameters, limit, offset),
        ).fetchall()
        return {**header, "filtered_item_count": count}, [dict(item) for item in items]

    def comparison_subject_rows(self, comparison_id: str) -> list[dict[str, str]]:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            return [
                {
                    "scope": row["scope"], "subject_id": row["subject_id"],
                    "network_id": row["network_id"],
                }
                for row in connection.execute(
                    """SELECT DISTINCT i.scope, i.subject_id, c.network_id
                       FROM comparison_items i JOIN comparisons c USING (comparison_id)
                       WHERE i.comparison_id=? AND i.scope IN ('device', 'relationship')""",
                    (comparison_id,),
                )
            ]

    def compare_endpoint_pair(
        self, *, network_id: str, dataset_id: str, before_assessment_id: str,
        after_assessment_id: str, limit: int, offset: int, scope: str, result: str,
        q: str = "", matching_device_ids: list[str] | None = None,
        sort: str = "subject", direction: str = "ascending",
    ) -> tuple[str, dict, list[dict]] | None:
        policy = ComparisonPolicy()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            endpoint_rows = {}
            for assessment_id_value in (before_assessment_id, after_assessment_id):
                row = connection.execute(
                    """SELECT a.assessment_id, o.observation_id, o.network_id,
                              o.dataset_id, o.observed_at
                       FROM assessments a JOIN observations o USING (observation_id)
                       WHERE a.assessment_id=?""", (assessment_id_value,),
                ).fetchone()
                if row is None:
                    return None
                endpoint_rows[assessment_id_value] = dict(row)
            before_row = endpoint_rows[before_assessment_id]
            after_row = endpoint_rows[after_assessment_id]
            if any(row["network_id"] != network_id or row["dataset_id"] != dataset_id
                   for row in endpoint_rows.values()):
                raise ValueError("Assessment endpoints must belong to the requested network and dataset")
            before_time = self._utc_instant(before_row["observed_at"])
            after_time = self._utc_instant(after_row["observed_at"])
            same_observation = before_row["observation_id"] == after_row["observation_id"]
            if not same_observation and before_time >= after_time:
                raise ValueError("Before assessment must precede After assessment")
            for source in connection.execute(
                """SELECT source_observed_at FROM observation_sources
                   WHERE observation_id IN (?, ?) AND source_observed_at IS NOT NULL""",
                (before_row["observation_id"], after_row["observation_id"]),
            ):
                self._utc_instant(source["source_observed_at"])
            deterministic_id = comparison_id(
                before_assessment_id, after_assessment_id, policy
            )
            stored = connection.execute(
                """SELECT 1 FROM comparisons WHERE comparison_id=?
                   AND comparison_version=? AND comparison_policy_digest=?""",
                (deterministic_id, COMPARISON_VERSION, policy.digest),
            ).fetchone()
            if stored:
                page = self._comparison_page_on_connection(
                    connection, comparison_id_value=deterministic_id, limit=limit,
                    offset=offset, scope=scope, result=result,
                    q=q, matching_device_ids=matching_device_ids,
                    sort=sort, direction=direction,
                )
                if page is not None:
                    return "stored", page[0], page[1]

            endpoint_metadata: dict[str, dict] = {}
            for side, endpoint_id in (
                ("before", before_assessment_id),
                ("after", after_assessment_id),
            ):
                endpoint_metadata[side] = self.assessment_context_metadata(
                    connection, endpoint_id
                )
                observation_id = endpoint_rows[endpoint_id]["observation_id"]
                schema_version = int(
                    connection.execute(
                        "SELECT MAX(version) FROM schema_migrations"
                    ).fetchone()[0]
                    or 0
                )
                if schema_version < 8:
                    endpoint_metadata[f"{side}_revision_state"] = "preferred"
                else:
                    preference = self.preferred_assessment_for_observation_on_connection(
                        connection, observation_id
                    )
                    endpoint_metadata[f"{side}_revision_state"] = (
                        "preferred"
                        if preference["assessment_id"] == endpoint_id
                        else "superseded"
                    )
            before = self._endpoint(connection, before_assessment_id)
            after = self._endpoint(connection, after_assessment_id)
            if before is None or after is None:
                return None
            interval, items = self._derive_pair(connection, before, after)
            reset_states = {
                item.reset_evidence.state for item in items if item.reset_evidence
            }
            reset_state = (
                "reset-detected" if "reset-detected" in reset_states else
                "unknown" if "unknown" in reset_states else
                "same-epoch" if "same-epoch" in reset_states else
                "not-applicable"
            )
            return "derived", {
                "comparison_id": interval.comparison_id,
                "comparison_version": COMPARISON_VERSION,
                "before_assessment_id": interval.before_assessment_id,
                "after_assessment_id": interval.after_assessment_id,
                "before_context_metadata": endpoint_metadata["before"],
                "after_context_metadata": endpoint_metadata["after"],
                "before_revision_state": endpoint_metadata[
                    "before_revision_state"
                ],
                "after_revision_state": endpoint_metadata[
                    "after_revision_state"
                ],
                "before_observation_id": interval.baseline_observation_id,
                "after_observation_id": interval.after_observation_id,
                "before_observed_at": interval.before_observed_at,
                "after_observed_at": interval.after_observed_at,
                "network_id": network_id,
                "dataset_id": dataset_id,
                "datasource_id": after[0].datasource_id,
                "profile_id": after[1].profile_id,
                "source_signature": interval.source_signature,
                "sample_contract_version": after[1].sample_contract_version,
                "evaluator_version": after[1].evaluator_version,
                "before_assessment_digest": before[1].policy_digest,
                "after_assessment_digest": after[1].policy_digest,
                "endpoint_policy_digest": interval.endpoint_policy_digest,
                "comparison_policy_digest": interval.comparison_policy_digest,
                "elapsed_seconds": interval.elapsed_seconds,
                "gap_state": interval.gap_state,
                "reset_state": reset_state,
                "baseline_state": interval.baseline_state,
                "reset_witness_json": json.dumps({
                    item.item_id: {
                        "witness": item.reset_evidence.witness,
                        "before": item.reset_evidence.before_value,
                        "after": item.reset_evidence.after_value,
                    }
                    for item in items if item.reset_evidence
                }, sort_keys=True),
                "reasons_json": json.dumps(interval.compatibility.reasons),
                "comparable": int(interval.compatibility.comparable),
                "item_count": len(items),
                "created_at": None,
                "before_retained": 1,
                "after_retained": 1,
                "derived_items": items,
                "filtered_item_count": 0,
            }, []

    def roster_rows(self, *, network_id: str, limit: int, offset: int
                    ) -> tuple[list[dict], int]:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            total = connection.execute(
                "SELECT COUNT(DISTINCT device_id) FROM device_last_known WHERE network_id=?",
                (network_id,),
            ).fetchone()[0]
            rows = connection.execute(
                """SELECT device_id FROM device_last_known WHERE network_id=?
                   GROUP BY device_id ORDER BY device_id LIMIT ? OFFSET ?""",
                (network_id, limit, offset),
            ).fetchall()
            return [self._roster_device_rows(connection, network_id, row["device_id"])
                    for row in rows], total

    def roster_snapshot(self, *, network_id: str, assessment_id: str) -> tuple[dict | None, list[dict], list[dict]]:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            assessment = connection.execute(
                """SELECT a.assessment_id, o.observation_id, o.network_id, o.observed_at
                   FROM assessments a JOIN observations o USING (observation_id)
                   WHERE a.assessment_id=?""", (assessment_id,),
            ).fetchone()
            if assessment is None:
                return None, [], []
            if assessment["network_id"] != network_id:
                raise ValueError("Assessment does not belong to network")
            findings = [dict(row) for row in connection.execute(
                """SELECT rule_id, device_ids_json FROM findings WHERE assessment_id=?
                   AND scope='device' AND rule_id IN ('device.missing', 'device.offline')""",
                (assessment_id,),
            )]
            candidates = {row["device_id"]: {
                "deviceId": row["device_id"], "fields": [], "conflicts": [],
                "expectedLabel": None, "rosterState": "untracked",
                "lastEndpointPresenceAt": None, "observed": False,
            } for row in connection.execute(
                """SELECT device_id FROM device_last_known WHERE network_id=?
                   UNION SELECT device_id FROM expected_devices WHERE network_id=?
                   UNION SELECT device_id FROM device_samples WHERE observation_id=?""",
                (network_id, network_id, assessment["observation_id"]),
            )}
            for finding in findings:
                for device_id in json.loads(finding["device_ids_json"]):
                    candidates.setdefault(device_id, {
                        "deviceId": device_id, "fields": [], "conflicts": [],
                        "expectedLabel": None, "rosterState": "untracked",
                        "lastEndpointPresenceAt": None, "observed": False,
                    })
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
                (assessment["observation_id"], network_id),
            ):
                if row["device_id"] in candidates:
                    candidates[row["device_id"]]["lastEndpointPresenceAt"] = row["last_seen"]
                    candidates[row["device_id"]]["observed"] = bool(row["observed"])
            self._attach_roster_eui_aliases(connection, network_id, candidates)
            return dict(assessment), list(candidates.values()), findings

    @staticmethod
    def _attach_roster_eui_aliases(connection: sqlite3.Connection, network_id: str,
                                   records: dict[str, dict]) -> None:
        if not records or not _table_exists(connection, "roster_eui_aliases"):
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
        expected_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(expected_devices)")
        }
        if {"updated_at", "revision", "reason", "expected_since", "change_source"} <= expected_columns:
            expected = connection.execute(
                """SELECT label, roster_state, updated_at, revision, reason, expected_since,
                          change_source FROM expected_devices
                   WHERE network_id=? AND device_id=?""",
                (network_id, device_id),
            ).fetchone()
        else:
            legacy = connection.execute(
                """SELECT label, roster_state FROM expected_devices
                   WHERE network_id=? AND device_id=?""",
                (network_id, device_id),
            ).fetchone()
            expected = ({
                "label": legacy["label"], "roster_state": legacy["roster_state"],
                "updated_at": None, "revision": 0, "reason": None,
                "expected_since": None, "change_source": "legacy",
            } if legacy else None)
        tables = {
            row["name"] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        network_revision_row = (
            connection.execute(
                "SELECT revision FROM network_roster_revisions WHERE network_id=?",
                (network_id,),
            ).fetchone()
            if "network_roster_revisions" in tables else None
        )
        last_event = (
            connection.execute(
                """SELECT event_id, action, reason, occurred_at, origin, actor
                   FROM roster_lifecycle_events WHERE network_id=? AND device_id=?
                   ORDER BY occurred_at DESC, event_id DESC LIMIT 1""",
                (network_id, device_id),
            ).fetchone()
            if "roster_lifecycle_events" in tables else None
        )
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

    def roster_device_row(
        self, *, network_id: str, device_id: str, assessment_id: str | None = None
    ) -> dict | None:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            data = self._roster_device_rows(connection, network_id, device_id)
            if assessment_id is not None:
                assessment = connection.execute(
                    """SELECT a.assessment_id, o.observation_id, o.network_id
                       FROM assessments a JOIN observations o USING (observation_id)
                       WHERE a.assessment_id=?""",
                    (assessment_id,),
                ).fetchone()
                if assessment is None:
                    raise ValueError("Assessment not found")
                if assessment["network_id"] != network_id:
                    raise ValueError("Assessment does not belong to network")
                present = connection.execute(
                    """SELECT 1 FROM device_samples
                       WHERE observation_id=? AND device_id=?""",
                    (assessment["observation_id"], device_id),
                ).fetchone() is not None
                finding = connection.execute(
                    """SELECT rule_id FROM findings
                       WHERE assessment_id=? AND scope='device'
                         AND rule_id IN ('device.missing', 'device.offline')
                         AND EXISTS (SELECT 1 FROM json_each(findings.device_ids_json)
                                     WHERE json_each.value=?) LIMIT 1""",
                    (assessment_id, device_id),
                ).fetchone()
                data["contextAssessmentId"] = assessment_id
                data["contextObservationId"] = assessment["observation_id"]
                data["presenceState"] = (
                    "observed" if present else
                    finding["rule_id"].removeprefix("device.") if finding else "not-assessed"
                )
                return data if (
                    data["fields"] or data["designated"] or data["lastEndpointPresenceAt"] or present
                ) else None
            return data if data["fields"] or data["designated"] or data["lastEndpointPresenceAt"] else None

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

    def comparison_row(
        self, comparison_id: str, *, limit: int, offset: int,
        scope: str = "all", result: str = "all", q: str = "",
        matching_device_ids: list[str] | None = None,
        sort: str = "subject", direction: str = "ascending",
    ) -> tuple[dict, list[dict]] | None:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            return self._comparison_page_on_connection(
                connection,
                comparison_id_value=comparison_id,
                limit=limit,
                offset=offset,
                scope=scope,
                result=result,
                q=q,
                matching_device_ids=matching_device_ids,
                sort=sort,
                direction=direction,
            )

    def _auto_compare(
        self,
        connection: sqlite3.Connection,
        observation: Observation,
        assessment: Assessment,
        *,
        allowed_assessment_ids: frozenset[str] | None = None,
        reserved_comparison_ids: frozenset[str] | None = None,
        enforce_retention: bool = True,
        history: _RetainedHistory | None = None,
    ) -> tuple[int, int]:
        if observation.completeness is not Completeness.COMPLETE:
            return (0, 0)
        try:
            after_time = self._utc_instant(observation.observed_at)
        except sqlite3.DatabaseError:
            raise
        candidates = [
            dict(row) for row in connection.execute(
                """SELECT a.assessment_id, a.assessed_at, a.network_roster_revision,
                          o.observation_id, o.observed_at, o.completeness
                   FROM assessments a JOIN observations o USING (observation_id)
                   WHERE o.network_id=? AND o.dataset_id=?""",
                (observation.network_id, observation.dataset_id),
            )
        ]
        if allowed_assessment_ids is not None:
            candidates = [
                row for row in candidates
                if row["assessment_id"] in allowed_assessment_ids
            ]
        try:
            candidate_times = {
                row["assessment_id"]: (
                    self._utc_instant(row["observed_at"]),
                    self._utc_instant(row["assessed_at"]),
                )
                for row in candidates
            }
        except sqlite3.DatabaseError:
            raise
        if any(
            row["observation_id"] != observation.observation_id
            and candidate_times[row["assessment_id"]][0] == after_time
            for row in candidates
        ):
            return (0, 0)

        candidates.sort(key=self._assessment_order_key, reverse=True)
        candidates = self.preferred_assessments_on_connection(
            connection, candidates
        )
        adjacent = next(
            (row for row in candidates
             if row["completeness"] == "complete"
             and candidate_times[row["assessment_id"]][0] < after_time),
            None,
        )
        target_ids = []
        if adjacent:
            target_ids.append(adjacent["assessment_id"])
        for interval in COMPARISON_INTERVALS:
            try:
                candidate = resolve_interval_candidate(
                    candidates, after_observed_at=observation.observed_at,
                    interval=interval, complete_only=True,
                )
            except ValueError as exc:
                raise sqlite3.DatabaseError(
                    "Invalid stored health interval metadata"
                ) from exc
            if candidate is not None:
                target_ids.append(candidate["assessment_id"])
        unique_target_ids = list(dict.fromkeys(target_ids))
        after: tuple[Observation, Assessment] | None = None
        policy = ComparisonPolicy()
        stored_count = 0
        deferred_count = 0
        for before_assessment_id in unique_target_ids:
            if allowed_assessment_ids is not None and (
                before_assessment_id not in allowed_assessment_ids
                or assessment.assessment_id not in allowed_assessment_ids
            ):
                continue
            expected_id = comparison_id(
                before_assessment_id, assessment.assessment_id, policy
            )
            present = connection.execute(
                """SELECT comparison_version, comparison_policy_digest
                   FROM comparisons WHERE comparison_id=?""",
                (expected_id,),
            ).fetchone()
            if present:
                if (present["comparison_version"] != COMPARISON_VERSION
                        or present["comparison_policy_digest"] != policy.digest):
                    raise sqlite3.DatabaseError(
                        "Stored health comparison identity has inconsistent policy metadata"
                    )
                continue
            if (
                reserved_comparison_ids is not None
                and expected_id not in reserved_comparison_ids
            ):
                deferred_count += 1
                continue
            if not enforce_retention and int(
                connection.execute(
                    "SELECT COUNT(*) FROM comparisons"
                ).fetchone()[0]
            ) >= 2000:
                deferred_count += 1
                continue
            before = self._endpoint(connection, before_assessment_id, history=history)
            if before is None:
                raise sqlite3.DatabaseError(
                    "Retained comparison baseline could not be reconstructed"
                )
            if after is None:
                after = self._endpoint(connection, assessment.assessment_id, history=history)
            if after is None:
                raise sqlite3.DatabaseError(
                    "Retained comparison endpoint could not be reconstructed"
                )
            interval, items = self._derive_pair(connection, before, after, history=history)
            if enforce_retention:
                self._store_comparison(
                    connection, before, after, interval, items
                )
            else:
                self._store_comparison(
                    connection,
                    before,
                    after,
                    interval,
                    items,
                    enforce_retention=False,
                )
            stored_count += 1
        return stored_count, deferred_count

    def reconcile_current_assessments(self, active_dataset_ids: tuple[str, ...]) -> int:
        if not active_dataset_ids:
            raise ValueError("At least one active dataset ID is required")
        placeholders = ", ".join("?" for _ in active_dataset_ids)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"DELETE FROM current_assessments WHERE dataset_id NOT IN ({placeholders})",
                active_dataset_ids,
            )
            connection.commit()
            return cursor.rowcount
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _insert_observation(
        self, connection: sqlite3.Connection, observation: Observation
    ) -> bool:
        cursor = connection.execute(
            """INSERT OR IGNORE INTO observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                "INSERT INTO device_samples VALUES (?, ?, ?, ?, ?, ?)",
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
                "INSERT OR IGNORE INTO relationships VALUES (?, ?, ?)",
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
                source_file, metric_kind, denominator_kind)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                (
                    observation.observation_id,
                    metric.device_id,
                    metric.metric,
                    metric.value,
                    metric.unit,
                    metric.denominator,
                    metric.source_file,
                    METRIC_CATALOG.get(metric.metric, ("legacy-unknown", "", None, None))[0],
                    METRIC_CATALOG.get(metric.metric, ("", "", "legacy-unknown", None))[2] or "none",
                )
                for metric in observation.metrics
            ),
        )
        return True

    def _insert_assessment(
        self, connection: sqlite3.Connection, assessment: Assessment
    ) -> bool:
        cursor = connection.execute(
            """INSERT OR IGNORE INTO assessments
               (assessment_id, observation_id, policy_version, policy_digest,
                evaluator_version, profile_id, status, confidence, coverage_json,
                assessed_at, sample_contract_version, health_policy_digest,
                roster_context_digest, network_roster_revision,
                presence_input_digest, reproduction_context_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                assessment.assessment_id,
                assessment.observation_id,
                assessment.policy_version,
                assessment.policy_digest,
                assessment.evaluator_version,
                assessment.profile_id,
                assessment.status.value,
                assessment.confidence.value,
                json.dumps(assessment.coverage, sort_keys=True),
                assessment.assessed_at,
                assessment.sample_contract_version,
                assessment.health_policy_digest,
                assessment.roster_context_digest,
                assessment.network_roster_revision,
                assessment.presence_input_digest,
                json.dumps(assessment.reproduction_context, sort_keys=True),
            ),
        )
        if cursor.rowcount == 0:
            return False
        connection.executemany(
            "INSERT INTO findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    assessment.assessment_id,
                    finding.finding_id,
                    finding.rule_id,
                    finding.status.value,
                    finding.scope.value,
                    int(finding.rank),
                    finding.title,
                    finding.summary,
                    finding.why_it_matters,
                    json.dumps(finding.evidence, sort_keys=True),
                    finding.confidence.value,
                    finding.action,
                    finding.verify,
                    json.dumps(finding.source_files),
                    json.dumps(finding.device_ids),
                    json.dumps(finding.relationship_ids),
                )
                for finding in assessment.findings
            ),
        )
        return True

    @staticmethod
    def _file_absence_witness(network_id, datasource_id, sources):
        from td_health_unified import witness_for_sources

        domain = {
            "otbr-cli": "otbr-cli",
            "otbr-restapi": "otbr-restapi",
            "multi-source": "otbr-cli",
        }.get(datasource_id)
        return witness_for_sources(network_id, sources, domain) if domain else None

    @staticmethod
    def _retained_dataset(
        dataset_id: str, datasource_id: str, profile_id: str, sample_contract: str,
    ) -> HealthDataset:
        manifest = load_health_manifest()
        if dataset_id in manifest.datasets:
            return manifest.dataset(dataset_id)
        from td_health_manifest_history import load_manifest_history

        source = load_manifest_history().resolve_source(
            dataset_id, datasource_id, profile_id, sample_contract,
        )
        if source.dataset is None:
            raise sqlite3.DatabaseError(f"Unsupported retained health contract: {source.reason}")
        return source.dataset

    @staticmethod
    def _retained_observation(
        connection: sqlite3.Connection, assessment_row: sqlite3.Row,
        *, source_dataset: HealthDataset | None = None,
        history: _RetainedHistory | None = None,
    ) -> Observation:
        dataset, context = SQLiteHealthStore._resolve_retained_contract(
            assessment_row, source_dataset=source_dataset, history=history,
        )
        slot = history.contract_slot(dataset) if history is not None else 0
        key = (assessment_row["observation_id"], assessment_row["sample_contract_version"], slot)
        observation = history.bodies.get(key) if history is not None else None
        if observation is None:
            if history is not None:
                observation = history.preparation.load_observation(
                    assessment_row, dataset, lambda: history.input_digest(assessment_row),
                )
                if observation is not None:
                    history.release_prepared_samples(assessment_row["observation_id"])
            if observation is None:
                if history is not None:
                    history.preparation.event("observation-reconstructed")
                observation = SQLiteHealthStore._reconstruct_retained_samples(
                    connection, assessment_row, dataset, history=history,
                )
            if history is not None:
                history.bodies[key] = observation
        validation_key = (assessment_row["assessment_id"], slot, source_dataset is not None)
        if history is None or validation_key not in history.validated_rows:
            SQLiteHealthStore._validate_retained_assessment_context(
                assessment_row, dataset, context, observation,
                prepared=history.prepared_contracts.get(slot) if history is not None else None,
            )
            if history is not None:
                history.validated_rows.add(validation_key)
                history.preparation.event("assessment-validated")
        if history is not None:
            admissions = history.admissions.setdefault(assessment_row["assessment_id"], [])
            if not any(entry.selected_dataset == source_dataset for entry in admissions):
                admissions.append(_RetainedAdmission(source_dataset, dataset, context))
            if (history.publish
                    and (history.publish_observation_ids is None
                         or assessment_row["observation_id"] in history.publish_observation_ids)
                    and history.preparation.observation_record(assessment_row, dataset) is None):
                history.preparation.publish_observation(
                    assessment_row, dataset, observation, history.input_digest(assessment_row),
                )
        return observation

    @staticmethod
    def _resolve_retained_contract(
        assessment_row: sqlite3.Row, *, source_dataset: HealthDataset | None = None,
        history: _RetainedHistory | None = None,
    ) -> tuple[HealthDataset, dict | None]:
        if history is not None:
            for entry in history.admissions.get(assessment_row["assessment_id"], ()):
                if entry.selected_dataset == source_dataset:
                    return entry.effective_dataset, entry.context
        if source_dataset is not None:
            dataset = source_dataset
        elif history is None:
            dataset = SQLiteHealthStore._retained_dataset(
                assessment_row["dataset_id"], assessment_row["datasource_id"],
                assessment_row["profile_id"], assessment_row["sample_contract_version"],
            )
        elif assessment_row["dataset_id"] in history.manifest.datasets:
            dataset = history.manifest.dataset(assessment_row["dataset_id"])
        else:
            source = history.resolver.resolve_source(
                assessment_row["dataset_id"], assessment_row["datasource_id"],
                assessment_row["profile_id"], assessment_row["sample_contract_version"],
            )
            if source.dataset is None:
                raise sqlite3.DatabaseError(f"Unsupported retained health contract: {source.reason}")
            dataset = source.dataset
        if (
            dataset.dataset_id != assessment_row["dataset_id"]
            or dataset.datasource_id != assessment_row["datasource_id"]
        ):
            raise sqlite3.DatabaseError("Stored observation source/dataset identity mismatch")
        context = None
        if assessment_row["sample_contract_version"] == "comparison-v1-unified":
            from td_health_unified import validate_recipe
            from td_health_manifest_history import _profile
            try:
                context = json.loads(assessment_row["reproduction_context_json"])
                retained_profile = dict(context["healthProfile"])
                profile_id = retained_profile.pop("profileId")
                retained_dataset = replace(
                    dataset,
                    unified_recipe=validate_recipe(context["unifiedHealth"]["recipe"]),
                    health_profile=_profile(profile_id, retained_profile),
                )
                if retained_dataset != dataset:
                    if source_dataset is not None:
                        raise ValueError("Retained Unified recipe contradicts the selected source contract")
                    from td_health_manifest_history import load_manifest_history
                    matching_candidates = (
                        history.matching_candidates if history is not None
                        else load_manifest_history().matching_candidates
                    )
                    candidates = matching_candidates(
                        retained_dataset.dataset_id, retained_dataset.datasource_id,
                        retained_dataset.health_profile.profile_id, "comparison-v1-unified",
                    )
                    if not any(candidate.dataset == retained_dataset for candidate in candidates):
                        raise ValueError("Unsupported retained Unified recipe/profile contract")
                    dataset = retained_dataset
            except (TypeError, KeyError, ValueError) as exc:
                raise sqlite3.DatabaseError("Invalid retained Unified recipe/profile") from exc
        if dataset.unified_recipe is not None:
            from td_health_unified import _prepare_contract, validate_context
            prepared = history.prepared_contract(dataset) if history is not None else _prepare_contract(dataset)
            try:
                if context is None:
                    context = json.loads(assessment_row["reproduction_context_json"])
                validate_context(context, dataset, prepared=prepared)
            except (TypeError, ValueError) as exc:
                raise sqlite3.DatabaseError("Invalid retained Unified health contract") from exc
            if history is not None:
                history.prepared_contracts[history.contract_slot(dataset)] = prepared
        return dataset, context

    @staticmethod
    def _reconstruct_retained_samples(
        connection: sqlite3.Connection, assessment_row: sqlite3.Row, dataset: HealthDataset,
        *, history: _RetainedHistory | None = None,
    ) -> Observation:
        safe_sources = {
            *dataset.files,
            dataset.health_profile.identity_file,
            *dataset.health_profile.required_outcomes,
        }
        if dataset.unified_recipe is not None:
            from td_health_unified import safe_sources as unified_sources
            safe_sources.update(unified_sources(dataset))
            from td_health_unified import sample_sources
            safe_sample_sources = sample_sources(dataset)
        else:
            safe_sample_sources = safe_sources

        def source_files(raw: str) -> tuple[str, ...]:
            try:
                values = json.loads(raw)
            except (TypeError, json.JSONDecodeError) as exc:
                raise sqlite3.DatabaseError("Invalid stored source filename list") from exc
            if not isinstance(values, list) or not all(
                isinstance(value, str) and value in safe_sample_sources for value in values
            ):
                raise sqlite3.DatabaseError("Stored sample references an undeclared source")
            return tuple(values)

        try:
            SQLiteHealthStore._utc_instant(assessment_row["observed_at"])
            SQLiteHealthStore._utc_instant(assessment_row["ingested_at"])
            completeness = Completeness(assessment_row["completeness"])
        except (ValueError, sqlite3.DatabaseError) as exc:
            raise sqlite3.DatabaseError("Invalid stored observation metadata") from exc
        sources = tuple(
            SourceEvidence(
                item["filename"], item["digest"], item["kind"], item["state"],
                item["source_observed_at"],
            )
            for item in _retained_samples(
                connection, "observation_sources", assessment_row["observation_id"], history=history,
            )
        )
        for item in sources:
            if item.filename not in safe_sources:
                raise sqlite3.DatabaseError("Stored observation references an undeclared source")
            if item.source_observed_at is not None:
                SQLiteHealthStore._utc_instant(item.source_observed_at)
        if dataset.unified_recipe is not None:
            from td_health_unified import digest
            originals = [
                dict(filename=s.filename, digest=s.digest, kind=s.kind, state=s.state,
                     sourceObservedAt=s.source_observed_at)
                for s in sources if s.filename in unified_sources(dataset)
            ]
        verified_source_digest = hashlib.sha256(
            "\0".join(
                f"{item.filename}:{item.digest}"
                for item in sorted(sources, key=lambda source: source.filename)
            ).encode("utf-8")
        ).hexdigest()
        if dataset.unified_recipe is not None:
            verified_source_digest = digest(originals)
        if verified_source_digest != assessment_row["source_set_digest"]:
            raise sqlite3.DatabaseError("Stored observation source digest is inconsistent")
        devices: list[DeviceSample] = []
        for item in _retained_samples(
            connection, "device_samples", assessment_row["observation_id"], history=history,
        ):
            try:
                device_id = device_id_from_ext_address(
                    item["device_id"].removeprefix("extaddr:")
                )
            except ValueError as exc:
                raise sqlite3.DatabaseError("Invalid stored device identity") from exc
            if device_id != item["device_id"]:
                raise sqlite3.DatabaseError("Noncanonical stored device identity")
            devices.append(
                DeviceSample(
                    device_id,
                    device_id.removeprefix("extaddr:"),
                    item["role"],
                    item["state"],
                    bool(item["is_border_router"]),
                    source_files(item["source_files_json"]),
                )
            )
        relationships: list[RelationshipSample] = []
        for item in _retained_samples(
            connection, "relationship_samples", assessment_row["observation_id"], history=history,
        ):
            endpoints = (item["from_device_id"], item["to_device_id"])
            try:
                if any(
                    device_id_from_ext_address(
                        device_id.removeprefix("extaddr:")
                    ) != device_id
                    for device_id in endpoints
                ):
                    raise ValueError("noncanonical endpoint")
            except (AttributeError, ValueError) as exc:
                raise sqlite3.DatabaseError("Invalid stored relationship endpoint")
            if endpoints[0] == endpoints[1]:
                raise sqlite3.DatabaseError("Self relationship endpoint")
            numeric_values = (
                item["average_rssi"], item["last_rssi"], item["link_margin"],
                item["frame_error_rate"], item["message_error_rate"],
                item["queued_message_count"],
            )
            if any(
                value is not None and not math.isfinite(float(value))
                for value in numeric_values
            ):
                raise sqlite3.DatabaseError("Non-finite stored relationship sample")
            if item["queued_message_count"] is not None and item["queued_message_count"] < 0:
                raise sqlite3.DatabaseError("Negative stored queue count")
            if item["link_quality_in"] is not None and item["link_quality_in"] not in {0, 1, 2, 3}:
                raise sqlite3.DatabaseError("Invalid stored inbound link quality")
            if item["link_quality_out"] is not None and item["link_quality_out"] not in {0, 1, 2, 3}:
                raise sqlite3.DatabaseError("Invalid stored outbound link quality")
            relationships.append(
                RelationshipSample(
                    item["relationship_id"], item["relationship_type"],
                    item["from_device_id"], item["to_device_id"],
                    item["link_quality_in"], item["link_quality_out"],
                    item["average_rssi"], item["last_rssi"], item["link_margin"],
                    item["frame_error_rate"], item["message_error_rate"],
                    item["reporter_device_id"], source_files(item["source_files_json"]),
                    item["queued_message_count"],
                )
            )
        metrics: list[MetricSample] = []
        metric_units = {
            "route64Coverage": "flag",
            "totalMacErrorRatio": "ratio",
            "totalMacDiscardRatio": "ratio",
            "parentChanges": "count",
            "partitionIdChanges": "count",
            "betterPartitionAttachAttempts": "count",
            "totalParentPartitionChanges": "count",
            "routerRolePercent": "percent",
            "detachedDisabledPercent": "percent",
            "diagnosticTimeout": "flag",
            "meshdiagTableNotProvided": "flag",
            "observedLinkQuality1Count": "count",
            "observedLinkQuality2Count": "count",
            "observedLinkQuality3Count": "count",
        }
        mac_ratio_metrics = {"totalMacErrorRatio", "totalMacDiscardRatio"}
        for item in _retained_samples(
            connection, "metric_samples", assessment_row["observation_id"], history=history,
        ):
            if (
                device_id_from_ext_address(
                    item["device_id"].removeprefix("extaddr:")
                ) != item["device_id"]
                or
                not math.isfinite(float(item["value"]))
                or item["denominator"] is not None
                and (
                    not math.isfinite(float(item["denominator"]))
                    or item["denominator"] < 0
                )
                or item["unit"] == "count" and item["value"] < 0
                or item["source_file"] not in safe_sample_sources
            ):
                raise sqlite3.DatabaseError("Invalid stored metric sample")
            if metric_units.get(item["metric"]) != item["unit"]:
                raise sqlite3.DatabaseError("Stored metric unit does not match its contract")
            if (
                item["unit"] == "ratio"
                and (
                    item["denominator"] is None
                    or item["denominator"] <= 0
                    or item["value"] < 0
                    or item["metric"] not in mac_ratio_metrics
                    and item["value"] > 1
                )
                or item["unit"] == "percent"
                and not 0 <= item["value"] <= 100
                or item["unit"] == "flag" and item["value"] not in {0, 1}
            ):
                raise sqlite3.DatabaseError("Stored metric value is outside its contract")
            metrics.append(
                MetricSample(
                    item["device_id"], item["metric"], item["value"], item["unit"],
                    item["denominator"], item["source_file"],
                )
            )
        observation = Observation(
            assessment_row["observation_id"], assessment_row["datasource_id"],
            assessment_row["dataset_id"], assessment_row["network_id"],
            assessment_row["network_name"], assessment_row["observed_at"],
            assessment_row["ingested_at"], completeness,
            assessment_row["source_set_digest"], sources, tuple(devices),
            tuple(relationships), tuple(metrics),
        )
        try:
            source_signature(observation, source_roles_for_dataset(dataset))
        except (UnsupportedSourceContractError, ValueError) as exc:
            raise sqlite3.DatabaseError(
                "Stored observation violates its approved source contract"
            ) from exc
        return observation

    @staticmethod
    def _validate_retained_assessment_context(
        assessment_row: sqlite3.Row, dataset: HealthDataset, context: dict | None,
        observation: Observation, *, prepared: _PreparedContract | None = None,
    ) -> None:
        sources = observation.sources
        if dataset.unified_recipe is not None:
            from td_health_unified import digest, safe_sources, validate_context
            unified_health = context.get("unifiedHealth", {}) if context else {}
            source_time_provenance = {
                item["filename"]: item
                for item in unified_health.get("sourceTimeProvenance", ())
            }
            originals = [
                dict(filename=s.filename, digest=s.digest, kind=s.kind, state=s.state,
                     sourceObservedAt=s.source_observed_at)
                for s in sources if s.filename in safe_sources(dataset)
            ]
            if source_time_provenance:
                for item in originals:
                    provenance = source_time_provenance[item["filename"]]
                    item.update(
                        timeProvenance=provenance["timeProvenance"],
                        sourceObservationKind=provenance["sourceObservationKind"],
                    )
            if context is None or digest(originals) != context["unifiedHealth"]["originalEvidenceFingerprint"]:
                raise sqlite3.DatabaseError("Invalid retained Unified original evidence")
        try:
            if dataset.unified_recipe is not None:
                validate_context(context, dataset, observation, prepared=prepared)
                if (
                    json.loads(assessment_row["coverage_json"]).get("restChildTableCoverage")
                    != context["unifiedHealth"].get("restChildTableCoverage")
                ):
                    raise ValueError("Retained REST child-table coverage differs from its context")
            else:
                context = json.loads(assessment_row["reproduction_context_json"])
            if "restDiagnostics" in context:
                from td_restapi_diagnostic_recovery import validate_retained_recovery
                validate_retained_recovery(
                    context["restDiagnostics"], sources=sources,
                    network_id=observation.network_id,
                )
                if json.loads(assessment_row["coverage_json"]).get("restDiagnostics") != context["restDiagnostics"]:
                    raise ValueError("Retained REST diagnostic coverage differs from its context")
        except (UnsupportedSourceContractError, ValueError) as exc:
            raise sqlite3.DatabaseError(
                "Stored observation violates its approved source contract"
            ) from exc

    @staticmethod
    def _reassessment_inputs(
        connection: sqlite3.Connection, assessment_id: str, *,
        history: _RetainedHistory | None = None,
    ) -> tuple[Observation, Assessment, object, object, dict, EvaluationInputs]:
        from td_health_evaluator import (
            evaluation_inputs_from_payload,
            supports_retained_evaluator_version,
        )
        from td_health_manifest import HealthProfile
        from td_health_policy import HealthPolicy

        row = connection.execute(
            """SELECT a.*, o.datasource_id, o.dataset_id, o.network_id,
                      o.network_name, o.observed_at, o.ingested_at, o.completeness,
                      o.source_set_digest
               FROM assessments a JOIN observations o USING (observation_id)
               WHERE a.assessment_id=?""",
            (assessment_id,),
        ).fetchone()
        if row is None:
            raise ReassessmentBaselineUnavailable(
                "reassessment-baseline-unavailable: current assessment is not retained"
            )
        try:
            context = json.loads(row["reproduction_context_json"])
        except (json.JSONDecodeError, TypeError) as exc:
            raise ReassessmentBaselineUnavailable(
                "reassessment-baseline-unavailable: saved evaluation context is invalid"
            ) from exc
        if (
            not isinstance(context, dict)
            or context.get("schemaVersion") != 2
            or row["evaluator_version"] != context.get("evaluatorVersion")
        ):
            raise ReassessmentBaselineUnavailable(
                "reassessment-baseline-unavailable: refresh health from retained snapshots before changing the roster"
            )
        policy_data = context.get("healthPolicy")
        profile_data = context.get("healthProfile")
        if not isinstance(policy_data, dict) or not isinstance(profile_data, dict):
            raise ReassessmentBaselineUnavailable(
                "reassessment-baseline-unavailable: saved policy or profile is missing"
            )
        try:
            policy = HealthPolicy(
                version=policy_data["version"],
                digest=policy_data["digest"],
                offline_consecutive_complete_observations=policy_data[
                    "offlineConsecutiveCompleteObservations"
                ],
                offline_poor_device_ratio_threshold=policy_data[
                    "offlinePoorDeviceRatioThreshold"
                ],
                thresholds=MappingProxyType({
                    metric: MappingProxyType(dict(bands))
                    for metric, bands in policy_data["thresholds"].items()
                }),
            )
            profile = HealthProfile(
                profile_id=profile_data["profileId"],
                identity_file=profile_data["identityFile"],
                required_outcomes=tuple(profile_data["requiredOutcomes"]),
                coverage=MappingProxyType(dict(profile_data["coverage"])),
                topology_authority=profile_data["topologyAuthority"],
                border_router_authority=profile_data["borderRouterAuthority"],
                input_mode=("unified" if row["sample_contract_version"] == "comparison-v1-unified" else "files"),
                evidence_report=((history.manifest if history is not None else load_health_manifest())
                                 .dataset(row["dataset_id"]).health_profile.evidence_report
                                 if row["sample_contract_version"] == "comparison-v1-unified" else None),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ReassessmentBaselineUnavailable(
                "reassessment-baseline-unavailable: saved policy or profile is invalid"
            ) from exc
        if (
            profile.profile_id != row["profile_id"]
            or policy.digest != row["health_policy_digest"]
        ):
            raise ReassessmentBaselineUnavailable(
                "reassessment-baseline-unavailable: stored policy identity does not match its saved context"
            )
        try:
            evaluation_inputs = evaluation_inputs_from_payload(
                context.get("evaluationInputs")
            )
        except (TypeError, ValueError) as exc:
            raise ReassessmentBaselineUnavailable(
                "reassessment-baseline-unavailable: saved evaluation inputs are invalid"
            ) from exc
        if not isinstance(context.get("presenceInputs"), dict) or (
            context["presenceInputs"].get("sampleContractVersion")
            != row["sample_contract_version"]
        ):
            raise ReassessmentBaselineUnavailable(
                "reassessment-baseline-unavailable: saved sample contract is inconsistent"
            )

        observation = SQLiteHealthStore._retained_observation(connection, row, history=history)
        if not supports_retained_evaluator_version(
            row["dataset_id"], row["sample_contract_version"],
            context.get("evaluatorVersion"),
            unified_health=context.get("unifiedHealth"),
            evaluation_inputs=evaluation_inputs,
        ):
            raise ReassessmentBaselineUnavailable(
                "reassessment-baseline-unavailable: refresh health from retained snapshots before changing the roster"
            )
        original = Assessment(
            assessment_id=row["assessment_id"],
            observation_id=row["observation_id"],
            policy_version=row["policy_version"],
            policy_digest=row["policy_digest"],
            evaluator_version=row["evaluator_version"],
            profile_id=row["profile_id"],
            status=HealthStatus(row["status"]),
            confidence=Confidence(row["confidence"]),
            coverage=json.loads(row["coverage_json"]),
            findings=(),
            assessed_at=row["assessed_at"],
            sample_contract_version=row["sample_contract_version"],
            health_policy_digest=row["health_policy_digest"],
            roster_context_digest=row["roster_context_digest"],
            presence_input_digest=row["presence_input_digest"],
            network_roster_revision=row["network_roster_revision"],
            reproduction_context=context,
        )
        return observation, original, policy, profile, context, evaluation_inputs

    def _reassess_network(
        self, connection: sqlite3.Connection, network_id: str, *, dataset_id: str | None = None,
    ) -> list[dict]:
        from td_health_evaluator import (
            ROSTER_REASSESSMENT_RULE_IDS,
            evaluate_observation,
        )

        pointers = [
            dict(row) for row in connection.execute(
                """SELECT c.dataset_id, c.assessment_id
                   FROM current_assessments c
                   WHERE c.network_id=? ORDER BY c.dataset_id""",
                (network_id,),
            )
        ]
        active_datasets = load_health_manifest().datasets
        pointers = [
            pointer for pointer in pointers
            if pointer["dataset_id"] in active_datasets
            and (dataset_id is None or pointer["dataset_id"] == dataset_id)
        ]
        current_revision_row = connection.execute(
            "SELECT revision FROM network_roster_revisions WHERE network_id=?",
            (network_id,),
        ).fetchone()
        network_revision = int(current_revision_row["revision"]) if current_revision_row else 0
        history = _RetainedHistory(connection, network_id)
        self.preparation_stats = history.preparation.stats
        roster_records = [
            {
                "deviceId": row["device_id"],
                "rosterState": row["roster_state"],
                "revision": row["revision"],
                "expectedSince": row["expected_since"],
            }
            for row in connection.execute(
                """SELECT device_id, roster_state, revision, expected_since
                   FROM expected_devices WHERE network_id=? ORDER BY device_id""",
                (network_id,),
            )
        ]
        revisions: list[dict] = []
        for pointer in pointers:
            (
                observation,
                previous,
                policy,
                profile,
                old_context,
                old_evaluation_inputs,
            ) = self._reassessment_inputs(
                connection, pointer["assessment_id"], history=history,
            )
            # Absence history is re-derived below; only a missing roster blocks reassessment.
            if (
                old_evaluation_inputs.roster.state is EvaluationInputState.UNAVAILABLE
                and previous.sample_contract_version != "comparison-v1-unified"
            ):
                raise ReassessmentBaselineUnavailable(
                    "reassessment-baseline-unavailable: historical roster context is unavailable; refresh health from retained snapshots"
                )
            witness = (
                old_context["unifiedHealth"]["absenceWitness"]
                if previous.sample_contract_version == "comparison-v1-unified"
                else self._file_absence_witness(
                    network_id, observation.datasource_id, observation.sources,
                )
            )
            endpoint = self._utc_instant(
                witness["sourceObservedAt"] if witness is not None else observation.observed_at
            )
            observed_ids = frozenset(device.device_id for device in observation.devices)
            expected_ids: set[str] = set()
            prior_absences: dict[str, int] = {}
            for record in roster_records:
                if record["rosterState"] != "expected":
                    continue
                epoch = (
                    self._utc_instant(record["expectedSince"])
                    if record["expectedSince"] is not None
                    else None
                )
                if epoch is not None and epoch > endpoint:
                    continue
                device_id = record["deviceId"]
                expected_ids.add(device_id)
            roster_context = {
                "schemaVersion": 1,
                "networkId": network_id,
                "networkRosterRevision": network_revision,
                "records": roster_records,
            }
            evaluation_inputs = replace(
                old_evaluation_inputs,
                roster=EvaluationInputDomain(EvaluationInputState.AVAILABLE),
                expected_device_ids=frozenset(expected_ids),
                absence_history=EvaluationInputDomain(EvaluationInputState.AVAILABLE),
                prior_complete_absences=prior_absences,
                roster_context=roster_context,
                history_boundary=None,
            )
            unified_health = old_context.get("unifiedHealth")
            if previous.sample_contract_version == "comparison-v1-unified":
                prior_absences, available, positives = self._unified_absences(
                    connection, network_id=network_id, witness=unified_health["absenceWitness"],
                    expected_records=roster_records,
                    history=history,
                )
                unified_health = {
                    **unified_health, "positiveDeviceIds": sorted(positives - observed_ids),
                    "absenceOrderingAvailable": available,
                }
                evaluation_inputs = replace(
                    evaluation_inputs,
                    absence_history=EvaluationInputDomain(EvaluationInputState.AVAILABLE)
                    if available else EvaluationInputDomain(
                        EvaluationInputState.UNAVAILABLE, ("absence-witness-unavailable",)),
                    prior_complete_absences=prior_absences if available else None,
                )
            else:
                prior_absences, available, positives = self._unified_absences(
                    connection, network_id=network_id, witness=witness,
                    expected_records=roster_records, file_mode=True,
                    history=history,
                )
                available = available and not ((expected_ids - observed_ids) & positives)
                prior_absences = {
                    device_id: count for device_id, count in prior_absences.items()
                    if device_id in expected_ids - observed_ids
                }
                evaluation_inputs = replace(
                    evaluation_inputs,
                    absence_history=EvaluationInputDomain(EvaluationInputState.AVAILABLE)
                    if available else EvaluationInputDomain(
                        EvaluationInputState.UNAVAILABLE, ("absence-witness-unavailable",)),
                    prior_complete_absences=prior_absences if available else None,
                )
            previous_findings = [
                Finding(
                    item["finding_id"], item["rule_id"], HealthStatus(item["status"]),
                    FindingScope(item["scope"]), FindingRank(item["rank"]),
                    item["title"], item["summary"], item["why_it_matters"],
                    tuple(json.loads(item["device_ids_json"])),
                    tuple(json.loads(item["relationship_ids_json"])),
                    json.loads(item["evidence_json"]), Confidence(item["confidence"]),
                    item["action"], item["verify"], "", "",
                    tuple(json.loads(item["source_files_json"])),
                )
                for item in connection.execute(
                    "SELECT * FROM findings WHERE assessment_id=?",
                    (previous.assessment_id,),
                )
                if item["rule_id"] not in ROSTER_REASSESSMENT_RULE_IDS
            ]
            assessment = evaluate_observation(
                observation,
                policy,
                profile=profile,
                expected_device_ids=frozenset(expected_ids),
                prior_complete_absences=prior_absences,
                assessed_at=datetime.now(timezone.utc).isoformat(),
                roster_context=roster_context,
                network_roster_revision=network_revision,
                history_boundary=None,
                evaluation_inputs=evaluation_inputs,
                sample_contract_version=previous.sample_contract_version,
                unified_health=unified_health,
                rest_diagnostics=old_context.get("restDiagnostics"),
                retained_assessment=replace(previous, findings=tuple(previous_findings)),
                evaluator_version=previous.evaluator_version,
            )
            assessment_created = self._insert_assessment(connection, assessment)
            if assessment_created:
                history.register(assessment.assessment_id)
            self.consider_native_preference(
                connection, assessment.assessment_id
            )
            if assessment_created:
                self._auto_compare(connection, observation, assessment, history=history)
            self._set_current_assessment(
                connection, network_id, pointer["dataset_id"]
            )
            revisions.append({
                "datasetId": pointer["dataset_id"],
                "previousAssessmentId": previous.assessment_id,
                "assessmentId": assessment.assessment_id,
                "observationId": observation.observation_id,
            })
        return revisions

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
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in _PURGE_TABLES
        }

    @staticmethod
    def consider_native_preference(
        connection: sqlite3.Connection,
        assessment_id: str,
        *,
        new_observation: bool = False,
    ) -> None:
        """Select a native assessment against the original lineage basis."""
        candidate = connection.execute(
            """SELECT assessment_id, observation_id, network_roster_revision,
                      assessed_at
               FROM assessments WHERE assessment_id=?""",
            (assessment_id,),
        ).fetchone()
        if candidate is None:
            raise sqlite3.DatabaseError("Native preference candidate is missing")
        preference = connection.execute(
            """SELECT observation_id, assessment_id,
                      selection_basis_assessment_id, origin, migration_id
               FROM health_assessment_preferences WHERE observation_id=?""",
            (candidate["observation_id"],),
        ).fetchone()
        if preference is None:
            if not new_observation:
                raise sqlite3.DatabaseError(
                    "Schema-8 assessment preference is missing for retained observation"
                )
            connection.execute(
                """INSERT INTO health_assessment_preferences
                   (observation_id, assessment_id, selection_basis_assessment_id,
                    origin, migration_id)
                   VALUES (?, ?, ?, 'native', NULL)""",
                (
                    candidate["observation_id"],
                    assessment_id,
                    assessment_id,
                ),
            )
            return
        basis = connection.execute(
            """SELECT observation_id, assessment_id, network_roster_revision,
                      assessed_at
               FROM assessments WHERE assessment_id=?""",
            (preference["selection_basis_assessment_id"],),
        ).fetchone()
        selected = connection.execute(
            """SELECT observation_id FROM assessments WHERE assessment_id=?""",
            (preference["assessment_id"],),
        ).fetchone()
        if (
            basis is None
            or selected is None
            or basis["observation_id"] != candidate["observation_id"]
            or selected["observation_id"] != candidate["observation_id"]
            or preference["origin"] == "native"
            and (
                preference["migration_id"] is not None
                or preference["assessment_id"]
                != preference["selection_basis_assessment_id"]
            )
            or preference["origin"] == "migration"
            and (
                preference["migration_id"] is None
                or connection.execute(
                    """SELECT 1 FROM health_assessment_upgrades
                       WHERE source_assessment_id=?
                         AND target_assessment_id=?
                         AND migration_id=?""",
                    (
                        preference["selection_basis_assessment_id"],
                        preference["assessment_id"],
                        preference["migration_id"],
                    ),
                ).fetchone()
                is None
            )
        ):
            raise sqlite3.DatabaseError("Corrupt native assessment preference")
        candidate_key = (
            int(candidate["network_roster_revision"]),
            SQLiteHealthStore._utc_instant(candidate["assessed_at"]),
            candidate["assessment_id"],
        )
        basis_key = (
            int(basis["network_roster_revision"]),
            SQLiteHealthStore._utc_instant(basis["assessed_at"]),
            basis["assessment_id"],
        )
        if candidate_key > basis_key:
            connection.execute(
                """UPDATE health_assessment_preferences
                   SET assessment_id=?, selection_basis_assessment_id=?,
                       origin='native', migration_id=NULL
                   WHERE observation_id=?""",
                (assessment_id, assessment_id, candidate["observation_id"]),
            )

    @staticmethod
    def preferred_assessments_on_connection(
        connection: sqlite3.Connection, rows: list[dict]
    ) -> list[dict]:
        """Select one verified preferred revision per observation."""
        schema_row = connection.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()
        by_observation: dict[str, list[dict]] = {}
        for row in rows:
            by_observation.setdefault(row["observation_id"], []).append(row)
        if schema_row is None or int(schema_row[0] or 0) < 8:
            return [
                max(
                    candidates,
                    key=lambda row: (
                        int(row.get("network_roster_revision", 0)),
                        SQLiteHealthStore._utc_instant(row["assessed_at"]),
                        row["assessment_id"],
                    ),
                )
                for candidates in by_observation.values()
            ]
        preferred: list[dict] = []
        for observation_id, candidates in by_observation.items():
            preference = connection.execute(
                """SELECT assessment_id, selection_basis_assessment_id,
                          origin, migration_id
                   FROM health_assessment_preferences WHERE observation_id=?""",
                (observation_id,),
            ).fetchone()
            if preference is None:
                raise sqlite3.DatabaseError(
                    "Corrupt health store: assessment preference is missing"
                )
            selected = next(
                (
                    candidate for candidate in candidates
                    if candidate["assessment_id"] == preference["assessment_id"]
                ),
                None,
            )
            basis = connection.execute(
                """SELECT observation_id FROM assessments
                   WHERE assessment_id=?""",
                (preference["selection_basis_assessment_id"],),
            ).fetchone()
            if selected is None or basis is None or basis["observation_id"] != observation_id:
                raise sqlite3.DatabaseError(
                    "Corrupt health store: assessment preference crosses observations"
                )
            if preference["origin"] == "native":
                if (
                    preference["migration_id"] is not None
                    or preference["assessment_id"]
                    != preference["selection_basis_assessment_id"]
                ):
                    raise sqlite3.DatabaseError(
                        "Corrupt health store: native assessment lineage is invalid"
                    )
                selected.update(
                    {
                        "migration_source_assessment_id": None,
                        "migration_committed_at": None,
                    }
                )
            elif preference["origin"] == "migration":
                lineage = connection.execute(
                    """SELECT u.source_assessment_id, u.target_assessment_id,
                              u.migration_id, m.committed_at
                       FROM health_assessment_upgrades u
                       JOIN health_history_migrations m USING (migration_id)
                       WHERE u.source_assessment_id=?
                         AND u.target_assessment_id=?
                         AND u.migration_id=?""",
                    (
                        preference["selection_basis_assessment_id"],
                        preference["assessment_id"],
                        preference["migration_id"],
                    ),
                ).fetchone()
                if lineage is None:
                    raise sqlite3.DatabaseError(
                        "Corrupt health store: migrated assessment lineage is invalid"
                    )
                selected.update(
                    {
                        "migration_source_assessment_id": lineage[
                            "source_assessment_id"
                        ],
                        "migration_committed_at": lineage["committed_at"],
                    }
                )
            else:
                raise sqlite3.DatabaseError(
                    "Corrupt health store: assessment preference origin is invalid"
                )
            preferred.append(selected)
        return preferred

    @staticmethod
    def preferred_assessment_for_observation_on_connection(
        connection: sqlite3.Connection, observation_id: str
    ) -> dict:
        """Return a validated preferred endpoint without remapping pinned IDs."""
        candidates = [
            dict(row)
            for row in connection.execute(
                """SELECT a.assessment_id, a.assessed_at,
                          a.network_roster_revision, o.observation_id,
                          o.observed_at
                   FROM assessments a JOIN observations o USING (observation_id)
                   WHERE o.observation_id=?""",
                (observation_id,),
            )
        ]
        preferred = SQLiteHealthStore.preferred_assessments_on_connection(
            connection, candidates
        )
        if len(preferred) != 1:
            raise sqlite3.DatabaseError(
                "Corrupt health store: retained comparison endpoint has no preferred assessment"
            )
        return preferred[0]

    @staticmethod
    def _latest_assessment_id(
        connection: sqlite3.Connection, network_id: str, dataset_id: str
    ) -> str | None:
        rows = connection.execute(
            """SELECT a.assessment_id, a.assessed_at, a.network_roster_revision,
                      o.observation_id, o.observed_at
               FROM assessments a JOIN observations o USING (observation_id)
               WHERE o.network_id=? AND o.dataset_id=?""",
            (network_id, dataset_id),
        ).fetchall()
        preferred = SQLiteHealthStore.preferred_assessments_on_connection(
            connection, [dict(row) for row in rows]
        )
        if not preferred:
            return None
        latest = max(preferred, key=SQLiteHealthStore._assessment_order_key)
        return latest["assessment_id"]

    @staticmethod
    def _set_current_assessment(
        connection: sqlite3.Connection, network_id: str, dataset_id: str
    ) -> None:
        assessment_id = (
            None if dataset_id in RETIRED_HEALTH_RESULT_DATASET_IDS
            and dataset_id not in load_health_manifest().datasets
            else SQLiteHealthStore._latest_assessment_id(connection, network_id, dataset_id)
        )
        if assessment_id is None:
            connection.execute(
                "DELETE FROM current_assessments WHERE network_id=? AND dataset_id=?",
                (network_id, dataset_id),
            )
            return
        connection.execute(
            """INSERT INTO current_assessments(network_id, dataset_id, assessment_id)
               VALUES (?, ?, ?)
               ON CONFLICT(network_id, dataset_id) DO UPDATE SET
                   assessment_id=excluded.assessment_id""",
            (network_id, dataset_id, assessment_id),
        )

    @staticmethod
    def _repair_current_assessments(connection: sqlite3.Connection) -> None:
        datasets = connection.execute(
            "SELECT DISTINCT network_id, dataset_id FROM observations"
        ).fetchall()
        for row in datasets:
            SQLiteHealthStore._set_current_assessment(
                connection, row["network_id"], row["dataset_id"]
            )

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
        if _table_exists(connection, "roster_eui_aliases"):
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

    def purge_retired_results(self, *, dry_run: bool = False) -> dict:
        dataset_ids = tuple(sorted(RETIRED_HEALTH_RESULT_DATASET_IDS))
        if any(dataset_id in load_health_manifest().datasets for dataset_id in dataset_ids):
            raise ValueError("Retired-result purge requires the four-Unified eligibility cutover")
        placeholders = ", ".join("?" for _ in dataset_ids)
        connection = self._connect_existing_write()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise sqlite3.DatabaseError("Health store has foreign key violations")
            counts = {}
            for dataset_id in dataset_ids:
                counts[dataset_id] = {
                    "findings": connection.execute(
                        """SELECT COUNT(*) FROM findings f
                           JOIN assessments a USING(assessment_id)
                           JOIN observations o USING(observation_id) WHERE o.dataset_id=?""",
                        (dataset_id,),
                    ).fetchone()[0],
                    "comparisons": connection.execute(
                        "SELECT COUNT(*) FROM comparisons WHERE dataset_id=?", (dataset_id,),
                    ).fetchone()[0],
                    "comparison_items": connection.execute(
                        """SELECT COUNT(*) FROM comparison_items i
                           JOIN comparisons c USING(comparison_id) WHERE c.dataset_id=?""",
                        (dataset_id,),
                    ).fetchone()[0],
                    "current_assessments": connection.execute(
                        "SELECT COUNT(*) FROM current_assessments WHERE dataset_id=?", (dataset_id,),
                    ).fetchone()[0],
                }
            connection.execute(
                f"""DELETE FROM findings WHERE assessment_id IN (
                    SELECT a.assessment_id FROM assessments a
                    JOIN observations o USING(observation_id)
                    WHERE o.dataset_id IN ({placeholders}))""", dataset_ids,
            )
            connection.execute(
                f"DELETE FROM comparisons WHERE dataset_id IN ({placeholders})", dataset_ids,
            )
            connection.execute(
                f"DELETE FROM current_assessments WHERE dataset_id IN ({placeholders})", dataset_ids,
            )
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise sqlite3.DatabaseError("Retired-result purge violated referential integrity")
            if dry_run:
                connection.rollback()
            else:
                connection.commit()
            return {"datasetIds": list(dataset_ids), "deleted": counts, "dryRun": dry_run}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def purge_before(self, cutoff: datetime, *, dry_run: bool = False) -> PurgeResult:
        if cutoff.tzinfo is None:
            raise ValueError("Purge cutoff must include a timezone")
        cutoff_text = cutoff.astimezone(timezone.utc).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            before = self._table_counts(connection)
            connection.execute(
                """DELETE FROM comparisons
                   WHERE julianday(before_observed_at) < julianday(?)
                      OR julianday(after_observed_at) < julianday(?)""",
                (cutoff_text, cutoff_text),
            )
            connection.execute(
                "DELETE FROM observations WHERE julianday(observed_at) < julianday(?)",
                (cutoff_text,),
            )
            self._repair_current_assessments(connection)
            self._delete_orphans(connection)
            after = self._table_counts(connection)
            deleted = {table: before[table] - after[table] for table in _PURGE_TABLES}
            if dry_run:
                connection.rollback()
            else:
                connection.commit()
            return PurgeResult(cutoff=cutoff_text, deleted=deleted, dry_run=dry_run)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def purge_all(self, *, dry_run: bool = False) -> PurgeResult:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            before = self._table_counts(connection)
            connection.execute("DELETE FROM comparisons")
            connection.execute("DELETE FROM observations")
            connection.execute("DELETE FROM health_history_migrations")
            connection.execute("DELETE FROM expected_devices")
            connection.execute("DELETE FROM roster_mutation_receipts")
            connection.execute("DELETE FROM roster_lifecycle_events")
            connection.execute("DELETE FROM network_roster_revisions")
            self._delete_orphans(connection)
            after = self._table_counts(connection)
            deleted = {table: before[table] - after[table] for table in _PURGE_TABLES}
            if dry_run:
                connection.rollback()
            else:
                connection.commit()
            return PurgeResult(cutoff=None, deleted=deleted, dry_run=dry_run)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def purge_device(
        self,
        device_id: str,
        *,
        network_id: str | None = None,
        dry_run: bool = False,
    ) -> PurgeResult:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            networks = {
                row[0]
                for row in connection.execute(
                    """SELECT DISTINCT o.network_id
                       FROM observations o
                       JOIN device_samples ds ON ds.observation_id=o.observation_id
                       WHERE ds.device_id=?
                       UNION
                       SELECT network_id FROM expected_devices WHERE device_id=?
                       UNION
                       SELECT network_id FROM roster_lifecycle_events WHERE device_id=?""",
                    (device_id, device_id, device_id),
                )
            }
            referenced_observations: set[str] = set()
            assessment_query = """SELECT a.reproduction_context_json,
                                         o.observation_id, o.network_id
                                  FROM assessments a
                                  JOIN observations o USING (observation_id)"""
            assessment_parameters: tuple[object, ...] = ()
            if network_id is not None:
                assessment_query += " WHERE o.network_id=?"
                assessment_parameters = (network_id,)
            for row in connection.execute(
                assessment_query, assessment_parameters
            ):
                if device_id in _context_device_references(
                    row["reproduction_context_json"]
                ):
                    networks.add(row["network_id"])
                    referenced_observations.add(row["observation_id"])
            finding_query = """SELECT f.device_ids_json, o.observation_id,
                                      o.network_id
                               FROM findings f
                               JOIN assessments a USING (assessment_id)
                               JOIN observations o USING (observation_id)"""
            finding_parameters: tuple[object, ...] = ()
            if network_id is not None:
                finding_query += " WHERE o.network_id=?"
                finding_parameters = (network_id,)
            for row in connection.execute(finding_query, finding_parameters):
                if device_id in _finding_device_references(row["device_ids_json"]):
                    networks.add(row["network_id"])
                    referenced_observations.add(row["observation_id"])
            if network_id is None and len(networks) > 1:
                raise ValueError(
                    "Device exists in multiple networks; specify --network"
                )
            selected_network = network_id or (next(iter(networks)) if networks else None)
            before = self._table_counts(connection)
            values: tuple[object, ...]
            network_clause = ""
            if selected_network is None:
                values = (device_id,)
            else:
                network_clause = " AND o.network_id=?"
                values = (device_id, selected_network)
            affected_observations = {
                row[0]
                for row in connection.execute(
                    f"""SELECT DISTINCT o.observation_id
                        FROM observations o
                        WHERE (
                            EXISTS (SELECT 1 FROM device_samples ds
                                    WHERE ds.observation_id=o.observation_id
                                      AND ds.device_id=?)
                            OR EXISTS (SELECT 1 FROM metric_samples ms
                                       WHERE ms.observation_id=o.observation_id
                                         AND ms.device_id=?)
                            OR EXISTS (
                                SELECT 1 FROM relationship_samples rs
                                JOIN relationships r
                                  ON r.relationship_id=rs.relationship_id
                                WHERE rs.observation_id=o.observation_id
                                  AND (r.from_device_id=? OR r.to_device_id=?)
                            )
                        ){network_clause}""",
                    (device_id, device_id, device_id, device_id, *values[1:]),
                )
            }
            affected_observations.update(
                observation_id
                for observation_id in referenced_observations
                if selected_network is None
                or connection.execute(
                    "SELECT 1 FROM observations WHERE observation_id=? AND network_id=?",
                    (observation_id, selected_network),
                ).fetchone()
                is not None
            )
            affected_observations = sorted(affected_observations)
            if affected_observations:
                placeholders = ",".join("?" for _ in affected_observations)
                connection.execute(
                    f"DELETE FROM health_observation_preparation WHERE observation_id IN ({placeholders})",
                    affected_observations,
                )
                connection.execute(
                    f"""DELETE FROM health_pair_preparation
                        WHERE before_observation_id IN ({placeholders})
                        OR after_observation_id IN ({placeholders})""",
                    (*affected_observations, *affected_observations),
                )
                connection.execute(
                    f"""DELETE FROM comparisons WHERE before_observation_id IN ({placeholders})
                        OR after_observation_id IN ({placeholders})""",
                    (*affected_observations, *affected_observations),
                )
                connection.execute(
                    f"DELETE FROM assessments WHERE observation_id IN ({placeholders})",
                    affected_observations,
                )
                connection.execute(
                    f"DELETE FROM metric_samples WHERE device_id=? AND observation_id IN ({placeholders})",
                    (device_id, *affected_observations),
                )
                relationship_ids = [
                    row[0]
                    for row in connection.execute(
                        """SELECT relationship_id FROM relationships
                           WHERE from_device_id=? OR to_device_id=?""",
                        (device_id, device_id),
                    )
                ]
                if relationship_ids:
                    relationship_placeholders = ",".join("?" for _ in relationship_ids)
                    connection.execute(
                        f"DELETE FROM relationship_samples WHERE relationship_id IN ({relationship_placeholders}) "
                        f"AND observation_id IN ({placeholders})",
                        (*relationship_ids, *affected_observations),
                    )
                connection.execute(
                    f"DELETE FROM device_samples WHERE device_id=? AND observation_id IN ({placeholders})",
                    (device_id, *affected_observations),
                )
            if selected_network is None:
                connection.execute(
                    "DELETE FROM expected_devices WHERE device_id=?", (device_id,)
                )
                connection.execute(
                    """DELETE FROM roster_mutation_receipts
                       WHERE device_id=?""",
                    (device_id,),
                )
                connection.execute(
                    "DELETE FROM roster_lifecycle_events WHERE device_id=?", (device_id,)
                )
                connection.execute("DELETE FROM device_last_known WHERE device_id=?", (device_id,))
                connection.execute("DELETE FROM device_identity_conflicts WHERE device_id=? OR other_device_id=?",
                                   (device_id, device_id))
            else:
                removed_expectation = connection.execute(
                    "SELECT 1 FROM expected_devices WHERE device_id=? AND network_id=?",
                    (device_id, selected_network),
                ).fetchone()
                connection.execute(
                    "DELETE FROM expected_devices WHERE device_id=? AND network_id=?",
                    (device_id, selected_network),
                )
                connection.execute(
                    """DELETE FROM roster_mutation_receipts
                       WHERE network_id=? AND device_id=?""",
                    (selected_network, device_id),
                )
                connection.execute(
                    "DELETE FROM roster_lifecycle_events WHERE network_id=? AND device_id=?",
                    (selected_network, device_id),
                )
                connection.execute("DELETE FROM device_last_known WHERE device_id=? AND network_id=?",
                                   (device_id, selected_network))
                connection.execute("DELETE FROM device_identity_conflicts WHERE network_id=? AND (device_id=? OR other_device_id=?)",
                                   (selected_network, device_id, device_id))
                if removed_expectation:
                    current = connection.execute(
                        "SELECT revision FROM network_roster_revisions WHERE network_id=?",
                        (selected_network,),
                    ).fetchone()
                    revision = int(current["revision"]) if current else 0
                    connection.execute(
                        """INSERT INTO network_roster_revisions(network_id, revision, updated_at)
                           VALUES (?, ?, ?) ON CONFLICT(network_id) DO UPDATE SET
                           revision=excluded.revision, updated_at=excluded.updated_at""",
                        (selected_network, revision + 1, datetime.now(timezone.utc).isoformat()),
                    )
            if selected_network is None:
                connection.execute("DELETE FROM device_fact_samples WHERE device_id=?", (device_id,))
            else:
                connection.execute(
                    """DELETE FROM device_fact_samples WHERE device_id=? AND observation_id IN
                       (SELECT observation_id FROM observations WHERE network_id=?)""",
                    (device_id, selected_network),
                )
            self._repair_current_assessments(connection)
            self._delete_orphans(connection)
            after = self._table_counts(connection)
            deleted = {table: before[table] - after[table] for table in _PURGE_TABLES}
            if dry_run:
                connection.rollback()
            else:
                connection.commit()
            return PurgeResult(cutoff=None, deleted=deleted, dry_run=dry_run)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def expected_device_ids(self, network_id: str) -> frozenset[str]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                """SELECT device_id FROM expected_devices
                   WHERE network_id=? AND roster_state='expected'""",
                (network_id,),
            )
            return frozenset(row["device_id"] for row in rows)

    def roster_evaluation_inputs(
        self,
        *,
        network_id: str,
        observed_at: str,
        observed_device_ids: frozenset[str],
        datasource_id: str,
        sources: tuple[SourceEvidence, ...],
        unified_health: Mapping | None = None,
    ) -> dict:
        endpoint = self._utc_instant(observed_at)
        witness = (
            unified_health["absenceWitness"] if unified_health is not None
            else self._file_absence_witness(network_id, datasource_id, sources)
        )
        if witness is not None:
            endpoint = self._utc_instant(witness["sourceObservedAt"])
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            revision_row = connection.execute(
                "SELECT revision FROM network_roster_revisions WHERE network_id=?",
                (network_id,),
            ).fetchone()
            network_revision = int(revision_row["revision"]) if revision_row else 0
            roster_rows = [
                dict(row) for row in connection.execute(
                    """SELECT device_id, roster_state, revision, expected_since
                       FROM expected_devices WHERE network_id=? ORDER BY device_id""",
                    (network_id,),
                )
            ]
            context_records = [
                {
                    "deviceId": row["device_id"],
                    "rosterState": row["roster_state"],
                    "revision": row["revision"],
                    "expectedSince": row["expected_since"],
                }
                for row in roster_rows
            ]
            eligible_rows = []
            for row in roster_rows:
                if row["roster_state"] != "expected":
                    continue
                epoch = (
                    self._utc_instant(row["expected_since"])
                    if row["expected_since"] is not None
                    else None
                )
                if epoch is None or epoch <= endpoint:
                    eligible_rows.append((row["device_id"], epoch))
            expected_ids = frozenset(device_id for device_id, _ in eligible_rows)
            prior_absences, available, positives = self._unified_absences(
                connection, network_id=network_id, witness=witness,
                expected_records=context_records, file_mode=unified_health is None,
            )
            if unified_health is None:
                available = available and not ((expected_ids - observed_device_ids) & positives)
                prior_absences = {
                    device_id: count for device_id, count in prior_absences.items()
                    if device_id in expected_ids - observed_device_ids
                }
            return {
                "expectedDeviceIds": expected_ids,
                "priorCompleteAbsences": prior_absences,
                "absenceAvailable": available,
                "witnessPositiveDeviceIds": sorted(positives),
                "networkRosterRevision": network_revision,
                "rosterContext": {
                    "schemaVersion": 1,
                    "networkId": network_id,
                    "networkRosterRevision": network_revision,
                    "records": context_records,
                },
                "historyBoundary": None,
            }

    @staticmethod
    def _unified_absences(
        connection, *, network_id, witness, expected_records, file_mode=False,
        history: _RetainedHistory | None = None,
    ):
        """Count qualified original collections once, never across authority domains."""
        if witness is None:
            return {}, False, frozenset()
        history = history if history is not None else _RetainedHistory(connection, network_id)
        groups = SQLiteHealthStore._qualified_absence_groups(
            history, domain=witness["domain"], file_mode=file_mode,
        )
        return SQLiteHealthStore._count_qualified_absences(
            groups, witness=witness, expected_records=expected_records,
        )

    @staticmethod
    def _qualified_absence_groups(
        history: _RetainedHistory, *, domain: str, file_mode: bool,
    ) -> _AbsenceGroups:
        from td_health_manifest_history import supports_current_sample_contract
        from td_health_unified import witness_for_sources

        connection, network_id = history.connection, history.network_id
        current_datasets = history.manifest.datasets if file_mode else {}

        def current_dataset(row: sqlite3.Row) -> HealthDataset | None:
            dataset = current_datasets.get(row["dataset_id"])
            if (
                dataset is None
                or (dataset.datasource_id, dataset.health_profile.profile_id)
                != (row["datasource_id"], row["profile_id"])
                or not supports_current_sample_contract(
                    row["dataset_id"], row["sample_contract_version"],
                )
            ):
                return None
            return dataset

        state = history.groups.setdefault((domain, file_mode), _QualifiedAbsenceGroup())
        groups = state.groups
        rows = history.rows
        for row in rows[state.offset:]:
            sources = tuple(SourceEvidence(
                item["filename"], item["digest"], item["kind"], item["state"],
                item["source_observed_at"],
            ) for item in _retained_samples(
                connection, "observation_sources", row["observation_id"], history=history,
            ))
            candidate = None
            if row["sample_contract_version"] == "comparison-v1-unified":
                try:
                    dataset = (
                        current_dataset(row) if file_mode
                        else history.manifest.dataset(row["dataset_id"])
                    )
                    if dataset is None:
                        continue
                    from td_health_unified import validate_context
                    original = SQLiteHealthStore._retained_observation(
                        connection, row, source_dataset=dataset if file_mode else None,
                        history=history,
                    )
                    admitted, context = SQLiteHealthStore._resolve_retained_contract(
                        row, source_dataset=dataset if file_mode else None, history=history,
                    )
                    dataset = replace(dataset, unified_recipe=admitted.unified_recipe)
                    retained = validate_context(
                        context, dataset, original, prepared=history.prepared_contract(dataset),
                    )
                    candidate = retained["absenceWitness"]
                    if candidate != witness_for_sources(network_id, sources, domain):
                        continue
                except PreparationCorruptionError:
                    raise
                except (KeyError, TypeError, ValueError, sqlite3.DatabaseError):
                    continue
            elif row["completeness"] == "complete":
                if row["datasource_id"] != domain and not (
                    domain == "otbr-cli" and row["datasource_id"] == "multi-source"
                ):
                    continue
                if file_mode:
                    dataset = current_dataset(row)
                    if dataset is None:
                        continue
                else:
                    candidates = history.matching_candidates(
                        row["dataset_id"], row["datasource_id"], row["profile_id"],
                        row["sample_contract_version"],
                    )
                    if not candidates:
                        continue
                    dataset = candidates[0].dataset
                try:
                    original = SQLiteHealthStore._retained_observation(
                        connection, row, source_dataset=dataset, history=history,
                    )
                except PreparationCorruptionError:
                    raise
                except (KeyError, TypeError, ValueError, sqlite3.DatabaseError):
                    continue
                required = (
                    {OTBR_CLI_MESHDIAG_TOPOLOGY_FILENAME, OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
                     OTBR_CLI_MESHDIAG_ROUTER_NEIGHBORTABLES_FILENAME,
                     OTBR_CLI_MESHDIAG_ROUTER_CHILDTABLES_FILENAME, OTBR_CLI_THREAD_NETWORK_INFO_FILENAME}
                    if domain == "otbr-cli" else
                    {OTBR_RESTAPI_DEVICES_FETCH_FILENAME, OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME,
                     OTBR_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL_FILENAME, OTBR_RESTAPI_DATASET_ACTIVE_FILENAME,
                     OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_OUTCOME_FILENAME,
                     OTBR_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL_OUTCOME_FILENAME}
                )
                by_name = {s.filename: s for s in sources}
                if file_mode or (required <= by_name.keys() and all(
                    by_name[name].state == ("complete" if ".outcome." in name else "valid")
                    and (by_name[name].source_observed_at or ".outcome." in name)
                    for name in required
                )):
                    candidate = witness_for_sources(network_id, sources, domain)
            if candidate is None or candidate["domain"] != domain:
                continue
            group = groups.setdefault(candidate["key"], (candidate["sourceObservedAt"], set()))
            group[1].update(device.device_id for device in original.devices)
        state.offset = len(rows)
        return groups

    @staticmethod
    def _complete_otbr_collections(
        connection: sqlite3.Connection, network_id: str,
    ) -> dict[str, list[frozenset[str]]]:
        """Return the devices in each complete OTBR collection, newest first, per source."""
        domains = ("otbr-cli", "otbr-restapi")
        history = _RetainedHistory(connection, network_id, scan_network=False)
        # Multi-source rows share OTBR evidence but also contain devices from other sources.
        history.rows[:] = [
            row for row in history.rows
            if row["datasource_id"] in domains and row["completeness"] == "complete"
        ]
        collections = {}
        for domain in domains:
            groups = SQLiteHealthStore._qualified_absence_groups(
                history, domain=domain, file_mode=False,
            )
            newest = sorted(
                groups.values(), key=lambda group: SQLiteHealthStore._utc_instant(group[0]),
                reverse=True,
            )
            collections[domain] = [frozenset(devices) for _, devices in newest]
        return collections

    @staticmethod
    def _count_qualified_absences(groups: _AbsenceGroups, *, witness, expected_records):
        from td_health_unified import timestamp

        current_time = timestamp(witness["sourceObservedAt"])
        positives = frozenset(groups.get(witness["key"], [None, set()])[1])
        preceding = [(timestamp(value[0]), key, value[1]) for key, value in groups.items()
                     if key != witness["key"] and timestamp(value[0]) <= current_time]
        times = [value[0] for value in preceding] + [current_time]
        if len(set(times)) != len(times):
            return {}, False, positives
        preceding.sort(reverse=True)
        counts = {}
        for record in expected_records:
            if record["rosterState"] != "expected":
                continue
            device_id = record["deviceId"]
            epoch = timestamp(record["expectedSince"]) if record["expectedSince"] else None
            if epoch is not None and epoch > current_time:
                continue
            count = 0
            if device_id not in positives:
                for time, _, present in preceding:
                    if epoch is not None and time < epoch or device_id in present:
                        break
                    count += 1
            counts[device_id] = count
        return counts, True, positives

    def upsert_expected_device(
        self,
        network_id: str,
        device_id: str,
        label: str | None,
        roster_state: str | None = None,
    ) -> None:
        from td_health_roster_mutation import set_cli_roster_device

        set_cli_roster_device(
            self,
            network_id=network_id,
            device_id=device_id,
            label=label,
            state=roster_state,
            label_supplied=label is not None,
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

    def consecutive_complete_absences(
        self, network_id: str, device_id: str, before_observation_id: str
    ) -> int:
        with closing(self._connect()) as connection, connection:
            rows: Iterator[sqlite3.Row] = iter(
                connection.execute(
                    """SELECT o.observation_id,
                              EXISTS(SELECT 1 FROM device_samples ds
                                     WHERE ds.observation_id=o.observation_id
                                       AND ds.device_id=?) AS present
                       FROM observations o
                       WHERE o.network_id=? AND o.completeness='complete'
                         AND o.observation_id<>?
                       ORDER BY o.observed_at DESC, o.observation_id DESC""",
                    (device_id, network_id, before_observation_id),
                )
            )
            count = 0
            for row in rows:
                if row["present"]:
                    break
                count += 1
            return count

    def latest_assessment(self, network_id: str, dataset_id: str) -> dict | None:
        with closing(self._connect()) as connection, connection:
            assessment_id = self._latest_assessment_id(
                connection, network_id, dataset_id
            )
            if assessment_id is None:
                return None
            row = connection.execute(
                """SELECT a.*, o.network_id, o.network_name, o.datasource_id,
                          o.dataset_id, o.completeness, o.observed_at
                   FROM assessments a
                   JOIN observations o ON o.observation_id=a.observation_id
                   WHERE a.assessment_id=?""",
                (assessment_id,),
            ).fetchone()
            return dict(row) if row else None

    def assessment_record(
        self,
        *,
        dataset_id: str | None = None,
        network_id: str | None = None,
        assessment_id: str | None = None,
    ) -> dict | None:
        clauses: list[str] = []
        values: list[str] = []
        if assessment_id:
            clauses.append("a.assessment_id=?")
            values.append(assessment_id)
        if dataset_id:
            clauses.append("o.dataset_id=?")
            values.append(dataset_id)
        if network_id:
            clauses.append("o.network_id=?")
            values.append(network_id)
        where = " AND ".join(clauses) if clauses else "1=1"
        with closing(self._connect()) as connection, connection:
            rows = [
                dict(row)
                for row in connection.execute(
                f"""SELECT a.*, o.network_id, o.network_name, o.datasource_id,
                           o.dataset_id, o.completeness, o.observed_at,
                           o.ingested_at, o.source_set_digest
                    FROM assessments a
                    JOIN observations o ON o.observation_id=a.observation_id
                    WHERE {where}""",
                values,
                )
            ]
            if not rows:
                return None
            if assessment_id is None:
                rows = self.preferred_assessments_on_connection(
                    connection, rows
                )
            row = max(rows, key=self._assessment_order_key)
            if row["sample_contract_version"] == "comparison-v1-unified":
                self._retained_observation(connection, row)
            metadata = self.assessment_context_metadata(
                connection, row["assessment_id"]
            )
            row["evaluation_context_complete"] = metadata[
                "evaluationContextComplete"
            ]
            row["verdict_context_complete"] = metadata[
                "verdictContextComplete"
            ]
            row["unavailable_evaluation_domains"] = metadata[
                "unavailableEvaluationDomains"
            ]
            row["historical_roster_revision"] = metadata[
                "historicalRosterRevision"
            ]
            row["migration_source_assessment_id"] = (
                metadata["migration"]["sourceAssessmentId"]
                if metadata["migration"] is not None
                else None
            )
            row["migration_committed_at"] = (
                metadata["migration"]["committedAt"]
                if metadata["migration"] is not None
                else None
            )
            return row

    @staticmethod
    def _finding_filter(
        *,
        assessment_id: str,
        status: str | None,
        scope: str | None,
        device_id: str | None,
    ) -> tuple[str, list[object]]:
        clauses = ["assessment_id=?"]
        values: list[object] = [assessment_id]
        if status:
            clauses.append("status=?")
            values.append(status)
        if scope:
            clauses.append("scope=?")
            values.append(scope)
        if device_id:
            clauses.append(
                "EXISTS (SELECT 1 FROM json_each(findings.device_ids_json) WHERE value=?)"
            )
            values.append(device_id)
        return " AND ".join(clauses), values

    def finding_records(
        self,
        assessment_id: str,
        *,
        status: str | None = None,
        scope: str | None = None,
        device_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict]:
        where, values = self._finding_filter(
            assessment_id=assessment_id,
            status=status,
            scope=scope,
            device_id=device_id,
        )
        page = ""
        if limit is not None:
            page = " LIMIT ? OFFSET ?"
            values.extend((limit, offset))
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                f"""SELECT * FROM findings WHERE {where}
                    ORDER BY rank DESC, finding_id ASC{page}""",
                values,
            )
            return [dict(row) for row in rows]

    def finding_count(
        self,
        assessment_id: str,
        *,
        status: str | None = None,
        scope: str | None = None,
        device_id: str | None = None,
    ) -> int:
        where, values = self._finding_filter(
            assessment_id=assessment_id,
            status=status,
            scope=scope,
            device_id=device_id,
        )
        with closing(self._connect()) as connection, connection:
            return int(
                connection.execute(
                    f"SELECT COUNT(*) FROM findings WHERE {where}", values
                ).fetchone()[0]
            )

    def observation_records(
        self, *, network_id: str | None = None, limit: int = 25, offset: int = 0
    ) -> list[dict]:
        where = "WHERE network_id=?" if network_id else ""
        values: list[object] = [network_id] if network_id else []
        values.extend((limit, offset))
        with closing(self._connect()) as connection, connection:
            records = [
                dict(row) for row in connection.execute(
                f"""SELECT observation_id, datasource_id, dataset_id, network_id,
                           network_name, observed_at, ingested_at, completeness,
                           source_set_digest
                    FROM observations {where}
                    ORDER BY observed_at DESC, observation_id DESC
                    LIMIT ? OFFSET ?""",
                values,
                )
            ]
            if records:
                observation_ids = [row["observation_id"] for row in records]
                placeholders = ",".join("?" for _ in observation_ids)
                candidates = [
                    dict(row)
                    for row in connection.execute(
                        f"""SELECT a.assessment_id, a.assessed_at,
                                   a.network_roster_revision, o.observation_id,
                                   o.observed_at
                            FROM assessments a
                            JOIN observations o USING (observation_id)
                            WHERE o.observation_id IN ({placeholders})""",
                        observation_ids,
                    )
                ]
                preferred = {
                    row["observation_id"]: row["assessment_id"]
                    for row in self.preferred_assessments_on_connection(
                        connection, candidates
                    )
                }
                for row in records:
                    row["preferredAssessmentId"] = preferred.get(
                        row["observation_id"]
                    )
            return records

    def device_record(
        self, *, assessment_id: str, device_id: str
    ) -> dict | None:
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                """SELECT d.device_id, d.ext_address, ds.role, ds.state,
                          ds.is_border_router, ds.source_files_json,
                          o.observed_at, o.completeness
                   FROM assessments a
                   JOIN observations o ON o.observation_id=a.observation_id
                   JOIN device_samples ds ON ds.observation_id=o.observation_id
                   JOIN devices d ON d.device_id=ds.device_id
                   WHERE a.assessment_id=? AND d.device_id=?""",
                (assessment_id, device_id),
            ).fetchone()
            return dict(row) if row else None

    def store_capabilities(self) -> dict:
        with closing(self._connect()) as connection, connection:
            schema_version = connection.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone()[0]
            observation_count = connection.execute(
                "SELECT COUNT(*) FROM observations"
            ).fetchone()[0]
            assessment_count = connection.execute(
                "SELECT COUNT(*) FROM assessments"
            ).fetchone()[0]
            roster_count = connection.execute(
                "SELECT COUNT(*) FROM expected_devices WHERE roster_state='expected'"
            ).fetchone()[0]
        return {
            "schemaVersion": schema_version,
            "observationCount": observation_count,
            "assessmentCount": assessment_count,
            "expectedRosterCount": roster_count,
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


def _migration_v8(connection: sqlite3.Connection) -> None:
    SQLiteHealthStore._ensure_schema_v8(connection)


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


SCHEMA_MIGRATIONS = (
    SchemaMigration("health-schema-v2-status-vocabulary", 1, 2, "online-additive", _migration_v2),
    SchemaMigration("health-schema-v3-assessment-provenance", 2, 3, "online-additive", _migration_v3),
    SchemaMigration("health-schema-v4-retained-device-facts", 3, 4, "online-additive", _migration_v4),
    SchemaMigration("health-schema-v5-roster-lifecycle", 4, 5, "online-additive", _migration_v5),
    SchemaMigration("health-schema-v6-roster-context-assessments", 5, 6, "online-additive", _migration_v6),
    SchemaMigration("health-schema-v7-receipt-device-identity", 6, 7, "online-additive", _migration_v7),
    SchemaMigration("health-schema-v8-assessment-preferences", 7, 8, "online-additive", _migration_v8),
    SchemaMigration("health-schema-v9-comparison-relationship-type", 8, 9, "online-additive", _migration_v9),
    SchemaMigration("health-schema-v10-derived-preparation", 9, 10, "online-additive", _migration_v10),
    SchemaMigration("health-schema-v11-roster-eui-aliases", 10, 11, "online-additive", _migration_v11),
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
    if any(migration.mode != "online-additive" for migration in pending):
        raise HealthStoreMigrationError(
            "maintenance-required",
            "A pending health schema migration requires maintenance mode",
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
    connection: sqlite3.Connection,
    database_path: Path,
    *,
    create_backup: bool,
) -> Path | None:
    before = _migration_plan(connection)
    if not before["migrations"]:
        return None
    if any(migration["mode"] != "online-additive" for migration in before["migrations"]):
        raise HealthStoreMigrationError(
            "maintenance-required",
            "A pending health schema migration requires maintenance mode",
        )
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
        if locked["sourceSchemaVersion"] != before["sourceSchemaVersion"]:
            raise HealthStoreMigrationError(
                "schema-invalid", "Health schema changed while waiting for its writer lock"
            )
        if create_backup and locked["backupRequired"]:
            backup_path = _create_migration_backup(
                database_path,
                locked["sourceSchemaVersion"],
                locked["targetSchemaVersion"],
            )
        apply_registered_schema_migrations(
            connection,
            expected_source_version=locked["sourceSchemaVersion"],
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


def initialize_health_store(store: SQLiteHealthStore) -> None:
    connection = store._connect_existing_write() if store.path.is_file() else store._connect()
    try:
        if not _database_has_user_tables(connection):
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("BEGIN IMMEDIATE")
            try:
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                _migration_v4(connection)
                _migration_v7(connection)
                _migration_v8(connection)
                _migration_v9(connection)
                _migration_v10(connection)
                _migration_v11(connection)
                connection.executemany(
                    "INSERT INTO schema_migrations(version, applied_at) "
                    "VALUES (?, CURRENT_TIMESTAMP)",
                    ((version,) for version in range(2, SCHEMA_VERSION + 1)),
                )
                foreign_key_errors = connection.execute(
                    "PRAGMA foreign_key_check"
                ).fetchall()
                if foreign_key_errors:
                    raise HealthStoreMigrationError(
                        "postcheck-failed",
                        "Fresh health-store bootstrap left invalid foreign keys",
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.execute("PRAGMA foreign_keys=ON")
        else:
            _run_schema_migrations(connection, store.path, create_backup=True)
        connection.execute("PRAGMA journal_mode=WAL")
        with connection:
            store._repair_current_assessments(connection)
    finally:
        connection.close()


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
    report = inspect_health_schema_migrations(database_path)
    report["operation"] = "apply"
    if report["outcome"] in {"no-store", "current"}:
        report["outcome"] = "no-op" if report["outcome"] == "no-store" else "current"
        return report
    if report["outcome"] == "refused":
        return report
    try:
        connection = sqlite3.connect(
            f"{database_path.resolve().as_uri()}?mode=rw",
            timeout=5.0,
            uri=True,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        try:
            backup_path = _run_schema_migrations(
                connection, database_path, create_backup=True
            )
            connection.execute("PRAGMA journal_mode=WAL")
            report["outcome"] = "applied" if backup_path else "current"
            report["backupVerified"] = backup_path is not None
            report["backupPath"] = str(backup_path) if backup_path else None
        finally:
            connection.close()
    except HealthStoreFutureSchemaError as exc:
        report.update(outcome="refused", errorCategory="future-schema", message=str(exc))
    except HealthStoreMigrationError as exc:
        report.update(outcome="refused", errorCategory=exc.category, message=str(exc))
        report["backupVerified"] = exc.recovery_backup_path is not None
        report["backupPath"] = exc.recovery_backup_path
    except (sqlite3.DatabaseError, OSError) as exc:
        report.update(
            outcome="refused",
            errorCategory="migration-failed",
            message=f"Health schema migration failed: {exc}",
        )
    return report