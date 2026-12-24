"""Safety tests for cache-only health processing and evaluation."""

from __future__ import annotations

import json
import hashlib
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.usefixtures("archived_health_catalog")

from td_device_fields import normalize_input_record
from td_health_evaluator import evaluate_observation, evaluation_inputs_from_payload
from td_health_observation_model import Completeness, HealthStatus
from td_health_comparison import source_time_for_sample
from td_health_observation_store import HOBAT_DATABASE_FILENAME
from td_health_read import TDHealthReadService
from td_health_policy import load_health_policy
from td_health_processor import (
    HealthProcessingError,
    _normalize_samples,
    _omr_prefix_from_identity,
    build_processing_result,
    process_health,
)
from td_health_manifest import load_health_manifest
from td_health_migration import inventory_health_history
from td_health_roster import extract_roster_facts
from td_health_roster_mutation import set_cli_roster_device
from td_health_sqlite import SQLiteHealthStore, StaleRosterContextError


def _write_seed(data_dir, devices, *, extpan="78b9775b001c1cbe"):
    (data_dir / "td-otbr-cli-thread-network-info.json").write_text(
        json.dumps({"extPanId": extpan, "networkName": "mutable-name"}),
        encoding="utf-8",
    )
    (data_dir / "td-otbr-cli-networkdiag-fetch-all.json").write_text(
        json.dumps(devices), encoding="utf-8"
    )


@pytest.mark.parametrize("field", ["children", "childTable", "routerNeighbors"])
@pytest.mark.parametrize(("preferred", "expected"), [
    ({}, 2), ({"value": None}, 2), ({"value": 0}, 0),
    ({"value": 1}, 1), ({"value": False}, None), ({"value": "invalid"}, None),
])
def test_relationship_projection_preserves_zero_and_preferred_evidence(field, preferred, expected):
    dataset = load_health_manifest().dataset("otbr_cli_diagnostics_fetch")
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    payloads = {name: [] for name in dataset.files}
    child = {"extAddress": "2222222222222222", "linkQuality": 2,
             "linkQualityOut": 3, "q_msg": 2}
    if "value" in preferred:
        child.update(linkQualityIn=preferred["value"], queuedMessageCount=preferred["value"])
    payloads[filename] = [{"extAddress": "1111111111111111", field: [child]}]
    _, relationships, _, _, _ = _normalize_samples(dataset, payloads)
    sample = relationships[0]
    assert (sample.link_quality_in, sample.link_quality_out, sample.queued_message_count) == (
        expected, 3, expected,
    )
    child.pop("linkQuality", None)
    child.pop("q_msg", None)
    child.pop("linkQualityIn", None)
    child.pop("queuedMessageCount", None)
    _, relationships, _, _, _ = _normalize_samples(dataset, payloads)
    assert relationships[0].link_quality_in is None
    assert relationships[0].queued_message_count is None


@pytest.mark.parametrize("queue", [0, None])
def test_corrected_relationship_evidence_roundtrips_without_rewriting_history(tmp_path, queue):
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    policy = load_health_policy()
    results = []
    retained = None
    schema = None
    (tmp_path / "td-static-extaddr-device-label.json").write_text("{}", encoding="utf-8")
    for day, count in ((1, 2), (2, queue)):
        child = {"extAddress": "2222222222222222", "linkQualityIn": 0,
                 "linkQualityOut": 3, "linkQuality": 2}
        if count is not None:
            child["queuedMessageCount"] = count
        _write_seed(tmp_path, [{"extAddress": "1111111111111111", "role": "router",
                              "children": [child]}])
        stamp = datetime(2026, 9, day, tzinfo=timezone.utc).timestamp()
        for name in (filename, "td-otbr-cli-thread-network-info.json"):
            os.utime(tmp_path / name, (stamp, stamp))
        result = process_health(
            data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
            policy=policy, store=store,
            processing_time=datetime(2026, 9, 3, tzinfo=timezone.utc),
        )
        results.append(result)
        with closing(store._connect()) as connection:
            current_schema = connection.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
            current_schema = [tuple(row) for row in current_schema]
            if schema is None:
                schema = current_schema
            assert current_schema == schema
            old_rows = [
                tuple(row) for row in connection.execute(
                    "SELECT * FROM relationship_samples WHERE observation_id=?",
                    (results[0].observation.observation_id,),
                )
            ]
            if retained is None:
                retained = old_rows
            assert old_rows == retained
            saved = connection.execute(
                "SELECT link_quality_in, link_quality_out, queued_message_count "
                "FROM relationship_samples WHERE observation_id=?",
                (result.observation.observation_id,),
            ).fetchone()
            assert tuple(saved) == (0, 3, count)
        finding = next(item for item in result.assessment.findings
                       if item.rule_id == "relationship.directional-quality")
        assert finding.evidence["linkQualityIn"] == 0
        assert finding.evidence["linkQualityOut"] == 3
    repeated = process_health(
        data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy, store=store,
        processing_time=datetime(2026, 9, 3, tzinfo=timezone.utc),
    )
    assert not repeated.observation_created
    assert repeated.observation.observation_id == results[-1].observation.observation_id
    service = TDHealthReadService(tmp_path)
    listing = service.comparisons(
        network_id=results[-1].observation.network_id,
        dataset_id="otbr_cli_diagnostics_fetch", limit=25, offset=0,
    )
    assert listing["total"] > 0
    comparison = service.comparison(
        comparison_id=listing["items"][0]["comparisonId"], limit=100, offset=0,
    )
    item = next(item for item in comparison["items"] if item["itemKind"] == "queue-persistence")
    assert item["transition"] == ("cleared" if queue == 0 else None)
    assert item["change"] == ("changed" if queue == 0 else "unknown")

def test_roster_extracts_only_explicit_valid_source_facts() -> None:
    manifest = load_health_manifest()
    dataset = manifest.dataset("otbr_restapi_devices_diagnostics_fetch")
    filename = "td-otbr-restapi-devices-fetch.json"
    facts = extract_roster_facts(
        {"extAddress": "86:72:76:6A:E0:57:81:87", "eui64": "11:22:33:44:55:66:77:88",
         "omrIpv6Address": "::", "deviceLabel": "", "isBorderRouter": False,
         "mode": {"rxOnWhenIdle": False, "fullThreadDevice": "false"},
         "ipv6Addresses": ["fd00::2", "fd00::1", "fd00::2"]},
        filename=filename, dataset=dataset, policy=manifest.roster_policy,
    )
    values = {fact.field_key: json.loads(fact.value_json) for fact in facts}
    assert values["extAddress"] == "8672766ae0578187"
    assert values["eui"] == "1122334455667788"
    assert values["isBorderRouter"] is False
    assert values["mode.rxOnWhenIdle"] is False
    assert values["ipv6Addresses"] == ["fd00::1", "fd00::2"]
    assert "omrIpv6Address" not in values
    assert "deviceLabel" not in values
    assert "mode.fullThreadDevice" not in values
    missing_border_router = extract_roster_facts(
        {"extAddress": "8672766ae0578187"},
        filename=filename, dataset=dataset, policy=manifest.roster_policy,
    )
    assert all(fact.field_key != "isBorderRouter" for fact in missing_border_router)
    fallback_border_router = extract_roster_facts(
        {
            "extAddress": "8672766ae0578187",
            "isBorderRouter": "maybe",
            "is_border_router": False,
            "br": True,
        },
        filename=filename, dataset=dataset, policy=manifest.roster_policy,
    )
    fallback_values = {
        fact.field_key: json.loads(fact.value_json)
        for fact in fallback_border_router
    }
    assert fallback_values["isBorderRouter"] is False
    null_canonical_facts = extract_roster_facts(
        {
            "extAddress": "8672766ae0578187",
            "isBorderRouter": None,
            "is_border_router": "maybe",
            "br": "yes",
        },
        filename=filename, dataset=dataset, policy=manifest.roster_policy,
    )
    null_canonical_values = {
        fact.field_key: json.loads(fact.value_json)
        for fact in null_canonical_facts
    }
    assert null_canonical_values["isBorderRouter"] is True
    conflicting_aliases = {
        "isBorderRouter": False,
        "is_border_router": True,
        "br": True,
    }
    normalized_conflict = normalize_input_record(conflicting_aliases)
    assert normalized_conflict["isBorderRouter"] is False
    assert normalized_conflict["_merge_conflicts"] == [
        {"path": "isBorderRouter", "current": False, "incoming": True}
    ]
    conflict_facts = extract_roster_facts(
        {"extAddress": "8672766ae0578187", **conflicting_aliases},
        filename=filename, dataset=dataset, policy=manifest.roster_policy,
    )
    conflict_values = {
        fact.field_key: json.loads(fact.value_json)
        for fact in conflict_facts
    }
    assert conflict_values["isBorderRouter"] is False
    observed_omr = extract_roster_facts(
        {"extAddress": "8672766ae0578187", "omrIpv6Address": "fd6b:32e0:d18::1"},
        filename=filename, dataset=dataset, policy=manifest.roster_policy,
    )
    assert next(fact for fact in observed_omr if fact.field_key == "omrIpv6Address").value_class == "address"
    invalid_set = extract_roster_facts(
        {"extAddress": "8672766ae0578187", "ipv6Addresses": ["fd00::1", "::"]},
        filename=filename, dataset=dataset, policy=manifest.roster_policy,
    )
    assert all(fact.field_key != "ipv6Addresses" for fact in invalid_set)
    assert not extract_roster_facts({"extAddress": "unknown", "role": "router"},
                                    filename=filename, dataset=dataset, policy=manifest.roster_policy)
    assert not extract_roster_facts({"extAddress": "8672766ae0578187"},
                                    filename="td-static-extaddr-device-label.json", dataset=dataset,
                                    policy=manifest.roster_policy)


@pytest.mark.parametrize(("value", "expected"), [
    ("0x1472c6c1", 0x1472c6c1), (0x1472c6c1, 0x1472c6c1),
    ("0x100000000", None), ("0xnothex", None), (True, None),
])
def test_roster_partition_accepts_explicit_cli_hex_and_rejects_invalid_values(value, expected) -> None:
    manifest = load_health_manifest()
    dataset = manifest.dataset("otbr_cli_diagnostics_fetch")
    facts = extract_roster_facts(
        {"extAddress": "8672766ae0578187", "leaderData": {"partitionId": value}},
        filename="td-otbr-cli-networkdiag-fetch-all.json", dataset=dataset,
        policy=manifest.roster_policy,
    )
    partition = next((json.loads(fact.value_json) for fact in facts
                      if fact.field_key == "leaderData.partitionId"), None)
    assert partition == expected


def test_partition_distribution_deduplicates_devices_and_persists_reproduction_evidence(
    tmp_path,
) -> None:
    rows = [
        {"extAddress": "1111111111111111", "role": "router",
         "leaderData": {"partitionId": 0x1472C6C1}},
        {"extAddress": "1111111111111111", "role": "router",
         "leaderData": {"partitionId": "0x1472c6c1"}},
        {"extAddress": "2222222222222222", "role": "child",
         "leaderData": {"partitionId": 0x1472C6C1}},
        {"extAddress": "3333333333333333", "role": "child"},
    ]
    _write_seed(tmp_path, rows)
    database = tmp_path / HOBAT_DATABASE_FILENAME
    result = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=SQLiteHealthStore(database),
    )
    finding = next(
        item for item in result.assessment.findings
        if item.rule_id == "network.partition-distribution"
    )

    assert finding.status is HealthStatus.STRONG
    assert finding.evidence["totalDeviceCount"] == 3
    assert finding.evidence["assignedDeviceCount"] == 2
    assert finding.evidence["membershipState"] == "partial"
    assert finding.evidence["dominantPartitionRatio"] == 1.0
    assert finding.confidence.value == "medium"
    assert "2 of 3 observed devices" in finding.summary
    assert "not assumed to share a partition" in finding.summary
    assert finding.evidence["partitionCounts"] == (
        {
            "partitionId": 0x1472C6C1,
            "deviceCount": 2,
            "sourceFiles": ("td-otbr-cli-networkdiag-fetch-all.json",),
        },
    )
    with closing(sqlite3.connect(database)) as connection, connection:
        stored = connection.execute(
            "SELECT reproduction_context_json FROM assessments WHERE assessment_id=?",
            (result.assessment.assessment_id,),
        ).fetchone()
    reproduction = json.loads(stored[0])
    evidence = reproduction["evaluationInputs"]["partitionMembershipEvidence"]
    assert evidence["networkId"] == result.observation.network_id
    assert evidence["assignedDeviceCount"] == 2
    replay_inputs = evaluation_inputs_from_payload(
        reproduction["evaluationInputs"]
    )
    replay = evaluate_observation(
        result.observation,
        load_health_policy(),
        profile=load_health_manifest().dataset(
            "otbr_cli_diagnostics_fetch"
        ).health_profile,
        evaluation_inputs=replay_inputs,
    )
    replay_finding = next(
        item for item in replay.findings
        if item.rule_id == "network.partition-distribution"
    )
    assert replay_finding.status is finding.status
    assert replay_finding.evidence == finding.evidence

    for completeness in (Completeness.PARTIAL, Completeness.DEGRADED):
        incomplete = evaluate_observation(
            replace(result.observation, completeness=completeness),
            load_health_policy(),
            profile=load_health_manifest().dataset(
                "otbr_cli_diagnostics_fetch"
            ).health_profile,
            evaluation_inputs=replay_inputs,
        )
        incomplete_finding = next(
            item for item in incomplete.findings
            if item.rule_id == "network.partition-distribution"
        )
        assert incomplete_finding.status is HealthStatus.UNKNOWN

    wrong_scope = evaluate_observation(
        replace(result.observation, network_id="extpan:1111222233334444"),
        load_health_policy(),
        profile=load_health_manifest().dataset(
            "otbr_cli_diagnostics_fetch"
        ).health_profile,
        evaluation_inputs=replay_inputs,
    )
    wrong_scope_finding = next(
        item for item in wrong_scope.findings
        if item.rule_id == "network.partition-distribution"
    )
    assert wrong_scope_finding.status is HealthStatus.UNKNOWN
    assert wrong_scope_finding.evidence["membershipState"] == "unresolved-scope"


@pytest.mark.parametrize(
    ("partition_sizes", "expected_status"),
    [
        ((3, 1), HealthStatus.MODERATE),
        ((2, 1), HealthStatus.POOR),
        ((19, 1), HealthStatus.MODERATE),
        ((17, 6), HealthStatus.POOR),
    ],
)
@pytest.mark.parametrize("missing_devices", [0, 2])
def test_partition_distribution_severity_boundary(
    tmp_path, partition_sizes, expected_status, missing_devices
) -> None:
    rows = []
    next_device = 1
    for partition_id, size in enumerate(partition_sizes, start=1):
        for _ in range(size):
            rows.append({
                "extAddress": f"{next_device:016x}",
                "role": "router",
                "leaderData": {"partitionId": partition_id},
            })
            next_device += 1
    rows.extend(
        {"extAddress": f"{next_device + offset:016x}", "role": "child"}
        for offset in range(missing_devices)
    )
    _write_seed(tmp_path, rows)

    result = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
    )
    finding = next(
        item for item in result.assessment.findings
        if item.rule_id == "network.partition-distribution"
    )

    assert finding.status is expected_status
    assert finding.evidence["dominantPartitionRatio"] == (
        max(partition_sizes) / sum(partition_sizes)
    )
    assert finding.evidence["totalDeviceCount"] == sum(partition_sizes) + missing_devices
    assert finding.evidence["assignedDeviceCount"] == sum(partition_sizes)


@pytest.mark.parametrize(
    ("rows", "expected_membership_state"),
    [
        (
            [
                {"extAddress": "1111111111111111"},
                {"extAddress": "2222222222222222"},
            ],
            "missing",
        ),
        (
            [
                {"extAddress": "1111111111111111", "leaderData": {"partitionId": 1}},
                {"extAddress": "2222222222222222", "leaderData": {"partitionId": "bad"}},
            ],
            "invalid",
        ),
        (
            [
                {"extAddress": "1111111111111111", "leaderData": {"partitionId": 1}},
                {"extAddress": "1111111111111111", "leaderData": {"partitionId": 2}},
            ],
            "conflicting",
        ),
    ],
)
def test_partition_distribution_unknown_for_incomplete_membership(
    tmp_path, rows, expected_membership_state
) -> None:
    _write_seed(tmp_path, rows)

    result = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
    )
    finding = next(
        item for item in result.assessment.findings
        if item.rule_id == "network.partition-distribution"
    )

    assert finding.status is HealthStatus.UNKNOWN
    assert finding.evidence["membershipState"] == expected_membership_state


def test_otbr_cli_route64_requires_resolved_bounded_reporter_coverage() -> None:
    dataset = load_health_manifest().dataset("otbr_cli_diagnostics_fetch")
    filename = dataset.files[0]
    reporter = {"extaddr": "1111111111111111", "router_id": 1,
                "route64": {"id_sequence": 4, "route_data": [
                    {"route_id": "0x02", "route_cost": 2}]}}
    target = {"extaddr": "2222222222222222", "router_id": 2}
    devices, relationships, metrics, _, _ = _normalize_samples(dataset, {filename: [reporter, target]})
    assert len(devices) == 2
    assert [(link.relationship_type, link.from_device_id, link.to_device_id) for link in relationships] == [
        ("router-route", "extaddr:1111111111111111", "extaddr:2222222222222222")]
    assert [(metric.device_id, metric.metric, metric.value, metric.source_file) for metric in metrics] == [
        ("extaddr:1111111111111111", "route64Coverage", 1.0, filename)]
    empty = {**reporter, "route64": {"id_sequence": 5, "route_data": []}}
    _, links, coverage, _, _ = _normalize_samples(dataset, {filename: [empty, target]})
    assert links == () and len(coverage) == 1
    unresolved = {**reporter, "route64": {"id_sequence": 6, "route_data": [{"route_id": "0x03"}]}}
    _, links, coverage, _, _ = _normalize_samples(dataset, {filename: [unresolved, target]})
    assert links == () and coverage == ()
    for entries in ([{"route_id": "0x02"}, {"route_id": "0x02"}],
                    [{"route_id": "0x02"}] * 64, [{"route_id": "invalid"}]):
        invalid = {**reporter, "route64": {"id_sequence": 7, "route_data": entries}}
        _, links, coverage, _, _ = _normalize_samples(dataset, {filename: [invalid, target]})
        assert links == () and coverage == ()
    conflicting = {**target, "extaddr": "3333333333333333"}
    _, links, coverage, _, _ = _normalize_samples(dataset, {filename: [reporter, target, conflicting]})
    assert links == () and coverage == ()
    duplicate_reporter = {**reporter, "route64": {"id_sequence": 5, "route_data": []}}
    _, links, coverage, _, _ = _normalize_samples(dataset, {filename: [reporter, duplicate_reporter, target]})
    assert links == () and coverage == ()
    fallback = {"rloc16": "0x0400", "route64": reporter["route64"]}
    _, links, coverage, _, _ = _normalize_samples(dataset, {filename: [
        {**reporter, "rloc16": "0x0400", "route64": None}, fallback, target,
    ]})
    assert links == () and coverage == ()
    rest = load_health_manifest().dataset("otbr_restapi_devices_diagnostics_fetch")
    _, links, coverage, _, _ = _normalize_samples(rest, {
        name: [reporter, target] if name == rest.files[0] else [] for name in rest.files
    })
    assert links == () and coverage == ()


def test_route64_comparison_persists_covered_removal_and_unknown_gap(tmp_path) -> None:
    reporter = {"extaddr": "1111111111111111", "router_id": 1, "role": "router"}
    target = {"extaddr": "2222222222222222", "router_id": 2, "role": "router"}
    _write_seed(tmp_path, [])
    identity = tmp_path / "td-otbr-cli-thread-network-info.json"
    first_time = datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp()
    os.utime(identity, (first_time, first_time))
    snapshot = tmp_path / "td-otbr-cli-networkdiag-fetch-all.json"
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    link_id = "link:route:extaddr:1111111111111111->extaddr:2222222222222222"
    source_times = (datetime(2026, 9, day, tzinfo=timezone.utc) for day in (1, 2, 3, 4))
    for routes, source_time in zip(
        ([{"route_id": "0x02"}], [], [{"route_id": "0x02"}], [{"route_id": "0x03"}]), source_times,
    ):
        record = {**reporter, "route64": {"id_sequence": 4, "route_data": routes}}
        snapshot.write_text(json.dumps([record, target]), encoding="utf-8")
        os.utime(snapshot, (source_time.timestamp(), source_time.timestamp()))
        process_health(data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
                       policy=load_health_policy(), store=store,
                       processing_time=datetime(2026, 9, 5, tzinfo=timezone.utc))

    service = TDHealthReadService(tmp_path)
    listing = service.comparisons(network_id="extpan:78b9775b001c1cbe",
                                  dataset_id="otbr_cli_diagnostics_fetch", limit=25, offset=0)
    assert listing["total"] == 4
    assert any(
        item["beforeObservedAt"].startswith("2026-09-01T")
        and item["afterObservedAt"].startswith("2026-09-04T")
        for item in listing["items"]
    )
    adjacent_before_after = [
        item for item in listing["items"]
        if (
            item["beforeObservedAt"].startswith("2026-09-03T")
            and item["afterObservedAt"].startswith("2026-09-04T")
        ) or (
            item["beforeObservedAt"].startswith("2026-09-01T")
            and item["afterObservedAt"].startswith("2026-09-02T")
        )
    ]
    assert len(adjacent_before_after) == 2
    newer = service.comparison(
        comparison_id=next(
            item["comparisonId"] for item in adjacent_before_after
            if item["beforeObservedAt"].startswith("2026-09-03T")
        ),
        limit=25,
        offset=0,
    )
    older = service.comparison(
        comparison_id=next(
            item["comparisonId"] for item in adjacent_before_after
            if item["afterObservedAt"].startswith("2026-09-02T")
        ),
        limit=25,
        offset=0,
    )
    removed = next(item for item in older["items"] if item["subjectId"] == link_id)
    unknown = next(item for item in newer["items"] if item["subjectId"] == link_id)
    assert (removed["transition"], removed["change"], removed["sourceFiles"]) == (
        "removed", "changed", ["td-otbr-cli-networkdiag-fetch-all.json"])
    assert removed["beforeSourceObservedAt"] < removed["afterSourceObservedAt"]
    assert unknown["change"] == "unknown" and unknown["transition"] is None
    assert unknown["reasons"] == ["metric-missing"]
    removed_id = older["comparisonId"]
    dry = store.purge_device("extaddr:2222222222222222", dry_run=True)
    applied = store.purge_device("extaddr:2222222222222222")
    assert dry.deleted == applied.deleted
    assert applied.deleted["comparisons"] == 4
    assert service.comparison(comparison_id=removed_id, limit=25, offset=0) is None


def test_route64_reprocessing_creates_new_immutable_observation_identity(tmp_path) -> None:
    _write_seed(tmp_path, [{"extaddr": "1111111111111111", "router_id": 1,
                            "route64": {"id_sequence": 1, "route_data": []}}])
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    pending = build_processing_result(data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
                                      policy=load_health_policy())
    observation = pending.observation
    old_key = "\0".join((observation.datasource_id, observation.dataset_id,
                          observation.network_id, observation.observed_at, observation.source_set_digest))
    legacy_id = "observation:" + hashlib.sha256(old_key.encode("utf-8")).hexdigest()[:24]
    legacy_observation = replace(observation, observation_id=legacy_id, relationships=(), metrics=())
    legacy_assessment = replace(pending.assessment, assessment_id="assessment:legacy-route64",
                                observation_id=legacy_id, sample_contract_version="comparison-v1")
    store.save_processing_result(legacy_observation, legacy_assessment)
    result = process_health(data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
                            policy=load_health_policy(), store=store)
    observation = result.observation
    assert observation.observation_id != legacy_id
    assert result.observation_created
    assert result.assessment.sample_contract_version == "comparison-v1-route64"
    with closing(store._connect()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM metric_samples WHERE observation_id=?",
                                  (legacy_id,)).fetchone()[0] == 0
    repeated = process_health(data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
                              policy=load_health_policy(), store=store)
    assert repeated.observation.observation_id == observation.observation_id
    assert not repeated.observation_created


def test_roster_persists_attributed_facts_only_for_new_observations(tmp_path) -> None:
    _write_seed(tmp_path, [{"extaddr": "8672766ae0578187", "role": "router",
                            "mode": {"rxOnWhenIdle": False}, "deviceLabel": "entry"}])
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    first = process_health(data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
                           policy=load_health_policy(), store=store)
    assert first.observation_created
    again = process_health(data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
                           policy=load_health_policy(), store=store)
    assert not again.observation_created
    with closing(store._connect()) as connection:
        facts = connection.execute(
            "SELECT field_key, value_json, source_file, source_observed_at FROM device_fact_samples "
            "WHERE observation_id=? ORDER BY field_key", (first.observation.observation_id,),
        ).fetchall()
        assert all(row["source_file"] == "td-otbr-cli-networkdiag-fetch-all.json"
                   and row["source_observed_at"] for row in facts)
        assert {row["field_key"]: json.loads(row["value_json"]) for row in facts}["mode.rxOnWhenIdle"] is False
        assert connection.execute("SELECT COUNT(*) FROM device_fact_samples WHERE observation_id=?",
                                  (first.observation.observation_id,)).fetchone()[0] == len(facts)
        projected = connection.execute(
            "SELECT source_observed_at FROM device_last_known WHERE network_id=? AND device_id=? AND field_key='role'",
            (first.observation.network_id, "extaddr:8672766ae0578187"),
        ).fetchone()
        assert projected and projected["source_observed_at"]
    page = TDHealthReadService(tmp_path).roster(network_id=first.observation.network_id)
    assert page["schemaVersion"] == 1 and page["total"] == 1
    assert page["devices"][0]["deviceId"] == "extaddr:8672766ae0578187"
    detail = TDHealthReadService(tmp_path).roster_device(
        network_id=first.observation.network_id, device_id="extaddr:8672766ae0578187",
    )
    assert detail["fields"]["mode.rxOnWhenIdle"]["value"] is False
    assert detail["fields"]["omrIpv6Address"]["freshness"] == "absent"
    assert detail["displayLabel"] == "entry" and detail["labelOrigin"] == "observed"
    stale_time = datetime.fromisoformat(detail["fields"]["deviceLabel"]["sourceObservedAt"]) + timedelta(days=31)
    stale = TDHealthReadService(tmp_path).roster_device(
        network_id=first.observation.network_id, device_id="extaddr:8672766ae0578187",
        read_time=stale_time,
    )
    assert stale["displayLabel"] == "…e0578187 (stale label)"
    assert stale["labelOrigin"] == "fallback"
    assert stale["fields"]["deviceLabel"]["freshness"] == "stale"


def test_roster_disambiguates_labels_across_pages_and_priorities(tmp_path) -> None:
    first_id = "extaddr:8672766ae0578187"
    second_id = "extaddr:8672766ae0578188"
    _write_seed(tmp_path, [{"extaddr": first_id.removeprefix("extaddr:"), "deviceLabel": "Desk"},
                           {"extaddr": second_id.removeprefix("extaddr:"), "deviceLabel": "Desk"}])
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    result = process_health(data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
                            policy=load_health_policy(), store=store)
    network_id = result.observation.network_id
    service = TDHealthReadService(tmp_path)
    for offset, device_id in ((0, first_id), (1, second_id)):
        page = service.roster(network_id=network_id, limit=1, offset=offset)
        device = page["devices"][0]
        assert device["deviceId"] == device_id
        assert device["displayLabel"] == f"Desk · {device_id[-8:]} (duplicate label)"
        assert device["labelAmbiguity"] == "duplicate label"
        detail = service.roster_device(network_id=network_id, device_id=device_id)
        assert detail["fields"]["deviceLabel"]["value"] == "Desk"
    (tmp_path / "td-static-extaddr-device-label.json").write_text(json.dumps([
        {"extAddress": first_id.removeprefix("extaddr:"), "deviceLabel": "Desk"},
    ]), encoding="utf-8")
    assert service.roster_device(network_id=network_id, device_id=first_id)["labelOrigin"] == "static"
    store.upsert_expected_device(network_id, first_id, "Office")
    assert service.roster_device(network_id=network_id, device_id=first_id)["labelOrigin"] == "static"
    assert service.roster_device(network_id=network_id, device_id=second_id)["labelAmbiguity"] == "duplicate label"
    (tmp_path / "td-static-extaddr-device-label.json").unlink()
    assert service.roster_device(network_id=network_id, device_id=first_id)["labelOrigin"] == "expected"
    assert service.roster_device(network_id=network_id, device_id=second_id)["labelAmbiguity"] == "none"


def test_roster_alias_collision_does_not_merge_device_ids(tmp_path) -> None:
    devices = [
        {"extAddress": "8672766ae0578187", "eui": "1122334455667788"},
        {"extAddress": "8672766ae0578188", "eui": "1122334455667788"},
    ]
    (tmp_path / "td-otbr-restapi-dataset-active.json").write_text(
        json.dumps({"extPanId": "78b9775b001c1cbe"}), encoding="utf-8")
    (tmp_path / "td-otbr-restapi-devices-fetch.json").write_text(json.dumps(devices), encoding="utf-8")
    (tmp_path / "td-otbr-restapi-diagnostics-fetch-all.json").write_text("[]", encoding="utf-8")
    (tmp_path / "td-otbr-restapi-diagnostics-fetch-all.outcome.json").write_text(
        json.dumps({"deviceResults": [{"status": "completed"}], "completedAt": "2026-09-01"}),
        encoding="utf-8")
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    process_health(data_dir=tmp_path, dataset_id="otbr_restapi_devices_diagnostics_fetch",
                   policy=load_health_policy(), store=store)
    network_id = "extpan:78b9775b001c1cbe"
    with closing(store._connect()) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM device_identity_conflicts WHERE network_id=? AND field_key='eui'",
            (network_id,),
        ).fetchone()[0] == 2
    service = TDHealthReadService(tmp_path)
    assert service.roster(network_id=network_id)["total"] == 2
    first = service.roster_device(network_id=network_id, device_id="extaddr:8672766ae0578187")
    assert first["fields"]["eui"]["conflictState"] == "alias-collision"
    store.purge_device("extaddr:8672766ae0578188", network_id=network_id)
    assert service.roster(network_id=network_id)["total"] == 1
    first = service.roster_device(network_id=network_id, device_id="extaddr:8672766ae0578187")
    assert first["fields"]["eui"]["conflictState"] == "none"


def test_missing_final_is_rejected_without_allow_partial(tmp_path) -> None:
    (tmp_path / "td-otbr-cli-thread-network-info.json").write_text(
        json.dumps({"extPanId": "78b9775b001c1cbe"}), encoding="utf-8"
    )
    with pytest.raises(HealthProcessingError, match="missing or invalid"):
        build_processing_result(
            data_dir=tmp_path,
            dataset_id="otbr_cli_diagnostics_fetch",
            policy=load_health_policy(),
        )


def test_processor_uses_extpan_identity_and_normalizes_devices(tmp_path) -> None:
    _write_seed(
        tmp_path,
        [{"extaddr": "86:72:76:6A:E0:57:81:87", "role": "router"}],
    )
    result = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        processing_time=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )
    assert result.observation.network_id == "extpan:78b9775b001c1cbe"
    assert result.observation.devices[0].device_id == "extaddr:8672766ae0578187"
    assert result.observation.completeness is Completeness.COMPLETE
    assert result.assessment.status is HealthStatus.UNKNOWN
    assert result.assessment.confidence.value == "low"
    assert (
        result.assessment.coverage["observedPillars"]["availability"]["state"]
        == "limited"
    )
    assert (
        result.assessment.coverage["observedPillars"]["connectivity"]["state"]
        == "missing"
    )
    assert result.assessment.coverage["pillars"]["resilience"] == "limited"
    assert not any(
        finding.rule_id == "network.current-path-redundancy"
        for finding in result.assessment.findings
    )
    assert any(
        finding.rule_id == "network.border-router-redundancy"
        for finding in result.assessment.findings
    )


def test_readonly_history_inventory_replays_a_current_assessment(tmp_path) -> None:
    policy = load_health_policy()
    _write_seed(
        tmp_path,
        [
            {
                "extaddr": "8672766ae0578187",
                "role": "router",
                "ipv6Addresses": [],
            }
        ],
    )
    path = tmp_path / HOBAT_DATABASE_FILENAME
    store = SQLiteHealthStore(path)
    process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy,
        store=store,
    )
    readonly_store = SQLiteHealthStore(path, read_only=True)

    inventory = inventory_health_history(
        readonly_store,
        target_policy=policy,
        dataset_ids=("otbr_cli_diagnostics_fetch",),
    )

    assert len(inventory.items) == 1
    assert inventory.items[0].eligibility.value == "already-current", (
        inventory.items[0].reason_codes
    )
    assert inventory.items[0].reason_codes == ()


def test_readonly_history_inventory_classifies_context_free_v10_with_gaps(tmp_path) -> None:
    policy = load_health_policy()
    _write_seed(
        tmp_path,
        [{"extaddr": "8672766ae0578187", "role": "router"}],
    )
    path = tmp_path / HOBAT_DATABASE_FILENAME
    store = SQLiteHealthStore(path)
    result = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy,
        store=store,
    )
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            """UPDATE assessments
               SET evaluator_version='snapshot-v10', reproduction_context_json='{}'
               WHERE assessment_id=?""",
            (result.assessment.assessment_id,),
        )

    inventory = inventory_health_history(
        SQLiteHealthStore(path, read_only=True),
        target_policy=policy,
        dataset_ids=("otbr_cli_diagnostics_fetch",),
    )

    assert inventory.items[0].eligibility.value == "replayable-with-gaps"
    assert "evaluation-context-unavailable" in inventory.items[0].reason_codes
    assert inventory.items[0].source_resolution == "equivalent-contracts"
    assert len(inventory.items[0].source_revision_ids) == 7
    assert (
        "manifest-sha256:c74eca00bf7ba2175c2ae1df84e485e025a2fa27cb1c220a505d4bc484bb6011"
        in inventory.items[0].source_revision_ids
    )
    assert inventory.items[0].source_contract_digest == (
        "d6fb43cc5e83abb0f026c71f207d183fad2bf2486ef6535118bfeb40991337e4"
    )
    assert inventory.items[0].target_contract_digest
    assert inventory.items[0].adapter_id == "retained-equivalent-v1"


@pytest.mark.parametrize("corrupt_digest", [False, True])
def test_readonly_history_inventory_validates_saved_v1_source_profile(tmp_path, corrupt_digest) -> None:
    policy = load_health_policy()
    _write_seed(tmp_path, [{"extaddr": "8672766ae0578187", "role": "router"}])
    path = tmp_path / HOBAT_DATABASE_FILENAME
    native = process_health(
        data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy, store=SQLiteHealthStore(path),
    )
    # A synthetic context-v1 fixture retains its own profile and roster evidence.
    context = dict(native.assessment.reproduction_context)
    context["schemaVersion"] = 1
    context["evaluatorVersion"] = "snapshot-v10"
    context["presenceInputs"] = {
        "expectedDeviceIds": context["expectedDeviceIds"],
        "observedDeviceIds": sorted(device.device_id for device in native.observation.devices),
        "sampleContractVersion": native.assessment.sample_contract_version,
        "complete": native.observation.completeness.value == "complete",
        "priorCompleteAbsences": context["priorCompleteAbsences"],
    }
    if corrupt_digest:
        context["healthPolicy"] = dict(context["healthPolicy"], digest="corrupt")
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE assessments SET evaluator_version='snapshot-v10', reproduction_context_json=?",
            (json.dumps(context),),
        )
    inventory = inventory_health_history(
        SQLiteHealthStore(path, read_only=True), target_policy=policy,
    )
    item = inventory.items[0]
    if corrupt_digest:
        assert item.eligibility.value == "invalid"
        assert item.reason_codes == ("historical-policy-digest-mismatch",)
    else:
        assert item.eligibility.value == "replayable-with-gaps", item.reason_codes
        assert item.source_resolution == "equivalent-contracts"
        assert len(item.source_revision_ids) == 7
        assert (
            "manifest-sha256:c74eca00bf7ba2175c2ae1df84e485e025a2fa27cb1c220a505d4bc484bb6011"
            in item.source_revision_ids
        )


def test_readonly_history_inventory_rejects_contradictory_v2_context(tmp_path) -> None:
    policy = load_health_policy()
    _write_seed(tmp_path, [])
    path = tmp_path / HOBAT_DATABASE_FILENAME
    store = SQLiteHealthStore(path)
    device_id = "extaddr:8672766ae0578187"
    network_id = "extpan:78b9775b001c1cbe"
    store.upsert_expected_device(network_id, device_id, "expected")
    result = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy,
        store=store,
    )
    with closing(sqlite3.connect(path)) as connection, connection:
        row = connection.execute(
            "SELECT reproduction_context_json FROM assessments WHERE assessment_id=?",
            (result.assessment.assessment_id,),
        ).fetchone()
        context = json.loads(row[0])
        context["evaluationInputs"]["absenceHistory"]["priorCompleteAbsences"][
            device_id
        ] = 99
        connection.execute(
            "UPDATE assessments SET reproduction_context_json=? WHERE assessment_id=?",
            (json.dumps(context), result.assessment.assessment_id),
        )

    inventory = inventory_health_history(
        SQLiteHealthStore(path, read_only=True),
        target_policy=policy,
        dataset_ids=("otbr_cli_diagnostics_fetch",),
    )

    assert inventory.items[0].eligibility.value == "invalid"
    assert "evaluation-context-contradiction" in inventory.items[0].reason_codes


def test_readonly_history_inventory_rejects_undeclared_legacy_source(tmp_path) -> None:
    policy = load_health_policy()
    _write_seed(
        tmp_path, [{"extaddr": "8672766ae0578187", "role": "router"}]
    )
    path = tmp_path / HOBAT_DATABASE_FILENAME
    store = SQLiteHealthStore(path)
    result = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy,
        store=store,
    )
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            """INSERT INTO observation_sources
               (observation_id, filename, digest, kind, state)
               VALUES (?, 'legacy-unknown', ?, 'snapshot', 'complete')""",
            (result.observation.observation_id, "a" * 64),
        )
        source_rows = connection.execute(
            """SELECT filename, digest FROM observation_sources
               WHERE observation_id=? ORDER BY filename""",
            (result.observation.observation_id,),
        ).fetchall()
        source_digest = hashlib.sha256(
            "\0".join(f"{filename}:{digest}" for filename, digest in source_rows).encode()
        ).hexdigest()
        connection.execute(
            "UPDATE observations SET source_set_digest=? WHERE observation_id=?",
            (source_digest, result.observation.observation_id),
        )

    inventory = inventory_health_history(
        SQLiteHealthStore(path, read_only=True),
        target_policy=policy,
        dataset_ids=("otbr_cli_diagnostics_fetch",),
    )

    assert inventory.items[0].eligibility.value == "invalid"
    assert "Stored observation references an undeclared source" in (
        inventory.items[0].reason_codes[0]
    )


def test_readonly_history_inventory_resolves_roster_from_retained_devices(tmp_path) -> None:
    policy = load_health_policy()
    path = tmp_path / HOBAT_DATABASE_FILENAME
    store = SQLiteHealthStore(path)
    device_id = "extaddr:8672766ae0578187"
    network_id = "extpan:78b9775b001c1cbe"
    store.upsert_expected_device(network_id, device_id, "expected")
    _write_seed(
        tmp_path, [{"extaddr": "8672766ae0578187", "role": "router"}]
    )
    process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy,
        store=store,
    )
    _write_seed(tmp_path, [])
    absent = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy,
        store=store,
    )
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "DELETE FROM expected_devices WHERE network_id=? AND device_id=?",
            (network_id, device_id),
        )

    inventory = inventory_health_history(
        SQLiteHealthStore(path, read_only=True),
        target_policy=policy,
        dataset_ids=("otbr_cli_diagnostics_fetch",),
    )

    target_item = next(
        item for item in inventory.items
        if item.observation_id == absent.observation.observation_id
    )
    assert target_item.eligibility.value in {
        "replayable",
        "replayable-with-gaps",
        "already-current",
    }
    assert "historical-roster-reference-unverifiable" not in target_item.reason_codes


def test_partial_observation_cannot_make_expected_device_offline(tmp_path) -> None:
    _write_seed(tmp_path, [])
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    network_id = "extpan:78b9775b001c1cbe"
    store.upsert_expected_device(network_id, "extaddr:8672766ae0578187", "expected")
    complete = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
    )
    assert not any(f.rule_id == "device.offline" for f in complete.assessment.findings)

    (tmp_path / "td-otbr-cli-networkdiag-fetch-all.partial.json").write_text("[]", encoding="utf-8")
    partial_path = tmp_path / "td-otbr-cli-networkdiag-fetch-all.partial.json"
    partial_path.touch()
    partial = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
        allow_partial=True,
    )
    assert partial.observation.completeness is Completeness.PARTIAL
    assert not any(f.rule_id == "device.offline" for f in partial.assessment.findings)


def test_second_complete_absence_establishes_offline(tmp_path) -> None:
    _write_seed(tmp_path, [])
    snapshot = tmp_path / "td-otbr-cli-networkdiag-fetch-all.json"
    first_time = datetime(2026, 8, 31, 23, 59, tzinfo=timezone.utc).timestamp()
    os.utime(snapshot, (first_time, first_time))
    os.utime(tmp_path / "td-otbr-cli-thread-network-info.json", (first_time, first_time))
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    device_id = "extaddr:8672766ae0578187"
    store.upsert_expected_device("extpan:78b9775b001c1cbe", device_id, "expected")
    with closing(store._connect()) as connection:
        connection.execute(
            "UPDATE expected_devices SET expected_since=? WHERE device_id=?",
            ("2026-08-01T00:00:00+00:00", device_id),
        )
        connection.commit()
    first = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
        processing_time=datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc),
    )
    assert not any(f.rule_id == "device.offline" for f in first.assessment.findings)

    snapshot.write_text("[]\n", encoding="utf-8")
    second_time = datetime(2026, 9, 1, 0, 0, 30, tzinfo=timezone.utc).timestamp()
    os.utime(snapshot, (second_time, second_time))
    second = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
        processing_time=datetime(2026, 9, 1, 0, 1, tzinfo=timezone.utc),
    )
    assert any(f.rule_id == "device.offline" for f in second.assessment.findings)


def test_intentionally_offline_roster_state_replaces_stale_offline_assessment(tmp_path) -> None:
    _write_seed(tmp_path, [])
    snapshot = tmp_path / "td-otbr-cli-networkdiag-fetch-all.json"
    first_time = datetime(2026, 8, 31, 23, 59, tzinfo=timezone.utc).timestamp()
    os.utime(snapshot, (first_time, first_time))
    os.utime(tmp_path / "td-otbr-cli-thread-network-info.json", (first_time, first_time))
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    network_id = "extpan:78b9775b001c1cbe"
    device_id = "extaddr:8672766ae0578187"
    store.upsert_expected_device(network_id, device_id, "expected")
    with closing(store._connect()) as connection:
        connection.execute(
            "UPDATE expected_devices SET expected_since=? WHERE network_id=? AND device_id=?",
            ("2026-08-01T00:00:00+00:00", network_id, device_id),
        )
        connection.commit()
    process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
        processing_time=datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc),
    )
    snapshot.write_text("[]\n", encoding="utf-8")
    second_time = datetime(2026, 9, 1, 0, 0, 30, tzinfo=timezone.utc).timestamp()
    os.utime(snapshot, (second_time, second_time))
    offline = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
        processing_time=datetime(2026, 9, 1, 0, 1, tzinfo=timezone.utc),
    )
    assert any(f.rule_id == "device.offline" for f in offline.assessment.findings)
    pinned = TDHealthReadService(tmp_path).roster(
        network_id=network_id, assessment_id=offline.assessment.assessment_id,
        presence="offline",
    )
    assert pinned["filteredTotal"] == 1
    assert pinned["devices"][0]["deviceId"] == device_id
    assert pinned["devices"][0]["presenceState"] == "offline"

    store.upsert_expected_device(
        network_id, device_id, "expected", "intentionally-offline"
    )
    updated = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
        processing_time=datetime(2026, 9, 1, 0, 2, tzinfo=timezone.utc),
    )

    assert not updated.observation_created
    assert not updated.assessment_created
    assert updated.assessment.assessment_id != offline.assessment.assessment_id
    assert not any(
        finding.rule_id == "device.offline" for finding in updated.assessment.findings
    )
    historical = TDHealthReadService(tmp_path).roster(
        network_id=network_id, assessment_id=offline.assessment.assessment_id,
        presence="offline", roster_state="intentionally-offline",
    )
    assert historical["filteredTotal"] == 1
    assert historical["devices"][0]["rosterState"] == "intentionally-offline"
    assert store.latest_assessment(network_id, "otbr_cli_diagnostics_fetch")[
        "assessment_id"
    ] == updated.assessment.assessment_id


def test_roster_change_creates_immutable_revision_and_same_observation_is_not_comparable(tmp_path) -> None:
    device = {"extaddr": "8672766ae0578187", "state": "detached"}
    _write_seed(tmp_path, [device])
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    before = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
    )

    mutation = set_cli_roster_device(
        store,
        network_id=before.observation.network_id,
        device_id="extaddr:1111111111111111",
        label="Newly tracked",
        state=None,
        label_supplied=True,
    )
    assert mutation.changed and len(mutation.reassessment) == 1
    after_id = mutation.reassessment[0]["assessmentId"]
    assert after_id != before.assessment.assessment_id
    after = store.latest_assessment(
        before.observation.network_id, before.observation.dataset_id
    )
    assert after["assessment_id"] == after_id

    with closing(store._connect()) as connection:
        before_non_roster = connection.execute(
            """SELECT rule_id, finding_id, evidence_json FROM findings
               WHERE assessment_id=? AND rule_id NOT IN
               ('device.missing', 'device.offline', 'network.offline-impact')
               ORDER BY finding_id""",
            (before.assessment.assessment_id,),
        ).fetchall()
        after_non_roster = connection.execute(
            """SELECT rule_id, finding_id, evidence_json FROM findings
               WHERE assessment_id=? AND rule_id NOT IN
               ('device.missing', 'device.offline', 'network.offline-impact')
               ORDER BY finding_id""",
            (after_id,),
        ).fetchall()
        assert before_non_roster == after_non_roster

    same_observation, _, _ = store.compare_assessments(
        before.assessment.assessment_id, after_id, dry_run=True
    )
    assert "same-observation" in same_observation.compatibility.reasons
    pair = store.compare_endpoint_pair(
        network_id=before.observation.network_id,
        dataset_id=before.observation.dataset_id,
        before_assessment_id=before.assessment.assessment_id,
        after_assessment_id=after_id,
        limit=25,
        offset=0,
        scope="all",
        result="all",
    )
    assert pair is not None
    assert "same-observation" in json.loads(pair[1]["reasons_json"])
    endpoint_page = store.assessment_endpoint_page(
        network_id=before.observation.network_id,
        dataset_id=before.observation.dataset_id,
        side="after",
        limit=10,
        offset=0,
        selected_assessment_id=before.assessment.assessment_id,
    )
    assert endpoint_page["total"] == 2
    assert {item["assessmentId"] for item in endpoint_page["items"]} == {
        before.assessment.assessment_id, after_id,
    }


def test_expected_epoch_excludes_pre_enrollment_endpoint_and_stale_save_retries(tmp_path) -> None:
    _write_seed(tmp_path, [])
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    network_id = "extpan:78b9775b001c1cbe"
    first = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
    )
    mutation = set_cli_roster_device(
        store,
        network_id=network_id,
        device_id="extaddr:1111111111111111",
        label=None,
        state=None,
        label_supplied=False,
    )
    assert mutation.changed
    revised = store.latest_assessment(network_id, first.observation.dataset_id)
    assert revised["assessment_id"] != first.assessment.assessment_id
    with closing(store._connect()) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM findings WHERE assessment_id=? AND rule_id IN ('device.missing','device.offline')",
            (revised["assessment_id"],),
        ).fetchone()[0] == 0

    pending = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
    )
    set_cli_roster_device(
        store,
        network_id=network_id,
        device_id="extaddr:2222222222222222",
        label=None,
        state=None,
        label_supplied=False,
    )
    with pytest.raises(StaleRosterContextError, match="Roster changed"):
        store.save_processing_result(pending.observation, pending.assessment)


def test_complete_absences_below_roster_ratio_are_offline_without_network_impact(tmp_path) -> None:
    device_ids = [f"extaddr:{index:016x}" for index in range(1, 11)]
    missing_device_id = device_ids[0]
    observed_devices = [
        {"extaddr": device_id.removeprefix("extaddr:"), "role": "child"}
        for device_id in device_ids[1:]
    ]
    _write_seed(tmp_path, observed_devices)
    snapshot = tmp_path / "td-otbr-cli-networkdiag-fetch-all.json"
    first_time = datetime(2026, 8, 31, 23, 59, tzinfo=timezone.utc).timestamp()
    os.utime(snapshot, (first_time, first_time))
    os.utime(tmp_path / "td-otbr-cli-thread-network-info.json", (first_time, first_time))
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    network_id = "extpan:78b9775b001c1cbe"
    for device_id in device_ids:
        store.upsert_expected_device(network_id, device_id, "expected")
    with closing(store._connect()) as connection:
        connection.execute(
            "UPDATE expected_devices SET expected_since=? WHERE network_id=?",
            ("2026-08-01T00:00:00+00:00", network_id),
        )
        connection.commit()

    first = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
        processing_time=datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc),
    )
    assert not any(f.rule_id == "device.offline" for f in first.assessment.findings)

    snapshot.write_text(json.dumps(observed_devices), encoding="utf-8")
    second_time = datetime(2026, 9, 1, 0, 0, 30, tzinfo=timezone.utc).timestamp()
    os.utime(snapshot, (second_time, second_time))
    second = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
        processing_time=datetime(2026, 9, 1, 0, 1, tzinfo=timezone.utc),
    )
    missing = next(
        finding for finding in second.assessment.findings
        if missing_device_id in finding.device_ids
    )

    assert missing.rule_id == "device.offline"
    assert missing.status is HealthStatus.POOR
    assert missing.evidence["offlineDeviceRatio"] == 0.1
    assert missing.evidence["offlinePoorThresholdMet"] is False
    assert not any(
        finding.rule_id == "network.offline-impact"
        for finding in second.assessment.findings
    )
    assert second.assessment.status is not HealthStatus.POOR


def _write_rest_seed(data_dir, outcome):
    (data_dir / "td-otbr-restapi-dataset-active.json").write_text(
        json.dumps(
            {
                "extPanId": "78b9775b001c1cbe",
                "networkName": "safe-label",
                "networkKey": "SECRET_NETWORK_KEY",
                "pskc": "SECRET_PSKC",
            }
        ),
        encoding="utf-8",
    )
    (data_dir / "td-otbr-restapi-diagnostics-fetch-all.json").write_text(
        json.dumps([{"extAddress": "8672766ae0578187", "role": "child"}]),
        encoding="utf-8",
    )
    (data_dir / "td-otbr-restapi-devices-fetch.json").write_text(
        json.dumps([{"extAddress": "8672766ae0578187", "role": "child"}]),
        encoding="utf-8",
    )
    (data_dir / "td-otbr-restapi-diagnostics-fetch-all.outcome.json").write_text(
        json.dumps(outcome), encoding="utf-8"
    )


def _write_bound_rest_recovery_seed(data_dir, dataset_id, *, bind=True, mesh_partial=False):
    from test_td_restapi_diagnostic_recovery import _fixture
    from util_data import network_scope_path

    outcome, diagnostics = _fixture()
    dataset = load_health_manifest().dataset(dataset_id)
    for filename in dataset.files:
        (data_dir / filename).write_text("[]", encoding="utf-8")
    (data_dir / dataset.health_profile.identity_file).write_text(
        json.dumps({"extPanId": "1234567890abcdef"}), encoding="utf-8"
    )
    diagnostic_path = data_dir / "td-otbr-restapi-diagnostics-fetch-all.json"
    outcome_path = data_dir / "td-otbr-restapi-diagnostics-fetch-all.outcome.json"
    diagnostic_path.write_text(json.dumps(diagnostics), encoding="utf-8")
    outcome_path.write_text(json.dumps(outcome), encoding="utf-8")
    mesh_outcome = data_dir / "td-otbr-restapi-mesh-diagnostics-fetch-all.outcome.json"
    if mesh_outcome.name in dataset.health_profile.required_outcomes:
        mesh_outcome.write_text(json.dumps({
            "deviceResults": [{"deviceId": "1111111111111111", "status": "completed"}],
            "partial": mesh_partial,
            "completedAt": "2026-10-30T11:01:00+00:00",
        }), encoding="utf-8")
    if bind:
        for path in (diagnostic_path, outcome_path):
            network_scope_path(path).write_text(json.dumps({
                "extPanId": "1234567890abcdef",
                "provenance": "observed",
                "snapshotSha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }), encoding="utf-8")
    timestamp = datetime(2026, 10, 30, 11, 1, tzinfo=timezone.utc).timestamp()
    for path in data_dir.iterdir():
        os.utime(path, (timestamp, timestamp))


@pytest.mark.parametrize("dataset_id", [
    "otbr_restapi_devices_diagnostics_fetch",
    "otbr_restapi_topology",
    "otbr_restapi_topology_mdns",
    "multi_source_otbr_topology_mdns",
])
def test_file_mode_uses_bound_rest_recovery_and_exposes_coverage(tmp_path, dataset_id):
    _write_bound_rest_recovery_seed(tmp_path, dataset_id)
    result = build_processing_result(
        data_dir=tmp_path, dataset_id=dataset_id, policy=load_health_policy(),
        processing_time=datetime(2026, 11, 1, tzinfo=timezone.utc),
    )

    assert result.observation.completeness is Completeness.COMPLETE
    assert result.assessment.evaluator_version == "snapshot-v23"
    coverage = result.assessment.coverage["restDiagnostics"]
    assert coverage["summary"]["recoveredChildren"] == 1
    assert coverage["summary"]["recoveredRouters"] == 1
    assert coverage["provenance"]["bindingStatus"] == "verified"


@pytest.mark.parametrize("case", ["missing-binding", "mesh-partial"])
def test_file_mode_keeps_independent_incomplete_evidence(tmp_path, case):
    dataset_id = "otbr_restapi_topology"
    _write_bound_rest_recovery_seed(
        tmp_path, dataset_id,
        bind=case != "missing-binding", mesh_partial=case == "mesh-partial",
    )
    result = build_processing_result(
        data_dir=tmp_path, dataset_id=dataset_id, policy=load_health_policy(),
        allow_partial=True, processing_time=datetime(2026, 11, 1, tzinfo=timezone.utc),
    )
    assert result.observation.completeness is Completeness.PARTIAL
    coverage = result.assessment.coverage["restDiagnostics"]
    assert coverage["summary"]["recoveredChildren"] == (case == "mesh-partial")


def test_retained_rest_recovery_is_bound_and_history_remains_immutable(tmp_path):
    dataset_id = "otbr_restapi_devices_diagnostics_fetch"
    _write_bound_rest_recovery_seed(tmp_path, dataset_id, bind=False)
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    kwargs = {
        "data_dir": tmp_path, "dataset_id": dataset_id, "policy": load_health_policy(),
        "store": store, "allow_partial": True,
        "processing_time": datetime(2026, 11, 1, tzinfo=timezone.utc),
    }
    partial = process_health(**kwargs)
    assert partial.observation.completeness is Completeness.PARTIAL
    _write_bound_rest_recovery_seed(tmp_path, dataset_id, bind=True)
    recovered = process_health(**kwargs)
    assert recovered.observation.completeness is Completeness.COMPLETE
    assert recovered.observation.observation_id != partial.observation.observation_id
    with closing(store._connect()) as connection:
        retained = connection.execute(
            "SELECT completeness FROM observations WHERE observation_id=?",
            (partial.observation.observation_id,),
        ).fetchone()
    assert retained["completeness"] == "partial"
    read_only = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME, read_only=True)
    inventory = inventory_health_history(read_only, target_policy=kwargs["policy"], dataset_ids=(dataset_id,))
    assert all(item.eligibility.value == "already-current" for item in inventory.items)

    with closing(store._connect()) as connection, connection:
        row = connection.execute(
            "SELECT reproduction_context_json FROM assessments WHERE assessment_id=?",
            (recovered.assessment.assessment_id,),
        ).fetchone()
        context = json.loads(row["reproduction_context_json"])
        context["restDiagnostics"]["provenance"]["diagnosticsSha256"] = "0" * 64
        connection.execute(
            "UPDATE assessments SET reproduction_context_json=? WHERE assessment_id=?",
            (json.dumps(context), recovered.assessment.assessment_id),
        )
    inventory = inventory_health_history(read_only, target_policy=kwargs["policy"], dataset_ids=(dataset_id,))
    changed = next(item for item in inventory.items
                   if item.source_assessment_id == recovered.assessment.assessment_id)
    assert changed.eligibility.value == "invalid"


def test_newer_outcome_does_not_refresh_unchanged_device_source(tmp_path) -> None:
    _write_rest_seed(tmp_path, {
        "deviceResults": [{"deviceId": "8672766ae0578187", "status": "completed"}],
        "completedAt": "2026-09-01T00:00:00+00:00",
    })
    first_time = datetime(2026, 9, 1, tzinfo=timezone.utc)
    later_time = datetime(2026, 9, 2, tzinfo=timezone.utc)
    read_time = datetime(2026, 9, 3, tzinfo=timezone.utc)
    for path in tmp_path.iterdir():
        os.utime(path, (first_time.timestamp(), first_time.timestamp()))
    dataset_id = "otbr_restapi_devices_diagnostics_fetch"
    before = build_processing_result(data_dir=tmp_path, dataset_id=dataset_id,
                                     policy=load_health_policy(), processing_time=read_time)

    outcome = tmp_path / "td-otbr-restapi-diagnostics-fetch-all.outcome.json"
    os.utime(outcome, (later_time.timestamp(), later_time.timestamp()))
    after = build_processing_result(data_dir=tmp_path, dataset_id=dataset_id,
                                    policy=load_health_policy(), processing_time=read_time)
    device_file = "td-otbr-restapi-devices-fetch.json"
    before_time = source_time_for_sample(before.observation, device_file)
    assert before_time == first_time.isoformat()
    assert after.observation.observed_at == later_time.isoformat()
    assert source_time_for_sample(after.observation, device_file) == before_time
    assert source_time_for_sample(after.observation, outcome.name) is None

    device_path = tmp_path / device_file
    os.utime(device_path, (later_time.timestamp(), later_time.timestamp()))
    refreshed = build_processing_result(data_dir=tmp_path, dataset_id=dataset_id,
                                        policy=load_health_policy(), processing_time=read_time)
    assert source_time_for_sample(refreshed.observation, device_file) == later_time.isoformat()

    os.utime(device_path, (read_time.timestamp() + 1, read_time.timestamp() + 1))
    future = build_processing_result(data_dir=tmp_path, dataset_id=dataset_id,
                                     policy=load_health_policy(), processing_time=read_time)
    assert source_time_for_sample(future.observation, device_file) is None


def test_rest_outcome_completeness_contract_and_secret_exclusion(tmp_path) -> None:
    _write_rest_seed(
        tmp_path,
        {
            "items": [],
            "deviceResults": [{"deviceId": "8672766ae0578187", "status": "completed"}],
            "partial": False,
            "completedAt": "2026-09-01T00:00:00+00:00",
        },
    )
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    complete = process_health(
        data_dir=tmp_path,
        dataset_id="otbr_restapi_devices_diagnostics_fetch",
        policy=load_health_policy(),
        store=store,
    )
    assert complete.observation.completeness is Completeness.COMPLETE
    database_bytes = (tmp_path / HOBAT_DATABASE_FILENAME).read_bytes()
    assert b"SECRET_NETWORK_KEY" not in database_bytes
    assert b"SECRET_PSKC" not in database_bytes


def test_rest_legacy_outcome_is_degraded_and_explicit_failure_is_partial(tmp_path) -> None:
    _write_rest_seed(tmp_path, {"items": []})
    degraded = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_restapi_devices_diagnostics_fetch",
        policy=load_health_policy(),
    )
    assert degraded.observation.completeness is Completeness.DEGRADED

    _write_rest_seed(
        tmp_path,
        {
            "items": [],
            "deviceResults": [{"deviceId": "8672766ae0578187", "status": "failed"}],
            "partial": True,
            "completedAt": "2026-09-01T00:00:00+00:00",
        },
    )
    with pytest.raises(HealthProcessingError, match="partial"):
        build_processing_result(
            data_dir=tmp_path,
            dataset_id="otbr_restapi_devices_diagnostics_fetch",
            policy=load_health_policy(),
        )


def test_mode_aware_completion_does_not_invent_unrequested_child_health_inputs(
    tmp_path,
) -> None:
    _write_rest_seed(
        tmp_path,
        {
            "items": [{"id": "diag-fast"}],
            "deviceResults": [
                {
                    "deviceId": "8672766ae0578187",
                    "status": "completed",
                    "policy": "mode-aware",
                    "modeClassification": "mtd",
                    "selectedPass": "fast",
                    "passes": [
                        {
                            "name": "fast",
                            "status": "completed",
                            "requestedTypes": [0, 1, 2, 8],
                        }
                    ],
                }
            ],
            "partial": False,
            "completedAt": "2026-09-01T00:00:00+00:00",
        },
    )

    complete = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_restapi_devices_diagnostics_fetch",
        policy=load_health_policy(),
        allow_partial=True,
    )
    metric_names = {metric.metric for metric in complete.observation.metrics}
    assert complete.observation.completeness is Completeness.COMPLETE
    assert not metric_names.intersection(
        {"totalMacErrorRatio", "parentChanges", "routerRolePercent"}
    )

    (tmp_path / "td-otbr-restapi-diagnostics-fetch-all.outcome.json").write_text(
        json.dumps(
            {
                "deviceResults": [
                    {
                        "deviceId": "8672766ae0578187",
                        "status": "partial",
                        "policy": "mode-aware",
                        "modeClassification": "mtd",
                        "selectedPass": "fast",
                        "passes": [
                            {"name": "fast", "status": "completed"},
                            {"name": "detail", "status": "failed"},
                        ],
                    }
                ],
                "partial": True,
                "completedAt": "2026-09-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    partial = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_restapi_devices_diagnostics_fetch",
        policy=load_health_policy(),
        allow_partial=True,
    )
    assert partial.observation.completeness is Completeness.PARTIAL
    assert not {
        metric.metric for metric in partial.observation.metrics
    }.intersection({"totalMacErrorRatio", "parentChanges", "routerRolePercent"})


def test_partial_rloc_child_expansion_stays_incomplete_without_rloc_devices(
    tmp_path,
) -> None:
    _write_rest_seed(
        tmp_path,
        {
            "items": [],
            "deviceResults": [{"deviceId": "8672766ae0578187", "status": "completed"}],
            "partial": True,
            "completedAt": "2026-09-01T00:00:00+00:00",
            "childrenExpansion": {
                "enabled": True,
                "partial": True,
                "results": [
                    {
                        "destination": "00382a",
                        "destinationType": "rloc",
                        "rloc16": "0x382a",
                        "status": "failed",
                    }
                ],
            },
        },
    )

    result = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_restapi_devices_diagnostics_fetch",
        policy=load_health_policy(),
        allow_partial=True,
    )

    assert result.observation.completeness is Completeness.PARTIAL
    assert [device.device_id for device in result.observation.devices] == [
        "extaddr:8672766ae0578187"
    ]


def test_complete_rest_topology_mdns_profile_reports_border_router_redundancy(tmp_path) -> None:
    dataset_id = "otbr_restapi_topology_mdns"
    (tmp_path / "td-otbr-restapi-dataset-active.json").write_text(
        json.dumps({"extPanId": "78b9775b001c1cbe", "networkName": "test"}),
        encoding="utf-8",
    )
    border_routers = [
        {"extAddress": "1111111111111111", "isBorderRouter": True, "role": "router"},
        {"extAddress": "2222222222222222", "isBorderRouter": True, "role": "router"},
    ]
    for filename in (
        "td-otbr-restapi-devices-fetch.json",
        "td-otbr-restapi-diagnostics-fetch-all.json",
        "td-otbr-restapi-mesh-diagnostics-fetch-all.json",
        "td-mdns-scopes-thread.json",
    ):
        (tmp_path / filename).write_text(json.dumps(border_routers), encoding="utf-8")
    completed_outcome = {
        "deviceResults": [{"deviceId": "1111111111111111", "status": "completed"}],
        "partial": False,
        "completedAt": "2026-09-01T00:00:00+00:00",
    }
    for filename in (
        "td-otbr-restapi-diagnostics-fetch-all.outcome.json",
        "td-otbr-restapi-mesh-diagnostics-fetch-all.outcome.json",
    ):
        (tmp_path / filename).write_text(json.dumps(completed_outcome), encoding="utf-8")

    complete = build_processing_result(
        data_dir=tmp_path, dataset_id=dataset_id, policy=load_health_policy()
    )
    finding = next(
        finding
        for finding in complete.assessment.findings
        if finding.rule_id == "network.border-router-redundancy"
    )

    assert complete.observation.completeness is Completeness.COMPLETE
    assert finding.status is HealthStatus.STRONG
    assert finding.evidence["observedBorderRouterCount"] == 2

    completed_outcome["partial"] = True
    (tmp_path / "td-otbr-restapi-mesh-diagnostics-fetch-all.outcome.json").write_text(
        json.dumps(completed_outcome), encoding="utf-8"
    )
    partial = build_processing_result(
        data_dir=tmp_path,
        dataset_id=dataset_id,
        policy=load_health_policy(),
        allow_partial=True,
    )
    partial_finding = next(
        finding
        for finding in partial.assessment.findings
        if finding.rule_id == "network.border-router-redundancy"
    )

    assert partial.observation.completeness is Completeness.PARTIAL
    assert partial_finding.status is HealthStatus.UNKNOWN
    assert "provisional" in partial_finding.summary


def test_border_router_omr_address_reports_strong_external_routing(tmp_path) -> None:
    dataset_id = "otbr_cli_topology_mdns"
    (tmp_path / "td-otbr-cli-thread-network-info.json").write_text(
        json.dumps({
            "extPanId": "78b9775b001c1cbe",
            "networkName": "test",
            "prefixOmr": "fd6b:32e0:d18:0::/64",
            "prefixMeshLocal": "fd3b:a255:4aa6:5483::/64",
            "prefixOmrIpv6AddrPrefix": "fd6b:32e0:d18:0",
        }),
        encoding="utf-8",
    )
    devices = [
        {
            "extAddress": "1111111111111111",
            "isBorderRouter": True,
            "role": "router",
            "ipv6Addresses": ["fd6b:32e0:d18:0:1234:5678:9abc:def0"],
        },
        {
            "extAddress": "2222222222222222",
            "isBorderRouter": False,
            "role": "router",
            "ipv6Addresses": [],
        },
    ]
    for filename in (
        "td-otbr-cli-meshdiag-topology.json",
        "td-otbr-cli-networkdiag-fetch-all.json",
        "td-otbr-cli-meshdiag-router-neighbortables.json",
        "td-otbr-cli-meshdiag-router-childtables.json",
        "td-mdns-scopes-thread.json",
    ):
        (tmp_path / filename).write_text(json.dumps(devices), encoding="utf-8")

    result = build_processing_result(
        data_dir=tmp_path, dataset_id=dataset_id, policy=load_health_policy()
    )
    finding = next(
        finding
        for finding in result.assessment.findings
        if finding.rule_id == "network.external-routing"
    )

    assert finding.status is HealthStatus.STRONG
    assert finding.evidence["omrBorderRouterIds"] == ("extaddr:1111111111111111",)
    future_identity = build_processing_result(
        data_dir=tmp_path, dataset_id=dataset_id, policy=load_health_policy(),
        processing_time=datetime.now(timezone.utc) - timedelta(days=1),
    )
    assert not any(item.rule_id == "network.external-routing" for item in future_identity.assessment.findings)


@pytest.mark.parametrize(("prefixes", "expected"), [
    ({}, (None, None)),
    ({"prefixOmr": "fd6b:32e0:d18::"}, (None, "identity-invalid")),
    ({"prefixOmr": "fd6b:32e0:d18::/64"}, (None, "identity-invalid")),
    (
        {"prefixOmr": "fd6b:32e0:d18::/64", "prefixMeshLocal": "not-a-prefix"},
        (None, "identity-invalid"),
    ),
    (
        {
            "prefixOmr": "fd6b:32e0:d18::/64",
            "prefixMeshLocal": "fd6b:32e0:d18::/64",
        },
        (None, "identity-invalid"),
    ),
])
def test_unqualified_identity_prefix_is_not_omr_authority(prefixes, expected) -> None:
    assert _omr_prefix_from_identity(prefixes) == expected


@pytest.mark.parametrize(
    ("dataset_id", "identity_file", "final_files", "outcome_files"),
    [
        (
            "otbr_cli_topology",
            "td-otbr-cli-thread-network-info.json",
            (
                "td-otbr-cli-meshdiag-topology.json",
                "td-otbr-cli-networkdiag-fetch-all.json",
                "td-otbr-cli-meshdiag-router-neighbortables.json",
                "td-otbr-cli-meshdiag-router-childtables.json",
            ),
            (),
        ),
        (
            "multi_source_otbr_topology_mdns",
            "td-otbr-cli-thread-network-info.json",
            (
                "td-static-extaddr-device-label.json",
                "td-otbr-cli-meshdiag-topology.json",
                "td-otbr-cli-networkdiag-fetch-all.json",
                "td-otbr-cli-meshdiag-router-neighbortables.json",
                "td-otbr-cli-meshdiag-router-childtables.json",
                "td-otbr-restapi-devices-fetch.json",
                "td-otbr-restapi-diagnostics-fetch-all.json",
                "td-otbr-restapi-mesh-diagnostics-fetch-all.json",
                "td-mdns-scopes-thread.json",
            ),
            (
                "td-otbr-restapi-diagnostics-fetch-all.outcome.json",
                "td-otbr-restapi-mesh-diagnostics-fetch-all.outcome.json",
            ),
        ),
        (
            "otbr_restapi_devices_diagnostics_fetch",
            "td-otbr-restapi-dataset-active.json",
            (
                "td-otbr-restapi-devices-fetch.json",
                "td-otbr-restapi-diagnostics-fetch-all.json",
            ),
            ("td-otbr-restapi-diagnostics-fetch-all.outcome.json",),
        ),
        (
            "otbr_restapi_topology",
            "td-otbr-restapi-dataset-active.json",
            (
                "td-otbr-restapi-devices-fetch.json",
                "td-otbr-restapi-diagnostics-fetch-all.json",
                "td-otbr-restapi-mesh-diagnostics-fetch-all.json",
            ),
            (
                "td-otbr-restapi-diagnostics-fetch-all.outcome.json",
                "td-otbr-restapi-mesh-diagnostics-fetch-all.outcome.json",
            ),
        ),
    ],
)
def test_additional_health_datasets_use_source_identity(
    tmp_path, dataset_id, identity_file, final_files, outcome_files
) -> None:
    (tmp_path / identity_file).write_text(
        json.dumps({"extPanId": "78b9775b001c1cbe", "networkName": "shared-source-name"}),
        encoding="utf-8",
    )
    for filename in final_files:
        (tmp_path / filename).write_text(
            json.dumps([{"extAddress": "8672766ae0578187", "role": "router"}]),
            encoding="utf-8",
        )
    for filename in outcome_files:
        (tmp_path / filename).write_text(
            json.dumps(
                {
                    "deviceResults": [{"deviceId": "8672766ae0578187", "status": "completed"}],
                    "partial": False,
                    "completedAt": "2026-09-01T00:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )

    result = build_processing_result(
        data_dir=tmp_path,
        dataset_id=dataset_id,
        policy=load_health_policy(),
    )

    assert result.observation.network_id == "extpan:78b9775b001c1cbe"
    assert result.observation.network_name == "shared-source-name"
    assert result.observation.completeness is Completeness.COMPLETE
    assert result.observation.devices[0].device_id == "extaddr:8672766ae0578187"


def test_mle_and_time_statistics_are_extracted_as_metric_samples(tmp_path) -> None:
    _write_seed(
        tmp_path,
        [
            {
                "extaddr": "86:72:76:6A:E0:57:81:87",
                "role": "router",
                "mleCounters": {
                    "parentChanges": 6,
                    "partitionIdChanges": 4,
                    "betterPartitionAttachAttempts": 1,
                    "totalParentPartitionChangesCount": 11,
                },
                "timeStatistics": {"routerPct": 40.0, "detachedDisabledPct": 3.0},
            }
        ],
    )
    result = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        allow_partial=True,
    )
    metrics_by_name = {metric.metric: metric for metric in result.observation.metrics}
    assert metrics_by_name["parentChanges"].value == 6
    assert metrics_by_name["partitionIdChanges"].value == 4
    assert metrics_by_name["betterPartitionAttachAttempts"].value == 1
    assert metrics_by_name["totalParentPartitionChanges"].value == 11
    assert metrics_by_name["routerRolePercent"].value == 40.0
    assert metrics_by_name["detachedDisabledPercent"].value == 3.0


@pytest.mark.parametrize(("tracked", "router", "leader", "status", "reason"), [
    (3_600_000, 3_600_000, 0, "strong", None),
    (3_600_000, 180_000, 3_420_000, "strong", None),
    (3_600_000, 2_880_000, 0, "strong", None),
    (3_600_000, 2_879_999, 0, "moderate", None),
    (3_600_000, 1_800_000, 0, "moderate", None),
    (3_600_000, 1_799_999, 0, "poor", None),
    (600_000, 600_000, 0, "strong", None),
    (600_000, 300_000, 0, "moderate", None),
    (600_000, 0, 0, "poor", None),
    (599_999, 0, 0, "unknown", "insufficient-tracked-time"),
    (0, 0, 0, "unknown", "inconsistent-role-times"),
    (3_600_000, 3_600_000, 1, "unknown", "inconsistent-role-times"),
    (3_600_000, -1, 0, "unknown", "missing-or-invalid-role-times"),
    (3_600_000, 0, None, "unknown", "missing-or-invalid-role-times"),
    (None, 0, 0, "unknown", "missing-or-invalid-role-times"),
    (3_600_000, True, 0, "unknown", "missing-or-invalid-role-times"),
])
def test_routing_role_grades_raw_times_and_ten_minute_warmup(
    tmp_path, tracked, router, leader, status, reason,
) -> None:
    _write_seed(tmp_path, [{
        "extAddress": "8672766ae0578187", "role": "leader",
        "timeStatistics": {
            "trackedTime": tracked, "routerTime": router, "leaderTime": leader,
            "routerPct": 5.0,
        },
    }])
    result = build_processing_result(
        data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(), allow_partial=True,
    )
    findings = result.assessment.findings
    finding = next(item for item in findings if item.rule_id == "device.routingRolePercent")
    assert finding.status.value == status
    assert finding.evidence["reasonCode"] == reason
    assert finding.evidence["minimumTrackedTimeMs"] == 600_000
    assert finding.evidence["materiality"] == "informational"
    assert finding.confidence.value == "low"
    assert not any(item.rule_id == "device.routerRolePercent" for item in findings)
    if reason is None:
        assert finding.evidence["value"] == pytest.approx((router + leader) / tracked * 100)
    elif reason == "insufficient-tracked-time":
        assert "less than ten minutes" in finding.summary
    inputs = evaluation_inputs_from_payload(result.assessment.reproduction_context["evaluationInputs"])
    baseline = evaluate_observation(
        result.observation, load_health_policy(),
        profile=load_health_manifest().dataset("otbr_cli_diagnostics_fetch").health_profile,
        sample_contract_version=result.assessment.sample_contract_version,
        evaluation_inputs=replace(inputs, routing_role_samples=None),
    )
    assert result.assessment.status is baseline.status
    assert result.assessment.evaluator_version == "snapshot-v23"


@pytest.mark.parametrize("times", [
    {"time_statistics": {"tracked_time": 3_600_000, "router_time": 180_000, "leader_time": 3_420_000}},
    {"mleCounters": {"totalTrackingTime": 3_600_000, "routerRoleTime": 180_000, "leaderRoleTime": 3_420_000}},
])
@pytest.mark.parametrize("without_times", [
    {},
    {"timeStatistics": {}},
    {"timeStatistics": {"routerPct": 5.0}},
    {"mleCounters": {"newParentCount": 1}},
])
def test_routing_role_supports_cli_and_rest_times_without_grading_children(
    tmp_path, times, without_times,
) -> None:
    _write_seed(tmp_path, [
        {"extAddress": "1111111111111111", "role": "router", **times},
        {"extAddress": "2222222222222222", "role": "child", **times},
        {"extAddress": "3333333333333333", "role": "router", **without_times},
        {"extAddress": "4444444444444444", "role": "router",
         "timeStatistics": {"trackedTime": 600_000, "routerTime": 600_000}},
    ])
    result = build_processing_result(
        data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(), allow_partial=True,
    )
    findings = {
        finding.device_ids[0]: finding
        for finding in result.assessment.findings
        if finding.rule_id == "device.routingRolePercent"
    }
    assert findings["extaddr:1111111111111111"].status is HealthStatus.STRONG
    assert "extaddr:3333333333333333" not in findings
    assert findings["extaddr:4444444444444444"].status is HealthStatus.UNKNOWN
    assert "extaddr:2222222222222222" not in findings


def test_routing_role_refresh_preserves_retained_observation_and_replay(tmp_path) -> None:
    _write_seed(tmp_path, [{
        "extAddress": "8672766ae0578187", "role": "leader",
        "timeStatistics": {
            "trackedTime": 1_800_000, "routerTime": 90_000,
            "leaderTime": 1_710_000, "routerPct": 5.0,
        },
    }, {"extAddress": "8888888888888888", "role": "router"}])
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    policy = load_health_policy()
    current = build_processing_result(
        data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy, store=store, allow_partial=True,
    )
    profile = load_health_manifest().dataset("otbr_cli_diagnostics_fetch").health_profile
    inputs = evaluation_inputs_from_payload(current.assessment.reproduction_context["evaluationInputs"])
    legacy_inputs = replace(inputs, routing_role_samples=None)
    legacy = evaluate_observation(
        current.observation, policy, profile=profile, evaluation_inputs=legacy_inputs,
        sample_contract_version=current.assessment.sample_contract_version,
    )
    assert legacy.evaluator_version == "snapshot-v14"
    assert next(f for f in legacy.findings if f.rule_id == "device.routerRolePercent").status is HealthStatus.UNKNOWN
    assert "routingRoleSamples" not in legacy.reproduction_context["evaluationInputs"]
    store.save_processing_result(current.observation, legacy, prepare=True)
    one_hour = evaluate_observation(
        current.observation, policy, profile=profile, evaluation_inputs=inputs,
        sample_contract_version=current.assessment.sample_contract_version,
        evaluator_version="snapshot-v20",
    )
    one_hour_finding = next(
        f for f in one_hour.findings
        if f.rule_id == "device.routingRolePercent"
        and "extaddr:8672766ae0578187" in f.device_ids
    )
    assert one_hour_finding.status is HealthStatus.UNKNOWN
    assert one_hour_finding.evidence["minimumTrackedTimeMs"] == 3_600_000
    assert "less than one hour" in one_hour_finding.summary
    assert "at least one hour" in one_hour_finding.why_it_matters
    assert "at least one hour" in one_hour_finding.verify
    store.save_processing_result(current.observation, one_hour, prepare=True)
    ten_minute = evaluate_observation(
        current.observation, policy, profile=profile, evaluation_inputs=inputs,
        sample_contract_version=current.assessment.sample_contract_version,
        evaluator_version="snapshot-v21",
    )
    assert next(
        f for f in ten_minute.findings
        if f.rule_id == "device.routingRolePercent"
        and "extaddr:8888888888888888" in f.device_ids
    ).status is HealthStatus.UNKNOWN
    store.save_processing_result(current.observation, ten_minute, prepare=True)
    previous = evaluate_observation(
        current.observation, policy, profile=profile, evaluation_inputs=inputs,
        sample_contract_version=current.assessment.sample_contract_version,
        evaluator_version="snapshot-v22",
    )
    store.save_processing_result(current.observation, previous, prepare=True)
    with closing(store._connect()) as connection:
        originals = {
            assessment.assessment_id: tuple(connection.execute(
                "SELECT * FROM assessments WHERE assessment_id=?",
                (assessment.assessment_id,),
            ).fetchone())
            for assessment in (legacy, one_hour, ten_minute, previous)
        }
    inventory = inventory_health_history(
        SQLiteHealthStore(store.path, read_only=True), target_policy=policy,
        dataset_ids=("otbr_cli_diagnostics_fetch",),
    )
    assert inventory.items[0].source_assessment_id == previous.assessment_id
    assert inventory.items[0].eligibility.value == "replayable-with-gaps"
    refreshed = process_health(
        data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy, store=store, allow_partial=True,
    )
    assert refreshed.observation.observation_id == current.observation.observation_id
    assert refreshed.assessment.evaluator_version == "snapshot-v23"
    assert refreshed.assessment.assessment_id not in originals
    refreshed_finding = next(
        f for f in refreshed.assessment.findings if f.rule_id == "device.routingRolePercent"
    )
    assert refreshed_finding.status is HealthStatus.STRONG
    assert refreshed_finding.evidence["minimumTrackedTimeMs"] == 600_000
    assert not any(
        f.rule_id == "device.routingRolePercent" and "extaddr:8888888888888888" in f.device_ids
        for f in refreshed.assessment.findings
    )
    repeated = process_health(
        data_dir=tmp_path, dataset_id="otbr_cli_diagnostics_fetch",
        policy=policy, store=store, allow_partial=True,
    )
    assert repeated.assessment.assessment_id == refreshed.assessment.assessment_id
    assert store.latest_assessment(
        current.observation.network_id, current.observation.dataset_id,
    )["assessment_id"] == refreshed.assessment.assessment_id
    with closing(store._connect()) as connection:
        for assessment_id, original in originals.items():
            assert tuple(connection.execute(
                "SELECT * FROM assessments WHERE assessment_id=?", (assessment_id,),
            ).fetchone()) == original
        for assessment in (legacy, one_hour, ten_minute, previous, refreshed.assessment):
            observation, retained, _, _, _, replay_inputs = store._reassessment_inputs(
                connection, assessment.assessment_id,
            )
            replay = evaluate_observation(
                observation, policy, profile=profile, evaluation_inputs=replay_inputs,
                sample_contract_version=assessment.sample_contract_version,
                evaluator_version=retained.evaluator_version,
            )
            assert replay.assessment_id == assessment.assessment_id
            assert replay.findings == assessment.findings
            assert retained.evaluator_version == assessment.evaluator_version


def test_mac_counter_ratios_remain_unit_ratios(tmp_path) -> None:
    _write_seed(
        tmp_path,
        [
            {
                "extaddr": "0000000000000001",
                "macCounters": {"ifTotalPkts": 10, "ifTotalErrorsTotalPktsRatio": 0.0},
            },
            {
                "extaddr": "0000000000000002",
                "macCounters": {"ifTotalPkts": 10, "ifTotalErrorsTotalPktsRatio": 0.1},
            },
            {
                "extaddr": "0000000000000003",
                "macCounters": {"ifTotalPkts": 10, "ifTotalErrorsTotalPktsRatio": 0.5},
            },
        ],
    )

    result = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
    )

    metrics = {
        metric.device_id: metric.value
        for metric in result.observation.metrics
        if metric.metric == "totalMacErrorRatio"
    }
    assert metrics == {
        "extaddr:0000000000000001": 0.0,
        "extaddr:0000000000000002": 0.1,
        "extaddr:0000000000000003": 0.5,
    }


@pytest.mark.parametrize(
    ("dataset_id", "filename"),
    [
        (
            "otbr_cli_diagnostics_fetch",
            "td-otbr-cli-networkdiag-fetch-all.json",
        ),
        (
            "otbr_restapi_devices_diagnostics_fetch",
            "td-otbr-restapi-diagnostics-fetch-all.json",
        ),
        (
            "multi_source_otbr_topology_mdns",
            "td-otbr-restapi-diagnostics-fetch-all.json",
        ),
    ],
)
def test_mac_ratio_projection_preserves_values_and_packet_denominator(
    dataset_id, filename
) -> None:
    dataset = load_health_manifest().dataset(dataset_id)
    payloads = {source_file: [] for source_file in dataset.files}
    payloads[filename] = [
        {
            "extAddress": "0000000000000001",
            "macCounters": {
                "ifTotalPkts": 2_930_670,
                "ifTotalErrorsTotalPktsRatio": 0.1,
                "ifTotalDiscardsTotalPktsRatio": 7.2,
            },
        },
    ]

    _, _, metrics, _, _ = _normalize_samples(dataset, payloads)

    projected = {metric.metric: metric for metric in metrics}
    assert projected["totalMacErrorRatio"].value == 0.1
    assert projected["totalMacErrorRatio"].denominator == 2_930_670
    assert projected["totalMacDiscardRatio"].value == 7.2
    assert projected["totalMacDiscardRatio"].denominator == 2_930_670


def test_merged_dataset_normalizes_relationship_error_rates_by_file_source() -> None:
    dataset = load_health_manifest().dataset("multi_source_otbr_topology_mdns")
    payloads = {filename: [] for filename in dataset.files}
    payloads["td-otbr-cli-meshdiag-router-neighbortables.json"] = [
        {
            "extAddress": "0000000000000001",
            "routerNeighbors": [
                {"extAddress": "0000000000000002", "frameErrorRate": 0.5}
            ],
        },
        {
            "extAddress": "0000000000000003",
            "routerNeighbors": [
                {"extAddress": "0000000000000004", "frameErrorRate": 15}
            ],
        },
    ]
    payloads["td-otbr-restapi-mesh-diagnostics-fetch-all.json"] = [
        {
            "extAddress": "0000000000000005",
            "routerNeighbors": [
                {"extAddress": "0000000000000006", "frameErrorRate": 0.5}
            ],
        }
    ]

    _, relationships, _, _, _ = _normalize_samples(dataset, payloads)

    rates = {
        relationship.from_device_id: relationship.frame_error_rate
        for relationship in relationships
    }
    assert rates == {
        "extaddr:0000000000000001": 0.005,
        "extaddr:0000000000000003": 0.15,
        "extaddr:0000000000000005": 0.5,
    }


def test_response_timeout_record_is_captured_without_ext_address(tmp_path) -> None:
    _write_seed(
        tmp_path,
        [
            {
                "extaddr": "86:72:76:6A:E0:57:81:87",
                "role": "router",
                "rloc16": "0x1000",
            },
            {
                "rloc16": "0x1000",
                "device_label": "Timed Out Router",
                "error": {"type": "ResponseTimeout"},
            },
        ],
    )
    result = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        allow_partial=True,
    )
    timeout_metrics = [m for m in result.observation.metrics if m.metric == "diagnosticTimeout"]
    assert len(timeout_metrics) == 1
    assert timeout_metrics[0].device_id == "extaddr:8672766ae0578187"


def test_duplicate_child_table_entries_are_flagged(tmp_path) -> None:
    _write_seed(
        tmp_path,
        [
            {
                "extaddr": "86:72:76:6A:E0:57:81:87",
                "role": "router",
                "childTable": [
                    {"extAddress": "2222222222222222", "linkQuality": 3, "queuedMessageCount": 2},
                    {"extAddress": "2222222222222222", "linkQuality": 3, "queuedMessageCount": 2},
                ],
            }
        ],
    )
    result = build_processing_result(
        data_dir=tmp_path,
        dataset_id="otbr_cli_diagnostics_fetch",
        policy=load_health_policy(),
        allow_partial=True,
    )
    assert len(result.observation.duplicate_relationship_ids) == 1
    relationship = result.observation.relationships[0]
    assert relationship.queued_message_count == 2